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
  1. intent ledger: entries past their window move to the archive. Windows: an ask of a session with an
     end-of-session learning record 3 days, of an unlearned session 14 days; peer, reconcile, pivot, plan,
     sources, learning and design notes 3 days, always keeping the newest of each kind; receipts and gates
     14 days. Over CAP_BYTES, a second pass uses 1 day for everything but unlearned asks, receipts and gates.
     Coverage verdicts are copied out first (bin/session_learning.py record-ledger).
  2. per-session ledgers (intent-ledger.<sid>.md, written when the lock was contended) of a learned session idle
     a day: appended to the archive, then removed.
  3. decisions.jsonl: keeps the signed lines of every decision still pending or queued, finish-line decisions
     executed in the last 14 days (bin/decision_ledger.py followup_for reads them), holds and cancels of the last
     7 days, and everything from the last 24 h; replay() of the kept file must equal the old one for every kept
     id or nothing is written.
  4. plans: in the active plan, done dashboard sections move to the archive (revision-checked update); a plan
     untouched for 3 days, with its dashboard files, moves to the archive whole.
  5. generated caches under .context (Xcode derived data, node_modules, .next) idle 24 h with no process cwd in
     their parent folder: deleted.
Machine-wide (`compact --machine`, once per run): expired haiku-judge cache files (past their own TTL),
logs over LOG_CAP rotated to gzip (4 kept), remote-evidence copies past 14 days, and Claude Code scratch dirs
of sessions idle 48 h with no process inside.
Never: a git worktree, a tracked file, a file whose lock is held, a running process's folder.

Wired: bin/session-reaper.py sweep calls compact() on every repo sweep (SessionStart, SessionEnd, a PR merge or
close, hourly at most), on every machine, the remote ones through its merge trigger. No cron, no daemon.
CLI: measure [--root DIR] | compact [--root DIR] [--machine] [--dry-run]
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))

HOME = Path(os.path.expanduser("~"))
AGENTS = Path(os.environ.get("AGENT_HOME") or HOME / ".agents")
ARCHIVE = Path(os.environ.get("AGENT_STATE_ARCHIVE") or AGENTS / "state" / "ledger-archive")
LOG = AGENTS / "logs" / "state-retention.jsonl"
DAY = 86400
CAP_BYTES = 1024 * 1024          # SLO: active intent ledger at most 1 MiB once only protected entries remain
PLAN_CAP_BYTES = 64 * 1024       # SLO: active plan at most 64 KiB
DECISIONS_CAP_BYTES = 32 * 1024  # SLO: decisions.jsonl at most 32 KiB
LOG_CAP = 4 * 1024 * 1024
LOG_KEEP = 4
WINDOW_D = {"ask": 3, "ask-unlearned": 14, "receipt": 14, "gate": 14}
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
            if f and set(bare.strip()) <= {f.group(1)[0]}:
                fence = f.group(1)
        if cur is None:
            pre.append(line)
        else:
            cur["text"] += line
    return "".join(pre), entries


def _covered(sid: str, cache: dict) -> bool:
    if sid not in cache:
        try:
            import session_learning
            cache[sid] = bool(sid) and sid != "unknown" and session_learning.covered(sid)
        except Exception:
            cache[sid] = False
    return cache[sid]


def ledger_keep(entries: list, tight: bool, cache: dict) -> list:
    """A keep flag per entry. The newest entry of each non-ask kind always stays."""
    t, newest = now(), {}
    for i, e in enumerate(entries):
        if e["kind"] not in ("ask",):
            newest[e["kind"]] = i
    keep = []
    for i, e in enumerate(entries):
        if e["kind"] == "ask":
            key = "ask" if _covered(e["sid"], cache) else "ask-unlearned"
        else:
            key = e["kind"]
        days = WINDOW_D.get(key, DEFAULT_WINDOW_D)
        if tight and key not in ("ask-unlearned", "receipt", "gate"):
            days = TIGHT_WINDOW_D
        keep.append(newest.get(e["kind"]) == i or t - e["ts"] < days * DAY)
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
        except Exception:
            pass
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
            tmp = path.with_name(".intent-ledger.md.compact")
            tmp.write_text(kept_text)
            os.replace(tmp, path)
        return {"bytes": before, "after": len(kept_text.encode()), "archived": len(gone), "kept": sum(keep)}
    finally:
        _unlock(path)


def compact_session_ledgers(root: Path, dry: bool = False) -> int:
    n, cache = 0, {}
    for p in (root / ".context").glob("intent-ledger.*.md"):
        sid = p.name[len("intent-ledger."):-len(".md")]
        if now() - p.stat().st_mtime < DAY or not _covered(sid, cache):
            continue
        if not dry:
            archive_append(root, "intent-ledger", p.read_text(errors="replace"))
            p.unlink()
        n += 1
    return n


# ------------------------------------------------------------------ decisions.jsonl
def compact_decisions(root: Path, dry: bool = False) -> dict:
    path = root / ".context" / "decisions.jsonl"
    if not path.is_file():
        return {}
    dl = _load("_decision_ledger", "decision_ledger.py")
    before = path.stat().st_size
    if _locked(path):
        return {"skipped": "locked", "bytes": before}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        state = dl.replay(root)
        t = now()
        keep_ids = set()
        for d in state.values():
            age = t - _stamp(str(d.get("ts", "")))
            if (d["status"] in ("pending", "queued") or age < DAY
                    or (d.get("kind") == "finish-line" and d["status"] == "executed" and age < 14 * DAY)
                    or (d["action"] in ("hold", "cancel") and age < 7 * DAY)):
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
            if (recent or e.get("id") in keep_ids
                    or (e.get("t") in ("queued", "executed", "ejected") and str(e.get("pr", "")) in kept_prs)):
                out.append(line)
            else:
                gone.append(line)
        if not gone:
            return {"bytes": before, "archived": 0}
        tmp = path.with_name(".decisions.jsonl.compact")
        tmp.write_text("".join(x + "\n" for x in out), encoding="utf-8")
        probe = tmp.with_name(".decisions-probe")
        probe.mkdir(exist_ok=True)
        (probe / ".context").mkdir(exist_ok=True)
        os.replace(tmp, probe / ".context" / "decisions.jsonl")
        after = dl.replay(probe)
        same = all(after.get(i, {}).get("status") == state[i]["status"] and after.get(i, {}).get("pr") == state[i]["pr"]
                   for i in keep_ids)
        if not same or dry:
            shutil.rmtree(probe, ignore_errors=True)
            return {"bytes": before, "archived": 0 if not same else len(gone), "refused": not same, "dry": dry}
        if path.stat().st_size != before:  # a hook appended meanwhile (it takes no lock): retry next sweep
            shutil.rmtree(probe, ignore_errors=True)
            return {"bytes": before, "archived": 0, "skipped": "appended during compaction"}
        archive_append(root, "decisions", "".join(x + "\n" for x in gone))
        os.replace(probe / ".context" / "decisions.jsonl", path)
        shutil.rmtree(probe, ignore_errors=True)
        return {"bytes": before, "after": path.stat().st_size, "archived": len(gone), "kept": len(out)}
    finally:
        _unlock(path)


# ------------------------------------------------------------------ plans and dashboards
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
            idle = now() - plan.stat().st_mtime
            siblings = [wd.canonical_dashboard_path(plan), wd.runtime_receipt_path(plan)]
            if idle > 3 * DAY:
                if not dry:
                    dest = archive_dir(root) / "plans"
                    dest.mkdir(exist_ok=True)
                    for f in [plan, *siblings]:
                        if f.exists():
                            shutil.move(str(f), str(dest / f.name))
                report["archived_plans"].append(plan.name)
                continue
            _, _, state = wd.read_plan(plan)
            # A done section that carries files (links, before/target/current images) stays: the export refuses
            # an unreferenced mockup, and after-run-analysis must stay (workflow-dashboard.py update).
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
            wd.export_dashboard(plan)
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
    """True when the folder or any direct child changed within `seconds` (cheap: no recursive walk)."""
    try:
        stamps = [path.stat().st_mtime] + [c.stat().st_mtime for c in path.iterdir()]
    except OSError:
        return True
    return now() - max(stamps) < seconds


def generated_caches(ctx: Path, depth: int = 5) -> list:
    found = []
    def walk(d: Path, level: int):
        try:
            children = [c for c in d.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            return
        for c in children:
            if c.name in GENERATED:
                found.append(c)
            elif level < depth and not (c / ".git").exists():  # a nested worktree is the reaper's, never ours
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
    ctx = root / ".context"
    out = {"removed": [], "bytes": 0}
    if not ctx.is_dir():
        return out
    for c in generated_caches(ctx):
        if _recent(c, DAY) or _busy(c.parent, cwds):
            continue
        size = _du(c)
        if not dry:
            shutil.rmtree(c, ignore_errors=True)
        out["removed"].append(str(c.relative_to(ctx)))
        out["bytes"] += size
    return out


def machine(cwds, dry: bool = False) -> dict:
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
        stamp = dt.datetime.fromtimestamp(now()).strftime("%Y%m%d%H%M")
        moved = f.with_name(f".{f.name}.rotating")
        os.replace(f, moved)  # writers append by path, so the next line opens a fresh file
        with open(moved, "rb") as src, gzip.open(dest / f"{f.stem}-{stamp}.jsonl.gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
        moved.unlink()
        for old in sorted(dest.glob(f"{f.stem}-*.jsonl.gz"))[:-LOG_KEEP]:
            old.unlink()
    out["logs_rotated"] = rotated
    ev = AGENTS / "state" / "remote-evidence"
    old_ev = [d for d in ev.glob("*") if d.is_dir() and not _recent(d, 14 * DAY)] if ev.is_dir() else []
    if not dry:
        for d in old_ev:
            shutil.rmtree(d, ignore_errors=True)
    out["remote_evidence_removed"] = [d.name for d in old_ev]
    out["scratch"] = prune_scratch(cwds, dry)
    return out


def scratch_roots() -> list:
    uid = os.getuid()
    given = os.environ.get("AGENT_SCRATCH_ROOTS")  # tests point this at a temp dir; "" disables
    paths = given.split(os.pathsep) if given is not None else (f"/private/tmp/claude-{uid}", f"/tmp/claude-{uid}")
    roots = {Path(p) for p in paths if p and Path(p).is_dir()}
    return sorted({Path(os.path.realpath(r)) for r in roots})


def prune_scratch(cwds, dry: bool = False) -> dict:
    """Claude Code's per-session temp dirs (<tmp>/claude-<uid>/<project>/<session>/ and s/<n>/) of sessions idle
    48 h with no process inside. The session's transcript, not the temp dir, decides idleness when it exists."""
    out = {"removed": 0, "bytes": 0}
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
                if idle < 2 * DAY or _busy(d, cwds):
                    continue
                out["bytes"] += _du(d)
                out["removed"] += 1
                if not dry:
                    shutil.rmtree(d, ignore_errors=True)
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
           "plans": sum(size(p) for p in plans), "plan_files": len(plans),
           "dashboards": sum(size(p) for p in ctx.glob("*-dashboard.html")) if ctx.is_dir() else 0,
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
                     ("session_ledgers", lambda: compact_session_ledgers(root, dry)),
                     ("decisions", lambda: compact_decisions(root, dry)),
                     ("plans", lambda: compact_plans(root, dry)),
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
