#!/usr/bin/env python3
"""draft_mode.py: start draft mode by default when Simon gives design or visual feedback on open work.

references/workflow-loops.md § Draft mode owns the rule; this owns its trigger. hooks/task-intake.sh pipes
each of Simon's prompts through `prompt` and each delegated worker's brief through `prompt --worker`, and
injects the line printed. Nothing printed means no draft trigger. (2026-12-08: Simon's "move the X to an
overlay" on an open PR was briefed to the PR worker with a pixel diff, two screen sizes and full proof,
because the routing context named only the quick path's gate list and no brief carried the mode.)

A prompt is draft feedback when its author's own text names open work (a PR, preview, screenshot, mockup, or this/the
screen, page or design) AND a visible change (move, overlay, padding, colour, size, position, copy...), or says "draft
mode" as a request. Only Simon's own typed text counts (decision_ledger.typed_only): an hc relay or a worker's
report (READY, BLOCKED, EVIDENCE, REPORT TO ORCHESTRATOR, [from <address>]) never enters or leaves draft mode, however
many screenshot or evidence words it holds. A direct exit word ("done", "implement", "ship it", "implementation
mode"), a merge order, or Simon saying he is leaving prints EXIT_LINE, which ends draft mode: the queued checks,
review, gate and push run now, so work keeps shipping while he is away (2026-12-11: a draft mode entered from worker
reports held every PR's review, gate and push overnight). Silence means this prompt changes nothing.
A merge order ends draft mode for the PRs it names only (MERGE_LINE): drive each to merged, never ask again.
`hook` (hooks/task-intake.sh, on Claude and Codex) also writes each typed exit, merge order and draft entry to
bin/human_record.py, the one shared record, and prints RELEASE_LINE in any session in draft mode once an exit or merge
typed in ANOTHER session (any host, any machine) is newer than its own draft entry (2026-12-11: Simon's "implement"
in the Claude orchestrator did not release the Codex orchestrator, which held until he typed it in its terminal).
A worker brief is draft when it carries a `Mode: draft` line. A restore ask ("original", "as it was", "keep
the design") adds the BASELINE clause: the before image is the earliest approved one, never a prior head.
"""

import json
import os
import re
import sys
from pathlib import Path

from decision_ledger import explicit_orders, typed_only

WORK = re.compile(
    r"(#\d+|\bpr\b|pull request|\bpreview|screenshot|mock-?up|on my phone|\blooks?\b(?!\s+(?:through|into|at|for|over|around|back|up)\b)|"
    r"\b(?:this|the|that) (?:screen|page|design|sheet|modal|card|header|banner)\b)", re.I)
VISUAL = re.compile(
    r"\b(move|moved|overlay|padding|spacing|margin|gap|align|aligned|cent(?:er|re)d?|bigger|smaller|larger|"
    r"wider|narrower|taller|shorter|colou?r|font|bold|icon|button|the x|close x|position|sticky|fixed(?= (?:position|header|footer|bar|nav|width|height|size))|hide|"
    r"show|layout|copy|wording|label|rounded|radius|shadow|border|top|bottom|left|right|overlap|clipped|"
    r"cut off|too (?:big|small|long|close))\b", re.I)
# "look through/into/at" and "fixed" as in repaired are workflow words, not visual feedback (2026-12-12: a scope note
# asking to look through past sessions for what should be fixed entered draft mode). "Fixed" counts only as a layout
# word ("fixed header", "fixed position").
# "Order" describes both workflow and layout. Look for the requested rearrangement or a UI element.
VISUAL_ORDER = re.compile(
    r"\b(?:(?:swap|reverse|change|flip) the order\b|(?:tab|display|visual|reading|card|button) order\b|"
    r"order (?:of )?(?:the |these |those )?(?:cards|buttons|tabs|items|fields|sections|rows)\b)", re.I)
RESTORE = re.compile(r"\b(original(?:ly)?|as it was|as before|keep the design|restore|put it back|revert the design)\b",
                     re.I)
EXPLICIT = re.compile(
    r"^\s*(?:please\s+)?draft mode\b|"
    r"\b(?:use|enter|enable|start|switch to|go (?:back )?to|stay in|remain in|"
    r"(?:keep|hold)\b[^.!?;\n]*?\bin|(?:do not|don['’]t|never) (?:leave|exit)) draft mode\b", re.I | re.M)
# A quoted label can be the subject of a visual edit, but its words cannot switch modes.
INLINE_QUOTE = re.compile(r'''"[^"\n]*"|“[^”\n]*”|`[^`\n]*`|(?<!\w)'[^'\n]*'(?!\w)|‘[^’\n]*’''')
EXIT = re.compile(r"(^\s*(done|implement\b|ship it)|implementation mode|\bi'?m done\b|\bthat'?s all\b)", re.I | re.M)
# Simon stepping away ends the feedback loop: nobody is left to give the exit word.
LEAVING = re.compile(r"\b(?:going to (?:bed|sleep)|off to (?:bed|sleep)|good ?night|i'?m (?:off|leaving|heading out)\b|"
                     r"heading (?:out|off)|(?:be )?back (?:tomorrow|later|in the morning)|signing off|logging off|afk|"
                     r"(?:while|when) i(?:'m| am) (?:asleep|away|out|gone)|overnight)", re.I)
WORKER = re.compile(r"^\s*mode:\s*draft\b", re.I | re.M)
# A turn that opens with an upper-case report label ("MORNING SWEEP DELIVERED:", "MERGE STATUS:") is a pasted or
# relayed agent report, never a mode word of Simon's, however many visual, exit or "overnight" words it carries
# (2026-12-11: a pasted sweep report read as a leaving line). Draft mode only: merge authority remains with the supervising session.
REPORT_LABEL = re.compile(r"\A\W*[A-Z]{2,}(?:[ /-][A-Z]{2,}){1,5}:\s")

RULE = ("make the visible edit and let his preview show it; run only the affected test file; queue every "
        "other change as a `## Draft queue` row; no gate list, suite, typecheck, scripted walk, pass table, "
        "review, judge or push per message; every check runs once, on his exit word (done, implement, ship it)")
LINE = ("DRAFT MODE (design or visual feedback on open work; references/workflow-loops.md § Draft mode; this "
        "replaces the quick path's gate list): " + RULE + ". Relaying it to a PR worker: start the brief "
        "with `Mode: draft` and bound it the same way: one edit, the affected test file, at most 3 "
        "screenshots at the viewport he used, a 10-minute time box, full checks only on his exit word. "
        "During a live walk, give it to the agent holding the walk stack or make it yourself, never to a "
        "worker inside a long-running step; no ack in 2 minutes: make it yourself; start a background "
        "PR head watch and pull the new head into the walk stack (references/parallelization.md "
        "§ Orchestrate from the top).")
EXIT_LINE = ("DRAFT MODE ENDED (Simon's exit word or leaving; references/workflow-loops.md § Draft mode): "
             "run every queued check, review, gate and push now, in implementation mode, and keep shipping while he "
             "is away; re-enter draft mode only on his next own typed design feedback.")
MERGE_LINE = ("DRAFT MODE ENDED FOR {prs} (Simon's merge order; references/workflow-loops.md § Draft mode): drive each "
              "to merged now: merge main, fix every gate, CI green on the exact head, then gh pr merge "
              "--match-head-commit <head>; never ask him again, and never put `type implement` in an Action needed "
              "line for these PRs.")
RELEASE_LINE = ("DRAFT MODE ENDED ELSEWHERE (Simon typed \"{quote}\" in {host} session {session} at {ts}; "
                "bin/human_record.py, the shared record every host reads): his words count in every session. {rest}")
TAGS = ("agent-message", "cross-session-message", "task-notification", "system-reminder")
WORKER_LINE = ("DRAFT MODE (your brief says Mode: draft; references/workflow-loops.md § Draft mode): make the "
               "one edit, run only the affected test file, commit and push within a 10-minute time box, "
               "return at most 3 screenshots at the viewport named; no full build, static export, measurement "
               "pass, screenshot sweep, gate list, full suite, pixel diff, second viewport, review or ship stage "
               "until a brief says Mode: implementation. At 10 minutes unfinished, push what you have and "
               "report the one blocker.")


BASELINE = ("BASELINE (Simon asked for the original; references/screenshot-review.md § Baseline for a restore "
            "ask): compare against the earliest approved image of that screen (the PR's first evidence "
            "screenshots, the approved mockup, or the pre-change production capture), never the previous head "
            "and never main once main holds the change; each caption names the baseline file.")


def is_draft(text):
    return line(text).startswith("DRAFT MODE (")


def line(text, worker=False):
    if worker:
        found = WORKER_LINE if WORKER.search(text) else ""
    else:
        text = typed_only(text)
        if REPORT_LABEL.match(text):
            return ""
        commands = INLINE_QUOTE.sub(" ", text)
        prs = [n for n, _, _ in explicit_orders(commands)]
        merge = MERGE_LINE.format(prs=", ".join("#" + n for n in prs)) if prs else ""
        if EXIT.search(commands) or LEAVING.search(commands):
            return EXIT_LINE + (" " + merge if merge else "")
        if merge:
            return merge
        visual = VISUAL.search(text) or VISUAL_ORDER.search(text) or RESTORE.search(text)
        found = LINE if EXPLICIT.search(commands) or (WORK.search(text) and visual) else ""
    if found and RESTORE.search(text):
        found += " " + BASELINE
    return found


def _strip(prompt):
    for tag in TAGS:
        prompt = re.sub(r"<" + tag + r"\b[^>]*>.*?</" + tag + r">", "", prompt, flags=re.S | re.I)
    return prompt.strip()


def _in_draft(session, cwd):
    """True when this session entered draft mode from Simon's typed feedback, or its plan holds draft rows."""
    import human_record
    if human_record.last_draft(session):
        return True
    try:
        import obligations
        return bool(cwd) and obligations._draft_held(cwd) > 0
    except Exception:
        return False


def _told(session):
    path = Path(os.environ.get("DECISION_LEDGER_HOME") or Path.home() / ".agents" / "state") / "draft-told" / session
    try:
        return path, set(path.read_text().split())
    except OSError:
        return path, set()


def _record(session, own, out, transcript, host):
    """Write Simon's typed mode words to the shared record (bin/human_record.py)."""
    import human_record
    prs = [n for n, _, _ in explicit_orders(INLINE_QUOTE.sub(" ", own))]
    if out.startswith(EXIT_LINE):
        human_record.log(session, "exit", own, transcript, host)
    if prs and out.startswith("DRAFT MODE ENDED"):
        human_record.log(session, "merge", own, transcript, host, prs)
    if out.startswith("DRAFT MODE ("):
        human_record.log(session, "draft", own, transcript, host)


def released(session):
    """RELEASE_LINE for exits and merge orders typed in other sessions after this session's last draft entry and
    not yet shown here, or ""."""
    import human_record
    path, told = _told(session)
    since = human_record.last_draft(session)
    fresh = [e for e in human_record.entries(verify=False) if e.get("session") != session and e["ts"] > since
             and e["mode"] in ("exit", "merge") and e["id"] not in told
             and human_record._recent([e], human_record.WINDOW_H if e["mode"] == "exit"
                                      else human_record.MERGE_WINDOW_H) and human_record.typed_in(e)]
    if not fresh:
        return ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(sorted(told | {e["id"] for e in fresh})))
    last = fresh[-1]
    rest = EXIT_LINE.split("): ", 1)[1] if any(e["mode"] == "exit" for e in fresh) else ""
    prs = sorted({p for e in fresh if e["mode"] == "merge" for p in e.get("prs") or []}, key=int)
    if prs:
        rest += (" " if rest else "") + MERGE_LINE.format(prs=", ".join("#" + p for p in prs)).split("): ", 1)[1]
    return RELEASE_LINE.format(quote=last["quote"][:80], host=last.get("host") or "another",
                               session=last["session"][:8], ts=last["ts"], rest=rest)


def sleep_context(payload):
    import human_record
    text = str(payload.get('prompt') or '').strip()
    session = str(payload.get('session_id') or '')
    # Give the orchestrator a native source reference. Reading the original verified
    # turn and updating admission happen outside the prompt hook's time budget.
    if not text or len(text) > 100 or not session:
        return ""
    import machine_allocator
    import shlex
    intent = machine_allocator.sleep_intent(text, 0)
    if not intent:
        return ""
    path = human_record.transcript_for(session, str(payload.get("transcript_path") or ""))
    if not path:
        return ""
    argv = [sys.executable, str(machine_allocator.agents_home() / "bin/machine_allocator.py"),
                          "sleep-order", "--session", session, "--transcript", path,
                          "--cwd", str(payload.get("cwd") or ""), "--expect", "sleep" if intent['quiet'] else "awake"]
    data = machine_allocator.read_registry()
    native_host = next((m for m in data.get('machines', []) if m.get('local')), {})
    if native_host.get('name'):
        argv += ['--source-machine', native_host['name']]
    command = 'python3 ~/.agents/bin/machine_allocator.py ' + shlex.join(argv[2:])
    if machine_allocator.this_role(data) == 'orchestrator':
        # The native prompt is persisted asynchronously by the host. Hand the
        # same verified command to the session for retry if the frame is late.
        import subprocess
        try:
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass
    return ("Sleep placement: run on the registered orchestrator: " + command +
            ". Follow the stepping-away handover for every source worker on a verified sleep order.")


def hook(payload, host=""):
    """The UserPromptSubmit step: classify this prompt, record Simon's typed mode words in the shared record, and
    release draft mode here when he ended it in another session. Returns the line to inject, or ""."""
    import human_record
    session = re.sub(r"[^\w.-]", "", str(payload.get("session_id") or ""))
    text = _strip(str(payload.get("prompt") or ""))
    sleep_line = sleep_context(payload)
    if sleep_line:
        return sleep_line
    out = line(text) if text else ""
    own = typed_only(text) if text else ""
    transcript = human_record.transcript_for(session, str(payload.get("transcript_path") or "")) if out else ""
    # No transcript: a line no reader could verify. A launch brief another agent passed as this terminal's first
    # prompt is recorded by the host as a user message, but it is never Simon's.
    if session and own and transcript and not human_record.is_brief(own, os.environ.get("HC_TERMINAL_ID") or "-"):
        _record(session, own, out, transcript, host)
    if out or not session or not _in_draft(session, str(payload.get("cwd") or "")):
        return out
    return released(session)


def main(argv):
    if argv and argv[0] == "hook":
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            return 0
        host = argv[argv.index("--host") + 1] if "--host" in argv[:-1] else ""
        payload = payload if isinstance(payload, dict) else {}
        if "--worker" in argv:
            out = sleep_context(payload) or line(str(payload.get("prompt") or ""), worker=True)
        else:
            out = hook(payload, host)
        if out:
            print(out)
        return 0
    if not argv or argv[0] != "prompt":
        print("usage: draft_mode.py prompt [--worker] < text | hook [--host H] < hook-payload.json", file=sys.stderr)
        return 2
    out = line(sys.stdin.read(), worker="--worker" in argv[1:])
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
