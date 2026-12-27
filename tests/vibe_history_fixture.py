"""Structural Mistral Vibe journal fixtures; sensitive values are markers only."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import vibe_fixture as vf

from ccreport import vibe_history, vibe_hook

START_MS = 1_798_310_341_444
START = datetime.fromtimestamp(START_MS / 1000, UTC)


def usage(**overrides: Any) -> dict[str, int]:
    return vf.token_usage(**overrides)


def listing(
    session_id: str = "session-one", *, cwd: str | None = "/workspace/project",
    active_model: str | None = None, parent: str | None = None, root: str | None = None,
) -> dict[str, Any]:
    return {
        "summary_version": 1,
        "entry": {
            "identity": {
                "session_id": session_id,
                "parent_session_id": parent,
                "root_session_id": root or session_id,
                "kind": "subagent" if parent else "root",
                "depth": 1 if parent else 0,
            },
            "metadata": {
                "cwd": cwd,
                "origin_cwd": None,
                "active_model": active_model,
                "agent_name": "fixture-agent",
            },
            "session": {
                "id": session_id,
                "createdAt": START_MS,
                "updatedAt": START_MS,
                "preview": "do-not-store-preview",
                "title": "do-not-store-title",
                "tokenUsage": {
                    "inputTokens": 100,
                    "outputTokens": 20,
                    "cachedInputTokens": 40,
                    "totalTokens": 120,
                },
            },
        },
    }


def meta(
    session_id: str = "session-one", *, cwd: str | None = "/workspace/project",
    active_model: str | None = "metadata-model",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "parent_session_id": None,
        "origin_directory": cwd,
        "repository_root": cwd,
        "environment": {"working_directory": cwd},
        "config": {"active_model": active_model, "model_name": active_model},
        "start_time": START.isoformat(),
        "end_time": START.isoformat(),
        "token_usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    }


def action_result(
    action_id: str = "action-one", *, sequence: int = 2, usage_value: Any = None,
    finish: str | None = "stop", model: str | None = None,
) -> dict[str, Any]:
    result = {
        "finish_reason": finish,
        "parts": [{"type": "text", "text": "do-not-store-response"}],
        "usage": usage() if usage_value is None else usage_value,
    }
    if model is not None:
        result["model"] = model
    return {
        "type": "action_result",
        "sequence": sequence,
        "payload": {
            "action_id": action_id,
            "result": {"type": "completion_succeeded", "result": result},
        },
    }


def core_completion(
    action_id: str = "action-one", *, sequence: int = 3, timestamp_ms: int = START_MS,
    usage_value: Any = None, finish: str | None = "stop", model: str | None = None,
) -> dict[str, Any]:
    result = {
        "finish_reason": finish,
        "parts": [{"type": "text", "text": "do-not-store-response"}],
        "usage": usage() if usage_value is None else usage_value,
    }
    if model is not None:
        result["model"] = model
    return {
        "type": "core_input",
        "sequence": sequence,
        "payload": {
            "input": {
                "determinism": {"time_unix_ms": timestamp_ms, "random_seed": 1},
                "command": {
                    "action_id": action_id,
                    "type": "completion_succeeded",
                    "result": result,
                },
            },
        },
    }


def model_change(
    model: str = "checkpoint-model", *, sequence: int = 1,
    created_at: int = START_MS - 1000, entry_id: str = "checkpoint-model-change-1",
) -> dict[str, Any]:
    return {
        "type": "projection_delta",
        "sequence": sequence,
        "payload": {
            "delta": [{
                "op": "add",
                "entry": {
                    "type": "checkpoint",
                    "id": entry_id,
                    "kind": "model_change",
                    "sessionId": "session-one",
                    "turnId": None,
                    "createdAt": created_at,
                    "updatedAt": created_at,
                    "details": {"model": model},
                    "message": "do-not-store-checkpoint-message",
                },
            }],
        },
    }


def write_events(path: Path, events: list[Any], *, final_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(
        event if isinstance(event, str) else json.dumps(event, separators=(",", ":"))
        for event in events
    )
    if events and final_newline:
        text += "\n"
    path.write_text(text)


def session(
    root: Path, session_id: str = "session-one", events: list[Any] | None = None, *,
    with_listing: bool = True, with_meta: bool = False, cwd: str | None = "/workspace/project",
    active_model: str | None = None, parent: str | None = None, root_id: str | None = None,
) -> Path:
    directory = root / session_id
    directory.mkdir(parents=True, exist_ok=True)
    if with_listing:
        (directory / "listing-summary.json").write_text(json.dumps(listing(
            session_id, cwd=cwd, active_model=active_model, parent=parent, root=root_id,
        )))
    if with_meta:
        (directory / "meta.json").write_text(json.dumps(meta(
            session_id, cwd=cwd, active_model=active_model,
        )))
    write_events(directory / "journal" / "0000000000000001.jsonl", events or [
        action_result(), core_completion(),
    ])
    return directory


def parse(directory: Path, previous=None):
    return vibe_history.parse_vibe_history(
        directory, previous, resolve=lambda cwd: ("project", None),
    )


def collect_hook(session_id: str, kind: str, received_at: datetime) -> Path:
    payload = vf.hook_payload(kind, session_id=session_id)
    return vibe_hook.collect(payload, received_at=received_at)


def message_entry(created_at: int = START_MS - 5000) -> dict[str, Any]:
    return {"type": "message", "id": "message-one", "createdAt": created_at, "content": "do-not-store"}


def checkpoint_entry(kind: str, *, created_at: int, model: str | None = None) -> dict[str, Any]:
    return {
        "type": "checkpoint", "id": f"checkpoint-{kind}-1", "kind": kind,
        "createdAt": created_at, "details": {"model": model},
    }


def spawn_entry(child: str, agent_type: str | None, *, created_at: int = START_MS - 4000) -> dict[str, Any]:
    return {
        "type": "effect", "id": f"spawn-{child}", "createdAt": created_at,
        "state": {"output": {"_meta": {"mistral.vibe.subagent": {
            "childSessionId": child, "agentType": agent_type,
        }}}},
    }


def write_chunk(directory: Path, entries: list[Any], name: str = "a") -> None:
    path = directory / "chunks" / f"{name}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(entries))
