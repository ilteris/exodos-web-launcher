#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

host="${HOST:-127.0.0.1}"
port="${PORT:-8765}"
exo_root="${EXODOS_ROOT:-}"
dosbox="${DOSBOX:-}"

args=(--host "$host" --port "$port")

if [[ -n "$exo_root" ]]; then
  args+=(--exo-root "$exo_root")
fi

if [[ -n "$dosbox" ]]; then
  args+=(--dosbox "$dosbox")
fi

exec python3 "$repo_root/launcher/exodos_frontend.py" "${args[@]}" "$@"
