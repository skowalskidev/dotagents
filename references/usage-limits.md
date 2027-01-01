# Usage limits: soft stop before the wall, resume once after the reset

Claude plans carry a rolling session limit and a weekly limit, shared across claude.ai, Claude Code
and mobile ([limit resets](https://support.claude.com/en/articles/17007452-about-limit-resets),
[usage and length limits](https://support.claude.com/en/articles/11647753-usage-and-length-limits),
researched 2026-11-24). Goal (Simon, 2026-12-11): leave the orchestrator and every worker on every
machine running, spend the plan on purpose up to the limit, and have everything pick up on its own
after the reset with no lost work. Engine: `bin/quota_resume.py` (its docstring holds the detail).
Which subscription the workers spend: `/sk:meta-subscription-load-balance` (`bin/subscription_balance.py`); a switch
moves every running agent on every machine (`bin/subscription_switch.py`).
A login on the work or personal list joins the balance by itself at its first use, on every machine, and the leads get
one line. One on neither list starts nothing.
DO record his standing word for one provider with its end, on each machine: `bin/subscription_balance.py prefer openai --until
<ISO time with zone> --words "<his words>"`; `prefer none` lifts it.
TEST: `subscription_balance.py status` prints "asked for first until" while his word holds.

DO order available plans by unused weekly quota at risk: usable weekly headroom squared, divided by hours to the
observed reset. For weak reset dates, use the earlier of that date and a three-day risk horizon; an unused period's
moving now-plus-seven-days estimate is no deadline. This is an allocation score, not a forecast of future usage.
DO give every new worker, reader and helper to the first provider until it cannot take that work; the second is a
fallback, never a share. Explicit human orders, provider-bound work, capability requirements and the stop
keep their existing owners. Ordinary starts recompute the order from the saved readings without a model call.
DO retain the winning address and organization through new-worker placement. Among machines passing every
existing admission check, prefer a fresh measured plan with spare capacity by the same weekly loss score.
Give it every new start while one of its machines has room: done there at most twice as late as on the soonest machine (`PLAN_WORTH`).
Use machine load to choose among its machines, then fall back when it cannot take the work. Judge the providers by the plan each would
start on in that moment, not by the best plan anywhere (`order_offers`). Explicit placement, platform needs, boundary, machine caps and soft stops
retain their checks. A profile's own folder never borrows the default login's reading. Missing or stale plan
identity supplies no preference. The existing launch login check verifies the selected organization again.
TEST: `bin/machine_allocator.test.py` QuotaPlanPlacement covers a fuller plan on the faster machine beside
a spare plan resetting tomorrow, fallback at capacity, short-window stops, boundaries, a full machine with the better plan and the
provider that is left then (the fix for a Claude start on a plan close to its stop while the emptier one was signed in on a full Mac, 2026-12-31).
DO prefer spare weekly quota immediately when another usable plan is over 80% used. No near-tie hold applies
there. Otherwise a near score tie may retain the current leader for at most five minutes after its actual change;
a sure deadline wins an exact tie before larger spare quota, and short-window changes never supply weekly urgency.
DO label an unidentified week unknown and an assumed post-reset zero assumed, including launch explanations.
A short limit can restrict admission but cannot become the week. Codex readers retain the native window duration.
TEST: `bin/subscription_balance.test.py` covers bounded holds, spare-versus-full priority, short-only readings,
weak unused dates and explicit preference; the existing worker launcher owns strict fallback.

## Read the meter

DO read every configured plan through the existing hourly config check on every machine, including each Claude
login folder and Codex. Signed-in folders read side by side, at most 40 seconds each and 45 seconds for the pass;
late reads fail and their owned children terminate and reap. Age starts at read completion. Status-line readings,
Codex rate-limit events and fresh explicitly stated figures are
the local fallbacks. The event timestamp owns age, never an idle file's modification time. Home combines the
same-boundary snapshots already brought back by hourly checks. A week older than 75 minutes or missing its
weekly identity is unknown; an unused native week with no reset is measured zero with a weak unknown deadline.
DO keep where a number was read separate from where that plan is usable now. A remote snapshot names its
current address and organization beside each reading; provenance alone never promotes an away plan.
DON'T ask Simon for a usage number, and open no row for an unread plan or for the day's numbers. `status` shows such a plan as
"not known since <when>"; the next reading of a chat or machine on that login fills it. Never sign in or consume a reset to read it.
DO try and count only a plan some machine is signed in to; one that no login uses any more stays in the list and costs no hourly try.
DO keep the day's numbers per plan in `state/quota/subscription-daily.json` at each home check.
Retain each observed usage drop and changed reset date separately. Report last observed unused share and
the measurement gap; a changed date alone proves no reset. An estimate over 20% beside another plan over 80%
is an estimated miss only with readings at most six hours apart. A longer gap is unknown for both pass and miss,
including providers whose period can refresh early. Exact loss remains unknown, never a pass by default.
TEST: `bin/subscription_balance.test.py` covers the hourly clock, two organizations, failed native reads,
fresh remote fallback, an unread plan that asks nobody, daily reset transitions and event age independent of file modification.

Simon's words, 2026-12-11: "i hope you researched online how to check codex and claude usage because you need to know when to
stop".

DO read the CLI's own signal first: Claude Code hands every status-line command
`rate_limits.five_hour` / `seven_day` `used_percentage` and `resets_at`
([status line § rate-limit usage](https://code.claude.com/docs/en/statusline)). `settings.json`
`statusLine` runs `quota_resume.py statusline`, which stores the newest reading per machine in
`state/quota/reading.json` and shows `5h 23% · 7d 41%`. Codex workers read their own
`rate_limits.primary` / `secondary` from the Codex session log.
DO watch every limit the account reports, not a fixed pair. Simon's words, 2026-12-26: "you need to look at the [short] limit because
that may or may not run out" and "update the config to watch all available limits because it varies by account". One login has a
5-hour and a weekly limit, another adds a week for one model, a spend limit, or separate Codex limits. The status line names the
shared ones, `/usage` names the others, and both are kept until they reset.
DO apply a limit of one model to work on that model only: a full week of Fable stops Fable, other models go on, and the account
still counts as having room. DO name each limit with its percent when you report plan use. DON'T report the week alone.
EXAMPLE: `5h 17% · 7d 46% · 7d Fable 96%`: a Fable session stops, an Opus session works on.
TEST: `bin/quota_resume.test.py` every_limit_of_an_account; a line `/usage` words in a new way is printed, never dropped in silence.
DO read both meters on demand with `python3 ~/.agents/bin/quota_resume.py read` (zero model calls):
Claude through `claude -p /usage` (a local command: `num_turns` 0, cost 0), Codex through the Codex
app-server `account/rateLimits/read` (schema: `codex app-server generate-json-schema`), which returns
the numbers chatgpt.com/settings/usage shows. A prompt or session start refreshes meters older than
30 minutes in a detached child; `resume` reads them before deciding.
DO fall back when a reader fails: Claude in Chrome on the signed-in chatgpt.com/settings/usage (Work
profile) for Codex; for Claude ask Simon to read claude.ai/settings/usage, since Claude in Chrome refuses
the Claude app's Settings pages (2026-12-11).
DON'T click "Use reset", "Add more", buy credits or turn on automatic reload on chatgpt.com, and never
send `account/rateLimitResetCredit/consume`: a free reset is a scarce, one-time allowance and credits
are spend.
DON'T click "Reset for free", "Buy usage credits" or turn on usage credits, in the page or with
`/usage-credits`: a reset is a scarce allowance and buying is spend (`rules/spend-approval.md`).
DON'T switch a session or worker to API billing or another paid route to keep going.

## Soft stop at the threshold

Simon's words, 2026-12-11: "so maybe it monitors and stops before it ends so that workers etc can keep checking".

NUMBER: 95 percent of any limit that holds for the session's model, for every plan, on every machine, to start work and to stop
it (`STOP_PCT`), until that window's reset. The last points pay for saving the work. The weekly window and a "Heads up" pace warning count the same.
**A plan that is ahead of its week starts only what goes first by itself** (`work_queue.py goes_first`): live and high work, a fault on money or access or whatever else was put past the queue
with its reason, and what he ordered. Ahead means that less is left until the stop than an even week would have left, with ten points of room (`machine_allocator.py plan_ahead`), read from the same
meter as the stop, per plan. The rest waits and starts again when the pace fits; the queue says so in one line. No reading holds nothing, and a start by name asks nobody. Source: 31 Dec 2026,
machines with room would have emptied a shared plan days before its reset. TEST: `bin/work_queue.test.py test_a_plan_used_too_fast_holds_normal_work_and_lets_high_work_start`.
DO set a limit he types for a while at once: `quota_resume.py stop-at 98 --words "<what he typed>"`. It holds for the one plan he
means (`--runtime`, `--account`; default the one signed in) and ends when its week resets, or at `--hours`.
Simon's words, 2027-01-01: "go to 100 i already told you".
DO accept an explicitly typed Claude stop above 98 through 100 inclusive only for the exact signed-in account and
organization with extra usage explicitly OFF. Check both when writing the occasion and whenever its threshold is used:
native nonsecret `oauthAccount.hasExtraUsageEnabled` is false, and
`cachedUsageUtilization.utilization.extra_usage` has `is_enabled` false and `user_disabled` true.
The cache's nonempty `accountUuid` must equal `oauthAccount.accountUuid`; its epoch-millisecond `fetchedAtMs`
must be no more than 30 minutes old and not in the future. Missing, malformed, conflicting, stale or different-login
metadata grants no higher stop. Keep the exact native typed-word check, its number and expiry; defaults stay 95,
lower typed limits still hold, and Codex's typed ceiling and credit guard stay 98. No extra usage is enabled by this command.
TEST: `bin/quota_resume.test.py test_claude_can_reach_100_only_with_fresh_exact_extra_usage_off` replays
99.x starting and 100 stopping, OFF/on/unknown/conflicting data, cache identity and age, account/organization mismatch,
different numbers, absent native words, expiry, malformed rows and Codex's unchanged ceiling.
A plan that also carries a service (a bot that runs by itself) comes last for new work, up to the same stop. Ten points before it the
lead gets one line per reset: he can move the bot's login. After a move: `subscription_balance.py service "<name>" "<plan>"`.
His words, 2026-12-23: "you can go to 98 usage then it resets at 6am".
An order for an occasion ends with it, after 7 days at most (`OCCASION_S`), and passes to nothing else. One that holds back a merge,
money, access, a message or production stands until he lifts it, and so does an unclear one.
`learning_durability.py sweep` lists every order that stands on a machine.
The hooks enforce it, so no session polls the meter:
- A fresh meter below the threshold takes no background work. When a check is due after a tool result, a bounded worker prepares one notice per session and reset window. The next tool result or prompt delivers it: finish the current atomic step,
  commit and push it, write the return point into the living plan, run
  `python3 ~/.agents/bin/quota_resume.py checkpoint --next "<first action after the reset>"`, end the
  turn. `checkpoint` refuses a dirty tracked tree (no half-written commits) and records session,
  machine, Herdr terminal, branch, head, unpushed count, plan path and reset time.
- PreToolUse denies new heavy work: Agent/Task, `worker_launch.py`, `claude -p`, `codex exec`,
  `hc run`, leased builds. Finishing, committing and pushing stay allowed. Each launch is judged on the
  subscription it spends: a `codex exec`, `review` or `resume` reads the Codex meter, so a full Claude week never blocks a Codex
  read (the fix for a Slack read refused at Claude 95% with Codex at 18%).
- Past its limit Codex draws paid credits by itself ([Codex pricing](https://learn.chatgpt.com/docs/pricing)). An unread Codex meter
  starts nothing on Codex, in the hook and in its launcher, which reads it anew at each start: another machine may have used the same
  login since. From 98% on, a running chat gets every tool call, prompt, compaction and
  continued turn refused (`credit_answer`), but for the one command the stop names: it saves that chat once, unfinished work too. A request already under way still finishes, and a Codex opened past the launcher has no guard:
  no Codex hook can hold back a model request ([Codex hooks](https://learn.chatgpt.com/docs/hooks)).
- An orchestrator sends `PAUSE` with `SendMessage` to any worker that runs outside this config's hooks.
DEFAULT: still check at every task boundary and before a heavy agent or walk; with no status-line
reading, read the meter page every 30 to 60 minutes of agent work.

## Priority triage at a reset

Simon's words, 2026-12-16: "at 6am when the quota resets stop the low priority tasks and focus on the high priority ones
which are actually important".

DO create every priority/reset triage wake with this contract, adapting only its target time and named
priorities. A priority pause reorders existing authorization; it does not cancel work or require a new
resume word. Keep explicit human holds and the quota soft stop separate from a priority pause.

> QUOTA RESET TRIAGE: Read both subscription meters and the open queue. Focus eligible work on the
> highest priority first. Checkpoint any lower-priority task that must yield and record it with
> `machine_allocator.py park --state paused --machine <machine> --worker <address> --agent <claude|codex>
> --priority <priority> --label <task>` plus its existing brief. On each READY/done report and every session wake, run
> `work_queue.py check --apply`. When no higher-priority agent work remains, dispatch the next eligible
> paused task immediately, without asking Simon whether to resume. A higher item waiting only for
> Simon's look or merge word does not keep the lower queue stopped. Retain explicit human holds,
> subscription quota and capacity checks; a quota checkpoint keeps its existing reset timer. Report
> only ready results or a step only Simon can do.

NUMBER: zero priority-paused items omitted from the queue; zero new resume questions for already
authorized work. TEST: `bin/work_queue.test.py PriorityResume` replays a high READY followed by a low
resume, repeated wakes, and quota/capacity/named-human-wait controls. The one-shot wake may disappear
after firing; its paused rows and resume trigger remain in the queue (the fix for triage ending with
“stop” while the lower queue waited for another human word).

## Warn before the stop

DO put the hook's `LOGIN NEAR ITS STOP` line to Simon at once, in one line with its reply words. NUMBER: ten points
before the soft stop, once per login and full window. It names a login of the same profile with more room; on his reply run its
`claude_login.py switch` command. A meter counts for a login by its address and organization (`bin/quota_resume.py`).
TEST: no soft stop of a login comes without this line before it.

### One address, two plans

DO derive Claude login identities from `quota_resume.login_key(folder)`: the native `oauthAccount` email and
organization UUID, with name, type and seat tier for display. Remote checks normalize `claude auth status`
through the same `login_fields` owner. No extra process runs on a status-line update.
DO keep each reading, session and checkpoint with its organization. An idle chat updates its recorded plan;
its read time never refreshes another plan. With no matching number there is no quota stop. A legacy reading
without an organization counts only when it is the sole row for that address. Two such rows count for neither
plan until a sure `/usage` read identifies one. A sure read labels only its own row; the others remain unknown.
DO let a subscription's stated weekly reset identify one row within the existing reset tolerance when either
side omits its organization, including a subscription known only by its billing label. Two rows in tolerance, no matching row, a different address or a
known different organization yield no number. This does not attribute that reading to the signed-in login,
which has no stated reset. A legacy file containing only windows keeps its previous single-reading behavior.
NUMBER: zero stops from another organization's reading. TEST: `bin/quota_resume.test.py`
`test_one_address_two_organizations_never_share_a_meter` covers equal timestamps, reversed rows, idle writes,
96% versus 1%, legacy ambiguity, equal reset epochs and same-address checkpoint moves.

An absent organization field already means unknown, exactly like an empty field; no state migration or rewrite is required.

DO name an optional organization UUID in a subscription's `organization` field. In `identity.local.json`,
`claudeLogins` may list public metadata objects with `account`, `organization`, `organization_name`,
`organization_type` and `seat_tier`; a profile's optional `claudeOrganization` selects an id, name, type or tier.
The address continues to decide work/personal access when an organization is unknown, exactly as before.
A declared organization can only narrow that access. With these fields absent a single login keeps its text.

DO hash Claude room names with the organization when it is known. With none, preserve the existing address-only
hash. Old database rows stay under their original names: they receive no new reading once an organization is
known, become stale after the existing 10-minute reading limit, and their outstanding claims release or expire
under the existing lease. Do not relabel or delete another plan's claims.

## Resume after the reset

Simon's words, 2026-12-11: "be able to pick up gracefully after the reset".

`checkpoint` (and the StopFailure `rate_limit` hook, for a turn that dies on the hard limit anyway;
[hooks § StopFailure](https://code.claude.com/docs/en/hooks)) arms ONE timer per machine at the
earliest pending reset plus 2 minutes:
- macOS: a one-shot LaunchAgent `com.agents.quota-resume` (calendar time plus RunAtLoad, so a sleep
  or power-off is caught at wake or login). It removes itself after the last resume. It runs
  `resume --fanout`, which also runs `resume` on every connected Herdr machine.
- Linux: a systemd user timer in a file with `Persistent=true`, so a reboot keeps it and a reset missed while the box was
  off runs at boot. It goes with the last resume; user linger keeps it running logged out.
A lead that is idle when its login reaches the stop has no tool call or prompt to save itself at, so `save-leads` saves it.
One whose terminal is closed after that stays closed, unless the machine restarted in between.
`resume` takes a lock and resumes each due checkpoint exactly once: skipped when Claude Code's own
in-session auto-continue already took it (transcript written after the reset;
[wait for a usage limit to reset](https://code.claude.com/docs/en/interactive-mode.md)), `hc send
--if idle` to a live terminal, else a new Herdr terminal running the launcher with `--resume`. A
window still full (the session reset, the weekly did not) moves the checkpoint to that reset.
Child environments drop every API-key variable. The resume prompt makes the session re-read its
checkpoint, plan and `obligations.py status` and re-check PR heads and CI with `gh` before continuing.
Codex workers resume with `codex-launch.py resume <id>`.
DO hand back after a resume with one line per machine: the SessionStart hook shows the last
`resume` report once; `quota_resume.py report` reprints it.
TEST: every long run's sessions show a reading or a meter read; no agent launches at the threshold;
each checkpoint resumes once (`bin/quota_resume.test.py`); no click on a reset or credits control.

## What stays manual

Nothing runs hourly: a session stopped by a crash or a network error is no longer resumed hourly,
and the hourly watchdog removed on 2026-11-24 stays gone. The only waker is the one-shot timer a
checkpoint or a rate-limit stop arms. Before leaving a weekend run, Simon needs no step: the
timers arm themselves. A permission prompt inside a resumed task still waits for a person.
