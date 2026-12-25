"""Read existing ship evidence for readiness reports. No merge or push policy."""
import json
import re
import subprocess
from pathlib import Path

def session_id(payload: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("session_id", ""))) or "unknown"

GATE_LINE_RE = re.compile(r"\Agate: ([^\s]+) ([0-9a-f]+) (PASS|BLOCKED|N/A)(?: (hotfix|light|standard|deep)(?= |$))?([^\n]*)\Z")

def _ledger_read(payload: dict, *args: str) -> tuple:
    script = Path(__file__).resolve().parent.parent / "hooks" / "intent-ledger.sh"
    try:
        p = subprocess.run(["bash", str(script), *args], text=True, capture_output=True, timeout=5,
                           input=json.dumps({"session_id": payload.get("session_id", ""),
                                             "cwd": payload.get("cwd", "")}))
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return p.returncode == 0, p.stdout or ""

def _session_gates(payload: dict) -> tuple:
    """(ok, [(branch, head, status, tier, reason, stamp)]) from this session's ledger gate records."""
    ok, raw = _ledger_read(payload, "gates")
    gates = []
    # Split on the writer's own delimiter only, as the ledger writer does.
    for line in raw.split("\n"):
        stamp, _, rest = line.partition(" ")
        m = GATE_LINE_RE.match(rest)
        if m and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
            gates.append(m.groups() + (stamp,))
    return ok, gates

TIER_RANK = {"hotfix": 0, "light": 1, "standard": 2, "deep": 3}

GATE_HEADING_RE = re.compile(r"\A## (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) .* · gate\Z")

def _gate_records(text: str):
    """[(branch, head, status, tier, reason, stamp)] of every gate record in a whole ledger, any session's, read
    outside prompt fences exactly as intent-ledger.sh's FENCE_AWK reads them; None when the ledger ends inside a
    fence (every record after the opening line is unreadable)."""
    records, fence, mark, insec, stamp = [], 0, "", False, ""
    for raw in text.split("\n"):
        line = raw.lstrip(" ")
        if line[:3] in ("```", "~~~"):
            width = len(line) - len(line.lstrip(line[0]))
            if not fence:
                fence, mark = width, line[0]
                continue
            if line[0] == mark and width >= fence and not line[width:].strip():
                fence = 0
                continue
        if fence:
            continue
        if re.match(r"## \d{4}-", raw):
            m = GATE_HEADING_RE.match(raw)
            insec, stamp = bool(m), (m.group(1) if m else "")
            continue
        g = GATE_LINE_RE.match(raw) if insec else None
        if g:
            records.append(g.groups() + (stamp,))
    return None if fence else records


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
