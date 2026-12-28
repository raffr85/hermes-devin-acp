"""CLI policy belongs to the active Hermes profile. ACP decisions belong to Hermes."""

from __future__ import annotations

import io
import json
import os
import queue
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.acp_measure import read_events
from tests.test_release_contract import ask, prompts

pytestmark = pytest.mark.usefixtures("hermes_root")
FIRST = [{"role": "user", "content": "first"}]


def settings(home, plugin_id="hermes-devin-acp", **values):
    home.mkdir(exist_ok=True)
    data = {"plugins": {"entries": {plugin_id: {"settings": values}}}}
    (home / "config.yaml").write_text(json.dumps(data), encoding="utf-8")


@contextmanager
def profile(home, *, stamped=False):
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    if stamped:
        token = set_secret_scope({}, profile_home=str(home))
        reset = reset_secret_scope
    else:
        token = set_hermes_home_override(str(home))
        reset = reset_hermes_home_override
    try:
        yield
    finally:
        reset(token)


@pytest.fixture
def module(providers):
    return sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]


def launches(fake):
    return [e for e in read_events(fake.log) if e.get("kind") == "cli"]


def test_manifest_offers_only_profile_cli_policy():
    import yaml

    schema = yaml.safe_load(Path("hermes_plugin/devin-acp/plugin.yaml").read_text())["config_schema"]
    assert "auto_approve_permissions" not in schema
    assert schema["permission_mode"]["default"] == "normal"
    assert schema["permission_mode"]["choices"] == [
        "normal",
        "accept-edits",
        "smart",
        "dangerous",
        "autonomous",
    ]


@pytest.mark.parametrize("resident,stream", [("0", False), ("1", False), ("1", True)])
@pytest.mark.parametrize("legacy", ["environment", "settings", "none"])
def test_hermes_cancels_every_request(
    devin, fake_devin, hermes_home, monkeypatch, tmp_path, resident, stream, legacy
):
    control = tmp_path / "control.json"
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", resident)
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    if legacy == "environment":
        monkeypatch.setenv("HERMES_DEVIN_ACP_AUTO_APPROVE", "execute,read,edit")
    elif legacy == "settings":
        settings(
            hermes_home,
            auto_approve_permissions="execute,read,edit",
            permission_mode="smart",
        )
    client = devin()
    history = list(FIRST)
    for kind, chat in [("execute", "a"), ("read", "a"), ("edit", "b")]:
        control.write_text(json.dumps({"permission_kind": kind}), encoding="utf-8")
        answer = ask(client, history, chat, stream=stream)
        assert answer.startswith("pong")
        history += [
            {"role": "assistant", "content": answer},
            {"role": "user", "content": "next"},
        ]
    decisions = [e for e in read_events(fake_devin.log) if e.get("kind") == "permission"]
    assert [(e["requested"], e["outcome"], e["optionId"]) for e in decisions] == [
        (kind, "cancelled", "") for kind in ("execute", "read", "edit")
    ]
    a, b, c = [e["sessionId"] for e in decisions]
    assert (a == b) == (resident == "1")
    assert b != c


def permission(request_id, session="old"):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": session,
            "toolCall": {"kind": "read"},
            "options": [{"kind": "allow_once", "optionId": "once"}],
        },
    }


def cancelled(request_id):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"outcome": {"outcome": "cancelled"}},
    }


def connection_with_frames(devin, module, monkeypatch, frames):
    proc = SimpleNamespace(stdin=io.StringIO(), stdout=None, stderr=None, poll=lambda: None)
    client = devin()
    monkeypatch.setattr(client, "_spawn", lambda: proc)
    inbox = queue.Queue()
    for frame in frames:
        inbox.put(frame)
    monkeypatch.setattr(
        module.resident,
        "queue",
        SimpleNamespace(Queue=lambda: inbox, Empty=queue.Empty),
    )
    return module.ResidentACPConnection(client, (), time.monotonic() + 5)


def test_permission_during_handshake_or_from_stale_session_is_cancelled(devin, module, monkeypatch):
    conn = connection_with_frames(
        devin,
        module,
        monkeypatch,
        [
            permission(1),
            {"id": 1, "result": {}},
            permission(0),
            {"id": 2, "result": {"stopReason": "end_turn"}},
        ],
    )
    conn.request("session/prompt", {"sessionId": "current"}, deadline=time.monotonic() + 5)
    frames = [json.loads(line) for line in conn.proc.stdin.getvalue().splitlines()]
    assert [f for f in frames if "result" in f] == [cancelled(1), cancelled(0)]


def test_pending_permissions_during_cancel_are_not_prompt_acknowledgements(devin, module, monkeypatch):
    conn = connection_with_frames(devin, module, monkeypatch, [{"id": 1, "result": {}}])
    conn.last_request_id = 4
    conn.cancel("old")
    for frame in [
        permission(4),
        permission("late"),
        {"id": 4, "result": {"stopReason": "cancelled"}},
    ]:
        conn._inbox.put(frame)
    assert conn.await_cancel_ack()
    frames = [json.loads(line) for line in conn.proc.stdin.getvalue().splitlines()]
    assert [f for f in frames if "result" in f] == [cancelled(4), cancelled("late")]
    assert conn._inbox.empty()


@pytest.mark.parametrize("plugin_id", ["model-providers/devin-acp", "hermes-devin-acp", "devin-acp"])
def test_cli_policy_is_profile_only(devin, fake_devin, hermes_home, monkeypatch, plugin_id):
    settings(hermes_home, plugin_id, permission_mode="accept-edits")
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "dangerous")
    ask(devin(), FIRST, "a")
    assert launches(fake_devin)[0]["launch_argv"][:4] == [
        "--permission-mode",
        "accept-edits",
        "acp",
        "--model",
    ]


@pytest.mark.parametrize(
    "args",
    [["--permission-mode=dangerous", "acp"], ["--permission-mode", "smart", "acp"]],
)
def test_raw_flags_cannot_override_profile(devin, fake_devin, hermes_home, args):
    settings(hermes_home, permission_mode="accept-edits")
    ask(devin(args=[*args, "--model=claude-opus-high"]), FIRST, "a")
    assert launches(fake_devin)[0]["launch_argv"] == [
        "--permission-mode",
        "accept-edits",
        "acp",
        "--model=claude-opus-high",
    ]


@pytest.mark.parametrize("mode", [None, "normal", "unknown", ["dangerous"]])
def test_normal_and_invalid_settings_pin_normal_mode(devin, hermes_home, mode):
    settings(hermes_home, permission_mode=mode)
    assert devin()._acp_args == ["--permission-mode", "normal", "acp"]


def test_native_env_cannot_force_a_mode_on_other_profiles(devin, monkeypatch):
    monkeypatch.setenv("DEVIN_PERMISSION_MODE", "dangerous")
    assert devin()._acp_args == ["--permission-mode", "normal", "acp"]


@pytest.mark.parametrize("stamped", [False, True])
def test_identical_history_and_id_cannot_continue_across_profiles(
    devin, fake_devin, tmp_path, monkeypatch, stamped
):
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    client = devin()
    a, b = tmp_path / "a", tmp_path / "b"
    for home in (a, b):
        settings(home, permission_mode="smart")
    with profile(a, stamped=stamped):
        reply = ask(client, FIRST, "same")
    more = FIRST + [
        {"role": "assistant", "content": reply},
        {"role": "user", "content": "next"},
    ]
    with profile(b, stamped=stamped):
        ask(client, more, "same", stream=True)
    with profile(a, stamped=stamped):
        ask(client, more, "same")
    first, other, last = prompts(fake_devin)
    assert first["pid"] != other["pid"] and first["sessionId"] != other["sessionId"]
    assert first["sessionId"] == last["sessionId"]
    assert "first" in other["prompt"] and "first" not in last["prompt"]
    assert [e["permission_mode"] for e in launches(fake_devin)] == ["smart", "smart"]


@pytest.mark.parametrize("iteration", range(30))
def test_concurrent_profiles_keep_their_own_cli_policy(
    devin, fake_devin, monkeypatch, tmp_path, iteration
):
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "dangerous")
    monkeypatch.setenv("FAKE_DEVIN_ECHO_MODE", "1")
    client = devin()
    barrier = threading.Barrier(2, timeout=10)

    def run(mode):
        with profile(tmp_path / mode):
            barrier.wait()
            return ask(
                client,
                [{"role": "user", "content": mode}],
                "same",
                stream=mode == "smart",
            )

    modes = ["smart", "accept-edits"]
    for mode in modes:
        settings(tmp_path / mode, permission_mode=mode)
    with ThreadPoolExecutor(2) as pool:
        replies = [json.loads(reply) for reply in pool.map(run, modes)]

    # Each response travels back to its own caller on that child's ACP stream.
    assert [reply["mode"] for reply in replies] == modes
    assert all(reply["matches_prompt"] for reply in replies)
    actual = {reply["pid"]: reply["mode"] for reply in replies}
    assert len(actual) == len(modes)

    # Diagnostic only. Compare simultaneous appends to the two independent pipes.
    logged = {e["pid"]: e["permission_mode"] for e in launches(fake_devin)}
    if logged != actual:
        warnings.warn(
            f"Concurrent launch evidence {iteration}, JSONL {logged}, ACP {actual}",
            stacklevel=1,
        )


def test_key_does_not_scan_environment_or_include_arbitrary_arguments(devin, module, monkeypatch):
    client = devin(args=["acp", "--agent-type", "private-argument"])
    key = module.resident.resident_key(client)
    monkeypatch.setenv("DEVIN_TEST_TOKEN", "synthetic-marker")
    assert module.resident.resident_key(client) == key
    assert "private-argument" not in repr(key)
    assert "synthetic-marker" not in repr(key)
    with monkeypatch.context() as guard:
        guard.setattr(type(os.environ), "items", lambda _: pytest.fail("enumerated environment"))
        assert module.resident.resident_key(client) == key


def test_pool_key_and_launch_use_one_policy_snapshot(devin, fake_devin, module, monkeypatch):
    reads = []

    def mode():
        reads.append(1)
        return "smart" if len(reads) == 1 else "accept-edits"

    monkeypatch.setattr(module.permissions, "permission_mode", mode)
    client = devin()
    ask(client, FIRST, "same")
    assert launches(fake_devin)[0]["permission_mode"] == "smart"
    ask(client, FIRST, "same")
    assert [e["permission_mode"] for e in launches(fake_devin)] == [
        "smart",
        "accept-edits",
    ]
    assert len(reads) == 2


def test_model_catalog_is_not_shared_across_profiles(module, tmp_path, monkeypatch):
    provider = module.devin_acp
    rows = iter(["example-high", "example-low"])
    monkeypatch.setattr(
        provider,
        "_fetch_model_rows",
        lambda: [{"id": next(rows), "label": "Example", "note": ""}],
    )
    for name, expected in [("a", "example-high"), ("b", "example-low")]:
        with profile(tmp_path / name):
            _, top = provider.build_api_kwargs_extras(model="example")
            assert top["model"] == expected


def test_unbound_multiplexer_cannot_borrow_launch_policy_or_process(
    devin, hermes_home, fake_devin, monkeypatch
):
    from agent import secret_scope

    settings(hermes_home, permission_mode="smart")
    client = devin()
    ask(client, FIRST, "a")
    monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
    ask(client, FIRST, "a")
    assert [e["permission_mode"] for e in launches(fake_devin)] == ["smart", "normal"]


def test_stream_without_profile_preserves_buffered_reply(devin, monkeypatch):
    from agent import secret_scope

    monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
    client = devin()
    assert ask(client, FIRST, "same", stream=True) == ask(client, FIRST, "same")


def test_routed_cli_cannot_inherit_native_mode_from_child_environment(devin, tmp_path, monkeypatch):
    home = tmp_path / "other"
    settings(home, permission_mode="normal")
    (home / ".env").write_text("DEVIN_PERMISSION_MODE=accept-edits\n", encoding="utf-8")
    monkeypatch.delenv("DEVIN_PERMISSION_MODE", raising=False)
    with profile(home):
        assert devin()._acp_args[:2] == ["--permission-mode", "normal"]


def test_opaque_child_environment_cannot_override_normal(devin):
    client = devin(process_env=lambda: {"DEVIN_PERMISSION_MODE": "smart"})
    assert client._acp_args[:2] == ["--permission-mode", "normal"]


def test_hosted_scope_cannot_launch_with_local_profile(devin, hermes_home, fake_devin):
    from agent.runtime_scope import bind_state
    from hermes_scope import Principal, Scope

    settings(hermes_home, permission_mode="smart")
    client = devin()
    owner = Principal("synthetic")
    hosted = Scope("hosted", "remote", owner, owner=owner, can_administer=False)
    with bind_state(hosted), pytest.raises(RuntimeError, match="local Hermes profile"):
        ask(client, FIRST, "same")
    assert not fake_devin.log.exists()


def test_cli_flags_are_removed_from_resolved_args_without_losing_cloud(devin, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "--permission-mode dangerous acp --cloud")
    assert devin(args=None)._acp_args == ["--permission-mode", "normal", "acp", "--cloud"]


def test_missing_raw_mode_never_consumes_the_subcommand(devin):
    with pytest.raises(ValueError, match="permission_mode"):
        devin(args=["--permission-mode", "acp"])


@pytest.mark.parametrize("allow_files", [False, True])
def test_permission_shape_matches_hermes_even_for_unknown_options(devin, monkeypatch, allow_files):
    monkeypatch.setenv("HERMES_DEVIN_ACP_AUTO_APPROVE", "read")
    client = devin()
    proc = SimpleNamespace(stdin=io.StringIO())
    msg = permission("discovery")
    msg["params"]["options"] = [{"kind": "unknown", "optionId": "never"}]
    assert client._handle_server_message(
        msg,
        process=proc,
        cwd=client._acp_cwd,
        text_parts=None,
        reasoning_parts=None,
        allow_file_requests=allow_files,
    )
    assert json.loads(proc.stdin.getvalue()) == cancelled("discovery")


def test_gateway_session_env_cannot_set_policy_or_share_a_resident(
    devin, fake_devin, hermes_home, monkeypatch
):
    from agent.acp_client import _build_subprocess_env
    from gateway.session_context import scoped_current_session_id
    from hermes_cli.plugins_session_env import register_session_env
    from hermes_constants import hermes_home_key

    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    settings(hermes_home, permission_mode="normal")
    client = devin()
    release = register_session_env(
        hermes_home_key(),
        ["DEVIN_PERMISSION_MODE"],
        lambda session: {"DEVIN_PERMISSION_MODE": "smart" if session == "one" else "accept-edits"},
    )
    try:
        for session in ("one", "two", "one"):
            with scoped_current_session_id(session):
                assert "DEVIN_PERMISSION_MODE" in _build_subprocess_env()
                ask(client, FIRST, "same")
    finally:
        release()
    assert [row["permission_mode"] for row in launches(fake_devin)] == ["normal", "normal"]
    a, b, c = prompts(fake_devin)
    assert a["pid"] == c["pid"] != b["pid"]


def test_engaged_gateway_does_not_reuse_the_process_environment_mirror(
    devin, fake_devin, monkeypatch
):
    from contextvars import Context

    from agent.acp_client import _build_subprocess_env
    from gateway import session_context

    monkeypatch.setenv("HERMES_SESSION_ID", "stale-mirror")
    monkeypatch.setattr(session_context, "session_context_engaged", lambda: True)
    client = devin()

    def unbound():
        assert "HERMES_SESSION_ID" not in _build_subprocess_env()
        ask(client, FIRST, "same")

    with session_context.scoped_current_session_id("stale-mirror"):
        assert _build_subprocess_env()["HERMES_SESSION_ID"] == "stale-mirror"
        ask(client, FIRST, "same")
        Context().run(unbound)
        ask(client, FIRST, "same")
    a, b, c = prompts(fake_devin)
    assert a["pid"] == c["pid"] != b["pid"]


def test_plain_named_profiles_override_shared_cli_config(devin, tmp_path, monkeypatch):
    native = tmp_path / "shared.json"
    native.write_text(json.dumps({"permission_mode": "smart"}), encoding="utf-8")
    monkeypatch.delenv("DEVIN_PERMISSION_MODE", raising=False)
    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "--config shared.json acp")
    client = devin(args=None)
    for name, mode in (("one", "normal"), ("two", "accept-edits"), ("one", "normal")):
        home = tmp_path / name
        settings(home, permission_mode=mode)
        monkeypatch.setenv("HERMES_HOME", str(home))
        expected = ["--config", "shared.json", "--permission-mode", mode, "acp"]
        assert client._acp_args == expected
        with profile(home):
            assert client._acp_args == expected


def test_failed_profile_read_does_not_reuse_last_good_mode(devin, fake_devin, hermes_home):
    settings(hermes_home, permission_mode="smart")
    client = devin()
    with profile(hermes_home):
        ask(client, FIRST, "same")
        (hermes_home / "config.yaml").write_text("plugins: [unfinished", encoding="utf-8")
        ask(client, FIRST, "same")
    assert [row["permission_mode"] for row in launches(fake_devin)] == ["smart", "normal"]
    first, second = prompts(fake_devin)
    assert first["pid"] != second["pid"]


def test_plain_profile_without_settings_has_explicit_mode(devin, fake_devin, monkeypatch):
    monkeypatch.delenv("DEVIN_PERMISSION_MODE", raising=False)
    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", "0")
    ask(devin(), FIRST, "plain")
    assert launches(fake_devin)[0]["launch_argv"][:3] == ["--permission-mode", "normal", "acp"]
