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
requested=pathlib.Path(sys.argv[2]).resolve() if len(sys.argv)>2 and sys.argv[2] else None
target=sys.argv[3].casefold() if len(sys.argv)>3 else ''
config=pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or home/'.claude')
file=config/'.claude.json' if os.environ.get('CLAUDE_CONFIG_DIR') else home/'.claude.json'
trusted=False
try:
 projects=json.loads(file.read_text()).get('projects',{})
 accepted={pathlib.Path(k) for k,v in projects.items() if isinstance(v,dict) and v.get('hasTrustDialogAccepted') is True and pathlib.Path(k).is_absolute()}
 trusted=folder in accepted and folder.is_dir() and folder!=home
 if not trusted and target:
  sys.path.insert(0,str(home/'.agents'/'bin'))
  import boundaries,agent_runtime
  ident=boundaries.identity()
  profiles=[n for n,p in boundaries.profiles(ident).items() if target in p['emails']]
  if len(profiles)==1:
   for candidate in sorted(accepted,key=lambda p:(p!=requested,len(p.parts),str(p))):
    if candidate==home or candidate.resolve()!=candidate or not (candidate/'.git').exists(): continue
    origin=boundaries.origin(candidate)
    if not origin or boundaries.matching(origin,candidate,ident)!=profiles: continue
    project,manifest,_=agent_runtime.project(str(candidate))
    if manifest.get('ignoreProjectInstructions',False): continue
    if candidate!=requested and not project:
     native=subprocess.run(['hc','ls','--json'],capture_output=True,text=True,timeout=4)
     terms=json.loads(native.stdout).get('terminals',[]) if native.returncode==0 else []
     current=False
     for t in terms:
      cwd=t.get('cwd')
      if (t.get('state')!='live' or not cwd or not t.get('address') or '/' in t['address']): continue
      work=pathlib.Path(cwd).resolve()
      if (candidate==work or candidate in work.parents) and boundaries.origin(work)==origin:
       current=True
       break
     if not current: continue
    folder,trusted=candidate,True
    break
except (ImportError,ValueError,OSError,TypeError,subprocess.TimeoutExpired): pass
account=None
login={}
if sys.argv[1]=='verify':
 p=subprocess.run(['claude','auth','status'],capture_output=True,text=True,timeout=10)
 try:
  d=json.loads(p.stdout)
  if d.get('loggedIn') is False: account=''
  elif p.returncode==0 and d.get('loggedIn') is True and d.get('authMethod')=='claude.ai' and re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',d.get('email') or ''):
   account=d['email']
   sys.path.insert(0,str(home/'.agents'/'bin'))
   import quota_resume
   login=quota_resume.login_fields(d)
 except (ValueError,AttributeError): pass
print(json.dumps({'folder':str(folder) if trusted and folder.is_dir() and folder!=home else None,'account':account,'login':login}))
"""


class Held(Exception):
    pass


def call(argv, json_result=True):
    import machine_allocator
    p = machine_allocator.run_hc(argv, capture_output=True, text=True, timeout=25, env=quota_resume.child_env())
    if p.returncode:
        raise Held('Native command failed: ' + ' '.join(argv[:2]))
    return json.loads(p.stdout) if json_result else p.stdout


def probe(machine, mode, target=None):
    argv = ['hc', 'exec'] + (['--on', machine] if machine else [])
    return call(argv + ['--', 'python3', '-c', PROBE, mode, str(Path.cwd()), target or ''])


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
            addr = address(row['machine'], terminal)
            receipt = row.get('terminals', {}).get(addr)
            d = call(['hc', 'get', addr, '--json'])
            if not receipt or d.get('address') != addr:
                return False
            if d.get('state') == 'finished':
                if (d.get('created_ms') != receipt[0][0] or d.get('identity') != receipt[0][2]
                        or d.get('parent') or d.get('turn') != receipt[1] or d.get('foreground')
                        or d.get('argv') != ['claude','/login']):
                    return False
                continue
            status = d.get('status')
            status = status.get('state') if isinstance(status, dict) else status
            receipt = row.get('terminals', {}).get(addr)
            if d.get('state') != 'live' or d.get('parent') or d.get('argv') != ['claude','/login'] or birth(d) != receipt[0] or d['turn'] != receipt[1] or status not in ('idle', 'done'):
                return False
    return True


def creation(reply):
    try:
        receipt = json.loads(reply)
        if isinstance(receipt,dict) and all(isinstance(receipt.get(k),str) and receipt[k] for k in ('space','tab','terminal')):
            return receipt
    except (TypeError,ValueError):
        pass
    raise Held('Native space, tab and terminal creation IDs unavailable; unowned contents retained')


def matches_tab(tab, receipt, machine):
    return (receipt and tab[0] == receipt['tab'] and tab[1] == 'claude-login' and
            len(tab[2]) == 1 and all(tab[2][0]) and
            address(machine,tab[2][0][0]) == address(machine,receipt['terminal']))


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
    if not row.get('creation'):
        raise Held('Missing original native tab and terminal IDs; retained ' + row['name'])
    if row.get('retry'):
        receipt = row['retry']
        tabs = shape(s)
        previous_ids = {tab[0] for tab in row['shape']}
        extra = [tab for tab in tabs if tab[0] not in previous_ids]
        prior = [tab for tab in tabs if tab[0] in previous_ids]
        if (receipt['space'] != row['id'] or json.dumps(prior)!=json.dumps(row['shape']) or
                len(extra)!=1 or not matches_tab(extra[0],receipt,row['machine'])):
            raise Held('Retry tab does not match native creation receipt; retained ' + row['name'])
        row['shape'] = tabs
        record_terminals(row)
        del row['retry']
        save()
    if not row.get('shape'):
        tabs = shape(s)
        if len(tabs) != 1 or not matches_tab(tabs[0],row.get('creation'),row['machine']):
            raise Held('Login pane creation unconfirmed: ' + row['name'])
        row['shape'] = tabs
        record_terminals(row)
        save()
    if json.dumps(shape(s)) != json.dumps(row['shape']):
        raise Held('Login space contents changed; retained ' + row['name'])
    return s


def do(command, **args):
    return call(['herdr-app','do',command,json.dumps(args)], False)


def open_space(machine, label, folder, focus, remember):
    name = 'Login ' + label
    before = spaces()
    if any(s.get('name') == name and (s.get('machine') or '') == machine for s in before):
        raise Held('Existing unowned space retained: ' + name)
    ids = {s['id'] for s in before}
    # Passing each native flag separately preserves spaces in folder and machine names.
    reply = call(['herdr-app','do','space.new','--machine',machine,'--name',name,'--folder',folder,
          '--tab','claude-login','--argv','["claude","/login"]','--focus','true' if focus else 'false'], False)
    receipt = creation(reply)
    if receipt['space'] in ids:
        raise Held('Native creation returned an existing space; retained ' + label)
    row = dict(id=receipt['space'],creation=receipt,name=name,machine=machine,folder=folder,shape=None)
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
            if len(tabs)==1 and matches_tab(tabs[0],receipt,machine):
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


# The remote interpreter selects the same registered profile and config home as the worker.
# Keep account status and git origin inside the process, returning only a boolean.
WORKER_VERIFY = """import os, pathlib, sys, json, subprocess
sys.path.insert(0,str(pathlib.Path.home()/'.agents'/'bin'))
import boundaries,quota_resume
cwd,profile,declared,launcher,source,target=sys.argv[1:7]
organization=sys.argv[7] if len(sys.argv)>7 else ''
os.chdir(cwd)
origin=boundaries.origin(cwd)
ident=boundaries.identity()
home=boundaries.login_home(profile,'claude',ident)
env=dict(os.environ)
accounts={source.casefold(),target.casefold()}
profiles=boundaries.profiles(ident)
allowed={x.casefold() for x in ident.get('workClaudeLogins',[]) if isinstance(x,str)}
canonical=pathlib.Path.home()/'.agents'/'bin'/'claude-launch.py'
if (len(accounts)!=2 or not accounts<=allowed or ident.get('personalEmail','').casefold() in accounts
    or any([key for key,p in profiles.items() if account in p['emails']] != [profile] for account in accounts)
    or not pathlib.Path(launcher).is_absolute() or pathlib.Path(launcher).resolve()!=canonical.resolve()
    or not canonical.is_file()):
 print('false');sys.exit()
if not origin or boundaries.matching(origin,cwd,ident)!=[profile] or home!=declared or boundaries.profiles(ident)[profile]['class']!='work':
 print('false');sys.exit()
if home: env['CLAUDE_CONFIG_DIR']=home
elif env.get('CLAUDE_CONFIG_DIR'): print('false');sys.exit()
r=subprocess.run(['claude','auth','status'],capture_output=True,text=True,env=env,timeout=10)
d=json.loads(r.stdout)
print(json.dumps(r.returncode==0 and d.get('loggedIn') is True and d.get('authMethod')=='claude.ai' and str(d.get('email','')).casefold()==target
 and (not organization or quota_resume.login_matches(quota_resume.login_fields(d),dict(account=target,organization=organization)))))
"""


def worker_context(d, proof, ident):
    profile = (d.get('labels') or {}).get('profile')
    profiles = boundaries.profiles(ident)
    for email in proof[:2]:
        if [k for k,v in profiles.items() if v['class']=='work' and email.casefold() in v['emails']] != [profile]:
            return None
    fg = d.get('foreground') or {}
    cwd = fg.get('cwd')
    if (not cwd or not os.path.isabs(cwd) or cwd != d.get('cwd') or not fg.get('pid')
            or not fg.get('argv')):
        return None
    argv = list(d.get('argv') or [])
    if argv[1:3] == ['-u','CLAUDE_CONFIG_DIR']:  # a launcher that runs another login drops its folder: the default one
        del argv[1:3]
    if len(argv) < 4 or argv[:2] != ['env','AGENT_DELEGATED_WORKER=1']:
        return None
    args = argv[2:]
    home = ''
    if args[0].startswith('CLAUDE_CONFIG_DIR='):
        home = args.pop(0).partition('=')[2]
        if not os.path.isabs(home):
            return None
    if len(args) != 2 or os.path.basename(args[0]) != 'claude-launch.py':
        return None
    foreground = fg['argv']
    native = fg.get('name') == 'claude' and os.path.basename(foreground[0]) == 'claude'
    interpreter = r'python(?:3(?:[.]\d+)?)?'
    launcher = (re.fullmatch(interpreter, str(fg.get('name','')).casefold()) and
                re.fullmatch(interpreter, os.path.basename(foreground[0]).casefold()) and
                os.path.isabs(args[0]) and foreground[1:] == args)
    return (cwd, profile, home, args[0]) if native or launcher else None


def exact_screen(addr):
    read = call(['hc','read',addr,'--lines','0','--json'])
    if read.get('complete') is True and read.get('how') == 'screen':
        return read.get('text') or ''
    return ''


def sweep(target, verified, ident, attempts=None, save=lambda: None, ended=None, organization=''):
    attempts = {} if attempts is None else attempts
    ended = [] if ended is None else ended
    for addr, previous in list(attempts.items()):
        try:
            d = call(['hc','get',addr,'--json'])
        except (Held,OSError,ValueError,subprocess.TimeoutExpired):
            continue
        if (d.get('address') == addr and d.get('state') == 'finished' and d.get('foreground') is None
                and d.get('created_ms') == previous['birth'][0] and d.get('identity') == previous['birth'][2]
                and d.get('parent') == previous['parent']):
            ended.append(dict(address=addr,target=target,at=int(time.time()),outcome='ended; copy unconfirmed',**previous))
            del attempts[addr]
            save()
            print('Worker ended; copy unconfirmed: '+addr)
    moved, pending = [], list(attempts)
    for terminal in call(['hc','ls','--json'])['terminals']:
        addr = terminal.get('address','')
        machine = addr.split('/')[0] if '/' in addr else ''
        if machine not in verified or terminal.get('agent') != 'claude-code' or terminal.get('state') != 'live' or not terminal.get('parent'):
            continue
        try:
            baseline = native_identity(addr)
            status = baseline.get('status') if isinstance(baseline.get('status'),dict) else {}
            viewport = exact_screen(addr)
            if addr in attempts:
                previous = attempts[addr]
                if (birth(baseline)==previous['birth'] and baseline.get('parent')==previous['parent'] and
                        baseline.get('screen')=='exact' and status.get('state') in ('idle','working','done') and
                        re.fullmatch(r'Session copied to '+re.escape(target)+r'(?: and continued)?[.!]?',viewport.strip(),re.I)):
                    moved.append(addr)
                    pending.remove(addr)
                    del attempts[addr]
                    save()
                continue
            proof = mismatch(viewport, target, ident)
            if not proof and status.get('kind') != 'auth' and 'this session belongs to another account' not in ' '.join(viewport.casefold().split()):
                continue
            pending.append(addr)
            def stamp(d):
                return [birth(d),d.get('parent'),d.get('name'),d.get('turn'),d.get('foreground'),
                        d.get('argv'),d.get('labels'),d.get('status_ms'),d.get('cwd'),d.get('status')]
            def same_worker(d):
                live = call(['hc','ls','--json'])['terminals']
                return (any(t.get('address')==addr and t.get('state')=='live' and t.get('agent')=='claude-code'
                            and t.get('parent')==terminal['parent'] for t in live)
                        and d.get('name')==terminal.get('name') and d.get('parent')==terminal['parent']
                        and birth(d)==birth(baseline))
            if (not proof or status.get('state')!='blocked' or status.get('kind')!='auth' or
                    baseline.get('reported') is not True or baseline.get('screen')!='exact' or
                    not baseline.get('status_ms') or type(baseline.get('turn')) is not int):
                continue
            context = worker_context(baseline,proof,ident)
            if not context:
                continue
            for _ in range(4):
                verify = ['hc','exec'] + (['--on',machine] if machine else [])
                if call(verify + ['--','python3','-c',WORKER_VERIFY,*context,proof[0],target] + ([organization] if organization else [])) is not True:
                    break
                detail = native_identity(addr)
                if not same_worker(detail) or stamp(detail)!=stamp(baseline) or detail.get('screen')!='exact' or detail.get('reported') is not True:
                    break
                fresh = mismatch(exact_screen(addr),target,ident)
                last = native_identity(addr)
                if (not fresh or fresh[:2] != proof[:2] or stamp(last)!=stamp(baseline)
                        or last.get('screen')!='exact' or last.get('reported') is not True):
                    break
                key = 'enter' if fresh[2]==2 else ('down' if fresh[2]<2 else 'up')
                if key=='enter':
                    attempts[addr] = dict(birth=birth(baseline),parent=terminal['parent'])
                    save()
                call(['hc','keys',addr,key],False)
                if key=='enter':
                    after = native_identity(addr)
                    if (same_worker(after) and worker_context(after,proof,ident)==context and after.get('screen')=='exact' and
                            (after.get('status') or {}).get('state') in ('working','idle','done') and
                            re.fullmatch(r'Session copied to '+re.escape(target)+r'(?: and continued)?[.!]?',
                                         exact_screen(addr).strip(),re.I)):
                        moved.append(addr)
                        pending.remove(addr)
                        del attempts[addr]
                        save()
                    break
        except (Held, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            if addr not in pending:
                pending.append(addr)
    return moved,pending


def sign_in(name, ident=None, run=subprocess.run, address='', organization=''):
    """Sign one profile in, in this terminal: in its own login folder, with no key or token that would stand in for the
    login. The work login and every other folder stay as they are. With `address`, only that login of the profile will do."""
    ident=boundaries.identity() if ident is None else ident
    profile=boundaries.profiles(ident).get(name)
    if profile is None:
        print('Name the profile to sign in: '+', '.join(boundaries.profiles(ident)))
        return 2
    address = (address or '').casefold()
    if address and profile['emails'] and address not in profile['emails']:
        print('The requested account is not one of this profile\'s logins.')
        return 2
    if organization and not address:
        print('--organization needs --account.')
        return 2
    try:
        wanted = quota_resume.wanted_login(address, organization, boundaries.login_home(name, 'claude', ident)) if address else None
        if not address:
            for candidate in profile['emails']:
                quota_resume.wanted_login(candidate, folder=boundaries.login_home(name, 'claude', ident))
    except ValueError as why:
        print(str(why))
        return 2
    args=boundaries.start_env(name,'claude',ident)
    dropped={value for flag,value in zip(args,args[1:]) if flag=='-u'}
    env={k:v for k,v in os.environ.items() if k not in dropped}
    env.update(pair.split('=',1) for pair in boundaries.login_env(name,'claude',ident))

    def account():
        p=run(['claude','auth','status'],capture_output=True,text=True,timeout=20,env=env)
        try:
            d=json.loads(p.stdout)
            return quota_resume.login_fields(d) if d.get('loggedIn') else {}
        except (ValueError,AttributeError):
            return {}

    def right(key):
        email = key.get('account') or ''
        allowed = bool(email) and (not profile['emails'] or email in profile['emails'])
        return allowed and (not wanted or quota_resume.login_matches(key, wanted)) and quota_resume.profile_login_matches(key, name, ident)

    if not right(account()):
        if run(['claude','auth','login',*(['--email',address] if address else [])],env=env).returncode:
            print('Sign-in did not finish; run this command again.')
            return 1
        if not right(account()):
            print('Signed in to an account that is not '+(address or name+"'s")+'. Switch accounts in the browser and run this again.')
            return 1
    print(name+' is signed in.')
    return 0


def switch(name, address, ident=None, run=subprocess.run, organization=''):
    """Move one profile of this machine to another of its logins: he signs in once in the browser, then its agents, meter, soft stop
    and resume timers follow by themselves. No other profile or machine is touched."""
    ident=boundaries.identity() if ident is None else ident
    profiles,address=boundaries.profiles(ident),(address or '').casefold()
    profile=profiles.get(name)
    if profile is None:
        print('Name the profile to switch: '+', '.join(profiles))
        return 2
    if address not in profile['emails']:
        print('Name one of '+name+"'s logins with --account: "+', '.join(profile['emails']))
        return 2
    folder=boundaries.login_home(name,'claude',ident)
    others={n:boundaries.login_home(n,'claude',ident) for n in profiles if n!=name}
    shared=[n for n,home in others.items() if home==folder]
    if shared:
        print(name+' shares its login folder with '+', '.join(shared)+'. Give them their own folder first; nothing changed.')
        return 2
    before={n:quota_resume.login_key(home) for n,home in others.items()}
    if sign_in(name,ident,run,address,organization):
        return 1
    touched=[n for n,home in others.items() if quota_resume.login_key(home)!=before[n]]
    if touched:
        quota_resume.log_login('login-switch',others_changed=len(touched))
        print('Stop: the login of '+', '.join(touched)+' changed too.')
        return 1
    try:
        windows=quota_resume.read_claude_meter(folder)
    except Exception:  # the switch stands without its number; the next request of any session brings it
        windows={}
    fullest=max(windows.values(),key=lambda w:w['pct'],default=None)
    hit=quota_resume.soft_stop('claude',windows,folder)
    print('Meter: '+('%d%% used, resets %s; work %s.' % (round(fullest['pct']),quota_resume.clock(fullest['resets_at']),
          'is stopped' if hit else 'goes on') if fullest else 'no number yet; the next request brings it.'))
    moved=quota_resume.follow_login(folder)
    if moved:
        print('%d waiting session(s) now go on %s.' % (len(moved),'at once' if moved[0][1]<=quota_resume.now() else quota_resume.clock(moved[0][1])))
    try:
        live={t.get('address') for t in call(['hc','ls','--json'])['terminals'] if t.get('state')=='live'}
    except (Held,OSError,ValueError,KeyError,subprocess.TimeoutExpired):
        live=None
    behind=sorted({t for _,t in quota_resume.sessions_behind(folder) if t and (live is None or t in live)})
    quota_resume.log_login('login-switch',others_changed=0,moved=len(moved),behind=len(behind),meter=bool(fullest))
    print('Agents: '+('last request on the old login: '+', '.join(behind)+'; each moves with its next one.' if behind else 'none seen on the old login.'))
    return 0


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action',choices=['open','verify','profile','switch'])
    ap.add_argument('name',nargs='?',help='with `profile` or `switch`: the profile to sign in, in this terminal')
    ap.add_argument('--on',action='append',help='with `open` or `verify`: only this machine (`here` for this one); again for more')
    ap.add_argument('--show',action='store_true',help='show the first login space; only when Simon asked to log in')
    ap.add_argument('--account')
    ap.add_argument('--organization', help='organization id, name, subscription type or plan tier')
    a=ap.parse_args(argv)
    if a.action=='profile':
        return sign_in(a.name, address=a.account or '', organization=a.organization or '') if a.account or a.organization else sign_in(a.name)
    if a.action=='switch':
        return switch(a.name,a.account,organization=a.organization or '')
    subscriptions=[r for r in subscription_balance.load_subs() if r.get('provider')=='anthropic']
    # A login that lives in a profile's own folder is that profile's alone (`switch`), never the fleet's.
    records={r['account'].casefold() for r in subscriptions if re.fullmatch(EMAIL,r.get('account') or '') and not subscription_balance.sub_folder(r)}
    if subscriptions and not records:
        # A billing label has no native email semantics. Offer explicitly recorded work logins by address.
        ident=boundaries.identity()
        work_profiles=[p for p in boundaries.profiles(ident).values() if p['class']=='work']
        records={email.casefold() for email in ident.get('workClaudeLogins',[]) if isinstance(email,str)
                 and re.fullmatch(EMAIL,email) and sum(email.casefold() in p['emails'] for p in work_profiles)==1}
    records=sorted(records)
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
        try:
            wanted_login = quota_resume.wanted_login(target, a.organization or state.get('organization') or '')
        except ValueError as why:
            print(str(why))
            return 2
        if state.get('target') and target!=state['target']:
            raise Held('An unfinished login flow already owns spaces for '+state['target'])
        if state.get('organization') and state['organization'] != wanted_login.get('organization'):
            raise Held('An unfinished login flow already owns spaces for another organization.')
        if a.action=='verify' and not state.get('target'):
            raise Held('Open the login flow first.')
        fleet=machine_allocator.herdr_machines()
        if not isinstance(fleet,list):
            raise Held('Herdr machine inventory unavailable')
        machines={'':socket.gethostname().split('.')[0]}
        machines.update({m['name']:m['name'] for m in fleet})
        wanted={'' if n in ('here',machines['']) else n for n in a.on or []}
        if wanted-set(machines):
            print('Unknown machine: '+', '.join(sorted(wanted-set(machines)))+'. Known: here, '+', '.join(sorted(set(machines)-{''})))
            return 2
        quiet=machine_allocator.left_alone()
        for m in [m for m in machines if m and (m in quiet or wanted and m not in wanted)] + ([''] if wanted and '' not in wanted else []):
            if m in quiet:
                print(m+' | left alone: '+quiet[m])
            del machines[m]
        target_label = target + (' (' + quota_resume.login_label(wanted_login) + ')' if wanted_login.get('organization') else '')
        print('Use Claude account '+target_label+' on '+(', '.join(machines.values()) if wanted else 'every machine')+'.',flush=True)
        state.update(target=target)
        if wanted_login.get('organization'):
            state['organization'] = wanted_login['organization']
        state.setdefault('owned',{})
        def save():
            atomic_file.write_text(path,json.dumps(state),mode=0o600)
        reached={m['name'] for m in fleet if m.get('state')=='connected'} | {''}
        verified=set()
        focused=not a.show  # his view moves only for a login he asked for (hooks/view-focus-guard.py)
        ready=set()
        save()
        if a.action=='verify':
            print('Machine | Claude account' + (' | Organization | Type' if wanted_login.get('organization') else '') + ' | Verification')
        for machine,label in machines.items():
            reported = False
            try:
                if machine not in reached:
                    raise Held('disconnected')
                result=probe(machine,a.action,target)
                folder=result.get('folder')
                account=result.get('account')
                row=state['owned'].get(machine)
                if a.action=='verify':
                    valid = isinstance(account, str) and re.fullmatch(EMAIL, account)
                    shown = account if valid else 'signed out' if account == '' else 'unavailable'
                    actual_login = result.get('login') or {'account': (account or '').casefold()}
                    verdict = ('MATCH' if valid and quota_resume.login_matches(actual_login, wanted_login) else
                               'MISMATCH' if valid or account == '' else 'UNKNOWN')
                    plan = (' | ' + (actual_login.get('organization_name') or 'unknown organization') +
                            ' | ' + quota_resume.login_label(actual_login)) if wanted_login.get('organization') else ''
                    print(f"{label} | {shown}{plan} | {verdict}")
                    reported = True
                    if verdict == 'MATCH':
                        verified.add(machine)
                    live = owned(row,save) if row else None
                    if verdict == 'MATCH':
                        if live:
                            if not idle_login(row):
                                raise Held('Login terminal has active or unverified work; retained '+row['name'])
                            if owned(row,save):
                                do('space.close',id=row['id'],confirmed=True)
                        state['owned'].pop(machine,None)
                        save()
                        continue
                    if account is None or (account and not re.fullmatch(EMAIL,account)):
                        continue
                else:
                    live = owned(row,save) if row else None
                if not folder or not os.path.isabs(folder):
                    raise Held('no eligible trusted config or target-profile checkout; login space held')
                if live:
                    if a.action=='verify' and idle_login(row) and login_screen(row) in ('finished','unknown'):
                        # Open the login again inside this same owned machine space.
                        receipt = creation(do('tab.new',space=row['id'],name='claude-login',folder=folder,argv=['claude','/login'],focus=not focused))
                        row['retry'] = receipt
                        save()
                        owned(row,save)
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
                if a.action=='verify' and not reported:
                    print(label+' | unavailable | UNKNOWN')
                print(label+' | '+(str(exc) if isinstance(exc,Held) else 'native verification unavailable'))
        if a.action=='verify':
            moved,pending=sweep(target,verified,boundaries.identity(),state.setdefault('copy_attempts',{}),save,state.setdefault('ended',[]),
                                wanted_login.get('organization') or '')
            print('Workers moved: '+(', '.join(moved) or 'none'))
            if pending:
                print('Unconfirmed: '+', '.join(pending))
            if verified==set(machines) and not state['owned'] and not pending:
                if state['ended']:
                    state = {'ended':state['ended']}
                    save()
                else:
                    path.unlink()
                return 0
        return 0 if a.action=='open' and ready==set(machines) else 1


if __name__=='__main__':
    try:
        sys.exit(main())
    except (Held,OSError,ValueError,KeyError,subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc) if isinstance(exc,Held) else 'Native Claude login flow unavailable; retained current spaces.')
