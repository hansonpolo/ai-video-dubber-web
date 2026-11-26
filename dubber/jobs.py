from __future__ import annotations

import copy
import json
import os
import platform
import re
import shutil
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dubber.config import Settings
from dubber.errors import DubberError, JobCancelled, JobNotFoundError, JobStateError
from dubber.media import ffmpeg_version, ffprobe_version, redact_text
from dubber.models import JobOptions, MediaInfo
from dubber.stages import (
    STAGE_INDEX,
    STAGE_NAMES,
    STAGES,
    first_incomplete_stage,
    normalize_stage,
    stage_progress,
    suggested_resume_stage,
)
from dubber.storage import read_json, resolve_within, write_json_atomic

JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")

ARTIFACT_DEFINITIONS: dict[str, tuple[str, str]] = {
    "video": ("output_dubbed.mp4", "video/mp4"),
    "subtitles": ("output_en.srt", "application/x-subrip; charset=utf-8"),
    "timeline": ("timeline.json", "application/json; charset=utf-8"),
    "report": ("report.json", "application/json; charset=utf-8"),
    "ass": ("output_en.ass", "text/x-ass; charset=utf-8"),
    "bilingual_subtitles": ("output_bilingual.srt", "application/x-subrip; charset=utf-8"),
    "translations": ("translations.json", "application/json; charset=utf-8"),
    "quality_report": ("quality_report.json", "application/json; charset=utf-8"),
    "quality_report_md": ("quality_report.md", "text/markdown; charset=utf-8"),
}

ARTIFACT_ALIASES = {
    "result": "video",
    "srt": "subtitles",
    "processing_report": "report",
    "bilingual": "bilingual_subtitles",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sanitize_original_name(name: str) -> str:
    name = Path(name or "upload.mp4").name
    name = re.sub(r"[\x00-\x1f\x7f/\\\"]+", "_", name).strip(" .")
    return (name or "upload.mp4")[:220]


@dataclass
class ArtifactPath:
    path: Path
    media_type: str
    download_name: str


class JobContext:
    def __init__(self, manager: JobManager, job_id: str):
        self.manager = manager
        self.job_id = job_id
        self.root = manager.job_dir(job_id)

    @property
    def record(self) -> dict[str, Any]:
        return self.manager.get_record(self.job_id)

    @property
    def options(self) -> JobOptions:
        return JobOptions.model_validate(self.record["options"])

    def path(self, relative: str | Path) -> Path:
        return resolve_within(self.root, relative)

    def log(
        self, message: str, level: str = "info", *, stage: str | None = None, details: str | None = None
    ) -> None:
        self.manager.append_log(self.job_id, message, level=level, stage=stage, details=details)

    def update(self, **values: Any) -> None:
        self.manager.update_job(self.job_id, **values)

    def progress(self, stage: str, fraction: float = 0.0) -> None:
        self.manager.update_job(
            self.job_id,
            stage=stage,
            stage_label=next((item["label"] for item in self.manager.stages if item["name"] == stage), stage),
            progress=stage_progress(stage, fraction),
        )

    def warning(self, message: str) -> None:
        self.manager.add_warning(self.job_id, message)

    def adapter(self, kind: str, metadata: dict[str, Any]) -> None:
        self.manager.set_adapter(self.job_id, kind, metadata)

    def checkpoint(self, stage: str, data: dict[str, Any] | None = None) -> None:
        self.manager.checkpoint(self.job_id, stage, data)

    def save_json(self, relative: str, data: Any) -> Path:
        path = self.path(relative)
        write_json_atomic(path, data)
        return path

    def read_json(self, relative: str, default: Any = None) -> Any:
        return read_json(self.path(relative), default)

    def register_artifact(self, key: str, relative_path: str | Path | None = None) -> None:
        self.manager.register_artifact(self.job_id, key, relative_path)


class JobManager:
    def __init__(self, settings: Settings, registry: Any):
        self.settings = settings
        self.registry = registry
        self.stages = STAGES
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._futures: dict[str, Any] = {}

    def start(self) -> None:
        self.settings.ensure_directories()
        should_recover = self._executor is None
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, self.settings.server.max_concurrent_jobs),
                thread_name_prefix="dubber-job",
            )
        if should_recover:
            self._recover_interrupted_jobs()

    def shutdown(self) -> None:
        executor = self._executor
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def _lock(self, job_id: str) -> threading.RLock:
        with self._locks_guard:
            if job_id not in self._locks:
                self._locks[job_id] = threading.RLock()
            return self._locks[job_id]

    def _validate_id(self, job_id: str) -> str:
        if not JOB_ID_PATTERN.fullmatch(job_id):
            raise JobNotFoundError("Invalid job ID")
        return job_id

    def job_dir(self, job_id: str) -> Path:
        self._validate_id(job_id)
        path = self.settings.jobs_dir / job_id
        if not path.is_dir():
            raise JobNotFoundError(f"Job not found: {job_id}")
        return path

    def _record_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.json"

    def get_record(self, job_id: str) -> dict[str, Any]:
        path = self._record_path(job_id)
        with self._lock(job_id):
            record = None
            last_error: json.JSONDecodeError | None = None
            for attempt in range(5):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    break
                except FileNotFoundError as exc:
                    raise JobNotFoundError(f"Job not found: {job_id}") from exc
                except json.JSONDecodeError as exc:
                    last_error = exc
                    if attempt < 4:
                        time.sleep(0.01 * (attempt + 1))
            if record is None:
                backup = path.with_name(path.name + ".bak")
                try:
                    record = json.loads(backup.read_text(encoding="utf-8"))
                    record["state_recovered_from_backup"] = True
                except (OSError, json.JSONDecodeError):
                    raise JobStateError(f"Job state is corrupted: {job_id}") from last_error
        return copy.deepcopy(record)

    def _persist_locked(self, job_id: str, record: dict[str, Any]) -> None:
        record["updated_at"] = utc_now()
        path = self._record_path(job_id)
        write_json_atomic(path, record)
        try:
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        except OSError:
            pass

    def create_job(
        self,
        *,
        upload_path: Path,
        original_name: str,
        media: MediaInfo,
        options: JobOptions,
    ) -> dict[str, Any]:
        self.start()
        job_id = uuid.uuid4().hex
        root = self.settings.jobs_dir / job_id
        root.mkdir(parents=True, exist_ok=False)
        stored_name = f"source{upload_path.suffix.lower()}"
        source_path = root / stored_name
        shutil.move(str(upload_path), str(source_path))

        now = utc_now()
        record: dict[str, Any] = {
            "schema_version": 1,
            "id": job_id,
            "status": "queued",
            "stage": "queued",
            "stage_label": "等待工作线程",
            "progress": 0.0,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "attempt": 0,
            "source": {
                "original_name": sanitize_original_name(original_name),
                "stored_name": stored_name,
                "size_bytes": media.size_bytes,
            },
            "media": media.model_dump(mode="json", exclude={"raw"}),
            "options": options.model_dump(mode="json"),
            "error": None,
            "last_error": None,
            "warnings": [],
            "adapters": {},
            "checkpoints": {
                "probe": {
                    "status": "completed",
                    "at": now,
                    "data": {"duration": media.duration, "width": media.width, "height": media.height},
                }
            },
            "artifacts": {},
            "resume_stage": "extract",
            "translations_edited_at": None,
            "log_total": 0,
            "log_offset": 0,
            "logs": [],
        }
        write_json_atomic(root / "job.json", record)
        write_json_atomic(root / "probe.json", media.model_dump(mode="json"))
        write_json_atomic(root / "environment.json", self._environment_snapshot())

        context = JobContext(self, job_id)
        context.log(f"Job created for {record['source']['original_name']} ({media.duration:.2f}s)")
        for provider_kind, provider_name in (
            ("separation", options.separation_provider),
            ("asr", options.asr_provider),
            ("diarization", options.diarization_provider),
            ("translation", options.translation_provider),
            ("tts", options.tts_provider),
        ):
            if provider_name == "mock":
                message = (
                    f"MOCK MODE: {provider_kind} uses the explicit mock adapter. "
                    "Results are for interface/algorithm testing and are not real AI output."
                )
                context.warning(message)
                context.log(message, level="warning")
        if options.allow_degraded_audio:
            message = (
                "Degraded audio mode is explicitly enabled. If separation is unavailable, the original "
                "full mix may be retained and Chinese vocals may remain audible."
            )
            context.warning(message)
            context.log(message, level="warning")
        if options.skip_unfit:
            message = (
                "Explicit unfit-line degradation is enabled: lines that cannot be aligned without overlap "
                "or truncation will be skipped and listed in the report."
            )
            context.warning(message)
            context.log(message, level="warning")
        if options.target_language.split("-")[0] != "en" and options.tts_provider == "flite":
            message = "Flite only supports English; this job will need a multilingual TTS adapter."
            context.warning(message)
            context.log(message, level="warning")

        self._submit(job_id)
        return self.get_record(job_id)

    def _environment_snapshot(self) -> dict[str, Any]:
        packages = []
        try:
            import importlib.metadata

            packages = sorted(
                f"{distribution.metadata.get('Name', 'unknown')}=={distribution.version}"
                for distribution in importlib.metadata.distributions()
                if distribution.metadata.get("Name")
            )
        except Exception:
            packages = []
        return {
            "captured_at": utc_now(),
            "python": sys.version,
            "executable": sys.executable,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "pid": os.getpid(),
            "python_packages": packages,
            "ffmpeg": ffmpeg_version(),
            "ffprobe": ffprobe_version(),
            "config_providers": {
                "separation": self.settings.pipeline.separation_provider,
                "asr": self.settings.pipeline.asr_provider,
                "diarization": self.settings.pipeline.diarization_provider,
                "translation": self.settings.pipeline.translation_provider,
                "tts": self.settings.pipeline.tts_provider,
            },
        }

    def _submit(self, job_id: str) -> None:
        if self._executor is None:
            self.start()
        assert self._executor is not None
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["status"] = "queued"
            self._persist_locked(job_id, record)
        future = self._executor.submit(self._run_job, job_id)
        self._futures[job_id] = future

    def _run_job(self, job_id: str) -> None:
        context = JobContext(self, job_id)
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["status"] = "running"
            record["attempt"] = int(record.get("attempt", 0)) + 1
            record["started_at"] = utc_now()
            record["finished_at"] = None
            record["error"] = None
            record["resume_stage"] = None
            stage = (
                record.get("stage") if record.get("stage") in STAGE_INDEX else first_incomplete_stage(record)
            )
            if stage in STAGE_INDEX:
                record["stage"] = stage
                record["stage_label"] = next(
                    (item["label"] for item in self.stages if item["name"] == stage), stage
                )
                record["progress"] = stage_progress(stage, 0.0)
            self._persist_locked(job_id, record)
        context.log(f"Worker started (attempt {context.record['attempt']})")
        try:
            from dubber.pipeline import VideoPipeline

            pipeline = VideoPipeline(context, self.registry)
            pipeline.run()
            self.complete(job_id)
        except JobCancelled as exc:
            stage = exc.stage or context.record.get("stage") or first_incomplete_stage(context.record)
            self.mark_cancelled(job_id, stage=stage, message=exc.message)
            context.log(exc.message, level="warning", stage=stage)
        except Exception as exc:
            if isinstance(exc, DubberError):
                message = exc.message
                details = exc.details
                stage = exc.stage or context.record.get("stage") or first_incomplete_stage(context.record)
                error_type = type(exc).__name__
            else:
                message = f"Unexpected worker error: {type(exc).__name__}: {exc}"
                details = traceback.format_exc()[-9000:]
                stage = context.record.get("stage") or first_incomplete_stage(context.record)
                error_type = type(exc).__name__
            safe_message = redact_text(str(message))
            safe_details = redact_text(str(details or ""))
            self.fail(job_id, stage=stage, message=safe_message, details=safe_details, error_type=error_type)
            context.log(safe_message, level="error", stage=stage, details=safe_details)
            try:
                from dubber.reporting import write_report

                record = self.get_record(job_id)
                write_report(context.root, record)
                context.register_artifact("report", "report.json")
                from dubber.quality import build_quality_report

                quality = build_quality_report(context.root, record)
                context.update(
                    quality_summary={
                        "acceptance": quality["acceptance"],
                        "total": quality["alignment_metrics"]["total_segments"],
                        "placed": quality["alignment_metrics"]["success_count"],
                        "skipped": quality["alignment_metrics"]["skipped_count"],
                        "failed": quality["alignment_metrics"]["failed_count"],
                        "overlaps": quality["alignment_metrics"]["overlap_count"],
                        "truncations": quality["alignment_metrics"]["truncation_count"],
                    }
                )
                context.register_artifact("quality_report", "quality_report.json")
                context.register_artifact("quality_report_md", "quality_report.md")
                context.log(f"Quality gate: {quality['acceptance']}", level="warning", stage="report")
            except Exception as report_exc:
                context.log(
                    f"Could not write failure report: {type(report_exc).__name__}: {report_exc}",
                    level="error",
                    stage="report",
                )
        finally:
            self._futures.pop(job_id, None)

    def append_log(
        self,
        job_id: str,
        message: str,
        *,
        level: str = "info",
        stage: str | None = None,
        details: str | None = None,
    ) -> None:
        safe_message = redact_text(str(message))[-8000:]
        safe_details = redact_text(str(details))[-9000:] if details else None
        with self._lock(job_id):
            record = self.get_record(job_id)
            sequence = int(record.get("log_total", 0)) + 1
            entry = {
                "seq": sequence,
                "at": utc_now(),
                "level": level,
                "stage": stage or record.get("stage"),
                "message": safe_message,
            }
            if safe_details:
                entry["details"] = safe_details
            logs = record.get("logs", [])
            logs.append(entry)
            maximum = max(100, self.settings.server.log_max_entries)
            if len(logs) > maximum:
                logs = logs[-maximum:]
            record["logs"] = logs
            record["log_total"] = sequence
            record["log_offset"] = sequence - len(logs)
            self._persist_locked(job_id, record)
            try:
                with (self.job_dir(job_id) / "job.log").open("a", encoding="utf-8") as log_file:
                    log_file.write(f"{entry['at']} [{level.upper()}] [{entry['stage']}] {safe_message}\n")
                    if safe_details:
                        log_file.write(safe_details + "\n")
            except OSError:
                pass

    def update_job(self, job_id: str, **values: Any) -> None:
        with self._lock(job_id):
            record = self.get_record(job_id)
            record.update(values)
            self._persist_locked(job_id, record)

    def add_warning(self, job_id: str, message: str) -> None:
        safe_message = redact_text(message)
        with self._lock(job_id):
            record = self.get_record(job_id)
            warnings = record.get("warnings", [])
            if safe_message not in warnings:
                warnings.append(safe_message)
            record["warnings"] = warnings
            self._persist_locked(job_id, record)

    def set_adapter(self, job_id: str, kind: str, metadata: dict[str, Any]) -> None:
        with self._lock(job_id):
            record = self.get_record(job_id)
            adapters = record.get("adapters", {})
            adapters[kind] = metadata
            record["adapters"] = adapters
            self._persist_locked(job_id, record)

    def checkpoint(self, job_id: str, stage: str, data: dict[str, Any] | None = None) -> None:
        with self._lock(job_id):
            record = self.get_record(job_id)
            checkpoints = record.get("checkpoints", {})
            checkpoints[stage] = {"status": "completed", "at": utc_now(), "data": data or {}}
            record["checkpoints"] = checkpoints
            self._persist_locked(job_id, record)

    def fail_checkpoint(self, job_id: str, stage: str, error: dict[str, Any]) -> None:
        with self._lock(job_id):
            record = self.get_record(job_id)
            checkpoints = record.get("checkpoints", {})
            checkpoints[stage] = {"status": "failed", "at": utc_now(), "error": error}
            record["checkpoints"] = checkpoints
            self._persist_locked(job_id, record)

    def fail(self, job_id: str, *, stage: str, message: str, details: str, error_type: str) -> None:
        error = {
            "stage": stage,
            "message": message,
            "details": details,
            "type": error_type,
            "at": utc_now(),
        }
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["status"] = "failed"
            record["error"] = error
            record["finished_at"] = utc_now()
            record["resume_stage"] = stage if stage in STAGE_INDEX else suggested_resume_stage(record)
            try:
                from dubber.reporting import write_report

                write_report(self.job_dir(job_id), record, status="failed")
            except Exception:
                pass
            self._persist_locked(job_id, record)
        self.fail_checkpoint(job_id, stage, error)

    def complete(self, job_id: str) -> None:
        if self.get_record(job_id).get("cancel_requested"):
            self.mark_cancelled(
                job_id,
                stage=self.get_record(job_id).get("stage", "report"),
                message="Job cancelled by user before completion",
            )
            return
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["status"] = "completed"
            record["progress"] = 100.0
            record["stage"] = "report"
            record["stage_label"] = "处理完成"
            record["error"] = None
            record["resume_stage"] = None
            record["cancel_requested"] = False
            revision = record.get("revision")
            if isinstance(revision, dict):
                revision["status"] = "completed"
                revision["completed_at"] = utc_now()
                record["revision"] = revision
            record["finished_at"] = utc_now()
            checkpoints = record.get("checkpoints", {})
            checkpoints["report"] = {"status": "completed", "at": utc_now(), "data": {}}
            record["checkpoints"] = checkpoints
            self._persist_locked(job_id, record)
        self.append_log(job_id, "Job completed successfully", level="info", stage="report")

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock(job_id):
            record = self.get_record(job_id)
            if record["status"] in {"completed", "failed", "cancelled", "interrupted"}:
                raise JobStateError("Job is already terminal and cannot be cancelled")
            if record.get("cancel_requested"):
                return record
            record["cancel_requested"] = True
            record["status"] = "cancelling"
            self._persist_locked(job_id, record)
            future = self._futures.get(job_id)
            cancelled_before_start = bool(future and future.cancel())
        self.append_log(job_id, "Cancellation requested by user", level="warning")
        if cancelled_before_start:
            self.mark_cancelled(
                job_id, stage=record.get("stage", "queued"), message="Job cancelled before worker start"
            )
        return self.get_record(job_id)

    def mark_cancelled(self, job_id: str, *, stage: str, message: str) -> None:
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["status"] = "cancelled"
            record["error"] = {
                "stage": stage,
                "message": message,
                "details": "",
                "type": "JobCancelled",
                "at": utc_now(),
            }
            record["finished_at"] = utc_now()
            record["resume_stage"] = stage if stage in STAGE_INDEX else suggested_resume_stage(record)
            revision = record.get("revision")
            if isinstance(revision, dict):
                revision["status"] = "cancelled"
                record["revision"] = revision
            self._persist_locked(job_id, record)

    def register_artifact(self, job_id: str, key: str, relative_path: str | Path | None = None) -> None:
        if key not in ARTIFACT_DEFINITIONS and key != "source":
            return
        with self._lock(job_id):
            record = self.get_record(job_id)
            root = self.job_dir(job_id)
            if relative_path is None:
                if key == "source":
                    relative_path = record["source"]["stored_name"]
                else:
                    relative_path = ARTIFACT_DEFINITIONS[key][0]
            path = resolve_within(root, relative_path)
            if not path.is_file():
                return
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                return
            artifacts = record.get("artifacts", {})
            artifacts[key] = {
                "path": relative,
                "size": path.stat().st_size,
                "url": f"/api/jobs/{job_id}/artifacts/{key}",
                "updated_at": utc_now(),
            }
            record["artifacts"] = artifacts
            self._persist_locked(job_id, record)

    def artifact_path(self, job_id: str, artifact_key: str) -> ArtifactPath:
        artifact_key = ARTIFACT_ALIASES.get(artifact_key, artifact_key)
        if artifact_key == "source":
            record = self.get_record(job_id)
            relative = record["source"]["stored_name"]
            media_type = f"video/{Path(relative).suffix.lstrip('.').lower()}"
            download_name = record["source"]["original_name"]
        elif artifact_key in ARTIFACT_DEFINITIONS:
            relative, media_type = ARTIFACT_DEFINITIONS[artifact_key]
            download_name = f"AI-Video-Dubber-{relative}"
        else:
            raise JobNotFoundError("Unknown artifact")
        root = self.job_dir(job_id)
        path = resolve_within(root, relative)
        if not path.is_file():
            raise JobNotFoundError(f"Artifact is not available: {artifact_key}")
        return ArtifactPath(path=path, media_type=media_type, download_name=download_name)

    def source_path(self, job_id: str) -> Path:
        return self.artifact_path(job_id, "source").path

    def get_translations(self, job_id: str) -> dict[str, Any]:
        record = self.get_record(job_id)
        root = self.job_dir(job_id)
        lines = self._load_any_lines(job_id)
        line_map = {line.id: line for line in lines}
        translations_path = root / "translations.json"
        if translations_path.is_file():
            data = read_json(translations_path, {})
            if isinstance(data, list):
                data = {"segments": data}
        else:
            lines = self._load_any_lines(job_id)
            data = {
                "target_language": record["options"]["target_language"],
                "segments": [
                    {
                        "id": line.id,
                        "source_text": line.source_text,
                        "translation": line.translation,
                        "start": line.start,
                        "end": line.end,
                        "speaker_id": line.speaker_id,
                    }
                    for line in lines
                ],
            }
        if not isinstance(data, dict):
            raise JobStateError("translations.json has an unsupported format")
        raw_segments = data.get("segments", [])
        enriched = []
        for entry in raw_segments:
            if not isinstance(entry, dict):
                continue
            line = line_map.get(str(entry.get("id")))
            if line is not None:
                merged = line.model_dump(mode="json")
                for editable_field in (
                    "source_text",
                    "translation",
                    "speaker_id",
                    "reference_audio",
                    "reference_text",
                ):
                    if editable_field in entry:
                        merged[editable_field] = entry[editable_field]
                entry = merged
            enriched.append(entry)
        data["segments"] = enriched
        data["can_edit"] = record["status"] not in {"queued", "running", "cancelling"}
        data["job_status"] = record["status"]
        data["resume_stage"] = record.get("resume_stage")
        data["edited_at"] = record.get("translations_edited_at")
        data["revision"] = record.get("revision")
        data["revision_count"] = record.get("revision_count", 0)
        return data

    def update_translations(self, job_id: str, payload: Any) -> dict[str, Any]:
        record = self.get_record(job_id)
        if record["status"] in {"queued", "running"}:
            raise JobStateError("Stop or wait for the current worker before editing translations")
        lines = self._load_any_lines(job_id)
        if not lines:
            raise JobStateError("Translations are not available before ASR completes")
        valid_ids = {line.id for line in lines}
        existing: dict[str, str] = {}
        translations_path = self.job_dir(job_id) / "translations.json"
        if translations_path.is_file():
            current = read_json(translations_path, {})
            for entry in self._translation_entries(current):
                if entry.get("id") and entry.get("translation") is not None:
                    existing[str(entry["id"])] = str(entry["translation"])
        for line in lines:
            if line.translation:
                existing.setdefault(line.id, line.translation)

        updates = self._parse_translation_update(payload)
        unknown = set(updates) - valid_ids
        if unknown:
            raise JobStateError(f"Unknown segment IDs: {', '.join(sorted(unknown))}")
        for segment_id, text in updates.items():
            if not text.strip():
                raise JobStateError(f"Translation for {segment_id} cannot be empty")
            if len(text) > 20_000:
                raise JobStateError(f"Translation for {segment_id} is too long")
            existing[segment_id] = text.strip()

        segments = []
        for line in lines:
            segments.append(
                {
                    "id": line.id,
                    "source_text": line.source_text,
                    "translation": existing.get(line.id, line.translation),
                    "start": line.start,
                    "end": line.end,
                    "speaker_id": line.speaker_id,
                }
            )
        now = utc_now()
        write_json_atomic(
            translations_path,
            {
                "schema_version": 1,
                "target_language": record["options"]["target_language"],
                "updated_at": now,
                "segments": segments,
            },
        )
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["translations_edited_at"] = now
            record["manual_edit_pending"] = True
            record["resume_stage"] = "tts"
            self._persist_locked(job_id, record)
        self.append_log(
            job_id,
            f"Translations updated ({len(updates)} changed); resume from TTS to regenerate affected audio",
            stage="translate",
        )
        return self.get_translations(job_id)

    @staticmethod
    def _validate_speaker_id(value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
            raise JobStateError("speaker_id must contain only letters, digits, dot, underscore or hyphen")
        return value

    def _normalize_reference_path(self, job_id: str, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        root = self.job_dir(job_id)
        path = resolve_within(root, value.strip())
        if not path.is_file():
            raise JobStateError(f"Reference audio does not exist: {value}")
        if path.suffix.lower() not in {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}:
            raise JobStateError("Reference must be an audio file")
        return path.relative_to(root).as_posix()

    def _write_edited_lines(self, job_id: str, record: dict[str, Any], lines: list[Any]) -> None:
        now = utc_now()
        payload = {
            "schema_version": 2,
            "target_language": record["options"]["target_language"],
            "updated_at": now,
            "segments": [line.model_dump(mode="json") for line in lines],
        }
        write_json_atomic(self.job_dir(job_id) / "segments.json", payload)
        write_json_atomic(self.job_dir(job_id) / "translations.json", payload)

    def revise(self, job_id: str, payload: Any) -> dict[str, Any]:
        record = self.get_record(job_id)
        if record["status"] in {"queued", "running", "cancelling"}:
            raise JobStateError("Wait for the active worker or cancel it before creating a revision")
        if not isinstance(payload, dict):
            raise JobStateError("Revision request must be a JSON object")
        lines = self._load_any_lines(job_id)
        if not lines:
            raise JobStateError("No ASR segments are available for revision")
        by_id = {line.id: line for line in lines}
        edits = payload.get("segments", []) or []
        if not isinstance(edits, list):
            raise JobStateError("segments must be a list")
        retranslate_ids = set(payload.get("retranslate_ids", []) or [])
        tts_ids = set(payload.get("regenerate_tts_ids", []) or []) | retranslate_ids
        align_only = bool(payload.get("align_only", False))
        reason = str(payload.get("reason") or "Manual correction").strip()[:500]
        for segment_id in retranslate_ids | tts_ids:
            if segment_id not in by_id:
                raise JobStateError(f"Unknown segment ID: {segment_id}")

        changed: set[str] = set()
        prepared_edits: list[dict[str, Any]] = []
        for edit in edits:
            if not isinstance(edit, dict):
                raise JobStateError("Each segment edit must be an object")
            segment_id = str(edit.get("id", ""))
            line = by_id.get(segment_id)
            if line is None:
                raise JobStateError(f"Unknown segment ID: {segment_id}")
            prepared: dict[str, Any] = {"id": segment_id}
            if "source_text" in edit and edit["source_text"] is not None:
                text = str(edit["source_text"]).strip()
                if not text or len(text) > 20_000:
                    raise JobStateError(f"source_text for {segment_id} must be 1-20000 characters")
                prepared["source_text"] = text
            if "translation" in edit and edit["translation"] is not None:
                text = str(edit["translation"]).strip()
                if not text or len(text) > 20_000:
                    raise JobStateError(f"translation for {segment_id} must be 1-20000 characters")
                prepared["translation"] = text
            if "speaker_id" in edit and edit["speaker_id"] is not None:
                prepared["speaker_id"] = self._validate_speaker_id(str(edit["speaker_id"]))
            if "reference_audio" in edit:
                prepared["reference_audio"] = self._normalize_reference_path(
                    job_id, edit.get("reference_audio")
                )
            if "reference_text" in edit and edit["reference_text"] is not None:
                prepared["reference_text"] = str(edit["reference_text"]).strip()[:20_000]
            if len(prepared) > 1:
                prepared_edits.append(prepared)
                changed.add(segment_id)

        if align_only:
            retranslate_ids.clear()
            tts_ids.clear()
        elif changed:
            tts_ids |= changed
        if not prepared_edits and not retranslate_ids and not tts_ids and not align_only:
            raise JobStateError("No edits or regeneration targets were provided")

        version = self._snapshot_version(job_id, reason=reason, selected_ids=sorted(tts_ids))
        for edit in prepared_edits:
            line = by_id[edit["id"]]
            if "source_text" in edit:
                if line.asr_source_text is None:
                    line.asr_source_text = line.source_text
                line.source_text = edit["source_text"]
                line.source_edited = True
            if "translation" in edit:
                line.translation = edit["translation"]
                line.translation_edited = True
            if "speaker_id" in edit:
                line.speaker_id = edit["speaker_id"]
                line.speaker_edited = True
            if "reference_audio" in edit:
                line.reference_audio = edit["reference_audio"]
                line.reference_override = edit["reference_audio"] is not None
            if "reference_text" in edit:
                line.reference_text = edit["reference_text"] or None

        revision_seq = int(record.get("revision_count", 0)) + 1
        for line in lines:
            if line.id in tts_ids or line.id in retranslate_ids:
                line.revision = revision_seq
                if line.id in tts_ids:
                    line.retries = 0
        self._write_edited_lines(job_id, record, lines)
        if align_only:
            write_json_atomic(
                self.job_dir(job_id) / "tts.json",
                {
                    "schema_version": 2,
                    "updated_at": utc_now(),
                    "segments": [line.model_dump(mode="json") for line in lines],
                },
            )
        with self._lock(job_id):
            current = self.get_record(job_id)
            current["revision_count"] = revision_seq
            current["revision"] = {
                "revision_seq": revision_seq,
                "created_at": utc_now(),
                "reason": reason,
                "selected_ids": sorted(tts_ids | retranslate_ids),
                "retranslate_ids": sorted(retranslate_ids),
                "force_tts_ids": sorted(tts_ids),
                "align_only": align_only,
                "status": "queued",
                "version_snapshot": version["version"],
            }
            current["revision_pending"] = True
            current["manual_edit_pending"] = False
            current["resume_stage"] = "align" if align_only else "tts"
            self._persist_locked(job_id, current)
        self.append_log(
            job_id,
            f"Revision {revision_seq} prepared: {len(prepared_edits)} edited, "
            f"{len(tts_ids)} TTS regeneration(s), snapshot {version['version']}",
            stage="translate",
        )
        stage = "align" if align_only else "tts"
        resumed = self.resume(job_id, stage, preserve_audio_history=True)
        return {
            "job_id": job_id,
            "status": resumed["status"],
            "stage": resumed["stage"],
            "revision": resumed.get("revision"),
            "version_snapshot": version,
        }

    def _snapshot_version(self, job_id: str, *, reason: str, selected_ids: list[str]) -> dict[str, Any]:
        root = self.job_dir(job_id)
        record = self.get_record(job_id)
        version_number = int(record.get("version_seq", 0)) + 1
        version_name = f"v{version_number:03d}"
        version_dir = root / "versions" / version_name
        if version_dir.exists():
            raise JobStateError(f"Version directory already exists: {version_name}")
        version_dir.mkdir(parents=True)
        copied: list[dict[str, Any]] = []
        for filename in (
            "job.json",
            "timeline.json",
            "report.json",
            "quality_report.json",
            "quality_report.md",
            "translations.json",
            "segments.json",
            "tts.json",
            "references.json",
            "subtitle_info.json",
            "mix.json",
            "output_probe.json",
        ):
            source = root / filename
            if source.is_file():
                shutil.copy2(source, version_dir / filename)
                copied.append({"name": filename, "size": source.stat().st_size, "operation": "copy"})
        for filename in (
            "output_dubbed.mp4",
            "output_en.srt",
            "output_en.ass",
            "output_bilingual.srt",
        ):
            source = root / filename
            if source.is_file():
                shutil.move(str(source), str(version_dir / filename))
                copied.append(
                    {"name": filename, "size": (version_dir / filename).stat().st_size, "operation": "move"}
                )
        metadata = {
            "version": version_name,
            "version_number": version_number,
            "created_at": utc_now(),
            "reason": reason,
            "selected_ids": selected_ids,
            "source_status": record.get("status"),
            "source_revision": record.get("revision_count", 0),
            "files": copied,
        }
        write_json_atomic(version_dir / "version.json", metadata)
        history_path = root / "history.json"
        history = read_json(history_path, [])
        if not isinstance(history, list):
            history = []
        history.append(metadata)
        write_json_atomic(history_path, history)
        with self._lock(job_id):
            current = self.get_record(job_id)
            current["version_seq"] = version_number
            self._persist_locked(job_id, current)
        return metadata

    def list_versions(self, job_id: str) -> dict[str, Any]:
        record = self.get_record(job_id)
        root = self.job_dir(job_id)
        history = read_json(root / "history.json", [])
        versions = copy.deepcopy(history) if isinstance(history, list) else []
        for version in versions:
            name = version.get("version")
            directory = root / "versions" / str(name)
            downloads = {}
            for key, filename in ARTIFACT_DEFINITIONS.items():
                path = directory / filename[0]
                if path.is_file():
                    downloads[key] = {
                        "size": path.stat().st_size,
                        "url": f"/api/jobs/{job_id}/versions/{name}/artifacts/{key}",
                    }
            if (directory / "version.json").is_file():
                downloads["metadata"] = {
                    "size": (directory / "version.json").stat().st_size,
                    "url": f"/api/jobs/{job_id}/versions/{name}/artifacts/metadata",
                }
            version["downloads"] = downloads
        return {
            "job_id": job_id,
            "current_revision": record.get("revision_count", 0),
            "version_seq": record.get("version_seq", 0),
            "versions": versions,
        }

    def version_artifact_path(self, job_id: str, version: str, artifact_key: str) -> ArtifactPath:
        if not re.fullmatch(r"v\d{3,4}", version):
            raise JobNotFoundError("Unknown version")
        if artifact_key == "metadata":
            filename, media_type = "version.json", "application/json; charset=utf-8"
        elif artifact_key in ARTIFACT_DEFINITIONS:
            filename, media_type = ARTIFACT_DEFINITIONS[artifact_key]
        else:
            raise JobNotFoundError("Unknown version artifact")
        root = self.job_dir(job_id)
        directory = resolve_within(root / "versions", version)
        path = resolve_within(directory, filename)
        if not path.is_file():
            raise JobNotFoundError("Version artifact is not available")
        return ArtifactPath(
            path=path,
            media_type=media_type,
            download_name=f"{version}-AI-Video-Dubber-{filename}",
        )

    def get_speakers(self, job_id: str) -> dict[str, Any]:
        record = self.get_record(job_id)
        lines = self._load_any_lines(job_id)
        if not lines:
            raise JobStateError("Speaker information is not available before ASR")
        references_data = self.job_dir(job_id) / "references.json"
        references_doc = read_json(references_data, {}) if references_data.is_file() else {}
        references = references_doc.get("references", []) if isinstance(references_doc, dict) else []
        reference_map = {
            item.get("speaker_id"): item
            for item in references
            if isinstance(item, dict) and item.get("speaker_id")
        }
        groups: dict[str, list[Any]] = {}
        for line in lines:
            groups.setdefault(line.speaker_id, []).append(line)
        speakers = []
        for speaker_id, speaker_lines in sorted(groups.items()):
            first = speaker_lines[0]
            reference = reference_map.get(speaker_id, {})
            speakers.append(
                {
                    "speaker_id": speaker_id,
                    "segment_ids": [line.id for line in speaker_lines],
                    "reference_audio": first.reference_audio or reference.get("path"),
                    "reference_text": first.reference_text or reference.get("reference_text", ""),
                    "reference_start": first.reference_start or reference.get("start"),
                    "reference_end": first.reference_end or reference.get("end"),
                    "reference_override": any(line.reference_override for line in speaker_lines),
                    "warnings": reference.get("warnings", []),
                }
            )
        available = []
        references_dir = self.job_dir(job_id) / "references"
        if references_dir.is_dir():
            for path in sorted(references_dir.rglob("*")):
                if path.is_file() and path.suffix.lower() in {".wav", ".mp3", ".m4a", ".flac", ".ogg"}:
                    available.append(
                        {
                            "path": path.relative_to(self.job_dir(job_id)).as_posix(),
                            "size": path.stat().st_size,
                        }
                    )
        from dubber.references import audit_references

        return {
            "job_id": job_id,
            "can_edit": record["status"] not in {"queued", "running", "cancelling"},
            "speakers": speakers,
            "available_references": available,
            "audit": audit_references(lines),
        }

    def update_speakers(self, job_id: str, payload: Any) -> dict[str, Any]:
        record = self.get_record(job_id)
        if record["status"] in {"queued", "running", "cancelling"}:
            raise JobStateError("Wait for the active worker before editing speakers")
        if not isinstance(payload, dict) or not isinstance(payload.get("speakers"), dict):
            raise JobStateError("speakers must be an object keyed by speaker_id")
        lines = self._load_any_lines(job_id)
        groups = {line.speaker_id for line in lines}
        updates = payload["speakers"]
        for speaker_id, mapping in updates.items():
            if speaker_id not in groups:
                raise JobStateError(f"Unknown speaker_id: {speaker_id}")
            if not isinstance(mapping, dict):
                raise JobStateError(f"Mapping for {speaker_id} must be an object")
            reference_audio = (
                self._normalize_reference_path(job_id, mapping.get("reference_audio"))
                if "reference_audio" in mapping
                else None
            )
            reference_text = mapping.get("reference_text")
            for line in lines:
                if line.speaker_id != speaker_id:
                    continue
                if "reference_audio" in mapping:
                    if reference_audio != line.reference_audio:
                        line.reference_start = None
                        line.reference_end = None
                    line.reference_audio = reference_audio
                    line.reference_override = reference_audio is not None
                if reference_text is not None:
                    line.reference_text = str(reference_text).strip()[:20_000] or None
                line.speaker_edited = True
        self._write_edited_lines(job_id, record, lines)
        references_path = self.job_dir(job_id) / "references.json"
        document = read_json(references_path, {}) if references_path.is_file() else {}
        if not isinstance(document, dict):
            document = {}
        entries = document.get("references", [])
        if not isinstance(entries, list):
            entries = []
        by_speaker = {item.get("speaker_id"): item for item in entries if isinstance(item, dict)}
        for speaker_id in updates:
            line = next(line for line in lines if line.speaker_id == speaker_id)
            entry = by_speaker.get(speaker_id)
            if entry is None:
                entry = {"speaker_id": speaker_id}
                entries.append(entry)
                by_speaker[speaker_id] = entry
            entry.update(
                {
                    "path": line.reference_audio,
                    "reference_text": line.reference_text or "",
                    "manual_override": True,
                    "updated_at": utc_now(),
                }
            )
        document["references"] = entries
        document["updated_at"] = utc_now()
        from dubber.references import audit_references

        document["audit"] = audit_references(lines)
        write_json_atomic(references_path, document)
        self.append_log(
            job_id, f"Speaker/reference mappings updated: {', '.join(updates)}", stage="references"
        )
        return self.get_speakers(job_id)

    def upload_reference(
        self,
        job_id: str,
        speaker_id: str,
        temporary_path: Path,
    ) -> dict[str, Any]:
        from dubber.media import ffmpeg_binary, probe_media, run_command

        speakers = self.get_speakers(job_id)
        current = next((item for item in speakers["speakers"] if item["speaker_id"] == speaker_id), None)
        if current is None:
            raise JobStateError(f"Unknown speaker_id: {speaker_id}")
        media = probe_media(temporary_path, require_video=False, require_audio=True)
        if not media.has_audio:
            raise JobStateError("Reference upload has no audio track")
        output = self.job_dir(job_id) / "references" / f"custom_{uuid.uuid4().hex}.wav"
        output.parent.mkdir(parents=True, exist_ok=True)
        run_command(
            [
                ffmpeg_binary(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                temporary_path,
                "-vn",
                "-ac",
                "1",
                "-ar",
                "24000",
                "-c:a",
                "pcm_s16le",
                output,
            ],
            stage="references",
        )
        relative = output.relative_to(self.job_dir(job_id)).as_posix()
        return self.update_speakers(
            job_id,
            {
                "speakers": {
                    speaker_id: {
                        "reference_audio": relative,
                        "reference_text": current.get("reference_text") or "",
                    }
                }
            },
        )

    def segment_audio_path(self, job_id: str, segment_id: str, kind: str) -> ArtifactPath:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", segment_id):
            raise JobNotFoundError("Unknown segment")
        if kind not in {"source", "tts", "processed", "reference"}:
            raise JobNotFoundError("Unknown audio kind")
        line = next((item for item in self._load_any_lines(job_id) if item.id == segment_id), None)
        if line is None:
            raise JobNotFoundError("Segment not found")
        root = self.job_dir(job_id)
        if kind == "source":
            output = root / "audition" / f"{segment_id}_source.wav"
            if not output.is_file():
                from dubber.media import extract_reference

                vocals = None
                separation_path = root / "separation.json"
                if separation_path.is_file():
                    info = read_json(separation_path, {})
                    if info.get("vocals_path"):
                        candidate = root / info["vocals_path"]
                        if candidate.is_file():
                            vocals = candidate
                if vocals is None:
                    vocals = self.source_path(job_id)
                output.parent.mkdir(parents=True, exist_ok=True)
                extract_reference(vocals, output, line.start, line.end)
            path = output
        else:
            relative = {
                "tts": line.tts_audio,
                "processed": line.processed_audio,
                "reference": line.reference_audio,
            }[kind]
            if not relative:
                raise JobNotFoundError(f"{kind} audio is not available for this segment")
            path = resolve_within(root, relative)
        if not path.is_file():
            raise JobNotFoundError("Audio file is missing")
        return ArtifactPath(
            path=path,
            media_type="audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg",
            download_name=f"{segment_id}_{kind}{path.suffix.lower()}",
        )

    @staticmethod
    def _translation_entries(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [entry for entry in data if isinstance(entry, dict)]
        if isinstance(data, dict):
            raw = data.get("segments", data.get("translations", data.get("lines")))
            if isinstance(raw, list):
                return [entry for entry in raw if isinstance(entry, dict)]
            if isinstance(raw, dict):
                return [
                    {"id": key, "translation": value} for key, value in raw.items() if isinstance(value, str)
                ]
        return []

    @staticmethod
    def _parse_translation_update(payload: Any) -> dict[str, str]:
        raw = payload
        if isinstance(payload, dict):
            raw = payload.get("translations", payload.get("segments", payload))
        updates: dict[str, str] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key in {"segments", "translations"}:
                    continue
                if isinstance(value, dict):
                    value = value.get("translation", value.get("text"))
                if not isinstance(value, str):
                    raise JobStateError(f"Translation for {key} must be a string")
                updates[str(key)] = value
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    raise JobStateError("Each translation update must be an object")
                segment_id = entry.get("id")
                text = entry.get("translation", entry.get("text"))
                if not isinstance(segment_id, str) or not segment_id:
                    raise JobStateError("Translation entry is missing id")
                if not isinstance(text, str):
                    raise JobStateError(f"Translation for {segment_id} must be a string")
                if segment_id in updates:
                    raise JobStateError(f"Duplicate translation ID: {segment_id}")
                updates[segment_id] = text
        else:
            raise JobStateError("Translations must be a list or an id-to-text object")
        if not updates:
            raise JobStateError("No translations were provided")
        return updates

    def _load_any_lines(self, job_id: str) -> list[Any]:
        from dubber.models import Line

        root = self.job_dir(job_id)
        for filename in ("timeline.json", "tts.json", "segments.json"):
            path = root / filename
            if not path.is_file():
                continue
            data = read_json(path, {})
            raw_lines = data.get("segments", []) if isinstance(data, dict) else data
            if isinstance(raw_lines, list):
                return [Line.model_validate(entry) for entry in raw_lines if isinstance(entry, dict)]
        return []

    def resume(
        self,
        job_id: str,
        from_stage: str | None = None,
        *,
        preserve_audio_history: bool = False,
    ) -> dict[str, Any]:
        record = self.get_record(job_id)
        if record["status"] in {"queued", "running"}:
            raise JobStateError("Job is already queued or running")
        try:
            requested = normalize_stage(from_stage)
        except ValueError as exc:
            raise JobStateError(str(exc)) from exc
        stage = requested or suggested_resume_stage(record)
        if stage not in STAGE_INDEX:
            stage = first_incomplete_stage(record)
        if record["status"] == "completed" and requested is None:
            raise JobStateError("Job is already completed; specify an explicit stage to rerun")

        self._invalidate_for_resume(job_id, stage, preserve_audio_history=preserve_audio_history)
        with self._lock(job_id):
            record = self.get_record(job_id)
            record["last_error"] = record.get("error")
            record["error"] = None
            record["status"] = "queued"
            record["stage"] = stage
            record["stage_label"] = next(
                (item["label"] for item in self.stages if item["name"] == stage), stage
            )
            record["progress"] = stage_progress(stage, 0.0)
            record["finished_at"] = None
            record["resume_stage"] = None
            record["cancel_requested"] = False
            record["quality_summary"] = None
            checkpoints = record.get("checkpoints", {})
            for name in STAGE_NAMES[STAGE_INDEX[stage] :]:
                checkpoints.pop(name, None)
            record["checkpoints"] = checkpoints
            existing_artifacts = record.get("artifacts", {})
            record["artifacts"] = {
                key: value
                for key, value in existing_artifacts.items()
                if (self.job_dir(job_id) / value.get("path", "")).is_file()
            }
            self._persist_locked(job_id, record)
        self.append_log(job_id, f"Resume requested from stage: {stage}", stage=stage)
        self._submit(job_id)
        return self.get_record(job_id)

    def _invalidate_for_resume(
        self, job_id: str, stage: str, *, preserve_audio_history: bool = False
    ) -> None:
        root = self.job_dir(job_id)
        index = STAGE_INDEX[stage]

        def unlink(relative: str) -> None:
            path = root / relative
            try:
                if path.is_file() or path.is_symlink():
                    path.unlink()
            except OSError:
                pass

        def remove_tree(relative: str) -> None:
            path = root / relative
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)

        unlink("report.json")
        unlink("quality_report.json")
        unlink("quality_report.md")
        if index <= STAGE_INDEX["render"]:
            unlink("output_dubbed.mp4")
            unlink("decode_validation.json")
            unlink("output_probe.json")
        if index <= STAGE_INDEX["subtitles"]:
            for name in ("output_en.srt", "output_en.ass", "output_bilingual.srt"):
                unlink(name)
            remove_tree("fonts")
        if index <= STAGE_INDEX["mix"]:
            unlink("mixed_audio.wav")
        if index <= STAGE_INDEX["align"]:
            unlink("timeline.json")
            unlink("dubbed_vocals.wav")
            unlink("silence.json")
            if not preserve_audio_history:
                remove_tree("aligned")
        if index <= STAGE_INDEX["tts"]:
            unlink("tts.json")
        if index <= STAGE_INDEX["translate"]:
            unlink("translations.json")
        if index <= STAGE_INDEX["references"]:
            unlink("references.json")
            remove_tree("references")
        if index <= STAGE_INDEX["asr"]:
            unlink("segments.json")
        if index <= STAGE_INDEX["separate"]:
            unlink("separation.json")
            remove_tree("separated")
        if index <= STAGE_INDEX["extract"]:
            unlink("source.wav")

    def _recover_interrupted_jobs(self) -> None:
        if not self.settings.jobs_dir.is_dir():
            return
        for root in sorted(self.settings.jobs_dir.iterdir()):
            if not root.is_dir() or not JOB_ID_PATTERN.fullmatch(root.name):
                continue
            record_path = root / "job.json"
            if not record_path.is_file():
                continue
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if record.get("status") not in {"queued", "running", "cancelling"}:
                continue
            stage = first_incomplete_stage(record)
            was_cancelled = bool(record.get("cancel_requested"))
            record["status"] = "cancelled" if was_cancelled else "interrupted"
            record["error"] = {
                "stage": stage,
                "message": (
                    "Job was cancelled before the worker stopped; completed checkpoints are preserved."
                    if was_cancelled
                    else "Server restarted or the worker stopped while this job was active. "
                    "Completed checkpoints are preserved; resume from the suggested stage."
                ),
                "details": "",
                "type": "JobCancelled" if was_cancelled else "ProcessRecovery",
                "at": utc_now(),
            }
            record["resume_stage"] = stage
            record["finished_at"] = utc_now()
            write_json_atomic(record_path, record)
            try:
                self.append_log(
                    root.name,
                    f"Recovered interrupted job after process restart; resume from {stage}",
                    level="warning",
                    stage=stage,
                )
            except JobNotFoundError:
                pass

    def job_view(self, job_id: str, after: int = 0) -> dict[str, Any]:
        record = self.get_record(job_id)
        all_logs = record.get("logs", [])
        try:
            after = max(0, int(after))
        except (TypeError, ValueError):
            after = 0
        visible = [entry for entry in all_logs if int(entry.get("seq", 0)) > after]
        next_cursor = visible[-1]["seq"] if visible else after
        if next_cursor > record.get("log_total", 0):
            next_cursor = record.get("log_total", 0)
        record["logs"] = visible
        record["next_log_cursor"] = next_cursor
        record["log_cursor_floor"] = record.get("log_offset", 0)
        record["stages"] = []
        current_index = STAGE_INDEX.get(record.get("stage", ""), -1)
        for index, stage in enumerate(self.stages):
            checkpoint = record.get("checkpoints", {}).get(stage["name"], {})
            state = checkpoint.get("status") if checkpoint else None
            if state != "completed":
                if record.get("status") == "completed" or index < current_index:
                    state = "completed"
                elif index == current_index and record.get("status") in {"running", "queued", "cancelling"}:
                    state = "active"
                elif checkpoint.get("status") == "failed":
                    state = "failed"
                else:
                    state = "pending"
            item = dict(stage)
            item["state"] = state
            record["stages"].append(item)
        record["suggested_resume_stage"] = suggested_resume_stage(record)
        record["server_time"] = utc_now()
        return record
