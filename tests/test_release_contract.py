"""Integration boundaries shared by model binding, reuse, streaming and cancellation."""

from __future__ import annotations

import json
import sys
import time

import pytest

from tests.acp_measure import read_events

pytestmark = pytest.mark.usefixtures("hermes_root")
MODEL = "claude-opus-medium"


@pytest.fixture
def reuse(monkeypatch, providers):
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    return sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]


def prompts(fake):
    return [e for e in read_events(fake.log) if "prompt" in e]


def ask(client, history, session, *, stream=False, **params):
    result = client.chat.completions.create(
        model=MODEL, messages=list(history), session_id=session, stream=stream, timeout=15, **params
    )
    if stream:
        return "".join(c.choices[0].delta.content or "" for c in result if c.choices)
    return result.choices[0].message.content


@pytest.mark.parametrize("resident", ["0", "1"])
@pytest.mark.parametrize("args", [["--model=claude-opus-high"], ["--model", "claude-opus-high"]])
def test_explicit_model_wins_at_spawn_and_prompt(devin, fake_devin, monkeypatch, args, resident):
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", resident)
    client = devin(args=["acp", *args])
    assert ask(client, [{"role": "user", "content": "test"}], "a") == "pong from claude-opus-high"
    events = read_events(fake_devin.log)
    assert [e["argv"] for e in events if "argv" in e] == [["acp", *args]]
    assert [e["set_config_option"]["value"] for e in events if "set_config_option" in e] == [
        "claude-opus-high"
    ]
    assert prompts(fake_devin)[0]["model"] == "claude-opus-high"


@pytest.mark.parametrize("stream", [False, True])
def test_same_prefix_never_links_different_chats(reuse, devin, fake_devin, stream):
    client = devin()
    first = [{"role": "user", "content": "hello"}]
    a = ask(client, first, "A", stream=stream)
    b = ask(client, first, "B", stream=stream)
    assert a == b
    for name in ("B", "A"):
        history = first + [{"role": "assistant", "content": b}, {"role": "user", "content": name}]
        assert ask(client, history, name, stream=stream) == a
    ids = [e["sessionId"] for e in prompts(fake_devin)]
    assert ids[0] != ids[1]
    assert ids == [ids[0], ids[1], ids[1], ids[0]]
    assert "hello" not in prompts(fake_devin)[2]["prompt"]


def test_different_clients_never_share_a_process_or_session(reuse, devin, fake_devin):
    a, b = devin(), devin()
    first = [{"role": "user", "content": "Hello"}]
    reply = ask(a, first, "same")
    assert ask(b, first, "same") == reply
    a.close()
    ask(b, first + [{"role": "assistant", "content": reply}, {"role": "user", "content": "B"}], "same")
    one, two, three = prompts(fake_devin)
    assert one["pid"] != two["pid"]
    assert two["sessionId"] == three["sessionId"]


def test_without_identity_send_full_history(reuse, devin, fake_devin):
    client = devin()
    history = [{"role": "user", "content": "first"}]
    answer = ask(client, history, None)
    ask(
        client,
        history + [{"role": "assistant", "content": answer}, {"role": "user", "content": "next"}],
        None,
    )
    a, b = prompts(fake_devin)
    assert a["sessionId"] != b["sessionId"] and "first" in b["prompt"]


def test_hermes_passes_session_identity_to_plugin(reuse, devin, fake_devin, providers):
    from agent.transports.chat_completions import ChatCompletionsTransport

    client = devin()
    profile = providers.get_provider_profile("devin-acp")
    history = []
    for question in ["first", "next"]:
        history.append({"role": "user", "content": question})
        request = ChatCompletionsTransport().build_kwargs(
            MODEL, list(history), provider_profile=profile, session_id="local-session-77"
        )
        reply = client.chat.completions.create(**request)
        history.append({"role": "assistant", "content": reply.choices[0].message.content})
    a, b = prompts(fake_devin)
    assert a["sessionId"] == b["sessionId"]
    assert "local-session-77" not in json.dumps(read_events(fake_devin.log))


def test_busy_process_is_never_evicted(reuse, devin, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_MAX_PROCESSES", "1")
    other = tmp_path / "other"
    other.mkdir()
    a, b = devin(), devin(acp_cwd=str(other))
    with reuse.resident_turn(a, time.monotonic() + 10) as active:
        with pytest.raises(TimeoutError), reuse.resident_turn(b, time.monotonic() + 0.05):
            pytest.fail("capacity must stay reserved for A")
        assert active.alive()
    with reuse.resident_turn(b, time.monotonic() + 10) as replacement:
        assert not active.alive() and replacement.alive()


def test_resident_image_never_starts_stream_or_child(reuse, devin, fake_devin):
    client = devin()
    mixed = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "color?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        }
    ]
    notice = ask(client, mixed, "chat", stream=True)
    assert "not sent" in notice and not fake_devin.log.exists()
    ask(
        client,
        mixed + [{"role": "assistant", "content": notice}, {"role": "user", "content": "hi"}],
        "chat",
        stream=True,
    )
    (sent,) = prompts(fake_devin)
    assert "[image omitted]" in sent["prompt"] and "base64" not in sent["prompt"]


def test_stream_close_retires_only_the_interrupted_connection(reuse, devin, fake_devin, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", "10")
    monkeypatch.setenv("FAKE_DEVIN_CHUNK_DELAY_MS", "80")
    client = devin()
    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "cancel"}],
        session_id="A",
        stream=True,
    )
    next(stream)
    stream.close()
    assert reuse.resident_count() == 0
    assert any(e.get("kind") == "cancelled" for e in read_events(fake_devin.log))
    monkeypatch.delenv("FAKE_DEVIN_CHUNK_DELAY_MS")
    assert ask(client, [{"role": "user", "content": "fresh"}], "A").startswith("pong")
    assert len({e["pid"] for e in prompts(fake_devin)}) == 2


@pytest.mark.parametrize("stream", [False, True])
def test_measurement_script_covers_all_modes(reuse, fake_devin, tmp_path, monkeypatch, stream):
    from scripts.e2e_real import CONFIGS, run_config

    for name, settings in CONFIGS.items():
        for key, value in settings.items():
            monkeypatch.setenv(key, value)
        report = run_config(reuse, model=MODEL, turns=2, stream=stream, cwd=tmp_path)
        assert report["errors"] == 0, report
        assert report["spawns"] == (2 if name == "stateless" else 1)
        if name == "reuse":
            assert report["requests"]["session/new"] == 1
            assert report["rows"][1]["sent_chars"] < report["rows"][1]["prompt_chars"]
