"""Load the plugin through a real Hermes Agent checkout (``HERMES_AGENT_ROOT``).

Covers the full path a user hits: plugin discovery from ``HERMES_HOME``, the
``external_process`` credential/status resolvers, model discovery, and a complete
ACP round trip through Hermes' own client against ``tests/fake_devin.py``.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import warnings

import pytest

from tests.conftest import (
    FAKE_DEVIN,
    HERMES_ACP_CLIENT_ATTRIBUTES,
    HERMES_PROFILE_FIELDS,
)
from tests.fake_devin import MODEL_IDS, PICKER_IDS

pytestmark = pytest.mark.usefixtures("hermes_root")


def _norm(path) -> str:
    """Compare CLI paths the way the OS does.

    Windows resolves case-insensitively and ``shutil.which`` echoes the PATHEXT casing
    (``devin.CMD``) rather than the name written to disk (``devin.cmd``).
    """
    return os.path.normcase(str(path))


def test_strict_stubs_match_real_hermes_classes():
    from agent.acp_client import ACPClient
    from providers.base import ProviderProfile

    real_fields = {field.name for field in dataclasses.fields(ProviderProfile)}
    assert set(HERMES_PROFILE_FIELDS) <= real_fields
    for hook in ("create_client", "setup_status", "discover_models", "fetch_models"):
        assert callable(getattr(ProviderProfile, hook))
    for name in HERMES_ACP_CLIENT_ATTRIBUTES:
        assert hasattr(ACPClient, name), name
    # The plugin drives these directly: the stateless path uses ``_run_prompt``; the resident
    # transport (ACP-02) calls the others, so a rename upstream has to fail here, not at runtime.
    for hook in ("_run_prompt", "_session", "_spawn", "_handle_server_message",
                 "_request_error", "early_exit_error", "_terminate_process", "_release_process", "close"):
        assert callable(getattr(ACPClient, hook)), hook


def test_plugin_is_discovered_and_registered(providers):
    profile = providers.get_provider_profile("devin-acp")
    assert type(profile).__name__ == "DevinACPProfile"
    assert profile.auth_type == "external_process"
    assert providers.get_provider_profile("devin").name == "devin-acp"
    assert "devin-acp" in {p.name for p in providers.list_providers()}
    assert profile.process_command == "devin"
    assert profile.process_args == ("acp",)


def test_sign_in_hint_is_the_devin_login(providers, fake_devin):
    from agent.turn_failure_copy import oauth_relogin_command

    hint = oauth_relogin_command("devin-acp")
    # Hermes renders POSIX quoting on POSIX and ``subprocess.list2cmdline`` on Windows, so
    # compare the parts rather than the quoting: the resolved CLI plus the declared login args.
    assert _norm(hint).startswith(_norm(fake_devin.path))
    assert hint.endswith("auth login")


def test_external_process_resolvers_see_the_plugin(providers, fake_devin):
    from hermes_cli.auth import (
        get_external_process_provider_status,
        resolve_external_process_provider_credentials,
    )

    status = get_external_process_provider_status("devin-acp")
    assert status["configured"] is True
    assert _norm(status["resolved_command"]) == _norm(fake_devin.path)
    assert status["args"] == ["acp"]

    creds = resolve_external_process_provider_credentials("devin-acp")
    assert _norm(creds["command"]) == _norm(fake_devin.path)
    assert creds["base_url"] == "acp://devin"


def test_setup_status_and_catalog_against_cli(providers, fake_devin, monkeypatch):
    from hermes_cli.models import provider_model_ids

    profile = providers.get_provider_profile("devin-acp")

    monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "0")
    status = profile.setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert [_norm(part) for part in status["login_command"]] == [_norm(fake_devin.path), "auth", "login"]
    assert profile.discover_models() is None

    monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "1")
    assert profile.setup_status()["logged_in"] is True
    rows = profile.discover_models()
    assert [row["id"] for row in rows] == PICKER_IDS
    assert profile.fetch_models() == PICKER_IDS
    picker = provider_model_ids("devin-acp")
    assert set(PICKER_IDS).issubset(picker)
    assert set(MODEL_IDS).difference(PICKER_IDS).isdisjoint(picker)


@pytest.mark.parametrize(
    ("model", "effort", "expected_model"),
    [
        ("claude-opus", "medium", "claude-opus-medium"),
        ("claude-opus-fast", "high", "claude-opus-high-fast"),
        ("claude-opus", "ultra", "claude-opus-high"),
        ("claude-opus-medium", "high", "claude-opus-medium"),
        ("swe-1-6-fast", "none", "swe-1-6-none-fast"),
        ("swe-1.6-fast", "none", "swe-1-6-none-fast"),
        ("swe-1-6-fast", "", "swe-1-6-fast"),
    ],
)
def test_acp_round_trip_binds_selected_model(providers, fake_devin, tmp_path, model, effort, expected_model):
    from agent.transports.chat_completions import ChatCompletionsTransport
    from hermes_cli.auth import resolve_external_process_provider_credentials
    from hermes_constants import parse_reasoning_effort

    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    client = profile.create_client(
        api_key=creds["api_key"], base_url=creds["base_url"], command=creds["command"],
        args=creds["args"], acp_cwd=str(tmp_path),
    )
    assert client.HERMES_SKIP_TRANSPORT_WRAP is True

    kwargs = ChatCompletionsTransport().build_kwargs(
        model, [{"role": "user", "content": "ping"}],
        provider_profile=profile, reasoning_config=parse_reasoning_effort(effort), timeout=60,
    )
    response = client.chat.completions.create(**kwargs)
    assert response.choices[0].message.content == f"pong from {expected_model}"

    events = [json.loads(line) for line in fake_devin.log.read_text().splitlines()]
    spawn = next(event for event in events if "argv" in event)
    assert spawn["argv"] == ["acp", "--model", expected_model]
    prompt = next(event for event in events if "prompt" in event)
    assert prompt["model"] == expected_model
    assert "ping" in prompt["prompt"]
    assert client._acp_args == ["--permission-mode", "normal", *creds["args"]]  # Model binding cleared.


def _client(profile, creds, tmp_path, **overrides):
    kwargs = {"api_key": creds["api_key"], "base_url": creds["base_url"], "command": creds["command"],
              "args": creds["args"], "acp_cwd": str(tmp_path)}
    return profile.create_client(**{**kwargs, **overrides})


def test_explicit_model_arg_is_not_duplicated_at_spawn(providers, fake_devin, tmp_path, monkeypatch):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    monkeypatch.setenv("HERMES_DEVIN_ACP_ARGS", "acp --model=swe-2-1-high")
    profile = providers.get_provider_profile("devin-acp")
    client = _client(profile, resolve_external_process_provider_credentials("devin-acp"), tmp_path)
    client.chat.completions.create(model="swe-2-1-medium", messages=[{"role": "user", "content": "ping"}], timeout=60)
    events = [json.loads(line) for line in fake_devin.log.read_text().splitlines()]
    assert [event["argv"] for event in events if "argv" in event] == [["acp", "--model=swe-2-1-high"]]


@pytest.mark.parametrize("kind", ["image_url", "input_image", "image"])
def test_image_input_is_not_silently_discarded(providers, fake_devin, tmp_path, kind):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    profile = providers.get_provider_profile("devin-acp")
    client = _client(profile, resolve_external_process_provider_credentials("devin-acp"), tmp_path)
    image = {"type": kind, "image_url": {"url": "data:image/png;base64,AA=="}}
    text = {"type": "text", "text": "What color?"}
    for content in ([text, image], [image], image):
        messages = [{"role": "user", "content": content}]
        result = client.chat.completions.create(model="swe-1-6-fast", messages=messages)
        notice = result.choices[0].message.content
        assert "text-only" in notice and "not sent" in notice and "base64" not in notice
    # Hermes can merge adjacent user turns after an exception. A local notice
    # must complete the turn so a text-only follow-up can reach the model.
    history = [
        {"role": "user", "content": [text, image]},
        {"role": "assistant", "content": notice},
        {"role": "user", "content": [{"type": "text", "text": "New question"}]},
    ]
    response = client.chat.completions.create(model="swe-1-6-fast", messages=history)
    assert history[0]["content"][1] == image
    assert response.choices[0].message.content == "pong from swe-1-6-fast"
    events = [json.loads(line) for line in fake_devin.log.read_text().splitlines()]
    prompts = [event["prompt"] for event in events if "prompt" in event]
    assert len(prompts) == 1
    assert "New question" in prompts[0] and "[image omitted]" in prompts[0]
    assert "base64" not in prompts[0]


def test_loading_and_using_the_plugin_emits_no_deprecation_warning(providers, fake_devin, tmp_path, monkeypatch):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    alias = sys.modules.get("agent.copilot_acp_client")
    if alias is not None:
        monkeypatch.setattr(alias, "_warned", False)  # it warns once per process
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        profile = providers.get_provider_profile("devin-acp")
        client = _client(profile, resolve_external_process_provider_credentials("devin-acp"), tmp_path)
        client.chat.completions.create(model="swe-1-6-fast", messages=[{"role": "user", "content": "ping"}], timeout=60)
    assert [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)] == []


def test_missing_cli_error_names_devin_and_its_installer(providers, fake_devin, tmp_path):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    missing = tmp_path / "no-such-dir" / "devin"
    client = _client(profile, creds, tmp_path, command=str(missing), args=["acp"])
    with pytest.raises(RuntimeError) as error:
        client.chat.completions.create(model="opus", messages=[{"role": "user", "content": "ping"}], timeout=10)
    assert str(error.value) == (
        f"Could not start Devin ACP command '{missing}'. Install it from https://cli.devin.ai/install.sh "
        "or set HERMES_DEVIN_ACP_COMMAND/DEVIN_CLI_PATH."
    )


def test_logged_out_cli_error_names_devin_login(providers, fake_devin, tmp_path, monkeypatch):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "0")
    profile = providers.get_provider_profile("devin-acp")
    client = _client(profile, resolve_external_process_provider_credentials("devin-acp"), tmp_path)
    with pytest.raises(RuntimeError) as error:
        client.chat.completions.create(model="opus", messages=[{"role": "user", "content": "ping"}], timeout=60)
    assert str(error.value) == (
        "Devin ACP session/prompt failed: Please log in to use Devin. Run `devin auth login`, then retry."
    )


def test_cli_calls_do_not_receive_github_token(providers, fake_devin, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_must_not_leak")
    profile = providers.get_provider_profile("devin-acp")
    assert profile.setup_status()["logged_in"] is True
    assert profile.discover_models()
    events = [json.loads(line) for line in fake_devin.log.read_text().splitlines()]
    calls = [event for event in events if "cli" in event]
    assert {tuple(event["cli"]) for event in calls} >= {("auth", "status"), ("models", "list")}
    assert not any(event["has_gh_token"] for event in calls)



SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("response_format,expected", [
    ({"type": "json_schema", "json_schema": {"name": "trip", "schema": SCHEMA}}, json.dumps(SCHEMA)),
    ({"type": "json_object"}, "must be only one JSON object"),
    ({"type": "text"}, None),
    (None, None),
])
def test_response_format_reaches_the_prompt(providers, fake_devin, tmp_path, nested, response_format, expected):
    from hermes_cli.auth import resolve_external_process_provider_credentials

    profile = providers.get_provider_profile("devin-acp")
    client = _client(profile, resolve_external_process_provider_credentials("devin-acp"), tmp_path)
    messages = [{"role": "user", "content": "Trip: Almaty."}]
    request = {"extra_body": {"response_format": response_format}} if nested else {"response_format": response_format}
    client.chat.completions.create(model="swe-1-6-fast", messages=messages, timeout=60, **request)
    prompt = next(e["prompt"] for e in map(json.loads, fake_devin.log.read_text().splitlines()) if "prompt" in e)
    assert "Trip: Almaty." in prompt
    assert (prompt.count(expected) == 1) if expected else ("final answer must" not in prompt)
    assert messages == [{"role": "user", "content": "Trip: Almaty."}]


@pytest.mark.skipif(os.name == "nt", reason="~/.local/bin is a POSIX install location")
@pytest.mark.parametrize("override", [None, "/no/such/devin"])
def test_setup_and_catalog_use_the_cli_hermes_launches(providers, tmp_path, monkeypatch, override):
    launcher_module = pytest.importorskip("hermes_cli.auth_external_process")
    if override and not hasattr(launcher_module, "external_process_command_and_path"):
        pytest.skip("this Hermes has no stale-override fallback")
    from hermes_cli.auth import resolve_external_process_provider_credentials

    launcher = tmp_path / "my home" / ".local" / "bin" / "devin"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_DEVIN}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "my home"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # What a service or desktop launch has.
    monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "1")
    monkeypatch.delenv("DEVIN_CLI_PATH", raising=False)
    monkeypatch.delenv("HERMES_DEVIN_ACP_COMMAND", raising=False)
    if override:
        monkeypatch.setenv("HERMES_DEVIN_ACP_COMMAND", override)

    assert resolve_external_process_provider_credentials("devin-acp")["command"] == str(launcher)
    profile = providers.get_provider_profile("devin-acp")
    status = profile.setup_status()
    assert (status["available"], status["logged_in"]) == (True, True)
    assert status["login_command"] == [str(launcher), "auth", "login"]
    assert [row["id"] for row in profile.discover_models()] == PICKER_IDS
    monkeypatch.delenv("FAKE_DEVIN_LOGGED_IN")
    assert f"Run: '{launcher}' auth login" in profile.setup_status()["detail"]
