# Simon's Herdr setup

## Look: Dark Night

The whole look (theme, layout, the three mods below, icons, sounds, the look's settings keys) lives in
https://github.com/skowalskidev/dark-night-herdr, cloned to `~/dev/dark-night-herdr`; its README lists every
part and its `scripts/install.sh` installs it. Herdr theme files only accept colours (an extra field such
as `font` makes Herdr reject the theme), so the font lives on the layout and in settings.json.

1. `themes/dark-night.json`: colours, from its own repo
   (https://github.com/skowalskidev/dark-night-herdr, cloned to `~/dev/dark-night-herdr`). Graphite-based, with a black terminal
   (`#000000`), darker chrome/canvas (`#040405` / `#060708`), softer UI text
   (`colors.foreground` `#c4c6cc`), original graphite terminal text (`#d2d4d9`).
2. `layouts/simon.json`: clone of the shipped `main` layout (`layout.clone`), with:
   - root `font`: `JetBrains Mono` (ships with Herdr, nothing to install)
   - root `font_size`: 13
   - root `font_weight`: 500 (no visible effect: Herdr's bundled JetBrains Mono has one
     weight; 100, 500 and 900 render identical pixels. Weights work for installed
     system fonts, e.g. Menlo 400 vs 900 differ)
   - root `terminal_line_height`: 1.2
   - the `spaces` block uses mod `simon-spaces`
   - dark theme `dark-night`, light theme `paper` (set with `app.theme {"name":"dark-night"}`)
3. `mods/simon-spaces/`: clone of the shipped `spaces` mod (`mod.clone`). One change:
   worktree names use `t.muted` instead of `t.foreground`
   (`.text_color(tree ? t.muted : t.foreground).child(w.name)`).

4. Remote marking (Simon's pick): `colors.remote` (`#7ab8f5`) in the theme. `mods/simon-spaces/` puts a
   cloud (`mods/simon-spaces/cloud.svg`) tinted `remote` on each remote space row and machine header, and
   tints the machine's name; `mods/simon-agents/` (clone of `agents`, the layout's agents block points at
   it) shows the cloud plus the machine name in `remote` on each remote agent. Space names carry no "☁️ ".

5. Role agents (Simon, 2026-12-02: "the only pings and notifications I should receive are from my top
   agents"): the roles in `~/.agents/contracts/agent_roles.json` (Orchestrator, Reviewer) get a crown/eye and
   their theme colour, and `mods/simon-agents/` lists them in a **Team** section at the top of Agents whatever
   their status, so they never jump between Working and Done. `mods/simon-agents/` sounds a role space's
   top-level agent (not its sub-agents) exactly as Herdr sounds any agent: when it finishes while Simon
   isn't looking or needs him, with Herdr's own `sounds/herdr-done.mp3` / `sounds/herdr-blocked.mp3`
   (herdr-app `assets/sounds/done.mp3` and `request.mp3`, Apache-2.0). Simon, 2026-12-02: "i liked the
   defaults of herdr not the ios notifications", so no macOS banner and toasts keep Herdr's length. `mods/simon-toast/` (clone of `toast`, the
   layout's root `"toast"` points at it) closes a worker's finished/needs-you toast unseen; with no roles
   file every agent pings, as stock Herdr; `settings.json` points Herdr's
   own `sounds.done` / `sounds.blocked` at `sounds/silent.mp3`, so workers make no sound. Workers stay in
   the list with their status.

Where it lives: the look in the Dark Night repo; only `settings.json` (with `agent_roles` pointing the role
mods at `~/.agents/contracts/agent_roles.json`), `keys.json` and this file in `~/.agents/dotfiles/herdr-app/`.
`~/.agents/bin/agents-link.sh install` sets a machine up (clones the repo, runs its installer, copies the
personal files); `check` reports drift. Edit the look live here as usual: at the next session start
`agents-link.sh herdr-theme-sync` captures any change (a colour, a mod line, an icon) into the Dark Night repo,
retakes its palette and both previews, and pushes; other machines take it from the repo.
`herdr-capture <config-update worktree>` copies personal-file edits back for landing.

To recreate by hand: `bash ~/dev/dark-night-herdr/scripts/install.sh` with Herdr open.

## Choices and why

- Fonts tried and dropped: Monaspace Neon, Iosevka (too faint, its `.ttc` weights did not load),
  Fira Code, Geist Mono, Menlo, proportional Geist (breaks terminal columns).
- Size 15 felt too big; Medium weight on pure black felt glaring.
- Keys: `keys.json` is untouched. Cmd-W closes a tab (a single-tab space closes with it);
  Simon chose to keep it.
