#!/usr/bin/env bash
set -euo pipefail

usage="usage: $0 [--scheduled] <env-file> [--tokens <token-file>] [start.ts or scheduled.ts arguments...]"
entry=start.ts
if [ "${1:-}" = "--scheduled" ]; then
  entry=scheduled.ts
  shift
fi
if [ "$#" -lt 1 ]; then
  echo "$usage" >&2
  exit 1
fi

env_file="$1"
shift

# The guard tokens can be in a second file of their own.
token_file=""
if [ "${1:-}" = "--tokens" ]; then
  if [ "$#" -lt 2 ]; then
    echo "$usage" >&2
    exit 1
  fi
  token_file="$2"
  shift 2
  if [ ! -f "$token_file" ]; then
    echo "token file not found: $token_file" >&2
    exit 1
  fi
fi

if [ ! -f "$env_file" ]; then
  echo "env file not found: $env_file" >&2
  exit 1
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

set -a
# shellcheck disable=SC1090
source "$env_file"
if [ -n "$token_file" ]; then
  # shellcheck disable=SC1090
  source "$token_file"
fi
set +a

for name in $(compgen -e); do
  case "$name" in
    SARVAM_API_KEY|GUARD_AGENT_TOKEN|GUARD_READER_TOKEN|GUARD_REVIEWER_TOKEN|GUARD_VERIFIER_TOKEN|LANGFUSE_SECRET_KEY|LANGFUSE_PROJECT_ID|PATH|HOME|LANG|LC_ALL|LC_CTYPE|TMPDIR|TEMP|TMP|TERM|USER|LOGNAME|SHELL|TZ|PWD|SHLVL|_)
      ;;
    *)
      unset "$name" 2>/dev/null || export -n "$name" 2>/dev/null || true
      ;;
  esac
done

exec node "$script_dir/$entry" "$@"
