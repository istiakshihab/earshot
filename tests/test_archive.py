"""After processing: the mixdown is compressed, per-source tracks go after a grace period, text stays."""

import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
import soundfile as sf

from ownscribe import archive, jobs
from ownscribe import session as sessions
from ownscribe.config import Config


def _has_opus() -> bool:
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return "libopus" in out.stdout


needs_ffmpeg = pytest.mark.skipif(not _has_opus(), reason="ffmpeg with libopus is not installed")
NOW = datetime(2026, 12, 10, 12, 0).astimezone()


def _wav(path: Path, seconds: float = 3.0) -> None:
    t = np.arange(int(24000 * seconds)) / 24000
    sf.write(str(path), (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32"), 24000, subtype="FLOAT")


def _session(root: Path, *, recorded_days_ago: float = 0, status: str = "saved", mixdown: bool = True,
             transcript: bool = True, tracks: bool = True) -> Path:
    path = sessions.new_session(root)
    start = (NOW - timedelta(days=recorded_days_ago)).isoformat(timespec="seconds")
    (path / "capture.json").write_text(json.dumps({"status": status, "session_start": start, "duration": 3.0}))
    if mixdown:
        _wav(path / "recording.wav")
    if tracks:
        (path / "tracks").mkdir()
        _wav(path / "tracks" / "mic.wav")
        _wav(path / "tracks" / "sys.wav")
    if transcript:
        (path / "transcript.json").write_text('{"segments": []}')
        (path / "transcript.md").write_text("# Transcript\n")
    return path


def _config(mode: str = "compress", keep_days: int = 7) -> Config:
    cfg = Config()
    cfg.output.after_processing = mode
    cfg.output.keep_tracks_days = keep_days
    return cfg


@needs_ffmpeg
def test_compress_replaces_the_wav_and_schedules_the_tracks(tmp_path):
    path = _session(tmp_path)
    result = archive.archive_session(_config(), path, now=NOW)
    state = sessions.load(path)

    assert not (path / "recording.wav").exists()
    assert abs(archive._duration(path / "recording.opus") - 3.0) < 0.2
    assert (path / "recording.opus").stat().st_size < 20_000  # 16 kbps: ~2 kB a second
    assert (path / "tracks" / "mic.wav").exists()  # within the 7 days
    assert state["archive"]["audio"] == "recording.opus" and state["archive"]["codec"] == "opus"
    assert state["archive"]["tracks_due"].startswith("2026-12-17")
    assert result["bytes_after"] < result["bytes_before"]
    assert (path / "transcript.md").exists() and (path / "transcript.json").exists()


@needs_ffmpeg
def test_tracks_past_their_grace_period_are_deleted(tmp_path):
    path = _session(tmp_path, recorded_days_ago=8)
    archive.archive_session(_config(), path, now=NOW)

    assert not (path / "tracks").exists()
    assert "tracks_deleted" in sessions.load(path)["archive"]


@needs_ffmpeg
def test_the_due_sweep_deletes_scheduled_tracks_later(tmp_path):
    path = _session(tmp_path)
    archive.archive_session(_config(), path, now=NOW)
    early = archive.sweep(_config(), tmp_path, due_only=True, now=NOW + timedelta(days=6))
    assert early["freed"] == 0 and (path / "tracks" / "mic.wav").exists()

    late = archive.sweep(_config(), tmp_path, due_only=True, now=NOW + timedelta(days=8))
    assert late["freed"] > 0 and not (path / "tracks").exists()
    assert (path / "recording.opus").exists()  # the due sweep never touches the mixdown


@pytest.mark.parametrize(("keep_days", "tracks_left"), [(0, False), (-1, True)])
def test_track_days_zero_and_never(tmp_path, keep_days, tracks_left):
    path = _session(tmp_path)
    archive.archive_session(_config("keep", keep_days), path, now=NOW)

    assert (path / "tracks").exists() is tracks_left
    assert (path / "recording.wav").exists()  # "keep" leaves the full-quality mixdown


def test_tracks_are_kept_when_they_are_the_only_copy(tmp_path):
    path = _session(tmp_path, recorded_days_ago=30, mixdown=False, transcript=False)
    result = archive.archive_session(_config(keep_days=0), path, now=NOW)

    assert (path / "tracks" / "mic.wav").exists()
    assert "only copy" in " ".join(result["actions"])


def test_a_recording_that_is_not_saved_is_left_alone(tmp_path):
    path = _session(tmp_path, status="recording", recorded_days_ago=30)
    result = archive.archive_session(_config(keep_days=0), path, now=NOW)

    assert result["skipped"] and (path / "recording.wav").exists() and (path / "tracks").exists()


def test_transcript_mode_needs_a_transcript(tmp_path):
    with_text = _session(tmp_path / "a")
    without = _session(tmp_path / "b", transcript=False)
    archive.archive_session(_config("transcript", -1), with_text, now=NOW)
    archive.archive_session(_config("transcript", -1), without, now=NOW)

    assert archive.audio_file(with_text) is None and (with_text / "transcript.md").exists()
    assert (without / "recording.wav").exists()


def test_a_failed_encode_keeps_the_wav(tmp_path):
    path = _session(tmp_path)
    real_which = shutil.which

    def which(name):
        return "/usr/bin/false" if name == "ffmpeg" else real_which(name)

    with mock.patch("ownscribe.archive.shutil.which", side_effect=which), \
         mock.patch("ownscribe.archive._duration", return_value=3.0):
        result = archive.archive_session(_config(), path, now=NOW)

    assert (path / "recording.wav").exists()
    assert not list(path.glob("recording*.opus"))
    assert "ffmpeg failed" in result["error"]


@needs_ffmpeg
def test_a_dry_run_changes_nothing_and_estimates(tmp_path):
    path = _session(tmp_path, recorded_days_ago=8)
    before = sorted(p.name for p in path.rglob("*"))
    report = archive.sweep(_config(), tmp_path, dry_run=True, now=NOW)

    assert sorted(p.name for p in path.rglob("*")) == before
    assert report["dry_run"] and report["freed"] > 0
    assert report["sessions"][0]["actions"] == ["compress recording.wav", "delete tracks/"]


@needs_ffmpeg
def test_process_compresses_after_transcribing_and_can_run_again(tmp_path):
    from tests.test_jobs import EventPipe, fakes

    path = _session(tmp_path, tracks=False, transcript=False)
    cfg = _config()
    cfg.summarization.backend = "ollama"
    pipe = EventPipe()
    real_which = shutil.which
    # fakes() points shutil.which (one shared module) at ffmpeg for every name; the archive step needs ffprobe too.
    with fakes(), mock.patch("shutil.which", side_effect=real_which):
        result = jobs.process(cfg, path, sink=pipe.sink, summarize=False)
        again = jobs.process(cfg, path, summarize=False)  # Transcribe Again, from the compressed file
    archived = [e for e in pipe.events() if e["ev"] == "archive"]

    assert archived and archived[0]["audio"] == "recording.opus"
    assert result["archive"]["actions"][0].startswith("compressed recording.wav")
    assert again["exit_code"] == 0 and (path / "recording.opus").exists()


def test_audio_file_prefers_the_wav(tmp_path):
    (tmp_path / "recording.opus").write_bytes(b"x")
    assert archive.audio_file(tmp_path).name == "recording.opus"
    (tmp_path / "recording.wav").write_bytes(b"x")
    assert archive.audio_file(tmp_path).name == "recording.wav"
