"""Import retained Mistral Vibe journal completions into local usage records.

The journal repeats each completion in action_result and core_input. The core
input names the action, usage and Unix-millisecond timestamp, so it is the
authoritative record; action_result is checked but never counted twice. Only
metadata fields are projected. Response parts, prompts and tool contents are
never written to the cache.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import warnings
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

import meteorjson as orjson

from ccreport import vibe_hook, vibe_scan
from ccreport.aggregate import TokenCounts, UsageRecord
from ccreport.sources import SourceImportWarning, SourceUnit

if TYPE_CHECKING:
    from ccreport.project_identity import CwdResolver

_VIRTUAL_ROOT = Path("/__ccreport_sources__/vibe-history")
_MODEL_FIELDS = ("model", "model_id", "model_name")
# The built-in agent types that set no model of their own, so a child runs its
# parent's. None is the generic child.
_INHERITING_AGENTS = (None, "explore")
_MAX_AGENT_DEPTH = 8


class VibeHistoryReadError(vibe_scan.VibeReadError):
    """An invalid history snapshot must not replace its cached records."""


@dataclass(frozen=True)
class _Metadata:
    session_id: str
    parent_session_id: str | None
    root_session_id: str | None
    cwd: str | None
    active_model: str | None
    present: bool
    total_tokens: int | None = None
    kind: str | None = None


@dataclass(frozen=True)
class _Call:
    action_id: str
    sequence: int
    timestamp_ms: int
    usage: tuple[TokenCounts, int]
    finish_reason: str | None
    model: str | None

    @property
    def signature(self) -> tuple:
        return self.timestamp_ms, self.usage, self.finish_reason, self.model


@dataclass(frozen=True)
class _Action:
    sequence: int
    usage: tuple[TokenCounts, int]
    finish_reason: str | None
    model: str | None

    @property
    def signature(self) -> tuple:
        return self.usage, self.finish_reason, self.model


@dataclass(frozen=True)
class _Completion:
    action_id: str
    sequence: int
    value: Any
    finish_reason: str | None
    model: str | None
    timestamp_ms: int | None = None


@dataclass(frozen=True)
class _ModelChange:
    entry_id: str
    model: str
    created_at: int
    sequence: int


@dataclass
class _History:
    calls: dict[str, _Call] = field(default_factory=dict)
    actions: dict[str, _Action] = field(default_factory=dict)
    changes: dict[str, _ModelChange] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    rewound: bool = False


@dataclass
class _Evidence:
    """What one session's files say about the model it ran, and since when."""

    session_dir: Path
    metadata: _Metadata
    model: str | None
    changes: list[_ModelChange]
    rewound: bool
    start_ms: int | None = None
    children: dict[str, str | None] = field(default_factory=dict)
    parent: _Evidence | None = None


def _vibe_home() -> Path:
    return Path(os.environ.get("VIBE_HOME") or Path.home() / ".vibe")


def _default_root() -> Path:
    return _vibe_home() / "logs" / "session" / "unified"


def _hook_path(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode()).hexdigest()
    return vibe_hook.default_root() / f"{digest}.jsonl"


@overload
def _text(value: Any, name: str, *, required: Literal[True]) -> str: ...


@overload
def _text(value: Any, name: str, *, required: Literal[False] = False) -> str | None: ...


def _text(value: Any, name: str, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value:
        raise VibeHistoryReadError(f"Invalid Vibe history {name}")
    return value


def _dict(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise VibeHistoryReadError(f"Invalid Vibe history {name}")
    return value


def _integer(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise VibeHistoryReadError(f"Invalid Vibe history {name}")
    return value


def _cumulative_total(value: Any, key: str) -> int | None:
    if value is None:
        return None
    usage = _dict(value, "cumulative token usage")
    total = usage.get(key)
    if total is None:
        return None
    return _integer(total, "cumulative token total")


def _sequence(obj: dict, path: Path, line: int) -> int:
    try:
        return _integer(obj.get("sequence"), "journal sequence")
    except VibeHistoryReadError as exc:
        raise VibeHistoryReadError(f"{path.name}:{line}: {exc}") from exc


def _read_json(path: Path) -> Any:
    try:
        return orjson.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise VibeHistoryReadError(f"Could not read Vibe history metadata {path.name}") from exc


def _read_metadata(session_dir: Path) -> _Metadata:
    session_id = session_dir.name
    listing_path = session_dir / "listing-summary.json"
    meta_path = session_dir / "meta.json"
    if listing_path.exists():
        raw = _dict(_read_json(listing_path), "listing summary")
        entry = _dict(raw.get("entry"), "listing entry")
        identity = _dict(entry.get("identity"), "listing identity")
        metadata = _dict(entry.get("metadata"), "listing metadata")
        session = _dict(entry.get("session"), "listing session")
        listed_id = _text(identity.get("session_id"), "session ID")
        if listed_id is not None and listed_id != session_id:
            raise VibeHistoryReadError("Vibe history session ID does not match its directory")
        cwd = _text(metadata.get("cwd"), "working directory")
        if cwd is None:
            cwd = _text(metadata.get("origin_cwd"), "origin working directory")
        return _Metadata(
            session_id=session_id,
            parent_session_id=_text(identity.get("parent_session_id"), "parent session ID"),
            root_session_id=_text(identity.get("root_session_id"), "root session ID"),
            cwd=cwd,
            # Vibe stores "" for a session that follows the configured default.
            active_model=_text(metadata.get("active_model") or None, "active model"),
            present=True,
            kind=_text(identity.get("kind"), "session kind"),
            total_tokens=_cumulative_total(session.get("tokenUsage"), "totalTokens"),
        )
    if meta_path.exists():
        raw = _dict(_read_json(meta_path), "session metadata")
        listed_id = _text(raw.get("session_id"), "session ID")
        if listed_id is not None and listed_id != session_id:
            raise VibeHistoryReadError("Vibe history session ID does not match its directory")
        config = _dict(raw.get("config") or {}, "model configuration")
        environment = _dict(raw.get("environment") or {}, "environment")
        cwd = _text(raw.get("origin_directory"), "origin directory")
        if cwd is None:
            cwd = _text(environment.get("working_directory"), "working directory")
        if cwd is None:
            cwd = _text(raw.get("repository_root"), "repository root")
        active = _text(config.get("active_model"), "active model")
        if active is None:
            active = _text(config.get("model_name"), "model name")
        return _Metadata(
            session_id=session_id,
            parent_session_id=_text(raw.get("parent_session_id"), "parent session ID"),
            root_session_id=_text(raw.get("root_session_id"), "root session ID"),
            cwd=cwd,
            active_model=active,
            present=True,
            total_tokens=_cumulative_total(raw.get("token_usage"), "total_tokens"),
        )
    return _Metadata(session_id, None, None, None, None, False)


def _parent_dir(session_dir: Path, parent_id: str | None) -> Path | None:
    if parent_id is None or Path(parent_id).name != parent_id or parent_id == session_dir.name:
        return None
    parent = session_dir.parent / parent_id
    return parent if parent.is_dir() else None


def _fingerprint(session_dir: Path, journal_files: list[Path]) -> tuple[int, int]:
    # Vibe rewrites CURRENT when it moves history from the journal to chunks/.
    # The parent's is included because a subagent's model comes from its history.
    paths = [
        session_dir / "listing-summary.json", session_dir / "meta.json",
        session_dir / "CURRENT", *journal_files, _hook_path(session_dir.name),
    ]
    try:
        parent = _parent_dir(session_dir, _read_metadata(session_dir).parent_session_id)
    except VibeHistoryReadError:
        parent = None  # the loader reads the same file and reports the error
    if parent is not None:
        paths.append(parent / "CURRENT")
    digest = hashlib.sha256()
    total_size = 0
    for path in sorted(paths, key=str):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        try:
            name = str(path.relative_to(session_dir))
        except ValueError:
            name = str(path)
        digest.update(name.encode())
        digest.update(str(stat.st_mtime_ns).encode())
        digest.update(str(stat.st_size).encode())
        total_size += stat.st_size
    return int.from_bytes(digest.digest()[:8], "big") & ((1 << 63) - 1), total_size


def discover_vibe_history_units(root: Path | None = None) -> list[SourceUnit]:
    """Discover retained sessions without reading their journal contents."""
    directory = (root if root is not None else _default_root()).expanduser()
    if not directory.is_dir():
        return []
    namespace = hashlib.sha256(str(directory.resolve()).encode()).hexdigest()[:16]
    units = []
    sessions = sorted((path for path in directory.iterdir() if path.is_dir()), key=lambda p: p.name)
    for session_dir in sessions:
        journal = session_dir / "journal"
        journal_files = (
            sorted(path for path in journal.glob("*.jsonl") if path.is_file())
            if journal.is_dir() else []
        )
        has_metadata = (
            (session_dir / "listing-summary.json").exists()
            or (session_dir / "meta.json").exists()
        )
        if not journal_files and not has_metadata:
            continue
        mtime_ns, size = _fingerprint(session_dir, journal_files)
        session_hash = hashlib.sha256(session_dir.name.encode()).hexdigest()

        def load(
            previous: list[UsageRecord], resolve: CwdResolver, session_dir: Path = session_dir,
        ) -> list[UsageRecord]:
            return parse_vibe_history(session_dir, previous, resolve=resolve)

        units.append(SourceUnit(
            path=_VIRTUAL_ROOT / namespace / f"{session_hash}.jsonl",
            mtime_ns=mtime_ns,
            size=size,
            records=[],
            loader=load,
        ))
    return units


def _usage(value: Any) -> tuple[TokenCounts, int]:
    try:
        usage = vibe_scan.usage_from_payload(value)
    except vibe_scan.VibeReadError as exc:
        raise VibeHistoryReadError(str(exc)) from exc
    if usage is None:
        raise VibeHistoryReadError("Missing Vibe history token usage")
    return usage


def _explicit_model(result: dict) -> str | None:
    for name in _MODEL_FIELDS:
        if result.get(name) is not None:
            return _text(result.get(name), f"completion {name}")
    return None


def _completion_parts(obj: dict, path: Path, line: int, *, core: bool) -> _Completion | None:
    payload = _dict(obj.get("payload"), "event payload")
    sequence = _sequence(obj, path, line)
    if core:
        input_value = _dict(payload.get("input"), "core input")
        command = _dict(input_value.get("command"), "core command")
        if command.get("type") != "completion_succeeded":
            return None
        result = _dict(command.get("result"), "completion result")
        action_id = _text(command.get("action_id"), "action ID", required=True)
        determinism = _dict(input_value.get("determinism"), "core determinism")
        timestamp = _integer(determinism.get("time_unix_ms"), "completion timestamp")
        return _Completion(
            action_id=action_id,
            sequence=sequence,
            value=result.get("usage"),
            finish_reason=_text(result.get("finish_reason"), "finish reason"),
            model=_explicit_model(result),
            timestamp_ms=timestamp,
        )
    result = _dict(payload.get("result"), "action result")
    if result.get("type") != "completion_succeeded":
        return None
    inner = _dict(result.get("result"), "completion result")
    action_id = _text(
        payload.get("action_id") or result.get("action_id"), "action ID", required=True,
    )
    return _Completion(
        action_id=action_id,
        sequence=sequence,
        value=inner.get("usage"),
        finish_reason=_text(inner.get("finish_reason"), "finish reason"),
        model=_explicit_model(inner),
    )


def _add_call(history: _History, call: _Call, path: Path, line: int) -> None:
    previous = history.calls.get(call.action_id)
    if previous is None:
        history.calls[call.action_id] = call
        return
    if previous.signature != call.signature:
        raise VibeHistoryReadError(f"{path.name}:{line}: conflicting Vibe completion {call.action_id}")
    history.counts["duplicate"] += 1


def _add_action(history: _History, action_id: str, action: _Action, path: Path, line: int) -> None:
    previous = history.actions.get(action_id)
    if previous is None:
        history.actions[action_id] = action
        return
    if previous.signature != action.signature:
        raise VibeHistoryReadError(f"{path.name}:{line}: conflicting Vibe action result {action_id}")
    history.counts["duplicate"] += 1


def _add_change(history: _History, change: _ModelChange, path: Path, line: int) -> None:
    previous = history.changes.get(change.entry_id)
    if previous is None:
        history.changes[change.entry_id] = change
        return
    if (previous.model, previous.created_at) != (change.model, change.created_at):
        raise VibeHistoryReadError(f"{path.name}:{line}: conflicting Vibe model checkpoint {change.entry_id}")
    history.counts["duplicate"] += 1
    if (change.created_at, change.sequence) < (previous.created_at, previous.sequence):
        history.changes[change.entry_id] = change


_REWIND_KINDS = ("rewind", "rollback")


def _checkpoint_kind(entry: dict) -> str | None:
    if entry.get("type") != "checkpoint":
        return None
    return entry.get("kind", entry.get("checkpoint_kind"))


def _model_change(entry: dict, sequence: int) -> _ModelChange:
    entry_id = _text(entry.get("id"), "model checkpoint ID", required=True)
    details = _dict(entry.get("details"), "model checkpoint details")
    model = _text(details.get("model"), "checkpoint model", required=True)
    created_at = _integer(entry.get("createdAt"), "model checkpoint timestamp")
    return _ModelChange(entry_id, model, created_at, sequence)


def _read_projection(history: _History, obj: dict, path: Path, line: int) -> None:
    payload = _dict(obj.get("payload"), "projection payload")
    delta = payload.get("delta")
    if not isinstance(delta, list):
        raise VibeHistoryReadError(f"{path.name}:{line}: invalid Vibe projection delta")
    sequence = _sequence(obj, path, line)
    for item in delta:
        if not isinstance(item, dict):
            continue
        entry = item.get("entry")
        if not isinstance(entry, dict):
            continue
        kind = _checkpoint_kind(entry)
        if kind in _REWIND_KINDS:
            history.rewound = True
        if kind == "model_change":
            _add_change(history, _model_change(entry, sequence), path, line)


def _read_journal(session_dir: Path) -> _History:
    history = _History()
    files = sorted(path for path in (session_dir / "journal").glob("*.jsonl") if path.is_file())
    if not files:
        history.counts["journal_missing"] += 1
        return history
    for path in files:
        with path.open("rb") as stream:
            for line, raw in enumerate(stream, 1):
                if not raw.strip():
                    continue
                if not raw.endswith(b"\n"):
                    continue
                try:
                    obj = orjson.loads(raw)
                except ValueError as exc:
                    raise VibeHistoryReadError(f"{path.name}:{line}: malformed Vibe journal event") from exc
                if not isinstance(obj, dict):
                    raise VibeHistoryReadError(f"{path.name}:{line}: invalid Vibe journal event")
                event = obj.get("type")
                if event == "core_input":
                    completion = _completion_parts(obj, path, line, core=True)
                    if completion is None:
                        continue
                    if completion.timestamp_ms is None:
                        raise VibeHistoryReadError(f"{path.name}:{line}: missing completion timestamp")
                    _add_call(history, _Call(
                        completion.action_id,
                        completion.sequence,
                        completion.timestamp_ms,
                        _usage(completion.value),
                        completion.finish_reason,
                        completion.model,
                    ), path, line)
                elif event == "action_result":
                    completion = _completion_parts(obj, path, line, core=False)
                    if completion is None:
                        continue
                    _add_action(history, completion.action_id, _Action(
                        completion.sequence,
                        _usage(completion.value),
                        completion.finish_reason,
                        completion.model,
                    ), path, line)
                elif event == "projection_delta":
                    _read_projection(history, obj, path, line)
    return history


def _hook_cutoff(session_id: str) -> tuple[datetime | None, bool]:
    path = _hook_path(session_id)
    if not path.exists():
        return None, False
    events = vibe_scan.read_events(path)
    if not events:
        return None, False
    pre = [event.received_at for event in events if event.kind == "pre_llm"]
    post = [event.received_at for event in events if event.kind == "post_llm"]
    if not pre:
        return None, True
    first_pre = min(pre)
    if post and min(post) < first_pre:
        return None, True
    return first_pre, False


def _running_model(session_dir: Path, metadata: _Metadata) -> str | None:
    """The provider's name for the session's model; the listing has its alias."""
    pinned = metadata.active_model
    meta_path = session_dir / "meta.json"
    if pinned is None or not meta_path.exists():
        return pinned
    try:
        config = _dict(_dict(_read_json(meta_path), "session metadata").get("config") or {}, "config")
        name = _text(config.get("model_name"), "model name")
    except VibeHistoryReadError:
        return pinned
    return name if name is not None and config.get("active_model") == pinned else pinned


def _read_chunks(evidence: _Evidence) -> None:
    """Add what chunks/ has: the public history from the session's first entry.

    The journal rotates and these files do not, so only they can show that a
    session never changed model.
    """
    known = {change.entry_id for change in evidence.changes}
    starts: list[int] = []
    for path in sorted((evidence.session_dir / "chunks").glob("*.json")):
        items = _read_json(path)
        for entry in items if isinstance(items, list) else []:
            if not isinstance(entry, dict) or type(entry.get("createdAt")) is not int:
                continue
            starts.append(entry["createdAt"])
            kind = _checkpoint_kind(entry)
            if kind in _REWIND_KINDS:
                evidence.rewound = True
            elif kind == "model_change":
                change = _model_change(entry, 0)
                if change.entry_id not in known:
                    known.add(change.entry_id)
                    evidence.changes.append(change)
            _add_child(evidence, entry)
    evidence.start_ms = min(starts, default=None)


def _add_child(evidence: _Evidence, entry: dict) -> None:
    value: Any = entry
    for name in ("state", "output", "_meta", "mistral.vibe.subagent"):
        value = value.get(name) if isinstance(value, dict) else None
    if isinstance(value, dict) and isinstance(value.get("childSessionId"), str) and "agentType" in value:
        evidence.children[value["childSessionId"]] = value["agentType"]


def _read_evidence(
    session_dir: Path, metadata: _Metadata, history: _History, depth: int = 0,
) -> _Evidence:
    evidence = _Evidence(
        session_dir, metadata, _running_model(session_dir, metadata),
        list(history.changes.values()), history.rewound,
    )
    try:
        _read_chunks(evidence)
    except VibeHistoryReadError:
        evidence.start_ms = None  # a history with a gap cannot show that nothing changed
    parent = _parent_dir(session_dir, metadata.parent_session_id)
    if metadata.kind == "subagent" and parent is not None and depth < _MAX_AGENT_DEPTH:
        # An unreadable parent leaves the child's calls unknown.
        with contextlib.suppress(OSError, vibe_scan.VibeReadError):
            evidence.parent = _read_evidence(
                parent, _read_metadata(parent), _read_journal(parent), depth + 1,
            )
    return evidence


def _replaces_builtin(agent_type: str | None, cwd: str | None) -> bool:
    """Whether a user's or project's agent file has a built-in type's name."""
    if agent_type is None:
        return False
    directories = [_vibe_home() / "agents"]
    if cwd is not None:
        path = Path(cwd)
        directories += [root / ".vibe" / "agents" for root in (path, *path.parents)]
    return any((directory / f"{agent_type}.toml").exists() for directory in directories)


def _model_at(evidence: _Evidence, timestamp_ms: int, sequence: int) -> tuple[str, str]:
    eligible = [
        change for change in evidence.changes
        if (change.created_at, change.sequence) <= (timestamp_ms, sequence)
    ]
    if eligible:
        change = max(eligible, key=lambda item: (item.created_at, item.sequence, item.entry_id))
        return change.model, "inferred_model"
    unknown = "unknown", "unknown_model"
    # A later change names the new model and not the one before it, and a rewind
    # may have removed a change.
    if evidence.changes or evidence.rewound:
        return unknown
    if evidence.start_ms is None or evidence.start_ms > timestamp_ms:
        return unknown
    metadata = evidence.metadata
    if metadata.parent_session_id is not None and metadata.kind in (None, "subagent"):
        parent = evidence.parent
        if parent is None or metadata.session_id not in parent.children:
            return unknown
        agent_type = parent.children[metadata.session_id]
        if agent_type not in _INHERITING_AGENTS or _replaces_builtin(agent_type, metadata.cwd):
            return unknown
        model, _ = _model_at(parent, timestamp_ms, sequence=-1)
        return (model, "parent_model") if model != "unknown" else unknown
    return (evidence.model, "session_model") if evidence.model is not None else unknown


def _project(cwd: str | None, resolve: CwdResolver | None) -> tuple[str, str | None, str | None]:
    if cwd is None:
        return "unknown", None, None
    from ccreport import scan

    name, repo = (resolve or scan.project_for_cwd)(cwd)
    return name, cwd, repo


def _record_millis(record: UsageRecord) -> int:
    return round(record.timestamp.timestamp() * 1000)


def _record_conflict(previous: UsageRecord, current: UsageRecord) -> bool:
    return (
        _record_millis(previous) != _record_millis(current)
        or previous.tokens != current.tokens
        or previous.reasoning_output_tokens != current.reasoning_output_tokens
        or previous.session_id != current.session_id
    )


def _warn(
    session_id: str, counts: Counter[str], coverage: tuple[int, int] | None = None,
) -> None:
    labels = (
        ("unknown_model", "calls have no model evidence; model unknown"),
        ("inferred_model", "calls use model-checkpoint inference"),
        ("session_model", "calls use the model of a session with no recorded model change"),
        ("parent_model", "subagent calls use their parent's model"),
        ("missing_core", "completion results had no core timestamp and were skipped"),
        ("core_without_action", "core completions had no matching action result"),
        ("duplicate", "replayed journal events were counted once"),
        ("retained", "earlier calls were retained from rotated journal segments"),
        ("hook_excluded", "calls at or after collector start were left to the hook collector"),
        ("model_conflict", "conflicting model metadata kept the first imported model"),
        ("model_resolved", "unknown models were resolved from later evidence"),
        ("metadata_missing", "session metadata was missing; project unknown"),
        ("journal_missing", "session journal was missing; cached calls were retained"),
        ("model_metadata_conflict", "session model metadata conflicts with checkpoints"),
        ("metadata_conflict", "session metadata changed; original project attribution kept"),
    )
    details = [f"{counts[name]} {label}" for name, label in labels if counts[name]]
    if coverage is not None:
        actual, expected = coverage
        details.append(
            f"imported {actual} of {expected} cumulative tokens; "
            "rotation or hook cutoff may explain the difference",
        )
    if details:
        detail = f"{session_id}: " + "; ".join(details)
        warnings.warn(SourceImportWarning(
            detail, "vibe", detail,
        ), stacklevel=2)


def parse_vibe_history(
    session_dir: Path, previous: list[UsageRecord] | None = None, *, resolve: CwdResolver | None = None,
) -> list[UsageRecord]:
    """Read one retained session and merge it with its previously cached calls."""
    metadata = _read_metadata(session_dir)
    cutoff, post_only = _hook_cutoff(metadata.session_id)
    if post_only:
        detail = (
            f"{metadata.session_id}: hook collector has post_llm events without pre_llm cutoff; "
            "history left cached"
        )
        warnings.warn(SourceImportWarning(
            detail, "vibe", detail,
        ), stacklevel=2)
        raise VibeHistoryReadError("Vibe hook collector has no pre_llm cutoff")
    history = _read_journal(session_dir)
    counts = history.counts
    if not metadata.present:
        counts["metadata_missing"] += 1
    for action_id, action in history.actions.items():
        call = history.calls.get(action_id)
        if call is None:
            counts["missing_core"] += 1
            continue
        if action.usage != call.usage or action.finish_reason != call.finish_reason:
            raise VibeHistoryReadError(f"Conflicting Vibe completion copies for {action_id}")
        if action.model is not None and call.model is not None and action.model != call.model:
            raise VibeHistoryReadError(f"Conflicting Vibe completion models for {action_id}")
    for action_id in history.calls:
        if action_id not in history.actions:
            counts["core_without_action"] += 1
    evidence = _read_evidence(session_dir, metadata, history)
    changes = sorted(
        evidence.changes,
        key=lambda item: (item.created_at, item.sequence, item.entry_id),
    )
    if changes and metadata.active_model is not None and changes[-1].model != metadata.active_model:
        counts["model_metadata_conflict"] += 1
    cutoff_ms = round(cutoff.timestamp() * 1000) if cutoff is not None else None
    project, cwd, repo = _project(metadata.cwd, resolve)
    current: list[UsageRecord] = []
    current_keys: set[str] = set()
    ordered_calls = sorted(
        history.calls.items(),
        key=lambda item: (item[1].timestamp_ms, item[1].sequence, item[0]),
    )
    for action_id, call in ordered_calls:
        if cutoff_ms is not None and call.timestamp_ms >= cutoff_ms:
            counts["hook_excluded"] += 1
            continue
        action = history.actions.get(action_id)
        explicit = call.model or (action.model if action is not None else None)
        if explicit is not None:
            model, model_source = explicit, "explicit"
        else:
            model, model_source = _model_at(evidence, call.timestamp_ms, call.sequence)
        counts[model_source] += 1
        tokens, reasoning = call.usage
        key = f"vibe-history:{metadata.session_id}:{action_id}"
        current_keys.add(key)
        current.append(UsageRecord(
            message_id=f"{metadata.session_id}:{action_id}",
            dedup_key=key,
            model=model,
            tokens=tokens,
            reasoning_output_tokens=reasoning,
            timestamp=datetime.fromtimestamp(call.timestamp_ms / 1000, UTC),
            source="vibe",
            session_id=metadata.session_id,
            thread_id=metadata.session_id,
            project=project,
            cwd=cwd,
            repo=repo,
            account_uuid=None,
            cost_usd=None,
            reported_cost_usd=None,
        ))
    merged: dict[str, UsageRecord] = {}
    for record in previous or []:
        key = record.dedup_key or record.message_id
        if cutoff_ms is not None and _record_millis(record) >= cutoff_ms:
            counts["hook_excluded"] += 1
            continue
        merged[key] = record
    for record in current:
        key = record.dedup_key or record.message_id
        old = merged.get(key)
        if old is None:
            merged[key] = record
            continue
        if _record_conflict(old, record):
            raise VibeHistoryReadError(f"Conflicting cached Vibe history for {key}")
        counts["duplicate"] += 1
        if old.model == "unknown" and record.model != "unknown":
            merged[key] = replace(old, model=record.model)
            counts["model_resolved"] += 1
        elif old.model != record.model:
            counts["model_conflict"] += 1
        if (old.project, old.cwd, old.repo) != (record.project, record.cwd, record.repo):
            counts["metadata_conflict"] += 1
    for key, record in merged.items():
        if key in current_keys:
            continue
        counts["retained"] += 1
        if record.model != "unknown":
            continue
        # The cache has no journal sequence, so a change in the same millisecond
        # does not count as before the call.
        model, _ = _model_at(evidence, _record_millis(record), sequence=-1)
        if model != "unknown":
            merged[key] = replace(record, model=model)
            counts["model_resolved"] += 1
    coverage = None
    if metadata.total_tokens is not None:
        actual = sum(record.tokens.total for record in merged.values())
        if actual != metadata.total_tokens:
            coverage = actual, metadata.total_tokens
    _warn(metadata.session_id, counts, coverage)
    return sorted(merged.values(), key=lambda record: (record.timestamp, record.message_id))
