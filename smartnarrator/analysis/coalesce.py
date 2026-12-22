"""Turn attributed preparse spans into audio beats (lock-aware coalescing)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from smartnarrator.textutil import is_speakable_text


@dataclass(frozen=True)
class BeatDraft:
    span_ids: tuple[str, ...]
    beat_type: str
    speaker_key: str
    start: int
    end: int
    para_index: int
    scene_index: int
    continues_from_prev: bool
    tenor_mood_tone: str
    delivery_notes: dict[str, Any] = field(default_factory=dict)
    pause_after_ms: int = 0


def _overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
    return a0 < b1 and b0 < a1


def trim_locked(
    drafts: Sequence[BeatDraft],
    locked: Sequence[tuple[int, int]],
    text: str,
) -> list[BeatDraft]:
    """
    Remove the parts of drafts covered by user-locked beats. Leftover pieces
    keep their metadata; whitespace/punctuation-only leftovers are dropped.
    ``text`` and all offsets share one coordinate system.
    """
    if not locked:
        return list(drafts)
    ranges = sorted(locked)
    out: list[BeatDraft] = []
    for d in drafts:
        pieces = [(d.start, d.end)]
        for l0, l1 in ranges:
            nxt: list[tuple[int, int]] = []
            for p0, p1 in pieces:
                if not _overlaps(p0, p1, l0, l1):
                    nxt.append((p0, p1))
                    continue
                if p0 < l0:
                    nxt.append((p0, l0))
                if l1 < p1:
                    nxt.append((l1, p1))
            pieces = nxt
        for p0, p1 in pieces:
            while p0 < p1 and text[p0].isspace():
                p0 += 1
            while p1 > p0 and text[p1 - 1].isspace():
                p1 -= 1
            if p0 < p1 and is_speakable_text(text[p0:p1]):
                out.append(replace(d, start=p0, end=p1))
    return out


def _mergeable(a: BeatDraft, b: BeatDraft, locked: Sequence[tuple[int, int]]) -> bool:
    if a.scene_index != b.scene_index:
        return False
    if a.beat_type != b.beat_type or a.speaker_key != b.speaker_key:
        return False
    if a.speaker_key == "unknown":
        return False
    if any(_overlaps(a.start, b.end, l0, l1) for l0, l1 in locked):
        return False
    if a.beat_type == "dialogue":
        if a.tenor_mood_tone != b.tenor_mood_tone or a.delivery_notes != b.delivery_notes:
            return False
        return a.para_index == b.para_index or b.continues_from_prev
    return a.para_index == b.para_index


def coalesce(
    drafts: Sequence[BeatDraft],
    locked: Sequence[tuple[int, int]] = (),
) -> list[BeatDraft]:
    """
    Merge consecutive same-speaker, same-mood quote drafts (within a paragraph
    or across a continued multi-paragraph quote) and adjacent same-speaker
    narration in one paragraph. Never merges across scene breaks, speaker
    changes, or user-locked beats.
    """
    out: list[BeatDraft] = []
    for d in sorted(drafts, key=lambda x: x.start):
        if out and _mergeable(out[-1], d, locked):
            prev = out[-1]
            out[-1] = replace(
                prev,
                span_ids=prev.span_ids + d.span_ids,
                end=d.end,
                pause_after_ms=d.pause_after_ms,
            )
        else:
            out.append(d)
    return out
