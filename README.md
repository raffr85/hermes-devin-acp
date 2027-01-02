# Hermes Devin ACP

This independent community plugin connects [Hermes Agent](https://github.com/NousResearch/hermes-agent)
to the Devin CLI over ACP stdio. The CLI manages authentication. Use only an
authorized account and follow its terms, usage limits and billing rules.

## Quick start

You need Hermes Agent v0.23.2 or newer (`hermes update`). Then install the
official Devin CLI, authenticate, and install this provider:

```bash
curl -fsSL https://cli.devin.ai/install.sh | bash
devin auth login
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.4/install.sh | bash
```

Restart Hermes, run `/model`, and select **Devin ACP**.

To inspect the installer before running it:

```bash
git clone https://github.com/raffr85/hermes-devin-acp.git
cd hermes-devin-acp
./install.sh
```

## Requirements

- macOS or Linux
- `bash` and, for the one-line install, `curl`
- Hermes Agent >= v0.23.2 (the first release with the public ACP client
  `agent.acp_client.ACPClient` and the `login_args` provider field)
- the official `devin` CLI in `PATH` with `acp` and `--permission-mode normal` support
- an authenticated Devin account (`devin auth login`)

The installer copies the plugin modules and manifest to
`${HERMES_HOME:-$HOME/.hermes}/plugins/model-providers/devin-acp` and never
modifies Hermes itself. It fails with an actionable message when the Devin CLI
is missing or the Hermes checkout at `${HERMES_AGENT_ROOT:-$HERMES_HOME/hermes-agent}`
is older than v0.23.2, and only warns when the CLI is installed but
not logged in (`devin auth status` exits 0 either way; the installer reads its
output). Re-running it updates the plugin in place.

## Usage

Select a Devin model through `/model` and use Hermes' thinking selector to
choose its reasoning level. For example:

```text
/model swe-2.1 --provider devin-acp --reasoning high
```

The catalog comes from `devin models list --format json` (falling back to the
plain-text listing, then to a small built-in list), so available models vary by
account and over time. The plugin groups thinking variants in the picker and
passes the corresponding Devin model ID to the ACP process with `--model`. Explicit Devin
variant IDs still work when entered directly. Selecting the bare `devin-acp`
entry lets the CLI pick its default model.

In Hermes setup pickers that show model notes, the JSON catalog's `cost_tier`
now appears before the description. A tier such as `Free` is shown only when
all listed efforts agree. Mixed or partially reported tiers get a reminder to
check individual efforts. Missing notes do not imply free usage. Check
`devin models list` for current rates; these notes do not enforce spending limits.

## Configuration

The defaults work for standard installations. These optional variables override
them:

```bash
export HERMES_DEVIN_ACP_COMMAND=/absolute/path/to/devin   # or DEVIN_CLI_PATH
export HERMES_DEVIN_ACP_ARGS='acp --cloud'                 # shell-split; default: acp
```

The plugin appends `--model` only if the arguments contain none of
`--model <id>`, `--model=<id>`, or `--cloud`. An explicit CLI model takes
precedence over the picker both at launch and during ACP session selection.
Use an ID offered by the CLI. The server can fall back to its default for
unknown IDs.
Set `HERMES_HOME` if Hermes uses a non-default data directory and
`HERMES_AGENT_ROOT` if the Hermes checkout is not at `$HERMES_HOME/hermes-agent`.
To install a specific provider release through the remote installer, set
`HERMES_DEVIN_ACP_VERSION`, for example `v0.3.4`.

### Keeping the CLI warm (opt-in)

By default, every model call starts a new Devin process. To keep a process
running between calls, set the first variable below and restart Hermes. Add
the second to continue an existing session when possible.

```bash
export HERMES_DEVIN_ACP_RESIDENT=1
export HERMES_DEVIN_ACP_SESSION_REUSE=1
```

| Mode | Process | Session | Transcript |
|---|---|---|---|
| Default | New per call | New per call | Full |
| Resident | Reused within one client, Hermes profile, gateway session (when present), workspace, CLI mode and model | New per call | Full |
| Resident with reuse | Same as resident | Up to four continuations after the first turn | Only new messages on a match |

For continuation, Hermes must supply a stable session ID. Direct callers can
pass `session_id` to `chat.completions.create`. Give every conversation a
distinct ID. Without one, the client sends the full transcript in a new session.
The model, workspace, process, system prompt, tools, tool choice and history
must match. A failed turn, history edit, or unmatched tool result also starts a
fresh session on the next call. The plugin never retries an uncertain prompt.

- `HERMES_DEVIN_ACP_MAX_PROCESSES` defaults to 4. At capacity, new work waits
  for an idle process within the request deadline. Active turns are protected.
- `HERMES_DEVIN_ACP_IDLE_TIMEOUT` defaults to 900 seconds. The next acquisition
  reaps expired idle processes. Each process retains at most four conversation
  records in plugin memory.
- Reuse follows the active Hermes profile. An unbound request in a multiplexed
  gateway falls back to a fresh process in `normal` mode. Hosted contexts
  without a local profile cannot use the local CLI. A client only uses a model
  catalog fetched in the same profile and gateway session.
- The plugin does not fingerprint the environment or detect a change of CLI
  login within a profile. **Restart Hermes after changing accounts, credentials
  or CLI configuration** so no old process or model listing remains. Direct
  callers should close the client and refresh model discovery. To disable reuse,
  unset both opt-in variables and restart Hermes.

### Tool permissions

Hermes answers every ACP `session/request_permission` with `cancelled`.
The plugin never selects a permission option. A cancelled permission request
does not itself stop the entire turn. The CLI may still perform operations
that its own settings permit without asking Hermes. Review those settings
before using this provider with sensitive data.

The optional `permission_mode` setting controls the **CLI launch** for the
active Hermes profile. Configure it with `hermes plugins config hermes-devin-acp`
where supported. The catalog entry uses
`plugins.entries.hermes-devin-acp.settings.permission_mode` in that profile's
`config.yaml`. Provider-directory installs can use `model-providers/devin-acp`
as the entry key. The older `devin-acp` key remains a fallback.

| Setting | Effect on the CLI |
|---|---|
| `normal` (default) | Passes `--permission-mode normal` explicitly. The CLI can still run read-only tools without asking. |
| `accept-edits` | May allow workspace edits without confirmation. |
| `smart` | Delegates additional decisions to the CLI. |
| `dangerous` | May allow local commands and edits without confirmation. |
| `autonomous` | Requires compatible CLI and sandbox settings. |

Every ACP launch includes the profile's mode, even on a plain local launch.
A missing or invalid setting or an unreadable profile configuration selects
`normal`. This prevents a shared CLI config file, `DEVIN_PERMISSION_MODE` or
a previous configuration from choosing a more permissive mode.

**Upgrading from 0.3.3.** Remove `auto_approve_permissions` and
`HERMES_DEVIN_ACP_AUTO_APPROVE`. Both are ignored. Move any intended CLI
mode into the appropriate profile. The plugin ignores
`HERMES_DEVIN_ACP_PERMISSION_MODE` and removes raw `--permission-mode` flags
from launch arguments, including `HERMES_DEVIN_ACP_ARGS`. Other arguments,
such as `--model` and `--cloud`, retain their existing behavior. A mode
change takes effect on the next turn and prevents reuse of a process running
under another mode.

### Streaming and reasoning

With resident mode on, direct callers using `stream=True` receive message and
reasoning chunks as they arrive. Tool calls are parsed before delivery and
appear in the final assistant chunk. Closing an unfinished stream cancels
the request. `client.last_stream_timings` records first message, first thought
when available, and completion in seconds. Hermes interfaces that buffer
`acp://` responses still display the completed response.

## Update and uninstall

Run the install command again to update. Remove only this provider with:

```bash
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.4/uninstall.sh | bash
```

## Troubleshooting

The current Hermes ACP bridge is **text-only**, even for models with vision
elsewhere. When the latest user message contains an image block, the provider
asks you to switch providers or describe the image instead of silently sending
just the text. On subsequent text turns, older user images are marked as
`[image omitted]` in the transcript.

ACP has no `response_format` field either. The provider writes a requested JSON
object or JSON Schema into the prompt. The CLI does not enforce it, so callers
still need to validate the reply.

**`Devin CLI was not found`** — install it and open a new shell so `devin` is in
`PATH`.

**`Devin CLI is not authenticated`** — run `devin auth login`, then retry.
Hermes' provider setup reports the same login state from `devin auth status`.

**`is older than v0.23.2`**
— run `hermes update`. If Hermes lives outside `$HERMES_HOME/hermes-agent`, set
`HERMES_AGENT_ROOT` before installing.

**`Devin ACP does not offer model`** — check the variant ID against
`devin models list --format json`. For a direct override, use a listed
`model_uid` such as `swe-2-1-medium`.

**`Devin ACP session/prompt failed: Please log in to use Devin`** — the CLI
session expired; run `devin auth login` again. Hermes' sign-in hints name the
same command.

**The provider is absent from `/model`** — restart Hermes after installation and
verify that `HERMES_HOME` points to the same Hermes installation you run.

**A turn timed out or the CLI crashed** — Hermes closes a one-shot process
directly. For a timed-out resident turn with a session ID, the plugin sends
`session/cancel` and waits briefly for the prompt response before retiring
the process. A crashed process is discarded. The next call starts fresh.
Pressing Stop in Hermes ends the CLI process of the request being stopped.
The plugin never retries an uncertain prompt automatically.

**Answers seem to ignore earlier turns with session reuse on** — the session was
dropped and a fresh one received the full history, which is the conservative
path. Check the reason with the diagnostics below before assuming a bug.

**Inspecting recovery state** — `devin_acp.diagnostics()` (the plugin module)
reports each resident process's `pid`, `generation`, `healthy`/`reason`,
`idle_seconds`, each session's `state`/`reason`, and the active limits. It never
contains prompt text or credentials.

## Measuring it yourself

`scripts/e2e_real.py` runs one conversation script through the three transports
and reports wall time, characters sent, process starts and ACP requests. It uses
a real account and may incur charges. CI uses a simulated CLI.

```bash
HERMES_AGENT_ROOT=/path/to/hermes-agent python scripts/e2e_real.py \
  --model swe-2-1-medium --turns 3 --json out.json
# or one turn, one transport, repeated:
python scripts/e2e_real.py --model swe-2-1-medium --only plain --configs resident
```

The [original experiment](https://github.com/raffr85/hermes-devin-acp/issues/9)
measured fewer launches and shorter prompts. Measure latency on your own
workload. Model response time can dominate the result. Benchmark output may
contain model responses and tool arguments. Review it before sharing.

## How it works

The plugin registers an `external_process` `ProviderProfile` named `devin-acp`
(aliases `devin`, `devin-subscription`). Hermes' public ACP client
(`agent.acp_client.ACPClient`) starts the CLI over stdio and adapts the
ACP conversation to its normal chat-completions transport. The plugin adds
image input checks, the `--model` flag, `devin auth status` parsing for the setup screen, and the
JSON model catalog. Authentication remains inside the official Devin CLI; this
plugin does not read, copy, log, or publish Devin credentials.

## What the plugin does on your machine

Read this before you install.

- **Processes.** The plugin runs the vendor `devin` CLI. It looks for the CLI on
  `PATH`, or at the path set in `HERMES_DEVIN_ACP_COMMAND` or `DEVIN_CLI_PATH`.
  Like Hermes, it then looks in `~/.local/bin`. By default each model turn starts one
  `devin --permission-mode normal acp --model <model>` child process over stdio, which exits when the turn
  ends. Resident mode keeps the child alive between calls. The setup screen runs `devin auth status`, and the model picker runs
  `devin models list`.
- **Network.** The Devin CLI talks to Cognition's servers under your Devin account.
  Turns can consume quota or credits and may incur charges. The plugin
  itself makes no network calls and sends no telemetry.
- **Credentials.** The plugin stores no credentials and reads no credential files.
  The CLI uses its own login (`devin auth login`). Every CLI call (model turns,
  `devin auth status` and `devin models list`) gets Hermes' environment minus its
  always-stripped secrets (bot tokens, GitHub auth, infrastructure keys). Model-provider keys in that environment are passed to the
  CLI, as Hermes does for every ACP agent.
- **Files.** When Devin reads or writes a file through ACP, Hermes answers inside
  the working directory it gave the session and applies its own file-safety rules.
  Hermes refuses writes that need interactive approval.
- **Approvals.** Hermes cancels all ACP permission requests. The provider
  never grants tool permissions.
- **Commands.** Whatever the Devin CLI runs without asking for permission runs
  locally with your user's permissions. That depends on Devin's own permission
  settings. Review them before you use the provider in a repository with sensitive
  data.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting.

## Contributing

Bug reports and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md)
before submitting a change. This independent community project is not affiliated
with or endorsed by Cognition AI or Nous Research.

Released under the [MIT License](LICENSE).
