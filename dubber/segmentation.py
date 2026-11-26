from __future__ import annotations

import math
import re
from dataclasses import dataclass

from dubber.config import PipelineSettings
from dubber.models import Line, Word

STRONG_END = "。！？!?；;…"
WEAK_END = "，,、：:"
FUNCTION_END = set("的了和与及或在是把被让给对从向而且并则又也都就还")
PRONOUN_START = set("他她它我你您这那其但因为所以如果虽然然后")


@dataclass
class SegmentationResult:
    lines: list[Line]
    warnings: list[str]


def _language_joiner(language: str) -> str:
    return "" if language.split("-")[0] in {"zh", "ja", "ko"} else " "


def _join_text(left: str, right: str, language: str) -> str:
    left = left.strip()
    right = right.strip()
    if not left:
        return right
    if not right:
        return left
    return left + _language_joiner(language) + right


def _words_text(words: list[Word], language: str) -> str:
    if language.split("-")[0] in {"zh", "ja", "ko"}:
        return "".join(word.word.strip() for word in words)
    return " ".join(word.word.strip() for word in words if word.word.strip())


def _valid_number(value: float) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _sanitize_raw(lines: list[Line], duration: float | None, warnings: list[str]) -> list[Line]:
    valid: list[Line] = []
    for index, line in enumerate(lines):
        if not _valid_number(line.start) or not _valid_number(line.end):
            warnings.append(f"Dropped segment {index + 1}: non-finite timestamp")
            continue
        if line.start < -0.2 or line.end <= line.start:
            warnings.append(f"Dropped segment {index + 1}: zero, negative, or reversed timestamp")
            continue
        if line.start < 0:
            line.start = 0.0
        if duration is not None and line.start >= duration:
            warnings.append(f"Dropped segment {index + 1}: starts after media duration")
            continue
        if duration is not None and line.end > duration:
            warnings.append(f"Segment {index + 1} ended after the media; its end was clamped")
            line.end = duration
        if line.end <= line.start or not line.source_text.strip():
            warnings.append(f"Dropped segment {index + 1}: empty text or no positive duration")
            continue
        line.source_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", line.source_text).strip()
        line.id = line.id or f"raw_{index + 1:04d}"
        valid.append(line)
    valid.sort(key=lambda item: (item.start, item.end))
    return valid


def _resolve_overlaps(lines: list[Line], warnings: list[str]) -> list[Line]:
    if not lines:
        return []
    result: list[Line] = [lines[0]]
    for line in lines[1:]:
        previous = result[-1]
        if line.start >= previous.end - 0.005:
            result.append(line)
            continue
        overlap = previous.end - line.start
        contained = line.end <= previous.end + 0.02
        if contained and overlap >= 0.15:
            warnings.append(
                f"Dropped contained overlapping segment {line.id} ({overlap:.3f}s overlap with {previous.id})"
            )
            continue
        if line.start > previous.start + 0.2 and line.start < previous.end:
            old_end = previous.end
            previous.end = max(previous.start + 0.05, line.start - 0.005)
            previous.words = [word for word in previous.words if word.end <= previous.end + 0.02]
            warnings.append(
                f"Trimmed {previous.id} end from {old_end:.3f}s to {previous.end:.3f}s to remove overlap"
            )
            if previous.end - previous.start < 0.08:
                warnings.append(f"Dropped {previous.id} after overlap trimming left no usable duration")
                result.pop()
                if result:
                    result.append(line)
                else:
                    result.append(line)
                continue
            result.append(line)
            continue

        shifted_start = previous.end + 0.005
        shift = shifted_start - line.start
        if shifted_start < line.end - 0.05:
            line.start = shifted_start
            for word in line.words:
                word.start += shift
                word.end += shift
            warnings.append(f"Shifted {line.id} later by {shift:.3f}s to prevent an overlap")
            result.append(line)
        else:
            warnings.append(f"Dropped {line.id}: overlap could not be resolved without removing its duration")
    return result


def _merge_fragments(
    lines: list[Line], settings: PipelineSettings, language: str, warnings: list[str]
) -> list[Line]:
    if not lines:
        return []
    merged: list[Line] = []
    for line in lines:
        if not merged:
            merged.append(line)
            continue
        previous = merged[-1]
        gap = max(0.0, line.start - previous.end)
        combined_duration = line.end - previous.start
        combined_chars = len(previous.source_text) + len(line.source_text)
        previous_short = previous.end - previous.start < settings.min_segment_duration
        current_short = line.end - line.start < settings.min_segment_duration
        incomplete = (
            not previous.source_text.rstrip().endswith(tuple(STRONG_END))
            and gap < 0.12
            and len(previous.source_text) < settings.max_segment_chars * 0.65
        )
        should_merge = (
            previous.speaker_id == line.speaker_id
            and gap <= settings.merge_gap
            and gap <= settings.max_merge_gap
            and combined_duration <= settings.max_segment_duration
            and combined_chars <= settings.max_segment_chars
            and (previous_short or current_short or incomplete)
        )
        if not should_merge:
            merged.append(line)
            continue
        confidence_values = [
            (previous.confidence, previous.end - previous.start),
            (line.confidence, line.end - line.start),
        ]
        valid_confidence = [(value, weight) for value, weight in confidence_values if value is not None]
        confidence = (
            sum(value * weight for value, weight in valid_confidence)
            / sum(weight for _, weight in valid_confidence)
            if valid_confidence
            else None
        )
        raw_ids = [value for value in (previous.raw_id or previous.id, line.raw_id or line.id) if value]
        previous = previous.model_copy(deep=True)
        previous.end = max(previous.end, line.end)
        previous.source_text = _join_text(previous.source_text, line.source_text, language)
        previous.words = sorted(previous.words + line.words, key=lambda word: word.start)
        previous.confidence = confidence
        previous.raw_id = "+".join(raw_ids)
        merged[-1] = previous
    return merged


def _best_word_boundary(line: Line, settings: PipelineSettings) -> int | None:
    words = line.words
    if len(words) < 2:
        return None
    duration = line.end - line.start
    char_count = max(1, len(line.source_text))
    fraction = min(
        1.0,
        settings.max_segment_duration / max(duration, 0.01),
        settings.max_segment_chars / char_count,
    )
    ideal = max(0.22, min(0.78, fraction))
    best_index: int | None = None
    best_score = float("-inf")
    for index in range(1, len(words)):
        left = words[:index]
        right = words[index:]
        left_duration = left[-1].end - line.start
        right_duration = line.end - right[0].start
        if left_duration < settings.min_segment_duration * 0.55 or right_duration < 0.22:
            continue
        left_text = " ".join(word.word for word in left)
        left_clean = left_text.strip()
        right_clean = right[0].word.strip()
        position = (left[-1].end - line.start) / duration
        score = -abs(position - ideal) * 38
        if left_clean.endswith(tuple(STRONG_END)):
            score += 42
        elif left_clean.endswith(tuple(WEAK_END)):
            score += 16
        pause = max(0.0, right[0].start - left[-1].end)
        score += min(12.0, pause * 10)
        if left_clean and left_clean[-1] in FUNCTION_END:
            score -= 10
        if right_clean and right_clean[0] in PRONOUN_START:
            score -= 5
        if position < 0.18 or position > 0.82:
            score -= 12
        if score > best_score:
            best_score = score
            best_index = index
    return best_index


def _best_character_boundary(text: str, ideal_fraction: float) -> int:
    target = max(1, min(len(text) - 1, int(len(text) * ideal_fraction)))
    window = max(4, len(text) // 5)
    candidates: list[tuple[float, int]] = []
    for index in range(max(1, target - window), min(len(text) - 1, target + window) + 1):
        left = text[:index].rstrip()
        right = text[index:].lstrip()
        if not left or not right:
            continue
        score = -abs(index - target) / max(window, 1) * 12
        if left.endswith(tuple(STRONG_END)):
            score += 35
        elif left.endswith(tuple(WEAK_END)):
            score += 14
        elif left[-1].isspace():
            score += 5
        if left and left[-1] in FUNCTION_END:
            score -= 8
        candidates.append((score, index))
    if not candidates:
        return target
    return max(candidates, key=lambda item: (item[0], -abs(item[1] - target)))[1]


def _split_once(line: Line, settings: PipelineSettings, language: str) -> tuple[Line, Line] | None:
    duration = line.end - line.start
    char_count = len(line.source_text)
    if duration <= settings.max_segment_duration and char_count <= settings.max_segment_chars:
        return None

    boundary = _best_word_boundary(line, settings)
    if boundary is not None:
        left_words = line.words[:boundary]
        right_words = line.words[boundary:]
        left_end = left_words[-1].end
        right_start = right_words[0].start
        if left_end <= line.start or right_start >= line.end or right_start <= line.start:
            return None
        left = line.model_copy(deep=True)
        right = line.model_copy(deep=True)
        left.end = min(line.end, max(left_end, line.start + 0.05))
        left.words = left_words
        left.source_text = _words_text(left_words, language)
        right.start = max(line.start, min(right_start, line.end - 0.05))
        right.words = right_words
        right.source_text = _words_text(right_words, language)
        if left.source_text.strip() and right.source_text.strip():
            return left, right

    fraction = min(
        1.0,
        settings.max_segment_duration / max(duration, 0.01),
        settings.max_segment_chars / max(char_count, 1),
    )
    ideal = max(0.25, min(0.75, fraction))
    split_index = _best_character_boundary(line.source_text, ideal)
    left_text = line.source_text[:split_index].strip()
    right_text = line.source_text[split_index:].strip()
    if not left_text or not right_text:
        return None
    split_time = line.start + duration * (split_index / max(1, char_count))
    split_time = max(line.start + 0.05, min(line.end - 0.05, split_time))
    left = line.model_copy(deep=True)
    right = line.model_copy(deep=True)
    left.end = split_time
    left.source_text = left_text
    left.words = []
    right.start = split_time
    right.source_text = right_text
    right.words = []
    return left, right


def _split_long_lines(
    lines: list[Line], settings: PipelineSettings, language: str, warnings: list[str]
) -> list[Line]:
    output: list[Line] = []
    queue = list(lines)
    while queue:
        line = queue.pop(0)
        parts = _split_once(line, settings, language)
        if parts is None:
            if line.end - line.start > settings.max_segment_duration * 1.35:
                warnings.append(
                    f"Segment {line.id} remains {line.end - line.start:.2f}s long; "
                    "no reliable semantic split found"
                )
            output.append(line)
            continue
        left, right = parts
        queue.insert(0, right)
        queue.insert(0, left)
    return output


def normalize_segments(
    raw_lines: list[Line],
    settings: PipelineSettings,
    *,
    language: str = "zh",
    media_duration: float | None = None,
) -> SegmentationResult:
    warnings: list[str] = []
    lines = _sanitize_raw(raw_lines, media_duration, warnings)
    lines = _resolve_overlaps(lines, warnings)
    lines = _merge_fragments(lines, settings, language, warnings)
    lines = _split_long_lines(lines, settings, language, warnings)
    lines = _merge_fragments(lines, settings, language, warnings)
    lines = _resolve_overlaps(lines, warnings)

    final_lines: list[Line] = []
    for index, line in enumerate(lines, start=1):
        line.id = f"s{index:04d}"
        line.status = "pending"
        line.warnings = list(dict.fromkeys(line.warnings))
        final_lines.append(line)
    return SegmentationResult(lines=final_lines, warnings=list(dict.fromkeys(warnings)))
