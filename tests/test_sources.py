"""Source policies stay explicit, and database sessions use ordinary cache units."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from ccreport import project_identity, scan, sources
from ccreport.aggregate import TokenCounts, UsageRecord


def test_static_tool_names_and_labels():
    assert sources.TOOL_NAMES == ("claude", "codex", "opencode", "vibe")
    assert sources.tool_label("opencode") == "OpenCode"
    assert sources.tool_label("vibe") == "Mistral Vibe"
    assert sources.tool_label("future-tool") == "future-tool"
    assert sources.is_claude("claude")
    assert not sources.is_claude("codex")
    assert not sources.is_claude("opencode")
    assert not sources.is_claude("vibe")


def test_vibe_account_uuid_is_an_explicit_optional_declaration():
    assert sources.vibe_account_uuid() is None
    project_identity.CONFIG_PATH.write_text('vibe_account_uuid = "  mistral-account  "\n')
    assert sources.vibe_account_uuid() == "mistral-account"


@pytest.mark.parametrize("value", ['""', '"   "', "123", '["mistral-account"]'])
def test_an_invalid_vibe_account_declaration_is_ignored(value, capsys):
    project_identity.CONFIG_PATH.write_text(f"vibe_account_uuid = {value}\n")
    assert sources.vibe_account_uuid() is None
    assert "vibe_account_uuid must be a non-empty string" in capsys.readouterr().err


def _write_vibe_toml(text):
    path = sources.vibe_config_path()
    path.write_text(text)
    path.chmod(0o600)
    return path


def test_vibe_toml_takes_precedence_per_setting(capsys):
    project_identity.CONFIG_PATH.write_text(
        'vibe_account_uuid = "old-account"\nvibe_dedup_key = "old-key"\n'
    )
    _write_vibe_toml('vibe_dedup_key = "new-key"\n')
    assert sources.vibe_dedup_key() == "new-key"
    assert sources.vibe_account_uuid() == "old-account"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("text", ['vibe_dedup_key = ""\n', "vibe_dedup_key = \n"])
def test_a_bad_vibe_toml_never_falls_back_to_another_key(text, capsys):
    project_identity.CONFIG_PATH.write_text('vibe_dedup_key = "old-key"\n')
    _write_vibe_toml(text)
    assert sources.vibe_dedup_key() is None
    assert "vibe.toml" in capsys.readouterr().err


def test_vibe_toml_is_beside_the_link_and_not_its_target(tmp_path):
    repo = tmp_path / "dotfiles"
    repo.mkdir()
    (repo / "ccreport.toml").write_text("")
    project_identity.CONFIG_PATH.symlink_to(repo / "ccreport.toml")
    assert sources.vibe_config_path().parent == project_identity.CONFIG_PATH.parent


def test_a_key_file_others_can_read_prints_a_warning(capsys):
    _write_vibe_toml('vibe_dedup_key = "key"\n').chmod(0o644)
    assert sources.vibe_dedup_key() == "key"
    assert "chmod 600" in capsys.readouterr().err


def test_vibe_dedup_key_is_a_separate_shared_declaration():
    assert sources.vibe_dedup_key() is None
    project_identity.CONFIG_PATH.write_text(
        'vibe_account_uuid = "mistral-account"\nvibe_dedup_key = "  shared-secret  "\n'
    )
    assert sources.vibe_account_uuid() == "mistral-account"
    assert sources.vibe_dedup_key() == "shared-secret"


@pytest.mark.parametrize("value", ['""', '"   "', "123", '["shared-secret"]'])
def test_an_invalid_vibe_dedup_key_is_ignored(value, capsys):
    project_identity.CONFIG_PATH.write_text(f"vibe_dedup_key = {value}\n")
    assert sources.vibe_dedup_key() is None
    assert "vibe_dedup_key must be a non-empty string" in capsys.readouterr().err


def _unit() -> sources.SourceUnit:
    record = UsageRecord(
        message_id="message", model="model", tokens=TokenCounts(10, 5, 0, 2),
        timestamp=datetime(2026, 10, 15, tzinfo=UTC), session_id="session", project="project",
        source="opencode", provider="provider", reported_cost_usd=0.0,
    )
    return sources.SourceUnit(Path("/__ccreport_sources__/opencode/store/session.jsonl"),
                              123456789, 900, [record])


def test_virtual_unit_refresh_uses_snapshot_fingerprint_without_stat(monkeypatch):
    unit = _unit()
    monkeypatch.setattr(scan, "_source_units", {unit.path: unit})
    saved = []
    monkeypatch.setattr(scan, "save_ccreport_files", lambda batch, *, turns=None: saved.extend(batch))
    assert not unit.path.exists()
    fresh, unreadable = scan._refresh_changed_files([unit.path], {})
    assert unreadable == set()
    assert fresh == {str(unit.path): unit.records}
    assert saved[0][:3] == (str(unit.path), unit.mtime_ns, unit.size)
    assert scan._deserialize_records(saved[0][3]) == unit.records
    saved.clear()
    fresh, unreadable = scan._refresh_changed_files(
        [unit.path], {str(unit.path): (unit.mtime_ns, unit.size)},
    )
    assert fresh == {}
    assert unreadable == set()
    assert saved == []


def test_discovery_snapshot_errors_warn_and_keep_history_out_of_refresh(monkeypatch):
    from ccreport import opencode_scan

    unit = _unit()
    monkeypatch.setattr(scan, "_PROJECT_ROOTS", ())
    monkeypatch.setattr(scan.codex_scan, "discover_codex_files", list)
    monkeypatch.setattr(opencode_scan, "discover_opencode_units", lambda: [unit])
    assert scan.discover_jsonl_files() == [unit.path]

    def unavailable():
        raise ValueError("unsupported database version")

    monkeypatch.setattr(opencode_scan, "discover_opencode_units", unavailable)
    with pytest.warns(RuntimeWarning, match="keeping cached history"):
        assert scan.discover_jsonl_files() == []
    # No empty replacement is offered: existing DB rows remain cached orphans.
    saved = []
    monkeypatch.setattr(scan, "save_ccreport_files", lambda batch, *, turns=None: saved.extend(batch))
    assert scan._refresh_changed_files([], {str(unit.path): (unit.mtime_ns, unit.size)}) == ({}, set())
    assert saved == []
