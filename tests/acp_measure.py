"""Summarise a fake-ACP event log into the counts and intervals the latency work reports.

``tests/fake_devin.py`` appends one JSON object per line while it speaks ACP: process start/exit,
every frame it receives (``rpc_in``), every frame it sends (``rpc_out``), and every notification.
Everything here is a pure function of those events, so the numbers are reproducible and the unit
tests need no sleeping, no subprocess and no clock.

Interval definitions (all mock-side, in milliseconds, measured from the event that starts them):

``spawn_to_initialize``        process start → this process receives ``initialize``
``initialize_to_session_new``  mock answers ``initialize`` → receives ``session/new``
``session_new_to_prompt``      mock answers ``session/new`` → receives ``session/prompt``
``prompt_to_first_thought``    receives ``session/prompt`` → first ``agent_thought_chunk``
``prompt_to_first_message``    receives ``session/prompt`` → first ``agent_message_chunk``
``prompt_to_completion``       receives ``session/prompt`` → answers ``session/prompt``

They are mock-side because that is the only clock both sides share; the caller's own wall-clock
time (spawn → Hermes return) is measured by the test with ``time.perf_counter``.

Usage::

    python -m tests.acp_measure <log.jsonl> [--json]
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Iterable

INTERVAL_NAMES = (
    "spawn_to_initialize",
    "initialize_to_session_new",
    "session_new_to_prompt",
    "prompt_to_first_thought",
    "prompt_to_first_message",
    "prompt_to_completion",
)
COUNTED_METHODS = ("initialize", "session/new", "session/set_config_option", "session/prompt")


def read_events(path) -> list[dict]:
    """Every logged event, in append order. Unparseable lines are skipped, never guessed at."""
    events: list[dict] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def percentile(values: Iterable[float], fraction: float) -> float | None:
    """The ``fraction`` quantile with linear interpolation; ``None`` for no samples."""
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds * 1000.0, 3)


def _requests(events: list[dict]) -> list[dict]:
    """One row per answered ``session/prompt``, with its intervals and byte counts.

    The handshake timestamps are consumed by the first prompt that follows them, so a process
    that serves several turns (the resident transport) reports the spawn/initialize intervals
    once and leaves them empty for the later turns, instead of attributing them again.
    """
    rows: list[dict] = []
    for pid in dict.fromkeys(event.get("pid") for event in events):
        group = [event for event in events if event.get("pid") == pid]
        started = next((event["t"] for event in group if event.get("kind") == "process"), None)
        initialize_in = initialize_answered = session_new_in = session_new_answered = None
        pending: dict | None = None
        for event in group:
            kind, method = event.get("kind"), event.get("method")
            if kind == "rpc_in" and method == "initialize":
                initialize_in, initialize_answered = event["t"], None
            elif kind == "rpc_out" and method == "initialize":
                initialize_answered = event["t"]
            elif kind == "rpc_in" and method == "session/new":
                session_new_in, session_new_answered = event["t"], None
            elif kind == "rpc_out" and method == "session/new":
                session_new_answered = event["t"]
            elif kind == "rpc_in" and method == "session/prompt":
                pending = {
                    "pid": pid,
                    "sessionId": event.get("sessionId") or "",
                    "prompt_rid": event.get("rid"),
                    "started": event["t"],
                    "first_thought": None,
                    "first_message": None,
                    "completed": None,
                    "bytes_in": int(event.get("bytes") or 0),
                    "bytes_out": 0,
                    "spawn_to_initialize": None if started is None or initialize_in is None
                    else initialize_in - started,
                    "initialize_to_session_new": None if initialize_answered is None or session_new_in is None
                    else session_new_in - initialize_answered,
                    "session_new_to_prompt": None if session_new_answered is None
                    else event["t"] - session_new_answered,
                }
                initialize_in = initialize_answered = session_new_in = session_new_answered = None
            elif pending is not None and kind == "notify":
                if event.get("sessionUpdate") == "agent_thought_chunk" and pending["first_thought"] is None:
                    pending["first_thought"] = event["t"]
                elif event.get("sessionUpdate") == "agent_message_chunk" and pending["first_message"] is None:
                    pending["first_message"] = event["t"]
                pending["bytes_out"] += int(event.get("bytes") or 0)
            elif pending is not None and kind == "rpc_in":
                pending["bytes_in"] += int(event.get("bytes") or 0)
            elif pending is not None and kind == "rpc_out" and str(event.get("rid")) == str(pending["prompt_rid"]):
                pending["completed"] = event["t"]
                pending["bytes_out"] += int(event.get("bytes") or 0)
                rows.append({
                    **{key: value for key, value in pending.items() if key not in {"started", "completed"}},
                    "prompt_to_first_thought": None if pending["first_thought"] is None
                    else pending["first_thought"] - pending["started"],
                    "prompt_to_first_message": None if pending["first_message"] is None
                    else pending["first_message"] - pending["started"],
                    "prompt_to_completion": None if pending["completed"] is None
                    else pending["completed"] - pending["started"],
                })
                pending = None
    return rows

def summarize(events: Iterable[dict]) -> dict:
    """Counts, byte totals, per-request rows, and the p50/p95 of every measured interval."""
    events = list(events)
    rows = _requests(events)
    counts = {"spawn": sum(1 for event in events if event.get("kind") == "process")}
    for method in COUNTED_METHODS:
        counts[method] = sum(1 for event in events if event.get("kind") == "rpc_in" and event.get("method") == method)
    counts["message_chunks"] = sum(1 for event in events if event.get("sessionUpdate") == "agent_message_chunk")
    counts["thought_chunks"] = sum(1 for event in events if event.get("sessionUpdate") == "agent_thought_chunk")
    counts["cancelled"] = sum(1 for event in events if event.get("kind") == "cancelled")
    intervals: dict[str, dict] = {}
    for name in INTERVAL_NAMES:
        samples = [row[name] for row in rows if row.get(name) is not None]
        intervals[name] = {
            "n": len(samples),
            "p50_ms": _ms(percentile(samples, 0.5)),
            "p95_ms": _ms(percentile(samples, 0.95)),
            "min_ms": _ms(min(samples)) if samples else None,
            "max_ms": _ms(max(samples)) if samples else None,
        }
    requests = []
    for row in rows:
        requests.append({
            "pid": row["pid"],
            "sessionId": row["sessionId"],
            "prompt_rid": row["prompt_rid"],
            "bytes_in": row["bytes_in"],
            "bytes_out": row["bytes_out"],
            **{name: _ms(row[name]) for name in INTERVAL_NAMES},
        })
    return {
        "counts": counts,
        "bytes": {
            "in": sum(int(event.get("bytes") or 0) for event in events if event.get("kind") == "rpc_in"),
            "out": sum(int(event.get("bytes") or 0) for event in events if event.get("kind") in {"rpc_out", "notify"}),
        },
        "sessions": sorted({row["sessionId"] for row in rows if row["sessionId"]}),
        "intervals": intervals,
        "requests": requests,
    }


def render(summary: dict) -> str:
    """The summary as the aligned table the baseline document quotes."""
    lines = ["counts: " + ", ".join(f"{key}={value}" for key, value in summary["counts"].items()),
             f"bytes: in={summary['bytes']['in']} out={summary['bytes']['out']}",
             f"sessions: {len(summary['sessions'])}",
             f"{'interval':<28}{'n':>4}{'p50 ms':>10}{'p95 ms':>10}{'min ms':>10}{'max ms':>10}"]
    for name, stats in summary["intervals"].items():
        cells = "".join(f"{'-' if stats[key] is None else stats[key]:>10}" for key in ("p50_ms", "p95_ms", "min_ms", "max_ms"))
        lines.append(f"{name:<28}{stats['n']:>4}{cells}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write("usage: python -m tests.acp_measure <log.jsonl> [--json]\n")
        return 2
    summary = summarize(read_events(argv[0]))
    sys.stdout.write(json.dumps(summary, indent=2) + "\n" if "--json" in argv else render(summary) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
