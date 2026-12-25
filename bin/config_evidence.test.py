#!/usr/bin/env python3
"""bin/config_evidence.py on a synthetic transcript, typed archive, ledger and git repo.

Pins: typed words are found and tool results, injected tags and subagent transcripts are not; a hook refusal
is counted; a prior fix with a later occurrence is RECURRED and one without is HELD; ledgers and the KPI misses
are read; the Evidence: block passes bin/config-land-check.py's own evidence_missing.
"""
import gzip
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILS = []


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def entry(kind, ts, content, **extra):
    return json.dumps({"type": kind, "timestamp": ts, "message": {"content": content}, **extra}) + "\n"


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        agents, projects = tmp / "agents", tmp / "projects" / "-p"
        (agents / "state" / "ledger-archive" / "typed" / "-p").mkdir(parents=True)
        (agents / "logs").mkdir()
        projects.mkdir(parents=True)
        (projects / "sess1.jsonl").write_text(
            entry("user", "2026-11-01T10:00:00Z", "the widget drift happened again, fix the root")
            + entry("user", "2026-12-05T10:00:00Z", [{"type": "text", "text": "widget drift still there"}])
            + entry("user", "2026-12-06T10:00:00Z", "<system-reminder>widget drift rule text</system-reminder>")
            + entry("user", "2026-12-06T11:00:00Z", [{"type": "tool_result", "content": "widget drift in a file"}])
            + json.dumps({"type": "user", "timestamp": "2026-12-07T10:00:00Z", "toolUseResult":
                          "Error: PreToolUse:Bash hook error: Blocked: widget drift guard",
                          "message": {"content": [{"type": "tool_result", "content": "x"}]}}) + "\n"
            + entry("assistant", "2026-12-08T10:00:00Z", "widget drift")
            + entry("user", "2026-12-08T11:00:00Z", "This session is being continued from a previous conversation. "
                    "Summary: widget drift fixed", isCompactSummary=True)
            + entry("user", "2026-12-08T12:00:00Z", "worker report: widget drift done",
                    origin={"kind": "task-notification"}))
        (projects / "sess1" / "subagents").mkdir(parents=True)
        (projects / "sess1" / "subagents" / "a.jsonl").write_text(entry("user", "2026-12-09T10:00:00Z", "widget drift brief"))
        with gzip.open(agents / "state" / "ledger-archive" / "typed" / "-p" / "old.typed.jsonl.gz", "wt") as f:
            f.write(json.dumps(["an old widget drift report", [], True, 0, "2026-08-01T09:00:00Z"]) + "\n")
        (agents / "state" / "finish-line-verdicts.jsonl").write_text('{"reason": "widget drift fixed"}\n')
        (agents / "state" / "kpi-history.jsonl").write_text(json.dumps(
            {"slo": {"coverage.reAskRate": {"value": 0.2, "target": 0.02, "met": False},
                     "quality.reworkRate": {"value": 0.0, "target": 0.05, "met": True}}}) + "\n")
        remote = agents / "state" / "remote-evidence" / "box" / "claude" / "projects" / "-p"
        remote.mkdir(parents=True)
        with gzip.open(remote / "far.jsonl.gz", "wt") as f:  # a packed copy (bin/state_retention.py pack_evidence)
            f.write(entry("user", "2026-10-15T10:00:00Z", "widget drift on the other machine"))
        repo = tmp / "repo"
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for date, msg in (("2026-10-01T00:00:00", "fix(widget): stop widget drift\n\nKPI: quality +"),
                          ("2026-12-10T00:00:00", "fix(widget): enforce widget drift guard")):
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", msg],
                           env={**env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}, check=True)

        os.environ["AGENTS_HOME"] = str(agents)
        ev_mod = load("config_evidence", HERE / "config_evidence.py")
        ev = ev_mod.gather(["Widget Drift"], tmp / "projects", repo, "")
        dates = [r["date"] for r in ev["typed"]]
        check(dates == ["2026-08-01", "2026-10-15", "2026-11-01", "2026-12-05"],
              f"typed words: archive + packed copy + string + text-block only, got {dates}")
        check([r["date"] for r in ev["refusals"]] == ["2026-12-07"], f"one hook refusal, got {ev['refusals']}")
        verdicts = {f["subject"]: f["verdict"] for f in ev["fixes"]}
        check(verdicts.get("fix(widget): stop widget drift", "").startswith("RECURRED 4x"),
              f"a fix with later occurrences is RECURRED: {verdicts}")
        check(verdicts.get("fix(widget): enforce widget drift guard") == "HELD", f"a fix with none after is HELD: {verdicts}")
        check(any(f["kpi"] == "KPI: quality +" for f in ev["fixes"]), "the prior fix's KPI line is read")
        check(any("finish-line-verdicts" in p for p, _ in ev["ledgers"]), f"ledgers are read: {ev['ledgers']}")
        check(ev["kpiMisses"] == ["coverage.reAskRate 0.2 vs 0.02"], f"KPI misses: {ev['kpiMisses']}")
        text = ev_mod.render(ev)
        check("| Prior fix | Date |" in text and "Evidence:" in text, "render prints the table and the block")

        lc = load("config_land_check", HERE / "config-land-check.py")
        body = ev_mod.evidence_block(ev) + "\n\nPractice: n/a: fixture"
        check(lc.evidence_missing(body) == "", f"the generated block passes the land check: {lc.evidence_missing(body)}")
        empty = ev_mod.gather(["no such phrase anywhere"], tmp / "projects", repo, "")
        body = ev_mod.evidence_block(empty) + "\n\nPractice: n/a: fixture"
        check(lc.evidence_missing(body) == "", "a none-found block passes the land check")
    if FAILS:
        print("\n".join(f"FAIL: {f}" for f in FAILS))
        return 1
    print("config_evidence: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
