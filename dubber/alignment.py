from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

OVERLAP_TOLERANCE_SECONDS = 0.001
EPSILON = 1e-7


class AlignmentInputError(ValueError):
    pass


@dataclass
class AlignmentItem:
    id: str
    start: float
    end: float
    raw_duration: float
    retries: int = 0

    @property
    def slot_duration(self) -> float:
        return self.end - self.start


@dataclass
class Placement:
    id: str
    original_start: float
    original_end: float
    raw_duration: float
    status: str
    final_start: float | None = None
    final_end: float | None = None
    tempo: float = 1.0
    borrow_before: float = 0.0
    borrow_after: float = 0.0
    available_start: float | None = None
    available_end: float | None = None
    available_output_duration: float | None = None
    max_raw_duration: float | None = None
    required_raw_duration: float | None = None
    deficit: float = 0.0
    retries: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "original_start": round(self.original_start, 6),
            "original_end": round(self.original_end, 6),
            "raw_duration": round(self.raw_duration, 6),
            "status": self.status,
            "final_start": None if self.final_start is None else round(self.final_start, 6),
            "final_end": None if self.final_end is None else round(self.final_end, 6),
            "tempo": round(self.tempo, 6),
            "borrow_before": round(self.borrow_before, 6),
            "borrow_after": round(self.borrow_after, 6),
            "available_start": None if self.available_start is None else round(self.available_start, 6),
            "available_end": None if self.available_end is None else round(self.available_end, 6),
            "available_output_duration": (
                None if self.available_output_duration is None else round(self.available_output_duration, 6)
            ),
            "max_raw_duration": None if self.max_raw_duration is None else round(self.max_raw_duration, 6),
            "required_raw_duration": (
                None if self.required_raw_duration is None else round(self.required_raw_duration, 6)
            ),
            "deficit": round(self.deficit, 6),
            "retries": self.retries,
            "warnings": self.warnings,
        }


@dataclass
class AlignmentPlan:
    placements: list[Placement]
    video_duration: float
    max_tempo: float
    allow_gap_borrowing: bool
    gap_safety: float
    silence_detection: str
    validation: dict[str, Any]

    @property
    def retry_ids(self) -> list[str]:
        return [placement.id for placement in self.placements if placement.status == "needs_retranslation"]

    @property
    def failed_ids(self) -> list[str]:
        return [placement.id for placement in self.placements if placement.status == "failed"]

    def by_id(self) -> dict[str, Placement]:
        return {placement.id: placement for placement in self.placements}

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_duration": self.video_duration,
            "max_tempo": self.max_tempo,
            "allow_gap_borrowing": self.allow_gap_borrowing,
            "gap_safety": self.gap_safety,
            "silence_detection": self.silence_detection,
            "validation": self.validation,
            "placements": [placement.to_dict() for placement in self.placements],
        }


class _FlowEdge:
    __slots__ = ("to", "reverse", "capacity", "initial")

    def __init__(self, to: int, reverse: int, capacity: float):
        self.to = to
        self.reverse = reverse
        self.capacity = capacity
        self.initial = capacity

    @property
    def flow(self) -> float:
        return max(0.0, self.initial - self.capacity)


class _Dinic:
    def __init__(self, node_count: int):
        self.graph: list[list[_FlowEdge]] = [[] for _ in range(node_count)]
        self.level = [-1] * node_count
        self.iterator = [0] * node_count

    def add_edge(self, source: int, target: int, capacity: float) -> _FlowEdge:
        forward = _FlowEdge(target, len(self.graph[target]), max(0.0, capacity))
        backward = _FlowEdge(source, len(self.graph[source]), 0.0)
        self.graph[source].append(forward)
        self.graph[target].append(backward)
        return forward

    def _bfs(self, source: int, sink: int) -> bool:
        self.level = [-1] * len(self.graph)
        self.level[source] = 0
        queue = deque([source])
        while queue:
            node = queue.popleft()
            for edge in self.graph[node]:
                if edge.capacity > EPSILON and self.level[edge.to] < 0:
                    self.level[edge.to] = self.level[node] + 1
                    queue.append(edge.to)
        return self.level[sink] >= 0

    def _dfs(self, node: int, sink: int, pushed: float) -> float:
        if node == sink or pushed <= EPSILON:
            return pushed
        while self.iterator[node] < len(self.graph[node]):
            edge = self.graph[node][self.iterator[node]]
            if edge.capacity > EPSILON and self.level[edge.to] == self.level[node] + 1:
                flow = self._dfs(edge.to, sink, min(pushed, edge.capacity))
                if flow > EPSILON:
                    edge.capacity -= flow
                    self.graph[edge.to][edge.reverse].capacity += flow
                    return flow
            self.iterator[node] += 1
        return 0.0

    def max_flow(self, source: int, sink: int) -> float:
        total = 0.0
        while self._bfs(source, sink):
            self.iterator = [0] * len(self.graph)
            while True:
                pushed = self._dfs(source, sink, float("inf"))
                if pushed <= EPSILON:
                    break
                total += pushed
        return total


def _normalize_silence_intervals(
    intervals: Iterable[tuple[float, float]] | None,
) -> list[tuple[float, float]] | None:
    if intervals is None:
        return None
    normalized: list[tuple[float, float]] = []
    for start, end in intervals:
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            continue
        normalized.append((max(0.0, start), end))
    normalized.sort()
    merged: list[tuple[float, float]] = []
    for start, end in normalized:
        if merged and start <= merged[-1][1] + 0.01:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _side_silence_capacity(
    intervals: list[tuple[float, float]] | None,
    *,
    gap_start: float,
    boundary: float,
    gap_end: float,
    side: str,
    max_borrow: float,
) -> float:
    physical = max(0.0, gap_end - gap_start)
    if max_borrow <= EPSILON or physical <= EPSILON:
        return 0.0
    if intervals is None:
        return min(max_borrow, physical)
    if not intervals:
        return 0.0

    tolerance = 0.12
    best = 0.0
    if side == "left":
        for start, end in intervals:
            if end < boundary - tolerance or start > boundary + tolerance or end <= gap_start:
                continue
            usable_start = max(gap_start, start)
            if usable_start >= boundary:
                continue
            best = max(best, boundary - usable_start)
    else:
        for start, end in intervals:
            if start > boundary + tolerance or end < boundary - tolerance or start >= gap_end:
                continue
            usable_end = min(gap_end, end)
            if usable_end <= boundary:
                continue
            best = max(best, usable_end - boundary)
    return min(max_borrow, physical, best)


def validate_intervals(
    clips: Iterable[dict[str, Any] | tuple[str, float, float]],
    video_duration: float,
    *,
    tolerance: float = OVERLAP_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    normalized: list[tuple[str, float, float]] = []
    for clip in clips:
        if isinstance(clip, dict):
            clip_id = str(clip.get("id", "unknown"))
            start = clip.get("final_start", clip.get("start"))
            end = clip.get("final_end", clip.get("end"))
        else:
            clip_id, start, end = clip
        if start is None or end is None:
            continue
        normalized.append((clip_id, float(start), float(end)))
    normalized.sort(key=lambda item: (item[1], item[2], item[0]))

    overlaps: list[dict[str, Any]] = []
    out_of_bounds: list[dict[str, Any]] = []
    minimum_gap: float | None = None
    for index, (clip_id, start, end) in enumerate(normalized):
        if start < -tolerance or end > video_duration + tolerance or end <= start:
            out_of_bounds.append(
                {"id": clip_id, "start": round(start, 6), "end": round(end, 6), "reason": "outside timeline"}
            )
        if index == 0:
            continue
        previous_id, _, previous_end = normalized[index - 1]
        gap = start - previous_end
        minimum_gap = gap if minimum_gap is None else min(minimum_gap, gap)
        if gap < -tolerance:
            overlaps.append(
                {
                    "previous_id": previous_id,
                    "id": clip_id,
                    "overlap_seconds": round(-gap, 6),
                }
            )

    return {
        "valid": not overlaps and not out_of_bounds,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "out_of_bounds": out_of_bounds,
        "min_gap_seconds": None if minimum_gap is None else round(minimum_gap, 6),
        "tolerance_seconds": tolerance,
        "clip_count": len(normalized),
        "video_duration": round(video_duration, 6),
    }


def plan_alignment(
    items: list[AlignmentItem],
    *,
    video_duration: float,
    max_tempo: float = 1.25,
    allow_gap_borrowing: bool = True,
    max_borrow_before: float = 1.2,
    max_borrow_after: float = 1.8,
    gap_safety: float = 0.12,
    max_retranslation_retries: int = 1,
    silence_intervals: list[tuple[float, float]] | None = None,
) -> AlignmentPlan:
    if not math.isfinite(video_duration) or video_duration <= 0:
        raise AlignmentInputError("video_duration must be a positive finite number")
    if not 1.0 <= max_tempo <= 2.0:
        raise AlignmentInputError("max_tempo must be between 1.0 and 2.0")
    if gap_safety < 0 or max_borrow_before < 0 or max_borrow_after < 0:
        raise AlignmentInputError("gap and safety values cannot be negative")

    normalized_items = sorted(items, key=lambda item: (item.start, item.end, item.id))
    ids = [item.id for item in normalized_items]
    if len(ids) != len(set(ids)):
        raise AlignmentInputError("alignment item IDs must be unique")
    for item in normalized_items:
        if (
            not math.isfinite(item.start)
            or not math.isfinite(item.end)
            or not math.isfinite(item.raw_duration)
        ):
            raise AlignmentInputError(f"{item.id}: non-finite timestamp or duration")
        if item.start < 0 or item.end <= item.start:
            raise AlignmentInputError(f"{item.id}: invalid original timestamp [{item.start}, {item.end}]")
        if item.raw_duration <= 0:
            raise AlignmentInputError(f"{item.id}: raw TTS duration must be positive")
        if item.end > video_duration + 0.001:
            raise AlignmentInputError(f"{item.id}: original segment ends after the video")
    for previous, current in zip(normalized_items, normalized_items[1:], strict=False):
        if current.start < previous.end - 0.001:
            raise AlignmentInputError(
                f"original segments overlap: {previous.id} and {current.id}; resolve ASR overlaps first"
            )

    count = len(normalized_items)
    intervals = _normalize_silence_intervals(silence_intervals)
    left_caps = [0.0] * count
    right_caps = [0.0] * count
    for index, item in enumerate(normalized_items):
        left_gap_start = 0.0 if index == 0 else normalized_items[index - 1].end
        left_caps[index] = _side_silence_capacity(
            intervals,
            gap_start=left_gap_start,
            boundary=item.start,
            gap_end=item.start,
            side="left",
            max_borrow=max_borrow_before if allow_gap_borrowing else 0.0,
        )
        right_gap_end = video_duration if index == count - 1 else normalized_items[index + 1].start
        right_caps[index] = _side_silence_capacity(
            intervals,
            gap_start=item.end,
            boundary=item.end,
            gap_end=right_gap_end,
            side="right",
            max_borrow=max_borrow_after if allow_gap_borrowing else 0.0,
        )

    shared_caps = [0.0] * max(0, count - 1)
    for index in range(count - 1):
        gap = max(0.0, normalized_items[index + 1].start - normalized_items[index].end)
        physical = max(0.0, gap - gap_safety)
        shared_caps[index] = min(physical, right_caps[index] + left_caps[index + 1])

    needs = [0.0] * count
    min_output_durations = [item.raw_duration for item in normalized_items]
    planned_tempos = [1.0] * count
    fits_slot = [False] * count
    for index, item in enumerate(normalized_items):
        slot = item.slot_duration
        if item.raw_duration > slot + EPSILON:
            tempo_to_fit = item.raw_duration / slot
            if tempo_to_fit <= max_tempo + EPSILON:
                fits_slot[index] = True
                planned_tempos[index] = tempo_to_fit
                min_output_durations[index] = slot
            else:
                min_output = item.raw_duration / max_tempo
                min_output_durations[index] = min_output
                planned_tempos[index] = max_tempo
                needs[index] = max(0.0, min_output - slot)

    source = 0
    sink = 1
    segment_base = 2
    gap_base = segment_base + count
    node_count = gap_base + count + 1
    flow = _Dinic(node_count)
    left_edges = []
    right_edges = []
    for index in range(count):
        segment_node = segment_base + index
        flow.add_edge(source, segment_node, needs[index])
        right_edge = flow.add_edge(segment_node, gap_base + index + 1, right_caps[index])
        left_edge = flow.add_edge(segment_node, gap_base + index, left_caps[index])
        right_edges.append(right_edge)
        left_edges.append(left_edge)
    for gap_index in range(count + 1):
        if gap_index == 0:
            capacity = left_caps[0] if count else 0.0
        elif gap_index == count:
            capacity = right_caps[-1] if count else 0.0
        else:
            capacity = shared_caps[gap_index - 1]
        flow.add_edge(gap_base + gap_index, sink, capacity)
    if count:
        flow.max_flow(source, sink)

    placements: list[Placement] = []
    for index, item in enumerate(normalized_items):
        left_used = left_edges[index].flow
        right_used = right_edges[index].flow
        allocated = left_used + right_used
        slot = item.slot_duration
        available_output = slot + allocated
        placement = Placement(
            id=item.id,
            original_start=item.start,
            original_end=item.end,
            raw_duration=item.raw_duration,
            status="pending",
            available_start=max(0.0, item.start - left_caps[index]),
            available_end=min(video_duration, item.end + right_caps[index]),
            available_output_duration=available_output,
            max_raw_duration=available_output * max_tempo,
            required_raw_duration=item.raw_duration,
            retries=item.retries,
        )

        if item.raw_duration <= slot + EPSILON:
            placement.status = "placed"
            placement.tempo = 1.0
            placement.final_start = item.start
            placement.final_end = item.start + item.raw_duration
        elif fits_slot[index]:
            placement.status = "placed"
            placement.tempo = planned_tempos[index]
            placement.final_start = item.start
            placement.final_end = item.end
        elif allocated + 0.0005 < needs[index]:
            placement.deficit = needs[index] - allocated
            if item.retries < max_retranslation_retries:
                placement.status = "needs_retranslation"
            else:
                placement.status = "failed"
            placement.tempo = planned_tempos[index]
            placement.warnings.append(
                f"At {max_tempo:.2f}x the audio needs {min_output_durations[index]:.3f}s but only "
                f"{available_output:.3f}s is available after safe gap allocation; "
                f"deficit {placement.deficit:.3f}s. Retry translation or explicitly skip this line."
            )
        else:
            target_duration = min_output_durations[index]
            extra = max(0.0, target_duration - slot)
            right_borrow = min(extra, right_used)
            remaining = extra - right_borrow
            left_borrow = min(remaining, left_used)
            if remaining - left_borrow > 0.001:
                placement.status = "failed"
                placement.warnings.append("Internal gap allocation inconsistency; refusing to place audio")
            else:
                placement.status = "placed"
                placement.tempo = planned_tempos[index]
                placement.borrow_after = right_borrow
                placement.borrow_before = left_borrow
                placement.final_start = item.start - left_borrow
                placement.final_end = item.end + right_borrow
                if abs((placement.final_end - placement.final_start) - target_duration) > 0.002:
                    placement.warnings.append(
                        "Planned duration differs slightly from the target due to timestamp rounding"
                    )
        placements.append(placement)

    final_clips = [
        {
            "id": placement.id,
            "final_start": placement.final_start,
            "final_end": placement.final_end,
        }
        for placement in placements
        if placement.status == "placed"
    ]
    validation = validate_intervals(final_clips, video_duration)
    validation["planned"] = True
    validation["unfit_count"] = sum(p.status != "placed" for p in placements)
    silence_mode = "not_provided" if silence_intervals is None else f"detected:{len(intervals or [])}"
    return AlignmentPlan(
        placements=placements,
        video_duration=video_duration,
        max_tempo=max_tempo,
        allow_gap_borrowing=allow_gap_borrowing,
        gap_safety=gap_safety,
        silence_detection=silence_mode,
        validation=validation,
    )
