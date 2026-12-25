#!/usr/bin/env python3
"""Tests for bin/config_home.py: one home lander, the remote locks pushing, and the home machine pulls a remote
session's learning evidence read-only (a 'local' host stands in for ssh)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import shlex
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("ch", Path(__file__).with_name("config_home.py"))
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


check(ch.is_home({"configHomeHost": "mac"}, host="mac")[0], "the named home host was not home")
check(not ch.is_home({"configHomeHost": "mac.local"}, host="box")[0], "another host counted as home")
check(ch.is_home({}, host="x", platform="darwin")[0], "with no key, the Mac was not home")
check(not ch.is_home({}, host="x", platform="linux")[0], "with no key, a Linux box counted as home")

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    ident = tmp / "identity.json"
    os.environ["AGENT_IDENTITY_FILE"] = str(ident)
    ident.write_text(json.dumps({"configHomeHost": ch.short_host()}))
    remote_agents, remote_claude = tmp / "r-agents", tmp / "r-claude"
    (remote_agents / "state" / "session-learning").mkdir(parents=True)
    (remote_agents / "state" / "session-learning" / "s1.json").write_text('{"verdict": "queued"}')
    (remote_agents / ".intent-ledger").mkdir()
    (remote_agents / ".intent-ledger" / "task.md").write_text("ask")
    (remote_agents / "state" / "secret-key").write_text("never pulled")
    (remote_agents / "state" / "outcomes.json").write_text("{}")
    (remote_claude / "projects" / "p").mkdir(parents=True)
    (remote_claude / "projects" / "p" / "s1.jsonl").write_text("{}\n")
    remote_codex = tmp / "r-codex"
    day = remote_codex / "sessions" / "2026" / "12" / "05"
    day.mkdir(parents=True)
    (day / "rollout-typed.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"originator": "codex_tui"}}) + "\n")
    (day / "rollout-exec.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"originator": "codex_exec"}}) + "\n")
    dest = tmp / "evidence"
    got = ch.pull("local", 7, str(remote_agents), str(remote_claude), dest_root=dest, remote_codex=str(remote_codex))
    check(got["files"] == {"agents": 3, "claude": 1, "codex": 1}, f"pull copied {got['files']}")
    check((dest / "codex" / "sessions" / "2026" / "12" / "05" / "rollout-typed.jsonl").exists()
          and not (dest / "codex" / "sessions" / "2026" / "12" / "05" / "rollout-exec.jsonl").exists(),
          "interactive Codex session not pulled, or an exec worker session pulled")
    check((dest / "agents" / "state" / "session-learning" / "s1.json").exists()
          and (dest / "agents" / ".intent-ledger" / "task.md").exists()
          and (dest / "claude" / "projects" / "p" / "s1.jsonl").exists(), "evidence did not land")
    check((dest / "agents" / "state" / "outcomes.json").exists(), "outcome proof history was not pulled")
    check(not (dest / "agents" / "state" / "secret-key").exists(), "a file outside the evidence list was pulled")
    check((remote_agents / ".intent-ledger" / "task.md").read_text() == "ask", "the pull changed the remote")
    check(ch.has_evidence("local", "s1", dest), "pulled evidence for s1 was not found")
    check(not ch.has_evidence("local", "s2", dest), "a session never pulled counted as having evidence")
    (dest / "claude" / "projects" / "p" / "s3.jsonl.gz").write_bytes(b"packed")
    check(ch.has_evidence("local", "s3", dest), "a packed transcript no longer counted as evidence")

    trust = tmp / 'known-hosts'
    trust.write_text('fixture trusted public key\n')
    trust.chmod(0o600)
    box = {'name':'worker', 'ssh':'fixture@worker.tail.example', 'ssh_options':{
        'HostKeyAlias':'worker', 'UserKnownHostsFile':str(trust), 'Port':'2222'}}
    expected_transport = ch.machine_allocator.ssh_argv(box)
    def remote_transport(argv, **kwargs):
        return subprocess.CompletedProcess(argv,0,'evidence.json\n' if argv[0]=='ssh' else '','')
    with patch.object(ch.machine_allocator, 'read_registry', return_value={'machines':[box]}), \
         patch.object(ch.machine_allocator, 'ssh_argv', wraps=ch.machine_allocator.ssh_argv) as resolve, \
         patch.object(ch.subprocess, 'run', side_effect=remote_transport) as copy:
        got = ch.pull('worker', dest_root=tmp/'remote-copy')
        check(resolve.call_count == 1, 'one evidence pull must resolve its trusted route only once')
        transfers = [call for call in copy.call_args_list if call.args[0][0]=='rsync']
        listings = [call for call in copy.call_args_list if call.args[0][0]=='ssh']
        check(len(transfers)==len(listings)==3, 'remote evidence listing/copying did not cover every nonempty family')
        check(all(call.args[0][:-1] == expected_transport for call in listings), 'evidence listing lost the resolved transport')
        for call in transfers:
            argv = call.args[0]
            check('-e' in argv and shlex.split(argv[argv.index('-e')+1]) == expected_transport[:-1],
                  'remote rsync dropped validated SSH options or mandatory strict/noninteractive settings')
            check(argv[-2].startswith(box['ssh']+':'), 'rsync used the unresolved registry name')

    try:
        ch.lockdown(tmp)
        failures.append("lockdown ran on the home machine")
    except SystemExit:
        pass
    ident.write_text(json.dumps({"configHomeHost": "the-home-mac"}))
    try:
        ch.pull("local", 7, str(remote_agents), str(remote_claude), dest_root=tmp / "x", remote_codex=str(remote_codex))
        failures.append("a non-home machine pulled evidence")
    except SystemExit as exc:
        check(ch.REFUSAL in str(exc), f"refusal text {exc}")
    repo = tmp / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://example.invalid/r.git"], check=True)
    ch.lockdown(repo)
    push = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "--push", "origin"],
                          capture_output=True, text=True).stdout.strip()
    check(push == "no_push", f"lockdown left push URL {push}")

for f in failures:
    print("FAIL", f)
print(f"config_home: {'FAIL (%d)' % len(failures) if failures else 'PASS'}")
sys.exit(1 if failures else 0)
