#!/usr/bin/env bash
set -euo pipefail

repository="raffr85/hermes-devin-acp"
version="${HERMES_DEVIN_ACP_VERSION:-v0.3.3}"
hermes_root="${HERMES_HOME:-$HOME/.hermes}"
hermes_agent="${HERMES_AGENT_ROOT:-$hermes_root/hermes-agent}"
plugin_parent="$hermes_root/plugins/model-providers"
plugin_target="$plugin_parent/devin-acp"
devin_cmd="${HERMES_DEVIN_ACP_COMMAND:-${DEVIN_CLI_PATH:-devin}}"
plugin_files=(__init__.py plugin.yaml)
case "$version" in
  v0.1.*|v0.2.*|v0.3.[0-2]) ;;
  *) plugin_files+=(permissions.py resident.py sessions.py streaming.py) ;;
esac
script_dir=""
if script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd)"; then
  :
fi
local_source="$script_dir/hermes_plugin/devin-acp"
staging=""

cleanup() {
  if [[ -n "$staging" && -d "$staging" ]]; then
    rm -rf -- "$staging"
  fi
}
trap cleanup EXIT

fail() {
  printf 'hermes-devin-acp: %s\n' "$1" >&2
  exit 1
}

warn() {
  printf 'hermes-devin-acp: warning: %s\n' "$1" >&2
}

# Hermes v0.23.2 is the first release with both the public ACP client the plugin subclasses
# (agent/acp_client.py, auth_required_hint included) and ProviderProfile.login_args. Releases
# since v0.22.0 report package version 0.0.0, so the check reads the contract itself.
min_hermes_release="v0.23.2"

if [[ -d "$hermes_agent" ]]; then
  profile_contract="$hermes_agent/providers/base.py"
  acp_client="$hermes_agent/agent/acp_client.py"
  if ! grep -qs "login_args:" "$profile_contract" || ! grep -qs "^class ACPClient" "$acp_client" \
    || ! grep -qs "auth_required_hint:" "$acp_client"; then
    fail "Hermes Agent at $hermes_agent is older than $min_hermes_release, which this plugin requires. Run: hermes update"
  fi
else
  warn "Hermes Agent checkout not found at $hermes_agent; skipping contract check (requires Hermes >= $min_hermes_release)."
fi

command -v "$devin_cmd" >/dev/null 2>&1 || fail "Devin CLI '$devin_cmd' was not found. Install it from https://cli.devin.ai/install.sh"

# `devin auth status` exits 0 when logged out; the verdict is in its output.
auth_output="$("$devin_cmd" auth status 2>&1 || true)"
if [[ -z "$auth_output" ]] || grep -qiE 'not logged in|not authenticated|auth login' <<<"$auth_output"; then
  warn "Devin CLI is not authenticated. Run: $devin_cmd auth login"
fi

mkdir -p "$plugin_parent"
staging="$(mktemp -d "$plugin_parent/.devin-acp.XXXXXX")"

local_complete=1
if [[ "$version" != v0.3.3 ]]; then local_complete=0; fi
for file in "${plugin_files[@]}"; do
  [[ -f "$local_source/$file" ]] || local_complete=0
done

if [[ "$local_complete" == 1 ]]; then
  for file in "${plugin_files[@]}"; do
    cp "$local_source/$file" "$staging/"
  done
else
  command -v curl >/dev/null 2>&1 || fail "curl is required for remote installation"
  base_url="https://raw.githubusercontent.com/$repository/$version/hermes_plugin/devin-acp"
  for file in "${plugin_files[@]}"; do
    curl --fail --silent --show-error --location "$base_url/$file" --output "$staging/$file"
  done
fi

for file in "${plugin_files[@]}"; do
  [[ -s "$staging/$file" ]] || fail "Plugin file $file is missing or empty"
done
if command -v python3 >/dev/null 2>&1; then
  python3 -c 'import ast, pathlib, sys; [ast.parse(p.read_text(encoding="utf-8")) for p in pathlib.Path(sys.argv[1]).glob("*.py")]' "$staging" \
    || fail "Plugin module does not parse with $(command -v python3)"
fi

rm -rf -- "$plugin_target"
mv "$staging" "$plugin_target"
staging=""

printf 'Installed Devin Subscription provider at %s\n' "$plugin_target"
printf 'Restart Hermes and run /model, then pick "Devin Subscription".\n'
