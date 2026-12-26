"""The merged speed page: per-model latency and output rate, across machines.

`ccreport speed` answers this for one machine. Here the same buckets fold every
machine's pushed spans, so a model can be compared against itself on two hosts
and against the others on one page. The span is the client's — derived off the
log's line order at parse time and pushed beside the record — and every figure
is `ccreport.speed.SpeedBucket`'s, so the page and the CLI cannot disagree
about what a median is or which replies are too short to have a rate.

Only files still on a machine's disk have timing: an archived file is never
pushed, and a row stored before protocol 3 has no span until a `--full` push
replaces its file. The page counts the calls it could not time rather than
leaving them out without saying so.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ccreport import speed
from ccreport.server import dashboard, db, reports

MIN_RATE_OUTPUT_TOKENS = speed.MIN_RATE_OUTPUT_TOKENS
"""The floor the page's footnote names, so the template reads the rule it states."""


@dataclass(frozen=True)
class SpeedRow:
    """One (model, machine) cell, or a model's every machine where machine is None."""

    model: str
    machine: str | None
    calls: int
    """Deduped calls in the range, timed or not."""
    requests: int
    """Of those, the ones with a known span."""
    turns: int
    latency_mid: float | None
    latency_p90: float | None
    rate_mid: float | None
    turn_mid: float | None

    @property
    def timed_share(self) -> float | None:
        return self.requests / self.calls if self.calls else None


@dataclass(frozen=True)
class ModelGroup:
    total: SpeedRow
    machines: list[SpeedRow] = field(default_factory=list)
    """Per machine, busiest first. Empty where one machine made every call: its
    row would repeat the total."""


@dataclass(frozen=True)
class SpeedView:
    days: int
    start: str
    end: str
    groups: list[ModelGroup]
    calls: int
    requests: int
    account: str = ""
    """The account the page is filtered to, or "" for every account."""
    project: str = ""
    accounts: list[str] = field(default_factory=list)
    """What the account filter offers."""
    projects: list[str] = field(default_factory=list)


class _Cell:
    __slots__ = ("bucket", "calls")

    def __init__(self) -> None:
        self.bucket = speed.SpeedBucket()
        self.calls = 0

    def merge(self, other: _Cell) -> None:
        self.calls += other.calls
        self.bucket.merge(other.bucket)


def _row(model: str, machine: str | None, cell: _Cell) -> SpeedRow:
    bucket = cell.bucket
    bucket.sort()
    return SpeedRow(
        model=model, machine=machine, calls=cell.calls, requests=bucket.requests,
        turns=len(bucket.turns_ms),
        latency_mid=bucket.latency_mid(), latency_p90=bucket.latency_p90(),
        rate_mid=bucket.rate_mid(), turn_mid=bucket.turn_mid(),
    )


def fold(
    calls: list[reports.SpeedRow], turns: list[tuple[str, str, int]], labels: dict[str, str],
) -> list[ModelGroup]:
    """Fold deduped calls and turns into one group per model, busiest first.

    Every call is counted toward its cell and only a timed one reaches the
    bucket, which is what lets a row say what share of it was measured. Keyed
    on the machine's label rather than its id, so two machines a person gave
    one name draw one row, the way every other page draws them.
    """
    # One cell per (model, machine id) first, so that each call is added once. The
    # few cells are then merged by label and by model.
    raw: defaultdict[tuple[str, str], _Cell] = defaultdict(_Cell)
    for model, machine_id, output_tokens, start, end in calls:
        cell = raw[model, machine_id]
        cell.calls += 1
        cell.bucket.add_request(output_tokens, start, end)
    for model, machine_id, duration_ms in turns:
        raw[model, machine_id].bucket.add_turn(duration_ms)

    models: defaultdict[str, defaultdict[str, _Cell]] = defaultdict(lambda: defaultdict(_Cell))
    for (model, machine_id), cell in raw.items():
        if speed.timed_model(model):
            cell.bucket.sort()
            models[model][labels.get(machine_id, machine_id)].merge(cell)

    groups = []
    for model, by_label in models.items():
        machines = []
        if len(by_label) > 1:
            machines = sorted(
                (_row(model, name, cell) for name, cell in by_label.items()),
                key=lambda row: (-row.calls, row.machine),
            )
        total = _Cell()
        for cell in by_label.values():
            total.merge(cell)
        groups.append(ModelGroup(total=_row(model, None, total), machines=machines))
    groups.sort(key=lambda group: (-group.total.calls, group.total.model))
    return groups


def _with_chosen(names: list[str], chosen: str) -> list[str]:
    """*names*, and *chosen* first where a URL named something else.

    Without it the field would show "All" above a table that is filtered.
    """
    return names if not chosen or chosen in names else [chosen, *names]


def build(conn, days: int, now: datetime | None = None, *,
          account: str = "", project: str = "") -> SpeedView:
    """The speed table for one range toggle, in whole local days like the dashboard's.

    *account* and *project* are displayed names, and "" filters nothing.
    """
    now = now or datetime.now(tz=UTC).astimezone()
    days = days if days in dashboard.RANGES else dashboard.DEFAULT_RANGE
    if days == dashboard.ALL_TIME:
        start, end = dashboard.all_time_bounds(db.oldest_record_ts(conn), now)
    else:
        start, end = dashboard.range_bounds(days, now)
    labels = dict(conn.execute("SELECT machine_id, label FROM machines").fetchall())
    filters = reports.Filters(
        since=start, until=end, account=account or None, project=project or None,
    )
    groups = fold(reports.load_speed(conn, filters), reports.load_turns(conn, filters), labels)
    return SpeedView(
        days=days,
        start=start.strftime("%Y-%m-%d"),
        end=(end - timedelta(days=1)).strftime("%Y-%m-%d"),
        groups=groups,
        calls=sum(group.total.calls for group in groups),
        requests=sum(group.total.requests for group in groups),
        account=account,
        project=project,
        accounts=_with_chosen(reports.account_choices(conn), account),
        projects=_with_chosen(reports.project_choices(conn), project),
    )


CACHE_MAX = 64
"""How many views `cached_build` keeps. The names come from the URL, so without a
bound anyone could add entries."""

_CACHE: dashboard.StampCache[SpeedView] = dashboard.StampCache(CACHE_MAX)


def cached_build(database: db.Database, days: int, now: datetime | None = None, *,
                 account: str = "", project: str = "") -> SpeedView:
    """build(), held against the stamp the dashboard's index is held at.

    `db.content_stamp` moves on every file a push replaces, and a file's turns
    are replaced with its records, so neither half can go stale behind it.
    """
    conn = database.connect()
    now = now or datetime.now(tz=UTC).astimezone()
    days = days if days in dashboard.RANGES else dashboard.DEFAULT_RANGE
    return _CACHE.get(
        (str(database.path), days, account, project), dashboard.cache_stamp(conn, now),
        lambda: build(conn, days, now, account=account, project=project),
    )
