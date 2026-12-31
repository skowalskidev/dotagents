#!/usr/bin/env python3
"""Pins bin/transcript_index.py and its consumers: an incremental read equals a full parse after any sequence of
appends (a partial last line included), a replaced or rewritten transcript rebuilds, readers from the end equal a
full read, two processes folding at once agree, and every hook reader of a 136 MB-class transcript answers within
1 s once the index exists (9 Dec 2026: 9.1 s, 15.6 s and 0.7 s before)."""
from __future__ import annotations

import importlib.util
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="transcript-index-"))
BIN = Path(__file__).resolve().parent
CODE = BIN.parent
FAILURES: list = []


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ti = load("_transcript_index", BIN / "transcript_index.py")
sys.modules["_transcript_index"] = ti
guard = load("_guard_t", CODE / "bin" / "typed_messages.py")


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def row(kind, text, n):
    ts = f"2026-03-01T10:{n // 60 % 60:02d}:{n % 60:02d}.000Z"
    if kind == "typed":
        return {"type": "user", "timestamp": ts, "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}
    if kind == "relay":
        return {"type": "user", "timestamp": ts, "isMeta": True, "origin": {"kind": "peer"},
                "message": {"role": "user", "content": f'<hc from="t1">{text}</hc>'}}
    if kind == "tool":
        return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"u{n}", "content": text}]}}
    return {"type": "assistant", "timestamp": ts, "message": {"role": "assistant",
            "stop_reason": "end_turn" if kind == "handback" else "tool_use", "content": [{"type": "text", "text": text}]}}


def script(n):
    """A session: typed asks, hand-backs asking for merge words, echoes, relays and tool traffic."""
    out = []
    for k in range(n):
        out.append(row("typed", f"merge #{100 + k} when green" if k % 5 == 0 else f"status of worker {k}?", k))
        out.append(row("tool", "x" * 500, k))
        out.append(row("relay", f"ready: merge #{200 + k}", k))
        out.append(row("handback", f"Action needed: say `merge #{300 + k}`. Worker {k} report is long enough to echo.", k))
        if k % 7 == 3:  # Simon pastes a line of the reply back: an echo, not his words
            out.append(row("typed", f"> Worker {k - 1} report is long enough to echo.\nwhy?", k))
    return [json.dumps(r) + "\n" for r in out]


def full(path):
    """typed_messages' answer from a full in-memory parse: the reference an incremental read must equal."""
    state, streams = ti.fold_memory(str(path), guard._typed_init, guard._typed_step)
    return streams.lines("typed"), state["handbacks"]


def indexed(path):
    guard._TYPED_CACHE.clear()
    msgs, handbacks = guard.typed_messages(str(path))
    return [json.dumps([t, sorted(m), m.fresh, h, s, False]) for (t, m, h), s in zip(msgs, msgs.times)], handbacks


def incremental_case():
    lines = script(40)
    path = TMP / "inc" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    cut = 0
    for step in (3, 11, 1, 40, len(lines)):
        chunk = "".join(lines[cut:step])
        cut = step
        half = len(chunk) // 2
        with open(path, "a") as f:  # a partial last line first, finished on the next write
            f.write(chunk[:half])
        indexed(path)
        with open(path, "a") as f:
            f.write(chunk[half:])
        got, ref = indexed(path), full(path)
        check(got[0] == ref[0] and got[1] == ref[1], f"incremental: after {step} lines the index differs from a full parse")
    check(len(indexed(path)[0]) > 40, "incremental: typed messages missing")
    first = json.loads(indexed(path)[0][0])[0]
    check(first == "merge #100 when green", f"incremental: the first typed order is not kept ({first!r})")
    echoes = [json.loads(x)[0] for x in indexed(path)[0] if "why?" in x]
    check(echoes and all("report is long enough" not in e for e in echoes), "incremental: an echoed line was kept")


def rewrite_case():
    path = TMP / "rw" / "s2.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(script(10)))
    indexed(path)
    path.write_text("".join(script(4)))  # shorter: replaced
    check(indexed(path)[0] == full(path)[0], "rewrite: a shorter rewrite was read from the old offset")
    lines = script(10)
    lines[1] = lines[1].replace("x" * 500, "y" * 500)
    path.write_text("".join(lines) + "".join(script(3)))  # same start, changed middle, longer
    check(indexed(path)[0] == full(path)[0], "rewrite: a changed folded block was not detected")
    os.replace(TMP / "rw" / "s2.jsonl", TMP / "rw" / "old.jsonl")
    path.write_text("".join(script(6)))  # a new inode at the same path (Claude Code's set-aside)
    check(indexed(path)[0] == full(path)[0], "rewrite: a new file at the same path reused the old index")


def readers_case():
    path = TMP / "rd" / "s3.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(script(30)) + '{"partial": ')
    naive = path.read_text().splitlines()
    check(ti.tail_lines(str(path), 25) == naive[-25:], "readers: tail_lines differs from splitlines()[-n:]")
    want = ""
    for line in naive:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "assistant":
            want = e["message"]["content"][0]["text"]
    check(ti.last_assistant_text(str(path)) == want, "readers: last_assistant_text is not the newest reply")


def concurrent_case():
    path = TMP / "cc" / "s4.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(script(60)))
    code = (f"import importlib.util,sys,json;s=importlib.util.spec_from_file_location('g',{str(CODE / 'bin' / 'typed_messages.py')!r});"
            f"g=importlib.util.module_from_spec(s);s.loader.exec_module(g);m,h=g.typed_messages({str(path)!r});print(len(m),h)")
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) for _ in range(4)]
    outs = {p.communicate(timeout=60)[0].strip() for p in procs}
    ref = full(path)
    check(outs == {f"{len(ref[0])} {ref[1]}"}, f"concurrent: four readers disagreed: {outs} vs {len(ref[0])} {ref[1]}")


def bounded_prompt_case():
    """Cold 356 MiB transcript, concurrent index lock, short appends and incomplete boundary."""
    import fcntl
    import statistics
    path = TMP / "bounded" / "session.jsonl"
    path.parent.mkdir()
    last = b'{"type":"ready"}'
    with path.open("wb") as f:
        f.seek(356 * 1024 * 1024)
        f.write(b"\n" + last + b"\n")
    step = lambda state, item, streams: state + 1
    times = []
    for _ in range(100):
        start = time.monotonic()
        check(list(ti.reverse_lines(path, max_bytes=65536)) == [last], "bounded tail includes only complete records")
        try:
            ti.fold(path, "advice", 1, int, step, max_bytes=65536)
        except ti.Deferred:
            pass
        else:
            check(False, "cold advisory fold entered a full transcript")
        times.append(time.monotonic()-start)
    p99 = statistics.quantiles(times, n=100)[98]
    print(f"  356 MiB cold advisory tail and fold p99: {p99:.4f}s (100 trials)")
    check(p99 < 2.0, "cold advisory readers exceed prompt budget")
    check(not (ti.key_dir(path)/"advice.json").exists(), "incomplete cold fold was published")
    path.write_bytes(last + b"\n")
    check(ti.fold(path, "advice", 1, int, step, max_bytes=65536)[0] == 1, "bounded fold processes small files")
    with (ti.key_dir(path)/"advice.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            ti.fold(path, "advice", 1, int, step, max_bytes=65536)
        except ti.Deferred:
            pass
        else:
            check(False, "advisory tried to read a busy mutable index")
    check(ti.fold(path, "advice", 1, int, step)[0] == 1, "complete index remains usable after contention")


def lines_since_case():
    """What stands from a time on, newest first: a line without a time and one out of order stay, and older text in a row ends it."""
    path = TMP / "since" / "session.jsonl"
    path.parent.mkdir()
    row = lambda at, name: b'{"timestamp":"2026-12-%sZ","n":"%s"}' % (at.encode(), name.encode())  # noqa: E731
    rows = [row("29T10:00:00.000", "never reached")] + [row("30T10:00:00.000", "old")] * 9 + [
        row("31T10:00:00.000", "first"), row("30T10:00:00.000", "out of order"), b'{"n":"no time"}', b'{"timestamp":"?","n":"unread"}', row("31T10:00:01", "last")]
    path.write_bytes(b"\n".join(rows) + b"\n")
    since = 1798711200  # 31 Dec 2026 10:00 UTC
    names = lambda found: [json.loads(line)["n"] for line in found]  # noqa: E731
    check(names(ti.lines_since(path, since, 300)) == ["last", "unread", "no time", "first"], "the lines since then, newest first")
    check(names(ti.lines_since(path, since - 90000, 300))[-9:] == ["old"] * 9, "an earlier time reaches further back")


def checkpoint_case():
    """A killed advisory worker resumes its last committed input and stream boundaries."""
    from unittest.mock import patch
    path = TMP / "checkpoint" / "session.jsonl"
    path.parent.mkdir()
    rows = [json.dumps({"seq": i, "text": "v" * 100}) + "\n" for i in range(14)]
    path.write_text("".join(rows))
    def step(state, row, streams):
        streams.append("seq", str(row["seq"]) + "\n")
        return state + 1
    write = ti.atomic_file.write_text
    calls = 0
    def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted before cursor publication")
        return write(*args, **kwargs)
    with patch.object(ti.atomic_file, "write_text", side_effect=interrupted):
        try:
            ti.fold(path, "proof", 1, int, step, streams=("seq",), checkpoint_bytes=250)
        except RuntimeError as exc:
            check(str(exc) == "interrupted before cursor publication", "unexpected checkpoint error")
    cursor = json.loads((ti.key_dir(path)/"proof.json").read_text())["offset"]
    check(0 < cursor < path.stat().st_size, "unfinished background backfill retained a real cursor")
    state, out = ti.fold(path, "proof", 1, int, step, streams=("seq",), checkpoint_bytes=250)
    check(state == len(rows) and out.lines("seq") == list(map(str, range(len(rows)))),
          "recovery duplicated or lost a native record after an interrupted stream append")


def budget_case():
    """A caller killed by its own time budget continues where it stopped; it never restarts from byte 0."""
    path = TMP / "budget" / "session.jsonl"
    path.parent.mkdir()
    path.write_text("".join(json.dumps({"seq": i, "text": "v" * 100}) + "\n" for i in range(14)))
    offsets, state = [], None
    for _ in range(40):
        try:
            state = ti.fold(path, "budget", 1, int, lambda s, r, o: s + 1, checkpoint_bytes=250, budget_s=0)[0]
            break
        except ti.Deferred:
            offsets.append(json.loads((ti.key_dir(path) / "budget.json").read_text())["offset"])
    check(len(offsets) > 2 and offsets == sorted(set(offsets)), "each spent budget must leave the offset further on")
    check(state == 14, "the resumed fold reads every record exactly once")
    # A second hook holding the index for a moment must not cost the caller its check; one that never lets go defers.
    import threading
    held = open(ti.key_dir(path) / "budget.lock", "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        ti.fold(path, "budget", 1, int, lambda s, r, o: s + 1, budget_s=0.1)
        check(False, "a held index was read without its lock")
    except ti.Deferred:
        pass
    threading.Timer(0.2, held.close).start()
    check(ti.fold(path, "budget", 1, int, lambda s, r, o: s + 1, budget_s=5)[0] == 14, "a briefly busy index skipped the caller's check")


def big_case():
    """Every hook reader of a large orchestrator transcript answers within 1 s once the index exists."""
    path = TMP / "big" / "s5.jsonl"
    path.parent.mkdir(parents=True)
    unit = "".join(script(200))
    blob = json.dumps(row("tool", "z" * 60_000, 1)) + "\n"
    with open(path, "w") as f:
        size = 0
        while size < 150 * 1024 * 1024:
            f.write(unit + blob * 40)
            size += len(unit) + len(blob) * 40
    sm = load("_sm_t", BIN / "skill_match.py")
    ob = load("_ob_t", BIN / "obligations.py")
    br = load("_br_t", CODE / "bin" / "reference_links.py")
    dl = load("_dl_t", BIN / "decision_ledger.py")
    guard._TYPED_CACHE.clear()
    guard.typed_messages(str(path))  # the first read builds the index (once per session, then incremental)
    sm.check(str(path))  # builds the connector receipt index, the other fold a Stop reads
    readers = {
        "typed_messages typed_messages": lambda: (guard._TYPED_CACHE.clear(), guard.typed_messages(str(path))),
        "transcript_index last_assistant_text": lambda: ti.last_assistant_text(str(path)),
        "decision_ledger said corpus": lambda: (guard._TYPED_CACHE.clear(), dl._typed().said_corpus(str(path))),
        "decision_ledger last_assistant_text": lambda: dl.last_assistant_text(str(path)),
        "obligations turn_window": lambda: ob.turn_window(str(path)),
        "reference_links last_message": lambda: br.last_message({"transcript_path": str(path)}),
        "skill_match check": lambda: sm.check(str(path)),
    }
    limit = 2.0 if os.environ.get("GITHUB_ACTIONS") else 1.0  # GitHub's shared runners took 1.7 s for a 1 s reader; a re-read of the whole file takes longer still
    for name, fn in readers.items():
        start = time.monotonic()
        fn()
        took = time.monotonic() - start
        print(f"  {name}: {took:.3f}s")
        check(took < limit, f"big: {name} took {took:.2f}s on 150 MB (target under 1 s, {limit:.2f} s on this machine)")
    path.unlink()


def main():
    checkpoint_case()
    budget_case()
    bounded_prompt_case()
    lines_since_case()
    incremental_case()
    rewrite_case()
    readers_case()
    concurrent_case()
    if "--quick" not in sys.argv:
        big_case()
    print("FAILED" if FAILURES else "OK", f"{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
