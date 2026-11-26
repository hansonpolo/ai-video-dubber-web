from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if value.startswith("export "):
            value = value[7:].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ[key] = value


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: str = "data"
    max_upload_mb: int = 2048
    max_duration_seconds: float = 7200
    max_concurrent_jobs: int = 1
    min_free_disk_mb: int = 512
    log_max_entries: int = 1200


class PipelineSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_language: str = "zh"
    target_language: str = "en"
    separation_provider: str = "demucs"
    asr_provider: str = "faster_whisper"
    diarization_provider: str = "single"
    translation_provider: str = "openai_compatible"
    tts_provider: str = "flite"
    tts_fallback_provider: str = "flite"
    allow_degraded_audio: bool = False
    skip_unfit: bool = False
    clone_voice: bool = False
    max_tempo: float = 1.25
    allow_gap_borrowing: bool = True
    max_borrow_before: float = 1.2
    max_borrow_after: float = 1.8
    gap_safety: float = 0.12
    max_retranslation_retries: int = 1
    min_segment_duration: float = 0.8
    max_segment_duration: float = 12.0
    max_segment_chars: int = 48
    merge_gap: float = 0.35
    max_merge_gap: float = 0.8
    silence_noise_db: float = -35.0
    silence_min_duration: float = 0.15
    subtitle_mode: str = "box"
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


class OpenAICompatibleSettings(BaseModel):
    api_key_env: str = "OPENAI_API_KEY"
    base_url: str = "https://api.openai.com/v1"
    translation_model: str = "gpt-4o-mini"
    asr_model: str = "whisper-1"
    tts_model: str = "gpt-4o-mini-tts"
    tts_voice: str = "alloy"
    timeout_seconds: float = 180
    max_retries: int = 2
    batch_size: int = 20
    temperature: float = 0.3
    disable_thinking: bool = False
    terminology: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def normalize_chat_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value.endswith("/chat/completions"):
            value = value[: -len("/chat/completions")].rstrip("/")
        return value


class FasterWhisperSettings(BaseModel):
    model: str = "base"
    device: str = "cpu"
    compute_type: str = "int8"
    beam_size: int = 5
    download_root: str | None = None
    initial_prompt: str | None = None
    hotwords: str | None = None
    condition_on_previous_text: bool = True
    hallucination_silence_threshold: float | None = None


class DemucsSettings(BaseModel):
    model: str = "htdemucs"
    device: str = "cpu"
    segment: float | None = None


class PyannoteSettings(BaseModel):
    model: str = "pyannote/speaker-diarization-3.1"
    token_env: str = "HF_TOKEN"


class F5TTSSettings(BaseModel):
    model: str = "F5TTS_v1_Base"
    device: str = "cpu"
    seed: int = 42


class FliteSettings(BaseModel):
    voice: str = "slt"


class EdgeTTSSettings(BaseModel):
    voice: str = "en-US-GuyNeural"
    rate: str = "+0%"
    volume: str = "+0%"
    pitch: str = "+0Hz"
    fallback_voices: list[str] = ["en-US-ChristopherNeural", "en-GB-RyanNeural"]


class MockSettings(BaseModel):
    fixture_path: str | None = None
    tts_sample_rate: int = 24000
    tts_base_duration: float = 0.32
    tts_seconds_per_char: float = 0.045
    tts_max_duration: float = 15.0
    tone_frequency: float = 330.0


class AdapterSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    openai_compatible: OpenAICompatibleSettings = Field(default_factory=OpenAICompatibleSettings)
    faster_whisper: FasterWhisperSettings = Field(default_factory=FasterWhisperSettings)
    demucs: DemucsSettings = Field(default_factory=DemucsSettings)
    pyannote: PyannoteSettings = Field(default_factory=PyannoteSettings)
    f5_tts: F5TTSSettings = Field(default_factory=F5TTSSettings)
    flite: FliteSettings = Field(default_factory=FliteSettings)
    edge: EdgeTTSSettings = Field(default_factory=EdgeTTSSettings)
    mock: MockSettings = Field(default_factory=MockSettings)


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    server: ServerSettings = Field(default_factory=ServerSettings)
    pipeline: PipelineSettings = Field(default_factory=PipelineSettings)
    adapters: AdapterSettings = Field(default_factory=AdapterSettings)

    @property
    def data_dir(self) -> Path:
        path = Path(self.server.data_dir).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        return path.resolve()

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    def ensure_directories(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "tmp").mkdir(parents=True, exist_ok=True)


def _apply_env(raw: dict[str, Any]) -> dict[str, Any]:
    server = raw.setdefault("server", {})
    pipeline = raw.setdefault("pipeline", {})
    adapters = raw.setdefault("adapters", {})
    openai_cfg = adapters.setdefault("openai_compatible", {})
    whisper_cfg = adapters.setdefault("faster_whisper", {})
    demucs_cfg = adapters.setdefault("demucs", {})
    pyannote_cfg = adapters.setdefault("pyannote", {})
    f5_cfg = adapters.setdefault("f5_tts", {})
    mock_cfg = adapters.setdefault("mock", {})

    env_server = {
        "DUBBER_HOST": ("host", str),
        "DUBBER_PORT": ("port", int),
        "DUBBER_DATA_DIR": ("data_dir", str),
        "DUBBER_MAX_UPLOAD_MB": ("max_upload_mb", int),
        "DUBBER_MAX_DURATION_SECONDS": ("max_duration_seconds", float),
        "DUBBER_MAX_CONCURRENT_JOBS": ("max_concurrent_jobs", int),
        "DUBBER_MIN_FREE_DISK_MB": ("min_free_disk_mb", int),
    }
    for env_name, (key, converter) in env_server.items():
        if env_name in os.environ:
            try:
                server[key] = converter(os.environ[env_name])
            except ValueError:
                pass

    env_pipeline = {
        "DUBBER_SOURCE_LANGUAGE": ("source_language", str),
        "DUBBER_TARGET_LANGUAGE": ("target_language", str),
        "DUBBER_SEPARATION_PROVIDER": ("separation_provider", str),
        "DUBBER_ASR_PROVIDER": ("asr_provider", str),
        "DUBBER_DIARIZATION_PROVIDER": ("diarization_provider", str),
        "DUBBER_TRANSLATION_PROVIDER": ("translation_provider", str),
        "DUBBER_TTS_PROVIDER": ("tts_provider", str),
        "DUBBER_TTS_FALLBACK_PROVIDER": ("tts_fallback_provider", str),
        "DUBBER_SUBTITLE_MODE": ("subtitle_mode", str),
        "DUBBER_ALLOW_DEGRADED_AUDIO": ("allow_degraded_audio", bool),
        "DUBBER_SKIP_UNFIT": ("skip_unfit", bool),
        "DUBBER_CLONE_VOICE": ("clone_voice", bool),
        "DUBBER_ALLOW_GAP_BORROWING": ("allow_gap_borrowing", bool),
        "DUBBER_MAX_TEMPO": ("max_tempo", float),
        "DUBBER_MAX_BORROW_BEFORE": ("max_borrow_before", float),
        "DUBBER_MAX_BORROW_AFTER": ("max_borrow_after", float),
        "DUBBER_GAP_SAFETY": ("gap_safety", float),
        "DUBBER_MAX_RETRANSLATION_RETRIES": ("max_retranslation_retries", int),
        "DUBBER_BILINGUAL": ("bilingual", bool),
    }
    for env_name, (key, converter) in env_pipeline.items():
        if env_name in os.environ:
            try:
                if converter is bool:
                    pipeline[key] = _env_bool(env_name, bool(pipeline.get(key)))
                elif converter is float:
                    pipeline[key] = _env_float(env_name, float(pipeline.get(key)))
                elif converter is int:
                    pipeline[key] = _env_int(env_name, int(pipeline.get(key)))
                else:
                    pipeline[key] = os.environ[env_name]
            except (TypeError, ValueError):
                pass

    if os.getenv("OPENAI_BASE_URL"):
        openai_cfg["base_url"] = os.environ["OPENAI_BASE_URL"]
    if os.getenv("TRANSLATION_MODEL"):
        openai_cfg["translation_model"] = os.environ["TRANSLATION_MODEL"]
    if os.getenv("OPENAI_ASR_MODEL"):
        openai_cfg["asr_model"] = os.environ["OPENAI_ASR_MODEL"]
    if os.getenv("OPENAI_TTS_MODEL"):
        openai_cfg["tts_model"] = os.environ["OPENAI_TTS_MODEL"]
    if os.getenv("OPENAI_TTS_VOICE"):
        openai_cfg["tts_voice"] = os.environ["OPENAI_TTS_VOICE"]
    if os.getenv("OPENAI_DISABLE_THINKING"):
        openai_cfg["disable_thinking"] = _env_bool("OPENAI_DISABLE_THINKING", False)
    if os.getenv("WHISPER_MODEL"):
        whisper_cfg["model"] = os.environ["WHISPER_MODEL"]
    if os.getenv("WHISPER_DEVICE"):
        whisper_cfg["device"] = os.environ["WHISPER_DEVICE"]
    if os.getenv("WHISPER_INITIAL_PROMPT"):
        whisper_cfg["initial_prompt"] = os.environ["WHISPER_INITIAL_PROMPT"]
    if os.getenv("WHISPER_HOTWORDS"):
        whisper_cfg["hotwords"] = os.environ["WHISPER_HOTWORDS"]
    if os.getenv("DEMUCS_MODEL"):
        demucs_cfg["model"] = os.environ["DEMUCS_MODEL"]
    if os.getenv("PYANNOTE_MODEL"):
        pyannote_cfg["model"] = os.environ["PYANNOTE_MODEL"]
    if os.getenv("F5_TTS_MODEL"):
        f5_cfg["model"] = os.environ["F5_TTS_MODEL"]
    if os.getenv("F5_TTS_DEVICE"):
        f5_cfg["device"] = os.environ["F5_TTS_DEVICE"]
    if os.getenv("DUBBER_MOCK_FIXTURE"):
        mock_cfg["fixture_path"] = os.environ["DUBBER_MOCK_FIXTURE"]
    return raw


def _expand_env_vars(value: Any) -> Any:
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

    def expand_string(text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ValueError(f"Configuration references unset environment variable {name}")

        return pattern.sub(replace, text)

    if isinstance(value, str):
        return expand_string(value)
    if isinstance(value, dict):
        return {key: _expand_env_vars(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars(item) for item in value]
    return value


def load_settings(config_path: str | Path | None = None) -> Settings:
    _load_dotenv(PROJECT_ROOT / ".env")
    _load_dotenv(Path.cwd() / ".env")

    base_path = PROJECT_ROOT / "config.yaml"
    if not base_path.is_file():
        base_path = PROJECT_ROOT / "config.example.yaml"
    raw: dict[str, Any] = {}
    if base_path.is_file():
        raw = yaml.safe_load(base_path.read_text(encoding="utf-8")) or {}

    selected = config_path or os.getenv("DUBBER_CONFIG")
    if selected:
        path = Path(selected).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {path}")
        overlay = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw = _deep_merge(raw, overlay)

    raw = _expand_env_vars(raw)
    raw = _apply_env(raw)
    settings = Settings.model_validate(raw)
    if settings.server.max_concurrent_jobs < 1:
        settings.server.max_concurrent_jobs = 1
    return settings
