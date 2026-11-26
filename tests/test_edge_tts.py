from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from dubber.adapters.registry import AdapterRegistry
from dubber.adapters.tts import EdgeTTSAdapter
from dubber.config import EdgeTTSSettings, load_settings
from dubber.errors import AdapterError
from dubber.models import TTSRequest


def _request(tmp_path: Path, *, clone_voice: bool = False) -> TTSRequest:
    return TTSRequest(
        segment_id="seg_0001",
        text="Heaven's mandate rests with Han, not Cao.",
        language="en",
        speaker_id="SPEAKER_00",
        output_path=str(tmp_path / "tts" / "seg_0001.wav"),
        clone_voice=clone_voice,
    )


@pytest.fixture
def fake_edge(monkeypatch):
    """Offline stand-in for the edge_tts package and the FFmpeg conversion step."""
    state: dict = {"fail_voices": set(), "payload": b"\x00" * 4096, "calls": []}

    class FakeCommunicate:
        def __init__(self, text, voice, rate, volume, pitch):
            self.voice = voice
            state["calls"].append(voice)

        async def save(self, path):
            if self.voice in state["fail_voices"]:
                raise RuntimeError(f"voice {self.voice} unavailable")
            Path(path).write_bytes(state["payload"])

    module = types.ModuleType("edge_tts")
    module.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", module)
    monkeypatch.setattr(EdgeTTSAdapter, "installed", staticmethod(lambda: True))
    monkeypatch.setattr("dubber.adapters.tts.run_command", lambda *args, **kwargs: None)
    monkeypatch.setattr("dubber.adapters.tts.measure_audio", lambda path: (2.0, 48000))
    return state


def test_missing_package_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(EdgeTTSAdapter, "installed", staticmethod(lambda: False))
    with pytest.raises(AdapterError, match="not installed") as excinfo:
        EdgeTTSAdapter(EdgeTTSSettings()).synthesize(_request(tmp_path))
    assert excinfo.value.stage == "tts"


def test_primary_voice_reports_real_non_cloning_result(fake_edge, tmp_path):
    result = EdgeTTSAdapter(EdgeTTSSettings()).synthesize(_request(tmp_path))
    assert result.provider == "edge"
    assert result.model == "en-US-GuyNeural"
    assert result.is_mock is False
    assert result.cloning_used is False
    assert result.sample_rate == 48000
    assert result.metadata["voice"] == "en-US-GuyNeural"
    assert "non-cloning" in result.metadata["notice"]
    assert fake_edge["calls"] == ["en-US-GuyNeural"]


def test_clone_request_is_not_reported_as_cloned(fake_edge, tmp_path):
    result = EdgeTTSAdapter(EdgeTTSSettings()).synthesize(_request(tmp_path, clone_voice=True))
    assert result.cloning_used is False
    assert result.is_mock is False


def test_primary_failure_falls_back_to_next_voice(fake_edge, tmp_path):
    settings = EdgeTTSSettings()
    fake_edge["fail_voices"].add(settings.voice)
    result = EdgeTTSAdapter(settings).synthesize(_request(tmp_path))
    assert result.model == settings.fallback_voices[0]
    assert fake_edge["calls"] == [settings.voice, settings.fallback_voices[0]]


def test_empty_payload_is_rejected(fake_edge, tmp_path):
    fake_edge["payload"] = b"\x00" * 8
    with pytest.raises(AdapterError, match="failed") as excinfo:
        EdgeTTSAdapter(EdgeTTSSettings()).synthesize(_request(tmp_path))
    assert excinfo.value.stage == "tts"


def test_all_voices_failing_raises(fake_edge, tmp_path):
    settings = EdgeTTSSettings()
    fake_edge["fail_voices"] = {settings.voice, *settings.fallback_voices}
    with pytest.raises(AdapterError, match="failed"):
        EdgeTTSAdapter(settings).synthesize(_request(tmp_path))


def test_registry_resolves_edge_adapter():
    adapter = AdapterRegistry(load_settings()).tts("edge")
    assert isinstance(adapter, EdgeTTSAdapter)
    assert adapter.supports_cloning is False


def test_repository_config_declares_edge_defaults():
    settings = load_settings()
    assert settings.adapters.edge.voice == "en-US-GuyNeural"
    assert settings.adapters.edge.fallback_voices[0] == "en-US-ChristopherNeural"
    assert settings.adapters.edge.rate == "+0%"
