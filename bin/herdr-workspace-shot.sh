#!/usr/bin/env bash
# herdr-workspace-shot.sh <out.png>: photograph Simon's whole Herdr look (the simon layout, its mods, the
# Dark Night theme, the agent-role marks) on a staged workspace with neutral names, for the public theme
# README. Nothing real is in it: a throwaway window with its own home and its own hc core session shows six
# stand-in agents (bin/herdr-demo-agent.sh) and a stand-in remote machine reached with `sh -c`. Shoots only
# when the Orchestrator space is shown with nothing floating over it, then removes everything it made.
# Run by bin/agents-link.sh herdr-theme-sync; needs Herdr (herdr-app) and the live Herdr home.
set -euo pipefail
out="${1:?usage: herdr-workspace-shot.sh <out.png>}"
A="${AGENT_HOME:-$HOME/.agents}"
live="${HERDR_LIVE_HOME:-$HOME/.config/herdr-app}"
theme="${DARK_NIGHT_DIR:-$HOME/dev/dark-night-herdr}/themes/dark-night.json"
agent="${HERDR_DEMO_AGENT:-$A/bin/herdr-demo-agent.sh}"
home="$(mktemp -d /tmp/dnw.XXXX)"   # short: the window's socket path must fit SUN_LEN
export HERDR_APP_HOME="$home" HC_SESSION="dnw$$"
remote="dnwr$$" app_pid=""
cleanup() {
  hc machine rm cloud-box >/dev/null 2>&1 || true
  HC_SESSION="$remote" hc server stop >/dev/null 2>&1 || true
  [ -n "$app_pid" ] && kill "$app_pid" 2>/dev/null || true
  hc server stop >/dev/null 2>&1 || true
  rm -rf "$home"
}
trap cleanup EXIT

mkdir -p "$home/themes" "$home/layouts" "$home/mods"
cp "$theme" "$home/themes/"
cp "$live/layouts/simon.json" "$home/layouts/"
cp -R "$live/mods/simon-spaces" "$live/mods/simon-agents" "$home/mods/"
python3 - "$live/settings.json" "$home/settings.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1])); s["theme"] = "dark-night"
open(sys.argv[2], "w").write(json.dumps(s, indent=2) + "\n")
PY
printf '{"frame.welcomed":"finished","layout":"simon"}\n' > "$home/shared.json"
printf '{"last_run":"%s","presented":[]}\n' "$(herdr-app --version | awk '{print $NF}')" > "$home/update-notes.json"
printf '{"state":"windowed","bounds":[60.0,60.0,1440.0,880.0]}\n' > "$home/window.json"

herdr-app >"$home/app.log" 2>&1 &
app_pid=$!
for _ in $(seq 1 60); do herdr-app status >/dev/null 2>&1 && break; sleep 0.5; done
herdr-app status >/dev/null 2>&1 || { echo "workspace-shot: the window did not start (see $home/app.log)" >&2; exit 1; }
herdr-app do layout.switch '{"name":"simon"}' >/dev/null
herdr-app do app.theme '{"name":"dark-night"}' >/dev/null
hc machine add --via 'sh -c' --name cloud-box --session "$remote" >/dev/null

space() {  # space <name> <status> [transcript] [machine]
  herdr-app do space.new "{\"name\":\"$1\",\"argv\":[\"bash\",\"$agent\",\"$2\",\"${3:-}\"],\"focus\":false${4:+,\"machine\":\"$4\"}}" >/dev/null
}
space "Orchestrator" working transcript
space "Reviewer" idle
space "Star chart" working
space "Moonrise times" done
space "Sky glossary" idle
space "Telescope sync" working "" cloud-box
orch="$(herdr-app ls | python3 -c 'import json,sys; print(next(s["id"] for s in json.load(sys.stdin)["spaces"] if s["name"] == "Orchestrator"))')"
herdr-app do space.select "{\"id\":\"$orch\"}" >/dev/null
sleep 10   # agents print after 1.5 s; icons, role marks and the machine state need a few refreshes
# A new window draws terminal output only on its next frame: a zoom step forces one.
herdr-app do app.zoom_in >/dev/null && herdr-app do app.zoom_reset >/dev/null && sleep 1.5

connected() { hc machine ls --json | python3 -c 'import json,sys; sys.exit(0 if all(m.get("state") == "connected" for m in json.load(sys.stdin)["machines"]) else 1)'; }
clean() { connected && herdr-app status | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("space") == sys.argv[1] and not d.get("overlays") else 1)' "$orch"; }
for _ in $(seq 1 30); do
  if clean && herdr-app shot "$home/shot.png" >/dev/null && clean; then mv "$home/shot.png" "$out"; echo "wrote $out"; exit 0; fi
  sleep 1
done
echo "workspace-shot: no clean frame in 30 s (another space or a toast was showing); no image written" >&2
exit 1
