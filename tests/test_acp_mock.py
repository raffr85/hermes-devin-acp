"""The fake ACP server's own contract: streaming, sessions, cancel, failure, and its log.

These tests talk JSON-RPC to ``tests/fake_devin.py`` directly, with no Hermes checkout, so the
instrument the latency work measures through is itself verified in CI. Everything they assert is
an event the mock recorded, never a wall-clock threshold, so they cannot go flaky under load.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.acp_measure import read_events, summarize

FAKE_DEVIN = Path(__file__).resolve().parent / "fake_devin.py"
MODEL = "claude-opus-medium"


class FakeACP:
    """An ``acp`` child speaking the fake's protocol, with its event log in ``tmp_path``."""

    def __init__(self, tmp_path, monkeypatch, **env):
        monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "1")
        for name, value in env.items():
            monkeypatch.setenv(name, str(value))
        self.log = tmp_path / "fake-acp.jsonl"
        monkeypatch.setenv("FAKE_DEVIN_LOG", str(self.log))
        self.proc = subprocess.Popen(
            [sys.executable, str(FAKE_DEVIN), "acp", "--model", MODEL],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1,
        )
        self._next_id = 0

    # -- protocol -------------------------------------------------------
    def send(self, method: str, params: dict | None = None, *, request: bool = True) -> int | None:
        message: dict = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request:
            self._next_id += 1
            message["id"] = self._next_id
        stdin = self.proc.stdin
        assert stdin is not None
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()
        return message.get("id")

    def read_until(self, predicate) -> list[dict]:
        """Every frame until one satisfies ``predicate`` (inclusive); fails on a silent child."""
        seen: list[dict] = []
        stdout = self.proc.stdout
        assert stdout is not None
        while True:
            line = stdout.readline()
            assert line, f"child closed stdout; frames so far: {seen!r}; stderr: {self.proc.stderr.read()!r}"
            frame = json.loads(line)
            seen.append(frame)
            if predicate(frame):
                return seen

    def call(self, method: str, params: dict | None = None) -> tuple[dict, list[dict]]:
        request_id = self.send(method, params)
        frames = self.read_until(lambda frame: frame.get("id") == request_id)
        return frames[-1], frames[:-1]

    def initialize(self) -> dict:
        return self.call("initialize", {"protocolVersion": 1})[0]["result"]

    def new_session(self) -> dict:
        return self.call("session/new", {"cwd": ".", "mcpServers": []})[0]["result"]

    def events(self) -> list[dict]:
        return read_events(self.log)

    def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        finally:
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream and not stream.closed:
                    stream.close()


@pytest.fixture
def fake_acp(tmp_path, monkeypatch):
    clients: list[FakeACP] = []

    def build(**env) -> FakeACP:
        client = FakeACP(tmp_path, monkeypatch, **env)
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.close()


def test_streams_requested_chunks_and_thoughts(fake_acp):
    cli = fake_acp(FAKE_DEVIN_CHUNKS=3, FAKE_DEVIN_THOUGHT_CHUNKS=2, FAKE_DEVIN_CHUNK_DELAY_MS=5)
    cli.initialize()
    session = cli.new_session()
    result, notifications = cli.call("session/prompt", {"sessionId": session["sessionId"],
                                                       "prompt": [{"type": "text", "text": "ping"}]})

    assert result["result"]["stopReason"] == "end_turn"
    updates = [frame["params"]["update"] for frame in notifications]
    thoughts = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_thought_chunk"]
    messages = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]
    assert len(thoughts) == 2 and "".join(thoughts) == f"thinking about {MODEL}"
    assert len(messages) == 3 and "".join(messages) == f"pong from {MODEL}"

    summary = summarize(cli.events())
    assert summary["counts"] == {
        "spawn": 1, "initialize": 1, "session/new": 1, "session/set_config_option": 0,
        "session/prompt": 1, "message_chunks": 3, "thought_chunks": 2, "cancelled": 0,
    }
    intervals = summary["intervals"]
    for name in ("spawn_to_initialize", "initialize_to_session_new", "session_new_to_prompt",
                 "prompt_to_first_thought", "prompt_to_first_message", "prompt_to_completion"):
        assert intervals[name]["n"] == 1, name
    assert intervals["prompt_to_first_thought"]["p50_ms"] <= intervals["prompt_to_first_message"]["p50_ms"]
    assert intervals["prompt_to_first_message"]["p50_ms"] <= intervals["prompt_to_completion"]["p50_ms"]


def test_every_session_new_gets_a_fresh_session_id(fake_acp):
    cli = fake_acp()
    cli.initialize()
    ids = [cli.new_session()["sessionId"] for _ in range(3)]
    assert len(set(ids)) == 3
    assert summarize(cli.events())["counts"]["session/new"] == 3


def test_tool_call_text_reaches_the_client_unchanged(fake_acp):
    call = '{"function": {"name": "shell", "arguments": {"command": "ls"}}}'
    cli = fake_acp(FAKE_DEVIN_TOOL_CALL=call)
    cli.initialize()
    session = cli.new_session()
    _, notifications = cli.call("session/prompt", {"sessionId": session["sessionId"],
                                                  "prompt": [{"type": "text", "text": "run ls"}]})
    text = "".join(frame["params"]["update"]["content"]["text"] for frame in notifications)
    assert text == f"<tool_call>{call}</tool_call>"


def test_cancel_landing_mid_prompt_stops_the_turn(fake_acp):
    cli = fake_acp(FAKE_DEVIN_CANCEL_DELAY_MS=5000)
    cli.initialize()
    session = cli.new_session()
    cli.send("session/prompt", {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "long"}]})
    cli.send("session/cancel", {"sessionId": session["sessionId"]}, request=False)

    result = cli.read_until(lambda frame: frame.get("id") is not None)[-1]
    assert result["result"]["stopReason"] == "cancelled"
    assert summarize(cli.events())["counts"]["cancelled"] == 1


def test_rpc_error_is_reported_as_an_error_frame(fake_acp):
    cli = fake_acp(FAKE_DEVIN_PROMPT_ERROR="rpc")
    cli.initialize()
    session = cli.new_session()
    frame, _ = cli.call("session/prompt", {"sessionId": session["sessionId"], "prompt": []})
    assert frame["error"]["message"] == "Devin rejected the prompt."


def test_crash_after_a_chunk_closes_the_stream(fake_acp):
    cli = fake_acp(FAKE_DEVIN_CHUNKS=3, FAKE_DEVIN_CRASH_AFTER_CHUNKS=1)
    cli.initialize()
    session = cli.new_session()
    cli.send("session/prompt", {"sessionId": session["sessionId"], "prompt": []})
    cli.read_until(lambda frame: frame.get("method") == "session/update")
    assert cli.proc.wait(timeout=10) == 1
    assert any(event.get("reason") == "crash_after_chunk" for event in cli.events())


def test_log_records_sizes_and_never_the_credentials(fake_acp, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_should_not_appear")
    cli = fake_acp()
    cli.initialize()
    cli.new_session()
    events = cli.events()
    rpc_in = [event for event in events if event.get("kind") == "rpc_in"]
    assert [event["method"] for event in rpc_in] == ["initialize", "session/new"]
    assert all(event["bytes"] > 0 and event["rid"] for event in rpc_in)
    assert events[0]["has_gh_token"] is True  # only the boolean, never the value
    raw = cli.log.read_text(encoding="utf-8")
    assert "ghp_should_not_appear" not in raw
