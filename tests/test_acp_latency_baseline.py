"""Baseline: what the current stateless provider path costs per model call.

This is ACP-01 (issue #2) of the latency epic. It pins the starting point the later issues have
to beat, and it is the measuring method every one of them reuses:

* one ``chat.completions.create`` per turn, N turns through the real Hermes client and the real
  plugin, against ``tests/fake_devin.py`` — no account, no quota, nothing flaky in the assertions;
* counts come from the mock's event log through ``tests.acp_measure.py``, never from a timer, so a
  slow machine cannot fail the build;
* wall-clock time per call is reported for the operator with ``pytest -s`` and is not asserted.

Reproduce and read the baseline table::

    pytest -q tests/test_acp_latency_baseline.py -s

Against a real, authenticated CLI (opt-in, spends quota, never run in CI)::

    ACPTEST_REAL_DEVIN=1 pytest -q tests/test_acp_latency_baseline.py -s -k real_cli
"""

from __future__ import annotations

import os
import shutil
import sys
import time

import pytest

from tests.acp_measure import render, summarize

pytestmark = pytest.mark.usefixtures("hermes_root")

TURNS = 3
CHUNKS = 2
THOUGHTS = 1


def _client(providers, tmp_path):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    return profile, profile.create_client(
        api_key=creds["api_key"], base_url=creds["base_url"],
        command=creds["command"], args=creds["args"], acp_cwd=str(tmp_path),
    )


def test_stateless_path_spawns_a_process_and_a_session_per_call(providers, fake_devin, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", str(CHUNKS))
    monkeypatch.setenv("FAKE_DEVIN_THOUGHT_CHUNKS", str(THOUGHTS))
    monkeypatch.setenv("FAKE_DEVIN_CHUNK_DELAY_MS", "5")

    _, client = _client(providers, tmp_path)
    elapsed: list[float] = []
    for turn in range(TURNS):
        started = time.perf_counter()
        response = client.chat.completions.create(
            model="claude-opus-medium",
            messages=[{"role": "user", "content": f"ping {turn}"}],
            timeout=60,
        )
        elapsed.append(time.perf_counter() - started)
        assert response.choices[0].message.content == "pong from claude-opus-medium"

    summary = summarize(_events(fake_devin))
    print("\n" + render(summary))
    print("wall clock ms per call: " + ", ".join(f"{value * 1000:.1f}" for value in elapsed))

    # The baseline this epic exists to remove: per call, a fresh process, initialize, session, model
    # selection (the plugin also passes --model at spawn, but the session is bound over ACP), prompt.
    assert summary["counts"] == {
        "spawn": TURNS,
        "initialize": TURNS,
        "session/new": TURNS,
        "session/set_config_option": TURNS,
        "session/prompt": TURNS,
        "message_chunks": TURNS * CHUNKS,
        "thought_chunks": TURNS * THOUGHTS,
        "cancelled": 0,
    }
    assert len(summary["sessions"]) == TURNS, "each stateless call gets its own ACP session"
    for name, stats in summary["intervals"].items():
        assert stats["n"] == TURNS, f"{name} was not measured for every turn"
        assert stats["p50_ms"] is not None and stats["p50_ms"] >= 0
    for row in summary["requests"]:
        assert row["prompt_to_first_thought"] <= row["prompt_to_first_message"] <= row["prompt_to_completion"]


def test_a_multi_turn_conversation_is_re_sent_from_scratch_every_call(providers, fake_devin, tmp_path):
    """Nothing is carried over, so the whole history is re-sent — the cost ACP-04 has to cut."""
    _, client = _client(providers, tmp_path)
    history = [{"role": "user", "content": "first"}]
    client.chat.completions.create(model="claude-opus-medium", messages=history, timeout=60)
    history += [{"role": "assistant", "content": "pong from claude-opus-medium"},
                {"role": "user", "content": "second"}]
    client.chat.completions.create(model="claude-opus-medium", messages=history, timeout=60)

    prompts = [event["prompt"] for event in _events(fake_devin) if "prompt" in event]
    assert len(prompts) == 2
    assert "first" in prompts[1] and "second" in prompts[1], "the second prompt re-sends the whole history"
    assert prompts[0].count("second") == 0


@pytest.mark.skipif(
    os.environ.get("ACPTEST_REAL_DEVIN") != "1",
    reason="opt-in: needs an authenticated Devin CLI and spends real quota",
)
def test_real_cli_cold_and_warm_wall_clock(providers, tmp_path):
    """Cold and warm wall-clock per call against the real CLI. No counts: the CLI writes no log."""
    command = shutil.which("devin")
    assert command, "devin must be on PATH"
    from hermes_cli.auth import resolve_external_process_provider_credentials

    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    client = profile.create_client(api_key=creds["api_key"], base_url=creds["base_url"],
                                   command=command, args=creds["args"], acp_cwd=str(tmp_path))
    elapsed = []
    for turn in range(2):
        started = time.perf_counter()
        response = client.chat.completions.create(
            model=os.getenv("ACPTEST_MODEL", "swe-2-1-medium"), messages=[{"role": "user", "content": f"say pong {turn}"}], timeout=120)
        elapsed.append(time.perf_counter() - started)
        assert response.choices[0].message.content
    print("\nreal CLI wall clock ms: " + ", ".join(f"{value * 1000:.1f}" for value in elapsed))


def _events(fake_devin) -> list[dict]:
    from tests.acp_measure import read_events

    return read_events(fake_devin.log)

def test_resident_process_removes_the_spawn_and_initialize_cost(providers, fake_devin, tmp_path, monkeypatch):
    """ACP-02 measured with the same method: the same three turns, one process instead of three."""
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", str(CHUNKS))
    monkeypatch.setenv("FAKE_DEVIN_CHUNK_DELAY_MS", "5")
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", "1")
    profile, client = _client(providers, tmp_path)
    try:
        for turn in range(TURNS):
            response = client.chat.completions.create(
                model="claude-opus-medium",
                messages=[{"role": "user", "content": f"ping {turn}"}],
                timeout=60,
            )
            assert response.choices[0].message.content == "pong from claude-opus-medium"
        summary = summarize(_events(fake_devin))
        print("\nresident:\n" + render(summary))

        assert summary["counts"]["spawn"] == 1, "one process serves every turn"
        assert summary["counts"]["initialize"] == 1
        assert summary["counts"]["session/new"] == TURNS, "sessions are still per turn (ACP-03)"
        assert summary["counts"]["session/prompt"] == TURNS
        assert len(summary["sessions"]) == TURNS
        # One handshake for the whole process, so the spawn/initialize intervals belong to the
        # first turn only and are not re-attributed to the later ones.
        assert summary["intervals"]["spawn_to_initialize"]["n"] == 1
    finally:
        sys.modules[type(profile).__module__].close_residents()
        client.close()

@pytest.mark.skipif(
    os.environ.get("ACPTEST_REAL_DEVIN") != "1",
    reason="opt-in: needs an authenticated Devin CLI and spends real quota",
)
def test_real_cli_compares_the_three_transports(providers, tmp_path, monkeypatch):
    """Stateless vs resident vs resident+reuse against the real CLI, two turns each.

    Nothing is asserted about the timings — they are reported. What the run proves is that all
    three transports complete a real turn and answer, which is the compatibility boundary #9 owes.
    """
    from hermes_cli.auth import resolve_external_process_provider_credentials

    command = shutil.which("devin")
    assert command, "devin must be on PATH"
    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    rows: list[str] = []

    for label, resident, reuse in (("stateless", "0", "0"), ("resident", "1", "0"), ("resident+reuse", "1", "1")):
        monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", resident)
        monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", reuse)
        client = profile.create_client(
            api_key=creds["api_key"], base_url=creds["base_url"], command=command,
            args=creds["args"], acp_cwd=str(tmp_path),
        )
        history: list[dict] = []
        timings: list[float] = []
        for turn in range(2):
            history.append({"role": "user", "content": f"Reply with exactly: pong {turn}"})
            started = time.perf_counter()
            response = client.chat.completions.create(
                model=os.getenv("ACPTEST_MODEL", "swe-2-1-medium"), messages=list(history), timeout=120, session_id="benchmark")
            timings.append(time.perf_counter() - started)
            content = response.choices[0].message.content or ""
            assert content.strip(), f"{label} returned an empty answer"
            history.append({"role": "assistant", "content": content})
        rows.append(f"{label:<15} " + ", ".join(f"{value * 1000:.0f} ms" for value in timings))
        client.close()

    print("\nreal CLI per-turn wall clock:\n" + "\n".join(rows))
