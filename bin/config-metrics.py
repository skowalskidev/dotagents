#!/usr/bin/env python3
"""Score every config part by usage + hook denials, two-axis, from local transcripts, and render it.

The engine behind /sk:agent-config-metrics-self-analysis. Deterministic, stdlib only, no model calls,
no network. It:

  - loads the canonical parts list from contracts/config_contracts.py (never a hardcoded copy — so a
    part added via /sk:agent-config-update appears here automatically; a parity check enforces it),
  - reads part_criticality.py (safety / planned-stub tags),
  - reads usage straight from Claude Code's transcripts (~/.claude/projects/**/*.jsonl, subagent
    transcripts included), the ONE data path: Skill calls, reference Reads, bin/ and hooks/ scripts
    named in Bash commands, hook run records, tool errors, and hook denials,
  - attributes each hook denial to the guard whose own message text it carries (fingerprints taken
    from the string literals in hooks/ and .githooks/), and keeps the top 3 reasons per guard,
  - computes reachability (the static axis) so "dead" needs unreachable AND unused,
  - classifies each part: hot | healthy | underused | dead | erroring | instrumentation-gap |
    safety(healthy-by-design) | planned/stub,
  - prints a terminal scoreboard plus the per-guard deny reasons, and with --html writes a
    self-contained dashboard.

Flags:
  --days N       transcript window by file mtime (default 30; 0 = every transcript)
  --projects DIR transcript root (default $CLAUDE_PROJECTS_DIR, else ~/.claude/projects)
  --html [PATH]  also write the HTML dashboard (default: ~/.agents/logs/config-metrics.html)

Run:  /usr/bin/python3 ~/.agents/bin/config-metrics.py [--days N] [--html]
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import sys
import time
from collections import Counter

_HOME = os.path.expanduser("~")
_HERE = os.path.dirname(os.path.abspath(__file__))
# Resolve the config root: in a worktree, prefer the worktree's contracts; else ~/.agents.
_ROOT = os.path.dirname(_HERE)
# Transcripts are Claude Code's runtime data, never under the config root.
PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.join(_HOME, ".claude", "projects")
DASHBOARD = os.path.join(_HOME, ".agents", "logs", "config-metrics.html")
DEFAULT_DAYS = 30
LOW_CONF_N = 20      # denial rates below this denominator are flagged low-confidence
TOP_REASONS = 3
# A deny whose text no current hook contains: the message was retired or reworded since.
UNATTRIBUTED = "unattributed (retired or reworded message)"


def _load_module(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore
    spec.loader.exec_module(mod)  # type: ignore
    return mod


def _contracts_parts() -> list[str]:
    """The canonical inventory: the keys of CONTRACTS, filtered to real config parts (the same set
    the coverage test enforces). Single source — never a hardcoded list here."""
    path = os.path.join(_ROOT, "contracts", "config_contracts.py")
    try:
        mod = _load_module(path, "config_contracts")
        keys = list(getattr(mod, "CONTRACTS", {}).keys())
    except Exception:
        return []
    # Only score the scored part types (skills, rules, references, hooks, bin, githooks, connectors).
    scored = (".md", ".py", ".sh", ".json")
    return [k for k in keys if k.endswith(scored)]


def _criticality():
    path = os.path.join(_ROOT, "contracts", "part_criticality.py")
    try:
        return _load_module(path, "part_criticality")
    except Exception:
        return None


def _part_type(path: str) -> str:
    if path.startswith("rules/"):
        return "rule"
    if path.startswith("references/"):
        return "reference"
    if path.startswith("skills/"):
        return "skill"
    if path.startswith("hooks/"):
        return "hook"
    if path.startswith("bin/"):
        return "bin"
    if path.startswith("connectors/"):
        return "connector"
    if path.startswith(".githooks/"):
        return "githook"
    if path.startswith("contracts/"):
        return "contract"
    return "other"


def _part_name_for_usage(path: str) -> str:
    """The key usage is counted under, so scoreboard rows line up with transcript counts."""
    if path.startswith("skills/") and path.endswith("/SKILL.md"):
        return os.path.basename(os.path.dirname(path))  # skill folder name
    return path


# ---------------------------------------------------------------------------- reachability (static)
def _reachability(parts: list[str]) -> dict[str, bool]:
    reach: dict[str, bool] = {}
    settings = _read(os.path.join(_ROOT, "settings.json"))
    routing = _read(os.path.join(_ROOT, "contracts", "routing_scenarios.py"))
    # index of reference citations across skills + rules + references
    cite_blob = _grep_blob(["skills", "rules", "references"])
    for p in parts:
        t = _part_type(p)
        if t == "hook":
            reach[p] = os.path.basename(p) in settings
        elif t == "skill":
            folder = os.path.basename(os.path.dirname(p))
            reach[p] = (f'"{folder}"' in routing) or (f"'{folder}'" in routing)
        elif t == "reference":
            reach[p] = os.path.basename(p) in cite_blob
        else:
            reach[p] = True  # rules/bin/githooks/contracts/connectors are wired by presence
    return reach


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return ""


def _grep_blob(dirs: list[str]) -> str:
    out = []
    for d in dirs:
        base = os.path.join(_ROOT, d)
        for root, _, files in os.walk(base):
            for f in files:
                if f.endswith((".md", ".py")):
                    out.append(_read(os.path.join(root, f)))
    return "\n".join(out)


# ---------------------------------------------------------------------------- deny attribution
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.){18,})"|\'((?:[^\'\\\n]|\\.){18,})\'')
_PLACEHOLDER = re.compile(r"\{[^}]*\}|%[-0-9.]*[sdrf]|\$\{[^}]*\}|\$\(\S*|\$\w+|\\[nt\"'\\]")
_DENY_HEAD = re.compile(r"^PreToolUse:\S+ hook (?:blocking )?error:\s*")


def _fingerprints(root: str = _ROOT) -> list[tuple[str, str]]:
    """(chunk, hook path) pairs, longest first: static runs of 18+ characters from each hook's
    string literals that appear in exactly ONE hook, so a match names the guard that wrote it."""
    owners: dict[str, set[str]] = {}
    for d in ("hooks", ".githooks"):
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for f in sorted(os.listdir(base)):
            if ".test." in f or f.startswith("."):
                continue
            rel = f"{d}/{f}"
            for m in _LITERAL.finditer(_read(os.path.join(base, f))):
                lit = m.group(1) or m.group(2) or ""
                for chunk in _PLACEHOLDER.split(lit):
                    chunk = chunk.strip()
                    if len(chunk) >= 18 and len(re.findall(r"[A-Za-z]{3,}", chunk)) >= 3:
                        owners.setdefault(chunk, set()).add(rel)
    pairs = [(c, next(iter(o))) for c, o in owners.items() if len(o) == 1]
    return sorted(pairs, key=lambda x: -len(x[0]))


def deny_reason(text: str) -> str | None:
    """The reason text when a tool_result is a hook or git-hook denial, else None."""
    if _DENY_HEAD.match(text):
        return _DENY_HEAD.sub("", text, count=1)
    if text.startswith(("Blocked:", "Blocked by ", "Blocked `")):
        return text
    return None


def _norm_reason(reason: str) -> str:
    first = reason.strip().split("\n", 1)[0]
    first = re.sub(r"\s+", " ", re.sub(r"\d+", "N", first))
    return first[:100]


class Attributor:
    def __init__(self, pairs: list[tuple[str, str]]):
        self.pairs = pairs
        self.cache: dict[str, str] = {}

    def __call__(self, reason: str) -> str:
        key = reason[:400]
        hit = self.cache.get(key)
        if hit is None:
            hit = next((h for c, h in self.pairs if c in key), UNATTRIBUTED)
            self.cache[key] = hit
        return hit


# ---------------------------------------------------------------------------- usage (transcripts)
_PART_IN_CMD = re.compile(r"(?<![\w.-])((?:bin|hooks|\.githooks)/[\w.-]+\.(?:py|sh))\b")


def _transcripts(root: str, days: int) -> list[str]:
    cutoff = time.time() - days * 86400 if days > 0 else 0
    out = []
    for d, _, files in os.walk(root):
        for f in files:
            if f.endswith(".jsonl"):
                p = os.path.join(d, f)
                try:
                    if os.path.getmtime(p) >= cutoff:
                        out.append(p)
                except OSError:
                    pass
    return out


def _blocks(rec: dict) -> list:
    msg = rec.get("message")
    c = msg.get("content") if isinstance(msg, dict) else None
    return c if isinstance(c, list) else []


def _result_text(b: dict) -> str:
    t = b.get("content")
    if isinstance(t, list):
        return " ".join(x.get("text", "") for x in t if isinstance(x, dict))
    return t if isinstance(t, str) else ""


def _bump(counts: dict, name: str, field: str, ts: str, n: int = 1) -> None:
    c = counts.setdefault(name, {"uses": 0, "errs": 0, "denials": 0, "last": ""})
    c[field] += n
    if ts and ts > c["last"]:
        c["last"] = ts


def parse_transcript(path: str, counts: dict, reasons: dict, attribute: Attributor) -> None:
    """Fold one transcript into counts {name: {uses, errs, denials, last}} and reasons
    {guard: Counter(normalized reason)}. Never raises on a bad file or line."""
    tool_parts: dict[str, list[str]] = {}
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            # Cheap pre-filter: most lines carry none of the records counted here.
            if '"tool_use"' not in line and '"tool_result"' not in line and '"hook_' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = rec.get("timestamp") or ""
            att = rec.get("attachment")
            if isinstance(att, dict) and str(att.get("type", "")).startswith("hook_"):
                for m in _PART_IN_CMD.finditer(str(att.get("command") or "")):
                    _bump(counts, m.group(1), "uses", ts)
                continue
            for b in _blocks(rec):
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "tool_use":
                    name, inp, used = b.get("name") or "", b.get("input") or {}, []
                    if not isinstance(inp, dict):
                        continue
                    if name == "Skill":
                        arg = str(inp.get("skill") or inp.get("command") or "")
                        skill = arg.split(":", 1)[1] if ":" in arg else arg
                        if skill.strip():
                            used.append(skill.strip())
                    elif name == "Read":
                        fp = str(inp.get("file_path") or "")
                        if "/references/" in fp and fp.endswith(".md"):
                            used.append("references/" + os.path.basename(fp))
                    elif name == "Bash":
                        cmd = str(inp.get("command") or "")
                        used.extend(sorted({m.group(1) for m in _PART_IN_CMD.finditer(cmd)}))
                    for u in used:
                        _bump(counts, u, "uses", ts)
                    if b.get("id") and used:
                        tool_parts[b["id"]] = used
                elif bt == "tool_result":
                    text = _result_text(b)
                    reason = deny_reason(text) if text else None
                    if reason is not None:
                        guard = attribute(reason)
                        if guard != UNATTRIBUTED:
                            _bump(counts, guard, "denials", ts)
                        reasons.setdefault(guard, Counter())[_norm_reason(reason)] += 1
                    elif b.get("is_error"):
                        for u in tool_parts.get(b.get("tool_use_id") or "", []):
                            _bump(counts, u, "errs", ts)


def collect(root: str = PROJECTS, days: int = DEFAULT_DAYS) -> tuple[dict, dict, int]:
    attribute = Attributor(_fingerprints())
    counts: dict = {}
    reasons: dict = {}
    files = _transcripts(root, days)
    for p in files:
        parse_transcript(p, counts, reasons, attribute)
    return counts, reasons, len(files)


def _wilson_low(pos: int, n: int) -> float:
    """Wilson score interval lower bound (z=1.96) — honest denial rate at small n."""
    if n == 0:
        return 0.0
    z = 1.96
    p = pos / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (centre - margin) / denom)


# ---------------------------------------------------------------------------- scoring
def score(parts: list[str], counts: dict, reach: dict[str, bool], crit) -> list[dict]:
    # counts is the per-part-name tally: {name: {uses, errs, denials, last}}
    rows = []
    for p in parts:
        uname = _part_name_for_usage(p)
        c = counts.get(uname, {})
        u, er, dn, last = c.get("uses", 0), c.get("errs", 0), c.get("denials", 0), c.get("last", "")
        total = u + dn
        deny_rate = _wilson_low(dn, total) if total else 0.0
        reachable = reach.get(p, True)
        tag = crit.criticality(p) if crit else None

        if tag == "safety":
            cls = "safety"
        elif tag == "stub":
            cls = "planned/stub"
        elif u == 0 and er == 0 and dn == 0:
            cls = "dead" if not reachable else "instrumentation-gap"
        elif dn >= 3 or er >= 3:
            cls = "erroring"
        elif u >= 10:
            cls = "hot"
        elif u >= 2:
            cls = "healthy"
        else:
            cls = "underused"

        rows.append({
            "part": p, "type": _part_type(p), "uses": u, "errors": er, "denials": dn,
            "deny_rate_wilson": round(deny_rate, 3), "low_confidence": total < LOW_CONF_N,
            "reachable": reachable, "last_used": last,
            "classification": cls, "inputs": _inputs_hint(p),
        })
    return rows


def _inputs_hint(p: str) -> str:
    t = _part_type(p)
    if t == "skill":
        return "invoked via /sk:%s (Skill tool); trigger = its description phrasing" % os.path.basename(os.path.dirname(p))
    if t == "reference":
        return "Read on demand; cited by skills/rules"
    if t == "hook":
        return "fired by settings.json event matcher"
    if t == "rule":
        return "auto-injected every session (usage = LLM-judged influence, not counted)"
    return "present in the config tree"


def top_reasons(reasons: dict) -> list[tuple[str, int, list[tuple[str, int]]]]:
    """[(guard, deny count, top 3 (reason, n))], most denials first; unattributed last."""
    rows = [(g, sum(c.values()), c.most_common(TOP_REASONS)) for g, c in reasons.items()]
    return sorted(rows, key=lambda r: (r[0] == UNATTRIBUTED, -r[1]))


# ---------------------------------------------------------------------------- render
def print_scoreboard(rows: list[dict], reasons: dict, n_files: int, days: int) -> None:
    order = {"erroring": 0, "dead": 1, "instrumentation-gap": 2, "underused": 3,
             "planned/stub": 5, "healthy": 6, "hot": 7, "safety": 8}
    rows = sorted(rows, key=lambda r: (order.get(r["classification"], 9), -r["uses"]))
    counts = Counter(r["classification"] for r in rows)
    window = "all transcripts" if days <= 0 else "last %d days" % days
    print("dotagents config metrics — %d parts, %d transcripts (%s)" % (len(rows), n_files, window))
    print("  " + "  ".join("%s:%d" % (k, counts[k]) for k in sorted(counts)))
    print()
    print("%-52s %-10s %5s %5s %5s %6s  %s" % ("part", "class", "uses", "errs", "deny", "rate", "reach"))
    for r in rows:
        print("%-52s %-10s %5d %5d %5d %6.2f  %s" % (
            r["part"][:52], r["classification"][:10], r["uses"], r["errors"], r["denials"],
            r["deny_rate_wilson"], "yes" if r["reachable"] else "NO"))
    tops = top_reasons(reasons)
    if tops:
        print("\nHook denials — top %d reasons per guard" % TOP_REASONS)
        for guard, n, top in tops:
            print("  %-48s %5d" % (guard, n))
            for reason, k in top:
                print("      %5d  %s" % (k, reason))


def write_html(rows: list[dict], reasons: dict, path: str) -> None:
    counts = Counter(r["classification"] for r in rows)
    rows_sorted = sorted(rows, key=lambda r: -r["uses"])
    def esc(s): return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    bars = "".join(
        '<div class="bar"><span class="lbl">%s</span>'
        '<span class="track"><i style="width:%dpx"></i></span><span class="n">%d</span></div>'
        % (esc(r["part"]), min(400, r["uses"] * 8), r["uses"])
        for r in rows_sorted[:25])
    trows = "".join(
        "<tr class='%s'><td>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%.2f</td><td>%s</td></tr>"
        % (esc(r["classification"]), esc(r["part"]), esc(r["type"]), esc(r["classification"]),
           r["uses"], r["errors"], r["denials"], r["deny_rate_wilson"], "yes" if r["reachable"] else "NO")
        for r in sorted(rows, key=lambda r: (r["classification"], -r["uses"])))
    drows = "".join(
        "<tr><td>%s</td><td>%d</td><td>%s</td></tr>"
        % (esc(g), n, "<br>".join("%d &middot; %s" % (k, esc(r)) for r, k in top))
        for g, n, top in top_reasons(reasons))
    chips = " ".join("<span class='chip'>%s: %d</span>" % (esc(k), counts[k]) for k in sorted(counts))
    html = (_HTML_TEMPLATE.replace("{{CHIPS}}", chips).replace("{{BARS}}", bars)
            .replace("{{ROWS}}", trows).replace("{{DENIES}}", drows))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
    except OSError:
        pass


_HTML_TEMPLATE = """<!doctype html><html><head><meta charset=utf-8>
<title>dotagents config metrics</title><meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--bg:#fff;--fg:#1a1a1a;--mut:#666;--line:#e5e5e5;--acc:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--mut:#999;--line:#2a2a2a;--acc:#60a5fa}}
body{background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif;margin:0;padding:24px;max-width:1000px}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mut);margin:0 0 16px}
.chip{display:inline-block;border:1px solid var(--line);border-radius:12px;padding:2px 10px;margin:2px;font-size:12px}
.bar{display:flex;align-items:center;gap:8px;margin:2px 0;font-size:12px}
.bar .lbl{flex:0 0 300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar .track{flex:1;background:var(--line);border-radius:3px;height:10px}
.bar .track i{display:block;height:10px;background:var(--acc);border-radius:3px}
.bar .n{flex:0 0 40px;text-align:right;color:var(--mut)}
table{border-collapse:collapse;width:100%;margin-top:16px;font-size:12px}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600}
tr.dead td,tr.erroring td{color:#dc2626}tr.safety td,tr.hot td{color:var(--mut)}
section{margin-top:28px}
</style></head><body>
<h1>dotagents config metrics</h1>
<p class=sub>Per-part usage, hook denials and their reasons, from local transcripts.</p>
<div>{{CHIPS}}</div>
<section><h2>Most used</h2>{{BARS}}</section>
<section><h2>Hook denials</h2>
<table><tr><th>guard</th><th>denials</th><th>top reasons</th></tr>
{{DENIES}}</table></section>
<section><h2>All parts</h2>
<table><tr><th>part</th><th>type</th><th>class</th><th>uses</th><th>errs</th><th>deny</th><th>rate</th><th>reach</th></tr>
{{ROWS}}</table></section>
<p class=sub style=margin-top:24px>Generated by bin/config-metrics.py --html</p>
</body></html>"""


def _flag(argv: list[str], name: str, default):
    if name not in argv:
        return default
    i = argv.index(name)
    return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else default


def main(argv: list[str]) -> int:
    days_arg = _flag(argv, "--days", str(DEFAULT_DAYS))
    if not str(days_arg).isdigit():
        print("--days takes a whole number (0 = every transcript)", file=sys.stderr)
        return 2
    days = int(days_arg)
    root = _flag(argv, "--projects", PROJECTS)
    html_path = _flag(argv, "--html", DASHBOARD) if "--html" in argv else None

    parts = _contracts_parts()
    if not parts:
        print("Could not load the parts list from contracts/config_contracts.py.", file=sys.stderr)
        return 1
    counts, reasons, n_files = collect(root, days)
    rows = score(parts, counts, _reachability(parts), _criticality())
    print_scoreboard(rows, reasons, n_files, days)
    if html_path:
        write_html(rows, reasons, html_path)
        print("\nHTML dashboard: %s" % html_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
