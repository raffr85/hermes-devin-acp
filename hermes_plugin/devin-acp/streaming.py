"""Adapt live ACP updates to chat completion chunks."""

from __future__ import annotations

import contextvars
import queue
import threading
import time
from typing import Any

from .resident import CANCEL_GRACE_SECONDS


def stream_completion(
    self,
    *,
    messages: list[dict[str, Any]],
    tools: Any = None,
    model: str | None = None,
    timeout: Any = None,
    tool_choice: Any = None,
    **_: Any,
) -> Any:
    """Yield ``session/update`` chunks as they arrive, then one final chunk with the tool calls.

    Hermes' own ``_should_stream()`` refuses ``acp://`` providers, so the Desktop surface still
    takes the buffered path; this serves callers that ask for ``stream=True`` directly. The
    final chunk carries no text, because the text was already streamed — nothing is shown
    twice. Without the resident transport there is nothing to stream from, so the buffered
    path answers instead.
    """
    from types import SimpleNamespace

    from agent.acp_client import _effective_timeout, _format_messages_as_prompt
    from agent.acp_openai_bridge import extract_tool_calls_from_text

    prompt_text = _format_messages_as_prompt(messages, model=model, tools=tools, tool_choice=tool_choice)
    events: queue.Queue = queue.Queue()
    timings: dict[str, float] = {}
    started = time.monotonic()
    self.last_stream_timings = timings

    def sink(kind: str, text: str) -> None:
        elapsed = time.monotonic() - started
        if kind == "agent_thought_chunk":
            timings.setdefault("first_thought", elapsed)
        elif kind == "agent_message_chunk":
            timings.setdefault("first_message", elapsed)
        events.put(("chunk", kind, text))

    cancelled = threading.Event()
    conversation = self._request_state.conversation

    def worker() -> None:
        state = self._request_state
        state.messages, state.tools = messages, tools
        state.tool_choice, state.conversation = tool_choice, conversation
        state.cancelled, state.on_update = cancelled, sink
        try:
            seconds = _effective_timeout(timeout)
            if getattr(self, "_timeout_cap", None) is not None:
                seconds = min(seconds, self._timeout_cap)
            text, reasoning = self._run_prompt(
                prompt_text,
                timeout_seconds=seconds,
                model=model,
            )
            events.put(("done", text, reasoning))
        except BaseException as exc:  # noqa: BLE001 - handed to the stream consumer
            events.put(("error", exc))
        finally:
            self._request_state.__dict__.clear()

    thread = threading.Thread(target=contextvars.copy_context().run, args=(worker,), daemon=True)

    def chunks() -> Any:
        # Hold a possible XML or JSON tool block until Hermes can parse it.
        # A literal prefix such as "<tool" must survive end of stream.
        marker = "<tool_call>"
        pending = ""
        emitted = ""
        buffering = False
        while True:
            item = events.get()
            if item[0] == "chunk":
                kind, text = item[1], item[2]
                is_thought = kind == "agent_thought_chunk"
                if not is_thought:
                    if buffering:
                        continue
                    pending += text
                    boundary = min(
                        (
                            i
                            for i, c in enumerate(pending)
                            if c == "{"
                            or (
                                c == "<" and (pending.startswith(marker, i) or marker.startswith(pending[i:]))
                            )
                        ),
                        default=len(pending),
                    )
                    text, pending = pending[:boundary], pending[boundary:]
                    buffering = pending.startswith(("{", marker))
                    if not text:
                        continue
                    emitted += text
                delta = SimpleNamespace(
                    role=None,
                    content=None if is_thought else text,
                    tool_calls=None,
                    reasoning_content=text if is_thought else None,
                    reasoning=text if is_thought else None,
                )
                yield SimpleNamespace(
                    choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)],
                    model=model,
                    usage=None,
                )
            elif item[0] == "error":
                raise item[1]
            else:
                timings["completed"] = time.monotonic() - started
                parsed, cleaned = extract_tool_calls_from_text(item[1])
                if pending:
                    # Preserve literal JSON and spaces. Never replay a parsed tool block.
                    remainder = item[1][len(emitted):] if not parsed else cleaned.removeprefix(emitted.strip())
                    if remainder:
                        delta = SimpleNamespace(
                            role=None,
                            content=remainder,
                            tool_calls=None,
                            reasoning_content=None,
                            reasoning=None,
                        )
                        yield SimpleNamespace(
                            choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)],
                            model=model,
                            usage=None,
                        )
                tool_calls = [
                    SimpleNamespace(
                        index=index,
                        id=call.id,
                        type="function",
                        function=SimpleNamespace(name=call.function.name, arguments=call.function.arguments),
                    )
                    for index, call in enumerate(parsed)
                ]
                delta = SimpleNamespace(
                    role="assistant",
                    content=None,
                    tool_calls=tool_calls or None,
                    reasoning_content=None,
                    reasoning=None,
                )
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            index=0, delta=delta, finish_reason="tool_calls" if tool_calls else "stop"
                        )
                    ],
                    model=model,
                    usage=None,
                )
                yield SimpleNamespace(
                    choices=[],
                    model=model,
                    usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0),
                )
                return

    def stream():
        thread.start()
        try:
            yield from chunks()
        finally:
            cancelled.set()
            thread.join(timeout=CANCEL_GRACE_SECONDS + 0.5)

    return stream()
