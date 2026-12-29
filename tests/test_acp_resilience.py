"""ACP-05: crash, timeout, cancel, concurrency and resource limits.

The rule under test throughout: a turn whose outcome is unknown is **never retried**, its session is
never reused, and the process is retired — the next request starts clean. Everything asserted here
comes from the fake CLI's event log, so nothing depends on timing.
"""

from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from tests.acp_measure import read_events, summarize

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
OTHER_MODEL = "claude-opus-high"


@pytest.fixture
def client(providers, devin, monkeypatch, tmp_path):
    """A resident client with a control file for faults, and its plugin module."""
    control = tmp_path / "control.json"
    control.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    module = sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]
    module.session_registry().clear()
    instance = devin()
    yield instance, module, control
    module.session_registry().clear()


def ask(client, text: str, *, model: str = MODEL, timeout: float = 60):
    return client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": text}], timeout=timeout)


def set_control(control, **values):
    control.write_text(json.dumps(values), encoding="utf-8")


def prompts(fake_devin) -> list[str]:
    return [event["prompt"] for event in read_events(fake_devin.log) if "prompt" in event]


def session_ids(events) -> set[str]:
    """Every session the CLI opened, including sessions whose prompt never finished."""
    return {
        event["sessionId"] for event in events
        if event.get("kind") == "rpc_out" and event.get("method") == "session/new" and event.get("sessionId")
    }


def test_a_crashed_process_is_replaced_and_never_retried(client, fake_devin):
    instance, _module, control = client
    set_control(control, crash_after_chunks="1")
    with pytest.raises(RuntimeError):
        ask(instance, "boom")

    set_control(control)
    answer = ask(instance, "after the crash")
    assert answer.choices[0].message.content == f"pong from {MODEL}"

    events = read_events(fake_devin.log)
    summary = summarize(events)
    assert summary["counts"]["session/prompt"] == 2, "the failed prompt is not retried"
    assert summary["counts"]["spawn"] == 2, "the crashed process is replaced"
    assert summary["counts"]["session/new"] == 2
    assert len(session_ids(events)) == 2, "the dead session's id is not reused"


def test_a_timed_out_prompt_is_cancelled_and_the_process_retired(client, fake_devin):
    instance, _module, control = client
    set_control(control, prompt_error="silent")
    with pytest.raises(TimeoutError):
        ask(instance, "hang", timeout=1)

    set_control(control)
    assert ask(instance, "recovered").choices[0].message.content == f"pong from {MODEL}"

    events = read_events(fake_devin.log)
    assert any(event.get("kind") == "cancelled" for event in events), "the turn is cancelled, not abandoned"
    assert len(prompts(fake_devin)) == 2
    summary = summarize(events)
    assert summary["counts"]["spawn"] == 2
    assert len(session_ids(events)) == 2


def test_a_clean_json_rpc_error_keeps_the_process(client, fake_devin):
    instance, _module, control = client
    set_control(control, prompt_error="rpc")
    with pytest.raises(RuntimeError):
        ask(instance, "rejected")
    set_control(control)
    ask(instance, "fine")

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["spawn"] == 1, "a clean error does not require a new process"
    assert summary["counts"]["session/new"] == 2


def test_concurrent_conversations_do_not_mix(client, fake_devin):
    instance, _module, control = client
    set_control(control, echo="1")
    answers: dict[str, list[str]] = {"left": [], "right": []}
    errors: list[BaseException] = []

    def run(name: str) -> None:
        try:
            for turn in range(2):
                text = f"{name}-{turn}"
                answers[name].append(ask(instance, text).choices[0].message.content)
        except BaseException as exc:  # noqa: BLE001 - the test reports what happened
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(name,)) for name in answers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors
    for name, texts in answers.items():
        for turn, text in enumerate(texts):
            assert text.endswith(f"{name}-{turn}"), f"{name} got someone else's answer: {text!r}"
    assert summarize(read_events(fake_devin.log))["counts"]["session/prompt"] == 4


def test_two_threads_never_share_one_session(client, fake_devin, monkeypatch):
    instance, _module, control = client
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    set_control(control, echo="1")
    results: list[str] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(ask(instance, "same conversation").choices[0].message.content)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, errors
    assert len(results) == 2, "both threads got an answer"
    assert all("same conversation" in result for result in results)
    # Whether the second thread overlaps is timing; exclusivity itself is pinned deterministically
    # by test_a_busy_session_is_not_handed_out below.
    assert summarize(read_events(fake_devin.log))["counts"]["session/prompt"] == 2


def test_idle_processes_are_reaped(client, fake_devin, monkeypatch):
    """An idle process is closed and replaced on the next acquisition.

    A short timeout kept for the whole turn was flaky on a slow runner: the fresh process could pass
    the limit mid-turn and be reaped too, spawning a third. The limit is therefore short only for the
    acquisition that does the reaping, which is the behaviour under test.
    """
    instance, module, _control = client
    ask(instance, "warm up")
    assert module.resident_count() == 1

    time.sleep(0.2)
    calls = {"count": 0}

    def short_then_long() -> float:
        calls["count"] += 1
        return 0.05 if calls["count"] == 1 else 900.0

    monkeypatch.setattr(module.resident, "idle_timeout_seconds", short_then_long)
    ask(instance, "after idling")

    assert module.resident_count() == 1, "the idle process is replaced, not accumulated"
    assert summarize(read_events(fake_devin.log))["counts"]["spawn"] == 2


def test_the_process_count_is_capped(client, fake_devin, monkeypatch):
    instance, module, _control = client
    monkeypatch.setenv("HERMES_DEVIN_ACP_MAX_PROCESSES", "2")
    ask(instance, f"hello from {MODEL}", model=MODEL)
    first_pid = module.diagnostics()["processes"][0]["pid"]
    ask(instance, f"hello from {OTHER_MODEL}", model=OTHER_MODEL)
    ask(instance, "hello from swe", model="swe-1-6-fast")

    assert module.resident_count() <= 2
    pids = {process["pid"] for process in module.diagnostics()["processes"]}
    assert first_pid not in pids, "the least recently used process was closed"
    assert summarize(read_events(fake_devin.log))["counts"]["spawn"] == 3


def test_diagnostics_carry_no_prompt_text_or_credentials(client, fake_devin, monkeypatch):
    instance, module, _control = client
    monkeypatch.setenv("GH_TOKEN", "ghp_must_not_leak")
    ask(instance, "a very distinctive prompt")
    snapshot = json.dumps(module.diagnostics())
    assert "a very distinctive prompt" not in snapshot
    assert "ghp_must_not_leak" not in snapshot
    assert {"processes", "sessions", "limits"} <= set(json.loads(snapshot))

def test_a_busy_session_is_not_handed_out(plugin_module):
    """The exclusivity interface: a session already in flight is never claimed twice."""
    registry = plugin_module.SessionRegistry(limit=2)
    messages = plugin_module.messages_fingerprint([{"role": "user", "content": "first"}])
    registry.register(
        key=("k",), session_id="s-1", model=MODEL, tools_fingerprint="tools", cwd="c:/w",
        generation=1, messages=messages, response="pong",
    )
    claim = {"key": ("k",), "model": MODEL, "tools_fingerprint": "tools", "cwd": "c:/w", "generation": 1}
    continuation = plugin_module.messages_fingerprint(
        [{"role": "user", "content": "first"}, {"role": "assistant", "content": "pong"},
         {"role": "user", "content": "second"}]
    )

    first, verdict = registry.claim(messages=continuation, **claim)
    assert first is not None and verdict == "reuse"
    second, verdict = registry.claim(messages=continuation, **claim)
    assert second is None and verdict == "no_reusable_session"
    assert [row["state"] for row in registry.snapshot()] == ["in-flight"]

def test_thirty_turns_do_not_accumulate_processes_or_sessions(client, fake_devin, monkeypatch):
    """Long-running check: residency must stay flat over many turns, not grow per turn."""
    instance, module, control = client
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    set_control(control, echo="1")

    history: list[dict] = []
    for turn in range(30):
        history.append({"role": "user", "content": f"turn {turn}"})
        answer = instance.chat.completions.create(model=MODEL, messages=list(history), timeout=60, session_id="chat")
        history.append({"role": "assistant", "content": answer.choices[0].message.content})

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["spawn"] == 1, "one process for thirty turns"
    assert summary["counts"]["session/new"] == 6, "each session serves at most five turns"
    assert summary["counts"]["session/prompt"] == 30
    assert module.resident_count() == 1
    assert len(module.session_registry().snapshot()) == 1


@pytest.mark.parametrize("resident", ["0", "1"])
def test_stop_from_another_thread_ends_the_child_and_the_next_turn_works(
    client, fake_devin, monkeypatch, resident
):
    instance, _module, control = client
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", resident)
    set_control(control, prompt_error="silent")
    outcome = []

    def blocked():
        try:
            outcome.append(ask(instance, "slow"))
        except RuntimeError as exc:
            outcome.append(exc)

    worker = threading.Thread(target=blocked, daemon=True)
    worker.start()
    deadline = time.monotonic() + 20
    while not (fake_devin.log.exists() and prompts(fake_devin)) and time.monotonic() < deadline:
        time.sleep(0.02)
    child = next(iter(instance._active_processes))
    instance.cancel()
    worker.join(timeout=10)
    assert not worker.is_alive() and child.poll() is not None
    assert isinstance(outcome[0], RuntimeError)

    set_control(control)
    assert ask(instance, "again").choices[0].message.content.startswith("pong")
    assert len(prompts(fake_devin)) == 2  # The stopped prompt is never resent.


def _in_thread(call):
    outcome = []

    def run():
        try:
            outcome.append(call())
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker, outcome


@pytest.mark.parametrize("resident", ["0", "1"])
def test_stop_while_the_process_is_starting(client, fake_devin, monkeypatch, resident):
    """Stop lands after ``Popen`` and before the process is registered on the client."""
    instance, _module, _control = client
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", resident)
    started, resume, children = threading.Event(), threading.Event(), []
    base = type(instance).__mro__[1]
    spawn = base._spawn

    def paused(self):
        process = spawn(self)
        children.append(process)
        if len(children) == 1:
            with self._active_process_lock:
                self._active_processes.discard(process)
            started.set()
            assert resume.wait(20)
        return process

    monkeypatch.setattr(base, "_spawn", paused)
    worker, outcome = _in_thread(lambda: ask(instance, "stopped"))
    assert started.wait(20)
    instance.cancel()
    resume.set()
    worker.join(timeout=20)
    assert isinstance(outcome[0], RuntimeError)
    assert children[0].wait(timeout=10) is not None
    assert len(children) == 1
    assert ask(instance, "next").choices[0].message.content.startswith("pong")
    assert len(prompts(fake_devin)) == 1  # Only the later request reached the CLI.


def test_stop_while_a_warm_process_is_acquired_starts_no_replacement(client, fake_devin, monkeypatch):
    instance, module, _control = client
    ask(instance, "warm")
    entered, resume = threading.Event(), threading.Event()
    acquire = module.resident_turn

    def paused(*args):
        entered.set()
        assert resume.wait(20)
        return acquire(*args)

    monkeypatch.setattr(module, "resident_turn", paused)
    worker, outcome = _in_thread(lambda: ask(instance, "stopped"))
    assert entered.wait(20)
    instance.cancel()
    resume.set()
    worker.join(timeout=20)
    assert isinstance(outcome[0], RuntimeError)
    assert ask(instance, "next").choices[0].message.content.startswith("pong")
    assert len(prompts(fake_devin)) == 2
    assert summarize(read_events(fake_devin.log))["counts"]["spawn"] == 1


def test_a_late_stop_does_not_reach_the_next_request(client, fake_devin, monkeypatch):
    """The stopped request ends by itself while ``cancel()`` is ending its process."""
    instance, _module, _control = client
    monkeypatch.setenv("FAKE_DEVIN_CHUNKS", "5")
    monkeypatch.setenv("FAKE_DEVIN_CHUNK_DELAY_MS", "300")  # The second request is still running at resume.
    release, stopping, resume = threading.Event(), threading.Event(), threading.Event()
    answered = threading.Event()
    base = type(instance).__mro__[1]
    run, terminate = base._run_prompt, instance._terminate_process
    canceller = []

    def slow_finish(self, *args, **kwargs):
        reply = run(self, *args, **kwargs)
        if not release.is_set():
            answered.set()
            assert release.wait(20)
        return reply

    def paused(process):
        if threading.current_thread() in canceller:
            stopping.set()
            assert resume.wait(20)
        terminate(process)

    monkeypatch.setattr(base, "_run_prompt", slow_finish)
    monkeypatch.setattr(instance, "_terminate_process", paused)
    first, _ = _in_thread(lambda: ask(instance, "first"))
    assert answered.wait(20)

    def stop():
        canceller.append(threading.current_thread())
        instance.cancel()

    stopper, _ = _in_thread(stop)
    assert stopping.wait(20)
    release.set()
    first.join(timeout=20)
    second, outcome = _in_thread(lambda: ask(instance, "second"))
    deadline = time.monotonic() + 20
    while len(prompts(fake_devin)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    resume.set()
    second.join(timeout=20)
    stopper.join(timeout=20)
    assert outcome[0].choices[0].message.content.startswith("pong")


def test_a_stop_right_after_the_handshake_retires_the_new_process(client, fake_devin, monkeypatch):
    """``cancel()`` is still ending the process when the next request asks for one."""
    instance, module, _control = client
    connected, resume_turn, stopping, resume_stop = (threading.Event() for _ in range(4))
    hold, terminate = instance._hold, instance._terminate_process
    canceller = []

    def paused_hold(process, connection=None):
        if connection is not None and not connected.is_set():
            connected.set()
            assert resume_turn.wait(20)
        hold(process, connection)

    def paused_terminate(process):
        if threading.current_thread() in canceller:
            stopping.set()
            assert resume_stop.wait(20)
        terminate(process)

    monkeypatch.setattr(instance, "_hold", paused_hold)
    monkeypatch.setattr(instance, "_terminate_process", paused_terminate)
    worker, outcome = _in_thread(lambda: ask(instance, "stopped"))
    assert connected.wait(20)

    def stop():
        canceller.append(threading.current_thread())
        instance.cancel()

    stopper, _ = _in_thread(stop)
    assert stopping.wait(20)
    resume_turn.set()
    worker.join(timeout=20)
    assert isinstance(outcome[0], RuntimeError)
    assert module.resident_count() == 0
    resume_stop.set()
    stopper.join(timeout=20)
    assert ask(instance, "next").choices[0].message.content.startswith("pong")
    assert len(prompts(fake_devin)) == 1


def test_stop_reaches_a_stream_whose_worker_has_not_sent_anything(client, fake_devin, monkeypatch):
    instance, module, _control = client
    entered, resume = threading.Event(), threading.Event()
    normalize = module._text_only_messages
    consumer = []

    def paused(messages):
        if consumer and threading.current_thread() is not consumer[0] and not entered.is_set():
            entered.set()
            assert resume.wait(20)
        return normalize(messages)

    def consume():
        chunks = instance.chat.completions.create(
            model=MODEL, messages=[{"role": "user", "content": "stopped"}], timeout=60, stream=True)
        consumer.append(threading.current_thread())
        return list(chunks)

    monkeypatch.setattr(module, "_text_only_messages", paused)
    worker, outcome = _in_thread(consume)
    assert entered.wait(20)
    instance.cancel()
    resume.set()
    worker.join(timeout=20)
    assert isinstance(outcome[0], RuntimeError)
    assert ask(instance, "next").choices[0].message.content.startswith("pong")
    assert len(prompts(fake_devin)) == 1
