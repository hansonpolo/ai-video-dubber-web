from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from dubber.errors import DubberError, MediaValidationError
from dubber.models import MediaInfo

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def ffmpeg_binary() -> str:
    return os.getenv("FFMPEG_BINARY") or shutil.which("ffmpeg") or "ffmpeg"


def ffprobe_binary() -> str:
    return os.getenv("FFPROBE_BINARY") or shutil.which("ffprobe") or "ffprobe"


def redact_text(text: str) -> str:
    text = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*)[^\s\"']+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}", r"\1[REDACTED]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}\b", "sk-[REDACTED]", text)
    return text


def run_command(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
    stage: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            [str(part) for part in args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DubberError(f"Required executable not found: {args[0]}", stage=stage) from exc
    except subprocess.TimeoutExpired as exc:
        raise DubberError(f"Command timed out after {timeout}s", stage=stage) from exc
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout or "").splitlines()[-24:])
        raise DubberError(
            f"Command failed with exit code {result.returncode}: {Path(args[0]).name}",
            stage=stage,
            details=redact_text(tail)[-6000:],
        )
    return result


def probe_media(
    path: Path,
    *,
    require_video: bool = True,
    require_audio: bool = True,
) -> MediaInfo:
    try:
        result = run_command(
            [
                ffprobe_binary(),
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(path),
            ],
            stage="probe",
        )
    except DubberError as exc:
        if "Required executable not found" in exc.message:
            raise
        raise MediaValidationError(
            "ffprobe could not read a valid media container; the uploaded file may be corrupt or unsupported",
            stage="probe",
            details=exc.details,
        ) from exc
    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MediaValidationError("ffprobe returned invalid JSON", stage="probe") from exc

    streams = raw.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None and require_video:
        raise MediaValidationError("No video stream found", stage="probe")
    if audio is None and require_audio:
        raise MediaValidationError(
            "No audio stream found; this version requires an audio track", stage="probe"
        )
    video = video or {}
    audio = audio or {}

    duration = 0.0
    for candidate in (raw.get("format", {}).get("duration"), video.get("duration"), audio.get("duration")):
        try:
            duration = float(candidate)
        except (TypeError, ValueError):
            continue
        if duration > 0:
            break
    if duration <= 0:
        raise MediaValidationError("Could not determine a positive media duration", stage="probe")

    fps = None
    rate = video.get("avg_frame_rate") or video.get("r_frame_rate")
    if rate and "/" in rate:
        numerator, denominator = rate.split("/", 1)
        try:
            if float(denominator) > 0:
                fps = round(float(numerator) / float(denominator), 4)
        except (TypeError, ValueError):
            fps = None

    size_bytes = path.stat().st_size
    try:
        size_bytes = int(raw.get("format", {}).get("size", size_bytes))
    except (TypeError, ValueError):
        pass

    return MediaInfo(
        duration=round(duration, 6),
        width=video.get("width"),
        height=video.get("height"),
        video_codec=video.get("codec_name"),
        audio_codec=audio.get("codec_name"),
        sample_rate=int(audio["sample_rate"]) if audio.get("sample_rate") else None,
        channels=audio.get("channels"),
        fps=fps,
        has_video=bool(video),
        has_audio=bool(audio),
        container=raw.get("format", {}).get("format_name"),
        size_bytes=size_bytes,
        raw=raw,
    )


def extract_audio(video_path: Path, output_path: Path) -> None:
    run_command(
        [
            ffmpeg_binary(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            video_path,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-c:a",
            "pcm_s16le",
            output_path,
        ],
        stage="extract",
    )


def measure_audio(path: Path, *, stage: str = "tts") -> tuple[float, int | None]:
    result = run_command(
        [ffprobe_binary(), "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        stage=stage,
    )
    try:
        duration = float(json.loads(result.stdout)["format"]["duration"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise DubberError(f"Could not measure generated audio: {path.name}", stage="tts") from exc
    sample_rate = None
    try:
        probe = probe_audio_stream(path, stage=stage)
        sample_rate = probe
    except DubberError:
        pass
    return duration, sample_rate


def probe_audio_stream(path: Path, *, stage: str = "tts") -> int | None:
    result = run_command(
        [
            ffprobe_binary(),
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate",
            "-of",
            "json",
            str(path),
        ],
        stage=stage,
    )
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        return None
    try:
        return int(streams[0].get("sample_rate"))
    except (TypeError, ValueError):
        return None


def detect_silences(audio_path: Path, *, noise_db: float, min_duration: float) -> list[tuple[float, float]]:
    result = run_command(
        [
            ffmpeg_binary(),
            "-hide_banner",
            "-nostats",
            "-i",
            audio_path,
            "-af",
            f"silencedetect=noise={noise_db:g}dB:d={min_duration:g}",
            "-f",
            "null",
            "-",
        ],
        stage="align",
    )
    text = result.stderr
    starts = [float(value) for value in re.findall(r"silence_start:\s*(-?[0-9.]+)", text)]
    ends = [float(value) for value in re.findall(r"silence_end:\s*([0-9.]+)", text)]
    duration = measure_audio(audio_path, stage="align")[0]
    intervals: list[tuple[float, float]] = []
    end_index = 0
    for start in starts:
        if end_index < len(ends) and ends[end_index] >= start:
            end = ends[end_index]
            end_index += 1
        else:
            end = duration
        start = max(0.0, start)
        end = min(duration, end)
        if end - start >= min_duration * 0.8:
            intervals.append((start, end))
    return intervals


def extract_reference(vocals_path: Path, output_path: Path, start: float, end: float) -> None:
    duration = max(0.1, end - start)
    run_command(
        [
            ffmpeg_binary(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            vocals_path,
            "-ss",
            f"{start:.6f}",
            "-t",
            f"{duration:.6f}",
            "-ac",
            "1",
            "-ar",
            "24000",
            "-c:a",
            "pcm_s16le",
            output_path,
        ],
        stage="references",
    )


def _atempo_chain(tempo: float) -> str:
    if tempo <= 2.0:
        return f"atempo={tempo:.8f}"
    factors: list[float] = []
    remaining = tempo
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    factors.append(remaining)
    return ",".join(f"atempo={factor:.8f}" for factor in factors)


def render_tempo(input_path: Path, output_path: Path, tempo: float) -> None:
    tempo = max(0.5, min(tempo, 4.0))
    audio_filter = f"{_atempo_chain(tempo)},aresample=48000"
    run_command(
        [
            ffmpeg_binary(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            input_path,
            "-af",
            audio_filter,
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            output_path,
        ],
        stage="align",
    )


def mix_audio(
    vocals_track: Path,
    background: Path,
    output_path: Path,
    *,
    vocals_volume: float,
    bgm_volume: float,
    loudness_target: float,
) -> None:
    filter_graph = (
        f"[0:a]volume={vocals_volume:.4f},aresample=48000[v];"
        f"[1:a]volume={bgm_volume:.4f},aresample=48000[b];"
        "[v][b]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"loudnorm=I={loudness_target:.2f}:TP=-1.5:LRA=11,"
        "alimiter=limit=0.95:level=0,aresample=48000[a]"
    )
    run_command(
        [
            ffmpeg_binary(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            vocals_track,
            "-i",
            background,
            "-filter_complex",
            filter_graph,
            "-map",
            "[a]",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            output_path,
        ],
        stage="mix",
    )


def subtitle_language_code(language: str) -> str:
    base = language.split("-")[0].lower()
    return {
        "en": "eng",
        "zh": "chi",
        "es": "spa",
        "fr": "fre",
        "de": "ger",
        "it": "ita",
        "pt": "por",
        "ja": "jpn",
        "ko": "kor",
        "ru": "rus",
        "ar": "ara",
        "hi": "hin",
    }.get(base, base[:3])


def mux_soft_subtitles(
    video_path: Path,
    audio_path: Path,
    srt_path: Path,
    output_path: Path,
    *,
    language_code: str = "eng",
) -> None:
    run_command(
        [
            ffmpeg_binary(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            video_path,
            "-i",
            audio_path,
            "-i",
            srt_path,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:s:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-c:s",
            "mov_text",
            "-metadata:s:s:0",
            f"language={language_code}",
            "-movflags",
            "+faststart",
            output_path,
        ],
        stage="render",
    )


def render_burned_video(
    video_path: Path,
    audio_path: Path,
    ass_path: Path,
    output_path: Path,
    filter_script_path: Path,
    *,
    mode: str,
    mask_height_ratio: float,
    mask_opacity: float,
    blur_strength: int,
    font_dir: Path | None,
    width: int,
    height: int,
    duration: float,
    progress: Callable[[float], None] | None = None,
) -> None:
    ratio = mask_height_ratio
    if mode == "box":
        chain = (
            f"[0:v]drawbox=x=0:y=ih*(1-{ratio:.5f}):w=iw:h=ih*{ratio:.5f}:"
            f"color=black@{mask_opacity:.3f}:t=fill"
        )

    elif mode == "blur":
        chain = (
            "[0:v]split=2[base][mask_src];"
            f"[mask_src]crop=iw:ih*{ratio:.5f}:0:ih*(1-{ratio:.5f}),"
            f"boxblur=luma_radius={blur_strength}:luma_power=2:chroma_radius={max(1, blur_strength // 2)}:"
            "chroma_power=1[blurred];"
            f"[base][blurred]overlay=0:main_h*(1-{ratio:.5f})"
        )
    else:
        raise ValueError(f"Unsupported burned subtitle mode: {mode}")

    if width % 2 or height % 2:
        chain += ",scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
    ass_filter = f"ass={ass_path.name}"
    if font_dir is not None:
        ass_filter += f":fontsdir={font_dir.name}"
    chain += f",{ass_filter}[v]"
    filter_script_path.write_text(chain + "\n", encoding="utf-8")

    args = [
        ffmpeg_binary(),
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-filter_complex_script",
        filter_script_path.name,
        "-map",
        "[v]",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        output_path.name,
    ]

    try:
        process = subprocess.Popen(
            [str(part) for part in args],
            cwd=str(output_path.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as exc:
        raise DubberError("ffmpeg was not found", stage="render") from exc

    stderr_lines: deque[str] = deque(maxlen=80)

    def drain_stderr() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            stderr_lines.append(line.rstrip())

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()
    assert process.stdout is not None
    for line in process.stdout:
        if "=" not in line:
            continue
        key, value = line.strip().split("=", 1)
        if key not in {"out_time_us", "out_time_ms"}:
            continue
        try:
            seconds = int(value) / 1_000_000
        except ValueError:
            continue
        if progress and duration > 0:
            progress(min(0.995, max(0.0, seconds / duration)))
    return_code = process.wait()
    stderr_thread.join(timeout=2)
    if return_code != 0:
        tail = "\n".join(list(stderr_lines)[-24:])
        raise DubberError(
            f"FFmpeg video rendering failed with exit code {return_code}",
            stage="render",
            details=redact_text(tail)[-6000:],
        )


def validate_full_decode(path: Path, *, timeout: float = 1800) -> dict[str, Any]:
    import time

    started = time.time()
    try:
        result = subprocess.run(
            [
                ffmpeg_binary(),
                "-hide_banner",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(path),
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "valid": False,
            "error": f"full decode exceeded {timeout:.0f}s",
            "elapsed_seconds": round(time.time() - started, 3),
        }
    except OSError as exc:
        return {
            "valid": False,
            "error": str(exc),
            "elapsed_seconds": round(time.time() - started, 3),
        }
    errors = [line for line in result.stderr.splitlines() if line.strip()]
    return {
        "valid": result.returncode == 0 and not errors,
        "returncode": result.returncode,
        "errors": errors[-30:],
        "elapsed_seconds": round(time.time() - started, 3),
        "method": "ffmpeg -v error -xerror -i output -f null -",
    }


def analyze_background(path: Path, video_duration: float) -> dict[str, Any]:
    duration, sample_rate = measure_audio(path, stage="mix")
    result = run_command(
        [
            ffmpeg_binary(),
            "-hide_banner",
            "-nostats",
            "-i",
            path,
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        stage="mix",
    )
    mean_match = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", result.stderr)
    max_match = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", result.stderr)
    mean_volume = float(mean_match.group(1)) if mean_match else None
    max_volume = float(max_match.group(1)) if max_match else None
    silence_intervals = detect_silences(path, noise_db=-50.0, min_duration=1.0)
    silence_duration = sum(end - start for start, end in silence_intervals)
    covers_entire_track = any(start <= 0.1 and end >= duration - 0.1 for start, end in silence_intervals)
    present = bool(
        duration > 0
        and not covers_entire_track
        and (mean_volume is None or mean_volume > -55.0)
        and (max_volume is None or max_volume > -45.0)
    )
    duration_delta = duration - video_duration
    return {
        "present": present,
        "status": "present" if present else "absent_or_silent",
        "duration": round(duration, 6),
        "video_duration": round(video_duration, 6),
        "duration_delta_seconds": round(duration_delta, 6),
        "duration_matches": abs(duration_delta) <= 0.35,
        "sample_rate": sample_rate,
        "mean_volume_db": mean_volume,
        "max_volume_db": max_volume,
        "silence_threshold_db": -50.0,
        "long_silence_min_seconds": 1.0,
        "silence_intervals": [
            {"start": round(start, 6), "end": round(end, 6), "duration": round(end - start, 6)}
            for start, end in silence_intervals
        ],
        "silence_duration_seconds": round(silence_duration, 6),
        "covers_entire_track": covers_entire_track,
        "abnormal_interruption_note": (
            "Long BGM silences are reported for review; this heuristic cannot distinguish "
            "intentional arrangement from an interruption."
        ),
    }


def check_disk_space(path: Path, minimum_mb: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free_mb = shutil.disk_usage(path).free / (1024 * 1024)
    if free_mb < minimum_mb:
        raise DubberError(
            f"Insufficient free disk space: {free_mb:.0f} MiB available, {minimum_mb} MiB required",
            stage="init",
        )


def ffmpeg_version() -> str | None:
    try:
        result = run_command([ffmpeg_binary(), "-version"])
    except DubberError:
        return None
    return result.stdout.splitlines()[0].strip() if result.stdout else None


def ffprobe_version() -> str | None:
    try:
        result = run_command([ffprobe_binary(), "-version"])
    except DubberError:
        return None
    return result.stdout.splitlines()[0].strip() if result.stdout else None
