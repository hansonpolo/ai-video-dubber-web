from __future__ import annotations

import pytest

from dubber.adapters.registry import flite_available
from dubber.adapters.tts import FliteTTSAdapter
from dubber.config import FliteSettings
from dubber.models import TTSRequest

pytestmark = pytest.mark.real_tts


def test_real_flite_adapter_synthesizes_english_audio(tmp_path):
    if not flite_available():
        pytest.skip("FFmpeg libflite is unavailable")
    adapter = FliteTTSAdapter(FliteSettings(voice="slt"))
    output = tmp_path / "real_flite.wav"
    result = adapter.synthesize(
        TTSRequest(
            segment_id="real-flite",
            text="This is a real local text to speech verification.",
            language="en",
            speaker_id="SPEAKER_00",
            output_path=str(output),
            clone_voice=False,
        )
    )
    assert output.is_file()
    assert result.duration > 0.8
    assert result.sample_rate == 48000
    assert result.provider == "flite"
    assert result.is_mock is False
    assert result.cloning_used is False
