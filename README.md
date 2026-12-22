# Hermes Devin ACP

Use the models available to your Devin account directly from
[Hermes Agent](https://github.com/NousResearch/hermes-agent). The provider runs
the official Devin CLI over ACP, keeps authentication in the CLI, and appears as
**Devin Subscription** in Hermes' `/model` picker.

> [!IMPORTANT]
> This project does not share a Devin subscription. Every user must authenticate
> with an account they are authorized to use. Usage and charges are controlled by
> that account's Devin plan.

## Quick start

You need Hermes Agent v0.23.2 or newer (`hermes update`). Then install the
official Devin CLI, authenticate, and install this provider:

```bash
curl -fsSL https://cli.devin.ai/install.sh | bash
devin auth login
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.3/install.sh | bash
```

Restart Hermes, run `/model`, and select **Devin Subscription**.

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
- the official `devin` CLI in `PATH`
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
passes the corresponding Devin model ID to `devin acp --model`. Explicit Devin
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
`HERMES_DEVIN_ACP_VERSION`, for example `v0.3.3`.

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
| Resident | Reused within one client and launch configuration | New per call | Full |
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
- Restart Hermes after changing CLI accounts or credentials. To return to the
  original behavior, unset both opt-in variables and restart Hermes.

### Tool permissions

By default the plugin leaves the Devin CLI permission mode unchanged. The CLI
may already be configured to run commands or edit files. Check the installed
CLI's `devin --help` for the modes it supports.

| Plugin setting | CLI behavior |
|---|---|
| `normal` (default) | No additional flag. Devin uses its own configured default. |
| `accept-edits` | Allows automatic edits. |
| `smart` | Delegates approval decisions to Devin. |
| `dangerous` | Allows all tools without confirmation. |
| `autonomous` | Requires a compatible CLI and sandbox configuration. |

Set `permission_mode` in plugin settings or override it with
`HERMES_DEVIN_ACP_PERMISSION_MODE`. A raw `--permission-mode` in
`HERMES_DEVIN_ACP_ARGS` takes precedence. Only enable unattended execution
in an environment where you trust the agent to make changes.

For ACP permission requests, the plugin defaults to cancellation. To opt in,
set `auto_approve_permissions` or `HERMES_DEVIN_ACP_AUTO_APPROVE` to a
comma-separated list of `read`, `edit`, or `execute`. These settings apply
to every conversation in that configuration. Each approval requires an
explicit matching tool kind and an unambiguous `allow_once` option. The plugin
never selects `allow_always` or infers a permission from tool descriptions.
Leave the setting empty to keep refusing requests.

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
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.3/uninstall.sh | bash
```

## Troubleshooting

The current Hermes ACP bridge is **text-only**, even for models with vision
elsewhere. When the latest user message contains an image block, the provider
asks you to switch providers or describe the image instead of silently sending
just the text. On subsequent text turns, older user images are marked as
`[image omitted]` in the transcript.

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

**A turn timed out or the CLI crashed** — the plugin cancels the turn, retires the
process and drops the session; the next turn starts a new process and a new
session. Nothing is retried automatically, so a prompt that may already have run
is never run twice.

**Answers seem to ignore earlier turns with session reuse on** — the session was
dropped and a fresh one received the full history, which is the conservative
path. Check the reason with the diagnostics below before assuming a bug.

**Inspecting recovery state** — `devin_acp.diagnostics()` (the plugin module)
reports each resident process's `pid`, `generation`, `healthy`/`reason`,
`idle_seconds`, each session's `state`/`reason`, and the active limits. It never
contains prompt text or credentials.

## Measuring it yourself

`scripts/e2e_real.py` runs one conversation script through the three transports
and reports wall time, characters sent, process starts and ACP requests. It needs
an authenticated CLI and spends the account's plan, so it is never run in CI:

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
(`agent.acp_client.ACPClient`) starts `devin acp` over stdio and adapts the
ACP conversation to its normal chat-completions transport; the plugin adds
image input checks, the `--model` flag, `devin auth status` parsing for the setup screen, and the
JSON model catalog. Authentication remains inside the official Devin CLI; this
plugin does not read, copy, log, or publish Devin credentials.

## What the plugin does on your machine

Read this before you install.

- **Processes.** The plugin runs the vendor `devin` CLI. It looks for the CLI on
  `PATH`, or at the path set in `HERMES_DEVIN_ACP_COMMAND` or `DEVIN_CLI_PATH`.
  Hermes also looks in `~/.local/bin`. By default each model turn starts one
  `devin acp --model <model>` child process over stdio, which exits when the turn
  ends. Resident mode keeps the child alive between calls. The setup screen runs `devin auth status`, and the model picker runs
  `devin models list`.
- **Network.** The Devin CLI talks to Cognition's servers under your Devin account.
  Turns consume your Devin plan's included quota or on-demand credits. The plugin
  itself makes no network calls and sends no telemetry.
- **Credentials.** The plugin stores no credentials and reads no credential files.
  The CLI uses its own login (`devin auth login`). Every CLI call (model turns,
  `devin auth status` and `devin models list`) gets Hermes' environment minus its
  always-stripped secrets (bot tokens, GitHub auth, infrastructure keys). Model-provider keys in that environment are passed to the
  CLI, as Hermes does for every ACP agent.
- **Files.** When Devin reads or writes a file through ACP, Hermes answers inside
  the working directory it gave the session and applies its own file-safety rules.
  Hermes refuses writes that need interactive approval.
- **Approvals.** Hermes cancels ACP permission requests by default. The optional
  per-kind approval settings above can grant individual requests.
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
