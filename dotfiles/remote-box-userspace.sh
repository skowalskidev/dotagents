#!/usr/bin/env bash
# remote-box-userspace.sh — everything a remote agent box needs that takes no sudo
# (references/remote-machine-setup.md §§ 4, 6). Run on the box by the agent, in the background
# (it takes minutes; `hc exec` stops at about 60 s):
#
#   bash ~/.agents/dotfiles/remote-box-userspace.sh [repo dir]
#
# The repo dir supplies the runtime pins (.nvmrc, .dvmrc); without one, Node LTS and the latest Deno.
# Idempotent. Installs: fnm + Node, Deno (sha256 checked), Codex, Playwright Chromium and Bun via npm,
# uv, ripgrep and gitleaks, Claude Code via Anthropic's native installer, the PATH block above the .bashrc interactive guard, and,
# for a repo with an android/ app (or REMOTE_BOX_ANDROID=1), the JDK, Android SDK and an `agent` emulator.
set -euo pipefail
[ "$(uname -s)" != Darwin ] || exec bash "$(cd "$(dirname "$0")" && pwd)/mac-worker-userspace.sh" "$@"
repo="${1:-}"
mkdir -p "$HOME/.local/bin" "$HOME/.cache/remote-box" && cd "$HOME/.cache/remote-box"
unz() { python3 -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$1" "$2"; }
pin() { [ -n "$repo" ] && [ -f "$repo/$1" ] && tr -d ' \nv' < "$repo/$1" || true; }

# PATH block, ABOVE the interactive guard so a non-interactive `ssh host cmd` sees it. The last line
# puts /usr/local/bin first again: fnm's multishell dir would otherwise shadow the /usr/local/bin/codex
# launcher, and a bare `codex` would skip the config's hooks.
if ! grep -q '# agent-box PATH' "$HOME/.bashrc" 2>/dev/null; then
  { echo '# agent-box PATH (above the interactive guard so non-interactive ssh sees it)'
    echo 'export PATH="$HOME/.local/bin:$HOME/.deno/bin:$HOME/.local/share/fnm:$PATH"'
    echo 'command -v fnm >/dev/null 2>&1 && eval "$(fnm env --shell bash)"'
    echo 'export PATH="/usr/local/bin:$PATH"  # config launchers (codex hooks) win over fnm'
    echo; cat "$HOME/.bashrc" 2>/dev/null || true; } > "$HOME/.bashrc.new" && mv "$HOME/.bashrc.new" "$HOME/.bashrc"
fi
export PATH="$HOME/.local/bin:$HOME/.deno/bin:$HOME/.local/share/fnm:$PATH"
# Node's compile cache defaults to /tmp/node-compile-cache, unbounded (3.1 GB on a VPS); keep it in ~/.cache,
# where bin/state_retention.py cap_node_cache bounds it. Above the interactive guard, like the PATH block.
if ! grep -q '# agent-box node cache' "$HOME/.bashrc" 2>/dev/null; then
  { echo '# agent-box node cache'
    echo 'export NODE_COMPILE_CACHE="$HOME/.cache/node-compile-cache"'
    echo; cat "$HOME/.bashrc" 2>/dev/null || true; } > "$HOME/.bashrc.new" && mv "$HOME/.bashrc.new" "$HOME/.bashrc"
fi

# fnm (no checksum file is published; GitHub release over TLS) + Node from the pin
if ! command -v fnm >/dev/null; then
  curl -fsSLo fnm.zip https://github.com/Schniz/fnm/releases/latest/download/fnm-linux.zip
  mkdir -p "$HOME/.local/share/fnm" && unz fnm.zip "$HOME/.local/share/fnm" && chmod +x "$HOME/.local/share/fnm/fnm"
fi
eval "$(fnm env --shell bash)"
node_pin="$(pin .nvmrc)"; node_pin="${node_pin:-lts-latest}"
fnm install "$node_pin" && fnm default "$node_pin" && fnm use "$node_pin" >/dev/null
# Keep non-login/boot commands on this installed repo pin, even if fnm's default later changes.
node_exec="$(node -p process.execPath)"
[ -x "$node_exec" ] || { echo 'remote-box-userspace: selected Node executable is missing' >&2; exit 1; }
node_bin="${node_exec%/*}"
for b in node npm npx; do ln -sf "$node_bin/$b" "$HOME/.local/bin/$b"; done

# Deno from the pin, sha256 checked against the release's own checksum file
deno_pin="$(pin .dvmrc)"
if [ -z "$deno_pin" ]; then deno_pin="$(curl -fsSL https://dl.deno.land/release-latest.txt | tr -d 'v\n')"; fi
if [ "$(deno --version 2>/dev/null | head -1 | awk '{print $2}')" != "$deno_pin" ]; then
  base="https://github.com/denoland/deno/releases/download/v$deno_pin/deno-x86_64-unknown-linux-gnu.zip"
  curl -fsSLo deno.zip "$base" && curl -fsSLo deno.sha "$base.sha256sum"
  echo "$(awk '{print $1}' deno.sha)  deno.zip" | sha256sum --check --strict
  mkdir -p "$HOME/.deno/bin" && unz deno.zip "$HOME/.deno/bin" && chmod +x "$HOME/.deno/bin/deno"
fi

# Codex, Playwright, Bun (gstack needs it), pnpm, and Stripe's CLI for test payments on a local stack; npm avoids the curl|bash installers
npm install -g @openai/codex@latest playwright@latest bun@latest pnpm@latest @stripe/cli@latest >/dev/null
npm_bin="$(npm prefix -g)/bin"
for b in bun bunx pnpm stripe; do ln -sf "$npm_bin/$b" "$HOME/.local/bin/$b"; done
[ -x /usr/local/bin/codex ] || ln -sf "$npm_bin/codex" "$HOME/.local/bin/codex"  # found without a login shell; remote-box-sudo.sh brings the launcher
npx -y playwright install chromium webkit >/dev/null

# Python browser tests need the binding as well as Chromium. uv owns the isolated environment;
# matching Node/Python versions reuse the same browser revision, without system pip or sudo.
if ! command -v uv >/dev/null 2>&1; then
  curl -fsSLo uv-install.sh https://astral.sh/uv/install.sh
  UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh uv-install.sh
fi
playwright_version="$(node -p 'require(process.argv[1]+"/playwright/package.json").version' "$(npm root -g)")"
uv run --no-project --with "playwright==$playwright_version" python3 -c 'from playwright.sync_api import sync_playwright' >/dev/null

# ripgrep is required by native config checks. Respect an existing user-space rg just like an apt one.
if ! command -v rg >/dev/null 2>&1; then
  rg_version=16.0.0  # deps: github BurntSushi/ripgrep
  rg_archive="ripgrep-$rg_version-x86_64-unknown-linux-musl.tar.gz"
  rg_url="https://github.com/BurntSushi/ripgrep/releases/download/$rg_version/$rg_archive"
  curl -fsSLo "$rg_archive" "$rg_url"
  curl -fsSLo "$rg_archive.sha256" "$rg_url.sha256"
  sha256sum --check --strict "$rg_archive.sha256"
  tar -xzf "$rg_archive"
  install -m 755 "${rg_archive%.tar.gz}/rg" "$HOME/.local/bin/rg"
fi

# gitleaks from its own release: Debian's package is too old for `gitleaks git`, which dotfiles/secret-scan.sh calls on each commit.
if ! gitleaks git --help >/dev/null 2>&1; then
  gl_version=8.30.1  # deps: github gitleaks/gitleaks
  gl_archive="gitleaks_${gl_version}_linux_x64.tar.gz"
  gl_url="https://github.com/gitleaks/gitleaks/releases/download/v$gl_version"
  curl -fsSLo "$gl_archive" "$gl_url/$gl_archive"
  curl -fsSLo gitleaks.sums "$gl_url/gitleaks_${gl_version}_checksums.txt"
  grep " $gl_archive\$" gitleaks.sums | sha256sum --check --strict
  tar -xzf "$gl_archive" gitleaks && install -m 755 gitleaks "$HOME/.local/bin/gitleaks"
fi

# Claude Code, Anthropic's native installer (downloaded to a file, then run)
if [ ! -x "$HOME/.local/bin/claude" ]; then
  curl -fsSLo claude-install.sh https://claude.ai/install.sh && bash claude-install.sh
fi

# Android (when the repo has an android/ app, or REMOTE_BOX_ANDROID=1): Temurin JDK at the app's
# jvmToolchain (default 17, sha256 from Adoptium's API), Google's cmdline-tools (sha1 from its repository
# XML), platform-tools, the emulator and one x86_64 google_apis image at compileSdk, and an AVD named
# agent. AGP downloads the build-tools it needs itself. Licenses are accepted for the user.
if [ -f "$repo/android/gradlew" ] || [ "${REMOTE_BOX_ANDROID:-}" = 1 ]; then
  gk="$(cat "$repo"/android/app/build.gradle* 2>/dev/null || true)"
  jdk="$(printf '%s' "$gk" | grep -oE 'jvmToolchain\(([0-9]+)' | grep -oE '[0-9]+' | head -1 || true)"; jdk="${jdk:-17}"
  api="$(printf '%s' "$gk" | grep -oE 'compileSdk *= *[0-9]+' | grep -oE '[0-9]+' | head -1 || true)"; api="${api:-37}"
  JAVA_HOME="$HOME/.local/jdk-$jdk"; ANDROID_HOME="$HOME/Android/Sdk"; export JAVA_HOME ANDROID_HOME
  if [ ! -x "$JAVA_HOME/bin/java" ]; then
    read -r url sum < <(curl -fsSL "https://api.adoptium.net/v3/assets/latest/$jdk/hotspot?architecture=x64&image_type=jdk&os=linux&vendor=eclipse" \
      | python3 -c 'import json,sys; b=json.load(sys.stdin)[0]["binary"]["package"]; print(b["link"], b["checksum"])')
    curl -fsSLo jdk.tgz "$url" && echo "$sum  jdk.tgz" | sha256sum --check --strict
    mkdir -p "$JAVA_HOME" && tar -xzf jdk.tgz -C "$JAVA_HOME" --strip-components=1
  fi
  if [ ! -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" ]; then
    read -r clt sha < <(curl -fsSL https://dl.google.com/android/repository/repository2-3.xml | python3 -c '
import sys, xml.etree.ElementTree as E
for p in E.parse(sys.stdin).getroot().iter("remotePackage"):
    if p.get("path") == "cmdline-tools;latest":
        for a in p.iter("archive"):
            u = a.find("complete/url").text
            if "linux" in u:
                print("https://dl.google.com/android/repository/" + u, a.find("complete/checksum").text); sys.exit()')
    curl -fsSLo clt.zip "$clt" && echo "$sha  clt.zip" | sha1sum --check --strict
    unz clt.zip clt && mkdir -p "$ANDROID_HOME/cmdline-tools" && mv clt/cmdline-tools "$ANDROID_HOME/cmdline-tools/latest"
    chmod +x "$ANDROID_HOME/cmdline-tools/latest/bin/"*
  fi
  grep -q 'ANDROID_HOME=' "$HOME/.bashrc" || python3 - "$HOME/.bashrc" "$jdk" <<'PY'
import sys
p, jdk = sys.argv[1], sys.argv[2]; s = open(p).read()
b = (f'export JAVA_HOME="$HOME/.local/jdk-{jdk}"\nexport ANDROID_HOME="$HOME/Android/Sdk"\n'
     'export PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"\n')
i = s.find('case $- in'); open(p, 'w').write(s[:i] + b + s[i:] if i >= 0 else b + s)
PY
  PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$PATH"
  img="system-images;android-$api.0;google_apis;x86_64"
  yes 2>/dev/null | sdkmanager --licenses >/dev/null || true
  sdkmanager --install platform-tools emulator "platforms;android-$api.0" "$img" >/dev/null
  [ -d "$ANDROID_HOME/system-images/android-$api.0/google_apis/x86_64" ] || { echo "android: $img did not install" >&2; exit 1; }
  avdmanager list avd 2>/dev/null | grep -q 'Name: agent' || echo no | avdmanager create avd -n agent -k "$img" -d pixel_7 >/dev/null
  echo "android: java $jdk, sdk $api, avd agent"
fi

if [ -x "$HOME/.local/bin/hc" ]; then
  bash "${AGENT_HOME:-$HOME/.agents}/dotfiles/herdr-startup.sh"
else
  echo 'herdr startup: run dotfiles/herdr-startup.sh after native hc installation'
fi

cd "$HOME" && rm -rf "$HOME/.cache/remote-box"
echo "node $(node --version) deno $(deno --version | head -1 | awk '{print $2}') codex $(codex --version | awk '{print $NF}') claude $("$HOME/.local/bin/claude" --version | awk '{print $1}') bun $(bun --version)"
