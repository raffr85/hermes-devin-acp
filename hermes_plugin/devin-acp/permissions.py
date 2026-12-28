"""Profile-local Devin CLI launch policy. Hermes handles all ACP permissions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

PERMISSION_MODES = ("normal", "accept-edits", "smart", "dangerous", "autonomous")
# Catalog install, provider-directory install, then the legacy provider ID.
PLUGIN_SETTING_IDS = ("hermes-devin-acp", "model-providers/devin-acp", "devin-acp")


@dataclass(frozen=True)
class ProfileScope:
    home: str
    session: str = field(default="", repr=False)
    bound: bool = False


def _child_session_id() -> str:
    """Match Hermes' child session without constructing a credential-bearing environment."""
    from gateway import session_context

    name = "HERMES_SESSION_ID"
    if not session_context.session_context_engaged():
        return session_context.get_session_env(name)
    # Once a gateway has bound a session, os.environ may mirror another turn.
    if hasattr(session_context, "bound_session_env"):
        return session_context.bound_session_env(name)
    # Hermes 0.23.2 has only the context reader used by its own child bridge.
    value = session_context._bound_session_value(name)
    return "" if value is session_context._UNSET else value


def profile_key() -> ProfileScope | None:
    """Follow Hermes' served home, including a scope stamped without a home override."""
    from agent.secret_scope import current_secret_scope_home, is_multiplex_active
    from hermes_constants import get_hermes_home_override, hermes_home_key
    from hermes_scope import current_scope

    scope = current_scope()
    if scope is not None and not scope.is_local:
        raise RuntimeError("Devin ACP requires a local Hermes profile.")
    home = get_hermes_home_override() or current_secret_scope_home()
    if not home and is_multiplex_active():
        return None  # An unbound task cannot reuse the launch profile's state.
    # A gateway session can contribute its own subprocess environment. Only
    # its public session identifier belongs in the key, never those values.
    return ProfileScope(hermes_home_key(home or None), _child_session_id(), bool(home))


def permission_mode() -> str:
    """Read only the active profile's plugin settings. Missing or invalid means normal."""
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
    except Exception:  # noqa: BLE001 - An unavailable config cannot opt into a CLI mode.
        return "normal"
    # Hermes can return the last readable mapping with a read_error attached.
    # That fallback cannot authorize a previously selected CLI mode.
    if getattr(config, "read_error", None) is not None:
        return "normal"
    for plugin_id in PLUGIN_SETTING_IDS:
        value = config
        for part in ("plugins", "entries", plugin_id, "settings", "permission_mode"):
            if not isinstance(value, Mapping) or part not in value:
                break
            value = value[part]
        else:
            mode = value.strip().lower() if isinstance(value, str) else ""
            return mode if mode in PERMISSION_MODES else "normal"
    return "normal"


@dataclass(frozen=True)
class LaunchPolicy:
    profile: ProfileScope | None
    mode: str

    def apply(self, args: tuple[str, ...]) -> list[str]:
        index = args.index("acp") if "acp" in args else 0
        return [*args[:index], "--permission-mode", self.mode, *args[index:]]


def launch_policy() -> LaunchPolicy:
    """Snapshot the profile and its mode together before pool lookup or spawn."""
    from hermes_constants import (
        hermes_home_key,
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    profile = profile_key()
    home = profile.home if profile else None
    # A stamped child can belong to a different home than load_config_readonly().
    token = set_hermes_home_override(home) if home and home != hermes_home_key() else None
    try:
        mode = permission_mode() if home else "normal"
    finally:
        if token is not None:
            reset_hermes_home_override(token)
    # Always pass normal too. Without a flag, a shared Devin configuration
    # file or child environment could choose a different mode for this profile.
    return LaunchPolicy(profile, mode)


def without_permission_flags(args: list[str]) -> tuple[str, ...]:
    """Hermes may already have copied process-wide raw arguments into this client."""
    result = []
    remaining = iter(args)
    for arg in remaining:
        if arg == "--permission-mode":
            value = next(remaining, "")
            if not value or value.startswith("-") or value == "acp":
                raise ValueError(
                    "Missing --permission-mode value. Configure permission_mode in the Hermes profile."
                )
        elif not arg.startswith("--permission-mode="):
            result.append(arg)
    return tuple(result)
