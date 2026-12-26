#!/usr/bin/env python3
"""Both directions for hooks/mainstream-first-guard.py, driven the way the harness drives it (JSON on stdin).

It refuses nothing. Notes: a new utility with no `mainstream:` line (a config-repo one names the receipt), a new utility elsewhere, an added
or dropped dependency (manifest edit or install/remove command, pubspec.yaml included), the first uncapped heavy run of a session. Silent: the
marked utility, tests, an edit to an existing script, unchanged manifests, a capped run, the second run,
`npm ci`, `pip install -r`, and a malformed payload.
"""

import json
import time
from datetime import date, timedelta
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).parent / "mainstream-first-guard.py"
FAILS = []
spec = importlib.util.spec_from_file_location('mainstream_first_guard', GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def receipt(**changes):
    record = dict(capability='retry',option='Python stdlib',selected='Python stdlib',
                  adoption=dict(kind='official',value='Python Software Foundation',source='https://docs.python.org/3/library/'),
                  maintenance=dict(event='maintainer release event',at=date.today().isoformat(),source='https://www.python.org/downloads/'))
    record.update(changes)
    return record



def run(payload) -> dict:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    p = subprocess.run([sys.executable, str(GUARD)], input=raw, text=True, capture_output=True, timeout=20)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}


def expect(label, out, kind, fragment=""):
    got = ("deny" if out.get("permissionDecision") == "deny"
           else "note" if out.get("additionalContext") else "silent")
    text = out.get("permissionDecisionReason") or out.get("additionalContext") or ""
    if got != kind or fragment not in text:
        FAILS.append(f"{label}: expected {kind} {fragment!r}, got {got}: {text[:120]}")


def test_mainstream_capability_decision():
    today=date(2026,12,17)
    now=today.isoformat()
    existing=receipt(option='OpenAI Realtime API',selected='OpenAI Realtime API',
                     adoption=dict(kind='official',value='OpenAI',source='https://developers.openai.com/api/docs/guides/realtime'),
                     maintenance=dict(at=now,event='fixture release',source='https://developers.openai.com/api/docs/changelog'))
    selected=receipt(maintenance=dict(at=now,event='fixture release',source='https://www.python.org/downloads/'))
    row=dict(id='offline',status='unsupported',source='https://developers.openai.com/api/docs/guides/realtime#sessions',
             checked_at=now,finding='Hosted session setup requires connectivity.',impact='blocks-requested-outcome',
             requirement='offline calls',quote='Calls must work offline.',request_source='fixture brief / offline',
             consequence='A caller without connectivity cannot start a session.',
             probe=dict(kind='unavailable',evidence='The offline fixture can check transport shape only.'))
    decision=dict(kind='custom',decided_at=now,capabilities=[row],blocking='offline',
                  extension_limit='A local wrapper cannot reach a hosted session offline.')
    replacement=dict(existing,selected='Python stdlib',reason='Offline operation is required.',selected_evidence=selected)
    def valid(record):
        return not guard.validate_capability(record,today)
    assert valid(existing) and valid(dict(existing,decision={'kind':'extend'}))
    assert valid(dict(replacement,decision=decision))
    assert valid(dict(replacement,decision=dict(decision,kind='alternative')))
    assert valid(dict(existing,decision=dict(decision,kind='unavailable')))
    assert not valid(replacement) and not valid(dict(replacement,decision={'kind':'reuse'}))
    assert not valid(dict(replacement,decision=dict(decision,capabilities=[])))
    for field,wrong in (('status','supported'),('status','unknown'),('impact','minor'),('impact','unrequested'),
                        ('quote',''),('request_source',''),('requirement',''),('consequence',''),('finding',''),
                        ('source','https://unrelated.example/docs'),('probe',{}),('checked_at','2025-01-01')):
        changed=dict(decision,capabilities=[dict(row,**{field:wrong})])
        assert not valid(dict(replacement,decision=changed)), field
    repo=receipt(option='fixture',selected='fixture',
                 adoption=dict(kind='stars',value=1000,source='https://github.com/example/fixture'),
                 maintenance=dict(at=now,event='fixture release',source='https://github.com/example/fixture/releases'))
    for other in ('fixture-other/releases/v1','fixture/%2e%2e/other/releases/v1'):
        changed=dict(repo,maintenance=dict(repo['maintenance'],source='https://github.com/example/'+other))
        assert not valid(changed), 'a different repository supplied maintenance'
    brew=dict(repo,option='libexample',selected='libexample',package_source='https://formulae.brew.sh/formula/libexample')
    assert valid(brew), 'a Homebrew name is tied to its repository by its page in the Homebrew index'
    for page in ('https://formulae.brew.sh/formula/other','https://brew.example/formula/libexample',''):
        assert not valid(dict(brew,package_source=page)), page
    assert not valid(dict(brew,adoption=dict(repo['adoption'],value=999))), 'too few stars'
    finding=dict(row,source='https://github.com/example/fixture/blob/main/docs.md')
    assert valid(dict(repo,decision=dict(decision,kind='unavailable',capabilities=[finding])))
    for foreign in ('https://github.com/example/other/issues/1','https://github.com/example/fixture/%2e%2e/other/docs'):
        assert not valid(dict(repo,decision=dict(decision,kind='unavailable',capabilities=[dict(finding,source=foreign)])))
    assert guard.capability_inventory('Capabilities: ["retry"]\nmainstream: '+json.dumps(replacement),today)[2]
    old_day=today-timedelta(days=30)
    stale=dict(existing,maintenance=dict(existing['maintenance'],at=old_day.isoformat()),decision=dict(decision,kind='unavailable',
        decided_at=old_day.isoformat(),capabilities=[dict(row,checked_at=old_day.isoformat())]))
    assert not valid(stale) and not guard.validate_capability(stale,old_day)
    assert not valid(dict(existing,decision=dict(kind='unavailable')))
    assert not valid(dict(replacement,decision=dict(decision,extension_limit='')))
    misses=dict(source='fixture / timed-out turns',outcome='latency target missed',observed_at=now)
    assert not valid(dict(existing,decision=dict(kind='reuse',underperformance=misses)))
    assert not valid(dict(replacement,decision=dict(decision,underperformance=misses,
                     capabilities=[dict(row,checked_at='2026-12-16')])))
    assert valid(dict(existing,decision=dict(decision,kind='reuse',underperformance=misses,
                 capabilities=[dict(row,status='supported')])))
    assert not valid(dict(replacement,decision=decision,selected_evidence={'adoption':{'kind':'stars','value':23}}))


REUSE_OK = """## Reuse

| Component | Upstream | Source | Verdict |
|---|---|---|---|
| Realtime session loop | OpenAI Agents SDK RealtimeSession | https://openai.github.io/openai-agents-js/guides/voice-agents/ | reuse |
| Talk-over cancel | semantic_vad with interrupt_response | https://platform.openai.com/docs/guides/realtime-vad | replace |
| Points ledger rounding | nothing upstream does our partner-specific rounding | https://example.com/partner-api | custom |

## Test matrix
"""


REUSE_CONFIG = """fix(x): y

Reuse: deferred follow-up after a PR event
| Component | Upstream | Adoption | Source | Verdict |
|---|---|---|---|---|
| Conditional trigger | Beads issue tracker | 29.7k stars | https://github.com/gastownhall/beads | decide whole tracker swap; migrates obligations.py |
| Conditional trigger | GitHub Actions pull_request closed | official | https://docs.github.com/actions | reject fires in CI, not in the session |
| Conditional trigger | nothing upstream does a session-local wait on a PR merge | n/a | https://docs.temporal.io/ | custom |

Evidence:
"""


def test_reuse_candidates_for_config_repairs():
    check = lambda cond, label: None if cond else FAILS.append(label)
    check(guard.reuse_errors(REUSE_CONFIG, candidates=True) == [], f"valid candidate table: {guard.reuse_errors(REUSE_CONFIG, candidates=True)}")
    check(len(guard.reuse_rows(REUSE_CONFIG)) == 3, "a commit-body Reuse: table stops at the first non-table line")
    check(guard.reuse_decisions(REUSE_CONFIG) == ["Conditional trigger: Beads issue tracker (https://github.com/gastownhall/beads) whole tracker swap; migrates obligations.py"],
          f"decide row not surfaced: {guard.reuse_decisions(REUSE_CONFIG)}")
    check("no ## Reuse" in guard.reuse_errors("fix(x): y\n\nKPI: q", candidates=True)[0], "missing block passed")
    custom_only = "Reuse:\n| Component | Upstream | Adoption | Source | Verdict |\n|---|---|---|---|---|\n| T | nothing upstream does X | n/a | https://a.b | custom |\n"
    check(any("no candidate searched" in e for e in guard.reuse_errors(custom_only, candidates=True)), "custom with no searched candidate passed")
    no_col = REUSE_OK
    check(any("Adoption column" in e for e in guard.reuse_errors(no_col, candidates=True)), "candidate table without Adoption passed")
    check(guard.reuse_errors(no_col) == [], "PR tables stay valid without the Adoption column")
    no_signal = REUSE_CONFIG.replace("29.7k stars", "popular")
    check(any("adoption signal" in e for e in guard.reuse_errors(no_signal, candidates=True)), "candidate with no adoption signal passed")
    no_reason = REUSE_CONFIG.replace("reject fires in CI, not in the session", "reject")
    check(any("reason" in e for e in guard.reuse_errors(no_reason, candidates=True)), "reject without a reason passed")


def test_reuse_table_and_hand_rolled_notes():
    check = lambda cond, label: None if cond else FAILS.append(label)
    check(guard.reuse_errors(REUSE_OK) == [], f"valid reuse table: {guard.reuse_errors(REUSE_OK)}")
    check(len(guard.reuse_rows(REUSE_OK)) == 3, "reuse table rows stop at the next heading")
    check(guard.reuse_errors("## TLDR\nno table") and "no ## Reuse" in guard.reuse_errors("x")[0], "missing section")
    check("no table rows" in guard.reuse_errors("## Reuse\n\nsee plan\n")[0], "section with no table")
    check("header" in guard.reuse_errors("## Reuse\n| A | B |\n|---|---|\n| x | y |\n")[0], "wrong columns")
    bad = REUSE_OK.replace("| custom |", "| bespoke |").replace("https://platform.openai.com/docs/guides/realtime-vad", "docs")
    errs = guard.reuse_errors(bad)
    check(any("verdict" in e for e in errs) and any("Source" in e for e in errs), f"bad verdict and link: {errs}")
    unjustified = REUSE_OK.replace("nothing upstream does our partner-specific rounding", "hand-written")
    check(any("nothing upstream does" in e for e in guard.reuse_errors(unjustified)), "custom row needs justification")
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "app" / "src"
        src.mkdir(parents=True)
        voice = src / "voice.ts"
        voice.write_text("export const x = 1;\n")
        w = lambda path, content: {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}
        expect("websocket loop added", run(w(voice, "const ws = new WebSocket(url);\nws.onmessage = (e) => handle(e);\n")),
               "note", "client protocol loop")
        expect("spoken date regex added", run({"tool_name": "Edit", "tool_input": {"file_path": str(voice),
               "old_string": "export const x = 1;", "new_string": "const d = /(tomorrow|today|monday|tuesday)/i;"}}),
               "note", "natural-language parser")
        expect("python K/M regex", run(w(src / "pick.py", "import re\nAMT = re.compile(r'(\\d+(?:\\.\\d+)?)\\s*[kKmM]')\n")),
               "note", "natural-language parser")
        expect("python stream reader", run(w(src / "sse.py", "for line in resp.iter_lines():\n    pass\n")),
               "note", "client protocol loop")
        voice.write_text("const ws = new WebSocket(url);\n")
        expect("existing loop edited", run({"tool_name": "Edit", "tool_input": {"file_path": str(voice),
               "old_string": "url", "new_string": "realtimeUrl"}}), "silent")
        expect("plain code", run(w(src / "math.ts", "export const add = (a, b) => a + b;\nconst r = /^[a-z]+$/;\n")),
               "silent")
        expect("test file", run(w(src / "voice.test.ts", "const ws = new WebSocket(url);\n")), "silent")
        expect("markdown", run(w(src / "notes.md", "new WebSocket(url)\n")), "silent")


def main() -> int:
    test_mainstream_capability_decision()
    test_reuse_table_and_hand_rolled_notes()
    test_reuse_candidates_for_config_repairs()
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / ".agents" / "bin"
        cfg.mkdir(parents=True)
        (cfg / "old.py").write_text("print(1)\n")
        proj = Path(td) / "proj"
        (proj / "scripts").mkdir(parents=True)
        (proj / "package.json").write_text(json.dumps({"dependencies": {"react": "19"}}))
        (proj / "Brewfile").write_text('brew "jq"\n')
        (proj / "pubspec.yaml").write_text("name: app\ndependencies:\n  flutter:\n    sdk: flutter\n  health: ^13.1.4\n"
                                           "  json_annotation: ^4.9.0\ndev_dependencies:\n  test: any\n")
        w = lambda path, content: {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}

        expect("new config utility, no marker", run(w(cfg / "retry.py", "import time\n")), "note", "mainstream:")
        expect("new config hook, no marker", run(w(Path(td) / ".agents/hooks/x-guard.py", "x")), "note")
        expect("marker with link", run(w(cfg / "retry.py",
               "# mainstream: "+json.dumps(receipt())+"\n")), "silent")
        expect("URL-only marker does not prove adoption",run(w(cfg / "retry.py", "# mainstream: unknown, https://example.test/\n")),"note")
        low=receipt(adoption=dict(kind='stars',value=23,source='https://github.com/example/fixture'))
        expect("niche selected option asked about",run(w(cfg / "retry.py", "# mainstream: "+json.dumps(low))),"note")
        departure=receipt(selected='tiny rewrite',reason='looks faster',selected_evidence=low)
        expect("departure reason cannot silence a niche one",run(w(cfg / "retry.py", "# mainstream: "+json.dumps(departure))),"note")
        old=receipt(maintenance=dict(event='maintainer release event',at=(date.today()-timedelta(days=366)).isoformat(),source='https://example.test/releases'))
        expect("unmaintained option asked about",run(w(cfg / "retry.py", "# mainstream: "+json.dumps(old))),"note")
        for value,allowed in ((999,False),(1000,True),(float('inf'),False),(float('nan'),False)):
            record=receipt(option='fixture',selected='fixture',adoption=dict(kind='stars',value=value,source='https://github.com/example/fixture'),maintenance=dict(event='maintainer release event',at=date.today().isoformat(),source='https://github.com/example/fixture/releases'))
            if bool(guard.validate_capability(record))==allowed: FAILS.append('star floor incorrect')
        forged=receipt(option='unrelated',selected='unrelated',adoption=dict(kind='official',value='somebody',source='https://example.com'),maintenance=dict(event='maintainer release event',at=date.today().isoformat(),source='https://example.com'))
        if not guard.validate_capability(forged): FAILS.append('unrelated official backing accepted')
        inv='Capabilities: ["retry","queue"]\nmainstream: '+json.dumps(receipt())
        names,records,errors=guard.capability_inventory(inv)
        if len(names)!=2 or len(records)!=1 or not errors: FAILS.append('missing capability escaped denominator')
        import unittest.mock
        with unittest.mock.patch.object(guard.subprocess,'check_output',side_effect=[OSError('no history')]):
            units=guard.config_feature_units('.', [dict(sha='a'*40)])
            if units!=[dict(key='a'*40+':unknown',mainstream_checked=None)]: FAILS.append('missing history reported checked')
        with unittest.mock.patch.object(guard.subprocess,'check_output',return_value='package.json\n'), \
             unittest.mock.patch.object(guard.subprocess,'run',side_effect=[subprocess.CompletedProcess([],0,'{"dependencies":{"niche-package":"1"}}'),subprocess.CompletedProcess([],0,'{}')]):
            if not guard.dependency_errors('.', 'base','head',[]): FAILS.append('empty capability inventory hid added dependency')
        native=Path(td)/'metadata';native.mkdir()
        (native/'agent-config-land-history.jsonl').write_text(json.dumps(dict(result='landed',sha='a'*40,landed_at=time.time()-200))+'\n')
        payload='Capabilities: ["retry"]\nmainstream: '+json.dumps(receipt())
        with unittest.mock.patch.object(guard.subprocess,'check_output',side_effect=[str(native),payload,payload]) as read:
            units=guard.config_feature_units('.', [dict(sha='b'*40,landed_at=time.time()-100),dict(sha='c'*40,landed_at=time.time())])
            ranges=[call.args[0][-1] for call in read.call_args_list[1:]]
            if ranges!=['a'*40+'..'+'b'*40,'b'*40+'..'+'c'*40] or not all(u['mainstream_checked'] for u in units):
                FAILS.append('direct native pushes lost their independent feature range boundaries')
        expect("marker without link", run(w(cfg / "retry.py", "# mainstream: none\n")), "note")
        expect("test file", run(w(cfg / "retry.test.py", "x")), "silent")
        expect("existing script rewrite", run(w(cfg / "old.py", "print(2)\n")), "silent")
        expect("non-code file", run(w(cfg / "notes.md", "x")), "silent")
        expect("project script", run(w(proj / "scripts" / "wait.mjs", "x")), "note", "mainstream option")

        expect("package.json dep added", run({"tool_name": "Edit", "tool_input": {
            "file_path": str(proj / "package.json"), "old_string": '"react": "19"',
            "new_string": '"react": "19", "left-pad": "1"'}}), "note", "left-pad")
        expect("package.json version bump", run({"tool_name": "Edit", "tool_input": {
            "file_path": str(proj / "package.json"), "old_string": '"19"', "new_string": '"19.1"'}}), "silent")
        expect("Brewfile MultiEdit", run({"tool_name": "MultiEdit", "tool_input": {
            "file_path": str(proj / "Brewfile"), "edits": [
                {"old_string": 'brew "jq"', "new_string": 'brew "jq"\nbrew "watchexec"'}]}}), "note", "watchexec")
        expect("requirements Write", run(w(proj / "requirements.txt", "tenacity>=9\n")), "note", "tenacity")

        pub = str(proj / "pubspec.yaml")
        expect("pubspec dep dropped", run({"tool_name": "Edit", "tool_input": {
            "file_path": pub, "old_string": "  health: ^13.1.4\n", "new_string": ""}}), "note", "keep-the-package")
        expect("pubspec dep added", run({"tool_name": "Edit", "tool_input": {
            "file_path": pub, "old_string": "  test: any\n", "new_string": "  test: any\n  mocktail: ^1.0.0\n"}}),
            "note", "mocktail")
        expect("pubspec constraint bump", run({"tool_name": "Edit", "tool_input": {
            "file_path": pub, "old_string": "^4.9.0", "new_string": "^4.12.0"}}), "silent")
        expect("package.json dep dropped", run({"tool_name": "Edit", "tool_input": {
            "file_path": str(proj / "package.json"), "old_string": '"react": "19"', "new_string": ""}}),
            "silent")  # an emptied manifest is not a swap

        b = lambda cmd, sid="s-test": {"tool_name": "Bash", "session_id": sid, "tool_input": {"command": cmd}}
        expect("npm add", run(b("cd x && pnpm add -D get-port")), "note", "get-port")
        expect("brew install", run(b("brew install watchexec")), "note", "watchexec")
        expect("npm ci", run(b("npm ci")), "silent")
        expect("flutter pub add", run(b("flutter pub add health")), "note", "health")
        expect("flutter pub remove", run(b("flutter pub remove health")), "note", "keep-the-package")
        expect("npm uninstall", run(b("npm uninstall date-fns")), "note", "date-fns")
        expect("pip -r", run(b("pip install -r requirements.txt")), "silent")
        sid = f"mf-test-{os.getpid()}"
        expect("first uncapped playwright", run(b("npx playwright test", sid)), "note", "Resource preflight")
        expect("second playwright", run(b("npx playwright test e2e/a.spec.ts", sid)), "silent")
        expect("capped jest", run(b("npx jest --maxWorkers=2", sid)), "silent")
        expect("plain git", run(b("git status", sid)), "silent")
        expect("malformed payload", run("not json"), "silent")
        for f in (Path(tempfile.gettempdir()) / "agent-mainstream-first").glob(f"{sid}.*"):
            f.unlink()

    for line in FAILS:
        print("FAIL", line)
    print("ok" if not FAILS else f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
