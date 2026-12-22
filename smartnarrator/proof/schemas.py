"""JSON Schema for proof agent patches."""

from __future__ import annotations

from typing import Any


PROOF_FIX_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "speaker_entity_key",
        "tts_ready_text",
        "tenor_mood_tone",
        "delivery_notes",
        "pause_after_ms",
        "rationale",
    ],
    "properties": {
        "speaker_entity_key": {
            "type": ["string", "null"],
            "description": "Cast entity_key or null to leave unchanged",
        },
        "tts_ready_text": {"type": ["string", "null"]},
        "tenor_mood_tone": {"type": ["string", "null"]},
        "delivery_notes": {
            "type": ["object", "null"],
            "additionalProperties": True,
            "properties": {
                "pace": {"type": "string"},
                "intensity": {"type": "string"},
                "whisper": {"type": "boolean"},
                "shout": {"type": "boolean"},
                "hesitation": {"type": "boolean"},
            },
        },
        "pause_after_ms": {"type": ["integer", "null"], "minimum": 0},
        "rationale": {"type": "string"},
    },
}
