"""Claude Code status line.

Receives JSON via stdin, outputs a formatted status line to stdout.

AUDIT: All calculations are documented in docs/calculation-reference.md.
       When changing any calculation, caching, or data format here,
       update that document to match.

Layout adapts to terminal width. Claude Code sets $COLUMNS itself (v2.1.153+);
/dev/tty is only a fallback for direct invocation. See LAYOUT_WIDE_COLS:
  >= 150 columns: 2 lines (top+session | usage+costs)
  <  150 columns: 4 lines (top | session | usage | costs)
A session name, when shown, is the last line in both layouts.

Toggle sections via environment variables (1=enabled, 0=disabled):
  CLAUDE_STATUSLINE_MODEL_BANNER            — colored banner showing the active model (default 0)
  CLAUDE_STATUSLINE_RED                     — recolor entire status line red, any model (default 0)
  CLAUDE_STATUSLINE_HAIKU_RED               — recolor entire status line red when on Haiku
  CLAUDE_STATUSLINE_TIMESTAMP               — HH:MM invocation timestamp
    CLAUDE_STATUSLINE_TIMESTAMP_EPOCH       — render that HH:MM from this epoch
                                              instead of the wall clock
  CLAUDE_STATUSLINE_SESSION_ID              — short session UUID
  CLAUDE_STATUSLINE_SESSION_NAME            — session name, the one other Claude
                                              sessions address this one by
  CLAUDE_STATUSLINE_HOSTNAME                — green hostname (default 0)
  CLAUDE_STATUSLINE_DIR                     — blue project directory
  CLAUDE_STATUSLINE_SANDBOX                 — sbx/!sbx badge from merged Claude settings
  CLAUDE_STATUSLINE_DSP                     — orange DSP marker when started with
                                              --dangerously-skip-permissions
  CLAUDE_STATUSLINE_GIT                     — branch + indicators
    CLAUDE_STATUSLINE_GIT_DIFFSTAT          — working-tree +N-N inside the git indicators
  CLAUDE_STATUSLINE_DOGCAT                  — dcat issue tracker counts
  CLAUDE_STATUSLINE_CHANGES                 — cumulative lines added/removed (entire invocation) (default 0)
  CLAUDE_STATUSLINE_RENDER_TIME             — how long this render took, in-process
                                              and, when the wrapper exports
                                              CLAUDE_STATUSLINE_TOTAL_TOKEN, the whole
                                              Python invocation as timed by bash
                                              (0.001s/0.046s) (default 0)
  CLAUDE_STATUSLINE_SESSION                 — model, context window %
    CLAUDE_STATUSLINE_COST                  — session cost
    CLAUDE_STATUSLINE_CACHE_HIT             — cache hit rate % (default 0)
    CLAUDE_STATUSLINE_TOK_S                 — output tok/s of the session's last
                                              finished reply of 100+ tokens (default 0)
    CLAUDE_STATUSLINE_EFFORT                — reasoning effort level, as Extra; folded
                                              into MODEL_BANNER when that is on
    CLAUDE_STATUSLINE_THINKING              — nothink marker when thinking is off
  CLAUDE_STATUSLINE_USABLE_CTX               — base ctx% on where auto-compact starts
                                               (its window minus the ~33k reserve)
  CLAUDE_STATUSLINE_CTX_GREEN                — ctx% green below the 50% yellow threshold
                                               instead of dim grey (default 0)
  CLAUDE_STATUSLINE_USER                    — email address of the signed-in account (default 0)
  CLAUDE_STATUSLINE_ORG                     — its organization name; parenthesized after the
                                              email when USER is on too (default 0)
  CLAUDE_STATUSLINE_BATTERY                 — battery % / state / time remaining (pmset) (default 0)
  CLAUDE_STATUSLINE_SESSIONS                — active sessions in last 15 min (default 0)
  CLAUDE_STATUSLINE_USAGE                   — Claude usage (session/week % with countdowns)
    CLAUDE_STATUSLINE_WEEKLY_PACE           — weekly pace indicator (3d14h/7d(3d10h) +21%;
                                              "7d@5d" when CLAUDE_CODE_PACE_DAYS is not 7)
    CLAUDE_STATUSLINE_SONNET                — Sonnet usage %
    CLAUDE_STATUSLINE_SONNET_THRESHOLD      — hide Sonnet below this % (default 25)
    CLAUDE_STATUSLINE_SCOPED                — per-model weekly limit (label from the model)
    CLAUDE_STATUSLINE_SCOPED_THRESHOLD      — hide scoped limit below this % (default 25)
    CLAUDE_STATUSLINE_SCOPED_MODE           — always / off / current: show the scoped
                                              segment regardless, never, or only when the
                                              session has spent on the capped model —
                                              selected or run by a subagent (default current)
    CLAUDE_STATUSLINE_EXTRA                 — Extra usage spent/limit + per-window deltas (S/W)
    CLAUDE_STATUSLINE_EXTRA_SESSION_THRESHOLD — show Extra when S% >= this (default 60)
    CLAUDE_STATUSLINE_TTL                   — time until next usage fetch (default 0;
                                              only when S/W are not on stdin, which on
                                              Pro/Max is the pre-first-message render)
    CLAUDE_STATUSLINE_HISTORIC_COST         — entire historic cost line (6H/12H/24H/7D/30D/AT)
      CLAUDE_STATUSLINE_6H_COST            — rolling 6-hour cost (default 0)
      CLAUDE_STATUSLINE_12H_COST           — rolling 12-hour cost (default 0)
      CLAUDE_STATUSLINE_24H_COST           — rolling 24-hour cost
      CLAUDE_STATUSLINE_7D_COST            — rolling 7-day cost
      CLAUDE_STATUSLINE_30D_COST           — rolling 30-day cost
      CLAUDE_STATUSLINE_AT_COST            — all-time cost (when > 30D)
  CLAUDE_STATUSLINE_USAGE_JSON              — pre-provided usage JSON (skips usage_api.py)
  CLAUDE_STATUSLINE_UPDATE                  — a line of its own when a Homebrew-installed
                                              ccreport is behind the newest release, from a
                                              check that runs twice a day against GitHub's API

Other environment variables:
  CLAUDE_STATUSLINE_LINE<n>_MSG             — text appended to rendered line n (n is 1-4) after
                                              the usual ' · ' separator; a slot past the last
                                              line becomes a line of its own
    CLAUDE_STATUSLINE_LINE<n>_COLOR         — that text's color by name: red, green, yellow,
                                              blue, magenta, cyan, white, grey, orange
                                              (default and fallback grey)
  CCQUOTA_STOP                              — the quota guard's stop percentage; while it is
                                              set, the rate-limit group carries a Q segment
  CCQUOTA_WARN                              — its warn percentage, rendered before the stop one
  CCQUOTA_STOP_SESSION, CCQUOTA_WARN_SESSION,
  CCQUOTA_STOP_WEEK, CCQUOTA_WARN_WEEK      — lines for the 5-hour and weekly windows alone,
                                              each rendered after the global pair as S or W;
                                              with both set and no Sonnet or scoped reading,
                                              the pair governs nothing and is dropped
  CLAUDE_CODE_PACE_DAYS                     — pace window in days (1-7, default 7)
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator

    from ccreport.cache_db import RateLimitSample

# socket, sqlite3 and subprocess are imported inside the functions that use
# them, for the same reason cache_db is below: none of them is reachable from a
# fast-path render, and `import sqlite3` alone dlopens _sqlite3 and executes
# dbapi2 — which would defeat the lazy cache_db import outright.

# cache_db (and with it sqlite3's machinery) is imported lazily, inside the
# functions that touch the database: a fast-path render (_load_fetched hit)
# reads no database at all, and the import is a measurable slice of its runtime.
# pricing stays eager — rendering the usage line needs it on every path.
from ccreport.pricing import (
    OTHER_FAMILY,
    ROLLING_WINDOWS,
    SESSION_WINDOW_S,
    WEEK_WINDOW_S,
    SessionUsage,
    compute_costs,
    compute_session_usage,
    model_family,
    pace_days,
    quota_rebase_epoch,
    rolling_cost_keys,
    window_start_epoch,
)

# Thresholds and layout constants
BATT_WARN_PCT = 40         # % — yellow warning when discharging
BATT_CRIT_PCT = 20         # % — red alert when discharging
STALE_THRESHOLD_S = 3600   # seconds before usage data is considered too old
STALE_GRACE_S = 1800       # age the stale marker waits for when S/W have no native source
# The 10-minute usage TTL, and the one place it is named. usage_api.CACHE_MAX_AGE
# and the two `max_age: int = 600` defaults in cache_db (read_usage_cache,
# read_cost_summary) are the same 600 s, spelled out rather than imported because
# cache_db must not import the render path. Change one, change all four.
USAGE_FETCH_INTERVAL_S = 600    # normal cadence when the API is actually needed
USAGE_HEARTBEAT_S = 3600   # ceiling on API staleness when nothing needs it now
NEAR_THRESHOLD_MARGIN = 10  # % below a display threshold that still warrants fetching
# Also the costs-only refresh cadence: _fetch_usage spawns --costs-only on its
# `cost_summary is None` branch, so this — not USAGE_FETCH_INTERVAL_S — sets how
# often a detached subprocess rescans the whole JSONL corpus. The 300 s gap
# between the two is deliberate — aligning them to 600 for consistency runs that
# rescan half again as often.
COST_SUMMARY_MAX_AGE = 900  # seconds the cached compute_costs() result stays usable
# How old the stored summary may be and still supply the project cost split once
# the COST_SUMMARY_MAX_AGE read has missed. Four unwritten refreshes; past that a
# render shows the machine-wide total alone rather than an hour-old split.
COST_SUMMARY_FALLBACK_MAX_AGE = 3600
FAST_TTL_S = 15            # seconds a render may reuse the previous render's fetch results
# Every 36 hours, which is what the update line is worth: releases land weeks
# apart and nobody upgrades on the hour. The stamp behind this is written by
# the child on every outcome, so an unreachable API waits the same interval as
# an answered one instead of spawning a process per render.
UPDATE_CHECK_INTERVAL_S = 129_600
EXTRA_ACCRUAL_PCT = 90     # session % from which extra credits could start accruing
LAYOUT_WIDE_COLS = 150     # terminal columns threshold for 2-line layout
SESSION_WINDOW_MS = 900_000  # 15 min — active sessions lookback

# How long a render will wait for the SQLite write lock (cache_db reads this
# from the environment; its own default is 10 s, for the CLI tools). A render
# that waits prints nothing at all, where one that gives up prints the same
# line with a slightly stale stat — so it gives up almost immediately.
RENDER_DB_TIMEOUT_S = "0.25"

def _env(name: str, default: str = "1") -> str:
    return os.environ.get(f"CLAUDE_STATUSLINE_{name}", default)


def _on(name: str, default: bool = True) -> bool:
    return _env(name, "1" if default else "0") != "0"


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _get_terminal_cols() -> int:
    """Get terminal width. Tries $COLUMNS first, then /dev/tty ioctl."""
    cols_env = os.environ.get("COLUMNS", "")
    if cols_env:
        try:
            return int(cols_env)
        except ValueError:
            pass
    try:
        import fcntl
        import struct
        import termios

        with open("/dev/tty") as tty:
            packed = fcntl.ioctl(tty.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
            _, cols, _, _ = struct.unpack("HHHH", packed)
            if cols > 0:
                return cols
    except (OSError, ImportError):
        pass
    return 80


# --- ANSI helpers ---

# Two-tier dimming: structural/stable info uses SUBDUED (very dim),
# dynamic/changing info uses the standard dim grey (0;90).
SUBDUED = "\033[38;5;242m"  # 256-color dark grey — structural info
RST = "\033[0m"

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
# A model badge: bold white on a background, opened and closed in one run.
_BADGE_RE = re.compile(r"\033\[1;97;[0-9;]+m[^\033]*\033\[0m")


def _vis_len(text: str) -> int:
    """Visible character count — what the terminal renders, ANSI stripped."""
    return len(_ANSI_RE.sub("", text))


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m"


def _force_red(text: str) -> str:
    """Strip existing ANSI color codes and recolor everything bold bright red.

    The model badge keeps its own colors — it is the one token whose background
    still has to read at a glance once the rest of the line is flat red.
    """
    badges: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        badges.append(m.group(0))
        return f"\0{len(badges) - 1}\0"

    out = f"\033[1;91m{_ANSI_RE.sub('', _BADGE_RE.sub(_stash, text))}\033[0m"
    for i, badge in enumerate(badges):
        out = out.replace(f"\0{i}\0", f"{RST}{badge}\033[1;91m")
    return out


# Colors CLAUDE_STATUSLINE_LINE<n>_COLOR accepts, as the codes the rest of the
# file already writes. A name outside this map renders in SUBDUED rather than
# failing: a typo in a shell rc must not cost the whole line.
_MSG_COLORS = {
    "red":     "0;31",
    "green":   "0;32",
    "yellow":  "0;33",
    "blue":    "0;34",
    "magenta": "0;35",
    "cyan":    "0;36",
    "white":   "0;97",
    "grey":    "38;5;242",
    "gray":    "38;5;242",
    "orange":  "38;5;208",
}


def _append_custom_msgs(lines: list[str], dot: str) -> None:
    """Append CLAUDE_STATUSLINE_LINE<n>_MSG to line n, for n in 1..4.

    A slot past the last rendered line becomes a line of its own instead of
    padding the gap — the layout is 2 to 5 lines deep depending on width, so
    LINE4 on a two-line render would otherwise print two blank lines to reach
    its number.
    """
    for idx in range(1, 5):
        msg = _env(f"LINE{idx}_MSG", "")
        if not msg:
            continue
        code = _MSG_COLORS.get(_env(f"LINE{idx}_COLOR", "").strip().lower(), "38;5;242")
        text = _c(code, msg)
        if idx <= len(lines):
            lines[idx - 1] = f"{lines[idx - 1]}{dot}{text}"
        else:
            lines.append(text)


# Levels whose own name doesn't capitalize into a word.
_EFFORT_LABELS = {"xhigh": "Extra"}


def _effort_label(level: str) -> str:
    return _EFFORT_LABELS.get(level, level.capitalize())


def _model_banner(model: str, effort: str = "") -> str:
    """Render an inverse-color banner showing the active model.

    Stands in for the plain model name in the session segment, so it carries the
    whole name rather than just the family. `effort` folds inside the background
    instead of trailing it — the banner has to stay one bold-white run for
    _force_red's _BADGE_RE to stash it whole.
    """
    if not _on("MODEL_BANNER", default=False) or not model:
        return ""
    m_low = model.lower()
    if "haiku" in m_low:
        # Different red than Opus when HAIKU_RED is on, magenta otherwise.
        bg = "48;5;196" if _on("HAIKU_RED") else "45"
    elif "sonnet" in m_low:
        bg = "44"  # blue
    elif "opus" in m_low:
        bg = "48;5;93"    # deep purple
    elif "fable" in m_low:
        bg = "48;5;28"   # green — clear of the reds, blue, purple
    else:
        bg = "100"  # bright black / grey fallback
    # Drops the "(1M context)" suffix Opus carries in display_name.
    label = re.sub(r"\s*\(.*\)\s*$", "", model).strip().upper()
    # Capitalized, no parens: inside the badge the effort needs no bracketing to
    # separate it from the shouted model name, only a different case.
    if effort:
        label = f"{label} {_effort_label(effort)}"
    return f"\033[1;97;{bg}m {label} \033[0m"


# --- ISO timestamp helpers ---


def _parse_iso_epoch(iso: str) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (ValueError, OSError):
        return None


# --- Git ---


def _start_git(cwd: str) -> dict[str, subprocess.Popen[bytes]]:
    import subprocess

    procs: dict[str, subprocess.Popen[bytes]] = {}
    if not _on("GIT"):
        return procs
    base = ["git", "-C", cwd, "--no-optional-locks"]

    def spawn(cmd: list[str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    try:
        procs["status"] = spawn([*base, "status", "--porcelain=v1", "-b"])
        procs["stash"] = spawn([*base, "stash", "list"])
        if _on("GIT_DIFFSTAT"):
            # The costliest of the four — it refreshes the index and diffs every
            # tracked path — and _render_git drops the result unless this same
            # toggle is on, so it is spawned only when something will read it.
            procs["diffstat"] = spawn(
                [*base, "diff", "--shortstat", "HEAD", "--", ":(top,exclude).dogcats"]
            )
        # rev-parse doesn't need --no-optional-locks
        procs["toplevel"] = spawn(["git", "-C", cwd, "rev-parse", "--show-toplevel"])
    except FileNotFoundError:
        return {}
    return procs


class GitInfo(NamedTuple):
    status_out: str
    stash_out: str
    toplevel: str
    branch: str
    insertions: int
    deletions: int


_EMPTY_GIT = GitInfo("", "", "", "", 0, 0)


def _collect_git(
    procs: dict[str, subprocess.Popen[bytes]],
) -> GitInfo:
    import subprocess

    if not procs:
        return _EMPTY_GIT
    GIT_TIMEOUT = 5

    def _read(name: str) -> str:
        proc = procs.get(name)
        if proc is None:
            return ""
        try:
            return (proc.communicate(timeout=GIT_TIMEOUT)[0] or b"").decode()
        except subprocess.TimeoutExpired:
            proc.kill()
            return ""

    status_out = _read("status")
    stash_out = _read("stash").strip()
    toplevel = _read("toplevel").strip()
    diffstat = _read("diffstat").strip()
    branch = ""
    if status_out:
        first = status_out.split("\n", 1)[0].removeprefix("## ")
        first = re.sub(r"^No commits yet on ", "", first)
        branch = first.split("...", 1)[0].split(" [", 1)[0]
    insertions = deletions = 0
    if diffstat:
        m = re.search(r"(\d+) insertion", diffstat)
        if m:
            insertions = int(m.group(1))
        m = re.search(r"(\d+) deletion", diffstat)
        if m:
            deletions = int(m.group(1))
    return GitInfo(status_out, stash_out, toplevel, branch, insertions, deletions)


# --- Battery (pmset) ---


def _start_battery() -> subprocess.Popen[bytes] | None:
    import subprocess

    if not _on("BATTERY", default=False):
        return None
    try:
        return subprocess.Popen(
            ["pmset", "-g", "batt"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return None


_BATT_RE = re.compile(r"(\d+)%;\s*([\w ]+?);(?:\s*(\d+:\d+)\s+remaining)?")


def _collect_battery(proc: subprocess.Popen[bytes] | None) -> dict:
    """Parse pmset -g batt output into {pct, state, time}."""
    import subprocess

    if proc is None:
        return {}
    try:
        out, _ = proc.communicate(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        proc.kill()
        return {}
    if not out:
        return {}
    m = _BATT_RE.search(out.decode("utf-8", errors="replace"))
    if not m:
        return {}
    return {"pct": int(m.group(1)), "state": m.group(2), "time": m.group(3) or ""}


def _render_battery(batt: dict) -> str:
    """Render battery stats: BAT:65%↓3:43 (discharging) / BAT:80%⚡0:31 (charging)."""
    if not batt:
        return ""
    pct = batt["pct"]
    state = batt["state"]
    discharging = state == "discharging"
    # Alert colors only when discharging and low; otherwise subdued
    if discharging and pct <= BATT_CRIT_PCT:
        val_col = "\033[0;31m"
    elif discharging and pct <= BATT_WARN_PCT:
        val_col = "\033[0;33m"
    else:
        val_col = SUBDUED
    sym = "↓" if discharging else "⚡" if state == "charging" else ""
    t = batt["time"]
    t_str = t if t and t != "0:00" and state in ("discharging", "charging") else ""
    return f"{SUBDUED}BAT:{val_col}{pct}%{sym}{t_str}{RST}"


# --- Permission mode ---


def _start_dsp_check(memoized: bool | None = None) -> subprocess.Popen[bytes] | None:
    """Start ps to walk the ancestor chain for --dangerously-skip-permissions.

    Claude Code may spawn the statusline through one or more shells, so the
    immediate parent isn't necessarily the claude binary. ps -Aww gives us
    untruncated args for every process; we walk pid→ppid until we hit init.

    The answer is fixed for the claude process's lifetime — its argv was decided
    at launch — so _fetch_all memoizes it and passes *memoized* on every later
    render, which is what keeps this off the slow path entirely.

    Not for the session id's lifetime, though: `--resume` reuses it under a new
    process. `bin/clear-statusline-memo.sh`, wired as a SessionStart hook, drops
    the memo; without that hook a session resumed with the flag keeps the verdict
    from the launch that lacked it.
    """
    import subprocess

    if memoized is not None or not _on("DSP"):
        return None
    try:
        return subprocess.Popen(
            ["ps", "-Awwo", "pid=,ppid=,args="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, FileNotFoundError):
        return None


DSP_FLAG = "--dangerously-skip-permissions"


def _kill(proc: subprocess.Popen[bytes] | None) -> None:
    """Kill a helper subprocess if it is still around. Never raises."""
    if proc is None:
        return
    try:
        proc.kill()
    except OSError:
        pass


def _collect_dsp(proc: subprocess.Popen[bytes] | None) -> bool | None:
    """Whether an ancestor carries the DSP flag, or None when ps said nothing.

    None is not False: it is what stops _fetch_all memoizing a verdict the walk
    never actually reached, which would otherwise stick for the whole session.
    """
    import subprocess

    if proc is None:
        return None
    try:
        out, _ = proc.communicate(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass
        return None
    if not out:
        return None
    # Only the flag's presence is kept, not the argv it was found in: the walk
    # inspects some five of these entries and every retained string is a full
    # untruncated command line of a process nobody will ask about.
    procs: dict[int, tuple[int, bool]] = {}
    for line in out.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        procs[pid] = (ppid, len(parts) > 2 and DSP_FLAG in parts[2])
    cur = os.getppid()
    while cur > 1:
        entry = procs.get(cur)
        if not entry:
            break
        ppid, has_flag = entry
        if has_flag:
            return True
        cur = ppid
    return False


def _render_dsp(active: bool) -> str:
    if not active:
        return ""
    return "\033[38;5;208mDSP\033[0m"


# --- Usage data ---


def _adjust_passed_resets(data: dict, now: float) -> dict:
    """Zero out percentages for rate limit windows whose reset time has passed.

    When stale data shows e.g. S:80% but the session has already reset,
    the actual utilization is near 0. Showing the old value is misleading.
    """
    if not data:
        return data
    for pct_key, reset_key in [
        ("session_percent", "session_reset"),
        ("week_percent", "week_reset"),
        ("sonnet_percent", "sonnet_reset"),
        ("scoped_percent", "scoped_reset"),
    ]:
        reset_iso = data.get(reset_key)
        if reset_iso:
            epoch = _parse_iso_epoch(str(reset_iso))
            if epoch is not None and epoch <= now:
                data[pct_key] = 0
                del data[reset_key]
    return data


def _native_rate_limits(data: dict) -> dict:
    """Rate limits Claude Code sends on stdin — current on every render, no fetch.

    Pro/Max only, and absent until the first API response of the session; each
    window can be absent on its own. resets_at is epoch seconds here, converted
    to ISO so the rest of the pipeline reads it like the cached OAuth values.
    Percentages arrive as floats and are rounded to match the cache's ints.
    """
    rl = data.get("rate_limits") or {}
    out: dict = {}
    for window, pct_key, reset_key in (
        ("five_hour", "session_percent", "session_reset"),
        ("seven_day", "week_percent", "week_reset"),
    ):
        w = rl.get(window) or {}
        try:
            pct = w.get("used_percentage")
            if pct is None:
                continue
            out[pct_key] = round(float(pct))
        except (TypeError, ValueError):
            continue
        resets = w.get("resets_at")
        if resets:
            try:
                out[reset_key] = datetime.fromtimestamp(float(resets)).isoformat()  # noqa: DTZ006
            except (TypeError, ValueError, OSError, OverflowError):
                pass
    return out


def _api_fetch_needed(usage: dict, native_rl: dict, now: float) -> bool:
    """Whether the usage API can still change what the render shows.

    S and W arrive natively on stdin, so the API is only worth calling for the
    fields it alone supplies: Sonnet %, the scoped per-model limit, and Extra
    spend. When none of those can surface, the call is skipped and costs are
    refreshed locally instead.

    A heartbeat still fires every USAGE_HEARTBEAT_S. Without it the cached
    Sonnet/scoped percentages could only ever justify a fetch using their own
    frozen values — a quota climbing past its threshold would never be noticed.
    """
    if not native_rl:
        return True  # no native S/W — the API is the only source for them
    upd_epoch = _parse_iso_epoch(str(usage.get("last_updated", "") or ""))
    if upd_epoch is None:
        return True  # cold cache — fetch once to learn what applies
    if now - upd_epoch >= USAGE_HEARTBEAT_S:
        return True
    # Extra is displayed once the session window crosses its threshold — which
    # some profiles set to 0, making it permanent. A frozen $0 is still harmless
    # there: extra credits only accrue after the 5-hour window is exhausted. So
    # refresh it when spend has actually started, or when the window is close
    # enough that spend could start before the next heartbeat.
    if _on("EXTRA"):
        try:
            s_pct = int(native_rl.get("session_percent", 0) or 0)
        except (TypeError, ValueError):
            s_pct = 0
        # The threshold comparison is the render's, against the native reading
        # rather than the cached one.
        if _extra_threshold_met(s_pct):
            try:
                spent = float(usage.get("extra_spent") or 0)
            except (TypeError, ValueError):
                spent = 0.0
            if spent > 0 or s_pct >= EXTRA_ACCRUAL_PCT:
                return True
    # Sonnet and scoped: track once the cached value is within reach of showing.
    for on_key, pct_key, thr_key in (
        ("SONNET", "sonnet_percent", "SONNET_THRESHOLD"),
        ("SCOPED", "scoped_percent", "SCOPED_THRESHOLD"),
    ):
        if not _on(on_key):
            continue
        raw = usage.get(pct_key)
        if raw is None or raw == "":
            continue  # null on this plan — nothing to track
        try:
            pct = int(raw)
        except (TypeError, ValueError):
            continue
        if pct >= _env_int(thr_key, 25) - NEAR_THRESHOLD_MARGIN:
            return True
    return False


def _refresh_env() -> dict[str, str]:
    """Environment for the detached refresh: the render's own settings removed.

    That subprocess is the writer every render is waiting on, so it needs
    cache_db's patient default — inheriting the render's quarter-second would
    make it abandon the refresh whenever another writer got there first.

    It is also the process the day's snapshot is deferred *to*: off the render
    path and already the one doing the slow work, so the copy costs nobody a
    frame. Dropped unconditionally — a user who wants no snapshots at all says
    so with CLAUDE_CACHE_SNAPSHOT_DISABLE, which is passed through untouched.
    """
    env = dict(os.environ)
    if env.get("CLAUDE_CACHE_DB_TIMEOUT") == RENDER_DB_TIMEOUT_S:
        del env["CLAUDE_CACHE_DB_TIMEOUT"]
    env.pop("CLAUDE_CACHE_SNAPSHOT_DEFER", None)
    # The refresh runs as `-m ccreport.usage_api`, so the child resolves the
    # package off its own sys.path, not the parent's. Under the wrapper that is
    # src/, put there by argv; under an installed ccreport it is site-packages.
    # Only the first needs help, and prepending this package's already-resolved
    # parent covers both without a second way to find it.
    pkg_root = str(Path(__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_root}{os.pathsep}{existing}" if existing else pkg_root
    return env


def _spawn_usage_refresh(
    session_id: str, cwd: str, usage: dict, *, costs_only: bool,
    native_rl: dict | None = None,
) -> None:
    """Spawn the detached refresh subprocess (survives parent kill).

    Both spawns carry the window bounds, native stdin readings first. The
    cached row's session_reset can be null right after a rollover — an API
    response that omits resets_at writes the column as an explicit null — and
    compute_costs omits session_window_cost when it has no bound, so a refresh
    told only the cached value re-persists the previous window's total.
    A native reset that has already passed is harmless:
    window_start_epoch reads it as the start of the current window.
    """
    import subprocess

    # -m, not the module's path: run as a script it would be __main__ with the
    # package unimported, and its own `from ccreport.cache_db import ...` would
    # fail. _refresh_env puts the package root on the child's PYTHONPATH.
    cmd = [sys.executable, "-m", "ccreport.usage_api",
           "--session", session_id, "--cwd", cwd]
    if costs_only:
        cmd.append("--costs-only")
    else:
        cmd += ["--wait-timeout", "4"]
    rl = native_rl or {}
    for flag, key in (("--session-reset", "session_reset"), ("--week-reset", "week_reset")):
        val = _ustr(rl, key) or _ustr(usage, key)
        if val:
            cmd += [flag, val]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_refresh_env(),
        )
    except OSError:
        pass


def _fetch_usage(
    session_id: str, cwd: str, native_rl: dict, cost_summary: dict | None,
) -> dict:
    """Usage data: the env var, else the cached row — stale behind a detached refresh.

    A fresh row is returned as is; a stale one is returned all the same, after
    spawning `-m ccreport.usage_api` to refresh it for the next render. That
    subprocess is detached (start_new_session=True) so it survives the parent
    being killed by the statusline framework (e.g. tmux interval).

    When the API cannot affect the render the spawn becomes --costs-only, which
    skips the network entirely but keeps the cost windows current. A fresh row
    spawns it too when *cost_summary* has expired: the row is global and the
    summary is per project, so one project's session keeping the row fresh would
    otherwise leave every other project's summary unwritten indefinitely.

    The singleton usage row is read exactly once here, and every decision below
    is a predicate over that one dict: freshness, whether the API could still
    change the render, what to hand the refresh. *cost_summary* is None when
    the render's cached summary has expired.
    """
    now = time.time()
    pre = os.environ.get("CLAUDE_STATUSLINE_USAGE_JSON", "")
    if pre:
        try:
            return _adjust_passed_resets(json.loads(pre), now)
        except json.JSONDecodeError:
            return {}
    import sqlite3

    try:
        from ccreport import cache_db

        row = cache_db.read_usage_stale() or {}
        fresh = cache_db.usage_is_fresh(row, USAGE_FETCH_INTERVAL_S)
        blocked = not fresh and cache_db.is_fetch_blocked()
        costs_due = cost_summary is None and _on("HISTORIC_COST")
        costs_blocked = fresh and costs_due and cache_db.is_costs_refresh_blocked()
    except sqlite3.OperationalError:
        # Only the first-touch schema bootstrap takes a write lock on this
        # path — WAL readers do not block — but a render with no usage data
        # still beats a render that raised.
        return {}
    if fresh:
        # The row is global and the summary is per project, so a session in one
        # project keeping this row fresh used to stop every other project's
        # summary from ever being rewritten — and week_model_costs, which has no
        # column here, reaches the render through that summary alone.
        if costs_due and not costs_blocked:
            _spawn_usage_refresh(session_id, cwd, row, costs_only=True, native_rl=native_rl)
        return _adjust_passed_resets(row, now)
    if blocked:
        # A lock is held or the API is in error backoff: spawning anything
        # would be pointless, so flag the age and let the render say so.
        if row:
            row["_stale"] = True
        return _adjust_passed_resets(row, now)
    if _api_fetch_needed(row, native_rl, now):
        _spawn_usage_refresh(session_id, cwd, row, costs_only=False, native_rl=native_rl)
    elif cost_summary is None:
        # API data is deliberately left to age; only refresh costs, and only
        # when the summary the render reads has actually expired.
        _spawn_usage_refresh(session_id, cwd, row, costs_only=True, native_rl=native_rl)
    # Return stale data for this render; fresh data will be in cache next call
    return _adjust_passed_resets(row, now)


def _check_fetch_backoff() -> bool:
    """cache_db.check_fetch_backoff behind the lazy import.

    Two render-side call sites consult it, both only on already-degraded lines
    (stale data, no native S/W) — so the healthy fast path never pays the
    cache_db import for it.
    """
    from ccreport import cache_db

    return cache_db.check_fetch_backoff()


# --- Dcat status ---


def _fetch_dcat(cwd: str) -> dict:
    """Count dcat issues by status, reading .dogcats/issues.jsonl directly.

    Parsing dogcat's own storage instead of importing the library keeps this
    script free of third-party dependencies, so the statusline still renders on
    machines without dogcat. The trade is a coupling to the on-disk format: if
    that changes, the dc[] badge disappears rather than the statusline breaking.

    issues.jsonl is an append log — later records for an id supersede earlier
    ones, and tombstoned issues are dropped. Archived issues live in
    .dogcats/archive/ and are excluded, which matches plain `dcat list`.
    """
    if not _on("DOGCAT") or not cwd:
        return {}
    try:
        latest: dict[str, dict] = {}
        with open(f"{cwd}/.dogcats/issues.jsonl", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("record_type") == "issue":
                    latest[rec["id"]] = rec
        by_status: dict[str, int] = {}
        for rec in latest.values():
            if rec.get("deleted_at"):
                continue
            status = rec.get("status")
            if status:
                by_status[status] = by_status.get(status, 0) + 1
        return {"by_status": by_status}
    except Exception:  # noqa: BLE001
        return {}


# --- Cache stats accumulation ---


def _accumulate_cache_stats(
    session_id: str,
    cache_read: int,
    cache_create: int,
    input_fresh: int,
    total_in_tokens: int,
) -> tuple[int, int, int]:
    """Accumulate per-message cache stats. Returns (cum_fresh, cum_create, cum_read).

    total_in_tokens is the change key, not a running total: since v2.1.132 it is
    the current context input, which equals the sum of the three current_usage
    input fields. A changed value means a new API response; equality means the
    same one we already counted, and the DAL suppresses the write — the guard
    that keeps repeat renders (refreshInterval, mode changes) from
    double-counting. A context that shrinks after /compact still accumulates.
    Two consecutive responses with an identical input total undercount by one;
    the payload carries no per-message id to key on instead.

    The addition itself happens in SQL, so two renders of the same session
    cannot both read the old totals and both write old+delta.
    """
    if not session_id:
        return 0, 0, 0
    from ccreport import cache_db

    return cache_db.accumulate_cache_stats(
        session_id, total_in_tokens, input_fresh, cache_create, cache_read,
    )


# --- Account capture ---

# Where Claude Code keeps the signed-in account. A config directory holds it on
# some installs and $HOME on others, and an upgrade leaves both behind, so the
# directories are tried first and the home file is what answers when neither is
# there.
CLAUDE_CONFIG_DIRS = (Path.home() / ".claude-config", Path.home() / ".claude")
CLAUDE_CONFIG_JSON = Path.home() / ".claude.json"


def _config_json_path() -> Path:
    """The config file to read: the first candidate that exists, home last."""
    for directory in CLAUDE_CONFIG_DIRS:
        candidate = directory / ".claude.json"
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return CLAUDE_CONFIG_JSON


def _capture_account(memo: dict | None = None, now: float | None = None) -> None:
    """Note the signed-in account when it differs from the last one recorded.

    The render is the only capture point: nothing else reads this file, and the
    session JSONL never names an account, so a mid-session /login that goes
    unrecorded here is one ccreport can never attribute. cache_db writes only on
    an actual change, so the usual render pays a read and a SELECT.

    The file is large — hundreds of kilobytes — and holds one key this cares
    about, so *memo* carries the (path, mtime_ns, size) the last parse saw and
    an unchanged stamp skips the parse. The path is in the stamp because
    _config_json_path can start answering with a different file mid-session.
    Pass no memo to force the parse.

    *now* is the render's instant, which the rate-limit snapshot of the same
    render is stamped with. Both writes have to carry it: the capture used to
    take its own time.time() at write time and landed milliseconds after a
    snapshot the render had already taken, so `ccreport limits` read the window
    that opened at a plan change against the event before it and named the tier
    the account had just left.

    Best-effort: any failure costs the change log one sample, never the status
    line. docs/calculation-reference.md section 9.1 enumerates them.
    """
    try:
        path = _config_json_path()
        stamp = None
        if memo is not None:
            st = path.stat()
            stamp = [str(path), st.st_mtime_ns, st.st_size]
            if memo.get("account") == stamp:
                return
        oauth = json.loads(path.read_bytes()).get("oauthAccount")
        if isinstance(oauth, dict):
            from ccreport import cache_db

            cache_db.record_account_event(oauth, now=now)
        # Only a parse that got all the way through earns the skip; a torn read
        # or a database held by another writer has to be retried next render.
        if memo is not None and stamp is not None:
            memo["account"] = stamp
    except Exception:  # noqa: BLE001
        pass


def _last_tier_change(week_reset: str = "") -> float | None:
    """When a plan change or an early reset restarted *week_reset*'s quota, or None.

    A rebase restarts every percentage under it without moving a reset time, so
    this is the instant the readings on screen started counting from. Read on
    the slow path and carried in the usage dict: the render path reaches it per
    frame and must not open the cache to do it.

    A change the readings never followed is not a rebase. quota_rebase_epoch
    wants a fall in the stored samples beside the logged change, so a receipt
    date typed into the timeline mid-week leaves the pace measuring the seven
    days the window actually ran. This render's own sample is written after this
    call, which costs a rebase one render before the dagger appears.

    Best-effort, like the capture above: an unreadable log costs the segment its
    dagger and its corrected span, never the status line.
    """
    try:
        now = time.time()
        return quota_rebase_epoch(window_start_epoch(week_reset, WEEK_WINDOW_S, now), now)
    except Exception:  # noqa: BLE001
        return None


def _render_account() -> str:
    """Who this session bills to: email, organization, or both.

    Source is the change log _capture_account writes, not the config file: the
    log is what ccreport attributes records to, so the segment and the reports
    name one account by one name, and a render whose memo skipped the parse
    still has the newest event to read.

    Both toggles off returns before the SELECT — a segment nobody displays is
    not worth a database read on every slow render. Empty too until the first
    capture, and when the captured event carried neither field.
    """
    want_user, want_org = _on("USER", default=False), _on("ORG", default=False)
    if not (want_user or want_org):
        return ""
    try:
        from ccreport import cache_db

        row = cache_db.read_latest_account() or {}
    except Exception:  # noqa: BLE001
        return ""
    user = (row.get("email") or "") if want_user else ""
    org = (row.get("organization_name") or "") if want_org else ""
    if user and org:
        return f"{SUBDUED}{user} ({org}){RST}"
    return f"{SUBDUED}{user or org}{RST}" if user or org else ""


# --- Update check ---


def _spawn_update_check() -> None:
    """Start the detached check. Same shape and the same reasons as the usage refresh."""
    import subprocess

    try:
        subprocess.Popen(
            [sys.executable, "-m", "ccreport.update_check"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_refresh_env(),
        )
    except OSError:
        pass


def _render_update(now: float) -> str:
    """Whether a newer release exists than this Homebrew install, plus the spawn that refreshes it.

    Slow path only, which is what the one meta read buys: the rendered string
    goes into the fetch cache beside the other rendered segments, so the
    fast path neither reads the database nor re-spawns.

    Three things have to hold before the line appears. A tag was stored; the
    check is recent enough to still describe the world; and the version it
    compared is still the one installed — an upgrade between the check and the
    render silences the line rather than letting it repeat an answer the user
    has already acted on.
    """
    if not _on("UPDATE"):
        return ""
    from ccreport import update_check

    if not update_check.is_brew_install():
        return ""  # every other install updates by a route this cannot name
    try:
        from ccreport import cache_db

        checked_at, compared_version, latest = cache_db.read_update_check()
    except Exception:  # noqa: BLE001 — a busy database costs the line, not the render
        return ""
    if now - checked_at >= UPDATE_CHECK_INTERVAL_S:
        _spawn_update_check()
    if not latest or now - checked_at >= update_check.UPDATE_MAX_AGE_S:
        return ""
    current = update_check.installed_version()
    if not current or compared_version != current:
        return ""
    if not update_check.is_newer(latest, current):
        return ""
    return (f"\033[0;33m↑ ccreport {latest} is available, run{RST}"
            f"{SUBDUED} 'brew upgrade {update_check.BREW_FORMULA}' {RST}"
            f"\033[0;33mto update{RST}")


_PUSH_CONFIG = Path.home() / ".config" / "ccreport" / "push.toml"
"""Where `ccreport server connect` writes the machine's servers and tokens.

Spelled here rather than imported from push.py, which imports sqlite3 and the
account timeline: this file's whole job on the render path is one stat.
"""


def _spawn_push(now: float) -> None:
    """Start the detached push, if the machine has a server and is due one.

    Two gates before anything is spawned. No push.toml means the machine has
    not opted in and nothing runs at all — one stat, on the slow path only. And
    one meta key says when the next attempt is allowed, which the child writes
    on every outcome, failure included: an unreachable server then costs one
    process per interval rather than one per render.

    That key is the whole of what this knows. How far the interval widens after
    a failure, and which servers are due, are push.py's business — and push.py
    is deliberately not imported here, since it brings sqlite3, the account
    timeline and the override rules with it.
    """
    if not _on("PUSH") or not _PUSH_CONFIG.exists():
        return
    try:
        from ccreport import cache_db

        if now < cache_db.read_push_next_attempt():
            return
    except Exception:  # noqa: BLE001 — a busy database costs the push, not the render
        return

    import subprocess

    try:
        subprocess.Popen(
            [sys.executable, "-m", "ccreport.push"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_refresh_env(),
        )
    except OSError:
        pass


# --- Rate limit history capture ---


def _rl_sample(
    window: str, pct: object, resets_at: object, model: str | None, source: str, now: float,
) -> RateLimitSample | None:
    """One utilization sample, or None when the reading is not usable as history.

    A window with no reset time is dropped rather than stored with a placeholder:
    resets_at is what ties samples of the same window instance together, so a row
    without a real one belongs to no window and cannot be plotted against any.

    A reset already in the past is dropped for the reason _adjust_passed_resets
    exists — the percentage still on hand describes the window that just ended,
    and the display substitutes 0 for it. Either value stamped with the current
    time is a fabricated sample of the new window.

    A reset further out than cache_db.RL_MAX_LOOKAHEAD_S is dropped in the same
    spirit: Claude Code sends resets_at = 9999999999 on stdin where it has no
    real one, and no window this side of 2286 resets that far ahead. Stored, it
    is a permanent row describing a window that never existed.

    What is stored is the reset time normalized to the minute, not as read. The
    percent gate in record_rate_limit_snapshots only bounds a window instance at
    ~100 rows while every render of one window agrees on its resets_at, and the
    API's raw float does not — see cache_db.rl_window_key.
    """
    if pct is None or resets_at is None:
        return None
    try:
        used = float(pct)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        resets = float(resets_at)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    except (TypeError, ValueError):
        return None
    from ccreport import cache_db

    # Both bounds against the reading rather than the normalized value: what is
    # being judged here is whether the API said something usable.
    if resets <= now or resets - now > cache_db.RL_MAX_LOOKAHEAD_S:
        return None

    return cache_db.RateLimitSample(
        window, used, cache_db.rl_window_key(resets), model, source,
    )


def _rl_samples(data: dict, usage_data: dict, now: float) -> list[RateLimitSample]:
    """Every window this render can see, as samples to offer the change gate.

    S and W come from the raw stdin dict, not from _native_rate_limits: that one
    rounds to whole percent to match the cache's ints, and how fast a window
    fills is exactly what the rounding throws away. Sonnet and the scoped limit
    have no native source, so they come from the usage cache — already ints, and
    stale between fetches, which costs nothing because the gate in cache_db
    drops a re-offered reading.
    """
    samples = []
    rl = data.get("rate_limits") or {}
    for key, window in (("five_hour", "session"), ("seven_day", "week")):
        w = rl.get(key) or {}
        sample = _rl_sample(
            window, w.get("used_percentage"), w.get("resets_at"), None, "stdin", now,
        )
        if sample:
            samples.append(sample)
    for pct_key, reset_key, window, model in (
        ("sonnet_percent", "sonnet_reset", "sonnet", None),
        ("scoped_percent", "scoped_reset", "scoped", usage_data.get("scoped_model")),
    ):
        reset_iso = usage_data.get(reset_key)
        sample = _rl_sample(
            window,
            usage_data.get(pct_key),
            _parse_iso_epoch(str(reset_iso)) if reset_iso else None,
            model,
            "api",
            now,
        )
        if sample:
            samples.append(sample)
    return samples


def _snapshot_rate_limits(
    data: dict, usage_data: dict, now: float, *, test_mode: bool,
) -> None:
    """Persist how full each rate limit window is, when the reading has moved.

    The render is the capture point for the same reason it is for the account:
    the live percentages are all there is. Claude Code sends the current reading
    and keeps no history, and a session JSONL records tokens, not quota — so a
    window that fills and resets unobserved leaves nothing for a report to read.

    Skipped for `-t`/`-t0` and whenever CLAUDE_STATUSLINE_USAGE_JSON is set.
    Both are fabricated readings meant for eyeballing a layout, and this table
    is permanent history that no later render can correct.

    Best-effort, like every other bookkeeping write in the render: the short
    RENDER_DB_TIMEOUT_S makes a contended DB cost one sample rather than the
    status line.
    """
    if test_mode or os.environ.get("CLAUDE_STATUSLINE_USAGE_JSON"):
        return
    try:
        samples = _rl_samples(data, usage_data, now)
        if samples:
            from ccreport import cache_db

            cache_db.record_rate_limit_snapshots(samples, now)
    except Exception:  # noqa: BLE001
        pass


# Layout guard on the quota file, matching quota_guard.QUOTA_FILE_SCHEMA — the
# reader drops a shape it does not know. tests/test_quota_guard.py asserts the
# two agree.
_QUOTA_FILE_SCHEMA = 1


def _save_quota_reading(session_id: str, data: dict, now: float, *, test_mode: bool) -> None:
    """Stamp the stdin S/W reading for the quota guard hooks to read.

    rate_limit_snapshots stores a row only when a reading moves, so its newest
    ts dates the last change; the guard needs the last observation, and this
    file is it.

    Written only while CCQUOTA_STOP is set, which the hooks read from the same
    claude process environment this render inherits — an unarmed session pays
    one getenv.
    """
    if test_mode or not session_id or not os.environ.get("CCQUOTA_STOP"):
        return
    rl = data.get("rate_limits") or {}
    windows = {}
    for key, window in (("five_hour", "session"), ("seven_day", "week")):
        w = rl.get(key) or {}
        pct, resets = w.get("used_percentage"), w.get("resets_at")
        if pct is None or not resets:
            continue
        try:
            windows[window] = {"percent": float(pct), "resets_at": float(resets)}
        except (TypeError, ValueError):
            continue
    # Written even with no windows under it: the stamp is what proves a render
    # happened, and the guard falls back to the usage row from there.
    path = _session_state_path(session_id, ".quota")
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps({"schema": _QUOTA_FILE_SCHEMA, "ts": now, "windows": windows}),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# --- Section renderers ---


def _render_timestamp() -> str:
    if not _on("TIMESTAMP"):
        return ""
    epoch_env = os.environ.get("CLAUDE_STATUSLINE_TIMESTAMP_EPOCH", "")
    if epoch_env:
        try:
            ts = datetime.fromtimestamp(int(epoch_env)).strftime("%H:%M")  # noqa: DTZ006
        except (ValueError, OSError):
            ts = datetime.now().strftime("%H:%M")  # noqa: DTZ005
    else:
        ts = datetime.now().strftime("%H:%M")  # noqa: DTZ005
    return f"{SUBDUED}{ts}{RST}"


def _render_session_id(session_id: str) -> str:
    if not _on("SESSION_ID") or not session_id:
        return ""
    return f"{SUBDUED}{session_id.rsplit('-', 1)[-1]}{RST}"


# Every running Claude Code session writes <pid>.json here; its `name` is the
# address ListAgents shows other sessions, and what /rename changes.
CLAUDE_SESSIONS_DIR = Path.home() / ".claude" / "sessions"


def _session_name(data: dict, session_id: str) -> str:
    """The name other sessions message this one by, or "" when unknown.

    stdin's session_name wins where Claude Code sends it. Otherwise the session
    file whose sessionId matches: the file is keyed by Claude's pid, and the
    wrapper scripts in between mean os.getppid() is not that pid.
    """
    sent = data.get("session_name")
    if isinstance(sent, str) and sent.strip():
        return sent.strip()
    if not session_id:
        return ""
    try:
        files = list(CLAUDE_SESSIONS_DIR.glob("*.json"))
    except OSError:
        return ""
    for path in files:
        try:
            rec = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("sessionId") == session_id:
            name = rec.get("name")
            return name.strip() if isinstance(name, str) else ""
    return ""


def _render_session_name(data: dict, session_id: str) -> str:
    if not _on("SESSION_NAME"):
        return ""
    name = _session_name(data, session_id)
    return f"{SUBDUED}{name}{RST}" if name else ""


def _render_hostname() -> str:
    if not _on("HOSTNAME", default=False):
        return ""
    import socket

    return _c("0;32", socket.gethostname().split(".")[0])


def _render_dir(cwd: str, toplevel: str) -> str:
    if not _on("DIR"):
        return ""
    if toplevel:
        repo = os.path.basename(toplevel)
        rel = cwd.removeprefix(toplevel)
        return _c("0;34", f"{repo}{rel}")
    return _c("0;34", os.path.basename(cwd))


def _claude_settings(cwd: str, toplevel: str) -> Iterator[dict]:
    """Each readable Claude settings file, highest precedence first: local, project, user."""
    files: list[Path] = []
    root = Path(toplevel) if toplevel else (Path(cwd) if cwd else None)
    if root:
        files.append(root / ".claude" / "settings.local.json")
        files.append(root / ".claude" / "settings.json")
    files.append(Path.home() / ".claude" / "settings.json")
    for path in files:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            yield data


def _render_sandbox(cwd: str, toplevel: str) -> str:
    """Show sbx/!sbx from merged Claude settings.

    Walks local → project → user settings; first file with sandbox.enabled wins.
    Empty when unset everywhere.

    Up to three opens and parses for a value that changes when the user edits a
    settings file, so it is resolved on the slow path and cached in _Fetched:
    an edit shows up within FAST_TTL_S rather than on the very next render.
    """
    if not _on("SANDBOX"):
        return ""
    for data in _claude_settings(cwd, toplevel):
        sb = data.get("sandbox")
        if isinstance(sb, dict) and "enabled" in sb:
            return _c("0;32", "sbx") if sb["enabled"] else f"{SUBDUED}!sbx{RST}"
    return ""


def _render_git(
    git_status: str, stash_out: str, branch: str, insertions: int, deletions: int,
) -> str:
    if not _on("GIT") or not branch:
        return ""
    lines = git_status.strip().split("\n")
    branch_line = lines[0] if lines else ""
    files = lines[1:] if len(lines) > 1 else []

    # One pass over the porcelain lines for every indicator; each flag below
    # used to be its own any() over the same list.
    conflict = staged = renamed = deleted = unstaged = untracked = False
    for f in files:
        if not f:
            continue
        x, y = f[0], f[1] if len(f) >= 2 else ""
        if y:
            # Merge conflicts (UU, AA, DD, AU, UA, DU, UD)
            conflict = conflict or "U" in (x + y) or (x + y) in ("DD", "AA")
            unstaged = unstaged or y in "MD"
        staged = staged or x in "MARCD"
        renamed = renamed or x == "R"
        deleted = deleted or x == "D"
        untracked = untracked or f.startswith("??")

    ind = ""
    if conflict:
        ind += _c("0;31", "=")
    # Ahead / behind
    ahead = behind = 0
    if "[" in branch_line:
        m = re.search(r"ahead (\d+)", branch_line)
        if m:
            ahead = int(m.group(1))
        m = re.search(r"behind (\d+)", branch_line)
        if m:
            behind = int(m.group(1))
    if ahead and behind:
        ind += _c("0;33", f"⇕⇡{ahead}⇣{behind}")
    elif ahead:
        ind += _c("0;32", f"⇡{ahead}")
    elif behind:
        ind += _c("0;31", f"⇣{behind}")
    if stash_out:
        ind += _c("0;35", "$")
    if staged:
        ind += _c("0;32", "+")
    if renamed:
        ind += _c("0;33", "»")
    if deleted:
        ind += _c("0;31", "✘")
    if unstaged:
        ind += _c("0;31", "!")
    if untracked:
        ind += _c("0;37", "?")
    if (insertions or deletions) and _on("GIT_DIFFSTAT"):
        ind += f'{_c("0;32", f"+{insertions}")}{_c("0;31", f"-{deletions}")}'
    if ind:
        return f"{_c('0;33', branch)}[{ind}]"
    return _c("0;33", branch)


def _render_dogcat(dcat_data: dict) -> str:
    if not dcat_data:
        return ""
    by = dcat_data.get("by_status", {})
    ip = by.get("in_progress", 0)
    ir = by.get("in_review", 0)
    if not ip and not ir:
        return ""
    parts = ""
    if ip:
        parts += _c("0;33", f"◐ {ip}")
    if ir:
        parts += _c("0;36", f"?{ir}")
    return f"dc[{parts}]"


# How far below the auto-compact window Claude Code compacts. Not documented as a
# number: the docs' two examples (400k compacts near 367k, 1M near 967k) and the
# preTokens logged by real compactions at 400k and 850k windows both put it here.
AUTOCOMPACT_BUFFER = 33_000

# The window Claude Code picks for a model with a native 1M context when none is
# configured, or when the setting is "auto".
AUTO_COMPACT_DEFAULT = 400_000


def _parse_window(value: object) -> int:
    """Tokens from an auto-compact window setting. 0 for "auto" or anything unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", str(value).strip().lower())
    if not m:
        return 0
    tokens = int(float(m[1]) * {"": 1, "k": 1_000, "m": 1_000_000}[m[2]])
    return tokens if tokens >= 100_000 else 0


def _is_model_key(key: str, model_id: str) -> bool:
    """Whether a modelSettings key names *model_id*.

    A canonical key also covers the dated, [1m], Bedrock and Vertex spellings,
    but "claude-opus-5" must not match claude-opus-5-6.
    """
    name = re.escape(key.removesuffix("[1m]"))
    return bool(key) and bool(
        re.search(rf"(?:^|[./]){name}(?:$|\[|@|-v\d|-\d{{8}})", model_id)
    )


def _configured_window(model_id: str, cwd: str, toplevel: str) -> int:
    """The auto-compact window the user configured, or 0 when none is.

    CLAUDE_CODE_AUTO_COMPACT_WINDOW beats the settings files, and within one
    file the model's own entry beats the top-level key. "auto" is an answer too:
    it ends the search, so a lower-precedence file cannot override it.

    The --autocompact flag and managed settings are not visible here;
    _compact_window notices when the reading disagrees with this value.
    """
    env = _parse_window(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", ""))
    if env:
        return env
    for data in _claude_settings(cwd, toplevel):
        models = data.get("modelSettings")
        for key, entry in models.items() if isinstance(models, dict) else ():
            if (
                isinstance(entry, dict)
                and "autoCompactWindow" in entry
                and _is_model_key(key, model_id)
            ):
                return _parse_window(entry["autoCompactWindow"])
        if "autoCompactWindow" in data:
            return _parse_window(data["autoCompactWindow"])
    return 0


def _compact_window(configured: int, ctx_size: int, used: str, total_in: int) -> int:
    """The auto-compact window this session is running under.

    Stdin carries no such field, but since Claude Code 2.1.336 used_percentage is
    total_input_tokens over that window, which tells the candidates apart: the
    configured window, the default, and the model's full context (auto-compact
    off, or an older Claude Code). When none fits, as with --autocompact 500k,
    the window is worked out from the reading. The percentage is a whole number,
    so that leaves a range, and the roundest size in it is used: the raw quotient
    would change on every render.
    """
    if ctx_size <= 0:
        return 0
    known = [min(w, ctx_size) for w in (configured, AUTO_COMPACT_DEFAULT, ctx_size) if w > 0]
    pct = float(used) if used else 0.0
    if total_in <= 0 or pct <= 0:
        return known[0]

    def fits(window: int) -> bool:
        return abs(min(100.0, total_in * 100 / window) - pct) < 1

    for window in known:
        if fits(window):
            return window
    estimate = min(ctx_size, round(total_in * 100 / pct))
    for step in (100_000, 50_000, 10_000):
        window = round(estimate / step) * step
        if 0 < window <= ctx_size and fits(window):
            return window
    return estimate


def _usable_ctx(window: int) -> int:
    """Tokens the session can fill before auto-compact normally starts."""
    if _on("USABLE_CTX") and window > AUTOCOMPACT_BUFFER:
        return window - AUTOCOMPACT_BUFFER
    return window


def _used_tokens(used: str, window: int, total_in: int) -> int | None:
    """Input tokens in context, exact where possible. None when unknown.

    total_input_tokens is the sum of the three current_usage input fields, the
    same input-only basis used_percentage reports, so preferring it costs nothing
    and avoids reconstructing tokens from an integer percentage — 1% is 8.5k
    tokens on an 850k window. It reads 0 before the first API response and again
    after /compact until the next call, which is where used_percentage fills in.
    """
    if total_in > 0:
        return total_in
    if used and window > 0:
        return round(window * float(used) / 100)
    return None


def _render_ctx_pct(used_tokens: int | None, window: int, label: bool) -> str:
    """Context fill.

    Labelled "ctx:5%" only where it has no token counts to sit behind — glued
    to them as "47k/817k:6%", the counts are the label.
    """
    if used_tokens is None or window <= 0:
        return ""
    used_int = min(100, math.ceil(used_tokens * 100 / _usable_ctx(window)))
    low = "32" if _on("CTX_GREEN", default=False) else "90"
    col = "31" if used_int >= 70 else "33" if used_int >= 50 else low
    lead = "\033[0;90mctx:" if label else "\033[0;90m:"
    return f"{lead}\033[0;{col}m{used_int}%\033[0m"


def _render_changes(lines_added: int, lines_removed: int) -> str:
    if not _on("CHANGES", default=False):
        return ""
    if not lines_added and not lines_removed:
        return ""
    return f'{_c("0;32", f"+{lines_added}")} {_c("0;31", f"-{lines_removed}")}'


def _usage_color(pct: int) -> str:
    if pct >= 85:
        return "31"
    if pct >= 65:
        return "33"
    return "90"


def _usage_countdown(reset_iso: str, now_epoch: float) -> str:
    epoch = _parse_iso_epoch(reset_iso)
    if epoch is None or epoch <= now_epoch:
        return ""
    d = int(epoch - now_epoch)
    if d >= 86400:
        return f"{d // 86400}d{(d % 86400) // 3600}h"
    if d >= 3600:
        return f"{d // 3600}h{(d % 3600) // 60}m"
    return f"{d // 60}m"


def _usage_reset_clock(reset_iso: str, now_epoch: float) -> str:
    """Local wall-clock time the window resets at, e.g. "16:30"."""
    epoch = _parse_iso_epoch(reset_iso)
    if epoch is None or epoch <= now_epoch:
        return ""
    return datetime.fromtimestamp(epoch).strftime("%H:%M")  # noqa: DTZ006


def _compact_dh(seconds: float) -> str:
    """Days and hours: "3d14h", "0d5h", "6d"."""
    d = int(seconds // 86400)
    h = int((seconds % 86400) // 3600)
    return f"{d}d{h}h" if h > 0 else f"{d}d"


def _rebase_epoch(usage: dict) -> float | None:
    """The quota restart a slow render read, as an epoch.

    Carried in the usage dict rather than read here: _weekly_pace runs on every
    frame and the account log is a database the fast path may not open.
    """
    value = usage.get("tier_changed_at")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _weekly_pace(
    w_pct_s: str, reset_iso: str, now: float, *, countdown: bool = True,
    rebased_at: float | None = None,
) -> str:
    """Weekly pace indicator: compare actual usage % to expected % based on elapsed time.

    Expected = how far through the PACE_DAYS window we are (time-based, not day-based).
    Display: "{el_d}d{el_h}h/7d {sign}{delta}%"

    The elapsed figure is measured against the seven days the window actually
    runs, while the delta is paced against CLAUDE_CODE_PACE_DAYS. When the two
    differ the window reads "7d@5d", so the segment names both rather than
    labelling a paced delta with the calendar window.

    rebased_at is when a plan change or an early reset restarted the quota, which
    neither does by moving the reset time. The reading then counts from there and has the rest
    of the window to fill, so the span becomes reset minus the rebase and the
    label carries the dagger `ccreport limits` marks such a row with. Pacing a
    fresh plan's four hours against the old plan's five days reports a session
    at its ceiling as far under budget.

    countdown=False drops the "(4d2h)" parenthetical, for a second segment sharing
    a reset with one already on screen.
    """
    if not _on("WEEKLY_PACE"):
        return ""
    if not w_pct_s:
        return ""
    reset_epoch = _parse_iso_epoch(reset_iso)
    week_start = window_start_epoch(reset_iso, WEEK_WINDOW_S, now)
    if reset_epoch is None or week_start is None:
        return ""
    try:
        actual = int(w_pct_s)
    except ValueError:
        return ""
    pace = pace_days()
    span_s = float(WEEK_WINDOW_S)
    mark = ""
    if rebased_at is not None and week_start < rebased_at < reset_epoch:
        week_start, span_s, mark = rebased_at, reset_epoch - rebased_at, "\u2020"
    elapsed_s = now - week_start
    elapsed_frac = elapsed_s / span_s
    if elapsed_frac <= 0 or elapsed_frac > 1:
        return ""
    # Expected usage: the whole quota gone in pace_days of the window's seven,
    # which on a rebased window is that same fraction of what is left (cap 100)
    expected = min(elapsed_frac * (WEEK_WINDOW_S / (pace * 86400)) * 100, 100)
    delta = actual - expected
    elapsed_str = _compact_dh(elapsed_s)
    week_d = WEEK_WINDOW_S // 86400
    span_str = _compact_dh(span_s) if mark else f"{week_d}d"
    window_str = span_str + mark + ("" if pace == week_d else f"@{pace}d")
    remain_s = int(reset_epoch - now)
    if remain_s > 0 and countdown:
        cd = _usage_countdown(reset_iso, now)
        time_part = f"{elapsed_str}/{window_str}({cd})"
    else:
        time_part = f"{elapsed_str}/{window_str}"
    d_round = round(delta)
    sign = "+" if d_round >= 0 else ""
    return f"\033[0;90m{time_part} {sign}{d_round}%\033[0m"


def _usage_combined(
    label: str, pct_s: str, reset_iso: str, cost_s: str, now: float,
    *, pace: str = "", clock: bool = False, countdown: bool = True,
) -> str:
    """Render compact usage: W:26% $293 1d6h/7d 5d17h

    clock appends the wall-clock reset time to the countdown: "1h20m(16:30)".
    countdown=False drops it, for a segment whose reset is already on screen.
    """
    if not pct_s:
        return ""
    try:
        pct = int(pct_s)
    except ValueError:
        return ""
    col = _usage_color(pct)
    parts = [f"\033[0;90m{label}:\033[0;{col}m{pct}%\033[0m"]
    if cost_s and cost_s not in ("0", "0.0", "0.0000", ""):
        try:
            rounded = math.ceil(float(cost_s))
            if rounded > 0:
                parts.append(f"\033[0;90m${rounded}\033[0m")
        except ValueError:
            pass
    if pace:
        parts.append(pace)
    elif countdown:
        cd = _usage_countdown(reset_iso, now)
        if cd:
            at = _usage_reset_clock(reset_iso, now) if clock else ""
            parts.append(f"\033[0;90m{cd}({at})\033[0m" if at else f"\033[0;90m{cd}\033[0m")
    return " ".join(parts)


def _usage_cost(label: str, val: str, project_val: str = "") -> str:
    if not val or val in ("0", "0.0", "0.0000", ""):
        return ""
    try:
        v = float(val)
    except ValueError:
        return ""
    rounded = math.ceil(v)
    if rounded == 0:
        return ""
    DIM = "\033[0;90m"
    # Show label $project/$total when project cost differs from total
    if project_val and project_val not in ("0", "0.0", "0.0000", ""):
        try:
            p_rounded = math.ceil(float(project_val))
            if 0 < p_rounded < rounded:
                return f"{SUBDUED}{label} {DIM}${p_rounded}/${rounded}{RST}"
        except ValueError:
            pass
    return f"{SUBDUED}{label} {DIM}${rounded}{RST}"



def _fmt_money(v: str) -> str:
    f = f"{float(v):.2f}"
    f = re.sub(r"\.00$", "", f)
    return re.sub(r"(\.[^0])0$", r"\1", f)


SESSIONS_TAIL_LINES = 100   # history entries the 15-minute window can span
SESSIONS_TAIL_BYTES = 96 * 1024  # tail read that comfortably holds that many


def _render_sessions(cwd: str, now: float) -> str:
    """Active sessions: distinct projects from history in last 15 min.

    history.jsonl is append-only and never pruned, so it is seeked into rather
    than iterated: only the last SESSIONS_TAIL_BYTES are read, and the first
    line of that read is dropped because a byte offset lands mid-record.
    """
    if not _on("SESSIONS", default=False):
        return ""
    history = Path.home() / ".claude" / "history.jsonl"
    try:
        cutoff_ms = int(now * 1000) - SESSION_WINDOW_MS
        projects: set[str] = set()
        with open(history, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - SESSIONS_TAIL_BYTES))
            lines = f.read().split(b"\n")
        if size > SESSIONS_TAIL_BYTES:
            del lines[0]
        for line in lines[-SESSIONS_TAIL_LINES:]:
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if entry.get("timestamp", 0) >= cutoff_ms:
                proj = entry.get("project", "")
                if proj and proj != cwd:
                    projects.add(proj)
        count = len(projects)
        if count > 0:
            col = "31" if count >= 4 else "33" if count >= 2 else ""
            if col:
                return f"{SUBDUED}+\033[0;{col}m{count}{SUBDUED}sess{RST}"
            return f"{SUBDUED}+{count}sess{RST}"
    except OSError:
        pass
    return ""


def _extra_deltas(current_spent: float, usage: dict, now: float) -> dict[str, float | None]:
    from ccreport import cache_db

    return cache_db.compute_extra_window_deltas(
        current_spent,
        window_start_epoch(usage.get("session_reset", ""), SESSION_WINDOW_S, now),
        window_start_epoch(usage.get("week_reset", ""), WEEK_WINDOW_S, now),
    )


def _ustr(d: dict, key: str) -> str:
    return str(d.get(key, "") or "")


def _pct_str(d: dict, key: str) -> str:
    """A percentage as a string. 0 is a reading; absent is not — unlike _ustr.

    _ustr collapses 0 to "" via `or`, which is right for a cost and wrong for a
    quota: 0% means the window just reset, and the segment should render it.
    """
    raw = d.get(key, "")
    return str(raw) if raw is not None and raw != "" else ""


def _extra_threshold_met(session_percent: object) -> bool:
    """Whether the session window is far enough along for Extra to matter.

    One comparison for the fetch decision and the render decision: if they
    disagree, a fetch spends a subprocess on a field the render then drops. A
    missing or unreadable percentage is not a reading, so the answer is no — a
    threshold pinned to 0 must not turn "unknown" into "over the line". A real
    0 does count.
    """
    if session_percent is None or session_percent == "":
        return False
    try:
        pct = int(str(session_percent))
    except (TypeError, ValueError):
        return False
    return pct >= _env_int("EXTRA_SESSION_THRESHOLD", 60)


def _extra_is_material(usage: dict) -> bool:
    """Whether the Extra segment is both displayed and carrying real spend.

    Some profiles pin EXTRA_SESSION_THRESHOLD to 0, so being on screen says
    nothing on its own; only actual spend makes its age worth flagging.
    """
    if not _on("EXTRA"):
        return False
    try:
        if float(usage.get("extra_spent") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    return _extra_threshold_met(usage.get("session_percent"))


def _fetch_ttl(usage: dict, now: float) -> str:
    """Countdown to the next usage-API fetch, empty when overdue or unknown."""
    upd_epoch = _parse_iso_epoch(_ustr(usage, "last_updated"))
    if upd_epoch is None:
        return ""
    ttl_s = int(USAGE_FETCH_INTERVAL_S - (now - upd_epoch))
    if ttl_s <= 0:
        return ""
    return f"{SUBDUED}TTL:{ttl_s // 60}m{ttl_s % 60}s{RST}"


def _scoped_week_cost(usage: dict, scoped_model: str) -> str:
    """What the model-scoped quota's window has cost, from the week breakdown.

    The scoped limit is a weekly one, so its cost is week_cost narrowed to the
    family it caps. Empty when the breakdown is missing — a cost summary
    written before it existed — or carries no such family, and the segment then
    renders as it did before, percentage and pace alone.
    """
    by_family = usage.get("week_model_costs")
    if not isinstance(by_family, dict):
        return ""
    return _ustr(by_family, model_family(scoped_model))


def _scoped_model_in_use(usage: dict, scoped_model: str) -> bool:
    """Whether the capped model is the one the session is spending on.

    The selected model is only half of it: a Task subagent runs whatever model
    its definition names, so an Opus session dispatching Fable subagents burns
    the Fable quota with nothing on stdin to say so. `_session_families` holds
    the families the session's own log carries, subagent records included, and
    answers the other half. Empty on a session whose log has not been read yet,
    which leaves the selected model deciding alone.

    A quota named after a model this build does not know falls back to the
    selected model too: its family would be OTHER_FAMILY, which the synthetic
    records in an ordinary log already match, and the segment would then show
    for every session.
    """
    if scoped_model.lower() in _ustr(usage, "_current_model").lower():
        return True
    family = model_family(scoped_model)
    if family == OTHER_FAMILY:
        return False
    families = usage.get("_session_families")
    return isinstance(families, (list, tuple, set, frozenset)) and family in families


# The four windows quota_guard.WINDOW_LABELS names, as this render holds them:
# the usage key, the tag an override renders under, and the two variables
# quota_guard.WINDOW_ENV reads for it. Sonnet and scoped take no override.
_QUOTA_WINDOWS = (
    ("session_percent", "S", "CCQUOTA_WARN_SESSION", "CCQUOTA_STOP_SESSION"),
    ("week_percent", "W", "CCQUOTA_WARN_WEEK", "CCQUOTA_STOP_WEEK"),
    ("sonnet_percent", "", "", ""),
    ("scoped_percent", "", "", ""),
)


def _quota_threshold(raw: str | None) -> float | None:
    """A percentage from the environment, or None where it is unset or unusable.

    quota_guard.threshold parses the same two variables; importing it here would
    cost every render the tokenizing of that module, so tests/test_statusline.py
    asserts the two agree.
    """
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw.strip().rstrip("%"))
    except ValueError:
        return None


def _quota_override(name: str, fallback: float | None) -> tuple[float | None, bool]:
    """One per-window line and whether it parses, as quota_guard._override does.

    An unset variable falls back to the global line; an unusable one blocks
    every prompt in the guard, which the caller renders as Q:!.
    """
    raw = os.environ.get(name, "")
    if not raw.strip():
        return fallback, True
    value = _quota_threshold(raw)
    return (value, True) if value is not None else (fallback, False)


class _QuotaLine(NamedTuple):
    """One window's two lines, its render tag and where its percent is read."""

    tag: str
    warn: float | None
    stop: float
    key: str


def _quota_lines(warn: float | None, stop: float) -> tuple[list[_QuotaLine], bool]:
    """Each window's two lines with the tag an override renders under.

    The tag is empty for a window on the global pair, which is what keeps the
    segment to one token until somebody caps a window on its own.
    """
    out: list[_QuotaLine] = []
    for key, tag, warn_env, stop_env in _QUOTA_WINDOWS:
        window_warn, warn_ok = _quota_override(warn_env, warn) if tag else (warn, True)
        window_stop, stop_ok = _quota_override(stop_env, stop) if tag else (stop, True)
        if not (warn_ok and stop_ok) or window_stop is None:
            return [], False
        # Set, not different: ccap derives a warn ten under the stop, the same
        # gap the default pair has, so `-s 90` lands on 80/90 and a window
        # tagged by difference alone would hide the flag that capped it.
        capped = any(os.environ.get(name, "").strip() for name in (warn_env, stop_env))
        out.append(_QuotaLine(tag if capped else "", window_warn, window_stop, key))
    return out, True


def _quota_severity(usage: dict, lines: list[_QuotaLine]) -> int:
    """0 under both lines, 1 past a warn, 2 at or over a stop.

    Each window is weighed against its own lines, the way the guard weighs it.
    """
    worst = 0
    for _, window_warn, window_stop, key in lines:
        try:
            pct = float(_pct_str(usage, key))
        except ValueError:
            continue
        if pct >= window_stop:
            worst = 2
        elif window_warn is not None and pct >= window_warn and worst < 1:
            worst = 1
    return worst


def _quota_pair(prefix: str, warn: float | None, stop: float) -> str:
    return f"{prefix}{warn:g}/{stop:g}" if warn is not None else f"{prefix}{stop:g}"


def _quota_label(warn: float | None, stop: float, lines: list[_QuotaLine], usage: dict) -> str:
    """The armed lines, with the global pair dropped where it governs nothing.

    Sonnet and scoped answer to the global pair and carry no tag of their own,
    so it stays on screen while either reports a percent. Capping both tagged
    windows on a plan that reports neither leaves the pair governing nothing,
    and it goes.
    """
    tagged = [line for line in lines if line.tag]
    fallback_read = any(not line.tag and _pct_str(usage, line.key) for line in lines)
    parts = [] if tagged and not fallback_read else [_quota_pair("", warn, stop)]
    parts += [_quota_pair(line.tag, line.warn, line.stop) for line in tagged]
    return "Q:" + " ".join(parts)


def _render_quota_guard(usage: dict) -> str:
    """The armed guard's lines, empty while CCQUOTA_STOP is unset.

    A line that does not parse blocks every prompt in the guard, which is what
    the red Q:! says — for a per-window variable as much as for the global one.
    """
    raw_stop = os.environ.get("CCQUOTA_STOP", "")
    if not raw_stop.strip():
        return ""
    stop = _quota_threshold(raw_stop)
    if stop is None:
        return _c("0;31", "Q:!")
    warn = _quota_threshold(os.environ.get("CCQUOTA_WARN", ""))
    lines, ok = _quota_lines(warn, stop)
    if not ok:
        return _c("0;31", "Q:!")
    label = _quota_label(warn, stop, lines, usage)
    severity = _quota_severity(usage, lines)
    if severity == 2:
        return _c("0;31", label)
    if severity == 1:
        return _c("0;33", label)
    return f"{SUBDUED}{label}{RST}"


def _render_rate_limits(usage: dict, now: float) -> tuple[list[str], bool, bool]:
    """Build rate-limit inner sections (S/W/So + TTL + Q).

    Returns (rl_inners, have_rate_limits, sc_shown). *have_rate_limits* may be
    set to False if data is too stale, even when it was True on entry.
    """
    quota = _render_quota_guard(usage)
    s_pct = _pct_str(usage, "session_percent")
    w_pct = _pct_str(usage, "week_percent")
    if not (s_pct or w_pct):
        return ([quota] if quota else []), False, False

    rl_inners: list[str] = []

    session_line = _usage_combined(
        "S", s_pct, usage.get("session_reset", ""),
        _ustr(usage, "session_window_cost"), now,
        clock=True,
    )
    if session_line:
        rl_inners.append(session_line)

    rebased_at = _rebase_epoch(usage)
    pace = _weekly_pace(w_pct, usage.get("week_reset", ""), now, rebased_at=rebased_at)
    week_line = _usage_combined(
        "W", w_pct, usage.get("week_reset", ""),
        _ustr(usage, "week_cost"), now,
        pace=pace,
    )
    if week_line:
        rl_inners.append(week_line)

    # Sonnet (hidden below threshold)
    so_pct = _pct_str(usage, "sonnet_percent")
    so_shown = False
    if _on("SONNET") and so_pct:
        try:
            if int(so_pct) >= _env_int("SONNET_THRESHOLD", 25):
                sonnet_line = _usage_combined("So", so_pct, usage.get("sonnet_reset", ""), "", now)
                if sonnet_line:
                    rl_inners.append(sonnet_line)
                    so_shown = True
        except ValueError:
            pass

    # Per-model weekly limit — a quota separate from W, scoped to one model.
    # Label comes from the API's display_name ("Fable" → Fa) since which model
    # is capped varies; skipped when it would duplicate the Sonnet segment.
    sc_pct = _pct_str(usage, "scoped_percent")
    sc_model = _ustr(usage, "scoped_model")
    sc_shown = False
    sc_mode = _env("SCOPED_MODE", "current").lower()
    sc_wanted = sc_mode == "always" or (sc_mode == "current" and _scoped_model_in_use(usage, sc_model))
    if _on("SCOPED") and sc_wanted and sc_pct and sc_model:
        if not (so_shown and sc_model.lower().startswith("sonnet")):
            try:
                if int(sc_pct) >= _env_int("SCOPED_THRESHOLD", 25):
                    sc_reset = usage.get("scoped_reset", "")
                    # The scoped quota usually resets with the weekly one, and then
                    # both segments print the same countdown. Compare the rendered
                    # strings, not the epochs: identical characters is the actual
                    # redundancy, and it survives the sub-minute drift between a
                    # reset that arrives on stdin and one that comes from a fetch.
                    dup_cd = bool(week_line) and _usage_countdown(
                        sc_reset, now,
                    ) == _usage_countdown(usage.get("week_reset", ""), now)
                    sc_pace = _weekly_pace(
                        sc_pct, sc_reset, now, countdown=not dup_cd,
                        rebased_at=rebased_at,
                    )
                    scoped_line = _usage_combined(
                        sc_model[:2].title(), sc_pct,
                        sc_reset, _scoped_week_cost(usage, sc_model), now,
                        pace=sc_pace, countdown=not dup_cd,
                    )
                    if scoped_line:
                        rl_inners.append(scoped_line)
                        sc_shown = True
            except ValueError:
                pass

    # TTL and staleness. S/W arrive on stdin every render, so the fetch clock
    # only earns space when it still drives something: TTL when the API is the
    # source for S/W at all, the red marker when a fetched field is actually on
    # screen and overdue. A displayed E:$0 with no spend does not count — it
    # cannot move until the window is exhausted.
    have_rate_limits = True
    upd_epoch = _parse_iso_epoch(_ustr(usage, "last_updated"))
    if upd_epoch is not None:
        age_s = int(now - upd_epoch)
        if not usage.get("_native_rl"):
            ttl_s = int(USAGE_FETCH_INTERVAL_S - age_s)
            if _on("TTL", default=False) and ttl_s > 0:
                rl_inners.insert(0, f"{SUBDUED}TTL:{ttl_s // 60}m{ttl_s % 60}s{RST}")
            elif age_s >= STALE_THRESHOLD_S:
                rl_inners.clear()
                have_rate_limits = False
            elif age_s >= STALE_GRACE_S or _check_fetch_backoff():
                # Past the fetch interval is not yet worth a warning here: the
                # session's first render has no native S/W either, and the
                # refresh it spawns lands on the next one. Wait for the grace
                # age, or for a recorded failure that says it will not land.
                rl_inners.insert(0, f"\033[0;31mstale:{age_s // 60}m\033[0m")
        elif age_s >= STALE_THRESHOLD_S and (so_shown or sc_shown or _extra_is_material(usage)):
            rl_inners.insert(0, f"\033[0;31mstale:{age_s // 60}m\033[0m")

    # After the staleness clear above: the guard is armed whatever the readings
    # say, and a session whose S/W went stale is one it blocks.
    if quota:
        rl_inners.append(quota)

    return rl_inners, have_rate_limits, sc_shown


def _render_extra_usage(usage: dict, now: float) -> str:
    """Render Extra usage section (only when session % >= threshold)."""
    if not _extra_is_material(usage):
        return ""

    es = _ustr(usage, "extra_spent")
    if not es:
        return ""

    el = _ustr(usage, "extra_limit")
    if el:
        extra_str = f"\033[0;90mE:${_fmt_money(es)}/${_fmt_money(el)}\033[0m"
    else:
        extra_str = f"\033[0;90mE:${_fmt_money(es)}\033[0m"

    deltas = _extra_deltas(float(es), usage, now)
    delta_parts: list[str] = []
    sd = deltas.get("extra_session_delta")
    if sd is not None:
        delta_parts.append(f"S:${_fmt_money(str(sd))}")
    wd = deltas.get("extra_week_delta")
    if wd is not None:
        delta_parts.append(f"W:${_fmt_money(str(wd))}")
    if delta_parts:
        extra_str += f" \033[0;90m{' '.join(delta_parts)}\033[0m"

    return extra_str


# Env toggle and default per rolling window. Written out so `6H_COST` is
# greppable; the key names and labels are derived from ROLLING_WINDOWS.
_COST_WINDOW_TOGGLES = {
    "six_hour": ("6H_COST", False),
    "twelve_hour": ("12H_COST", False),
    "twenty_four_hour": ("24H_COST", True),
    "seven_day": ("7D_COST", True),
    "thirty_day": ("30D_COST", True),
}


# How stale the oldest contributing push may be before the merged cost line says
# so. Twice the default push interval, so an ordinary machine that pushed one
# interval ago is not marked while one that stopped a day ago is. A machine that
# stopped pushing is not a machine that stopped spending.
REMOTE_STALE_S = 2 * 30 * 60


def _merge_remote_costs(usage: dict | None, now: float) -> None:
    """Add every other machine's spend on this account to *usage*'s cost windows.

    In place, on the `<window>_cost` keys alone. The `*_project_cost` split
    stays local: a restricted machine pushes a null project, so the remote half
    cannot come back split, and a merged machine-wide total over a local project
    cost is the honest pair.

    The two halves are disjoint by construction — the server sends back only
    what this machine did not push, excluded by dedup identity rather than by
    machine id — so they add rather than overlap.

    Scoped to the account signed in right now, on the read side as much as on
    the write side: rows for a previous login stay in the table and nothing here
    selects them.

    Best-effort. A busy database costs the merge, never the render.
    """
    if not usage:
        return
    try:
        from ccreport import cache_db

        account = cache_db.read_latest_account()
        uuid = (account or {}).get("account_uuid")
        if not uuid:
            return
        totals, oldest = cache_db.load_remote_window_totals(uuid)
    except Exception:  # noqa: BLE001
        return
    if not totals:
        return
    for window, remote in totals.items():
        key = f"{window}_cost"
        local = usage.get(key)
        if local is None:
            continue
        try:
            usage[key] = float(local) + remote
        except (TypeError, ValueError):
            continue
    usage["remote_stale"] = bool(oldest) and (now - oldest) > REMOTE_STALE_S


def _render_cost_windows(usage: dict) -> str:
    """Render historic cost window line (6H/12H/24H/7D/30D/AT)."""
    SEP = f"{SUBDUED} · {RST}"
    cost_parts: list[str] = []
    # Shortest window first, the order the line reads in. Labels and key names
    # come from pricing.ROLLING_WINDOWS; only the toggle and its default are a
    # per-window choice, so only those live here.
    for w in reversed(ROLLING_WINDOWS):
        env_key, default = _COST_WINDOW_TOGGLES[w.name]
        if _on(env_key, default=default):
            cost_line = _usage_cost(w.label, _ustr(usage, f"{w.name}_cost"),
                            _ustr(usage, f"{w.name}_project_cost"))
            if cost_line:
                cost_parts.append(cost_line)

    # All-time (only when cost beyond 30D)
    if _on("AT_COST"):
        at_val = _ustr(usage, "all_time_cost")
        td_val = _ustr(usage, "thirty_day_cost")
        if at_val and td_val:
            try:
                if float(at_val) - float(td_val) >= 0.005:
                    at_line = _usage_cost("AT", at_val,
                                    _ustr(usage, "all_time_project_cost"))
                    if at_line:
                        cost_parts.append(at_line)
            except ValueError:
                pass

    if not cost_parts:
        return ""
    line = SEP.join(cost_parts)
    # One marker for the line, not one per window: the figures are merged with
    # another machine's spend, and what has gone stale is that machine's last
    # push rather than any one window.
    if usage.get("remote_stale"):
        line += f"{SUBDUED}~{RST}"
    return line


def _render_usage(usage: dict, now: float) -> tuple[str, str, str]:
    """Render usage data as session line, rate-limit sections, and cost line.

    Returns (session_rl, rest_rl_line, cost_line). Any may be empty.
    """
    if not _on("USAGE") or not usage:
        return "", "", ""

    SEP = f"{SUBDUED} · {RST}"

    rl_inners, have_rate_limits, sc_shown = _render_rate_limits(usage, now)
    session_rl = SEP.join(rl_inners) if rl_inners else ""

    rl_line = ""
    if have_rate_limits:
        extra = _render_extra_usage(usage, now)
        if extra:
            rl_line = extra

    cost_line = _render_cost_windows(usage) if _on("HISTORIC_COST") else ""
    # The scoped segment's numbers come from the fetch, so while it is on
    # screen the cost line carries the countdown to the next fetch.
    if cost_line and sc_shown:
        ttl = _fetch_ttl(usage, now)
        if ttl:
            cost_line = f"{cost_line}{SEP}{ttl}"

    return session_rl, rl_line, cost_line


def _render_effort(level: str) -> str:
    """Reasoning effort for the session. Ultracode is not distinct — it reads as xhigh."""
    if not _on("EFFORT") or not level:
        return ""
    return f"{SUBDUED}{_effort_label(level)}{RST}"


def _render_thinking(thinking_off: bool) -> str:
    """Flag extended thinking being off — the state worth noticing."""
    if not _on("THINKING") or not thinking_off:
        return ""
    return _c("0;33", "nothink")


def _render_session(
    model: str,
    effort: str,
    thinking_off: bool,
    used_tokens: int | None,
    window: int,
    cum_fresh: int,
    cum_create: int,
    cum_read: int,
    session_cost: str,
    last_rate: float | None = None,
) -> str:
    if not _on("SESSION"):
        return ""
    parts: list[str] = []

    effort_seg = _render_effort(effort)
    banner = _model_banner(model, effort if effort_seg else "")
    if model:
        # Opus carries a "(1M context)" suffix in display_name; strip it so the
        # name reads the same across models.
        base = re.sub(r"\s*\(\d+\w+\s+context\)", "", model)
        parts.append(banner or f"{SUBDUED}{base}{RST}")

    # Reasoning config sits with the model it configures. The banner already
    # carries the effort, so only the plain-name fallback repeats it here.
    for seg in ("" if banner else effort_seg, _render_thinking(thinking_off)):
        if seg:
            parts.append(seg)

    # Per-session cost (dynamic — standard dim)
    if _on("COST") and session_cost:
        try:
            fmt = f"{float(session_cost):.2f}"
            if fmt != "0.00":
                parts.append(f"\033[0;90m${fmt}\033[0m")
        except ValueError:
            pass

    # The last finished reply's output rate (dynamic, like the cost)
    if _on("TOK_S", default=False) and last_rate is not None:
        parts.append(f"\033[0;90m{last_rate:.0f} tok/s\033[0m")

    # Cumulative cache hit rate (structural)
    if _on("CACHE_HIT", default=False):
        ti = cum_fresh + cum_create + cum_read
        if ti > 0:
            ch = cum_read * 100 // ti
            parts.append(f"{SUBDUED}CH:{ch}%{RST}")

    # Context window token counts (structural)
    if used_tokens is not None and window > 0:
        used_k = (used_tokens + 999) // 1000
        total_k = (_usable_ctx(window) + 999) // 1000
        # 1000/1000 renders "1M", 1500/1000 renders "1.5M" — a truncating //
        # turned a 1.5M window into 1M.
        total_str = f"{total_k / 1000:g}M" if total_k >= 1000 else f"{total_k}k"
        parts.append(f"{SUBDUED}{used_k}k/{total_str}{RST}")

    if not parts:
        return ""
    return " ".join(parts)


# --- Cost merge, stdin parsing, layout, the per-render fetch cache, main ---


def _merge_cost_data(
    usage_data: dict, session_id: str, cwd: str, native_rl: dict | None = None,
    cost_summary: dict | None = None, stale_project_costs: dict | None = None,
) -> None:
    """Enrich usage_data with cost data from JSONL and the cost summary cache.

    *cost_summary* is the render's single read of that cache — _fetch_usage
    needs the same answer, so main reads it once and passes it to both.
    *stale_project_costs* is the expired summary the render falls back to for
    the project split alone, and is None whenever *cost_summary* is not.
    """
    if not usage_data and _on("HISTORIC_COST"):
        # Cold start: no cached row, so the window bounds can only come from
        # stdin. Without them compute_costs has no session window to total.
        rl = native_rl or {}
        try:
            usage_data.update(compute_costs(
                session_id=session_id, cwd=cwd,
                session_reset_iso=rl.get("session_reset"),
                week_reset_iso=rl.get("week_reset"),
            ))
        except Exception:  # noqa: BLE001
            pass
    if usage_data and cost_summary and _on("HISTORIC_COST"):
        for k in (
            # The S/W window costs come from here too, not just the usage
            # row, so they stay current when the API fetch is skipped. The
            # per-model week split has no usage column at all — a dict does not
            # fit one — so this is its only route to the render.
            "session_window_cost", "week_cost", "week_model_costs",
            *rolling_cost_keys(),
        ):
            if k in cost_summary:
                usage_data[k] = cost_summary[k]
    if stale_project_costs and cwd and _on("HISTORIC_COST") and usage_data and not any(
        "project_cost" in k for k in usage_data
    ):
        # Deriving the split here walks every JSONL file in the project on the
        # render thread — 0.57 s against an 0.08 s render on two fanless cores.
        # Only the project keys land: another project's refresh moves the row's
        # machine-wide totals without touching this summary, so the row's pair
        # is never the older one.
        usage_data.update({
            k: v for k, v in stale_project_costs.items() if k.endswith("_project_cost")
        })


class _InputData(NamedTuple):
    """Parsed input fields from Claude status JSON."""

    cwd: str
    model: str
    effort: str
    thinking_off: bool
    used: str
    ctx_size: int
    lines_added: int
    lines_removed: int
    cache_create: int
    cache_read: int
    input_fresh: int
    total_in: int
    session_id: str


def _parse_input(data: dict) -> _InputData:
    """Extract all needed fields from Claude status JSON."""
    # `or {}` throughout, not `.get(k, {})`: Claude Code sends several of these
    # as explicit null rather than omitting them, and a default never applies to
    # a key that is present. current_usage is null before the first API call and
    # again after /compact until the next one.
    cw = data.get("context_window") or {}
    cur = cw.get("current_usage") or {}
    cost_obj = data.get("cost") or {}
    cwd = (data.get("workspace") or {}).get("current_dir") or data.get("cwd", "")
    model = (data.get("model") or {}).get("display_name", "")
    used = _pct_str(cw, "used_percentage")
    ctx_size = int(cw.get("context_window_size", 0) or 0)
    # effort is absent when the model has no effort parameter; thinking only
    # counts as off when explicitly false, not when the field is missing
    effort = str((data.get("effort") or {}).get("level", "") or "")
    thinking_off = (data.get("thinking") or {}).get("enabled") is False
    return _InputData(
        cwd=cwd,
        model=model,
        effort=effort,
        thinking_off=thinking_off,
        used=used,
        ctx_size=ctx_size,
        lines_added=int(cost_obj.get("total_lines_added", 0) or 0),
        lines_removed=int(cost_obj.get("total_lines_removed", 0) or 0),
        cache_create=int(cur.get("cache_creation_input_tokens", 0) or 0),
        cache_read=int(cur.get("cache_read_input_tokens", 0) or 0),
        input_fresh=int(cur.get("input_tokens", 0) or 0),
        total_in=int(cw.get("total_input_tokens", 0) or 0),
        session_id=data.get("session_id", ""),
    )


def _render_elapsed(t_start: float) -> str:
    """The render-time segment: 0.001s in-process / 0.046s measured by bash.

    The second figure is not computed here — no in-process clock can see its
    own interpreter startup, imports, or exit. Instead the wrapper times the
    whole Python invocation itself and substitutes the result over a
    placeholder token. It exports the token via CLAUDE_STATUSLINE_TOTAL_TOKEN,
    which is also the signal that something downstream will substitute it:
    unset (direct invocation, old bash) means emitting it would print a
    literal token, so the segment shows the in-process time alone.
    """
    elapsed = f"{time.monotonic() - t_start:.3f}s"
    token = os.environ.get("CLAUDE_STATUSLINE_TOTAL_TOKEN", "")
    if token:
        elapsed += f"/{token}"
    return f"{SUBDUED}{elapsed}{RST}"


def _layout_and_print(
    top: list[str],
    session: str,
    usage_session_rl: str,
    usage_rl: str,
    usage_cost: str,
    usage_data: dict,
    account: str,
    battery_str: str,
    sessions: str,
    update: str,
    now_epoch: float,
    _t_start: float,
    force_red: bool = False,
    session_name: str = "",
) -> None:
    """Assemble rendered sections into adaptive layout and print.

    `session_name`, when given, is printed alone on the last line.
    """
    # Show failure/stale indicator when usage is empty or outdated
    usage_stale_1h = False
    if usage_data:
        upd = _parse_iso_epoch(str(usage_data.get("last_updated", "") or ""))
        if upd is not None and (now_epoch - upd) >= STALE_THRESHOLD_S:
            usage_stale_1h = True
    # Never claim the usage line is stale or failed while S/W come from stdin;
    # the stale:Nm marker inside the line covers the fetched fields instead.
    if usage_data.get("_native_rl"):
        pass
    elif usage_stale_1h or (
        not usage_session_rl
        and (_check_fetch_backoff() or usage_data.get("session_percent") is None)
    ):
        if usage_data and usage_data.get("_stale"):
            usage_session_rl = "\033[0;33musage stale\033[0m"
        else:
            usage_session_rl = "\033[0;31musage fetch failed\033[0m"

    DOT = f"{SUBDUED} · {RST}"

    top = [s for s in top if s]
    # Render time trails the last line, after BAT. Battery is off by default and
    # the figure must not lose its home with it, so it falls back down the same
    # stack it used to head: the cost line after AT, then the session segment
    # after ctx. Active session count trails the top line in every case.
    elapsed = ""
    if _on("RENDER_TIME", default=False):
        elapsed = _render_elapsed(_t_start)
        if not battery_str:
            if usage_cost:
                usage_cost = f"{usage_cost}{DOT}{elapsed}"
            elif session:
                session = f"{session} {elapsed}"
            else:
                top.append(elapsed)
            elapsed = ""
    if sessions:
        top.append(sessions)
    top_str = " ".join(top)

    # Adaptive layout based on terminal width
    term_cols = _get_terminal_cols()
    if term_cols >= LAYOUT_WIDE_COLS:
        line1_parts = [s for s in [top_str, session] if s]
        # A badge opens the session segment with its own background, which
        # separates it from git on its own — the dot there reads as clutter.
        sep = " " if _BADGE_RE.match(session) else DOT
        lines = [sep.join(line1_parts)]
        # Rate limits and cost windows always get their own lines
        rl_parts = [s for s in [usage_session_rl, usage_rl] if s]
        if rl_parts:
            lines.append(DOT.join(rl_parts))
        if usage_cost:
            lines.append(usage_cost)
    else:
        lines = [top_str]
        if session:
            # Same badge rule as the wide layout; join onto the top line
            # whenever the pair fits the terminal, else fall back to its
            # own line.
            sep = " " if _BADGE_RE.match(session) else DOT
            joined = sep.join(s for s in (top_str, session) if s)
            if _vis_len(joined) <= term_cols:
                lines = [joined]
            else:
                lines.append(session)
        if usage_session_rl:
            lines.append(usage_session_rl)
        rest = [s for s in [usage_rl, usage_cost] if s]
        if rest:
            lines.append(DOT.join(rest))

    # One insertion point for both layouts: the cost windows close whichever
    # line they are on in each, so this lands directly under them either way.
    if update:
        lines.append(update)

    last_parts = [s for s in (account, battery_str, elapsed) if s]
    if last_parts:
        lines.append(DOT.join(last_parts))
    # Before the red pass, so CLAUDE_STATUSLINE_RED still recolors the whole
    # line the way its name says.
    _append_custom_msgs(lines, DOT)
    # After the custom messages, so LINE<n>_MSG keeps landing on the line it
    # numbers; the name is always the bottom line, alone.
    if session_name:
        lines.append(session_name)
    if force_red:
        lines = [_force_red(line) for line in lines]
    print("\n".join(lines))


class _Fetched(NamedTuple):
    """Everything a render obtains from outside the process.

    The split is fetch vs render: fetching (subprocess spawns, sqlite reads,
    file scans) is what costs time and energy; rendering is pure in-process
    work over these values plus stdin. Renders within FAST_TTL_S of each other
    reuse the previous render's _Fetched from a per-session temp file, so the
    clock, ctx%, countdowns and native S/W stay live while only these slow
    values age — by at most the TTL.
    """

    git: GitInfo
    battery: dict
    dsp: bool
    dcat: dict
    usage: dict            # post cost-merge, pre native-S/W merge — native comes from stdin
    chat_cost: float
    chat_families: list[str]  # model families this session logged, subagents included
    last_rate: float | None   # output tok/s of the session's newest finished reply
    cums: tuple[int, int, int]
    total_in: int          # the change key fetched.cums was accumulated at
    sandbox: str           # rendered badge — three settings files to resolve it
    sessions: str          # rendered badge — a tail of ~/.claude/history.jsonl
    account: str           # rendered segment — the newest account_events row
    update: str            # rendered segment — the stored update check, plus its respawn
    compact_window: int    # configured auto-compact window, 0 when none is

# Cache-file layout guard: bump when _Fetched gains, loses or retypes a field,
# so a render never rebuilds a NamedTuple from a stale shape.
_FAST_CACHE_SCHEMA = 10


def _session_state_path(session_id: str, suffix: str = "") -> Path:
    """Per-session scratch file in TMPDIR.

    session_id keys it, per the statusline docs: stable for the session's
    lifetime, unique across concurrent sessions — unlike a pid, which changes
    every invocation and would never hit. The uid is in the name for the /tmp
    fallback, which is world-writable where macOS's TMPDIR is per-user.
    """
    sid = re.sub(r"[^A-Za-z0-9-]", "_", session_id)[:64]
    tmp = os.environ.get("TMPDIR") or "/tmp"  # noqa: S108 — uid-suffixed filename below
    return Path(tmp) / f"claude-statusline-{os.getuid()}-{sid}{suffix}.json"


def _fast_cache_path(session_id: str) -> Path:
    """The previous render's _Fetched, good for FAST_TTL_S."""
    return _session_state_path(session_id)


def _memo_path(session_id: str) -> Path:
    """What a slow render learned that no later render need learn again.

    Separate from the fetch cache because nothing in it expires on FAST_TTL_S:
    the DSP verdict is fixed once that claude process was launched, and the
    ~/.claude.json stamp is invalidated by the file itself, not by a clock.
    """
    return _session_state_path(session_id, ".memo")


def _load_memo(session_id: str) -> dict:
    """Best-effort read; anything unreadable just costs a slow render its skip."""
    if not session_id:
        return {}
    try:
        with open(_memo_path(session_id), encoding="utf-8") as fh:
            memo = json.load(fh)
    except Exception:  # noqa: BLE001
        return {}
    return memo if isinstance(memo, dict) else {}


def _save_memo(session_id: str, memo: dict) -> None:
    """Write the memo atomically, for the reason _save_fetched does."""
    if not session_id:
        return
    path = _memo_path(session_id)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(memo), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _load_fetched(session_id: str, cwd: str, now: float) -> tuple[_Fetched, float] | None:
    """The previous render's fetch results and the ts they were written under.

    None when they cannot be reused. A cwd mismatch misses rather than serves
    another directory's git segment: the session can change workspace between
    renders. Any unreadable, stale or off-schema file also just misses — the
    slow path rebuilds and overwrites.

    The ts comes back with them because _catch_up_cache_stats has to rewrite the
    file under that same timestamp, and re-reading this file to recover one
    float is a second parse of a document already in hand.
    """
    if not session_id:
        return None
    try:
        with open(_fast_cache_path(session_id), encoding="utf-8") as fh:
            d = json.load(fh)
        ts = float(d.get("ts", 0))
        if (
            d.get("schema") != _FAST_CACHE_SCHEMA
            or d.get("cwd") != cwd
            or not 0 <= now - ts < FAST_TTL_S
        ):
            return None
        f = d["fetched"]
        return _Fetched(
            git=GitInfo(*f["git"]),
            battery=f["battery"],
            dsp=f["dsp"],
            dcat=f["dcat"],
            usage=f["usage"],
            chat_cost=f["chat_cost"],
            chat_families=list(f["chat_families"]),
            last_rate=f["last_rate"],
            cums=tuple(f["cums"]),
            total_in=f["total_in"],
            sandbox=f["sandbox"],
            sessions=f["sessions"],
            account=f["account"],
            update=f["update"],
            compact_window=f["compact_window"],
        ), ts
    except Exception:  # noqa: BLE001
        return None


def _save_fetched(session_id: str, cwd: str, ts: float, fetched: _Fetched) -> None:
    """Write the fetch cache atomically; best-effort like all render bookkeeping.

    Temp file + os.replace, because Claude Code kills an in-flight render when
    a new update triggers — a torn write must cost the next render its fast
    path, never feed it half a JSON document.
    """
    if not session_id:
        return
    path = _fast_cache_path(session_id)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        payload = {
            "schema": _FAST_CACHE_SCHEMA,
            "ts": ts,
            "cwd": cwd,
            "fetched": {
                "git": list(fetched.git),
                "battery": fetched.battery,
                "dsp": fetched.dsp,
                "dcat": fetched.dcat,
                "usage": fetched.usage,
                "chat_cost": fetched.chat_cost,
                "chat_families": fetched.chat_families,
                "last_rate": fetched.last_rate,
                "cums": list(fetched.cums),
                "total_in": fetched.total_in,
                "sandbox": fetched.sandbox,
                "sessions": fetched.sessions,
                "account": fetched.account,
                "update": fetched.update,
                "compact_window": fetched.compact_window,
            },
        }
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _catch_up_cache_stats(inp: _InputData, fetched: _Fetched, ts: float) -> _Fetched:
    """Keep the cache-stats accumulation lossless across fast-path renders.

    total_in is the accumulator's change key: a new value means an API response
    the cached cums never counted, and a fast render that skipped the write
    would lose that message for good once the next response replaced total_in.
    So this is the one bookkeeping write the fast path keeps. The file is
    rewritten with the new cums under its *original* timestamp — *ts*, as
    _load_fetched read it — because extending the TTL here would let a chatty
    turn keep the git segment stale forever.
    """
    import sqlite3

    if not inp.session_id or inp.total_in == fetched.total_in:
        return fetched
    try:
        cums = _accumulate_cache_stats(
            inp.session_id, inp.cache_read, inp.cache_create, inp.input_fresh, inp.total_in
        )
    except sqlite3.OperationalError:
        return fetched
    fetched = fetched._replace(cums=cums, total_in=inp.total_in)
    _save_fetched(inp.session_id, inp.cwd, ts, fetched)
    return fetched


def _fetch_all(
    inp: _InputData, data: dict, native_rl: dict, now_epoch: float, *, test_mode: bool,
) -> _Fetched:
    """The slow path: every subprocess spawn, sqlite read and bookkeeping write."""
    import sqlite3

    memo = _load_memo(inp.session_id)
    memo_before = dict(memo)
    # Start external commands (non-blocking) — runs while we do in-process work
    git_procs = _start_git(inp.cwd)
    battery_proc = _start_battery()
    dsp_proc = _start_dsp_check(memo.get("dsp"))
    try:
        # One fresh read for the whole render: _fetch_usage decides from it
        # whether a costs-only refresh is due, _merge_cost_data merges what it
        # holds. The wider read follows only when that one missed.
        cost_summary: dict | None = None
        stale_costs: dict | None = None
        try:
            from ccreport import cache_db

            cost_summary = cache_db.read_cost_summary(
                max_age=COST_SUMMARY_MAX_AGE, cwd=inp.cwd,
            )
            # Not passed to _fetch_usage: it gates the refresh spawn on the fresh
            # read alone, and a hit here would suppress the write this stands in for.
            stale_costs = None if cost_summary else cache_db.read_cost_summary(
                max_age=COST_SUMMARY_FALLBACK_MAX_AGE, cwd=inp.cwd,
            )
        except Exception:  # noqa: BLE001
            pass
        # In-process: usage cache + .dogcats log (no subprocess)
        usage_data = _fetch_usage(inp.session_id, inp.cwd, native_rl, cost_summary)
        # Strip project-scoped costs from usage cache — they belong to
        # whichever project last wrote the singleton row, not to this one
        if usage_data:
            for k in list(usage_data):
                if "project_cost" in k:
                    del usage_data[k]
        _merge_cost_data(
            usage_data, inp.session_id, inp.cwd, native_rl, cost_summary, stale_costs,
        )
        _merge_remote_costs(usage_data, now_epoch)
        dcat_data = _fetch_dcat(inp.cwd)
        # Nothing on the line depends on these two; they sit here to overlap the
        # subprocesses started above rather than trail them.
        _capture_account(memo, now_epoch)
        # After the capture, so a /login this render noticed is the account the
        # segment names rather than the one before it, and a plan change it
        # noticed is the instant the pace measures from.
        account_str = _render_account()
        if usage_data:
            usage_data["tier_changed_at"] = _last_tier_change(
                str(usage_data.get("week_reset") or ""),
            )
        # S and W samples come from the raw stdin dict, sonnet/scoped from
        # usage_data — the native S/W merge happens later, in main, and would
        # not change what gets sampled here.
        _snapshot_rate_limits(data, usage_data, now_epoch, test_mode=test_mode)
        _save_quota_reading(inp.session_id, data, now_epoch, test_mode=test_mode)
        sessions_str = _render_sessions(inp.cwd, now_epoch)
        update_str = _render_update(now_epoch)
        # Renders nothing: the merged view is read with `ccreport --server`,
        # not from here. It rides the slow path for the interval gate alone.
        _spawn_push(now_epoch)

        # Cache stats and the session cost. Neither depends on a git result, so
        # both belong on this side of the join: the render costs the longer of
        # the two halves rather than their sum. Both are guarded — with one WAL
        # writer allowed, a busy database must cost the render a stale
        # statistic, not the line.
        try:
            cums = _accumulate_cache_stats(
                inp.session_id, inp.cache_read, inp.cache_create, inp.input_fresh, inp.total_in
            )
        except sqlite3.OperationalError:
            cums = (0, 0, 0)
        try:
            chat_usage = compute_session_usage(inp.session_id, inp.cwd)
        except sqlite3.OperationalError:
            chat_usage = SessionUsage(0.0, frozenset())

        # Collect subprocess results
        git = _collect_git(git_procs)
        battery_data = _collect_battery(battery_proc)
        dsp_active = _collect_dsp(dsp_proc)
    finally:
        for p in (*git_procs.values(), battery_proc, dsp_proc):
            _kill(p)

    # The toggle is re-read here rather than left to _start_dsp_check, which no
    # longer sees it once a verdict is memoized: turning DSP off mid-session
    # would otherwise keep the badge for as long as the memo lives.
    if not _on("DSP"):
        dsp_active = False
    elif dsp_active is None:
        dsp_active = memo.get("dsp", False)
    else:
        memo["dsp"] = dsp_active

    # current_dir follows the session's shell, but the session JSONL sits under
    # the projects dir keyed by the launch directory — a cd into a subdirectory
    # finds nothing and the segment vanishes mid-session. Retry at the repo root
    # before concluding the cost is really zero. This is the one part of the
    # cost that needs git, so it is all that waits for the join.
    if not chat_usage.cost and git.toplevel and git.toplevel != inp.cwd:
        try:
            chat_usage = compute_session_usage(inp.session_id, git.toplevel)
        except sqlite3.OperationalError:
            chat_usage = SessionUsage(0.0, frozenset())

    if memo != memo_before:
        _save_memo(inp.session_id, memo)

    return _Fetched(
        git=git,
        battery=battery_data,
        dsp=dsp_active,
        dcat=dcat_data,
        usage=usage_data,
        chat_cost=chat_usage.cost,
        chat_families=sorted(chat_usage.families),
        last_rate=chat_usage.last_rate,
        cums=cums,
        total_in=inp.total_in,
        sandbox=_render_sandbox(inp.cwd, git.toplevel),
        compact_window=_configured_window(
            str((data.get("model") or {}).get("id") or ""), inp.cwd, git.toplevel,
        ),
        sessions=sessions_str,
        account=account_str,
        update=update_str,
    )


def main() -> None:
    _t_start = time.monotonic()
    # Before the first cache_db call: get_connection reads both when it opens
    # the singleton connection. An explicit setting from the environment wins.
    os.environ.setdefault("CLAUDE_CACHE_DB_TIMEOUT", RENDER_DB_TIMEOUT_S)
    # A render is the likeliest process to be first through the door after UTC
    # midnight, and the daily snapshot is a full copy of the DB. _refresh_env
    # drops this, so the detached refresh takes the copy instead.
    os.environ.setdefault("CLAUDE_CACHE_SNAPSHOT_DEFER", "1")
    now_epoch = time.time()
    test_null = "-t0" in sys.argv  # pre-first-API-call / post-compact null state
    test_mode = "-t" in sys.argv or test_null

    if test_mode:
        cwd = os.getcwd()
        data: dict[str, Any] = {
            "session_id": "mock-session-id",
            "session_name": "mock-session",
            "version": "2.1.220",
            "workspace": {"current_dir": cwd},
            "model": {"id": "claude-opus-5[1m]", "display_name": "Opus 5 (1M context)"},
            "effort": {"level": "xhigh"},
            "thinking": {"enabled": True},
            "fast_mode": False,
            "context_window": {
                "used_percentage": 42.7,
                "remaining_percentage": 57.3,
                "context_window_size": 1000000,
                # total_input_tokens is the sum of the three current_usage
                # input fields, and used_percentage is that over the window
                "total_input_tokens": 427_000,
                "total_output_tokens": 15177,
                "current_usage": {
                    "input_tokens": 494,
                    "output_tokens": 15177,
                    "cache_creation_input_tokens": 6_500,
                    "cache_read_input_tokens": 420_006,
                },
            },
            "cost": {
                "total_cost_usd": 1.37,
                "total_lines_added": 128,
                "total_lines_removed": 34,
            },
            "rate_limits": {
                "five_hour": {"used_percentage": 23.5, "resets_at": now_epoch + 8100},
                "seven_day": {"used_percentage": 41.2, "resets_at": now_epoch + 401_400},
            },
        }
        if test_null:
            data["context_window"] = {
                **data["context_window"],
                "used_percentage": None, "remaining_percentage": None,
                "current_usage": None, "total_input_tokens": 0, "total_output_tokens": 0,
            }
    else:
        raw = sys.stdin.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return

    inp = _parse_input(data)

    # Computed before the fetch decision (it gates whether the API is worth
    # calling) but applied after the cost merge — see below.
    native_rl = _native_rate_limits(data)

    cached = None if test_mode else _load_fetched(inp.session_id, inp.cwd, now_epoch)
    if cached is None:
        fetched = _fetch_all(inp, data, native_rl, now_epoch, test_mode=test_mode)
        if not test_mode:
            _save_fetched(inp.session_id, inp.cwd, now_epoch, fetched)
    else:
        fetched = _catch_up_cache_stats(inp, *cached)

    git = fetched.git
    usage_data = _adjust_passed_resets(dict(fetched.usage), now_epoch)
    # S and W come from stdin when Claude Code sends them — always current,
    # so they win over the cache (this render's or the fast-path file's).
    # Sonnet, Extra and the scoped limit still come from the fetch.
    if native_rl:
        usage_data.update(native_rl)
        usage_data["_native_rl"] = True
    cum_fresh, cum_create, cum_read = fetched.cums

    # Render all sections
    top = [
        _render_timestamp(),
        _render_dsp(fetched.dsp),
        fetched.sandbox,
        _render_session_id(inp.session_id),
        _render_hostname(),
        _render_dir(inp.cwd, git.toplevel),
        _render_git(git.status_out, git.stash_out, git.branch, git.insertions, git.deletions),
        _render_dogcat(fetched.dcat),
        _render_changes(inp.lines_added, inp.lines_removed),
    ]
    chat_cost = str(fetched.chat_cost) if fetched.chat_cost > 0 else ""
    window = _compact_window(fetched.compact_window, inp.ctx_size, inp.used, inp.total_in)
    used_tokens = _used_tokens(inp.used, window, inp.total_in)
    session = _render_session(
        inp.model, inp.effort, inp.thinking_off, used_tokens, window,
        cum_fresh, cum_create, cum_read, chat_cost, fetched.last_rate,
    )
    # ctx% glues onto the token counts it summarizes; stays independent of
    # SESSION, and with SESSION off there are no counts, so it carries a label
    ctx_pct = _render_ctx_pct(used_tokens, window, label=not session)
    session = f"{session}{ctx_pct}"
    battery_str = _render_battery(fetched.battery)
    # The scoped segment's "current" mode compares against the session model and
    # against the families the session's log carries — see _scoped_model_in_use.
    usage_data["_current_model"] = inp.model
    usage_data["_session_families"] = fetched.chat_families
    usage_session_rl, usage_rl, usage_cost = _render_usage(usage_data, now_epoch)

    _layout_and_print(
        top, session, usage_session_rl, usage_rl, usage_cost,
        usage_data, fetched.account, battery_str, fetched.sessions, fetched.update,
        now_epoch, _t_start,
        session_name=_render_session_name(data, inp.session_id),
        force_red=_on("RED", default=False)
        or (_on("HAIKU_RED") and "haiku" in inp.model.lower()),
    )


if __name__ == "__main__":
    main()
