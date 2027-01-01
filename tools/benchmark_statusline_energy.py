#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""Reproducible energy-impact benchmark for a status line render.

The target is bin/statusline-command_x.sh, the wrapper Claude Code invokes.

Four phases:
  1. Per-invocation cost — wall time, CPU seconds, peak RSS (process tree
     via os.wait4) for a full render.
  2. Direct power — macmon (as meter only; the statusline has no macmon
     segment) idle baseline vs back-to-back render loop
     (cpu_power / sys_power averages).
  3. Derived energy — J/render estimate and Wh per hour at various render
     rates, expressed as % of battery.
  4. Detached children — how many processes a render starts with
     start_new_session, how many those start in turn, and what each group
     costs in CPU and wall seconds.

Run on an otherwise quiescent machine; the idle baseline is ambient.
The detached spawns (ccreport.usage_api and ccreport.push here;
ccreport.update_check joins them only on a Homebrew install, which a checkout
is not) escape the process tree, so os.wait4 never reports them and phase 1 does
not count them. Phase 4 counts them by watching the process table instead; it
runs last so its forced spawns cannot reach phase 2.

Every phase-4 figure is a floor. CPU comes from ps at 10 ms resolution and
wall from the poll interval, so a process that lives and dies between two
samples costs zero here; and the push runs against a closed port, which is
cheaper than one that reaches a server.

Usage: ./benchmark_statusline_energy.py [--runs N] [--samples N]
       [--battery-wh F] [--child-runs N] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
# The wrapper, not the module: it is what Claude Code's settings.json invokes,
# and its choice of interpreter and its `python -c` import boot (which is what
# gets the module's bytecode cached) are part of the per-render cost measured
# here. `python -m ccreport.statusline` would skip both.
STATUSLINE = HERE.parent / "bin" / "statusline-command_x.sh"
SRC = HERE.parent / "src"
_VENV_PY = HERE.parent / ".venv" / "bin" / "python"
PY = _VENV_PY if _VENV_PY.exists() else Path(sys.executable)
"""The interpreter the wrapper picks, for the one seed the bench home needs."""

# Rough per-active-core power bracket for Apple Silicon (E-core .. P-core)
# used to convert CPU-seconds to joules when the direct measurement is
# below the noise floor.
CORE_W_LOW = 1.0
CORE_W_HIGH = 4.0
NOISE_FLOOR_W = 0.5  # power deltas below this are ambient noise

# Loop child: renders statusline back-to-back until killed.
LOOP_SRC = """
import subprocess, sys
while True:
    subprocess.run([sys.argv[1], "-t"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


def measure_child(cmd: list[str], env: dict | None = None) -> dict:
    """Run cmd to completion; return wall s, CPU s, and peak RSS MB.

    os.wait4 rusage covers the child and every descendant it reaped,
    so statusline's git/pmset/ps subprocesses are included.
    """
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, cwd=HERE,
    )
    _, status, ru = os.wait4(proc.pid, 0)
    proc.returncode = os.waitstatus_to_exitcode(status)
    return {
        "wall_s": time.monotonic() - t0,
        "cpu_s": ru.ru_utime + ru.ru_stime,
        "maxrss_mb": ru.ru_maxrss / 1e6,  # bytes on macOS
    }


def median_of(cmd: list[str], runs: int, env: dict | None = None) -> dict:
    results = [measure_child(cmd, env) for _ in range(runs)]
    return {
        k: statistics.median(r[k] for r in results)
        for k in ("wall_s", "cpu_s", "maxrss_mb")
    }


# --- Phase 4: the children os.wait4 cannot see ---

BENCH_RUN_ENV = "CCREPORT_ENERGY_BENCH_RUN"
"""Marker put in the render's environment and inherited by what it spawns.

A detached child reparents to launchd the moment the render exits, so ppid
answers "whose child is this?" only while the render is still alive. The
render's _refresh_env copies its whole environment into each spawn, so this
token is in theirs and in no other process on the machine.
"""

CHILD_TIMEOUT_S = 25.0   # give up waiting for a run's detached children to exit
CHILD_SETTLE_S = 2.0     # after the render exits, wait this long for a late spawn
PUSH_HOLD_S = 1.0        # how long the bench's push target keeps the connection open

_ENV_TOKEN = re.compile(r" [A-Z_][A-Z0-9_]*=")


class Proc(NamedTuple):
    ppid: int
    pgid: int
    state: str
    cpu_s: float


def parse_cpu_time(text: str) -> float:
    """ps `time`, [[hh:]mm:]ss.ff, as seconds; 0.0 for anything unparseable.

    The field is printed to hundredths, so a process under 10 ms of CPU reads
    as 0.00 and cannot be told from one that never ran.
    """
    total = 0.0
    try:
        for part in text.split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return 0.0
    return total


def _proc_table() -> dict[int, Proc]:
    """pid -> ppid, pgid, state and CPU seconds for every process.

    Formatting commands costs ps another ~6 ms per call, which is most of the
    lifetime of a grandchild like `git remote get-url` — poll with it and the
    grandchild is gone between two samples. Commands are read per pid instead,
    once, when a pid first appears. The time column costs ~2 ms and is the only
    reading of a detached child's CPU the bench can take, since it never
    reaped one.
    """
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,pgid=,state=,time="], capture_output=True, text=True,
    ).stdout
    table: dict[int, Proc] = {}
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        table[pid] = Proc(ppid, pgid, parts[3], parse_cpu_time(parts[4]))
    return table


def _describe(pid: int, tag: str = "") -> tuple[str, bool]:
    """(command line, has our marker) for one pid, ("", False) once it is gone.

    One pid per call: ps -p prints nothing at all when any pid in a list has
    already exited, and every pid here is a process that may exit mid-poll.

    *tag* narrows the marker to one run's spawns. Two runs overlap whenever the
    suite watches a render while `just bench` is doing the same, and each was
    otherwise free to adopt the other's children and report them twice.
    """
    proc = subprocess.run(
        ["ps", "-Ewww", "-p", str(pid), "-o", "command="], capture_output=True, text=True,
    )
    raw = proc.stdout.strip()
    if not raw:
        return "", False
    # -E appends the environment to the command; cut at the first VAR= token so
    # the report shows the command and not a screenful of exported variables.
    cut = _ENV_TOKEN.search(raw)
    return (raw[: cut.start()] if cut else raw), f"{BENCH_RUN_ENV}={tag}" in raw


class _HoldListener:
    """The push target: accepts, keeps the connection open for PUSH_HOLD_S, closes it.

    Not a byte is read or sent, so nothing arrives anywhere; the point is the
    child's lifetime. Against a closed port the push lived 50-70 ms on an idle
    machine, which is one ps sample on a quiet one and none at all beside a
    parallel test run, where every new session leader costs the sampling loop
    a ps call of its own. A second on the wire is seen on any cadence.
    """

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.port: int = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        held: list[tuple[float, socket.socket]] = []
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                pass
            except OSError:
                break
            else:
                held.append((time.monotonic() + PUSH_HOLD_S, conn))
            now = time.monotonic()
            for due, conn in [h for h in held if h[0] <= now]:
                conn.close()
                held.remove((due, conn))
        for _due, conn in held:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self.sock.close()


_bench_listeners: dict[str, _HoldListener] = {}
"""The listener behind each live bench home, closed by _discard_bench_home."""

SEED_SRC = """
import sys; sys.path.insert(0, sys.argv.pop(1))
from ccreport import cache_db
cache_db.record_account_event({"accountUuid": "energy-bench", "emailAddress": "bench@example.invalid"})
"""
"""Run in the bench HOME: one account capture, so the push has a pull to post."""


def _bench_env(home: str) -> dict[str, str]:
    """HOME and both XDG roots under *home*: the cache and push.toml paths
    derive from them, and an XDG variable exported in the developer's shell
    would otherwise point a bench render at the database the machine reports
    from."""
    return dict(
        os.environ, HOME=home,
        XDG_DATA_HOME=str(Path(home, ".local", "share")),
        XDG_CONFIG_HOME=str(Path(home, ".config")),
    )


def _bench_home() -> str:
    """A private HOME with the interval gates cold, and a push target.

    Every gate is state under the user's home: the usage row's age and
    push_next_at in ~/.local/share/ccreport/cache.db, update_checked_at beside them,
    and ~/.config/ccreport/push.toml, whose absence stops the push before any
    gate is read. A HOME of its own resets them all for one render without
    writing anything into the cache the machine actually reports from.

    The server is a _HoldListener. A push with nothing to send makes no request
    at all -- no files, no samples, and the pull-only batch needs a signed-in
    account -- so the cache is seeded with one account capture first. That row
    is the only thing in it: every interval gate stays cold.
    """
    home = tempfile.mkdtemp(prefix="ccreport-bench-home-")
    listener = _HoldListener()
    _bench_listeners[home] = listener
    cfg = Path(home, ".config", "ccreport")
    cfg.mkdir(parents=True)
    (cfg / "push.toml").write_text(
        f'[server."http://127.0.0.1:{listener.port}"]\ntoken = "energy-bench"\n'
    )
    subprocess.run(
        [str(PY), "-c", SEED_SRC, str(SRC)], env=_bench_env(home), check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return home


def _discard_bench_home(home: str) -> None:
    """Stop the home's push target and remove the directory."""
    listener = _bench_listeners.pop(home, None)
    if listener is not None:
        listener.close()
    shutil.rmtree(home, ignore_errors=True)


def _detached_run(tag: str) -> dict:
    """Watch one cold render and return what it detached.

    The render is started in a session of its own, so its reaped children have
    its pid as their pgid and each detached spawn has its own — that pgid is
    what sorts one group from the other, and it is what a detached child's own
    children inherit. Ownership of a group is settled by having been seen while
    its ppid was still the render, or, past that, by the marker in its
    environment.

    Every classification below is made from the process table alone, and ps is
    asked about a single pid only to name a process or to test a group sighted
    after the render had already exited. Each of those calls is ~7 ms the loop
    is not sampling in, which is most of the life of a process like
    `git remote get-url`.
    """
    home = _bench_home()
    env = _bench_env(home)
    env[BENCH_RUN_ENV] = tag
    baseline = set(_proc_table())
    proc = subprocess.Popen(
        [str(STATUSLINE), "-t"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, cwd=HERE, start_new_session=True,
    )
    roots: dict[int, str] = {}
    kin: dict[int, tuple[int, str]] = {}   # pid -> (pgid, name)
    tested: set[int] = set()               # leaders whose environment has been read once
    cpu_seen: dict[int, float] = {}        # pid -> highest CPU seconds ps printed for it
    span: dict[int, tuple[float, float]] = {}   # pgid -> first and last sighting, monotonic
    peak = 0
    exited_at = None
    deadline = time.monotonic() + CHILD_TIMEOUT_S
    while time.monotonic() < deadline:
        table = _proc_table()
        to_name: list[int] = []
        to_test: list[int] = []
        for pid in sorted(table):     # a group's leader has the lower pid of the two
            ppid, pgid = table[pid].ppid, table[pid].pgid
            if pid in baseline or pid in kin or pid == proc.pid:
                continue
            if pgid == proc.pid:
                kin[pid] = (pgid, UNNAMED)     # the reaped tree: counted, never named
            elif pgid == pid and ppid == proc.pid:
                # Named here rather than in the batch below, which runs a ps
                # per pid after the whole table has been walked: the push is
                # the shortest-lived of the spawns and was reaching that batch
                # already exited, and was in the report as "(exited)".
                cmd, _ = _describe(pid, tag)
                roots[pid] = label_of(cmd)
                kin[pid] = (pgid, roots[pid])
            elif pgid in roots:
                kin[pid] = (pgid, UNNAMED)
                to_name.append(pid)
            elif pgid == pid and pid not in tested:
                tested.add(pid)                # a leader met after the render exited
                to_test.append(pid)
        for pid in to_test:
            cmd, marked = _describe(pid, tag)
            if marked:
                roots[pid] = label_of(cmd)
                kin[pid] = (pid, label_of(cmd))
        for pid in to_name:
            cmd, _ = _describe(pid, tag)
            if cmd:
                kin[pid] = (kin[pid][0], label_of(cmd))
        now = time.monotonic()
        for pid, entry in table.items():
            group = kin.get(pid, (0, ""))[0]
            if group not in roots:
                continue
            # A zombie's CPU total is final and worth reading; its wall clock
            # stopped at exit, so only a running sighting moves the group's end.
            cpu_seen[pid] = max(cpu_seen.get(pid, 0.0), entry.cpu_s)
            if not entry.state.startswith("Z"):
                first, _ = span.get(group, (now, now))
                span[group] = (first, now)
        # Concurrency, not headcount: what these processes compete for is cores,
        # and a zombie uses none. The render's own tree is in the figure because
        # the question is how many of its processes are ever runnable at once.
        live = sum(
            1 for pid, entry in table.items()
            if pid in kin and not entry.state.startswith("Z")
            and (entry.pgid == proc.pid or entry.pgid in roots)
        )
        peak = max(peak, live)
        if proc.poll() is not None:
            if exited_at is None:
                exited_at = time.monotonic()
            outstanding = any(
                pid in table and not table[pid].state.startswith("Z")
                for pid in kin if kin[pid][0] in roots or pid in roots
            )
            if not outstanding and time.monotonic() - exited_at >= CHILD_SETTLE_S:
                break
    proc.wait()
    survivors = [pid for pid in roots if pid in _proc_table()]
    _discard_bench_home(home)
    groups: dict[str, dict] = {}
    for pgid, name in roots.items():
        members = [pid for pid in kin if kin[pid][0] == pgid]
        first, last = span.get(pgid, (0.0, 0.0))
        # Two roots can have one name — UNNAMED does whenever two spawns both
        # outran ps — and what the report wants under it is both of them.
        acc = groups.setdefault(name, {"cpu_s": 0.0, "wall_s": 0.0, "procs": 0})
        acc["cpu_s"] += sum(cpu_seen.get(pid, 0.0) for pid in members)
        acc["wall_s"] = max(acc["wall_s"], last - first)
        acc["procs"] += len(members)
    return {
        "returncode": proc.returncode,
        "detached": sorted(roots.values()),
        "groups": groups,
        # A grandchild can outlive its first sighting by less than the one ps
        # call it takes to name it. Its parent is still known, and "one more
        # process under usage_api" is the part of it this phase is counting.
        "descendants": sorted(
            f"child of {roots[pgid]}" if name == UNNAMED else name
            for pid, (pgid, name) in kin.items() if pid not in roots and pgid in roots
        ),
        "peak_live": peak,
        "survivors": len(survivors),
    }


UNNAMED = "(exited)"
"""Stands in for the command of a process that ended before ps could print it."""


def label_of(cmd: str) -> str:
    """A command as one word: the module for `-m pkg.mod`, else the program name.

    Full argv here is a screen of absolute paths and a session id, and the
    report's question is which process, not with which arguments.
    """
    words = cmd.split()
    if not words:
        return UNNAMED
    if "-m" in words[1:]:
        return words[words.index("-m", 1) + 1]
    return Path(words[0].strip("()")).name or words[0]


def tally(names: list[str]) -> str:
    """The names, repeats folded into a count: "security x2, git"."""
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(n if c == 1 else f"{n} x{c}" for n, c in ordered) or "none"


def fold_groups(runs: Iterable[dict[str, dict]]) -> dict[str, dict]:
    """One entry per spawn name, each field the highest any run read for it.

    Same reason the counts take the widest run: a sample can only miss CPU that
    was spent, so between two readings of one group the larger is the nearer.
    """
    folded: dict[str, dict] = {}
    for groups in runs:
        for name, m in groups.items():
            acc = folded.setdefault(name, {"cpu_s": 0.0, "wall_s": 0.0, "procs": 0})
            for field, value in m.items():
                acc[field] = max(acc[field], value)
    return folded


def total_cpu(groups: dict[str, dict]) -> float:
    return sum(m["cpu_s"] for m in groups.values())


def measure_detached(runs: int) -> dict:
    """The most child processes seen over *runs* cold renders.

    Sampling ps can only miss a process, never invent one, so the run that saw
    the most is the run that missed the least — a median would report a dropped
    sample as the truth. Each run gets its own HOME: a second render against the
    first one's cache is a render with every gate shut.
    """
    observed = [_detached_run(f"phase4-{i}") for i in range(runs)]
    widest = max(observed, key=lambda r: (len(r["detached"]), len(r["descendants"])))
    return {
        "runs": runs,
        "detached": widest["detached"],
        "descendants": widest["descendants"],
        "groups": fold_groups(r["groups"] for r in observed),
        # Which spawns exist, as against how many one render was seen making.
        # A miss is the only error a sampler makes, so a name any run saw is a
        # name every run made — the counts above stay one render's.
        "seen": sorted({name for r in observed for name in r["detached"]}),
        "peak_live": max(r["peak_live"] for r in observed),
        "failed_renders": sum(1 for r in observed if r["returncode"] != 0),
        "survivors": max(r["survivors"] for r in observed),
    }


def sample_power(samples: int) -> dict:
    """Average cpu_power / sys_power over N one-second macmon samples."""
    out = subprocess.run(
        ["macmon", "pipe", "-s", str(samples), "-i", "1000"],
        capture_output=True, text=True, timeout=samples * 2 + 30,
    )
    cpu, sys_p = [], []
    for line in out.stdout.splitlines():
        try:
            d = json.loads(line)
            cpu.append(d["cpu_power"])
            sys_p.append(d["sys_power"])
        except (json.JSONDecodeError, KeyError):
            continue
    if not cpu:
        raise RuntimeError("macmon produced no samples")
    return {"cpu_w": sum(cpu) / len(cpu), "sys_w": sum(sys_p) / len(sys_p)}


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--runs", type=int, default=3,
                    help="timed runs per command (median reported, default 3)")
    ap.add_argument("--samples", type=int, default=8,
                    help="1s power samples per phase-2 condition (default 8)")
    ap.add_argument("--battery-wh", type=float, default=50.0,
                    help="battery capacity for context (default 50 Wh)")
    ap.add_argument("--child-runs", type=int, default=3,
                    help="cold renders watched for detached children (default 3, 0 skips)")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="emit machine-readable JSON instead of the report")
    args = ap.parse_args()

    if not STATUSLINE.exists():
        print(f"missing {STATUSLINE}", file=sys.stderr)
        return 1
    have_macmon = shutil.which("macmon") is not None
    if not have_macmon:
        print("macmon not found — skipping the power phase", file=sys.stderr)

    log = (lambda *_a: None) if args.as_json else print

    # Warmup: populate uv env cache, page caches, statusline SQLite cache
    log("warmup render ...")
    measure_child([str(STATUSLINE), "-t"])

    log(f"phase 1: per-invocation cost (median of {args.runs}) ...")
    full = median_of([str(STATUSLINE), "-t"], args.runs)

    idle = load = None
    renders_done = 0
    load_duration = 0.0
    if have_macmon:
        log(f"phase 2: idle power baseline ({args.samples}s) ...")
        idle = sample_power(args.samples)

        log(f"phase 2: power under back-to-back rendering ({args.samples}s) ...")
        loop = subprocess.Popen(
            [sys.executable, "-c", LOOP_SRC, str(STATUSLINE)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=HERE, start_new_session=True,
        )
        t0 = time.monotonic()
        try:
            load = sample_power(args.samples)
        finally:
            load_duration = time.monotonic() - t0
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        renders_done = int(load_duration / full["wall_s"])

    # After phase 2: this phase resets the gates that make a render spawn, and
    # the extra interpreters running in the power window would be charged to
    # the render loop.
    detached = None
    if args.child_runs > 0:
        log(f"phase 4: detached children ({args.child_runs} cold renders) ...")
        detached = measure_detached(args.child_runs)

    cpu_s = full["cpu_s"]
    j_low, j_high = cpu_s * CORE_W_LOW, cpu_s * CORE_W_HIGH
    measured = None
    if idle and load:
        delta_cpu = load["cpu_w"] - idle["cpu_w"]
        delta_sys = load["sys_w"] - idle["sys_w"]
        measured = {"delta_cpu_w": delta_cpu, "delta_sys_w": delta_sys}
        if delta_sys >= NOISE_FLOOR_W and renders_done:
            renders_per_s = renders_done / load_duration
            measured["j_per_render"] = delta_sys / renders_per_s

    j_mid = measured.get("j_per_render", (j_low + j_high) / 2) if measured else (j_low + j_high) / 2
    rates = [100, 500, int(3600 / full["wall_s"])]  # renders/hour scenarios
    scenarios = [
        {"renders_per_hour": r,
         "wh_per_hour": j_mid * r / 3600,
         "battery_pct_per_hour": j_mid * r / 3600 / args.battery_wh * 100}
        for r in rates
    ]

    # The detached CPU is charged to the slow render that spawned it, not spread
    # over every render: these run per interval, not per frame.
    detached_j = None
    if detached and detached["groups"]:
        detached_cpu = total_cpu(detached["groups"])
        detached_j = {
            "cpu_s": detached_cpu,
            "low": detached_cpu * CORE_W_LOW,
            "high": detached_cpu * CORE_W_HIGH,
        }

    result = {
        "full_render": full,
        "idle_power": idle,
        "load_power": load,
        "measured_delta": measured,
        "joules_per_render_est": {"low": j_low, "mid": j_mid, "high": j_high},
        "scenarios": scenarios,
        "battery_wh": args.battery_wh,
        "detached_children": detached,
        "joules_detached_est": detached_j,
    }

    if args.as_json:
        print(json.dumps(result, indent=2))
        return 0

    def row(label: str, m: dict | None) -> str:
        if m is None:
            return f"  {label:<22} (skipped)"
        return (f"  {label:<22} wall {m['wall_s']:6.2f}s   "
                f"cpu {m['cpu_s']:5.2f}s   rss {m['maxrss_mb']:5.1f}MB")

    print()
    print("=== statusline energy benchmark ===")
    print()
    print("per-invocation cost (median):")
    print(row("full render", full))
    print()
    if detached:
        names = tally(detached["detached"])
        kin = tally(detached["descendants"])
        print(f"detached children (outside the figures above, {detached['runs']} cold renders):")
        print(f"  {'spawned by a render':<22} {len(detached['detached']):>2}   {names}")
        print(f"  {'spawned by those':<22} {len(detached['descendants']):>2}   {kin}")
        print(f"  {'peak live at once':<22} {detached['peak_live']:>2}   "
              "(sampled, the reaped tree included)")
        if detached["groups"]:
            print(f"  cost per group (highest of {detached['runs']}, cpu from ps at 10ms):")
            for name, m in sorted(detached["groups"].items(), key=lambda kv: -kv[1]["cpu_s"]):
                print(f"    {name:<22} cpu {m['cpu_s']:5.2f}s   wall {m['wall_s']:5.2f}s   "
                      f"{m['procs']} proc")
            if any(m["cpu_s"] < 0.005 or m["wall_s"] < 0.005 for m in detached["groups"].values()):
                print("    a 0.00s reading is one sample tick, not a free process")
            if "ccreport.push" in detached["groups"]:
                print("    this push fails against a closed port; a real one costs more")
        if detached["failed_renders"]:
            print(f"  {detached['failed_renders']} of these renders exited non-zero — "
                  "the counts below them are not a render's")
        if detached["survivors"]:
            print(f"  {detached['survivors']} outlived the {CHILD_TIMEOUT_S:.0f}s watch "
                  "and were left running")
        print()
    if idle and load:
        print("direct power (macmon, ambient included):")
        print(f"  idle:  cpu {idle['cpu_w']:.2f}W   sys {idle['sys_w']:.2f}W")
        print(f"  load:  cpu {load['cpu_w']:.2f}W   sys {load['sys_w']:.2f}W"
              f"   ({renders_done} renders in {load_duration:.0f}s)")
        if measured and "j_per_render" in measured:
            print(f"  measured: {measured['j_per_render']:.2f} J/render")
        else:
            print(f"  delta below noise floor (<{NOISE_FLOOR_W}W) — "
                  "using CPU-time estimate")
        print()
    print(f"energy per render: ~{j_low:.1f}–{j_high:.1f} J "
          f"(cpu {cpu_s:.2f}s x {CORE_W_LOW:.0f}–{CORE_W_HIGH:.0f}W/core), "
          f"using {j_mid:.1f} J below")
    if detached_j:
        print(f"  plus detached: ~{detached_j['low']:.1f}–{detached_j['high']:.1f} J on a "
              f"slow render (cpu {detached_j['cpu_s']:.2f}s), a floor, and not in the "
              "scenarios below")
    print()
    print(f"hourly scenarios ({args.battery_wh:.0f}Wh battery):")
    for s in scenarios:
        print(f"  {s['renders_per_hour']:>5} renders/h -> "
              f"{s['wh_per_hour']:.2f} Wh/h "
              f"({s['battery_pct_per_hour']:.2f}% battery/h)")
    print()
    print("note: last scenario is the physical max (back-to-back renders).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
