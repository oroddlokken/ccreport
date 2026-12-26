"""Vibe hook files use the shared scanner, cache and local reports."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import vibe_fixture as vf

from ccreport import cache_db, project_identity, push, scan, vibe_hook
from ccreport import ccreport as ccr
from ccreport.accounts import AccountTimeline
from ccreport.aggregate import NokCtx, TokenCounts, UsageRecord


def _record(**overrides: Any) -> UsageRecord:
    fields: dict[str, Any] = {
        "message_id": "session-one:2",
        "dedup_key": "vibe:session-one:2",
        "model": "mistral-large-4-0",
        "tokens": TokenCounts(input=55, output=20, cache_create=5, cache_read=40),
        "reasoning_output_tokens": 3,
        "timestamp": datetime(2026, 12, 26, 12, 0, 1, tzinfo=UTC),
        "source": "vibe",
        "session_id": "session-one",
        "thread_id": "session-one",
        "project": "project",
        "cwd": "/workspace/project",
        "account_uuid": None,
    }
    fields.update(overrides)
    return UsageRecord(**fields)


def test_discovery_and_refresh_use_the_vibe_parser(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    path = vf.collect(vibe_hook.default_root(), vf.hook_payload("pre_llm"), 0)
    vf.collect(vibe_hook.default_root(), vf.hook_payload("post_llm"), 1)
    monkeypatch.setattr(scan, "_PROJECT_ROOTS", ())
    monkeypatch.setattr(scan, "project_for_cwd", lambda cwd: ("project", None))
    assert scan.discover_jsonl_files() == [path]

    saved = []
    monkeypatch.setattr(scan, "save_ccreport_files", lambda batch, *, turns=None: saved.extend(batch))
    fresh, unreadable = scan._refresh_changed_files([path], {})
    assert unreadable == set()
    record = fresh[str(path)][0]
    assert record.source == "vibe"
    assert record.model == "mistral-large-4-0"
    assert record.tokens.total == 120
    assert saved[0][:3] == (str(path), path.stat().st_mtime_ns, path.stat().st_size)
    assert scan._deserialize_records(saved[0][3]) == [record]


def test_a_malformed_vibe_file_is_unreadable_and_not_saved(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    path = vibe_hook.default_root() / "bad.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{not json}\n")
    saved = []
    monkeypatch.setattr(scan, "save_ccreport_files", lambda batch, *, turns=None: saved.extend(batch))

    fresh, unreadable = scan._refresh_changed_files([path], {})
    assert fresh == {}
    assert unreadable == {str(path)}
    assert saved == []


@pytest.mark.parametrize("module_name", ["vibe_scan", "vibe_hook"])
def test_vibe_source_changes_invalidate_cached_records(tmp_path, monkeypatch, module_name):
    module = getattr(scan, module_name)
    parser = tmp_path / "parser.py"
    parser.write_text("version one")
    monkeypatch.setattr(module, "__file__", str(parser))
    scan._script_hash.cache_clear()
    try:
        first = scan._script_hash()
        parser.write_text("version two")
        scan._script_hash.cache_clear()
        assert scan._script_hash() != first
    finally:
        scan._script_hash.cache_clear()


def test_vibe_discovery_follows_the_source_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    path = vf.collect(vibe_hook.default_root(), vf.hook_payload("pre_llm"), 0)
    monkeypatch.setattr(scan, "_PROJECT_ROOTS", ())
    project_identity.CONFIG_PATH.write_text('sources = ["claude"]\n')
    assert scan.discover_jsonl_files() == []
    project_identity.CONFIG_PATH.unlink()
    assert scan.discover_jsonl_files() == [path]


def test_vibe_records_are_local_and_push_leaves_them_unattributed():
    record = _record()
    assert ccr._keep(record, **ccr._keep_filters(None, None, None, None))
    assert record.account == "Mistral Vibe – unknown account"

    cache_db.init_ccreport_meta(scan.CACHE_VERSION, "test")
    cache_db.save_ccreport_files([
        ("/vibe/session.jsonl", 1, 100, scan._serialize_records([record])),
    ])
    built = push.build_files(
        cache_db.get_connection(), [("/vibe/session.jsonl", 1, 100)],
        AccountTimeline(cache_db.load_account_events()), None,
    )
    assert built.files == []
    assert built.unattributed == 1


def test_declared_vibe_account_applies_at_read_time_and_in_rollups():
    project_identity.CONFIG_PATH.write_text(
        'vibe_account_uuid = "mistral-account"\nvibe_dedup_key = "shared-test-key"\n'
    )
    cache_db.init_ccreport_meta(scan.CACHE_VERSION, "test")
    record = _record()
    assert ccr._keep(record, **ccr._keep_filters(None, None, None, None))
    assert record.account_uuid == "mistral-account"
    assert record.account == "mistral-account (Mistral Vibe)"
    assert ccr._pre_capture_records([record], [{"ts": 9e9, "source": "capture"}]) == []

    ccr._build_rollups([record], datetime(2026, 12, 27, tzinfo=UTC).timestamp(), "fp")
    loaded = ccr._rollup_records(cache_db.load_ccreport_rollups())
    assert len(loaded) == 1
    assert loaded[0].account_uuid == "mistral-account"
    assert loaded[0].account == "mistral-account (Mistral Vibe)"


def test_declaration_covers_orphaned_cache_and_push():
    project_identity.CONFIG_PATH.write_text(
        'vibe_account_uuid = "mistral-account"\nvibe_dedup_key = "shared-test-key"\n'
    )
    cache_db.init_ccreport_meta(scan.CACHE_VERSION, "test")
    cache_db.save_ccreport_files([
        ("/purged/vibe.jsonl", 1, 100, scan._serialize_records([_record()])),
    ])

    orphaned = ccr._load_full([], set(), None, None, None, None)
    assert len(orphaned) == 1
    assert orphaned[0].account_uuid == "mistral-account"

    built = push.build_files(
        cache_db.get_connection(), [("/purged/vibe.jsonl", 1, 100)],
        AccountTimeline([]), None,
    )
    assert built.unattributed == 0
    payload = built.files[0]["records"][0]
    assert payload["account_uuid"] == "mistral-account"
    assert payload["account_label"] == "mistral-account (Mistral Vibe)"


def test_vibe_declaration_moves_the_rollup_fingerprint():
    cache_db.init_ccreport_meta(scan.CACHE_VERSION, "test")
    args = (datetime(2026, 12, 1, tzinfo=UTC), set(), [])
    assert ccr._rollup_fingerprint(*args, None) != ccr._rollup_fingerprint(
        *args, "mistral-account",
    )


@pytest.mark.parametrize("command", ["model", "tool", "daily"])
def test_cli_accepts_vibe_tool_and_excludes_claude_pull(monkeypatch, command):
    monkeypatch.setattr(ccr.sys, "argv", ["ccreport", command, "--tool", "vibe", "--all", "--json"])
    seen = {}
    record = _record()

    def load(**kwargs):
        seen.update(kwargs)
        return [record]

    monkeypatch.setattr(ccr, "load_all_records", load)
    monkeypatch.setattr(
        ccr, "_remote_records",
        lambda *args: ccr.RemoteSpend([_record(source="claude", message_id="claude")], {"other"}),
    )
    monkeypatch.setattr(ccr, "load_rates_for_records", lambda *args, **kwargs: (NokCtx(), True))
    monkeypatch.setattr(ccr, "report_json", lambda rows, **kwargs: seen.update(records=rows))
    ccr.main()
    assert seen["tool_filter"] == "vibe"
    assert seen["records"] == [record]


def test_vibe_dedup_does_not_collide_with_other_sources():
    records = [
        _record(source=source, message_id="shared", dedup_key="shared")
        for source in ("claude", "codex", "opencode", "vibe")
    ]
    filters = ccr._keep_filters(None, None, None, None)
    assert all(ccr._keep(record, **filters) for record in records)
    assert not ccr._keep(_record(message_id="shared", dedup_key="shared"), **filters)
