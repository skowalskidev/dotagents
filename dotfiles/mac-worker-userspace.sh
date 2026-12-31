#!/usr/bin/env bash
# mac-worker-userspace.sh: the macOS part of remote-box-userspace.sh, which starts it on a Mac given to agents (Apple silicon).
#   bash ~/.agents/dotfiles/remote-box-userspace.sh [repo dir]
# Everything in the agents' own user, without a password and without Homebrew, which belongs to another user there. Each program comes
# from its own release, checked against the sha256 that GitHub publishes for the file. Safe to run again.
set -euo pipefail
[ "$(uname -m)" = arm64 ] || { echo 'mac-worker-userspace: Apple silicon only' >&2; exit 1; }
repo="${1:-}"; B="$HOME/.local/bin"; O="$HOME/.local/opt"; mkdir -p "$B" "$O" "$HOME/.local/launchers"
[ -z "$repo" ] || repo="$(cd "$repo" && pwd)"
pin() { [ -n "$repo" ] && [ -f "$repo/$1" ] && tr -d ' \nv' < "$repo/$1" || true; }
W="$(mktemp -d "$HOME/.mac-worker.XXXXXX")"; trap 'hdiutil detach -quiet "$W/x" 2>/dev/null || true; rm -rf "$W"' EXIT; cd "$W"

# PATH: read by every zsh (.zshenv), and again by a login shell, whose /etc/zprofile puts the system folders first.
cat > "$HOME/.agent-path.zsh" <<'P'
# agent-machine PATH: this config's launchers, our own programs, the system, then Homebrew of another user, read only (ffmpeg)
typeset -U path
path=($HOME/.local/launchers $HOME/.local/bin $path /opt/homebrew/bin)
export PATH FNM_DIR="$HOME/.local/share/fnm" NODE_COMPILE_CACHE="$HOME/.cache/node-compile-cache"
P
for f in .zshenv .zprofile; do grep -q agent-path "$HOME/$f" 2>/dev/null || echo '[ -r ~/.agent-path.zsh ] && . ~/.agent-path.zsh' >> "$HOME/$f"; done
export PATH="$B:$PATH" FNM_DIR="$HOME/.local/share/fnm"

# get <owner/repo> <tag or latest> <file name pattern>: unpacked into $W/x. A download that stands still for 20 s ends and is tried again.
get() {
  local api="https://api.github.com/repos/$1/releases/latest" tag url name sum
  [ "$2" = latest ] || api="https://api.github.com/repos/$1/releases/tags/$2"
  curl -fsSL --retry 3 --max-time 30 "$api" -o rel.json
  read -r tag name url sum < <(/usr/bin/python3 -I -c '
import json, re, sys
d = json.load(open(sys.argv[1])); a, = [x for x in d["assets"] if re.fullmatch(sys.argv[2], x["name"])]
print(d["tag_name"], a["name"], a["browser_download_url"], a.get("digest") or "none")' rel.json "$3")
  curl -fsSL --retry 3 --retry-all-errors --speed-limit 50000 --speed-time 20 "$url" -o "$name"
  [ "${sum#sha256:}" != "$sum" ] || { echo "$1 $tag: no checksum published, not installed" >&2; return 1; }
  echo "${sum#sha256:}  $name" | shasum -a 256 -c - >/dev/null
  rm -rf x && mkdir x && case "$name" in *.zip) unzip -q "$name" -d x ;; *.dmg) hdiutil attach -quiet -nobrowse -readonly -mountpoint x "$name" ;; *gz) tar -xzf "$name" -C x ;; *) mv "$name" x/ ;; esac
  echo "$1 $tag"
}
put() { local f; f="$(find x -type f -name "$1" | head -1)"; [ -n "$f" ] && install -m 755 "$f" "$B/$1"; }
has() { [ -x "$B/$1" ]; }

has fnm || { get Schniz/fnm latest 'fnm-macos\.zip'; put fnm; }
has gh || { get cli/cli latest 'gh_.*_macOS_arm64\.zip'; put gh; }
has rg || { get BurntSushi/ripgrep latest 'ripgrep-.*-aarch64-apple-darwin\.tar\.gz'; put rg; }
has gitleaks || { get gitleaks/gitleaks v8.30.1 'gitleaks_.*_darwin_arm64\.tar\.gz'; put gitleaks; }
has uv || { get astral-sh/uv latest 'uv-aarch64-apple-darwin\.tar\.gz'; put uv; put uvx; }
has psql || {  # the shared work database is asked through it (references/config-database.md); Postgres.app's runs from any folder
  get PostgresApp/PostgresApp v3.0 'Postgres-3\.0-19\.dmg'; v="$(ls -d x/Postgres.app/Contents/Versions/[0-9]*)"; mkdir -p "$O/psql/bin" "$O/psql/lib"
  cp "$v/bin/psql" "$O/psql/bin/"; cp "$v"/lib/{libpq.5,libssl.3,libcrypto.3}.dylib "$O/psql/lib/"; hdiutil detach -quiet x; ln -sfn "$O/psql/bin/psql" "$B/psql"; }
has colima || {  # containers without an administrator: a small Linux on Apple's own virtualization. docker_vm in bin/local-capacity.py starts and stops it
  get lima-vm/lima v2.3.2 'lima-2\.3\.2-Darwin-arm64\.tar\.gz'; rm -rf "$O/lima"; mv x "$O/lima"; for b in lima limactl; do ln -sfn "$O/lima/bin/$b" "$B/$b"; done
  get abiosoft/colima v0.10.3 'colima-Darwin-arm64'; install -m 755 x/colima-Darwin-arm64 "$B/colima"; }
mkdir -p "$HOME/.colima/_lima/_config"; cat > "$HOME/.colima/_lima/_config/override.yaml" <<'EOF'
# Lima asks these rules before Colima's own, which open every port published on 0.0.0.0, and the machine's DNS, to the network. A stack's
# database has a well-known password, so a port of ours answers on this Mac only (references/remote-machine-setup.md § 7, row 7d).
portForwards:
- {guestIP: 127.0.0.1, guestPort: 53, proto: any, ignore: true}
- {guestIP: 0.0.0.0, proto: any, hostIP: 127.0.0.1}
EOF
[ -x "$O/docker/docker" ] || { d=docker-29.10.2.tgz u=https://download.docker.com/mac/static/stable/aarch64; curl -fsSL --retry 3 "$u/$d" -o "$d"
  curl -fsSL "$u/$d.sha256" | shasum -a 256 -c - >/dev/null; rm -rf "$O/docker"; tar -xzf "$d" -C "$O"; }
rm -f "$B/docker"; { printf '#!/bin/sh\nH="%s"\n' "$HOME"; cat <<'EOF'
# Docker's own client. A command that needs the engine starts the virtual machine first, so a project's script finds it running. A look
# (docker ps, docker info --format ...) starts nothing. Who stops it: docker_vm in ~/.agents/bin/local-capacity.py.
# H is the real home: a test that runs with another HOME reaches the same engine, and never starts a second one there.
D="$H/.local/opt/docker/docker"; export DOCKER_HOST="${DOCKER_HOST:-unix://$H/.colima/default/docker.sock}"
case "$1 $#" in "info 1"|run\ *|build\ *|pull\ *|start\ *|create\ *|compose\ *)
  "$D" info >/dev/null 2>&1 || HOME="$H" python3 "${AGENT_HOME:-$H/.agents}/bin/local-capacity.py" docker-up >&2 || exit 1 ;; esac
exec "$D" "$@"
EOF
} > "$B/docker"; chmod 755 "$B/docker"
deno_pin="$(pin .dvmrc)"
if ! has deno || { [ -n "$deno_pin" ] && [ "$(deno --version | awk 'NR==1{print $2}')" != "$deno_pin" ]; }; then
  get denoland/deno "${deno_pin:+v}${deno_pin:-latest}" 'deno-aarch64-apple-darwin\.zip'; put deno
fi
# An iPhone app gets its project file and the simulator's hand. Asked without a pipe: `grep -q` stops at its first find, and in a big repo `pipefail` then said there is none (31 Dec 2026).
if [ -n "$repo" ] && [ -n "$(git -C "$repo" ls-files -- project.yml '*/project.yml' 2>/dev/null)" ]; then
  has xcodegen || { get yonaskolb/XcodeGen latest 'xcodegen\.zip'; rm -rf "$O/xcodegen"; mv x/xcodegen "$O/xcodegen"; }
  # A script and no link: xcodegen looks for its presets beside the path it was called by, and writes a project without its Debug settings when they are not there.
  rm -f "$B/xcodegen"; printf '#!/bin/sh\nexec "$HOME/.local/opt/xcodegen/bin/xcodegen" "$@"\n' > "$B/xcodegen"; chmod 755 "$B/xcodegen"
  has axe || { get cameroncooke/AXe latest 'AXe-macOS-v.*-universal\.tar\.gz'; rm -rf "$O/axe"; mv x "$O/axe"; ln -sfn "$(find "$O/axe" -name axe -type f | head -1)" "$B/axe"; }
fi

# Node from the repo's pin, linked at the installed version and not at fnm's movable default. npm brings Claude Code too: Anthropic's own
# installer stood still at 15 MB on 31 Dec 2026, npm took seconds.
node_pin="$(pin .nvmrc)"; node_pin="${node_pin:-lts-latest}"
fnm install "$node_pin" >/dev/null && fnm default "$node_pin"
node_bin="$(dirname "$(fnm exec --using "$node_pin" node -p process.execPath)")"
for b in node npm npx; do ln -sfn "$node_bin/$b" "$B/$b"; done
npm install -g --no-fund --no-audit @openai/codex@latest @anthropic-ai/claude-code@latest playwright@latest bun@latest pnpm@latest @stripe/cli@latest >/dev/null
for b in codex claude playwright bun bunx pnpm stripe; do ln -sfn "$node_bin/$b" "$B/$b"; done
playwright install chromium webkit >/dev/null
# A bare `codex` gets this config's hooks, as /usr/local/bin/codex does on a server.
printf '#!/bin/sh\nexport AGENT_CODEX_BIN="$HOME/.local/bin/codex"\nexec "$HOME/.agents/bin/codex-launch.py" "$@"\n' > "$HOME/.local/launchers/codex"
chmod 755 "$HOME/.local/launchers/codex"

# The system's Python is 3.9; this config needs 3.11, and media_read.py needs Pillow.
uv python install 3.14 >/dev/null 2>&1; py="$(uv python find --managed-python 3.14)"; ln -sfn "$py" "$B/python3"
"$B/python3" -c 'import PIL' 2>/dev/null || uv pip install --quiet --python "$py" --break-system-packages pillow

[ -x "$B/hc" ] && bash "${AGENT_HOME:-$HOME/.agents}/dotfiles/herdr-startup.sh" || echo 'herdr startup: run dotfiles/herdr-startup.sh after hc is installed'
echo "node $(node --version) deno $(deno --version | awk 'NR==1{print $2}') codex $("$B/codex" --version | awk '{print $NF}') claude $(claude --version | awk '{print $1}') python $(python3 --version | awk '{print $2}') bun $(bun --version)"
