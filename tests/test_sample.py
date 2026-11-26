from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from dubber.media import probe_media

pytestmark = pytest.mark.sample


def _discover_sample() -> Path | None:
    configured = os.getenv("DUBBER_SAMPLE_VIDEO")
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_file() else None
    root = Path(__file__).resolve().parents[1]
    excluded = {".venv", ".reference", "data", "runs", ".git", "node_modules"}
    candidates = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".avi"}:
            continue
        if set(path.relative_to(root).parts[:-1]) & excluded:
            continue
        candidates.append(path)
    return max(candidates, key=lambda path: path.stat().st_size) if candidates else None


def test_sample_probe_and_real_ffmpeg_audio_step(tmp_path):
    sample = _discover_sample()
    if sample is None:
        pytest.skip("No sample video found; set DUBBER_SAMPLE_VIDEO to enable")
    media = probe_media(sample)
    assert media.duration > 1.0
    assert media.has_video and media.has_audio
    assert media.width and media.height

    output = tmp_path / "sample_audio_excerpt.wav"
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(sample),
        "-t",
        "12",
        "-vn",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-c:a",
        "pcm_s16le",
        str(output),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr[-3000:]
    assert output.stat().st_size > 100_000
    excerpt = probe_media(output, require_video=False)
    assert 11.0 <= excerpt.duration <= 12.5
