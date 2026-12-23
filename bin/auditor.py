#!/usr/bin/env python3
"""The auditor: one strong, fresh, read-only look at a plan before its build starts, and once at the end.

contracts/agent_roles.json `auditor` is its one definition; the Orchestrator, the Reviewer, config work and the nightly
run call it here, on their own plans too (22 Dec 2026: the Orchestrator started a fix while the work it should learn from
was still running). It sees only the texts handed to it, never the chat, and approves nothing: a caller that disagrees
says why and goes on, and every approval, guard and judge a plan needs stays.

  auditor.py ask --caller orchestrator|reviewer|config|nightly --moment before|end --words FILE --plan FILE
                 [--evidence FILE]        prints the findings, then the advice; exit 0 with or without findings, 3 no answer
  auditor.py mark <id> <number> right|wrong      what became of a finding, once it is known
  auditor.py miss <id> "<what it did not say>"   Simon or an agent caught it: saved as a case the next version must catch
  auditor.py cases                               run the saved cases again after changing the instructions (one run each)
  auditor.py report [--days 14]                  runs, findings right and wrong, misses, time and tokens, per caller

Records stay in state/auditor (his words are private, the repo is public).
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_setup  # noqa: E402

STATE = Path(os.environ.get("AGENT_AUDITOR_STATE") or Path.home() / ".agents" / "state" / "auditor")
LOG, CASES = STATE / "log.jsonl", STATE / "cases"
KINDS = ("premature", "missing", "wrong-order", "misses-ask", "misses-kpi")
CAP = 60_000   # characters per text: a plan and its evidence, not a transcript
TIMEOUT_S = 600


def role():
    data = json.loads((HERE.parent / "contracts" / "agent_roles.json").read_text())
    return next(r for r in data["roles"] if r["role"] == "auditor")


def brief(words, plan, evidence, moment):
    parts = [("HIS WORDS, VERBATIM", words), ("THE PLAN, IN ORDER", plan), ("THE EVIDENCE", evidence or "none given"),
             ("THE KPIS", (HERE.parent / "KPIS.md").read_text())]
    for name, text in parts:
        if len(text) > CAP:
            raise SystemExit(f"auditor: {name.lower()} is {len(text)} characters, over {CAP}; hand it the plan, not the transcript")
    return "\n\n".join([role()["moments"][moment]] + [f"=== {name} ===\n{text.strip()}" for name, text in parts])


def model(system, text, tier=None, stub=None):
    """(the answer's JSON object or None, {seconds, tokens}); one fresh call with no tools and no chat."""
    started = time.monotonic()
    if stub is not None:  # tests
        raw, usage = stub, {}
    else:
        argv = [str(HERE / "claude-launch.py"), "-p", "--safe-mode", *agent_setup.launch_flags("anthropic", tier or role()["model_role"]),
                "--tools", "", "--no-session-persistence", "--output-format", "json", "--system-prompt", system]
        try:
            p = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=tempfile.gettempdir(),
                               env={**os.environ, "AGENT_DELEGATED_WORKER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
            out = json.loads(p.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            return None, {"seconds": round(time.monotonic() - started), "error": type(e).__name__}
        raw, usage = ("" if out.get("is_error") else out.get("result") or ""), out.get("usage") or {}
    meta = {"seconds": round(time.monotonic() - started), "tokens": sum(v for v in usage.values() if isinstance(v, int))}
    try:
        got = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        return (got, meta) if isinstance(got, dict) else (None, {**meta, "error": "unreadable"})
    except ValueError:
        return None, {**meta, "error": "unreadable"}


def call(text):
    """(findings and advice, {seconds, tokens}); the answer is None when no usable one came back."""
    got, meta = model(role()["instructions"], text, stub=os.environ.get("AGENT_AUDITOR_STUB"))
    try:
        findings = [{k: str(f[k]).strip() for k in ("kind", "step", "why", "fix")} for f in got["findings"]]
        advice = [str(a).strip() for a in got.get("advice") or []]
    except (KeyError, TypeError, AttributeError):
        return None, {"error": "unreadable", **meta}
    return {"findings": [f for f in findings if f["kind"] in KINDS],
            "advice": advice + [f"{f['step']}: {f['why']}" for f in findings if f["kind"] not in KINDS]}, meta


def log(row):
    """Whether the row was kept."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **row}, ensure_ascii=False) + "\n")
        return True
    except OSError as e:
        print(f"auditor: not recorded ({type(e).__name__})", file=sys.stderr)
        return False


def rows():
    try:
        return [json.loads(line) for line in LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def ask(a):
    texts = {k: Path(getattr(a, k)).read_text(encoding="utf-8") if getattr(a, k) else "" for k in ("words", "plan", "evidence")}
    run = uuid.uuid4().hex[:8]
    got, meta = call(brief(texts["words"], texts["plan"], texts["evidence"], a.moment))
    kept = log({"run": run, "caller": a.caller, "moment": a.moment, "texts": texts, **meta, **(got or {"failed": True})})
    if got is None:
        print(f"auditor {run}: no answer ({meta.get('error')}). Go on without it and say so.")
        return 3
    print(f"auditor {run}: {len(got['findings'])} finding(s), {meta['seconds']} s")
    for i, f in enumerate(got["findings"], 1):
        print(f"{i}. {f['kind']} | {f['step']}\n   why: {f['why']}\n   fix: {f['fix']}")
    if got["advice"]:
        print("Advice, holds nothing: " + "; ".join(got["advice"]))
    if got["findings"] and kept:
        print(f"Take each one or say why not, then record it: auditor.py mark {run} <number> right|wrong")
    return 0


def find(run):
    row = next((r for r in rows() if r.get("run") == run and "caller" in r), None)
    if not row:
        raise SystemExit(f"auditor: no run {run}")
    return row


def mark(a):
    row = find(a.run)
    if not 1 <= a.number <= len(row.get("findings") or []):
        raise SystemExit(f"auditor: run {a.run} has {len(row.get('findings') or [])} finding(s)")
    return 0 if log({"mark": a.run, "number": a.number, "right": a.verdict == "right"}) else 1


def miss(a):
    row = find(a.run)
    CASES.mkdir(parents=True, exist_ok=True)
    (CASES / f"{a.run}.json").write_text(json.dumps({"moment": row["moment"], "texts": row["texts"], "must_say": a.what},
                                                    ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    log({"miss": a.run, "what": a.what})
    print(f"saved as a case: {CASES / (a.run + '.json')}. Change the instructions in contracts/agent_roles.json, then `auditor.py cases`.")
    return 0


def cases(_):
    for path in sorted(CASES.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        got, _meta = call(brief(case["texts"]["words"], case["texts"]["plan"], case["texts"]["evidence"], case["moment"]))
        print(f"{path.stem} must say: {case['must_say']}")
        for f in (got or {"findings": []})["findings"]:
            print(f"  {f['kind']} | {f['step']}: {f['why']}")
        if got is None:
            print("  no answer")
    return 0


def summary(days, now=None):
    since = ((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=days)).isoformat()
    # one verdict per finding: the last one marked
    verdict = {(r["mark"], r["number"]): r["right"] for r in rows() if "mark" in r}
    missed = {r["miss"] for r in rows() if "miss" in r}
    out = {}
    for r in rows():
        if "caller" not in r or r["at"] < since:
            continue
        got = out.setdefault(r["caller"], dict.fromkeys(("runs", "failed", "findings", "right", "wrong", "misses", "seconds", "tokens"), 0))
        got["runs"] += 1
        got["failed"] += bool(r.get("failed"))
        got["findings"] += len(r.get("findings") or [])
        got["misses"] += r["run"] in missed
        for n in range(1, len(r.get("findings") or []) + 1):
            if (r["run"], n) in verdict:
                got["right" if verdict[r["run"], n] else "wrong"] += 1
        for k in ("seconds", "tokens"):
            got[k] += r.get(k) or 0
    return out


def report(a):
    got = summary(a.days)
    print(f"auditor, last {a.days} days" + ("" if got else ": no runs"))
    for caller, n in sorted(got.items()):
        print(f"{caller}: {n['runs']} runs ({n['failed']} failed), {n['findings']} findings: {n['right']} right, {n['wrong']} wrong, "
              f"{n['findings'] - n['right'] - n['wrong']} not marked; {n['misses']} runs missed something; {n['seconds']} s, {n['tokens']} tokens")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("ask")
    q.add_argument("--caller", required=True, choices=role()["callers"])
    q.add_argument("--moment", required=True, choices=sorted(role()["moments"]))
    q.add_argument("--words", required=True)
    q.add_argument("--plan", required=True)
    q.add_argument("--evidence", default="")
    q = sub.add_parser("mark")
    q.add_argument("run")
    q.add_argument("number", type=int)
    q.add_argument("verdict", choices=("right", "wrong"))
    q = sub.add_parser("miss")
    q.add_argument("run")
    q.add_argument("what")
    sub.add_parser("cases")
    sub.add_parser("report").add_argument("--days", type=int, default=14)
    a = p.parse_args(argv)
    return {"ask": ask, "mark": mark, "miss": miss, "cases": cases, "report": report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
