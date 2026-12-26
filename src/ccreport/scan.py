"""Read tool usage logs into the shared report cache.

Separate from ccreport.py because the detached push client sends what these
tables have and imports no rich, as accounts.py is separate for the same
reason. What a name derives from is here now, so `_script_hash` covers this
file rather than every report renderer beside it.
"""

import hashlib
import re
import sqlite3
import subprocess
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import cache
from itertools import batched
from pathlib import Path
from typing import NamedTuple

import meteorjson as orjson

from ccreport import codex_scan, project_identity, sources, vibe_history, vibe_hook, vibe_scan
from ccreport.aggregate import TokenCounts, UsageRecord
from ccreport.cache_db import (
    check_ccreport_valid,
    init_ccreport_meta,
    invalidate_ccreport,
    load_ccreport_file_meta,
    load_ccreport_records_for_paths,
    load_known_cwds,
    restamp_orphan_identities,
    save_ccreport_files,
)
from ccreport.pricing import extract_assistant_fields, usage_pricing_fields
from ccreport.speed import RequestClock, timed_model

_CONFIG_PATH = project_identity.CONFIG_PATH

_PROJECT_ROOTS = (
    Path.home() / ".claude" / "projects",
    Path.home() / ".config" / "claude" / "projects",
)

# Git remote is the durable project identity: it survives a folder being moved
# or deleted, where a path does not. Resolved lazily at parse time (only while
# the working dir still exists) and cached per cwd within a run.
_remote_cache: dict[str, str | None] = {}
# The main checkout of a linked worktree, per cwd, for the same run.
_checkout_cache: dict[str, str | None] = {}


def _normalize_remote(url: str) -> str:
    """Reduce a git remote URL to a stable host/path key.

    Handles scp-style (git@host:org/repo.git), ssh:// (with optional port),
    and https:// forms; strips credentials, port, and the .git suffix.
    """
    url = url.strip()
    url = re.sub(r"\.git$", "", url)
    m = re.match(r"^[\w.+-]+@([^:/]+):(.+)$", url)  # scp-style: git@host:path
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    m = re.match(r"^[a-z][a-z0-9+.-]*://(?:[^@/]+@)?([^:/]+)(?::\d+)?/(.+)$", url)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return url


def _resolve_remote(cwd: str) -> str | None:
    """Return the normalized origin remote for a cwd, or None.

    None when the dir is gone, it isn't a git repo, or there is no origin —
    callers then fall back to the path-based name.
    """
    if cwd in _remote_cache:
        return _remote_cache[cwd]
    result: str | None = None
    if Path(cwd).is_dir():
        try:
            out = subprocess.run(
                ["git", "-C", cwd, "config", "--get", "remote.origin.url"],
                capture_output=True, text=True, timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip():
                result = _normalize_remote(out.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            result = None
    _remote_cache[cwd] = result
    return result


def _linked_checkout(cwd: str) -> str | None:
    """The main checkout of the linked git worktree *cwd* is in, or None.

    Asked of git rather than read off the path, so it works wherever the
    worktree was made — a sibling ~/dev/<repo>-<branch> as much as one under
    <repo>/.worktrees/. A deleted worktree has no answer, and its name alone
    is not evidence of whose it was. Only consulted when the cwd has no remote
    of its own: with one, the remote already names the repo.
    """
    if cwd in _checkout_cache:
        return _checkout_cache[cwd]
    result: str | None = None
    if Path(cwd).is_dir():
        try:
            out = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--path-format=absolute",
                 "--git-common-dir", "--show-toplevel"],
                capture_output=True, text=True, timeout=5,
            )
            lines = out.stdout.splitlines() if out.returncode == 0 else []
            if len(lines) == 2:
                common, top = Path(lines[0]), Path(lines[1])
                # A submodule's common dir is .git/modules/<name> and a bare
                # repo's is the repo: neither is a worktree of a checkout.
                if common.name == ".git" and common.parent != top:
                    result = str(common.parent)
        except (OSError, subprocess.SubprocessError):
            result = None
    _checkout_cache[cwd] = result
    return result


# Loaded once for the first scratchpad and extended with the current refresh's cwds.
_known_cwds: dict[str, set[str]] | None = None


def _known_cwd_index() -> dict[str, set[str]]:
    global _known_cwds
    if _known_cwds is None:
        index: dict[str, set[str]] = {}
        for cwd in load_known_cwds():
            index.setdefault(project_identity.claude_encode(cwd), set()).add(cwd)
        _known_cwds = index
    return _known_cwds


def project_for_cwd(cwd: str) -> tuple[str, str | None]:
    """The (project, repo) a record logged from *cwd* is filed under.

    The one derivation every reader of a session log goes through — Claude
    Code's, Codex's and OpenCode's. A scratchpad cwd is first read back to the
    directory it was made for. Then the git remote names the project, looked
    up at the cwd and, failing that, at the checkout a worktree belongs to;
    without a remote, apply the checkout's usual path rule.
    """
    real = project_identity.scratchpad_origin(cwd, _known_cwd_index) or cwd
    repo = _resolve_remote(real)
    if repo:
        # Group by the repo's own name, not the full remote, so a host/org move
        # (e.g. GitLab -> GitHub) keeps history together. A true repo rename is
        # a manual `ccreport merge` away.
        return repo.rsplit("/", 1)[-1], repo
    checkout = project_identity.worktree_checkout(real) or _linked_checkout(real)
    if checkout is not None:
        repo = _resolve_remote(checkout)
        if repo:
            return repo.rsplit("/", 1)[-1], repo
    return project_identity.checkout_name(checkout or real), None


# --- File-level cache ---
# BUMP THIS when the dicts _serialize_records writes change shape:
# _deserialize_records subscripts their keys, so a stored row in the old shape
# is a KeyError, not a degraded read. check_ccreport_valid passes only when this
# number, _script_hash() and cache_db.CACHE_SCHEMA_SALT all match what was stored
# beside the rows; any one differing clears the cache and re-parses the corpus.
# Not folded into that hash even though it covers this file: the hash moves on
# every edit here, this comment included, so it can say only "something changed",
# never "the stored format did". This is the deliberate knob on the reader's
# side of the contract, as the salt is on cache_db's.
CACHE_VERSION = 5

# Freshly parsed files buffered before one write transaction. Small enough
# that a full re-parse never holds the write lock across a long stretch of
# parsing — a statusline waiting on that lock gives up after 10 s.
_SAVE_BATCH = 250

# Snapshot identity for virtual sessions, rebuilt once per discovery. Keeping
# it beside discovery lets existing CLI callers retain their list[Path] API.
_source_units: dict[Path, sources.SourceUnit] = {}


@cache
def _script_hash() -> str:
    """SHA256 of the project-naming inputs, used to invalidate the cache.

    This module, the source adapters, project_identity.py, and the repo-roots
    config shape the project names frozen into cached records at parse time, so
    editing any of them must trigger a re-parse. Nothing in ccreport.py does,
    since the parse moved here — a change to a report renderer no longer costs a
    corpus re-parse. pricing.py deliberately does not participate:
    a price change rewrites costs through the cost columns, not through names,
    and hashing it would re-parse the whole corpus every time a model is added.

    Cached because a rollup run asks twice — once for the cache contract, once
    inside the rollup fingerprint — and the answer cannot change under a
    process that is reading its own source.
    """
    h = hashlib.sha256()
    try:
        h.update(Path(__file__).read_bytes())
        h.update(Path(project_identity.__file__).read_bytes())
        h.update(Path(codex_scan.__file__).read_bytes())
        h.update(Path(sources.__file__).read_bytes())
        h.update(Path(__file__).with_name("opencode_scan.py").read_bytes())
        h.update(Path(vibe_hook.__file__).read_bytes())
        h.update(Path(vibe_scan.__file__).read_bytes())
        h.update(Path(vibe_history.__file__).read_bytes())
    except OSError:
        return ""
    try:
        h.update(_CONFIG_PATH.read_bytes())
    except OSError:
        pass  # no config is a valid state; hash covers just the code
    return h.hexdigest()


def _ensure_cache_valid(live_paths: set[str]) -> None:
    """Ensure ccreport cache is valid; invalidate and reinitialize if stale.

    *live_paths* bounds the invalidation to files still on disk — records from
    purged files can't be re-parsed, so their costs must survive. Their names
    are re-derived from the cwd they kept instead, since a hash change may be a
    change to how a name is derived; before the meta is written, so a run
    interrupted there invalidates again from the top.
    """
    sh = _script_hash()
    if not check_ccreport_valid(CACHE_VERSION, sh):
        invalidate_ccreport(live_paths)
        restamp_orphan_identities(live_paths, project_for_cwd)
        init_ccreport_meta(CACHE_VERSION, sh)


def _serialize_records(records: list) -> list[dict]:
    """Convert UsageRecords to compact cache dicts."""
    return [
        {
            **({"source": r.source, "account_uuid": r.account_uuid,
                "thread_id": r.thread_id, "reasoning_output_tokens": r.reasoning_output_tokens}
               if r.source != "claude" else {}),
            **({"provider": r.provider, "reported_cost_usd": r.reported_cost_usd}
               if r.provider is not None or r.reported_cost_usd is not None else {}),
            "mid": r.message_id,
            "model": r.model,
            "ts": r.timestamp.timestamp(),
            "sid": r.session_id,
            "project": r.project,
            "cwd": r.cwd,
            "repo": r.repo,
            "dk": r.dedup_key,
            "cost": r.cost_usd,
            "t": [r.tokens.input, r.tokens.output, r.tokens.cache_create, r.tokens.cache_read],
            "req_start": r.req_start,
            "req_end": r.req_end,
            "cache_create_1h": r.tokens.cache_create_1h,
            "fast": int(r.fast),
        }
        for r in records
    ]


def _deserialize_records(raw: list[dict]) -> list:
    """Convert compact cache dicts back to UsageRecords."""
    return [
        UsageRecord(
            source=r.get("source", "claude"),
            provider=r.get("provider"),
            reported_cost_usd=r.get("reported_cost_usd"),
            account_uuid=r.get("account_uuid"),
            thread_id=r.get("thread_id"),
            reasoning_output_tokens=r.get("reasoning_output_tokens", 0),
            message_id=r["mid"],
            model=r["model"],
            timestamp=datetime.fromtimestamp(r["ts"], tz=UTC),
            session_id=r["sid"],
            project=r["project"],
            cwd=r.get("cwd"),
            repo=r.get("repo"),
            dedup_key=r.get("dk"),
            cost_usd=r.get("cost"),
            tokens=TokenCounts(
                input=r["t"][0], output=r["t"][1],
                cache_create=r["t"][2], cache_read=r["t"][3],
                cache_create_1h=r.get("cache_create_1h", 0),
            ),
            fast=bool(r.get("fast")),
            req_start=r.get("req_start"),
            req_end=r.get("req_end"),
        )
        for r in raw
    ]


def project_display_name(project_dir: str) -> str:
    """Convert directory name like '-Users-ove-git-foo' to 'foo'."""
    parts = project_dir.strip("-").split("-")
    if parts:
        return parts[-1]
    return project_dir


def discover_jsonl_files() -> list[Path]:
    """Discover physical logs and virtual source snapshots.

    A tool switched off in `sources` is not looked for at all. Its cached rows
    then take the orphan path, as a purged log's do, which keeps them through
    an invalidation for the day the tool is switched back on.
    """
    from ccreport import opencode_scan

    global _known_cwds
    _known_cwds = None
    _source_units.clear()
    enabled = sources.enabled_sources()
    files = []
    for d in _PROJECT_ROOTS:
        if d.is_dir():
            files.extend(d.rglob("*.jsonl"))
    if "codex" in enabled:
        files.extend(codex_scan.discover_codex_files())
    if "opencode" in enabled:
        try:
            units = opencode_scan.discover_opencode_units()
        except (OSError, ValueError, sqlite3.Error) as exc:
            # Missing/unsupported stores must not overwrite cached session history
            # with empty records. Its prior rows remain on the ordinary orphan path.
            warnings.warn(sources.SourceImportWarning(
                f"OpenCode snapshot could not be read: {exc}; keeping cached history",
                "opencode", "Snapshot could not be read; keeping cached history.",
            ), stacklevel=2)
        else:
            _source_units.update((unit.path, unit) for unit in units)
            files.extend(_source_units)
    if "vibe" in enabled:
        files.extend(vibe_scan.discover_vibe_files())
        try:
            units = vibe_history.discover_vibe_history_units()
        except (OSError, ValueError) as exc:
            warnings.warn(sources.SourceImportWarning(
                f"Vibe history could not be read: {exc}; cached history is kept",
                "vibe", "Vibe history could not be read; cached history is kept.",
            ), stacklevel=2)
        else:
            _source_units.update((unit.path, unit) for unit in units)
            files.extend(unit.path for unit in units)
    return sorted(set(files))


def _resolve_from_filesystem(dir_name: str) -> str | None:
    """Reconstruct a real project name from a dash-encoded directory name.

    Claude Code encodes both '/' and '-' as '-' in projects-dir names, so a
    project at /Users/ove/git/project-name-v2 becomes
    -Users-ove-git-project-name-v2 — ambiguous without context. Try every
    possible split point and pick the one whose reconstructed path exists
    on disk; prefer the longest tail (most dashes preserved in the name).
    """
    parts = dir_name.strip("-").split("-")
    if not parts:
        return None
    for i in range(len(parts)):
        prefix = Path("/" + "/".join(parts[:i])) if i > 0 else Path("/")
        name = "-".join(parts[i:])
        if name and (prefix / name).is_dir():
            return name
    return None


def _derive_project(path: Path) -> str:
    """Derive project display name from a JSONL file's location.

    Used as fallback when records lack a cwd field. Tries to reconstruct
    the real project name against the filesystem; falls back to the
    last-segment heuristic if no real path matches.
    """
    for root in _PROJECT_ROOTS:
        try:
            rel = path.relative_to(root)
            if rel.parts:
                dir_name = rel.parts[0]
                return _resolve_from_filesystem(dir_name) or project_display_name(dir_name)
        except ValueError:
            continue
    return project_display_name(path.parent.name)


class Turn(NamedTuple):
    """One `system`/`turn_duration` line: a whole turn, prompt to done.

    Tool execution and permission waits are inside it, which is what makes it
    the wait a person sat through rather than the model's own speed. The line
    names no model, so the turn takes the model of the last reply before it.
    """

    uuid: str | None
    """The line's own uuid: a resumed session copies the line into a second
    log, and this is what the report dedups the two on."""
    ts: float
    sid: str
    model: str
    duration_ms: int


class ParsedLog(NamedTuple):
    records: list[UsageRecord]
    turns: list[Turn]


def _epoch(rec: dict) -> float | None:
    """A log line's timestamp as an epoch second, None if it has none."""
    raw = rec.get("timestamp")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.timestamp()


def parse_jsonl_file(path: Path) -> list[UsageRecord]:
    """The usage records of one JSONL file; parse_jsonl without the turns."""
    return parse_jsonl(path).records


def parse_jsonl(path: Path, *, resolve: project_identity.CwdResolver | None = None) -> ParsedLog:
    """Parse a single JSONL file into its usage records and its turn durations.

    Each record has its request's span (speed.RequestClock): the user line
    before the reply's first block to the reply's last block. Every line of a
    reply is stamped with the same pair once the file is read, because which
    line of it survives the read-time dedup is not decided here.

    A read error propagates rather than yielding the lines read so far: the
    caller writes whatever comes back over the file's complete cache entry,
    so a truncated return is permanent data loss with no error.
    """
    records = []
    turns: list[Turn] = []
    clock = RequestClock()
    last_model: str | None = None
    cwd_from_records: str | None = None

    with open(path, "rb") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = orjson.loads(line)
            except orjson.JSONDecodeError:
                continue

            if cwd_from_records is None:
                c = rec.get("cwd")
                if isinstance(c, str) and c:
                    cwd_from_records = c

            kind = rec.get("type")
            if kind == "user":
                ts_user = _epoch(rec)
                if ts_user is not None:
                    clock.user(ts_user)
                continue
            if kind == "system":
                if rec.get("subtype") == "turn_duration" and last_model is not None:
                    ts_turn = _epoch(rec)
                    duration = rec.get("durationMs")
                    if ts_turn is not None and isinstance(duration, int | float):
                        turns.append(Turn(
                            uuid=rec.get("uuid"), ts=ts_turn,
                            sid=rec.get("sessionId") or path.stem,
                            model=last_model, duration_ms=int(duration),
                        ))
                continue

            fields = extract_assistant_fields(rec)
            if fields is None:
                continue
            msg, usage, message_id, _request_id, dedup_key, ts = fields

            # `or` rather than a get() default: a key present with JSON null
            # returns None, which goes into a NOT NULL column and fails the
            # whole file's insert on every run until the JSONL changes.
            tokens = TokenCounts(
                input=usage.get("input_tokens") or 0,
                output=usage.get("output_tokens") or 0,
                cache_create=usage.get("cache_creation_input_tokens") or 0,
                cache_read=usage.get("cache_read_input_tokens") or 0,
            )
            tokens.cache_create_1h, fast = usage_pricing_fields(usage)
            tokens.cache_create_1h = min(tokens.cache_create_1h, tokens.cache_create)

            cost_usd = rec.get("costUSD")
            if cost_usd is not None:
                try:
                    cost_usd = float(cost_usd)
                except (ValueError, TypeError):
                    cost_usd = None

            model = msg.get("model") or "unknown"
            if timed_model(model):
                last_model = model
                request_key = dedup_key or message_id
                if request_key:
                    clock.block(request_key, ts.timestamp())

            records.append(UsageRecord(
                message_id=message_id,
                model=model,
                tokens=tokens,
                timestamp=ts,
                session_id=rec.get("sessionId") or path.stem,
                project="",
                cost_usd=cost_usd,
                dedup_key=dedup_key,
                fast=fast,
            ))

    if cwd_from_records:
        project, repo = (resolve or project_for_cwd)(cwd_from_records)
    else:
        project, repo = _derive_project(path), None
    for r in records:
        r.project = project
        r.cwd = cwd_from_records
        r.repo = repo
        if timed_model(r.model):
            request_key = r.dedup_key or r.message_id
            if request_key:
                r.req_start, r.req_end = clock.span(request_key)

    return ParsedLog(records, turns)


class _ChangedFile(NamedTuple):
    path: str
    mtime_ns: int
    size: int
    records: list[UsageRecord]
    turns: list[Turn]


def _parse_changed_files(
    files: list[Path], file_meta: dict[str, tuple[int, int]], unreadable: set[str],
) -> Iterator[_ChangedFile]:
    """Yield ordinary files as they are parsed, then resolve the scratchpads."""
    seen_cwds: set[str] = set()
    deferred: list[_ChangedFile] = []
    scratchpads: dict[str, list[UsageRecord]] = {}

    def resolve(cwd: str) -> tuple[str, str | None]:
        # The log that names this origin may come later in the same refresh.
        if project_identity.scratchpad_key(cwd) is not None:
            return "", None
        return project_for_cwd(cwd)

    for path in files:
        key = str(path)
        unit = _source_units.get(path)
        if unit is not None:
            mtime_ns, size = unit.mtime_ns, unit.size
        else:
            try:
                st = path.stat()
            except OSError:
                unreadable.add(key)
                continue
            mtime_ns, size = st.st_mtime_ns, st.st_size
        cached = file_meta.get(key)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            continue
        try:
            if unit is not None:
                if unit.loader is None:
                    records = unit.records
                else:
                    previous = _deserialize_records(
                        load_ccreport_records_for_paths([key]).get(key, []),
                    )
                    records = unit.loader(previous, resolve)
                turns = []
            elif vibe_scan.is_vibe_file(path):
                records, turns = vibe_scan.parse_vibe_file(path, resolve=resolve), []
            elif codex_scan.is_codex_file(path):
                records, turns = codex_scan.parse_rollout_file(path, resolve=resolve), []
            else:
                records, turns = parse_jsonl(path, resolve=resolve)
        except (OSError, UnicodeDecodeError, vibe_scan.VibeReadError):
            # Skipping the save leaves the file's previous cache entry whole;
            # this run under-reports it, the next readable parse restores it.
            # Saving a partial parse would not.
            unreadable.add(key)
            continue
        parsed = _ChangedFile(key, mtime_ns, size, records, turns)
        needs_origin = False
        for record in records:
            # OpenCode snapshots were parsed during discovery. Their names
            # all come from the cwd. A logged Codex remote already has a name.
            if record.cwd is None:
                continue
            seen_cwds.add(record.cwd)
            if (not record.project or unit is not None) and project_identity.scratchpad_key(record.cwd):
                scratchpads.setdefault(record.cwd, []).append(record)
                needs_origin = True
        if needs_origin:
            deferred.append(parsed)
        else:
            yield parsed

    if scratchpads:
        index = _known_cwd_index()
        for cwd in seen_cwds:
            index.setdefault(project_identity.claude_encode(cwd), set()).add(cwd)
        for cwd, records in scratchpads.items():
            project, repo = project_for_cwd(cwd)
            for record in records:
                record.project, record.repo = project, repo

    yield from deferred


def _refresh_changed_files(
    files: list[Path], file_meta: dict[str, tuple[int, int]],
) -> tuple[dict[str, list[UsageRecord]], set[str]]:
    """Re-parse and cache every file whose (mtime_ns, size) left the cache.

    Returns what each re-parsed file now has, plus the paths that could not
    be read at all — a caller must drop those rather than fall back to their
    cached records, which is what makes an unreadable file under-report for one
    run instead of reporting a mix of two parses.

    Saves in batches so no single transaction spans a long stretch of parsing.
    """
    fresh: dict[str, list[UsageRecord]] = {}
    unreadable: set[str] = set()
    for batch in batched(_parse_changed_files(files, file_meta, unreadable), _SAVE_BATCH, strict=False):
        save_ccreport_files(
            [(f.path, f.mtime_ns, f.size, _serialize_records(f.records)) for f in batch],
            turns={f.path: f.turns for f in batch if f.turns},
        )
        fresh.update((f.path, f.records) for f in batch)
    return fresh, unreadable


def refresh_cache() -> bool:
    """Parse into the cache every session log that has changed since the last run.

    What a report does on its way to the numbers, for a caller that needs the
    cache current and nothing else: the push, whose records come out of these
    tables and which would otherwise offer the server a corpus that stops at
    the last time someone ran the CLI.

    Returns whether every file could be read. Only a complete pass may stamp
    the index time, and that stamp is the caller's to write: kept out of this
    file, where every edit re-parses the corpus.
    """
    files = discover_jsonl_files()
    _ensure_cache_valid({str(p) for p in files})
    _, unreadable = _refresh_changed_files(files, load_ccreport_file_meta())
    return not unreadable
