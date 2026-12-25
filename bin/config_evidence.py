#!/usr/bin/env python3
"""Corroborate a config learning against local records before the config changes.

WHY: Simon, 10 Dec 2026: every config change must check "what has and hasn't worked for us locally based on
session history, log history, chat history ... so that we can fix at the root causes ... automatically every
time". An earlier fix that recurred was wrong or unenforced; only the local record shows that.

METHOD (references/session-performance.md § Local evidence for a config change owns it):
  1. Simon's typed words and hook refusals in every Claude Code transcript, this machine's and the pulled
     state/remote-evidence copies (rg prefilter, then only the
     matched lines are parsed; lines over MAX_LINE bytes are injected config text, never typed words),
     plus the archived typed streams that outlive Claude Code's cleanup sweep.
  2. Prior fixes: `git log` of the config repo whose message matches a term, with each one's KPI: line.
     A fix is HELD when no typed word or refusal on the concern is dated after it, else RECURRED.
  3. Ledgers and logs: finish-line verdicts, obligation events, decision relays, orchestrator log, every
     intent ledger and its sibling decisions.jsonl / config-lessons.md, the ledger archive, config logs.
  4. KPIs: the SLOs the newest kpi-history row misses (bin/kpi.py writes it).

Usage: config_evidence.py gather --term "land check" --term KPI [--since 2026-10-01] [--json]
Prints an evidence table and a ready `Evidence:` block for the commit body. Counts, dates and SHAs only plus
at most 3 snippets of 120 characters per source; never a secret value (snippets come from typed words).
"""

import argparse
import datetime as dt
import gzip
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from decision_ledger import typed_only  # noqa: E402  the one home of what counts as Simon's words
from typed_messages import typed_origin  # noqa: E402

HOME = Path.home()
AGENTS = Path(os.environ.get("AGENTS_HOME", HOME / ".agents"))
MAX_LINE = 100_000          # a typed message longer than this is a paste of config, not a correction
SNIPPETS = 3
REFUSAL = re.compile(r"^(Error: )?\S*(PreToolUse|PostToolUse|Stop|UserPromptSubmit|SubagentStop)\S* hook (error|blocking)|hook blocking error|"
                     r"^Permission to use \S+ has been denied", re.I)
SCRATCH = ("/private/tmp/", "/tmp/", "/var/tmp/", "/private/var/folders/")


def _ts(value):
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%d")
    return str(value or "")[:10]


def _match(text, terms):
    low = text.lower()
    return any(t.lower() in low for t in terms)


def _rg(terms, paths, *extra):
    paths = [str(p) for p in paths if Path(p).exists()]
    if not paths:
        return []
    cmd = ["rg", "-i", "-F", "--no-heading", "--with-filename", "-N", "--max-columns", str(MAX_LINE),
           "--max-columns-preview", *extra]
    for t in terms:
        cmd += ["-e", t]
    out = subprocess.run(cmd + paths, capture_output=True, text=True, errors="replace")
    if out.returncode > 1:
        sys.exit(f"config_evidence: rg failed: {out.stderr.strip()[:300]}")
    rows = []
    for line in out.stdout.splitlines():
        path, sep, body = line.partition(":")
        if sep and not body.endswith("[... omitted end of long line]") and "[Omitted long line" not in body:
            rows.append((path, body))
    return rows


def _typed_text(obj):
    """Simon's own words in a transcript entry, or None: tool results, meta, sidechains, injected tags, a compaction
    summary, a task notification or peer delivery, and pasted or relayed text, by the same rules as
    bin/typed_messages.py (2026-12-12: compaction summaries counted as typed words and marked fixes RECURRED)."""
    if (obj.get("type") != "user" or obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary")
            or not typed_origin(obj)):
        return None
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip() or content.lstrip().startswith("<"):
        return None
    return typed_only(content) or None


def _refusal_text(obj):
    if obj.get("type") != "user":
        return None
    res = obj.get("toolUseResult")
    text = res if isinstance(res, str) else ""
    for b in (obj.get("message") or {}).get("content") or []:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            c = b.get("content")
            text += c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
    head = text.lstrip()[:400]
    return text if REFUSAL.search(head) else None


def transcripts(terms, projects, since):
    typed, refusals, seen = [], [], set()
    remote = AGENTS / "state" / "remote-evidence"   # other machines' transcripts, pulled by config_home.py pull
    for path, body in _rg(terms, [projects, remote], "-z", "--glob", "*.jsonl", "--glob", "*.jsonl.gz", "--glob", "!**/subagents/**"):
        try:
            obj = json.loads(body)
        except ValueError:
            continue
        day = _ts(obj.get("timestamp"))
        if since and day < since:
            continue
        session = Path(path).stem
        text = _typed_text(obj)
        if text is not None and _match(text, terms) and (text, day) not in seen:
            seen.add((text, day))
            typed.append({"date": day, "session": session[:8], "text": " ".join(text.split())[:120]})
            continue
        text = _refusal_text(obj)
        if text is not None and _match(text, terms):
            refusals.append({"date": day, "session": session[:8], "text": " ".join(text.split())[:120]})
    for path, body in _rg(terms, [AGENTS / "state" / "ledger-archive" / "typed"], "-z"):
        try:
            text, *_rest = json.loads(body)
            day = _ts(_rest[-1]) if _rest else ""
        except (ValueError, TypeError):
            continue
        if isinstance(text, str) and _match(text, terms) and (not since or day >= since) and (text, day) not in seen:
            seen.add((text, day))
            typed.append({"date": day, "session": Path(path).name[:8], "text": " ".join(text.split())[:120]})
    return sorted(typed, key=lambda r: r["date"]), sorted(refusals, key=lambda r: r["date"])


def prior_fixes(terms, repo, since):
    cmd = ["git", "-C", str(repo), "log", "--no-merges", "-i", "--format=%H%x1f%ad%x1f%s%x1f%b%x1e",
           "--date=short"] + [f"--grep={t}" for t in terms]
    if since:
        cmd.append(f"--since={since}")
    out = subprocess.run(cmd, capture_output=True, text=True)
    fixes = []
    for rec in filter(str.strip, out.stdout.split("\x1e")):
        sha, date, subject, body = (rec.strip("\n").split("\x1f") + ["", "", "", ""])[:4]
        kpi = next((ln.strip() for ln in body.splitlines() if ln.strip().startswith("KPI:")), "")
        fixes.append({"sha": sha[:12], "date": date, "subject": subject[:100], "kpi": kpi[:120]})
    return fixes


def ledger_sources():
    state = AGENTS / "state"
    paths = [state / n for n in ("finish-line-verdicts.jsonl", "obligation-events.jsonl", "decision-relays.jsonl",
                                 "orchestrator-log.jsonl")]
    paths += [AGENTS / "logs", AGENTS / ".git" / "agent-config-postmerge.jsonl"]
    listed = state / "obligation-ledgers.txt"
    if listed.exists():
        for line in listed.read_text().splitlines():
            ledger = Path(line.strip())
            if line.strip() and ledger.exists() and not line.strip().startswith(SCRATCH):
                paths.append(ledger)
                for sib in ("decisions.jsonl", "config-lessons.md"):
                    if (ledger.parent / sib).exists():
                        paths.append(ledger.parent / sib)
    return paths


def ledgers(terms):
    counts = {}
    for path, _body in _rg(terms, ledger_sources()):
        counts[path] = counts.get(path, 0) + 1
    for path, _body in _rg(terms, [AGENTS / "state" / "ledger-archive"], "-z", "--glob", "!typed/**"):
        counts[path] = counts.get(path, 0) + 1
    home = str(HOME)
    return sorted(((p.replace(home, "~"), n) for p, n in counts.items()), key=lambda r: -r[1])


def kpi_misses():
    hist = AGENTS / "state" / "kpi-history.jsonl"
    try:
        last = json.loads(hist.read_text().strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return []
    return [f"{k} {v['value']} vs {v['target']}" for k, v in (last.get("slo") or {}).items() if not v.get("met")]


def verdicts(fixes, occurrences):
    """HELD when nothing on the concern is dated after the fix; RECURRED names how often and when last."""
    for fix in fixes:
        later = [o["date"] for o in occurrences if o["date"] > fix["date"]]
        fix["verdict"] = f"RECURRED {len(later)}x, last {max(later)}" if later else "HELD"
    return fixes


def gather(terms, projects, repo, since):
    typed, refusals = transcripts(terms, projects, since)
    fixes = verdicts(prior_fixes(terms, repo, since), typed + refusals)
    return {"terms": terms, "since": since, "typed": typed, "refusals": refusals, "fixes": fixes,
            "ledgers": ledgers(terms), "kpiMisses": kpi_misses()}


def _span(rows):
    return f"{len(rows)} ({rows[0]['date']} to {rows[-1]['date']})" if rows else "0"


def render(ev):
    q = ", ".join(f'"{t}"' for t in ev["terms"]) + (f" since {ev['since']}" if ev["since"] else "")
    out = [f"## Local evidence: {q}", "", "| Source | Found |", "|---|---|",
           f"| Typed words (transcripts + typed archive) | {_span(ev['typed'])} |",
           f"| Hook refusals | {_span(ev['refusals'])} |",
           f"| Prior config fixes (git log) | {len(ev['fixes'])} |",
           f"| Ledger and log lines | {sum(n for _, n in ev['ledgers'])} in {len(ev['ledgers'])} files |",
           f"| KPI SLOs missed (newest kpi-history row) | {'; '.join(ev['kpiMisses']) or 'none'} |", ""]
    for name in ("typed", "refusals"):
        for r in ev[name][-SNIPPETS:]:
            out.append(f"- {name} {r['date']} {r['session']}: {r['text']}")
    if ev["fixes"]:
        out += ["", "| Prior fix | Date | Subject | KPI | Held? |", "|---|---|---|---|---|"]
        out += [f"| {f['sha']} | {f['date']} | {f['subject']} | {f['kpi'] or '-'} | {f['verdict']} |"
                for f in ev["fixes"][:15]]
    for path, n in ev["ledgers"][:8]:
        out.append(f"- ledger {path}: {n}")
    out += ["", "Evidence block for the commit body (edit the root-cause line):", "", evidence_block(ev)]
    return "\n".join(out)


def evidence_block(ev):
    q = "; ".join(ev["terms"])
    occ = ev["typed"] + ev["refusals"]
    lines = ["Evidence:"]
    if occ:
        dates = sorted({o["date"] for o in occ})
        lines.append(f"- occurrences: {len(ev['typed'])} typed, {len(ev['refusals'])} refusals, "
                     f"{dates[0]} to {dates[-1]} (terms: {q})")
    else:
        lines.append(f"- occurrences: none found: transcripts, typed archive, hook refusals for {q}")
    if ev["fixes"]:
        lines += [f"- prior fix {f['sha']} {f['date']}: {f['verdict']}" for f in ev["fixes"][:6]]
    else:
        lines.append(f"- prior fixes: none found: git log -i --grep {q}")
    lines.append("- root cause: <evidence chain: what failed, why the earlier fix did not hold, what enforces it now>")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gather", help="evidence table + Evidence: block for one learning")
    g.add_argument("--term", action="append", required=True, help="a phrase the failure shows up as (repeat)")
    g.add_argument("--since", default="", help="YYYY-MM-DD, default all history")
    g.add_argument("--projects", default=str(HOME / ".claude" / "projects"))
    g.add_argument("--repo", default=str(AGENTS))
    g.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    ev = gather(args.term, Path(args.projects), Path(args.repo), args.since)
    print(json.dumps(ev, indent=1) if args.json else render(ev))


if __name__ == "__main__":
    main()
