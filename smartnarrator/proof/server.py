"""Local HTTP server for the proof studio."""

from __future__ import annotations

import json
import mimetypes
import tempfile
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from smartnarrator.proof import agent as proof_agent
from smartnarrator.proof import acting_director
from smartnarrator.proof import director as proof_director
from smartnarrator.proof import service as proof_service
from smartnarrator.proof import voice_coach
from smartnarrator.proof.tasks import (
    LOG_DIR,
    RUNS_FILE,
    INGEST_SUFFIXES,
    CliTask,
    CliTaskRunner,
    TaskBusy,
    TaskError,
    read_run_log,
    read_runs,
    tail_events,
)

APP_DIR = Path(__file__).with_name("app")
# Endpoints that work without an active project.
_PROJECT_FREE_PREFIXES = ("/api/projects", "/api/tasks", "/api/runs", "/api/import/project")
_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_CASTING_ACTIONS = ("spec", "lock", "choose-take", "compile")


class ProofHandler(BaseHTTPRequestHandler):
    job_id: str = ""
    config_path: str | None = None
    work_dir: str | None = None
    tasks: CliTaskRunner | None = None

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(
        self,
        code: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(code, raw, "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def _read_raw(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        if self.config_path:
            kw["config_path"] = self.config_path
        if self.work_dir:
            kw["work_dir"] = self.work_dir
        return kw

    def _work_root(self) -> Path:
        return proof_service.work_root(config_path=self.config_path, work_dir=self.work_dir)

    def _require_job(self, path: str) -> None:
        if not path.startswith("/api/") or path.startswith(_PROJECT_FREE_PREFIXES):
            return
        if not ProofHandler.job_id:
            raise proof_service.ProofError(
                "no project selected - pick one in the project menu or ingest a manuscript"
            )

    def _task_runner(self) -> CliTaskRunner:
        if ProofHandler.tasks is None:
            ProofHandler.tasks = CliTaskRunner(
                work_root=self._work_root(),
                config_path=self.config_path,
                work_dir=self.work_dir,
                on_finish=_on_task_finished,
            )
        return ProofHandler.tasks

    def _projects_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "active": ProofHandler.job_id or None,
            "work_dir": str(self._work_root()),
            "projects": proof_service.list_projects(**self._kwargs()),
        }

    def _get_projects_or_tasks(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path == "/api/projects":
            self._json(200, self._projects_payload())
            return True
        if path == "/api/projects/info":
            job_id = (qs.get("job_id") or [""])[0]
            self._json(200, {"ok": True, **proof_service.project_disk_usage(job_id, **self._kwargs())})
            return True
        if path == "/api/runs":
            # Finished CLI runs, newest first: one project's, or every run (job_id omitted).
            job_id = (qs.get("job_id") or [""])[0].strip()
            limit = max(1, min(200, int((qs.get("limit") or ["30"])[0] or 30)))
            root = self._work_root()
            if job_id:
                if Path(job_id).name != job_id:
                    raise proof_service.ProofError("invalid job_id")
                runs = read_runs(root / job_id / RUNS_FILE, limit)
            else:
                runs = read_runs(root / LOG_DIR / RUNS_FILE, limit)
            self._json(200, {"ok": True, "job_id": job_id or None, "runs": runs})
            return True
        if path == "/api/runs/log":
            name = (qs.get("name") or [""])[0]
            tail = max(1, min(20000, int((qs.get("tail") or ["2000"])[0] or 2000)))
            self._json(200, {"ok": True, **read_run_log(self._work_root(), name, tail)})
            return True
        if path == "/api/tasks/current":
            tail = int((qs.get("tail") or ["200"])[0] or 200)
            events = []
            if ProofHandler.job_id:
                events = tail_events(
                    self._work_root() / ProofHandler.job_id,
                    int((qs.get("events") or ["30"])[0] or 30),
                )
            self._json(
                200,
                {
                    "ok": True,
                    "active": ProofHandler.job_id or None,
                    **self._task_runner().status(tail),
                    "events": events,
                },
            )
            return True
        return False

    def _post_projects_or_tasks(self, path: str) -> bool:
        if path == "/api/projects/select":
            body = self._read_json()
            job_id = str(body.get("job_id") or "").strip()
            known = {p["job_id"] for p in proof_service.list_projects(**self._kwargs())}
            if job_id not in known:
                raise proof_service.ProofError(f"unknown project: {job_id or '(empty)'}")
            ProofHandler.job_id = job_id
            self._json(200, self._projects_payload())
            return True
        if path == "/api/projects/rename":
            body = self._read_json()
            result = proof_service.rename_project(
                str(body.get("job_id") or ""), str(body.get("title") or ""), **self._kwargs()
            )
            self._json(200, {**self._projects_payload(), "result": result})
            return True
        if path == "/api/projects/archive":
            body = self._read_json()
            result = proof_service.set_project_archived(
                str(body.get("job_id") or ""), bool(body.get("archived", True)), **self._kwargs()
            )
            self._json(200, {**self._projects_payload(), "result": result})
            return True
        if path == "/api/projects/delete":
            body = self._read_json()
            job_id = str(body.get("job_id") or "")
            runner = ProofHandler.tasks
            if runner is not None and runner.running_job() == job_id:
                raise TaskBusy("a command is still running for this project; cancel it first")
            result = proof_service.delete_project(
                job_id, str(body.get("confirm") or ""), **self._kwargs()
            )
            if ProofHandler.job_id == job_id:
                ProofHandler.job_id = proof_service.default_project_id(**self._kwargs()) or ""
            self._json(200, {**self._projects_payload(), "result": result})
            return True
        if path == "/api/projects/ingest":
            name = Path(unquote(self.headers.get("X-Filename") or "")).name
            if not name.lower().endswith(INGEST_SUFFIXES):
                raise proof_service.ProofError(
                    "manuscript must be one of: " + ", ".join(INGEST_SUFFIXES)
                )
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise proof_service.ProofError("empty upload")
            if length > _MAX_UPLOAD_BYTES:
                raise proof_service.ProofError("manuscript too large (200 MB max)")
            upload_dir = self._work_root() / "_uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            dest = upload_dir / name
            dest.write_bytes(self.rfile.read(length))
            title = unquote(self.headers.get("X-Title") or "").strip() or None
            task = self._task_runner().start(
                "ingest", source=str(dest.resolve()), title=title
            )
            self._json(200, {"ok": True, "task": task.snapshot(50)})
            return True
        if path == "/api/tasks":
            body = self._read_json()
            action = str(body.get("action") or "")
            task = self._task_runner().start(
                action,
                job_id=str(body.get("job_id") or ProofHandler.job_id or "") or None,
                options=body.get("options") if isinstance(body.get("options"), dict) else {},
            )
            self._json(200, {"ok": True, "task": task.snapshot(50)})
            return True
        if path == "/api/tasks/cancel":
            self._json(200, {"ok": True, "cancelled": self._task_runner().cancel()})
            return True
        return False

    def _send_file_download(self, path: Path, download_name: str, content_type: str) -> None:
        raw = path.read_bytes()
        self._send(
            200,
            raw,
            content_type,
            extra_headers={
                "Content-Disposition": f'attachment; filename="{download_name}"'
            },
        )

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path in {"/", "/index.html"}:
                html = (APP_DIR / "index.html").read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
                return
            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                fp = (APP_DIR / rel).resolve()
                if not str(fp).startswith(str(APP_DIR.resolve())) or not fp.is_file():
                    self._json(404, {"ok": False, "error": "not found"})
                    return
                ctype, _ = mimetypes.guess_type(str(fp))
                self._send(200, fp.read_bytes(), ctype or "application/octet-stream")
                return
            if self._get_projects_or_tasks(path, qs):
                return
            self._require_job(path)
            if path == "/api/job":
                data = proof_service.list_beats(self.job_id, **self._kwargs())
                data["cast"] = proof_service.list_cast(self.job_id, **self._kwargs())
                self._json(200, {"ok": True, **data})
                return
            if path == "/api/cast":
                self._json(
                    200,
                    {"ok": True, "cast": proof_service.list_cast(self.job_id, **self._kwargs())},
                )
                return
            if path == "/api/voices":
                self._json(
                    200,
                    {"ok": True, **proof_service.list_voice_library(self.job_id, **self._kwargs())},
                )
                return
            if path == "/api/director-audit":
                self._json(
                    200,
                    {"ok": True, **proof_director.get_director_audit(self.job_id, **self._kwargs())},
                )
                return
            if path == "/api/voices/ref":
                ref = (qs.get("path") or [None])[0]
                if not ref:
                    raise proof_service.ProofError("path query required")
                wav = proof_service.reference_wav_path(
                    self.job_id, ref, **self._kwargs()
                )
                self._send(200, wav.read_bytes(), "audio/wav")
                return
            if path == "/api/script":
                data = proof_service.get_acting_script(self.job_id, **self._kwargs())
                if (qs.get("download") or ["0"])[0] in {"1", "true", "yes"}:
                    body = data["text"].encode("utf-8")
                    self._send(
                        200,
                        body,
                        "text/plain; charset=utf-8",
                        extra_headers={
                            "Content-Disposition": (
                                f'attachment; filename="{data["filename"]}"'
                            )
                        },
                    )
                    return
                self._json(200, {"ok": True, **data})
                return
            if path == "/api/export/project":
                zpath = proof_service.export_project(self.job_id, **self._kwargs())
                self._send_file_download(
                    zpath, zpath.name, "application/zip"
                )
                return
            if path == "/api/export/voices":
                zpath = proof_service.export_voices(self.job_id, **self._kwargs())
                self._send_file_download(
                    zpath, zpath.name, "application/zip"
                )
                return
            if path == "/api/audiobook":
                from smartnarrator.config import load_config

                cfg = load_config(self.config_path)
                root = Path(self.work_dir) if self.work_dir else Path(cfg.paths.work_dir)
                mp3 = root / self.job_id / "masters" / "book.mp3"
                if not mp3.is_file():
                    raise proof_service.ProofError("audiobook MP3 not built yet")
                self._send_file_download(mp3, mp3.name, "audio/mpeg")
                return
            if path.startswith("/api/beats/") and "/takes/" in path:
                beat_id, _, name = path[len("/api/beats/") :].partition("/takes/")
                wav = voice_coach.take_wav(self.job_id, beat_id, name.removesuffix(".wav"), **self._kwargs())
                self._send(200, wav.read_bytes(), "audio/wav")
                return
            if path.startswith("/api/beats/") and path.endswith("/audio"):
                beat_id = path[len("/api/beats/") : -len("/audio")]
                wav = proof_service.wav_path_for_beat(self.job_id, beat_id, **self._kwargs())
                self._send(200, wav.read_bytes(), "audio/wav")
                return
            if path.startswith("/api/beats/"):
                beat_id = path[len("/api/beats/") :]
                self._json(
                    200,
                    {
                        "ok": True,
                        "beat": proof_service.get_beat(self.job_id, beat_id, **self._kwargs()),
                    },
                )
                return
            self._json(404, {"ok": False, "error": "not found"})
        except (proof_service.ProofError, TaskError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})

    def do_PATCH(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            self._require_job(path)
            body = self._read_json()
            kw = self._kwargs()
            if path == "/api/job":
                title = body.get("title")
                if title is None:
                    raise proof_service.ProofError("title required")
                result = proof_service.update_job_title(self.job_id, str(title), **kw)
                self._json(200, {"ok": True, **result})
                return
            self._json(404, {"ok": False, "error": "not found"})
        except (proof_service.ProofError, TaskError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            kw = self._kwargs()
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if self._post_projects_or_tasks(path):
                return
            self._require_job(path)

            if path in {"/api/import/project", "/api/import/voices"}:
                raw = self._read_raw()
                if not raw:
                    raise proof_service.ProofError("empty upload")
                suffix = ".smartnarrator.zip" if path.endswith("project") else "_voices.zip"
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp.write(raw)
                    tmp_path = Path(tmp.name)
                try:
                    if path.endswith("project"):
                        result = proof_service.import_project(tmp_path, **kw)
                        # Switch studio to imported job when successful
                        if result.get("job_id"):
                            ProofHandler.job_id = result["job_id"]
                    else:
                        result = proof_service.import_voices(
                            self.job_id, tmp_path, **kw
                        )
                    self._json(200, {"ok": True, **result})
                finally:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return

            body = self._read_json() if ctype != "application/zip" else {}
            if path.startswith("/api/beats/") and path.endswith("/patch"):
                beat_id = path[len("/api/beats/") : -len("/patch")]
                beat = proof_service.patch_beat(
                    self.job_id,
                    beat_id,
                    speaker_entity_key=body.get("speaker_entity_key"),
                    tts_ready_text=body.get("tts_ready_text"),
                    tenor_mood_tone=body.get("tenor_mood_tone"),
                    delivery_notes=body.get("delivery_notes"),
                    acting=body.get("acting"),
                    pause_after_ms=body.get("pause_after_ms"),
                    **kw,
                )
                self._json(200, {"ok": True, "beat": beat})
                return
            if path.startswith("/api/beats/") and path.endswith("/resynth"):
                beat_id = path[len("/api/beats/") : -len("/resynth")]
                beat = proof_service.resynth_beat(self.job_id, beat_id, **kw)
                self._json(200, {"ok": True, "beat": beat})
                return
            if path.startswith("/api/beats/") and path.endswith("/ok"):
                beat_id = path[len("/api/beats/") : -len("/ok")]
                beat = proof_service.mark_proof_ok(
                    self.job_id, beat_id, ok=bool(body.get("ok", True)), **kw
                )
                self._json(200, {"ok": True, "beat": beat})
                return
            if path.startswith("/api/beats/") and path.endswith("/redirect"):
                beat_id = path[len("/api/beats/") : -len("/redirect")]
                result = proof_director.redirect_beat(
                    self.job_id, beat_id, str(body.get("note") or ""), **kw
                )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/beats/") and path.endswith("/acting-suggest"):
                beat_id = path[len("/api/beats/") : -len("/acting-suggest")]
                result = acting_director.direct_beat(
                    self.job_id, beat_id, str(body.get("hint") or ""), **kw
                )
                self._json(200, {"ok": True, **result})
                return
            voice_routes = {
                "/acting-voice": voice_coach.talk_to_director,
                "/acting-simulate": voice_coach.simulate,
            }
            suffix = next((r for r in voice_routes if path.endswith(r)), None)
            if path.startswith("/api/beats/") and suffix:
                beat_id = path[len("/api/beats/") : -len(suffix)]
                result = voice_routes[suffix](self.job_id, beat_id, str(body.get("audio_b64") or ""), **kw)
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/beats/") and path.endswith("/acting-accept"):
                beat_id = path[len("/api/beats/") : -len("/acting-accept")]
                beat = voice_coach.accept_take(self.job_id, beat_id, str(body.get("take") or ""), **kw)
                self._json(200, {"ok": True, "beat": beat})
                return
            if path == "/api/director-audit/apply":
                ids = body.get("beat_ids")
                result = proof_director.apply_director_audit(
                    self.job_id,
                    beat_ids=[str(i) for i in ids] if isinstance(ids, list) else None,
                    fields=body.get("fields") or list(proof_director.APPLY_FIELDS),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/director-audit/revert":
                beat_id = str(body.get("beat_id") or "").strip()
                if not beat_id:
                    raise proof_service.ProofError("beat_id required")
                result = proof_director.revert_director_apply(self.job_id, beat_id, **kw)
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/director-audit/review":
                ids = body.get("beat_ids")
                if not isinstance(ids, list) or not ids:
                    raise proof_service.ProofError("beat_ids required")
                result = proof_director.set_director_reviewed(
                    self.job_id, [str(i) for i in ids], bool(body.get("reviewed", True)), **kw
                )
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/director-audit/dismiss":
                beat_id = str(body.get("beat_id") or "").strip()
                if not beat_id:
                    raise proof_service.ProofError("beat_id required")
                result = proof_director.set_director_audit_dismissed(
                    self.job_id, beat_id, bool(body.get("dismissed", True)), **kw
                )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/beats/") and path.endswith("/agent"):
                beat_id = path[len("/api/beats/") : -len("/agent")]
                result = proof_agent.agentic_fix(
                    self.job_id,
                    beat_id,
                    body.get("instruction") or "",
                    apply=bool(body.get("apply", True)),
                    resynth=bool(body.get("resynth", True)),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/beats/") and path.endswith("/split"):
                beat_id = path[len("/api/beats/") : -len("/split")]
                if "at" not in body:
                    raise proof_service.ProofError("split requires cursor index 'at'")
                result = proof_service.split_beat(
                    self.job_id,
                    beat_id,
                    int(body["at"]),
                    right_beat_type=body.get("right_beat_type"),
                    right_speaker_entity_key=body.get("right_speaker_entity_key"),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/beats/") and path.endswith("/merge"):
                beat_id = path[len("/api/beats/") : -len("/merge")]
                result = proof_service.merge_beats(
                    self.job_id,
                    beat_id,
                    with_beat_id=body.get("with_beat_id"),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/complete":
                result = proof_service.complete_proof(self.job_id, **kw)
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/ready":
                try:
                    result = proof_service.ensure_awaiting_proof(self.job_id, **kw)
                except proof_service.ProofError as exc:
                    if str(exc) != "no beats":
                        raise
                    # Freshly ingested project: analysis has not produced beats yet.
                    result = {"job_id": self.job_id, "ready": False, "beat_count": 0}
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/cast/") and path.endswith("/voice"):
                entity_key = path[len("/api/cast/") : -len("/voice")]
                result = proof_service.set_character_voice(
                    self.job_id,
                    entity_key,
                    reference_audio_path=body.get("reference_audio_path"),
                    reference_bank=body.get("reference_bank"),
                    voice_profile_id=body.get("voice_profile_id"),
                    also_entity_keys=body.get("also_entity_keys"),
                    profile_name=body.get("profile_name"),
                    speed=body.get("speed"),
                    pitch=body.get("pitch"),
                    emotion_baseline=body.get("emotion_baseline"),
                    engine_params=body.get("engine_params"),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/voices/preview":
                import base64

                ref = body.get("reference_audio_path")
                bank = body.get("reference_bank")
                if not ref and not bank:
                    raise proof_service.ProofError(
                        "reference_audio_path or reference_bank required"
                    )
                result = proof_service.preview_voice_sample(
                    self.job_id,
                    reference_audio_path=ref,
                    reference_bank=bank,
                    is_narrator=bool(body.get("is_narrator", False)),
                    speed=float(body.get("speed") if body.get("speed") is not None else 1.0),
                    pitch=float(body.get("pitch") if body.get("pitch") is not None else 0.0),
                    emotion_baseline=body.get("emotion_baseline") or "calm",
                    engine_params=body.get("engine_params"),
                    text=body.get("text"),
                    tenor_mood_tone=body.get("tenor_mood_tone") or "neutral",
                    delivery_notes=body.get("delivery_notes"),
                    **kw,
                )
                wav_path = Path(result["wav_path"])
                raw = wav_path.read_bytes()
                self._json(
                    200,
                    {
                        "ok": True,
                        "text": result.get("text"),
                        "mood_bucket": result.get("mood_bucket"),
                        "ref_source": result.get("ref_source"),
                        "reference_audio_path": result.get("reference_audio_path"),
                        "applied": result.get("applied") or {},
                        "notes": result.get("notes") or [],
                        "wav_base64": base64.b64encode(raw).decode("ascii"),
                        "bytes": len(raw),
                    },
                )
                return
            if path.startswith("/api/cast/") and path.rsplit("/", 1)[-1] in _CASTING_ACTIONS:
                entity_key = unquote(path[len("/api/cast/") :].rsplit("/", 1)[0])
                action = path.rsplit("/", 1)[-1]
                if action == "spec":
                    result = proof_service.update_casting_spec(
                        self.job_id,
                        entity_key,
                        {k: body.get(k) for k in proof_service.EDITABLE_SPEC_FIELDS},
                        **kw,
                    )
                elif action == "lock":
                    result = proof_service.set_casting_lock(
                        self.job_id, entity_key, bool(body.get("locked", True)), **kw
                    )
                elif action == "choose-take":
                    result = proof_service.choose_casting_take(
                        self.job_id, entity_key, str(body.get("path") or ""), **kw
                    )
                else:  # compile: LLM casting spec only (no GPU)
                    from smartnarrator.voices.service import cast_voices

                    result = cast_voices(
                        self.job_id,
                        slots=[entity_key],
                        dry_run=True,
                        recompile=bool(body.get("recompile", True)),
                        **kw,
                    )
                    slot = (result.get("slots") or [{}])[0]
                    if slot.get("status") in ("error", "invalid", "skipped_locked"):
                        raise proof_service.ProofError(
                            "; ".join(
                                [slot.get("error") or "", *(slot.get("validation_errors") or [])]
                            ).strip("; ")
                            or f"casting did not run ({slot.get('status')})"
                        )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/cast/") and path.endswith("/regenerate-seed"):
                from smartnarrator.voices.service import cast_voices

                entity_key = path[len("/api/cast/") : -len("/regenerate-seed")]
                result = cast_voices(
                    self.job_id,
                    slots=[entity_key],
                    takes=int(body.get("takes") or 3),
                    **kw,
                )
                slot = (result.get("slots") or [{}])[0]
                if result.get("forge_error") or slot.get("status") in (
                    "error",
                    "invalid",
                    "forge_failed",
                    "skipped_locked",
                ):
                    raise proof_service.ProofError(
                        result.get("forge_error")
                        or "; ".join(
                            [slot.get("error") or "", *(slot.get("validation_errors") or [])]
                        ).strip("; ")
                        or f"seed generation did not run ({slot.get('status')})"
                    )
                self._json(200, {"ok": True, **result})
                return
            if path.startswith("/api/cast/") and path.endswith("/resynth"):
                entity_key = path[len("/api/cast/") : -len("/resynth")]
                result = proof_service.resynth_character(
                    self.job_id,
                    entity_key,
                    also_entity_keys=body.get("also_entity_keys"),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/build-audio":
                result = proof_service.build_audio(self.job_id, **kw)
                self._json(200, {"ok": True, **result})
                return
            if path == "/api/build-audiobook":
                result = proof_service.build_audiobook(
                    self.job_id,
                    keep_chapter_wavs=body.get("keep_chapter_wavs"),
                    target_lufs=body.get("target_lufs"),
                    **kw,
                )
                self._json(200, {"ok": True, **result})
                return
            self._json(404, {"ok": False, "error": "not found"})
        except TaskBusy as exc:
            self._json(409, {"ok": False, "error": str(exc)})
        except (proof_service.ProofError, TaskError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})


def _on_task_finished(task: CliTask) -> None:
    # A successful ingest from the UI becomes the active project.
    if task.action == "ingest" and task.result_job_id:
        ProofHandler.job_id = task.result_job_id


def make_proof_server(
    job_id: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    config_path: str | None = None,
    work_dir: str | None = None,
) -> tuple[ThreadingHTTPServer, list[dict[str, Any]]]:
    """
    Bind the studio server. Without `job_id`, the most recently active project
    under `work/` becomes active (none when `work/` is empty).
    """
    kw = {"config_path": config_path, "work_dir": work_dir}
    projects = proof_service.list_projects(**kw)
    if not job_id:
        job_id = proof_service.default_project_id(**kw)
    if job_id:
        try:
            proof_service.ensure_awaiting_proof(job_id, **kw)
        except proof_service.ProofError:
            pass  # no beats yet; the UI offers "Resume analysis"
    ProofHandler.job_id = job_id or ""
    ProofHandler.config_path = config_path
    ProofHandler.work_dir = work_dir
    ProofHandler.tasks = None
    return ThreadingHTTPServer((host, port), ProofHandler), projects


def serve_proof(
    job_id: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    open_browser: bool = True,
    config_path: str | None = None,
    work_dir: str | None = None,
) -> None:
    kw = {"config_path": config_path, "work_dir": work_dir}
    server, projects = make_proof_server(job_id, host=host, port=port, **kw)
    job_id = ProofHandler.job_id
    url = f"http://{host}:{port}/"
    root = proof_service.work_root(**kw)
    print(f"[smartnarrator] Proof Studio running at {url}", flush=True)
    if job_id:
        print(
            f"[smartnarrator] active project: {job_id} "
            f"({len(projects)} project(s) in {root}; switch in the top bar)",
            flush=True,
        )
    else:
        print(
            f"[smartnarrator] no projects in {root} yet - open {url} and use "
            "Pipeline > New project to ingest a manuscript",
            flush=True,
        )
    print("[smartnarrator] press Ctrl+C to stop", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[smartnarrator] proof studio stopped", flush=True)
    finally:
        server.server_close()
