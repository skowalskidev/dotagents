#!/usr/bin/env python3
"""What became of refused work, read from a chat's own transcript and never from what the agent says of itself.

WHY (Simon, 26 Dec 2026: "it gets dropped silently. That should never, ever happen"): 1,140 refusals in a week on one machine, and
nobody could say how each one ended. A dead letter queue keeps such work visible until somebody closes it
(https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html).

  blocked_work.py report [--days 1]    refused, done later, still open, done by another tool, oldest open: numbers and chat ids only
  blocked_work.py show <transcript>    the calls of one chat and its helpers that were refused and did not run later, from its first one

A refused call is done when the same call ran later. The same file written by another tool after a refusal is `another way`: that needs
a second look, as a refusal may not be got round. The next prompt may name each still-missing refused step once. Stop is silent for every role. An error here never holds a turn. Test: bin/blocked_work.test.py.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
TAIL = 8 * 1024 * 1024  # as much of a transcript as one look reads
ENDS = {"done": "the same result by an allowed way", "not needed": "why", "right": "the refusal was right", "repaired": "its cause"}
WRITERS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def target(tool, args):
    """What a call was about: the file it writes, else the call itself."""
    if tool in WRITERS:
        return "file:" + str(args.get("file_path") or args.get("notebook_path") or "")
    if tool == "Bash":
        command = str(args.get("command") or "")
        into = re.findall(r"(?<![0-9&])>>?\s*([^\s;|&<>()'\"]+)", command)
        files = [w for w in into if w != "/dev/null"]
        return "file:" + os.path.expanduser(files[-1]) if files else "call:" + " ".join(command.split())
    return "call:" + tool + json.dumps(args, sort_keys=True)


def lines(path, since=None):
    """The records of calls and their answers: the last TAIL bytes, or all from TAIL bytes before the byte `since`."""
    with open(path, "rb") as source:
        start = max(0, (source.seek(0, 2) if since is None else since) - TAIL)
        source.seek(start)
        if start:
            source.readline()
        for line in source:
            if b'"tool_' not in line:
                continue
            try:
                yield json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue


def calls(path, since=None):
    """[{tool, target, refused, ok, at, command, answer}] in order. `answer` is the id of the record that answered the call."""
    import config_events
    waiting, out = {}, []
    for row in lines(path, since):
        content = (row.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else ():
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                args = b.get("input") if isinstance(b.get("input"), dict) else {}
                waiting[b.get("id")] = dict(tool=b.get("name") or "", target=target(b.get("name") or "", args), at=row.get("timestamp") or "",
                                            command=str(args.get("command") or ""), background=bool(args.get("run_in_background")))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in waiting:
                text, bad = config_events._text(b) or "", bool(b.get("is_error"))
                refused = bad and not config_events.paused(text) and (config_events.deny_reason(text) is not None or config_events.denial_of(text) is not None)
                out.append(dict(waiting.pop(b["tool_use_id"]), refused=refused, ok=not bad, answer=row.get("uuid")))
    return out


def ends(some):
    """(open, done, another way): refused calls, each counted once however often it was tried."""
    left, done, other = {}, 0, []
    for call in some:
        key = call["target"]
        if call["refused"]:
            left.setdefault(key, call)
        elif call["ok"] and key in left:
            first = left.pop(key)
            if first["tool"] == call["tool"]:
                done += 1
            else:
                other.append(first)
    return list(left.values()), done, other


def roots():
    return {Path(os.environ.get("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude/projects"), *Path.home().glob(".claude*/projects")}


def still_open(name, since):
    """The answer ids of one transcript's refused calls that did not run later, by its path under a projects folder; `since` is
    where the first one asked about stands in it. None when the transcript cannot be read, which settles nothing."""
    for root in roots():
        try:
            left, _, other = ends(calls(root / name, since))
        except OSError:
            continue
        return {call["answer"] for call in left + other}
    return None




def describe(call):
    """The same safe locator in a prompt and show: time, tool and short target, never a command."""
    import config_events
    tool, value = call['tool'], call['target']
    if value.startswith('file:'):
        short = value
    else:
        short = 'call'
        prefix = 'call:'+tool
        if value.startswith(prefix+'{'):
            from urllib.parse import urlsplit
            args = json.loads(value[len(prefix):])
            host = urlsplit(str(args.get('url') or '')).hostname
            if host:
                short = 'host:'+host
    return ' '.join(str(call['at']).split())+' '+tool+' '+config_events.scrub(' '.join(short.split()), limit=110)


def prompt_note(payload):
    """One line per still-missing refused step, once, on its owner's next prompt; never at Stop."""
    path = payload.get('transcript_path')
    if payload.get('hook_event_name') != 'UserPromptSubmit' or not path or not Path(path).is_file():
        return ''
    left, _, _ = ends(calls(path))
    import obligations
    items = [(hashlib.sha256(row['target'].encode()).hexdigest()[:16],
              'Refused '+describe(row)+' still missing; read it with blocked_work.py show <transcript>.') for row in left]
    return obligations.quiet_context(obligations._root(payload.get('cwd')), str(payload.get('session_id') or ''), 'refused-work', items)


def wrong_end(ident, evidence):
    """Why this is no end for a row of refused work, or ''. "Done smaller" is none: the row goes on."""
    if not ident.startswith("refused-") or re.match(r"(?:%s)\b\s*[:,(]" % "|".join(ENDS), evidence.strip(), re.I):
        return ""
    return f"{ident} is refused work: start the evidence with " + ", ".join(f"`{k}:` ({v})" for k, v in ENDS.items())


def report(days=1, now=None):
    now, total, oldest = time.time() if now is None else now, dict(refused=0, done=0, open=0, another_way=0), 0
    chats = []
    for root in roots():
        for path in root.rglob("*.jsonl"):  # with the helpers of each chat
            try:
                if path.stat().st_mtime < now - days * 86400:
                    continue
                some = [c for c in calls(path) if c["at"] and now - days * 86400 <= _at(c["at"]) <= now]
            except (OSError, ValueError):
                continue
            left, done, other = ends(some)
            total = dict(refused=total["refused"] + len(left) + done + len(other), done=total["done"] + done, open=total["open"] + len(left),
                         another_way=total["another_way"] + len(other))
            if left or other:
                chats.append((path.stem[:8], len(left), len(other)))
                oldest = max([oldest, *(now - _at(c["at"]) for c in left)])
    return dict(total, oldest_h=round(oldest / 3600, 1), chats=sorted(chats, key=lambda c: -c[1] - c[2])[:10])


def line():
    """The two numbers of the day for the nightly line, and a signal its result is read from."""
    import orchestrator_log
    try:
        got = report()
    except Exception as why:  # noqa: BLE001
        return f"refused work UNREAD: {type(why).__name__}"
    orchestrator_log.signal("blocked-work", refused=got["refused"], open=got["open"], another_way=got["another_way"], oldest_h=got["oldest_h"])
    return f"refused work: {got['refused']} calls, {got['open']} open, oldest {got['oldest_h']} h, {got['another_way']} by another tool"


def _at(stamp):
    import datetime
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("report").add_argument("--days", type=float, default=1)
    sub.add_parser("show").add_argument("transcript")
    args = parser.parse_args(argv)
    if args.command == "report":
        got = report(args.days)
        print(f"refused {got['refused']}: {got['done']} done later, {got['open']} open (oldest {got['oldest_h']} h), {got['another_way']} done by another tool")
        for chat, left, other in got["chats"]:
            print(f"  {chat}: {left} open, {other} by another tool")
        return 0
    main_file = Path(args.transcript)
    for file in [main_file, *sorted(main_file.with_suffix("").rglob("*.jsonl"))]:
        left, done, other = ends(calls(file, 0))  # whole: the hourly check counts past the last TAIL bytes
        for word, some in (("open", left), ("another way", other)):
            for call in some:
                print(f"{word}: {describe(call)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
