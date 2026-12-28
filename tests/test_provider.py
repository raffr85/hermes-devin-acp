"""Unit tests for the provider module against a strict stand-in of the upstream contract."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.conftest import StrictACPClient
from tests.fake_devin import LOGGED_OUT_TEXT, MODEL_IDS, MODELS, PICKER_IDS

# --- parsers -----------------------------------------------------------------------------


def test_parse_models_json_accepts_bare_id_list(plugin_module):
    assert plugin_module.parse_models_json(json.dumps(["opus", "sonnet", "opus"])) == [
        {"id": "opus", "label": "opus", "note": ""},
        {"id": "sonnet", "label": "sonnet", "note": ""},
    ]


def test_parse_models_json_accepts_object_list(plugin_module):
    payload = [
        {"id": "claude-opus-high", "display_name": "Claude Opus High", "description": "Best quality"},
        {"slug": "swe-1-6-fast", "name": "SWE 1.6 Fast"},
    ]
    assert plugin_module.parse_models_json(json.dumps(payload)) == [
        {"id": "claude-opus-high", "label": "Claude Opus High", "note": "Best quality"},
        {"id": "swe-1-6-fast", "label": "SWE 1.6 Fast", "note": ""},
    ]


def test_parse_models_json_flattens_devin_model_variants(plugin_module):
    rows = plugin_module.parse_models_json(json.dumps(MODELS))
    assert [row["id"] for row in rows] == MODEL_IDS
    assert rows[-2] == {
        "id": "swe-1-6-fast", "label": "SWE 1.6 Fast", "note": "Low latency", "family_slug": "swe-1.6",
    }


def test_parse_models_json_skips_empty_families(plugin_module):
    payload = {"families": [{"slug": "unavailable", "variants": []}]}
    assert plugin_module.parse_models_json(json.dumps(payload)) == []


def test_discovery_includes_cli_cost_tiers_without_guessing(plugin_module, monkeypatch):
    payload = {"families": [{"slug": "swe-2.1", "variants": [
        {"model_uid": "swe-2-1-medium", "cost_tier": "Free", "description": "Balanced"},
        {"model_uid": "swe-2-1-high", "cost_tier": "Free"},
        {"model_uid": "swe-2-1-medium-lightning", "cost_tier": "High cost"},
        {"model_uid": "swe-2-1-medium-priority", "cost_tier": "Low cost"},
        {"model_uid": "swe-2-1-high-priority", "cost_tier": "High cost"},
        {"model_uid": "other-low", "cost_tier": "Free"},
        {"model_uid": "other-high"},
        {"model_uid": "duplicate", "cost_tier": "Free"},
        {"model_uid": "duplicate", "cost_tier": "High cost"},
        {"model_uid": "unpriced", "description": "No tier"},
    ]}]}
    monkeypatch.setattr(plugin_module, "run_cli", lambda *a, **kw: subprocess.CompletedProcess(
        [], 0, stdout=json.dumps(payload), stderr="",
    ))
    rows = plugin_module.devin_acp.discover_models()
    assert {row["id"]: row["note"] for row in rows} == {
        "swe-2.1": "Free · Balanced",
        "swe-2.1-lightning": "High cost",
        "swe-2.1-priority": "Cost varies by effort",
        "other": "Check cost per effort",
        "duplicate": "",
        "unpriced": "No tier",
    }


def test_group_model_variants_preserves_speed_context_and_sidekick(plugin_module):
    ids = [
        "swe-2-1-medium", "swe-2-1", "swe-2-1-max", "swe-2-1-max-lightning",
        "claude-opus-4-6-1m", "claude-opus-4-6-thinking-1m",
        "fusion-main-high-sidekick-swe-2-medium", "fusion-main-max-sidekick-swe-2-medium",
        "fusion-main-high-sidekick-swe-2-high",
    ]
    families = plugin_module.group_model_variants(plugin_module.parse_models_json(json.dumps(ids)))
    assert list(families) == [
        "swe-2-1", "swe-2-1-lightning", "claude-opus-4-6-1m",
        "fusion-main-sidekick-swe-2-medium", "fusion-main-sidekick-swe-2-high",
    ]
    assert families["swe-2-1"].default_id == "swe-2-1"
    assert families["swe-2-1"].variants == {"medium": "swe-2-1-medium", "max": "swe-2-1-max"}
    assert families["claude-opus-4-6-1m"].variants == {
        "none": "claude-opus-4-6-1m", "high": "claude-opus-4-6-thinking-1m",
    }


def test_text_catalog_keeps_dotted_picker_versions(plugin_module):
    output = (
        "SWE-2.1 (swe-2.1)\n"
        "  swe-2-1-medium  SWE-2.1 Medium\n"
        "  swe-2-1  SWE-2.1\n"
        "  swe-2-1-max-lightning  SWE-2.1 Ultrafast Max\n"
    )
    families = plugin_module.group_model_variants(plugin_module.parse_models_text(output))
    assert [family.row["id"] for family in families.values()] == ["swe-2.1", "swe-2.1-lightning"]
    assert families["swe-2-1"].row["label"] == "SWE-2.1"
    assert families["swe-2-1"].variants["medium"] == "swe-2-1-medium"


def test_parse_models_json_accepts_models_envelope(plugin_module):
    payload = {"models": [{"id": "opus", "aliases": ["high"]}, {"id": "opus"}]}
    assert plugin_module.parse_models_json(json.dumps(payload)) == [
        {"id": "opus", "label": "opus", "note": "aliases: high"}
    ]


@pytest.mark.parametrize("output", ["", "Not logged in.", "{", json.dumps({"error": "boom"}), json.dumps(42)])
def test_parse_models_json_rejects_non_catalog_output(plugin_module, output):
    assert plugin_module.parse_models_json(output) == []


def test_parse_models_text_reads_indented_rows_only(plugin_module):
    output = (
        "Available models\n\nClaude Opus (claude-opus)\n"
        "  claude-opus-high                     Claude Opus High\n"
        "  aliases: opus\n"
        "  swe-1-6-fast\n"
        "  claude-opus-high                     duplicate\n"
    )
    assert plugin_module.parse_models_text(output) == [
        {"id": "claude-opus-high", "label": "Claude Opus High", "note": ""},
        {"id": "swe-1-6-fast", "label": "swe-1-6-fast", "note": ""},
    ]


@pytest.mark.parametrize(
    ("output", "returncode", "expected"),
    [
        (LOGGED_OUT_TEXT, 0, False),
        ("Logged in as tester@example.com\n", 0, True),
        ("Logged in as tester@example.com\n", 1, False),
        ("", 0, False),
        ("Error: Not logged in. Run `devin auth login`.", 0, False),
        ("Not authenticated", 0, False),
    ],
)
def test_parse_auth_status_uses_output_not_exit_code(plugin_module, output, returncode, expected):
    assert plugin_module.parse_auth_status(output, returncode) is expected


@pytest.mark.parametrize(
    ("args", "model", "expected"),
    [
        (["acp"], "opus", ["acp", "--model", "opus"]),
        (["acp"], "", ["acp"]),
        (["acp"], "devin-acp", ["acp"]),
        (["acp", "--model", "gpt"], "opus", ["acp", "--model", "gpt"]),
        (["acp", "--model=opus"], "swe-2-1", ["acp", "--model=opus"]),
        (["acp", "--cloud"], "opus", ["acp", "--cloud"]),
        (["acp", "--model-extra=x"], "opus", ["acp", "--model-extra=x", "--model", "opus"]),
    ],
)
def test_with_model_flag(plugin_module, args, model, expected):
    assert plugin_module.with_model_flag(args, model) == expected


# --- command resolution -------------------------------------------------------------------


def test_resolve_command_honors_env(plugin_module, monkeypatch):
    assert plugin_module.resolve_command() == "devin"
    monkeypatch.setenv("DEVIN_CLI_PATH", "/opt/devin/bin/devin")
    assert plugin_module.resolve_command() == "/opt/devin/bin/devin"
    monkeypatch.setenv("HERMES_DEVIN_ACP_COMMAND", "/custom/devin")
    assert plugin_module.resolve_command() == "/custom/devin"


# --- profile -----------------------------------------------------------------------------


def test_profile_matches_upstream_external_process_contract(plugin_module):
    profile = plugin_module.devin_acp
    assert plugin_module.registered_profiles == [profile]
    assert profile.name == "devin-acp"
    assert "devin" in profile.aliases
    assert profile.auth_type == "external_process"
    assert profile.api_mode == "chat_completions"
    assert profile.env_vars == ()
    assert profile.base_url == "acp://devin"
    assert profile.supports_health_check is False
    assert profile.process_command == "devin"
    assert profile.process_args == ("acp",)
    assert profile.process_command_env_vars == ("HERMES_DEVIN_ACP_COMMAND", "DEVIN_CLI_PATH")
    assert profile.process_args_env_var == "HERMES_DEVIN_ACP_ARGS"
    assert profile.login_args == ("auth", "login")
    assert profile.fallback_models and all(isinstance(m, str) for m in profile.fallback_models)


def _completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["devin"], returncode, stdout=stdout, stderr="")


def test_setup_status_reports_missing_cli(plugin_module, monkeypatch):
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: None)
    status = plugin_module.devin_acp.setup_status()
    assert status["available"] is False
    assert status["logged_in"] is False
    assert "cli.devin.ai" in status["detail"]


def test_setup_status_detects_logged_out_despite_zero_exit(plugin_module, monkeypatch):
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", lambda *a, **k: _completed(LOGGED_OUT_TEXT))
    status = plugin_module.devin_acp.setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert status["login_command"] == ["/usr/bin/devin", "auth", "login"]
    assert "devin auth login" in status["detail"]


def test_setup_status_detects_logged_in(plugin_module, monkeypatch):
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", lambda *a, **k: _completed("Logged in as tester\n"))
    status = plugin_module.devin_acp.setup_status()
    assert status["available"] is True
    assert status["logged_in"] is True
    assert status["plan"] == "Devin CLI"


def test_setup_status_reports_timeout_as_unavailable(plugin_module, monkeypatch):
    def timeout(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="devin", timeout=1)

    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", timeout)
    status = plugin_module.devin_acp.setup_status()
    assert status["available"] is False
    assert status["logged_in"] is False
    assert "did not respond" in status["detail"]


def test_discover_models_prefers_json_output(plugin_module, monkeypatch):
    calls = []

    def run(cmd, **_k):
        calls.append(cmd)
        return _completed(json.dumps(MODELS))

    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", run)
    rows = plugin_module.devin_acp.discover_models()
    assert [row["id"] for row in rows] == PICKER_IDS
    assert [row["label"] for row in rows[:2]] == ["Claude Opus", "Claude Opus Fast"]
    assert calls == [["/usr/bin/devin", "models", "list", "--format", "json"]]
    assert plugin_module.devin_acp.fetch_models() == PICKER_IDS


@pytest.mark.parametrize("json_exit_code", [0, 2])
def test_discover_models_falls_back_to_text_listing(plugin_module, monkeypatch, json_exit_code):
    outputs = iter([
        _completed("error: unexpected argument '--format'", json_exit_code),
        _completed("Models:\n  opus  Claude Opus\n  swe-1-6-fast  SWE\n"),
    ])
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", lambda cmd, **_k: next(outputs))
    assert plugin_module.devin_acp.discover_models() == [
        {"id": "opus", "label": "Claude Opus", "note": ""},
        {"id": "swe-1-6-fast", "label": "SWE", "note": ""},
    ]


@pytest.mark.parametrize("stdout, code", [("Error: Not logged in.", 0), ("", 1), ("{not json", 0)])
def test_discover_models_returns_none_without_a_catalog(plugin_module, monkeypatch, stdout, code):
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", lambda cmd, **_k: _completed(stdout, code))
    assert plugin_module.devin_acp.discover_models() is None
    assert plugin_module.devin_acp.fetch_models() is None


def test_discover_models_returns_none_when_cli_missing(plugin_module, monkeypatch):
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: None)
    assert plugin_module.devin_acp.discover_models() is None
    assert plugin_module.devin_acp.fetch_models() is None


def test_create_client_builds_on_hermes_acp_client_and_binds_model_per_request(plugin_module):
    client = plugin_module.devin_acp.create_client(
        api_key="devin-acp", base_url="acp://devin", command="/opt/devin", args=["acp", "--agent-type", "x"]
    )
    assert isinstance(client, StrictACPClient)
    assert client.HERMES_SKIP_TRANSPORT_WRAP is True

    assert client._run_prompt("hi", timeout_seconds=1, model="opus") == ("echo:hi", "")
    client._run_prompt("hi", timeout_seconds=1, model=None)
    client._run_prompt("hi", timeout_seconds=1, model="devin-acp")
    assert client.spawned_args == [
        ["/opt/devin", "--permission-mode", "normal", "acp", "--agent-type", "x", "--model", "opus"],
        ["/opt/devin", "--permission-mode", "normal", "acp", "--agent-type", "x"],
        ["/opt/devin", "--permission-mode", "normal", "acp", "--agent-type", "x"],
    ]
    assert client._acp_args == ["--permission-mode", "normal", "acp", "--agent-type", "x"]


def test_create_client_defaults_to_devin_launch_and_placeholders(plugin_module):
    client = plugin_module.devin_acp.create_client()
    assert (client.api_key, client.base_url) == ("devin-acp", "acp://devin")
    client._run_prompt("hi", timeout_seconds=1, model="opus")
    assert client.spawned_args == [["devin", "--permission-mode", "normal", "acp", "--model", "opus"]]


def test_create_client_honors_launch_overrides(plugin_module, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_COMMAND", "/custom/devin")
    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "acp --agent-type 'my agent'")
    client = plugin_module.devin_acp.create_client(api_key="devin-acp", base_url="acp://devin")
    client._run_prompt("hi", timeout_seconds=1, model="opus")
    assert client.spawned_args == [
        ["/custom/devin", "--permission-mode", "normal", "acp", "--agent-type", "my agent", "--model", "opus"]
    ]
    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "acp --cloud")
    client = plugin_module.devin_acp.create_client(api_key="devin-acp", base_url="acp://devin")
    client._run_prompt("hi", timeout_seconds=1, model="opus")
    assert client.spawned_args == [["/custom/devin", "--permission-mode", "normal", "acp", "--cloud"]]


def test_client_passes_reasoning_effort_through_to_hermes(plugin_module):
    client = plugin_module.devin_acp.create_client(command="devin", args=["acp"])
    client._run_prompt("hi", timeout_seconds=1, model="opus", reasoning_effort="high")
    client._run_prompt("hi", timeout_seconds=1, model="opus")
    assert client.reasoning_efforts == ["high", None]
    assert client.spawned_args == [["devin", "--permission-mode", "normal", "acp", "--model", "opus"]] * 2


def test_off_catalog_model_keeps_the_base_hook_result(plugin_module, monkeypatch):
    base = ({}, {"reasoning_effort": "high"})
    monkeypatch.setattr(plugin_module.ProviderProfile, "build_api_kwargs_extras", lambda self, **_kw: base)
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: None)
    profile = plugin_module.devin_acp
    assert profile.build_api_kwargs_extras(reasoning_config={"effort": "high"}, model="opus") == base
    assert profile.build_api_kwargs_extras(reasoning_config={"effort": "high"}, model="") == base


def test_failed_discovery_is_cached_between_turns(plugin_module, monkeypatch):
    calls = []

    def run(cmd, **_k):
        calls.append(cmd)
        return _completed("Error: Not logged in.", 1)

    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", run)
    profile = plugin_module.devin_acp
    profile.build_api_kwargs_extras(reasoning_config={"effort": "high"}, model="opus")
    first = len(calls)
    profile.build_api_kwargs_extras(reasoning_config={"effort": "high"}, model="opus")
    assert first > 0
    assert len(calls) == first


def test_cli_calls_use_hermes_sanitized_environment(plugin_module, monkeypatch):
    sanitized = {"PATH": "/usr/bin"}
    seen = []
    monkeypatch.setattr(sys.modules["agent.acp_client"], "_build_subprocess_env", lambda: sanitized)
    monkeypatch.setattr(plugin_module.shutil, "which", lambda _cmd: "/usr/bin/devin")
    monkeypatch.setattr(plugin_module.subprocess, "run", lambda cmd, **k: seen.append(k["env"]) or _completed("Logged in as t\n"))
    plugin_module.devin_acp.setup_status()
    plugin_module.devin_acp.discover_models()
    assert seen and all(env is sanitized for env in seen)

