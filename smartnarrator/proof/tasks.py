"""Run `smartnarrator` CLI commands in the background for the proof studio."""

from __future__ import annotations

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

ACTIONS = ("ingest", "resume", "cast-voices", "synth", "master")
INGEST_SUFFIXES = (".txt", ".md", ".epub")
_TAIL_MAX = 4000
_JOB_ID_RE = re.compile(r'"job_id"\s*:\s*"([^"]+)"')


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
            "line_count": len(lines),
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
            log_dir = self.work_root / "_ui_logs"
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
            if task.cancelled:
                task.status = "cancelled"
            else:
                task.status = "succeeded" if code == 0 else "failed"
            if task.action == "ingest" and task.status == "succeeded":
                matches = _JOB_ID_RE.findall("\n".join(task.lines))
                task.result_job_id = matches[-1] if matches else None
        if self.on_finish is not None:
            try:
                self.on_finish(task)
            except Exception:  # noqa: BLE001 - never kill the pump thread
                pass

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
