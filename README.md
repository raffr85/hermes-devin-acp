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
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.2/install.sh | bash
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

The installer copies two files to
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
`--model <id>`, `--model=<id>`, or `--cloud`.
Set `HERMES_HOME` if Hermes uses a non-default data directory and
`HERMES_AGENT_ROOT` if the Hermes checkout is not at `$HERMES_HOME/hermes-agent`.
To install a specific provider release through the remote installer, set
`HERMES_DEVIN_ACP_VERSION`, for example `v0.3.2`.

## Update and uninstall

Run the install command again to update. Remove only this provider with:

```bash
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.2/uninstall.sh | bash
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

**`Devin ACP session/prompt failed: Please log in to use Devin`** — the CLI
session expired; run `devin auth login` again. Hermes' sign-in hints name the
same command.

**The provider is absent from `/model`** — restart Hermes after installation and
verify that `HERMES_HOME` points to the same Hermes installation you run.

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
  Hermes also looks in `~/.local/bin`. Each model turn starts one
  `devin acp --model <model>` child process over stdio, which exits when the turn
  ends. The setup screen runs `devin auth status`, and the model picker runs
  `devin models list`. The plugin starts no other background process.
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
- **Approvals.** Hermes answers every ACP permission request from Devin with
  "cancelled". The plugin never approves anything for you.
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
