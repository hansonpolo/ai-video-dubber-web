from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from dubber.adapters.base import DiarizationAdapter, DiarizationResult
from dubber.config import PyannoteSettings
from dubber.errors import AdapterError
from dubber.models import Line


class PyannoteDiarizationAdapter(DiarizationAdapter):
    provider = "pyannote"

    def __init__(self, settings: PyannoteSettings):
        self.settings = settings

    @staticmethod
    def installed() -> bool:
        try:
            return importlib.util.find_spec("pyannote.audio") is not None
        except (ImportError, ValueError):
            return False

    def configured(self) -> bool:
        return bool(os.getenv(self.settings.token_env))

    def assign_speakers(self, lines: list[Line], audio_path: Path) -> DiarizationResult:
        if not self.installed():
            raise AdapterError(
                "pyannote.audio is not installed; install `.[diarization]` or use the "
                "single-speaker fallback",
                stage="asr",
            )
        token = os.getenv(self.settings.token_env)
        if not token:
            raise AdapterError(
                f"pyannote requires the accepted model terms and {self.settings.token_env}; "
                "set the token or use the single-speaker fallback",
                stage="asr",
            )
        try:
            from pyannote.audio import Pipeline

            try:
                pipeline = Pipeline.from_pretrained(self.settings.model, token=token)
            except TypeError:
                pipeline = Pipeline.from_pretrained(self.settings.model, use_auth_token=token)
            if pipeline is None:
                raise AdapterError("pyannote could not load the diarization pipeline", stage="asr")
            diarization = pipeline(str(audio_path))
            turns: list[tuple[float, float, str]] = []
            for turn, _, speaker in diarization.itertracks(yield_label=True):
                turns.append((float(turn.start), float(turn.end), str(speaker)))
        except Exception as exc:
            if isinstance(exc, AdapterError):
                raise
            raise AdapterError(
                "Speaker diarization failed; the pipeline can fall back to one speaker",
                stage="asr",
                details=str(exc)[-4000:],
            ) from exc

        if not turns:
            raise AdapterError("pyannote returned no speaker turns", stage="asr")

        for line in lines:
            scores: dict[str, float] = {}
            for start, end, speaker in turns:
                overlap = max(0.0, min(line.end, end) - max(line.start, start))
                if overlap > 0:
                    scores[speaker] = scores.get(speaker, 0.0) + overlap
            if scores:
                line.speaker_id = max(scores, key=scores.get)
            else:
                midpoint = (line.start + line.end) / 2
                nearest = min(turns, key=lambda turn: abs((turn[0] + turn[1]) / 2 - midpoint))
                line.speaker_id = nearest[2]
                line.warnings.append("No overlapping diarization turn; assigned nearest speaker")

        speakers = sorted({line.speaker_id for line in lines})
        return DiarizationResult(
            lines=lines,
            metadata={
                "provider": "pyannote",
                "model": self.settings.model,
                "speaker_count": len(speakers),
                "speakers": speakers,
                "turn_count": len(turns),
            },
            warnings=[],
        )
