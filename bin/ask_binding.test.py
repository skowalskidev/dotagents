#!/usr/bin/env python3
"""Pins bin/ask_binding.py on the 21 Dec 2026 relay case (names and ids generalized for this public repo):
Simon pasted a teammate's group-chat thread and typed five follow-ups asking for a heavy-hitter table; the Reviewer
later forwarded his bare "will you reply to <teammate> where i told you in slack?ie <channel URL>" WITH a wrong guess
of the subject (an older Pro+ summary). The relayed ask must bind to the heavy-hitter asks, never to the guess or to
the older Pro+ ask; a cite of the older ask fails, a cite of the bound one passes and is recorded; a forward carries
his words verbatim with the guess on its own marked line, and refuses words he did not type."""

import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILURES: list = []
BASE = dt.datetime(2026, 12, 21, 10, 0, 0, tzinfo=dt.timezone.utc)

PROPLUS_ASK = ("see if this was true or not and reply to dana hey did something we merged break our web upgrade "
               "on pro+ my claude is saying it couldve")
PASTED_THREAD = ('<pasted_content id="t1">\ninvestigate corroborate and reply accurately Simon [2:00 AM]\n'
                 "Basis: 357 real members, last 12 months, $82M of purchases\nDana B [2:06 AM]\n"
                 "Is that 82 M any heavy hitters lol\n</pasted_content>")
HEAVY_HITTER_ASKS = ["he's asking who im particualr aare the heave hitter s by name",
                     "and some other info tldr",
                     "and in a nice format presentable maybe rendered table or just a list not sure",
                     "also include their spends by person",
                     "maybe just the image in the top level message"]
RELAY_QUOTE = "will you reply to dana where i told you in slack?ie https://example.slack.com/archives/C0TESTCHAN1"
WRONG_GUESS = "the Dana reply (are-you-sure removal + Pro+ gap facts) goes in channel C0TESTCHAN1"
RELAY = (f"<hc from=\"t14j\">t14j forward: Simon (typed, verbatim): '{RELAY_QUOTE}'. So {WRONG_GUESS}, not the DM. "
         "Please send it there.</hc>")


def expect(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def load():
    spec = importlib.util.spec_from_file_location("ask_binding", HERE / "ask_binding.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write(path: Path, entries: list) -> str:
    """entries: (minutes after BASE, kind, text); kind user = typed by Simon, peer = a relay, assistant."""
    rows = []
    for minute, kind, text in entries:
        stamp = (BASE + dt.timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if kind == "assistant":
            rows.append({"type": "assistant", "timestamp": stamp, "message": {
                "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}})
        else:
            rows.append({"type": "user", "timestamp": stamp, "sessionId": path.stem,
                         "origin": {"kind": "human" if kind == "user" else "peer"},
                         "message": {"role": "user", "content": text}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(path)


def incident(td: str, relay: bool = True) -> str:
    """The orchestrator's transcript: the older Pro+ ask, an earlier group-chat send, the pasted thread with five
    follow-ups, then (optionally) the Reviewer's relay with its wrong guess."""
    entries = [(0, "user", PROPLUS_ASK), (1, "assistant", "Checked: nothing broke."),
               (515, "user", "send to chat in slack with dana and lee"),
               (518, "user", "i don't see it in slack in the dana and lee chat"),
               (542, "user", PASTED_THREAD)]
    entries += [(543.5 + k * 0.6, "user", a) for k, a in enumerate(HEAVY_HITTER_ASKS)]
    entries += [(550, "assistant", "Pulling the top spenders now.")]
    if relay:
        entries += [(558, "peer", RELAY)]
    return write(Path(td) / ("orchestrator.jsonl" if relay else "quiet.jsonl"), entries)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        os.environ["ASK_BINDING_STATE"] = str(Path(td) / "citations.json")
        ab = load()
        orch = incident(td)

        terms = ab.terms_from(RELAY_QUOTE)
        expect("recipient terms from the relayed words", terms, {"dana", "C0TESTCHAN1"})
        expect("the relayed words are a bare pointer", ab.pointer(RELAY_QUOTE, terms), True)
        expect("a heavy-hitter follow-up is content", ab.pointer(HEAVY_HITTER_ASKS[3], terms), False)

        found = ab.bind(orch, terms)
        bound = [a for _, a in found[0]["asks"]] if found else []
        expect("binds to the heavy-hitter asks", bound, HEAVY_HITTER_ASKS)
        expect("the bound group carries the pasted thread", found[0]["pasted"] if found else None, True)
        expect("the relayer's guess is never an ask", any("Pro+ gap" in a for g in found for _, a in g["asks"]), False)
        older = [a for g in found[1:] for _, a in g["asks"]]
        expect("the older Pro+ ask stays an older candidate", PROPLUS_ASK in older, True)
        expect("the shown binding names the newest and lists the older",
               ("heave hitter" in ab.show(found, terms), "also open, older" in ab.show(found, terms)), (True, True))

        proplus_id = next(i for g in found for i, a in g["asks"] if a == PROPLUS_ASK)
        ok, line = ab.cite(orch, proplus_id, "Pro+ summary", terms, "s1")
        expect("citing the older Pro+ ask is refused", ok, False)
        expect("the refusal names the bound ask", found[0]["id"] in line, True)
        ok, _ = ab.cite(orch, "ask-000000000000", "anything", terms, "s1")
        expect("citing an id Simon never typed is refused", ok, False)
        ok, _ = ab.cite(orch, found[0]["id"], "Top 10 spenders table", terms, "s1")
        expect("citing the bound ask passes", ok, True)
        expect("the citation is recorded for the guard",
               bool(ab.citation("s1", 0, "Top 10 spenders table")), True)
        expect("a different message text is not covered", ab.citation("s1", 0, "Pro+ summary"), None)

        expect("a relay after the last typed prompt is pending", bool(ab.pending(orch)), True)
        expect("no relay, nothing pending", ab.pending(incident(td, relay=False)), None)
        report = write(Path(td) / "report.jsonl", [(0, "user", "reply to dana when the table is ready"),
                                                   (5, "peer", "<hc from=\"t6z\">READY #812: CI green; replied to the "
                                                               "review thread and posted the message</hc>")])
        expect("a worker's own report is not a relayed send", ab.pending(report), None)

        bare = write(Path(td) / "bare.jsonl", [(0, "user", "show me the pip table"),
                                              (1, "user", "in a table like that too"), (40, "user", "reply to it")])
        got = ab.bind(bare, ab.terms_from("reply to it"))
        expect("a bare 'reply to it' binds the newest content ask", got[0]["asks"][0][1] if got else None,
               "show me the pip table")

        expect("a one-letter typo of a 5-letter name matches", ab.mentions("ask robn about it", {"robin"}), True)
        expect("a short name needs an exact match", ab.mentions("ask dan", {"dana"}), False)

        reviewer = write(Path(td) / "reviewer.jsonl", [(0, "user", "walk #812 next"), (1, "user", RELAY_QUOTE)])
        text = ab.forward_text(RELAY_QUOTE, reviewer, guess=WRONG_GUESS, source="t14j")
        lines = text.splitlines()
        expect("forward opens with its source", lines[0].startswith("FORWARD from t14j (Simon typed, verbatim,"), True)
        expect("forward quotes his words verbatim", lines[1], "> " + RELAY_QUOTE)
        expect("the guess rides on its own marked line", "Relayer's guess (unverified): " + WRONG_GUESS in lines, True)
        expect("the guess never enters the quote", any("Pro+" in ln for ln in lines if ln.startswith("> ")), False)
        expect("the receiver reads back exactly his words", ab.quote_of(text), RELAY_QUOTE)
        for name, quote, path in [("words he did not type", "reply to dana with the Pro+ facts", reviewer),
                                  ("words only relayed, not typed", RELAY_QUOTE, orch)]:
            try:
                ab.forward_text(quote, path)
                FAILURES.append(f"forward refuses {name}: no error")
            except ValueError:
                pass

    for f in FAILURES:
        print(f"FAIL {f}")
    print(f"{'ok' if not FAILURES else 'FAILED'}: ask_binding ({len(FAILURES)} failures)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
