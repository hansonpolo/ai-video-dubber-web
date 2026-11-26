from __future__ import annotations

from dubber.models import Line
from dubber.references import audit_references


def test_wrong_speaker_reference_overlap_and_duplicate_assignment_are_flagged():
    lines = [
        Line(
            id="s0001",
            start=1.0,
            end=3.0,
            source_text="甲",
            speaker_id="A",
            reference_audio="references/shared.wav",
            reference_start=1.0,
            reference_end=3.0,
        ),
        Line(
            id="s0002",
            start=2.5,
            end=4.0,
            source_text="乙",
            speaker_id="B",
            reference_audio="references/shared.wav",
            reference_start=2.5,
            reference_end=4.0,
        ),
    ]
    audit = audit_references(lines)
    assert audit["valid"] is False
    assert any("multiple speakers" in error for error in audit["errors"])
    assert any("overlaps" in error for error in audit["errors"])
