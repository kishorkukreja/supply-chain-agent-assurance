#!/usr/bin/env bash
# Review the items in scheduled-items.json, one after another. Arguments as for run.sh:
#   ./agent/scheduled.sh <env-file> [--tokens <token-file>] --guard-url <url>
set -euo pipefail
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/run.sh" --scheduled "$@"
