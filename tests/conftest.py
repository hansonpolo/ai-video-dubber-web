from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import dubber.config as config_module
from dubber.config import load_settings


# api.py creates its global app during import, before fixtures run. Clean the
# process environment first so a developer's .env cannot affect test collection.
def _ignore_dotenv(_path):
    return None


config_module._load_dotenv = _ignore_dotenv
for _name in list(os.environ):
    if _name == "DUBBER_SAMPLE_VIDEO":
        continue
    if _name.startswith(("DUBBER_", "OPENAI_", "VISION_", "WHISPER_", "DEMUCS_", "F5_TTS_")):
        os.environ.pop(_name, None)
for _name in ("TRANSLATION_MODEL", "PYANNOTE_MODEL", "HF_TOKEN"):
    os.environ.pop(_name, None)

from dubber.api import create_app  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT_ROOT / "tests" / "fixtures"


@pytest.fixture(scope="session")
def tiny_video(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("media") / "tiny.mp4"
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000",
        "-t",
        "4",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-shortest",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        pytest.fail(f"Could not generate test video: {result.stderr[-3000:]}")
    return path


@pytest.fixture
def settings(tmp_path):
    loaded = load_settings()
    loaded.server.data_dir = str(tmp_path / "data")
    loaded.server.max_upload_mb = 64
    loaded.server.max_duration_seconds = 60
    loaded.server.max_concurrent_jobs = 1
    loaded.server.min_free_disk_mb = 16
    loaded.adapters.mock.fixture_path = str(FIXTURES / "normal.json")
    return loaded


@pytest.fixture
def client(settings):
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def wait_for_job():
    def wait(client: TestClient, job_id: str, timeout: float = 90.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            response = client.get(f"/api/jobs/{job_id}")
            assert response.status_code == 200, response.text
            last = response.json()
            if last["status"] in {"completed", "failed", "interrupted", "cancelled"}:
                return last
            time.sleep(0.15)
        raise AssertionError(f"Job did not finish within {timeout}s: {json.dumps(last)[:5000]}")

    return wait


def mock_options(**overrides):
    options = {
        "source_language": "zh",
        "target_language": "en",
        "clone_voice": True,
        "max_tempo": 1.25,
        "subtitle_mode": "box",
        "allow_gap_borrowing": True,
        "max_borrow_before": 1.2,
        "max_borrow_after": 1.8,
        "gap_safety": 0.12,
        "max_retranslation_retries": 1,
        "allow_degraded_audio": False,
        "skip_unfit": False,
        "bilingual": False,
        "separation_provider": "mock",
        "asr_provider": "mock",
        "diarization_provider": "single",
        "translation_provider": "mock",
        "tts_provider": "mock",
    }
    options.update(overrides)
    return options


def create_job(client: TestClient, video: Path, **option_overrides) -> str:
    response = client.post(
        "/api/jobs",
        files={"file": (video.name, video.read_bytes(), "video/mp4")},
        data={"options": json.dumps(mock_options(**option_overrides))},
    )
    assert response.status_code == 202, response.text
    return response.json()["job_id"]
