#!/usr/bin/env python3
"""
A worker says a PR is ready to merge only when its ledger holds the gate PASS that makes it so.

PreToolUse (Bash). A `hc send <terminal> "<text>"` whose text is a merge hand-back, `ready: merge #N at <sha>`
or `queue #N at <sha>`, passes only when this session's ledger (hooks/intent-ledger.sh gates) holds, at that
exact head, a newest gate record that is a PASS at a named tier, at or above the highest tier any record names
for that branch. Otherwise it denies, naming what is missing:
the head, the record found (BLOCKED, N/A or a PASS below the branch's tier) and its reason. CI needs no second
read: intent-ledger.sh records a PASS for a branch with an open PR only when bin/pr-ci-wait.py --once
finds terminal acceptable checks plus executed validation on that sha. Known metadata-only or skipped
validation cannot create a PASS; named required jobs must succeed. This remains execution proof,
not a claim that arbitrary successful job names cover the project's entire verification scope.
WHY: 2026-12-10, three workers sent "ready" for #2076 (gate BLOCKED standard at that head), #2057 (CI red) and
#2036/#2065 (PASS light where standard was required); each cost Simon a merge round trip.

Prompt (`ready-claim-guard.py context`) checks the previous remote report and supplies
quiet context for an unbacked ready claim. Stop is silent. PreToolUse still prevents an
unbacked ready hand-back, and the parent still verifies a report before acting.

The orchestrator's half, before it relays a worker's ready to Simon:
  hc file read --on <machine> <worker checkout>/.context/intent-ledger.md \
    | python3 ~/.agents/hooks/ready-claim-guard.py verify <sha> --ledger -
  exit 0 prints `PASS <tier> at <head> on <branch>`; exit 1 prints the missing part; exit 2 a read or usage error.

Fails OPEN on malformed hook input and on a command with no hand-back shape; a hand-back whose ledger cannot be
read is denied, since the claim cannot be backed.
"""

import argparse
import importlib.util
import json
import os
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The two merge hand-back shapes a worker sends up (references/parallelization.md § Worker ready claims).
# A line opening with "ready" that names a PR, a merge, a gate or a PASS ("ready: merge #2076 at 566ec260b",
# "ready: gate PASS at 2e6acd14c"), or opening with "queue #N".
CLAIM = re.compile(r"^\W*(?:REPORT TO ORCHESTRATOR:\W*)?(?:ready\b(?=[^\n]*(?:#\d|\bmerge|\bgate\b|\bPASS\b))|queue\s+(?=#\d))([^\n]*)", re.I | re.M)
PR = re.compile(r"#(\d+)\b")
REPORT = re.compile(r"^\W*REPORT TO ORCHESTRATOR:", re.I)
HEAD = re.compile(r"\bat\s+([0-9a-f]{7,40})\b")


def _evidence():
    """bin/ship_evidence.py: the owner of readiness record parsing and tier ranks."""
    spec = importlib.util.spec_from_file_location("_ship_evidence", HERE.parent / "bin" / "ship_evidence.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def hc_texts(command: str) -> list:
    """The TEXT argument of every `hc send` in the command, as the shell would pass it."""
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        return []
    texts = []
    for i, w in enumerate(words[:-1]):
        if (w == "hc" or w.endswith("/hc")) and words[i + 1] == "send":
            args, j = [], i + 2
            while j < len(words) and words[j] not in ("&&", "||", ";", "|"):
                if words[j] in ("--if", "--timeout"):
                    j += 2
                    continue
                if not words[j].startswith("--"):
                    args.append(words[j])
                j += 1
            if len(args) >= 2:
                texts.append(" ".join(args[1:]))
    return texts


def claims(text: str) -> list:
    """[(pr, sha or "")] for each merge hand-back line in the text."""
    out = []
    for m in CLAIM.finditer(text):
        pr, head = PR.search(m.group(1)), HEAD.search(m.group(1))
        out.append((pr.group(1) if pr else "?", head.group(1).lower() if head else ""))
    return out


def verdict(records: list, sha: str, rank: dict) -> tuple:
    """(ok, line) for a claim at sha over gate records [(branch, head, status, tier, reason, ...)] in file order."""
    on_head = [r for r in records if r[1].lower().startswith(sha)]
    if not on_head:
        return False, (f"no gate record is at {sha}. Run the ship gate at the branch's tier on that exact head and "
                       "record it with `intent-ledger.sh gate <branch> <sha> PASS <tier> ...`")
    if len({r[1] for r in on_head}) > 1:
        return False, f"{sha} matches more than one recorded head; send the full 40-character sha"
    branch, head = on_head[-1][0], on_head[-1][1]
    status, tier, reason = on_head[-1][2], on_head[-1][3] or "", " ".join(str(on_head[-1][4]).split())[:160]
    tiers = [r[3] for r in records if r[0] == branch and r[3] in rank]
    required = max(tiers, key=rank.get) if tiers else ""
    if status != "PASS":
        return False, (f"the newest gate record at {head[:12]} on {branch} is {status} {tier or '(no tier)'}"
                       + (f": {reason}" if reason else "") + ". Fix what it names, then gate the head again")
    if tier not in rank:
        return False, f"the PASS at {head[:12]} on {branch} names no tier"
    if required and rank[tier] < rank[required]:
        return False, (f"the PASS at {head[:12]} on {branch} is {tier}, below {required}, the tier its records set "
                       f"for the branch. Run the {required} gate on this head")
    return True, f"PASS {tier} at {head} on {branch}"


def deny(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


def dependency_wait_advice(text: str) -> str:
    """Advisory only: local text cannot prove live approval or queue status."""
    pattern = r"\bwait(?:ing)?\s+(?:for|on)\s+#(\d+)\s+to\s+(?:merge|land)\b"
    found = sorted({m.group(1) for m in re.finditer(pattern, text, re.I)
                    if not re.search(r"(?:never|don't|don’t|do not)\s+$", text[:m.start()], re.I)})
    if not found:
        return ""
    prs = ", ".join("#" + n for n in found)
    return (f"Dependency wait advisory ({prs}): check the dependency's current approval/queue status. "
            "If approved or queued, merge its head and main into the dependent branch now, adapt, test "
            "and push; enqueue in dependency order under existing merge authority. Re-merge a changed "
            "dependency head. Only wait for an undecided design, naming its unresolved decision "
            "(references/git-pr-deploy.md § Stacked PRs verify in parallel).")


def hook() -> int:
    try:
        payload = json.load(sys.stdin)
        command = str((payload.get("tool_input") or {}).get("command") or "")
    except Exception:
        return 0
    tool = payload.get("tool_name")
    data = payload.get("tool_input") or {}
    texts = hc_texts(command or str(data.get("cmd") or "")) if tool in {"Bash", "exec_command"} else []
    if tool in {"Agent", "Task", "spawn_agent"}:
        texts = [str(data.get("prompt") or data.get("message") or "")]
    # Readiness enforcement stays unchanged; the dependency reminder never grants or denies access.
    if tool == "Bash" and os.environ.get("AGENT_DELEGATED_WORKER") != "1":
        problems = claim_problems(payload, [c for t in texts for c in claims(t)])
        if problems:
            return deny(BLOCK.format("; ".join(problems)))
    advice = dependency_wait_advice("\n".join(texts))
    if advice:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": advice}}))
    return 0


BLOCK = ("Blocked the ready hand-back: {}. A ready needs a gate PASS at that exact head, at the tier the branch "
         "requires, recorded only once CI is green on it (references/parallelization.md § Worker ready claims). "
         "Send the blocker instead (`blocked: #N at <sha>: <what is missing>`).")


def claim_problems(payload: dict, found: list) -> list:
    """The missing parts, one string each, for the hand-back claims found; [] when every one is backed."""
    if not found:
        return []
    problems = []
    for pr, sha in found:
        if not sha:
            problems.append(f"#{pr}: the hand-back names no head; send `ready: merge #{pr} at <full gated sha>`")
    if not any(sha for _, sha in found):
        return problems
    try:
        guard = _evidence()
        ok, records = guard._session_gates(payload) if guard.session_id(payload) != "unknown" else (False, [])
        rank = guard.TIER_RANK
    except Exception as exc:
        ok, records, rank = False, [], {}
        problems.append(f"the gate records could not be read ({type(exc).__name__})")
    if not ok and not problems:
        problems.append("this session's ledger could not be read, so no gate PASS backs the claim")
    if ok:
        for pr, sha in found:
            if sha:
                good, line = verdict(records, sha, rank)
                if not good:
                    problems.append(f"#{pr}: {line}")
                else:
                    # A later accepted feature clause can invalidate proof while the commit and its
                    # old PASS are unchanged. Read the current baseline again at the hand-back.
                    try:
                        sys.path.insert(0, str(HERE.parent / 'bin'))
                        import feature_criteria
                        record = [r for r in records if r[1].lower().startswith(sha)][-1]
                        feature_criteria.check(Path(payload.get('cwd') or os.getcwd()),
                                               branch=record[0], head=record[1])
                    except Exception as exc:
                        problems.append(f"#{pr}: feature proof unavailable: {exc}")
    return problems


def last_assistant_text(path: str) -> str:
    """The text of the transcript's last main-chain assistant message, or "", read from the file's end through
    bin/transcript_index.py (references/session-performance.md § Transcript index: no whole-transcript read in a
    hook; a 136 MB transcript took 15.6 s at Stop)."""
    if not path:
        return ""
    try:
        spec = importlib.util.spec_from_file_location("_transcript_index", HERE.parent / "bin" / "transcript_index.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.last_assistant_text(path, "\n")
    except Exception:
        return ""


def context() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if (not isinstance(payload, dict) or payload.get("hook_event_name") not in ("UserPromptSubmit", "SessionStart")
            or os.environ.get("AGENT_DELEGATED_WORKER") == "1"):
        return 0
    previous = (str(payload.get("last_assistant_message") or "")
                or last_assistant_text(str(payload.get("transcript_path") or "")))
    reports = [ln for ln in previous.splitlines() if REPORT.match(ln)]
    problems = claim_problems(payload, claims("\n".join(reports)))
    advice = dependency_wait_advice(previous)
    if advice:
        problems.append(advice)
    sys.path.insert(0, str(HERE.parent / "bin"))
    import obligations
    text = obligations.quiet_context(obligations._root(payload.get("cwd")),
        str(payload.get("session_id") or ""), "ready-claim", problems)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": payload["hook_event_name"],
                                               "additionalContext": text}}))
    return 0


def verify(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="ready-claim-guard.py verify")
    ap.add_argument("sha")
    ap.add_argument("--ledger", required=True, help="a ledger file, or - for stdin (hc file read output)")
    a = ap.parse_args(argv)
    sha = a.sha.lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        print(f"usage: {a.sha} is not a commit sha", file=sys.stderr)
        return 2
    try:
        text = sys.stdin.read() if a.ledger == "-" else Path(a.ledger).read_text()
        guard = _evidence()
    except Exception as exc:
        print(f"read failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    records = guard._gate_records(text)
    if records is None:
        print("read failed: the ledger ends inside a fence, so its records cannot be read", file=sys.stderr)
        return 2
    good, line = verdict(records, sha, guard.TIER_RANK)
    print(line if good else f"NOT READY: {line}")
    return 0 if good else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["verify"]:
        sys.exit(verify(sys.argv[2:]))
    if sys.argv[1:2] in (["stop"], ["context"]):
        sys.exit(context())
    sys.exit(hook())
