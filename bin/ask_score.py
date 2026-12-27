#!/usr/bin/env python3
"""How often the check on open asks is right, and the saved cases a new version of it must pass.

  ask_score.py mark KEY STATE [--by WHO] [--note TEXT] [--keep]   the true state of an ask the check judged; a wrong verdict becomes a case; --keep also saves a right one
  ask_score.py miss [--known] --words FILE "HIS EXACT WORDS"       an ask the check did not list; --known saves without a missed mark
  ask_score.py notmine --rows FILE "THE WORDS"           words that must not count as his; FILE: {chat name: [its transcript rows]}
  ask_score.py cases                                     run every saved case on this version; exit 1 unless each is right or marked open
  ask_score.py open CASE --why CAUSE [--days N]          this case stays wrong for now: its cause in words, for at most OPEN_D days
  ask_score.py score [--days N]                          per day the asks called open that were already settled, and of the verdicts
                                                         marked by hand: right, wrong, false alarm, missed, called done but open;
                                                         then both kinds of error apart: open called settled (must be 0), settled called open

KEY is the end of the row name ask-KEY. Cases are only ever added: a changed or removed one stops the run. A version passes when no
open ask is called done, no case the last passing version got right is lost, and each case it gets wrong has a written cause that has not
run out (three runs in a row had passed with the same 7 of 31 wrong, 25 Dec 2026). bin/config-land-check.py refuses a changed
bin/ask_audit.py without that pass (problem()). Everything stays in state/auditor: his words are private.
"""
# mainstream: {"capability":"ask-score","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/json.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ask_audit  # noqa: E402

STATE = ask_audit.auditor.STATE
OPEN = ("missing", "claimed", "unread")
PART = re.compile(r"\n\s*\n|\n(?=[-*•]\s|\d+[.)]\s)")  # a paragraph, or a bullet with what stands under it
SETTLED = ("done", "answered", "dropped", "kept")
LOST, NOISE = "open called settled", "settled called open"  # the first loses his ask and must stay 0; the second costs a look
OPEN_D = 14  # days a known wrong case may stand on its written cause; then somebody repairs it or writes why it still can't be
TRIES = 3   # a case that fails is run twice more; two of three decide, so one odd answer neither passes nor fails a version,
            # except an open ask called done, which fails it


def lines(name):
    try:
        return [json.loads(x) for x in (STATE / name).read_text(encoding="utf-8").splitlines() if x.strip()]
    except FileNotFoundError:
        return []


def keep(path, text, flags=os.O_APPEND):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600), "a" if flags == os.O_APPEND else "w", encoding="utf-8") as f:
        f.write(text)


def save_case(case):
    text = json.dumps(case, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
    path = STATE / "ask-cases" / (hashlib.sha256(text.encode()).hexdigest()[:16] + ".json")
    if not path.exists():
        keep(path, text, os.O_EXCL)
    return path


def error(was, should):
    """Which of the two kinds of error this is; '' when both sides agree on finished or not. "landed" for an ask still open
    hides it as "done" would: nobody gets it as work."""
    if was == "landed":
        return LOST if should in OPEN else ""
    return "" if (was in SETTLED) == (should in SETTLED) else LOST if was in SETTLED else NOISE


def both(kinds):
    """The two numbers, always both."""
    return ", ".join(f"{sum(k == name for k in kinds)} {name}" + (" (must be 0)" if name == LOST else "") for name in (LOST, NOISE))


def result(was, should):
    if was == should or was in OPEN and should in OPEN:
        return "right"
    if error(was, should) == LOST:
        return "called done, was open"
    return "false alarm" if was in OPEN else "wrong"


def forget(key):
    """Drop the stored verdict, so the next run judges the ask again; a settled one is otherwise kept for good."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(STATE / "ask-runs.lock", "w") as lock:  # the run's lock: one at work would write the old verdict back
        fcntl.flock(lock, fcntl.LOCK_EX)
        memory = ask_audit.Memory(STATE / "asks.json")
        if memory.verdicts.pop(key, None) is not None:
            memory.save()


def shown():
    """Each verdict with what it rested on; one that said the same again stands with its own time (ask_audit.Memory.show)."""
    last = {}
    for r in lines("shown.jsonl"):
        key = r.get("again") or r["ask"]["key"]
        if "again" in r and key not in last:
            continue
        last[key] = {**last[key], "at": r["at"], "until": r["until"]} if "again" in r else r
        yield last[key]


def mark(a):
    found = [r for r in shown() if r["ask"]["key"] == a.key.removeprefix("ask-")]
    if not found:
        print(f"ask_score: no verdict on record for {a.key}", file=sys.stderr)
        return 2
    last = found[-1]
    said = result(last["ask"]["state"], a.state)
    keep(STATE / "ask-marks.jsonl", json.dumps({"at": time.time(), "judged": last["at"], "key": last["ask"]["key"], "was": last["ask"]["state"],
                                               "should": a.state, "result": said, "by": a.by, "note": a.note}, ensure_ascii=False) + "\n")
    if said != "right" or getattr(a,"keep",False):
        ask = {k: v for k, v in last["ask"].items() if k not in ("state", "why", "said", "proof")}
        save_case({"kind": "verdict", "ask": ask, "docs": last["docs"], "until": last["until"], "should": a.state, "note": a.note})
    if said != "right":
        forget(last["ask"]["key"])
    print(f"{said}: {last['ask']['quote'][:80]}")
    return 0


def miss(a):
    text = Path(a.words).read_text(encoding="utf-8")
    if ask_audit.flat(a.quote) not in ask_audit.flat(text):
        print("ask_score: those are not words of that message", file=sys.stderr)
        return 2
    save_case({"kind": "list", "text": text, "must_list": a.quote})
    if not getattr(a,"known",False):
        keep(STATE / "ask-marks.jsonl", json.dumps({"at": time.time(), "judged": time.time(), "result": "missed", "note": a.quote}, ensure_ascii=False) + "\n")
    print("known answer: saved as a case" if getattr(a,"known",False) else "missed: saved as a case")
    return 0


def read_as_his(chats):
    """The messages the check would take as his from these chats alone, read the way a run reads them."""
    kept = ask_audit.PROJECTS, ask_audit.CODEX
    with tempfile.TemporaryDirectory() as folder:
        ask_audit.PROJECTS, ask_audit.CODEX = Path(folder), Path(folder) / "none"
        try:
            (Path(folder) / "-case-shop").mkdir()
            for name, rows in chats.items():
                (Path(folder) / "-case-shop" / f"{Path(name).stem}.jsonl").write_text(
                    "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")
            return ask_audit.read_chats(Path("/case/shop"), 0, float("inf"))[0]
        finally:
            ask_audit.PROJECTS, ask_audit.CODEX = kept


def not_his(case):
    want = ask_audit.flat(case["must_not_list"])
    return not any(want in ask_audit.flat(m["text"]) for m in read_as_his(case["chats"]))


def notmine(a):
    chats = json.loads(Path(a.rows).read_text(encoding="utf-8"))
    if ask_audit.flat(a.quote) not in ask_audit.flat(json.dumps(chats, ensure_ascii=False)):
        print("ask_score: those words are in none of these rows", file=sys.stderr)
        return 2
    save_case({"kind": "not his", "chats": chats, "must_not_list": a.quote})
    print("saved as a case: these words are not his")
    return 0


def late_proof(rows=None):
    """Called open, then settled by a proof that was already there: a false alarm nobody has to report. [(judged at, key)]"""
    out, last = [], {}
    for r in shown() if rows is None else rows:
        ask, before = r["ask"], last.get(r["ask"]["key"])
        named = [d["t"] for d in r["docs"] if d["id"] in ask["proof"]]
        if before and before["ask"]["state"] in OPEN and ask["state"] in ("done", "answered") and named and max(named) < before["until"]:
            out.append((before["at"], ask["key"]))
        last[ask["key"]] = r
    return out


def lists(case, asks):
    """Whether one of the asks is the wanted one: quoted from its words, or from another line of the same bullet or paragraph and
    about the same thing. 24 Dec 2026: "129 plan" was listed by its last line, "so gift another membership", and counted as lost."""
    flat = ask_audit.flat
    want = flat(case["must_list"])
    part = next((flat(p) for p in PART.split(case["text"]) if want in flat(p)), "")
    for a in asks:
        quote, about = flat(a["quote"]), set(flat(a["quote"] + " " + a["ask"]).split())
        if want in quote or quote in want or quote in part and set(want.split()) <= about or covers(quote, want, part):
            return True
    return False


def covers(quote, want, part):
    """Whether this quote holds at least half of the wanted words at their own place in the same bullet or paragraph. 25 Dec 2026: a
    request listed by the first half of its sentence in every run counted as lost, because the case kept the second half."""
    def place(words):
        found = re.search(rf"(?<!\S){re.escape(words)}(?!\S)", part) if words else None
        return range(len(part[:found.start()].split()), len(part[:found.end()].split())) if found else range(0)
    wanted = place(want)
    return bool(wanted) and 2 * len(set(wanted) & set(place(quote))) >= len(wanted)


def run_case(case, model):
    """(passed, which kind of error, what the check said)"""
    if case["kind"] == "not his":
        return not_his(case), "", ""
    if case["kind"] == "list":
        said = [{"id": "m1", "t": 1.0, "sid": "case", "text": case["text"]}]
        asks, _ = ask_audit.list_asks(said, model, dict.fromkeys(("calls", "tokens", "failed", "not his words", "kept"), 0), ask_audit.Memory())
        return lists(case, asks), "", ""
    ask, meter = {**case["ask"], "id": "a1"}, dict.fromkeys(("calls", "tokens", "failed", "not his words", "kept"), 0)
    said = ask_audit.judge([ask], ask_audit.Proof(case["docs"]), case["until"], model, meter, ask_audit.Memory())[0]
    got = said["state"]
    if meter["failed"]:
        raise RuntimeError("no usable answer from the model")
    return result(got, case["should"]) == "right", error(got, case["should"]), f"{got}: {said.get('why') or ''}"


def version(root=HERE.parent):
    return hashlib.sha256((Path(root) / "bin" / "ask_audit.py").read_bytes()).hexdigest()[:16]


def saved():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted((STATE / "ask-cases").glob("*.json"))}


def tampered():
    """Cases of an earlier run that are gone, and files whose content no longer fits their name."""
    here = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest()[:16] for p in (STATE / "ask-cases").glob("*.json")}
    known = {c for r in lines("ask-case-runs.jsonl") for c in r["right"] + r["wrong"]}
    return sorted(known - set(here) | {n for n, now in here.items() if n != now})


def stands_open(now=None):
    """{case: cause} of the wrong cases whose written cause has not run out."""
    last = {r["case"]: r for r in lines("ask-case-open.jsonl")}
    return {n: r["why"] for n, r in last.items() if r["until"] > (now or time.time())}


def mark_open(a):
    if a.case not in saved() or len(a.why.split()) < 4 or not 0 < a.days <= OPEN_D:
        print(f"ask_score: name a saved case, its cause in four words or more, and at most {OPEN_D} days", file=sys.stderr)
        return 1
    keep(STATE / "ask-case-open.jsonl", json.dumps({"at": time.time(), "case": a.case, "why": a.why, "until": time.time() + a.days * 86400}, ensure_ascii=False) + "\n")
    print(f"{a.case} stands open for {a.days:g} days: {a.why}")
    return 0


SIDE_BY_SIDE = 4  # cases asked at once: 42 in a row took over half an hour


def settle():
    """A cause written after a run counts for that run: only then is nothing asked again. An open ask called done, or a case that was right
    before, is no matter of a cause."""
    last = next((r for r in reversed(lines("ask-case-runs.jsonl")) if r["version"] == version()), None)
    if not last or last["passed"] or last.get("worst") != [] or last.get("lost") != [] or set(saved()) != set(last["right"]) | set(last["wrong"]):
        print("ask_score: the last run of this version has nothing that a cause could settle: run the cases", file=sys.stderr)
        return 1
    bare = sorted(set(last["wrong"]) - set(stands_open()))
    if bare:
        print("ask_score: still without a cause: " + ", ".join(bare), file=sys.stderr)
        return 1
    keep(STATE / "ask-case-runs.jsonl", json.dumps({**last, "at": time.time(), "passed": True, "settled": last["at"]}) + "\n")
    print(f"PASSED: the {len(last['wrong'])} wrong cases of that run have their causes now")
    return 0


def cases(a, model=ask_audit.auditor.model):
    if getattr(a, "settle", False):
        return settle()
    if tampered():
        print("ask_score: cases were changed or removed: " + ", ".join(tampered()), file=sys.stderr)
        return 1
    every=saved()
    if not every:
        print("no saved cases yet: add known answers first (mark --keep, miss --known)")
        return 1
    tried = version()  # the code this run has loaded; the file may change while it runs
    right, wrong, worst, kinds, whys = [], [], [], [], {}
    stands = stands_open()
    # A run that only the usage limit stopped goes on with its answers. One that ended has none left: no case is asked until it fits.
    part, answered, goes_on = STATE / "ask-case-part.json", {}, False
    try:
        begun = json.loads(part.read_text())
        answered = begun["answers"] if begun["version"] == version() and begun["cases"] == sorted(every) else {}
        goes_on = bool(answered)
        part.unlink()
    except (OSError, ValueError, KeyError): pass

    def tried_out(name, case):
        def once():
            try:
                return run_case(case, model)
            except RuntimeError:  # one answer of a few hundred does not come: asked again, a second silence ends the run
                return run_case(case, model)
        tries = [once()]
        # A settled ask whose cause is written down is wrong whatever a majority says, and it can't be called done wrongly.
        return tries if tries[0][0] or name in stands and case.get("should") in SETTLED else tries + [once() for _ in range(TRIES - 1)]

    def in_turn():
        import concurrent.futures
        import quota_resume
        yield from ((row, answered[row[0]]) for row in every.items() if row[0] in answered)
        rows = sorted((row for row in every.items() if row[0] not in answered), key=lambda row: row[1].get("should") not in OPEN)  # the error that ends a run comes first
        with concurrent.futures.ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
            for at in range(0, len(rows), 2 * SIDE_BY_SIDE):
                if (len(rows) > 2 * SIDE_BY_SIDE or goes_on) and not quota_resume.room_for_a_run():
                    keep(part, json.dumps({"version": tried, "cases": sorted(every), "answers": answered}), os.O_TRUNC)
                    raise SystemExit(f"ask_score: stopped after {len(answered)} of {len(every)} cases, the usage limit is nearly full; the next run of this version goes on from there")
                some = rows[at:at + 2 * SIDE_BY_SIDE]
                for row, tries in zip(some, pool.map(lambda row: tried_out(*row), some)):
                    answered[row[0]] = tries
                    yield row, tries
    for (name, case), tries in in_turn():
        called_done = any(t[1] == LOST for t in tries)  # in any try: two good ones never outvote it
        ok = sum(t[0] for t in tries) * 2 > len(tries) and not called_done
        (right if ok else wrong).append(name)
        if called_done:
            worst.append(name)
        kinds.append("" if ok else LOST if called_done else next((t[1] for t in tries if t[1]), ""))
        whys[name] = [] if ok else [t[2] for t in tries if not t[0]]
        print(f"{'ok   ' if ok else 'WRONG'} {name} {case.get('should') or ('must list' if case['kind'] == 'list' else 'not his')}: {(case.get('ask') or {}).get('quote', case.get('must_list') or case.get('must_not_list') or '')[:90]}", flush=True)
        if called_done:  # no later case can make this run pass: the rest is not paid for
            break
    if version() != tried:
        print("ask_score: bin/ask_audit.py changed during the run, so nothing was written down: run it again", file=sys.stderr)
        return 1
    before = next((r["right"] for r in reversed(lines("ask-case-runs.jsonl")) if r["passed"]), [])
    lost = sorted(set(before) & set(wrong))
    standing = stands_open()
    bare = [n for n in wrong if n not in standing]
    passed = bool(right or wrong) and not lost and not worst and not bare
    keep(STATE / "ask-case-runs.jsonl", json.dumps({"at": time.time(), "version": version(), "right": right, "wrong": wrong, "passed": passed, "worst": worst, "lost": lost}) + "\n")
    try:
        import orchestrator_log
        orchestrator_log._append([dict(t='ask-case-run',at=time.time(),nonempty=True,passed=passed,cases=len(every))],orchestrator_log.log_path())
    except OSError: pass
    print("\n".join(f"  {name}: {each[:260]}" for name in wrong for each in whys[name] if each))
    print(f"{len(right)} of {len(right) + len(wrong)} right; {len(lost)} lost since the last passing version; {len(worst)} open asks called done: "
          + ("PASSED" if passed else "NOT PASSED"))
    for n in wrong:
        print(f"  {n}: " + (f"open, {standing[n]}" if n in standing else "wrong without a cause: repair it, or ask_score.py open " + n + ' --why "<cause>"'))
    print(both(kinds))
    return 0 if passed else 1


def taken_back(root):
    """How often the landing took a change to the check back today (`Revert "revert(...` puts one in again)."""
    out = subprocess.run(["git", "-C", str(root), "log", "--format=%H", "--since=midnight", "--grep=^revert(config): auto-revert ", "origin/main", "--", "bin/ask_audit.py"],
                         capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise RuntimeError("cannot read today's reverts: " + out.stderr.strip()[:120])
    return len(out.stdout.split())


def problem(root):
    """'' when this version of the check may land, else why not."""
    if taken_back(root) >= 2:
        return "2 changes to the check were taken back today: it stays as it is until tomorrow"
    if tampered():
        return "saved cases of the check on open asks were changed or removed"
    if not saved():
        return "no saved cases yet: add known answers first (mark --keep, miss --known)"
    runs = [r for r in lines("ask-case-runs.jsonl") if r["version"] == version(root)]
    if not runs or not runs[-1]["passed"]:
        return "bin/ask_audit.py changed and this version has no passing run of the saved cases: python3 bin/ask_score.py cases"
    new = set(saved()) - set(runs[-1]["right"]) - set(runs[-1]["wrong"])
    return f"{len(new)} saved cases are newer than this version's run: python3 bin/ask_score.py cases" if new else ""


def score(a, now=None):
    since, days = (now or time.time()) - a.days * 86400, {}
    marked = lines("ask-marks.jsonl")
    seen = {(m["judged"], m["key"]) for m in marked if m["result"] == "false alarm"}  # found by hand and by itself is one alarm
    marks = [(m["judged"], m["result"], error(m["was"], m["should"]) if "was" in m else "") for m in marked]
    called, date = {}, lambda t: time.strftime("%Y-%m-%d", time.localtime(t))

    def noted():
        for r in shown():
            if r["ask"]["state"] in OPEN and r["at"] >= since:
                called.setdefault(date(r["at"]), set()).add(r["ask"]["key"])
            yield r
    late = [(t, key) for t, key in late_proof(noted()) if t >= since]
    # Only errors are found by themselves, so they never stand under a share of right ones: that needs verdicts marked by hand
    # ("0% right of 131 known" on 24 Dec 2026 was 130 false alarms in 830 asks, and no mark).
    for t, said, _ in sorted(m for m in marks if m[0] >= since):
        got = days.setdefault(date(t), {})
        got[said] = got.get(said, 0) + 1
    early = {}
    for t, key in late:
        early.setdefault(date(t), set()).add(key)
        called.setdefault(date(t), set()).add(key)
    for day in sorted({*called, *days}):
        got = days.get(day, {})
        print(f"{day}: {len(early.get(day, ()))} of {len(called.get(day, ()))} asks called open were already settled; by hand: " + (
            f"{round(100 * got.get('right', 0) / sum(got.values()))}% right of {sum(got.values())} marked, " + ", ".join(f"{n} {s}" for s, n in got.items())
            if got else "none marked"))
    whole = max((day for day in called if day < date(now or time.time())), default="")  # the proof for today's asks is still to come
    if whole:
        import orchestrator_log
        orchestrator_log.signal("ask-score", day=whole, share=round(len(early.get(whole, ())) / len(called[whole]), 3))
    marks = [m for m in marks if m[0] >= since] + [(t, "false alarm", NOISE) for t, key in late if (t, key) not in seen]
    print(both([k for *_, k in marks]) if marks else "no verdict was checked against the truth yet")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mark")
    m.add_argument("key")
    m.add_argument("state", choices=ask_audit.STATES)
    m.add_argument("--by", default="orchestrator")
    m.add_argument("--note", default="")
    m.add_argument("--keep", action="store_true", help="save a right verdict as a case too")
    n = sub.add_parser("miss")
    n.add_argument("--words", required=True)
    n.add_argument("--known", action="store_true", help="save a known list answer without a missed mark")
    n.add_argument("quote")
    w = sub.add_parser("notmine")
    w.add_argument("--rows", required=True)
    w.add_argument("quote")
    c = sub.add_parser("cases")
    c.add_argument("--settle", action="store_true", help="count the causes written since the last run of this version, without asking the model again")
    o = sub.add_parser("open")
    o.add_argument("case")
    o.add_argument("--why", required=True)
    o.add_argument("--days", type=float, default=OPEN_D)
    s = sub.add_parser("score")
    s.add_argument("--days", type=float, default=14)
    a = p.parse_args(argv)
    return {"mark": mark, "miss": miss, "notmine": notmine, "cases": cases, "open": mark_open, "score": score}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
