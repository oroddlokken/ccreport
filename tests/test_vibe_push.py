"""Declared Vibe identity survives cache, push, redaction and merged reports."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import server_fixture as sf
import vibe_fixture as vf
from fastapi.testclient import TestClient

from ccreport import cache_db, exchange, project_identity, protocol, push, scan, vibe_hook
from ccreport.accounts import AccountTimeline
from ccreport.server import reports
from ccreport.server.factory import create_app

_ACCOUNT = "mistral-account"
_KEY = "shared-test-dedup-key"


def _declare(*, account_uuid: str | None = _ACCOUNT, dedup_key: str | None = _KEY) -> None:
    settings = []
    if account_uuid is not None:
        settings.append(f"vibe_account_uuid = {json.dumps(account_uuid)}")
    if dedup_key is not None:
        settings.append(f"vibe_dedup_key = {json.dumps(dedup_key)}")
    project_identity.CONFIG_PATH.write_text("\n".join(settings) + "\n")


def _expected_dedup(namespace: str, sid: str, call_id: str, key: str = _KEY) -> str:
    material = f"ccreport\0vibe-dedup-v1\0{namespace}\0{sid}\0{call_id}".encode()
    digest = hmac.new(key.encode(), material, hashlib.sha256).hexdigest()
    return f"vibe-hmac-v1:{namespace}:{digest}"


def _cached_record(**over):
    return {
        "mid": "session-one:2", "model": "mistral-large-2512",
        "ts": datetime(2026, 12, 26, 12, 0, 1, tzinfo=UTC).timestamp(),
        "sid": "session-one", "project": "project", "cwd": "/workspace/project",
        "repo": None, "dk": "vibe:session-one:2", "cost": None, "t": [55, 20, 5, 40],
        "source": "vibe", "account_uuid": None, "thread_id": "session-one",
        "reasoning_output_tokens": 3, **over,
    }


def test_unidentified_vibe_never_uses_the_claude_timeline():
    cache_db.record_account_event({
        "accountUuid": "claude-account", "emailAddress": "claude@example.test",
    }, now=1)
    cache_db.save_ccreport_files([("/vibe.jsonl", 1, 100, [_cached_record()])])
    timeline = AccountTimeline(cache_db.load_account_events())
    built = push.build_files(
        cache_db.get_connection(), [("/vibe.jsonl", 1, 100)], timeline, None,
    )
    assert built.files == []
    assert built.unattributed == 1
    assert built.unattributed_vibe == 1
    assert built.unkeyed_vibe == 0


def test_declared_vibe_payload_uses_the_explicit_account_and_shared_key():
    _declare()
    cache_db.save_ccreport_files([("/vibe.jsonl", 1, 100, [_cached_record()])])
    built = push.build_files(
        cache_db.get_connection(), [("/vibe.jsonl", 1, 100)], AccountTimeline([]), None,
    )
    assert built.unattributed == 0
    assert built.unkeyed_vibe == 0
    rec = built.files[0]["records"][0]
    assert rec["account_uuid"] == _ACCOUNT
    assert rec["account_label"] == "mistral-account (Mistral Vibe)"
    assert rec["source"] == "vibe"
    assert rec["thread_id"] == "session-one"
    assert rec["reasoning_output_tokens"] == 3
    assert rec["mid"] == "session-one:2"
    assert rec["dk"] == _expected_dedup("hook", "session-one", "2")
    assert "session-one" not in rec["dk"]


def test_vibe_dedup_uses_identity_instead_of_content():
    original = _payload()
    assert _payload(output_tokens=21)["dk"] == original["dk"]
    assert _payload(reasoning_output_tokens=4)["dk"] == original["dk"]
    assert _payload(input_tokens=56, cache_create=6, cache_read=41)["dk"] == original["dk"]
    assert _payload(model="mistral-5-0-flash")["dk"] == original["dk"]
    assert _payload(ts=original["ts"] + 1000)["dk"] == original["dk"]

    history = _payload(dk="vibe-history:session-one:action-one")
    assert history["dk"] == _expected_dedup("history", "session-one", "action-one")
    assert history["dk"] != original["dk"]


def test_distinct_raw_ids_with_identical_content_get_distinct_keys():
    first = _payload(dk="vibe-history:session-one:action-one")
    second = _payload(dk="vibe-history:session-one:action-two")
    assert first["dk"] != second["dk"]

    other_session = _payload(
        sid="session-two", mid="session-two:action-one", thread_id="session-two",
        dk="vibe-history:session-two:action-one",
    )
    assert other_session["dk"] != first["dk"]

    other_line = _payload(dk="vibe:session-one:3")
    assert other_line["dk"] != _payload(dk="vibe:session-one:2")["dk"]


def test_a_zero_token_vibe_record_keeps_its_identity_key():
    original = _payload()
    payload = _payload(
        input_tokens=0, output_tokens=0, cache_create=0, cache_read=0,
        reasoning_output_tokens=0,
    )
    assert payload["dk"] == original["dk"]


def test_an_account_covered_vibe_record_without_a_key_stays_local():
    _declare(dedup_key=None)
    cache_db.save_ccreport_files([("/vibe.jsonl", 1, 100, [_cached_record()])])
    built = push.build_files(
        cache_db.get_connection(), [("/vibe.jsonl", 1, 100)], AccountTimeline([]), None,
    )
    assert built.files == []
    assert built.unattributed == 0
    assert built.unattributed_vibe == 0
    assert built.unkeyed_vibe == 1
    assert built.withheld_paths == frozenset({"/vibe.jsonl"})


def test_an_empty_file_is_not_a_withheld_path():
    cache_db.save_ccreport_files([("/empty.jsonl", 1, 100, [])])
    built = push.build_files(
        cache_db.get_connection(), [("/empty.jsonl", 1, 100)], AccountTimeline([]), None,
    )
    assert built.files == []
    assert built.withheld_paths == frozenset()


def test_an_unusable_vibe_identity_is_not_replaced_with_a_content_key():
    _declare()
    cache_db.save_ccreport_files([(
        "/vibe.jsonl", 1, 100, [_cached_record(dk="vibe-content:hook:old")],
    )])
    built = push.build_files(
        cache_db.get_connection(), [("/vibe.jsonl", 1, 100)], AccountTimeline([]), None,
    )
    assert built.files == []
    assert built.unkeyed_vibe == 1


def test_malformed_wire_keys_and_ambiguous_history_ids_are_rejected():
    assert push._vibe_dedup({"dk": "vibe-hmac-v1:hook:not-a-digest"}, _KEY) is None
    assert push._vibe_dedup({
        "dk": "vibe-history:session-one:action:extra", "sid": "session-one",
    }, _KEY) is None
    assert push._vibe_dedup({"dk": 7, "sid": "session-one"}, _KEY) is None
    assert push._vibe_dedup({"sid": "session-one"}, _KEY) is None
    assert push._vibe_dedup({
        "dk": f"vibe:session-one:{'9' * 5000}", "sid": "session-one",
    }, _KEY) is None
    assert push._vibe_dedup({"dk": "vibe-history:sid:\ud800", "sid": "sid"}, _KEY) is None
    assert push._vibe_dedup({"dk": "vibe:\ud800:1", "sid": "\ud800"}, _KEY) is None
    wire = _payload()
    assert push._payload_record(wire, AccountTimeline([]), None, _ACCOUNT, _KEY) is None
    del wire["dk"]
    assert push._payload_record(wire, AccountTimeline([]), None, _ACCOUNT, _KEY) is None
    stripped = push.redact(
        {"project": "private", "source": "vibe", "sid": "s", "dk": 7}, _server(), _KEY,
    )
    assert stripped["dk"] is None


def test_a_malformed_vibe_row_withholds_only_its_file():
    _declare()
    bad_path = "/vibe/bad.jsonl"
    good_path = "/vibe/good.jsonl"
    good = _cached_record(
        mid="session-two:2", sid="session-two", thread_id="session-two",
        dk="vibe:session-two:2",
    )
    cache_db.save_ccreport_files([
        (bad_path, 1, 100, [_cached_record(dk=7)]),
        (good_path, 2, 100, [good]),
    ])
    built = push.build_files(
        cache_db.get_connection(), [(bad_path, 1, 100), (good_path, 2, 100)],
        AccountTimeline([]), None,
    )
    assert [item["path"] for item in built.files] == [good_path]
    assert built.withheld_paths == frozenset({bad_path})
    assert built.unkeyed_vibe == 1


def test_unpriced_vibe_rows_withhold_only_their_whole_file():
    _declare()
    bad_path = "/vibe/unknown.jsonl"
    good_path = "/vibe/priced.jsonl"
    bad_records = [
        _cached_record(model="unknown"),
        _cached_record(
            mid="session-one:3", dk="vibe:session-one:3", model="mistral-large-4-0",
            ts=datetime(2026, 10, 5, tzinfo=UTC).timestamp(),
        ),
        _cached_record(
            mid="session-one:4", dk="vibe:session-one:4", model="mistral-5-0-flash",
            ts=datetime(2026, 12, 16, tzinfo=UTC).timestamp(),
        ),
    ]
    cache_db.save_ccreport_files([
        (bad_path, 1, 100, bad_records),
        (good_path, 2, 100, [_cached_record(
            mid="session-two:2", sid="session-two", thread_id="session-two",
            dk="vibe:session-two:2", model="mistral-5-0-flash",
        )]),
    ])
    built = push.build_files(
        cache_db.get_connection(), [(bad_path, 1, 100), (good_path, 2, 100)],
        AccountTimeline([]), None,
    )
    assert [item["path"] for item in built.files] == [good_path]
    assert built.withheld_paths == frozenset({bad_path})
    assert built.unpriced_vibe == 3
    assert built.unpriced_vibe_models == (
        "mistral-5-0-flash", "mistral-large-4-0", "unknown",
    )
    assert built.unattributed == 0
    assert built.unkeyed_vibe == 0


def test_vibe_withholding_reports_account_then_key_then_price():
    _declare(account_uuid=None)
    path = "/vibe/reasons.jsonl"
    records = [
        _cached_record(model="unknown", account_uuid=None),
        _cached_record(
            mid="session-one:3", dk=7, model="unknown", account_uuid=_ACCOUNT,
        ),
        _cached_record(
            mid="session-one:4", dk="vibe:session-one:4",
            model="unknown", account_uuid=_ACCOUNT,
        ),
    ]
    cache_db.save_ccreport_files([(path, 1, 100, records)])
    built = push.build_files(
        cache_db.get_connection(), [(path, 1, 100)], AccountTimeline([]), None,
    )
    assert built.files == []
    assert built.unattributed_vibe == 1
    assert built.unkeyed_vibe == 1
    assert built.unpriced_vibe == 1
    assert built.unpriced_vibe_models == ("unknown",)


def test_withheld_counts_what_is_pending_without_sending(monkeypatch):
    _declare()
    monkeypatch.setattr(push, "post_batch", lambda *args: pytest.fail("sent a request"))
    path = "/vibe/unknown.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record(model="unknown")])])
    result = push.withheld(_server())
    assert result.unpriced_vibe == 1
    assert result.unpriced_vibe_models == ("unknown",)
    assert cache_db.load_push_state(_server().url) == {}


def _payload(
    *, account_uuid: str | None = _ACCOUNT, dedup_key: str | None = _KEY, **over: Any,
):
    rec = {
        "mid": "session-one:2", "model": "mistral-large-2512",
        "ts": datetime(2026, 12, 26, 12, 0, 1, tzinfo=UTC).timestamp(),
        "sid": "session-one", "project": "private", "cwd": "/private/project",
        "repo": "example/secret", "dk": "vibe:session-one:2", "cost": None,
        "input_tokens": 55, "output_tokens": 20, "cache_create": 5, "cache_read": 40,
        "cache_create_1h": 0, "fast": False, "source": "vibe", "account_uuid": None,
        "thread_id": "session-one", "reasoning_output_tokens": 3,
        "provider": None, "reported_cost_usd": None, "req_start": None, "req_end": None,
        **over,
    }
    payload = push._payload_record(rec, AccountTimeline([]), None, account_uuid, dedup_key)
    assert payload is not None
    return payload


def _server(**over):
    fields: dict[str, Any] = {
        "url": "https://example.test", "token": "fake", "label": "Laptop",
        "machine_id": "machine-one", "restricted": True, "salt": "s41t",
    }
    fields.update(over)
    return push.ServerConfig(**fields)


def test_restricted_vibe_redaction_preserves_the_keyed_identity_without_raw_ids():
    _declare()
    rec = _payload()
    raw = {**rec, "dk": "vibe:session-one:2"}
    stripped = push.redact(raw, _server())
    for key in ("project", "cwd", "repo", "sid", "thread_id", "mid"):
        assert stripped[key] is None
    assert stripped["dk"] == rec["dk"] == _expected_dedup("hook", "session-one", "2")
    assert "session-one" not in stripped["dk"]
    for server in (
        _server(machine_id="machine-two"), _server(salt="other"), _server(token="other"),
    ):
        assert push.redact(rec, server)["dk"] == stripped["dk"]
    assert stripped["source"] == "vibe"
    assert stripped["account_uuid"] == _ACCOUNT
    assert stripped["input_tokens"] == 55


def test_redaction_without_a_key_does_not_emit_a_wire_identity():
    rec = _payload()
    stripped = push.redact(rec, _server())
    assert stripped["dk"] is None
    assert stripped["sid"] is None
    assert stripped["mid"] is None


def test_opted_in_vibe_record_keeps_its_payload():
    _declare()
    rec = _payload(project="project")
    server = _server(allow=("project",))
    assert push.redact(rec, server) == rec


def test_excluded_vibe_dedup_is_stable_across_tokens_and_machines():
    _declare()
    rec = _payload()
    server = _server(restricted=False, exclude=("private",), salt="")
    stripped = push.redact(rec, server)
    assert stripped["project"] is None
    assert stripped["mid"] is None
    assert stripped["dk"] == rec["dk"]
    assert "session-one" not in stripped["dk"]
    other = push.redact(rec, _server(
        restricted=False, exclude=("private",), salt="", token="other",
        machine_id="machine-two",
    ))
    assert other["dk"] == stripped["dk"]
    assert _payload(dedup_key="a-different-shared-key")["dk"] != rec["dk"]


def test_token_rotation_moves_no_redaction_policy_digest():
    for server in (
        _server(restricted=False, allow=(), exclude=(), salt=""),
        _server(restricted=False, allow=(), exclude=("private",), salt=""),
    ):
        other = _server(
            restricted=server.restricted, allow=server.allow, exclude=server.exclude,
            salt="", token="other",
        )
        assert push.policy_hash(server) == push.policy_hash(other)


def _ingest(client, token: str, records: list[dict], path: str = "/vibe.jsonl") -> None:
    response = client.post("/v1/ingest", headers=sf.auth(token), json={
        "protocol": protocol.PROTOCOL_VERSION,
        "label": "Laptop",
        "files": [{"path": path, "mtime_ns": 1, "size": 100, "records": records}],
    })
    assert response.status_code == 200, response.text
    assert response.json()["files"][0]["status"] == "accepted", response.json()


def test_push_to_redacts_vibe_records_before_ingest(tmp_path, monkeypatch):
    _declare()
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([
        (path, 1, 100, [_cached_record(project="private")]),
    ])
    sent = []

    def fake_post(server, batch):
        sent.append(batch)
        return {
            "protocol": protocol.PROTOCOL_VERSION,
            "files": [
                {"path": item["path"], "status": "accepted", "records": len(item["records"])}
                for item in batch["files"]
            ],
            "samples": 0, "extra": 0,
        }

    monkeypatch.setattr(push, "post_batch", fake_post)
    result = push.push_to(_server(), db_path=cache_db.DB_PATH)
    assert result.records == 1
    assert result.unkeyed_vibe == 0
    item = sent[0]["files"][0]
    # The path remains the server's per-file replacement key, as for every source.
    assert item["path"] == path
    wire = item["records"][0]
    for key in ("project", "cwd", "repo", "sid", "thread_id", "mid"):
        assert wire[key] is None
    assert wire["dk"] == _expected_dedup("hook", "session-one", "2")
    assert "session-one" not in wire["dk"]

    app = create_app(sf.config(tmp_path / "server"))
    token = sf.mint_for(app, "machine-one", "Laptop")
    _ingest(TestClient(app), token, [wire], path)
    merged = reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))
    assert len(merged) == 1
    record = merged[0].record
    assert record.project.endswith("/aggregated")
    assert record.session_id == ""
    assert record.thread_id is None
    assert record.message_id == ""
    assert record.dedup_key == wire["dk"]


def test_keyless_full_push_preserves_replacement_for_the_next_key(tmp_path, monkeypatch):
    app = create_app(sf.config(tmp_path / "server"))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(
        token=token, restricted=False, machine_id="machine-one",
    )

    def post(server, batch):
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record()])])

    _declare(dedup_key="key-one")
    first = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert first.accepted == [path]
    first_rows = reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))
    assert len(first_rows) == 1
    assert first_rows[0].record.dedup_key == _expected_dedup(
        "hook", "session-one", "2", "key-one",
    )

    _declare(dedup_key=None)
    second = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert second.unkeyed_vibe == 1
    assert second.accepted == []
    assert cache_db.read_push_replacing(server.url)

    _declare(dedup_key="key-two")
    third = push.push_to(server, db_path=cache_db.DB_PATH)
    assert third.accepted == [path]
    assert third.skipped == []
    assert not cache_db.read_push_replacing(server.url)
    third_rows = reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))
    assert len(third_rows) == 1
    assert third_rows[0].record.dedup_key == _expected_dedup(
        "hook", "session-one", "2", "key-two",
    )


def test_a_full_push_withholds_a_mixed_identity_file_without_erasing_rows(tmp_path, monkeypatch):
    app = create_app(sf.config(tmp_path / "server"))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(token=token, restricted=False, machine_id="machine-one")

    def post(server, batch):
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/session-one.jsonl"
    first_record = _cached_record(account_uuid=_ACCOUNT)
    second_record = _cached_record(
        mid="session-one:3", dk="vibe:session-one:3",
        ts=first_record["ts"] + 1, account_uuid=None,
    )
    cache_db.save_ccreport_files([(path, 1, 100, [first_record, second_record])])

    _declare()
    first = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert first.accepted == [path]
    assert first.records == 2
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 2

    # The stored UUID keeps the first record eligible, but the second has no
    # account now. Neither may be offered as a partial replacement.
    _declare(account_uuid=None)
    second = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert second.accepted == []
    assert second.unattributed_vibe == 1
    assert second.unkeyed_vibe == 0
    assert path not in cache_db.load_push_state(server.url)
    assert cache_db.read_push_replacing(server.url)
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 2

    _declare()
    third = push.push_to(server, db_path=cache_db.DB_PATH)
    assert third.accepted == [path]
    assert third.records == 2
    assert third.skipped == []
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 2


@pytest.mark.parametrize("full", [False, True])
def test_an_unpriced_push_preserves_rows_and_retries_the_whole_file(
    tmp_path, monkeypatch, full,
):
    app = create_app(sf.config(tmp_path / "server"))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(token=token, restricted=False, machine_id="machine-one")

    def post(server, batch):
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/session-one.jsonl"
    first_record = _cached_record(model="mistral-5-0-flash")
    cache_db.save_ccreport_files([(path, 1, 100, [first_record])])
    _declare()

    first = push.push_to(server, full=full, db_path=cache_db.DB_PATH)
    assert first.accepted == [path]
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 1

    unknown = _cached_record(
        mid="session-one:3", dk="vibe:session-one:3",
        ts=first_record["ts"] + 1, model="unknown",
    )
    cache_db.save_ccreport_files([(path, 2, 200, [first_record, unknown])])
    second = push.push_to(server, full=full, db_path=cache_db.DB_PATH)
    assert second.accepted == []
    assert second.unpriced_vibe == 1
    assert second.unpriced_vibe_models == ("unknown",)
    if full:
        assert path not in cache_db.load_push_state(server.url)
        assert cache_db.read_push_replacing(server.url)
    else:
        assert cache_db.load_push_state(server.url)[path] == (1, 100)
        assert not cache_db.read_push_replacing(server.url)
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 1

    corrected = {**unknown, "model": "mistral-large-4-0"}
    cache_db.save_ccreport_files([(path, 3, 300, [first_record, corrected])])
    third = push.push_to(server, db_path=cache_db.DB_PATH)
    assert third.accepted == [path]
    assert third.records == 2
    assert third.skipped == []
    assert not cache_db.read_push_replacing(server.url)
    assert cache_db.load_push_state(server.url)[path] == (3, 300)
    assert len(reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))) == 2


@pytest.mark.parametrize("refusal", ["rejected", "skipped"])
def test_a_refused_replacement_is_retried_with_replace(tmp_path, monkeypatch, refusal):
    app = create_app(sf.config(tmp_path / "server"))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(token=token, restricted=False, machine_id="machine-one")
    refuse = False

    def post(server, batch):
        if refuse:
            return {
                "protocol": protocol.PROTOCOL_VERSION,
                "files": [
                    {
                        "path": item["path"], "status": refusal,
                        **({"detail": "temporary"} if refusal == "rejected" else {}),
                    }
                    for item in batch["files"]
                ],
                "samples": 0, "extra": 0,
            }
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record()])])

    _declare(dedup_key="key-one")
    first = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert first.accepted == [path]

    _declare(dedup_key="key-two")
    refuse = True
    second = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    if refusal == "rejected":
        assert second.rejected == [(path, "temporary")]
        assert second.skipped == []
    else:
        assert second.rejected == []
        assert second.skipped == [path]
    assert path not in cache_db.load_push_state(server.url)
    assert cache_db.read_push_replacing(server.url)

    refuse = False
    third = push.push_to(server, db_path=cache_db.DB_PATH)
    assert third.accepted == [path]
    assert third.skipped == []
    assert not cache_db.read_push_replacing(server.url)
    rows = reports.load(app.state.db.connect(), reports.Filters(tool="vibe"))
    assert len(rows) == 1
    assert rows[0].record.dedup_key == _expected_dedup(
        "hook", "session-one", "2", "key-two",
    )


def test_a_source_policy_skip_is_acknowledged_during_replacement(tmp_path, monkeypatch):
    app = create_app(replace(sf.config(tmp_path / "server"), sources=frozenset({"claude"})))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(token=token, restricted=False, machine_id="machine-one")
    calls = []

    def post(server, batch):
        calls.append(batch)
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record()])])
    _declare()

    first = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert first.skipped == [path]
    assert first.rejected == []
    assert calls[0]["files"][0]["replace"] is True
    assert cache_db.load_push_state(server.url)[path] == (1, 100)
    assert not cache_db.read_push_replacing(server.url)

    second = push.push_to(server, db_path=cache_db.DB_PATH)
    assert second.accepted == []
    assert second.skipped == []
    assert len(calls) == 1


def test_a_mixed_source_policy_skip_preserves_rows_until_a_full_recovery(tmp_path, monkeypatch):
    app = create_app(sf.config(tmp_path / "server"))
    client = TestClient(app)
    token = sf.mint_for(app, "machine-one", "Laptop")
    server = _server(token=token, restricted=False, machine_id="machine-one")
    calls = []

    def post(server, batch):
        calls.append(batch)
        response = client.post("/v1/ingest", headers=sf.auth(server.token), json={
            **batch, "protocol": protocol.PROTOCOL_VERSION,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(push, "post_batch", post)
    path = "/vibe/mixed.jsonl"
    claude = _cached_record(
        mid="claude-call", model="claude-sonnet-4-5-20250929", source="claude",
        sid="claude-session", thread_id=None, dk="claude-call", reasoning_output_tokens=0,
    )
    vibe = _cached_record(mid="vibe-call", dk="vibe:session-one:2")
    cache_db.record_account_event({
        "accountUuid": "claude-account", "emailAddress": "claude@example.test",
    }, now=1)
    cache_db.save_ccreport_files([(path, 1, 100, [claude, vibe])])
    _declare()

    first = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert first.accepted == [path]
    assert {rec["source"] for rec in sf.stored(app, "machine-one", path)} == {"claude", "vibe"}

    app.state.config = replace(app.state.config, sources=frozenset({"claude"}))
    second = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert second.skipped == [path]
    assert second.rejected == []
    assert cache_db.load_push_state(server.url)[path] == (1, 100)
    assert not cache_db.read_push_replacing(server.url)
    assert {rec["source"] for rec in sf.stored(app, "machine-one", path)} == {"claude", "vibe"}

    app.state.config = replace(app.state.config, sources=frozenset({"claude", "vibe"}))
    third = push.push_to(server, db_path=cache_db.DB_PATH)
    assert third.accepted == []
    assert len(calls) == 2
    fourth = push.push_to(server, full=True, db_path=cache_db.DB_PATH)
    assert fourth.accepted == [path]
    assert len(calls) == 3
    assert {rec["source"] for rec in sf.stored(app, "machine-one", path)} == {"claude", "vibe"}


def test_vibe_settings_are_snapshotted_before_redaction(monkeypatch):
    _declare()
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record(project="private")])])
    sent = []
    original_redact = push.redact

    def edit_then_redact(rec, server, vibe_dedup_key=None):
        _declare(dedup_key=None)
        return original_redact(rec, server, vibe_dedup_key)

    def fake_post(server, batch):
        sent.append(batch)
        return {
            "protocol": protocol.PROTOCOL_VERSION,
            "files": [
                {"path": item["path"], "status": "accepted", "records": len(item["records"])}
                for item in batch["files"]
            ],
            "samples": 0, "extra": 0,
        }

    monkeypatch.setattr(push, "redact", edit_then_redact)
    monkeypatch.setattr(push, "post_batch", fake_post)
    result = push.push_to(_server(), db_path=cache_db.DB_PATH)
    assert result.accepted == [path]
    assert "vibe_dedup_key" not in project_identity.CONFIG_PATH.read_text()
    wire = sent[0]["files"][0]["records"][0]
    assert wire["dk"] == _expected_dedup("hook", "session-one", "2")


def test_an_explicitly_missing_key_does_not_reread_the_config(monkeypatch):
    _declare(dedup_key=None)
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record()])])
    monkeypatch.setattr(push.sources, "vibe_dedup_key", lambda: _KEY)
    built = push.build_files(
        cache_db.get_connection(), [(path, 1, 100)], AccountTimeline([]), None,
        vibe_settings=(_ACCOUNT, None),
    )
    assert built.files == []
    assert built.unkeyed_vibe == 1

    raw = {**_payload(), "dk": "vibe:session-one:2"}
    assert push.redact(raw, _server(), None)["dk"] is None


def test_an_invalid_wire_key_after_redaction_aborts_before_transport(monkeypatch):
    _declare()
    path = "/vibe/session-one.jsonl"
    cache_db.save_ccreport_files([(path, 1, 100, [_cached_record()])])
    called = False

    def fake_post(server, batch):
        nonlocal called
        called = True
        return {"protocol": protocol.PROTOCOL_VERSION, "files": [], "samples": 0, "extra": 0}

    monkeypatch.setattr(push, "redact", lambda rec, server, key=None: {**rec, "dk": None})
    monkeypatch.setattr(push, "post_batch", fake_post)
    with pytest.raises(push.PushError, match="no valid dedup key"):
        push.push_to(_server(), db_path=cache_db.DB_PATH)
    assert not called


def test_real_hook_records_reach_merged_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(exchange, "load_rates", lambda *args, **kwargs: {})
    _declare()
    path = vf.collect(
        vibe_hook.default_root(),
        vf.hook_payload("pre_llm", model="mistral-large-2512"), 0,
    )
    vf.collect(vibe_hook.default_root(), vf.hook_payload("post_llm"), 1)
    monkeypatch.setattr(scan, "_PROJECT_ROOTS", ())
    monkeypatch.setattr(scan, "project_for_cwd", lambda cwd: ("project", None))
    assert scan.refresh_cache()
    mtime_ns, size = cache_db.load_ccreport_file_meta()[str(path)]
    built = push.build_files(
        cache_db.get_connection(), [(str(path), mtime_ns, size)], AccountTimeline([]), None,
    )
    assert built.unattributed == 0
    assert built.unkeyed_vibe == 0

    app = create_app(sf.config(tmp_path / "server"))
    token = sf.mint_for(app, "laptop", "Laptop")
    client = TestClient(app)
    response = client.post("/v1/ingest", headers=sf.auth(token), json={
        "protocol": protocol.PROTOCOL_VERSION, "label": "Laptop", "files": built.files,
    })
    assert response.status_code == 200, response.text
    assert response.json()["files"][0]["status"] == "accepted", response.json()

    conn = app.state.db.connect()
    filters = reports.Filters(tool="vibe")
    full = reports.load(conn, filters)
    grouped = reports.load_grouped(conn, filters)
    bucketed = reports.load_bucketed(
        conn, filters, origin=vf.START.timestamp() - 1, step=3600,
    )
    assert len(full) == len(grouped) == len(bucketed) == 1
    record = full[0].record
    assert record.account_uuid == _ACCOUNT
    assert record.account == "mistral-account (Mistral Vibe)"
    assert record.thread_id == "session-one"
    assert record.reasoning_output_tokens == 3
    assert record.tokens.total == 120
    assert record.cost() > 0
    assert record.dedup_key == _expected_dedup("hook", "session-one", "2")
    assert grouped[0].record.count == bucketed[0].record.count == 1

    api = client.get("/v1/report/tool", params={"tool": "vibe"})
    assert api.status_code == 200, api.text
    assert api.json()["accounts"] == ["mistral-account (Mistral Vibe)"]
    assert client.get("/v1/report/day", params={"tool": "other"}).status_code == 422
    assert reports.load_speed(conn) == []
    assert reports.load_spend(conn) == {}


def test_vibe_ingest_validates_reasoning_and_pricing(tmp_path):
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    token = sf.mint_for(app)
    invalid = sf.record(
        source="vibe", model="mistral-large-2512", output_tokens=2,
        reasoning_output_tokens=3,
    )
    response = client.post(
        "/v1/ingest", headers=sf.auth(token), json=sf.batch([invalid]),
    )
    assert response.status_code == 422

    unpriced = sf.record(source="vibe", model="unknown")
    response = client.post(
        "/v1/ingest", headers=sf.auth(token), json=sf.batch([unpriced]),
    )
    assert response.status_code == 200, response.text
    assert response.json()["files"][0]["status"] == "rejected"
    assert "No pricing" in response.json()["files"][0]["detail"]
    assert sf.stored(app, "laptop-1") == []


@pytest.mark.parametrize(("model", "expected"), [
    ("mistral-large-4-0", 1000 * 0.7e-06 + 200 * 2.1e-06 + 30000 * 0.07e-06),
    ("mistral-5-0-flash", 1000 * 0.21e-06 + 200 * 0.6e-06 + 30000 * 0.025e-06),
    ("mistral-5-flash", 1000 * 0.21e-06 + 200 * 0.6e-06 + 30000 * 0.025e-06),
])
def test_vibe_ingest_accepts_verified_mistral_prices(tmp_path, model, expected):
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    token = sf.mint_for(app)
    record = sf.record(
        source="vibe", model=model,
        ts=datetime(2026, 12, 26, tzinfo=UTC).timestamp(),
    )
    response = client.post(
        "/v1/ingest", headers=sf.auth(token), json=sf.batch([record]),
    )
    assert response.status_code == 200, response.text
    assert response.json()["files"][0]["status"] == "accepted", response.json()
    stored = sf.stored(app, "laptop-1")
    assert len(stored) == 1
    assert stored[0]["model"] == model
    assert stored[0]["cost"] == pytest.approx(expected)


def test_distinct_action_ids_survive_ingest_and_copied_calls_dedup(tmp_path):
    _declare()
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    first = _payload(
        account_uuid="shared-account", dk="vibe-history:session-one:action-one",
        mid="session-one:action-one",
    )
    second = _payload(
        account_uuid="shared-account", dk="vibe-history:session-one:action-two",
        mid="session-one:action-two",
    )
    copied = _payload(
        account_uuid="shared-account", dk="vibe-history:session-one:action-one",
        mid="session-one:action-one", input_tokens=56, output_tokens=21,
        cache_create=6, cache_read=41, reasoning_output_tokens=4,
    )
    assert first["dk"] != second["dk"]
    assert copied["dk"] == first["dk"]

    for machine, records in (("machine-one", [first, second]), ("machine-two", [copied])):
        token = sf.mint_for(app, machine, machine)
        redacted = [push.redact(rec, _server(
            restricted=False, exclude=("private",), salt="", token=token,
            machine_id=machine,
        )) for rec in records]
        _ingest(client, token, redacted, "/vibe/shared.jsonl")

    conn = app.state.db.connect()
    filters = reports.Filters(tool="vibe")
    loaded = reports.load(conn, filters)
    assert len(loaded) == 2
    assert {item.record.dedup_key for item in loaded} == {first["dk"], second["dk"]}
    assert sum(item.record.count for item in reports.load_grouped(conn, filters)) == 2


def test_hook_identity_uses_session_and_line_not_token_content():
    first = _payload(dk="vibe:session-one:2")
    copied = _payload(dk="vibe:session-one:2", output_tokens=99, reasoning_output_tokens=4)
    other_line = _payload(dk="vibe:session-one:3")
    other_session = _payload(
        sid="session-two", mid="session-two:2", thread_id="session-two",
        dk="vibe:session-two:2",
    )
    assert copied["dk"] == first["dk"]
    assert other_line["dk"] != first["dk"]
    assert other_session["dk"] != first["dk"]


def test_vibe_dedup_is_source_scoped_across_machines(tmp_path):
    _declare()
    app = create_app(sf.config(tmp_path))
    client = TestClient(app)
    payload = _payload(account_uuid="shared-account")
    for machine in ("machine-one", "machine-two"):
        token = sf.mint_for(app, machine, machine)
        vibe = push.redact(payload, _server(
            restricted=False, exclude=("private",), salt="", token=token,
            machine_id=machine,
        ))
        claude = sf.record(
            source="claude", account_uuid="shared-account", account_label="shared-account",
            dk=vibe["dk"],
        )
        for rec, path in ((vibe, "/vibe.jsonl"), (claude, "/claude.jsonl")):
            _ingest(client, token, [rec], path)

    conn = app.state.db.connect()
    loaded = reports.load(conn)
    assert sorted(item.record.source for item in loaded) == ["claude", "vibe"]
    assert sum(item.record.count for item in reports.load_grouped(conn)) == 2
