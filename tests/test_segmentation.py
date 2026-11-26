from __future__ import annotations

from dubber.config import PipelineSettings
from dubber.models import Line, Word
from dubber.segmentation import normalize_segments


def raw_line(line_id: str, start: float, end: float, text: str, speaker: str = "SPEAKER_00") -> Line:
    return Line(id=line_id, start=start, end=end, source_text=text, speaker_id=speaker)


def test_invalid_segments_are_dropped_and_ids_are_stable():
    lines = [
        raw_line("bad-zero", 1.0, 1.0, "零时长"),
        raw_line("bad-negative", -2.0, 0.5, "负时间"),
        raw_line("good", 2.0, 3.0, "有效台词。"),
    ]
    result = normalize_segments(lines, PipelineSettings(), media_duration=10)
    assert len(result.lines) == 1
    assert result.lines[0].id == "s0001"
    assert any("zero" in warning or "zero" in warning.lower() for warning in result.warnings)


def test_short_fragments_are_merged_across_small_gap():
    lines = [
        raw_line("a", 1.0, 1.4, "嗯"),
        raw_line("b", 1.55, 2.0, "好的。"),
    ]
    result = normalize_segments(lines, PipelineSettings(), media_duration=10)
    assert len(result.lines) == 1
    assert "嗯好的。" in result.lines[0].source_text
    assert result.lines[0].start == 1.0
    assert result.lines[0].end == 2.0


def test_long_segment_splits_at_punctuation_with_word_timestamps():
    words = []
    text = "这是第一句完整的话。这是第二句完整的话。这是第三句完整的话。"
    duration = 18.0
    for index, char in enumerate(text):
        start = 1.0 + index * (duration / len(text))
        end = start + duration / len(text)
        words.append(Word(start=start, end=end, word=char))
    line = Line(
        id="raw-long",
        start=1.0,
        end=19.0,
        source_text=text,
        words=words,
        speaker_id="SPEAKER_00",
    )
    settings = PipelineSettings(max_segment_duration=6.0, max_segment_chars=24)
    result = normalize_segments([line], settings, media_duration=20)
    assert len(result.lines) >= 2
    assert all(segment.end > segment.start for segment in result.lines)
    assert all(segment.id.startswith("s") for segment in result.lines)
    assert result.lines[0].source_text


def test_overlapping_segments_are_trimmed_or_dropped():
    lines = [
        raw_line("a", 1.0, 4.0, "第一句完整的话。"),
        raw_line("b", 3.0, 5.0, "第二句完整的话。"),
    ]
    result = normalize_segments(lines, PipelineSettings(), media_duration=10)
    assert len(result.lines) == 2
    assert result.lines[0].end <= result.lines[1].start + 0.01
    assert result.warnings
