"""Deterministic preparse spans, fast-path tagging, coalescing, director wiring."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from smartnarrator.analysis.coalesce import BeatDraft, coalesce, trim_locked
from smartnarrator.analysis.preparse import (
    HIGH,
    LOW,
    MEDIUM,
    NARRATION,
    QUOTE,
    parse_view,
    preparse_chapter,
    split_paragraphs,
    tag_spans,
)
from smartnarrator.analysis.sanitize import reject_unknown_refs
from smartnarrator.config import AppConfig, LlmConfig, load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.llm.client import LlmResponse, ScriptedLlmClient
from smartnarrator.pipeline.runner import run_job

ALIASES = {"marcus": "marcus", "sarah": "sarah"}


def _parse(text: str, **kw):
    spans = preparse_chapter(text, chapter_index=0, **kw)
    return spans, {s.span_id: s for s in spans}


def _slices(text: str, spans, kind: str) -> list[str]:
    return [text[s.start_offset : s.end_offset] for s in spans if s.kind == kind]


def _assert_covers(text: str, spans) -> None:
    covered = [False] * len(text)
    prev_end = -1
    for s in spans:
        assert s.start_offset >= prev_end, "spans overlap or are out of order"
        prev_end = s.end_offset
        for i in range(s.start_offset, s.end_offset):
            covered[i] = True
    missing = [text[i] for i, c in enumerate(covered) if not c and not text[i].isspace()]
    assert missing == []


def _speakers(text: str, aliases=ALIASES, **kw):
    spans, by_id = _parse(text)
    result = tag_spans(text, spans, alias_index=aliases, **kw)
    return spans, result


# ---------------------------------------------------------------- quotes


def test_parse_view_preserves_length_and_normalizes() -> None:
    text = "“Hi”—‘there’\nnow"
    view = parse_view(text)
    assert len(view) == len(text)
    assert view == "\"Hi\"-'there' now"


def test_smart_and_straight_quotes_exact_offsets() -> None:
    text = (
        "“Hello,” Marcus said. \"Goodbye.\"\n\n"
        "She paused. \"I'm glad we agree.” Her tone was serious.\n"
    )
    spans, _ = _parse(text)
    assert _slices(text, spans, QUOTE) == ["“Hello,”", '"Goodbye."', "\"I'm glad we agree.”"]
    assert _slices(text, spans, NARRATION) == [
        "Marcus said.",
        "She paused.",
        "Her tone was serious.",
    ]
    _assert_covers(text, spans)
    assert [s.span_id for s in spans[:3]] == ["ch0_p0_s0", "ch0_p0_s1", "ch0_p0_s2"]
    assert spans[3].span_id == "ch0_p1_s0"


def test_apostrophes_are_not_quotes_and_punctuation_folds() -> None:
    text = "“Don’t,” he said. “It’s O’Brien’s.” .\n"
    spans, _ = _parse(text)
    assert _slices(text, spans, QUOTE) == ["“Don’t,”", "“It’s O’Brien’s.” ."]
    _assert_covers(text, spans)


def test_single_quote_mode_when_no_double_quotes() -> None:
    text = "‘Stop,’ said Marcus. ‘We can’t go.’\n"
    spans, _ = _parse(text)
    assert _slices(text, spans, QUOTE) == ["‘Stop,’", "‘We can’t go.’"]


def test_line_wraps_stay_inside_paragraph() -> None:
    text = "“Wait for\nme,” Marcus\nsaid.\n\nNext paragraph.\n"
    spans, result = _speakers(text)
    assert [s.para_index for s in spans] == [0, 0, 1]
    quote = spans[0]
    assert text[quote.start_offset : quote.end_offset] == "“Wait for\nme,”"
    assert result.attributions[quote.span_id].speaker_key == "marcus"
    assert result.attributions[quote.span_id].confidence == HIGH


# ---------------------------------------------------------------- multi-paragraph


def test_multi_paragraph_quote_continues_and_inherits_speaker() -> None:
    text = (
        "Marcus said, “This is the first part of a long speech.\n\n"
        "“And this part continues it.”\n\n"
        "“Another line,” Sarah said.\n"
    )
    spans, result = _speakers(text)
    quotes = [s for s in spans if s.kind == QUOTE]
    assert [q.continues_from_prev for q in quotes] == [False, True, False]
    a = result.attributions
    assert a[quotes[0].span_id].speaker_key == "marcus"
    assert a[quotes[1].span_id].speaker_key == "marcus"
    assert a[quotes[1].span_id].evidence == "continuation"
    assert a[quotes[1].span_id].confidence == HIGH
    assert a[quotes[2].span_id].speaker_key == "sarah"


def test_unclosed_quote_without_continuation_resets() -> None:
    text = "“Unclosed line\n\nNarration follows.\n"
    spans, _ = _parse(text)
    assert spans[0].kind == QUOTE and spans[1].kind == NARRATION
    assert spans[1].continues_from_prev is False


# ---------------------------------------------------------------- explicit tags


def test_explicit_tags_all_forms() -> None:
    text = (
        "“Go,” Marcus said.\n\n"
        "“Why?” asked Sarah.\n\n"
        "“Fine,” muttered he.\n\n"
        "Sarah said, “Then leave.”\n\n"
        "“Well,” Marcus said, “maybe not.”\n"
    )
    spans, result = _speakers(text)
    q = [result.attributions[s.span_id] for s in spans if s.kind == QUOTE]
    assert [x.speaker_key for x in q[:2]] == ["marcus", "sarah"]
    assert q[0].confidence == q[1].confidence == HIGH
    assert q[2].speaker_key is None or q[2].confidence != HIGH
    assert q[2].evidence.startswith("tag:pronoun") or q[2].evidence == "ping_pong"
    assert q[3].speaker_key == "sarah" and q[3].evidence.endswith(":before")
    assert q[4].speaker_key == "marcus" and q[5].speaker_key == "marcus"
    assert q[5].confidence == HIGH


def test_tag_after_question_belongs_to_next_quote_when_comma_leads() -> None:
    text = "“Hi.” Sarah asked, “What now?”\n"
    spans, result = _speakers(text)
    quotes = [s for s in spans if s.kind == QUOTE]
    a = result.attributions
    assert a[quotes[1].span_id].speaker_key == "sarah"
    assert a[quotes[0].span_id].speaker_key == "sarah"
    assert a[quotes[0].span_id].confidence == MEDIUM  # same-paragraph inheritance


def test_new_names_are_medium_and_pronoun_alias_is_medium() -> None:
    text = "“Hi,” said Tom.\n\n“Hello,” he replied.\n"
    spans, result = _speakers(text, aliases={"he": "marcus"})
    q = [result.attributions[s.span_id] for s in spans if s.kind == QUOTE]
    assert result.new_characters == {"tom": "Tom"}
    # Unregistered names are only candidates until the director confirms them.
    assert (q[0].speaker_key, q[0].confidence) == ("tom", MEDIUM)
    assert q[0].evidence.startswith("tag:new_name")
    assert (q[1].speaker_key, q[1].confidence) == ("marcus", MEDIUM)


def test_first_person_tag_uses_first_person_key() -> None:
    text = "“Alright,” I say. “We’ll do it.”\n"
    spans, result = _speakers(text, first_person_key="jenny")
    q = [result.attributions[s.span_id] for s in spans if s.kind == QUOTE]
    assert [x.speaker_key for x in q] == ["jenny", "jenny"]
    assert q[0].confidence == HIGH


def test_sentence_start_words_are_not_names() -> None:
    text = "“Run!” Then said nothing.\n"
    spans, result = _speakers(text)
    assert result.new_characters == {}


# ---------------------------------------------------------------- action beats


def test_same_paragraph_action_beat_and_candidate_speaker() -> None:
    text = (
        "Marcus frowned at the map. “Fine.”\n\n"
        "Sarah glared at him. “Fine,” Marcus said.\n"
    )
    spans, result = _speakers(text)
    a = result.attributions
    p0 = [s for s in spans if s.para_index == 0]
    narr0, quote0 = p0[0], p0[1]
    assert a[quote0.span_id].speaker_key == "marcus"
    assert a[quote0.span_id].confidence == MEDIUM
    assert a[quote0.span_id].evidence == "action_beat"
    assert a[narr0.span_id].speaker_key == "narrator"
    assert a[narr0.span_id].candidate_speaker == "marcus"

    p1 = [s for s in spans if s.para_index == 1]
    narr1 = next(s for s in p1 if s.kind == NARRATION and "glared" in text[s.start_offset : s.end_offset])
    assert a[narr1.span_id].candidate_speaker is None  # subject is Sarah, not the speaker


# ---------------------------------------------------------------- ping-pong + scenes


PING = (
    "“Where were you?” Marcus asked.\n\n"
    "“Out,” Sarah said.\n\n"
    "“Out where?”\n\n"
    "“Just out.”\n\n"
)


def test_ping_pong_alternation_is_medium() -> None:
    text = PING
    spans, result = _speakers(text)
    q = [result.attributions[s.span_id] for s in spans if s.kind == QUOTE]
    assert [x.speaker_key for x in q] == ["marcus", "sarah", "marcus", "sarah"]
    assert [x.confidence for x in q] == [HIGH, HIGH, MEDIUM, MEDIUM]
    assert q[2].evidence == "ping_pong"


def test_scene_break_resets_alternation_and_ids() -> None:
    text = PING + "***\n\n“Who is there?”\n"
    spans, result = _speakers(text)
    last = spans[-1]
    assert last.kind == QUOTE and last.scene_index == 1
    a = result.attributions[last.span_id]
    assert a.speaker_key is None and a.confidence == LOW
    assert "***" not in "".join(text[s.start_offset : s.end_offset] for s in spans)


def test_unattributable_quote_stays_unknown_without_llm() -> None:
    text = "“Who is there?”\n"
    spans, result = _speakers(text)
    a = result.attributions[spans[0].span_id]
    assert (a.speaker_key, a.confidence, a.evidence) == (None, LOW, "untagged")


def test_ingest_flagged_scene_break_offset_resets() -> None:
    body = PING + "“Who is there?”\n"
    flagged = body.index("“Who is there?”")
    spans = preparse_chapter(body, chapter_index=2, scene_break_offsets=[flagged])
    result = tag_spans(body, spans, alias_index=ALIASES)
    last = spans[-1]
    assert last.span_id.startswith("ch2_p4_")
    assert last.scene_index == 1
    assert result.attributions[last.span_id].confidence == LOW


def test_two_narration_paragraphs_break_ping_pong() -> None:
    text = PING.split("“Out where?”")[0] + "He left.\n\nTime passed.\n\n“Out where?”\n"
    spans, result = _speakers(text)
    last = result.attributions[spans[-1].span_id]
    assert last.speaker_key is None


def test_paragraph_splitting_without_blank_lines() -> None:
    text = "Line one.\nLine two.\n“Quote,” Marcus said.\n"
    paras = split_paragraphs(text)
    assert len(paras) == 3


# ---------------------------------------------------------------- coalesce


def _draft(sid, kind, spk, s, e, para, scene=0, mood="neutral", cont=False):
    return BeatDraft(
        span_ids=(sid,),
        beat_type=kind,
        speaker_key=spk,
        start=s,
        end=e,
        para_index=para,
        scene_index=scene,
        continues_from_prev=cont,
        tenor_mood_tone=mood,
        delivery_notes={"pace": "moderate"},
    )


def test_coalesce_rules() -> None:
    drafts = [
        _draft("a", "dialogue", "marcus", 0, 5, 0),
        _draft("b", "dialogue", "marcus", 6, 10, 0),
        _draft("c", "dialogue", "marcus", 11, 15, 1, cont=True),
        _draft("d", "dialogue", "marcus", 16, 20, 2),  # new paragraph, not continued
        _draft("e", "dialogue", "marcus", 21, 25, 2, mood="angry"),
        _draft("f", "dialogue", "sarah", 26, 30, 2, mood="angry"),
        _draft("g", "dialogue", "sarah", 31, 35, 2, scene=1, mood="angry"),
    ]
    out = coalesce(drafts)
    assert [b.span_ids for b in out] == [("a", "b", "c"), ("d",), ("e",), ("f",), ("g",)]
    locked = coalesce(drafts, locked=[(5, 6)])
    assert locked[0].span_ids == ("a",)


def test_trim_locked_keeps_outside_pieces() -> None:
    text = "Hello there. Locked part. Tail end."
    d = _draft("a", "narration", "narrator", 0, len(text), 0)
    lock = (text.index("Locked"), text.index("Tail"))
    out = trim_locked([d], [lock], text)
    assert [text[b.start : b.end] for b in out] == ["Hello there.", "Tail end."]


# ---------------------------------------------------------------- sanitize


def test_reject_unknown_refs() -> None:
    errs = reject_unknown_refs(
        {
            "resolutions": [
                {"span_id": "ch0_p1_s0", "speaker_id": "ghost"},
                {"span_id": "ch9_p9_s9", "speaker_id": "marcus"},
            ],
            "moods": [{"span_id": "nope"}],
        },
        target_ids={"ch0_p1_s0", "ch0_p2_s0"},
        mood_ids={"ch0_p0_s0"},
        cast_ids={"marcus", "narrator", "unknown"},
    )
    joined = " | ".join(errs)
    assert "unknown speaker_id 'ghost'" in joined
    assert "unknown span_id 'ch9_p9_s9'" in joined
    assert "missing span_id(s) ['ch0_p2_s0']" in joined
    assert "moods[0]: unknown span_id 'nope'" in joined


# ---------------------------------------------------------------- runner integration


def _cfg(**pipeline_overrides) -> AppConfig:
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
        pipeline=replace(
            base.pipeline,
            analysis_mode="preparse",
            llm_mood_tagging=False,
            use_spacy=False,
            **pipeline_overrides,
        ),
        paths=base.paths,
    )


STORY = (
    "Chapter 1\n\n"
    "Mara waited by the door.\n\n"
    "“Hello,” said Mara.\n\n"
    "“You’re late,” Jonas said.\n\n"
    "The clock ticked. Nobody moved. “Sorry.”\n"
)


def _ingest(tmp_path: Path, cfg: AppConfig, text: str = STORY) -> tuple[str, Path, str]:
    src = tmp_path / "story.txt"
    src.write_text(text, encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    return summary["job_id"], work, source


def _director_reply(client: ScriptedLlmClient, speaker: str) -> None:
    client.push(
        json.dumps(
            {
                "resolutions": [
                    {
                        "span_id": "__TARGET__",
                        "speaker_id": speaker,
                        "confidence": "medium",
                        "evidence": "answers Jonas",
                        "mood": "sheepish",
                        "pace": "slow",
                        "intensity": "low",
                        "whisper": False,
                        "shout": False,
                        "hesitation": True,
                    }
                ],
                "moods": [],
            }
        )
    )


class _ConfirmingDirector(ScriptedLlmClient):
    """Director that confirms tagged candidates and gives untagged targets ``fallback``."""

    def __init__(self, fallback: str) -> None:
        super().__init__()
        self.fallback = fallback

    def chat(self, *, messages, response_format=None):
        req = json.loads(messages[1]["content"])
        self.calls.append(messages)
        resolutions = [
            {
                "span_id": t["span_id"],
                "speaker_id": t.get("candidate") or self.fallback,
                "confidence": "medium",
                "evidence": "confirmed" if t.get("candidate") else "answers Jonas",
                "mood": "neutral" if t.get("candidate") else "sheepish",
                "pace": "moderate" if t.get("candidate") else "slow",
                "intensity": "medium" if t.get("candidate") else "low",
                "whisper": False,
                "shout": False,
                "hesitation": not t.get("candidate"),
            }
            for t in req["targets"]
        ]
        return LlmResponse(content=json.dumps({"resolutions": resolutions, "moods": []}), raw={})


class _TargetFillingClient(ScriptedLlmClient):
    """Fills ``__TARGET__`` with the single target span id from the request."""

    def chat(self, *, messages, response_format=None):
        user = messages[1]["content"]
        req = json.loads(user)
        resp = super().chat(messages=messages, response_format=response_format)
        if req["targets"]:
            content = resp.content.replace("__TARGET__", req["targets"][0]["span_id"])
            return type(resp)(content=content, raw=resp.raw)
        return resp


def _beats(work: Path, job_id: str):
    conn = connect(repos.job_db_path(work, job_id))
    try:
        rows = conn.execute(
            "SELECT * FROM audio_beats WHERE job_id = ? ORDER BY start_offset", (job_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def test_runner_preparse_new_names_confirmed_in_one_director_call(tmp_path: Path) -> None:
    cfg = _cfg()
    job_id, work, source = _ingest(tmp_path, cfg)
    client = _ConfirmingDirector("mara")
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 0
    assert result["status"] == "awaiting_review"
    assert len(client.calls) == 1  # one batched director call per chunk
    sent = json.loads(client.calls[0][1]["content"])
    # First-seen names (Mara, Jonas) are medium candidates, plus the untagged “Sorry.”
    assert len(sent["targets"]) == 3
    assert {t.get("hint", "").split(":after")[0] for t in sent["targets"]} >= {"tag:new_name"}
    assert {c["id"] for c in sent["cast"]} >= {"mara", "jonas", "narrator", "unknown"}

    beats = _beats(work, job_id)
    for b in beats:
        assert source[b["start_offset"] : b["end_offset"]] == b["raw_text"]
    by_text = {b["raw_text"]: b for b in beats}
    assert by_text["“Hello,”"]["speaker_label"] == "mara"
    assert by_text["“You’re late,”"]["speaker_label"] == "jonas"
    sorry = by_text["“Sorry.”"]
    assert sorry["speaker_label"] == "mara"
    assert sorry["tenor_mood_tone"] == "sheepish"
    assert json.loads(sorry["delivery_notes"])["hesitation"] is True
    assert [b["beat_order"] for b in beats if b["chunk_id"] == sorry["chunk_id"]] == list(
        range(sum(1 for b in beats if b["chunk_id"] == sorry["chunk_id"]))
    )

    conn = connect(repos.job_db_path(work, job_id))
    try:
        keys = {r["entity_key"] for r in conn.execute("SELECT entity_key FROM characters")}
        assert {"mara", "jonas"} <= keys
    finally:
        conn.close()


def test_runner_director_rejects_unknown_ids_then_falls_back(tmp_path: Path) -> None:
    """Without director confirmation, first-seen names never become characters."""
    cfg = _cfg()
    job_id, work, _source = _ingest(tmp_path, cfg)
    client = _TargetFillingClient()
    for _ in range(cfg.llm.max_retries):
        _director_reply(client, "ghost")  # not in cast -> rejected, never patched
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 0
    beats = {b["raw_text"]: b for b in _beats(work, job_id)}
    # The rejected reply is not patched; unconfirmed new names fall back to unknown.
    assert beats["“Hello,”"]["speaker_label"] == "unknown"
    assert beats["“You’re late,”"]["speaker_label"] == "unknown"
    assert beats["“Sorry.”"]["speaker_label"] == "unknown"
    conn = connect(repos.job_db_path(work, job_id))
    try:
        keys = {r["entity_key"] for r in conn.execute("SELECT entity_key FROM characters")}
        assert not {"mara", "jonas"} & keys
        call = conn.execute(
            "SELECT status, error FROM llm_calls WHERE stage = 'pass2' ORDER BY created_at DESC"
        ).fetchone()
        assert call["status"] == "error"
        assert call["error"].startswith("director_fallback") and "'ghost'" in call["error"]
    finally:
        conn.close()


def test_runner_director_failure_fails_chunk_without_fallback(tmp_path: Path) -> None:
    cfg = _cfg(director_fallback=False)
    job_id, work, _source = _ingest(tmp_path, cfg)
    client = _TargetFillingClient()
    for _ in range(cfg.llm.max_retries):
        client.push("not json")
    result = run_job(job_id, config=cfg, work_dir=work, client=client)
    assert result["failed"] == 1


def test_runner_preparse_respects_locked_beats_on_rerun(tmp_path: Path) -> None:
    cfg = _cfg()
    job_id, work, _source = _ingest(tmp_path, cfg)
    client = _TargetFillingClient()
    _director_reply(client, "mara")
    run_job(job_id, config=cfg, work_dir=work, client=client)

    conn = connect(repos.job_db_path(work, job_id))
    hello = conn.execute(
        "SELECT * FROM audio_beats WHERE raw_text = ?", ("“Hello,”",)
    ).fetchone()
    conn.execute(
        "UPDATE audio_beats SET is_user_locked = 1, tenor_mood_tone = 'locked_mood', "
        "speaker_label = 'jonas' WHERE id = ?",
        (hello["id"],),
    )
    conn.execute("UPDATE chunks SET status = 'PENDING' WHERE job_id = ?", (job_id,))
    conn.close()

    client2 = _TargetFillingClient()
    _director_reply(client2, "mara")
    run_job(job_id, config=cfg, work_dir=work, client=client2)

    beats = _beats(work, job_id)
    locked = [b for b in beats if b["is_user_locked"]]
    assert len(locked) == 1 and locked[0]["id"] == hello["id"]
    assert locked[0]["tenor_mood_tone"] == "locked_mood"
    assert locked[0]["speaker_label"] == "jonas"
    overlapping = [
        b
        for b in beats
        if b["id"] != hello["id"]
        and b["start_offset"] < hello["end_offset"]
        and hello["start_offset"] < b["end_offset"]
    ]
    assert overlapping == []
