#!/usr/bin/env python3
"""Run one command on another machine of ours, on this folder's state as it stands: committed or not, nothing pushed.

  run_there.py [--on MACHINE] [--from MACHINE] [--dir FOLDER] [--in SUBFOLDER] [--name NAME] [--keep] -- <command>
  run_there.py --on MACHINE --name NAME --done      takes a kept folder away

--on: a name of the register; without it `machine_allocator.py place` picks one with room. --from: the folder is on that machine (needs --dir).
The state travels as one commit in a Git bundle, so ignored files (.env.local, node_modules) stay where they are. There it stands in
~/.herdr/worktrees/<repo>/run-there-<name>, next to the clone at the same path under the home folder; packages are copied from that clone when the
lock file is the same, else installed. A machine without that clone gets nothing, so a personal folder never reaches a work machine. The command waits
for its turn in that machine's own line (local-capacity.py, with the caller's session and priority), its installs too, and its exit code comes back; 75: nothing
was started. The folder leaves with the run unless --keep, which makes the next run of the same name quick.
"""
# mainstream: a remote build host gets the sources and runs the command, as Mutagen, Mirror and Buildkite agents do; `git bundle` is Git's own way
# to carry commits without a server, https://git-scm.com/docs/git-bundle
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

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
for h in "$@"; do git cat-file -e "$h^{commit}" 2>/dev/null && not+=("^$h"); done
echo "$c"; git bundle create -q - "$r" ${not[@]+"${not[@]}"}"""
WHERE = r"""cd "$1"; top=$(git rev-parse --show-toplevel); main=$(cd "$(git rev-parse --git-common-dir)/.." && pwd); echo "${main#"$HOME"/}"; echo "$top"; git remote get-url origin"""
KNOWN = r"""cd "$HOME/$1" 2>/dev/null && git remote get-url origin && git for-each-ref --format='%(objectname)' refs/remotes | sort -u | head -200"""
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
JOB = r"""cd "$1" || exit 75; shift; exec 3<&0; set -m; python3 ~/.agents/bin/local-capacity.py run "$@" < /dev/null & job=$!; set +m
( cat <&3 > /dev/null; kill -TERM -- -$job ) > /dev/null 2>&1 & look=$!; wait $job; code=$?; kill $look; exit $code"""


def shell(machine, script, *args, **kw):
    """SCRIPT in bash with ARGS, here (machine None) or on a machine of the register."""
    if machine is None:
        return subprocess.run(['bash', '-c', script, 'run-there', *args], **kw)
    line = PATHS + ' '.join(map(shlex.quote, ['bash', '-c', script, 'run-there', *args]))
    return subprocess.run(machine_allocator.ssh_argv(machine) + [line], **kw)


def refuse(words):
    print('run-there: ' + words, file=sys.stderr)
    return NOT_STARTED


def slug(url):
    """owner/repo of a remote, however it is written."""
    return '/'.join(re.split(r'[:/]', re.sub(r'\.git/?$', '', url.strip()))[-2:]).lower()


def me():
    """The caller's own session, so its jobs take turns there as they do here; a person's terminal has none."""
    return next(filter(None, (os.environ.get(k) for k in ('CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID'))), 'run-there')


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--on')
    parser.add_argument('--from', dest='source')
    parser.add_argument('--dir', default='.')
    parser.add_argument('--in', dest='sub', default='.')
    parser.add_argument('--name', default='')
    parser.add_argument('--keep', action='store_true')
    parser.add_argument('--done', action='store_true')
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
    machine = args.on or pick(boundaries.profiles()[boundaries.profile_of(origin, top)]['class'])
    if not machine:
        return refuse('no other machine has room now; `machine_allocator.py place` says why')
    if args.done:
        return shell(machine, DONE, repo, name).returncode
    known = shell(machine, KNOWN, repo, capture_output=True, text=True)
    theirs, *commits = known.stdout.split() or ['']
    if known.returncode or slug(theirs) != slug(origin):
        return refuse(f"{machine} has no clone of {slug(origin)} at ~/{repo}: {known.stderr.strip()[-200:]}")
    made = shell(args.source, SNAPSHOT, args.dir, name, *commits, capture_output=True)
    commit, _, bundle = made.stdout.partition(b'\n')
    if made.returncode or not bundle:
        return refuse(f"the folder's state could not be packed: {made.stderr.decode(errors='replace').strip()[-300:]}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a stopped run takes its folder away too
    end, mine = os.pipe()  # never written to: it closes with this process
    try:
        ready = shell(machine, SETUP, repo, name, commit.decode(), input=bundle, stdout=subprocess.PIPE)
        if ready.returncode:
            return refuse(f'{machine}: the folder could not be set up (exit {ready.returncode})')
        folder = ready.stdout.decode().split('\n')[-2].strip()
        print(f'run-there: {name} on {machine}, {len(bundle) // 1024} KiB sent, {folder}', file=sys.stderr, flush=True)
        words = command[0] if len(command) == 1 else shlex.join(command)
        return shell(machine, JOB, folder, '--owner', me(), '--priority', level(top), '--wait-min', '60', '--', 'bash', '-c', WORK, 'run-there',
                     repo, args.sub, words, stdin=end).returncode
    finally:
        os.close(mine), os.close(end)
        if not args.keep:
            shell(machine, DONE, repo, name)


if __name__ == '__main__':
    sys.exit(main())
