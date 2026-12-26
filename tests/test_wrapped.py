"""Tests for `ccreport wrapped`: the range, the numbers, the persona and the cards."""

from __future__ import annotations

import io
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta

import pytest
import report_fixture
from _narrow import present
from rich.console import Console

from ccreport import aggregate, cache_db, push, wrapped
from ccreport import ccreport as ccr
from ccreport.aggregate import TokenCounts, UsageRecord

TODAY = date(2026, 12, 20)


def _rec(
    when: datetime, *, cost: float = 1.0, project: str = "app", count: int = 1,
    model: str = "claude-opus-4-5-20260101", sid: str = "s1", output: int = 100,
    source: str = "claude",
) -> UsageRecord:
    """A record at *when*, which is local time, the zone days are bucketed in."""
    return UsageRecord(
        message_id="", model=model, tokens=TokenCounts(input=10, output=output),
        timestamp=when.astimezone(), session_id=sid, project=project,
        cost_usd=cost, count=count, source=source,
    )


def _at(month: int, day: int, hour: int = 12) -> datetime:
    return datetime(2026, month, day, hour)  # noqa: DTZ001 - local on purpose


class TestRange:
    def test_the_default_is_the_twelve_months_ending_today(self):
        assert wrapped.default_range(TODAY) == (date(2025, 12, 21), TODAY)

    def test_a_leap_day_has_a_year_before_it(self):
        day = date(2028, 2, 29)
        assert wrapped.default_range(day) == (date(2027, 3, 1), day)

    def test_a_past_year_is_whole_and_the_current_one_stops_today(self):
        assert wrapped.default_range(TODAY, year=2025) == (date(2025, 1, 1), date(2025, 12, 31))
        assert wrapped.default_range(TODAY, year=2026) == (date(2026, 1, 1), TODAY)

    def test_from_runs_to_today_and_to_reaches_back_a_year(self):
        assert wrapped.default_range(TODAY, start=date(2026, 3, 1)) == (date(2026, 3, 1), TODAY)
        assert wrapped.default_range(TODAY, end=date(2026, 6, 30)) == (
            date(2025, 7, 1), date(2026, 6, 30))

    @pytest.mark.parametrize("kwargs", [
        {"year": 2026, "start": date(2026, 1, 1)},
        {"year": 2026, "end": date(2026, 1, 1)},
        {"year": 2027},
        {"year": 0},
        {"start": date(2026, 5, 2), "end": date(2026, 5, 1)},
        {"start": date(2027, 1, 1)},
    ])
    def test_a_contradiction_is_refused(self, kwargs):
        with pytest.raises(ValueError, match=r"year|range"):
            wrapped.default_range(TODAY, **kwargs)


class TestBuild:
    def test_streak_and_break(self):
        days = [_at(1, 1), _at(1, 2), _at(1, 6), _at(1, 7), _at(1, 8), _at(1, 10)]
        stats = wrapped.build([_rec(d) for d in days])
        assert stats.active_days == 6
        assert stats.streak == wrapped.Span(date(2026, 1, 6), date(2026, 1, 8))
        assert stats.longest_break == wrapped.Span(date(2026, 1, 3), date(2026, 1, 5))
        assert (present(stats.streak).days, present(stats.longest_break).days) == (3, 3)

    def test_a_streak_crosses_the_new_year(self):
        stats = wrapped.build([
            _rec(datetime(2025, 12, 31, 12)), _rec(_at(1, 1))])  # noqa: DTZ001
        assert stats.streak == wrapped.Span(date(2025, 12, 31), date(2026, 1, 1))
        assert stats.longest_break is None

    def test_a_synthetic_only_day_is_not_active(self):
        stats = wrapped.build([_rec(_at(1, 1)), _rec(_at(1, 2), model="<synthetic>", cost=0)])
        assert stats.active_days == 1
        assert [m.name for m in stats.models] == ["opus-4-5"]

    def test_calls_add_count_and_an_archived_row_has_no_hour(self):
        stats = wrapped.build([_rec(_at(1, 1, 9)), _rec(_at(1, 1, 23), count=3)])
        assert stats.calls == 4
        assert stats.hours == {9: 1}
        assert stats.hour_coverage == 0.25
        assert stats.weekdays == {3: 4}

    def test_busiest_day_is_by_cost_and_names_its_main_project(self):
        stats = wrapped.build([
            _rec(_at(1, 1), cost=5, project="a"),
            _rec(_at(1, 2), cost=2, project="a"),
            _rec(_at(1, 2), cost=4, project="b"),
        ])
        assert stats.busiest == wrapped.BusiestDay(date(2026, 1, 2), 6, 200, "b")

    def test_hidden_projects_are_numbered_by_cost_everywhere(self):
        stats = wrapped.build(
            [_rec(_at(1, 1), cost=1, project="secret"), _rec(_at(1, 1), cost=2, project="other")],
            hide_projects=True)
        assert [p.name for p in stats.projects] == ["Project 1", "Project 2"]
        assert present(stats.busiest).project == "Project 1"

    def test_hidden_projects_fold_into_one_row_and_keep_their_spend(self):
        records = [
            _rec(_at(1, 1), cost=5, project="work-a"),
            _rec(_at(1, 1), cost=4, project="work-b"),
            _rec(_at(1, 2), cost=3, project="mine"),
        ]
        stats = wrapped.build(records, hidden=lambda p: p != "mine")
        assert [(p.name, p.cost) for p in stats.projects] == [
            (wrapped.OTHER_PROJECTS, 9), ("mine", 3)]
        assert (stats.n_projects, stats.cost) == (2, 12)
        assert present(stats.busiest).project == wrapped.OTHER_PROJECTS

    def test_the_fold_and_numbering_compose(self):
        records = [_rec(_at(1, 1), cost=5, project="work"), _rec(_at(1, 1), cost=1, project="mine")]
        stats = wrapped.build(records, hide_projects=True, hidden=lambda p: p == "work")
        assert [p.name for p in stats.projects] == ["Project 1", "Project 2"]

    def test_remote_rows_count_toward_totals_and_not_the_local_cards(self):
        remote = _rec(_at(1, 2, 3), cost=9, project="far", model=ccr.REMOTE_MODEL, sid="")
        stats = wrapped.build([_rec(_at(1, 1, 9))], [remote])
        assert (stats.cost, stats.calls, stats.active_days) == (10, 2, 2)
        assert stats.projects[0].name == "far"
        assert stats.sessions == 1
        assert [m.name for m in stats.models] == ["opus-4-5"]
        assert stats.hours == {9: 1}


    def test_models_are_ranked_over_local_and_pulled_rows(self):
        remote = [
            _rec(_at(1, 2), cost=6, model="claude-sonnet-4-5-20250929", sid=""),
            _rec(_at(1, 2), cost=1, sid=""),
        ]
        stats = wrapped.build([_rec(_at(1, 1), cost=3)], remote)
        assert [(m.name, m.cost, m.share) for m in stats.models] == [
            ("sonnet-4-5", 6, 0.6), ("opus-4-5", 4, 0.4),
        ]
        assert stats.cost == 10


def _event(ts: datetime, tier: str | None, source: str = "capture") -> dict:
    return {
        "ts": ts.timestamp(), "source": source, "account_uuid": "u1", "email": "a@b.example",
        "organization_name": None, "seat_tier": None, "user_rate_limit_tier": tier,
        "organization_rate_limit_tier": None,
    }


class TestPlanValue:
    END = datetime(2026, 9, 1, tzinfo=UTC)
    MAX = "default_claude_max_20x"

    def test_both_sides_start_where_the_plan_is_known(self):
        records = [
            _rec(datetime(2026, 6, 1, tzinfo=UTC), cost=500),
            _rec(datetime(2026, 7, 10, tzinfo=UTC), cost=1000),
        ]
        got = present(wrapped.plan_value(
            [_event(datetime(2026, 7, 1, tzinfo=UTC), self.MAX)], records, self.END))
        assert got.value == 1000
        assert got.paid == pytest.approx(400)

    def test_silence_keeps_the_plan_and_a_declared_end_stops_it(self):
        records = [_rec(datetime(2026, 7, 1, tzinfo=UTC), cost=1000)]
        opened = _event(datetime(2026, 7, 1, tzinfo=UTC), self.MAX)
        august = datetime(2026, 8, 1, tzinfo=UTC)
        silent = wrapped.plan_value([opened, _event(august, None)], records, self.END)
        ended = wrapped.plan_value([opened, _event(august, None, "backfill")], records, self.END)
        assert present(silent).paid == pytest.approx(400)
        assert present(ended).paid == pytest.approx(200)

    def test_other_tools_are_not_value_from_a_claude_plan(self):
        day = datetime(2026, 7, 1, tzinfo=UTC)
        records = [_rec(day, cost=10), _rec(day, cost=90, source="codex", model="gpt-5")]
        got = present(wrapped.plan_value([_event(day, self.MAX)], records, self.END))
        assert got.value == 10

    def test_no_known_price_is_no_card(self):
        day = datetime(2026, 7, 1, tzinfo=UTC)
        assert wrapped.plan_value([], [_rec(day)], self.END) is None
        assert wrapped.plan_value([_event(day, "mystery")], [_rec(day)], self.END) is None


def _sample(ts: datetime, pct: float, reset: datetime, window: str = "week") -> dict:
    return {"window": window, "model": None, "ts": ts.timestamp(),
            "resets_at": reset.timestamp(), "used_pct": pct}


def test_weekly_limit_counts_weeks_in_range():
    start = datetime(2026, 3, 1, tzinfo=UTC)
    end = start + timedelta(days=30)
    week1, week2 = start + timedelta(days=7), start + timedelta(days=14)
    samples = [
        _sample(start - timedelta(days=1), 100, start + timedelta(days=1)),
        _sample(start + timedelta(days=2), 40, week1),
        _sample(start + timedelta(days=3), 100, week1, "session"),
        _sample(start + timedelta(days=8), 60, week2),
        _sample(start + timedelta(days=9), 99.6, week2),
    ]
    got = present(wrapped.limit_hits("week", samples, [], start, end))
    assert (got.hit, got.seen) == (1, 2)
    assert wrapped.limit_hits("week", [], [], start, end) is None


def test_session_limit_counts_5_hour_windows_alone():
    start = datetime(2026, 3, 1, tzinfo=UTC)
    end = start + timedelta(days=30)
    first, second = start + timedelta(hours=5), start + timedelta(hours=10)
    samples = [
        _sample(start + timedelta(hours=1), 30, first, "session"),
        _sample(start + timedelta(hours=4), 100, first, "session"),
        _sample(start + timedelta(hours=6), 80, second, "session"),
        _sample(start + timedelta(hours=6), 100, start + timedelta(days=7)),
    ]
    got = present(wrapped.limit_hits("session", samples, [], start, end))
    assert (got.hit, got.seen) == (1, 2)
    assert wrapped.limit_hits("session", samples[3:], [], start, end) is None


class TestLimitPace:
    START = datetime(2026, 3, 1, tzinfo=UTC)

    def _best(self, *readings, changes=()):
        """The best pace over (window number, hours after it opened, percent) readings."""
        samples = [
            _sample(self.START + timedelta(hours=5 * n + h), pct,
                    self.START + timedelta(hours=5 * (n + 1)), "session")
            for n, h, pct in readings
        ]
        got = wrapped.limit_hits(
            "session", samples, changes, self.START, self.START + timedelta(days=30))
        return present(got).best

    def test_the_fastest_hit_counts_from_the_window_opening(self):
        # The plateau after 100% and the slower second window change nothing.
        best = present(self._best((0, 1, 20), (0, 2, 99.6), (0, 3, 100), (1, 1, 10), (1, 4, 100)))
        assert (best.pct, best.seconds) == (100, 2 * 3600)

    def test_a_hit_beats_a_faster_near_miss(self):
        best = present(self._best((0, 1, 99), (1, 4, 100)))
        assert (best.pct, best.seconds) == (100, 4 * 3600)

    def test_with_no_hit_the_fullest_window_is_the_closest(self):
        best = present(self._best((0, 1, 50), (1, 1, 10), (1, 3, 80)))
        assert (best.pct, best.seconds) == (80, 3 * 3600)

    def test_a_plan_change_restarts_the_clock(self):
        change = (self.START + timedelta(hours=2)).timestamp()
        best = present(self._best((0, 1, 60), (0, 2, 0), (0, 4, 90), changes=[change]))
        assert (best.pct, best.seconds) == (90, 2 * 3600)

    def test_an_unused_window_has_no_pace(self):
        assert self._best((0, 1, 0)) is None


def _stats(**changes) -> wrapped.Stats:
    """Numbers no persona but the default matches, with *changes* on top."""
    stats = wrapped.build([_rec(_at(1, 5)), _rec(_at(1, 6), project="b")])
    for name, value in changes.items():
        setattr(stats, name, value)
    return stats


@pytest.mark.parametrize(("changes", "name"), [
    ({}, "The Steady Producer"),
    ({"limit": wrapped.LimitHits(2, 8)}, "The Rate-Limit Regular"),
    ({"limit": wrapped.LimitHits(1, 1)}, "The Steady Producer"),
    ({"hours": {23: 35, 12: 65}}, "The Night Owl"),
    ({"hours": {6: 30, 12: 70}}, "The Early Bird"),
    ({"weekdays": {5: 40, 1: 60}}, "The Weekend Warrior"),
    ({"streak": wrapped.Span(date(2026, 1, 1), date(2026, 1, 30))}, "The Daily Driver"),
    ({"projects": [wrapped.Ranked("a", 7, 0.7)]}, "The Monogamist"),
    ({"projects": [wrapped.Ranked("a", 1, 1.0)], "n_projects": 1}, "The Steady Producer"),
    ({"projects": [wrapped.Ranked("a", 2, 0.2)], "n_projects": 20}, "The Project Hoarder"),
    # The earlier rule is used where two match.
    ({"limit": wrapped.LimitHits(4, 8), "hours": {23: 1}}, "The Rate-Limit Regular"),
])
def test_persona(changes, name):
    assert wrapped.persona(_stats(**changes)).name == name


def _push_toml(tmp_path, monkeypatch) -> None:
    """A restricted home server naming 'mine' and an open office one excluding it."""
    path = tmp_path / "push.toml"
    push.write_server(path, "https://home.example", {
        "token": "t", "restricted": True, "allow": ["mine"]})
    push.write_server(path, "https://office.example", {"token": "t", "exclude": ["mine"]})
    monkeypatch.setattr(push, "CONFIG_PATH", path)


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """Run the command over given records, and return what it printed."""
    monkeypatch.setenv("CLAUDE_CACHE_SNAPSHOT_DISABLE", "1")
    monkeypatch.setattr(cache_db, "DB_PATH", tmp_path / "cache.db")
    monkeypatch.setattr(cache_db, "_conn", None)

    def _run(records, *argv, remote=None):
        buf = io.StringIO()
        monkeypatch.setattr(ccr, "console", Console(file=buf, width=100, soft_wrap=True))
        monkeypatch.setattr(ccr, "load_all_records", lambda since, until: [
            r for r in records if since <= r.timestamp <= until])
        if remote is not None:
            monkeypatch.setattr(ccr, "_remote_records", lambda *_a: remote)
        monkeypatch.setattr(sys, "argv", ["ccreport", "wrapped", *argv])
        ccr.main()
        return buf.getvalue() + capsys.readouterr().out

    yield _run
    if cache_db._conn is not None:
        cache_db._conn.close()
        cache_db._conn = None


class TestCommand:
    def test_only_the_asked_for_year_and_all_of_its_last_day(self, run):
        records = [
            _rec(datetime(2024, 12, 31, 23, 59), cost=100),  # noqa: DTZ001
            _rec(datetime(2025, 1, 1, 0, 0), cost=20),  # noqa: DTZ001
            _rec(datetime(2025, 12, 31, 23, 59), cost=30),  # noqa: DTZ001
            _rec(datetime(2026, 1, 1, 0, 0), cost=100),  # noqa: DTZ001
        ]
        out = run(records, "--year", "2025")
        assert "1 Jan 2025 – 31 Dec 2025" in out
        assert "$50" in out
        assert "2 of 365" in out

    def test_from_and_to_include_both_days(self, run):
        records = [_rec(_at(1, d, 18), cost=10) for d in range(1, 5)]
        assert "$20" in run(records, "--from", "2026-01-02", "--to", "20260103")

    def test_no_records_is_one_line_and_no_error(self, run):
        out = run([], "--year", "2025")
        assert out.strip() == (
            "No usage records between 2025-01-01 and 2025-12-31. No slop to report.")

    def test_a_contradiction_exits_2(self, run, capsys):
        with pytest.raises(SystemExit) as e:
            run([], "--year", "2025", "--from", "20250101")
        assert e.value.code == 2
        assert "--year" in capsys.readouterr().err

    def test_cards_without_data_are_left_out(self, run):
        out = run([_rec(_at(1, 1))], "--year", "2026")
        assert "Top models" in out
        assert "Value vs plan" not in out
        assert "Weekly limit" not in out
        assert "5-hour limit" not in out
        assert "The hour covers" not in out

    def test_each_limit_card_counts_its_own_window(self, run, monkeypatch):
        at = datetime(2026, 1, 1, 12, tzinfo=UTC)
        monkeypatch.setattr(ccr, "load_rate_limit_snapshots", lambda: [
            _sample(at, 100, at + timedelta(hours=3), "session"),
            _sample(at, 40, at + timedelta(days=3)),
        ])
        out = run([_rec(_at(1, 1))], "--year", "2026")
        assert "Hit 100% in 1 of 1 5-hour windows seen here" in out
        assert "Hit 100% in 0 of 1 weekly windows seen here" in out
        assert out.index("5-hour limit") < out.index("Weekly limit")
        assert "Fastest: 100% in 2h" in out
        assert "Closest: 40% in 4d" in out

    def test_a_partial_hour_count_states_its_coverage(self, run):
        out = run([_rec(_at(1, 1)), _rec(_at(1, 1), count=3)], "--year", "2026")
        assert "covers 25% of calls" in out

    def test_hidden_names_print_nowhere(self, run):
        records = [_rec(_at(1, 1), project="secret")]
        assert "secret" in run(records, "--year", "2026")
        assert "secret" not in run(records, "--year", "2026", "--hide-projects")

    def test_as_folds_what_that_server_gets_unnamed(self, run, tmp_path, monkeypatch):
        _push_toml(tmp_path, monkeypatch)
        records = [_rec(_at(1, 1), project="work"), _rec(_at(1, 1), project="mine")]
        home = run(records, "--year", "2026", "--as", "home")
        assert "mine" in home
        assert "work" not in home
        assert wrapped.OTHER_PROJECTS in home
        office = run(records, "--year", "2026", "--as", "office")
        assert "work" in office
        assert "mine" not in office

    def test_exclude_folds_the_named_projects_and_keeps_their_spend(self, run):
        remote = ccr.RemoteSpend(
            [_rec(_at(1, 2), cost=30, project="Secret-api", model=ccr.REMOTE_MODEL, sid="")],
            {"laptop"})
        local = [_rec(_at(1, 1), cost=20, project="other-client"),
                 _rec(_at(1, 1), cost=10, project="mine")]
        out = run(local, "--year", "2026", "-A", "--exclude", "secret",
                  "--exclude", "client", remote=remote)
        assert "ecret" not in out
        assert "client" not in out
        assert "mine" in out
        assert "Top projects, of 2" in out
        assert "$60" in out
        assert "matches no project" not in out

    def test_exclude_adds_to_what_as_hides(self, run, tmp_path, monkeypatch):
        _push_toml(tmp_path, monkeypatch)
        records = [_rec(_at(1, 1), project=p) for p in ("work", "mine", "side")]
        out = run(records, "--year", "2026", "--as", "office", "--exclude", "side")
        assert "work" in out
        assert "mine" not in out
        assert "side" not in out

    def test_an_exclude_that_matches_nothing_says_so(self, run):
        out = run([_rec(_at(1, 1), project="secret")], "--year", "2026", "--exclude", "sercet")
        assert "--exclude sercet matches no project" in out

    @pytest.mark.parametrize(("needle", "says"), [
        ("example", "matches more than one"), ("nowhere", "matches none")])
    def test_as_needs_exactly_one_server(self, run, tmp_path, monkeypatch, capsys, needle, says):
        _push_toml(tmp_path, monkeypatch)
        with pytest.raises(SystemExit) as e:
            run([_rec(_at(1, 1))], "--year", "2026", "--as", needle)
        assert e.value.code == 2
        err = capsys.readouterr().err
        assert says in err
        assert "https://home.example" in err

    def test_as_without_a_push_toml_says_how_to_get_one(self, run, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(push, "CONFIG_PATH", tmp_path / "push.toml")
        with pytest.raises(SystemExit):
            run([_rec(_at(1, 1))], "--year", "2026", "--as", "home")
        assert "server connect" in capsys.readouterr().err

    def test_a_bracketed_project_name_is_printed_as_is(self, run):
        assert "[red]app" in run([_rec(_at(1, 1), project="[red]app")], "--year", "2026")

    def test_all_adds_other_machines_and_labels_what_stays_local(self, run):
        remote = ccr.RemoteSpend(
            [_rec(_at(1, 2), cost=40, model=ccr.REMOTE_MODEL, sid="")], {"laptop"})
        local = [_rec(_at(1, 1), cost=10)]
        merged = run(local, "--year", "2026", "-A", remote=remote)
        assert "$50" in merged
        assert "2 machines" in merged
        assert "Sessions (this machine)" in merged
        assert "Top models" in merged
        assert "Top models (" not in merged
        assert "$50" not in run(local, "--year", "2026", remote=remote)


    def test_all_says_when_a_pulled_row_has_no_model(self, run):
        note = "Top models leaves out spend that was pulled without its model"
        for model, said in ((ccr.REMOTE_MODEL, True), ("claude-opus-4-5-20260101", False)):
            remote = ccr.RemoteSpend([_rec(_at(1, 2), model=model, sid="")], {"laptop"})
            out = run([_rec(_at(1, 1))], "--year", "2026", "-A", remote=remote)
            assert (note in " ".join(out.split())) is said


def test_totals_match_the_other_reports():
    records = report_fixture.build_records(aggregate)
    stats = wrapped.build(records)
    total = aggregate.daily_rows(records, aggregate.NokCtx()).total
    assert stats.cost == pytest.approx(total.cost)
    assert stats.calls == total.count
    assert stats.total_tokens == total.tokens.total
    assert sum(Counter(stats.weekdays).values()) == total.count - 1  # <synthetic>
