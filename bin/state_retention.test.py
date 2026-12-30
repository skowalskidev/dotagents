#!/usr/bin/env python3
"""Pins bin/state_retention.py and the prompt delta in bin/decision_ledger.py on synthetic state: closed records
leave the live files for a gzip archive (nothing unique is lost), open ones stay, the size caps hold once only
protected entries remain, a held lock is never compacted, and an unchanged standing order costs one short line
per prompt instead of its full text."""
from __future__ import annotations

import datetime as dt
import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="state-retention-")).resolve()  # macOS hands out a link; the records name the file itself
# After a commit git starts a clean-up of its own in the background: its lock touched a folder this test had just made old.
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false")
os.environ.update({"AGENT_STATE_ARCHIVE": str(TMP / "archive"), "DECISION_LEDGER_HOME": str(TMP / "keys"),
                   "AGENT_CLAUDE_PROJECTS": str(TMP / "projects"),
                   "AGENT_SESSION_LEARNING_DIR": str(TMP / "learning"), "AGENT_HOME": str(TMP / "agents")})
BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
FAILURES: list = []


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sr = load("state_retention", "state_retention.py")
dl = load("decision_ledger", "decision_ledger.py")
import ended_sessions as es  # noqa: E402
NOW = time.time()
LEARNED, OPEN_SID = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def ts(days_ago):
    return dt.datetime.fromtimestamp(NOW - days_ago * 86400, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def entry(days_ago, head, body):
    return f"## {ts(days_ago)} · {head}\n\n{body}\n\n"


def project(name):
    root = TMP / name
    (root / ".context").mkdir(parents=True)
    return root


def archived(root, name):
    out = ""
    for p in sorted((sr.ARCHIVE / sr.slug(root)).glob(f"{name}-*.gz")):
        with gzip.open(p, "rt") as f:
            out += f.read()
    return out


def ledger_case():
    root = project("ledger")
    sr.session_learning_covered = None
    import session_learning
    session_learning.covered = lambda sid: sid == LEARNED
    rec = TMP / "learned.json"
    rec.write_text("{}")
    os.utime(rec, (NOW - 86400, NOW - 86400))
    session_learning._path = lambda sid: rec  # the learning record was written a day ago
    text = "# Intent ledger\n\npreamble\n\n\n"
    text += entry(10, f"ask · session {LEARNED}", "```\nold learned ask\n## 2026-01-01T00:00:00Z · reconcile\n```")
    text += entry(10, f"ask · session {OPEN_SID}", "```\nold unlearned ask\n```")
    text += entry(10, "reconcile", "- old reconcile -> done")
    text += entry(20, "receipt", "receipt: sk:ship-pr main abc")
    text += entry(20, "receipt", "receipt: sk:ship-pr feature def")
    text += entry(15, "receipt", "receipt: sk:ship-pr feature 123")
    text += entry(20, "design", "board: /tmp/board.html")
    text += entry(9, "reconcile", "- ship the widget -> open: build it | owner: t1")
    text += entry(9, "pivot", "- the only pivot")
    text += entry(5, "reconcile", "- middle reconcile -> done")
    text += entry(0.1, f"ask · session {LEARNED}", "```\nfresh ask\n```")
    text += entry(0.1, "reconcile", "- newest reconcile -> done\n- ship the widget -> open: build it | owner: t1")
    path = root / ".context" / "intent-ledger.md"
    path.write_text(text)
    r = sr.compact_ledger(root)
    live, arch = path.read_text(), archived(root, "intent-ledger")
    check(r.get("archived") == 4, f"four expired entries archived, got {r}")
    check("old learned ask" in arch and "old learned ask" not in live, "a learned session's old ask moves to the archive")
    check("## 2026-01-01T00:00:00Z · reconcile" in arch, "a heading inside a prompt fence stays inside its ask")
    check("old unlearned ask" in live, "an unlearned session's ask stays")
    check("receipt: sk:ship-pr main abc" in live and "receipt: sk:ship-pr feature 123" in live,
          "the newest receipt per (skill, branch) stays however old")
    check("receipt: sk:ship-pr feature def" in arch, "an older receipt for the same key archives after 14 days")
    check("board: /tmp/board.html" in live, "design notes stay")
    check("ship the widget" in live, "the first reconcile listing a still-open clause stays")
    check("the only pivot" in live, "the newest entry of a kind always stays")
    check("middle reconcile" in arch and "old reconcile" in arch and "newest reconcile" in live, "older reconciles archive")
    check(live.startswith("# Intent ledger\n\npreamble"), "the preamble stays")
    check(sorted((live + arch).count("## ") for _ in [0]) == [text.count("## ")], "no entry lost or duplicated")
    # cap: a large learned history over CAP_BYTES compacts with the 1-day window
    big = "# Intent ledger\n\n" + entry(3, "learning", "session learning: done") + "".join(entry(2, f"ask · session {LEARNED}", "```\n" + "x" * 2000 + "\n```") for _ in range(700))
    big += entry(1.5, "learning", "session learning: done") + entry(0.1, f"ask · session {LEARNED}", "```\nlast\n```")
    path.write_text(big)
    sr.compact_ledger(root)
    check(path.stat().st_size <= sr.CAP_BYTES, f"cap holds once only protected entries remain: {path.stat().st_size}")
    check("```\nlast\n```" in path.read_text(), "an ask made after the session's learning record stays")
    # a held lock is never compacted
    Path(str(path) + ".lock").mkdir()
    check(sr.compact_ledger(root).get("skipped") == "locked", "a locked ledger is skipped")
    Path(str(path) + ".lock").rmdir()


def decisions_case():
    root = project("decisions")
    old = (dt.datetime.fromtimestamp(NOW) - dt.timedelta(days=31)).replace(microsecond=0).isoformat()
    for i, (action, pr) in enumerate([("merge", "10"), ("merge", "11"), ("hold", "12"), ("merge", "13")]):
        dl.append(root, {"t": "decision", "id": f"d{i}", "action": action, "target": pr, "target_text": "",
                         "quote": f"merge #{pr}", "condition": "now", "exclude": [], "supersedes": [], "ts": old})
    dl.append(root, {"t": "executed", "pr": "10", "ts": old})
    dl.append(root, {"t": "queued", "pr": "13", "ts": old})
    before = dl.replay(root)
    r = sr.compact_decisions(root)
    after = dl.replay(root)
    check(set(after) == {"d1", "d2", "d3"}, f"only open orders stay live: {sorted(after)} {r}")
    check(all(after[i]["status"] == before[i]["status"] for i in after), "kept orders replay to the same status")
    check('"d0"' in archived(root, "decisions") and '"d2"' not in archived(root, "decisions"), "closed orders are archived")
    # Class policies and later finite holds outlive the ordinary 30-day archive window.
    import human_record
    policies = project("persistent-controls")
    def policy(text, day):
        event = dict(message=text,event_id=f"fixture-{day}",session="fixture",ts=ts(day),transcript="fixture")
        for row in dl.policy_rows(event):
            dl.append(policies,{**event,**row})
    with patch.object(human_record,'verify_standing_event',return_value=True), patch.object(sr,'_load',return_value=dl):
        policy("remember that all sre bot fixes are automerge",70)
        for action, number in (("hold","42"),("cancel","43")):
            dl.append(policies,dict(t="decision",id=action+number,action=action,target=number,
                                    quote=f"{action} #{number}",ts=ts(60)))
        sr.compact_decisions(policies)
        state = dl.replay(policies)
        check(all(ident in state for ident in ("hold42","cancel43")), "persistent class lost finite PR vetoes at 30 days")
        check(len(dl.active_standing(policies))==1, "retention pruned active standing order")
        # Deliver a cancellation before discovering another session's older policy.
        policy("cancel all standing orders",45)
        sr.compact_decisions(policies)
        policy("always use remotes first",65)
        sr.compact_decisions(policies)
        check(not dl.active_standing(policies),"retention lost cancellation before an older policy backfill")
        check(any('"standing-end"' in raw for raw in (policies/dl.STORE).read_text().splitlines()),
              "retention discarded the durable control")
    # A stop on every merge he lifted stays lifted: compaction keeps the lift with the hold it ends.
    lifted = project("lifted-stop")
    for row in (dict(t="decision", id="s1", action="hold", stop="a1", every=True, target="", target_text="",
                     quote="hold all merges", condition="until the developer says so", exclude=[], supersedes=[], ts=ts(3)),
                dict(t="lift", stop="a1", session="s", ts=ts(2))):
        dl.append(lifted, row)
    check(dl.his_stop([lifted], "o/r", "7") is None, "a lifted stop still refused")
    sr.compact_decisions(lifted)
    check(dl.his_stop([lifted], "o/r", "7") is None, "compaction brought back a stop he had lifted")
    return root


def prompt_delta_case(root):
    ready = dl.ready(root)
    t = NOW
    full = dl.surface_text(ready)
    def shown(ds, at):
        out = dl.prompt_text(root, ds, now_s=at)
        dl.mark_prompted(root, ds, now_s=at)
        return out
    first = shown(ready, t)
    second = shown(ready, t + 60)
    later = shown(ready, t + dl.REPROMPT_S + 1)
    check(first == full, "a new order is shown in full")
    check(len(second.encode()) <= 300 and "#11" in second and "Logged decision" not in second,
          f"an unchanged order costs one short line: {len(second.encode())} bytes")
    check(later == full, "the full text returns after REPROMPT_S")
    ejected = [{**ready[0], "ejected": 1}]
    check("left the merge queue" in shown(ejected, t + dl.REPROMPT_S + 70),
          "an ejection is shown in full at once")
    check(dl.prompt_text(root, [], now_s=t) == "", "no standing order prints nothing")
    dl.mark_prompted(root, [], now_s=t + dl.REPROMPT_S + 80)
    check("#11" in dl.prompt_text(root, ready, now_s=t + dl.REPROMPT_S + 90) and
          "Logged decision" not in dl.prompt_text(root, ready, now_s=t + dl.REPROMPT_S + 90),
          "another session's prompt keeps this session's shown marks while the order is pending")


def caches_case():
    root = project("caches")
    dd = root / ".context" / "run" / "derived-data"
    (dd / "Build").mkdir(parents=True)
    (dd / "Build" / "x.o").write_bytes(b"0" * 1000)
    keep = root / ".context" / "run" / "receipt.json"
    keep.write_text("{}")
    live = root / ".context" / "live" / "node_modules"
    live.mkdir(parents=True)
    old = NOW - 3 * 86400
    fresh = root / ".context" / "run2" / "derived-data" / "Build"
    fresh.mkdir(parents=True)
    (fresh / "new.o").write_bytes(b"1")
    for p in (fresh, fresh.parent):
        os.utime(p, (old, old))
    wt = root / ".context" / "wt" / "node_modules"
    wt.mkdir(parents=True)
    (root / ".context" / "wt" / ".git").write_text("gitdir: x")
    for p in (dd / "Build" / "x.o", dd / "Build", dd, live, wt):
        os.utime(p, (old, old))
    r = sr.prune_caches(root, cwds={os.path.realpath(live.parent)})
    check(not dd.exists() and keep.exists(), f"idle derived data goes, evidence stays: {r}")
    check(live.exists(), "a cache whose folder holds a process cwd stays")
    check(fresh.exists(), "a cache with a recently written file deep inside stays")
    check(wt.exists(), "a cache inside a worktree stays")
    check(sr.prune_caches(root, cwds=None)["removed"] == [], "no cwd snapshot removes nothing")


def clone(path, remote, commit=True, extra=False, old=0.0):
    """A checkout whose one commit no remote has (COMMIT), or that has only a file git doesn't know (EXTRA)."""
    def git(*words):
        subprocess.run(["git", "-C", str(path), "-c", "user.name=a", "-c", "user.email=a@b", *words], check=True, capture_output=True)
    path.mkdir(parents=True)
    git("init", "-q")
    if remote:
        git("remote", "add", "origin", remote)
    if commit:
        git("commit", "-q", "--allow-empty", "-m", "only here")
    if extra:
        (path / "draft.txt").write_text("x")
    for base, dirs, files in os.walk(path.parent):
        for name in dirs + files + ["."]:
            os.utime(os.path.join(base, name), (old, old), follow_symlinks=False)


def aged(folder, old):
    for base, dirs, files in os.walk(folder):
        for name in dirs + files + ["."]:
            os.utime(os.path.join(base, name), (old, old), follow_symlinks=False)


def hidden_work(base, old):
    """Repositories whose work a look at the checkout alone does not show; each folder must stay."""
    def git(path, *words):
        subprocess.run(["git", "-C", str(path), "-c", "user.name=a", "-c", "user.email=a@b", "-c", "protocol.file.allow=always", *words], check=True, capture_output=True)
    bare, side, orphan, pushed, broken = (base / x for x in ("bare", "submodule", "orphan", "pushed-beside", "broken"))
    clone(bare / "from", "", old=old)
    git(bare, "clone", "-q", "--bare", "from", "store.git")
    shutil.rmtree(bare / "from")
    clone(side / "origin", "", old=old)
    clone(side / "repo", "", commit=False, old=old)
    git(side / "repo", "submodule", "add", "-q", str(side / "origin"), "part")
    git(side / "repo", "commit", "-q", "-m", "part")
    git(side / "repo" / "part", "checkout", "-q", "-b", "side")
    git(side / "repo" / "part", "commit", "-q", "--allow-empty", "-m", "only here")
    git(side / "repo" / "part", "checkout", "-q", "--detach", "HEAD~1")
    clone(orphan / "repo", "https://nowhere.invalid/a/b.git", old=old)
    git(orphan / "repo", "checkout", "-q", "--orphan", "empty")
    clone(pushed / "repo", "", old=old)
    git(pushed, "init", "-q", "--bare", "beside.git")
    git(pushed / "repo", "remote", "add", "origin", str(pushed / "beside.git"))
    git(pushed / "repo", "push", "-q", "origin", "HEAD:main")
    clone(broken / "repo", "https://nowhere.invalid/a/b.git", old=old)
    (broken / "repo" / ".git" / "HEAD").write_text("")
    tagged, upstream = base / "tagged", base.parent.parent / "tags" / "upstream"
    clone(upstream, "", old=old)
    git(upstream, "checkout", "-q", "--detach")
    for name, words in (("light", ()), ("noted", ("-a", "-m", "noted"))):
        git(upstream, "commit", "-q", "--allow-empty", "-m", name)
        git(upstream, "tag", *words, name)
    git(upstream, "checkout", "-q", "-")
    tagged.mkdir()
    git(tagged, "clone", "-q", str(upstream), "repo")
    check(es.unsaved(tagged / "repo") == "", "a clean clone goes, also when a tag of its remote stands beside every branch")
    git(tagged / "repo", "checkout", "-q", "--detach")
    git(tagged / "repo", "commit", "-q", "--allow-empty", "-m", "only here")
    git(tagged / "repo", "tag", "-a", "-m", "mine", "mine")
    git(tagged / "repo", "checkout", "-q", "-")
    out = [bare, side, orphan, pushed, broken, tagged]
    for folder in out:
        aged(folder, old)
    check(es.unsaved(side / "repo" / "part") == "unpushed commits", "a branch of a submodule that is not checked out counts")
    return out


def scratch_case():
    base = TMP / "scratch"
    old_dir, new_dir = base / "proj" / "old-session", base / "proj" / "new-session"
    for d in (old_dir, new_dir):
        (d / "tasks").mkdir(parents=True)
    old = NOW - 8 * 86400
    for p in (old_dir / "tasks", old_dir):
        os.utime(p, (old, old))
    unsaved = [base / "proj" / "with-commit", base / "proj" / "with-file", *hidden_work(base / "proj", old)]
    clone(unsaved[0] / "repo", "https://nowhere.invalid/a/b.git", old=old)
    clone(unsaved[1] / "repo", "", commit=False, extra=True, old=old)
    named_dir = base / "s" / "123456789012"
    named_dir.mkdir(parents=True)
    os.utime(named_dir, (old, old))
    os.environ["AGENT_SCRATCH_ROOTS"] = str(base)
    real, sr.named_folders = sr.named_folders, lambda: None
    r = sr.prune_scratch(cwds=set())
    check(old_dir.exists() and "skipped" in r, f"an unreadable plan or session removes nothing: {r}")
    sr.named_folders = lambda: {"123456789012"}
    r = sr.prune_scratch(cwds=set())
    sr.named_folders = real
    check(named_dir.exists() and r["named"] == 1, f"a folder a plan or report names stays past 7 days: {r}")
    check(all(d.exists() for d in unsaved) and r["unsaved"] == len(unsaved), f"a clone with work no remote has stays: {r}, gone: {[d.name for d in unsaved if not d.exists()]}")
    check(not old_dir.exists() and new_dir.exists(), f"an idle session's scratch goes, a fresh one stays: {r}")
    os.environ["AGENT_SCRATCH_ROOTS"] = ""
    check(sr.scratch_roots() == [], "an empty AGENT_SCRATCH_ROOTS disables the scratch sweep")


def plan_case():
    root = project("plan")
    (root / ".git").mkdir()
    wd = load("wd", "workflow-dashboard.py")
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    wd.initialize(root, "Plan", "plan")
    plan = next((root / ".context").glob("*-plan.md"))
    _, _, state = wd.read_plan(plan)
    secs = [wd.new_section(f"s{i}", f"Step {i}", "x", "y", status="todo") for i in range(3)]
    for i in (0, 2):
        secs[i]["status"] = "done"
        secs[i]["criteria"] = [{**c, "passed": True, "evidence": "sha abc1234"} for c in secs[i]["criteria"]]
    secs[1]["status"] = "doing"
    state = {**state, "sections": secs + [x for x in state["sections"] if x["id"] == "after-run-analysis"]}
    wd.update(plan, state, state["revision"])
    r = sr.compact_plans(root)
    _, _, after = wd.read_plan(plan)
    check([s["id"] for s in after["sections"]] == ["s1", "after-run-analysis"], f"done sections leave a live plan: {r}")
    check('"s0"' in archived(root, "plan-sections"), "done sections are archived")
    old = NOW - 4 * 86400
    os.utime(plan, (old, old))
    sr.compact_plans(root)
    check(plan.exists(), "an idle plan with an open section stays")
    _, _, st = wd.read_plan(plan)
    st["sections"][0]["status"] = "done"
    st["sections"][0]["criteria"] = [{**c, "passed": True, "evidence": "sha abc1234"} for c in st["sections"][0]["criteria"]]
    wd.update(plan, st, st["revision"])
    os.utime(plan, (old, old))
    sr.compact_plans(root)
    check(not plan.exists() and (sr.archive_dir(root) / "plans" / plan.name).exists(), "a plan idle 3 days is archived whole")


def relay_ask_case():
    """A multi-day session with no learning record: a worker relay filed as an ask is a note once a reconcile
    follows it (archived after its window); every ask Simon typed stays, however old."""
    root = project("relay")
    sid = "33333333-3333-3333-3333-333333333333"
    text = (entry(6, f"ask · session {sid}", "```\nmerge #12 once CI is green\n```")
            + entry(6, f"ask · session {sid}", '```\n<hc from="t4">ready: merge #12 at abc, gate PASS</hc>\n```')
            + entry(5, "reconcile", '- "merge #12" -> done: #12 merged')
            + entry(4, f"ask · session {sid}", '```\n<hc from="t5">ready: #13 at def</hc>\n```'))
    (root / ".context" / "intent-ledger.md").write_text(text)
    sr.compact_ledger(root)
    live = (root / ".context" / "intent-ledger.md").read_text()
    check("merge #12 once CI is green" in live, "relay: an ask Simon typed was archived")
    check('<hc from="t4">' not in live and '<hc from="t4">' in archived(root, "intent-ledger"),
          "relay: a relay before the newest reconcile stayed live or was lost")
    check('<hc from="t5">' in live, "relay: the relay after the newest reconcile left before any reconcile read it")


def obligations_case():
    """Closed obligation rows past 14 days move to the archive; an open item's rows and a recent close stay."""
    root = project("obligations")
    rows = [{"ts": NOW - 20 * 86400, "t": "open", "id": "a", "item": "watch the deploy", "next": "x"},
            {"ts": NOW - 20 * 86400, "t": "open", "id": "b", "item": "re-read prod", "next": "x"},
            {"ts": NOW - 19 * 86400, "t": "close", "id": "b", "evidence": "#1 merged"},
            {"ts": NOW - 20 * 86400, "t": "open", "id": "c", "item": "smoke", "next": "x"},
            {"ts": NOW - 2 * 86400, "t": "close", "id": "c", "evidence": "#2 merged"}]
    path = root / ".context" / "obligations.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    got = sr.compact_obligations(root)
    live = path.read_text()
    check(got.get("archived") == 2, f"obligations: expected the 2 rows of closed item b archived, got {got}")
    check('"id": "a"' in live and '"id": "c"' in live, "obligations: an open item or a recent close left")
    check('"id": "b"' in archived(root, "obligations"), "obligations: closed rows were not archived")


def ledger_close_case():
    """An ask read from the intent ledger has no row of its own: without its close it is open again, so the close stays."""
    root = project("ledger-close")
    rows = [{"ts": NOW - 20 * 86400, "t": "open", "id": "a", "item": "watch the deploy", "next": "x"},
            {"ts": NOW - 20 * 86400, "t": "close", "id": "ask-0123456789ab", "evidence": "#101 merged"},
            {"ts": NOW - 20 * 86400, "t": "close", "id": "ask-ba9876543210", "evidence": "#102 merged"},
            {"ts": NOW - 19 * 86400, "t": "reopen", "id": "ask-ba9876543210", "closed_at": NOW - 20 * 86400}]
    path = root / ".context" / "obligations.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    sr.compact_obligations(root)
    live = path.read_text()
    check("ask-0123456789ab" in live, "ledger close: the close of an ask left, so the ask is open again")
    check("ask-ba9876543210" not in live, "ledger close: a close that was taken back stayed for ever")


def transcript_index_case():
    """An idle session's typed-message stream is archived (gzip) and kept; its rebuildable files go after a week."""
    proj = TMP / "projects" / "-repo"
    idx = proj / "sess" / "index"
    idx.mkdir(parents=True)
    tr = proj / "sess.jsonl"
    tr.write_text("{}\n")
    (idx / "typed.typed").write_text('["merge #5", [], true, 0, ""]\n')
    (idx / "typed.said").write_text("worker report\n")
    (idx / "typed.json").write_text("{}")
    (idx / "pr-turns.json").write_text("{}")
    (idx / "pr-turns.turns").write_text('[0, "/repo", "is #5 ready?", "yes"]\n')
    gone = proj / "swept" / "index"
    gone.mkdir(parents=True)
    (gone / "pr-turns.json").write_text("{}")
    old = NOW - 8 * 86400
    for f in (tr, idx / "typed.typed", idx / "typed.said", idx / "typed.json", idx / "pr-turns.json", idx / "pr-turns.turns",
              gone / "pr-turns.json", gone):
        os.utime(f, (old, old))
    got = sr.compact_transcript_indexes()
    dest = TMP / "archive" / "typed" / "-repo" / "sess.typed.jsonl.gz"
    check(dest.is_file() and b"merge #5" in gzip.open(dest).read(), f"index: typed stream not archived ({got})")
    check((idx / "typed.typed").is_file(), "index: the typed stream was deleted")
    check(not (idx / "typed.said").exists() and not (idx / "typed.json").exists(),
          "index: rebuildable files of a week-idle session stayed")
    check((idx / "pr-turns.json").is_file() and (idx / "pr-turns.turns").is_file(),
          "index: the PR question index went while its transcript exists, so the next status answer rebuilds it")
    check(not (gone / "pr-turns.json").exists(), "index: the PR question index of a swept transcript stayed")


def evidence_case():
    def wt(name):
        root = TMP / "ev" / name
        (root / ".context" / "ev").mkdir(parents=True)
        return root
    old = NOW - 2 * 3600

    def media(path, data=b"x"):
        path.write_bytes(data)
        os.utime(path, (old, old))
        return path
    merged = wt("merged")
    shot, text = media(merged / ".context" / "ev" / "after.png"), merged / ".context" / "ev" / "plan.md"
    text.write_text("plan")
    nested = merged / ".context" / "inner"
    (nested / ".git").parent.mkdir(parents=True)
    (nested / ".git").write_text("gitdir: x")
    nested_media = media(nested / "x.png")
    r = sr.prune_evidence(merged, "MERGED", cwds=set())
    check(not shot.exists() and text.exists() and nested_media.exists() and r["removed"] == 1,
          f"merged PR: media goes, text and a nested worktree's files stay: {r}")
    closed = wt("closed")
    clip = media(closed / ".context" / "ev" / "a.mp4")
    check(sr.prune_evidence(closed, "CLOSED", cwds={os.path.realpath(closed)})["removed"] == 0 and clip.exists(),
          "a process cwd inside the worktree keeps its evidence")
    sr.prune_evidence(closed, "CLOSED", cwds=set())
    check(clip.exists(), "closed PR: media with no proof on the PR stays (it can be reopened or superseded)")
    nopr = wt("nopr")
    kept = media(nopr / ".context" / "ev" / "a.mp4")
    check(sr.prune_evidence(nopr, "", cwds=set())["removed"] == 0 and kept.exists()
          and sr.media_bytes(nopr) == 1, "no PR: kept and measured")
    check(sr.prune_evidence(nopr, "MERGED", cwds=None)["removed"] == 0, "no cwd snapshot deletes nothing")
    openpr = wt("open")
    vid = media(openpr / ".context" / "ev" / "v.mp4", b"vid")
    shot = media(openpr / ".context" / "ev" / "after.png", b"png")
    import hashlib
    check(sr.prune_evidence(openpr, "OPEN", "", cwds=set())["removed"] == 0, "open PR with no body keeps everything")
    h = hashlib.sha256(b"vid").hexdigest()
    sr.prune_evidence(openpr, "OPEN", "upload failed; expected SHA-256 " + h, cwds=set())
    check(vid.exists(), "a hash outside a Playback: PASS line is not proof the video is on the PR")
    sr.prune_evidence(openpr, "OPEN", "Playback: PASS, Chrome 140, video SHA-256 " + h.upper(), cwds=set())
    check(not vid.exists() and shot.exists(), "open PR: the attached video goes, an unproven still stays")
    check(sr.media_blocks(openpr, merged=True) == "", "merged: old media is pruned before removal, nothing blocks")
    check(sr.media_blocks(openpr, merged=False) != "", "closed or no PR: remaining media blocks worktree removal")
    fresh = openpr / ".context" / "ev" / "new.png"
    fresh.write_bytes(b"n")
    check(sr.media_blocks(openpr, merged=True) != "", "a capture written in the last hour blocks removal")
    link = wt("linked")
    import shutil as _sh
    _sh.rmtree(link / ".context")
    (link / ".context").symlink_to(merged / ".context")
    media(merged / ".context" / "ev" / "shared.png")
    sr.prune_evidence(link, "MERGED", cwds=set())
    check((merged / ".context" / "ev" / "shared.png").exists(), "a symlinked .context is never walked")


def packed_copies_case():
    """Copies of another machine's transcripts: the newest week stays plain, older ones are packed whole, 30 days ends them."""
    import gzip
    ev = TMP / "copies"

    def copy(name, days, text="line\n" * 2000):
        f = ev / "box" / "claude/projects/-p" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        (gzip.open(f, "wt") if f.suffix == ".gz" else open(f, "w")).write(text)
        os.utime(f, (NOW - days * 86400,) * 2)
        return f
    week, old, gone = copy("a.jsonl", 6), copy("b.jsonl", 9), copy("c.jsonl", 31)
    back, stale, late = copy("d.jsonl", 6), copy("d.jsonl.gz", 9), copy("e.jsonl.gz", 31)
    record = ev / "box/agents/state/session-learning/b.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    os.utime(record, (NOW - 9 * 86400,) * 2)
    said = sr.pack_evidence(ev, True)
    check(old.exists() and gone.exists() and said["packed"] == 1 and said["removed"] == 3, f"a dry pass changes nothing and says what it would do: {said}")
    said = sr.pack_evidence(ev, False)
    packed = old.with_name("b.jsonl.gz")
    check(week.exists() and back.exists() and record.exists(), "the newest week and every other record stay as they are")
    check(not old.exists() and gzip.open(packed, "rt").read() == "line\n" * 2000, "an older copy is packed whole")
    check(abs(packed.stat().st_mtime - (NOW - 9 * 86400)) < 2, "a packed copy keeps its age")
    check(not gone.exists() and not late.exists() and not stale.exists(), "past 30 days, or beside a newer copy, it goes")
    check(said["freed"] > 9000 and sr.pack_evidence(ev, False) == {"packed": 0, "removed": 0, "freed": 0}, f"freed bytes are said, a second pass finds nothing: {said}")
    copy("f.jsonl", 9), copy("g.jsonl", 9)
    with patch.object(sr, "EVIDENCE_PACK_BYTES", 5):
        check(sr.pack_evidence(ev, False)["packed"] == 1, "one pass packs only so much, the next goes on")


def node_cache_case():
    cache = TMP / "ncc" / "v24"
    cache.mkdir(parents=True)
    old, files = NOW - 10 * 86400, []
    for i in range(6):
        f = cache / f"f{i}"
        f.write_bytes(b"0" * 100)
        t = old if i == 0 else NOW - (6 - i) * 60
        os.utime(f, (t, t))
        files.append(f)
    os.environ["AGENT_NODE_CACHE_DIRS"] = str(TMP / "ncc")
    r = sr.cap_node_cache(cap=10 ** 9)
    check(not files[0].exists() and all(f.exists() for f in files[1:]), f"under the cap only stale entries go: {r}")
    r = sr.cap_node_cache(cap=250)
    check([f.exists() for f in files[1:]] == [False, False, False, True, True], f"over the cap, oldest first: {r}")
    os.environ["AGENT_NODE_CACHE_DIRS"] = ""
    home_cache = TMP / "fakehome" / ".cache"
    target = TMP / "precious"
    target.mkdir(parents=True)
    home_cache.mkdir(parents=True)
    (home_cache / "node-compile-cache").symlink_to(target)
    with patch.object(sr, "HOME", TMP / "fakehome"), patch.dict(os.environ, {"NODE_COMPILE_CACHE": str(TMP / "precious")}):
        os.environ.pop("AGENT_NODE_CACHE_DIRS", None)
        dirs = sr.node_cache_dirs()
        os.environ["AGENT_NODE_CACHE_DIRS"] = ""
    check(not any(os.path.realpath(d) == os.path.realpath(target) for d in dirs),
          f"a symlinked cache root or a NODE_COMPILE_CACHE not named node-compile-cache is never walked: {dirs}")


def temp_case():
    base = TMP / "tmproot"
    base.mkdir()
    old = NOW - 3 * 86400
    ours, default, foreign = base / "switch-test-abc", base / "tmpab_cd123", base / "ibtoold-xyz"
    live, recent, held = base / "sched-live", base / "quota-test-new", base / "tmpzz_full1"
    for d in (ours, default, foreign, live, recent, held):
        d.mkdir()
        (d / "f").write_text("x")
    for d in (ours, default, foreign, live, held):
        os.utime(d / "f", (old, old))
        os.utime(d, (old, old))
    (default / "f").unlink()
    os.utime(default, (old, old))
    named = {"sched-real1234": "git@nowhere.invalid:a/b.git", "sched-alias123": "github-work:a/b.git", "sched-local123": str(base.parent / "kept.git"), "sched-mine": ""}
    subprocess.run(["git", "init", "-q", "--bare", str(base.parent / "kept.git")], check=True)
    for name, remote in named.items():
        clone(base / name / "repo", remote, old=old)
    clone(base / "sched-broken12" / "repo", "", old=old)
    (base / "sched-broken12" / "repo" / ".git" / "HEAD").write_text("")
    aged(base / "sched-broken12", old)
    outside = base.parent / "elsewhere" / "outside"
    clone(outside, "", old=old)
    (base / "sched-linked12").mkdir()
    subprocess.run(["git", "-C", str(outside), "worktree", "add", "-q", "--detach", str(base / "sched-linked12" / "repo")], check=True)
    (base / "sched-linked12" / "repo" / "new.txt").write_text("only here")
    clone(base / "sched-short123" / "repo", "short/b.git", old=old)
    subprocess.run(["git", "-C", str(base / "sched-short123" / "repo"), "config", "url.git@nowhere.invalid:a/.insteadOf", "short/"], check=True)
    for name in ("sched-linked12", "sched-short123"):
        aged(base / name, old)
    stay, fixtures = [base / x for x in (*named, "sched-broken12", "sched-linked12", "sched-short123")], [base / "sched-fixture1", base / "sched-abcd_123"]
    clone(fixtures[0] / "repo", str(fixtures[0] / "bare.git"), old=old)
    clone(fixtures[1] / "repo", "", old=old)
    os.environ["AGENT_TEMP_ROOTS"] = str(base)
    with patch.object(sr.os, "getuid", return_value=os.getuid() + 1):
        check(sr.prune_temp(set())["removed"] == 0, "another user's entries are never removed")
    r = sr.prune_temp({os.path.realpath(live)})
    check(not ours.exists() and not default.exists(), f"our idle test prefix and Python's default name go: {r}")
    check(all(p.exists() for p in stay) and r["unsaved"] == len(stay), f"work stays whatever its remote looks like: {r}, gone: {[p.name for p in stay if not p.exists()]}")
    check(not any(p.exists() for p in fixtures), f"a test's own repository goes: {r}")
    check(foreign.exists() and live.exists() and recent.exists(),
          "a foreign name, a live cwd and a recent entry stay")
    check(held.exists(), "a non-empty default-named tmp dir may be another program's: it stays")
    check("switch-test-" in sr.temp_prefixes() and "cfgsuite-" in sr.temp_prefixes(),
          "prefixes are read from the test sources")
    os.environ["AGENT_TEMP_ROOTS"] = ""


def telemetry_case():
    log = TMP / "orch.jsonl"
    os.environ["AGENT_ORCHESTRATOR_LOG"] = str(log)
    os.environ["AGENT_DISK_FLOOR_PATHS"] = str(TMP)
    os.environ["AGENT_DISK_FREE_FRACTION"] = "0.14"
    ol = load("orchestrator_log", "orchestrator_log.py")
    with patch.object(ol, "log_path", return_value=str(log)), patch.dict(sys.modules, {"orchestrator_log": ol}):
        sr.record_sweep(True, {"bytes": 5}, 2)
        row = json.loads(log.read_text().splitlines()[-1])
        check(row["t"] == "disk-retention" and row["below_floor"] and row["unswept_below_floor"] == 0
              and row["evidence_bytes"] == 5 and row["classification_blocked"] == 2, f"sweep row: {row}")
        check(row["apps_left"] == 0, f"the config still carries an app: {row}")
        sr.record_sweep(False)
        check(json.loads(log.read_text().splitlines()[-1])["unswept_below_floor"] == 1, "unswept under the floor is 1")
        with patch.object(ol, "_append", side_effect=OSError("disk full")):
            sr.record_sweep(True)  # must not raise
    check(True, "a failing telemetry write never raises")
    os.environ.pop("AGENT_DISK_FREE_FRACTION")


def event_log_case():
    """The journal rows past the window leave the log for the archive; every row somebody still reads stays, and the byte
    positions the observation records hold keep naming the same rows."""
    import copy
    import threading
    import orchestrator_log as ol
    import outcome_verification as ov
    home = TMP / "log-home"
    home.mkdir()
    log, note = home / "orchestrator-log.jsonl", home / "orchestrator-log.jsonl.cut.json"
    store = home / "outcomes.json"
    old, new = ts(9), ts(1)
    env = {"AGENT_ORCHESTRATOR_LOG": str(log), "AGENT_OUTCOME_STATE": str(store)}

    def pick(at, to=None):
        return {"t": "rebalance-decision", "at": at, "decision_id": "d", "state": "queued", "event": "queue-pick", "label": "x", "to": to}
    rows = [pick(old), pick(old, "box"), {"t": "queue-check-head", "at": old, "n": 1}, {"t": "move", "at": old, "space": "s"},
            {"values": {"t": "cap"}, "t": "observation-sample", "at": old, "part": "waits", "n": 2},
            {"t": "queue-check-head", "n": 3}, {"t": "observation-sample", "at": old, "part": "waits", "result": "pass", "n": 4},
            {"t": "observation-event", "at": old, "part": "queue"}, {"t": "cap", "at": old, "note": "queue-check-head"},
            {"t": "queue-reconcile-result", "at": old}, pick(new), {"t": "queue-check-head", "at": new, "n": 5}]
    gone = [0, 2, 4, 7, 9]

    def write():
        ends, data = [0], b""
        for r in rows:
            data += (json.dumps(r) + "\n").encode()
            ends.append(len(data))
        log.write_bytes(data)
        st = log.stat()
        def rec(ident, offset, state="pending", **more):
            return dict(id=ident, state=state, live_log=str(log), offset=offset, inode=st.st_ino, device=st.st_dev,
                        history=[dict(result="pass", evidence=f"{log}@{ends[1]}")], **more)
        crit = dict(id="c", source=log.name, live_log=str(log), offset=ends[5], inode=st.st_ino, device=st.st_dev,
                    check=dict(where=dict(t="observation-sample", part="waits"), field="result", op="eq", value="pass"),
                    checks=[dict(evidence=f"{log.name}@{ends[1]}", evidence_id=f"{log.name}@{ends[1]}",
                                 first_read=dict(evidence=f"{log.name}@{ends[2]}"))])
        data = dict(waiting=dict(id="waiting", state="pending", waiting=dict(trigger="x"), live_log="", history=[], criteria=[crit]),
                    closed=rec("closed", ends[8], "observed"), broken=rec("broken", ends[2], "reopened"),
                    end=rec("end", ends[-1]), foreign=dict(rec("foreign", 7), live_log="/other/log"))
        store.write_text(json.dumps(data))
        note.unlink(missing_ok=True)
        return ends

    def at(offset):
        with open(log, "rb") as f:
            f.seek(offset)
            return json.loads(f.readline() or b"null")
    with patch.dict(os.environ, env), patch.object(sr, "EVENT_LOG_CAP", 10):
        ends = write()
        dry = sr.cut_event_log(dry=True)
        check(log.stat().st_size == ends[-1] and not note.exists() and dry["archived"] > 0, f"event log: a dry run changes nothing: {dry}")
        out = sr.cut_event_log()
        kept = [json.loads(x) for x in log.read_text().splitlines()]
        check(kept[:-1] == [r for i, r in enumerate(rows) if i not in gone], f"event log: wrong rows left: {kept}")
        check(kept[-1]["t"] == "event-log-cut" and kept[-1]["moved"] == 4, f"event log: the count row: {kept[-1]}")
        check([json.loads(x) for x in archived(sr.AGENTS, "orchestrator-log").splitlines()] == [rows[i] for i in gone],
              "event log: every row that left is in the archive")
        got = json.loads(store.read_text())
        crit = got["waiting"]["criteria"][0]
        check(at(crit["offset"]) == rows[5], f"event log: a parked criterion reads on at its own row: {crit['offset']}")
        check(at(got["closed"]["offset"]) == rows[8] and at(got["broken"]["offset"]) == rows[3], "event log: closed records move too")
        check(at(got["end"]["offset"])["t"] == "event-log-cut", "event log: a record at the end reads what comes next")
        check(crit["checks"][0]["evidence"] == f"{log.name}@0" and at(0) == rows[1], "event log: a quoted place moves with its row")
        check("archived" in crit["checks"][0]["first_read"]["evidence"], "event log: a quoted row that left says where it is")
        check(crit["checks"][0]["evidence_id"] == f"{log.name}@{ends[1]}", "event log: the identity of a reading never changes")
        check(got["foreign"]["offset"] == 7, "event log: a record of another log is not touched")
        lines, _, more = ov.fresh_records(crit, 1 << 20)
        check(json.loads(lines[1])["n"] == 4 and not more, "event log: the real reader finds the old row it was waiting for")
        size = log.stat().st_size
        check(sr.cut_event_log() == {"bytes": size}, "event log: at most one whole read a day")
        # a record armed while the file changed still names the one before; the next pass gives it its place
        cut = json.loads(note.read_text())
        got["late"] = dict(id="late", state="pending", live_log=str(log), offset=ends[8], inode=cut["from"][0], device=cut["from"][1], history=[])
        store.write_text(json.dumps(got))
        sr.cut_event_log()
        after = json.loads(store.read_text())
        check(at(after["late"]["offset"]) == rows[8] and after["closed"] == got["closed"], "event log: a late record is moved, once")

        write()
        held = json.loads(store.read_text())
        held["hand"] = dict(id="hand", state="pending", live_log=str(log), offset=0, inode=log.stat().st_ino, device=log.stat().st_dev, history=[])
        store.write_text(json.dumps(held))
        check(sr.cut_event_log()["archived"] == 0 and len(log.read_text().splitlines()) == len(rows),
              "event log: a record read by hand keeps every row after its place")

        ends = write()
        before = store.read_text()
        with patch.object(sr, "_check_positions", side_effect=ValueError("no row starts there")):
            try:
                sr.cut_event_log()
                check(False, "event log: a wrong position must stop the cut")
            except ValueError:
                pass
        check(log.stat().st_size == ends[-1] and json.loads(store.read_text()) == json.loads(before) and not note.exists()
              and sorted(f.name for f in home.glob("*.tmp*")) == [], "event log: a stopped cut leaves everything as it was")
        bad = copy.deepcopy(json.loads(before))
        bad["end"]["offset"] = ends[-1] - 3
        store.write_text(json.dumps(bad))
        try:
            sr.cut_event_log()
            check(False, "event log: a position inside a row must stop the cut")
        except ValueError:
            check(log.stat().st_size == ends[-1], "event log: it stops before the file changes")

        write()
        with patch.object(ov, "transaction") as busy:
            busy.return_value.__enter__.return_value = None
            busy.return_value.__exit__.return_value = False
            check("busy" in sr.cut_event_log().get("skipped", "") and len(log.read_text().splitlines()) == len(rows),
                  "event log: a busy store leaves the log for the next pass")
        root = project("symptom")
        (sr.AGENTS / "state").mkdir(parents=True, exist_ok=True)
        (sr.AGENTS / "state" / "obligation-ledgers.txt").write_text(str(root / ".context" / "intent-ledger.md") + "\n")
        symptom = [dict(t="open", id="s1", ts=NOW, source="symptom", session="s", item="broken", owner="o", required=3, live_log=str(log))]
        (root / ".context" / "obligations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in symptom))
        check("symptom" in sr.cut_event_log().get("skipped", ""), "event log: an open symptom that reads this log holds it")
        (sr.AGENTS / "state" / "obligation-ledgers.txt").unlink()

        write()
        slow = open(log, "a")  # a writer that has the file open and is not done yet
        ol.fcntl.flock(slow, ol.fcntl.LOCK_SH)
        def finish():
            slow.write(json.dumps({"t": "live", "at": new, "late": True}) + "\n")
            slow.close()
        timer = threading.Timer(1, finish)
        timer.start()
        sr.cut_event_log()
        timer.join()
        check('"late": true' in log.read_text(), "event log: the cut waits for a writer that has the file open")

        # rows written while the cut runs: many writers, none loses one, also in the moment the file changes
        write()
        stop, wrote = threading.Event(), []
        def writer(k):
            n = 0
            while not stop.is_set():
                ol._append([dict(t="live", at=new, k=k, n=n)], str(log))
                wrote.append((k, n))
                n += 1
        threads = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
        for t in threads:
            t.start()
        for _ in range(12):
            note.unlink(missing_ok=True)
            with open(log, "a") as f:
                ol.fcntl.flock(f, ol.fcntl.LOCK_SH)
                if os.fstat(f.fileno()).st_ino == log.stat().st_ino:
                    f.write(json.dumps({"t": "queue-check-head", "at": old}) + "\n")
            sr.cut_event_log()
        stop.set()
        for t in threads:
            t.join()
        have = [(r["k"], r["n"]) for r in map(json.loads, log.read_text().splitlines()) if r["t"] == "live"]
        check(sorted(have) == sorted(wrote) and len(wrote) > 50, f"event log: {len(wrote)} rows written, {len(have)} there")
    with patch.dict(os.environ, {**env, "AGENT_OUTCOME_STATE": str(TMP / "elsewhere" / "outcomes.json")}), patch.object(sr, "EVENT_LOG_CAP", 10):
        check(sr.cut_event_log() == {}, "event log: a log whose records are kept elsewhere is never cut")


def floor_case():
    os.environ["AGENT_DISK_FLOOR_PATHS"] = str(TMP)
    os.environ["AGENT_DISK_FREE_FRACTION"] = "0.14"
    check(len(sr.below_floor()) == 1, "14% free is under the floor")
    os.environ["AGENT_DISK_FREE_FRACTION"] = "0.16"
    check(sr.below_floor() == [], "16% free is above it")
    os.environ.pop("AGENT_DISK_FREE_FRACTION")
    mh = load("machine_health", "machine_health.py")
    check(mh.DISK_USED_MAX == 100 - sr.FLOOR_FREE * 100, "machine health's disk finding uses the same floor")
    found = {f["kind"] for f in mh.findings({"m": {"disk_percent": 86, "herdr_available": True}})}
    check("disk-headroom" in found, "86% used is a disk-headroom finding")


def lost_reports_case():
    folder = sr.AGENTS / "state" / "worker-liveness" / "lost-reports"
    folder.mkdir(parents=True)
    for name, days in (("new.json", 29), ("old.json", 31)):
        (folder / name).write_text("{}")
        os.utime(folder / name, (sr.now() - days * sr.DAY,) * 2)
    check(sr.prune_reports(dry=True) == ["old.json"] and (folder / "old.json").exists(), "a dry run removes no saved report")
    check(sr.prune_reports() == ["old.json"] and [f.name for f in folder.iterdir()] == ["new.json"], "only a month-old report goes")


def hook_temp_case():
    """A killed refresh of hooks/orphan-worker-sweep.sh leaves no temp file, and old ones go after a day."""
    import signal
    import subprocess
    folder = sr.AGENTS / "state"
    folder.mkdir(parents=True, exist_ok=True)
    for name, days in (("orphan-sweep.json.11", 2), ("orphan-sweep.json.12", 0), ("orphan-sweep.json", 9),
                       ("orphan-sweep.json.bak", 9)):
        (folder / name).write_text("")
        os.utime(folder / name, (sr.now() - days * sr.DAY,) * 2)
    check(sr.prune_hook_temps(dry=True) == ["orphan-sweep.json.11"] and (folder / "orphan-sweep.json.11").exists(),
          "a dry run removes no hook temp")
    with patch.dict(os.environ, {"AGENT_SCRATCH_ROOTS": "", "AGENT_TEMP_ROOTS": "", "AGENT_NODE_CACHE_DIRS": ""}):
        check(sr.machine(set(), dry=True).get("hook_temps_removed") == ["orphan-sweep.json.11"],
              "every machine pass of the sweep removes them")
    check(sr.prune_hook_temps() == ["orphan-sweep.json.11"], "only a day-old numbered temp goes")
    check(sorted(f.name for f in folder.glob("orphan-sweep.json*"))
          == ["orphan-sweep.json", "orphan-sweep.json.12", "orphan-sweep.json.bak"], "the report and new temps stay")
    (folder / "quota").mkdir(exist_ok=True)
    for name, days in (("reading.json.3uef17u9.tmp", 2), ("reading.json.4us5gqbz.tmp", 0), ("reading.json", 9), ("his notes.tmp", 9)):
        (folder / "quota" / name).write_text("x")
        os.utime(folder / "quota" / name, (sr.now() - days * sr.DAY,) * 2)
    check((sr.prune_half_written(dry=True), sr.prune_half_written()) == (1, 1), "one half-written file, a day old, goes")
    check(sorted(f.name for f in (folder / "quota").iterdir()) == ["his notes.tmp", "reading.json", "reading.json.4us5gqbz.tmp"],
          "a new one, the file itself and any other .tmp stay")
    home = TMP / "hookhome"
    (home / ".agents" / "bin").mkdir(parents=True)
    detector = home / ".agents" / "bin" / "kill-orphan-workers.sh"
    detector.write_text("#!/bin/sh\nsleep 3\n")
    detector.chmod(0o755)
    env = {**os.environ, "HOME": str(home), "AGENT_ORPHAN_SWEEP_CACHE": str(home / "cache.json")}
    env.pop("AGENT_DELEGATED_WORKER", None)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        proc = subprocess.Popen(["bash", str(BIN.parent / "hooks" / "orphan-worker-sweep.sh"), "--refresh"], env=env)
        for _ in range(100):
            if list(home.glob("cache.json.*")):
                break
            time.sleep(0.05)
        check(bool(list(home.glob("cache.json.*"))), "the refresh writes beside the cache first")
        proc.send_signal(sig)
        proc.wait(timeout=10)
        check(list(home.glob("cache.json.*")) == [], f"a refresh stopped by {sig.name} leaves no temp file")
    subprocess.run(["bash", str(BIN.parent / "hooks" / "orphan-worker-sweep.sh"), "--refresh"], env=env, timeout=30)
    check((home / "cache.json").is_file() and list(home.glob("cache.json.*")) == [],
          "a finished refresh moves its report into place")


def shown_proof_case():
    """Recorded 2026-12-25: state/auditor/shown.jsonl grew to 576 MB in two days, a full copy of every proof at each verdict."""
    import fcntl
    folder = sr.AGENTS / "state" / "auditor"
    folder.mkdir(parents=True, exist_ok=True)
    path, note = folder / "shown.jsonl", folder / "shown.jsonl.cut"

    def row(key, days, state, proof=("PR#1",)):
        at = NOW - days * sr.DAY
        return {"at": at, "until": at, "ask": {"key": key, "quote": "his words", "state": state, "proof": list(proof), "why": "w"},
                "docs": [{"id": i, "t": NOW - 25 * sr.DAY, "kind": "pr", "text": "copied text " * 9} for i in ("PR#1", "PR#2")]}
    rows = [row("old", 20, "missing"), row("a", 6, "missing", ()), row("b", 9, "claimed"), row("a", 3, "missing", ()), row("a", 1, "done"), row("a", 0.5, "done")]
    text = "".join(json.dumps(r) + "\n" for r in rows[:5]) + "not json\n" + json.dumps(rows[5]) + "\n"
    os.environ["AGENT_AUDITOR_STATE"] = str(folder)
    score = load("ask_score", "ask_score.py")
    score.STATE = folder
    path.write_text(text + '{"half": ')
    check(sr.cut_shown() == {"bytes": path.stat().st_size}, "shown proof: a small file is left alone")
    lines = [json.loads(x) for x in text.splitlines() if x != "not json"]
    before = score.late_proof(lines)
    check(len(before) == 1, "shown proof: the fixture holds one verdict proven late")
    with patch.object(sr, "SHOWN_CAP", 10), patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(TMP / "cut-log.jsonl")}):
        with open(folder / "ask-runs.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            check("at work" in sr.cut_shown().get("skipped", "") and path.read_text().startswith(text), "shown proof: a running check is never cut")
        check(sr.cut_shown(dry=True)["left"] < len(text) and path.read_text().startswith(text) and not note.exists(), "shown proof: a dry run changes nothing")
        out = sr.cut_shown()
        left = path.read_text()
        got = [json.loads(x) for x in left.splitlines() if x.startswith('{"at"')]
        check(out["left"] == len(left.encode()) and out["archived_rows"] == 1, f"shown proof: the report counts what stays: {out}")
        check(left.endswith('{"half": ') and "not json\n" in left, "shown proof: an unfinished row and one that cannot be read stay")
        check(got[-1] == rows[5], "shown proof: the newest verdict on an ask keeps every text, for a saved case")
        check([r["ask"]["key"] for r in got] == ["a", "b", "a", "a", "a"] and "copied text" not in json.dumps(got[:-1]), "shown proof: older rows keep their order and lose the copies")
        check(score.late_proof(got) == before, "shown proof: the score reads the same late proofs")
        check('"old"' in archived(sr.AGENTS, "shown"), "shown proof: a row past 14 days moves to the archive")
        check("left" not in sr.cut_shown(), "shown proof: at most one whole read a day")
        note.unlink()
        sr.cut_shown()
        check(path.read_text() == left, "shown proof: a second cut changes nothing")
        check('"shown-proof-cut"' in (TMP / "cut-log.jsonl").read_text(), "shown proof: each cut writes its sizes to the event log")
    check([f.name for f in folder.glob("shown.jsonl.*")] == ["shown.jsonl.cut"], "shown proof: no temp file stays")


def shown_again_case():
    """A verdict that says the same again leaves one short row naming its ask: it keeps the texts of the verdict it repeats, and goes with time."""
    path = sr.AGENTS / "state" / "auditor" / "shown.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name(path.name + ".cut").unlink(missing_ok=True)
    full = lambda key, days: {"at": NOW - days * sr.DAY, "until": 1, "ask": {"key": key, "state": "missing", "proof": []}, "docs": [{"id": "x", "t": 1, "text": "copied"}]}
    again = lambda key, days: {"at": NOW - days * sr.DAY, "until": 1, "again": key}
    path.write_text("".join(json.dumps(r) + "\n" for r in [full("quiet", 16), again("quiet", 15), full("held", 16), full("alone", 9), again("held", 15), again("held", 1)]))
    with patch.object(sr, "SHOWN_CAP", 10), patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(TMP / "cut-log.jsonl")}):
        out = sr.cut_shown()
    got = [(r.get("again") or r["ask"]["key"], "again" in r, "text" in str(r.get("docs"))) for r in map(json.loads, path.read_text().splitlines())]
    check(got == [("held", False, True), ("alone", False, False), ("held", True, False)] and out["archived_rows"] == 3, f"shown proof: a repeated verdict: {got} {out}")


def main():
    hook_temp_case()
    lost_reports_case()
    relay_ask_case()
    obligations_case()
    ledger_close_case()
    transcript_index_case()
    plan_case()
    scratch_case()
    ledger_case()
    root = decisions_case()
    prompt_delta_case(root)
    caches_case()
    evidence_case()
    packed_copies_case()
    node_cache_case()
    temp_case()
    floor_case()
    telemetry_case()
    event_log_case()
    shown_proof_case()
    shown_again_case()
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
    print("FAILED" if FAILURES else "OK", f"{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
