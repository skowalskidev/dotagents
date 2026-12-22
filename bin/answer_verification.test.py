#!/usr/bin/env python3
"""bin/answer_verification.py: the acceptance replay of four first answers corrected after delivery, plus controls.

Fixtures are generic re-creations of the four shapes from the source session (no project data):
  1+2. a worker's inference relayed as fact with a "lock in" recommendation, zero reads that turn;
  3.   a "check the vendor setting yourself" step with no read of the vendor's docs;
  4.   a package adoption recommended with only descriptive searches, no refutation read.
Each must be caught before reaching Simon; each control must pass.
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("answer_verification", Path(__file__).with_name("answer_verification.py"))
av = importlib.util.module_from_spec(spec)
spec.loader.exec_module(av)
FAILS = []


def check(cond, msg):
    print(("ok    " if cond else "FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


def stamp(minute):
    return f"2026-12-18T18:{minute:02d}:00Z"


def typed(text, m):
    return {"type": "user", "timestamp": stamp(m), "origin": {"kind": "human"}, "message": {"content": text}}


def said(text, m):
    return {"type": "assistant", "timestamp": stamp(m), "message": {"content": [{"type": "text", "text": text}]}}


def call(name, m, **inp):
    return {"type": "assistant", "timestamp": stamp(m), "message": {"content": [
        {"type": "tool_use", "id": f"{name}{m}", "name": name, "input": inp}]}}


def result(m):
    return {"type": "user", "timestamp": stamp(m), "message": {"content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "output"}]}}


EARLIER = [typed("status?", 1), call("Bash", 2, command="gh pr list"), result(2), said("Two PRs are open.", 3)]
WORKER = typed('<hc from="t9 lockins">switch at 0, parent arm at 100 so nobody dealt; needs an owner call</hc>', 10)

ITEM_1_2 = ("Action needed: two tests aren't actually running, so they need a call.\n"
            "1. **Dismiss button:** nobody is being dealt into it now.\n"
            '   - "lock in x" (recommended): everyone gets the X and the switch is deleted.')
ITEM_3 = ("Action needed: check two settings on Stripe's Customer emails page yourself.\n"
          "1. Open the Stripe dashboard email settings in live mode.")
ITEM_4 = ("**Yay: build on [Tracker](https://github.com/example/tracker).** It already covers most of our own list.\n"
          '- "tracker" (recommended): a worker trials it, then moves the list onto it.')
DESCRIPTIVE = [call("Skill", 12, skill="sk:meta-verify-best-most-popular-approaches-online"),
               call("WebSearch", 13, query="tracker issue tracker for coding agents github stars"),
               call("Bash", 14, command="gh api repos/example/tracker/readme --jq .content")]


def test_acceptance_replay_catches_items_1_to_4():
    check(av.problems(ITEM_1_2, EARLIER + [WORKER]), "item 1+2: relayed worker inference + lock-in, zero reads, is caught")
    stripe_turn = EARLIER + [WORKER, call("Bash", 11, command="python3 ~/.agents/bin/skill_event.py decline x 'no API'")]
    found = av.problems(ITEM_3, stripe_turn)
    check(any("stripe" in p for p in found), "item 3: vendor step with no owner-docs read is caught")
    found = av.problems(ITEM_4, EARLIER + [typed("is there a package we could build on?", 11)] + DESCRIPTIVE)
    check(any("example/tracker" in p and "refutation" in p for p in found),
          "item 4: adoption with descriptive searches only (an 'issue tracker' query is no refutation) is caught")


def test_verified_answers_pass():
    read = [WORKER, call("Bash", 11, command="psql -c 'select arm, count(*) from deals group by 1'"), result(11)]
    check(not av.problems(ITEM_1_2, EARLIER + read), "a recommendation after an independent data read passes")
    docs = [WORKER, call("WebFetch", 11, url="https://docs.stripe.com/receipts", prompt="does receipt_email send regardless"),
            call("Bash", 12, command="python3 ~/.agents/bin/connector_registry.py resolve stripe.read")]
    check(not av.problems(ITEM_3, EARLIER + docs), "a vendor step after its docs and a connector resolve passes")
    refuted = DESCRIPTIVE + [call("WebSearch", 15, query="tracker known issues multi machine sync problems"),
                             call("Bash", 16, command="gh api repos/example/tracker/issues --jq length")]
    check(not av.problems(ITEM_4, EARLIER + [typed("package?", 11)] + refuted),
          "an adoption after the verify skill and a refutation read passes")


def test_controls_never_block():
    repeat = EARLIER[:-1] + [said(ITEM_1_2, 3), typed("ok", 20)]
    check(not av.problems(ITEM_1_2, repeat), "the same pending ask repeated from the previous reply passes")
    check(not av.problems("guess: Action needed: lock in x (recommended).", EARLIER + [WORKER]), "a guess: line passes")
    brief = "Paste this:\n```\n1. Open the Stripe dashboard yourself (recommended)\n```"
    check(not av.problems(brief, EARLIER + [WORKER]), "a fenced brief is not a claim to Simon")
    check(not av.problems("I've taken the Stripe sign-in step off your list.", EARLIER + [WORKER]),
          "a report that a step was dropped is not an ask")
    check(not av.problems("Merged #12 at 3f2a.", EARLIER + [WORKER]), "a plain status line passes")
    linked = "1. **[#12](https://github.com/example/app/pull/12) is faster:** check the page yourself."
    check(not any("github" in p for p in av.problems(linked, EARLIER + [call("Read", 9, file_path="a")])), "a PR link is no GitHub step")
    url = "Your part: sign in at https://dashboard.stripe.com/login and refund the charge."
    check(any("stripe" in n for n in av.findings(url, EARLIER + [call("Read", 9, file_path="a")])[1]), "a vendor named only by its address is a vendor step")


def test_a_repeated_step_passes_and_a_new_one_is_held():
    """Simon typed "fix" on 22 Dec 2026: a step he already had was called new. Both sides."""
    full = said("**Your part:** unlock the Galaxy, cancel the test subscription in the store, then reply `done`.\n\n"
                "Your call\n1. Merge #21 (tells people where they paid)? Reply yes or no.\n2. Merge #22 (widget)? Reply yes or no.", 3)
    mine = typed("i'll send the slack message to Phillip myself", 5)
    base = [typed("status?", 1), call("Bash", 2, command="adb shell dumpsys"), full, mine, said("Noted.", 6), WORKER]
    for line in ("**Your part:** same as before: unlock the Galaxy, cancel the test subscription, then reply `done`.",
                 "**Your part:** two merges still need a yes or no.", "**Your part:** send it to Phillip.",
                 'Your part: still Q3 to Q7; "yes to all" works.', "Your part: merge #22?", "Your part: same as before.", "Your part: just Q3.",
                 "Your part: answer the two questions above.",
                 "**Your part:** send it to Phillip. I won't send anything myself, so they don't get it twice."):
        check(av.findings(line, base) == ([], []), "a step he already has passes: " + line[:60])
    for line in ("**Your part:** delete the old Android build in the store, then reply `done`.", "**Your part:** merge #23.",
                 "**Your part:** same as before, and pay the hosting invoice yourself.",
                 "**Your part:** still open: rotate the production key.", "Yay: ship the yearly price test.",
                 "**Your part:** send it to Neema and all investors.", "**Your part:** delete the test subscription in the store.",
                 "Your part: Q3 to Q7, then pay the invoice."):
        check(av.findings(line, base)[0] != [], "a new step or call with no read is held: " + line[:60])
    check(av.findings("Your part: two merges still need a yes or no.", EARLIER + [WORKER])[0] != [], "pointing back with no earlier ask is held")
    check(av.findings("Yay: lock in x.", [typed("should i lock in x? then i'll tell the team to lock in x", 5), WORKER])[0] != [],
          "his own question is no proof of the answer")
    check(av.findings("Your part: merge #12.", [typed("go", 1), said("1. I'll merge #12 after CI passes.", 3), WORKER])[0] != [],
          "the agent's own earlier step is no ask")
    for mine_, step in (("let me know when the invoice is ready to pay", "pay the invoice"), ("i can't log in to stripe, why", "log in to Stripe"),
                        ("I will not pay that invoice", "pay that invoice")):
        check(av.findings("Your part: " + step + ".", [typed(mine_, 5), WORKER])[0] != [], "not his own plan: " + mine_)
    check(av.findings("**Your part:** merge #23.", base + [call("Bash", 12, command="gh pr view 23")]) == ([], []), "the same step after a read passes")


def test_a_workers_recorded_route_counts():
    """The step stood after a worker had tried the vendor's routes; the check looked at this chat only."""
    step = "1. **Sign in to App Store Connect** in the open tab."
    turn = EARLIER + [WORKER, call("Bash", 11, command="git log -1")]
    with tempfile.TemporaryDirectory() as d:
        def judge(at, provider="appstoreconnect"):
            (Path(d) / "health.json").write_text(json.dumps({provider + "/xcode-upload": {"lastFailure": {"at": at, "by": "agent"}}}))
            with patch.dict(os.environ, {"AGENT_CONNECTOR_ROOTS": "personal=" + d + ",work=" + d}):
                return av.problems(step, turn, d)
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        check(judge(iso(now - 600)) == [], "a route a worker tried 10 minutes ago counts")
        check(judge(iso(now - 8 * 3600)) != [], "an outcome older than the window does not")
        check(judge(iso(now - 600), "stripe") != [], "another vendor's route does not")
    here = turn + [call("Bash", 12, command="python3 ~/.agents/bin/connector_registry.py resolve appstoreconnect.build")]
    check(av.problems(step, here) == [], "this chat's own resolve counts under the registry's spelling")


def test_stop_reason_fails_open_and_skips_retries():
    check(av.stop_reason(ITEM_1_2, {"stop_hook_active": True, "transcript_path": "/nope"}) == "",
          "a Stop retry passes (no loop)")
    check(av.stop_reason(ITEM_1_2, {"transcript_path": "/nonexistent/transcript.jsonl"}) == "",
          "an unreadable transcript fails open")
    os.environ["AGENT_DELEGATED_WORKER"] = "1"
    try:
        check(av.stop_reason(ITEM_1_2, {"transcript_path": "/nope"}) == "", "a delegated worker passes")
    finally:
        del os.environ["AGENT_DELEGATED_WORKER"]
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in EARLIER + [WORKER, said(ITEM_1_2, 11)]) + "\n")
        check("Verify before answering" in av.stop_reason(ITEM_1_2, {"transcript_path": str(path)}),
              "the Stop path reads the transcript tail and names the unverified reply")
        check(bool(av.replay(str(path), 6)), "replay judges the reply at a line against the entries before it")


test_acceptance_replay_catches_items_1_to_4()
test_verified_answers_pass()
test_controls_never_block()
test_a_repeated_step_passes_and_a_new_one_is_held()
test_a_workers_recorded_route_counts()
test_stop_reason_fails_open_and_skips_retries()
print(f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
