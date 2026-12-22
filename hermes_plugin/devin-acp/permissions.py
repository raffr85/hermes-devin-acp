"""Explicit CLI settings and one-time ACP permission decisions."""

from __future__ import annotations

import os
from typing import Any

PERMISSION_MODE_ENV_VAR = "HERMES_DEVIN_ACP_PERMISSION_MODE"
PERMISSION_MODE_SETTING = "permission_mode"
PERMISSION_MODES: tuple[str, ...] = ("normal", "accept-edits", "smart", "dangerous", "autonomous")
DEFAULT_PERMISSION_MODE = "normal"
#: Modes that let the agent act without asking — documented as dangerous, never a default.
UNSAFE_PERMISSION_MODES: tuple[str, ...] = ("dangerous", "autonomous")
AUTO_APPROVE_ENV_VAR = "HERMES_DEVIN_ACP_AUTO_APPROVE"
AUTO_APPROVE_SETTING = "auto_approve_permissions"
#: Permission request kinds Hermes may approve on Devin's behalf.
PERMISSION_KINDS: tuple[str, ...] = ("execute", "edit", "read")
#: ``plugins.entries.<id>.settings`` — the loader keys the entry by manifest key or name.
PLUGIN_SETTING_IDS: tuple[str, ...] = ("devin-acp", "hermes-devin-acp")


def plugin_setting(key: str, default: Any = None) -> Any:
    """One value under ``plugins.entries.<id>.settings``, from the active profile's config.

    Read on every call, so ``hermes plugins config devin-acp`` applies to the next spawn without a
    restart. Unreadable config, a missing entry and a missing key all mean "not set".
    """
    try:
        from collections.abc import Mapping

        from hermes_cli.config import load_config_readonly

        value: Any = load_config_readonly()
    except Exception:  # noqa: BLE001 - an unreadable config means "not set", never a failed spawn
        return default
    for plugin_id in PLUGIN_SETTING_IDS:
        candidate: Any = value
        for segment in ("plugins", "entries", plugin_id, "settings", key):
            if not isinstance(candidate, Mapping) or segment not in candidate:
                candidate = None
                break
            candidate = candidate[segment]
        if candidate is not None:
            return candidate
    return default


def permission_mode() -> str:
    """``devin --permission-mode`` value: explicit environment, then plugin setting, then normal.

    An unknown value falls back to ``normal`` rather than reaching the CLI, and ``normal`` means the
    flag is not passed at all — existing users keep byte-identical launch arguments.
    """
    for raw in (os.getenv(PERMISSION_MODE_ENV_VAR, ""), plugin_setting(PERMISSION_MODE_SETTING, "")):
        mode = str(raw or "").strip().lower()
        if mode:
            return mode if mode in PERMISSION_MODES else DEFAULT_PERMISSION_MODE
    return DEFAULT_PERMISSION_MODE


def auto_approve_kinds() -> frozenset[str]:
    """Permission request kinds Hermes answers ``selected`` for; empty means deny (the default)."""
    raw = os.getenv(AUTO_APPROVE_ENV_VAR, "")
    if not str(raw or "").strip():
        raw = plugin_setting(AUTO_APPROVE_SETTING, "")
    kinds = {part.strip().lower() for part in str(raw or "").replace(";", ",").split(",")}
    return frozenset(kind for kind in kinds if kind in PERMISSION_KINDS)


def with_permission_mode(args: list[str]) -> list[str]:
    """Insert ``--permission-mode <mode>`` before the subcommand, never twice.

    ``devin --permission-mode dangerous acp --model <id>``: global options precede the subcommand,
    and ``--model`` stays after it.
    """
    mode = permission_mode()
    if mode == DEFAULT_PERMISSION_MODE or any(
        a == "--permission-mode" or a.startswith("--permission-mode=") for a in args
    ):
        return list(args)
    index = args.index("acp") if "acp" in args else 0
    return [*args[:index], "--permission-mode", mode, *args[index:]]


def _permission_kind(params: dict[str, Any]) -> str:
    """Which of ``execute``/``edit``/``read`` a ``session/request_permission`` is about."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    # Only protocol metadata can authorize an operation. Titles and inputs are free text.
    kind = tool_call.get("kind")
    return kind if isinstance(kind, str) and kind in PERMISSION_KINDS else ""


def permission_reply(msg: dict[str, Any], *, allow: frozenset[str]) -> dict[str, Any] | None:
    """The JSON-RPC answer that approves this permission request, or ``None`` to leave it refused.

    ``None`` is the default path: Hermes' own client answers ``cancelled``, exactly as before this
    provider had a setting. Approval picks the narrowest allow option the agent offered, requiring
    ``allow_once`` so nothing is granted for the rest of the session by accident.
    """
    if not allow:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if _permission_kind(params) not in allow:
        return None
    options = params.get("options")
    if not isinstance(options, list):
        return None
    chosen = next((opt for opt in options if isinstance(opt, dict) and opt.get("kind") == "allow_once"), {})
    option_id = chosen.get("optionId")
    if not isinstance(option_id, str):
        return None
    if (
        not option_id.strip()
        or sum(isinstance(opt, dict) and opt.get("optionId") == option_id for opt in options) != 1
    ):
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
    }
