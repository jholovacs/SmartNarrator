"""Resolve repo-relative schemas/ and prompts/ directories."""

from __future__ import annotations

from pathlib import Path

# Package is smartnarrator/; repo root is parent of the package.
REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = REPO_ROOT / "schemas"
PROMPTS_DIR = REPO_ROOT / "prompts"


def schema_path(name: str) -> Path:
    return SCHEMAS_DIR / name


def prompt_path(name: str) -> Path:
    return PROMPTS_DIR / name


def load_prompt(name: str) -> str:
    return prompt_path(name).read_text(encoding="utf-8")


def load_schema(name: str) -> dict:
    import json

    return json.loads(schema_path(name).read_text(encoding="utf-8"))
