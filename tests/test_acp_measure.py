"""Unit tests for ``tests/acp_measure.py`` on synthetic event streams.

No subprocess, no clock, no sleeping: the summaries the later issues compare against must be a
deterministic function of the log, so a broken aggregation shows up here as an exact number.
"""

from __future__ import annotations

import pytest

from tests.acp_measure import percentile, render, summarize


def event(kind: str, t: float, pid: int = 1, **fields) -> dict:
    return {"kind": kind, "t": t, "pid": pid, **fields}


def process_log(pid: int = 1, base: float = 100.0) -> list[dict]:
    """One stateless turn: spawn, initialize, session/new, two thoughts, three chunks, result."""
    return [
        event("process", base, pid, argv=["acp"], model="claude-opus-medium"),
        event("rpc_in", base + 0.010, pid, rid=1, method="initialize", bytes=80),
        event("rpc_out", base + 0.012, pid, rid=1, method="initialize", bytes=70),
        event("rpc_in", base + 0.020, pid, rid=2, method="session/new", bytes=60),
        event("rpc_out", base + 0.030, pid, rid=2, method="session/new", bytes=200, sessionId="s-1"),
        event("rpc_in", base + 0.040, pid, rid=3, method="session/prompt", bytes=300, sessionId="s-1"),
        event("notify", base + 0.060, pid, sessionId="s-1", sessionUpdate="agent_thought_chunk", bytes=90),
        event("notify", base + 0.070, pid, sessionId="s-1", sessionUpdate="agent_thought_chunk", bytes=90),
        event("notify", base + 0.080, pid, sessionId="s-1", sessionUpdate="agent_message_chunk", bytes=90),
        event("notify", base + 0.090, pid, sessionId="s-1", sessionUpdate="agent_message_chunk", bytes=90),
        event("rpc_out", base + 0.100, pid, rid=3, method="session/prompt", bytes=40, sessionId="s-1"),
        event("exit", base + 0.110, pid, reason="stdin_closed"),
    ]


def test_percentile_interpolates_between_samples():
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert percentile(values, 0.0) == 1.0
    assert percentile(values, 0.5) == 3.0
    assert percentile(values, 0.95) == pytest.approx(4.8)
    assert percentile(values, 1.0) == 5.0


def test_percentile_handles_no_and_single_samples():
    assert percentile([], 0.5) is None
    assert percentile([7.5], 0.95) == 7.5


def test_summarize_counts_every_frame_of_one_stateless_turn():
    summary = summarize(process_log())
    assert summary["counts"] == {
        "spawn": 1, "initialize": 1, "session/new": 1, "session/set_config_option": 0,
        "session/prompt": 1, "message_chunks": 2, "thought_chunks": 2, "cancelled": 0,
    }
    assert summary["sessions"] == ["s-1"]
    assert summary["bytes"]["in"] == 80 + 60 + 300
    assert summary["bytes"]["out"] == 70 + 200 + 90 + 90 + 90 + 90 + 40


def test_summarize_measures_each_interval_from_its_own_start():
    row = summarize(process_log())["requests"][0]
    assert row["spawn_to_initialize"] == pytest.approx(10.0)
    assert row["initialize_to_session_new"] == pytest.approx(8.0)
    assert row["session_new_to_prompt"] == pytest.approx(10.0)
    assert row["prompt_to_first_thought"] == pytest.approx(20.0)
    assert row["prompt_to_first_message"] == pytest.approx(40.0)
    assert row["prompt_to_completion"] == pytest.approx(60.0)


def test_summarize_keeps_processes_apart_and_reports_n_per_interval():
    events = process_log(pid=1) + process_log(pid=2, base=200.0)
    summary = summarize(events)
    assert summary["counts"]["spawn"] == 2
    assert summary["counts"]["session/prompt"] == 2
    assert [row["pid"] for row in summary["requests"]] == [1, 2]
    assert all(stats["n"] == 2 for stats in summary["intervals"].values())
    assert summary["intervals"]["prompt_to_completion"]["p50_ms"] == pytest.approx(60.0)


def test_a_prompt_without_a_result_is_not_counted_as_a_request():
    events = [item for item in process_log() if not (item.get("rid") == 3 and item["kind"] == "rpc_out")]
    summary = summarize(events)
    assert summary["counts"]["session/prompt"] == 1  # it was received ...
    assert summary["requests"] == []  # ... but never answered, so no interval row exists
    assert summary["intervals"]["prompt_to_completion"] == {
        "n": 0, "p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None,
    }


def test_intervals_that_were_never_observed_stay_empty():
    events = [item for item in process_log() if item.get("sessionUpdate") != "agent_thought_chunk"]
    stats = summarize(events)["intervals"]["prompt_to_first_thought"]
    assert stats["n"] == 0 and stats["p50_ms"] is None


def test_render_quotes_the_counts_and_every_interval():
    table = render(summarize(process_log()))
    assert "spawn=1" in table and "session/prompt=1" in table
    assert "prompt_to_completion" in table and "60.0" in table

def test_a_resident_process_reports_the_handshake_once(monkeypatch):
    """One process, three sessions: spawn/initialize belong to the first turn only."""
    events = [
        event("process", 100.0),
        event("rpc_in", 100.010, rid=1, method="initialize", bytes=80),
        event("rpc_out", 100.012, rid=1, method="initialize", bytes=70),
    ]
    for index in range(3):
        base = 100.020 + index
        events += [
            event("rpc_in", base, rid=10 + index, method="session/new", bytes=60),
            event("rpc_out", base + 0.005, rid=10 + index, method="session/new", bytes=200, sessionId=f"s-{index}"),
            event("rpc_in", base + 0.010, rid=20 + index, method="session/prompt", bytes=300, sessionId=f"s-{index}"),
            event("notify", base + 0.020, sessionId=f"s-{index}", sessionUpdate="agent_message_chunk", bytes=90),
            event("rpc_out", base + 0.030, rid=20 + index, method="session/prompt", bytes=40, sessionId=f"s-{index}"),
        ]

    summary = summarize(events)
    rows = summary["requests"]
    assert summary["counts"]["spawn"] == 1 and summary["counts"]["session/prompt"] == 3
    assert [row["sessionId"] for row in rows] == ["s-0", "s-1", "s-2"]
    assert rows[0]["spawn_to_initialize"] == pytest.approx(10.0)
    assert rows[1]["spawn_to_initialize"] is None and rows[2]["spawn_to_initialize"] is None
    assert rows[0]["initialize_to_session_new"] == pytest.approx(8.0)
    assert rows[1]["initialize_to_session_new"] is None
    assert all(row["session_new_to_prompt"] == pytest.approx(5.0) for row in rows)
    assert summary["intervals"]["spawn_to_initialize"]["n"] == 1
    assert summary["intervals"]["session_new_to_prompt"]["n"] == 3
