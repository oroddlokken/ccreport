"""Append Mistral Vibe hook usage metadata without reading transcripts.

Vibe sends response text and tool calls to a post_llm hook. This module projects
only identity, model, finish reason and token counts into an append-only JSONL
file; scan.py pairs the events later. It imports only the stdlib, and expected
payload and I/O errors go to errors.log rather than changing the model call.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import sys
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "total_tokens",
    "cached_input_tokens", "cache_write_tokens", "reasoning_tokens",
)


def default_root() -> Path:
    """The ccreport-owned directory for Vibe hook events."""
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data_home / "ccreport" / "vibe-hook"


def _optional_text(payload: dict[str, Any], name: str) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid Vibe hook {name}")
    return value


def _identity(payload: dict[str, Any]) -> dict[str, str | None]:
    session_id = _optional_text(payload, "session_id")
    if session_id is None:
        raise ValueError("Missing Vibe hook session_id")
    return {
        "session_id": session_id,
        "parent_session_id": _optional_text(payload, "parent_session_id"),
        "turn_id": _optional_text(payload, "turn_id"),
        "agent_name": _optional_text(payload, "agent_name"),
        "cwd": _optional_text(payload, "cwd"),
    }


def _event(payload: dict[str, Any], received_at: datetime) -> dict[str, Any]:
    kind = payload.get("hook_event_name")
    if kind not in {"pre_llm", "post_llm"}:
        raise ValueError("Unsupported Vibe hook event")
    event: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "event": kind,
        "received_at": received_at.isoformat(),
        **_identity(payload),
    }
    if kind == "pre_llm":
        model = _optional_text(payload, "model")
        if model is None:
            raise ValueError("Missing Vibe hook model")
        event["model"] = model
        return event
    event["finish_reason"] = _optional_text(payload, "finish_reason")
    usage = payload.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise ValueError("Invalid Vibe hook usage")
    event["usage"] = None if usage is None else {
        name: usage[name] for name in _USAGE_FIELDS if name in usage
    }
    return event


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        module = importlib.import_module("msvcrt")
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        module.locking(fd, module.LK_LOCK, 1)
    else:
        module = importlib.import_module("fcntl")
        module.flock(fd, module.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        module = importlib.import_module("msvcrt")
        os.lseek(fd, 0, os.SEEK_SET)
        module.locking(fd, module.LK_UNLCK, 1)
    else:
        module = importlib.import_module("fcntl")
        module.flock(fd, module.LOCK_UN)


@contextlib.contextmanager
def _exclusive_lock(path: Path) -> Generator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        path.chmod(0o600)
        _lock_fd(fd)
        try:
            yield
        finally:
            _unlock_fd(fd)
    finally:
        os.close(fd)


def _truncate_partial_tail(path: Path) -> None:
    """Drop an incomplete tail left by a stopped collector process."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size == 0:
        return
    with path.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        if stream.read(1) == b"\n":
            return
        position = size
        while position:
            step = min(65_536, position)
            position -= step
            stream.seek(position)
            chunk = stream.read(step)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                stream.truncate(position + newline + 1)
                return
        stream.truncate(0)


def _append_event(path: Path, event: dict[str, Any]) -> None:
    _truncate_partial_tail(path)
    data = (json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("Incomplete Vibe hook event append")
    finally:
        os.close(fd)
    path.chmod(0o600)


def collect(
    payload: Any, *, root: Path | None = None, received_at: datetime | None = None,
) -> Path:
    """Project one hook payload and append it under its session's lock."""
    if not isinstance(payload, dict):
        raise TypeError("Invalid Vibe hook payload")
    stamp = received_at or datetime.now(UTC)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    event = _event(payload, stamp)
    session_id = event["session_id"]
    digest = hashlib.sha256(session_id.encode()).hexdigest()
    directory = (root or default_root()).expanduser()
    _private_dir(directory)
    locks = directory / ".locks"
    _private_dir(locks)
    path = directory / f"{digest}.jsonl"
    with _exclusive_lock(locks / f"{digest}.lock"):
        _append_event(path, event)
    return path


def _write_error(exc: Exception) -> None:
    with contextlib.suppress(OSError):
        directory = default_root()
        _private_dir(directory)
        detail = str(exc).replace("\n", " ")[:500]
        line = f"{datetime.now(UTC).isoformat()} {type(exc).__name__}: {detail}\n"
        path = directory / "errors.log"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
        path.chmod(0o600)


def main() -> None:
    """Read one hook payload on stdin; expected failures still exit zero."""
    try:
        collect(json.load(sys.stdin))
    except (OSError, ValueError, TypeError) as exc:
        _write_error(exc)
