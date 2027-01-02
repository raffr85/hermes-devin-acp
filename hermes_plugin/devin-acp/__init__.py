"""Devin CLI provider for Hermes Agent via ACP.

Hermes launches ``devin acp`` over stdio through the upstream
``external_process`` provider contract (``process_command``/``process_args`` on
``ProviderProfile`` plus ``create_client``/``discover_models``/``setup_status``).
Authentication stays inside the official Devin CLI.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile

from .permissions import (
    LaunchPolicy,
    ProfileScope,
    launch_policy,
    profile_key,
    without_permission_flags,
)
from .resident import ResidentACPConnection as ResidentACPConnection
from .resident import (
    close_residents,
    resident_enabled,
    resident_turn,
    session_reuse_enabled,
)
from .resident import diagnostics as diagnostics
from .resident import resident_count as resident_count
from .sessions import (
    SessionRecord,
    _sessions,
    _state_is_unknown,
    messages_fingerprint,
    render_delta,
    system_fingerprint,
    tools_fingerprint,
)
from .sessions import SessionRegistry as SessionRegistry
from .sessions import session_registry as session_registry
from .streaming import stream_completion

PROVIDER_ID = "devin-acp"
DEFAULT_COMMAND = "devin"
DEFAULT_ARGS: tuple[str, ...] = ("acp",)
COMMAND_ENV_VARS: tuple[str, ...] = ("HERMES_DEVIN_ACP_COMMAND", "DEVIN_CLI_PATH")
ARGS_ENV_VAR = "HERMES_DEVIN_ACP_ARGS"
LOGIN_ARGS: tuple[str, ...] = ("auth", "login")
CLI_TIMEOUT_SECONDS = 8.0
CATALOG_TTL_SECONDS = 300.0

_TEXT_MODEL_LINE = re.compile(r"^ {2}(\S+)(?: {2,}(.*\S))?\s*$")
_TEXT_FAMILY_HEADER = re.compile(r"^\S.* \(([^\s()]+)\)\s*$")
_LOGGED_OUT_MARKERS = ("not logged in", "not authenticated", "auth login")
_ID_KEYS = ("model_uid", "id", "slug", "model_id", "model", "name")
_LABEL_KEYS = ("display_name", "displayName", "label", "title", "name")
_NOTE_KEYS = ("note", "description", "aliases")
_EFFORT_SUFFIX = re.compile(r"-(none|minimal|low|medium|high|xhigh|max|thinking)((?:-(?:fast|priority|lightning|1m))*)$")
_EFFORT_LABEL = re.compile(
    r"\s+(?:No Thinking|(?:Minimal|Low|Medium|High|XHigh|Max)(?: Thinking)?|Thinking)\b",
    re.IGNORECASE,
)


def resolve_command() -> str:
    """Executable name or path, honoring the override environment variables."""
    for var in COMMAND_ENV_VARS:
        value = os.getenv(var, "").strip()
        if value:
            return value
    return DEFAULT_COMMAND


def resolve_cli() -> tuple[str, str | None]:
    """Configured command and its executable, including the places only Hermes' launcher looks.

    A gateway or desktop launch often has no ``~/.local/bin`` in PATH. Hermes still starts model
    turns from there, and newer versions fall back to ``devin`` when an override went stale.
    """
    command = resolve_command()
    if resolved := shutil.which(command):
        return command, resolved
    try:
        import hermes_cli.auth_external_process as launcher
    except ImportError:
        return command, None
    if hasattr(launcher, "external_process_command_and_path"):
        return launcher.external_process_command_and_path(devin_acp)
    return command, launcher.resolve_external_process_command(command)  # Hermes 0.23.2


def run_cli(
    args: list[str] | tuple[str, ...],
    *,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str] | None:
    """Run ``devin <args>``; ``None`` when the CLI is missing or does not finish in time."""
    profile_key()  # Hosted activities cannot use local CLI credentials, including discovery.
    _, command = resolve_cli()
    if not command:
        return None
    # Same environment as model turns: Hermes strips bot, GitHub and infrastructure secrets.
    from agent.acp_client import _build_subprocess_env

    try:
        return subprocess.run(
            [command, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_build_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def parse_auth_status(output: str, returncode: int) -> bool:
    """``devin auth status`` exits 0 even when logged out, so the verdict comes from its text."""
    text = (output or "").strip()
    if returncode != 0 or not text:
        return False
    lowered = text.lower()
    return not any(marker in lowered for marker in _LOGGED_OUT_MARKERS)


def _first_str(entry: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if key == "aliases" and isinstance(value, list):
            aliases = [str(v).strip() for v in value if str(v).strip()]
            if aliases:
                return "aliases: " + ", ".join(aliases)
    return ""


def _holds_objects(value: Any) -> bool:
    return isinstance(value, dict) or (
        isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)
    )


def _walk_model_entries(node: Any, rows: list[dict[str, str]], *, family_slug: str = "") -> None:
    if isinstance(node, list):
        for item in node:
            _walk_model_entries(item, rows, family_slug=family_slug)
        return
    if not isinstance(node, dict):
        return
    variants = node.get("variants")
    if isinstance(variants, list):
        _walk_model_entries(variants, rows, family_slug=_first_str(node, ("slug", "family_uid")))
        return
    before = len(rows)
    for child in node.values():
        if _holds_objects(child):
            _walk_model_entries(child, rows, family_slug=family_slug)
    if len(rows) > before:
        return  # a family/container: its leaves are the models
    model_id = _first_str(node, _ID_KEYS)
    if model_id:
        label = _first_str(node, _LABEL_KEYS) or model_id
        row = {"id": model_id, "label": label, "note": _first_str(node, _NOTE_KEYS)}
        if tier := _first_str(node, ("cost_tier",)):
            row["cost_tier"] = tier
        if "." in family_slug:
            row["family_slug"] = family_slug
        rows.append(row)


def parse_models_json(output: str) -> list[dict[str, str]]:
    """Read model UIDs, labels, notes, and dotted family slugs from Devin's JSON catalog.

    Devin families list selectable models under ``variants``, each with a ``model_uid``.
    Also accepts bare ids, model objects, and catalogs with nested ``models`` lists.
    """
    try:
        payload = json.loads(output or "")
    except ValueError:
        return []
    rows: list[dict[str, str]] = []
    if isinstance(payload, list) and payload and all(isinstance(item, str) for item in payload):
        rows = [{"id": item.strip(), "label": item.strip(), "note": ""} for item in payload if item.strip()]
    else:
        _walk_model_entries(payload, rows)
    return _dedupe(rows)


def parse_models_text(output: str) -> list[dict[str, str]]:
    """Fallback for CLIs without ``--format json``: two-space indented ``<id>  <label>`` lines."""
    rows: list[dict[str, str]] = []
    family_slug = ""
    for line in (output or "").splitlines():
        if header := _TEXT_FAMILY_HEADER.match(line):
            family_slug = header[1]
            continue
        match = _TEXT_MODEL_LINE.match(line)
        if not match:
            continue
        model_id = match.group(1)
        if model_id.endswith(":"):
            continue
        row = {"id": model_id, "label": (match.group(2) or model_id).strip(), "note": ""}
        if "." in family_slug:
            row["family_slug"] = family_slug
        rows.append(row)
    return _dedupe(rows)


def _dedupe(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    unique: dict[str, dict[str, str]] = {}
    for row in rows:
        first = unique.setdefault(row["id"], row.copy())
        if first.get("cost_tier") != row.get("cost_tier"):
            # Keep the first label, but never infer a price from conflicting entries.
            first.pop("cost_tier", None)
    return list(unique.values())


@dataclass
class ModelFamily:
    row: dict[str, str]
    default_id: str
    variants: dict[str, str] = field(default_factory=dict)
    cost_tiers: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class ModelCatalog:
    profile: ProfileScope | None
    command: str
    fetched_at: float
    families: dict[str, ModelFamily]


def group_model_variants(rows: list[dict[str, str]]) -> dict[str, ModelFamily]:
    """Fold effort into the reasoning selector while keeping speed, context, and sidekick choices."""
    families: dict[str, ModelFamily] = {}
    model_ids = {row["id"] for row in rows}
    for row in rows:
        model_id = row["id"]
        primary, separator, sidekick = model_id.partition("-sidekick-")
        suffix = _EFFORT_SUFFIX.search(primary)
        family_id = (
            primary[:suffix.start()] + suffix[2] + separator + sidekick if suffix else model_id
        )
        if family_id not in families:
            family_row = row
            if suffix:
                head, joiner, partner = row["label"].partition(" + ")
                label = family_id if row["label"] == model_id else _EFFORT_LABEL.sub("", head, count=1) + joiner + partner
                family_row = {**row, "id": family_id, "label": label}
            families[family_id] = ModelFamily(row=family_row, default_id=model_id)
        family = families[family_id]
        family.cost_tiers.add(row.get("cost_tier", ""))
        if suffix:
            level = "high" if suffix[1] == "thinking" else suffix[1]
            family.variants[level] = model_id
            if suffix[1] == "thinking" and family_id in model_ids:
                family.variants.setdefault("none", family_id)
        else:
            family.row = row
            family.default_id = model_id
            label_suffix = _EFFORT_SUFFIX.search(row["label"].lower().replace(" ", "-"))
            if label_suffix and label_suffix[1] != "thinking":
                family.variants.setdefault(label_suffix[1], model_id)

    for family_id, family in families.items():
        # A picker row covers multiple efforts. Never advertise the first tier as
        # the price of the whole family when some tiers differ or are missing.
        tiers = family.cost_tiers
        if tiers != {""}:
            if "" in tiers:
                cost = "Check cost per effort"
            elif len(tiers) > 1:
                cost = "Cost varies by effort"
            else:
                cost = next(iter(tiers))
            note = family.row.get("note", "")
            family.row = {**family.row, "note": f"{cost} · {note}" if note else cost}
        slug = family.row.get("family_slug", "")
        uid_prefix = slug.replace(".", "-")
        if slug and (family_id == uid_prefix or family_id.startswith(uid_prefix + "-")):
            picker_id = slug + family_id[len(uid_prefix):]
            label = family.row["label"]
            family.row = {**family.row, "id": picker_id, "label": picker_id if label == family_id else label}

    return families


def explicit_model(args: tuple[str, ...]) -> str:
    """Apply the CLI override to both spawn and ACP session selection."""
    for index, arg in enumerate(args):
        if arg == "--model" and index + 1 < len(args):
            return args[index + 1].strip()
        if arg.startswith("--model="):
            return arg.partition("=")[2].strip()
    return ""


def with_model_flag(args: list[str], model: str) -> list[str]:
    """``devin acp --model <id>`` binds every session the child opens to the selected model."""
    model = (model or "").strip()
    if not model or model == PROVIDER_ID or any(
        arg in ("--model", "--cloud") or arg.startswith("--model=") for arg in args
    ):
        return list(args)
    return [*args, "--model", model]


def _text_only_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Mark historical images; None means the current turn needs an image."""
    result = list(messages)
    latest_user = True
    for index in reversed(range(len(result))):
        message = result[index]
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        parts = content if isinstance(content, list) else [content]
        rendered = []
        for part in parts:
            if isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image"):
                if latest_user:
                    return None
                rendered.append("[image omitted]")
            else:
                rendered.append(part)
        if rendered != parts:
            result[index] = {**message, "content": rendered}
        latest_user = False
    return result


def _format_instruction(kwargs: dict[str, Any], tools: Any) -> str:
    """The requested JSON reply as prompt text: ACP has no ``response_format`` field."""
    extra_body = kwargs.get("extra_body")
    nested = extra_body.get("response_format") if isinstance(extra_body, dict) else None
    wanted = nested or kwargs.get("response_format")
    kind = wanted.get("type") if isinstance(wanted, dict) else None
    if kind not in ("json_object", "json_schema"):
        return ""
    value = "JSON object" if kind == "json_object" else "JSON value"
    text = f"Your final answer must be only one {value}, without Markdown fences or other text."
    if tools:
        text += " This does not apply to <tool_call> blocks: when you call a tool, output only those."
    spec = wanted.get("json_schema") if kind == "json_schema" else None
    if isinstance(spec, dict) and (schema := spec.get("schema")):
        text += f" The final answer must match this JSON Schema:\n{json.dumps(schema, ensure_ascii=False)}"
    return text


@dataclass(eq=False)
class _LiveRequest:
    """One request ``cancel()`` may stop, and the process it holds right now, if any."""

    cancelled: threading.Event
    process: Any = None
    connection: Any = None


class _RequestState(threading.local):
    live: _LiveRequest | None = None
    policy: LaunchPolicy | None = None
    model: str = ""
    image_notice: bool = False
    pending: tuple | None = None
    conversation: str = ""
    tool_choice: Any = None
    format_instruction: str = ""
    connection: Any = None
    cancelled: Any = None
    messages: list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    created_session: str = ""
    on_update: Any = None


_client_class: type | None = None


def client_class() -> type:
    """Lazily build the client on Hermes' public ACP client (``agent.acp_client.ACPClient``)."""
    global _client_class
    if _client_class is not None:
        return _client_class

    from agent.acp_client import ACPClient

    class DevinACPClient(ACPClient):
        """``ACPClient`` pointed at ``devin acp`` with per-request model binding.

        The upstream client selects the model after ``session/new`` when the agent
        advertises it as a config option. Devin additionally honors ``--model`` at
        spawn, which also covers fuzzy names (``opus``) that are not option values,
        so the requested model is appended to the spawn arguments per call. Clients
        are shared across threads, hence the thread-local request state.
        """

        default_command = DEFAULT_COMMAND
        default_args = DEFAULT_ARGS
        command_env_vars = COMMAND_ENV_VARS
        args_env_var = ARGS_ENV_VAR
        marker_base_url = devin_acp.base_url
        placeholder_model = PROVIDER_ID
        label = "Devin ACP"
        missing_command_hint = f"Install it from https://cli.devin.ai/install.sh or set {'/'.join(COMMAND_ENV_VARS)}."
        auth_required_hint = f"Run `{DEFAULT_COMMAND} {' '.join(LOGIN_ARGS)}`, then retry."

        def __init__(self, **kwargs: Any):
            self._request_state = _RequestState()
            self._resident_owner = object()
            self._close_epoch = 0
            self._live_requests: set[_LiveRequest] = set()
            self._live_lock = threading.Lock()
            super().__init__(**kwargs)

        def close(self) -> None:
            close_residents(self)
            super().close()

        def cancel(self) -> None:
            """Stop: Hermes calls this from another thread while the request is still blocked.

            Without it Hermes only looks for HTTP sockets, finds none, and the CLI keeps
            generating. Only requests live at this moment are stopped: one still starting its
            process stops in ``_hold``, and a later one is not affected.
            """
            processes = []
            with self._live_lock:
                for live in self._live_requests:
                    live.cancelled.set()
                    if live.connection is not None:
                        live.connection.healthy = False  # The next turn must not pick it up while it exits.
                        live.connection.reason = "cancelled"
                    if live.process is not None:
                        processes.append(live.process)
            for process in processes:
                self._terminate_process(process)

        def _hold(self, process: Any, connection: Any = None) -> None:
            """Give the current request its process, unless Stop arrived before it had one."""
            live = self._request_state.live
            if live is None:
                return  # Model discovery, outside a completion.
            with self._live_lock:
                if not live.cancelled.is_set():
                    live.process, live.connection = process, connection
                    return
                if connection is not None and live.process is process:
                    connection.healthy = False  # Started for this request, so cancel() is ending it.
            raise RuntimeError(f"{self.label} request cancelled")

        def _drop(self) -> None:
            if (live := self._request_state.live) is not None:
                with self._live_lock:
                    live.process = live.connection = None

        @contextlib.contextmanager
        def _track(self, cancelled: threading.Event):
            """Let ``cancel()`` reach a request from its first step to its last."""
            live = _LiveRequest(cancelled)
            with self._live_lock:
                self._live_requests.add(live)
            try:
                yield live
            finally:
                with self._live_lock:
                    self._live_requests.discard(live)

        def _spawn(self) -> Any:
            process = super()._spawn()
            try:
                self._hold(process)
            except RuntimeError:
                self._release_process(process)
                raise
            return process

        @property
        def _acp_args(self) -> list[str]:
            state = self._request_state
            policy = state.policy or launch_policy()
            return with_model_flag(policy.apply(self._base_acp_args), state.model)

        @_acp_args.setter
        def _acp_args(self, value: list[str]) -> None:
            self._base_acp_args = without_permission_flags(value)

        def _run_prompt(
            self,
            prompt_text: str,
            *,
            timeout_seconds: float,
            model: str | None = None,
            **kwargs: Any,
        ) -> tuple[str, str]:
            if self._request_state.image_notice:
                notice = (
                    "[Devin ACP plugin] Request not sent: this bridge is text-only. "
                    "Switch to a vision provider or describe the image in text."
                )
                return notice, ""
            if self._request_state.format_instruction:
                prompt_text = f"{prompt_text}\n\n{self._request_state.format_instruction}"
            model = explicit_model(self._base_acp_args) or model
            self._request_state.model = str(model or "").strip()
            self._request_state.created_session = ""
            try:
                self._request_state.policy = launch_policy()
                if not resident_enabled() or self._request_state.policy.profile is None:
                    return super()._run_prompt(prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs)
                deadline = time.monotonic() + timeout_seconds
                with resident_turn(self, deadline) as connection:
                    self._hold(connection.proc, connection)
                    try:
                        state = self._request_state
                        state.connection = connection
                        state.deadline = deadline
                        if session_reuse_enabled() and state.conversation:
                            return self._run_prompt_with_sessions(prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs)
                        _sessions.discard(connection.key)
                        try:
                            return super()._run_prompt(prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs)
                        except BaseException as exc:
                            self._recover(connection, exc, state.created_session)
                            raise
                    finally:
                        self._drop()  # Before the pool lends this process to another request.
            finally:
                self._request_state.model = ""
                self._request_state.connection = None
                self._request_state.policy = None

        def _create_chat_completion(self, **kwargs: Any) -> Any:
            state = self._request_state
            if state.live is not None:  # A stream worker: its consumer already tracks the request.
                return self._complete(**kwargs)
            state.cancelled = threading.Event()
            with self._track(state.cancelled) as state.live:
                return self._complete(**kwargs)

        def _complete(self, *, messages: Any = None, tools: Any = None, **kwargs: Any) -> Any:
            """Remember the history and tool schemas: they decide whether a session may continue.

            ``stream=True`` from a caller that asks for it directly is served by
            ``stream_completion``. Other calls use the buffered path.
            """
            messages = _text_only_messages(messages or [])
            state = self._request_state
            state.image_notice = messages is None
            state.messages = messages or []
            state.tools = tools or []
            state.tool_choice = kwargs.get("tool_choice")
            # Kept out of the messages, so the history still matches when a session continues.
            state.format_instruction = _format_instruction(kwargs, tools)
            identity = kwargs.pop("session_id", None)
            state.conversation = identity if isinstance(identity, str) and identity.strip() else ""
            kwargs["model"] = explicit_model(self._base_acp_args) or kwargs.get("model")
            try:
                if (
                    not state.image_notice and kwargs.get("stream")
                    and resident_enabled() and profile_key() is not None
                ):
                    return stream_completion(self, messages=state.messages, tools=tools, **kwargs)
                completion = super()._create_chat_completion(messages=state.messages, tools=tools, **kwargs)
                if state.pending is not None:
                    # Hermes has now parsed the response, including any generated tool IDs.
                    record, history, continued = state.pending
                    reply = completion.choices[0].message
                    calls = tuple((c.id, c.function.name, c.function.arguments) for c in reply.tool_calls or ())
                    _sessions.complete(record, messages=history, response=reply.content or "",
                                       tool_calls=calls, continued=continued)
                return completion
            except TimeoutError as exc:
                if state.cancelled is not None and state.cancelled.is_set():
                    raise RuntimeError(f"{self.label} request cancelled") from exc
                raise
            finally:
                state.__dict__.clear()

        def _run_prompt_with_sessions(
            self,
            prompt_text: str,
            *,
            timeout_seconds: float,
            model: str | None = None,
            **kwargs: Any,
        ) -> tuple[str, str]:
            """Continue the session this conversation already owns, or open a new one.

            A continued turn sends only the new user message: the session already holds the
            preamble and the transcript it produced. Everything that could make that unsafe is
            rejected by ``SessionRecord.reuse_verdict`` and costs a full new session instead.
            """
            raw_messages = list(self._request_state.messages or [])
            messages = messages_fingerprint(raw_messages)
            system_fp = system_fingerprint(raw_messages)
            tools_fp = tools_fingerprint(
                [self._request_state.tools, self._request_state.tool_choice, self._request_state.format_instruction]
            )
            model_id = str(model or "").strip()
            connection = self._request_state.connection
            record, _verdict = _sessions.claim(
                key=connection.key, conversation=self._request_state.conversation, messages=messages, model=model_id,
                tools_fingerprint=tools_fp, cwd=self._acp_cwd, generation=connection.generation,
                system_fingerprint=system_fp,
            )
            if record is not None:
                # The session already holds everything up to and including the reply it gave, so
                # only the messages after that echo are new: tool results, then the user's turn.
                delta = render_delta(raw_messages[len(record.sent_history) + 1:])
                if self._request_state.format_instruction:
                    delta = f"{delta}\n\n{self._request_state.format_instruction}"
                try:
                    text, reasoning = self._continue_session(
                        connection, record, delta, timeout_seconds=timeout_seconds,
                    )
                except BaseException as exc:
                    _sessions.fail(record, f"prompt_failed:{type(exc).__name__}")
                    self._recover(connection, exc, record.session_id)
                    raise
                self._request_state.pending = (record, messages, True)
                return text, reasoning

            try:
                text, reasoning = super()._run_prompt(
                    prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs,
                )
            except BaseException as exc:
                self._recover(connection, exc, self._request_state.created_session)
                raise
            if session_id := self._request_state.created_session:
                record = _sessions.register(
                    key=connection.key, conversation=self._request_state.conversation, session_id=session_id, model=model_id,
                    tools_fingerprint=tools_fp, cwd=self._acp_cwd, generation=connection.generation,
                    messages=messages, response="", pending=True,
                    system_fingerprint=system_fp,
                )
                self._request_state.pending = (record, messages, False)
            return text, reasoning

        def _recover(self, connection: Any, exc: BaseException, session_id: str = "") -> None:
            """Cancel what may still be running, retire the process, and drop its sessions.

            Only for turns whose outcome is unknown: a clean JSON-RPC error leaves the process
            usable, and nothing here retries the prompt — the caller sees the failure.
            """
            if not _state_is_unknown(exc):
                return
            if session_id:
                connection.cancel(session_id)
                connection.await_cancel_ack()
            connection.poison(f"turn_failed:{type(exc).__name__}")
            _sessions.invalidate(key=connection.key, reason=f"turn_failed:{type(exc).__name__}")

        def _continue_session(
            self,
            connection: Any,
            record: SessionRecord,
            delta: str,
            *,
            timeout_seconds: float,
        ) -> tuple[str, str]:
            """Send only the not-yet-seen messages to an existing session and collect its answer."""
            deadline = self._request_state.deadline
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            connection.request(
                "session/prompt",
                {"sessionId": record.session_id, "prompt": [{"type": "text", "text": delta}]},
                deadline=deadline,
                text_parts=text_parts,
                reasoning_parts=reasoning_parts,
                on_update=self._request_state.on_update,
            )
            return "".join(text_parts), "".join(reasoning_parts)

        @contextlib.contextmanager
        def _session(self, timeout_seconds: float, *, allow_file_requests: bool = True):
            """Stateless by default; ``HERMES_DEVIN_ACP_RESIDENT=1`` reuses one child process.

            Residency removes the spawn and the ``initialize`` handshake per turn only: every
            turn still opens its own ``session/new``, which is what ACP-03 replaces.
            """
            if self._request_state.connection is None:
                with super()._session(timeout_seconds, allow_file_requests=allow_file_requests) as pair:
                    yield pair
                return
            connection = self._request_state.connection
            deadline = self._request_state.deadline
            session = connection.request(
                "session/new",
                {"cwd": self._acp_cwd, "mcpServers": []},
                deadline=deadline,
                allow_file_requests=allow_file_requests,
            ) or {}
            if not str(session.get("sessionId") or "").strip():
                raise RuntimeError(f"{self.label} did not return a sessionId.")
            self._request_state.created_session = str(session.get("sessionId") or "").strip()
            def request(
                method: str,
                params: dict[str, Any],
                *,
                text_parts: list[str] | None = None,
                reasoning_parts: list[str] | None = None,
            ) -> Any:
                return connection.request(
                    method,
                    params,
                    deadline=deadline,
                    text_parts=text_parts,
                    reasoning_parts=reasoning_parts,
                    allow_file_requests=allow_file_requests,
                    on_update=self._request_state.on_update,
                )
            yield session, request


    _client_class = DevinACPClient
    return DevinACPClient


def _status(*, available: bool, logged_in: bool, detail: str, login_command: list[str]) -> dict[str, Any]:
    return {
        "available": available,
        "logged_in": logged_in,
        "plan": "Devin CLI" if logged_in else "",
        "detail": detail,
        "login_command": login_command,
    }


class DevinACPProfile(ProviderProfile):
    """Devin CLI as an ``external_process`` provider: catalog and login state come from the CLI."""

    _catalog: ModelCatalog | None = None

    def create_client(self, **client_kwargs: Any) -> Any:
        return client_class()(**client_kwargs)

    def build_api_kwargs_extras(self, **context: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        body, top = self._model_kwargs(**context)
        if session_reuse_enabled() and context.get("session_id"):
            top = {**top, "session_id": context["session_id"]}
        return body, top

    def _model_kwargs(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        base = super().build_api_kwargs_extras(reasoning_config=reasoning_config, model=model, **context)
        if not model or model == PROVIDER_ID:
            return base
        if _EFFORT_SUFFIX.search(model.partition("-sidekick-")[0]):
            return {}, {}  # Explicit variant UIDs retain their original effort.
        scope, command = profile_key(), resolve_command()
        catalog = self._catalog
        if (
            scope is None or catalog is None or catalog.profile != scope or catalog.command != command
            or time.monotonic() - catalog.fetched_at >= CATALOG_TTL_SECONDS
        ):
            # Use this lookup's result even if another profile refreshes the cache concurrently.
            catalog = self._refresh_catalog(scope, command)
        family = None
        if catalog.families:
            family = catalog.families.get(model)
            if family is None and "." in model:
                candidate = catalog.families.get(model.replace(".", "-"))
                if candidate is not None and candidate.row["id"] == model:
                    family = candidate
        if family is None:
            return base  # CLI aliases pass through as supplied, with Hermes' own effort handling.
        config = reasoning_config or {}
        effort = "none" if config.get("enabled") is False else config.get("effort")
        if effort and effort != "none" and effort not in family.variants:
            from agent.reasoning_effort import clamp_effort

            effort = clamp_effort(effort, tuple(family.variants))
        return {}, {"model": family.variants.get(effort, family.default_id)}

    def setup_status(self, **kwargs: Any) -> dict[str, Any]:
        """Real login state: ``devin auth status`` exits 0 even when logged out, so read its text."""
        command, resolved = resolve_cli()
        login_command = [resolved or command, *LOGIN_ARGS]
        if not resolved:
            detail = f"Devin CLI '{command}' was not found. Install it from https://cli.devin.ai/install.sh"
            return _status(available=False, logged_in=False, detail=detail, login_command=login_command)
        completed = run_cli(("auth", "status"))
        if completed is None:
            detail = f"`{command} auth status` did not respond within {CLI_TIMEOUT_SECONDS:g}s. Run it manually to inspect the CLI."
            return _status(available=False, logged_in=False, detail=detail, login_command=login_command)
        shown = command
        if not shutil.which(command):  # The user's shell may not find it either.
            shown = subprocess.list2cmdline([resolved]) if os.name == "nt" else shlex.quote(resolved)
        logged_in = parse_auth_status(f"{completed.stdout}\n{completed.stderr}", completed.returncode)
        detail = "Devin CLI is authenticated." if logged_in else f"Devin CLI is not authenticated. Run: {shown} auth login"
        return _status(available=True, logged_in=logged_in, detail=detail, login_command=login_command)

    def _fetch_model_rows(self) -> list[dict[str, str]] | None:
        completed = run_cli(("models", "list", "--format", "json"))
        if completed is None:
            return None
        if completed.returncode == 0:
            rows = parse_models_json(completed.stdout)
            if rows:
                return rows
        plain = run_cli(("models", "list"))
        if plain is None or plain.returncode != 0:
            return None
        return parse_models_text(plain.stdout) or None

    def _refresh_catalog(self, scope: ProfileScope | None, command: str) -> ModelCatalog:
        families = group_model_variants(self._fetch_model_rows() or [])
        catalog = ModelCatalog(scope, command, time.monotonic(), families)
        if scope is not None:
            self._catalog = catalog
        return catalog

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        families = self._refresh_catalog(profile_key(), resolve_command()).families
        if not families:
            return None
        return [
            {key: family.row[key] for key in ("id", "label", "note")}
            for family in families.values()
        ]

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = CLI_TIMEOUT_SECONDS,
    ) -> list[str] | None:
        rows = self.discover_models()
        return [row["id"] for row in rows] if rows else None


devin_acp = DevinACPProfile(
    name=PROVIDER_ID,
    aliases=("devin", "devin-subscription"),
    display_name="Devin ACP",
    description="Connect the Devin CLI to Hermes over ACP stdio",
    signup_url="https://app.devin.ai/",
    api_mode="chat_completions",
    env_vars=(),
    auth_type="external_process",
    base_url="acp://devin",
    supports_health_check=False,
    process_command=DEFAULT_COMMAND,
    process_args=DEFAULT_ARGS,
    process_command_env_vars=COMMAND_ENV_VARS,
    process_args_env_var=ARGS_ENV_VAR,
    login_args=LOGIN_ARGS,
    fallback_models=("sonnet", "opus", "gpt", "gemini", "swe"),
)

register_provider(devin_acp)
