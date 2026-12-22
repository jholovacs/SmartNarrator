"""Phase 3 review gate: export/import locks, merge/split, approve, re-extract."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from smartnarrator.analysis.registry import normalize_alias
from smartnarrator.config import AppConfig, LlmConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.llm.client import ScriptedLlmClient
from smartnarrator.ops import approve, export_review, import_review, requeue_chunks
from smartnarrator.pipeline.runner import run_job
from smartnarrator.review.approve import ApproveBlocked
from smartnarrator.review.import_bundle import StaleManifestError
from tests.test_analysis import (
    pass1_dialogue,
    pass1_narration_only,
    pass2_dialogue,
    pass2_narration_only,
)


def _cfg() -> AppConfig:
    base = load_config(Path("config.example.yaml"))
    return AppConfig(
        llm=LlmConfig(
            base_url=base.llm.base_url,
            model_name="scripted",
            num_ctx=base.llm.num_ctx,
            temperature=0.0,
            json_mode="json_object",
            timeout_s=5,
            max_retries=2,
        ),
        ingest=base.ingest,
        normalize=base.normalize,
        tts=base.tts,
        mastering=base.mastering,
        pipeline=replace(base.pipeline, analysis_mode="legacy"),
        paths=base.paths,
    )


def _run_dialogue_job(tmp_path: Path) -> tuple[str, Path, str]:
    src = tmp_path / "talk.txt"
    src.write_text(
        'Chapter 1\n\nMara waited.\n\n"Hello," said Mara.\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=_cfg(), work_dir=work)
    job_id = summary["job_id"]
    db = connect(summary["db_path"])
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    chunks = repos.list_chunks(db, job_id)
    client = ScriptedLlmClient()
    quote = '"Hello,"'
    for ch in chunks:
        text = source[ch["start_offset"] : ch["end_offset"]]
        if "Hello" in text:
            client.push(pass1_dialogue(text, quote, "Mara", "said Mara"))
            client.push(pass2_dialogue(text, quote, "mara", "Mara"))
        else:
            client.push(pass1_narration_only(text))
            client.push(pass2_narration_only(text))
    db.close()
    result = run_job(job_id, config=_cfg(), work_dir=work, client=client)
    assert result["failed"] == 0
    return job_id, work, source


def test_export_import_locks_and_survives_reextract(tmp_path: Path) -> None:
    job_id, work, source = _run_dialogue_job(tmp_path)
    exported = export_review(job_id, work_dir=work)
    review_dir = Path(exported["review_dir"])
    chars_path = review_dir / "characters.yaml"
    doc = yaml.safe_load(chars_path.read_text(encoding="utf-8"))

    mara = next(c for c in doc["characters"] if c["entity_key"] == "mara")
    mara["gender"] = "female"
    mara["accent"] = "soft highland"
    mara["notes"] = "curated in review"
    mara["vocal_traits"] = ["warm", "clear"]
    chars_path.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    # Lock one beat and assign a voice.
    chapter_files = sorted((review_dir / "chapters").glob("*.yaml"))
    assert chapter_files
    ch_doc = yaml.safe_load(chapter_files[0].read_text(encoding="utf-8"))
    locked_beat = next(b for b in ch_doc["beats"] if b["beat_type"] == "dialogue")
    locked_beat["tenor_mood_tone"] = "gentle_lock"
    locked_beat_id = locked_beat["id"]
    chapter_files[0].write_text(
        yaml.safe_dump(ch_doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    voices_path = review_dir / "voice_profiles.yaml"
    assigns_path = review_dir / "voice_assignments.yaml"
    profile_id = "vp_mara_test"
    voices_path.write_text(
        yaml.safe_dump(
            {
                "voice_profiles": [
                    {
                        "id": profile_id,
                        "name": "Mara Soft",
                        "engine": "stub",
                        "speed": 1.0,
                        "pitch": 0.0,
                        "engine_params": {},
                        "version": 1,
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assigns_path.write_text(
        yaml.safe_dump(
            {
                "voice_assignments": [
                    {
                        "entity_key": "mara",
                        "voice_profile_id": profile_id,
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    stats = import_review(job_id, work_dir=work)
    assert stats["characters_updated"] >= 1
    assert stats["voice_profiles_upserted"] == 1
    assert stats["voice_assignments_upserted"] == 1

    conn = connect(repos.job_db_path(work, job_id))
    try:
        mara_row = conn.execute(
            "SELECT * FROM characters WHERE job_id = ? AND entity_key = 'mara'",
            (job_id,),
        ).fetchone()
        assert mara_row["is_user_locked"] == 1
        assert mara_row["gender"] == "female"
        assert mara_row["accent"] == "soft highland"
        assert mara_row["notes"] == "curated in review"
        assert json.loads(mara_row["vocal_traits"]) == ["warm", "clear"]

        beat_row = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (locked_beat_id,)
        ).fetchone()
        assert beat_row["is_user_locked"] == 1
        assert beat_row["tenor_mood_tone"] == "gentle_lock"

        assign = conn.execute(
            "SELECT * FROM voice_assignments WHERE job_id = ?", (job_id,)
        ).fetchone()
        assert assign is not None
        assert assign["is_user_locked"] == 1
        assert assign["voice_profile_id"] == profile_id
    finally:
        conn.close()

    # Re-extract: unlocked beats may change; locked beat + locked character survive.
    requeue_chunks(job_id, chunk_indexes=[0], work_dir=work)
    # After requeue of PASS2_DONE, status may be PENDING — push scripted responses again.
    conn = connect(repos.job_db_path(work, job_id))
    try:
        chunks = repos.list_chunks(conn, job_id)
        client = ScriptedLlmClient()
        for ch in chunks:
            if ch["status"] != "PENDING":
                continue
            text = source[ch["start_offset"] : ch["end_offset"]]
            # Deliberately different traits / tenor so unlocked rows would change.
            if "Hello" in text:
                p2 = json.loads(pass2_dialogue(text, '"Hello,"', "mara", "Mara"))
                p2["characters"][0]["inferred_gender"] = "male"
                p2["characters"][0]["accent_cues"] = ["harsh"]
                p2["characters"][0]["vocal_traits"] = ["scratchy"]
                for b in p2["beats"]:
                    if b["beat_type"] == "dialogue":
                        b["tenor_mood_tone"] = "should_not_overwrite_lock"
                client.push(pass1_dialogue(text, '"Hello,"', "Mara", "said Mara"))
                client.push(json.dumps(p2))
            else:
                client.push(pass1_narration_only(text))
                client.push(pass2_narration_only(text))
    finally:
        conn.close()

    result = run_job(job_id, config=_cfg(), work_dir=work, client=client)
    assert result["failed"] == 0

    conn = connect(repos.job_db_path(work, job_id))
    try:
        mara_row = conn.execute(
            "SELECT * FROM characters WHERE job_id = ? AND entity_key = 'mara'",
            (job_id,),
        ).fetchone()
        assert mara_row["gender"] == "female"
        assert mara_row["accent"] == "soft highland"
        assert mara_row["notes"] == "curated in review"
        assert json.loads(mara_row["vocal_traits"]) == ["warm", "clear"]

        beat_row = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (locked_beat_id,)
        ).fetchone()
        assert beat_row is not None
        assert beat_row["is_user_locked"] == 1
        assert beat_row["tenor_mood_tone"] == "gentle_lock"

        assign = conn.execute(
            "SELECT * FROM voice_assignments WHERE job_id = ?", (job_id,)
        ).fetchone()
        assert assign["voice_profile_id"] == profile_id
        assert assign["is_user_locked"] == 1

        alias = conn.execute(
            """
            SELECT * FROM character_aliases
            WHERE character_id = ? AND alias_normalized = ?
            """,
            (mara_row["id"], normalize_alias("Mara")),
        ).fetchone()
        assert alias is not None
    finally:
        conn.close()


def test_merge_and_stale_manifest(tmp_path: Path) -> None:
    job_id, work, _source = _run_dialogue_job(tmp_path)
    # Seed a second unlocked character to merge away.
    conn = connect(repos.job_db_path(work, job_id))
    try:
        from smartnarrator.ids import new_id

        dup_id = new_id()
        mara = conn.execute(
            "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'mara'",
            (job_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO characters (
                id, job_id, entity_key, canonical_name, gender, age_bracket,
                vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
                is_narrator, notes, merged_into_id, is_user_locked
            ) VALUES (?, ?, 'mara_dup', 'Mara Dup', 'unknown', 'adult', '[]', 1, 0, 0, '', NULL, 0)
            """,
            (dup_id, job_id),
        )
        conn.execute(
            """
            INSERT INTO character_aliases (
                id, job_id, character_id, alias, alias_normalized, kind, is_user_locked
            ) VALUES (?, ?, ?, 'MaraDup', ?, 'name', 0)
            """,
            (new_id(), job_id, dup_id, normalize_alias("MaraDup")),
        )
        # Point a narration beat at dup so merge repoints.
        beat = conn.execute(
            """
            SELECT id FROM audio_beats
            WHERE job_id = ? AND beat_type = 'narration'
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        conn.execute(
            "UPDATE audio_beats SET speaker_id = ?, speaker_label = 'mara_dup' WHERE id = ?",
            (dup_id, beat["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    exported = export_review(job_id, work_dir=work)
    review_dir = Path(exported["review_dir"])
    chars_path = review_dir / "characters.yaml"
    doc = yaml.safe_load(chars_path.read_text(encoding="utf-8"))
    doc["operations"] = [
        {"op": "merge", "from_key": "mara_dup", "into_key": "mara", "force": False}
    ]
    chars_path.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    stats = import_review(job_id, work_dir=work)
    assert stats["merges"] == 1

    conn = connect(repos.job_db_path(work, job_id))
    try:
        dup = conn.execute(
            "SELECT * FROM characters WHERE entity_key = 'mara_dup'"
        ).fetchone()
        assert dup["merged_into_id"] is not None
        mara = conn.execute(
            "SELECT id FROM characters WHERE entity_key = 'mara'"
        ).fetchone()
        assert dup["merged_into_id"] == mara["id"]
        still_on_dup = conn.execute(
            "SELECT COUNT(*) AS n FROM audio_beats WHERE speaker_id = ?",
            (dup["id"],),
        ).fetchone()["n"]
        assert still_on_dup == 0
    finally:
        conn.close()

    # Same manifest without re-export is stale (locks / merge changed fingerprints).
    with pytest.raises(StaleManifestError):
        import_review(job_id, work_dir=work)


def _assign_stub_voices(work: Path, job_id: str) -> None:
    """Give every unmerged character a voice so the approve coverage gate passes."""
    from smartnarrator.ids import new_id

    conn = connect(repos.job_db_path(work, job_id))
    try:
        profile_id = new_id()
        conn.execute(
            """
            INSERT INTO voice_profiles (
                id, name, engine, speed, pitch, engine_params, version, is_user_locked
            ) VALUES (?, 'Stub', 'stub', 1.0, 0.0, '{}', 1, 1)
            """,
            (profile_id,),
        )
        for row in conn.execute(
            """
            SELECT c.id FROM characters c
            WHERE c.job_id = ? AND c.merged_into_id IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM voice_assignments va WHERE va.character_id = c.id
              )
            """,
            (job_id,),
        ).fetchall():
            conn.execute(
                "INSERT INTO voice_assignments (id, job_id, character_id, voice_profile_id, "
                "is_user_locked) VALUES (?, ?, ?, ?, 1)",
                (new_id(), job_id, row["id"], profile_id),
            )
        conn.commit()
    finally:
        conn.close()


def test_approve_blocks_unknown_then_succeeds(tmp_path: Path) -> None:
    job_id, work, _source = _run_dialogue_job(tmp_path)
    conn = connect(repos.job_db_path(work, job_id))
    try:
        conn.execute(
            """
            UPDATE audio_beats
            SET speaker_label = 'unknown', speaker_id = NULL
            WHERE beat_type = 'dialogue'
            """
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ApproveBlocked):
        approve(job_id, work_dir=work)

    # Fix via review import.
    exported = export_review(job_id, work_dir=work)
    review_dir = Path(exported["review_dir"])
    for path in (review_dir / "chapters").glob("*.yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for b in doc["beats"]:
            if b["beat_type"] == "dialogue":
                b["speaker_label"] = "mara"
        path.write_text(
            yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    import_review(job_id, work_dir=work)
    _assign_stub_voices(work, job_id)

    result = approve(job_id, work_dir=work)
    assert result["approved_beats"] > 0
    assert result["skipped"] == []

    conn = connect(repos.job_db_path(work, job_id))
    try:
        statuses = {
            r["status"]
            for r in conn.execute(
                "SELECT status FROM chunks WHERE job_id = ?", (job_id,)
            )
        }
        assert statuses == {"APPROVED"}
        beat_statuses = {
            r["status"]
            for r in conn.execute(
                "SELECT status FROM audio_beats WHERE job_id = ?", (job_id,)
            )
        }
        assert beat_statuses == {"APPROVED"}
    finally:
        conn.close()
