#!/usr/bin/env python3
"""Match a task-bearing prompt to the installed skills that must run for it, and check a transcript ran them.

  skill_match.py prompt [--worker]   reads the prompt on stdin; prints the REQUIRED skills line, or nothing
  skill_match.py check <transcript>  one line per matched skill the LAST request neither ran nor declined; exit 1
  skill_match.py adherence <transcript>   JSON {"matched": n, "honored": n} over every request in the session

A match comes from three cheap sources, no model call:
1. a skill Simon names (`/sk:<name>`);
2. a trigger phrase quoted in a skill's own description ("Use for ...") found in the prompt, 3 words or more;
3. SIGNALS below: a prompt shape whose owning skill or rule has been skipped before, with the evidence that
   honours it (the fix for a Slack read that stopped on the first denied route and for two PRs whose mobile
   screenshots and recordings were never taken, 3 Dec 2026), e.g. a "port to <platform>" ask routes to
   references/planning-and-tracking.md § Port parity.
A match is honoured by a run of it (a Skill call, or a read of its SKILL.md on either host: bin/skill_event.py), a worker brief naming it (Agent, Task, or a launcher in Bash),
its signal's evidence command, or a one-line decline in the reply: `Not using /sk:<name>: <reason>`.
A question-only request (no edit, shell, worker or skill call after it) is never flagged.
"""
import functools
import json
import os
import re
import sys
import time
from pathlib import Path

CONFIG = Path(os.environ.get("AGENT_HOME") or Path.home() / ".agents")
CODE = Path(__file__).resolve().parents[1]
SKILL_ROOTS = (("sk", CODE / "skills" / "sk" / "skills"), ("sk-work", CONFIG / "skills" / "sk-work" / "skills"))
ACTIONS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "Agent", "Task", "Skill"}
WORKER = re.compile(r"worker_launch\.py|codex-launch\.py|claude-launch\.py|\bhc send\b")
STOPWORDS = {"a", "an", "the", "my", "this", "that", "it", "to", "of", "for", "in", "on", "and", "or", "x", "is"}
MIN_WORDS = 3

PLATFORMS = r"(?:ios|iphone|ipad|android|google play|web|mac|macos|windows|desktop|mobile)"
# A prompt shape whose owner has been skipped, and the tool input that shows the owner ran.
SIGNALS = (
    {"id": "connector-ladder", "skill": "sk:setup-connectors",
     "rule": "rules/connectors.md: resolve the routes, try each in order, record each outcome",
     "prompt": re.compile(r"https://[\w.-]*\b(slack\.com|linear\.app|supabase\.co|stripe\.com|console\.firebase)\b|"
                          r"\b(read|send|post|reply|message|check|open)\b[^.\n]{0,40}\b(slack|linear|supabase|stripe)\b", re.I),
     "evidence": re.compile(r"connector_registry\.py\s+(resolve|run)\b")},
    {"id": "screenshot-hand-off", "skill": "sk:ship-screenshot-changes",
     "rule": "references/screenshot-review.md: evidence per changed surface and the hand-off check",
     "prompt": re.compile(r"\A(?=[\s\S]*\b(screen ?shots?|recordings?|videos?|images?|before[ /-]?(and[ -])?after|mobile|"
                          r"viewport|too (wide|narrow|small|big))\b)(?=[\s\S]*(\bPR\b|#\d{3,}|/pull/\d+))", re.I),
     # \A: the lookaheads test the whole prompt once; unanchored, search() retried them at every offset (O(n^2),
     # minutes on a 200 KB prompt).
     "evidence": re.compile(r"pr-evidence\.py|screenshot-review|ship-screenshot-changes")},
    # A port, counterpart or "same as the X app" ask: the source's states are the spec (the fix for an Android
    # port that shipped a pay sheet unlike the iPhone app's and a fix brief that invented a new fallback, 10 Dec 2026).
    {"id": "port-parity", "skill": "sk:work-full-detailed-workflow",
     "rule": ("references/planning-and-tracking.md § Port parity: inventory every source state with file:line, "
              "accept on a ## Parity table, list each deviation with a policy link, brief fixes as 'mirror the source'"),
     "prompt": re.compile(r"\bport(?:s|ed|ing)?\b[^.\n]{0,40}\b(?:to|from|of)\b[^.\n]{0,20}\b" + PLATFORMS + r"\b|"
                          r"\bcounterparts?\b|\b(?:same|just|exactly) as (?:the |our )?" + PLATFORMS + r"\b|"
                          r"\blike the " + PLATFORMS + r" app\b|\bparity with\b", re.I),
     "evidence": re.compile(r"-parity\.md\b|Port parity")},
)
# An explicit "verify it online / best most popular practice" ask, typo-tolerant (the corpus spells online as
# onlne, onlibne, onilne; verify as veify, veriify, verifu; research as reasearch, researhc; popular as popualar).
# Kept for a prompt ending in "?" and for a turn with no edit or shell call, and honoured by a run of the skill
# or by any WebSearch / WebFetch call (the fix for an explicit ask that no routing line ever named).
_VERIFY = r"(?:(?!very\b)ve[ri]{1,3}[fy][a-z]{0,6}|re+a?s[ea]{0,2}r(?:ch|hc)\w*|search\w*|look(?:ing)?|double\W?check\w*)"
_ONLINE = r"on[linbe]{3,6}"
BEST_PRACTICE = re.compile(
    r"\b" + _VERIFY + r"\b[^.\n]{0,60}\b" + _ONLINE + r"\b|\b" + _ONLINE + r"\b[^.\n]{0,40}\b" + _VERIFY + r"\b|"
    r"\b(?:best|most)\W+(?:(?:and|or)\W+)?(?:(?:best|most)\W+)?popu\w+\W+(?:best\b|pra\w+|ap+r\w+|way|ways|apps?|choice|option|pattern|solution|stack)|"
    r"\bbest\W+(?:(?:and|or)\W+)?(?:most\W+)?popu\w+|\bmost\W+popu\w+\W+best\b|"
    r"\bbest\W+(?:pra\w{3,}|ap+r\w{3,})|\bindustry\W+standard\b", re.I)
# A question that asks for a pick, without the words "verify online". Simon added the check by hand to 78 of 1,075 messages of
# 19 to 25 Dec 2026; this shape is in 31 of those and in 81 messages in all. A hint for one look, never a hold: a hold on each would slow every answer.
PICK = re.compile(
    r"\b(?:should|or should)\s+(?:we|i|it|this|that|they|the|there)\b|\b(?:does|do)\s+(?:this|that|it|these)\s+make\s+sense\b|"
    r"\bdo(?:es)?\s+(?:other|most|popular|big)\s+(?:apps?|companies|products|people|teams)\b|"
    r"\bis\s+(?:it|this|that|there)\s+(?:a\s+)?better\b|\bwhich\s+(?:one|(?:one\s+)?(?:would|should))\b|"
    r"\bwhat(?:'?s| is| are)\s+the\s+best\b", re.I)
LOOK = ("ONE LOOK: this asks for a pick. references/research.md § How much checking a question gets: read one owner's page, or reuse a "
        "check already made for this choice, before you recommend; the full /sk:meta-verify-best-most-popular-approaches-online only "
        "for a pick that is new and hard to undo. A plain fact, status or merge question needs neither.")
NEVER = re.compile(r"$^")
SIGNALS += (
    {"id": "best-practice-check", "skill": "sk:meta-verify-best-most-popular-approaches-online",
     "rule": "rules/process.md: check a pick against the owner's page and the most popular practice online, then recommend",
     "prompt": BEST_PRACTICE, "questions": True, "tools": ("WebSearch", "WebFetch"), "evidence": NEVER},
)
CONTINUED = re.compile(r"\s*This session is being continued from a previous conversation", re.I)


def _frontmatter(path):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    head = text.split("\n---", 2)[0] if text.startswith("---") else ""
    out = {}
    for key in ("name", "description"):
        hit = re.search(r"^" + key + r":\s*(.+)$", head, re.M)
        if hit:
            out[key] = hit.group(1).strip().strip("'\"")
    return out


def words(text):
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS]


_SKILLS = {}


def skills():
    """[{name: 'sk:<skill>', phrases: [[word, ...], ...]}] for every installed sk and sk-work skill, read once per
    process: match() runs once per typed request, and re-reading every SKILL.md each time made `kpi.py session` on
    a long session (2026-12-12: a 986 MB transcript) run past 15 min without finishing."""
    key = tuple(str(r) for _, r in SKILL_ROOTS)
    if key not in _SKILLS:
        _SKILLS[key] = _read_skills()
    return _SKILLS[key]


def _read_skills():
    out = []
    for plugin, root in SKILL_ROOTS:
        for path in sorted(Path(os.path.realpath(root)).glob("*/SKILL.md")):
            meta = _frontmatter(path)
            name = meta.get("name") or path.parent.name
            desc = meta.get("description", "")
            usage = desc.split("Use for", 1)[1] if "Use for" in desc else ""
            phrases = [w for w in (words(p) for p in re.findall(r"[\"“]([^\"”]{6,90})[\"”]", usage)) if len(w) >= MIN_WORDS]
            out.append({"name": plugin + ":" + name, "phrases": phrases})
    return out


def _contains(seq, sub):
    n = len(sub)
    return any(seq[i:i + n] == sub for i in range(len(seq) - n + 1))


def question_only(prompt):
    text = prompt.strip()
    return text.endswith("?") and len(text) < 400 and not re.search(
        r"^\s*(fix|add|build|make|change|update|land|ship|run|create|remove|delete|merge|deploy|implement)\b", text, re.I | re.M)


def request_text(prompt):
    """Match requests outside quoted evidence and generated hook/status lines."""
    if re.search(r"(?:<|&lt;)(?:pasted_content|hc)\b", prompt or "", re.I):
        prompt = _own_text()(prompt)
    lines, fence = [], None
    for line in (prompt or '').splitlines():
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            if fence is None:
                fence = marker[1][0]
            elif marker[1][0] == fence:
                fence = None
            continue
        if fence or re.match(r'^\s*>', line):
            continue
        if re.match(r'^\s*(?:[-*]\s*)?(?:SKILLS REQUIRED\b|(?:Stop|PreToolUse|PostToolUse|UserPromptSubmit)'
                    r'(?:[ :].*)?hook\b|Stop hook output\b|PR evidence\s+\d+/\d+\b|'
                    r'Open work prevents Stop\b|STOP KPI MISS\b|SESSION WAKE\b|HEARTBEAT\b|Block \d+ of \d+)', line, re.I):
            # A genuine instruction can follow the quoted status on the same line.
            request = re.search(r'[.!?]\s+((?:please\s+)?(?:capture|add|take|record|show|fix|update|run)\b.*)', line, re.I)
            if request:
                lines.append(request[1] + ' ' + ' '.join(re.findall(r'#\d+|/pull/\d+', line)))
            continue
        lines.append(line)
    return '\n'.join(lines)


def match(prompt, catalog=None):
    """[{skill, why, signal?}] the prompt requires, strongest source first, one entry per skill."""
    prompt = request_text(prompt)
    catalog = skills() if catalog is None else catalog
    known = {s["name"] for s in catalog}
    found, seen = [], set()
    def add(skill, why, signal=None):
        if skill not in seen:
            seen.add(skill)
            found.append({"skill": skill, "why": why, **({"signal": signal} if signal else {})})
    for name in re.findall(r"/(sk(?:-work)?:[\w-]+)", prompt):
        if name in known:
            add(name, "named in the prompt")
    for signal in SIGNALS:
        if signal["prompt"].search(prompt):
            add(signal["skill"], signal["rule"], signal)
    if question_only(prompt):
        return [m for m in found if m["why"] == "named in the prompt" or (m.get("signal") or {}).get("questions")]
    seq = words(prompt)
    for skill in catalog:
        hit = next((p for p in skill["phrases"] if _contains(seq, p)), None)
        if hit:
            add(skill["name"], 'its trigger "' + " ".join(hit) + '"')
    return found


def required_line(prompt, worker=False):
    found = match(prompt)
    if not found:
        return ""
    who = "this brief" if worker else "this prompt"
    items = "; ".join("/" + m["skill"] + " (" + m["why"] + ")" for m in found)
    return ("SKILLS REQUIRED for " + who + ": " + items + ". Invoke each before acting (Skill tool, or name it in a "
            "worker's brief), or record a tool-side decision: python3 ~/.agents/bin/skill_event.py decline <skill> '<reason>'. "
            "Keep routing decisions out of the chat reply; bin/routing_check.py checks at Stop.")


def look_line(prompt):
    """The one-look hint for a pick question; empty when the check itself is already required or named."""
    if any(m["skill"].endswith("meta-verify-best-most-popular-approaches-online") for m in match(prompt)):
        return ""
    return LOOK if PICK.search(request_text(prompt)) else ""


def note_hint(seconds):
    """One count row per hint: how often it speaks and what it costs. Never the prompt, and no fault reaches the prompt."""
    try:
        import orchestrator_log
        orchestrator_log._append([{"t": "pick-hint", "epoch": time.time(), "ms": round(seconds * 1000, 1)}],
                                 os.environ.get("AGENT_ORCHESTRATOR_LOG") or orchestrator_log.log_path())
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ transcript side

@functools.lru_cache(maxsize=1)
def _kpi():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_kpi", CODE / "bin" / "kpi.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@functools.lru_cache(maxsize=1)
def _own_text():
    return _kpi()._typed_reader()


def _typed():
    reader = _own_text()
    return lambda entry: _kpi()._is_typed(entry, reader)


def _last_request_lines(path, typed):
    """The transcript lines from the last typed request (a compaction recap aside) to the end, read backwards from
    the file's end (bin/transcript_index.py), so a Stop check costs one turn, not the whole session."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_transcript_index", CODE / "bin" / "transcript_index.py")
    ti = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ti)
    back = []
    for raw in ti.reverse_lines(path):
        line = raw.decode("utf-8", errors="replace")
        back.append(line)
        if '"user"' not in line and "queued_command" not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        prompt = typed(entry) if isinstance(entry, dict) else ""
        if prompt and not CONTINUED.match(prompt):
            return back[::-1]
    return back[::-1]


def _lines_from(path, start):
    """(byte offset, line) from `start` on, one at a time: an orchestrator's chat reaches 800 MB."""
    with open(path, "rb") as stream:
        stream.seek(start)
        for raw in stream:
            yield start, raw.decode("utf-8", errors="replace")
            start += len(raw)


def requests(path, typed=None, last_only=False, start=0):
    """[{prompt, at, uses: [(name, input)], results: {id: text}, text: str}] per typed request, in order. last_only
    reads just the newest request from the file's end; `at` is the request's byte offset, and `start` one to read from."""
    typed = typed or _typed()
    out, cur = [], None
    try:
        lines = ([(0, line) for line in _last_request_lines(path, typed)] if last_only
                 else _lines_from(path, start) if Path(path).stat() else ())
    except OSError:
        return []
    for at, line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        prompt = typed(entry)
        if prompt and CONTINUED.match(prompt):
            continue  # a compaction summary recaps earlier asks: its named skills ran (or were judged) before it
        if prompt:
            cur = {"prompt": prompt, "at": at, "uses": [], "results": {}, "text": ""}
            out.append(cur)
            continue
        if cur is None:
            continue
        content = (entry.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                cur["uses"].append((block.get("name"), block.get("input") or {}, block.get("id")))
            elif block.get("type") == "tool_result":
                body = block.get("content")
                body = "\n".join(b.get("text", "") for b in body if isinstance(b, dict)) if isinstance(body, list) else str(body or "")
                cur["results"][block.get("tool_use_id")] = body
            elif block.get("type") == "text" and entry.get("type") == "assistant":
                cur["text"] += block.get("text", "") + "\n"
    # A mid-run message joins the work in flight: later requests' actions honour an earlier match.
    return out


@functools.lru_cache(maxsize=None)
def _skill_event():
    """bin/skill_event.py: the one definition of a skill run on either host."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_skill_event", Path(__file__).resolve().parent / "skill_event.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _honored(m, later):
    short = m["skill"].split(":", 1)[1]
    declined = re.compile(r"not using /?" + re.escape(m["skill"]) + r"\b\W{0,3}\S", re.I)
    for req in later:
        if declined.search(req["text"]):
            return True
        for name, tin, _ in req["uses"]:
            if m['skill'] in _skill_event().declined(name,tin):
                return True
            # A Skill call or a read of its SKILL.md on either host (bin/skill_event.py) runs it.
            if any(ran.split(":", 1)[-1] == short for ran in _skill_event().invoked(name, tin)):
                return True
            # Writing it means the ask was to build that skill, not use it.
            if name in ("Write", "Edit") and short + "/SKILL.md" in str(tin.get("file_path", "")):
                return True
            if name in ("Agent", "Task") and short in json.dumps(tin):
                return True
            if name == "Bash" and WORKER.search(str(tin.get("command", ""))) and short in json.dumps(tin):
                return True
            # A signal's evidence is a command it ran or a file it read or wrote (a parity inventory).
            if m.get("signal") and name in m["signal"].get("tools", ()):
                return True
            if m.get("signal") and name in ("Bash", "Read", "Write", "Edit") and m["signal"]["evidence"].search(
                    str(tin.get("command") or tin.get("file_path") or "")):
                return True
    return False


def ladder_gap(req):
    """Per-request metrics use the same completed-result verdict as the session Stop check."""
    import connector_fallback as connectors
    state = connectors._receipt_init()
    for name, tin, uid in req["uses"]:
        connectors._receipt_step(state, {'message': {'content': [
            {'type': 'tool_use', 'name': name, 'input': tin, 'id': uid},
            {'type': 'tool_result', 'tool_use_id': uid, 'content': req['results'].get(uid, '')}]}}, None)
    state['reply'] = req['text']
    return connectors.auth_state_problems(state)


def evaluate(path, typed=None, last_only=False, start=0):
    """[(request index, match, honoured)] for every request that acted, plus ladder gaps per request."""
    reqs = requests(path, typed, last_only, start)
    rows, gaps = [], {}
    for i, req in enumerate(reqs):
        acted = any(name in ACTIONS for name, _, _ in req["uses"])
        found = match(req["prompt"])
        if not acted and not any(m["why"] == "named in the prompt" or (m.get("signal") or {}).get("questions")
                                 for m in found):
            continue
        for m in found:
            rows.append((i, m, _honored(m, reqs[i:])))
        if any(m.get("signal") and m["signal"]["id"] == "connector-ladder" for m in found):
            gap = ladder_gap(req)
            if gap:
                gaps[i] = gap
    return reqs, rows, gaps


def check(path, typed=None):
    # Only the last request's verdicts are reported, and _honored reads only requests after it: read just that one.
    reqs, rows, gaps = evaluate(path, typed, last_only=True)
    # Human access asks must not depend on the original prompt matching a service signal.
    import connector_fallback
    auth = connector_fallback.auth_problems(path)
    if not reqs:
        return auth
    last = len(reqs) - 1
    out = ["skill not run: /" + m["skill"] + " matched the last request (" + m["why"] + "); invoke it or record "
           "python3 ~/.agents/bin/skill_event.py decline " + m["skill"] + " '<reason>' in tool context" for i, m, ok in rows if i == last and not ok]
    return out + auth


def adherence(path, typed=None):
    _, rows, gaps = evaluate(path, typed)
    matched = len(rows) + len(gaps)
    return {"matched": matched, "honored": sum(ok for _, _, ok in rows)}


def adherence_by_request(path, typed=None, start=0):
    """{byte offset of a request: [matched, honoured]} for each request with a match."""
    reqs, rows, gaps = evaluate(path, typed, start=start)
    out = {}
    for i, _, ok in [*rows, *((i, None, False) for i in gaps)]:
        found = out.setdefault(reqs[i]["at"], [0, 0])
        found[0] += 1
        found[1] += ok
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "prompt":
        prompt = sys.stdin.read()
        line = required_line(prompt, worker="--worker" in argv)
        began = time.monotonic()
        hint = look_line(prompt)
        for each in filter(None, (line, hint)):
            print(each, flush=True)
        if hint:
            note_hint(time.monotonic() - began)
        return 0
    if argv[0] == "check" and len(argv) > 1:
        rows = check(argv[1])
        print("\n".join(rows))
        return 1 if rows else 0
    if argv[0] == "adherence" and len(argv) > 1:
        print(json.dumps(adherence(argv[1])))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
