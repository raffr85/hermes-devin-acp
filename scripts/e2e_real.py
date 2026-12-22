"""Opt-in real E2E against the authenticated Devin CLI (issue #9).

Nothing here runs in CI: it needs ``devin auth login`` and consumes the account's plan. The point is
to compare the three transports on one machine, one model, one conversation script:

    stateless   every turn starts a process, a session, and sends the whole history
    resident    one process per client, a fresh session per turn, whole history per turn
    reuse       one process, and a session continued with only the new messages

    python scripts/e2e_real.py --model swe-2-1-medium --turns 3
    python scripts/e2e_real.py --configs stateless,resident --json out.json

Recorded per turn: wall time, prompt characters actually sent, process starts, ACP requests, the
answer, and (with ``--stream``) the first message/thought chunk and the completion.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "hermes_plugin" / "devin-acp"


def hermes_root() -> Path:
    for candidate in (os.environ.get("HERMES_AGENT_ROOT", ""),
                      os.path.join(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"),
                                   "hermes-agent")):
        if candidate and (Path(candidate) / "providers" / "base.py").is_file():
            return Path(candidate).resolve()
    raise SystemExit("Hermes checkout not found; set HERMES_AGENT_ROOT")


def load_plugin():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "devin_acp_e2e", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["devin_acp_e2e"] = module
    spec.loader.exec_module(module)
    return module


TURNS = [
    ("plain", "Reply with exactly this word and nothing else: READY", None),
    ("recall", "What single word did I ask you to reply with in my first message?", None),
    ("tool", "Use the shell tool to run `echo hi` and then say what it printed.", [
        {"type": "function", "function": {
            "name": "shell",
            "description": "Run a shell command and return its output.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                           "required": ["command"]},
        }},
    ]),
]


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return ordered[index]


def run_config(module, *, model: str, turns: int, stream: bool, cwd: Path, only: str = "") -> dict:
    client = module.client_class()(
        api_key="devin", base_url="acp://devin-acp", command=shutil.which(module.resolve_command()) or module.resolve_command(), args=["acp"], acp_cwd=str(cwd))

    stats = {"prompt_chars": [], "requests": {}, "spawns": 0, "last_sent": 0}
    original_run = client._run_prompt
    original_spawn = getattr(client, "_spawn", None)

    def counting_run(prompt_text, **kwargs):
        stats["prompt_chars"].append(len(prompt_text))
        return original_run(prompt_text, **kwargs)

    client._run_prompt = counting_run
    if callable(original_spawn):
        def counting_spawn(*args, **kwargs):
            stats["spawns"] += 1
            return original_spawn(*args, **kwargs)
        client._spawn = counting_spawn

    request = module.ResidentACPConnection.request
    def counting_request(self, method, params, **kwargs):
        stats["requests"][method] = stats["requests"].get(method, 0) + 1
        if method == "session/prompt":
            prompt = params.get("prompt") or [{}]
            text = prompt[0].get("text", "") if isinstance(prompt[0], dict) else ""
            stats["last_sent"] = len(text)
        return request(self, method, params, **kwargs)
    module.ResidentACPConnection.request = counting_request

    rows = []
    history: list[dict] = []
    try:
        selected = [turn for turn in TURNS[:turns] if not only or turn[0] == only]
        for index, (name, prompt, tools) in enumerate(selected):
            history.append({"role": "user", "content": prompt})
            stats["last_sent"] = 0
            started = time.monotonic()
            error = ""
            answer = ""
            timings: dict = {}
            calls = []
            try:
                kwargs = {"model": model, "messages": history, "timeout": 300, "session_id": "benchmark"}
                if tools:
                    kwargs["tools"] = tools
                if stream:
                    chunks = client.chat.completions.create(stream=True, **kwargs)
                    pieces, calls = [], []
                    for chunk in chunks:
                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta
                        if delta.content:
                            pieces.append(delta.content)
                        if delta.tool_calls:
                            calls.extend(delta.tool_calls)
                    answer = "".join(pieces)
                    timings = dict(getattr(client, "last_stream_timings", {}))
                    if calls:
                        answer += " " + json.dumps(
                            [{"name": c.function.name, "arguments": c.function.arguments} for c in calls])
                else:
                    completion = client.chat.completions.create(**kwargs)
                    message = completion.choices[0].message
                    answer = message.content or ""
                    calls = list(getattr(message, "tool_calls", None) or [])
                    timings = {"completed": time.monotonic() - started}
            except Exception as exc:  # noqa: BLE001 - recorded, not hidden
                error = f"{type(exc).__name__}: {exc}"[:400]
            elapsed = time.monotonic() - started
            history.append({"role": "assistant", "content": answer})
            rows.append({"turn": index, "name": name, "seconds": round(elapsed, 3),
                         "prompt_chars": stats["prompt_chars"][-1] if stats["prompt_chars"] else 0,
                         "sent_chars": stats["last_sent"] or (stats["prompt_chars"][-1] if stats["prompt_chars"] else 0),
                         "answer": answer[:300], "error": error,
                         "tool_calls": [{"name": call.function.name,
                                         "arguments": call.function.arguments[:200]}
                                        for call in calls],
                         "first_message": round(timings.get("first_message", -1) * 1000, 1),
                         "first_thought": round(timings.get("first_thought", -1) * 1000, 1)})
    finally:
        module.ResidentACPConnection.request = request
        try:
            client.close()
        except Exception as exc:  # noqa: BLE001 - teardown must not mask the measurement
            print(f"  close failed: {type(exc).__name__}: {exc}", flush=True)
        module.close_residents()

    seconds = [row["seconds"] for row in rows if not row["error"] and isinstance(row["seconds"], float)]
    return {
        "rows": rows,
        "spawns": stats["spawns"],
        "requests": stats["requests"],
        "errors": sum(1 for row in rows if row["error"]),
        "p50": round(percentile(seconds, 0.5), 3),
        "p95": round(percentile(seconds, 0.95), 3),
        "mean": round(statistics.fmean(seconds), 3) if seconds else 0.0,
    }


CONFIGS = {
    "stateless": {"HERMES_DEVIN_ACP_RESIDENT": "0", "HERMES_DEVIN_ACP_SESSION_REUSE": "0"},
    "resident": {"HERMES_DEVIN_ACP_RESIDENT": "1", "HERMES_DEVIN_ACP_SESSION_REUSE": "0"},
    "reuse": {"HERMES_DEVIN_ACP_RESIDENT": "1", "HERMES_DEVIN_ACP_SESSION_REUSE": "1"},
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="swe-2-1-medium")
    parser.add_argument("--turns", type=int, choices=range(1, len(TURNS) + 1), default=3)
    parser.add_argument("--configs", default="stateless,resident,reuse")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--only", default="", help="run one named turn, e.g. tool")
    parser.add_argument("--json", default="")
    parser.add_argument("--cwd", default="")
    args = parser.parse_args()

    sys.path.insert(0, str(hermes_root()))
    module = load_plugin()
    workdir = Path(args.cwd) if args.cwd else REPO_ROOT / ".e2e-work"
    workdir.mkdir(parents=True, exist_ok=True)

    version = module.run_cli(["--version"])
    report = {"model": args.model, "turns": args.turns, "stream": args.stream, "only": args.only,
              "devin": version.stdout.strip()[:80] if version else "unknown", "configs": {}}
    for name in [part.strip() for part in args.configs.split(",") if part.strip()]:
        if name not in CONFIGS:
            raise SystemExit(f"unknown config {name!r}")
        for key, value in CONFIGS[name].items():
            os.environ[key] = value
        print(f"--- {name} ---", flush=True)
        result = run_config(module, model=args.model, turns=args.turns, stream=args.stream,
                            cwd=workdir, only=args.only)
        report["configs"][name] = result
        for row in result["rows"]:
            flag = "ERROR " + row["error"] if row["error"] else row["answer"].replace("\n", " ")[:90]
            calls = ", ".join(f"{c['name']}({c['arguments'][:40]})" for c in row["tool_calls"])
            print(f"  turn {row['turn']} {row['name']:<7} {row['seconds']:>7.3f}s "
                  f"prompt={row['prompt_chars']:>6}c  {flag}{'  calls=' + calls if calls else ''}",
                  flush=True)
        print(f"  spawns={result['spawns']} requests={result['requests']} "
              f"errors={result['errors']} p50={result['p50']}s p95={result['p95']}s", flush=True)

    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")
    return int(any(result["errors"] for result in report["configs"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
