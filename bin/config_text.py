#!/usr/bin/env python3
"""One Git-range reader for preserved instructions and for the owner's words quoted beside them."""
import io
import argparse
import difflib
import functools
import hashlib
import tarfile
import datetime as dt
import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path


def git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError('config text Git read failed: ' + result.stderr.strip()[:200])
    return result.stdout


def protected(path):
    return path in ('KPIS.md', 'CLAUDE.md', 'AGENTS.md') or path.endswith('.md') and path.split('/')[0] in ('rules', 'references', 'skills')


def norm(text):
    return ' '.join(text.split())


def snapshot(root, rev):
    paths = [p for p in git(root, 'ls-tree', '-r', '--name-only', rev).splitlines() if protected(p)]
    if not paths:
        return {}
    result = subprocess.run(['git', '-C', str(root), 'archive', rev, '--', *paths], capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError('config text snapshot unavailable')
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        return {entry.name: archive.extractfile(entry).read().decode('utf-8')
                for entry in archive if entry.isfile() and protected(entry.name)}


PRIVATE = '[private name]'  # stands in a published record for a word of the private list or a ticket number


def private_patterns(root):
    import boundaries
    main = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).parent / 'identity.local.json'
    ident = boundaries.identity(os.environ.get('AGENT_IDENTITY_FILE') or main)
    names, tickets = ident.get('privateNames') or [], ident.get('ticketUrls') or {}
    alone = lambda words: re.compile(r'(?<![A-Za-z0-9])' + words + r'(?![A-Za-z0-9])', re.I)  # noqa: E731
    return [alone(re.sub(r'(?:\\?[-_ ])+', '[-_ ]?', re.escape(str(name)))) for name in sorted(names, key=lambda n: -len(str(n))) if str(name).strip()] + [
        alone(re.escape(prefix) + r'-\d+') for prefix in (str(t).strip().rstrip('-') for t in tickets) if prefix]  # longest first: no part of a name stays


def named_in(before, text, private):
    """The words a record means: its placeholder read as the one private name that stands there in the old text."""
    if PRIVATE not in before or before in text:
        return before
    for pattern in private:
        found = re.search(re.escape(before).replace(re.escape(PRIVATE), '(?:' + pattern.pattern + ')'), text, re.I)
        if found:
            return found[0]
    return before


def reworded(bodies, old, new, private=()):
    """Only exact file/text pairs with a named reason cover that source occurrence."""
    adjusted, errors = dict(old), []
    decoder = json.JSONDecoder()
    for line in bodies.splitlines():
        if not line.startswith('Reworded:'):
            continue
        parts = line[len('Reworded:'):].strip().split('|', 2)
        if not protected(parts[0].strip()):
            continue
        if len(parts) != 3:
            errors.append('unreadable Reworded hint: '+line)
            continue
        path, reason, texts = (p.strip() for p in parts)
        try:
            if not re.fullmatch(r'(wrong|contradicts|repeated):\s*\S.*', reason):
                raise ValueError()
            before, end = decoder.raw_decode(texts)
            rest = texts[end:].strip()
            if not rest.startswith('->'):
                raise ValueError()
            after, end = decoder.raw_decode(rest[2:].strip())
            if rest[2:].strip()[end:].strip() or not isinstance(before, str) or not isinstance(after, str):
                raise ValueError()
            before = named_in(before, adjusted.get(path, ''), private)
            if path not in old or not before or before not in adjusted[path]:
                raise ValueError()
            # Intermediate wording may itself be changed by a later record.
            # The final whole-sentence comparison, not a trailer, proves retention.
            adjusted[path] = adjusted[path].replace(before, '' if after == 'removed' else after, 1)
        except (ValueError, TypeError):
            errors.append('unreadable Reworded hint: '+line)
    return adjusted, errors


def sentences(text):
    """Instruction units, with wrapping joined: sentences, headings, rows and code blocks.

    Markdown headings/table rows are atomic; list boundaries do not merge two
    obligations. Inline/fenced code is literal. A dot only ends prose before
    whitespace/end, never inside a decimal, file name or path.
    """
    units, block = [], []
    fence = None

    def flush(atomic=False):
        value = norm(' '.join(block))
        block.clear()
        if not value:
            return
        if atomic:
            units.append(value)
            return
        start, i, code = 0, 0, 0
        marker = re.match(r'^(?:[-*+>] |\d+[.)] )', value)
        while i < len(value):
            if value[i] == '`':
                end = i + 1
                while end < len(value) and value[end] == '`':
                    end += 1
                width = end - i
                code = 0 if code == width else (width if code == 0 else code)
                i = end
                continue
            if value[i] in '.!?' and not code and not (marker and i < marker.end()):
                end = i + 1
                while end < len(value) and value[end] in '\"\'’”)]*_':
                    end += 1
                if end == len(value) or value[end].isspace():
                    piece = value[start:end].strip()
                    if piece:
                        units.append(piece)
                    start = end
                    i = end
                    continue
            i += 1
        if value[start:].strip():
            units.append(value[start:].strip())

    for line in text.splitlines():
        stripped = line.strip()
        hit = re.match(r'^(`{3,}|~{3,})', stripped)
        if fence:
            block.append(line)
            if hit and hit[1][0] == fence[0] and len(hit[1]) >= len(fence):
                flush(atomic=True)
                fence = None
            continue
        if hit:
            flush()
            fence = hit[1]
            block.append(line)
        elif not stripped:
            flush()
        elif re.match(r'^#{1,6}\s|^\|', stripped):
            flush()
            block.append(line)
            flush(atomic=True)
        elif re.match(r'^(?:[-*+] |\d+[.)] )', stripped):
            flush()
            block.append(line)
        else:
            block.append(line)
    flush(atomic=bool(fence))
    clean = []
    for value in units:
        value = re.sub(r'^(?:#{1,6}\s+|[-*+>]\s+|\d+[.)]\s+)', '', value)
        if value.startswith('|'):
            chars, code, i = [], 0, 0
            while i < len(value):
                if value[i] == '`':
                    end = i + 1
                    while end < len(value) and value[end] == '`':
                        end += 1
                    width = end - i
                    code = 0 if code == width else (width if code == 0 else code)
                    chars.append(value[i:end]);i = end;continue
                chars.append(' ' if value[i] == '|' and not code else value[i])
                i += 1
            value = norm(''.join(chars))
        clean.append(value)
    return clean


def missing_sentences(old, new):
    """The same uncovered whole units drive refusals and record suggestions."""
    sources = {sentence for text in new.values() for sentence in sentences(text)}
    for path, text in old.items():
        if text != new.get(path):
            for index, sentence in enumerate(sentences(text)):
                if sentence not in sources:
                    yield path, index, sentence


def line_problems(old, new, bodies, private=()):
    adjusted, hints = reworded(bodies, old, new, private)
    errors = []
    for path, _, sentence in missing_sentences(adjusted, new):
        # The original source is the line-number authority, not a receipt.
        pattern = r'\s+'.join(re.escape(word) for word in sentence.split())
        found = re.search(pattern, old[path])
        number = old[path].count('\n', 0, found.start()) + 1 if found else 1
        error = f'{path}:{number}: missing Reworded reason for {sentence}'
        if error not in errors:
            errors.append(error)
    return errors+hints if errors else []


def _sentence_spans(text):
    """Locate the cutter's units without changing their literal wrapping or markup."""
    spans, cursor = [], 0
    for sentence in sentences(text):
        pattern = r'\s+'.join(re.escape(word) for word in sentence.split())
        found = re.search(pattern, text[cursor:])
        candidates = [(cursor + found.start(), cursor + found.end())] if found else []
        # The cutter removes table borders; receipts retain the exact raw row.
        for row in re.finditer(r'^[ \t]*\|[^\n]*', text[cursor:], re.M):
            if sentences(row[0]) == [sentence]:
                candidates.append((cursor + row.start(), cursor + row.end()))
                break
        if not candidates:
            raise ValueError('cannot locate instruction sentence for a record')
        start, end = min(candidates)
        line_start = text.rfind('\n', 0, start)+1
        if re.fullmatch(r'[ \t]*(?:#{1,6}\s+|[-*+>]\s+|\d+[.)]\s+)', text[line_start:start]):
            start = line_start
        spans.append((start, end))
        cursor = end
    return spans


def _smallest_pair(text, start, before, after):
    """Trim equal edges, retaining the least context that selects this occurrence."""
    left = 0
    while left < min(len(before), len(after)) and before[left] == after[left]:
        left += 1
    right = 0
    while right < min(len(before), len(after)) - left and before[-right-1] == after[-right-1]:
        right += 1
    old_end, new_end = len(before) - right, len(after) - right
    # Small changed words/numbers can occur earlier in the file. Grow only enough
    # shared context to make replace(..., 1) select the intended source occurrence.
    for extra in range(left + right + 1):
        for prefix in range(max(0, extra-right), min(left, extra)+1):
            suffix = extra-prefix
            a, b = left-prefix, old_end+suffix
            old_piece = before[a:b]
            if old_piece and text.find(old_piece) == start+a:
                return old_piece, after[a:new_end+suffix]
    raise ValueError('cannot anchor instruction record')


def record_suggestions(old, new, bodies=''):
    """Print-ready data only: the caller must supply the real reason for each change."""
    adjusted, _ = reworded(bodies, old, new)
    records = []
    while True:
        missing = next(missing_sentences(adjusted, new), None)
        if missing is None:
            return records
        path, index, sentence = missing
        before_text, after_text = adjusted[path], new.get(path, '')
        before_units, after_units = sentences(before_text), sentences(after_text)
        start, end = _sentence_spans(before_text)[index]
        before, after = before_text[start:end], ''
        for tag, a, b, c, d in difflib.SequenceMatcher(None, before_units, after_units, autojunk=False).get_opcodes():
            if a <= index < b and tag == 'replace' and c < d:
                chosen = max(range(c, d), key=lambda i: difflib.SequenceMatcher(None, sentence, after_units[i], autojunk=False).ratio())
                x, y = _sentence_spans(after_text)[chosen]
                after = after_text[x:y]
                break
        if after:
            before, after = _smallest_pair(before_text, start, before, after)
        else:
            # A deleted whole unit needs its full words, even if fragments survive.
            before, after = _smallest_pair(before_text, start, before, '')
        adjusted[path] = before_text.replace(before, after, 1)
        records.append('Reworded: '+path+' | REASON: | '+json.dumps(before, ensure_ascii=False)+' -> '+json.dumps(after or 'removed', ensure_ascii=False))


RULE_MAP = 'contracts/rule_map.json'
MARKED = r"(?:DO(?!-)|DON['’]T|TEST|DEFAULT|NUMBER)\b"
CUT = re.compile(r"(?m)(?:^[ \t]*(?:[-*+>]\s+|\d+[a-z]?[.)]\s+)?|(?<=[.!?:;)*\"'`])[ \t]+)(?=(?:\*\*)?" + MARKED + ")")
ITEM = re.compile(r'\s*(?:[-*+]|\d+[a-z]?[.)])\s')
LIST_BYTES = 1500  # a lead line and its short list are one rule; a longer list is one rule per item
SAME_WORDS = 0.5   # how alike two opening texts are for the same rule with changed words
STEPS = ('start', 'plan', 'build', 'test', 'review', 'merge', 'after merge', 'end')
ROW_KEYS = ('file', 'text', 'hash', 'topic', 'owner', 'enforced_by', 'needed_by', 'step')


def rule_pieces(text):
    """(line, kind, words, source text) of every rule of a page; the source texts joined are the whole page."""
    front = re.match(r'---\n.*?\n---\n', text, re.S)
    at = begin = front.end() if front else 0
    blocks, fence, blank, filled = [], '', True, False
    for line in text[at:].splitlines(True):
        bare = line.strip()
        fresh = False
        if fence:
            fence = '' if bare.startswith(fence) else fence
        elif re.match(r'`{3}|~{3}', bare):
            fence = bare[:3]
        elif bare:
            fresh = blank or bool(ITEM.match(line)) or bare[0] in '#|'
        if fresh and filled:
            blocks.append(text[begin:at])
            begin, filled = at, False
        filled = filled or bool(bare) and not re.match(r'#{1,6}\s', bare)  # a heading belongs to the rule below it
        at, blank = at + len(line), not bare
    if filled or not blocks:
        blocks.append(text[begin:at])
    else:
        blocks[-1] += text[begin:at]
    groups, number = [], 0
    while number < len(blocks):
        block, number = blocks[number], number + 1
        last = number
        while last < len(blocks) and ITEM.match(blocks[last]):
            last += 1
        whole = ''.join([block] + blocks[number:last])
        if (last > number and block.rstrip(' \n*').endswith(':') and len(whole.encode()) <= LIST_BYTES
                and not any(CUT.search(item) for item in blocks[number:last])):
            block, number = whole, last
        groups.append(block)
    rows, at = [], len(front[0]) if front else 0
    for block in groups:
        literal = [m.span() for m in re.finditer(r'```.*?```|`[^`]*`|"[^"]*"', block, re.S)]
        words = re.search(r'(?m)^(?!#{1,6}\s)[ \t]*\S', block)
        cuts = [m.start() for m in CUT.finditer(block) if words and not any(a < m.end() < b for a, b in literal)
                and re.search(r'[^\s\-*+>\d.)]', block[words.start():max(m.start(), words.start())])]
        for a, b in zip([0] + cuts, cuts + [len(block)]):
            piece = block[a:b]
            said = norm(re.sub(r'(?m)^#{1,6}\s.*$', '', piece))
            start = re.match(r'(?:\s*(?:#{1,6}\s[^\n]*\n|\n))*\s*', piece).end()  # past the heading, to the rule's own words
            mark = re.match(r'\W*(?:\d+\W+)?(' + MARKED + ')', said)
            kind = 'text' if not mark else 'test' if mark[1] == 'TEST' else 'dont' if mark[1].startswith('DON') else 'do'
            rows.append((text.count('\n', 0, at + a + start) + 1, kind, said, piece))
        at += len(block)
    return rows


def rule_units(text):
    """(line, kind, words, bytes) of every rule of a page; the bytes of all of them add up to the whole page."""
    return [(line, kind, said, len(piece.encode())) for line, kind, said, piece in rule_pieces(text)]


def role_pages(root):
    """{role: the page it reads at its start}, from the one list of roles."""
    roles = json.loads((Path(root) / 'contracts/agent_roles.json').read_text())['roles']
    return {r['role']: 'skills/sk/skills/' + r['skill'] + '/SKILL.md' for r in roles}


def rule_lines(root):
    """[{file, text, hash, line, kind, bytes}] of every rule, in page order. KPIS.md loads at no start: its marked lines only."""
    root = Path(root)
    pages = ['CLAUDE.md', *sorted('rules/' + p.name for p in (root / 'rules').glob('*.md')), 'KPIS.md', *role_pages(root).values()]
    return [{'file': page, 'text': said[:80], 'hash': hashlib.sha256(said.encode()).hexdigest()[:12], 'line': line, 'kind': kind, 'bytes': size}
            for page in pages for line, kind, said, size in rule_units((root / page).read_text())
            if page != 'KPIS.md' or kind != 'text']


def read_rule_map(root):
    """(topics, always, rows). Rows are read one per line, so a file with merge conflict marks still gives every row."""
    text = (Path(root) / RULE_MAP).read_text()
    rows = [json.loads(line.rstrip().rstrip(',')) for line in text.splitlines() if line.startswith('{"file"')]
    try:
        whole = json.loads(text)
    except ValueError:
        kept = re.sub(r'(?m)^(?:<{7}|\|{7}|={7}|>{7}).*\n', '', text.split('"rows": [')[0])
        whole = json.loads(kept + '"rows": []}')
    return whole['topics'], whole['always'], rows


def write_rule_map(root, topics, always, rows):
    import atomic_file
    head = {'_doc': 'One row per rule of the pages every agent or one role reads at its start, and per marked line of KPIS.md. '
                    'After a change to one of those pages: python3 bin/config_text.py map --refresh. "read": false marks a row nobody has read yet.',
            'always': always, 'topics': topics}
    order = ROW_KEYS + ('part', 'read')
    lines = [json.dumps({k: row[k] for k in order if k in row}, ensure_ascii=False) for row in rows]
    atomic_file.write_text(Path(root) / RULE_MAP, json.dumps(head, ensure_ascii=False, indent=1)[:-2] + ',\n "rows": [\n' + ',\n'.join(lines) + '\n]}\n')


@functools.lru_cache(maxsize=None)
def _headings_at(path, stamp):
    return [norm(re.sub(r'[`*"“”]', '', re.sub(r'^#+\s+', '', line)))
            for line in path.read_text().splitlines() if re.match(r'#{1,6}\s', line)]


def _headings(root, page):
    path = Path(root) / page
    return _headings_at(path, path.stat().st_mtime_ns) if path.is_file() else None


def owner_problem(root, owner):
    """'' when the owner page and its section are there. An owner is `<page>`, `<page> § <section>` or `/sk:<skill>`."""
    page, _, section = owner.partition(' § ')
    if page.startswith('/sk:'):
        page = 'skills/sk/skills/' + page[4:] + '/SKILL.md'
    found = _headings(root, page)
    if found is None:
        return 'no page ' + page
    wanted = norm(re.sub(r'[`*"“”]', '', section)).lower()
    return '' if any(h.lower().startswith(wanted) for h in found) or not wanted else f'no section "{section}" in {page}'


def rule_map_problems(root):
    """Every reason the map does not say what the pages say; [] when it does."""
    topics, always, rows = read_rule_map(root)
    lines, roles = rule_lines(root), set(role_pages(root))
    have = Counter((r['file'], r['hash']) for r in rows)
    want = Counter((r['file'], r['hash']) for r in lines)
    errors = [f"{r['file']}:{r['line']}: no row for \"{r['text']}\"" for r in lines if have[r['file'], r['hash']] < want[r['file'], r['hash']]]
    errors += [f"{r['file']}: a row for a line that is gone: \"{r['text']}\"" for r in rows if have[r['file'], r['hash']] > want[r['file'], r['hash']]]
    for row in rows:
        wrong = ['no ' + k for k in ROW_KEYS if k not in row]
        if not wrong:
            wrong += [] if row['topic'] in topics else ['unknown topic ' + row['topic']]
            wrong += [] if row['step'] in STEPS else ['unknown step ' + row['step']]
            wrong += [] if row['needed_by'] and set(row['needed_by']) <= roles | {'all'} else ['unknown role in ' + str(row['needed_by'])]
            wrong += [p for p in (owner_problem(root, o) for o in row['owner']) if p]
            wrong += [] if row['enforced_by'] == 'nothing' or (Path(root) / row['enforced_by']).is_file() else ['no file ' + row['enforced_by']]
            if row['topic'] in always and row['file'].startswith('rules/') and row['needed_by'] != ['all']:
                wrong.append(f"topic {row['topic']} belongs in every role's start text")
        errors += [f"{row.get('file')}: \"{row.get('text')}\": {w}" for w in wrong]
    return errors


def _mend(root, row):
    """A heading that was renamed or moved, or a check that is gone, never needs a hand edit."""
    owners = []
    for owner in row['owner']:
        page, _, section = owner.partition(' § ')
        if owner_problem(root, owner):
            row['read'] = False
            near = difflib.get_close_matches(section, _headings(root, page) or [], 1, SAME_WORDS)
            others = [str(p.relative_to(root)) for p in sorted(Path(root).glob('references/*.md'))
                      if section and not owner_problem(root, f'{p.relative_to(root)} § {section}')]
            owner = (page + ' § ' + near[0] if near else others[0] + ' § ' + section if len(others) == 1
                     else page if _headings(root, page) is not None else '')
        owners += [owner] if owner and owner not in owners else []
    row['owner'] = owners
    if row['enforced_by'] != 'nothing' and not (Path(root) / row['enforced_by']).is_file():
        row.update(enforced_by='nothing', read=False)
        row.pop('part', None)


def refresh_rule_map(root):
    """Bring the rows to the pages as they are now; returns what changed. The class of a rule stays when it moved
    or only its words changed; a new rule starts as needed by all and enforced by nothing until somebody reads it."""
    root = Path(root)
    topics, always, old = read_rule_map(root)
    lines, said = rule_lines(root), []
    left = list(old)
    took = [None] * len(lines)
    for same_page in (True, False):  # the same words on the same page first, then a line that moved
        for i, line in enumerate(lines):
            if took[i] is None:
                took[i] = next((r for r in left if r['hash'] == line['hash'] and (not same_page or r['file'] == line['file'])), None)
                if took[i]:
                    left.remove(took[i])
                    if not same_page:
                        said.append(f"moved: {took[i]['file']} -> {line['file']}: \"{line['text']}\"")
    known = {(r['file'], r['hash']) for r in took if r}
    left = [r for r in left if (r['file'], r['hash']) not in known]  # a merge conflict holds a kept row twice
    pairs = sorted(((difflib.SequenceMatcher(None, r['text'], line['text'], autojunk=False).ratio(), i, n)
                    for i, line in enumerate(lines) if took[i] is None
                    for n, r in enumerate(left) if r['file'] == line['file']), key=lambda p: (-p[0], p[1], p[2]))
    used = set()
    for ratio, i, n in pairs:
        if ratio >= SAME_WORDS and took[i] is None and n not in used:
            took[i] = left[n]
            used.add(n)
            said.append(f"new words: {lines[i]['file']}:{lines[i]['line']}: \"{left[n]['text']}\" -> \"{lines[i]['text']}\""
                        + ('' if left[n]['enforced_by'] == 'nothing' else f"; check that {left[n]['enforced_by']} still acts on it"))
    said += [f"gone: {r['file']}: \"{r['text']}\"" for n, r in enumerate(left) if n not in used]
    rows = []
    for i, line in enumerate(lines):
        row = dict(took[i] or {})
        if not row:
            near = next((r for r in reversed(rows) if r['file'] == line['file']), None) or \
                next((r for r in took[i:] if r and r['file'] == line['file']), None) or {'topic': next(iter(topics)), 'step': 'start'}
            row = {'topic': near['topic'], 'owner': [line['file']], 'enforced_by': 'nothing', 'needed_by': ['all'], 'step': near['step'], 'read': False}
            said.append(f"new: {line['file']}:{line['line']}: \"{line['text']}\" (topic {row['topic']} from its neighbour, nobody has read it yet)")
        row['owner'] = [line['file'] if o == row.get('file') else o for o in row['owner']]
        row.update({k: line[k] for k in ('file', 'text', 'hash')})
        _mend(root, row)
        rows.append(row)
    write_rule_map(root, topics, always, rows)
    return said


WORKER_PAGES = 'worker-pages'
START_PAGE = WORKER_PAGES + '/start/CLAUDE.md'  # alone in its folder: Claude Code loads the CLAUDE.md of a folder given with --add-dir
WORKER_STEPS = {'plan': 'you plan or pick an approach', 'build': 'the first edit', 'code': 'the first edit of code',
                'ui': 'the first edit of a screen, a style or a template',
                'copy': 'the first text for a person: a page, words on a screen, an error text, a commit, a pull request, a message',
                'service': 'the first call to a service: a login, a database, a cloud, an API', 'test': 'the first test, build or walk',
                'review': 'you open a pull request or hand work to a review', 'merge': 'a merge, a landing or a deploy',
                'after merge': 'you check a merged change in real use', 'end': 'your last report and the cleanup'}
OTHER_PAGE = 'other'
WHOLE_TASK = ('asks', 'shell', 'waits', 'payments')  # topics that bind at every step: a worker starts with them
BUILD_PAGES = {'design': 'code', 'hardening': 'code', 'ui': 'ui', 'copy': 'copy', 'outside': 'copy', 'connectors': 'service'}  # the build step has a page per kind of work
LOOSE_POINTER = re.compile(r'\b(?:same|that)\s+(?:file|§|section)', re.I)  # points at the rule above it, which may be on another page
RULE_CHECK = re.compile(r'\W*TEST\b')  # the line that checks the rule above it


def worker_page(step):
    return WORKER_PAGES + '/' + step.replace(' ', '-') + '.md'


def worker_page_of(row, always):
    """'start', a step or 'other': the one page that holds this rule for a worker."""
    if row['topic'] in always:
        return 'start'
    if not {'all', 'worker'} & set(row['needed_by']):
        return OTHER_PAGE
    if row['step'] == 'start' or row['topic'] in WHOLE_TASK:
        return 'start'
    return BUILD_PAGES.get(row['topic'], 'build') if row['step'] == 'build' else row['step']


def worker_pages(root):
    """{path: text}: the rules every session loads at its start, sorted by the step a worker needs them at. Same words, each on one page."""
    root = Path(root)
    _, always, rows = read_rule_map(root)
    place, count = {}, Counter()
    for row in rows:
        place.setdefault((row['file'], row['hash']), []).append(row)
    body, topics = {page: [] for page in ('start', *WORKER_STEPS, OTHER_PAGE)}, {}
    for file in dict.fromkeys(row['file'] for row in rows if always_loaded(row['file'])):
        heads, last, page = {}, {}, None
        for number, (_, _, said, piece) in enumerate(rule_pieces((root / file).read_text())):
            top = re.match(r'(?:\s*#{1,6}\s[^\n]*(?:\n|$)|\s*\n)*', piece).end()
            for mark, title in re.findall(r'(?m)^\s*(#{1,6})\s+(.*?)\s*$', piece[:top]):
                heads = {depth: name for depth, name in heads.items() if depth < len(mark)} | {len(mark): title}
            key = (file, hashlib.sha256(said.encode()).hexdigest()[:12])
            row, before = place[key][count[key]], page
            count[key] += 1
            page, owner = worker_page_of(row, always), row['owner']
            if RULE_CHECK.match(said) and page != 'start' and before not in (None, OTHER_PAGE):
                page = before  # a check is unreadable without the rule above it
            topics.setdefault(page, Counter())[row['topic']] += 1
            out, seen = body[page], last.get(page)
            path = [name for depth, name in sorted(heads.items()) if depth > 1]
            if seen is None:
                out.append(f'\n\n## From `{file}`\n')
            if path and (seen is None or seen[1] != path):
                out.append('\n\n### ' + ' / '.join(path) + '\n\n')
            elif seen is None or seen[0] != number - 1:
                out.append('\n\n')
            words = piece[top:].lstrip('\n')
            if LOOSE_POINTER.search(words) and owner:
                words = words.rstrip() + f" [{'; '.join(f'`{o}`' for o in owner)}]" + words[len(words.rstrip()):]
            out.append(words)
            last[page] = (number, path)
    made = {page: re.sub(r'\n{3,}', '\n\n', re.sub(r'[ \t]+(?=\n)', '', ''.join(parts))).strip('\n') + '\n' for page, parts in body.items()}
    source = 'Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.'
    lines = [f"- `~/.agents/{worker_page(step)}`: before {moment} ({len(made[step].encode()) / 1000:.1f} KB: {', '.join(topics.get(step, {}))})"
             for step, moment in WORKER_STEPS.items()]
    start = [f'# Rules a worker starts with\n\n{source}\n', 'Every rule here binds you as it stands. The rules below are the ones for the whole task. '
             'Those of one step are on that step\'s page.\n', 'DO read the page of a step before you start that step, several when the work is of several kinds, once per session and again after a compaction:', *lines,
             f"- `~/.agents/{worker_page(OTHER_PAGE)}`: rules for the other roles, when the task gives you such a duty ({len(made[OTHER_PAGE].encode()) / 1000:.1f} KB)\n",
             'DO open `~/.agents/rules/<page>.md` at the section when a guard, a skill or a reference names it: those pages are complete and are not loaded here. '
             'A path without a folder in front, such as `references/x.md`, is under `~/.agents`.\n']
    pages = {START_PAGE: '\n'.join(start) + '\n' + made['start']}
    for step in (*WORKER_STEPS, OTHER_PAGE):
        title = 'Rules for the other roles' if step == OTHER_PAGE else f'Before {WORKER_STEPS[step]}'
        pages[worker_page(step)] = f'# {title}\n\n{source}\n\n{made[step]}'
    return pages


def worker_page_problems(root):
    """Every generated page that is missing, older than the rules or left over; [] when they fit."""
    root, want = Path(root), worker_pages(root)
    have = {str(p.relative_to(root)): p.read_text() for p in (root / WORKER_PAGES).rglob('*.md')}
    return [f'{path}: ' + ('missing' if path not in have else 'no longer generated' if path not in want else 'older than the rules')
            for path in sorted(set(want) | set(have)) if want.get(path) != have.get(path)]


def write_worker_pages(root):
    import atomic_file
    root, problems = Path(root), worker_page_problems(root)
    want = worker_pages(root) if problems else {}
    for path in (problem.split(': ')[0] for problem in problems):
        if path in want:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            atomic_file.write_text(root / path, want[path], mode=0o644)
        else:
            (root / path).unlink()
    return ['written: ' + problem.split(': ')[0] for problem in problems]


def log_refresh(said, problems, rows):
    """Counts only, for the readings after a landing; a log that cannot be written never stops the command."""
    try:
        import orchestrator_log
        kinds = Counter(line.split(':')[0] for line in said)
        orchestrator_log._append([dict(t='rule-map', at=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), rules=len(rows), problems=len(problems),
                                       unread=sum(r.get('read') is False for r in rows), new=kinds['new'], new_words=kinds['new words'],
                                       moved=kinds['moved'], gone=kinds['gone'])], orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - side work
        return


def mapped_rules(root):
    """The rows with what only the page knows now: line, kind and bytes."""
    lines = {}
    for line in rule_lines(root):
        lines.setdefault((line['file'], line['hash']), []).append(line)
    return [{**row, **lines[row['file'], row['hash']].pop(0)} for row in read_rule_map(root)[2]]


def always_loaded(page):
    return page == 'CLAUDE.md' or page.startswith('rules/')


RULE_LISTS = {
    'without-owner': ('rules without an owner', lambda r: not r['owner']),
    'start-only': ('rules whose only home is a page every agent loads', lambda r: r['owner'] and all(map(always_loaded, r['owner']))),
    'two-owners': ('rules with two owners', lambda r: len(r['owner']) > 1),
    'unenforced': ('rules nobody enforces', lambda r: r['enforced_by'] == 'nothing'),
    'part': ('rules enforced in part', lambda r: r.get('part')),
    'unread': ('rows nobody has read yet', lambda r: r.get('read') is False),
}


def never_needed(root, rows, role):
    """The rules of the role's start text that the role never needs."""
    own = role_pages(root)[role]
    return [r for r in rows if (always_loaded(r['file']) or r['file'] == own)
            and not {'all', role} & set(r['needed_by'])]


def show_rule_map(root, wanted='', role=''):
    rows = mapped_rules(root)
    show = lambda r: f"  {r['file']}:{r['line']} [{r['topic']}] {r['text']}"
    if role:
        wasted = never_needed(root, rows, role)
        return [f"{len(wasted)} rules, {sum(r['bytes'] for r in wasted):,} bytes a {role} loads and never needs"] + [show(r) for r in wasted]
    if wanted:
        title, test = RULE_LISTS[wanted]
        picked = [r for r in rows if test(r)]
        return [f'{len(picked)} {title}'] + [show(r) + (' <- ' + '; '.join(r['owner']) if wanted == 'two-owners' else '') for r in picked]
    out = [f'{len(rows)} rules'] + [f'{sum(1 for r in rows if test(r))} {title} (--list {name})' for name, (title, test) in RULE_LISTS.items()]
    for name in role_pages(root):
        wasted = never_needed(root, rows, name)
        out.append(f"{len(wasted)} rules, {sum(r['bytes'] for r in wasted):,} bytes a {name} loads and never needs (--role {name})")
    out.append('topic: rules, bytes every agent loads at its start')
    size = lambda t: sum(r['bytes'] for r in rows if r['topic'] == t and always_loaded(r['file']))
    out += [f"  {t}: {sum(r['topic'] == t for r in rows)}, {size(t):,}" for t in sorted({r['topic'] for r in rows}, key=lambda t: (-size(t), t))]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    records = commands.add_parser('records', help='suggest exact records; replace REASON: with a named reason')
    records.add_argument('--root', type=Path, required=True)
    records.add_argument('--base', required=True)
    rule_map = commands.add_parser('map', help='every rule with its topic, owner, enforcer, readers and step')
    rule_map.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    rule_map.add_argument('--refresh', action='store_true', help='bring the rows to the pages as they are now')
    rule_map.add_argument('--check', action='store_true', help='exit 1 when a rule has no row')
    rule_map.add_argument('--list', choices=RULE_LISTS, default='')
    rule_map.add_argument('--role', default='', help='the rules this role loads and never needs')
    args = parser.parse_args(argv)
    if args.command == 'map':
        if args.role and args.role not in role_pages(args.root):
            parser.error('--role is one of ' + ', '.join(role_pages(args.root)))
        if args.refresh:
            said = refresh_rule_map(args.root)
            print('\n'.join((said or ['the map was up to date']) + write_worker_pages(args.root)))
        problems = rule_map_problems(args.root) or worker_page_problems(args.root)
        if args.refresh and said:
            log_refresh(said, problems, read_rule_map(args.root)[2])
        if problems:
            parser.exit(1, '\n'.join(problems) + '\nRun: python3 bin/config_text.py map --refresh\n')
        if not args.refresh and not args.check:
            print('\n'.join(show_rule_map(args.root, args.list, args.role)))
        return 0
    try:
        start = git(args.root, 'merge-base', args.base, 'HEAD').strip()
        old, new = snapshot(args.root, start), snapshot(args.root, 'HEAD')
        bodies = git(args.root, 'log', '--reverse', '--format=%B', start+'..HEAD')
        for record in record_suggestions(old, new, bodies):
            print(record)
        return 0
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, 'config text records unavailable: '+str(exc)+'\n')

MEDIA = re.compile(r'\.(?:png|jpe?g|gif|webp|heic|bmp|tiff?|mp4|mov|m4v|webm|mp3|m4a|wav|aac|ogg|flac|pdf)$', re.I)
EMBEDDED = re.compile(r'data:(?:image|video|audio)/[\w.+-]+;base64,[A-Za-z0-9+/=]{200,}')
PAIRED = re.compile(r'"([^"]*)"|“([^”]*)”')  # a short quote uses up its two marks; else what stands between two quotes reads as one
QUOTES_PER_READ = 25


def quotes(text, wide=False):
    """Quoted words of each paragraph or list item, with wrapping joined; code blocks are no speech. Where a mark has no partner, and with
    `wide` everywhere, whatever stands between any two marks counts too."""
    text = re.sub(r'^```.*?^```', '', text, flags=re.M | re.S)
    found = []
    for part in re.split(r'\n\s*\n|\n(?=\s*(?:[-*]|\d+\.)\s)', text):
        pairs = PAIRED.findall(part) + ([(w, '') for w in part.split('"')[1:-1]] if wide or part.count('"') % 2 else [])
        found += [norm(a or b) for a, b in dict.fromkeys(pairs) if len(a or b) >= 12 and len((a or b).split()) > 3]
    return found


def quote_reader(rows):
    """What no list knows: True only when an independent reader finds no private detail in every quote."""
    import haiku_judge
    for start in range(0, len(rows), QUOTES_PER_READ):
        verdict = haiku_judge.judge('config-quote-private', {'quotes': rows[start:start + QUOTES_PER_READ]})
        if not isinstance(verdict.get('ok'), bool):  # no answer is asked once more before it stops a landing
            verdict = haiku_judge.judge('config-quote-private', {'quotes': rows[start:start + QUOTES_PER_READ]})
        if verdict.get('ok') is not True or verdict.get('source') not in ('model', 'cache'):
            return verdict.get('reason') or 'no verdict'
    return ''


def quote_problems(root, start, head, old, new, reader=quote_reader):
    """Raw words land as text with their private parts made generic (config-writing-standard.md)."""
    errors = []
    for row in git(root, 'diff', '--numstat', '--no-renames', '--diff-filter=AM', '-z', start, head).split('\0'):
        added, _, path = (row.split('\t', 2) + ['', ''])[:3]
        if path and (added == '-' or MEDIA.search(path)):
            errors.append(path + ': a picture, video, sound or other binary file never enters the config; describe it in words')
    known = {quote for text in old.values() for quote in quotes(text, wide=True)}
    rows, between = [], []
    for path, text in new.items():
        if text == old.get(path):
            continue
        if EMBEDDED.search(text) and not EMBEDDED.search(old.get(path, '')):
            errors.append(path + ': embedded media never enters the config; describe it in words')
        rows += [(path, quote) for quote in quotes(text) if quote not in known]
        between += [(path, quote) for quote in dict.fromkeys(quotes(text, wide=True)) if quote not in known]
    patterns = private_patterns(root)
    for path, quote in between:
        said = quote
        for pattern in patterns:  # never print the name: the refusal is logged
            said = pattern.sub(PRIVATE, said)
        if said != quote:
            errors.append(path + ': a quote holds a known private name; put a generic word in square brackets: "' + said[:20] + '..."')
    if rows and not errors:
        problem = reader(list(dict.fromkeys(quote for _, quote in rows)))
        if problem:
            errors.append('a quote may hold a private detail, or the second reader gave no verdict: ' + problem[:300])
    return errors


def range_problems(root, base, head='HEAD'):
    """Read the real landing range once, shared by preflight and final landing checks."""
    try:
        start = git(root, 'merge-base', base, head).strip()
        old, new = snapshot(root, start), snapshot(root, head)
        bodies = git(root, 'log', '--reverse', '--format=%B', start + '..' + head)
        errors = line_problems(old, new, bodies, private_patterns(root))
        if errors:
            import shlex
            errors.append('Prepare exact records: python3 bin/config_text.py records --root '+shlex.quote(str(root))+' --base '+shlex.quote(str(base))+'; replace REASON: with wrong:, contradicts: or repeated: and explain why')
        errors += quote_problems(root, start, head, old, new)
        return errors
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return ['config text range unreadable: ' + str(exc)]


if __name__ == '__main__':
    raise SystemExit(main())
