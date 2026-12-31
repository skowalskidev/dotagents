"""What the programs of a machine ask the config databases for again and again (new messages, the item lists, the one list), asked by one of them for
all, in connections that stay open. The others read the copies it leaves, each only as long as its copy is new: with this line hung, cut or gone,
each program asks for itself again. 31 Dec 2026: nine tenths of the traffic was the opening of 900 connections an hour, one for each question.

A program that lives on anyway calls keep_asking() in a thread. The first one holds the lock; when it ends, the next one goes on."""
import fcntl
import sys
import time

import config_db as db

ASK_S, AWAY_S = 15, 60  # under the 20 s that a reader takes a copy for new


def questions():
    """[(profile, one of its questions)]"""
    import item_sync
    import priorities
    import record_sync
    return ([(record_sync.known(root)[0], lambda root=root: record_sync.look_ahead(root)) for root in record_sync.shared()]
            + [(profile, lambda profile=profile: item_sync.look_ahead(profile)) for profile in item_sync.on_for()]
            + [(profile, lambda profile=profile: priorities.look(profile)) for profile in db.services().sections()])


def said(ask):
    """"" when that question had its answer, else why not."""
    try:
        return ask() or ""
    except Exception as why:  # noqa: BLE001 - the other questions go on, and who needs this answer asks for itself
        return f"{type(why).__name__}: {str(why)[:200]}"


def turn(away, now):
    """Each question once. A line that hung or was cut is no database that is away, so what failed is asked again at once, in a new one: else its
    readers would wait for a program that cannot ask. `away` {profile: when to try again} leaves the other database its pace."""
    for profile, ask in questions():
        if now < away.get(profile, 0):
            continue
        why = said(ask) and said(ask)
        if why:
            if profile not in away:
                print(f"config_db_line: {profile}: {why}", file=sys.stderr, flush=True)
            away[profile] = now + AWAY_S
        elif away.pop(profile, None):
            print(f"config_db_line: {profile} answers again", file=sys.stderr, flush=True)


def keep_asking(alive, sleep=time.sleep):
    if db.of_a_test():
        return
    away = {}
    with open(db.private(db.waiting_room("_all"), "line") / "lock", "a") as lock:
        while alive():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:  # another program asks for all
                sleep(ASK_S)
                continue
            with db.one_line():
                while alive():
                    try:
                        turn(away, time.time())
                    except Exception as why:  # noqa: BLE001 - a shared folder that is gone, a file that is written just now: the next turn reads them anew
                        print(f"config_db_line: {type(why).__name__}: {str(why)[:200]}", file=sys.stderr, flush=True)
                    sleep(ASK_S)
