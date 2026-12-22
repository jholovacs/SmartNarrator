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


# ---------------------------------------------------------------- director stage

DIRECTOR_STORY = (
    "Chapter 1\n\n"
    "Mara waited by the door.\n\n"
    "\u201cHello,\u201d said Mara.\n\n"
    "\u201cYou\u2019re late,\u201d Jonas said.\n\n"
    "The clock ticked. Nobody moved. \u201cSorry.\u201d\n"
)


def _director_cfg(**pipeline_overrides) -> AppConfig:
    base = _cfg()
    return replace(
        base,
        pipeline=replace(
            base.pipeline,
            analysis_mode="preparse",
            llm_mood_tagging=False,
            use_spacy=False,
            **pipeline_overrides,
        ),
    )


def _ingest_story(tmp_path: Path, cfg: AppConfig) -> tuple[str, Path]:
    src = tmp_path / "story.txt"
    src.write_text(DIRECTOR_STORY, encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    return summary["job_id"], work


class _ConfirmAllDirector(ScriptedLlmClient):
    """Resolves every target to its candidate (or ``fallback``) with neutral delivery."""

    def __init__(self, fallback: str = "mara") -> None:
        super().__init__()
        self.fallback = fallback

    def chat(self, *, messages, response_format=None):  # type: ignore[override]
        from smartnarrator.llm.client import LlmResponse

        self.calls.append(messages)
        req = json.loads(messages[1]["content"])
        resolutions = [
            {
                "span_id": t["span_id"],
                "speaker_id": t.get("candidate") or self.fallback,
                "confidence": "medium",
                "evidence": "test",
                "mood": "neutral",
                **_delivery(),
            }
            for t in req["targets"]
        ]
        return LlmResponse(json.dumps({"resolutions": resolutions, "moods": []}), raw={})


def test_director_model_override_is_forwarded(tmp_path: Path) -> None:
    from smartnarrator.analysis.pass2 import director_client
    from smartnarrator.llm.client import HttpLlmClient

    abliterated = "huihui_ai/qwen3-abliterated:14b"
    cfg = _director_cfg(director_model=abliterated)
    job_id, work = _ingest_story(tmp_path, cfg)
    client = _ConfirmAllDirector()
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 0
    assert len(client.calls) == 1
    assert client.overrides == [{"model_name": abliterated, "temperature": 0.0}]

    # The real HTTP client swaps only the model/temperature for the director pass.
    http = HttpLlmClient(replace(cfg.llm, temperature=0.1))
    directed = director_client(http, cfg)
    assert (directed.model_name, directed.temperature) == (abliterated, 0.0)
    assert directed.config is http.config
    assert (http.model_name, http.temperature) == ("scripted", 0.1)
    default = director_client(http, _director_cfg())
    assert (default.model_name, default.temperature) == ("scripted", 0.0)


def test_director_refusal_falls_back_and_logs_event(tmp_path: Path) -> None:
    from smartnarrator.analysis.director_report import director_report

    cfg = _director_cfg()
    job_id, work = _ingest_story(tmp_path, cfg)
    client = ScriptedLlmClient()
    for _ in range(cfg.llm.max_retries):
        client.push("I'm sorry, but I can't help with content depicting violence.")
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 0
    assert result["status"] == "awaiting_review"

    conn = connect(repos.job_db_path(work, job_id))
    try:
        chunk = conn.execute("SELECT id, status FROM chunks WHERE job_id = ?", (job_id,)).fetchone()
        assert chunk["status"] == "PASS2_DONE"
        events = [
            json.loads(r["detail"])
            for r in conn.execute(
                "SELECT detail FROM stage_events WHERE job_id = ? AND detail LIKE ?",
                (job_id, "%director_fallback%"),
            )
        ]
        assert len(events) == 1
        ev = events[0]
        assert ev["level"] == "warning"
        assert (ev["chunk_id"], ev["reason"]) == (chunk["id"], "refusal")
        assert ev["target_count"] == 3

        dialogue = conn.execute(
            "SELECT speaker_label, tenor_mood_tone, delivery_notes FROM audio_beats "
            "WHERE job_id = ? AND beat_type = 'dialogue'",
            (job_id,),
        ).fetchall()
        assert dialogue
        for b in dialogue:
            assert b["speaker_label"] == "unknown"  # unconfirmed names are never created
            assert b["tenor_mood_tone"] == "neutral"
            assert json.loads(b["delivery_notes"]) == _delivery()

        report = director_report(conn, job_id)
    finally:
        conn.close()

    jsonl = [
        json.loads(line)
        for line in (work / job_id / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    logged = [r["detail"] for r in jsonl if r["detail"].get("event") == "director_fallback"]
    assert logged and logged[0]["reason"] == "refusal" and logged[0]["target_count"] == 3

    assert report["fallback_count"] == 1
    assert report["fallbacks"][0]["reason"] == "refusal"
    assert report["fallbacks"][0]["chunk_id"] == chunk["id"]


def test_director_non_json_is_schema_error_fallback(tmp_path: Path) -> None:
    cfg = _director_cfg()
    job_id, work = _ingest_story(tmp_path, cfg)
    client = ScriptedLlmClient()
    for _ in range(cfg.llm.max_retries):
        client.push('{"resolutions": [')
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 0
    conn = connect(repos.job_db_path(work, job_id))
    try:
        detail = json.loads(
            conn.execute(
                "SELECT detail FROM stage_events WHERE job_id = ? AND detail LIKE ?",
                (job_id, "%director_fallback%"),
            ).fetchone()["detail"]
        )
        assert detail["reason"] == "schema_error"
    finally:
        conn.close()


def test_classify_director_failure_reasons() -> None:
    from smartnarrator.analysis.attribution import classify_director_failure as classify

    cast = {"mara", "jonas", "narrator", "unknown"}
    assert classify(["no JSON object found in model output"], "I cannot assist with that.") == "refusal"
    assert classify(["transport/error: timed out"], None) == "timeout"
    assert classify(["transport/error: LLM HTTP 500"], None) == "transport"
    assert classify(["resolutions[0]: unknown span_id 'x'"], "{}") == "unknown_ref"
    enum_err = "'ghost' is not one of ['jonas', 'mara', 'narrator', 'unknown']"
    assert classify([enum_err], "{}", id_sets=({"s1"}, cast)) == "unknown_ref"
    pace_err = "'normal' is not one of ['slow', 'moderate', 'fast']"
    assert classify([pace_err], "{}", id_sets=({"s1"}, cast)) == "schema_error"


def test_assemble_payload_passes_resolutions_and_moods_through() -> None:
    from smartnarrator.analysis.attribution import assemble_payload
    from smartnarrator.analysis.preparse import NARRATION, QUOTE

    text = "Mara sighed. \u201cFine.\u201d\n\n\u201cNo,\u201d Jonas said.\n"
    q1 = text.index("\u201cFine")
    q1_end = q1 + len("\u201cFine.\u201d")
    q2 = text.index("\u201cNo")
    q2_end = q2 + len("\u201cNo,\u201d")
    tag_start = q2_end + 1

    def span(sid, kind, start, end, para, speaker, conf, evidence=""):
        return {
            "span_id": sid, "kind": kind, "start": start, "end": end, "para": para,
            "scene": 0, "cont": False, "speaker": speaker, "confidence": conf,
            "evidence": evidence, "candidate": None, "tag": None,
        }

    artifact = {
        "chunk_start": 0,
        "pov": "third_limited",
        "first_person_key": None,
        "new_characters": [],
        "spans": [
            span("s0", NARRATION, 0, q1 - 1, 0, "narrator", "high", "narration"),
            span("s1", QUOTE, q1, q1_end, 0, "mara", "medium", "action_beat"),
            span("s2", QUOTE, q2, q2_end, 1, "jonas", "high", "tag:alias"),
            span("s3", NARRATION, tag_start, len(text) - 1, 1, "narrator", "high", "narration"),
        ],
    }
    resolution = {
        "span_id": "s1", "speaker_id": "jonas", "confidence": "high",
        "evidence": "answers the question", "mood": "resigned", "pace": "slow",
        "intensity": "low", "whisper": True, "shout": False, "hesitation": True,
    }
    mood = {
        "span_id": "s2", "mood": "defiant", "pace": "fast", "intensity": "high",
        "whisper": False, "shout": True, "hesitation": False,
    }
    data = assemble_payload(
        artifact, chunk_text=text, resolutions={"s1": resolution}, moods={"s2": mood},
        locked_ranges=[],
    )
    by_span = {b["span_ids"][0]: b for b in data["beats"] if len(b["span_ids"]) == 1}
    fields = ("pace", "intensity", "whisper", "shout", "hesitation")

    b1 = by_span["s1"]
    assert (b1["beat_type"], b1["speaker_key"], b1["tenor_mood_tone"]) == (
        "dialogue", "jonas", "resigned",
    )
    assert b1["delivery_notes"] == {k: resolution[k] for k in fields}
    assert data["spans"]["s1"] == {
        "speaker": "jonas", "confidence": "high", "evidence": "llm:answers the question",
        "candidate": None,
    }

    b2 = by_span["s2"]
    assert (b2["speaker_key"], b2["tenor_mood_tone"]) == ("jonas", "defiant")
    assert b2["delivery_notes"] == {k: mood[k] for k in fields}
    assert data["spans"]["s2"]["confidence"] == "high"

    assert by_span["s0"]["speaker_key"] == "narrator"
    assert by_span["s0"]["tenor_mood_tone"] == "neutral"
