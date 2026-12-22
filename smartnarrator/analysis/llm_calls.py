"""Idempotent llm_calls row helpers."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from smartnarrator.ids import new_id
from smartnarrator.log import utc_now


def begin_llm_call(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    chunk_id: str,
    stage: str,
    prompt_version: str,
    input_hash: str,
    request: dict[str, Any],
    beat_id: str | None = None,
) -> str:
    """Insert or reset a started llm_calls row; returns call id."""
    existing = conn.execute(
        """
        SELECT id, status FROM llm_calls
        WHERE chunk_id = ? AND IFNULL(beat_id, '') = IFNULL(?, '')
          AND stage = ? AND input_hash = ? AND prompt_version = ?
        """,
        (chunk_id, beat_id, stage, input_hash, prompt_version),
    ).fetchone()
    now = utc_now()
    req = json.dumps(request, ensure_ascii=False)
    if existing:
        conn.execute(
            """
            UPDATE llm_calls
            SET request_json = ?, response_raw = NULL, response_json = NULL,
                status = 'started', error = NULL, created_at = ?
            WHERE id = ?
            """,
            (req, now, existing["id"]),
        )
        return existing["id"]
    call_id = new_id()
    conn.execute(
        """
        INSERT INTO llm_calls (
            id, job_id, chunk_id, beat_id, stage, prompt_version, input_hash,
            request_json, response_raw, response_json, status, error, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'started', NULL, ?)
        """,
        (call_id, job_id, chunk_id, beat_id, stage, prompt_version, input_hash, req, now),
    )
    return call_id


def find_valid_call(
    conn: sqlite3.Connection,
    *,
    chunk_id: str,
    stage: str,
    input_hash: str,
    prompt_version: str,
    beat_id: str | None = None,
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM llm_calls
        WHERE chunk_id = ? AND IFNULL(beat_id, '') = IFNULL(?, '')
          AND stage = ? AND input_hash = ? AND prompt_version = ?
          AND status = 'valid'
        """,
        (chunk_id, beat_id, stage, input_hash, prompt_version),
    ).fetchone()
