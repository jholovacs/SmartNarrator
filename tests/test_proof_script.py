"""Acting script cleaning and Finishing helpers."""

from __future__ import annotations

from pathlib import Path

from smartnarrator.proof.script import (
    build_acting_script,
    clean_spoken_line,
    script_filename,
    stage_direction,
)
from smartnarrator.proof.service import ProofError, build_audio, update_job_title
from smartnarrator.config import load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.pipeline.machine import ChunkStatus


def test_clean_spoken_line_strips_edge_quotes() -> None:
    assert clean_spoken_line('  "Hello there."  ') == "Hello there."
    assert clean_spoken_line("“Hello”") == "Hello"
    assert clean_spoken_line("She said \"hi\" softly") == 'She said "hi" softly'


def test_stage_direction_and_script() -> None:
    beats = [
        {
            "beat_type": "narration",
            "speaker": {"canonical_name": "Narrator", "entity_key": "narrator"},
            "tts_ready_text": "  She walked in.  ",
            "tenor_mood_tone": "calm",
            "delivery_notes": {"pace": "moderate", "intensity": "medium"},
        },
        {
            "beat_type": "dialogue",
            "speaker": {"canonical_name": "Jenny", "entity_key": "jenny"},
            "tts_ready_text": "“Leave me alone.”",
            "tenor_mood_tone": "annoyed",
            "delivery_notes": {"pace": "fast", "intensity": "high", "whisper": True},
        },
        {
            "beat_type": "narration",
            "tts_ready_text": "”\n\n“",
            "tenor_mood_tone": "",
            "delivery_notes": {},
        },
    ]
    text = build_acting_script(title="DAY 1", beats=beats)
    assert text.startswith("DAY 1\n")
    assert "NARRATOR" in text
    assert "[calm]" in text
    assert "She walked in." in text
    assert "JENNY" in text
    assert "annoyed" in text
    assert "whisper" in text
    assert "Leave me alone." in text
    assert stage_direction(beats[1]).startswith("annoyed")
    assert script_filename("Day 1!") == "Day_1_script.txt"


def _seed_tiny(tmp_path: Path) -> tuple[str, Path, str]:
    src = tmp_path / "tiny.txt"
    src.write_text("Chapter 1\n\nHello world.\n", encoding="utf-8")
    work = tmp_path / "work"
    cfg = load_config(Path("config.example.yaml"))
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    text = "Hello world."
    start = source.index(text)
    narr = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()
    beat_id = new_id()
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            tts_ready_text, delivery_notes, status, proof_ok, is_user_locked
        ) VALUES (?, ?, ?, ?, 0, 'narration', ?, 'narrator', ?, ?, ?, ?, '{}', 'APPROVED', 0, 0)
        """,
        (
            beat_id,
            job_id,
            chunk["chapter_id"],
            chunk["id"],
            narr["id"],
            start,
            start + len(text),
            text,
            text,
        ),
    )
    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.APPROVED, chunk["id"]),
    )
    profile_id = new_id()
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, speed, pitch, engine_params, version, is_user_locked
        ) VALUES (?, 'Narrator Stub', 'stub', 1.0, 0.0, '{}', 1, 1)
        """,
        (profile_id,),
    )
    conn.execute(
        """
        INSERT INTO voice_assignments (
            id, job_id, character_id, voice_profile_id, is_user_locked
        ) VALUES (?, ?, ?, ?, 1)
        """,
        (new_id(), job_id, narr["id"], profile_id),
    )
    conn.commit()
    conn.close()
    return job_id, work, beat_id


def test_build_audio_gated_until_proof_ok(tmp_path: Path) -> None:
    from smartnarrator.proof.service import inspection_status

    job_id, work, beat_id = _seed_tiny(tmp_path)
    try:
        build_audio(job_id, work_dir=work)
        assert False, "expected ProofError"
    except ProofError as exc:
        assert "Mark OK" in str(exc)

    assert inspection_status(job_id, work_dir=work)["ready_to_build_audio"] is False

    conn = connect(repos.job_db_path(work, job_id))
    conn.execute("UPDATE audio_beats SET proof_ok = 1 WHERE id = ?", (beat_id,))
    conn.commit()
    conn.close()

    assert inspection_status(job_id, work_dir=work)["ready_to_build_audio"] is True


def test_update_job_title(tmp_path: Path) -> None:
    job_id, work, _ = _seed_tiny(tmp_path)
    out = update_job_title(job_id, "  New Title  ", work_dir=work)
    assert out["title"] == "New Title"
    conn = connect(repos.job_db_path(work, job_id))
    assert repos.get_job(conn, job_id)["title"] == "New Title"
    conn.close()


def test_project_export_import_roundtrip(tmp_path: Path) -> None:
    from smartnarrator.proof.package import export_project_zip, import_project_zip

    job_id, work, _ = _seed_tiny(tmp_path)
    update_job_title(job_id, "Export Me", work_dir=work)
    zpath = tmp_path / "pkg.smartnarrator.zip"
    export_project_zip(job_id, work, zpath)
    assert zpath.is_file()
    # Force new id by pre-creating same folder
    result = import_project_zip(zpath, work)
    assert result["job_id"]
    assert (work / result["job_id"] / "pipeline.db").is_file()
    conn = connect(repos.job_db_path(work, result["job_id"]))
    assert repos.get_job(conn, result["job_id"])["title"] == "Export Me"
    conn.close()
