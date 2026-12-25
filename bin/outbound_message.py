#!/usr/bin/env python3
"""
The one owner of the shape check for a message to someone else (a teammate DM, a Slack reply, an
email, a PR comment, a draft Simon sends as himself).

rules/communication.md § Answer first: line 1 is the ask or the verdict, then one fact per bullet,
at most 5 lines; references/tldr-report-formats.md § Message for someone else holds the shape.
hooks/outbound-message-guard.py imports this for Slack and Gmail sends; every route the hook cannot
see (a codex-app Slack run, `gh pr comment`, `gh api .../replies`) runs the CLI on the draft first:

  python3 ~/.agents/bin/outbound_message.py check <file|->

prints `ok` and exits 0 when the draft fits; prints each problem and the Fix shape and exits 1.

WHAT IT MEASURES, after dropping a leading greeting line ("Hi there,"), a trailing sign-off ("Thanks,"
alone or followed by a name line), quoted reply lines ("> ...") and every fenced code block, fences
and contents: a fenced block is a paste-ready prompt for the reader's AI agent, so the caps measure
the human-read part only (references/tldr-report-formats.md § Message for someone else). No cap
applies to the block itself. An unclosed fence is not a block: its lines count. The human part holds
- at most MAX_LINES non-blank lines and MAX_WORDS words in all;
- at most MAX_LINE_WORDS words on any one line, its bullet marker excluded; a URL-only line is exempt;
- a message of BULLETS_FROM_LINES lines or more carries its facts on bullets or numbered steps;
- no emoji, exclamation mark or stock cheer (voice_problems): his voice is friendly and plain.
A Slack-style fence counts as a block too: "```Goal: ..." opening with content, "...```" closing at a
line's end, and a one-line "```text```".

asks_for_length(text) is the one rule for when Simon's OWN typed prompt asked for a message the cap
cannot hold: a content word (plan, prompt, script, write-up, full, detailed, all, every, paste-ready,
steps, checklist, spec, template, instructions, everything) plus a message word (send, DM, message,
tell, ask, reply, email, Slack, draft, post, him, her, them, the team). The hook feeds it only text the
harness recorded as typed by him (bin/typed_messages.py typed_messages); agent text never reaches
it. send_approval(text) is his short "send it" to a draft already shown.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

MAX_LINES = 5  # mirrors rules/communication.md § Answer first
MAX_WORDS = 100  # 5 lines of at most 20 words
MAX_LINE_WORDS = 25  # the rule says 20 per line; 5 words of slack before a deny
BULLETS_FROM_LINES = 3  # line 1 plus two or more facts: the facts go on bullets
RULE = "references/tldr-report-formats.md § Message for someone else"

SIGNOFF = re.compile(r"^(thanks|thank you|cheers|best|regards|kind regards|best regards|ta|thx)\b[\s\w]{0,12}[,.!]?$", re.I)
GREETING = re.compile(r"^(hi|hey|hello|dear|morning|good (morning|afternoon|evening))\b", re.I)
BULLET = re.compile(r"^([-*•‣◦]|\d{1,2}[.)])\s+")
FENCE = re.compile(r"^(`{3,}|~{3,})")  # CommonMark fence: 3+ backticks or tildes
LONG_ASK = re.compile(
    r"\b(?:plans?|prompts?|scripts?|write-?ups?|full|in full|detailed|details|everything|every"
    r"|all(?!\s+(?:ok|okay|good|done|set|fine|right|green|clear|passing|merged|clean)\b)"
    r"|paste(?:-?ready|able)?|steps?|step[- ]by[- ]step|checklist|spec|template|instructions|long(?:er)?)\b", re.I)
MESSAGE_ASK = re.compile(
    r"\b(?:send|dm|message|msg|tell|ask|reply|respond|email|e-mail|slack|draft|post|him|her"
    r"|(?:give|send|tell|ask|show) them|the team|channel)\b|(?<!\S)@\w", re.I)
# Pasted material in a typed prompt is not his ask, closing tag with or without attributes.
PASTED = re.compile(r"<(pasted_content|hc)\b[^>]*>[\s\S]*?(?:</\1\b[^>]*>|\Z)"
                    r"|^[ \t]*(`{3,}|~{3,})[\s\S]*?^[ \t]*\2[ \t]*$|^[ \t]*>.*$", re.I | re.M)
SEND_APPROVAL = re.compile(r"^\W*(?:(?:ok(?:ay)?|yes|yep|yeah|sure|go|great|perfect|looks good|lgtm)\W+)*"
                           r"(?:send|post|ship)(?:\s+(?:it|that|this|the draft|as is|now))*\W*$", re.I)
URL_ONLY = re.compile(r"^(<?https?://\S+>?|<https?://[^>]+>|\[[^\]]*\]\(\S+\))$")
BACK_REFERENCE = re.compile(r"\b(?:from earlier|above|my earlier message|my last message|as before)\b", re.I)


SHELL_START = re.compile(r"^(?:[!$]\s*|(?:sudo|ssh|scp|sftp|curl|wget|tailscale|python[0-9.]*|node|npm|pnpm|yarn|bun|brew|apt(?:-get)?|systemctl|launchctl|git|gh|hc|bash|zsh|sh|export|env|cd|chmod|chown|mkdir|rm|cp|mv|kill|printf)\b|(?:[A-Z_][A-Z0-9_]*=|[./~]\S*/))", re.I)


# references/tldr-report-formats.md § Human-facing messages: a repeated or referenced decision ask restates
# its options in the same message (the fix for "waiting on your 'a/b/c' and spend answer", 15 Dec 2026).
_Q = "['\"‘’“”]?"
_LETTERS = rf"{_Q}([a-h](?:\s*(?:/|,|\bor\b)\s*[a-h])+){_Q}"
_ANSWER = r"(?:answers?|picks?|choices?|repl(?:y|ies)|decisions?)"
LETTER_REF = re.compile(rf"\byour\s+{_LETTERS}(?!\s*(?:test|testing|split|arm)\b)|\b{_LETTERS}\s+{_ANSWER}\b", re.I)
OPTION_REF = re.compile(r"\boption\s+([a-h]|\d{1,2})\b", re.I)
GENERIC_REF = re.compile(rf"\byour\s+(?:\w+\s+)?{_ANSWER}\b|\bthe\s+(?:two|three|four|five|\d)\s+(?:open\s+)?"
                         rf"(?:decisions|questions|answers|options|picks)\b|\b{_ANSWER}\b[^.\n]{{0,40}}\b(?:above|earlier)\b", re.I)
WAITS = re.compile(r"\b(?:wait(?:s|ing)?|awaiting|needs?|pending|blocked|once you|when you|still)\b", re.I)
CODE_SPAN = re.compile(r"`[^`\n]*`")


def _defined(key: str, text: str) -> bool:
    """An option spelled out: `a) ...`, `(a) ...`, `- a: ...`, `2. ...` or `option 2: ...`."""
    k = re.escape(key)
    return bool(re.search(rf"^\s*(?:[-*•]\s*)?(?:\*\*)?\(?{k}[).:]\*{{0,2}}\s+\S|(?<![\w/])\({k}\)\s+\w|(?<![\w/(]){k}\)\s+\w"
                          rf"|\boption\s+{k}\s*[:)\-–—]", text, re.I | re.M))


def bare_option_problems(text: str) -> list[str]:
    """Lines that point at an ask's options or answer without the options spelled out in the same message."""
    raw = [ln for ln in human_lines(text or "") if not ln.startswith(">")]
    lines = [CODE_SPAN.sub(" ", ln) for ln in raw]
    body = "\n".join(lines)
    asked = "?" in body
    found = []
    for i, line in enumerate(lines, 1):
        keys = [k for m in LETTER_REF.finditer(line) for k in re.findall(r"[a-h]", (m.group(1) or m.group(2)).lower())]
        keys += [m.group(1).lower() for m in OPTION_REF.finditer(line)]
        missing = sorted({k for k in keys if not _defined(k, body)})
        generic = GENERIC_REF.search(line)
        if missing:
            found.append(f"line {i} names option(s) {'/'.join(missing)} without spelling them out; restate the question, "
                         "each option with its meaning, the recommendation and the reply words in this message")
        elif not keys and generic and WAITS.search(line) and not asked and not REPLY_WORD.search(raw[i - 1]):
            found.append(f"line {i} waits on an answer ({generic.group(0)}) without the question; restate "
                         "the question, its options, the recommendation and the reply words in this message")
    return found


# references/tldr-report-formats.md § PR inventory: an item waiting on Simon's choice carries a self-contained
# question in its own row AND in the end block (the fix for "2408 What countdown choice?", 17 Dec 2026).
WAITS_ON_CHOICE = re.compile(r"\b(?:needs? your (?:decision|choice|call|pick|answer)|waiting on (?:your|simon'?s?) "
                             r"(?:\w+\s+)?(?:choice|decision|call|pick|answer)|your (?:decision|choice|call) is pending|"
                             r"awaiting your (?:decision|choice|call|pick))\b", re.I)
# "a list of anything that needs your call" or "nothing needs your decision" waits on nobody (22 Dec 2026).
# The words must run straight into the wait: a comma or colon starts a new claim, and a line naming a PR or ticket is
# always a real item ("Nothing else is ready, but #12 needs your decision").
NOT_WAITING = re.compile(r"\b(?:anything|nothing|none|no one|if (?:one|any|it|something)|whatever|no longer)\b[^.,:;!?]{0,40}$", re.I)
NAMED_ITEM = re.compile(r"#\d+|\b[A-Z]{2,6}-\d+\b")
REPLY_WORD = re.compile(r"[‘'\"“`]([^‘’'\"“”`\n]{1,60})[’'\"”`]")
QUESTION_MIN_WORDS = 8
# "is there like a mock-up or something?" (Simon, 24 Dec 2026, on a choice about a look that named no picture).
LOOK_CHOICE = re.compile(r"\b(?:cards?|design\w*|looks?|layout|colou?rs?|buttons?|bars?|pictures?|screens?|text|wording|headlines?|titles?|"
                         r"sheets?|pop-?ups?|labels?|icons?|banners?|videos?)\b", re.I)
STANDING_REPLY = re.compile(r"(?:merge|close|hold|wait|later|not yet|changes?|keep|done|tested|yes|no)(?: (?:pr )?#?\d+)?", re.I)


def _question_problems(line: str) -> list[str]:
    """What a waiting-on-Simon line lacks: a question with one line of context, a recommendation, two reply words."""
    missing = []
    asks = re.findall(r"([^?·|•]*)\?", re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line))
    def words(ask):
        hit = WAITS_ON_CHOICE.search(ask)
        return len(re.findall(r"[A-Za-z0-9’']+", ask[hit.end():] if hit else ask))
    longest = max(map(words, asks), default=0)
    if not asks:
        missing.append("the question")
    elif longest < QUESTION_MIN_WORDS:
        missing.append(f"context (the question has under {QUESTION_MIN_WORDS} words; say what the choice is about)")
    if not re.search(r"\brecommend", line, re.I):
        missing.append("the recommended option")
    if len({w.strip().casefold() for w in REPLY_WORD.findall(line)}) < 2:
        missing.append("each option's exact reply words")
    elif asks:
        from pr_status import ask_details
        own = [w.strip() for w in REPLY_WORD.findall(line) if not STANDING_REPLY.fullmatch(w.strip())]
        unsaid = [w for w in own if w not in ask_details(line, '', own)[1]]
        if unsaid and len(own) > 1:
            missing.append("what each reply does (" + ", ".join(unsaid[:4]) + ")")
        if own and LOOK_CHOICE.search(line) and not re.search(r"\]\(|https?://|(?<!\w)[~/][\w.-]+/", line):
            missing.append("a link to the picture or preview he should look at")
    return missing


def decision_question_problems(text: str) -> list[str]:
    """A reply waiting on Simon's choice writes the full question once, in its end block; rows only name the item."""
    lines = human_lines(text or "")
    found, waiting = [], False
    end = next((i for i, ln in enumerate(lines) if re.match(r"^[#>*_\s]*(?:questions|your call)\b", ln, re.I)), None)
    for i, line in enumerate(lines, 1):
        bare = re.sub(r"^[\s>*_-]+", "", line)
        hit = WAITS_ON_CHOICE.search(line)
        if not hit or bare.lower().startswith("ready to merge"):
            continue
        if NOT_WAITING.search(line[:hit.start()]) and not NAMED_ITEM.search(line):
            continue
        waiting = True
        if end is not None and i - 1 > end:
            continue  # the end block's own steps are checked below
        missing = _question_problems(line) if end is None else []  # the end block holds the one full copy
        if missing:
            found.append(f"line {i} waits on Simon's choice without " + ", ".join(missing))
    if waiting:
        steps = [ln for ln in lines[end + 1:] if re.match(r"^\s*\d+[.)]\s", ln)] if end is not None else []
        if not steps:
            found.append("the reply waits on Simon's choice but has no Questions or Your call block ending it")
        elif not any(not _question_problems(step) for step in steps):
            found.append("no end-block step restates the choice with context, options, the recommendation and reply words (missing: " +
                         "; ".join(min(map(_question_problems, steps), key=len)) + ")")
        else:  # one complete question does not excuse a bare one beside it
            found += [f"step {i} lacks {gap}" for i, step in enumerate(steps, 1) for gap in _question_problems(step)
                      if gap.startswith(("what each reply does", "a link to the picture"))]
    return found


# references/tldr-report-formats.md § Human-facing messages: the one command block only he can run.
ONLY_HE = re.compile(r"^\W*Only you can run this:.*\b(?:refus\w+|den(?:y|ied)|block(?:s|ed)?|permission|log[ -]?in|sign[ -]?in|"
                     r"password|passkey|passcode|touch id|face id|one-time code|sudo|administrator|your (?:own )?(?:account|phone|"
                     r"device|approval|consent|yes))\b", re.I)
PASTE_WHERE = re.compile(r"^\W*Paste (?:it|this) in(?:to)?\s+\S", re.I)
SHOULD_SEE = re.compile(r"^\W*You should see:\s*\S", re.I)
HALF_COMMAND = re.compile(r"<[A-Za-z](?:[\w .-]*[\w.-])?>|\bYOUR[_-][A-Z]|(?<!\S)(?:\.\.\.|…)(?!\S)|\[(?:your|the) [^\]]+\]")


def ready_paste_block(text: str) -> set:
    """Line numbers of the ONE complete command block only he can run: the reason (a refusal, a login, or something
    of his) and the place stand before it, what he will see stands after it, and nothing in it is left to fill in. Empty when any part is missing."""
    lines, blocks, start, fence = text.splitlines(), [], 0, ""
    for i, raw in enumerate(lines, 1):
        line, mark = raw.strip(), FENCE.match(raw.strip())
        if fence:
            if _closes(line, fence):
                blocks.append((start, i))
                fence = ""
        elif mark:
            start, fence = i, mark.group(1)
    commands = [(a, b) for a, b in blocks if any(SHELL_START.search(l.strip()) for l in lines[a:b - 1])]
    if len(commands) != 1:
        return set()
    a, b = commands[0]
    before, inside, after = lines[:a - 1], lines[a:b - 1], lines[b:]
    whole = (any(ONLY_HE.search(l) for l in before) and any(PASTE_WHERE.search(l) for l in before)
             and any(SHOULD_SEE.search(l) for l in after) and not any(HALF_COMMAND.search(l) for l in inside))
    return set(range(a, b + 1)) if whole else set()


def action_needed_problems(text: str) -> list[str]:
    """A human action is complete here and asks for input. A shell command stands in it only as the one complete
    block that nobody but him can run (ready_paste_block)."""
    seen, active, found, fence, action_fence = False, False, [], "", False
    ready = ready_paste_block(text)
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith('>'):
            continue
        if fence:
            if _closes(line, fence):
                fence = ""
            elif action_fence and i not in ready and SHELL_START.search(line):
                found.append(f"Action needed line {i} hands over a shell command; run it yourself by every allowed route; if only he can run it, say so in one complete block (tldr-report-formats.md § Human-facing messages)")
            continue
        mark = FENCE.match(line)
        if mark:
            fence = mark.group(1)
            action_fence = active
            label = line[len(fence):].strip()
            if active and i not in ready and (re.match(r'^(?:sh|bash|zsh|shell|console|terminal)\b', label) or SHELL_START.search(label)):
                found.append(f"Action needed line {i} hands over a command block; run it yourself by every allowed route; if only he can run it, say so in one complete block (tldr-report-formats.md § Human-facing messages)")
            continue
        plain = line.lstrip('#* ').rstrip('*')
        if re.match(r'^(?:Action needed|Your part)\b', plain, re.I):
            seen = active = True
        elif seen and re.match(r'^(?:Your call|Questions)\b', plain, re.I):
            active = True
        elif active and (line.startswith('#') or re.match(r'^(?:Status|Done|Results|Evidence|Notes)\b', plain, re.I)):
            active = False
        step = seen and bool(re.match(r'^\d+[.)]\s', plain))
        if active or step:
            match = BACK_REFERENCE.search(line)
            if match:
                found.append(f"Action needed line {i} refers back ({match.group(0)}); repeat the exact terminal, link, reply words and facts here")
            if any(SHELL_START.search(code.strip()) for code in re.findall(r'`([^`]+)`', line)):
                found.append(f"Action needed line {i} hands over a shell command; run it yourself by every allowed route; if only he can run it, say so in one complete block (tldr-report-formats.md § Human-facing messages)")
    return found

def markdown_table_problems(text: str) -> list[str]:
    """Render-safe Markdown tables, outside literal fenced examples, with original line numbers."""
    found, fence, previous, was_row = [], '', '', False
    for i, line in enumerate(text.splitlines(), 1):
        mark = FENCE.match(line.strip())
        if fence:
            if _closes(line.strip(), fence):
                fence = ''
            previous, was_row = '', False
            continue
        row = bool(re.match(r'^\s*\|', line))
        if row:
            if re.match(r'^\s+\|', line):
                found.append(f'line {i}: table row is indented; start at column 0 outside the list')
        elif was_row and re.match(r'^\s+\S', line):
            found.append(f'line {i}: indented continuation is glued to the table; separate it at column 0')
        if mark:
            fence = mark.group(1)
        previous, was_row = line, row
    return found


def markdown_table_count(text: str) -> int:
    """Table-intent blocks (header + delimiter) outside fenced examples, plus explicit HTML tables."""
    lines = human_lines(text)
    total = len(re.findall(r'<table\b', '\n'.join(lines), re.I))
    for before, delimiter in zip(lines, lines[1:]):
        cells = delimiter.strip().strip('|').split('|')
        if '|' in before and '|' in delimiter and len(cells) >= 2 and all(
                re.fullmatch(r'\s*:?-+:?\s*', c) for c in cells):
            total += 1
    return total


def rendered_table_problems(text: str, body_html: str) -> list[str]:
    """PR-table verdict comes from GitHub's GFM HTML, never blank-line style."""
    from html.parser import HTMLParser
    class Tables(HTMLParser):
        count = 0
        def handle_starttag(self, tag, attrs):
            if tag.lower() == 'table':
                self.count += 1
    parser = Tables()
    parser.feed(body_html or '')
    expected = markdown_table_count(text)
    return ([f'Markdown tables: {expected} intended tables, GitHub rendered {parser.count}; inspect the missing table']
            if parser.count < expected else [])


FIX = ("Fix: line 1 is the ask or the verdict; then one fact per bullet (\"- \"), each at most 20 "
       "words, a figure in its own bullet rather than in parentheses; at most 5 lines in all. e.g.\n"
       "  Suggest variant B for every new visitor; it earns more per visitor.\n"
       "  - 7-day revenue per visitor: B $2.20, A $1.30, after refunds\n"
       "  - Gap $0.90, 95% range $0.10 to $1.80\n"
       "  - At 14 days the gap is $0.50, not yet clear of zero\n"
       "Cut it; do not split it into several messages.")


def _closes(line: str, fence: str) -> bool:
    """A line ending in the open fence's run (alone, CommonMark; or after text, as Slack writes it)."""
    tail = re.search(r"(`{3,}|~{3,})$", line)
    return bool(tail and tail.group(1)[0] == fence[0] and len(tail.group(1)) >= len(fence))


def human_lines(text: str) -> list[str]:
    """Stripped lines outside closed fenced code blocks (``` or ~~~); fence lines are dropped."""
    kept, held, fence = [], [], ""
    for raw in text.splitlines():
        ln = raw.strip()
        mark = FENCE.match(ln)
        if fence:
            if _closes(ln, fence):
                fence, held = "", []
            else:
                held.append(ln)
            continue
        if mark:
            rest = ln[len(mark.group(1)):]
            if rest.strip() and _closes(rest, mark.group(1)):
                continue  # a one-line block: ```text```
            fence = mark.group(1)
            held = [ln] if rest.strip() and " " in rest.strip() else []  # Slack "```Goal: ..." counts if unclosed
            continue
        kept.append(ln)
    return kept + held  # an unclosed fence hides nothing


def counted_lines(text: str) -> list[str]:
    lines = [ln for ln in human_lines(text) if ln and not ln.startswith(">")]
    if lines and GREETING.match(lines[0]) and len(lines[0].split()) <= 5:
        lines = lines[1:]
    if len(lines) > 2 and SIGNOFF.match(lines[-2]) and len(lines[-1].split()) <= 4:
        lines = lines[:-2]  # "Thanks," then a name
    elif len(lines) > 1 and SIGNOFF.match(lines[-1]):
        lines = lines[:-1]
    return lines


def line_words(line: str) -> int:
    body = BULLET.sub("", line, count=1)
    return 0 if URL_ONLY.match(body) else len(body.split())


# His voice in a message sent as him: friendly, plain, no pep. Only what words alone show; a cold text needs the writer's eye.
PEP = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u2712\u2719-\u27BF\u2B50\u2B55]|(?<![\w:/])[:;]-?[)(DPp](?!\w)|(?<![\w:/])<3(?!\d)|(?<![\w:]):[a-z][a-z_+-]+:(?![\w:])"
                 r"|(?<=[\w)\]\"'’])!+(?!=)|\b(?:i['’]?m|i am|we['’]?re|we are|more than|only too)\s+(?:\w+\s+)?happy to\b|\bhappy to (?:help|finish|take|do|jump)\b"
                 r"|\bwhatever['’]?s (?:easier|easiest|best)\b", re.I)


def voice_problems(text: str) -> list[str]:
    """Emoji, exclamation marks and stock cheer in the human part (references/tldr-report-formats.md § His voice)."""
    body = "\n".join(ln for ln in human_lines(text or "") if not ln.startswith(">"))
    body = re.sub(r"https?://\S+|<![^>]*>", " ", CODE_SPAN.sub(" ", body))
    hits = list(dict.fromkeys(m.group(0) for m in PEP.finditer(body)))
    return ["words he doesn't use when he writes to someone: " + ", ".join(hits[:4]) + "; write it plain and friendly"] if hits else []


def problems(text: str) -> list[str]:
    lines = counted_lines(text)
    found = action_needed_problems(text) + markdown_table_problems(text) + voice_problems(text)
    n_words = sum(len(ln.split()) for ln in lines)
    if len(lines) > MAX_LINES or n_words > MAX_WORDS:
        found.append(f"{len(lines)} lines and {n_words} words, over the cap of {MAX_LINES} lines "
                     f"and {MAX_WORDS} words")
    long = [(i, line_words(ln)) for i, ln in enumerate(lines, 1) if line_words(ln) > MAX_LINE_WORDS]
    if long:
        found.append("line " + ", line ".join(f"{i} has {n} words" for i, n in long)
                     + f", over {MAX_LINE_WORDS} per line")
    if len(lines) >= BULLETS_FROM_LINES and not any(BULLET.match(ln) for ln in lines[1:]):
        found.append(f"{len(lines)} lines with no bullets; put each fact after line 1 on its own bullet")
    return found


def asks_for_length(text: str) -> str:
    """The words of Simon's typed prompt that ask for a message the cap cannot hold, else ""."""
    text = PASTED.sub("", text or "")
    content, target = LONG_ASK.search(text), MESSAGE_ASK.search(text)
    return f"{content.group(0)} / {target.group(0)}" if content and target else ""


def send_approval(text: str) -> bool:
    """Simon's short typed go-ahead to send a draft he was shown ("send", "ok send it")."""
    return bool(SEND_APPROVAL.match((text or "").strip()))


def main(argv: list[str]) -> int:
    if argv and argv[0] == 'check-pr-markdown':
        import argparse, json, subprocess
        parser = argparse.ArgumentParser(description='Validate a PR draft against GitHub GFM rendering')
        parser.add_argument('file', type=Path)
        parser.add_argument('--context', required=True, help='OWNER/REPO from the resolved project')
        args = parser.parse_args(argv[1:])
        if not re.fullmatch(r'[\w.-]+/[\w.-]+', args.context):
            parser.error('--context must be OWNER/REPO')
        text = args.file.read_text()
        try:
            result = subprocess.run(['gh', 'api', 'markdown', '--input', '-'],
                                    input=json.dumps(dict(text=text, mode='gfm', context=args.context)),
                                    capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            print('GitHub renderer unavailable; PR table rendering remains unverified')
            return 2
        if result.returncode:
            print('GitHub renderer failed; PR table rendering remains unverified')
            return 2
        found = rendered_table_problems(text, result.stdout)
        print('; '.join(found) if found else 'ok: GitHub rendered every intended table')
        return 1 if found else 0

    if len(argv) != 2 or argv[0] not in ("check", "check-action", "check-markdown"):
        print("usage: outbound_message.py check|check-action|check-markdown <file|->", file=sys.stderr)
        return 2
    text = sys.stdin.read() if argv[1] == "-" else Path(argv[1]).read_text()
    found = (markdown_table_problems(text) if argv[0] == 'check-markdown' else
             action_needed_problems(text) + markdown_table_problems(text) + bare_option_problems(text) if argv[0] == 'check-action' else problems(text))
    if not found:
        print("ok")
        return 0
    if argv[0] != 'check':
        print('format: ' + '; '.join(found))
        return 1
    print("over: " + "; ".join(found) + f".\n{FIX}\nShape: {RULE}.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
