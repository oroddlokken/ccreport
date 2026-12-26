"""The merged rate-limit window pages: what they list, and what one window shows."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
import server_fixture as sf
from fastapi.testclient import TestClient

from ccreport.server import dashboard, limits
from ccreport.server.factory import create_app

NOW = datetime.now(tz=UTC).astimezone()


@pytest.fixture(autouse=True)
def isolate_server_globals(monkeypatch):
    """Price these pages in USD alone; conftest's isolate_rate_store puts the
    store back."""
    from ccreport import exchange

    monkeypatch.setattr(exchange, "load_rates", lambda dates, prefetch=None: {})


def _ts(hours_ago: float) -> float:
    return (NOW - timedelta(hours=hours_ago)).timestamp()


RESET = (NOW + timedelta(hours=1)).replace(second=0, microsecond=0).timestamp()
"""One session window, opening four hours ago and resetting in an hour."""


def _offset() -> int:
    offset = NOW.utcoffset()
    return int(offset.total_seconds()) if offset else 0


@pytest.fixture
def app(tmp_path):
    """One window filled by two machines, over records billed to one account."""
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    for machine, label, pcts in (
        ("laptop-1", "Laptop", [(4.0, 5.0), (2.0, 40.0)]),
        ("desk-1", "Desk", [(3.0, 22.0), (1.0, 61.0)]),
    ):
        token = sf.mint_for(app, machine, label)
        client.post("/v1/ingest", headers=sf.auth(token), json={
            **sf.sample_batch([
                sf.sample(ts=_ts(ago), used_pct=pct, resets_at=RESET)
                for ago, pct in pcts
            ]),
            "label": label,
            "files": [{
                "path": f"/p/{machine}.jsonl", "mtime_ns": 1, "size": 10,
                "records": [sf.record(
                    mid=f"m{machine}", dk=f"d{machine}", ts=_ts(3.0),
                    utc_offset=_offset(),
                )],
            }],
        })
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


def _window_url(body: str) -> str:
    match = re.search(r'href="(/limits/session/[^"]+)"', body)
    assert match, body
    return match.group(1).replace("&amp;", "&")


class TestTheWindowList:
    def test_the_page_lists_the_window_under_its_type(self, client):
        body = client.get("/limits").text
        assert "Session (5h)" in body
        assert "61.0%" in body

    def test_two_machines_reporting_one_window_are_one_row(self, client):
        body = client.get("/limits").text
        assert body.count("<tbody>") == 1
        assert "Desk, Laptop" in body or "Laptop, Desk" in body

    def test_the_row_carries_a_cache_share(self, client):
        """5000 written and 30000 read of 36000 shown is 83%."""
        assert "83%" in client.get("/limits").text

    def test_the_newest_window_leads_each_table(self, app):
        """Three session windows a day apart, listed the way they are read."""
        token = sf.mint_for(app, "laptop-1", "Laptop")
        TestClient(app).post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(24 * ago + 1), used_pct=30.0, resets_at=RESET - 86_400 * ago)
            for ago in (1, 2)
        ]))
        [group] = limits.build(app.state.db.connect(), 30, NOW).groups
        resets = [row.instance.resets_at for row in group.rows]
        assert len(resets) == 3
        assert resets == sorted(resets, reverse=True)
        assert resets[0] == RESET

    def test_an_empty_server_says_why_it_is_empty(self, tmp_path):
        empty = TestClient(create_app(sf.config(tmp_path / "other")))
        body = empty.get("/limits").text
        assert "No machine has pushed" in body

    def test_the_range_toggle_narrows_the_span(self, client):
        assert client.get("/limits?days=7").status_code == 200

    def test_the_nav_marks_the_page(self, client):
        assert 'href="/limits" aria-current="page"' in client.get("/limits").text

    def test_the_list_is_behind_the_network_gate(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.get("/limits").status_code == 403


WEEK_RESET = (NOW + timedelta(hours=1)).replace(second=0, microsecond=0).timestamp()
"""One week window, resetting an hour from now, that a plan change rebased."""


@pytest.fixture
def rebased(app):
    """A week window two machines watched, whose quota was rebased part-way.

    Laptop and Desk read the same quota a few minutes out of step, so the merged
    series has a one-point dip that is interleaving and not a rebase. Desk
    stops reporting at the change, which is what the machine column has to
    notice.

    The declared timeline is what makes the fall a rebase rather than a dip: an
    account nobody typed a plan history for is never cut, however far its
    readings fall.
    """
    from ccreport import tier_timeline
    from ccreport.server import db

    conn = app.state.db.connect()
    db.set_account_tiers(conn, "acct-1", [
        tier_timeline.Entry(ts=_ts(240.0), account="acct-1",
                            organization_rate_limit_tier="default_claude_max_20x"),
        tier_timeline.Entry(ts=_ts(3.0), account="acct-1",
                            organization_rate_limit_tier="default_claude_ai"),
    ], NOW.timestamp())
    conn.commit()
    client = TestClient(app)
    for machine, label, pcts in (
        ("laptop-1", "Laptop", [(8.0, 10.0), (6.0, 13.0), (4.0, 14.0),
                                (3.0, 0.0), (1.5, 5.0)]),
        ("desk-1", "Desk", [(7.0, 11.0), (5.0, 12.0)]),
    ):
        token = sf.mint_for(app, machine, label)
        client.post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(ago), window="week", used_pct=pct, resets_at=WEEK_RESET)
            for ago, pct in pcts
        ], label=label))
    return app


class TestARebasedWindow:
    """A plan change restarts the percentage under an unchanged reset time."""

    def _week(self, app):
        groups = {g.window: g for g in limits.build(app.state.db.connect(), 30, NOW).groups}
        return groups["week"].rows

    def test_the_merged_window_is_two_rows(self, rebased):
        rows = self._week(rebased)
        assert [(r.instance.stretch, r.instance.peak) for r in rows] == [
            (1, 5.0),
            (0, 14.0),
        ]

    def test_the_interleaved_dip_is_not_a_second_rebase(self, rebased):
        """Two machines a few minutes out of step read 13 then 12 of one quota."""
        opened = next(r for r in self._week(rebased) if r.instance.stretch == 0)
        assert [s["used_pct"] for s in opened.instance.samples] == [
            10.0, 11.0, 13.0, 12.0, 14.0,
        ]

    def test_the_live_stretch_fills_from_the_rebase(self, rebased):
        live = next(r for r in self._week(rebased) if r.instance.stretch == 1)
        assert live.instance.opening_pct == 0.0
        assert live.instance.first_ts == pytest.approx(_ts(3.0))
        assert live.instance.fill_s == pytest.approx(1.5 * 3600)

    def test_the_machines_are_counted_per_stretch(self, rebased):
        """Desk stopped reporting at the change and is no part of the live row."""
        rows = {r.instance.stretch: r for r in self._week(rebased)}
        assert sorted(rows[0].machines) == ["Desk", "Laptop"]
        assert rows[1].machines == ["Laptop"]

    def test_each_stretch_is_priced_over_its_own_span(self, rebased):
        """The fixture bills one record three hours ago, inside the live stretch.

        Folded, both curves would have included it. Split, the stretch that ran
        from eight hours ago to four covers no record and prices at nothing.
        """
        rows = {r.instance.stretch: r for r in self._week(rebased)}
        assert rows[0].spend.usd == 0.0
        assert rows[1].spend.usd == pytest.approx(0.0675)

    def _undeclared(self, app, floor):
        """The fixture's readings with no plan history, falling to *floor*."""
        client = TestClient(app)
        for machine, label, pcts in (
            ("laptop-1", "Laptop", [(8.0, 10.0), (6.0, 13.0), (4.0, 14.0),
                                    (3.0, floor), (1.5, 5.0)]),
            ("desk-1", "Desk", [(7.0, 11.0), (5.0, 12.0)]),
        ):
            token = sf.mint_for(app, machine, label)
            client.post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
                sf.sample(ts=_ts(ago), window="week", used_pct=pct, resets_at=WEEK_RESET)
                for ago, pct in pcts
            ], label=label))
        return self._week(app)

    def test_a_fall_nothing_explains_is_not_cut(self, app):
        """No plan change and not to 0%: six of eight on the real corpus were this."""
        [row] = self._undeclared(app, 2.0)
        assert row.instance.peak == 14.0
        assert row.instance.rebased is False

    def test_an_early_reset_is_two_rows_and_the_tile_shows_the_live_one(self, app):
        rows = self._undeclared(app, 0.0)
        assert [(r.instance.stretch, r.instance.peak) for r in rows] == [(1, 5.0), (0, 14.0)]
        view = limits.build(app.state.db.connect(), 30, NOW)
        assert [t.used_pct for t in view.running if t.label.startswith("Week")] == [5.0]

    def test_the_list_marks_the_rebased_row(self, rebased):
        body = TestClient(rebased).get("/limits").text
        assert "&dagger;" in body or "†" in body
        assert "stretch=1" in body

    def test_each_stretch_opens_its_own_page(self, rebased):
        client = TestClient(rebased)
        opened = client.get(
            f"/limits/week/{int(WEEK_RESET)}?model=&account=me@example.net&stretch=0")
        live = client.get(
            f"/limits/week/{int(WEEK_RESET)}?model=&account=me@example.net&stretch=1")
        assert opened.status_code == 200
        assert live.status_code == 200
        assert "14.0%" in opened.text
        assert "5.0%" in live.text

    def test_a_stretch_nobody_pushed_is_a_404(self, rebased):
        resp = TestClient(rebased).get(
            f"/limits/week/{int(WEEK_RESET)}?model=&account=me@example.net&stretch=7")
        assert resp.status_code == 404

    def test_a_link_carrying_no_stretch_opens_the_one_that_opened_the_window(self, rebased):
        """Every link written before the split named the curve numbered 0."""
        body = TestClient(rebased).get(
            f"/limits/week/{int(WEEK_RESET)}?model=&account=me@example.net").text
        assert "14.0%" in body


class TestTheExtraColumn:
    """Real billed credits, the one figure that is not an API-price valuation."""

    @staticmethod
    def _push_extra(app, machine: str, label: str, readings: list[tuple[float, float]]):
        token = sf.mint_for(app, machine, label)
        TestClient(app).post("/v1/ingest", headers=sf.auth(token), json={
            "label": label, "files": [], "samples": [],
            "extra": [sf.extra(ts=ts, spent=spent) for ts, spent in readings],
        })

    def test_a_bounded_window_prints_what_it_billed(self, app, client):
        self._push_extra(app, "laptop-1", "Laptop",
                         [(_ts(5.0), 2.0), (_ts(0.5), 9.5)])
        assert "$7.50" in client.get("/limits").text

    def test_no_reading_before_the_window_reads_as_absent(self, app, client):
        """A dash, never $0.00: a billed window that reads as a free one."""
        self._push_extra(app, "laptop-1", "Laptop", [(_ts(0.5), 9.5)])
        body = client.get("/limits").text
        assert "$9.50" not in body
        assert "Extra" in body

    def test_two_machines_on_one_account_do_not_double_the_figure(self, app, client):
        """Both read the same cumulative dollars, so the answer is one machine's."""
        self._push_extra(app, "laptop-1", "Laptop",
                         [(_ts(5.0), 2.0), (_ts(3.0), 6.0), (_ts(0.5), 9.5)])
        self._push_extra(app, "desk-1", "Desk", [(_ts(5.1), 2.0), (_ts(0.6), 9.5)])
        body = client.get("/limits").text
        assert "$7.50" in body
        assert "$15.00" not in body

    def test_the_machine_that_watched_most_closely_answers(self, app):
        """A lagging second machine cannot be read as the monthly reset."""
        self._push_extra(app, "laptop-1", "Laptop",
                         [(_ts(5.0), 2.0), (_ts(3.0), 6.0), (_ts(0.5), 9.5)])
        self._push_extra(app, "desk-1", "Desk", [(_ts(5.1), 2.0), (_ts(0.6), 4.0)])
        view = limits.build(app.state.db.connect(), 30, NOW)
        [row] = view.groups[0].rows
        assert row.spend.extra_usd == pytest.approx(7.5)

    def test_the_window_page_carries_the_tile(self, app, client):
        self._push_extra(app, "laptop-1", "Laptop",
                         [(_ts(5.0), 2.0), (_ts(0.5), 9.5)])
        body = client.get(_window_url(client.get("/limits").text)).text
        assert "billed as credits while the window ran" in body

    def test_the_page_says_a_dash_is_retention_and_not_a_free_window(self, client):
        assert "Extra is the only" in client.get("/limits").text


class TestOneWindowsPage:
    def test_the_row_links_to_the_window(self, client):
        resp = client.get(_window_url(client.get("/limits").text))
        assert resp.status_code == 200
        assert "61.0%" in resp.text

    def test_the_page_draws_a_fill_curve_per_machine(self, client):
        body = client.get(_window_url(client.get("/limits").text)).text
        assert '"key": "fill"' in body
        assert '"label": "Laptop"' in body
        assert '"label": "Desk"' in body

    def test_a_bucket_nobody_sampled_is_a_gap(self, client):
        """0 would draw a quota that emptied and refilled."""
        body = client.get(_window_url(client.get("/limits").text)).text
        assert "null" in body

    def test_the_page_breaks_the_span_down_by_model(self, client):
        body = client.get(_window_url(client.get("/limits").text)).text
        assert "claude-sonnet-4-5-20250929" in body

    def test_a_window_nothing_was_pushed_for_is_a_404(self, client):
        assert client.get("/limits/session/1?account=nobody").status_code == 404

    def test_a_window_of_another_account_is_a_404(self, client):
        url = _window_url(client.get("/limits").text)
        assert client.get(url.replace("account=", "account=x")).status_code == 404

    def test_folding_to_the_axis_draws_what_the_records_drew(self, app):
        """The fold is only allowed because it is lossless for this page: the
        charts sum into these buckets and the breakdown sums the lot."""
        from ccreport import pricing, windows
        from ccreport.server import reports

        conn = app.state.db.connect()
        view = limits.build(conn, 0, NOW)
        [row] = [r for group in view.groups for r in group.rows]
        _axis, first, step = limits._axis(row.instance, NOW.timestamp())

        folded = limits._window_records(conn, row, first, step)
        started = row.instance.started_at
        per_record = reports.load(conn, reports.Filters(
            since=datetime.fromtimestamp(
                started if started is not None else row.instance.first_ts, tz=UTC),
            until=datetime.fromtimestamp(row.instance.resets_at, tz=UTC),
            account=row.account))
        family = windows.window_family(row.instance)
        if family is not None:
            per_record = [m for m in per_record
                          if pricing.model_family(m.record.model) == family]

        assert sum(m.record.count for m in folded) == len(per_record)
        assert sum(m.record.cost() for m in folded) == pytest.approx(
            sum(m.record.cost() for m in per_record))
        assert ([(r["key"], r["calls"], r["tokens"]) for r in
                 dashboard.breakdown(folded, "model", 1.0)]
                == [(r["key"], r["calls"], r["tokens"]) for r in
                    dashboard.breakdown(per_record, "model", 1.0)])


class TestTheWindowsModelTable:
    def test_output_follows_the_total_and_the_page_explains_the_total(self, client):
        body = client.get(_window_url(client.get("/limits").text)).text
        table = next(t for t in body.split("<table")[1:] if ">model</th>" in t)
        heads = [part.split("</th>")[0].split(">")[-1] for part in table.split("<th ")[1:]]
        assert heads == ["model", "Cost", "Share", "Total tokens", "Output tokens", "Calls"]
        record = sf.record()
        total = 2 * sum(record[name] for name in (
            "input_tokens", "output_tokens", "cache_create", "cache_read"))
        # Two machines pushed one record each.
        assert re.findall(r'data-int="(\d+)"', table) == [
            str(total), str(2 * record["output_tokens"]), "2"]
        assert body.count("Total tokens are input, output, cache writes and cache reads.") == 1


class TestTheMerge:
    def test_two_accounts_resetting_together_stay_apart(self, app):
        """The quota is the account's; a shared minute is not a shared window."""
        client = TestClient(app)
        token = sf.mint_for(app, "laptop-2", "Other")
        client.post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(2.0), used_pct=9.0, resets_at=RESET,
                      account_uuid="acct-2", account_label="other@example.net"),
        ]))
        view = limits.build(app.state.db.connect(), 0)
        assert sum(len(group.rows) for group in view.groups) == 2

    def test_a_placeholder_reset_is_left_out(self, app):
        client = TestClient(app)
        token = sf.mint_for(app, "laptop-3", "Third")
        client.post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(2.0), used_pct=9.0, resets_at=9_999_999_999.0),
        ]))
        view = limits.build(app.state.db.connect(), 0)
        assert all(
            row.instance.resets_at != 9_999_999_999.0
            for group in view.groups for row in group.rows
        )


class TestCachedWindows:
    """One build per range and one per window instance, until a push is stored."""

    @pytest.fixture(autouse=True)
    def empty_caches(self):
        limits._LIST_CACHE.clear()
        limits._WINDOW_CACHE.clear()
        yield
        limits._LIST_CACHE.clear()
        limits._WINDOW_CACHE.clear()

    @staticmethod
    def _push_sample(app, used_pct: float):
        token = sf.mint_for(app, "laptop-1", "Laptop")
        TestClient(app).post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(0.25), used_pct=used_pct, resets_at=RESET),
        ]))

    def test_a_second_render_of_a_range_reuses_the_first(self, app):
        first = limits.cached_build(app.state.db, 30, NOW)
        assert limits.cached_build(app.state.db, 30, NOW) is first

    def test_each_range_is_held_apart(self, app):
        week = limits.cached_build(app.state.db, 7, NOW)
        month = limits.cached_build(app.state.db, 30, NOW)
        assert week is not month
        assert limits.cached_build(app.state.db, 7, NOW) is week

    def test_an_unknown_range_shares_the_default_entry(self, app):
        assert limits.cached_build(app.state.db, 999, NOW) is limits.cached_build(
            app.state.db, dashboard.DEFAULT_RANGE, NOW,
        )

    def test_a_pushed_sample_invalidates_the_list(self, app):
        first = limits.cached_build(app.state.db, 30, NOW)
        self._push_sample(app, 88.0)
        second = limits.cached_build(app.state.db, 30, NOW)
        assert second is not first
        assert second.groups[0].rows[0].instance.peak == 88.0

    def test_a_new_day_invalidates_the_list(self, app):
        first = limits.cached_build(app.state.db, 30, NOW)
        assert limits.cached_build(app.state.db, 30, NOW + timedelta(days=1)) is not first

    def test_two_databases_do_not_share_an_entry(self, app, tmp_path):
        other = create_app(sf.config(tmp_path / "other"))
        assert limits.cached_build(other.state.db, 30, NOW).groups == []
        assert limits.cached_build(app.state.db, 30, NOW).groups != []

    def test_the_list_page_serves_the_cached_view(self, app):
        view = limits.cached_build(app.state.db, dashboard.DEFAULT_RANGE)
        TestClient(app).get("/limits")
        assert limits.cached_build(app.state.db, dashboard.DEFAULT_RANGE) is view

    def test_a_second_render_of_one_window_reuses_the_first(self, app):
        first = limits.cached_window(app.state.db, "session", RESET, None, "me@example.net", now=NOW)
        assert limits.cached_window(
            app.state.db, "session", RESET, None, "me@example.net", now=NOW,
        ) is first

    def test_a_reset_a_rounding_apart_is_the_same_page(self, app):
        """Stored jitter would otherwise build the window once per link."""
        first = limits.cached_window(app.state.db, "session", RESET, None, "me@example.net", now=NOW)
        assert limits.cached_window(
            app.state.db, "session", RESET + 20, None, "me@example.net", now=NOW,
        ) is first

    def test_a_window_nobody_pushed_stores_nothing(self, app):
        with pytest.raises(LookupError):
            limits.cached_window(app.state.db, "session", 1.0, None, "nobody", now=NOW)
        assert len(limits._WINDOW_CACHE) == 0

    def test_the_oldest_window_goes_at_the_bound(self, app, monkeypatch):
        """One entry per instance, and five session windows arrive every day."""
        token = sf.mint_for(app, "laptop-2", "Other")
        TestClient(app).post("/v1/ingest", headers=sf.auth(token), json=sf.sample_batch([
            sf.sample(ts=_ts(2.0), used_pct=9.0, resets_at=RESET,
                      account_uuid="acct-2", account_label="other@example.net"),
        ]))
        monkeypatch.setattr(limits._WINDOW_CACHE, "limit", 1)
        first = limits.cached_window(app.state.db, "session", RESET, None, "me@example.net", now=NOW)
        limits.cached_window(app.state.db, "session", RESET, None, "other@example.net", now=NOW)
        assert len(limits._WINDOW_CACHE) == 1
        assert limits.cached_window(
            app.state.db, "session", RESET, None, "me@example.net", now=NOW,
        ) is not first

    def test_the_window_page_serves_the_cached_view(self, app, client):
        view = limits.cached_window(app.state.db, "session", RESET, None, "me@example.net")
        client.get(_window_url(client.get("/limits").text))
        assert limits.cached_window(
            app.state.db, "session", RESET, None, "me@example.net",
        ) is view


class TestRunningNow:
    """The tiles above the tables: windows that have not reset."""

    def _push(self, app, *samples, machine="laptop-1"):
        TestClient(app).post("/v1/ingest", headers=sf.auth(sf.mint_for(app, machine, machine)),
                             json=sf.sample_batch(list(samples)))

    def _tiles(self, app, days=30):
        return limits.build(app.state.db.connect(), days, NOW).running

    def test_two_machines_on_one_window_are_one_tile(self, app, client):
        [tile] = self._tiles(app)
        assert (tile.used_pct, tile.resets_at) == (61.0, RESET)
        assert tile.changed_at == pytest.approx(_ts(1.0))
        assert tile.label == "Session (5h) · me@example.net"
        assert 'aria-label="Running now"' in client.get("/limits").text

    def test_a_window_that_has_reset_has_none(self, app):
        view = limits.build(app.state.db.connect(), 30, NOW)
        assert view.running_at(RESET - 1)
        assert view.running_at(RESET + 1) == []
        assert limits.build(app.state.db.connect(), 30, NOW + timedelta(hours=2)).running == []

    def test_the_page_leaves_the_section_out(self, tmp_path):
        empty = TestClient(create_app(sf.config(tmp_path / "other")))
        assert "Running now" not in empty.get("/limits").text

    def test_a_scoped_window_names_its_model(self, app):
        self._push(app, sf.sample(ts=_ts(1.5), window="scoped", model="Fable", used_pct=3.0,
                                  resets_at=RESET + 86_400))
        assert [tile.label for tile in self._tiles(app)] == [
            "Session (5h) · me@example.net", "Scoped model (7d) · Fable · me@example.net"]

    def test_a_rebased_window_shows_the_quota_in_force(self, rebased):
        rows = [row for group in limits.build(rebased.state.db.connect(), 30, NOW).groups
                for row in group.rows if row.instance.window == "week"]
        live = max(rows, key=lambda row: row.instance.stretch)
        tile = next(t for t in self._tiles(rebased) if t.label.startswith("Week"))
        assert tile.used_pct == live.instance.peak
        assert live.instance.stretch > 0


class TestTheWindowsCharts:
    def test_every_chart_runs_to_the_reset(self, app):
        """They share a cursor, so an hour has to be at one place in all of them."""
        view = limits.build_window(app.state.db.connect(), "session", RESET, None,
                                   "me@example.net", now=NOW)
        assert {chart.until for chart in view.charts} == {limits._stamp(RESET)}
        assert view.charts[0].axis[-1] < limits._stamp(RESET)


class TestThePeakBar:
    @pytest.mark.parametrize(("pct", "level", "width"), [
        (49.0, "", 49.0), (50.0, "half", 50.0), (79.0, "half", 79.0), (80.0, "full", 80.0),
        (100.4, "full", 100),
    ])
    def test_it_changes_colour_and_stops_at_the_track(self, tmp_path, pct, level, width):
        app = create_app(sf.config(tmp_path))
        client = TestClient(app)
        client.post("/v1/ingest", headers=sf.auth(sf.mint_for(app, "l", "L")), json=sf.sample_batch([
            sf.sample(ts=_ts(2.0), used_pct=1.0, resets_at=RESET),
            sf.sample(ts=_ts(1.0), used_pct=pct, resets_at=RESET)]))
        body = client.get("/limits").text
        assert f'data-int="{pct}"' in body
        assert f'<span class="meter {level}"><span style="width: {width}%">' in body
