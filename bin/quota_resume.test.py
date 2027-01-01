#!/usr/bin/env python3
"""Pins bin/quota_resume.py: past the threshold every session is told once to checkpoint and is refused new heavy
work, a checkpoint needs a committed tree and arms one timer, and after the reset each checkpoint resumes exactly
once (or is left to Claude Code's own auto-continue), with no paid fallback.

Replays Simon's 2026-12-11 weekend ask: sessions burn the plan on purpose, stop at 95 percent before the hard wall,
and pick up after the reset. Runs with AGENT_QUOTA_NO_SCHEDULER=1, so no launchd, systemd or hc call is made."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
import atexit
import shutil
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_HERDR_UPDATE_STATE=_own + '/agent_herdr_update_state')
atexit.register(shutil.rmtree, _own, True)

ENGINE = Path(__file__).resolve().parent / 'quota_resume.py'
FAILURES: list = []
for name in ('CLAUDE_CONFIG_DIR', 'HC_TERMINAL_ID'):
    os.environ.pop(name, None)   # the cases name their own login: the suite passes whoever runs it
T0 = 1797000000            # a fixed "now"
RESET = T0 + 3600          # the 5h window resets an hour later


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print('FAIL:', msg)


class Env:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='quota-test-'))
        self.home = self.tmp / 'agents'
        self.repo = self.tmp / 'repo'
        self.repo.mkdir()
        for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't']):
            subprocess.run(['git', '-C', str(self.repo), *cmd], check=True)
        (self.repo / 'a.txt').write_text('a')
        (self.repo / '.context').mkdir()
        (self.repo / '.context' / 'weekend-plan.md').write_text('# plan')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'a.txt'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'a'], check=True)

    def run(self, *args, stdin=None, now=T0, extra=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ('AGENT_CODEX_BOUNDARY', 'HC_TERMINAL_ID', 'CLAUDE_CONFIG_DIR')}
        env.update({**dict(AGENT_HOME=str(self.home), QUOTA_NOW=str(now), AGENT_QUOTA_NO_SCHEDULER='1',
                   AGENT_PROMPT_STATE=str(self.tmp / 'prompt-state'),
                   QUOTA_CODEX_SESSIONS=str(self.tmp / 'codex'), QUOTA_CLAUDE_PROJECTS=str(self.tmp / 'projects'),
                   CLAUDE_CODE_SESSION_ID='sess-orchestrator',
                   AGENT_SUBSCRIPTIONS_FILE=str(self.tmp / 'subscriptions.local.json'),
                   QUOTA_LOGIN_FILE=str(self.tmp / 'no-login.json')), **(extra or {})})
        r = subprocess.run([sys.executable, str(ENGINE), *args], input=stdin, capture_output=True, text=True,
                           env=env, cwd=str(self.repo), timeout=60)
        return r

    def statusline(self, pct5, pct7=10.0, now=T0):
        payload = {'session_id': 'sess-orchestrator', 'rate_limits': {
            'five_hour': {'used_percentage': pct5, 'resets_at': RESET},
            'seven_day': {'used_percentage': pct7, 'resets_at': T0 + 5 * 86400}}}
        return self.run('statusline', stdin=json.dumps(payload), now=now)

    def hook(self, payload, now=T0):
        r = self.run('hook', stdin=json.dumps({'session_id': 'sess-orchestrator', 'cwd': str(self.repo), **payload}),
                     now=now)
        check(r.returncode == 0, 'hook exits 0: ' + r.stderr[-300:])
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def checkpoints(self):
        folder = self.home / 'state' / 'quota' / 'checkpoints'
        return [json.loads(p.read_text()) for p in sorted(folder.glob('*.json'))] if folder.exists() else []


def decision(out):
    return (out.get('hookSpecificOutput') or {}).get('permissionDecision', 'allow')


def test_soft_stop_then_resume_once():
    e = Env()
    r = e.statusline(80.0)
    check(r.stdout.strip() == '5h 80% · 7d 10%', 'status line prints both windows: ' + r.stdout)
    check(e.hook({'hook_event_name': 'PostToolUse', 'tool_name': 'Bash'}) == {}, 'below threshold: no notice')
    check(decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent'})) == 'allow',
          'below threshold: agents launch')

    r = e.statusline(96.0)
    check('soft stop' in r.stdout, 'status line names the soft stop at 96%')
    post = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
            'tool_response': {'stdout': 'private-fixture-response'}}
    from time import monotonic, sleep
    note = e.hook(post)
    deadline = monotonic()+5
    while not note and monotonic()<deadline:
        sleep(.05)
        note = e.hook(post)
    check(not any('private-fixture-response' in p.read_text() for p in (e.tmp/'prompt-state').rglob('*') if p.is_file()),
          'raw tool response stays out of deferred state')
    text = (note.get('hookSpecificOutput') or {}).get('additionalContext', '')
    check('QUOTA SOFT STOP' in text and 'checkpoint' in text and 'commit' in text,
          'a later tool result carries the deferred soft-stop instruction')
    check(e.hook({'hook_event_name': 'PostToolUse', 'tool_name': 'Read'}) == {}, 'the notice comes once per window')
    for tool, command, want in (('Agent', None, 'deny'), ('Task', None, 'deny'),
                                ('Bash', 'python3 ~/.agents/bin/worker_launch.py --name x --cwd . brief', 'deny'),
                                ('Bash', 'claude -p "review"', 'deny'), ('Bash', 'codex exec "x"', 'deny'),
                                ('Bash', 'hc run --bg claude', 'deny'), ('Bash', 'git push', 'allow'),
                                ('Bash', 'python3 ~/.agents/bin/quota_resume.py checkpoint --next x', 'allow')):
        got = decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': tool,
                               'tool_input': {'command': command} if command else {}}))
        check(got == want, 'PreToolUse %s %r: want %s, got %s' % (tool, command, want, got))

    (e.repo / 'a.txt').write_text('half-written')
    r = e.run('checkpoint', '--next', 'merge PR 12 after CI')
    check(r.returncode == 2 and 'commit the finished step first' in r.stdout, 'a dirty tracked tree is refused')
    subprocess.run(['git', '-C', str(e.repo), 'commit', '-qam', 'wip'], check=True)
    r = e.run('checkpoint', '--next', 'merge PR 12 after CI')
    check(r.returncode == 0 and 'resume armed' in r.stdout, 'checkpoint succeeds on a committed tree: ' + r.stdout)
    rows = e.checkpoints()
    check(len(rows) == 1 and rows[0]['status'] == 'pending' and rows[0]['resets_at'] == RESET
          and rows[0]['git']['plan'].endswith('weekend-plan.md') and rows[0]['next'] == 'merge PR 12 after CI',
          'checkpoint records reset, plan and return point')
    timer = json.loads((e.home / 'state/quota/timer.json').read_text())
    check(timer['due'] == RESET + 120, 'the one timer fires two minutes after the reset')
    check(e.hook({'hook_event_name': 'PostToolUse', 'tool_name': 'Bash'}) == {},
          'a checkpointed session gets no further notice')

    r = e.run('resume', '--timer', now=RESET - 600)
    check('timer started early' in r.stdout, 'an early RunAtLoad start waits: ' + r.stdout)
    r = e.run('resume', now=RESET + 200)
    check('restarted' in r.stdout and 'merge PR 12 after CI' in r.stdout, 'due checkpoint resumes: ' + r.stdout)
    check(e.checkpoints()[0]['status'] == 'resumed', 'checkpoint marked resumed')
    r = e.run('resume', now=RESET + 400)
    check('nothing due' in r.stdout, 'a second waker resumes nothing (fires once): ' + r.stdout)
    check(not (e.home / 'state/quota/timer.json').exists(), 'the timer removes itself after the last resume')
    start = e.hook({'hook_event_name': 'SessionStart', 'source': 'resume'}, now=RESET + 500)
    ctx = (start.get('hookSpecificOutput') or {}).get('additionalContext', '')
    check('one line per machine' in ctx and 'Re-read the checkpoint' in ctx and 're-check each PR head and CI' in ctx,
          'the resumed session is told to re-read state and re-check PRs, and hands back per machine')
    again = e.hook({'hook_event_name': 'SessionStart', 'source': 'startup'}, now=RESET + 4000)
    check('one line per machine' not in json.dumps(again), 'the hand-back report shows once')


def test_hard_limit_mid_turn_and_native_continue():
    e = Env()
    e.statusline(100.0)
    e.hook({'hook_event_name': 'StopFailure', 'error': 'rate_limit',
            'last_assistant_message': "You've hit your session limit"})
    rows = e.checkpoints()
    check(len(rows) == 1 and rows[0]['reason'] == 'hard-limit' and rows[0]['resets_at'] == RESET,
          'a mid-turn hard limit checkpoints the session at the reading reset')
    check((e.home / 'state/quota/timer.json').exists(), 'the hard-limit stop arms the timer')
    e.hook({'hook_event_name': 'StopFailure', 'error': 'server_error'})
    check(len(e.checkpoints()) == 1, 'a non-quota failure is not checkpointed')
    transcript = e.tmp / 'projects' / 'p' / 'sess-orchestrator.jsonl'
    transcript.parent.mkdir(parents=True)
    turn(transcript, RESET + 60)
    row = e.checkpoints()[0]
    row['transcript'] = str(transcript)
    (e.home / 'state/quota/checkpoints/sess-orchestrator.json').write_text(json.dumps(row))
    r = e.run('resume', now=RESET + 200)
    check('continued natively' in r.stdout, 'a session Claude Code already continued is not resumed twice')


def turn(path, at, kind='assistant'):
    stamp = dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    path.write_text(json.dumps({'type': kind, 'timestamp': stamp, 'message': {'role': kind, 'content': 'x'}}) + '\n')
    os.utime(path, (RESET + 60, RESET + 60))  # a notification or title write touches the file after the reset


def test_a_live_chat_gets_its_prompt_and_a_lost_one_is_tried_again():
    """23 Dec 2026, 06:02: three checkpoints were marked resumed and none of the chats got a prompt."""
    e = Env()
    e.statusline(96.0)
    e.run('checkpoint', '--next', 'x')
    path = next((e.home / 'state/quota/checkpoints').glob('*.json'))
    transcript = e.tmp / 'chat.jsonl'
    turn(transcript, RESET - 600)
    row = {**json.loads(path.read_text()), 'terminal': 't1', 'transcript': str(transcript)}
    shim, sent, status = e.tmp / 'shim', e.tmp / 'sent', e.tmp / 'status'
    shim.mkdir()
    (shim / 'hc').write_text('#!/bin/sh\nif [ "$1" = get ]; then printf \'{"state":"live","status":{"state":"%%s"},'
                             '"foreground":{"argv":["claude"]}}\' "$(cat %s)"; exit 0; fi\n'
                             'case "$*" in *"--if idle"*) [ "$(cat %s)" = idle ] || exit 1;; esac\n'
                             'echo "$*" >> %s\n' % (status, status, sent))
    (shim / 'hc').chmod(0o755)
    env = {'PATH': '%s:%s' % (shim, os.environ['PATH'])}

    def resume(state, now=RESET + 200):
        path.write_text(json.dumps(row))
        sent.unlink(missing_ok=True)
        status.write_text(state)
        r = e.run('resume', now=now, extra=env)
        return r.stdout, e.checkpoints()[0], sent.read_text() if sent.exists() else ''
    for state in ('done', 'idle', 'unknown'):
        out, saved, got = resume(state)
        check('Resumed after' in got and saved['status'] == 'resumed', 'a %s chat gets the prompt: %s' % (state, out))
    for state in ('working', 'blocked'):
        out, saved, got = resume(state)
        check(not got and saved['status'] == 'pending' and saved.get('retry_at') == RESET + 500,
              'a %s chat with no turn since the reset stays open and is tried again: %s' % (state, saved))
    timer = json.loads((e.home / 'state/quota/timer.json').read_text())
    check(timer['due'] == RESET + 500, 'the timer fires again at the next try: %s' % timer)
    turn(transcript, RESET + 60)
    out, saved, got = resume('working')
    check(not got and 'continued natively' in saved['outcome'], 'a chat already working since the reset is left alone')
    out, saved, got = resume('done')
    check('Resumed after' in got, 'a chat that only answered a notice after the reset still gets its prompt')


def test_weekly_still_limited_reschedules():
    e = Env()
    e.statusline(97.0, pct7=98.0)
    e.run('checkpoint', '--next', 'x')
    r = e.run('resume', now=RESET + 200)
    check('waiting for' in r.stdout and e.checkpoints()[0]['status'] == 'pending',
          'with the weekly window still full the checkpoint waits for the weekly reset: ' + r.stdout)
    check(e.checkpoints()[0]['resets_at'] == T0 + 5 * 86400, 'rescheduled to the weekly reset')


def test_reset_message_codex_and_no_paid_env():
    spec = importlib.util.spec_from_file_location('qr', ENGINE)
    qr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qr)
    os.environ['QUOTA_NOW'] = str(T0)
    os.environ['AGENT_SUBSCRIPTIONS_FILE'] = '/nonexistent/subscriptions.local.json'
    got = qr.parse_reset("You've hit your session limit · resets 3:45pm")
    check(got and got > T0 and got - T0 <= 86400, 'a "resets 3:45pm" message parses to the next 3:45pm')
    os.environ['QUOTA_NOW'] = '1796927400'      # Fri 11 Dec 2026 01:30 Bangkok
    wins = qr.parse_usage_text("You are currently using your subscription\n\n"
                               "Current session: 40% used · resets 3:45am\n"
                               "Current week (all models): 85% used · resets Dec 12 at 6pm (Asia/Bangkok)\n"
                               "Current week (Fable): 0% used · resets Dec 12 at 6pm (Asia/Bangkok)")
    check(wins.get('seven_day') == {'pct': 85.0, 'resets_at': 1797073200},
          'the /usage weekly line parses to 85%% and Sat 12 Dec 18:00 Bangkok: %r' % (wins,))
    check(wins.get('five_hour', {}).get('pct') == 40.0, 'the /usage session line parses')
    with_year = qr.parse_reset_text('Jan 2, 2099 at 4pm (UTC)')  # 27 Dec 2026: read as the next 4pm, six days early
    check(with_year == dt.datetime(2099, 1, 2, 16, tzinfo=dt.timezone.utc).timestamp(), 'a reset next year names its year')
    utc = qr.parse_usage_text('Current week (all models): 93% used · resets Dec 12, 11am (UTC)')
    check(utc.get('seven_day', {}).get('resets_at') == 1797073200,
          'the UTC machine form "Dec 12, 11am (UTC)" is the same Sat 12 Dec 11:00 UTC: %r' % (utc,))
    day = qr.parse_usage_text('Current session: 12% used · hour 2 of 5 · resets 3:45am\n'
                              'Current week (all models): 93% used · day 7 of 7 · resets Dec 12 at 6pm (Asia/Bangkok)\n'
                              'Current week (Fable): 2% used · resets Dec 12 at 6pm (Asia/Bangkok)')
    check(day.get('seven_day') == {'pct': 93.0, 'resets_at': 1797073200} and day.get('five_hour', {}).get('pct') == 12.0,
          'a part between the number and the reset does not hide either: %r' % (day,))
    try:
        new = qr.parse_usage_text('Current week (all models): 93% used · renews Dec 12 at 6pm (Asia/Bangkok)')
    except ValueError:
        new = 'unreadable'
    check(new == 'unreadable', 'a weekly line in new words is an unreadable meter, never an empty one: %r' % (new,))
    check(qr.parse_usage_text('You are using an API key') == {} == qr.parse_usage_text(''), 'a text without a weekly line is no fault')
    os.environ['QUOTA_NOW'] = str(T0)
    os.environ['ANTHROPIC_API_KEY'] = 'x'
    os.environ['OPENAI_API_KEY'] = 'x'
    env = qr.child_env()
    check('ANTHROPIC_API_KEY' not in env and 'OPENAI_API_KEY' not in env, 'resumed children never get an API key')
    plist = qr.plist_text(T0)
    check(all(s in plist for s in (qr.LABEL, 'StartCalendarInterval', 'RunAtLoad', 'resume', '--timer')),
          'the macOS one-shot timer runs resume at the calendar time and at load')
    tmp = Path(tempfile.mkdtemp())
    (tmp / '2026').mkdir()
    (tmp / '2026' / 'rollout.jsonl').write_text(json.dumps({'payload': {'rate_limits': {
        'limit_id': 'codex', 'primary': {'used_percent': 96.0, 'window_minutes': 300, 'resets_at': RESET},
        'secondary': None, 'plan_type': 'pro', 'rate_limit_reached_type': None}}}, separators=(',', ':')) + '\n')
    os.environ['QUOTA_CODEX_SESSIONS'] = str(tmp)
    os.environ['AGENT_HOME'] = str(tmp / 'home')   # never the live meter in ~/.agents/state
    hit = qr.soft_stop('codex')
    check(hit and hit[1] == 96.0 and hit[2] == RESET, 'Codex workers soft-stop on their own reading: %r' % (hit,))
    e = Env()
    e.tmp.joinpath('codex').mkdir()
    (e.tmp / 'codex' / 'r.jsonl').write_text((tmp / '2026' / 'rollout.jsonl').read_text().replace('96.0', '98.5'))
    got = decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
                           'tool_input': {'command': 'codex exec "review the diff"'}}))
    check(got == 'deny', 'a Codex call at 98.5% of its limit is denied before it can draw paid credits')
    got = decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'tool_input': {'command': 'git log'}}))
    check(got == 'allow', 'the credit guard leaves other commands alone')


def test_pretool_meter_eligibility():
    import io
    from contextlib import redirect_stdout
    from unittest.mock import patch
    import quota_resume as qr

    def pre(command):
        payload = dict(hook_event_name='PreToolUse',tool_name='Bash',tool_input={'command': command})
        output = io.StringIO()
        with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))), redirect_stdout(output):
            qr.cmd_hook(None)
        return json.loads(output.getvalue()) if output.getvalue() else {}

    with patch.object(qr,'codex_windows',side_effect=AssertionError('unnecessary credit meter')), \
            patch.object(qr,'soft_stop',side_effect=AssertionError('unnecessary soft-stop meter')):
        check(pre('git status --short') == {}, 'ordinary metadata does not touch a meter')
    with patch.object(qr,'runtime_of',return_value='codex'), patch.object(qr,'threshold',return_value=95), \
            patch.object(qr,'codex_windows',return_value={'primary': {'pct': 96,'resets_at': qr.now()+300}}) as meter:
        check(decision(pre('codex exec example'))=='deny' and meter.call_count==1,
              'shared Codex credit and soft-stop eligibility reads the meter once')


def test_a_codex_run_is_judged_on_the_codex_meter():
    """2026-12-22: a one-shot Codex read was refused because Claude's week stood at 95% while Codex was at 18%."""
    e = Env()
    e.statusline(20.0, 96.0)
    folder = e.home / 'state' / 'quota'

    def codex(pct):
        (folder / 'codex-reading.json').write_text(json.dumps(
            {'read_at': T0, 'windows': {'primary': {'pct': pct, 'resets_at': RESET}}}))

    def ask(command, tool='Bash'):
        return decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': {'command': command}}))

    launch = 'AGENT_ALLOW_CROSS_PROVIDER=1 timeout 290 ~/.agents/bin/codex-launch.py exec -s read-only "read the thread"'
    codex(18.0)
    check(ask(launch) == 'allow', 'a Codex run passes at Codex 18% while the Claude week is full')
    for command in ('claude -p "review"', 'python3 ~/.agents/bin/worker_launch.py --name x brief', 'hc run --bg claude',
                    launch + ' && claude -p "review"'):
        check(ask(command) == 'deny', 'a full Claude week still refuses: ' + command)
    check(ask('', 'Agent') == 'deny', 'a full Claude week still refuses a subagent')
    codex(96.0)
    check(ask(launch) == 'deny', 'a Codex run is refused once Codex itself is at its threshold')
    (folder / 'codex-reading.json').unlink()
    check(ask(launch) == 'deny', 'with no Codex reading nothing starts on Codex')


def test_post_only_submits_identity():
    import io
    from contextlib import redirect_stdout
    from unittest.mock import patch
    import quota_resume as qr
    import prompt_hook
    import rules_reread

    payload = dict(hook_event_name='PostToolUse',session_id='only-id',cwd='/tmp',
                   tool_input={'command':'private command'},tool_response={'text':'private result'})
    ready = prompt_hook.context_only(f'{qr.now()+300}\nfixture notice')
    with patch.object(qr,'now',return_value=qr.now()+600):
        check(qr.current_notice(ready)=='','expired deferred instructions do not appear after reset')
    with patch.object(prompt_hook,'deferred_context',return_value=ready) as worker, \
            patch.object(rules_reread,'event',return_value=''), \
            patch.object(qr,'soft_stop',side_effect=AssertionError('slow meter on foreground')), \
            patch.object(qr,'refresh_meters_in_background',side_effect=AssertionError('foreground refresh')), \
            patch.object(sys,'stdin',io.StringIO(json.dumps(payload))), redirect_stdout(io.StringIO()) as output:
        qr.cmd_hook(None)
    check(worker.call_args.args[1] == {k:payload[k] for k in ('cwd','session_id','hook_event_name')},
          'post worker receives only routing identity')
    check(json.loads(output.getvalue())['hookSpecificOutput'] ==
          {'hookEventName':'PostToolUse','additionalContext':'fixture notice'}, 'post consumes only its own producer')


def test_warm_post_avoids_worker_and_drains_once():
    import quota_resume as qr
    import prompt_hook
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'AGENT_HOME':tmp,'AGENT_PROMPT_STATE':tmp+'/prompt','QUOTA_NOW':str(T0)}), \
            patch.object(qr,'runtime_of',return_value='codex'),patch.object(qr,'threshold',return_value=95):
        payload = dict(cwd=tmp,session_id='example',hook_event_name='PostToolUse')
        path = qr.state()/'codex-reading.json'
        shared = qr.state()/'meters-read-at'
        shared.touch()
        reading = dict(read_at=T0,windows={'primary':dict(pct=20,resets_at=RESET)})
        qr.write_json(path,reading)
        folder = prompt_hook._directory('quota-post',payload)
        prompt_hook._save(folder, f'{RESET}\nquota notice')
        with patch.object(prompt_hook,'deferred_context',return_value='') as worker:
            check(qr.post_notice(payload)=='quota notice' and qr.post_notice(payload)=='',
                  'two warm below-threshold posts deliver queued notice once')
            check(worker.call_count==0,'fresh below-threshold posts start zero processes')
            path.unlink()
            qr.post_notice(payload)
            qr.write_json(path,dict(reading,read_at=T0-qr.METER_MAX_AGE-1))
            qr.post_notice(payload)
            qr.write_json(path,reading)
            shared.unlink()
            qr.post_notice(payload)
            check(worker.call_count==3 and all(c.args[0]=='quota-post' for c in worker.call_args_list),
                  'missing or due readings and missing shared refresh stamp use the capped producer')


def test_a_pending_switch_is_named_every_half_hour_until_it_is_done():
    """Dec 2026: one pending switch put the same 80 words on every prompt of the Orchestrator for two days."""
    import io
    from contextlib import redirect_stdout
    from unittest.mock import patch
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_HOME': tmp, 'AGENT_QUOTA_NO_SCHEDULER': '1'}), \
            patch.object(qr, 'is_orchestrator', return_value=True) as orchestrator, patch.object(qr, 'rebalance'), \
            patch.object(qr, 'soft_stop', return_value=None) as meter:
        def prompt(minute):
            payload = json.dumps(dict(hook_event_name='UserPromptSubmit', session_id='s'))
            with patch.dict(os.environ, {'QUOTA_NOW': str(T0 + minute * 60)}), patch.object(sys, 'stdin', io.StringIO(payload)), \
                    redirect_stdout(io.StringIO()) as output:
                check(qr.main(['hook']) == 0, 'the prompt hook exits 0')
            lines = output.getvalue().splitlines()
            check(len(lines) < 2, 'one prompt gets at most one answer: %r' % lines)
            return json.loads(lines[0])['hookSpecificOutput']['additionalContext'] if lines else ''
        pending = qr.state() / 'switch-pending.json'
        qr.write_json(pending, {'to': 'openai', 'at': T0})
        orchestrator.return_value = False
        check(prompt(0) == '', 'another session is told nothing')
        orchestrator.return_value = True
        check('PENDING to openai' in prompt(0), 'a new switch shows at once, whoever asked before')
        check([prompt(m) for m in (1, 15, 29)] == ['', '', ''], 'and not again on every prompt')
        check('PENDING to openai' in prompt(30) and prompt(31) == '', 'half an hour later it shows once more')
        meter.return_value = ('five_hour', 96, RESET)
        check('QUOTA SOFT STOP' in prompt(32), 'a prompt with no reminder still gets the soft stop')
        meter.return_value = None
        qr.write_json(pending, {'to': 'anthropic', 'at': T0 + 33 * 60})
        check('PENDING to anthropic' in prompt(33), 'a changed switch shows at once')
        off = qr.state() / 'his-list.json'
        qr.write_json(off, {'subscriptions': [], 'switch_orders': 'off'})
        with patch.dict(os.environ, {'AGENT_SUBSCRIPTIONS_FILE': str(off)}):
            check(prompt(64) == '', 'his off switch silences a waiting switch')
        (qr.state() / 'switch-shown.json').write_text('broken')
        check('PENDING to anthropic' in prompt(34) and pending.exists(), 'an unreadable memory shows it, and never clears it')
        pending.unlink()
        check(prompt(90) == '', 'a finished switch is never named again')
        qr.write_json(pending, {'to': 'anthropic', 'at': T0 + 91 * 60})
        check('PENDING to anthropic' in prompt(91), 'the next switch is new')


def test_a_meter_log_that_cannot_be_written_never_stops_the_reading():
    e = Env()
    own = str(e.tmp / 'own-login')
    r = e.run('statusline', stdin=json.dumps({'rate_limits': {'five_hour': {'used_percentage': 30.0, 'resets_at': RESET}}}),
              extra={'CLAUDE_CONFIG_DIR': own, 'AGENT_ORCHESTRATOR_LOG': str(e.tmp)})  # a folder: no row can be added
    check(r.returncode == 0 and r.stdout.startswith('5h 30%'), 'the status line still prints: ' + r.stdout + r.stderr[-300:])
    check(len(list((e.home / 'state' / 'quota').glob('reading-*.json'))) == 1, 'and the reading is still written')


def test_each_login_keeps_its_own_meter():
    from unittest.mock import patch
    import quota_resume as qr
    import prompt_hook
    e = Env()
    own = str(e.tmp / 'own-login')
    log = e.tmp / 'events.jsonl'
    mine = {'CLAUDE_CONFIG_DIR': own, 'AGENT_ORCHESTRATOR_LOG': str(log)}
    heavy = json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent', 'session_id': 'sess-orchestrator',
                        'cwd': str(e.repo)})

    def meter(pct5, extra, pct7=10.0):
        e.run('statusline', extra=extra, stdin=json.dumps({'session_id': 'sess-orchestrator', 'rate_limits': {
            'five_hour': {'used_percentage': pct5, 'resets_at': RESET},
            'seven_day': {'used_percentage': pct7, 'resets_at': T0 + 5 * 86400}}}))

    def launch(extra):
        r = e.run('hook', stdin=heavy, extra=extra)
        return decision(json.loads(r.stdout) if r.stdout.strip() else {})

    meter(20.0, {})
    meter(96.0, mine)
    check(launch({}) == 'allow' and launch(mine) == 'deny', 'use on one login never stops work on the other')
    meter(97.0, mine)
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    check([(r['t'], r['apart']) for r in rows if r['t'] == 'login-meter'] == [('login-meter', True)],
          "a profile login's first meter is counted once: %s" % rows)
    e.run('checkpoint', '--next', 'x', extra=mine)
    row = e.checkpoints()[0]
    check(row.get('login') == own, 'the checkpoint keeps the login it was made on: %s' % row)
    command = qr.resume_command(row)
    check('CLAUDE_CONFIG_DIR=' + own in command and command[:3] == ['env', '-u', 'ANTHROPIC_API_KEY'],
          'the resume starts on that login with no key: %s' % command)
    plain = qr.resume_command({k: v for k, v in row.items() if k != 'login'})
    check('-u' not in plain and not any(a.startswith('CLAUDE_CONFIG_DIR=') for a in plain),
          'a default-login checkpoint resumes as before: %s' % plain)
    check(row['resets_at'] == RESET, 'only its five hour window is full when it stops: %s' % row)
    meter(97.0, mine, pct7=98.0)
    e.run('resume', now=RESET + 200)
    check(e.checkpoints()[0]['resets_at'] == T0 + 5 * 86400, 'its own weekly meter decides when it resumes')
    meter(96.0, {})
    meter(20.0, mine)
    check(launch({}) == 'deny' and launch(mine) == 'allow', 'and the other way round')

    with patch.dict(os.environ, {'AGENT_HOME': str(e.home), 'AGENT_PROMPT_STATE': str(e.tmp / 'prompt-state'),
                                 'QUOTA_NOW': str(T0), 'CLAUDE_CONFIG_DIR': own}), \
            patch.object(qr, 'runtime_of', return_value='claude'), patch.object(qr, 'threshold', return_value=95), \
            patch.object(prompt_hook, 'deferred_context', return_value='') as worker:
        stamp = qr.state() / qr.folder_name('meters-read-at', own)
        stamp.touch()
        qr.write_json(qr.reading_file(own), dict(read_at=T0, windows={'five_hour': dict(pct=20, resets_at=RESET)}))
        qr.post_notice(dict(cwd=str(e.repo), session_id='sess-orchestrator', hook_event_name='PostToolUse'))
        check(worker.call_count == 0, 'a fresh meter of this login starts no reader')


def test_an_older_chat_never_lowers_the_number():
    import quota_resume as qr
    week, five = T0 + 5 * 86400, T0 + 3600
    old = {'accounts': {str(week): {'windows': {'five_hour': dict(pct=60, resets_at=five), 'seven_day': dict(pct=95, resets_at=week)},
                                    'read_at': T0 - 900, 'account': 'one@shop.test'}}}
    os.environ['QUOTA_NOW'] = str(T0)

    def read(pct5, reset5, pct7, sure=False):
        row = qr.account_readings(old, {'five_hour': dict(pct=pct5, resets_at=reset5), 'seven_day': dict(pct=pct7, resets_at=week)},
                                  'one@shop.test', sure)[str(week)]
        return row['windows']['five_hour']['pct'], row['windows']['seven_day']['pct'], T0 - row['read_at']
    check(read(20, five, 79) == (60, 95, 900), 'an older chat changes neither the number nor its time: %r' % (read(20, five, 79),))
    check(read(20, five - 18000, 79) == (60, 95, 900), 'a five hours that ended earlier is older too')
    check(read(61, five, 96) == (61, 96, 0), 'a higher number is the newer one')
    check(read(3, five + 18000, 95) == (3, 95, 0), 'the next five hours start low')
    check(read(20, five, 79, sure=True) == (20, 79, 0), 'a number asked for just now counts as it is')


def test_a_switch_of_login_takes_the_meter_the_stop_and_the_timers_along():
    """25 Dec 2026: after a switch idle sessions kept the old login's 95% stop and its reset, and another profile's login that reset
    two hours earlier was read as this one's room."""
    e = Env()
    signed = e.tmp / 'login.json'
    old, new, wed, sat = 'one@shop.test', 'two@shop.test', T0 + 5 * 86400, T0 + 2 * 86400
    (e.tmp / 'identity.json').write_text(json.dumps({'profiles': {'shop': {'emails': [old, new], 'class': 'work'}, 'mine': {'emails': ['me@home.test'], 'class': 'personal'}}}))
    week = lambda day, hour: {'weekday': day, 'time': hour, 'tz': 'UTC'}
    day = lambda at: dt.datetime.fromtimestamp(at, dt.timezone.utc)
    subs = [dict(provider='anthropic', plan=p, account=a, weekly_reset=week(day(at).strftime('%a'), day(at).strftime('%H:%M')))
            for p, a, at in (('first', old, wed), ('second', new, sat))]
    (e.tmp / 'subscriptions.local.json').write_text(json.dumps({'subscriptions': subs}))
    extra = {'QUOTA_LOGIN_FILE': str(signed), 'AGENT_IDENTITY_FILE': str(e.tmp / 'identity.json')}
    sign = lambda a: signed.write_text(json.dumps({'oauthAccount': {'emailAddress': a.upper()}}))

    def meter(session, pct, reset, now=T0, terminal='t1'):
        return e.run('statusline', now=now, extra=dict(extra, HC_TERMINAL_ID=terminal), stdin=json.dumps({'session_id': session, 'rate_limits': {
            'seven_day': {'used_percentage': pct, 'resets_at': reset}}})).stdout.strip()

    def launch(command=None):
        tool = {'tool_name': 'Bash', 'tool_input': {'command': command}} if command else {'tool_name': 'Agent'}
        r = e.run('hook', stdin=json.dumps(dict(tool, hook_event_name='PreToolUse', session_id='s1', cwd=str(e.repo))), extra=extra)
        return decision(json.loads(r.stdout) if r.stdout.strip() else {})

    def table():
        env = dict(os.environ, AGENT_HOME=str(e.home), QUOTA_NOW=str(T0), AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'subscriptions.local.json'), **extra)
        r = subprocess.run([sys.executable, str(ENGINE.with_name('subscription_balance.py')), 'status', '--json'], capture_output=True, text=True, env=env)
        return {row['plan']: row for row in json.loads(r.stdout)['rows']}

    def with_engine(work):
        from unittest.mock import patch
        import quota_resume as qr
        env = dict(extra, AGENT_HOME=str(e.home), QUOTA_NOW=str(T0), AGENT_QUOTA_NO_SCHEDULER='1', AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'subscriptions.local.json'))
        with patch.dict(os.environ, env):
            return work(qr)

    sign('me@home.test')                      # another profile's login wrote here once, two hours before the second login's reset
    meter('s0', 40, sat - 7200)
    sign(old)
    meter('s1', 88, wed)
    rows = table()
    check(rows['first']['used'] == 88 and rows['second']['used'] is None, 'a login of another profile is never this one\'s room: %s' % rows)
    check(rows['first']['signed_in'] and not rows['second']['signed_in'], 'the table says which login is signed in: %s' % rows)
    meter('s1', 96, wed)
    e.run('checkpoint', '--next', 'x', extra=extra)
    check(launch() == 'deny' and launch('claude -p "/usage" --output-format json') == 'allow' and
          all(launch(c) == 'deny' for c in ('claude -p "build it"', 'claude -p "/usage then build it"', 'claude -p "/usage" && claude -p "build it"', 'claude -p /usage-all')),
          'the stop holds new work and lets the meter be read')
    sign(new)
    check(launch() == 'allow', 'the old login\'s number stops nothing after the switch')
    check(with_engine(lambda qr: qr.follow_login('')) == [], 'no number yet: the timers stay')
    check('96' not in meter('s2', 70, sat, terminal='t2') and launch() == 'allow', 'the new login\'s own number')
    check(meter('s1', 96, wed) == '7d 70%', 'a session that made no request yet shows the login signed in now')
    check(with_engine(lambda qr: (qr.sessions_behind(''), [d for _, d in qr.follow_login('')])) == ([('s0', 't1'), ('s1', 't1')], [T0 - 120]),
          'who still has to follow, and waiting sessions go on at once where there is room')
    check(e.checkpoints()[0]['account'] == new and e.checkpoints()[0]['waited_for'] == wed and e.checkpoints()[0]['resets_at'] == T0 - 120,
          'the checkpoint names its new login and its new time: %s' % e.checkpoints()[0])
    check(with_engine(lambda qr: qr.follow_login('')) == [], 'moved once')
    for name, pct, reset in (('near its stop', 88, sat), ('over its stop', 97, sat)):
        row = dict(e.checkpoints()[0], account=old, resets_at=wed)
        with_engine(lambda qr: qr.save_checkpoint(row))
        meter('s2', pct, sat)
        check([d for _, d in with_engine(lambda qr: qr.follow_login(''))] == [reset], 'a login %s keeps them until its own reset' % name)
    row = dict(e.checkpoints()[0], account=old, resets_at=wed)
    def short(qr):
        saved = qr.read_json(qr.reading_file(''), {})
        qr.save_checkpoint(row)
        qr.record_reading('', {'five_hour': dict(pct=86, resets_at=T0 + 3600), 'seven_day': dict(pct=10, resets_at=sat)}, 's2', sure=True)
        out = [at for _, at in qr.follow_login('')]
        qr.write_json(qr.reading_file(''), saved)
        return out
    check(with_engine(short) == [T0 + 3600], 'a full five hours waits for the five hours, not for the week')
    rows = table()
    check((rows['first']['used'], rows['second']['used']) == (96, 97), 'each login keeps its own number: %s' % rows)

    # the warning: before the stop, once, with the login that has room
    def stale(qr):                            # what is on file when this lands has no address, and idle sessions write on
        saved, week_of = qr.read_json(qr.reading_file(''), {}), lambda pct, at: {'seven_day': dict(pct=pct, resets_at=at)}
        out = []
        try:
            sign(new)
            plain = dict(windows=week_of(90, wed), accounts={str(wed): dict(windows=week_of(90, wed), read_at=T0)}, read_at=T0)
            qr.write_json(qr.reading_file(''), plain)
            qr.record_reading('', week_of(95, wed), 's1')
            out.append(qr.read_json(qr.reading_file(''), {})['accounts'][str(wed)].get('account'))   # a higher number names nobody
            qr.record_reading('', week_of(12, sat), 's2')
            out.append(qr.claude_windows('')['seven_day']['pct'])
            qr.write_json(qr.reading_file(''), dict(windows={}, accounts={str(wed): dict(windows=week_of(90, wed), read_at=T0, account=old)}))
            qr.record_reading('', {'five_hour': dict(pct=97, resets_at=RESET)}, 's1')
            out.append(qr.claude_windows(''))                                                       # a line with no week says not whose it is
            qr.record_reading('', week_of(96, wed + 300), 's2')
            out.append(qr.claude_windows('')['seven_day']['pct'])                                   # two logins five minutes apart
            qr.write_json(qr.reading_file(''), dict(windows={'five_hour': dict(pct=97, resets_at=RESET)},
                                                       accounts={str(wed): dict(windows=week_of(90, wed), read_at=T0), str(sat): dict(windows=week_of(80, sat), read_at=T0, account=old)}))
            out.append(qr.own_windows(''))                                                          # nothing of an unknown login is merged
            return out
        finally:
            qr.write_json(qr.reading_file(''), saved)
            sign(new)
    check(with_engine(stale) == [None, 12, {}, 96, {}], 'whose number a stale line is: %s' % with_engine(stale))

    def nearest(qr):                          # by time only within half an hour, and never the number of another address
        saved = qr.read_json(qr.reading_file(''), {})
        reading = lambda pct, **owner: dict(windows={'seven_day': dict(pct=pct, resets_at=sat)}, read_at=T0, **owner)
        try:
            qr.write_json(qr.reading_file(''), dict(accounts={str(sat - 7200): reading(40), str(wed): reading(50, account=old)}))
            return [bool(qr.claude_account_windows(at, address=a)) for at, a in ((sat, ''), (sat - 7000, ''), (sat - 7000, new), (wed, new), (wed, old), (sat, old))]
        finally:
            qr.write_json(qr.reading_file(''), saved)
    check(with_engine(nearest) == [False, True, True, False, True, True], 'whose number counts: %s' % with_engine(nearest))
    drifted = json.loads((e.tmp / 'subscriptions.local.json').read_text())
    drifted['subscriptions'][0]['weekly_reset'] = week('Mon', '03:00')
    (e.tmp / 'subscriptions.local.json').write_text(json.dumps(drifted))
    check(table()['first']['used'] == 96, 'an address finds its number when the listed reset is wrong: %s' % table()['first'])
    drifted['subscriptions'].append(dict(provider='anthropic', plan='home', account='me@home.test', weekly_reset=week(day(sat - 7200).strftime('%a'), day(sat - 7200).strftime('%H:%M'))))
    (e.tmp / 'subscriptions.local.json').write_text(json.dumps(drifted))

    e2 = Env()
    e2_state = {'AGENT_HOME': str(e2.home)}
    sign('me@home.test')                      # the emptiest login of all belongs to another profile
    e2.run('statusline', extra=dict(extra, **e2_state), stdin=json.dumps({'session_id': 'z', 'rate_limits': {'seven_day': {'used_percentage': 3, 'resets_at': sat - 7200}}}))
    sign(new)
    e2.run('statusline', extra=dict(extra, **e2_state), stdin=json.dumps({'session_id': 'a', 'rate_limits': {'seven_day': {'used_percentage': 30, 'resets_at': sat}}}))
    sign(old)
    for pct, warned in ((84, False), (86, True), (87, False)):
        e2.run('statusline', extra=dict(extra, **e2_state), stdin=json.dumps({'session_id': 'b', 'rate_limits': {'seven_day': {'used_percentage': pct, 'resets_at': wed}}}))
        extra2 = dict(extra, **e2_state)
        from unittest.mock import patch
        import quota_resume as qr
        with patch.dict(os.environ, dict(extra2, QUOTA_NOW=str(T0), AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'subscriptions.local.json'))):
            text = qr.login_warning('')
            with patch.object(qr, 'read_claude_meter', side_effect=OSError('no answer')):
                check(qr.room_for_a_run('') == (pct < 92), 'a run of many model calls ends three points before the stop of a week: %d%%' % pct)
        check(bool(text) == warned, 'one warning ten points before the stop: %d%% %r' % (pct, text))
        check(not warned or 'switch shop to ' + new in text and '30% used' in text and 'me@home' not in text, 'it names the login with room: %s' % text)
    with patch.dict(os.environ, dict(extra2, QUOTA_NOW=str(T0), AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'subscriptions.local.json'))):
        for five, seven, goes in ((40, 85, True), (40, 91, True), (40, 92, False), (85, 10, False)):  # a run costs far less of the week
            with patch.object(qr, 'read_claude_meter', side_effect=OSError('no answer')), patch.object(qr, 'claude_windows', return_value={
                  'five_hour': {'pct': five, 'resets_at': T0 + 9e9}, 'seven_day': {'pct': seven, 'resets_at': T0 + 9e9}}):
                check(qr.room_for_a_run('') == goes, 'five hours %d%%, week %d%%' % (five, seven))
    check(qr.unread_limits('Current session: 0% used') == [] and qr.unread_limits('Current session: 9% used') != [], 'an unused window has no reset time yet')


def every_limit_of_an_account():
    """26 Dec 2026: one login reports two limits, another a week per model, a spend limit or more Codex limits. The rest was dropped."""
    e, bins = Env(), None
    bins = e.tmp / 'bins'
    bins.mkdir()
    week = (T0 + 5 * 86400) // 3600 * 3600   # resets fall on a full hour, and /usage names no minutes

    def meters(fable, session=20, extra=''):
        stamp = dt.datetime.fromtimestamp(week, dt.timezone.utc).strftime('%b %d at %I%p (UTC)').replace(' 0', ' ').replace('AM', 'am').replace('PM', 'pm')
        text = ('Current session: %d%% used · 1h of 5h · resets 11:59pm (UTC)\nCurrent week (all models): 46%% used · day 2 of 7 · resets %s\n'
                'Current week (%s): %d%% used · resets %s\n%s' % (session, stamp, 'Fable', fable, stamp, extra))
        (bins / 'claude').write_text('#!/bin/sh\ncat <<\'X\'\n%s\nX\n' % json.dumps({'num_turns': 0, 'total_cost_usd': 0, 'result': text}))
        win = lambda pct: {'usedPercent': pct, 'windowDurationMins': 10080, 'resetsAt': week}  # noqa: E731
        reply = {'id': 2, 'result': {'rateLimits': {'limitId': 'codex', 'primary': win(30), 'secondary': None, 'planType': 'pro',
                 'individualLimit': {'limit': '10', 'used': '4', 'remainingPercent': 60, 'resetsAt': week}},
                 'rateLimitsByLimitId': {'codex': {'primary': win(30)}, 'x': {'limitName': 'x', 'normalModelSlug': 'gpt-mini', 'primary': win(99)}}}}
        (bins / 'codex').write_text("#!/bin/sh\nread a; read b; read c\necho '%s'\n" % json.dumps(reply))
        for name in ('claude', 'codex'):
            (bins / name).chmod(0o755)
        return e.run('read', extra={'AGENT_DELEGATED_WORKER': '1', 'PATH': '%s:%s' % (bins, os.environ['PATH'])}).stdout

    def line(model, pct5=20.0, **more):
        return e.run('statusline', stdin=json.dumps({'session_id': 'sess-orchestrator', 'model': {'id': model}, 'rate_limits': {
            'five_hour': {'used_percentage': pct5, 'resets_at': RESET}, 'seven_day': {'used_percentage': 46.0, 'resets_at': week}, **more}})).stdout

    def start(**tool_input):
        return decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent' if 'command' not in tool_input else 'Bash', 'tool_input': tool_input}))
    out = meters(97)
    for said in ('5h 20%', '7d 46%', '7d Fable 97%', 'codex 30%', 'codex spend limit 40%', 'gpt-mini 99%'):
        check(said in out, 'read names every limit, missing %s: %s' % (said, out))
    out = line('claude-opus-5-6')
    check('7d Fable 97%' in out and 'soft stop' not in out, 'the status line keeps what only /usage names, and Opus goes on: ' + out)
    check(start() == 'allow' and start(model='fable') == 'deny' and start(model='opus') == 'allow', 'a launch is judged on the model it names')
    check(start(command='claude -p --model claude-fable-5-2 "x"') == 'deny' and start(command='claude -p --model opus "x"') == 'allow', 'also in a command')
    check(start(command='codex exec "x"') == 'allow' or start(command='codex exec -m gpt-5 "x"') == 'allow', 'a full limit of one Codex model leaves the others')
    warned = e.hook({'hook_event_name': 'UserPromptSubmit', 'prompt': 'hi'})
    check('SOFT STOP' not in json.dumps(warned), 'an Opus session is not stopped by a full Fable week')
    check('soft stop' in line('claude-fable-5-2') and start() == 'deny' and start(model='opus') == 'allow', 'a Fable session stops, and may still start Opus')
    text = json.dumps(e.hook({'hook_event_name': 'UserPromptSubmit', 'prompt': 'hi'}))
    check('7d Fable at 97%' in text, 'the stop names the limit: ' + text)
    e.run('checkpoint', '--next', 'go on')
    check(e.checkpoints() and e.checkpoints()[0]['window'] == 'week:Fable' and abs(e.checkpoints()[0]['resets_at'] - week) < 3600, 'its checkpoint waits for that limit')
    check('soft stop' in line('claude-opus-5-6', spend_limit={'used_percentage': 96.0, 'resets_at': week}) and start(model='opus') == 'deny', 'a spend limit holds for every model')
    e = Env()
    out = meters(10, extra='Current month: 12% used, renews soon\n')
    check('nobody here can read: Current month: 12% used' in out, 'a limit in new words is named: ' + out)
    meters(99)
    meters(5)
    check('7d Fable 5%' in line('claude-fable-5-2'), 'a sure read replaces the number of one model')
    check('soft stop' in line('claude-opus-5-6', pct5=96.0), 'the 5-hour limit stops as before')


def test_his_typed_limit_holds_for_one_plan_until_its_week_resets():
    """An order for one plan and one week answered for every plan and never ended."""
    import human_record
    import quota_resume as qr
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as folder:
        root, week = Path(folder), T0 + 2 * 86400
        plans = {org: dict(account='you@shop.test', organization=org) for org in ('org-a', 'org-b')}
        (root / 'subs.json').write_text(json.dumps({'subscriptions': [dict(provider='anthropic', plan=org, **key) for org, key in plans.items()]
                                                    + [{'provider': 'openai', 'plan': 'Pro'}]}))
        (root / 'login.json').write_text(json.dumps({'oauthAccount': {'emailAddress': 'you@shop.test', 'organizationUuid': 'org-a'}}))
        at = lambda now: patch.dict(os.environ, AGENT_HOME=folder, QUOTA_NOW=str(now), AGENT_QUOTA_NO_SCHEDULER='1', QUOTA_LOGIN_FILE=str(root / 'login.json'),
                                    AGENT_SUBSCRIPTIONS_FILE=str(root / 'subs.json'), AGENT_IDENTITY_FILE=str(root / 'none.json'), QUOTA_CODEX_SESSIONS=folder)
        stops = lambda: [qr.threshold('claude'), *(qr.threshold('claude', plan=key) for key in plans.values()), qr.threshold('codex')]
        said = lambda *args: qr.main(['stop-at', *args])
        with at(T0), patch.object(human_record, 'typed_message', return_value=None):
            check(said('50', '--words', 'only use to 50') == 2, 'words he never typed change nothing')
        with at(T0), patch.object(human_record, 'typed_message', side_effect=lambda words, hours: words):
            qr.record_reading('', {'seven_day': dict(pct=20, resets_at=week)}, 'usage-command', sure=True)
            check(said('99', '--words', 'go to 99') == 2, 'without explicit extra usage OFF, Claude 99 is refused')
            check(said('97', '--words', 'you can go to 96') == 2, 'his words name another number')
            check(said('50', '--hours', '200', '--words', 'only use to 50') == 2, 'an occasion is a week at most')
            check(stops() == [95, 95, 95, 95], 'nothing was set yet: %s' % stops())
            check(said('50', '--words', 'only use to 50') == 0 and stops() == [50, 50, 95, 95], 'it holds for the plan it was said for: %s' % stops())
            check(said('97', '--runtime', 'codex', '--words', 'codex can go to 97') == 0 and stops() == [50, 50, 95, 97], 'one plan each: %s' % stops())
        with at(week + 1):
            check(stops()[:3] == [95, 95, 95], 'it ends when the week of that plan resets: %s' % stops())
        with at(T0 + 7 * 86400 + 1):
            check(stops() == [95] * 4, 'with no known reset it ends after a week')


def test_claude_can_reach_100_only_with_fresh_exact_extra_usage_off():
    """Synthetic native metadata only. Codex keeps its 98 ceiling and credit guard."""
    import copy
    import human_record
    import quota_resume as qr
    import subscription_balance
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        login = root / 'login.json'
        key = dict(account='you@shop.test', organization='org-a')
        (root / 'subs.json').write_text(json.dumps({'subscriptions': [dict(provider='anthropic', **key)]}))
        good = {'oauthAccount': {'emailAddress': key['account'], 'organizationUuid': key['organization'],
                                'accountUuid': 'account-a', 'hasExtraUsageEnabled': False},
                'cachedUsageUtilization': {'accountUuid': 'account-a', 'fetchedAtMs': T0 * 1000,
                                          'utilization': {'extra_usage': {'is_enabled': False, 'user_disabled': True}}}}
        env = dict(AGENT_HOME=folder, QUOTA_NOW=str(T0), CLAUDE_CONFIG_DIR='', QUOTA_LOGIN_FILE=str(login),
                   AGENT_SUBSCRIPTIONS_FILE=str(root / 'subs.json'), AGENT_IDENTITY_FILE=str(root / 'none.json'))
        def save(data):
            login.write_text(json.dumps(data))
        def said(pct=100, words='go to 100 i already told you', runtime='claude'):
            selector = ['--account', key['account'], '--organization', key['organization']] if runtime == 'claude' else []
            return qr.main(['stop-at', str(pct), '--runtime', runtime, '--hours', '1', '--words', words, *selector])
        with patch.dict(os.environ, env), patch.object(human_record, 'typed_message', return_value='native words') as typed, \
                patch.object(subscription_balance, 'week_end', return_value=RESET):
            save(good)
            check(qr.threshold('claude') == 95, 'explicit OFF alone changes no default')
            check(said() == 0 and qr.threshold('claude') == 100, 'his native 100 applies to this exact Claude plan')
            meter = lambda pct: {'five_hour': dict(pct=pct, resets_at=RESET)}
            check(qr.soft_stop('claude', meter(99.9), model='opus') is None, '99.x may start under his 100 stop')
            check(qr.soft_stop('claude', meter(100), model='opus') is not None, '100 still stops')
            for other in (dict(key, account='other@shop.test'), dict(key, organization='org-b'), dict(key, organization='')):
                check(qr.threshold('claude', plan=other) == 95, 'another or unknown plan borrows no higher stop')
            variants = [None, [], {}, {'oauthAccount': []}]
            for path, value in ((('oauthAccount', 'hasExtraUsageEnabled'), True),
                                (('oauthAccount', 'hasExtraUsageEnabled'), None),
                                (('oauthAccount', 'organizationUuid'), 'org-b'),
                                (('oauthAccount', 'emailAddress'), 'other@shop.test'),
                                (('oauthAccount', 'accountUuid'), ''),
                                (('cachedUsageUtilization', 'accountUuid'), 'other-account'),
                                (('cachedUsageUtilization', 'fetchedAtMs'), (T0 - qr.EXTRA_USAGE_MAX_AGE - 1) * 1000),
                                (('cachedUsageUtilization', 'fetchedAtMs'), (T0 + 1) * 1000),
                                (('cachedUsageUtilization', 'fetchedAtMs'), 'now'),
                                (('cachedUsageUtilization', 'utilization'), []),
                                (('cachedUsageUtilization', 'utilization', 'extra_usage', 'is_enabled'), True),
                                (('cachedUsageUtilization', 'utilization', 'extra_usage', 'is_enabled'), None),
                                (('cachedUsageUtilization', 'utilization', 'extra_usage', 'user_disabled'), False)):
                broken = copy.deepcopy(good)
                node = broken
                for part in path[:-1]:
                    node = node[part]
                node[path[-1]] = value
                variants.append(broken)
            for data in variants:
                save(data)
                check(qr.threshold('claude', plan=key) == 95 and said() == 2,
                      'missing, on, conflicting, stale or wrong-login metadata fails closed at use and write')
            save(good)
            for pct, words, runtime in ((99, 'go to 100', 'claude'), (100.1, 'go to 100.1', 'claude'),
                                        (100, 'go to 100.5', 'claude'), (100, 'go to 100', 'codex'),
                                        (99, 'go to 99', 'codex')):
                check(said(pct, words, runtime) == 2, 'different number, above 100 and Codex higher stops are refused')
            typed.return_value = None
            check(said() == 2, 'no native word grants no stop')
            typed.return_value = 'native words'
            check(said(98.5, 'go to 98.5') == 0 and qr.threshold('claude') == 98.5, 'fractional higher stops retain their exact number')
            check(said(50, 'only use to 50') == 0 and qr.threshold('claude') == 50, 'lower typed stops remain supported')
            check(said() == 0, 'restore synthetic occasion')
            with patch.dict(os.environ, QUOTA_NOW=str(RESET)):
                check(qr.threshold('claude') == 95, 'the higher occasion expires')
            for broken in (dict(runtime='codex', **key, pct=100, until=RESET, words='go to 100'),
                           dict(runtime='claude', **key, pct='100', until=RESET, words='go to 100'),
                           dict(runtime='claude', **key, pct=100, until=float('inf'), words='go to 100'),
                           dict(runtime='claude', **key, pct=float('nan'), until=RESET, words='go to 100'),
                           dict(runtime='claude', **key, pct=101, until=RESET, words='go to 101')):
                qr.write_json(qr.state() / 'stop-at.json', [broken])
                check(qr.threshold('claude') == 95 and qr.threshold('codex') == 95, 'malformed or Codex rows cannot grant 100')
            check(qr.CREDIT_GUARD == 98, 'the Codex credit guard is unchanged')


def test_the_stop_names_the_number_of_the_plan_it_speaks_of():
    """30 Dec 2026: the stop of one plan was printed beside the use of another."""
    import quota_resume as qr
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, AGENT_HOME=folder, QUOTA_NOW=str(T0), QUOTA_LOGIN_FILE=folder + '/none.json',
                                                             AGENT_SUBSCRIPTIONS_FILE=folder + '/none.json'):
        qr.write_json(qr.state() / 'stop-at.json', [dict(runtime='claude', account='', organization='', pct=50, until=RESET, words='x')])
        meter = lambda pct: {'primary': dict(pct=pct, resets_at=RESET)}
        check(qr.threshold('claude') == 50 and qr.soft_stop('codex', meter(93)) is None, "another plan's 50 stops no Codex work at 93")
        check('codex at 96% (threshold 95%)' in qr.stop_text(qr.soft_stop('codex', meter(96)), 'codex'), 'its own number stands in the text')


def test_an_idle_lead_gets_its_saved_restart():
    """A chat saved itself only at a tool call or a prompt after the stop: an idle lead had neither and stayed down after the reset."""
    import agent_roles
    import quota_resume as qr
    from unittest.mock import patch
    e = Env()
    (e.tmp / 'projects' / 'p').mkdir(parents=True)
    for chat in ('lead', 'top', 'worker', 'before'):
        (e.tmp / 'projects' / 'p' / (chat + '.jsonl')).write_text(json.dumps({'cwd': '/gone'}) + '\n' + json.dumps({'type': 'user', 'cwd': str(e.repo)}) + '\n')
    env = dict(AGENT_HOME=str(e.home), QUOTA_NOW=str(T0), AGENT_QUOTA_NO_SCHEDULER='1', QUOTA_CLAUDE_PROJECTS=str(e.tmp / 'projects'),
               QUOTA_LOGIN_FILE=str(e.tmp / 'none.json'), AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'none.json'))
    seats = {'tops': {'t1'}, 'subs': {'t2': {}}, 'terms': {}}
    waiting = lambda: {c['session']: (c['terminal'], c['cwd'], c['resets_at']) for c in qr.checkpoints() if c['status'] == 'pending'}
    with patch.dict(os.environ, env), patch.object(agent_roles, 'seats', return_value=seats):
        for pct, want in ((94.0, {}), (95.0, {'top': ('t1', str(e.repo), RESET), 'lead': ('t2', str(e.repo), RESET)})):
            for terminal, chat in (('t2', 'before'), ('t1', 'top'), ('t2', 'lead'), ('t3', 'worker')):
                with patch.dict(os.environ, HC_TERMINAL_ID=terminal, QUOTA_NOW=str(T0 - 60 if chat == 'before' else T0)):
                    qr.record_reading('', {'five_hour': dict(pct=pct, resets_at=RESET)}, chat)
            qr.main(['save-leads'])
            check(waiting() == want, 'saved at %d%%: %s' % (pct, waiting()))
        check((qr.read_json(qr.state() / 'timer.json') or {}).get('due') == RESET + qr.GRACE, 'the timer is set')
        lead = lambda: next(c for c in qr.checkpoints() if c['session'] == 'lead')
        check(qr.has_checkpoint('lead', RESET) and not qr.has_checkpoint('lead', RESET, own=True), 'a restart kept for it is no stop it was told of')
        qr.save_checkpoint(dict(lead(), next='its own return point'))
        with patch.dict(os.environ, HC_TERMINAL_ID='t3'):
            qr.record_reading('', {'five_hour': dict(pct=96.0, resets_at=RESET), 'seven_day': dict(pct=96.0, resets_at=RESET + 86400)}, 'worker')
        qr.main(['save-leads'])
        check(lead()['next'] == 'its own return point', 'a later full week takes no return point away: %s' % lead())
        for path in (e.home / 'state/quota/checkpoints').glob('*.json'):
            path.unlink()
        seats['terms'] = {'t2': {'live': True, 'working': True}}
        qr.main(['save-leads'])
        check(set(waiting()) == {'top'}, 'a lead at work is left to save itself: %s' % waiting())
    with patch.dict(os.environ, env), patch.object(qr, 'no_scheduler', return_value=False), patch.object(qr.subprocess, 'Popen') as started:
        qr.leads_in_background('')
        qr.leads_in_background('')
        check(started.call_count == 1 and started.call_args[0][0][-1] == 'save-leads', 'a status line starts it once and does not wait')


def test_the_notice_reaches_a_lead_that_has_a_saved_restart():
    """30 Dec 2026: a lead at work held a restart saved for it, so nobody told it to commit and stop."""
    from time import monotonic, sleep
    e = Env()
    e.statusline(96.0)
    e.run('checkpoint', '--next', 'x')
    path = next((e.home / 'state/quota/checkpoints').glob('*.json'))
    path.write_text(json.dumps(dict(json.loads(path.read_text()), reason='idle-lead')))
    post, note, deadline = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash'}, {}, monotonic() + 5
    while not note and monotonic() < deadline:
        note = e.hook(post)
        sleep(.05)
    check('QUOTA SOFT STOP' in json.dumps(note), 'the lead is told to commit and stop: %s' % note)


def test_a_closed_lead_stays_closed_and_a_cleared_one_gets_one_prompt():
    """30 Dec 2026: the restart kept for an idle lead opened a chat somebody had closed, and a cleared terminal got two prompts."""
    import agent_roles
    import quota_resume as qr
    from unittest.mock import patch
    e = Env()
    env = dict(AGENT_HOME=str(e.home), QUOTA_NOW=str(RESET + 200), AGENT_QUOTA_NO_SCHEDULER='1', QUOTA_CODEX_SESSIONS=str(e.tmp / 'codex'),
               QUOTA_LOGIN_FILE=str(e.tmp / 'none.json'), AGENT_SUBSCRIPTIONS_FILE=str(e.tmp / 'none.json'))

    def resumed(rows, terms, started=0):
        for path in (e.home / 'state/quota/checkpoints').glob('*.json'):
            path.unlink()
        for n, row in enumerate(rows):
            qr.save_checkpoint(dict(dict(id='c%d' % n, session='c%d' % n, status='pending', machine=qr.machine(), runtime='claude', cwd=str(e.repo),
                                         resets_at=RESET, created_at=T0 + n, reason='idle-lead'), **row))
        sent = []
        with patch.object(agent_roles, 'seats', return_value=terms if terms is None else {'terms': terms}), \
                patch.object(qr, 'machine_started', return_value=started), patch.object(qr, 'rebalance'), \
                patch.object(qr, 'live_terminal', side_effect=lambda row: sent.append((row['id'], row.get('next'))) or ''):
            qr.main(['resume'])
        return sent, {c['id']: c['status'] for c in qr.checkpoints()}

    with patch.dict(os.environ, env):
        lead = dict(terminal='t2')
        check(resumed([lead], {'t1': {'live': True}}) == ([], {'c0': 'closed'}), 'closed on purpose stays closed')
        check(resumed([lead], {'t2': {'live': True}})[0] == [('c0', None)], 'one that is there gets its prompt')
        check(resumed([lead], {}, started=T0 + 60)[0] == [('c0', None)], 'after a restart of the machine it comes back')
        check(resumed([lead], None) == ([], {'c0': 'pending'}), 'unread terminals decide nothing')
        check(resumed([dict(lead, reason='checkpoint')], {})[0] == [('c0', None)], 'a chat that saved itself comes back as before')
        check(resumed([dict(lead, reason='checkpoint', next='go on with A'), lead], {'t2': {'live': True}}) == (
            [('c1', 'go on with A')], {'c0': 'replaced', 'c1': 'resumed'}), 'a cleared terminal gets one prompt, with the return point')
        codex = dict(terminal='t3', runtime='codex', reason='checkpoint')
        qr.write_json(qr.state() / 'codex-reading.json', {'read_at': RESET + 100, 'windows': {'primary': {'pct': 1.0, 'resets_at': RESET + 9000}}})
        with patch.object(qr, 'read_codex_meter', side_effect=OSError) as read:
            check(resumed([codex], {}) == ([], {'c0': 'pending'}), 'Codex waits for a fresh read')
            read.side_effect = lambda **kw: qr.codex_windows()
            check(resumed([codex], {})[0] == [('c0', None)], 'and starts once it is read')
        helper = dict(lead, reason='checkpoint', next='count the files', worker_environment={'AGENT_DELEGATED_WORKER': '1'})
        check(resumed([dict(lead, reason='checkpoint'), helper], {'t2': {'live': True}}) == ([('c0', None)], {'c0': 'resumed', 'c1': 'replaced'}),
              'a helper saved later in the terminal takes neither the place nor the return point of its lead')
        worker = dict(lead, reason='checkpoint', worker_environment={'AGENT_DELEGATED_WORKER': '1', 'AGENT_WORKER_LAUNCH_ID': 'l1'})
        check(resumed([worker, helper], {'t2': {'live': True}}) == ([('c0', None)], {'c0': 'resumed', 'c1': 'replaced'}), 'nor those of a worker')
        check(resumed([dict(worker, next='go on with B'), worker], {'t2': {'live': True}})[0] == [('c1', 'go on with B')], 'a cleared worker hands its own on')
        check(0 < qr.machine_started() < dt.datetime.now().timestamp(), 'this machine says when it started')


def test_a_broken_limit_of_his_leaves_the_one_number():
    import quota_resume as qr
    from unittest.mock import patch
    e = Env()
    good = dict(runtime='codex', account='', organization='', pct=50, until=T0 + 60, words='x')
    with patch.dict(os.environ, AGENT_HOME=str(e.home), QUOTA_NOW=str(T0), QUOTA_LOGIN_FILE=str(e.tmp / 'none.json')):
        for broken in ({}, 'x', None, dict(good, until='soon'), dict(good, pct=None), dict(good, pct='50'), dict(good, pct=0), dict(good, pct=100),
                       dict(good, account=None), {k: v for k, v in good.items() if k != 'words'}):
            qr.write_json(qr.state() / 'stop-at.json', [broken])
            check(qr.threshold('codex') == 95 and qr.said_stops() == [], 'a broken row counts for nothing: %s' % broken)
        qr.write_json(qr.state() / 'stop-at.json', ['x', good])
        check(len(qr.said_stops()) == 1, 'and hides no sound one')


def test_codex_never_draws_paid_credits():
    """Past 100 Codex pays with credits by itself. A start meets the one number and needs a meter; a running chat meets 98 at every event."""
    import quota_resume as qr
    from unittest.mock import patch
    e = Env()
    e.statusline(10.0)
    folder, record = e.home / 'state' / 'quota', e.tmp / 'chat.jsonl'
    ask = lambda command: decision(e.hook({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'tool_input': {'command': command}}))
    starts = ('codex exec "x"', 'codex review --base main', 'codex resume abc', 'python3 ~/.agents/bin/codex_print.py x')

    def meter(pct, at=T0):
        (folder / 'codex-reading.json').write_text(json.dumps({'read_at': at, 'credits_balance': '7', 'windows': {'primary': {'pct': pct, 'resets_at': RESET}}}))

    def used(pct, at=T0 + 5):
        record.write_text(json.dumps({'timestamp': dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(), 'payload': {'rate_limits': {
            'limit_id': 'codex', 'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': RESET}, 'secondary': None, 'plan_type': 'pro'}}},
            separators=(',', ':')) + '\n')

    check({ask(c) for c in starts} == {'deny'}, 'an unread meter starts nothing on Codex')
    meter(94.0)
    check({ask(c) for c in starts} == {'allow'}, 'under the stop all of them start')
    meter(95.0)
    check({ask(c) for c in starts} == {'deny'}, 'at the stop none does')
    env = dict(AGENT_HOME=str(e.home), QUOTA_NOW=str(T0 + 10), QUOTA_CODEX_SESSIONS=str(e.tmp / 'codex'), AGENT_QUOTA_NO_SCHEDULER='1',
               QUOTA_LOGIN_FILE=str(e.tmp / 'none.json'))
    with patch.dict(os.environ, env), patch.object(qr, 'read_codex_meter', side_effect=OSError) as read:
        def fresh(pct):
            meter(pct, T0 + 10)
            return qr.codex_windows()
        meter(10.0)
        check(qr.codex_start_refusal() == qr.CODEX_UNREAD and read.called, 'a read that fails starts nothing, whatever stands on file')
        read.side_effect = lambda **kw: fresh(99.0)
        check('99%' in qr.codex_start_refusal(), 'another machine used the login up since the low number on file')
        read.side_effect = lambda **kw: fresh(10.0)
        check(qr.codex_start_refusal() == '', 'a read that gives room starts it')
        meter(10.0)
        chat = dict(session_id='c', transcript_path=str(record), tool_input={'command': 'git status'})
        used(97.9)
        events = ('PreToolUse', 'PostToolUse', 'UserPromptSubmit', 'Stop', 'SubagentStop', 'PreCompact', 'SessionStart')
        check([qr.credit_answer(event, chat) for event in events] == [{}] * 7, 'under 98 a running chat goes on')
        check(json.loads((folder / 'codex-reading.json').read_text()) == {'read_at': T0 + 5, 'credits_balance': '7', 'windows': {
            'primary': {'pct': 97.9, 'resets_at': RESET, 'window_minutes': 300}}}, 'its number is there for every other reader')
        used(98.0, T0 + 6)
        said = {event: qr.credit_answer(event, dict(chat, source='compact')) for event in events}
        check(decision(said['PreToolUse']) == 'deny' and said['UserPromptSubmit'].get('decision') == 'block' and 'CODEX STOPS HERE' in json.dumps(said['PostToolUse'])
              and all(said[event].get('continue') is False for event in ('Stop', 'SubagentStop', 'PreCompact', 'SessionStart')), 'at 98 every event stops it: %s' % said)
        check(qr.credit_answer('SessionStart', dict(chat, source='startup')) == {}, 'an empty new chat may open')
        named = re.search(r'`(python3 [^`]+)`', json.dumps(said['PostToolUse']).replace('\\"', '"'))[1]
        ask_save = lambda command: decision(qr.credit_answer('PreToolUse', dict(chat, tool_input={'command': command})))
        for other in ('make x && ' + named, named + '; make x', named + ' | sh', named + ' > a.txt', named + '\nmake x', named.replace('<first', '$(make x) <first'),
                      named.replace('<first', '`make x` <first'), named.replace('--session c', '--session d'), named.replace('--session c ', ''),
                      named + ' --session d', named + ' --session=d', named + ' --sess d'):
            check(ask_save(other) == 'deny', 'only the save of this chat runs, and by itself: %s' % other)
        check(ask_save(named) == 'allow', 'it may save its return point: %s' % named)
        (e.repo / 'a.txt').write_text('unfinished')
        saved = e.run(*shlex.split(named)[2:], now=T0 + 10)
        row = next((c for c in e.checkpoints() if c['session'] == 'c'), {})
        check(saved.returncode == 0 and (row.get('runtime'), row.get('resets_at'), row.get('next')) == ('codex', RESET, '<first action after the reset>'),
              'the named command saves this chat, unfinished work or not: %s %s' % (saved.stdout, row))
        check([str(w) for w in qr.resume_command(row) if w in ('resume', 'c', '--last')] == ['resume', 'c'], 'and that very chat goes on: %s' % qr.resume_command(row))
        check(ask_save(named) == 'deny', 'once')
        for broken in ({'primary': {}}, {'primary': {'pct': 99}}, {'primary': {'resets_at': RESET}}, {'primary': None}, ['x'], 'x'):
            (folder / 'codex-reading.json').write_text(json.dumps({'read_at': T0 + 9, 'windows': broken}))
            check(qr.codex_live() == {} and [qr.credit_answer(event, dict(chat, transcript_path='')) for event in events] == [{}] * 7, 'unread, and no crash: %s' % broken)
        read.side_effect = lambda **kw: fresh(99.0)
        (folder / 'codex-asked.json').unlink()   # the unread numbers above asked already
        meter(10.0, T0 - 7 * 3600)
        check(decision(qr.credit_answer('PreToolUse', dict(chat, session_id='e', transcript_path=''))) == 'deny', 'a chat beside a seven hour old number asks anew')
        (folder / 'codex-asked.json').unlink()
        meter(10.0, T0 - 7 * 3600)
        read.reset_mock(side_effect=True)
        read.side_effect = OSError
        for at, asked in ((T0 + 10, 1), (T0 + 60, 1), (T0 + 70, 2)):
            with patch.dict(os.environ, QUOTA_NOW=str(at)):
                qr.credit_answer('PreToolUse', dict(chat, transcript_path=''))
            check(read.call_count == asked, 'a read that failed is tried again after a minute, not at each tool call: %d at %d' % (read.call_count, at))
        used(98.0, T0 + 20)
        with patch.dict(os.environ, QUOTA_NOW=str(RESET + 1)):
            check(qr.credit_answer('PreToolUse', chat) == {}, 'after the reset it goes on')
    meter(98.0)
    blocked = e.run('credit-hook', stdin=json.dumps({'session_id': 'c', 'prompt': 'go on'}))
    check('"decision": "block"' in blocked.stdout, 'the prompt hook answers in the words Codex obeys: ' + blocked.stdout)


def test_the_linux_timer_is_there_after_a_reboot():
    """30 Dec 2026: a server restarted, its in-memory timer was gone and the saved chats waited."""
    import quota_resume as qr
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as temp:
        units, calls = Path(temp) / 'units', []
        env = dict(AGENT_HOME=temp, QUOTA_NOW=str(T0), AGENT_SYSTEMD_USER_DIR=str(units))
        with patch.dict(os.environ, env), patch.object(qr, 'no_scheduler', return_value=False), patch.object(qr.sys, 'platform', 'linux'), \
                patch.object(qr.shutil, 'which', return_value='/usr/bin/systemctl'), \
                patch.object(qr.subprocess, 'run', side_effect=lambda cmd, **kw: calls.append(cmd[2:])):
            qr.save_checkpoint(dict(id='a', status='pending', machine=qr.machine(), resets_at=RESET))
            qr.arm()
            timer, service = ((units / (qr.UNIT + end)).read_text() for end in ('.timer', '.service'))
            stamp = dt.datetime.fromtimestamp(RESET + qr.GRACE, dt.timezone.utc).strftime('OnCalendar=%Y-%m-%d %H:%M:%S UTC')
            check(stamp in timer and 'Persistent=true' in timer and 'WantedBy=timers.target' in timer and 'resume --timer' in service, timer + service)
            check(calls == [['stop', qr.UNIT + '.timer'], ['daemon-reload'], ['enable', '--now', qr.UNIT + '.timer']], 'started in order: %s' % calls)
            qr.save_checkpoint(dict(id='a', status='resumed', machine=qr.machine(), resets_at=RESET))
            qr.arm()
            check(not list(units.iterdir()) and ['disable', '--now', qr.UNIT + '.timer'] in calls, 'after the last chat nothing is left: %s' % calls)


def test_a_sure_reading_says_how_far_the_number_in_use_was_off():
    """The number in use is measured against each sure reading; an old or unknown one gives no row, never a pass."""
    from unittest.mock import patch
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as temp:
        root, week = Path(temp), T0 + 2 * 86400
        (root / 'identity.json').write_text('{}')
        (root / 'login.json').write_text(json.dumps({'oauthAccount': {'emailAddress': 'you@acme.example', 'organizationUuid': '0000-b'}}))
        env = dict(AGENT_HOME=str(root), QUOTA_LOGIN_FILE=str(root / 'login.json'), AGENT_IDENTITY_FILE=str(root / 'identity.json'),
                   AGENT_SUBSCRIPTIONS_FILE=str(root / 'none.json'), AGENT_ORCHESTRATOR_LOG=str(root / 'log.jsonl'),
                   AGENT_QUOTA_NO_SCHEDULER='1', CLAUDE_CONFIG_DIR='')

        def sure(pct, at):
            with patch.dict(os.environ, dict(env, QUOTA_NOW=str(at))):
                qr.record_reading('', {'seven_day': dict(pct=pct, resets_at=week)}, 'usage-command', sure=True)
            log = root / 'log.jsonl'
            rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return [(r['gap'], r['wrong_plan']) for r in rows if r['t'] == 'meter-check']

        check(sure(1, T0) == [], 'no number was in use yet: no row')
        check(sure(3, T0 + 1800) == [(2, 0)], 'two points in half an hour is the same plan')
        check(sure(87, T0 + 3000) == [(2, 0), (84, 1)], 'a jump of 84 points came from another plan')
        check(len(sure(88, T0 + 3000 + 3601)) == 2, 'a number over an hour old is not judged')


def test_one_address_two_organizations_never_share_a_meter():
    """One second, two reset rows: idle writes cannot lend the other organization's quota or its age."""
    import contextlib
    import io
    from unittest.mock import patch
    import quota_resume as qr
    import subscription_balance as balance
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        account, first, second = 'you@acme.example', '0000-a', '0000-b'
        login_file, subs = root / 'login.json', root / 'subs.json'
        first_week, second_week = T0 + 86400, T0 + 2 * 86400
        ident = root / 'identity.json'
        ident.write_text('{}')
        subs.write_text(json.dumps({'subscriptions': [dict(provider='anthropic', plan=plan, account=account,
              organization=org) for org, plan in ((first, 'max'), (second, 'team'))]}))
        env = dict(AGENT_HOME=str(root), QUOTA_LOGIN_FILE=str(login_file), AGENT_IDENTITY_FILE=str(ident),
                   AGENT_SUBSCRIPTIONS_FILE=str(subs), QUOTA_NOW=str(T0), AGENT_QUOTA_NO_SCHEDULER='1', CLAUDE_CONFIG_DIR='')

        def sign(org, kind='team'):
            login_file.write_text(json.dumps({'oauthAccount': {'emailAddress': account.upper(), 'organizationUuid': org,
                'organizationName': 'Acme ' + kind, 'organizationType': kind, 'seatTier': kind}}))

        def windows(pct, reset):
            return {'seven_day': dict(pct=pct, resets_at=reset)}

        with patch.dict(os.environ, env):
            sign(first, 'max')
            qr.record_reading('', windows(96, first_week), 'old')
            checkpoint = dict(id='waiting', session='old', runtime='claude', status='pending', machine=qr.machine(),
                              account=account, organization=first, resets_at=first_week)
            qr.save_checkpoint(checkpoint)
            sign(second)
            qr.record_reading('', windows(1, second_week), 'new')
            for reverse in (False, True):
                data = qr.read_json(qr.reading_file(''), {})
                if reverse:
                    data['accounts'] = dict(reversed(list(data['accounts'].items())))
                    qr.write_json(qr.reading_file(''), data)
                for _ in range(3):
                    qr.record_reading('', windows(97, first_week), 'old')
                    check(qr.claude_windows('') == windows(1, second_week), 'the signed-in organization wins every tie and idle write')
                    check(qr.soft_stop('claude', folder='') is None, 'old organization at 97 never stops team at 1')
                check(qr.own_windows('') == windows(1, second_week), 'the meter merge owns this organization alone')
            check(qr.sessions_behind('') == [('old', '')], 'the old chat is behind on a same-address organization switch')
            moved = qr.follow_login('')
            check(len(moved) == 1 and moved[0][0]['organization'] == second and moved[0][1] == T0 - qr.GRACE,
                  'a checkpoint follows the new organization and goes on at once')
            rows = {r['organization']: r for r in balance.decide()['rows']}
            check(rows[first]['used'] == 97 and rows[second]['used'] == 1 and rows[first]['away'] and rows[second]['signed_in'],
                  'balance keeps separate readings and signed-in state for both organizations')
            import login_ends
            with patch.object(login_ends.boundaries, 'claude_homes', return_value=[]), \
                    patch.object(login_ends, 'answer', return_value=dict(loggedIn=True, email=account, orgId=second,
                         orgName='Acme', subscriptionType='team')):
                expiry = list(login_ends.claude_logins())[0]
                check('team' in expiry['what'] and expiry['organization'] == second,
                      'login expiry rows name the plan without exposing its address')
            check(balance.meter_read_at(dict(provider='anthropic', account=account, organization=second)) == T0,
                  'the reading age comes from this organization')
            qr.record_reading('', windows(96, second_week), 'new', sure=True)
            check(qr.soft_stop('claude', folder='') is not None, 'team at 96 stops even though another plan exists')

            # Two unlabelled rows are nobody's; a single one keeps its former meaning.
            legacy = {str(first_week): dict(account=account, windows=windows(96, first_week), read_at=T0)}
            qr.write_json(qr.reading_file(''), dict(windows=windows(96, first_week), accounts=legacy))
            check(qr.soft_stop('claude', folder='') is not None, 'one legacy row remains usable')
            legacy[str(second_week)] = dict(account=account, windows=windows(1, second_week), read_at=T0)
            qr.write_json(qr.reading_file(''), dict(windows=windows(96, first_week), accounts=legacy))
            check(qr.claude_windows('') == {} and qr.soft_stop('claude', folder='') is None,
                  'two legacy rows cannot manufacture a stop')
            qr.record_reading('', windows(1, second_week), 'usage', sure=True)
            check(qr.claude_windows('') == windows(1, second_week), 'one sure read resolves the ambiguity without assigning the old row')
            saved = qr.read_json(qr.reading_file(''), {})
            check(not saved['accounts'][str(first_week)].get('organization'), 'a sure read never labels the other legacy row')
            check(not qr.login_matches({'account': account}, qr.login_key('')), 'unknown organization never verifies a known plan')
            pinned = {'profiles': {'acme': {'claudeOrganization': second}}}
            check(qr.profile_login_matches(qr.login_key(''), 'acme', pinned) and
                  not qr.profile_login_matches(dict(account=account), 'acme', pinned), 'an organization narrows access and never admits an unknown one')
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    qr.wanted_login(account)
                except ValueError:
                    ambiguous = True
                else:
                    ambiguous = False
            check(ambiguous, 'two known organizations require an explicit plan')

            # Exact same reset is supported without replacing another organization's row.
            qr.write_json(qr.reading_file(''), {})
            sign(first, 'max')
            qr.record_reading('', windows(96, first_week), 'old', sure=True)
            qr.record_reading('', windows(96, first_week), 'old')
            sign(second)
            qr.record_reading('', windows(1, first_week), 'usage', sure=True)
            qr.record_reading('', windows(98, first_week), 'old')
            check(qr.claude_windows('') == windows(1, first_week) and len(qr.login_rows(qr.read_json(qr.reading_file(''), {}))) == 2,
                  'even equal reset times keep two organizations apart')

            # One organization keeps the exact status-line text; only stored metadata grows.
            qr.write_json(qr.reading_file(''), {})
            subs.write_text(json.dumps({'subscriptions': []}))
            payload = json.dumps({'session_id': 'single', 'rate_limits': {'seven_day': dict(used_percentage=1, resets_at=first_week)}})
            out = io.StringIO()
            with patch.object(qr.sys, 'stdin', io.StringIO(payload)), patch.object(qr, 'rebalance'), contextlib.redirect_stdout(out):
                qr.cmd_statusline(None)
            check(out.getvalue() == '7d 1%\n', 'one organization keeps byte-identical status-line output')


def test_a_stated_week_identifies_one_unknown_organization_row():
    """A subscription's own reset can disambiguate legacy rows without attributing them to the signed-in login."""
    from unittest.mock import patch
    import quota_resume as qr
    address, week = 'you@acme.example', T0 + 86400
    key = dict(account=address, organization='0000-a')
    win = lambda pct, at: {'seven_day': dict(pct=pct, resets_at=at)}
    row = lambda pct, at, **more: dict(account=address, windows=win(pct, at), read_at=T0, **more)
    accounts = {str(week): row(96, week), str(week + 86400): row(1, week + 86400)}
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, AGENT_HOME=temp, QUOTA_NOW=str(T0)), \
            patch.object(qr, 'read_json', side_effect=lambda path, default=None: dict(accounts=accounts)):
        check(qr.claude_account_windows(week, address=address) == win(96, week) and
              qr.claude_account_windows(week + 86400, address=address) == win(1, week + 86400),
              'each stated reset selects its one legacy row despite a shared address')
        check(qr.signed_in_windows(dict(accounts=accounts), address, key) == {},
              'the signed-in login still has no number when two unknown rows share its address')
        check(qr.claude_account_windows(None, address=address) == {} and
              qr.claude_account_windows(week + 43200, address=address) == {},
              'without a stated reset or with no matching reset the ambiguous rows stay unknown')
        accounts[str(week + 300)] = row(40, week + 300)
        check(qr.claude_account_windows(week, address=address) == {},
              'two legacy rows in tolerance remain ambiguous even when one is nearer')
        accounts.pop(str(week + 300))
        accounts[str(week)]['organization'] = '0000-b'
        check(qr.claude_account_windows(week) == win(96, week),
              'a subscription with only a billing label can read its unique stated week when the row knows an organization')
        check(qr.claude_account_windows(week, address=address, organization='0000-a') == {},
              'a stated reset never borrows a known different organization')
        accounts[str(week)]['account'] = 'other@acme.example'
        accounts[str(week)].pop('organization')
        accounts[str(week + 2 * 86400)] = row(20, week + 2 * 86400)
        check(qr.claude_account_windows(week, address=address) == {},
              'a stated reset never borrows another address')
    check(qr.signed_in_windows(dict(windows=win(99, week)), address, key) == win(99, week),
          'a legacy file holding only windows keeps its previous reading')


def test_nearby_reset_rows_follow_the_active_login_for_an_unbound_chat():
    from unittest.mock import patch
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as temp:
        root, week, address = Path(temp), T0 + 86400, 'you@acme.example'
        login_file = root / 'login.json'
        env = dict(AGENT_HOME=temp, QUOTA_LOGIN_FILE=str(login_file), QUOTA_NOW=str(T0), CLAUDE_CONFIG_DIR='',
                   AGENT_IDENTITY_FILE=str(root / 'none.json'), AGENT_SUBSCRIPTIONS_FILE=str(root / 'none.json'))
        def sign(org):
            login_file.write_text(json.dumps({'oauthAccount': dict(emailAddress=address, organizationUuid=org)}))
        def win(pct, reset):
            return {'seven_day': dict(pct=pct, resets_at=reset)}
        a, b = str(week), str(week + 60)
        with patch.dict(os.environ, env), patch.object(qr, 'threshold', return_value=95):
            sign('0000-b')
            qr.write_json(qr.reading_file(''), dict(accounts={
                a: dict(account=address, organization='0000-a', windows=win(10, week), read_at=T0),
                b: dict(account=address, organization='0000-b', windows=win(1, week + 60), read_at=T0)},
                sessions={'old': dict(week=a, account=address, organization='0000-a', at=T0)}))
            qr.record_reading('', win(96, week + 60), 'fresh')
            check(qr.claude_windows('') == win(96, week + 60) and qr.soft_stop('claude') is not None,
                  'an unbound chat chooses the active organization among nearby reset rows and stops at 96')
            qr.record_reading('', win(20, week), 'old')
            check(qr.claude_windows('') == win(96, week + 60), 'a bound old chat cannot change the active nearby row')
            sign('0000-a')
            qr.record_reading('', win(97, week), 'fresh')
            reading = qr.read_json(qr.reading_file(''), {})
            check(qr.claude_windows('') == win(97, week) and reading['sessions']['fresh']['organization'] == '0000-a',
                  'a chat switching back binds to the active candidate instead of its nearby former week')
            check(reading['accounts'][b]['windows'] == win(96, week + 60), 'switching back leaves the other plan intact')


def test_a_usage_command_during_an_organization_switch_is_discarded():
    from unittest.mock import patch
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        folder = root / 'native-login'
        folder.mkdir()
        login_file = folder / '.claude.json'
        env = dict(AGENT_HOME=temp, QUOTA_NOW=str(T0), CLAUDE_CONFIG_DIR='',
                   AGENT_IDENTITY_FILE=str(root / 'none.json'), AGENT_SUBSCRIPTIONS_FILE=str(root / 'none.json'))
        windows = {'seven_day': dict(pct=1, resets_at=T0 + 86400)}
        def sign(org):
            login_file.write_text(json.dumps({'oauthAccount': dict(emailAddress='you@acme.example', organizationUuid=org)}))
        with patch.dict(os.environ, env):
            for source, destination in (('0000-a', '0000-b'), ('0000-b', '0000-a')):
                sign(source)
                def command(argv, **kwargs):
                    sign(destination)
                    return subprocess.CompletedProcess(argv, 0, json.dumps(dict(result='usage fixture', num_turns=0, total_cost_usd=0)))
                with patch.object(qr.subprocess, 'run', side_effect=command), patch.object(qr, 'record_reading') as save, \
                        patch.object(qr, 'parse_usage_text', return_value=windows) as parse:
                    check(qr.read_claude_meter(str(folder)) == {}, 'a login switch during usage discards the result in either direction')
                    check(not save.called and not parse.called and not qr.reading_file(str(folder)).exists(),
                          'a discarded usage result writes no reading and assigns no row')
            with patch.object(qr.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0,
                    json.dumps(dict(result='usage fixture', num_turns=0, total_cost_usd=0)))), \
                    patch.object(qr, 'parse_usage_text', return_value=windows), patch.object(qr, 'unread_limits', return_value=[]), \
                    patch.object(qr, 'record_reading') as save:
                check(qr.read_claude_meter(str(folder)) == windows and save.called, 'a stable login still accepts its sure reading')

            # the login changes after the last look at it: the number stays with the plan it was read from
            other = {**dict(five_hour=dict(pct=96, resets_at=T0 + 3600)), 'seven_day': dict(pct=50, resets_at=T0 + 3 * 86400)}
            sign('0000-b')
            qr.record_reading(str(folder), other, 'other', sure=True)
            sign('0000-a')

            def parse(_text):
                sign('0000-b')
                return windows
            with patch.object(qr.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0,
                    json.dumps(dict(result='usage fixture', num_turns=0, total_cost_usd=0)))), \
                    patch.object(qr, 'parse_usage_text', side_effect=parse), patch.object(qr, 'unread_limits', return_value=[]):
                qr.read_claude_meter(str(folder))
            rows = {r.get('organization'): r['windows'] for r in qr.read_json(qr.reading_file(str(folder)), {})['accounts'].values()}
            check(rows == {'0000-a': windows, '0000-b': other} and qr.claude_windows(str(folder)) == other,
                  'a login that changes while the answer is read never takes that number, nor lends its own five hours')


def test_missing_and_empty_organization_fields_give_identical_answers():
    import copy
    from unittest.mock import patch
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as temp:
        root, week, address = Path(temp), T0 + 86400, 'you@acme.example'
        key = dict(account=address, organization='0000-b')
        env = dict(AGENT_HOME=temp, QUOTA_NOW=str(T0), AGENT_IDENTITY_FILE=str(root / 'none.json'),
                   AGENT_SUBSCRIPTIONS_FILE=str(root / 'none.json'))
        with patch.dict(os.environ, env), patch.object(qr, 'login_key', return_value=key), patch.object(qr, 'threshold', return_value=95):
            for count in (1, 2):
                rows = {str(week + i * 86400): dict(account=address, read_at=T0,
                        windows={'seven_day': dict(pct=96 - i, resets_at=week + i * 86400)}) for i in range(count)}
                results = []
                for explicit in (False, True):
                    data = dict(accounts=copy.deepcopy(rows))
                    if explicit:
                        for row in data['accounts'].values():
                            row['organization'] = ''
                    qr.write_json(qr.reading_file(''), data)
                    before = qr.reading_file('').read_bytes()
                    results.append((qr.claude_windows(''), qr.claude_account_windows(week, address=address),
                                    qr.own_windows(''), qr.soft_stop('claude')))
                    check(qr.reading_file('').read_bytes() == before, 'legacy fields are read without a rewrite')
                check(results[0] == results[1], 'missing and empty organizations give the same answers with one or two rows')


def test_meter_gap_uses_the_delivered_windows_and_skips_a_new_week():
    from unittest.mock import patch
    import quota_resume as qr
    key, week = dict(account='you@acme.example', organization='0000-b'), T0 + 86400
    def win(pct, reset=week):
        return {'seven_day': dict(pct=pct, resets_at=reset)}
    seen = []
    with patch.object(qr, 'now', return_value=T0), patch.object(qr, 'login_key', return_value=key), \
            patch.object(qr, 'log_login', side_effect=lambda kind, **fields: seen.append((kind, fields))):
        qr.note_meter_gap(dict(windows=win(96), read_at=T0 - 30), qr.login_key(''), win(1))
        check(seen[-1][1]['gap'] == 95 and seen[-1][1]['wrong_plan'] == 1,
              'the legacy windows-only number readers received is compared using the file reading time')
        for reset in (T0 - 1, T0, T0 + 120):
            before = len(seen)
            qr.note_meter_gap(dict(windows=win(96, reset), read_at=T0), qr.login_key(''), win(1))
            check(len(seen) == before, 'an ended week or one ending within 120 seconds creates no wrong-plan observation')
        own = dict(**key, windows=win(3), read_at=T0 - 30)
        data = dict(windows=win(96), read_at=T0 - 7200, accounts={str(week): own})
        qr.note_meter_gap(data, qr.login_key(''), win(1))
        check(seen[-1][1]['gap'] == 2, 'the selected row supplies both the actual delivered number and its own reading time')
        own['read_at'] = T0 - 3601
        data['read_at'] = T0
        before = len(seen)
        qr.note_meter_gap(data, qr.login_key(''), win(1))
        check(len(seen) == before, 'a fresh file cannot make an old selected row recent')


def test_a_locked_meter_journal_never_delays_saving_the_reading():
    import fcntl
    import time
    from unittest.mock import patch
    import orchestrator_log
    import quota_resume as qr
    with tempfile.TemporaryDirectory() as temp:
        root, week = Path(temp), T0 + 86400
        journal = root / 'journal.jsonl'
        key = dict(account='you@acme.example', organization='0000-b')
        env = dict(AGENT_HOME=temp, QUOTA_NOW=str(T0), AGENT_ORCHESTRATOR_LOG=str(journal))
        windows = {'seven_day': dict(pct=1, resets_at=week)}
        real_append, attempted = orchestrator_log._append, []
        def append(rows, path):
            attempted.append(True)
            check(qr.read_json(qr.reading_file(''), {})['windows'] == windows, 'the meter is already saved before its journal append')
            check(orchestrator_log.LOCK_WAIT is not None and orchestrator_log.LOCK_WAIT <= 0.3, 'the journal append always has a bounded lock wait')
            real_append(rows, path)
        with patch.dict(os.environ, env), patch.object(qr, 'login_key', return_value=key), \
                patch.object(orchestrator_log, 'LOCK_WAIT', None), patch.object(orchestrator_log, '_append', side_effect=append):
            qr.write_json(qr.reading_file(''), dict(windows={'seven_day': dict(pct=96, resets_at=week)}, read_at=T0 - 1))
            with journal.open('ab') as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                began = time.monotonic()
                changed = qr.record_reading('', windows, 'usage-command', sure=True)
                elapsed = time.monotonic() - began
            check(changed and attempted and elapsed < 1, 'a held journal lock leaves the meter saved and returns in under one second')
            check(qr.read_json(qr.reading_file(''), {})['windows'] == windows and journal.read_bytes() == b'',
                  'an unavailable observation never loses the sure reading')


def test_codex_meter_timeout_covers_an_idle_stdout_and_reaps_the_reader():
    from unittest.mock import patch
    import quota_resume as qr
    import time
    real_popen = subprocess.Popen
    children = []
    def reader(_argv, **kwargs):
        child = real_popen([sys.executable, '-c', 'import time; time.sleep(10)'], **kwargs)
        children.append(child)
        return child
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, AGENT_HOME=temp), patch.object(qr.subprocess, 'Popen', side_effect=reader):
        start = time.monotonic()
        check(qr.read_codex_meter(timeout=0.05) == {}, 'an idle app-server gives no invented window')
        check(time.monotonic()-start < 2 and children[0].poll() is not None, 'native timeout includes waiting for stdout and reaps the meter child')


def test_a_late_claude_meter_cannot_reenter_through_its_cache():
    from unittest.mock import patch
    import quota_resume as qr
    elapsed=[0]
    windows={'seven_day':dict(pct=20,resets_at=T0+86400)}
    key=dict(account='you@acme.example',organization='org-a')
    def command(argv,**kwargs):
        elapsed[0]=41
        return subprocess.CompletedProcess(argv,0,json.dumps(dict(result='usage fixture',num_turns=0,total_cost_usd=0)))
    with tempfile.TemporaryDirectory() as temp, patch.object(qr,'state',return_value=Path(temp)), \
            patch.object(qr.time,'monotonic',side_effect=lambda:elapsed[0]), \
            patch.object(qr,'login_key',return_value=key), patch.object(qr,'child_env',return_value={}), \
            patch.object(qr.subprocess,'run',side_effect=command), patch.object(qr,'parse_usage_text',return_value=windows), \
            patch.object(qr,'record_reading') as save:
        rejected=False
        try:
            qr.read_claude_meter('',timeout=40)
        except TimeoutError:
            rejected=True
        check(rejected and not save.called,'a late Claude result is rejected before writing any native fallback cache')


def test_a_meter_reading_leaves_no_chat_behind():
    """30 Dec 2026: 191 saved /usage readings stood as chats that waited for the night run."""
    from unittest.mock import patch
    import quota_resume as qr
    asked = []

    def command(argv, **kwargs):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(result='usage fixture', num_turns=0, total_cost_usd=0)))
    with tempfile.TemporaryDirectory() as temp, patch.object(qr, 'state', return_value=Path(temp)), \
            patch.object(qr, 'login_key', return_value=dict(account='you@acme.example', organization='org-a')), \
            patch.object(qr, 'child_env', return_value={}), patch.object(qr.subprocess, 'run', side_effect=command), \
            patch.object(qr, 'parse_usage_text', return_value={}):
        qr.read_claude_meter('')
    check(len(asked) == 1 and '--no-session-persistence' in asked[0], 'a meter reading is not saved as a chat')


def main():
    test_claude_can_reach_100_only_with_fresh_exact_extra_usage_off()
    test_a_late_claude_meter_cannot_reenter_through_its_cache()
    test_a_meter_reading_leaves_no_chat_behind()
    every_limit_of_an_account()
    for fn in (test_codex_meter_timeout_covers_an_idle_stdout_and_reaps_the_reader, test_nearby_reset_rows_follow_the_active_login_for_an_unbound_chat,
               test_a_usage_command_during_an_organization_switch_is_discarded,
               test_missing_and_empty_organization_fields_give_identical_answers,
               test_meter_gap_uses_the_delivered_windows_and_skips_a_new_week,
               test_a_locked_meter_journal_never_delays_saving_the_reading,
               test_a_stated_week_identifies_one_unknown_organization_row,
               test_a_sure_reading_says_how_far_the_number_in_use_was_off,
               test_one_address_two_organizations_never_share_a_meter, test_soft_stop_then_resume_once, test_hard_limit_mid_turn_and_native_continue,
               test_a_live_chat_gets_its_prompt_and_a_lost_one_is_tried_again,
               test_weekly_still_limited_reschedules, test_reset_message_codex_and_no_paid_env, test_pretool_meter_eligibility,
               test_a_codex_run_is_judged_on_the_codex_meter, test_post_only_submits_identity, test_warm_post_avoids_worker_and_drains_once,
               test_a_pending_switch_is_named_every_half_hour_until_it_is_done, test_each_login_keeps_its_own_meter,
               test_a_meter_log_that_cannot_be_written_never_stops_the_reading,
               test_an_older_chat_never_lowers_the_number, test_his_typed_limit_holds_for_one_plan_until_its_week_resets,
               test_the_stop_names_the_number_of_the_plan_it_speaks_of, test_an_idle_lead_gets_its_saved_restart,
               test_the_notice_reaches_a_lead_that_has_a_saved_restart, test_a_closed_lead_stays_closed_and_a_cleared_one_gets_one_prompt,
               test_a_broken_limit_of_his_leaves_the_one_number, test_codex_never_draws_paid_credits,
               test_the_linux_timer_is_there_after_a_reboot,
               test_a_switch_of_login_takes_the_meter_the_stop_and_the_timers_along):
        fn()
    print('quota_resume.test.py: %s' % ('FAIL (%d)' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
