"""ACP-02: one resident ``devin acp`` process serves many turns.

The resident transport is opt-in (``HERMES_DEVIN_ACP_RESIDENT=1``) and removes exactly two fixed
costs — the process spawn and the ``initialize`` handshake. Every turn still opens its own
``session/new``; that is ACP-03's job. These tests pin both halves: what gets reused, and what must
never be shared (a different model, cwd or account).

Counts come from the mock's event log through ``tests/acp_measure.py``, never from a timer.
"""

from __future__ import annotations

import pytest

from tests.acp_measure import summarize

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
OTHER_MODEL = "claude-opus-high"


def turn(client, text: str = "ping", model: str = MODEL):
    return client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": text}], timeout=60)


def events(fake_devin) -> list[dict]:
    from tests.acp_measure import read_events

    return read_events(fake_devin.log)


def test_resident_process_serves_consecutive_turns(devin, fake_devin):
    client = devin()
    for index in range(3):
        assert turn(client, f"ping {index}").choices[0].message.content == f"pong from {MODEL}"

    summary = summarize(events(fake_devin))
    assert summary["counts"] == {
        "spawn": 1,          # one process for all three turns
        "initialize": 1,     # one handshake for all three turns
        "session/new": 3,    # still one session per turn (ACP-03 removes this)
        "session/set_config_option": 3,
        "session/prompt": 3,
        "message_chunks": 3,
        "thought_chunks": 0,
        "cancelled": 0,
    }
    assert len(summary["sessions"]) == 3


def test_each_turn_still_receives_its_own_answer(devin, fake_devin, monkeypatch):
    """Two turns on one wire: the second must not inherit the first's text parts."""
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", "2")
    client = devin()
    first = turn(client, "first").choices[0].message.content
    second = turn(client, "second").choices[0].message.content
    assert first == second == f"pong from {MODEL}"

    prompts = [event["prompt"] for event in events(fake_devin) if "prompt" in event]
    assert len(prompts) == 2 and "first" in prompts[0] and "second" in prompts[1]
    assert summarize(events(fake_devin))["counts"]["spawn"] == 1


def test_a_different_model_gets_its_own_process(devin, fake_devin):
    client = devin()
    turn(client, "a", model=MODEL)
    turn(client, "b", model=MODEL)
    turn(client, "c", model=OTHER_MODEL)

    summary = summarize(events(fake_devin))
    assert summary["counts"]["spawn"] == 2, "a different --model must not share the child"
    assert summary["counts"]["initialize"] == 2
    prompts_per_process: dict[int, int] = {}
    for event in events(fake_devin):
        if "prompt" in event:
            prompts_per_process[event["pid"]] = prompts_per_process.get(event["pid"], 0) + 1
    assert sorted(prompts_per_process.values()) == [1, 2]


def test_a_different_workspace_gets_its_own_process(devin, fake_devin, tmp_path):
    first = devin()
    other = tmp_path / "other-workspace"
    other.mkdir()
    second = devin(acp_cwd=str(other))
    turn(first)
    turn(second)

    summary = summarize(events(fake_devin))
    assert summary["counts"]["spawn"] == 2, "a different cwd must not share the child"
    assert summary["counts"]["session/prompt"] == 2


def test_close_terminates_the_resident_process(devin, fake_devin):
    client = devin()
    turn(client)
    processes = tuple(client._active_processes)
    assert len(processes) == 1 and processes[0].poll() is None

    client.close()

    assert all(process.poll() is not None for process in processes), "the resident child must exit"


def test_tool_calling_contract_survives_a_resident_turn(devin, fake_devin, monkeypatch):
    monkeypatch.setenv(
        "FAKE_DEVIN_TOOL_CALL", '{"function": {"name": "shell", "arguments": {"command": "ls"}}}')
    client = devin()
    message = turn(client, "run ls").choices[0].message
    assert [call.function.name for call in message.tool_calls] == ["shell"]
    assert message.content == ""


def test_the_stateless_path_is_still_the_default(devin, fake_devin, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_RESIDENT", raising=False)
    client = devin()
    turn(client)
    turn(client)

    summary = summarize(events(fake_devin))
    assert summary["counts"]["spawn"] == 2
    assert summary["counts"]["initialize"] == 2
