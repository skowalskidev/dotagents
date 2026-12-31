#!/usr/bin/env python3
"""Keep the config's state files bounded: compact closed records into a dated archive, keep only open ones live.

WHY: on 8 Dec 2026 one project's .context/intent-ledger.md had reached 3.3 MB and 45,552 lines, decisions.jsonl
re-announced every standing merge order on every prompt, the living plan carried 9 done sections, and
generated Xcode build folders under .context held 60+ GB. Every hook that re-reads those files paid for it on
every turn (the intent-ledger submit hook took 6.4 s at p50).

PRACTICE (primary sources, references/session-performance.md § State retention):
  - logrotate rotates past a size or age and keeps N compressed rotations in an old-file directory;
    journald caps total size (SystemMaxUse) and age (MaxRetentionSec).
  - Kafka log compaction keeps at least the last value per key; an event store keeps a snapshot and replays
    only the events after it (Azure Architecture Center, Event Sourcing).
  - Anthropic's context-engineering guidance: compaction, structured notes outside the context window, and
    clearing tool results once they are no longer needed.
So: the live file is the snapshot of OPEN state; closed records move to a gzip archive (soft archive, nothing
unique is deleted); generated caches and finished sessions' scratch are deleted, because they are rebuildable.

WHAT `compact` DOES for one repo root (each step skips a file another writer holds the lock on):
  1. intent ledger: asks made before their session's learning record, and peer, reconcile, pivot, plan,
     sources and learning notes, move to the archive after 3 days (1 day while the file is over CAP_BYTES);
     receipts and gates after 14 days. Never archived: an unlearned session's ask, any ask after the newest
     learning note, every design note, the newest entry of each kind, the newest receipt per (skill, branch)
     and gate per branch, and the oldest reconcile listing each clause still open. Coverage verdicts are copied
     out first (bin/session_learning.py record-ledger); if that fails nothing is archived. Fallback ledgers
     (intent-ledger.<sid>.md) are left alone: they retain pending input until folded back.
  2. decisions.jsonl, under the flock decision_ledger.append takes: keeps every decision still pending or
     queued, each whose end no line says, every finish-line decision, holds and cancels of the last 30 days, and everything from the last
     24 h; replay() of the kept file must equal the old one for every kept id or nothing is written.
  3. plans: in a live plan, done sections with no files attached move to the archive (revision-checked
     update); a plan whose every section is done and that is untouched for 3 days moves whole, under
     the plan's flock. A page that was once built from a plan is deleted: its plan holds everything it showed.
  4. generated caches under .context (Xcode derived data, node_modules, .next): deleted when nothing under
     them changed for 24 h and no process cwd sits in their top folder under .context; never inside a worktree.
  5. obligations.jsonl, under the flock obligations.store_add takes: rows older than 14 days whose item is closed
     or superseded move to the archive; store_state() of the kept file must equal the old one or nothing is written.
  An ask entry that holds no word Simon typed (a worker relay `<hc ...>`, a task notification, a pasted block:
  bin/typed_messages.py own_text() is empty) is a note, not an ask: it moves after 3 days once a later reconcile
  exists, even in a session that has no learning record yet (a multi-day orchestrator). His typed asks stay.
Machine-wide (`compact --machine`, one sweep at a time under a machine flock): expired haiku-judge cache files
(past their own TTL), logs over LOG_CAP rotated to gzip (4 kept), remote-evidence copies packed after 8 days, they, saved undelivered reports and the copies of his messages behind a closed row gone after 30,
the orphan-sweep hook's left-over temp files after a day, the journal rows of state/orchestrator-log.jsonl older than
EVENT_LOG_WINDOW_D (cut_event_log: to the archive, once a day, and the byte positions the observation records hold in the
log move with the rows), and the proof texts state/auditor/shown.jsonl keeps of each verdict on an open ask (cut_shown:
only the newest verdict on an ask keeps them),
Claude Code scratch dirs of sessions idle SCRATCH_IDLE_D days with no process inside, and transcript indexes
(bin/transcript_index.py): a session idle a day has its typed-message stream copied to
state/ledger-archive/typed/<project>/<session>.typed.jsonl.gz (Simon's words outlive Claude Code's transcript sweep);
idle SCRATCH_IDLE_D days, its rebuildable index files (fold state, assistant-text corpus) are deleted, the typed
stream kept, and the PR question index (pr-turns*) kept while its transcript exists.
Also machine-wide: Node's compile cache capped by age (7 days) and size (512 MiB), and temp entries our own tools
and tests create (Python's default tmp* name or a prefix read from the test sources) idle 2 days with no process
inside. For the reaper: prune_evidence (PR evidence media of one worktree), archive_context (a removed
worktree's .context text) and below_floor (the 15% free-space floor, one threshold with bin/machine_health.py).
Archives are never deleted (soft archive); measure reports their size.
Wired: bin/session-reaper.py sweep calls compact() on every repo sweep (SessionStart, SessionEnd, a PR merge or
close, hourly at most), on every machine, the remote ones through its merge trigger. No cron, no daemon.
CLI: measure [--root DIR] | compact [--root DIR] [--machine] [--dry-run]
"""
from __future__ import annotations

import bisect
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
AGENTS_CODE = BIN.parent
sys.path.insert(0, str(BIN))
import atomic_file  # noqa: E402

HOME = Path(os.path.expanduser("~"))
AGENTS = Path(os.environ.get("AGENT_HOME") or HOME / ".agents")
ARCHIVE = Path(os.environ.get("AGENT_STATE_ARCHIVE") or AGENTS / "state" / "ledger-archive")
LOG = AGENTS / "logs" / "state-retention.jsonl"
DAY = 86400
CAP_BYTES = 1024 * 1024          # SLO: active intent ledger at most 1 MiB once only protected entries remain
PLAN_CAP_BYTES = 64 * 1024       # SLO: active plan at most 64 KiB
DECISIONS_CAP_BYTES = 32 * 1024  # SLO: decisions.jsonl at most 32 KiB
LOG_CAP = 4 * 1024 * 1024
SCRATCH_IDLE_D = 7               # a live session idle over a weekend keeps its background-task output
LOG_KEEP = 4
WINDOW_D = {"ask": 3, "receipt": 14, "gate": 14}
DEFAULT_WINDOW_D = 3
TIGHT_WINDOW_D = 1
HEAD = re.compile(r"^## (\d{4}-\d\d-\d\dT[0-9:]+Z) · (.+)$")
SID = re.compile(r"session ([0-9a-f-]{8,}|unknown)")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
GENERATED = {"node_modules", ".next", "DerivedData", "derived-data", "shared-derived-data", "native-build-cache"}


def now() -> float:
    return float(os.environ.get("AGENT_RETENTION_NOW") or time.time())


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def slug(root: Path) -> str:
    real = os.path.realpath(root)
    return f"{Path(real).name}-{hashlib.sha1(real.encode()).hexdigest()[:10]}"


def archive_dir(root: Path) -> Path:
    d = ARCHIVE / slug(root)
    d.mkdir(parents=True, exist_ok=True)
    return d


def archive_append(root: Path, name: str, text: str) -> Path:
    """Append to a monthly gzip archive (a multi-member gzip, read with zcat); returns its path."""
    path = archive_dir(root) / f"{name}-{dt.datetime.fromtimestamp(now()).strftime('%Y-%m')}.gz"
    with gzip.open(path, "ab") as f:
        f.write(text.encode())
    os.chmod(path, 0o600)
    return path


def _stamp(ts: str) -> float:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return now()


# ------------------------------------------------------------------ intent ledger
def ledger_entries(text: str) -> tuple:
    """(preamble, [entry]) with entry = {ts, kind, sid, text}; headings count only outside fences."""
    pre, entries, fence, cur = [], [], "", None
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\n")
        if fence:
            if bare.strip().startswith(fence[0]) and set(bare.strip()) <= {fence[0]} and len(bare.strip()) >= len(fence):
                fence = ""
        else:
            m = HEAD.match(bare)
            if m:
                rest = m.group(2)
                kind = "gate" if rest.endswith(" · gate") else rest.split(" · ")[0]
                sid = SID.search(rest)
                cur = {"ts": _stamp(m.group(1)), "kind": kind, "sid": sid.group(1) if sid else "", "text": line}
                entries.append(cur)
                continue
            f = FENCE.match(bare)
            if f:  # a fence with an info string opens too, as in hooks/intent-ledger.sh FENCE_AWK
                fence = f.group(1)
        if cur is None:
            pre.append(line)
        else:
            cur["text"] += line
    return "".join(pre), entries


def _learned_at(sid: str, cache: dict) -> float:
    """When the session's end-of-session learning record was first written, or 0 when it has none."""
    if sid not in cache:
        cache[sid] = 0.0
        try:
            import session_learning
            if sid and sid != "unknown" and session_learning.covered(sid):
                cache[sid] = session_learning._path(sid).stat().st_mtime
        except Exception:
            pass
    return cache[sid]


_OWN_TEXT: list = []


def _relay_only(text: str) -> bool:
    """True when an ask entry holds no word Simon typed: its body (fences unwrapped) is all relay, notification or
    pasted text by bin/typed_messages.py own_text(), the one home of that rule. False when unsure."""
    try:
        if not _OWN_TEXT:
            spec = importlib.util.spec_from_file_location("_guard_own", AGENTS_CODE / "bin" / "typed_messages.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _OWN_TEXT.append(mod.own_text)
        body = text.split("\n", 1)[1] if "\n" in text else ""
        body = "\n".join(line for line in body.splitlines() if not FENCE.match(line))
        return bool(body.strip()) and not _OWN_TEXT[0](body).strip()
    except Exception:
        return False


RECEIPT_KEY = re.compile(r"^(receipt|gate): (\S+)(?: (\S+))?", re.M)
OPEN_CLAUSE = re.compile(r"^\s*[-*]?\s*(.+?)\s*->\s*open\s*:", re.I | re.M)


def ledger_keep(entries: list, tight: bool, cache: dict) -> list:
    """A keep flag per entry. Never archived: an ask made after its session's learning record (or with none),
    every design note (hooks/intent-ledger.sh design_check reads them all), the newest entry of each kind, the
    newest receipt per (skill, branch) and gate per branch (Kafka: the last value per key), and the oldest
    reconcile listing each clause the newest reconcile still has open (bin/obligations.py ages it from there)."""
    t, newest, last_key = now(), {}, {}
    for i, e in enumerate(entries):
        newest[e["kind"]] = i
        if e["kind"] in ("receipt", "gate"):
            m = RECEIPT_KEY.search(e["text"])
            if m:
                last_key[(m.group(1), m.group(2), m.group(3) if m.group(1) == "receipt" else "")] = i
    first_open = set()
    if "reconcile" in newest:
        clauses = {c.strip().lower() for c in OPEN_CLAUSE.findall(entries[newest["reconcile"]]["text"])}
        for c in clauses:
            for i, e in enumerate(entries):
                if e["kind"] == "reconcile" and c in e["text"].lower():
                    first_open.add(i)
                    break
    protected = set(last_key.values()) | first_open | set(newest.values())
    last_reconcile = newest.get("reconcile", -1)
    keep = []
    for i, e in enumerate(entries):
        relay = e["kind"] == "ask" and i < last_reconcile and _relay_only(e["text"])
        if e["kind"] == "ask" and not relay and e["ts"] >= _learned_at(e["sid"], cache):  # unlearned, or asked after the learning
            keep.append(True)
            continue
        if e["kind"] == "design" or i in protected:
            keep.append(True)
            continue
        days = WINDOW_D.get(e["kind"], DEFAULT_WINDOW_D)
        if tight and e["kind"] not in ("receipt", "gate"):
            days = TIGHT_WINDOW_D
        keep.append(t - e["ts"] < days * DAY)
    return keep


def _locked(path: Path) -> bool:
    lock = Path(str(path) + ".lock")
    try:
        lock.mkdir()
    except FileExistsError:
        return True
    except OSError:
        return True
    return False


def _unlock(path: Path) -> None:
    try:
        Path(str(path) + ".lock").rmdir()
    except OSError:
        pass


def compact_ledger(root: Path, dry: bool = False) -> dict:
    path = root / ".context" / "intent-ledger.md"
    if not path.is_file():
        return {}
    before = path.stat().st_size
    if _locked(path):  # the hook's own mkdir lock (hooks/intent-ledger.sh acquire)
        return {"skipped": "locked", "bytes": before}
    try:
        try:
            import session_learning
            session_learning.record_ledger(path)  # coverage verdicts leave before their notes do
        except Exception as e:  # a verdict not copied out must not be archived: retry next sweep
            return {"skipped": f"record_ledger failed: {type(e).__name__}", "bytes": before}
        pre, entries = ledger_entries(path.read_text(errors="replace"))
        cache: dict = {}
        keep = ledger_keep(entries, False, cache)
        size = len(pre.encode()) + sum(len(e["text"].encode()) for e, k in zip(entries, keep) if k)
        if size > CAP_BYTES:
            keep = ledger_keep(entries, True, cache)
        gone = [e for e, k in zip(entries, keep) if not k]
        if not gone:
            return {"bytes": before, "archived": 0}
        kept_text = pre + "".join(e["text"] for e, k in zip(entries, keep) if k)
        if not dry:
            archive_append(root, "intent-ledger", "".join(e["text"] for e in gone))
            atomic_file.write_text(path, kept_text)
        return {"bytes": before, "after": len(kept_text.encode()), "archived": len(gone), "kept": sum(keep)}
    finally:
        _unlock(path)


# ------------------------------------------------------------------ decisions.jsonl
def compact_decisions(root: Path, dry: bool = False) -> dict:
    path = root / ".context" / "decisions.jsonl"
    if not path.is_file():
        return {}
    dl = _load("_decision_ledger", "decision_ledger.py")
    if dl.record_sync.is_shared(root):  # the database keeps every line, only what a reader needs stays in the read buffer
        return {"trimmed": 0 if dry else dl.record_sync.trim(root, "decisions")}
    before = path.stat().st_size
    with dl.store_lock(root):  # the lock decision_ledger.append takes, so no append lands mid-rewrite
        return _compact_decisions(root, path, dl, before, dry)


def decisions_kept(root, rows):
    """Of [(machine, line)] in the order written what a reader still needs. An order of another machine is only read there, for 30 days."""
    dl = _load("_decision_ledger", "decision_ledger.py")
    mine = [line for machine, line in rows if not machine]
    with tempfile.TemporaryDirectory() as probe:
        (Path(probe) / ".context").mkdir()
        (Path(probe) / dl.STORE).write_text("".join(line + "\n" for line in mine), encoding="utf-8")
        stays = set(_split_decisions(mine, dl.replay(Path(probe), source_root=root))[0])
    return [row for row in rows if (now() - _stamp(str(json.loads(row[1]).get("ts", ""))) < 30 * DAY if row[0] else row[1] in stays)]


def _row(line):
    try:
        row = json.loads(line)
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def _split_decisions(lines, state):
    """(lines that stay, lines for the archive, the ids that must read the same afterwards)."""
    t = now()
    keep_ids = set()
    has_policy = any(d.get("kind") == "standing" and d.get("action") in ("merge", "hold") for d in state.values())
    ended = set()  # by a line of their own
    for e in map(_row, lines):
        if e.get("t") == "cancel":
            ended.add(e.get("id"))
        elif e.get("t") in ("rearm", "carry"):  # open again
            ended.discard(e.get("id"))
    for d in state.values():
        age = t - _stamp(str(d.get("ts", "")))
        if (d["status"] in ("pending", "queued") or age < DAY
                # An end that no line says is a rule of the code. When the rule goes, the order is open again wherever its line still stands:
                # on 31 Dec 2026 three old orders stood open in the database, and this machine had dropped their lines.
                or d["status"] in ("cancelled", "superseded") and d["id"] not in ended
                or d.get("kind") in ("finish-line","standing")  # Policies and their cancellation history never expire.
                or ((has_policy or d.get("pr")) and d["action"] in ("hold", "cancel"))
                or (d["action"] in ("hold", "cancel") and age < 30 * DAY)):
            keep_ids.add(d["id"])
    kept_prs = {state[i]["pr"] for i in keep_ids if state[i].get("pr")}
    out, gone = [], []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            gone.append(line)
            continue
        recent = t - _stamp(str(e.get("ts", ""))) < DAY
        if (recent or e.get("id") in keep_ids or e.get("t") in ("standing", "standing-end", "lift")  # a lift with its hold
                or (e.get("t") in ("queued", "executed", "ejected") and str(e.get("pr", "")) in kept_prs)):
            out.append(line)
        else:
            gone.append(line)
    return out, gone, keep_ids


def _compact_decisions(root: Path, path: Path, dl, before: int, dry: bool) -> dict:
    state = dl.replay(root)
    out, gone, keep_ids = _split_decisions(dl.record_sync.lines(root, "decisions"), state)
    if not gone:
        return {"bytes": before, "archived": 0}
    probe = Path(tempfile.mkdtemp(prefix=".decisions-probe.", dir=str(path.parent)))  # own name: never shared
    (probe / ".context").mkdir()
    (probe / ".context" / "decisions.jsonl").write_text("".join(x + "\n" for x in out), encoding="utf-8")
    after = dl.replay(probe,source_root=root)
    same = all(after.get(i, {}).get("status") == state[i]["status"] and after.get(i, {}).get("pr") == state[i]["pr"]
               for i in keep_ids)
    if not same or dry:
        shutil.rmtree(probe, ignore_errors=True)
        return {"bytes": before, "archived": 0 if not same else len(gone), "refused": not same, "dry": dry}
    archive_append(root, "decisions", "".join(x + "\n" for x in gone))
    os.replace(probe / ".context" / "decisions.jsonl", path)
    shutil.rmtree(probe, ignore_errors=True)
    return {"bytes": before, "after": path.stat().st_size, "archived": len(gone), "kept": len(out)}


# ------------------------------------------------------------------ plans
def _archive_plan(root: Path, plan: Path, wd) -> bool:
    """Move a finished plan under the plan's own flock (workflow-dashboard.py update),
    re-checking it is still finished and untouched once the lock is held."""
    with plan.with_suffix(plan.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _, _, state = wd.read_plan(plan)
        if any(s.get("status") != "done" and s.get("id") != "after-run-analysis" for s in state["sections"]) \
                or now() - plan.stat().st_mtime <= 3 * DAY:
            return False
        dest = archive_dir(root) / "plans"
        dest.mkdir(exist_ok=True)
        shutil.move(str(plan), str(dest / plan.name))
    return True


def compact_plans(root: Path, dry: bool = False) -> dict:
    ctx = root / ".context"
    if not ctx.is_dir():
        return {}
    wd = _load("_workflow_dashboard", "workflow-dashboard.py")
    report = {"archived_plans": [], "done_sections": 0}
    for plan in sorted(ctx.glob("*-plan.md")):
        try:
            content = plan.read_text()
            if not wd.BLOCK.search(content):
                continue
            for page in ("-dashboard.html", "-dashboard.runtime.json"):
                old = plan.with_name(plan.stem.removesuffix("-plan") + page)
                if old.exists() and not dry:
                    old.unlink()
                    report["pages_deleted"] = report.get("pages_deleted", 0) + 1
            _, _, state = wd.read_plan(plan)
            open_ = [s for s in state["sections"] if s.get("status") != "done" and s.get("id") != "after-run-analysis"]
            if not open_ and now() - plan.stat().st_mtime > 3 * DAY:  # finished and idle: the whole record goes
                if not dry and _archive_plan(root, plan, wd):
                    report["archived_plans"].append(plan.name)
                continue
            # A done section that carries files (links, before/target/current images) stays: it is the
            # only place that names them, and after-run-analysis must stay (workflow-dashboard.py update).
            done = [s for s in state["sections"] if s.get("status") == "done" and s.get("id") != "after-run-analysis"
                    and not any(s.get(k) for k in ("links", "before", "target", "current", "previewUrl"))]
            if not done or len(done) == len(state["sections"]):  # an all-done plan keeps its record until it idles
                continue
            report["done_sections"] += len(done)
            if dry:
                continue
            archive_append(root, "plan-sections", json.dumps({"plan": plan.name, "at": now(), "sections": done}) + "\n")
            gone = {s["id"] for s in done}
            new = {**state, "sections": [s for s in state["sections"] if s.get("id") not in gone]}
            wd.update(plan, new, state["revision"])
        except Exception as e:  # a plan another writer is mid-update on is retried next sweep
            report.setdefault("errors", []).append(f"{plan.name}: {type(e).__name__}: {str(e)[:120]}")
    return report


# ------------------------------------------------------------------ generated caches and scratch
def _reaper():
    return _load("_session_reaper", "session-reaper.py")


def _busy(path: Path, cwds) -> bool:
    if cwds is None:
        return True
    p = os.path.realpath(path)
    return any(c == p or c.startswith(p.rstrip("/") + "/") for c in cwds)


def _recent(path: Path, seconds: float) -> bool:
    """True when anything under `path` changed within `seconds`; stops at the first recent entry."""
    cutoff = now() - seconds
    try:
        if path.stat().st_mtime > cutoff:
            return True
        for dirpath, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    if os.lstat(os.path.join(dirpath, name)).st_mtime > cutoff:
                        return True
                except OSError:
                    pass
    except OSError:
        return True
    return False


def generated_caches(ctx: Path, depth: int = 5) -> list:
    found = []
    def walk(d: Path, level: int):
        try:
            children = [c for c in d.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            return
        for c in children:
            if (c / ".git").exists():  # a worktree, whatever its name, is the reaper's, never ours
                continue
            if c.name in GENERATED:
                found.append(c)
            elif level < depth:
                walk(c, level + 1)
    walk(ctx, 1)
    return found


def _du(path: Path) -> int:
    total = 0
    for dirpath, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def prune_caches(root: Path, cwds, dry: bool = False) -> dict:
    """A cache goes when nothing under it changed for a day and no process cwd sits in its top folder under
    .context (one task's whole evidence folder) or in the cache itself."""
    ctx = root / ".context"
    out = {"removed": [], "bytes": 0}
    if not ctx.is_dir():
        return out
    for c in generated_caches(ctx):
        top = ctx / c.relative_to(ctx).parts[0]
        if _busy(top, cwds) or _recent(c, DAY):
            continue
        size = _du(c)
        if not dry:
            shutil.rmtree(c, ignore_errors=True)
        out["removed"].append(str(c.relative_to(ctx)))
        out["bytes"] += size
    return out


# ------------------------------------------------------------------ PR evidence media
# Simon, 17 Dec 2026: "if something is on the PR already, like videos, et cetera, then clean those up". Evidence
# media matched no GENERATED name, so it stayed and then pinned its worktree through the reaper's 20 MB .context cap.
MEDIA = re.compile(r"\.(mp4|mov|webm|mkv|m4v|avi|y4m|gif|png|jpe?g|webp|heic|tiff?|bmp)$", re.I)
VIDEO = re.compile(r"\.(mp4|mov|webm|mkv|m4v|avi|y4m)$", re.I)
SHA256 = re.compile(r"\b[0-9a-f]{64}\b")
# The PR body proves a video posted only on its verified playback line (references/screenshot-review.md § Post
# under Verification runs: "Playback: PASS ... video SHA-256"); a hash anywhere else (a failed upload note) is not proof.
PLAYBACK_PASS = re.compile(r"^.*\bplayback:\s*pass\b.*$", re.I | re.M)
EVIDENCE_PACK_D, EVIDENCE_PACK_BYTES = 8, 1 << 30  # a pull takes the last 7 days, so nothing packed is copied again
EVIDENCE_IDLE_S = 3600  # a file written in the last hour may still be uploading or composing


def _media_files(ctx: Path):
    """Media under .context, never inside a nested worktree or a generated cache (those have their own owners)."""
    for dirpath, dirs, files in os.walk(ctx):
        dirs[:] = [d for d in dirs if d not in GENERATED and not os.path.exists(os.path.join(dirpath, d, ".git"))]
        for f in files:
            if MEDIA.search(f):
                yield Path(dirpath) / f


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def attached_hashes(body: str) -> set:
    return {h for line in PLAYBACK_PASS.findall(body or "") for h in SHA256.findall(line.lower())}


def _attached_after_clips(ctx: Path, attached: set) -> set:
    """SHA-256s of the AFTER captures composed into a video the PR body proves posted (bin/pr-evidence.py writes
    <video>.json: sha256 plus raw[].before_sha256/after_sha256), minus any hash that is also a BEFORE."""
    after, before = set(), set()
    for rec in ctx.rglob("*.json"):
        try:
            if rec.stat().st_size > 1024 * 1024:
                continue
            data = json.loads(rec.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("sha256") not in attached:
            continue
        for s in (data.get("raw") or []) + (data.get("scenes") or []):
            if isinstance(s, dict):
                if s.get("after_sha256"):
                    after.add(str(s["after_sha256"]).lower())
                if s.get("before_sha256"):
                    before.add(str(s["before_sha256"]).lower())
    return after - before


def prune_evidence(worktree: Path, state: str, body: str = "", cwds=(), dry: bool = False) -> dict:
    """Evidence media under one worktree's .context, decided by the PR its branch backs (`state`):
    MERGED: every video, screenshot and frame goes; text (plans, ledgers, reports, JSON) stays.
    OPEN or CLOSED (a closed PR can be reopened or superseded, and its BEFORE reused): a video goes once its
    SHA-256 is in the PR body (the Playback line records it), and so do the AFTER
    clips composed into it; BEFORE captures stay, because every refresh reuses them
    (references/screenshot-review.md § BEFORE is the PR's original base). Anything else, or no PR: kept.
    Files written in the last hour and worktrees with a process cwd inside are skipped."""
    return prune_evidence_dir(Path(worktree) / ".context", Path(worktree), state, body, cwds, dry)


def prune_evidence_dir(ctx: Path, owner: Path, state: str, body: str = "", cwds=(), dry: bool = False) -> dict:
    """prune_evidence for one evidence folder; `owner` is the folder a process cwd inside of keeps it all."""
    out = {"removed": 0, "bytes": 0}
    if state not in ("MERGED", "CLOSED", "OPEN") or ctx.is_symlink() or not ctx.is_dir() or cwds is None \
            or _busy(owner, cwds):
        return out
    attached = attached_hashes(body) if state != "MERGED" else set()
    if state != "MERGED" and not attached:
        return out
    after = _attached_after_clips(ctx, attached) if attached else set()
    cutoff = now() - EVIDENCE_IDLE_S
    for f in _media_files(ctx):
        try:
            st = f.lstat()
        except OSError:
            continue
        if st.st_mtime > cutoff or not f.is_file() or f.is_symlink():
            continue
        if state != "MERGED":
            h = _sha256(f)
            if not ((VIDEO.search(f.name) and h in attached) or h in after):
                continue
        if not dry:
            try:
                f.unlink()
            except OSError:
                continue
        out["removed"] += 1
        out["bytes"] += st.st_size
    return out


def media_bytes(worktree: Path) -> int:
    return media_bytes_dir(Path(worktree) / ".context")


def media_bytes_dir(ctx: Path) -> int:
    total = 0
    if ctx.is_dir():
        for f in _media_files(ctx):
            with contextlib.suppress(OSError):
                total += f.lstat().st_size
    return total


def archive_context(worktree: Path, repo: Path) -> str:
    """Soft-archive a removed worktree's .context text (media and generated caches left out) as one gzip tar
    under state/ledger-archive/<repo>/contexts/; returns its path, '' when there was nothing to keep."""
    import tarfile
    ctx = Path(worktree) / ".context"
    if not ctx.is_dir():
        return ""
    keep = []
    for dirpath, dirs, files in os.walk(ctx):
        dirs[:] = [d for d in dirs if d not in GENERATED and not os.path.exists(os.path.join(dirpath, d, ".git"))]
        keep += [Path(dirpath) / f for f in files if not MEDIA.search(f) and not os.path.islink(os.path.join(dirpath, f))]
    if not keep:
        return ""
    dest = archive_dir(Path(repo)) / "contexts"
    dest.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(os.path.realpath(worktree).encode()).hexdigest()[:12]
    stamp = dt.datetime.fromtimestamp(now()).strftime("%Y%m%d%H%M%S")
    out = dest / f"{Path(worktree).name}-{key}-{stamp}.tar.gz"  # a reused worktree path never overwrites one
    try:
        with tarfile.open(out, "w:gz") as tar:
            for f in keep:
                tar.add(f, arcname=str(f.relative_to(ctx)), recursive=False)  # any unreadable file fails the archive
    except Exception:
        out.unlink(missing_ok=True)
        raise
    return str(out)


# ------------------------------------------------------------------ caches and temp outside the repo
# Node's compile cache defaults to <tmp>/node-compile-cache and nothing bounded it (395 MB and 42,045 files in
# 3 days on a Linux box, 3.1 GB on the VPS). bin/node-runtime.zsh and the Linux .bashrc block point
# NODE_COMPILE_CACHE at ~/.cache; deleting entries is safe, Node recreates them (nodejs.org module docs).
NODE_CACHE_CAP = 512 * 1024 * 1024
NODE_CACHE_AGE_D = 7
TEMP_IDLE_D = 2
# Temp entries our own tools make: Python's default mkdtemp name, and every prefix our tests pass to
# mkdtemp/TemporaryDirectory/mktemp, read from the test sources so the list cannot drift.
TEMP_DEFAULT = re.compile(r"^tmp[a-z0-9_]{8}$")
SESSION_SCRATCH_ROOT = re.compile(r"^claude-\d+$")  # Claude Code's per-user scratch root: prune_scratch owns it
PREFIX_SRC = re.compile(r"""prefix\s*=\s*["']([A-Za-z][\w.-]{1,40})["']|mktemp\s+-d\s+(?:-t\s+)?["']?(?:\$\{?TMPDIR[^/]*/)?([A-Za-z][\w.-]{1,40}?)[.-]?X{3,}""")


def node_cache_dirs() -> list:
    given = os.environ.get("AGENT_NODE_CACHE_DIRS")  # tests point this at a temp dir; "" disables
    if given is not None:
        return [Path(p) for p in given.split(os.pathsep) if p]
    dirs = {Path(os.environ.get("NODE_COMPILE_CACHE") or HOME / ".cache" / "node-compile-cache"),
            HOME / ".cache" / "node-compile-cache", Path(tempfile.gettempdir()) / "node-compile-cache",
            Path("/tmp/node-compile-cache")}
    # Only a real directory named node-compile-cache: a symlink or an inherited NODE_COMPILE_CACHE pointing at a
    # mixed-use folder is never walked.
    seen, out = set(), []
    for d in sorted(dirs):
        if d.name != "node-compile-cache" or d.is_symlink() or any(p.is_symlink() for p in d.parents):
            continue
        real = os.path.realpath(d)
        if real not in seen:
            seen.add(real)
            out.append(d)
    return out


def cap_node_cache(cap: int = NODE_CACHE_CAP, dry: bool = False) -> dict:
    """Entries unused NODE_CACHE_AGE_D days go; then oldest first until the cache is under `cap`."""
    out = {"removed": 0, "bytes": 0}
    given = os.environ.get("AGENT_NODE_CACHE_DIRS")
    for d in node_cache_dirs():
        if not d.is_dir() or d.is_symlink():
            continue
        if given is None and (d.name != "node-compile-cache"):
            continue
        try:
            if d.stat().st_uid != os.getuid():
                continue
        except OSError:
            continue
        rows = []
        for dirpath, _, files in os.walk(d):
            for f in files:
                p = os.path.join(dirpath, f)
                with contextlib.suppress(OSError):
                    st = os.lstat(p)
                    rows.append((max(st.st_atime, st.st_mtime), st.st_size, p))
        rows.sort()
        total = sum(r[1] for r in rows)
        cutoff = now() - NODE_CACHE_AGE_D * DAY
        for used, size, p in rows:
            if used >= cutoff and total <= cap:
                break
            if not dry:
                try:
                    os.unlink(p)
                except OSError:
                    continue
            total -= size
            out["removed"] += 1
            out["bytes"] += size
    return out


def temp_prefixes() -> set:
    found = {"cfgsuite-"}
    for pattern in ("bin/*.test.*", "hooks/*.test.*", "contracts/*.test.*"):
        for f in AGENTS_CODE.glob(pattern):
            try:
                text = f.read_text(errors="replace")
            except OSError:
                continue
            for a, b in PREFIX_SRC.findall(text):
                name = a or b
                if len(name) >= 3:
                    found.add(name)
    return found


def temp_roots() -> list:
    given = os.environ.get("AGENT_TEMP_ROOTS")  # tests point this at a temp dir; "" disables
    if given is not None:
        return [Path(p) for p in given.split(os.pathsep) if p and Path(p).is_dir()]
    return sorted({Path(os.path.realpath(p)) for p in (tempfile.gettempdir(), "/tmp", "/var/tmp") if Path(p).is_dir()})


def _own_fixture(es, repo, folder) -> bool:
    rc, store = es.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc or not Path(store).resolve().is_relative_to(Path(folder).resolve()):  # unreadable, or a worktree of a repository elsewhere
        return False
    for name in es.git(repo, "remote")[1].splitlines():
        url = es.git(repo, "ls-remote", "--get-url", name)[1].removeprefix("file://")  # with the short forms of git's settings written out
        if re.match(r"[^/]*:", url):  # another machine: https:, ssh: or a host name
            return False
        place = Path(repo, url).resolve()
        if place.exists() and not place.is_relative_to(Path(folder).resolve()):
            return False
    return True


def holds_work(folder, throwaway=False) -> str:
    """Why this folder stays: a repository in it that holds something no remote has, else ''. What cannot be read stays. THROWAWAY: a
    folder with the made-up name of one of our own tests. A repository there without a remote, or with one that is itself in that
    folder or gone, is the test's own fixture."""
    import ended_sessions as es
    for repo in es.checkouts(folder):
        if throwaway and _own_fixture(es, repo, folder):
            continue
        if why := es.unsaved(repo):
            return f"{repo}: {why}"
    return ""


def prune_temp(cwds, dry: bool = False) -> dict:
    """Temp entries our own tools and tests created (TEMP_DEFAULT or a prefix from temp_prefixes()), owned by
    this user, untouched TEMP_IDLE_D days and with no process cwd inside. Never a foreign name or user, and never a
    checkout with work no remote has."""
    out = {"removed": 0, "bytes": 0, "unsaved": 0}
    if cwds is None:
        return out
    prefixes = tuple(sorted(temp_prefixes()))
    uid = os.getuid()
    for base in temp_roots():
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for e in entries:
            name = e.name
            ours = name.startswith(prefixes)
            if not (ours or TEMP_DEFAULT.match(name)) or SESSION_SCRATCH_ROOT.match(name) or name.startswith("."):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            path = Path(e.path)
            if st.st_uid != uid or e.is_symlink() or _busy(path, cwds) or _recent(path, TEMP_IDLE_D * DAY):
                continue
            if not ours:  # Python's default name could be any program's: only an empty directory goes (rmdir)
                if e.is_dir(follow_symlinks=False) and not dry:
                    try:
                        os.rmdir(path)
                    except OSError:
                        continue
                elif not e.is_dir(follow_symlinks=False) or any(path.iterdir()):
                    continue
                out["removed"] += 1
                continue
            made_up = any(re.fullmatch(re.escape(p) + r"[.-]?[A-Za-z0-9_]{6,12}", name) for p in prefixes)
            if e.is_dir(follow_symlinks=False) and holds_work(path, throwaway=made_up):
                out["unsaved"] += 1
                continue
            size = _du(path) if e.is_dir(follow_symlinks=False) else st.st_size
            out["removed"] += 1
            out["bytes"] += size
            if dry:
                continue
            if e.is_dir(follow_symlinks=False):
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    path.unlink()
    return out


# ------------------------------------------------------------------ free-space floor
# One threshold for the sweep trigger and the machine-health `disk-headroom` finding: journald's default keeps
# 15% of the file system free (SystemKeepFree, freedesktop journald.conf).
FLOOR_FREE = 0.15


def floor_paths() -> list:
    given = os.environ.get("AGENT_DISK_FLOOR_PATHS")
    paths = given.split(os.pathsep) if given is not None else ["/", str(HOME), tempfile.gettempdir()]
    seen, out = set(), []
    for p in paths:
        try:
            dev = os.stat(p).st_dev
        except OSError:
            continue
        if dev not in seen:
            seen.add(dev)
            out.append(p)
    return out


def free_fraction(path: str) -> float:
    fake = os.environ.get("AGENT_DISK_FREE_FRACTION")  # tests simulate a full disk; never set in real use
    if fake:
        return float(fake)
    u = shutil.disk_usage(path)
    return u.free / u.total if u.total else 1.0


def record_sweep(swept: bool, evidence: dict = None, blocked: int = 0) -> None:
    """One `disk-retention` row in state/orchestrator-log.jsonl per non-dry sweep, the native signal the landing's
    acceptance check reads: free fraction, whether the disk was under the floor, and unswept_below_floor (1 only when
    it was under the floor and no sweep ran). Telemetry: any failure is swallowed, the sweep never waits on it."""
    try:
        import socket
        import orchestrator_log
        low = below_floor()
        frac = min((f for _, f in low), default=min(
            (free_fraction(p) for p in floor_paths()), default=1.0))
        orchestrator_log._append([{
            "t": "disk-retention", "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "host": socket.gethostname(), "free_fraction": round(frac, 4), "below_floor": bool(low),
            "swept": bool(swept), "unswept_below_floor": int(bool(low) and not swept),
            "evidence_bytes": int((evidence or {}).get("bytes", 0) or 0), "classification_blocked": int(blocked),
            "apps_left": sum(1 for _ in (Path(__file__).resolve().parents[1] / "apps").glob("*"))}],  # the config has no app of its own
            orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - side telemetry never fails the sweep
        pass


def below_floor() -> list:
    """[(path, free fraction)] for every file system under FLOOR_FREE free."""
    out = []
    for p in floor_paths():
        with contextlib.suppress(OSError):
            f = free_fraction(p)
            if f < FLOOR_FREE:
                out.append((p, f))
    return out


@contextlib.contextmanager
def _machine_lock():
    """One machine-wide sweep at a time (several repos' reaper sweeps can start together); None when busy."""
    lock = AGENTS / "state" / "state-retention.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
            return
        yield fh


def machine(cwds, dry: bool = False) -> dict:
    with _machine_lock() as held:
        return _machine(cwds, dry) if held else {"skipped": "another sweep holds the machine lock"}


def prune_reports(dry: bool = False) -> list:
    """Reports bin/worker_liveness.py lost_report saved for a later hand-over, 30 days on."""
    folder = AGENTS / "state" / "worker-liveness" / "lost-reports"
    old = [f for f in folder.glob("*.json") if not _recent(f, 30 * DAY)]
    for f in old if not dry else []:
        f.unlink(missing_ok=True)
    return [f.name for f in old]


def prune_raw_words(dry: bool = False) -> list:
    """The copies of his messages behind a closed row (bin/raw_words.py), 30 days on, while the record still has the words."""
    import raw_words
    return raw_words.prune(_load("_obligations", "obligations.py").store_roots(), now(), dry)


def prune_media(dry: bool = False) -> list:
    """The recordings bin/media_read.py read, 7 days on: a teammate's file stays no longer than the work on it."""
    import media_read
    return media_read.prune(now(), dry)


def prune_hook_temps(dry: bool = False) -> list:
    """`state/orphan-sweep.json.<pid>`: what a killed hooks/orphan-worker-sweep.sh refresh left, a day on."""
    old = [f for f in (AGENTS / "state").glob("orphan-sweep.json.*")
           if f.name.rsplit(".", 1)[1].isdigit() and not _recent(f, DAY)]
    for f in old if not dry else []:
        f.unlink(missing_ok=True)
    return [f.name for f in old]


def prune_half_written(dry: bool = False) -> int:
    """What bin/atomic_file.py leaves when its program is killed between writing and moving, a day on (26 Dec 2026: 45 beside one
    reading on a server). Only its own names: `<file>.<8 letters>.tmp`."""
    old = [f for part in ("*.tmp", "*/*.tmp", "*/*/*.tmp") for f in (AGENTS / "state").glob(part)
           if re.search(r"\.[a-z0-9_]{8}\.tmp$", f.name) and f.is_file() and not f.is_symlink() and not _recent(f, DAY)]
    for f in old if not dry else []:
        f.unlink(missing_ok=True)
    return len(old)


def _machine(cwds, dry: bool = False) -> dict:
    out = {}
    try:
        import haiku_judge
        ttl, n = haiku_judge.CACHE_TTL_S, 0
        for f in haiku_judge.CACHE_DIR.glob("*.json"):
            if now() - f.stat().st_mtime > ttl:
                n += 1
                if not dry:
                    f.unlink()
        out["haiku_cache_expired"] = n
    except Exception:
        pass
    rotated = []
    for f in (AGENTS / "logs").glob("*.jsonl"):
        if f.stat().st_size <= LOG_CAP:
            continue
        rotated.append(f.name)
        if dry:
            continue
        dest = AGENTS / "logs" / "archive"
        dest.mkdir(exist_ok=True)
        stamp = dt.datetime.fromtimestamp(now()).strftime("%Y%m%d%H%M%S")
        moved = f.with_name(f".{f.name}.rotating")
        os.replace(f, moved)  # writers append by path, so the next line opens a fresh file
        with open(moved, "rb") as src, gzip.open(dest / f"{f.stem}-{stamp}.jsonl.gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
        moved.unlink()
        for old in sorted(dest.glob(f"{f.stem}-*.jsonl.gz"))[:-LOG_KEEP]:
            old.unlink()
    out["logs_rotated"] = rotated
    ev = AGENTS / "state" / "remote-evidence"
    out["remote_evidence"] = pack_evidence(ev, dry)
    old_ev = [d for d in ev.glob("*") if d.is_dir() and not _recent(d, 30 * DAY)] if ev.is_dir() else []
    if not dry:
        for d in old_ev:
            shutil.rmtree(d, ignore_errors=True)
    out["remote_evidence_removed"] = [d.name for d in old_ev]
    out["lost_reports_removed"] = prune_reports(dry)
    out["hook_temps_removed"] = prune_hook_temps(dry)
    out["half_written_removed"] = prune_half_written(dry)
    out["scratch"] = prune_scratch(cwds, dry)
    out["transcript_indexes"] = compact_transcript_indexes(dry)
    for name, fn in (("node_cache", lambda: cap_node_cache(dry=dry)), ("temp", lambda: prune_temp(cwds, dry)),
                     ("event_log", lambda: cut_event_log(dry)), ("shown_proof", lambda: cut_shown(dry)),
                     ("raw_words_removed", lambda: prune_raw_words(dry)), ("media_removed", lambda: prune_media(dry))):
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001 - one step never stops the others
            out[name] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    return out


def pack_evidence(folder: Path, dry: bool) -> dict:
    """Each transcript copied from another machine (bin/config_home.py pull): packed once it is EVIDENCE_PACK_D days old,
    gone after 30. The nightly job and the KPIs read the newest week; bin/config_evidence.py searches packed ones too. A host
    that still works never counted as old, so its copies stood at 7 GB on 26 Dec 2026. One sweep packs at most EVIDENCE_PACK_BYTES."""
    done, room = {"packed": 0, "removed": 0, "freed": 0}, EVIDENCE_PACK_BYTES
    for f in sorted(p for pattern in ("*/claude/projects/**/*.jsonl*", "*/codex/sessions/**/*.jsonl*") for p in folder.glob(pattern)):
        if f.suffix not in (".jsonl", ".gz") or f.is_symlink():
            continue
        seen = f.stat()
        packed = f.with_name(f.name + ".gz")
        if now() - seen.st_mtime > 30 * DAY or f.suffix == ".gz" and f.with_suffix("").exists():  # a newer copy came back
            done["removed"] += 1
            done["freed"] += seen.st_size
            if not dry:
                f.unlink()
        elif f.suffix == ".jsonl" and now() - seen.st_mtime > EVIDENCE_PACK_D * DAY and room > 0:
            room -= seen.st_size
            done["packed"] += 1
            if dry:
                continue
            half = f.with_name("." + f.name + ".packing")
            with open(f, "rb") as src, gzip.open(half, "wb", 6) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            if (f.stat().st_mtime, f.stat().st_size) != (seen.st_mtime, seen.st_size):
                half.unlink()  # a pull wrote it meanwhile: the next sweep looks again
                continue
            os.utime(half, (seen.st_mtime, seen.st_mtime))
            os.replace(half, packed)
            f.unlink()
            done["freed"] += seen.st_size - packed.stat().st_size
    return done


def scratch_roots() -> list:
    uid = os.getuid()
    given = os.environ.get("AGENT_SCRATCH_ROOTS")  # tests point this at a temp dir; "" disables
    paths = given.split(os.pathsep) if given is not None else (
        f"/private/tmp/claude-{uid}", f"/tmp/claude-{uid}", f"/var/tmp/claude-{uid}")
    roots = {Path(p) for p in paths if p and Path(p).is_dir()}
    return sorted({Path(os.path.realpath(r)) for r in roots})


def named_folders():
    """Temp folders a live or paused session, plan, brief or report names (bin/ended_sessions.py); None = unreadable."""
    try:
        import ended_sessions
        return ended_sessions.named_here(_load("_reaper_for_names", "session-reaper.py"), now()) | ended_sessions.home_names()
    except Exception:  # noqa: BLE001 - what is named is unknown, so nothing goes
        return None


def prune_scratch(cwds, dry: bool = False) -> dict:
    """Claude Code's per-session temp dirs (<tmp>/claude-<uid>/<project>/<session>/ and s/<n>/) of sessions idle
    SCRATCH_IDLE_D days with no process inside (Claude Code runs from the project folder, so idleness decides). The session's transcript, not the temp dir, decides idleness when it exists. One that a
    session, plan, brief or report still names stays, and so does one with a checkout that holds unsaved work."""
    out, named = {"removed": 0, "bytes": 0, "named": 0, "unsaved": 0}, None
    from ended_sessions import mention_of
    projects = HOME / ".claude" / "projects"
    for base in scratch_roots():
        for proj in base.iterdir():
            if not proj.is_dir() or proj.is_symlink():
                continue
            for d in proj.iterdir():
                if not d.is_dir() or d.is_symlink():
                    continue
                tr = projects / proj.name / f"{d.name}.jsonl"
                try:
                    idle = now() - (tr.stat().st_mtime if tr.exists() else max(
                        [d.stat().st_mtime] + [c.stat().st_mtime for c in d.iterdir()]))
                except OSError:
                    continue
                if idle < SCRATCH_IDLE_D * DAY or _busy(d, cwds):
                    continue
                if named is None:
                    named = named_folders()
                    if named is None:
                        return {**out, "skipped": "a session, plan or report is unreadable"}
                if mention_of(d) in named:
                    out["named"] += 1
                    continue
                if holds_work(d):
                    out["unsaved"] += 1
                    continue
                out["bytes"] += _du(d)
                out["removed"] += 1
                if not dry:
                    shutil.rmtree(d, ignore_errors=True)
    return out


# ------------------------------------------------------------------ the event log (state/orchestrator-log.jsonl)
EVENT_LOG_CAP = 16 * 1024 * 1024  # below this the file is left alone: a whole read takes a fraction of a second
EVENT_LOG_WINDOW_D = 8            # its longest dated readers look back 7 days (usage_history.py, kpi.py units)
# The kinds a five-minute pass journals again and again: 9 tenths of 258 MB on 24 Dec 2026. A queue pick that found no
# machine (orchestrator_log.EMPTY_PICK) counts as one. Every other kind stays: some readers take all of its history.
JOURNAL_KINDS = ("queue-check-head", "queue-reconcile-result", "observation-event", "observation-sample")


def _symptom_reads(log: Path) -> bool:
    """An open symptom proves its repair from a byte position in this log. Its row refuses another file, so the cut waits."""
    try:
        ledgers = (AGENTS / "state" / "obligation-ledgers.txt").read_text().split("\n")
    except OSError:
        return False
    import record_sync
    ob = None
    for ledger in filter(None, map(str.strip, ledgers)):
        root = Path(ledger).parent.parent
        try:
            if not any(str(log) in line for line in record_sync.lines(root, "obligations")):
                continue
        except OSError:
            continue
        ob = ob or _load("_obligations", "obligations.py")
        if any(i.get("live_log") == str(log) and i["state"] == "open" for i in ob.ours(ob.store_state(root)[0].values())):
            return True
    return False


def _log_records(row: dict, log: Path, at: list) -> list:
    """The parts of an outcome record that hold a byte position in this very file ([inode, device]); one armed before the
    log existed names no file and starts at 0."""
    return [p for p in (row, *row.get("criteria", []))
            if p.get("live_log") == str(log) and [p.get("inode"), p.get("device")] in (at, [None, None])]


def _still_read(records: dict, log: Path, at: list) -> list:
    """[(position, words)]: rows from this position on that hold all these words are still to be read by an open record.
    A criterion or placement reader names its rows by its filter; a record read by hand names none, so it holds them all."""
    out = []
    for row in records.values():
        for part in _log_records(row, log, at):
            if "check" in part:  # the words bin/outcome_verification.py scan_criterion looks for before it parses
                words = [json.dumps(v).encode() for v in part["check"]["where"].values() if isinstance(v, str) and v.isascii()]
            elif part.get("placement"):
                words = [b'"placement"']
            elif part.get("state") == "pending":
                words = []
            else:
                continue  # closed, or waiting for a reset, which starts at the end of the log
            out.append((part["offset"], words))
    return out


def _move_positions(records: dict, log: Path, cut: dict) -> int:
    """Give every record that still points into the file before the cut its place in the new one. Once per record: a moved
    one names the new file. The place an old reading is quoted from moves too, or says that its row is in the archive."""
    ends, gone = [r[1] for r in cut["runs"]], [0]
    for start, end in cut["runs"]:
        gone.append(gone[-1] + end - start)

    def place(offset):
        return offset - gone[bisect.bisect_right(ends, offset)]

    def quoted(part):
        for key, value in part.items() if isinstance(part, dict) else enumerate(part):
            if isinstance(value, (dict, list)):
                quoted(value)
            elif key == "evidence" and isinstance(value, str):
                name, sep, offset = value.rpartition("@")
                if sep and offset.isdigit() and name in (str(log), log.name):
                    i = bisect.bisect_right(ends, int(offset))
                    away = i < len(ends) and cut["runs"][i][0] <= int(offset)
                    part[key] = f"{value} (archived {cut['month']})" if away else f"{name}@{place(int(offset))}"
    moved = 0
    for row in records.values():
        held = _log_records(row, log, cut["from"])
        for part in held:
            part.update(offset=place(part["offset"]), inode=cut["to"][0], device=cut["to"][1])
            for seen in part.get("window_rows", []):
                seen["offset"] = place(seen["offset"])
            quoted(part.get("history", []) + part.get("checks", []))
        if held and not any(part is row for part in held):
            quoted(row.get("history", []))
        moved += len(held)
    return moved


def cut_event_log(dry: bool = False) -> dict:
    """Move the journal rows older than the window to the archive, once a day. A row an open record has yet to read stays."""
    import orchestrator_log
    import outcome_verification
    log = Path(os.path.realpath(orchestrator_log.log_path()))
    if not log.is_file() or log != outcome_verification.state_path().parent.resolve() / "orchestrator-log.jsonl":
        return {}  # no log, or one whose observation records are kept somewhere else
    note = log.with_name(log.name + ".cut.json")
    try:
        last = json.loads(note.read_text())
    except (OSError, ValueError):
        last = None
    st = log.stat()
    here = [st.st_ino, st.st_dev]
    # A record armed while the file changed, or a pass that died between the two writes, still names the file before.
    if last and last["to"] == here != last["from"] and not dry and any(
            _log_records(r, log, last["from"]) for r in outcome_verification.read().values()):
        with outcome_verification.transaction(skip_busy=True) as data:
            if data is None:
                return {"skipped": "outcome store busy"}
            _move_positions(data, log, last)
    if st.st_size <= EVENT_LOG_CAP or note.exists() and _recent(note, DAY):
        return {"bytes": st.st_size}
    if _symptom_reads(log):
        return {"bytes": st.st_size, "skipped": "an open symptom reads this log"}
    wanted = _still_read(outcome_verification.read(), log, here)  # read after the size: a later record starts behind it
    names = {k: json.dumps(k).encode() for k in JOURNAL_KINDS}
    month = dt.datetime.fromtimestamp(now()).strftime("%Y-%m")
    runs, at, cutoff = [], 0, now() - EVENT_LOG_WINDOW_D * DAY
    fd, tmp = tempfile.mkstemp(dir=str(log.parent), prefix=log.name + ".", suffix=".tmp")
    away = tmp + ".gz"
    try:
        with open(log, "rb") as src, os.fdopen(fd, "wb") as kept, gzip.open(away, "wb", compresslevel=6) as gone:
            while at < st.st_size:
                line = src.readline()
                if not line.endswith(b"\n"):
                    break  # still being written: it goes over with the rest, below
                end = at + len(line)
                if _is_old_journal(line, names, orchestrator_log.EMPTY_PICK, cutoff, outcome_verification.event_time) and \
                        not any(at >= start and all(w in line for w in words) for start, words in wanted):
                    gone.write(line)
                    if runs and runs[-1][1] == at:
                        runs[-1][1] = end
                    else:
                        runs.append([at, end])
                else:
                    kept.write(line)
                at = end
            out = {"bytes": st.st_size, "archived": sum(b - a for a, b in runs)}
            if dry:
                return out
            if not runs:
                atomic_file.write_text(note, json.dumps({"from": here, "to": here, "runs": [], "month": month}), mode=0o600)
                return out
            gone.close()
            with outcome_verification.transaction(skip_busy=True) as data:
                if data is None:
                    return {"bytes": st.st_size, "skipped": "outcome store busy"}
                fcntl.flock(src, fcntl.LOCK_EX)  # orchestrator_log._append writes under a shared one
                if [os.stat(log).st_ino, os.stat(log).st_dev] != here:
                    return {"bytes": st.st_size, "skipped": "the log was replaced"}
                src.seek(at)
                shutil.copyfileobj(src, kept)
                kept.flush()
                os.fsync(kept.fileno())
                new = os.fstat(kept.fileno())
                cut = {"from": here, "to": [new.st_ino, new.st_dev], "runs": runs, "month": month}
                moved = _move_positions(data, log, cut)
                _check_positions(data, log, cut["to"], tmp)  # raises, and then nothing has changed
                with open(archive_dir(AGENTS) / f"orchestrator-log-{month}.gz", "ab") as dst, open(away, "rb") as part:
                    shutil.copyfileobj(part, dst)
                os.chmod(dst.name, 0o600)
                atomic_file.write_text(note, json.dumps(cut), mode=0o600)
                shutil.copymode(log, tmp)
                os.replace(tmp, log)
        out.update(left=new.st_size, moved=moved)
    finally:
        for f in (tmp, away):
            Path(f).unlink(missing_ok=True)
    with contextlib.suppress(Exception):  # the count for the landing's check; the cut stands without it
        orchestrator_log._append([dict(t="event-log-cut", epoch=now(), left_mb=round(out["left"] / 1e6, 1),
                                       archived_mb=round(out["archived"] / 1e6, 1), moved=moved)], str(log))
    return out


SHOWN_CAP = 16 * 1024 * 1024  # below this the file is left alone
SHOWN_TEXT_D = 7              # bin/ask_audit.py reads asks of the last 7 days, so an older verdict is not given again
SHOWN_WINDOW_D = 14           # bin/ask_score.py score looks back 14 days


def cut_shown(dry: bool = False) -> dict:
    """What each verdict on an open ask rested on, at most once a day. bin/ask_score.py mark saves a wrong verdict as a case
    from the newest row of its ask, so that row keeps every text for 7 days. From older rows it reads the verdict, its times and
    the time of each named proof, so those stay; the copied texts go, their sources are the chats, pull requests and commits.
    Rows older than 14 days move to the archive."""
    path = AGENTS / "state" / "auditor" / "shown.jsonl"
    note = path.with_name(path.name + ".cut")
    if not path.is_file():
        return {}
    size = path.stat().st_size
    if size <= SHOWN_CAP or note.exists() and _recent(note, DAY):
        return {"bytes": size}
    with open(path.with_name("ask-runs.lock"), "w") as lock, open(path, "rb") as src:  # a run of the check holds this lock
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"bytes": size, "skipped": "the check on open asks is at work"}
        rows, newest, at = [], {}, 0  # rows: [time, where it starts and ends, its short form or None when it cannot be read]
        for line in src:
            if not line.endswith(b"\n"):
                break  # still being written: it goes over with the rest, below
            end = at + len(line)
            try:
                row = json.loads(line)
                if "again" in row:  # the same verdict once more: the row it repeats is as fresh as this one
                    rows.append([row["at"], at, end, line])
                    if row["again"] in newest:
                        rows[newest[row["again"]]][0] = row["at"]
                else:
                    ask, named = row["ask"], set(row["ask"]["proof"])
                    short = {"at": row["at"], "until": row["until"], "ask": {k: ask[k] for k in ("key", "state", "proof")},
                             "docs": [{"id": d["id"], "t": d["t"]} for d in row["docs"] if d["id"] in named]}
                    newest[ask["key"]] = len(rows)
                    rows.append([row["at"], at, end, json.dumps(short, ensure_ascii=False).encode() + b"\n"])
            except (ValueError, KeyError, TypeError):
                rows.append([now(), at, end, None])  # never drop what cannot be read
            at = end
        whole, t = set(newest.values()), now()
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        old = []
        try:
            with os.fdopen(fd, "wb") as kept:
                for i, (made, start, end, short) in enumerate(rows):
                    if short is not None and t - made > SHOWN_WINDOW_D * DAY:
                        old.append(short)
                    elif short is None or i in whole and t - made <= SHOWN_TEXT_D * DAY:
                        src.seek(start)
                        kept.write(src.read(end - start))
                    else:
                        kept.write(short)
                src.seek(at)
                shutil.copyfileobj(src, kept)  # a run started by hand takes no lock and may have added a row
                left = kept.tell()
            if not dry:
                if old:
                    archive_append(AGENTS, "shown", b"".join(old).decode())
                os.replace(tmp, path)
                note.touch()
        finally:
            Path(tmp).unlink(missing_ok=True)
    if not dry:
        with contextlib.suppress(Exception):  # the count for the landing's check; the cut stands without it
            import orchestrator_log
            orchestrator_log._append([dict(t="shown-proof-cut", at=t, left_mb=round(left / 1e6, 1), was_mb=round(size / 1e6, 1))],
                                     orchestrator_log.log_path())
    return {"bytes": size, "left": left, "archived_rows": len(old)}


def _is_old_journal(line: bytes, names: dict, empty_pick, cutoff: float, event_time) -> bool:
    pick = line.startswith(b'{"t": "rebalance-decision"') and empty_pick.match(line.decode("utf-8", "replace"))
    if not pick and not any(n in line for n in names.values()):
        return False
    try:
        row = json.loads(line)
    except ValueError:
        return False  # never drop what cannot be read
    if not isinstance(row, dict) or not pick and row.get("t") not in names:
        return False
    at = event_time(row)
    return at is not None and at < cutoff


def _check_positions(records: dict, log: Path, at: list, new: str) -> None:
    """Every moved position starts a row of the new file, as each reader demands. A wrong one stops the cut."""
    with open(new, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        for row in records.values():
            for part in _log_records(row, log, at):
                f.seek(max(0, part["offset"] - 1))
                if part["offset"] > size or part["offset"] and f.read(1) != b"\n":
                    raise ValueError(f"record {row['id']} would lose its place in the event log")


# ------------------------------------------------------------------ obligations.jsonl
OBLIGATION_WINDOW_D = 14


def compact_obligations(root: Path, dry: bool = False) -> dict:
    path = root / ".context" / "obligations.jsonl"
    if not path.is_file():
        return {}
    ob = _load("_obligations", "obligations.py")
    import record_sync
    if record_sync.is_shared(root):  # the database keeps every line, only what a reader needs stays in the read buffer
        return {"trimmed": 0 if dry else record_sync.trim(root, "obligations")}
    before = path.stat().st_size
    with ob.store_lock(root):  # the lock store_add appends under, so no row lands mid-rewrite
        lines = record_sync.lines(root, "obligations")
        items, overrides = ob.store_state(root)
        if not items and any(record_sync.row_of(line) for line in lines):
            return {"bytes": before, "archived": 0, "skipped": "the record gave no row"}  # an empty reading would archive what is open
        open_before = {k: o["state"] for k, o in items.items() if o["state"] in ("open", "blocked")}
        out, gone = _split(lines, items, overrides, now())
        if not gone:
            return {"bytes": before, "archived": 0}
        probe = Path(tempfile.mkdtemp(prefix=".obligations-probe.", dir=str(root / ".context")))  # own name
        (probe / ".context").mkdir()
        (probe / ".context" / "obligations.jsonl").write_text("".join(x + "\n" for x in out), encoding="utf-8")
        after_items, _ = ob.store_state(probe)
        shutil.rmtree(probe, ignore_errors=True)
        if {k: o["state"] for k, o in after_items.items() if o["state"] in ("open", "blocked")} != open_before:
            return {"bytes": before, "archived": 0, "skipped": "replay differs"}
        if not dry:
            archive_append(root, "obligations", "".join(x + "\n" for x in gone))
            atomic_file.write_text(path, "".join(x + "\n" for x in out), encoding="utf-8")
        return {"bytes": before, "archived": len(gone), "kept": len(out)}


def _split(lines, items, overrides, t):
    """(lines that stay, lines for the archive): older than the window, and about nothing that is still open."""
    out, gone = [], []
    live = {k for k, o in items.items() if o["state"] in ("open", "blocked")}
    live |= {"#" + str(items[k].get("pr")) for k in live if items[k].get("pr")}
    live |= {k for k, item in items.items() if item.get("source") == "symptom"}
    live |= {r["id"] for r in overrides.values() if r.get("t") == "answer"}
    live |= overrides_kept(overrides, t)
    # an ask read from the intent ledger has no row of its own: without its close it is open again
    live |= {k for k, r in overrides.items() if r.get("t") == "close" and k.startswith("ask-")}
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            out.append(line)  # never drop what cannot be read
            continue
        old = t - float(r.get("ts") or t) > OBLIGATION_WINDOW_D * DAY
        if old and str(r.get("id", "")) not in live:
            gone.append(line)
        else:
            out.append(line)
    return out, gone


def obligations_kept(root, rows):
    """Of [(machine, line)] in the order written what a reader needs: the same rule as the compaction."""
    ob = _load("_obligations", "obligations.py")
    items, overrides = ob.state_of(ob.placed([(machine, json.loads(line)) for machine, line in rows]), ob.record_sync.kept_reports(root))
    stays = set(_split([line for _, line in rows], items, overrides, now())[0])
    return [row for row in rows if row[1] in stays]


def overrides_kept(overrides: dict, t: float) -> set:
    """Close/block rows of the window still apply in collect() (to ledger threads, orders, scheduled tasks)."""
    return {k for k, r in overrides.items() if t - float(r.get("ts") or t) <= OBLIGATION_WINDOW_D * DAY}


# ------------------------------------------------------------------ transcript indexes
TYPED_IDLE_D = 1
# bin/pr_status.py reads this fold from every transcript of the last 45 days for each status answer. Deleting it after
# a week made each answer rebuild about 500 of them inside its 120 s and report them unread (t=pr-status-qa,
# 21-22 Dec 2026). All of them together hold under 4 MiB.
KEPT_FOLD = "pr-turns"


def index_dirs() -> list:
    """Every transcript index on this machine: <projects>/<project>/<session>/index (bin/transcript_index.py)."""
    found = []
    projects = Path(os.environ.get("AGENT_CLAUDE_PROJECTS") or HOME / ".claude" / "projects")  # tests: a temp dir
    for d in projects.glob("*/*/index") if projects.is_dir() else []:
        if d.is_dir() and not d.is_symlink():
            found.append(d)
    return found


def compact_transcript_indexes(dry: bool = False) -> dict:
    """Archive each idle session's typed-message stream (gzip, replaced when the stream grew) and delete the
    rebuildable files of sessions idle SCRATCH_IDLE_D days. The typed stream itself is never deleted here, nor the
    KEPT_FOLD files of a transcript that still exists."""
    out = {"typed_archived": 0, "caches_removed": 0, "bytes": 0}
    dest_root = ARCHIVE / "typed"
    for d in index_dirs():
        session = d.parent
        transcript = session.parent / f"{session.name}.jsonl"
        try:
            idle = now() - (transcript.stat().st_mtime if transcript.exists() else d.stat().st_mtime)
        except OSError:
            continue
        typed = d / "typed.typed"
        if typed.is_file() and idle >= TYPED_IDLE_D * DAY:
            dest = dest_root / session.parent.name / f"{session.name}.typed.jsonl.gz"
            if not dest.exists() or dest.stat().st_mtime < typed.stat().st_mtime:
                out["typed_archived"] += 1
                if not dry:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with atomic_file.replacing(dest, mode=0o600) as tmp, open(typed, "rb") as src, \
                            gzip.open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        if idle >= SCRATCH_IDLE_D * DAY:
            for f in d.iterdir():
                if f.name == "typed.typed" or not f.is_file():
                    continue
                if f.name.endswith(".lock") or f.name.startswith(KEPT_FOLD + ".") and transcript.exists():
                    continue
                out["caches_removed"] += 1
                out["bytes"] += f.stat().st_size
                if not dry:
                    f.unlink()
    return out


# ------------------------------------------------------------------ measure, compact, log
def measure(root: Path) -> dict:
    ctx = root / ".context"
    def size(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:
            return 0
    plans = list(ctx.glob("*-plan.md")) if ctx.is_dir() else []
    out = {"root": str(root),
           "intent_ledger": size(ctx / "intent-ledger.md"),
           "decisions": size(ctx / "decisions.jsonl"),
           "obligations": size(ctx / "obligations.jsonl"),
           "plans": sum(size(p) for p in plans), "plan_files": len(plans),
           "session_ledgers": sum(size(p) for p in ctx.glob("intent-ledger.*.md")) if ctx.is_dir() else 0}
    try:
        dl = _load("_decision_ledger", "decision_ledger.py")
        ready = dl.ready(root)
        out["decision_prompt_bytes_full"] = len(dl.surface_text(ready).encode())
        out["decision_prompt_bytes"] = len(dl.prompt_text(root, ready).encode())  # what the next prompt prints
    except Exception:
        pass
    return out


def compact(root: Path, cwds="snapshot", dry: bool = False, machine_wide: bool = False) -> dict:
    root = Path(os.path.realpath(root))
    if cwds == "snapshot":
        cwds = _reaper().cwd_snapshot()
    report = {"at": dt.datetime.fromtimestamp(now()).isoformat(timespec="seconds"), "dry": dry,
              "before": measure(root)}
    for name, fn in (("ledger", lambda: compact_ledger(root, dry)),
                     ("decisions", lambda: compact_decisions(root, dry)),
                     ("plans", lambda: compact_plans(root, dry)),
                     ("obligations", lambda: compact_obligations(root, dry)),
                     ("caches", lambda: prune_caches(root, cwds, dry))):
        try:
            report[name] = fn()
        except Exception as e:  # one step's failure never stops the others
            report[name] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    if machine_wide:
        try:
            report["machine"] = machine(cwds, dry)
        except Exception as e:
            report["machine"] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    report["after"] = measure(root)
    if not dry:
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG, "a") as f:  # counts and sizes only, never ledger text
                f.write(json.dumps({k: report[k] for k in ("at", "before", "after")}) + "\n")
        except OSError:
            pass
    return report


def main(argv: list) -> int:
    if not argv or argv[0] not in ("measure", "compact"):
        print(__doc__)
        return 2
    root = Path(argv[argv.index("--root") + 1]) if "--root" in argv else Path.cwd()
    if argv[0] == "measure":
        print(json.dumps(measure(root), indent=2))
        return 0
    print(json.dumps(compact(root, dry="--dry-run" in argv, machine_wide="--machine" in argv), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
