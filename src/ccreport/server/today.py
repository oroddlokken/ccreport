"""The Today panel at the top of the dashboard: today's spend and the limits in force.

It shows today whatever range the page has, so it is a view of its own and not
part of `dashboard.build`. A module of its own too: it reads `limits`, which
imports `dashboard`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from ccreport import aggregate
from ccreport.server import dashboard, db, limits, reports

AVERAGE_DAYS = 30
"""How many days before today the average is taken over."""

TOP_PROJECTS = 3

LIMIT_NAMES = {"session": "Session", "week": "Week"}
"""The windows the panel shows, by the name it gives them. The others are on /limits."""


@dataclass
class Limit:
    """One running window: its name, how full it is and when it resets."""

    name: str
    used_pct: float
    resets_at: float


@dataclass
class Today:
    """Everything the panel shows."""

    day: str
    cost: float = 0.0
    cost_nok: float = 0.0
    nok_enabled: bool = False
    average: float | None = None
    """Mean cost of the days with spend among the AVERAGE_DAYS before today. None
    where there are none."""
    hours: list[float] = field(default_factory=lambda: [0.0] * 24)
    projects: list[dict] = field(default_factory=list)
    """The TOP_PROJECTS with the highest cost, as breakdown rows."""
    other_projects: int = 0
    other_cost: float = 0.0
    limits: list[Limit] = field(default_factory=list)

    @property
    def busiest(self) -> int:
        """The hour with the most spend."""
        return max(range(24), key=self.hours.__getitem__)

    def limits_at(self, now: float) -> list[Limit]:
        """The limits still running at *now*: a cached view can be older than a reset."""
        return [limit for limit in self.limits if limit.resets_at > now]


def _days(conn, first: date, last: date, hide_redacted: bool,
          load=reports.load_grouped) -> list[reports.MergedRecord]:
    """The records whose own calendar day is *first* to *last*, both included.

    The query is a day wider at each end, because a record's day is the one on
    the machine that pushed it.
    """
    start, stop = dashboard.day_bounds(first, last)
    filters = reports.Filters(since=start - timedelta(days=1), until=stop + timedelta(days=1))
    return [item for item in load(conn, filters)
            if first.isoformat() <= item.record.day_key() <= last.isoformat()
            and not (hide_redacted and item.redacted)]


def _average(conn, today: date, hide_redacted: bool) -> float | None:
    """What a day with spend cost on average, today not included."""
    costs: dict[str, float] = {}
    for item in _days(conn, today - timedelta(days=AVERAGE_DAYS), today - timedelta(days=1),
                      hide_redacted):
        day = item.record.day_key()
        costs[day] = costs.get(day, 0.0) + item.record.cost()
    spent = [cost for cost in costs.values() if cost > 0]
    return sum(spent) / len(spent) if spent else None


def _limits(conn, now: datetime) -> list[Limit]:
    """The running session and week windows, each with its account where there are several."""
    running = [window for window in limits.running_windows(conn, now) if window.window in LIMIT_NAMES]
    several = len({window.account for window in running}) > 1
    return [
        Limit(
            name=LIMIT_NAMES[window.window] + (f" · {window.account}" if several else ""),
            used_pct=window.used_pct,
            resets_at=window.resets_at,
        )
        for window in running
    ]


def build(conn, now: datetime | None = None, hide_redacted: bool = False) -> Today:
    """Today's spend by hour and project, the average it is compared with, and the limits."""
    now = (now or datetime.now(tz=UTC)).astimezone()
    today = now.date()
    midnight = dashboard.day_bounds(today, today)[0].timestamp()
    merged = _days(
        conn, today, today, hide_redacted,
        load=lambda conn, filters: reports.load_bucketed(conn, filters, origin=midnight, step=3600),
    )
    nok = reports.nok_context(merged)
    view = Today(day=today.isoformat(), nok_enabled=nok.enabled,
                 average=_average(conn, today, hide_redacted), limits=_limits(conn, now))
    hour_of = dashboard.hour_position(view.day)
    for item in merged:
        cost = item.record.cost()
        view.cost += cost
        view.cost_nok += aggregate.record_cost_nok(item.record, cost, nok)[0] or 0.0
        hour = hour_of(item)
        if hour is not None:
            view.hours[hour] += cost
    projects = [row for row in dashboard.breakdown(merged, "project", view.cost) if row["cost"] > 0]
    view.projects = projects[:TOP_PROJECTS]
    view.other_projects = len(projects[TOP_PROJECTS:])
    view.other_cost = sum(row["cost"] for row in projects[TOP_PROJECTS:])
    return view


_CACHE: dashboard.StampCache[Today] = dashboard.StampCache()


def cached_build(database: db.Database, now: datetime | None = None,
                 hide_redacted: bool = False) -> Today:
    """build(), reusing the last one until a push or a new day, as the dashboard does."""
    conn = database.connect()
    now = now or datetime.now(tz=UTC).astimezone()
    return _CACHE.get(
        (str(database.path), hide_redacted), dashboard.cache_stamp(conn, now),
        lambda: build(conn, now, hide_redacted),
    )
