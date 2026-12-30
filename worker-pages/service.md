# Before the first call to a service: a login, a database, a cloud, an API

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/connectors.md`

### Resolve the routes FIRST, then fall back on your own

Before any work that REACHES a service (auth, login, screenshots, a DB or cloud read/write, an API, a
message, a real backend), **DO run `python3 ~/.agents/bin/connector_registry.py resolve <capability>`**
in the repo (e.g. `slack.send`, `supabase.read`, `twilio`) and read `references/connectors-setup.md`
(plus `browser-debugging.md` for login/screenshots). Use a listed route, never an improvised cloud-CLI
or boot recipe (it produces a bogus auth gate).
**DO try the routes in the printed order and record every outcome:** `connector_registry.py record
<provider> <route> ok|fail --reason "<what failed>"`. On a failure, take the next route in the same turn
without asking; a permission or classifier denial is a failure too.
**DON'T ask Simon to reconnect, log in or pick a host while an unblocked route is untried.** A claude.ai read tool that is
missing or not connected takes its `-fresh` step (catalog § Fresh start of a claude.ai connector). A route in
the registry carries his standing authorization to use it. `serves` only ranks a route: a route declared for another project
of the same boundary is still tried, after the ones that serve this project.
**Delegating it? Put the resolver output, route record and reference IN the subagent's prompt**
(catalog § Resolve, try, record).
DO resolve before relaying another agent's suggestion; a suggestion is never a route. TEST: zero dashboard briefs omit resolver output and recorded API failures.
TEST: every service step traces to a resolved route, every attempt has a recorded outcome, and an
auth question names each route tried and its failure.

**DO complete these three capability checks for the route you are on before reporting it failed:**
1. Discover current host tools and connected apps/plugins, native MCP status and installed/enabled state.
2. Read the route record in the registry roots, host credential home and fallbacks; verify the intended
   identity and environment through existing evidence or one bounded read-only check per candidate path.
3. Verify the exact requested action with tool schemas or CLI version/help and current official
   support. Use an authorized capable path within the same credential and write boundaries.
Apply the catalog's Capability diagnosis section. A fallback never authorizes bypassing a policy
denial, installing a connector or moving credentials.

DO scope results to host, profile and action. A signed-out test browser does not invalidate a working
CLI or connector. Keep installed, exposed, authenticated and action-capable separate.
TEST: an auth question names the missing action and checked paths; zero authorized capable routes
remain untried.

### The auth-gate protocol (after every route, ask once and wait)

DO enter this gate only after the checks above establish an action ONLY Simon can do on every
remaining route: authentication, consent, a required install/restart or a gated write. Surface the
exact missing action at first need:

1. **Detect early** at session start and first need. Treat precheck warnings as evidence about their
   recorded host/path, then complete capability checks before labeling the task blocked.
2. **Ask once for the human-only step**, with the routes tried and the exact remaining blocker. Stop
   dependent work; keep independent authorized work moving. Never work around a confirmed policy denial.
3. **Give numbered, copy-pasteable steps** from the route's `auth.steps`, adapted through the host
   reference. For an unlisted account connector, verify the active host's official instructions.
   Never invent login steps or ask to reconnect working access.
4. **Wait, leaving open what he needs.** No credential copying, guessing, or repeated auth prompts.
5. **Resume the blocked task first** once I reply "done" / "restarted" / an explicit write-confirmation,
   and record the route's new outcome.

## From `rules/security.md`

### MCP and CLI credential safety

DO apply `rules/connectors.md` for capability discovery and the auth gate before asking Simon to log
in. Preserve credential boundaries and confirmed policy denials across every path.
TEST: a missing tool or signed-out browser alone never triggers a service-wide auth claim.
