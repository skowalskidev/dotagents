#!/usr/bin/env python3
# mainstream: {"capability":"verify-before-answer","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":159601,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-17","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.352 released 2026-12-17"},"decision":{"kind":"extend"}}
"""Verify before answering: a reply's NEW recommendation, verdict or step for Simon rests on a read.

references/research.md § Verify before answering owns the rule; this is its Stop backstop (a Claude Code
command Stop hook), called from bin/obligations.py's Stop handler (one Stop owner). It checks only lines
that are new against the previous reply, so a repeated pending ask never re-blocks. Three mechanical checks:

  A. A new recommendation, Yay/Nay verdict or `Your part:` / `Action needed:` step, and this turn ran no read at all
     (a worker's report pasted in is a second-hand summary, not a read).
  B. A new step asking Simon to act in a named vendor (sign in, open its page, check a setting yourself)
     with no read of that vendor's own docs or a connector resolve in the window: the step may be unneeded.
  C. A new recommendation to adopt a repo or package with no refutation read of it in the window (a search
     for its issues, limits or alternatives, or its GitHub issues) or no best-approach verification run.

A line starting `guess:` is exempt (rules/communication.md). Stop retries (stop_hook_active) and delegated
workers pass; the parent verifies a worker's report before relaying it.
WHY: one session's four first answers were corrected after delivery: a relayed worker inference stated as
fact with a "lock in" recommendation (zero reads that turn), a "check the setting yourself" step the vendor's
docs made unnecessary, and a package adoption recommended before its refutation search.

CLI: `answer_verification.py replay <transcript> <line>` prints the verdict for the main-chain reply at that
1-based transcript line, judged only against the entries before it (the acceptance replay).
"""
import json
import os
import re
import sys
from pathlib import Path

WINDOW_S = 6 * 3600          # how far back an owner-docs or refutation read still counts
MAX_BYTES = 32 * 1024 * 1024  # tail read cap, as obligations.ran_pr_status_this_turn uses

DECISION = re.compile(r"\(recommended\)|^\W*(?:Yay|Nay):|^\W*(?:Action needed|Your part[^:\n]{0,30}):(?!\W*(?:none|nothing|no\b|(?:just )?(?:leave|keep|wait|stay)\b))", re.I | re.M)
# "Your part: leave the phone plugged in" keeps things as they are: no new step to verify.
HUMAN = re.compile(r"\byourself\b|\b(?:sign|log)[ -]?(?:in|on)\b|\breconnect\b|"
                   r"\bopen\b.{0,60}\b(?:dashboard|settings|page|console|portal)\b|"
                   r"\bcheck\b.{0,80}\b(?:page|settings?|toggle|dashboard|console)\b", re.I)
# A line that asks Simon to do it, as opposed to a line that reports a step was dropped or done.
ASKS = re.compile(r"^\W*(?:Action needed|Your part[^:\n]{0,30}):|^\W*\d+[.)]\s|\byou(?:'ll)? (?:need|must|should|have) to\b|\bneeds? you to\b|"
                  r"\byourself\b|^\W*(?:open|sign|log|check|go to|visit|reconnect)\b", re.I)
NEGATED = re.compile(r"\b(?:no|not|never|don'?t|without)\b.{0,20}\b(?:sign|log|open|check)", re.I)
ADOPT = re.compile(r"\b(?:build (?:on|off)|switch(?:ing)? to|adopt|move\b.{0,40}\bonto|replace\b.{0,40}\bwith|go with|use)\b", re.I)
GITHUB = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)", re.I)
REFUTE = re.compile(r"\b(?:known issues|problems?|limitations?|downsides?|drawbacks?|criticism|complaints?|bugs?|vs\.?|versus|"
                    r"alternatives?|why not|broken|risks?|cons|fails?|failures?)\b", re.I)
VERIFY_SKILL = "meta-verify-best-most-popular-approaches-online"
# Bash programs that act or message but read nothing a claim could rest on.
NON_READ = re.compile(r"^(?:timeout\s+\d+\s+)?(?:hc\s+(?:send|kill|run|spawn|focus|rename)|sleep|echo|printf|true|"
                      r"cat\s*>|tee\b|mkdir|touch|python3\s+\S*(?:skill_event|obligations|workflow-dashboard|"
                      r"scheduled_tasks|decision_ledger|work_queue|worker_launch|config_branches)\.py|\S*intent-ledger\.sh)")
VENDORS = {"github", "slack", "stripe", "supabase", "linear", "hostinger", "firebase", "revenuecat", "apple",
           "app store connect", "google play", "google cloud", "gcloud", "aws", "vercel", "cloudflare", "twilio",
           "sendgrid", "posthog", "sentry", "mixpanel", "amplitude", "hubspot", "intercom", "shopify", "paypal",
           "notion", "figma", "openai", "anthropic", "gmail", "tailscale", "docker", "netlify", "heroku"}


def _vendors():
    names = set(VENDORS)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from connector_fallback import SERVICE_NAMES
        names |= set(SERVICE_NAMES)
    except Exception:  # the catalog is optional context, never a reason to fail Stop
        pass
    return names


def _ts(entry):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(entry.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _content(entry):
    return (entry.get("message") or {}).get("content")


def _is_input(entry):
    """A typed prompt or a pasted report: the start of a turn (tool results and meta entries are not)."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    origin = entry.get("origin")
    if origin and not (isinstance(origin, dict) and origin.get("kind") == "human"):
        return False
    content = _content(entry)
    return isinstance(content, str) or (isinstance(content, list) and not any(
        isinstance(c, dict) and c.get("type") == "tool_result" for c in content))


def _text(entry):
    content = _content(entry)
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")


def _tools(entry):
    content = _content(entry)
    return [c for c in content or [] if isinstance(c, dict) and c.get("type") == "tool_use"] if isinstance(content, list) else []


def is_read(tool):
    name, args = str(tool.get("name", "")), tool.get("input") or {}
    if name in ("Read", "Grep", "Glob", "WebFetch", "WebSearch", "NotebookRead") or name.startswith("mcp__"):
        return not re.search(r"(?:send|post|create|update|delete|reply|draft)", name.split("__")[-1], re.I)
    if name in ("Bash", "exec_command"):
        cmd = str(args.get("command") or args.get("cmd") or "").strip()
        segments = [s.strip() for s in re.split(r"&&|\|\||;|\n", cmd) if s.strip()]
        return any(not NON_READ.match(s) for s in segments)
    return False


def _tool_text(tool):
    args = tool.get("input") or {}
    keys = ("command", "cmd", "url", "query", "prompt", "skill", "pattern")
    return " ".join(str(args.get(k, "")) for k in keys) + " " + str(tool.get("name", ""))


def context(entries):
    """(reads this turn, tools in the window, previous reply text) from parsed entries, oldest first."""
    turn_reads, window, previous, in_turn, newest = 0, [], "", True, None
    for e in reversed(entries):
        if e.get("isSidechain"):
            continue
        stamp = _ts(e)
        newest = newest or stamp
        if newest and stamp and newest - stamp > WINDOW_S:
            break
        if in_turn and _is_input(e):
            in_turn = False
            continue
        if e.get("type") != "assistant":
            continue
        tools = _tools(e)
        window += tools
        if in_turn:
            turn_reads += sum(is_read(t) for t in tools)
        elif not previous and _text(e).strip():
            previous = _text(e)
    return turn_reads, window, previous


def _norm(line):
    return re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()


def _prose(text):
    """Lines outside fenced code blocks: a brief or command shown to Simon is not a claim to him."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            out.append(line)
    return out


def new_lines(reply, previous):
    seen = {_norm(x) for x in previous.splitlines()}
    return [x for x in _prose(reply) if x.strip() and _norm(x) not in seen
            and not re.match(r"^\W*guess:", x, re.I)]


def problems(reply, entries):
    """Reasons the reply's new lines are unverified, judged against the entries before it."""
    turn_reads, window, previous = context(entries)
    lines = new_lines(reply, previous)
    out = []
    decisions = [x for x in lines if DECISION.search(x)]
    human = [x for x in lines if HUMAN.search(x) and ASKS.search(x) and not NEGATED.search(x)]
    if (decisions or human) and not turn_reads:
        first = (decisions or human)[0].strip()[:160]
        out.append("Verify before answering: this reply makes a new call or step for Simon (" + first + ") but this "
                   "turn ran no read. Re-read the claim it rests on at its primary source (code, prod data, connector, "
                   "owner docs) and check a decision-driving claim a second way; a worker's report is second-hand. "
                   "Or mark the line `guess:` (references/research.md § Verify before answering).")
    text_window = " ".join(_tool_text(t) for t in window).lower()
    for line in human:
        low = line.lower()
        for vendor in sorted(v for v in _vendors() if re.search(r"(?<![\w-])" + re.escape(v) + r"(?![\w-])", low)):
            docs = [t for t in window if t.get("name") in ("WebFetch", "WebSearch") and vendor in _tool_text(t).lower()]
            route = "connector_registry.py resolve " + vendor.split()[0] in text_window
            if not docs and not route:
                out.append(f"Verify before answering: the step asks Simon to act in {vendor} ({line.strip()[:120]}) with no "
                           f"read of {vendor}'s own docs and no connector resolve in the last 6 h. Read its docs for whether "
                           "the step is needed at all and for an API route, then ask only what no agent route can do.")
                break
    verified = VERIFY_SKILL in text_window
    for line in decisions:
        if not ADOPT.search(line):
            continue
        for owner, repo in sorted({(o, r.rstrip(".)")) for o, r in GITHUB.findall(line)}):
            name = repo.lower()
            refuted = any(name in _tool_text(t).lower() and (REFUTE.search(_tool_text(t)) or "/issues" in _tool_text(t))
                          for t in window)
            if not (refuted and verified):
                missing = [m for m, ok in (("a refutation read (its issues, limits or alternatives)", refuted),
                                           ("/sk:" + VERIFY_SKILL, verified)) if not ok]
                out.append(f"Verify before answering: the reply recommends adopting {owner}/{repo} without "
                           + " and ".join(missing) + " in the last 6 h. Run them, plus the reuse-first gate, before the pick.")
    return list(dict.fromkeys(out))


def _entries_tail(path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import transcript_index
    rows, newest = [], None
    for raw in transcript_index.reverse_lines(str(path), max_bytes=MAX_BYTES):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        rows.append(e)
        stamp = _ts(e)
        newest = newest or stamp
        if newest and stamp and newest - stamp > WINDOW_S:
            break
    return rows[::-1]


def stop_reason(said, payload):
    """One Stop block reason, or '' (fails open on any read error: a backstop, not a boundary)."""
    if payload.get("stop_hook_active") or os.environ.get("AGENT_DELEGATED_WORKER") == "1" or not said:
        return ""
    path = payload.get("transcript_path")
    if not path or not os.access(path, os.R_OK):  # reverse_lines yields nothing for a missing file
        return ""
    try:
        entries = _entries_tail(path)
        # Judge the final reply against what came before it: drop its own trailing text-only entries.
        while entries and entries[-1].get("type") == "assistant" and not _tools(entries[-1]):
            entries.pop()
        return " ".join(problems(said, entries))
    except Exception:  # noqa: BLE001 - Stop never fails on a backstop read error
        return ""


def replay(path, line_no):
    entries, reply = [], ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, raw in enumerate(f, 1):
            if n < line_no - 20000:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if n == line_no:
                reply = _text(e)
                break
            entries.append(e)
    return problems(reply, entries)


def main(argv):
    if len(argv) == 3 and argv[0] == "replay":
        found = replay(argv[1], int(argv[2]))
        print("CAUGHT" if found else "PASS")
        for p in found:
            print("-", p)
        return 0
    print("usage: answer_verification.py replay <transcript> <line>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
