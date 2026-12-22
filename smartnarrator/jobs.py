"""Cross-job helpers under the work/ directory (one manuscript → one job)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

# Prefer the furthest-along duplicate when the same source was ingested twice.
_STATUS_RANK = {
    "completed": 100,
    "mastering": 95,
    "proofed": 90,
    "awaiting_proof": 85,
    "synthesizing": 80,
    "awaiting_review": 70,
    "running": 60,
    "pending": 10,
    "failed": 0,
}


def iter_job_dbs(work_dir: Path | str) -> list[Path]:
    root = Path(work_dir)
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/pipeline.db") if p.is_file())


def find_jobs_by_source_sha(
    work_dir: Path | str,
    source_sha256: str,
) -> list[dict[str, Any]]:
    """Return all jobs whose pipeline_jobs.source_sha256 matches."""
    found: list[dict[str, Any]] = []
    for db_path in iter_job_dbs(work_dir):
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT id, title, status, source_sha256, source_path,
                       canonical_text_path, created_at, updated_at
                FROM pipeline_jobs
                WHERE source_sha256 = ?
                """,
                (source_sha256,),
            ).fetchone()
            conn.close()
        except sqlite3.Error:
            continue
        if row is None:
            continue
        found.append(
            {
                "job_id": row["id"],
                "title": row["title"],
                "status": row["status"],
                "source_sha256": row["source_sha256"],
                "source_path": row["source_path"],
                "canonical_text_path": row["canonical_text_path"],
                "db_path": str(db_path.resolve()),
                "job_dir": str(db_path.parent.resolve()),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "rank": _STATUS_RANK.get((row["status"] or "").casefold(), 1),
            }
        )
    found.sort(key=lambda j: (j["rank"], j["updated_at"] or ""), reverse=True)
    return found


def pick_canonical_job(
    work_dir: Path | str,
    source_sha256: str,
) -> dict[str, Any] | None:
    """Best existing job for this manuscript, or None."""
    jobs = find_jobs_by_source_sha(work_dir, source_sha256)
    return jobs[0] if jobs else None
