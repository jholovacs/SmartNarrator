"""Acting direction: marks, text shaping, edits, and how it reaches synthesis."""

from __future__ import annotations

import json
from pathlib import Path

from smartnarrator import acting
from smartnarrator.audio.synth import synth_job
from smartnarrator.db import repos
from smartnarrator.db.connection import connect
from smartnarrator.proof import service as proof
from smartnarrator.tts.stub import StubSynthesizer
from tests.test_synth import _cfg, _seed_approved_job


def test_normalize_drops_junk_and_unknown_kinds() -> None:
    raw = {
        "note": "  quiet   and  flat ",
        "stress": [
            {"span": "Definitely", "kind": "PUNCH", "part": "DEF"},
            {"span": "x", "kind": "nonsense"},
            {"span": "", "kind": "stress"},
            "garbage",
        ],
    }
    assert acting.normalize_acting(raw) == {
        "note": "quiet and flat",
        "stress": [{"span": "Definitely", "kind": "punch", "part": "def"}],
    }
    assert acting.normalize_acting("not json") == {}
    assert acting.normalize_acting({}) == {}
    assert acting.normalize_acting(json.dumps(raw))["note"] == "quiet and flat"
    assert not acting.has_direction({"take": 2})


def test_qwen_text_capitalizes_words_and_syllables() -> None:
    marks = {"stress": [{"span": "me", "kind": "rise"}, {"span": "you", "kind": "drop"}]}
    assert acting.qwen_text("Why me? Why not you?", marks) == "Why ME? Why not YOU?"
    syl = {"stress": [{"span": "definitely", "kind": "punch", "part": "def"}]}
    assert acting.qwen_text("Definitely not!", syl) == "DEFinitely not!"
    # Plain stress marks are text-only (no audio edit); drains are audio-only (text untouched,
    # apart from curly apostrophes, which are sent straight).
    assert acting.server_edits("Why me?", marks) == []
    drain = {"stress": [{"span": "doesn\u2019t work", "kind": "drain"}]}
    assert acting.qwen_text("What we\u2019ve made doesn\u2019t work...", drain) == (
        "What we've made doesn't work..."
    )


def test_server_edits_locate_words_and_follow_on() -> None:
    text = "Definitely not!"
    edits = acting.server_edits(
        text, {"stress": [{"span": "definitely", "kind": "punch", "part": "def"}]}
    )
    assert edits[0]["span"] == "definitely" and edits[0]["part"] == "def"
    assert edits[0]["gain_db"] == [10, 10] and edits[0]["stretch"] == 1.35
    assert edits[1]["span"] == "not" and edits[1]["gain_db"] == [-3, -3]

    drain = acting.server_edits(
        "What we\u2019ve made doesn\u2019t work...",
        {"stress": [{"span": "doesn\u2019t work", "kind": "drain"}]},
    )
    assert len(drain) == 1 and drain[0]["hold"] is True and drain[0]["gain_db"] == [0, -10]


def test_repeated_word_occurrence_is_counted_for_the_aligner() -> None:
    text = "No, no, no way."
    edits = acting.server_edits(text, {"stress": [{"span": "no", "kind": "punch", "occurrence": 2}]})
    assert edits[0]["occurrence"] == 2
    assert acting.qwen_text(text, {"stress": [{"span": "no", "kind": "punch", "occurrence": 2}]}) == (
        "No, no, NO way."
    )


def test_marks_that_no_longer_match_are_reported_and_ignored() -> None:
    marks = {"stress": [{"span": "serious", "kind": "punch"}, {"span": "gone", "kind": "punch"}]}
    assert acting.unmatched_marks("You can't be serious!", marks) == ["gone"]
    assert [e["span"] for e in acting.server_edits("You can't be serious!", marks)] == ["serious"]


def test_instruct_and_seed() -> None:
    assert acting.instruct("Female, warm.", "flat, resigned") == "Female, warm. Delivery: flat, resigned"
    a = {"note": "n", "stress": []}
    assert acting.seed_for("t", a) == acting.seed_for("other line", dict(a)) == acting.TAKE_SEEDS[a.get("take", 0)]
    assert acting.seed_for("t", a) != acting.seed_for("t", {**a, "take": 1})


class _RecordingStub(StubSynthesizer):
    performer = object()  # marks the engine as able to act

    def __init__(self) -> None:
        super().__init__()
        self.requests = []

    def synthesize(self, request, dest):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        return super().synthesize(request, dest)


def _set_acting(work: Path, job_id: str, beat_id: str, value: dict) -> None:
    conn = connect(repos.job_db_path(work, job_id))
    conn.execute("UPDATE audio_beats SET acting_json = ? WHERE id = ?", (json.dumps(value), beat_id))
    conn.close()


def _hash(work: Path, job_id: str, beat_id: str) -> str:
    conn = connect(repos.job_db_path(work, job_id))
    try:
        return conn.execute("SELECT content_hash FROM audio_beats WHERE id = ?", (beat_id,)).fetchone()[0]
    finally:
        conn.close()


def test_acting_reaches_the_engine_and_changes_the_render(tmp_path: Path) -> None:
    job_id, work, beat_id, _ = _seed_approved_job(tmp_path)
    plain = _RecordingStub()
    synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=plain)
    assert plain.requests[0].acting is None
    plain_hash = _hash(work, job_id, beat_id)

    _set_acting(work, job_id, beat_id, {"note": "bitter, flat", "stress": []})
    acted = _RecordingStub()
    synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=acted, force=True)
    assert acted.requests[0].acting == {"note": "bitter, flat", "stress": []}
    assert _hash(work, job_id, beat_id) != plain_hash

    # A different take is a different render.
    _set_acting(work, job_id, beat_id, {"note": "bitter, flat", "stress": [], "take": 1})
    retake = _RecordingStub()
    synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=retake, force=True)
    assert retake.requests[0].acting["take"] == 1


def test_engines_that_cannot_act_ignore_the_direction(tmp_path: Path) -> None:
    job_id, work, beat_id, _ = _seed_approved_job(tmp_path)
    _set_acting(work, job_id, beat_id, {"note": "bitter", "stress": []})

    class Plain(StubSynthesizer):
        requests: list = []

        def synthesize(self, request, dest):  # type: ignore[no-untyped-def]
            Plain.requests.append(request)
            return super().synthesize(request, dest)

    synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=Plain())
    assert Plain.requests[0].acting is None


def test_patch_beat_stores_and_clears_acting(tmp_path: Path) -> None:
    job_id, work, beat_id, _ = _seed_approved_job(tmp_path)
    kw = {"work_dir": work}
    beat = proof.patch_beat(
        job_id, beat_id,
        acting={"note": "resigned", "stress": [{"span": "hello", "kind": "stress"}, {"span": "x", "kind": "bad"}]},
        **kw,
    )
    assert beat["acting"] == {"note": "resigned", "stress": [{"span": "hello", "kind": "stress"}]}
    assert proof.patch_beat(job_id, beat_id, acting={}, **kw)["acting"] == {}


def test_coach_answers_are_filled_and_checked_against_the_line():
    from smartnarrator.proof import acting_director as coach

    raw = {"note": "Bitter.", "stress": ["test", {"span": "ghost", "kind": "punch"}, {"span": "it", "kind": "DRAIN"}, {}]}
    filled = coach._fill_acting(raw)
    assert [m["kind"] for m in filled["stress"]] == ["stress", "punch", "drain"]
    acting, dropped = coach._clean_marks("How do we test it?", filled)
    assert [m["span"] for m in acting["stress"]] == ["test", "it"]
    assert dropped == ["ghost"]
    assert coach._clean_marks("Yes.", {"note": "", "stress": []}) == ({}, [])


def test_director_output_with_nested_delivery_is_flattened():
    from smartnarrator.proof.director import normalize_director_output

    raw = {
        "resolutions": {
            "s1": {
                "span_id": "s1", "speaker_id": "jenny", "confidence": "high", "evidence": "replies",
                "delivery": {"mood": "shocked", "pace": "fast", "intensity": "high"},
                "speaker_tags": {"direction": "after"},
            }
        },
        "moods": {},
    }
    out = normalize_director_output(raw)
    r = out["resolutions"][0]
    assert "delivery" not in r and "speaker_tags" not in r
    assert (r["mood"], r["pace"], r["intensity"], r["whisper"]) == ("shocked", "fast", "high", False)


def test_coached_flag_is_kept_but_never_changes_the_render():
    plain = acting.normalize_acting({"coached": True})
    assert plain == {"coached": True} and not acting.has_direction(plain)
    assert acting.hash_payload(plain) is None
    directed = {"note": "Quiet.", "stress": []}
    assert acting.hash_payload({**directed, "coached": True}) == acting.hash_payload(directed)


def test_coach_stress_given_as_object_or_string_is_coerced():
    from smartnarrator.proof import acting_director as coach

    one = {"span": "gone", "kind": "drop", "part": "", "occurrence": 0}
    assert [m["span"] for m in coach._fill_acting({"note": "", "stress": one})["stress"]] == ["gone"]
    assert [m["span"] for m in coach._fill_acting({"note": "", "stress": json.dumps([one])})["stress"]] == ["gone"]
    assert coach._fill_acting({"note": "", "stress": "nonsense"})["stress"] == []
    assert coach._fill_acting({"reading": "r", "drama": "3", "note": "", "stress": []})["drama"] == 3


def test_recorded_source_is_direction_and_changes_the_render():
    sha = "ab" * 32
    a = acting.normalize_acting({"source": sha.upper(), "note": ""})
    assert a["source"] == sha and acting.has_direction(a)
    assert acting.hash_payload(a) != acting.hash_payload({"note": "", "stress": []})
    assert "source" not in acting.normalize_acting({"source": "not-a-hash", "note": "Quiet."})


def test_reading_cues_name_stress_pauses_and_ending():
    from smartnarrator.proof.voice_coach import reading_cues

    def w(word, loud=0.0, top=0.0, mean=0.0, length=1.0, pause=0, peak=0.5):
        return {"word": word, "energy_db": loud, "pitch_peak_st": top, "pitch_st": mean,
                "length": length, "pause_after_ms": pause, "peak_at": peak}

    analysis = {
        "words": [w("I"), w("definitely", loud=7, top=5, peak=0.1), w("made", length=1.6, pause=450),
                  w("it", loud=-9), w("work", loud=-8)],
        "ending": {"slope_st": -6}, "rate_wps": 2.0, "range_st": 11,
    }
    cues = reading_cues(analysis)["cues"]
    assert "'definitely': much louder, pitch peaks high, hit on the first syllable" in cues
    assert "'made': drawn out" in cues and "pause 450 ms after 'made'" in cues
    assert "ending falls 6 semitones" in cues and any(c.startswith("the last words fade") for c in cues)
    assert any(c.startswith("slow") for c in cues) and "wide, animated pitch range" in cues


def test_prerendered_engine_hands_back_the_accepted_take(tmp_path):
    import wave

    from smartnarrator.proof.service import _Prerendered

    take = tmp_path / "take.wav"
    with wave.open(str(take), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x01" * 12000)
    real = type("E", (), {"engine_name": "indextts2", "performer": object()})()
    eng = _Prerendered(real, take)
    assert eng.engine_name == "indextts2" and eng.performer is real.performer
    res = eng.synthesize(None, tmp_path / "out" / "x.wav")
    assert res.duration_ms == 500 and res.sample_rate == 24000
    assert (tmp_path / "out" / "x.wav").read_bytes() == take.read_bytes()
