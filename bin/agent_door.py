#!/usr/bin/env python3
"""Count agent messages by the shared report kinds; never refuse one in the count or save its text (bin/quiet_reports.py does).
Orders and merge words come from the native parent; only native human input is Simon's.
report --json exports aggregate counts only. --counts-only is an explicit safe fleet capability.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
ROLES = HERE.parent/'contracts/agent_roles.json'
LEADS = tuple(r['role'] for r in json.loads(ROLES.read_text())['roles'] if r['role'] != 'worker')
NAMES = tuple(prefix+role for role in (*LEADS,'worker') for prefix in ('','config '))  # as name() writes them
SHELLS = {'zsh','bash','sh','fish','dash','',None}
CLIMB = 6
# A read of the live system: one home for the count of the Orchestrator's day (bin/kpi.py).
PRODUCTION = ("supabase", "stripe", "revenuecat", "firebase", "postgres", "aws", "gcloud", "google-observability",
                  "googleplay", "meta", "posthog", "sentry", "appstoreconnect", "cloudflare", "vercel")
REGISTRY_RUN = re.compile(r"connector_registry\.py\s+run(?:\s+--[\w-]+(?:=\S+)?)*\s+([\w-]+)")
CLIS = ('gcloud', 'firebase', 'stripe', 'aws', 'psql', 'supabase', 'bq', 'gsutil', 'sentry-cli')
PROD_CLI = re.compile(r"(?:^|[|;&\n(]\s*)(?:npx\s+)?(?:" + "|".join(CLIS) + r")\s+"
                          r"(?!(?:config|use|login|auth|help|version)\b|-)")


def state_dir():
    return Path(os.environ.get('AGENT_DOOR_STATE') or Path.home()/'.agents/state/agent-door')


def table():
    return json.loads(ROLES.read_text())['messages']


def _get(address):
    from worker_liveness import hc_json
    return hc_json(["get", address], timeout=2)


def reader(*, tool='', given=None, recipient='', get=None, delegated=None, human=False, first=False, headless=False, audience=None, payload=None, budget_s=None):
    """The one audience decision: person, agent, unknown. Unknown receives the person's checks.

    The destination, never words in the message, decides. A shared service channel is human even
    when a bot posts there. Native workers address their parent until a later human input addresses
    them directly; a main chat remains human when an agent wakes it. No network read for that case.
    """
    if audience is not None:
        return audience if audience in ('person', 'agent') else 'unknown'
    given = given or {}
    if tool:
        if tool in ('Write', 'Edit', 'apply_patch') or tool.endswith('__apply_patch'):
            return 'agent'  # an artifact, not a send
        if tool in ('Agent', 'Task'):
            return 'agent'
        if tool in ('hc', 'SendMessage'):
            return 'agent'  # a native terminal, including a program/job, is the destination
        if re.search(r'slack|gmail|mail|github|chat|sms', tool, re.I):
            return 'person'  # includes shared channels; a bot sender changes no audience
        return 'unknown'
    if payload is not None:
        found = []
        def provenance():
            try:
                import reply_shape
                path = payload.get('transcript_path') or ''
                _, typed, opened = reply_shape.latest_prompt(path) if os.access(path, os.R_OK) else ('', False, True)
                found.append((typed, opened, reply_shape.headless_codex(path)))
            except Exception:
                found.append(None)
        if budget_s is None:
            provenance()
        else:
            import threading
            worker = threading.Thread(target=provenance, daemon=True)
            worker.start()
            worker.join(max(0, min(float(budget_s), .09)))
            if worker.is_alive():
                return 'unknown'
        if not found or found[0] is None:
            return 'unknown'
        human, first, headless = found[0]
    delegated = os.environ.get('AGENT_DELEGATED_WORKER') == '1' if delegated is None else delegated
    if headless or os.environ.get('CLAUDE_CODE_ENTRYPOINT', '').startswith('sdk') or os.environ.get('AGENT_ROLE') == 'judge':
        return 'agent'
    if delegated:
        return 'person' if human and not first else 'agent'
    return 'person'


# One exception table for human limits. A new exception belongs here, beside reader(), not in a guard.
HUMAN_EXCEPTIONS = {
    'typed-skill': r'(?<!\S)/[\w:.-]+(?=\s|$)',
    'full-text': r'\b(?:in full|in detail|full (?:text|detail|version)|all[- ]inclusive|everything|verbose)\b',
    'plan-or-prompt': r'\b(?:plan|prompt|script|paste[- ]ready|ready to paste|checklist|specification)\b',
    'requested-list': r'\b(?:all|every|complete|full|detailed)\b.{0,60}\b(?:update|status|list|table|steps|report|options)\b',
    'decision-options': r'\b(?:options|choices)\b',
    # Main's content-allowance vocabulary, distinct from whether a human length default applies.
    'send-content': r'\b(?:plans?|prompts?|scripts?|write-?ups?|full|in full|detailed|details|everything|every|all(?!\s+(?:ok|okay|good|done|set|fine|right|green|clear|passing|merged|clean)\b)|paste(?:-?ready|able)?|steps?|step[- ]by[- ]step|checklist|spec|template|instructions|long(?:er)?)\b',
    'send-target': r'\b(?:send|dm|message|msg|tell|ask|reply|respond|email|e-mail|slack|draft|post|him|her|(?:give|send|tell|ask|show) them|the team|channel)\b|(?<!\S)@\w',
}


def human_exception(prompt):
    """Which human request needs its content whole. Only the caller's verified typed prompt enters here."""
    import typed_messages
    raw = str(prompt or '')
    if typed_messages.TYPED_SKILL_RE.match(raw):
        return 'typed-skill'
    own = typed_messages.own_text(raw)
    if not own:
        return ''
    return next((kind for kind, pattern in HUMAN_EXCEPTIONS.items()
                 if not kind.startswith('send-') and re.search(pattern, own, re.I | re.S)), '')


def human_send_allowance(prompt):
    """Main's existing typed content allowance, kept beside the human exceptions without widening it."""
    import typed_messages
    own = typed_messages.own_text(str(prompt or ''))
    content = re.search(HUMAN_EXCEPTIONS['send-content'], own, re.I)
    target = re.search(HUMAN_EXCEPTIONS['send-target'], own, re.I)
    return f'{content[0]} / {target[0]}' if content and target else ''


def limited_text(text, prompt=''):
    """The surrounding human prose to measure. Preserve tables, requested content and decision options whole.
    This returns a view for checks; it never edits what is delivered. Fenced blocks are handled by human_lines.
    """
    exception = human_exception(prompt)
    if exception and exception != 'typed-skill':
        return ''
    lines, out, html, listed = str(text or '').splitlines(), [], False, False
    for line in lines:
        if re.search(r'<table\b', line, re.I):
            html = True
        if html:
            html = not bool(re.search(r'</table\s*>', line, re.I))
            continue
        if line.lstrip().startswith('|'):
            continue
        # Decision options remain complete, whatever their number or length.
        if re.match(r'^\s*(?:[-*]\s*)?(?:\*\*)?(?:\(?[a-h][).:]|option\s+\w+[:.)])\s', line, re.I):
            continue
        if exception == 'typed-skill':
            if re.match(r'^\s*(?:[-*•]|\d+[.)])\s+', line):
                listed = True
                continue
            if listed and (not line.strip() or line[:1].isspace()):
                continue
            listed = False
        out.append(line)
    return '\n'.join(out)


def who(address, get=_get):
    """{address, role, scope, parent, profile} of a live agent; {} when this machine cannot tell."""
    t = get(address) if address else {}
    labels = t.get("labels") or {}
    if not t.get("address"):
        return {}
    me = {"address": t["address"], "parent": t.get("parent") or "", "scope": labels.get("scope") or "",
          "profile": labels.get("profile") or "", "role": labels.get("role") or ""}
    if me["role"] in LEADS:
        me["scope"] = me["scope"] or "project"
        return me
    if not me["parent"]:  # a chat Simon opened leads its own work; a worker whose parent ended is not judged
        state = t.get("status") if isinstance(t.get("status"), dict) else {}
        if labels.get("launch_id") or (t.get("agent") or state.get("app")) in SHELLS:
            return {}
        return dict(me, role="orchestrator", scope=me["scope"] or "project")
    me["role"], above = "worker", me["parent"]
    for _ in range(CLIMB):
        if me["scope"]:
            break
        up = get(above)
        me["scope"] = (up.get("labels") or {}).get("scope") or ""
        if (up.get("labels") or {}).get("role") in LEADS or not up.get("parent"):
            break
        above = up["parent"]
    me["scope"] = me["scope"] or "project"
    return me


def name(agent) -> str:
    return ("config " if agent["scope"] == "config" else "") + agent["role"]


# A list mark, a heading, bold signs or an emoji before a label.
DECORATION = re.compile(r'^(?:[-*+#_\s]|\d+[.)]\s|[^\w\s`>"\'\[(<$/~])+')


def message_kind(text, definitions=None, opening=False):
    """Count explicit report labels; quotes/code do not create a kind, unknown never implies routine. The first line needs only
    the word ("READY #12", "done, preserved: ..."), a later one its colon. `opening` reads the first line alone."""
    from worker_liveness import NAMED
    try:
        kinds=(table() if definitions is None else definitions)['kinds'];found=set();fence=None;first=True
        for line in str(text).splitlines():
            line=line.strip()
            if line.startswith(('```','~~~')):
                fence=None if fence == line[:3] else line[:3];continue
            if fence or line.startswith('>'):continue
            if line.startswith('[from ') and (tag:=NAMED.match(line)):line=line[tag.end():].strip()
            line=DECORATION.sub('',line)
            if not line:continue
            for kind,data in kinds.items():
                if data.get('opening') and not first:continue
                labels='|'.join(re.escape(v) for v in [kind,*data['labels']])
                if re.match(r'(?i)^(?:REPORT:\s*)?(?:'+labels+(r')\b' if first else r')[*_]*(?:\s*:|\s*\||$)'),line):found.add(kind)
            first=False
            if opening:break
        return max(found,key=lambda kind:kinds[kind]['priority']) if found else 'unknown'
    except (OSError,ValueError,KeyError,TypeError,AttributeError):return 'unknown'


def append(row):
    """One text-free row of the message journal."""
    folder=state_dir();folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    with open(os.open(folder/'messages.jsonl',os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600),'a',encoding='utf-8') as out:
        out.write(json.dumps(row)+'\n')


def check(address,text,sender=None,get=_get,now=None):
    """Count an observed outbound send. Identity/delivery uncertainty is not a refusal or a proved Top turn."""
    import agent_sends
    sender=sender or os.environ.get('HC_TERMINAL_ID','')
    try:me,to=who(sender,get) if sender else {},who(address,get)
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):me,to={},{}
    at=time.time() if now is None else now
    try:rules=table()
    except (OSError,ValueError):rules={'kinds':{}}
    kind=message_kind(text,rules)
    row=dict(at=at,sender=name(me) if me else '',recipient=name(to) if to else '',kind=kind,
             verdict='counted',mode='count',identity_known=bool(me and to),hashes=agent_sends.digests(text))
    try:append(row)
    except OSError:pass
    if get is _get or me and to:
        import config_feed
        config_feed.message(row['sender'],row['recipient'],text,at=at)
    return ''


QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*\"""")


LIVE_NAME = re.compile('|'.join(CLIS) + r'|connector_registry\.py')  # no line without one of these runs anything live
BEFORE_PROGRAM = {'env', 'sudo', 'npx', 'if', 'then', 'else', 'while', 'do', '!', '{'}  # what stands before the program that runs


def program(words) -> list:
    """The words from the program a command runs on: assignments, BEFORE_PROGRAM, `timeout` and `nice` before it left out."""
    from connector_registry import unwrapped
    while words:
        name = Path(words[0]).name
        if re.match(r'[A-Za-z_]\w*\+?=', words[0]) or name in BEFORE_PROGRAM:
            words = words[1:]
            while name in ('env', 'sudo') and words and words[0].startswith('-'):
                words = words[2 if words[0] in ('-u', '-g') else 1:]
        else:
            rest = unwrapped(words)
            if rest == words:
                break
            words = rest
    return words


def commands_of(command) -> list:
    """[(words from the program on, fed)] of each command of a shell line; fed when a pipe, a file or a heredoc gives it its
    input. A psql proven to stay on this machine is not called psql here. ValueError when the line cannot be split."""
    from agent_sends import HEREDOC, shell_read
    from connector_registry import without_local_psql

    def marked(match):  # the heredoc's text goes; what follows its marker on the same line still runs
        after = re.sub(r"^.*?<<-?\s*['\"\\]?" + match['end'] + r"['\"]?", '', match[0].split('\n', 1)[0])
        return f' < heredoc {after} ; '
    found, words, fed, skip = [], [], False, False
    for token in shell_read(HEREDOC.sub(marked, command), without_local_psql)[1] + [';']:
        if token and not token.strip(';&|()<>'):
            if set(token) & set('<>') and '(' not in token:  # a redirect and its file
                skip, fed = True, fed or '<' in token
                continue
            skip = False  # `< <(psql …)`: what the bracket holds is a command, no file name
            if words:
                found.append((program(words), fed))
                words, fed = [], False
            fed = fed or token in ('|', '|&')
        elif skip:
            skip = False
        else:
            words.append(token)
    return found


def live_commands(command) -> list:
    """[(words, fed)] of each command of a shell line that runs on a live system. A name inside a quoted text runs nothing."""
    def registry(text):
        return any(p in PRODUCTION for p in REGISTRY_RUN.findall(text))
    if not LIVE_NAME.search(command):
        return []
    try:
        found = commands_of(command)
    except ValueError:  # a line that cannot be split is taken as it stands, and as a write
        return [([], True)] if PROD_CLI.search(command) or registry(command) else []
    live = []
    for words, fed in found:
        name = Path(words[0]).name if words else ''
        if name == 'psql':
            runs = not {'--version', '--help', '-V', '-?'} & set(words)
        else:
            runs = name in CLIS and len(words) > 1 and not re.match(r'-|(?:config|use|login|auth|help|version)\b', words[1])
        if runs or registry(' '.join("''" if re.search(r'\s', w) else w for w in words)):  # a word with a space was quoted text
            live.append((words, fed))
    return live


def reads_production(tool, tool_input) -> bool:
    """A command or MCP tool that reads a live system. A name inside a quoted message or a written file reads nothing."""
    if tool == 'Bash':
        return bool(live_commands(str((tool_input or {}).get('command') or '')))
    return str(tool or '').startswith('mcp__') and 'docs' not in tool and any(f'_{p}__' in tool.lower() for p in PRODUCTION)


# A live call counts as a write unless it can be seen to be a read. Only asked where a wrong "no" would let a write through.
READS = re.compile(r'(?<![a-z])(?:select|explain|show|list|ls|describe|get|read|retrieve|search|logs?|tail|status|view)(?![a-z])', re.I)


HANDED_ON = "Orchestrator session: this is an area's work."  # opens each refusal; bin/kpi.py leaves such a try out of the day


ACROSS = "This message goes to another profile."  # opens each refusal below


def across_profiles(address, sender=None, get=_get, orchestrator=None) -> str:
    """Why this message goes through the Orchestrators instead, or ''. Between two profiles only their Orchestrators talk; the config
    area serves every profile, a parent and its own agents always talk, and a terminal that cannot be read refuses nothing."""
    sender = sender or os.environ.get('HC_TERMINAL_ID', '')

    def place(start):
        """(labels, profile, scope, every parent above): a worker without the labels has those of the nearest agent above it."""
        labels, profile, scope, above, at = {}, '', '', [], start
        for step in range(CLIMB):
            t = get(at) if at else {}
            if not t.get('address'):
                break
            here = t.get('labels') or {}
            labels = labels if step else here
            profile, scope = profile or here.get('profile') or '', scope or here.get('scope') or ''
            at = t.get('parent') or ''
            above.append(at)
        return labels, profile, scope, above
    try:
        (mine, from_, my_scope, over_me), (theirs, to, scope, over_them) = place(sender), place(address)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return ''
    if not from_ or not to or from_ == to or 'config' in (scope, my_scope) and (scope == 'config' or theirs.get('role') == 'orchestrator'):
        return ''
    if address in over_me or sender in over_them or mine.get('role') == theirs.get('role') == 'orchestrator':
        return ''

    def lead(profile):
        if orchestrator:
            return orchestrator(profile)
        import agent_roles
        import boundaries
        t = agent_roles.find(agent_roles.load(), 'orchestrator', profile=profile, owner=bool(boundaries.profiles().get(profile, {}).get('owner')))
        return t['address'] if t else ''
    try:
        first = to if mine.get('role') == 'orchestrator' or my_scope == 'config' else from_
        found = lead(first)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        found = ''
    way = (f"Send it to {found}, the Orchestrator of {first}" if found else
           f"No Orchestrator of {first} is live; start it with agent_roles.py start orchestrator --cwd <a repo of {first}> and give it the message")
    return (f"{ACROSS} {address} belongs to {to}, you to {from_}. {way}"
            + ("; it gives the work to its own agents." if first == to else f"; it talks to the Orchestrator of {to}."))


def rows(days,now=None):
    since=(time.time() if now is None else now)-days*86400
    try:return [r for line in (state_dir()/'messages.jsonl').read_text().splitlines() if (r:=json.loads(line)).get('at',0)>=since]
    except (OSError,ValueError,KeyError):return None


def counts(days,now=None):
    data=rows(days,now)
    if data is None:return [dict(kind='unobserved-source',count=1,worker_to_top=0,sub_to_top=0,unknown_identity=1)]
    by={};known=set(table().get('kinds',{}))
    for row in data:
        if row.get('verdict') in ('refused','note'):continue  # never sent, or a remark on a counted send; bin/quiet_reports.py report counts it
        kind=row.get('kind') or 'unknown'
        if kind not in known:kind='unknown'
        got=by.setdefault(kind,dict(kind=kind,count=0,worker_to_top=0,sub_to_top=0,unknown_identity=0))
        got['count']+=1;top=row.get('recipient')=='orchestrator'
        got['worker_to_top']+=int(top and row.get('sender') in ('worker','config worker'))
        got['sub_to_top']+=int(top and row.get('sender') in ('sub-orchestrator','config sub-orchestrator'))
        got['unknown_identity']+=int(not row.get('identity_known',False))
    return list(by.values())


def _at(stamp):
    import datetime
    return datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()


def per_finished(days=1, now=None):
    """(messages between agents, rows of open work that ended) in these days; None for a number that cannot be read. Fewer messages for each
    finished row is the aim: results are read from the shared rows, a message is for a fact, a handover or a warning."""
    import obligations
    import record_sync
    now = time.time() if now is None else now
    sent = rows(days, now)
    sent = None if sent is None else sum(r.get('verdict') not in ('refused', 'note') for r in sent)
    try:
        ended = {}
        for root in obligations.store_roots():
            for line in record_sync.lines(root, 'obligations'):
                if '"close"' in line:
                    with suppress(ValueError, KeyError, TypeError):
                        row = json.loads(line)
                        if row['t'] == 'close' and now - days * 86400 <= float(row['ts']) <= now:
                            ended[row['id']] = 1
        return sent, len(ended)
    except OSError:
        return sent, None


def _elsewhere(days):
    """Request aggregates only; an old peer rejects --counts-only before it can export raw rows."""
    import machine_allocator
    from agent_sends import _remotes
    out=[];silent=0;known=set(table()['kinds'])|{'unknown','unavailable-machines','unobserved-source'}
    for machine in _remotes():
        try:
            result=machine_allocator.run_hc(['hc','exec','--on',machine,'--timeout','20','bash','-lc',
                                   f'python3 ~/.agents/bin/agent_door.py report --days {days:g} --counts-only --json'],capture_output=True,text=True,timeout=30)
            data=json.loads(result.stdout) if result.returncode==0 else None
            if not isinstance(data,list) or any(set(r)!={'kind','count','worker_to_top','sub_to_top','unknown_identity'} or r['kind'] not in known or any(type(r[k]) is not int or r[k]<0 for k in r if k!='kind') for r in data):raise ValueError('unknown aggregate schema')
            out+=data
        except (OSError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired):silent+=1
    return out,silent


def report(days,fleet=False):
    data=counts(days);silent=0
    if fleet:
        more,silent=_elsewhere(days);data+=more
    by={}
    for row in data:
        got=by.setdefault(row['kind'],dict(kind=row['kind'],count=0,worker_to_top=0,sub_to_top=0,unknown_identity=0))
        for key in got:
            if key!='kind':got[key]+=row[key]
    if silent:by['unavailable-machines']=dict(kind='unavailable-machines',count=silent,worker_to_top=0,sub_to_top=0,unknown_identity=0)
    return [by[k] for k in sorted(by)]


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='cmd',required=True)
    check_=sub.add_parser('check');check_.add_argument('terminal');check_.add_argument('--from',dest='sender')
    report_=sub.add_parser('report');report_.add_argument('--days',type=float,default=1);report_.add_argument('--fleet',action='store_true')
    report_.add_argument('--json',action='store_true');report_.add_argument('--counts-only',action='store_true')
    args=parser.parse_args(argv)
    if args.cmd=='check':print('counter only: no message is refused');return 0
    data=report(args.days,args.fleet)
    print(json.dumps(data) if args.json else '\n'.join(str(r) for r in data))
    observed=sum(r['count'] for r in data if r['kind'] not in ('unavailable-machines','unobserved-source'))
    if observed:
        try:
            import orchestrator_log
            orchestrator_log._append([dict(t='message-counter-report',at=time.time(),text_free=True,observed_sends=observed)],orchestrator_log.log_path())
        except OSError:pass
    return 0


if __name__=='__main__':sys.exit(main())
