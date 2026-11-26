from __future__ import annotations

import json
import logging
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile

from dubber.adapters.registry import AdapterRegistry
from dubber.config import Settings, load_settings
from dubber.errors import DubberError, JobNotFoundError, JobStateError, MediaValidationError
from dubber.jobs import JobManager
from dubber.media import (
    VIDEO_EXTENSIONS,
    ffmpeg_version,
    ffprobe_version,
    probe_media,
    redact_text,
)
from dubber.models import JobOptions, RevisionRequest, SpeakerMappingUpdate

logger = logging.getLogger("dubber.api")
WEB_DIR = Path(__file__).resolve().parent / "web"


class ResumeRequest(BaseModel):
    from_stage: str | None = None


def _options_from_form(form: Any, raw_options: str, settings: Settings) -> JobOptions:
    try:
        provided = json.loads(raw_options or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("options must be valid JSON") from exc
    if provided is None:
        provided = {}
    if not isinstance(provided, dict):
        raise ValueError("options JSON must be an object")

    known_fields = set(JobOptions.model_fields)
    unknown = set(provided) - known_fields
    if unknown:
        raise ValueError(f"unknown option(s): {', '.join(sorted(unknown))}")
    for key in known_fields:
        if key in provided:
            continue
        if key in form:
            value = form.get(key)
            if isinstance(value, str):
                provided[key] = value

    defaults = JobOptions.model_validate(settings.pipeline.model_dump()).model_dump()
    return JobOptions.model_validate({**defaults, **provided})


def create_app(
    settings: Settings | None = None,
    *,
    registry: AdapterRegistry | None = None,
    manager: JobManager | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    settings.ensure_directories()
    registry = registry or AdapterRegistry(settings)
    manager = manager or JobManager(settings, registry)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        manager.shutdown()

    app = FastAPI(
        title="AI-Video-Dubber-Web API",
        version="0.2.0",
        description=(
            "Async, adapter-driven video translation, dubbing, timeline alignment and subtitle rendering. "
            "Mock adapters are explicit and never used silently by the default configuration."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.registry = registry
    app.state.manager = manager

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.exception_handler(JobNotFoundError)
    async def job_not_found_handler(request: Request, exc: JobNotFoundError):
        return JSONResponse(status_code=404, content={"error": "not_found", "message": exc.message})

    @app.exception_handler(JobStateError)
    async def job_state_handler(request: Request, exc: JobStateError):
        return JSONResponse(
            status_code=409,
            content={"error": "invalid_job_state", "message": exc.message, "details": exc.details},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": "validation_error", "details": jsonable_encoder(exc.errors())},
        )

    @app.get("/api/health", tags=["system"])
    def health() -> dict[str, Any]:
        health_data = registry.health()
        warnings = registry.warnings(health_data)
        ffmpeg = ffmpeg_version()
        ffprobe = ffprobe_version()
        if not ffmpeg or not ffprobe:
            warnings.append("FFmpeg/ffprobe is missing or not executable; media jobs cannot run")
        defaults = JobOptions.model_validate(settings.pipeline.model_dump()).model_dump(mode="json")
        return {
            "status": "ok" if ffmpeg and ffprobe else "degraded",
            "service": "AI-Video-Dubber-Web",
            "version": "0.2.0",
            "ffmpeg": ffmpeg,
            "ffprobe": ffprobe,
            "adapters": health_data,
            "warnings": warnings,
            "defaults": defaults,
            "limits": {
                "max_upload_bytes": settings.server.max_upload_mb * 1024 * 1024,
                "max_upload_mb": settings.server.max_upload_mb,
                "max_duration_seconds": settings.server.max_duration_seconds,
                "max_concurrent_jobs": settings.server.max_concurrent_jobs,
                "allowed_extensions": sorted(VIDEO_EXTENSIONS),
            },
            "credentials": {
                settings.adapters.openai_compatible.api_key_env: bool(
                    __import__("os").getenv(settings.adapters.openai_compatible.api_key_env)
                ),
                settings.adapters.pyannote.token_env: bool(
                    __import__("os").getenv(settings.adapters.pyannote.token_env)
                ),
            },
            "mock_default": any(
                value == "mock"
                for value in (
                    settings.pipeline.separation_provider,
                    settings.pipeline.asr_provider,
                    settings.pipeline.translation_provider,
                    settings.pipeline.tts_provider,
                )
            ),
        }

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/api/jobs",
        status_code=202,
        tags=["jobs"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "options": {
                                    "type": "string",
                                    "description": (
                                        "JSON object of job options; omitted fields use server defaults"
                                    ),
                                },
                            },
                        }
                    }
                },
            }
        },
    )
    async def create_job(request: Request):
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                declared = int(content_length)
            except ValueError:
                declared = 0
            maximum = settings.server.max_upload_mb * 1024 * 1024
            if declared > maximum + 2 * 1024 * 1024:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": "file_too_large",
                        "message": f"Upload exceeds {settings.server.max_upload_mb} MiB",
                    },
                )

        upload: UploadFile | None = None
        temporary_path: Path | None = None
        try:
            form = await request.form()
            candidate = form.get("file")
            if not isinstance(candidate, UploadFile):
                return JSONResponse(
                    status_code=400, content={"error": "missing_file", "message": "file is required"}
                )
            upload = candidate
            original_name = upload.filename or "upload.mp4"
            extension = Path(original_name).suffix.lower()
            if extension not in VIDEO_EXTENSIONS:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "unsupported_extension",
                        "message": f"Unsupported video extension {extension or '(none)'}",
                        "allowed": sorted(VIDEO_EXTENSIONS),
                    },
                )
            raw_options = form.get("options") or form.get("config") or "{}"
            if not isinstance(raw_options, str):
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_options", "message": "options must be JSON text"},
                )
            try:
                options = _options_from_form(form, raw_options, settings)
            except ValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"error": "invalid_options", "details": jsonable_encoder(exc.errors())},
                )
            except ValueError as exc:
                return JSONResponse(
                    status_code=400, content={"error": "invalid_options", "message": str(exc)}
                )

            settings.uploads_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix="upload-", suffix=extension, dir=settings.uploads_dir, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                total = 0
                maximum = settings.server.max_upload_mb * 1024 * 1024
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > maximum:
                        return JSONResponse(
                            status_code=413,
                            content={
                                "error": "file_too_large",
                                "message": f"Upload exceeds {settings.server.max_upload_mb} MiB",
                            },
                        )
                    temporary.write(chunk)
            if total == 0:
                return JSONResponse(
                    status_code=400, content={"error": "empty_file", "message": "Uploaded file is empty"}
                )

            try:
                media = await run_in_threadpool(probe_media, temporary_path)
            except MediaValidationError as exc:
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_media", "message": exc.message, "details": exc.details},
                )
            if media.duration > settings.server.max_duration_seconds:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": "duration_limit",
                        "message": (
                            f"Video duration {media.duration:.1f}s exceeds the limit "
                            f"{settings.server.max_duration_seconds:.0f}s"
                        ),
                    },
                )
            record = await run_in_threadpool(
                manager.create_job,
                upload_path=temporary_path,
                original_name=original_name,
                media=media,
                options=options,
            )
            temporary_path = None
            return JSONResponse(
                status_code=202,
                content={
                    "job_id": record["id"],
                    "status": record["status"],
                    "status_url": f"/api/jobs/{record['id']}",
                    "media": media.model_dump(mode="json", exclude={"raw"}),
                    "options": options.model_dump(mode="json"),
                },
            )
        except DubberError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": "media_error", "message": exc.message, "details": exc.details},
            )
        except Exception as exc:
            logger.exception("Job upload failed")
            return JSONResponse(
                status_code=500,
                content={
                    "error": "upload_failed",
                    "message": "Upload could not be processed",
                    "details": redact_text(str(exc))[-2000:],
                },
            )
        finally:
            if upload is not None:
                try:
                    await upload.close()
                except Exception:
                    pass
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @app.get("/api/jobs/{job_id}", tags=["jobs"])
    def get_job(job_id: str, after: int = Query(default=0, ge=0)) -> dict[str, Any]:
        return manager.job_view(job_id, after=after)

    @app.get("/api/jobs/{job_id}/result", tags=["jobs"])
    def get_result(job_id: str) -> dict[str, Any]:
        record = manager.get_record(job_id)
        artifacts = record.get("artifacts", {})
        return {
            "job_id": job_id,
            "status": record["status"],
            "stage": record.get("stage"),
            "progress": record.get("progress"),
            "ready": record["status"] == "completed" and "video" in artifacts,
            "artifacts": artifacts,
            "error": record.get("error"),
            "warnings": record.get("warnings", []),
        }

    @app.get("/api/jobs/{job_id}/artifacts/{artifact_key}", tags=["jobs"])
    def download_artifact(
        job_id: str,
        artifact_key: str,
        download: bool = Query(default=False),
    ):
        artifact = manager.artifact_path(job_id, artifact_key)
        disposition = "attachment" if download else "inline"
        return FileResponse(
            artifact.path,
            media_type=artifact.media_type,
            filename=artifact.download_name,
            content_disposition_type=disposition,
            headers={"Cache-Control": "private, no-cache, max-age=0"},
        )

    @app.get("/api/jobs/{job_id}/translations", tags=["translations"])
    def get_translations(job_id: str) -> dict[str, Any]:
        return manager.get_translations(job_id)

    @app.put(
        "/api/jobs/{job_id}/translations",
        tags=["translations"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "description": (
                                'Either {"translations":[{"id":"s0001","translation":"..."}]} '
                                'or {"translations":{"s0001":"..."}}'
                            ),
                        }
                    }
                },
            }
        },
    )
    async def update_translations(job_id: str, request: Request):
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            return JSONResponse(status_code=400, content={"error": "invalid_json", "message": str(exc)})
        return await run_in_threadpool(manager.update_translations, job_id, payload)

    @app.post("/api/jobs/{job_id}/revise", tags=["revision"])
    async def revise_job(job_id: str, payload: RevisionRequest):
        data = payload.model_dump(exclude_unset=True)
        return await run_in_threadpool(manager.revise, job_id, data)

    @app.post("/api/jobs/{job_id}/cancel", tags=["jobs"])
    def cancel_job(job_id: str):
        record = manager.cancel(job_id)
        return {
            "job_id": job_id,
            "status": record["status"],
            "cancel_requested": record.get("cancel_requested", False),
        }

    @app.get("/api/jobs/{job_id}/speakers", tags=["revision"])
    def get_speakers(job_id: str):
        return manager.get_speakers(job_id)

    @app.put("/api/jobs/{job_id}/speakers", tags=["revision"])
    async def update_speakers(job_id: str, payload: SpeakerMappingUpdate):
        data = payload.model_dump(exclude_unset=True)
        return await run_in_threadpool(manager.update_speakers, job_id, data)

    @app.post("/api/jobs/{job_id}/references", tags=["revision"])
    async def upload_reference(job_id: str, request: Request):
        form = await request.form()
        speaker_id = form.get("speaker_id")
        upload = form.get("file")
        if not isinstance(speaker_id, str) or not speaker_id.strip():
            return JSONResponse(status_code=400, content={"error": "missing_speaker_id"})
        if not isinstance(upload, UploadFile):
            return JSONResponse(status_code=400, content={"error": "missing_file"})
        if upload.size and upload.size > 20 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"error": "reference_too_large"})
        suffix = Path(upload.filename or "reference.wav").suffix.lower() or ".wav"
        temporary_path = None
        try:
            settings.uploads_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix="reference-", suffix=suffix, dir=settings.uploads_dir, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                total = 0
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 20 * 1024 * 1024:
                        return JSONResponse(status_code=413, content={"error": "reference_too_large"})
                    temporary.write(chunk)
            result = await run_in_threadpool(
                manager.upload_reference, job_id, speaker_id.strip(), temporary_path
            )
            return result
        finally:
            await upload.close()
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @app.get("/api/jobs/{job_id}/segments/{segment_id}/audio", tags=["revision"])
    async def segment_audio(job_id: str, segment_id: str, kind: str = Query(default="source")):
        artifact = await run_in_threadpool(manager.segment_audio_path, job_id, segment_id, kind)
        return FileResponse(
            artifact.path,
            media_type=artifact.media_type,
            filename=artifact.download_name,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, no-cache, max-age=0"},
        )

    @app.get("/api/jobs/{job_id}/versions", tags=["revision"])
    def list_versions(job_id: str):
        return manager.list_versions(job_id)

    @app.get("/api/jobs/{job_id}/versions/{version}/artifacts/{artifact_key}", tags=["revision"])
    def download_version_artifact(
        job_id: str,
        version: str,
        artifact_key: str,
        download: bool = Query(default=False),
    ):
        artifact = manager.version_artifact_path(job_id, version, artifact_key)
        return FileResponse(
            artifact.path,
            media_type=artifact.media_type,
            filename=artifact.download_name,
            content_disposition_type="attachment" if download else "inline",
        )

    @app.post("/api/jobs/{job_id}/resume", tags=["jobs"])
    def resume_job(job_id: str, payload: ResumeRequest | None = Body(default=None)) -> dict[str, Any]:
        from_stage = payload.from_stage if payload else None
        record = manager.resume(job_id, from_stage=from_stage)
        return {
            "job_id": job_id,
            "status": record["status"],
            "stage": record["stage"],
            "progress": record["progress"],
        }

    @app.post("/api/jobs/{job_id}/retry", tags=["jobs"], include_in_schema=False)
    def retry_job(job_id: str, payload: ResumeRequest | None = Body(default=None)) -> dict[str, Any]:
        return resume_job(job_id, payload)

    @app.get("/api/jobs/{job_id}/logs", tags=["jobs"])
    def get_logs(job_id: str, after: int = Query(default=0, ge=0)) -> dict[str, Any]:
        view = manager.job_view(job_id, after=after)
        return {
            "job_id": job_id,
            "logs": view["logs"],
            "next_log_cursor": view["next_log_cursor"],
            "log_total": view["log_total"],
        }

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> HTMLResponse:
            return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"))

    return app


app = create_app()
