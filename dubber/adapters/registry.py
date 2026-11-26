from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache
from typing import Any

from dubber.adapters.asr import FasterWhisperASRAdapter, OpenAICompatibleASRAdapter
from dubber.adapters.base import (
    ASRAdapter,
    DiarizationAdapter,
    SeparationAdapter,
    TranslationAdapter,
    TTSAdapter,
)
from dubber.adapters.diarization import PyannoteDiarizationAdapter
from dubber.adapters.mock import (
    MockASRAdapter,
    MockSeparationAdapter,
    MockTranslator,
    MockTTSAdapter,
    PassthroughSeparationAdapter,
    SingleSpeakerDiarizationAdapter,
)
from dubber.adapters.separation import DemucsSeparationAdapter
from dubber.adapters.translation import OpenAICompatibleTranslator
from dubber.adapters.tts import (
    EdgeTTSAdapter,
    F5TTSAdapter,
    FliteTTSAdapter,
    OpenAICompatibleTTSAdapter,
)
from dubber.config import Settings
from dubber.errors import AdapterError


@lru_cache(maxsize=1)
def flite_available() -> bool:
    binary = os.getenv("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if not binary:
        return False
    try:
        result = subprocess.run(
            [binary, "-hide_banner", "-h", "filter=flite"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "flite AVOptions" in (result.stdout + result.stderr)


class AdapterRegistry:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._cache: dict[tuple[str, str], Any] = {}

    def _cached(self, kind: str, name: str, factory):
        key = (kind, name)
        if key not in self._cache:
            self._cache[key] = factory()
        return self._cache[key]

    def separation(self, name: str, *, allow_degraded: bool = False) -> SeparationAdapter:
        if name == "demucs":
            return self._cached(
                "separation", name, lambda: DemucsSeparationAdapter(self.settings.adapters.demucs)
            )
        if name == "mock":
            return self._cached("separation", name, MockSeparationAdapter)
        if name == "none":
            return PassthroughSeparationAdapter(allow_degraded=allow_degraded)
        raise AdapterError(f"Unknown separation adapter: {name}")

    def asr(self, name: str) -> ASRAdapter:
        if name == "faster_whisper":
            return self._cached(
                "asr", name, lambda: FasterWhisperASRAdapter(self.settings.adapters.faster_whisper)
            )
        if name == "openai_compatible":
            return self._cached(
                "asr", name, lambda: OpenAICompatibleASRAdapter(self.settings.adapters.openai_compatible)
            )
        if name == "mock":
            return self._cached(
                "asr",
                name,
                lambda: MockASRAdapter(self.settings.adapters.mock.fixture_path),
            )
        raise AdapterError(f"Unknown ASR adapter: {name}")

    def diarization(self, name: str) -> DiarizationAdapter:
        if name == "single":
            return self._cached("diarization", name, SingleSpeakerDiarizationAdapter)
        if name == "pyannote":
            return self._cached(
                "diarization", name, lambda: PyannoteDiarizationAdapter(self.settings.adapters.pyannote)
            )
        raise AdapterError(f"Unknown diarization adapter: {name}")

    def translator(self, name: str) -> TranslationAdapter:
        if name == "openai_compatible":
            return self._cached(
                "translation",
                name,
                lambda: OpenAICompatibleTranslator(self.settings.adapters.openai_compatible),
            )
        if name == "mock":
            return self._cached(
                "translation",
                name,
                lambda: MockTranslator(self.settings.adapters.mock.fixture_path),
            )
        raise AdapterError(f"Unknown translation adapter: {name}")

    def tts(self, name: str) -> TTSAdapter:
        if name == "flite":
            return self._cached("tts", name, lambda: FliteTTSAdapter(self.settings.adapters.flite))
        if name == "edge":
            return self._cached("tts", name, lambda: EdgeTTSAdapter(self.settings.adapters.edge))
        if name == "openai_compatible":
            return self._cached(
                "tts", name, lambda: OpenAICompatibleTTSAdapter(self.settings.adapters.openai_compatible)
            )
        if name == "f5_tts":
            return self._cached("tts", name, lambda: F5TTSAdapter(self.settings.adapters.f5_tts))
        if name == "mock":
            cfg = self.settings.adapters.mock
            return self._cached(
                "tts",
                name,
                lambda: MockTTSAdapter(
                    sample_rate=cfg.tts_sample_rate,
                    base_duration=cfg.tts_base_duration,
                    seconds_per_char=cfg.tts_seconds_per_char,
                    max_duration=cfg.tts_max_duration,
                    tone_frequency=cfg.tone_frequency,
                ),
            )
        raise AdapterError(f"Unknown TTS adapter: {name}")

    def health(self) -> dict[str, Any]:
        openai_cfg = self.settings.adapters.openai_compatible
        openai_asr = OpenAICompatibleASRAdapter(openai_cfg)
        openai_translator = OpenAICompatibleTranslator(openai_cfg)
        openai_tts = OpenAICompatibleTTSAdapter(openai_cfg)
        pyannote = PyannoteDiarizationAdapter(self.settings.adapters.pyannote)
        f5 = F5TTSAdapter(self.settings.adapters.f5_tts)
        return {
            "separation": {
                "default": self.settings.pipeline.separation_provider,
                "providers": {
                    "demucs": {
                        "available": DemucsSeparationAdapter.installed(),
                        "installed": DemucsSeparationAdapter.installed(),
                        "model": self.settings.adapters.demucs.model,
                        "is_mock": False,
                    },
                    "none": {
                        "available": True,
                        "installed": True,
                        "degraded": True,
                        "is_mock": False,
                    },
                    "mock": {"available": True, "installed": True, "is_mock": True},
                },
            },
            "asr": {
                "default": self.settings.pipeline.asr_provider,
                "providers": {
                    "faster_whisper": {
                        "available": FasterWhisperASRAdapter.installed(),
                        "installed": FasterWhisperASRAdapter.installed(),
                        "model": self.settings.adapters.faster_whisper.model,
                        "is_mock": False,
                    },
                    "openai_compatible": {
                        "available": openai_asr.configured(),
                        "configured": openai_asr.configured(),
                        "model": openai_cfg.asr_model,
                        "is_mock": False,
                    },
                    "mock": {"available": True, "installed": True, "is_mock": True},
                },
            },
            "diarization": {
                "default": self.settings.pipeline.diarization_provider,
                "providers": {
                    "single": {
                        "available": True,
                        "installed": True,
                        "degraded": True,
                        "is_mock": False,
                    },
                    "pyannote": {
                        "available": pyannote.installed() and pyannote.configured(),
                        "installed": pyannote.installed(),
                        "configured": pyannote.configured(),
                        "model": self.settings.adapters.pyannote.model,
                        "is_mock": False,
                    },
                },
            },
            "translation": {
                "default": self.settings.pipeline.translation_provider,
                "providers": {
                    "openai_compatible": {
                        "available": openai_translator.configured(),
                        "configured": openai_translator.configured(),
                        "model": openai_cfg.translation_model,
                        "is_mock": False,
                    },
                    "mock": {"available": True, "installed": True, "is_mock": True},
                },
            },
            "tts": {
                "default": self.settings.pipeline.tts_provider,
                "fallback": self.settings.pipeline.tts_fallback_provider,
                "providers": {
                    "flite": {
                        "available": flite_available(),
                        "installed": flite_available(),
                        "voice": self.settings.adapters.flite.voice,
                        "supports_cloning": False,
                        "is_mock": False,
                    },
                    "edge": {
                        "available": EdgeTTSAdapter.installed(),
                        "installed": EdgeTTSAdapter.installed(),
                        "voice": self.settings.adapters.edge.voice,
                        "supports_cloning": False,
                        "is_mock": False,
                    },
                    "openai_compatible": {
                        "available": openai_tts.configured(),
                        "configured": openai_tts.configured(),
                        "model": openai_cfg.tts_model,
                        "voice": openai_cfg.tts_voice,
                        "supports_cloning": False,
                        "is_mock": False,
                    },
                    "f5_tts": {
                        "available": f5.installed(),
                        "installed": f5.installed(),
                        "model": self.settings.adapters.f5_tts.model,
                        "supports_cloning": True,
                        "is_mock": False,
                    },
                    "mock": {
                        "available": True,
                        "installed": True,
                        "supports_cloning": False,
                        "is_mock": True,
                    },
                },
            },
        }

    def warnings(self, health: dict[str, Any] | None = None) -> list[str]:
        health = health or self.health()
        warnings: list[str] = []
        if (
            not health["asr"]["providers"]["faster_whisper"]["installed"]
            and not health["asr"]["providers"]["openai_compatible"]["configured"]
        ):
            warnings.append(
                "No real ASR is ready. Install faster-whisper or set the configured ASR credential; "
                "mock ASR is test-only."
            )
        if not health["translation"]["providers"]["openai_compatible"]["configured"]:
            warnings.append(
                "No real translation service is configured. Set the translation API key/base URL; "
                "mock translation is test-only."
            )
        if not health["separation"]["providers"]["demucs"]["installed"]:
            warnings.append(
                "Demucs is not installed. High-quality separation is unavailable unless another "
                "separation adapter is configured; degraded mode must be explicitly enabled."
            )
        if (
            not health["tts"]["providers"]["flite"]["available"]
            and not health["tts"]["providers"]["edge"]["available"]
            and not health["tts"]["providers"]["openai_compatible"]["available"]
        ):
            warnings.append(
                "No real TTS is ready. Install FFmpeg libflite, install edge-tts, "
                "or configure the TTS service."
            )
        return warnings
