#!/usr/bin/env python3
# mainstream: {"capability":"ship-off-default-lint","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/re.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""Find text that ships a new feature switched off without Simon asking for it.

references/git-pr-deploy.md § Ship live by default: a new feature or offer goes live on merge. A switch
left at 0%, a dark launch or "turn it on later" is allowed only when Simon asked for it (his quoted words,
or a `Keep-off:` line naming him). One detector, three callers: bin/worker_launch.py refuses such a brief,
bin/pr-landing-gate.py fails such a Deploy TLDR, and bin/obligations.py's Stop check refuses a reply to
Simon that offers a switched-off merge as an option.

Usage: ship_on.py check <file>|-   (exit 1 and one line per finding)
"""
import re
import sys

# A quoted span is a mention ("we used to ship 'switched off'"), not an instruction.
QUOTED = re.compile(r'"[^"\n]{0,2000}"|“[^”\n]{0,2000}”|`[^`\n]{0,300}`|(?<![\w])\'[^\'\n]{0,300}\'(?![\w])')
# Each sentence or line is judged alone, so a negative opener cannot hide the next instruction.
CHUNK = re.compile(r'\n|(?<=[.!?;])\s+')
NEGATED = re.compile(r"\b(?:no|not|never|don'?t|doesn'?t|isn'?t|stop|instead of|rather than|without|refuse[sd]?|"
                     r"fails?|bans?|banned)\b", re.I)
# Switching off to stop harm is the rollback path, and switching a loser off is a lock-in; neither is a default.
ROLLBACK = re.compile(r'\b(?:roll ?back|rollback|revert\w*|mitigat\w*|kill[- ]switch|hard break|SRM|incident|outage|'
                      r'regression|5xx|fail(?:ed|ure|ing)?|lock[- ]?in\w*|delet\w*|remov\w*|retir\w*|loser|losing|'
                      r'went|was|were|stopped)\b', re.I)
# The same text turning the switch on to a live share at merge (code default 0, Deploy TLDR step sets 33%)
# excuses a 0% starting value; it never excuses "switched off" or "decide later".
TURN_ON = re.compile(r'\b(?:live|on|to|at)\s*(?:[1-9]\d?(?:\.\d+)?|100)\s*%|\b(?:50/50|\d+/\d+ split)\b', re.I)
ZERO_SHARE = re.compile(r'\b0\s*%?\s*$')
SIMON_ASKED = re.compile(r'\bkeep-off:|\bSimon\b[^.\n]{0,60}\b(?:said|says|asked|asks|wants|chose|picked|ordered|'
                         r'told|typed|wrote)\b|\bSimon\s*[:(]', re.I)
NOUN = r'(?:switch|flag|toggle|rollout|arm|feature|offer|variant|experiment)'
FEATURE = r'(?:' + NOUN[3:-1] + r'|it)'
DEFAULT_OFF = re.compile(
    r'\bship(?:s|ped|ping)?\b[^.\n]{0,40}?\b(?:switched|turned|flagged|toggled)[- ]off\b|'
    r'\bship(?:s|ped|ping)?\b[^.\n]{0,25}?\b(?:dark|disabled)\b|'
    r'\bdark[- ](?:launch|ship)\w*|'
    r'\b(?:merge|land)\w*\b[^.\n]{0,40}?\b(?:switched|turned|flagged)[- ]off\b|'
    r'\b' + FEATURE + r'\b[^.\n]{0,20}?\b(?:at|to|=|stays? at|starts? at|defaults? to)\s*0\s*%?(?![\d.,]|/[1-9])|'
    r'\b(?:keep|leave|default)\w*\b[^.\n]{0,12}?\b' + NOUN + r'\b[^.\n]{0,12}?\b(?:off|disabled|dark)\b|'
    r'\bmerg\w*\b[^.\n]{0,40}?\b(?:keep|leave)\w* (?:it|them|the \w+) (?:off|disabled|dark)\b|'
    r'\b' + NOUN + r'\b[^.\n]{0,12}?\bdefault(?:s|ed)?(?: to)? (?:off|disabled)\b|'
    r'\bturn(?:ed)?[- ](?:it |the \w+ )?on later\b|'
    r'\b(?:decide|choose|pick)\b[^.\n]{0,30}?\b(?:later|after (?:the )?merge)\b[^.\n]{0,30}?\b(?:turn|switch|enable|on)\b|'
    r'\b(?:turn|switch|enable)\w*\b[^.\n]{0,30}?\b(?:decide|choose)\w*\b[^.\n]{0,10}?\blater\b',
    re.I)


def problems(text):
    """Each phrase in text that defaults a new feature off with no Simon-asked reason, as written."""
    found, live_share = [], bool(TURN_ON.search(QUOTED.sub(' ', text or '')))
    for chunk in CHUNK.split(text or ''):
        if not chunk.strip() or SIMON_ASKED.search(chunk):
            continue
        plain = QUOTED.sub(' ', chunk)
        if NEGATED.search(plain) or ROLLBACK.search(plain):
            continue
        hit = DEFAULT_OFF.search(plain)
        if hit and not (live_share and ZERO_SHARE.search(hit.group(0))):
            found.append(hit.group(0).strip())
    return found


def message(found, where):
    return (f"{where} ships a new feature switched off ('{found[0]}'). Default every new feature or offer to "
            "live on merge (a kill switch defaults ON; an A/B split at the share Simon asked for); keep it off "
            "only with Simon's quoted words or a 'Keep-off: Simon ...' line (references/git-pr-deploy.md § Ship "
            "live by default)")


def main(argv):
    if len(argv) != 3 or argv[1] != 'check':
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    text = sys.stdin.read() if argv[2] == '-' else open(argv[2], encoding='utf-8', errors='replace').read()
    found = problems(text)
    for phrase in found:
        print(f'ship-off default: {phrase}')
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
