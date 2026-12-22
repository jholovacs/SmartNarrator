"""Phase 2 analysis loop tests (offline ScriptedLlmClient)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from smartnarrator.config import AppConfig, LlmConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.llm.client import ScriptedLlmClient
from smartnarrator.pipeline.runner import run_job

FIXTURES = Path(__file__).parent / "fixtures"


def _delivery() -> dict:
    return {
        "pace": "moderate",
        "intensity": "medium",
        "whisper": False,
        "shout": False,
        "hesitation": False,
    }


def _content_span(text: str) -> tuple[int, int]:
    left = next((i for i, ch in enumerate(text) if not ch.isspace()), 0)
    right = len(text) - next(
        (i for i, ch in enumerate(reversed(text)) if not ch.isspace()), 0
    )
    return left, right


def pass1_narration_only(text: str) -> str:
    left, right = _content_span(text)
    payload = {
        "pov_pronouns": [],
        "named_entities": [],
        "dialogue_spans": [],
        "speaker_tags": [],
        "narration_segments": [{"start": left, "end": right}],
        "has_audible_dialogue": False,
    }
    return json.dumps(payload)


def pass2_narration_only(text: str) -> str:
    left, right = _content_span(text)
    payload = {
        "narrator": {"pov": "third_omniscient", "focal_character_key": None},
        "characters": [],
        "relationships": [],
        "beats": [
            {
                "beat_order": 0,
                "beat_type": "narration",
                "speaker_key": "narrator",
                "start": left,
                "end": right,
                "tenor_mood_tone": "neutral",
                "delivery_notes": _delivery(),
                "pause_after_ms": 250,
            }
        ],
    }
    return json.dumps(payload)


def pass1_dialogue(text: str, quote: str, speaker_surface: str, tag: str) -> str:
    q_start = text.index(quote)
    q_end = q_start + len(quote)
    t_start = text.index(tag)
    t_end = t_start + len(tag)
    n_start, n_end = _content_span(text)
    # Narration = whole content minus quote (approximate single segment before quote).
    payload = {
        "pov_pronouns": ["I"],
        "named_entities": [
            {
                "surface": speaker_surface,
                "start": text.index(speaker_surface),
                "end": text.index(speaker_surface) + len(speaker_surface),
                "kind": "person",
            }
        ],
        "dialogue_spans": [
            {
                "start": q_start,
                "end": q_end,
                "quote_style": "double",
                "text": quote,
            }
        ],
        "speaker_tags": [
            {
                "dialogue_index": 0,
                "tag_text": tag,
                "tag_start": t_start,
                "tag_end": t_end,
                "attributed_name": speaker_surface,
                "direction": "after",
            }
        ],
        "narration_segments": [{"start": n_start, "end": q_start}],
        "has_audible_dialogue": True,
    }
    return json.dumps(payload)


def pass2_dialogue(text: str, quote: str, entity_key: str, name: str) -> str:
    left, right = _content_span(text)
    q_start = text.index(quote)
    q_end = q_start + len(quote)
    payload = {
        "narrator": {"pov": "first", "focal_character_key": entity_key},
        "characters": [
            {
                "entity_key": entity_key,
                "canonical_name": name,
                "aliases": [name],
                "inferred_gender": "unknown",
                "age_bracket": "adult",
                "accent_cues": [],
                "vocal_traits": [],
                "speaks_audible_dialogue": True,
                "voices_chapter_narration": False,
                "match_prior_id": None,
            }
        ],
        "relationships": [],
        "beats": [
            {
                "beat_order": 0,
                "beat_type": "narration",
                "speaker_key": "narrator",
                "start": left,
                "end": q_start,
                "tenor_mood_tone": "neutral",
                "delivery_notes": _delivery(),
                "pause_after_ms": 100,
            },
            {
                "beat_order": 1,
                "beat_type": "dialogue",
                "speaker_key": entity_key,
                "start": q_start,
                "end": q_end,
                "tenor_mood_tone": "calm",
                "delivery_notes": _delivery(),
                "pause_after_ms": 100,
            },
            {
                "beat_order": 2,
                "beat_type": "narration",
                "speaker_key": "narrator",
                "start": q_end,
                "end": right,
                "tenor_mood_tone": "neutral",
                "delivery_notes": _delivery(),
                "pause_after_ms": 200,
            },
        ],
    }
    return json.dumps(payload)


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


def test_narration_only_creates_no_person_characters(tmp_path: Path) -> None:
    # Use a tiny narration-only manuscript (one chapter, few chunks).
    src = tmp_path / "quiet.txt"
    src.write_text(
        "Chapter 1\n\nThe road bent east through the pines.\n\nFrost clung to the posts.\n",
        encoding="utf-8",
    )
    summary = ingest_manuscript(src, config=_cfg(), work_dir=tmp_path / "work")
    job_id = summary["job_id"]
    db = connect(summary["db_path"])
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    chunks = repos.list_chunks(db, job_id)
    client = ScriptedLlmClient()
    for ch in chunks:
        text = source[ch["start_offset"] : ch["end_offset"]]
        client.push(pass1_narration_only(text))
        client.push(pass2_narration_only(text))
    db.close()

    result = run_job(job_id, config=_cfg(), work_dir=tmp_path / "work", client=client)
    assert result["failed"] == 0
    assert result["status"] == "awaiting_review"

    conn = connect(summary["db_path"])
    try:
        people = conn.execute(
            """
            SELECT * FROM characters
            WHERE job_id = ? AND entity_key != 'narrator'
            """,
            (job_id,),
        ).fetchall()
        assert people == []
        beats = conn.execute(
            "SELECT * FROM audio_beats WHERE job_id = ?", (job_id,)
        ).fetchall()
        assert beats
        assert all(b["speaker_label"] == "narrator" for b in beats)
        assert all(b["beat_type"] in {"narration", "sfx_cue"} for b in beats)
        for b in beats:
            assert (
                source[b["start_offset"] : b["end_offset"]] == b["raw_text"]
            )
        statuses = [
            r["status"]
            for r in conn.execute("SELECT status FROM chunks WHERE job_id = ?", (job_id,))
        ]
        assert statuses and all(s == "PASS2_DONE" for s in statuses)
    finally:
        conn.close()


def test_paraphrase_retried_then_failed_without_losing_prior(tmp_path: Path) -> None:
    src = tmp_path / "two.txt"
    src.write_text(
        "Chapter 1\n\nAlpha paragraph one stays quiet.\n\n"
        "Chapter 2\n\nBeta paragraph should fail extraction.\n",
        encoding="utf-8",
    )
    cfg = _cfg()
    summary = ingest_manuscript(src, config=cfg, work_dir=tmp_path / "work")
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    chunks = sorted(repos.list_chunks(conn, job_id), key=lambda r: r["chunk_index"])
    # Expect one chunk per chapter for this short text.
    assert len(chunks) >= 2
    c0 = source[chunks[0]["start_offset"] : chunks[0]["end_offset"]]
    c1 = source[chunks[1]["start_offset"] : chunks[1]["end_offset"]]
    conn.close()

    client = ScriptedLlmClient()
    # Chunk 0 succeeds.
    client.push(pass1_narration_only(c0))
    client.push(pass2_narration_only(c0))
    # Chunk 1 Pass1: unrecoverable garbage for each retry attempt.
    for _ in range(cfg.llm.max_retries):
        client.push("NOT JSON AT ALL {{{")

    result = run_job(job_id, config=cfg, work_dir=tmp_path / "work", client=client)
    assert result["failed"] >= 1

    conn = connect(summary["db_path"])
    try:
        rows = {
            r["id"]: r
            for r in conn.execute("SELECT * FROM chunks WHERE job_id = ?", (job_id,))
        }
        assert rows[chunks[0]["id"]]["status"] == "PASS2_DONE"
        assert rows[chunks[1]["id"]]["status"] == "FAILED"
        beats0 = conn.execute(
            "SELECT COUNT(*) AS n FROM audio_beats WHERE chunk_id = ?",
            (chunks[0]["id"],),
        ).fetchone()["n"]
        assert beats0 >= 1
    finally:
        conn.close()


def test_kill_and_resume_does_not_duplicate_aliases(tmp_path: Path) -> None:
    src = tmp_path / "dlg.txt"
    src.write_text(
        'Chapter 1\n\nMara waited.\n\n"Hello," said Mara.\n',
        encoding="utf-8",
    )
    cfg = _cfg()
    summary = ingest_manuscript(src, config=cfg, work_dir=tmp_path / "work")
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    chunk = repos.list_chunks(conn, job_id)[0]
    text = source[chunk["start_offset"] : chunk["end_offset"]]
    quote = '"Hello,"'
    # Ensure quote exists
    assert quote in text
    client = ScriptedLlmClient()
    client.push(pass1_dialogue(text, quote, "Mara", "said Mara"))
    client.push(pass2_dialogue(text, quote, "mara", "Mara"))
    # Second full run (resume after complete) should hit cache — no extra pushes needed
    # but if pass2 runs again with same hash it won't call. Push extras just in case.
    client.push(pass1_dialogue(text, quote, "Mara", "said Mara"))
    client.push(pass2_dialogue(text, quote, "mara", "Mara"))
    conn.close()

    run_job(job_id, config=cfg, work_dir=tmp_path / "work", client=client)
    # Idempotent second run (cache hits; should not duplicate aliases).
    run_job(job_id, config=cfg, work_dir=tmp_path / "work", client=client)

    conn = connect(summary["db_path"])
    aliases = conn.execute(
        """
        SELECT alias_normalized, COUNT(*) AS n
        FROM character_aliases WHERE job_id = ?
        GROUP BY alias_normalized
        HAVING n > 1
        """,
        (job_id,),
    ).fetchall()
    assert aliases == []
    mara = conn.execute(
        "SELECT COUNT(*) AS n FROM characters WHERE job_id = ? AND entity_key = 'mara'",
        (job_id,),
    ).fetchone()["n"]
    assert mara == 1
    chunk_id = chunk["id"]
    # Crash recovery: valid pass2 already stored; leave chunk mid-flight.
    conn.execute(
        "UPDATE chunks SET status = 'PASS2_RUNNING', claim_token = 'x' WHERE id = ?",
        (chunk_id,),
    )
    conn.close()

    run_job(job_id, config=cfg, work_dir=tmp_path / "work", client=ScriptedLlmClient())

    conn = connect(summary["db_path"])
    try:
        row = conn.execute("SELECT status FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        assert row["status"] == "PASS2_DONE"
        mara2 = conn.execute(
            "SELECT COUNT(*) AS n FROM characters WHERE job_id = ? AND entity_key = 'mara'",
            (job_id,),
        ).fetchone()["n"]
        assert mara2 == 1
    finally:
        conn.close()


def test_status_shows_beats_and_characters(tmp_path: Path) -> None:
    src = tmp_path / "n.txt"
    src.write_text("Chapter 1\n\nOnly narration here.\n", encoding="utf-8")
    cfg = _cfg()
    summary = ingest_manuscript(src, config=cfg, work_dir=tmp_path / "work")
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    conn = connect(summary["db_path"])
    chunks = repos.list_chunks(conn, summary["job_id"])
    client = ScriptedLlmClient()
    for ch in chunks:
        text = source[ch["start_offset"] : ch["end_offset"]]
        client.push(pass1_narration_only(text))
        client.push(pass2_narration_only(text))
    conn.close()
    run_job(summary["job_id"], config=cfg, work_dir=tmp_path / "work", client=client)

    from smartnarrator.cli import main
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            main(
                [
                    "--config",
                    "config.example.yaml",
                    "status",
                    summary["job_id"],
                    "--work-dir",
                    str(tmp_path / "work"),
                ]
            )
        except SystemExit as exc:
            assert exc.code == 0
    payload = json.loads(buf.getvalue())
    assert payload["beat_count"] >= 1
    assert payload["character_count"] >= 1  # narrator
    assert payload["chunk_status_counts"].get("PASS2_DONE", 0) >= 1
