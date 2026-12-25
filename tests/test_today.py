"""The Today panel: what it totals, what it compares with, and what it leaves out."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
import server_fixture as sf
from fastapi.testclient import TestClient

from ccreport.server import dashboard, today
from ccreport.server.factory import create_app

NOW = datetime.now(tz=UTC).astimezone().replace(hour=15, minute=0, second=0, microsecond=0)
DAY = NOW.date().isoformat()


@pytest.fixture(autouse=True)
def isolate_server_globals(monkeypatch):
    from ccreport import exchange

    monkeypatch.setattr(exchange, "load_rates", lambda dates, prefetch=None: {})


def _rec(days_ago=0, hour=12, project: str | None = "projA", calls=1, **over):
    """One record of *calls* times 100k output tokens."""
    offset = NOW.utcoffset()
    name = f"{days_ago}-{hour}-{project}"
    return sf.record(
        mid=name, dk=name, project=project, output_tokens=100_000 * calls,
        ts=(NOW - timedelta(days=days_ago)).replace(hour=hour).timestamp(),
        utc_offset=int(offset.total_seconds()) if offset else 0, **over,
    )


def _app(tmp_path, records=(), samples=()):
    app = create_app(sf.config(tmp_path))
    resp = TestClient(app).post(
        "/v1/ingest", headers=sf.auth(sf.mint_for(app, "laptop-1", "Laptop")),
        json={**sf.batch(list(records)), "samples": list(samples)},
    )
    assert resp.status_code == 200, resp.text
    return app


def _view(app, **over):
    return today.build(app.state.db.connect(), NOW, **over)


def _sample(window="session", pct=18.0, hours=2.0, ago=5, **over):
    return sf.sample(window=window, used_pct=pct, ts=(NOW - timedelta(minutes=ago)).timestamp(),
                     resets_at=(NOW + timedelta(hours=hours)).timestamp(), **over)


def _panel(app, **kwargs):
    body = TestClient(app, **kwargs).get("/").text
    match = re.search(r'<section class="today".*?</section>', body, re.DOTALL)
    assert match, body
    return match.group(0)


class TestSpend:
    def test_the_total_is_the_one_on_the_day_page(self, tmp_path):
        app = _app(tmp_path, [_rec(), _rec(hour=9, project="projB"), _rec(1)])
        page = dashboard.build(app.state.db.connect(), 0, NOW, scope=dashboard.Scope("day", DAY))
        assert _view(app).cost == pytest.approx(page.total_cost)
        assert page.total_cost > 0

    def test_each_hour_has_its_own_spend(self, tmp_path):
        view = _view(_app(tmp_path, [_rec(hour=9), _rec(hour=12, calls=3)]))
        assert [hour for hour, cost in enumerate(view.hours) if cost] == [9, 12]
        assert sum(view.hours) == pytest.approx(view.cost)
        assert view.busiest == 12

    def test_projects_after_the_third_are_summed(self, tmp_path):
        view = _view(_app(tmp_path, [
            _rec(project=f"proj{n}", calls=n) for n in range(1, 6)]))
        assert [row["key"] for row in view.projects] == ["proj5", "proj4", "proj3"]
        assert view.other_projects == 2
        assert sum(row["cost"] for row in view.projects) + view.other_cost == pytest.approx(view.cost)

    def test_the_redacted_spend_cookie_applies(self, tmp_path):
        app = _app(tmp_path, [_rec(), _rec(hour=9, project=None, cwd=None, repo=None, sid=None)])
        assert _view(app, hide_redacted=True).cost == pytest.approx(_view(app).cost / 2, rel=0.01)


class TestAverage:
    def test_idle_days_and_today_are_not_in_it(self, tmp_path):
        """Two active days before today, so the average is half of their sum."""
        app = _app(tmp_path, [_rec(calls=50), _rec(2), _rec(5, calls=3)])
        days = {row["key"]: row["cost"] for row in
                dashboard.build(app.state.db.connect(), 30, NOW).breakdowns["day"]}
        assert _view(app).average == pytest.approx((sum(days.values()) - days[DAY]) / 2)

    def test_a_day_before_the_span_is_not_in_it(self, tmp_path):
        assert _view(_app(tmp_path, [_rec(today.AVERAGE_DAYS + 1)])).average is None

    def test_the_first_day_of_the_span_is_in_it(self, tmp_path):
        assert _view(_app(tmp_path, [_rec(today.AVERAGE_DAYS)])).average


class TestLimits:
    def test_session_and_week_only(self, tmp_path):
        view = _view(_app(tmp_path, samples=[
            _sample(), _sample("week", 14.0, 80), _sample("sonnet", 3.0, 80)]))
        assert [(limit.name, limit.used_pct) for limit in view.limits] == [
            ("Session", 18.0), ("Week", 14.0)]

    def test_two_accounts_are_named(self, tmp_path):
        view = _view(_app(tmp_path, samples=[
            _sample(), _sample(ago=6, account_uuid="acct-2", account_label="work@example.net")]))
        assert sorted(limit.name for limit in view.limits) == [
            "Session · me@example.net", "Session · work@example.net"]

    def test_a_cached_view_drops_a_limit_that_has_reset(self, tmp_path):
        view = _view(_app(tmp_path, samples=[_sample(hours=1), _sample("week", hours=80)]))
        later = (NOW + timedelta(hours=2)).timestamp()
        assert [limit.name for limit in view.limits_at(later)] == ["Week"]


class TestPanel:
    def test_it_shows_today_whatever_days_are_selected(self, tmp_path):
        app = _app(tmp_path, [_rec(), _rec(5)])
        old = (NOW - timedelta(days=5)).date().isoformat()
        body = TestClient(app).get(f"/?from={old}&to={old}").text
        assert f'href="/day/{DAY}">Details' in body
        assert f"/project/projA?days=0&from={DAY}&to={DAY}" in body.replace("&amp;", "&")

    def test_the_hour_chart_has_a_heading_and_no_line_under_it(self, tmp_path):
        panel = _panel(_app(tmp_path, [_rec()]))
        assert "<h2>Hour</h2>" in panel
        assert "Most at" not in panel

    def test_a_day_with_no_spend(self, tmp_path):
        panel = _panel(_app(tmp_path, [_rec(3)]))
        assert "$0.00" in panel
        assert "An average active day is $" in panel
        assert "<h2>Hour</h2>" not in panel
        assert "Projects" not in panel

    def test_no_limits_heading_without_samples(self, tmp_path):
        assert "Limits" not in _panel(_app(tmp_path, [_rec()]))

    def test_an_empty_server(self, tmp_path):
        assert "$0.00" in _panel(create_app(sf.config(tmp_path)))

    def test_a_push_replaces_the_cached_view(self, tmp_path):
        app = _app(tmp_path, [_rec()])
        first = today.cached_build(app.state.db, NOW)
        assert today.cached_build(app.state.db, NOW) is first
        TestClient(app).post(
            "/v1/ingest", headers=sf.auth(sf.mint_for(app, "desk-1", "Desk")),
            json=sf.batch([_rec(hour=10)], path="/p/b.jsonl", label="Desk"),
        )
        assert today.cached_build(app.state.db, NOW).cost > first.cost
