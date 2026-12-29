"""ACP-04: a continued session receives exactly the messages it has not seen.

What a continuation must carry is the whole point of this module: the assistant reply the session
already produced is *not* re-sent, the tool results that answer its tool calls and the user's next
turn *are*, and everything that makes the pairing uncertain drops the session instead.

The equivalence claim is tested by counting deliveries, not calls: every user message and every
tool result reaches the session exactly once across the whole conversation.
"""

from __future__ import annotations

import json
import sys

import pytest

from tests.acp_measure import read_events, summarize

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
OTHER_MODEL = "claude-opus-high"
TOOL_CALL = {"function": {"name": "shell", "arguments": {"command": "ls"}}}
TOOL_CALL_TEXT = json.dumps(TOOL_CALL)


def message(role: str, content: str = "", *, tool_calls=None, tool_call_id: str = "") -> dict:
    payload: dict = {"role": role, "content": content}
    if tool_calls:
        payload["tool_calls"] = tool_calls
    if tool_call_id:
        payload["tool_call_id"] = tool_call_id
    return payload


def assistant_call(call_id: str = "acp_call_1", name: str = "shell", arguments: str = '{"command": "ls"}') -> dict:
    return message("assistant", "", tool_calls=[{"id": call_id, "function": {"name": name, "arguments": arguments}}])


FIRST = [message("user", "first")]
CONTINUATION = FIRST + [message("assistant", "pong"), message("user", "second")]
TOOL_TURN = FIRST + [assistant_call(), message("tool", "file-a\nfile-b", tool_call_id="acp_call_1")]


def make_record(module, *, history, **overrides):
    kwargs = {
        "session_id": "s-1", "model": MODEL, "tools_fingerprint": "tools", "cwd": "c:/w",
        "generation": 1, "sent_history": module.messages_fingerprint(history), "last_response": "pong",
        "state": "ready",
    }
    kwargs.update(overrides)
    return module.SessionRecord(**kwargs)


def verdict(module, record_messages, request_messages, **overrides):
    record = make_record(module, history=record_messages, **{
        k: v for k, v in overrides.items() if k in {"state", "last_response", "last_tool_calls"}
    })
    return record.reuse_verdict(
        messages=module.messages_fingerprint(request_messages),
        model=overrides.get("model", MODEL),
        tools_fingerprint=overrides.get("tools_fingerprint", "tools"),
        cwd=overrides.get("cwd", "c:/w"),
        generation=overrides.get("generation", 1),
        system_fingerprint=tuple(overrides.get("system", ())),
    )


@pytest.mark.parametrize(
    ("case", "record_messages", "request_messages", "overrides", "expected"),
    [
        ("plain continuation", FIRST, CONTINUATION, {}, (True, "reuse")),
        ("tool round trip", FIRST, TOOL_TURN,
         {"last_response": "<tool_call>{}</tool_call>", "last_tool_calls": (("acp_call_1", "shell", '{"command": "ls"}'),)},
         (True, "reuse")),
        ("tool result then user turn", FIRST,
         FIRST + [assistant_call(), message("tool", "ok", tool_call_id="acp_call_1"), message("user", "thanks")],
         {"last_response": "<tool_call>{}</tool_call>", "last_tool_calls": (("acp_call_1", "shell", '{"command": "ls"}'),)},
         (True, "reuse")),
        ("tool id mismatch", FIRST,
         FIRST + [assistant_call("acp_call_9"), message("tool", "ok", tool_call_id="acp_call_9")],
         {"last_response": "<tool_call>{}</tool_call>", "last_tool_calls": (("acp_call_1", "shell", '{"command": "ls"}'),)},
         (False, "assistant_reply_mismatch")),
        ("empty tool result", FIRST,
         FIRST + [assistant_call(), message("tool", "   ", tool_call_id="acp_call_1")],
         {"last_response": "<tool_call>{}</tool_call>", "last_tool_calls": (("acp_call_1", "shell", '{"command": "ls"}'),)},
         (False, "empty_tool_result")),
        ("assistant echo missing", FIRST, FIRST + [message("user", "second")], {}, (False, "missing_assistant_echo")),
        ("only the echo", FIRST, FIRST + [message("assistant", "pong")], {}, (False, "nothing_to_send")),
        ("no new messages", FIRST, FIRST, {}, (False, "no_new_messages")),
        ("model changed", FIRST, CONTINUATION, {"model": OTHER_MODEL}, (False, "model_changed")),
        ("tools changed", FIRST, CONTINUATION, {"tools_fingerprint": "other"}, (False, "tools_changed")),
        ("workspace changed", FIRST, CONTINUATION, {"cwd": "c:/other"}, (False, "cwd_changed")),
        ("system instruction changed", FIRST, CONTINUATION, {"system": ("be terse",)}, (False, "system_changed")),
        ("process restarted", FIRST, CONTINUATION, {"generation": 2}, (False, "connection_generation_changed")),
        ("session busy", FIRST, CONTINUATION, {"state": "in-flight"}, (False, "state:in-flight")),
        ("history edited", FIRST, [message("user", "first, edited"), message("assistant", "pong"), message("user", "x")],
         {}, (False, "history_prefix_mismatch")),
        ("history compressed", FIRST, [message("user", "summary"), message("assistant", "pong"), message("user", "x")],
         {}, (False, "history_prefix_mismatch")),
        ("assistant reply differs", FIRST,
         FIRST + [message("assistant", "something else"), message("user", "x")], {}, (False, "assistant_reply_mismatch")),
        ("two new turns at once", FIRST,
         FIRST + [message("assistant", "pong"), message("user", "a"), message("user", "b")], {},
         (False, "unsupported_tail:2")),
    ],
)
def test_reuse_policy_table(plugin_module, case, record_messages, request_messages, overrides, expected):
    assert verdict(plugin_module, record_messages, request_messages, **overrides) == expected, case


def test_the_delta_renders_like_hermes_own_transcript(providers, monkeypatch):
    """Hermes renders a transcript one way; a delta must end exactly like it, minus the preamble."""
    from agent.acp_client import _format_messages_as_prompt

    module = sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]
    for tail in (
        [message("user", "next")],
        [message("tool", "file-a\nfile-b")],
        [message("user", [{"type": "text", "text": "multi"}, {"type": "text", "text": "part"}])],
    ):
        assert _format_messages_as_prompt(tail).endswith(module.render_delta(tail))


def test_the_delta_skips_empty_messages(plugin_module):
    assert plugin_module.render_delta([message("assistant", "")]) == ""


@pytest.fixture
def session_client(devin, providers, monkeypatch, tmp_path):
    """A resident client with session reuse on, a clean registry, and a control file for faults."""
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    control = tmp_path / "control.json"
    control.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    module = sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]
    module.session_registry().clear()
    client = devin()
    yield client, module, control
    module.session_registry().clear()


def ask(client, messages, model=MODEL):
    return client.chat.completions.create(model=model, messages=messages, timeout=60, session_id="chat")


def prompts(fake_devin) -> list[str]:
    return [event["prompt"] for event in read_events(fake_devin.log) if "prompt" in event]


def test_a_continuing_conversation_opens_one_session(session_client, fake_devin):
    client, _, _ = session_client
    history: list[dict] = [message("user", "first")]
    response = ask(client, list(history))
    for text in ("second", "third"):
        history.append(message("assistant", response.choices[0].message.content))
        history.append(message("user", text))
        response = ask(client, list(history))

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 1
    assert summary["counts"]["session/prompt"] == 3
    assert summary["counts"]["session/set_config_option"] == 1

    sent = prompts(fake_devin)
    assert "first" in sent[0]
    assert "User:\nsecond" in sent[1]
    assert "User:\nthird" in sent[2]


def test_a_tool_round_trip_continues_the_same_session(session_client, fake_devin):
    client, _, control = session_client
    control.write_text(json.dumps({"tool_call": TOOL_CALL_TEXT}), encoding="utf-8")
    first = ask(client, [message("user", "run ls")])
    calls = first.choices[0].message.tool_calls
    assert [call.function.name for call in calls] == ["shell"]

    history = [
        message("user", "run ls"),
        message("assistant", first.choices[0].message.content,
                tool_calls=[{"id": calls[0].id, "function": {"name": calls[0].function.name,
                                                            "arguments": calls[0].function.arguments}}]),
        message("tool", "Error: permission denied", tool_call_id=calls[0].id),
    ]
    control.write_text(json.dumps({}), encoding="utf-8")
    second = ask(client, history)
    assert second.choices[0].message.content == f"pong from {MODEL}"

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 1, "a tool round trip continues the session"
    assert summary["counts"]["session/prompt"] == 2
    delta = prompts(fake_devin)[1]
    assert "Tool:\nError: permission denied" in delta, "the tool result is what the session lacked"
    assert "run ls" not in delta, "the user turn it already has is not re-sent"


def test_every_user_message_and_tool_result_arrives_exactly_once(session_client, fake_devin):
    """The equivalence claim: the continued session saw the same content, not less."""
    client, _, control = session_client
    control.write_text(json.dumps({"tool_call": TOOL_CALL_TEXT}), encoding="utf-8")
    first = ask(client, [message("user", "run ls")])
    call = first.choices[0].message.tool_calls[0]

    history = [
        message("user", "run ls"),
        message("assistant", first.choices[0].message.content,
                tool_calls=[{"id": call.id, "function": {"name": call.function.name,
                                                        "arguments": call.function.arguments}}]),
        message("tool", "file-a", tool_call_id=call.id),
    ]
    control.write_text(json.dumps({}), encoding="utf-8")
    second = ask(client, history)
    history += [message("assistant", second.choices[0].message.content), message("user", "now count them")]
    ask(client, history)

    everything = "\n\n".join(prompts(fake_devin))
    for needle in ("run ls", "file-a", "now count them"):
        assert everything.count(needle) == 1, f"{needle!r} must reach the session exactly once"
    # The assistant output is what the session itself produced: re-sending it would duplicate it.
    for produced in (first.choices[0].message.content, second.choices[0].message.content):
        if produced:
            assert produced not in everything, f"{produced!r} must never be sent back"


def test_a_continued_turn_sends_less_than_the_stateless_path(session_client, fake_devin, devin, monkeypatch):
    """ACP-04 measured with the ACP-01 instrument: same conversation, fewer bytes on the wire."""
    client, _, _ = session_client
    history: list[dict] = [message("user", "first " + "x" * 200)]
    response = ask(client, list(history))
    for text in ("second " + "y" * 200, "third " + "z" * 200):
        history.append(message("assistant", response.choices[0].message.content))
        history.append(message("user", text))
        response = ask(client, list(history))

    monkeypatch.delenv("HERMES_DEVIN_ACP_SESSION_REUSE", raising=False)
    monkeypatch.delenv("HERMES_DEVIN_ACP_RESIDENT", raising=False)
    stateless = devin()
    history = [message("user", "first " + "x" * 200)]
    response = ask(stateless, list(history))
    for text in ("second " + "y" * 200, "third " + "z" * 200):
        history.append(message("assistant", response.choices[0].message.content))
        history.append(message("user", text))
        response = ask(stateless, list(history))

    # A PID may be recycled between sequential stateless launches. The first
    # launch is the resident, even when a single stateless prompt is smaller.
    by_launch: list[list[int]] = []
    for event in read_events(fake_devin.log):
        if event.get("kind") == "process" and event.get("event") == "start":
            by_launch.append([])
        elif event.get("kind") == "rpc_in" and event.get("method") == "session/prompt":
            by_launch[-1].append(event["bytes"])
    assert [len(batch) for batch in by_launch] == [3, 1, 1, 1]
    reused = sum(by_launch[0])
    stateless_total = sum(batch[0] for batch in by_launch[1:])
    print(f"\nprompt bytes: reuse={reused} stateless={stateless_total}")
    assert reused < stateless_total, "a continuation must put less on the wire than a full re-send"


def test_a_different_conversation_gets_its_own_session(session_client, fake_devin):
    client, _, _ = session_client
    ask(client, [message("user", "conversation A")])
    ask(client, [message("user", "conversation B")])
    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2
    assert len(summary["sessions"]) == 2


def test_a_different_model_gets_its_own_session(session_client, fake_devin):
    client, _, _ = session_client
    first = ask(client, [message("user", "hello")])
    ask(client, [message("user", "hello"),
                 message("assistant", first.choices[0].message.content),
                 message("user", "hello again")], model=OTHER_MODEL)
    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2
    assert summary["counts"]["session/set_config_option"] == 2


def test_a_changed_system_instruction_starts_a_new_session(session_client, fake_devin):
    client, _, _ = session_client
    first = ask(client, [message("system", "be brief"), message("user", "first")])
    ask(client, [message("system", "be verbose"),
                 message("user", "first"),
                 message("assistant", first.choices[0].message.content),
                 message("user", "second")])
    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2, "a dynamic system instruction must not be ignored"


def test_an_edited_history_gets_a_fresh_session_with_the_whole_history(session_client, fake_devin):
    client, _, _ = session_client
    first = ask(client, [message("user", "first")])
    ask(client, [message("user", "first"),
                 message("assistant", first.choices[0].message.content),
                 message("user", "second")])
    ask(client, [message("user", "first"), message("assistant", "edited"), message("user", "third")])

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2
    last_prompt = prompts(fake_devin)[-1]
    assert "first" in last_prompt and "edited" in last_prompt


def test_a_failed_continuation_is_not_reused(session_client, fake_devin):
    client, module, control = session_client
    first = ask(client, [message("user", "first")])
    history = [message("user", "first"),
               message("assistant", first.choices[0].message.content),
               message("user", "second")]
    control.write_text(json.dumps({"prompt_error": "rpc"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        ask(client, history)

    control.write_text(json.dumps({}), encoding="utf-8")
    ask(client, history)

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2, "the failed session is replaced, not reused"
    assert [row["state"] for row in module.session_registry().snapshot()] == ["ready"]
    assert "first" in prompts(fake_devin)[-1], "the replacement session receives the full history"


def test_reuse_is_off_by_default(devin, fake_devin, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_SESSION_REUSE", raising=False)
    client = devin()
    first = ask(client, [message("user", "one")])
    ask(client, [message("user", "one"),
                 message("assistant", first.choices[0].message.content),
                 message("user", "two")])
    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2, "without the opt-in every turn opens a session"


JSON_OBJECT = {"type": "json_object"}
SHELL_TOOL = {"type": "function", "function": {"name": "shell", "parameters": {"type": "object"}}}


def test_a_json_format_keeps_the_session_through_a_tool_round_trip(session_client, fake_devin):
    client, _, control = session_client

    def ask_json(messages):
        return client.chat.completions.create(
            model=MODEL, messages=messages, timeout=60, session_id="chat", tools=[SHELL_TOOL],
            tool_choice="required", extra_body={"response_format": JSON_OBJECT})

    control.write_text(json.dumps({"tool_call": TOOL_CALL_TEXT}), encoding="utf-8")
    call = ask_json([message("user", "run ls")]).choices[0].message.tool_calls[0]
    control.write_text(json.dumps({}), encoding="utf-8")
    ask_json([message("user", "run ls"), assistant_call(call.id, call.function.name, call.function.arguments),
              message("tool", "file-a", tool_call_id=call.id)])

    assert summarize(read_events(fake_devin.log))["counts"]["session/new"] == 1
    first, second = prompts(fake_devin)
    assert "file-a" in second and "run ls" not in second
    for prompt in (first, second):
        assert prompt.count("must be only one JSON object") == 1
        assert "does not apply to <tool_call> blocks" in prompt


def test_dropping_the_json_format_starts_a_new_session(session_client, fake_devin):
    """The old session still holds the JSON instruction."""
    client, _, _ = session_client
    first = client.chat.completions.create(
        model=MODEL, messages=[message("user", "first")], timeout=60, session_id="chat", response_format=JSON_OBJECT)
    ask(client, [message("user", "first"), message("assistant", first.choices[0].message.content),
                 message("user", "second")])
    assert summarize(read_events(fake_devin.log))["counts"]["session/new"] == 2
    assert "JSON object" not in prompts(fake_devin)[1]
