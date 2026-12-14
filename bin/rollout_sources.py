#!/usr/bin/env python3
"""Fixed home-side history reads for rollout confounders; never a mutation runner.

Project workflow names, blob IDs and provider components belong in private templates.
Missing, capped or malformed source history produces an incomplete signed observation.
"""
import datetime as dt
import re

ADAPTERS = {"github-deploy-history": ("github.read", "rollout-deploy-history"),
            "provider-status-history": ("provider-status.read", "rollout-provider-history")}
COMMON_COLUMNS = {"window_start", "window_end", "coverage_start", "read_complete", "source_gap_count"}
DEPLOY_COLUMNS = COMMON_COLUMNS | {"other_deploy_count", "other_code_change_count"}
PROVIDER_COLUMNS = COMMON_COLUMNS | {"providers_expected", "providers_checked", "provider_incident_count",
                                    "provider_maintenance_count"}
# Official public owner sources only. No URL, path or component comes from the worker.
STATUS_HOSTS = {"status.supabase.com", "www.cloudflarestatus.com"}


class Deferred(Exception):
    """A quiet-window transition pauses the entire read until it can be retried."""


def schema(adapter):
    columns = DEPLOY_COLUMNS if adapter == "github-deploy-history" else PROVIDER_COLUMNS
    return {c: ({"type": "string", "format": "date-time"} if c in ("window_start", "window_end", "coverage_start")
                else {"type": "boolean"} if c == "read_complete" else {"type": "integer"}) for c in columns}


def utc(value):
    result = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() != dt.timedelta():
        raise ValueError("history timestamps must be UTC")
    return result


def validate(template):
    adapter = template["adapter"]
    capability, role = ADAPTERS[adapter]
    if template.get("capability") != capability or template.get("role") != role:
        raise ValueError("history adapter capability/role mismatch")
    if template.get("bindings") != "rollout-checkpoint" or template.get("query") != adapter:
        raise ValueError("history adapter needs its fixed checkpoint recipe")
    columns = DEPLOY_COLUMNS if adapter == "github-deploy-history" else PROVIDER_COLUMNS
    if set(template.get("columns", [])) != columns:
        raise ValueError("history result columns must be the fixed aggregate set")
    if template.get("schema") != schema(adapter):
        raise ValueError("history result needs the fixed typed aggregate schema")
    if adapter == "github-deploy-history":
        workflows = template.get("workflows")
        if not isinstance(workflows, list) or not 1 <= len(workflows) <= 8:
            raise ValueError("history needs bounded source-owned workflows")
        seen = set()
        for workflow in workflows:
            if not isinstance(workflow, dict):
                raise ValueError("workflow recipe must be an object")
            name = workflow.get("file", "")
            if not re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", name) or name in seen:
                raise ValueError("invalid/duplicate workflow file")
            seen.add(name)
            if not re.fullmatch(r"[0-9a-f]{40}", workflow.get("blob_sha", "")):
                raise ValueError("workflow recipe needs its verified source blob")
            jobs = workflow.get("mutation_jobs")
            if not isinstance(jobs, list) or not 1 <= len(jobs) <= 30:
                raise ValueError("workflow needs bounded mutation jobs")
            for job in jobs:
                if not isinstance(job, dict):
                    raise ValueError("mutation job recipe must be an object")
                if not isinstance(job.get("name"), str) or not 1 <= len(job["name"]) <= 200:
                    raise ValueError("mutation job needs its exact source name")
                steps = job.get("steps")
                if not isinstance(steps, list) or not 1 <= len(steps) <= 30 or any(
                        not isinstance(s, str) or not 1 <= len(s) <= 200 for s in steps):
                    raise ValueError("mutation steps need exact source names")
    else:
        providers = template.get("providers")
        if not isinstance(providers, list) or not 1 <= len(providers) <= 8:
            raise ValueError("history needs bounded named providers")
        seen = set()
        for provider in providers:
            if not isinstance(provider, dict):
                raise ValueError("provider recipe must be an object")
            host = provider.get("host")
            if host not in STATUS_HOSTS or host in seen:
                raise ValueError("provider must be a distinct official public source")
            seen.add(host)
            components = provider.get("components")
            if not isinstance(components, list) or not 1 <= len(components) <= 100 or any(
                    not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(c)) for c in components):
                raise ValueError("provider needs source-verified component IDs including its region")


def empty(template):
    start, end = map(utc, template["window"])
    if start >= end or template.get("day_offset", 0):
        raise ValueError("history requires current elapsed assessment window")
    row = {"window_start": start.isoformat(), "window_end": end.isoformat(),
           "coverage_start": (start - dt.timedelta(minutes=15)).isoformat(),
           "read_complete": False, "source_gap_count": 0}
    if template["adapter"] == "github-deploy-history":
        row.update(other_deploy_count=0, other_code_change_count=0)
    else:
        row.update(providers_expected=len(template["providers"]), providers_checked=0,
                   provider_incident_count=0, provider_maintenance_count=0)
    return row


def incomplete(template):
    row = empty(template)
    row["source_gap_count"] = 1
    return row


def validate_result(template, rows):
    expected = empty(template)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or not expected.keys() <= rows[0].keys():
        raise ValueError("history result requires one complete aggregate row")
    row = rows[0]
    for key, value in expected.items():
        if key in ("window_start", "window_end", "coverage_start"):
            if utc(row[key]) != utc(value):
                raise ValueError("history result window differs from bound assessment")
        elif key == "read_complete":
            if not isinstance(row[key], bool):
                raise ValueError("history completeness type mismatch")
        elif not isinstance(row[key], int) or isinstance(row[key], bool) or row[key] < 0:
            raise ValueError("history counters must be nonnegative integers")
    if row["read_complete"] and row["source_gap_count"]:
        raise ValueError("history cannot be complete with source gaps")


def overlap(item, start, end):
    """Started operations may have mutated even when failed/cancelled/still running."""
    began = item.get("started_at")
    if not began:
        if item.get("status") in ("queued", "waiting", "pending") or item.get("conclusion") == "skipped":
            return False
        raise ValueError("operation timeline missing")
    began = utc(began)
    ended = utc(item["completed_at"]) if item.get("completed_at") else end
    if ended < began:
        raise ValueError("operation timeline reversed")
    return began <= end and ended >= start


class Budget:
    def __init__(self, get, limit=100):
        self.get, self.left = get, limit

    def __call__(self, path):
        self.left -= 1
        if self.left < 0:
            raise ValueError("source call budget exhausted")
        return self.get(path)


def pages(get, path, field, *, limit=10):
    """Read to actual exhaustion, checking total_count and duplicates; never stop at created_at."""
    rows, seen, total = [], set(), None
    for page in range(1, limit + 1):
        body = get(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
        batch = body.get(field) if isinstance(body, dict) else None
        count = body.get("total_count") if isinstance(body, dict) else None
        if not isinstance(batch, list) or not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError("source pagination contract missing")
        if total is not None and count != total:
            raise ValueError("source changed during pagination")
        total = count
        for row in batch:
            rid = row.get("id") if isinstance(row, dict) else None
            if not isinstance(rid, int) or isinstance(rid, bool) or rid in seen:
                raise ValueError("source pagination repeated or malformed")
            seen.add(rid)
            rows.append(row)
        if len(batch) < 100:
            if len(rows) != total:
                raise ValueError("source truncated results")
            return rows
    raise ValueError("source history exceeds bounded pagination")


def deploy_history(template, scope, get):
    """Aggregate exact mutation-step overlap across all available workflow runs and attempts."""
    row = empty(template)
    # Workflow API exhaustion is not proof of complete deployment/code-change history:
    # intermediate default-ref moves and out-of-band provider writes remain unobserved.
    # Keep this diagnostic incomplete until a source-backed coverage contract joins them.
    row["source_gap_count"] = 1
    start, end = utc(row["coverage_start"]), utc(row["window_end"])
    other, code, original_seen = set(), set(), set()
    try:
        repo = scope["repo"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("invalid repository binding")
        original = (int(scope["original_deploy_run_id"]), int(scope["original_deploy_run_attempt"]))
        if min(original) < 1:
            raise ValueError("owning deployment run/attempt missing")
        original_jobs = scope["original_deploy_job_ids"]
        if not isinstance(original_jobs, list) or not original_jobs or any(
                not isinstance(j, int) or isinstance(j, bool) or j < 1 for j in original_jobs):
            raise ValueError("owning mutation job identities missing")
        get = Budget(get)
        prefix = "repos/" + repo
        for recipe in template["workflows"]:
            runs = pages(get, prefix + "/actions/workflows/" + recipe["file"] + "/runs", "workflow_runs")
            for run in runs:
                attempts = run.get("run_attempt")
                sha = run.get("head_sha", "")
                if not isinstance(attempts, int) or not 1 <= attempts <= 20 or not re.fullmatch(r"[0-9a-f]{40}", sha):
                    raise ValueError("run attempt/source metadata missing")
                # A workflow changed since source review may add mutation steps. Fail closed.
                blob = get(prefix + "/contents/.github/workflows/" + recipe["file"] + "?ref=" + sha)
                if not isinstance(blob, dict) or blob.get("sha") != recipe["blob_sha"]:
                    raise ValueError("workflow source differs from reviewed recipe")
                for attempt in range(1, attempts + 1):
                    jobs = pages(get, prefix + f"/actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
                    for job in jobs:
                        if job.get("head_sha") != sha or job.get("run_id") != run["id"]:
                            raise ValueError("attempt job identity/source mismatch")
                        if (run["id"], attempt) == original and sha == scope["original_merge_sha"]:
                            original_seen.add(job["id"])
                        recipe_job = next((j for j in recipe["mutation_jobs"] if j["name"] == job.get("name")), None)
                        if not recipe_job:
                            continue
                        steps = job.get("steps")
                        if not isinstance(steps, list):
                            raise ValueError("mutation step history missing")
                        for name in recipe_job["steps"]:
                            step = next((s for s in steps if s.get("name") == name), None)
                            if step is None:
                                if job.get("conclusion") == "skipped" or job.get("status") in ("queued", "waiting", "pending"):
                                    continue
                                raise ValueError("reviewed mutation step absent")
                            own = (run["id"], attempt) == original and job["id"] in original_jobs
                            if overlap(step, start, end) and not own:
                                other.add((run["id"], attempt, job["id"], name))
                                if sha != scope["original_merge_sha"]:
                                    code.add(sha)
                if run["id"] == original[0] and sha != scope["original_merge_sha"]:
                    raise ValueError("owning deploy run SHA mismatch")
            # A concurrent rerun/new dispatch must not leave an older clean snapshot eligible.
            after = pages(get, prefix + "/actions/workflows/" + recipe["file"] + "/runs", "workflow_runs")
            state = lambda values: [(r.get("id"), r.get("run_attempt"), r.get("updated_at"), r.get("status")) for r in values]
            if state(after) != state(runs):
                raise ValueError("workflow changed while reading history")
        if not set(original_jobs) <= original_seen:
            raise ValueError("owning mutation jobs absent from complete history")
        row["read_complete"] = row["source_gap_count"] == 0
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, OSError):
        row["source_gap_count"] += 1
    row.update(other_deploy_count=len(other), other_code_change_count=len(code))
    return row


def provider_history(template, get):
    """Read histories and live unresolved sets. Capped history is never evidence of absence."""
    row = empty(template)
    start, end = utc(row["coverage_start"]), utc(row["window_end"])
    for provider in template["providers"]:
        try:
            host = provider["host"]
            # Supabase's custom public frontend exposes this compatible payload, but no
            # owner contract establishing exhaustive history/cursor semantics was verified.
            if host != "www.cloudflarestatus.com":
                row["source_gap_count"] += 1
            expected = set(provider["components"])
            summary = get(host, "/api/v2/summary.json")
            components = summary.get("components")
            if not isinstance(components, list) or not expected <= {c.get("id") for c in components}:
                raise ValueError("configured region/service component coverage missing")
            for maintenance in (False, True):
                field = "scheduled_maintenances" if maintenance else "incidents"
                path = "/api/v2/scheduled-maintenances" if maintenance else "/api/v2/incidents"
                history = get(host, path + ".json").get(field)
                live = get(host, path + ("/active.json" if maintenance else "/unresolved.json")).get(field)
                if not isinstance(history, list) or not isinstance(live, list):
                    raise ValueError("provider history unavailable")
                # The official contract is 50 most recent, with no documented cursor.
                # Exhaustion below the cap is provable; crossing the window in a full page isn't.
                if len(history) >= 50:
                    row["source_gap_count"] += 1
                unique = {}
                for item in [*history, *live]:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                        raise ValueError("provider history identity missing")
                    unique[item["id"]] = item
                for item in unique.values():
                    began = item.get("scheduled_for") if maintenance else item.get("started_at")
                    ended = item.get("scheduled_until") if maintenance else item.get("resolved_at")
                    if not began or (maintenance and not ended):
                        raise ValueError("provider history timing incomplete")
                    began, ended = utc(began), utc(ended) if ended else end
                    if began > ended:
                        raise ValueError("provider history timing reversed")
                    affected = item.get("components")
                    # Missing component attribution is treated as potentially relevant, never healthy.
                    relevant = not isinstance(affected, list) or not affected or bool(expected & {
                        c.get("id") if isinstance(c, dict) else c for c in affected})
                    if relevant and began <= end and ended >= start:
                        row["provider_maintenance_count" if maintenance else "provider_incident_count"] += 1
            row["providers_checked"] += 1
        except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, OSError):
            row["source_gap_count"] += 1
    row["read_complete"] = row["source_gap_count"] == 0 and row["providers_checked"] == row["providers_expected"]
    return row
