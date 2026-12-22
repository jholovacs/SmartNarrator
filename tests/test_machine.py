"""State machine unit tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from smartnarrator.db.connection import connect, init_db
from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import (
    BeatStatus,
    ChunkStatus,
    IllegalTransition,
    assert_legal,
    transition,
)


def _seed_chunk(conn: sqlite3.Connection, job_id: str) -> str:
    chapter_id = new_id()
    chunk_id = new_id()
    now = utc_now()
    conn.execute(
        """
        INSERT INTO pipeline_jobs (
            id, title, source_path, source_sha256, canonical_text_path,
            status, config_snapshot, stop_requested, created_at, updated_at
        ) VALUES (?, 't', 's', 'h', 'c', 'pending', '{}', 0, ?, ?)
        """,
        (job_id, now, now),
    )
    conn.execute(
        """
        INSERT INTO chapters (
            id, job_id, chapter_index, title, kind, start_offset, end_offset,
            status, is_user_locked
        ) VALUES (?, ?, 0, 'Ch', 'chapter', 0, 10, 'PENDING', 0)
        """,
        (chapter_id, job_id),
    )
    conn.execute(
        """
        INSERT INTO chunks (
            id, job_id, chapter_id, chunk_index, start_offset, end_offset,
            text_sha256, scene_break_before, status
        ) VALUES (?, ?, ?, 0, 0, 10, 'abc', 0, 'PENDING')
        """,
        (chunk_id, job_id, chapter_id),
    )
    return chunk_id


def test_illegal_transition_raises(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    conn = connect(db)
    init_db(conn)
    job_id = new_id()
    chunk_id = _seed_chunk(conn, job_id)
    logger = EventLogger(conn, job_id, tmp_path / "events.jsonl")

    with pytest.raises(IllegalTransition):
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=ChunkStatus.PASS2_DONE,
        )


def test_legal_transition_writes_sqlite_and_jsonl(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    conn = connect(db)
    init_db(conn)
    job_id = new_id()
    chunk_id = _seed_chunk(conn, job_id)
    jsonl = tmp_path / "events.jsonl"
    logger = EventLogger(conn, job_id, jsonl)

    conn.execute("BEGIN")
    transition(
        conn,
        logger,
        entity_type="chunk",
        entity_id=chunk_id,
        to_status=ChunkStatus.PASS1_RUNNING,
        detail={"reason": "claim"},
    )
    conn.execute("COMMIT")

    row = conn.execute("SELECT status FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    assert row["status"] == "PASS1_RUNNING"
    events = list(conn.execute("SELECT * FROM stage_events"))
    assert len(events) == 1
    assert events[0]["from_status"] == "PENDING"
    assert events[0]["to_status"] == "PASS1_RUNNING"
    assert jsonl.is_file()
    lines = jsonl.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert "PASS1_RUNNING" in lines[0]


def test_assert_legal_happy_path() -> None:
    assert_legal("chunk", ChunkStatus.PENDING, ChunkStatus.PASS1_RUNNING)
    assert_legal("beat", BeatStatus.PENDING, BeatStatus.NORMALIZED)
    with pytest.raises(IllegalTransition):
        assert_legal("beat", BeatStatus.MASTERED, BeatStatus.PENDING)
