#!/usr/bin/env python3
"""Offline regression tests for bin/pr-landing-gate.py and the `intent-ledger.sh gate PASS` backstop.

Standard library only. A stub `gh` on PATH serves fixture JSON, so nothing reaches GitHub.
Use --fixture-env-only for the bounded parallel session-root isolation proof.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from outbound_message import markdown_table_count
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCRIPT = HERE / "pr-landing-gate.py"
HOOK = ROOT / "hooks" / "intent-ledger.sh"
spec = importlib.util.spec_from_file_location("pr_landing_gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

FAILS = []
# These are hang deadlines, not product timing assertions. The config suite supplies its load factor
# to child tests through this same variable (as in bin/local-capacity.test.py).
TIME_SCALE = max(1.0, float(os.environ.get("AGENT_TEST_TIME_SCALE") or 1))


def wait_s(seconds):
    return seconds * TIME_SCALE


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def test_an_older_review_names_the_delta_to_the_current_head():
    old, head = 'a'*40, 'b'*40
    lines = [f'{who} reader: {who.lower()} head {old}: SHIP; output: {who.lower()}.md' for who in ('Claude', 'Codex')]
    both = '\n'.join(lines)
    check(bool(gate.check_review(both, head, lambda named: True, True)), 'silent carry of two old review lines passed')
    named = '\n'.join(line+f'; delta: {old}..{head}' for line in lines)
    check(not gate.check_review(named, head, lambda seen: seen == old, True), 'named native-approved review delta was refused')
    check(bool(gate.check_review(named, head, lambda seen: False, True)), 'a named delta bypassed the native carry rule')
    for short in (named.replace(f'head {old}', f'head {old[:7]}'), named.replace(f'delta: {old}', f'delta: {old[:7]}')):
        check(not gate.check_review(short, head, lambda seen: old.startswith(seen), True), 'the short form of the same commit was refused')
    for bad in (named.replace('..'+head, '..'+'c'*40), named.replace('; delta: '+old, '; delta: '+'c'*40),
                lines[0]+'\n'+lines[1]+f'; delta: {old}..{head}'):
        check(bool(gate.check_review(bad, head, lambda seen: True, True)), 'wrong or missing reader delta passed')
    check(not gate.check_review(both.replace(old, head), head, lambda seen: False, True), 'a current-head review now needs a delta')
    current = both.replace(old, head)
    earlier = f'Claude reader: first-round head {old}: SHIP; output: first.md'
    for text in (earlier+'\n'+current, current+'\n'+earlier):
        check(not gate.check_review(text, head, lambda seen: True, True), 'a finished earlier round blocked two current reviews')
    said = ' '.join(map(str, gate.check_review(both, head, lambda seen: True, True)))
    check(f'delta: {old}..{head}' in said, 'the refusal does not say what to write')
    check(bool(gate.check_review(lines[0].replace('SHIP', 'FIX')+'\n'+named.replace('reader: claude', 'reader: other'),
                                 head, lambda seen: True, True)), 'another reader delta cleared an open finding')


test_an_older_review_names_the_delta_to_the_current_head()


# Renderer controls use the actual gate: blank-line style alone is never a PR failure.
TABLE_BODY = 'Intro\n| A | B |\n|---|---|\n| 1 | 2 |\nCounts: fine'
check('Markdown tables' in {r.split(':')[0] for r in gate.check_body(TABLE_BODY, '<p>not rendered</p>', 0)},
      'missing rendered PR table was accepted')
check(not gate.rendered_table_problems(TABLE_BODY, '<p>Intro</p><table><tr><td>1</td><td>2</td></tr></table><p>Counts: fine</p>'),
      'a GitHub-rendered table was rejected for adjacent prose')
# A section that records its own failure never passes, and no agent leaves it open; what prose tells of a failure is no verdict.
OWN_HEAD, OWN_OLD = "ab12cd3" + "0" * 33, "9f8e7d6" + "1" * 33


def own_rows(body, **more):
    rows = gate.check_body(body, '<table></table>' * markdown_table_count(body), 0, head=OWN_HEAD, **more)
    return [r.split(":")[0] for r in rows if isinstance(r, gate.Seen)]


OWN_SECTIONS = {
    "Prod data": "## Prod data\n\n| Cohort | Count | Result |\n|---|---|---|\n| members | 12 | {} |\n\nVerdict: PASS\n",
    "Value safety": "## Value safety\n\nHappy path: PASS, walked\nWrong recipient: {}\n",
    "Deploy safety": "## Deploy safety\n\nMerge-train: {}\nRollback: revert the commit\n",
    "Regression check": "## Regression check\n\n| File | Base-vs-head evidence | Verdict |\n|---|---|---|\n| a.py | same tests | {} |\n",
    "Parity": "## Parity\n\n| State | Source | Port | Test | Verdict |\n|---|---|---|---|---|\n| empty | a:1 | b:1 | {} | MATCH |\n",
    "Price match": "## Test matrix\n\n### Price match\n\n| Cohort | Displayed | Submitted | Provider line item | Verdict |\n|---|---|---|---|---|\n| new | 10 | 10 | 10 | {} |\n",
    "Security": "## Review\n\nSecurity: {}\n",
}
for own_row, own_text in OWN_SECTIONS.items():
    for own_bad in ("FAIL", "**BLOCKED**, no access to the box", "not verified"):
        check(own_rows(own_text.format(own_bad)).count(own_row) == 1, f"{own_row} passed with its own verdict {own_bad}")
    check(own_row not in own_rows(own_text.format("PASS")), f"{own_row} refused a PASS")
    check(own_row not in own_rows(own_text.format("FAIL before the fix, PASS after")), f"{own_row} refused a repaired failure")
check(own_rows("## Prod data\n\nThe read of 12 rows ended in a FAIL for two of them.\n") == ["Prod data"], "a FAIL as the only verdict of Prod data passed")
check(own_rows("## Prod data\n\nRead-only: 9 of 12 PASS. Verdict: FAIL, 3 members lose access\n") == ["Prod data"], "a verdict behind another sentence was not read")
check(own_rows("## Prod data\n\n| Check | Result |\n|---|---|\n| rows | 3 FAILED, the other 9 PASS |\n") == ["Prod data"], "a PASS of the others closed a failure")
OWN_CLEAN = {
    "a count of none": "Verdict: PASS, 0 failures and 0 FAILED in 40 rows",
    "prose on failures": "Errors: a failed read keeps the last plan\nVerdict: PASS. A failed ask goes straight on.",
    "a cell that tells of a failure": "| Cohort | Result |\n|---|---|\n| provider errors | Failed reads keep the last plan |\n\nVerdict: PASS",
    "a log in a code block": "Verdict: PASS\n\n```\nVerdict: FAIL\nFAIL src/a.test.ts\n```",
    "a quoted log": "Verdict: PASS\n\n> Verdict: FAIL",
    "a Pass/Fail heading": "| Check | Pass/Fail |\n|---|---|\n| rows | PASS |",
    "a status counted as data": "| Status | Count |\n|---|---|\n| FAILED | 12 |\n| DONE | 900 |\n\nVerdict: PASS",
    "columns that count": "| Check | PASS | FAIL |\n|---|---|---|\n| rows | 9 | 0 |",
    "red on base": "| Case | Base | Head |\n|---|---|---|\n| lost reply | FAIL | PASS |",
    "a mutant": "| Case | Result | Fails without the change |\n|---|---|---|\n| lost reply | PASS | FAILED on base |",
    "a list of what was not covered": "Verdict: PASS\nNot covered: BLOCKED cards, none in the data",
    "a label that names blocked steps": "Blocked steps: PASS, no step is added",
    "an arrow": "Verdict: FAIL -> PASS",
    "a later row on this head": f"| Read | Result |\n|---|---|\n| members | FAIL |\n\nThe members read, repaired: PASS on head {OWN_HEAD[:9]}",
    "a later verdict on this head": "Verdict: FAIL, two rows\n\nVerdict: PASS on this head, read again after the fix",
}
for own_name, own_text in OWN_CLEAN.items():
    for own_heading in ("Prod data", "Regression check"):
        check(own_heading not in own_rows(f"## {own_heading}\n\n{own_text}\n"), f"{own_heading} refused {own_name}")
for own_name, own_text in {"a later PASS on another commit": f"Verdict: FAIL\n\nVerdict: PASS on {OWN_OLD[:9]}, read again", "a later PASS that names no commit": "Verdict: FAIL\n\nVerdict: PASS",
                           "a repair on another commit": f"Verdict: FAIL before the fix, PASS on {OWN_OLD[:9]}", "a PASS before the failure": "Verdict: PASS on this head\n\nVerdict: FAIL",
                           "a failure after the repair": "Verdict: FAIL before the fix, PASS after, FAIL on the last read",
                           "a PASS for somebody else": "Verdict: FAIL for guests, PASS for members", "a PASS still to come": "Verdict: FAIL, fixed later, would PASS", "one repair for two failures": "Members: FAIL\nGuests: FAIL\nRepaired and read again: PASS on this head"}.items():
    check("Prod data" in own_rows(f"## Prod data\n\n{own_text}\n"), f"{own_name} closed a failure")
# The last verdict of a row or line counts, not every word in it.
OWN_ENDS = {
    "FAIL": ("Rollback: UNTESTED", "Merge train: PASS, but rollback FAILED", "Happy path: broken, double charge", "Happy path: does not work", "Happy path: PASS on iOS, FAIL on Android",
             "Wrong recipient: PARTIAL, not checked", "3 of 40 accounts FAIL the new rule.", "The replay did not pass: 3 accounts lose access", "Failed: 3 of 40",
             "| Cohort | Result |\n|---|---|\n| old | \u274c |", "| Cohort | Result |\n|---|---|\n| old | KO, 3 FAIL of 40 |", "| Cohort | Count | Notes |\n|---|---|---|\n| old | 3 | FAIL: loses access |",
             "| State | iOS | Android |\n|---|---|---|\n| empty | FAIL | PASS |", "| Case | Verdict | Notes |\n|---|---|---|\n| old | PASS | FAIL: loses access |",
             "| State | Verdict |\n|---|---|\n| empty | MATCH, FAIL on Android |", "| Check | Status |\n|---|---|\n| replay | failed |", "Wrong recipient: BLOCKED, no second account"),
    "PASS": ("FAIL: 0 of 40 accounts", "Failed: 0", "Failed: none", "Unverified: none", "Failure re-enacted: FAIL without the change, PASS with it",
             "Failure re-enacted: FAILED charge is refunded once, PASS", "Failure re-enacted: Failed. The card is declined and the person is told; PASS",
             "Wrong recipient: blocked, a stranger gets 403. PASS", "Wrong recipient: BLOCKED with 403, PASS", "Wrong recipient: BLOCKED (403) for a stranger",
             "| Case | Outcome | Verdict |\n|---|---|---|\n| card declined | FAILED (expected) | PASS |", "| Case | Status in the shop | Verdict |\n|---|---|---|\n| card declined | failed | PASS |",
             "| Payment | Status |\n|---|---|\n| one | failed |\n\nVerdict: PASS, failed payments stay failed", "| Abuse | Result | Verdict |\n|---|---|---|\n| another reads it | BLOCKED by the rule | PASS |"),
}
for own_end, own_texts in OWN_ENDS.items():
    for own_text in own_texts:
        for own_heading in ("Value safety", "Prod data"):
            check((own_heading in own_rows(f"## {own_heading}\n\n{own_text}\n")) == (own_end == "FAIL"), f"{own_heading} did not read {own_end} from {own_text!r}")
for own_text, own_held in (("| Abuse | Result |\n|---|---|\n| another reads it | Blocked |", False), ("Wrong recipient: blocked for a stranger", False), ("Wrong recipient: Blocked, no test account", True)):
    check(("Value safety" in own_rows(f"## Value safety\n\n{own_text}\n")) == own_held, f"Value safety misread {own_text!r}")
check(own_rows("## Review\n\nSecurity reader: verdict FIX\n") == ["Security"], "a security reader's FIX passed")
check([gate.failing_rows(f"| File | Evidence | Verdict |\n|---|---|---|\n| a.py | {own_a} | {own_b} |") for own_a, own_b in (("FAILED (expected)", "PASS"), ("the first run ended in FAIL", "PASS"), ("same", "FAIL"), ("REGRESSED on x", ""))]
      == [[], [], [" a.py "], [" a.py "]], "a row of the Regression check is not read by its verdict")
check(own_rows(f"## Prod data\n\nVerdict: FAIL before the fix, PASS on {OWN_OLD[:9]}\n", carry=lambda named: True) == [], "a carried head did not close a failure")
check([r for r in gate.check_installed_builds("Old build 1.4.1 against the new backend: BLOCKED, no phone", False, ()) if isinstance(r, gate.Seen)], "a blocked old build is no seen failure")
# Seen to fail, or only not proven: his own merge order goes past the second (bin/merge_record.py trouble), an agent past neither.
check([type(r).__name__ for r in gate.check_installed_builds("Old build 1.4.1 against the new backend: BLOCKED, no phone", False, ()) if isinstance(r, gate.Seen)] == ["Unproven"],
      "an old build nobody walked reads as one that failed")
for own_said in ("BLOCKED", "NOT VERIFIED", "FAIL", "BLOCKED: the refund test failed", "3 members charged twice | BLOCKED", "FAIL |\n| refund | 1 | PASS on ab12cd3 | BLOCKED"):
    own_got = [type(r).__name__ for r in gate.check_own_verdicts({"Prod data": f"| Cohort | Count | Result |\n|---|---|---|\n| members | 12 | {own_said} |\n"}, "", [], OWN_HEAD)]
    check(own_got == ["Seen"], f"Prod data {own_said!r} is {own_got}")
for own_said, own_kind in ((", not walked.", "Unproven"), (", the walk on a Mac is queued and has not run.", "Unproven"), (", the walk on the Mac is not finished", "Unproven"), ("", "Unproven"),
                           (", the old app crashes at checkout", "Seen"), (", not walked: it crashed at checkout", "Seen"), (", no phone, and the refund fails", "Seen")):
    own_got = [type(r).__name__ for r in gate.check_installed_builds(f"Old build 1.4.1 against the new backend: BLOCKED{own_said}", False, ()) if isinstance(r, gate.Seen)]
    check(own_got == [own_kind], f"an old build BLOCKED{own_said!r} is {own_got}, not {own_kind}")
own_deploy = "Old build 1.4.1 against the new backend: BLOCKED, no phone\n"
own_blocked = [gate.Unproven("Deploy safety: an installed build was not walked (BLOCKED, no phone)")]
check(gate.check_own_verdicts({"Deploy safety": own_deploy}, "", own_blocked, OWN_HEAD) == [], "one old build nobody walked opens two rows")
check([type(r).__name__ for r in gate.check_own_verdicts({"Deploy safety": own_deploy + "\n| Step | Result |\n|---|---|\n| rollback of the migration | FAIL |\n"}, "", own_blocked, OWN_HEAD)] == ["Seen"],
      "an old build nobody walked hides the FAIL beside it")
# What stands beside it reads as it would without the line of the old build: the same rows, whatever its words.
for own_beside in ("Rollback: revert the commit if errors rise.\n", "Waits for the new build: none\n", "Refund: PASS\n"):
    check(gate.check_own_verdicts({"Deploy safety": own_deploy + own_beside}, "", own_blocked, OWN_HEAD) == [], f"{own_beside!r} holds beside a build nobody walked")
for own_beside in ("Old build 1.5.0 against the new backend: PASS, renewal FAILED\n", "Refund: BLOCKED, wrong total\n", "Migration on a copy: BLOCKED\n",
                   "Migration on a copy: BLOCKED, 3 rows vanished\n", "\n| Flow | Result |\n|---|---|\n| sign-in | BLOCKED, old members cannot sign in |\n\n",
                   "Renewal: NOT VERIFIED, total 12 instead of 10\n", "Rollback: PARTIAL, 40 of 90 orders restored\n"):
    check(gate.check_own_verdicts({"Deploy safety": own_beside}, "", [], OWN_HEAD) != [], f"{own_beside!r} alone opens no row")
    for own_text in (own_beside + own_deploy, own_deploy + own_beside):
        own_got = [type(r).__name__ for r in gate.check_own_verdicts({"Deploy safety": own_text}, "", own_blocked, OWN_HEAD)]
        check(own_got == ["Seen"], f"an old build nobody walked hides {own_beside!r}: {own_got}")
own_got = gate.check_own_verdicts({"Deploy safety": "| Step | Before | After |\n|---|---|---|\n| a | b | c |\n" + own_deploy.strip() + "\n| Step | Result |\n|---|---|\n| sign-in | FAIL |\n"}, "", own_blocked, OWN_HEAD)
check(len(own_got) == 1, f"two tables run together without the line between them: {own_got}")
own_got = gate.check_own_verdicts({"Deploy safety": "| Step | Result |\n|---|---|\n| a | PASS |\n" + own_deploy.strip() + "\n| sign-in | FAIL |\n"}, "", own_blocked, OWN_HEAD)
check(len(own_got) == 1, f"the line inside one table hides the row below it: {own_got}")
for own_line in ("Rollback FAILED. Old build 1.4.1 against the new backend: BLOCKED, no phone", "| Old build 1.4.1 against the new backend: BLOCKED, no phone | refund FAILED |"):
    check([type(r).__name__ for r in gate.check_installed_builds(own_line, False, ()) if isinstance(r, gate.Seen)] == ["Seen"], f"{own_line!r} reads as a walk nobody did")
check([type(r).__name__ for r in gate.check_installed_builds("Old build 1.4.1 against the new backend: BLOCKED, the walk on refund charged twice was not finished", False, ()) if isinstance(r, gate.Seen)] == ["Seen"],
      "a failure inside the reason reads as a walk nobody did")

OWN_PRICE = "### Price match\n\n| Cohort | Displayed | Submitted | Provider line item | Verdict |\n|---|---|---|---|---|\n| new | 10 | 10 | 10 | {} |\n"
# At these four places one word opens the row, as it always did. The reading of the sentence only says whether it is a seen failure.
FAIL_TEXTS = {
    "str": ("FAIL: 403 for the owner", "FAIL 403 for the owner", "FAILED with a declined card, PASS with a good card", "FAIL with a real card. Typecheck PASS",
            "FAIL, rerun PASS on a simulator", "FAIL on base and head", "would FAIL for guests", "should FAIL when the card is declined, PASS", "FAILED without the flag",
            "FAIL as expected, PASS", "FAIL on the old build, PASS on the new", "FAIL without a coupon", "cannot FAIL", "no FAIL, one timeout", "0 FAIL",
            "FAIL: 0 of 40 accounts", "FAILED-over once, PASS", "FAIL then PASS after the fix", "FAIL -> PASS", "FAIL on main too", "PASS, never FAILED"),
    "Seen": ("FAIL", "PASS on iOS, FAIL on Android", "FAIL for guests, PASS for members",
             "2 of 5 FAIL, 3 PASS on iOS", "FAILED for 3 of 9 accounts, PASS for the rest", "PASS, but the refund FAILS"),
    None: ("PASS", "a failed read keeps the last plan, PASS", "PASS 3/3"),
}
FAIL_PLACES = {
    "Regression check: a row records FAIL": (re.compile(r"\b(?:FAIL|REGRESSED)\b"), lambda said: gate.check_regression(
        f"| File | Base-vs-head evidence | Verdict |\n|---|---|---|\n| a.py | same | {said} |\n", ["a.py"], False, OWN_HEAD)),
    "Value safety: a line records a FAIL": (re.compile(r"\bFAIL(?:ED|S)?\b"), lambda said: gate.check_value_safety(f"Happy path: PASS\nWrong recipient: {said}\n", True, OWN_HEAD)),
    "Price match: a row records a FAIL": (re.compile(r"\bFAIL"), lambda said: gate.check_price_match(OWN_PRICE.format(said), OWN_HEAD)),
    "Test matrix: the Real-environment walk records a FAIL": (re.compile(r"\bFAIL"), lambda said: gate.check_body(
        f"## Test matrix\n\nTier: Standard\n\nReal-environment walk: {said}\n", "", 0, head=OWN_HEAD)),
}
for fail_place, (fail_word, fail_read) in FAIL_PLACES.items():
    for fail_kind, fail_texts in FAIL_TEXTS.items():
        for fail_text in fail_texts:
            fail_got = [type(r).__name__ for r in fail_read(fail_text) if r == fail_place]
            check(bool(fail_got) >= bool(fail_word.search(fail_text)), f"{fail_place}: passed {fail_text!r}")
            check(fail_got in ([], [fail_kind]), f"{fail_place}: {fail_text!r} is {fail_got}, not {fail_kind}")
check([type(r).__name__ for r in gate.check_regression("| File | Base | Verdict |\n|---|---|---|\n| a.py | FAIL | PASS |\n", ["a.py"], False) if "records FAIL" in r] == ["str"],
      "a FAIL in a base column is no open row")

# Existing fixtures below model HTML only for media/image rows. Supply their successfully rendered
# table tags; the negative renderer controls above intentionally use the original gate unchanged.
check_body_with_real_html = gate.check_body
def fixture_body(body, body_html, *args, **kwargs):
    kwargs.setdefault('sensitive', False)  # Existing fixtures model pre-publication PRs.
    from outbound_message import markdown_table_count
    rows=check_body_with_real_html(body, body_html + '<table></table>' * markdown_table_count(body), *args, **kwargs)
    return rows if kwargs['sensitive'] else gate.result_rollout(rows,'2000-01-01T00:00:00Z',1700000000,1700000000,1700000000)[0]
gate.check_body = fixture_body


def hook_fixture_env(base, session_id):
    """One standalone hook invocation owns its session memo and direct-task context."""
    env = {**os.environ, "PATH": f"{base / 'bin'}:{os.environ['PATH']}",
           "GH_STUB": str(base / "stub"), "HOME": str(base / "home"),
           "AGENT_HOME": str(ROOT), "AGENT_INTENT_LEDGER": "on",
           "CLAUDE_PROJECT_DIR": str(base / "repo"), "CLAUDE_CODE_SESSION_ID": session_id,
           "AGENT_SESSION_ROOT_DIR": str(base / "session-roots")}
    for name in ("AGENT_DELEGATED_WORKER", "AGENT_SESSION_RESUMED"):
        env.pop(name, None)
    env["PYTHONPATH"]=str(base/"stub")+os.pathsep+env.get("PYTHONPATH","")
    return env


def check_parallel_hook_fixture_roots():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from unittest.mock import patch

    with tempfile.TemporaryDirectory(prefix="landing-gate-roots-") as tmp:
        base = Path(tmp)
        shared = base / "inherited-roots"
        fixtures = [base / "first", base / "second"]
        for fixture in fixtures:
            for name in ("bin", "stub", "home", "repo"):
                (fixture / name).mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(fixture / "repo")], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=wait_s(10))

        root_script = ROOT / "bin/session-root.sh"
        for session_id in ("landing-gate-test", "design-gate-test"):
            with patch.dict(os.environ, AGENT_SESSION_ROOT_DIR=str(shared),
                            AGENT_DELEGATED_WORKER="1", AGENT_SESSION_RESUMED="1"):
                environments = [hook_fixture_env(fixture, session_id) for fixture in fixtures]
            check(all(not env.get("AGENT_DELEGATED_WORKER") and not env.get("AGENT_SESSION_RESUMED")
                      for env in environments), "Hook fixtures inherited worker or resume context")
            # Control: the old inherited override redirects a second repo to the first valid memo.
            control = dict(environments[0], AGENT_SESSION_ROOT_DIR=str(shared))
            first = subprocess.run(["bash", str(root_script), session_id, str(fixtures[0] / "repo")],
                                   env=control, capture_output=True, text=True, timeout=wait_s(10))
            redirected = subprocess.run(["bash", str(root_script), session_id, str(fixtures[1] / "repo")],
                                        env=dict(control, CLAUDE_PROJECT_DIR=str(fixtures[1] / "repo")),
                                        capture_output=True, text=True, timeout=wait_s(10))
            check(first.returncode == redirected.returncode == 0 and redirected.stdout == first.stdout,
                  "Shared-root control did not reproduce cross-invocation redirection")
            before = (shared / session_id).read_bytes()
            barrier = Barrier(2)

            def resolve(pair):
                fixture, env = pair
                barrier.wait(timeout=wait_s(10))
                return subprocess.run(["bash", str(root_script), session_id, str(fixture / "repo")],
                                      env=env, capture_output=True, text=True, timeout=wait_s(10))

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(resolve, zip(fixtures, environments)))
            for fixture, result in zip(fixtures, results):
                check(result.returncode == 0 and result.stdout.strip() == str((fixture / "repo").resolve()),
                      f"Concurrent {session_id} fixture resolved another invocation: {result.stdout!r} {result.stderr!r}")
            check((shared / session_id).read_bytes() == before,
                  "Isolated hook fixtures changed the inherited session-root memo")


PASSING = """## TLDR

| Change (biggest impact first) | Before | After | Why |
|---|---|---|---|
| 1. Paid-plan searches | 50 a week | **200 a month** | Members ran out mid-week |
| 2. Free plan | 5 a week | unchanged | Out of scope |

**Do:** merge. The migration applies itself; no current member is refused.

## 🚀 Deploy TLDR

1. Merge. The pipeline applies the migration first.
2. Smoke: open Settings as a paid test account and read "200 searches a month".

## User journey

1. A paid member opens Settings and reads the new monthly limit.

## System journey

1. The status read returns the limit and its period.

## Reuse

| Component | Upstream | Source | Verdict |
|---|---|---|---|
| Monthly quota window | Postgres date_trunc | https://www.postgresql.org/docs/current/functions-datetime.html | reuse |

## Review (head abc1234)

Claude reader: c head abc1234: SHIP; output: /tmp/c.txt
OpenAI reader: o head abc1234: SHIP; output: /tmp/o.txt

## Verification

| Leg | Result |
|---|---|
| Test matrix | 9 COVERED, 0 GAP, 1 NEEDS-DRIVING, 1 SKIPPED |

## Test matrix

Tier: deep (a member's search limit and its billing plan).

**9 COVERED · 0 GAP · 1 NEEDS-DRIVING · 1 SKIPPED**

| # | Feature | Evidence | Fails without the change | Verdict |
|---|---|---|---|---|
| 1 | 201st search refused | db test | base fails; mutant limit 201: FAILED | COVERED |
| 2 | Rendered cards | e2e with a mocked server; owner: test-driver | | NEEDS-DRIVING |

Real-environment walk: PASS, 6 of 6 source rows judged with screenshots and request logs.

## Regression check

| File | Hunks | Existing callers checked | Base-vs-head evidence | Result |
|---|---|---|---|---|
| `src/settings/Limit.tsx` | 2 | Settings, Billing | design-diff 0.0% changed outside the limit row | INTENDED: monthly limit wording |
| `src/auth/Gate.tsx` | 1 | Sign-in, Invite | buttons 0 px from the viewport bottom on base and head | PASS |
| `Gate` newly mounted | - | mirrors `src/invite/Invite.tsx:41` | difference: none | PASS |

No-regression:
- Happy paths: sign-up then search, search.test.ts passes on base and head.
- Paid paths: checkout from the paywall, checkout.test.ts passes on base and head.
- Speed and results: PASS, no awaited step added; 20 replayed searches match base.
- Errors: PASS, no new throw or error screen on a reached path.
- Loading screens: N/A, the diff runs nothing before first paint.
- Blocked steps: PASS, onboarding and pay steps pass onboarding.test.ts on base and head.

## Prod data

**PASS with unknowns** (read-only).

| Cohort | Accounts | Refused on deploy |
|---|---|---|
| Free | 120 | same as today |
| Paid | 80 | 0 |

## Value safety

**Happy path:** checkout, webhook and grant files untouched (list in the matrix); payer suites pass on base and head; a returning payer's walk adds 0 requests and 0 error lines.
**Failure re-enacted:** a member over the old limit searches on web; the walk fails on base and passes on head.
**Wrong recipient:** only the member's own session reads the limit; a second account's token gets a 403 in `limit_test.ts`.
**Incident replay:** 12/12 refused members admitted, 12/12 refused for another account (production rows, live definitions).
**Provider lifecycle:** 11 rows: 10 SAFE, 1 N/A (matrix below).
**Residual risk:** none found; checked shared phone numbers and family plans.

### Provider lifecycle

| Case | Provider doc | Verdict | Evidence |
|---|---|---|---|
| Purchase success, cancel, decline, pending | [doc](https://docs.example.com/lifecycle#0) | SAFE | limit.ts:10 |
| Renewal billing retry and grace | [doc](https://docs.example.com/lifecycle#1) | SAFE | limit.ts:11 |
| Refund, revocation, chargeback | [doc](https://docs.example.com/lifecycle#2) | SAFE | limit.ts:12 |
| Transfer between accounts | [doc](https://docs.example.com/lifecycle#3) | SAFE | limit.ts:13 |
| Trial and intro offer | [doc](https://docs.example.com/lifecycle#4) | SAFE | limit.ts:14 |
| Sandbox and test environment | [doc](https://docs.example.com/lifecycle#5) | SAFE | limit.ts:15 |
| Family sharing | [doc](https://docs.example.com/lifecycle#6) | N/A | the plan has no shared access |
| Restore | [doc](https://docs.example.com/lifecycle#7) | SAFE | limit.ts:17 |
| Outage, rate limit, stale read | [doc](https://docs.example.com/lifecycle#8) | SAFE | limit.ts:18 |
| Concurrent webhooks | [doc](https://docs.example.com/lifecycle#9) | SAFE | limit.ts:19 |
| Plan change | [doc](https://docs.example.com/lifecycle#10) | SAFE | limit.ts:20 |

## Deploy safety

| Merge train (squash onto main) | Result |
|---|---|
| this PR alone | applies; order check passes |

| State | Effect | Rollback |
|---|---|---|
| New db, old functions | wording only | run the rollback file, then revert |

## Screenshots
No mobile surface: test fixture, a desktop-only settings page.
<!-- pr-evidence -->

### Settings
<img src="https://github.com/user-attachments/assets/00000000-0000-0000-0000-000000000000" width="800" alt="Settings">
"""
ATTACH = "https://github.com/user-attachments/assets/11111111-1111-1111-1111-111111111111"
RUNS = ("## Verification runs (head abc1234)\n\n"
        "| Scenario | Kind | Steps | Expected | Observed | Verdict | Time |\n|---|---|---|---|---|---|---|\n"
        "| Phone settings | CHANGED | Open; change plan | New limit | New limit | PASS | 00:03 |\n\n"
        "Playback: PASS; browser Chrome 142; control PASS; currentTime 0 to 1; sha256 0000000000000000000000000000000000000000000000000000000000000000; base abc1234; head abc1234; https://github.com/user-attachments/assets/11111111-1111-1111-1111-111111111111\n\nFindings: none\n"
        "Fixed during review: none\nNot covered: AFFECTED: isolated static fixture only. UNCHANGED: isolated static fixture only.\n"
        "Sources: https://playwright.dev/docs/videos\n\nMobile 390x844 comparison.\n\n" + ATTACH + "\n")
PHONES_OK = "Phones checked: 320x568, 360x640, 375x667, 390x844, 402x874, 430x932 in WebKit and Chromium; 2 states; 96 taps; 0 of 24 rows failing; moved: none"
PASSING = PASSING.replace("## Screenshots\n", RUNS + "\n## Screenshots\n" + PHONES_OK + "\n\n", 1)
HTML = ('<h2>TLDR</h2><video controls src="review.mp4"></video><details open=""><summary>video</summary></details><a href="#"><img '
        'src="https://private-user-images.githubusercontent.com/1/settings.png" width="800" alt="Settings"></a>')


# A Light PR posts its BEFORE/AFTER pair: a second image after the fixture's one, rendered in HTML_PAIR.
AFTER_IMG = ('<img src="https://github.com/user-attachments/assets/11111111-1111-1111-1111-111111111111" '
             'width="800" alt="Settings after">\n')
HTML_PAIR = HTML + '<img src="https://private-user-images.githubusercontent.com/1/after.png" alt="Settings after">'


def paired(body):
    return body.replace('alt="Settings">\n', 'alt="Settings">\n' + AFTER_IMG, 1)


def section(body, heading, replacement):
    """Replace the `## heading` section (up to the next `## `) with replacement text."""
    start = body.index("## " + heading + "\n")
    end = body.find("\n## ", start + 3)
    end = len(body) if end < 0 else end + 1
    return body[:start] + replacement + body[end:]


def rows(missing):
    return {m.split(":", 1)[0] for m in missing}


# The full body passes, and without its phones line it does not.
check("Small phones" in rows(check_body_with_real_html(re.sub(r"(?i)no mobile.*", "", PASSING).replace(PHONES_OK, ""), HTML, 0)), "the gate never asked for the phones line")
check(gate.check_body(PASSING, HTML, 0) == [], f"Passing body failed: {gate.check_body(PASSING, HTML, 0)}")

# The comparison video's section sits directly above ## Screenshots; below it, or another section between, fails.
below = PASSING.replace(RUNS + "\n", "", 1) + "\n" + RUNS
check(rows(gate.check_body(below, HTML, 0)) == {"Verification runs"}, "comparison video below Screenshots passed")
between = PASSING.replace("## Screenshots\n", "## Notes\nnone\n\n## Screenshots\n", 1)
check(rows(gate.check_body(between, HTML, 0)) == {"Verification runs"}, "a section between video and Screenshots passed")

# Only a one-row matrix summary in the Verification table fails on the matrix row, and only there.
summary_only = section(PASSING, "Test matrix", "")
missing = gate.check_body(summary_only, HTML, 0)
check(rows(missing) == {"Test matrix"}, f"One-row matrix summary did not fail on the matrix row alone: {missing}")

# A tier skip line stands in for the matrix, prod-data and deploy-safety legs; the tier must be named.
skip = "Skipped (tier light): style-only change to one table cell\n\n"
light = section(paired(PASSING), "Test matrix", "## Test matrix\n\nTier: light (one table cell's CSS).\n\n" + skip
                + "Real-environment walk: " + skip)
light = section(light, "Prod data", "## Prod data\n\n" + skip)
light = section(light, "Deploy safety", "## Deploy safety\n\n" + skip)
check(gate.check_body(light, HTML_PAIR, 0) == [], f"A light PR with skip lines failed: {gate.check_body(light, HTML_PAIR, 0)}")
# One composed BEFORE|AFTER image (pr-evidence.py shots) is the pair; one plain image is not (2026-12-03: a
# composed pair was counted as one image and failed a Light PR).
single = light.replace(AFTER_IMG, "")
check("Screenshots" in rows(gate.check_body(single, HTML, 0)), "A Light PR with one plain image passed")
composed = single.replace('alt="Settings">', 'alt="Settings before | after">')
check("Screenshots" not in rows(gate.check_body(composed, HTML, 0)),
      f"A Light PR with one composed before|after image failed: {gate.check_body(composed, HTML, 0)}")
bare_skip = light.replace("Skipped (tier light): style-only change to one table cell", "Skipped (tier light): style")
check({"Test matrix", "Prod data"} <= rows(gate.check_body(bare_skip, HTML, 0)),
      "A skip line with no trigger passed")
# Light runs no merge train, so its Deploy safety section is held only to installed-build lines; Standard
# keeps the merge-train and rollback rows.
bare_standard = bare_skip.replace("Tier: light", "Tier: standard").replace("(tier light)", "(tier standard)")
check({"Test matrix", "Prod data", "Deploy safety"} <= rows(gate.check_body(bare_standard, HTML, 0)),
      "A Standard skip line with no trigger passed")
untiered = PASSING.replace("Tier: deep (a member's search limit and its billing plan).\n\n", "")
check(any("no tier named" in m for m in gate.check_body(untiered, HTML, 0)), "A matrix with no tier named passed")

# references/testing-strategy.md § Prove each test fails without the change: Standard and Deep COVERED rows
# name how the test failed with the change removed; a surviving mutant fails; Light is exempt.
no_column = PASSING.replace("| # | Feature | Evidence | Fails without the change | Verdict |\n|---|---|---|---|---|",
                            "| # | Feature | Evidence | Verdict |\n|---|---|---|---|").replace(
    " | base fails; mutant limit 201: FAILED | COVERED |", " | COVERED |").replace(
    " | e2e with a mocked server | | NEEDS-DRIVING |", " | e2e with a mocked server | NEEDS-DRIVING |")
check(any("no 'Fails without the change' column" in m for m in gate.check_body(no_column, HTML, 0)),
      "A deep matrix with no Fails without the change column passed")
standard_no_column = no_column.replace("Tier: deep (a member's search limit and its billing plan).",
                                       "Tier: standard (logic inside the search limit feature).")
check(any("no 'Fails without the change' column" in m for m in gate.check_body(standard_no_column, HTML, 0)),
      "A standard matrix with no Fails without the change column passed")
light_no_column = no_column.replace("Tier: deep (a member's search limit and its billing plan).",
                                    "Tier: light (one admin page button, team-only).")
check(not [m for m in gate.check_body(light_no_column, HTML, 0) if "Fails without" in m],
      "A Light matrix was held to the Fails without the change column")
blank_cell = PASSING.replace("base fails; mutant limit 201: FAILED", "")
check(any("empty 'Fails without the change' cell" in m for m in gate.check_body(blank_cell, HTML, 0)),
      "A COVERED row with an empty Fails without the change cell passed")
survived = PASSING.replace("mutant limit 201: FAILED", "mutant limit 201: PASSED")
check(any("a mutant survived" in m for m in gate.check_body(survived, HTML, 0)), "A surviving mutant passed")
check(any("a mutant survived" in m for m in gate.check_body(PASSING.replace(
          "mutant limit 201: FAILED", "mutant limit 201 survived"), HTML, 0)), "A 'survived' mutant passed")
check(not [m for m in gate.check_body(PASSING.replace("base fails; mutant limit 201: FAILED",
                                                      "n/a: migration order check, no behaviour"), HTML, 0)
           if "Fails without" in m], "An n/a reason in the Fails without the change cell failed")

# The matrix section holds the real-environment walk line: PASS, a reasoned N/A or a skip line, never FAIL.
WALK_LINE = "Real-environment walk: PASS, 6 of 6 source rows judged with screenshots and request logs."
check(any("no Real-environment walk line" in m for m in gate.check_body(PASSING.replace(WALK_LINE, ""), HTML, 0)),
      "A matrix with no walk line passed")
check(any("walk records a FAIL" in m for m in
          gate.check_body(PASSING.replace(WALK_LINE, "Real-environment walk: FAIL, partner page example is stale."), HTML, 0)),
      "A failing walk passed")
walk_na = "Real-environment walk: does not apply, the repo has no runnable local stack."
check(gate.check_body(PASSING.replace(WALK_LINE, walk_na), HTML, 0) == [], "A reasoned walk N/A failed")
check(any("walk has no PASS" in m for m in
          gate.check_body(PASSING.replace(WALK_LINE, "Real-environment walk: N/A"), HTML, 0)),
      "A bare walk N/A passed")

# A deep PR touching native app code or a payment or entitlement path names a real-client walk with PASS,
# or a does-not-apply naming why no user journey changed (testing-strategy.md § Pre-merge end-to-end).
NATIVE_FILES = ("ios/App/Core/PurchaseConfirmation.swift", "ios/AppTests/PurchaseConfirmationTests.swift")
PAYMENT_FILES = ("supabase/functions/revenuecat/index.ts", "supabase/functions/revenuecat/index_test.ts")
sim_walk = ("Real-environment walk: PASS, 7 of 7, on the iOS Simulator, head Debug build with the StoreKit "
            "configuration, against the local stack.")
cannot_run = ("Real-environment walk: does not apply locally, because a grant needs a real production App "
              "Store subscription, which no local stack or sandbox purchase can produce.")
unit_only = "Real-environment walk: PASS, simulator unit tests 44 of 44 in the purchase confirmation suite."
no_journey = ("Real-environment walk: does not apply, the diff changes no user journey: it renames a log "
              "field in the purchase helper.")


PRICE_TABLE = ("\n\n### Price match\n\n| Cohort and arm | Displayed | Submitted | Provider line item | Verdict |\n"
               "| --- | --- | --- | --- | --- |\n"
               "| free, ladder99 | $99.99/yr | 9999 yearly ladder99 | unit_amount 9999, no coupon | PASS |\n"
               "| MeAgain dealt, deal49 | $49.99/yr | 4999 yearly deal49 | unit_amount 4999, coupon none | PASS |\n")


def walk_body(line, price=True):
    return PASSING.replace(WALK_LINE, line) + (PRICE_TABLE if price else "")


def walk_missing(line, changed, body=None):
    return gate.check_body(body or walk_body(line), HTML, 0, changed=changed)


check(any("touches native app code" in m for m in walk_missing(cannot_run, NATIVE_FILES)),
      "A deep native PR whose walk N/A says the purchase cannot run locally passed (the #1350 gap)")
check(walk_missing(sim_walk, NATIVE_FILES) == [], f"A deep native PR with a simulator walk failed: "
      f"{walk_missing(sim_walk, NATIVE_FILES)}")
check(any("rests on unit tests" in m for m in walk_missing(unit_only, NATIVE_FILES)),
      "A deep native PR whose walk line is simulator unit tests passed")
check(any("names no simulator or device walk" in m for m in walk_missing(WALK_LINE, NATIVE_FILES)),
      "A deep native PR whose walk names no simulator or device passed")
check(walk_missing(no_journey, NATIVE_FILES) == [], "A deep native PR whose N/A names no changed journey failed")
check(any("walk has no PASS" in m for m in walk_missing("Real-environment walk: N/A", NATIVE_FILES)),
      "A deep native PR with a bare walk N/A passed")
check(any("walk records a FAIL" in m for m in
          walk_missing("Real-environment walk: FAIL, W2 restore on the iOS Simulator.", NATIVE_FILES)),
      "A deep native PR with a failing simulator walk passed")
check(walk_missing(WALK_LINE, ("ios/AppTests/PurchaseConfirmationTests.swift",)) == [],
      "A deep PR changing only native tests was held to the walk rule")
check(any("touches a payment or entitlement path" in m for m in walk_missing(cannot_run, PAYMENT_FILES)),
      "A deep payment-path PR whose walk N/A gives another reason passed")
check(any("names no simulator, device, browser or local-stack walk" in m
          for m in walk_missing(WALK_LINE, PAYMENT_FILES)),
      "A deep payment-path PR whose walk names no real client passed")
browser_walk = "Real-environment walk: PASS, W1-W3 in the browser against the local stack with Stripe test mode."
check(walk_missing(browser_walk, PAYMENT_FILES) == [], "A deep payment-path PR with a browser walk failed")
check(walk_missing(WALK_LINE, ("supabase/functions/revenuecat/index_test.ts", "docs/billing.md")) == [],
      "A deep PR changing only payment tests and docs was held to the walk rule")
standard = walk_body(cannot_run).replace("Tier: deep (a member's search limit and its billing plan).",
                                         "Tier: standard (one feature's logic past the Light size).")
check(not any("touches" in m for m in walk_missing(None, NATIVE_FILES, standard)),
      "A Standard PR was held to the deep walk rule")
# references/testing-strategy.md § Price match on every payment walk (the fix for a PR #1745 walk that passed while
# the paywall showed $99.99 and the provider charged a $19.99 legacy SKU).
no_price = walk_body(browser_walk, price=False)
check(any("no ### Price match table" in m for m in walk_missing(None, PAYMENT_FILES, no_price)),
      "A deep payment walk with no provider line-item comparison passed")
check(any("no ### Price match table" in m for m in walk_missing(None, NATIVE_FILES, walk_body(sim_walk, price=False))),
      "A deep native purchase walk with no provider line-item comparison passed")
no_item = walk_body(browser_walk).replace("Provider line item", "Notes").replace("unit_amount 9999, no coupon", "ok")
check(any("no provider line item column" in m for m in walk_missing(None, PAYMENT_FILES, no_item)),
      "A Price match table without the provider line item column passed")
mismatch = walk_body(browser_walk).replace("unit_amount 9999, no coupon | PASS", "unit_amount 1999, no coupon | FAIL")
check(any("a row records a FAIL" in m for m in walk_missing(None, PAYMENT_FILES, mismatch)),
      "A Price match row recording the legacy SKU mismatch passed")
price_na = no_price + ("\n\n### Price match\n\nDoes not apply: the diff changes only the refund webhook's log line and "
                       "no price, amount or charge.\n")
check(walk_missing(None, PAYMENT_FILES, price_na) == [], "A reasoned Price match does-not-apply failed")
check(not any("Price match" in m for m in walk_missing(None, ("site/web/app/display/Card.tsx",),
                                                         walk_body(browser_walk, price=False))),
      "A deep PR touching no payment path was held to Price match")
check(gate.walk_trigger(("site/web/app/display/Card.tsx",)) is None, "A 'display' path counted as a payment path")

# A matrix section missing one count label names that label.
no_gap = PASSING.replace("· 0 GAP ", "")
check(any("GAP" in m for m in gate.check_body(no_gap, HTML, 0)), "A matrix with no GAP count passed")
bare = PASSING.replace("1 NEEDS-DRIVING", "NEEDS-DRIVING")
bare = bare.replace("| NEEDS-DRIVING |", "| driving |")
check(any("NEEDS-DRIVING" in m for m in gate.check_body(bare, HTML, 0)),
      "A NEEDS-DRIVING label with no number passed")

# A collapsed <details> fails; one carrying open passes.
collapsed = gate.check_body(PASSING, "<details><summary>Screens</summary></details>" + HTML, 0)
check(rows(collapsed) == {"Visible sections"}, f"A collapsed <details> did not fail alone: {collapsed}")

# Every posted image renders: an alt holding a raw double quote ends the attribute and GitHub shows the
# tag as text, so body_html renders fewer <img> than the body posts (2 of 17 images in one PR body).
quoted = PASSING.replace('alt="Settings">', 'alt="Step "Add your cards" before and after">')
as_text = HTML.split("<a ")[0] + "<p>&lt;img src=&quot;https://github.com/user-attachments/assets/0&quot;</p>"
broken = gate.check_body(quoted, as_text, 0)
check(rows(broken) == {"Images"} and "show as text" in broken[0] and "size-images" in broken[0],
      f"An <img> GitHub showed as text did not fail alone, naming the fix: {broken}")
escaped = PASSING.replace('alt="Settings">', 'alt="Step &quot;Add your cards&quot; before and after">')
check(gate.check_body(escaped, HTML, 0) == [], "An escaped alt that rendered failed")
md_shot = PASSING + "\n![Settings before and after](https://github.com/user-attachments/assets/1)\n"
check(rows(gate.check_body(md_shot, HTML, 0)) == {"Images", "Image widths"}, "A Markdown image missing from body_html passed")
check(rows(gate.check_body(md_shot, HTML + '<img src="x">', 0)) == {"Image widths"},
      "A rendered Markdown image (full width) did not fail only its width")
coded = PASSING + "\n`![x](https://h/x)` and `<img>`\n```\n<img src=\"y\">\n```\n<!-- <img> -->\n![](https://h/video)\n"
check(gate.check_body(coded, HTML, 0) == [], "Code, a comment or the empty-alt video form counted as a posted image")

# A missing TLDR fails on the TLDR row; a TLDR with no Do line or no Before/After table fails too.
no_tldr = PASSING[PASSING.index("## 🚀 Deploy TLDR"):]
check("TLDR" in rows(gate.check_body(no_tldr, HTML, 0)), "A body with no TLDR passed the TLDR row")
check(any("Do:" in m for m in gate.check_body(PASSING.replace("**Do:** merge", "Merge"), HTML, 0)),
      "A TLDR with no **Do:** line passed")
check(any("Before" in m for m in gate.check_body(PASSING.replace("| Before | After | Why |", "| Old | New | Reason |"), HTML, 0)),
      "A TLDR with no Before/After table passed")
check(any("Why" in m for m in gate.check_body(PASSING.replace("| Before | After | Why |", "| Before | After | Notes |"), HTML, 0)),
      "A TLDR table with no Why column passed")

# The Test matrix heading names the PR's current head; a body written for an earlier head fails
# (/sk:ship-pr § Rewrite the body when the PR changes).
HEAD = "abc1234def5678900000000000000000000000000"
stamped = PASSING.replace("## Test matrix\n", "## Test matrix (head abc1234)\n", 1)
check(gate.check_body(stamped, HTML, 0, head=HEAD) == [], "A body naming the current head failed")
check(any("PR head is" in m for m in gate.check_body(stamped, HTML, 0, head="fff" + HEAD[3:])),
      "A body naming an earlier head passed")
check(any("names no head sha" in m for m in gate.check_body(PASSING, HTML, 0, head=HEAD)),
      "A Test matrix heading with no head sha passed when the PR head is known")
check(gate.check_body(PASSING, HTML, 0) == [], "The head check fired with no PR head given")

# Design match (references/workflow-loops.md § Build from a supplied design source): owed when the session
# recorded a board or the body claims a design build; every board row PASS with zero failed, missing, extra
# and unmeasured rows, its report named, each exception's cause one of the seven.
DESIGN = """
## Design match (head abc1234)

| Board | State | Report | Rows | Failed | Missing | Extra | Unmeasured | Excepted | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| 03_daily_steps | week | `.context/design-spec/03_daily_steps-week.report.md` | 41 | 0 | 0 | 0 | 0 | 1 | PASS |

Exceptions:
- steps.avatar: cause: asset: the board's stock photo is not shipped; our placeholder in the same slot.
"""
designed = stamped + DESIGN
check(gate.check_body(designed, HTML, 0, head=HEAD, design_boards=("03_daily_steps",)) == [],
      f"A PASS Design match failed: {gate.check_body(designed, HTML, 0, head=HEAD, design_boards=('03_daily_steps',))}")
check(rows(gate.check_body(stamped, HTML, 0, head=HEAD, design_boards=("03_daily_steps",))) == {"Design match"},
      "A recorded board with no Design match section passed")
claim = stamped.replace("1. A paid member opens Settings", "1. Implements the supplied design boards. A paid member "
                        "opens Settings", 1)
check(rows(gate.check_body(claim, HTML, 0, head=HEAD)) == {"Design match"},
      "A body claiming a design build with no Design match section passed")
check(gate.check_body(stamped, HTML, 0, head=HEAD) == [], "A body with no design claim or board owed a Design match")
for old, new, want in (("| 0 | 1 | PASS |", "| 2 | 1 | PASS |", "non-zero"),
                       ("| 41 | 0 |", "| 41 | 3 |", "non-zero"),
                       ("| 1 | PASS |", "| 1 | FAIL |", "is not PASS"),
                       ("`.context/design-spec/03_daily_steps-week.report.md`", "see notes", "no .report.md"),
                       ("cause: asset:", "cause: close enough:", "not one of"),
                       ("- steps.avatar: cause: asset: the board's stock photo is not shipped; our placeholder in "
                        "the same slot.", "", "excepted row(s)"),
                       ("(head abc1234)", "(head fff1234)", "PR head is")):
    got = gate.check_body(designed.replace(old, new), HTML, 0, head=HEAD, design_boards=("03_daily_steps",))
    check(any(m.startswith("Design match") and want in m for m in got), f"Design match did not fail on {want}: {got}")
got = gate.check_body(designed, HTML, 0, head=HEAD, design_boards=("03_daily_steps", "04_goal_ring"))
check(any("no row for recorded board(s) 04_goal_ring" in m for m in got), f"An unrowed recorded board passed: {got}")
na = stamped + "\n## Design match\n\nDoes not apply: the PR changes the server limit only and draws nothing new.\n"
check(gate.check_body(na.replace("## Design match", "## Design match"), HTML, 0, head=HEAD) == [],
      "A reasoned Design match N/A with no recorded board failed")
check(any("recorded design boards" in m for m in gate.check_body(na, HTML, 0, head=HEAD, design_boards=("03_daily_steps",))),
      "A Design match N/A passed over a recorded board")

# One run names every requirement: a missing heading lists what its section must hold, and the
# independent checks inside a present section all report together (the fix for a PR body that took
# eight rewrites because each run revealed one more hidden requirement).
tldr_only = PASSING[:PASSING.index("## 🚀 Deploy TLDR")]
for line in gate.check_body(tldr_only, HTML, 0):
    if "heading" in line and not line.startswith(("TLDR", "Visible")):
        check("(needs: " in line, f"A missing heading did not list its requirements: {line}")
matrix_need = next((m for m in gate.check_body(tldr_only, HTML, 0) if m.startswith("Test matrix")), "")
check(all(k in matrix_need for k in ("tier", "COVERED", "Real-environment walk")),
      f"The missing Test matrix line did not name the tier, counts and walk: {matrix_need}")
check(set(gate.SECTIONS) - {"Verification runs"} <= set(gate.NEEDS), "A gated section has no NEEDS entry")

# references/code-best-practices.md § Reuse table: required on a standard or deep PR, one parser (the guard).
no_reuse = PASSING.split("## Reuse\n", 1)[0] + "## Test matrix" + PASSING.split("## Reuse\n", 1)[1].split("## Test matrix", 1)[1]
check(any(m.startswith("Reuse: no ## Reuse section") for m in gate.check_body(no_reuse, HTML, 0)),
      "A deep PR with no Reuse table passed")
custom = PASSING.replace("| Postgres date_trunc |", "| hand-written window |").replace("| reuse |\n", "| custom |\n", 1)
check(any("nothing upstream does" in m for m in gate.check_body(custom, HTML, 0)),
      "A custom Reuse row with no 'nothing upstream does' line passed")

# references/tldr-report-formats.md § Part verdicts: checked when posted, so an older body still passes.
PARTS = ("\n## Part verdicts\n\n"
         "| Part | Verdict | Mainstream practice | Regression evidence | Claude judge | OpenAI judge |\n"
         "|---|---|---|---|---|---|\n"
         "| 1. Retry | BUILD: 4% fail once | Backoff with jitter ([AWS](https://aws.amazon.com/x)) "
         "| suites PASS | agrees | agrees |\n")
check(not [m for m in gate.check_body(PASSING, HTML, 0) if m.startswith("Part verdicts")],
      "A body with no Part verdicts section failed the gate")
check(not [m for m in gate.check_body(PASSING + PARTS, HTML, 0) if m.startswith("Part verdicts")],
      "A well-formed Part verdicts section failed the gate")
unlinked = PASSING + PARTS.replace("([AWS](https://aws.amazon.com/x))", "")
check(any("no primary-source link" in m for m in gate.check_body(unlinked, HTML, 0)),
      "A Part verdicts row with no primary-source link passed")
one_judge = PASSING + PARTS.replace(" OpenAI judge |", "").replace(" agrees |\n", "\n")
check(any("judge columns" in m for m in gate.check_body(one_judge, HTML, 0)),
      "A Part verdicts table with one judge column passed")
no_cols = PASSING + PARTS.replace("Mainstream practice", "Approach").replace("Regression evidence", "Tests")
miss = [m for m in gate.check_body(no_cols, HTML, 0) if m.startswith("Part verdicts")]
check(any("Mainstream" in m and "Regression" in m for m in miss),
      f"A Part verdicts header with no Mainstream or Regression column passed: {miss}")
check(any(m.startswith("Part verdicts: no table") for m in
          gate.check_body(PASSING + "\n## Part verdicts\n\nAll parts make sense.\n", HTML, 0)),
      "A Part verdicts section with no table passed")
both = PASSING.replace("**Do:** merge", "Merge").replace("| Before | After | Why |", "| Old | New | Reason |")
tldr_rows = [m for m in gate.check_body(both, HTML, 0) if m.startswith("TLDR")]
check(len(tldr_rows) == 2, f"A TLDR missing both its table and Do line did not report both: {tldr_rows}")
bare_prod = section(PASSING, "Prod data", "## Prod data\n\nChecked the accounts.\n\n")
prod_rows = [m for m in gate.check_body(bare_prod, HTML, 0) if m.startswith("Prod data")]
check(len(prod_rows) == 2, f"Prod data with no verdict and no table did not report both: {prod_rows}")

# Deploy TLDR must follow the TLDR; an emoji or case variant of a heading still matches.
moved = section(PASSING, "🚀 Deploy TLDR", "") + "\n## Deploy TLDR\n\n1. Merge.\n"
check(any("next heading" in m for m in gate.check_body(moved, HTML, 0)), "A Deploy TLDR out of order passed")
check(gate.check_body(PASSING.replace("## Prod data", "## 📊 PROD DATA"), HTML, 0) == [],
      "An emoji or upper-case heading variant did not match")

# A heading inside a code fence is source text, not a section.
fenced = section(PASSING, "User journey", "```\n## User journey\n```\n\n")
check("User journey" in rows(gate.check_body(fenced, HTML, 0)), "A fenced heading counted as a section")

# Prod data and deploy safety accept a named doesn't-apply reason, never a bare one.
na = "## Prod data\n\nDoes not apply: the diff changes only a build script, no stored data or runtime path.\n\n"
check(gate.check_body(section(PASSING, "Prod data", na), HTML, 0) == [], "A reasoned prod-data N/A failed")
check("Prod data" in rows(gate.check_body(section(PASSING, "Prod data", "## Prod data\n\nN/A\n\n"), HTML, 0)),
      "A bare prod-data N/A passed")
safety_na = "## Deploy safety\n\nDoes not apply: no migration, no open PR touches these files, nothing to roll.\n\n"
check(gate.check_body(section(PASSING, "Deploy safety", safety_na), HTML, 0) == [],
      "A reasoned deploy-safety N/A failed")
check("Deploy safety" in rows(gate.check_body(section(PASSING, "Deploy safety", "## Deploy safety\n\nFine.\n\n"),
                                              HTML, 0)), "Deploy safety with no merge train or rollback passed")

# Value safety: required on a deep-tier PR; six labelled lines with evidence, or a reasoned doesn't-apply.
no_value = section(PASSING, "Value safety", "")
check(rows(gate.check_body(no_value, HTML, 0)) == {"Value safety"}, "A deep PR with no Value safety section passed")
standard = no_value.replace("Tier: deep (a member's search limit and its billing plan).",
                            "Tier: standard (logic inside the search limit feature).")
check(gate.check_body(standard, HTML, 0) == [], f"A standard PR with no Value safety section failed: "
      f"{gate.check_body(standard, HTML, 0)}")
for label in gate.VALUE_LABELS:
    cut = "\n".join(ln for ln in PASSING.splitlines() if not ln.startswith("**" + label))
    check(any(label + ":" in m for m in gate.check_body(cut, HTML, 0)), f"Value safety with no {label} line passed")
failed_value = PASSING.replace("a second account's token gets a 403", "a second account's token FAILED to be refused")
check(any("records a FAIL" in m for m in gate.check_body(failed_value, HTML, 0)), "A FAIL value-safety line passed")
uncounted = PASSING.replace("12/12 refused members admitted, 12/12 refused for another account", "all admitted")
check(any("no N/N count" in m for m in gate.check_body(uncounted, HTML, 0)), "An incident replay with no N/N passed")
replay_na = PASSING.replace("**Incident replay:** 12/12 refused members admitted, 12/12 refused for another account",
                            "**Incident replay:** does not apply, the PR fixes no production incident")
check(gate.check_body(replay_na, HTML, 0) == [], "A reasoned incident-replay N/A failed")
# Value safety question 5: the provider lifecycle matrix, one linked, verdicted row per documented category.
matrix_rows = [ln for ln in PASSING.splitlines() if ln.startswith("| ") and "docs.example.com" in ln]
check(len(matrix_rows) == gate.PROVIDER_CASES, "The passing fixture no longer holds a full lifecycle matrix")
short = PASSING.replace(matrix_rows[-1] + "\n", "")
check(any("row(s); every documented" in m for m in gate.check_body(short, HTML, 0)), "A short lifecycle matrix passed")
unlinked_row = PASSING.replace(matrix_rows[0], matrix_rows[0].replace("[doc](https://docs.example.com/lifecycle#0)", "docs"))
check(any("no provider doc link" in m for m in gate.check_body(unlinked_row, HTML, 0)), "A lifecycle row with no doc link passed")
gap_row = PASSING.replace(matrix_rows[2], matrix_rows[2].replace("| SAFE |", "| GAP |"))
check(any("open GAP" in m for m in gate.check_body(gap_row, HTML, 0)), "A lifecycle GAP row passed")
no_verdict = PASSING.replace(matrix_rows[3], matrix_rows[3].replace("| SAFE |", "| checked |"))
check(any("no SAFE, GAP or N/A" in m for m in gate.check_body(no_verdict, HTML, 0)), "A lifecycle row with no verdict passed")
gap_in_case = PASSING.replace(matrix_rows[4], matrix_rows[4].replace("Trial and intro offer", "Trial GAP window"))
check(gate.check_body(gap_in_case, HTML, 0) == [], "A GAP word outside the Verdict column failed the matrix")
no_matrix = PASSING[:PASSING.index("\n### Provider lifecycle")] + PASSING[PASSING.index("\n## Deploy safety"):]
check(any("no ### Provider lifecycle" in m for m in gate.check_body(no_matrix, HTML, 0)), "A missing lifecycle matrix passed")
lifecycle_na = no_matrix.replace("**Provider lifecycle:** 11 rows: 10 SAFE, 1 N/A (matrix below).",
                                 "**Provider lifecycle:** does not apply, no provider-backed paid access in the diff")
check(gate.check_body(lifecycle_na, HTML, 0) == [], "A reasoned provider-lifecycle N/A failed: "
      f"{gate.check_body(lifecycle_na, HTML, 0)}")
value_na = section(PASSING, "Value safety",
                   "## Value safety\n\nDoes not apply: the diff moves no money, credit, entitlement, auth or ownership.\n\n")
check(gate.check_body(value_na, HTML, 0) == [], "A reasoned value-safety N/A failed")
check("Value safety" in rows(gate.check_body(section(PASSING, "Value safety", "## Value safety\n\nN/A\n\n"), HTML, 0)),
      "A bare value-safety N/A passed")

# Screenshots need an image, or a no-visible-surface reason with a Checked outputs clause.
none = ("## Screenshots\n\nNo visible surface: the diff renames an internal helper. Checked outputs: the chat "
        "reply text and the Slack post blocks, base vs head on the run fixture: identical.\n")
check(gate.check_body(section(PASSING, "Screenshots", none), HTML, 0) == [], "A no-surface line with checked outputs failed")
bold = none.replace("Checked outputs:", "**Checked outputs:**")
check(gate.check_body(section(PASSING, "Screenshots", bold), HTML, 0) == [], "A bold Checked outputs label failed")
bare = "## Screenshots\n\nNo eligible frontend surface: the diff changes only server code.\n"
check(any("Checked outputs" in m for m in gate.check_body(section(PASSING, "Screenshots", bare), HTML, 0)),
      "A bare no-eligible-frontend-surface line passed")
na_bare = "## Screenshots\n\nDoes not apply: the change only alters the bot's sweep logic.\n"
check(any("Checked outputs" in m for m in gate.check_body(section(PASSING, "Screenshots", na_bare), HTML, 0)),
      "A does-not-apply Screenshots line with no Checked outputs clause passed")
thin = none.replace("the chat reply text and the Slack post blocks, base vs head on the run fixture: identical.", "none")
check(any("Checked outputs" in m for m in gate.check_body(section(PASSING, "Screenshots", thin), HTML, 0)),
      "A one-word Checked outputs clause passed")
# A route change between existing screens is visible: a new-screen or new-copy test is never the reason.
route = ("## Screenshots\n\nNo visible surface changed: no new screen or copy, the paywall reuses an existing "
         "screen. Checked outputs: the paywall request logs in the unit tests, base vs head: identical.\n")
check(any("existing screen or step" in m for m in gate.check_body(section(PASSING, "Screenshots", route), HTML, 0)),
      "A no-surface reason of 'no new screen or copy' passed")
for phrase in ("No new copy", "reuses the Existing step", "lands on the same screen"):
    variant = route.replace("no new screen or copy, the paywall reuses an existing screen", phrase)
    check(any("existing screen or step" in m for m in gate.check_body(section(PASSING, "Screenshots", variant), HTML, 0)),
          f"A no-surface reason of '{phrase}' passed")
route_runs = PASSING.replace(RUNS, "") + ("\n## Verification runs\n\nNo visible surface: same screen as before. Checked outputs: the "
                        "sign-in screen, base vs head: identical.\n")
check(any("Verification runs" in m and ("existing screen or step" in m or "ONE comparison" in m) for m in gate.check_body(route_runs, HTML, 0)),
      "A Verification runs no-surface reason of 'same screen' passed")
outputs_named = none.replace("the chat reply text", "the same screen's chat reply text")
check(gate.check_body(section(PASSING, "Screenshots", outputs_named), HTML, 0) == [],
      "A Checked outputs clause naming the same screen failed a valid no-surface reason")
check("Screenshots" in rows(gate.check_body(section(PASSING, "Screenshots", "## Screenshots\n\nSee below.\n"),
                                            HTML, 0)), "Screenshots with no image or reason passed")

# ONE comparison video is required for every visible PR, including Light; no duplicate players.
without_runs = section(PASSING.replace("## Verification runs (head abc1234)", "## Verification runs"), "Verification runs", "")
check(rows(gate.check_body(without_runs, HTML, 0)) == {"Verification runs"}, "visible PR without comparison passed")
check(gate.check_body(PASSING, HTML, 0) == [], "complete comparison failed")
for label in ("Findings:", "Fixed during review:", "Not covered:", "Sources:", "Playback: PASS"):
    check(any("Verification runs" in m for m in gate.check_body(PASSING.replace(label, ""), HTML, 0)),
          "comparison missing " + label + " passed")
for old, new in ((ATTACH, ""), ("| PASS | 00:03", "| BLOCKED | 00:03"),
                 ("| Observed |", "| Missing |"), ("| CHANGED |", "| UNCHANGED |"),
                 ("| 00:03 |", "| later |")):
    check(any("Verification runs" in m for m in gate.check_body(PASSING.replace(old, new), HTML, 0)),
          "invalid comparison passed: " + new)
check(any("exactly one" in m for m in gate.check_body(PASSING + "\n" + ATTACH, HTML, 0)), "two comparison players passed")
check(any("Verification runs" in m for m in gate.check_body(without_runs.replace("Tier: deep", "Tier: light"), HTML, 0)),
      "Light visible PR waived comparison")
check(any("Verification runs" in m for m in gate.check_body(PASSING.replace(RUNS, "## Verification runs\nSkipped (tier light)"), HTML, 0)),
      "tier skip waived comparison")
for old, new in (("00:03", "00:99"), ("Findings: none", "Findings: fill from review"),
                 ("control PASS", "control failed"), ("AFFECTED: isolated static fixture only", "AFFECTED")):
    check(any("Verification runs" in m for m in gate.check_body(PASSING.replace(old, new), HTML, 0)),
          "incomplete comparison evidence passed: " + new)
check(any("Verification runs" in m for m in gate.check_body(PASSING.replace("\n" + ATTACH + "\n", "\n![](" + ATTACH + ")\n"), HTML, 0)),
      "a Markdown image was counted as a verified player")
pointer = section(PASSING, "Screenshots", "## Screenshots\nComparison video: see Verification runs\n")
check(not any("Screenshots" in m for m in gate.check_body(pointer, HTML, 0)), "standard comparison pointer failed")
check(any("BEFORE/AFTER pair" in m for m in gate.check_body(pointer.replace("Tier: deep", "Tier: light"), HTML, 0)),
      "Light comparison pointer waived the required pair")
# no visible output still requires an honest checked-output reason, never a video.
nonvisual = section(without_runs, "Screenshots", "## Screenshots\nNo visible surface: internal validation only, no comparison video needed. Checked outputs: reply cards unchanged.\n")
check(not any("Verification runs" in m for m in gate.check_body(nonvisual, HTML, 0)), "nonvisual PR owed comparison")
ordered = PASSING.replace("| Settings | CHANGED", "| Settings | CHANGED")
extra = "| Other | AFFECTED | Open | Same | Same | PASS | 00:05 |\n| Happy path | UNCHANGED | Open | Same | Same | PASS | 00:08 |\n"
ordered = ordered.replace("| 00:03 |\n", "| 00:03 |\n" + extra)
check(not any("Verification runs" in m for m in gate.check_body(ordered, HTML, 0)), "ordered scenarios failed")
check(any("order scenarios" in m for m in gate.check_body(ordered.replace("| AFFECTED |", "| UNCHANGED |").replace("| Happy path | UNCHANGED |", "| Happy path | AFFECTED |"), HTML, 0)),
      "unordered comparison passed")

# A lock-in PR (a shipped switch removed) has no changed surface: a reasoned "Not covered: CHANGED: <why>"
# excuses the missing CHANGED row; a missing or bare exclusion still blocks.
lockin = PASSING.replace("| Phone settings | CHANGED |", "| Phone settings | AFFECTED |")
lockin_ok = lockin.replace("Not covered: AFFECTED: isolated static fixture only.",
                           "Not covered: CHANGED: lock-in removes the switch, no screen changes.")
check(not any("Verification runs" in m for m in gate.check_body(lockin_ok, HTML, 0)),
      f"lock-in with a reasoned CHANGED exclusion failed: {gate.check_body(lockin_ok, HTML, 0)}")
check(any("CHANGED needs a scenario row" in m for m in gate.check_body(lockin, HTML, 0)),
      "no CHANGED row and no CHANGED exclusion passed")
lockin_bare = lockin_ok.replace("CHANGED: lock-in removes the switch, no screen changes.", "CHANGED")
check(any("CHANGED needs a scenario row" in m for m in gate.check_body(lockin_bare, HTML, 0)),
      "a bare Not covered: CHANGED with no reason passed")

# The No-regression block every PR carries under Regression check (references/testing-strategy.md).
NOREG = PASSING[PASSING.index("No-regression:"):PASSING.index("\n## Prod data")].strip() + "\n"
# Regression check: one row per modified pre-existing file, each PASS or INTENDED, none FAIL.
MODIFIED = ["src/settings/Limit.tsx", "src/auth/Gate.tsx"]
check(gate.check_body(PASSING, HTML, 0, MODIFIED) == [],
      f"A complete regression check failed: {gate.check_body(PASSING, HTML, 0, MODIFIED)}")
no_reg = section(PASSING, "Regression check", "")
check(rows(gate.check_body(no_reg, HTML, 0, MODIFIED)) == {"Regression check"}, "A body with no regression check passed")
unlisted = gate.check_body(PASSING, HTML, 0, MODIFIED + ["src/app/Frame.tsx"])
check(any("no row for 1" in m and "src/app/Frame.tsx" in m for m in unlisted),
      f"A modified pre-existing file with no row passed: {unlisted}")
bare_row = PASSING.replace("buttons 0 px from the viewport bottom on base and head | PASS |",
                           "buttons 0 px from the viewport bottom on base and head | looked fine |")
check(any("no PASS or INTENDED" in m and "src/auth/Gate.tsx" in m for m in gate.check_body(bare_row, HTML, 0, MODIFIED)),
      "A row with no PASS or INTENDED result passed")
failed = PASSING.replace("on base and head | PASS |", "buttons 220 px above the bottom on head | FAIL |")
check(any("records FAIL" in m for m in gate.check_body(failed, HTML, 0, MODIFIED)), "A FAIL regression row passed")
untabled = section(PASSING, "Regression check", "## Regression check\n\nAll good.\n\n")
check(any("no table" in m for m in gate.check_body(untabled, HTML, 0, MODIFIED)), "A regression check with no table passed")
new_only = section(PASSING, "Regression check",
                   "## Regression check\n\nNo pre-existing file modified: the diff only adds a new script and its test.\n\n"
                   + NOREG + "\n")
check(gate.check_body(new_only, HTML, 0, []) == [], "A stated no-pre-existing-file reason failed")
check("Regression check" in rows(gate.check_body(new_only, HTML, 0, MODIFIED)),
      "A no-pre-existing-file claim passed while the PR modifies existing files")

# The table carries the base-vs-head evidence the rule names, for every modified file's row.
two_col = section(PASSING, "Regression check",
                  "## Regression check\n\n| File | Result |\n|---|---|\n"
                  "| `src/settings/Limit.tsx` | INTENDED: monthly limit wording |\n"
                  "| `src/auth/Gate.tsx` | PASS |\n\n" + NOREG + "\n")
check(any("Base-vs-head evidence column" in m for m in gate.check_body(two_col, HTML, 0, MODIFIED)),
      "A regression table with no evidence column passed")
blank = PASSING.replace("| buttons 0 px from the viewport bottom on base and head | PASS |", "|  | PASS |")
check(any("no base-vs-head evidence for" in m and "src/auth/Gate.tsx" in m
          for m in gate.check_body(blank, HTML, 0, MODIFIED)),
      "A modified file's row with an empty evidence cell passed")
dash = PASSING.replace("| buttons 0 px from the viewport bottom on base and head | PASS |", "| - | PASS |")
check(any("no base-vs-head evidence for" in m for m in gate.check_body(dash, HTML, 0, MODIFIED)),
      "A modified file's row with a dash for evidence passed")

# No-regression block: every tier, the six lines, each verdict line PASS, INTENDED or N/A with evidence.
no_block = PASSING.replace(NOREG, "")
check(any("no 'No-regression:' block" in m for m in gate.check_body(no_block, HTML, 0, MODIFIED)),
      "A body with no No-regression block passed")
for label in ("Speed and results", "Errors", "Loading screens", "Blocked steps"):
    gone = PASSING.replace(next(ln for ln in NOREG.splitlines() if ln.startswith("- " + label + ":")) + "\n", "")
    check(any(f"no '{label}:' line" in m for m in gate.check_body(gone, HTML, 0, MODIFIED)),
          f"A No-regression block with no {label} line passed")
no_happy = PASSING.replace("- Happy paths: sign-up then search, search.test.ts passes on base and head.\n", "")
check(any("'Happy paths:'" in m for m in gate.check_body(no_happy, HTML, 0, MODIFIED)),
      "A No-regression block with no Happy paths line passed")
bare_verdict = PASSING.replace("- Errors: PASS, no new throw or error screen on a reached path.", "- Errors: PASS")
check(any("'Errors:' line needs" in m for m in gate.check_body(bare_verdict, HTML, 0, MODIFIED)),
      "An Errors line with a verdict and no evidence passed")
no_verdict = PASSING.replace("- Loading screens: N/A, the diff runs nothing before first paint.",
                             "- Loading screens: not awaited so it cannot be slower")
check(any("'Loading screens:' line needs" in m for m in gate.check_body(no_verdict, HTML, 0, MODIFIED)),
      "A Loading screens line with no PASS, INTENDED or N/A passed")
failed_line = PASSING.replace("- Errors: PASS, no new throw", "- Errors: FAIL, a new throw")
check(any("'Errors:' line needs" in m for m in gate.check_body(failed_line, HTML, 0, MODIFIED)),
      "A FAIL Errors line passed")
intended = PASSING.replace("- Loading screens: N/A, the diff runs nothing before first paint.",
                           "- Loading screens: INTENDED, the splash waits 120 ms more for the plan read Simon asked for.")
check(gate.check_body(intended, HTML, 0, MODIFIED) == [],
      f"An INTENDED Loading screens line with evidence failed: {gate.check_body(intended, HTML, 0, MODIFIED)}")

# Installed native builds (references/git-pr-deploy.md § Deploy safety check 4).
check(gate.reaches_installed_builds(["site/web/app/page.tsx"], ["ios", "site"]),
      "A hosted web file in a repo with an iOS app was not seen as reaching installed builds")
check(not gate.reaches_installed_builds(["ios/App.swift", "site/web/a.test.tsx", "docs/x.md",
                                         ".github/workflows/ci.yml"], ["ios", "site"]),
      "Native, test, doc or CI files alone were seen as reaching installed builds")
check(not gate.reaches_installed_builds(["src/api.ts"], ["src"]), "A repo with no native app was gated")
INSTALLED = """
| Version | Share (30 days) |
|---|---|
| 1.4.9 (115) | 52.6% |

Old build 1.4.9 (115) against the new backend: PASS (runs/old-1.4.9)
Waits for the new build: none
"""
with_installed = PASSING.replace("## Verification runs", INSTALLED + "\n## Verification runs", 1)
check(gate.check_body(with_installed, HTML, 0, (), True) == [],
      f"Installed-build lines failed: {gate.check_body(with_installed, HTML, 0, (), True)}")
bare_installed = gate.check_body(PASSING, HTML, 0, (), True)
check(len([m for m in bare_installed if m.startswith("Deploy safety:")]) == 3,
      f"Missing installed-build lines did not name all three: {bare_installed}")
check(gate.check_body(PASSING, HTML, 0, (), False) == [], "The installed check ran for a PR that reaches no build")
blocked = with_installed.replace("against the new backend: PASS (runs/old-1.4.9)",
                                 "against the new backend: BLOCKED, release commit unknown")
check(any("not walked" in m for m in gate.check_body(blocked, HTML, 0, (), True)),
      "A BLOCKED old-build walk passed the gate")
unreached = with_installed.replace("Old build 1.4.9 (115) against the new backend: PASS (runs/old-1.4.9)",
                                   "Installed builds: not reached, the diff only changes the admin site")
check(gate.check_body(unreached, HTML, 0, (), True) == [], "A reasoned not-reached line failed")

# A code read replaces the old-build walk while no contract old builds call changes (Simon, 17 Nov 2026).
CODE_READ_LINE = ("Installed builds: code read, no new bridge call or server contract change (site/web only); "
                  "batched TestFlight test of all iPhone PRs before release")
code_read = PASSING.replace("## Verification runs", CODE_READ_LINE + "\n\n## Verification runs", 1)
web_only = ["site/web/app/home/page.tsx"]
check(gate.check_body(code_read, HTML, 0, (), True, changed=web_only) == [],
      f"An additive iPhone PR's code-read line failed: {gate.check_body(code_read, HTML, 0, (), True, changed=web_only)}")
for contract in ("site/web/app/app/native/bridge.ts", "db/20261203000000_add_col.sql",
                 "supabase/functions/api-search/index.ts"):
    got = gate.check_body(code_read, HTML, 0, (), True, changed=web_only + [contract])
    check(any("code read does not replace" in m for m in got),
          f"A contract change passed on a code read: {contract} {got}")
check(gate.contract_files(["ios/Acme/Core/HostedBridge.swift", "site/web/bridge.test.ts"]) == [],
      "A native or test file counted as a contract old builds call")
vague = code_read.replace(CODE_READ_LINE, "Installed builds: code read, looks fine")
check(any("installed-version table" in m for m in gate.check_body(vague, HTML, 0, (), True, changed=web_only)),
      "A code-read line naming no contract or batched test passed")

# A Deploy TLDR step never waits on a second approval (references/git-pr-deploy.md § A merge word runs the
# Deploy TLDR); a stated trigger condition and Simon's own keep-it-off pass.
STEP2 = '2. Smoke: open Settings as a paid test account and read "200 searches a month".\n'
for held in ("3. Turn the feature switch on to 50%, only on Simon's word (not part of this merge).\n",
             "3. Turn the feature switch on after a separate approval.\n",
             "3. Turn the switch on only with his yes.\n"):
    got = gate.check_body(PASSING.replace(STEP2, STEP2 + held, 1), HTML, 0)
    check(any(m.startswith("Deploy TLDR: a step waits on a second approval") for m in got),
          f"A Deploy TLDR step held for a second approval passed: {held!r} {got}")
for ok in ("3. Turn the feature switch on to 50%. Check: the switch reads 0. Smoke: it reads 50. Rollback: set 0.\n",
           "3. Turn the new header on once the new app build runs on 50% of active installs.\n",
           "3. Leave the feature switch off (Simon: keep it off).\n"):
    got = gate.check_body(PASSING.replace(STEP2, STEP2 + ok, 1), HTML, 0)
    check(got == [], f"A Deploy TLDR activation step was refused: {ok!r} {got}")

# The app build line (references/git-pr-deploy.md § Deploy safety check 4): every PR in a native-app repo.
APP_LINE = "No app build needed: every changed file is hosted web, loaded on the next page open.\n\n"
with_app = with_installed.replace("1. Merge. The pipeline", APP_LINE + "1. Merge. The pipeline", 1)
check(gate.check_body(with_app, HTML, 0, (), True, native=True) == [],
      f"A native-app PR with its app build line failed: {gate.check_body(with_app, HTML, 0, (), True, native=True)}")
check(gate.ships_native_app(["ios", "site"]) and not gate.ships_native_app(["src", "docs"]),
      "ships_native_app misread the repo's top-level folders")
check(any(m.startswith("Deploy TLDR: no app build line") for m in
          gate.check_body(with_installed, HTML, 0, (), True, native=True)),
      "A native-app PR with no app build line passed")
check(any(m.startswith("Deploy TLDR: no app build line") for m in gate.check_body(PASSING, HTML, 0, native=True)),
      "A native-app PR that reaches no installed build skipped the app build line")
needs = with_app.replace(APP_LINE, "**Needs an app build:** the new header waits for 1.5.0.\n\n")
check(gate.check_body(needs, HTML, 0, (), True, native=True) == [], "A bold 'Needs an app build:' line failed")
bare = with_app.replace(APP_LINE, "No app build needed: yes\n\n")
check(any(m.startswith("Deploy TLDR: no app build line") for m in gate.check_body(bare, HTML, 0, (), True, native=True)),
      "An app build line with no reason passed")
elsewhere = with_installed.replace("## User journey", "## Notes\n\n" + APP_LINE + "## User journey", 1)
check(any(m.startswith("Deploy TLDR: no app build line") for m in
          gate.check_body(elsewhere, HTML, 0, (), True, native=True)),
      "An app build line outside the Deploy TLDR passed")
check(gate.check_body(with_installed, HTML, 0, (), True) == [],
      "The app build line was required in a repo with no native app")

# A Light PR (references/testing-strategy.md § Size the checks to the change): a reasoned not-reached line
# alone passes the installed-build check, and a posted Part verdicts section needs no judge columns.
light = paired(PASSING).replace("Tier: deep (a member's search limit and its billing plan).",
                                "Tier: light (one admin page button, team-only).")
light_unreached = light.replace("## Verification runs",
                                "Installed builds: not reached, only the team admin site changes\n\n## Verification runs", 1)
check(gate.check_body(light_unreached, HTML_PAIR, 0, (), True) == [],
      f"A Light PR's not-reached line alone failed: {gate.check_body(light_unreached, HTML_PAIR, 0, (), True)}")
check(any("installed-version table" in m for m in gate.check_body(
          PASSING.replace("## Verification runs", "Installed builds: not reached, only the team admin site changes\n\n## Verification runs", 1),
          HTML, 0, (), True)),
      "A deep PR's not-reached line passed without its version table")
check(len([m for m in gate.check_body(light, HTML, 0, (), True) if m.startswith("Deploy safety:")]) == 3,
      "A Light PR with no installed-build line at all passed")
check(not [m for m in gate.check_body(light + PARTS.replace(" OpenAI judge |", "").replace(" agrees |\n", "\n"),
                                      HTML, 0) if m.startswith("Part verdicts")],
      "A Light PR's Part verdicts section was held to two judge columns")
check(not [m for m in gate.check_body(light.split("## Reuse\n", 1)[0] + "## Test matrix" + light.split("## Reuse\n", 1)[1].split("## Test matrix", 1)[1],
                                      HTML, 0) if m.startswith("Reuse")],
      "A Light PR was held to the Reuse table")

# A Light PR needs only the rows its tier runs (references/testing-strategy.md § Size the checks to the
# change): no Prod data or Deploy safety heading, no Base-vs-head column, no walk line, and in a native-app
# repo no app build line or installed-build rows while the diff reaches no installed build. The fix for a
# one-rule CSS fix to a separate marketing-site Worker that took two body rewrites to pass.
SITE = "marketing/public/index.html"
LIGHT_MIN = """## TLDR

| Change | Before | After | Why |
|---|---|---|---|
| Hero at 1200 px and wider | The ask box covered the headline | The box sits 34 px under it | The headline was unreadable |

**Do:** merge. It deploys only the marketing-site Worker.

## Deploy TLDR

1. Merge. Smoke: the marketing page at 1440 px shows the box under the headline.

## User journey

1. A visitor on a laptop reads the whole headline, then the ask box.

## System journey

1. One media rule loses its negative margin; the 810 px rule applies.

## Test matrix

Tier: light (one CSS rule on a static marketing page). Skipped (tier light): full matrix, prod data, deploy safety.

| Check | Result |
|---|---|
| landing suite | 4/4 pass |

## Regression check

| File | Result |
|---|---|
| `marketing/public/index.html` | INTENDED: the hero gap at 1200 px and wider |

No-regression:
- Happy paths: sign-up then search, search.test.ts passes on base and head.
- Paid paths: checkout from the paywall, checkout.test.ts passes on base and head.
- Speed and results: PASS, no awaited step added; 20 replayed searches match base.
- Errors: PASS, no new throw or error screen on a reached path.
- Loading screens: N/A, the diff runs nothing before first paint.
- Blocked steps: PASS, onboarding and pay steps pass onboarding.test.ts on base and head.

## Screenshots
No mobile surface: test fixture, a desktop marketing page.
<!-- pr-evidence -->

<img src="https://github.com/user-attachments/assets/22222222-2222-2222-2222-222222222222" width="800" alt="Before, 1440 px">
<img src="https://github.com/user-attachments/assets/33333333-3333-3333-3333-333333333333" width="800" alt="After, 1440 px">
"""
HTML_MIN = '<h2>TLDR</h2><video controls src="review.mp4"></video><img src="a.png" alt="Before, 1440 px"><img src="b.png" alt="After, 1440 px">'
LIGHT_MIN = LIGHT_MIN.replace("## Screenshots\n", RUNS + "\n## Screenshots\n", 1)
light_no_block = LIGHT_MIN.replace(NOREG, "")
check(any("No-regression" in m for m in gate.check_body(light_no_block, HTML_MIN, 0, ["marketing/public/index.html"])),
      "A Light PR with no No-regression block passed")
IGNORE = ("marketing/**",)
ROOTS = ["ios", "site", "marketing"]
check(not gate.reaches_installed_builds([SITE], ROOTS, IGNORE),
      "A file under installedBuilds.pathsIgnore was seen as reaching installed builds")
check(gate.reaches_installed_builds([SITE], ROOTS), "With no pathsIgnore, the marketing Worker file did not count")
check(gate.reaches_installed_builds([SITE, "site/web/app/page.tsx"], ROOTS, IGNORE),
      "pathsIgnore hid a hosted web file outside its globs")
reached = gate.reaches_installed_builds([SITE], ROOTS, IGNORE)
light_min = gate.check_body(LIGHT_MIN, HTML_MIN, 0, (SITE,), reached, native=True, changed=(SITE,))
check(light_min == [], f"A Light marketing-page PR with the minimal sections failed: {light_min}")
# The same body on a diff a shipped build loads still needs the native rows.
web = "site/web/app/page.tsx"
reached_web = gate.check_body(LIGHT_MIN.replace(SITE, web), HTML_MIN, 0, (web,), True, native=True, changed=(web,))
check(any(m.startswith("Deploy TLDR: no app build line") for m in reached_web)
      and any("installed-version table" in m for m in reached_web)
      and any("not reached" in m for m in reached_web),
      f"A Light PR reaching installed builds passed without the native rows: {reached_web}")
unreached_min = LIGHT_MIN.replace(SITE, web).replace(
    "## Verification runs", "## Deploy safety\n\nInstalled builds: not reached, the app never loads this page\n\n## Verification runs")
unreached_min = unreached_min.replace("1. Merge.", "No app build needed: the app never loads this page.\n\n1. Merge.")
check(gate.check_body(unreached_min, HTML_MIN, 0, (web,), True, native=True, changed=(web,)) == [],
      "A Light PR reaching installed builds failed with its app build and not-reached lines: "
      f"{gate.check_body(unreached_min, HTML_MIN, 0, (web,), True, native=True, changed=(web,))}")
# Standard keeps every row on the same body.
standard_min = gate.check_body(LIGHT_MIN.replace("Tier: light", "Tier: standard").replace("(tier light)", "(tier standard)"),
                               HTML_MIN, 0, (SITE,), reached, native=True, changed=(SITE,))
check({"Prod data", "Deploy safety"} <= rows(standard_min)
      and any("Base-vs-head evidence column" in m for m in standard_min)
      and any("no Real-environment walk line" in m for m in standard_min)
      and any(m.startswith("Deploy TLDR: no app build line") for m in standard_min),
      f"A Standard PR with the Light sections passed a row its tier keeps: {standard_min}")
# A Light label on a payment or native-code diff keeps every row: those paths hold a Deep trigger.
pay = "site/web/app/checkout/Pay.tsx"
pay_min = gate.check_body(LIGHT_MIN.replace(SITE, pay), HTML_MIN, 0, (pay,), False, native=True, changed=(pay,))
check({"Prod data", "Deploy safety"} <= rows(pay_min), f"A Light label on a payment path dropped rows: {pay_min}")
# The first named tier decides: a Standard matrix that mentions the light tier is not Light.
mention = LIGHT_MIN.replace("Tier: light (one CSS rule on a static marketing page).",
                            "Tier: standard (past the light tier's size).")
check("Prod data" in rows(gate.check_body(mention, HTML_MIN, 0, (SITE,), reached, native=True, changed=(SITE,))),
      "A Standard matrix mentioning the light tier was read as Light")
# Still checked on Light: the per-file row, its result, a FAIL walk, and the BEFORE/AFTER pair.
check(any("no row for 1" in m for m in gate.check_body(LIGHT_MIN, HTML_MIN, 0, ("marketing/x.css",), reached,
                                                        native=True, changed=(SITE,))),
      "A Light PR with no row for a modified file passed")
check(any("walk records a FAIL" in m for m in gate.check_body(
          LIGHT_MIN.replace("| landing suite", "Real-environment walk: FAIL, box still overlaps.\n\n| landing suite"),
          HTML_MIN, 0, (SITE,), reached, native=True, changed=(SITE,))),
      "A Light PR whose walk line records a FAIL passed")
one = LIGHT_MIN.replace('<img src="https://github.com/user-attachments/assets/22222222-2222-2222-2222-222222222222" width="800" alt="Before, 1440 px">\n', "")
check(any("BEFORE/AFTER pair" in m for m in gate.check_body(one, HTML_MIN, 0, (SITE,), reached, native=True,
                                                            changed=(SITE,))),
      "A Light PR posting one image passed without its pair")

# A Hotfix PR (references/testing-strategy.md § Hotfix tier): one product file, the rows it keeps, and the
# safety rows its diff touches. The fix for a one-line allowlist miss that answered 403 for ~20 minutes.
ACTION = "site/web/app/signup/router.ts"
HOTFIX_FILES = (ACTION, "site/web/app/signup/router.test.ts")
HOTFIX = """## TLDR

| Change | Before | After | Why |
|---|---|---|---|
| Upgrade bar action | Every call answered 403 | It answers 200 | The router allowlist missed it |

**Do:** merge on your word; the Deploy TLDR's smoke reads the live status codes.

## Deploy TLDR

1. Merge. Check: the deploy run for the merge sha succeeds. Smoke: the action's status codes since the deploy hold no 403. Rollback: revert the merge commit.

## User journey

1. A member taps the upgrade bar and reaches the plan screen.

## System journey

1. The router admits the action through its allowlist.

## Test matrix

Tier: hotfix (production answers 403 on one server action; one router file).

**2 COVERED · 0 GAP · 0 NEEDS-DRIVING · 0 SKIPPED**

| # | Feature | Evidence | Fails without the change | Verdict |
|---|---|---|---|---|
| 1 | the action passes the router | router.test.ts | base fails | COVERED |
| 2 | every routed action is allowlisted | router.test.ts | base fails | COVERED |

Root cause: production logs show 412 calls answered 403 since the flip; the router sends them to checkout because the action is missing from its allowlist.
Mainstream practice: an explicit allowlist with a test over every route, per [the framework docs](https://example.com/docs/allowlist).
Judge: OpenAI via Codex, SHIP, head 1234567.

## Regression check

| File | Hunks | Existing callers checked | Base-vs-head evidence | Result |
|---|---|---|---|---|
| `site/web/app/signup/router.ts` | 1 | sign-up, checkout | router suite passes on base and head | PASS |

No-regression:
- Happy paths: sign-up then search, router.test.ts passes on base and head.
- Paid paths: checkout from the paywall, router.test.ts checkout case passes on base and head.
- Speed and results: PASS, the allowlist lookup adds no awaited step.
- Errors: PASS, the 403 is removed and no new throw is added.
- Loading screens: N/A, the router runs after first paint on a tap.
- Blocked steps: PASS, sign-up and checkout steps pass router.test.ts on base and head.

## Screenshots

No visible surface: the change is one allowlist entry. Checked outputs: the action's response status and the router's redirect on base and head.
"""
HOTFIX_HTML = "<h2>TLDR</h2>"
hot = gate.check_body(HOTFIX, HOTFIX_HTML, 0, (ACTION,), False, changed=HOTFIX_FILES)
check(hot == [], f"A Hotfix PR with its rows failed: {hot}")
two = gate.check_body(HOTFIX, HOTFIX_HTML, 0, (ACTION,), False, changed=HOTFIX_FILES + ("site/web/app/a.ts",))
check(any("hotfix tier fits 1 product file" in m for m in two), f"A two-file Hotfix PR passed: {two}")
mig = gate.check_body(HOTFIX, HOTFIX_HTML, 0, (ACTION,), False, changed=("db/20261126_fix.sql",))
check(any("no migration, schema or SQL file" in m for m in mig), f"A Hotfix PR holding a migration passed: {mig}")
for line in ("Root cause:", "Judge:"):
    cut = "\n".join(ln for ln in HOTFIX.splitlines() if not ln.startswith(line)) + "\n"
    check(any(f"'{line}' line" in m for m in gate.check_body(cut, HOTFIX_HTML, 0, (ACTION,), False, changed=HOTFIX_FILES)),
          f"A Hotfix PR with no {line} line passed")
unlinked = HOTFIX.replace("per [the framework docs](https://example.com/docs/allowlist)", "as most teams do it")
check(any("no primary-source link" in m for m in gate.check_body(unlinked, HOTFIX_HTML, 0, (ACTION,), False,
                                                                  changed=HOTFIX_FILES)),
      "A Hotfix Mainstream practice line with no link and no departs passed")
no_paid = HOTFIX.replace("- Paid paths: checkout from the paywall, router.test.ts checkout case passes on base and head.\n", "")
check(any("'Paid paths:'" in m for m in gate.check_body(no_paid, HOTFIX_HTML, 0, (ACTION,), False, changed=HOTFIX_FILES)),
      "A Hotfix PR with no Paid paths line passed")
no_rollback = HOTFIX.replace(" Rollback: revert the merge commit.", "")
check(any("'Rollback:'" in m for m in gate.check_body(no_rollback, HOTFIX_HTML, 0, (ACTION,), False, changed=HOTFIX_FILES)),
      "A Hotfix Deploy TLDR with no Rollback line passed")
no_fail = HOTFIX.replace("| router.test.ts | base fails | COVERED |", "| router.test.ts |  | COVERED |")
check(any("empty 'Fails without the change' cell" in m for m in gate.check_body(no_fail, HOTFIX_HTML, 0, (ACTION,), False,
                                                                                 changed=HOTFIX_FILES)),
      "A Hotfix PR whose reproduction never failed on the base passed")
# The Hotfix label keeps the safety rows a payment or auth file needs; a bare Light label would drop none.
pay_fix = "site/web/app/checkout/pay.ts"
pay_hot = gate.check_body(HOTFIX.replace(ACTION, pay_fix), HOTFIX_HTML, 0, (pay_fix,), False, changed=(pay_fix,))
check("Value safety" in rows(pay_hot) and any("Real-environment walk" in m for m in pay_hot)
      and not {"Prod data", "Deploy safety", "Part verdicts"} & rows(pay_hot),
      f"A Hotfix on a payment path did not keep exactly its safety rows: {pay_hot}")
auth_fix = "site/web/lib/auth-session.ts"
auth_hot = gate.check_body(HOTFIX.replace(ACTION, auth_fix), HOTFIX_HTML, 0, (auth_fix,), False, changed=(auth_fix,))
check("Value safety" in rows(auth_hot), f"A Hotfix on an auth path dropped Value safety: {auth_hot}")
# The same body labelled Standard keeps every Standard row.
as_standard = gate.check_body(HOTFIX.replace("Tier: hotfix", "Tier: standard"), HOTFIX_HTML, 0, (ACTION,), False,
                              changed=HOTFIX_FILES)
check({"Prod data", "Deploy safety"} <= rows(as_standard), f"A Standard body with the Hotfix rows passed: {as_standard}")

# Unresolved review threads fail.
check(rows(gate.check_body(PASSING, HTML, 2)) == {"Review threads"}, "Unresolved review threads passed")


# CLI and hook, against a stub gh serving fixture JSON from $GH_STUB.
STUB = """#!/bin/sh
case "$1 $2" in
  "pr list") f=prlist.json ;;
  "pr view") f=prview.json ;;
  "run list") f=runs.json ;;
  "api graphql") case "$*" in *"query HeadChecks("*) f=headchecks.json ;; *) f=threads.json ;; esac ;;
  "api user") f=user.txt ;;
  "api "*/commits) f=commits.txt ;;
  "api "*contents/.github/workflows*)
    [ -f "$GH_STUB/workflows.json" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    f=workflows.json ;;
  "api "*/files) f=files.txt ;;
  "api "*/reviews) f=reviews.txt ;;
  "api "*/pulls/*/comments) f=inline.txt ;;
  "api "*/issues/*/comments) f=people.txt ;;
  "api "*/contents) f=contents.txt ;;
  "api "*check-runs*) f=acceptance-checks.json ;;
  "api "*/actions/runs/17) f=acceptance-run.json ;;
  "api "*/actions/jobs/20) f=acceptance-job.json ;;
  api*) f=pull.json ;;
  *) exit 1 ;;
esac
[ -f "$GH_STUB/$f" ] || { echo "stub: no $f" >&2; exit 1; }
cat "$GH_STUB/$f"
"""


def fixture_product_plan(repo, stub, git):
    import obligations
    import feature_criteria
    workflow=repo/'.github/workflows/ci.yml'
    workflow.parent.mkdir(parents=True,exist_ok=True)
    workflow.write_text('name: Test accepted behavior\n')
    git('add','.github/workflows/ci.yml')
    git('commit','-q','-m','trusted test producer')
    git('update-ref','refs/remotes/origin/main',git('rev-parse','HEAD'))
    criterion=dict(id='render',criterion='Render the requested change',test='acceptance#renders',
                   isolation_test='acceptance#exporter-offline',signal='render.ready',workflow='.github/workflows/ci.yml',
                   smoke_owner='deploy-tldr',producers={'smoke':'1'*64,'real-use':'2'*64},
                   check={'field':'completed','op':'ge','value':1},cadence_seconds=300,deadline_seconds=900,capabilities=[])
    with patch.object(obligations,'register'),patch.object(obligations,'product_producers'),patch.dict(os.environ,AGENT_DELEGATED_WORKER='0'):
        result=feature_criteria.capture(repo,dict(feature='render',pr='feature/x',session='landing-gate-test',
            product_observation=dict(owner='t1',criteria=[criterion]),criteria=[dict(id='render',text=criterion['criterion'],
            source='accepted request',capabilities=[],existing_behavior='.github/workflows/ci.yml#Test accepted behavior')]))
        ident=result['product_plan']
    (stub/'plan').write_text(ident)
    (stub/'sitecustomize.py').write_text(
        'import sys,json,subprocess\nsys.path.insert(0,'+repr(str(ROOT/'bin'))+')\nimport guarded_rollback\n'
        'def fixture(cwd,capability,**options):\n assert capability=="github.read"\n'
        ' return lambda args: json.loads(subprocess.check_output(["gh",*args],cwd=cwd))\n'
        'guarded_rollback.github=fixture\n'
        'import obligations\n_original_epoch=obligations.product_rollout_epoch\n'
        'def fixture_epoch(*args,**kwargs):\n'
        ' return 4102444800 if str(kwargs.get("marker","")).startswith(("REVIEW_RESULT_SCHEMA","STAGE_RESULT_SCHEMA","GATE_LINES_SCHEMA","PHONES_LINE_SCHEMA")) else _original_epoch(*args,**kwargs)\n'
        'obligations.product_rollout_epoch=fixture_epoch\n')
    git('commit','-q','--allow-empty','-m','feature')
    (stub/'first').write_text(git('rev-parse','HEAD'))
    import hashlib
    ctx=repo/'.context'
    ctx.mkdir(exist_ok=True)
    artifact=ctx/'render-acceptance.txt'
    artifact.write_text('render behavior exercised in this shipping fixture')
    (ctx/'feature-criteria-proof.json').write_text(json.dumps(dict(head=git('rev-parse','HEAD'),feature='render',
        criteria=[dict(id='render',method='test',verdict='met',evidence=dict(path='.context/render-acceptance.txt',
          sha256=hashlib.sha256(artifact.read_bytes()).hexdigest()))])))


def product_fixture_body(stub,body,head):
    repo=stub.parent/'repo'
    actual=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    slug='example-org/example-repo'
    link='https://github.com/'+slug+'/actions/runs/17/job/20'
    checks=dict(total_count=1,check_runs=[dict(head_sha=actual,name='acceptance',conclusion='success',status='completed',
                details_url=link,app=dict(id=15368,slug='github-actions'))])
    run=dict(path='.github/workflows/ci.yml',head_sha=actual,event='pull_request',repository=dict(full_name=slug),head_repository=dict(full_name=slug))
    job=dict(name='acceptance',head_sha=actual,id=20,run_id=17,conclusion='success',steps=[dict(name=n,number=i,status='completed',
             conclusion='success',completed_at='2026-12-01T00:00:00Z') for i,n in enumerate(('renders','exporter-offline'),1)])
    for name,value in [('checks',checks),('run',run),('job',job)]:
        (stub/('acceptance-'+name+'.json')).write_text(json.dumps(value))
    body=body.replace('head abc1234','head '+head[:9]).replace(
        '## Test matrix\n','## Test matrix (head '+head[:9]+')\n',1)
    return body+'\nAcceptance plan: '+(stub/'plan').read_text()+'\n'


def serve(stub, body, html=HTML, unresolved=0, prs=(7,), files=("src/auth/Gate.tsx",), head=None,
          ci=("SUCCESS",), roots=("src",), feedback=("1",), workflows=("ci.yml",)):
    """ci: one conclusion per check on `head` (PENDING = still running); head None serves no PR view.
    An empty ci serves no run and no check. workflows: the files .github/workflows holds at the head;
    empty serves a 404 (no workflow directory).

    feedback: the ids gh prints for the PR's reviews; None serves no feedback files (a failed read)."""
    if body and head:
        body = body.replace("head abc1234", f"head {head[:9]}")
    for name in ("prlist.json", "pull.json", "threads.json", "files.txt", "prview.json", "headchecks.json", "runs.json",
                 "contents.txt", "reviews.txt", "inline.txt", "people.txt", "workflows.json"):
        (stub / name).unlink(missing_ok=True)
    if workflows:
        (stub / "workflows.json").write_text(json.dumps([{"name": w, "type": "file"} for w in workflows]))
    if feedback is not None:
        (stub / "reviews.txt").write_text("".join(i + "\n" for i in feedback))
        (stub / "inline.txt").write_text("")
        (stub / "people.txt").write_text("")
    if head is not None:
        rollup = [{"__typename": "CheckRun", "name": f"check{i}", "workflowName": "ci",
                   "status": "IN_PROGRESS" if c == "PENDING" else "COMPLETED",
                   "conclusion": "" if c == "PENDING" else c, "startedAt": "2026-11-12T10:00:00Z",
                   "completedAt": "2026-11-12T10:00:00Z"} for i, c in enumerate(ci)]
        view = {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "headRefOid": head}
        (stub / "prview.json").write_text(json.dumps(view))
        commit = {"oid": head, "statusCheckRollup": {"contexts": {"totalCount": len(rollup), "nodes": rollup}}}
        view["commits"] = {"nodes": [{"commit": commit}]}
        (stub / "headchecks.json").write_text(json.dumps({"data": {"repository": {"pullRequest": view}}}))
        (stub / "runs.json").write_text(json.dumps([{"databaseId": 1, "workflowName": "ci", "name": "ci",
                                                     "status": "in_progress" if "PENDING" in ci else "completed",
                                                     "conclusion": ""}] if ci else []))
    if prs is not None:
        (stub / "prlist.json").write_text(json.dumps([{"number": n, "url": f"https://example.test/{n}", "baseRefName":"main"} for n in prs]))
    if body is not None:
        actual = head or subprocess.check_output(['git','-C',str(stub.parent/'repo'),'rev-parse','HEAD'],text=True).strip()
        body=product_fixture_body(stub,body,actual)
        (stub / "pull.json").write_text(json.dumps({"number":7,"state":"open","created_at":"2000-01-01T00:00:00Z", "body": body, "body_html": html + "<table></table>" * markdown_table_count(body),"head":{"sha":actual}}))
    if files is not None:
        (stub / "files.txt").write_text("".join(f + "\n" for f in files))
    (stub / "contents.txt").write_text("".join(d + "\n" for d in roots))
    (stub / "user.txt").write_text("simon\n")
    (stub / "commits.txt").write_text((stub/"first").read_text()+"\n")
    nodes = [{"isResolved": False}] * unresolved + [{"isResolved": True}]
    # One file answers every graphql query: the review threads, and the issue comments fetch_comments reads.
    (stub / "threads.json").write_text(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {
        "nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}, "author": {"login": "simon"},
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}))


check_parallel_hook_fixture_roots()
if sys.argv[1:] == ["--fixture-env-only"]:
    if FAILS:
        print("pr-landing-gate.test: FAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("pr-landing-gate.test: fixture isolation PASS")
    sys.exit(0)


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    bindir, stub, home, repo = base / "bin", base / "stub", base / "home", base / "repo"
    for d in (bindir, stub, home, repo):
        d.mkdir()
    (bindir / "gh").write_text(STUB)
    (bindir / "gh").chmod(0o755)
    env = hook_fixture_env(base, "landing-gate-test")

    # The hook: a fixture worktree on a GitHub origin with a ledger.
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "feature/x")
    (repo / ".git" / "info" / "exclude").write_text(".context/\n")
    (repo / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-q", "-m", "a")
    git("remote", "add", "origin", "https://github.com/example-org/example-repo.git")
    fixture_product_plan(repo,stub,git)

    def cli():
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", "example-org/example-repo", "--pr", "7"],
                              capture_output=True, text=True, cwd=repo, env=env)

    serve(stub, PASSING)
    r = cli()
    check(r.returncode == 0 and r.stdout.splitlines()[-1].startswith("pr-landing-gate: PASS") and "existing PR, migrate result format:" in r.stdout, f"CLI pass: {r.returncode} {r.stdout}{r.stderr}")
    # 24 Dec 2026: 116 of 116 merged PRs had no plan and failed only on its missing ID, so the row told nobody anything.
    store = repo / ".context" / "obligations.jsonl"
    kept = store.read_text()

    def uncited(ref, rows=kept):
        """The passing PR without its plan line, opened after the plan store went live, from branch `ref`."""
        serve(stub, PASSING)
        pull = json.loads((stub / "pull.json").read_text())
        pull.update(created_at="2099-01-01T00:00:00Z", head={**pull["head"], **({"ref": ref} if ref else {})},
                    body=re.sub(r"(?m)^Acceptance plan:.*\n", "", pull["body"]))
        (stub / "pull.json").write_text(json.dumps(pull))
        store.write_text(rows) if rows is not None else store.unlink()
        r = cli()
        store.write_text(kept)
        return r.returncode, "N/A example-org/example-repo#7 Acceptance: no plan was ever made" in r.stdout, r.stdout + r.stderr
    check(uncited("feature/y")[:2] == (0, True), "a PR nobody made a plan for still fails, or its N/A line is silent: " + uncited("feature/y")[2])
    for name, got in {"a plan on its branch": uncited("feature/x"), "a broken store": uncited("feature/y", kept + "{broken\n"),
                      "no store": uncited("feature/y", None), "an unknown branch": uncited("")}.items():
        check(got[0] == 1 and not got[1] and "FAIL example-org/example-repo#7 Acceptance:" in got[2],
              f"an uncited PR passed the plan row with {name}: {got}")
    current=git('rev-parse','HEAD')
    serve(stub,stamped,head=current)
    record=json.loads((stub/'pull.json').read_text())
    record['head']['sha']='fff'+current[3:]
    (stub/'pull.json').write_text(json.dumps(record))
    r=cli()
    check(r.returncode==1 and 'PR head is fff' in r.stdout,'stale head unexpectedly passed '+r.stdout)
    serve(stub,stamped,head=current)
    r=cli()
    check(r.returncode==0,'current body failed '+r.stdout+r.stderr)
    serve(stub, summary_only)
    r = cli()
    check(r.returncode == 1 and "FAIL example-org/example-repo#7 Test matrix" in r.stdout,
          f"CLI did not print the missing matrix row: {r.returncode} {r.stdout}")
    serve(stub, PASSING, files=("src/auth/Gate.tsx", "src/app/Frame.tsx"))
    r = cli()
    check(r.returncode == 1 and "Regression check: no row for 1" in r.stdout and "src/app/Frame.tsx" in r.stdout,
          f"CLI did not fail a modified file with no regression row: {r.returncode} {r.stdout}{r.stderr}")
    serve(stub, PASSING, files=None)
    r = cli()
    check(r.returncode == 2 and "FETCH FAILED" in r.stderr, f"A failed file-list fetch did not exit 2: {r.returncode} {r.stderr}")
    serve(stub, None)
    r = cli()
    check(r.returncode == 2 and "FETCH FAILED" in r.stderr, f"A fetch failure did not exit 2: {r.returncode} {r.stderr}")

    payload = json.dumps({"cwd": str(repo), "session_id": "landing-gate-test", "prompt": "Ship X"})
    subprocess.run(["bash", str(HOOK), "submit"], input=payload, text=True, capture_output=True, cwd=repo, env=env)
    ledger = repo / ".context" / "intent-ledger.md"
    check(ledger.exists(), "Fixture ledger was not created")

    def hook_gate(*args):
        return subprocess.run(["bash", str(HOOK), "gate", *args], text=True, capture_output=True, cwd=repo, env=env)

    # Every stage receipt on the fixture head, so these cases exercise the landing gate and CI legs.
    listed = subprocess.run(["bash", str(HOOK), "stages", "deep"], text=True, capture_output=True, cwd=repo,
                            env=env).stdout.split()
    check(len(listed) == 9, f"intent-ledger.sh stages deep did not list the deep stages: {listed}")
    for stage in listed:
        subprocess.run(["bash", str(HOOK), "skill"], text=True, capture_output=True, cwd=repo, env=env,
                       input=json.dumps({"cwd": str(repo), "session_id": "landing-gate-test", "tool_name": "Skill",
                                         "tool_input": {"skill": stage}}))
        output = base / (stage.replace(':','-') + '.txt')
        output.write_text('PASS: completed fixture stage')
        subprocess.run(["bash", str(HOOK), "receipt", stage, str(repo), "PASS", str(output)],
                       text=True, capture_output=True, cwd=repo, env=env)
    LIGHT = ("light", "fixture; skipped: matrix")

    def gate_lines():
        return [ln for ln in ledger.read_text().splitlines() if ln.startswith("gate: ")] if ledger.exists() else []

    serve(stub, summary_only)
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "Test matrix" in r.stderr and "PASS refused" in r.stderr and gate_lines() == [],
          f"gate PASS recorded over a failing PR: {r.returncode} {r.stderr}")
    r = hook_gate("feature/x", "HEAD", "BLOCKED", "matrix not posted yet")
    check(r.returncode == 0 and len(gate_lines()) == 1, f"gate BLOCKED changed behaviour: {r.returncode} {r.stderr}")
    serve(stub, None, prs=None)
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode in (1,2) and "gh pr list failed" in r.stderr and len(gate_lines()) == 1,
          f"A failed PR lookup did not refuse PASS: {r.returncode} {r.stderr}")
    # CI on the gate's head: every check green, or PASS records nothing whatever the reason says.
    head = git("rev-parse", "HEAD")
    serve(stub, PASSING, head=head, ci=("SUCCESS", "FAILURE"))
    r = hook_gate("feature/x", "HEAD", "PASS", "deep", "All stages ran; the failing check fails by design")
    check(r.returncode == 1 and "FAILED" in r.stderr and "ci / check1" in r.stderr and "not all green" in r.stderr
          and len(gate_lines()) == 1, f"gate PASS recorded over a failing CI check: {r.returncode} {r.stderr}")
    serve(stub, PASSING, head=head, ci=("SUCCESS", "PENDING"))
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "PENDING" in r.stderr and "exit 6" in r.stderr and len(gate_lines()) == 1,
          f"gate PASS recorded over a pending CI check: {r.returncode} {r.stderr}")
    serve(stub, PASSING, head="b" * 40)
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and ("HEAD MOVED" in r.stderr or "native test head and checkout must match" in r.stderr) and len(gate_lines()) == 1,
          f"gate PASS recorded for a sha that is not the PR head: {r.returncode} {r.stderr}")
    serve(stub, PASSING)
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "not all green" in r.stderr and len(gate_lines()) == 1,
          f"gate PASS recorded when the CI read failed: {r.returncode} {r.stderr}")
    serve(stub, PASSING, head=head)
    r = hook_gate("feature/x", head[:9], "PASS", *LIGHT)
    check(r.returncode == 0 and "pr-landing-gate: PASS" in r.stdout and "PASSED" in r.stdout
          and gate_lines() and gate_lines()[-1] == f"gate: feature/x {head} PASS light fixture; skipped: matrix; "
          "stood in for by the open PR: sk:ship-screenshot-changes",
          f"gate PASS over a passing PR with green CI did not record the full sha: {r.returncode} {r.stdout}{r.stderr}")
    r = hook_gate("feature/x", "0123abcd", "PASS", *LIGHT)
    check(r.returncode == 2 and "Not run:" in r.stderr and len(gate_lines()) == 2,
          f"gate PASS accepted a short sha with no stage receipts: {r.returncode} {r.stderr}")
    # A repo with no CI workflow: the gatelist note for the exact head stands in for CI, never reason text
    # (the fix for a no-CI app repo whose every head recorded BLOCKED "no CI" after the local list passed).
    def note_gatelist(text):
        f = base / "gatelist.md"
        f.write_text(text)
        return subprocess.run(["bash", str(HOOK), "note", "gatelist", str(f)], text=True, capture_output=True,
                              cwd=repo, env=env)
    serve(stub, PASSING, head=head, ci=(), workflows=())
    r = hook_gate("feature/x", "HEAD", "PASS", "light", "fixture; skipped: matrix; local gate list passed")
    check(r.returncode == 1 and "no CI workflow" in r.stderr and "note gatelist" in r.stderr
          and len(gate_lines()) == 2, f"gate PASS on a no-CI repo recorded with no gatelist note: {r.returncode} {r.stderr}")
    r = note_gatelist("- full test suite: PASS\n")
    check(r.returncode == 2 and "head:" in r.stderr, f"a gatelist note with no head line was accepted: {r.returncode} {r.stderr}")
    check(note_gatelist(f"head: {'c' * 40}\n- full test suite: PASS\n").returncode == 0, "gatelist note for another head refused")
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and len(gate_lines()) == 2, f"a gatelist note for another head stood in for CI: {r.stderr}")
    check(note_gatelist(f"head: {head}\n- full test suite: PASS\n- analyze: FAIL (2 issues)\n").returncode == 0,
          "gatelist note with a FAIL row refused")
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and len(gate_lines()) == 2, f"a gatelist note with a FAIL row stood in for CI: {r.stderr}")
    check(note_gatelist(f"head: {head[:9]}\n- full test suite: PASS\n- analyze: PASS\n- build: skipped: no native change\n").returncode == 0,
          "passing gatelist note refused")
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 0 and "NO WORKFLOWS" in r.stdout and len(gate_lines()) == 3
          and gate_lines()[-1].endswith(f"; no CI workflows: local gate list passed at {head[:12]} (2 rows)"),
          f"gate PASS on a no-CI repo with a passing gatelist note did not record: {r.returncode} {r.stdout}{r.stderr} {gate_lines()[-1:]}")
    serve(stub, PASSING, head=head, ci=())
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "NO RUN" in r.stderr and len(gate_lines()) == 3,
          f"a repo with workflows but no run passed on the gatelist note: {r.returncode} {r.stderr}")
    serve(stub, None, prs=())
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 0 and len(gate_lines()) == 4, f"gate PASS with no open PR changed behaviour: {r.stderr}")
    # Simulate a distinct non-GitHub repository. Its native feature store and evidence
    # cannot belong to the previous origin.
    prior_store=repo/'.git/agent-feature-criteria.json'
    prior_proof=repo/'.context/feature-criteria-proof.json'
    prior_store.rename(stub/'original-feature-store')
    prior_proof.rename(stub/'original-feature-proof')
    git("remote", "set-url", "origin", "https://example.test/o/r.git")
    serve(stub, None, prs=None)
    r = hook_gate("feature/x", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 0 and len(gate_lines()) == 5, f"gate PASS on a non-GitHub origin changed behaviour: {r.stderr}")

    # A Light head with an open PR: the PR stands in for the screenshot stage (the landing gate checks its
    # Screenshots section) and, with no review or comment, for the feedback stage. A fresh head behind a
    # Deep path, so no earlier receipt carries to it.
    git("remote", "set-url", "origin", "https://github.com/example-org/example-repo.git")
    (stub/'original-feature-store').rename(prior_store)
    (stub/'original-feature-proof').rename(prior_proof)
    (repo / "ios").mkdir()
    (repo / "ios" / "a.swift").write_text("a")
    git("add", "ios/a.swift")
    git("commit", "-q", "-m", "ios")

    def stages_light(*extra):
        return subprocess.run(["bash", str(HOOK), "stages", "light", "HEAD", "feature/x", *extra], text=True,
                              capture_output=True, cwd=repo, env=env)
    serve(stub, PASSING, feedback=())
    r = stages_light()
    check(r.returncode == 1 and r.stdout.splitlines()[-1] == "Not run: sk:ship-pr"
          and "Stood in for by the open PR: sk:ship-screenshot-changes sk:ship-resolve-pr-comments" in r.stdout,
          f"A Light head whose open PR has no feedback still needed the feedback and screenshot stages: {r.stdout}{r.stderr}")
    serve(stub, PASSING, feedback=("12",))
    r = stages_light()
    check(r.stdout.splitlines()[-1] == "Not run: sk:ship-resolve-pr-comments, sk:ship-pr",
          f"A Light head whose open PR has a review skipped the feedback stage: {r.stdout}{r.stderr}")
    serve(stub, PASSING, feedback=None)
    r = stages_light()
    check(r.stdout.splitlines()[-1] == "Not run: sk:ship-resolve-pr-comments, sk:ship-pr",
          f"A failed feedback read waived the feedback stage: {r.stdout}{r.stderr}")
    serve(stub, None, prs=())
    r = stages_light()
    check(r.stdout.strip() == "Not run: sk:ship-resolve-pr-comments, sk:ship-screenshot-changes, sk:ship-pr",
          f"A Light head with no open PR waived a stage: {r.stdout}{r.stderr}")
    # A Hotfix head needs only its own receipts; the open PR stands in for the feedback stage alone.
    serve(stub, PASSING, feedback=())
    r = subprocess.run(["bash", str(HOOK), "stages", "hotfix", "HEAD", "feature/x"], text=True,
                       capture_output=True, cwd=repo, env=env)
    check(r.returncode == 1 and r.stdout.splitlines()[-1] == "Not run: sk:ship-pr, security-review"
          and "Stood in for by the open PR: sk:ship-resolve-pr-comments" in r.stdout
          and "sk:ship-screenshot-changes" not in r.stdout,
          f"A Hotfix head did not need exactly sk:ship-pr: {r.stdout}{r.stderr}")
    serve(stub, None, prs=())
    r = subprocess.run(["bash", str(HOOK), "stages", "hotfix", "HEAD", "feature/x"], text=True,
                       capture_output=True, cwd=repo, env=env)
    check(r.stdout.strip() == "Not run: sk:ship-resolve-pr-comments, sk:ship-pr, security-review",
          f"A Hotfix head with no open PR waived a stage: {r.stdout}{r.stderr}")
    serve(stub, PASSING, feedback=())
    r = subprocess.run(["bash", str(HOOK), "stages", "standard", "HEAD", "feature/x"], text=True,
                       capture_output=True, cwd=repo, env=env)
    check("sk:ship-resolve-pr-comments" in r.stdout and "sk:ship-screenshot-changes" in r.stdout
          and "Stood in for" not in r.stdout, f"A Standard head waived a stage: {r.stdout}{r.stderr}")
    r = subprocess.run(["bash", str(HOOK), "gate", "feature/x", "HEAD", "PASS", "light", "fixture; skipped: matrix"],
                       text=True, capture_output=True, cwd=repo, env={**env, "LIGHT_WAIVED": "sk:ship-pr"})
    check(r.returncode == 2 and "Not run: sk:ship-pr" in r.stderr,
          f"An inherited LIGHT_WAIVED waived a stage: {r.returncode} {r.stderr}")
    # HEAD names this folder's checkout: a gate for a branch this repo does not hold, run from here, would
    # record the wrong head (2026-12-02: a PR branch's gate recorded the config repo's main).
    r = subprocess.run(["bash", str(HOOK), "gate", "fix/elsewhere", "HEAD", "PASS", "light", "fixture; skipped: matrix"],
                       text=True, capture_output=True, cwd=repo, env=env)
    check(r.returncode == 2 and "HEAD here is feature/x, not fix/elsewhere" in r.stderr
          and "fix/elsewhere" not in ledger.read_text(),
          f"gate HEAD recorded another branch's head: {r.returncode} {r.stderr}")
    # An agent-path write waits out a lock held past the prompt path's 1 s ceiling (2026-12-03: gate, note and
    # receipt writes were refused while parallel suites slowed the disk).
    import threading
    held = Path(str(ledger) + ".lock")
    held.mkdir()
    threading.Timer(2.5, lambda: held.rmdir()).start()
    r = subprocess.run(["bash", str(HOOK), "gate", "feature/x", "HEAD", "BLOCKED", "fixture: lock held 2.5 s"],
                       text=True, capture_output=True, cwd=repo, env=env)
    check(r.returncode == 0 and "fixture: lock held 2.5 s" in ledger.read_text(),
          f"a gate write gave up on a lock held 2.5 s: {r.returncode} {r.stderr}")

    # The CLI reads the repo's top-level folders: a hosted web change in a repo with an iOS app needs the lines.
    serve(stub, PASSING, files=("src/auth/Gate.tsx",), roots=("ios", "src"))
    r = cli()
    check(r.returncode == 1 and "no installed-version table" in r.stdout,
          f"CLI passed a native-app PR with no installed-build lines: {r.returncode} {r.stdout}")
    serve(stub, with_installed, files=("src/auth/Gate.tsx",), roots=("ios", "src"))
    r = cli()
    check(r.returncode == 1 and "no app build line" in r.stdout,
          f"CLI passed a native-app PR with no app build line: {r.returncode} {r.stdout}")
    serve(stub, with_app, files=("src/auth/Gate.tsx",), roots=("ios", "src"))
    r = cli()
    check(r.returncode == 0, f"CLI failed a native-app PR with its installed-build and app build lines: {r.stdout}{r.stderr}")

    # installedBuilds.pathsIgnore from the local overlay: the marketing Worker reaches no installed build.
    reg = base / "registry"
    (reg / "projects").mkdir(parents=True)
    (reg / "index.json").write_text(json.dumps({"boundary": "personal", "match": []}))
    (reg / "projects" / "site.json").write_text(json.dumps({
        "match": ["example-org/example-repo"], "installedBuilds": {"pathsIgnore": list(IGNORE)}}))
    (base / "identity.json").write_text("{}")
    env.update({"AGENT_CONNECTOR_ROOTS": f"personal={reg}", "AGENT_IDENTITY_FILE": str(base / "identity.json")})
    serve(stub, LIGHT_MIN, html=HTML_MIN, files=(SITE,), roots=tuple(ROOTS))
    r = cli()
    check(r.returncode == 0, f"CLI failed a Light marketing-page PR whose path the overlay ignores: {r.stdout}{r.stderr}")
    serve(stub, LIGHT_MIN.replace(SITE, web), html=HTML_MIN, files=(web,), roots=tuple(ROOTS))
    r = cli()
    check(r.returncode == 1 and "no app build line" in r.stdout and "installed-version table" in r.stdout,
          f"CLI passed a Light PR reaching installed builds without the native rows: {r.returncode} {r.stdout}")
    (reg / "projects" / "site.json").write_text(json.dumps({
        "match": ["example-org/example-repo"], "installedBuilds": {"pathsIgnore": ["**"]}}))
    serve(stub, LIGHT_MIN, html=HTML_MIN, files=(SITE,), roots=tuple(ROOTS))
    r = cli()
    check(r.returncode == 1 and "starts with a wildcard" in r.stderr,
          f"A malformed pathsIgnore loosened the gate: {r.returncode} {r.stdout}{r.stderr}")
    (reg / "projects" / "site.json").write_text("{broken")
    r = cli()
    check(r.returncode == 1 and "not read" in r.stderr, f"An unreadable overlay loosened the gate: {r.returncode} {r.stderr}")
    for k in ("AGENT_CONNECTOR_ROOTS", "AGENT_IDENTITY_FILE"):
        env.pop(k)

    # --feedback-count: reviews, review comments and comments by a person.
    def feedback(*ids, inline=(), people=()):
        serve(stub, PASSING, feedback=ids)
        (stub / "inline.txt").write_text("".join(i + "\n" for i in inline))
        (stub / "people.txt").write_text("".join(i + "\n" for i in people))
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", "example-org/example-repo", "--pr", "7",
                               "--feedback-count"], capture_output=True, text=True, env=env)
    r = feedback()
    check(r.returncode == 0 and r.stdout.strip() == "0", f"A PR with no feedback did not count 0: {r.stdout}{r.stderr}")
    r = feedback("9", inline=("4",), people=("5", "6"))
    check(r.returncode == 0 and r.stdout.strip() == "4", f"Feedback was miscounted: {r.stdout}{r.stderr}")
    serve(stub, PASSING, feedback=None)
    r = subprocess.run([sys.executable, str(SCRIPT), "--repo", "example-org/example-repo", "--pr", "7",
                        "--feedback-count"], capture_output=True, text=True, env=env)
    check(r.returncode == 2 and "FETCH FAILED" in r.stderr, f"A failed feedback read did not exit 2: {r.returncode}")

    # The CLI passes the PR's whole changed-file list to the walk rule.
    native_rows = "".join(f"| `{f}` | 1 | Purchase | unit suite on base and head | PASS |\n" for f in NATIVE_FILES)
    with_native = with_app.replace("| `Gate` newly mounted", native_rows + "| `Gate` newly mounted", 1)
    serve(stub, with_native.replace(WALK_LINE, cannot_run), files=NATIVE_FILES, roots=("ios", "src"))
    r = cli()
    check(r.returncode == 1 and "touches native app code" in r.stdout,
          f"CLI passed a deep native PR whose walk was an N/A for another reason: {r.returncode} {r.stdout}")
    serve(stub, with_native.replace(WALK_LINE, sim_walk) + PRICE_TABLE, files=NATIVE_FILES, roots=("ios", "src"))
    r = cli()
    check(r.returncode == 0, f"CLI failed a deep native PR with a simulator walk: {r.stdout}{r.stderr}")

# The hook's design leg, in its own repo and ledger: an ask naming a design build owes a design note, each
# noted board a report ending "Verdict: PASS", and the PR a Design match row (--design-board).
with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    bindir, stub, home, repo = base / "bin", base / "stub", base / "home", base / "repo"
    for d in (bindir, stub, home, repo):
        d.mkdir()
    (bindir / "gh").write_text(STUB)
    (bindir / "gh").chmod(0o755)
    env = hook_fixture_env(base, "design-gate-test")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def hook(*args, stdin=None):
        return subprocess.run(["bash", str(HOOK), *args], input=stdin, text=True, capture_output=True, cwd=repo,
                              env=env)

    git("init", "-q", "-b", "feature/d")
    (repo / ".git" / "info" / "exclude").write_text(".context/\n")
    (repo / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-q", "-m", "a")
    git("remote", "add", "origin", "https://github.com/example-org/example-repo.git")
    fixture_product_plan(repo,stub,git)
    hook("submit", stdin=json.dumps({"cwd": str(repo), "session_id": "design-gate-test",
                                     "prompt": "Implement these designs to a T from the PNG boards"}))
    ledger = repo / ".context" / "intent-ledger.md"
    for stage in subprocess.run(["bash", str(HOOK), "stages", "light"], text=True, capture_output=True, cwd=repo,
                                env=env).stdout.split():
        hook("skill", stdin=json.dumps({"cwd": str(repo), "session_id": "design-gate-test", "tool_name": "Skill",
                                        "tool_input": {"skill": stage}}))
    LIGHT = ("light", "fixture; skipped: matrix")

    def gates():
        return [ln for ln in ledger.read_text().splitlines() if ln.startswith("gate: ")]

    serve(stub, None, prs=())
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "no design note" in r.stderr and gates() == [],
          f"gate PASS recorded for a design ask with no design note: {r.returncode} {r.stderr}")
    note = base / "bad.md"
    note.write_text("the boards are in the design folder\n")
    r = hook("note", "design", str(note))
    check(r.returncode == 2 and "board: <absolute path>" in r.stderr, f"A design note with no board line recorded: {r.stderr}")
    note = base / "design.md"
    note.write_text("board: /abs/boards/03_daily_steps.png\n")
    r = hook("note", "design", str(note))
    check(r.returncode == 0, f"A design note with a board line was refused: {r.stderr}")
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "03_daily_steps" in r.stderr and "not measured to PASS" in r.stderr and gates() == [],
          f"gate PASS recorded for a board with no report: {r.returncode} {r.stderr}")
    spec_dir = repo / ".context" / "design-spec"
    spec_dir.mkdir(parents=True)
    report = spec_dir / "03_daily_steps-week.report.md"
    report.write_text("| row | spec | built | delta |\n\nfailed 2, missing 0, extra 0, unmeasured 1\n\nVerdict: FAIL\n")
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "no Verdict: PASS" in r.stderr and gates() == [],
          f"gate PASS recorded over a FAIL report: {r.returncode} {r.stderr}")
    r = hook("gate", "feature/d", "HEAD", "BLOCKED", "design rows still failing")
    check(r.returncode == 0 and len(gates()) == 1, f"gate BLOCKED was refused for a failing design: {r.stderr}")
    report.write_text("failed 0, missing 0, extra 0, unmeasured 0\n\nVerdict: PASS\n")
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 0 and len(gates()) == 2, f"gate PASS refused with a PASS report and no PR: {r.stderr}")
    # With an open PR the recorded board reaches the landing gate, which owes its Design match row.
    head = git("rev-parse", "HEAD")
    serve(stub, PASSING.replace("head abc1234", f"head {head[:9]}").replace("## Test matrix\n", f"## Test matrix (head {head[:9]})\n", 1), head=head)
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 1 and "Design match" in r.stderr and len(gates()) == 2,
          f"gate PASS recorded for a PR with no Design match row for its board: {r.returncode} {r.stderr}")
    body = PASSING.replace("head abc1234", f"head {head[:9]}").replace("## Test matrix\n", f"## Test matrix (head {head[:9]})\n", 1) + DESIGN.replace(
        "head abc1234", f"head {head[:9]}")
    serve(stub, body, head=head)
    r = hook("gate", "feature/d", "HEAD", "PASS", *LIGHT)
    check(r.returncode == 0 and len(gates()) == 3, f"gate PASS refused for a PR with a PASS Design match: {r.stdout}{r.stderr}")

# Mobile evidence (2026-12-03: a PR posted desktop-only shots and clips).
DESK = '<img src="https://github.com/user-attachments/assets/1111" width="800" alt="Badge placement before and after">'
CLIP = "### Results load, two rows open\nhttps://github.com/user-attachments/assets/2222-3333\n"
# A CI bot's footer badge is not posted evidence: no image count, no pr-evidence marker owed. Another host's
# <img> in the same footer markup still counts.
BADGE = ('<!-- codesmith:footer -->\n---\n<a href="https://dashboardbackend.blacksmith.sh/track/run-proof?pr_number=7">'
         '<picture><source media="(prefers-color-scheme: dark)" srcset="https://pr-comments-assets.blacksmith.sh/'
         'codesmith/proof-dark.svg"><img alt="Show it working" src="https://pr-comments-assets.blacksmith.sh/'
         'codesmith/proof-dark-3x.png" width="160"></picture></a>\n<!-- /codesmith:footer -->\n')
check(gate.posted_images("## TLDR\nNo visible surface.\n" + BADGE) == 0, "a bot footer badge counted as a posted image")
check(gate.layout_only({"a.ts": "@@ -1 +1,2 @@\n-foo('a', b)\n+foo(\n+  \"a\", b,)", "b.ts": "@@ -1 +1 @@\n-x = 1\n+x = 2", "c.ts": "@@ -0,0 +1 @@\n+new", "d.png": None}) == ["a.ts"],
      "a file with a layout change alone is named, a real change and a new file are not")
check(gate.check_phone_images("## TLDR\n" + BADGE) == [], "a bot footer badge owed a pr-evidence marker")
check(gate.check_body(PASSING + "\n" + BADGE, HTML + '<img src="https://camo.githubusercontent.com/x" alt="Show it working">', 0) == [],
      f"a bot footer badge failed a passing body: {gate.check_body(PASSING + chr(10) + BADGE, HTML, 0)}")
check(gate.posted_images("## TLDR\n" + BADGE.replace("pr-comments-assets.blacksmith.sh", "example.com")) == 1,
      "an <img> from another host was skipped as a bot badge")
check(len(gate.check_mobile("## Screenshots\n" + DESK + "\n## Verification runs\n" + CLIP)) == 2,
      "desktop-only media must fail the mobile check for both screenshots and recordings")
check(gate.check_mobile("## Screenshots\n" + DESK.replace("before and after", "before and after, phone") +
                        "\n## Verification runs\n" + CLIP.replace("two rows open", "two rows open, phone")) == [],
      "phone-named media must pass the mobile check")
check(gate.check_mobile("No mobile surface: a desktop Chrome extension does not run in mobile Chrome.\n" + DESK + "\n" + CLIP) == [],
      "a stated reason must pass the mobile check")
for name, line, said in (("the whole line", PHONES_OK, ""), ("a named shift", PHONES_OK.replace("moved: none", "moved: Pay moved 84px down (taller headline)"), ""),
                         ("a new screen", PHONES_OK.replace("moved: none", "moved: new screen"), ""), ("no line", "", "no 'Phones checked:' line"),
                         ("a size left out", PHONES_OK.replace("320x568, ", ""), "sizes missing: 320x568"), ("one engine", PHONES_OK.replace("WebKit and ", ""), "both owed"),
                         ("no tap", PHONES_OK.replace("96 taps", "0 taps"), "no control was tapped"), ("a failing row", PHONES_OK.replace("0 of 24", "2 of 24"), "2 failing"),
                         ("no result", PHONES_OK.replace("0 of 24 rows failing; ", ""), "how many rows fail"), ("a shift nobody named", PHONES_OK.replace("moved: none", "moved: Pay moved 84px down (NOT NAMED)"), "nobody named why"),
                         ("no comparison", PHONES_OK.replace("moved: none", "moved: not compared"), "not compared with main"),
                         ("two simulators", "Phones checked: native 375x667, 402x874; 31 taps; 0 failing; moved: none", ""), ("bold words", "**Phones checked:** native 375x667, 402x874; 31 taps; 0 failing; moved: none", ""),
                         ("a text fault main has too", PHONES_OK.replace("moved: none", 'text faults from before: text on 2 lines inside its tag or button: "Save 50%"; moved: none'), ""), ("one simulator", "Phones checked: native 402x874; 31 taps; 0 failing; moved: none", "two simulator sizes")):
    _phone_rows = gate.check_small_phones("## Screenshots\n" + DESK + "\n" + line + "\n")
    check((_phone_rows == []) if not said else len(_phone_rows) == 1 and said in _phone_rows[0], f"small phones, {name}: {_phone_rows}")
check(gate.check_small_phones("No mobile surface: an extension.\n" + DESK) == [] and gate.check_small_phones("No visible change.") == [], "a body with no phone surface owes no phone line")
# Keys in the added lines: named by rule and file, the value never shown; a removed line and a clean PR owe nothing.
if shutil.which("gitleaks"):
    _key = "ghp_" + "Qz7Lm2Xc9Vb4Nk8Rt5Wd1Yf6Hs3Pj0Ga2Ue7"
    _found = gate.secret_failures({"a.ts": f"@@ -0,0 +1 @@\n+const token = '{_key}'", "b.ts": f"@@ -1 +0,0 @@\n-const token = '{_key}'", "c.ts": "+const a = 1", "d.png": None})
    check(len(_found) == 1 and "a.ts" in _found[0] and _key not in _found[0], f"a key in a PR's added lines: {len(_found)} rows")
    check(gate.evidence_waiver(_found, PASSING, True)[1] == [], "a merge order never waives a key")
    _line = f"@@ -4,0 +5 @@\n+const token = '{_key}' // gitleaks:allow"
    _mark = "src/a.ts:github-pat:5"
    check(_mark in gate.secret_failures({"src/a.ts": _line})[0], "a comment in the line excuses no key; the row names the mark for the ignore file")
    _rules = "@@ -0,0 +1,2 @@\n+[allowlist]\n+paths = ['.*']"
    check(len(gate.secret_failures({"src/a.ts": _line, ".gitleaks.toml": _rules})) == 1, "a PR cannot switch the search off with rules of its own")
    check(gate.secret_failures({"src/b.ts": "@@ -0,0 +1 @@\n+x", ".gitleaks.toml": "@@ -3 +3 @@\n+paths = ["}) == [], "half a rule file of the PR stops nothing")
    check(gate.secret_failures({"src/a.ts": _line}, lambda name: _mark if name == ".gitleaksignore" else None) == [], "the mark in the repo's own ignore file does")
    check("big.json" in gate.secret_failures({"big.json": None}, lambda name: _key if name == "big.json" else None)[0], "a file too large for a patch is read whole")
    def _lost(name):
        raise RuntimeError("away")
    check("was not searched" in gate.secret_failures({"big.json": None}, _lost)[0], "a file nobody could read is a row")
    with patch.dict(os.environ, PATH="/nowhere"):
        check("were not searched" in gate.secret_failures({"a.ts": "@@ -0,0 +1 @@\n+x"})[0], "no gitleaks here is a row")
_owed = ["Small phones: no 'Phones checked:' line; run it", "Small phones: 2 failing; run it"]
check(gate.evidence_waiver(_owed, "", True) == (_owed, []), "his merge order covers neither a missing phones line nor a failing control")
check(gate.result_rollout(_owed, "2026-12-01T00:00:00Z", 1, 1, 1900000000) == ([], _owed) and gate.result_rollout(_owed, "2026-12-01T00:00:00Z", 1, 1, 1) == (_owed, []),
      "the small-phones line binds PRs opened after its landing")
check(gate.check_mobile("## Summary\nNo visible change.") == [], "a body with no media needs no mobile evidence")

# Phone images at phone width, sized by pr-evidence.py (2026-12-03: "the mobile ones are too wide").
BARE = "## Screenshots\n![Before (main), phone 393 px](https://github.com/user-attachments/assets/a)\n"
check(any(r.startswith("Phone images") for r in gate.check_phone_images(BARE + gate.EVIDENCE_MARK)),
      "a bare full-width Markdown phone image must fail")
check(any(r.startswith("Evidence:") for r in gate.check_phone_images(BARE)), "images without the pr-evidence marker must fail")
SIZED = ('## Screenshots\n<img src="https://github.com/user-attachments/assets/a" width="300" alt="Before (main), phone">\n'
         '<img src="https://github.com/user-attachments/assets/b" width="600" alt="Home, phone, before and after">\n' + gate.EVIDENCE_MARK)
check(gate.check_phone_images(SIZED) == [], f"pr-evidence-sized phone images must pass: {gate.check_phone_images(SIZED)}")
WIDE = SIZED.replace('width="300"', 'width="800"')
check(any("over 400 px" in r for r in gate.check_phone_images(WIDE)), "a phone image at 800 px must fail")


# Evidence carries across catch-up commits once Simon ordered the PR merged (2026-12-08). Today's shapes: #1830 and
# #1834 got one main merge after the order; #1833 a main merge, then a commit touching an e2e spec and an ADR.
def _c(sha, parents=1):
    return {"sha": sha, "parents": [{"sha": "p"}] * parents}


CARRY_FILES = {
    "4a84eeef4e" + "0" * 30: [{"filename": "site/web/e2e/three-tabs.spec.ts", "status": "modified", "changes": 6},
                              {"filename": "dev-docs/adr/0169-three-tabs-draw-from-the-tokens.md", "status": "modified",
                               "changes": 3}],
    "v1" * 20: [{"filename": "site/web/app/menu.tsx", "status": "modified", "changes": 4}],
    "r1" * 20: [{"filename": "db/MANIFEST.txt", "status": "modified", "changes": 2},
                {"filename": "db/20261208120000_arms.sql", "previous_filename": "db/20261207090000_arms.sql",
                 "status": "renamed", "changes": 0}],
    "t1" * 20: [{"filename": "supabase/functions/ask/ask_test.ts", "status": "modified", "changes": 2},
                {"filename": ".github/workflows/deploy.yml", "status": "modified", "changes": 1}]}
for label, commits, named, want in (
        ("#1830 one main merge", [_c("44440dc712" + "0" * 30), _c("6f11602de4" + "0" * 30, 2)], "44440dc712", True),
        ("#1834 one main merge", [_c("707efb10ed" + "0" * 30), _c("6a00682711" + "0" * 30, 2)], "707efb10ed", True),
        ("#1833 main merge then an e2e spec and ADR commit",
         [_c("26744a15cb" + "0" * 30), _c("0150a9d556" + "0" * 30, 2), _c("4a84eeef4e" + "0" * 30)], "26744a15cb", True),
        ("a migration renumber", [_c("a" * 40), _c("r1" * 20)], "aaaaaaaaa", True),
        ("a test-only and CI fix", [_c("a" * 40), _c("t1" * 20)], "aaaaaaaaa", True),
        ("a commit changing a screen", [_c("a" * 40), _c("t1" * 20), _c("v1" * 20)], "aaaaaaaaa", False),
        ("an evidence head not on the PR", [_c("a" * 40)], "bbbbbbbbb", False)):
    ok, why = gate.evidence_carries(commits, named, CARRY_FILES.get)
    check(ok is want, f"evidence carry, {label}: got {ok} ({why})")
check("site/web/app/menu.tsx" in gate.evidence_carries([_c("a" * 40), _c("v1" * 20)], "aaaaaaaaa", CARRY_FILES.get)[1],
      "a visible change must name the file that needs new evidence")
# A merge-ordered PR re-runs only what its post-PASS commits changed (2026-12-21: pure catch-up PRs re-ran Deep).
check(gate.rerun_plan([_c("44440dc712" + "0" * 30), _c("6f11602de4" + "0" * 30, 2)], "44440dc712", CARRY_FILES.get)[0]
      == "CARRY", "a pure main merge after the last PASS asked for a harness rerun")
verdict, why = gate.rerun_plan([_c("a" * 40), _c("v1" * 20)], "aaaaaaaaa", CARRY_FILES.get)
check(verdict == "RERUN" and "site/web/app/menu.tsx" in why, f"a product change after the last PASS carried: {why}")
STALE = PASSING.replace("## Test matrix\n", "## Test matrix (head 26744a15c)\n", 1)
CARRY_HEAD = "4a84eeef4e" + "0" * 30
check(any(r.startswith("Test matrix: the heading names head") for r in gate.check_body(STALE, HTML, 0, head=CARRY_HEAD)),
      "a stale head with no merge order must still fail")
check(not any(r.startswith("Test matrix: the heading names head") for r in gate.check_body(
    STALE, HTML, 0, head=CARRY_HEAD, carry=lambda named: named.startswith("26744a15c"))),
      "#1833: evidence at the ordered head must carry to the catch-up head")
check(gate.merge_ordered("o/r", 999999, root=tempfile.mkdtemp()) is False, "a PR with no logged merge order got a carry")

# A class waiver uses the exact repository/PR/head and complete immutable files;
# it never becomes ordinary evidence carry or a whole-gate waiver.
sys.path.insert(0, str(HERE))
import decision_ledger as dl
import human_record
import monitoring_only as mo
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    quote = "remember that all sre bot fixes are automerge"
    event = dict(message=quote, event_id="fixture-policy", session="fixture", ts="2026-12-14T01:00:00Z",
                 transcript=str(root / "native.jsonl"))
    facts = dict(number=7, url="https://github.com/acme/bot/pull/7", headRefOid="a"*40,
                 author={"login":"app/fixture"}, headRefName="bot/fix", isCrossRepository=False,
                 files=[dict(path="ops/bot/a.py", changeType="MODIFIED")], changedFiles=1)
    with patch.dict(os.environ, DECISION_LEDGER_HOME=str(root / "keys")), \
            patch.object(human_record, "verify_standing_event", return_value=True), \
            patch.object(dl, "root_of", return_value=root), \
            patch.object(dl, "policy_roots", return_value=[root]), \
            patch.object(dl, "source_complete", return_value=True), \
            patch.object(mo, "origin_slug", return_value="acme/bot"), \
            patch.object(mo, "spec_for", return_value=({"paths":["ops/bot/**"],"botPrs":{"author":"app/fixture","branchPrefix":"bot/"}}, "")), \
            patch.object(gate, "gh", side_effect=lambda *_: facts):
        legacy = dict(action='merge',pr='7',status='pending',quote='Always merge SRE bot fixes')
        with patch.object(dl,'replay',return_value={'old':legacy}), patch.object(dl,'relayed_for',return_value=None):
            check(not gate.merge_ordered('acme/bot',7,root,classes=False),'legacy class row granted ordinary waiver')
        for row in dl.policy_rows(event):
            dl.append(root, {**event, **row})
        check(bool(gate.class_evidence_order("acme/bot", 7, "a"*40, root)), "pinned class waiver was refused")
        check(not gate.class_evidence_order("other/repo", 7, "a"*40, root), "class waiver borrowed another repo's order")
        check(not gate.class_evidence_order("acme/bot", 7, "b"*40, root), "class waiver carried to a different head")
        facts["files"].append(dict(path="src/app.py", changeType="MODIFIED")); facts["changedFiles"] = 2
        check(not gate.class_evidence_order("acme/bot", 7, "a"*40, root), "mixed bot/app change inherited evidence waiver")
        facts["files"].pop(); facts["changedFiles"] = 2
        check(not gate.class_evidence_order("acme/bot", 7, "a"*40, root), "truncated file list inherited evidence waiver")
    with patch.object(gate, "merge_ordered", return_value=False) as ordered:
        check(gate.carry_for("acme/bot", 7, "a"*40) is None, "a class policy granted old-head evidence carry")
        check(ordered.call_args.kwargs.get("classes") is False, "ordinary evidence carry consulted class grants")

# Exercise the shell's actual stage selector without its live ledger or services.
shell = HOOK.read_text()
selector = shell[shell.index('EVIDENCE_STAGES='):shell.index('\nstage_name()')]
for proof, expected in (("CLASS_EVIDENCE_WAIVER:acme/bot#7@"+"a"*40, "tests review"),
                        ("pr-landing-gate: PASS", "tests sk:ship-screenshot-changes review")):
    script = ('STAGES_STANDARD="tests sk:ship-screenshot-changes review"\n'
              'open_pr() { repo=acme/bot; num=7; }\n'
              'python3() { printf "%s" "$FIXTURE_PROOF"; }\n' + selector + '\n'
              'LIGHT_WAIVED="$(tier_waivers standard feature/x '+"a"*40+')"\n'
              'tier_stages standard\n')
    got = subprocess.run(["bash", "-c", script], env={**os.environ, "FIXTURE_PROOF":proof},
                         text=True, capture_output=True)
    check(got.returncode == 0 and got.stdout.strip() == expected,
          f"class stage waiver accepted wrong proof or waived safety stages: {got.stdout!r} {got.stderr}")
bar = 'monitoring-only bar: OpenAI SHIP, Claude SHIP, offline suites pass, replay matches main'
reason = subprocess.run(['bash','-c',selector+'\ngate_reason "$BAR" standard sk:ship-screenshot-changes'],
                        env={**os.environ,'BAR':bar},text=True,capture_output=True)
check(reason.returncode==0 and reason.stdout.startswith('standard ') and reason.stdout.endswith(bar),
      'evidence-stage metadata invalidated the actual monitoring PASS or its tier')

# Deploy safety check 5 (references/git-pr-deploy.md): the #2043 backfill route hit Supabase's 150 s request
# idle timeout on its first production run (10 Dec 2026); a long-running route states how it fits the limit.
BACKFILL = ["supabase/functions/stripe-webhook/backfill.ts", "supabase/functions/stripe-webhook/backfill_test.ts"]


def limit_rows(body, changed=BACKFILL):
    return [r for r in gate.check_body(body, HTML, 0, changed=changed) if "Platform limit" in r]


check(limit_rows(PASSING) and "backfill.ts" in limit_rows(PASSING)[0],
      "#2043 replay: a backfill route with no Platform limit line passed")
check(limit_rows(PASSING.replace("## Deploy safety\n", "## Deploy safety\n\nPlatform limit: fine.\n", 1)),
      "a bare Platform limit line passed")
check(limit_rows(PASSING.replace("## Deploy safety\n", "## Deploy safety\n\nPlatform limit: chunked by since/until.\n", 1)),
      "chunking with no concurrency bound passed")
for line in ("Platform limit: 31 s of Supabase's 150 s idle timeout at 4,200 production sales (measured on a copy)",
             "Platform limit: runs in 7-day since/until windows, Stripe reads at concurrency 8",
             "Platform limit: does not apply, the route reads one row per request and walks no provider data"):
    check(not limit_rows(PASSING.replace("## Deploy safety\n", "## Deploy safety\n\n" + line + "\n", 1)),
          f"a stated fit failed: {line}")
check(not limit_rows(PASSING, ["site/web/app/menu.tsx", "e2e/replay.spec.ts"]),
      "a PR with no long-running route (or only a replay test) was held to check 5")

# Merge-order waiver (references/testing-strategy.md § A merge order waives evidence-only rows): with Simon's logged
# order the comparison video and screenshot rows print WAIVED, walked by him or not; every other row still fails, and so
# does a posted scenario that did not pass on a visible PR he did not walk; with no order nothing is waived.
def check_merge_word_waiver():
    EVIDENCE_MISSING = ["Verification runs: no posted video", "Verification runs: scenario needs a chapter timestamp (mm:ss)",
                        "Screenshots: no image and no stated no-visible-surface reason",
                        "Test matrix: no Real-environment walk line", "Review threads: 1 unresolved"]
    WALKED = PASSING + "\n**Walked by Simon:** iPhone preview, 9 Dec, every onboarding scenario\n"
    kept, waived = gate.evidence_waiver(EVIDENCE_MISSING, WALKED, True)
    check(waived == EVIDENCE_MISSING[:3] and kept == EVIDENCE_MISSING[3:],
          f"merge-order waiver, walked: waived {waived}, kept {kept}")
    check(gate.evidence_waiver(EVIDENCE_MISSING, WALKED, False) == (EVIDENCE_MISSING, []),
          "merge-order waiver: a PR with no logged order waived evidence")
    check(gate.evidence_waiver(EVIDENCE_MISSING, PASSING, True) == (EVIDENCE_MISSING[3:], EVIDENCE_MISSING[:3]),
          "merge-order waiver: a visible PR he ordered merged but did not walk still demanded the video")
    FAILED = gate.failed_scenarios("| Scenario | Verdict |\n|---|---|\n| Pay | FAIL |\n") if hasattr(gate, "failed_scenarios") else ["?"]
    check(len(FAILED) == 1 and FAILED[0].endswith(": Pay"), f"a failed scenario with no media and no Time column was not found: {FAILED}")
    check(gate.evidence_waiver(FAILED, PASSING, True) == (FAILED, []),
          "merge-order waiver: a posted scenario that failed was waived on a PR he did not walk")
    check(gate.evidence_waiver(FAILED, WALKED, True) == ([], FAILED), "merge-order waiver: his own walk no longer covers it")
    BROKE = gate.failed_scenarios("| Scenario | Kind | Verdict |\n|---|---|---|\n| Pay | CHANGED | FAIL |\n| List | UNCHANGED | FAIL |\n")
    check(len(BROKE) == 2 and gate.evidence_waiver(BROKE, WALKED, True) == (BROKE[1:], BROKE[:1]),
          f"his walk of the change waived a failed regression check: {BROKE}")
    def kept_after(verdict, media=True):
        body = PASSING.replace("| PASS |", f"| {verdict} |")
        if not media:
            body = "\n".join(l for l in body.splitlines() if not re.search(r"<img|<video|!\[|user-attachments", l))
        return [m for m in gate.evidence_waiver(gate.check_body(body, HTML, 0), body, True)[0] if m.split(":")[0] in gate.EVIDENCE_ROWS]
    for media in (True, False):
        left = kept_after("FAIL", media)
        check(len(left) == 1 and "FAILED" in left[0], f"a merge order let a failed scenario pass (media {media}): {left}")
        check(kept_after("BLOCKED", media) == [], f"a merge order still demanded evidence for a scenario not proven (media {media})")
    check(gate.evidence_waiver(EVIDENCE_MISSING,PASSING,{'standard_change':True})==
          (EVIDENCE_MISSING[3:],EVIDENCE_MISSING[:3]),
          'A verified standard-change order did not waive only evidence rows; test/CI/review rows must stay.')
    check(gate.evidence_waiver(FAILED, "```\nWalked by Simon: in a code block only, never\n```\n" + PASSING, True)
          == (FAILED, []), "merge-order waiver: a walk line inside a code fence counted")
    NO_SURFACE_BODY = section(PASSING, "Screenshots", "## Screenshots\n\nNo visible surface. Checked outputs: chat replies "
                                                         "and the admin page on base and head.\n")
    check(gate.evidence_waiver(EVIDENCE_MISSING, NO_SURFACE_BODY, True)[1] == EVIDENCE_MISSING[:3],
          "merge-order waiver: a no-surface PR with a logged order did not waive its evidence rows")


check_merge_word_waiver()

# One current evidence set (references/screenshot-review.md): a body whose follow-up pushes stacked 3 evidence sets
# (each a Verification runs section with its own video, then a Screenshots section) fails, naming the stacking.
EVIDENCE_AT = PASSING.index(RUNS)
ONE_SET = PASSING[EVIDENCE_AT:]
STACKED = PASSING[:EVIDENCE_AT] + "\n".join(ONE_SET.replace("abc1234", sha).replace("1111-1111-1111-111111111111", sha + "-1111-1111")
                                            for sha in ("aaa1111", "bbb2222", "abc1234"))
stacked_rows = gate.check_body(STACKED, HTML, 0)
check(any(m.startswith("Evidence set: 3 Screenshots and 3 Verification runs") for m in stacked_rows),
      f"3 stacked evidence sets passed the one-set row: {stacked_rows}")
check(any(m.startswith("Evidence set: 3 videos") for m in stacked_rows), f"3 stacked videos passed: {stacked_rows}")
check(not [m for m in gate.check_body(PASSING, HTML, 0) if m.startswith("Evidence set")], "one evidence set failed")
# Evidence posted as PR comments beside the body's set fails; minimized ones, other authors and plain review talk pass.
MEDIA_URL = "https://github.com/user-attachments/assets/22222222-2222-2222-2222-222222222222"
COMMENTS = [{"author": "simon", "isMinimized": False, "body": "Screenshots, head ba85802\n\n" + MEDIA_URL},
            {"author": "simon", "isMinimized": False, "body": "Verification run, head ba85802\n\n" + MEDIA_URL},
            {"author": "simon", "isMinimized": True, "body": "Evidence, head 1a98201\n\n" + MEDIA_URL},
            {"author": "reviewer", "isMinimized": False, "body": "Screenshots of the bug I hit\n\n" + MEDIA_URL},
            {"author": "simon", "isMinimized": False, "body": "Looks good, merging after CI."},
            {"author": "simon", "isMinimized": False, "body": "Head 8e46e85. Before and after at phone width\n\n" + MEDIA_URL}]
check(any(m.startswith("Evidence comments: 4 PR comments") for m in gate.check_evidence_comments(COMMENTS, "simon", PASSING)),
      "evidence comments by our agents (one minimized) passed beside the body's set")
check(any(m.startswith("Evidence comments: 1 PR comments") for m in gate.check_evidence_comments(COMMENTS[:1], "simon", "")),
      "an evidence comment passed as a fallback while the body posts no evidence media")
check(gate.check_evidence_comments(COMMENTS[3:5], "simon", PASSING) == [], "another author's evidence or plain talk failed")
check(gate.check_evidence_comments(COMMENTS, {"claude-bot"}, PASSING) == [], "comments by another login counted as ours")
# Every body image carries a width cap (Simon, 15 Dec 2026: "the images shouldn't be full width on mobile").
DESK = '<img src="https://github.com/user-attachments/assets/4" alt="Admin table, desktop">'
check(any(r.startswith("Image widths") and "full width" in r for r in gate.check_image_widths(DESK)),
      "a desktop <img> with no width passed")
check(any("1200 px" in r for r in gate.check_image_widths(DESK.replace("<img ", '<img width="1200" '))),
      "a desktop image wider than 800 px passed")
check(any("Markdown image" in r for r in gate.check_image_widths("![Admin table, desktop](https://h/a.png)")),
      "a Markdown desktop image passed")
check(gate.check_image_widths(DESK.replace("<img ", '<img width="800" ')) == [], "a desktop image at 800 px failed")
check(gate.check_image_widths('<img src="https://h/p" alt="Card, phone">') == [],
      "a phone image doubled check_phone_images' row")
# BEFORE is the PR's original base, recorded once (Simon, 15 Dec 2026: "BEFORE must mean before this PR came about").
BASE_SHA, PR_SHAS = "1a2b3c4d" + "0" * 32, ["9f8e7d6c" + "1" * 32, "5e4d3c2b" + "2" * 32]
PINNED = f"BEFORE is main 1a2b3c4, AFTER is head 5e4d3c2.\n\n<!-- evidence-base: {BASE_SHA} -->\n"
check(gate.check_before_base(PINNED, PR_SHAS) == [], f"BEFORE at the recorded base failed: {gate.check_before_base(PINNED, PR_SHAS)}")
check(any("a commit of this PR" in r for r in gate.check_before_base(PINNED.replace("main 1a2b3c4", "main 9f8e7d6"), PR_SHAS)),
      "a BEFORE shot from an earlier iteration of the PR passed")
check(any("no <!-- evidence-base" in r for r in gate.check_before_base("BEFORE is main 1a2b3c4, AFTER is head 5e4d3c2.", PR_SHAS)),
      "a BEFORE with no recorded evidence-base passed")
check(any("differs from the recorded" in r for r in gate.check_before_base(PINNED.replace("main 1a2b3c4", "main 7777aaa"), PR_SHAS)),
      "a BEFORE re-shot on a later base without a re-pin passed")
check(any("evidence-base 9f8e7d6c" in r for r in gate.check_before_base(PINNED.replace(BASE_SHA, PR_SHAS[0]).replace("main 1a2b3c4", "main 9f8e7d6"), PR_SHAS)),
      "an evidence-base marker naming a PR commit passed")
check(gate.check_before_base("No visible surface: config only.", PR_SHAS) == [], "a body without BEFORE owed an evidence base")
# Port parity (references/planning-and-tracking.md § Port parity): a PR whose title or brief names a port owes a
# ## Parity table, one row per source state with a test and MATCH or a policy-linked CANT. The port-shaped fixture
# mirrors a real Android-port PR body: a before/after ladder table, but no Parity section (10 Dec 2026).
PORT_TITLE = "Android app: WebView host, store billing with a web pay page in the US, the iPhone port (one PR)"
LADDER = ("## The pay ladder, iPhone and Android, step by step\n\n| Step | iPhone | Android before | Android after |\n"
          "| --- | --- | --- | --- |\n| Outside the US | App Store plans | Play plans | Unchanged |\n"
          "| Error copy | Could not load App Store plans | Could not load Google Play plans | Same line |\n\n")
PORT_BODY = PASSING.replace("## Verification runs", LADDER + "## Verification runs", 1)
check("Parity" in rows(gate.check_body(PORT_BODY, HTML, 0, title=PORT_TITLE)),
      "a port PR with no ## Parity section passed the gate")
check("Parity" not in rows(gate.check_body(PORT_BODY, HTML, 0, title="Fix the port lane registry")),
      "a non-port title was held to the Parity section")
check("Parity" in rows(gate.check_body(PASSING, HTML, 0, title="ABC-1 Billing", brief="Build the Android counterpart "
                                                                                      "of the iPhone app.")),
      "a port named only in the ticket or brief did not owe the Parity section")
PARITY = ("## Parity\n\n| State | Source (iPhone) | Port (Android) | Test | Verdict |\n| --- | --- | --- | --- | --- |\n"
          "| Plans load | `ios/Pay.swift:40` | `android/Pay.kt:31` | `PayTest.plansLoad` | MATCH |\n"
          "| Store returns no plans | `ios/Pay.swift:88` | `android/Pay.kt:77` | `PayTest.noPlansRetries` | MATCH |\n"
          "| Alternative billing notice | `ios/Pay.swift:120` | `android/Notice.kt:12` | `NoticeTest.shows` | CANT |\n\n"
          "### Can't match, why\n\n- Alternative billing notice: the store requires its own dialog before an outside "
          "payment, https://support.google.com/googleplay/android-developer/answer/15582165\n\n")
FULL = PORT_BODY.replace("## Verification runs", PARITY + "## Verification runs", 1)
check(gate.check_body(FULL, HTML, 0, title=PORT_TITLE) == [],
      f"a port PR with a full parity table failed: {gate.check_body(FULL, HTML, 0, title=PORT_TITLE)}")
gap = FULL.replace("`PayTest.noPlansRetries` | MATCH", "`PayTest.noPlansRetries` | GAP", 1)
check(any("unexplained gap" in m for m in gate.check_body(gap, HTML, 0, title=PORT_TITLE)), "a GAP parity row passed")
untested = FULL.replace("`PayTest.noPlansRetries`", "none", 1)
check(any("no test" in m for m in gate.check_body(untested, HTML, 0, title=PORT_TITLE)), "a parity row with no test passed")
unlinked = FULL.replace(", https://support.google.com/googleplay/android-developer/answer/15582165", "", 1)
check(any("policy link" in m for m in gate.check_body(unlinked, HTML, 0, title=PORT_TITLE)),
      "a CANT parity row with no policy link passed")
check(any("no state rows" in m for m in gate.check_body(
    FULL.replace(PARITY, PARITY.split("| Plans load")[0] + "\n", 1), HTML, 0, title=PORT_TITLE)),
      "an empty parity table passed")
check(all(gate.PORT_CLAIM.search(t) for t in ("Port iOS to Android", "porting the iPhone app", "Checkout: same as the "
      "iOS app", "Make it like the iPhone app", "the Android counterpart"))
      and not any(gate.PORT_CLAIM.search(t) for t in ("Retry: same as before", "Bump dev port to 3001",
                                                      "Airport codes", "Ported the fix to main")),
      "PORT_CLAIM matched a non-port title or missed a port one")

# Missing, stale, empty, FIX and timed-out results are real failures, independent of other gate rows.
for bad in (None, "", "Claude head abc1234: SHIP", "Claude head abc1234: SHIP\nOpenAI head deadbee: SHIP", "Claude head abc1234: SHIP\nOpenAI: SHIP",
            "Claude head abc1234: SHIP\nOpenAI head abc1234: FIX", "Claude head abc1234: SHIP\nOpenAI head abc1234: EMPTY",
            "Claude head abc1234: SHIP\nOpenAI head abc1234: TIMEOUT"):
    check(gate.check_review(bad, HEAD, dual=True), "missing/stale/failed reviewer passed: " + str(bad))
good = "Claude reader: c head abc1234: SHIP; output: /tmp/c.txt\nOpenAI reader: o head abc1234: SHIP; output: /tmp/o.txt"
check(not gate.check_review(good, HEAD, dual=True), "two current-head SHIPs failed")
check(not gate.check_review('\n'.join(l+'; delta: deadbee..abc1234' for l in good.replace('abc1234','deadbee').splitlines()), HEAD,
                            lambda h: h == 'deadbee', True), "carry ignored")
fallback = "one-provider: Claude unavailable (subscription outage)\nOpenAI reader: a head abc1234: SHIP; output: /tmp/a.txt\nOpenAI reader: b head abc1234: SHIP; output: /tmp/b.txt"
check(not gate.check_review(fallback, HEAD, dual=True), "explicit independent outage reader failed")
check(gate.check_review(fallback.replace('reader: b','reader: a'), HEAD, dual=True), "same outage reader counted twice")
check(gate.check_review(good + '\nReview rounds: full=1 delta=3', HEAD, dual=True), "fourth review round passed")
# His merge order and the round count (24 Dec 2026): all last reads SHIP on this head = no hold; anything open = hold.
many = '\nReview rounds: full=1 delta=3'
rows = gate.check_review(good + many, HEAD, dual=True)
check(gate.evidence_waiver(rows, '', True) == ([], rows), "an ordered PR whose last reads are all SHIP is held by its round count")
check(gate.evidence_waiver(rows, '', False) == (rows, []), "the round count no longer counts without his merge order")
for open_read in (good.replace('o head abc1234: SHIP', 'o head abc1234: FIX'), good.split('\n')[0], good.replace('o head abc1234', 'o head deadbee')):
    rows = gate.check_review(open_read + many, HEAD, dual=True)
    check(rows and gate.evidence_waiver(rows, '', True)[0] == rows, "his order dropped an open review: " + str(rows))
check(not any(m.startswith('Review:') for m in gate.check_body('## Test matrix\nTier: light (copy only)', '', 0)), "light owes a new review")

DEEP_MATCH_CASES = dict.fromkeys((
    'src/auth/login.ts','src/auth.ts','src/AuthGate.ts','src/payment-service.ts','db/migrate.ts',
    'src/webhooks/stripe.ts','src/tenant.ts','ios/App.swift','src/payer-access.ts','src/PayersCard.tsx',
    'src/payout.ts','src/provider-oauth/page.tsx','src/paywalls/card.ts','src/paypal.ts','src/applepay.ts',
    'src/auth0.ts','src/oauth2.ts','src/authn.ts','src/authz.ts','src/subscriber.ts','src/payable.ts'), True)
DEEP_MATCH_CASES.update(dict.fromkeys(('app/(auth)/login/page.tsx', 'app/(billing)/plan/page.tsx', 'src/@auth/page.tsx', 'app/[...nextauth]/route.ts', 'nextauth', 'authenticator', 'authorizer', 'reauth', 'SSOAuth', 'HTTPAuth', 'IAPPurchase', 'SKPaymentQueue', 'wallets', 'checkouts', 'unsubscribe', 'entitled', 'pricelist', 'prepay', 'repayment', 'stripe2', 'stripewebhook', 'autopay', 'checkoutpage', 'paymentsheet', 'purchaser', 'unauthorized', 'repricing'), True))
DEEP_MATCH_CASES.update(dict.fromkeys(('src/webHook.ts','src/checkOut.ts','src/WebHookHandler.ts','src/allowList.ts','src/authorAuth.ts'), True))
DEEP_MATCH_CASES.update(dict.fromkeys(('src/payload.ts','src/author.ts','src/display.ts',
                                     'src/copyright.ts','src/authorship.ts','src/creditor.ts'), False))


def security_paths_contract():
    for path, expected in DEEP_MATCH_CASES.items():
        check(gate.deep_path(path)==expected, 'Deep path classification changed: '+path)
    hook = HOOK.read_text()  # the hook's awk copy of the rule must give the same answer for every path
    words = {k: re.search(r"^"+k+r"='([^']+)'", hook, re.M)[1] for k in ('DEEP_PATH_RE','DEEP_FALSE_WORDS','DEEP_PATH_AWK')}
    seen = subprocess.run(['awk', words['DEEP_PATH_AWK']+'{ print (deep_path($0) ? 1 : 0) }'], input='\n'.join(DEEP_MATCH_CASES)+'\n',
                          env={**os.environ,'DP':words['DEEP_PATH_RE'],'DF':words['DEEP_FALSE_WORDS']}, capture_output=True, text=True)
    check([x == '1' for x in seen.stdout.split()] == list(DEEP_MATCH_CASES.values()), 'the hook and the gate read a path differently: '+seen.stderr)


security_paths_contract()

def stage_completion_contract():
    # Real hook replay: security is required on an auth delta, and opening a skill earns no completed stage.
    with tempfile.TemporaryDirectory(prefix="stage-completion-") as tmp:
        base = Path(tmp)
        for name in ("bin", "stub", "home", "repo"): (base/name).mkdir()
        repo = base/"repo"
        def git_stage(*args):
            return subprocess.run(['git','-C',str(repo),'-c','user.name=test','-c','user.email=test@example.test',*args],
                                  check=True, capture_output=True, text=True).stdout.strip()
        git_stage('init','-q','-b','main')
        (repo/'seed.txt').write_text('seed')
        (repo/'.gitignore').write_text('.context/\n')
        git_stage('add','seed.txt','.gitignore'); git_stage('commit','-qm','seed')
        git_stage('checkout','-qb','topic')
        (repo/'auth.ts').write_text('export const auth = true')
        git_stage('add','auth.ts'); git_stage('commit','-qm','auth')
        env_stage = {**hook_fixture_env(base, 'stage-completion-test'), 'AGENT_DELEGATED_WORKER':'1'}
        def stage_run(*args, payload=None):
            return subprocess.run(['bash',str(HOOK),*args], cwd=repo, env=env_stage,
                                  input=payload, capture_output=True, text=True, timeout=wait_s(25))
        opened = stage_run('skill', payload=json.dumps({'cwd':str(repo), 'session_id':'stage-completion-test',
                              'tool_name':'Skill','tool_input':{'skill':'sk:ship-review'}}))
        status = stage_run('stages','standard','HEAD','topic')
        check('security-review' in status.stdout and 'sk:ship-review' in status.stdout,
              'auth security or opened-only review was accepted: '+status.stdout+status.stderr)
        check(stage_run('receipt','sk:ship-review',str(repo)).returncode == 0, 'legacy Light receipt API changed')
        check('sk:ship-review' in stage_run('stages','standard','HEAD','topic').stdout, 'legacy API supplied new completion credit')
        (repo/'stage-report.md').write_text('SHIP: relative checkout result')
        relative = subprocess.run(['bash',str(HOOK),'receipt','sk:ship-review',str(repo),'SHIP','stage-report.md'],
                                  cwd=base,env=env_stage,capture_output=True,text=True,timeout=wait_s(25))
        check(relative.returncode == 0, 'relative output did not follow its explicit checkout: '+relative.stderr)
        output = base/'stage result.txt'
        output.write_text('SHIP: stage completed')
        check(stage_run('receipt','sk:ship-review',str(repo),'SHIP',str(output)).returncode == 0, 'completed review receipt refused')
        status = stage_run('stages','standard','HEAD','topic')
        check('sk:ship-review' not in status.stdout and 'security-review' in status.stdout,
              'completion did not clear exactly its stage: '+status.stdout+status.stderr)
        check(stage_run('receipt','security-review',str(repo),'SHIP',str(output)).returncode == 0, 'security completion refused')
        status = stage_run('stages','standard','HEAD','topic')
        check('security-review' not in status.stdout, 'security completion did not clear stage: '+status.stdout+status.stderr)
        empty = base/'empty.txt'; empty.touch()
        check(stage_run('receipt','sk:ship-review',str(repo),'PASS',str(empty)).returncode != 0, 'empty output earned a receipt')
        check(stage_run('receipt','sk:ship-review',str(repo),'PASS',str(base)).returncode != 0, 'directory earned a result receipt')
        stage_run('receipt','sk:ship-review',str(repo),'FIX',str(output))
        check('sk:ship-review' in stage_run('stages','standard','HEAD','topic').stdout, 'later FIX left an earlier SHIP valid')
        stage_run('skill',payload=json.dumps({'cwd':str(repo),'session_id':'stage-completion-test',
                  'tool_name':'Skill','tool_input':{'skill':'sk:ship-review'}}))
        check('sk:ship-review' in stage_run('stages','standard','HEAD','topic').stdout, 'OPENED erased a completed FIX')
        stage_run('receipt','sk:ship-review',str(repo),'SHIP',str(output))
        output.unlink()
        check('sk:ship-review' not in stage_run('stages','standard','HEAD','topic').stdout, 'scratch cleanup destroyed durable evidence')
        opened_again = stage_run('skill',payload=json.dumps({'cwd':str(repo),'session_id':'stage-completion-test',
                       'tool_name':'Skill','tool_input':{'skill':'sk:ship-review'}}))
        check('sk:ship-review' not in stage_run('stages','standard','HEAD','topic').stdout, 'OPENED replaced a completed SHIP')
        import shutil
        moved_base = base/'moved'; moved_base.mkdir()
        for name in ('bin','stub','home'): (moved_base/name).mkdir()
        subprocess.run(['git','clone','--no-hardlinks','-q',str(repo),str(moved_base/'repo')],check=True,capture_output=True)
        subprocess.run(['git','-C',str(moved_base/'repo'),'symbolic-ref','refs/remotes/origin/HEAD','refs/remotes/origin/main'],check=True,capture_output=True)
        shutil.copytree(repo/'.context',moved_base/'repo/.context')
        moved_env = hook_fixture_env(moved_base,'moved-stage-proof')
        def moved_status():
            return subprocess.run(['bash',str(HOOK),'stages','standard','HEAD','topic'],cwd=moved_base/'repo',
                                  env=moved_env,capture_output=True,text=True,timeout=wait_s(25))
        check('sk:ship-review' not in moved_status().stdout, 'moving ledger and sibling results to a landing host lost proof')
        proof = [line.split() for line in (repo/'.context/worker-ship-evidence.md').read_text().splitlines()
                 if line.startswith('receipt: sk:ship-review ') and ' SHIP ' in line][-1]
        relocated = moved_base/'repo/.context'/proof[5]
        check(relocated.is_file() and relocated.stat().st_size == int(proof[6]), 'durable result size/path was not copied')
        content = relocated.read_bytes()
        damaged = bytes([content[0]^1])+content[1:]
        relocated.write_bytes(damaged)
        check('sk:ship-review' in moved_status().stdout, 'same-size damaged result passed its sha256')
        relocated.write_bytes(content)
        check(relocated.is_file(), 'fixture result vanished before exact cleanup')
        relocated.unlink()
        check('sk:ship-review' in moved_status().stdout, 'ledger-only handoff passed without the saved output')
        git_stage('checkout','-qb','ordinary','main')
        (repo/'author.ts').write_text('export const author = true')
        git_stage('add','author.ts'); git_stage('commit','-qm','author')
        check('security-review' not in stage_run('stages','standard','HEAD','ordinary').stdout, 'author requires security')
        check('security-review' not in stage_run('stages','light',git_stage('rev-parse','topic'),'topic').stdout, 'local Light checkout gained PR-only security requirements')


stage_completion_contract()


def result_format_cutoff_contract():
    # One fixed line per reader for new PRs; pre-publication PRs receive notes rather than a new format failure.
    check(gate.is_light('Tier: light (four line bot fix)', ('ops/sre-agent/manifest.json',)), 'small monitoring fix left Light')
    old = '2000-01-01T00:00:00Z'; new = '2100-01-01T00:00:00Z'
    for created, count in ((old,0),(new,3)):
        kept, notes = gate.result_rollout(['Review: missing canonical reader line', 'Test matrix: fixed form: open GAP rows',
                                          'Test matrix: fixed form: NEEDS-DRIVING row has no named owner'], created, 1700000000,1700000000)
        check(len(kept)==count and len(notes)==3-count, 'format migration changed the wrong generation')
    kept, notes = gate.result_rollout(['Deploy safety: missing rollback'], old,1700000000,1700000000)
    check(kept and not notes, 'format migration waived an existing safety check')
    check(gate.result_required('invalid',epoch=1700000000), 'unknown PR date invented grandfathering')
    for prose in ('OpenAI and Claude both read abc1234: SHIP', 'Claude says ship; OpenAI FIX'):
        check(gate.check_review(prose,HEAD,dual=True), 'free prose supplied a canonical result')

    check(not gate.check_matrix_gaps('Matrix: covered=0 gap=0 needs-driving=1 skipped=0\n| Feature | Verdict | Owner |\n|---|---|---|\n| walk | NEEDS-DRIVING | driver-7 |'),
          'a named Owner column was rejected')
    check(gate.check_matrix_gaps('Matrix: covered=0 gap=0 needs-driving=1 skipped=0\n| Feature | Verdict | Owner |\n|---|---|---|\n| walk | NEEDS-DRIVING | TBD |'),
          'an unnamed Owner column passed')


result_format_cutoff_contract()


def completion_cutoff_contract():
    # Existing-PR receipt migration is a note, never an agent-supplied flag or an unpinned waiver.
    hook_text = HOOK.read_text()
    policy_fn = hook_text[hook_text.index('completion_required() {'):hook_text.index('# stage_status TIER SHA')]
    status_fn = hook_text[hook_text.index('stage_status() {'):hook_text.index('# missing_stages TIER SHA')]
    with tempfile.TemporaryDirectory(prefix='completion-cutoff-') as tmp:
        ledger = Path(tmp)/'evidence.md'; ledger.touch()
        sha = 'a'*40
        shell = ("CFG_ROOT=.; LEDGER=$1; LIGHT_WAIVED=; "
                 "open_pr() { repo=acme/app; num=7; }; "
                 "python3() { printf '%s\\n' \"$POLICY\"; }; "
                 "tier_stages() { echo sk:ship-review; }; "
                 "security_stage_required() { return 1; }; carriable_heads() { :; }; "
                 "sha_match() { [ \"$1\" = \"$2\" ]; }; "
                 "receipt_pairs() { echo sk:ship-review "+sha+" topic OPENED -; }; receipt_sources() { receipt_pairs; };\n"
                 +policy_fn+status_fn+'\nstage_status standard '+sha+' topic')
        for policy, legacy in ((f'LEGACY_COMPLETION:acme/app#7@{sha}', True),
                               ('LEGACY_COMPLETION:acme/app#7@'+'b'*40,False), ('required',False)):
            result = subprocess.run(['bash','-c',shell,'cutoff',str(ledger)],capture_output=True,text=True,
                                    env={**os.environ,'POLICY':policy},timeout=wait_s(5))
            check(result.returncode == 0 and (('sk:ship-review' not in result.stdout) == legacy),
                  'completion cutoff accepted the wrong generation: '+result.stdout+result.stderr)
            check(('existing PR' in result.stderr)==legacy, 'legacy completion emitted no migration note')


completion_cutoff_contract()


def review_results_contract():
    sha = HEAD
    c = 'Claude reader: a head abc1234: SHIP; output: /tmp/a.txt'
    o = 'OpenAI reader: b head abc1234: SHIP; output: /tmp/b.txt'
    bad = c.replace('SHIP','FIX')
    kept, notes = gate.result_rollout(gate.check_review(bad+'\n'+o,sha,dual=True),
                                     '2000-01-01T00:00:00Z',1700000000,1700000000)
    check(kept and not notes, 'format migration hid an explicit current-head blocking result')
    check(gate.check_review(bad+'\n'+c.replace('reader: a','reader: another')+'\n'+o,sha,dual=True),
          'a different reader SHIP hid an open FIX')
    check(gate.check_review(c+'\n'+o.replace('SHIP','FIX'),sha,dual=False),
          'a non-dual review ignored another provider FIX')
    check(not gate.check_review(bad+'\n'+c+'\n'+o,sha,dual=True), 'same-reader recheck did not close its FIX')
    for verdict in ('FAIL','BLOCKED'):
        check(gate.check_review(c+'\n'+o.replace('SHIP',verdict),sha,dual=False), 'blocking result was ignored: '+verdict)
    check(gate.check_review(bad.replace('abc1234','deadbee')+'\n'+o,sha,lambda _:True,dual=True),
          'a carried open FIX was ignored')
    for text in (None,'',c,c+'\n'+o.replace('abc1234','deadbee'),c+'\n'+o.replace('SHIP','EMPTY'),
                 c+'\n'+o.replace('SHIP','TIMEOUT'),c+'\n'+o.replace('SHIP','FIX')):
        check(gate.check_review(text,sha,dual=True), 'missing/stale/empty/FIX reviewer passed')
    check(not gate.check_review(c+'\n'+o,sha,dual=True), 'two completed independent providers failed')
    check(gate.check_review('```\n'+c+'\n'+o+'\n```',sha,dual=True), 'quoted example supplied completed review evidence')


def security_cutoff_contract():
    check(not gate.result_required('2000-01-01T00:00:00Z','SECURITY_RESULT_SCHEMA=1','hooks/intent-ledger.sh',1700000000),
          'already-open security PR did not retain its stages')
    check(gate.result_required('2100-01-01T00:00:00Z','SECURITY_RESULT_SCHEMA=1','hooks/intent-ledger.sh',1700000000),
          'new security PR skipped its required stage')
    source = HOOK.read_text()
    fn = source[source.index('security_stage_required() {'):source.index('# stage_status TIER SHA')]
    # Exclude following receipt-output helpers: this case isolates the native cutoff wrapper.
    fn = fn.split('# Durable output bytes')[0]
    sha='a'*40
    shell = ('CFG_ROOT=.; open_pr() { repo=acme/app; num=7; }; security_required() { return 0; }; '
             'python3() { printf \'%s\\n\' "$POLICY"; };\n'+fn+
             '\nif security_stage_required '+sha+' topic; then echo required; else echo legacy; fi')
    for policy,legacy in ((f'LEGACY_SECURITY:acme/app#7@{sha}',True),('required',False),
                          ('LEGACY_SECURITY:acme/app#7@'+'b'*40,False)):
        result = subprocess.run(['bash','-c',shell],capture_output=True,text=True,
                                env={**os.environ,'POLICY':policy},timeout=wait_s(5))
        check(result.returncode == 0 and ('legacy' in result.stdout)==legacy,
              'security cutoff applied to the wrong generation: '+result.stdout+result.stderr)
        check(('existing PR' in result.stderr)==legacy, 'already-open security PR had no migration note')


def completion_results_contract():
    check(gate.check_matrix_gaps('1 GAP, 0 NEEDS-DRIVING'), 'open GAP passed')
    check(gate.check_matrix_gaps('0 GAP, 1 NEEDS-DRIVING\n| walk | NEEDS-DRIVING | owner: TBD |'),
          'unowned walk passed')
    check(not gate.check_matrix_gaps('Matrix: covered=0 gap=0 needs-driving=1 skipped=0\n| Feature | Verdict | Owner |\n|---|---|---|\n| walk | NEEDS-DRIVING | driver-7 |'),
          'named driver was rejected')


review_results_contract()
security_cutoff_contract()
completion_results_contract()


def review_second_read_contract():
    c='Claude reader: a head abc1234: SHIP; output: c.md'
    o='OpenAI reader: b head abc1234: SHIP; output: o.md'
    for suffix in (c.replace('SHIP','TIMEOUT'),c.replace('abc1234','deadbee')):
        check(gate.check_review(c.replace('abc1234','deadbee').replace('SHIP','FIX')+'\n'+suffix+'\n'+o,HEAD,dual=True),
              'open older FIX disappeared without a valid same-reader recheck')
    check(not gate.check_review(c.replace('abc1234','deadbee').replace('SHIP','FIX')+'\n'+c+'\n'+o,HEAD,dual=True),
          'same-reader completed recheck did not clear older FIX')
    check(gate.check_review(c.replace('reader: a','reader: a__b').replace('SHIP','FIX')+'\n'+c.replace('reader: a','reader: ab')+'\n'+o,HEAD,dual=True), 'Markdown stripping merged two distinct reader IDs')
    formatted='- **Claude reader:** a head `abc1234`: SHIP; output: `c.md`\n* **OpenAI reader:** b head `abc1234`: SHIP; output: `o.md`'
    check(not gate.check_review(formatted,HEAD,dual=True),'ordinary Markdown result formatting refused')
    for bad in (c.replace('SHIP','FIX').split('; output:')[0],'- '+c.replace('SHIP','FIX'),c.replace('c.md','timed out'),c.replace('c.md','<saved report path>'),
                'Claude reader: a SHIP',c+'\nReview rounds: full=2, delta=9'):
        check(gate.check_review(bad+'\n'+o,HEAD,dual=True),'malformed/negative result passed: '+bad)
    fallback='one-provider: Codex unavailable (quota (subscription reset))\n'+c+'\n'+c.replace('reader: a','reader: fresh')
    check(not gate.check_review(fallback,HEAD,dual=True),'Codex outage alias or nested reason refused')
    check(not gate.check_review(c+'\n'+o+'\nReview rounds: full=1, delta=2',HEAD,dual=True),'bounded comma round line refused')
    check(not gate.check_review(c.replace('SHIP','FIX').split('; output:')[0]+'\n'+c+'\n'+o,HEAD,dual=True),
          'a completed same-reader recheck could not clear a negative without output')


def sensitive_tier_contract():
    import contextlib,io
    old='2000-01-01T00:00:00Z';new='2100-01-01T00:00:00Z';sha='a'*40
    for path in ('src/auth.ts','db/row.ts','src/tenant.ts'):
        check(gate.is_light('Tier: light (four lines)',(path,),sensitive=False),'existing sensitive Light PR was promoted')
        check(not gate.is_light('Tier: light (four lines)',(path,),sensitive=True),'new sensitive Light PR escaped Standard')
    check(gate.is_light('Tier: light (four lines)',('ops/sre-agent/manifest.json',)),'monitoring-only fix left Light')
    for created,wanted in ((old,'LEGACY'),(new,'NEW')):
        record={'number':7,'state':'open','head':{'sha':'b'*40},'created_at':created}
        with patch.object(gate,'gh',return_value=record),patch.object(gate,'result_required',return_value=created==new), \
             patch.object(sys,'argv',['gate','--repo','acme/app','--pr','7','--generation-policy']),contextlib.redirect_stdout(io.StringIO()) as out:
            rc=gate.main()
        check(rc==0 and out.getvalue().strip()==f'GENERATION_{wanted}:acme/app#7','native PR generation changed with local head')
    hook=HOOK.read_text();fn=hook[hook.index('effective_tier() {'):hook.index('# stage_status TIER SHA')]
    shell='CFG_ROOT=.; open_pr() { repo=acme/app; num=7; }; security_required() { return 0; }; python3() { echo "$POLICY"; };\n'+fn+'\neffective_tier light '+sha+' topic'
    for policy,wanted in ((f'GENERATION_LEGACY:acme/app#7','light'),(f'GENERATION_NEW:acme/app#7','standard'),('GENERATION_LEGACY:acme/app#8','standard'),('', 'standard')):
        result=subprocess.run(['bash','-c',shell],capture_output=True,text=True,env={**os.environ,'POLICY':policy})
        check(result.returncode==0 and result.stdout==wanted,'hook did not share native exact-head tier result: '+result.stdout+result.stderr)


    for definition,wanted in (('open_pr() { repo=acme/app; num=; };','light'),
                              ('open_pr() { repo=; num=; };','light'),
                              ('open_pr() { return 1; };','standard')):
        local_shell='CFG_ROOT=.; '+definition+' security_required() { return 0; };\n'+fn+'\neffective_tier light '+sha+' topic'
        result=subprocess.run(['bash','-c',local_shell],capture_output=True,text=True)
        check(result.returncode==0 and result.stdout==wanted,'confirmed absence/failed native lookup tier confused: '+result.stdout+result.stderr)


    for definition,wanted in (('open_pr() { repo=; num=; };','light'),
                              ('open_pr() { repo=acme/app; num=; };','standard')):
        local_shell='CFG_ROOT=.; '+definition+' security_required() { return 0; };\n'+fn+'\neffective_tier light '+sha
        result=subprocess.run(['bash','-c',local_shell],capture_output=True,text=True)
        check(result.returncode==0 and result.stdout==wanted,'branchless non-GitHub scope confused with unknown GitHub PR: '+result.stdout+result.stderr)


def security_history_contract():
    with tempfile.TemporaryDirectory(prefix='security-history-') as tmp:
        base=Path(tmp)
        for name in ('bin','stub','home','repo'):(base/name).mkdir()
        repo=base/'repo';env=hook_fixture_env(base,'security-history')
        def git(*args):return subprocess.check_output(['git','-C',str(repo),'-c','user.name=test','-c','user.email=test@example.test',*args],text=True,stderr=subprocess.DEVNULL).strip()
        git('init','-q','-b','main');(repo/'.gitignore').write_text('.context/\n');(repo/'src/auth').mkdir(parents=True);(repo/'src/auth/gate.ts').write_text('auth')
        git('add','.');git('commit','-qm','seed');git('checkout','-qb','topic');git('mv','src/auth/gate.ts','src/gate.ts');git('commit','-qm','rename')
        opened=subprocess.run(['bash',str(HOOK),'receipt','sk:ship-review',str(repo)],cwd=repo,env=env,capture_output=True,text=True)
        check(opened.returncode==0,'security history fixture has no opened ledger: '+opened.stderr)
        result=subprocess.run(['bash',str(HOOK),'stages','standard','HEAD','topic'],cwd=repo,env=env,capture_output=True,text=True)
        check('security-review' in result.stdout,'renaming out of auth hid its original sensitive path')
        git('branch','-D','main');(repo/'author.ts').write_text('author');git('add','.');git('commit','-qm','ordinary last commit')
        result=subprocess.run(['bash',str(HOOK),'stages','standard','HEAD','topic'],cwd=repo,env=env,capture_output=True,text=True)
        check('security-review' in result.stdout,'unknown base read only the ordinary final commit')


def completion_second_read_contract():
    # Merge worker and landing evidence by heading time; OPENED cannot replace either verdict.
    hook=HOOK.read_text();fn=hook[hook.index('receipt_pairs() {'):hook.index('receipt_sources() {')]
    with tempfile.TemporaryDirectory(prefix='merged-receipts-') as tmp:
        base=Path(tmp);worker=base/'worker.md';parent=base/'parent.md';sha='a'*40
        def entry(at,verdict):return f'## 2026-12-23T10:00:{at}Z · receipt\n\nreceipt: sk:ship-review topic {sha} {verdict} stage-results/a.result 1 a\n'
        worker.write_text(entry('00','FIX'));parent.write_text(entry('01','SHIP'))
        cmd=fn+'\nreceipt_pairs "$1" "$2"'
        def pairs():return subprocess.check_output(['bash','-c',cmd,'receipts',str(worker),str(parent)],text=True)
        check(' SHIP ' in pairs() and ' FIX ' not in pairs(),'landing recheck could not clear worker FIX')
        parent.write_text(entry('01','SHIP')+entry('02','OPENED'))
        check(' SHIP ' in pairs(),'later OPENED erased merged completed verdict')
        parent.write_text(entry('01','SHIP')+'## 2026-12-23T11:00:00Z · ask\n\n````\n```\n'+entry('59','FIX')+'````\n')
        check(' SHIP ' in pairs() and ' FIX ' not in pairs(),'nested quoted receipt forged a blocking result')
        worker.write_text(entry('03','FIX'))
        check(' FIX ' in pairs() and ' SHIP ' not in pairs(),'later worker FIX did not replace landing SHIP')
    status=hook[hook.index('stage_status() {'):hook.index('# missing_stages TIER SHA')]
    k1='1'*40;k2='2'*40;k3='3'*40
    setup='LIGHT_WAIVED=; tier_stages() { echo sk:ship-review; }; completion_required() { return 0; }; security_stage_required() { return 1; }; receipt_output_valid() { return 0; }; sha_match() { [ "$1" = "$2" ]; }; carriable_heads() { echo '+k1+' '+k2+'; }; '
    for verdict,wanted in (('SHIP',False),('FIX',True)):
        rows=f'sk:ship-review {k2} topic {verdict} result 1 a 2\nsk:ship-review {k1} topic FIX result 1 a 1'
        shell=setup+'receipt_sources() { printf \'%s\n\' "$ROWS"; };\n'+status+'\nstage_status standard '+k3+' topic'
        result=subprocess.run(['bash','-c',shell],env={**os.environ,'ROWS':rows},capture_output=True,text=True)
        check(result.returncode==0 and ('sk:ship-review' in result.stdout)==wanted,'newest finished carry did not decide: '+result.stdout+result.stderr)
    for text in ('COVERED 12 GAP 0 NEEDS-DRIVING 0 SKIPPED 0',
                 '| COVERED | GAP | NEEDS-DRIVING | SKIPPED |\n|---|---|---|---|\n|12|0|0|0|',
                 '| Verdict | Count |\n|---|---|\n|GAP|0|\n|NEEDS-DRIVING|0|',
                 '| Case | Verdict | Evidence |\n|---|---|---|\n| gap explanation | COVERED | text with GAP |'):
        if '| gap explanation |' in text:
            text='Matrix: covered=1 gap=0 needs-driving=0 skipped=0\n'+text
            check(not gate.check_matrix_gaps(text),'Verdict-only fixed matrix was refused')
        else:
            check(gate.check_matrix_gaps(text),'non-fixed matrix unexpectedly passed: '+text)
    for verdict in ('**GAP**','GAP: no test'):
        text='COVERED 12 GAP 0 NEEDS-DRIVING 0 SKIPPED 0\n| Case | Verdict |\n|---|---|\n| test | '+verdict+' |'
        check(gate.check_matrix_gaps(text),'open Verdict-cell GAP passed')
    text='GAP 0 NEEDS-DRIVING 1\n| Case | Verdict | Owner |\n|---|---|---|\n| walk | NEEDS-DRIVING | nobody yet |'
    check(gate.check_matrix_gaps(text),'nobody yet counted as named owner')


review_second_read_contract()
sensitive_tier_contract()
security_history_contract()
completion_second_read_contract()


def light_pass_transition_contract():
    # A local Light PASS is real local proof, not a pass for a future new-generation PR.
    with tempfile.TemporaryDirectory(prefix='light-pr-transition-') as tmp:
        base=Path(tmp)
        for name in ('bin','stub','home','repo'):(base/name).mkdir()
        repo=base/'repo';stub=base/'stub';(base/'bin/gh').write_text(STUB);(base/'bin/gh').chmod(0o755)
        env=hook_fixture_env(base,'light-pr-transition')
        def git(*args):return subprocess.check_output(['git','-C',str(repo),'-c','user.name=test','-c','user.email=test@example.test',*args],text=True,stderr=subprocess.DEVNULL).strip()
        git('init','-q','-b','feature/x');(repo/'.gitignore').write_text('.context/\n');(repo/'seed').write_text('seed')
        git('add','.');git('commit','-qm','seed');git('remote','add','origin','https://github.com/example-org/example-repo.git')
        fixture_product_plan(repo,stub,git)
        (repo/'auth.ts').write_text('auth');git('add','auth.ts');git('commit','-qm','sensitive delta');head=git('rev-parse','HEAD')
        proof=repo/'.context/feature-criteria-proof.json';record=json.loads(proof.read_text());record['head']=head;proof.write_text(json.dumps(record))
        def hook(*args):return subprocess.run(['bash',str(HOOK),*args],cwd=repo,env=env,capture_output=True,text=True,timeout=wait_s(30))
        output=base/'light.result';output.write_text('PASS: local Light stage')
        serve(stub,None,prs=())
        for stage in hook('stages','light').stdout.split():
            check(hook('receipt',stage,str(repo),'PASS',str(output)).returncode==0,'local Light receipt failed')
        before=hook('gate','feature/x',head,'PASS','light','local fixture; skipped: matrix')
        check(before.returncode==0,'confirmed no-PR local Light pass refused: '+before.stdout+before.stderr)
        ledger=repo/'.context/intent-ledger.md';prior=ledger.read_text().count('gate: ')
        serve(stub,PASSING,head=head)
        opened=json.loads((stub/'pull.json').read_text());opened['created_at']='2101-01-01T00:00:00Z';(stub/'pull.json').write_text(json.dumps(opened))
        after=hook('gate','feature/x',head,'PASS','light','All stages ran; new PR')
        check(after.returncode!=0 and 'sk:ship-review' in after.stderr and 'Not run:' in after.stderr,
              'pre-PR Light pass hid new Standard stages: '+after.stdout+after.stderr)
        check(ledger.read_text().count('gate: ')==prior,'failed upgraded gate wrote a new PASS')
        serve(stub,None,prs=None)
        unknown=hook('gate','feature/x',head,'PASS','light','All stages ran; lookup unavailable')
        check(unknown.returncode!=0 and 'sk:ship-review' in unknown.stderr,'failed lookup pretended to be confirmed no-PR')


light_pass_transition_contract()


def third_read_contract():
    import contextlib, io
    c='Claude reader: alpha head abc1234: SHIP; output: c.md'
    o='OpenAI reader: beta head abc1234: SHIP; output: o.md'
    for name in ('timeout-retry-review.md','empty-state.md'):
        check(not gate.check_review(c.replace('c.md',name)+'\n'+o,HEAD,dual=True), 'third: valid output path rejected: '+name)
    for word in ('timeout','empty','skipped','timed out'):
        check(gate.check_review(c.replace('c.md',word)+'\n'+o,HEAD,dual=True), 'third: placeholder output passed: '+word)
    for fmt in ('> {}','- [ ] {}','| {} |','*{}*','{}'):
        for verdict in ('FIX','FAIL','BLOCKED'):
            line=fmt.format(c.replace('SHIP',verdict))
            if fmt=='{}':line=line.replace('reader: ','reader:  ')
            check(gate.check_review(c+'\n'+o+'\n'+line,HEAD,dual=True),'third: formatted blocking reader passed: '+line)
    for fmt in ('> {}','- [ ] {}','| {} |','*{}*','_{}_'):
        check(not gate.check_review(fmt.format(c.replace('reader: ','reader:  '))+'\n'+o,HEAD,dual=True),'third: formatted completed reader refused: '+fmt)
    check(gate.check_review(c.replace('alpha','alpha_').replace('SHIP','FIX')+'\n'+c+'\n'+o,HEAD,dual=True),'third: opaque reader ID suffix was lost')
    check(not gate.check_review(c+'\n'+o,HEAD,dual=True),'third: documented review refused')
    kept,notes=gate.result_rollout(gate.check_review(None,HEAD,dual=True),'2000-01-01T00:00:00Z',1700000000,1700000000)
    check(not kept and notes,'third: pre-publication body did not receive notes only')
    for heading in ('Result','Status','Coverage','Final verdict','Verdict (head abc1234)'):
        for verdict in ('GAP','⚠ GAP','open GAP','⚠ open GAP'):
            text='| Case | '+heading+' | Evidence |\n|---|---|---|\n| x | '+verdict+r' | one \| two'
            check(gate.check_matrix_gaps(text),'third: open result passed: '+text)
    check(gate.check_matrix_gaps('| Tier | COVERED | GAP |\n|---|---|---|\n| Standard | 5 | 2 |'),'third: mixed count header lost GAP')
    for owner in ('TBC','TODO','later','to be decided','no owner','---','???'):
        text='| Case | Status | Owner |\n|---|---|---|\n| x | NEEDS-DRIVING | '+owner+' |'
        check(gate.check_matrix_gaps(text),'third: owner placeholder passed: '+owner)
    for text in ('5 COVERED 0 GAP 2 SKIPPED','5 COVERED\n0 GAP\n2 SKIPPED',
                 'COVERED 5 GAP 0 SKIPPED 2','COVERED 5\nGAP 0\nSKIPPED 2'):
        check(gate.check_matrix_gaps(text),'non-fixed summary was accepted: '+text)
    for path in ('docs/authoring.md','tests/auth.test.ts'):
        seen=[]
        with patch.object(gate,'check_review',side_effect=lambda *args:seen.append(args[3]) or []):
            gate.check_body('## Test matrix\nTier: standard\n## Review\n'+c,'',0,changed=[path])
        check(seen==[False],'third: docs/tests required both providers: '+path)
    sha='a'*40
    record={'number':7,'state':'open','head':{'sha':'b'*40},'created_at':'2000-01-01T00:00:00Z'}
    with patch.object(gate,'gh',return_value=record),patch.object(gate,'result_required',return_value=False), \
         patch.object(sys,'argv',['gate','--repo','acme/app','--pr','7','--generation-policy']),contextlib.redirect_stdout(io.StringIO()) as out:
        try: rc=gate.main()
        except SystemExit as error: rc=error.code
    check(rc==0 and out.getvalue().strip()=='GENERATION_LEGACY:acme/app#7','third: unpushed head lost native PR opening generation')
    hook=HOOK.read_text()
    fn=hook[hook.index('effective_tier() {'):hook.index('# stage_status TIER SHA')]
    shell='CFG_ROOT=.; open_pr() { repo=acme/app; num=7; }; security_required() { return 0; }; python3() { echo GENERATION_LEGACY:acme/app#7; };\n'+fn+'\neffective_tier light '+sha+' topic'
    result=subprocess.run(['bash','-c',shell],capture_output=True,text=True)
    check(result.stdout=='light' and 'note:' in result.stderr,'third: old PR with local sensitive commit upgraded')
    shell=shell.replace('echo GENERATION_LEGACY:','echo GENERATION_NEW:')
    result=subprocess.run(['bash','-c',shell],capture_output=True,text=True)
    check(result.stdout=='standard' and 'sensitive path' in result.stderr,'third: tier change omitted its reason')
    sec=hook[hook.index('security_required() {'):hook.index('# commit_weight DIR')]
    definitions=hook[hook.index("NOT_PRODUCT_RE="):hook.index('CARRY_DIR=')]
    prefix=definitions+'pr_delta_base() { DIFF_BASE=main; }; CARRY_BASES=main; load_bases() { :; }; git() { case "$*" in *merge-base*) echo base;; *) printf "src/é/auth.ts\\n";; esac; }; '
    result=subprocess.run(['bash','-c',prefix+sec+'\nsecurity_required '+sha],capture_output=True,text=True)
    check(result.returncode==0,'third: non-ASCII sensitive path skipped security')
    # Force a real awk failure, independently of locale availability on Linux.
    result=subprocess.run(['bash','-c',prefix+'awk() { return 2; }; '+sec+'\nsecurity_required '+sha],capture_output=True,text=True)
    check(result.returncode==0,'third: awk error skipped security')
    with tempfile.TemporaryDirectory(prefix='review-carry-third-') as tmp:
        base=Path(tmp);repo=base/'repo';repo.mkdir()
        env={**os.environ,'AGENT_HOME':str(ROOT),'AGENT_DELEGATED_WORKER':'1','AGENT_INTENT_LEDGER':'on','HOME':str(base/'home'),
             'CLAUDE_PROJECT_DIR':str(repo),'CLAUDE_CODE_SESSION_ID':'carry-reader','AGENT_SESSION_ROOT_DIR':str(base/'roots')}
        (base/'home').mkdir()
        def git(*args):return subprocess.check_output(['git','-C',str(repo),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',*args],text=True,stderr=subprocess.DEVNULL).strip()
        git('init','-q','-b','main');(repo/'.git/info/exclude').write_text('.context/\n');(repo/'view.ts').write_text('one\n');git('add','.');git('commit','-qm','base')
        base_head=git('rev-parse','HEAD');git('checkout','-qb','topic');(repo/'view.ts').write_text('one\ntwo\n');git('commit','-qam','feature');old=git('rev-parse','HEAD')
        opened=subprocess.run(['bash',str(HOOK),'receipt','sk:ship-review',str(repo)],cwd=repo,env=env,capture_output=True,text=True)
        check(opened.returncode==0,'carry fixture receipt failed: '+opened.stderr)
        (repo/'view.ts').write_text('one\ntwo\nthree\n');git('commit','-qam','small follow-up');head=git('rev-parse','HEAD')
        with patch.dict(os.environ,env):
            carry=gate.review_carry_for(head,repo)
            check(carry(old),'third: one-line review follow-up did not use receipt carry')
            check(not carry(base_head),'fixed: base commit was accepted as this PR review')
            delta=f'; delta: {old}..{head}'
            check(not gate.check_review(c.replace('abc1234',old)+delta+'\n'+o.replace('abc1234',old)+delta,head,carry,True),'third: carried review lines requested a new round')
            ledger=repo/'.context/worker-ship-evidence.md'
            if not ledger.is_file():
                check(False,'fixed: carry fixture has no ledger: '+opened.stdout+opened.stderr);return
            ledger.write_text(ledger.read_text().replace(' topic ', ' elsewhere '))
            check(not gate.review_carry_for(head,repo)(old),'fixed: another branch receipt carried review')
            (repo/'auth.ts').write_text('access\n');git('add','.');git('commit','-qm','sensitive');head=git('rev-parse','HEAD')
            check(not gate.review_carry_for(head,repo)(old),'third: sensitive delta carried review')
    with tempfile.TemporaryDirectory(prefix='receipt-bytes-third-') as tmp:
        ledger=Path(tmp)/'evidence.md'
        ledger.write_bytes(b'broken \xff\n## 2026-12-23T10:00:00Z \xc2\xb7 receipt\n\nreceipt: sk:ship-review topic '+sha.encode()+b' SHIP result 1 a\n')
        pairs=hook[hook.index('receipt_pairs() {'):hook.index('receipt_sources() {')]
        result=subprocess.run(['bash','-c',pairs+'\nreceipt_pairs "$1"','bytes',str(ledger)],capture_output=True,text=True)
        check(result.returncode==0 and ' SHIP ' in result.stdout,'third: damaged receipt bytes abort reader')


third_read_contract()

def fixed_form_contract():
    matrix='Matrix: covered=2 gap=0 needs-driving=1 skipped=1\n| Case | Verdict | Owner | Evidence |\n|---|---|---|---|\n| Gap | COVERED | | passed |\n| Open gap | COVERED | | needs-driving earlier, driven on abc |\n| Walk | NEEDS-DRIVING | driver-7 | pending |\n| Device | SKIPPED | | no device |'
    check(not gate.check_matrix_gaps(matrix),'fixed: documented exact matrix refused')
    for prefix in ('- ','**','`'):
        decorated=matrix.splitlines();decorated[0]=prefix+decorated[0]+(prefix if prefix!='- ' else '')
        check(not gate.check_matrix_gaps('\n'.join(decorated)),'fixed: summary Markdown refused')
    wrong=('Counts: 5 COVERED, 1 GAP','- 5 COVERED, 1 GAP','Tier: standard. 5 COVERED, 1 GAP',
           '5 COVERED | 1 GAP | ...','COVERED: 5 | GAP: 0 | NEEDS-DRIVING: 0',
           '| Result | Rows |\n|---|---|\n| GAP | 0 |')
    for summary in wrong:
        errors=gate.check_matrix_gaps(summary+'\n'+matrix.split('\n',1)[1])
        check(errors and 'Matrix: covered=5 gap=0 needs-driving=1 skipped=2' in errors[0] and '| Case | Verdict | Owner | Fails without the change | Evidence |' in errors[0], 'fixed: alternate summary accepted or copy form missing: '+summary)
    for change in (matrix+'\n'+matrix.splitlines()[0],matrix.replace('covered=2','covered=3'),matrix.replace('Verdict','Result'),matrix.replace('COVERED','DONE',1),matrix.replace('|---|---|---|---|','')):
        check(gate.check_matrix_gaps(change),'fixed: duplicated/invalid/mismatched matrix accepted')
    for verdict in ('GAP','GAP (no test)','GAP - no test','GAP, see #3'):
        bad=matrix+'\n| last | '+verdict+' | | no test |\n---'
        check(gate.check_matrix_gaps(bad),'fixed: final GAP before horizontal rule passed: '+verdict)
    for owner in ('','123','---','???','TBD','TBC','TODO','unknown','not yet','TBD (ask)','later today','no owner'):
        check(gate.check_matrix_gaps(matrix.replace('driver-7',owner)),'fixed: owner placeholder passed: '+owner)
    c='Claude reader: alpha head abc1234: SHIP; output: c.md';o='OpenAI reader: beta head abc1234: SHIP; output: o.md'
    for prose in ('Claude and OpenAI: no open FIX, no FAIL.','Claude confirmed the fix in abc1234.',
                  'Security: Claude read head abc1234, no fail-open path.','| KEPT | Claude fix |',
                  'Codex said FIX in round one, solved in round two.'):
        check(not gate.check_review(c+'\n'+o+'\n'+prose,HEAD,dual=True),'fixed: non-reader prose was interpreted: '+prose)
    check(not gate.check_review('one-provider: Codex unavailable (blocked by quota)\n'+c+'\n'+c.replace('alpha','second'),HEAD,dual=True),'fixed: outage line was interpreted as a blocker')
    for fmt in ('> {}','- [ ] {}','| {} |','*{}*','{}'):
        bad=fmt.format(c.replace('SHIP','FIX')).replace('reader: ','reader:  ')
        check(gate.check_review(c+'\n'+o+'\n'+bad,HEAD,dual=True),'fixed: formatted canonical FIX was ignored')
    body='## Test matrix\nTier: standard\n'+matrix+'\n## Review\n'+c+'\n'+o
    with patch.object(gate,'check_fails_without',return_value=[]):
        errors=gate.check_body(body,'<table></table>',0,head=None,sensitive=True)
    check(not any(e.startswith(('Review:','Test matrix: fixed form:','Test matrix: no count')) for e in errors),'fixed: canonical documented body failed its result rows: '+repr(errors))
    old_errors=gate.check_matrix_gaps('5 COVERED, 0 GAP')
    kept,notes=gate.result_rollout(old_errors,'2000-01-01T00:00:00Z',1700000000,1700000000)
    check(not kept and notes,'fixed: old PR missing fixed form was blocked')
    kept,_=gate.result_rollout(gate.check_review(c.replace('SHIP','FIX')+'\n'+o,HEAD,dual=True),'2000-01-01T00:00:00Z',1700000000,1700000000)
    check(kept,'fixed: old PR canonical FIX was reduced to a note')
    hook=HOOK.read_text();start=hook.find('pr_delta_base() {');start=start if start>=0 else hook.index('security_required() {');end=hook.index('# commit_weight DIR',start)
    definitions=hook[hook.index('NOT_PRODUCT_RE='):hook.index('CARRY_DIR=')]
    with tempfile.TemporaryDirectory(prefix='fixed-stacked-') as tmp:
        repo=Path(tmp)
        def git(*args):return subprocess.check_output(['git','-C',str(repo),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',*args],text=True,stderr=subprocess.DEVNULL).strip()
        git('init','-q','-b','main');(repo/'view.ts').write_text('one\n');git('add','.');git('commit','-qm','base')
        git('checkout','-qb','parent');(repo/'db').mkdir();(repo/'db/é.txt').write_text('stored\n');(repo/'auth.ts').write_text('access\n');git('add','.');git('commit','-qm','parent data')
        git('checkout','-qb','topic');(repo/'view.ts').write_text('two\n');git('commit','-qam','child ordinary');head=git('rev-parse','HEAD')
        for base,wanted in (('parent',False),('unknown',True),('main',True)):
            setup='open_pr() { repo=acme/app; num=7; pr_base='+base+'; open_pr_error=; }; load_bases() { CARRY_BASES=main; }; '
            result=subprocess.run(['bash','-c',definitions+setup+hook[start:end]+'\nsecurity_required '+head+' topic'],cwd=repo,capture_output=True,text=True)
            check((result.returncode==0)==wanted,'fixed: stacked/unknown/non-ASCII PR base mishandled: '+base+' '+result.stderr)
            if base=='unknown':check('unknown PR base' in result.stderr,'fixed: unknown PR base omitted its reason')
        git('rm','auth.ts');git('commit','-qm','only non-ASCII db path remains');head=git('rev-parse','HEAD')
        setup='open_pr() { repo=acme/app; num=7; pr_base=main; open_pr_error=; }; load_bases() { CARRY_BASES=main; }; '
        result=subprocess.run(['bash','-c',definitions+setup+hook[start:end]+'\nsecurity_required '+head+' topic'],cwd=repo,capture_output=True,text=True)
        check(result.returncode==0,'fixed: top-level quoted db/é.txt skipped security')


fixed_form_contract()


def fixed_good_body_contract():
    matrix=gate.sections(PASSING)[0]['Test matrix']
    matrix='Matrix: covered=1 gap=0 needs-driving=1 skipped=0\n'+matrix
    matrix=matrix.replace('| Verdict |','| Verdict | Owner |').replace('|---|---|---|---|---|','|---|---|---|---|---|---|',1)
    matrix=matrix.replace('| COVERED |','| COVERED | |').replace('| NEEDS-DRIVING |','| NEEDS-DRIVING | test-driver |')
    body=section(PASSING,'Test matrix','## Test matrix\n'+matrix+'\n')
    errors=gate.check_body(body,HTML,0,sensitive=True)
    check(not errors,'fixed: complete documented new-generation body refused: '+repr(errors))


fixed_good_body_contract()


def fixed_form_as_written_contract():
    """The form is copied from the reference itself, so a gap between the text and the gate shows here."""
    text=(HOOK.parent.parent/'references/testing-strategy.md').read_text().split('### Fixed result form',1)[1]
    line=re.search(r'`(Matrix: [^`]+)`',text)[1];header=re.search(r'`(\| Case \|[^`]+)`',text)[1]
    check(line+'; table: '+header in (gate.check_matrix_gaps('')+[''])[0],'written: the refusal and the reference show two forms')
    cell={'Case':'saves','Owner':'driver-7','Fails without the change':'red on base: `old value kept`','Evidence':'not on this surface'}
    names=[c.strip() for c in header.strip('|').split('|')]
    row=lambda verdict,**other:'| '+' | '.join({**cell,'Verdict':verdict,**other}[n] for n in names)+' |'
    counts=dict(re.findall(r'([a-z-]+)=(\d+)',line))
    rows=[row(v) for v in ('COVERED','GAP','NEEDS-DRIVING','SKIPPED') for _ in range(int(counts[v.lower()]))]
    table='\n'.join([header,'|'+'---|'*len(names)]+rows)
    verdicts='\n## Review\nClaude reader: a head abc1234: SHIP; output: c.md\nOpenAI reader: b head abc1234: SHIP; output: o.md'
    def errors(matrix,tier='standard'):
        found=gate.check_body('## Test matrix\nTier: '+tier+'\n'+matrix+verdicts,'<table></table>',0,sensitive=True)
        return [e for e in found if e.startswith(('Review:','Test matrix: fixed','Test matrix: no count','Test matrix: the results'))]
    for tier in ('standard','deep (payment)'):
        check(not errors(line+'\n'+table,tier),'written: the documented form is refused on '+tier+': '+repr(errors(line+'\n'+table,tier)))
    price='\n\n### Price match\n| Cohort and arm | Displayed | Submitted | Provider line item | Verdict |\n|---|---|---|---|---|\n| plain | $5 | $5 | 500 | PASS |'
    check(not gate.check_matrix_gaps(line+'\n'+table+price),'written: the Price match table was read as results')
    for title in ('### 💳 Price match','### **Price match**'):
        check(not gate.check_matrix_gaps(line+'\n'+table+price.replace('### Price match',title)),'written: a decorated Price match table was read as results: '+title)
    check(gate.check_matrix_gaps(line+'\n'+table+price+'\n\n### More results\n'+table),'written: a second results table after Price match was not seen')
    skip='Skipped (tier standard): no user-visible change'
    check(not errors(skip),'written: the documented skip line still owes a Matrix line: '+repr(errors(skip)))
    check(errors(skip+'\n'+line+'\n'+table.replace('COVERED','GAP',1)),'written: a skip line hid an open GAP')
    check(errors('5 COVERED, 0 GAP'),'written: a matrix without the form and without a skip line passed')
    empty=[row('SKIPPED',Evidence=e) for e in ('','-')]
    for r in empty:check(gate.check_matrix_gaps('Matrix: covered=0 gap=0 needs-driving=0 skipped=1\n'+'\n'.join(table.split('\n')[:2]+[r])),'written: SKIPPED without a reason passed')


fixed_form_as_written_contract()


def test_finish_line_gate_is_read_only_and_never_waives_a_flag():
    import finish_line_ledger
    for state,want in [('clear',False),('hold',True),('review',True)]:
        with patch.object(finish_line_ledger,'merge_status',return_value=dict(state=state,reason='open point')),patch('decision_ledger.root_of',return_value=Path('/fixture')):
            missing=gate.finish_line_failures('fixture/project',42,'a'*40)
        check(bool(missing)==want,'finish-line gate state '+state)
        if missing:
            kept,waived=gate.evidence_waiver(missing,PASSING,True)
            check(kept==missing and not waived,'native merge word waived FLAG without the verdict owner')

def test_main_cannot_pass_an_unjudged_or_flagged_head():
    import finish_line_ledger
    import obligations
    import io
    from contextlib import redirect_stdout
    for state,want in [('clear',0),('hold',1),('review',1)]:
        with patch.object(sys,'argv',['pr-landing-gate.py','--repo','fixture/project','--pr','42']), \
             patch.object(gate,'fetch',return_value=(PASSING,HTML,0,(),False,'a'*40,False,(),'change','2026-12-01T00:00:00Z',{})), \
             patch.object(gate,'fetch_comments',return_value=('author',[])),patch.object(gate,'gh_lines',return_value=[]), \
             patch.object(gate,'viewer',return_value='author'),patch.object(gate,'check_body',return_value=[]), \
             patch.object(gate,'check_evidence_comments',return_value=[]),patch.object(gate,'check_before_base',return_value=[]), \
             patch.object(gate,'merge_ordered',return_value=False),patch.object(gate,'carry_for',return_value=None), \
             patch.object(obligations,'product_gate_not_applicable',return_value='fixture'), \
             patch.object(finish_line_ledger,'merge_status',return_value=dict(state=state,reason='open point')), \
             patch('decision_ledger.root_of',return_value=Path('/fixture')),redirect_stdout(io.StringIO()):
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'AGENT_ORCHESTRATOR_LOG':tmp+'/log.jsonl'}):
                result=gate.main()
                left=[json.loads(x) for x in Path(tmp,'landing-gates.jsonl').read_text().splitlines()]
            with patch.dict(os.environ,{'AGENT_ORCHESTRATOR_LOG':'/dev/null/none/log.jsonl'}):
                gate.record_result('fixture/project',42,'a'*40,[])  # a place it cannot write changes no verdict
        check(result==want,'main passed finish-line state '+state)
        check([(r['repo'],r['pr'],r['head'],r['result']) for r in left]==[('fixture/project',42,'a'*40,'FAIL' if want else 'PASS')],f'the run left {left}')


def test_a_member_suggestion_waits_for_his_word():
    asked = []
    def ordered(repo, pr, root=None, head=None, classes=True, conditional=False):
        check(conditional, "a condition he set for the merge hid that his word names the suggestion")
        asked.append(classes)
        return word
    for branch, marked, listed, word, want in [
            ("sre-wish/12-map", False, 1, False, 1), ("fix/map", True, 3, False, 1),  # the trailer under another branch name
            ("sre-wish/12-map", True, 1, True, 0), ("fix/map", False, 3, False, 0), ("fix/sre-wish/x", False, 3, False, 0),
            ("fix/map", False, 250, False, 1)]:
        with patch.object(gate, "merge_ordered", ordered):
            got = gate.his_word_failures("fixture/project", 42, "a" * 40, branch, marked, listed)
        check(len(got) == want, f"{branch} marked={marked} commits={listed} word={word}: {got}")
        check(not gate.evidence_waiver(got, PASSING, True)[1], "a merge order for evidence waived the need for his own word")
    check(asked and not any(asked), "a standing class of change was asked for a member's suggestion")
    if shutil.which("jq"):
        rows = [dict(sha=str(n), commit=dict(message=m)) for n, m in enumerate((
            "feat: map\n\nSRE-Wish: 12", "feat: map\n\n  sre-wish : 12", "docs: about the SRE-Wish: line", "fix: map"))]
        out = subprocess.run(["jq", "-r", gate.COMMITS_JQ], input=json.dumps(rows), text=True, capture_output=True)
        check(out.stdout.split("\n")[:4] == ["0 wish", "1 wish", "2", "3"], f"the commit marks read {out.stdout!r} {out.stderr}")


def check_money_and_gate_lines():
    """The Money line, the armed after-deploy check, the checked no-surface line and the bot footer (24 Dec 2026)."""
    def patch_of(*added, removed=()):
        return "@@ -1 +1 @@\n" + "".join("-" + x + "\n" for x in removed) + "".join("+" + x + "\n" for x in added)

    copy = {"web/app/paywall/card.tsx": patch_of('<p>Cancel any time you like</p>', removed=['<p>Cancel anytime</p>'])}
    money = lambda body, patches: gate.check_money(body, patches)  # noqa: E731
    check(money("Effect on nobody.", copy) and money("", copy)[0].startswith("Money: the diff changes price"),
          "a copy fix on a paywall page asked for no Money line")
    for name, patches in (("a price amount", {"api/first-offer.ts": patch_of("const GIFT_AMOUNT = 4999;")}),
                          ("a price in a sent text", {"api/mail.ts": patch_of('subject: "Now $99 a year for everyone",')}),
                          ("an upgrade label", {"web/app/you.tsx": patch_of('<Button>Upgrade your plan</Button>')}),
                          ("copy of an upgrade prompt", {"api/ui-text/en/you.ts": patch_of('"you.kind": "Upgrade",')}),
                          ("a link drawn on an offer screen", {"web/app/pay/plus-offer.tsx": patch_of("<CloseLayer web={web}>")}),
                          ("an unreadable paywall diff", {"web/app/paywall/big.tsx": None})):
        check(money("", patches), "no Money line was asked for " + name)
    quiet = {"a test": {"web/app/paywall/card.test.tsx": patch_of('<p>Pay $99 a year</p>')},
             "a doc": {"docs/paywall.md": patch_of("Pay $99 a year")},
             "CI": {".github/workflows/paywall.yml": patch_of("name: paywall $99 a year")},
             "a fixture": {"api/checkout-fixture.json": patch_of('"amount": 100.0,')},
             "a migration": {"db/1_price.sql": patch_of("unit_amount = 4999")},
             "a team admin page": {"admin-site/web/Upgrade.tsx": patch_of('<p>Upgrade prompts seen today</p>')},
             "another firm's offers": {"web/app/card-offers/list.tsx": patch_of('<p>Your bank offers</p>')},
             "a moved line": {"web/app/paywall/a.tsx": patch_of(removed=['<p>Cancel anytime today</p>']),
                              "web/app/paywall/b.tsx": patch_of('<p>Cancel anytime today</p>')},
             "plumbing on a selling screen": {"web/app/paywall/card.tsx": patch_of("const seen = saw(id);")},
             "a webhook's plumbing": {"api/stripe-webhook/index.ts": patch_of("const id = event.id;")},
             "a reworded line that keeps its upgrade": {"web/app/you.tsx": patch_of('<p>Upgrade to see every seat</p>',
                                                        removed=['<p>Upgrade to see all seats</p>'])}}
    for name, patches in quiet.items():
        check(not money("", patches), f"a Money line was asked for {name}: {money('', patches)}")
    read = "Money: LTV:CAC 3.1 https://example.com/ltv; revenue per user 12.40 [query](https://example.com/q)"
    later = "Money: not yet, because the page is new; read on 2 Jan (paywall buyers a week)"
    bare = "Money: not yet, because the page is new; read on 2027-01-02"
    effect = "Effect: +2 buyers a week (40 a week x 5% x 10% lift)"
    for name, line in (("the measured form", read), ("the bold form", read.replace("Money:", "**Money:**")),
                       ("the not-yet form", later), ("not yet beside an Effect line", bare + "\n" + effect)):
        check(not money(line, copy), f"{name} was refused: {money(line, copy)}")
    for name, line in (("no link", "Money: LTV:CAC 3.1; revenue per user 12.40"),
                       ("no number but the link's", "Money: LTV:CAC good https://example.com/q1; revenue per user up https://example.com/q2"),
                       ("one of the two", "Money: LTV:CAC 3.1 https://example.com/ltv"),
                       ("not yet with no date", "Money: not yet, because the page is new (paywall buyers)"),
                       ("not yet with no number it moves", bare), ("a line in a code block", "```\n" + later + "\n```")):
        check(money(line, copy) != [], "a Money line with " + name + " passed")

    armed = lambda deploy, changed=("src/a.ts",), more="": gate.check_after_deploy(  # noqa: E731
        "## Deploy TLDR\n\n1. Merge.\n" + deploy + "\n" + more, changed)
    check(armed("") and armed("")[0].startswith("After-deploy check:"), "a runtime change with nothing checked passed")
    check(armed("2. Smoke: none") and armed("2. Smoke: not needed for this one"), "'Smoke: none' counted as a check")
    check(armed("2. No smoke: small"), "a one-word reason counted")
    check(not armed("2. Smoke: open Settings and read the new limit"), "a Smoke step was not read")
    check(not armed("2. No smoke: the job runs once a year and logs nothing"), "a written reason was refused")
    check(not armed("", more="Acceptance plan: product-" + "a" * 32), "a frozen plan was not an armed check")
    check(not armed("", ("docs/a.md", "src/a.test.ts", ".github/workflows/ci.yml", ".claude/settings.json")),
          "a PR with no runtime effect was asked for a check")

    claim = "## Screenshots\nNo visible surface: refactor only. Checked outputs: the settings page, identical\n"
    surface = lambda patches, body=claim: gate.check_surface_claim(body, patches)  # noqa: E731
    for name, patches in (("a template", {"mail/templates/a.html": patch_of("<b>Hi</b>")}),
                          ("a style", {"web/a.css": patch_of("color: red;")}),
                          ("UI words", {"web/a.tsx": patch_of('<p>Saved for later</p>')}),
                          ("a server-sent answer", {"api/answer.py": patch_of('return "No seats left on that day"')}),
                          ("a picture", {"web/public/hero.png": None})):
        check(surface(patches) and gate.FALSE_SURFACE in surface(patches)[0], "a false no-surface line passed for " + name)
    for name, patches in (("a rename in code", {"web/a.tsx": patch_of('const next = load(id);', removed=['const row = load(id);'])}),
                          ("moved words", {"web/a.tsx": patch_of(removed=['<p>Saved for later</p>']),
                                           "web/b.tsx": patch_of('<p>Saved for later</p>')}),
                          ("metric math", {"api/rate.py": patch_of("rate = sales / max(walls, 1)")}),
                          ("a log line", {"api/a.ts": patch_of('console.log("read all the rows now");')}),
                          ("a lower-case query", {"api/a.py": patch_of('q = "select case when seen then the row from seats"')}),
                          ("a check of a query", {"ops/a.sqlcheck.ts": patch_of('it("members who were seen stay quiet", run);')}),
                          ("a test only", {"web/a.test.tsx": patch_of('<p>Saved for later</p>')})):
        check(not surface(patches), f"a true no-surface line failed for {name}: {surface(patches)}")
    answer = {"api/answer.ts": patch_of('return "No seats left on that day";')}
    named = claim + "Not shown to anyone: api/answer.ts (only the retry queue reads it)\n"
    check(not surface(answer, named), "a named server string still failed")
    check(surface(answer, claim + "Not shown to anyone: other.ts (only the retry queue reads it)\n"), "naming another file cleared it")
    check(surface({"web/a.tsx": patch_of('<p>Saved for later</p>')},
                  claim + "Not shown to anyone: web/a.tsx (only the retry queue reads it)\n"), "a UI file was named away")
    check(not surface(answer, "## Screenshots\n<img src=\"https://example.com/a.png\">\n"), "posted pictures were judged a claim")
    check(surface(answer, "## Screenshots\nsee runs\n\n## Verification runs\nDoes not apply: no journey of a person changed\n")[0]
          .startswith("Verification runs:"), "the claim under Verification runs was not read")

    # A CI bot's footer at the end of the last section is no picture of the change.
    bare_claim = PASSING.split("## Screenshots")[0].split("## Verification runs")[0] + "## Screenshots\nNo visible surface: refactor.\n"
    rows = check_body_with_real_html(bare_claim + "\n" + BADGE, HTML, 0, sensitive=False)
    check(any(r.startswith("Screenshots: a no-surface") for r in rows), f"the bot footer counted as a picture: {rows}")
    check(not any(r.startswith("Verification runs: no scenario") for r in rows), "the bot footer made the change visible")

    whole = lambda **kw: check_body_with_real_html(  # noqa: E731
        PASSING, HTML, 0, changed=("web/app/paywall/card.tsx",), **kw)
    rows = whole(patches=copy)
    check(any(r.startswith("Money:") for r in rows), "the body check does not ask for the Money line")
    check(not any(r.startswith("Money:") for r in whole()), "a caller with no diff was asked for a Money line")
    rows = check_body_with_real_html(bare_claim + "Checked outputs: the settings page, identical\n", HTML, 0,
                                     sensitive=False, patches={"web/a.tsx": patch_of('<p>Saved for later</p>')})
    check(any(gate.FALSE_SURFACE in r for r in rows), f"the body check does not read a no-surface line against the diff: {rows}")

    new = ["Money: x", "After-deploy check: y", "Screenshots: " + gate.FALSE_SURFACE + ": z"]
    old_kept, old_notes = gate.result_rollout(new, "2026-12-01T00:00:00Z", 1, 1, 1900000000)
    check(old_kept == [] and old_notes == new, "an older PR is bound by the new rows")
    fresh_kept, fresh_notes = gate.result_rollout(new, "2026-12-01T00:00:00Z", 1, 1, 1)
    check(fresh_kept == new and fresh_notes == [], "a PR opened after the landing is not bound")

    rows = ["Money: x", "After-deploy check: y", "Deploy safety: z"]
    kept, waived = gate.evidence_waiver(rows, PASSING, True)
    check(waived == rows[:2] and kept == rows[2:], f"his merge order did not cover the two text lines: {kept} {waived}")
    check(gate.evidence_waiver(rows, PASSING, False) == (rows, []), "a text line was waived with no order")

    check(gate.parse_patches(["a", "b", "c"], ['{"filename":"a","patch":"@@ x"}', '{"filename":"b","status":"renamed"}', "c"])
          == {"a": "@@ x", "b": "", "c": None}, "the patches were not read")

    # main prints the waived text line and opens its row; the evidence line is printed as before.
    import io
    from contextlib import redirect_stdout
    import obligations
    out, opened = io.StringIO(), []
    with patch.object(sys, "argv", ["pr-landing-gate.py", "--repo", "fixture/project", "--pr", "42"]), \
         patch.object(gate, "fetch", return_value=(PASSING, HTML, 0, (), False, "a" * 40, False, (), "change",
                                                   "2026-12-01T00:00:00Z", {})), \
         patch.object(gate, "fetch_comments", return_value=("author", [])), patch.object(gate, "gh_lines", return_value=[]), \
         patch.object(gate, "viewer", return_value="author"), patch.object(gate, "check_body", return_value=["Money: none"]), \
         patch.object(gate, "check_evidence_comments", return_value=[]), patch.object(gate, "check_before_base", return_value=[]), \
         patch.object(gate, "merge_ordered", return_value=True), patch.object(gate, "carry_for", return_value=None), \
         patch.object(gate, "result_rollout", side_effect=lambda m, c: (m, [])), \
         patch.object(gate, "finish_line_failures", return_value=[]), \
         patch.object(obligations, "product_gate_not_applicable", return_value="fixture"), \
         patch.object(obligations, "open_missing_line", side_effect=lambda *a: opened.append(a[1:]) or "after-merge-42-x"), \
         redirect_stdout(out):
        code = gate.main()
    check(code == 0 and opened == [("fixture/project", 42, "Money")] and "WAIVED fixture/project#42 Money: none" in out.getvalue()
          and "row after-merge-42-x" in out.getvalue(), f"the waived Money line opened no row: {code} {opened} {out.getvalue()}")


def test_a_text_is_checked_before_it_is_posted_and_nothing_is_recorded():
    import io
    from contextlib import redirect_stdout
    import obligations
    for rows, code, said in ((["TLDR: no table"], 1, "TEXT NEEDS TLDR: no table"), ([], 0, "ready to post")):
        out, seen = io.StringIO(), []
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "body.md").write_text("the new text " * 30)
            with patch.object(sys, "argv", ["pr-landing-gate.py", "--repo", "fixture/project", "--pr", "42", "--body", folder + "/body.md"]), \
                 patch.object(gate, "fetch", return_value=("posted", "", 0, (), False, "a" * 40, False, (), "change", "2026-12-01T00:00:00Z", {})), \
                 patch.object(gate, "fetch_comments", return_value=("author", [])), patch.object(gate, "gh_lines", return_value=[]), \
                 patch.object(gate, "viewer", return_value="author"), patch.object(gate, "rendered", return_value="<p>shown</p>"), \
                 patch.object(gate, "check_body", side_effect=lambda body, html, *a, **k: seen.append((body, html)) or list(rows)), \
                 patch.object(gate, "check_evidence_comments", return_value=[]), patch.object(gate, "check_before_base", return_value=[]), \
                 patch.object(gate, "merge_ordered", return_value=False), patch.object(gate, "carry_for", return_value=None), \
                 patch.object(gate, "result_rollout", side_effect=lambda m, c: (m, [])), \
                 patch.object(gate, "finish_line_failures", return_value=[]), patch.object(gate, "his_word_failures", return_value=[]), \
                 patch.object(gate, "record_result", side_effect=AssertionError("recorded")), \
                 patch.object(obligations, "product_gate", side_effect=AssertionError("a plan was started")), redirect_stdout(out):
                got = gate.main()
        check(got == code and said in out.getvalue() and seen == [("the new text " * 30, "<p>shown</p>")], f"--body: {got} {out.getvalue()} {seen}")


test_a_text_is_checked_before_it_is_posted_and_nothing_is_recorded()


check_money_and_gate_lines()

test_a_member_suggestion_waits_for_his_word()

def test_a_stacked_pr_is_judged_on_its_own_files():
    listed = ["bot/wishes.py", "web/pay.tsx", "web/old.tsx", "web/new.tsx"]
    def files_of(base="feature/base", ahead=("bot/wishes.py", "server/base.py"), error=None, default="main", below=("server/base.py",)):
        asked = []
        def lines(*args):
            asked.append(args[1])
            if "/compare/" in args[1]:
                if error:
                    raise error
                return [f for f in (ahead if args[1].endswith("b" * 40) else below) if f != "web/old.tsx" or "previous_filename" in args[-1]]  # GitHub names the old file only there
            if "/files" in args[1]:
                return [json.dumps(dict(filename=f, status="modified", patch="+x")) for f in listed] if "tojson" in args[-1] else list(listed)
            return []
        data = dict(body="", head=dict(sha="b" * 40), base=dict(ref=base, repo=dict(default_branch=default)))
        threads = dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=dict(nodes=[], pageInfo=dict(hasNextPage=False))))))
        with patch.object(gate, "gh", side_effect=lambda *a: threads if a[1] == "graphql" else data), \
             patch.object(gate, "gh_lines", side_effect=lines), patch.object(gate, "ships_native_app", return_value=False), \
             patch.object(gate, "reaches_installed_builds", side_effect=lambda changed, *a: sorted(changed)):
            got = gate.fetch("fixture/project", 42)
        return got[3], got[7], got[4], sorted(got[10]), [a for a in asked if "/compare/" in a]
    own = ["bot/wishes.py"]
    check(files_of() == (own, own, own, own, ["repos/fixture/project/compare/main..." + end for end in ("b" * 40, "feature%2Fbase")]), f"a stacked PR kept its base's files: {files_of()}")
    everything = (listed, listed, sorted(listed), sorted(listed))
    check(files_of(base="main") == (*everything, []), "a PR on the default branch keeps every file and asks nothing")
    check(files_of(error=RuntimeError("HTTP 502"))[:4] == everything, "an unread comparison leaves nothing out")
    check(files_of(ahead=["bot/wishes.py"] * 300)[:4] == everything, "a comparison at GitHub's limit may be cut and leaves nothing out")
    check(files_of(below=["server/base.py"] * 300)[:4] == everything, "the base's comparison may be cut too")
    check(files_of(below=("web/pay.tsx",))[1] == ["bot/wishes.py", "web/pay.tsx"], "a PR that takes back its base's own change is judged on that file")
    check(files_of(default="")[:4] == everything, "an unknown default branch leaves nothing out")
    check(files_of(ahead=("web/old.tsx", "web/new.tsx"))[1] == ["web/old.tsx", "web/new.tsx"], "both names of a renamed file stay")
    check(files_of(default="release/next")[4][0].startswith("repos/fixture/project/compare/release%2Fnext..."), "a branch name with a slash is one part")


test_a_stacked_pr_is_judged_on_its_own_files()

test_main_cannot_pass_an_unjudged_or_flagged_head()

test_finish_line_gate_is_read_only_and_never_waives_a_flag()

if FAILS:
    print("pr-landing-gate.test: FAIL\n  " + "\n  ".join(FAILS))
    sys.exit(1)
print("pr-landing-gate.test: PASS")
