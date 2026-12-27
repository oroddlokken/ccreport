"""Which model a Vibe journal call gets when neither it nor the journal names one."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest
import vibe_history_fixture as vhf

from ccreport import vibe_history
from ccreport.sources import SourceImportWarning


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))


def models(directory: Path, previous=None) -> list[str]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        return [record.model for record in vhf.parse(directory, previous)]


def root_session(tmp_path: Path, *entries, model: str | None = "pinned", **kwargs) -> Path:
    directory = vhf.session(
        tmp_path / "unified", events=[vhf.core_completion()], active_model=model, **kwargs,
    )
    vhf.write_chunk(directory, [vhf.message_entry(), *entries])
    return directory


def child_session(tmp_path: Path, *, cwd: str | None = "/workspace/project") -> Path:
    directory = vhf.session(
        tmp_path / "unified", "child-one", events=[vhf.core_completion()],
        parent="session-one", cwd=cwd,
    )
    vhf.write_chunk(directory, [vhf.message_entry()])
    return directory


def test_session_without_a_model_change_uses_its_own_model(tmp_path):
    with pytest.warns(SourceImportWarning, match="no recorded model change"):
        assert vhf.parse(root_session(tmp_path))[0].model == "pinned"


def test_provider_name_replaces_the_alias(tmp_path):
    directory = root_session(tmp_path, model="alias")
    meta = vhf.meta(active_model="alias")
    meta["config"]["model_name"] = "provider-name"
    (directory / "meta.json").write_text(json.dumps(meta))
    assert models(directory) == ["provider-name"]
    meta["config"]["active_model"] = "another-alias"
    (directory / "meta.json").write_text(json.dumps(meta))
    assert models(directory) == ["alias"]


def test_history_that_starts_after_the_call_proves_nothing(tmp_path):
    directory = root_session(tmp_path)
    vhf.write_chunk(directory, [vhf.message_entry(vhf.START_MS + 1)])
    assert models(directory) == ["unknown"]


def test_unreadable_chunk_leaves_the_call_unknown(tmp_path):
    directory = root_session(tmp_path)
    (directory / "chunks" / "b.json").write_text("{")
    assert models(directory) == ["unknown"]


@pytest.mark.parametrize(("offset", "expected"), [(-1000, "switched"), (1000, "unknown")])
def test_switch_in_chunks_dates_the_model(tmp_path, offset, expected):
    directory = root_session(tmp_path, vhf.checkpoint_entry(
        "model_change", created_at=vhf.START_MS + offset, model="switched",
    ))
    assert models(directory) == [expected]


@pytest.mark.parametrize("kind", ["rewind", "rollback"])
def test_rewound_history_leaves_the_call_unknown(tmp_path, kind):
    directory = root_session(tmp_path, vhf.checkpoint_entry(kind, created_at=vhf.START_MS + 1))
    assert models(directory) == ["unknown"]


def test_default_following_session_is_unknown(tmp_path):
    assert models(root_session(tmp_path, model="")) == ["unknown"]


@pytest.mark.parametrize(("agent_type", "expected"), [
    (None, "pinned"), ("explore", "pinned"), ("declared", "unknown"),
])
def test_subagent_uses_the_parents_model_only_for_builtin_types(tmp_path, agent_type, expected):
    root_session(tmp_path, vhf.spawn_entry("child-one", agent_type))
    assert models(child_session(tmp_path)) == [expected]


def test_subagent_uses_the_parents_model_at_the_time_of_the_call(tmp_path):
    root_session(
        tmp_path, vhf.spawn_entry("child-one", "explore"),
        vhf.checkpoint_entry("model_change", created_at=vhf.START_MS - 10, model="switched"),
    )
    assert models(child_session(tmp_path)) == ["switched"]


def test_subagent_without_a_parent_or_spawn_entry_is_unknown(tmp_path):
    child = child_session(tmp_path)
    assert models(child) == ["unknown"]
    root_session(tmp_path)
    assert models(child) == ["unknown"]


@pytest.mark.parametrize("scope", ["user", "project"])
def test_agent_file_named_explore_leaves_the_call_unknown(tmp_path, scope):
    project = tmp_path / "project"
    agents = (tmp_path / "vibe" if scope == "user" else project / ".vibe") / "agents"
    agents.mkdir(parents=True)
    (agents / "explore.toml").write_text('active_model = "other"\n')
    root_session(tmp_path, vhf.spawn_entry("child-one", "explore"))
    assert models(child_session(tmp_path, cwd=str(project / "src"))) == ["unknown"]


def test_rotated_cached_calls_are_resolved_and_known_ones_are_kept(tmp_path):
    directory = vhf.session(tmp_path / "unified", active_model="pinned", events=[
        vhf.core_completion("old"), vhf.core_completion("known", sequence=4, model="explicit"),
    ])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SourceImportWarning)
        previous = vhf.parse(directory)
    assert sorted(record.model for record in previous) == ["explicit", "unknown"]
    (directory / "journal" / "0000000000000001.jsonl").unlink()
    vhf.write_chunk(directory, [vhf.message_entry()])
    assert sorted(models(directory, previous)) == ["explicit", "pinned"]


def test_a_parent_commit_changes_the_childs_fingerprint(tmp_path):
    parent = root_session(tmp_path)
    child_session(tmp_path)

    def stamps():
        units = vibe_history.discover_vibe_history_units(tmp_path / "unified")
        return {unit.path: (unit.mtime_ns, unit.size) for unit in units}

    before = stamps()
    (parent / "CURRENT").write_text("1")
    after = stamps()
    assert len(before) == 2
    assert all(before[path] != after[path] for path in before)
