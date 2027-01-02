"""Shared fixtures.

Two ways to load the plugin:

* ``plugin_module`` — against strict stand-ins for Hermes' ``ProviderProfile`` and
  ``agent.acp_client.ACPClient``. The profile only accepts the upstream field names in
  ``HERMES_PROFILE_FIELDS`` and raises ``TypeError`` on unknown keywords exactly like the
  real dataclass; a client subclass may only set the attributes in ``HERMES_ACP_CLIENT_ATTRIBUTES``.
* ``hermes_root`` — a real Hermes Agent checkout (``HERMES_AGENT_ROOT`` or the default
  install path). Tests using it verify both name lists against the real classes and load
  the plugin through Hermes' own discovery.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shlex
import shutil
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "hermes_plugin" / "devin-acp"
FAKE_DEVIN = Path(__file__).resolve().parent / "fake_devin.py"

# ProviderProfile dataclass fields the plugin relies on (providers/base.py upstream).
HERMES_PROFILE_FIELDS = (
    "name",
    "api_mode",
    "aliases",
    "display_name",
    "description",
    "signup_url",
    "env_vars",
    "base_url",
    "auth_type",
    "supports_health_check",
    "process_command",
    "process_args",
    "process_command_env_vars",
    "process_args_env_var",
    "fallback_models",
    "login_args",
)

_PROFILE_DEFAULTS = {
    "api_mode": "chat_completions",
    "aliases": (),
    "display_name": "",
    "description": "",
    "signup_url": "",
    "env_vars": (),
    "base_url": "",
    "auth_type": "api_key",
    "supports_health_check": True,
    "process_command": "",
    "process_args": (),
    "process_command_env_vars": (),
    "process_args_env_var": "",
    "fallback_models": (),
    "login_args": (),
}

# ACPClient class attributes a provider subclass may set (agent/acp_client.py upstream).
HERMES_ACP_CLIENT_ATTRIBUTES = (
    "default_command",
    "default_args",
    "command_env_vars",
    "args_env_var",
    "marker_base_url",
    "placeholder_model",
    "label",
    "missing_command_hint",
    "auth_required_hint",
    "unsupported_transport_hint",
    "close",
)


class StrictProviderProfile:
    """Keyword-only constructor mirroring the upstream dataclass field set."""

    def __init__(self, **settings):
        unknown = set(settings) - set(HERMES_PROFILE_FIELDS)
        if unknown:
            raise TypeError(
                f"ProviderProfile.__init__() got an unexpected keyword argument {min(unknown)!r}"
            )
        if "name" not in settings:
            raise TypeError("ProviderProfile.__init__() missing 1 required argument: 'name'")
        self.__dict__.update({**_PROFILE_DEFAULTS, **settings})

    def create_client(self, **client_kwargs):
        return None

    def build_api_kwargs_extras(self, *, reasoning_config=None, **context):
        return {}, {}

    def setup_status(self, **kwargs):
        return None

    def discover_models(self, **kwargs):
        return None

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        return None


class StrictACPClient:
    """Constructor and class-attribute surface of ``agent.acp_client.ACPClient``.

    ``_run_prompt`` records the argv each request would spawn instead of starting a process.
    """

    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True
    default_command = ""
    default_args: tuple[str, ...] = ()
    command_env_vars: tuple[str, ...] = ()
    args_env_var = ""
    marker_base_url = "acp://agent"
    placeholder_model = "acp"
    label = "ACP"
    missing_command_hint = ""
    auth_required_hint = None
    unsupported_transport_hint = ""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        unknown = {name for name in vars(cls) if not name.startswith("_")} - set(HERMES_ACP_CLIENT_ATTRIBUTES)
        unknown.discard("cancel")  # Optional hook: Hermes looks it up on the subclass.
        if unknown:
            raise TypeError(f"ACPClient has no class attribute {min(unknown)!r}")

    def __init__(self, *, api_key=None, base_url=None, default_headers=None, acp_command=None, acp_args=None,
                 acp_cwd=None, command=None, args=None, **_):
        self.api_key, self.base_url = api_key or self.placeholder_model, base_url or self.marker_base_url
        self._acp_command = acp_command or command or self._resolve_command()
        self._acp_args = list(acp_args or args or self._resolve_args())
        self.spawned_args: list[list[str]] = []
        self.reasoning_efforts: list[str | None] = []

    def _resolve_command(self):
        return next((v for name in self.command_env_vars if (v := os.getenv(name, "").strip())), "") or self.default_command

    def _resolve_args(self):
        override = os.getenv(self.args_env_var, "").strip() if self.args_env_var else ""
        return shlex.split(override) or list(self.default_args)

    def _run_prompt(self, prompt_text, *, timeout_seconds, model=None, reasoning_effort=None):
        self.spawned_args.append([self._acp_command, *self._acp_args])
        self.reasoning_efforts.append(reasoning_effort)
        return f"echo:{prompt_text}", ""


def load_plugin(module_name: str = "devin_acp_under_test"):
    spec = importlib.util.spec_from_file_location(
        module_name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plugin_module(monkeypatch):
    registered = []
    providers = types.ModuleType("providers")
    providers.register_provider = registered.append
    providers_base = types.ModuleType("providers.base")
    providers_base.ProviderProfile = StrictProviderProfile
    agent = types.ModuleType("agent")
    acp_client = types.ModuleType("agent.acp_client")
    acp_client.ACPClient = StrictACPClient
    acp_client._build_subprocess_env = lambda: dict(os.environ)
    monkeypatch.setitem(sys.modules, "providers", providers)
    monkeypatch.setitem(sys.modules, "providers.base", providers_base)
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.acp_client", acp_client)
    # A real checkout may be importable: keep it from finding the developer's own CLI.
    monkeypatch.setitem(sys.modules, "hermes_cli.auth_external_process", None)
    for var in ("HERMES_DEVIN_ACP_COMMAND", "DEVIN_CLI_PATH", "HERMES_DEVIN_ACP_ARGS"):
        monkeypatch.delenv(var, raising=False)
    module = load_plugin()
    scope = module.ProfileScope("test-profile")
    monkeypatch.setattr(module, "profile_key", lambda: scope)
    monkeypatch.setattr(module, "launch_policy", lambda: module.LaunchPolicy(scope, "normal"))
    module.registered_profiles = registered
    yield module
    for name in list(sys.modules):
        if name == "devin_acp_under_test" or name.startswith("devin_acp_under_test."):
            sys.modules.pop(name, None)


def find_hermes_root() -> Path | None:
    candidates = [os.environ.get("HERMES_AGENT_ROOT", "")]
    hermes_home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    candidates.append(os.path.join(hermes_home, "hermes-agent"))
    for candidate in candidates:
        if candidate and (Path(candidate) / "providers" / "base.py").is_file():
            return Path(candidate).resolve()
    return None


@pytest.fixture(scope="session")
def hermes_root() -> Path:
    root = find_hermes_root()
    if root is None:
        message = "Hermes Agent checkout not found; set HERMES_AGENT_ROOT to run integration tests"
        if os.environ.get("HERMES_DEVIN_ACP_REQUIRE_HERMES") == "1":
            pytest.fail(message)
        pytest.skip(message)
    if sys.version_info < (3, 11):
        pytest.skip("Hermes Agent requires Python 3.11 or newer")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """A throwaway HERMES_HOME holding this plugin, so Hermes' own discovery finds it."""
    home = tmp_path / "hermes-home"
    shutil.copytree(PLUGIN_DIR, home / "plugins" / "model-providers" / "devin-acp")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    for name in [m for m in sys.modules if m == "providers" or m.startswith("providers.")]:
        monkeypatch.delitem(sys.modules, name)
    return home


@pytest.fixture
def providers(hermes_home):
    """Hermes' provider registry, loaded from ``hermes_home``."""
    return importlib.import_module("providers")


@pytest.fixture
def devin(providers, fake_devin, tmp_path, monkeypatch):
    """Client factory over the fake CLI; the resident transport is on unless a test says otherwise."""
    from hermes_cli.auth import resolve_external_process_provider_credentials

    monkeypatch.setenv("HERMES_DEVIN_ACP_RESIDENT", "1")
    profile = providers.get_provider_profile("devin-acp")
    creds = resolve_external_process_provider_credentials("devin-acp")
    clients: list = []

    def build(**overrides):
        kwargs = {
            "api_key": creds["api_key"], "base_url": creds["base_url"],
            "command": creds["command"], "args": creds["args"], "acp_cwd": str(tmp_path),
        }
        kwargs.update(overrides)
        client = profile.create_client(**kwargs)
        clients.append(client)
        return client

    yield build
    # Module-level residency outlives a test's client, so tear every process down explicitly.
    sys.modules[type(profile).__module__].close_residents()
    for client in clients:
        client.close()


def _write_cli_launcher(bin_dir: Path) -> Path:
    """Write a ``devin`` launcher this OS resolves through PATH.

    POSIX uses a bash shim. Windows never resolves an extension-less file — ``shutil.which``
    walks PATHEXT — so the tests would silently pick up a real ``devin.EXE``; Windows gets a
    ``.cmd`` that forwards to the same Python stand-in. Both pass ``sys.argv`` through unchanged.
    """
    if os.name == "nt":
        launcher = bin_dir / "devin.cmd"
        launcher.write_text(f'@echo off\r\n"{sys.executable}" "{FAKE_DEVIN}" %*\r\n', newline="\r\n")
    else:
        launcher = bin_dir / "devin"
        launcher.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{FAKE_DEVIN}" "$@"\n')
        launcher.chmod(0o755)
    return launcher


@pytest.fixture
def fake_devin(tmp_path, monkeypatch):
    """A ``devin`` stand-in on PATH speaking the CLI subset the plugin uses, incl. ACP."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "fake-devin.log"
    script = _write_cli_launcher(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_DEVIN_LOG", str(log))
    monkeypatch.setenv("FAKE_DEVIN_LOGGED_IN", "1")
    for var in ("HERMES_DEVIN_ACP_COMMAND", "DEVIN_CLI_PATH", "HERMES_DEVIN_ACP_ARGS"):
        monkeypatch.delenv(var, raising=False)
    return types.SimpleNamespace(path=script, log=log)
