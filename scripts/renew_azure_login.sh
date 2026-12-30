#!/usr/bin/env bash
# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Keep the az token cache fresh while a long command such as `spi up` runs.
# A running az holds the OIDC assertion it started with, which expires in 5
# minutes, but it rereads the shared token cache before using that assertion.
# Each renewal logs in under a private AZURE_CONFIG_DIR, where nothing is
# cached yet and every token is new, then moves the results over the shared
# files. A failed renewal leaves them alone and retries on the next interval.
#
# Exit codes:
#   0  tokens renewed (--every never returns)
#   1  a renewal failed
#   2  prerequisite missing or bad argument

set -u
set -o pipefail

EVERY=""

usage() {
    cat <<'USAGE'
Usage: renew_azure_login.sh [--every SECONDS]
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --every) EVERY="${2:-}"; shift 2 || { usage >&2; exit 2; } ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown arg: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [ -n "$EVERY" ] && ! [[ "$EVERY" =~ ^[1-9][0-9]*$ ]]; then
    echo "error: --every takes a positive whole number of seconds, got '$EVERY'" >&2
    exit 2
fi

for var in AZURE_CLIENT_ID AZURE_TENANT_ID; do
    if [ -z "${!var:-}" ]; then
        echo "error: $var is not set" >&2
        exit 2
    fi
done

script_dir=$(cd "$(dirname "$0")" && pwd)
shared_dir="${AZURE_CONFIG_DIR:-$HOME/.azure}"

# Runs in a subshell, so the trap removes the private directory every time.
renew() (
    # Inside the shared directory, so mv is a rename and no reader sees half a file.
    private_dir=$(mktemp -d "$shared_dir/renew.XXXXXX") || exit 1
    trap 'rm -rf "$private_dir"' EXIT
    export AZURE_CONFIG_DIR="$private_dir"
    export AZURE_FEDERATED_TOKEN_FILE="$private_dir/assertion"

    bash "$script_dir/refresh_federated_token.sh" || exit 1
    az login --service-principal --username "$AZURE_CLIENT_ID" --tenant "$AZURE_TENANT_ID" \
        --federated-token "$(cat "$AZURE_FEDERATED_TOKEN_FILE")" -o none || exit 1
    bash "$script_dir/warm_azure_tokens.sh" || exit 1

    for file in msal_token_cache.json service_principal_entries.json; do
        # az rereads the cache only when its mtime is newer than the last read.
        mv -f "$private_dir/$file" "$shared_dir/$file" && touch "$shared_dir/$file" || exit 1
    done
)

if [ -z "$EVERY" ]; then
    if ! renew; then
        echo "error: could not renew the Azure login" >&2
        exit 1
    fi
    exit 0
fi

while :; do
    if renew; then
        echo "$(date -u +%H:%M:%S) renewed the Azure login"
    else
        echo "warning: $(date -u +%H:%M:%S) Azure login renewal failed; keeping the previous one" >&2
    fi
    sleep "$EVERY"
done
