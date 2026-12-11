#!/usr/bin/env bash
# Rebuild a stdio MCP server's Python venv after its interpreter vanished (a Homebrew python@3.X
# formula removed on a minor-version bump leaves <venv>/bin/python dangling -> MCP "ENOENT posix_spawn").
#
#   mcp-venv-repair.sh <venv-python-path>            # rebuild, e.g. ~/dev/tools/pal-mcp-server/.pal_venv/bin/python
#   mcp-venv-repair.sh --check <venv-python-path>    # exit 1 when the interpreter is missing, 0 when it runs
#
# Rebuild = move the old venv aside, create a new one with the current Homebrew python3, then install
# the server's requirements.txt CONSTRAINED to the exact versions the old venv held (read from its
# leftover *.dist-info), because unpinned requirements pull new majors that break the server
# (pal: mcp 1.x -> 2.x removed Server.list_tools). Verifies the new interpreter imports, prints the
# old venv's backup path. Never touches ~/.claude.json and reads no key files.
set -euo pipefail

check=0
if [ "${1:-}" = "--check" ]; then check=1; shift; fi
py="${1:?usage: mcp-venv-repair.sh [--check] <venv>/bin/python}"
case "$py" in /*) ;; *) echo "error: pass an absolute path" >&2; exit 2 ;; esac

venv="$(dirname "$(dirname "$py")")"
server="$(dirname "$venv")"

if [ "$check" = 1 ]; then
  if "$py" -c 'pass' >/dev/null 2>&1; then echo "ok: $py runs"; exit 0; fi
  echo "broken: $py does not run; fix: $0 $py"; exit 1
fi

[ -f "$server/requirements.txt" ] || { echo "error: no requirements.txt in $server" >&2; exit 2; }
base="$(brew --prefix 2>/dev/null || echo /opt/homebrew)/bin/python3"
[ -x "$base" ] || { echo "error: no Homebrew python3 at $base" >&2; exit 2; }

constraints="$(mktemp -t mcp-venv-constraints)"
trap 'rm -f "$constraints"' EXIT
if [ -d "$venv/lib" ]; then
  find "$venv/lib" -maxdepth 3 -name '*.dist-info' -type d -print \
    | sed -E 's#.*/##; s/\.dist-info$//; s/^(.+)-([^-]+)$/\1==\2/' | grep -v '^pip==' > "$constraints" || true
fi

backup=""
if [ -e "$venv" ]; then
  backup="${venv}.broken-$(date +%Y%m%d%H%M%S)"
  mv "$venv" "$backup"
fi

"$base" -m venv "$venv"
"$venv/bin/python" -m pip install -q --upgrade pip
if [ -s "$constraints" ]; then
  echo "pinning $(wc -l < "$constraints" | tr -d ' ') packages to the old venv's versions"
  "$venv/bin/python" -m pip install -q -r "$server/requirements.txt" -c "$constraints"
else
  "$venv/bin/python" -m pip install -q -r "$server/requirements.txt"
fi
"$venv/bin/python" -c 'import sys; print("rebuilt:", sys.executable, sys.version.split()[0])'
[ -z "$backup" ] || echo "old venv kept at $backup; delete it once the server lists its tools (/mcp)"
