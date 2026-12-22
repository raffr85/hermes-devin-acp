"""ACP-07: permission modes, and the Hermes-side permission answer.

Two separate things are being pinned:

* **the launch flag** — ``devin --permission-mode <mode> acp --model <id>``, only when the mode is
  not ``normal``, never twice, env over plugin setting over default;
* **the mid-turn permission request** — Hermes answers ``cancelled`` unless the user opted specific
  kinds in, and an approval never carries into another session.

Nothing here lets ``dangerous`` become a default: the default path must stay byte-identical.
"""

from __future__ import annotations

import json
import shlex

import pytest

from tests.acp_measure import read_events

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
PLUGIN_YAML = "hermes_plugin/devin-acp/plugin.yaml"


# -- the launch flag ------------------------------------------------------

def test_normal_adds_no_flag_at_all(plugin_module, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_PERMISSION_MODE", raising=False)
    monkeypatch.setattr(plugin_module.permissions, "plugin_setting", lambda key, default=None: default)
    assert plugin_module.permissions.permission_mode() == "normal"
    assert plugin_module.with_permission_mode(["acp"]) == ["acp"], "existing users keep today's argv"


def test_a_mode_is_inserted_before_the_subcommand(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "dangerous")
    assert plugin_module.with_permission_mode(["acp"]) == ["--permission-mode", "dangerous", "acp"]


def test_the_model_stays_after_the_subcommand(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "accept-edits")
    args = plugin_module.with_model_flag(plugin_module.with_permission_mode(["acp"]), "opus")
    assert args == ["--permission-mode", "accept-edits", "acp", "--model", "opus"]


def test_an_explicit_flag_is_not_duplicated(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "dangerous")
    args = ["--permission-mode", "smart", "acp"]
    assert plugin_module.with_permission_mode(args) == args


def test_an_unknown_mode_falls_back_to_normal(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "yolo")
    assert plugin_module.permissions.permission_mode() == "normal"
    assert plugin_module.with_permission_mode(["acp"]) == ["acp"]


def test_the_environment_beats_the_plugin_setting(plugin_module, monkeypatch):
    monkeypatch.setattr(plugin_module.permissions, "plugin_setting", lambda key, default=None: "smart")
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "accept-edits")
    assert plugin_module.permissions.permission_mode() == "accept-edits"


def test_the_plugin_setting_is_used_when_the_environment_is_unset(plugin_module, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_PERMISSION_MODE", raising=False)
    monkeypatch.setattr(plugin_module.permissions, "plugin_setting", lambda key, default=None: "smart")
    assert plugin_module.permissions.permission_mode() == "smart"


def test_the_raw_args_escape_hatch_still_splits_the_same_way(plugin_module, monkeypatch):
    """``HERMES_DEVIN_ACP_ARGS`` is shlex-split; the mode is inserted before its subcommand."""
    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "acp --cloud")
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "autonomous")
    args = plugin_module.with_permission_mode(shlex.split("acp --cloud"))
    assert args == ["--permission-mode", "autonomous", "acp", "--cloud"]


def test_the_manifest_declares_the_setting_with_a_safe_default(providers):
    from pathlib import Path

    import yaml

    manifest = yaml.safe_load(Path(PLUGIN_YAML).read_text(encoding="utf-8"))
    schema = manifest["config_schema"]
    assert schema["permission_mode"]["default"] == "normal"
    assert schema["permission_mode"]["choices"] == ["normal", "accept-edits", "smart", "dangerous", "autonomous"]
    assert schema["auto_approve_permissions"]["default"] == ""


# -- the permission answer ------------------------------------------------

def permission_request(kind: str, options=None) -> dict:
    return {
        "jsonrpc": "2.0", "id": 7, "method": "session/request_permission",
        "params": {
            "sessionId": "s-1",
            "toolCall": {"title": f"{kind} something", "kind": kind},
            "options": options if options is not None else [
                {"optionId": "allow-once", "kind": "allow_once"},
                {"optionId": "allow-always", "kind": "allow_always"},
                {"optionId": "reject", "kind": "reject_once"},
            ],
        },
    }


def test_no_opt_in_means_no_answer_so_hermes_refuses(plugin_module):
    assert plugin_module.permission_reply(permission_request("execute"), allow=frozenset()) is None


def test_only_the_configured_kinds_are_approved(plugin_module):
    allow = frozenset({"execute"})
    approved = plugin_module.permission_reply(permission_request("execute"), allow=allow)
    assert approved["result"]["outcome"] == {"outcome": "selected", "optionId": "allow-once"}
    assert plugin_module.permission_reply(permission_request("edit"), allow=allow) is None
    assert plugin_module.permission_reply(permission_request("read"), allow=allow) is None


def test_allow_once_is_preferred_over_allow_always(plugin_module):
    options = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "once", "kind": "allow_once"}]
    approved = plugin_module.permission_reply(permission_request("execute", options), allow=frozenset({"execute"}))
    assert approved["result"]["outcome"]["optionId"] == "once"


def test_a_request_without_an_allow_option_is_left_refused(plugin_module):
    options = [{"optionId": "reject", "kind": "reject_once"}]
    assert plugin_module.permission_reply(permission_request("execute", options), allow=frozenset({"execute"})) is None


def test_an_unrecognised_tool_is_not_approved(plugin_module):
    request = permission_request("execute")
    request["params"]["toolCall"] = {"title": "something else"}
    assert plugin_module.permission_reply(request, allow=frozenset({"execute"})) is None


# -- end to end through Hermes and the fake CLI ---------------------------

@pytest.fixture
def permissions(providers, devin, monkeypatch, tmp_path):
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"permission_kind": "execute"}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    client = devin()
    yield client, control
    control.write_text(json.dumps({}), encoding="utf-8")


def decisions(fake_devin) -> list[dict]:
    return [event for event in read_events(fake_devin.log) if event.get("kind") == "permission"]


def test_the_default_run_refuses_the_request(permissions, fake_devin, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_AUTO_APPROVE", raising=False)
    client, _control = permissions
    answer = client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "do it"}], timeout=60)

    assert answer.choices[0].message.content == f"pong from {MODEL}"
    assert [row["outcome"] for row in decisions(fake_devin)] == ["cancelled"], "default must refuse"


def test_an_opt_in_approves_and_the_turn_completes(permissions, fake_devin, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_AUTO_APPROVE", "execute")
    client, _control = permissions
    client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "do it"}], timeout=60)

    rows = decisions(fake_devin)
    assert [(row["requested"], row["outcome"], row["optionId"]) for row in rows] == [
        ("execute", "selected", "allow-once")
    ]


def test_approval_does_not_carry_into_another_session(permissions, fake_devin, monkeypatch):
    """Two sessions in one process: each request is decided on its own, none is inherited."""
    monkeypatch.setenv("HERMES_DEVIN_ACP_AUTO_APPROVE", "execute")
    client, control = permissions
    client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "one"}], timeout=60)

    control.write_text(json.dumps({"permission_kind": "edit"}), encoding="utf-8")
    client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "two"}], timeout=60)

    rows = decisions(fake_devin)
    assert [(row["requested"], row["outcome"]) for row in rows] == [("execute", "selected"), ("edit", "cancelled")]
    assert len({row["sessionId"] for row in rows}) == 2, "the two requests came from two sessions"


def test_the_cli_is_launched_with_the_mode(devin, fake_devin, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "dangerous")
    client = devin()
    client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "hi"}], timeout=60)

    launches = [event for event in read_events(fake_devin.log) if event.get("kind") == "cli"]
    assert launches[0]["permission_mode"] == "dangerous"
    assert launches[0]["launch_argv"][:4] == ["--permission-mode", "dangerous", "acp", "--model"]


def test_never_infer_permission_from_text_or_grant_persistent_access(plugin_module):
    allow = frozenset({"read"})
    request = permission_request("read")
    request["params"]["toolCall"] = {"title": "read file", "rawInput": "list"}
    assert plugin_module.permission_reply(request, allow=allow) is None
    request = permission_request("read", [{"kind": "allow_always", "optionId": "permanent"}])
    assert plugin_module.permission_reply(request, allow=allow) is None


def test_explicit_equals_permission_mode_wins(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_PERMISSION_MODE", "smart")
    args = ["--permission-mode=accept-edits", "acp"]
    assert plugin_module.with_permission_mode(args) == args
