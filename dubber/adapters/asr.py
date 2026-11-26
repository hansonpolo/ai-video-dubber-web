from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import httpx

from dubber.adapters.base import ASRAdapter, ASRResult
from dubber.config import FasterWhisperSettings, OpenAICompatibleSettings
from dubber.errors import AdapterError
from dubber.media import redact_text
from dubber.models import Line, Word


class FasterWhisperASRAdapter(ASRAdapter):
    provider = "faster_whisper"

    def __init__(self, settings: FasterWhisperSettings):
        self.settings = settings

    @staticmethod
    def installed() -> bool:
        try:
            return importlib.util.find_spec("faster_whisper") is not None
        except (ImportError, ValueError):
            return False

    def transcribe(self, audio_path: Path, language: str, media_duration: float) -> ASRResult:
        if not self.installed():
            raise AdapterError(
                "faster-whisper is not installed. Install it with `pip install -e '.[asr]'` "
                "or select the openai_compatible/mock ASR adapter.",
                stage="asr",
            )
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise AdapterError("faster-whisper import failed", stage="asr") from exc

        try:
            model = WhisperModel(
                self.settings.model,
                device=self.settings.device,
                compute_type=self.settings.compute_type,
                download_root=self.settings.download_root,
            )
            segments, info = model.transcribe(
                str(audio_path),
                language=language.split("-")[0],
                beam_size=self.settings.beam_size,
                word_timestamps=True,
                vad_filter=True,
                initial_prompt=self.settings.initial_prompt,
                hotwords=self.settings.hotwords,
                condition_on_previous_text=self.settings.condition_on_previous_text,
                hallucination_silence_threshold=self.settings.hallucination_silence_threshold,
                vad_parameters={"min_silence_duration_ms": 350},
            )
            lines: list[Line] = []
            for index, segment in enumerate(segments):
                words = [
                    Word(
                        start=float(word.start),
                        end=float(word.end),
                        word=str(word.word),
                        probability=getattr(word, "probability", None),
                    )
                    for word in (segment.words or [])
                    if word.start is not None and word.end is not None
                ]
                avg_logprob = getattr(segment, "avg_logprob", None)
                confidence = math.exp(max(-1.0, min(0.0, avg_logprob))) if avg_logprob is not None else None
                lines.append(
                    Line(
                        id=f"raw_{index + 1:04d}",
                        start=float(segment.start),
                        end=float(segment.end),
                        source_text=str(segment.text).strip(),
                        words=words,
                        confidence=confidence,
                    )
                )
        except Exception as exc:
            if isinstance(exc, AdapterError):
                raise
            raise AdapterError(
                "faster-whisper transcription failed. Check the model name, download access, "
                "and device settings.",
                stage="asr",
                details=redact_text(str(exc))[-5000:],
            ) from exc

        return ASRResult(
            lines=lines,
            metadata={
                "provider": "faster_whisper",
                "model": self.settings.model,
                "device": self.settings.device,
                "compute_type": self.settings.compute_type,
                "detected_language": getattr(info, "language", language),
                "language_probability": getattr(info, "language_probability", None),
                "duration": getattr(info, "duration", media_duration),
                "word_timestamps": True,
            },
            warnings=[] if lines else ["No speech segments were returned by ASR."],
        )


class OpenAICompatibleASRAdapter(ASRAdapter):
    provider = "openai_compatible"

    def __init__(self, settings: OpenAICompatibleSettings):
        self.settings = settings
        self.api_key = __import__("os").environ.get(settings.api_key_env, "")

    def configured(self) -> bool:
        if self.api_key:
            return True
        return any(host in self.settings.base_url for host in ("localhost", "127.0.0.1", "0.0.0.0"))

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def transcribe(self, audio_path: Path, language: str, media_duration: float) -> ASRResult:
        if not self.configured():
            raise AdapterError(
                f"ASR credentials are missing: set {self.settings.api_key_env} in the environment or .env",
                stage="asr",
            )
        url = self.settings.base_url.rstrip("/") + "/audio/transcriptions"
        try:
            with (
                audio_path.open("rb") as audio_file,
                httpx.Client(timeout=self.settings.timeout_seconds) as client,
            ):
                response = client.post(
                    url,
                    headers=self._headers(),
                    data={
                        "model": self.settings.asr_model,
                        "language": language.split("-")[0],
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": "segment",
                    },
                    files={"file": (audio_path.name, audio_file, "audio/wav")},
                )
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise AdapterError(
                f"ASR service returned HTTP {exc.response.status_code}",
                stage="asr",
                details=redact_text(exc.response.text)[-3000:],
            ) from exc
        except (httpx.HTTPError, ValueError, OSError) as exc:
            raise AdapterError(
                "ASR service request failed", stage="asr", details=redact_text(str(exc))
            ) from exc

        raw_segments = payload.get("segments") or []
        if not raw_segments and payload.get("text"):
            raise AdapterError(
                "The ASR response contains text but no segment timestamps; use an ASR implementation "
                "that returns segments or words.",
                stage="asr",
            )
        lines: list[Line] = []
        for index, segment in enumerate(raw_segments):
            words = [
                Word(
                    start=float(word["start"]),
                    end=float(word["end"]),
                    word=str(word.get("word", word.get("text", ""))),
                )
                for word in segment.get("words", [])
                if "start" in word and "end" in word
            ]
            lines.append(
                Line(
                    id=f"raw_{index + 1:04d}",
                    start=float(segment.get("start", 0)),
                    end=float(segment.get("end", 0)),
                    source_text=str(segment.get("text", "")).strip(),
                    words=words,
                )
            )
        return ASRResult(
            lines=lines,
            metadata={
                "provider": "openai_compatible",
                "model": self.settings.asr_model,
                "word_timestamps": any(line.words for line in lines),
                "response_language": payload.get("language"),
            },
            warnings=[] if lines else ["No speech segments were returned by ASR."],
        )
