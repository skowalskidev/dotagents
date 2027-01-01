"""Read ship evidence and the hosted review version before readiness reports. No merge or push policy."""
import datetime
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

def session_id(payload: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("session_id", ""))) or "unknown"

GATE_LINE_RE = re.compile(r"\Agate: ([^\s]+) ([0-9a-f]+) (PASS|BLOCKED|N/A)(?: (hotfix|light|standard|deep)(?= |$))?([^\n]*)\Z")

def _ledger_read(payload: dict, *args: str) -> tuple:
    script = Path(__file__).resolve().parent.parent / "hooks" / "intent-ledger.sh"
    try:
        p = subprocess.run(["bash", str(script), *args], text=True, capture_output=True, timeout=5,
                           input=json.dumps({"session_id": payload.get("session_id", ""),
                                             "cwd": payload.get("cwd", "")}))
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return p.returncode == 0, p.stdout or ""

def _session_gates(payload: dict) -> tuple:
    """(ok, [(branch, head, status, tier, reason, stamp)]) from this session's ledger gate records."""
    ok, raw = _ledger_read(payload, "gates")
    gates = []
    # Split on the writer's own delimiter only, as the ledger writer does.
    for line in raw.split("\n"):
        stamp, _, rest = line.partition(" ")
        m = GATE_LINE_RE.match(rest)
        if m and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
            gates.append(m.groups() + (stamp,))
    return ok, gates

TIER_RANK = {"hotfix": 0, "light": 1, "standard": 2, "deep": 3}

GATE_HEADING_RE = re.compile(r"\A## (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) .* · gate\Z")

def _gate_records(text: str):
    """[(branch, head, status, tier, reason, stamp)] of every gate record in a whole ledger, any session's, read
    outside prompt fences exactly as intent-ledger.sh's FENCE_AWK reads them; None when the ledger ends inside a
    fence (every record after the opening line is unreadable)."""
    records, fence, mark, insec, stamp = [], 0, "", False, ""
    for raw in text.split("\n"):
        line = raw.lstrip(" ")
        if line[:3] in ("```", "~~~"):
            width = len(line) - len(line.lstrip(line[0]))
            if not fence:
                fence, mark = width, line[0]
                continue
            if line[0] == mark and width >= fence and not line[width:].strip():
                fence = 0
                continue
        if fence:
            continue
        if re.match(r"## \d{4}-", raw):
            m = GATE_HEADING_RE.match(raw)
            insec, stamp = bool(m), (m.group(1) if m else "")
            continue
        g = GATE_LINE_RE.match(raw) if insec else None
        if g:
            records.append(g.groups() + (stamp,))
    return None if fence else records


def verdict(records: list, sha: str, rank: dict) -> tuple:
    """(ok, line) for a claim at sha over gate records [(branch, head, status, tier, reason, ...)] in file order."""
    on_head = [r for r in records if r[1].lower().startswith(sha)]
    if not on_head:
        return False, (f"no gate record is at {sha}. Run the ship gate at the branch's tier on that exact head and "
                       "record it with `intent-ledger.sh gate <branch> <sha> PASS <tier> ...`")
    if len({r[1] for r in on_head}) > 1:
        return False, f"{sha} matches more than one recorded head; send the full 40-character sha"
    branch, head = on_head[-1][0], on_head[-1][1]
    status, tier, reason = on_head[-1][2], on_head[-1][3] or "", " ".join(str(on_head[-1][4]).split())[:160]
    tiers = [r[3] for r in records if r[0] == branch and r[3] in rank]
    required = max(tiers, key=rank.get) if tiers else ""
    if status != "PASS":
        return False, (f"the newest gate record at {head[:12]} on {branch} is {status} {tier or '(no tier)'}"
                       + (f": {reason}" if reason else "") + ". Fix what it names, then gate the head again")
    if tier not in rank:
        return False, f"the PASS at {head[:12]} on {branch} names no tier"
    if required and rank[tier] < rank[required]:
        return False, (f"the PASS at {head[:12]} on {branch} is {tier}, below {required}, the tier its records set "
                       f"for the branch. Run the {required} gate on this head")
    return True, f"PASS {tier} at {head} on {branch}"


# A publication receipt is evidence, never a merge order or an approval. It lives with the
# body it describes, so a local picture or a local PASS cannot certify the hosted version.
CURRENT = re.compile(r'<!-- review-current: (\{[^\n]*\}) -->')
SHA = re.compile(r'[0-9a-f]{40}')
HOSTED = re.compile(r'https://(?:github\.com/(?:user-attachments/assets/|[^/]+/[^/]+/(?:assets|blob|raw)/)|'
                    r'(?:user-images|raw|private-user-images)\.githubusercontent\.com/)[^\s<>"\)]+')
REFRESH = '/sk:ship-update-pr'


def body_digest(body):
    return hashlib.sha256(CURRENT.sub('', body).strip().encode()).hexdigest()


def epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()


def ask_fingerprint(session, stamp, text):
    """Keep native ask identity without publishing private words or session identifiers."""
    return hashlib.sha256(json.dumps([session, stamp, text], separators=(',', ':')).encode()).hexdigest()


def relevant_asks(root, repo, number=None):
    """Read exact PR bindings in existing ledgers. Never let another repo's #N invalidate this PR."""
    import decision_ledger
    import obligations
    found = {}
    for source in decision_ledger.policy_roots(root, repo):
        text = obligations._ledger_text(source, strict=True)
        items, _ = obligations.store_state(source)
        bindings = {str((r.get('needs_you') or {}).get('ask_id')): str(r.get('pr'))
                    for r in items.values() if r.get('pr')}
        for stamp, session, words, ident in obligations.numbered_asks(obligations.ledger_asks(text)):
            refs = obligations.user_pr_refs(words, source, repo=repo)
            if bindings.get(ident):
                refs.add(bindings[ident])
            # A question or a merge/hold word does not change the proposed work. The latter
            # still goes through its existing decision reader; nothing here grants it.
            if (obligations.question_only(words) and not material_request(words)) or re.fullmatch(
                    r'\s*(?:merge|hold|close|wait)\s+#?\d+(?:[\s,;#\d]|and)*[.!]?\s*', words, re.I):
                continue
            key = ask_fingerprint(session, stamp, words)
            for n in refs:
                found.setdefault(n, {})[key] = dict(id=key, at=stamp)
    batch = {n: list(asks.values()) for n, asks in found.items()}
    return batch.get(str(number), []) if number is not None else batch


def material_request(words):
    """A proposed change phrased as a question is still work; ordinary status questions are not."""
    return bool(re.search(r'(?i)\bproactiv\w*\b|\b(?:can|could|would)\s+you\s+(?:add|remove|replace|change|move|make|include|rename|fix|update|hide|display)\b|'
                          r'\b(?:should|could|would|what about)\b[^.!?\n]{0,120}\b(?:button|note|copy|label|screen|add|remove|replace|change|move|show|tell|include|rename|fix|update|hide|display)\b', words))


def invalidate_after_read(root, repo, prs, read_at):
    """A new exact-scope change invalidates cached readiness without a network read."""
    try:
        batch = relevant_asks(root, repo)
        for pull in prs:
            if any(a['at'] > epoch(read_at) for a in batch.get(str(pull['number']), [])):
                pull['reviewCurrent'] = ['a relevant requested change arrived after the last PR read']
                pull['reviewRefresh'] = True
    except Exception:
        for pull in prs:
            pull['reviewCurrent'] = ['newer relevant asks could not be read']
            pull['reviewRefresh'] = False
    return prs


def ask_generation(root, repo):
    import decision_ledger
    import obligations
    import record_sync
    rows = []
    for source in decision_ledger.policy_roots(root, repo):
        # A cache hit still refreshes first: it may replace the shared buffer now.
        record_sync.fresh(source)
        try:
            store = record_sync.mark(source, 'obligations')
        except FileNotFoundError:
            store = None  # an unrelated checkout need not have any work rows
        if why := record_sync.old(source):
            raise OSError(why)
        path = obligations.ledger_path(source)
        try:
            stat = path.stat()
            ledger = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            ledger = None
        rows.append((str(source), str(path), ledger, store))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def capture_heads(body, kind):
    """Capture statements, never a section target, test SHA or a nearby unrelated commit."""
    words = r'screenshots?|pictures?|stills?' if kind == 'pictures' else r'videos?|recordings?|walkthroughs?'
    plain = re.sub(r'https?://\S+', '', body)
    found = set()
    for sentence in re.split(r'[.!?\n]', plain):
        if sentence.lstrip().startswith('#') or re.search(r'\bbefore\b', sentence, re.I):
            continue
        if re.search(r'\b(?:' + words + r')\b', sentence, re.I) and re.search(
                r'\b(?:re)?captur\w*|\brecord(?:ed|ing)\b|\bran\s+(?:on|at|from)\b|\bshot\s+(?:on|at|from)\b', sentence, re.I):
            found.update(re.findall(r'\b[0-9a-f]{7,40}\b', sentence))
    return found


def reuse_proof(body):
    """Plain prose can describe reuse; tree equality remains independently mandatory."""
    return (bool(re.search(r'(?is)\b(?:web|site|app|visible|runtime)\b[^.!?]{0,180}\bunchanged\b', body))
            and bool(re.search(r'(?is)\bdependenc\w*\b[^.!?]{0,100}\bunchanged\b', body))
            and bool(re.search(r'(?is)\bfixture\w*\b[^.!?]{0,180}\b(?:byte.identical|identical|unchanged)\b', body)))


CAPTURE_INPUT = re.compile(r'fixture|seed|mock|snapshot|lock|package|dependenc|config|asset', re.I)


def test_only_path(path):
    """Test names/locations only; fixtures, mocks and other runtime inputs remain in scope."""
    if re.search(r'[._-](?:test|spec)\.[^/]+$|(?:^|/)test_[^/]+\.py$|Tests?\.swift$', path):
        return True
    return bool(re.search(r'(?:^|/)(?:tests?|__tests__|e2e)/', path)
                and not CAPTURE_INPUT.search(path))


def visible_paths(paths, shows):
    """Use the existing project screen classifier, excluding test-only files first."""
    return [p for p in paths if not test_only_path(p) and shows(p)]


class CaptureComparison:
    """Shared hosted direct-tree comparison. Local-only captures cannot certify a PR.

    Hosted compare is usable only when its merge base is the actual capture commit.
    Unknown runtime stays in scope; no declared path list can hide a sibling change.
    """
    def __init__(self, root, repo, route, shows, body):
        self.root, self.repo, self.route, self.shows = root, repo, route, shows
        self.reuse = reuse_proof(body)
        self.cache = {}
        self.resolved = {}
        self.problem = ''

    def changes(self, old, new):
        key = (old, new)
        if key in self.cache:
            return self.cache[key]
        if not re.fullmatch(r'[0-9a-f]{7,40}', old) or not SHA.fullmatch(new):
            raise ValueError('invalid SHA')
        if self.route is None:
            raise ValueError('comparison unavailable')
        diff = self.route(['api', f'repos/{self.repo}/compare/{old}...{new}'])
        base = (diff.get('base_commit') or {}).get('sha', '')
        merge_base = (diff.get('merge_base_commit') or {}).get('sha', '')
        target = (diff.get('commits') or [{}])[-1].get('sha')
        if (not SHA.fullmatch(base) or not base.startswith(old) or merge_base != base
                or diff.get('status') not in ('ahead', 'identical')
                or (diff['status'] == 'identical' and base != new)
                or (diff['status'] == 'ahead' and target != new)
                or diff.get('truncated') or not isinstance(diff.get('files'), list)
                or len(diff['files']) >= 300):
            raise ValueError('comparison incomplete or not direct')
        result = []
        for item in diff['files']:
            result.append(item['filename'])
            if item.get('previous_filename'):
                result.append(item['previous_filename'])
        if not all(isinstance(p, str) and p for p in result):
            raise ValueError('unknown changed path')
        self.resolved[old] = base
        self.cache[key] = result
        return result

    def __call__(self, old, new, paths):
        self.problem = ''
        try:
            changed_paths = self.changes(old, new)
            # Every visible tree is included, including unchanged siblings absent from
            # the PR diff. Other source, dependencies, config and fixtures stay in scope.
            visible = visible_paths(paths, self.shows)
            roots = set()
            for path in visible:
                parts = path.split('/')
                at = next((i for i, part in enumerate(parts[:-1]) if part in
                           ('web', 'site', 'client', 'frontend', 'app', 'src', 'ui', 'public', 'assets',
                            'locale', 'locales', 'i18n', 'ui-text')), None)
                # A selected content tree is not its service ancestor. For other
                # selected files retain their siblings, never infer a whole top-level tree.
                root = parts[:at+1] if at is not None else parts[:-1]
                if root:
                    roots.add('/'.join(root) + '/')
            def included(path):
                if test_only_path(path):
                    return False
                if any(path.startswith(r) for r in roots) or self.shows(path):
                    return True
                if path in paths or any(path.startswith(p.rstrip('/') + '/') for p in paths):
                    return True
                if CAPTURE_INPUT.search(path):
                    return True
                if path.lower().endswith('.sql'):
                    return True
                if self.reuse and re.search(r'(?:^|/)(?:server|backend|functions|api)/', path):
                    return False
                return True
            changed = sorted(p for p in changed_paths if included(p))
            if changed:
                self.problem = 'runtime tree changed: ' + ', '.join(changed[:5])
                return False
            return True
        except Exception:
            self.problem = (f'cannot compare capture {old} to {new} on GitHub; '
                            'retake this media kind on a known pushed commit and retain its actual capture SHA')
            return False


def plain_media_review(body, head, asks, files, equivalent):
    import overview
    shots = overview.shots_of(body)
    bad = []
    sections = re.split(r'(?m)^(?=## )', body)
    for kind, title in [('pictures', 'screenshot|picture'), ('video', 'verification run|video')]:
        own = shots[kind]['names'][0]
        if not shots[kind]['found'] or not any(head.startswith(n) for n in own):
            bad.append('hosted ' + kind + ' do not identify the proposed version')
        if not asks:
            continue  # preserve existing evidence requirements until a relevant ask
        section = '\n'.join(s for s in sections if re.match(r'## .*(' + title + ')', s, re.I))
        hosted_kind = (any(HOSTED.fullmatch(m[2] or m[3]) for m in overview.PICTURE.finditer(section))
                       if kind == 'pictures' else any(HOSTED.fullmatch(m[0].strip())
                           for m in overview.VIDEO.finditer(section)) or any(
                           HOSTED.fullmatch(url) for url in re.findall(
                               r'<video\b[^>]*\bsrc=["\x27](https://[^"\x27]+)', section, re.I)))
        if not hosted_kind:
            bad.append('no hosted ' + kind + ' attachment in its evidence section')
        captures = capture_heads(body, kind)
        if len(captures) != 1:
            bad.append(kind + ' need one unambiguous actual capture SHA in prose')
            continue
        capture = next(iter(captures))
        # Even a prefix of the target is resolved through Git, not assumed equal.
        same = capture == head or equivalent(capture, head, files)
        if not same:
            bad.append(kind + ' capture ' + capture + ': ' +
                       (getattr(equivalent, 'problem', '') or 'runtime equality is unverified'))
        resolved = getattr(equivalent, 'resolved', {})
        at_target = capture == head or isinstance(resolved, dict) and resolved.get(capture) == head
        if not at_target and not reuse_proof(body):
            bad.append(kind + ' capture ' + capture + ' needs explicit unchanged source, dependencies and fixture reuse evidence')
    return bad


def body_edit_time(pull):
    """GraphQL body provenance. updatedAt also moves on comments and is ineligible."""
    if 'lastEditedAt' not in pull:
        return None
    stamp = pull.get('createdAt') if pull['lastEditedAt'] is None else pull['lastEditedAt']
    try:
        value = epoch(stamp) if stamp is not None else 0
        return value if 0 < value < float('inf') else None
    except (ValueError, TypeError, OverflowError):
        return None


def read_body_edit(route, repo, number, pull):
    """Bind the targeted body-edit read to the exact REST body and pushed head."""
    owner, name = repo.split('/')
    query = ('query {viewer{login} repository(owner:%s,name:%s){nameWithOwner '
             'pullRequest(number:%d){number body headRefOid createdAt lastEditedAt}}}') % (
                 json.dumps(owner), json.dumps(name), int(number))
    response = route.graphql(query, verify_viewer=True)
    if response.get('errors'):
        raise ValueError('body provenance unread')
    source = response['data']['repository']
    fact = source['pullRequest']
    if (source['nameWithOwner'].casefold() != repo.casefold() or fact['number'] != int(number)
            or fact['body'] != pull.get('body') or fact['headRefOid'] != pull['head']['sha']
            or 'lastEditedAt' not in fact or 'createdAt' not in fact):
        raise ValueError('body provenance differs from the PR read')
    pull.update(lastEditedAt=fact['lastEditedAt'], createdAt=fact['createdAt'])


def current_review(pull, proposed, asks, files, equivalent=lambda old, new, paths: False, now=None):
    """Pure readiness verdict over a provider read, not a local proposed body.

    Media records retain capture head/time and runtime paths. Reuse needs equality of that
    complete scope at both commits. An ask is covered by a receipt only after its timestamp,
    with a concrete point in the hosted description. Nonvisual work owes no capture.
    """
    now = time.time() if now is None else now
    head = pull.get('headRefOid') or (pull.get('head') or {}).get('sha') or ''
    body = pull.get('body') or ''
    bad = []
    if not SHA.fullmatch(proposed or '') or proposed != head:
        return ['proposed version is not the pushed PR head']
    marks = CURRENT.findall(body)
    if not marks:
        # Existing PRs keep their established section/head evidence. A new marker is not
        # a rollout gate, especially for work with no visible result.
        named = re.search(r'(?im)^##[^\n]*Test matrix[^\n]*\bhead\W{0,3}([0-9a-f]{7,40})', body)
        if not named or not head.startswith(named[1]):
            bad.append('hosted description names another version or no version')
        if asks:
            edited = body_edit_time(pull)
            if edited is None:
                bad.append('hosted description edit time is unverified')
            elif edited < max(a['at'] for a in asks):
                bad.append('hosted description predates a relevant follow-up ask')
        if files:
            bad.extend(plain_media_review(body, head, asks, files, equivalent))
        return bad
    try:
        if len(marks) != 1:
            raise ValueError('one receipt required')
        receipt = json.loads(marks[0])
        reviewed = epoch(receipt['at'])
        if receipt['head'] != head or receipt['body_sha256'] != body_digest(body):
            bad.append('hosted description receipt describes another version')
        if not 0 < reviewed <= now + 60:
            bad.append('description review time is invalid')
        coverage = receipt.get('asks', {})
        for ask in asks:
            point = coverage.get(ask['id'], '')
            if reviewed < ask['at'] or not isinstance(point, str) or len(point.strip()) < 12 or point not in CURRENT.sub('', body):
                bad.append('description does not cover a relevant follow-up ask')
        visible = set(files)
        media = receipt.get('media') or []
        if visible:
            for kind in ('pictures', 'video'):
                points = [p for p in media if p.get('kind') == kind]
                if not points:
                    bad.append('no hosted ' + kind + ' for the proposed changes')
                covered = set()
                for point in points:
                    url, capture = point.get('url', ''), point.get('head', '')
                    paths = point.get('paths') or []
                    if (not HOSTED.fullmatch(url) or url not in CURRENT.sub('', body)
                            or not SHA.fullmatch(capture) or not paths or not all(isinstance(p, str) and p for p in paths)):
                        bad.append(kind + ' are local, absent from the body, or have no capture scope')
                        continue
                    captured = epoch(point.get('at'))
                    checked = epoch(point.get('checked_at'))
                    if not 0 < captured <= checked <= reviewed:
                        bad.append(kind + ' capture/render times are invalid')
                    if checked < max((a['at'] for a in asks), default=0):
                        bad.append(kind + ' were not rechecked after the relevant ask')
                    # This includes fixture/runtime files, not merely the image's caption.
                    same = capture == head or equivalent(capture, head, paths)
                    if not same:
                        bad.append(kind + ' capture ' + capture + ' show superseded source; refresh changed points. ' +
                                   getattr(equivalent, 'problem', ''))
                    if captured < max((a['at'] for a in asks), default=0) and not (
                            point.get('reuse') and same and len(str(point['reuse']).strip()) >= 12):
                        bad.append(kind + ' predate the ask without unchanged-point reuse proof')
                    covered.update(paths)
                if not visible <= covered:
                    bad.append(kind + ' omit a changed visible surface')
        elif len(str(receipt.get('nonvisual') or '').split()) < 3:
            bad.append('nonvisual changes need their no-visible-change reason')
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        bad.append('hosted review-current receipt is missing or malformed')
    return list(dict.fromkeys(bad))


def observe_current(root, repo, number, proposed='', *, route=None, deadline=None, asks=None):
    """Read the pushed head, complete changed-file list, hosted body and native asks afresh.

    No local cache can turn a failed or incomplete read into readiness. The shared read
    route resolves the boundary and verifies the account before any GitHub request.
    """
    try:
        import guarded_rollback
        import overview
        route = route or guarded_rollback.github(root, 'github.read', deadline=deadline or time.monotonic()+25)
        pull = route(['api', f'repos/{repo}/pulls/{int(number)}'])
        if pull.get('state') != 'open' or pull.get('number') != int(number):
            return ['PR is not open']
        head = (pull.get('head') or {}).get('sha') or ''
        changed, page = [], 1
        while True:
            batch = route(['api', f'repos/{repo}/pulls/{int(number)}/files?per_page=100&page={page}'])
            if not isinstance(batch, list):
                raise ValueError('files unread')
            changed += [f['filename'] for f in batch]
            if len(batch) < 100:
                break
            page += 1
            if page > 30:
                raise ValueError('file list truncated')
        shows = overview.screen_rule(repo)
        visible = visible_paths(changed, shows)
        asks = relevant_asks(root, repo, number) if asks is None else asks
        if asks and not CURRENT.search(pull.get('body') or '') and 'lastEditedAt' not in pull:
            read_body_edit(route, repo, number, pull)
        equal = CaptureComparison(root, repo, route, shows, pull.get('body') or '')
        bad = current_review(pull, proposed, asks, visible, equal)
        # A concurrent push or body edit invalidates the complete observation.
        again = route(['api', f'repos/{repo}/pulls/{int(number)}'])
        if (again.get('head') or {}).get('sha') != head or again.get('body') != pull.get('body'):
            bad.append('PR changed during the readiness read')
        return bad
    except Exception:
        return ['current hosted version or relevant asks could not be read']


def refresh_reason(rows):
    return 'Review publication: ' + '; '.join(rows) + '. Run ' + REFRESH + ' on this PR before calling it ready'


def readiness_claims(text, repo):
    """Exact positive PR clauses only: quotes, examples, negation and another repo are data."""
    import obligations
    # Keep reply words inside inline backticks. Only fenced examples and quotations
    # disappear; `reply merge 42` is a real handback, not a shell-code example.
    plain = re.sub(r'(?ms)^\s*(`{3,}|~{3,})[^\n]*\n.*?^\s*\1\s*$', '', text)
    plain = re.sub(r'(?m)^\s*>.*$', '', plain)
    plain = re.sub(r'"[^"\n]*"|“[^”\n]*”', '', plain)
    claims = {}
    for line in plain.splitlines():
        for clause in re.split(r';|(?<=[.!?])\s+', line):
            if re.search(r'(?i)^\s*(?:example|synthetic|replay|fixture|if|when|once|until)\b', clause):
                continue
            if re.search(r"(?i)\b(?:not|never|isn't|aren't|wasn't|weren't|no longer)\s+(?:yet\s+)?ready\b|\bnot ready\b", clause):
                continue
            if re.search(r"(?i)\b(?:cannot|can't|won't|do not|don't|not)\s+(?:call|calling|mark|declare|say)\b[^.\n]{0,80}\bready\b", clause):
                continue
            if not re.search(r'(?i)\bready\s*[:*` -]*\s*(?:(?:merge|queue|PR)\s*)?#\d+|'
                             r'(?:#\d+|/pull/\d+)\W{0,5}(?:(?:is|stands?)\s+)?ready\b|'
                             r'\breply\s+[`*]*merge\s+#?\d+|\bsay\s+[`*]*merge\s+#?\d+', clause):
                continue
            refs = obligations.user_pr_refs(clause, '.', repo=repo)
            if not refs:
                refs = set(re.findall(r'(?i)\bmerge\s+#?(\d+)\b', clause))
            for n in refs:
                claims[n] = obligations.head_of(clause, n) or claims.get(n, '')
    return claims


def claim_problem(root, text, observe=observe_current):
    """Pre-send handbacks and direct reports; never mistakes a foreign PR for this repo's. Stop stays silent."""
    import monitoring_only
    if not re.search(r'(?i)\bready\b|\b(?:reply|say)\b.*\bmerge\b', text):
        return ''
    repo = monitoring_only.origin_slug(root)
    if not repo:
        return ''
    failures = []
    deadline = time.monotonic() + 4  # the entire handback, not four seconds per PR
    claims = readiness_claims(text, repo)
    batch = None
    if any(claims.values()) and observe is observe_current:
        try:
            batch = relevant_asks(root, repo)
        except Exception:
            return 'Relevant asks could not be read; current PR readiness is unverified'
    for number, head in claims.items():
        if not head:
            rows = ['proposed version was not identified; read the owning worker head, not only the hosted head']
        elif observe is observe_current:
            rows = observe(root, repo, number, head, deadline=deadline, asks=batch.get(number, []))
        else:
            rows = observe(root, repo, number, head)
        if rows:
            failures.append(f'#{number}: ' + refresh_reason(rows))
    return '\n'.join(failures)


def annotate(root, repo, prs, route=None):
    """The reviewCurrent emitter for live inventory and persisted overview facts.

    Uses the inventory's complete provider file connection. Reuse that needs a compare
    stays unverified here until the bounded live read, never green on a missing field.
    """
    import overview
    shows = overview.screen_rule(repo)
    pending = [p for p in prs if p.get('state') == 'OPEN' and ('_review_body' in p or 'body' in p)]
    if not pending:
        return prs  # queue -> stored overview carries the same observation, not a second full-store read
    try:
        batch = relevant_asks(root, repo)
    except Exception:
        batch = None
    for pull in prs:
        if pull not in pending:
            continue
        body = pull.pop('_review_body', pull.get('body', ''))
        if pull.get('state') != 'OPEN':
            continue
        connection = pull.get('files') or {}
        if 'nodes' not in connection or connection.get('pageInfo', {}).get('hasNextPage'):
            pull['reviewCurrent'] = ['changed surface scope is incomplete; run the hosted review check']
            pull['reviewRefresh'] = False
            continue
        try:
            files = visible_paths([f['path'] for f in connection['nodes']], shows)
            if batch is None:
                raise ValueError('asks unread')
            asks = batch.get(str(pull['number']), [])
            source = dict(pull, body=body)
            same = CaptureComparison(root, repo, route, shows, body)
            pull['reviewCurrent'] = current_review(source, pull['headRefOid'], asks, files, same)
            pull['reviewRefresh'] = bool(pull['reviewCurrent']) and any(
                'cannot compare capture ' not in reason and 'runtime equality is unverified' not in reason
                and 'description edit time is unverified' not in reason
                for reason in pull['reviewCurrent'])
        except Exception:
            pull['reviewCurrent'] = ['relevant ask or publication evidence unread']
            pull['reviewRefresh'] = False
    return prs


def prepare_body(body, head, asks, proof, now=None):
    """Build a local proposed publication receipt. This never posts or certifies readiness."""
    if not SHA.fullmatch(head or ''):
        raise ValueError('use the full pushed head')
    record = dict(head=head, at=time.time() if now is None else now,
                  body_sha256=body_digest(body), asks=proof.get('asks', {}),
                  media=proof.get('media', []), nonvisual=proof.get('nonvisual', ''))
    missing = [a['id'] for a in asks if a['id'] not in record['asks']]
    if missing:
        raise ValueError('proof needs a hosted description point for each current ask: ' + ', '.join(missing))
    return CURRENT.sub('', body).rstrip() + '\n\n<!-- review-current: ' + json.dumps(record, separators=(',', ':')) + ' -->\n'


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Read the hosted review version, or prepare its local body receipt')
    parser.add_argument('command', choices=('check', 'prepare', 'asks'))
    parser.add_argument('--root', default='.')
    parser.add_argument('--repo', required=True)
    parser.add_argument('--pr', required=True, type=int)
    parser.add_argument('--head', default='')
    parser.add_argument('--body', type=Path)
    parser.add_argument('--proof', type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', args.repo):
        parser.error('--repo must be owner/name')
    import monitoring_only
    if monitoring_only.origin_slug(args.root).casefold() != args.repo.casefold():
        parser.error('checkout and PR repository differ')
    if args.command == 'check':
        if not args.head:
            parser.error('check needs --head: the proposed version, not a default to the hosted version')
        rows = observe_current(args.root, args.repo, args.pr, args.head)
        print(refresh_reason(rows) if rows else 'Hosted review version is current')
        return int(bool(rows))
    asks = relevant_asks(args.root, args.repo, args.pr)
    if args.command == 'asks':
        print(json.dumps(asks))
        return 0
    if not args.body or not args.proof:
        parser.error('prepare needs --body and --proof')
    text = prepare_body(args.body.read_text(), args.head, asks, json.loads(args.proof.read_text()))
    args.body.write_text(text)
    print('Local body prepared; publish through the existing PR update route, then check the hosted PR')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
