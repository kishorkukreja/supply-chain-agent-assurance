#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "usage: $0 <env-file> [start.ts arguments...]" >&2
  exit 1
fi

env_file="$1"
shift

if [ ! -f "$env_file" ]; then
  echo "env file not found: $env_file" >&2
  exit 1
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

set -a
# shellcheck disable=SC1090
source "$env_file"
set +a

for name in $(compgen -e); do
  case "$name" in
    SARVAM_API_KEY|GUARD_AGENT_TOKEN|LANGFUSE_SECRET_KEY|LANGFUSE_PROJECT_ID|PATH|HOME|LANG|LC_ALL|LC_CTYPE|TMPDIR|TEMP|TMP|TERM|USER|LOGNAME|SHELL|TZ|PWD|SHLVL|_)
      ;;
    *)
      unset "$name" 2>/dev/null || export -n "$name" 2>/dev/null || true
      ;;
  esac
done

exec node "$script_dir/start.ts" "$@"
