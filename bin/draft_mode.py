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
A worker brief is draft when it carries a `Mode: draft` line. A restore ask ("original", "as it was", "keep
the design") adds the BASELINE clause: the before image is the earliest approved one, never a prior head.
"""

import re
import sys

from decision_ledger import explicit_orders, typed_only

WORK = re.compile(
    r"(#\d+|\bpr\b|pull request|\bpreview|screenshot|mock-?up|on my phone|\blooks?\b|"
    r"\b(?:this|the|that) (?:screen|page|design|sheet|modal|card|header|banner)\b)", re.I)
VISUAL = re.compile(
    r"\b(move|moved|overlay|padding|spacing|margin|gap|align|aligned|cent(?:er|re)d?|bigger|smaller|larger|"
    r"wider|narrower|taller|shorter|colou?r|font|bold|icon|button|the x|close x|position|sticky|fixed|hide|"
    r"show|layout|copy|wording|label|rounded|radius|shadow|border|top|bottom|left|right|overlap|clipped|"
    r"cut off|too (?:big|small|long|close))\b", re.I)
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
EXIT_LINE = ("DRAFT MODE ENDED (Simon's exit word, merge order or leaving; references/workflow-loops.md § Draft mode): "
             "run every queued check, review, gate and push now, in implementation mode, and keep shipping while he "
             "is away; re-enter draft mode only on his next own typed design feedback.")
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
        commands = INLINE_QUOTE.sub(" ", text)
        if EXIT.search(commands) or LEAVING.search(commands) or explicit_orders(commands):
            return EXIT_LINE
        visual = VISUAL.search(text) or VISUAL_ORDER.search(text) or RESTORE.search(text)
        found = LINE if EXPLICIT.search(commands) or (WORK.search(text) and visual) else ""
    if found and RESTORE.search(text):
        found += " " + BASELINE
    return found


def main(argv):
    if not argv or argv[0] != "prompt":
        print("usage: draft_mode.py prompt [--worker] < text", file=sys.stderr)
        return 2
    out = line(sys.stdin.read(), worker="--worker" in argv[1:])
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
