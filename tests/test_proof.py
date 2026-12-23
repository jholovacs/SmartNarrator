"""Proof walkthrough gate + beat ordering."""

from __future__ import annotations

from pathlib import Path

import pytest

from smartnarrator.config import load_config
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.db import repos
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.ids import new_id
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus
from smartnarrator.proof.service import (
    ProofError,
    complete_proof,
    list_beats,
    list_voice_library,
    merge_beats,
    set_character_voice,
    source_context_window,
    split_beat,
)
from smartnarrator.tts.stub import write_silent_wav


def _seed(tmp_path: Path) -> tuple[str, Path]:
    cfg = load_config(Path("config.example.yaml"))
    src = tmp_path / "book.txt"
    src.write_text("Chapter 1\n\nHello world.\n", encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    migrate_db(conn)
    chunk = repos.list_chunks(conn, job_id)[0]
    chapter_id = chunk["chapter_id"]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    narr = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()
    profile_id = new_id()
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, speed, pitch, engine_params, version, is_user_locked
        ) VALUES (?, 'Stub', 'stub', 1.0, 0.0, '{}', 1, 1)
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
    audio_dir = work / job_id / "audio" / "cache"
    audio_dir.mkdir(parents=True, exist_ok=True)
    ch = repos.list_chapters(conn, job_id)[0]
    text = source[ch["start_offset"] : ch["end_offset"]]
    beat_id = new_id()
    chash = "proof_hash_1"
    wav = audio_dir / f"{chash}.wav"
    write_silent_wav(wav, duration_ms=120, sample_rate=22050)
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            tts_ready_text, delivery_notes, pause_after_ms, status,
            content_hash, proof_ok, is_user_locked
        ) VALUES (?, ?, ?, ?, 0, 'narration', ?, 'narrator', ?, ?, ?, ?, '{}', 0,
                  'SYNTHESIZED', ?, 0, 0)
        """,
        (
            beat_id,
            job_id,
            chapter_id,
            chunk["id"],
            narr["id"],
            ch["start_offset"],
            ch["end_offset"],
            text,
            text,
            chash,
        ),
    )
    conn.execute(
        """
        INSERT INTO audio_renders (
            id, beat_id, content_hash, wav_path, duration_ms,
            voice_profile_id, voice_profile_version, created_at
        ) VALUES (?, ?, ?, ?, 120, ?, 1, datetime('now'))
        """,
        (new_id(), beat_id, chash, str(wav), profile_id),
    )
    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.SYNTHESIZED, chunk["id"]),
    )
    conn.close()
    return job_id, work


def test_complete_proof_blocked_until_ok(tmp_path: Path) -> None:
    job_id, work = _seed(tmp_path)
    with pytest.raises(ProofError, match="proof incomplete"):
        complete_proof(job_id, work_dir=work)
    data = list_beats(job_id, work_dir=work)
    assert data["beats"][0]["proof_ok"] is False
    assert data["beats"][0]["start_offset"] <= data["beats"][-1]["start_offset"]


def test_list_beats_manuscript_order(tmp_path: Path) -> None:
    job_id, work = _seed(tmp_path)
    data = list_beats(job_id, work_dir=work)
    offs = [b["start_offset"] for b in data["beats"]]
    assert offs == sorted(offs)
    beat = data["beats"][0]
    assert "context_before" in beat and "context_focus" in beat and "context_after" in beat
    assert beat["context_focus"]
    assert beat["context_focus"] in beat["context"]


def test_source_context_window_highlights_span() -> None:
    source = "Line A\nLine B hello there\nLine C\nLine D\n"
    start = source.index("hello")
    end = start + len("hello")
    parts = source_context_window(source, start, end, before_lines=1, after_lines=1)
    assert parts["context_focus"] == "hello"
    assert parts["context_before"].endswith("Line B ")
    assert "Line A" in parts["context_before"]  # one line before the focus line
    assert "there" in parts["context_after"]
    assert "Line C" in parts["context_after"]
    assert "Line D" not in parts["context_after"]  # only 1 line after


def test_split_and_merge_beats(tmp_path: Path) -> None:
    job_id, work = _seed(tmp_path)
    data = list_beats(job_id, work_dir=work)
    beat = data["beats"][0]
    text = beat["tts_ready_text"] or beat["raw_text"]
    at = max(1, len(text) // 2)
    split = split_beat(job_id, beat["id"], at, work_dir=work)
    assert split["left"]["end_offset"] == split["right"]["start_offset"]
    assert split["left"]["raw_text"] + split["right"]["raw_text"] == beat["raw_text"]
    after = list_beats(job_id, work_dir=work)
    assert after["beat_count"] == data["beat_count"] + 1

    merged = merge_beats(job_id, split["left"]["id"], work_dir=work)
    assert merged["removed_id"] == split["right"]["id"]
    assert merged["beat"]["raw_text"] == beat["raw_text"]
    final = list_beats(job_id, work_dir=work)
    assert final["beat_count"] == data["beat_count"]


def test_preview_voice_sample_uses_params(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from smartnarrator.proof import service as proof_service
    from smartnarrator.tts.base import SynthResult
    from smartnarrator.tts.stub import StubSynthesizer

    job_id, work = _seed(tmp_path)
    voices = tmp_path / "voices"
    voices.mkdir(exist_ok=True)
    ref = voices / "heroine.wav"
    write_silent_wav(ref, duration_ms=200, sample_rate=22050)

    calls: list[object] = []

    class CaptureSynth(StubSynthesizer):
        def synthesize(self, request, dest):  # type: ignore[no-untyped-def]
            calls.append(request)
            return super().synthesize(request, dest)

    monkeypatch.setattr(
        proof_service,
        "get_synthesizer",
        lambda cfg: CaptureSynth(sample_rate=22050),
    )
    import os

    old = os.getcwd()
    os.chdir(tmp_path)
    try:
        out = proof_service.preview_voice_sample(
            job_id,
            reference_audio_path=str(ref.resolve()),
            speed=1.2,
            pitch=-1.0,
            emotion_baseline="warm",
            engine_params={"emo_alpha": 0.7, "duration_factor": 1.15, "lang": "EN"},
            text="Hello there.",
            work_dir=work,
        )
        assert Path(out["wav_path"]).is_file()
        assert out["applied"]["duration_factor"] == 1.15
        assert out["applied"]["emo_alpha"] == 0.7
        assert out["notes"]  # pitch unsupported note
        assert calls
        req = calls[0]
        assert req.voice.engine_params["emo_alpha"] == 0.7
        assert req.voice.engine_params["duration_factor"] == 1.15
        assert req.text == "Hello there."
        assert isinstance(
            SynthResult(wav_path=out["wav_path"], duration_ms=1, sample_rate=22050),
            SynthResult,
        )
    finally:
        os.chdir(old)


def test_set_character_voice_persists(tmp_path: Path) -> None:
    job_id, work = _seed(tmp_path)
    # Point voices search at a temp wav via voices/ under cwd — copy into work parent.
    voices = tmp_path / "voices"
    voices.mkdir()
    ref = voices / "heroine.wav"
    write_silent_wav(ref, duration_ms=200, sample_rate=22050)
    # list_voice_library resolves Path("voices") from cwd; chdir for this test.
    import os

    old = os.getcwd()
    os.chdir(tmp_path)
    try:
        lib = list_voice_library(job_id, work_dir=work)
        assert any(r["name"] == "heroine" for r in lib["references"])
        result = set_character_voice(
            job_id,
            "narrator",
            reference_audio_path=str(ref.resolve()),
            work_dir=work,
        )
        assert result["updated"]
        cast = {c["entity_key"]: c for c in result["cast"]}
        assert "heroine.wav" in (cast["narrator"]["reference_audio_path"] or "")
        yaml_path = work / job_id / "review" / "voice_profiles.yaml"
        assert yaml_path.is_file()
        text = yaml_path.read_text(encoding="utf-8")
        assert "heroine.wav" in text
    finally:
        os.chdir(old)


def test_merge_rejects_gap(tmp_path: Path) -> None:
    job_id, work = _seed(tmp_path)
    conn = connect(repos.job_db_path(work, job_id))
    migrate_db(conn)
    first = conn.execute(
        "SELECT * FROM audio_beats WHERE job_id = ? ORDER BY start_offset LIMIT 1",
        (job_id,),
    ).fetchone()
    # Shrink the first beat and insert a later beat with a non-whitespace gap.
    mid = int(first["start_offset"]) + max(1, len(first["raw_text"]) // 3)
    left_raw = first["raw_text"][: mid - int(first["start_offset"])]
    conn.execute(
        """
        UPDATE audio_beats
        SET end_offset = ?, raw_text = ?, tts_ready_text = ?
        WHERE id = ?
        """,
        (mid, left_raw, left_raw, first["id"]),
    )
    gap_id = new_id()
    start = mid + 3  # skip 3 chars of real manuscript text
    end = int(first["end_offset"])
    right_raw = first["raw_text"][start - int(first["start_offset"]) :]
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            tts_ready_text, delivery_notes, pause_after_ms, status,
            content_hash, proof_ok, is_user_locked
        ) VALUES (?, ?, ?, ?, 99, 'narration', ?, 'narrator', ?, ?, ?,
                  ?, '{}', 0, 'SYNTHESIZED', NULL, 0, 0)
        """,
        (
            gap_id,
            job_id,
            first["chapter_id"],
            first["chunk_id"],
            first["speaker_id"],
            start,
            end,
            right_raw,
            right_raw,
        ),
    )
    conn.close()
    with pytest.raises(ProofError, match="not contiguous"):
        merge_beats(job_id, first["id"], with_beat_id=gap_id, work_dir=work)


# ---------------------------------------------------------------- work projects


def _ingest_second(work: Path, tmp_path: Path, text: str = "Chapter 1\n\nA second book.\n") -> str:
    cfg = load_config(Path("config.example.yaml"))
    src = tmp_path / "second.txt"
    src.write_text(text, encoding="utf-8")
    return ingest_manuscript(src, config=cfg, work_dir=work, title="Second Book")["job_id"]


def _set_activity(work: Path, job_id: str, ts: float) -> None:
    import os

    for name in ("pipeline.db", "pipeline.db-wal", "events.jsonl"):
        path = work / job_id / name
        if path.is_file():
            os.utime(path, (ts, ts))


def test_list_projects_under_work_most_recent_first(tmp_path: Path) -> None:
    import time

    from smartnarrator.proof.service import default_project_id, list_projects

    first, work = _seed(tmp_path)
    second = _ingest_second(work, tmp_path)
    (work / "_uploads").mkdir()
    (work / "_ui_logs").mkdir()
    (work / "not-a-job").mkdir()

    now = time.time()
    _set_activity(work, first, now - 600)
    _set_activity(work, second, now)
    projects = list_projects(work_dir=work)
    assert [p["job_id"] for p in projects] == [second, first]
    by_id = {p["job_id"]: p for p in projects}
    assert by_id[second]["title"] == "Second Book"
    assert by_id[second]["beat_count"] == 0 and by_id[second]["chunk_count"] >= 1
    assert by_id[first]["beat_count"] == 1
    assert by_id[first]["beats_synthesized"] == 1
    assert by_id[first]["beats_proof_ok"] == 0
    assert by_id[first]["chapter_count"] == 1

    _set_activity(work, first, now + 60)
    assert default_project_id(work_dir=work) == first
    assert list_projects(work_dir=tmp_path / "missing") == []


def _start_server(job_id: str | None, work: Path):
    import threading

    from smartnarrator.proof.server import make_proof_server

    server, _projects = make_proof_server(job_id, port=0, work_dir=str(work))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return server, base


def _call(base: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    import json
    import urllib.error
    import urllib.request

    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        base + path,
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_server_defaults_to_latest_project_and_switches(tmp_path: Path) -> None:
    import time

    first, work = _seed(tmp_path)
    second = _ingest_second(work, tmp_path)
    now = time.time()
    _set_activity(work, first, now)
    _set_activity(work, second, now - 600)

    server, base = _start_server(None, work)
    try:
        code, data = _call(base, "/api/projects")
        assert code == 200 and data["active"] == first
        assert {p["job_id"] for p in data["projects"]} == {first, second}

        code, job = _call(base, "/api/job")
        assert code == 200 and job["job_id"] == first and job["beat_count"] == 1

        code, data = _call(base, "/api/projects/select", {"job_id": second})
        assert code == 200 and data["active"] == second
        # A freshly ingested project has no beats yet: ready is a soft "not yet".
        code, ready = _call(base, "/api/ready", {})
        assert code == 200 and ready["ready"] is False
        code, job = _call(base, "/api/job")
        assert code == 200 and job["job_id"] == second and job["beats"] == []
        assert job["title"] == "Second Book"

        code, data = _call(base, "/api/projects/select", {"job_id": "nope"})
        assert code == 400 and "unknown project" in data["error"]
        code, job = _call(base, "/api/job")
        assert job["job_id"] == second  # failed switch keeps the active project

        code, data = _call(base, "/api/tasks", {"action": "explode"})
        assert code == 400 and "unknown action" in data["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_server_empty_work_dir_needs_a_project(tmp_path: Path) -> None:
    work = tmp_path / "work"
    server, base = _start_server(None, work)
    try:
        code, data = _call(base, "/api/projects")
        assert code == 200 and data["active"] is None and data["projects"] == []
        code, data = _call(base, "/api/job")
        assert code == 400 and "no project selected" in data["error"]
        code, data = _call(base, "/api/tasks/current")
        assert code == 200 and data["running"] is False and data["current"] is None
    finally:
        server.shutdown()
        server.server_close()


def test_cli_task_runner_builds_existing_cli_commands(tmp_path: Path) -> None:
    from smartnarrator.proof.tasks import CliTaskRunner, TaskError

    runner = CliTaskRunner(
        work_root=tmp_path, config_path="config.yaml", work_dir=str(tmp_path), python="py"
    )
    head = ["py", "-m", "smartnarrator.cli", "--config", "config.yaml"]
    tail = ["--work-dir", str(tmp_path)]
    assert runner.build_argv("resume", job_id="J") == [*head, "resume", "J", *tail]
    assert runner.build_argv("cast-voices", job_id="J", options={"dry_run": True}) == [
        *head, "cast-voices", "--job", "J", "--dry-run", *tail,
    ]
    assert runner.build_argv("synth", job_id="J") == [*head, "synth", "J", *tail]
    assert runner.build_argv("master", job_id="J", options={"skip_proof": True}) == [
        *head, "master", "J", "--skip-proof", *tail,
    ]
    assert runner.build_argv("ingest", source="b.epub", title="T") == [
        *head, "ingest", "b.epub", "--title", "T", *tail,
    ]
    with pytest.raises(TaskError):
        runner.build_argv("resume")
    with pytest.raises(TaskError):
        runner.build_argv("rm -rf", job_id="J")


def test_ui_ingest_runs_cli_and_activates_new_project(tmp_path: Path) -> None:
    import sys
    import urllib.request

    from smartnarrator.proof.server import ProofHandler

    work = tmp_path / "work"
    server, base = _start_server(None, work)
    try:
        req = urllib.request.Request(
            base + "/api/projects/ingest",
            data="Chapter 1\n\nFresh manuscript.\n".encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "fresh%20book.txt",
                "X-Title": "Fresh",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
        runner = ProofHandler.tasks
        assert runner is not None and runner.python == sys.executable
        task = runner.wait(timeout=120)
        assert task is not None and task.status == "succeeded", "\n".join(task.lines)
        assert task.result_job_id
        code, data = _call(base, "/api/projects")
        assert data["active"] == task.result_job_id
        assert [p["title"] for p in data["projects"]] == ["Fresh"]
        code, status = _call(base, "/api/tasks/current?tail=5")
        assert status["current"]["status"] == "succeeded"
        assert Path(status["current"]["log_path"]).is_file()
    finally:
        server.shutdown()
        server.server_close()
