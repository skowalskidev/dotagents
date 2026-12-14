#!/usr/bin/env python3
"""Home-side guarded rollback, bound to signed reads and native merge ownership.

The broker calls dispatch_result after a successful read. HARD/SRM can mitigate the session's
own merged PR. Soft, incomplete and shared signals do nothing. Reverts retain pinned-head CI,
the landing gate and the normal merge queue. This process creates no daemon or server keys.
"""
from __future__ import annotations

import argparse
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
EVIDENCE = STATE / "data-requests.jsonl"
SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_AGE = 3600


def instant(value):
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def merge_command(command):
    """One literal pinned queue/merge command, without wrappers or bypass flags."""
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
        elif word in ("--squash", "--merge", "--rebase"):
            continue
        elif word.isdecimal() and not number:
            number = word
        else:
            return None
    if number and SLUG.fullmatch(repo) and SHA.fullmatch(head):
        return dict(pr=number, repo=repo, head=head)
    return None


def deployment_command(command):
    """A native GitHub deploy-workflow dispatch pinned to an immutable commit."""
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
    if workflow and SLUG.fullmatch(repo) and SHA.fullmatch(head):
        return dict(workflow=workflow, repo=repo, head=head)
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
                if scope and item.get("is_error") is False:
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
            if scope and success:
                state["done"][ident] = scope
        return state
    state, _ = transcript_index.fold(path, "guarded-merges", 2,
                                     lambda: {"pending": {}, "done": {}}, step)
    return state["done"]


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
    thresholds = (receipt.get("template") or {}).get("thresholds") or {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if any(row.get(k) is not v for k, v in (("test_traffic_excluded", True),
                ("telemetry_complete", True), ("provider_outage", False), ("other_deploy", False))):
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
                if not (n >= 0 and c >= 0 and n + c > 0 and 0 < fraction < 1 and 0 < alpha <= .01):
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
    return receipt.get("scope") or {}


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
        if (row.get("t") == "guarded-native-merge" and row.get("session_id") == session
                and str(row.get("repo", "")).lower() == repo.lower() and row.get("pr") == pr
                and row.get("head") == head and native_path(row.get("transcript", ""), session)
                and native_merges(row["transcript"]).get(row.get("native_id"))
                    == dict(pr=pr, repo=row["repo"], head=head)):
            return True
        if (row.get("t") == "guarded-native-deploy" and row.get("session_id") == session
                and str(row.get("repo", "")).lower() == repo.lower() and row.get("head") == sha
                and native_path(row.get("transcript", ""), session)
                and native_merges(row["transcript"]).get(row.get("native_id"))
                    == dict(workflow=row.get("workflow"), repo=row["repo"], head=sha)):
            run_id = str(scope.get("deployment_run_id") or "")
            if not run_id.isdecimal():
                continue
            run = gh(["api", f"repos/{repo}/actions/runs/{run_id}"])
            if (isinstance(run, dict) and run.get("head_sha") == sha and run.get("status") == "completed"
                    and run.get("conclusion") == "success"
                    and run.get("path") == ".github/workflows/" + row["workflow"]):
                return True
    return False


def verified(receipt, now=None):
    import data_broker
    at = instant(receipt.get("at"))
    now = now or dt.datetime.now(dt.timezone.utc)
    return (receipt.get("t") == "data-broker-result" and data_broker.verify_result_receipt(receipt)
            and at is not None and 0 <= (now - at).total_seconds() <= MAX_AGE)


def action(receipt):
    if assess(receipt) not in ("hard", "srm"):
        return "none"
    rows = receipt.get("result") or []
    scope = scope_of(receipt)
    if "switch" not in scope:
        return "none"
    if scope.get("switch"):
        if not any(r.get("switch_state") == "zero" and r.get("still_broken") is True
                   for r in rows if isinstance(r, dict)):
            return "switch-off"
    return "revert"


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


def github(cwd):
    import connector_registry as cr
    routes, _, _ = cr.resolve("github.read", cwd)
    if not any(not r.get("blocker") for r in routes):
        raise RuntimeError("no authorized GitHub route")
    env = dict(os.environ, GH_HOST="github.com")
    profile = cr.cli_profile("gh", cwd)
    if profile:
        env["GH_CONFIG_DIR"] = str(Path(profile).expanduser())
    def run(args):
        got = subprocess.run(["gh", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
        if got.returncode:
            raise RuntimeError("GitHub operation failed")
        try:
            return json.loads(got.stdout)
        except ValueError:
            return got.stdout.strip()
    return run


def repository_matches(cwd, repo):
    import connector_registry as cr
    origin = cr.origin(cwd)
    match = re.search(r"github\.com[/:]([^/\s]+/[^/\s]+?)(?:\.git)?$", origin or "")
    return bool(match and match[1].lower() == str(repo).lower())


def dispatch_result(receipt, cwd):
    """Home-runner entry; ordinary read results are no-ops. Every write rechecks its evidence."""
    scope = scope_of(receipt)
    if not scope.get("original_pr"):
        return "guarded rollback: not a rollout observation"
    if not verified(receipt):
        return "guarded rollback: refused invalid or stale home receipt"
    if not repository_matches(cwd, scope.get("repo")):
        return "guarded rollback: refused; receipt repository differs from the checked-out origin"
    decision = action(receipt)
    if decision == "none":
        return "guarded rollback: no action (soft, incomplete or shared signal)"
    gh = github(cwd)
    if not owned_merge(receipt, cwd, gh):
        return "guarded rollback: refused; original native merge ownership unproved"
    guard = dl._guard()
    owner = scope.get("session_id") or receipt.get("session_id")
    original = str(scope["original_pr"])
    held = guard.guarded_rollback_hold(dict(cwd=str(cwd), session_id=owner), cwd,
                                      scope["repo"], original, guard.monitoring_pr(original, scope["repo"]), receipt)
    if held:
        return "guarded rollback: held: " + held
    if decision == "switch-off":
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
    table, field, key, value = [str(spec.get(k) or "") for k in ("table", "field", "key", "value")]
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
    if not isinstance(matches, list) or len(matches) != 1 or str(matches[0].get(key)) != value:
        return "guarded rollback: refused; named switch does not resolve to exactly one row"
    if cr.quiet_block(cr.route_windows(root, raw), cr.quiet_now(), project):
        return "guarded rollback: deferred by connector quiet window"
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
    return "guarded rollback: named switch set to 0; await signed request-path recovery check"


def queue_revert(receipt, cwd, gh):
    """Create an exact Git revert in isolation, then ask the merge guard before queueing."""
    scope = scope_of(receipt)
    repo, original, sha = scope["repo"], str(scope["original_pr"]), scope["original_merge_sha"]
    branch = "guarded-revert/" + original + "-" + sha[:12]
    found = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "all", "--json", "number,state,headRefOid"])
    if not isinstance(found, list):
        return "guarded rollback: blocked; revert inventory unreadable"
    if found and found[0].get("state") == "MERGED":
        return "guarded rollback: revert already merged; verify recovery"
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
        pushed = False
        try:
            parents = git("show", "-s", "--format=%P", sha).split()
            subprocess.run(["git", "-C", str(tree), "revert", "--no-edit",
                *(["-m", "1"] if len(parents) > 1 else []), sha], check=True,
                capture_output=True, text=True, timeout=30)
            subprocess.run(["git", "-C", str(tree), "push", "origin", "HEAD:" + branch],
                           check=True, capture_output=True, text=True, timeout=30)
            pushed = True
            body = "Guarded rollback of #" + original + ". Confirmed " + assess(receipt) + "; signed home evidence retained."
            gh(["pr", "create", "--repo", repo, "--base", default, "--head", branch,
                "--title", "Revert #" + original + " after confirmed rollout failure", "--body", body])
        except Exception:
            # Preserve failed/conflicted unique work for the task owner, never delete a partial revert.
            raise RuntimeError("guarded revert creation failed; preserved its recovery worktree") from None
        found = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "open",
                    "--json", "number,state,headRefOid"])
    if len(found) != 1:
        return "guarded rollback: blocked; revert PR is not unique"
    pr = found[0]
    command = "gh pr merge " + str(pr["number"]) + " -R github.com/" + repo + " --squash --match-head-commit " + pr["headRefOid"]
    guard = dl._guard()
    payload = {"cwd": str(cwd), "session_id": scope.get("session_id") or receipt["session_id"],
               "tool_input": {"command": command}}
    ok, reason = guard.guarded_rollback_merge(payload, command, command.split(), cwd, repo,
                                             str(pr["number"]), receipt=receipt)
    if not ok:
        if any(term in reason for term in ("landing-gate", "check", "merge state", "mergeable")):
            return start_verifier(receipt, cwd, repo, original, branch, pr, reason)
        return "guarded rollback: revert #" + str(pr["number"]) + " pending: " + reason
    gh(shlex.split(command)[1:])
    return "guarded rollback: revert #" + str(pr["number"]) + " queued at " + pr["headRefOid"][:12]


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
        + "whose guard validates original native ownership, signed HARD/SRM proof, holds and exact inverse tree. "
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("capture", "dispatch"))
    parser.add_argument("--file", required=True)
    parser.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args()
    data = json.loads(Path(args.file).read_text())
    if args.command == "capture":
        print("native merge receipts:", capture_merges(data))
    else:
        print(dispatch_result(data, args.cwd))
    return 0


if __name__ == "__main__":
    sys.exit(main())
