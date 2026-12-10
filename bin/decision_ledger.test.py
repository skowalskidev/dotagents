#!/usr/bin/env python3
"""Pins bin/decision_ledger.py and the merge guard's use of it. The first case replays the 28 Nov 2026
incident with generic names: "when you're done, auto merge" typed while the PR did not exist, "not A, the
one you're working on now", "ie the new rule after the split"; the PR B opened later. The order binds to B,
the guard allows B and denies A, a later hold blocks, and the ledger survives a restart (each hook call is a
new process). No model call: the Haiku step runs on CLAUDE_HAIKU_JUDGE_STUB."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "bin" / "decision_ledger.py"
FAILURES: list = []
TMP = Path(tempfile.mkdtemp(prefix="decision-ledger-"))
PROJECT = TMP / "project"
STUB = TMP / "stub.json"
PRS = TMP / "prs.json"
M1 = "ok when you are done auto merge"
M2 = "no not 1528, the one you are working on now"
M3 = "ie the new rule after we changed to the split"
A, B = "1528", "1556"


def check(ok: bool, msg: str) -> None:
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def setup() -> dict:
    (TMP / "bin").mkdir()
    gh = TMP / "bin" / "gh"
    gh.write_text(f"#!/bin/sh\ncat {PRS}\n")
    gh.chmod(0o755)
    PROJECT.mkdir()
    env = {**os.environ, "PATH": f"{TMP / 'bin'}:{os.environ['PATH']}", "CLAUDE_HAIKU_JUDGE": "on",
           "CLAUDE_HAIKU_JUDGE_STUB": str(STUB), "CLAUDE_HAIKU_JUDGE_HOME": str(TMP / "hj"),
           "DECISION_LEDGER_HOME": str(TMP / "state"), "CLAUDE_PROJECT_DIR": str(PROJECT)}
    env.pop("AGENT_DELEGATED_WORKER", None)
    os.environ.update({k: v for k, v in env.items() if k.startswith(("CLAUDE_", "DECISION_"))})
    return env


def decision_lines(kind: str = "decision", text: str | None = None) -> list:
    """The ledger's lines of one record kind (all of them when text is None: the file now)."""
    text = (PROJECT / ".context" / "decisions.jsonl").read_text() if text is None else text
    return [line for line in text.splitlines() if f'"t": "{kind}"' in line]

def prs(*rows) -> None:
    PRS.write_text(json.dumps([{"number": int(n), "title": t, "headRefName": b} for n, t, b in rows]))


def stub(table: dict) -> None:
    STUB.write_text(json.dumps(table))


def hook(env: dict, payload: dict) -> str:
    r = subprocess.run([sys.executable, str(ENGINE), "hook"], input=json.dumps({"cwd": str(PROJECT), **payload}),
                       capture_output=True, text=True, env=env, timeout=30)
    check(r.returncode == 0, f"hook exits 0 (got {r.returncode}: {r.stderr[-200:]})")
    return r.stdout


def prompt(env: dict, text: str) -> str:
    return hook(env, {"hook_event_name": "UserPromptSubmit", "prompt": text, "session_id": "s1"})


def decision(action, quote, target="", text="", exclude=(), condition="when_done", supersedes=()):
    return {"ok": True, "reason": "decision", "data": {"decisions": [{
        "action": action, "target": target, "target_text": text, "exclude": list(exclude), "condition": condition,
        "quote": quote, "supersedes": list(supersedes)}]}}


def load_guard():
    spec = importlib.util.spec_from_file_location("guard_for_decisions", ROOT / "hooks" / "git-commit-guard.py")
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    g.HOOK_STARTED = time.monotonic()
    return g


FL_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["pr", "view"]:
    print(json.dumps({"state": os.environ.get("FL_ORIGINAL_STATE", "MERGED")}))
elif a[:2] == ["pr", "list"]:
    print(json.dumps([{"number": int(n)} for n in os.environ.get("FL_MERGED", "").split()]))
else:
    sys.exit(1)
'''


QUEUE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["pr", "view"]:
    print(json.dumps({"state": os.environ["Q_STATE"], "url": "https://github.com/o/r/pull/" + a[2]}))
elif a[:2] == ["api", "graphql"]:
    entry = {"state": "QUEUED"} if os.environ.get("Q_QUEUED") == "1" else None
    node = {"state": os.environ["Q_STATE"], "mergeQueueEntry": entry}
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
    check(dl.decision_for(PROJECT, "1923", ["merge v"], {"title": "Fix A", "headRefName": "a"}) is None,
          "the guard read 'merge v' as an order for #1923")
    # Today's exact sequence: the old engine bound a2195b01 to #1923 (line 309), then Simon typed the retraction.
    # It cancels that inferred order and leaves an explicit "merge #1809" he typed standing.
    dl.append(PROJECT, {"t": "bind", "id": "bare0001", "pr": "1923"})
    dl.append(PROJECT, {"t": "decision", "id": "exp01809", "session": "s1", "action": "merge", "kind": "explicit",
                        "target": "1809", "target_text": "", "exclude": [], "condition": "now", "quote": "merge #1809",
                        "supersedes": [], "open_before": ["1809"], "head": ""})
    stub({"decision-extract": "error"})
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
    binds = (PROJECT / ".context" / "decisions.jsonl").read_text().count('"t": "bind"')
    got = dl.decision_for(PROJECT, "1350", ["merge #1350", "merge the docs fix when green"],
                          {"title": "Docs fix", "headRefName": "docs"}, bind_ok=False)
    check(bool(got) and got["id"] == "num00001", "the numbered order for #1350 was not found")
    dl.decision_for(PROJECT, "1350", ["merge #1350", "merge the docs fix when green"],
                    {"title": "Docs fix", "headRefName": "docs"})
    check((PROJECT / ".context" / "decisions.jsonl").read_text().count('"t": "bind"') == binds,
          "finding a numbered order ran the decision-bind model step first")
    check(dl.explicit_orders("merge #1785 If it makes the interface consistent, and it, was a legitimate regression, "
                             "and it was not intentional.") == [("1785", "merge #1785 If it makes the interface "
                             "consistent, and it, was a legitimate regression, and it was not intentional.", True)],
          "an order with conditions beyond the bar was logged as unconditional")
    # #1924: a merge run the guard refused never queued: no "left the merge queue" demand.
    run_merge = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_input": {"command": "gh pr " + "merge 1350 --squash"}}
    hook(env, run_merge)
    queue_gh(env, "OPEN", timeline=[])
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check("left the merge queue" not in out, f"a merge that never queued was surfaced as an ejection: {out[:160]}")
    check(dl.replay(PROJECT)["num00001"]["status"] == "pending" and not dl.replay(PROJECT)["num00001"].get("ejected"),
          "a never-queued merge did not return to pending without an ejection")
    # #1350 re-armed: auto-merge set with no queue entry yet is still queued.
    hook(env, run_merge)
    queue_gh(env, "OPEN", auto=True)
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check("left the merge queue" not in out and dl.replay(PROJECT)["num00001"]["status"] == "queued",
          f"an armed auto-merge was read as an ejection: {out[:160]}")
    # A real ejection still asks for the re-queue once: added to the queue after the run, then out of it.
    queue_gh(env, "OPEN", timeline=["2999-01-01T00:00:00Z"])
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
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
    r = subprocess.run([sys.executable, str(ENGINE), "hook"], capture_output=True, text=True, env=fenv, timeout=30,
                       input=json.dumps({"cwd": str(project), "hook_event_name": "UserPromptSubmit",
                                         "prompt": "/sk:ship-finish-line-merge-or-close 1533 1546", "session_id": "s2"}))
    check(r.returncode == 0, f"finish-line prompt hook failed: {r.stderr[-200:]}")
    logged = [d for d in dl.replay(project).values() if d.get("kind") == "finish-line"]
    check(sorted(d["pr"] for d in logged) == ["1533", "1546"], f"finish-line decisions logged: {logged}")

    typed = ["merge #1533 #1546 (typed /sk:ship-finish-line-merge-or-close). <command-args>1533 1546</command-args>"]
    fix = {"body": "Root cause ...\n\nFollow-up fix for #1533", "createdAt": "2026-03-01T04:00:00Z"}
    os.environ["TZ"] = "Asia/Bangkok"
    time.tzset()  # ledger ts 10:00 local (+07) = 03:00Z, so the fix PR at 04:00Z opened after the order
    check(dl.followup_for(project, "1601", typed, fix) is not None, "a follow-up opened after the order was refused")
    check(dl.followup_for(project, "1601", typed, {**fix, "createdAt": "2026-03-01T02:00:00Z"}) is None,
          "a PR opened before the finish-line order was granted as its follow-up")
    check(dl.followup_for(project, "1601", ["some other message"], fix) is None,
          "a follow-up was granted with no typed finish-line message")
    check(dl.followup_for(project, "1601", typed, {**fix, "body": "Follow-up fix for #999"}) is None,
          "a follow-up of a PR with no finish-line order was granted")
    check(dl.followup_for(project, "1533", typed, fix) is None, "the original PR counted as its own follow-up")

    gh_dir = TMP / "fl-bin"
    gh_dir.mkdir()
    (gh_dir / "gh").write_text(FL_GH)
    (gh_dir / "gh").chmod(0o755)
    os.environ["PATH"] = f"{gh_dir}:{os.environ['PATH']}"
    os.environ["CLAUDE_PROJECT_DIR"] = str(project)  # the guard resolves the ledger from it
    g = load_guard()
    window = [(typed[0], set(), 0)]
    allow = lambda: g.followup_merge("1601", window, fix, str(project), "o/r")
    os.environ.update(FL_ORIGINAL_STATE="MERGED", FL_MERGED="1590 1595")
    check(allow() == (True, ""), f"a second-round follow-up was refused: {allow()}")
    os.environ["FL_MERGED"] = "1590 1595 1598"
    check(allow()[0] is False and "limit" in allow()[1], f"a fourth follow-up was allowed: {allow()}")
    os.environ.update(FL_MERGED="", FL_ORIGINAL_STATE="OPEN")
    check(allow()[0] is False, "a follow-up merged while its original was still open")
    os.environ["FL_ORIGINAL_STATE"] = "MERGED"
    window.append(("hold off merging for now", set(), 1))
    check(allow()[0] is False, "a later typed hold did not stop a follow-up merge")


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
    prs(("2043", "Backfill missed upgrades to Meta", "poi-2043-backfill"), ("2044", "Other fix", "poi-2044"))
    stub({"decision-extract": "timeout", "decision-bind": "timeout", "merge-order": "timeout"})
    prompt(env, said)
    check(not any(d.get("pr") == "2043" for d in dl.replay(PROJECT).values()),
          "fixture: a timed-out extraction logged a decision")
    check('"t": "unextracted"' in (PROJECT / ".context" / "decisions.jsonl").read_text(),
          "#2043: a timed-out extraction of a merge order was dropped, not kept for a retry")
    stub({"decision-extract:automerge": decision("merge", said, target="2043", condition="now"),
          "decision-bind": "timeout", "merge-order": "timeout"})
    hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check(any(d.get("pr") == "2043" and d["action"] == "merge" and d["quote"] == said
              for d in dl.replay(PROJECT).values()), "#2043: the retried extraction did not log the merge order")
    stub({"decision-extract": "timeout", "decision-bind": "timeout", "merge-order": "timeout"})
    g = load_guard()
    window = [("look at the backfill", set(), 0), (said, set(), 0)]
    order = g.standing_order("2043", window, {}, str(PROJECT))
    check(bool(order) and order.get("quote") == said and not order.get("hold"),
          f"#2043: the guard did not read the logged order with every model step timing out: {order}")
    check(g.logged_merge("2043", window, {"url": "https://github.com/o/r/pull/2043"}, str(PROJECT)) == (True, ""),
          "#2043: a judge timeout voided the logged order")
    # Typed in the orchestrator's session, merged from the session that holds the PR.
    dl.append(PROJECT, {"t": "decision", "id": "x-2044", "session": "orch", "action": "merge", "kind": "explicit",
                        "target": "2044", "condition": "now", "quote": "merge #2044", "head": ""})
    here = [("run the gate", set(), 0)]
    check(bool(g.standing_order("2044", here, {}, str(PROJECT), "worker")),
          "an order logged in another session did not count in the session holding the PR")
    check(not g.standing_order("2044", here, {}, str(PROJECT), "orch"),
          "an order whose quote is not in its own session's typed messages counted there")
    check(g.standing_order("2044", here + [("wait", set(), 0)], {}, str(PROJECT), "worker").get("hold"),
          "a hold typed in the session holding the PR did not beat an order from another session")


def main() -> int:
    env = setup()
    sys.path.insert(0, str(ROOT / "bin"))
    import decision_ledger as dl

    # 1. record while PR B does not exist yet; A is open
    prs((A, "Older unrelated work", "poi-9-older"))
    stub({"decision-extract:auto merge": decision("merge", M1),
          "decision-extract:no not 1528": decision("merge", M2, text="the one the agent is working on now", exclude=[A]),
          "decision-extract:ie the new rule": decision("merge", M3, text="the new rule after the split", exclude=[A]),
          "decision-bind": {"ok": True, "reason": "match", "data": {"pr": B}}})
    for m in (M1, M2, M3):
        out = prompt(env, m)
        check("Logged decision" not in out, "a decision with no PR was surfaced as ready before its PR exists")
    state = dl.replay(PROJECT)
    check(len(state) == 3 and all(not d["pr"] for d in state.values()), "decisions were not logged unbound")
    check((PROJECT / ".context" / "decisions.jsonl").exists(), "decisions.jsonl was not written")

    # 2. PR B opens later: the Stop hook binds it and blocks once with the carry-out line
    prs((A, "Older unrelated work", "poi-9-older"), (B, "Alert rule for the split test", "poi-1-alert-rule"))
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check('"block"' in out and f"#{B}" in out and f"merge {B}" in out, f"Stop did not surface the bound merge: {out[:200]}")
    check(hook(env, {"hook_event_name": "Stop", "session_id": "s1"}) == "", "Stop blocked twice for one decision")
    state = dl.replay(PROJECT)
    check({d["pr"] for d in state.values() if d["pr"]} == {B}, "a decision was bound to something other than the new PR")

    # 3. the guard: B allowed, A denied, restart-safe (fresh module and processes)
    g = load_guard()
    window = [(M1, set(), 0), (M2, set(), 1), (M3, set(), 2)]
    infoB = {"title": "Alert rule for the split test", "headRefName": "poi-1-alert-rule"}
    check(g.logged_merge(B, window, infoB, str(PROJECT)) == (True, ""), "the guard did not allow the described PR")
    check(g.logged_merge(A, window, {"title": "Older unrelated work", "headRefName": "x"}, str(PROJECT))[0] is False,
          "the guard allowed the PR the user excluded")
    check(g.logged_merge(B, [("some other typed message", set(), 0)], infoB, str(PROJECT))[0] is False,
          "the guard trusted a log entry whose quote is in no typed message")
    check(g.logged_merge(B, window + [("hold off merging for now", set(), 3)], infoB, str(PROJECT))[0] is False,
          "a later typed hold did not block a logged decision")

    # 3b. relay: the merge Simon typed in the Orchestrator reaches a worker (another session, another machine)
    # as a verified token, never as relayed text (2026-12-03: an order repeated 4 times across machines).
    pending = [d for d in dl.replay(PROJECT).values() if d["status"] == "pending" and d["pr"] == B]
    check(bool(pending), "no pending merge bound to B to relay")
    if pending:
        token = dl.forward(PROJECT, pending[0]["id"], "o/r")
        dl.receive(dict(token))
        infoR = dict(infoB, url=f"https://github.com/o/r/pull/{B}")
        check(dl.relayed_for(B, "o/r") is not None, "a received relay for B was not found")
        check(dl.relayed_for(B, "other/repo") is None, "a relay for another repo matched")
        check(g.logged_merge(B, [("a worker's own brief", set(), 0)], infoR, str(TMP / "elsewhere")) == (True, ""),
              "the worker's guard refused a verified relayed merge")
        check(g.logged_merge(B, [("hold off merging for now", set(), 0)], infoR, str(TMP / "elsewhere"))[0] is False,
              "a hold typed in the worker did not beat a relayed merge")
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
    check(g.logged_merge(A, window, {"title": "x"}, str(PROJECT))[0] is False, "a forged decision allowed a merge")

    # 5. a later hold supersedes; a merge run marks executed
    stub({"decision-extract:hold": decision("hold", "hold off merging", supersedes=["all"])})
    prompt(env, "hold off merging for now")
    check(dl.decision_for(PROJECT, B, [M1, M2, M3]) is None, "a logged hold did not supersede the merge decision")
    check(prompt(env, "wait") == "", "a superseded decision was surfaced")

    # 6. executed after the merge runs
    prs((B, "Alert rule for the split test", "poi-1-alert-rule"))
    stub({"decision-extract:merge it": decision("merge", "merge it", target=B, condition="now")})
    prompt(env, "yes merge it")
    check(f"#{B}" in prompt(env, "ok go"), "a bound pending merge was not surfaced on the next prompt")
    other = hook(env, {"hook_event_name": "UserPromptSubmit", "prompt": "ok im stepping away so ensure all gets done "
                       "and ready for me to do the final human review tomorrow", "session_id": "s2"})
    check("Logged decision" not in other, f"another session's prompt surfaced this session's merge: {other[:160]}")
    check(hook(env, {"hook_event_name": "Stop", "session_id": "s2"}) == "", "another session's Stop blocked on it")
    hook(env, {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": f"gh pr merge {B} --squash"}})
    # A merge run only QUEUES: the order stands until GitHub reports the PR merged (2026-12-07: #1877 and #1778,
    # ordered three times each, were spent by queue runs the merge queue then ejected).
    check(prompt(env, "ok go") == "" and any(d["status"] == "queued" for d in dl.replay(PROJECT).values()),
          "a merge run did not mark the decision queued")
    check(dl.decision_for(PROJECT, B, ["yes merge it"]) is not None, "a queued order stopped standing for the guard")
    queue_gh(env, "OPEN", queued=False)
    out = hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
    check('"block"' in out and "left the merge queue" in out and f"#{B}" in out,
          f"an ejected merge was not surfaced for a re-queue: {out[:200]}")
    check(any(d["status"] == "pending" and d.get("ejected") for d in dl.replay(PROJECT).values()),
          "an ejected merge did not go back to pending")
    hook(env, {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": f"gh pr merge {B} --squash"}})
    queue_gh(env, "OPEN", queued=True)
    check('"block"' not in hook(env, {"hook_event_name": "Stop", "session_id": "s1"}), "a merge still queued was surfaced")
    queue_gh(env, "MERGED")
    hook(env, {"hook_event_name": "Stop", "session_id": "s1"})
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

    # 7b. an explicit order is logged with no model step, one decision per PR it names, and a conditional one as
    # such (2026-12-07: "merge #1848 #1649 #1857 #1903 #1778 #1729", "merge if ready <url>" and "when you're done,
    # merge this in" were never logged, and two of those orders were never carried out).
    stub({"decision-extract": "error"})
    prompt(env, "merge #1848 #1649 #1857")
    prompt(env, "merge if ready https://github.com/o/r/pull/1595")
    prompt(env, "1656 Add the logging to the other paywalls. And when you're done, merge this in.")
    got = {d["pr"]: d["condition"] for d in dl.replay(PROJECT).values() if d.get("kind") == "explicit"}
    check(got == {"1848": "now", "1649": "now", "1857": "now", "1595": "when_ready", "1656": "when_ready"},
          f"explicit orders were not logged one per PR with their condition: {got}")
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    for text in ("can you merge #1712?", "make #1712 merge ready", "don't merge #1712", "merge main into #1712"):
        prompt(env, text)
    check(decision_lines() == decision_lines(text=before),
          "a question, a non-order or a negation was logged as an explicit order")

    # 8. a question and a verb-less fragment are never orders; plain orders still are (2026-12-03: #1712 got a
    # merge logged from "does it match the other 2 tabs or should we go harder? ... ie the spacing")
    Q = "does it match the other 2 tabs or should we go harder? ... ie the spacing"
    before = (PROJECT / ".context" / "decisions.jsonl").read_text()
    (PROJECT / ".context" / "decisions-prev.json").write_text('{"merge": false}')
    stub({"decision-extract": decision("merge", "ie the spacing", target="1712")})
    prompt(env, Q)
    stub({"decision-extract": decision("merge", "should we go harder?", target="1712")})
    prompt(env, Q)
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before,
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

    finish_line(env, dl)
    order_binding(env, dl)
    order_quote(env, dl)
    order_survives_timeouts(env, dl)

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
    check((PROJECT / ".context" / "decisions.jsonl").read_text() == before,
          "a pasted assistant reply logged merge orders")
    hook(env, {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "transcript_path": str(tpath),
               "prompt": "merge #1830"})
    check(any(d["pr"] == "1830" and d.get("kind") == "explicit" for d in dl.replay(PROJECT).values()),
          "his own 'merge #1830' after the paste was not logged")
    print(f"decision_ledger: {'FAIL (%d failures)' % len(FAILURES) if FAILURES else 'PASS (0 failures)'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
