# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/).

## [0.3.4] - 2026-12-28

### Fixed

- Restore Hermes' cancellation of every ACP permission request, including
  pending requests during resident turn cancellation. Remove the automatic
  approval setting and ignore its old environment variable.
- Resolve CLI permission mode from the active Hermes profile once per turn.
  Always pass the mode explicitly to keep global CLI configuration, environment
  variables and raw flags from choosing it. An absent, invalid or unreadable
  profile setting falls back to `normal`. The CLI must support `--permission-mode normal`.
  See [Tool permissions](README.md#tool-permissions) for migration details.
- Separate resident processes, continued sessions and model lookups by
  Hermes profile. Reuse no longer fingerprints the environment. Restart Hermes
  after a CLI account or credential change within the same profile.
- Show the provider as **Devin ACP**. Existing provider IDs and aliases still work.

## [0.3.3] - 2026-12-22

### Fixed

- Apply an explicit `--model ID` or `--model=ID` at launch and session selection,
  avoiding duplicate options and unintended picker overrides (#14, #15).
- Return a local text-only notice for current user images. Mark older images in
  the transcript without changing saved history (#11, #13).
- Show reported cost tiers in model notes and flag partial or mixed pricing (#10, #12).

### Added

- Optional resident ACP processes, bounded session continuation, cancellation and
  live streaming for direct callers (#9). Process reuse and session reuse default
  to off. Continuation requires a stable conversation ID and matching history.
- Optional CLI permission modes and explicit one-time approvals by tool kind.
  The default keeps the CLI configuration and cancels ACP permission requests.
- Cross-platform integration tests and an opt-in measurement script.

Thanks to @yqecea and @YusukeOshima-5564 for the fixes, transport work and measurements.

## [0.3.2] - 2026-12-05

### Fixed

- `devin auth status` and `devin models list` now run with the same environment
  as model turns, so Hermes strips bot, GitHub and infrastructure secrets from
  them too. Before, these two calls inherited Hermes' full environment.

## [0.3.1] - 2026-12-04

### Fixed

- Read Devin's current JSON catalog, which nests selectable models under each
  family's `variants` with a `model_uid`, so the picker lists one entry per model
  instead of one per thinking level, keeps dotted family names such as `swe-2.1`,
  and no longer warns that the CLI "does not offer" a listed model.
- Hermes' thinking selector now picks the matching Devin variant (for example
  `--reasoning high` on `claude-opus` runs `claude-opus-high`). Explicit variant
  IDs keep their own level, and CLI aliases such as `opus` keep Hermes' own
  effort handling.
- A failed `devin models list` is cached for five minutes, so a turn no longer
  re-runs the listing before each request while the CLI is logged out or offline.

## [0.3.0] - 2026-12-04

Breaking: requires Hermes Agent >= v0.23.2. The installer refuses older checkouts.

### Fixed

- Build the client on Hermes' public `agent.acp_client.ACPClient` instead of the
  deprecated `agent.copilot_acp_client.CopilotACPClient` alias, which emitted a
  `DeprecationWarning` on every load and is scheduled for removal.
- Errors now name the provider and its remedies: they read `Devin ACP ... failed`
  instead of `Copilot ACP ... failed`, a missing CLI points to the Devin installer
  instead of GitHub Copilot CLI, and an expired login appends
  ``Run `devin auth login`, then retry.``
- Declare `login_args` on the profile, so Hermes' sign-in hints name
  `devin auth login` instead of `hermes model`.

### Added

- `plugin.yaml` declares `requires_hermes: ">=0.23.2"`, so Hermes skips the
  plugin on older releases instead of failing on first use.
- The README lists what the plugin runs, which servers the CLI talks to, how
  credentials, files and approvals are handled, and what stays up to Devin's own
  permission settings.

### Changed

- The client passes Hermes' reasoning effort through to `ACPClient`. On a Hermes
  release that applies it over ACP (the `thought_level` config option, proposed in
  NousResearch/hermes-agent#77147), `/reasoning` sets Devin's thought level; older
  releases never send it, so nothing changes there.
- The installer checks the Hermes contract (`ACPClient` and `login_args`) instead
  of the package version, which Hermes releases since v0.22.0 report as 0.0.0.
- CI pins the supported Hermes release to v0.23.2.

## [0.2.0] - 2026-09-27

Requires Hermes Agent >= v2026.9.24. Earlier plugin releases targeted a provider
contract that never shipped in Hermes and fail to load on every published version.

### Changed

- Port the provider to the upstream `external_process` contract (`process_command`,
  `process_args`, `process_command_env_vars`, `process_args_env_var`) with the
  `create_client`, `setup_status`, `discover_models`, and `fetch_models` hooks.
- Reuse Hermes' own stdio ACP client instead of shipping a transport; the plugin
  only binds `--model` per request through thread-local state.
- Read the model catalog from `devin models list --format json`, keeping the
  plain-text listing and the built-in list as fallbacks.
- Extend CI to Python 3.10–3.13 and add an integration job that loads
  the plugin through a real Hermes checkout, pinned to the supported release.

### Fixed

- Treat `devin auth status` output as the login verdict; the command exits 0
  when logged out, so the previous check never failed.
- Stop the installer from rejecting compatible Hermes versions; it now checks the
  real contract and the Hermes package version, and warns instead of failing when
  the CLI is installed but not logged in.
- Replace the permissive `ProviderProfile` test stub that hid the contract break.

### Removed

- `install_compat.py` and all in-place patching of Hermes core.

## [0.1.5] - 2026-08-03

- Make the installer detect and repair affected Hermes provider resolvers.
- Keep installation idempotent and avoid requiring manual `config.yaml` edits.
- Validate exact external ACP provider selection through regression tests.

## [0.1.4] - 2026-08-02

### Fixed

- Bind the model selected in Hermes to each Devin ACP process with
  `devin acp --model <selected-model>`.
- Use the provider-neutral external ACP client contract so Hermes can identify
  the integration as Devin instead of Copilot.

## [0.1.3] - 2026-08-02

### Changed

- Pin the documented remote install and uninstall commands to an immutable
  release tag.
- Make the remote installer's default source the current tagged release.
- Document every local validation command used by CI.

## [0.1.2] - 2026-08-02

### Fixed

- Isolate the Hermes provider contract in tests so the full CI matrix can run
  independently of a Hermes installation.

## [0.1.1] - 2026-08-02

### Fixed

- Make formatting and shell checks portable across local and CI environments.

## [0.1.0] - 2026-08-02

### Added

- Initial public release of the Devin ACP model provider for Hermes Agent.
- Installer, uninstaller, tests, CI, release automation, and OSS community
  documentation.

[0.3.4]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/raffr85/hermes-devin-acp/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.5...v0.2.0
[0.1.5]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/raffr85/hermes-devin-acp/releases/tag/v0.1.0
