#!/usr/bin/env python3
"""One Git-range reader for preserved instructions and for the owner's words quoted beside them."""
import io
import argparse
import difflib
import functools
import tarfile
import datetime as dt
import json
import os
import re
import subprocess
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


PRIVATE = '[private name]'  # stands in a published record for a word of the private list


def private_patterns(root):
    import boundaries
    main = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).parent / 'identity.local.json'
    names = boundaries.identity(os.environ.get('AGENT_IDENTITY_FILE') or main).get('privateNames') or []
    return [re.compile(r'(?<![A-Za-z0-9])' + re.sub(r'(?:\\?[-_ ])+', '[-_ ]?', re.escape(str(name))) + r'(?![A-Za-z0-9])', re.I)
            for name in names if str(name).strip()]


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    records = commands.add_parser('records', help='suggest exact records; replace REASON: with a named reason')
    records.add_argument('--root', type=Path, required=True)
    records.add_argument('--base', required=True)
    args = parser.parse_args(argv)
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
QUOTE = re.compile(r'"([^"]{12,}?)"|“([^”]{12,}?)”', re.S)
QUOTES_PER_READ = 25


def quotes(text):
    """Quoted words of each paragraph or list item, with wrapping joined; code blocks are no speech."""
    text = re.sub(r'^```.*?^```', '', text, flags=re.M | re.S)
    found = []
    for part in re.split(r'\n\s*\n|\n(?=\s*(?:[-*]|\d+\.)\s)', text):
        found += [norm(a or b) for a, b in QUOTE.findall(part) if len((a or b).split()) > 3]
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
    known = {quote for text in old.values() for quote in quotes(text)}
    rows = []
    for path, text in new.items():
        if text == old.get(path):
            continue
        if EMBEDDED.search(text) and not EMBEDDED.search(old.get(path, '')):
            errors.append(path + ': embedded media never enters the config; describe it in words')
        rows += [(path, quote) for quote in quotes(text) if quote not in known]
    patterns = private_patterns(root)
    for path, quote in rows:
        if any(pattern.search(quote) for pattern in patterns):  # never print the name: the refusal is logged
            errors.append(path + ': a quote holds a known private name; put a generic word in square brackets: "' + quote[:20] + '..."')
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
