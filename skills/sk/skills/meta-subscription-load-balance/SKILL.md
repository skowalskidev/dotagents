---
name: meta-subscription-load-balance
description: Load balance Simon's AI subscriptions (Claude, Codex/ChatGPT, more later) so none runs out early and none resets with quota unused. Simon tells it which subs he has, their reset times and how much to keep; it records them locally, verifies each provider's limit and reset rules online, reads live usage, then sends workers to the sub whose quota would expire unused first, backs off at each sub's floor (Codex kept for reviews, Claude soft stop at 95%), waits for resets with the checkpoint-and-resume timer, flips the worker provider order on its own, and tells Simon when a switch needs him (a login or plan change). Use for "load balance my subscriptions", "we're running out of claude, move to codex", "drain codex to 10% and keep it for reviews", "i have these subs and these reset times", "which sub should we use now", "switch subs", or "use the next available quota".
---

# Subscription load balance

Engine: `bin/subscription_balance.py` (policy, `status`, `apply`). Soft stop, checkpoint and resume:
`bin/quota_resume.py` and `references/usage-limits.md`. This skill is the front door Simon talks to.

## 1 · Record the subscriptions

DO write what Simon says into `~/.config/agents/subscriptions.local.json` (local, never committed; the
schema is in the engine's docstring): provider, plan, reset (`weekly_reset` weekday/time/tz or an exact
`resets_at`), `floor_pct_left` (default 5; Codex 10 when it is kept for reviews), `reserve_role` and his
stated `used_pct` with the time he said it. A sub that needs a login or plan change before use gets a
`needs` line. A Claude sub signed in on a profile's own login folder names it (`profile`). Copy the file to every Herdr machine with `hc file write --on <machine> <absolute path>`
(an absolute path: `hc file write` takes `~` literally) and `chmod 600` it there.
TEST: `python3 ~/.agents/bin/subscription_balance.py status` lists every sub he named.

## 2 · Verify the rules online

DO check each provider's limit and reset rules on its own pages, once per session, and note any
difference from what Simon said:
- Anthropic: session limit resets five hours after the first message; the weekly limit resets at a fixed
  time per account shown in Settings > Usage; Claude Code and claude.ai share it
  ([usage and length limits](https://support.claude.com/en/articles/11647753-usage-and-length-limits)).
- OpenAI Codex: per-plan five-hour and weekly limits, `/status` in the CLI and the usage dashboard show
  them; past the included limit, available credits let work continue
  ([Codex pricing](https://learn.chatgpt.com/docs/pricing)). Credits are spend: the credit guard in
  `quota_resume.py` denies Codex calls at 98% (`rules/spend-approval.md`).
TEST: each sub in the report cites its provider page.
TEST: every sub in the hand-back shows a live reading or names the meter it could not read.

## 3 · Read live usage

DO read every meter live before deciding: `python3 ~/.agents/bin/subscription_balance.py status
--refresh` runs `quota_resume.py read` (Claude `/usage`, Codex app-server `account/rateLimits/read`; zero
model calls) and prints each sub with its source. A live reset over an hour off the stated one is
flagged; update the file to the live value. When a reader fails, use the fallback in
`references/usage-limits.md` § Read the meter and say which meter could not be read.
DON'T click "Use reset" or "Add more", buy credits, turn on automatic reload or usage credits, or use a
free reset credit: they are spend or one-time, irreversible actions that only Simon takes.

## 4 · Apply the policy

The engine decides; never hand-edit the order:
- usable headroom = 100 - used% - floor; urgency = headroom / hours to reset. Workers go to the most
  urgent sub first, which drains the quota that would otherwise reset unused.
- The slowest window of a sub gives its urgency, and the leading sub stays until another is 1.25 times as urgent.
- Each machine is also judged by its own login: `place` refuses an agent on a machine whose account is at its floor.
- A sub at its floor leaves the worker order and keeps its reserve role (Codex: reviews only). Claude
  sessions soft-stop at 95% and Codex sessions at 100 - floor, checkpoint, and resume after the reset.
- `apply` writes `workerProviderOrder` in `identity.local.json` when the decision changes. Hooks re-run it
  on every reading, prompt, session start and resume, so it flips as subs cross floors or reset. Meters
  refresh at prompts, session starts and tool results when older than 30 minutes, and at each resume.
- When the LEADING provider changes, the Mac hub flips every machine's overlay
  (`subscription_switch.py overlays`) and queues the move: the orchestrator's next prompt says to run it.
DO move every machine on a switch: run, in the background,
`python3 ~/.agents/bin/subscription_switch.py migrate --to <provider> --include-orchestrator`. It
checkpoints every running agent at once (commit, push, resume note, ack), relaunches each on the new
provider from its note one at a time, and closes the old terminal only after the successor confirms;
the orchestrator moves last through its role launcher. Hand Simon one line per machine.
DO run `python3 ~/.agents/bin/subscription_switch.py overlays` after step 1, then hand back `status`
in one line per sub.
- Every sub low: each session soft-stops, checkpoints and resumes at its machine's first reset
  (`references/usage-limits.md` § Resume after the reset).
DON'T buy credits, turn on usage credits or move to API billing to keep going.

## 5 · Hand back

One line per sub (used, floor, reset, role now) and the worker order. Name a `needs Simon` line as the
`Action needed` with the exact login or plan step; otherwise `No action needed`.
