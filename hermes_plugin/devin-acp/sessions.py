"""Transcript matching, delta rendering and bounded ACP session state."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any

SESSION_REUSE_LIMIT = 4
_PERMANENT_INVALIDATIONS = frozenset(
    {
        "connection_generation_changed",
        "model_changed",
        "tools_changed",
        "cwd_changed",
        "state:invalid",
        "state:closed",
    }
)


def message_text(message: dict[str, Any]) -> str:
    """The text of one chat message, whatever shape its content arrived in."""
    return _delta_text(message.get("content"))


def message_tool_calls(message: dict[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """``(id, name, arguments)`` per tool call on an assistant message, in order."""
    calls: list[tuple[str, str, str]] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        calls.append(
            (str(call.get("id") or ""), str(function.get("name") or ""), str(function.get("arguments") or ""))
        )
    return tuple(calls)


def messages_fingerprint(messages: list[dict[str, Any]] | None) -> tuple[tuple[str, str, tuple, str], ...]:
    """Comparable form of the history Hermes sends: role, text, tool calls, tool result id.

    Tool calls and their ids are part of the fingerprint because a tool round trip is exactly the
    part a prefix check on text alone would miss: the assistant's tool call and the tool result
    that answers it must stay paired.
    """
    rows: list[tuple[str, str, tuple, str]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        rows.append(
            (
                str(message.get("role") or "").strip().lower(),
                message_text(message),
                message_tool_calls(message),
                str(message.get("tool_call_id") or ""),
            )
        )
    return tuple(rows)


def system_fingerprint(messages: list[dict[str, Any]] | None) -> tuple[str, ...]:
    """The system instructions in force for this request, so a dynamic change is visible."""
    return tuple(message_text(m) for m in messages or [] if isinstance(m, dict) and m.get("role") == "system")


_DELTA_ROLE_LABELS = {
    "system": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "context": "Context",
}


def _delta_text(content: Any) -> str:
    """Hermes' own content rendering, kept local so a delta imports no private helper.

    ``tests/test_acp_sessions.py`` pins it against ``_format_messages_as_prompt`` from the real
    Hermes checkout, so a drift upstream fails a test instead of silently changing the transcript.
    """
    if content is None:
        return ""
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        inner = content.get("content")
        return inner.strip() if isinstance(inner, str) else json.dumps(content, ensure_ascii=True)
    if isinstance(content, list):
        parts = [
            item if isinstance(item, str) else item["text"].strip()
            for item in content
            if isinstance(item, str)
            or (isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip())
        ]
        return "\n".join(parts).strip()
    return str(content).strip()


def render_delta(tail: list[dict[str, Any]]) -> str:
    """Render the messages a continuing session has not seen, in Hermes' own transcript style.

    Same ``Role:\n<text>`` shape and same closing line as ``_format_messages_as_prompt`` so the
    agent reads a continuation exactly as it read the first prompt; the preamble and tool bridge are
    deliberately absent because the session already holds them.
    """
    blocks: list[str] = []
    for message in tail:
        if not isinstance(message, dict):
            continue
        rendered = _delta_text(message.get("content"))
        if rendered:
            label = _DELTA_ROLE_LABELS.get(str(message.get("role") or "").strip().lower(), "Context")
            blocks.append(f"{label}:\n{rendered}")
    if not blocks:
        return ""
    return (
        "Conversation transcript:\n\n"
        + "\n\n".join(blocks)
        + "\n\nContinue the conversation from the latest user request."
    )


def tools_fingerprint(tools: Any) -> str:
    """Short stable digest of the tool schemas, which the prompt preamble renders."""
    return hashlib.sha256(
        json.dumps(tools or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


@dataclass
class SessionRecord:
    """One ACP session inside a resident process, plus exactly what it has already been told."""

    session_id: str
    model: str
    tools_fingerprint: str
    cwd: str
    generation: int
    sent_history: tuple[tuple[str, str, tuple, str], ...] = ()
    last_response: str = ""
    last_tool_calls: tuple[tuple[str, str, str], ...] = ()
    system_fingerprint: tuple[str, ...] = ()
    continuations: int = 0
    conversation: str = ""
    state: str = "ready"  # ready | in-flight | invalid
    reason: str = ""

    def reply_matches(self, text: str, calls: tuple[tuple[str, str, str], ...]) -> bool:
        """Whether an assistant message in Hermes' history is the reply this session produced."""
        if calls or self.last_tool_calls:
            return tuple(calls) == tuple(self.last_tool_calls)
        return text.strip() == self.last_response.strip()

    def reuse_verdict(
        self,
        *,
        messages: tuple[tuple[str, str, tuple, str], ...],
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        system_fingerprint: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        """Whether this session may answer ``messages`` as a continuation, and why not.

        A continuation is the turn Hermes appends to a history this session already produced: the
        assistant message the session returned (matched by tool calls when it made any, by text
        otherwise), optionally the tool results that answer those calls, and at most one user
        message. Everything else — edits, compression, branches, a changed system instruction or
        tool schema, an uncertain previous turn — opens a fresh session with the full history.
        """
        if self.state != "ready":
            return False, f"state:{self.state}"
        if self.continuations >= SESSION_REUSE_LIMIT:
            return False, "continuation_limit"
        if generation != self.generation:
            return False, "connection_generation_changed"
        if model != self.model:
            return False, "model_changed"
        if tools_fingerprint != self.tools_fingerprint:
            return False, "tools_changed"
        if cwd != self.cwd:
            return False, "cwd_changed"
        if tuple(system_fingerprint) != self.system_fingerprint:
            return False, "system_changed"
        if not self.sent_history:
            return False, "nothing_sent_yet"
        if tuple(messages[: len(self.sent_history)]) != self.sent_history:
            return False, "history_prefix_mismatch"
        tail = list(messages[len(self.sent_history) :])
        if not tail:
            return False, "no_new_messages"
        role, text, calls, _tool_call_id = tail[0]
        if role != "assistant":
            return False, "missing_assistant_echo"
        if not self.reply_matches(text, calls):
            return False, "assistant_reply_mismatch"
        rest = tail[1:]
        index = 0
        while index < len(rest) and rest[index][0] == "tool":
            if not rest[index][1].strip():
                return False, "empty_tool_result"
            index += 1
        if [row[3] for row in rest[:index]] != [call[0] for call in calls]:
            return False, "tool_result_mismatch"
        if index < len(rest):
            if rest[index][0] != "user" or not rest[index][1].strip():
                return False, f"unsupported_tail:{len(rest)}"
            index += 1
        if index != len(rest):
            return False, f"unsupported_tail:{len(rest)}"
        if not rest:
            return False, "nothing_to_send"
        return True, "reuse"


def _state_is_unknown(exc: BaseException) -> bool:
    """Whether a failed turn leaves the session's state unknown, so it must not be reused.

    A JSON-RPC error is a clean answer (the agent is fine); a timeout or a dead child is not — the
    prompt may have run, so the outcome is unknown and the process is retired.
    """
    if isinstance(exc, (TimeoutError, OSError, ValueError)):
        return True
    if isinstance(exc, RuntimeError):
        text = str(exc)
        return "exited early" in text or "exited before the turn" in text
    return False


def _tool_calls_in(response_text: str) -> tuple[tuple[str, str, str], ...]:
    """``(id, name, arguments)`` of the tool calls a raw ACP response asked for."""
    from agent.acp_openai_bridge import extract_tool_calls_from_text

    calls, _cleaned = extract_tool_calls_from_text(response_text or "")
    return tuple((str(call.id), str(call.function.name), str(call.function.arguments)) for call in calls)


class SessionRegistry:
    """The ACP sessions one resident process may continue, and the reasons they are dropped."""

    def __init__(self, limit: int = 4) -> None:
        self.limit = limit
        self._records: dict[tuple[Any, ...], list[SessionRecord]] = {}
        self._lock = threading.Lock()

    def claim(
        self,
        *,
        key: tuple[Any, ...],
        messages: tuple[tuple[str, str, tuple, str], ...],
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        system_fingerprint: tuple[str, ...] = (),
        conversation: str = "",
    ) -> tuple[SessionRecord | None, str]:
        """Mark a reusable session in-flight, or report why none could be used."""
        with self._lock:
            records = self._records.get(key, [])
            for record in records:
                if record.conversation != conversation:
                    continue
                verdict, reason = record.reuse_verdict(
                    messages=messages,
                    model=model,
                    tools_fingerprint=tools_fingerprint,
                    cwd=cwd,
                    generation=generation,
                    system_fingerprint=system_fingerprint,
                )
                if verdict:
                    record.state = "in-flight"
                    return record, "reuse"
                if reason in _PERMANENT_INVALIDATIONS:
                    record.state, record.reason = "invalid", reason
            return None, "no_reusable_session"

    def register(
        self,
        *,
        key: tuple[Any, ...],
        session_id: str,
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        messages: tuple[tuple[str, str, tuple, str], ...],
        response: str,
        tool_calls: tuple[tuple[str, str, str], ...] = (),
        system_fingerprint: tuple[str, ...] = (),
        conversation: str = "",
    ) -> SessionRecord:
        """Remember a freshly opened session together with the history it was given."""
        record = SessionRecord(
            session_id=session_id,
            model=model,
            tools_fingerprint=tools_fingerprint,
            cwd=cwd,
            conversation=conversation,
            generation=generation,
            sent_history=messages,
            last_response=response,
            last_tool_calls=tool_calls,
            system_fingerprint=system_fingerprint,
            state="ready",
        )
        with self._lock:
            records = [
                existing
                for existing in self._records.get(key, [])
                if existing.session_id != session_id and existing.conversation != conversation
            ]
            records.append(record)
            del records[: max(0, len(records) - self.limit)]
            self._records[key] = records
        return record

    def complete(
        self,
        record: SessionRecord,
        *,
        messages: tuple[tuple[str, str, tuple, str], ...],
        response: str,
        tool_calls: tuple[tuple[str, str, str], ...] = (),
    ) -> None:
        """A continued turn finished cleanly: the session now covers ``messages`` and this reply."""
        with self._lock:
            record.continuations += 1
            record.sent_history = messages
            record.last_response = response
            record.last_tool_calls = tool_calls
            record.state = "ready"

    def fail(self, record: SessionRecord, reason: str) -> None:
        """The turn failed: the session's state is unknown, so it must not be reused."""
        with self._lock:
            record.state, record.reason = "invalid", reason

    def discard(self, key: tuple) -> None:
        with self._lock:
            self._records.pop(key, None)

    def invalidate(self, *, key: tuple[Any, ...] | None = None, reason: str = "manual") -> int:
        """Drop every record for ``key`` (or all of them); returns how many were invalidated."""
        with self._lock:
            keys = [key] if key is not None else list(self._records)
            dropped = 0
            for known in keys:
                for record in self._records.get(known, []):
                    if record.state != "invalid":
                        dropped += 1
                    record.state, record.reason = "invalid", reason
            return dropped

    def snapshot(self) -> list[dict[str, Any]]:
        """Diagnostics: one row per known session, without any prompt text."""
        with self._lock:
            return [
                {"state": record.state, "reason": record.reason, "turns": record.continuations + 1}
                for records in self._records.values()
                for record in records
            ]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


_sessions = SessionRegistry()


def session_registry() -> SessionRegistry:
    return _sessions
