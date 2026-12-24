# Before the first edit of a screen, a style or a template

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/ui-conventions.md`

### Scope

Applies when building or editing a user interface: `.tsx`, `.jsx`, `.vue`, `.svelte`, `.css`,
`.scss`, and any template that renders one. Nothing here applies to CLI output, logs, agent docs
or API responses. If the task is not UI, skip this file.

### Scope / Button order — negative LEFT, positive RIGHT

In a horizontal button pair the dismissive action goes **left** (first in the DOM), the affirmative
**right**: Cancel / Save, Back / Continue, ✗ / ✓. shadcn `AlertDialog` does this (`AlertDialogCancel`
then `AlertDialogAction`); match it in custom `DialogFooter`s and inline edits. Vertical stacks are exempt.

### Scope / Label-first is the default for every region — new and edited (system rule)

A "region" = any titled block (section/card header, modal, step, settings row). The default holds when
a region is BUILT, not only edited — never left for a later sweep. A row in a list or a card in a set
matches its siblings: when they all carry a description, so does the new one.

**DO** default every region to one LABEL — its title alone, 2-5 words, no verb ("Voice").
**DO** add a second block (`subtitle`/`description=`, or a `<p>` under the title) ONLY when it states
behaviour invisible on screen whose loss costs money, data, or a wrong choice — a price, a dry-run
"nothing was billed", an upload limit, a consent target. One line, once.
**DO** put occasional detail behind a disclosure (Details toggle), not inline.
**DON'T** ship a block that restates the title, a label, an adjacent control, or what a clickable thing
obviously does — new or edited. Delete it, don't shorten it; four cards need no "pick one".
**DON'T** let a container's subtitle go stale: a first-step description must still hold when a later
step replaces the body.

TEST: a title+subtitle region has NO subtitle, or one naming a cost/data/wrong-choice consequence.
Count blocks before/after — no drop means you compressed, not deleted.

### Scope / Illustrations are generated images, not hand-drawn SVG

**DO make every new illustration or scene a generated raster from the Codex subscription image
tool** (`references/agent-hosts.md` § Image generation, no spend). Hand-written SVG stays for icons,
logos and simple shapes.
TEST: no new illustration in the diff is a hand-authored `<svg>` path drawing.

### Scope / Motion where it fits, checked against the platform

DO add brief motion tied to the person's action without being asked (a dismissed card fades and
collapses, a state change cross-fades), only after checking the platform owner's guidance (Apple HIG
Motion, Material motion); off under Reduce Motion. DON'T animate on every screen open (rings, charts).
TEST: each new animation cites its guidance page and has a Reduce Motion path.

### Scope / Build from what the app already has

**DO build each new element from the app's existing component for its role, name it, and match a new
treatment (empty or error state with a next step, spacing) on every sibling path:**
`references/code-best-practices.md` § Mount a shared part. TEST: a screenshot shows it by its neighbours.
