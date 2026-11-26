from __future__ import annotations

import importlib.metadata
import sys
from pathlib import Path

from dubber.adapters.base import SeparationAdapter
from dubber.config import DemucsSettings
from dubber.errors import SeparationError
from dubber.media import run_command
from dubber.models import SeparationResult


class DemucsSeparationAdapter(SeparationAdapter):
    provider = "demucs"

    def __init__(self, settings: DemucsSettings):
        self.settings = settings

    @staticmethod
    def installed() -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("demucs") is not None
        except (ImportError, ValueError):
            return False

    @staticmethod
    def version() -> str | None:
        try:
            return importlib.metadata.version("demucs")
        except importlib.metadata.PackageNotFoundError:
            return None

    def separate(self, audio_path: Path, work_dir: Path) -> SeparationResult:
        if not self.installed():
            raise SeparationError(
                "Demucs is not installed. Install it with `pip install -e '.[separation]'`, "
                "choose another separation adapter, or explicitly allow degraded audio.",
                stage="separate",
            )
        output_root = work_dir / "demucs"
        output_root.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            "-m",
            "demucs.separate",
            "--two-stems=vocals",
            "-n",
            self.settings.model,
            "--device",
            self.settings.device,
            "-o",
            output_root,
            audio_path,
        ]
        if self.settings.segment:
            command.extend(["--segment", str(self.settings.segment)])
        try:
            run_command(command, timeout=None, stage="separate")
        except Exception as exc:
            if isinstance(exc, SeparationError):
                raise
            raise SeparationError(
                "Demucs separation failed. The original full mix was NOT used as no_vocals. "
                "Check model download/device logs or explicitly enable degraded audio.",
                stage="separate",
                details=getattr(exc, "details", str(exc)),
            ) from exc

        vocals_candidates = sorted(output_root.rglob("vocals.wav"), key=lambda path: path.stat().st_mtime)
        no_vocals_candidates = sorted(
            output_root.rglob("no_vocals.wav"), key=lambda path: path.stat().st_mtime
        )
        if not vocals_candidates or not no_vocals_candidates:
            raise SeparationError(
                "Demucs finished but vocals.wav/no_vocals.wav were not found; refusing to continue",
                stage="separate",
            )
        vocals = vocals_candidates[-1]
        no_vocals = no_vocals_candidates[-1]
        return SeparationResult(
            vocals_path=str(vocals.relative_to(work_dir)),
            no_vocals_path=str(no_vocals.relative_to(work_dir)),
            provider="demucs",
            model=self.settings.model,
            metadata={
                "version": self.version(),
                "device": self.settings.device,
                "segment": self.settings.segment,
                "two_stems": "vocals",
            },
            warnings=[],
        )
