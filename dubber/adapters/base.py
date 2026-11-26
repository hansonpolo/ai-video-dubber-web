from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dubber.models import (
    Line,
    SeparationResult,
    TranslationItem,
    TranslationResult,
    TTSRequest,
    TTSResult,
)


@dataclass
class ASRResult:
    lines: list[Line]
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class DiarizationResult:
    lines: list[Line]
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class SeparationAdapter(ABC):
    provider = "base"
    is_mock = False

    @abstractmethod
    def separate(self, audio_path: Path, work_dir: Path) -> SeparationResult:
        raise NotImplementedError


class ASRAdapter(ABC):
    provider = "base"
    is_mock = False

    @abstractmethod
    def transcribe(self, audio_path: Path, language: str, media_duration: float) -> ASRResult:
        raise NotImplementedError


class DiarizationAdapter(ABC):
    provider = "base"
    is_mock = False

    @abstractmethod
    def assign_speakers(self, lines: list[Line], audio_path: Path) -> DiarizationResult:
        raise NotImplementedError


class TranslationAdapter(ABC):
    provider = "base"
    is_mock = False

    @abstractmethod
    def translate_batch(
        self,
        items: list[TranslationItem],
        *,
        source_language: str,
        target_language: str,
    ) -> list[TranslationResult]:
        raise NotImplementedError


class TTSAdapter(ABC):
    provider = "base"
    is_mock = False
    supports_cloning = False

    @abstractmethod
    def synthesize(self, request: TTSRequest) -> TTSResult:
        raise NotImplementedError
