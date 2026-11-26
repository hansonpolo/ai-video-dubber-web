from __future__ import annotations

from pathlib import Path
from typing import Any

from dubber.jobs import utc_now
from dubber.storage import read_json, write_json_atomic


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def write_report(
    job_root: Path,
    record: dict[str, Any],
    *,
    status: str | None = None,
) -> dict[str, Any]:
    timeline_data = read_json(job_root / "timeline.json", {}) or {}
    timeline_segments = timeline_data.get("segments", []) if isinstance(timeline_data, dict) else []
    if not isinstance(timeline_segments, list):
        timeline_segments = []

    warnings = list(record.get("warnings", []))
    failures: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    for segment in timeline_segments:
        if not isinstance(segment, dict):
            continue
        segment_status = str(segment.get("status", "unknown"))
        status_counts[segment_status] = status_counts.get(segment_status, 0) + 1
        for warning in segment.get("warnings", []) or []:
            warnings.append(f"{segment.get('id')}: {warning}")
        if segment_status in {"failed", "skipped"} or segment.get("errors"):
            failures.append(
                {
                    "id": segment.get("id"),
                    "speaker_id": segment.get("speaker_id"),
                    "original_start": segment.get("start"),
                    "original_end": segment.get("end"),
                    "source_text": segment.get("source_text"),
                    "translation": segment.get("translation"),
                    "status": segment_status,
                    "errors": segment.get("errors", []),
                    "warnings": segment.get("warnings", []),
                    "deficit_seconds": segment.get("deficit"),
                    "retries": segment.get("retries"),
                }
            )

    adapters = record.get("adapters", {})
    mock_providers = []
    real_providers = []
    for kind, metadata in adapters.items():
        if not isinstance(metadata, dict):
            continue
        provider = metadata.get("provider", kind)
        entry = {"kind": kind, "provider": provider, "model": metadata.get("model")}
        if metadata.get("is_mock"):
            mock_providers.append(entry)
        else:
            real_providers.append(entry)

    options = record.get("options", {})
    for kind, provider in (
        ("separation", options.get("separation_provider")),
        ("asr", options.get("asr_provider")),
        ("diarization", options.get("diarization_provider")),
        ("translation", options.get("translation_provider")),
        ("tts", options.get("tts_provider")),
    ):
        if provider == "mock" and not any(item["kind"] == kind for item in mock_providers):
            mock_providers.append({"kind": kind, "provider": provider, "model": None})

    environment = read_json(job_root / "environment.json", {}) or {}
    outputs: dict[str, Any] = {}
    for key, artifact in record.get("artifacts", {}).items():
        if not isinstance(artifact, dict):
            continue
        path = job_root / str(artifact.get("path", ""))
        outputs[key] = {
            "path": artifact.get("path"),
            "size_bytes": path.stat().st_size if path.is_file() else artifact.get("size"),
            "available": path.is_file(),
            "url": artifact.get("url"),
        }
    for key, filename in (
        ("video", "output_dubbed.mp4"),
        ("subtitles", "output_en.srt"),
        ("ass", "output_en.ass"),
        ("bilingual_subtitles", "output_bilingual.srt"),
        ("timeline", "timeline.json"),
        ("report", "report.json"),
        ("quality_report", "quality_report.json"),
        ("quality_report_md", "quality_report.md"),
    ):
        path = job_root / filename
        if path.is_file() and key not in outputs:
            outputs[key] = {
                "path": filename,
                "size_bytes": path.stat().st_size,
                "available": True,
                "url": f"/api/jobs/{record.get('id')}/artifacts/{key}",
            }

    report_status = status or record.get("status")
    report = {
        "schema_version": 1,
        "job_id": record.get("id"),
        "status": report_status,
        "created_at": record.get("created_at"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at") or utc_now(),
        "generated_at": utc_now(),
        "source": record.get("source"),
        "media": record.get("media"),
        "parameters": options,
        "environment": environment,
        "adapters": adapters,
        "real_providers": real_providers,
        "mock_providers": mock_providers,
        "mock_used": bool(mock_providers),
        "mock_notice": (
            "One or more explicit mock adapters were used. This output is a pipeline/algorithm fixture, "
            "not a real transcription, translation, separation, voice clone, or natural dubbing result."
            if mock_providers
            else None
        ),
        "warnings": _dedupe(warnings),
        "failures": failures,
        "error": record.get("error"),
        "segments": {
            "count": len(timeline_segments),
            "status_counts": status_counts,
        },
        "alignment": {
            "validation": timeline_data.get("validation"),
            "max_tempo": timeline_data.get("max_tempo", options.get("max_tempo")),
            "allow_gap_borrowing": timeline_data.get(
                "allow_gap_borrowing", options.get("allow_gap_borrowing")
            ),
            "gap_safety": timeline_data.get("gap_safety", options.get("gap_safety")),
            "silence_detection": timeline_data.get("silence_detection"),
            "sample_rate": timeline_data.get("sample_rate"),
            "render_safety_tolerance_seconds": (timeline_data.get("track") or {}).get(
                "gap_safety_tolerance_seconds"
            ),
            "overlap_policy": "No overlap beyond a 1 ms validation tolerance; no tail truncation",
        },
        "subtitles": record.get("subtitle_info"),
        "checkpoints": record.get("checkpoints"),
        "resume_stage": record.get("resume_stage"),
        "outputs": outputs,
        "privacy": {
            "secrets_logged": False,
            "api_keys_source": "environment variables or ignored local .env only",
        },
    }
    write_json_atomic(job_root / "report.json", report)
    return report
