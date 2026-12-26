"""Static tool names and the units the scanner persists for external stores."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ccreport.aggregate import UsageRecord
    from ccreport.project_identity import CwdResolver

ToolName = Literal["claude", "codex", "opencode", "vibe"]
"""The source names accepted on the wire and by the report filters."""

TOOL_NAMES: tuple[ToolName, ...] = ("claude", "codex", "opencode", "vibe")
TOOL_LABELS = {
    "claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "vibe": "Mistral Vibe",
}
ALL_SOURCES = frozenset(TOOL_NAMES)


class SourceImportWarning(RuntimeWarning):
    """Import detail for library callers, with a concise CLI summary."""

    def __init__(self, message: str, source: str, summary: str):
        super().__init__(message)
        self.source = source
        self.summary = summary


@dataclass(frozen=True)
class SourceUnit:
    """One replaceable session snapshot, including virtual paths for databases.

    Database adapters derive a deterministic signed-63-bit fingerprint as
    mtime_ns and a normalized byte count as size. Neither needs a filesystem
    entry: scan persists this identity exactly as it does a physical JSONL.
    A loader reads a changed snapshot lazily and receives its previous records;
    eager adapters leave it None and supply records directly.
    """

    path: Path
    mtime_ns: int
    size: int
    records: list[UsageRecord]
    loader: Callable[[list[UsageRecord], CwdResolver], list[UsageRecord]] | None = None


def is_claude(source: str) -> bool:
    """Whether Claude's account timeline, quotas and subscription apply."""
    return source == "claude"


def tool_label(source: str) -> str:
    """The display name for a tool, preserving unfamiliar future source names."""
    return TOOL_LABELS.get(source, source)


def parse_sources(names: Iterable[object], origin: str) -> frozenset[str]:
    """The tools a `sources` list switches on, with Claude Code always among them.

    Claude is the one tool this report exists for — its quotas, account log and
    plan prices have no meaning without it — so leaving it out of the list does
    not switch it off. An unknown name warns rather than failing, the way a
    malformed repo_roots does: a typo should not take the reports down.
    """
    enabled = {"claude"}
    for name in names:
        if isinstance(name, str) and name in ALL_SOURCES:
            enabled.add(name)
        else:
            print(f"warning: {origin}: unknown source {name!r}, expected one of "
                  f"{', '.join(TOOL_NAMES)}", file=sys.stderr)
    return frozenset(enabled)


def vibe_config_path() -> Path:
    """vibe.toml, beside ccreport.toml.

    A file of its own because ccreport.toml is one people keep in a dotfiles
    repo, and the dedup key is a secret. Beside the configured path rather than
    beside what a symlink resolves to, or it would be in that repo too.
    """
    from ccreport import project_identity

    return project_identity.CONFIG_PATH.with_name("vibe.toml")


def _vibe_string_setting(name: str) -> str | None:
    """One top-level Vibe string setting, or None when it is absent or invalid.

    vibe.toml takes precedence and ccreport.toml is read only for a name it does
    not have. A vibe.toml that cannot be read, or has an invalid value, gives no
    setting: falling back could send records under an old dedup key, and the
    server cannot dedup those against the right one.
    """
    import tomllib

    from ccreport import project_identity

    own = vibe_config_path()
    for path in (own, project_identity.CONFIG_PATH):
        try:
            with open(path, "rb") as f:
                raw = tomllib.load(f).get(name)
        except FileNotFoundError:
            continue
        except (tomllib.TOMLDecodeError, OSError) as e:
            # project_identity.repo_roots already warns about ccreport.toml.
            if path == own:
                print(f"warning: {path}: {e}; {name} is not set", file=sys.stderr)
            return None
        if raw is None:
            continue
        if not isinstance(raw, str) or not raw.strip():
            print(f"warning: {path}: {name} must be a non-empty string; ignoring it",
                  file=sys.stderr)
            return None
        return raw.strip()
    return None


def vibe_account_uuid() -> str | None:
    """The explicit Vibe account declaration, if one is valid.

    Vibe's logs name no historical billing account. A declaration is the
    user's attestation that one stable Mistral account ID covers all retained
    Vibe history on this machine; it is never inferred from a current login or
    from Claude's account log. A missing or invalid value leaves Vibe records
    unidentified rather than guessing one.
    """
    return _vibe_string_setting("vibe_account_uuid")


def vibe_dedup_key() -> str | None:
    """The shared secret for Vibe's wire dedup keys, if one is valid.

    The same value must be configured on every machine whose copies of a call
    should dedup. It is separate from push tokens and the redaction salt: those
    are per machine or per server and would give copies different keys.
    """
    path = vibe_config_path()
    try:
        if path.stat().st_mode & 0o077:
            print(f"warning: {path} is readable by other users; run chmod 600 on it",
                  file=sys.stderr)
    except OSError:
        pass  # absent, or unreadable, which reading the setting reports
    return _vibe_string_setting("vibe_dedup_key")


def enabled_sources() -> frozenset[str]:
    """Which tools this machine scans, reports and pushes: `sources` in ccreport.toml.

    No file or no key is every tool. A source left out is never discovered, so
    its logs are not parsed, and every report and push leaves out the rows the
    cache already has for it — hidden rather than deleted, so putting the name
    back restores history whose logs have since rotated away.

    Read per call rather than cached: a report calls it a handful of times and
    tests point CONFIG_PATH at a file of their own.
    """
    import tomllib

    from ccreport import project_identity

    path = project_identity.CONFIG_PATH
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f).get("sources")
    except FileNotFoundError:
        return ALL_SOURCES
    except (tomllib.TOMLDecodeError, OSError):
        # project_identity.repo_roots already warns about this file.
        return ALL_SOURCES
    if raw is None:
        return ALL_SOURCES
    if not isinstance(raw, list):
        print(f"warning: {path}: sources must be a list of tool names; ignoring it", file=sys.stderr)
        return ALL_SOURCES
    return parse_sources(raw, str(path))
