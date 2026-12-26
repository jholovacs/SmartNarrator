"""Tests for AI voice casting (evidence -> acoustic spec) and VoiceDesign seed forging."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

import pytest

from smartnarrator.audio.ffmpeg_util import find_ffmpeg
from smartnarrator.audio.wavutil import write_tone_wav
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.config import LlmConfig
from smartnarrator.llm.client import HttpLlmClient, LlmResponse, ScriptedLlmClient
from smartnarrator.llm.schema_call import validate_against_schema
from smartnarrator.proof.service import list_cast, list_voice_library
from smartnarrator.voices.casting import (
    CASTING_FILENAME,
    CASTING_MAX_ATTEMPTS,
    CastingError,
    casting_schema,
    casting_system_prompt,
    collect_all_evidence,
    compile_acoustic_spec,
    list_cast_slots,
    sanitize_spec,
    select_representative_lines,
    spec_guard,
)
from smartnarrator.voices.forge import (
    DesignRequest,
    DesignResult,
    free_take_paths,
    norm_clip_path,
    promote_first_take,
)
from smartnarrator.voices.service import cast_voices
from smartnarrator.voices.spec_validator import validate_voice_casting_spec

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG = _REPO_ROOT / "config.example.yaml"


def _cfg() -> AppConfig:
    return load_config(_CONFIG)


LINES = {
    "n_arrive": "The hallway was empty when Sylvester arrived at the office.",
    "s_late": "You are late again, and I do not tolerate lateness in my office, Jenny.",
    "n_growl": "Sylvester growled the words in a low, rumbling voice that carried down the hall.",
    "j_coffee": "I had to stop for coffee on the way in, is that a crime now?",
    "n_laugh": "Jenny laughed, her voice bright and quick.",
    "s_sit": "Sit down. We have a great deal of ground to cover before the board meets.",
    "n_rain": "Outside, the rain kept falling on the empty street below the window.",
}


def _seed_cast_job(tmp_path: Path) -> tuple[str, Path, Path]:
    """
    Job with three cast slots:
      - narrator  "Jenny (narration)"  is_narrator=1, assigned flat clip
      - sylvester "Sylvester"          dialogue, no voice assigned, alias "Sly"
      - jenny     "Jenny (dialogue)"   dialogue, no voice assigned but an existing
                                        voices/jenny_dialogue/neutral.wav on disk
    """
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    write_tone_wav(voices_dir / "narr_flat.wav", duration_ms=300, freq_hz=220.0, sampwidth=2)
    (voices_dir / "jenny_dialogue").mkdir()
    write_tone_wav(
        voices_dir / "jenny_dialogue" / "neutral.wav", duration_ms=300, freq_hz=330.0, sampwidth=2
    )

    manuscript = tmp_path / "scene.txt"
    manuscript.write_text("Chapter 1\n\n" + "\n\n".join(LINES.values()) + "\n", encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(manuscript, config=_cfg(), work_dir=work)
    job_id = summary["job_id"]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")

    conn = connect(summary["db_path"])
    migrate_db(conn)
    chunk = repos.list_chunks(conn, job_id)[0]
    conn.execute(
        "UPDATE characters SET canonical_name = 'Jenny (narration)', gender = 'female', "
        "is_user_locked = 1 WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    )
    narr_id = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'", (job_id,)
    ).fetchone()["id"]
    syl_id, jen_id = new_id(), new_id()
    conn.execute(
        """
        INSERT INTO characters (
            id, job_id, entity_key, canonical_name, gender, age_bracket, accent,
            vocal_traits, is_narrator, speaks_audible_dialogue, is_user_locked
        ) VALUES (?, ?, 'sylvester', 'Sylvester', 'male', 'adult', 'low, rumbling voice',
                  '["authoritative", "calculating"]', 0, 1, 1)
        """,
        (syl_id, job_id),
    )
    conn.execute(
        """
        INSERT INTO characters (
            id, job_id, entity_key, canonical_name, gender, age_bracket,
            vocal_traits, is_narrator, speaks_audible_dialogue, is_user_locked
        ) VALUES (?, ?, 'jenny', 'Jenny (dialogue)', 'female', 'adult',
                  '["bright", "warm"]', 0, 1, 0)
        """,
        (jen_id, job_id),
    )
    conn.execute(
        "INSERT INTO character_aliases (id, job_id, character_id, alias, alias_normalized, kind) "
        "VALUES (?, ?, ?, 'Sly', 'sly', 'nickname')",
        (new_id(), job_id, syl_id),
    )
    vp = new_id()
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, reference_audio_path, speed, pitch,
            emotion_baseline, engine_params, version, is_user_locked
        ) VALUES (?, 'Narration', 'indextts2', ?, 1.0, 0.0, 'calm', '{}', 1, 1)
        """,
        (vp, str((voices_dir / "narr_flat.wav").resolve())),
    )
    conn.execute(
        "INSERT INTO voice_assignments (id, job_id, character_id, voice_profile_id, is_user_locked) "
        "VALUES (?, ?, ?, ?, 1)",
        (new_id(), job_id, narr_id, vp),
    )

    speakers = {"n": (narr_id, "narrator"), "s": (syl_id, "sylvester"), "j": (jen_id, "jenny")}
    moods = {
        "n_arrive": ("calm", {}),
        "s_late": ("irritated", {"intensity": "high"}),
        "n_growl": ("tense", {}),
        "j_coffee": ("wry", {"intensity": "medium"}),
        "n_laugh": ("light", {}),
        "s_sit": ("irritated", {"pace": "slow"}),
        "n_rain": ("calm", {}),
    }
    for order, (key, text) in enumerate(LINES.items()):
        spk_id, label = speakers[key[0]]
        btype = "narration" if key.startswith("n_") else "dialogue"
        start = source.index(text)
        mood, notes = moods[key]
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, delivery_notes, tenor_mood_tone, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPROVED')
            """,
            (
                new_id(),
                job_id,
                chunk["chapter_id"],
                chunk["id"],
                order,
                btype,
                spk_id,
                label,
                start,
                start + len(text),
                text,
                text,
                json.dumps(notes),
                mood,
            ),
        )
    conn.commit()
    conn.close()
    return job_id, work, voices_dir


def _open(work: Path, job_id: str):
    conn = connect(repos.job_db_path(work, job_id))
    migrate_db(conn)
    return conn


def _good_spec(slot_type: str, **overrides: str) -> dict:
    spec = {
        "slot_type": slot_type,
        "age_gender": "male, mid-50s",
        "pitch_timbre": "low pitch, slightly gravelly and dry",
        "accent_diction": "general American English, crisp diction",
        "pace_cadence": "slow, measured pace with brief pauses",
        "emotional_baseline": "firm and controlled",
        "voice_design_prompt": (
            "A man in his mid-50s with a low, slightly gravelly voice, general American "
            "accent, crisp diction, and a slow, measured pace."
        ),
        "sample_line": (
            "We have a great deal of ground to cover before the board meets this afternoon. "
            "Why are you still standing there?"
        ),
        "rationale": "Low rumbling voice and growled lines suggest a low gravelly register.",
    }
    spec.update(overrides)
    return spec


# ---------------------------------------------------------------------------
# Step 1: evidence
# ---------------------------------------------------------------------------


def test_cast_slots_keep_narration_and_dialogue_separate(tmp_path: Path) -> None:
    job_id, work, _voices = _seed_cast_job(tmp_path)
    conn = _open(work, job_id)
    try:
        slots = {s.slot_slug: s for s in list_cast_slots(conn, job_id)}
    finally:
        conn.close()
    assert set(slots) == {"jenny_narration", "jenny_dialogue", "sylvester"}
    assert slots["jenny_narration"].slot_type == "narration"
    assert slots["jenny_dialogue"].slot_type == "dialogue"
    assert slots["sylvester"].aliases == ["Sly"]
    assert slots["jenny_narration"].has_assigned_clip
    assert not slots["sylvester"].has_assigned_clip
    assert slots["jenny_dialogue"].display_name == "Jenny"


def test_dialogue_evidence_collects_lines_snippets_and_verbs(tmp_path: Path) -> None:
    job_id, work, _voices = _seed_cast_job(tmp_path)
    conn = _open(work, job_id)
    try:
        slots = list_cast_slots(conn, job_id)
        evidence = collect_all_evidence(conn, job_id, slots)
    finally:
        conn.close()

    syl = evidence["sylvester"]
    assert set(syl) == {
        "slot_slug",
        "slot_type",
        "character_name",
        "aliases",
        "known_traits",
        "top_speech_verbs",
        "narration_mentions",
        "sample_dialogue_lines",
    }
    assert syl["slot_slug"] == "sylvester"
    assert syl["slot_type"] == "dialogue"
    assert syl["character_name"] == "Sylvester"
    assert syl["aliases"] == ["Sly"]
    assert syl["sample_dialogue_lines"] == [LINES["s_late"], LINES["s_sit"]]
    assert syl["known_traits"] == {
        "gender": "male",
        "age_bracket": "adult",
        "accent": "low, rumbling voice",
        "vocal_traits": ["authoritative", "calculating"],
        "typical_moods": ["irritated"],
        "delivery_tendencies": {"intensity_high": 1, "pace_slow": 1},
    }
    # Narration that mentions him with voice words is included; plain mentions are not.
    assert LINES["n_growl"] in syl["narration_mentions"]
    assert LINES["n_arrive"] not in syl["narration_mentions"]
    assert syl["top_speech_verbs"] == ["growled"]

    jen = evidence["jenny_dialogue"]
    assert jen["character_name"] == "Jenny"
    assert jen["sample_dialogue_lines"] == [LINES["j_coffee"]]
    assert LINES["n_laugh"] in jen["narration_mentions"]
    assert LINES["n_growl"] not in jen["narration_mentions"]
    assert jen["top_speech_verbs"] == ["laughed"]


def test_narration_evidence_baseline_is_separate_from_dialogue(tmp_path: Path) -> None:
    job_id, work, _voices = _seed_cast_job(tmp_path)
    conn = _open(work, job_id)
    try:
        slots = list_cast_slots(conn, job_id)
        evidence = collect_all_evidence(conn, job_id, slots)
    finally:
        conn.close()

    narr = evidence["jenny_narration"]
    jen = evidence["jenny_dialogue"]
    assert narr["slot_type"] == "narration"
    assert narr["character_name"] == "Jenny"
    # Narrator lines come only from narration beats; none of Jenny's spoken lines leak in.
    assert LINES["j_coffee"] not in narr["sample_dialogue_lines"]
    assert LINES["n_rain"] in narr["sample_dialogue_lines"]
    assert all(
        line not in jen["sample_dialogue_lines"] for line in narr["sample_dialogue_lines"]
    )
    # Moods are per slot: narration tenor never contaminates the dialogue slot.
    assert set(narr["known_traits"]["typical_moods"]) == {"calm", "tense", "light"}
    assert jen["known_traits"]["typical_moods"] == ["wry"]
    # The two Jenny slots are linked so the narrator still sounds like the same person.
    assert (
        narr["known_traits"]["same_person_other_slot"]["canonical_name"] == "Jenny (dialogue)"
    )
    assert (
        jen["known_traits"]["same_person_other_slot"]["canonical_name"] == "Jenny (narration)"
    )


def test_representative_lines_prefer_medium_length_and_spread() -> None:
    short = ["Yes.", "No way.", "Fine then, go."]
    medium = [f"This is medium line number {i} with enough words to count here." for i in range(20)]
    long = ["word " * 60]
    picked = select_representative_lines(short + medium + long, limit=8)
    assert len(picked) == 8
    assert all(p in medium for p in picked)
    assert picked[0] == medium[0] and picked[-1] != medium[7]  # spread across the book


# ---------------------------------------------------------------------------
# Step 2: schema + guard
# ---------------------------------------------------------------------------


def test_spec_schema_validation() -> None:
    schema = casting_schema()
    assert validate_against_schema(_good_spec("dialogue"), schema) == []
    missing = _good_spec("dialogue")
    del missing["voice_design_prompt"]
    assert validate_against_schema(missing, schema)
    extra = {**_good_spec("dialogue"), "personality": "brave"}
    assert validate_against_schema(extra, schema)
    assert validate_against_schema({**_good_spec("dialogue"), "slot_type": "chorus"}, schema)


def _errors(spec: dict, slot_type: str = "dialogue") -> list[str]:
    return validate_voice_casting_spec(spec, slot_type=slot_type).errors


def test_validator_passes_clean_spec() -> None:
    result = validate_voice_casting_spec(_good_spec("dialogue"), slot_type="dialogue")
    assert result.ok
    assert result.errors == []
    narr = _good_spec(
        "narration",
        emotional_baseline="calm, steady, composed",
        voice_design_prompt=(
            "A woman in her early 30s with a clear mid-pitch voice, general American "
            "accent, and a calm, steady pace."
        ),
    )
    assert validate_voice_casting_spec(narr, slot_type="narration").ok
    # "kind of" is a phrase, not a personality label.
    kind_of = _good_spec(
        "dialogue",
        voice_design_prompt="A man in his 50s with a low voice and a kind of dry rasp.",
    )
    assert _errors(kind_of) == []


def test_validator_rejects_overly_long_prompt() -> None:
    forty = _good_spec("dialogue", voice_design_prompt=" ".join(["gravelly"] * 40))
    assert _errors(forty) == []
    long_prompt = _good_spec("dialogue", voice_design_prompt=" ".join(["gravelly"] * 41))
    assert _errors(long_prompt) == ["voice_design_prompt has 41 words; maximum is 40"]


@pytest.mark.parametrize(
    "word",
    [
        "brave",
        "complex",
        "mysterious",
        "loyal",
        "intelligent",
        "conflicted",
        "determined",
        "charismatic",
        "kind",
        "evil",
        "noble",
    ],
)
def test_validator_rejects_personality_words(word: str) -> None:
    spec = _good_spec(
        "dialogue",
        voice_design_prompt=f"A {word} man in his 50s with a low gravelly voice and crisp diction.",
    )
    errors = _errors(spec)
    assert len(errors) == 1
    assert "personality" in errors[0] and word in errors[0]


@pytest.mark.parametrize(
    ("prompt", "pair"),
    [
        ("A man with a deep voice that turns high-pitched and crisp.", ("deep", "high-pitched")),
        ("A woman with a bass register and squeaky edges, crisp diction.", ("bass", "squeaky")),
        ("A man with a fast, rapid delivery at a measured pace.", ("fast", "measured")),
        ("A woman speaking at a rapid tempo with a slow cadence.", ("rapid", "slow")),
        ("A loud, booming man with a soft-spoken whisper.", ("loud", "whisper")),
    ],
)
def test_validator_rejects_contradictory_pairs(prompt: str, pair: tuple[str, str]) -> None:
    errors = _errors(_good_spec("dialogue", voice_design_prompt=prompt))
    assert any("contradictory" in e and pair[0] in e and pair[1] in e for e in errors), errors


@pytest.mark.parametrize("word", ["shouting", "frantic", "aggressive", "panicked"])
def test_validator_rejects_frantic_narrator_baseline(word: str) -> None:
    spec = _good_spec(
        "narration",
        emotional_baseline=f"calm but {word}",
        voice_design_prompt=(
            "A woman in her early 30s with a clear mid-pitch voice and a calm, steady pace."
        ),
    )
    errors = _errors(spec, "narration")
    assert errors == [
        f"narration emotional_baseline must stay calm and steady; remove: {word}"
    ]
    # The same baseline is fine on a dialogue slot.
    assert _errors({**spec, "slot_type": "dialogue"}, "dialogue") == []


def test_validator_checks_sample_line_quotes_directions_and_prosody() -> None:
    base = "We have a great deal of ground to cover before the board meets this afternoon"
    quoted = _good_spec("dialogue", sample_line=f"“{base}, so why are you still here?”")
    assert any("quotation marks" in e for e in _errors(quoted))
    stage = _good_spec("dialogue", sample_line=f"{base}, so why are you still here? [laughs]")
    assert any("stage directions" in e and "[laughs]" in e for e in _errors(stage))
    flat = _good_spec("dialogue", sample_line=f"{base} and then we will all go home.")
    assert any("question mark, em-dash" in e for e in _errors(flat))
    for ok_line in (
        f"{base}. Why are you here?",
        f"{base} — we leave soon.",
        f"{base}, then home.",
    ):
        assert _errors(_good_spec("dialogue", sample_line=ok_line)) == []


def test_validation_errors_feed_a_single_retry_before_saving() -> None:
    bad = _good_spec(
        "dialogue",
        voice_design_prompt="A determined man with a deep voice that turns high-pitched.",
    )
    expected = _errors(bad)
    assert len(expected) == 2
    good = _good_spec("dialogue")
    client = ScriptedLlmClient([json.dumps(bad), json.dumps(good)])
    spec, _raw = compile_acoustic_spec(client, {"slot_type": "dialogue", "slot_slug": "s"})
    assert spec == good
    assert len(client.calls) == 2
    feedback = client.calls[1][-1]["content"]
    for err in expected:
        assert f"- {err}" in feedback
    assert "speaker_tags" not in feedback

    # Still bad after the one retry: fail instead of saving.
    stubborn = ScriptedLlmClient([json.dumps(bad), json.dumps(bad), json.dumps(good)])
    with pytest.raises(CastingError):
        compile_acoustic_spec(stubborn, {"slot_type": "dialogue", "slot_slug": "s"})
    assert len(stubborn.calls) == CASTING_MAX_ATTEMPTS == 2


def test_narration_sanitize_forces_calm_baseline() -> None:
    raw = _good_spec(
        "dialogue",  # wrong echo from the model
        emotional_baseline="agitated and sharp",
        voice_design_prompt="A woman in her early 30s with a clear mid-pitch voice and crisp diction.",
        sample_line=(
            '"The house stood empty that whole winter, and nobody came back for it — '
            'did anyone remember why we left?"'
        ),
    )
    out = sanitize_spec(raw, slot_type="narration")
    assert out["slot_type"] == "narration"
    assert out["emotional_baseline"] == "calm, steady, and composed"
    assert "calm, steady delivery" in out["voice_design_prompt"]
    assert not out["sample_line"].startswith('"')
    assert spec_guard(out, slot_type="narration") == []

    harsh = sanitize_spec(
        _good_spec("narration", voice_design_prompt="A frantic, breathless woman with crisp diction."),
        slot_type="narration",
    )
    assert any("must stay calm" in e for e in spec_guard(harsh, slot_type="narration"))


def test_compile_retries_on_guard_failure() -> None:
    bad = _good_spec(
        "dialogue",
        voice_design_prompt="A brave, loyal man with a low gravelly voice and crisp diction.",
    )
    good = _good_spec("dialogue")
    client = ScriptedLlmClient([json.dumps(bad), json.dumps(good)])
    spec, _raw = compile_acoustic_spec(
        client, {"slot_type": "dialogue", "slot_slug": "sylvester"}, max_retries=3
    )
    assert spec["voice_design_prompt"] == good["voice_design_prompt"]
    assert len(client.calls) == 2
    assert "personality" in client.calls[1][-1]["content"]
    assert "slot_type: dialogue" in client.calls[0][1]["content"]

    exhausted = ScriptedLlmClient([json.dumps(bad)])
    with pytest.raises(CastingError):
        compile_acoustic_spec(
            exhausted, {"slot_type": "dialogue", "slot_slug": "sylvester"}, max_retries=1
        )


# ---------------------------------------------------------------------------
# Dry run + casting.json persistence + lock policy
# ---------------------------------------------------------------------------


class _SlotAwareLlm(ScriptedLlmClient):
    """Mocked LLM: answers with a valid spec for whichever slot_type the payload names."""

    def __init__(self) -> None:
        super().__init__()
        self.response_formats: list[dict | None] = []

    def chat(self, *, messages, response_format=None):  # type: ignore[override]
        self.calls.append(messages)
        self.response_formats.append(response_format)
        user = messages[1]["content"]
        slot_type = "narration" if "slot_type: narration" in user else "dialogue"
        spec = _good_spec(slot_type)
        if slot_type == "narration":
            spec["emotional_baseline"] = "calm, steady, composed"
            spec["voice_design_prompt"] = (
                "A woman in her early 30s with a clear mid-pitch voice, general American "
                "accent, and a calm, steady, measured pace."
            )
        return LlmResponse(content=json.dumps(spec), raw={})


class _NoGpuRunner:
    def generate(self, requests: Sequence[DesignRequest]) -> list[DesignResult]:
        raise AssertionError("dry run must not touch the VoiceDesign runner")


def _payload_from_request(messages: list[dict[str, str]]) -> dict:
    user = messages[1]["content"]
    marker = "Evidence:\n"
    return json.loads(user[user.index(marker) + len(marker) :])


def test_dry_run_casts_character_locked_slots_and_saves_casting_json(tmp_path: Path) -> None:
    job_id, work, voices = _seed_cast_job(tmp_path)
    llm = _SlotAwareLlm()
    summary = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        dry_run=True,
        client=llm,
        runner=_NoGpuRunner(),
    )
    statuses = {s["slot_slug"]: s["status"] for s in summary["slots"]}
    # narrator + sylvester have characters.is_user_locked = 1 in the fixture; that
    # lock covers identity/attribution only and never blocks voice casting.
    assert statuses == {
        "jenny_narration": "compiled",
        "jenny_dialogue": "compiled",
        "sylvester": "compiled",
    }
    assert len(llm.calls) == 3
    assert (voices / "sylvester" / CASTING_FILENAME).is_file()

    # The request carries the system prompt, the payload, and the bound schema.
    jenny_calls = [m for m in llm.calls if "slot_slug: jenny_dialogue" in m[1]["content"]
                   or '"slot_slug": "jenny_dialogue"' in m[1]["content"]]
    assert len(jenny_calls) == 1
    messages = jenny_calls[0]
    assert messages[0]["content"] == casting_system_prompt()
    payload = _payload_from_request(messages)
    assert payload["slot_slug"] == "jenny_dialogue"
    assert payload["character_name"] == "Jenny"
    assert payload["sample_dialogue_lines"] == [LINES["j_coffee"]]
    fmt = llm.response_formats[0]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["schema"] == casting_schema()

    doc = json.loads((voices / "jenny_dialogue" / CASTING_FILENAME).read_text(encoding="utf-8"))
    assert doc["is_user_locked"] is False
    assert doc["slot_type"] == "dialogue"
    assert doc["payload"] == payload
    assert validate_against_schema(doc["spec"], casting_schema()) == []
    assert not (voices / "jenny_dialogue" / "candidates").exists()

    # A second run reuses every existing casting.json without calling the LLM.
    llm2 = _SlotAwareLlm()
    again = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        dry_run=True,
        client=llm2,
    )
    assert {s["status"] for s in again["slots"]} == {"reused"}
    assert llm2.calls == []

    # A casting.json the user locked is never overwritten, even with recompile.
    narr_path = voices / "jenny_narration" / CASTING_FILENAME
    narr_doc = json.loads(narr_path.read_text(encoding="utf-8"))
    narr_doc["is_user_locked"] = True
    narr_doc["spec"]["voice_design_prompt"] = "Hand-tuned narrator prompt, calm and steady pace."
    narr_path.write_text(json.dumps(narr_doc), encoding="utf-8")
    locked_bytes = narr_path.read_bytes()

    syl_path = voices / "sylvester" / CASTING_FILENAME
    syl_doc = json.loads(syl_path.read_text(encoding="utf-8"))
    syl_doc["spec"]["voice_design_prompt"] = (
        "A man in his late 50s with a very low, gravelly voice and a slow, deliberate pace."
    )
    syl_path.write_text(json.dumps(syl_doc), encoding="utf-8")

    llm3 = _SlotAwareLlm()
    again = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        dry_run=True,
        client=llm3,
    )
    by_slug = {s["slot_slug"]: s for s in again["slots"]}
    assert llm3.calls == []
    assert by_slug["jenny_narration"]["status"] == "skipped_locked"
    assert by_slug["sylvester"]["status"] == "reused"
    assert by_slug["sylvester"]["voice_design_prompt"].startswith("A man in his late 50s")
    recompiled = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        dry_run=True,
        recompile=True,
        slots=["jenny_narration"],
        client=_SlotAwareLlm(),
    )
    assert recompiled["slots"][0]["status"] == "skipped_locked"
    assert narr_path.read_bytes() == locked_bytes

    with pytest.raises(ValueError, match="unknown slot"):
        cast_voices(
            job_id, config_path=_CONFIG, work_dir=work, voices_dir=voices,
            dry_run=True, slots=["nobody"], client=_SlotAwareLlm(),
        )


def test_narration_slot_preserves_calm_baseline_from_mocked_llm(tmp_path: Path) -> None:
    job_id, work, _voices = _seed_cast_job(tmp_path)
    conn = _open(work, job_id)
    try:
        payload = collect_all_evidence(conn, job_id, list_cast_slots(conn, job_id))[
            "jenny_narration"
        ]
    finally:
        conn.close()
    assert payload["slot_type"] == "narration"

    # The mocked model drifts toward dialogue energy and echoes the wrong slot type.
    drifted = _good_spec(
        "dialogue",
        emotional_baseline="irritable and sharp",
        voice_design_prompt=(
            "A woman in her early 30s with a clear mid-pitch voice, general American "
            "accent, and crisp diction."
        ),
        sample_line=(
            "The lab hummed quietly long after everyone had gone home for the night — "
            "so why did I still feel watched?"
        ),
    )
    client = ScriptedLlmClient([json.dumps(drifted)])
    spec, _raw = compile_acoustic_spec(client, payload, max_retries=1)
    assert spec["slot_type"] == "narration"
    assert spec["emotional_baseline"] == "calm, steady, and composed"
    assert "calm" in spec["voice_design_prompt"]
    assert validate_against_schema(spec, casting_schema()) == []
    assert "slot_type: narration" in client.calls[0][1]["content"]

    # A narration spec that stays harsh is rejected rather than saved.
    harsh = _good_spec(
        "narration",
        emotional_baseline="calm",
        voice_design_prompt="A frantic, breathless woman shouting with crisp diction.",
    )
    with pytest.raises(CastingError):
        compile_acoustic_spec(ScriptedLlmClient([json.dumps(harsh)]), payload, max_retries=1)


def test_schema_invalid_llm_output_is_rejected() -> None:
    missing = _good_spec("dialogue")
    del missing["accent_diction"]
    extra = {**_good_spec("dialogue"), "personality": "brave"}
    client = ScriptedLlmClient([json.dumps(missing), json.dumps(extra)])
    with pytest.raises(CastingError, match="accent_diction|Additional properties"):
        compile_acoustic_spec(
            client, {"slot_type": "dialogue", "slot_slug": "sylvester"}, max_retries=2
        )
    assert len(client.calls) == 2


def test_http_client_binds_schema_temperature_and_disables_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    import smartnarrator.llm.client as client_mod

    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        content = json.dumps(_good_spec("dialogue"))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    real_client = httpx.Client
    monkeypatch.setattr(
        client_mod.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    llm = HttpLlmClient(
        LlmConfig(base_url="http://ollama.test/v1", model_name="other", temperature=0.0),
        model_name="qwen3:14b",
        temperature=0.2,
    )
    spec, _raw = compile_acoustic_spec(llm, {"slot_type": "dialogue", "slot_slug": "s"})
    assert spec["slot_type"] == "dialogue"
    body = sent[0]
    assert body["model"] == "qwen3:14b"
    assert body["temperature"] == 0.2
    assert body["options"]["temperature"] == 0.2
    assert body["think"] is False
    assert "reasoning_effort" not in body  # ollama.test is not Ollama
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == casting_schema()
    assert body["format"] == casting_schema()


def test_invalid_hand_edited_spec_never_reaches_voicedesign(tmp_path: Path) -> None:
    job_id, work, voices = _seed_cast_job(tmp_path)
    cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        dry_run=True,
        slots=["jenny"],
        client=_SlotAwareLlm(),
    )
    path = voices / "jenny_dialogue" / CASTING_FILENAME
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["spec"]["voice_design_prompt"] = "A charismatic woman with a fast voice at a slow pace."
    path.write_text(json.dumps(doc), encoding="utf-8")

    summary = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        slots=["jenny"],
        client=_SlotAwareLlm(),
        runner=_NoGpuRunner(),
    )
    entry = summary["slots"][0]
    assert entry["status"] == "invalid"
    assert any("personality" in e for e in entry["validation_errors"])
    assert any("contradictory" in e for e in entry["validation_errors"])
    assert not (voices / "jenny_dialogue" / "candidates").exists()


# ---------------------------------------------------------------------------
# Step 3: forge + safe promotion
# ---------------------------------------------------------------------------


def test_free_take_paths_skip_assigned_candidates(tmp_path: Path) -> None:
    cand = tmp_path / "voices" / "sylvester" / "candidates"
    protected = {norm_clip_path(cand / "take_2.wav")}
    paths = free_take_paths(cand, 3, protected=protected)
    assert [p.name for p in paths] == ["take_1.wav", "take_3.wav", "take_4.wav"]


def test_promote_first_take_never_overwrites(tmp_path: Path) -> None:
    slot = tmp_path / "voices" / "x"
    (slot / "candidates").mkdir(parents=True)
    take = slot / "candidates" / "take_1.wav"
    write_tone_wav(take, duration_ms=200, freq_hz=200.0, sampwidth=2)
    takes = [{"take": 1, "ok": True, "path": str(take)}]

    assert promote_first_take(slot_dir=slot, takes=takes, has_assigned_clip=True)["promoted"] is False
    assert promote_first_take(slot_dir=slot, takes=takes, has_assigned_clip=False, locked=True)[
        "promoted"
    ] is False
    assert not (slot / "neutral.wav").exists()

    first = promote_first_take(slot_dir=slot, takes=takes, has_assigned_clip=False)
    assert first["promoted"] is True
    before = (slot / "neutral.wav").read_bytes()
    write_tone_wav(take, duration_ms=400, freq_hz=500.0, sampwidth=2)
    second = promote_first_take(slot_dir=slot, takes=takes, has_assigned_clip=False)
    assert second == {
        "promoted": False,
        "reason": "neutral.wav already exists",
        "path": str((slot / "neutral.wav").resolve()).replace("\\", "/"),
    }
    assert (slot / "neutral.wav").read_bytes() == before


class _FakeVoiceDesignRunner:
    def __init__(self) -> None:
        self.requests: list[DesignRequest] = []

    def generate(self, requests: Sequence[DesignRequest]) -> list[DesignResult]:
        self.requests.extend(requests)
        out = []
        for i, req in enumerate(requests):
            write_tone_wav(
                req.out_path,
                duration_ms=11000,
                freq_hz=180.0 + 20 * i,
                sample_rate=24000,
                amplitude=0.05,
                sampwidth=2,
            )
            out.append(DesignResult(req.out_path, True, sample_rate=24000))
        return out


@pytest.mark.skipif(find_ffmpeg() is None, reason="ffmpeg not installed")
def test_forge_renders_takes_and_promotes_only_unassigned_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, work, voices = _seed_cast_job(tmp_path)
    monkeypatch.chdir(tmp_path)  # proof voice roots include ./voices
    existing_jenny = (voices / "jenny_dialogue" / "neutral.wav").read_bytes()
    runner = _FakeVoiceDesignRunner()

    summary = cast_voices(
        job_id,
        config_path=_CONFIG,
        work_dir=work,
        voices_dir=voices,
        takes=2,
        base_seed=1234,
        client=_SlotAwareLlm(),
        runner=runner,
    )
    by_slug = {s["slot_slug"]: s for s in summary["slots"]}
    assert len(runner.requests) == 6
    assert {r.seed for r in runner.requests if r.slot_slug == "sylvester"} == {1234, 1234 + 7919}

    for slug in ("jenny_narration", "jenny_dialogue", "sylvester"):
        entry = by_slug[slug]
        assert entry["status"] == "compiled+forged"
        for i in (1, 2):
            take = voices / slug / "candidates" / f"take_{i}.wav"
            assert take.is_file()
        assert all(t["ok"] and t["sample_rate"] == 24000 for t in entry["takes"])
        assert all(10000 <= t["duration_ms"] <= 12000 for t in entry["takes"])
        assert not (voices / slug / "candidates" / "_raw").exists()

    # Unassigned slot with no clip: take_1 promoted and assigned as its voice.
    syl = by_slug["sylvester"]["promotion"]
    assert syl["promoted"] is True and syl["assigned"] is True
    assert (voices / "sylvester" / "neutral.wav").is_file()
    cast = {c["entity_key"]: c for c in list_cast(job_id, config_path=_CONFIG, work_dir=work)}
    assert cast["sylvester"]["reference_audio_path"].endswith("sylvester/neutral.wav")

    # Assigned narrator clip and pre-existing jenny neutral.wav are left untouched.
    assert by_slug["jenny_narration"]["promotion"]["promoted"] is False
    assert not (voices / "jenny_narration" / "neutral.wav").exists()
    assert by_slug["jenny_dialogue"]["promotion"]["reason"] == "neutral.wav already exists"
    assert (voices / "jenny_dialogue" / "neutral.wav").read_bytes() == existing_jenny
    assert cast["narrator"]["reference_audio_path"].endswith("narr_flat.wav")

    # Proof Studio surfaces the casting prompt and lists takes as pickable clips.
    syl_cast = cast["sylvester"]["casting"]
    assert syl_cast["voice_design_prompt"] == by_slug["sylvester"]["voice_design_prompt"]
    assert [t["take"] for t in syl_cast["takes"]] == [1, 2]
    library = list_voice_library(job_id, config_path=_CONFIG, work_dir=work)
    labels = {r["label"] for r in library["references"]}
    assert "sylvester/candidates/take_1.wav" in labels

    doc = json.loads((voices / "sylvester" / CASTING_FILENAME).read_text(encoding="utf-8"))
    assert doc["forge"]["seeds"] == [1234, 1234 + 7919]
    assert doc["forge"]["promotion"]["promoted"] is True
    assert doc["forge"]["voice_design_prompt"] == doc["spec"]["voice_design_prompt"]


def test_design_request_sends_absolute_out_path(tmp_path: Path, monkeypatch) -> None:
    # The worker runs with cwd=vendor/qwen-tts; a relative path would write there.
    monkeypatch.chdir(tmp_path)
    req = DesignRequest(
        slot_slug="s", take=1, instruct="i", text="t", seed=1,
        out_path=Path("voices/s/candidates/_raw/take_1.wav"),
    )
    sent = Path(req.to_json()["out_path"])
    assert sent.is_absolute()
    assert sent == (tmp_path / "voices/s/candidates/_raw/take_1.wav").resolve()
