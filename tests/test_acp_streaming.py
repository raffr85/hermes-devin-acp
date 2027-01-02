"""ACP-08: chunks reach the consumer before the turn completes.

Hermes' own ``_should_stream()`` refuses ``acp://`` providers, so the Desktop surface still takes
the buffered path — that gate is recorded, not fought. What is implemented and pinned here is the
plugin's own streaming path for a caller that asks ``stream=True`` directly: ``agent_message_chunk``
and ``agent_thought_chunk`` deltas as they arrive, one final chunk carrying the tool calls, and no
text repeated at the end.

The "before completion" claim is checked against the fake CLI's own log: when the first delta is in
the consumer's hands, the turn's ``session/prompt`` result has not been sent yet.
"""

from __future__ import annotations

import json

import pytest

from tests.acp_measure import read_events

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
TOOL_CALL = {"function": {"name": "shell", "arguments": {"command": "ls"}}}


@pytest.fixture
def streaming(providers, devin, monkeypatch, tmp_path):
    """A resident client with chunk delays, plus a control file for faults and layouts."""
    control = tmp_path / "control.json"
    control.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", "3")
    monkeypatch.setenv("FAKE_DEVIN_THOUGHT_CHUNKS", "2")
    monkeypatch.setenv("FAKE_DEVIN_CHUNK_DELAY_MS", "20")
    client = devin()
    yield client, control
    control.write_text(json.dumps({}), encoding="utf-8")


def stream(client, text: str = "hello"):
    return client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": text}], timeout=60, stream=True)


def parts(chunks) -> tuple[list[str], list[str], list]:
    """``(message deltas, reasoning deltas, chunks)`` from a stream."""
    messages: list[str] = []
    reasoning: list[str] = []
    collected = []
    for chunk in chunks:
        collected.append(chunk)
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            messages.append(delta.content)
        if delta.reasoning_content:
            reasoning.append(delta.reasoning_content)
    return messages, reasoning, collected


def test_the_first_chunk_arrives_before_the_turn_completes(streaming, fake_devin):
    client, _control = streaming
    chunks = stream(client)
    first = next(iter(chunks))
    assert first.choices[0].delta.content or first.choices[0].delta.reasoning_content

    events = read_events(fake_devin.log)
    assert not [event for event in events
                if event.get("kind") == "rpc_out" and event.get("method") == "session/prompt"], \
        "a chunk reached the consumer while the turn was still running"
    list(chunks)  # drain, so the worker and the session finish cleanly


def test_the_streamed_answer_matches_the_buffered_one(streaming, fake_devin):
    client, _control = streaming
    streamed_messages, streamed_reasoning, collected = parts(stream(client, "same question"))

    buffered = client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "same question"}], timeout=60)
    assert "".join(streamed_messages) == buffered.choices[0].message.content
    assert "".join(streamed_reasoning) == buffered.choices[0].message.reasoning
    assert "".join(streamed_messages) == f"pong from {MODEL}"

    final = collected[-2]
    assert final.choices[0].delta.content is None, "the final chunk must not repeat the text"
    assert final.choices[0].finish_reason == "stop"
    assert collected[-1].choices == [], "the last chunk is the usage chunk"


def test_thought_chunks_are_delivered_as_reasoning_before_the_message(streaming, fake_devin):
    client, control = streaming
    control.write_text(json.dumps({"interleave": "1"}), encoding="utf-8")
    messages, reasoning, _ = parts(stream(client, "think and write"))

    assert reasoning and messages, "both kinds of chunk must arrive"
    assert "".join(reasoning) == f"thinking about {MODEL}"
    timings = client.last_stream_timings
    assert timings["first_thought"] < timings["first_message"] < timings["completed"]


def test_without_thought_chunks_the_stream_reports_no_reasoning(devin, fake_devin, monkeypatch, tmp_path):
    """A CLI that never sends thoughts must look like 'reasoning unavailable', not like silence."""
    control = tmp_path / "control.json"
    control.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    monkeypatch.setenv("FAKE_DEVIN_THOUGHT_CHUNKS", "0")
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", "2")
    client = devin()

    messages, reasoning, _ = parts(stream(client))
    assert reasoning == []
    assert messages and "".join(messages) == f"pong from {MODEL}"
    assert "first_thought" not in client.last_stream_timings


def test_tool_calls_arrive_in_the_final_chunk(streaming, fake_devin):
    client, control = streaming
    control.write_text(json.dumps({"tool_call": json.dumps(TOOL_CALL)}), encoding="utf-8")
    messages, _reasoning, collected = parts(stream(client, "run ls"))

    final = collected[-2]
    calls = final.choices[0].delta.tool_calls
    assert calls and calls[0].function.name == "shell"
    assert final.choices[0].finish_reason == "tool_calls"
    assert "".join(messages).strip() == "", "the tool call block is not streamed as text"


def test_an_error_mid_stream_reaches_the_consumer(streaming, fake_devin):
    client, control = streaming
    control.write_text(json.dumps({"prompt_error": "rpc"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        list(stream(client))


def test_empty_chunks_are_not_emitted(streaming, fake_devin):
    client, control = streaming
    control.write_text(json.dumps({"empty_chunk": "1"}), encoding="utf-8")
    messages, _reasoning, _ = parts(stream(client))
    assert messages and all(message for message in messages)


def test_without_the_resident_transport_the_buffered_chunks_are_returned(devin, fake_devin, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_RESIDENT", raising=False)
    client = devin()
    chunks = list(stream(client, "hello"))

    assert len(chunks) == 2, "the buffered path synthesises a data chunk and a usage chunk"
    assert chunks[0].choices[0].delta.content == f"pong from {MODEL}"


@pytest.mark.parametrize("text", ['plain {"answer": 123}', "literal <tool", "one < two", "before {x} after"])
def test_literal_text_survives_partial_markers_and_stale_frames(streaming, text):
    client, control = streaming
    control.write_text(json.dumps({"response_text": text, "stale_chunk": "1"}), encoding="utf-8")
    messages, _, chunks = parts(stream(client))
    assert "".join(messages) == text
    assert chunks[-2].choices[0].finish_reason == "stop"


def test_streaming_bare_tool_json_is_parsed_exactly_once(streaming):
    client, control = streaming
    call = {"id": "t1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    control.write_text(json.dumps({"response_text": json.dumps(call)}), encoding="utf-8")
    messages, _, chunks = parts(stream(client))
    assert not messages
    assert [c.function.name for c in chunks[-2].choices[0].delta.tool_calls] == ["read"]


def test_a_streamed_json_request_carries_the_schema_once(streaming, fake_devin):
    client, _control = streaming
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    list(client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "hello"}], timeout=60, stream=True,
        response_format={"type": "json_schema", "json_schema": {"name": "trip", "schema": schema}}))
    prompt = next(event["prompt"] for event in read_events(fake_devin.log) if "prompt" in event)
    assert prompt.count(json.dumps(schema)) == 1
