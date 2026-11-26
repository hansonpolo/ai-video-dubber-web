from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path

import httpx

from dubber.adapters.base import TTSAdapter
from dubber.config import EdgeTTSSettings, F5TTSSettings, FliteSettings, OpenAICompatibleSettings
from dubber.errors import AdapterError
from dubber.media import ffmpeg_binary, measure_audio, redact_text, run_command
from dubber.models import TTSRequest, TTSResult


class FliteTTSAdapter(TTSAdapter):
    provider = "flite"
    supports_cloning = False

    def __init__(self, settings: FliteSettings):
        self.settings = settings

    def synthesize(self, request: TTSRequest) -> TTSResult:
        if request.language.split("-")[0] != "en":
            raise AdapterError(
                "The local Flite voice only supports English. Choose openai_compatible, F5-TTS, "
                "or another multilingual TTS adapter for this target language.",
                stage="tts",
            )
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        text_path = output.with_suffix(".txt")
        text_path.write_text(request.text, encoding="utf-8")
        filter_graph = f"flite=textfile={text_path.name}:voice={self.settings.voice}"
        run_command(
            [
                ffmpeg_binary(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                filter_graph,
                "-ac",
                "1",
                "-ar",
                "48000",
                "-c:a",
                "pcm_s16le",
                output.name,
            ],
            cwd=output.parent,
            stage="tts",
        )
        duration, sample_rate = measure_audio(output)
        return TTSResult(
            duration=duration,
            sample_rate=sample_rate or 48000,
            provider="flite",
            model=self.settings.voice,
            is_mock=False,
            cloning_used=False,
            metadata={
                "engine": "FFmpeg libflite",
                "local": True,
                "notice": "Flite is a non-cloning synthetic English voice.",
            },
        )


class EdgeTTSAdapter(TTSAdapter):
    provider = "edge"
    supports_cloning = False

    def __init__(self, settings: EdgeTTSSettings):
        self.settings = settings

    @staticmethod
    def installed() -> bool:
        try:
            return importlib.util.find_spec("edge_tts") is not None
        except (ImportError, ValueError):
            return False

    def _voices(self) -> list[str]:
        voices = [self.settings.voice, *self.settings.fallback_voices]
        return [voice for voice in voices if voice]

    def synthesize(self, request: TTSRequest) -> TTSResult:
        if not self.installed():
            raise AdapterError(
                "edge-tts is not installed. Install the edge-tts package or choose another TTS adapter",
                stage="tts",
            )
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        mp3_path = output.with_suffix(".mp3")
        last_error: Exception | None = None
        used_voice = self.settings.voice
        for voice in self._voices():
            try:
                import edge_tts

                asyncio.run(
                    edge_tts.Communicate(
                        text=request.text,
                        voice=voice,
                        rate=self.settings.rate,
                        volume=self.settings.volume,
                        pitch=self.settings.pitch,
                    ).save(str(mp3_path))
                )
            except Exception as exc:
                last_error = exc
                continue
            if mp3_path.is_file() and mp3_path.stat().st_size > 1024:
                used_voice = voice
                last_error = None
                break
            last_error = AdapterError("edge-tts returned an empty audio payload", stage="tts")
        if last_error is not None or not mp3_path.is_file():
            raise AdapterError(
                "Edge TTS synthesis failed for this line",
                stage="tts",
                details=redact_text(str(last_error))[-2000:] if last_error else "",
            )
        run_command(
            [
                ffmpeg_binary(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                mp3_path.name,
                "-ac",
                "1",
                "-ar",
                "48000",
                "-c:a",
                "pcm_s16le",
                output.name,
            ],
            cwd=output.parent,
            stage="tts",
        )
        try:
            mp3_path.unlink()
        except OSError:
            pass
        duration, sample_rate = measure_audio(output)
        return TTSResult(
            duration=duration,
            sample_rate=sample_rate or 48000,
            provider="edge",
            model=used_voice,
            is_mock=False,
            cloning_used=False,
            metadata={
                "engine": "Microsoft Edge neural TTS",
                "voice": used_voice,
                "rate": self.settings.rate,
                "notice": "Edge neural voice is a non-cloning TTS; speaker cloning is not used.",
            },
        )


class OpenAICompatibleTTSAdapter(TTSAdapter):
    provider = "openai_compatible"
    supports_cloning = False

    def __init__(self, settings: OpenAICompatibleSettings):
        self.settings = settings
        self.api_key = os.getenv(settings.api_key_env, "")

    def configured(self) -> bool:
        if self.api_key:
            return True
        return any(host in self.settings.base_url for host in ("localhost", "127.0.0.1", "0.0.0.0"))

    def synthesize(self, request: TTSRequest) -> TTSResult:
        if not self.configured():
            raise AdapterError(
                f"TTS credentials are missing: set {self.settings.api_key_env} or select another TTS adapter",
                stage="tts",
            )
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        url = self.settings.base_url.rstrip("/") + "/audio/speech"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            with httpx.Client(timeout=self.settings.timeout_seconds) as client:
                response = client.post(
                    url,
                    headers=headers,
                    json={
                        "model": self.settings.tts_model,
                        "voice": self.settings.tts_voice,
                        "input": request.text,
                        "response_format": "wav",
                    },
                )
                response.raise_for_status()
                content = response.content
        except httpx.HTTPStatusError as exc:
            raise AdapterError(
                f"TTS service returned HTTP {exc.response.status_code}",
                stage="tts",
                details=redact_text(exc.response.text)[-3000:],
            ) from exc
        except httpx.HTTPError as exc:
            raise AdapterError(
                "TTS service request failed", stage="tts", details=redact_text(str(exc))
            ) from exc
        if len(content) < 1024:
            raise AdapterError(
                "TTS service returned an empty or unexpectedly short audio response", stage="tts"
            )
        output.write_bytes(content)
        duration, sample_rate = measure_audio(output)
        return TTSResult(
            duration=duration,
            sample_rate=sample_rate or 24000,
            provider="openai_compatible",
            model=self.settings.tts_model,
            is_mock=False,
            cloning_used=False,
            metadata={"voice": self.settings.tts_voice, "response_bytes": len(content)},
        )


class F5TTSAdapter(TTSAdapter):
    provider = "f5_tts"
    supports_cloning = True

    def __init__(self, settings: F5TTSSettings):
        self.settings = settings
        self._model = None

    @staticmethod
    def installed() -> bool:
        try:
            return importlib.util.find_spec("f5_tts") is not None
        except (ImportError, ValueError):
            return False

    def _load_model(self):
        if self._model is not None:
            return self._model
        if not self.installed():
            raise AdapterError(
                "F5-TTS is not installed. Install the optional cloning dependencies and model, "
                "or select flite/openai_compatible for ordinary TTS.",
                stage="tts",
            )
        try:
            from f5_tts.api import F5TTS

            self._model = F5TTS(model=self.settings.model, device=self.settings.device)
        except Exception as exc:
            raise AdapterError(
                "F5-TTS model initialization failed. First use may download model weights; "
                "check network, disk, and device settings.",
                stage="tts",
                details=redact_text(str(exc))[-5000:],
            ) from exc
        return self._model

    def synthesize(self, request: TTSRequest) -> TTSResult:
        if not request.clone_voice:
            raise AdapterError(
                "F5-TTS is configured as a cloning adapter and clone_voice is disabled", stage="tts"
            )
        if not request.reference_audio or not Path(request.reference_audio).is_file():
            raise AdapterError(
                f"No valid speaker reference audio for {request.speaker_id}; cannot clone this voice",
                stage="tts",
            )
        if not request.reference_text:
            raise AdapterError(
                f"Missing transcript for {request.speaker_id} reference audio; F5-TTS needs reference text",
                stage="tts",
            )
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        model = self._load_model()
        try:
            model.infer(
                ref_file=request.reference_audio,
                ref_text=request.reference_text,
                gen_text=request.text,
                file_wave=str(output),
                seed=self.settings.seed,
                show_info=lambda *args, **kwargs: None,
            )
        except Exception as exc:
            raise AdapterError(
                "F5-TTS synthesis failed for this line",
                stage="tts",
                details=redact_text(str(exc))[-5000:],
            ) from exc
        duration, sample_rate = measure_audio(output)
        return TTSResult(
            duration=duration,
            sample_rate=sample_rate or 24000,
            provider="f5_tts",
            model=self.settings.model,
            is_mock=False,
            cloning_used=True,
            metadata={
                "reference_audio": Path(request.reference_audio).name,
                "speaker_id": request.speaker_id,
                "seed": self.settings.seed,
            },
        )
