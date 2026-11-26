from __future__ import annotations

import time

from dubber.adapters.registry import AdapterRegistry
from dubber.jobs import JobManager
from dubber.models import JobOptions
from dubber.storage import write_json_atomic


def test_restart_marks_running_job_interrupted_and_preserves_resume_stage(settings):
    manager = JobManager(settings, AdapterRegistry(settings))
    settings.ensure_directories()
    job_id = "a" * 32
    root = settings.jobs_dir / job_id
    root.mkdir(parents=True)
    record = {
        "id": job_id,
        "status": "running",
        "stage": "separate",
        "progress": 12,
        "checkpoints": {
            "probe": {"status": "completed"},
            "extract": {"status": "completed"},
        },
        "logs": [],
        "log_total": 0,
    }
    write_json_atomic(root / "job.json", record)
    try:
        manager.start()
        recovered = manager.get_record(job_id)
        assert recovered["status"] == "interrupted"
        assert recovered["resume_stage"] == "separate"
        assert recovered["error"]["type"] == "ProcessRecovery"
        assert recovered["checkpoints"]["extract"]["status"] == "completed"
    finally:
        manager.shutdown()


def test_job_state_falls_back_to_last_valid_backup(settings):
    manager = JobManager(settings, AdapterRegistry(settings))
    settings.ensure_directories()
    job_id = "b" * 32
    root = settings.jobs_dir / job_id
    root.mkdir(parents=True)
    valid = {"id": job_id, "status": "failed", "logs": [], "log_total": 0}
    write_json_atomic(root / "job.json", valid)
    write_json_atomic(root / "job.json.bak", valid)
    (root / "job.json").write_text("{partial-json", encoding="utf-8")
    recovered = manager.get_record(job_id)
    assert recovered["status"] == "failed"
    assert recovered["state_recovered_from_backup"] is True


def test_interrupted_job_actually_resumes_from_checkpoint(settings, monkeypatch):
    from dubber.pipeline import VideoPipeline

    manager = JobManager(settings, AdapterRegistry(settings))
    settings.ensure_directories()
    job_id = "c" * 32
    root = settings.jobs_dir / job_id
    root.mkdir(parents=True)
    record = {
        "id": job_id,
        "status": "interrupted",
        "stage": "separate",
        "progress": 12,
        "attempt": 0,
        "options": JobOptions().model_dump(),
        "source": {"stored_name": "source.mp4", "original_name": "test.mp4"},
        "media": {"duration": 4.0},
        "checkpoints": {
            "probe": {"status": "completed"},
            "extract": {"status": "completed"},
        },
        "artifacts": {},
        "logs": [],
        "log_total": 0,
        "warnings": [],
        "adapters": {},
    }
    write_json_atomic(root / "job.json", record)
    monkeypatch.setattr(VideoPipeline, "run", lambda self: None)
    try:
        manager.resume(job_id, "separate")
        deadline = time.monotonic() + 10
        final = None
        while time.monotonic() < deadline:
            final = manager.get_record(job_id)
            if final["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.05)
        assert final is not None
        assert final["status"] == "completed", final.get("error")
        assert final["attempt"] == 1
        assert final["checkpoints"]["extract"]["status"] == "completed"
        assert final["checkpoints"]["report"]["status"] == "completed"
    finally:
        manager.shutdown()
