#!/usr/bin/env python3
"""Open visible fleet login spaces, then verify their native accounts after Simon finishes."""
import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import atomic_file
import boundaries
import machine_allocator
import quota_resume
import subscription_balance

EMAIL = r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
# Runs on the terminal's machine under the same core environment as the visible login.
# Only an accepted non-home project path and a signed-in email can leave this probe.
PROBE = r"""import json,os,pathlib,re,subprocess,sys
home=pathlib.Path.home()
folder=(home/'.agents').resolve()
requested=pathlib.Path(sys.argv[2]).resolve() if len(sys.argv)>2 and sys.argv[2] else folder
config=pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or home/'.claude')
files=[config/'.claude.json'] if os.environ.get('CLAUDE_CONFIG_DIR') else [home/'.claude.json']
trusted=False
for file in files:
 try:
  projects=json.loads(file.read_text()).get('projects',{})
  for candidate in (requested,folder):
   if candidate!=home and candidate.is_dir() and (candidate==folder or (candidate/'.git').exists()) and projects.get(str(candidate),{}).get('hasTrustDialogAccepted') is True:
    folder=candidate
    trusted=True
    break
 except (ValueError,OSError): pass
account=None
if sys.argv[1]=='verify':
 p=subprocess.run(['claude','auth','status'],capture_output=True,text=True,timeout=10)
 try:
  d=json.loads(p.stdout)
  if d.get('loggedIn') is False: account=''
  elif p.returncode==0 and d.get('loggedIn') is True and d.get('authMethod')=='claude.ai' and re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',d.get('email') or ''): account=d['email']
 except (ValueError,AttributeError): pass
print(json.dumps({'folder':str(folder) if trusted and folder.is_dir() and folder!=home else None,'account':account}))
"""


class Held(Exception):
    pass


def call(argv, json_result=True):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=25, env=quota_resume.child_env())
    if p.returncode:
        raise Held('Native command failed: ' + ' '.join(argv[:2]))
    return json.loads(p.stdout) if json_result else p.stdout


def probe(machine, mode):
    argv = ['hc', 'exec'] + (['--on', machine] if machine else [])
    return call(argv + ['--', 'python3', '-c', PROBE, mode, str(Path.cwd())])


def spaces():
    return call(['herdr-app','ls'])['spaces']


def shape(space):
    return [(tab.get('id'), tab.get('name'), [(t.get('terminal'), t.get('pane')) for t in tab.get('terminals',[])])
            for tab in space.get('tabs',[])]


def address(machine, terminal):
    return machine + '/' + terminal if machine and '/' not in terminal else terminal


def native_identity(addr):
    d = call(['hc', 'get', addr, '--json'])
    if (d.get('address') != addr or not d.get('identity') or not d.get('pid') or
            not d.get('created_ms') or d.get('state') != 'live'):
        raise Held('Native terminal identity unavailable: ' + addr)
    return d


def birth(d):
    return [d[k] for k in ('created_ms', 'pid', 'identity')]


def login_terminal(row, terminal):
    addr = address(row['machine'], terminal)
    d = native_identity(addr)
    argv = d.get('argv') or []
    if (len(argv) != 2 or os.path.basename(argv[0]) != 'claude' or argv[1] != '/login' or
            d.get('parent') or type(d.get('turn')) is not int):
        raise Held('Login-only terminal provenance unavailable: ' + addr)
    return addr, d


def record_terminals(row):
    recorded = row.setdefault('terminals', {})
    for _, _, panes in row['shape']:
        for terminal, _ in panes:
            addr, detail = login_terminal(row, terminal)
            if addr not in recorded:
                if detail['turn'] > 1:
                    raise Held('Login terminal already has additional work: ' + addr)
                recorded[addr] = [birth(detail), detail['turn']]


def idle_login(row):
    for _, _, panes in row['shape']:
        for terminal, _ in panes:
            addr, d = login_terminal(row, terminal)
            status = d.get('status')
            status = status.get('state') if isinstance(status, dict) else status
            receipt = row.get('terminals', {}).get(addr)
            if not receipt or birth(d) != receipt[0] or d['turn'] != receipt[1] or status not in ('idle', 'done'):
                return False
    return True


def owned(row, save):
    matches = [s for s in spaces() if s.get('id') == row['id']]
    if not matches:
        if not row.get('shape'):
            raise Held('Awaiting native creation receipt for ' + row['name'])
        return None
    s = matches[0]
    if any(t.get('sub_agents') for tab in s.get('tabs',[]) for t in tab.get('terminals',[])):
        raise Held('Login space has children; retained ' + row['name'])
    if ((s.get('machine') or '') != row['machine'] or s.get('folder') != row['folder'] or
            s.get('name') != row['name']):
        raise Held('Login space identity changed; retained ' + row['name'])
    if not row.get('shape'):
        tabs = shape(s)
        if len(tabs) != 1 or tabs[0][1] != 'claude-login' or len(tabs[0][2]) != 1 or not all(tabs[0][2][0]):
            raise Held('Login pane creation unconfirmed: ' + row['name'])
        row['shape'] = tabs
        record_terminals(row)
        save()
    if json.dumps(shape(s)) != json.dumps(row['shape']):
        raise Held('Login space contents changed; retained ' + row['name'])
    return s


def do(command, **args):
    call(['herdr-app','do',command,json.dumps(args)], False)


def open_space(machine, label, folder, focus, remember):
    name = 'Login ' + label
    before = spaces()
    if any(s.get('name') == name and (s.get('machine') or '') == machine for s in before):
        raise Held('Existing unowned space retained: ' + name)
    ids = {s['id'] for s in before}
    # Passing each native flag separately preserves spaces in folder and machine names.
    reply = call(['herdr-app','do','space.new','--machine',machine,'--name',name,'--folder',folder,
          '--tab','claude-login','--argv','["claude","/login"]','--focus','true' if focus else 'false'], False)
    try:
        result = json.loads(reply)
        returned = result.get('space') or result.get('id') if isinstance(result, dict) else result
        returned = returned.get('id') if isinstance(returned, dict) else returned
    except (TypeError, ValueError):
        returned = None
    row = dict(id=None,name=name,machine=machine,folder=folder,shape=None)
    if isinstance(returned,str) and returned and returned not in ids:
        row['id'] = returned
        remember(row)
    for _ in range(8):
        new = [s for s in spaces() if s['id'] not in ids and s.get('name') == name and
               (s.get('machine') or '') == machine and s.get('folder') == folder]
        if len(new) == 1:
            s = new[0]
            if row['id'] and row['id'] != s['id']:
                raise Held('Native login space ID changed: ' + label)
            row['id'] = s['id']
            remember(row)
            tabs = shape(s)
            if len(tabs)==1 and tabs[0][1]=='claude-login' and len(tabs[0][2])==1 and all(tabs[0][2][0]):
                row['shape'] = tabs
                record_terminals(row)
                remember(row)
                return row
        time.sleep(.15)
    raise Held('Login space creation unconfirmed on ' + label)


def screen(address):
    return call(['hc','read',address,'--lines','0'], False)


def login_screen(row):
    terminal = row['shape'][-1][2][0][0]
    addr = str(terminal)
    if row['machine'] and '/' not in addr:
        addr = row['machine'] + '/' + addr
    for _ in range(4):
        text = screen(addr)
        if re.search(r'(?i)trust (?:this|the) (?:folder|directory)|permission to|allow this', text):
            return 'human prompt'
        if re.search(r'(?i)select (?:a |the )?login method|choose (?:a |the )?login method|paste (?:the |your )?(?:authorization )?code|open (?:the |this )?(?:url|link).*browser|sign in .*claude', text):
            return 'waiting'
        if re.search(r'(?i)welcome back|login successful|logged in as|successfully logged in', text):
            return 'finished'
        time.sleep(.15)
    return 'unknown'


def mismatch(text, target, ident):
    """Match the complete native picker and one selected item. No free-form output is executable."""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if len(lines) != 5:
        return None
    m = re.fullmatch('This session belongs to another account: started as (' + EMAIL +
                     '), logged in as (' + EMAIL + ')',lines[0])
    if not m:
        return None
    source, dest = m.groups()
    allowed = {s.casefold() for s in ident.get('workClaudeLogins',[]) if isinstance(s,str)}
    if (source.casefold() == dest.casefold() or dest.casefold() != target or
            {source.casefold(),dest.casefold()} - allowed):
        return None
    if any(ident.get('personalEmail','').casefold()==s.casefold() for s in (source,dest)):
        return None
    if ident.get('profiles'):
        memberships = [{k for k,v in boundaries.profiles(ident).items() if v.get('class')=='work' and
                        email.casefold() in {a.casefold() for a in v.get('emails',[]) if a}} for email in (source,dest)]
        if len(memberships[0])!=1 or memberships[0]!=memberships[1]:
            return None
    selected=[]
    options = ['Exit','Change login','Copy to '+dest+' and continue',"Continue and don't ask again"]
    for i,(line,option) in enumerate(zip(lines[1:],options)):
        match=re.fullmatch(r'([❯›>])?\s*(?:'+str(i+1)+r'[.)]\s+)?'+re.escape(option),line)
        if not match:
            return None
        if match[1]:
            selected.append(i)
    return (source,dest,selected[0]) if len(selected)==1 else None


def sweep(target, verified, ident):
    moved=[]
    pending=[]
    for t in call(['hc','ls','--json'])['terminals']:
        addr=t.get('address','')
        machine=addr.split('/')[0] if '/' in addr else ''
        if machine not in verified or t.get('agent')!='claude-code' or t.get('state')!='live' or not t.get('parent'):
            continue
        viewport = screen(addr)
        proof = mismatch(viewport,target,ident)
        if not proof:
            if 'this session belongs to another account' in ' '.join(viewport.casefold().split()):
                pending.append(addr)
            continue
        baseline = native_identity(addr)
        acted=False
        def matching_worker():
            latest = next((x for x in call(['hc','ls','--json'])['terminals'] if x.get('address') == addr), {})
            if (latest.get('agent') != 'claude-code' or latest.get('state') != 'live' or
                    not t.get('parent') or latest.get('parent') != t['parent']):
                return None
            detail = native_identity(addr)
            if birth(detail) != birth(baseline) or detail.get('parent') != t['parent'] or detail.get('name') != t.get('name'):
                return None
            return detail
        for _ in range(4):
            if not matching_worker():
                break
            fresh=mismatch(screen(addr),target,ident)
            if not fresh or fresh[:2]!=proof[:2]:
                break
            key='enter' if fresh[2]==2 else ('down' if fresh[2]<2 else 'up')
            call(['hc','keys',addr,key],False)
            if key=='enter':
                # Re-read the live terminal; a retained picker or blank viewport is unconfirmed.
                after=screen(addr).strip()
                detail=matching_worker() or {}
                status=detail.get('status')
                if isinstance(status,dict):
                    status=status.get('state')
                continued=(status=='working' or re.search(
                    r'(?im)^session copied to '+re.escape(target)+r'(?: and continued)?[.!]?$',after))
                if (continued and after and 'This session belongs to another account' not in after and
                        bool(detail) and
                        not re.search(r'(?i)error|failed|denied',after)):
                    moved.append(addr)
                    acted=True
                break
        if not acted:
            pending.append(addr)
    return moved,pending


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action',choices=['open','verify'])
    ap.add_argument('--account')
    a=ap.parse_args(argv)
    records=sorted({s['account'].casefold() for s in subscription_balance.load_subs() if s.get('provider')=='anthropic'
                    and re.fullmatch(EMAIL,s.get('account') or '')})
    path=quota_resume.state()/'claude-login.json'
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another Claude login flow is running.')
            return 75
        state=json.loads(path.read_text()) if path.exists() else {}
        target=(a.account or state.get('target') or (records[0] if len(records)==1 else '')).casefold()
        if target not in records:
            print('Choose the target Claude account: '+', '.join(records) if records else 'No recorded Claude account.')
            return 2
        if state and target!=state['target']:
            raise Held('An unfinished login flow already owns spaces for '+state['target'])
        if a.action=='verify' and not state:
            raise Held('Open the login flow first.')
        print('Use Claude account '+target+' on every machine.',flush=True)
        state=state or dict(target=target,owned={})
        def save():
            atomic_file.write_text(path,json.dumps(state),mode=0o600)
        fleet=machine_allocator.herdr_machines()
        if not isinstance(fleet,list):
            raise Held('Herdr machine inventory unavailable')
        machines={'':socket.gethostname().split('.')[0]}
        machines.update({m['name']:m['name'] for m in fleet})
        reached={m['name'] for m in fleet if m.get('state')=='connected'} | {''}
        verified=set()
        focused=False
        ready=set()
        save()
        if a.action=='verify':
            print('Machine | Claude account | Verification')
        for machine,label in machines.items():
            try:
                if machine not in reached:
                    raise Held('disconnected')
                result=probe(machine,a.action)
                folder=result.get('folder')
                account=result.get('account')
                row=state['owned'].get(machine)
                live=owned(row,save) if row else None
                if a.action=='verify':
                    valid = isinstance(account, str) and re.fullmatch(EMAIL, account)
                    shown = account if valid else 'signed out' if account == '' else 'unavailable'
                    verdict = ('MATCH' if valid and account.casefold() == target else
                               'MISMATCH' if valid or account == '' else 'UNKNOWN')
                    print(f"{label} | {shown} | {verdict}")
                    if isinstance(account,str) and account.casefold()==target:
                        if live:
                            if not idle_login(row):
                                raise Held('Login terminal has active or unverified work; retained '+row['name'])
                            do('space.close',id=row['id'],confirmed=True)
                        state['owned'].pop(machine,None)
                        verified.add(machine)
                        save()
                        continue
                    if account is None or (account and not re.fullmatch(EMAIL,account)):
                        continue
                if not folder or not os.path.isabs(folder):
                    raise Held('no confirmed trusted project folder')
                if live:
                    if a.action=='verify' and idle_login(row) and login_screen(row) in ('finished','unknown'):
                        # Open the login again inside this same owned machine space.
                        do('tab.new',space=row['id'],name='claude-login',folder=folder,argv=['claude','/login'],focus=not focused)
                        after=next((s for s in spaces() if s.get('id')==row['id']),{})
                        tabs=shape(after)
                        extra=[t for t in tabs if t[0] not in {x[0] for x in row['shape']}]
                        prior=[t for t in tabs if t not in extra]
                        if json.dumps(prior)!=json.dumps(row['shape']) or len(extra)!=1 or extra[0][1]!='claude-login' or len(extra[0][2])!=1:
                            raise Held('new login tab unconfirmed')
                        row['shape']=tabs
                        record_terminals(row)
                    elif not focused:
                        do('space.select',id=row['id'])
                else:
                    def remember(receipt):
                        state['owned'][machine] = receipt
                        save()
                    open_space(machine,label,folder,not focused,remember)
                save()
                focused=True
                if login_screen(state['owned'][machine])=='waiting':
                    ready.add(machine)
                    print(label+' | Login '+label+' ready for sign-in')
                else:
                    print(label+' | login space opened; sign-in prompt unconfirmed')
            except (Held,OSError,ValueError,KeyError,subprocess.TimeoutExpired) as exc:
                print(label+' | '+(str(exc) if isinstance(exc,Held) else 'native verification unavailable'))
        if a.action=='verify':
            moved,pending=sweep(target,verified,boundaries.identity())
            print('Workers moved: '+(', '.join(moved) or 'none'))
            if pending:
                print('Unconfirmed: '+', '.join(pending))
            if verified==set(machines) and not state['owned'] and not pending:
                path.unlink()
                return 0
        return 0 if a.action=='open' and ready==set(machines) else 1


if __name__=='__main__':
    try:
        sys.exit(main())
    except (Held,OSError,ValueError,KeyError,subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc) if isinstance(exc,Held) else 'Native Claude login flow unavailable; retained current spaces.')
