"""Retained Vibe journal import keeps identity, coverage and privacy explicit."""

from __future__ import annotations

import hashlib
import json
import warnings
from datetime import timedelta
from pathlib import Path

import pytest
import vibe_fixture as vf
import vibe_history_fixture as vhf

from ccreport import scan, vibe_history, vibe_hook, vibe_scan
from ccreport.sources import SourceImportWarning


def quiet_parse(directory: Path, previous=None):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        return vhf.parse(directory, previous)


def test_core_completion_imports_once_and_projects_only_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.action_result(), vhf.core_completion(),
    ])
    with pytest.warns(SourceImportWarning, match="model unknown"):
        records = vhf.parse(directory)

    assert len(records) == 1
    record = records[0]
    assert record.message_id == "session-one:action-one"
    assert record.dedup_key == "vibe-history:session-one:action-one"
    assert record.model == "unknown"
    assert record.tokens.total == 120
    assert record.tokens.input == 55
    assert record.tokens.cache_read == 40
    assert record.tokens.cache_create == 5
    assert record.reasoning_output_tokens == 3
    assert record.timestamp == vhf.START
    assert record.source == "vibe"
    assert record.session_id == "session-one"
    assert record.thread_id == "session-one"
    assert record.project == "project"
    assert record.cwd == "/workspace/project"
    assert record.account_uuid is None
    assert record.cost_usd is None
    serialized = json.dumps(scan._serialize_records(records))
    assert "do-not-store" not in serialized


def test_action_result_without_core_timestamp_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.action_result()])
    with pytest.warns(SourceImportWarning, match="no core timestamp"):
        assert vhf.parse(directory) == []


def test_exact_replay_is_counted_once(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[])
    vhf.write_events(directory / "journal" / "0000000000000001.jsonl", [
        vhf.core_completion(), vhf.core_completion(),
    ])
    with pytest.warns(SourceImportWarning, match="counted once"):
        records = vhf.parse(directory)
    assert len(records) == 1


def test_conflicting_replay_raises_and_preserves_the_previous_result(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.core_completion()])
    previous = quiet_parse(directory)
    vhf.write_events(directory / "journal" / "0000000000000001.jsonl", [
        vhf.core_completion(),
        vhf.core_completion(usage_value=vhf.usage(input_tokens=200)),
    ])
    with pytest.raises(vibe_history.VibeHistoryReadError, match="conflicting"):
        vhf.parse(directory, previous)
    assert len(previous) == 1


def test_rotation_merges_previous_records(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion("action-one", sequence=3, timestamp_ms=vhf.START_MS),
    ])
    previous = quiet_parse(directory)
    (directory / "journal" / "0000000000000001.jsonl").unlink()
    vhf.write_events(directory / "journal" / "0000000000000002.jsonl", [
        vhf.core_completion(
            "action-two", sequence=4, timestamp_ms=vhf.START_MS + 1000,
        ),
    ])
    with pytest.warns(SourceImportWarning, match="rotated journal segments"):
        records = vhf.parse(directory, previous)
    assert [record.message_id for record in records] == [
        "session-one:action-one", "session-one:action-two",
    ]


def test_cumulative_total_mismatch_is_a_visible_coverage_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion("action-one", sequence=3, timestamp_ms=vhf.START_MS),
        vhf.core_completion("action-two", sequence=4, timestamp_ms=vhf.START_MS + 1000),
    ])
    with pytest.warns(SourceImportWarning, match="imported 240 of 120 cumulative tokens") as caught:
        records = vhf.parse(directory)
    assert len(records) == 2
    assert isinstance(caught[0].message, SourceImportWarning)
    assert "imported 240 of 120 cumulative tokens" in caught[0].message.summary


def test_model_requires_explicit_or_checkpoint_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(
        tmp_path / "unified", active_model="metadata-model",
        events=[vhf.core_completion()],
    )
    with pytest.warns(SourceImportWarning, match="model unknown"):
        assert vhf.parse(directory)[0].model == "unknown"

    vhf.write_events(directory / "journal" / "0000000000000001.jsonl", [
        vhf.model_change(created_at=vhf.START_MS - 1000, sequence=1),
        vhf.core_completion(sequence=3),
    ])
    with pytest.warns(SourceImportWarning, match="checkpoint inference"):
        assert vhf.parse(directory)[0].model == "checkpoint-model"


def test_call_before_first_model_checkpoint_remains_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion(sequence=3, timestamp_ms=vhf.START_MS),
        vhf.model_change(sequence=4, created_at=vhf.START_MS + 1000),
    ])
    with pytest.warns(SourceImportWarning, match="model unknown"):
        assert vhf.parse(directory)[0].model == "unknown"


def test_explicit_completion_model_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion(model="explicit-model"),
    ])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        assert vhf.parse(directory)[0].model == "explicit-model"


def test_append_after_restart_preserves_existing_call_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion("action-one", sequence=3, timestamp_ms=vhf.START_MS),
    ])
    previous = quiet_parse(directory)
    path = directory / "journal" / "0000000000000001.jsonl"
    with path.open("a") as stream:
        stream.write(json.dumps(vhf.core_completion(
            "action-two", sequence=4, timestamp_ms=vhf.START_MS + 1000,
        )) + "\n")
    records = quiet_parse(directory, previous)
    assert [record.message_id for record in records] == [
        "session-one:action-one", "session-one:action-two",
    ]
    assert records[0] == previous[0]


def test_resume_fork_and_subagent_identity_keeps_sessions_distinct(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "unified"
    directories = [
        vhf.session(root, "root-one", events=[vhf.core_completion()]),
        vhf.session(
            root, "resume-one", parent="root-one", root_id="root-one",
            events=[vhf.core_completion()],
        ),
        vhf.session(
            root, "fork-one", parent="root-one", root_id="root-one",
            events=[vhf.core_completion()],
        ),
        vhf.session(
            root, "child-one", parent="root-one", root_id="root-one",
            events=[vhf.core_completion()],
        ),
    ]
    records = [quiet_parse(directory)[0] for directory in directories]
    assert len({record.dedup_key for record in records}) == 4
    assert [record.session_id for record in records] == [
        "root-one", "resume-one", "fork-one", "child-one",
    ]
    assert all(record.thread_id == record.session_id for record in records)


def test_action_and_core_usage_conflict_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.action_result(usage_value=vhf.usage(input_tokens=100)),
        vhf.core_completion(usage_value=vhf.usage(input_tokens=200)),
    ])
    with pytest.raises(vibe_history.VibeHistoryReadError, match="completion copies"):
        vhf.parse(directory)


@pytest.mark.parametrize("usage_value", [
    vhf.usage(total=999),
    vhf.usage(input_tokens=10, cached=8, written=5),
    {**vhf.usage(), "input_tokens": True},
])
def test_invalid_history_token_invariants_raise(tmp_path, monkeypatch, usage_value):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(
        tmp_path / "unified", events=[vhf.core_completion(usage_value=usage_value)],
    )
    with pytest.raises(vibe_history.VibeHistoryReadError):
        vhf.parse(directory)


def test_listing_identity_and_meta_fallback_keep_sessions_distinct(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "unified"
    child = vhf.session(
        root, "child-one", parent="root-one", root_id="root-one",
        events=[vhf.core_completion()],
    )
    other = vhf.session(
        root, "child-two", parent="root-one", root_id="root-one",
        events=[vhf.core_completion()], with_listing=False, with_meta=True,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        first = vhf.parse(child)[0]
        second = vhf.parse(other)[0]
    assert first.session_id == "child-one"
    assert second.session_id == "child-two"
    assert first.dedup_key != second.dedup_key
    assert first.project == second.project == "project"
    assert first.thread_id == "child-one"
    assert second.thread_id == "child-two"


def test_missing_metadata_marks_project_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(
        tmp_path / "unified", with_listing=False, with_meta=False,
        events=[vhf.core_completion()],
    )
    with pytest.warns(SourceImportWarning, match="metadata was missing"):
        record = vhf.parse(directory)[0]
    assert record.project == "unknown"
    assert record.cwd is None


def test_hook_cutoff_leaves_new_calls_to_the_collector(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[
        vhf.core_completion("action-one", sequence=3, timestamp_ms=vhf.START_MS),
        vhf.core_completion("action-two", sequence=4, timestamp_ms=vhf.START_MS + 10_000),
    ])
    previous = quiet_parse(directory)
    cutoff = vhf.START + timedelta(seconds=5)
    vhf.collect_hook("session-one", "pre_llm", cutoff)
    vhf.collect_hook("session-one", "post_llm", cutoff + timedelta(seconds=1))
    with pytest.warns(SourceImportWarning, match="collector start"):
        records = vhf.parse(directory, previous)
    assert [record.message_id for record in records] == ["session-one:action-one"]
    hook_path = vibe_hook.default_root() / (
        hashlib.sha256(b"session-one").hexdigest() + ".jsonl"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        hook_records = vibe_scan.parse_vibe_file(hook_path, resolve=lambda cwd: ("project", None))
    assert len(hook_records) == 1
    assert len(records) + len(hook_records) == 2


def test_post_only_collector_raises_instead_of_merging(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.core_completion()])
    previous = quiet_parse(directory)
    vhf.collect_hook("session-one", "post_llm", vhf.START + timedelta(seconds=1))
    with (
        pytest.warns(SourceImportWarning, match="without pre_llm"),
        pytest.raises(vibe_history.VibeHistoryReadError, match="no pre_llm"),
    ):
        vhf.parse(directory, previous)
    assert len(previous) == 1


def test_missing_journal_retains_previous_records_with_a_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.core_completion()])
    previous = quiet_parse(directory)
    (directory / "journal" / "0000000000000001.jsonl").unlink()
    with pytest.warns(SourceImportWarning, match="journal was missing"):
        records = vhf.parse(directory, previous)
    assert [record.message_id for record in records] == ["session-one:action-one"]


def test_post_before_first_pre_is_an_unsafe_cutoff(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.core_completion()])
    previous = quiet_parse(directory)
    vhf.collect_hook("session-one", "post_llm", vhf.START + timedelta(seconds=1))
    vhf.collect_hook("session-one", "pre_llm", vhf.START + timedelta(seconds=2))
    with (
        pytest.warns(SourceImportWarning, match="without pre_llm cutoff"),
        pytest.raises(vibe_history.VibeHistoryReadError, match="no pre_llm cutoff"),
    ):
        vhf.parse(directory, previous)
    assert len(previous) == 1


def test_malformed_complete_line_raises_and_partial_tail_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    directory = vhf.session(tmp_path / "unified", events=[vhf.core_completion()])
    path = directory / "journal" / "0000000000000001.jsonl"
    path.write_text(path.read_text() + "{not json}\n")
    with pytest.raises(vibe_history.VibeHistoryReadError, match="malformed"):
        vhf.parse(directory)

    path.write_text(json.dumps(vhf.core_completion()) + "\n" + '{"type":"core_input"')
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        assert len(vhf.parse(directory)) == 1


def test_discovery_is_lazy_and_fingerprint_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "unified"
    directory = vhf.session(root, events=[vhf.core_completion()])
    units = vibe_history.discover_vibe_history_units(root)
    assert len(units) == 1
    unit = units[0]
    assert unit.records == []
    assert unit.loader is not None
    assert unit.path.is_relative_to(Path("/__ccreport_sources__/vibe-history"))
    first = (unit.mtime_ns, unit.size)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        records = unit.loader([], lambda cwd: ("project", None))
    assert len(records) == 1
    vhf.write_events(directory / "journal" / "0000000000000002.jsonl", [
        vhf.core_completion("action-two", sequence=4, timestamp_ms=vhf.START_MS + 1000),
    ])
    second = vibe_history.discover_vibe_history_units(root)[0]
    assert (second.mtime_ns, second.size) != first


def test_public_shared_readers_are_used_by_history(tmp_path):
    path = tmp_path / "events.jsonl"
    vf.write_events(path, [vf.raw_event("pre_llm")])
    assert len(vibe_scan.read_events(path)) == 1
    usage = vibe_scan.usage_from_payload(vf.token_usage())
    assert usage is not None
    tokens, reasoning = usage
    assert tokens.total == 120
    assert reasoning == 3
