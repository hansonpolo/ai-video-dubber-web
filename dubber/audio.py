from __future__ import annotations

import subprocess
import wave
from pathlib import Path
from typing import Any

import numpy as np

from dubber.alignment import validate_intervals
from dubber.errors import AlignmentError, DubberError
from dubber.media import ffmpeg_binary, redact_text
from dubber.models import Line

SAMPLE_RATE = 48000
CHANNELS = 2
GAP_SAFETY_TOLERANCE_SECONDS = 0.025


def decode_pcm(path: Path, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    try:
        result = subprocess.run(
            [
                ffmpeg_binary(),
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-ac",
                str(CHANNELS),
                "-ar",
                str(sample_rate),
                "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DubberError("ffmpeg was not found while decoding audio", stage="align") from exc
    if result.returncode != 0:
        raise DubberError(
            f"Could not decode audio: {path.name}",
            stage="align",
            details=redact_text(result.stderr.decode("utf-8", errors="replace"))[-4000:],
        )
    usable_bytes = len(result.stdout) - (len(result.stdout) % (CHANNELS * 4))
    samples = np.frombuffer(result.stdout[:usable_bytes], dtype="<f4")
    return samples.reshape(-1, CHANNELS)


def build_vocal_track(
    lines: list[Line],
    work_dir: Path,
    output_path: Path,
    video_duration: float,
    *,
    sample_rate: int = SAMPLE_RATE,
    gap_safety: float = 0.12,
) -> dict[str, Any]:
    total_samples = int(round(video_duration * sample_rate))
    if total_samples <= 0:
        raise AlignmentError("Cannot build an audio track for a zero-duration video", stage="align")
    track = np.zeros((total_samples, CHANNELS), dtype=np.float32)
    placed = [
        line
        for line in lines
        if line.status == "placed" and line.final_start is not None and line.processed_audio
    ]
    placed.sort(key=lambda line: line.final_start or 0.0)
    previous_end_sample = -1
    previous_line: Line | None = None
    repairs: list[dict[str, Any]] = []
    for line in placed:
        audio_path = work_dir / line.processed_audio
        if not audio_path.is_file():
            raise AlignmentError(
                f"Processed audio is missing for {line.id}: {line.processed_audio}", stage="align"
            )
        samples = decode_pcm(audio_path, sample_rate)
        if samples.shape[0] == 0:
            raise AlignmentError(f"Processed audio for {line.id} contains no samples", stage="align")
        start_sample = int(round((line.final_start or 0.0) * sample_rate))
        if start_sample < 0:
            raise AlignmentError(f"{line.id} would start before zero", stage="align")
        required_gap = (
            gap_safety
            if previous_line is not None and (previous_line.borrow_after > 0 or line.borrow_before > 0)
            else 0.0
        )
        minimum_start_sample = previous_end_sample + int(round(required_gap * sample_rate))
        shift_samples = max(0, minimum_start_sample - start_sample) if previous_end_sample >= 0 else 0
        if shift_samples:
            start_sample += shift_samples
            repairs.append(
                {
                    "id": line.id,
                    "shift_seconds": round(shift_samples / sample_rate, 6),
                    "reason": "actual_decode_duration_overrun_or_safety_gap",
                }
            )
        end_sample = start_sample + samples.shape[0]
        if end_sample > total_samples:
            raise AlignmentError(
                f"{line.id} ends at {end_sample / sample_rate:.3f}s, beyond the {video_duration:.3f}s video; "
                "refusing to truncate English speech",
                stage="align",
            )
        if previous_end_sample >= 0 and start_sample < previous_end_sample:
            raise AlignmentError(
                f"Sample-accurate overlap detected at {line.id}; refusing to mix overlapping English speech",
                stage="align",
            )
        if (
            shift_samples
            and line.available_end is not None
            and end_sample / sample_rate > line.available_end + 0.02
        ):
            raise AlignmentError(
                f"{line.id} needs a {shift_samples / sample_rate:.4f}s actual-placement correction, "
                f"but would pass its safe available end {line.available_end:.3f}s; refusing to shift "
                "into adjacent speech or truncate audio",
                stage="align",
            )
        track[start_sample:end_sample] += samples
        previous_end_sample = end_sample
        previous_line = line
        line.actual_shift_seconds += shift_samples / sample_rate
        line.final_start = start_sample / sample_rate
        line.final_end = end_sample / sample_rate

    peak = float(np.max(np.abs(track))) if track.size else 0.0
    gain_applied = 1.0
    if peak > 0.98:
        gain_applied = 0.98 / peak
        track *= gain_applied

    pcm = (np.clip(track, -1.0, 1.0) * 32767.0).astype("<i2")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wav_file:
        wav_file.setnchannels(CHANNELS)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm.tobytes())

    validation = validate_intervals(
        [
            {
                "id": line.id,
                "final_start": line.final_start,
                "final_end": line.final_end,
            }
            for line in placed
        ],
        video_duration,
        tolerance=0.001,
    )
    for previous, current in zip(placed, placed[1:], strict=False):
        if previous.borrow_after > 0 or current.borrow_before > 0:
            actual_gap = (current.final_start or 0.0) - (previous.final_end or 0.0)
            if actual_gap + GAP_SAFETY_TOLERANCE_SECONDS < gap_safety:
                raise AlignmentError(
                    f"Actual audio gap between {previous.id} and {current.id} is {actual_gap:.4f}s, "
                    f"below the required {gap_safety:.3f}s safety interval; refusing to mix",
                    stage="align",
                )
            if actual_gap + 0.005 < gap_safety:
                warning = (
                    f"Actual gap {actual_gap:.4f}s is {gap_safety - actual_gap:.4f}s below the "
                    f"configured safety interval but within the explicit "
                    f"{GAP_SAFETY_TOLERANCE_SECONDS:.3f}s render tolerance"
                )
                previous.warnings.append(warning)
                current.warnings.append(warning)
    if not validation["valid"]:
        raise AlignmentError(
            "Final timeline validation failed: "
            + "; ".join(str(item) for item in validation["overlaps"] + validation["out_of_bounds"])[:3000],
            stage="align",
        )
    return {
        "sample_rate": sample_rate,
        "channels": CHANNELS,
        "total_samples": total_samples,
        "duration": total_samples / sample_rate,
        "peak_before_gain": peak,
        "gain_applied": gain_applied,
        "placement_repairs": repairs,
        "gap_safety_tolerance_seconds": GAP_SAFETY_TOLERANCE_SECONDS,
        "validation": validation,
    }
