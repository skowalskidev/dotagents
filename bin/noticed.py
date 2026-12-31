#!/usr/bin/env python3
"""noticed.py: what Simon himself would have noticed in the last day, in six numbers he complained about.

  noticed.py [--days N] [--record]    print each result with its count, its limit and whether it holds
                                      (--record: also one row per result in orchestrator-log.jsonl, t=noticed,
                                      and which replies and orders they were, without words, in noticed-replies.jsonl beside it)
  noticed.py line                     the misses of the last recorded day in one line; nothing when all hold

A check that a script ran says nothing about its outcome (24 Dec 2026: about three of four real-use checks counted only
that). Each number here is read from what reached him, through the parser that already owns it: reply length
(reply_shape.py), links (bin/reference_links.py), asks he typed again (kpi.py), merges he ordered
and merge orders that got no row (decision_ledger.py, over the chats ask_audit.py lists) and the machine a worker started
on (the placement rows). Only counts are stored, never his words.

mainstream: Google SRE workbook, https://sre.google/workbook/implementing-slos/ (measure what the user sees as good events
over all events); Python stdlib. No package reads these local chats.
"""
import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DAY = 86400
KEEP_DAYS = 14
ORDER_LATE_S = 2 * 3600  # a merge he ordered and still waits for; the slowest of 26 took 3 h 21 min
ORDER_SETTLE_S = 600  # a message this fresh may still wait for its hook's worker to write the row
# result -> (its name for a reader, the share or count that may miss it)
LIMITS = {"long-answers": ("answers to him", 0), "missing-links": ("replies with an item that has no link", 0.02),
          "asked-again": ("asks he had to type again", 0.02), "late-merges": ("merges he ordered, repeated or open over 2 h", 0),
          "lost-orders": ("merge orders he typed that left no row", 0),
          "open-records": ("open asks, follow-ups and promises without an owner, without a deadline or past it, or closed without proof", 0),
          "wrong-machine": ("workers started where the work ends clearly later than on another machine with room, or on one that does not fit", 0),
          "calm-beside-work": ("minutes a calm machine stood beside work that only waited for room", 0.007),
          "owner-bypassed": ("orders between agents that went past the owner of that decision", 0),
          "misjudged-runs": ("heavy steps that took over twice what the load balancer expected", 0.25)}
# A miss here is a fault of the load balancer: it opens one item for the config lead by itself (Simon, 24 Dec 2026).
BALANCER = ("wrong-machine", "calm-beside-work", "misjudged-runs")
ANSWER_MEDIAN = 60  # words; the target for a direct answer (references/tldr-report-formats.md § Reply shape)
SHOWN_S = 600  # the first lines of a reply can be on his screen this long before it is saved
LATER, FEW = 1.25, 8  # an estimate a quarter later is clear; under eight judged runs say nothing


def guard():
    spec = importlib.util.spec_from_file_location("bare_reference_guard", HERE.parent / "bin/reference_links.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def epoch(at):
    import ask_audit
    try:
        return ask_audit.epoch(at) or 0
    except (ValueError, TypeError):
        return 0


def shown_links(since=0):
    """{chat: [(time, {items})]}: the links added while a reply was shown (hooks/link-display.py). The saved text of a reply
    never holds them. No file or a broken row counts as nothing shown, so the item stays counted as bare."""
    import orchestrator_log
    found = {}
    try:
        lines = Path(orchestrator_log.log_path()).with_name("links-shown.jsonl").read_text().splitlines()
    except OSError:
        return found
    for line in lines:
        try:
            row = json.loads(line)
            if row["at"] >= since:
                found.setdefault(row["chat"], []).append((row["at"], set(row["linked"])))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def still_bare(refs, chat, at, shown):
    """The items of a reply that had no link on his screen either. A reply is saved when its last line is out, so its
    batches were shown up to SHOWN_S before that."""
    seen = set().union(*(items for when, items in shown.get(chat, ()) if at - SHOWN_S <= when <= at + 60)) if shown else set()
    return sorted(set(refs) - seen)


def trim_shown(now):
    """Drop the rows older than the list of replies is kept."""
    import atomic_file
    import orchestrator_log
    path = Path(orchestrator_log.log_path()).with_name("links-shown.jsonl")
    rows = [dict(at=when, chat=chat, linked=sorted(items)) for chat, all_ in shown_links(now - KEEP_DAYS * DAY).items() for when, items in all_]
    if path.is_file() and len(rows) < len(path.read_text().splitlines()):
        atomic_file.write_text(path, "".join(json.dumps(row) + "\n" for row in sorted(rows, key=lambda r: r["at"])), mode=0o600)


def replies(days, now, kept=None):
    """(with a missing link, all): the replies to prompts he typed. `kept` collects which ones, without any words."""
    import reply_shape
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - days * DAY))
    rows = [row for found in reply_shape.replay(days, since).values() for row in found]
    refs, shown = guard().bare_references, shown_links(now - days * DAY - SHOWN_S)
    found = [dict(at=at, chat=chat, unlinked=still_bare(refs(reply), chat, epoch(at), shown)) for at, reply, _, chat in rows]
    if kept is not None:
        kept += sorted((row for row in found if row["unlinked"]), key=lambda row: row["at"])
    return sum(bool(row["unlinked"]) for row in found), len(found)


def save_list(kept, now):
    """Which replies they were: time, chat, which items had no link. Private to this machine and never his words."""
    path = list_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    old = [line for line in path.read_text().splitlines() if json.loads(line)["read"] > now - KEEP_DAYS * DAY]
    path.write_text("\n".join(old + [json.dumps(dict(row, read=now)) for row in kept]) + "\n")
    trim_shown(now)


def list_path():
    import orchestrator_log
    return Path(orchestrator_log.log_path()).with_name("noticed-replies.jsonl")


def asked_again(days, now):
    import kpi
    current = kpi.trend(days, now)["current"]
    count = current.get("requests", 0)
    return round((current.get("coverage") or {}).get("reAskRate", 0) * count), count


def order_roots():
    import decision_ledger
    import obligations
    roots = {decision_ledger.root_of(Path(p).resolve().parent.parent) for p in obligations.registered()}
    if not roots:
        raise LookupError("no repository with orders is registered")
    return sorted(roots)


def own_words(said):
    """said rows with `own`: the words he typed himself in that message, as the shared reader keeps them (no pasted block,
    no reply pasted back, no agent's send)."""
    import ask_audit
    import decision_ledger
    import typed_messages
    chats = {}
    for m in said:
        if not decision_ledger.order_numbers(m["text"]):
            continue  # no order even with the pasted words, so the chat is not opened
        if m["sid"] not in chats:
            chats[m["sid"]] = {}
            for path in ask_audit.PROJECTS.glob(f"*/{m['sid']}.jsonl"):
                typed = typed_messages.typed_messages(str(path))[0]
                chats[m["sid"]].update({ask_audit.epoch(at): text for (text, *_), at in zip(typed, typed.times)})
        yield dict(m, own=chats[m["sid"]].get(m["t"], ""))


def lost_orders(days, now, kept=None):
    """Messages he typed that order a PR merged and left no row: (PRs lost, messages that order one). Read from the chats
    themselves, so an order no hook saw is counted too; no model is asked."""
    import ask_audit
    import decision_ledger
    roots = order_roots()
    said = {}
    for root in roots:  # the config chats are read with every project
        said.update({(m["t"], m["text"]): m for m in ask_audit.read_chats(root, now - days * DAY, now - ORDER_SETTLE_S)[0]})
    missed, total = decision_ledger.missing_orders([decision_ledger.replay(root) for root in roots], list(own_words(said.values())))
    if kept is not None:
        kept += [dict(at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), chat=chat, lost=numbers) for at, chat, numbers in missed]
    return sum(len(numbers) for *_, numbers in missed), total


def late_merges(days, now):
    """Orders he typed twice, and orders that name a PR and still wait: (missed, all orders of the window)."""
    import decision_ledger
    states = [decision_ledger.replay(root) for root in order_roots()]
    done = decision_ledger.order_metrics(states, now - days * DAY)
    waiting = 0
    for row in (d for state in states for d in state.values()):
        typed = decision_ledger._instant(str(row.get("ts") or ""))
        if (row.get("action") == "merge" and row.get("kind") != "standing" and row.get("pr") and typed
                and row["status"] in ("pending", "queued") and not decision_ledger.for_work(row)):
            waiting += typed.timestamp() < now - ORDER_LATE_S
    return done["repeated"] + waiting, done["merged"] + done["repeated"] + waiting


def wrong_machine(days, now, path):
    """Workers started where the estimate said clearly later than on another machine with room (bin/finish_time.py), or on
    a machine that does not fit their work."""
    missed = total = 0
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"placement"' not in line or '"started"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("t") != "placement" or row.get("phase") != "started" or (row.get("epoch") or 0) < now - days * DAY:
                continue
            total += 1
            soonest = row.get("soonest_s")
            missed += row.get("platform_receipt_matches") is False or bool(
                soonest and (row.get("finish_s") or 0) > LATER * soonest)
    return missed, total


class NotMeasured(Exception):
    """No reading at all: neither good nor bad."""


def machine_reads(days, now):
    import orchestrator_log
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * DAY))
    return [row for row in orchestrator_log._rows(orchestrator_log.log_path(), cutoff, kinds=("cap",)) if row.get("t") == "cap"]


def calm_beside_work(days, now):
    import orchestrator_log
    got = orchestrator_log.lb_metrics(machine_reads(days, now))
    if not got["capPairs"]:
        raise NotMeasured  # nobody reads the machines while the queue is paused: two nights said "0 of 1440, holds" (27 and 28 Dec 2026)
    return round(got["idleWhileParkedMin"]), round(days * DAY / 60)


def misjudged_runs(days, now):
    """The last reading of each machine carries its own count of the last day (finish_time.summary)."""
    last = {row["machine"]: row["slow"] for row in machine_reads(days, now) if row.get("slow")}
    missed, total = (sum(pair[i] for pair in last.values()) for i in (0, 1))
    return (missed, total) if total >= FEW else (0, total)


def long_answers(days, now):
    """(0, all, their median) of the closing messages that answered him, dictated prompts included. No length is wrong by itself.
    Beside them, never judged: the replies and words he finds from turns he did not start, in the chats he types in."""
    import reply_shape
    rows = reply_shape.recent_closings(days, now, his_chats=True)[1]
    words = sorted(w for _, kind, w, _ in rows if kind == "answer")
    unasked = [w for _, kind, w, _ in rows if kind in ("agent or job", "other") and w]
    back = [sum(b for _, kind, w, b in rows if w and (kind == "answer") == his) for his in (True, False)]
    return 0, len(words), {"median": words[len(words) // 2] if words else 0, "unasked": len(unasked), "unasked_words": sum(unasked),
                           "taken_back": back}


def open_records(days, now):
    """What the obligation stores hold against the goals of 0 (bin/obligations.py record_counts), over every project."""
    import obligations
    counts = [obligations.record_counts(root, days, now) for root in obligations.store_roots()]
    total = sum(c.pop("records") for c in counts)
    dated = sum(c.pop('dated', 0) for c in counts)  # visible beside misses, never added to their numerator
    parts = {k: sum(c[k] for c in counts) for k in (counts[0] if counts else ())}
    return sum(parts.values()), total, {"parts": parts, "dated": dated}


def measure(days=1, now=None, kept=None):
    """[row per result]; a source that cannot be read is said so and never counts as good."""
    import decision_owner
    import orchestrator_log
    now, out = now or time.time(), []

    def add(result, read):
        name, limit = LIMITS[result]
        try:
            missed, total, *more = read()
        except Exception as why:  # noqa: BLE001 - one unreadable source never hides the other results
            out.append(dict(result=result, name=name, limit=limit, unread=type(why).__name__, holds=False))
            return
        value = missed if not limit else round(missed / total, 3) if total else 0
        row = dict(result=result, name=name, missed=missed, total=total, value=value, limit=limit, holds=value <= limit)
        for extra in more:
            row.update(extra, holds=row["holds"] and extra.get("median", 0) <= ANSWER_MEDIAN)
        out.append(row)
    add("long-answers", lambda: long_answers(days, now))
    add("missing-links", lambda: replies(days, now, kept))
    add("asked-again", lambda: asked_again(days, now))
    add("late-merges", lambda: late_merges(days, now))
    add("lost-orders", lambda: lost_orders(days, now, kept))
    add("open-records", lambda: open_records(days, now))
    add("wrong-machine", lambda: wrong_machine(days, now, orchestrator_log.log_path()))
    add("calm-beside-work", lambda: calm_beside_work(days, now))
    add("misjudged-runs", lambda: misjudged_runs(days, now))
    add("owner-bypassed", lambda: decision_owner.day(days, now))
    return out


def balancer_faults(rows, root=None, now=None):
    """One open item for the config lead per result of the load balancer that missed. An open one is not opened twice, and
    a day that holds closes it."""
    import agent_roles
    import machine_allocator
    import obligations
    root, now = str(root or machine_allocator.agents_home()), now or time.time()
    items, opened = obligations.store_state(root)[0], []
    for row in rows:
        ident = "balancer-" + row["result"]
        if row["result"] not in BALANCER or row.get("unread"):
            continue
        live = items.get(ident, {}).get("state") == "open"
        if row["holds"]:
            if live:
                obligations.store_add(root, dict(t="close", id=ident, ts=now, evidence="its last day holds: " + text(row)))
            continue
        if live:
            continue
        obligations.store_add(root, dict(
            t="open", id=ident, ts=now, source="real-use", owner="sub-orchestrator", scope="config",
            reply_to=agent_roles.reply_route(root), item="The load balancer missed on its last day: " + text(row),
            next="find the cause in the placement and cap rows, correct the rule, then close with a clean day", evidence=""))
        opened.append(ident)
    return opened


def record(rows, now=None):
    import orchestrator_log
    now = now or time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    kept = [dict({k: v for k, v in row.items() if k != "name"}, t="noticed", at=stamp, epoch=now) for row in rows]
    orchestrator_log._append(kept, orchestrator_log.log_path())
    return kept


def text(row):
    if row.get("unread"):
        return f"{LIMITS[row['result']][0]}: not readable ({row['unread']})"
    if "median" in row:
        unasked = f"; turns he did not start: {row['unasked']} replies, {row['unasked_words']} words" if "unasked" in row else ""
        unasked += "; {} and {} take an earlier answer back".format(*row["taken_back"]) if "taken_back" in row else ""
        return f"{LIMITS[row['result']][0]}: {row['total']}, median {row['median']} words{unasked}"
    parts = "".join(f", {n} {k}" for k, n in row.get("parts", {}).items() if n and k != 'dropped')
    if row['result'] == 'open-records':
        parts += f", {row.get('parts', {}).get('dropped', 'unread')} dropped, {row.get('dated', 'unread')} dated"
    return f"{LIMITS[row['result']][0]}: {row['missed']} of {row['total']}{parts}"


def last_day(now):
    """{result: the row of its last measured day up to now}. A day nobody could measure (the queue was paused) is no day."""
    import orchestrator_log
    last = {}
    with open(orchestrator_log.log_path(), encoding="utf-8", errors="replace") as lines:
        for raw in lines:
            if '"t": "noticed"' in raw:
                row = json.loads(raw)
                if row["epoch"] <= now and row.get("unread") != "NotMeasured":
                    last[row["result"]] = row
    return last


def breaches(now=None):
    """[(result, when, what)] for each result that missed on its last measured day, or that nobody measured for 2 days: a
    rule he set about it is broken, or unproven (bin/ask_audit.py)."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        last = {}
    out = []
    for result, (name, _) in LIMITS.items():
        row = last.get(result)
        if not row or now - row["epoch"] > 2 * DAY:
            out.append((result, now, f"{name}: not measured in the last 2 days"))
        elif not row["holds"]:
            out.append((result, row["epoch"], text(row) + " on the last measured day"))
    return out


def holding(now=None):
    """[(result, when, what)] for each result that stayed within its limit on its last measured day, at most 2 days ago."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        return []
    return [(result, row["epoch"], text(row) + " on the last measured day") for result in LIMITS
            if (row := last.get(result)) and row["holds"] and now - row["epoch"] <= 2 * DAY]


def line(now=None):
    """The misses of the last recorded day, for the day's line under the status table."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        return ""
    if last and now - max(row["epoch"] for row in last.values()) > 2 * DAY:
        return "What he would notice: not measured for 2 days."
    misses = [text(row) for row in last.values() if not row["holds"]]
    return "What he would notice, last day: " + "; ".join(misses) + "." if misses else ""


def main(argv=None):
    p = argparse.ArgumentParser(description="What Simon himself would have noticed in the last day.")
    p.add_argument("mode", nargs="?", choices=("show", "line"), default="show")
    p.add_argument("--days", type=float, default=1)
    p.add_argument("--record", action="store_true")
    a = p.parse_args(argv)
    if a.mode == "line":
        print(line())
        return 0
    kept = []
    rows = measure(a.days, kept=kept)
    if a.record:
        record(rows)
        save_list(kept, time.time())
        for ident in balancer_faults(rows):
            print("opened for the config lead: " + ident)
    for row in rows:
        print(("ok    " if row["holds"] else "MISS  ") + text(row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
