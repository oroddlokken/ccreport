"""The retained Vibe reader uses the ordinary scan cache without eager reads."""

from __future__ import annotations

import warnings
from pathlib import Path

import vibe_history_fixture as vhf

from ccreport import cache_db, project_identity, scan, vibe_history
from ccreport import ccreport as ccr
from ccreport.sources import SourceImportWarning


def _environment(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "vibe-home"
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(scan, "_PROJECT_ROOTS", ())
    monkeypatch.setattr(scan, "project_for_cwd", lambda cwd: ("project", None))
    return home / "logs" / "session" / "unified"


def _quiet_load(**kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        return ccr.load_all_records(**kwargs)


def test_history_discovers_virtual_units_and_loads_local_records(tmp_path, monkeypatch):
    root = _environment(tmp_path, monkeypatch)
    vhf.session(root, events=[vhf.action_result(), vhf.core_completion()])
    files = scan.discover_jsonl_files()
    assert len(files) == 1
    assert files[0].is_relative_to(Path("/__ccreport_sources__/vibe-history"))
    assert not files[0].exists()

    records = _quiet_load(tool_filter="vibe")
    assert len(records) == 1
    assert records[0].message_id == "session-one:action-one"
    assert records[0].account == "Mistral Vibe – unknown account"
    assert records[0].cost_usd is None


def test_unchanged_history_is_not_reparsed(tmp_path, monkeypatch):
    root = _environment(tmp_path, monkeypatch)
    vhf.session(root, events=[vhf.core_completion()])
    original = vibe_history.parse_vibe_history
    calls = 0

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(vibe_history, "parse_vibe_history", counting)
    assert len(_quiet_load(tool_filter="vibe")) == 1
    assert len(_quiet_load(tool_filter="vibe")) == 1
    assert calls == 1


def test_rotation_merges_through_the_scan_cache(tmp_path, monkeypatch):
    root = _environment(tmp_path, monkeypatch)
    directory = vhf.session(root, events=[
        vhf.core_completion("action-one", sequence=3, timestamp_ms=vhf.START_MS),
    ])
    assert len(_quiet_load(tool_filter="vibe")) == 1
    (directory / "journal" / "0000000000000001.jsonl").unlink()
    vhf.write_events(directory / "journal" / "0000000000000002.jsonl", [
        vhf.core_completion("action-two", sequence=4, timestamp_ms=vhf.START_MS + 1000),
    ])
    records = _quiet_load(tool_filter="vibe")
    assert [record.message_id for record in records] == [
        "session-one:action-one", "session-one:action-two",
    ]


def test_malformed_history_preserves_the_cached_rows(tmp_path, monkeypatch):
    root = _environment(tmp_path, monkeypatch)
    directory = vhf.session(root, events=[vhf.core_completion()])
    assert len(_quiet_load(tool_filter="vibe")) == 1
    unit_path = scan.discover_jsonl_files()[0]
    (directory / "journal" / "0000000000000001.jsonl").write_text("{not json}\n")
    files = scan.discover_jsonl_files()
    _, unreadable = scan._refresh_changed_files(files, cache_db.load_ccreport_file_meta())
    assert unreadable == {str(unit_path)}
    cached = cache_db.load_ccreport_records_for_paths([str(unit_path)])
    assert len(cached[str(unit_path)]) == 1


def test_history_discovery_follows_the_source_switch(tmp_path, monkeypatch):
    root = _environment(tmp_path, monkeypatch)
    vhf.session(root, events=[vhf.core_completion()])
    project_identity.CONFIG_PATH.write_text('sources = ["claude"]\n')
    assert scan.discover_jsonl_files() == []
    project_identity.CONFIG_PATH.unlink()
    assert len(scan.discover_jsonl_files()) == 1
