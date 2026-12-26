"""Vibe event pairing, token normalization and dedup are deterministic."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
import vibe_fixture as vf

from ccreport import vibe_scan
from ccreport.aggregate import TokenCounts
from ccreport.sources import SourceImportWarning


def parse(path: Path):
    return vibe_scan.parse_vibe_file(path, resolve=lambda cwd: ("project", None))


def test_pairs_pre_post_and_maps_token_counts(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [vf.raw_event("pre_llm", 0), vf.raw_event("post_llm", 1)])
    records = parse(path)

    assert len(records) == 1
    record = records[0]
    assert record.message_id == "session-one:2"
    assert record.dedup_key == "vibe:session-one:2"
    assert record.model == "mistral-large-4-0"
    assert record.tokens == TokenCounts(input=55, output=20, cache_create=5, cache_read=40)
    assert record.tokens.total == 120
    assert record.reasoning_output_tokens == 3
    assert record.timestamp == vf.START + timedelta(seconds=1)
    assert record.source == "vibe"
    assert record.session_id == "session-one"
    assert record.thread_id == "session-one"
    assert record.project == "project"
    assert record.cwd == "/workspace/project"
    assert record.repo is None
    assert record.account_uuid is None
    assert record.provider is None
    assert record.cost_usd is None
    assert record.reported_cost_usd is None
    assert record.req_start is None
    assert record.req_end is None
    assert record.count == 1


def test_multiple_calls_in_one_turn_keep_their_own_models(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", 0, model="model-a"),
        vf.raw_event("post_llm", 1),
        vf.raw_event("pre_llm", 2, model="model-b"),
        vf.raw_event("post_llm", 3, usage_value=vf.token_usage(input_tokens=200, output_tokens=50)),
    ])
    records = parse(path)
    assert [record.model for record in records] == ["model-a", "model-b"]
    assert [record.tokens.total for record in records] == [120, 250]
    assert [record.dedup_key for record in records] == [
        "vibe:session-one:2", "vibe:session-one:4",
    ]


@pytest.mark.parametrize("finish_reason", ["stop", "tool_call", "length", "content_filter", "other", None])
def test_supported_finish_reasons_with_usage_are_counted(tmp_path, finish_reason):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", 0),
        vf.raw_event("post_llm", 1, finish_reason=finish_reason),
    ])
    records = parse(path)
    assert len(records) == 1
    assert records[0].tokens.total == 120


def test_immediate_duplicate_post_is_counted_once_and_warns(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", 0), vf.raw_event("post_llm", 1), vf.raw_event("post_llm", 2),
    ])
    with pytest.warns(SourceImportWarning, match="duplicate post_llm") as caught:
        records = parse(path)
    assert len(records) == 1
    warning = caught[0].message
    assert isinstance(warning, SourceImportWarning)
    assert warning.source == "vibe"
    assert "counted once" in str(warning)
    assert "duplicate deliveries" in warning.summary


def test_duplicate_pre_makes_the_post_ambiguous_not_double_counted(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", 0, model="model-a"),
        vf.raw_event("pre_llm", 1, model="model-b"),
        vf.raw_event("post_llm", 2),
        vf.raw_event("post_llm", 3),
    ])
    with pytest.warns(SourceImportWarning) as caught:
        records = parse(path)
    assert len(records) == 1
    assert records[0].model == "unknown"
    detail = str(caught[0].message)
    assert "ambiguous pre_llm matches" in detail
    assert "duplicate post_llm deliveries" in detail


def test_unmatched_post_keeps_tokens_with_an_unknown_model(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [vf.raw_event("post_llm", 0)])
    with pytest.warns(SourceImportWarning, match="no pre_llm match"):
        records = parse(path)
    assert len(records) == 1
    assert records[0].model == "unknown"
    assert records[0].tokens.total == 120
    assert records[0].dedup_key == "vibe:session-one:1"


def test_pending_pre_and_null_usage_warn_without_inventing_records(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", 0),
        vf.raw_event("post_llm", 1, usage_value=None),
        vf.raw_event("pre_llm", 2),
    ])
    with pytest.warns(SourceImportWarning) as caught:
        records = parse(path)
    assert records == []
    detail = str(caught[0].message)
    assert "no reported usage" in detail
    assert "no post_llm event" in detail


def test_appending_after_a_restart_preserves_existing_call_ids(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [vf.raw_event("pre_llm", 0), vf.raw_event("post_llm", 1)])
    first = parse(path)
    with path.open("a") as stream:
        for event in (
            vf.raw_event("pre_llm", 2, turn_id="turn-two", model="model-b"),
            vf.raw_event("post_llm", 3, turn_id="turn-two"),
        ):
            stream.write(json.dumps(event, separators=(",", ":")) + "\n")
    second = parse(path)

    assert len(second) == 2
    assert second[0] == first[0]
    assert second[0].dedup_key == "vibe:session-one:2"
    assert second[1].dedup_key == "vibe:session-one:4"
    assert second[1].model == "model-b"
    assert second[1].session_id == second[0].session_id


def test_a_partial_final_line_is_ignored_until_its_newline_arrives(tmp_path):
    path = tmp_path / "session.jsonl"
    first_pre = vf.raw_event("pre_llm", 0)
    first_post = vf.raw_event("post_llm", 1)
    next_pre = vf.raw_event("pre_llm", 2, model="model-b")
    next_post = vf.raw_event("post_llm", 3)
    encoded = json.dumps(next_pre, separators=(",", ":"))
    path.write_text(
        json.dumps(first_pre) + "\n" + json.dumps(first_post) + "\n" + encoded[:25],
    )
    assert len(parse(path)) == 1

    with path.open("a") as stream:
        stream.write(encoded[25:] + "\n" + json.dumps(next_post) + "\n")
    records = parse(path)
    assert [record.model for record in records] == ["mistral-large-4-0", "model-b"]


def test_a_malformed_complete_line_raises(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps(vf.raw_event("pre_llm")) + "\n{not json}\n")
    with pytest.raises(vibe_scan.VibeReadError, match="Malformed Vibe event"):
        parse(path)


@pytest.mark.parametrize("usage", [
    vf.token_usage(total=999),
    vf.token_usage(input_tokens=10, cached=8, written=5),
    vf.token_usage(output_tokens=2, reasoning=3),
    vf.token_usage(input_tokens=-1),
    {**vf.token_usage(), "input_tokens": True},
    {"output_tokens": 20, "total_tokens": 120},
    [],
])
def test_invalid_token_counts_raise(tmp_path, usage):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [vf.raw_event("post_llm", usage_value=usage)])
    with pytest.raises(vibe_scan.VibeReadError):
        parse(path)


def test_a_boolean_version_is_not_schema_one(tmp_path):
    path = tmp_path / "session.jsonl"
    event = vf.raw_event("pre_llm")
    event["version"] = True
    vf.write_events(path, [event])
    with pytest.raises(vibe_scan.VibeReadError, match="version"):
        parse(path)


def test_an_invalid_receipt_timestamp_raises(tmp_path):
    path = tmp_path / "session.jsonl"
    event = vf.raw_event("pre_llm")
    event["received_at"] = "yesterday"
    vf.write_events(path, [event])
    with pytest.raises(vibe_scan.VibeReadError, match="received_at"):
        parse(path)


def test_subagent_sessions_do_not_invent_a_root_thread(tmp_path):
    root = tmp_path / "events"
    parent = vf.collect(root, vf.hook_payload("pre_llm", session_id="root"), 0)
    vf.collect(root, vf.hook_payload("post_llm", session_id="root"), 1)
    child = vf.collect(
        root, vf.hook_payload("pre_llm", session_id="child", parent_session_id="root"), 2,
    )
    vf.collect(root, vf.hook_payload("post_llm", session_id="child", parent_session_id="root"), 3)

    parent_record = parse(parent)[0]
    child_record = parse(child)[0]
    assert parent_record.thread_id == "root"
    assert child_record.thread_id == "child"
    assert child_record.session_id == "child"
    assert child_record.dedup_key != parent_record.dedup_key


def test_resume_fork_and_subagent_ids_select_their_own_pending_call(tmp_path):
    path = tmp_path / "session.jsonl"
    identities = [
        ("root", None, "default", "model-root"),
        ("root", "root", "default", "model-resumed"),
        ("fork", "root", "default", "model-fork"),
        ("child", "root", "child", "model-subagent"),
    ]
    events = [
        vf.raw_event(
            "pre_llm", index, session_id=session, parent_session_id=parent,
            agent_name=agent, model=model,
        )
        for index, (session, parent, agent, model) in enumerate(identities)
    ]
    events.extend(
        vf.raw_event(
            "post_llm", index + len(identities), session_id=session,
            parent_session_id=parent, agent_name=agent,
        )
        for index, (session, parent, agent, _) in reversed(list(enumerate(identities)))
    )
    vf.write_events(path, events)

    records = parse(path)
    assert [record.model for record in records] == [item[3] for item in reversed(identities)]
    assert [record.session_id for record in records] == [item[0] for item in reversed(identities)]
    assert len({record.dedup_key for record in records}) == len(identities)


def test_a_missing_cwd_uses_the_unknown_project(tmp_path):
    path = tmp_path / "session.jsonl"
    vf.write_events(path, [
        vf.raw_event("pre_llm", cwd=None), vf.raw_event("post_llm", cwd=None),
    ])
    record = parse(path)[0]
    assert record.project == "unknown"
    assert record.cwd is None
    assert record.repo is None
