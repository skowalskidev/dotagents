#!/usr/bin/env python3
"""The config has ONE publisher: the home machine. Other eligible machines may draft and test isolated
config-update branches without pushing. They keep pulling the public live repo,
and the home machine pulls each remote session's learning evidence back over SSH at its end-of-session learning.

  config_home.py is-home         exit 0 on the home machine, 1 elsewhere (prints why)
  config_home.py lockdown        on a non-home machine: disable pushing ~/.agents (`git remote set-url --push origin no_push`)
  config_home.py pull --host <ssh alias> [--days 7] [--remote-agents ~/.agents] [--remote-claude ~/.claude]
                                 home only: copy the remote's learning evidence (session-learning records, intent ledgers,
                                 state ledgers, transcripts newer than --days) into state/remote-evidence/<host>/; read-only
                                 on the remote, no push from it, no daemon
  config_home.py has-evidence --host <alias> --session <sid>
                                 exit 0 once that remote session's evidence is on this machine; nothing of the
                                 session (worktree, branch, Herdr space) is removed on the remote before it

Home: identity.local.json `configHomeHost` equals this machine's short hostname; with no such key, the one
macOS machine is home (remote agent machines are Linux). Why one publisher and pull: OpenGitOps (state is pulled by
an agent, never pushed in) and the Prometheus FAQ (pulling keeps a misbehaving client from writing).
"""
import argparse
import json
import os
import socket
import shlex
import subprocess
import sys
from pathlib import Path
import machine_allocator
import machine_copy

AGENT_HOME = Path(os.environ.get("AGENT_HOME", str(Path.home() / ".agents")))
REFUSAL = "config lands only on the home machine"
# Evidence a remote session leaves for the learning, relative to the remote's ~/.agents and ~/.claude.
AGENT_EVIDENCE = ("state/session-learning", ".intent-ledger", "state/finish-line-verdicts.jsonl",
                  "state/orchestrator-log.jsonl", "state/kpi-history.jsonl", "state/outcomes.json",
                  "state/outcome-lessons.md")


def identity() -> dict:
    path = Path(os.environ.get("AGENT_IDENTITY_FILE") or AGENT_HOME / "identity.local.json")
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def short_host() -> str:
    return socket.gethostname().split(".")[0].lower()


def is_home(ident: dict = None, host: str = None, platform: str = None) -> tuple:
    """(home, reason)."""
    ident = identity() if ident is None else ident
    host = (host or short_host()).lower()
    want = str(ident.get("configHomeHost") or "").split(".")[0].lower()
    if want:
        return (host == want, f"configHomeHost is {want}, this machine is {host}")
    platform = platform or sys.platform
    return (platform == "darwin", f"no configHomeHost; the macOS machine is home, this is {platform}")


def others() -> dict:
    """{name: why no background pass may ask it now, or ""} of the other machines, on the home machine; elsewhere none."""
    if not is_home()[0]:
        return {}
    asleep = machine_allocator.left_alone()
    names = [m.get("herdr") or m["name"] for m in machine_allocator.read_registry().get("machines", []) if not m.get("local")]
    return {name: asleep.get(name, "") for name in names}


def lockdown(repo: Path = AGENT_HOME) -> str:
    home, why = is_home()
    if home:
        raise SystemExit(f"this is the home machine ({why}); it keeps its push URL")
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "--push", "origin", "no_push"], check=True)
    return "pushing ~/.agents is disabled here (push URL no_push); " + REFUSAL


def _remote_files(host: str, root: str, rels: tuple, days: float, transport=None) -> list:
    """Paths under root that exist on the host: whole evidence dirs and files, plus transcripts newer than days."""
    find = ("cd %s 2>/dev/null && { for p in %s; do [ -e \"$p\" ] && find \"$p\" -type f; done; "
            "[ -d projects ] && find projects -name '*.jsonl' -mtime -%d; true; }"
            % (root, " ".join(rels), max(1, int(days))))
    cmd = ["sh", "-c", find] if host == "local" else list(transport or machine_allocator.ssh_argv(host)) + [find]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise SystemExit(f"listing evidence on {host} failed: {p.stderr.strip()[:200]}")
    return [line for line in p.stdout.splitlines() if line.strip()]


# Lists interactive Codex sessions under ~/.codex/sessions written in the last N days. Exec and subagent
# sessions (workers; nothing Simon typed) are left on the machine: they are ~95% of the files and bytes.
CODEX_LIST = r"""import json, os, sys, time
root = os.path.expanduser(sys.argv[2])
cut = time.time() - float(sys.argv[1]) * 86400
for d, _, names in os.walk(os.path.join(root, "sessions")):
    for n in names:
        p = os.path.join(d, n)
        if not n.endswith(".jsonl") or os.path.getmtime(p) < cut:
            continue
        try:
            meta = json.loads(open(p, errors="replace").readline()).get("payload") or {}
        except ValueError:
            continue
        src = meta.get("source")
        if meta.get("originator") == "codex_exec" or (isinstance(src, dict) and src.get("subagent")):
            continue
        print(os.path.relpath(p, root))
"""


def _remote_codex_files(host: str, root: str, days: float, transport=None) -> list:
    n = str(max(1, int(days)))
    cmd = [sys.executable, "-c", CODEX_LIST, n, root]
    if host != "local":
        cmd = list(transport or machine_allocator.ssh_argv(host)) + [f"python3 - {n} {shlex.quote(root)}"]
    p = subprocess.run(cmd, input=None if host == "local" else CODEX_LIST, capture_output=True, text=True,
                       timeout=120)
    if p.returncode:
        raise SystemExit(f"listing Codex sessions on {host} failed: {p.stderr.strip()[:200]}")
    return [line for line in p.stdout.splitlines() if line.strip()]


def pull(host: str, days: float = 7, remote_agents: str = "~/.agents", remote_claude: str = "~/.claude",
         dest_root: Path = None, remote_codex: str = "~/.codex") -> dict:
    home, why = is_home()
    if not home:
        raise SystemExit(f"{REFUSAL}: pull runs there ({why})")
    dest_root = dest_root or AGENT_HOME / "state" / "remote-evidence" / host
    transport = tuple(machine_allocator.ssh_argv(host)) if host != 'local' else None
    limit = machine_copy.ours(host).get("copy_kb_s") if transport else None
    copied = {}
    for root, rels, sub in ((remote_agents, AGENT_EVIDENCE, "agents"), (remote_claude, (), "claude"),
                            (remote_codex, None, "codex")):
        files = (_remote_codex_files(host, root, days, transport=transport) if rels is None
                 else _remote_files(host, root, rels, days, transport=transport))
        if not files:
            copied[sub] = 0
            continue
        dest = dest_root / sub
        dest.mkdir(parents=True, exist_ok=True)
        src = (os.path.expanduser(root) if transport is None else f"{transport[-1]}:{root}") + "/"
        listing = subprocess.run(machine_copy.command([src], str(dest) + "/", transport, limit, ["--files-from=-"]),
                                 input="\n".join(files) + "\n", capture_output=True, text=True, timeout=600)
        if listing.returncode:
            raise SystemExit(f"rsync from {host} failed: {listing.stderr.strip()[:200]}")
        copied[sub] = len(files)
    return {"host": host, "dest": str(dest_root), "files": copied}


def has_evidence(host: str, session: str, dest_root: Path = None) -> bool:
    """True when the pulled evidence for `session` is here: its learning record or its transcript."""
    dest_root = dest_root or AGENT_HOME / "state" / "remote-evidence" / host
    record = dest_root / "agents" / "state" / "session-learning" / f"{session}.json"
    return record.exists() or any((dest_root / "claude" / "projects").glob(f"*/{session}.jsonl*"))


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("is-home")
    sub.add_parser("lockdown")
    p = sub.add_parser("pull")
    p.add_argument("--host", required=True, help="ssh alias of the remote machine ('local' reads this machine, for tests)")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--remote-agents", default="~/.agents")
    p.add_argument("--remote-claude", default="~/.claude")
    e = sub.add_parser("has-evidence")
    e.add_argument("--host", required=True)
    e.add_argument("--session", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "has-evidence":
        ok = has_evidence(a.host, a.session)
        print(("evidence here for " if ok else "NO evidence here yet for ") + a.session + "; "
              + ("cleanup may proceed" if ok else "pull first, clean up after"))
        return 0 if ok else 1
    if a.cmd == "is-home":
        home, why = is_home()
        print(("home: " if home else "not home: ") + why)
        return 0 if home else 1
    if a.cmd == "lockdown":
        print(lockdown())
        return 0
    print(json.dumps(pull(a.host, a.days, a.remote_agents, a.remote_claude), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
