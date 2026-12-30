#!/usr/bin/env python3
"""agent_sends.py: tells an agent's message that lost its sender label apart from Simon's own typing.

WHY (22 Dec 2026): a worker's "#2706 accepted. Order is #2661, #2706, #2703 ..." became a merge order from Simon. hc puts
`<hc from=...>` on a send only when the sending program has reported itself to hc; that worker never had. Claude Code
stores such a message as origin human, typed, exactly like his own, so the text alone cannot say who wrote it. On 9 Dec
2026 an agent's own scheduled wake-up made three merge orders the same way.

WHAT:
  1. The label travels with the message. bin/worker_liveness.py puts "[from <name>]" in front of an `hc send` text from
     a session hc does not recognise, and refuses only a command it can't label for certain; our own scripts add it.
  2. Every send is noted on the machine it leaves (a SHA-256 of the text, its time and recipient, never the text), kept
     KEEP_S. A note matches only a prompt that arrives there within WINDOW_S, so his own later words are his.
  3. not_his() runs before a prompt may order anything. It is an agent's when the text matches a note here or on another
     machine, matches a wake-up this session scheduled, or names a PR together with a result (PASS, FAIL, a sha, READY).
     That last rule holds even when no machine answered the lookup.

THE LIMIT: this is not proof that Simon typed something, and nothing on the Mac is. It stops lost labels and mistakes. It
does not stop an agent that fakes his words on purpose, and a send that skips the hook leaves no note.

A prompt it refuses orders no merge, but a hold in it still holds. The words are shown to the agent at once.

CLI: seen <epoch> <terminal|-> <sha256> [...]   exit 0 when one left this machine for that terminal in the WINDOW_S before
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))

KEEP_S = 14 * 86400   # a transcript is read again for days; the notes must outlast that
WINDOW_S = 900        # a send waits for a draft or a running turn, then arrives
CLOCK_S = 90          # two machines' clocks
LONG = 40             # characters; nobody types the same 40 twice
LOOKUP_S = 6          # measured 0.5 to 2.0 s with that server at load 18; the prompt never waits for it
WAKEUP_TAIL = 32 << 20
WAKEUPS = ('ScheduleWakeup', 'CronCreate')

PR = re.compile(r'#\d{3,}|/pull/\d+')
RESULT = re.compile(r'\b(?:PASS(?:ED|ES)?|FAIL(?:ED|S|URES?)?|READY|BLOCKED|accepted)\b'
                    r'|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b')


def store() -> Path:
    return Path(os.environ.get('AGENT_SENDS_STORE') or Path.home() / '.local/state/agents/agent-sends.jsonl')


PASTE_TAG = re.compile(r'</?pasted_content\b[^>]*>')


def _digest(text: str) -> str:
    """Spacing aside. A long send arrives inside <pasted_content> tags its sender never wrote."""
    return hashlib.sha256(' '.join(PASTE_TAG.sub(' ', str(text or '')).split()).encode()).hexdigest()


def digests(text: str) -> list:
    """The text as sent, and as a reader sees it once tags and pasted parts are removed."""
    from typed_messages import own_text
    return list(dict.fromkeys(_digest(t) for t in (text, own_text(text)) if str(t or '').strip()))


def note(sends, now=None) -> None:
    """Remember these sends, [(recipient or "", text)]. A failure here never stops a send."""
    now = now or time.time()
    path = store()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'r+', encoding='utf-8') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            rows = [r for r in _rows(stream.read()) if now - r[0] < KEEP_S]
            rows += [[int(now), d, _id(to)] for to, text in sends for d in digests(text)]
            stream.seek(0)
            stream.truncate()
            stream.write(''.join(json.dumps(r) + '\n' for r in rows))
    except OSError:
        pass


def _id(address) -> str:
    """The terminal without its machine: a sender writes box/t1 for what is t1 there. A shell variable names nobody."""
    tail = str(address or '').rsplit('/', 1)[-1]
    return tail if re.fullmatch(r't[0-9a-z]+', tail) else ''


def _rows(text: str) -> list:
    out = []
    for line in text.splitlines():
        try:
            at, digest, to = json.loads(line)
            out.append([float(at), str(digest), str(to)])
        except (ValueError, TypeError):
            continue
    return out


_NOTES: dict = {}


def _notes() -> dict:
    """digest -> [(sent at, recipient)], read once per change of the file."""
    try:
        st = os.stat(store())
        key = (str(store()), st.st_ino, st.st_size, st.st_mtime_ns)
        if key not in _NOTES:
            index: dict = {}
            for at, digest, to in _rows(store().read_text(encoding='utf-8')):
                index.setdefault(digest, []).append((at, to))
            _NOTES.clear()
            _NOTES[key] = index
        return _NOTES[key]
    except OSError:
        return {}


def sent_since(to, at) -> bool:
    """This machine sent that terminal something after `at`."""
    whom = _id(to)
    return bool(whom) and any(sent > at and who == whom for sends in _notes().values() for sent, who in sends)


def seen(wanted, at=None, to='') -> bool:
    """One of these texts left this machine for this session in the WINDOW_S before `at` (now when None). The window
    matters: an agent passes on "merge #2714", and Simon typing the same words an hour later is still Simon."""
    at, notes = at or time.time(), _notes()
    return any(-CLOCK_S <= at - sent <= WINDOW_S and (not to or not whom or whom == _id(to))
               for d in wanted for sent, whom in notes.get(d, []))


def noted(text: str, at=None, to='') -> bool:
    """seen() on this machine only. With no time to go by, only a text too long to be typed twice counts."""
    if at is None:
        return len(str(text or '')) >= LONG and _digest(text) in _notes()
    return seen([_digest(text)], at, to)


def _remotes() -> list:
    """The other machines agents run on. One Simon ruled out is never contacted."""
    try:
        import machine_allocator as alloc
        registry = alloc.read_registry()
        out = alloc.left_alone(registry)
        return [m['herdr'] for m in registry.get('machines', []) if m.get('herdr') and not m.get('local')
                and m['herdr'] not in out and m.get('name') not in out]
    except Exception:  # noqa: BLE001 - no registry here: the result rule still applies
        return []


def _asked(machine: str, wanted: list, at: float, to: str):
    """True or False as that machine answers, None when it does not answer."""
    try:
        import machine_allocator as alloc
        said = alloc.run_hc(['hc', 'exec', '--on', machine, '--timeout', '5', 'bash', '-c',
                             'python3 ~/.agents/bin/agent_sends.py seen %d %s %s' % (at, _id(to) or '-', ' '.join(wanted))],
                            capture_output=True, text=True, timeout=LOOKUP_S).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return {'seen': True, 'not seen': False}.get(said)


def seen_anywhere(text: str, at=None, to='', failed=None) -> bool:
    """`failed` collects each machine that did not answer, when no other one knew the text."""
    wanted, at = digests(text), at or time.time()
    if not wanted:
        return False
    if seen(wanted, at, to):
        return True
    remotes = _remotes()
    if not remotes:
        return False
    with ThreadPoolExecutor(len(remotes)) as pool:
        said = dict(zip(remotes, pool.map(lambda m: _asked(m, wanted, at, to), remotes)))
    if True in said.values():
        return True
    if failed is not None:
        failed.extend(m for m, answer in said.items() if answer is None)
    return False


HEREDOC = re.compile(r"(?:cat\s*>\s*(?P<path>[^\s<]+)\s*)?<<-?\s*(?P<quoted>['\"\\]?)(?P<end>\w+)['\"]?[^\n]*\n(?P<body>.*?)\n[ \t]*(?P=end)\b", re.S)
# "$(cat <<'EOF' ... EOF)": the words stand in the command itself.
INLINE = re.compile(r"\$\(\s*cat\s*<<-?\s*(?P<quoted>['\"\\]?)(?P<end>\w+)['\"]?[ \t]*\n(?P<body>.*?)\n?[ \t]*(?<![^\s])(?P=end)\s*\)", re.S)
CAT = re.compile(r'\$\(\s*(?:cat\s|<)\s*["\']?([^"\'()|;&]+?)["\']?\s*\)')
VARIABLE = re.compile(r'\$\{?([A-Za-z_]\w*)\}?')


# While a command is read, a character the shell prints as it stands is swapped, so what is left of `$` and backticks is work
# the shell still has to do. STALE marks a file this command may still change: what it holds now may not be what will be sent.
PLAIN = str.maketrans({'$': '\ue000', '`': '\ue001'})
BACK = str.maketrans({'\ue000': '$', '\ue001': '`', '\ue003': ''})
TOKEN = re.compile('\ue002(\\d+)\ue002')
STALE = '\ue003'
COMPUTED = re.compile(r"`|\$(?:[\w{(@#?!$*'\"-]|\Z)|" + STALE)


def _quoted_plain(command: str) -> str:
    """The command with every `$` and backtick swapped that single quotes or a backslash keep from the shell."""
    out, quote, i = [], '', 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = '' if c == "'" else quote
            out.append(c.translate(PLAIN))
        elif c == '\\' and i + 1 < len(command):
            i += 1
            if command[i] != '\n':  # the shell joins the two lines
                out.append(command[i].translate(PLAIN) if command[i] in '$`' else c + command[i])
        elif c == '#' and not quote and (i == 0 or command[i - 1] in ' \t\n;&|()'):  # a comment: its apostrophe opens nothing
            i = command.find('\n', i)
            if i < 0:
                break
            continue
        elif c == '\n' and not quote:  # a line's end ends its command
            out.append(' ;\n')
        else:
            if c in ('"', "'") and quote in ('', c):
                quote = '' if quote else c
            out.append(c)
        i += 1
    return ''.join(out)


ASSIGNED = re.compile(r'([A-Za-z_]\w*)(\+?)=(.*)\Z', re.S)
RUNS = re.compile(r'`|\$\(')  # after every readable file is put in: a program the shell still starts


def shell_read(command: str, mask=str) -> tuple:
    """(the command as the shell takes it, its words and separators): comments gone, a line's end a ';'. The one reader of a
    command's words. `mask` may edit the text before it is split. ValueError when it cannot be split."""
    import shlex
    plain = mask(_quoted_plain(command))
    lex = shlex.shlex(plain, posix=True, punctuation_chars=';&|()<>')
    lex.whitespace_split, lex.commenters = True, ''  # _quoted_plain took the comments out; a `#` left over is part of a word
    return plain, list(lex)


def _steps(words: list) -> list:
    """The words of each simple command, in order; a bracket is a step of its own: what a subshell does stays in it."""
    steps = [[]]
    for word in words:
        if word and not word.strip(';&|()<>'):
            steps += [['('], []] if set(word) & set('()') else [[]]
        else:
            steps[-1].append(word)
    return [step for step in steps if step]


def sends_read(command: str, cwd: str = '') -> tuple:
    """([(recipient, text, computed)] of each `hc send` in a shell command, [other texts it could send]). Reads a plain
    variable, a heredoc and "$(cat <file>)"; anything a shell would still compute stays as written and makes `computed` true.
    So does a file when anything but `cd`, an assignment or the heredoc read here runs before it: `make report; hc send t1
    "$(cat report.md)"` sends words that nobody can read yet."""
    from outcome_verification import hc_sends
    files, bodies, inline, source, values = {}, [], [], [], {}

    def literal(match):
        text = TOKEN.sub(lambda m: source[int(m[1])], match['body'])
        return text.translate(PLAIN) if match['quoted'] else re.sub(r'\\([$`])', lambda m: m[1].translate(PLAIN), text)

    def inside(match):
        inline.append(literal(match))
        source.append(match[0])
        return '\ue002%d\ue002' % (len(inline) - 1)

    def keep(match):
        bodies.append(literal(match))
        if match['path']:
            files[match['path'].strip('"\'')] = bodies[-1]
        return ' '
    taken = HEREDOC.sub(keep, INLINE.sub(inside, command))
    try:
        plain, words = shell_read(taken)
    except ValueError:
        plain, words = _quoted_plain(taken), []

    def fill(text, folder, still):
        """The words with every variable and file put in, read from `folder`. Not `still`: a file may change before the send."""
        text = TOKEN.sub(lambda m: inline[int(m[1])], text)
        text = VARIABLE.sub(lambda m: values.get(m[1], m[0]), text)

        def read(match):
            name = match[1].strip()
            try:
                found = files.get(name) or (folder / os.path.expanduser(os.path.expandvars(name))).read_text(encoding='utf-8').translate(PLAIN)
            except (OSError, ValueError):
                return match[0]
            return found + ('' if still else STALE)
        return CAT.sub(read, text)
    folder, still, places = Path(cwd or '.'), True, []  # places: the folder and whether nothing else ran, at each send
    for step in _steps(words):
        if ('hc', 'send') in zip(step, step[1:]):
            places.append((folder, still))
        given = step[1:] if step[0] == 'export' else step
        plain_step = True
        for word in given:
            found = ASSIGNED.match(word)
            if not found:
                plain_step = False
                continue
            value = fill(found[3], folder, still)
            plain_step = plain_step and not RUNS.search(value)
            if found[2] or COMPUTED.search(value):
                values.pop(found[1], None)
            else:
                values[found[1]] = value
        if step[0] == 'cd' and len(step) <= 2:
            to = fill(step[1] if step[1:] else '~', folder, still)
            plain_step = not RUNS.search(to)
            folder = folder / os.path.expanduser(to)  # a name the shell still computes is no folder, so nothing is read there
        still = still and plain_step
    files = {VARIABLE.sub(lambda m: values.get(m[1], m[0]), path): body for path, body in files.items()}
    sent = [(fill(to, *place), fill(text, *place)) for (to, text), place in zip(hc_sends(plain), places + [(folder, False)] * len(words))]
    return ([(to.translate(BACK), text.translate(BACK), bool(COMPUTED.search(text))) for to, text in sent],
            [text.translate(BACK) for text in inline + bodies + [v for v in values.values() if len(v) >= LONG]])


def sends_in(command: str, cwd: str = '') -> tuple:
    """sends_read() without the third part: ([(recipient, text)], [other texts])."""
    sent, others = sends_read(command, cwd)
    return [(to, text) for to, text, _ in sent], others


def own_wakeup(text: str, transcript: str) -> bool:
    """The text is a prompt this session scheduled for itself."""
    want = _digest(text)
    try:
        with open(transcript, 'rb') as stream:
            stream.seek(max(0, os.path.getsize(transcript) - WAKEUP_TAIL))
            for raw in stream:
                if not any(name.encode() in raw for name in WAKEUPS) or b'"tool_use"' not in raw:
                    continue
                try:
                    blocks = (json.loads(raw).get('message') or {}).get('content')
                except (ValueError, AttributeError):
                    continue
                for block in blocks if isinstance(blocks, list) else []:
                    if (isinstance(block, dict) and block.get('name') in WAKEUPS
                            and want in digests(str((block.get('input') or {}).get('prompt') or ''))):
                        return True
    except (OSError, TypeError):
        pass
    return False


def names_a_result(text: str) -> bool:
    links = re.sub(r'https?://\S+', lambda m: '/pull/1' if '/pull/' in m.group() else ' ', str(text or ''))
    return bool(PR.search(links) and RESULT.search(links))


def not_his(text: str, transcript: str = '', at=None, to='', anywhere=seen_anywhere, failed=None) -> str:
    """Why this unlabelled prompt may not order anything, or "" when nothing says an agent wrote it."""
    if names_a_result(text):
        return 'it names a PR with a result, as a worker report does'
    if transcript and own_wakeup(text, transcript):
        return 'it is a wake-up an agent scheduled'
    if anywhere(text, at or time.time(), to, failed):
        return 'an agent sent these words'
    return ''


def main(argv: list) -> int:
    if argv[:1] != ['seen'] or len(argv) < 4 or not argv[1].isdigit() or not all(re.fullmatch(r'[0-9a-f]{64}', a) for a in argv[3:]):
        print('usage: agent_sends.py seen <epoch> <terminal|-> <sha256> [...]', file=sys.stderr)
        return 2
    hit = seen(argv[3:], float(argv[1]), '' if argv[2] == '-' else argv[2])
    print('seen' if hit else 'not seen')
    return 0 if hit else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
