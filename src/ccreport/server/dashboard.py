"""What the merged spend page shows: a headline, the tiles, a chart, a table.

Folds the same records `ccreport --server` renders, through the same
`aggregate.py`. What the page adds is the stat tiles and the shapes uPlot
wants. Five of those tiles are about the records themselves; the sixth sets
what they were worth against what the subscription behind them cost, and shows
only where a plan is declared and the page is about the whole of what it
bought.

Everything a restricted machine did not opt in to appears as one row per
account, with its real cost and token counts and no name of its own.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from ccreport import aggregate, pricing, tier_timeline
from ccreport.server import db, reports

ALL_TIME = 0
"""The toggle that starts at the oldest stored record instead of a day count."""

RANGES = (7, 30, 90, ALL_TIME)
"""What the header toggles between, in the order it draws them."""

RANGE_LABELS = {7: "7d", 30: "30d", 90: "90d", ALL_TIME: "All"}

DEFAULT_RANGE = ALL_TIME
"""What a page with no `days` opens on, and what an unknown one falls back to."""

EMPTY_SPAN_DAYS = 30
"""How wide all-time is when there is nothing stored to measure it from."""

DIMENSIONS = ("model", "tool", "day", "week", "month", "year", "project", "machine")
"""What the breakdown table switches between. Same columns throughout.

The periods run day, week, month, year so a row leads to the page one step
wider than the row above it."""

PLANNED = ("month", "year")
"""The breakdowns with plan columns: a plan is billed by the month, and a day or a
week is shorter than that."""

METRICS = ("cost", "tokens")
"""Which series the chart draws. Both are in the payload either way."""

SCOPES = ("model", "account", *(name for name in DIMENSIONS if name != "model"))
"""What a detail page can be about, in the order that page stacks its tables.
One more than the dashboard's tabs: the accounts have a column of their own
there rather than a table. Model leads, because which model was billed is the
first question a page about one project or one day is opened with."""

PERIODS = ("day", "week", "month", "year")
"""The scopes that are a span of time rather than something spending over one.
Each is its own range: the toggle cannot widen a page that is about one week."""

TRACE_LIMIT = 6
"""Series per chart before the rest fold into one. Past this the eye is reading
a legend, not a chart, and the palette has run out of hues that stay apart."""


def _midnight(day: date) -> datetime:
    """The start of a calendar day in this server's clock.

    Built from the date and not by moving another midnight: `astimezone()` gives a
    datetime one fixed offset, and adding days to it keeps that offset past a clock
    change, which puts the result an hour off.
    """
    return datetime.combine(day, time.min).astimezone()


def day_bounds(first: date, last: date) -> tuple[datetime, datetime]:
    """The half-open span of *first* to *last*, both days included, in this server's clock."""
    return _midnight(first), _midnight(last + timedelta(days=1))


def _days_between(start: datetime, end: datetime) -> int:
    """How many calendar days two midnights are apart.

    (end - start).days is one short over the day daylight saving starts, which has
    23 hours.
    """
    return (end.date() - start.date()).days


def range_bounds(days: int, now: datetime) -> tuple[datetime, datetime]:
    """The half-open span a range toggle selects, ending at the next midnight.

    Whole local days: a span ending at the current minute makes the chart's
    last column a part-day that reads as a collapse in usage.
    """
    stop = now.astimezone().date() + timedelta(days=1)
    return _midnight(stop - timedelta(days=days)), _midnight(stop)


def all_time_bounds(oldest: float | None, now: datetime) -> tuple[datetime, datetime]:
    """The span from the oldest record's local day to the same next midnight.

    A database with nothing in it falls back to `EMPTY_SPAN_DAYS`: a zero-day
    axis has no columns to draw and reads as a broken chart rather than an
    empty one.
    """
    if oldest is None:
        return range_bounds(EMPTY_SPAN_DAYS, now)
    today = now.astimezone().date()
    first = datetime.fromtimestamp(oldest, tz=UTC).astimezone().date()
    return _midnight(min(first, today)), _midnight(today + timedelta(days=1))


def week_key(day: str) -> str:
    """The Monday that opens the week a calendar day falls in."""
    parsed = date.fromisoformat(day)
    return (parsed - timedelta(days=parsed.weekday())).isoformat()


def week_label(key: str) -> str:
    """A week as its first and last day: "2026-12-21 – 12-27".

    The Monday alone, which is what a week is keyed on, reads as a day. The year
    is repeated only where the week ends in another one.
    """
    first, stop = _period_dates("week", key)
    last = (stop - timedelta(days=1)).isoformat()
    return f"{first} – {last if last[:4] != key[:4] else last[5:]}"


def _period_dates(dimension: str, key: str) -> tuple[date, date]:
    """The first calendar day in one period and the first day after it.

    Raises ValueError on a key the period cannot parse. A week is keyed on any
    date it contains and opens on that date's Monday, so the seven URLs of one
    week all draw it.
    """
    if dimension == "year":
        first = date.fromisoformat(f"{key}-01-01")
        return first, first.replace(year=first.year + 1)
    if dimension == "month":
        first = date.fromisoformat(f"{key}-01")
        return first, (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    day = date.fromisoformat(key)
    if dimension == "week":
        first = day - timedelta(days=day.weekday())
        return first, first + timedelta(days=7)
    return day, day + timedelta(days=1)


def period_span(dimension: str, key: str) -> tuple[datetime, datetime, list[str]]:
    """One period page's bounds in this server's clock, and the days it covers.

    The days are counted over dates rather than derived from the two bounds: an
    hour of daylight saving inside the period leaves (end - start).days one
    short of the calendar days in the period, which drops a column and a
    day of spend off the end of the axis.
    """
    first, stop = _period_dates(dimension, key)
    axis = [(first + timedelta(days=offset)).isoformat() for offset in range((stop - first).days)]
    return _midnight(first), _midnight(stop), axis


def containing_periods(dimension: str, key: str) -> dict[str, list[str]]:
    """The wider periods one period page is inside, per dimension.

    A week is listed under both months and both years it touches, since neither
    of them contains all of it. A year has nothing wider and answers with an empty
    map.
    """
    if dimension == "day":
        return {"week": [week_key(key)], "month": [key[:7]], "year": [key[:4]]}
    if dimension == "week":
        first, stop = _period_dates("week", key)
        ends = first.isoformat(), (stop - timedelta(days=1)).isoformat()
        return {"month": list(dict.fromkeys(end[:7] for end in ends)),
                "year": list(dict.fromkeys(end[:4] for end in ends))}
    if dimension == "month":
        return {"year": [key[:4]]}
    return {}


@dataclass(frozen=True)
class PeriodLink:
    """One link in a period page's header."""

    dimension: str
    key: str
    step: str
    """previous or next."""


def period_links(dimension: str, key: str, today: date) -> list[PeriodLink]:
    """The previous period and the next one. The wider ones are links under the total.

    A period that starts after *today* gets no link: its page is empty.
    """
    first, stop = _period_dates(dimension, key)
    size = {"month": 7, "year": 4}.get(dimension, 10)
    links = []
    if first > date.min:
        before, _ = _period_dates(dimension, (first - timedelta(days=1)).isoformat()[:size])
        links.append(PeriodLink(dimension, before.isoformat()[:size], "previous"))
    if stop <= today:
        links.append(PeriodLink(dimension, stop.isoformat()[:size], "next"))
    return links


def _billed_until(now: datetime) -> date:
    """The first day after the month *now* is in: how far a year page's plan is priced.

    A plan is billed a month at a time, so the running month is paid for in full
    and the months after it are not. Priced to 31 December, a year in January
    would compare one month of spend with twelve months of subscription.
    """
    return (now.astimezone().date().replace(day=28) + timedelta(days=4)).replace(day=1)


def chosen_span(conn, first: str, last: str, now: datetime | None = None) -> tuple[date, date] | None:
    """The days a from/to pair selects, both included, or None where it selects none.

    None is also the answer for a date that does not parse, as an unknown `days`
    falls back to the default range. A reversed pair is put in order. The span is
    cut to the days the server can have records on, because the chart has a
    column for each day and the URL can name any two dates.
    """
    try:
        low, high = sorted((date.fromisoformat(first), date.fromisoformat(last)))
    except ValueError:
        return None
    start, end = all_time_bounds(db.oldest_record_ts(conn), now or datetime.now(tz=UTC))
    low, high = max(low, start.date()), min(high, end.date() - timedelta(days=1))
    return (low, high) if low <= high else None


def _period_stub(key: str) -> dict:
    """A breakdown row for a wider period this page folded no records into."""
    return {"key": key, "cost": 0.0, "tokens": 0, "output": 0, "share": 0.0, "calls": 0}


@dataclass
class Tile:
    """One stat tile: a number and the line derived under it."""

    label: str
    value: str
    subline: str


@dataclass
class AccountRow:
    """The left column: one row per account, with its share of the total."""

    account: str
    cost: float
    tokens: int
    share: float
    """Fraction of the total cost, for the bar and the percentage beside it."""
    slot: int = 0
    """Which chart colour the account has; see _account_slots."""


@dataclass
class Series:
    """One account's daily values, aligned to the chart's day axis."""

    account: str
    slot: int = 0
    cost: list[float] = field(default_factory=list)
    tokens: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class Scope:
    """What one detail page is about, as the breakdown row spells it.

    The key is matched against the string the table shows rather than against a
    stored column, so an account alias, a machine label and a redacted project
    bucket all lead to the rows they stand for.
    """

    dimension: str
    key: str

    @property
    def is_period(self) -> bool:
        """Whether this page is a span of time, which has no range toggle."""
        return self.dimension in PERIODS


@dataclass
class Trace:
    """One line on a chart: a label and a value per bucket on the axis."""

    label: str
    values: Sequence[float | None]
    """None is a bucket nothing was measured in, which uPlot draws as a gap. The
    record folds never produce one — a dense axis makes an idle hour a zero —
    but a fill curve does: a machine that took no reading in a bucket is not a
    machine whose quota emptied."""
    slot: int | None = None
    """The palette index an account has everywhere. None takes the trace's own
    position on the chart."""
    folded: bool = False
    """Whether this is the "Other" trace, which is grey: the palette has one hue
    for each trace up to TRACE_LIMIT and none for this one."""


@dataclass
class Chart:
    """One plot: its axis, its lines, and what the numbers on them are."""

    key: str
    title: str
    unit: str
    """usd, tokens or calls. Picks the tick format, and says why two charts
    that look alike are not one chart with two scales."""
    axis: list[str]
    traces: list[Trace]
    until: str | None = None
    """Where the plot ends if that is after the axis: a running window's reset."""


@dataclass
class Dashboard:
    """Everything one render of the page needs."""

    days: int
    start: str
    end: str
    total_cost: float
    total_cost_nok: float
    nok_enabled: bool
    accounts: list[AccountRow]
    tiles: list[Tile]
    chart_days: list[str]
    series: list[Series]
    breakdowns: dict[str, list[dict]]
    machines: list[str]
    scope: Scope | None = None
    chosen: bool = False
    """Whether start..end was selected by date, in place of the *days* range."""
    planned: bool = True
    """Whether the month and year tables have plan columns; see _price_rows."""
    charts: list[Chart] = field(default_factory=list)
    """Empty on the whole-server page, which has one chart and a toggle."""


def _fmt_tokens(n: float) -> str:
    """A token count at the scale a person reads it: 1.2M, 940K, 812."""
    for suffix, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            return f"{n / size:.1f}{suffix}"
    return f"{n:.0f}"


def _fmt_usd(value: float) -> str:
    if value >= 1000:
        return f"${value:,.0f}"
    if value >= 10:
        return f"${value:.0f}"
    return f"${value:.2f}"


def _uncached_input_rate(model: str, when: datetime) -> float:
    """What one input token costs uncached, for the cache-reads tile."""
    prices = pricing.find_pricing(model, when)
    return prices.get("input", 0.0) if prices else 0.0


def _tiles(merged: list[reports.MergedRecord], total_cost: float) -> list[Tile]:
    """The five tiles, each with the subline its number is read against.

    Cache reads vs spend prices every cache read as fresh input, then divides by
    the whole bill. The multiple answers "is the caching working"; a dollar
    figure does not. It is not what caching saved: the denominator covers output
    and uncached input too, and the reads themselves were not free.
    """
    tokens = aggregate.TokenCounts()
    read_at_input_price = 0.0
    days: set[str] = set()
    for item in merged:
        rec = item.record
        tokens += rec.tokens
        days.add(rec.day_key())
        rate = _uncached_input_rate(rec.model, rec.timestamp)
        read_at_input_price += rec.tokens.cache_read * rate

    active = max(len(days), 1)
    observed_input = tokens.input + tokens.cache_create + tokens.cache_read
    cached_share = (tokens.cache_read / observed_input * 100) if observed_input else 0.0
    read_multiple = (read_at_input_price / total_cost) if total_cost > 0 else 0.0

    return [
        Tile("Processed tokens", _fmt_tokens(tokens.total),
             f"{_fmt_tokens(tokens.total / active)} per active day, {active} days"),
        Tile("Cached input", _fmt_tokens(tokens.cache_read),
             f"{cached_share:.0f}% of observed input"),
        Tile("Uncached input", _fmt_tokens(tokens.input + tokens.cache_create),
             f"{_fmt_tokens(tokens.cache_create)} written to cache"),
        Tile("Output", _fmt_tokens(tokens.output),
             f"{_fmt_tokens(tokens.output / active)} per active day"),
        Tile("Cache reads vs spend", f"{read_multiple:.1f}x",
             f"{_fmt_usd(read_at_input_price)} if those reads had been fresh input, "
             f"against {_fmt_usd(total_cost)} at API rates"),
    ]


SLICE_SCOPES = ("model", "tool", "project", "machine")
"""Pages whose spend is one part of what the subscription bought.

The multiple is worth showing there — one project outrunning the whole plan by
itself is the interesting case — but the denominator is still the entire
subscription, so the subline has to say the numerator is a slice. Everything
else (the server-wide page, one account, one span of time) compares two things
that cover the same ground and needs no such qualifier.
"""


def _active_span(merged: list[reports.MergedRecord], start: datetime,
                 end: datetime) -> tuple[datetime, datetime]:
    """The part of *start*..*end* the page's own records actually cover.

    A page about one project is set against the subscription that bought it,
    and the denominator has to cover the same period as the numerator. The
    range bounds do not: on the all-time toggle they run from the server's
    oldest record, so a project first seen in August was priced against every
    month since February and read as barely having paid for itself.

    Whole local days, so a project seen once still spans a day rather than an
    instant, and clipped to the range so a toggle still narrows the page.
    """
    if not merged:
        return start, end
    stamps = [item.record.timestamp for item in merged]
    first = _midnight(min(stamps).astimezone().date())
    last = _midnight(max(stamps).astimezone().date() + timedelta(days=1))
    return max(first, start), min(last, end)


def _fmt_span(months: float, days: int) -> str:
    """How long a span is, in whichever unit reads as a quantity at that scale.

    "0.3 months" is a fraction a reader has to convert; "8 days" is the same
    span already converted. The cut is just above one month, so a span of
    roughly a month is called one rather than 31 days.
    """
    if months >= 1.05:
        return f"{months:.1f} months"
    return "1 day" if days == 1 else f"{days} days"


def _plan_tile(total_cost: float, plan_usd: float, saved_nok: float | None,
               slice_of: str | None = None, span: str = "") -> Tile:
    """The valuation set against what the subscription cost over the same span.

    A multiple as the number, because "44x" is the answer and a dollar figure
    is the evidence. The subline says what is being compared: the valuation
    prices every call at API list rates, so it is what this work would have
    cost through the API and not money anyone was charged.

    *span* is how long the page covers, so a figure that sums several months of
    subscription cannot be read as one month's price — which is what "$934
    plan" was doing. *slice_of* names the dimension when the page is about one
    part of that spend, and the subline then says so. Without it the same sentence would
    read identically on a page about one model and a page about everything,
    which is the reading that turns a true number into a false claim.

    *saved_nok* is the page's kroner total minus the plan in kroner, so it is
    never more than the total above it. None where the plan has no rate.
    """
    multiple = (total_cost / plan_usd) if plan_usd > 0 else 0.0
    saved = total_cost - plan_usd
    # A quiet span is worth less than the plan it ran on, and the sentence has
    # to say so: "-$99.93 more than" is a sign printed where a word belongs.
    direction = "more" if saved >= 0 else "less"
    in_nok = "" if saved_nok is None else f" (kr {saved_nok if saved >= 0 else -saved_nok:,.0f})"
    # "the $140 plan" reads as a plan that costs $140. It is the share of each
    # month's subscription this span covers, prorated by days, so the sentence
    # has to name it as a quantity of subscription rather than as a price.
    alone = f" — this {slice_of} alone" if slice_of else ""
    over = f" across {span}" if span else ""
    return Tile(
        "Value vs plan", f"{multiple:.1f}x",
        f"{_fmt_usd(abs(saved))}{in_nok} {direction} than the {_fmt_usd(plan_usd)} "
        f"of subscription{over}{alone}, valued at API rates",
    )


def _account_slots(conn) -> dict[str, int]:
    """Each account's chart colour, by the name a page shows.

    Given out over every account the server has, in the order they arrived, and
    not over the ones on the page: ranked by cost, an account changed colour with
    the range.
    """
    aliases = db.account_aliases(conn)
    names = dict.fromkeys(reports.account_display(row["account_uuid"], row["label"], aliases)
                          for row in reports.account_names(conn))
    return {name: slot for slot, name in enumerate(names)}


def _account_rows(report, total_cost: float, slots: dict[str, int]) -> list[AccountRow]:
    return [
        AccountRow(
            account=row.key,
            cost=row.agg.cost,
            tokens=row.agg.tokens.total,
            share=(row.agg.cost / total_cost) if total_cost > 0 else 0.0,
            slot=slots.get(row.key, 0),
        )
        for row in report.rows
    ]


def _day_axis(start: datetime, days: int) -> list[str]:
    """The calendar days a range covers, in order."""
    return [(start + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(days)]


def _covered_axis(axis: list[str], merged: list[reports.MergedRecord]) -> list[str]:
    """*axis* cut back to the first and last day *merged* has a record on.

    A page about one model is charted over the range toggle, which on all-time
    opens at the server's oldest record. A model first seen in July then drew
    four fifths of every plot as a flat zero and squeezed its own shape into
    the right edge.

    Cut on `day_key` rather than on the timestamp `_active_span` reads: that is
    the pushing machine's calendar day, and a machine an hour off this server's
    clock would otherwise keep a record whose instant falls outside the day it
    belongs to, which `_day_position` drops. Records with no day on the axis
    leave it whole -- there is nothing to centre on.
    """
    days = {item.record.day_key() for item in merged}
    covered = [position for position, day in enumerate(axis) if day in days]
    if not covered:
        return axis
    return axis[covered[0]:covered[-1] + 1]


def _day_position(axis: list[str]):
    """The position of a record on a day axis, or None if it falls outside it."""
    index = {day: position for position, day in enumerate(axis)}
    return lambda item: index.get(item.record.day_key())


def hour_position(day: str):
    """The hour a record has on one day of this server's clock, or None on another day.

    Read off the clock and not counted from midnight: a day that daylight saving
    starts or ends on has 23 or 25 hours, so after the change the count is an hour
    off. The hour that occurs twice in autumn is one column.
    """
    def position(item: reports.MergedRecord) -> int | None:
        local = item.record.timestamp.astimezone()
        return local.hour if local.date().isoformat() == day else None
    return position


def _chart(merged: list[reports.MergedRecord], axis: list[str],
           accounts: list[str], slots: dict[str, int]) -> list[Series]:
    """One series per account over a dense day axis.

    Dense, so a day nobody worked is a zero rather than a gap the line jumps
    across.
    """
    position_of = _day_position(axis)
    series = {account: Series(account=account, slot=slots.get(account, 0),
                              cost=[0.0] * len(axis), tokens=[0.0] * len(axis))
              for account in accounts}
    for item in merged:
        position = position_of(item)
        if position is None or item.account not in series:
            continue
        series[item.account].cost[position] += item.record.cost()
        series[item.account].tokens[position] += item.record.tokens.total
    return [series[account] for account in accounts]


_DIMENSION_KEYS = {
    "account": lambda item: item.account,
    "model": lambda item: item.record.model,
    "tool": lambda item: item.record.source,
    "day": lambda item: item.record.day_key(),
    "week": lambda item: week_key(item.record.day_key()),
    "month": lambda item: item.record.day_key()[:7],
    "year": lambda item: item.record.day_key()[:4],
    "project": lambda item: item.record.project,
    "machine": lambda item: item.machine,
}
"""What each breakdown groups on. machine is the one no local report has."""


def _hour_axis(day: str) -> list[str]:
    """The 24 local hours of one day, as the stamps the chart plots on."""
    return [f"{day}T{hour:02d}:00" for hour in range(24)]


def traced(merged: list[reports.MergedRecord], axis: list[str],
           position_of, pairs_of) -> list[Trace]:
    """One trace per key, dense over *axis*, fattest first.

    Public because the window pages fold the same records over an axis of their
    own; the three helpers below it are shared for the same reason.

    *pairs_of* turns one record into the (label, value) pairs it contributes:
    one for a cost split by account, four for a split by token kind. Dense
    again, so an idle hour is a zero and not a gap.
    """
    traces: dict[str, list[float]] = {}
    for item in merged:
        position = position_of(item)
        if position is None:
            continue
        for label, value in pairs_of(item):
            traces.setdefault(label, [0.0] * len(axis))[position] += value
    ordered = sorted(traces.items(), key=lambda pair: -sum(pair[1]))
    out = [Trace(label=label, values=values) for label, values in ordered[:TRACE_LIMIT]]
    if len(ordered) > TRACE_LIMIT:
        rest = [sum(values) for values in zip(*(v for _, v in ordered[TRACE_LIMIT:]), strict=True)]
        out.append(Trace(label="Other", values=rest, folded=True))
    return out


def token_pairs(item: reports.MergedRecord) -> list[tuple[str, float]]:
    """One record's tokens as the four kinds they were billed as."""
    tokens = item.record.tokens
    return [
        ("Input", float(tokens.input)),
        ("Output", float(tokens.output)),
        ("Cache write", float(tokens.cache_create)),
        ("Cache read", float(tokens.cache_read)),
    ]


def _charts(merged: list[reports.MergedRecord], axis: list[str], position_of,
            slots: dict[str, int]) -> list[Chart]:
    """The plots a detail page draws over one axis, at most four.

    Four rather than one with a toggle: cost, what it went on, what shape the
    tokens were and how many calls they came from answer different questions, and
    a reader comparing them wants them on screen together. One scale each — a
    dollar axis and a token axis on one plot would be two charts drawn over
    each other.

    A cost chart with one trace is dropped: it redraws the headline figure
    under a second title. That covers the page split by what it is already
    about — an account page's cost by account — and the project worked on by
    one account, which is the same chart from the other side. Calls is one
    trace by design and is not a cost split.
    """
    charts = [
        Chart(key="cost-account", title="Cost by account", unit="usd", axis=axis,
              traces=traced(merged, axis, position_of,
                             lambda item: [(item.account, item.record.cost())])),
        Chart(key="cost-model", title="Cost by model", unit="usd", axis=axis,
              traces=traced(merged, axis, position_of,
                             lambda item: [(item.record.model, item.record.cost())])),
        Chart(key="tokens-kind", title="Tokens by kind, log scale", unit="tokens", axis=axis,
              traces=traced(merged, axis, position_of, token_pairs)),
        Chart(key="calls", title="Calls", unit="calls", axis=axis,
              traces=traced(merged, axis, position_of,
                             lambda item: [("Calls", float(item.record.count))])),
    ]
    for trace in charts[0].traces:
        if not trace.folded:
            trace.slot = slots.get(trace.label)
    return [chart for chart in charts
            if not (chart.key.startswith("cost-") and len(chart.traces) == 1)]


def breakdown(merged: list[reports.MergedRecord], dimension: str,
               total_cost: float, nok: aggregate.NokCtx | None = None) -> list[dict]:
    """One dimension's rows: cost, share, total tokens and output tokens.

    Priciest first, and a period newest first: by cost, the months of a year run
    08, 07, 04 and no trend can be read off them.

    With *nok* a row also has its cost in kroner, each record at its own date,
    which is what the plan columns subtract from.

    Every dimension folds the same records, so all four total the same cost.
    """
    key_fn = _DIMENSION_KEYS[dimension]
    folded: dict[str, aggregate.AggBucket] = {}
    for item in merged:
        bucket = folded.setdefault(str(key_fn(item)), aggregate.AggBucket())
        bucket.tokens += item.record.tokens
        bucket.cost += item.record.cost()
        bucket.count += item.record.count
        if nok is not None:
            amount, _ = aggregate.record_cost_nok(item.record, item.record.cost(), nok)
            bucket.cost_nok += amount or 0.0
    if dimension in PERIODS:
        rows = sorted(folded.items(), reverse=True)
    else:
        rows = sorted(folded.items(), key=lambda pair: -pair[1].cost)
    return [
        {
            "key": key,
            "cost": bucket.cost,
            "tokens": bucket.tokens.total,
            "output": bucket.tokens.output,
            "share": (bucket.cost / total_cost) if total_cost > 0 else 0.0,
            "calls": bucket.count,
            **({"cost_nok": bucket.cost_nok} if nok is not None else {}),
        }
        for key, bucket in rows
    ]


def _covered_days(dimension: str, key: str, first: date, stop: date) -> tuple[date, date, int]:
    """The days of a month or year row that *first*..*stop* has, and the period's length.

    *stop* is the first day after the span, as the second value is.
    """
    opens, closes = _period_dates(dimension, key)
    return max(opens, first), min(closes, stop), (closes - opens).days


def _utc_midnight(day: date) -> datetime:
    """A day's start on the clock the declared timeline's dates are read in."""
    return datetime.combine(day, time.min, tzinfo=UTC)


def _price_rows(rows: list[dict], dimension: str, plans: _Plans | None, nok: aggregate.NokCtx,
                span: tuple[date, date], today: date) -> None:
    """Add the plan columns to month or year *rows*, over the days the page covers.

    *plans* is None on a page about one part of the spending, which has no such
    columns: a project beside the whole subscription reads as a plan that lost
    money. The tile there makes the same comparison and says it is a part.

    A row the page has only some days of is priced for those days and says how
    many they are: five days of spend against a whole month's plan reads as a
    month that barely paid for itself. Days after *today* are not covered yet, so
    the running month is such a row.
    """
    stop = min(span[1], today + timedelta(days=1))
    for row in rows:
        opens, closes, length = _covered_days(dimension, row["key"], span[0], stop)
        days = (closes - opens).days
        if 0 < days < length:
            row["covered"], row["length"] = days, length
        if plans is None:
            continue
        bounds = _utc_midnight(opens), _utc_midnight(closes)
        usd = plans.cost(*bounds)
        if usd is None:
            continue
        row["plan_usd"] = usd
        row["plan_multiple"] = (row["cost"] / usd) if usd > 0 else 0.0
        row["plan_saved"] = row["cost"] - usd
        in_nok = plans.cost_nok(*bounds, nok, today)
        row["plan_saved_nok"] = None if in_nok is None else row["cost_nok"] - in_nok


class _Plans:
    """One page's declared timelines, ready to price any span the page shows.

    Built once per render: the timeline is one query however many spans are
    priced against it, and a page prices one per month plus one for its own
    range.
    """

    def __init__(self, conn, accounts: set[str] | None = None) -> None:
        entries = db.account_tiers(conn)
        self._timeline = tier_timeline.TierTimeline(entries)
        if accounts is None:
            # Every declared plan, which is what a page about a span rather
            # than about one account has to divide by: a subscription is paid
            # for whether or not that account was worked on that day, the same
            # reason a month page charges the whole month. An account that
            # stopped paying declares it as an entry with no tier field, which
            # prices to None and drops out of the sum.
            self._uuids = sorted({entry.account for entry in entries})
            return
        aliases = db.account_aliases(conn)
        # Display names, because that is what a folded record has and what
        # a breakdown row groups on. The timeline is keyed by uuid, so the two
        # meet here and nowhere else. account_names rather than
        # account_overview: the spend beside a name there costs a dedup scan of
        # every record, and a plan tile throws it away.
        self._uuids = [
            row["account_uuid"] for row in reports.account_names(conn)
            if reports.account_display(row["account_uuid"], row["label"], aliases) in accounts
        ] if entries else []

    def cost(self, start: datetime, end: datetime) -> float | None:
        """What the plans behind this page's accounts cost over *start*..*end*.

        Summed across them, so the whole-server page sets one figure against
        one valuation and an account page sets that account's.

        Prorated by calendar month rather than over the span, so a seven-day
        range costs a quarter of a month and half a year costs six of them.

        None where no account has a declared plan covering the span, which a
        caller must not turn into zero: $0.00 beside real spend reads as a span
        that was free, and a multiple over it reads as infinite.
        """
        if end <= start:
            return None
        total, priced = 0.0, False
        for uuid in self._uuids:
            spans = self._timeline.stretches(uuid, start.timestamp(), end.timestamp())
            usd = pricing.prorated_plan_cost(spans)
            if usd is not None:
                total, priced = total + usd, True
        return total if priced else None

    def cost_nok(self, start: datetime, end: datetime, nok: aggregate.NokCtx,
                 today: date) -> float | None:
        """`cost` in kroner, each month of it at that month's last rate.

        A record converts at its own date, so a plan converted at one date for
        the whole span cannot be subtracted from the records' total: over a year
        of moving rates the saving came out larger than the total. The running
        month takes *today*'s rate.

        None where nothing is priced, or where a priced month has no rate.
        """
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        total, priced = 0.0, False
        while start < end:
            _, closes = _period_dates("month", start.strftime("%Y-%m"))
            stop = min(end, _utc_midnight(closes))
            usd = self.cost(start, stop)
            if usd is not None:
                rate, _ = nok.rate_for(min(closes - timedelta(days=1), today))
                if rate is None:
                    return None
                total, priced = total + usd * rate * (1.25 if nok.mva else 1.0), True
            start = stop
        return total if priced else None


_CACHE_LOCK = threading.Lock()


def cache_stamp(conn, now: datetime) -> tuple:
    """What a cached view is checked against: what has been pushed, and the day.

    `db.content_stamp` covers every write and every name typed into /settings.
    The local date is beside it because a range ends at the next midnight, and
    a view cached across one keeps drawing yesterday's axis.
    """
    return db.content_stamp(conn), now.strftime("%Y-%m-%d")


class StampCache[T]:
    """Built views, each kept until the stamp it was built from moves.

    *limit* evicts the least recently served entry and belongs to a key space
    that grows — one entry per entity, per window instance, per day. A key
    space of one entry per range toggle passes None and needs no bound.

    Two threads missing on one key both build. That costs a duplicate query,
    where keeping the lock through a build queues every other key behind one.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.limit = limit
        self._held: OrderedDict[tuple, tuple[tuple, T]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._held)

    def clear(self) -> None:
        self._held.clear()

    def get(self, key: tuple, stamp: tuple, build: Callable[[], T]) -> T:
        """The view cached for *key* under *stamp*, or what *build* returns.

        Whatever *build* raises propagates and nothing is stored for it: a URL
        naming a window nobody pushed is a 404 on every request rather than a
        cached one.
        """
        with _CACHE_LOCK:
            held = self._held.get(key)
            if held is not None and held[0] == stamp:
                self._held.move_to_end(key)
                return held[1]
        view = build()
        with _CACHE_LOCK:
            self._held[key] = (stamp, view)
            self._held.move_to_end(key)
            while self.limit is not None and len(self._held) > self.limit:
                self._held.popitem(last=False)
        return view


_CACHE: StampCache[Dashboard] = StampCache()


def cached_build(database: db.Database, days: int, now: datetime | None = None,
                 hide_redacted: bool = False,
                 span: tuple[date, date] | None = None) -> Dashboard:
    """build(), reusing the last one until a push or a new day invalidates it.

    One entry per (database, range toggle, preference), so the whole cache is
    twice as many entries as RANGES has per server. A *span* has as many values
    as there are pairs of days, so those views go in the bounded cache.

    Keyed on the database path and not on the range alone, because a process
    can have more than one — every server test does — and two empty databases
    have the same stamp. The preference is in the key because it changes every
    figure in the view, and one browser's cookie must not answer another's
    request.
    """
    conn = database.connect()
    now = now or datetime.now(tz=UTC).astimezone()
    days = days if days in RANGES else DEFAULT_RANGE
    cache = _CACHE if span is None else _DETAIL_CACHE
    return cache.get(
        (str(database.path), days, hide_redacted, span), cache_stamp(conn, now),
        lambda: build(conn, days, now, hide_redacted=hide_redacted, span=span),
    )


DETAIL_CACHE_MAX = 96
"""How many detail pages `cached_detail` keeps before the oldest is evicted.

Chosen against what one weighs rather than picked round: an all-time entry on a
three-year corpus is its four charts, seven series each over a day per column,
plus the breakdown rows behind them -- a few hundred kilobytes at the top end.
Ninety-six of those is tens of megabytes of memory against a server whose database
is hundreds, and it covers every model, machine and account a server has with
room for the months people click through.
"""

_DETAIL_CACHE: StampCache[Dashboard] = StampCache(DETAIL_CACHE_MAX)


def cached_detail(database: db.Database, days: int, scope: Scope,
                  now: datetime | None = None, hide_redacted: bool = False,
                  span: tuple[date, date] | None = None) -> Dashboard:
    """One entity's page, cached the way `cached_build` caches the index.

    Bounded, where `cached_build` needs no bound. Its key space is one entry
    per range toggle per server; this one is one per model, project, machine,
    account, day, week, month and year the server has, and a new day arrives
    every day.

    Raises whatever `build` raises -- a period key that is not a date is a
    ValueError, and nothing is stored for it.
    """
    conn = database.connect()
    now = now or datetime.now(tz=UTC).astimezone()
    days = days if days in RANGES else DEFAULT_RANGE
    return _DETAIL_CACHE.get(
        (str(database.path), days, scope.dimension, scope.key, hide_redacted, span),
        cache_stamp(conn, now),
        lambda: build(conn, days, now, scope=scope, hide_redacted=hide_redacted, span=span),
    )


def _period_records(conn, start: datetime, end: datetime, days: set[str],
                    hourly: bool) -> list[reports.MergedRecord]:
    """One period's records: the ones whose own calendar day is in the period.

    The ts window is a day wider at each end and the day is matched afterwards:
    `day` is the pushing machine's calendar day, and a machine an hour off this
    server's clock keeps records whose instant falls outside the local day they
    belong to.

    A day page loads records one at a time because the hour is what it plots.
    Anything wider plots by day and takes the grouped path, which folds the
    hour away and returns a few thousand rows instead of the corpus.
    """
    filters = reports.Filters(since=start - timedelta(days=1), until=end + timedelta(days=1))
    load = reports.load if hourly else reports.load_grouped
    return [item for item in load(conn, filters) if item.record.day_key() in days]


def is_known(conn, scope: Scope) -> bool:
    """Whether anything stored answers to the name a detail page was asked for.

    Reads the whole history, so a caller asks only about a page that came out
    empty: a name idle in one range, or whose records the redacted-spend cookie
    hides, is a real one. A machine that has a token and has pushed nothing is too.
    """
    if scope.dimension == "machine" and conn.execute(
        "SELECT 1 FROM machines WHERE label = ?", (scope.key,),
    ).fetchone():
        return True
    key_of = _DIMENSION_KEYS[scope.dimension]
    return any(str(key_of(item)) == scope.key for item in reports.load_grouped(conn))


def _visible(merged: list[reports.MergedRecord], hide_redacted: bool) -> list[reports.MergedRecord]:
    """*merged*, less the records whose project name their machine stripped.

    Dropped here rather than in SQL so the fold, the axis and every breakdown
    see one set of records: a page that charted a day the filter had emptied
    would draw a gap the table below it does not have.
    """
    return [item for item in merged if not item.redacted] if hide_redacted else merged


def build(conn, days: int, now: datetime | None = None,
          scope: Scope | None = None, hide_redacted: bool = False,
          span: tuple[date, date] | None = None) -> Dashboard:
    """Everything the page shows, for one range toggle and one scope.

    With a *scope* the same fold runs over the records that match it alone, and
    the page gains the four charts. A period scope is its own range: the toggle
    cannot widen a page that is about one day, week, month or year.

    *span* is the first and last day selected on the chart, as `chosen_span`
    returns them. It replaces the range *days* names, and a period scope ignores
    it. Its records are matched on their own calendar day, as a period page's
    are, so selecting one day gives the total /day has for it.

    *hide_redacted* leaves out every record a restricted machine stripped the
    project from, which the totals, the account rows and the charts all lose
    with it. A call two machines pushed, where the stripped copy is the one the
    dedup kept, goes with them rather than falling back to the named copy.

    Raises ValueError where a period scope's key is not a date that period can
    be keyed on.
    """
    now = now or datetime.now(tz=UTC).astimezone()
    days = days if days in RANGES else DEFAULT_RANGE
    if scope is not None and scope.is_period:
        span = None
        hourly = scope.dimension == "day"
        start, end, day_axis = period_span(scope.dimension, scope.key)
        merged = _visible(_period_records(conn, start, end, set(day_axis), hourly), hide_redacted)
        axis = _hour_axis(scope.key) if hourly else day_axis
        position_of = hour_position(day_axis[0]) if hourly else _day_position(axis)
    else:
        if span is not None:
            start, end = day_bounds(*span)
        elif days == ALL_TIME:
            start, end = all_time_bounds(db.oldest_record_ts(conn), now)
        else:
            start, end = range_bounds(days, now)
        axis = _day_axis(start, _days_between(start, end))
        # One day of one entity charts by hour, as the day's own page does: by
        # day, each of its charts is a single point.
        hourly = scope is not None and span is not None and len(axis) == 1
        merged = _visible(
            _period_records(conn, start, end, set(axis), hourly) if span is not None
            else reports.load_grouped(conn, reports.Filters(since=start, until=end)),
            hide_redacted,
        )
        if scope is not None:
            key_of = _DIMENSION_KEYS[scope.dimension]
            merged = [item for item in merged if str(key_of(item)) == scope.key]
        if hourly:
            position_of, axis = hour_position(axis[0]), _hour_axis(axis[0])
        else:
            if scope is not None:
                axis = _covered_axis(axis, merged)
            position_of = _day_position(axis)

    nok = reports.nok_context(merged)
    account_report = reports.build(merged, "account", nok)
    total_cost = account_report.total.cost
    accounts = [row.key for row in account_report.rows]
    breakdowns = {
        dimension: breakdown(merged, dimension, total_cost,
                             nok if dimension in PLANNED else None)
        for dimension in (SCOPES if scope is not None else DIMENSIONS)
    }
    # Attached after the fold rather than inside it: a plan cost is not a
    # property of any record, and breakdown() receives neither the connection the
    # timeline is read from nor which account a folded row belongs to. An
    # account page divides by its own plan; every other page divides by all of
    # them, including an account that spent nothing over the span.
    plans = _Plans(conn, {scope.key} if scope is not None
                   and scope.dimension == "account" else None)
    today = now.astimezone().date()
    planned = scope is None or scope.dimension not in SLICE_SCOPES
    for dimension in PLANNED:
        _price_rows(breakdowns[dimension], dimension, plans if planned else None, nok,
                    (start.date(), end.date()), today)

    # The By-week, By-month and By-year rows are the only way out of a day page, so a
    # day nothing was spent on has no links out without these. Seeded after the
    # plan columns above, so a stub month draws the dash rather than a whole
    # subscription charged against no spend.
    if scope is not None and scope.is_period:
        for dimension, keys in containing_periods(scope.dimension, scope.key).items():
            if dimension in breakdowns and not breakdowns[dimension]:
                breakdowns[dimension] = [_period_stub(key) for key in keys]

    slots = _account_slots(conn)
    tiles = _tiles(merged, total_cost)
    # A period page charges its whole period: the month was paid for whether or
    # not every day of it was worked, and shortening it to the days with
    # records would flatter every quiet month. Every other scope is narrowed to
    # what it covers.
    priced_from, priced_to = (
        (start, end) if scope is None or scope.is_period
        else _active_span(merged, start, end)
    )
    if scope is not None and scope.dimension == "year":
        priced_to = min(priced_to, _midnight(_billed_until(now)))
    plan_usd = plans.cost(priced_from, priced_to)
    if plan_usd is not None:
        plan_nok = plans.cost_nok(priced_from, priced_to, nok, today)
        # First in the row, though it is built last: it needs the span the page
        # covers, which is only known once the records are folded.
        tiles.insert(0, _plan_tile(
            total_cost, plan_usd,
            None if plan_nok is None else account_report.total.cost_nok - plan_nok,
            scope.dimension if scope and scope.dimension in SLICE_SCOPES else None,
            _fmt_span(pricing.months_in_span(priced_from, priced_to),
                      _days_between(priced_from, priced_to)),
        ))

    return Dashboard(
        days=days,
        start=start.strftime("%Y-%m-%d"),
        end=(end - timedelta(days=1)).strftime("%Y-%m-%d"),
        total_cost=total_cost,
        total_cost_nok=account_report.total.cost_nok,
        nok_enabled=nok.enabled,
        accounts=_account_rows(account_report, total_cost, slots),
        tiles=tiles,
        chart_days=[] if scope is not None else axis,
        series=[] if scope is not None else _chart(merged, axis, accounts, slots),
        breakdowns=breakdowns,
        machines=sorted({item.machine for item in merged}),
        scope=scope,
        chosen=span is not None,
        planned=planned,
        charts=_charts(merged, axis, position_of, slots) if scope is not None else [],
    )
