#!/usr/bin/env python3
"""Scan a PR on one of Simon's own PUBLIC tooling repos before it merges with no ask, and record the scanned head.

Repos kept like the config are read from the private file identity.local.json, under keptLikeConfig.
A PR on a listed repo merges under the standing authority in references/git-pr-deploy.md § Stated merges
only once this scan has passed on its exact head sha. It runs, in a clone of the repo:
  - the repo's own tests on that head, in a throwaway detached worktree: every tracked *.test.py with python3
    and every tracked *.test.mjs with node --test (a failing or timed-out file is a hold);
  - dotfiles/secret-scan.sh --range <base>..<head>: gitleaks and the identity guard (Simon's emails, work org,
    cloud projects, logins, from the untracked identity overlay);
  - the private strings that overlay does not hold: this machine's home path and hostname, every machine name
    and ssh host in the machine registry, and private or Tailscale IPv4 addresses;
  - every changed image (png, jpg, gif, webp, svg): its bytes and its metadata (EXIF, PNG text chunks) for the
    same strings. What an image SHOWS is not read here: the capture scripts use neutral stand-in names.

  public_repo_scan.py --repo <owner/name> --pr <N> [--clone <path>]
      exit 0 and record {repo, pr, head, result: pass} when clean; exit 1 naming each hit (the PR is held).
  public_repo_scan.py passed --repo <owner/name> --head <sha>
      exit 0 when that head has a recorded pass (the recorded-head lookup)
  public_repo_scan.py merge --repo <owner/name> --pr <N> --clone <path>
      require private policy, an own PR, no native hold, the existing exact-head gate and a fresh scan, then pinned merge
"""
import argparse
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

def system_home():
    """The OS account home, unaffected by command-prefix environment variables."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


CODE = Path(__file__).resolve().parent.parent  # this config checkout: the secret scan
AGENTS = system_home() / ".agents"
RECORD = AGENTS / "state" / "public-repo-scan.jsonl"
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
PRIVATE_IP = re.compile(rb"\b(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b"
                        rb"|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")


def run(args, cwd=None, **kw):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, **kw)


def kept_repos(repo=None):
    """The private, literal owner/repo allowlist. Missing or invalid data grants nothing."""
    path = system_home() / ".agents" / "identity.local.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise ValueError("keptLikeConfig policy missing: identity.local.json is absent") from error
    except (OSError, ValueError) as error:
        raise ValueError("keptLikeConfig policy malformed or unreadable") from error
    if not isinstance(data, dict):
        raise ValueError("keptLikeConfig policy malformed: identity must be a JSON object")
    if "keptLikeConfig" not in data:
        raise ValueError("keptLikeConfig policy missing")
    values = data["keptLikeConfig"]
    if not isinstance(values, list):
        raise ValueError("keptLikeConfig policy must be a list of strings")
    if not values:
        raise ValueError("keptLikeConfig policy empty")
    for value in values:
        if not isinstance(value, str):
            raise ValueError("keptLikeConfig policy entries must be strings")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", value) or value.endswith(".git"):
            raise ValueError("keptLikeConfig policy entries must be exact owner/repo names, without .git")
    work = data.get("workOrgMatch", "")
    if not isinstance(work, str):
        raise ValueError("keptLikeConfig policy malformed: workOrgMatch must be a string")
    if repo and work and work.casefold() in ("https://github.com/" + repo).casefold():
        raise ValueError("keptLikeConfig policy cannot authorize a work repository")
    return values


def require_repo(repo):
    if repo not in kept_repos(repo):
        raise ValueError("repository not exactly in keptLikeConfig policy")


def checked(args, cwd=None):
    result = run(args, cwd=cwd)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "command failed").strip())
    return result.stdout.strip()


def current_session(clone, sid=None):
    """Find this session through the native transcript readers, never a supplied transcript path."""
    import human_record
    import session_learning
    sid = sid if sid is not None else os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
    try:
        if str(uuid.UUID(sid)) != sid:
            raise ValueError("invalid session id")
    except ValueError as error:
        raise RuntimeError("native session unknown; run from the active agent session") from error
    path = human_record.transcript_for(sid, "")
    if not path:
        matches = session_learning.transcripts(sid)
        if len(matches) != 1:
            raise RuntimeError("native session transcript unknown or ambiguous")
        path = str(matches[0][1])
    target = Path(path)
    codex = system_home() / ".codex" / "sessions"
    if (codex in target.parents and target.name.startswith("rollout-") and target.name.endswith(sid + ".jsonl")
            and target.is_file() and target.resolve(strict=True) == target):
        return {"session_id": sid, "transcript_path": str(target)}
    try:
        human_record._standing_path(path, sid, clone)
    except (OSError, ValueError, RuntimeError) as error:
        raise RuntimeError("native session transcript is not in its verified store") from error
    return {"session_id": sid, "transcript_path": path}


def native_hold(clone, repo, pr, read_cache=None):
    """Use the real account's journal key home, not a command-prefix override."""
    before = os.environ.get("DECISION_LEDGER_HOME")
    os.environ["DECISION_LEDGER_HOME"] = str(system_home() / ".agents" / "state")
    try:
        _native_hold(clone, repo, pr, read_cache)
    finally:
        if before is None:
            os.environ.pop("DECISION_LEDGER_HOME", None)
        else:
            os.environ["DECISION_LEDGER_HOME"] = before


def native_events(payload, clone, read_cache, *, native_text=False, same_project=True, terminal=""):
    """Reuse bounded native page cursors within one merge; never cache source verification."""
    import human_record
    key = (payload["transcript_path"], payload["session_id"], str(clone), native_text, same_project, terminal)
    saved = read_cache.setdefault(key, {"events": [], "cursor": {}})
    while True:
        before = saved["cursor"]
        batch, cursor = human_record.standing_page(payload["transcript_path"], payload["session_id"], clone, terminal,
            cursor=before, native_text=native_text, same_project=same_project)
        if not cursor:
            saved.update(events=[], cursor={})
            break
        if before and (cursor.get("identity") != before.get("identity") or cursor["offset"] < before["offset"]):
            saved["events"] = []
        saved["events"].extend(batch)
        saved["cursor"] = cursor
        if cursor["offset"] >= cursor["size"] or cursor["offset"] == before.get("offset"):
            break
    return saved["events"]


def queued_holds(payload, read_cache):
    """Running Claude enqueue rows are hold candidates, never releases."""
    import decision_ledger
    path, sid = Path(payload["transcript_path"]), payload["session_id"]
    key = ("queued-holds", str(path), sid)
    saved = read_cache.setdefault(key, {"offset": 0, "identity": None, "messages": []})
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        identity = (stat.st_dev, stat.st_ino)
        if saved["identity"] != identity or stat.st_size < saved["offset"]:
            saved.update(offset=0, identity=identity, messages=[])
        stream.seek(saved["offset"])
        while True:
            start = stream.tell()
            raw = stream.readline()
            if not raw or not raw.endswith(b"\n"):
                saved["offset"] = start
                break
            if b"queue-operation" not in raw:
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if (isinstance(row, dict) and row.get("type") == "queue-operation" and row.get("operation") == "enqueue"
                    and row.get("sessionId") == sid and isinstance(row.get("content"), str)):
                text = decision_ledger.typed_only(row["content"])
                if text:
                    saved["messages"].append({"quote": text, "ts": row.get("timestamp"), "release_eligible": False})
    return saved["messages"]


def session_messages(payload, clone, roots, running=False, read_cache=None):
    """Broad running Claude holds, strictly verified releases; other sessions retain repository scope."""
    import human_record
    read_cache = {} if read_cache is None else read_cache
    path, sid = Path(payload["transcript_path"]), payload["session_id"]
    try:
        with path.open(encoding="utf-8") as stream:
            first = json.loads(next((line for line in stream if line.strip()), ""))
            if not isinstance(first, dict):
                raise ValueError("malformed native transcript")
            if first.get("type") == "session_meta":
                meta = first.get("payload") or {}
                if meta.get("id") != sid:
                    raise ValueError("native transcript session identity differs")
                cwd, scopes = meta.get("cwd"), {}
                for line in stream:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    body = row.get("payload") or {}
                    if row.get("type") == "turn_context":
                        cwd = body.get("cwd")
                    if row.get("type") == "response_item" and body.get("type") == "message" and body.get("role") == "user":
                        stamp = str(row.get("timestamp") or "")
                        scopes[stamp] = scopes.get(stamp, True) and bool(cwd and Path(cwd).resolve() in roots)
                return [{"quote": text, "ts": stamp, "transcript": str(path),
                         "release_eligible": meta.get("source") == "cli" and index > 0}
                        for index, (text, stamp) in enumerate(human_record._typed_stamped(str(path)))
                        if running or scopes.get(stamp)]
            if first.get("type") == "response_item":
                raise ValueError("native Codex session metadata is missing")
        # The existing typed index reads only appended input and applies no cwd scope. Its broad words veto only.
        holds = [{"quote": text, "ts": stamp, "release_eligible": False}
                 for text, stamp in human_record._typed_stamped(str(path), programs=True)] if running else []
        if running:
            holds.extend(queued_holds(payload, read_cache))
        events = native_events(payload, clone, read_cache, native_text=True, same_project=not running,
                               terminal=os.environ.get("HC_TERMINAL_ID", "") if running else "")
        return holds + [{"quote": event["message"], "ts": event["ts"], "transcript": str(path),
                         "release_eligible": event.get("eligible_for_grant", False)} for event in events
                if human_record.verify_standing_event(event, clone, allow_first=True,
                                                     native_text=True, same_project=not running)]
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise RuntimeError("native session transcript unreadable: " + sid) from error


def repo_sessions(roots):
    """Discover other native sessions from fixed account stores, independent of session-id prefixes."""
    import boundaries
    home = system_home()
    homes = {home / ".claude"}
    identity = boundaries.identity(home / ".agents" / "identity.local.json")
    for profile in boundaries.profiles(identity).values():
        value = profile["logins"].get("claude")
        if isinstance(value, str):
            candidate = home / value[2:] if value.startswith("~/") else Path(value)
            if candidate.parent == home and re.fullmatch(r"\.claude-[a-zA-Z0-9_-]+", candidate.name):
                homes.add(candidate)
    for native in homes:
        for root in roots:
            project = re.sub(r"[^A-Za-z0-9]", "-", str(root))
            for path in (native / "projects" / project).glob("*.jsonl"):
                if path.resolve() == path and path.is_file():
                    yield {"session_id": path.stem, "transcript_path": str(path)}
    for path in (home / ".codex" / "sessions").glob("*/*/*/rollout-*.jsonl"):
        if path.resolve() != path or not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                first = json.loads(stream.readline())
            meta = first.get("payload") or {}
            # The per-turn reader scopes words even if this session later changes its cwd.
            if (first.get("type") == "session_meta" and str(uuid.UUID(meta.get("id", ""))) == meta.get("id")
                    and path.name.endswith(meta["id"] + ".jsonl")):
                yield {"session_id": meta["id"], "transcript_path": str(path)}
        except (OSError, ValueError, TypeError, AttributeError):
            continue  # An unrelated unreadable session grants no release.


def hold_release(text, repo, pr, transcript="", at=None):
    """One release predicate for journal and current-session holds. Call only on native user words."""
    import decision_ledger
    typed = decision_ledger._typed()
    text = typed.own_text(text)
    refs = re.findall(r"github\.com/([\w.-]+/[\w.-]+)/pull/\d+|([\w.-]+/[\w.-]+)#\d+|"
                      r"(?:--repo|-R|\brepository|\brepo|\bin)\s+([\w.-]+/[\w.-]+)(?![\w./*-])", text, re.I)
    if any(ref.casefold().removesuffix(".git") != repo.casefold() for group in refs for ref in group if ref):
        return False
    if typed.holds(text, pr):
        return False
    if not typed.explicit_order(text, pr):
        return False
    import agent_sends
    return not agent_sends.not_his(text, transcript, at=at)


def unreleased_hold(holds, messages, repo, pr):
    """No age limit: only a strictly later native user release clears an applicable hold."""
    import decision_ledger
    typed = decision_ledger._typed()
    releases = {}
    def released(message, at):
        key = id(message)
        if key not in releases:
            releases[key] = hold_release(message["quote"], repo, pr, message.get("transcript", ""), at.timestamp())
        return releases[key]
    for hold in holds:
        if hold.get("policy_veto"):
            return hold
        quote = str(hold.get("quote") or "")
        target = str(hold.get("target") or "")
        if (target and target != pr or not target and (not typed.holds(quote, pr)
                or not typed._hold_scope_covers(quote, set(), pr))):
            continue
        at = decision_ledger._instant(hold.get("ts"))
        if not at or not any((later := decision_ledger._instant(message.get("ts"))) and later > at
                             and message.get("release_eligible", False)
                             and released(message, later) for message in messages):
            return hold
    return None


def _native_hold(clone, repo, pr, read_cache=None):
    """Read existing signed vetoes and native user controls; never create a merge order or a release."""
    import decision_ledger
    read_cache = {} if read_cache is None else read_cache
    ids = list(dict.fromkeys(os.environ.get(name) for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")
                             if os.environ.get(name)))
    payloads = [current_session(clone, sid) for sid in ids] if len(ids) > 1 else [current_session(clone)]
    state = decision_ledger.policy_states(clone, repo)
    roots = {Path(root).resolve() for root in decision_ledger.policy_roots(clone, repo)}
    typed = decision_ledger._typed()
    holds = [{**row, "target": row.get("pr") or ""} for row in state.values()
             if row.get("action") in ("hold", "cancel") and (row.get("pr") == pr or
                not row.get("pr") and typed.holds(str(row.get("quote") or ""), pr))]
    for root in roots:
        holds.extend(row for row in decision_ledger.signed_rows(root, ("decision",))
                     if row.get("action") in ("hold", "cancel") and not row.get("target"))
    messages, control_cache = [], {}
    sources = {(str(row.get("transcript") or ""), str(row.get("session") or "")) for row in state.values()}
    active = {(payload["transcript_path"], payload["session_id"]) for payload in payloads}
    sources.update(active)
    for path, sid in sources:
        if path and sid:
            control_cache[path, sid] = native_events({"transcript_path": path, "session_id": sid}, clone, read_cache,
                terminal=os.environ.get("HC_TERMINAL_ID", "") if (path, sid) in active else "")
    for payload in payloads:
        control = decision_ledger.policy_native_control(payload, clone, repo, pr, state, cache=control_cache)
        if control and not control[1]:
            event = control[2]
            quote = str(event.get("matched_clause") or event.get("message") or "")
            holds.append({"quote": quote, "ts": event.get("ts"), "policy_veto":
                          not quote or decision_ledger.standing_clause(quote) or not typed.holds(quote, pr)})
        messages.extend(session_messages(payload, clone, roots, running=True, read_cache=read_cache))
    holds.extend({**message, "target": pr if typed.PR_REF_RE.search(message["quote"]) else ""}
                 for message in messages if typed.holds(message["quote"], pr))
    if not holds:
        return
    seen = {payload["transcript_path"] for payload in payloads}
    for payload in repo_sessions(roots):
        if payload["transcript_path"] in seen:
            continue
        try:
            messages.extend(session_messages(payload, clone, roots, read_cache=read_cache))
        except RuntimeError:
            pass  # Cannot clear a signed hold using an unreadable source.
    held = unreleased_hold(holds, messages, repo, pr)
    if held:
        words = " ".join(str(held.get("quote") or "original hold words unavailable").split())[:300]
        raise RuntimeError(f'explicit hold: "{words}" ({held.get("ts") or "date unknown"}); '
                           f'type "merge #{pr}" in this session, or in a session of this repository you already typed in '
                           '(a first message does not count)')


def local_gate(clone, head, branch):
    """Reuse existing gate records and the readiness verdict, including its tier ratchet."""
    import ship_evidence
    records = []
    # A session that started in the config keeps its one ledger outside every project (hooks/intent-ledger.sh, resolve).
    places = [clone / ".context" / name for name in ("intent-ledger.md", "worker-ship-evidence.md")]
    for place in places + sorted((Path.home() / ".agents/.intent-ledger").glob("*.md")):
        try:
            text = place.read_text()
        except FileNotFoundError:
            continue
        found = ship_evidence._gate_records(text)
        if found is None:
            raise RuntimeError("local gate record unreadable: unclosed evidence fence")
        records += [r for r in found if r[0] == branch]
    if not any(r[1] == head for r in records):
        raise RuntimeError("local gate record missing for this exact head")
    records.sort(key=lambda r: r[5])
    ok, reason = ship_evidence.verdict(records, head, ship_evidence.TIER_RANK)
    if not ok:
        raise RuntimeError("local gate refused: " + reason)
    return next(r[4] for r in reversed(records) if r[1] == head)


def no_ci_gate(reason, head):
    match = re.search(r"\bno CI workflows: local gate list passed at ([0-9a-f]{7,40})\b", reason or "")
    if not match or not head.startswith(match[1]):
        raise RuntimeError("no CI: the PASS record does not name the passed local gate list; run "
                           "~/.agents/hooks/intent-ledger.sh note gatelist <results-file>, then "
                           "~/.agents/hooks/intent-ledger.sh gate <branch> " + head + " PASS <tier> 'All stages ran'")


def live_gate(clone, repo, pr, head, gate_reason=None):
    checked([sys.executable, str(CODE / "bin" / "pr-landing-gate.py"), "--repo", repo, "--pr", pr], cwd=clone)
    result = run([sys.executable, str(CODE / "bin" / "pr-ci-wait.py"), "--repo", repo, "--pr", pr,
                  "--sha", head, "--once"], cwd=clone)
    # A PASS can predate an open PR, so it alone does not prove that the local gatelist ran.
    # Exit 7 requires the writer's explicit passed-gatelist clause on this exact-head record.
    if result.returncode not in (0, 7):
        raise RuntimeError("live CI refused: " + (result.stderr or result.stdout or "checks did not pass").strip())
    if result.returncode == 7:
        no_ci_gate(gate_reason, head)
    return result.returncode == 7


def pr_number(value):
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("PR must be a positive decimal number without leading zeroes")
    return value


def review_hold(clone, repo, pr):
    pages = json.loads(checked(["gh", "api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate", "--slurp"], cwd=clone))
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise RuntimeError("PR reviews are unreadable")
    latest = {}
    for review in (review for page in pages for review in page):
        if not isinstance(review, dict) or type(review.get("id")) is not int or review.get("user") is not None and not isinstance(review.get("user"), dict):
            raise RuntimeError("PR review identity is unreadable")
        who, state = (review.get("user") or {}).get("login"), review.get("state")
        if review.get("user") is None:
            if state == "CHANGES_REQUESTED":
                raise RuntimeError("PR has changes requested by an unknown reviewer")
            if state in ("APPROVED", "DISMISSED", "COMMENTED", "PENDING"):
                continue
        if not isinstance(who, str) or not who or state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED", "COMMENTED", "PENDING"):
            raise RuntimeError("PR review state is unreadable")
        # A comment or an unfinished review does not dismiss requested changes.
        if state in ("COMMENTED", "PENDING"):
            continue
        # GitHub returns reviews in chronological order across these paginated responses.
        latest[who] = state
    if "CHANGES_REQUESTED" in latest.values():
        raise RuntimeError("PR has changes requested in a reviewer's latest decision")


def merge(repo, pr, clone):
    require_repo(repo)
    pr = pr_number(pr)
    import monitoring_only
    origin = checked(["git", "remote", "get-url", "origin"], cwd=clone)
    if monitoring_only.repo_slug(origin) != repo:
        raise ValueError("clone origin does not match the exact policy repository")
    viewer = checked(["gh", "api", "user", "--jq", ".login"], cwd=clone)

    def view():
        for attempt in range(3):
            facts = json.loads(checked(["gh", "api", f"repos/{repo}/pulls/{pr}"], cwd=clone))
            if facts.get("mergeable_state") != "unknown":
                break
            if attempt < 2:
                time.sleep(2)
        if type(facts.get("number")) is not int or str(facts["number"]) != pr:
            raise ValueError("returned PR number does not match the requested PR")
        if facts.get("state") != "open":
            raise ValueError("PR is not open")
        if facts.get("draft") is not False:
            raise ValueError("PR is a draft or its draft status is unavailable")
        source = (facts.get("head") or {}).get("repo") or {}
        if source.get("full_name") != repo:
            raise ValueError("PR head is from another repository")
        if (facts.get("base") or {}).get("repo", {}).get("full_name") != repo:
            raise ValueError("PR base does not match the policy repository")
        if not viewer or (facts.get("user") or {}).get("login") != viewer:
            raise ValueError("PR author is not the signed-in account")
        if facts.get("mergeable_state") == "unknown":
            raise ValueError("PR mergeability is unknown after 3 reads, 2 seconds apart")
        if facts.get("mergeable_state") != "clean":
            raise ValueError("PR mergeability is not clean")
        read_head, read_branch = facts["head"].get("sha"), facts["head"].get("ref")
        if not isinstance(read_head, str) or not re.fullmatch(r"[0-9a-f]{40}", read_head):
            raise ValueError("PR head is unavailable or malformed")
        if not isinstance(read_branch, str) or not read_branch:
            raise ValueError("PR branch is unavailable or malformed")
        checked(["git", "check-ref-format", "--branch", read_branch], cwd=clone)
        import guarded_rollback
        label_reason = guarded_rollback.hold_label_reason(facts)
        if label_reason:
            raise RuntimeError(label_reason)
        review_hold(clone, repo, pr)
        return facts

    facts = view()
    head, branch = facts["head"].get("sha"), facts["head"].get("ref")
    read_cache = {}
    native_hold(clone, repo, pr, read_cache)
    gate_reason = local_gate(clone, head, branch)
    no_ci = live_gate(clone, repo, pr, head, gate_reason)
    scanned, problems = scan(repo, pr, clone)
    if scanned != head:
        raise RuntimeError("PR head changed during the scan")
    record(repo, pr, head, "fail" if problems else "pass", problems)
    if problems:
        raise RuntimeError("fresh scan refused: " + "; ".join(problems))
    if view()["head"]["sha"] != head:
        raise RuntimeError("PR head changed after the scan")
    require_repo(repo)
    native_hold(clone, repo, pr, read_cache)
    gate_reason = local_gate(clone, head, branch)
    if no_ci:
        no_ci_gate(gate_reason, head)
    result = run(["gh", "pr", "merge", pr, "-R", repo, "--match-head-commit", head, "--squash", "--delete-branch"], cwd=clone)
    if result.returncode:
        # gh can finish the merge and fail its subsequent branch deletion. Never retry a completed merge.
        status = json.loads(checked(["gh", "api", f"repos/{repo}/pulls/{pr}"], cwd=clone))
        if (type(status.get("number")) is int and str(status["number"]) == pr and status.get("merged") is True
                and (status.get("head") or {}).get("sha") == head):
            print(f"public-repo-scan: PR {repo}#{pr} merged; branch deletion failed: "
                  + (result.stderr or result.stdout or "cleanup was not confirmed").strip())
            return
        raise RuntimeError((result.stderr or result.stdout or "merge command failed").strip())


def private_strings():
    """Strings that must never reach a public repo beyond the identity overlay's own list."""
    found = {str(system_home()), socket.gethostname().split(".")[0]}
    try:
        registry = json.loads((system_home() / ".config" / "agents" / "machines.json").read_text())
        for m in registry.get("machines", []):
            found |= {str(m.get(k)) for k in ("name", "ssh", "herdr") if m.get(k)}
    except (OSError, ValueError):
        pass
    return sorted(s for s in found if len(s) > 4)


def hits_in(data: bytes, strings) -> list:
    low = data.lower()
    out = [s for s in strings if s.lower().encode() in low]
    out += sorted({m.group(0).decode() for m in PRIVATE_IP.finditer(data)})
    return out


def image_metadata(path: Path) -> bytes:
    """EXIF and text chunks as bytes, read with Pillow when it is installed (the bytes scan still runs without)."""
    try:
        from PIL import Image
        with Image.open(path) as img:
            parts = [str(v) for v in (img.info or {}).values()]
            parts += [str(v) for v in img.getexif().values()]
        return " ".join(parts).encode(errors="ignore")
    except Exception:  # noqa: BLE001 - an unreadable image is still byte-scanned
        return b""


def scan(repo: str, pr: str, clone: Path) -> tuple:
    view = json.loads(run(["gh", "pr", "view", pr, "--repo", repo, "--json", "headRefOid,baseRefName"]).stdout or "{}")
    head, base_ref = view.get("headRefOid", ""), view.get("baseRefName", "main")
    if not head:
        return "", ["could not read the PR"]
    run(["git", "fetch", "-q", "origin", base_ref, f"pull/{pr}/head"], cwd=clone)
    base = run(["git", "merge-base", f"origin/{base_ref}", head], cwd=clone).stdout.strip()
    if not base:
        return head, [f"could not find the merge base of {head[:12]} and origin/{base_ref}"]
    problems = []
    secret = run(["bash", str(CODE / "dotfiles" / "secret-scan.sh"), "--range", f"{base}..{head}"], cwd=clone,
                 env={**os.environ, "AGENT_IDENTITY_FILE": str(system_home() / ".agents" / "identity.local.json")})
    if secret.returncode:
        problems.append("secret scan: " + (secret.stderr.strip().splitlines() or ["blocked"])[0])
    strings = private_strings()
    diff = subprocess.run(["git", "diff", base, head], cwd=clone, capture_output=True).stdout
    added = b"\n".join(l for l in diff.splitlines() if l.startswith(b"+") and not l.startswith(b"+++"))
    problems += [f"diff: {h}" for h in hits_in(added, strings)]
    names = run(["git", "diff", "--name-only", "--diff-filter=AM", base, head], cwd=clone).stdout.split()
    for name in names:
        if not name.lower().endswith(IMAGES):
            continue
        blob = subprocess.run(["git", "show", f"{head}:{name}"], cwd=clone, capture_output=True).stdout
        tmp = Path(checked(["git", "rev-parse", "--git-path", "public-scan-image"], cwd=clone))
        if not tmp.is_absolute():
            tmp = clone / tmp
        tmp.write_bytes(blob)
        problems += [f"image {name}: {h}" for h in hits_in(blob + b" " + image_metadata(tmp), strings)]
        tmp.unlink(missing_ok=True)
    problems += repo_tests(clone, head)
    return head, problems


TEST_TIMEOUT_S = 300


def repo_tests(clone: Path, head: str) -> list:
    """The repo's own tests on `head`, run in a throwaway detached worktree so the live checkout never moves:
    one problem per failing, timed-out or unrunnable file. A repo with no test files adds none."""
    import tempfile
    problems = []
    with tempfile.TemporaryDirectory(prefix="public-scan-tests-") as tmp:
        tree = Path(tmp) / "tree"
        add = run(["git", "worktree", "add", "-q", "--detach", str(tree), head], cwd=clone)
        if add.returncode:
            return [f"tests: could not check out {head[:12]} ({(add.stderr.strip().splitlines() or ['?'])[-1]})"]
        try:
            files = run(["git", "ls-files", "*.test.py", "*.test.mjs"], cwd=tree).stdout.split()
            for name in files:
                cmd = ["python3", name] if name.endswith(".py") else ["node", "--test", name]
                try:
                    got = run(cmd, cwd=tree, timeout=TEST_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    problems.append(f"tests: {name} timed out after {TEST_TIMEOUT_S} s")
                    continue
                except OSError as exc:
                    problems.append(f"tests: {name} could not run ({exc})")
                    continue
                if got.returncode:
                    tail = (got.stderr.strip() or got.stdout.strip()).splitlines()[-1:] or ["failed"]
                    problems.append(f"tests: {name} exited {got.returncode} ({tail[0][:160]})")
        finally:
            run(["git", "worktree", "remove", "--force", str(tree)], cwd=clone)
            run(["git", "worktree", "prune"], cwd=clone)
    return problems


def record(repo, pr, head, result, problems):
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    with open(RECORD, "a", encoding="utf-8") as f:
        f.write(json.dumps({"repo": repo, "pr": pr, "head": head, "result": result,
                            "problems": problems[:20], "at": time.time()}) + "\n")


def passed(repo: str, head: str) -> bool:
    try:
        require_repo(repo)
        rows = [json.loads(line) for line in RECORD.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return False
    mine = [r for r in rows if r.get("repo") == repo and r.get("head", "").lower() == head.lower()]
    return bool(mine) and mine[-1].get("result") == "pass"


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("passed")
    p.add_argument("--repo", required=True)
    p.add_argument("--head", required=True)
    p = sub.add_parser("merge")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", required=True, type=pr_number)
    p.add_argument("--clone", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--pr")
    ap.add_argument("--clone")
    a = ap.parse_args(argv)
    try:
        require_repo(a.repo)
        if a.cmd == "merge":
            merge(a.repo, a.pr, Path(a.clone).expanduser())
            print(f"public-repo-scan: merge command completed for {a.repo}#{a.pr}")
            return 0
    except (OSError, ValueError, RuntimeError, argparse.ArgumentTypeError, subprocess.SubprocessError) as error:
        print(f"public-repo-scan: HOLD: {error}", file=sys.stderr)
        return 1
    if a.cmd == "passed":
        return 0 if passed(a.repo, a.head) else 1
    if not (a.repo and a.pr):
        ap.error("--repo and --pr are required")
    clone = Path(a.clone or Path.home() / "dev" / a.repo.split("/")[1]).expanduser()
    if not (clone / ".git").exists():
        print(f"public-repo-scan: no clone at {clone}; clone {a.repo} there or pass --clone", file=sys.stderr)
        return 2
    head, problems = scan(a.repo, a.pr, clone)
    record(a.repo, a.pr, head, "fail" if problems else "pass", problems)
    if problems:
        print(f"public-repo-scan: HOLD {a.repo}#{a.pr} at {head[:12]}:", file=sys.stderr)
        for p_ in problems:
            print(f"  - {p_}", file=sys.stderr)
        return 1
    print(f"public-repo-scan: pass {a.repo}#{a.pr} at {head[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
