#!/usr/bin/env python3
"""Home-side guarded rollback, bound to signed reads and native merge ownership.

The broker calls dispatch_result after a successful read. HARD/SRM can mitigate the session's
own merged PR. Soft, incomplete and shared signals do nothing. Reverts retain pinned-head CI,
the landing gate and the normal merge queue. This process creates no daemon or server keys.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hmac
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_ledger as dl
import transcript_index

STATE = Path(__file__).resolve().parents[1] / "state"
MERGES = STATE / "guarded-rollout-merges.jsonl"
BEFORE = STATE / "guarded-rollout-before.jsonl"
EVIDENCE = STATE / "data-requests.jsonl"
ACTIONS = STATE / "guarded-rollback-actions.jsonl"
SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_AGE = 3600
SOURCE_ADAPTERS = {"rollout-deploy-history": "github-deploy-history",
                   "rollout-provider-history": "provider-status-history"}
SOURCE_TRIGGERS = set(SOURCE_ADAPTERS) | {
    "rollout-telemetry-coverage", "rollout-config-coverage", "rollout-audit-capture",
    "rollout-telemetry-diagnostic", "rollout-config-diagnostic", "rollout-audit-diagnostic"}


def instant(value):
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def merge_command(command):
    """One literal pinned queue/merge command, without wrappers or bypass flags; a `cd <folder> &&` before it is none."""
    command = re.sub(r"^\s*cd\s+[\w./~-]+\s*&&\s*", "", command)
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if words[:3] != ["gh", "pr", "merge"] or re.search(r"[;&|`$<>\n]", command):
        return None
    number = repo = head = ""
    rest = iter(words[3:])
    for word in rest:
        if word in ("-R", "--repo", "--match-head-commit"):
            value = next(rest, "")
            if word == "--match-head-commit":
                if head:
                    return None
                head = value
            else:
                if repo:
                    return None
                repo = value[len("github.com/"):] if value.startswith("github.com/") else value
        elif word in ("--squash", "-s", "--merge", "--rebase"):
            continue
        elif word.isdecimal() and not number:
            number = word
        else:
            return None
    if number and SLUG.fullmatch(repo) and SHA.fullmatch(head):
        return dict(pr=number, repo=repo, head=head)
    return None


def deployment_command(command):
    """A native dispatch whose returned run must prove the immutable deployed commit."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if words[:3] != ["gh", "workflow", "run"] or re.search(r"[;&|`$<>\n]", command):
        return None
    workflow = repo = head = ""
    rest = iter(words[3:])
    for word in rest:
        if word in ("-R", "--repo", "--ref"):
            value = next(rest, "")
            if word == "--ref":
                if head:
                    return None
                head = value
            else:
                if repo:
                    return None
                repo = value[len("github.com/"):] if value.startswith("github.com/") else value
        elif not workflow and re.fullmatch(r"[\w.-]+\.ya?ml", word):
            workflow = word
        else:
            return None
    if workflow and SLUG.fullmatch(repo) and re.fullmatch(r"[A-Za-z0-9_.\-/]+", head) and ".." not in head:
        return dict(workflow=workflow, repo=repo, ref=head)
    return None


def native_path(path, session):
    """Accept native transcript stores, never project evidence supplied by a watcher."""
    import human_record
    try:
        p = Path(path).resolve(strict=True)
        if str(p) != str(Path(path)):
            return False
        if p.name == session + ".jsonl":
            human_record._standing_path(str(p), session, Path.home())
            return True
        home = Path.home() / ".codex" / "sessions"
        return home in p.parents and p.name.endswith(session + ".jsonl") and p.name.startswith("rollout-")
    except (OSError, ValueError, RuntimeError):
        return False


def native_merges(path):
    """Fold native executions incrementally. Assistant prose never establishes a merge."""
    def step(state, row, streams):
        msg = row.get("message") or {}
        content = msg.get("content")
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                command = str((item.get("input") or {}).get("command") or "")
                scope = merge_command(command) or deployment_command(command)
                if scope:
                    state["pending"][item.get("id")] = scope
            elif item.get("type") == "tool_result":
                ident = item.get("tool_use_id")
                scope = state["pending"].pop(ident, None)
                text = item.get("content") or ""
                if isinstance(text, list):
                    text = "\n".join(str(p.get("text") or "") for p in text if isinstance(p, dict))
                if scope and item.get("is_error") is False and not re.search(r"already (?:merged|queued|in (?:the )?merge queue)", str(text), re.I):
                    scope = dict(scope, transition=transition_output(scope, str(text)), native_at=row.get("timestamp"))
                    state["done"][ident] = scope
        item = row.get("payload") or {}
        if item.get("type") == "function_call" and item.get("name") in ("exec_command", "functions.exec_command"):
            try:
                args = json.loads(item.get("arguments") or "{}")
            except ValueError:
                args = {}
            command = str(args.get("cmd") or args.get("command") or "")
            scope = merge_command(command) or deployment_command(command)
            if scope:
                state["pending"][item.get("call_id")] = scope
        elif item.get("type") == "function_call_output":
            ident = item.get("call_id")
            scope = state["pending"].pop(ident, None)
            output = item.get("output") or ""
            try:
                success = json.loads(output).get("exit_code") == 0
            except (ValueError, TypeError, AttributeError):
                success = bool(re.search(r"Process exited with code\s+0\b", str(output)))
            if scope and success and not re.search(r"already (?:merged|queued|in (?:the )?merge queue)", str(output), re.I):
                state["done"][ident] = dict(scope, transition=transition_output(scope, str(output)), native_at=row.get("timestamp"))
        return state
    state, _ = transcript_index.fold(path, "guarded-merges", 3,
                                     lambda: {"pending": {}, "done": {}}, step,
                                     checkpoint_bytes=4 * transcript_index.CHUNK)
    return state["done"]


def transition_output(scope, output):
    if scope.get("workflow"):
        found = re.search(r"https://github\.com/" + re.escape(scope["repo"]) + r"/actions/runs/(\d+)", output)
        return found[1] if found else None
    target = re.escape(scope["repo"] + "#" + scope["pr"])
    if re.search(r"(?i)(?:squashed and |rebased and )?merged pull request " + target + r"\b", output):
        return "merged"
    if re.search(r"(?i)pull request " + target + r" will be added to the merge queue", output):
        return "queued"
    return None


def silent_success(path, ident):
    """True when this native merge command ended with exit code 0 and printed nothing. gh prints "merged" and "will be
    added to the merge queue" only to a terminal, "was already merged" and "is already queued" always
    (cli/cli pkg/cmd/pr/merge/merge.go infof and warnf), so silence is a merge or queue entry this command made."""
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if ident not in line or "tool_result" not in line and "function_call_output" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content")
            for item in content if isinstance(content, list) else []:
                if isinstance(item, dict) and item.get("type") == "tool_result" and item.get("tool_use_id") == ident:
                    text = item.get("content") or ""
                    if isinstance(text, list):
                        text = "\n".join(str(p.get("text") or "") for p in text if isinstance(p, dict))
                    return item.get("is_error") is False and str(text).strip() in ("", "(Bash completed with no output)")
            item = row.get("payload") or {}
            if item.get("type") == "function_call_output" and item.get("call_id") == ident:
                output = str(item.get("output") or "")
                try:
                    got = json.loads(output)
                    return got.get("exit_code") == 0 and not str(got.get("output") or "").strip()
                except (ValueError, AttributeError):
                    return bool(re.search(r"Process exited with code 0\b[\s\S]*?\bOutput:\s*\Z", output))
    return False


def proven_merge(row, session, repo, pr, head, merged_at):
    """True when the native transcript behind this signed row shows that its session's own command merged or queued
    exactly this head. MERGED_AT is GitHub's: a merge well before the command is not its work."""
    if (row.get("t") != "guarded-native-merge" or row.get("session_id") != session or row.get("head") != head
            or str(row.get("repo", "")).lower() != repo.lower() or row.get("pr") != pr
            or not native_path(row.get("transcript", ""), session)):
        return False
    native = native_merges(row["transcript"]).get(row.get("native_id"))
    if not isinstance(native, dict) or {k: native.get(k) for k in ("pr", "repo", "head")} != dict(pr=pr, repo=row["repo"], head=head):
        return False
    if native.get("transition") in ("merged", "queued"):
        return True
    merged_at, ran = instant(merged_at), instant(native.get("native_at"))
    before = [r for r in signed_rows(BEFORE) if all(r.get(k) == row.get(k) for k in
              ("session_id", "transcript", "native_id", "repo", "pr", "head"))]
    if merged_at and any(instant(r.get("at")) and instant(r["at"]) <= merged_at for r in before):
        return True
    return bool(merged_at and ran and merged_at >= ran - dt.timedelta(minutes=10)
                and silent_success(row["transcript"], row["native_id"]))


def merge_owner(repo, pr, pull, merge_sha, path=MERGES):
    """The session on this machine whose own native command ordered this merge, '' when none is proven. The command alone
    may only have queued it and the queue can throw it out, so PULL, GitHub's own record, must say merged at that head
    with this merge commit."""
    head, merged_at = (pull.get("head") or {}).get("sha"), pull.get("merged_at")
    if pull.get("merged") is not True or not SHA.fullmatch(str(merge_sha)) or pull.get("merge_commit_sha") != merge_sha:
        return ""
    return next((r["session_id"] for r in reversed(signed_rows(path)) if r.get("pr") == str(pr) and r.get("head") == head
                 and proven_merge(r, r.get("session_id"), repo, str(pr), head, merged_at)), "")


def owner_here(question):
    """This machine's answer to another one: {session, hold}, {} when no session here merged it. The holds he typed in
    that session are only here, so they are read here; what cannot be read is a hold."""
    repo, pr, pull = question["repo"], str(question["pr"]), question["pull"]
    session = merge_owner(repo, pr, pull, question.get("merge_sha"))
    if not session:
        return {}
    try:
        hold = rollback_hold({}, str(Path.home()), repo, pr, pull, dict(scope=dict(
            repo=repo, original_pr=int(pr), original_merge_sha=question["merge_sha"], session_id=session)))
    except Exception as exc:  # noqa: BLE001 - any unread hold state is a hold
        hold = f"the hold state of session {session} could not be read ({type(exc).__name__})"
    return dict(session=session, hold=hold)


def owner_elsewhere(root, question):
    """Ask each registered machine of this repo's boundary which of its sessions merged the PR: {session, hold, machine}.
    The records and their key stay on their machine. No answer is no proof."""
    for machine in dl.relay_machines(Path(root)):
        try:
            import machine_allocator
            done = machine_allocator.run_hc(["hc", "exec", "--on", machine, "--timeout", "40", "-i", "python3",
                                             ".agents/bin/guarded_rollback.py", "owner"], input=json.dumps(question), text=True,
                                            capture_output=True, timeout=50)
            got = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 else {}
            if got.get("session"):
                return dict(session=str(got["session"]), hold=str(got.get("hold") or ""), machine=machine)
        except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, AttributeError):
            continue
    return {}


def append_receipt(path, row):
    row = dict(row)
    row["sig"] = dl._sig(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as stream:
        stream.write(json.dumps(row) + "\n")




def signed_rows(path):
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
            if hmac.compare_digest(str(row.get("sig") or ""), dl._sig(row)):
                rows.append(row)
        except (ValueError, TypeError):
            pass
    return rows


def capture_merges(payload, path=MERGES):
    session = str(payload.get("session_id") or "")
    source = str(payload.get("transcript_path") or "")
    if not native_path(source, session):
        return 0
    known = {(r.get("session_id"), r.get("native_id")) for r in signed_rows(path)}
    fresh = []
    for ident, scope in native_merges(source).items():
        if (session, ident) not in known:
            entry = dict(t="guarded-native-deploy" if scope.get("workflow") else "guarded-native-merge",
                         session_id=session, transcript=source,
                         native_id=ident, **scope)
            entry["sig"] = dl._sig(entry)
            fresh.append(entry)
    if fresh:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            for row in fresh:
                f.write(json.dumps(row) + "\n")
        path.chmod(0o600)
    return len(fresh)


def assess(receipt):
    """Compute harm from aggregate measurements, never a watcher-written confirmed flag."""
    rows = receipt.get("result")
    if not isinstance(rows, list):
        return "none"
    template = receipt.get("template")
    thresholds = template.get("thresholds") if isinstance(template, dict) else None
    if not isinstance(thresholds, dict):
        return "none"
    nested = nested_srm(receipt)
    if nested:
        return "srm"
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not mitigation_checks(row):
            continue
        try:
            if row.get("metric_kind") == "hard_errors":
                vals = [row[k] for k in ("new_errors", "new_requests", "control_errors", "control_requests",
                    "baseline_errors", "baseline_requests", "min_errors", "min_rate_excess")]
                if any(type(v) not in (int, float) or not math.isfinite(v) for v in vals):
                    continue
                ne, nn, ce, cn, be, bn, floor, excess = vals
                if floor != thresholds.get("min_errors") or excess != thresholds.get("min_rate_excess"):
                    continue
                if not (nn > 0 and cn > 0 and bn > 0 and 0 <= ne <= nn and 0 <= ce <= cn
                        and 0 <= be <= bn and floor >= 1 and 0 < excess <= 1):
                    continue
                if ne >= floor and ne / nn - ce / cn >= excess and ne / nn - be / bn >= excess:
                    return "hard"
            elif row.get("metric_kind") == "srm":
                vals = [row[k] for k in ("new_assignments", "control_assignments", "expected_new_fraction", "srm_alpha")]
                if any(type(v) not in (int, float) or not math.isfinite(v) for v in vals):
                    continue
                n, c, fraction, alpha = vals
                if fraction != thresholds.get("expected_new_fraction") or alpha != thresholds.get("srm_alpha"):
                    continue
                minimum = thresholds.get("srm_min_samples")
                if (type(n) is not int or type(c) is not int or type(minimum) is not int
                        or minimum < 200 or n + c < minimum
                        or not (n >= 0 and c >= 0 and 0 < fraction < 1 and 0 < alpha <= .001)):
                    continue
                en, ec = (n + c) * fraction, (n + c) * (1 - fraction)
                if min(en, ec) < 5:
                    continue
                chi = (n - en) ** 2 / en + (c - ec) ** 2 / ec
                if math.erfc(math.sqrt(chi / 2)) < alpha:
                    return "srm"
        except (KeyError, ZeroDivisionError, ValueError, TypeError):
            continue
    return "none"


def scope_of(receipt):
    scope = receipt.get("scope")
    return scope if isinstance(scope, dict) else {}


def source_window(receipt):
    windows = []
    for row in receipt.get("result") or []:
        if not isinstance(row, dict):
            return None
        checkpoint = row.get("checkpoint")
        data = checkpoint.get("window") if isinstance(checkpoint, dict) else row
        start = instant((data or {}).get("t0") or (data or {}).get("window_start"))
        end = instant((data or {}).get("t1") or (data or {}).get("window_end"))
        if not start or not end or start >= end:
            return None
        windows.append((start, end))
    # One assessment is one measured checkpoint. A fresh healthy row cannot refresh older harm.
    return windows[0] if windows and all(window == windows[0] for window in windows) else None


def nested_srm(receipt):
    """Source-shaped checkpoint adapter; recompute three-arm assignment mismatch, never trust fails."""
    template = receipt.get("template") or {}
    thresholds = template.get("thresholds") or {}
    allocation = thresholds.get("allocation")
    if not isinstance(allocation, dict) or len(allocation) != 3:
        return False
    if any(type(p) not in (int, float) or not 0 < p < 1 for p in allocation.values()) or not math.isclose(sum(allocation.values()), 1):
        return False
    floor, alpha = thresholds.get("srm_min_samples"), thresholds.get("srm_alpha")
    if type(floor) is not int or floor < 200 or type(alpha) not in (int, float) or not 0 < alpha <= .001:
        return False
    for row in receipt.get("result") or []:
        checkpoint = row.get("checkpoint") if isinstance(row, dict) else None
        if not isinstance(checkpoint, dict) or checkpoint.get("traffic_test_reasons_execute") is not True:
            continue
        if checkpoint.get("other_config_changes") != [] or not isinstance(checkpoint.get("arms"), list):
            continue
        switch = checkpoint.get("switch") or {}
        window = source_window(dict(receipt, result=[row]))
        changed = instant(switch.get("updated_at"))
        expected_percent = 100 * (1 - allocation.get("control", 1))
        if (not window or changed is None or changed > window[0] or expected_percent <= 0
                or switch.get("percent") != expected_percent):
            continue
        srm = checkpoint.get("srm") or {}
        counts = [srm.get(k) for k in allocation]
        n = srm.get("n")
        if (type(n) is not int or n < floor or any(type(v) is not int or v < 0 for v in counts)
                or sum(counts) != n or srm.get("duplicate_platform_rows") != 0):
            continue
        totals = dict.fromkeys(allocation, 0)
        valid_arms = True
        for arm in checkpoint["arms"]:
            if not isinstance(arm, dict) or arm.get("day") != 0:
                continue
            label, dealt = arm.get("arm"), arm.get("dealt")
            if label not in allocation or type(dealt) is not int or dealt < 0:
                valid_arms = False
                break
            totals[label] += dealt
        if not valid_arms or any(totals[k] != srm[k] for k in allocation):
            continue
        if any(n * p < 5 for p in allocation.values()):
            continue
        statistic = sum((srm[k] - n * p) ** 2 / (n * p) for k, p in allocation.items())
        # With 3 categories, df=2 has this exact chi-square survival function.
        if math.exp(-statistic / 2) < alpha:
            return True
    return False


def same_rollout(a, b):
    left, right = scope_of(a), scope_of(b)
    return all(left.get(k) == right.get(k) for k in ("repo", "original_pr", "original_merge_sha", "exposed_at", "session_id", "switch"))


def manual_held(receipt):
    """Manual scope is a durable veto. A later agent-written auto marker cannot release it."""
    if scope_of(receipt).get("mitigation_mode") == "manual":
        return True
    import data_broker
    return any(same_rollout(receipt, row) and scope_of(row).get("mitigation_mode") == "manual"
               and data_broker.verify_result_receipt(row) for row in signed_rows(EVIDENCE))


def newest(receipt, path=EVIDENCE):
    import data_broker
    assessment = receipt.get("template_id") or (receipt.get("template") or {}).get("id")
    if not assessment:
        return False
    rows = [r for r in signed_rows(path) if r.get("t") == "data-broker-result" and same_rollout(receipt, r)
            and (r.get("template_id") or (r.get("template") or {}).get("id")) == assessment
            and data_broker.verify_result_receipt(r) and instant(r.get("at"))]
    if not rows:
        return False
    def order(item):
        index, row = item
        fetched = instant(row["at"])
        window = source_window(row)
        exposed = instant(scope_of(row).get("exposed_at"))
        # A malformed newest assessment is a conservative veto, not a reason to reuse older harm.
        measured = window[1] if window and exposed and exposed <= window[0] < window[1] <= fetched else fetched
        return measured, fetched, index
    latest = max(enumerate(rows), key=order)[1]
    return latest.get("sig") == receipt.get("sig")


def companion(assessment, role, adapter, now=None, path=EVIDENCE):
    """Newest home source receipt, not an arbitrary returned status flag.

    Select the latest role verdict before checking its shape/health, so a failed or malformed
    source read cannot revive an older clear result. A later checkpoint also supersedes old checks.
    """
    import data_broker
    now = now or dt.datetime.now(dt.timezone.utc)
    wanted = source_window(assessment)
    if not wanted:
        return None
    candidates = [row for row in signed_rows(path)
        if same_rollout(row, assessment) and isinstance(row.get("template"), dict)
        and row["template"].get("role") == role and data_broker.verify_result_receipt(row)]
    if not candidates:
        return None
    def order(item):
        index, row = item
        fetched = instant(row.get("at"))
        window = source_window(row)
        # Malformed source observations are vetoes. Their read time cannot supply health.
        end = window[1] if window and fetched and window[1] <= fetched else fetched
        return end or dt.datetime.max.replace(tzinfo=dt.timezone.utc), fetched or now, index
    selected = max(enumerate(candidates), key=order)[1]
    fetched = instant(selected.get("at"))
    window = source_window(selected)
    rows = selected.get("result")
    if (scope_of(selected).get("mitigation_mode") == "manual"
            or selected["template"].get("adapter") != adapter or window != wanted or not fetched
            or not wanted[1] <= fetched <= now or (now - wanted[1]).total_seconds() > MAX_AGE
            or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)):
        return None
    row = rows[0]
    if row.get("read_complete") is not True or type(row.get("source_gap_count")) is not int or row["source_gap_count"] != 0:
        return None
    return selected


def zero_counters(receipt, *fields):
    if not receipt or len(receipt.get("result") or []) != 1:
        return False
    row = receipt["result"][0]
    return bool(fields) and all(type(row.get(field)) is int and row[field] == 0 for field in fields)


def deploy_history_clear(assessment):
    observed = companion(assessment, "rollout-deploy-history", "github-deploy-history")
    return zero_counters(observed, "other_deploy_count", "other_code_change_count")


def provider_history_clear(assessment):
    observed = companion(assessment, "rollout-provider-history", "provider-status-history")
    if not zero_counters(observed, "provider_incident_count", "provider_maintenance_count"):
        return False
    providers = observed["template"].get("providers")
    if not isinstance(providers, list) or not providers:
        return False
    hosts = []
    for provider in providers:
        if not isinstance(provider, dict) or provider.get("host") not in ("status.supabase.com", "www.cloudflarestatus.com"):
            return False
        components = provider.get("components")
        if (not isinstance(components, list) or not 1 <= len(components) <= 100
                or not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) for value in components)
                or len(set(components)) != len(components)):
            return False
        hosts.append(provider["host"])
    if len(set(hosts)) != len(hosts):
        return False
    row = observed["result"][0]
    return all(type(row.get(key)) is int and row[key] == len(providers)
               for key in ("providers_checked", "providers_expected"))


def required_companions_clear(assessment):
    required = (assessment.get("template") or {}).get("requires_companions", [])
    if (not isinstance(required, list) or not all(isinstance(role, str) for role in required)
            or len(set(required)) != len(required)):
        return False
    predicates = {"rollout-deploy-history": deploy_history_clear,
                  "rollout-provider-history": provider_history_clear}
    # Unknown coverage, diagnostic counters and a generic read_complete flag grant no health proof.
    return all(role in predicates and predicates[role](assessment) for role in required)


def assessments_for_source(trigger):
    """Re-evaluate latest required primary verdicts after a companion arrives, without an orch turn."""
    import data_broker
    role = (trigger.get("template") or {}).get("role")
    if role not in SOURCE_TRIGGERS:
        return [trigger]
    candidates = []
    for row in signed_rows(EVIDENCE):
        template = row.get("template") or {}
        if not isinstance(template, dict):
            continue
        required = template.get("requires_companions")
        if (isinstance(template, dict) and template.get("role") not in SOURCE_TRIGGERS
                and isinstance(required, list) and role in required and same_rollout(row, trigger)
                and data_broker.verify_result_receipt(row) and newest(row)):
            candidates.append(row)
    return candidates


def owned_merge(receipt, cwd, gh, path=MERGES):
    scope = scope_of(receipt)
    repo, pr, sha = scope.get("repo"), str(scope.get("original_pr") or ""), scope.get("original_merge_sha")
    session = scope.get("session_id") or receipt.get("session_id")
    if not SLUG.fullmatch(str(repo)) or not pr.isdecimal() or not SHA.fullmatch(str(sha)) or not session:
        return False
    original = gh(["api", f"repos/{repo}/pulls/{pr}"])
    if (not isinstance(original, dict) or original.get("merged") is not True
            or original.get("merge_commit_sha") != sha
            or str((original.get("base") or {}).get("repo", {}).get("full_name", "")).lower() != repo.lower()):
        return False
    head = (original.get("head") or {}).get("sha")
    for row in signed_rows(path):
        if proven_merge(row, session, repo, pr, head, original.get("merged_at")):
            return True
        native = (native_merges(row["transcript"]).get(row.get("native_id")) if row.get("t") == "guarded-native-deploy"
                  and native_path(row.get("transcript", ""), session) else None)
        if (row.get("t") == "guarded-native-deploy" and row.get("session_id") == session
                and str(row.get("repo", "")).lower() == repo.lower() and native
                and native.get("workflow") == row.get("workflow")):
            deployment = scope.get("production_deployment") or {}
            run_id = str(native.get("transition") or "")
            if not run_id.isdecimal() or deployment.get("workflow") != row.get("workflow") or not deployment.get("environment"):
                continue
            run = gh(["api", f"repos/{repo}/actions/runs/{run_id}"])
            if (isinstance(run, dict) and run.get("head_sha") == sha and run.get("status") == "completed"
                    and run.get("conclusion") == "success"
                    and run.get("event") == "workflow_dispatch"
                    and run.get("path") == ".github/workflows/" + row["workflow"]
                    and successful_deployment(gh, repo, sha, run_id, deployment["environment"])):
                return True
    return False


def successful_deployment(gh, repo, sha, run_id, environment):
    from urllib.parse import quote
    rows = gh(["api", f"repos/{repo}/deployments?sha={sha}&environment={quote(environment, safe='')}&per_page=100"])
    if not isinstance(rows, list) or len(rows) >= 100:
        return False
    for deployment in rows:
        if deployment.get("sha") != sha or deployment.get("environment") != environment:
            continue
        statuses = gh(["api", f"repos/{repo}/deployments/{deployment['id']}/statuses?per_page=100"])
        if not isinstance(statuses, list) or not statuses or len(statuses) >= 100:
            continue
        current = statuses[0]
        run_url = r"https://github\.com/" + re.escape(repo) + r"/actions/runs/" + re.escape(run_id) + r"(?:/|$)"
        if current.get("state") == "success" and re.match(run_url, str(current.get("log_url") or "")):
            return True
    return False


def verified(receipt, now=None):
    import data_broker
    at = instant(receipt.get("at"))
    now = now or dt.datetime.now(dt.timezone.utc)
    window = source_window(receipt)
    exposed = instant(scope_of(receipt).get("exposed_at"))
    return (receipt.get("t") == "data-broker-result" and data_broker.verify_result_receipt(receipt)
            and at is not None and window is not None and exposed is not None
            and exposed <= window[0] < window[1] <= at <= now
            and 0 <= (now - window[1]).total_seconds() <= MAX_AGE and newest(receipt)
            and not manual_held(receipt) and required_companions_clear(receipt))


def action(receipt):
    if manual_held(receipt):
        return "none"
    if assess(receipt) not in ("hard", "srm"):
        return "none"
    rows = receipt.get("result") or []
    qualifying = [row for row in rows if isinstance(row, dict)
                  and assess(dict(receipt, result=[row])) in ("hard", "srm")
                  and mitigation_checks(row, receipt)]
    if not qualifying:
        return "none"  # An SRM diagnosis alone does not prove attribution or complete telemetry.
    scope = scope_of(receipt)
    if "switch" not in scope:
        return "none"
    switch = scope["switch"]
    if switch is None:
        return "revert"
    if not isinstance(switch, dict) or not switch or switch.get("adapter") != "supabase-flag":
        return "none"
    for row in qualifying:
        # The qualifying failure and the post-zero state belong to the SAME source window.
        checkpoint = row.get("checkpoint")
        state = checkpoint.get("switch") if isinstance(checkpoint, dict) else row
        zero_at = zero_time(receipt)
        window = source_window(dict(receipt, result=[row]))
        zero = state.get("percent") == 0 if isinstance(checkpoint, dict) else state.get("switch_state") == "zero"
        if zero and zero_at and window and zero_at <= window[0]:
            return "revert"
    return "switch-off"


def mitigation_checks(row, receipt=None):
    """These values must come from the approved source query, never watcher/literal status flags."""
    checkpoint = row.get("checkpoint")
    source = checkpoint if isinstance(checkpoint, dict) else row
    traffic = "traffic_test_reasons_execute" if isinstance(checkpoint, dict) else "test_traffic_excluded"
    return (all(source.get(key) is value for key, value in ((traffic, True),
        ("telemetry_complete", True), ("provider_outage", False), ("other_deploy", False)))
        and (receipt is None or required_companions_clear(receipt)))


def zero_time(receipt):
    rows = [r for r in signed_rows(ACTIONS) if r.get("t") == "guarded-switch-zero"
            and same_rollout(receipt, r) and r.get("matched_rows") == 1 and instant(r.get("at"))]
    return max((instant(r["at"]) for r in rows), default=None)


def exact_inverse(cwd, original, base, head):
    """Apply the original change backwards to this base in a private index and compare trees."""
    if not all(SHA.fullmatch(str(s)) for s in (original, base, head)):
        return False
    def git(*args, env=None, input=None):
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           input=input, env=env, timeout=10)
        if p.returncode:
            raise RuntimeError("exact inverse unavailable")
        return p.stdout.strip()
    try:
        git("merge-base", "--is-ancestor", original, base)
        patch = git("diff", "--binary", original + "^1", original)
        if not patch:
            return False
        with tempfile.TemporaryDirectory(prefix="guarded-index-") as directory:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
            git("read-tree", base, env=env)
            git("apply", "--reverse", "--cached", "--binary", env=env, input=patch + "\n")
            return git("write-tree", env=env) == git("rev-parse", head + "^{tree}")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def complete_landed_delta(cwd, original):
    """Prove the landed commit's whole delta equals this PR's whole source delta.

    A rebase merge whose merge SHA is merely the final source commit fails this comparison.
    Queue merge-group commits containing other PRs fail too; neither becomes a partial revert.
    """
    if not isinstance(original, dict):
        return False
    sha, head = original.get("merge_commit_sha"), (original.get("head") or {}).get("sha")
    if not all(SHA.fullmatch(str(v)) for v in (sha, head)):
        return False
    def git(*args):
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=15)
        if p.returncode:
            raise RuntimeError("landed delta unavailable")
        return p.stdout.strip()
    def changed(patch):
        return [line for line in patch.splitlines() if line.startswith(("diff --git ", "rename from ", "rename to ",
            "new file mode ", "deleted file mode ", "old mode ", "new mode ", "Binary files ", "GIT binary patch"))
            or line.startswith(("+", "-")) and not line.startswith(("+++", "---"))]
    try:
        for commit in (sha, head):
            try:
                git("cat-file", "-e", commit + "^{commit}")
            except RuntimeError:
                git("fetch", "--quiet", "--no-tags", "origin", commit)
        parent = git("rev-parse", sha + "^1")
        repo = str(((original.get("base") or {}).get("repo") or {}).get("full_name") or "")
        sources = [r for r in signed_rows(BEFORE) if r.get("t") == "guarded-native-before"
                   and str(r.get("repo", "")).lower() == repo.lower()
                   and str(r.get("pr")) == str(original.get("number")) and r.get("head") == head
                   and SHA.fullmatch(str(r.get("source_base_sha")))]
        if sources:
            source_base = sources[-1]["source_base_sha"]
        elif original.get("commits") == 1:
            source_base = git("rev-parse", head + "^1")
        else:
            return False  # A final rebase SHA does not reveal the entire PR's original base.
        fork = git("merge-base", source_base, head)
        landed, source = git("diff", "--binary", parent, sha), git("diff", "--binary", fork, head)
        if "GIT binary patch" in landed or "GIT binary patch" in source:
            return landed == source  # No truncated binary-content inference.
        return bool(landed) and changed(landed) == changed(source)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def bounded_job_log(cwd, env, repo, job, deadline):
    """Read at most 128 KiB from one Actions job, killing the child on timeout or overflow."""
    import selectors
    import time
    buf = bytearray()
    with subprocess.Popen(["gh","api",f"repos/{repo}/actions/jobs/{job}/logs"], cwd=cwd, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while len(buf) <= 131072:
                    left = deadline - time.monotonic()
                    if left <= 0 or not poll.select(left):
                        raise RuntimeError("GitHub job log deadline expired")
                    chunk = os.read(proc.stdout.fileno(),8192)
                    if not chunk:
                        break
                    buf.extend(chunk)
            if len(buf) > 131072 or proc.wait(timeout=max(.001,deadline-time.monotonic())):
                raise RuntimeError("GitHub job log unavailable within limit")
        finally:
            if proc.poll() is None:
                proc.kill()
    return buf.decode("utf-8",errors="replace")


def github(cwd, capability="github.write", *, deadline=None, advisory_timeout=False):
    import time
    def budget(seconds):
        if deadline is None:
            return seconds
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired("GitHub route", seconds)
        return min(seconds,left)
    import connector_registry as cr
    if capability not in ("github.read", "github.write"):
        raise ValueError("unsupported GitHub capability")
    if advisory_timeout and capability != 'github.read':
        raise ValueError('advisory timeouts apply only to reads')
    if advisory_timeout and deadline is None:
        raise ValueError('advisory reads require a deadline')
    routes, _, _ = cr.resolve(capability, cwd)
    blocked = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_REPO", "GH_CONFIG_DIR"}
    base = {k: v for k, v in os.environ.items() if k not in blocked}
    base["GH_HOST"] = "github.com"
    for candidate in routes:
        if candidate.get("blocker") or capability == "github.write" and candidate.get("readOnly") is True:
            continue
        provider, route_id = candidate["provider"], candidate["route"]
        root, raw, project = cr.locate(provider, route_id, cwd)
        if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
            continue
        cli = raw.get("cli") or {}
        profile = cli.get("profile")
        if cli.get("name") != "gh" or not profile:
            continue
        # Named profile is a GitHub login, not GH_CONFIG_DIR. Consume its key without echoing it.
        token = subprocess.run(["gh", "auth", "token", "--hostname", "github.com", "--user", profile],
                               env=base, capture_output=True, text=True, timeout=budget(15))
        if token.returncode or not token.stdout.strip():
            cr.record(provider, route_id, "fail", cwd, reason="guarded rollback: named GitHub login unavailable")
            continue
        env = dict(base, GH_TOKEN=token.stdout.strip())
        if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
            continue
        identity = subprocess.run(["gh", "api", "user"], env=env, capture_output=True, text=True, timeout=budget(15))
        try:
            login = json.loads(identity.stdout).get("login") if identity.returncode == 0 else None
        except ValueError:
            login = None
        if not login or login.lower() != profile.lower():
            cr.record(provider, route_id, "fail", cwd, reason="guarded rollback: GitHub identity mismatch")
            continue
        @contextlib.contextmanager
        def operation():
            try:
                if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
                    raise RuntimeError("GitHub route is in its connector quiet window")
                yield
            except subprocess.TimeoutExpired:
                if advisory_timeout:
                    with contextlib.suppress(Exception):
                        import orchestrator_log
                        orchestrator_log._append([dict(t='pr-status-list', outcome='deferred', provider=provider,
                                                      route=route_id, at=orchestrator_log._now())], orchestrator_log.log_path())
                else:
                    cr.record(provider, route_id, "fail", cwd, reason="scoped GitHub operation unavailable")
                raise
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                cr.record(provider, route_id, "fail", cwd, reason="scoped GitHub operation unavailable")
                raise
            else:
                cr.record(provider, route_id, "ok", cwd, reason="scoped GitHub operation succeeded")

        def execute(args, timeout=30, require_json=False, verify_viewer=False):
            with operation():
                got = subprocess.run(["gh", *args], cwd=cwd, env=env, capture_output=True, text=True,
                                     timeout=budget(timeout))
                if got.returncode:
                    raise RuntimeError("GitHub operation failed")
                try:
                    data = json.loads(got.stdout)
                except ValueError:
                    if require_json:
                        raise
                    return got.stdout.strip()
                if require_json and any(isinstance(page,dict) and page.get("errors")
                                        for page in (data if isinstance(data,list) else [data])):
                    raise RuntimeError("GitHub returned an incomplete response")
                if verify_viewer:
                    pages = data if isinstance(data,list) else [data]
                    if not pages or any(not isinstance(page,dict) or
                            str((((page.get('data') or {}).get('viewer') or {}).get('login')) or '').casefold()!=login.casefold()
                            for page in pages):
                        raise RuntimeError("Authenticated account changed during the GitHub read")
                return data

        def run(args, *, timeout=30):
            if capability == "github.read" and (len(args) != 2 or args[0] != "api"
                    or not isinstance(args[1], str) or not args[1].startswith("repos/")):
                raise RuntimeError("the read route accepts only one fixed GET endpoint")
            return execute(args, timeout)

        def graphql(query, *, search=None, timeout=30, verify_viewer=False):
            if not re.match(r"\s*(?:query\b|\{)", query) or re.search(r"\b(?:mutation|subscription)\b", query):
                raise ValueError("expected a read-only GraphQL query")
            args = ["api","graphql"]
            if search is not None:
                args.extend(["--paginate","--slurp","-f","search="+search])
            return execute([*args,"-f","query="+query], timeout, require_json=True, verify_viewer=verify_viewer)

        def authored_prs(repo):
            from pr_status import authored_check_rollups
            return authored_check_rollups(run, repo)

        def job_log(repo, job, end):
            if not re.fullmatch(r"[\w.-]+/[\w.-]+",repo) or not str(job).isdigit():
                raise ValueError("expected a repository and numeric job")
            with operation():
                end = min(end, time.monotonic()+budget(30))
                return bounded_job_log(cwd, env, repo, job, end)
        run.graphql = graphql
        run.authored_prs = authored_prs
        run.job_log = job_log
        run.login = login
        run.environment = env
        run.route = {"provider": provider, "route": route_id}
        return run
    raise RuntimeError("no verified " + capability + " route")


@contextlib.contextmanager
def github_identity(gh):
    keys = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_REPO", "GH_CONFIG_DIR")
    prior = {key: os.environ.get(key) for key in keys}
    selected = getattr(gh, "environment", {})
    selected = selected if isinstance(selected, dict) else {}
    try:
        for key in keys:
            if key in selected:
                os.environ[key] = selected[key]
            else:
                os.environ.pop(key, None)
        yield
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def repository_matches(cwd, repo):
    import connector_registry as cr
    origin = cr.origin(cwd)
    match = re.search(r"github\.com[/:]([^/\s]+/[^/\s]+?)(?:\.git)?$", origin or "")
    return bool(match and match[1].lower() == str(repo).lower())


def dispatch_result(receipt, cwd):
    """Return and record one sanitized outcome; deliver mitigation progress to the worker directly."""
    if not scope_of(receipt).get("original_pr"):
        return "guarded rollback: not a rollout observation"
    import data_broker
    trusted = data_broker.verify_result_receipt(receipt)
    if trusted and scope_of(receipt).get("mitigation_mode") != "manual":
        try:
            targets = assessments_for_source(receipt)
        except Exception:
            return "guarded rollback: source receipt could not resolve a current assessment"
    else:
        targets = [receipt]
    if not targets:
        return "guarded rollback: source receipt recorded; no current assessment requires it"
    outcomes = []
    for target in targets:
        try:
            result = dispatch_checked(target, cwd)
        except Exception as exc:
            result = "guarded rollback: blocked by " + type(exc).__name__ + "; inspect the task's source evidence"
        outcomes.append(result)
        if trusted:
            record_outcome(target, receipt, result)
    return "; ".join(dict.fromkeys(outcomes))


def record_outcome(receipt, trigger, result):
    """The source callback records its primary assessment and replies to its original worker."""
    import data_broker
    try:
        diagnosed = assess(receipt)
    except (TypeError, ValueError, OverflowError):
        diagnosed = "none"
    if diagnosed in ("hard", "srm"):
        seen = [r for r in signed_rows(ACTIONS) if r.get("t") == "guarded-rollback-outcome"
                and r.get("receipt_sig") == receipt.get("sig") and r.get("trigger_sig") == trigger.get("sig")
                and r.get("summary") == result]
        if not seen:
            append_receipt(ACTIONS, dict(t="guarded-rollback-outcome", scope=scope_of(receipt),
                at=dt.datetime.now(dt.timezone.utc).isoformat(), receipt_sig=receipt.get("sig"),
                trigger_sig=trigger.get("sig"), summary=result))
            import worker_liveness
            terminal = receipt.get("terminal")
            target = worker_liveness.hc_json(["get", terminal]) if terminal else {}
            if target.get("created_ms") == receipt.get("terminal_birth") and target.get("created_ms") is not None:
                data_broker.reply(receipt.get("task", "guarded-rollout"), terminal, result)


def dispatch_checked(receipt, cwd):
    """Home-runner entry; ordinary read results are no-ops. Every write rechecks its evidence."""
    scope = scope_of(receipt)
    if not scope.get("original_pr"):
        return "guarded rollback: not a rollout observation"
    if manual_held(receipt):
        return "guarded rollback: manual operator hold; report the evidence to the task owner"
    if not verified(receipt):
        return "guarded rollback: refused invalid or stale home receipt"
    if not repository_matches(cwd, scope.get("repo")):
        return "guarded rollback: refused; receipt repository differs from the checked-out origin"
    decision = action(receipt)
    if decision == "none":
        return "guarded rollback: no action (soft, incomplete or shared signal)"
    gh = github(cwd)
    with github_identity(gh):
        if not owned_merge(receipt, cwd, gh):
            return "guarded rollback: refused; original native merge/deploy ownership unproved"
        owner = scope.get("session_id") or receipt.get("session_id")
        original = str(scope["original_pr"])
        pr = gh(["pr", "view", original, "--repo", scope["repo"], "--json", "labels"])
        held = rollback_hold(dict(cwd=str(cwd), session_id=owner), cwd,
                             scope["repo"], original, pr, receipt)
        if held:
            return "guarded rollback: held: " + held
        if not verified(receipt):
            return "guarded rollback: newer evidence superseded this checkpoint before mitigation"
        if decision == "switch-off":
            zero_at, window = zero_time(receipt), source_window(receipt)
            if zero_at and window and window[0] < zero_at:
                return "guarded rollback: switch already zeroed; await a fresh recovery window after its signed zero time"
            return zero_switch(receipt, cwd)
        return queue_revert(receipt, cwd, gh)


def zero_switch(receipt, cwd):
    """Only the provisioned Supabase exact-row flag adapter, never arbitrary shell/SQL."""
    import connector_registry as cr
    import urllib.parse
    import urllib.request
    spec = scope_of(receipt).get("switch") or {}
    if spec.get("adapter") != "supabase-flag":
        return "guarded rollback: blocked; unsupported switch adapter"
    table, field, key = [str(spec.get(k) or "") for k in ("table", "field", "key")]
    value = canonical_scalar(spec.get("value"))
    if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v) for v in (table, field, key)) or not value:
        return "guarded rollback: blocked; invalid switch scope"
    provider, route_id = spec.get("provider"), spec.get("route")
    routes, _, _ = cr.resolve("supabase.write", cwd)
    route = next((r for r in routes if r["provider"] == provider and r["route"] == route_id
                  and not r.get("blocker") and r.get("readOnly") is not True), None)
    if not route:
        return "guarded rollback: blocked; provisioned switch write route unavailable"
    root, raw, project = cr.locate(provider, route_id, cwd)
    if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
        return "guarded rollback: deferred by connector quiet window"
    _, manifest, _ = cr.select(cwd, strict=False)
    conf = (manifest.get("monitor") or {}).get("supabase") or {}
    ref = conf.get("ref")
    if not re.fullmatch(r"[a-z0-9]{10,30}", str(ref)):
        return "guarded rollback: blocked; project identity unproved"
    env = cr.route_env(provider, route_id, cwd)
    token = env.get("SUPABASE_SERVICE_KEY")
    if not token:
        return "guarded rollback: blocked; switch adapter key missing"
    url = "https://" + ref + ".supabase.co/rest/v1/" + table + "?" + urllib.parse.urlencode({key: "eq." + value})
    zero = spec.get("zero_value", 0)
    if not (zero is False or type(zero) is int and zero == 0):
        return "guarded rollback: refused nonzero switch value"
    headers = {"Authorization": "Bearer " + token, "apikey": token,
               "Content-Type": "application/json", "Prefer": "return=representation,handling=strict,max-affected=1"}
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, message, response_headers, new_url):
            return None
    opener = urllib.request.build_opener(NoRedirect())
    if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
        return "guarded rollback: deferred by connector quiet window"
    before = urllib.request.Request(url + "&select=" + key + "," + field, headers=headers, method="GET")
    with opener.open(before, timeout=15) as response:
        matches = json.load(response)
    if not isinstance(matches, list) or len(matches) != 1 or canonical_scalar(matches[0].get(key)) != value:
        return "guarded rollback: refused; named switch does not resolve to exactly one row"
    if matches[0].get(field) == zero:
        if not zero_time(receipt):
            append_receipt(ACTIONS, dict(t="guarded-switch-zero", at=dt.datetime.now(dt.timezone.utc).isoformat(),
                scope=scope_of(receipt), receipt_sig=receipt.get("sig"), matched_rows=1, observed_only=True))
        return "guarded rollback: switch already at 0; await signed recovery evidence after its zero time"
    if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
        return "guarded rollback: deferred by connector quiet window"
    if not verified(receipt):
        return "guarded rollback: newer evidence superseded this checkpoint before switch-off"
    request = urllib.request.Request(url, data=json.dumps({field: zero}).encode(), headers=headers, method="PATCH")
    try:
        with opener.open(request, timeout=15) as response:
            rows = json.load(response)
    except Exception:
        cr.record(provider, route_id, "fail", cwd, reason="guarded rollback switch request failed")
        return "guarded rollback: switch request failed; read current state before retrying"
    if not isinstance(rows, list) or len(rows) != 1 or rows[0].get(field) != zero:
        return "guarded rollback: switch write did not prove exactly one zeroed row; inspect immediately"
    cr.record(provider, route_id, "ok", cwd, reason="guarded rollback: named switch set to zero")
    append_receipt(ACTIONS, dict(t="guarded-switch-zero", at=dt.datetime.now(dt.timezone.utc).isoformat(),
        scope=scope_of(receipt), receipt_sig=receipt.get("sig"), matched_rows=1))
    return "guarded rollback: named switch set to 0; await signed request-path recovery check"


def canonical_scalar(value):
    if value is True or value is False:
        return "true" if value else "false"
    if isinstance(value, str):
        return value.lower() if value.lower() in ("true", "false") else value
    if type(value) in (int, float) and math.isfinite(value):
        return str(value)
    return ""


def queue_revert(receipt, cwd, gh):
    """Create an exact Git revert in isolation, then hand off to the existing ship verifier."""
    scope = scope_of(receipt)
    repo, original, sha = scope["repo"], str(scope["original_pr"]), scope["original_merge_sha"]
    branch = "guarded-revert/" + original + "-" + sha[:12]
    original_pr = gh(["api", f"repos/{repo}/pulls/{original}"])
    if not complete_landed_delta(cwd, original_pr):
        return "guarded rollback: blocked; complete landed PR delta is not proved"
    found = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "all", "--json", "number,state,headRefOid"])
    if not isinstance(found, list):
        return "guarded rollback: blocked; revert inventory unreadable"
    if found and found[0].get("state") == "MERGED":
        return start_verifier(receipt, cwd, repo, original, branch, found[0], "recovery verification and cleanup")
    if not found:
        def git(*args):
            p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30)
            if p.returncode:
                raise RuntimeError("guarded revert Git operation failed")
            return p.stdout.strip()
        git("fetch", "origin")
        default = gh(["repo", "view", repo, "--json", "defaultBranchRef"])["defaultBranchRef"]["name"]
        tree = Path.home() / ".herdr" / "worktrees" / repo.split("/")[1] / branch.replace("/", "-")
        tree.parent.mkdir(parents=True, exist_ok=True)
        git("worktree", "add", "-b", branch, str(tree), "origin/" + default)
        try:
            parents = git("show", "-s", "--format=%P", sha).split()
            subprocess.run(["git", "-C", str(tree), "revert", "--no-commit",
                *(["-m", "1"] if len(parents) > 1 else []), sha], check=True,
                capture_output=True, text=True, timeout=30)
            message = tree / ".git-guarded-revert-message"
            message.write_text("revert(rollout): revert PR #" + original + " after confirmed regression\n")
            try:
                subprocess.run(["git", "-C", str(tree), "commit", "-F", str(message)],
                               check=True, capture_output=True, text=True, timeout=30)
            finally:
                message.unlink(missing_ok=True)
            candidate = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD"],
                                       check=True, capture_output=True, text=True, timeout=5).stdout.strip()
            base = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD^1"],
                                  check=True, capture_output=True, text=True, timeout=5).stdout.strip()
            if not exact_inverse(tree, sha, base, candidate):
                raise RuntimeError("candidate is not the complete exact reverse tree")
            if not verified(receipt):
                raise RuntimeError("source evidence changed before publishing the revert")
            subprocess.run(["git", "-C", str(tree), "push", "origin", "HEAD:" + branch],
                           check=True, capture_output=True, text=True, timeout=30)
            body = "Guarded rollback of #" + original + ". Confirmed " + assess(receipt) + "; signed home evidence retained."
            if not verified(receipt):
                raise RuntimeError("source evidence changed before creating the revert PR")
            gh(["pr", "create", "--repo", repo, "--base", default, "--head", branch,
                "--title", "Revert " + str(original_pr.get("title") or ("#" + original)), "--body", body])
        except Exception:
            # Preserve failed/conflicted unique work for the task owner, never delete a partial revert.
            raise RuntimeError("guarded revert creation failed; preserved its recovery worktree") from None
        found = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "open",
                    "--json", "number,state,headRefOid"])
    if len(found) != 1:
        return "guarded rollback: blocked; revert PR is not unique"
    pr = found[0]
    if not verified(receipt):
        return "guarded rollback: newer evidence superseded this checkpoint before verification"
    return start_verifier(receipt, cwd, repo, original, branch, pr,
                          "run the existing ship workflow, queue the pinned head and verify recovery")


def start_verifier(receipt, cwd, repo, original, branch, pr, reason):
    """One bounded subscription worker runs the unchanged ship gate, then queues the revert itself."""
    import worker_launch
    import atomic_file
    name = "guarded-revert-" + str(pr["number"]) + "-" + pr["headRefOid"][:12]
    existing = worker_launch.find_terminal(name, subprocess.run)
    if existing:
        return "guarded rollback: revert #" + str(pr["number"]) + " has verifier " + str(existing.get("address") or name)
    evidence_dir = STATE / "guarded-rollback-evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    path = evidence_dir / (name + ".json")
    # One launch for this exact revert head. Its owner reports a failed or interrupted verification;
    # checkpoints never create an unbounded subscription retry loop.
    marker = evidence_dir / (name + ".launched")
    if marker.exists():
        return "guarded rollback: revert #" + str(pr["number"]) + " verification requires owner recovery"
    atomic_file.write_text(path, json.dumps(receipt), mode=0o600)
    tree = Path.home() / ".herdr" / "worktrees" / repo.split("/")[1] / branch.replace("/", "-")
    if not tree.is_dir():
        return "guarded rollback: blocked; revert verification worktree is absent"
    brief = ("Verify and queue guarded revert #" + str(pr["number"]) + " of #" + original + " in " + repo
        + ". Standing guarded-rollback authority applies only to the signed home evidence at " + str(path)
        + ". Use /sk:work-full-detailed-workflow and /sk:ship-full-detailed-workflow at the actual revert tier. "
        + "Do not edit supervisor plans or decision ledgers. Record native worker ship evidence on this exact head. "
        + "Run all required CI and exact-head landing-gate checks; never waive or bypass them. "
        + "Then run one plain pinned gh pr merge command with the normal queue (no --admin/--auto), "
        + "after checking original native ownership, signed HARD/SRM proof, holds and exact inverse tree. "
        + "If evidence expires, request a fresh broker checkpoint, not a merge word. Verify deploy recovery and "
        + "clean up the owned revert worktree/branch only after merged. Current pending cause: " + reason)
    args = argparse.Namespace(name=name, cwd=str(tree), on="here", reason="home rollback evidence boundary",
        needs="macos", parent=os.environ.get("HC_TERMINAL_ID"), wait=10, wait_min=.5, boundary=None,
        priority="live", label=name, brief=brief, setup=False)
    rc, result = worker_launch.launch(args)
    if rc:
        return "guarded rollback: revert #" + str(pr["number"]) + " verifier launch deferred; retry next checkpoint"
    atomic_file.write_text(marker, json.dumps(dict(address=result.get("address"), head=pr["headRefOid"])), mode=0o600)
    return "guarded rollback: revert #" + str(pr["number"]) + " verification dispatched to " + str(result.get("address") or name)


def hold_label_reason(pr):
    """The shared label-only part of rollback_hold; native history stays with its caller."""
    labels = pr.get("labels") if isinstance(pr, dict) else None
    if not isinstance(labels, list) or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels):
        return "the PR's hold labels could not be read"
    if any(re.compile(r"\b(?:hold|on[- ]hold|do[- ]not[- ]merge|dnm|blocked|wip)\b", re.I).search(label["name"]) for label in labels):
        return "the PR carries a hold label"
    return ""


def rollback_hold(payload, where, slug, number, pr, record):
    """Read the owning session and current native vetoes for both sides of a rollback."""
    scope = scope_of(record)
    original = str(scope.get("original_pr"))
    label_reason = hold_label_reason(pr)
    if label_reason:
        return label_reason
    root = dl.policy_checkout(where, slug)
    if root is None:
        return "the repository's policy checkout is unknown"
    state = dl.policy_states(root, slug)
    original_sources = [r for r in signed_rows(MERGES)
                        if r.get("session_id") == (scope.get("session_id") or record.get("session_id"))
                        and (str(r.get("pr")) == original or r.get("head") == scope.get("original_merge_sha")
                             or r.get("t") == "guarded-native-deploy")
                        and str(r.get("repo", "")).lower() == slug.lower()]
    sources = [payload] + [dict(transcript_path=r["transcript"], session_id=r["session_id"]) for r in original_sources]
    if any(not native_path(str(source.get("transcript_path") or ""), str(source.get("session_id") or ""))
           for source in sources[1:]):
        return "the owning native hold history is unreadable"
    for source in sources:
        path, sid = str(source.get("transcript_path") or ""), str(source.get("session_id") or "")
        if path and native_path(path, sid):
            import human_record
            try:
                codex = human_record._is_codex(path)
            except OSError:
                return "the owning native hold history is unreadable"
            if codex:
                try:
                    typed = human_record._codex_typed(path)
                except (OSError, ValueError):
                    return "the owning Codex hold history is unreadable"
                if not typed:
                    return "the owning Codex hold history is empty or incomplete"
                for target in (number, original):
                    for text in reversed(typed):
                        if dl._typed().explicit_order(text, target):
                            break
                        if dl._typed().holds(text, target) and dl._typed()._hold_scope_covers(text, set(), target):
                            return "a native Codex hold supersedes guarded rollback"
                continue
        for target in (number, original):
            control = dl.policy_native_control(source, root, slug, target, state, pr=pr)
            if control and not control[1]:
                return "a native hold supersedes guarded rollback"
    return ""

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("capture", "dispatch", "owner"))
    parser.add_argument("--file", help="the payload; `owner` reads its question from stdin instead")
    parser.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args()
    if args.command == "owner":
        print(json.dumps(owner_here(json.loads(sys.stdin.read()))))
        return 0
    if not args.file:
        parser.error("--file is required")
    data = json.loads(Path(args.file).read_text())
    if args.command == "capture":
        print("native merge receipts:", capture_merges(data))
    else:
        print(dispatch_result(data, args.cwd))
    return 0


if __name__ == "__main__":
    sys.exit(main())
