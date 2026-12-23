"""Run `smartnarrator` CLI commands in the background for the proof studio."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from smartnarrator.ids import new_id
from smartnarrator.log import utc_now

ACTIONS = ("ingest", "resume", "cast-voices", "synth", "master", "director-audit", "direct-acting")
INGEST_SUFFIXES = (".txt", ".md", ".epub")
_TAIL_MAX = 4000
_JOB_ID_RE = re.compile(r'"job_id"\s*:\s*"([^"]+)"')
RUNS_FILE = "runs.jsonl"
LOG_DIR = "_ui_logs"
_EXC_LINE_RE = re.compile(r"^[A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt|Warning)\b.*")
_PROBLEM_RE = re.compile(r"error|failed|refused|timed out|timeout|cannot|not found", re.I)
_PREFIX_RE = re.compile(r"^\[smartnarrator\]\s*", re.I)
_AUDIT_INIT_RE = re.compile(r"director-audit\s+—\s+(\d+)/(\d+)\s+beats\s+\((\d+)\s+cached", re.I)
_AUDIT_STEP_RE = re.compile(r"director-audit\s+—\s+beat\s+(\d+)/(\d+)", re.I)
_CHUNK_RE = re.compile(r"Pass\s+(1|2)\s+(starting|done|FAILED)\s+—\s+chunk\s+(\d+)/(\d+)", re.I)
_ACTING_RE = re.compile(r"direct-acting\s+—\s+beat\s+(\d+)/(\d+)", re.I)
_SYNTH_RE = re.compile(r"synth\s+—\s+beat\s+(\d+)/(\d+)", re.I)
_MASTER_RE = re.compile(r"master\s+—\s+chapter\s+(\d+)/(\d+)", re.I)
_CAST_RE = re.compile(r"casting\s+—\s+slot\s+(\d+)/(\d+)", re.I)
_VD_RE = re.compile(r"voicedesign\s+—\s+take\s+(\d+)/(\d+)", re.I)


class TaskError(ValueError):
    """Bad task request (unknown action, missing job, ...)."""


class TaskBusy(TaskError):
    """Another CLI task is still running."""


@dataclass
class CliTask:
    id: str
    action: str
    job_id: str | None
    argv: list[str]
    log_path: Path
    status: str = "running"
    returncode: int | None = None
    started_at: str = field(default_factory=utc_now)
    ended_at: str | None = None
    result_job_id: str | None = None
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=_TAIL_MAX))
    proc: subprocess.Popen[str] | None = None
    cancelled: bool = False

    def snapshot(self, tail: int = 200) -> dict[str, Any]:
        lines = list(self.lines)
        return {
            "id": self.id,
            "action": self.action,
            "job_id": self.job_id,
            "command": " ".join(_display_arg(a) for a in self.argv[3:]),
            "status": self.status,
            "returncode": self.returncode,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "result_job_id": self.result_job_id,
            "log_path": str(self.log_path),
            "error": summarize_failure(lines, self.status),
            "line_count": len(lines),
            "progress": parse_task_progress(
                lines, started_at=self.started_at, ended_at=self.ended_at, status=self.status
            ),
            "tail": lines[-tail:] if tail > 0 else [],
        }


def _display_arg(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or not arg) else arg


def tail_events(job_dir: Path, limit: int = 30) -> list[str]:
    """Last `limit` lines of `work/<job_id>/events.jsonl` (reads only the file end)."""
    path = job_dir / "events.jsonl"
    if not path.is_file() or limit <= 0:
        return []
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 96 * 1024))
        chunk = fh.read().decode("utf-8", errors="replace")
    lines = [ln for ln in chunk.splitlines() if ln.strip()]
    if size > 96 * 1024 and lines:
        lines = lines[1:]
    return lines[-limit:]


def summarize_failure(lines: list[str], status: str) -> str:
    """One readable line explaining why a run did not succeed ('' on success)."""
    if status in ("succeeded", "running"):
        return ""
    if status == "cancelled":
        return "Cancelled from the studio"
    kept = [ln.rstrip() for ln in lines if ln.strip()]
    for ln in reversed(kept):
        if _EXC_LINE_RE.match(ln):  # unindented final line of a traceback
            return ln[:300]
    for ln in reversed(kept):
        if _PROBLEM_RE.search(ln):
            return ln.strip()[:300]
    return kept[-1].strip()[:300] if kept else "no output"


def _duration_s(started: str | None, ended: str | None) -> float | None:
    try:
        a = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(ended).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return max(0.0, (b - a).total_seconds())


def parse_task_progress(
    lines: list[str],
    *,
    started_at: str | None = None,
    ended_at: str | None = None,
    status: str = "running",
) -> dict[str, Any]:
    """Extract structured `done/total`, `%`, elapsed and ETA from CLI log lines."""
    elapsed_s = _duration_s(started_at, ended_at or utc_now()) or 0.0
    unit = ""
    total: int | None = None
    current: int | None = None
    done_f = 0.0
    baseline = 0.0
    detail = ""

    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("$ "):
            continue
        cleaned = _PREFIX_RE.sub("", s)
        # Skip raw JSON summary braces at the very end when picking human detail.
        if cleaned not in ("{", "}") and not cleaned.startswith('"'):
            detail = cleaned[:200]

        m = _AUDIT_INIT_RE.search(s)
        if m:
            unit = "beats"
            current = int(m.group(1))
            total = int(m.group(2))
            baseline = float(m.group(3))
            done_f = float(m.group(1))
            continue
        m = _AUDIT_STEP_RE.search(s)
        if m:
            unit = "beats"
            current = int(m.group(1))
            total = int(m.group(2))
            done_f = float(current)
            continue
        m = _CHUNK_RE.search(s)
        if m:
            unit = "chunks"
            stage_num, phase, k_s, n_s = m.group(1), m.group(2).lower(), m.group(3), m.group(4)
            current = int(k_s)
            total = int(n_s)
            if stage_num == "1" and phase == "starting":
                done_f = float(current - 1)
            elif stage_num == "1" or (stage_num == "2" and phase == "starting"):
                done_f = float(current) - 0.5
            else:
                done_f = float(current)
            continue
        for pat, pat_unit, finished_step in (
            (_ACTING_RE, "beats", False),
            (_SYNTH_RE, "beats", False),
            (_MASTER_RE, "chapters", False),
            (_CAST_RE, "slots", False),
            (_VD_RE, "takes", True),
        ):
            m = pat.search(s)
            if m:
                if unit and unit != pat_unit:
                    baseline = 0.0
                unit = pat_unit
                current = int(m.group(1))
                total = int(m.group(2))
                done_f = float(current if finished_step else current - 1)
                break

    if status == "succeeded" and total is not None and total > 0:
        done_f = float(total)
        current = total

    done: int | None = int(done_f) if total is not None else None
    pct: float | None = None
    eta_s: int | None = None
    if total is not None and total > 0:
        pct = round(min(100.0, max(0.0, 100.0 * done_f / total)), 1)
        if status == "running" and done_f < total:
            work_done = done_f - baseline
            if work_done >= 0.5 and elapsed_s >= 0.5:
                eta_s = max(1, round((elapsed_s / work_done) * (total - done_f)))
        elif status == "succeeded":
            eta_s = 0

    return {
        "done": done,
        "current": current,
        "total": total,
        "pct": pct,
        "unit": unit,
        "detail": detail,
        "elapsed_s": round(elapsed_s, 1),
        "eta_s": eta_s,
    }


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_runs(path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Newest-first run records from a runs.jsonl (unreadable lines are skipped)."""
    if not path.is_file() or limit <= 0:
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out[::-1][:limit]


def read_run_log(work_root: Path, name: str, tail: int = 2000) -> dict[str, Any]:
    """Contents (tail) of one UI run log; `name` must be a bare file name in _ui_logs."""
    if not name or Path(name).name != name or not name.endswith(".log"):
        raise TaskError("invalid log name")
    path = work_root / LOG_DIR / name
    if not path.is_file():
        raise TaskError(f"log not found: {name}")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {
        "name": name,
        "path": str(path),
        "line_count": len(lines),
        "truncated": len(lines) > tail,
        "lines": lines[-tail:] if tail > 0 else [],
    }


class CliTaskRunner:
    """One background CLI task at a time; status is polled by the UI."""

    def __init__(
        self,
        *,
        work_root: Path,
        config_path: str | None = None,
        work_dir: str | None = None,
        python: str | None = None,
        cwd: Path | None = None,
        on_finish: Callable[[CliTask], None] | None = None,
    ) -> None:
        self.work_root = Path(work_root)
        self.config_path = config_path
        self.work_dir = work_dir
        self.python = python or sys.executable
        self.cwd = cwd
        self.on_finish = on_finish
        self._lock = threading.Lock()
        self._current: CliTask | None = None
        self._history: deque[CliTask] = deque(maxlen=20)

    # -- argv -------------------------------------------------------------

    def build_argv(
        self,
        action: str,
        *,
        job_id: str | None = None,
        source: str | None = None,
        title: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> list[str]:
        opts = options or {}
        if action not in ACTIONS:
            raise TaskError(f"unknown action {action!r}; expected one of {', '.join(ACTIONS)}")
        argv = [self.python, "-m", "smartnarrator.cli"]
        if self.config_path:
            argv += ["--config", str(self.config_path)]
        if action == "ingest":
            if not source:
                raise TaskError("ingest needs a manuscript path")
            argv += ["ingest", str(source)]
            if title:
                argv += ["--title", title]
        else:
            if not job_id:
                raise TaskError(f"{action} needs a project (job_id)")
            if action == "cast-voices":
                argv += ["cast-voices", "--job", job_id]
                if opts.get("dry_run"):
                    argv.append("--dry-run")
                if opts.get("recompile"):
                    argv.append("--recompile")
            elif action == "direct-acting":
                argv += ["direct-acting", job_id]
                if opts.get("redo"):
                    argv.append("--redo")
                if opts.get("narration"):
                    argv.append("--narration")
                if opts.get("workers"):
                    argv += ["--workers", str(int(opts["workers"]))]
            elif action == "director-audit":
                argv += ["director-audit", job_id]
                if opts.get("redo"):
                    argv.append("--redo")
                if opts.get("workers"):
                    argv += ["--workers", str(int(opts["workers"]))]
            else:
                argv += [action, job_id]
                if action in ("synth", "master") and opts.get("force"):
                    argv.append("--force")
                if action == "master" and opts.get("skip_proof"):
                    argv.append("--skip-proof")
        if self.work_dir:
            argv += ["--work-dir", str(self.work_dir)]
        return argv

    # -- lifecycle --------------------------------------------------------

    def start(
        self,
        action: str,
        *,
        job_id: str | None = None,
        source: str | None = None,
        title: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> CliTask:
        argv = self.build_argv(
            action, job_id=job_id, source=source, title=title, options=options
        )
        with self._lock:
            if self._current is not None and self._current.status == "running":
                raise TaskBusy(
                    f"'{self._current.action}' is still running; wait or cancel it first"
                )
            task_id = new_id()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            log_dir = self.work_root / LOG_DIR
            log_dir.mkdir(parents=True, exist_ok=True)
            task = CliTask(
                id=task_id,
                action=action,
                job_id=job_id,
                argv=argv,
                log_path=log_dir / f"{stamp}-{action}-{task_id[-6:]}.log",
            )
            env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
            )
            task.proc = subprocess.Popen(
                argv,
                cwd=str(self.cwd) if self.cwd else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
            self._current = task
            self._history.append(task)
        threading.Thread(target=self._pump, args=(task,), daemon=True).start()
        return task

    def _pump(self, task: CliTask) -> None:
        assert task.proc is not None and task.proc.stdout is not None
        with task.log_path.open("w", encoding="utf-8") as log:
            log.write("$ " + " ".join(_display_arg(a) for a in task.argv) + "\n")
            for line in task.proc.stdout:
                line = line.rstrip("\r\n")
                task.lines.append(line)
                log.write(line + "\n")
                log.flush()
            code = task.proc.wait()
        with self._lock:
            task.returncode = code
            task.ended_at = utc_now()
            status = "cancelled" if task.cancelled else ("succeeded" if code == 0 else "failed")
            if task.action == "ingest" and status == "succeeded":
                matches = _JOB_ID_RE.findall("\n".join(task.lines))
                task.result_job_id = matches[-1] if matches else None
            self._record_run(task, status)
            task.status = status  # last, so waiters see a fully recorded run
        if self.on_finish is not None:
            try:
                self.on_finish(task)
            except Exception:  # noqa: BLE001 - never kill the pump thread
                pass

    def _record_run(self, task: CliTask, status: str) -> None:
        """Persist one finished run: per-project runs.jsonl plus a global one."""
        job_id = task.job_id or task.result_job_id
        record = {
            "id": task.id,
            "action": task.action,
            "job_id": job_id,
            "command": " ".join(_display_arg(a) for a in task.argv[3:]),
            "status": status,
            "returncode": task.returncode,
            "started_at": task.started_at,
            "ended_at": task.ended_at,
            "duration_s": _duration_s(task.started_at, task.ended_at),
            "log_name": task.log_path.name,
            "error": summarize_failure(list(task.lines), status),
        }
        try:
            _append_jsonl(self.work_root / LOG_DIR / RUNS_FILE, record)
            if job_id and (self.work_root / job_id).is_dir():
                _append_jsonl(self.work_root / job_id / RUNS_FILE, record)
        except OSError:
            pass  # history is best-effort; never fail the run over it

    def running_job(self) -> str | None:
        """Project id of the running task (None when idle or ingesting)."""
        with self._lock:
            task = self._current
            if task is None or task.status != "running":
                return None
            return task.job_id

    def cancel(self) -> bool:
        with self._lock:
            task = self._current
            if task is None or task.status != "running" or task.proc is None:
                return False
            task.cancelled = True
            task.proc.terminate()
            return True

    def wait(self, timeout: float | None = None) -> CliTask | None:
        """Block until the current task finishes (tests / scripted use)."""
        task = self._current
        if task is None or task.proc is None:
            return task
        task.proc.wait(timeout=timeout)
        for _ in range(200):  # the pump thread finalizes status right after exit
            if task.status != "running":
                break
            time.sleep(0.05)
        return task

    def status(self, tail: int = 200) -> dict[str, Any]:
        with self._lock:
            current = self._current.snapshot(tail) if self._current else None
            history = [
                {k: v for k, v in t.snapshot(0).items() if k != "tail"}
                for t in reversed(self._history)
            ]
        return {
            "running": bool(current and current["status"] == "running"),
            "current": current,
            "history": history[:10],
        }
