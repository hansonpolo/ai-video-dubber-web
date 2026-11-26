from __future__ import annotations

import json

import pytest
from conftest import create_job, mock_options


def test_health_and_openapi(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["service"] == "AI-Video-Dubber-Web"
    assert "adapters" in data
    assert data["limits"]["max_upload_mb"] == 64
    assert client.get("/docs").status_code == 200
    openapi = client.get("/openapi.json").json()
    assert "/api/jobs" in openapi["paths"]


def test_invalid_extension_and_media_are_rejected(client):
    response = client.post(
        "/api/jobs",
        files={"file": ("payload.txt", b"not a video", "text/plain")},
        data={"options": "{}"},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_extension"

    response = client.post(
        "/api/jobs",
        files={"file": ("fake.mp4", b"not a real video", "video/mp4")},
        data={"options": "{}"},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_media"


def test_invalid_options_return_validation_error(client, tiny_video):
    response = client.post(
        "/api/jobs",
        files={"file": (tiny_video.name, tiny_video.read_bytes(), "video/mp4")},
        data={"options": json.dumps({"max_tempo": 5.0})},
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_options"


@pytest.mark.parametrize("subtitle_mode", ["box", "blur", "soft"])
def test_mock_end_to_end_all_subtitle_modes(client, wait_for_job, tiny_video, subtitle_mode):
    job_id = create_job(client, tiny_video, subtitle_mode=subtitle_mode)
    job = wait_for_job(client, job_id)
    assert job["status"] == "completed", json.dumps(job.get("error"), ensure_ascii=False)
    assert job["progress"] == 100
    assert job["artifacts"]["video"]["available"] if "available" in job["artifacts"]["video"] else True

    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert result["ready"] is True
    assert result["status"] == "completed"

    video = client.get(f"/api/jobs/{job_id}/artifacts/video")
    assert video.status_code == 200
    assert video.headers["content-type"].startswith("video/mp4")
    assert len(video.content) > 5000

    source_range = client.get(f"/api/jobs/{job_id}/artifacts/source", headers={"Range": "bytes=0-99"})
    assert source_range.status_code == 206
    assert len(source_range.content) == 100

    srt = client.get(f"/api/jobs/{job_id}/artifacts/subtitles?download=true")
    assert srt.status_code == 200
    assert " --> " in srt.text
    assert "This is a short mock line" in srt.text

    timeline_response = client.get(f"/api/jobs/{job_id}/artifacts/timeline")
    assert timeline_response.status_code == 200
    timeline = timeline_response.json()
    assert timeline["validation"]["overlap_count"] == 0
    assert timeline["validation"]["valid"] is True
    assert timeline["segments"][0]["final_start"] is not None
    assert timeline["segments"][0]["final_end"] is not None
    assert timeline["segments"][0]["tts_is_mock"] is True
    assert timeline["segments"][0]["translation_is_mock"] is True

    report_response = client.get(f"/api/jobs/{job_id}/artifacts/report")
    assert report_response.status_code == 200
    report = report_response.json()
    assert report["mock_used"] is True
    assert report["failures"] == []
    assert report["alignment"]["validation"]["overlap_count"] == 0

    translations = client.get(f"/api/jobs/{job_id}/translations")
    assert translations.status_code == 200
    assert translations.json()["can_edit"] is True

    unknown = client.get(f"/api/jobs/{job_id}/artifacts/unknown")
    assert unknown.status_code == 404


def test_retranslation_retry_uses_new_tts(client, settings, wait_for_job, tiny_video):
    settings.adapters.mock.fixture_path = str(
        settings.adapters.mock.fixture_path.replace("normal.json", "retry.json")
    )
    job_id = create_job(
        client,
        tiny_video,
        allow_gap_borrowing=False,
        max_retranslation_retries=1,
        subtitle_mode="soft",
    )
    job = wait_for_job(client, job_id)
    assert job["status"] == "completed", json.dumps(job.get("error"), ensure_ascii=False)
    timeline = client.get(f"/api/jobs/{job_id}/artifacts/timeline").json()
    segment = timeline["segments"][0]
    assert segment["retries"] == 1
    assert segment["translation"] == "Short line."
    assert "_r1.wav" in segment["tts_audio"]
    assert segment["final_start"] == pytest.approx(0.2, abs=0.02)
    assert segment["final_end"] <= 1.4 + 0.02


def test_failed_alignment_report_and_manual_translation_resume(client, settings, wait_for_job, tiny_video):
    settings.adapters.mock.fixture_path = str(
        settings.adapters.mock.fixture_path.replace("normal.json", "retry.json")
    )
    job_id = create_job(
        client,
        tiny_video,
        allow_gap_borrowing=False,
        max_retranslation_retries=0,
        subtitle_mode="soft",
    )
    failed = wait_for_job(client, job_id)
    assert failed["status"] == "failed"
    assert failed["error"]["stage"] == "align"
    assert "without overlap or truncation" in failed["error"]["message"]

    timeline = client.get(f"/api/jobs/{job_id}/artifacts/timeline").json()
    assert timeline["segments"][0]["status"] == "failed"
    report = client.get(f"/api/jobs/{job_id}/artifacts/report").json()
    assert report["status"] == "failed"
    assert report["failures"]

    update = client.put(
        f"/api/jobs/{job_id}/translations",
        json={"translations": [{"id": "s0001", "translation": "Hi."}]},
    )
    assert update.status_code == 200, update.text
    assert update.json()["resume_stage"] == "tts"

    resumed = client.post(f"/api/jobs/{job_id}/resume", json={"from_stage": "tts"})
    assert resumed.status_code == 200, resumed.text
    completed = wait_for_job(client, job_id)
    assert completed["status"] == "completed", json.dumps(completed.get("error"), ensure_ascii=False)
    final_timeline = client.get(f"/api/jobs/{job_id}/artifacts/timeline").json()
    assert final_timeline["segments"][0]["translation"] == "Hi."
    assert final_timeline["validation"]["overlap_count"] == 0


def test_job_id_isolation_and_unknown_job(client):
    assert client.get("/api/jobs/" + "f" * 32).status_code == 404
    assert client.get("/api/jobs/not-an-id").status_code == 404
    response = client.get("/api/jobs/" + "f" * 32 + "/artifacts/report")
    assert response.status_code == 404


def test_resume_rejects_invalid_stage(client, wait_for_job, tiny_video):
    job_id = create_job(client, tiny_video)
    wait_for_job(client, job_id)
    response = client.post(f"/api/jobs/{job_id}/resume", json={"from_stage": "unknown"})
    assert response.status_code == 409


def test_options_helper_keeps_mock_providers():
    options = mock_options()
    assert options["tts_provider"] == "mock"
    assert options["max_tempo"] == 1.25
