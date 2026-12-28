#!/usr/bin/env python3
"""Stand-in for the Devin CLI used by the tests.

Mirrors the observed behavior of ``devin`` 3000.x: ``auth status`` and ``models list`` exit 0
even when logged out (the verdict is in the text), and ``acp`` speaks ACP JSON-RPC over stdio,
advertising the model as a ``configOptions`` entry on ``session/new``.

The ``acp`` side doubles as the measuring instrument for the latency work: every JSON-RPC frame
it receives or sends, every notification, and the process start/exit are appended to
``FAKE_DEVIN_LOG`` as one JSON object per line, each carrying ``t`` (epoch seconds), ``pid`` and
the request ``rid``. ``tests/acp_measure.py`` turns that log into per-method counts and
per-interval timings, so a streamed turn is measurable without touching a real account.

Behaviour knobs (all optional; the default is one plain chunk and no delay)::

    FAKE_DEVIN_ECHO_MODE=1          report CLI mode and PID in the ACP reply
    FAKE_DEVIN_CHUNKS=3             agent_message_chunk notifications; the texts concatenate
    FAKE_DEVIN_THOUGHT_CHUNKS=2     agent_thought_chunk notifications, sent before the message
    FAKE_DEVIN_CHUNK_DELAY_MS=20    sleep before each notification and before the result
    FAKE_DEVIN_TOOL_CALL='{"function": {"name": "shell", "arguments": {"command": "ls"}}}'
                                    the message text becomes a ``<tool_call>`` block instead
    FAKE_DEVIN_PROMPT_ERROR=rpc     answer session/prompt with a JSON-RPC error
    FAKE_DEVIN_PROMPT_ERROR=exit    die mid-prompt, the way a crashing CLI does
    FAKE_DEVIN_PROMPT_ERROR=silent  never answer (exercises the caller's timeout path)
    FAKE_DEVIN_CRASH_AFTER_CHUNKS=1 die after N message chunks
    FAKE_DEVIN_CANCEL_DELAY_MS=50   wait before answering the prompt so a cancel can land first
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

MODELS = {
    "families": [
        {
            "family_uid": "claude-opus",
            "family_label": "Claude Opus",
            "slug": "claude-opus",
            "aliases": ["opus"],
            "variants": [
                {"model_uid": "claude-opus-high", "label": "Claude Opus High"},
                {"model_uid": "claude-opus-medium", "label": "Claude Opus Medium"},
                {"model_uid": "claude-opus-high-fast", "label": "Claude Opus High Fast"},
                {"model_uid": "claude-opus-medium-fast", "label": "Claude Opus Medium Fast"},
            ],
        },
        {
            "family_uid": "swe-1.6",
            "family_label": "SWE",
            "slug": "swe-1.6",
            "aliases": ["swe"],
            "variants": [
                {"model_uid": "swe-1-6-fast", "label": "SWE 1.6 Fast", "description": "Low latency"},
                {"model_uid": "swe-1-6-none-fast", "label": "SWE 1.6 No Thinking Fast"},
            ],
        },
    ]
}
MODEL_IDS = [m["model_uid"] for family in MODELS["families"] for m in family["variants"]]
PICKER_IDS = ["claude-opus", "claude-opus-fast", "swe-1.6-fast"]
LOGGED_OUT_TEXT = (
    "Not logged in.\n  Credentials path: /tmp/fake/credentials.toml\n"
    "Run `devin auth login` to authenticate.\n"
)


def _logged_in() -> bool:
    return os.environ.get("FAKE_DEVIN_LOGGED_IN") == "1"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_seconds(name: str) -> float:
    try:
        return float(os.environ.get(name, "") or 0.0) / 1000.0
    except ValueError:
        return 0.0


def _control(name: str, default: str = "") -> str:
    """A knob a *running* process can see change: env is fixed at spawn, this file is not.

    ``FAKE_DEVIN_CONTROL`` points at a JSON file; ``{"prompt_error": "rpc"}`` applies to the next
    prompt. A readable file is authoritative — a missing key means the knob is off, not "fall back
    to the environment", so a test can turn a fault back off mid-process.
    """
    path = os.environ.get("FAKE_DEVIN_CONTROL")
    if not path:
        return default
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return default
    return str(data.get(name, "")) if isinstance(data, dict) else default


def _log(entry: dict) -> None:
    path = os.environ.get("FAKE_DEVIN_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


def _frame(message: dict) -> bytes:
    return (json.dumps(message) + "\n").encode("utf-8")


def _send_frame(frame: bytes) -> None:
    # Hermes can terminate the child immediately after reading a reply.
    # Persist the corresponding measurement before releasing the frame.
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()


def _split_into(text: str, count: int) -> list[str]:
    """Cut ``text`` into exactly ``count`` pieces whose concatenation is ``text`` again."""
    count = max(1, min(count, len(text) or 1))
    base, extra = divmod(len(text), count)
    pieces, cursor = [], 0
    for index in range(count):
        size = base + (1 if index < extra else 0)
        pieces.append(text[cursor:cursor + size])
        cursor += size
    return pieces


def _notify(session_id: str, kind: str, text: str, *, pid: int) -> None:
    frame = _frame({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}}},
    })
    _log({"kind": "notify", "t": time.time(), "pid": pid, "sessionId": session_id,
          "sessionUpdate": kind, "bytes": len(frame), "text_len": len(text)})
    _send_frame(frame)


def _acp(argv: list[str], permission_mode: str) -> int:
    model = argv[argv.index("--model") + 1] if "--model" in argv else next((a.split("=", 1)[1] for a in argv if a.startswith("--model=")), "swe-1-6-fast")
    pid = os.getpid()
    delay = _env_seconds("FAKE_DEVIN_CHUNK_DELAY_MS")
    chunk_count = _env_int("FAKE_DEVIN_CHUNKS", 1)
    thought_count = _env_int("FAKE_DEVIN_THOUGHT_CHUNKS", 0)
    tool_call = os.environ.get("FAKE_DEVIN_TOOL_CALL", "").strip()
    prompt_error = os.environ.get("FAKE_DEVIN_PROMPT_ERROR", "").strip()
    crash_after = _env_int("FAKE_DEVIN_CRASH_AFTER_CHUNKS", 0)
    cancel_delay = _env_seconds("FAKE_DEVIN_CANCEL_DELAY_MS")
    session_id = ""
    sessions = 0
    inbox: queue.Queue = queue.Queue()

    def _reader() -> None:
        for raw in sys.stdin:
            inbox.put(raw)
        inbox.put(None)

    def _log_in(raw: str, msg: dict) -> None:
        params = msg.get("params") or {}
        _log({"kind": "rpc_in", "t": time.time(), "pid": pid, "rid": msg.get("id"), "method": msg.get("method"),
              "bytes": len(raw.encode("utf-8")), "sessionId": params.get("sessionId") or session_id})

    def _await_cancelable(seconds: float) -> dict | None:
        """Wait up to ``seconds``; return the cancel params if ``session/cancel`` arrives first."""
        deadline = time.time() + seconds
        while True:
            try:
                raw = inbox.get_nowait()
            except queue.Empty:
                # Poll instead of ``get(timeout=...)``: a Condition wait quantises to the ~15.6 ms
                # Windows tick, which would turn a requested 5 ms delay into ~16 ms.
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                time.sleep(min(0.001, remaining))
                continue
            if raw is None:
                inbox.put(None)  # keep the end-of-input sentinel for the main loop
                return None
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            _log_in(raw, msg)
            if msg.get("method") == "session/cancel":
                return msg.get("params") or {}
            _log({"kind": "ignored_mid_prompt", "t": time.time(), "pid": pid, "method": msg.get("method")})

    def _await_response(request_id: object, timeout: float = 5.0) -> dict:
        """Wait for the client's answer to one server->client request (a permission prompt)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                raw = inbox.get_nowait()
            except queue.Empty:
                time.sleep(0.001)
                continue
            if raw is None:
                inbox.put(None)
                return {}
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            _log_in(raw, msg)
            if msg.get("id") == request_id:
                return msg
        return {}

    threading.Thread(target=_reader, daemon=True).start()
    _log({"kind": "process", "event": "start", "t": time.time(), "pid": pid, "argv": argv, "model": model})
    while True:
        raw = inbox.get()
        if raw is None:
            break
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        method, request_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        _log_in(raw, msg)
        if method == "initialize":
            frame = _frame({"jsonrpc": "2.0", "id": request_id,
                                "result": {"protocolVersion": 1, "agentCapabilities": {}}})
            _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                  "method": method, "bytes": len(frame)})
            _send_frame(frame)
        elif method == "session/new":
            sessions += 1
            session_id = f"fake-session-{pid}-{sessions}"
            option = {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": model,
                "options": [{"value": m, "name": m} for m in MODEL_IDS],
            }
            frame = _frame({"jsonrpc": "2.0", "id": request_id,
                                "result": {"sessionId": session_id, "configOptions": [option]}})
            _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                  "method": method, "bytes": len(frame), "sessionId": session_id})
            _send_frame(frame)
        elif method == "session/set_config_option":
            model = str(params.get("value") or model)
            _log({"set_config_option": params, "pid": pid, "t": time.time()})
            frame = _frame({"jsonrpc": "2.0", "id": request_id, "result": {}})
            _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                  "method": method, "bytes": len(frame)})
            _send_frame(frame)
        elif method == "session/cancel":
            # Cancelling outside a prompt: ACP sends nothing back, the turn is already gone.
            _log({"kind": "cancelled", "t": time.time(), "pid": pid, "sessionId": params.get("sessionId"),
                  "during": "idle"})
        elif method == "session/prompt":
            session_id = params.get("sessionId") or session_id
            # Read per prompt: a resident process cannot see an env change, a control file it can.
            prompt_error = _control("prompt_error", os.environ.get("FAKE_DEVIN_PROMPT_ERROR", "").strip())
            tool_call = _control("tool_call", tool_call)
            crash_after = int(_control("crash_after_chunks", str(crash_after)) or 0)
            echo = _control("echo", os.environ.get("FAKE_DEVIN_ECHO", "").strip())
            prompt_text = " ".join(str(p.get("text") or "") for p in params.get("prompt") or [] if isinstance(p, dict))
            _log({"prompt": prompt_text, "model": model, "pid": pid, "t": time.time(),
                  "sessionId": params.get("sessionId") or session_id})
            if not _logged_in():
                frame = _frame({"jsonrpc": "2.0", "id": request_id,
                                    "error": {"code": -32000, "message": "Please log in to use Devin."}})
                _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                      "method": method, "bytes": len(frame), "error": "auth_required"})
                _send_frame(frame)
                continue
            cancel: dict | None = None
            if cancel_delay:
                cancel = _await_cancelable(cancel_delay)
            if cancel is None and prompt_error == "rpc":
                frame = _frame({"jsonrpc": "2.0", "id": request_id,
                                    "error": {"code": -32000, "message": "Devin rejected the prompt."}})
                _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                      "method": method, "bytes": len(frame), "error": "rpc"})
                _send_frame(frame)
                continue
            if cancel is None and prompt_error == "silent":
                continue
            permission_kind = _control("permission_kind", "")
            if permission_kind:
                permission_id = f"perm-{request_id}"
                _send_frame(_frame({
                    "jsonrpc": "2.0", "id": permission_id, "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"title": f"{permission_kind} something", "kind": permission_kind},
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "allow-always", "name": "Always allow", "kind": "allow_always"},
                            {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                        ],
                    },
                }))
                answer = _await_response(permission_id)
                outcome = (answer.get("result") or {}).get("outcome") or {}
                _log({"kind": "permission", "t": time.time(), "pid": pid, "sessionId": session_id,
                      "requested": permission_kind, "outcome": outcome.get("outcome") or "no_answer",
                      "optionId": outcome.get("optionId") or ""})

            if tool_call:
                text = f"<tool_call>{tool_call}</tool_call>"
            elif echo:
                tail = prompt_text.rsplit("User:\n", 1)[-1].strip().split("\n")[0]
                text = f"pong from {model}: {(tail or prompt_text.strip())[:60]}"
            else:
                text = f"pong from {model}"
            text = _control("response_text", "") or text
            if os.getenv("FAKE_DEVIN_ECHO_MODE") == "1":
                text = json.dumps({
                    "mode": permission_mode,
                    "pid": pid,
                    "matches_prompt": permission_mode in prompt_text,
                })
            if _control("stale_chunk", ""):
                _notify("stale-session", "agent_message_chunk", "stale", pid=pid)
            thought_chunks = _split_into(f"thinking about {model}", thought_count) if thought_count > 0 else []
            message_chunks = _split_into(text, chunk_count)
            pairs = [("agent_thought_chunk", piece) for piece in thought_chunks]
            pairs += [("agent_message_chunk", piece) for piece in message_chunks]
            if _control("interleave", ""):
                # Alternate thought and message chunks, the way an agent that thinks while it writes does.
                interleaved: list[tuple[str, str]] = []
                for index in range(max(len(thought_chunks), len(message_chunks))):
                    if index < len(thought_chunks):
                        interleaved.append(("agent_thought_chunk", thought_chunks[index]))
                    if index < len(message_chunks):
                        interleaved.append(("agent_message_chunk", message_chunks[index]))
                pairs = interleaved
            if _control("empty_chunk", ""):
                pairs.insert(0, ("agent_message_chunk", ""))
            message_seen = 0
            for kind, piece in pairs:
                if cancel is not None:
                    break
                if delay:
                    cancel = _await_cancelable(delay)
                    if cancel is not None:
                        break
                _notify(session_id, kind, piece, pid=pid)
                if kind != "agent_message_chunk" or not piece:
                    continue
                message_seen += 1
                index = message_seen - 1
                if crash_after and index + 1 >= crash_after:
                    _log({"kind": "exit", "t": time.time(), "pid": pid, "reason": "crash_after_chunk"})
                    return 1
            if cancel is not None:
                frame = _frame({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "cancelled"}})
                _log({"kind": "cancelled", "t": time.time(), "pid": pid, "sessionId": session_id,
                      "during": "prompt"})
                _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                      "method": method, "bytes": len(frame), "stopReason": "cancelled"})
                _send_frame(frame)
                continue
            if prompt_error == "exit":
                _log({"kind": "exit", "t": time.time(), "pid": pid, "reason": "prompt_error_exit"})
                return 1
            if delay:
                cancel = _await_cancelable(delay)
            if cancel is not None:
                frame = _frame({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "cancelled"}})
                _log({"kind": "cancelled", "t": time.time(), "pid": pid, "sessionId": session_id,
                      "during": "prompt"})
                _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                      "method": method, "bytes": len(frame), "stopReason": "cancelled"})
                _send_frame(frame)
                continue
            frame = _frame({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})
            _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                  "method": method, "bytes": len(frame), "sessionId": params.get("sessionId") or session_id})
            _send_frame(frame)
        elif request_id is not None:
            frame = _frame({"jsonrpc": "2.0", "id": request_id,
                                "error": {"code": -32601, "message": f"unknown method {method}"}})
            _log({"kind": "rpc_out", "t": time.time(), "pid": pid, "rid": request_id,
                  "method": method, "bytes": len(frame), "error": "unknown_method"})
            _send_frame(frame)
    _log({"kind": "exit", "t": time.time(), "pid": pid, "reason": "stdin_closed"})
    return 0


def main(argv: list[str]) -> int:
    # The real CLI takes global options before the subcommand (``devin --permission-mode X acp``),
    # so the fake accepts and records them, then dispatches on the subcommand that remains.
    raw = list(argv)
    permission_mode = ""
    stripped: list[str] = []
    index = 0
    while index < len(raw):
        argument = raw[index]
        if argument == "--permission-mode" and index + 1 < len(raw):
            permission_mode = raw[index + 1]
            index += 2
            continue
        if argument.startswith("--permission-mode="):
            permission_mode = argument.split("=", 1)[1]
            index += 1
            continue
        stripped.append(argument)
        index += 1
    _log({"kind": "cli", "cli": stripped[:2], "launch_argv": raw, "permission_mode": permission_mode,
          "has_gh_token": "GH_TOKEN" in os.environ, "t": time.time(), "pid": os.getpid()})
    argv = stripped
    if argv[:2] == ["auth", "status"]:
        sys.stdout.write("Logged in as tester@example.com\n  Credentials path: /tmp/fake/credentials.toml\n" if _logged_in() else LOGGED_OUT_TEXT)
        return 0
    if argv[:2] == ["models", "list"]:
        if not _logged_in():
            sys.stdout.write("Error: Not logged in. Run `devin auth login` to authenticate.\n")
            return 0
        if "json" in argv:
            sys.stdout.write(json.dumps(MODELS) + "\n")
        else:
            sys.stdout.write("Available models\n\n")
            for family in MODELS["families"]:
                sys.stdout.write(f"{family['family_label']} ({family['slug']})\n")
                for m in family["variants"]:
                    sys.stdout.write(f"  {m['model_uid']:<36} {m['label']}\n")
        return 0
    if argv[:1] == ["acp"]:
        return _acp(argv, permission_mode)
    sys.stderr.write(f"fake devin: unsupported arguments {argv!r}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
