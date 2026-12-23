"""CLI wrapper around `smartnarrator.proof.director.audit_job_director`.

    .venv/Scripts/python.exe tools/director_audit.py --job <job_id> [--workers 2] [--redo]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from smartnarrator.proof.director import audit_job_director  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--job", required=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--redo", action="store_true", help="ignore saved results")
    args = ap.parse_args(argv)
    summary = audit_job_director(
        args.job, workers=args.workers, redo=args.redo, limit=args.limit
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
