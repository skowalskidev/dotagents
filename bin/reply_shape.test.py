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
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_PROMPT_STATE=_own + '/agent_prompt_state')
atexit.register(shutil.rmtree, _own, True)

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


def verdict(said, rows, env=None, **extra):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.environ.update(env or {})
        try:
            return rs.verdict(said, dict(session_id="s", transcript_path=str(path), **extra))
        finally:
            for key in env or {}:
                os.environ.pop(key)


def stop(said, rows, env=None, **extra):
    return verdict(said, rows, env, **extra)[0]


def note(said, rows, env=None, **extra):
    return verdict(said, rows, env, **extra)[1]


ASK = typed("so what should we do to verify before publishing to prod?")
WORKER = {"AGENT_DELEGATED_WORKER": "1"}
BRIEF = typed("Read and do the brief in /tmp/brief.md")

def test_a_launched_chat_starts_with_an_agents_prompt_and_goes_on_with_his():
    mark = lambda via: {"type": "derived-from", "sessions": [{"type": "claude_code_session", "id": "x", "via": via}]}
    rows = [typed("print one line"), final("one line"), typed("is it live?"), final("Yes, since 10:02.")]
    def read(*first):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in [*first, *rows]))
            return [reply for _, reply, _ in rs.finals(path, "2026-12-01")]
    check(read() == read(mark("resume")) == ["one line", "Yes, since 10:02."], "his own chat, resumed or not, counts from its first prompt")
    check(read(mark("subprocess")) == ["Yes, since 10:02."], "the first prompt of a chat another chat started is no message of his")


def test_rejected_reply_is_blocked_and_accepted_one_passes():
    check(set(rs.problems(REJECTED)) == {"long", "part"}, "the rejected reply is over the cap and hides his part")
    check(rs.problems(ACCEPTED) == {}, "the accepted reply passes")
    check("Your part" in stop(REJECTED, [ASK]), "Stop holds the rejected reply for his missing line")
    check("too long" in note(REJECTED, [ASK]), "and its length goes to the agent as a note")
    check(verdict(ACCEPTED, [ASK]) == ("", ""), "Stop passes the accepted reply")


def test_a_broken_check_never_holds_a_reply():
    kept = rs.measure
    rs.measure = lambda text: 1 / 0
    try:
        check(stop(REJECTED, [ASK]) == "", "a crash inside the check lets the reply through")
    finally:
        rs.measure = kept


test_rejected_reply_is_blocked_and_accepted_one_passes()
test_a_launched_chat_starts_with_an_agents_prompt_and_goes_on_with_his()
test_a_broken_check_never_holds_a_reply()

# A held turn asks for his one missing line, never for a second copy; a length note never lets a risk go.
reason = stop(REJECTED, [ASK])
check("one line only" in reason and "repeat none" in reason and len(reason) < 200, "the hold asks for one line, in few words")
check(all(w in note(REJECTED, [ASK]) for w in ("failure", "risk", "cost", "decision")), "the note names what a short reply keeps")
check(verdict("Your part: read it.\n" + REJECTED, [ASK])[0] == "", "a long reply that states his part sends no second message")
bare = "\n".join(["The search is faster."] + [f"- {WORDS}" for _ in range(4)])
check("one line only" in stop(bare, [ASK]), "a missing part asks for one line")
check(stop("Nothing needed from you.\n" + bare, [ASK]) == "", "the same reply with his part passes")

# Reach: workers he types into, Codex, and what must never be held.
check(stop(REJECTED, [BRIEF, ASK], WORKER) != "", "a worker he typed into is covered")
check(stop(REJECTED, [BRIEF], WORKER) == "", "a worker's report on its brief passes")
check(stop(REJECTED, [BRIEF, typed('<hc from="t1">status?</hc>')], WORKER) == "", "a relayed prompt in a worker passes")
check(stop(REJECTED, [codex("what now?")]) != "", "a Codex chat is covered")
check(stop(REJECTED, [codex("Read and do the brief in /tmp/b.md"), codex("what now?")], WORKER) != "",
      "a Codex worker he typed into is covered")
check(stop(REJECTED, [ASK], {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}) == "", "a headless judge passes")
check(stop('{"verdict": "' + "x " * 300 + '"}', [ASK]) == "", "a JSON answer passes")
check(stop(REJECTED, [ASK], stop_hook_active=True) == "", "a Stop retry passes")
check("" != rs.stop_reason(REJECTED, {"transcript_path": "/nonexistent"}), "a main chat needs no transcript")
os.environ.update(WORKER)
check(rs.stop_reason(REJECTED, {"transcript_path": "/nonexistent"}) == "", "a worker with no transcript passes")
os.environ.pop("AGENT_DELEGATED_WORKER")

def test_a_resumed_judge_in_codex_is_nobody_he_typed_to():
    """25 Dec 2026: a judge's later prompts read as his, so its DO NOT SHIP was held and replaced by "Nothing needed from you."."""
    def opened(source):
        return {"type": "session_meta", "payload": {"id": "s", "source": source}}
    asks = [codex("Read the new head. Read only."), codex("New head, read again.")]
    refusal = "DO NOT SHIP abc123\n\n" + "\n".join(f"- {WORDS}" for _ in range(8))
    check(stop(refusal, [opened("exec"), *asks], WORKER) == "", "a resumed headless judge's verdict was held")
    check(stop(refusal, [opened("cli"), *asks], WORKER) != "", "control: a Codex window he types in keeps the check")
    check(stop(refusal, [opened("exec"), *asks]) == "", "a headless run has an agent reader even without the worker marker")
    env = dict(os.environ, AGENT_ROLE="judge", AGENT_DELEGATED_WORKER="0")
    asked = json.dumps({"hook_event_name": "Stop", "session_id": "judge-1", "cwd": "/", "last_assistant_message": refusal})
    held = "import json,sys; sys.path.insert(0, %r); import obligations as o; print(repr(o.hook(json.loads(sys.stdin.read()))))" % str(HERE)
    for role, quiet in (("judge", True), ("", False)):
        run = __import__("subprocess").run([sys.executable, "-c", held], input=asked, env=dict(env, AGENT_ROLE=role), text=True, capture_output=True)
        check((run.stdout.strip() == "''") is quiet, f"Stop for role {role or 'none'}: {run.stdout[:200]} {run.stderr[-300:]}")


def test_false_stops_of_22_dec_stay_silent():
    """Each cost Simon a visible error and a repeat message; the last group is what must still be caught."""
    steps = ("\n\n1. Tap **Unlock Pro**.\n2. If you see \"Test card, always approves\", tap **Subscribe**. If you don't, press Back.\n"
             "3. Tell me what the next screen shows.\n\n" + WORDS + ". " + WORDS + ".")
    buy = "**Yes, make the test purchase now on the phone.** You won't be charged, as long as the window says test card." + steps
    check(stop(buy, [typed("shouli i make a test purchase?")]) == "", "yes plus the action answers a should-I question")
    check(stop("The purchase screen is ready on the phone, with the test card in place." + steps, [ASK]) == "", "steps for him in the first lines")
    check(stop("No, leave it alone for now. " + (WORDS + ". ") * 4, [typed("should I reinstall it?")]) == "", "no plus the action")
    check(stop("Done." + steps, [ASK]) == "", "Done plus numbered steps for him")
    tail = "\n\n" + "\n".join(f"- {WORDS}" for _ in range(4))
    for line in ("Nothing new needed from you; Q3 to Q6 are still open.", "Nothing new needed from you."):
        check(stop(line + tail, [typed('<hc from="t1">done</hc>')]) == "", line)
    check(stop("**#12 is closed.** The branch is kept, so it can be reopened.\n\nThe phone check has started too.\n\n**Your part:** four "
               "quick answers are left:" + tail, [typed("close 12")]) == "", "a labelled part lower down is visible, so silent")
    for told in ("Paste this into the assistant in the browser that is signed in.", "The before run is done.\nIt has your search.\n**Step 2 of 2:** walk it.",
                 "Two checks ran overnight.\n- Both passed.\nEarlier asks still wait on your reply:",
                 "That is the right file. A private copy is saved, so you can delete the one in Downloads."):
        check(stop(told + tail, [ASK]) == "", "tells him: " + told[:40].replace("\n", " "))
    agent = "The build is running.\n\n1. Rerun the failing suite.\n2. Merge main into the branch.\n3. Tap through the flow in the simulator." + tail
    check(stop(agent, [ASK]) != "", "a status with only the agent's own steps is still held")
    check(stop("The build is running." + tail, [typed("Merge it and watch the deploy.")]) != "", "a status with no part is still held")
    check(stop("Yes, I'd close #12 (cash-only results)." + tail, [typed('<hc from="t1">done</hc>')]) != "", "yes to a worker's report is no answer to him")
    # An independent reader tried 140 replies: what it got wrongly stopped, then what slipped through.
    for told in ("You need to approve [#12](https://example.com/12) before it can go live.", "Done and live. Nothing else.", "You're all set.",
                 "Nothing needs doing on your side.", "Can you approve the deploy?", "Do you want me to merge it?", "Say yes and I merge it.",
                 "Just merge #12.", "Blocked on you: the store password.", "**Action required:** approve the deploy.", "Over to you: approve #12.",
                 "1. Open the app and tap Allow; I watch the logs.", "1. In the App Store, tap your avatar.",
                 "The file is the right one, posted on 15 December. Please open that message and download it."):
        check(stop(told + tail, [ASK]) == "", "says his part: " + told[:50])
        long = told + "\n\n" + "\n".join(f"- {WORDS}" for _ in range(11))
        check("?" in told or stop(long, [ASK]) == "", "and in a long reply too: " + told[:50])
    for said_, asked in (("Live since 10:02.", "is it live?"), ("Safe to merge.", "safe to merge"), ("**Short answer: yes.**", "will it scale?")):
        check(stop(said_ + tail, [typed(asked)]) == "", "a direct answer: " + said_)
    for quiet in ("Scan finished with zero leaks.", "Reply handling is fixed and pushed.", "1. Open PRs: #12 and #13 are both green.",
                  "Build is at step 3 of 7 and still running.", "No errors in the preview logs.", "Please note the cache now lasts six hours."):
        check(stop(quiet + tail, [typed("rebase the branch and redeploy")]) != "", "a status is still held: " + quiet)
    import time
    for wall in ("1." + " " * 200000 + "zzz", "](" * 100000, "nothing " * 25000):
        began = time.process_time()
        rs.problems(wall)
        check(time.process_time() - began < 2, "a wall of text is judged at once")


test_false_stops_of_22_dec_stay_silent()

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
# "is there like a mock-up or something? ... is there a decision required from me?" (24 Dec 2026, on the bare words "build it").
look = ("#12 needs your decision.\n\nYour call\n1. Do you like the new look of the bar that shows what your cards earned? [Picture](https://pics.example/bar.png) "
        "`build it 12`: it goes to the checks. `old bar`: it stays as today. I recommend build it.")
check(om.decision_question_problems(look) == [], "a look choice with its picture and what each reply does passes")
check("picture" in str(om.decision_question_problems(look.replace("[Picture](https://pics.example/bar.png) ", ""))), "a look choice without a picture is named")
check("old bar" in str(om.decision_question_problems(look.replace(": it stays as today", ""))), "a reply word without its effect is named")
check("step 2 lacks what each reply does (build it, earned)" in om.decision_question_problems(look+"\n2. Which label do you want on that line of the list? `build it` / `earned`"),
      "a bare choice beside a complete one is named")
check(om.decision_question_problems("#12 needs your decision.\n\nYour call\n1. The new sign-up card passed every check, should it go live today? `merge 12` or `hold 12`. "
                                    "I recommend merge.") == [], "merge and hold explain themselves and need no picture")
short = "Merged the other two. #12 still needs your decision."
with tempfile.TemporaryDirectory() as tmp:
    for name, rows_, want in (("shown", [ASK, final(full), typed("ok and the others?")], True), ("unshown", [ASK], False),
                              ("other", [ASK, final(full.replace("#12", "#99"))], False)):
        path = Path(tmp) / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows_))
        got = ob.status_reply_reason(short, dict(session_id="s", transcript_path=str(path)))
        check((got == "") is want, f"reminder of an ask {name} before")
block = json.loads(ob.stop_block("Name the options: x."))["reason"]
check("never the whole reply again" in block, "every other held turn asks for the change alone")
check(json.loads(ob.stop_block("A.", "Missing: his part"))["reason"] == "A. Missing: his part", "one hold carries both reasons")


def test_no_stop_shows_an_error_and_quiet_notes_reach_only_the_agent():
    """Through the real Stop handler: Claude gets plain feedback, Codex the block it reads; the rest is a note."""
    from unittest.mock import patch
    import prompt_hook
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AGENT_PROMPT_STATE": tmp + "/state"}), \
            patch("outcome_verification.stop_problem", return_value=""):
        folder = Path(tmp) / ".claude"
        folder.mkdir()
        path = folder / "t.jsonl"
        payload = dict(hook_event_name="Stop", session_id="s", cwd=tmp, transcript_path=str(path))

        def run(said, rows):
            path.write_text("".join(json.dumps(r) + "\n" for r in rows + [final(said)]))
            return ob.hook(dict(payload, last_assistant_message=said)), prompt_hook.take_ready("reply-notes", payload)
        out, left = run(bare, [ASK])
        got = json.loads(out)
        check("decision" not in got and "Your part" in got["hookSpecificOutput"]["additionalContext"], "a held turn carries no error label")
        check(left == "", "and leaves no note")
        read = {"type": "assistant", "sessionId": "s", "timestamp": "2026-12-22T10:00:30Z", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "a.md"}}]}}
        out, left = run("Your part: read it.\n" + REJECTED, [ASK, read])
        check(out == "" and "too long" in left, "a long reply shows him nothing and tells the agent")
        out, left = run("Your part: sign in to Stripe in the open tab.", [ASK, read])
        check("act in stripe" in out and "decision" not in json.loads(out) and left == "", "a vendor step nobody looked up holds the turn, with no error label")
        out, left = run("Your part: rotate the production key.", [ASK])
        check("decision" not in json.loads(out) and "Verify before answering" in out, "a new step with no read at all is held, with no error label")
        check(prompt_hook.take_ready("reply-notes", payload) == "", "a note is given once")
        out, left = run("Nothing needed from you.", [ASK])
        check((out, left) == ("", ""), "a good reply leaves nothing")
        check(json.loads(prompt_hook.stop_feedback("x", {"transcript_path": "/h/.codex/sessions/r.jsonl"}))
              == {"decision": "block", "reason": "x"}, "Codex keeps the only form it reads")
        with patch("prompt_hook.stage_ready", side_effect=OSError("disk full")):
            check(run("Your part: read it.\n" + REJECTED, [ASK, read])[0] == "", "a note that cannot be saved never holds a reply")


test_no_stop_shows_an_error_and_quiet_notes_reach_only_the_agent()

# "Your part" is held to the same proof as "Action needed".
check(av.findings("Your part: approve the migration.", [typed("go")]) != [], "an unverified `Your part` step is caught")
check(av.findings("Your part: nothing.", [typed("go")]) == [], "`Your part: nothing` needs no proof")
check(av.findings(ACCEPTED, [ASK]) == [], "the accepted reply passes the verify check with no read that turn")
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
check("LTV:CAC and revenue per user" in rs.CONTEXT, "a business pick carries both numbers before he reads it (KPIS.md 7)")
check(len(rs.CONTEXT) < 1000 and rs.AGENT_CONTEXT == rs.CONTEXT, "the line names one thing and stays short")
check("aim for 60 words" in rs.CONTEXT and "by default" in rs.CONTEXT and "naming each order" in rs.CONTEXT, "a short answer whose first line names each order")


def test_the_line_fits_what_woke_the_turn():
    """24 Dec: an agent's report got the same line as his question, and 86 of 183 closing messages answered one."""
    agents = ('<hc from="box/t3">report: the change is in</hc>', '<hc>box/t3 done</hc>',
              '<pasted_content id="ab12">\n[from t9z] the walk passed\n</pasted_content id="ab12">',
              '<pasted_content id="ab12">\n<hc from="box/t3">ready</hc>\n</pasted_content id="ab12">',
              "<task-notification>\n<task-id>x1</task-id>\n</task-notification>", "[from the plan check] 3 rows changed",
              'Another Claude session sent a message:\n<agent-message from="a1">done</agent-message>', "t99q: the suite passed")
    his = ("merge #12", "why is the list empty?", "", None, '<pasted_content id="ab12">\nmerge it and tell me why it failed\n</pasted_content>',
           '<hc from="box/t3">ready</hc>\nmerge that one', '<pasted_content id="ab12">\n[from t9z] passed\n</pasted_content>\nwhat does this mean?',
           "from yesterday's session, is the fix live?", "Status: what is left?", "Orchestrator, is t1 done?")
    for text in agents:
        check(rs.context_for(text) == rs.AGENT_CONTEXT, "an agent's or job's message: " + text[:40].replace("\n", " "))
    for text in his:
        check(rs.context_for(text) == rs.CONTEXT, "his, or in doubt his: " + str(text)[:60].replace("\n", " "))
    os.environ["AGENT_DELEGATED_WORKER"] = "1"
    try:
        check(rs.context_for(agents[0]) == "", "a worker's report to its supervisor is never cut to a line")
        brief = 'Judge this diff and report every finding with file and line.'
        check(rs.context_for(brief) == '', 'a human-looking first worker brief is still agent-directed')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'human.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in (typed(brief), typed('What do I need to do now?'))))
            check(rs.context_for('What do I need to do now?', payload={'transcript_path': str(path)}) == rs.CONTEXT,
                  'verified later typed human input keeps the human cap')
    finally:
        os.environ.pop("AGENT_DELEGATED_WORKER")
    for line in (rs.CONTEXT, rs.AGENT_CONTEXT):
        check("LTV:CAC and revenue per user" in line and "read its source this turn" in line, "both keep the checks before a pick")
    check("failure" in rs.AGENT_CONTEXT and "HUMAN_EXCEPTIONS" in rs.AGENT_CONTEXT, "nothing he needs is cut")


test_the_line_fits_what_woke_the_turn()


def test_the_prompt_hook_sends_the_line_for_this_turn():
    import prompt_hook
    from unittest import mock
    for text, line in (('<hc from="box/t3">ready</hc>', rs.AGENT_CONTEXT), ("merge #12", rs.CONTEXT)):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, AGENT_PROMPT_STATE=tmp, AGENT_QUIET_CONTEXT_STATE=tmp), \
                mock.patch.object(prompt_hook, "catalog", return_value=[]), mock.patch.object(prompt_hook, "deferred_context", return_value=""):
            said = prompt_hook.dispatch(dict(hook_event_name="UserPromptSubmit", session_id="fixture", cwd=tmp, prompt=text))
        check(json.loads(said)["hookSpecificOutput"]["additionalContext"].split("\n\n")[-1] == line, "the hook adds it last: " + text)


test_the_prompt_hook_sends_the_line_for_this_turn()


def test_words_per_day_by_what_woke_the_turn():
    at = "2026-03-0%dT12:00:00.000Z"

    def said(n, words, day=1, mid=None, **extra):
        return {"type": "assistant", "timestamp": at % day, **extra,
                "message": {"id": mid or f"m{n}", "stop_reason": "end_turn", "content": [{"type": "text", "text": "word " * words}]}}

    def got(text, kind="human", **extra):
        return {"type": "user", "origin": {"kind": kind}, "message": {"content": text}, **extra}

    def queued(text, mode="prompt", kind="human"):
        return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text, "commandMode": mode,
                                                     "origin": {"kind": kind}}}

    rows = [got("merge #12"), said(1, 130),
            got('<hc from="box/t3">ready</hc>'), said(2, 80),
            got('<pasted_content id="ab12">\nwhy did it fail?\n</pasted_content>'), said(3, 100),
            got('<hc from="box/t3">ready</hc>'), queued("and is it live?"), said(4, 20),  # his mid-run question makes it an answer
            queued("<task-notification>x</task-notification>", "task-notification", "task-notification"), said(5, 30),
            got("Stop hook feedback:\nMissing", isMeta=True), said(6, 10),
            got("show the full detail in chat"), said(7, 400),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            said(8, 500, isSidechain=True),
            got("<command-message>sk:run</command-message> <command-args>the walk</command-args>"), said(9, 50, day=2, mid="split"), said(10, 90, day=2, mid="split"),
            got("Another Claude session sent a message:\n<agent-message>done</agent-message>", "peer", isMeta=True), said(11, 15, day=2)]
    found = rs.closings(json.dumps(r) + "\n" for r in rows)
    check([(k, w) for _, k, w in found] == [("answer", 130), ("agent or job", 80), ("answer", 100), ("answer", 20), ("agent or job", 30),
          ("other", 10), ("asked in full", 0), ("answer", 140), ("agent or job", 15)], "each closing excludes requested full content: " + repr(found))
    table = rs.per_day(found)
    check(table[("2026-03-01", "answer")] == (3, 100, 1), "messages, median and how many over 120: " + repr(table))
    check(table[("2026-03-02", "answer")] == (1, 140, 1) and table[("2026-03-02", "agent or job")] == (1, 15, 0), "by day")
    brief = [{"type": "derived-from", "sessions": [{"via": "subprocess"}]}, got("do the walk"), said(1, 200),
             got("now tell me why"), said(2, 30), got("judge this", entrypoint="sdk-cli"), said(3, 500)]
    check([k for _, k, _ in rs.closings(json.dumps(r) + "\n" for r in brief)] == ["agent or job", "answer", "agent or job"],
          "a launched chat's brief and a headless run are not him")
    check(rs._read_words("Merged and live.\n\nQuestions\n1. Ship the other one too?\n\n| a table | is not read |") == 10,
          "the closing block is read, a table is not")
    with tempfile.TemporaryDirectory() as tmp:
        chat = Path(tmp) / ".claude/projects/p/abc123.jsonl"
        chat.parent.mkdir(parents=True)
        now = __import__("time").strftime("%Y-%m-%dT%H:%M:%S.000Z", __import__("time").gmtime())
        chat.write_text("".join(json.dumps(dict(r, timestamp=now) if "timestamp" in r else r) + "\n" for r in rows[:2]))
        run = __import__("subprocess").run([sys.executable, str(HERE / "reply_shape.py"), "kinds", "--chat", "abc"],
                                           env=dict(os.environ, HOME=tmp), capture_output=True, text=True)
        check(run.returncode == 0 and "answer: 1 messages, median 130 words, 1 over 120 (100%)" in run.stdout
              and "1 chats." in run.stdout, "the command prints it: " + run.stdout + run.stderr)


test_words_per_day_by_what_woke_the_turn()
test_a_resumed_judge_in_codex_is_nobody_he_typed_to()

def test_a_time_for_the_first_item_needs_its_sum():
    import datetime
    from unittest import mock
    import finish_time
    now = datetime.datetime(2026, 2, 3, 10, 0).astimezone()
    items, told = [{"pr": "501"}, {"pr": "502"}], []
    def held(said, leads=True):
        return rs.unmeasured_time(said, {}, items, lambda p: told.append(1) or leads, now)
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, AGENT_STEP_TIMES=os.path.join(d, "steps.jsonl")):
        late = "The gift test #501 is ready about 13:00."
        check("--pr 501 --at 13:00" in held(late), "a guess for the first item passed")
        check(not held(late, leads=False), "another chat was held")
        told.clear()
        for fine in ("The other one #502 is ready about 13:00.", "#501 was merged; nothing needed from you.", "Lunch is about 13:00.", "#501 went live at 09:10."):
            check(not held(fine), f"held: {fine}")
        check(not told, "the transcript was read for a reply that promises nothing")
        finish_time.note_promise("501", now.replace(hour=13).timestamp(), 780, now=now.timestamp())
        check(not held(late), "a time worked out from its steps was held")
        check(held("The gift test #501 is ready about 15:00."), "a later time than the worked-out one passed")


test_a_time_for_the_first_item_needs_its_sum()

def test_requested_human_content_stays_whole():
    listing = '\n'.join(f'{i}. ' + 'required detail ' * 30 for i in range(1, 21))
    text = 'Nothing needed from you.\n' + listing
    for prompt in ('/sk:orchestrator-status', 'please run /sk:orchestrator-status', 'all inclusive update for the meeting', 'give me a prompt to paste'):
        check(rs.problems(text, prompt) == {}, 'requested content remains whole: ' + prompt)
    check('long' in rs.problems(text), 'unrequested long output still gets a length note')
    check('long' in rs.problems('Nothing needed from you. ' + 'extra surrounding prose ' * 100 + '\n' + listing,
                               '/sk:orchestrator-status'), 'typed skill leaves surrounding prose measured')


test_requested_human_content_stays_whole()

print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
