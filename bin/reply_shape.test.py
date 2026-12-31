#!/usr/bin/env python3
"""bin/reply_shape.py: who woke a turn, which replies answered him, and the one line each prompt carries."""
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
import outbound_message as om
import answer_verification as av
import reply_shape as rs

FAILS = []


def check(cond, msg):
    print(("ok    " if cond else "FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


ACCEPTED = """**No, you don't need to reinstall anything now.** I install test builds over the cable myself.

**Your part now:** leave the phone plugged in with the app open.

**Later, once:** after [#12](https://example.com/pull/12) merges, you'll install the final version from the store's link, because that's the build customers will get. I'll remove the test one and open the link on your phone, so you just tap **Install**."""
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






test_a_launched_chat_starts_with_an_agents_prompt_and_goes_on_with_his()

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





# "Your part" is held to the same proof as "Action needed".
check(av.findings("Your part: approve the migration.", [typed("go")]) != [], "an unverified `Your part` step is caught")
check(av.findings("Your part: nothing.", [typed("go")]) == [], "`Your part: nothing` needs no proof")
check(av.findings(ACCEPTED, [ASK]) == [], "the accepted reply passes the verify check with no read that turn")

# The style and the prompt line say the same: the answer first, no count.
style = (HERE.parent / "output-styles/tldr.md").read_text()
check("keep-coding-instructions: true" in style, "the style keeps the coding instructions")
name = re.search(r"^name: (.+)$", style, re.M).group(1)
check(json.loads((HERE.parent / "settings.json").read_text()).get("outputStyle") == name, "settings.json selects the style")
check(all("as short as lets him act" in " ".join(t.split()) and "120 words" not in t for t in (style, rs.CONTEXT)), "style and prompt line give the goal, no count")
check("LTV:CAC and revenue per user" in rs.CONTEXT, "a business pick carries both numbers before he reads it (KPIS.md 7)")
check(len(rs.CONTEXT) < 1000 and len(rs.AGENT_CONTEXT) < 1000, "the lines stay short")
check("send him nothing, or one line" in rs.AGENT_CONTEXT and "Line 1 answers him" not in rs.AGENT_CONTEXT,
      "a turn he did not start asks for no report")


def test_the_line_fits_what_woke_the_turn():
    """24 Dec: an agent's report got the same line as his question, and 86 of 183 closing messages answered one."""
    agents = ('<hc from="box/t3">report: the change is in</hc>', '<hc>box/t3 done</hc>',
              '<pasted_content id="ab12">\n[from t9z] the walk passed\n</pasted_content id="ab12">',
              '<pasted_content id="ab12">\n<hc from="box/t3">ready</hc>\n</pasted_content id="ab12">',
              "<task-notification>\n<task-id>x1</task-id>\n</task-notification>", "[from the plan check] 3 rows changed",
              'Another Claude session sent a message:\n<agent-message from="a1">done</agent-message>', "t99q: the suite passed")
    his = ("merge #12", "why is the list empty?", "", None, '<pasted_content id="ab12">\nmerge it and tell me why it failed\n</pasted_content>',
           '<hc from="box/t3">ready</hc>\nmerge that one', '<pasted_content id="ab12">\n[from t9z] passed\n</pasted_content>\nwhat does this mean?',
           "from yesterday's session, is the fix live?", "Status: what is left?", "Orchestrator, is t1 done?",
           # His typed words keep his line, also where they look like a sender's: a question to a role, words under a paste
           # that came without its wrapper, and his own order when an agent relays it.
           "Orchestrator: what's waiting on me?", "[from t9z] the walk passed\nis that live?",
           '<hc from="box/t3">[from decision ledger] Simon ordered #12 merged. His signed order is on your machine.</hc>',
           '<hc from="box/t3">FORWARD from t9z (Simon typed, verbatim, 2026-12-30T09:00:00Z):\n> merge 12</hc>',
           '<pasted_content id="ab12">\n<hc from="box/t3">[from t9z] FORWARD from t9z (Simon typed, verbatim, now):\n> merge 12</hc>\n</pasted_content id="ab12">',
           "[from t9z] FORWARD from t9z (Simon typed, verbatim, now):\n> merge 12")
    # A report that only speaks of what he typed, and a program's note of several lines that came without its wrapper: no word of his.
    agents += ('<hc from="box/t3">Checked: Simon typed "merge 12" at 09:00, it is merged.</hc>', "[from t9z] Simon (in t1) typed merge 12, done.",
               '<hc from="box/t3">Done. The relay said FORWARD from t9z (Simon typed, verbatim, now).</hc>',
               "[from lost-report] box/t3 (walk) could not deliver this to t9z at 15:52. Answer it there:\n\nthe walk passed",
               "[from obligation safety net] 1 rows new or changed; 0 of the 1 are asks he typed.\n- machine-health | owner t9z | no proof yet")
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
    check(all(w in rs.AGENT_CONTEXT for w in ("failure", "block, risk or cost", "only he can take", "full text", "he still waits for",
                                              "promised time that moved")), "nothing he needs is cut")
    check("this message is not his" in rs.AGENT_CONTEXT and "still gets its answer" in rs.AGENT_CONTEXT,
          "an agent's message in the middle of his turn leaves his answer owed")
    check("whose check still runs is named as open" in rs.AGENT_CONTEXT, "a worker's first reading is no verdict yet")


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


def test_an_agents_message_gets_the_line_once_per_context_window():
    woke = '<hc from="box/t3">ready</hc>'
    claude = [{"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [rs.AGENT_CONTEXT]}},
              {"type": "system", "subtype": "compact_boundary"}]
    codex = [{"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                   "content": [{"type": "input_text", "text": rs.AGENT_CONTEXT}]}},
             {"type": "compacted", "payload": {}}]
    read_it = {"type": "user", "message": {"content": [{"type": "tool_result", "content": rs.AGENT_CONTEXT}]}}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chat.jsonl"
        for host, (held, compaction) in (("claude", claude), ("codex", codex)):
            for rows, line, why in (([], rs.AGENT_CONTEXT, "a new chat"), ([held], "", "it stands in the window"),
                                    ([held, compaction], rs.AGENT_CONTEXT, "a compaction took it"),
                                    ([compaction, held], "", "given again since the compaction"),
                                    ([read_it], rs.AGENT_CONTEXT, "a file the chat read is no hint of its own")):
                path.write_text("".join(json.dumps(r) + "\n" for r in rows))
                check(rs.context_for(woke, payload={"transcript_path": str(path)}) == line, host + ": " + why)
        path.write_text(json.dumps(claude[0]) + "\n")
        check(rs.context_for("merge #12", payload={"transcript_path": str(path)}) == rs.CONTEXT, "his message keeps its line every time")


test_an_agents_message_gets_the_line_once_per_context_window()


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
    check([(k, w) for _, k, w, _ in found] == [("answer", 130), ("agent or job", 80), ("answer", 100), ("answer", 20), ("agent or job", 30),
          ("other", 10), ("asked in full", 0), ("answer", 140), ("agent or job", 15)], "each closing excludes requested full content: " + repr(found))
    table = rs.per_day(found)
    check(table[("2026-03-01", "answer")] == (3, 100, 0), "messages and median: " + repr(table))
    check(table[("2026-03-02", "answer")] == (1, 140, 0) and table[("2026-03-02", "agent or job")] == (1, 15, 0), "by day")
    # Until 31 Dec 2026 only "Correction:" counted, half of the replies that take an answer back.
    replies = {"**Correction on the count:** 14, not 12.": True, "I was wrong: it is still there.": True, "One correction: it runs.": True,
               "The correction round is done.": False, "Merged and live.": False}
    say = lambda text, n: {**said(n, 5), "message": {**said(n, 5)["message"], "content": [{"type": "text", "text": text}]}}  # noqa: E731
    back = rs.closings(json.dumps(r) + "\n" for n, text in enumerate(replies) for r in (got("so?"), say(text, 60 + n)))
    check([b for *_, b in back] == list(replies.values()), "a reply that takes an earlier answer back is counted: " + repr(back))
    brief = [{"type": "derived-from", "sessions": [{"via": "subprocess"}]}, got("do the walk"), said(1, 200),
             got("now tell me why"), said(2, 30), got("judge this", entrypoint="sdk-cli"), said(3, 500)]
    check([k for _, k, *_ in rs.closings(json.dumps(r) + "\n" for r in brief)] == ["agent or job", "answer", "agent or job"],
          "a launched chat's brief and a headless run are not him")
    check(rs.words("Merged and live.\n\nQuestions\n1. Ship the other one too?\n\n| a table | is not read |") == 10,
          "the closing block is read, a table is not")
    with tempfile.TemporaryDirectory() as tmp:
        chat = Path(tmp) / ".claude/projects/p/abc123.jsonl"
        chat.parent.mkdir(parents=True)
        now = __import__("time").strftime("%Y-%m-%dT%H:%M:%S.000Z", __import__("time").gmtime())
        chat.write_text("".join(json.dumps(dict(r, timestamp=now) if "timestamp" in r else r) + "\n" for r in rows[:2]))
        run = __import__("subprocess").run([sys.executable, str(HERE / "reply_shape.py"), "kinds", "--chat", "abc"],
                                           env=dict(os.environ, HOME=tmp), capture_output=True, text=True)
        check(run.returncode == 0 and "answer: 1 messages, median 130 words" in run.stdout
              and "1 chats" in run.stdout, "the command prints it: " + run.stdout + run.stderr)
        (chat.parent / "worker.jsonl").write_text("".join(json.dumps(dict(r, timestamp=now) if "timestamp" in r else r) + "\n" for r in rows[2:4]))
        with __import__("unittest").mock.patch.dict(os.environ, HOME=tmp):
            both, his = rs.recent_closings(1)[1], rs.recent_closings(1, his_chats=True)[1]
        check(sorted(k for _, k, *_ in both) == ["agent or job", "answer"] and [k for _, k, *_ in his] == ["answer"],
              "a chat he never typed in adds nothing to what he finds: " + repr((both, his)))
        stamped = lambda some, at_: "".join(json.dumps(dict(r, timestamp=at_) if "timestamp" in r else r) + "\n" for r in some)  # noqa: E731
        (chat.parent / "fork.jsonl").write_text(stamped(rows[:2], now))  # a forked chat holds its parent's replies again
        (chat.parent / "old.jsonl").write_text(stamped([got("why?"), said(20, 5)], "2026-01-01T00:00:00.000Z")
                                               + stamped([got('<hc from="box/t3">ready</hc>'), said(21, 70)], now))
        with __import__("unittest").mock.patch.dict(os.environ, HOME=tmp):
            his = rs.recent_closings(1, his_chats=True)[1]
        check(sorted((k, w) for _, k, w, _ in his) == [("agent or job", 70), ("answer", 130)],
              "one count per message, and a chat he typed in before the window stays: " + repr(his))


test_words_per_day_by_what_woke_the_turn()




def test_what_he_asked_for_in_full_is_not_counted():
    listing = '\n'.join(f'{i}. ' + 'required detail ' * 30 for i in range(1, 21))
    for prompt in ('all inclusive update for the meeting', 'give me a prompt to paste', 'show the plan in full'):
        check(rs.words('Nothing needed from you.\n' + listing, prompt) == 0, 'requested content is not counted: ' + prompt)
    check(rs.words('Nothing needed from you.\n' + listing, '/sk:orchestrator-status') == 4, 'the list of a typed skill is not counted')
    check(rs.words('Nothing needed from you.\n' + listing) > 1000, 'the rest is')


test_what_he_asked_for_in_full_is_not_counted()

def test_a_wall_of_text_is_counted_at_once():
    import time
    for wall in ("1." + " " * 200000 + "zzz", "](" * 100000, "nothing " * 25000):
        began = time.process_time()
        rs.words(wall)
        check(time.process_time() - began < 2, "a wall of text is counted at once")


test_a_wall_of_text_is_counted_at_once()

print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
