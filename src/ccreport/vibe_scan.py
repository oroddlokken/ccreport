"""Read Mistral Vibe pre_llm/post_llm events into per-call usage records.

The collector writes one append-only file per session. This parser recomputes
pairing from that file on every read, so a restart needs no second state store.
Post line numbers name calls; existing lines never move when the file grows.
"""

from __future__ import annotations

import warnings
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import meteorjson as orjson

from ccreport import vibe_hook
from ccreport.aggregate import TokenCounts, UsageRecord
from ccreport.sources import SourceImportWarning

if TYPE_CHECKING:
    from ccreport.project_identity import CwdResolver

type Identity = tuple[str, str | None, str | None, str | None, str | None]
type Usage = tuple[TokenCounts, int]


class VibeReadError(ValueError):
    """An invalid complete event must not replace a file's cached usage."""


@dataclass(frozen=True)
class _Event:
    line: int
    kind: str
    identity: Identity
    received_at: datetime
    model: str | None
    finish_reason: str | None
    usage: Usage | None


def discover_vibe_files(root: Path | None = None) -> list[Path]:
    """Discover collector JSONL files, without reading Vibe's transcripts."""
    directory = (root or vibe_hook.default_root()).expanduser()
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.glob("*.jsonl") if path.is_file())


def is_vibe_file(path: Path) -> bool:
    """Whether a path is inside the current collector directory."""
    return path.is_relative_to(vibe_hook.default_root().expanduser())


def _optional_text(event: dict[str, Any], name: str) -> str | None:
    value = event.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise VibeReadError(f"Invalid Vibe event {name}")
    return value


def _identity(event: dict[str, Any]) -> Identity:
    session_id = _optional_text(event, "session_id")
    if session_id is None:
        raise VibeReadError("Missing Vibe event session_id")
    return (
        session_id,
        _optional_text(event, "parent_session_id"),
        _optional_text(event, "turn_id"),
        _optional_text(event, "agent_name"),
        _optional_text(event, "cwd"),
    )


def _received_at(event: dict[str, Any]) -> datetime:
    value = _optional_text(event, "received_at")
    if value is None:
        raise VibeReadError("Missing Vibe event received_at")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise VibeReadError("Invalid Vibe event received_at") from exc
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp


def _usage(value: Any) -> Usage | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise VibeReadError("Invalid Vibe event usage")
    names = (
        "input_tokens", "output_tokens", "total_tokens",
        "cached_input_tokens", "cache_write_tokens", "reasoning_tokens",
    )
    if any(name not in value for name in names[:3]):
        raise VibeReadError("Missing Vibe token count")
    counts = [value.get(name, 0) for name in names]
    if any(type(count) is not int or count < 0 for count in counts):
        raise VibeReadError("Invalid Vibe token count")
    input_tokens, output_tokens, total, cached, written, reasoning = counts
    if total != input_tokens + output_tokens:
        raise VibeReadError("Vibe total_tokens does not equal input plus output")
    if cached + written > input_tokens:
        raise VibeReadError("Vibe cache counts exceed input_tokens")
    if reasoning > output_tokens:
        raise VibeReadError("Vibe reasoning_tokens exceed output_tokens")
    tokens = TokenCounts(
        input=input_tokens - cached - written,
        output=output_tokens,
        cache_create=written,
        cache_read=cached,
    )
    return tokens, reasoning


def usage_from_payload(value: Any) -> Usage | None:
    """Normalize one Vibe usage object with the collector's invariant checks."""
    return _usage(value)


def _parse_event(payload: Any, line: int) -> _Event:
    if not isinstance(payload, dict):
        raise VibeReadError(f"Invalid Vibe event at line {line}")
    version = payload.get("version")
    if type(version) is not int or version != vibe_hook.SCHEMA_VERSION:
        raise VibeReadError(f"Unsupported Vibe event version at line {line}")
    kind = payload.get("event")
    if kind not in {"pre_llm", "post_llm"}:
        raise VibeReadError(f"Unsupported Vibe event at line {line}")
    model = _optional_text(payload, "model") if kind == "pre_llm" else None
    if kind == "pre_llm" and model is None:
        raise VibeReadError(f"Missing Vibe model at line {line}")
    return _Event(
        line=line,
        kind=kind,
        identity=_identity(payload),
        received_at=_received_at(payload),
        model=model,
        finish_reason=_optional_text(payload, "finish_reason"),
        usage=_usage(payload.get("usage")) if kind == "post_llm" else None,
    )


def _read_events(path: Path) -> list[_Event]:
    events = []
    for line, raw in enumerate(path.read_bytes().splitlines(keepends=True), 1):
        if not raw.strip():
            continue
        if not raw.endswith(b"\n"):
            # The collector may be partway through its next append. A complete
            # line always has its newline; the partial tail is read next time.
            continue
        try:
            payload = orjson.loads(raw)
        except orjson.JSONDecodeError as exc:
            raise VibeReadError(f"Malformed Vibe event at {path.name}:{line}") from exc
        events.append(_parse_event(payload, line))
    return events


def read_events(path: Path) -> list[_Event]:
    """Read complete collector events, ignoring an unterminated final line."""
    return _read_events(path)


def _warn(path: Path, counts: Counter[str]) -> None:
    details = []
    for name, label in (
        ("unmatched", "post_llm events had no pre_llm match; model unknown"),
        ("ambiguous", "post_llm events had ambiguous pre_llm matches; model unknown"),
        ("pending", "pre_llm events had no post_llm event"),
        ("null", "post_llm events had no reported usage"),
        ("duplicate", "duplicate post_llm deliveries were counted once"),
    ):
        if counts[name]:
            details.append(f"{counts[name]} {label}")
    if details:
        warnings.warn(SourceImportWarning(
            f"{path.name}: " + "; ".join(details),
            "vibe", "Some Vibe calls have unknown models, missing usage or duplicate deliveries.",
        ), stacklevel=2)


def parse_vibe_file(path: Path, *, resolve: CwdResolver | None = None) -> list[UsageRecord]:
    """Pair one session's events and return each authoritative post call once."""
    records: list[UsageRecord] = []
    pending: list[tuple[Identity, str]] = []
    projects: dict[str | None, tuple[str, str | None, str | None]] = {}
    counts: Counter[str] = Counter()
    generation = 0
    last: tuple[int, Identity, str | None, Usage | None] | None = None

    def project(cwd: str | None) -> tuple[str, str | None, str | None]:
        if cwd not in projects:
            if cwd is None:
                projects[cwd] = ("unknown", None, None)
            else:
                from ccreport import scan

                name, repo = (resolve or scan.project_for_cwd)(cwd)
                projects[cwd] = (name, cwd, repo)
        return projects[cwd]

    for event in _read_events(path):
        if event.kind == "pre_llm":
            generation += 1
            pending.append((event.identity, event.model or "unknown"))
            continue
        identity = event.identity
        signature = (generation, identity, event.finish_reason, event.usage)
        matches = [index for index, (pending_id, _) in enumerate(pending) if pending_id == identity]
        if len(matches) == 1:
            _, model = pending.pop(matches[0])
        elif matches:
            pending = [item for item in pending if item[0] != identity]
            model = "unknown"
            counts["ambiguous"] += 1
        elif last == signature:
            counts["duplicate"] += 1
            continue
        else:
            model = "unknown"
            counts["unmatched"] += 1
        last = signature
        if event.usage is None:
            counts["null"] += 1
            continue
        tokens, reasoning = event.usage
        session_id, _, _, _, cwd = identity
        project_name, record_cwd, repo = project(cwd)
        records.append(UsageRecord(
            message_id=f"{session_id}:{event.line}",
            dedup_key=f"vibe:{session_id}:{event.line}",
            model=model,
            tokens=tokens,
            reasoning_output_tokens=reasoning,
            timestamp=event.received_at,
            source="vibe",
            session_id=session_id,
            thread_id=session_id,
            project=project_name,
            cwd=record_cwd,
            repo=repo,
            account_uuid=None,
            cost_usd=None,
            reported_cost_usd=None,
        ))
    if pending:
        counts["pending"] = len(pending)
    _warn(path, counts)
    return records
