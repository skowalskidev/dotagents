# Simon's Herdr setup

## Look: Dark Night

The look lives in https://github.com/skowalskidev/dark-night-herdr, cloned to
`~/dev/dark-night-herdr`. Its source and `scripts/install.sh` own the theme, layout, mods and input.
That repo's own `CLAUDE.md` owns how its changes ship (test, merge, deploy); follow it, not this file.

1. `themes/dark-night.json`: the sole custom theme, displayed as **Dark Night**. Black terminal
   (`#000000`), graphite terminal text (`#d2d4d9`), pastel accents. Theme files accept colours;
   font settings belong to the layout or settings.json.
2. `layouts/dark-night.json`: the sole custom layout, agents above spaces. JetBrains Mono 13,
   weight 500, line height 1.2. Herdr's bundled font has one weight; the layout stores the selection.
3. `mods/dark-night-spaces/` and `mods/dark-night-agents/`: shared sidebar behaviour, local/remote
   worker counts, selected-row styling and muted worktree names. Remote rows use a blue cloud and
   machine name, with `colors.remote` `#7ab8f5`.
4. `mods/dark-night-input/`: inline native input below the terminal. Cmd+Shift+J focuses it.
   Enter accepts an open suggestion; another Enter sends. Shift+Enter adds a line. Slash completion
   works after whitespace and includes descriptions. Image pastes/drops show miniatures, hover
   previews and click-to-open originals. Previews use `data/dark-night-previews`; originals use
   `~/.local/state/dark-night-herdr/input/`. The Pi variant and Cmd+Shift+I are retired.
5. Role agents: `~/.agents/contracts/agent_roles.json` names the Orchestrator and Reviewer.
   The sidebar gives their spaces a crown/eye and a stable **Team** section. Notifications use
   Herdr's stock `toast` mod and bundled sounds, with no custom notification filter, replacement
   playback or theme-owned silent sound paths. Workers retain stock notification behaviour.

Only personal `settings.json`, `keys.json` and this file live in `~/.agents/dotfiles/herdr-app/`.
The input installer owns its shortcut; the theme repo owns all look files. Cmd-W keeps its stock
tab-close action.

## Install and capture

`~/.agents/bin/agents-link.sh install` clones the theme repo, runs its installer and copies personal
files. `check` reports drift without overwriting live edits.

At session start, `agents-link.sh herdr-theme-sync` captures home-machine look changes, updates the
palette/previews and commits locally. It never pushes or pulls into the editing checkout. Pending
commits report `local look commit waiting for push`. Other machines pull and install the published look.

`herdr-capture <config-update worktree>` copies personal-file edits back for review and landing.
To recreate the look by hand, run `bash ~/dev/dark-night-herdr/scripts/install.sh` with Herdr open.
Expect `dark-night: done`; `bash ~/dev/dark-night-herdr/scripts/install.sh --check` then exits 0.

## Choices and why

- Fonts tried and dropped: Monaspace Neon, Iosevka (too faint; its .ttc weights did not load),
  Fira Code, Geist Mono, Menlo and proportional Geist (breaks terminal columns).
- Size 15 felt too big; Medium weight on pure black felt glaring. Keep the selected setup in the source layout.
- Keep Herdr's stock notifications and built-in assets. Custom sidebar and input changes stay in
  their three named mods.
