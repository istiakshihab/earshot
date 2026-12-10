"""Shrinking recordings once they're transcribed. Text (transcripts, summaries, notes) is never touched.

What happens is set in `[output]`:

- `after_processing`
    - "compress" (default): `recording.wav` becomes `recording.opus` (Opus, 16 kbps, voice mode), about 7 MB
      an hour instead of 330 MB, the same format the older recordings were converted to. Playback works from
      it (macOS reads Ogg Opus), and so does Transcribe Again, though re-transcribing compressed audio changes
      some words (Opus at 32 kbps changed about 6% in a test).
    - "keep": the full-quality WAV stays.
    - "transcript": the audio is deleted, once a transcript exists.
- `keep_tracks_days` (default 7): the per-source tracks (`tracks/*.wav`, the safety net for rebuilding or
  repairing a recording) are deleted this many days after the recording; 0 deletes them right after
  processing, -1 never.

Safety rules:

- A recording that isn't saved yet (capture.json says otherwise) is left alone.
- Tracks are only deleted when a mixdown exists, or a transcript does in "transcript" mode, so they are
  never the only copy.
- The compressed file's length is checked against the WAV before the WAV is deleted. Any failure keeps the
  WAV.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ownscribe import session as sessions
from ownscribe.config import Config

# The mixdown in the order looked for: the WAV while it's there, then a compressed copy.
AUDIO_NAMES = ("recording.wav", "recording.opus", "recording.m4a")
COMPRESSED = "recording.opus"
OPUS_BITRATE = "16k"
MODES = ("compress", "keep", "transcript")
# Encoders add a few milliseconds of padding; anything beyond this means the encode didn't finish.
_DURATION_TOLERANCE = 1.0


class ArchiveError(Exception):
    pass


def audio_file(path: Path) -> Path | None:
    """The session's mixdown: the WAV while it's there, else the compressed copy."""
    for name in AUDIO_NAMES:
        candidate = path / name
        if candidate.exists():
            return candidate
    return None


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return 0


def _audio_bytes(path: Path) -> int:
    return sum(_size(path / name) for name in AUDIO_NAMES)


def _duration(path: Path) -> float:
    """Length in seconds, as ffprobe reads it (the same decoder Whisper's audio loading uses)."""
    probe = shutil.which("ffprobe")
    if probe is None:
        raise ArchiveError("ffprobe is missing (it comes with ffmpeg)")
    out = subprocess.run(
        [probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        raise ArchiveError(f"Can't read the length of {path.name}: {out.stderr.strip() or 'no duration'}") from None


def compress(path: Path) -> dict[str, Any]:
    """recording.wav → recording.opus, checked, then the WAV is deleted. Returns sizes."""
    wav = path / "recording.wav"
    small = path / COMPRESSED
    before = _size(wav)
    expected = _duration(wav)
    if not small.exists():
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise ArchiveError("ffmpeg is missing")
        partial = path / "recording.partial.opus"
        try:
            run = subprocess.run(
                [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav),
                 "-vn", "-ac", "1", "-c:a", "libopus", "-b:a", OPUS_BITRATE, "-application", "voip", str(partial)],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
            )
            if run.returncode != 0:
                raise ArchiveError(f"ffmpeg failed: {run.stderr.strip()[-300:]}")
            got = _duration(partial)
            if abs(got - expected) > _DURATION_TOLERANCE:
                raise ArchiveError(f"The compressed audio is {got:.1f} s long, the recording {expected:.1f} s")
            partial.replace(small)
        finally:
            partial.unlink(missing_ok=True)
    else:
        # An earlier run made it but stopped before deleting the WAV: check it again first.
        got = _duration(small)
        if abs(got - expected) > _DURATION_TOLERANCE:
            raise ArchiveError(f"{COMPRESSED} is {got:.1f} s long, recording.wav {expected:.1f} s; kept both")
    wav.unlink()
    return {"from": "recording.wav", "to": COMPRESSED, "bytes_before": before, "bytes_after": _size(small)}


def _recorded_at(path: Path, state: dict[str, Any], capture: dict[str, Any]) -> datetime:
    for value in (capture.get("session_start"), state.get("created")):
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone()


def archive_session(
    config: Config, path: Path, *, dry_run: bool = False, now: datetime | None = None, due_only: bool = False
) -> dict[str, Any]:
    """Apply the `[output]` policy to one session folder. With `due_only`, only delete tracks that a
    previous run scheduled for now or earlier. Returns what was (or, with `dry_run`, would be) done."""
    now = now or datetime.now().astimezone()
    mode = config.output.after_processing if config.output.after_processing in MODES else "keep"
    keep_days = int(config.output.keep_tracks_days)
    result: dict[str, Any] = {"session": str(path), "actions": [], "skipped": None,
                              "bytes_before": 0, "bytes_after": 0}

    capture: dict[str, Any] = {}
    with contextlib.suppress(FileNotFoundError, json.JSONDecodeError):
        capture = json.loads((path / "capture.json").read_text())
    if capture and capture.get("status") not in ("saved", "partial"):
        result["skipped"] = f"recording not saved ({capture.get('status') or 'unknown'})"
        return result

    has_state = (path / sessions.SESSION_FILE).exists()
    state = sessions.load(path)
    archive = dict(state.get("archive") or {})
    tracks = path / "tracks"
    has_tracks = tracks.is_dir() and any(tracks.glob("*.wav"))
    has_transcript = (path / "transcript.json").exists() or (path / "transcript.md").exists()
    wav = path / "recording.wav"
    result["bytes_before"] = _audio_bytes(path) + (_size(tracks) if has_tracks else 0)

    if due_only:
        due = archive.get("tracks_due")
        if not has_tracks or not isinstance(due, str) or datetime.fromisoformat(due) > now:
            result["bytes_after"] = result["bytes_before"]
            result["skipped"] = "nothing due"
            return result

    # ---- the mixdown
    if not due_only and wav.exists() and mode == "compress":
        if dry_run:
            result["actions"].append("compress recording.wav")
        else:
            try:
                info = compress(path)
                archive.update(audio=COMPRESSED, compressed=now.isoformat(timespec="seconds"),
                               codec="opus", bitrate=OPUS_BITRATE)
                result["actions"].append(
                    f"compressed recording.wav ({info['bytes_before']} → {info['bytes_after']} bytes)")
            except ArchiveError as exc:
                result["error"] = str(exc)
                result["actions"].append(f"kept recording.wav: {exc}")
    elif not due_only and mode == "transcript" and has_transcript and audio_file(path) is not None:
        names = [p.name for p in (path / n for n in AUDIO_NAMES) if p.exists()]
        if dry_run:
            result["actions"].append("delete " + ", ".join(names))
        else:
            for name in names:
                (path / name).unlink()
            archive.update(audio=None, audio_deleted=now.isoformat(timespec="seconds"))
            result["actions"].append("deleted " + ", ".join(names))

    # ---- the per-source tracks (never the only copy)
    if has_tracks:
        backed_up = audio_file(path) is not None or (mode == "transcript" and has_transcript)
        if keep_days < 0 or not backed_up:
            archive.pop("tracks_due", None)
            if not backed_up:
                result["actions"].append("kept tracks: they are the only copy of the audio")
        else:
            due_at = _recorded_at(path, state, capture) + timedelta(days=keep_days)
            if due_at <= now:
                if dry_run:
                    result["actions"].append("delete tracks/")
                else:
                    shutil.rmtree(tracks)
                    archive.pop("tracks_due", None)
                    archive["tracks_deleted"] = now.isoformat(timespec="seconds")
                    result["actions"].append("deleted tracks/")
            else:
                archive["tracks_due"] = due_at.isoformat(timespec="seconds")
                result["actions"].append(f"tracks/ kept until {due_at.date().isoformat()}")

    result["bytes_after"] = _audio_bytes(path) + (_size(tracks) if tracks.is_dir() else 0)
    if dry_run:
        result["bytes_after"] = _estimate_after(result, path, has_tracks)
    elif has_state and archive != (state.get("archive") or {}):
        # Only folders that already have a session.json (Earshot's) get the record; creating one in an old
        # terminal folder would change how its stages read.
        state["archive"] = archive
        sessions.save(path, state)
    return result


def _estimate_after(result: dict[str, Any], path: Path, has_tracks: bool) -> int:
    """For a dry run: Opus at 16 kbps is 2 kB a second."""
    after = result["bytes_before"]
    for action in result["actions"]:
        if action == "compress recording.wav":
            wav = path / "recording.wav"
            with contextlib.suppress(ArchiveError):
                after -= _size(wav) - int(_duration(wav) * 2_000)
        elif action == "delete tracks/" and has_tracks:
            after -= _size(path / "tracks")
        elif action.startswith("delete recording"):
            after -= _audio_bytes(path)
    return max(after, 0)


def sweep(
    config: Config, output_dir: Path, *, due_only: bool = False, dry_run: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    """Every session folder under `output_dir`: the whole policy, or with `due_only` just the track deletions
    that are due."""
    results = []
    if output_dir.is_dir():
        for path in sorted(output_dir.iterdir()):
            if path.is_dir() and sessions._ID_RE.match(path.name):
                results.append(archive_session(config, path, dry_run=dry_run, due_only=due_only, now=now))
    before = sum(r["bytes_before"] for r in results)
    after = sum(r["bytes_after"] for r in results)
    changed = [r for r in results if r["actions"] and not r.get("skipped")]
    return {"sessions": changed, "checked": len(results), "bytes_before": before, "bytes_after": after,
            "freed": before - after, "dry_run": dry_run, "errors": [r for r in results if r.get("error")]}
