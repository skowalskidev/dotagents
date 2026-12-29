#!/usr/bin/env python3
"""The durability gate every learning passes before it is written as config or memory.

Why: the end-of-session learning and in-session memory writes turned situational instructions into
standing rules. A one-night provider switch made because one subscription's limits were closing in was
saved as "new tasks use Codex", and the config would have learned "we prefer OpenAI". The config keeps
only long-term rules; what is true because of the current state is acted on in the session and dropped.

Classes (one per candidate learning):
  PERMANENT    a standing rule that still holds next month in a different task. Lands.
  SITUATIONAL  true now because of current state: quota or usage limits, machine load, today's
               priorities, a temporary outage, a deadline, one PR. Acted on in the session only; when a
               general mechanism sits behind it, that mechanism is proposed as a new candidate instead
               (e.g. "when one subscription nears its limit, start new tasks on the one with headroom,
               reading both meters", never "prefer OpenAI").
  ONE-OFF      a single instruction for this task. Dropped from learning.

How: an independent model reasons over each candidate (bin/haiku_judge.py kind learning-durability, the
cheapest adequate tier on the subscription, never the session's own model), given the candidate, the
deciding-word hints this module finds and, for a memory write, Simon's newest typed messages. The cue
scan below is the prefilter and the fallback when no verdict comes back (judge off, timeout): a task-scope
cue makes ONE-OFF, a transient time or state cue makes SITUATIONAL, no cue keeps PERMANENT.

CLI:
  learning_durability.py classify "<candidate>" ["<candidate>" ...]   one hand-back line per candidate
  learning_durability.py classify --json < candidates.json            [{"text": ...}] -> rows as JSON
  Exit 0 when every candidate is PERMANENT, 1 when any is not (the caller writes only PERMANENT rows).
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
CLASSES = ("PERMANENT", "SITUATIONAL", "ONE-OFF")

# A candidate scoped to one task, PR or run: the instruction ends with the task.
TASK_CUE = re.compile(
    r"\b(for|in|on) this (task|pr|pull request|ticket|branch|session|run|batch|change)\b"
    r"|\b(just|only) (this|for) (once|time)\b|\bthis one time\b", re.I)
# A candidate whose reason is the current moment or a transient state.
TIME_CUE = re.compile(
    r"\b(right now|tonight|today|this (morning|afternoon|evening|week|weekend|sprint)|at this point"
    r"|at the moment|for now|for the time being|for today|temporarily|until (the )?(reset|tomorrow|monday|"
    r"tuesday|wednesday|thursday|friday|weekend|deadline|demo|release))\b", re.I)
STATE_CUE = re.compile(
    r"\b(limits?|quota|usage|credits?|allowance)\b[^.;]{0,30}\b(closing in|near(ly)?|almost|running (out|low)"
    r"|low|hit|exhausted|maxed|used up|out)\b"
    r"|\b(closing in|running low|is down|outage|under (heavy )?load|load is (high|\d+)|deadline|before the demo)\b",
    re.I)


def cues(text: str) -> list:
    """[(kind, matched words)] for every deciding-word hint in the candidate, task scope first."""
    out = []
    for kind, rx in (("task", TASK_CUE), ("time", TIME_CUE), ("state", STATE_CUE)):
        out += [(kind, m.group(0)) for m in rx.finditer(text or "")]
    return out


def fallback(text: str) -> dict:
    """The deterministic class when no model verdict exists."""
    found = cues(text)
    if any(k == "task" for k, _ in found):
        cls = "ONE-OFF"
    elif found:
        cls = "SITUATIONAL"
    else:
        cls = "PERMANENT"
    cue = found[0][1] if found else ""
    reason = f'cue "{cue}"' if cue else "no transient or task-scope cue"
    return {"class": cls, "cue": cue, "mechanism": "", "reason": reason, "source": "cues"}


def _judge():
    spec = importlib.util.spec_from_file_location("_haiku_judge", CODE / "bin" / "haiku_judge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.judge


def classify(text: str, asked: list = None, judge=None) -> dict:
    """{"text", "class", "cue", "mechanism", "reason", "source", "lands"}; never raises."""
    base = fallback(text)
    data = {"candidate": text, "hints": [w for _, w in cues(text)], "asked": list(asked or [])[-6:]}
    try:
        verdict = (judge or _judge())("learning-durability", data)
    except Exception:
        verdict = {"ok": None}
    got = verdict.get("data") if isinstance(verdict.get("data"), dict) else {}
    cls = str(got.get("class", "")).upper().replace("ONE_OFF", "ONE-OFF").replace("ONEOFF", "ONE-OFF")
    if isinstance(verdict.get("ok"), bool) and cls in CLASSES and (cls == "PERMANENT") == verdict["ok"]:
        row = {"class": cls, "cue": str(got.get("cue", ""))[:120], "mechanism": str(got.get("mechanism", ""))[:300],
               "reason": verdict.get("reason", ""), "source": verdict.get("source", "model")}
    else:
        row = base
    if row["class"] != "SITUATIONAL":
        row["mechanism"] = ""
    return {"text": text, **row, "lands": row["class"] == "PERMANENT"}


def line(row: dict) -> str:
    """The hand-back line Simon reads to overrule: class, deciding words, candidate, proposal."""
    out = f'{row["class"]}: "{row["text"]}" ({row["reason"] or row["cue"]})'
    if row.get("mechanism"):
        out += f'; durable version to classify next: "{row["mechanism"]}"'
    return ' '.join(out.split())


def main(argv) -> int:
    if len(argv) < 2 or argv[1] != "classify":
        print(__doc__.strip().split("CLI:")[1], file=sys.stderr)
        return 2
    if argv[2:3] == ["--json"]:
        rows = [classify(c["text"] if isinstance(c, dict) else str(c)) for c in json.load(sys.stdin)]
        print(json.dumps(rows, indent=1))
    else:
        rows = [classify(t) for t in argv[2:]]
        print("\n".join(line(r) for r in rows))
    return 0 if all(r["lands"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
