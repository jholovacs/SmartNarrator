"""Legal state transitions for chunks and beats."""

from __future__ import annotations

import sqlite3
from enum import StrEnum
from typing import Any

from smartnarrator.log import EventLogger, utc_now


class IllegalTransition(ValueError):
    """Raised when a status transition is not allowed."""


class ChunkStatus(StrEnum):
    PENDING = "PENDING"
    PASS1_RUNNING = "PASS1_RUNNING"
    PASS1_DONE = "PASS1_DONE"
    PASS2_RUNNING = "PASS2_RUNNING"
    PASS2_DONE = "PASS2_DONE"
    NORMALIZED = "NORMALIZED"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    APPROVED = "APPROVED"
    SYNTHESIZED = "SYNTHESIZED"
    MASTERED = "MASTERED"
    FAILED = "FAILED"


class BeatStatus(StrEnum):
    PENDING = "PENDING"
    NORMALIZED = "NORMALIZED"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    APPROVED = "APPROVED"
    SYNTHESIZED = "SYNTHESIZED"
    MASTERED = "MASTERED"
    FAILED = "FAILED"


# User-facing sequence plus internal claim / recovery edges.
CHUNK_TRANSITIONS: dict[ChunkStatus, frozenset[ChunkStatus]] = {
    ChunkStatus.PENDING: frozenset({ChunkStatus.PASS1_RUNNING, ChunkStatus.FAILED}),
    ChunkStatus.PASS1_RUNNING: frozenset(
        {ChunkStatus.PASS1_DONE, ChunkStatus.FAILED, ChunkStatus.PENDING}
    ),
    ChunkStatus.PASS1_DONE: frozenset({ChunkStatus.PASS2_RUNNING, ChunkStatus.FAILED}),
    ChunkStatus.PASS2_RUNNING: frozenset(
        {ChunkStatus.PASS2_DONE, ChunkStatus.FAILED, ChunkStatus.PASS1_DONE}
    ),
    # AWAITING_REVIEW allowed from PASS2_DONE so review can run before normalize (Phase 3).
    ChunkStatus.PASS2_DONE: frozenset(
        {ChunkStatus.NORMALIZED, ChunkStatus.AWAITING_REVIEW, ChunkStatus.FAILED}
    ),
    ChunkStatus.NORMALIZED: frozenset({ChunkStatus.AWAITING_REVIEW}),
    ChunkStatus.AWAITING_REVIEW: frozenset({ChunkStatus.APPROVED, ChunkStatus.PASS2_DONE}),
    # Rewind to AWAITING_REVIEW for re-normalize / review after approve.
    ChunkStatus.APPROVED: frozenset(
        {ChunkStatus.SYNTHESIZED, ChunkStatus.AWAITING_REVIEW, ChunkStatus.FAILED}
    ),
    # Rewind to APPROVED for proof re-synth of a chapter's beats.
    ChunkStatus.SYNTHESIZED: frozenset({ChunkStatus.MASTERED, ChunkStatus.APPROVED}),
    ChunkStatus.MASTERED: frozenset({ChunkStatus.APPROVED}),
    ChunkStatus.FAILED: frozenset({ChunkStatus.PENDING}),
}

BEAT_TRANSITIONS: dict[BeatStatus, frozenset[BeatStatus]] = {
    BeatStatus.PENDING: frozenset(
        {BeatStatus.NORMALIZED, BeatStatus.AWAITING_REVIEW, BeatStatus.FAILED}
    ),
    BeatStatus.NORMALIZED: frozenset({BeatStatus.AWAITING_REVIEW}),
    BeatStatus.AWAITING_REVIEW: frozenset({BeatStatus.APPROVED, BeatStatus.PENDING}),
    BeatStatus.APPROVED: frozenset(
        {BeatStatus.SYNTHESIZED, BeatStatus.AWAITING_REVIEW, BeatStatus.FAILED}
    ),
    # Proof walkthrough may rewind a single beat for re-synth.
    BeatStatus.SYNTHESIZED: frozenset({BeatStatus.MASTERED, BeatStatus.APPROVED}),
    BeatStatus.MASTERED: frozenset({BeatStatus.APPROVED}),
    BeatStatus.FAILED: frozenset({BeatStatus.PENDING}),
}


def assert_legal(entity_type: str, from_status: str, to_status: str) -> None:
    if entity_type == "chunk":
        current = ChunkStatus(from_status)
        target = ChunkStatus(to_status)
        allowed = CHUNK_TRANSITIONS[current]
    elif entity_type == "beat":
        current = BeatStatus(from_status)
        target = BeatStatus(to_status)
        allowed = BEAT_TRANSITIONS[current]
    else:
        raise IllegalTransition(f"unknown entity_type: {entity_type}")
    if target not in allowed:
        raise IllegalTransition(f"{entity_type}: {from_status} -> {to_status} is illegal")


def transition(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    entity_type: str,
    entity_id: str,
    to_status: str,
    detail: dict[str, Any] | None = None,
) -> str:
    """
    Atomically update entity status and emit a stage event.

    Caller must already be inside an explicit transaction if combining with other writes.
    """
    table = {"chunk": "chunks", "beat": "audio_beats"}[entity_type]
    row = conn.execute(f"SELECT status FROM {table} WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        raise IllegalTransition(f"{entity_type} not found: {entity_id}")
    from_status = row["status"]
    assert_legal(entity_type, from_status, to_status)
    now = utc_now()
    conn.execute(
        f"UPDATE {table} SET status = ? WHERE id = ?",
        (to_status, entity_id),
    )
    logger.emit(
        entity_type=entity_type,
        entity_id=entity_id,
        from_status=from_status,
        to_status=to_status,
        detail=detail,
        created_at=now,
    )
    return from_status
