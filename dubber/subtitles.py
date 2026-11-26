from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from dubber.models import JobOptions, Line


def srt_time(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def ass_time(seconds: float) -> str:
    centiseconds = max(0, int(round(seconds * 100)))
    hours, remainder = divmod(centiseconds, 360_000)
    minutes, remainder = divmod(remainder, 6000)
    secs, cs = divmod(remainder, 100)
    return f"{hours:d}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _clean_text(text: str) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line).strip()


def _ass_text(text: str) -> str:
    text = _clean_text(text)
    text = text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    return text.replace("\n", "\\N")


def _ass_color(hex_color: str, alpha: int = 0) -> str:
    value = hex_color.lstrip("#")
    red, green, blue = int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    return f"&H{alpha:02X}{blue:02X}{green:02X}{red:02X}"


def _srt_entries(lines: list[Line], *, bilingual: bool) -> list[str]:
    entries: list[str] = []
    index = 1
    for line in lines:
        if line.final_start is None or line.final_end is None or line.status != "placed":
            continue
        translation = _clean_text(line.translation)
        if not translation:
            continue
        text = translation
        if bilingual:
            source = _clean_text(line.source_text)
            text = f"{translation}\n{source}" if source else translation
        entries.append(f"{index}\n{srt_time(line.final_start)} --> {srt_time(line.final_end)}\n{text}\n")
        index += 1
    return entries


def resolve_font(font: str, work_dir: Path) -> tuple[str, Path | None, list[str]]:
    warnings: list[str] = []
    candidate = Path(font).expanduser()
    looks_like_path = (
        candidate.is_absolute()
        or "/" in font
        or "\\" in font
        or candidate.suffix.lower()
        in {
            ".ttf",
            ".otf",
            ".ttc",
        }
    )
    if not looks_like_path:
        return font, None, warnings
    if not candidate.is_file():
        raise ValueError(f"Subtitle font file not found: {font}")

    fonts_dir = work_dir / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    target = fonts_dir / candidate.name
    if candidate.resolve() != target.resolve():
        shutil.copy2(candidate, target)
    family = candidate.stem
    try:
        result = subprocess.run(
            ["fc-scan", "--format", "%{family}", str(candidate)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            family = result.stdout.splitlines()[0].split(",")[0].strip() or family
    except (OSError, subprocess.SubprocessError):
        warnings.append("fc-scan unavailable; using the font filename as the ASS family name")
    return family.replace(",", " "), fonts_dir, warnings


def generate_subtitles(
    lines: list[Line],
    output_dir: Path,
    options: JobOptions,
    *,
    width: int | None,
    height: int | None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(
        [line for line in lines if line.status == "placed" and line.final_start is not None],
        key=lambda line: (line.final_start or 0.0, line.final_end or 0.0),
    )
    english_entries = _srt_entries(ordered, bilingual=False)
    srt_path = output_dir / "output_en.srt"
    srt_path.write_text("\n".join(english_entries), encoding="utf-8")

    artifacts: dict[str, str] = {"subtitles": srt_path.name}
    if options.bilingual:
        bilingual_path = output_dir / "output_bilingual.srt"
        bilingual_path.write_text("\n".join(_srt_entries(ordered, bilingual=True)), encoding="utf-8")
        artifacts["bilingual_subtitles"] = bilingual_path.name

    video_height = height or 480
    video_width = width or 852
    scale = max(0.5, video_height / 480.0)
    font_size = max(8, int(round(options.subtitle_font_size * scale)))
    margin_v = max(0, int(round(options.subtitle_margin_v * scale)))
    margin_lr = max(0, int(round(options.subtitle_margin_lr * scale)))
    outline = max(1, int(round(1.15 * scale)))
    font_family, font_dir, font_warnings = resolve_font(options.subtitle_font, output_dir)

    style_format = (
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
    )
    style_line = (
        f"Style: Default,{font_family},{font_size},{_ass_color(options.subtitle_primary_color)},"
        f"{_ass_color(options.subtitle_primary_color)},"
        f"{_ass_color(options.subtitle_outline_color)},{_ass_color('#000000', 80)},"
        "0,0,0,0,100,100,0,0,1,"
        f"{outline},0,2,{margin_lr},{margin_lr},{margin_v},1"
    )
    header = f"""[Script Info]
Title: AI-Video-Dubber-Web
ScriptType: v4.00+
PlayResX: {video_width}
PlayResY: {video_height}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
{style_format}
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    for line in ordered:
        if line.final_start is None or line.final_end is None:
            continue
        translation = _clean_text(line.translation)
        if not translation:
            continue
        text = translation
        if options.bilingual and line.source_text:
            text = f"{translation}\n{line.source_text}"
        events.append(
            f"Dialogue: 0,{ass_time(line.final_start)},{ass_time(line.final_end)},Default,,0,0,0,,"
            f"{_ass_text(text)}"
        )
    ass_path = output_dir / "output_en.ass"
    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    artifacts["ass"] = ass_path.name

    return {
        "artifacts": artifacts,
        "warnings": font_warnings,
        "font_family": font_family,
        "font_dir": font_dir.name if font_dir else None,
        "effective_font_size": font_size,
        "effective_margin_v": margin_v,
        "effective_margin_lr": margin_lr,
        "scaling_factor": round(scale, 4),
        "subtitle_count": len(english_entries),
    }
