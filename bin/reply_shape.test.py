#!/usr/bin/env python3
"""bin/reply_shape.py: the reply Simon rejected on 22 Dec 2026 and the one he accepted, plus controls.

Fixtures keep the two replies' shape (line, bullet and step counts, where his part sits) with generic nouns.
"""
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ.pop("AGENT_DELEGATED_WORKER", None)
os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
import obligations as ob
import outbound_message as om
import answer_verification as av
import reply_shape as rs

FAILS = []


def check(cond, msg):
    print(("ok    " if cond else "FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


REJECTED = """**Test the real store build on your phone against production, with a test card, before sending it for review.** That takes one merge first: production can't process payments until [#12](https://example.com/pull/12) is in. Merging doesn't publish the app; the public only gets it once the store approves a release.

**Before the merge (me)**
1. Get the buy sheet to open on your phone. I'm retrying that now.
2. Finish the screen-by-screen comparison, fix any differences, and get all checks passing.

**Merge (me)**

3. Merge it, then check that web plans, prices and sales haven't changed. If they have, I undo it.
4. Build a new release with that code and give you the file for internal testing. The one there now is old.

**Final check on your phone (you, about 15 minutes; I watch the logs)**

5. Install from the join link, sign up with a new account and buy yearly with the **test card**. Pro should unlock.
6. Close and reopen the app, then tap Restore purchases. You should still be Pro.
7. Cancel in the store. The app should show the plan ending.
8. On a second new account, decline the paywall. You should see the same offers as on the other platform.
9. Use the store's billing lab app to pretend the phone is in the US, and check the US prices and buy sheet.

**Then publish**

10. Send it for review. That's your decision, because it makes the app public. I'd release to 10-20% of people first, watch sales and crashes for a day, then go to everyone.

**Two known gaps:**
- **Alerts won't work on the new platform yet.** The key they need isn't in production, so that has to be added before step 5.
- **US buyers pay through the store at first.** The other route waits for approval, expected next week, and doesn't need a new build.

For now, just leave the app open on the paywall."""
ACCEPTED = """**No, you don't need to reinstall anything now.** I install test builds over the cable myself.

**Your part now:** leave the phone plugged in with the app open.

**Later, once:** after [#12](https://example.com/pull/12) merges, you'll install the final version from the store's link, because that's the build customers will get. I'll remove the test one and open the link on your phone, so you just tap **Install**."""
WORDS = "the cache now holds each search for six hours so a repeat search makes no call"  # 16 words


def typed(text, **extra):
    return dict({"type": "user", "sessionId": "s", "timestamp": "2026-12-22T10:00:00Z", "origin": {"kind": "human"},
                 "message": {"role": "user", "content": text}}, **extra)


def final(text):
    return {"type": "assistant", "sessionId": "s", "timestamp": "2026-12-22T10:01:00Z", "message": {
        "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}}


def codex(text):
    return {"timestamp": "2026-12-22T10:00:00Z", "type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n\nx"},
                                                       {"type": "input_text", "text": text}]}}


def stop(said, rows, env=None, **extra):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.environ.update(env or {})
        try:
            return rs.stop_reason(said, dict(session_id="s", transcript_path=str(path), **extra))
        finally:
            for key in env or {}:
                os.environ.pop(key)


ASK = typed("so what should we do to verify before publishing to prod?")
WORKER = {"AGENT_DELEGATED_WORKER": "1"}
BRIEF = typed("Read and do the brief in /tmp/brief.md")

def test_rejected_reply_is_blocked_and_accepted_one_passes():
    check(set(rs.problems(REJECTED)) == {"long", "part"}, "the rejected reply is over the cap and hides his part")
    check(rs.problems(ACCEPTED) == {}, "the accepted reply passes")
    check("too long" in stop(REJECTED, [ASK]), "Stop blocks the rejected reply")
    check(stop(ACCEPTED, [ASK]) == "", "Stop passes the accepted reply")


def test_a_broken_check_never_holds_a_reply():
    kept = rs.measure
    rs.measure = lambda text: 1 / 0
    try:
        check(stop(REJECTED, [ASK]) == "", "a crash inside the check lets the reply through")
    finally:
        rs.measure = kept


test_rejected_reply_is_blocked_and_accepted_one_passes()
test_a_broken_check_never_holds_a_reply()

# The block never asks for a second copy and never lets a risk go.
reason = stop(REJECTED, [ASK])
check("do not send it again" in reason and "at most 5 lines" in reason, "the block asks for the short version only")
check(all(w in reason for w in ("failure", "risk", "cost", "decision")), "the block names what a short reply keeps")
bare = "\n".join(["The search is faster."] + [f"- {WORDS}" for _ in range(4)])
check("one line only" in stop(bare, [ASK]) and "do not repeat" in stop(bare, [ASK]), "a missing part asks for one line")
check(stop("Nothing needed from you.\n" + bare, [ASK]) == "", "the same reply with his part passes")

# Reach: workers he types into, Codex, and what must never be held.
check("too long" in stop(REJECTED, [BRIEF, ASK], WORKER), "a worker he typed into is covered")
check(stop(REJECTED, [BRIEF], WORKER) == "", "a worker's report on its brief passes")
check(stop(REJECTED, [BRIEF, typed('<hc from="t1">status?</hc>')], WORKER) == "", "a relayed prompt in a worker passes")
check("too long" in stop(REJECTED, [codex("what now?")]), "a Codex chat is covered")
check("too long" in stop(REJECTED, [codex("Read and do the brief in /tmp/b.md"), codex("what now?")], WORKER),
      "a Codex worker he typed into is covered")
check(stop(REJECTED, [ASK], {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}) == "", "a headless judge passes")
check(stop('{"verdict": "' + "x " * 300 + '"}', [ASK]) == "", "a JSON answer passes")
check(stop(REJECTED, [ASK], stop_hook_active=True) == "", "a Stop retry passes")
check("too long" in rs.stop_reason(REJECTED, {"transcript_path": "/nonexistent"}), "a main chat needs no transcript")
os.environ.update(WORKER)
check(rs.stop_reason(REJECTED, {"transcript_path": "/nonexistent"}) == "", "a worker with no transcript passes")
os.environ.pop("AGENT_DELEGATED_WORKER")

# False alarms the 7-day replay showed.
for ok in ("**Step 6 passed.** Home is open.\n\n**Step 7 of 16: connect the health app**\n" + bare,
           "Yes, it is ready to retest.\n" + bare, "Priority: the crash fix is live.\nYour part: nothing.\n" + bare):
    check("part" not in rs.problems(ok), "states his part: " + ok[:40].replace("\n", " "))
rows = "Nothing needed from you.\n\nPR status\n" + "\n".join(
    f"- [#{n} Title of the change](https://example.com/{n}): green, waiting on its last check" for n in range(20))
check(rs.problems(rows) == {}, "a one-line-per-PR inventory passes")
check(rs.problems("Your part: paste this.\n```\n" + "word " * 400 + "\n```") == {}, "a fenced prompt passes")
check(stop("Your part: read it.\n" + REJECTED, [typed("paste the whole plan in full here")]) == "", "his ask for full text lifts the cap")
check("part" in rs.problems(REJECTED, "paste the plan in full"), "and never the part line")
check("long" in rs.problems("Your call\n" + "\n".join(f"{i}. {WORDS} {WORDS}" for i in range(1, 7))), "an ask block has a cap too")
decision = "**The dismiss button test:** nobody is assigned to it now. `lock in x` (my pick) gives everyone the X; `restart` goes back to 50/50 and keeps collecting data for a week."
check(rs.problems("Your part: five calls.\n\nYour call\n" + "\n".join(f"{i}. {decision}" for i in range(1, 6))) == {},
      "five real decisions with their options fit")
check("long" in rs.problems("Your part: one call.\n\nYour call\n1. " + " ".join([decision] * 5)), "one decision of 150 words does not")

# Checks that made replies longer, 22 Dec.
listing = "When it finishes I remove what's proven done and give you one list of anything that needs your call."
check(om.decision_question_problems(listing) == [], "a list of anything that needs your call waits on nobody")
check(om.decision_question_problems("Nothing needs your decision here.") == [], "nothing needs your decision waits on nobody")
check(om.decision_question_problems("#12 needs your decision.") != [], "a real wait with no question still fails")
for real in ("Whether to ship #12 yearly or monthly needs your decision.",
             "Nothing else is ready, but #12 needs your decision on the price.", "If it helps: #12 needs your call.",
             "Whether to ship it yearly or monthly needs your decision.", "Nothing else is ready, but the price needs your decision.",
             "If it helps: the price needs your call.", "Nothing on APP-12 needs your decision."):
    check(om.decision_question_problems(real) != [], "still an ask: " + real[:44])
check(om.bare_option_problems("Still waiting on your answer: uninstall the app? `yes` or `no`") == [], "a short reminder passes")
check(om.bare_option_problems("Ready, waiting on your 'a/b/c' and spend answer.") != [], "bare letters still fail")
question = ("Should the paywall show a 24-hour countdown for each new visitor? Reply 'countdown 12' (timer shown) or "
            "'no countdown 12' (static page). I recommend countdown.")
full = "Your part: one decision on #12.\n\nYour call\n1. #12 needs your decision: " + question
check(om.decision_question_problems(full) == [], "the full question once, in the end block, passes")
short = "Merged the other two. #12 still needs your decision."
with tempfile.TemporaryDirectory() as tmp:
    for name, rows_, want in (("shown", [ASK, final(full), typed("ok and the others?")], True), ("unshown", [ASK], False),
                              ("other", [ASK, final(full.replace("#12", "#99"))], False)):
        path = Path(tmp) / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows_))
        got = ob.status_reply_reason(short, dict(session_id="s", transcript_path=str(path)))
        check((got == "") is want, f"reminder of an ask {name} before")
block = json.loads(ob.stop_block("Verify before answering: x."))["reason"]
check("never the whole reply again" in block, "every other Stop block asks for the change alone")
check(json.loads(ob.stop_block("A.", "Reply too long"))["reason"] == "A. Reply too long", "one block carries both reasons")

# "Your part" is held to the same proof as "Action needed".
check(av.problems("Your part: approve the migration.", [typed("go")]) != [], "an unverified `Your part` step is caught")
check(av.problems("Your part: nothing.", [typed("go")]) == [], "`Your part: nothing` needs no proof")
check(av.problems(ACCEPTED, [ASK]) == [], "the accepted reply passes the verify check with no read that turn")
check(ob.ACTION_RE.search("**Your part now:** tap Install") and not ob.ACTION_RE.search("**Your part now:** nothing."),
      "obligations reads `Your part` as an action line")

# The style: same caps, worked example passes its own check, selected in settings.
style = (HERE.parent / "output-styles/tldr.md").read_text()
example = "\n".join(ln[2:] for ln in style.splitlines() if ln.startswith("> "))
check(example and rs.problems(example) == {}, "the style's example passes the check")
check("keep-coding-instructions: true" in style, "the style keeps the coding instructions")
name = re.search(r"^name: (.+)$", style, re.M).group(1)
check(json.loads((HERE.parent / "settings.json").read_text()).get("outputStyle") == name, "settings.json selects the style")
check(f"{rs.BODY_WORDS} words" in style and f"{rs.BODY_WORDS} words" in rs.CONTEXT, "style and prompt line state the cap")
check(len(rs.CONTEXT) < 700, "the per-prompt line stays small")

print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
