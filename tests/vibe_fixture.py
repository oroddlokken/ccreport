"""Small Mistral Vibe hook payloads and raw collector events for tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ccreport import vibe_hook

START = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_DEFAULT = object()


def token_usage(
    input_tokens: int = 100,
    output_tokens: int = 20,
    cached: int = 40,
    written: int = 5,
    reasoning: int = 3,
    total: int | None = None,
) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens if total is None else total,
        "cached_input_tokens": cached,
        "cache_write_tokens": written,
        "reasoning_tokens": reasoning,
    }


def hook_payload(kind: str, **overrides: Any) -> dict[str, Any]:
    usage = overrides.pop("usage_value", _DEFAULT)
    model = overrides.pop("model", "mistral-large-4-0")
    finish_reason = overrides.pop("finish_reason", "stop")
    payload = {
        "hook_event_name": kind,
        "session_id": "session-one",
        "parent_session_id": None,
        "turn_id": "turn-one",
        "agent_name": "default",
        "cwd": "/workspace/project",
        **overrides,
    }
    if kind == "pre_llm":
        payload["model"] = model
    else:
        payload["finish_reason"] = finish_reason
        payload["usage"] = token_usage() if usage is _DEFAULT else usage
    return payload


def raw_event(kind: str, second: int = 0, **overrides: Any) -> dict[str, Any]:
    received_at = overrides.pop("received_at", START + timedelta(seconds=second))
    payload = hook_payload(kind, **overrides)
    payload.pop("hook_event_name")
    return {
        "version": vibe_hook.SCHEMA_VERSION,
        "event": kind,
        "received_at": received_at.isoformat(),
        **payload,
    }


def collect(root: Path, payload: dict[str, Any], second: int = 0) -> Path:
    return vibe_hook.collect(
        payload, root=root, received_at=START + timedelta(seconds=second),
    )


def write_events(path: Path, events: list[dict[str, Any]], *, final_newline: bool = True) -> None:
    text = "\n".join(json.dumps(event, separators=(",", ":")) for event in events)
    if events and final_newline:
        text += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def read_events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]
