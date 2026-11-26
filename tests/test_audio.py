from __future__ import annotations

import wave

from dubber.audio import SAMPLE_RATE, build_vocal_track
from dubber.models import Line


def test_vocal_track_always_matches_video_duration(tmp_path):
    processed = tmp_path / "short.wav"
    with wave.open(str(processed), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(b"\x00\x00" * (SAMPLE_RATE // 2))
    line = Line(
        id="s0001",
        start=0.0,
        end=1.0,
        source_text="test",
        translation="test",
        status="placed",
        processed_audio="short.wav",
        final_start=1.0,
        final_end=1.5,
    )
    output = tmp_path / "vocals.wav"
    info = build_vocal_track([line], tmp_path, output, 4.0)
    with wave.open(str(output), "rb") as wav:
        assert wav.getnframes() == SAMPLE_RATE * 4
        assert wav.getframerate() == SAMPLE_RATE
    assert info["duration"] == 4.0
    assert line.final_end == 1.5
    assert info["validation"]["valid"] is True


def test_small_actual_duration_overrun_is_repaired_without_overlap(tmp_path):
    for name in ("first.wav", "second.wav"):
        with wave.open(str(tmp_path / name), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(b"\x00\x00" * int(SAMPLE_RATE * 0.6))
    first = Line(
        id="a",
        start=0.0,
        end=1.0,
        source_text="a",
        status="placed",
        processed_audio="first.wav",
        final_start=0.0,
        final_end=0.5,
        available_end=1.0,
    )
    second = Line(
        id="b",
        start=1.0,
        end=2.0,
        source_text="b",
        status="placed",
        processed_audio="second.wav",
        final_start=0.5,
        final_end=1.1,
        available_end=2.0,
    )
    info = build_vocal_track([first, second], tmp_path, tmp_path / "out.wav", 4.0)
    assert second.final_start == 0.6
    assert second.actual_shift_seconds > 0
    assert info["placement_repairs"][0]["id"] == "b"
    assert info["validation"]["overlap_count"] == 0
