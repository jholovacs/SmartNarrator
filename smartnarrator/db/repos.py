"""Repository helpers for ingest and job bootstrap."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from smartnarrator.ids import new_id
from smartnarrator.log import utc_now


def create_job(
    conn: sqlite3.Connection,
    *,
    title: str,
    source_path: str,
    source_sha256: str,
    canonical_text_path: str,
    config_snapshot: dict[str, Any],
) -> str:
    job_id = new_id()
    now = utc_now()
    conn.execute(
        """
        INSERT INTO pipeline_jobs (
            id, title, source_path, source_sha256, canonical_text_path,
            status, config_snapshot, stop_requested, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'pending', ?, 0, ?, ?)
        """,
        (
            job_id,
            title,
            source_path,
            source_sha256,
            canonical_text_path,
            json.dumps(config_snapshot, ensure_ascii=False, sort_keys=True),
            now,
            now,
        ),
    )
    return job_id


def ensure_narrator(conn: sqlite3.Connection, job_id: str) -> str:
    existing = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()
    if existing:
        return existing["id"]
    char_id = new_id()
    conn.execute(
        """
        INSERT INTO characters (
            id, job_id, entity_key, canonical_name, gender, age_bracket,
            accent, vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
            is_narrator, notes, merged_into_id, is_user_locked
        ) VALUES (?, ?, 'narrator', 'Narrator', 'unspecified', 'unknown',
                  NULL, '[]', 0, 1, 1, NULL, NULL, 0)
        """,
        (char_id, job_id),
    )
    return char_id


def insert_chapters(
    conn: sqlite3.Connection,
    job_id: str,
    chapters: Iterable[dict[str, Any]],
) -> list[str]:
    ids: list[str] = []
    for ch in chapters:
        chapter_id = new_id()
        ids.append(chapter_id)
        conn.execute(
            """
            INSERT INTO chapters (
                id, job_id, chapter_index, title, kind, start_offset, end_offset,
                source_anchor, narrator_character_id, pov, status, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'unknown', 'PENDING', 0)
            """,
            (
                chapter_id,
                job_id,
                ch["chapter_index"],
                ch["title"],
                ch["kind"],
                ch["start_offset"],
                ch["end_offset"],
                ch.get("source_anchor"),
            ),
        )
    return ids


def insert_chunks(
    conn: sqlite3.Connection,
    job_id: str,
    chunks: Iterable[dict[str, Any]],
) -> list[str]:
    ids: list[str] = []
    for chunk in chunks:
        chunk_id = new_id()
        ids.append(chunk_id)
        conn.execute(
            """
            INSERT INTO chunks (
                id, job_id, chapter_id, chunk_index, start_offset, end_offset,
                text_sha256, scene_break_before, status, retry_count, last_error,
                claim_token, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, NULL, NULL, 0)
            """,
            (
                chunk_id,
                job_id,
                chunk["chapter_id"],
                chunk["chunk_index"],
                chunk["start_offset"],
                chunk["end_offset"],
                chunk["text_sha256"],
                1 if chunk.get("scene_break_before") else 0,
            ),
        )
    return ids


def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM pipeline_jobs WHERE id = ?", (job_id,)).fetchone()


def list_chapters(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM chapters WHERE job_id = ? ORDER BY chapter_index",
            (job_id,),
        )
    )


def list_chunks(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM chunks
            WHERE job_id = ?
            ORDER BY chapter_id, chunk_index
            """,
            (job_id,),
        )
    )


def job_db_path(work_dir: Path, job_id: str) -> Path:
    return work_dir / job_id / "pipeline.db"


def job_dir(work_dir: Path, job_id: str) -> Path:
    return work_dir / job_id
