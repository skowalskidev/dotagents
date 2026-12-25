#!/usr/bin/env python3
# mainstream: {"capability":"merge-reads-its-check","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/json.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""merge_record.py: the one record of what was checked, and what was left open on purpose, per pull request and exact commit.

  merge_record.py show  --repo o/n --pr N --head SHA                       PASS, or what is still open (exit 1)
  merge_record.py waive --repo o/n --pr N --head SHA --why "<reason>" [--order ID] [--rows "Review,Money"]
                                          the live Orchestrator of the profile leaves missing evidence open, never a
                                          seen failure or a row of money, access or data
  merge_record.py waive --repo o/n --pr N --head SHA --owner --order ID    his own waiver: his logged merge order, checked,
                                          and only for the rows such an order covers
  merge_record.py take  --on MACHINE --repo o/n --pr N --head SHA          copy the results a worker's machine holds for it

One line per event in state/landing-gates.jsonl. Who writes: bin/pr-landing-gate.py (each run: the missing rows by name, both
readers' verdicts, what his order waived), hooks/intent-ledger.sh gate (tier and stages), and this file (waivers, copies).
Who reads: hooks/merge-record-guard.py before a merge, bin/ask_audit.py after it, bin/pr_status.py.
WHY: 25 Dec 2026, 27 of 34 merges had no check on the merged commit: checking and merging were two acts only memory joined, and a
decision to leave two rows open stood in a chat alone.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
MERGE_RECORD_SCHEMA = 1  # bin/ask_audit.py counts by this record from the push that brought this line
CUT, STAGE_CUT = 200, 1000


def path():
    import orchestrator_log
    return Path(orchestrator_log.log_path()).with_name("landing-gates.jsonl")


KNOWN = ("PASS", "FAIL", "N/A", "WAIVED")
UNREADABLE = "Unreadable line in the record of this commit: run the check again"


def sound(row):
    texts = all(row.get(k) is None or isinstance(row[k], str) for k in ("at", "repo", "branch", "tier", "source"))
    lists = all(row.get(k) is None or isinstance(row[k], list) and all(isinstance(t, str) for t in row[k]) for k in ("rows", "seen", "no_agent"))
    return (texts and lists and isinstance(row.get("result"), str) and row["result"] in KNOWN
            and isinstance(row.get("pr") or "", (int, str)) and isinstance(row.get("waiver") or {}, dict))


def parsed(text):
    """The rows of a record's text, oldest first. A line about a commit that is torn or holds something else than a row is a FAIL
    of its own there, until a newer run of the landing gate stands after it."""
    out, last = [], ""
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            head = re.search(r'"head": ?"([0-9a-fA-F]{7,40})', line)
            row = {"head": head[1]} if head else None
        if not isinstance(row, dict) or not isinstance(row.get("head"), str):
            continue  # a crash of the guard, or nothing that names a commit
        if not sound(row):
            row = {"at": last, "head": row["head"], "source": "gate", "result": "FAIL", "rows": [UNREADABLE], "seen": [], "no_agent": [UNREADABLE]}
        last = max(last, row.get("at") or "")
        out.append(row)
    return sorted(out, key=lambda r: r.get("at") or "")


def rows():
    """Every row, oldest first. No file is no result; one that cannot be read raises OSError."""
    try:
        return parsed(path().read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return []


def add(row):
    import orchestrator_log
    row = {"at": orchestrator_log._now(), **({"head": row["head"]} if "head" in row else {}), **row}  # the commit first: a line cut short still names it
    if row.get("source") in ("gate", "stages") and "from" not in row:  # who ran the check, so it cannot also wave it through
        row = {"terminal": os.environ.get("HC_TERMINAL_ID", ""), "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), **row}
    orchestrator_log._append([row], str(path()))
    return row


def short(texts, cut=CUT):
    return [" ".join(str(t).split())[:cut] for t in texts]


def crashes(repo, since, until):
    """The merges hooks/merge-record-guard.py let through because it crashed, between two times written as in the rows."""
    try:
        lines = path().read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    found = [json.loads(line) for line in lines if '"merge-record-crash"' in line and line.endswith("}")]
    return [r for r in found if r.get("event") == "merge-record-crash" and since <= str(r.get("at") or "") <= until
            and (not r.get("repo") or r["repo"].casefold() == repo.casefold())]


def about(found, repo, pr, head):
    """The rows of this exact commit. A result recorded without its pull request number still names the commit."""
    head = head.lower()
    return [r for r in found if len(r["head"]) >= 7 and (head.startswith(r["head"].lower()) or r["head"].lower().startswith(head))
            and (not r.get("repo") or not repo or r["repo"].casefold() == repo.casefold())
            and (not r.get("pr") or not pr or str(r["pr"]) == str(pr))]


def stands(waiver, repo, pr, head):
    """Is this waiver his: does the decision ledger hold, now, his signed merge order for this pull request under its id?"""
    if not waiver.get("order") or not waiver.get("root") or not pr:
        return False
    try:
        return bool(order_for(waiver["root"], waiver["order"], repo, pr, head))
    except (SystemExit, OSError, ValueError, KeyError, TypeError):
        return False


def left_open(mine, repo, pr, head):
    """The row texts somebody who may do so left open. Judged again at the merge: a waiver covers no row it could not cover when written."""
    out = set()
    for r in (r for r in mine if r["result"] == "WAIVED"):
        waiver, texts = r.get("waiver") or {}, r.get("rows") or []
        if waiver.get("by") == "owner":
            out |= set(covered_by_order(mine, texts)) if stands(waiver, repo, pr, head) else set()
        else:
            out |= set(texts) - set(no_agent(mine, texts))
    return out


def judge(found, repo, pr, head, before=""):
    """(True, []) when this commit may merge; else (False, what is open), and an empty list means the landing gate never ran on it.

    The newest landing-gate run decides, and the newest stage result beside it can only add to what is open: no stage result
    replaces the run or hides what it found. An N/A of the stages is no result; with his signed order it ends an older list of
    stages that did not run, and nothing else."""
    import ship_evidence
    mine = [r for r in about(found, repo, pr, head) if not before or str(r.get("at") or "") <= before]
    pr = pr or next((r["pr"] for r in mine if r.get("pr")), "")
    gate, stages = {}, {}
    for row in mine:
        if row["result"] in ("PASS", "FAIL"):
            if row.get("source") == "stages":
                stages = row
            else:
                gate = row
        elif row["result"] == "N/A" and stages.get("result") == "FAIL" and only_not_run(stages) and stands(row.get("waiver") or {}, repo, pr, head):
            stages = {}
    open_ = [t for row in (gate, stages) if row.get("result") == "FAIL"
             for t in row.get("rows") or [f"{row.get('missing') or 'some'} rows, names not kept: run the check again"]]
    rank = ship_evidence.TIER_RANK
    if stages.get("result") == "PASS" and stages.get("branch"):
        asked = [r["tier"] for r in found if r.get("branch") == stages["branch"] and r.get("tier") in rank
                 and (r.get("repo") or "").casefold() == (stages.get("repo") or "").casefold() and (not before or str(r.get("at") or "") <= before)]
        most = max(asked, key=rank.get, default="")
        if most and rank.get(stages.get("tier"), -1) < rank[most]:
            open_.append(f"Tier: the PASS is {stages.get('tier') or 'without a tier'}, below {most}, the tier recorded for this branch")
    left = left_open(mine, repo, pr, head) if open_ else set()
    open_ = [t for t in dict.fromkeys(open_) if t not in left]
    return bool(gate) and not open_, open_


def names(texts):
    return list(dict.fromkeys(t.split(":", 1)[0] for t in texts))


# --- who leaves a row open -----------------------------------------------------------------------------------------
def my_role(repo):
    """(this terminal's own role, is it the live Orchestrator of the repository's profile, that profile). Which terminal this is
    comes from HC_TERMINAL_ID, a variable a command can set, so `waive` also compares the sessions (terminal_session); the role
    comes from the live terminals. One that somebody started without a role is a "worker". None when the roles cannot be read."""
    import agent_roles
    import boundaries
    live = agent_roles.seats()
    if not live:
        return None
    try:
        profile = boundaries.profile_of("https://github.com/" + repo)
        owners = bool(boundaries.profiles()[profile]["owner"])
    except (OSError, ValueError, KeyError):
        return None
    me = live["me"]
    parent = (live["terms"].get(me["address"]) or {}).get("parent")
    role = "worker" if os.environ.get("AGENT_DELEGATED_WORKER") == "1" else me.get("role") or ("worker" if parent else "session")
    same = me.get("profile") == profile or not me.get("profile") and owners  # his own may still run without the label
    return role, role == "orchestrator" and me["address"] in live["tops"] and me.get("scope") == "project" and same, profile


def terminal_session(address):
    """The Claude session that runs in this terminal now, or "" when it cannot be read (another host, no such program)."""
    import machine_allocator
    import session_park
    import subprocess
    try:
        got = machine_allocator.run_hc(["hc", "get", address, "--json"], capture_output=True, text=True, timeout=5)
        pid = json.loads(got.stdout)["pid"] if got.returncode == 0 else 0
        return session_park.claude_session([pid, *session_park.descendants(pid)])[0] or "" if pid else ""
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return ""


def i_recorded(found, repo, pr, head):
    """Did this terminal or session write a FAIL on this commit itself?"""
    mine = {os.environ.get("HC_TERMINAL_ID"), os.environ.get("CLAUDE_CODE_SESSION_ID")} - {None, ""}
    return any(r["result"] == "FAIL" and mine & {r.get("session"), "" if r.get("from") else r.get("terminal")} for r in about(found, repo, pr, head))


def order_for(root, ident, repo, pr, head):
    """His logged merge order for exactly this pull request, or SystemExit with what is wrong. `root` holds the project's ledger."""
    import decision_ledger
    import monitoring_only
    order = decision_ledger.waiver_order(root, ident)
    if not order:
        raise SystemExit(f"merge_record: {ident} is no live merge order of his here (bin/decision_ledger.py list shows them)")
    where = order.get("repo") or monitoring_only.origin_slug(root)
    if str(order.get("pr")) != str(pr) or str(where).casefold() != repo.casefold():
        raise SystemExit(f"merge_record: order {ident} is for {where}#{order.get('pr')}, not {repo}#{pr}")
    if not decision_ledger.order_at_head(order, head):
        raise SystemExit(f"merge_record: order {ident} does not hold at {head[:12]}")
    return order


def ledger_root(folder):
    import decision_ledger
    return str(decision_ledger.root_of(folder))


def landing_gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_pr_landing_gate", HERE / "pr-landing-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


def marks(mine):
    """(rows seen to fail, rows the gate marked for no agent, rows without a mark) of the landing-gate runs on this commit."""
    runs = [r for r in mine if r["result"] == "FAIL" and r.get("source") != "stages"]
    return ({t for r in runs for t in r.get("seen") or []}, {t for r in runs for t in r.get("no_agent") or []},
            {t for r in runs if r.get("seen") is None for t in r.get("rows") or []})


NOT_RUN = re.compile(r"Stages: (?:(?:hotfix|light|standard|deep) )?Not run: (?:sk:)?[a-z]+(?:-[a-z]+)+(?:, ?(?:sk:)?[a-z]+(?:-[a-z]+)+)*\.?"
                     r"(?:; stood in for by the open PR: [\w:, -]+)?", re.I)


def only_not_run(row):
    """Does a stage result say which stages did not run, and nothing more? Every other sentence in it may be a failure somebody saw."""
    return bool(row.get("rows")) and all(NOT_RUN.fullmatch(t) and len(t) < STAGE_CUT for t in row["rows"])


def no_agent(mine, texts):
    """The open rows no agent leaves open: what was seen to fail; money, access, data and a reader's open finding, as
    bin/pr-landing-gate.py marks them; a stage result that says more than what did not run; and a check that never looked (no
    names or marks kept, a lower tier)."""
    seen, marked, bare = marks(mine)
    listed = set(landing_gate().no_agent_rows(texts))
    return [t for t in texts if t in seen | marked | bare | listed or t.startswith("Tier:") or "names not kept" in t
            or t.startswith("Stages:") and not only_not_run({"rows": [t]})]


def covered_by_order(mine, texts):
    """What his merge order alone covers: the evidence rows and text lines bin/pr-landing-gate.py names, never what was seen to fail."""
    gate, (seen, _, _) = landing_gate(), marks(mine)
    return [t for t in texts if t.split(":", 1)[0] in gate.EVIDENCE_ROWS + gate.TEXT_LINE_ROWS and t not in seen
            and gate.FOUND not in t and gate.REGRESSED not in t]


def waive(a):
    read = my_role(a.repo)
    if not read:
        print("merge_record: the roles of the live agents cannot be read, so no waiver is written. Run it again when `hc ls` answers", file=sys.stderr)
        return 2
    (role, decides, profile), found = read, rows()
    here, session = os.environ.get("HC_TERMINAL_ID", ""), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    runs = terminal_session(here) if here and session else ""
    if runs and runs != session:
        print(f"merge_record: terminal {here} runs another session than this one, so its role is not yours and no waiver is written", file=sys.stderr)
        return 2
    own = i_recorded(found, a.repo, a.pr, a.head)
    if not decides and (role == "worker" or own or not a.owner):
        print(f"merge_record: this {role} may not leave rows open" + (", and it recorded the FAIL itself" if own else "")
              + f". Who can: the live Orchestrator of the {profile} profile, or his logged order for {a.repo}#{a.pr}, which the landing "
              "gate reads when it runs again (bin/pr-landing-gate.py)", file=sys.stderr)
        return 2
    passed, open_ = judge(found, a.repo, a.pr, a.head)
    if passed or not open_:
        print("merge_record: nothing to waive, " + ("it passes" if passed else "no check ran on this commit yet"), file=sys.stderr)
        return 2
    wanted = [w.strip().casefold() for w in a.rows.split(",") if w.strip()]
    strange = [w for w in wanted if w not in [n.casefold() for n in names(open_)]]
    if strange:
        print(f"merge_record: not open: {', '.join(strange)}. Open: {', '.join(names(open_))}", file=sys.stderr)
        return 2
    chosen, mine = [t for t in open_ if not wanted or t.split(":", 1)[0].casefold() in wanted], about(found, a.repo, a.pr, a.head)
    root = ledger_root(a.root) if a.order else ""
    order = order_for(root, a.order, a.repo, a.pr, a.head) if a.order else {}
    if a.owner:
        if not order:
            print("merge_record: his waiver names his logged order: --order ID", file=sys.stderr)
            return 2
        beyond = [t for t in chosen if t not in covered_by_order(mine, chosen)]
        if beyond:
            print(f"merge_record: his merge order does not cover: {', '.join(names(beyond))}. Finish them, or the Orchestrator "
                  "decides with --why; it is then recorded as its own", file=sys.stderr)
            return 2
    elif beyond := no_agent(mine, chosen):
        print(f"merge_record: no agent leaves open what was seen to fail, a row of money, access or data, or a reader's open finding: "
              f"{', '.join(names(beyond))}. Finish it and run the check again; name the others with --rows. A stage row counts as "
              "missing only when it reads \"Not run: <stage>, <stage>\" and nothing else", file=sys.stderr)
        return 2
    elif len(a.why.split()) < 3:
        print("merge_record: say why these rows stay open: --why \"<reason>\"", file=sys.stderr)
        return 2
    row = add({"repo": a.repo, "pr": a.pr, "head": a.head, "source": "waiver", "result": "WAIVED", "rows": chosen, "waiver": {
        "by": "owner" if a.owner else role, "terminal": os.environ.get("HC_TERMINAL_ID", ""), "order": a.order, "root": root,
        "why": " ".join((order.get("quote", "") if a.owner else a.why).split())[:300]}})
    print(f"recorded: {row['waiver']['by']} leaves open on {a.repo}#{a.pr} at {a.head[:12]}: {', '.join(names(chosen))}")
    return 0


# --- results that lie elsewhere ------------------------------------------------------------------------------------
def take(a):
    """Read the same record on a worker's machine with `hc file read`. A machine he put to rest is not contacted."""
    import machine_allocator
    try:
        resting = machine_allocator.left_alone().get(a.on)
    except (OSError, ValueError, SystemExit):
        resting = "the machine list cannot be read"
    if resting:
        print(f"merge_record: {a.on} was not contacted ({resting}). Run the check here, or wait until it is back", file=sys.stderr)
        return 3
    got = machine_allocator.run_hc(["hc", "file", "read", "--on", a.on, ".agents/state/landing-gates.jsonl"], capture_output=True, text=True, timeout=30)
    if got.returncode:
        print(f"merge_record: {a.on} did not give its record: {(got.stderr or '').strip()[:200]}", file=sys.stderr)
        return 3
    here, new = about(rows(), a.repo, a.pr, a.head), 0
    known = {(r.get("at"), r.get("source") or "gate", r["result"]) for r in here}
    for row in about(parsed(got.stdout), a.repo, a.pr, a.head):
        if row["result"] in ("PASS", "FAIL") and (row.get("repo") or row.get("rows") == [UNREADABLE]) \
                and (row.get("at"), row.get("source") or "gate", row["result"]) not in known:
            add({**row, "from": a.on})
            new += 1
    print(f"{new} results taken from {a.on}")
    return show(a)


def show(a):
    passed, open_ = judge(rows(), a.repo, a.pr, a.head)
    print(f"PASS {a.repo}#{a.pr} at {a.head}" if passed else f"NOT READY {a.repo}#{a.pr} at {a.head[:12]}: "
          + ("; ".join(open_) or "no check ran on this commit"))
    return 0 if passed else 1


def stages(a):
    """One gate line of an evidence file, called by hooks/intent-ledger.sh gate once the line is written. Nothing here is proof:
    judge() counts a PASS only beside a landing-gate PASS, and a waiver only with his signed order."""
    import monitoring_only
    said = re.search(r"waived by Simon:(.*?)(?:\[order ([\w-]+)\s*\]|$)", a.reason) if a.status == "N/A" else None
    add({"repo": monitoring_only.origin_slug(a.root), "branch": a.branch, "head": a.head, "source": "stages", "tier": a.tier,
         "result": "FAIL" if a.status == "BLOCKED" else a.status, "rows": [] if a.status == "PASS" else short(["Stages: " + a.reason], STAGE_CUT),
         **({"waiver": {"by": "owner", "order": said[2] or "", "root": ledger_root(a.root) if said[2] else "", "why": " ".join(said[1].split())[:300]}} if said else {})})
    if said and not said[2]:
        print("merge_record: a merge reads no waiver without his signed order: end the reason with [order <id>]", file=sys.stderr)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, does in (("show", show), ("waive", waive), ("take", take)):
        q = sub.add_parser(name)
        q.add_argument("--repo", required=True)
        q.add_argument("--pr", required=True, type=int)
        q.add_argument("--head", required=True, type=str.lower)
        q.set_defaults(does=does)
        if name == "waive":
            q.add_argument("--rows", default="", help="names, comma separated; without it every open row")
            q.add_argument("--why", default="")
            q.add_argument("--order", default="")
            q.add_argument("--owner", action="store_true")
            q.add_argument("--root", default=os.getcwd(), help="a checkout of the project his order was logged in")
        if name == "take":
            q.add_argument("--on", required=True)
    q = sub.add_parser("stages")
    for name in ("branch", "head", "status", "tier", "reason"):
        q.add_argument("--" + name, default="")
    q.add_argument("--root", default=os.getcwd())
    q.set_defaults(does=stages)
    a = p.parse_args(argv)
    if a.cmd != "stages" and not (re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo) and re.fullmatch(r"[0-9a-f]{40}", a.head)):
        p.error("--repo is owner/name and --head the full commit")
    return a.does(a)


if __name__ == "__main__":
    sys.exit(main())
