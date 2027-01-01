#!/usr/bin/env python3
"""Run one command on another machine of ours, on this folder's state as it stands: committed or not, nothing pushed.

  run_there.py [--on MACHINE] [--from MACHINE] [--dir FOLDER] [--in SUBFOLDER] [--name NAME] [--keep] -- <command>
  run_there.py --on MACHINE --name NAME --done      takes a kept folder away
  run_there.py --sim [--on MACHINE] -- '<command>'  a simulator or Xcode step, on the Mac the placer names; the hook before a command does this by itself

--on: a name of the register; without it `machine_allocator.py place` picks one with room. --from: the folder is on that machine (needs --dir).
The state travels as one commit in a Git bundle, so ignored files (.env.local, node_modules) stay where they are. There it stands in
~/.herdr/worktrees/<repo>/run-there-<name>, next to the clone at the same path under the home folder; packages are copied from that clone when the
lock file is the same, else installed. A machine without that clone gets nothing, so a personal folder never reaches a work machine. The command waits
for its turn in that machine's own line (local-capacity.py, with the caller's session and priority), its installs too, and its exit code comes back; 75: nothing
was started. The folder leaves with the run unless --keep, which makes the next run of the same name quick.
--sim keeps it (built apps stay for the next step), rewrites this folder's and the home's path, takes named /tmp files along, lets the app there reach the
local ports the step names, and brings new files back from .context and the named /tmp folders. AGENT_SIM_HERE="<why>" before a command keeps it here.
"""
# mainstream: a remote build host gets the sources and runs the command, as Mutagen, Mirror and Buildkite agents do; `git bundle` is Git's own way
# to carry commits without a server, https://git-scm.com/docs/git-bundle
import argparse
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import socket
import subprocess
import sys
import tarfile
import time

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import boundaries  # noqa: E402
import machine_allocator  # noqa: E402

NOT_STARTED = 75
PATHS = 'export PATH="$HOME/.local/launchers:$HOME/.local/bin:$PATH"; '
# The folder's own index is only copied, so its staged state stays as it is. "$@": the name, then commits the other side has.
SNAPSHOT = r"""set -e; cd "$1"; name=$2; shift 2; cd "$(git rev-parse --show-toplevel)"
i=$(mktemp); trap 'rm -f "$i"' EXIT; cp "$(git rev-parse --git-path index)" "$i"; GIT_INDEX_FILE=$i git add -A
c=$(git -c user.name=run-there -c user.email=run-there@localhost commit-tree "$(GIT_INDEX_FILE=$i git write-tree)" -p HEAD -m 'state of a working folder')
r=refs/run-there/$name-$$; git update-ref "$r" "$c"; trap 'rm -f "$i"; git update-ref -d "$r"' EXIT; not=()
for h in "$@"; do [ "$h" != "$c" ] && git cat-file -e "$h^{commit}" 2>/dev/null && not+=("^$h"); done
echo "$c"; git bundle create -q - "$r" ${not[@]+"${not[@]}"}"""
WHERE = r"""cd "$1"; top=$(git rev-parse --show-toplevel); main=$(cd "$(git rev-parse --git-common-dir)/.." && pwd); echo "${main#"$HOME"/}"; echo "$top"; git remote get-url origin"""
KNOWN = r"""cd "$HOME/$1" 2>/dev/null && git remote get-url origin && git for-each-ref --sort=-committerdate --count=200 --format='%(objectname)' refs/run-there refs/remotes"""
SETUP = r"""set -e; main="$HOME/$1"; t="$HOME/.herdr/worktrees/$(basename "$1")/run-there-$2"; commit=$3
b=$(mktemp); trap 'rm -f "$b"' EXIT; cat > "$b"; cd "$main"; git fetch -q --no-write-fetch-head "$b" "+$(git bundle list-heads "$b" | cut -d" " -f2):refs/run-there/$2"
[ -e "$t/.git" ] || { git worktree prune; git worktree add -q --detach "$t" "$commit"; }
cd "$t"; git checkout -q --force --detach "$commit"; git clean -fdq; echo "$t" """
# Under the lease: the packages first, then the command in its folder. A project's install may write Git hooks (lefthook), and those belong to the whole clone there: they go to a
# folder thrown away, or the clone's hooks name a program in this folder after it is gone.
WORK = r"""main="$HOME/$1"; sub=$2; for d in . "$sub"; do [ -f "$d/package-lock.json" ] || continue; stamp="$d/node_modules/.run-there-lock"
  cmp -s "$d/package-lock.json" "$stamp" && continue
  rm -rf "$d/node_modules"
  if [ -d "$main/$d/node_modules" ] && cmp -s "$d/package-lock.json" "$main/$d/package-lock.json"; then
    if [ "$(uname)" = Darwin ]; then cp -cR "$main/$d/node_modules" "$d/"; else cp -a --reflink=auto "$main/$d/node_modules" "$d/"; fi
  else h=$(mktemp -d); (cd "$d" && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0="$h" npm ci --no-audit --no-fund >&2); r=$?; rm -rf "$h"; [ $r = 0 ]; fi || { echo "run-there: no packages in $d" >&2; exit 75; }
  cp "$d/package-lock.json" "$stamp"; done; cd "$sub" && exec bash -c "$3" """
DONE = r"""cd "$HOME/$1" && { t="$HOME/.herdr/worktrees/$(basename "$1")/run-there-$2"; [ ! -e "$t" ] || git worktree remove --force "$t"; git update-ref -d "refs/run-there/$2"; [ ! -e "$t" ]; }"""


# ssh without a terminal lets the other side run on when this side dies, so the job there ends when its standard input does.
JOB = r"""cd "$1" || exit 75; shift; exec 3<&0; set -m; "$@" < /dev/null & job=$!; set +m
( cat <&3 > /dev/null; kill -TERM -- -$job ) > /dev/null 2>&1 & look=$!; wait $job; code=$?; kill $look; exit $code"""


GATE = ('bash', '-c', 'exec python3 ~/.agents/bin/local-capacity.py run "$@"', 'gate')

# A simulator or Xcode step (--sim). Commands that only name these words (a search, a message, a brief) are no step.
SIM_WORDS = re.compile(r'simctl|xcodebuild|(?:claim|release)-sim|\b(?:axe|idb)\b|\bios\b')
LOOK = r"""(?!(?:simctl\s+(?:list|help|runtime)|xcodebuild\s+-(?:version|list|show\w*)|(?:axe|idb)\s+(?:--?\w*(?:help|version)|\S+\s+--help|list\S*))\b)"""
STEP = re.compile(r"""(?:^|[;&|(`\n{]|\b(?:do|then|else|time|nice|exec|env|timeout\s+\S+)\s)\s*(?:\w+=(?:"[^"]*"|'[^']*'|\S*)\s+)*(?:(?:/usr/bin/)?xcrun\s+)?"""
                  + LOOK + r"""(?:simctl|xcodebuild|axe|idb)\s|\b(?:claim|release)-sim\b|\brun\b[^;&|\n]*\s--\s+(?:xcrun\s+simctl|xcodebuild)\b|\bnpm run \S*\bios\b"""
                  r"""|\b(?:ba|z)?sh \S*ios/scripts/\S+""")
STAYS = (  # what belongs to this Mac, and why
    (re.compile(r"AGENT_SIM_HERE=(?:\"([^\"]+)\"|'([^']+)'|(\S+))"), None),
    (re.compile(r'-exportArchive|\barchive\b|altool|notarytool|devicectl|allowProvisioning'), 'it signs, uploads or uses the iPhone itself, and that login or device is on this Mac'),
    (re.compile(r'\bopen\b[^;&|\n]*(?:Simulator|Device ?Hub)|devices://'), 'it opens a window for the person at this Mac'),
    (re.compile(r'platform=macOS'), 'it builds for this Mac'),
    (re.compile(r'\blocal:ios\b|run-local\.sh'), "the app's local database and server run on this Mac"),
    (re.compile(r'\bp?kill +(?:-\w+ +)*(?!\$|%|-)\S|\bgit (?:add|commit|push|merge|checkout|switch|restore|reset|stash|apply|worktree)\b|\b(?:hc|gh)\s|sed -i|port-slot|\blocal:(?:up|stack|db)\b'),
     'the same command also changes something here; the simulator part in a command of its own goes to the other Mac'))
LOCAL_TOOLS = re.compile(r'(?:^|[;&|(`\n]|\b(?:do|then|timeout \S+))\s*(docker|hc|gh|psql)\s')
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n\s*\2(?=\n|$)", re.S)
INNER = re.compile(r"""(\b(?:ba|z)?sh\s+-l?c\s+)(?:'([^']*)'|"([^"]*)")""")
RUNS = re.compile(r'\b(?:(?:ba|z)?sh|python3?|node)\s+(?:-\w+\s+)*("?[^\s;&|()<>]+)')
TMP = re.compile(r'(?:/private)?/tmp/[\w./-]*[\w-]')
WALKS = '.local/state/agents/worker-reports/'  # where walks keep their scripts and pictures: these go along too, the written reports beside them don't
WALK = re.compile(r'(?:~|\$HOME|\$\{HOME\}|/Users/\w+)/' + re.escape(WALKS) + r'[\w./-]*[\w-]')
KEYS = re.compile(r'[\w./~-]*(?:\.env(?:\.\w+)?|\.(?:p8|p12|pem|key|keychain))\b')  # a login or a key never leaves this Mac
WORDS = ('.md', '.txt', '.jsonl', '.log', '.html', '.env')
ONLY_HERE = re.compile(r'(?:~|\$HOME|\$\{HOME\}|/Users/\w+)/(?!\.agents/bin/|Library/Developer/|\.local/bin/)[\w./-]*[\w-]')  # a file of this Mac that does not go along
HEAVY = re.compile(r'xcodebuild|\bnpm\b|\bnode\b|\.(?:sh|mjs|py)\b')
DEVICES = Path('Library/Developer/CoreSimulator/Devices')
LEFT_THERE = ('DerivedData', 'SourcePackages', 'Build', '*.app', '*.xcresult', 'node_modules', 'local-ios')  # built there, needed there
KEPT_S, MOST, SCRIPTS = 6 * 3600, 20_000_000, ('.sh', '.py', '.mjs', '.js', '.ts')


def bare(text):
    """TEXT without its quoted words and without the files it writes; the text of `bash -c` and of a file it runs itself stays."""
    bodies = [m[4] for m in HEREDOC.finditer(text) if any(Path(name.strip('"')).name in text[:m.start()].rsplit('\n', 1)[-1] + m[3] for name in RUNS.findall(text[m.end():]))]
    text = INNER.sub(lambda m: m[1] + '; ' + (m[2] or m[3] or '') + ' ;', HEREDOC.sub('\n', text))
    return '\n'.join([re.sub(r"'[^']*'|\"[^\"$]*\"", '""', text), *bodies])


def named(text, folder):
    """The files and folders under /tmp that TEXT names, with `$S/walk.sh` read where S=/tmp/... stands in it."""
    for name, value in re.findall(r"(?:^|[;&\s])(\w+)=[\"']?((?:/private/tmp|/tmp|~|\$HOME|\$\{HOME\}|/Users/\w+)/[^\s;&\"']+)", text):
        text = re.sub(r'\$(?:\{%s\}|%s\b)' % (name, name), lambda _: value, text)
    walks = {Path(os.path.expanduser(re.sub(r'\$HOME|\$\{HOME\}', '~', hit))) for hit in WALK.findall(text)}
    return {Path(hit) for hit in TMP.findall(text)} | {p for p in walks if p.suffix not in WORDS} | {Path(folder, hit) for hit in re.findall(r'(?<![\w-])\.context/[\w./-]*[\w-]', text)}, text


def reads(text, folder):
    """Every file that goes along with TEXT: the ones it names and the ones those scripts name."""
    paths, new, _ = set(), *named(text, folder)
    while new := {p for p in new if p.is_file() and p.stat().st_size <= MOST and not KEYS.search(p.name)} - paths:
        paths |= new
        new = set().union(*(named(p.read_text(errors='replace'), folder)[0] for p in new if p.stat().st_size < 400_000 and p.suffix in SCRIPTS))
    return paths


def is_step(text, folder):
    """Whether TEXT drives a simulator or Xcode, itself or by a script it runs."""
    if STEP.search(bare(text)):
        return True
    for name in RUNS.findall(HEREDOC.sub('\n', named(text, folder)[1])):
        path = Path(folder, os.path.expandvars(os.path.expanduser(name.strip('"'))))
        try:
            # a walk somebody wrote for this step; a program of the project or of this config that only speaks of simulators is none
            if (TMP.match(str(path)) or {'.context', 'ios'} & set(path.parts)) and path.stat().st_size < 400_000 and STEP.search(path.read_text(errors='replace')):
                return True
        except OSError:
            continue
    return False


def sim_note(top):
    return Path.home() / '.agents/state/sim-step' / re.sub(r'[^\w-]+', '-', str(top)).strip('-')


def sim_place(boundary, top=None):
    """(machine or None for this one, why this one). A folder stays where its last step ran: the built app and the booted device are there."""
    last = noted(top)
    rows = [row for row in machine_allocator.read_registry().get('machines', []) if row.get('name') == last.get('machine')]
    if last and time.time() - last['at'] < (KEPT_S if last['machine'] else 1800) and (last['machine'] is None or rows and not machine_allocator.closed(rows[0])):
        return last['machine'], last['why']
    said = subprocess.run([sys.executable, str(BIN / 'machine_allocator.py'), 'place', '--boundary', boundary, '--kind', 'ios', '--stage', 'native', '--json', '--dry-run'],
                          capture_output=True, text=True, timeout=20)
    try:
        answer = json.loads(said.stdout)
        first = (answer.get('placements') or [{'local': True}])[0]
        if not first.get('local'):
            return first['name'], ''
        others = {**(answer.get('refused') or {}), **(answer.get('busy') or {})}
        return None, '; '.join(f'{name}: {why}' for name, why in others.items() if 'needs macOS' not in str(why))[:300] or 'no other Mac is in the register for this work'
    except (ValueError, KeyError, TypeError):
        return None, 'the placer gave no answer'


def noted(top):
    return noted_at(sim_note(top))


def noted_at(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def remember(top, machine, why='', **more):
    note, old = sim_note(top), noted(top)
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(json.dumps({**(old if old.get('machine') == machine else {}), **more, 'top': str(top), 'machine': machine, 'why': why, 'at': time.time()}))


def last_folder(chat):
    notes = [(n['at'], n['top']) for path in sim_note('x').parent.glob('*') if (n := noted_at(path)).get('chat') == chat and chat]
    return Path(max(notes)[1]) if notes else None


def sweep():
    """Takes away the folder there of every project folder that is gone here or had no step for a day."""
    for note in sim_note('x').parent.glob('*'):
        try:
            last = json.loads(note.read_text())
            if Path(last['top']).is_dir() and time.time() - last['at'] < 86400:
                continue
            if last.get('machine') and last.get('repo'):
                shell(last['machine'], DONE, last['repo'], last['name'], capture_output=True, timeout=60)
            note.unlink()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            continue


def devices(home):
    """{name: id} of the simulators of this machine, read from their own files (simctl takes a second)."""
    found = {}
    for path in Path(home, DEVICES).glob('*/device.plist'):
        try:
            one = plistlib.loads(path.read_bytes())
            found[one['name']] = {'id': one['UDID'], 'on': one.get('state') == 3}
        except (OSError, ValueError, KeyError, plistlib.InvalidFileException):
            continue
    return found


def sim_step(text, cwd, chat=''):
    """For the hook before a command: (the command that runs TEXT on the other Mac, '') or (None, why it stays); (None, '') when it is no such step."""
    if not SIM_WORDS.search(text) and not re.search(r'\.(?:sh|mjs|py)\b', text) or 'run_there.py' in text or not machine_allocator.his_mac() or not is_step(text, cwd):
        return None, ''
    for sign, why in STAYS:
        if hit := sign.search(text):
            return None, why or next(filter(None, hit.groups()))
    first = re.search(r"(?:^|[;&\n])\s*cd\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s;&|]+))", text)
    folder = Path(cwd, os.path.expandvars(os.path.expanduser(next(filter(None, first.groups()))))) if first else Path(cwd)
    for folder in (folder, Path(cwd), last_folder(chat)):  # a walk's own folder is no project: then the one this chat stands in, or used last
        where = subprocess.run(['bash', '-c', WHERE, 'run-there', str(folder)], capture_output=True, text=True) if folder and folder.is_dir() else None
        if where and not where.returncode and len(where.stdout.splitlines()) == 3:
            break
    else:
        return None, 'it names no project folder that could go along'
    _, top, origin = where.stdout.splitlines()
    whole = text + '\n'.join(p.read_text(errors='replace') for p in reads(text, top) if p.suffix in SCRIPTS)
    if hit := LOCAL_TOOLS.search(whole):
        return None, f'it also asks {hit[1]} on this Mac; the simulator part in a command of its own goes to the other Mac'
    if hit := next((hit for hit in KEYS.findall(whole) if Path(top, os.path.expanduser(hit)).is_file()), None):
        return None, f'it reads {hit}, and keys stay on this Mac'
    for hit in ONLY_HERE.findall(over(whole, top, '', '~')):
        path = Path(hit.replace('${HOME}', '~').replace('$HOME', '~')).expanduser()
        if path.exists() and not (WALK.match(str(path)) and (path.is_dir() or path.suffix not in WORDS)):
            return None, f'it uses {hit}, which is only on this Mac; a copy in .context or /tmp goes along'
    if not noted(top) and any(one['on'] and (one['id'] in whole or ' booted' in whole) for one in devices(Path.home()).values()):
        return None, 'its device is already running here'
    machine, why = sim_place(boundaries.profiles()[boundaries.profile_of(origin, top)]['class'], top)
    remember(top, machine, why, **({'chat': chat} if chat else {}))
    if not machine:
        return None, why
    try:
        inside = str(Path(cwd).resolve().relative_to(Path(top).resolve()))
    except ValueError:
        inside = '.'
    return shlex.join(['python3', str(BIN / 'run_there.py'), '--sim', '--on', machine, '--dir', top, '--in', inside, '--', text]), ''


def over(text, top, folder, home, there=None):
    """TEXT with this folder's path, this home's path and the ids of this Mac's simulators as they are on the other machine."""
    mine = str(Path.home())
    for here in dict.fromkeys((top, top.replace(mine, '~', 1), top.replace(mine, '$HOME', 1))):
        text = re.sub(re.escape(here) + r'(?![\w.-])', lambda _: folder, text)
    for name, one in devices(mine).items() if there else ():
        text = text.replace(one['id'], there.get(name, one['id']))
    if there and re.search(r'(?:claim|release)-sim|--simulator', text):
        text = re.sub(r'''--owner[ =](?:"[^"]*"|'[^']*'|[^\s;&|)]+)''', '--owner ' + holder(), text)
    return re.sub(re.escape(mine) + r'(?![\w.-])', lambda _: home, text)


def pack(paths, top, home, change):
    """The files as a tar (those of this folder by their place in it), text files with their paths changed, and all their words."""
    out, words = io.BytesIO(), ''
    with tarfile.open(fileobj=out, mode='w') as tar:
        for path in sorted(paths):
            data = path.read_bytes()
            if len(data) < 1_000_000 and b'\0' not in data:
                words += data.decode(errors='replace')
                data = change(data.decode(errors='surrogateescape')).encode(errors='surrogateescape')
            info = tarfile.TarInfo(str(path.relative_to(top)) if path.is_relative_to(top) else str(path).replace(str(Path.home()), home, 1) if WALK.match(str(path)) else str(path.resolve()))
            info.size, info.mode, info.mtime = len(data), path.stat().st_mode & 0o777, int(path.stat().st_mtime)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue(), words


def answering(text):
    """The ports of this machine's own servers that TEXT names."""
    found = []
    for port in sorted({int(p) for p in re.findall(r'(?:localhost|127\.0\.0\.1):(\d{4,5})\b', text)}):
        with socket.socket() as look:
            look.settimeout(.3)
            if port < 65536 and look.connect_ex(('127.0.0.1', port)) == 0:
                found.append(port)
    return found


PUT = r"""cd "$1" && tar -xPf -; mark=$2; shift 2; for d in "$@"; do mkdir -p "$d"; done; touch "$mark"; sleep 1"""
LOOK_THERE = r"""echo; xcrun simctl list devices -j 2>/dev/null | tr -d '\n' || true"""
# The claim every simulator step of a machine takes (bin/local-capacity.py): who has it already goes on, a taken one answers 75 or waits MINUTES in the line.
CLAIM = r"""python3 ~/.agents/bin/local-capacity.py claim-sim --udid "$1" --owner "$2" --wait-min "$3" 2>&1 | tail -1 | cut -c1-300; exit ${PIPESTATUS[0]}"""
# A device that is off is given back at once, a running one after 30 minutes without a step: a forgotten one would stop everybody's simulator work there.
# Only while this chat still has its claim: on 1 Jan 2027 the device had gone to another chat's run before the 30 minutes were over.
REST = r"""m="$HOME/.agents/state/sim-step-$2"; gate() { python3 ~/.agents/bin/local-capacity.py "$@"; }; free() { gate release-sim --udid "$1" --owner "$2"; }
free "$1" "$2" > /dev/null 2>&1 && { rm -f "$m"; exit 0; }
echo $$ > "$m"; ( trap '' HUP; sleep "$3"; [ "$(cat "$m" 2>/dev/null)" = $$ ] || exit; rm -f "$m"; gate status | grep -qxF "simulator claim: $1 owner=$2" || exit
  xcrun simctl shutdown "$1"; free "$1" "$2" ) < /dev/null > /dev/null 2>&1 &"""
RESTS_S = 1800
# New files since the mark, by their place in the folder or under /; what was built stays there.
BACK = r"""cd "$1"; mark=$2; most=$3; shift 3; no=(); while [ "$1" != -- ]; do no+=(-name "$1" -prune -o); shift; done; shift
for d in .context "$@"; do [ -d "$d" ] && find "$d" "${no[@]}" -type f -newer "$mark" -size -"$most"c -print0; done | COPYFILE_DISABLE=1 tar --null -cPf - -T -; rm -f "$mark" """


def unpack(data, top, home):
    """Writes what came back to its place here: /tmp paths as they are, .context into this folder. Returns the paths."""
    came = []
    if not data:
        return came
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for item in tar:
            name = item.name
            if name.startswith(home + '/' + WALKS):
                name = str(Path.home()) + name[len(home):]
            if not item.isfile() or '..' in Path(name).parts or not (name.startswith('.context/') or TMP.match(name) or WALK.match(name)):
                continue
            path = Path(name) if name.startswith('/') else Path(top, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(tar.extractfile(item).read())
            came.append(str(path))
    return came


def one_connection(argv):
    """ssh's own way to share a connection, which ends by itself 5 minutes after the last step: 0.5 s a call instead of 2.4 s."""
    if not argv[0].endswith('ssh'):
        return []
    sim_note('x').parent.mkdir(parents=True, exist_ok=True)
    return ['-o', 'ControlMaster=auto', '-o', f"ControlPath={sim_note('x').parent}/.%C", '-o', 'ControlPersist=300']


def taken_ports(machine, ports):
    """Lets MACHINE reach these ports of ours as its own while the connection lasts; returns the ones another program has there."""
    argv = machine_allocator.ssh_argv(machine)
    return [port for port in ports if one_connection(argv) and subprocess.run(
        [argv[0], '-O', 'forward', '-R', f'127.0.0.1:{port}:127.0.0.1:{port}', *one_connection(argv), *argv[1:]], capture_output=True).returncode]


def shell(machine, script, *args, shared=False, **kw):
    """SCRIPT in bash with ARGS, here (machine None) or on a machine of the register."""
    if machine is None:
        return subprocess.run(['bash', '-c', script, 'run-there', *args], **kw)
    line = PATHS + ' '.join(map(shlex.quote, ['bash', '-c', script, 'run-there', *args]))
    argv = machine_allocator.ssh_argv(machine)
    if shared:
        argv[1:1] = one_connection(argv)
    return subprocess.run(argv + [line], **kw)


def refuse(words):
    print('run-there: ' + words, file=sys.stderr)
    return NOT_STARTED


def slug(url):
    """owner/repo of a remote, however it is written."""
    return '/'.join(re.split(r'[:/]', re.sub(r'\.git/?$', '', url.strip()))[-2:]).lower()


def me():
    """The caller's own session, so its jobs take turns there as they do here; a person's terminal has none."""
    return next(filter(None, (os.environ.get(k) for k in ('CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID'))), 'run-there')


def holder():
    return me() + '-sim'


def level(folder):
    """What the caller's work counts here; the other machine does not know its row."""
    return machine_allocator.step_priority(None, machine_allocator.read_hold(), folder, os.environ.get('HC_TERMINAL_ID'), os.environ)[0]


def pick(boundary):
    """The machine with room, by the allocator's own judgement; None when it names none but this one."""
    said = subprocess.run([sys.executable, str(BIN / 'machine_allocator.py'), 'place', '--boundary', boundary, '--json', '--dry-run'], capture_output=True, text=True)
    try:
        return next((p['name'] for p in json.loads(said.stdout)['placements'] if not p.get('local')), None)
    except (ValueError, KeyError):
        return None


def packed(machine, source, folder, repo, origin, name, **kw):
    """(commit, bundle) with the folder's state, as little as MACHINE lacks, or the words why not."""
    known = shell(machine, KNOWN, repo, capture_output=True, text=True, **kw)
    theirs, *commits = known.stdout.split() or ['']
    if known.returncode or slug(theirs) != slug(origin):
        return f"{machine} has no clone of {slug(origin)} at ~/{repo}: {known.stderr.strip()[-200:]}"
    made = shell(source, SNAPSHOT, folder, name, *commits, capture_output=True)
    commit, _, bundle = made.stdout.partition(b'\n')
    if made.returncode or not bundle:
        return f"the folder's state could not be packed: {made.stderr.decode(errors='replace').strip()[-300:]}"
    return commit.decode(), bundle


def sim_run(args, repo, top, boundary, words, name):
    """The step on the other Mac, or here with the reason. A command that only drives the device needs no fresh state of the folder."""
    machine, why = (args.on, '') if args.on else sim_place(boundary, top)
    origin = subprocess.run(['git', '-C', top, 'remote', 'get-url', 'origin'], capture_output=True, text=True).stdout.strip()
    heavy, last = HEAVY.search(words), noted(top)
    folder, there = (last.get('folder'), last.get('devices')) if last.get('machine') == machine else (None, None)
    if machine and (heavy or not folder or there is None):
        sweep()
        made = packed(machine, None, top, repo, origin, name, shared=True)
        ready = None if isinstance(made, str) else shell(machine, SETUP + '; ' + LOOK_THERE, repo, name, made[0], input=made[1], stdout=subprocess.PIPE, shared=True)
        if ready is None or ready.returncode:
            machine, why = None, made if ready is None else f'{machine}: the folder could not be set up (exit {ready.returncode})'
        else:
            folder, *listed = [line.strip() for line in ready.stdout.decode().splitlines() if line.startswith(('/', '{'))][-2:]
            there = {one['name']: one['udid'] for group in json.loads(listed[0])['devices'].values() for one in group} if listed else {}
            print(f'run-there: {name} on {machine}, {len(made[1]) // 1024} KiB sent, {folder}', file=sys.stderr, flush=True)
    if machine:
        home = folder.split('/.herdr/')[0]
        change = lambda text: over(text, top, folder, home, there)  # noqa: E731
        paths = reads(words, top)
        if 'xcodebuild' in words or any(b'xcodebuild' in p.read_bytes() for p in paths if p.suffix in SCRIPTS):
            paths |= {*Path(top).glob('Local.xcconfig'), *Path(top).glob('*/Local.xcconfig')}  # where an app finds the local server; Git ignores it
        sent, texts = pack(paths, top, home, change)
        ports = sorted({*(last.get('ports') or []), *answering(words + texts)})
        text, device = change(words + texts), None
        if re.search(r'simctl|\b(?:axe|idb)\b|claim-sim|xcodebuild[^\n]*\btest', text):
            device = next((udid for udid in there.values() if udid in text), there.get('agent'))
        if device:
            took = shell(machine, CLAIM, device, holder(), '30' if last.get('claimed') else '0', stdout=subprocess.PIPE, text=True, shared=True)
            if took.returncode:
                if last.get('claimed'):
                    return refuse(f'{machine}: {took.stdout.strip()}')
                machine, why = None, f'{machine}: {took.stdout.strip()}'
        if machine and (taken := taken_ports(machine, ports)):
            print(f'run-there: port {taken} is used by another program on {machine}, so the app there does not reach the server on this Mac', file=sys.stderr, flush=True)
    if not machine:
        remember(top, None, why or 'no other Mac has room')
        print(f'run-there: runs on this Mac: {why}', file=sys.stderr, flush=True)
        return subprocess.run(['bash', '-c', words], cwd=Path(top, args.sub)).returncode
    remember(top, machine, folder=folder, devices=there, repo=repo, name=name, claimed=bool(device or last.get('claimed')), ports=ports)
    dirs = sorted({str(p if p.is_dir() or not p.suffix else p.parent) for p in named(words + '\n' + texts, top)[0] if not p.is_relative_to(top)})
    dirs = sorted({d.replace(str(Path.home()), home, 1) if WALK.match(d + '/x') else str(Path(d).resolve()) for d in dirs})
    mark = f'/tmp/{name}-{os.getpid()}'
    shell(machine, PUT, folder, mark, *dirs, input=sent, shared=True)
    line = ('env', 'CLAUDE_CODE_SESSION_ID=' + me(), 'bash', '-c', f'cd {shlex.quote(args.sub)} && eval "$1"', 'run-there')
    if heavy and not re.search(r'local-capacity|native-slot', words):
        line = (*GATE, '--owner', me(), '--priority', level(top), '--wait-min', '60', '--', 'bash', '-c', WORK, 'run-there', repo, args.sub)
    end, mine = os.pipe()  # never written to: it closes with this process
    try:
        code = shell(machine, JOB, folder, *line, change(words), stdin=end, shared=True).returncode
        came = unpack(shell(machine, BACK, folder, mark, str(MOST), *LEFT_THERE, '--', *dirs, stdout=subprocess.PIPE, shared=True).stdout, top, home)
    finally:
        os.close(mine), os.close(end)
        if device:
            shell(machine, REST, device, holder(), str(RESTS_S), shared=True, capture_output=True)
    if came:
        print(f'run-there: {len(came)} new files came back: ' + ', '.join(came[:6]) + (' ...' if len(came) > 6 else ''), file=sys.stderr)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--on')
    parser.add_argument('--from', dest='source')
    parser.add_argument('--dir', default='.')
    parser.add_argument('--in', dest='sub', default='.')
    parser.add_argument('--name', default='')
    parser.add_argument('--keep', action='store_true')
    parser.add_argument('--done', action='store_true')
    parser.add_argument('--sim', action='store_true')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command and not args.done:
        parser.error('no command after --')
    where = shell(args.source, WHERE, args.dir, capture_output=True, text=True)
    if where.returncode or len(where.stdout.splitlines()) != 3:
        return refuse(f"no Git folder with a remote at {args.dir}: {where.stderr.strip()[-200:]}")
    repo, top, origin = where.stdout.splitlines()
    name = re.sub(r'[^a-z0-9-]+', '-', (args.name or Path(top).name).lower()).strip('-')
    boundary = boundaries.profiles()[boundaries.profile_of(origin, top)]['class']
    words = command[0] if len(command) == 1 else shlex.join(command)
    if args.sim:
        return sim_run(args, repo, top, boundary, words, name + '-sim')
    machine = args.on or pick(boundary)
    if not machine:
        return refuse('no other machine has room now; `machine_allocator.py place` says why')
    if args.done:
        return shell(machine, DONE, repo, name).returncode
    made = packed(machine, args.source, args.dir, repo, origin, name)
    if isinstance(made, str):
        return refuse(made)
    commit, bundle = made
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a stopped run takes its folder away too
    end, mine = os.pipe()  # never written to: it closes with this process
    try:
        ready = shell(machine, SETUP, repo, name, commit, input=bundle, stdout=subprocess.PIPE)
        if ready.returncode:
            return refuse(f'{machine}: the folder could not be set up (exit {ready.returncode})')
        folder = ready.stdout.decode().split('\n')[-2].strip()
        print(f'run-there: {name} on {machine}, {len(bundle) // 1024} KiB sent, {folder}', file=sys.stderr, flush=True)
        return shell(machine, JOB, folder, *GATE, '--owner', me(), '--priority', level(top), '--wait-min', '60', '--', 'bash', '-c', WORK, 'run-there',
                     repo, args.sub, words, stdin=end).returncode
    finally:
        os.close(mine), os.close(end)
        if not args.keep:
            shell(machine, DONE, repo, name)


if __name__ == '__main__':
    sys.exit(main())
