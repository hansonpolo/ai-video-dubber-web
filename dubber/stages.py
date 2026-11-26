from __future__ import annotations

from typing import Any

STAGES: list[dict[str, Any]] = [
    {"name": "probe", "label": "媒体探测", "group": "media", "start": 0, "end": 5},
    {"name": "extract", "label": "抽取音轨", "group": "media", "start": 5, "end": 12},
    {"name": "separate", "label": "人声与背景分离", "group": "separate", "start": 12, "end": 24},
    {"name": "asr", "label": "语音识别、断句与说话人", "group": "asr", "start": 24, "end": 38},
    {"name": "references", "label": "选择说话人参考音", "group": "asr", "start": 38, "end": 42},
    {"name": "translate", "label": "上下文时长感知翻译", "group": "translate", "start": 42, "end": 55},
    {"name": "tts", "label": "配音合成", "group": "tts", "start": 55, "end": 68},
    {"name": "align", "label": "时间轴对齐与防重叠", "group": "align", "start": 68, "end": 80},
    {"name": "mix", "label": "背景音与响度混音", "group": "mix", "start": 80, "end": 86},
    {"name": "subtitles", "label": "生成字幕", "group": "subtitles", "start": 86, "end": 92},
    {"name": "render", "label": "渲染与封装视频", "group": "render", "start": 92, "end": 98},
    {"name": "report", "label": "生成处理报告", "group": "report", "start": 98, "end": 100},
]

STAGE_NAMES = [stage["name"] for stage in STAGES]
STAGE_INDEX = {name: index for index, name in enumerate(STAGE_NAMES)}
STAGE_BY_NAME = {stage["name"]: stage for stage in STAGES}

STAGE_ALIASES = {
    "media": "extract",
    "extraction": "extract",
    "separation": "separate",
    "diarization": "asr",
    "recognition": "asr",
    "reference": "references",
    "translation": "translate",
    "synthesis": "tts",
    "dubbing": "tts",
    "alignment": "align",
    "audio_mix": "mix",
    "subtitle": "subtitles",
    "video": "render",
    "reporting": "report",
}


def normalize_stage(stage: str | None) -> str | None:
    if not stage:
        return None
    value = stage.strip().lower().replace("-", "_")
    value = STAGE_ALIASES.get(value, value)
    if value not in STAGE_INDEX:
        raise ValueError(f"Unknown resume stage: {stage}")
    if value == "probe":
        raise ValueError("The probe checkpoint cannot be rerun through this endpoint")
    return value


def stage_progress(stage: str, fraction: float = 0.0) -> float:
    info = STAGE_BY_NAME[stage]
    fraction = max(0.0, min(1.0, fraction))
    return round(info["start"] + (info["end"] - info["start"]) * fraction, 2)


def first_incomplete_stage(record: dict[str, Any]) -> str:
    checkpoints = record.get("checkpoints", {})
    for name in STAGE_NAMES:
        if name == "probe":
            continue
        checkpoint = checkpoints.get(name)
        if not isinstance(checkpoint, dict) or checkpoint.get("status") != "completed":
            return name
    return "report"


def suggested_resume_stage(record: dict[str, Any]) -> str:
    requested = record.get("resume_stage")
    if requested in STAGE_INDEX and requested != "probe":
        return requested
    error = record.get("error") or {}
    error_stage = error.get("stage")
    if error_stage in STAGE_INDEX and error_stage != "probe":
        return error_stage
    return first_incomplete_stage(record)
