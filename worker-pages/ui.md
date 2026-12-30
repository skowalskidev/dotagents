# Before the first edit of a screen, a style or a template

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/ui-conventions.md`

Only when you build or change a user interface.

### Minimal screens

He wants minimal screens. A region (card, modal, step, settings row) gets a label; add text only where missing it costs money,
data or a wrong choice (a price, "nothing was billed", an upload limit), one line, once. Delete what repeats a title, a
label or what a control plainly does. Occasional detail goes behind a disclosure. A row or card matches its siblings,
and a container's text still fits when a later step fills it.

### Look like the app and the platform

- Build from the app's existing component for that role, and treat empty, error and spacing the same on every sister screen
  (`references/code-best-practices.md` § Mount a shared part). Look at it beside its neighbours.
- In a horizontal pair the dismissive button is left (first in the DOM), the affirmative right: Cancel / Save.
- Illustrations and scenes are generated images from the Codex subscription's image tool, never a paid API
  (`references/agent-hosts.md` § Image generation); hand-drawn SVG scenes look wrong. SVG is for icons, logos and simple shapes.
- Add brief motion that answers the person's action, unasked (a dismissed card fades and collapses). Check the platform's guidance (Apple HIG,
  Material) and honour Reduce Motion. Nothing animates on every screen open.
