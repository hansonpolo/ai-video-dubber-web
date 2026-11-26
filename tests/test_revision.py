from __future__ import annotations

import json
import threading

from conftest import create_job

from dubber.pipeline import VideoPipeline


def test_single_segment_revision_preserves_other_tts_and_downloadable_version(
    client, settings, wait_for_job, tiny_video
):
    settings.adapters.mock.fixture_path = str(
        settings.adapters.mock.fixture_path.replace("normal.json", "multi.json")
    )
    job_id = create_job(client, tiny_video, subtitle_mode="soft")
    initial = wait_for_job(client, job_id)
    assert initial["status"] == "completed", json.dumps(initial.get("error"), ensure_ascii=False)
    before = client.get(f"/api/jobs/{job_id}/artifacts/timeline").json()
    before_lines = {segment["id"]: segment for segment in before["segments"]}

    speakers = client.get(f"/api/jobs/{job_id}/speakers")
    assert speakers.status_code == 200
    speaker = speakers.json()["speakers"][0]
    mapping = client.put(
        f"/api/jobs/{job_id}/speakers",
        json={
            "speakers": {
                speaker["speaker_id"]: {
                    "reference_audio": speaker["reference_audio"],
                    "reference_text": speaker["reference_text"],
                }
            }
        },
    )
    assert mapping.status_code == 200, mapping.text
    source_audio = client.get(f"/api/jobs/{job_id}/segments/s0002/audio?kind=source")
    assert source_audio.status_code == 200
    assert source_audio.headers["content-type"].startswith("audio/")
    tts_audio = client.get(f"/api/jobs/{job_id}/segments/s0002/audio?kind=tts")
    assert tts_audio.status_code == 200

    revision = client.post(
        f"/api/jobs/{job_id}/revise",
        json={
            "segments": [
                {
                    "id": "s0002",
                    "source_text": "第二句经过人工校正。",
                    "translation": "Edited second line.",
                    "speaker_id": "SPEAKER_00",
                }
            ],
            "regenerate_tts_ids": ["s0002"],
            "reason": "pytest single-line correction",
        },
    )
    assert revision.status_code == 200, revision.text
    revision_data = revision.json()
    assert revision_data["version_snapshot"]["version"] == "v001"
    assert revision_data["revision"]["force_tts_ids"] == ["s0002"]

    completed = wait_for_job(client, job_id)
    assert completed["status"] == "completed", json.dumps(completed.get("error"), ensure_ascii=False)
    after = client.get(f"/api/jobs/{job_id}/artifacts/timeline").json()
    after_lines = {segment["id"]: segment for segment in after["segments"]}
    assert after_lines["s0002"]["source_text"] == "第二句经过人工校正。"
    assert after_lines["s0002"]["asr_source_text"] == "第二句模拟台词。"
    assert after_lines["s0002"]["translation"] == "Edited second line."
    assert after_lines["s0002"]["source_edited"] is True
    assert after_lines["s0002"]["translation_edited"] is True
    assert "_rev01" in after_lines["s0002"]["tts_audio"]
    for segment_id in ("s0001", "s0003"):
        assert after_lines[segment_id]["tts_audio"] == before_lines[segment_id]["tts_audio"]
        assert "_rev01" not in after_lines[segment_id]["tts_audio"]
    assert after["validation"]["overlap_count"] == 0

    versions = client.get(f"/api/jobs/{job_id}/versions").json()
    assert versions["versions"][0]["version"] == "v001"
    assert "video" in versions["versions"][0]["downloads"]
    old_video = client.get(f"/api/jobs/{job_id}/versions/v001/artifacts/video?download=true")
    assert old_video.status_code == 200
    assert len(old_video.content) > 5000

    quality = client.get(f"/api/jobs/{job_id}/artifacts/quality_report").json()
    assert quality["acceptance"] == "conditional"
    assert quality["alignment_metrics"]["total_segments"] == 3
    assert quality["alignment_metrics"]["success_count"] == 3
    assert quality["alignment_metrics"]["overlap_count"] == 0
    assert quality["media_validation"]["full_decode"]["valid"] is True
    assert quality["media_validation"]["background"]["present"] is False
    assert quality["reproducibility"]["job_id"] == job_id
    assert quality["provider_matrix"]["translation"]["status"] == "mock"


def test_cancel_queued_job_preserves_checkpoint_state(
    client, settings, wait_for_job, tiny_video, monkeypatch
):
    settings.server.max_concurrent_jobs = 1
    started = threading.Event()
    release = threading.Event()

    def blocking_run(self):
        started.set()
        assert release.wait(timeout=15)

    monkeypatch.setattr(VideoPipeline, "run", blocking_run)
    first_job = create_job(client, tiny_video)
    assert started.wait(timeout=10)
    second_job = create_job(client, tiny_video)
    cancelled = client.post(f"/api/jobs/{second_job}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    try:
        state = wait_for_job(client, second_job)
        assert state["status"] == "cancelled"
        assert state["error"]["type"] == "JobCancelled"
    finally:
        release.set()
    first = wait_for_job(client, first_job)
    assert first["status"] == "completed"
