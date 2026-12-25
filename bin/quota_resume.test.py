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
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / 'quota_resume.py'
FAILURES: list = []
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
        env.update(AGENT_HOME=str(self.home), QUOTA_NOW=str(now), AGENT_QUOTA_NO_SCHEDULER='1',
                   AGENT_PROMPT_STATE=str(self.tmp / 'prompt-state'),
                   QUOTA_CODEX_SESSIONS=str(self.tmp / 'codex'), QUOTA_CLAUDE_PROJECTS=str(self.tmp / 'projects'),
                   CLAUDE_CODE_SESSION_ID='sess-orchestrator',
                   AGENT_SUBSCRIPTIONS_FILE=str(self.tmp / 'subscriptions.local.json'), **(extra or {}))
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
    check('QUOTA SOFT STOP' in text and 'checkpoint' in text and 'commit and push' in text,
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
    utc = qr.parse_usage_text('Current week (all models): 93% used · resets Dec 12, 11am (UTC)')
    check(utc.get('seven_day', {}).get('resets_at') == 1797073200,
          'the UTC machine form "Dec 12, 11am (UTC)" is the same Sat 12 Dec 11:00 UTC: %r' % (utc,))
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
    check(ask(launch) == 'deny', 'with no Codex reading the session meter still holds')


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


def main():
    for fn in (test_soft_stop_then_resume_once, test_hard_limit_mid_turn_and_native_continue,
               test_a_live_chat_gets_its_prompt_and_a_lost_one_is_tried_again,
               test_weekly_still_limited_reschedules, test_reset_message_codex_and_no_paid_env, test_pretool_meter_eligibility,
               test_a_codex_run_is_judged_on_the_codex_meter, test_post_only_submits_identity, test_warm_post_avoids_worker_and_drains_once,
               test_a_pending_switch_is_named_every_half_hour_until_it_is_done, test_each_login_keeps_its_own_meter,
               test_a_meter_log_that_cannot_be_written_never_stops_the_reading):
        fn()
    print('quota_resume.test.py: %s' % ('FAIL (%d)' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
