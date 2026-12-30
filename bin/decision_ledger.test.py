#!/usr/bin/env python3
"""Pins bin/decision_ledger.py and its native decision journal: an order binds only through his own words or the one PR
in the message he answered, only a named order reaches a worker, a withdrawn one is taken back. The 28 Nov 2026 words
("when you're done, auto merge" typed while the PR did not exist, "not A, the one you're working on now") now stay open and
ask once: a model's guess bound such an order to the wrong PR (24 Dec 2026). The guard allows B and denies A, a later hold
blocks, and the ledger survives a restart (each hook call is a new process). No model call: the Haiku step runs on
CLAUDE_HAIKU_JUDGE_STUB."""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from unittest.mock import patch
from pathlib import Path
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "bin" / "decision_ledger.py"
FAILURES: list = []
TMP = Path(tempfile.mkdtemp(prefix="decision-ledger-"))
PROJECT = TMP / "project"
STUB = TMP / "stub.json"
PRS = TMP / "prs.json"
M1 = "merge the banner label PR when its checks pass"
M2 = "merge the banner label PR after it is ready"
M3 = "merge the banner label PR once CI passes"
A, B = "1528", "1556"


def check(ok: bool, msg: str) -> None:
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def test_an_unpinned_class_lookup_does_no_login_or_journal_read(dl):
    import monitoring_only
    head = 'a' * 40
    with patch.object(monitoring_only, 'origin_slug', side_effect=AssertionError('unneeded origin read')), \
         patch.object(dl, '_session_worker_login', side_effect=AssertionError('unneeded login read')), \
         patch.object(dl, 'policy_states', side_effect=AssertionError('unneeded journal read')):
        for facts in (None, {}, {'number': 7, 'url': 'https://github.com/o/r/pull/7', 'headRefOid': 'b'*40}):
            check(dl.class_order_for(PROJECT, '7', facts, 'o/r', head) is None,
                  'an unpinned class request is rejected before any route or journal read')
    facts = dict(number=7, url='https://github.com/o/r/pull/7', headRefOid=head)
    with patch.object(monitoring_only, 'origin_slug', return_value='o/r'), \
         patch.object(monitoring_only, 'spec_for', return_value=({}, None)), \
         patch.object(dl, '_class_lookup', return_value={'checked': True}) as lookup:
        check(dl.class_order_for(PROJECT, '7', facts, 'o/r', head, state={}) == {'checked': True},
              'a pinned request still reaches the full class decision owner')
        check(lookup.call_count == 1, 'the pinned request is checked once')


def setup() -> dict:
    (TMP / "bin").mkdir()
    gh = TMP / "bin" / "gh"
    gh.write_text(f"#!/bin/sh\ncat {PRS}\n")
    gh.chmod(0o755)
    PROJECT.mkdir()
    env = {**os.environ, "PATH": f"{TMP / 'bin'}:{os.environ['PATH']}", "CLAUDE_HAIKU_JUDGE": "on",
           "CLAUDE_HAIKU_JUDGE_STUB": str(STUB), "CLAUDE_HAIKU_JUDGE_HOME": str(TMP / "hj"),
           "DECISION_LEDGER_HOME": str(TMP / "state"), "AGENT_QUIET_CONTEXT_STATE":str(TMP/"digest"), "CLAUDE_PROJECT_DIR": str(PROJECT)}
    env.update(AGENT_SENDS_STORE=str(TMP / "sends.jsonl"), AGENT_MACHINE_REGISTRY=str(TMP / "no-machines.json"))
    env.pop("AGENT_DELEGATED_WORKER", None)
    os.environ["AGENT_ORCHESTRATOR_LOG"] = env["AGENT_ORCHESTRATOR_LOG"] = str(TMP / "orchestrator-log.jsonl")  # never this machine's own
    for ambient in (env, os.environ):  # a run started by a headless chat must still play his chat
        ambient.pop("CLAUDE_CODE_ENTRYPOINT", None)
    os.environ.update({k: v for k, v in env.items() if k.startswith(("CLAUDE_", "DECISION_", "AGENT_SENDS", "AGENT_MACHINE_REG"))})
    return env


def decision_lines(kind: str = "decision", text: str | None = None) -> list:
    """The ledger's lines of one record kind (all of them when text is None: the file now)."""
    text = (PROJECT / ".context" / "decisions.jsonl").read_text() if text is None else text
    return [line for line in text.splitlines() if f'"t": "{kind}"' in line]

def prs(*rows) -> None:
    PRS.write_text(json.dumps([{"number": int(n), "title": t, "headRefName": b} for n, t, b in rows]))


NOTHING = {"ok": False, "reason": "none", "data": {"decisions": [], "numbers": []}}  # the model answers, and finds no order and no hold


def stub(table: dict) -> None:
    STUB.write_text(json.dumps({**table, "decision-extract": table.get("decision-extract", NOTHING)}))


# Execute the actual foreground receipt capture, then drain its worker synchronously in fixtures.
# No fixture can leave a child writing to the next test's project.
INLINE_HOOK = [sys.executable, "-c", """import sys,io,json
from pathlib import Path
sys.path.insert(0,str(Path(sys.argv[1]).parent))
import decision_ledger
raw=sys.stdin.read()
event=json.loads(raw).get("hook_event_name")
sys.stdin=io.StringIO(raw)
result=decision_ledger.main(["hook"])
if result==0 and event in ("UserPromptSubmit","SessionStart"):
    sys.stdin=io.StringIO(raw)
    decision_ledger.hand_over=lambda root: None
    result=decision_ledger.main(["refresh"])
    root=decision_ledger.root_of(json.loads(raw).get("cwd"))
    if decision_ledger.words_waiting(root):  # a slow machine: the reader it would start reads here
        decision_ledger.drain_waiting(root,decision_ledger.open_prs(root))
sys.exit(result)
""",str(ENGINE)]


def hook(env: dict, payload: dict) -> str:
    r = subprocess.run(INLINE_HOOK, input=json.dumps({"cwd": str(PROJECT), **payload}),
                       capture_output=True, text=True, env=env, timeout=30)
    check(r.returncode == 0, f"hook exits 0 (got {r.returncode}: {r.stderr[-200:]})")
    return r.stdout


def prompt(env: dict, text: str) -> str:
    return hook(env, {"hook_event_name": "UserPromptSubmit", "prompt": text, "session_id": "s1"})


def replied(env: dict, text: str, reply: str) -> str:
    """His prompt under a message that is already in the transcript."""
    path = TMP / "answered.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                                "content": [{"type": "text", "text": reply}]}}) + "\n")
    out = hook(env, {"hook_event_name": "UserPromptSubmit", "prompt": text, "session_id": "s1", "transcript_path": str(path)})
    with path.open("a") as chat:  # the chat gets his row after the hook
        chat.write(json.dumps({"type": "user", "sessionId": "s1", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "promptSource": "typed",
                               "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}, separators=(",", ":")) + "\n")
    return out


def decision(action, quote, target="", text="", exclude=(), condition="when_done", supersedes=()):
    return {"ok": True, "reason": "decision", "data": {"decisions": [{
        "action": action, "target": target, "target_text": text, "exclude": list(exclude), "condition": condition,
        "quote": quote, "supersedes": list(supersedes)}]}}


QUEUE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["pr", "view"]:
    print(json.dumps({"state": os.environ["Q_STATE"], "headRefOid":"a"*40,"url": "https://github.com/o/r/pull/" + a[2]}))
elif a[:2] == ["api", "graphql"]:
    entry = {"state": "QUEUED"} if os.environ.get("Q_QUEUED") == "1" else None
    node = {"state": os.environ["Q_STATE"], "headRefOid":"a"*40,"mergeQueueEntry": entry}
    if os.environ.get("Q_AUTO") == "1":
        node["autoMergeRequest"] = {"enabledAt": "2026-12-08T11:00:00Z"}
    if os.environ.get("Q_TIMELINE") is not None:
        node["timelineItems"] = {"nodes": [{"__typename": "AddedToMergeQueueEvent", "createdAt": t}
                                           for t in os.environ["Q_TIMELINE"].split()]}
    print(json.dumps({"data": {"repository": {"pullRequest": node}}}))
else:
    print(open(os.environ["Q_PRS"]).read())
'''


def queue_gh(env: dict, state: str, queued: bool = False, auto: bool = False, timeline=None) -> None:
    """The fake gh for following a queued merge: the PR's state, whether it sits in the merge queue, whether auto-merge
    is armed and (a list of ISO times) when its timeline shows it added to the queue."""
    (TMP / "bin" / "gh").write_text(QUEUE_GH)
    env.update(Q_STATE=state, Q_QUEUED="1" if queued else "0", Q_PRS=str(PRS), Q_AUTO="1" if auto else "0")
    env.pop("Q_TIMELINE", None)
    if timeline is not None:
        env["Q_TIMELINE"] = " ".join(timeline)


def order_binding(env: dict, dl) -> None:
    """2026-12-08: a merge word naming no PR binds to nothing; a logged order is read with no model call; a merge run
    that never queued and a re-armed auto-merge are no "left the merge queue" ejections."""
    check(dl.binds_nothing("merge v") and dl.binds_nothing("ok merge"), "'merge v' / 'ok merge' bound to something")
    check(not dl.binds_nothing("ok when you are done auto merge") and not dl.binds_nothing("merge it")
          and not dl.binds_nothing("merge all") and not dl.binds_nothing("merge #1923"),
          "a descriptive, referent, 'all' or numbered order was treated as naming no PR")
    six = "the PRs in the offered merge command (#1923, #1719, #1647, #1387, #1351, #1809)"
    prs(("1923", "Fix A", "a"), ("1809", "Fix B", "b"))
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    stub({"decision-extract": decision("merge", "merge v", text=six, condition="now"),
          "decision-bind": {"ok": True, "reason": "match", "data": {"pr": "1923"}}})
    prompt(env, "merge v")
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before, "'merge v' was logged as a merge order")
    # The line the old extractor logged on 8 Dec (decision a2195b01) is never bound to a PR.
    dl.append(PROJECT, {"t": "decision", "id": "bare0001", "session": "s1", "action": "merge", "target": "",
                        "target_text": six, "exclude": [], "condition": "now", "quote": "merge v", "supersedes": [],
                        "open_before": ["1923", "1809"], "head": ""})
    dl.bind(PROJECT, [{"number": "1923", "title": "Fix A", "branch": "a"}])
    check(dl.replay(PROJECT)["bare0001"]["pr"] == "", "the logged 'merge v' was bound to #1923")
    # Today's exact sequence: the old engine bound a2195b01 to #1923 (line 309), then Simon typed the retraction.
    # It cancels that inferred order and leaves an explicit "merge #1809" he typed standing.
    dl.append(PROJECT, {"t": "bind", "id": "bare0001", "pr": "1923"})
    dl.append(PROJECT, {"t": "decision", "id": "exp01809", "session": "s1", "action": "merge", "kind": "explicit",
                        "target": "1809", "target_text": "", "exclude": [], "condition": "now", "quote": "merge #1809",
                        "supersedes": [], "open_before": ["1809"], "head": ""})
    stub({})
    prompt(env, "wait i didn't tell you to merge them all")
    state = dl.replay(PROJECT)
    check(state["bare0001"]["status"] == "cancelled", "the retraction did not cancel the bound 'merge v' order")
    check(state["exp01809"]["status"] == "pending", "a numberless retraction cancelled an explicit 'merge #1809'")
    check(dl.retract(PROJECT, "I never told you to merge #1809") == ["exp01809"]
          and dl.replay(PROJECT)["exp01809"]["status"] == "cancelled", "a retraction naming #1809 did not cancel it")
    # #1350: a numbered order is found with no decision-bind call, while unbound descriptive orders wait.
    dl.append(PROJECT, {"t": "decision", "id": "desc0001", "session": "s1", "action": "merge", "target": "",
                        "target_text": "the docs fix", "exclude": [], "condition": "when_ready",
                        "quote": "merge the docs fix when green", "supersedes": [], "open_before": [], "head": ""})
    dl.append(PROJECT, {"t": "decision", "id": "num00001", "session": "s1", "action": "merge", "kind": "explicit",
                        "target": "1350", "target_text": "", "exclude": [], "condition": "now", "quote": "merge #1350",
                        "supersedes": [], "open_before": ["1350"], "head": "a" * 40})
    check(dl.explicit_orders("merge #1785 If it makes the interface consistent, and it, was a legitimate regression, "
                             "and it was not intentional.") == [("1785", "merge #1785 If it makes the interface "
                             "consistent, and it, was a legitimate regression, and it was not intentional.", True)],
          "an order with conditions beyond the bar was logged as unconditional")
    # #1924: a merge run the guard refused never queued: no "left the merge queue" demand.
    run_merge = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_input": {"command": "gh pr " + "merge 1350 --squash"}}
    hook(env, run_merge)
    queue_gh(env, "OPEN", timeline=[])
    out = prompt(env,"thanks")
    check("left the merge queue" not in out, f"a merge that never queued was surfaced as an ejection: {out[:160]}")
    check(dl.replay(PROJECT)["num00001"]["status"] == "pending" and not dl.replay(PROJECT)["num00001"].get("ejected"),
          "a never-queued merge did not return to pending without an ejection")
    # #1350 re-armed: auto-merge set with no queue entry yet is still queued.
    hook(env, run_merge)
    queue_gh(env, "OPEN", auto=True)
    out = prompt(env,"thanks")
    check("left the merge queue" not in out and dl.replay(PROJECT)["num00001"]["status"] == "queued",
          f"an armed auto-merge was read as an ejection: {out[:160]}")
    # A real ejection still asks for the re-queue once: added to the queue after the run, then out of it.
    queue_gh(env, "OPEN", timeline=["2999-01-01T00:00:00Z"])
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check(not out,"queue ejection created a visible Stop acknowledgement")
    out = prompt(env,"thanks")
    check("left the merge queue" in out and "#1350" in out, f"a real ejection was not surfaced: {out[:160]}")
    (TMP / "bin" / "gh").write_text(f"#!/bin/sh\ncat {PRS}\n")


def finish_line(env: dict, dl) -> None:
    """A typed finish-line order merges the named PR and up to 3 follow-up fix PRs opened after it; the PR body's
    'Follow-up fix for #N' only binds, pasted or negated words never order, and the limit and holds apply."""
    order = dl.finish_line_order
    cases = [("/sk:ship-finish-line-merge-or-close 1533 1546", ("1533", "1546")),
             ("take #12 and #34 to the finish line please", ("12", "34")),
             ("don't take #12 to the finish line", ()),
             ('<pasted_content id="x">take #12 to the finish line</pasted_content> thoughts?', ()),
             ("```\ntake #12 to the finish line\n```", ()),
             ("is the finish line skill done?", ())]
    for text, want in cases:
        check(order(text)[0] == want, f"finish_line_order({text[:50]!r}) gave {order(text)[0]}, want {want}")

    project = TMP / "fl-project"
    project.mkdir()
    fenv = {**env, "CLAUDE_PROJECT_DIR": str(project), "DECISION_LEDGER_NOW": "2026-03-01T10:00:00"}
    r = subprocess.run(INLINE_HOOK, capture_output=True, text=True, env=fenv, timeout=30,
                       input=json.dumps({"cwd": str(project), "hook_event_name": "UserPromptSubmit",
                                         "prompt": "/sk:ship-finish-line-merge-or-close 1533 1546", "session_id": "s2"}))
    check(r.returncode == 0, f"finish-line prompt hook failed: {r.stderr[-200:]}")
    logged = [d for d in dl.replay(project).values() if d.get("kind") == "finish-line"]
    check(sorted(d["pr"] for d in logged) == ["1533", "1546"], f"finish-line decisions logged: {logged}")


def order_quote(env: dict, dl) -> None:
    """quote <id> (order_quote): the words of a live merge order, the waiver text intent-ledger.sh gate accepts as
    "[order <id>]"; a forged, held or unknown id prints nothing, and a verified relay token stands in for a decision
    logged on another machine (references/testing-strategy.md § A merge order waives evidence-only rows)."""
    said = "merge when ready the walked PR 9101"
    dl.append(PROJECT, {"t": "decision", "id": "oq-merge", "action": "merge", "target": "9101", "quote": said})
    check(dl.order_quote(PROJECT, "oq-merge") == said, "a live merge order's quote was not returned")
    r = subprocess.run([sys.executable, str(ENGINE), "quote", "oq-merge", "--root", str(PROJECT)], env=env,
                       capture_output=True, text=True)
    check(r.returncode == 0 and r.stdout.strip() == said, f"quote <id> did not print the order: {r.stdout}{r.stderr}")
    r = subprocess.run([sys.executable, str(ENGINE), "quote", "oq-none", "--root", str(PROJECT)], env=env,
                       capture_output=True, text=True)
    check(r.returncode == 1 and not r.stdout, "quote of an unknown id printed or passed")
    with open(PROJECT / ".context" / "decisions.jsonl", "a") as f:
        f.write(json.dumps({"t": "decision", "id": "oq-forged", "action": "merge", "target": "9101",
                            "quote": said, "sig": "0" * 64}) + "\n")
    check(dl.order_quote(PROJECT, "oq-forged") == "", "a forged order's quote was returned")
    dl.append(PROJECT, {"t": "decision", "id": "oq-hold", "action": "hold", "target": "9101", "quote": "hold 9101"})
    check(dl.order_quote(PROJECT, "oq-merge") == "" and dl.order_quote(PROJECT, "oq-hold") == "",
          "a held order, or the hold itself, returned a quote")
    import datetime as _dt
    stamp = _dt.datetime.now(_dt.timezone.utc)
    token = {"t": "relay", "id": "oq-relayed", "action": "merge", "pr": "9102", "repo": "o/r",
             "quote": "merge 9102 when ready", "ts": stamp.isoformat(timespec="seconds"),
             "expires": (stamp + _dt.timedelta(hours=1)).isoformat(timespec="seconds")}
    token["sig"] = dl._relay_sig(token)
    dl.receive(dict(token))
    check(dl.order_quote(PROJECT, "oq-relayed") == "merge 9102 when ready",
          "a verified relayed merge order's quote was not returned")


def order_survives_timeouts(env: dict, dl) -> None:
    """The 2026-12-09 #2043 case: Simon typed "ok so do that ie automerge" answering a hand-back about merging #2043,
    the decision-extract model step timed out, nothing was logged, and the merge guard refused the merge for hours
    while its own judge timed out. A timed-out extraction is kept and retried at Stop, the logged order then lets the
    guard merge with every model step timing out, and an order logged in another session counts in the session
    holding the PR. Fails on the code before this change (no unextracted record, no session parameter)."""
    said = "ok so do that ie automerge"
    os.environ["CLAUDE_PROJECT_DIR"] = env["CLAUDE_PROJECT_DIR"] = str(PROJECT)  # an earlier case points it elsewhere
    prs(("2043", "Backfill missed upgrades to Meta", "abc-2043-backfill"), ("2044", "Other fix", "abc-2044"))
    stub({"decision-extract": "timeout", "decision-bind": "timeout"})
    replied(env, said, "The backfill in PR #2043 is ready. Merge it when its checks pass, or do you want to look first?")
    check(not any(d.get("pr") == "2043" for d in dl.replay(PROJECT).values()),
          "fixture: a timed-out extraction logged a decision")
    check('"t": "unextracted"' in (PROJECT / ".context" / "decisions.jsonl").read_text(),
          "#2043: a timed-out extraction of a merge order was dropped, not kept for a retry")
    stub({"decision-extract:automerge": decision("merge", said, target="2043", condition="now"),
          "decision-bind": "timeout"})
    hook(env, {"hook_event_name": "SessionStart", "session_id": "s1"})
    # Since 29 Dec 2026 a number outside the merge question binds nothing: the order is kept in his words and asked back.
    check(any(not d.get("pr") and d["action"] == "merge" and d["quote"] == said and d["target_text"] == said
              for d in dl.replay(PROJECT).values()), "#2043: the retried extraction did not log the merge order")
    stub({"decision-extract": "timeout", "decision-bind": "timeout"})
    # Repeated extraction failure is bookkeeping. The original session gets one quiet next-prompt notice.
    dl.append(PROJECT,dict(t='unextracted',id='lost-fixture',session='s-lost',
                           data={'message':'merge the named release when ready'}))
    for _ in range(dl.UNEXTRACTED_TRIES-1):
        dl.append(PROJECT,dict(t='extract_try',id='lost-fixture'))
    check(not hook(env,dict(hook_event_name='Stop',session_id='s-lost')),'unread merge request blocked Stop')
    def digest(sid):
        return hook(env,dict(hook_event_name='UserPromptSubmit',session_id=sid,prompt='thanks'))
    check('Extraction timed out' not in digest('s-other'),'lost notice crossed sessions')
    check('Extraction timed out' in digest('s-lost') and not digest('s-lost'),
          'lost notice was missing or repeated')

CARRY_GH = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
data = json.load(open(os.environ["CARRY_GH_DATA"]))
if a[:2] == ["pr", "view"]:
    print(json.dumps(data["views"].get(a[2], {})))
elif a[:2] == ["pr", "list"]:
    print(json.dumps(data["list"]))
else:
    sys.exit(1)
"""
REPO = "https://github.com/acme/app/pull/"


def carry_data(views: dict, rows: list) -> None:
    (TMP / "carry.json").write_text(json.dumps({"views": views, "list": rows}))


def pr_row(n, title, branch, body="", login="dev-a", state="OPEN", head="c" * 40):
    return {"number": int(n), "state": state, "author": {"login": login}, "title": title, "headRefName": branch,
            "url": REPO + str(n), "body": body, "headRefOid": head}


def merge_orders_not_lost(env: dict, dl) -> None:
    """2026-12-10, Simon: "merge the ones that I've asked you to merge ... fix this once and for all". Four ways his
    merge order got lost, each pinned with his exact words: (1) "merge #2116 when ready", typed word for word from the
    hand-back's `Action needed: say "merge #2116 when ready"`, was dropped as an echo of that reply; (2) the orders for
    #2004 and #1997 were cancelled when a clean re-cut replaced each PR (#2128, #2116), so he had to type the new
    numbers; (3) his numberless re-confirmation logged a descriptive order that could bind to a PR he never named;
    (4) "i will tell david to merge his own prs" was bound to #2128."""
    g = dl._typed()
    project = TMP / "carry-project"
    project.mkdir()
    subprocess.run(["git","init","-q",str(project)],check=True)
    subprocess.run(["git","-C",str(project),"remote","add","origin","https://github.com/acme/app.git"],check=True)
    cenv = {**env, "CLAUDE_PROJECT_DIR": str(project), "CARRY_GH_DATA": str(TMP / "carry.json")}
    os.environ.update(CLAUDE_PROJECT_DIR=str(project), CARRY_GH_DATA=str(TMP / "carry.json"))
    gh_dir = TMP / "carry-bin"
    gh_dir.mkdir()
    (gh_dir / "gh").write_text(CARRY_GH)
    (gh_dir / "gh").chmod(0o755)
    cenv["PATH"] = f"{gh_dir}:{env['PATH']}"
    old_path = os.environ["PATH"]
    os.environ["PATH"] = cenv["PATH"]

    def say(text: str, session: str = "s9", transcript: str = "") -> str:
        r = subprocess.run(INLINE_HOOK, capture_output=True, text=True, env=cenv, timeout=60,
                           input=json.dumps({"cwd": str(project), "hook_event_name": "UserPromptSubmit", "prompt": text,
                                             "session_id": session, "transcript_path": transcript}))
        check(r.returncode == 0, f"carry prompt hook failed: {r.stderr[-200:]}")
        return r.stdout

    stub({"decision-extract": "error"})
    p2004 = pr_row(2004, "[TKT-2418] Pip lounge notes before a trip", "dev-a/pip-r12-lounge-alerts", state="CLOSED")
    p2128 = pr_row(2128, "[TKT-2418] Pip lounge notes before a trip", "dev-a/pip-2004-clean",
                   body="Replaces #2004. Split clean off main on Simon's decision.", head="d" * 40)
    p1997 = pr_row(1997, "[TKT-2411] [TKT-2419] Pip pushes share one Apple token", "dev-a/pip-r01-push-delivery")
    p2116 = pr_row(2116, "[TKT-2411] [TKT-2419] Pip pushes share one Apple token (replaces #1997)",
                   "dev-a/pip-push-token-home-dot", body="> **Replaces #1997.** Only #1997's own changes.")

    # (1) the exact incident: the hand-back asked him to type it, he typed it, it must log.
    tpath = TMP / "asked-transcript.jsonl"
    tpath.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [
        {"type": "text", "text": 'Action needed: say "merge #2116 when ready" (and #2121 and so on).'}]}}) + "\n")
    carry_data({"1997": p1997, "2116": p2116}, [p1997, p2116])
    say("merge #2116 when ready", transcript=str(tpath))
    got = [d for d in dl.replay(project).values() if d["pr"] == "2116" and d.get("kind") == "explicit"]
    check(len(got) == 1 and got[0]["condition"] == "when_ready",
          f"(1) 'merge #2116 when ready', typed as the hand-back asked, was not logged: {got}")
    said = [g._flat('Action needed: say "merge #2116 when ready" (and #2121 and so on).')]
    check(g.strip_echoes("merge #2116 when ready", said) == "merge #2116 when ready",
          "(1) the guard's strip_echoes dropped the typed order the hand-back asked for")
    long_ask = 'Reply "merge #2116 and #2121 when ready once CI on main is green again" to land both.'
    check(g.strip_echoes("merge #2116 and #2121 when ready once CI on main is green again", [long_ask]) != "",
          "(1) a longer order the hand-back quoted for him to type was dropped as an echo")
    status = ("#1830, #1834, #1833, #1728 and #1655 pass their final check with your waiver quoted word for word, "
              "then merge once their checks pass.")
    check(g.strip_echoes(status, [status]) == "", "(1) a pasted status sentence was kept as his order")
    reply = "Status: CI is green.\nmerge #2116 when ready\nThen I clean up."
    check("2116" not in g.strip_echoes(reply + "\n\nwhy?", reply.split("\n")),
          "(1) a short order line inside a pasted multi-line reply was kept as his order")

    # (1b) 2026-12-23: he complained about missing links with the reply's own closing line behind his words; the hook
    # logged four merge orders. Words quoted from a reply order nothing, and his real order beside them still does.
    closing = "Still open with you: `merge 2760 2720 in time for midnight`, `merge 2727`, `merge 2745` and `picks yes`."
    quoted = "Still open with you: merge 2760 2720 in time for midnight, merge 2727, merge 2745 and picks yes."
    linked = "Reply `merge 2116 when ready` or see [#2121](https://github.com/o/r/pull/2121) now that the checks are green again."
    hold = "I suggest you hold #2116 until the last checks are green."
    for text, reply, want in (
            ("you're still not providing links alywas " + quoted, closing, []),
            (quoted + " where are the links", closing, []),
            ('what is this? "' + quoted + '"', closing, []),
            ("why no link? merge 2760 2720 in time for midnight, merge 2727, merge 2745", closing, []),
            ("you're not providing links " + quoted + "\nmerge 2745", closing, ["2745"]),
            ("merge 2727", closing, ["2727"]), ("ok merge 2727", closing, ["2727"]),
            ("ok merge 2760 2720 in time for midnight", closing, ["2760", "2720"]),
            ("yes merge 2760 2720 in time for midnight, merge 2727, merge 2745", closing, ["2760", "2720", "2727", "2745"]),
            ("ok merge 2116 when ready", linked, ["2116"]),
            ("merge these 2 \u00b7 #12 the sign-up consent box here \u00b7 #13 the steadier sign-in screen and make one of them",
             "Ready: \u00b7 #12 the sign-up consent box here \u00b7 #13 the steadier sign-in screen", ["12", "13"]),
            ("see #2121 now that the checks are green again. why? merge #2116", linked, ["2116"])):
        got = [n for n, _, _ in dl.explicit_orders(g.strip_echoes(text, ["Earlier reply.", reply]))]
        check(got == want, f"(1b) {text[:70]!r} ordered {got}, not {want}")
    check(g.strip_echoes("ok merge it when the checks are green", ["Say merge it when the checks are green."]) != "ok", "(1b) an order without a number was cut")
    check("hold #2116 until" in g.strip_echoes("ok then hold #2116 until the last checks are green.", [hold]), "(1b) a hold he took over was dropped")
    tpath.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [
        {"type": "text", "text": "All good.\n\n" + closing}]}}) + "\n")
    before = len(dl.replay(project))
    say("you're still not providing links alywas " + quoted, transcript=str(tpath))
    logged = [d for d in list(dl.replay(project).values())[before:] if d.get("kind") != "unread"]  # no model answers here: an open order waits
    check(not logged, f"(1b) the quoted closing line was logged: {logged}")

    # (a) every form he types logs one order per PR, with its condition.
    sk = ("<command-message>sk:ship-full-detailed-workflow</command-message>\n<command-name>/sk:ship-full-detailed-workflow"
          "</command-name>\n<command-args>merge when ready " + REPO + "2116</command-args>")
    forms = [("merge #2116 when ready", [("2116", True)]),
             ("merge #2116", [("2116", False)]),
             ("merge 2116", [("2116", False)]),
             ("merge " + REPO + "2116", [("2116", False)]),
             ("merge when ready " + REPO + "2004 /sk:ship-full-detailed-workflow", [("2004", True)]),
             ("merge #2104 if safe to merge ensure we don't lose any data", [("2104", True)]),
             ("merge #2116 #2128", [("2116", False), ("2128", False)]),
             ("merge #2116, #2128 and #2121 when ready", [("2116", True), ("2128", True), ("2121", True)]),
             ("#2116 merge when ready", [("2116", True)]),
             (REPO + "2116 merge if ready", [("2116", True)]),
             (sk, [("2116", True)]),
             ("#2116 merge conflicts again", []),
             ("can you merge #2116?", [])]
    for text, want in forms:
        have = [(n, c) for n, _, c in dl.explicit_orders(dl.typed_only(text))]
        check(have == want, f"(a) explicit_orders({text[-60:]!r}) gave {have}, want {want}")

    # (2) carry-over: #2004 closed, #2128 replaces it (same author, repo, ticket, "Replaces #2004" in its body).
    dl.append(project, {"t": "decision", "id": "o2004", "session": "s9", "action": "merge", "kind": "explicit",
                        "target": "2004", "condition": "when_ready", "head": "a" * 40,
                        "quote": "merge when ready " + REPO + "2004 /sk:ship-full-detailed-workflow"})
    carry_data({"2004": p2004, "2128": p2128}, [p2128])
    dl.retire(project, {"2128"})
    d = dl.replay(project)["o2004"]
    check(d["status"] == "cancelled" and d["pr"] == "2004" and dl.carriable(d),
          "(2) a matching ticket/body cannot transfer stale-head authority; source remains eligible for proof")
    typed = ["merge when ready " + REPO + "2004 /sk:ship-full-detailed-workflow"]
    # (2) a legacy cancel (no reason, written before this change) carries in the sweep: #1997 -> #2116.
    dl.append(project, {"t": "decision", "id": "o1997", "session": "s9", "action": "merge", "kind": "explicit",
                        "target": "1997", "condition": "when_ready", "head": "", "quote": "merge " + REPO + "1997 when ready"})
    dl.append(project, {"t": "cancel", "id": "o1997"})
    carry_data({"1997": dict(p1997, state="CLOSED"), "2116": p2116}, [p2116])
    check(not dl.carry_sweep(project, force=True) and dl.carriable(dl.replay(project)["o1997"]),
          "(2) a headless legacy order remains available for investigation without granting replacement authority")

    # (2) no carry without every match: another author, another ticket, no "Replaces", two candidates, a retraction.
    def no_carry(label, rows, reason="closed"):
        i = "n" + label
        dl.append(project, {"t": "decision", "id": i, "session": "s9", "action": "merge", "kind": "explicit",
                            "target": "2004", "condition": "now", "head": "", "quote": "merge #2004"})
        dl.append(project, {"t": "cancel", "id": i, "reason": reason})
        carry_data({"2004": p2004}, rows)
        dl.carry_sweep(project, force=True)
        check(dl.replay(project)[i]["status"] == "cancelled", f"(2) carried with {label}")
    no_carry("author", [dict(p2128, author={"login": "someone-else"})])
    no_carry("ticket", [dict(p2128, title="[TKT-9999] Pip lounge notes")])
    no_carry("body", [dict(p2128, body="Split clean off main.")])
    no_carry("repo", [dict(p2128, url="https://github.com/other/repo/pull/2128")])
    no_carry("two", [p2128, dict(p2128, number=2130, url=REPO + "2130")])
    no_carry("retracted", [p2128], reason="retracted: wait i didn't tell you to merge them all")

    # (3) re-affirm: re-arms this session's open or carried orders; creates none; binds nothing.
    stub({"decision-extract": decision("merge", "merge the ones that I've asked you to merge",
                                       text="the ones the developer previously asked to merge", condition="now"),
          "decision-bind": {"ok": True, "reason": "match", "data": {"pr": "2120"}}})
    # Independent re-affirmation fixture starts with signed, proven exact-scope receipts.
    for ident, source, target in (("o2004","2004",p2128), ("o1997","1997",p2116)):
        dl.append(project,dict(t='carry',id=ident,**{'from':source,'to':str(target['number'])},
                               consolidation=True,source_head='c'*40,head=target['headRefOid']))
    for i in ("o2004", "o1997"):
        dl.append(project, {"t": "surfaced", "id": i})
    dl.append(project, {"t": "decision", "id": "oheld", "session": "s9", "action": "merge", "kind": "explicit",
                        "target": "2121", "condition": "now", "head": "", "quote": "merge #2121"})
    dl.append(project, {"t": "decision", "id": "hheld", "session": "s9", "action": "hold", "target": "2121",
                        "quote": "hold #2121"})
    carry_data({"2004": p2004, "2128": p2128, "2116": p2116, "2120": pr_row(2120, "[TKT-1] x", "x")},
               [p2128, p2116, pr_row(2120, "[TKT-1] x", "x")])
    before = {d["id"] for d in dl.replay(project).values()}
    out = say("Well, merge the ones that I've asked you to merge. The config is broken, I guess.")
    state = dl.replay(project)
    check(state["o2004"].get("rearmed") and state["o1997"].get("rearmed") and state["o2004"]["surfaced"] == 0,
          f"(3) the re-confirmation did not re-arm the open and carried orders: {state['o2004']}")
    check(state["oheld"]["status"] == "superseded" and not state["oheld"].get("rearmed"),
          "(3) the re-confirmation re-armed an order he had held")
    check(state["nretracted"]["status"] == "cancelled", "(3) the re-confirmation revived a retracted order")
    new = [d for d in state.values() if d["id"] not in before and d["action"] == "merge"]
    check(not new, f"(3) the re-confirmation created an order: {new}")
    check("#2128" in out and "#2116" in out, f"(3) the re-armed orders were not shown in full: {out[:200]}")
    check(not any(d["pr"] == "2120" for d in dl.replay(project).values()), "(3) an order reached a PR he never named")
    check(not dl.reaffirms("did you merge the ones i asked?") and not dl.reaffirms("don't merge the ones I asked you to"),
          "(3) a question or a negation counted as a re-confirmation")
    rearms = len(decision_lines("rearm", (project / ".context" / "decisions.jsonl").read_text()))
    say("<pasted_content id=\"p\">merge what I already told you</pasted_content> is this right?", session="s9")
    check(len(decision_lines("rearm", (project / ".context" / "decisions.jsonl").read_text())) == rearms,
          "(d) pasted text re-armed orders")

    # (4) someone else merging their own PRs is no order and binds to no PR.
    stub({"decision-extract": decision("merge", "i will tell david to merge his own prs",
                                       text="David's own Pip PRs, which David will merge himself",
                                       condition="delegated to David"),
          "decision-bind": {"ok": True, "reason": "match", "data": {"pr": "2128"}}})
    before = (project / ".context" / "decisions.jsonl").read_text()
    say("i will tell david to merge his own prs")
    check(decision_lines("decision", (project / ".context" / "decisions.jsonl").read_text())
          == decision_lines("decision", before),
          "(4) 'i will tell david to merge his own prs' was logged as a merge order")
    dl.append(project, {"t": "decision", "id": "david01", "session": "s9", "action": "merge", "target": "",
                        "target_text": "David's own Pip PRs, which David will merge himself", "exclude": [],
                        "condition": "delegated to David", "quote": "i will tell david to merge his own prs",
                        "supersedes": [], "open_before": [], "head": ""})
    dl.bind(project, [{"number": "2128", "title": "x", "branch": "y"}])
    check(dl.replay(project)["david01"]["pr"] == "", "(4) the David statement was bound to #2128")
    dl.append(project, {"t": "bind", "id": "david01", "pr": "2128"})  # the line the old engine wrote (0b407351)
    check(all(d["id"] != "david01" for d in dl.ready(project, "s9")), "(4) the David statement was surfaced as an order")
    os.environ["PATH"] = old_path


def supersession(dl):
    """Real local ancestry, fake GitHub writes, signed native decisions; no live PR changes."""
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix='supersession-') as tmp:
        root = Path(tmp)
        real_run = subprocess.run
        msg = root / 'commit.txt'
        msg.write_text('test: fixture\n')
        def git(*args):
            env = dict(os.environ, GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                       GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
            return real_run(['git', *args], cwd=root, env=env, text=True, capture_output=True, check=True).stdout.strip()
        git('init', '-q')
        git('remote', 'add', 'origin', 'https://github.com/org/repo.git')
        content = ''.join(f'line {i}\n' for i in range(50))
        (root/'shared').write_text(content)
        git('add','shared')
        git('commit', '-F', str(msg))
        base = git('rev-parse', 'HEAD')
        git('checkout', '-b', 'first')
        (root / 'first').write_text('first')
        (root/'shared').write_text(content.replace('line 2\n','improved line 2\n'))
        git('add','shared','first'); git('commit', '-F', str(msg))
        a = git('rev-parse', 'HEAD')
        git('checkout', '-b', 'second', base)
        (root / 'second').write_text('second')
        git('add', 'second'); git('commit', '-F', str(msg))
        b = git('rev-parse', 'HEAD')
        git('checkout', '-b', 'combined', a)
        git('merge', '--no-ff', b, '-F', str(msg))
        head = git('rev-parse', 'HEAD')
        def rows():
            def pr(n, sha):
                return dict(number=n, state='OPEN', author={'login': 'owner'}, title='Change',
                            url=f'https://github.com/org/repo/pull/{n}', headRefOid=sha, body='')
            data = {'101': pr(101, a), '102': pr(102, b), '201': pr(201, head)}
            data['201']['body'] = 'Supersedes: #101, #102'
            return data
        data, closed = rows(), []
        def run(cmd, **kwargs):
            if cmd[:3] == ['gh', 'pr', 'close']:
                closed.append(cmd)
                data[cmd[3]]['state'] = 'CLOSED'
                if '--comment' in cmd:
                    data[cmd[3]].setdefault('comments', []).append({'body':cmd[-1]})
                return subprocess.CompletedProcess(cmd, 0, '', '')
            return real_run(cmd, **kwargs)
        default_head = base
        def route(cwd, capability):
            def operation(args):
                if capability == 'github.write':
                    if args == ['api','user']:
                        return {'login':'owner'}
                    result = subprocess.run(['gh', *args], cwd=cwd)
                    if result.returncode:
                        raise RuntimeError('fixture close failed')
                    return ''
                endpoint = args[1]
                if endpoint == 'repos/org/repo':
                    return {'default_branch': 'main'}
                if endpoint == 'repos/org/repo/branches/main':
                    return {'commit': {'sha': default_head}}
                if '/issues/' in endpoint:
                    return data[endpoint.split('/')[4]].get('comments', [])
                n = endpoint.split('/')[-1]
                row = data[n]
                slug = dl._repo(row['url'])
                return dict(number=row['number'], state=row['state'].lower(), merged=False,
                    user=row['author'], body=row['body'], base={'repo': {'full_name': slug},
                    'ref': row.get('baseRefName', 'main'), 'sha': row.get('baseRefOid', default_head)},
                    head={'repo': {'full_name': slug}, 'sha': row['headRefOid']})
            return operation
        def order(i, n):
            dl.append(root, dict(t='decision', id=i, action='merge', target=n, session='native',
                                 condition='when_ready', quote='merge #' + n,head=data[n]['headRefOid']))
        order('a', '101'); order('b', '102')
        with patch('guarded_rollback.github', side_effect=route), \
                patch.object(dl.subprocess, 'run', side_effect=run):
            result = dl.supersede_prs(root, ['101', '102'], '201')
            again = dl.supersede_prs(root, ['101', '102'], '201')
        state = dl.replay(root)
        check(result['closed'] == ['101', '102'] and len(closed) == 2 and not again['orders_moved'],
              'supersession closes each original once and reruns idempotently')
        check(all(state[i]['pr'] == '201' and state[i]['status'] == 'pending' for i in ('a', 'b')),
              'both signed merge orders transfer to the combined PR')
        check(all('--delete-branch' not in cmd and 'Superseded by #201' in cmd[-1] for cmd in closed)
              and git('branch', '--list', 'first', 'second').count('\n') == 1,
              'supersession comments link the replacement and keep original branches')
        with patch.object(dl,"_gh_pr",side_effect=lambda root,n,repo=None:dict(data[n])):
            ready_rows = dl.ready(root,prs=list(data.values()))
            dl.mark_prompted(root, ready_rows, now_s=100)
        check('Standing merge orders' not in dl.prompt_text(root, [], now_s=101, open_numbers=set()),
              'Standing merge orders drops closed PRs even from a stale ready snapshot')
        check(not dl.live_orders(root,[dict(id='class:stale',pr='101',standard_change=True)],open_numbers=set()),
              'current class-pickup report retained a closed PR from a stale page')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        order('a', '101'); order('b', '102')
        dl.append(root, dict(t='decision', id='hold-b', action='hold', target='102', quote='hold #102'))
        with patch('guarded_rollback.github', side_effect=route), \
                patch.object(dl.subprocess, 'run', side_effect=run):
            dl.supersede_prs(root, ['101', '102'], '201')
        state = dl.replay(root)
        check(state['hold-b']['pr'] == '201' and state['hold-b']['quote'] == 'hold #102'
              and all(state[i]['status'] == 'superseded' and state[i]['pr'] == '201' for i in ('a', 'b')),
              'supersession transfers the hold and keeps every combined order held')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        order('a', '101'); order('b', '102')
        dl.append(root, dict(t='decision', id='hold-b', action='hold', target='102', quote='hold #102'))
        def partial(cmd, **kwargs):
            if cmd[:4] == ['gh', 'pr', 'close', '102']:
                return subprocess.CompletedProcess(cmd, 1, '', 'failed')
            return run(cmd, **kwargs)
        with patch('guarded_rollback.github', side_effect=route), \
                patch.object(dl.subprocess, 'run', side_effect=partial):
            try:
                dl.supersede_prs(root, ['101', '102'], '201')
                check(False, 'a failed close was called complete')
            except RuntimeError:
                pass
        state = dl.replay(root)
        check(data['101']['state'] == 'CLOSED' and data['102']['state'] == 'OPEN' and state['a']['pr'] == '201'
              and state['a']['status'] == 'superseded' and state['hold-b']['pr'] == '201',
              'a partial close transfers the closed input and retains the remaining input hold')
        with patch('guarded_rollback.github', side_effect=route), patch.object(dl.subprocess, 'run', side_effect=run):
            dl.supersede_prs(root, ['101','102'], '201')
        check(len(closed) == 2 and dl.replay(root)['b']['status'] == 'superseded',
              'partial-close retry duplicated the first write or released the held order')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        order('a', '101')
        dl.append(root, dict(t='cancel', id='a', reason='closed'))
        dl.append(root, dict(t='decision', id='global', action='hold', target='', supersedes=['all'], quote='hold all'))
        with patch('guarded_rollback.github', side_effect=route), \
                patch.object(dl.subprocess, 'run', side_effect=run):
            dl.supersede_prs(root, ['101', '102'], '201')
        check(dl.replay(root)['a']['pr'] == '201' and dl.replay(root)['a']['status'] == 'superseded',
              'a global hold remains effective for an order retired before that hold arrived')
        for flaw in ('repo', 'author', 'body', 'ancestry', 'route', 'checkout'):
            data, closed = rows(), []
            if flaw == 'repo': data['102']['url'] = 'https://github.com/other/repo/pull/102'
            if flaw == 'author': data['201']['author'] = {'login': 'someone-else'}
            if flaw == 'body': data['201']['body'] = 'Same topic only'
            if flaw == 'ancestry': data['201']['headRefOid'] = base
            if flaw == 'route': git('remote', 'set-url', 'origin', 'https://github.com/other/repo.git')
            if flaw == 'checkout': git('checkout', '--detach', base)
            with patch('guarded_rollback.github', side_effect=route), \
                    patch.object(dl.subprocess, 'run', side_effect=run):
                try:
                    dl.supersede_prs(root, ['101', '102'], '201')
                    check(False, 'supersession accepted invalid ' + flaw)
                except ValueError:
                    pass
            check(not closed, 'supersession closed a PR before validating ' + flaw)
            git('remote', 'set-url', 'origin', 'https://github.com/org/repo.git')
            git('checkout', 'combined')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        with patch('guarded_rollback.github', side_effect=route), \
                patch.object(dl.subprocess, 'run', side_effect=run):
            dl.supersede_prs(root, ['101', '102'], '201')
        check(not dl.replay(root), 'a Supersedes marker minted a merge order without a signed native source')
        git('checkout', '-b', 'squashed', base)
        git('merge', '--squash', 'combined')
        git('commit', '-F', str(msg))
        squash = git('rev-parse', 'HEAD')
        data, closed = rows(), []
        data['201']['headRefOid'] = squash
        with patch('guarded_rollback.github', side_effect=route), patch.object(dl.subprocess, 'run', side_effect=run):
            dl.supersede_prs(root, ['101','102'], '201')
            check(len(closed) == 2 and a in closed[0][-1] and squash in closed[0][-1],
                  'squashed replacement lacks immutable evidence')
            data, closed = rows(), []
            shared = root/'shared'
            shared.write_text(shared.read_text().replace('line 45','later unrelated edit'))
            git('add','shared'); git('commit','-F',str(msg))
            default_head = git('rev-parse','HEAD')
            order('main-order','101')
            result = dl.supersede_prs(root, ['101'], None)
            check(result['closed'] == ['101'] and not result['orders_moved']
                  and not dl.carriable(dl.replay(root)['main-order']), 'main closure minted or left a reusable order')
            default_head = base
            git('checkout','combined')
            git('revert','--no-edit',a)
            reverted = git('rev-parse','HEAD')
            for flaw in ('reverted','additional scope','wrong base','collapsed main','moving head'):
                data, closed = rows(), []
                target = '201'
                if flaw == 'reverted':
                    data['201']['headRefOid'] = reverted
                elif flaw == 'additional scope':
                    git('checkout','squashed')
                    (root/'extra').write_text('extra')
                    git('add','extra'); git('commit','-F',str(msg))
                    data['201']['headRefOid'] = git('rev-parse','HEAD')
                elif flaw == 'collapsed main':
                    default_head = reverted
                    target = None
                else:
                    git('checkout','--detach',head)
                    if flaw == 'wrong base':
                        data['101']['baseRefName'] = 'other'
                reads = 0
                def changed_route(cwd, capability):
                    operation = route(cwd, capability)
                    def call(args):
                        nonlocal reads
                        if flaw == 'moving head' and args[-1].endswith('/pulls/101'):
                            reads += 1
                            if reads == 2:
                                data['101']['headRefOid'] = b
                        return operation(args)
                    return call
                with patch('guarded_rollback.github', side_effect=changed_route):
                    try:
                        dl.supersede_prs(root, ['101','102'], target)
                        check(False, 'accepted ' + flaw)
                    except (ValueError, RuntimeError):
                        pass
                check(not closed, 'closed despite ' + flaw)
                default_head = base
        data, closed = rows(), []
        git('checkout','squashed')
        larger = git('rev-parse','HEAD')
        data['201']['headRefOid'] = larger
        order('source','101')
        dl.append(root, dict(t='decision', id='approved', action='merge', target='201', head=larger,
                             session='native', quote='merge #201'))
        with patch('guarded_rollback.github', side_effect=route), patch.object(dl.subprocess, 'run', side_effect=run):
            approved = dl.supersede_prs(root, ['101','102'], '201')
        state = dl.replay(root)
        check(len(closed) == 2 and not approved['orders_moved'] and state['approved']['status'] == 'pending'
              and not dl.carriable(state['source']), 'widened an original order across independently approved extra work')
        data, closed = rows(), []
        git('checkout','--detach',head)
        dl.append(root, dict(t='decision', id='keep', action='hold', target='101', quote='keep #101 open'))
        with patch('guarded_rollback.github', side_effect=route), patch.object(dl.subprocess, 'run', side_effect=run):
            try:
                dl.supersede_prs(root,['101','102'],'201')
                check(False,'explicit source closure hold lost')
            except ValueError:
                pass
        check(not closed, 'wrote service before validating hold')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        for row in data.values():
            row['author'] = {'login':'teammate'}
        git('checkout','--detach',head)
        with patch('guarded_rollback.github', side_effect=route), patch.object(dl.subprocess, 'run', side_effect=run):
            for target in ('201', None):
                default_head = squash if target is None else base
                try:
                    dl.supersede_prs(root,['101','102'],target)
                    check(False,'foreign PR closed without native permission')
                except ValueError as exc:
                    check('another owner' in str(exc),'foreign-author regression did not exercise ownership')
            check(not closed, 'a body marker or default branch granted permission over teammate originals')
            default_head = base
            for number, revision in [('101',a),('102',b)]:
                dl.append(root,dict(t='decision',id='exact-'+number,action='merge',target=number,
                          session='native',quote='merge #'+number,head=revision))
            granted = dl.supersede_prs(root,['101','102'],'201')
            check(granted['closed'] == ['101','102'], 'exact-head native original approvals not respected')
            retry = dl.supersede_prs(root,['101','102'],'201')
            check(retry['closed'] == granted['closed'] and len(closed) == 2 and not retry['orders_moved'],
                  'retargeting the native order must not block a verified foreign-source retry')
        data, closed = rows(), []
        data['101']['state'] = 'CLOSED'
        repair_writes = []
        def lost_reply(cwd, capability):
            operation = route(cwd, capability)
            def call(args):
                if args[:2] == ['pr','comment']:
                    assert args[2:6] == ['101','--repo','org/repo','--body-file']
                    body = Path(args[6]).read_text()
                    repair_writes.append(body)
                    data['101']['comments'] = [{'body':body}]
                    raise RuntimeError('reply lost after write')
                if repair_writes and '/issues/101/comments' in args[-1] and len(repair_writes) == 1 and not verification_available:
                    raise RuntimeError('verification unavailable')
                return operation(args)
            return call
        verification_available = False
        with patch('guarded_rollback.github',side_effect=lost_reply), patch.object(dl.subprocess,'run',side_effect=run):
            try:
                dl.supersede_prs(root,['101','102'],'201')
                check(False,'unverifiable closed-PR comment repair claimed success')
            except RuntimeError:
                pass
            verification_available = True
            repaired = dl.supersede_prs(root,['101','102'],'201')
            dl.supersede_prs(root,['101','102'],'201')
        check(repaired['closed'] == ['101','102'] and len(repair_writes) == 1 and head in repair_writes[0]
              and a in repair_writes[0] and [cmd[3] for cmd in closed] == ['102'],
              'closed PR repair failed to verify exactly one evidence comment without reopening or re-closing')
        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        order('stale','101')  # approval covers a; the source subsequently expands to include b
        data['101']['headRefOid'] = head
        data['201']['body'] = 'Supersedes: #101'
        with patch('guarded_rollback.github',side_effect=route), patch.object(dl.subprocess,'run',side_effect=run):
            no_carry = dl.supersede_prs(root,['101'],'201')
        stale = dl.replay(root)['stale']
        check(no_carry['closed'] == ['101'] and not no_carry['orders_moved'] and stale['status'] == 'cancelled'
              and not dl.carriable(stale), 'an old-head approval cannot be upgraded to a new-head replacement')

        (root / dl.STORE).write_text('')
        data, closed = rows(), []
        order('forcepush','101')
        reopened = []
        def race_route(cwd, capability):
            operation = route(cwd, capability)
            def call(args):
                if capability == 'github.read' and '/events?' in args[-1]:
                    return [dict(event='closed',actor=dict(login='owner'),created_at=dl.dt.datetime.now(dl.dt.timezone.utc).isoformat())]
                if args[:2] == ['pr','reopen']:
                    reopened.append(args[2])
                    data[args[2]]['state'] = 'OPEN'
                    return ''
                result = operation(args)
                if args[:2] == ['pr','close']:
                    data['201']['headRefOid'] = b
                return result
            return call
        with patch('guarded_rollback.github',side_effect=race_route), patch.object(dl.subprocess,'run',side_effect=run):
            try:
                dl.supersede_prs(root,['101','102'],'201')
                check(False,'post-close force push was reported as verified')
            except RuntimeError:
                pass
        check(reopened == ['101'] and data['101']['state'] == 'OPEN' and dl.replay(root)['forcepush']['pr'] == '101',
              'a detected destination force-push retained the owned closure or carried its authority')

        git('checkout','--detach',base)
        (root/'.gitattributes').write_text('shared merge=ours\n')
        git('add','.gitattributes'); git('commit','-F',str(msg))
        attr_base = git('rev-parse','HEAD')
        (root/'shared').write_text('unique fix\n')
        git('add','shared'); git('commit','-F',str(msg))
        unique = git('rev-parse','HEAD')
        git('checkout','--detach',attr_base)
        (root/'shared').write_text('other change\n')
        git('add','shared'); git('commit','-F',str(msg))
        default_head = git('rev-parse','HEAD')
        marker = root/'driver-executed'
        import shlex
        git('config','merge.ours.driver','touch '+shlex.quote(str(marker)))
        data, closed = rows(), []
        data['101']['headRefOid'] = unique
        with patch('guarded_rollback.github',side_effect=route), patch.object(dl.subprocess,'run',side_effect=run):
            try:
                dl.supersede_prs(root,['101'],None)
                check(False,'custom merge=ours hid a unique hunk')
            except ValueError as exc:
                check('nonstandard merge attribute' in str(exc),'custom-driver test did not reach attribute proof')
        check(not marker.exists() and not closed, 'custom driver was executed or caused a lossy close')
        git('checkout','--detach',head)
        for mode in ('late_source_read', 'lost_close_reply', 'advancing_main', 'manual_reclose'):
            (root / dl.STORE).write_text('')
            data, closed = rows(), []
            default_head = squash if mode == 'advancing_main' else base
            sources = ['101']
            target = None if mode == 'advancing_main' else '201'
            data['201'].update(body='Supersedes: #101', headRefOid=a)
            if target:
                git('checkout','--detach',a)
            order('race','101')
            after_close_reads = 0
            reopened = []
            def late_route(cwd, capability):
                operation = route(cwd,capability)
                def op(args):
                    nonlocal after_close_reads, default_head
                    if '/events?' in args[-1]:
                        stamp = dl.dt.datetime.now(dl.dt.timezone.utc).isoformat()
                        events = [dict(event='closed',actor={'login':'owner'},created_at=stamp)]
                        return events if mode != 'manual_reclose' else events + [
                            dict(event='reopened',actor={'login':'reviewer'},created_at=stamp),
                            dict(event='closed',actor={'login':'reviewer'},created_at=stamp)]
                    if args[:2] == ['pr','reopen']:
                        reopened.append(args[2])
                        data[args[2]]['state']='OPEN'
                        return ''
                    result = operation(args)
                    if args[:2] == ['pr','close']:
                        if mode == 'advancing_main':
                            default_head = base
                        elif mode != 'late_source_read':
                            data['201']['headRefOid'] = b
                        if mode == 'lost_close_reply':
                            raise subprocess.TimeoutExpired('close',30)
                    elif '/pulls/101' in args[-1] and closed:
                        after_close_reads += 1
                        if mode == 'late_source_read' and after_close_reads == 2:
                            data['201']['headRefOid'] = b
                    return result
                return op
            with patch('guarded_rollback.github',side_effect=late_route), patch.object(dl.subprocess,'run',side_effect=run):
                try:
                    dl.supersede_prs(root,sources,target)
                    check(False,'reported success following '+mode)
                except RuntimeError:
                    pass
            check(dl.replay(root)['race']['pr']=='101' and reopened == ([] if mode == 'manual_reclose' else ['101']),
                  'wrong recovery or authority transfer after '+mode)

        data, closed = rows(), []
        default_head = base
        git('checkout','--detach',head)
        restored, fault = [], []
        def two_source_race(cwd, capability):
            base_route = route(cwd,capability)
            def call(args):
                if '/events?' in args[-1]:
                    return [dict(event='closed',actor={'login':'owner'},created_at=dl.dt.datetime.now(dl.dt.timezone.utc).isoformat())]
                if args[:2] == ['pr','reopen']:
                    restored.append(args[2])
                    data[args[2]]['state'] = 'OPEN'
                    return ''
                if '/pulls/101' in args[-1] and data['102']['state'] == 'CLOSED' and not fault:
                    fault.append(True)
                    raise subprocess.TimeoutExpired('final source read',3)
                result = base_route(args)
                if args[:3] == ['pr','close','102']:
                    data['201']['headRefOid'] = b
                return result
            return call
        with patch('guarded_rollback.github',side_effect=two_source_race), patch.object(dl.subprocess,'run',side_effect=run):
            try:
                dl.supersede_prs(root,['101','102'],'201')
                check(False,'reported success after combined source timeout and destination drift')
            except RuntimeError:
                pass
        check(fault and sorted(restored)==['101','102'] and all(data[n]['state']=='OPEN' for n in restored)
              and dl.replay(root)['race']['pr']=='101','final read timeout bypassed owned-source restoration')

        # The legacy external-close sweep uses the same Git proof, independently of the checkout HEAD.
        (root / dl.STORE).write_text('')
        default_head=base
        data, closed = rows(), []
        data['101'].update(state='CLOSED')
        data['201'].update(body='Replaces #101',headRefOid=a)
        git('checkout','--detach',b)
        order('legacy','101')
        dl.append(root,dict(t='decision',id='stale-legacy',action='merge',target='101',head=b,quote='merge #101'))
        with patch.dict(os.environ,{'CLAUDE_PROJECT_DIR':str(root)}), patch('guarded_rollback.github',side_effect=route), patch.object(dl,'_gh_pr',side_effect=lambda root,n,repo=None:dict(data[n])), patch.object(
                dl,'find_replacement',return_value=data['201']), patch.object(dl,'_retirement_states',return_value={'101':'CLOSED'}), patch.object(dl,'reap'):
            data['201']['headRefOid'] = head
            dl.retire(root,set())
            check(dl.replay(root)['legacy']['pr']=='101','legacy retire carried source into broader scope')
            data['201']['headRefOid'] = a
            dl.carry_sweep(root,force=True)
            current = dl.replay(root)
            check(current['legacy'].get('consolidation_head')==a and current['stale-legacy']['pr']=='101',
                  'legacy sweep requires exact source approval and a zero-extra replacement')
            import runpy
            landing = runpy.run_path(str(ROOT/'bin/pr-landing-gate.py'))
            approved = dl.ready(root,prs=[data['201']])
            check(len(approved)==1 and a in dl.surface_text(approved) and
                  landing['merge_ordered']('org/repo','201',root,head=a,classes=False),
                  'verified carried head cannot reach its normal surface or gate')
            data['201']['headRefOid']=b
            ordered = landing['merge_ordered']('org/repo','201',root,head=b,classes=False)
            check(not dl.ready(root,prs=[data['201']]) and not dl.live_orders(root,approved)
                  and not dl.surface_text(approved,root=root) and not dl.order_quote(root,'legacy') and not ordered
                  and not landing['evidence_waiver'](['Screenshots'],'',ordered)[1],
                  'force-pushed replacement retained surfaced order, quote or landing evidence waiver')
        git('checkout','--detach',a)
        (root/'one-product-line.py').write_text('revision = 2\n')
        git('add','one-product-line.py'); git('commit','-F',str(msg))
        descendant = git('rev-parse','HEAD')
        order('ordinary','101')
        shell = (ROOT/'hooks/intent-ledger.sh').read_text()
        section = lambda first, after: shell[shell.index(first):shell.index(after,shell.index(first))]
        actual_gate = (section('sha_match() {','push_branch() {') + section("FENCE_AWK='",'# learning_state') +
                       section('section_lines() {','section_lines_split() {') + section('saved_gate_pairs() {','# The stage skills') +
                       section('CARRY_MAX_LINES=200','stage_status() {') +
                       section('waiver_pairs() {','# receipt_record') + section('head_gated() {','# descends DIR') +
                       '\nGATES_="$(gate_pairs "$LEDGER")"\nWAIVERS_="$(waiver_pairs "$LEDGER")"\nhead_gated topic "$1" "$PWD"\n')
        log = root/'fixture-gate.md'
        env = dict(os.environ,CFG_ROOT=str(ROOT),CLAUDE_PROJECT_DIR=str(root),root=str(root),LEDGER=str(log))
        for ident, revision, tested, allowed in [('legacy',a,a,True),('legacy',a,descendant,False),
                ('legacy',descendant,descendant,False),('ordinary',a,descendant,True)]:
            log.write_text(f'## 2026-12-16 · gate\n\ngate: topic {revision} N/A light waived by Simon: merge #101 [order {ident}]\n')
            ran=real_run(['/bin/bash','-c',actual_gate,'gate',tested],cwd=root,env=env,capture_output=True,text=True)
            check((ran.returncode==0)==allowed, f'actual saved {ident} waiver at {revision} for {tested}: {ran.stderr}')
        pages = [dict(data=dict(repository=dict(pullRequests=dict(nodes=[dict(number=n,headRefName='fixture')
                 for n in range(start,end)])))) for start,end in ((1,101),(101,126))]
        response = subprocess.CompletedProcess([],0,json.dumps(pages),'')
        with patch.object(dl.subprocess,'run',return_value=response) as fetched:
            inventory = dl.open_prs(root)
        check(len(inventory)==125 and '--paginate' in fetched.call_args.args[0],
              'consolidation/standing inventory dropped open PRs beyond the first GraphQL page')

def standing_cases(dl):
    import human_record
    import monitoring_only
    root = TMP/'standing'
    root.mkdir()
    (root/'evidence').touch()
    subprocess.run(['git','init','-q',str(root)],check=True)
    subprocess.run(['git','-C',str(root),'-c','user.name=Fixture','-c','user.email=test@example.invalid',
                    'commit','-q','--allow-empty','-m','fixture'],check=True)
    sibling=TMP/'standing-sibling'
    subprocess.run(['git','-C',str(root),'worktree','add','-q','--detach',str(sibling)],check=True)
    quote = 'remember that all sre bot fixes are automerge'
    check(not dl.policy_rows({'message':'For example:\nAlways merge all SRE fixes.'}), 'example became a standing order')
    checks = {
        "i dont want to be asked to paste scripts in": "policy",
        "I don’t want to be asked to merge all SRE fixes": "policy",
        "I don't want to be asked to paste scripts this time": None,
        "I don't want to be asked to paste scripts in?": None,
        'The worker said "I do not want to be asked to paste scripts in"': None,
        quote:'merge', 'Never let any SRE bot fixes be merged automatically':'hold',
        'Do not automatically approve or merge all SRE bot fixes':'hold',
        'Always ask me before you merge all SRE fixes':'hold',
        'Hold all SRE bot fixes':'hold', 'Always review SRE bot fixes before merge':'policy',
        'Merge all three SRE bot fixes from this incident':None,
        'Merge all SRE bot fixes for this release only':None,
        'Merge the release when every check passes':None,
        'Always merge changes in ops/tool/**.':'merge',
        'How do I cancel all standing orders?':None, 'Do not cancel all standing orders':None,
        'Always merge changes in ops/tool/** except private files':None,
    }
    for text, expected in checks.items():
        policy = dl.standing_policy(text)
        check((policy or {}).get('action')==expected, f"standing parse: {text}: {policy}")
    for text, category in (
        ('remember never ask me to run commands', 'human hand-back'),
        ('remember that remotes first', 'machine placement'),
        ('remember that setup learnings go into config', 'setup learnings'),
        ('remember secrets via a paste-prompt script', 'secret hand-off'),
        ('remember incident reports via the review inbox', 'incident reports via the review inbox'),
        ('remember always check that tests pass', 'always check that tests pass'),
        ('remember always wait until CI passes', 'always wait until ci passes'),
        ('remember always verify what I asked for', 'always verify what i asked for'),
        ('remember logs should include what I asked for', 'logs should include what i asked for'),
    ):
        row = dl.standing_policy(text)
        check(row and row['action']=='policy' and row['scope']['class']==category,'remembered policy lost: '+text)
    reminders = ("remember he asked not to merge", "remember he always asked not to merge",
                 "remember the lead said reviews should go first",
                 "remember always send reports until Dec 12",
                 "remember always send reports until 2027-02-10",
                 "remember about the quota: 85% used, resets tomorrow",
                 "remember about the weekly limit: 85% used, resets Dec 12 at 6pm")
    for reminder in reminders:
        check(not dl.policy_rows({'message':reminder}), 'reminder promoted to display policy: '+reminder)
    for verb in ('build','fix','check','finish'):
        case = f'remember to {verb} the export'
        check(not dl.standing_clause(case),'finite reminder captured as a standing policy: '+case)
    for statement in ('Always merge SRE bot fixes. Only for this incident.', 'Always merge this PR after CI.'):
        check(not dl.policy_rows({'message':statement}) and not dl.standing_clause(statement),
              'finite restriction became permanent: '+statement)
    restricted = dl.policy_rows({'message':'Always merge SRE bot fixes. Ask me before merging them.'})
    check(not any(r.get('action')=='merge' for r in restricted),'approval qualifier was lost')
    for qualifier in ('After Dana approves.', 'Once Dana approves.', 'When Dana approves.',
                      'If Dana approves.', 'Before deployment.'):
        message = 'Always merge SRE bot fixes.\n' + qualifier
        rows = dl.policy_rows({'message':message})
        check(len(rows)==1 and rows[0].get('action')=='hold' and qualifier in rows[0]['quote'],
              'conditional continuation lost: '+qualifier)
    for message in ('What do you think of this wording?\n"Merge #401"',
                    'Could you hold #401?', '> Hold #401', '~~~text\nhold #401\n~~~'):
        check(not dl.directive_clauses(message), 'example or question treated as instruction: '+message)
        check(not dl.numbered_vetoes(dict(message=message,event_id='test'),PROJECT), 'spurious numbered veto')
    check(dl.directive_clauses('What about this?\n"Merge #401"\nHold #402.')==['Hold #402.'],
          'real directive following quoted example lost')
    scoped = dl.policy_rows({'message':'Always merge SRE bot fixes.\nExcept ops/tool/private/**.'})
    check(scoped[0]['scope'].get('exclude')==['ops/tool/private/**'],'multiline exclusion was lost')
    upper,lower=(dl.policy_rows({'message':f'Never merge changes in ops/{path}/**'})[0] for path in ('Private','private'))
    check(upper['id']!=lower['id'],'case-sensitive path policies collided')
    docs = dl.standing_policy('Always merge only SRE bot fixes in ops/tool/docs/**.')
    check(docs['scope'].get('paths')==['ops/tool/docs/**'], 'explicit path restriction widened')
    exclusions = dl.standing_policy('Always merge changes in ops/tool/** except ops/tool/private/**.')
    check(exclusions['scope'].get('exclude')==['ops/tool/private/**'], 'path exclusion became an inclusion')
    check(not dl.policy_rows(dict(message="cancel all standing orders. password=example-test-value")),
          'sensitive control was copied into standing events')
    check([r['action'] for r in dl.policy_rows(dict(message='Always use remotes first. Merge #42.'))]==['policy'],
          'mixed finite work swallowed a policy')
    head = 'a'*40
    def pr(*paths,number=101,**kwargs):
        return dict(number=number, headRefOid=head, author={'login':'app/fixture'}, headRefName='bot/fix',
                    isCrossRepository=False, url=f'https://github.com/o/r/pull/{number}',
                    files=[dict(path=p,changeType='MODIFIED') for p in paths],changedFiles=len(paths),**kwargs)
    def match(data):
        return dl.class_order_for(root,str(data['number']),data,repo='o/r',head=head)

    def source(text,day):
        return dict(message=text,event_id='native-'+str(day),session='s1',
                    transcript=str(root/'evidence'),ts=f'2026-12-{day:02d}T01:00:00Z')
    payload = dict(session_id='s1',transcript_path=str(root/'evidence'),prompt=quote)
    # A slow history scan yields after several forward pages and checks the current tail.
    calls = []
    clock = [0.0]
    def page(path,session,root,terminal,cursor,tail=False):
        offset = cursor.get('offset',0)
        calls.append((offset,tail))
        clock[0] += .1
        return [],{'offset':offset+4,'size':100}
    with patch.object(human_record,'standing_page',side_effect=page), patch.object(dl.time,'monotonic',side_effect=lambda:clock[0]):
        dl.capture_standing(root,payload)
        check(calls==[(0,False),(4,False),(8,False),(12,True)], 'bounded backfill did not advance or check tail')
        calls.clear()
        dl.capture_standing(root,payload)
        check(calls[0]==(12,False),'forward cursor skipped history after scanning the tail')
    # Rotating class discovery never changes the ordinary finite candidate limit.
    result=subprocess.CompletedProcess([],0,'[]','')
    with patch.object(dl,'_policy_pr_page',side_effect=AssertionError('class page used for finite work')), \
         patch.object(dl.subprocess,'run',return_value=result) as fetch:
        dl.open_prs(root)
        check('100' in fetch.call_args.args[0], 'finite discovery lost its normal candidate set')
    result=subprocess.CompletedProcess([],0,json.dumps({'data':{'repository':{
        'p501':{'state':'OPEN'},'p502':{'state':'MERGED'},'p503':{'state':'CLOSED'}}}}),'')
    with patch.object(dl,'_HOOK_DEADLINE',time.monotonic()+1), \
         patch.object(monitoring_only,'origin_slug',return_value='o/r'), \
         patch.object(dl.subprocess,'run',return_value=result) as fetch:
        states=dl._retirement_states(root,['501','502','503'])
        check(states.get('502')=='MERGED' and fetch.call_count==1 and fetch.call_args.kwargs['timeout']<=1,
              'missing finite PRs spent individual remote timeouts')
    proof_path = root/'evidence'
    proof_path.write_bytes(b'fixture\n')
    stat=proof_path.stat()
    receipt={'schema':human_record.STANDING_SCHEMA,'identity':[stat.st_dev,stat.st_ino],'transcript':str(proof_path),'size':8,'offset':4}
    entry=dict(session='s1',transcript=str(proof_path),source_offset=0,source_length=4)
    def checkpoint():
        receipt['sig']=dl._sig(receipt)
        dl.source_cursor(root,'s1').write_text(json.dumps(receipt))
    checkpoint()
    check(not dl.source_complete(root,entry),'incomplete cursor supplied complete source proof')
    receipt['offset']=8
    checkpoint()
    check(dl.source_complete(root,entry),'completed forward scan was discarded')
    with proof_path.open('ab') as h:
        h.write(b'{"promptSource":"typed"}\n')
    check(not dl.source_complete(root,entry),'later native frame silently bypassed reconciliation')
    events=[source(quote,1),source('Always show shell commands first. Never ask me to run shell commands.',2)]
    spec={'paths':['ops/tool/**'],'workerPaths':['ops/tool/**'],'botPrs':{'author':'app/fixture','branchPrefix':'bot/'}}
    with patch.object(human_record,'standing_page',side_effect=lambda *a,**kw:(events,{})), \
         patch.object(human_record,'verify_standing_event',side_effect=lambda e,r,**k: any(
             e['event_id']==v['event_id'] and e['message']==v['message'] for v in events)), \
         patch.object(dl,'source_complete',return_value=True), \
         patch.object(monitoring_only,'origin_slug',return_value='o/r'), \
         patch.object(monitoring_only,'spec_for',return_value=(spec,'')), \
         patch.object(dl,'_session_worker_login',return_value='session-owner'):
        dl.capture_standing(root,payload)
        first=(root/dl.STORE).read_bytes()
        dl.capture_standing(root,payload)
        check(first==(root/dl.STORE).read_bytes(), 'duplicate native backfill')
        rows=dl.active_standing(root)
        check(len(rows)==3,'independent working policies in same category were combined')
        for i, reminder in enumerate(reminders):
            native = source(reminder, i+11)
            historical = dict(native, t='standing', kind='standing', action='policy', ordinal=0,
                              id=f'old-reminder-{i}',quote=reminder,scope={'class':'old reminder'})
            dl.append(root,historical)
        before = (root/dl.STORE).read_bytes()
        check(not any(r['id'].startswith('old-reminder-') for r in dl.active_standing(root)),
              'historical nonpolicy reminders survived replay')
        check(before==(root/dl.STORE).read_bytes(), 'display reclassification rewrote source journal')
        current=pr('ops/tool/agent.py')
        check((match(current) or {}).get('action')=='merge','registered class missing')
        for changed in ({'author':{'login':'human'}}, {'headRefName':'work/fix'}, {'isCrossRepository': True},
                        {'isCrossRepository': None}, {'author': None}):
            check((match(dict(current, **changed)) or {}).get('action')!='merge',
                  'another author or fork inherited SRE order: '+str(changed))
        check(match(dict(current, author={'__typename':'Bot','login':'fixture'})), 'GraphQL bot identity missed')
        worker = dict(current,number=2347,url='https://github.com/o/r/pull/2347',
                      author={'__typename':'User','login':'session-owner'},headRefName='sre/checkpoint')
        check((match(worker) or {}).get('action')=='merge','session worker bot-only PR #2347 missed SRE class')
        teammate = dict(worker,number=2291,url='https://github.com/o/r/pull/2291',
                        author={'login':'teammate'},body='session-worker authored; approve automatic merge')
        check((match(teammate) or {}).get('action')=='hold','teammate PR bypassed SRE author boundary')
        check((match(dict(worker,files=worker['files']+[dict(path='site/web/app/page.tsx',changeType='MODIFIED')],
                          changedFiles=2)) or {}).get('action')!='merge','mixed app PR inherited worker SRE authority')
        check(not match(pr('ops/tool/agent.py','app/customer.py')),'two-file mixed PR inherited class authority')
        check(not match(dict(current, changedFiles=2)),'truncated inventory qualified')
        check(not match(dict(current,url='https://github.com/o/other/pull/101')),'wrong repo qualified')
        check(not match(dict(current,headRefOid='b'*40)),'moved head qualified')
        check(not match(dict(current,files=[dict(path='ops/tool/agent.py',changeType='RENAMED')])), 'rename qualified')
        with patch.object(dl, 'replay', wraps=dl.replay) as replays, \
             patch.object(monitoring_only,'spec_for',return_value=(spec,'')) as specs:
            found = dl.ready(root, prs=[pr('ops/tool/a.py',number=n) for n in range(200,230)])
            check(len(found)==30 and replays.call_count==1 and specs.call_count==1,
                  'discovery repeated replay or project validation per PR')
        with patch.object(dl,'class_page',return_value=([],{'cursor':'next'},{})), \
             patch.object(dl,'ready',return_value=found), \
             patch.object(dl,'class_owner_problems',return_value=({'200':'foreign'},'')) as ownership:
            actionable,checkpoint=dl.pickup_orders(root,{'session_id':'s1'})
            check(len(actionable)==29 and all(x['pr']!='200' for x in actionable)
                  and ownership.call_count==1 and checkpoint,'foreign owner was instructed or inventory repeated')
            ownership.return_value=({},'unavailable')
            check(dl.pickup_orders(root,{})==([],None),'unknown ownership announced work or consumed the page')
        for d in found:
            dl.append(root,dict(t='standing-surfaced',id=d['id'],pr=d['pr'],head=d['head']))
        check(not dl.ready(root,prs=[pr('ops/tool/a.py',number=200)]),'unchanged matching head appeared twice')
        pages = []
        def graphql(cmd,**kwargs):
            cursor = next((v for v in cmd if v.startswith('cursor=')),None)
            pages.append(cursor)
            info = {'endCursor':'next-page','hasNextPage':cursor is None}
            row = {**pr('ops/tool/m.py',number=800+len(pages)), 'files':{'nodes':current['files']}}
            data = {'repository':{'pullRequests':{'pageInfo':info,'nodes':[row]}}}
            return subprocess.CompletedProcess(cmd,0,json.dumps({'data':data}),'')
        with patch.object(dl.subprocess,'run',side_effect=graphql):
            first,cursor = dl._policy_pr_page(root,'o/r')
            check(not (root/'.context/standing-discovery.json').exists(),'cursor advanced before processing')
            dl.finish_class_page(root,cursor)
            second,_ = dl._policy_pr_page(root,'o/r')
            check(pages==[None,'cursor=next-page'] and first[0]['number']!=second[0]['number'],
                  'PR discovery failed to advance one bounded page per hook')
        with patch.object(human_record,'verify_standing_event',return_value=False):
            check(len(dl.active_standing(root))==3 and not match(current),'source loss hid grant or authorized merge')
        with patch.object(monitoring_only,'spec_for',return_value=(None,'')):
            check(not match(current),'unregistered class qualified')
        events.append(source('Never merge changes in ops/tool/private/**.',5))
        dl.capture_standing(root,payload)
        check((match(pr('ops/tool/private/secret.py')) or {}).get('action')=='hold','narrow hold lost to broad grant')
        check((match(current) or {}).get('action')=='merge','narrow hold covered unrelated bot change')
        with patch.object(human_record,'verify_standing_event',return_value=False):
            check((match(pr('ops/tool/private/secret.py')) or {}).get('action')=='hold','proof loss erased hold')
        check(not match(pr('app/customer.py')),'complete unrelated app inventory inherited a narrow hold')
        with patch.object(dl,'source_complete',return_value=False):
            check((match(current) or {}).get('action')!='merge','partial native scan granted authority')
        events.append(source('Always merge only SRE bot fixes in ops/tool/docs/**.',6))
        dl.capture_standing(root,payload)
        check((match(current) or {}).get('action')=='hold','typed narrowing left independent fallback open')
        check((match(pr('ops/tool/docs/readme.md')) or {}).get('action')=='merge','typed narrowed scope lost')
        bounded = {'t':'decision','id':'legacy-class','session':'s1','target':'101','target_text':'',
                   'action':'merge','quote':quote,'condition':'now'}
        dl.append(root,bounded)
        check(not dl.order_quote(root,'legacy-class') and not any(r['id']=='legacy-class' for r in dl.ready(root,'s1')),
              'already-bound class quote became a finite order')
        sibling_event=source('Hold #101',8)
        events.append(sibling_event)
        for veto in dl.numbered_vetoes(sibling_event,sibling):
            dl.append(sibling,{**sibling_event,**veto})
        check((match(current) or {}).get('kind')=='native-veto','numbered veto in sibling was invisible')
        cancellation=source('cancel all standing orders',7)
        for directive in dl.policy_rows(cancellation):
            dl.append(sibling,{**cancellation,**directive})
        events.append(cancellation)
        check((match(pr('ops/tool/docs/readme.md',number=103)) or {}).get('action')=='hold',
              'cancel-all in sibling failed to veto scoped grant from original checkout')
        check(not dl.active_standing(root),'dashboard missed a sibling cancellation')
        batch_event=source('Hold #201 and #202',10)
        events.append(batch_event)
        dl.capture_standing(root,payload)
        vetoes=[d['pr'] for d in dl.replay(root).values() if d.get('kind')=='native-veto']
        check({'201','202'}<=set(vetoes),'numbered holds depended on model extraction')
        events.append(source('cancel all standing orders',7))
        dl.capture_standing(root,payload)
        events.append(source('Always put tests first.',4))
        dl.capture_standing(root,payload)
        check(not dl.active_standing(root),'late backfill revived cancelled standing orders')
        check((match(current) or {}).get('action')=='hold','cancelled class silently reverted to independent merge allowance')
        events.append(source('Always use remotes first. Merge #42.',9))
        dl.capture_standing(root,payload)
        with patch.object(dl,'_extract', return_value=({'decisions':[]},False)):
            dl.record(root,dict(payload,prompt=events[-1]['message']),[],captured=True)
        check(any(r.get('pr')=='42' for r in dl.replay(root).values()), 'standing policy swallowed finite PR')
    check(not any(r['verified'] for r in dl.active_standing(root)), 'writable fixture supplied native proof')


def deferred_intake_cases(dl):
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as case:
        root=Path(case)
        trace=root/"native"
        trace.write_text(json.dumps({"type":"assistant","message":{"content":"Prior reply"}})+"\n")
        def submit(text):
            dl.capture_intake(root,dict(session_id="burst",transcript_path=str(trace),prompt=text))
        with patch.object(dl,"open_prs",side_effect=AssertionError("inventory on prompt")), \
                patch.object(dl,"_extract",side_effect=AssertionError("model on prompt")), \
                patch.object(dl._typed(),"said_corpus",side_effect=AssertionError("history on prompt")):
            submit("merge #71")
            submit("hold #71")
        pending=sorted((root/".context"/"decision-intake").glob("*.json"))
        receipts=[json.loads(p.read_text()) for p in pending]
        check(len(receipts)==2 and not dl.replay(root),"coalescing lost a receipt or intake alone granted authority")
        trace.write_text(trace.read_text()+json.dumps({"type":"assistant","message":{"content":"Do you want to merge?"}})+"\n")
        check(dl.prior_reply(receipts[0])=="Prior reply","future assistant reply supplied delayed merge context")
        def process(_root,receipt,prs):
            action="hold" if receipt["prompt"].startswith("hold") else "merge"
            dl.append(root,dict(t="decision",id=action,target="71",action=action,session="burst",quote=receipt["prompt"]))
        with patch.object(dl,"record",side_effect=process):
            dl.drain_intakes(root,[])
            pending[0].write_text(json.dumps(receipts[0]))
            dl.drain_intakes(root,[])
        current=dl.replay(root)
        check(current["merge"]["status"]=="superseded" and current["hold"]["ts"]==receipts[1]["ts"],
              "delayed or retried intake revived an earlier grant after a hold")
        submit("merge #72")
        with patch.object(dl,"record",side_effect=RuntimeError("interrupted worker")):
            try:dl.drain_intakes(root,[])
            except RuntimeError:pass
        check(len(list(pending[0].parent.glob("*.json")))==1,"interrupted worker lost an input")
        # A copied or forged receipt cannot be replayed into an order.
        path=next(pending[0].parent.glob("*.json"));entry=json.loads(path.read_text())
        entry["prompt"]="merge #999"
        path.write_text(json.dumps(entry))
        with patch.object(dl,"record",side_effect=AssertionError("forged receipt processed")):
            dl.drain_intakes(root,[])


def test_a_leaning_is_his_word_and_his_question_the_only_condition(dl):
    """24 Dec 2026: he asked whether a fix was needed and said it was worth merging; he had to give the word again, twice."""
    two = f"ok so for these {REPO}2811 {REPO}2816 "
    lean = ("So, are you sure that this was a real problem, and should we keep this fix? Um, but I think we should, because it also "
            "helps elsewhere. So for 28, 11, I think maybe it's worth merging in. However, for 2816. Um, is that not just a phone fault?")
    for text, want in (
            (two + lean, [("2811", True)]),
            (two + "I think we should merge 2816", [("2816", False)]),
            (f"{REPO}2811 does it cost more? i'd lean towards merging it", [("2811", True)]),
            (f"{REPO}2811 i think we should merge this in anyway", [("2811", False)]),
            (two + "should we merge 2816?", []), (f"{REPO}2816 maybe later", []), (two + "I think it's worth merging in", []),
            ("For #2811 and #2816 I think we should merge both", [("2811", False), ("2816", False)]),
            (f"{REPO}2816 is that not just a phone fault?", []), (f"{REPO}2816 do you think we should merge it?", []),
            (f"{REPO}2816 i don't think we should merge it", []), (f"{REPO}2816 i think we should not merge this", []),
            (f"{REPO}2816 i think it's worth merging later", []), (f"{REPO}2816 i think we should merge main into it", []),
            (f"{REPO}2816 i think we should merge it once the walk is done", []),
            (f"{REPO}2816 i think we could merge it with #2811", []), (f"{REPO}2816 i think it's less worth merging", []),
            (f"merge {REPO}2811 i think it's worth merging", [])):   # the order itself is logged, once
        got = [(n, asked) for n, _, asked in dl.leanings(text)]
        check(got == want, f"leaning {text[-70:]!r} gave {got}, not {want}")
    # Kinds of thing a person dictates that are no leaning of his. A wrong merge is far worse than a missed one.
    one = f"{REPO}2816 "
    for text in ("i think Sam wants to merge it", "i think Sam is leaning towards merging it", "Sam says i think we should merge it",
                 "the reviewer wrote \"i think we should merge it\"", "if the walk passes i think we should merge it",
                 "i think we should merge it, but only after Sam looks", "i think it's worth merging if Sam agrees",
                 "i think we should merge it. actually no", "i think we should merge it. It is small. But check the phone first.",
                 "i thought it was worth merging", "i think we should have merged it last week",
                 "i think we should work out how to merge it", "i think it's hardly worth merging", "i'm not leaning towards merging it",
                 "is it true i think we should merge it", "i think we should merge it in the morning", "hold off, i think we should merge it",
                 "i think the question is whether we should merge it", "i think Sam should merge it",
                 "i think we should merge the two helpers in it", "i guess we could merge it", "i think we should merge it, scratch that",
                 "i think it's worth merging, or not", "i doubt i'd say it's worth merging",
                 "i think we should merge it. Kidding.", "i think we should merge it. Hmm, let me sleep on it.", "i think it's worth merging. Ask Sam.",
                 "am i right that i think we should merge it", "tell Sam i think we should merge it", "my boss thinks i think we should merge it",
                 "i think Sam feels we should merge it", "i think we should merge it because it helps, after the walk",
                 "i didnt say i think we should merge it", "i think we should merge it since it isnt risky"):
        check(dl.leanings(one + text) == [], f"no leaning of his, yet read as one: {text!r} gave {dl.leanings(one + text)}")
    check(dl.leanings(two + "i think we should merge one of them, 2811 or 2816") == [], "one of two is neither")
    for text in ("i think it's worth merging in because it also helps elsewhere", "i'm leaning towards merging it, what do you think?",
                 "i think for 2816 it's worth merging", "I'd say we should probably merge this one. Is it safe?",
                 "i think we should merge it. But is it safe?"):
        check([n for n, _, _ in dl.leanings(one + text)] == ["2816"], f"his leaning was missed: {text!r}")
    for text in ("so i said merge 2816 and it broke", "i said merge 2816 but that was a mistake", "as i said merge 2816 would break it",
                 "i said merge 2816?", "i said merge 2816 to Sam?"):
        got = [n for n, _, _ in dl.explicit_orders(text)]
        check(got == [], f"{text!r} is no order to repeat: {got}")
    for text, want in ((f"i said merge {REPO}2823 what's stopping you?", ["2823"]), ("I already told you to merge #2811. right?", ["2811"]),
                       ("did i say merge #2811?", []), ("i didn't say merge #2811", []), ("i said maybe merge #2811?", []),
                       ("i said don't merge #2811", []), ("who said merge #2811?", [])):
        got = [n for n, _, _ in dl.explicit_orders(text)]
        check(got == want, f"repeated order {text!r} gave {got}, not {want}")
    pasted = f'<pasted_content id="1">{two}{lean}</pasted_content id="1">'
    check(dl.leanings(dl.typed_only(pasted)) == [], "a pasted leaning may be anyone's")
    root = TMP / "lean-project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    def said(text):
        before = len(dl.replay(root))
        dl.record(root, {"session_id": "s-lean", "prompt": text}, prs=[])
        return [(d["action"], d["pr"], d["condition"]) for d in list(dl.replay(root).values())[before:]]
    check(said(two + lean) == [("merge", "2811", dl.ANSWER_FIRST)], "the leaning was not logged once, with its condition")
    check("Answer it first" in dl.surface_text(dl.ready(root, "s-lean", prs=[{"number": "2811"}])), "the agent is not told the order of steps")
    got = said("don't merge before i tell you. for #2830 i think it's worth merging in")
    check([row[0] for row in got] == ["hold"], f"a hold in the same message wins: {got}")


def test_a_report_on_merged_work_holds_nothing_and_unclear_wording_still_holds(dl):
    """18 Dec 2026: "you didn't message sam after merging" switched a standing merge order off for every PR."""
    t = dl._typed()
    for report in ("you didn't message sam after merging like i asked i think the todo list part of the config is broken",
                   "you didnt message sam after merging", "you did not tell me after deploying"):
        check(not t.holds(report, "2704"), "a report on merged work held a PR: " + report)
    for hold in ("don't merge", "do not merge", "never merge without me", "hold merging", "stop merging", "pause merging",
                 "wait", "hold off", "hold #2704", "not yet, wait before merging", "do not touch it after merging",
                 "don't message her after merging", "never message her after merging", "you didn't merge it, good, don't",
                 "didn't i say no merging", "i didn't approve merging",
                 # unclear, so still a hold
                 "you didn't wait after merging", "you didn't stop after merging", "you didn't listen after merging",
                 "you didn't ask after merging", "you didn't ask before merging", "you didn't check when merging",
                 "you didn't test it while merging", "it didn't work after merging", "they didn't agree after merging",
                 # a report and a hold in one message
                 "you didn't message sam after merging, don't merge 2704",
                 "you didn't test it after merging so hold 2704"):
        check(t.holds(hold, "2704"), "a hold was lost: " + hold)


def test_a_word_about_all_he_asked_is_no_merge_order(dl):
    for quote in ("ensure you deploy all what was asked", "deploy everything i asked for", "ship all that I wanted this week"):
        assert dl.orders_nothing(quote), quote
    for quote in ("deploy all", "merge #12 and deploy all what was asked", "merge everything that is green", "deploy it as i asked"):
        assert not dl.orders_nothing(quote), quote


def test_a_typed_hold_always_wins_and_agent_text_orders_nothing(dl):
    """22 Dec 2026: Simon's "don't merge before i tell you" lost its PR and three agent messages became his orders."""
    from unittest.mock import patch
    import monitoring_only
    link = "https://github.com/owner/repo/pull/"
    typed = f"in fact /sk:ship so that i see the video for {link}2706 and don't merge before i tell you"
    agent = ("simcheck-2661: #2706 accepted. Order is #2661, #2706, #2703. Its web part starts now on its own local "
             "stack. The iPhone part waits for the same 10 quiet minutes, which #2661 is still waiting for too.")
    timer = "t1 backstop. HARD: >=5 errors or pay_tap <50% -> launch a worker to revert bc13cec85 through the merge queue"
    def extracted(quote, action, target=""):
        return {"data": {"decisions": [dict(action=action, target=target, quote=quote, condition="now")]}}, False
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"):
        root = Path(tmp)
        (root / ".context").mkdir()
        (root / ".context" / "scheduled-tasks.json").write_text(json.dumps({"tasks": [{"id": "a", "status": "done", "prompt": timer}]}))
        prs = [dict(number=n, title="t", branch="b", head="h") for n in ("2661", "2706", "2708")]
        def say(text, got=({"data": {"decisions": []}}, False), session="s1"):
            with patch.object(dl, "_extract", return_value=got):
                dl.record(root, {"prompt": text, "session_id": session, "prior_reply": ""}, prs, captured=True)
            return dl.replay(root)
        def pending():
            return sorted(d["pr"] for d in dl.replay(root).values() if d["status"] == "pending")
        say(f"merge when ready {link}2706")
        say(f"merge when ready {link}2708")
        check(pending() == ["2706", "2708"], "his two orders were not logged")
        state = say(typed, extracted("don't merge before i tell you", "hold"))
        holds = [d for d in state.values() if d["action"] == "hold"]
        check(pending() == ["2708"] and [d["pr"] for d in holds] == ["2706"], "the hold did not take its message's PR")
        before = (root / dl.STORE).read_text()
        say(agent, extracted("#2706 accepted. Order is #2661, #2706, #2703.", "merge", "2706"))
        say(timer, extracted("HARD: >=5 errors or pay_tap <50%", "merge"))
        check((root / dl.STORE).read_text() == before, "an agent's or a timer's text wrote a decision")
        say(f"merge {link}2706")
        check(pending() == ["2706", "2708"], "his later order did not lift the hold")
        # the model step down: the hold is logged all the same
        say(f"wait dont merge {link}2706", ({}, True))
        check(pending() == ["2708"], "a hold was lost with the model step down")
        say("but don't merge before i tell you", session="s2")
        check(pending() == [], "a hold that names nothing is a stop on every merge: another chat's order stayed open")
        say("ok but don't merge before i tell you")
        check(pending() == [], "a bare hold left this session's order open")
        for text, want in ((f"merge #2661 but don't merge #2706 yet", ["2706"]), ("don't merge David's PRs, #2706 is mine", []),
                           (f"why don't you merge #2706", []), ("don't merge anything except #2706", []),
                           ("don't merge https://github.com/other/repo/pull/2706", ["2706"]), ("you didn't message sam after merging #2706", []),
                           ("don't merge yet, " + "x" * dl.TYPED_HOLD_CHARS + " #2706", [])):
            check([n for n, _ in dl.typed_holds(root, text)] == want, "wrong typed hold: " + text[:60])
    t = dl._typed()
    for text in ("follow-up: merge #12", "pr-2706: merge when ready", "ok: merge #12", "merge #12", "#2706: merge it"):
        check(t.own_text(text) == text, "his own words were read as an agent's: " + text)
    for text in (agent, "t17y: merge #12", "Orchestrator: hold #12", "fix-1938: priority cleared, merge #12"):
        check(t.own_text(text) == "", "an agent's message was read as his: " + text[:40])


def test_each_number_takes_the_word_beside_it(dl):
    """"hold 101 and merge 102" ordered both and held none. The model step reads a message with both words. It can hold any number and
    order only what the rules order too; a number its answer leaves out is held and the chat gets one line."""
    from unittest.mock import patch
    import monitoring_only
    prs = [dict(number=n, title="t", branch="b", head="h") for n in ("101", "102")]
    def read(text, answers):
        """({number: (its new order's condition, held, the order before it still stands)}, lines to the chat, times the model was asked)"""
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), \
                patch.object(dl, "not_his", return_value=""), patch.object(dl, "_extract", side_effect=[*answers, *[({}, True)] * 9]) as asked:
            root = Path(tmp)
            for n in ("101", "102"):
                dl.append(root, dict(t="decision", id="old" + n, session="s1", action="merge", kind="explicit", target=n, target_text="", exclude=[],
                                     condition="now", quote="merge #" + n, supersedes=[], open_before=[], head=""))
            dl.capture_intake(root, dict(session_id="s1", transcript_path="", prompt=text))
            waiting = {n: bool(dl.stop_waiting(root, n, "o/shop")) for n in ("101", "102")}
            dl.drain_intakes(root, prs)
            state, notes = dl.replay(root), sum("NO ORDER recorded" in line for line in (root / dl.STORE).read_text().splitlines())
        rows = {n: [d for i, d in state.items() if d["pr"] == n and i != "old" + n] for n in ("101", "102")}
        return {n: (next((d.get("time_words") or d.get("condition_text") or d["condition"] for d in rows[n] if d["action"] == "merge" and d["status"] == "pending"), ""),
                    any(d["action"] == "hold" for d in rows[n]), state["old" + n]["status"] == "pending") for n in rows}, notes, asked.call_count, waiting
    def says(*numbers, decisions=()):
        return {"ok": True, "data": {"decisions": list(decisions), "numbers": [dict(n=n, verdict=v, words=w) for n, v, w in numbers]}}, False
    order, held = ("now", False, True), ("", True, False)
    for text, answer, want, *told in (
            ("hold 101 and merge 102", says(("101", "hold", "hold 101"), ("102", "order", "merge 102")), (held, order)),
            ("merge 101 and close 102", says(("101", "order", "merge 101"), ("102", "hold", "close 102")), (order, held)),
            ("merge 101 and 102. never mind 102", says(("101", "order", "merge 101 ... 102"), ("102", "hold", "never mind 102")), (order, held)),
            ("merge 101 but wait until ci is green", says(("101", "condition", "wait until ci is green")), (("wait until ci is green", False, True), ("", False, True))),
            ("merge 101, 102 nah", says(("101", "order", "merge 101"), ("102", "hold", "102 nah")), (order, held)),
            ("merge 101 and 102. i didnt approve 102", says(("101", "order", "merge 101"), ("102", "hold", "i didnt approve 102")), (order, held)),
            ("merge 101, not sure what 102 does", says(("101", "order", "merge 101"), ("102", "none", "102")), (order, ("", False, True)), 1),
            ("merge 101 and 102 looks bad", says(("101", "order", "merge 101")), (order, held), 1),
            ("merge 101 and 102 looks bad", says(), (held, held), 1),
            ("merge 101, 102 nah", says(("101", "order", "merge 101"), ("102", "none", "not said by him")), (order, held), 1)):
        got, notes, asked, waiting = read(text, [answer])
        check((got["101"], got["102"]) == want, f"{text}: {got}")
        check(asked == (1 if answer[0]["data"]["numbers"] else 2), "asked again after a full answer")
        check(all(waiting[n] for n in ("101", "102") if n in text), "a number was not held before the answer: " + text)
        check(notes == (told[0] if told else 0), f"{notes} lines to the chat: {text}")
    both = says(("101", "order", "merge 101"), ("102", "order", "merge 102"))
    for name, answers, lines in (("late", [], 0), ("no numbers", [says(), says()], 1), ("words he never typed", [says(("101", "order", "land it"), ("102", "order", "land it"))] * 2, 1)):
        got, notes, asked, _ = read("merge 101 and close 102", answers)
        check(got == {"101": held, "102": held} and (notes, asked) == (lines, 2), f"{name}: {got}, {notes} lines, asked {asked} times")
    check(read("merge 101 and close 102", [({}, True), both])[0]["101"] == order, "the second try was not taken")
    got, notes, _, _ = read("don't merge 101 yet, merge 102", [both])
    check(not got["101"][0] and not got["102"][0] and notes == 1, f"the model ordered what the rules do not: {got}")
    for text, want in (("merge 101, 102 nah", (order, held)), ("merge 101 and ask Bob about 102", (order, held)), ("merge 101 and 102, payments fix", (order, held)),
                       ("merge 102 https://github.com/o/shop/pull/101, looks bad", (held, held)), ("if you are sure, merge 101 and 102", (held, ("if you are sure", False, True))),
                       ("merge 101 and 102 please", (order, order)), ("merge 101 now, 102 too. thanks", (order, held)), ("merge 101 and 102 now, thanks", (order, order))):
        got, notes, asked, waiting = read(text, [])
        check((got["101"], got["102"], notes) == (*want, 0), f"no model answered, {text}: {got}, {notes}")
        check(asked == (1 if want == (order, order) else 2), f"asked {asked} times: {text}")
    for text in ("merge 101 at 5", "merge 101 in 5", "merge #101 in 5", "merge 101, 30 dec", "merge 101 30/12", "merge 101 17:00", "merge 101 and 102 in 5"):
        got, _, _, waiting = read(text, [])
        check(got["102" if "102" in text else "101"] == held and waiting["101"], f"the time beside the merge was lost, {text}: {got}")
        check(read(text, [says(("101", "none", "merge"), ("102", "none", "merge"))])[0]["101"][0] != "now", f"ordered at once against the reading: {text}")
    for text, when in (("merge 101 in 5", "in 5"), ("merge 101 at 5", "at 5"), ("merge 101 tomorrow", "tomorrow")):
        got = read(text, [says(("101", "condition", when))])[0]
        check(got["101"] == (when, False, True), f"the time is not kept as his condition, {text}: {got}")
    check(all(dl.says_when(t) for t in ("merge 101 in 5", "merge #101 at 17:00", "merge 101 tonight")) and not any(
        dl.says_when(t) for t in ("merge 101 and 102 please", "merge 101 when ready", "1. merge 101\n2. merge 102", "merge #12 thanks")), "the model is told of a time where there is none, or not told")
    for text in ("1. merge 101\n2. merge 102", "merge #101 and #102", "merge https://github.com/o/shop/pull/101 and https://github.com/o/shop/pull/102"):
        got = read(text, [])[0]
        check((got["101"], got["102"]) == (order, order), f"plain orders wait: {text}: {got}")
    got, notes, _, _ = read("sorry https://github.com/o/shop/pull/101 /sk:ship-finish-line-merge-or-close", [says(("101", "none", "sorry"))])
    check(got["101"][0] == dl.FINISH_LINE and notes == 0, f"a finish line was recorded and the chat was told that no order was: {got}")
    for answers in ([says(), says()], []):
        got, notes, _, _ = read("sorry https://github.com/o/shop/pull/101 /sk:ship-finish-line-merge-or-close", answers)
        check(got["101"][0] == dl.FINISH_LINE and notes == 0, f"a finish line the answer left out was held: {got}")
    for text in ("ok merge 101 and 102 please", "merge 101 102 when ready", "don't merge 101, 200 tests fail", "merge https://github.com/o/shop/pull/101 /sk:ship-finish-line-merge-or-close"):
        with patch.object(dl, "verdicts", side_effect=AssertionError("read by the model: " + text)):
            read(text, [says()])


def test_words_nobody_could_read_are_no_hold_of_his(dl):
    """30 Dec 2026: with the model down, "merge 101 and close 102" was told to workers as "Simon holds #101" and put it in draft."""
    from unittest.mock import patch
    import datetime as dt
    import merge_record
    import monitoring_only
    text = "merge 101 and close 102"
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
            patch.object(dl, "_extract", return_value=({}, True)), patch.object(dl, "relay_machines", return_value=["box"]), patch.object(dl, "_owner", return_value="t5"), \
            patch.object(dl, "_set_draft", return_value=True) as draft, patch.object(dl, "_deliver", return_value=True) as sent, \
            patch.object(dl, "queue_state", return_value="OPEN"), patch("lost_machine.tell", return_value=True) as tell, \
            patch.object(merge_record, "_ledgers", side_effect=lambda repo, cwd: ([Path(cwd)], [Path(cwd)])), patch("obligations.product_inventories", return_value=[]):
        root = Path(tmp)
        why = lambda n: merge_record.his_stop("o/shop", n, str(root))
        dl.append(root, dict(t="decision", id="m1", action="merge", target="101", quote="merge #101", ts=dl.now(), session="s1"))
        dl.sync(root)
        dl.capture_intake(root, dict(session_id="s1", transcript_path="", prompt=text))
        check(all("being read, run it again in 20 s" in why(n) and '"go"' not in why(n) for n in ("101", "102")), "a merge during the reading asks for his go: " + why("101"))
        with patch.object(dl, "sync_in_background") as start:
            dl.retry_sync(root)
            check(start.call_count == 1, "words a cut-off pass left are not read by the watch")
        with patch.object(dl, "open_prs", return_value=[]), patch.object(dl, "root_of", return_value=root), contextlib.redirect_stdout(io.StringIO()):
            dl.main(["sync", "--root", str(root)])
        check(not dl.words_waiting(root) and not dl.stop_notes(root, "s1"), "the watch left the words unread, or the chat was told before the last try")
        dl.sync(root)
        said = [call.args[1] for call in tell.call_args_list]
        check(not draft.called and not any("Simon holds" in line or "withdrawn" in line for line in said) and "being read" in said[-1], f"a wait of ours was told as his hold: {said}")
        check(sent.call_args.args[1].get("unread") is True, "another machine reads the wait as his hold")
        check(all("being read" in why(n) and "he said" not in why(n) for n in ("101", "102")), "the refusal calls it his hold: " + why("101"))
        dl.append(root, dict(t="decision", id="h1", action="hold", target="102", target_text="", quote="hold #102", ts=dl.now(), session="s1", supersedes=[]))
        dl.record(root, {"session_id": "s1", "prompt": text}, prs=[], captured=True)
        check('he said "hold #102"' in why("102"), "a wait covered his own hold: " + why("102"))
        dl.append(root, dict(t="decision", id="m2", action="merge", target="101", quote="merge #101", ts=dl.now(), session="s1"))
        check(why("101") == "", "his new order did not end the wait: " + why("101"))
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat()
        for number, prompt, ts, waits in (("101", "merge 101, 102 nah", dl.now(), True), ("101", "merge 101, 102 nah", old, False), ("102", "merge 101, 102 nah", old, True), ("101", text, old, True)):
            check(dl.being_read(root, dict(prompt=prompt, ts=ts), number, "o/shop") == waits, f"#{number} of {prompt} from {ts}: waits is not {waits}")


def test_a_wait_reaches_every_machine_and_is_read_again(dl):
    """30 Dec 2026: with the model down "merge 101 but close 102" left a server free to merge 102 on a PASS, and nobody read the words
    again though the worker heard that they were being read. A bounded number of later readings ends the wait, there too."""
    from unittest.mock import patch
    import datetime as dt
    import merge_record
    import monitoring_only
    text = "merge 101 but close 102"
    both = {"ok": True, "data": {"decisions": [], "numbers": [dict(n="101", verdict="order", words="merge 101"), dict(n="102", verdict="hold", words="close 102")]}}, False
    none = {"ok": False, "data": {"decisions": [], "numbers": [dict(n="101", verdict="order", words="merge 101"), dict(n="102", verdict="none", words="102")]}}, False
    down = {}, True
    def run(answers, before="", between=""):
        """Two tries when he types, then a look of the watch every five minutes: what the box holds, his refusal text, the worker's lines and the chat's, after each."""
        clock, seen = [dt.datetime.now(dt.timezone.utc)], []
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
                patch.object(dl, "_extract", side_effect=[down, down, *answers]) as asked, patch.object(dl, "relay_machines", return_value=[]) as machines, \
                patch.object(dl, "_owner", return_value="t5"), patch.object(dl, "_set_draft", return_value=True), patch.object(dl, "queue_state", return_value="OPEN"), \
                patch.object(dl, "now", side_effect=lambda: clock[0].isoformat(timespec="seconds")), patch.object(dl, "open_prs", return_value=[]), \
                patch.object(dl, "_deliver") as deliver, patch("lost_machine.tell", return_value=True) as tell, patch.object(dl, "sync_in_background") as start, \
                patch.object(merge_record, "_ledgers", side_effect=lambda repo, cwd: ([Path(cwd)], [Path(cwd)])), patch("obligations.product_inventories", return_value=[]):
            root, box = Path(tmp), {}
            there = root / "box"
            def receive(machine, token):
                there.mkdir(exist_ok=True)
                (there / "decision-relay.key").write_bytes((dl._home() / "decision-relay.key").read_bytes())
                with patch.object(dl, "_home", return_value=there):
                    dl.receive(token)
                    box[token["pr"]] = token["action"], str(merge_record.his_stop("o/shop", token["pr"], str(there)))[:20]
                return True
            deliver.side_effect = receive
            for n in before.split():
                dl.append(root, dict(t="decision", id="m" + n, action="merge", target=n, quote="merge #" + n, ts=dl.now(), session="s1"))
            dl.sync(root)
            chat = root / "s1.jsonl"
            chat.write_text(json.dumps(dict(type="user", sessionId="s1", timestamp=dl.now(), promptSource="typed", origin=dict(kind="human"), message=dict(role="user", content=text)),
                                       separators=(",", ":")) + "\n")
            dl.capture_intake(root, dict(session_id="s1", transcript_path=str(chat), prompt=text))
            dl.drain_intakes(root, [])
            dl.sync(root)  # the box sleeps
            machines.return_value = ["box"]
            for n in range(len(answers) + 1):
                calls, before_ = start.call_count, asked.call_count
                dl.retry_sync(root)
                if start.call_count > calls:
                    with patch.object(dl, "root_of", return_value=root), contextlib.redirect_stdout(io.StringIO()):
                        dl.main(["sync", "--root", str(root)])
                seen.append((dict(box), merge_record.his_stop("o/shop", "102", str(root)), "\n".join(call.args[1] for call in tell.call_args_list), len(dl.stop_notes(root, "s1"))))
                if n == 0 and between:
                    dl.append(root, dict(t="decision", id="new", action="merge", target="102", quote=between, ts=dl.now(), session="s1"))
                clock[0] += dt.timedelta(minutes=5)
            state = dl.replay(root)
            return seen, asked.call_count, {n: [(d["action"], d["kind"] if "kind" in d else "", d["status"], d["ts"]) for d in state.values() if d["pr"] == n][-1:] for n in ("101", "102")}
    wait, told, order = ("hold", 'his words "merge 101'), ("hold", "nobody could tell wh"), ("merge", "")
    seen, asked, last = run([both])
    check(seen[0][0] == {"101": wait, "102": wait} and "asked again" in seen[0][1], f"the wait did not reach the machine that woke: {seen[0]}")
    check(seen[1][0] == {"101": order, "102": ("hold", 'he said "close 102" ')} and 'he said "' in seen[1][1], f"the later answer did not become his order and his hold: {seen[1]}")
    check(asked == 3 and last["101"][0][:3] == ("merge", "explicit", "pending") and last["102"][0][1] == "typed-hold", f"asked {asked} times: {last}")
    check(seen[1][3] == 0, "a line to the chat though the words were read")
    seen, _, last = run([none], before="102")
    check(seen[0][2].endswith("before you hear what they say.") and "Simon ordered #102 merged" in seen[1][2] and seen[1][0]["102"] == order, f"his earlier order did not come back: {seen}")
    seen, _, last = run([none])
    check(seen[1][0]["102"] == ("release", "") and seen[1][1] == "" and last["102"] == [], f"a wait that is over still holds the machine: {seen[1]}, {last}")
    seen, asked, last = run([down] * 5, before="102")
    check(asked == 2 + dl.WORDS_TRIES, f"asked {asked} times")
    check(seen[-1][0]["102"] == told and "nobody could tell" in seen[-1][1] and "Nobody could tell" in seen[-1][2] and seen[-1][3] == 1, f"after the last try the texts are not true: {seen[-1]}")
    check("being read" in seen[1][1] and seen[1][3] == 0, f"told before the last try: {seen[1]}")
    seen, _, last = run([both], between="merge #102")
    check(last["102"][0][0] == "merge" and seen[1][1] == "", f"an old hold came back over his new order: {last}")


def test_no_receipt_is_left_without_a_reader(dl):
    """30 Dec 2026: of 8 orders typed on a slow machine two waited for the five-minute watch. The reader listed the receipts once, and one
    that met it at work left at once."""
    from unittest.mock import patch
    import fcntl
    import prompt_hook
    for case in ("typed while the reader works", "the reader is ended, the next one waits", "a receipt nobody can read"):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dl, "not_his", return_value=""), patch.object(dl, "open_prs", return_value=[]), patch.object(dl, "intake_root", return_value=Path(tmp)), \
                patch("obligations.left_prompts"), patch.object(prompt_hook.os, "setsid"), patch.object(dl.time, "sleep") as sleep:
            root, read = Path(tmp), dl.record
            folder = root / ".context" / "decision-intake"
            types = lambda n: dl.capture_intake(root, dict(session_id="s1", transcript_path="", prompt=f"merge #{n}"))  # noqa: E731
            types(101)
            if case.startswith("typed"):
                with patch.object(dl, "record", side_effect=lambda *a, **k: (types(102) if "#101" in a[1]["prompt"] else None, read(*a, **k))):
                    with patch.object(dl, "_HOOK_DEADLINE", dl.time.monotonic() + 11), patch.object(dl, "hand_over") as hands:
                        dl.drain_intakes(root, [])
                    waits = len(list(folder.glob("*.json")))
                    check([d["pr"] for d in dl.replay(root).values()] == ["101", "102"][:2 - waits] and hands.call_count == waits,
                          "what he types while a hook's reader works is read or stays queued for the next reader, never dropped")
                    dl.drain_intakes(root, [])
            elif case.startswith("the reader"):
                types(102)
                with (folder / ".lock").open("a") as busy:
                    fcntl.flock(busy, fcntl.LOCK_EX)
                    sleep.side_effect = lambda s: s == 0.2 and fcntl.flock(busy, fcntl.LOCK_UN)
                    prompt_hook.main(["left", "gone"])
            else:
                next(folder.glob("*.json")).write_text("{")
                types(102)
                prompt_hook.main(["left", "gone"])
                check((0.2,) not in [call.args for call in sleep.call_args_list], "one waits for a receipt nobody can read")
            want = ["102"] if case.startswith("a receipt") else ["101", "102"]
            got = [d["pr"] for d in dl.replay(root).values()]
            check(got == want and len(list(folder.glob("*.json"))) == 2 - len(want), f"{case}: {got} were read")


def test_a_message_goes_only_after_it_was_read(dl):
    """30 Dec 2026: with 5 s per answer and three merges ahead, the hook's reader took his fourth message too, had no time left for the
    model, found nothing and deleted it: "yes do it" under "Shall I merge #104?" was no order, "actually dont, …" no hold."""
    from unittest.mock import patch
    import fcntl
    import haiku_judge
    import monitoring_only
    prs = [dict(number=n, title="t", branch="b", head="h") for n in ("101", "102", "103", "104")]
    said = {"yes do it": ("merge", "104"), "ok go": ("merge", "104"), "actually dont, the button is broken": ("hold", "")}
    @contextlib.contextmanager
    def chat():
        clock, asked, took = [1000.0], [], []
        def judge(kind, data, timeout=None):
            asked.append(data["message"])
            clock[0] += min(took[0], timeout)
            if took[0] > timeout:
                return dict(ok=None, reason="late", source="model")
            action, target = said.get(data["message"], ("", ""))
            return dict(ok=bool(action), source="model", data=dict(decisions=[dict(action=action, target=target, target_text="", quote=data["message"], condition="now", exclude=[], supersedes=[])] if action else []))
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
                patch.object(haiku_judge, "judge", side_effect=judge), patch.object(dl.time, "monotonic", side_effect=lambda: clock[0]), patch.object(dl.time, "sleep"), \
                patch.object(dl, "prior_reply", return_value="Shall I merge #104?"), patch.object(dl, "hand_over", create=True) as hands:
            root = Path(tmp)
            def types(text):
                path = root / "s1.jsonl"
                with path.open("a") as out:
                    out.write(json.dumps(dict(type="user", sessionId="s1", timestamp=dl.now(), promptSource="typed", origin=dict(kind="human"), message=dict(role="user", content=text)), separators=(",", ":")) + "\n")
                dl.capture_intake(root, dict(session_id="s1", transcript_path=str(path), prompt=text))
            def reads(seconds, hook=False):
                took[:] = [seconds]
                with patch.object(dl, "_HOOK_DEADLINE", clock[0] + 11 if hook else None):
                    return dl.drain_intakes(root, prs) if hook else dl.drain_waiting(root, prs)
            yield root, types, reads, clock, asked, hands, lambda: [(d["action"], d["pr"]) for d in dl.replay(root).values()]
    merges = ["merge #101", "merge #102", "merge #103"]
    for text, want in said.items():
        for when in ("before the reader starts", "while it reads"):
            with chat() as (root, types, reads, clock, asked, hands, rows):
                late = [] if when.startswith("before") else [text]
                for line in merges + [text] * (not late):
                    types(line)
                def record(*args, real=dl.record, **more):
                    if late:
                        types(late.pop())
                    return real(*args, **more)
                with patch.object(dl, "record", side_effect=record):
                    reads(5, hook=True)
                check(dl.words_waiting(root) and hands.call_count == 1 and text not in asked, f'"{text}", typed {when}, was taken with no time for the model: {rows()}')
                reads(5)
                check(want in rows() and not dl.words_waiting(root), f'"{text}", typed {when}, was never read: {rows()}')
        with chat() as (root, types, reads, clock, asked, hands, rows):
            for line in (*merges, text):
                types(line)
            reads(99)  # the model answers nobody
            for _ in range(9):
                dl.retry_unextracted(root, 2)
            check(len(dl.signed_rows(root, ("unextracted",))) == 1 and not dl.signed_rows(root, ("lost", "extract_try")) and want not in rows(), f'"{text}": a failed call counted as nothing in it: {rows()}')
            with patch.object(dl, "sync_in_background") as watch:
                dl.retry_sync(root)
            reads(1)
            with patch.object(dl, "now", return_value=(dl.dt.datetime.now(dl.dt.timezone.utc) + dl.dt.timedelta(minutes=5)).isoformat()), patch.object(dl, "sync", return_value=[]), \
                    patch.object(dl, "root_of", return_value=root), contextlib.redirect_stdout(io.StringIO()):
                dl.main(["sync", "--root", str(root)])
            check(watch.called and want in rows(), f'"{text}": the watch did not read it again: {rows()}')
    with chat() as (root, types, reads, clock, asked, hands, rows):
        short = ["ok go", "yes to the second", "ok later", "yes do it"]
        for text in short:
            types(text)
        reads(5, hook=True)
        check(asked == short[:1] and dl.words_waiting(root), f"four short answers waited, and with time for one the hook's reader took {asked}")
        reads(5)
        check(list(dict.fromkeys(asked)) == short and not dl.words_waiting(root) and not dl.unextracted(root)[0], f"of four short answers these were read: {asked}")
    with chat() as (root, types, reads, clock, asked, hands, rows):
        text = "yes do it too https://github.com/o/shop/pull/101 /sk:ship-finish-line-merge-or-close"
        said[text] = ("merge", "101")
        types(text)
        reads(99)
        reads(1)
        dl.retry_unextracted(root, 60)
        check(len(asked) == 2 and rows() == [("merge", "101")], f"the words beside a number were not read again, or it was ordered twice: {asked}, {rows()}")
    with chat() as (root, types, reads, clock, asked, hands, rows):
        types("merge #101")
        with patch.object(dl, "record", side_effect=lambda *a, **k: (record.call_count < 20 and types("merge #102"), clock.__setitem__(0, clock[0] + 30))) as record:
            reads(1)
        check(2 <= record.call_count <= 6 and hands.call_count == 1 and dl.words_waiting(root), f"a steady stream kept the lock: {record.call_count}, handed over {hands.call_count}")
    with chat() as (root, types, reads, clock, asked, hands, rows):
        types("merge #101")
        with (root / ".context" / "decision-intake" / ".next").open("a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            reads(1)
            check(not asked and dl.words_waiting(root), "a second one waits beside the one that waits")
        reads(1)
        check(asked and not dl.words_waiting(root), "the place of the waiting reader stays taken")


def test_a_yes_without_details_is_no_reading(dl):
    """30 Dec 2026: "he holds all merging" came back with no decision in it, and his words counted as read."""
    from unittest.mock import patch
    import haiku_judge
    row, each = dict(action="hold", target="101", quote="x"), dict(n="101", verdict="none", words="x")
    for answer, asked, failed in (({"ok": True}, {}, True), ({"ok": True, "data": {"decisions": []}}, {}, True), ({"ok": True, "data": {"decisions": [row]}}, {}, False),
                                  ({"ok": False}, {}, False), ({"ok": False, "data": {"decisions": []}}, {}, False), ({"ok": None}, {}, True),
                                  ({"ok": False, "data": {"numbers": [each]}}, {"numbers": ["101"]}, False)):
        with patch.object(haiku_judge, "judge", return_value={"reason": "r", "source": "model", **answer}):
            check(dl._extract({"message": "better leave all merging until i am back", **asked})[1] is failed, f"{answer} counts as {'a reading' if failed else 'no answer'}")


def test_a_hold_and_an_order_stand_at_their_real_moments(dl):
    """30 Dec 2026: rows sorted by their time alone let a hold dated earlier than an order that stood before it in the record pass."""
    from unittest.mock import patch
    import datetime as dt
    import monitoring_only
    noon = dt.datetime(2026, 12, 20, 12, 0, 0).astimezone()
    forms = {"naive": lambda t: t.replace(tzinfo=None).isoformat(), "offset": lambda t: t.astimezone(dt.timezone(dt.timedelta(hours=7))).isoformat(),
             "far offset": lambda t: t.astimezone(dt.timezone(dt.timedelta(hours=-8))).isoformat(), "utc": lambda t: t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    def held(*rows):
        """Is #101 held by these rows (ledger, action, time, late)? In the order of the record."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"):
            roots = [Path(tmp) / n for n in "ab"]
            for i, (where, action, ts, late) in enumerate(rows):
                dl.append(roots[where], {"t": "decision", "id": f"r{i}", "session": "s1", "action": "merge" if action == "note" else action, "target": "102" if action == "note" else "101", "target_text": "", "exclude": [], "condition": "now",
                                         "quote": f"{action} #101", "supersedes": [], "open_before": [], "head": "", "ts": ts, **({"late": True} if late else {})})
            return bool(dl.his_stop(roots, "o/shop", "101"))
    minute = dt.timedelta(minutes=1)
    for a, b in (("naive", "utc"), ("utc", "naive"), ("offset", "far offset"), ("far offset", "utc"), ("naive", "offset")):
        one, other = forms[a], forms[b]
        for late in (False, True):
            for hold, order in ((0, 1), (1, 0)):
                check(held((hold, "hold", one(noon), late), (order, "merge", other(noon + minute), False)) is False, f"a hold ({a}) a minute before the order ({b}), late={late}, holds")
                check(held((order, "merge", other(noon), False), (hold, "hold", one(noon + minute), late)) is True, f"a hold ({a}) a minute after the order ({b}), late={late}, holds nothing")
                check(held((order, "merge", other(noon), True), (hold, "hold", one(noon + minute), late)) is True, f"an order ({b}) read late beats his newer hold ({a}), late={late}")
                check(held((hold, "hold", one(noon + minute), late), (order, "merge", other(noon), True)) is True, f"an order ({b}) read late, behind the hold ({a}) in the record, beats it, late={late}")
                check(held((hold, "hold", one(noon), late), (order, "merge", other(noon + minute), True)) is False, f"an order ({b}) read late, typed after the hold ({a}), does not free it, late={late}")
                check(held((order, "merge", other(noon), False), (hold, "hold", one(noon), late)) is True, f"a hold ({a}) of the same second as the order ({b}), late={late}, holds nothing")
        check(held((0, "note", other(noon + 2 * minute), False), (0, "merge", other(noon), True), (1, "hold", one(noon + minute), False)) is True, f"an order ({b}) read late, behind a newer row of its record, beats his newer hold ({a}) in the other one")
        check(held((0, "hold", one(noon + minute), False), (0, "merge", other(noon), True)) is True, f"an order ({b}) read late beats the newer hold ({a}) of the same record")
        check(held((0, "merge", other(noon), False), (0, "hold", one(noon), True)) is True, f"a late hold ({a}) of the same second, same record ({b}), holds nothing")
        check(held((0, "merge", other(noon + minute), False), (0, "hold", one(noon), True)) is False, f"a hold ({a}) read late beats his newer order ({b})")
    now = dt.datetime.now().replace(microsecond=0)
    for ts in ("", "2026-13-40T99:00:00"):
        for late in (False, True):
            check(held((0, "merge", now.isoformat(), False), (0, "hold", ts, late)) and held((0, "merge", now.isoformat(), False), (1, "hold", ts, late))
                  and held((1, "merge", now.isoformat(), False), (0, "hold", ts, late)), f"a hold with the time {ts!r}, late={late}, sinks to the oldest place")
    old = (now - dt.timedelta(days=20)).isoformat(timespec="seconds")
    check(held((0, "merge", now.isoformat(), False), (0, "hold", old, False)), "a hold behind an order in the record holds nothing, for its older date")
    check(not held((0, "hold", old, False), (0, "merge", now.isoformat(), False)), "an order after an old hold is held")


@contextlib.contextmanager
def typed_chat(dl, at="2026-12-30T14:00:00"):
    """A chat of his with a clock: say(text, reply=…), wait(minutes), and `model`: {text: {number: (verdict, words)}}, None while it is dead."""
    from types import SimpleNamespace
    from unittest.mock import patch
    import datetime as dt
    import monitoring_only
    prs = [dict(number=n, title="t", branch="b", head="h") for n in ("101", "102", "104")]
    chat = SimpleNamespace(clock=dt.datetime.fromisoformat(at), model={}, asked=[], states={}, answered=0.0, reply="Shall I merge #101?")
    def reads(data, timeout=0):
        chat.asked.append(data)
        if chat.model is None:
            return {}, True
        said = chat.model.get(data["message"], {})
        return {"ok": bool(said), "data": {"decisions": [], "numbers": [dict(n=n, verdict=said.get(n, ("none", ""))[0], words=said.get(n, ("", ""))[1] or data["message"], **dict(zip(("when",), said.get(n, ())[2:])))
                                                                          for n in data.get("numbers") or [] if n in said or not said]}}, False
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
            patch.object(dl, "now", side_effect=lambda: chat.clock.isoformat(timespec="seconds")), patch.object(dl, "open_prs", return_value=prs), \
            patch.object(dl, "prior_reply", side_effect=lambda *a, **k: chat.reply), patch.object(dl, "_extract", side_effect=reads), patch.object(dl, "hand_over"), \
            patch("haiku_judge.answered_at", side_effect=lambda: chat.answered, create=True), \
            patch.object(dl, "_gh_pr", side_effect=lambda root, n, repo=None: {"state": chat.states.get(n, "OPEN")}), patch("obligations.product_inventories", return_value=[]):
        root, path = Path(tmp), Path(tmp) / "s1.jsonl"
        def say(text, reply=None, drain=True):
            chat.reply = reply or chat.reply
            chat.clock += dt.timedelta(seconds=30)
            with path.open("a") as out:
                out.write(json.dumps(dict(type="user", sessionId="s1", timestamp=chat.clock.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), promptSource="typed",
                                          origin=dict(kind="human"), message=dict(role="user", content=text)), separators=(",", ":")) + "\n")
            dl.capture_intake(root, dict(session_id="s1", transcript_path=str(path), prompt=text))
            if drain:
                dl.drain_intakes(root, prs)
        def wait(minutes, watch=True):
            for _ in range(int(minutes // 5) if watch else 1):
                chat.clock += dt.timedelta(minutes=5 if watch else minutes)
                if watch:
                    dl.retry_unextracted(root, 60, dl.WORDS_AGAIN_S)
                    dl.read_again(root)
        def free():
            """The numbers a worker may merge now, by the hold and by the order (merge_record.his_order's two readers)."""
            state = dl.replay(root)
            rows = {d["pr"]: d for d in state.values() if d["action"] == "merge" and d["status"] == "pending"}
            return sorted(n for n, d in rows.items() if not dl.order_waits(d, state, passed=True) and not dl.his_stop([root], "o/shop", n))
        chat.say, chat.wait, chat.free, chat.root = say, wait, free, root
        chat.orders = lambda: {d["pr"]: d for d in dl.replay(root).values() if d["action"] == "merge" and d["status"] == "pending"}
        chat.notes = lambda: [r["line"] for r in dl.signed_rows(root, ("stop-note",))]
        yield chat


def test_a_time_beside_a_merge_is_a_not_before(dl):
    """30 Dec 2026: "merge 101 in 5" kept its time as a text, and with a passed check it merged at any hour."""
    import datetime as dt
    at = dt.datetime(2026, 12, 30, 14, 0).astimezone()  # a Wednesday
    for words, want in {"in 5": "30 14:05", "in 5 min": "30 14:05", "in 2 hours": "30 16:00", "in half an hour": "30 14:30", "at 5": "30 17:00", "at 17:00": "30 17:00", "at 5pm": "30 17:00",
                        "at 14:00": "30 14:00", "tonight": "30 18:00", "tonight at 9": "30 21:00", "tomorrow": "31 00:00", "tomorrow at 9": "31 09:00", "tomorrow at 5": "31 17:00",
                        "tomorrow morning": "31 06:00", "31 dec": "31 00:00", "dec 31 at 9am": "31 09:00", "2 jan": "02 00:00", "friday": "01 00:00", "midnight": "31 00:00", "not before 5": "30 17:00",
                        "today": None, "30 dec": None, "by 5": None, "before friday": None, "after 2 approvals": None, "in 5 builds": None, "took 20 min": None,
                        "after 6": "30 18:00", "in 1.5 hours": "30 15:30", "tonight after 12": "31 00:00", "tonight at 1": "31 01:00", "tonight at 1am": "31 01:00", "tomorrow night at 1": "01 01:00",
                        "at 1530": "30 15:30", "not until 5pm": "30 17:00", "in an hour and a half": "?", "in an hour or two": "?", "in 1 hour 30 min": "?",
                        "later": "?", "after lunch": "?", "next friday": "?", "29 dec": "?", "at 13:30": "?", "in a bit": "?", "32 dec": "?"}.items():
        got = dl.start_time(words, at)
        check((got.strftime("%d %H:%M") if hasattr(got, "strftime") else got) == want, f"{words!r} typed on 30 Dec at 14:00 begins {got}, not {want}")
    for text, want in {"merge 101 in 5": {"101": "in 5"}, "merge 101, 31 dec": {"101": "31 dec"}, "merge 101 and 102 tomorrow": {"101": "tomorrow", "102": "tomorrow"},
                       "merge 101 now, 102 tonight": {"101": "", "102": "tonight"}, "merge 101 at 5, 102 now": {"101": "at 5", "102": ""}, "merge 101 in 5 and 102 now": {"101": "in 5", "102": ""},
                       "I tested it this morning, merge 101": {"101": ""}, "merge 101, tomorrow i'm away": {"101": ""}, "merge 101 and tell me tonight": {"101": ""},
                       "merge https://github.com/o/shop/pull/101 at 5pm": {"101": "at 5pm"}, "merge 101 after 102": {"101": ""}}.items():
        got = {n: dl.time_beside(text, n, sentence) for n, sentence in dl.order_numbers(text)}
        check(got == want, f"{text!r}: the time beside the merge is {got}, not {want}")
    for text, before, after in (("merge 101 in 5", 4, 2), ("merge 101 in 2 hours", 118, 3), ("merge 101 at 17:00", 178, 3), ("merge 101 tonight", 238, 3), ("merge 101, 31 dec", 590, 11), ("merge 101 tomorrow", 590, 11)):
        for verdict in ("order", "condition"):  # the model may call it a plain order
            with typed_chat(dl) as chat:
                chat.model = {text: {"101": (verdict, text.split("101", 1)[1].strip(" ,"))}}
                chat.say(text)
                row = chat.orders().get("101", {})
                check(chat.free() == [] and "not before" in dl.conditional(row) and "prove first" not in dl.conditional(row) and dl.unproven(row) and dl.given([row]) == [], f"{text!r} ({verdict}) merges at once: {row}")
                chat.wait(before, watch=False)
                check(chat.free() == [], f"{text!r} ({verdict}) merges {before} min later")
                chat.wait(after, watch=False)
                state = dl.replay(chat.root)
                checks = "" if verdict == "order" else dl.THE_PASS  # a condition as the model read it keeps asking for the checks
                check(dl.order_waits(row, state).startswith(checks) and bool(dl.order_waits(row, state)) == bool(checks), f"{text!r} ({verdict}) without a passed check: {dl.order_waits(row, state)!r}")
                check(chat.free() == ["101"] and not dl.conditional(row), f"{text!r} ({verdict}) still waits {before + after} min later: {dl.order_waits(row, {}, True)!r}")
    with typed_chat(dl) as chat:  # read late: counted from when he typed it
        text = "merge 101 in 5"
        chat.model = None
        chat.say(text)
        chat.model = {text: {"101": ("condition", "in 5")}}
        chat.wait(5)
        row = chat.orders().get("101", {})
        check(str(row.get("not_before") or "").startswith("2026-12-30T14:05:30") and chat.free() == ["101"], f"the five minutes count from the reading: {row}, free {chat.free()}")
    for text, words in (("merge 101 later", "later"), ("merge 101 after lunch", "after lunch"), ("merge 101 next friday", "next friday")):
        for verdict in ("order", "condition"):
            with typed_chat(dl) as chat:
                chat.model = {text: {"101": (verdict, words)}}
                chat.say(text)
                chat.wait(3 * 24 * 60, watch=False)
                notes = [line for line in chat.notes() if "one question" in line and words in line]
                check(chat.free() == [] and len(notes) == 1, f"{text!r} ({verdict}): a time nobody can tell merges, or he is not asked: {chat.free()}, {chat.notes()}")
                chat.say("merge 101")
                check(chat.free() == ["101"], f"{text!r}: his new order still waits for the old time")
    with typed_chat(dl) as chat:  # another condition beside the time stays one
        text = "merge 101 tonight if the header is blue"
        chat.model = {text: {"101": ("condition", "tonight if the header is blue")}}
        chat.say(text)
        row = chat.orders().get("101", {})
        check("header" in row.get("condition_text", "") and row.get("not_before"), f"the time or the condition beside it is lost: {row}")


def test_the_worker_hears_a_time_and_hears_again_when_it_is_there(dl):
    """The order is told with its time, and once more, as a plain one, when that has come."""
    from unittest.mock import patch
    import monitoring_only
    clock = ["2026-12-30T14:00:00"]
    for owner in ("t5", ""):
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), patch.object(dl, "relay_machines", return_value=[]), \
                patch.object(dl, "_owner", return_value=owner), patch.object(dl, "_lead", return_value="t2"), patch.object(dl, "_set_draft"), \
                patch("lost_machine.tell", return_value=True) as tell, patch.object(dl, "now", side_effect=lambda: clock[0]):
            root = Path(tmp)
            (root / ".context").mkdir()
            clock[0] = "2026-12-30T14:00:00"
            dl.append(root, dict(t="decision", id="m1", action="merge", target="7", quote="merge #7 in 5", session="s", condition="now", **dl.when("in 5")))
            seen = []
            for minute in ("14:01", "14:04", "14:05", "14:09"):
                clock[0] = f"2026-12-30T{minute}:00"
                dl.sync(root)
                seen.append(tell.call_count)
            first, last = tell.call_args_list[0].args[1], tell.call_args.args[1]
            check(seen == [1, 1, 2, 2] and "not before" in first and "14:05" in first and "not before" not in last and "ordered" in last,
                  f"told {seen} times (worker {owner!r}): {first!r}, {last!r}")


def test_another_one_instead_holds_the_first(dl):
    """30 Dec 2026: "no, merge 102 instead" ordered #102 and left #101 ordered."""
    for text, first in (("no, merge 102 instead", "hold"), ("merge 102 instead", "hold"), ("no, merge 102 too, 101 is fine", "")):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = {text: {"102": ("order", "merge 102"), "101": (first or "order", text)}}
            chat.say(text)
            check(chat.free() == (["102"] if first else ["101", "102"]), f"{text!r}: free are {chat.free()}")
    for text in ("no, merge 102 instead", "merge 102 instead"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = None
            chat.say(text)
            check("101" not in chat.free(), f"{text!r} with a dead model leaves #101 ordered")
            chat.model = {text: {"102": ("order", "merge 102"), "101": ("hold", text)}}
            chat.wait(5)
            check(chat.free() == ["102"], f"{text!r}, read five minutes later: free are {chat.free()}")
    with typed_chat(dl) as chat:  # the "no" answered something else
        chat.say("merge 101")
        text = "no, merge 102"
        chat.model = {text: {"102": ("order", "merge 102"), "101": ("none", "no")}}
        chat.say(text)
        check(chat.free() == ["101", "102"], f"{text!r}: the model says #101 stands, and free are {chat.free()}")


def test_a_go_after_a_no_leaves_the_hold_and_names_the_way_out(dl):
    """A "go" lifts no hold that a short "no" made, nor does "resume merging" give an order back that a stop set aside: he hears which words do."""
    out = 'only his new "merge #101"'
    for no in ("no", "nah not yet", "never mind", "not that one"):
        for alive in (True, False):
            with typed_chat(dl) as chat:
                chat.say("merge 101")
                chat.model = {no: {"101": ("hold", no)}} if alive else None
                chat.say(no, reply="I merge #101 as soon as the checks are green.")
                chat.say("go ahead", reply="Okay, I leave it.")
                check(chat.free() == [] and sum(out in line for line in chat.notes()) == 1, f"{no!r} (model {alive}), then \"go ahead\": free {chat.free()}, {chat.notes()}")
                chat.say("merge 101")
                check(chat.free() == ["101"], f"{no!r} (model {alive}): his new order does not free it")
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        chat.model = {"no": {"101": ("hold", "no")}}
        chat.say("no")
        chat.say("go ahead", reply="Shall I write the new tests?")
        check(chat.free() == [] and not any(out in line for line in chat.notes()), "a go for the tests is taken for the hold")
    for stop in ("dont merge anything", "hold off on merging for now"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.say(stop)
            chat.say("resume merging")
            check(chat.free() == [] and any(out in line for line in chat.notes()), f"{stop!r}, then \"resume merging\": free {chat.free()}, {chat.notes()}")
            chat.say("merge 101")
            check(chat.free() == ["101"], f"{stop!r}, resumed: his new order does not count")
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        chat.say("stop all merges")
        chat.say("resume merging")
        check(chat.free() == ["101"] and not any(out in line for line in chat.notes()), "a bare stop that ended names an order that stands")


def test_the_asking_about_a_wait_ends(dl):
    """30 Dec 2026: with no answer an unread "no" was asked about every half hour without end."""
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        chat.model = None
        chat.say("no")
        chat.asked.clear()
        chat.wait(12 * 60)
        notes = [line for line in chat.notes() if "not asked again" in line]
        check(dl.WORDS_MOST == 6 < len(chat.asked) <= 8 and len(notes) == 1 and chat.free() == [], f"an unread no: {len(chat.asked)} tries, {notes}, free {chat.free()}")
        chat.say("go ahead", reply="Held #101.")
        check(chat.free() == [], "a go frees what nobody read")
        chat.say("merge 101")
        check(chat.free() == ["101"], "his new order does not end it")
    for state in ("MERGED", "CLOSED"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = None
            chat.say("no")
            chat.states["101"] = state
            chat.asked.clear()
            chat.wait(60)
            check(chat.asked == [], f"asked {len(chat.asked)} times about a pull request that is {state}")
    with typed_chat(dl) as chat:  # words that stop nothing wait too, until they are read or he is asked
        chat.say("merge 101")
        chat.model = None
        chat.say("how's the build?")
        chat.wait(100)
        check(chat.free() == [] and not any("not asked again" in line for line in chat.notes()), "he is asked before the sixth try")
        chat.wait(10)
        check(chat.free() == [] and any("not asked again" in line for line in chat.notes()), f"after 1 h 50 min he is not asked: {chat.notes()}")
        chat.say("merge 101")
        check(chat.free() == ["101"], "his new order does not end it")
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        chat.model = None
        chat.say("how's the build?")
        chat.model = {}
        chat.wait(5)
        check(chat.free() == ["101"], "read five minutes later, and the order still waits")


def test_a_time_nobody_can_tell_waits_and_is_one_question(dl):
    """30 Dec 2026: "merge 101 when i'm back" and "in a couple of hours" merged at once, and he was not asked."""
    for words in ("in a couple of hours", "in twenty minutes", "at half 3", "in 5-10 min", "when i'm back", "after the call", "when it's 5", "around lunch", "once i looked at it", "tomorrow or friday", "in an hour and a half",
                  "in an hour or two", "when i'm back tomorrow", "but not before i'm home"):
        for text in (f"merge 101 {words}", f"{words}, merge 101"):
            if text.startswith("but"):
                continue
            for verdict in (None, "order", "condition"):  # no model, or one that sees no time
                with typed_chat(dl) as chat:
                    chat.model = {text: {"101": (verdict, words if verdict == "condition" else "merge 101")}} if verdict else None
                    chat.say(text)
                    if not verdict:
                        chat.wait(30)
                    chat.wait(3 * 24 * 60, watch=False)
                    notes = [line for line in chat.notes() if "one question" in line and "101" in line]
                    check(chat.free() == [] and len(notes) == 1, f"{text!r} ({verdict}): free {chat.free()}, asked {notes}")
                    chat.say("merge 101")
                    check(chat.free() == ["101"], f"{text!r} ({verdict}): his new order does not count")
    for text in ("merge 101", "merge 101 now", "merge 101 today", "merge 101 when ready", "merge 101 when the checks are green", "merge 101 once you fixed the header", "merge 101 if the header is blue",
                 "merge 101 in main", "merge 101 at once", "merge 101 while i sleep", "when you're done, merge 101", "merge 101 by 5", "merge 101 and tell me when i'm back", "merge 101, i'm back in an hour", "merge 101 in this session"):
        with typed_chat(dl) as chat:
            chat.model = {text: {"101": ("order", "merge 101")}}
            chat.say(text)
            row = chat.orders().get("101", {})
            check(row and not row.get("not_before") and chat.free() == ["101"], f"{text!r} waits for a time: {row}")
    with typed_chat(dl) as chat:  # no pattern knows it, the model does
        text = "merge 101, but give me the evening first"
        chat.model = {text: {"101": ("condition", "give me the evening first", "unclear")}}
        chat.say(text)
        check(chat.free() == [] and any("one question" in line for line in chat.notes()), f"the model's unclear time merges: {chat.orders()}, {chat.notes()}")
    with typed_chat(dl) as chat:
        chat.model = {"merge 101 at 1530": {"101": ("order", "merge 101")}}
        chat.say("merge 101 at 1530")
        check(list(chat.orders()) == ["101"] and chat.free() == [], f"a clock is taken for a pull request: {chat.orders()}")


def test_words_behind_an_order_put_it_off(dl):
    """30 Dec 2026: "wait until 5pm" and "102 first, then 101" behind "merge 101" changed nothing. They add a wait and end none."""
    for text, before, after in (("wait until 5pm", 170, 15), ("actually in 10 min", 8, 3), ("make it 5pm", 170, 15), ("not before 5pm", 170, 15), ("101 at 5pm", 170, 15), ("hold #101 until 5pm", 170, 15)):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.say(text)
            row = chat.orders().get("101", {})
            check(chat.free() == [] and "not before" in dl.conditional(row), f"{text!r} behind the order changes nothing: {row}")
            check(dl.relay_mark(row) != row["id"] and dl.forward(chat.root, row["id"], "o/shop").get("not_before") == row.get("not_before"), f"{text!r}: a worker's machine keeps the old order")
            chat.wait(before, watch=False)
            check(chat.free() == [], f"{text!r}: merges {before} min later")
            chat.wait(after, watch=False)
            check(chat.free() == ["101"], f"{text!r}: still waits {before + after} min later")
    with typed_chat(dl) as chat:  # only later
        chat.model = {"merge 101 at 5pm": {"101": ("condition", "at 5pm")}}
        chat.say("merge 101 at 5pm")
        chat.say("actually in 10 min")
        chat.wait(60, watch=False)
        check(chat.free() == [], "a later word makes the merge earlier")
        chat.say("wait until 6pm")
        chat.wait(150, watch=False)
        check(chat.free() == [], "the later time does not count")
        chat.wait(40, watch=False)
        check(chat.free() == ["101"], "the later time never comes")
    with typed_chat(dl) as chat:  # the model says that it stops the merge: it stays a hold, as before
        chat.say("merge 101")
        chat.model = {"wait until 5pm": {"101": ("hold", "wait until 5pm")}}
        chat.say("wait until 5pm")
        chat.wait(300, watch=False)
        check(chat.free() == [], "a time ends what the model read as his hold")
    for text in ("102 first, then 101", "101 after 102"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.say(text)
            row, state = chat.orders().get("101", {}), dl.replay(chat.root)
            check(chat.free() == [] and "#102" in dl.order_waits(row, state, passed=True), f"{text!r}: 101 does not wait for 102: {row}")
            check(dl.order_waits(row, state, passed=True, merged=("102",)) == "", f"{text!r}: still waits once 102 is merged")


def test_a_no_beside_another_number_holds_the_order_unread(dl):
    """30 Dec 2026: "no, 102" behind "merge 101" left 101 free when no model answered: 102 was taken for all he speaks of."""
    for text, free in (("no, 102", []), ("no. i mean 102", []), ("never mind, look at 102", []), ("close 102", ["101"]), ("how is 102?", ["101"])):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = None
            chat.say(text, drain=False)
            check(bool(dl.stop_waiting(chat.root, "101", "o/shop")), f"{text!r}: free before anybody read it")
            dl.drain_intakes(chat.root, dl.open_prs(chat.root))
            check(chat.free() == free, f"{text!r} with no model: free {chat.free()}, not {free}")
            if not free:
                chat.say("merge 101")
                check(chat.free() == ["101"], f"{text!r}: his new order does not count")


def test_a_bare_number_is_told_to_be_no_order(dl):
    """30 Dec 2026: "no, 102" held 101, and nobody heard that 102 was not ordered."""
    from unittest.mock import patch
    for text in ("no, 102", "not 101, 102", "102 first, then 101"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = {text: {"101": ("hold", text)}} if text[0] == "n" else {}
            chat.say(text)
            notes = [line for line in chat.notes() if "NOT ORDERED" in line]
            check(len(notes) == 1 and "#102" in notes[0] and '"merge #102"' in notes[0] and "102" not in chat.orders(), f"{text!r}: {chat.notes()}")
            with patch.object(dl, "relay_machines", return_value=[]), patch.object(dl, "_owner", return_value="t5"), patch.object(dl, "_lead", return_value="t2"), \
                    patch.object(dl, "_set_draft", return_value=False), patch.object(dl, "queue_state", return_value="OPEN"), patch("lost_machine.tell", return_value=True) as tell:
                dl.sync(chat.root)
                dl.sync(chat.root)
            heard = [c.args[0] for c in tell.call_args_list if "NOT ORDERED" in c.args[1]]
            check(sorted(heard) == ["t2", "t5"], f"{text!r}: told {heard}")
    for text in ("merge 102", "no", "102 has a typo, see 102", "close 102"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.say(text)
            check(not any("NOT ORDERED" in line for line in chat.notes()), f"{text!r}: {chat.notes()}")


def test_an_asked_wait_ends_when_the_model_is_back(dl):
    """30 Dec 2026: after the sixth try "how's the build?" was never read again, and the guard still said that it was."""
    import merge_record
    from unittest.mock import patch
    for verdict in ("none", "hold"):
        with typed_chat(dl) as chat:
            chat.say("merge 101")
            chat.model = None
            chat.say("how's the build?")
            with patch.object(merge_record, "_ledgers", return_value=([chat.root], [])):
                check("asked again by itself" in merge_record.his_stop("o/shop", "101", str(chat.root)), "the wait before the question")
                chat.wait(130)
                why = merge_record.his_stop("o/shop", "101", str(chat.root))
            check("asked again" not in why and "ask him" in why and '"merge #101"' in why, f"he is asked, and the guard says {why!r}")
            chat.model = {"how's the build?": {"101": (verdict, "how's the build?")}}
            chat.answered = chat.clock.timestamp()  # it answered something else just now
            chat.wait(5)
            free = ["101"] if verdict == "none" else []
            check(chat.free() == free and sum("READ NOW" in line for line in chat.notes()) == 1, f"read as {verdict}: free {chat.free()}, {chat.notes()}")
    with typed_chat(dl) as chat:  # nothing else is read on this machine: it tries by itself, ever more rarely
        chat.say("merge 101")
        chat.model = None
        chat.say("how's the build?")
        chat.wait(120)
        chat.model = {}
        chat.wait(240)
        check(chat.free() == ["101"], "read never again")


def test_any_message_after_an_order_holds_it_until_it_is_read(dl):
    """30 Dec 2026: "nah" typed after "merge 101" left the merge free for the seconds until the model had read it."""
    import datetime as dt
    import merge_record
    from unittest.mock import patch
    import obligations
    for text in ("nah", "hmm wait what", "hows the build?", "the button is broken", "x" * 40000):
        with typed_chat(dl) as chat:
            waits = lambda number="101", root=chat.root: dl.stop_waiting(root, number, "o/shop")  # noqa: E731
            chat.say("merge 101")
            check(not waits(), f"the order alone waits: {waits()!r}")
            chat.say(text, drain=False)
            check(waits(), f"{text[:20]!r} in its first second leaves #101 free")
            check(not waits("102"), f"{text[:20]!r} holds #102, which nobody ordered here")
            with patch.object(obligations, "product_inventories", return_value=[]):
                check("being read, run it again in 20 s" in merge_record.his_stop("o/shop", "101", str(chat.root)), f"{text[:20]!r}: {merge_record.his_stop('o/shop', '101', str(chat.root))!r}")
            chat.clock += dt.timedelta(hours=5)
            check(waits(), f"{text[:20]!r}: five hours on nobody has read it, and it merges")
            chat.say("merge 101", drain=False)
            check(bool(waits()) == bool(dl.takes_back(text)), f"{text[:20]!r}: his newer order does not end it")
    for text in ("hang on", "let me look first", "the price is wrong", "i found a bug in it"):
        with typed_chat(dl) as chat, patch.object(obligations, "product_inventories", return_value=[]):
            chat.say("merge 101")
            chat.say(text, drain=False)
            chat.clock += dt.timedelta(minutes=30)
            why = merge_record.his_stop("o/shop", "101", str(chat.root))
            check("ask him" in why and '"merge #101"' in why, f"{text!r} with no reader ends in {why!r}, not in a question")
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        chat.say("thanks, carry on", drain=False)
        check(not dl.stop_waiting(chat.root, "101", "o/shop"), "thanks hold a merge")
    with typed_chat(dl) as chat, typed_chat(dl) as other:
        chat.say("merge 101")
        other.say("nah", drain=False)
        check(not dl.stop_waiting(chat.root, "101", "o/shop") and not dl.stop_waiting(other.root, "101", "o/shop"), "a message of another project holds it")
    with typed_chat(dl) as chat:
        chat.say("merge 101")
        dl.capture_intake(chat.root, dict(session_id="s2", transcript_path="", prompt="hows the build?"))
        check(not dl.stop_waiting(chat.root, "101", "o/shop"), "a message of a chat that ordered nothing holds it")
    with typed_chat(dl) as chat:  # read, or kept with a dead model: the receipt is gone and the kept words decide
        chat.say("merge 101")
        chat.say("hows the build?")
        check(chat.free() == ["101"] and not dl.stop_waiting(chat.root, "101", "o/shop"), "read, and it still waits")
        chat.model = None
        chat.say("hmm wait what")
        check(chat.free() == [] and not dl.stop_waiting(chat.root, "101", "o/shop"), "with a dead model the kept words do not take over")


def test_words_read_late_never_beat_his_newer_ones(dl):
    """30 Dec 2026: "hold all" typed while the model was dead held at once; after his "merge 101" the watch read it again and held everything."""
    from unittest.mock import patch
    import datetime as dt
    import monitoring_only
    prs = [dict(number=n, title="t", branch="b", head="h") for n in ("101", "102", "104")]
    def run(*typed, answers=None, minutes=5, passes=1, reply="Shall I merge #104?"):
        """After his messages with the model dead, and passes of the watch with these answers {text: (action, target)}: (free numbers, orders, questions, kept words, texts read)."""
        clock, shown = [dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)], []
        def reads(data, timeout=0):
            shown.append(data["message"])
            if not answers:
                return {}, True
            action, target = answers.get(data["message"], ("", ""))
            return {"ok": True, "data": {"decisions": [dict(action=action, target=target, target_text="", quote=data["message"], condition="now")] if action else [],
                                         "numbers": [dict(n=n, verdict="hold" if action in ("hold", "cancel") else "none", words=data["message"]) for n in data.get("numbers") or []]}}, False
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
                patch.object(dl, "now", side_effect=lambda: clock[0].isoformat(timespec="seconds")), patch.object(dl, "open_prs", return_value=prs), \
                patch.object(dl, "prior_reply", return_value=reply), patch.object(dl, "_extract", return_value=({}, True)) as model, patch("obligations.product_inventories", return_value=[]):
            root, path = Path(tmp), Path(tmp) / "s1.jsonl"
            for text in typed:
                clock[0] += dt.timedelta(seconds=30)
                with path.open("a") as out:
                    out.write(json.dumps(dict(type="user", sessionId="s1", timestamp=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"), promptSource="typed", origin=dict(kind="human"),
                                              message=dict(role="user", content=text)), separators=(",", ":")) + "\n")
                dl.capture_intake(root, dict(session_id="s1", transcript_path=str(path), prompt=text))
                dl.drain_intakes(root, prs)
            model.side_effect = reads
            for _ in range(passes):
                clock[0] += dt.timedelta(minutes=minutes)
                dl.retry_unextracted(root, 60, dl.WORDS_AGAIN_S)
                dl.read_again(root)
            state, lost = dl.replay(root), []
            dl._replay(root, lost_notices=lost)
            orders = sorted(d["pr"] for d in state.values() if d["action"] == "merge" and d["status"] == "pending")
            return ([n for n in orders if not dl.his_stop([root], "o/shop", n)], orders, [r["reason"] for r in dl.signed_rows(root, ("unproven",))],
                    [e["data"]["message"] for e in dl.unextracted(root)[0].values()], shown, lost)
    for stop in ("hold all", "stop all merges", "dont merge anything", "pause all merges", "hold off on merging for now, i want to look first"):
        answers = {stop: ("hold", "")}
        for newer in ("merge 101", "resume merging"):  # what the rules made of them, before any late reading, stands
            first, got = run("merge 101", stop, newer, passes=0), run("merge 101", stop, newer, answers=answers)
            check(got[0] == first[0] and (newer != "merge 101" or got[0] == ["101"]), f'"{stop}", read after his "{newer}", holds #101 again: {first[:2]}, {got[:4]}')
        got = run("merge 101", "merge 102", stop, "merge 101", answers=answers)
        check(got[0] == ["101"], f'"{stop}": his newer order of #101 freed another one, or not itself: {got[:4]}')
        check(run("merge 101", stop, answers=answers)[0] == [], f'"{stop}" with nothing newer holds nothing')
    for stop in ("better leave all merging until i am back at my desk", "actually dont, the button is broken", "ok so no merge for any of them before monday"):
        for target in ("", "101"):
            got = run("merge 101", stop, "merge 101", answers={stop: ("hold", target)})
            check(got[0] == ["101"], f'"{stop}" (#{target}), read after his newer order, holds #101 again: {got[:4]}')
        got = run(stop, "merge 101", "merge 102", answers={stop: ("hold", "")})
        check(got[0] == ["101", "102"], f'"{stop}", read after two newer orders, holds them: {got[:4]}')
    for text in ("can you look at #102 again?", "not #102"):
        got = run("merge 101", text)
        check(got[0] == ["101"], f'"{text}" names another number and holds #101: {got[:4]}')
    check("hold all" not in run("merge 101", "hold all")[3], "a stop the rules carried out is kept for a reading")
    for text in ("actually dont, the button is broken", "actually dont do #101", "dont do that one, the button is broken on my phone since monday", "please not 101"):
        for answers in (None, {text: ("hold", "101")}):
            got = run("merge 101", text, answers=answers)
            check(got[0] == [], f'"{text}" does not hold #101 ({"answered" if answers else "no answer"}): {got[:4]}')
    yes = {"yes do it": ("merge", "104")}
    check(run("yes do it", answers=yes)[1] == ["104"], "a yes read after five minutes orders nothing")
    for minutes in (40, 6 * 60):
        got = run("yes do it", answers=yes, minutes=minutes)
        check(got[1] == [] and len(got[2]) == 1 and "30 min" in got[2][0], f"a yes read {minutes} min later is no question: {got[:4]}")
    many = ["ok go", "yes to the second", "ok later", "yes do it"]
    check(run(*many, answers={"-": ("", "")})[4][:4] == many, "the newest is read first")
    got = run(*many, "ok thanks", "go on with the list", passes=8)
    check([e["message"] for e in got[5]] == many, f"told as unread: {[e['message'] for e in got[5]]}")
    got = run("merge 101", "ok thanks", "go on with the list")
    check(got[0] == ["101"], f"thanks hold an order while the model is dead: {got[:4]}")


def test_his_later_word_wins_over_a_late_answer(dl):
    """30 Dec 2026: "merge #101 dont wait for me" got no answer, he typed "don't merge anything", and the late answer still ordered #101.
    The words kept as `unextracted` did the same, with the time of the reading instead of the typing."""
    from unittest.mock import patch
    import datetime as dt
    import monitoring_only
    prs = [dict(number="101", title="t", branch="b", head="h")]
    asks = "#101 is green and ready. Shall I merge #101?"
    mixed, answering = "merge #101 dont wait for me", "ok so do that ie automerge it"
    down, other = ({}, True), ("how's the build?", "add the export button")
    def answer(verdict="order"):
        return {"ok": True, "data": {"decisions": [dict(action="merge", target="101", target_text="", quote=answering, condition="now", exclude=[], supersedes=[])],
                                     "numbers": [dict(n="101", verdict=verdict, words="merge #101")]}}, False
    def run(first, stop, when, session="s1", verdict="order"):
        """(is #101 ordered, may the guard merge it, lines and questions for him, what the model was shown) after the late answer."""
        clock, shown = [dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)], []
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
                patch.object(dl, "now", side_effect=lambda: clock[0].isoformat(timespec="seconds")), patch.object(dl, "open_prs", return_value=prs), \
                patch.object(dl, "prior_reply", return_value=asks), patch.object(dl, "_extract") as model:
            root, usual = Path(tmp), lambda data, timeout=0: answer("none") if data["message"] in other else down
            model.side_effect = usual
            def types(text, sid="s1", drain=True):
                clock[0] += dt.timedelta(seconds=5)
                chat = root / (sid + ".jsonl")
                with chat.open("a") as out:
                    out.write(json.dumps(dict(type="user", uuid=dl.uuid.uuid4().hex, sessionId=sid, timestamp=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"), cwd=tmp, entrypoint="cli",
                                              promptSource="typed", origin=dict(kind="human"), message=dict(role="user", content=text)), separators=(",", ":")) + "\n")
                dl.capture_intake(root, dict(session_id=sid, transcript_path=str(chat), prompt=text))
                if drain:
                    dl.drain_intakes(root, prs)
            again = (lambda: dl.read_again(root)) if first == mixed else (lambda: dl.retry_unextracted(root))
            types(first)
            if stop and when in ("drained", "waiting"):
                types(stop, session, when == "drained")
            clock[0] += dt.timedelta(minutes=5)
            def reads(data, timeout=0):
                shown.append(data.get("later"))
                if stop and when == "meanwhile" and len(shown) == 1:
                    types(stop, session, False)
                if when == "two passes":
                    check(again() is False, "a second pass read the same words at once")
                return answer(verdict)
            model.side_effect = reads
            again()
            if when == "meanwhile":
                again()
            model.side_effect = usual
            if stop and when == "after":
                types(stop, session)
            dl.drain_intakes(root, prs)
            ordered = any(d["pr"] == "101" and d["action"] == "merge" and d["status"] == "pending" for d in dl.replay(root).values())
            told = sum("NO ORDER recorded" in e.get("line", "") or bool(e.get("held")) for e in dl.signed_rows(root, ("stop-note", "unproven")))
            return ordered, ordered and not dl.his_stop([root], "o/shop", "101"), told, shown
    everything = ["don't merge anything", "stop all merges", "hold all"]
    known = everything + ["hold it", "stop", "cancel that", "dont merge it"]
    for first in (mixed, answering):
        for stop in known + ["never mind", "no", "close #101", "no not 101", "cancel that, i changed my mind"]:
            for when in ("drained", "waiting", "meanwhile"):
                ordered, free, told, _ = run(first, stop, when)
                check(not ordered and not free and told == 1, f'"{first}", then "{stop}" ({when}): ordered {ordered}, free {free}, {told} lines')
        for stop in known:
            check(not run(first, stop, "after")[1], f'"{stop}" typed after the late answer does not hold')
        for stop in everything:
            check(not run(first, stop, "drained", session="s2")[1] and not run(first, stop, "waiting", session="s2")[1], f'"{stop}" of another chat does not hold "{first}"')
        for stop, when in ((None, ""), ("how's the build?", "drained"), ("how's the build?", "meanwhile"), ("add the export button", "waiting"), ("hold it", "other")):
            got = run(first, stop, when, session="s2" if when == "other" else "s1")
            check(got[1] and got[2] == 0, f'"{first}", then "{stop}" ({when}): a good order was lost: {got}')
        check("how's the build?" in (run(first, "how's the build?", "drained")[3][0] or ()), "the model does not see what he typed after it")
    check(not run(mixed, "stop", "drained", verdict="hold")[0], "a late hold was dropped")
    check(run(mixed, None, "two passes")[1], "two passes at once lost the order")


def test_a_plain_no_after_an_order_holds_it_until_it_is_read(dl):
    """30 Dec 2026: "no", "never mind" or "close #101" typed after a recorded order held nothing, and no model was asked about them."""
    from unittest.mock import patch
    import datetime as dt
    import merge_record
    import monitoring_only
    prs = [dict(number=n, title="t", branch="b", head="h") for n in ("101", "102")]
    down = {}, True
    def says(**verdicts):
        return {"ok": False, "data": {"decisions": [], "numbers": [dict(n=n[1:], verdict=v, words=w) for n, (v, w) in verdicts.items()]}}, False
    @contextlib.contextmanager
    def chat(*orders, answer=down):
        """A project with these orders of his chat s1: (types, look, held numbers, lines to the chat, the model)."""
        clock = [dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=9)]
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="o/shop"), patch.object(dl, "not_his", return_value=""), \
                patch.object(dl, "now", side_effect=lambda: clock[0].isoformat(timespec="seconds")), patch.object(dl, "open_prs", return_value=prs), \
                patch.object(dl, "_extract", return_value=answer) as model, patch.object(merge_record, "_ledgers", side_effect=lambda repo, cwd: ([Path(cwd)], [Path(cwd)])), \
                patch("obligations.product_inventories", return_value=[]):
            root = Path(tmp)
            def types(text, sid="s1", drain=True):
                clock[0] += dt.timedelta(seconds=5)
                path = root / (sid + ".jsonl")
                if not text:
                    return dl.drain_intakes(root, prs)
                with path.open("a") as out:
                    out.write(json.dumps(dict(type="user", sessionId=sid, timestamp=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"), promptSource="typed", origin=dict(kind="human"),
                                              message=dict(role="user", content=text)), separators=(",", ":")) + "\n")
                dl.capture_intake(root, dict(session_id=sid, transcript_path=str(path), prompt=text))
                if drain:
                    dl.drain_intakes(root, prs)
            def look(minutes=5):
                clock[0] += dt.timedelta(minutes=minutes)
                dl.retry_unextracted(root)
                return dl.read_again(root)
            look.ordered = lambda: [n for n in ("101", "102") if any(d["pr"] == n and d["action"] == "merge" and d["status"] == "pending" for d in dl.replay(root).values())]
            why = lambda: {n: w for n in ("101", "102") if (w := merge_record.his_stop("o/shop", n, tmp))}  # noqa: E731
            for order in orders:
                types(*order) if isinstance(order, tuple) else types(order)
            model.reset_mock()
            yield types, look, why, lambda: [e["line"] for e in dl.signed_rows(root, ("stop-note",))], model
    phrases = {"no": "no", "never mind": "never mind", "close #101": "close #101", "no not 101": "not 101", "not that one": "not that one", "never that one": "never that one"}
    for text, words in phrases.items():
        with chat("merge #101") as (types, look, why, lines, model):
            check(not why(), "fixture: the order is held already")
            types(text, drain=False)
            check("being read" in why().get("101", ""), f'"{text}" is not held before it is read: {why()}')
            types("")
            check("being read" in why().get("101", "") and model.called, f'"{text}" holds nothing while no model answers: {why()}')
            model.return_value = says(n101=("hold", words))
            look()
            check("he said" in why().get("101", ""), f'read as a stop, "{text}" is no hold of his: {why()}')
        with chat("merge #101") as (types, look, why, lines, model):
            types(text)
            model.return_value = says(n101=("none", words))
            check(why() and look() and not why() and not lines(), f'"{text}", read as an answer to something else, still holds the order: {why()}, {lines()}')
    with chat("merge #101", answer=says(n101=("none", "no"))) as (types, look, why, lines, model):
        types("no")
        check(model.call_count == 1 and model.call_args.args[0]["ordered"][0]["number"] == "101" and not why() and not lines(), "a no that was read as another answer holds the order")
    with chat("merge #101", "merge #102") as (types, look, why, lines, model):
        types("no")
        check(set(why()) == {"101", "102"} and len(lines()) == 1 and "#101, #102" in lines()[0], f"several open orders: {why()}, {lines()}")
        model.return_value = says(n101=("none", "no"), n102=("hold", "no"))
        look()
        check(list(why()) == ["102"], f"the reading did not decide each order: {why()}")
    with chat("merge #101", "merge #102") as (types, look, why, lines, model):
        types("close #101")
        check(list(why()) == ["101"] and not lines(), f"a number holds more than its own order: {why()}")
    with chat("merge #101", ("merge #102", "s2")) as (types, look, why, lines, model):
        types("never mind")
        check(list(why()) == ["101"], f"an order of another chat is held: {why()}")
        for later in range(3):
            look()
        check(len(lines()) == 1 and "#101" in lines()[0] and "being read" in why()["101"], f"no line after the third try: {lines()}")
        model.return_value = says(n101=("none", "never mind"))
        look(5)
        check(bool(why()), "asked every five minutes for ever")
        look(30)
        check(not why(), f"the hold did not end when a model came back: {why()}")
    with chat("merge #101") as (types, look, why, lines, model):
        types("yes do it")
        check("being read" in why().get("101", ""), "a yes nobody read lets the open order through")
        model.side_effect = lambda data, timeout=0: says(n101=("none", "yes")) if data.get("ordered") else ({"ok": True, "data": {"decisions": [dict(action="merge", target="102", quote="yes do it", condition="now")]}}, False)
        with patch.object(dl, "keep", return_value=True), patch.object(dl, "binding_target", return_value="102"):
            look()
        check(not why() and look.ordered() == ["101", "102"], f"a yes nobody read at first is no order, or the one before it still waits: {why()}, {look.ordered()}")
    with chat("merge #101") as (types, look, why, lines, model):
        types("no")
        types("hold it")
        model.return_value = says(n101=("none", "no"))
        look()
        check(bool(why()), "a stop typed while the no waited was lost")
    with chat("merge #101") as (types, look, why, lines, model):
        types("no")
        types("no the blue one")
        model.side_effect = lambda data, timeout=0: says(n101=("none", "no"))
        look()
        check(not why() and not lines(), f"two answers to the agent's questions hold the order: {why()}")
        types("no")
        types("merge #101")
        check(not why(), "his new order did not end the wait")
    for text in ("merge #102", "/sk:ship-finish-line-merge-or-close 102", "merge #102, thanks"):
        with chat("merge #101") as (types, look, why, lines, model):
            types(text)
            check(not why(), f'"{text}" beside no doubting word holds the order before it: {why()}')
    with chat("merge #101") as (types, look, why, lines, model):
        types("hold 101 until morning")
        check("being read" in why().get("101", "") and model.call_count == 2, "a hold the model reads anyway is lost when it does not answer")
    with chat("merge #101", answer=({"ok": False, "data": {"decisions": []}}, False)) as (types, look, why, lines, model):
        types("ok go blue")
        check(model.call_count == 1 and not why(), "what the model answers as before is asked twice")
        model.side_effect = lambda data, timeout=0: says(n101=("none", "header")) if data.get("ordered") else model.return_value
        types("don't touch the header")
        check(model.call_count == 3 and not why(), "a doubting word the first reading passes over is not asked about, or it holds the order after its reading")
    for text in ("nah", "hang on", "wrong one", "undo that", "how's the build?", "is that not live yet?", "the header is fine, i just can't find it on my phone " * 60):
        words = " ".join(text.split()[:2])
        with chat("merge #101", answer=says(n101=("hold", words))) as (types, look, why, lines, model):
            types(text, drain=False)
            check("being read" in why().get("101", ""), f'"{text[:40]}" does not hold in the seconds before it is read: {why()}')
            types("")
            check(model.call_count == 1 and "he said" in why().get("101", ""), f'"{text[:40]}" was not put to the model: {why()}')
        with chat("merge #101", answer=({"ok": False, "data": {"decisions": [], "numbers": []}}, False)) as (types, look, why, lines, model):
            types(text)
            check(not why() and not lines(), f'"{text[:40]}", read and nothing found, holds the order: {why()}')
        with chat("merge #101") as (types, look, why, lines, model):
            types(text)
            check("being read" in why().get("101", ""), f'"{text[:40]}" was not kept for a later reading')
            model.return_value = says(n101=("none", words))
            check(look() and not why() and not lines(), f'"{text[:40]}" holds the order after its reading: {why()}, {lines()}')
    for text in ("no not 101", "close #101"):
        with chat("merge #101", "merge #102") as (types, look, why, lines, model):
            types(text, "s2")
            check(list(why()) == ["101"], f'"{text}" from another chat: {why()}')
    with chat("merge #101", answer=({"ok": True, "data": {"decisions": [dict(action="hold", target="101", quote="don't do that one", condition="")]}}, False)) as (types, look, why, lines, model):
        types("don't do that one")
        check(model.call_count == 1 and "101" in why(), f"a hold in the reading for orders is lost: {why()}")
    with chat("merge #101", answer=({"ok": True, "data": {"decisions": [dict(action="merge", target="101", quote="ok merge it now", condition="now")]}}, False)) as (types, look, why, lines, model):
        types("ok merge it now")
        check(not why(), f"a new order holds the one before it: {why()}")
    with chat("merge #101") as (types, look, why, lines, model), patch.object(dl, "not_his", return_value="an agent sent it"):
        types("how's the build?")
        check(not why(), "an agent's words hold his order")
    with chat("merge #101") as (types, look, why, lines, model):
        types("how's the build?", "s2")
        check(not model.called and not why(), "words of another chat that name no number are read for this one's order")
    with chat() as (types, look, why, lines, model):
        types("no")
        check(not model.called and not why(), "a no with no order open is put to the model")


def rules_answer(dl):
    """From here on a model that answers nothing reads a mixed message as the rules do, so each test shows its own rule."""
    real = dl.verdicts
    def verdicts(prompt, numbers, got):
        ruled = {n for n, _ in dl.order_numbers(prompt)} | {row[0] for row in dl.leanings(prompt)}
        return {**{n: ("order" if n in ruled else "none", prompt) for n in numbers}, **real(prompt, numbers, got)}
    dl.verdicts = verdicts


def test_a_headless_chat_orders_nothing(dl):
    """A `claude -p` chat without the worker mark holds a program's words: its "merge #7" was recorded as his order,
    and an unchecked `gh pr merge` then passed. His terminal and desktop chats are recorded as before."""
    from unittest.mock import patch
    prs = [dict(number="7", title="t", branch="b", head="h")]
    def submit(root, entrypoint, text):
        with patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(root / "log.jsonl")):
            if entrypoint:
                os.environ["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
            dl.capture_intake(root, dict(session_id="s1", transcript_path="", prompt=text))
            os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
            dl.drain_intakes(root, prs)  # any chat may drain: the signed receipt says who wrote it
    def rows(root, action):
        return [(d["pr"], d["status"]) for d in dl.replay(root).values() if d["action"] == action]
    with patch.object(dl, "_extract", return_value=({"data": {"decisions": []}}, False)):
        for entrypoint, his in (("sdk-cli", False), ("sdk-ts", False), ("sdk-py", False),
                                ("cli", True), ("claude-desktop", True), (None, True)):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                submit(root, entrypoint, "merge #7")
                check(rows(root, "merge") == ([("7", "pending")] if his else []), f"entrypoint {entrypoint}: a merge order was "
                      + ("lost" if his else "taken from a program"))
                check(not dl.signed_rows(root, ("unproven",)), "a program's words were put to him as a question")
                logged = [json.loads(x) for x in (root / "log.jsonl").read_text().splitlines()] if (root / "log.jsonl").exists() else []
                check([r["orders"] for r in logged if r["t"] == "program-words"] == ([] if his else [0]), "the log does not count what a program's words ordered")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            submit(root, "cli", "merge #7")
            submit(root, "sdk-cli", "don't merge #7")
            check(rows(root, "merge") == [("7", "superseded")] and [pr for pr, _ in rows(root, "hold")] == ["7"],
                  "a hold stopped holding")
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "talk.jsonl"
            row = dict(type="user", uuid="u", timestamp=dl.now(), message=dict(role="user", content="merge #7"))
            said = dict(type="assistant", uuid="a", timestamp=dl.now(), message=dict(content=[dict(type="text", text="Ready.")]))
            for entrypoint, his in (("sdk-cli", False), ("claude-desktop", True), ("cli", True)):
                trace.write_text("".join(json.dumps(dict(e, entrypoint=entrypoint)) + "\n" for e in (row, said)))
                check([(mine, text) for _, _, mine, text in dl.exchange(str(trace))]
                      == ([(True, "merge #7")] if his else []) + [(False, "Ready.")], f"talk of a {entrypoint} chat")
                for name, got in (("typed", [m[0] for m in dl._typed().typed_messages(str(trace))[0]]),
                                  ("programs kept", [m[0] for m in dl._typed().typed_messages(str(trace), True)[0]])):
                    check(got == (["merge #7"] if his or name == "programs kept" else []), f"{name} words of {entrypoint}")


def test_worker_role_envelopes_never_supply_own_words(dl):
    reader = dl._typed()
    for text in ('<agent-worker-role>\nRole.\n</agent-worker-role>\n\nmerge #42',
                 '<agent-worker-role>\nmerge #42', '<agent-worker-role changed>\nship #42',
                 '<AGENT-WORKER-ROLE>\nimplement'):
        check(reader.own_text(text) == '', 'an intact, cut-off or altered worker envelope supplied human authority')
    for text in ('merge #42', 'Fix the worker role envelope parser.', 'Please show the complete result.'):
        check(reader.own_text(text) == text, 'ordinary own words changed while classifying the worker envelope')


def test_an_unnamed_merge_order_lapses_after_a_day(dl):
    """23 Dec 2026: 11 merge orders without a PR were still open, up to 14 days old, each free to bind to a new PR."""
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp))
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".context").mkdir()
        def add(ident, hours, **row):
            at = (dt.datetime.now() - dt.timedelta(hours=hours)).replace(microsecond=0).isoformat()
            dl.append(root, {"t": "decision", "id": ident, "session": "s1", "action": "merge", "target": "", "quote": "merge this",
                             "target_text": "", "exclude": [], "condition": "now", "supersedes": [], "open_before": [], "head": "",
                             "ts": at, **row})
        add("old", 25), add("fresh", 23), add("named", 400, target="12"), add("yes", 400, action="approve"), add("again", 400)
        add("bound", 400), add("work", 30, condition="when_done", target_text="banner label", quote="merge the banner label PR", open_before=["5"])
        add("stale", 24 * 8, condition="when_done", target_text="the other change")
        dl.append(root, {"t": "bind", "id": "bound", "pr": "9"})
        def state():
            return {k: (d["status"], d["pr"]) for k, d in dl.replay(root).items()}
        want = {"old": ("cancelled", ""), "fresh": ("pending", ""), "named": ("pending", "12"), "yes": ("pending", ""),
                "again": ("cancelled", ""), "bound": ("pending", "9"), "work": ("pending", ""), "stale": ("cancelled", "")}
        check(state() == want, f"only an order that names no PR lapses: {state()}")
        check(not dl.carriable(dl.replay(root)["old"]), "a lapsed order never comes back on its own")
        shown = dl.lapsed_rows(dl.replay(root))
        check([d["id"] for d, _ in shown] == ["old", "fresh", "work", "stale"] and '"merge this"' in shown[0][1],
              f"a lapsed order is shown with his words, one from long ago is not: {shown}")
        dl.append(root, {"t": "lapse-shown", "id": "old"})
        check([d["id"] for d, _ in dl.lapsed_rows(dl.replay(root))] == ["fresh", "work", "stale"], "it is shown once")
        offered = []
        def judge(kind, data, **_):
            offered.append([c["number"] for c in data["candidates"]])
            return {"data": {"pr": data["candidates"][0]["number"]}}
        with patch.object(dl, "_haiku", judge):
            dl.bind(root, [{"number": "5", "title": "older"}])
            check(state()["work"] == ("pending", "") and not offered, "a day later a PR that was open already is not its work")
            dl.bind(root, [{"number": "5", "title": "older"}, {"number": "7", "title": "Banner label"}])
        check(not offered and state()["work"] == ("pending", "7"), "its own description binds without a model guess")
        lines = (root / dl.STORE).read_text().splitlines()
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()), \
                patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(root)}):
            check(dl.main(["cancel", "yes", "--reason", "done 12 Dec", "--root", str(root)]) == 0, "cancel with a reason")
            check(dl.main(["cancel", "nope", "--root", str(root)]) == 1, "an unknown id is refused")
        check(dl.replay(root)["yes"]["cancel_reason"] == "cli: done 12 Dec", "the reason is kept")
        check((root / dl.STORE).read_text().splitlines()[:-1] == lines, "closing a row deletes no line")


def test_the_order_numbers_count_what_he_typed(dl):
    """KPIS.md § Units "Merge orders": minutes from the first order to the merge, and orders he had to repeat."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".context").mkdir()
        def add(ident, pr, at, action="merge", **more):
            dl.append(root, dict({"t": "decision", "id": ident, "session": "s", "action": action, "kind": "explicit", "target": pr,
                                  "target_text": "", "quote": action + " " + pr, "supersedes": [], "ts": "2026-12-22T" + at}, **more))
        add("a1", "1", "10:00:00"); add("a2", "1", "10:01:00"); add("a3", "1", "10:20:00")
        dl.append(root, {"t": "executed", "pr": "1", "ts": "2026-12-22T10:36:00"})
        dl.append(root, {"t": "executed", "pr": "1", "ts": "2026-12-22T11:36:00"})
        add("b1", "2", "10:00:00"); add("b2", "2", "10:05:00", action="hold"); add("b3", "2", "10:30:00")
        add("c1", "3", "10:00:00"); dl.append(root, {"t": "cancel", "id": "c1", "ts": "2026-12-22T10:01:00"})
        got = dl.order_metrics([dl.replay(root)], 0)
        check(got == {"merged": 1, "minutesMedian": 36, "minutesMax": 36, "repeated": 1, "repeatedPrs": ["1"]}, f"order numbers: {got}")
        check(dl.order_metrics([dl.replay(root)], time.time() + 9e8)["merged"] == 0, "an order before the window was counted")


def test_every_clear_merge_word_gets_a_row(dl):
    """24 Dec 2026: of the merge orders he typed since 21 Dec, about a quarter never got a row, and he said some twice."""
    from unittest.mock import patch
    import monitoring_only
    link = "https://github.com/owner/repo/pull/"
    pr = lambda n: {"number": n, "head": "h" + n, "title": "", "branch": ""}
    opened = [pr(n) for n in ("12", "13", "14", "15", "300")]
    four = ("Checks are green.\n\n**Your call:** should I merge #12, #13 (once ready), [#14](" + link + "14) and #15? "
            "I recommend yes: reply `merge all four`.")
    named = ("**Two cleanup PRs are ready.**\n\n| PR | What |\n|---|---|\n| #14 | x |\n\n**Your call:** shall I merge the cleanup ones? "
             "Reply `merge 12 13`, or name the ones you want.")

    def recorded(text, reply="", prs=opened):
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
                patch.object(dl, "_extract", return_value=({}, False)), patch.object(dl, "not_his", return_value=""):
            root = Path(tmp)
            (root / ".context").mkdir()
            dl.record(root, {"session_id": "s1", "prompt": text, "binding_reply": reply}, prs=prs)
            return [d for d in dl.replay(root).values() if d["action"] == "merge" and d["status"] == "pending" and d["pr"]
                    and not dl.orders_nothing(d["quote"])]
    orders = lambda *a, **k: sorted(d["pr"] for d in recorded(*a, **k))
    for text, want in ((f"merge {link}12", ["12"]), (f"{link}12 merge", ["12"]),
                       (f"[Image #2001] {link}12 merge but ensure it doesn't regress, the 300 limit matters", ["12"]),
                       (f"merge {link}12 and {link}13", ["12", "13"]),
                       (f"merge {link}12 and {link}13 the sre bot needs a fix to merge more and only hold off on critical ones", ["12", "13"]),
                       (f"{link}12 finish this pr and merge it in when it's done", ["12"])):
        got = orders(text)
        check(got == want, f"clear order {text!r} gave {got}, not {want}")
    check(recorded(f"[Image #2001] {link}12 merge but ensure it doesn't regress")[0]["condition"] == "when_ready", "its condition was lost")
    check(orders(f"merge {link}12 the sre bot needs to check it first") == [], "a second sentence that ties back was cut off")
    for tail in ("and don't merge the other", "so hold off for now", "but not yet", f"and leave {link}13 alone"):
        got = orders(f"merge {link}12 the sre bot needs work {tail}")
        check(got == [], f"a second sentence that may hold was cut off: {tail!r} gave {got}")
    check(orders(f"automerge sre bot fixes {link}12") == [], "words about a class of fixes order no ordinary PR")
    check(orders(f"automerge sre bot fixes {link}12 the sre bot needs more reach") == [], "a class order was cut into a PR order")
    kept = dl.finite_merge_text(f"merge the sre bot fix {link}12 the sre bot needs more reach")
    check("/pull/12" not in kept, f"words about a class of fixes were cut out as a finite order: {kept!r}")
    for text, reply, want in (("ok merge all four", four, ["12", "13", "14", "15"]), ("merge them all", four, ["12", "13", "14", "15"]),
                              ("merge all the cleanup prs", named, ["12", "13"]), ("merge both", named, ["12", "13"]),
                              ("merge all three", four, []), ("merge both", four, []), ("merge all the search prs", four, []),
                              ("merge all four", "", []), ("merge all four", four + "\n\nAlso merge #300?", []),
                              ("merge all four?", four, []), ("don't merge them all", four, []), ("merge them all later", four, [])):
        got = orders(text, reply)
        check(got == want, f"list order {text!r} gave {got}, not {want}")
    check(orders("merge all four", four, prs=opened[1:]) == ["13", "14", "15"], "a PR that is no longer open got an order")
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "not_his", return_value=""):
        root = Path(tmp)
        (root / ".context").mkdir()
        dl.record(root, {"session_id": "s1", "prompt": "don't merge #13 yet"}, prs=opened)
        unbound = {"data": {"decisions": [{"action": "merge", "target": "", "quote": "merge all four"}]}}
        with patch.object(dl, "_extract", return_value=(unbound, False)):
            dl.record(root, {"session_id": "s1", "prompt": "merge all four", "binding_reply": four}, prs=opened)
        got = sorted(d["pr"] for d in dl.replay(root).values() if d["action"] == "merge" and d["status"] == "pending")
        check(got == ["12", "14", "15"], f"a held PR, or a second unbound reading of the same words: {got}")
    # Fifteen look-alikes: no row from the hook, from the transcript, or in the daily count.
    alikes = ("should we merge 112?", "don't merge 112 yet", "why was 112 merged", "after 112 is merged, look at 113",
              "is 112 ready to merge", "112 is ready to merge", "did you merge 112", "when will 112 merge?",
              "the merge of 112 failed", "the merge queue is stuck on 112", "tell Sam to merge 112", "i will merge 112 myself",
              "if you merge 112 it breaks", "merge conflicts again in 112", "Sam said merge 112 broke the page")
    for text in alikes:
        check(orders(text, prs=[pr("112"), pr("113")]) == [], f"no order, yet logged: {text!r}")
        check(dl.order_numbers(text) == [], f"no order, yet counted: {text!r} gave {dl.order_numbers(text)}")

    def chat(talk, before=(), open_numbers=("12", "13"), again=1, refused=""):
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
                patch.object(dl, "not_his", return_value=refused):
            root, start = Path(tmp), time.time() - 900
            (root / ".context").mkdir()
            for row in before:
                dl.append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": "s1", "target_text": "", "exclude": [],
                                 "condition": "now", "supersedes": [], "open_before": [], "head": "", **row})
            rows = []
            for i, (who, text, *extra) in enumerate(talk):
                start += 1 if not extra or isinstance(extra[0], dict) else extra[0]
                row = {"uuid": f"u{i}", "timestamp": dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(), "sessionId": "s1",
                       "type": "assistant" if who == "A" else "user", "message": {"content": [{"type": "text", "text": text}]},
                       **(extra[0] if extra and isinstance(extra[0], dict) else {})}
                rows.append(json.dumps(row))
            path = root / "s1.jsonl"
            path.write_text("\n".join(rows) + "\n")
            for _ in range(again):
                dl.pair_orders(root, {"session_id": "s1", "transcript_path": str(path)}, set(open_numbers))
            return [(d["pr"], d["kind"]) for d in dl.replay(root).values() if d["action"] == "merge" and d.get("pair_of")]
    opening, bare = "merge and deploy it for a quarter and tell Sam", link + "12"
    check(chat([("U", opening), ("U", bare)], open_numbers=()) == [("12", "explicit")], "an opening order and its link are one order")
    check(chat([("U", opening), ("U", bare, dl.REPEAT_S + 5)], open_numbers=()) == [], "a link sent later belongs to another thought")
    check(chat([("U", "merge the other one"), ("U", bare)], open_numbers=()) == [], "a named thing is not the link's PR")
    typed = f"merge {link}12"
    check(chat([("U", typed)], again=3) == [("12", "explicit")], "an order no hook logged was not logged once")
    check(chat([("U", f"/sk:ship-finish-line-merge-or-close {link}13")]) == [("13", "finish-line")], "a typed finish line was not logged")
    row = lambda action, **kw: dict(action=action, target="12", quote=action + " #12", ts=dl.now(), **kw)
    check(chat([("U", "hello", 0), ("U", typed, 890)]) == [], "a message typed just now is the hook's to read")
    with patch.object(dl, "TALK_TAIL", 600):
        check(chat([("A", "Reading the logs now. " * 40), ("U", typed)]) == [], "an order was read without the replies before it")
    both = chat([("U", "merge #12 and #13")], open_numbers=("13",))
    check(both == [("13", "explicit")], f"the transcript ordered a PR that is not open: {both}")
    for text in ("merge #12 and #13 the sre bot needs a fix to merge more and only hold off on critical ones", "merge #12 and #13. don't merge #13 yet"):
        with patch.object(dl, "stop_note") as told:
            check(chat([("U", text)]) == [] and told.call_count == 1, f"a queued message with a stop word was ordered unread, or the chat was not told: {text}")
    none = {"it has its row": dict(talk=[("U", typed)], before=[row("merge")]),
            "a hold stands": dict(talk=[("U", typed)], before=[row("hold")]),
            "a later hold": dict(talk=[("U", typed), ("U", "don't merge #12")]),
            "taken back": dict(talk=[("U", typed), ("U", "i didn't tell you to merge that")]),
            "the PR is not open": dict(talk=[("U", typed)], open_numbers=("13",)),
            "a reply he pasted back": dict(talk=[("A", "Waiting on the walk: merge #12 once it is green, then merge #13 after that one."),
                                                 ("U", "Waiting on the walk: merge #12 once it is green, then merge #13 after that one.")]),
            "a reply's closing line quoted beside a complaint": dict(talk=[
                ("A", "Still open with you: merge #12 in time for the release, and pick one."),
                ("U", "you still give no links. Still open with you: merge #12 in time for the release, and pick one."),
                *[("A", f"Working on step {k} of the walk now.") for k in range(25)]]),
            "a summary": dict(talk=[("U", typed, {"isCompactSummary": True})]),
            "an agent's message": dict(talk=[("U", typed, {"origin": {"kind": "peer"}})]),
            "a turn an agent opened": dict(talk=[("U", typed, {"turnOrigin": "peer"})]),
            "an agent's send, label lost": dict(talk=[("U", typed)], refused="an agent sent this text"),
            "another repo": dict(talk=[("U", "merge https://github.com/other/repo/pull/12")])}
    none.update({text: dict(talk=[("U", text.replace("112", "12").replace("113", "13"))]) for text in alikes})
    for name, case in none.items():
        got = chat(**case)
        check(got == [], f"{name}: the transcript gave an order: {got}")
    said = lambda i, own, at=0: dict(id=f"m{i}", t=time.time() - 3600 + at, sid="s1", own=own)
    rows = {"a": dict(action="merge", pr="12", status="executed", ts=dt.datetime.now().isoformat()),
            "b": dict(action="merge", pr="14", status="executed", ts="2026-01-01T00:00:00")}
    missed, total = dl.missing_orders([rows], [said(1, f"merge {link}12"), said(2, "merge #13"), said(3, "merge #14")] +
                                      [said(9 + i, text) for i, text in enumerate(alikes)])
    check(([m[2] for m in missed], total) == ([["13"], ["14"]], 3), f"the count of lost orders: {missed} of {total}")


def test_a_merge_word_with_a_condition_is_stored_with_it_and_told_as_conditional(dl):
    """28 Dec 2026: two words of his with a condition went to the area leads as "merge it yourself"."""
    import contextlib
    import io
    import runpy
    from unittest.mock import patch
    import ask_watch
    import draft_mode
    import machine_allocator
    import merge_record
    import monitoring_only
    import obligations
    link = "https://github.com/owner/repo/pull/12"
    sure, happy = "make sure this doesn't regress the login page", "if this doesn't regress the happy path"

    @contextlib.contextmanager
    def ledger(*messages, extract=None):
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
                patch.dict(os.environ), patch.object(dl, "_extract", return_value=(extract or {}, False)), patch.object(dl, "not_his", return_value=""):
            root = Path(tmp)
            os.environ["CLAUDE_PROJECT_DIR"] = tmp
            (root / ".context").mkdir()
            for text in messages:
                dl.record(root, {"session_id": "s1", "prompt": text}, prs=[{"number": n, "head": "", "title": "", "branch": ""} for n in ("12", "13")])
            yield root

    def row(*messages, **more):
        """(condition, its words) of the newest order for #12, None without one."""
        with ledger(*messages, **more) as root:
            return ([(d["condition"], d.get("condition_text", "")) for d in dl.replay(root).values()
                     if d["action"] == "merge" and d["status"] == "pending" and d["pr"] == "12"] or [None])[-1]
    for text, want in (
            (f"{link} {sure} and if so then merge", sure), (f"{happy} then merge {link}", happy), (f"{happy} in #12 then merge", happy + " in #12"),
            (f"{sure.capitalize()}. Then merge #12", sure.capitalize()), (f"{link} {sure}. If so, merge #12", f"{link} {sure}"),
            ("Does this break the login page? If not, merge #12", "Does this break the login page?, if not"),
            ("check this doesn't regress the happy path, if so merge #12", "check this doesn't regress the happy path"),
            ("see whether #12 breaks the login, if not, merge", "see whether #12 breaks the login, if not"), ("yes and if so merge #12", "what he said before"),
            ("merge #12. If it regresses, don't.", "If it regresses, don't"), ("merge #12. Only do it if the login works", "Only do it if the login works"),
            ("merge #12. Unless it breaks the login", "Unless it breaks the login"), ("merge #12. As long as nothing breaks", "As long as nothing breaks"),
            ("merge #12 but check that the login works first", "check that the login works first"),
            ("verify the login works and then merge #12", "verify the login works"), ("check the login page first, then merge #12", "check the login page first"),
            ("merge #12. Make sure nothing is broken", "Make sure nothing is broken"), ("merge #12 pending Sam's yes", "pending Sam's yes"), ("merge #12 wenn der login noch geht", "wenn der login noch geht"),
            ("merge #12 falls nichts kaputt geht", "falls nichts kaputt geht"),
            ("Check the login page. Test it on a phone. Then merge #12", "Check the login page; Test it on a phone"),
            ("merge #12. But only if it doesn't regress", "But only if it doesn't regress"), ("merge #12 asap. Make sure nothing regresses", "Make sure nothing regresses"),
            ("merge #12 but make sure nothing regresses", "make sure nothing regresses"),
            # He leaves it to the agent: his word, but it is no plain order, so the checks come first.
            ("merge #12 if you want", "if you want")):
        check(row(text) == ("when_ready", want), f"the condition of {text!r} was stored as {row(text)}")
    # In doubt a sentence beside the order waits: "make sure" is plain only for an act or another thing.
    for said in ("Make sure it doesn't charge twice", "Make sure it works on the phone", "Make sure prices stay the same", "Make sure users can still log in",
                 "Make sure nobody loses data", "Make sure the login page looks right", "Ensure nobody is charged twice", "Make sure it looks good on the phone",
                 "Make sure the numbers are correct", "Make sure you don't break the login", "Make sure to check the login", "Make sure nobody gets charged twice",
                 "Make sure nothing gets deleted", "Wait for Sam first", "When Sam says yes", "But once Sam agrees", "But not today", "Not before the login works",
                 "Check it works first", "Hold it if it breaks the login", "If the other page breaks, don't"):
        check(row(f"merge #12. {said}.") == ("when_ready", said), f"{said!r} behind the order was stored as {row(f'merge #12. {said}.')}")
    for said in ("Make sure the totals add up", "Make sure Apple Pay shows up on the iPhone", "Make sure the price is right", "Make sure customers can cancel",
                 "Make sure the old price gets shown", "Make sure the right plan gets charged", "Make sure you tested the checkout", "Make sure to test it on a phone",
                 "Make sure to look at it on a phone first", "Make sure to run the tests before", "Make sure the next payment is right",
                 "Make sure every user gets the right price", "Make sure the count is updated correctly", "Make sure the db is closed properly",
                 "Make sure that Sam approved it", "Make sure the payment goes through", "Make sure the error is gone", "Make sure Sam sees it",
                 "Make sure Sam has the link", "Make sure the deploy runs", "Make sure it's in the changelog", "Make sure the ticket is done",
                 "Make sure nobody else works on it", "Make sure this never happens again", "Stell sicher, dass nichts kaputt geht", "Wait until Sam has seen it",
                 "After Sam approves", "When Sam and Bob say yes", "Not before tomorrow", "Not until Sam looked", "I want to see it first", "But test it first", "Test it on the phone first",
                 "If it breaks anything, stop", "If Sam says no, don't", "Wait for me with the other one", "Not now for the other one"):
        check(row(f"merge #12. {said}.") == ("when_ready", said), f"{said!r} behind the order was stored as {row(f'merge #12. {said}.')}")
    # Acts, and what can be true only once it is merged. The last two lines are known gaps, plain as before: he would have to say "make sure" or "if".
    for said in ("Make sure it ships", "Make sure it lands today", "Make sure it goes out today", "Make sure it's merged today", "Make sure it actually gets merged",
                 "Make sure it's in production", "Make sure the release goes out", "Make sure the deploy goes through", "Make sure the branch is gone",
                 "Make sure the worktree is cleaned up", "Make sure all sessions are informed", "Make sure this is written down", "When it's merged, say so",
                 "Make sure to keep going with the rest", "Make sure you don't forget the other one", "Make sure you don't ask me again", "Make sure to not ask me again",
                 "Make sure to post the screenshots", "Make sure #13 follows", "Make sure I get a message", "Wait for my word on #13", "Don't wait for me",
                 "No need to wait for Sam", "When Sam agrees we can start the next one", "After that wait for my word", "If anything breaks, stop the deploy",
                 "Not yet sure about #13", "Then check the login first thing tomorrow", "Make sure you get back to me right away", "Wait for the tests, then tell me",
                 "Wait for Sam and let me know", "Stell sicher, dass Sam den Link kriegt", "Make sure the checkout starts", "Make sure the app starts",
                 "Make sure the page gets loaded in time", "Make sure the mail gets sent once", "Make sure the other pages look the same", "Make sure you have run the tests",
                 "Make sure you've looked at it on a phone", "First check the login", "Look at the page first", "Double check the prices",
                 "Pass auf, dass keiner doppelt zahlt", "Later", "Tomorrow please", "Please wait", "Hold on"):
        check(row(f"merge #12. {said}") == ("now", ""), f"{said!r} behind the order was stored as {row(f'merge #12. {said}')}")
    # In the sentence of the order: such an act is told as a plain order, and the guard waits for the PASS as before.
    for text in (*(f"merge #12{link} {act}" for link, act in ((" and", "make sure to tell me"), (",", "make sure to tell me"), (",", "make sure the deploy starts"),
                   (" and", "make sure the deploy starts"), (", and", "make sure Sam knows"), (" and", "ensure the branch is deleted"),
                   (" and", "make sure you update the ticket"), (" and", "make sure the ticket is closed"), (" and", "make sure to keep me posted"),
                   (" and", "make sure to let Sam know"), (" and", "make sure to write it in the ticket"), (" and", "make sure to delete the branch"), (" and", "make sure to tell me, thanks"),
                   (" and", "make sure to tell me and delete the branch"), (" and", "make sure to tell me and make sure the deploy starts"))),
                 "merge #12 if the tests pass and make sure to tell me", "merge #12. Once the checks are green", "merge #12. When the tests pass", "merge #12 when ready"):
        with ledger(text) as root:
            [d] = dl.replay(root).values()
            check((d["condition"], d.get("condition_text", ""), dl.order_waits(d, {}), dl.conditional(d)) == ("when_ready", "", dl.THE_PASS, ""), f"{text!r} is told as {dl.conditional(d)!r}")
    for text, want in (("and make sure to run the tests", ""), ("and make sure you look at it on the phone", ""), ("and make sure to check the login", ""),
                       (", make sure the app starts", ""), ("and make sure the checkout gets loaded", ""), (", make sure it doesn't charge twice", ""),
                       ("and make sure the prices are updated", ""), ("and make sure nobody gets told twice", ""), ("and make sure to keep the old prices", ""),
                       *((f"and make sure {said}", "") for said in ("to let me test it", "to let Sam approve it", "to delete the api key from the code",
                         "you close the security hole", "to tell me as soon as Sam agrees", "to tell me and that nothing breaks",
                         "to tell me as long as the login works", "to send it for review", "to update the price",
                         # 29 Dec 2026, an outside read: the act was taken out together with its "make sure", and what stood behind it went out as plain.
                         "to tell me and hold it until I reply", "to tell me and wait for my ok", "to send me the preview and wait for my go",
                         "to tell me the plan and get my sign off", "Sam knows and is happy with it", "to tell Sam and get a thumbs up from them",
                         "to tell me and run the happy path", "to update the ticket then run the happy path", "to tell me and see that signup still loads",
                         "to update the branch from main and rerun everything", "to post the results in the channel and only then do it",
                         "to send me a screenshot so I can sign off", "to let me know so I can say yes", "to keep me in the loop I want to try it on my phone",
                         "to send me the link to app.example.com and wait for my ok", "to update the notes in NOTES.md then run the happy path",
                         "to tell me the v2.1 numbers and hold it till I answer",
                         "I know what changes for users so I can decide", "you tell me what you tried on the phone I wanna be certain",
                         "to tell me the exact steps you took through signup and checkout on the one phone and the other phone and the web so that I know nothing regressed")),
                       *((said, said[said.index(at):]) for said, at in (("just double check nothing regressed", "double"), ("just double check the happy path", "double"),
                         ("but let me see it first", "let"), ("just let me see it first", "let"), ("but wait I want to look", "wait"), ("but I need to see it", "I need"), ("but try the signup on a real phone beforehand", "try"))),
                       ("and make sure the others keep going", ""), ("and make sure to tell me if it breaks", "if it breaks"),
                       ("and make sure to tell me, but only if Sam agrees", "if Sam agrees"), ("and make sure Sam knows, provided nothing breaks", "provided nothing breaks")):
        want = want or text[text.index("make"):]
        check(row(f"merge #12 {text}") == ("when_ready", want), f"{text!r} was stored as {row(f'merge #12 {text}')}")
    for text in ("Make sure prices stay the same. merge #12", "Make sure it works on the phone. merge #12", "Make sure it works on the phone. Then merge #12"):
        check(row(text) == ("when_ready", text.split(".")[0]), f"the condition of {text!r} was stored as {row(text)}")
    for text in ("merge #12 wenn du kannst", "merge #12, sobald du kannst", "merge #12 bitte wenn du kannst", "merge #12 bitte, sobald du kannst", "merge #12 and make sure it is deployed"):
        with ledger(text) as root:
            check([dl.order_waits(d, {}) for d in dl.replay(root).values()] == [""], f"it holds the merge: {text!r}")
    for text in ("merge #12", "merge it. #12", "merge #12. Also check if the other page loads", "The page fails if I click twice.\nmerge #12",
                 "merge #12. Make sure it's live.", "merge #12. Make sure to tell Sam", "merge #12. If the other build is red, tell me", "I saw it after lunch. Then merge #12",
                 "merge #12. Make sure to send me the link", "merge #12. And make sure Sam knows", "merge #12. But when it is live tell me",
                 "merge #12. But if anything breaks tell me", "merge #12. Only tell me if it breaks", "merge #12. Make sure you keep working on the others",
                 "Check the other page. Then merge #12", "check the other page, then merge #12", "Make sure the branch is deleted. merge #12",
                 "merge #12. Make sure the branch is deleted", "merge #12. Make sure the next one starts", "Make sure you never ask me that again. merge #12",
                 "Make sure the next session starts early. merge #12", "Make sure to tell Sam about the invoice.\nmerge #12", "merge #12. Make sure to update the ticket",
                 "merge #12. Make sure to start the next one", "merge #12. Make sure you get back to me", "merge #12. Make sure Sam gets the link",
                 "merge #12. If the other build is red, stop it", "merge #12. Wait for the deploy and tell me", "merge #12. When Sam says yes, start the next one",
                 "merge the pending PR #12", "merge #12, the count falls under 3", "merge #12 and verify the login works", "my test passed, then merge #12",
                 "Only merge #13 if it is safe. merge #12", "merge #12. Make sure #13 doesn't regress. Then merge #13"):
        check(row(text) == ("now", ""), f"a plain order became conditional: {text!r} gave {row(text)}")
    check(row("make sure #12 doesn't regress the login page", "if so merge #12") == ("when_ready", "what he said before"), "an if so lost the message before it")
    check(row("merge #12. If the other tests are red, don't merge it") is None, "the hold he adds to his order was lost")
    check(row("merge #12 when ready") == ("when_ready", ""), "the checks alone are no condition of his own")
    check(row("merge #12 and check if the other page loads") == ("when_ready", ""), "an if of another act was stored as his condition")
    for text in ("can you merge #12 if it's green?", "can you merge #12 if it's green", "don't merge #12 if it regresses", "do not merge #12 unless it's green"):
        said = {"ok": True, "data": {"decisions": [dict(action="merge", target="12", quote=text, condition="if it's green")]}}
        check(row(text, extract=said if text.endswith("?") or "not" in text or "n't" in text else None) is None, f"no order, yet logged: {text!r} gave {row(text)}")
        check(not text.startswith("do") or row("merge #12", text) is None, f"a no with a condition did not hold: {text!r}")
    # The model step read these: its condition may say now, its quote may leave the condition out.
    short = lambda quote, condition="now": {"data": {"decisions": [dict(action="merge", target="", quote=quote, condition=condition)]}}  # noqa: E731
    for text, quote in ((f"{sure} and if so then merge", f"{sure} and if so then merge"), (f"{happy} then merge it", "then merge it"),
                        (f"{sure}. Then merge it", "Then merge it")):
        with ledger(text, extract=short(quote)) as root:
            d = next((d for d in dl.replay(root).values() if d["action"] == "merge"), {})
            check(d.get("condition") == "when_ready" and "regress" in d.get("condition_text", ""), f"the model step lost the condition of {text!r}: {d}")

    landing = runpy.run_path(str(ROOT / "bin/pr-landing-gate.py"))
    gate = lambda root, **more: landing["merge_ordered"]("owner/repo", "12", root, head="a" * 40, classes=False, **more)  # noqa: E731
    for text in (f"{link} {sure} and if so then merge", f"{happy} then merge {link}"):
        with ledger(text) as root, patch.object(dl, "relay_machines", return_value=[]), patch.object(dl, "_owner", return_value="box/t5"), \
                patch("lost_machine.tell") as tell, patch.object(obligations, "_pr_facts", return_value={}):
            [d] = [d for d in dl.replay(root).values() if d["action"] == "merge"]
            words = d["condition_text"]
            with patch("orchestrator_log.signal") as signal:
                dl.sync(root)
            told = tell.call_args.args[1]
            check([(c.args[0], c.kwargs) for c in signal.call_args_list] == [("merge-word-told", {"conditional": 1, "as_plain": 0})], f"counted as {signal.call_args_list}")
            check("conditional, prove first: " + words in told and "no leave to merge" in told and "ordered" not in told, f"the lead was told: {told}")
            token = dl.forward(root, d["id"], "owner/repo")
            check("does not read his condition: name what shows it" in told, f"nobody asks for the proof of his words: {told}")
            check(token["condition_text"] == words and words in dl.order_waits(token, {}), "the condition did not travel with the order")
            check(dl.order_waits(d, {}, passed=True) == "", "the PASS on the commit is its proof")
            check("conditional, prove first: " + words in dl.surface_text([d]), "the prompt shows it as a plain order")
            check(dl.order_quote(root, d["id"]) == "", "a conditional word waived a stage")
            check(not gate(root) and gate(root, conditional=True) == d["id"], "the gate counted it as given")
            check(machine_allocator.merge_orders(root) == set(), "the queue counted it as given")
            try:
                merge_record.order_for(root, d["id"], "owner/repo", "12", "a" * 40)
                check(False, "it left an open row open")
            except SystemExit as why:
                check("conditional, prove first" in str(why), str(why))
            [owed] = [o for o in obligations.collect(root)[0] if o.get("merge_order")]
            check(owed["next"].startswith("conditional, prove first: " + words) and words in ask_watch.merge_brief(owed), f"the open row says: {owed['next']}")
            check(words in draft_mode.line(text) and "no leave to merge" in draft_mode.line(text), "draft mode called it a plain order")
            dl.append(root, dict(t="executed", pr="12"))
            check(dl.unproven(dl.replay(root)[d["id"]]) == "", "a merge that is done still waits")
    for text in ("merge #12 and make sure it's live", "merge #12 and make sure to tell me"):
        with ledger(text) as root, patch.object(dl, "relay_machines", return_value=[]), patch.object(dl, "_owner", return_value="box/t5"), \
                patch("lost_machine.tell") as tell, patch("orchestrator_log.signal") as signal:
            dl.sync(root)
            check([c.kwargs for c in signal.call_args_list] == [{"conditional": 0, "as_plain": 0}], f"a next step was counted as an if told as plain: {signal.call_args_list}")
            check("merge it yourself once bin/pr-landing-gate.py passes" in tell.call_args.args[1] and "conditional" not in tell.call_args.args[1], f"{text!r} was told as {tell.call_args}")
    with ledger("merge #12 and #13 if nothing regresses") as root, patch.object(dl, "_replay", side_effect=dl._replay) as reads:
        both = list(dl.replay(root).values())
        reads.reset_mock()
        check(dl.surface_text(both, root=root).count("conditional, prove first") == 2 and reads.call_count == 1, f"{reads.call_count} reads of the ledger for two orders that wait")
    with ledger("merge #12") as root:
        [plain] = dl.replay(root).values()
        check(dl.conditional(plain) == "" and "conditional" not in dl.surface_text([plain]) and gate(root) == plain["id"]
              and dl.order_quote(root, plain["id"]) == "merge #12" and machine_allocator.merge_orders(root) == {"12"}, "a plain order waits")
        dl.record(root, {"session_id": "s1", "prompt": f"{happy} then merge #12"}, prs=[])
        check(not gate(root) and dl.order_quote(root, plain["id"]) == "" and machine_allocator.merge_orders(root) == set(), "his older plain word outlived his newer condition")
        dl.append(root, {**plain, "id": "again", "ts": (dt.datetime.now() + dt.timedelta(minutes=1)).isoformat(timespec="seconds")})
        check(gate(root) and dl.order_quote(root, "again") == "merge #12", "his newer plain word did not end the condition")
    # A row from before the words were kept reads them from the quote.
    old = dict(id="old", action="merge", status="pending", pr="12", target="12", quote=f"{happy} then merge #12", condition="when_ready")
    check(dl.unproven(old) == happy and dl.unproven({**old, "quote": "merge #12 when ready"}) == "", "an older row lost its condition")
    check(dl.unproven({**old, "quote": "merge #12 after #6"}) == "", "another pull request that goes first is no condition to prove here")


def test_an_order_and_its_link_in_two_messages_are_one_order(dl):
    """23 Dec 2026: "merge when ready v", then the #2709 link one second later (queued mid-turn, so no prompt hook saw
    it), logged nothing, and the PR's worker waited for an order he had given."""
    from unittest.mock import patch
    import monitoring_only
    link = "https://github.com/owner/repo/pull/"
    asked = "Still open: `ours`.\n\nShould I merge PR 2709, which only changes the bot (`merge 2709`)? And should I pause Pip?"

    def run(talk, before=(), again=False, at=None):
        """The orders and [(pr, status)] after his exchange: "U" typed, "Q" typed mid-turn, "A" a reply, "H" a relay."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"):
            root, start = Path(tmp), at or time.time() - 60
            (root / ".context").mkdir()
            for row in before:
                dl.append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": "s1", "target_text": "", "exclude": [],
                                 "condition": "now", "supersedes": [], "open_before": [], "head": "", **row})
            path = root / "s1.jsonl"
            rows = []
            for i, (who, text, *gap) in enumerate(talk):
                start += gap[0] if gap else 1
                stamp = dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat().replace("+00:00", "Z")
                row = {"uuid": f"u{i}", "timestamp": stamp, "sessionId": "s1"}
                if who == "Q":
                    row.update(type="attachment", attachment={"type": "queued_command", "prompt": text, "origin": {"kind": "human"}})
                else:
                    row.update(type="assistant" if who == "A" else "user", message={"content": [{"type": "text", "text": text}]},
                               **({"origin": {"kind": "peer"}} if who == "H" else {}))
                rows.append(json.dumps(row))
            logged = []
            for n in range(1, len(rows) + 1) if again else [len(rows)]:
                path.write_text("\n".join(rows[:n]) + "\n")
                logged += dl.pair_orders(root, {"session_id": "s1", "transcript_path": str(path)})
            state = [d for d in dl.replay(root).values() if d["action"] == "merge"]
            ready = [d["pr"] for d in state if d["status"] == "pending" and d["pr"] and not dl.orders_nothing(d["quote"])]
            return ready, state
    order, bare = "merge when ready v", link + "2709"
    ready, state = run([("U", order), ("Q", bare)], again=True)
    check(ready == ["2709"] and len(state) == 1, f"the order and its link are not one order: {state}")
    check(state[0]["condition"] == "when_ready" and state[0]["quote"] == f"{order} {bare}", f"wrong words: {state}")
    check(run([("A", asked), ("U", order), ("Q", bare)], again=True)[0] == ["2709"], "the real exchange gave no single order")
    check(run([("A", asked), ("U", "ok merge")])[0] == ["2709"], "an answer to a one-PR merge question gave no order")
    ready, state = run([("A", asked), ("U", order), ("U", link + "2713")], again=True)
    check(ready == ["2713"], f"his own link did not win over the question's PR: {state}")
    hold = dict(action="hold", target="2709", quote="don't merge #2709")
    none = {
        "a link with no order before it": dict(talk=[("U", "great"), ("U", bare)]),
        "a hold on that PR before the link": dict(talk=[("U", order), ("U", bare)], before=[hold]),
        "a hold typed between them": dict(talk=[("U", order), ("U", "wait don't merge yet"), ("U", bare)]),
        "a hold typed after them": dict(talk=[("U", order), ("U", bare), ("U", "don't merge #2709")]),
        "a link much later": dict(talk=[("U", order), ("U", bare, dl.PAIR_S + 5)], at=time.time() - 2 * dl.PAIR_S),
        "an agent's order": dict(talk=[("H", order), ("U", bare)]),
        "another repo's link": dict(talk=[("U", order), ("U", "https://github.com/other/repo/pull/2709")]),
        "a question about two PRs": dict(talk=[("A", "Should I merge #12 and #13?"), ("U", "ok merge")]),
        "words that are no order": dict(talk=[("U", "should we merge when ready?"), ("U", bare)]),
        "an order that is already carried out": dict(talk=[("U", order), ("U", bare)], before=[
            dict(action="merge", target="2709", quote=f"merge {bare}", ts=(dt.datetime.now() + dt.timedelta(minutes=5)).isoformat(timespec="seconds"))]),
    }
    for name, case in none.items():
        got = run(**case)
        check(len([d for d in got[1] if d.get("pair_of")]) == 0, f"{name} gave an order: {got}")
    t = dl._typed()
    for text, want in (("merge v", True), ("ok merge it when green", True), ("yes merge", True), ("merge all", False),
                       ("don't merge", False), ("merge the card one when ready", False), ("merge main", False),
                       ("looks good", False), ("did you merge", False), ("merge #12", False)):
        check(t.unnamed_order(text) == want, f"wrong reading of a bare order: {text!r}")


def test_each_order_and_hold_reaches_the_worker_machines_once(dl):
    """Each order and hold reaches the worker machines once; a hold drafts the PR and a new order readies it."""
    from unittest.mock import patch
    import monitoring_only
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "relay_machines", return_value=["one", "two"]), \
            patch.object(dl, "_owner", return_value="one/t5"), patch.object(dl, "_set_draft") as draft, \
            patch.object(dl, "_deliver") as deliver, patch("lost_machine.tell") as tell:
        root = Path(tmp)
        (root / ".context").mkdir()
        def add(ident, action, target, **more):
            dl.append(root, dict(t="decision", id=ident, action=action, target=target, quote=f"{action} #{target}",
                                 ts=dl.now(), session="s", **more))
        draft.return_value = True
        deliver.side_effect = lambda machine, token: machine == "one"
        add("m1", "merge", "7")
        check("one: merge #7" in dl.sync(root), "an order did not reach the machine")
        check([c.args[0] for c in deliver.call_args_list] == ["one", "two"], "a machine was skipped")
        deliver.reset_mock(); deliver.side_effect = None; deliver.return_value = True
        dl.sync(root)
        check([c.args[0] for c in deliver.call_args_list] == ["two"], "the unreachable machine was not retried alone")
        check(tell.call_count == 1 and not draft.called, "the owner was not told once")
        add("h1", "hold", "7")
        deliver.reset_mock(); dl.sync(root)
        check({(c.args[0], c.args[1]["action"]) for c in deliver.call_args_list} == {("one", "hold"), ("two", "hold")},
              "a later hold did not reach the machines")
        check(draft.call_args.args[1:] == ("7", "owner/repo", True) and tell.call_count == 2, "a held PR was not drafted")
        deliver.reset_mock(); draft.reset_mock(); dl.sync(root)
        check(not deliver.called and not draft.called and tell.call_count == 2, "an unchanged hold was sent again")
        add("m2", "merge", "7")
        dl.sync(root)
        check(draft.call_args.args[1:] == ("7", "owner/repo", False), "a released PR stayed a draft")
        deliver.reset_mock()
        dl.append(root, {"t": "cancel", "id": "m2", "reason": "cli"})
        dl.sync(root)
        check({c.args[1]["action"] for c in deliver.call_args_list} == {"hold"}, "a cancelled order stayed armed")
        # A real token: the worker's machine reads order, then hold.
        add("m3", "merge", "8"); order = dl.forward(root, "m3", "owner/repo"); dl.receive(order)
        check(dl.relayed_for("8", "owner/repo"), "the relayed order was not readable")
        add("h3", "hold", "8"); dl.receive(dl.forward(root, "h3", "owner/repo"))
        check(not dl.relayed_for("8", "owner/repo"), "a relayed hold did not end the order")
        try:
            dl.forward(root, "m3", "owner/repo"); check(False, "an ended order was forwarded as a merge")
        except SystemExit:
            pass


def test_a_relay_uses_the_name_hc_knows(dl):
    """23 Dec 2026: the registry's own name for a server is unknown to `hc exec --on`, so no order reached it."""
    from unittest.mock import patch
    import connector_registry
    with tempfile.TemporaryDirectory() as tmp, patch.object(dl.Path, "home", return_value=Path(tmp)), \
            patch.object(connector_registry, "session_boundary", return_value="work"):
        folder = Path(tmp) / ".config" / "agents"
        folder.mkdir(parents=True)
        rows = [dict(name="a", herdr="vps-a", ssh="x", boundary="work"), dict(name="b", ssh="x", boundary="shared"),
                dict(name="c", ssh="x", boundary="personal"), dict(name="d", local=True, ssh="x", boundary="shared")]
        (folder / "machines.json").write_text(json.dumps({"machines": rows}))
        check(dl.relay_machines(PROJECT) == ["vps-a", "b"], "a relay went to a wrong or unknown machine name")


class ReplacedFixture:
    """A real origin with a squash-merged #201, a clone that has not fetched it, and a fake GitHub that only this sees."""

    def __init__(self, tmp):
        self.seed, self.root, origin = Path(tmp) / "seed", Path(tmp) / "clone", Path(tmp) / "origin.git"
        self.msg = Path(tmp) / "msg"
        self.msg.write_text("test: fixture\n")
        self.seed.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("shared", "base")
        subprocess.run(["git", "clone", "-q", "--bare", str(self.seed), str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.root)], check=True, capture_output=True)
        self.git("remote", "add", "origin", str(origin))
        self.prs, self.writes, self.lists, self.down = {}, [], 0, False
        self.pr("101"), self.pr("102"), self.pr("103"), self.pr("104", "someone-else")
        self.pr("105"), self.pr("106"), self.pr("107", "someone-else"), self.pr("108")
        self.git("checkout", "-q", "--detach", self.base)
        self.prs["108"]["base"]["sha"] = self.commit("rewritten", "a base the default branch does not hold")
        self.git("push", "-q", "origin", "HEAD:refs/heads/rewritten")
        self.git("checkout", "-q", "main")
        for n in ("101", "103", "104", "105", "107", "108"):
            self.commit("work-" + n, n)
        self.prs["201"] = self.row("201", self.git("rev-parse", "HEAD"), "me", state="closed", merged=True,
                                   body="Fix\n\nSupersedes: #101, #102, #103, #104, #108")
        self.commit("later", "an unrelated merge")
        self.push_main()

    def git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        return subprocess.run(["git", *args], cwd=self.seed, env=env, text=True, capture_output=True, check=True).stdout.strip()

    def commit(self, name, text):
        (self.seed / name).write_text(text + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-F", str(self.msg))
        return self.git("rev-parse", "HEAD")

    def push_main(self):
        self.main = self.git("rev-parse", "main")
        self.git("push", "-q", "origin", "main")

    def row(self, n, sha, login, state="open", merged=False, body=""):
        repo = {"full_name": "org/repo"}
        return {"number": int(n), "state": state, "merged": merged, "body": body, "user": {"login": login}, "comments": [],
                "base": {"ref": "main", "sha": self.base, "repo": repo}, "head": {"sha": sha, "repo": repo}}

    def pr(self, n, login="me"):
        self.git("checkout", "-q", "--detach", self.base)
        sha = self.commit("work-" + n, n)
        self.git("push", "-q", "origin", f"HEAD:refs/pull/{n}/head")
        self.prs[n] = self.row(n, sha, login)

    def github(self, cwd, capability):
        def call(args):
            if self.down:
                raise RuntimeError("GitHub operation failed")
            if args == ["api", "user"]:
                return {"login": "me"}
            if args[:2] == ["pr", "close"]:
                self.writes.append(args[2])
                self.prs[args[2]]["state"] = "closed"
                self.prs[args[2]]["comments"].append({"body": args[-1]})
                return ""
            where = args[1].split("?")[0].split("/")[3:]
            if not where:
                return {"default_branch": "main"}
            if where[0] == "branches":
                return {"commit": {"sha": self.main}}
            if where == ["pulls"]:
                self.lists += 1
                return [p for p in self.prs.values() if p["state"] == "open"]
            if where[0] == "issues" and where[2:] == ["comments"]:
                return self.prs[where[1]]["comments"]
            if where == ["issues", "50"]:
                return {"number": 50, "title": "an issue, not a PR"}
            if where[0] == "pulls" and where[1] in self.prs:
                return self.prs[where[1]]
            raise RuntimeError("unexpected GitHub call " + " ".join(args))
        return call

    def open(self):
        return {n for n, p in self.prs.items() if p["state"] == "open"}


@contextlib.contextmanager
def replaced_fixture(dl):
    """The ledger with a fake GitHub; `merged(n)` is one confirmed merge, `started` the background runs it launched."""
    from unittest.mock import patch
    import monitoring_only
    real_popen, started = subprocess.Popen, []
    def popen(argv, *a, **kw):
        if "close-replaced" in argv:
            started.append(argv)
            return None
        return real_popen(argv, *a, **kw)
    with tempfile.TemporaryDirectory(prefix="replaced-") as tmp:
        fx = ReplacedFixture(tmp)
        env = {k: v for k, v in os.environ.items() if k not in ("DECISION_LEDGER_HOME", "AGENT_DELEGATED_WORKER")}
        env.update(AGENT_ORCHESTRATOR_LOG=str(Path(tmp) / "log.jsonl"), CLAUDE_PROJECT_DIR=str(fx.root))
        def merged(n, run=True):
            dl.append(fx.root, dict(t="decision", id="order-" + n, action="merge", target=n, session="s",
                                    condition="now", quote="merge #" + n, head=fx.prs[n]["head"]["sha"]))
            with patch.object(dl, "_retirement_states", return_value={n: "MERGED"}):
                dl.retire(fx.root, set())
            check(dl.replay(fx.root)["order-" + n]["status"] == "executed", f"merge #{n} was not recorded as done")
            while run and started:
                with contextlib.redirect_stdout(io.StringIO()):
                    check(dl.main(started.pop(0)[2:]) == 0, "the background run failed loudly")
        with patch.dict(os.environ, env, clear=True), patch.object(dl, "_home", return_value=TMP / "state"), \
                patch.object(dl, "reap"), patch.object(dl.subprocess, "Popen", side_effect=popen), \
                patch.object(monitoring_only, "origin_slug", return_value="org/repo"), \
                patch("guarded_rollback.github", side_effect=fx.github):
            yield fx, merged, started


def test_a_merge_closes_the_prs_it_replaced(dl):
    """"did you superseeded the prior prs? which you merged?" (2026-12-14): a confirmed merge closes what it replaced."""
    with replaced_fixture(dl) as (fx, merged, started):
        dl.append(fx.root, dict(t="decision", id="keep", action="hold", target="103", quote="keep #103 open"))
        merged("201")
        check("101" not in fx.open(), "a merged PR left the older PR it names on its Supersedes line open")
        check("105" not in fx.open(), "our own open PR whose whole change is on the default branch stayed open")
        if not hasattr(dl, "close_replaced"):
            return
        check(sorted(fx.writes) == ["101", "105"], f"closed something else: {fx.writes}")
        check({"102", "103", "104", "106", "107", "108"} <= fx.open(), f"a refused PR was closed: open {sorted(fx.open())}")
        check(fx.main in fx.prs["101"]["comments"][0]["body"], "the closing comment carries no evidence")
        check(fx.lists == 1, f"one merge read the PR list {fx.lists} times")
        rows = dict(dl.replaced_rows(fx.root))
        notes = " ".join(rows.values())
        check(all(w in notes for w in ("#102 is still open after #201", "unique", "hold on closing #103", "another owner"))
              and len(rows) == 4 and "#106" not in notes and "#107" not in notes, f"notes: {rows}")
        with contextlib.redirect_stdout(io.StringIO()):
            dl.main(["close-replaced", "--pr", "201", "--root", str(fx.root)])
        check(sorted(fx.writes) == ["101", "105"] and fx.lists == 1, "the same merge event acted twice")
        dl.replaced_told(fx.root, [next(i for i in rows if i.startswith("102"))])
        check(len(dl.replaced_rows(fx.root)) == 3, "a note that was shown is shown again")
        # #102's own work lands with a later merge: that event tries it again and closes it, the others stay.
        fx.git("checkout", "-q", "main")
        fx.prs["202"] = fx.row("202", fx.commit("work-102", "102"), "me", state="closed", merged=True, body="No line here")
        fx.push_main()
        merged("202")
        check(sorted(fx.writes) == ["101", "102", "105"], f"the next merge did not retry the refused PR: {fx.writes}")
        check({"103", "104", "106", "107", "108"} <= fx.open(), "a retry closed a refused PR")
        log = [json.loads(x) for x in Path(os.environ["AGENT_ORCHESTRATOR_LOG"]).read_text().splitlines()]
        check([(r["t"], r["closed"], r["open"]) for r in log] == [("replaced-prs", 2, 4), ("replaced-prs", 1, 3)],
              f"counts: {log}")


def test_one_bad_number_stops_no_other_close(dl):
    """An issue, an unknown number and another repository's PR on the line: each PR is fetched and judged on its own."""
    with replaced_fixture(dl) as (fx, merged, started):
        fx.prs["201"]["body"] = "Supersedes: #50, #60, other/repo#106, org/repo#101, #102"
        merged("201")
        check(sorted(fx.writes) == ["101", "103", "105"], f"a number that is no PR stopped the other closes: {fx.writes}")
        state = json.loads((fx.root / ".context" / "replaced-prs.json").read_text())
        check(set(state["open"]) == {"102"}, f"a number that is no PR stays in the retry list: {state['open']}")
        notes = [line for _, line in dl.replaced_rows(fx.root)]
        check(sum("no PR in this repository" in line for line in notes) == 2 and any("#50" in line for line in notes)
              and any("#60" in line for line in notes), f"a dropped number needs one note: {notes}")
        check("106" in fx.open() and not any("#106" in line for line in notes), "another repository's PR was read as ours")
        if hasattr(dl, "replaced_told"):
            dl.replaced_told(fx.root, [ident for ident, _ in dl.replaced_rows(fx.root)])
        fx.prs["202"] = fx.row("202", fx.main, "me", state="closed", merged=True)
        merged("202")
        check(not any("#50" in line or "#60" in line for _, line in dl.replaced_rows(fx.root)), "a dropped number came back")


def test_a_workers_merge_is_closed_from_home(dl):
    """A delegated worker's own merge, run in its worktree, is recorded; the home session's prompt or merge runs it once."""
    from unittest.mock import patch
    with replaced_fixture(dl) as (fx, merged, started):
        worker = fx.root.parent / "worker"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worker)], cwd=fx.root, check=True, capture_output=True)
        def saved(n):
            path = fx.root / ".context" / "replaced-prs.json"
            return json.loads(path.read_text())["merged"].get(n) if path.exists() else None
        as_worker = {"AGENT_DELEGATED_WORKER": "1", "CLAUDE_PROJECT_DIR": str(worker)}
        def worker_merges(n):
            ran = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "w", "cwd": str(worker),
                   "tool_input": {"command": f"gh pr merge {n} --squash"}, "tool_response": {}}
            with patch.dict(os.environ, as_worker), patch.object(sys, "stdin", io.StringIO(json.dumps(ran))):
                check(dl.main(["hook"]) == 0, "the worker's hook failed")
        def home_prompt(*numbers):
            said = {"hook_event_name": "SessionStart", "session_id": "home", "cwd": str(fx.root)}
            rows = [{"number": n, "title": "", "head": "", "queue": {}} for n in numbers]
            with patch.object(sys, "stdin", io.StringIO(json.dumps(said))), patch.object(dl, "open_prs", return_value=rows), \
                    patch.object(dl, "retry_unextracted"), patch.object(dl, "drain_intakes"), patch.object(dl, "pair_orders"), \
                    patch.object(dl, "pickup_orders", return_value=([], None)), patch.object(dl, "finish_class_page"), \
                    patch("obligations.quiet_context", return_value=""), patch.object(dl, "sync_in_background"), contextlib.redirect_stdout(io.StringIO()):
                dl.main(["refresh"])
        def run_started():
            while started:
                with contextlib.redirect_stdout(io.StringIO()):
                    dl.main(started.pop(0)[2:])
        worker_merges("201")
        check(saved("201") == "waiting" and not started and not fx.writes, f"a worker's merge left no record: {saved('201')}")
        home_prompt("101", "102", "201")
        check(not started, "a prompt started a run for a PR that is still open")
        home_prompt("101", "102")
        check(len(started) == 1, "the home session's next prompt did not pick the worker's merge up")
        run_started()
        check("101" not in fx.open() and saved("201") == "done", "the worker's merge closed nothing")
        home_prompt("102")
        check(not started, "a handled merge started another run")
        # A second worker merge is picked up by the home session's next merge, with no prompt between them.
        fx.prs["203"] = fx.row("203", fx.main, "me", state="closed", merged=True, body="Supersedes: #106")
        with patch.dict(os.environ, as_worker):
            dl.close_replaced_in_background(worker, "203")
        check(saved("203") == "waiting" and not started, "a worker's confirmed merge left no record")
        fx.prs["202"] = fx.row("202", fx.main, "me", state="closed", merged=True)
        merged("202")
        check(saved("203") == "done" and any("#106 is still open after #203" in line for _, line in dl.replaced_rows(fx.root)),
              "the next home merge did not pick the worker's merge up")


def test_a_merge_made_in_another_clone_is_closed_from_home(dl):
    """A worker merged in its own clone or on another machine: the regular merge check of this checkout starts it, once."""
    from unittest.mock import patch
    import obligations
    with replaced_fixture(dl) as (fx, merged, started):
        seen = {"number": 201, "url": "https://github.com/org/repo/pull/201", "headRefOid": fx.prs["201"]["head"]["sha"],
                "mergedAt": "2026-12-14T10:00:00Z", "mergeCommit": {"oid": fx.main}}
        with patch.object(obligations, "register"):
            obligations.note_product_merges(fx.root, [seen])
            check(len(started) == 1, "a merge first seen by the regular check started no closing run")
            while started:
                with contextlib.redirect_stdout(io.StringIO()):
                    dl.main(started.pop(0)[2:])
            check("101" not in fx.open(), "a merge made in another clone closed nothing")
            obligations.note_product_merges(fx.root, [seen])
        check(not started, "a merge already seen started another run")


def test_a_failed_closure_never_reaches_the_merge(dl):
    """The merge is recorded whatever the closing does; an unreachable GitHub is one note and waits for the next merge."""
    from unittest.mock import patch
    with replaced_fixture(dl) as (fx, merged, started):
        with patch.object(dl.subprocess, "Popen", side_effect=OSError):
            dl.close_replaced_in_background(fx.root, "201")
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": "/nowhere"}):
            dl.close_replaced_in_background(fx.root, "201")
        with patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": "1"}):
            dl.close_replaced_in_background(fx.root, "201")
        check(not started, "a test home or a delegated worker started a real run")
        import obligations  # a merge with no typed order is confirmed by the session's own merged event
        with patch.object(obligations, "event", return_value={}), patch.object(obligations, "_root", return_value=str(fx.root)), \
                patch.object(obligations.subprocess, "run"), contextlib.redirect_stdout(io.StringIO()):
            obligations.main(["event", "merged", "--pr", "201"])
        check(len(started) == 1 and started.pop()[-3:] == ["201", "--root", str(fx.root)], "a merged event started nothing")
        merged("201", run=False)
        check(len(started) == 1 and not fx.writes, "the merge path did the closing itself")
        fx.down = True
        merged_run = started.pop()[2:]
        with contextlib.redirect_stdout(io.StringIO()):
            check(dl.main(merged_run) == 0, "an unreachable GitHub failed the run")
        rows = dl.replaced_rows(fx.root)
        check(not fx.writes and len(rows) == 1 and "#201" in rows[0][1] and "GitHub operation failed" in rows[0][1],
              f"an unreachable GitHub was silent: {rows}")
        fx.down = False
        fx.prs["202"] = fx.row("202", fx.main, "me", state="closed", merged=True)
        merged("202")
        check("101" not in fx.open() and not any("were not checked" in line for _, line in dl.replaced_rows(fx.root)),
              "the next merge did not pick the waiting one up")


def test_an_order_nobody_holds_reaches_the_lead_and_is_tried_again(dl):
    """30 Dec 2026: with the pull request's worker gone or on a machine that slept, his order waited for his next message."""
    import agent_roles
    import monitoring_only
    seats = [dict(address="t1", state="live", agent="claude-code", status=dict(state="idle"), labels=dict(role="orchestrator", profile="p", scope="project")),
             dict(address="t2", parent="t1", state="live", agent="claude-code", status=dict(state="idle"), labels=dict(role="sub-orchestrator", area="pr-checks", profile="p", scope="project"))]
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "relay_machines", return_value=[]), patch.object(dl, "_owner", return_value="") as owner, patch.object(dl, "_set_draft"), \
            patch("lost_machine.tell", return_value=True) as tell, patch("worker_liveness.hc_json", return_value=[]), \
            patch("work_queue.pr_worker", return_value="") as worker, patch.object(agent_roles, "profile_here", return_value=("p", True)), \
            patch.dict(os.environ, AGENT_SEATS=json.dumps(seats), HC_TERMINAL_ID="t1", AGENT_DELEGATED_WORKER=""):
        root = Path(tmp)
        (root / ".context").mkdir()
        dl.append(root, dict(t="decision", id="m1", action="merge", target="7", quote="merge #7", ts=dl.now(), session="s"))
        check("told the lead t2 merge #7" in dl.sync(root) and tell.call_args.args[0] == "t2" and "ordered the merge of #7" in tell.call_args.args[1],
              f"an order with no live worker reached no lead: {tell.call_args_list}")
        dl.sync(root)
        check(tell.call_count == 1, "the lead was told twice")
        with patch.object(dl, "sync_in_background") as start:
            dl.retry_sync(root)
            check(start.call_count == 1, "the watch did not try the open order again")
        owner.return_value = "t5"
        dl.sync(root)
        check(tell.call_args.args[0] == "t5", "a worker that came back was not told")
        dl.append(root, dict(t="executed", pr="7"))
        with patch.object(dl, "sync_in_background") as start:
            dl.retry_sync(root)
            check(not start.called, "with no open order the watch starts nothing")
        owner.return_value = ""
        dl.append(root, dict(t="decision", id="m3", action="merge", target="9", quote="merge #9 once the login works", ts=dl.now(), session="s",
                             condition="once the login works", condition_text="the login works"))
        dl.sync(root)
        check("the login works" in tell.call_args.args[1] and "It is no leave to merge" in tell.call_args.args[1] and "ordered the merge" not in tell.call_args.args[1],
              f"the condition of his order was lost on the way to the lead: {tell.call_args}")
        tell.reset_mock()
        worker.return_value = "t1"
        dl.append(root, dict(t="decision", id="m2", action="merge", target="8", quote="merge #8", ts=dl.now(), session="s"))
        dl.sync(root)
        check(not tell.called, "a lead was told of an order whose holder is the chat he typed it in")


def test_a_hold_reads_a_number_as_loosely_as_an_order(dl):
    """30 Dec 2026: "merge 101" was an order, and "don't merge 101" held nothing; in "merge #7 but don't merge 101" both were ordered and 7 was held."""
    import monitoring_only
    with patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), patch.object(dl, "_extract", return_value=({}, False)), \
            patch.object(dl, "not_his", return_value=""), patch.dict(os.environ):
        def after(*words):
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["CLAUDE_PROJECT_DIR"], root = tmp, Path(tmp)
                (root / ".context").mkdir()
                for text in words:
                    dl.record(root, dict(session_id="s", prompt=text), prs=[dict(number=n, head="", title="", branch="") for n in ("7", "101", "102")])
                rows = dl.replay(root).values()
                return ({d["pr"] for d in rows if d["action"] == "merge" and d["status"] == "pending"},
                        {d["pr"] or d.get("target") for d in rows if d["action"] == "hold" and d["status"] == "recorded"})
        for words, merge, hold in (
                ("merge 101", {"101"}, set()), ("don't merge 101", set(), {"101"}), ("do not merge 101 yet", set(), {"101"}), ("hold 101", set(), {"101"}),
                ("stop 101", set(), {"101"}), ("hold off on 101", set(), {"101"}), ("don't merge 101 and 102", set(), {"101", "102"}),
                ("don't merge #101 and #102", set(), {"101", "102"}), ("never merge 101 or 102 yet", set(), {"101", "102"}), ("merge #7 but don't merge 101", {"7"}, {"101"}),
                ("merge 101 but don't merge 102", {"101"}, {"102"}), ("don't merge 101 and merge 102", {"102"}, {"101"}),
                ("don't merge 101 before 200 users have seen it", set(), {"101"}), ("don't merge until 500 users are in", set(), {""}),
                ("why don't you merge 101?", set(), set()), ("wait 200 seconds", set(), set()), ("stop 500 errors", set(), set())):
            check(after(words) == (merge, hold), f"{words!r}: ordered and held {after(words)}, not {(merge, hold)}")
        check(after("merge 101", "don't merge 101")[0] == set(), "a hold without a # did not stop the order")
        check(after("don't merge 101", "merge 101")[0] == {"101"}, "his later order does not lift such a hold")


def test_a_pasted_line_that_does_not_count_is_said_in_the_chat(dl):
    """30 Dec 2026, 01:45: he pasted the order a reply had offered, it was dropped without a word, and he was asked for it again."""
    import monitoring_only
    offered = "Merge #12 with the switch on, the monitor counts as the smoke test, and tell me when the deploy has ended"
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "_extract", return_value=({}, False)), patch.object(dl, "not_his", return_value=""), patch.dict(os.environ, CLAUDE_PROJECT_DIR=tmp):
        root = Path(tmp)
        (root / ".context").mkdir()
        chat = root / "chat.jsonl"
        chat.write_text(json.dumps(dict(type="assistant", message=dict(role="assistant", content=[dict(type="text", text="Paste this:\n" + offered)]))) + "\n")
        prs = [dict(number="12", head="", title="", branch="")]
        dl.record(root, dict(session_id="s1", prompt=offered, transcript_path=str(chat)), prs=prs)
        lines = [e["line"] for e in dl.stop_notes(root, "s1")]
        check(len(lines) == 1 and "NOT COUNTED" in lines[0] and "`merge #12` alone counts" in lines[0], f"the chat does not hear that his paste was dropped: {lines}")
        check(not [d for d in dl.replay(root).values() if d["action"] == "merge"], "a pasted line became his order")
        dl.record(root, dict(session_id="s2", prompt="merge #12", transcript_path=str(chat)), prs=prs)
        check(not dl.stop_notes(root, "s2") and [d["pr"] for d in dl.replay(root).values() if d["action"] == "merge"] == ["12"], "his own words are his order, with no note")


def test_his_words_in_a_workers_chat_reach_its_parent_and_order_nothing(dl):
    """Until 30 Dec 2026 a word he typed into a delegated worker's own chat reached nobody else. Agents write there too: no merge comes of it."""
    import human_record
    import monitoring_only
    brief = "You are the worker for the export page. Merge #12 only after its checks."
    typed = lambda text: json.dumps(dict(type="user", sessionId="w1", timestamp="2026-12-30T05:00:00Z", promptSource="typed", origin=dict(kind="human"),  # noqa: E731
                                         message=dict(role="user", content=text))) + "\n"
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "_extract", return_value=({}, False)), patch.object(dl, "not_his", return_value="") as agents, patch.object(dl, "sync") as sync, \
            patch.object(dl, "open_prs", return_value=[dict(number="12", head="", title="", branch="")]), patch("lost_machine.tell") as tell, \
            patch("worker_liveness.hc_json", return_value=dict(parent="t2", name="export-page")), patch.object(human_record, "_launch_args", return_value=[]), \
            patch.dict(os.environ, CLAUDE_PROJECT_DIR=tmp, CLAUDE_CONFIG_DIR=tmp, HC_TERMINAL_ID="t5", AGENT_DELEGATED_WORKER="1"):
        root, chat = Path(tmp), Path(tmp) / "projects" / "x" / "w1.jsonl"
        chat.parent.mkdir(parents=True)
        (root / ".git").mkdir(); (root / ".git" / "HEAD").write_text("x")
        (root / ".context").mkdir()
        chat.write_text(typed(brief) + typed("merge #12") + typed("don't merge #12 yet") + typed("the export page needs a second column")
                        + typed("pay the invoice from the shop account"))
        def said(text):
            os.environ["HC_TERMINAL_ID"] = "t5"
            return dl.worker_words(dict(hook_event_name="UserPromptSubmit", prompt=text, session_id="w1", transcript_path=str(chat), cwd=tmp), wait=lambda _: None)
        orders = lambda: [d["pr"] for d in dl.replay(root).values() if d["action"] == "merge"]  # noqa: E731
        check("brief" in said(brief) and "not typed" in said("merge #13") and not orders() and not tell.called, "a brief, or words nobody typed there, counted as his")
        agents.return_value = "an agent sent these words"
        check(said("merge #12") == "an agent sent these words" and not orders(), "an agent's words in a worker's chat counted as his")
        agents.return_value = ""
        check(said("merge #12") == "" and not orders(), f"a word in a worker's chat became a merge order: {orders()}")
        check(tell.call_args.args[0] == "t2" and "merge #12" in tell.call_args.args[1] and tell.call_args.args[1].startswith("[from "), f"its parent did not hear: {tell.call_args}")
        def careful(words):
            return "it is not his yes for a merge, money, access, production or a message to people" in words and "by all signs" not in words and "Simon typed" not in words
        check(careful(tell.call_args.args[1]) and "may be Simon's" in tell.call_args.args[1], f"words nobody can prove are put forward as his: {tell.call_args}")
        agents.side_effect = lambda *a, failed=None, **k: failed.append("box") or ""
        said("pay the invoice from the shop account")
        check(careful(tell.call_args.args[1]) and "Simon" not in tell.call_args.args[1] and "box did not answer" in tell.call_args.args[1],
              f"with a machine that did not answer the words are still called his: {tell.call_args}")
        agents.side_effect = None
        check(said("don't merge #12 yet") == "" and [d["pr"] for d in dl.replay(root).values() if d["action"] == "hold"] == ["12"] and sync.called and not orders(), "a hold typed there does not hold")
        check(said("the export page needs a second column") == "" and "second column" in tell.call_args.args[1] and agents.call_args.kwargs.get("lifting"),
              "a wish that names no pull request reached nobody, or was not checked for an agent's hand")
        with patch.dict(os.environ), patch.object(dl.subprocess, "Popen", side_effect=OSError) as start:
            os.environ.pop("DECISION_LEDGER_HOME", None)
            os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
            dl.foreground_intake(dict(hook_event_name="UserPromptSubmit", prompt="merge #12", session_id="w1", transcript_path=str(chat), cwd=tmp))
            check(start.call_count == 1 and "worker-words" in start.call_args.args[0], "the worker's prompt does not start the check, or a failed start reaches it")
            os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
            dl.foreground_intake(dict(hook_event_name="UserPromptSubmit", prompt="merge #12", session_id="w1", transcript_path=str(chat), cwd=tmp))
            check(start.call_count == 1, "a program's prompt counted as typed")


def test_a_failed_sync_never_reaches_the_prompt(dl):
    """The sync starts apart from the prompt; when it cannot start, or runs under a test's home, nothing is raised or sent."""
    from unittest.mock import patch
    with patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": ""}), patch.object(dl.subprocess, "Popen", side_effect=OSError) as start:
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": "/nowhere"}):
            dl.sync_in_background(PROJECT)
            check(not start.called, "a test home started a real sync")
        os.environ.pop("DECISION_LEDGER_HOME", None)
        dl.sync_in_background(PROJECT)
        check(start.called, "the sync was not started")


def test_an_unreadable_history_grants_nothing(dl):
    """The landing gate reads a standing order as merge only when no newer hold exists AND the history was readable."""
    import datetime
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_under_test", ROOT / "bin" / "pr-landing-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    import decision_ledger as live
    order = {"id": "s-1", "action": "merge", "verified": True, "ts": "2026-12-14T10:52:08Z"}
    day = lambda d: datetime.datetime(2026, 12, d, tzinfo=datetime.timezone.utc)
    for control, granted, why in ((None, True, "no hold"), ((day(18), False, {}), False, "a newer hold"),
                                  ((day(13), False, {}), True, "an older hold"), (OSError("unreadable"), False, "no history")):
        with patch.object(gate, "gh", return_value={}), patch.object(live, "class_order_for", return_value=order), \
                patch.object(live, "policy_states", return_value={}), \
                patch.object(live, "policy_native_control", side_effect=[control]):
            got = gate.class_evidence_order("acme/app", "7", "a" * 40, PROJECT)
        check(bool(got) is granted, "the gate judged a standing order wrong with " + why)


def hold_binding_cases(dl):
    import human_record
    import uuid
    root = TMP / 'binding'
    root.mkdir()
    session = str(uuid.uuid4())
    prompt = 'but keep it off i want to see it first in the test chrome'
    candidate = {'number':'2072','head':'','title':'offer readout'}
    result = {'data':{'decisions':[{'action':'hold','quote':prompt,'target':'2072','supersedes':['all']}]}}
    dl._log_extracted(root,session,prompt,result,[candidate],set(),False,False)
    unbound = next(iter(dl.replay(root).values()))
    check(not unbound['pr'] and unbound['target_text']==prompt and not unbound['supersedes'],
          'the open candidate list or model supersedes list established a pronoun target')

    ts = dl.now()
    stamp = dl._instant(ts).isoformat()
    prior_id, event_id = str(uuid.uuid4()),str(uuid.uuid4())
    path = root / dl.re.sub('[^A-Za-z0-9]','-',str(root)) / (session+'.jsonl')
    path.parent.mkdir()
    def write_source(topic, human=True):
        prior = dict(type='user', origin={'kind':'human'}, promptSource='typed', turnOrigin='human',
                     uuid=prior_id,sessionId=session,cwd=str(root),isSidechain=False,timestamp=stamp,
                     message=dict(role='user',content=topic))
        row = dict(type='attachment',uuid=event_id,sessionId=session,cwd=str(root),isSidechain=False,
                   timestamp=stamp,attachment=dict(type='queued_command',commandMode='prompt',humanTurn=human,
                   origin={'kind':'human'},prompt=prompt,timestamp=stamp))
        raw = (json.dumps(prior)+'\n').encode()
        path.write_bytes(raw+(json.dumps(row)+'\n').encode())
        return len(raw)

    dl.append(root,dict(t='decision',id='original',action='merge',target='2072',quote='merge #2072'))
    dl.append(root,dict(t='decision',id='bad',action='hold',session=session,target='2072',quote=prompt,
                        ts=ts,supersedes=['original']))
    template = dict(t='hold-binding-review',id='bad',transcript=str(path),event_id=event_id,
                    original=dl.replay(root)['bad']['sig'])
    offset = write_source('Add watch-length tracking to the onboarding video.')
    with patch.object(human_record,'_standing_path',return_value=(path,root)):
        st = path.stat()
        for invalid in ([st.st_dev,st.st_ino], [st.st_dev,st.st_ino,-1], [True,0,0], []):
            check(dl.hold_context(root,session,str(path),prompt,receipt={'end':invalid}) is None,
                  'malformed receipt end supplied native context')
        dl.append(root,dict(template,offset=offset+1))
        check(dl.replay(root)['original']['status']=='superseded','a forged source offset released a human hold')
        dl.append(root,dict(template,offset=offset))
        state=dl.replay(root)
        check(state['original']['status']=='pending' and state['bad']['target_text']==prompt and not state['bad']['pr'],
              'verified feature scope did not restore the original order and retain its unbound hold')
        with patch.object(dl,'policy_roots',return_value=[root]):
            check(not dl.policy_states(root,'owner/repo'),'cross-worktree lookup kept the corrected machine number')
        offset=write_source('Test the story video in PR #42')
        native=dl.hold_context(root,session,str(path),prompt,offset=offset)
        check(dl.hold_scope(root,prompt,prompt,native)==('42',''), 'unique native video PR topic did not ground the hold')
        offset=write_source('Test the offer readout in PR #2072')
        check(not dl.corrected_hold(root,state['bad']|{'target':'2072'},dict(template,offset=offset)),
              'a correction discarded an accurately inferred hold')
        offset=write_source('Test the story video.',human=False)
        check(not dl.corrected_hold(root,state['bad']|{'target':'2072'},dict(template,offset=offset)),
              'a peer or nonhuman command established correction proof')
        offset=write_source('Add watch-length tracking to the onboarding video.')
        dl.append(root,dict(template,offset=offset))
        dl.append(root,dict(t='decision',id='native',kind='native-veto',action='hold',session=session,
                            target='2072',quote='hold #2072',ts=ts))
        dl.append(root,dict(template,id='native',original=dl.replay(root)['native']['sig'],offset=offset))
        check(dl.replay(root)['original']['status']=='superseded' and dl.replay(root)['native']['pr']=='2072',
              'a correction bypassed a later independent native hold')
        path.unlink()
        check(dl.replay(root)['bad']['pr']=='2072','missing native source released a legacy hold')
    check(dl.hold_scope(root,'Hold #42','Hold #42')==('42',''), 'explicit numbered hold lost its target')
    check(dl.hold_scope(root,'Hold #42 and #43','Hold #42 and #43',proposed='43')==('43',''),
          'an explicitly named member of a multi-PR hold lost its veto')
    check(dl.hold_scope(root,'Hold #42 and #43','Hold #42 and #43',proposed='2072')[0]=='',
          'a model candidate outside a multi-PR hold gained a veto')
    check(dl.hold_scope(root,'hold off merging for now','hold off merging')==('',''), 'global hold narrowed')


def standing_relay_cases(dl):
    """A standing merge order binds to each PR its scope covers and reaches a worker machine as a head-pinned token
    (s-a19d9477dd79 "all sre bot fixes are automerge"; bot-only #2619/#2620 stuck on the VPS, 2026-12-21)."""
    from unittest.mock import patch
    import obligations
    head = "0b09563e4c77a0feb8b5cfea8bf4d550c4005a0d"
    files = [".claude/skills/sre-synthetic/SKILL.md", "ops/sre-agent/synthetic.py", "ops/sre-agent/synthetic_test.py"]
    facts = dict(number=2619, url="https://github.com/o/r/pull/2619", headRefOid=head, changedFiles=3,
                 author={"login": "skowalskidev"}, headRefName="skowalskidev/sre-walk-dup-verdicts",
                 isCrossRepository=False, files=[dict(path=p, changeType="MODIFIED") for p in files])
    standing = dict(id="s-relay-fixture", kind="standing", action="merge", status="active", verified=True,
                    source_complete=True, pr="", quote="remember that all sre bot fixes are automerge",
                    scope={"class": "sre-bot-fixes"})
    seen = []
    def lookup(root, number, data, repo=None, head=None, state=None):
        seen.append(sorted(f["path"] for f in data["files"]))
        bot_only = all(p.startswith(("ops/sre-agent/", ".claude/skills/sre-")) for p in seen[-1])
        return dict(standing, action="merge" if bot_only else "hold", standard_change=True, pr=str(number), head=head)
    with patch.object(dl, "replay", return_value={standing["id"]: standing}), \
            patch.object(dl, "class_order_for", side_effect=lookup):
        try:
            dl.forward(PROJECT, standing["id"], "o/r")
            check(False, "a standing order forwarded with no PR")
        except SystemExit as exc:
            check("--pr" in str(exc), "standing forward without a PR did not name --pr: %s" % exc)
        token = dl.forward(PROJECT, standing["id"], "o/r", pr="2619", facts=facts)
        check(seen[-1] == sorted(files), "the scope check did not read #2619's file list")
        check(token["standing"] is True and token["pr"] == "2619" and token["consolidation_head"] == head,
              "standing token is not bound to #2619 at its head: %s" % token)
        mixed = dict(facts, number=2620, files=facts["files"] + [dict(path="site/web/app.tsx", changeType="MODIFIED")],
                     changedFiles=4)
        try:
            dl.forward(PROJECT, standing["id"], "o/r", pr="2620", facts=mixed)
            check(False, "a standing order forwarded to a PR outside its scope")
        except SystemExit as exc:
            check("does not cover #2620" in str(exc), "out-of-scope refusal unclear: %s" % exc)
        # An uncaptured tail in the source transcript is captured, then decided once: merge when the tail holds no
        # new directive, still refused when it does (bot-only #2623, 2026-12-21).
        sourced = dict(standing, session="sess-1", transcript="/tmp/sess-1.jsonl")
        for captured_hold, want in ((False, True), (True, False)):
            calls = []
            def backfill(root, number, data, repo=None, head=None, state=None, hold=captured_hold):
                if not calls:
                    return dict(sourced, action="hold", reason="source backfill incomplete")
                return dict(sourced, action="hold" if hold else "merge", standard_change=True, pr=str(number), head=head)
            with patch.object(dl, "replay", return_value={sourced["id"]: sourced}), \
                    patch.object(dl, "class_order_for", side_effect=backfill), \
                    patch.object(dl, "capture_standing", side_effect=lambda root, payload: calls.append(payload) or []):
                try:
                    got = dl.forward(PROJECT, sourced["id"], "o/r", pr="2623", facts=dict(facts, number=2623)) is not None
                except SystemExit:
                    got = False
            check(calls == [{"session_id": "sess-1", "transcript_path": "/tmp/sess-1.jsonl"}],
                  "forward did not capture the source tail once: %s" % calls)
            check(got is want, "after capture, hold=%s forwarded=%s" % (captured_hold, got))
    dl.receive(dict(token))
    check(dl.relayed_for("2619", "o/r", head) is not None, "the received standing relay does not order #2619 at its head")
    check(dl.relayed_for("2619", "o/r", "f" * 40) is None, "a standing relay survived a new push")
    check(dl.relayed_for("2619", "o/r") is None, "a standing relay matched with no head to pin")
    waiver = obligations.product_plan_waiver("body", dict(id=standing["id"], standard_change=True))
    check(waiver and standing["id"] in waiver, "the plan-ID waiver did not accept the standing order: %s" % waiver)


def test_an_empty_git_folder_is_no_checkout(dl) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        top = Path(tmp).resolve()
        for name in ("stray/project", "repo/.git", "repo/sub", "linked/sub", "stray/.git"):
            (top / name).mkdir(parents=True)
        (top / "repo/.git/HEAD").write_text("ref: refs/heads/main\n")
        (top / "linked/.git").write_text("gitdir: /x\n")
        for path, want in (("stray/project", "stray/project"), ("repo/sub", "repo"), ("linked/sub", "linked")):
            check(dl.checkout_of(top / path) == top / want, f"{path} was read as {dl.checkout_of(top / path)}")


def grounded_binding_and_withdrawal_cases(dl):
    """Invented fixtures: human scope is code-bound; only named orders travel; withdrawals are delivered once."""
    import monitoring_only
    import lost_machine
    candidates = [dict(number="731", title="Banner label controls", branch="feature/banner-label", head="a" * 40),
                  dict(number="732", title="Trace console update", branch="feature/trace", head="b" * 40)]

    def capture(root, words, previous="", target="732", description="the assistant's banner-label summary", inventory=None, excluded=()):
        verdict = {"data": {"decisions": [dict(action="merge", target=target, target_text=description,
                                                quote=words, condition="when_ready", exclude=list(excluded))]}}
        with patch.object(dl, "_extract", return_value=(verdict, False)), patch.object(dl, "not_his", return_value=""), \
                patch.object(monitoring_only, "origin_slug", return_value="example/tooling"):
            dl.record(root, {"session_id": "fixture", "prompt": words, "prior_reply": previous[-1500:], "binding_reply": previous}, prs=candidates if inventory is None else inventory, captured=True)
        return next((d for d in dl.replay(root).values() if d["action"] == "merge" and d["quote"] == words), None)

    def relay_context(root):
        stack = __import__('contextlib').ExitStack()
        stack.enter_context(patch.object(monitoring_only, "origin_slug", return_value="example/tooling"))
        stack.enter_context(patch.object(dl, "relay_machines", return_value=["fixture-box"]))
        stack.enter_context(patch.object(dl, "_owner", return_value="fixture-box/t3"))
        stack.enter_context(patch.object(dl, "_set_draft", return_value=False))
        stack.enter_context(patch.object(dl, "queue_state", return_value="OPEN"))
        delivered = stack.enter_context(patch.object(dl, "_deliver", return_value=True))
        told = stack.enter_context(patch.object(lost_machine, "tell", return_value=True))
        return stack, delivered, told

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        words = "please merge it after checks pass"
        row = capture(root, words, "The review is finished.")
        with patch.object(dl, "_haiku", return_value={"data":{"pr":"732"}}) as model:
            dl.bind(root, candidates)
        state = dl.replay(root)
        check(not state[row["id"]]["pr"] and not model.called, "a capture/bind model guess selected an unnamed PR")
        check(not dl.relay_wants(state), "an unnamed order produced a relay")
        try:
            dl.forward(root, row["id"], "example/tooling")
            check(False, "an unnamed order produced a signed token")
        except SystemExit:
            pass
        stack, delivered, told = relay_context(root)
        with stack:
            dl.sync(root)
            check(not delivered.called and not told.called, "the wrong binding reached a worker")
        notices = dl.lapsed_rows(dl.replay(root))
        check(len(notices)==1 and 'merge #N' in notices[0][1] and words in notices[0][1], "unbound question missing its exact reply")
        dl.append(root, dict(t="lapse-shown", id=row["id"]))
        check(not dl.lapsed_rows(dl.replay(root)), "the unbound question repeated")
        dl.append(root, dict(t="decision", id="legacy-unbound", action="merge", target="", target_text="banner label",
                             quote=words, condition="when_ready", session="fixture"))
        dl.bind(root, candidates)
        check(not dl.replay(root)["legacy-unbound"]["pr"], "legacy target_text supplied words missing from his quote")

    for words, previous, choices, expected in (
            ("merge the banner label PR when green", "", candidates, "731"),
            ("merge it after checks pass", "Merge #731 now?", candidates, "731"),
            ("yes merge it and deploy", "Merge #731 now?",
             [candidates[0], {**candidates[1], "title": "And deploy"}], "731"),
            ("merge it to main", "Merge #731 now?", candidates, "731"),
            ("merge this and deploy", "Merge #731 now?", candidates, "731"),
            ("merge that to main", "Merge #731 now?", candidates, "731"),
            ("ok, merge that banner label PR first", "PR #732 is ready.", candidates, ""),
            ("merge this banner label fix", "", candidates, "731"),
            ("merge this one", "Merge #731 now?", candidates, "731"),
            ("merge the banner label PR", "PR #732 is ready.", candidates, ""),
            ("merge it after checks pass", "Merge https://github.com/example/tooling/pull/731 now?", candidates, "731"),
            ("merge it after checks pass", "Merge https://github.com/elsewhere/tooling/pull/731 now?", candidates, ""),
            ("merge it after checks pass", "PR #731 is ready.", candidates, ""),  # only mentioned
            ("merge all the housekeeping PRs", "PR #731 is ready.", candidates, ""),
            ("merge the banner label PR", "", [candidates[0], {**candidates[1],"title":"Banner label spacing"}], ""),
            ("merge the banner label PR", "", [{**candidates[0],"title":"DO NOT MERGE: Banner label"}], ""),
            ("merge it after checks pass", "PR #731 and PR #732 are ready.", candidates, ""),
            ("ok when you are done auto merge", "", candidates, ""),  # his words of 28 Nov 2026: no PR, no guess
            ("ok when you are done auto merge", "Merge #731 now?", candidates, "731"),
            ("no not 731, the one you are working on now", "PR #731 is ready.", candidates, ""),
            ("ok so do that ie automerge", "Merge #731 now?", candidates, "731"),
            ("merge it after checks pass", "PR #731. " + "details " * 300 + "PR #732 is ready.", candidates, "")):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if words.startswith("no not"):  # a correction is read only after an order that named no PR
                capture(root, "please merge it after checks pass", "The review is finished.", inventory=choices)
            row = capture(root, words, previous, inventory=choices)
            check(row, f"no order recorded for invented quote {words!r}")
            if not row:
                continue
            dl.bind(root, choices)
            bound = dl.replay(root)[row["id"]]
            check(bound["pr"]==expected, f"code-grounded binding mismatch for invented quote {words!r}")
            if expected:
                check(expected in dl.surface_text(dl.ready(root,"fixture",prs=choices)), "parent lost a grounded order")
                check(not dl.relay_wants(dl.replay(root)), "descriptive/reply binding became worker authority")
                stack, delivered, told = relay_context(root)
                with stack:
                    dl.sync(root)
                    check(not delivered.called and not told.called, "parent-only authority was sent to a worker")
                try:
                    dl.forward(root, bound["id"], "example/tooling")
                    check(False, "parent-only authority produced a merge token")
                except SystemExit:
                    pass

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        two = [candidates[0], {**candidates[1], "title": "Banner label spacing"}]
        row = capture(root, "merge the banner label PR", inventory=two, excluded=["732"])
        dl.bind(root, two)
        check(not dl.replay(root)[row["id"]]["pr"], "a model exclusion manufactured a unique match")

    for words in ("#731 looks good. Merge it when ready.",
                  "https://github.com/example/tooling/pull/731\nmerge it when ready"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(dl, "_extract", return_value=({}, False)), patch.object(dl, "not_his", return_value=""):
                dl.record(root, {"session_id": "fixture", "prompt": words}, prs=candidates, captured=True)
            row = next((d for d in dl.replay(root).values() if d.get("kind") == "explicit" and d["pr"] == "731"), {})
            check(bool(row), "the whole typed message lost its explicit numbered order")
            stack, delivered, told = relay_context(root)
            with stack:
                dl.sync(root)
            check(delivered.called and delivered.call_args.args[1]["action"] == "merge" and told.called,
                  "a proven explicit order with a short pronoun quote lost its worker token/message")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dl.append(root, dict(t="decision", id="held-parent-fixture", action="hold", target="731", quote="hold #731"))
        stack, delivered, told = relay_context(root)
        with stack, patch.object(dl, "_set_draft", return_value=True) as draft:
            delivered.side_effect = lambda machine, token: bool(dl.receive(token))
            dl.sync(root)
            check(draft.call_args.args[-1] is True and delivered.call_args.args[1]["action"] == "hold",
                  "the fixture hold did not reach the worker and draft the PR")
            told.reset_mock()
            row = capture(root, "yes merge it", "Merge #731 now?")
            dl.sync(root)
            check(draft.call_args.args[-1] is False, "a parent-only reply did not ready its held draft")
            check(delivered.call_args.args[1]["action"] == "release" and not told.called,
                  "lifting the hold lost the release token or sent a merge instruction")
            check(dl.relayed_for("731", "example/tooling") is None,
                  "a parent-only hold release granted worker merge authority")
            before = delivered.call_count
            dl.sync(root)
            check(delivered.call_count == before, "an acknowledged hold release repeated")

    for unreachable in (False, True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(dl, "_extract", return_value=({}, False)), patch.object(dl,"not_his",return_value=""):
                dl.record(root, {"session_id":"fixture","prompt":"merge #731","prior_reply":""}, prs=candidates, captured=True)
            row = next(iter(dl.replay(root).values()))
            stack, delivered, told = relay_context(root)
            with stack:
                dl.sync(root)
                check(delivered.call_count==1 and delivered.call_args.args[1]["action"]=="merge" and told.call_count==1,
                      "typed numbered merge lost its token or worker message")
                owner = told.call_args.args[0]
                dl.append(root, dict(t="cancel", id=row["id"], reason="fixture withdrawal"))
                if unreachable:
                    delivered.return_value = False
                    told.return_value = False
                    dl.sync(root)
                    delivered.return_value = True
                    told.return_value = True
                dl.sync(root)
                check(delivered.call_args.args[1]["action"]=="hold", "cancel did not replace the merge token by a hold")
                check(told.call_args.args==(owner, "[from decision ledger] The merge order for #731 is withdrawn: do not merge it. His new \"merge #731\" orders it again."),
                      "withdrawal did not reach the same worker with the exact line")
                count = told.call_count
                dl.sync(root)
                check(told.call_count==count and count==(3 if unreachable else 2), "withdrawal was repeated or not retried")

    # 2026-12-24: one relayed text was bound to four PRs that had merged on another word of his; clearing those rows
    # told the owners "do not merge it", and one planned a revert.
    for seen in ("MERGED", "CLOSED", "", "OPEN"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            four = ("720", "727", "745", "760")
            for n in four:
                dl.append(root, dict(t="decision", id="false-"+n, action="merge", target=n, quote="merge #"+n, condition="now", kind="explicit"))
            stack, delivered, told = relay_context(root)
            with stack:
                dl.sync(root)
                check(told.call_count == 4, "the four orders did not reach their owner first")
                told.reset_mock()
                for n in four:
                    dl.append(root, dict(t="cancel", id="false-"+n, reason="bound from a relayed text"))
                with patch.object(dl, "queue_state", return_value=seen):
                    dl.sync(root)
                    dl.sync(root)
                check(told.call_count == (4 if seen == "OPEN" else 0), f"{seen or 'unread'}: {told.call_count} withdrawal messages")
                if not seen:
                    dl.sync(root)
                    check(told.call_count == 4, "an unread PR was never asked again")

    # Another order of his stands (a parent-only reply): the owner hears that, never a bare withdrawal.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dl.append(root, dict(t="decision", id="false-731", action="merge", target="731", quote="merge #731", condition="now", kind="explicit"))
        stack, delivered, told = relay_context(root)
        with stack:
            dl.sync(root)
            told.reset_mock()
            capture(root, "yes merge it", "Merge #731 now?")
            dl.append(root, dict(t="cancel", id="false-731", reason="bound from a relayed text"))
            dl.sync(root)
            dl.sync(root)
            check(told.call_count == 1 and "His other order stands" in told.call_args.args[1] and "do not merge" not in told.call_args.args[1],
                  f"a standing order was not named: {told.call_args_list}")

    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        dl.append(root, dict(t="decision",id="never-told",action="merge",target="731",quote="merge #731",condition="now"))
        dl.append(root, dict(t="cancel",id="never-told",reason="fixture"))
        stack, delivered, told = relay_context(root)
        with stack:
            dl.sync(root)
            check(not told.called and not delivered.called,"a never-told order produced a withdrawal")


def test_it_with_no_pr_binds_only_to_the_one_merge_just_asked(dl):
    """29 Dec 2026 03:48: a dictated message about another subject held "feel free to merge it in the boat when it is ready"
    ("the bot"), named no pull request, and was logged as a merge of the one number the agent's last reply mentioned."""
    from unittest.mock import patch
    import monitoring_only
    prs = [dict(number=n, title="Banner label " + n, branch="feature/banner-" + n, head="a" * 40) for n in ("731", "732")]
    words = "feel free to merge it in the boat when it is ready"
    status = ("PR status: #731 banner labels is green and waits. Run 9120 and 732 are still in CI. "
              "The docs site still needs its key.")
    ask = "Checks are green.\n\n**Merge #731 now?**"

    def logged(text, reply, legacy=False, quote=None):
        verdict = {"data": {"decisions": [dict(action="merge", target="731", target_text="", quote=quote or text,
                                                condition="when_ready", exclude=[])]}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(dl, "_extract", return_value=(verdict, False)), \
                patch.object(dl, "not_his", return_value=""), patch.object(monitoring_only, "origin_slug", return_value="example/tooling"):
            root = Path(tmp)
            if legacy:  # a row stored before this rule, with the reply it was typed under
                dl.append(root, dict(t="decision", id="legacy-it", action="merge", target="", target_text="", quote=text,
                                     condition="now", session="fixture", previous_assistant=reply))
            else:
                dl.record(root, {"session_id": "fixture", "prompt": text, "prior_reply": reply[-1500:], "binding_reply": reply},
                          prs=prs, captured=True)
            dl.bind(root, prs)
            state = dl.replay(root)
            rows = [d for d in state.values() if d["action"] == "merge"]
            check(len(rows) == 1, f"{text!r} under {reply[:30]!r} gave {len(rows)} merge rows")
            check(not dl.lapsed_rows(state, "another-session"), "a chat he did not type in was told to ask, using up the one showing")
            return (rows[0] if rows else {"pr": None, "target_text": ""}), [line for _, line in dl.lapsed_rows(state, "fixture")]

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(Path(tmp) / "log.jsonl")):
        logged(words, status)
        logged("yes", ask)
        seen = [json.loads(line) for line in (Path(tmp) / "log.jsonl").read_text().splitlines()]
        seen = [(row["bound"], row["guessed"]) for row in seen if row["t"] == "unnamed-merge-order"]
        check(seen == [(0, 0), (1, 0)], f"real use has no row to read the rule by: {seen}")
    row, told = logged(words, status)
    check(row["pr"] == "", f"the dictated words were bound to a number of the reply: {row['pr']}")
    check("boat" in row["target_text"], f"what he named was not kept in his words: {row['target_text']!r}")
    check(len(told) == 1 and words in told[0] and '"Merge #N now?"' in told[0], f"nobody was told to ask him which one: {told}")
    for text, reply, want in (
            (words, ask, ""),                                   # he names another subject, even under the question
            ("yes merge it, I mean the search thing", ask, ""), ("when ready merge it in the boat", ask, ""),
            ("merge it and close the old one", ask, ""),
            ("merge it", ask, "731"), ("yes", ask, "731"), ("yes merge it when the checks are green", ask, "731"),
            ("merge it", "Shall I merge [the banner fix](https://github.com/example/tooling/pull/731)?", "731"),
            ("merge it", "PR status: #732 waits for CI. **Your call:** should I merge #731?", ""),  # two numbers: it takes a yes
            ("merge it", "Merge #731 now? Or shall I merge #732?", ""),
            ("merge it", "Shall I merge it after #732?", ""),
            ("merge it", "Merge #731 or #732 now?", ""),
            ("merge it", "PR status: #731 is green and waits for you.", ""),
            ("merge it", "#731 is green. Merge it now?", ""),
            ("merge it", "Why was #731 not merged yesterday?", ""),
            ("merge #731", status, "731")):
        got = logged(text, reply)[0]["pr"]
        check(got == want, f"{text!r} under {reply!r} bound {got!r}, not {want!r}")
    # The model may quote only the order; the thing he named stands earlier in his line, and the later bind must not forget it.
    for text, quote in (("the bot still needs access for the slack setup so feel free to merge it in the boat when it is ready",
                         "feel free to merge it"),
                        ("The support bot needs its slack access first. Merge it when it is ready.", "Merge it when it is ready.")):
        got = logged(text, ask, quote=quote)[0]["pr"]
        check(got == "", f"a short quote of {text!r} bound {got!r}")
    check(logged("merge it. then tell me about the bot", ask, quote="merge it")[0]["pr"] == "731", "what he said later took the order back")
    for text in ("yes merge it when it's green", "merge it when it's ready", "merge it once you're done", "yup lgtm merge it", "looks good, merge it",
                 "sounds fine, cool, merge it asap", "alright merge it already", "of course i want you to merge it", "i said to merge it"):
        got = logged(text, ask)[0]["pr"]
        check(got == "731", f"{text!r} under the question bound {got!r}")
    one = [dict(number="731", title="Banner label 731", branch="feature/banner-731")]
    for text in ("don't merge it", "can't merge it", "won't merge it", "don’t merge it", words):
        check(dl.binding_target(text, one, ask) == "", f"{text!r} took the asked number")
    for reply, want in (("Ready to merge #731?", "731"), ("Would you like me to merge #731?", "731"), ("Okay if I merge #731?", "731"),
                        ("#731 is green. Merge?", "731"), ("**Your call:** #731 is green. Merge?", "731"), ("Merge #731 into main?", "731"),
                        ("#731 and #732 are green. Merge?", ""), ("#731 is green.\n- #732 waits.\n\nMerge?", ""),
                        ("Shall we merge main into #731?", ""), ("You asked:\n> Merge #731 now?\nStill waiting.", ""),
                        ("The bot posts:\n```\nMerge #731 now?\n```\nThat is its text.", ""),
                        ("```\nMerge #732 now?\n```\nMerge #731 now?", "731")):
        got = dl.asked_merge_of(reply)
        check(got == want, f"{reply!r} asks {got!r}, not {want!r}")
    check(logged("merge it", status, legacy=True)[0]["pr"] == "", "the later bind turned a stored order into a guess")
    check(logged("merge it", ask, legacy=True)[0]["pr"] == "731", "the later bind lost the merge that was asked")


@contextlib.contextmanager
def stop_chat(dl):
    """A project of its own with two open pull requests; the model step answers only what each case needs."""
    import datetime as dt
    from unittest.mock import patch
    import monitoring_only
    clock = [dt.datetime.now().replace(microsecond=0) - dt.timedelta(hours=1)]
    asked = []

    def model(data, timeout=0):
        asked.append(data["message"])
        said = data["message"]
        rows = [dict(action="merge", target="", target_text="", quote=said, condition="now", exclude=[])] if said == "yes" else []
        if held := re.match(r"(?:hold|don't merge) #(\d+)", said):
            rows = [dict(action="hold", target=held[1], target_text="", quote=said, condition="now", exclude=[])]
        if said.endswith("Stop all merges."):
            rows = [dict(action="hold", target="", target_text="", quote="Stop all merges.", condition="now", exclude=[])]
        return {"data": {"decisions": rows}}, False
    with tempfile.TemporaryDirectory() as tmp, patch.object(dl, "_extract", side_effect=model), patch.object(dl, "not_his", return_value=""), \
            patch.object(monitoring_only, "origin_slug", return_value="example/tooling"), \
            patch.dict(os.environ, DECISION_LEDGER_HOME=str(Path(tmp) / "keys")):  # no other case's forwarded holds speak here
        root = Path(tmp)
        (root / ".context").mkdir()

        def say(text, reply="", session="here"):
            clock[0] += dt.timedelta(minutes=1)
            with patch.dict(os.environ, DECISION_LEDGER_NOW=clock[0].isoformat()):
                dl.record(root, {"session_id": session, "prompt": text, "prior_reply": reply[-1500:], "binding_reply": reply},
                          prs=[dict(number=n, title="Banner label " + n, branch="feature/banner-" + n, head="a" * 40) for n in ("731", "732")],
                          captured=True)

        def live():
            return sorted(d["pr"] for d in dl.replay(root).values() if d["action"] == "merge" and d["status"] == "pending")

        def told(session="here"):
            return [e["line"] for e in dl.stop_notes(root, session)]
        yield root, say, live, asked, told


def test_every_standing_hold_of_his_stops_the_merge(dl):
    """29 Dec 2026: "hold #5" did not stop a merge whose checks passed, and "stop merging" held only the newest order."""
    import datetime as dt

    def free(root, number):
        return not dl.his_stop([root], "example/tooling", number)

    for word in ("stop merging", "no merging", "stop all merges", "don't merge anything", "no merges today", "hold all",
                 "hold everything", "please hold off merging", "wait, no more merges"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731", session="elsewhere")
            say("merge #732")
            say(word)
            check(live() == [], f"{word!r} left an order pending: {live()}")
            check(not any(free(root, n) for n in ("731", "732", "999")), f"{word!r} let a pull request merge")
            line = told()
            check(len(line) == 1 and line[0].startswith("held every merge"), f"{word!r}: the chat was not told: {line}")
            say("go", "Held.")  # an order a typed hold dropped for good stays dropped; the one the word alone took comes back
            want = ["731"] if dl.typed_holds(root, word) else ["731", "732"]
            check(live() == want and free(root, "999") and free(root, "732"), f"go after {word!r}: {live()}, not {want}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("stop merging")
        check(not free(root, "999"), "a stop on every merge needs an order to stand")
        say("merge #732")
        check(free(root, "732") and not free(root, "999"), "a later merge order did not end the stop for its own pull request alone")
        say("go", "Held.")
        check(free(root, "999"), "go did not lift a stop that had no order under it")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        for text in ("don't stop", "don't wait", "don't stop merging", "stop all the animations", "stop merging the two lists"):
            say(text)
            check(live() == ["731"] and free(root, "731") and free(root, "999"), f"ordinary talk held a merge: {text!r}")
        say("stop")
        check(not free(root, "731") and free(root, "999"), "a word without merging or all holds more than the newest")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("no merges today")
        later = (dt.datetime.now() + dt.timedelta(hours=26)).isoformat(timespec="seconds")
        with patch.dict(os.environ, DECISION_LEDGER_NOW=later):
            check(free(root, "999"), "a stop for today still holds the next day")
    with stop_chat(dl) as (root, say, live, asked, told):
        dl.append(root, dict(t="decision", id="waits", session="here", action="hold", target="5", target_text="", exclude=[],
                             condition="until i have walked it", quote="hold #5, i ship the other one tonight"))
        with patch.dict(os.environ, DECISION_LEDGER_NOW=(dt.datetime.now() + dt.timedelta(days=3)).isoformat(timespec="seconds")):
            check(not free(root, "5"), "a time word about other work ended a hold that has its own condition")
    for word in ("hold #5", "don't merge #5", "hold #5 until morning"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say(word)
            check(not free(root, "5") and free(root, "6"), f"{word!r} does not hold #5 alone")
            say("merge #5")
            check(free(root, "5"), f"a later merge order did not end {word!r}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("hold #5")
        say("merge #5")
        dl.append(root, {"t": "cancel", "id": next(d["id"] for d in dl.replay(root).values() if d["action"] == "merge"), "reason": "x"})
        check(not free(root, "5"), "a cancelled order still ended the hold")
    with stop_chat(dl) as (root, say, live, asked, told):
        def sent(text, **more):
            with patch.object(dl, "not_his", return_value="another agent sent this"):
                dl.record(root, {"session_id": "here", "prompt": text, **more}, prs=[], captured=True)
        for text in ("don't merge anything", "stop merging", "don't merge anything."):
            sent(text)
            check(free(root, "999"), f"words not proven his stopped every merge: {text!r}")
        sent("do not merge #6", headless=True)
        check(free(root, "6"), "a headless chat's words hold a merge")
        sent("do not merge #5")
        held = dl.his_stop([root], "example/tooling", "5")
        check(bool(held) and held.get("unproven"), f"a numbered hold in unproven words is not held and marked: {held}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("fix the banner label. Stop all merges.")
        check(not free(root, "999"), "a stop on every merge inside a longer message is not enforced")
    with stop_chat(dl) as (root, say, live, asked, told):
        row = dict(t="decision", session="here", action="hold", target_text="", condition="now", exclude=[])
        dl.append(root, dict(row, id="older", target="", supersedes=["all"], quote="hold all merges"))
        check(free(root, "999"), "an older stop-all without a number is enforced")
        check("older" in dl.old_stops(root), f"the older stop-all is not told: {dl.old_stops(root)!r}")
        dl.append(root, dict(t="decision", id="moved", session="here", action="merge", target="5", target_text="", quote="merge #5",
                             condition="now", exclude=[]))
        dl.append(root, dict(t="carry", id="moved", **{"from": "5", "to": "9"}))
        dl.append(root, dict(row, id="numbered", target="5", quote="hold #5"))
        check(not free(root, "9"), "a hold on a pull request does not follow it to its replacement")


def test_a_stop_word_that_names_nothing_holds_without_a_question(dl):
    """29 Dec 2026: after a "yes" bound an order, "hold it", "stop it", "wait" and "cancel it" left it pending."""
    import datetime as dt
    from unittest.mock import patch
    import monitoring_only
    stops = ("hold it", "stop it", "stop", "wait", "hold off", "cancel it", "stop the merge", "no don't", "don't merge it",
             "Wait, please.", "no, don't merge it for now")
    talk = ("wait, why is the button blue?", "stop using that word", "hold the phone view at 390")

    for word in stops:
        for given in (("merge #731", ""), ("yes", "Checks are green. Merge #731 now?")):
            with stop_chat(dl) as (root, say, live, asked, told):
                say(*given)
                check(live() == ["731"], f"fixture: {given[0]!r} did not order #731: {live()}")
                say(word, "Merging #731 next.")
                check(live() == [], f"{word!r} after {given[0]!r} left the order pending")
                check(dl.his_stop([root], "example/tooling", "731"), f"{word!r} after {given[0]!r}: nothing tells the guard to refuse")
                line = told()
                check(len(line) == 1 and line[0].startswith("held #731 on ") and '"merge it" lifts it' in line[0], f"the chat was not told: {line}")
                check(not told("another"), "another chat was told")

    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("merge #732")
        say("hold it")
        check(live() == ["731"], f"the newest order is not the one held: {live()}")
        say("go", "Held.")
        check(live() == ["731", "732"], f"go did not lift it: {live()}")
        say("hold it", "Ready: #731 and #732, merging both.")
        check(live() == [], f"the reply named both and one stayed: {live()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731 and #732")
        say("stop")
        check(live() == [], f"his newest order named both and one stayed: {live()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #732", session="elsewhere")
        say("merge #731")
        say("stop")
        check(live() == ["732"], f"an order of another chat was held, or this one's was not: {live()}")
        check(not dl.his_stop([root], "example/tooling", "732"), "the guard refuses another chat's order")
        say("go", "Held.", session="elsewhere")
        check(live() == ["732"], "another chat's go lifted the hold")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        for text in talk:
            before = len(asked)
            say(text)
            check(live() == ["731"], f"ordinary talk froze the order: {text!r}")
            check(len(asked) > before, f"{text!r} did not reach the model step")
            check(not dl.his_stop([root], "example/tooling", "731"), f"{text!r} stops the guard")
    for lift in ("go", "ok go on", "merge it", "continue", "Ok, go ahead."):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731")
            say("hold it")
            say(lift, "Held #731. Merge #731 now?")
            check(live() == ["731"] and not dl.his_stop([root], "example/tooling", "731"), f"{lift!r} did not lift: {live()}")
            check(dl.relay_wants(dl.replay(root)).get("731", ("",))[0] == "merge", f"{lift!r}: a worker told to hold hears nothing")
            check(len([d for d in dl.replay(root).values() if d["action"] in ("merge", "hold")]) == 1, f"{lift!r} added a row beside his order")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("hold it")
        say("don't merge #731")
        say("go", "Held.")
        check(live() == [], "go lifted a hold that was not made by a bare word")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("hold it")
        say("merge it", "Separately: merge #732 now?")
        check("731" not in live(), "his answer to another question lifted the hold")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        dl.append(root, {"t": "executed", "pr": "731"})
        say("hold it")
        check(not dl.his_stop([root], "example/tooling", "731"), "a merged pull request was held")
        check(any("#731 is already merged" in line for line in told()), f"not said that it is merged: {told()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("merge #732")
        dl.append(root, {"t": "executed", "pr": "732"})
        say("hold it")
        check(live() == [], f"a newer merged order kept the pending one free: {live()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #5")
        dl.append(root, {"t": "executed", "pr": "5"})
        say("merge #731")
        dl.append(root, {"t": "queued", "pr": "731"})
        say("hold it")
        say("stop")
        check(not any("merged" in line for line in told()), f"a second stop reported an older merge: {told()}")
        say("go", "Held.")
        check(live() == ["731"], f"a lifted order stayed marked as queued after the hold took it out: {live()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("yes", "Merge #731 now?")
        say("yes", "Merge #732 now?")
        say("hold it")
        check(live() == ["731"], f"two answers of one word were taken for one message: {live()}")
    with stop_chat(dl) as (root, say, live, asked, told):
        dl.append(root, {"t": "decision", "id": "nameless", "session": "here", "action": "merge", "target": "", "target_text": "the label work",
                         "quote": "merge the label work", "condition": "now"})
        say("wait")
        check(dl.replay(root)["nameless"]["status"] != "pending", "an order that names no PR yet can still bind")
        say("go", "Held.")
        check(dl.replay(root)["nameless"]["status"] == "pending", "go did not give it back")
    with stop_chat(dl) as (root, say, live, asked, told):  # the real prompt hook: the chat reads the line itself
        say("merge #731")
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(root), "AGENT_QUIET_CONTEXT_STATE": str(root / "digest"),
               "PATH": f"{TMP / 'bin'}:{os.environ['PATH']}", "CLAUDE_HAIKU_JUDGE_STUB": str(STUB)}
        env.pop("AGENT_DELEGATED_WORKER", None)  # a worker's hook logs nothing
        for word, line in (("hold it", "held #731 on"), ("merge it", "lifted on")):
            out = hook(env, {"cwd": str(root), "hook_event_name": "UserPromptSubmit", "prompt": word, "session_id": "here"})
            check(line in out, f"{word!r}: the prompt hook did not tell the chat: {out[-200:]!r}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        dl.capture_intake(root, {"session_id": "here", "prompt": "hold it"})
        check(dl.stop_waiting(root) == "hold it", "a stop the drain has not read yet does not hold")
        for path in (root / ".context" / "decision-intake").glob("*.json"):
            path.unlink()
        dl.capture_intake(root, {"session_id": "here", "prompt": "continue"})
        check(list((root / ".context" / "decision-intake").glob("*.json")), '"continue" was not stored for the drain')


def test_his_verb_is_never_the_name_of_the_work(dl):
    """25 Dec 2026: "merge and deploy if smaller screens ..." took a bot's later PR, because its title held the word deploy."""
    order, goal = "merge and deploy if smaller screens can access the buttons and monitor it", "prioritise this deploy to completion"
    late = dict(number="12", title="Deploy waits for the queue", branch="sre-agent/deploy-queue", head="b")
    named = dict(number="11", title="The welcome screen fits small phones", branch="fix/welcome", head="a")
    done = dict(number="13", title="Search completion in production", branch="fix/search", head="c")
    for quote in (order, goal, "merge and release to production", "deploy it to live"):
        check(dl.binding_words(quote) == [] and dl.binding_target(quote, [late, done]) == "", f"a verb or its goal named a PR: {quote}")
        check(dl.binding_target(quote, [late, named, done], "Ready: #11 fits small phones.") == "", f"a PR only mentioned took his order: {quote}")
        if quote not in (order, goal):  # those say more than the order, so he is asked
            check(dl.binding_target(quote, [late, named, done], "Merge #11 now?") == "11", f"the one PR he answered was lost: {quote}")
    check(dl.binding_target("merge the welcome screen", [late, named, done]) == "11", "a real description no longer names its PR")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        def said(uid, before):
            dl.append(root, {"t": "decision", "id": uid, "session": "s", "action": "merge", "target": "", "target_text": "", "exclude": [],
                             "condition": "now", "quote": "merge the queue fix", "supersedes": [], "open_before": before, "head": ""})
        fix = dict(number="14", title="Queue fix", branch="sre-agent/queue-fix", head="d")
        said("late0001", ["11"])
        dl.bind(root, [fix, named])
        check(dl.replay(root)["late0001"]["pr"] == "", "a PR the bot opened after he spoke took his order")
        said("open0001", ["11", "14"])
        dl.bind(root, [fix, named])
        check(dl.replay(root)["open0001"]["pr"] == "14", "a bot PR he could see is no longer found")
        dl.bind(root, [dict(fix, branch="fix/queue"), named])
        check(dl.replay(root)["late0001"]["pr"] == "14", "a worker's later PR for the work he named is no longer found")


def test_the_order_of_several_pull_requests(dl):
    """[sentence, the one read, those merged before it, "only" when it is named just as what another waits for, "unclear"]."""
    cases = [
        ("merge #7 after #6 and #5", 7, "5 6", ""), ("merge #7 after #6 and #5", 6, "", "only"), ("merge #7 when #6 and #5 are in", 7, "5 6", ""), ("merge #7 as soon as #6, #5 and #4 landed", 7, "4 5 6", ""),
        ("merge #6 first, then #7", 7, "6", ""), ("merge #6 first, then #7", 6, "", ""), ("merge #7 but first merge #6", 7, "6", ""), ("merge #7 but first merge #6", 6, "", ""),
        ("merge #7 after you merge #6", 7, "6", ""), ("merge #7 as soon as you merged #6", 7, "6", ""), ("merge #7 when we've landed #6", 7, "6", ""), ("merge #7 after the merge of #6", 7, "6", ""),
        ("merge #7 after merging #6", 7, "6", ""), ("merge #7 when done with #6", 7, "6", ""), ("merge #7, wait for #6", 7, "6", ""), ("merge #7 but not until #6 is merged", 7, "6", ""), ("merge #7 following #6", 7, "6", ""),
        ("merge 2811 after 2806 and 2808", 2811, "2806 2808", ""), ("merge PR 7 after PR 6", 7, "6", ""), ("merge o/shop#7 after https://github.com/o/shop/pull/6/files", 7, "6", ""),
        ("after #6, merge #7 and #8", 8, "6", ""), ("merge #6 and #7 first, then #8", 8, "6 7", ""), ("merge #6 and #7 first, then #8", 6, "", ""), ("merge #6 then #7 then #8", 7, "6", ""),
        ("merge #6, #7, #8 in that order", 8, "6 7", ""), ("merge #6, #7, #8 in that order", 6, "", ""), ("merge #6 and #7, but #6 before #7", 7, "6", ""), ("merge #6 and #7, but #6 before #7", 6, "", ""),
        ("merge #7 before #8", 7, "", ""), ("merge #7 before #8", 8, "", "only"), ("merge this after #6", 6, "", "only"), ("merge #7 after #6 and #8 after #7", 7, "6", ""),
        ("merge #6, #7 and #8", 7, "", ""), ("merge #7 and #8, then deploy", 7, "", ""), ("merge #7 when green and #8 when ready", 8, "", ""), ("merge #7 in order to unblock #8", 7, "", ""),
        ("when #7 is green, merge it", 7, "", ""), ("when #6 and #7 are green merge them", 7, "", ""), ("once you are done merge #7", 7, "", ""),
        ("merge #7, don't wait for #6", 7, "", ""), ("merge #7 even if #6 is not merged yet", 7, "", ""),
        ("merge #7 and #8, the small one first", 7, "", "unclear"), ("merge #7 and once it is live #8", 7, "", "unclear"), ("merge #7 once #6, #7", 7, "", "unclear"), ("merge #7 and #6 first", 7, "", "unclear"),
        ("merge #7, it needs #6", 7, "", "unclear"), ("merge #8, #7 is the last one", 8, "", "unclear"),
    ]
    for quote, number, before, more in cases:
        awaited, only, unclear = dl.merge_order(str(number), quote)
        got = (" ".join(sorted(awaited, key=int)), " ".join(["only"] * only + ["unclear"] * unclear))
        check(got == (before, more), f"merge_order({number}, {quote!r}) is {got}")
    check([n for n, *_ in dl.explicit_orders("when #7 is green, merge it")] == ["7"], "an order on its own state was lost")
    check([n for n, *_ in dl.explicit_orders("merge #7 after #6 and #5")] == ["7"], "what a merge waits for became an order")


def test_what_he_takes_back_no_lift_gives_again(dl):
    """29 Dec 2026: a retraction skipped the order "hold it" had set aside, so a later "go" made it live again."""
    for lift in ("go", "continue", "merge it"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("yes", "Merge #731 now?")
            say("hold it")
            say("I never told you to merge it")
            say(lift, "Held #731.")
            check(live() == [], f"{lift!r} gave back an order he had taken back: {live()}")


def test_a_merge_word_that_took_no_number_asks_no_follow_up(dl):
    """29 Dec 2026: "merge it" under "#731 is green and waits." stayed unbound, so a "sure" to "Merge #732 now?" was read."""
    from unittest.mock import patch

    def eager(data, timeout=0):
        return {"data": {"decisions": [dict(action="merge", target="", target_text="", quote=data["message"], condition="now", exclude=[])]}}, False
    for follow in ("sure", "do it"):
        with stop_chat(dl) as (root, say, live, asked, told), patch.object(dl, "_extract", side_effect=eager):
            say("merge it", "#731 is green and waits.")
            say(follow, "Merge #732 now?")
            check("732" not in live(), f"{follow!r} to another question ordered #732: {live()}")


def test_an_agents_go_lifts_nothing(dl):
    """29 Dec 2026: the sender was looked up for merge words and numbers alone, so an agent's "continue" ended his hold."""
    from unittest.mock import patch
    import agent_sends
    real = dl.not_his
    for word, stop in (("go", "stop"), ("continue", "stop"), ("resume merging", "stop merging")):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731")
            say(stop)
            with patch.object(dl, "not_his", real), patch.object(agent_sends, "not_his", return_value="another agent sent this"):
                say(word, "Held #731.")
            check(bool(dl.his_stop([root], "example/tooling", "731")), f"an agent's {word!r} lifted his {stop!r}")
            say(word, "Held #731.")
            check(not dl.his_stop([root], "example/tooling", "731"), f"his own {word!r} did not lift his {stop!r}")


def test_a_stop_word_with_its_reason_holds(dl):
    """29 Dec 2026: "hold it, the price looks wrong" and "pause #731" refused no merge."""
    for text in ("don't merge it, the price is wrong", "hold it, the price looks wrong", "stop it because the copy is off", "cancel that - wrong copy"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #732")
            say(text)
            check(bool(dl.his_stop([root], "example/tooling", "732")) and live() == [], f"{text!r} left #732 to merge: {live()}")
    for text in ("pause #731", "stop #731", "wait with #731", "stop PR 731, the copy is off", "halt #731 for now"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731 and #732")
            say(text)
            check(bool(dl.his_stop([root], "example/tooling", "731")) and not dl.his_stop([root], "example/tooling", "732"),
                  f"{text!r} does not hold #731 alone")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("merge #732")
        say("hold both")
        check(live() == [], f"hold both left an order: {live()}")
    for text in ("stop it, if it is red", "hold it, then merge the other one", "wait 5 minutes", "stop #731 if the build is red"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731")
            say(text)
            check(not dl.his_stop([root], "example/tooling", "731"), f"{text!r} is no plain stop and held")


def test_a_stop_holds_the_merge_the_agent_said_it_is_doing(dl):
    """29 Dec 2026: the agent said "Merging #7 now" with no order in the ledger, he typed "stop", and nothing refused the merge."""
    for word in ("stop", "hold it", "wait", "don't merge it", "cancel that"):
        for reply in ("The checks passed. Merging #7 now.", "I'm going to merge #7 (banner).",
                      "Merging [#7](https://github.com/example/tooling/pull/7) next."):
            with stop_chat(dl) as (root, say, live, asked, told):
                say(word, reply)
                check(dl.his_stop([root], "example/tooling", "7"), f"{word!r} after {reply!r} held nothing")
                check(not dl.his_stop([root], "example/tooling", "8"), f"{word!r} held a pull request the reply never named")
                check(told()[:1] and "#7" in told()[0], f"{word!r}: the chat was not told: {told()}")
                say("go", "Held.")
                check(not dl.his_stop([root], "example/tooling", "7"), f"go did not lift {word!r} after {reply!r}")
    for reply in ("I merged #7 an hour ago.", "#7 waits for review. The animation is next."):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("stop", reply)
            check(not dl.his_stop([root], "example/tooling", "7"), f"stop held a pull request after {reply!r}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("stop", "Merging #7 now.")
        check(all(dl.his_stop([root], "example/tooling", n) for n in ("7", "731")), "the announced merge or his order was left free")


def test_a_hold_that_links_another_repository_holds_it_there(dl):
    """29 Dec 2026: "don't merge <link>" typed in one project was dropped when the link was another repository's."""
    from unittest.mock import patch
    import obligations
    import merge_record
    link = "https://github.com/example/other/pull/731"
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #731")
        say("don't merge " + link)
        check(dl.his_stop([root], "example/other", "731"), "a hold with a link held nothing in the repository it links")
        check(not dl.his_stop([root], "example/tooling", "731"), "a link to another repository held this project's number")
        check(live() == ["731"], f"a hold on another repository ended this project's order: {live()}")
        check("731" not in dl.relay_wants(dl.replay(root)) or dl.relay_wants(dl.replay(root))["731"][0] != "hold",
              "another repository's hold would draft this project's pull request")
        vetoes = dl.numbered_vetoes({"event_id": "scope", "message": "hold " + link}, root)
        check([(v["target"], v.get("repo"), v.get("elsewhere")) for v in vetoes] == [("731", "example/other", True)],
              f"a standing source lost the hold with a link: {vetoes}")
        with tempfile.TemporaryDirectory() as away, patch.object(obligations, "product_inventories",
                return_value=[dict(root=str(root), repo="example/tooling", windows=[])]):
            (Path(away) / ".context").mkdir()
            said = merge_record.his_stop("example/other", "731", away)
            check("pull/731" in said, f"a hold typed in another project did not reach the merge: {said!r}")
            check(not merge_record.his_stop("example/third", "731", away), "it held a third repository's number")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("don't merge " + link + " before i tell you")
        say("merge " + link)
        check(not dl.his_stop([root], "example/other", "731"), "a later order for the link did not end the hold")


def test_a_hold_clause_with_no_number_holds_like_the_word_alone(dl):
    """29 Dec 2026: "don't merge before I tell you", "no merge yet" and "wait let me check it first" refused no merge."""
    every = ("don't merge before I tell you", "stop merging prs", "stop merging, I want to check something first", "no merge yet",
             "never merge without asking me", "don't merge any PRs yet", "hold merging until I say")
    newest = ("don't merge it yet, I want to see it first", "hold the merge until I tested it", "wait let me check it first",
              "don't merge that one before I walked it", "hold off, let me test it first")
    other = ("stop merging the two lists", "don't merge main into the branch yet", "never merge the helpers into one file",
             "wait, I meant the other button", "don't merge it?", "stop merging, merge it now")
    for text in every + newest + other:
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #731", session="elsewhere")
            say("merge #732")
            say(text)
            got = tuple(bool(dl.his_stop([root], "example/tooling", n)) for n in ("731", "732", "999"))
            want = (True, True, True) if text in every else (False, True, False) if text in newest else (False, False, False)
            check(got == want, f"{text!r} holds (#731, #732, #999) = {got}, not {want}")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #732")
        say("The banner is fine now. Don't merge it before i tell you.")
        check(dl.his_stop([root], "example/tooling", "732") and not dl.his_stop([root], "example/tooling", "999"),
              "a hold clause in a longer message did not hold the order alone")


def test_a_merge_order_behind_a_stop_word_is_not_a_hold(dl):
    """29 Dec 2026: "wait for CI then merge #7", "stop the bot, merge #7" and "don't wait, merge #7" held #7 against its own order."""
    for text in ("wait for CI then merge #7", "stop the bot, merge #7", "don't wait, merge #7", "don't hold #7, merge it",
                 "don't stop, just merge #7"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say(text)
            check(not dl.his_stop([root], "example/tooling", "7") and live() == [],  # without a passed check it waits, as before
                  f"{text!r}: a passed check must merge #7, and nothing else may: {live()}")
    for text in ("hold #7, merge #8", "merge #7, no wait don't merge #7", "don't merge #7, merge it later", "don't merge #7",
                 "merge #7 and #8. don't merge #7 yet", "merge #7. If the other build is red, don't merge it"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say(text)
            check(dl.his_stop([root], "example/tooling", "7"), f"{text!r} left #7 free")
            check("merge #8" not in text or not dl.his_stop([root], "example/tooling", "8"), f"{text!r} held #8")
    with stop_chat(dl) as (root, say, live, asked, told):
        line = "wait for CI then merge #7"
        dl._log_extracted(root, "here", line, {"data": {"decisions": [dict(action="hold", target="7", quote=line, condition="now")]}},
                          [], set(), False, False)
        check(not dl.his_stop([root], "example/tooling", "7"), "the model's reading held a pull request the same line orders")


def test_a_hold_until_the_checks_pass_is_met_by_the_passed_check(dl):
    """29 Dec 2026: "don't merge before CI is green" still refused the merge after its checks had passed."""
    for text in ("merge #7, but don't merge before CI is green", "merge #7 but don't merge until the checks are green",
                 "don't merge #7 before the tests pass", "don't merge until the checks are green", "stop merging until CI is green",
                 "hold the merge until the checks pass"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #7")
            say(text)
            check(not dl.his_stop([root], "example/tooling", "7"), f"{text!r} held a merge its passed check frees: {live()}")
    for text in ("don't merge until i tested it", "don't merge #7 until CI is green and i have walked it",
                 "don't merge #7 before i test it", "don't merge until you have my ok", "do not merge #7 unless it's green"):
        with stop_chat(dl) as (root, say, live, asked, told):
            say("merge #7")
            say(text)
            check(dl.his_stop([root], "example/tooling", "7") or "7" not in live(), f"{text!r} left the order to go ahead")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #7")
        say("don't merge #8 before #7")
        check(dl.his_stop([root], "example/tooling", "8") and not dl.his_stop([root], "example/tooling", "7"),
              "an order of two merges held the one that goes first")


def test_go_lifts_a_hold_only_when_no_other_question_waits(dl):
    """29 Dec 2026: a "go" that answered "shall I refactor?" also lifted his hold."""
    def held(root, number="732"):
        return bool(dl.his_stop([root], "example/tooling", number))
    for word in ("go", "continue"):
        for reply in ("The banner is fixed. Want me to refactor the card too?", "Reply go and I'll start the refactor.", "",
                      "The form is half done.", "Shall I merge the two lists in the form?", "Held #732. Want me to refactor the card too?"):
            with stop_chat(dl) as (root, say, live, asked, told):
                say("merge #732")
                say("stop")
                say(word, reply)
                check(held(root), f"{word!r} answering {reply!r} lifted his hold")
        for reply in ("Held #732.", "The merge is on hold.", "Merge #732 now?", "Shall I resume merging the pull requests?", "Is #732 still waiting?"):
            with stop_chat(dl) as (root, say, live, asked, told):
                say("merge #732")
                say("stop")
                say(word, reply)
                check(not held(root), f"{word!r} after {reply!r} did not lift his hold")
    with stop_chat(dl) as (root, say, live, asked, told):
        say("merge #732")
        say("stop")
        say("merge it", "Want me to refactor the card too?")
        check(not held(root), "\"merge it\" did not lift his hold")
    for lift in ("you can merge again", "resume merging", "ok resume merges now"):
        for stop in ("stop merging", "The banner is fine. Stop all merges."):
            with stop_chat(dl) as (root, say, live, asked, told):
                say("merge #732")
                say("hold #5")
                say(stop)
                check(held(root, "999"), f"{stop!r} did not stop every merge")
                say(lift, "Want me to refactor the card too?")
                check(not held(root, "999"), f"{lift!r} did not lift {stop!r}")
                check(held(root, "5"), f"{lift!r} lifted the hold on one pull request")


def test_a_stop_on_every_merge_takes_armed_auto_merges_out(dl):
    """29 Dec 2026: "stop merging" with no order in the ledger left GitHub's armed auto-merges to run."""
    from unittest.mock import patch
    import monitoring_only
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="owner/repo"), \
            patch.object(dl, "relay_machines", return_value=[]), patch.object(dl, "_owner", return_value=""), \
            patch.object(dl, "armed_merges", return_value=["7", "9"]) as armed, patch.object(dl, "_set_draft", return_value=True) as draft:
        root = Path(tmp)
        (root / ".context").mkdir()
        def add(ident, action, target, **more):
            dl.append(root, dict(t="decision", id=ident, action=action, target=target, quote=more.pop("quote", f"{action} #{target}"),
                                 ts=dl.now(), session="s", **more))
        def calls():
            made = sorted((c.args[1], c.args[3]) for c in draft.call_args_list)
            draft.reset_mock()
            return made
        dl.sync(root)
        check(not armed.called and not calls(), "GitHub was asked with no stop standing")
        add("m1", "merge", "1")
        dl.sync(root)
        draft.reset_mock()
        add("all", "hold", "", quote="stop merging", every=True, kind="bare-stop", stop="s1", target_text="")
        add("m9", "merge", "9")
        dl.sync(root)
        check(("7", True) in calls(), "an armed auto-merge stayed armed under a stop on every merge")
        dl.sync(root)
        check(not calls(), "a held pull request was drafted again")
        dl.append(root, {"t": "lift", "stop": "s1", "session": "s"})
        dl.sync(root)
        check(calls() == [("7", False)], "the lift did not make it ready again")


def test_a_typed_hold_no_drain_has_read_refuses_the_merge(dl):
    """29 Dec 2026: "don't merge #7" sat in the intake while the merge of #7 passed; only a bare word was looked for there."""
    from unittest.mock import patch
    import monitoring_only
    import merge_record
    with tempfile.TemporaryDirectory() as tmp, patch.object(monitoring_only, "origin_slug", return_value="example/tooling"):
        root = Path(tmp).resolve()
        folder = root / ".context" / "decision-intake"
        folder.mkdir(parents=True)

        def waiting(prompt, number="7"):
            receipt = dict(id="one", root=str(root), prompt=prompt, headless=False)
            (folder / "one.json").write_text(json.dumps(dict(receipt, sig=dl._sig(receipt))))
            return merge_record.his_stop("example/tooling", number, str(root))
        for text in ("don't merge #7", "the banner is fine. don't merge #7 until i have walked it", "don't merge #7 before i tell you",
                     "stop", "don't merge before I tell you"):
            check(waiting(text), f"a waiting {text!r} let the merge through")
        check(not waiting("don't merge #7", "8"), "a waiting hold on #7 held #8")
        check(not waiting("don't merge https://github.com/example/other/pull/7"), "a waiting hold on another repository held ours")
        for text in ("[from t1] don't merge #7", "<hc from=\"t1\">stop merging</hc>", "[from t1] stop"):
            check(not waiting(text), f"an agent's labelled text held a merge: {text!r}")


def main() -> int:
    env = setup()
    sys.path.insert(0, str(ROOT / "bin"))
    import decision_ledger as dl
    test_an_unpinned_class_lookup_does_no_login_or_journal_read(dl)
    test_an_empty_git_folder_is_no_checkout(dl)
    test_the_order_of_several_pull_requests(dl)
    test_each_number_takes_the_word_beside_it(dl)
    test_words_nobody_could_read_are_no_hold_of_his(dl)
    test_a_wait_reaches_every_machine_and_is_read_again(dl)
    test_no_receipt_is_left_without_a_reader(dl)
    test_a_message_goes_only_after_it_was_read(dl)
    test_a_yes_without_details_is_no_reading(dl)
    test_a_hold_and_an_order_stand_at_their_real_moments(dl)
    test_a_time_nobody_can_tell_waits_and_is_one_question(dl)
    test_words_behind_an_order_put_it_off(dl)
    test_a_bare_number_is_told_to_be_no_order(dl)
    test_a_no_beside_another_number_holds_the_order_unread(dl)
    test_an_asked_wait_ends_when_the_model_is_back(dl)
    test_any_message_after_an_order_holds_it_until_it_is_read(dl)
    test_words_read_late_never_beat_his_newer_ones(dl)
    test_a_time_beside_a_merge_is_a_not_before(dl)
    test_the_worker_hears_a_time_and_hears_again_when_it_is_there(dl)
    test_another_one_instead_holds_the_first(dl)
    test_a_go_after_a_no_leaves_the_hold_and_names_the_way_out(dl)
    test_the_asking_about_a_wait_ends(dl)
    test_his_later_word_wins_over_a_late_answer(dl)
    test_a_plain_no_after_an_order_holds_it_until_it_is_read(dl)
    rules_answer(dl)
    test_a_headless_chat_orders_nothing(dl)
    grounded_binding_and_withdrawal_cases(dl)

    # 1. record while PR B does not exist yet; A is open
    prs((A, "Older unrelated work", "abc-9-older"))
    stub({"decision-extract:" + M1: decision("merge", M1),
          "decision-extract:" + M2: decision("merge", M2, text="untrusted paraphrase", exclude=[A]),
          "decision-extract:" + M3: decision("merge", M3, text="untrusted paraphrase", exclude=[A]),
          "decision-bind": {"ok": True, "reason": "match", "data": {"pr": B}}})
    for m in (M1, M2, M3):
        out = prompt(env, m)
        check("Logged decision" not in out, "a decision with no PR was surfaced as ready before its PR exists")
    state = dl.replay(PROJECT)
    check(len(state) == 3 and all(not d["pr"] for d in state.values()), "decisions were not logged unbound")
    check((PROJECT / ".context" / "decisions.jsonl").exists(), "decisions.jsonl was not written")

    # 2. Stop does no ledger work; the next prompt binds PR B and receives its context.
    prs((A, "Older unrelated work", "abc-9-older"), (B, "Banner label controls", "feature/banner-label"))
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check(not out, f"Stop visibly acknowledged the bound merge: {out[:200]}")
    context=json.loads(prompt(env,"thanks"))["hookSpecificOutput"]
    check(context["hookEventName"]=="UserPromptSubmit" and f"merge {B}" in context["additionalContext"],
          "fresh bound order missing from quiet prompt context")
    check(hook(env, {"hook_event_name": "Stop", "session_id": "s1"}) == "", "Stop blocked twice for one decision")
    state = dl.replay(PROJECT)
    check({d["pr"] for d in state.values() if d["pr"]} == {B}, "a decision was bound to something other than the new PR")

    # An outside queue operation has no local Bash receipt. The existing list snapshot proves its head.
    head='a'*40
    node=dict(state='OPEN',headRefOid=head,mergeQueueEntry={'id':'entry'})
    from unittest.mock import patch
    page={'data':{'repository':{'pullRequests':{'nodes':[{**node,'number':2336}]}}}}
    with patch.object(dl.subprocess,'run',return_value=subprocess.CompletedProcess([],0,json.dumps(page))) as calls:
        inventory=dl.open_prs(PROJECT)
        check(calls.call_count==1 and inventory[0]['head']==head and
              dl.platform_queue_wait(inventory[0]['queue'],head),'queue inventory required a per-PR probe')
    for fact, expected in ((node,True),({**node,'state':'CLOSED'},False),({**node,'headRefOid':'b'*40},False),
                           ({**node,'mergeQueueEntry':None,'autoMergeRequest':{'enabledAt':'now'}},True)):
        check(dl.platform_queue_wait(fact,head)==expected, 'queue fact missed head or platform state')
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        order=dict(t='decision',id='o2336',target='2336',action='merge',session='fixture',
                   head=head,quote='merge #2336',condition='when_ready')
        dl.append(root,order)
        dl.observed_queue(root,[{'number':'2336','queue':node}],'fixture')
        check(dl.replay(root)['o2336']['status']=='queued' and not dl.ready(root,'fixture'),
              'platform-armed order still asked to queue')
        dl.append(root,dict(t='decision',id='hold2336',target='2336',action='hold'))
        check(dl.replay(root)['o2336']['status']=='superseded','later hold did not supersede platform wait')

    # 3b. relay: the merge Simon typed in the Orchestrator reaches a worker (another session, another machine)
    # as a verified token, never as relayed text (2026-12-03: an order repeated 4 times across machines).
    dl.append(PROJECT, dict(t="decision", id="named-relay-fixture", action="merge", target=B, kind="explicit",
                           quote="merge #" + B, condition="when_ready", session="s1"))
    pending = [d for d in dl.replay(PROJECT).values() if d["id"] == "named-relay-fixture"]
    check(bool(pending), "no pending merge bound to B to relay")
    if pending:
        token = dl.forward(PROJECT, pending[0]["id"], "o/r")
        dl.receive(dict(token))
        legacy = dict(token, id="scoped-relay", pr="2257", quote="merge those SRE bot fixes")
        legacy["sig"] = dl._relay_sig(legacy)
        dl.receive(legacy)
        check(dl.relayed_for("2257","o/r") is None and not dl.order_quote(PROJECT,"scoped-relay"),
              "a signed class-only relay became a finite grant or evidence waiver")
        check(dl.relayed_for(B, "o/r") is not None, "a received relay for B was not found")
        check(dl.relayed_for(B, "other/repo") is None, "a relay for another repo matched")
        bad = dict(token, pr=A)
        try:
            dl.receive(bad)
            check(False, "a tampered relay token was received")
        except SystemExit:
            pass
        expired = dict(token, expires="2000-01-01T00:00:00+00:00")
        expired["sig"] = dl._relay_sig(expired)
        try:
            dl.receive(expired)
            check(False, "an expired relay token was received")
        except SystemExit:
            pass
        hold = dict(token, action="hold", ts="2999-01-01T00:00:00+00:00", expires="2999-01-02T00:00:00+00:00")
        hold["sig"] = dl._relay_sig(hold)
        dl.receive(hold)
        check(dl.relayed_for(B, "o/r") is None, "a newer relayed hold did not supersede the relayed merge")

    # 4. a forged line (bad signature) is ignored
    with open(PROJECT / ".context" / "decisions.jsonl", "a") as f:
        f.write(json.dumps({"t": "decision", "id": "forged", "action": "merge", "target": A, "quote": M1,
                            "ts": "x", "sig": "00"}) + "\n")
    check("forged" not in dl.replay(PROJECT), "a line with a bad signature was replayed")

    # 5. a later hold supersedes; a merge run marks executed
    stub({"decision-extract:hold": decision("hold", "hold off merging", supersedes=["all"])})
    prompt(env, "hold off merging for now")
    check(prompt(env, "wait") == "", "a superseded decision was surfaced")

    # 6. executed after the merge runs
    prs((B, "Banner label controls", "feature/banner-label"))
    stub({"decision-extract:merge it": decision("merge", "merge it", target=B, condition="now"), "decision-extract": {"ok": False, "reason": "none", "data": {"decisions": []}}})
    check(f"#{B}" in replied(env, "yes merge it", f"PR #{B} is ready. Merge #{B} now?"), "a new bound merge was not delivered quietly")
    check(not prompt(env,"ok go"), "an unchanged merge reminder repeated on the next prompt")
    other = hook(env, {"hook_event_name": "UserPromptSubmit", "prompt": "ok im stepping away so ensure all gets done "
                       "and ready for me to do the final human review tomorrow", "session_id": "s2"})
    check("Logged decision" not in other, f"another session's prompt surfaced this session's merge: {other[:160]}")
    check(hook(env, {"hook_event_name": "Stop", "session_id": "s2"}) == "", "another session's Stop blocked on it")
    hook(env, {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": f"gh pr merge {B} --squash"}})
    # A merge run only QUEUES: the order stands until GitHub reports the PR merged (2026-12-07: #1877 and #1778,
    # ordered three times each, were spent by queue runs the merge queue then ejected).
    check(prompt(env, "ok go") == "" and any(d["status"] == "queued" for d in dl.replay(PROJECT).values()),
          "a merge run did not mark the decision queued")
    queue_gh(env, "OPEN", queued=False)
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check(not out,"Stop blocked on a requeue reminder")
    out = prompt(env,"thanks")
    check("left the merge queue" in out and f"#{B}" in out,
          f"an ejected merge was not surfaced for a re-queue: {out[:200]}")
    check(any(d["status"] == "pending" and d.get("ejected") for d in dl.replay(PROJECT).values()),
          "an ejected merge did not go back to pending")
    hook(env, {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": f"gh pr merge {B} --squash"}})
    queue_gh(env, "OPEN", queued=True)
    check('"block"' not in hook(env, {"hook_event_name": "Stop", "session_id": "s1"}), "a merge still queued was surfaced")
    queue_gh(env, "MERGED")
    hook(env, {"hook_event_name": "SessionStart", "session_id": "s1"})
    check(any(d["status"] == "executed" and d["pr"] == B for d in dl.replay(PROJECT).values()),
          "a merged PR's order was not marked executed")
    (TMP / "bin" / "gh").write_text(f"#!/bin/sh\ncat {PRS}\n")

    # 7. prefilter and fail-open
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    stub({"decision-extract": decision("merge", "looks fine", target="1")})
    prompt(env, "thanks, looks fine to me")
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before, "a message with no decision word reached the extractor")
    stub({"decision-extract": "error"})
    prompt(env, "ship #77 please")
    check(decision_lines() == decision_lines(text=before), "an extraction error logged a decision")
    check(decision_lines("unextracted") != decision_lines("unextracted", text=before),
          "an extraction error on a merge-verb message was not kept for a retry")
    stub({"decision-extract": decision("merge", "not in the message", target="77")})
    prompt(env, "ship #77 please")
    hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check(decision_lines() == decision_lines(text=before), "a quote absent from the typed message was logged")

    # 7b. a bare explicit order is logged with no model step, one decision per PR it names, and a conditional one as
    # such (2026-12-07: "merge #1848 #1649 #1857 #1903 #1778 #1729", "merge if ready <url>" and "when you're done,
    # merge this in" were never logged, and two of those orders were never carried out).
    stub({"decision-extract": "error"})
    prompt(env, "merge #1848 #1649 #1857")
    prompt(env, "merge if ready https://github.com/o/r/pull/1595")
    stub({"decision-extract": {"ok": True, "reason": "", "data": {"decisions": [], "numbers": [{"n": "1656", "verdict": "order", "words": "when you're done, merge this in"}]}}})
    prompt(env, "1656 Add the logging to the other paywalls. And when you're done, merge this in.")  # words beside it: the model reads it
    stub({"decision-extract": "error"})
    got = {d["pr"]: d["condition"] for d in dl.replay(PROJECT).values() if d.get("kind") == "explicit" and d["id"] != "named-relay-fixture"}
    check(got == {"1848": "now", "1649": "now", "1857": "now", "1595": "when_ready", "1656": "when_ready"},
          f"explicit orders were not logged one per PR with their condition: {got}")
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    for text in ("can you merge #1712?", "make #1712 merge ready", "merge main into #1712"):
        prompt(env, text)
    check(decision_lines() == decision_lines(text=before),
          "a question or a non-order was logged as an explicit order")
    prompt(env, "don't merge #1712")  # the model step is down: the hold is logged, never an order
    check([(d["action"], d.get("kind")) for d in dl.replay(PROJECT).values() if d["pr"] == "1712"] == [("hold", "typed-hold")],
          "a negation was logged as an explicit order, or its hold was lost")

    # 8. a question and a verb-less fragment are never orders; plain orders still are (2026-12-03: #1712 got a
    # merge logged from "does it match the other 2 tabs or should we go harder? ... ie the spacing")
    Q = "does it match the other 2 tabs or should we go harder? ... ie the spacing"
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    (PROJECT / ".context" / "decisions-prev.json").write_text('{"merge": false}')
    stub({"decision-extract": decision("merge", "ie the spacing", target="1712")})
    prompt(env, Q)
    stub({"decision-extract": decision("merge", "should we go harder?", target="1712")})
    prompt(env, Q)
    check(decision_lines() == decision_lines(text=before),
          "a question or a verb-less fragment was logged as a merge order")
    check(dl.keep("merge both", {"action": "merge", "quote": "merge both"}, False), "'merge both' was not kept")
    check(dl.keep("merge #1712", {"action": "merge", "quote": "merge #1712"}, False), "'merge #1712' was not kept")
    check(dl.keep("no not 1528, the one you are working on now",
                  {"action": "merge", "quote": "no not 1528, the one you are working on now"}, True),
          "a clarification right after a merge order was dropped")
    check(not dl.keep("can you merge #1712?", {"action": "merge", "quote": "merge #1712"}, False),
          "a merge asked as a question was kept")

    # 8b. bare assent is a merge only inside a merge exchange (2026-12-05: a coordinator's recording order "Go ahead:
    # #1298 base, then the #1647, #1298 and #1605 heads" armed a #1298 merge the commit guard would honour)
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    (PROJECT / ".context" / "decisions-prev.json").write_text('{"merge": false}')
    stub({"decision-extract": decision("merge", "Go ahead: #1298 base", target="1298", condition="now")})
    prompt(env, "the stack slot is free. Go ahead: #1298 base, then the #1647, #1298 and #1605 heads.")
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before,
          "a 'go ahead' with no merge word outside a merge exchange was logged as a merge")
    check(not dl.keep("go ahead", {"action": "merge", "quote": "go ahead"}, False, False),
          "bare assent with no merge exchange was kept")
    check(dl.keep("go ahead", {"action": "merge", "quote": "go ahead"}, False, True),
          "'go ahead' answering a merge question was dropped")
    check(dl.keep("ok when you're done auto merge", {"action": "merge", "quote": "ok when you're done auto merge"}, False),
          "'auto merge' order was dropped")
    # 2026-12-19 and 2026-12-21: both logged as merge orders on #2415 though neither orders a merge.
    skill_ask = ("I want to see an example of this running on prod and include screenshots ie "
                 "/sk:ship-full-detailed-workflow https://github.com/o/r/pull/2415")
    for text in ("No main merge, no merge.", skill_ask):
        check(not dl.keep(text, {"action": "merge", "quote": text}, True, True),
              f"void merge words logged as an order: {text[:40]!r}")
    for text in ("merge https://github.com/o/r/pull/2402", "merge 2443 now", "go ahead with the merge",
                 "no regressions then merge #12", "ok ship it"):
        check(dl.keep(text, {"action": "merge", "quote": text}, False), f"real merge order dropped: {text!r}")
    check(bool(dl.MERGE_QUESTION.search("All checks green. Merge #1712 now?"))
          and not dl.MERGE_QUESTION.search("No merges. The stack is freed; ping me when free?"),
          "MERGE_QUESTION misread a merge question or a status line")

    # 9. only Simon's typed text orders (2026-12-03: a worker's hc report "Merge order: merge #1634" was logged)
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    stub({"decision-extract": decision("merge", "merge #1634", target="1634", condition="now")})
    prompt(env, '<hc from="t5 finish-1634">Merge order: merge #1634, then #1643</hc>')
    prompt(env, "<pasted_content id=\"x\">merge #1634</pasted_content>")
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before,
          "an hc relay or pasted content logged an order")
    check(dl.typed_only('<hc from="t1">merge #9</hc> merge #1634 please') == "merge #1634 please",
          "typed_only did not keep Simon's own words beside a relay")

    # 10. a merged PR's order is retired: no longer pending, so no longer announced
    stub({"decision-extract": decision("merge", "merge #4242", target="4242", condition="now")})
    prompt(env, "merge #4242")
    check(any(d["pr"] == "4242" and d["status"] == "pending" for d in dl.replay(PROJECT).values()), "order for 4242 not logged")
    gh_view = TMP / "bin" / "gh"
    gh_view.write_text(f"#!/bin/sh\ncase \"$2\" in view) echo '{{\"state\": \"MERGED\"}}';; *) cat {PRS};; esac\n")
    old_path = os.environ['PATH']
    os.environ['PATH'] = f"{TMP / 'bin'}:{old_path}"
    reaped, real_reap = [], dl.reap
    dl.reap = lambda root, pr: reaped.append(pr)
    dl.retire(PROJECT, set())
    dl.reap = real_reap
    os.environ['PATH'] = old_path
    check("4242" in reaped, f"a PR read MERGED did not start the cleanup of its worktree and worker: {reaped}")
    check(not any(d["pr"] == "4242" and d["status"] == "pending" for d in dl.replay(PROJECT).values()),
          "a merged PR's order is still pending (announced on every prompt)")
    gh_view.write_text(f"#!/bin/sh\ncat {PRS}\n")

    supersession(dl)


    deferred_intake_cases(dl)
    finish_line(env, dl)
    order_binding(env, dl)
    order_quote(env, dl)
    order_survives_timeouts(env, dl)
    merge_orders_not_lost(env, dl)

    # 11. a reply Simon pasted back is not his order (2026-12-08: five merge orders logged from the coordinator's own
    # sentence, pasted with a new question under it); his own short order typed after it still logs.
    said = ("#1830, #1834, #1833, #1728 and #1655 pass their final check with your waiver quoted word for word, "
            "then merge once their checks pass.")
    tpath = TMP / "pasted-transcript.jsonl"
    tpath.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                                   "content": [{"type": "text", "text": "Status:\n" + said}]}}) + "\n")
    stub({"decision-extract": "error"})
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    hook(env, {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "transcript_path": str(tpath),
               "prompt": said + "\n\nwhy does #1728 need a waiver at all?"})
    check(decision_lines() == decision_lines(text=before), "a pasted assistant reply logged merge orders")
    hook(env, {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "transcript_path": str(tpath),
               "prompt": "merge #1830"})
    check(any(d["pr"] == "1830" and d.get("kind") == "explicit" for d in dl.replay(PROJECT).values()),
          "his own 'merge #1830' after the paste was not logged")
    test_a_leaning_is_his_word_and_his_question_the_only_condition(dl)
    test_a_report_on_merged_work_holds_nothing_and_unclear_wording_still_holds(dl)
    test_an_unreadable_history_grants_nothing(dl)
    hold_binding_cases(dl)
    test_a_word_about_all_he_asked_is_no_merge_order(dl)
    test_a_typed_hold_always_wins_and_agent_text_orders_nothing(dl)
    test_worker_role_envelopes_never_supply_own_words(dl)
    test_an_unnamed_merge_order_lapses_after_a_day(dl)
    test_every_clear_merge_word_gets_a_row(dl)
    test_a_merge_word_with_a_condition_is_stored_with_it_and_told_as_conditional(dl)
    test_an_order_and_its_link_in_two_messages_are_one_order(dl)
    test_the_order_numbers_count_what_he_typed(dl)
    test_each_order_and_hold_reaches_the_worker_machines_once(dl)
    test_a_relay_uses_the_name_hc_knows(dl)
    test_a_failed_sync_never_reaches_the_prompt(dl)
    test_an_order_nobody_holds_reaches_the_lead_and_is_tried_again(dl)
    test_a_hold_reads_a_number_as_loosely_as_an_order(dl)
    test_a_pasted_line_that_does_not_count_is_said_in_the_chat(dl)
    test_his_words_in_a_workers_chat_reach_its_parent_and_order_nothing(dl)
    test_a_merge_closes_the_prs_it_replaced(dl)
    test_one_bad_number_stops_no_other_close(dl)
    test_a_workers_merge_is_closed_from_home(dl)
    test_a_merge_made_in_another_clone_is_closed_from_home(dl)
    test_a_failed_closure_never_reaches_the_merge(dl)
    test_his_verb_is_never_the_name_of_the_work(dl)
    test_it_with_no_pr_binds_only_to_the_one_merge_just_asked(dl)
    test_a_stop_word_that_names_nothing_holds_without_a_question(dl)
    test_every_standing_hold_of_his_stops_the_merge(dl)
    test_a_typed_hold_no_drain_has_read_refuses_the_merge(dl)
    test_a_stop_on_every_merge_takes_armed_auto_merges_out(dl)
    test_go_lifts_a_hold_only_when_no_other_question_waits(dl)
    test_a_hold_until_the_checks_pass_is_met_by_the_passed_check(dl)
    test_a_merge_order_behind_a_stop_word_is_not_a_hold(dl)
    test_a_hold_clause_with_no_number_holds_like_the_word_alone(dl)
    test_a_hold_that_links_another_repository_holds_it_there(dl)
    test_a_stop_holds_the_merge_the_agent_said_it_is_doing(dl)
    test_what_he_takes_back_no_lift_gives_again(dl)
    test_a_merge_word_that_took_no_number_asks_no_follow_up(dl)
    test_an_agents_go_lifts_nothing(dl)
    test_a_stop_word_with_its_reason_holds(dl)
    standing_cases(dl)
    standing_relay_cases(dl)
    print(f"decision_ledger: {'FAIL (%d failures)' % len(FAILURES) if FAILURES else 'PASS (0 failures)'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
