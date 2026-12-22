"""Ops helpers used by CLI/MCP."""

from __future__ import annotations

from pathlib import Path

from smartnarrator.config import load_config
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator import ops


def test_list_jobs_and_status(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    src.write_text("Chapter 1\n\nHello world.\n", encoding="utf-8")
    summary = ingest_manuscript(
        src, config=load_config(Path("config.example.yaml")), work_dir=tmp_path / "work"
    )
    jobs = ops.list_jobs(work_dir=tmp_path / "work")
    assert any(j["job_id"] == summary["job_id"] for j in jobs)
    status = ops.get_status(summary["job_id"], work_dir=tmp_path / "work")
    assert status["chunk_count"] >= 1
    chunks = ops.list_chunks(summary["job_id"], work_dir=tmp_path / "work")
    assert chunks[0]["status"] == "PENDING"
    detail = ops.get_chunk_detail(summary["job_id"], 0, work_dir=tmp_path / "work")
    assert "Hello" in detail["text_preview"]
