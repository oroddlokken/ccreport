"""The year in slop: every number `ccreport wrapped` prints.

Pure arithmetic over records the caller already loaded, deduped and attributed.
Nothing here renders and nothing imports rich, so a page on the server could
fold its own records through the same functions.

AUDIT: the rules are documented in docs/calculation-reference.md section 14.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from ccreport import pricing, sources
from ccreport.aggregate import NokCtx, UsageRecord, bucket_by, short_model
from ccreport.tier_timeline import TIER_FIELDS, Entry, TierTimeline
from ccreport.windows import WindowInstance, implausible_reset, window_instances

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

TOP_N = 5
SYNTHETIC = "<synthetic>"
OTHER_PROJECTS = "Other projects"
"""What every project `hidden` names is folded into: one row, so the cards
show neither the names nor how many there were."""

# Persona thresholds. Shares are of calls, except the project ones, which are
# of cost. An even spread puts 7/24 = 29% of calls in the night hours, 4/24 =
# 17% in the morning ones and 2/7 = 29% on a weekend.
NIGHT_HOURS = frozenset({22, 23, 0, 1, 2, 3, 4})
MORNING_HOURS = frozenset({5, 6, 7, 8})
NIGHT_SHARE = 0.35
MORNING_SHARE = 0.30
WEEKEND_SHARE = 0.40
LIMIT_SHARE = 0.25
LIMIT_MIN_HITS = 2
DAILY_STREAK = 30
ONE_PROJECT_SHARE = 0.70
MANY_PROJECTS = 20
MANY_PROJECTS_TOP_SHARE = 0.25


@dataclass(frozen=True)
class Ranked:
    name: str
    cost: float
    share: float


@dataclass(frozen=True)
class BusiestDay:
    day: date
    cost: float
    output_tokens: int
    project: str


@dataclass(frozen=True)
class Span:
    """A run of days, both ends included."""

    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class PlanValue:
    since: date
    value: float
    paid: float


@dataclass(frozen=True)
class LimitPace:
    pct: int
    seconds: float
    """From the window opening to the first sample at *pct*."""
    day: date


@dataclass(frozen=True)
class LimitHits:
    hit: int
    seen: int
    best: LimitPace | None = None
    """The fastest window to 100%, or the fullest one where none got there."""


@dataclass(frozen=True)
class Persona:
    name: str
    reason: str


@dataclass
class Stats:
    output_tokens: int
    total_tokens: int
    cost: float
    calls: int
    unpriced_calls: int
    sessions: int
    models: list[Ranked]
    projects: list[Ranked]
    n_projects: int
    busiest: BusiestDay | None
    active_days: int
    streak: Span | None
    longest_break: Span | None
    weekdays: dict[int, int]
    """Calls by weekday, Monday 0."""
    hours: dict[int, int]
    """Calls by local hour, from the records that still have one."""
    hour_coverage: float
    """The share of all calls that *hours* counts."""
    plan: PlanValue | None = None
    limit: LimitHits | None = None
    """The weekly windows, which the persona reads."""
    session_limit: LimitHits | None = None
    """The 5-hour windows."""
    project_names: dict[str, str] = field(default_factory=dict)
    """Every project's printed name, numbered by cost when names are hidden."""


def default_range(
    today: date, *, year: int | None = None,
    start: date | None = None, end: date | None = None,
) -> tuple[date, date]:
    """The first and last day to cover, both included.

    The 12 months ending on *end* or today, unless *year* or *start* says
    otherwise. Never past today, so the header names no day yet to come.
    Raises ValueError on a contradiction or a range with no day in it.
    """
    if year is not None:
        if start or end:
            raise ValueError("--year cannot be combined with --from or --to")
        if not 1 <= year <= today.year:
            raise ValueError(f"--year {year} is not a year up to {today.year}")
        start, end = date(year, 1, 1), date(year, 12, 31)
    last = min(end or today, today)
    if start is None:
        try:
            start = last.replace(year=last.year - 1)
        except ValueError:  # 29 February
            start = last.replace(year=last.year - 1, day=28)
        start += timedelta(days=1)
    if start > last:
        raise ValueError(f"the range starts on {start} and ends on {last}")
    return start, last


def _ranked(costs: dict[str, float], limit: int) -> list[Ranked]:
    total = sum(costs.values())
    order = sorted(costs, key=lambda name: (-costs[name], name))
    return [
        Ranked(name, costs[name], costs[name] / total if total else 0.0)
        for name in order[:limit]
    ]


def _streak_and_break(days: list[date]) -> tuple[Span | None, Span | None]:
    """The longest run of consecutive *days*, and the longest gap between two.

    The earliest is used on a tie. The days before the first and after the last are
    no break: nothing says the tool was installed yet, or that it is over.
    """
    if not days:
        return None, None
    best = run = Span(days[0], days[0])
    gap: Span | None = None
    for before, after in pairwise(days):
        if (after - before).days == 1:
            run = Span(run.start, after)
        else:
            run = Span(after, after)
            idle = Span(before + timedelta(days=1), after - timedelta(days=1))
            if gap is None or idle.days > gap.days:
                gap = idle
        if run.days > best.days:
            best = run
    return best, gap


def build(
    local: list[UsageRecord], remote: Sequence[UsageRecord] = (), *,
    hide_projects: bool = False, hidden: Callable[[str | None], bool] | None = None,
) -> Stats:
    """Fold the records into every card that needs nothing but records.

    *remote* is what `-A` pulled: one row per (machine, day, project, model),
    with no session or hour. It counts toward every total and is left out of
    the cards it cannot answer.

    *hidden* says which projects fold into OTHER_PROJECTS. Their spend stays in
    every total; only the name and the count of projects go.
    """
    records = [*local, *remote]
    nok = NokCtx()

    def project_of(r: UsageRecord) -> str:
        return OTHER_PROJECTS if hidden is not None and hidden(r.project) else r.project

    projects = bucket_by(records, project_of, nok)
    order = sorted(projects, key=lambda p: (-projects[p].cost, p))
    names = {
        p: f"Project {i}" if hide_projects else p for i, p in enumerate(order, start=1)
    }

    # A synthetic entry is an error or an interrupt, so a day of nothing else
    # is a day nothing was generated.
    worked = [r for r in records if r.model != SYNTHETIC]
    by_day = bucket_by(worked, lambda r: r.day_key(), nok)
    busiest = None
    if by_day:
        top = min(by_day, key=lambda d: (-by_day[d].cost, d))
        that_day = bucket_by(
            [r for r in worked if r.day_key() == top], project_of, nok)
        main = min(that_day, key=lambda p: (-that_day[p].cost, p))
        busiest = BusiestDay(
            date.fromisoformat(top), by_day[top].cost,
            by_day[top].tokens.output, names[main],
        )
    streak, gap = _streak_and_break([date.fromisoformat(d) for d in sorted(by_day)])

    weekdays: Counter[int] = Counter()
    for r in worked:
        weekdays[date.fromisoformat(r.day_key()).weekday()] += r.count
    # An archived row is a day of a session stamped with its last call, so only
    # a row standing for a single call still says what hour it ran.
    hours = Counter(
        r.local().hour for r in local if r.count == 1 and r.model != SYNTHETIC)
    n_worked = sum(weekdays.values())

    # A `<...>` name is no model: SYNTHETIC, or a row pulled without its model.
    models = bucket_by(
        [r for r in records if not r.model.startswith("<")], lambda r: short_model(r.model), nok)
    return Stats(
        output_tokens=sum(b.tokens.output for b in projects.values()),
        total_tokens=sum(b.tokens.total for b in projects.values()),
        cost=sum(b.cost for b in projects.values()),
        calls=sum(b.count for b in projects.values()),
        unpriced_calls=sum(b.unpriced_count for b in projects.values()),
        sessions=len({r.session_id for r in local}),
        models=_ranked({m: b.cost for m, b in models.items()}, TOP_N),
        projects=[
            Ranked(names[r.name], r.cost, r.share)
            for r in _ranked({p: b.cost for p, b in projects.items()}, TOP_N)
        ],
        n_projects=len(projects),
        busiest=busiest,
        active_days=len(by_day),
        streak=streak,
        longest_break=gap,
        weekdays=dict(weekdays),
        hours=dict(hours),
        hour_coverage=hours.total() / n_worked if n_worked else 0.0,
        project_names=names,
    )


def plan_value(
    events: list[dict[str, Any]], records: Sequence[UsageRecord], end: datetime,
) -> PlanValue | None:
    """What the Claude plans in *events* cost, against what they produced.

    Both sides start at the later of the first record and the first event with
    a known price: before that the plan is unknown, and counting the usage
    without the bill would flatter the multiple.

    An event with no tier field records no reading and is skipped, as
    accounts._carried_tiers does, unless it was declared: a `backfill` with no
    tier is how a plan that stopped is written down.
    """
    claude = [r for r in records if sources.is_claude(r.source)]
    entries = [
        Entry(ts=e["ts"], account=e["account_uuid"], **{f: e[f] or None for f in TIER_FIELDS})
        for e in events
        if any(e[f] for f in TIER_FIELDS) or e["source"] == "backfill"
    ]
    priced = [
        e.ts for e in entries
        if pricing.tier_set_price(e.tiers(), datetime.fromtimestamp(e.ts, tz=UTC)) is not None
    ]
    if not claude or not priced:
        return None
    start = max(min(r.timestamp.timestamp() for r in claude), min(priced))
    timeline = TierTimeline(entries)
    costs = [
        pricing.prorated_plan_cost(timeline.stretches(account, start, end.timestamp()))
        for account in sorted({e.account for e in entries})
    ]
    paid = sum(c for c in costs if c is not None)
    if not paid:
        return None
    return PlanValue(
        since=datetime.fromtimestamp(start, tz=UTC).astimezone().date(),
        value=sum(r.cost() for r in claude if r.timestamp.timestamp() >= start),
        paid=paid,
    )


def _limit_pace(instance: WindowInstance) -> LimitPace:
    """How long *instance* took to reach its peak, or 100% where it filled.

    A stretch that opened on a plan change counts from its first sample: the
    window's own opening belongs to the allowance before it.
    """
    pct = round(instance.peak)
    ts = next(s["ts"] for s in instance.samples if round(s["used_pct"]) >= min(pct, 100))
    opened = instance.started_at
    if instance.rebased or opened is None:
        opened = instance.first_ts
    return LimitPace(
        pct=min(pct, 100), seconds=max(0.0, ts - opened),
        day=datetime.fromtimestamp(ts, tz=UTC).astimezone().date(),
    )


def limit_hits(
    window: str, samples: list[dict[str, Any]], tier_changes: Sequence[float],
    start: datetime, end: datetime,
) -> LimitHits | None:
    """How many sampled windows named *window* filled, or None with no sample in range.

    *window* is the stored name: "session" for the 5-hour one, "week" for the 7-day one.

    Counted by reset time, so a window a plan change split into two fill
    curves is still one window.
    """
    in_range = [
        s for s in samples
        if s["window"] == window and not implausible_reset(s)
        and start.timestamp() <= s["ts"] <= end.timestamp()
    ]
    instances = window_instances(in_range, tier_changes)
    if not instances:
        return None
    return LimitHits(
        hit=len({i.resets_at for i in instances if i.hit_limit}),
        seen=len({i.resets_at for i in instances}),
        best=min(
            (_limit_pace(i) for i in instances if round(i.peak) > 0),
            key=lambda p: (-p.pct, p.seconds), default=None,
        ),
    )


def persona(stats: Stats) -> Persona:
    """The one that fits, the first match being used, so one set of numbers gives one answer."""
    if (lim := stats.limit) and lim.hit >= LIMIT_MIN_HITS and lim.hit / lim.seen >= LIMIT_SHARE:
        return Persona(
            "The Rate-Limit Regular", f"You ran out of quota in {lim.hit} of {lim.seen} weeks.")
    if timed := sum(stats.hours.values()):
        night = sum(n for h, n in stats.hours.items() if h in NIGHT_HOURS) / timed
        if night >= NIGHT_SHARE:
            return Persona(
                "The Night Owl", f"{night:.0%} of your calls ran between 22:00 and 05:00.")
        morning = sum(n for h, n in stats.hours.items() if h in MORNING_HOURS) / timed
        if morning >= MORNING_SHARE:
            return Persona(
                "The Early Bird", f"{morning:.0%} of your calls ran between 05:00 and 09:00.")
    if total := sum(stats.weekdays.values()):
        weekend = (stats.weekdays.get(5, 0) + stats.weekdays.get(6, 0)) / total
        if weekend >= WEEKEND_SHARE:
            return Persona(
                "The Weekend Warrior", f"{weekend:.0%} of your calls ran on a Saturday or Sunday.")
    if stats.streak and stats.streak.days >= DAILY_STREAK:
        return Persona("The Daily Driver", f"{stats.streak.days} days in a row without a day off.")
    if stats.projects:
        share = stats.projects[0].share
        if stats.n_projects > 1 and share >= ONE_PROJECT_SHARE:
            return Persona("The Monogamist", f"One project took {share:.0%} of the spend.")
        if stats.n_projects >= MANY_PROJECTS and share < MANY_PROJECTS_TOP_SHARE:
            return Persona(
                "The Project Hoarder",
                f"{stats.n_projects} projects, and none got a quarter of the spend.")
    return Persona("The Steady Producer", "No bad habits stood out. The slop kept coming.")
