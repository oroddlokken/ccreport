"""The Vibe hook collector stores minimal metadata and fails open."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
import vibe_fixture as vf

from ccreport import vibe_hook


def test_collect_projects_only_usage_metadata_and_private_modes(tmp_path):
    root = tmp_path / "events"
    sensitive = {
        "transcript_path": "/private/transcript",
        "response_text": "response secret",
        "tool_calls": [{"tool_input": {"command": "secret command"}}],
        "prompt": "prompt secret",
    }
    pre = vf.hook_payload("pre_llm", **sensitive)
    post = vf.hook_payload(
        "post_llm", **sensitive, usage_value={**vf.token_usage(), "extra": "ignored"},
    )
    first = vf.collect(root, pre, 0)
    second = vf.collect(root, post, 1)

    digest = hashlib.sha256(b"session-one").hexdigest()
    assert first == second == root / f"{digest}.jsonl"
    raw = first.read_text()
    for marker in (
        "transcript_path", "/private/transcript", "response_text", "response secret",
        "tool_calls", "secret command", "prompt secret", "ignored",
    ):
        assert marker not in raw
    events = vf.read_events(first)
    assert set(events[0]) == {
        "version", "event", "received_at", "session_id", "parent_session_id",
        "turn_id", "agent_name", "cwd", "model",
    }
    assert set(events[1]) == {
        "version", "event", "received_at", "session_id", "parent_session_id",
        "turn_id", "agent_name", "cwd", "finish_reason", "usage",
    }
    assert events[1]["usage"] == vf.token_usage()
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / ".locks").stat().st_mode & 0o777 == 0o700
    assert first.stat().st_mode & 0o777 == 0o600
    assert (root / ".locks" / f"{digest}.lock").stat().st_mode & 0o777 == 0o600


def test_sessions_have_separate_append_only_files(tmp_path):
    root = tmp_path / "events"
    first = vf.collect(root, vf.hook_payload("pre_llm"), 0)
    vf.collect(root, vf.hook_payload("post_llm"), 1)
    vf.collect(root, vf.hook_payload("pre_llm"), 2)
    vf.collect(root, vf.hook_payload("post_llm"), 3)
    other = vf.collect(root, vf.hook_payload("pre_llm", session_id="session-two"), 4)

    assert first != other
    assert [event["event"] for event in vf.read_events(first)] == [
        "pre_llm", "post_llm", "pre_llm", "post_llm",
    ]
    assert [event["event"] for event in vf.read_events(other)] == ["pre_llm"]


def test_main_writes_a_valid_payload_without_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(vf.hook_payload("pre_llm"))))
    vibe_hook.main()
    assert capsys.readouterr() == ("", "")
    files = list(vibe_hook.default_root().glob("*.jsonl"))
    assert len(files) == 1
    assert vf.read_events(files[0])[0]["model"] == "mistral-large-4-0"


def test_main_logs_expected_errors_and_still_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not json"))
    vibe_hook.main()
    assert capsys.readouterr() == ("", "")
    assert "JSONDecodeError" in (vibe_hook.default_root() / "errors.log").read_text()
    assert list(vibe_hook.default_root().glob("*.jsonl")) == []


@pytest.mark.parametrize("payload", [
    {"hook_event_name": "pre_llm", "model": "m"},
    vf.hook_payload("pre_llm", model=None),
    vf.hook_payload("pre_llm", session_id=""),
    vf.hook_payload("post_llm", usage_value=[]),
    vf.hook_payload("other"),
])
def test_invalid_payloads_do_not_append(tmp_path, payload):
    with pytest.raises(ValueError):
        vibe_hook.collect(payload, root=tmp_path)
    assert list(tmp_path.glob("*.jsonl")) == []


def test_a_non_object_payload_is_a_type_error(tmp_path):
    with pytest.raises(TypeError):
        vibe_hook.collect([], root=tmp_path)


def test_concurrent_appends_keep_every_line_complete(tmp_path):
    root = tmp_path / "events"

    def append(index: int) -> Path:
        payload = vf.hook_payload("pre_llm", turn_id=f"turn-{index}", model=f"model-{index}")
        return vf.collect(root, payload, index)

    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(append, range(60)))
    assert len(set(paths)) == 1
    events = vf.read_events(paths[0])
    assert len(events) == 60
    assert {event["turn_id"] for event in events} == {f"turn-{index}" for index in range(60)}
    assert {event["model"] for event in events} == {f"model-{index}" for index in range(60)}


def test_append_recovers_a_partial_tail_from_a_stopped_writer(tmp_path):
    root = tmp_path / "events"
    path = vf.collect(root, vf.hook_payload("pre_llm"), 0)
    with path.open("ab") as stream:
        stream.write(b'{"version":1,"event":"post')
    vf.collect(root, vf.hook_payload("post_llm"), 1)

    events = vf.read_events(path)
    assert [event["event"] for event in events] == ["pre_llm", "post_llm"]
    assert events[1]["usage"] == vf.token_usage()


def test_default_root_uses_the_existing_data_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert vibe_hook.default_root() == tmp_path / "data" / "ccreport" / "vibe-hook"


def test_a_naive_receipt_time_is_read_as_utc(tmp_path):
    path = vibe_hook.collect(
        vf.hook_payload("pre_llm"), root=tmp_path,
        received_at=datetime(2026, 12, 26, 12, 0, tzinfo=UTC).replace(tzinfo=None),
    )
    assert vf.read_events(path)[0]["received_at"].endswith("+00:00")
