from __future__ import annotations

import hashlib
import json
import os
import statistics
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from dubber import __version__
from dubber.storage import read_json, write_json_atomic


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return round(ordered[index], 6)


def _tempo_histogram(values: list[float]) -> dict[str, int]:
    buckets = [
        ("1.00-1.05", 1.0, 1.05),
        ("1.05-1.10", 1.05, 1.10),
        ("1.10-1.15", 1.10, 1.15),
        ("1.15-1.25", 1.15, 1.25),
        ("1.25-1.40", 1.25, 1.40),
        ("1.40-1.60", 1.40, 1.60),
        ("1.60+", 1.60, float("inf")),
    ]
    histogram = {label: 0 for label, _, _ in buckets}
    for value in values:
        for label, lower, upper in buckets:
            if lower <= value < upper or (label == "1.00-1.05" and value == 1.0):
                histogram[label] += 1
                break
    return histogram


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=1)
def code_version() -> dict[str, Any]:
    configured = os.getenv("DUBBER_SOURCE_SHA256")
    if configured:
        return {"version": __version__, "source_sha256": configured, "git_commit": None}
    root = Path(__file__).resolve().parent.parent
    digest = hashlib.sha256()
    count = 0
    for directory in ("dubber", "scripts", "tests"):
        for path in sorted((root / directory).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {".py", ".js", ".html", ".css", ".svg", ".json"}:
                continue
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
            count += 1
    configuration_files = (
        Path("pyproject.toml"),
        Path("config.yaml"),
        Path("config.example.yaml"),
        Path("VERSION"),
        *sorted((root / "examples").glob("*.yaml")),
    )
    for relative_path in configuration_files:
        path = root / relative_path
        if path.is_file():
            digest.update(str(relative_path).encode())
            digest.update(path.read_bytes())
            count += 1
    return {
        "version": __version__,
        "source_sha256": digest.hexdigest(),
        "files_hashed": count,
        "git_commit": None,
        "note": "No Git metadata was available; source_sha256 is the code version.",
    }


def _provider_matrix(record: dict[str, Any]) -> dict[str, Any]:
    adapters = record.get("adapters", {})
    options = record.get("options", {})
    matrix: dict[str, Any] = {}
    for stage, requested_key in (
        ("separation", "separation_provider"),
        ("asr", "asr_provider"),
        ("diarization", "diarization_provider"),
        ("translation", "translation_provider"),
        ("tts", "tts_provider"),
        ("reference_selector", None),
        ("alignment", None),
    ):
        metadata = adapters.get(stage, {}) if isinstance(adapters.get(stage, {}), dict) else {}
        requested = options.get(requested_key) if requested_key else metadata.get("provider")
        if not metadata:
            status = "not_run"
        elif metadata.get("is_mock"):
            status = "mock"
        elif metadata.get("degraded") or metadata.get("provider") in {"single", "none"}:
            status = "degraded"
        else:
            status = "real"
        matrix[stage] = {
            "requested": requested,
            "actual": metadata.get("provider"),
            "model": metadata.get("model"),
            "status": status,
            "is_mock": bool(metadata.get("is_mock")),
            "degraded": bool(metadata.get("degraded") or metadata.get("provider") in {"single", "none"}),
            "details": metadata,
        }
    clone_requested = bool(options.get("clone_voice"))
    clone_used = any(
        bool(segment.get("tts_cloning_used"))
        for segment in record.get("_timeline_segments", [])
        if isinstance(segment, dict)
    )
    matrix["voice_clone"] = {
        "requested": clone_requested,
        "used": clone_used,
        "status": "used" if clone_used else "disabled" if not clone_requested else "unavailable_or_fallback",
    }
    return matrix


def _possible_bgm_interruptions(
    background: dict[str, Any], segments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not background.get("present"):
        return []
    speech = [
        (float(segment.get("start", 0)), float(segment.get("end", 0)), segment.get("id"))
        for segment in segments
        if isinstance(segment, dict) and segment.get("start") is not None and segment.get("end") is not None
    ]
    possible = []
    for silence in background.get("silence_intervals", []):
        start, end = float(silence["start"]), float(silence["end"])
        overlaps = []
        overlap_seconds = 0.0
        for speech_start, speech_end, segment_id in speech:
            overlap = max(0.0, min(end, speech_end) - max(start, speech_start))
            if overlap > 0.2:
                overlap_seconds += overlap
                overlaps.append(segment_id)
        if overlap_seconds >= 0.8 and overlaps:
            possible.append(
                {
                    "start": start,
                    "end": end,
                    "duration": round(end - start, 6),
                    "speech_overlap_seconds": round(overlap_seconds, 6),
                    "segment_ids": overlaps[:12],
                    "classification": "possible_not_proven",
                }
            )
    return possible


def build_quality_report(job_root: Path, record: dict[str, Any]) -> dict[str, Any]:
    timeline = read_json(job_root / "timeline.json", {}) or {}
    segments = timeline.get("segments", []) if isinstance(timeline, dict) else []
    if not isinstance(segments, list):
        segments = []
    decode = read_json(job_root / "decode_validation.json", {}) or {}
    background = read_json(job_root / "background_analysis.json", {}) or {}
    references_doc = read_json(job_root / "references.json", {}) or {}
    output_probe = read_json(job_root / "output_probe.json", {}) or {}
    source_media = record.get("media", {})
    options = record.get("options", {})
    validation = timeline.get("validation", {}) if isinstance(timeline, dict) else {}

    placed = [segment for segment in segments if segment.get("status") == "placed"]
    failed = [segment for segment in segments if segment.get("status") == "failed"]
    skipped = [segment for segment in segments if segment.get("status") == "skipped"]
    other = [segment for segment in segments if segment.get("status") not in {"placed", "failed", "skipped"}]
    tempos = [float(segment.get("tempo") or 1.0) for segment in placed if segment.get("tempo")]
    retried = [segment for segment in segments if int(segment.get("retries") or 0) > 0]
    before = [float(segment.get("borrow_before") or 0.0) for segment in segments]
    after = [float(segment.get("borrow_after") or 0.0) for segment in segments]
    truncated = [
        segment
        for segment in segments
        if any("truncat" in str(error).lower() for error in segment.get("errors", []) or [])
        or (
            segment.get("final_end") is not None
            and float(segment["final_end"]) > float(source_media.get("duration", 0)) + 0.001
        )
    ]
    segment_metrics = []
    for segment in segments:
        segment_metrics.append(
            {
                "id": segment.get("id"),
                "speaker_id": segment.get("speaker_id"),
                "status": segment.get("status"),
                "original_start": segment.get("start"),
                "original_end": segment.get("end"),
                "original_slot_seconds": (
                    round(float(segment["end"]) - float(segment["start"]), 6)
                    if segment.get("start") is not None and segment.get("end") is not None
                    else None
                ),
                "tts_raw_duration": segment.get("tts_duration"),
                "processed_duration": segment.get("processed_duration"),
                "final_start": segment.get("final_start"),
                "final_end": segment.get("final_end"),
                "final_duration": (
                    round(float(segment["final_end"]) - float(segment["final_start"]), 6)
                    if segment.get("final_start") is not None and segment.get("final_end") is not None
                    else None
                ),
                "tempo": segment.get("tempo"),
                "borrow_before": segment.get("borrow_before"),
                "borrow_after": segment.get("borrow_after"),
                "retries": segment.get("retries"),
                "deficit": segment.get("deficit"),
                "reason": (segment.get("errors") or segment.get("warnings") or [None])[-1],
                "tts_provider": segment.get("tts_provider"),
                "translation_provider": segment.get("translation_provider"),
                "tts_is_mock": segment.get("tts_is_mock"),
                "translation_is_mock": segment.get("translation_is_mock"),
            }
        )

    video_duration = float(source_media.get("duration") or timeline.get("video_duration") or 0)
    output_duration = float(output_probe.get("duration") or 0)
    duration_delta = output_duration - video_duration
    duration_consistent = abs(duration_delta) <= 0.75
    streams = (
        output_probe.get("raw", {}).get("streams", []) if isinstance(output_probe.get("raw"), dict) else []
    )
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    subtitle_streams = [stream for stream in streams if stream.get("codec_type") == "subtitle"]
    bgm_silence_overlaps = _possible_bgm_interruptions(background, segments)
    subtitle_info = record.get("subtitle_info") or {}
    srt_path = job_root / "output_en.srt"
    video_path = job_root / "output_dubbed.mp4"
    timeline_path = job_root / "timeline.json"

    matrix = _provider_matrix({**record, "_timeline_segments": segments})
    if isinstance(references_doc, dict) and references_doc.get("audit"):
        matrix["reference_selector"]["audit"] = references_doc["audit"]
    mock_used = any(item.get("status") == "mock" for item in matrix.values() if isinstance(item, dict))
    technical_failures = []
    if failed:
        technical_failures.append(f"{len(failed)} failed segment(s)")
    if validation.get("overlap_count", 0):
        technical_failures.append(f"{validation.get('overlap_count')} overlap(s)")
    if truncated:
        technical_failures.append(f"{len(truncated)} possible truncation(s)")
    if decode and not decode.get("valid"):
        technical_failures.append("full decode validation failed")
    if output_probe and not duration_consistent:
        technical_failures.append("output/source duration mismatch")
    if not decode:
        technical_failures.append("full decode validation was not run")

    quality_warnings = []
    if skipped:
        quality_warnings.append(f"{len(skipped)} segment(s) were skipped; completeness is not full")
    if mock_used:
        quality_warnings.append("one or more stages used explicit Mock adapters")
    if background and not background.get("present"):
        quality_warnings.append("BGM is absent or silent in no_vocals.wav")
    if matrix["diarization"]["status"] == "degraded":
        quality_warnings.append("speaker diarization is a single-speaker fallback")
    reference_audit = matrix.get("reference_selector", {}).get("audit", {})
    if reference_audit and not reference_audit.get("valid", True):
        quality_warnings.append("speaker reference audit found overlapping or duplicated references")
    if matrix["voice_clone"]["status"] != "used":
        quality_warnings.append("voice cloning was disabled or unavailable; ordinary TTS was used")

    acceptance = "fail" if technical_failures else "conditional" if quality_warnings else "pass"
    limitations = [
        "No human listening or subjective naturalness assessment is claimed.",
        "ASR may contain character errors even when timestamps are usable.",
        "Translation adequacy, terminology, emotion and pronoun consistency require bilingual review.",
        "BGM interruption detection is a long-silence heuristic and cannot prove intentional arrangement.",
        "Fixed bottom masks/blur do not remove hard subtitles outside the configured region.",
        "No claim of voice-clone similarity is made unless a cloning adapter actually ran and was evaluated.",
    ]
    if skipped:
        limitations.append(
            "Skipped lines are absent from both English audio and subtitles; review and revise "
            "them before final delivery."
        )
    if matrix["diarization"]["status"] == "degraded":
        limitations.append(
            "Multiple speakers were not reliably separated; speaker-specific reference selection "
            "may be wrong."
        )

    source_path = job_root / record.get("source", {}).get("stored_name", "")
    quality = {
        "schema_version": 2,
        "kind": "phase2_quality_report",
        "generated_at": _now(),
        "job_id": record.get("id"),
        "revision": record.get("revision"),
        "acceptance": acceptance,
        "quality_gate": {
            "technical_failures": technical_failures,
            "warnings": quality_warnings,
            "full_completeness": not failed and not skipped and not other,
        },
        "provider_matrix": matrix,
        "alignment_metrics": {
            "total_segments": len(segments),
            "success_count": len(placed),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "other_count": len(other),
            "completeness_ratio": round(len(placed) / len(segments), 6) if segments else 1.0,
            "overlap_count": validation.get("overlap_count", 0),
            "truncation_count": len(truncated),
            "truncated_segment_ids": [segment.get("id") for segment in truncated],
            "out_of_bounds_count": len(validation.get("out_of_bounds", []) or []),
            "tempo": {
                "min": round(min(tempos), 6) if tempos else None,
                "max": round(max(tempos), 6) if tempos else None,
                "mean": round(statistics.fmean(tempos), 6) if tempos else None,
                "median": _percentile(tempos, 0.5),
                "p95": _percentile(tempos, 0.95),
                "above_1_25_count": sum(value > 1.2501 for value in tempos),
                "above_1_40_count": sum(value > 1.4001 for value in tempos),
                "distribution": _tempo_histogram(tempos),
            },
            "retranslation": {
                "retried_segment_count": len(retried),
                "retry_rate": round(len(retried) / len(segments), 6) if segments else 0.0,
                "total_retries": sum(int(segment.get("retries") or 0) for segment in segments),
            },
            "gap_borrowing": {
                "before_segment_count": sum(value > 0.0001 for value in before),
                "after_segment_count": sum(value > 0.0001 for value in after),
                "before_seconds": round(sum(before), 6),
                "after_seconds": round(sum(after), 6),
                "total_seconds": round(sum(before) + sum(after), 6),
            },
            "min_actual_gap_seconds": validation.get("min_gap_seconds"),
            "actual_placement_repairs": {
                "segment_count": sum(
                    float(segment.get("actual_shift_seconds") or 0) > 0 for segment in segments
                ),
                "total_shift_seconds": round(
                    sum(float(segment.get("actual_shift_seconds") or 0) for segment in segments), 6
                ),
                "details": (timeline.get("track") or {}).get("placement_repairs", []),
            },
            "overlap_tolerance_seconds": validation.get("tolerance_seconds"),
            "segments": segment_metrics,
        },
        "media_validation": {
            "full_decode": decode,
            "video_file_exists": video_path.is_file(),
            "timeline_file_exists": timeline_path.is_file(),
            "srt_file_exists": srt_path.is_file(),
            "srt_size_bytes": srt_path.stat().st_size if srt_path.is_file() else 0,
            "subtitle_count": subtitle_info.get("subtitle_count"),
            "subtitle_mode": options.get("subtitle_mode"),
            "output_duration_seconds": output_duration,
            "source_duration_seconds": video_duration,
            "duration_delta_seconds": round(duration_delta, 6),
            "duration_tolerance_seconds": 0.75,
            "duration_consistent": duration_consistent,
            "audio_stream_count": len(audio_streams),
            "subtitle_stream_count": len(subtitle_streams),
            "audio_present": bool(audio_streams),
            "background": background,
            "possible_bgm_interruptions": [],
            "bgm_interruption_assessment": (
                "inconclusive; long BGM silences and speech overlaps are listed for human review"
            ),
            "bgm_silence_overlaps": bgm_silence_overlaps,
        },
        "quality_limitations": limitations,
        "reproducibility": {
            **code_version(),
            "job_id": record.get("id"),
            "source": {
                "original_name": record.get("source", {}).get("original_name"),
                "stored_name": record.get("source", {}).get("stored_name"),
                "sha256": _sha256(source_path),
            },
            "parameters": options,
            "models": record.get("adapters", {}),
            "environment": read_json(job_root / "environment.json", {}) or {},
            "environment_lock_file": (
                "requirements.lock.txt" if (job_root / "requirements.lock.txt").is_file() else None
            ),
            "start_command": "bash scripts/start.sh",
            "api_process_command": "python -m dubber",
            "config_env": os.getenv("DUBBER_CONFIG"),
        },
        "improvements_evidence": {
            "context_translation": matrix.get("translation", {}).get("status"),
            "manual_revision_count": record.get("revision_count", 0),
            "preserved_version_count": record.get("version_seq", 0),
            "full_decode_checked": bool(decode),
            "bgm_analyzed": bool(background),
            "segment_level_metrics": len(segment_metrics),
        },
    }
    write_json_atomic(job_root / "quality_report.json", quality)
    (job_root / "quality_report.md").write_text(render_markdown(quality), encoding="utf-8")
    return quality


def render_markdown(report: dict[str, Any]) -> str:
    alignment = report["alignment_metrics"]
    tempo = alignment["tempo"]
    media = report["media_validation"]
    lines = [
        "# Phase 2 Quality Report",
        "",
        f"- Job: `{report['job_id']}`",
        f"- Acceptance: **{report['acceptance'].upper()}**",
        f"- Generated: {report['generated_at']}",
        f"- Code: `{report['reproducibility'].get('source_sha256')}`",
        "",
        "## Provider matrix",
        "",
        "| Stage | Requested | Actual | Status | Model |",
        "|---|---|---|---|---|",
    ]
    for stage, info in report["provider_matrix"].items():
        lines.append(
            f"| {stage} | {info.get('requested') or '-'} | {info.get('actual') or '-'} | "
            f"{info.get('status')} | {info.get('model') or '-'} |"
        )
    lines.extend(
        [
            "",
            "## Alignment",
            "",
            f"- Segments: {alignment['total_segments']}; placed: {alignment['success_count']}; "
            f"failed: {alignment['failed_count']}; skipped: {alignment['skipped_count']}; "
            f"other: {alignment['other_count']}",
            f"- Completeness: {alignment['completeness_ratio']:.2%}; overlaps: {alignment['overlap_count']}; "
            f"truncations: {alignment['truncation_count']}; "
            f"out of bounds: {alignment['out_of_bounds_count']}",
            f"- Tempo min/mean/median/p95/max: {tempo['min']} / {tempo['mean']} / {tempo['median']} / "
            f"{tempo['p95']} / {tempo['max']}",
            f"- Above 1.25x: {tempo['above_1_25_count']}; above 1.40x: {tempo['above_1_40_count']}",
            f"- Retried segments: {alignment['retranslation']['retried_segment_count']} "
            f"({alignment['retranslation']['retry_rate']:.2%}); total retries: "
            f"{alignment['retranslation']['total_retries']}",
            f"- Borrowed before/after: {alignment['gap_borrowing']['before_seconds']}s / "
            f"{alignment['gap_borrowing']['after_seconds']}s",
            "",
            "## Media",
            "",
            f"- Full decode valid: **{media['full_decode'].get('valid', False)}**",
            f"- Duration: source {media['source_duration_seconds']}s, "
            f"output {media['output_duration_seconds']}s, "
            f"delta {media['duration_delta_seconds']}s",
            f"- Audio streams: {media['audio_stream_count']}; "
            f"subtitle streams: {media['subtitle_stream_count']}; "
            f"subtitle mode: {media['subtitle_mode']}",
            f"- BGM present: **{media['background'].get('present', False)}**; "
            f"mean volume: {media['background'].get('mean_volume_db')} dB",
            f"- Possible BGM interruptions requiring review: {len(media['possible_bgm_interruptions'])}",
            "",
            "## Warnings",
            "",
        ]
    )
    warnings = report["quality_gate"]["warnings"]
    lines.extend(f"- {warning}" for warning in warnings) if warnings else lines.append("- None")
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in report["quality_limitations"])
    lines.extend(["", "## Reproducibility", "", "```json"])
    reproducibility = {
        "job_id": report["reproducibility"]["job_id"],
        "source": report["reproducibility"]["source"],
        "parameters": report["reproducibility"]["parameters"],
        "start_command": report["reproducibility"]["start_command"],
        "source_sha256": report["reproducibility"]["source_sha256"],
    }
    lines.append(json.dumps(reproducibility, ensure_ascii=False, indent=2))
    lines.extend(["```", ""])
    return "\n".join(lines)
