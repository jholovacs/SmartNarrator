"""Phase 4 normalization: rules, lexicon, heteronyms, locked edits."""

from __future__ import annotations

import json
from pathlib import Path

from smartnarrator.config import AppConfig, LlmConfig, NormalizeConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.llm.client import ScriptedLlmClient
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.normalize.apply import (
    apply_transforms,
    find_lexicon_transforms,
    load_locked_edits,
    merge_transforms,
    normalize_beat,
    seed_lexicon_rule,
)
from smartnarrator.normalize.pipeline import normalize_job
from smartnarrator.normalize.rules import (
    find_ambiguous_abbrev_spans,
    find_rule_transforms,
    year_to_words,
)
from smartnarrator.normalize.heteronyms import find_heteronym_spans
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus


def _cfg(**norm_overrides: object) -> AppConfig:
    base = load_config(Path("config.example.yaml"))
    n = base.normalize
    normalize = NormalizeConfig(
        heteronyms=bool(norm_overrides.get("heteronyms", n.heteronyms)),
        numbers=bool(norm_overrides.get("numbers", n.numbers)),
        abbreviations=bool(norm_overrides.get("abbreviations", n.abbreviations)),
        heteronym_words=n.heteronym_words,
    )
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
        normalize=normalize,
        tts=base.tts,
        mastering=base.mastering,
        pipeline=base.pipeline,
        paths=base.paths,
    )


def test_year_and_number_rules() -> None:
    assert year_to_words(1998) == "nineteen ninety-eight"
    assert year_to_words(2000) == "two thousand"
    assert year_to_words(2015) == "twenty fifteen"

    text = "In 1998 she paid $5.50 for the 1st ticket at 3:30pm on Main St."
    # St. is ambiguous — not claimed by rules.
    tx = find_rule_transforms(text)
    kinds = {t.kind for t in tx}
    assert "number" in kinds or "currency" in kinds
    applied = apply_transforms(text, tx)
    assert "nineteen ninety-eight" in applied
    assert "five dollars and fifty cents" in applied
    assert "first" in applied
    assert "three thirty" in applied.lower() or "P M" in applied
    assert "Main St." in applied  # left for LLM
    assert find_ambiguous_abbrev_spans(text)


def test_st_louis_vs_main_st_candidates() -> None:
    a = "She drove to St. Louis."
    b = "He lives on Main St."
    assert find_ambiguous_abbrev_spans(a)[0]["original"] == "St."
    assert find_ambiguous_abbrev_spans(b)[0]["original"] == "St."


def test_title_abbreviations() -> None:
    text = "Dr. Smith and Mr. Jones met Sgt. Lee."
    tx = find_rule_transforms(text, numbers=False, abbreviations=True)
    applied = apply_transforms(text, tx)
    assert "Doctor Smith" in applied
    assert "Mister Jones" in applied
    assert "Sergeant Lee" in applied


def test_heteronym_span_detection() -> None:
    text = "I will read the book I read yesterday near the wind farm."
    spans = find_heteronym_spans(text, ("read", "wind", "lead"))
    words = [s["original"].casefold() for s in spans]
    assert words.count("read") == 2
    assert "wind" in words


def test_lexicon_fantasy_name_and_locked_edit(tmp_path: Path) -> None:
    cfg = _cfg(heteronyms=False)
    src = tmp_path / "lex.txt"
    src.write_text(
        "Chapter 1\n\nXaelthar walked into St. Louis in 1998.\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    logger = EventLogger(conn, job_id, work / job_id / "events.jsonl")

    # Seed a beat manually on the first chunk (skip LLM analysis).
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    raw = source[chunk["start_offset"] : chunk["end_offset"]].strip()
    # Use exact slice from source for offset fidelity.
    start = source.index(raw)
    end = start + len(raw)
    beat_id = new_id()
    now = utc_now()
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            status, is_user_locked
        ) VALUES (?, ?, ?, ?, 0, 'narration', NULL, 'narrator', ?, ?, ?, 'PENDING', 0)
        """,
        (beat_id, job_id, chunk["chapter_id"], chunk["id"], start, end, raw),
    )
    seed_lexicon_rule(
        conn,
        job_id=job_id,
        grapheme="Xaelthar",
        spoken_form="ZALE-thar",
        scope="name",
        locked=True,
    )
    conn.commit()

    # Mark chunk PASS2_DONE so normalize can advance it.
    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.PASS2_DONE, chunk["id"]),
    )
    conn.commit()

    beat = conn.execute("SELECT * FROM audio_beats WHERE id = ?", (beat_id,)).fetchone()
    result = normalize_beat(
        conn,
        logger,
        job_id=job_id,
        beat=beat,
        source_text=source,
        client=None,
        config=cfg,
    )
    assert "ZALE-thar" in result["tts_ready_text"]
    assert "nineteen ninety-eight" in result["tts_ready_text"]

    # Lock one edit (the year) with a custom spoken form.
    year_edit = conn.execute(
        """
        SELECT * FROM normalization_edits
        WHERE beat_id = ? AND kind = 'number' AND original = '1998'
        """,
        (beat_id,),
    ).fetchone()
    assert year_edit is not None
    conn.execute(
        """
        UPDATE normalization_edits
        SET is_user_locked = 1, replacement = 'nineteen ninety eight'
        WHERE id = ?
        """,
        (year_edit["id"],),
    )
    # Rewind beat to PENDING for second normalize.
    conn.execute(
        "UPDATE audio_beats SET status = 'PENDING', tts_ready_text = NULL WHERE id = ?",
        (beat_id,),
    )
    conn.commit()

    beat = conn.execute("SELECT * FROM audio_beats WHERE id = ?", (beat_id,)).fetchone()
    result2 = normalize_beat(
        conn,
        logger,
        job_id=job_id,
        beat=beat,
        source_text=source,
        client=None,
        config=cfg,
    )
    assert "nineteen ninety eight" in result2["tts_ready_text"]
    assert "ZALE-thar" in result2["tts_ready_text"]
    locked = load_locked_edits(conn, beat_id)
    assert any(t.replacement == "nineteen ninety eight" for t in locked)
    conn.close()


def test_heteronym_llm_and_job_pipeline(tmp_path: Path) -> None:
    cfg = _cfg(heteronyms=True)
    src = tmp_path / "het.txt"
    # Keep short so one chunk; include read + St.
    body = 'Chapter 1\n\nI will read the map near Main St.\n'
    src.write_text(body, encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    raw = "I will read the map near Main St."
    start = source.index(raw)
    end = start + len(raw)
    beat_id = new_id()
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            status, is_user_locked
        ) VALUES (?, ?, ?, ?, 0, 'narration', NULL, 'narrator', ?, ?, ?, 'PENDING', 0)
        """,
        (beat_id, job_id, chunk["chapter_id"], chunk["id"], start, end, raw),
    )
    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.PASS2_DONE, chunk["id"]),
    )
    conn.commit()
    conn.close()

    read_start = raw.index("read")
    st_start = raw.index("St.")
    llm_payload = {
        "tts_ready_text": "I will reed the map near Main Street.",
        "transforms": [
            {
                "kind": "heteronym",
                "start": read_start,
                "end": read_start + 4,
                "original": "read",
                "replacement": "reed",
                "ipa": None,
                "confidence": 0.9,
                "source": "llm",
            },
            {
                "kind": "abbreviation",
                "start": st_start,
                "end": st_start + 3,
                "original": "St.",
                "replacement": "Street",
                "ipa": None,
                "confidence": 0.95,
                "source": "llm",
            },
        ],
    }
    client = ScriptedLlmClient()
    client.push(json.dumps(llm_payload))

    result = normalize_job(
        job_id,
        config=cfg,
        work_dir=work,
        client=client,
    )
    assert result["failed"] == 0
    assert result["processed"] >= 1

    conn = connect(summary["db_path"])
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        assert beat["tts_ready_text"] is not None
        assert "reed" in beat["tts_ready_text"]
        assert "Street" in beat["tts_ready_text"]
        assert beat["status"] in {
            BeatStatus.NORMALIZED,
            BeatStatus.AWAITING_REVIEW,
        }
        chunk_row = conn.execute(
            "SELECT status FROM chunks WHERE id = ?", (chunk["id"],)
        ).fetchone()
        assert chunk_row["status"] == ChunkStatus.AWAITING_REVIEW
    finally:
        conn.close()


def test_lexicon_transforms_priority() -> None:
    class Rule:
        def __getitem__(self, key: str):
            return {
                "grapheme": "US",
                "spoken_form": "United States",
                "ipa": None,
            }[key]

    text = "The US army arrived."
    tx = find_lexicon_transforms(text, [Rule()])  # type: ignore[list-item]
    assert tx[0].replacement == "United States"
    # Lexicon reserves the span so ambiguous abbrev finder should skip if reserved.
    reserved = [(tx[0].start, tx[0].end)]
    amb = [
        s
        for s in find_ambiguous_abbrev_spans(text)
        if not (s["start"] < reserved[0][1] and s["end"] > reserved[0][0])
    ]
    assert amb == []


def test_merge_transforms_priority() -> None:
    from smartnarrator.normalize.rules import Transform

    locked = [
        Transform("lexicon", 0, 4, "read", "red", source="lexicon"),
    ]
    rules = [
        Transform("number", 0, 4, "read", "reed", source="rule"),
        Transform("number", 5, 7, "10", "ten", source="rule"),
    ]
    merged = merge_transforms(locked, rules)
    assert len(merged) == 2
    assert merged[0].replacement == "red"
    assert merged[1].replacement == "ten"
