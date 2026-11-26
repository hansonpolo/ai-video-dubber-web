from __future__ import annotations

import math

import pytest

from dubber.alignment import (
    OVERLAP_TOLERANCE_SECONDS,
    AlignmentInputError,
    AlignmentItem,
    plan_alignment,
    validate_intervals,
)


def item(
    item_id: str,
    start: float,
    end: float,
    duration: float,
    *,
    retries: int = 0,
) -> AlignmentItem:
    return AlignmentItem(item_id, start, end, duration, retries=retries)


def test_normal_duration_keeps_original_start():
    plan = plan_alignment([item("a", 2.0, 4.0, 1.5)], video_duration=10)
    placement = plan.placements[0]
    assert placement.status == "placed"
    assert placement.final_start == pytest.approx(2.0)
    assert placement.final_end == pytest.approx(3.5)
    assert placement.tempo == 1.0
    assert placement.borrow_before == 0
    assert placement.borrow_after == 0


def test_obviously_short_audio_is_not_slowed_to_fill_slot():
    plan = plan_alignment([item("a", 2.0, 8.0, 1.2)], video_duration=12)
    placement = plan.placements[0]
    assert placement.status == "placed"
    assert placement.tempo == 1.0
    assert placement.final_start == pytest.approx(2.0)
    assert placement.final_end == pytest.approx(3.2)
    assert placement.final_end < 8.0


def test_slightly_long_audio_uses_minimal_tempo_to_fit_slot():
    plan = plan_alignment([item("a", 2.0, 4.0, 2.4)], video_duration=10)
    placement = plan.placements[0]
    assert placement.status == "placed"
    assert placement.tempo == pytest.approx(1.2)
    assert placement.final_start == pytest.approx(2.0)
    assert placement.final_end == pytest.approx(4.0)
    assert placement.borrow_after == 0


def test_excessive_length_requests_retranslation_without_borrowing():
    plan = plan_alignment(
        [item("a", 1.0, 3.0, 5.0)],
        video_duration=3.0,
        allow_gap_borrowing=False,
        max_retranslation_retries=1,
    )
    placement = plan.placements[0]
    assert placement.status == "needs_retranslation"
    assert placement.final_start is None
    assert placement.final_end is None
    assert placement.deficit > 0
    assert placement.max_raw_duration < placement.required_raw_duration


def test_retry_limit_marks_failed_instead_of_repeating_forever():
    plan = plan_alignment(
        [item("a", 1.0, 3.0, 5.0, retries=1)],
        video_duration=3.0,
        allow_gap_borrowing=False,
        max_retranslation_retries=1,
    )
    assert plan.placements[0].status == "failed"
    assert plan.failed_ids == ["a"]


def test_can_borrow_real_silence_after_segment():
    plan = plan_alignment(
        [item("a", 2.0, 4.0, 3.5), item("b", 8.0, 10.0, 1.0)],
        video_duration=12,
        max_borrow_before=0,
        max_borrow_after=1.5,
        gap_safety=0.1,
    )
    first = plan.placements[0]
    assert first.status == "placed"
    assert first.borrow_before == 0
    assert first.borrow_after == pytest.approx(0.8)
    assert first.final_end == pytest.approx(4.8)
    assert plan.validation["overlap_count"] == 0


def test_borrowing_disabled_does_not_use_gap():
    plan = plan_alignment(
        [item("a", 2.0, 4.0, 3.5), item("b", 8.0, 10.0, 1.0)],
        video_duration=12,
        allow_gap_borrowing=False,
    )
    assert plan.placements[0].status == "needs_retranslation"
    assert plan.placements[0].borrow_after == 0


def test_silence_detection_data_prevents_borrowing_in_non_silent_gap():
    items = [item("a", 2.0, 4.0, 3.5), item("b", 8.0, 10.0, 1.0)]
    without_silence = plan_alignment(
        items,
        video_duration=12,
        max_borrow_before=0,
        max_borrow_after=1.5,
        silence_intervals=[],
    )
    assert without_silence.placements[0].status == "needs_retranslation"

    with_silence = plan_alignment(
        items,
        video_duration=12,
        max_borrow_before=0,
        max_borrow_after=1.5,
        silence_intervals=[(4.0, 5.2)],
    )
    assert with_silence.placements[0].status == "placed"
    assert with_silence.placements[0].borrow_after > 0


def test_adjacent_segments_never_overlap():
    plan = plan_alignment(
        [item("a", 1.0, 2.0, 1.25), item("b", 2.0, 3.0, 1.25)],
        video_duration=3.0,
        max_tempo=1.25,
    )
    assert all(placement.status == "placed" for placement in plan.placements)
    first, second = plan.placements
    assert first.final_end <= second.final_start + 1e-6
    assert plan.validation["valid"] is True


def test_overlong_adjacent_segments_fail_safely_without_overlap():
    plan = plan_alignment(
        [item("a", 1.0, 2.0, 1.3), item("b", 2.0, 3.0, 1.3)],
        video_duration=3.0,
        max_tempo=1.25,
        max_retranslation_retries=0,
    )
    assert plan.failed_ids
    placed = [placement for placement in plan.placements if placement.status == "placed"]
    assert len(placed) <= 1
    assert plan.validation["overlap_count"] == 0


def test_shared_gap_allocation_preserves_safety_interval():
    plan = plan_alignment(
        [item("a", 1.0, 2.0, 1.3), item("b", 3.0, 4.0, 1.3)],
        video_duration=5.0,
        gap_safety=0.2,
        max_borrow_before=1.0,
        max_borrow_after=1.0,
    )
    first, second = plan.placements
    assert first.status == second.status == "placed"
    assert first.borrow_after + second.borrow_before <= 1.0 - 0.2 + 1e-6
    assert second.final_start - first.final_end >= 0.2 - 1e-6


@pytest.mark.parametrize(
    "items",
    [
        [item("zero", 1.0, 1.0, 1.0)],
        [item("negative", -0.1, 1.0, 1.0)],
        [item("reversed", 2.0, 1.0, 1.0)],
        [item("zero-audio", 1.0, 2.0, 0.0)],
        [item("nan", 1.0, 2.0, math.nan)],
        [item("overlap-a", 1.0, 3.0, 1.0), item("overlap-b", 2.5, 4.0, 1.0)],
    ],
)
def test_zero_or_anomalous_timestamps_are_rejected(items):
    with pytest.raises(AlignmentInputError):
        plan_alignment(items, video_duration=10)


def test_many_continuous_clips_remain_non_overlapping():
    items = [item(f"s{index:03d}", index + 1.0, index + 1.8, 0.65) for index in range(30)]
    plan = plan_alignment(items, video_duration=32)
    assert len(plan.placements) == 30
    assert all(placement.status == "placed" for placement in plan.placements)
    for previous, current in zip(plan.placements, plan.placements[1:], strict=False):
        assert previous.final_end <= current.final_start + 1e-6
    assert plan.validation["overlap_count"] == 0


def test_actual_interval_validator_detects_overlap_and_bounds():
    validation = validate_intervals(
        [
            {"id": "a", "final_start": 1.0, "final_end": 2.0},
            {"id": "b", "final_start": 1.5, "final_end": 2.5},
            {"id": "c", "final_start": 9.8, "final_end": 10.4},
        ],
        video_duration=10.0,
    )
    assert validation["valid"] is False
    assert validation["overlap_count"] == 1
    assert validation["out_of_bounds"]
    assert validation["tolerance_seconds"] == OVERLAP_TOLERANCE_SECONDS


def test_multiple_consecutive_overlong_segments_fail_without_overlap():
    items = [
        item("a", 1.0, 2.0, 4.0),
        item("b", 2.0, 3.0, 4.0),
        item("c", 3.0, 4.0, 4.0),
    ]
    plan = plan_alignment(
        items,
        video_duration=4.0,
        allow_gap_borrowing=False,
        max_retranslation_retries=0,
    )
    assert set(plan.failed_ids) == {"a", "b", "c"}
    assert all(placement.final_start is None for placement in plan.placements)
    assert plan.validation["overlap_count"] == 0


def test_retranslation_that_remains_too_long_is_a_final_failure():
    first_pass = plan_alignment(
        [item("a", 1.0, 2.0, 4.0, retries=0)],
        video_duration=2.0,
        allow_gap_borrowing=False,
        max_retranslation_retries=1,
    )
    assert first_pass.retry_ids == ["a"]
    second_pass = plan_alignment(
        [item("a", 1.0, 2.0, 4.0, retries=1)],
        video_duration=2.0,
        allow_gap_borrowing=False,
        max_retranslation_retries=1,
    )
    assert second_pass.failed_ids == ["a"]
    assert second_pass.placements[0].status == "failed"
    assert second_pass.placements[0].final_end is None


def test_excessive_tempo_is_not_silently_applied():
    plan = plan_alignment(
        [item("a", 1.0, 2.0, 5.0)],
        video_duration=2.0,
        max_tempo=1.25,
        allow_gap_borrowing=False,
        max_retranslation_retries=0,
    )
    placement = plan.placements[0]
    assert placement.status == "failed"
    assert placement.tempo == 1.25
    assert placement.tempo <= 1.25
