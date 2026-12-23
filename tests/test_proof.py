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


# ---------------------------------------------------------------- run history


def test_summarize_failure_picks_the_useful_line() -> None:
    from smartnarrator.proof.tasks import summarize_failure

    tb = ["Traceback (most recent call last):", '  File "x.py", line 3, in <module>', "ValueError: boom"]
    assert summarize_failure(["start", *tb], "failed") == "ValueError: boom"
    assert "refused" in summarize_failure(["ok", "connection refused by host", "done"], "failed")
    assert summarize_failure(["a", "b"], "failed") == "b"
    assert summarize_failure([], "failed") == "no output"
    assert summarize_failure(["x"], "succeeded") == ""
    assert summarize_failure(["x"], "running") == ""
    assert "Cancelled" in summarize_failure(["x"], "cancelled")


def test_project_stage_labels() -> None:
    from smartnarrator.proof.service import _project_stage

    assert _project_stage("completed", 9, 9, 0, 5, 5, 5) == "Mastered"
    assert _project_stage("pending", 0, 0, 0, 0, 0, 0) == "Ingested"
    assert _project_stage("partial", 4, 3, 1, 0, 0, 0).startswith("Analysis: 1 chunk")
    assert _project_stage("running", 4, 0, 0, 0, 0, 0) == "Needs analysis"
    assert _project_stage("running", 4, 2, 0, 0, 0, 0) == "Analyzing (2/4)"
    assert _project_stage("awaiting_review", 4, 4, 0, 10, 0, 0) == "Ready to cast & synth"
    assert _project_stage("awaiting_review", 4, 4, 0, 10, 6, 0) == "Synthesizing (6/10)"
    assert _project_stage("awaiting_review", 4, 4, 0, 10, 10, 3) == "Proofing (3/10)"
    assert _project_stage("awaiting_review", 4, 4, 0, 10, 10, 10) == "Ready to master"


def test_run_history_records_failures_and_serves_logs(tmp_path: Path) -> None:
    from smartnarrator.proof.server import ProofHandler

    first, work = _seed(tmp_path)
    server, base = _start_server(None, work)
    try:
        code, projects = _call(base, "/api/projects")
        summary = next(p for p in projects["projects"] if p["job_id"] == first)
        assert summary["last_run"] is None and summary["needs_attention"] is False
        assert summary["stage"]

        # A run against this project that fails (unknown action arguments make the CLI exit non-zero).
        code, data = _call(base, "/api/tasks", {"action": "resume", "job_id": first, "options": {}})
        assert code == 200
        task = ProofHandler.tasks.wait(timeout=120)
        assert task is not None and task.status in {"failed", "succeeded"}

        code, runs = _call(base, f"/api/runs?job_id={first}")
        assert code == 200 and len(runs["runs"]) == 1
        rec = runs["runs"][0]
        assert rec["id"] == task.id and rec["action"] == "resume" and rec["job_id"] == first
        assert rec["status"] == task.status and rec["log_name"].endswith(".log")
        assert rec["duration_s"] is not None and rec["duration_s"] >= 0
        if task.status == "failed":
            assert rec["error"]

        code, glob = _call(base, "/api/runs?limit=5")
        assert [r["id"] for r in glob["runs"]][:1] == [task.id]

        code, log = _call(base, "/api/runs/log?name=" + rec["log_name"])
        assert code == 200 and log["lines"][0].startswith("$ ")

        # The log endpoint only serves files from _ui_logs.
        for bad in ("../pipeline.db", "..%2Fsecret.log", "nope.log", ""):
            code, err = _call(base, "/api/runs/log?name=" + bad)
            assert code == 400 and err["ok"] is False
        code, err = _call(base, "/api/runs?job_id=..%2F..")
        assert code == 400

        # The project summary carries its latest run.
        code, projects = _call(base, "/api/projects")
        summary = next(p for p in projects["projects"] if p["job_id"] == first)
        assert summary["last_run"]["id"] == task.id
        assert summary["needs_attention"] is (task.status == "failed")
    finally:
        server.shutdown()
        server.server_close()


def test_failed_ingest_without_project_is_still_recorded(tmp_path: Path) -> None:
    import urllib.request

    from smartnarrator.proof.server import ProofHandler

    work = tmp_path / "work"
    server, base = _start_server(None, work)
    try:
        # An .epub that is not a real epub: ingest fails before any project exists.
        req = urllib.request.Request(
            base + "/api/projects/ingest",
            data=b"definitely not a zip",
            method="POST",
            headers={"Content-Type": "application/octet-stream", "X-Filename": "broken.epub"},
        )
        urllib.request.urlopen(req, timeout=10).read()
        task = ProofHandler.tasks.wait(timeout=120)
        assert task is not None and task.status == "failed"
        code, glob = _call(base, "/api/runs")
        assert len(glob["runs"]) == 1
        rec = glob["runs"][0]
        assert rec["status"] == "failed" and rec["job_id"] is None and rec["error"]
        assert (work / "_ui_logs" / rec["log_name"]).is_file()
        # No project directory was created for it.
        code, projects = _call(base, "/api/projects")
        assert projects["projects"] == []
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- rename / archive / delete


def test_rename_archive_and_delete_projects(tmp_path: Path) -> None:
    import time

    first, work = _seed(tmp_path)
    second = _ingest_second(work, tmp_path)
    now = time.time()
    _set_activity(work, first, now)
    _set_activity(work, second, now - 600)

    server, base = _start_server(None, work)
    try:
        # rename
        code, data = _call(base, "/api/projects/rename", {"job_id": second, "title": "  Renamed  "})
        assert code == 200
        assert {p["job_id"]: p["title"] for p in data["projects"]}[second] == "Renamed"
        code, data = _call(base, "/api/projects/rename", {"job_id": second, "title": " "})
        assert code == 400

        # archive the active project: it stays active and listed, flagged archived
        code, data = _call(base, "/api/projects/archive", {"job_id": first, "archived": True})
        assert code == 200 and data["active"] == first
        flags = {p["job_id"]: p["archived"] for p in data["projects"]}
        assert flags == {first: True, second: False}
        assert (work / first / "archived.json").is_file()
        assert (work / first / "pipeline.db").is_file()  # nothing moved
        from smartnarrator.proof.service import default_project_id, list_projects

        assert default_project_id(work_dir=work) == second
        assert [p["job_id"] for p in list_projects(work_dir=work, include_archived=False)] == [second]
        # unarchive
        code, data = _call(base, "/api/projects/archive", {"job_id": first, "archived": False})
        assert not (work / first / "archived.json").exists()
        assert all(not p["archived"] for p in data["projects"])

        # disk usage for the confirmation dialog
        code, info = _call(base, f"/api/projects/info?job_id={second}")
        assert code == 200 and info["files"] >= 2 and info["bytes"] > 0

        # delete needs the job id as confirmation
        code, err = _call(base, "/api/projects/delete", {"job_id": first, "confirm": "yes"})
        assert code == 400 and "not confirmed" in err["error"]
        assert (work / first).is_dir()

        # deleting the active project switches to the next one
        code, data = _call(base, "/api/projects/delete", {"job_id": first, "confirm": first})
        assert code == 200 and data["result"]["deleted"] is True
        assert not (work / first).exists()
        assert data["active"] == second
        assert [p["job_id"] for p in data["projects"]] == [second]
        code, job = _call(base, "/api/job")
        assert job["job_id"] == second

        code, err = _call(base, "/api/projects/delete", {"job_id": first, "confirm": first})
        assert code == 400 and "unknown project" in err["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_project_actions_reject_paths_outside_work(tmp_path: Path) -> None:
    from smartnarrator.proof.service import ProofError, delete_project, project_dir

    first, work = _seed(tmp_path)
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "pipeline.db").write_text("x", encoding="utf-8")
    for bad in ("../precious", "..", "_ui_logs", "_uploads", "", ".", f"{first}/../../precious"):
        with pytest.raises(ProofError):
            project_dir(bad, work_dir=work)
        with pytest.raises(ProofError):
            delete_project(bad, bad, work_dir=work)
    assert (outside / "pipeline.db").is_file()


def test_delete_refused_while_a_command_runs_for_that_project(tmp_path: Path) -> None:
    from smartnarrator.proof.server import ProofHandler
    from smartnarrator.proof.tasks import CliTaskRunner

    first, work = _seed(tmp_path)
    server, base = _start_server(None, work)
    try:
        import sys

        runner = CliTaskRunner(work_root=work, work_dir=str(work))
        ProofHandler.tasks = runner
        # A long-lived stand-in process registered as a "resume" of this project.
        runner.build_argv = lambda *a, **k: [sys.executable, "-c", "import time; time.sleep(30)"]  # type: ignore[method-assign]
        runner.start("resume", job_id=first)
        try:
            code, err = _call(base, "/api/projects/delete", {"job_id": first, "confirm": first})
            assert code == 409 and "still running" in err["error"]
            assert (work / first).is_dir()
        finally:
            runner.cancel()
            runner.wait(timeout=30)
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Voices tab: casting spec / lock / choose take
# ---------------------------------------------------------------------------


def _casting_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, takes: int = 2):
    """Seeded job + narrator casting.json and rendered takes under tmp_path/voices."""
    from smartnarrator.voices.casting import (
        CASTING_FORMAT,
        CASTING_VERSION,
        casting_path,
        list_cast_slots,
        save_casting,
    )

    job_id, work = _seed(tmp_path)
    monkeypatch.chdir(tmp_path)
    conn = connect(work / job_id / "pipeline.db")
    slot = next(s for s in list_cast_slots(conn, job_id) if s.is_narrator)
    conn.close()
    path = casting_path(Path("voices"), slot.slot_slug)
    cand = path.parent / "candidates"
    cand.mkdir(parents=True)
    take_rows = []
    for n in range(1, takes + 1):
        wav = cand / f"take_{n}.wav"
        write_silent_wav(wav, duration_ms=100 * n, sample_rate=22050)
        take_rows.append({"take": n, "path": str(wav.resolve()), "ok": True, "seed": n, "duration_ms": 100 * n})
    spec = {
        "slot_type": slot.slot_type,
        "age_gender": "male, mid-50s",
        "pitch_timbre": "low pitch, slightly gravelly and dry",
        "accent_diction": "general American English, crisp diction",
        "pace_cadence": "slow, measured pace with brief pauses",
        "emotional_baseline": "calm, steady, and composed",
        "voice_design_prompt": (
            "A man in his mid-50s with a low, slightly gravelly voice, general American "
            "accent, crisp diction, and a slow, measured pace."
        ),
        "sample_line": (
            "We have a great deal of ground to cover before the board meets this afternoon. "
            "The house was quiet, and the lamps burned low along the hall."
        ),
        "rationale": "Low rumbling voice suggests a low gravelly register.",
    }
    save_casting(
        path,
        {
            "format": CASTING_FORMAT,
            "version": CASTING_VERSION,
            "job_id": job_id,
            "entity_key": slot.entity_key,
            "slot_type": slot.slot_type,
            "slot_slug": slot.slot_slug,
            "spec": spec,
            "forge": {"takes": take_rows},
            "is_user_locked": False,
        },
    )
    return job_id, work, slot, path


def _voice_version(work: Path, job_id: str, character_id: str) -> int:
    conn = connect(work / job_id / "pipeline.db")
    try:
        row = conn.execute(
            """
            SELECT vp.version FROM voice_profiles vp
            JOIN voice_assignments va ON va.voice_profile_id = vp.id
            WHERE va.job_id = ? AND va.character_id = ?
            """,
            (job_id, character_id),
        ).fetchone()
        return int(row["version"])
    finally:
        conn.close()


def test_list_cast_reports_slot_stage_and_takes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from smartnarrator.proof.service import list_cast

    job_id, work, slot, _path = _casting_fixture(tmp_path, monkeypatch)
    narr = next(c for c in list_cast(job_id, work_dir=work) if c["entity_key"] == slot.entity_key)
    assert narr["slot"]["slug"] == slot.slot_slug
    assert narr["slot"]["stage"] == "takes_ready"
    assert narr["beat_count"] == 1
    cast = narr["casting"]
    assert cast["validation"] == {"errors": [], "warnings": []}
    assert [t["take"] for t in cast["takes"]] == [1, 2]
    assert not any(t["is_current"] for t in cast["takes"])


def test_update_casting_spec_validates_and_respects_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from smartnarrator.proof.service import set_casting_lock, update_casting_spec

    job_id, work, slot, path = _casting_fixture(tmp_path, monkeypatch)
    new_line = (
        "The ledger does not lie, and neither do I. Bring me the second volume, "
        "and we will settle this before supper."
    )
    out = update_casting_spec(
        job_id, slot.entity_key, {"sample_line": f"  {new_line}\n "}, work_dir=work
    )
    assert out["changed"] is True
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["spec"]["sample_line"] == new_line and doc["edited_at"]

    with pytest.raises(ProofError, match="not saved"):
        update_casting_spec(job_id, slot.entity_key, {"sample_line": "Hi."}, work_dir=work)
    with pytest.raises(ProofError, match="empty"):
        update_casting_spec(job_id, slot.entity_key, {"voice_design_prompt": "  "}, work_dir=work)
    assert json.loads(path.read_text(encoding="utf-8"))["spec"]["sample_line"] == new_line

    set_casting_lock(job_id, slot.entity_key, True, work_dir=work)
    assert json.loads(path.read_text(encoding="utf-8"))["is_user_locked"] is True
    with pytest.raises(ProofError, match="locked"):
        update_casting_spec(job_id, slot.entity_key, {"sample_line": new_line + " Now."}, work_dir=work)
    set_casting_lock(job_id, slot.entity_key, False, work_dir=work)
    assert json.loads(path.read_text(encoding="utf-8"))["is_user_locked"] is False


def test_choose_take_copies_neutral_backs_up_and_bumps_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from smartnarrator.proof.service import choose_casting_take, list_cast, set_casting_lock

    job_id, work, slot, path = _casting_fixture(tmp_path, monkeypatch)
    cand = path.parent / "candidates"
    neutral = path.parent / "neutral.wav"

    first = choose_casting_take(job_id, slot.entity_key, str(cand / "take_1.wav"), work_dir=work)
    assert first["take"] == 1 and first["audio_changed"] and first["previous_neutral"] is None
    assert neutral.read_bytes() == (cand / "take_1.wav").read_bytes()
    v1 = _voice_version(work, job_id, slot.character_id)

    second = choose_casting_take(job_id, slot.entity_key, str(cand / "take_2.wav"), work_dir=work)
    assert second["take"] == 2 and second["previous_neutral"]
    assert Path(second["previous_neutral"]).read_bytes() == (cand / "take_1.wav").read_bytes()
    assert neutral.read_bytes() == (cand / "take_2.wav").read_bytes()
    assert _voice_version(work, job_id, slot.character_id) > v1
    assert json.loads(path.read_text(encoding="utf-8"))["chosen"]["take"] == 2

    narr = next(c for c in list_cast(job_id, work_dir=work) if c["entity_key"] == slot.entity_key)
    assert narr["slot"]["stage"] == "voice_chosen" and narr["slot"]["primary_in_slot"]
    assert [t["take"] for t in narr["casting"]["takes"] if t["is_current"]] == [2]

    v2 = _voice_version(work, job_id, slot.character_id)
    again = choose_casting_take(job_id, slot.entity_key, str(cand / "take_2.wav"), work_dir=work)
    assert again["audio_changed"] is False
    assert _voice_version(work, job_id, slot.character_id) == v2

    outside = tmp_path / "evil.wav"
    write_silent_wav(outside, duration_ms=50, sample_rate=22050)
    with pytest.raises(ProofError, match="candidates"):
        choose_casting_take(job_id, slot.entity_key, str(outside), work_dir=work)
    with pytest.raises(ProofError, match="not found"):
        choose_casting_take(job_id, slot.entity_key, str(cand / "take_9.wav"), work_dir=work)

    set_casting_lock(job_id, slot.entity_key, True, work_dir=work)
    with pytest.raises(ProofError, match="locked"):
        choose_casting_take(job_id, slot.entity_key, str(cand / "take_1.wav"), work_dir=work)


def test_casting_endpoints_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.parse import quote

    job_id, work, slot, path = _casting_fixture(tmp_path, monkeypatch)
    server, base = _start_server(job_id, work)
    try:
        key = quote(slot.entity_key, safe="")
        code, data = _call(base, f"/api/cast/{key}/lock", {"locked": True})
        assert code == 200 and data["locked"] is True
        code, err = _call(base, f"/api/cast/{key}/spec", {"sample_line": "Too short."})
        assert code == 400 and "locked" in err["error"]
        code, _ = _call(base, f"/api/cast/{key}/lock", {"locked": False})
        code, err = _call(base, f"/api/cast/{key}/spec", {"sample_line": "Too short."})
        assert code == 400 and "not saved" in err["error"]
        take = str(path.parent / "candidates" / "take_1.wav")
        code, data = _call(base, f"/api/cast/{key}/choose-take", {"path": take})
        assert code == 200 and data["take"] == 1
        code, err = _call(base, "/api/cast/nobody/lock", {"locked": True})
        assert code == 400 and "no cast slot" in err["error"]
    finally:
        server.shutdown()
        server.server_close()



# ---------------------------------------------------------------------------
# Proof tab: re-run the director on one beat
# ---------------------------------------------------------------------------


class _FakeDirector:
    """Stands in for HttpLlmClient: answers the director request it is sent."""

    answer_speaker = "sylvester"
    requests: list[dict] = []

    def __init__(self, *_a, **_k) -> None:  # noqa: D401
        pass

    def with_overrides(self, **_k):
        return self

    def chat(self, *, messages, response_format=None):
        import json as _json

        from smartnarrator.llm.client import LlmResponse

        request = _json.loads(messages[-1]["content"])
        type(self).requests.append(request)
        out = {
            "resolutions": [
                {
                    "span_id": t["span_id"],
                    "speaker_id": self.answer_speaker,
                    "confidence": "medium",
                    "evidence": "answers Jenny's question",
                    "mood": "curt",
                    "pace": "fast",
                    "intensity": "high",
                    "whisper": False,
                    "shout": False,
                    "hesitation": True,
                }
                for t in request["targets"]
            ],
            "moods": [],
        }
        return LlmResponse(content=_json.dumps(out), raw={})


def _dialogue_job(tmp_path: Path):
    from smartnarrator.analysis import registry as reg
    from smartnarrator.proof.service import _open_job

    cfg = load_config(Path("config.example.yaml"))
    src = tmp_path / "book.txt"
    src.write_text(
        'Chapter 1\n\n"Where were you?" Jenny asked. "Out," said Sylvester, "late."\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=cfg, work_dir=work)
    job_id = summary["job_id"]
    _cfg, _root, conn, logger = _open_job(job_id, work_dir=work)
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    reg.upsert_characters(
        conn,
        logger,
        job_id,
        [
            {
                "entity_key": k,
                "canonical_name": k.title(),
                "aliases": [k.title()],
                "inferred_gender": "unknown",
                "age_bracket": "unknown",
                "accent_cues": [],
                "vocal_traits": [],
                "speaks_audible_dialogue": True,
                "voices_chapter_narration": False,
                "match_prior_id": None,
            }
            for k in ("jenny", "sylvester")
        ],
    )
    ids = {
        r["entity_key"]: r["id"]
        for r in conn.execute("SELECT id, entity_key FROM characters WHERE job_id = ?", (job_id,))
    }

    def add(order: int, kind: str, key: str, a: int, b: int) -> str:
        bid = new_id()
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, delivery_notes, pause_after_ms, status,
                content_hash, proof_ok, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 0, 'PENDING', NULL, 0, 0)
            """,
            (bid, job_id, chunk["chapter_id"], chunk["id"], order, kind, ids[key], key,
             a, b, source[a:b], source[a:b]),
        )
        return bid

    q1 = source.index('"Where')
    q2 = source.index('"Out')
    narration = add(0, "narration", "narrator", q1 + len('"Where were you?"'), q2)
    target = add(1, "dialogue", "jenny", q2, source.index("late.") + len("late.\""))
    conn.close()
    return job_id, work, narration, target


def test_redirect_beat_proposes_without_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from smartnarrator.proof import director as proof_director
    from smartnarrator.proof.service import get_beat

    job_id, work, narration, target = _dialogue_job(tmp_path)
    monkeypatch.setattr(proof_director, "HttpLlmClient", _FakeDirector)
    _FakeDirector.requests = []

    out = proof_director.redirect_beat(
        job_id, target, "Sylvester is answering Jenny", work_dir=work
    )
    assert out["current"]["speaker_entity_key"] == "jenny"
    assert out["proposal"] == {
        "speaker_entity_key": "sylvester",
        "tenor_mood_tone": "curt",
        "delivery_notes": {
            "pace": "fast", "intensity": "high",
            "whisper": False, "shout": False, "hesitation": True,
        },
    }
    assert out["spans"] and out["spans"][0]["proposed"]["speaker_name"].lower() == "sylvester"
    assert out["speakers_disagree"] is False and out["note"] == "Sylvester is answering Jenny"

    req = _FakeDirector.requests[0]
    assert req["note"] == "Sylvester is answering Jenny"
    assert req["mood_only"] == [] and len(req["targets"]) == len(out["spans"])
    assert {"sylvester", "jenny", "narrator", "unknown"} <= {c["id"] for c in req["cast"]}

    # A preview never touches the beat.
    after = get_beat(job_id, target, work_dir=work)
    assert after["speaker_label"] == "jenny" and not after["tenor_mood_tone"]

    with pytest.raises(ProofError, match="narration"):
        proof_director.redirect_beat(job_id, narration, work_dir=work)
    with pytest.raises(ProofError, match="not found"):
        proof_director.redirect_beat(job_id, "nope", work_dir=work)


def test_redirect_beat_rejects_speakers_outside_the_cast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from smartnarrator.proof import director as proof_director

    job_id, work, _narration, target = _dialogue_job(tmp_path)
    monkeypatch.setattr(proof_director, "HttpLlmClient", _FakeDirector)
    monkeypatch.setattr(_FakeDirector, "answer_speaker", "bigfoot")
    with pytest.raises(ProofError, match="director call failed"):
        proof_director.redirect_beat(job_id, target, work_dir=work)


def test_redirect_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from smartnarrator.proof import director as proof_director

    job_id, work, narration, target = _dialogue_job(tmp_path)
    monkeypatch.setattr(proof_director, "HttpLlmClient", _FakeDirector)
    monkeypatch.setattr(_FakeDirector, "answer_speaker", "sylvester")
    server, base = _start_server(job_id, work)
    try:
        code, data = _call(base, f"/api/beats/{target}/redirect", {"note": "hi"})
        assert code == 200 and data["proposal"]["speaker_entity_key"] == "sylvester"
        code, err = _call(base, f"/api/beats/{narration}/redirect", {})
        assert code == 400 and "narration" in err["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_redirect_accepts_object_shaped_resolutions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json

    from smartnarrator.llm.client import LlmResponse
    from smartnarrator.proof import director as proof_director

    class Sloppy(_FakeDirector):
        def chat(self, *, messages, response_format=None):
            request = _json.loads(messages[-1]["content"])
            body = {
                "resolutions": {
                    t["span_id"]: {
                        "span_id": t["span_id"], "speaker_id": "sylvester", "confidence": "high",
                        "evidence": "reply", "mood": "dry", "pace": "slow", "intensity": "low",
                        "whisper": False, "shout": False, "hesitation": False,
                    }
                    for t in request["targets"]
                },
                "moods": {},
            }
            return LlmResponse(content=_json.dumps(body), raw={})

    job_id, work, _n, target = _dialogue_job(tmp_path)
    monkeypatch.setattr(proof_director, "HttpLlmClient", Sloppy)
    out = proof_director.redirect_beat(job_id, target, work_dir=work)
    assert out["proposal"]["speaker_entity_key"] == "sylvester"
