from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SubtitleMode = Literal["box", "blur", "soft"]


class Word(BaseModel):
    start: float
    end: float
    word: str
    probability: float | None = None


class Line(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    raw_id: str | None = None
    start: float
    end: float
    source_text: str
    asr_source_text: str | None = None
    speaker_id: str = "SPEAKER_00"
    words: list[Word] = Field(default_factory=list)
    confidence: float | None = None

    translation: str = ""
    reference_audio: str | None = None
    reference_start: float | None = None
    reference_end: float | None = None
    reference_text: str | None = None

    tts_audio: str | None = None
    tts_duration: float | None = None
    tts_sample_rate: int | None = None
    tts_provider: str | None = None
    tts_model: str | None = None
    tts_is_mock: bool = False
    tts_cloning_used: bool = False
    tts_metadata: dict[str, Any] = Field(default_factory=dict)

    processed_audio: str | None = None
    processed_duration: float | None = None
    final_start: float | None = None
    final_end: float | None = None
    tempo: float = 1.0
    borrow_before: float = 0.0
    borrow_after: float = 0.0
    retries: int = 0
    translation_format_retries: int = 0
    deficit: float = 0.0
    available_output_duration: float | None = None
    max_raw_duration: float | None = None
    available_start: float | None = None
    available_end: float | None = None
    actual_shift_seconds: float = 0.0
    translation_provider: str | None = None
    translation_model: str | None = None
    translation_is_mock: bool = False

    status: str = "pending"
    revision: int = 0
    source_edited: bool = False
    translation_edited: bool = False
    speaker_edited: bool = False
    reference_override: bool = False
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class MediaInfo(BaseModel):
    duration: float
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    fps: float | None = None
    has_video: bool = True
    has_audio: bool = True
    container: str | None = None
    size_bytes: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)


class JobOptions(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_language: str = "zh"
    target_language: str = "en"
    clone_voice: bool = True
    max_tempo: float = 1.25
    subtitle_mode: SubtitleMode = "box"
    allow_gap_borrowing: bool = True
    max_borrow_before: float = 1.2
    max_borrow_after: float = 1.8
    gap_safety: float = 0.12
    max_retranslation_retries: int = 1
    allow_degraded_audio: bool = False
    skip_unfit: bool = False
    bilingual: bool = False

    subtitle_font: str = "Noto Sans CJK SC"
    subtitle_font_size: int = 22
    subtitle_primary_color: str = "#FFFFFF"
    subtitle_outline_color: str = "#000000"
    subtitle_margin_v: int = 22
    subtitle_margin_lr: int = 28
    mask_height_ratio: float = 0.18
    mask_opacity: float = 0.58
    blur_strength: int = 18
    bgm_volume: float = 0.82
    vocals_volume: float = 1.0
    loudness_target: float = -16.0

    separation_provider: str = "demucs"
    asr_provider: str = "faster_whisper"
    diarization_provider: str = "single"
    translation_provider: str = "openai_compatible"
    tts_provider: str = "flite"
    tts_fallback_provider: str = "flite"

    @field_validator("source_language", "target_language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        value = value.strip().lower().replace("_", "-")
        if not re.fullmatch(r"[a-z]{2,10}(?:-[a-z0-9]{2,8})?", value):
            raise ValueError("language must look like a BCP-47 code, for example en or zh-CN")
        return value

    @field_validator("max_tempo")
    @classmethod
    def validate_tempo(cls, value: float) -> float:
        if not 1.0 <= value <= 2.0:
            raise ValueError("max_tempo must be between 1.0 and 2.0")
        return round(value, 4)

    @field_validator("gap_safety")
    @classmethod
    def validate_safety(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("gap_safety must be between 0 and 1 second")
        return value

    @field_validator("max_borrow_before", "max_borrow_after")
    @classmethod
    def validate_borrow(cls, value: float) -> float:
        if not 0.0 <= value <= 10.0:
            raise ValueError("gap borrowing must be between 0 and 10 seconds")
        return value

    @field_validator("max_retranslation_retries")
    @classmethod
    def validate_retries(cls, value: int) -> int:
        if not 0 <= value <= 3:
            raise ValueError("max_retranslation_retries must be between 0 and 3")
        return value

    @field_validator("subtitle_font_size")
    @classmethod
    def validate_font_size(cls, value: int) -> int:
        if not 8 <= value <= 80:
            raise ValueError("subtitle_font_size must be between 8 and 80")
        return value

    @field_validator("subtitle_margin_v", "subtitle_margin_lr")
    @classmethod
    def validate_margins(cls, value: int) -> int:
        if not 0 <= value <= 300:
            raise ValueError("subtitle margins must be between 0 and 300 pixels")
        return value

    @field_validator("mask_height_ratio")
    @classmethod
    def validate_mask_ratio(cls, value: float) -> float:
        if not 0.05 <= value <= 0.45:
            raise ValueError("mask_height_ratio must be between 0.05 and 0.45")
        return value

    @field_validator("mask_opacity")
    @classmethod
    def validate_opacity(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("mask_opacity must be between 0 and 1")
        return value

    @field_validator("blur_strength")
    @classmethod
    def validate_blur(cls, value: int) -> int:
        if not 1 <= value <= 64:
            raise ValueError("blur_strength must be between 1 and 64")
        return value

    @field_validator("subtitle_primary_color", "subtitle_outline_color")
    @classmethod
    def validate_color(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise ValueError("colors must use #RRGGBB format")
        return value.upper()

    @field_validator("bgm_volume", "vocals_volume")
    @classmethod
    def validate_volume(cls, value: float) -> float:
        if not 0.0 <= value <= 2.0:
            raise ValueError("volume must be between 0 and 2")
        return value

    @field_validator("loudness_target")
    @classmethod
    def validate_loudness(cls, value: float) -> float:
        if not -30.0 <= value <= -5.0:
            raise ValueError("loudness_target must be between -30 and -5 LUFS")
        return value

    @model_validator(mode="after")
    def validate_provider_names(self) -> JobOptions:
        for field_name in (
            "separation_provider",
            "asr_provider",
            "diarization_provider",
            "translation_provider",
            "tts_provider",
        ):
            value = getattr(self, field_name)
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", value):
                raise ValueError(f"{field_name} has an invalid adapter name")
        return self


class TranslationItem(BaseModel):
    id: str
    source_text: str
    start: float
    end: float
    speaker_id: str
    before_text: str = ""
    after_text: str = ""
    current_translation: str = ""
    max_raw_duration: float | None = None
    shorten: bool = False


class TranslationResult(BaseModel):
    id: str
    text: str
    provider: str
    model: str
    is_mock: bool = False
    retries: int = 0
    warnings: list[str] = Field(default_factory=list)


class TTSRequest(BaseModel):
    segment_id: str
    text: str
    language: str
    speaker_id: str
    reference_audio: str | None = None
    reference_text: str | None = None
    output_path: str
    clone_voice: bool = True


class TTSResult(BaseModel):
    duration: float
    sample_rate: int
    provider: str
    model: str
    is_mock: bool = False
    cloning_used: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class SeparationResult(BaseModel):
    vocals_path: str
    no_vocals_path: str
    provider: str
    model: str
    is_mock: bool = False
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ReferenceInfo(BaseModel):
    speaker_id: str
    path: str
    start: float
    end: float
    duration: float
    segment_ids: list[str] = Field(default_factory=list)
    reference_text: str = ""
    warnings: list[str] = Field(default_factory=list)
    score: float | None = None


class SegmentEdit(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    source_text: str | None = None
    translation: str | None = None
    speaker_id: str | None = None
    reference_audio: str | None = None
    reference_text: str | None = None


class RevisionRequest(BaseModel):
    segments: list[SegmentEdit] = Field(default_factory=list)
    retranslate_ids: list[str] = Field(default_factory=list)
    regenerate_tts_ids: list[str] = Field(default_factory=list)
    align_only: bool = False
    reason: str | None = None


class SpeakerMapping(BaseModel):
    reference_audio: str | None = None
    reference_text: str | None = None


class SpeakerMappingUpdate(BaseModel):
    speakers: dict[str, SpeakerMapping]
