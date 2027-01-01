#!/usr/bin/env bash
# Writes the app's Secret into the cluster. Nothing of it goes into git: this repository is public.
#
#   deploy/create-secret.sh <kube context> [env file, default: mcp.env]
#
# Takes INVENTREE_TOKEN and the distributor keys from the env file. The access token for Claude,
# INVENTREE_MCP_AUTH_TOKEN, is kept if the Secret has one and created otherwise. To replace it, delete
# the Secret first.
set -euo pipefail
CONTEXT="${1:?usage: deploy/create-secret.sh <kube context> [env file]}"
ENV_FILE="${2:-$(dirname "${BASH_SOURCE[0]}")/../mcp.env}"
NAME=inventree-mcp
K=(kubectl --context "$CONTEXT" -n "$NAME")

value() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | tr -d '\r' | sed -E "s/^[\"'](.*)[\"']\$/\1/"; }
b64() { base64 | tr -d '\r\n'; }

[[ -n "$(value INVENTREE_TOKEN)" ]] || { echo "error: INVENTREE_TOKEN is not set in $ENV_FILE" >&2; exit 1; }
AUTH="$("${K[@]}" get secret "$NAME" --ignore-not-found -o jsonpath='{.data.INVENTREE_MCP_AUTH_TOKEN}')"
[[ -n "$AUTH" ]] || AUTH="$(openssl rand -hex 32 | tr -d '\r\n' | b64)"

# Through stdin, so that no value shows up in the process list.
{
  printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\ntype: Opaque\ndata:\n' "$NAME"
  printf '  INVENTREE_MCP_AUTH_TOKEN: %s\n' "$AUTH"
  for v in INVENTREE_TOKEN DIGIKEY_CLIENT_ID DIGIKEY_CLIENT_SECRET MOUSER_API_KEY; do
    [[ -z "$(value "$v")" ]] || printf '  %s: %s\n' "$v" "$(value "$v" | tr -d '\n' | b64)"
  done
} | "${K[@]}" apply --server-side --force-conflicts -f -

echo "A running pod reads it after: kubectl --context $CONTEXT -n $NAME rollout restart deploy/$NAME"
