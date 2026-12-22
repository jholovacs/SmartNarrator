"""One manuscript → one job under work/."""

from __future__ import annotations

from pathlib import Path

from smartnarrator.config import load_config
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.jobs import find_jobs_by_source_sha


def test_ingest_reuses_same_source(tmp_path: Path) -> None:
    cfg = load_config(Path("config.example.yaml"))
    src = Path("tests/fixtures/dialogue_story.md")
    work = tmp_path / "work"
    first = ingest_manuscript(src, config=cfg, work_dir=work)
    second = ingest_manuscript(src, config=cfg, work_dir=work)
    assert first["job_id"] == second["job_id"]
    assert second["reused"] is True
    assert len(find_jobs_by_source_sha(work, first["source_sha256"])) == 1


def test_ingest_force_new_creates_duplicate(tmp_path: Path) -> None:
    cfg = load_config(Path("config.example.yaml"))
    src = Path("tests/fixtures/dialogue_story.md")
    work = tmp_path / "work"
    first = ingest_manuscript(src, config=cfg, work_dir=work)
    second = ingest_manuscript(src, config=cfg, work_dir=work, force_new=True)
    assert first["job_id"] != second["job_id"]
    assert second["reused"] is False
    assert len(find_jobs_by_source_sha(work, first["source_sha256"])) == 2
