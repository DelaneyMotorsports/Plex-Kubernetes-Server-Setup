#!/usr/bin/env bash
# Existing Debian server entry point. With no arguments this is READ ONLY.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "$ROOT/scripts/local-server.py" ]]; then
  echo 'Clone the repository first, then run ./install.sh. Do not pipe this script to bash.' >&2
  exit 1
fi
command -v python3 >/dev/null || { echo 'Python 3 is required; no packages were installed.' >&2; exit 1; }
exec python3 "$ROOT/scripts/local-server.py" "$@"
