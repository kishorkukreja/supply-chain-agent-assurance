#!/usr/bin/env bash
# Copy the systemd user service and timer into place. It does NOT switch the timer on.
#   [PYTHON=/path/to/python] ./agent/schedule/install.sh <env-file> <token-file> [guard-url]
# PYTHON is the python the guard runs with (default: python3). It must be able to import guard.reviews with no PYTHONPATH.
# node must be on PATH as an absolute path.
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "usage: $0 <env-file> <token-file> [guard-url]" >&2
  exit 1
fi
# The files are only named in the service, never read here.
for file in "$1" "$2"; do
  if [ ! -f "$file" ]; then
    echo "file not found: $file" >&2
    exit 1
  fi
done

env_file="$(realpath "$1")"
token_file="$(realpath "$2")"
guard_url="${3:-http://127.0.0.1:8800/mcp}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
agent_dir="$(dirname "$here")"
repo_dir="$(dirname "$agent_dir")"
# The unit's PATH is the folder of node, then /usr/bin:/bin, so node must be found now as an absolute path.
node="$(command -v node || true)"
case "$node" in
  /*) ;;
  *)
    echo "cannot find node as an absolute path on PATH. The unit needs it: put node on PATH and run this again." >&2
    exit 1
    ;;
esac
node_dir="$(dirname "$node")"
# An absolute path that is NOT resolved through symlinks: a venv's python must stay the venv's.
python="$(command -v "${PYTHON:-python3}" || true)"
case "$python" in
  /*) ;;
  *) python="" ;;
esac
# The import is tried as the unit runs it: nothing but HOME and its PATH, so a PYTHONPATH of this shell cannot help.
if [ -z "$python" ] ||
  ! (cd "$repo_dir" && env -i HOME="$HOME" PATH="$node_dir:/usr/bin:/bin" "$python" -c 'import guard.reviews' >/dev/null 2>&1); then
  echo "cannot import guard.reviews with python '${PYTHON:-python3}' as the unit runs it (no PYTHONPATH). Set PYTHON to the python the guard runs with." >&2
  exit 1
fi
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

mkdir -p "$units"
for name in quillmere-review.service quillmere-review.timer; do
  text="$(cat "$here/$name")"
  text="${text//@AGENT_DIR@/"$agent_dir"}"
  text="${text//@REPO_DIR@/"$repo_dir"}"
  text="${text//@PYTHON@/"$python"}"
  text="${text//@NODE_DIR@/"$node_dir"}"
  text="${text//@ENV_FILE@/"$env_file"}"
  text="${text//@TOKEN_FILE@/"$token_file"}"
  text="${text//@GUARD_URL@/"$guard_url"}"
  printf '%s\n' "$text" > "$units/$name"
done

cat <<'HOWTO'
Copied quillmere-review.service and quillmere-review.timer. The timer is OFF.

First set "dailyCostInr" in agent/settings.json, and pick the time in the copied quillmere-review.timer.

Switch it on:   systemctl --user daemon-reload && systemctl --user enable --now quillmere-review.timer
Switch it off:  systemctl --user disable --now quillmere-review.timer
Stop a run:     systemctl --user stop quillmere-review.service
Read its log:   journalctl --user -u quillmere-review.service
HOWTO
