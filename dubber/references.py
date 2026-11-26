from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from dubber.media import extract_reference
from dubber.models import Line, ReferenceInfo


def _safe_speaker(speaker_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", speaker_id).strip("._")
    return cleaned[:60] or "speaker"


def audit_references(lines: list[Line]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    groups: dict[str, list[Line]] = defaultdict(list)
    for line in lines:
        groups[line.speaker_id].append(line)
    path_speakers: dict[str, set[str]] = defaultdict(set)
    for speaker_id, speaker_lines in groups.items():
        references = {line.reference_audio for line in speaker_lines if line.reference_audio}
        if not references:
            warnings.append(f"{speaker_id}: no reference audio assigned")
        for reference in references:
            path_speakers[reference].add(speaker_id)
        first = next((line for line in speaker_lines if line.reference_audio), None)
        if first and first.reference_start is not None and first.reference_end is not None:
            start, end = first.reference_start, first.reference_end
            duration = end - start
            if duration < 2.8:
                warnings.append(f"{speaker_id}: reference shorter than 2.8s ({duration:.2f}s)")
            if duration > 10.5:
                warnings.append(f"{speaker_id}: reference longer than recommended 10s ({duration:.2f}s)")
            for other_id, other_lines in groups.items():
                if other_id == speaker_id:
                    continue
                for other in other_lines:
                    overlap = max(0.0, min(end, other.end) - max(start, other.start))
                    if overlap > 0.05:
                        errors.append(
                            f"{speaker_id}: reference interval overlaps {other_id} segment {other.id} "
                            f"by {overlap:.3f}s"
                        )
                        break
    for reference, speakers in path_speakers.items():
        if len(speakers) > 1:
            errors.append(
                f"Reference {reference} is assigned to multiple speakers: {', '.join(sorted(speakers))}"
            )
    return {
        "valid": not errors,
        "errors": list(dict.fromkeys(errors)),
        "warnings": list(dict.fromkeys(warnings)),
        "speaker_count": len(groups),
    }


def _overlap_with_other_speakers(line: Line, lines: list[Line]) -> float:
    maximum = 0.0
    for other in lines:
        if other.speaker_id == line.speaker_id:
            continue
        overlap = max(0.0, min(line.end, other.end) - max(line.start, other.start))
        maximum = max(maximum, overlap)
    return maximum


def _window_for_line(line: Line) -> tuple[float, float, list[str]]:
    duration = line.end - line.start
    if duration <= 10.0:
        return line.start, line.end, [line.id]
    window_duration = 9.0
    start = line.start + max(0.0, (duration - window_duration) / 2)
    end = start + window_duration
    return start, end, [line.id]


def _reference_text(line: Line, start: float, end: float) -> str:
    if line.words:
        selected = [
            word.word.strip()
            for word in line.words
            if word.end > start and word.start < end and word.word.strip()
        ]
        if selected:
            language_joiner = "" if re.search(r"[\u3400-\u9fff]", "".join(selected)) else " "
            return language_joiner.join(selected)
    return line.source_text


def select_and_extract_references(
    lines: list[Line],
    vocals_path: Path,
    work_dir: Path,
) -> tuple[list[Line], list[ReferenceInfo], list[str]]:
    references_dir = work_dir / "references"
    references_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    grouped: dict[str, list[Line]] = defaultdict(list)
    for line in lines:
        grouped[line.speaker_id].append(line)

    infos: list[ReferenceInfo] = []
    for speaker_index, (speaker_id, speaker_lines) in enumerate(sorted(grouped.items())):
        candidates = []
        for line in speaker_lines:
            overlap = _overlap_with_other_speakers(line, lines)
            start, end, segment_ids = _window_for_line(line)
            duration = end - start
            confidence = line.confidence if line.confidence is not None else 0.5
            chars_per_second = len(line.source_text) / max(duration, 0.1)
            rate_penalty = 0.0
            if chars_per_second > 9 or chars_per_second < 0.45:
                rate_penalty = 1.0
            score = (
                3.0
                - abs(duration - 5.5) / 5.5
                + max(0.0, min(1.0, confidence)) * 2.0
                - overlap * 8.0
                - rate_penalty
            )
            candidates.append((score, overlap, line, start, end, segment_ids))

        clean = [candidate for candidate in candidates if candidate[1] <= 0.02]
        if not clean:
            warnings.append(
                f"No reference for {speaker_id}: every candidate overlaps another speaker; "
                "cloning will be unavailable for this speaker."
            )
            for line in speaker_lines:
                line.reference_audio = None
                line.reference_text = None
            continue

        score, overlap, line, start, end, segment_ids = max(clean, key=lambda item: item[0])
        duration = end - start
        filename = f"speaker_{speaker_index:02d}_{_safe_speaker(speaker_id)}.wav"
        output_path = references_dir / filename
        extract_reference(vocals_path, output_path, start, end)
        relative_path = output_path.relative_to(work_dir).as_posix()
        reference_text = _reference_text(line, start, end)
        speaker_warnings: list[str] = []
        if duration < 2.8:
            speaker_warnings.append(
                f"{speaker_id} reference is only {duration:.2f}s; 3-10s is recommended, "
                "so clone quality may be poor."
            )
            warnings.append(speaker_warnings[-1])
        if duration > 10.0:
            speaker_warnings.append(f"{speaker_id} reference exceeds 10s")
        if overlap > 0:
            speaker_warnings.append("Reference has minor overlap with another speaker")

        info = ReferenceInfo(
            speaker_id=speaker_id,
            path=relative_path,
            start=round(start, 6),
            end=round(end, 6),
            duration=round(duration, 6),
            segment_ids=segment_ids,
            reference_text=reference_text,
            warnings=speaker_warnings,
            score=round(score, 4),
        )
        infos.append(info)
        for speaker_line in speaker_lines:
            speaker_line.reference_audio = relative_path
            speaker_line.reference_start = info.start
            speaker_line.reference_end = info.end
            speaker_line.reference_text = reference_text

    return lines, infos, warnings
