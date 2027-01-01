"""The merged speed page: per-model latency and output rate across machines."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest
import server_fixture as sf
from fastapi.testclient import TestClient

from ccreport.server import db, reports, speed
from ccreport.server.factory import create_app
from ccreport.speed import SpeedBucket

NOW = datetime.now(tz=UTC).astimezone()
MODEL = "claude-sonnet-4-5-20250929"


@pytest.fixture(autouse=True)
def isolate_server_globals(monkeypatch):
    from ccreport import exchange

    monkeypatch.setattr(exchange, "load_rates", lambda dates, prefetch=None: {})
    speed._CACHE.clear()
    yield
    speed._CACHE.clear()


def _ts(hours_ago: float) -> float:
    return (NOW - timedelta(hours=hours_ago)).timestamp()


def _timed(mid: str, secs: float | None, output: int = 1000, **over) -> dict:
    end = _ts(2.0)
    return sf.record(
        mid=mid, dk=f"dk-{mid}", ts=end, output_tokens=output,
        req_start=None if secs is None else end - secs, req_end=None if secs is None else end,
        **over,
    )


def _push(app, client, machine: str, label: str, records: list[dict], turns=(),
          name: str | None = None) -> None:
    token = sf.mint_for(app, machine, label)
    body = sf.batch(records, path=f"/p/{name or machine}.jsonl", label=label)
    body["files"][0]["turns"] = [
        {"uuid": uuid, "ts": _ts(1.0), "model": MODEL, "duration_ms": ms,
         "account_uuid": records[0]["account_uuid"]}
        for uuid, ms in turns
    ]
    assert client.post("/v1/ingest", json=body, headers=sf.auth(token)).status_code == 200


@pytest.fixture
def app(tmp_path):
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    _push(app, client, "laptop-1", "Laptop",
          [_timed("a", 10.0), _timed("b", 20.0), _timed("shared", 30.0), _timed("old", None)],
          turns=[("t1", 40_000), ("t-shared", 60_000)])
    _push(app, client, "desk-1", "Desk",
          [_timed("c", 5.0), _timed("shared", 30.0)],
          turns=[("t-shared", 60_000)])
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


class TestBuild:
    def test_a_call_two_machines_pushed_is_timed_once(self, app):
        view = speed.build(app.state.db.connect(), 7, NOW)
        (group,) = view.groups
        assert group.total.model == MODEL
        # a, b, shared, old and c: the desk's copy of `shared` is dropped by the dedup.
        assert group.total.calls == 5
        assert group.total.requests == 4
        assert group.total.latency_mid == pytest.approx(15.0)

    def test_the_rate_is_the_median_of_the_replies_over_the_floor(self, app):
        (group,) = speed.build(app.state.db.connect(), 7, NOW).groups
        # 1000 tokens over 5, 10, 20 and 30 seconds.
        assert group.total.rate_mid == pytest.approx((100 + 50) / 2)

    def test_a_turn_copied_into_two_logs_counts_once(self, app):
        (group,) = speed.build(app.state.db.connect(), 7, NOW).groups
        assert group.total.turns == 2
        assert group.total.turn_mid == pytest.approx(50.0)

    def test_each_machine_gets_a_row_under_the_model(self, app):
        (group,) = speed.build(app.state.db.connect(), 7, NOW).groups
        assert [(row.machine, row.calls, row.requests) for row in group.machines] == [
            ("Laptop", 4, 3), ("Desk", 1, 1),
        ]

    def test_a_single_machine_draws_no_row_repeating_the_total(self):
        groups = speed.fold([(MODEL, "m1", 500, 0.0, 5.0)], [], {"m1": "Laptop"})
        assert groups[0].machines == []

    def test_two_machines_with_one_name_are_one_row(self):
        calls: list[reports.SpeedRow] = [
            (MODEL, "m1", 500, 0.0, 4.0), (MODEL, "m2", 500, 0.0, 6.0),
            (MODEL, "m3", 500, 0.0, 20.0), (MODEL, "m2", 500, None, None)]
        turns = [(MODEL, "m1", 1000), (MODEL, "m2", 3000)]
        (group,) = speed.fold(calls, turns, {"m1": "Laptop", "m2": "Laptop", "m3": "Desk"})
        assert (group.total.calls, group.total.requests, group.total.turns) == (4, 3, 2)
        assert group.total.latency_mid == pytest.approx(6.0)
        assert [(r.machine, r.calls, r.requests, r.latency_mid, r.turn_mid) for r in group.machines] == [
            ("Laptop", 3, 2, 5.0, 2.0), ("Desk", 1, 1, 20.0, None)]

    def test_the_rows_are_the_quantiles_of_every_sample(self):
        """Merging machine by machine gives what one bucket with every call gives."""
        rng = random.Random(1)
        calls: list[reports.SpeedRow] = [
            (MODEL, f"m{rng.randrange(4)}", rng.randrange(600), 0.0, rng.uniform(-1, 60))
            for _ in range(500)]
        whole = SpeedBucket()
        for _model, _machine, output, start, end in calls:
            whole.add_request(output, start, end)
        (group,) = speed.fold(calls, [], {"m0": "A", "m1": "A"})
        assert (group.total.requests, group.total.latency_mid, group.total.latency_p90,
                group.total.rate_mid) == (
            whole.requests, whole.latency_mid(), whole.latency_p90(), whole.rate_mid())

    def test_a_pseudo_model_has_no_speed(self):
        assert speed.fold([("<synthetic>", "m1", 500, 0.0, 5.0)], [], {}) == []


@pytest.fixture
def filtered(app, client):
    """The app fixture, plus a second account's file and one with a project name that was not sent."""
    _push(app, client, "laptop-1", "Laptop",
          [_timed("w", 2.0, project="work & play", account_uuid="acct-2",
                  account_label="work@example.net")],
          turns=[("t-work", 7_000)], name="work")
    _push(app, client, "laptop-1", "Laptop", [_timed("r", 4.0, project=None)],
          turns=[("t-redacted", 9_000)], name="redacted")
    return app


class TestFilters:
    @staticmethod
    def _counts(app, **filters) -> tuple[int, int]:
        groups = speed.build(app.state.db.connect(), 7, NOW, **filters).groups
        return (sum(g.total.calls for g in groups), sum(g.total.turns for g in groups))

    @pytest.mark.parametrize(("filters", "calls", "turns"), [
        ({}, 7, 4),
        ({"account": "me@example.net"}, 6, 3),
        ({"account": "acct-1"}, 6, 3),
        ({"account": "work@example.net"}, 1, 1),
        ({"project": "ccr-projA"}, 5, 2),
        ({"project": "work & play"}, 1, 1),
        ({"account": "me@example.net", "project": "work & play"}, 0, 0),
        ({"account": "nobody"}, 0, 0),
    ])
    def test_calls_and_turns_take_the_same_filter(self, filtered, filters, calls, turns):
        assert self._counts(filtered, **filters) == (calls, turns)

    def test_an_alias_is_a_name_the_filter_takes(self, filtered):
        conn = filtered.state.db.connect()
        db.set_account_alias(conn, "acct-2", "Work", 1.0)
        db.set_project_alias(conn, "laptop-1", "work & play", "Client", 1.0)
        conn.commit()
        assert self._counts(filtered, account="Work") == (1, 1)
        assert self._counts(filtered, project="Client") == (1, 1)
        assert reports.account_choices(conn) == ["me@example.net", "Work"]
        assert reports.project_choices(conn) == ["ccr-projA", "Client"]

    def test_a_turn_in_two_projects_files_counts_in_both(self, filtered, client):
        """The filter runs before the dedup, so the copy that lost it still answers."""
        _push(filtered, client, "laptop-1", "Laptop", [_timed("z", 3.0, project="resumed")],
              turns=[("t1", 40_000)], name="resumed")
        assert self._counts(filtered, project="resumed") == (1, 1)
        assert self._counts(filtered, project="ccr-projA") == (5, 2)
        assert self._counts(filtered) == (8, 4)

    def test_the_page_offers_the_names_and_selects_the_chosen_ones(self, filtered, client):
        html = client.get("/speed", params={"project": "work & play"}).text
        assert '<option value="work &amp; play" selected>' in html
        assert '<option value="work@example.net" >' in html
        assert "1 of 1 calls timed" in html
        assert 'href="/speed?days=30&amp;account=&amp;project=work+%26+play"' in html
        assert "Clear filter" in html
        assert "Clear filter" not in client.get("/speed").text

    def test_the_cache_keeps_the_filters_apart(self, filtered, client):
        assert "6 of 7 calls timed" in client.get("/speed").text
        assert "1 of 1 calls timed" in client.get("/speed?account=work@example.net").text
        assert "6 of 7 calls timed" in client.get("/speed").text

    def test_a_name_nothing_has_is_shown_as_the_filter(self, filtered, client):
        html = client.get("/speed?project=mispelled").text
        assert '<option value="mispelled" selected>' in html
        assert "in this range that matches the filter." in html


class TestPage:
    def test_the_page_lists_the_model_and_its_machines(self, client):
        html = client.get("/speed").text
        assert MODEL in html
        assert "Laptop" in html
        assert "Desk" in html
        assert "4 of 5 calls timed" in html

    def test_the_page_says_where_untimed_calls_come_from(self, client):
        assert "ccreport server push --full" in client.get("/speed").text

    def test_the_nav_marks_the_page(self, client):
        assert '<a href="/speed" aria-current="page">Speed</a>' in client.get("/speed").text

    def test_an_empty_server_says_so(self, tmp_path):
        client = TestClient(create_app(sf.config(tmp_path / "empty")))
        assert "No machine has pushed a call" in client.get("/speed").text

    def test_the_page_is_behind_the_network_gate(self, tmp_path):
        client = TestClient(create_app(sf.config(tmp_path / "gated", networks=sf.ELSEWHERE)))
        assert client.get("/speed").status_code == 403
