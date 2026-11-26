from __future__ import annotations

import json
import math
import wave
from array import array
from pathlib import Path
from typing import Any

from dubber.adapters.base import (
    ASRAdapter,
    ASRResult,
    DiarizationAdapter,
    DiarizationResult,
    SeparationAdapter,
    TranslationAdapter,
    TTSAdapter,
)
from dubber.errors import AdapterError, SeparationError
from dubber.media import ffmpeg_binary, measure_audio, run_command
from dubber.models import (
    Line,
    SeparationResult,
    TranslationItem,
    TranslationResult,
    TTSRequest,
    TTSResult,
    Word,
)


def _load_fixture(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    fixture_path = Path(path).expanduser()
    if not fixture_path.is_absolute():
        fixture_path = Path.cwd() / fixture_path
    if not fixture_path.is_file():
        raise AdapterError(f"Mock fixture not found: {fixture_path}")
    try:
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdapterError(f"Cannot read mock fixture JSON: {fixture_path}") from exc
    if isinstance(data, list):
        return {"segments": data}
    if isinstance(data, dict):
        return data
    raise AdapterError("Mock fixture must be a JSON list or object")


class MockASRAdapter(ASRAdapter):
    provider = "mock"
    is_mock = True

    def __init__(self, fixture_path: str | None = None):
        self.fixture_path = fixture_path
        self.fixture = _load_fixture(fixture_path)

    def transcribe(self, audio_path: Path, language: str, media_duration: float) -> ASRResult:
        raw_segments = self.fixture.get("segments") or self.fixture.get("lines")
        warnings = ["MOCK ASR: transcript is synthetic fixture data, not speech recognition."]
        if raw_segments is None:
            end = min(media_duration, 3.2)
            if end <= 0.25:
                end = media_duration
            raw_segments = [
                {
                    "start": 0.0,
                    "end": max(0.2, end),
                    "text": "这是一个用于流程测试的模拟台词。",
                    "speaker_id": "SPEAKER_00",
                    "translation": "This is a mock line for pipeline testing.",
                }
            ]
            warnings.append("No mock fixture was configured; generated one synthetic line.")
        if not isinstance(raw_segments, list):
            raise AdapterError("Mock ASR fixture segments must be a list")

        lines: list[Line] = []
        for index, item in enumerate(raw_segments):
            if not isinstance(item, dict):
                raise AdapterError(f"Mock segment {index + 1} must be an object")
            start = float(item.get("start", item.get("start_time", 0)))
            end = float(item.get("end", item.get("end_time", start + 1)))
            text = str(item.get("source_text", item.get("text", "")))
            words = [
                Word(
                    start=float(word.get("start", start)),
                    end=float(word.get("end", end)),
                    word=str(word.get("word", word.get("text", ""))),
                    probability=word.get("probability"),
                )
                for word in item.get("words", [])
                if isinstance(word, dict)
            ]
            line = Line(
                id=str(item.get("id") or f"mock_{index + 1:04d}"),
                start=start,
                end=end,
                source_text=text,
                speaker_id=str(item.get("speaker_id", "SPEAKER_00")),
                words=words,
                confidence=item.get("confidence"),
            )
            lines.append(line)

        return ASRResult(
            lines=lines,
            metadata={
                "provider": "mock",
                "model": "fixture-v1",
                "is_mock": True,
                "fixture": Path(self.fixture_path).name if self.fixture_path else None,
            },
            warnings=warnings,
        )


class SingleSpeakerDiarizationAdapter(DiarizationAdapter):
    provider = "single"

    def assign_speakers(self, lines: list[Line], audio_path: Path) -> DiarizationResult:
        for line in lines:
            line.speaker_id = "SPEAKER_00"
        return DiarizationResult(
            lines=lines,
            metadata={
                "provider": "single",
                "method": "single-speaker-fallback",
                "degraded": True,
                "speaker_count": 1,
            },
            warnings=[
                "Speaker diarization was not run; all lines use SPEAKER_00. "
                "Configure pyannote for multiple speakers."
            ],
        )


class MockTranslator(TranslationAdapter):
    provider = "mock"
    is_mock = True

    def __init__(self, fixture_path: str | None = None):
        self.fixture_path = fixture_path
        self.fixture = _load_fixture(fixture_path)
        self.by_id: dict[str, dict[str, Any]] = {}
        self.by_text: dict[str, dict[str, Any]] = {}
        for item in self.fixture.get("segments", self.fixture.get("lines", [])) or []:
            if not isinstance(item, dict):
                continue
            if item.get("id"):
                self.by_id[str(item["id"])] = item
            text = item.get("source_text", item.get("text"))
            if text:
                self.by_text[str(text)] = item

    def _fixture_item(self, item: TranslationItem) -> dict[str, Any]:
        return self.by_id.get(item.id) or self.by_text.get(item.source_text) or {}

    def translate_batch(
        self,
        items: list[TranslationItem],
        *,
        source_language: str,
        target_language: str,
    ) -> list[TranslationResult]:
        results: list[TranslationResult] = []
        for item in items:
            fixture_item = self._fixture_item(item)
            text = fixture_item.get("translation") or fixture_item.get("target_text")
            if item.shorten:
                text = (
                    fixture_item.get("short_translation")
                    or fixture_item.get("shortened_translation")
                    or self._shorten(item.current_translation or str(text or ""))
                )
            if not text:
                text = (
                    "This is a short mock translation."
                    if item.shorten
                    else "This is a clearly marked mock translation."
                )
            if target_language.split("-")[0] != "en" and not fixture_item.get("translation"):
                text = f"[MOCK {target_language}] {text}"
            results.append(
                TranslationResult(
                    id=item.id,
                    text=str(text),
                    provider="mock",
                    model="fixture-v1",
                    is_mock=True,
                    warnings=["MOCK TRANSLATION: output is not a real machine translation."],
                )
            )
        return results

    @staticmethod
    def _shorten(text: str) -> str:
        words = text.split()
        if len(words) <= 3:
            return "Brief mock line."
        return " ".join(words[: max(3, len(words) // 2)]).rstrip(" ,;:") + "."


class MockTTSAdapter(TTSAdapter):
    provider = "mock"
    is_mock = True

    def __init__(
        self,
        *,
        sample_rate: int = 24000,
        base_duration: float = 0.32,
        seconds_per_char: float = 0.045,
        max_duration: float = 15.0,
        tone_frequency: float = 330.0,
    ):
        self.sample_rate = sample_rate
        self.base_duration = base_duration
        self.seconds_per_char = seconds_per_char
        self.max_duration = max_duration
        self.tone_frequency = tone_frequency

    def synthesize(self, request: TTSRequest) -> TTSResult:
        if not request.text.strip():
            raise AdapterError("MockTTS received empty text")
        duration = min(
            self.max_duration,
            max(0.25, self.base_duration + len(request.text) * self.seconds_per_char),
        )
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        sample_count = int(duration * self.sample_rate)
        samples = array("h")
        fade = min(sample_count // 2, int(self.sample_rate * 0.02))
        for index in range(sample_count):
            envelope = 1.0
            if fade and index < fade:
                envelope = index / fade
            elif fade and index >= sample_count - fade:
                envelope = (sample_count - index) / fade
            value = int(
                1100 * envelope * math.sin(2 * math.pi * self.tone_frequency * index / self.sample_rate)
            )
            samples.append(value)
        with wave.open(str(output), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(self.sample_rate)
            wav_file.writeframes(samples.tobytes())
        actual_duration, actual_rate = measure_audio(output)
        return TTSResult(
            duration=actual_duration,
            sample_rate=actual_rate or self.sample_rate,
            provider="mock",
            model="synthetic-tone-v1",
            is_mock=True,
            cloning_used=False,
            metadata={
                "notice": "MOCK TTS: this is a synthetic marker tone, not speech or voice cloning.",
                "text_length": len(request.text),
            },
        )


class MockSeparationAdapter(SeparationAdapter):
    provider = "mock"
    is_mock = True

    def separate(self, audio_path: Path, work_dir: Path) -> SeparationResult:
        work_dir.mkdir(parents=True, exist_ok=True)
        vocals = work_dir / "vocals.wav"
        no_vocals = work_dir / "no_vocals.wav"
        run_command(
            [
                ffmpeg_binary(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                audio_path,
                "-ac",
                "2",
                "-ar",
                "44100",
                "-c:a",
                "pcm_s16le",
                vocals,
            ],
            stage="separate",
        )
        run_command(
            [
                ffmpeg_binary(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                audio_path,
                "-af",
                "volume=0",
                "-ac",
                "2",
                "-ar",
                "44100",
                "-c:a",
                "pcm_s16le",
                no_vocals,
            ],
            stage="separate",
        )
        return SeparationResult(
            vocals_path="vocals.wav",
            no_vocals_path="no_vocals.wav",
            provider="mock",
            model="silent-background-fixture-v1",
            is_mock=True,
            degraded=True,
            warnings=[
                "MOCK SEPARATION: vocals are the untouched source audio and no_vocals is silent. "
                "No real source separation or BGM preservation was performed."
            ],
            metadata={"fixture": True},
        )


class PassthroughSeparationAdapter(SeparationAdapter):
    provider = "none"

    def __init__(self, allow_degraded: bool = False):
        self.allow_degraded = allow_degraded

    def separate(self, audio_path: Path, work_dir: Path) -> SeparationResult:
        if not self.allow_degraded:
            raise SeparationError(
                "No vocal separation adapter is available. Install Demucs or explicitly enable "
                "degraded audio mode; the original full mix will not silently be treated as BGM.",
                stage="separate",
            )
        work_dir.mkdir(parents=True, exist_ok=True)
        vocals = work_dir / "vocals.wav"
        no_vocals = work_dir / "no_vocals.wav"
        for output in (vocals, no_vocals):
            run_command(
                [
                    ffmpeg_binary(),
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    audio_path,
                    "-ac",
                    "2",
                    "-ar",
                    "44100",
                    "-c:a",
                    "pcm_s16le",
                    output,
                ],
                stage="separate",
            )
        return SeparationResult(
            vocals_path="vocals.wav",
            no_vocals_path="no_vocals.wav",
            provider="none",
            model="degraded-full-mix-passthrough",
            degraded=True,
            warnings=[
                "DEGRADED AUDIO: no separation was performed. The original full mix, including Chinese "
                "vocals, is retained under the English dubbing. Background music is preserved."
            ],
            metadata={"original_mix_retained": True},
        )
