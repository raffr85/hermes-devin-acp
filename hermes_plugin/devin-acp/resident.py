"""Bounded process pool and ACP stdio transport."""

from __future__ import annotations

import atexit
import collections
import contextlib
import itertools
import json
import os
import queue
import subprocess
import threading
import time
from typing import Any

from .permissions import launch_policy
from .sessions import _sessions

RESIDENT_ENV_VAR = "HERMES_DEVIN_ACP_RESIDENT"
IDLE_TIMEOUT_ENV_VAR = "HERMES_DEVIN_ACP_IDLE_TIMEOUT"
MAX_PROCESSES_ENV_VAR = "HERMES_DEVIN_ACP_MAX_PROCESSES"
DEFAULT_IDLE_TIMEOUT_SECONDS = 900.0
DEFAULT_MAX_PROCESSES = 4
_generations = itertools.count(1)
RESIDENT_INIT_TIMEOUT_SECONDS = 30.0
#: How long a cancelled turn may take to acknowledge before the process is retired.
CANCEL_GRACE_SECONDS = 2.0
#: ACP v1 handshake, kept local so the plugin depends on no private Hermes constant.
INITIALIZE_PARAMS: dict[str, Any] = {
    "protocolVersion": 1,
    "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
    "clientInfo": {"name": "hermes-agent", "title": "Hermes Agent", "version": "0.0.0"},
}


def resident_enabled() -> bool:
    """The resident transport is opt-in: unset keeps Hermes' spawn-per-turn path."""
    return os.getenv(RESIDENT_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if 0 <= value < float("inf") else default


def idle_timeout_seconds() -> float:
    """How long a resident process may sit unused before the next request reaps it."""
    return _env_number(IDLE_TIMEOUT_ENV_VAR, DEFAULT_IDLE_TIMEOUT_SECONDS)


def max_processes() -> int:
    """Upper bound on live resident processes; the least recently used is closed past it."""
    return max(1, int(_env_number(MAX_PROCESSES_ENV_VAR, DEFAULT_MAX_PROCESSES)))


def resident_key(client: Any) -> tuple[Any, ...]:
    """The client owns the fixed command and raw arguments. Never copy them into the pool key."""
    state = client._request_state
    policy = state.policy or launch_policy()
    return (client._resident_owner, policy, state.model, client._acp_cwd)


def _decode_frame(line: str) -> dict[str, Any]:
    try:
        message = json.loads(line)
        return message if isinstance(message, dict) else {}
    except ValueError:
        return {"raw": line.rstrip("\n")}


def _pump(stream: Any, sink: Any) -> None:
    for line in stream or ():
        sink(line)


class ResidentACPConnection:
    """One long-lived ``devin acp`` child: spawned and initialized once, then reused.

    The pool grants exclusive use for a complete turn, including error recovery.
    """

    def __init__(self, client: Any, key: tuple, deadline: float) -> None:
        self.client = client
        self.key = key
        self.proc = client._spawn()
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        self._ids = itertools.count(1)
        for stream, sink in (
            (self.proc.stdout, lambda line: self._inbox.put(_decode_frame(line))),
            (self.proc.stderr, lambda line: self._stderr_tail.append(line.rstrip("\n"))),
        ):
            threading.Thread(target=_pump, args=(stream, sink), daemon=True).start()
        self.generation = next(_generations)
        self.last_used = time.monotonic()
        self.healthy = True
        self.reason = ""
        self.last_request_id: int | None = None
        try:
            self.request(
                "initialize",
                INITIALIZE_PARAMS,
                deadline=min(deadline, time.monotonic() + RESIDENT_INIT_TIMEOUT_SECONDS),
            )
        except BaseException:
            self.close()
            raise
        # Only now is the connection usable; stamping earlier would let a slow handshake count as
        # idle time and get the fresh process reaped by the very turn that created it.
        self.touch()

    # -- lifecycle ------------------------------------------------------
    def alive(self) -> bool:
        """Reusable: still running and never poisoned by a timeout or a crash."""
        return self.healthy and self.proc.poll() is None

    def idle_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.last_used)

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def poison(self, reason: str) -> None:
        """The process's state is unknown (timeout, crash, cancel): it must not serve another turn."""
        self.healthy = False
        self.reason = reason
        self.client._terminate_process(self.proc)

    def _cancel_permission(self, message: dict[str, Any]) -> bool:
        # A request in the other direction may have the same ID as our prompt.
        # It needs Hermes' cancellation even during recovery or on a stale session.
        if message.get("method") != "session/request_permission":
            return False
        self.client._handle_server_message(
            message, process=self.proc, cwd=self.client._acp_cwd, text_parts=None,
            reasoning_parts=None, allow_file_requests=False,
        )
        return True

    def await_cancel_ack(self, grace_seconds: float = CANCEL_GRACE_SECONDS) -> bool:
        """Wait for the agent to answer the cancelled request, so the cancel is actually delivered.

        ``cancel`` is cooperative: terminating the child straight after writing the notification
        races it, and the agent never sees it. The wait is bounded and only happens on a turn that
        already timed out.
        """
        if self.last_request_id is None or self.proc.poll() is not None:
            return False
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                message = self._inbox.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                if self._cancel_permission(message):
                    continue
            except (OSError, ValueError):  # Closed pipe. Recovery still needs to retire the process.
                return False
            if "method" not in message and message.get("id") == self.last_request_id and (
                "result" in message or "error" in message
            ):
                return True
        return False

    def cancel(self, session_id: str) -> None:
        """Ask the agent to stop a turn, the ACP way: a ``session/cancel`` notification."""
        if not session_id or self.proc.stdin is None or self.proc.poll() is not None:
            return
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    }
                )
                + "\n"
            )
            self.proc.stdin.flush()

    def close(self) -> None:
        self.healthy = False
        self.client._release_process(self.proc)

    # -- wire -----------------------------------------------------------
    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float,
        text_parts: list[str] | None = None,
        reasoning_parts: list[str] | None = None,
        allow_file_requests: bool = True,
        on_update: Any = None,
    ) -> Any:
        """Send one request and return its result, consuming the notifications it triggers."""
        cancelled = self.client._request_state.cancelled
        if time.monotonic() >= deadline or (cancelled and cancelled.is_set()):
            raise TimeoutError("Devin ACP turn cancelled or expired")
        request_id = next(self._ids)
        self.last_request_id = request_id
        try:
            self.proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n"
            )
            self.proc.stdin.flush()
        except OSError as exc:  # the CLI stopped reading: EPIPE, or EINVAL on a Windows pipe
            if not isinstance(exc, BrokenPipeError) and getattr(exc, "errno", None) != 22:
                raise
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=5)
            if self.proc.poll() is None:
                raise
        while time.monotonic() < deadline and self.proc.poll() is None:
            if cancelled and cancelled.is_set():
                raise TimeoutError("Devin ACP stream cancelled")
            try:
                message = self._inbox.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._cancel_permission(message):
                continue
            incoming = message.get("params")
            if (
                isinstance(incoming, dict)
                and incoming.get("sessionId")
                and incoming["sessionId"] != params.get("sessionId")
            ):
                continue
            if message.get("method") == "session/update" and (
                method != "session/prompt" or not isinstance(incoming, dict)
                or incoming.get("sessionId") != params.get("sessionId")
            ):
                continue
            if on_update is not None and message.get("method") == "session/update":
                # Hand the chunk to the stream consumer *now*, before the turn's result exists.
                raw_params = message.get("params")
                raw_update = raw_params.get("update") if isinstance(raw_params, dict) else None
                raw_content = raw_update.get("content") if isinstance(raw_update, dict) else None
                chunk = str(raw_content.get("text") or "") if isinstance(raw_content, dict) else ""
                if chunk:
                    kind = str(raw_update.get("sessionUpdate") or "") if isinstance(raw_update, dict) else ""
                    if kind in ("agent_message_chunk", "agent_thought_chunk"):
                        on_update(kind, chunk)
            if (
                self.client._handle_server_message(
                    message,
                    process=self.proc,
                    cwd=self.client._acp_cwd,
                    text_parts=text_parts,
                    reasoning_parts=reasoning_parts,
                    allow_file_requests=allow_file_requests,
                )
                or message.get("id") != request_id
            ):
                continue
            if "error" in message:
                raise RuntimeError(self.client._request_error(method, message.get("error") or {}))
            return message.get("result")
        if self.proc.poll() is not None:
            stderr_text = "\n".join(self._stderr_tail).strip()
            if (vendor_error := self.client.early_exit_error(stderr_text)) is not None:
                raise RuntimeError(vendor_error)
            raise RuntimeError(
                f"{self.client.label} process exited early: {stderr_text or f'exit code {self.proc.returncode}'}"
            )
        raise TimeoutError(f"Timed out waiting for {self.client.label} response to {method}.")


_residents: dict[tuple[Any, ...], ResidentACPConnection] = {}
_residents_lock = threading.Condition()
_busy: set[tuple] = set()


def _retire(key: tuple) -> None:
    connection = _residents.pop(key)
    _sessions.discard(key)
    connection.close()


@contextlib.contextmanager
def resident_turn(client: Any, deadline: float):
    """Reserve capacity before spawning. Only idle connections are eviction candidates."""
    key = resident_key(client)
    epoch = client._close_epoch
    with _residents_lock:
        while True:
            remaining = deadline - time.monotonic()
            cancelled = client._request_state.cancelled
            if epoch != client._close_epoch or (cancelled and cancelled.is_set()):
                raise RuntimeError("Devin ACP turn cancelled")
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for an available Devin ACP process")
            limit = idle_timeout_seconds()
            for known, connection in list(_residents.items()):
                if known not in _busy and (not connection.alive() or connection.idle_seconds() >= limit):
                    _retire(known)
            if key not in _busy:
                cap = max_processes()
                while key not in _residents and len(_busy | _residents.keys()) >= cap:
                    idle = _residents.keys() - _busy
                    if not idle:
                        break
                    _retire(min(idle, key=lambda k: _residents[k].last_used))
                if key in _residents or len(_busy | _residents.keys()) < cap:
                    _busy.add(key)
                    connection = _residents.get(key)
                    break
            _residents_lock.wait(min(remaining, 0.1))
    try:
        if connection is None:
            connection = ResidentACPConnection(client, key, deadline)
            with _residents_lock:
                if epoch != client._close_epoch:
                    connection.close()
                    raise RuntimeError("Devin ACP client closed during initialization")
                _residents[key] = connection
        yield connection
    finally:
        with _residents_lock:
            if key in _residents:
                connection.touch()
                if not connection.alive():
                    _retire(key)
            else:
                _sessions.discard(key)
            _busy.discard(key)
            _residents_lock.notify_all()


def close_residents(client: Any | None = None) -> int:
    """Explicit stop may interrupt this client's active turns, never another client's."""
    with _residents_lock:
        if client is not None:
            client._close_epoch += 1
        doomed = [key for key in _residents if client is None or key[0] is client._resident_owner]
        for key in doomed:
            _retire(key)
        _residents_lock.notify_all()
        return len(doomed)


def resident_count() -> int:
    """Live resident processes; used by the tests and by diagnostics."""
    with _residents_lock:
        return sum(1 for connection in _residents.values() if connection.alive())


def diagnostics() -> dict[str, Any]:
    """Recovery, invalidation and reaping state — never prompt text, never credentials."""
    with _residents_lock:
        processes = [
            {
                "pid": connection.proc.pid,
                "generation": connection.generation,
                "healthy": connection.healthy,
                "reason": connection.reason,
                "idle_seconds": round(connection.idle_seconds(), 3),
            }
            for connection in _residents.values()
        ]
    return {
        "processes": processes,
        "sessions": _sessions.snapshot(),
        "limits": {"max_processes": max_processes(), "idle_timeout_seconds": idle_timeout_seconds()},
    }


SESSION_REUSE_ENV_VAR = "HERMES_DEVIN_ACP_SESSION_REUSE"


def session_reuse_enabled() -> bool:
    """Session reuse is opt-in, and only means anything on top of the resident transport."""
    return resident_enabled() and os.getenv(SESSION_REUSE_ENV_VAR, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


atexit.register(close_residents)
