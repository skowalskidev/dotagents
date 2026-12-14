#!/usr/bin/env python3
"""Confounder history fixtures: fail-closed coverage, exact attempts and no live calls."""
import copy
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import rollout_sources as rs
import data_broker as db

failures = []
def check(value, message):
    if not value:
        failures.append(message)

AT = dt.datetime(2026, 12, 15, 3, 5, tzinfo=dt.timezone.utc)
SHA, OTHER, BLOB = "a" * 40, "b" * 40, "c" * 40
WINDOW = ["2026-12-15T02:00:00+00:00", "2026-12-15T03:00:00+00:00"]
def template(adapter):
    capability, role = rs.ADAPTERS[adapter]
    return dict(id="fixture.history.v1", capability=capability, role=role, adapter=adapter,
                query=adapter, cost="unmetered", bindings="rollout-checkpoint", window=WINDOW,
                columns=sorted(rs.DEPLOY_COLUMNS if adapter == "github-deploy-history" else rs.PROVIDER_COLUMNS),
                schema=rs.schema(adapter))

DEPLOY = template("github-deploy-history")
DEPLOY["workflows"] = [{"file": "deploy.yml", "blob_sha": BLOB,
                        "mutation_jobs": [{"name": "database", "steps": ["Apply migrations"]}]}]
PROVIDER = template("provider-status-history")
PROVIDER["providers"] = [{"host": "www.cloudflarestatus.com", "components": ["region-service"]}]
SCOPE = dict(repo="fixture/repo", original_merge_sha=SHA, exposed_at=WINDOW[0],
             original_deploy_run_id=1, original_deploy_run_attempt=1, original_deploy_job_ids=[101])
for t in (DEPLOY, PROVIDER):
    check(db.validate_templates([t]) == [t], "valid fixed history recipe refused")
for delta in ({"query": "GET arbitrary"}, {"role": "rollout-telemetry"}, {"capability": "github.write"},
              {"schema": {}}, {"columns": ["email"]}):
    bad = dict(DEPLOY, **delta)
    try:
        db.validate_templates([bad]); check(False, "invalid fixed recipe admitted " + str(delta))
    except ValueError:
        pass
for providers in ([{"host": "attacker.invalid", "components": ["x"]}],
                  [{"host": "www.cloudflarestatus.com", "components": []}],
                  PROVIDER["providers"] * 2):
    try:
        db.validate_templates([dict(PROVIDER, providers=providers)])
        check(False, "unknown/empty/duplicate status source admitted")
    except ValueError:
        pass

def workflow(rid=1, sha=SHA, attempts=1, status="completed"):
    return dict(id=rid, head_sha=sha, run_attempt=attempts, status=status, updated_at=WINDOW[1], created_at="2020-01-01T00:00:00Z")
def job(rid=1, jid=101, sha=SHA, began="2026-12-15T01:55:00Z", ended="2026-12-15T02:05:00Z", conclusion="success"):
    return dict(id=jid, run_id=rid, head_sha=sha, name="database", steps=[dict(name="Apply migrations",
                started_at=began, completed_at=ended, status="completed" if ended else "in_progress", conclusion=conclusion)])
def github(runs, jobs, blob=BLOB, truncated=False):
    def get(path):
        if "/contents/" in path:
            return {"sha": blob}
        if "/actions/workflows/" in path:
            return {"total_count": len(runs) + int(truncated), "workflow_runs": copy.deepcopy(runs)}
        if "/jobs?" in path:
            rid, attempt = path.split("/runs/")[1].split("/attempts/")
            attempt = int(attempt.split("/")[0])
            rows = copy.deepcopy(jobs.get((int(rid), attempt), []))
            return {"total_count": len(rows), "jobs": rows}
        raise AssertionError("unexpected GET " + path)
    return get

base_get = github([workflow()], {(1, 1): [job()]})
row = rs.deploy_history(DEPLOY, SCOPE, base_get)
check(not row["read_complete"] and row["source_gap_count"] == 1 and row["other_deploy_count"] == 0,
      "workflow exhaustion asserted global ref/deploy coverage or exact owning job not excluded")
check(row["window_start"] == WINDOW[0] and row["coverage_start"] == "2026-12-15T01:45:00+00:00", "source window shifted away from assessment")
for ended, conclusion in ((None, None), ("2026-12-15T02:05:00Z", "failure"), ("2026-12-15T02:05:00Z", "cancelled")):
    get = github([workflow(), workflow(2, OTHER, status="in_progress")],
                 {(1, 1): [job()], (2, 1): [job(2, 201, OTHER, "2026-12-15T01:30:00Z", ended, conclusion)]})
    row = rs.deploy_history(DEPLOY, SCOPE, get)
    check(not row["read_complete"] and row["other_deploy_count"] == row["other_code_change_count"] == 1,
          "older-started partial/failed/inprogress mutation omitted")
row = rs.deploy_history(DEPLOY, SCOPE, github([workflow(attempts=2)], {(1, 1): [job()], (1, 2): [job(jid=102)]}))
check(row["other_deploy_count"] == 1 and row["other_code_change_count"] == 0, "same-SHA rerun was exempted")
row = rs.deploy_history(DEPLOY, SCOPE, github([workflow()], {(1, 1): [job(), job(jid=102)]}))
check(row["other_deploy_count"] == 1, "unproven job in owning run was exempted")
for get in (github([workflow()], {(1, 1): [job()]}, truncated=True),
            github([workflow()], {(1, 1): [job()]}, blob=OTHER),
            github([workflow()], {}), lambda path: (_ for _ in ()).throw(OSError("fixture"))):
    row = rs.deploy_history(DEPLOY, SCOPE, get)
    check(not row["read_complete"] and row["source_gap_count"] > 1, "missing/truncated/drifted history not distinguished from known coverage gap")
row = rs.deploy_history(DEPLOY, {**SCOPE, "original_deploy_job_ids": [999]}, base_get)
check(not row["read_complete"], "unobserved original job cleared")
changed = [False]
def changing(path):
    result = base_get(path)
    if "/actions/workflows/" in path:
        if changed[0]:
            result["workflow_runs"][0]["run_attempt"] = 2
        changed[0] = True
    return result
check(not rs.deploy_history(DEPLOY, SCOPE, changing)["read_complete"], "concurrent rerun retained clear history")
try:
    rs.pages(lambda path: {"total_count": 101, "jobs": [{"id": i} for i in range(100)]}, "fixed", "jobs")
    check(False, "repeated full page admitted")
except ValueError:
    pass

def event(eid="incident", start="2026-12-15T01:50:00Z", end="2026-12-15T02:30:00Z", maintenance=False):
    result = dict(id=eid, started_at=start, resolved_at=end, components=[{"id": "region-service"}])
    if maintenance:
        result.update(scheduled_for=start, scheduled_until=end)
    return result
def status(incidents=None, maintenance=None, *, live=None):
    def get(host, path):
        if path.endswith("summary.json"):
            return {"components": [{"id": "region-service"}], "status": {"indicator": "none"}}
        if "scheduled-maintenances" in path:
            return {"scheduled_maintenances": maintenance or []}
        return {"incidents": live or [] if "unresolved" in path else incidents or []}
    return get
row = rs.provider_history(PROVIDER, status())
check(row["read_complete"] and row["providers_expected"] == row["providers_checked"] == 1, "uncapped complete official source not recognized")
row = rs.provider_history(PROVIDER, status([event()]))
check(row["read_complete"] and row["provider_incident_count"] == 1, "resolved window incident hidden by current green")
row = rs.provider_history(PROVIDER, status(maintenance=[event(maintenance=True)]))
check(row["provider_maintenance_count"] == 1, "overlapping maintenance omitted")
row = rs.provider_history(PROVIDER, status([event(str(i)) for i in range(50)]))
check(not row["read_complete"] and row["source_gap_count"] > 0, "capped 50 recent events proved historical absence")
bad = event(maintenance=True); del bad["scheduled_until"]
check(not rs.provider_history(PROVIDER, status(maintenance=[bad]))["read_complete"], "unknown maintenance timing cleared")
bad = event(); del bad["started_at"]; bad["created_at"] = WINDOW[1]
check(not rs.provider_history(PROVIDER, status([bad]))["read_complete"], "retrospective created_at substituted for incident start")
unscoped = event(); del unscoped["components"]
check(rs.provider_history(PROVIDER, status([unscoped]))["provider_incident_count"] == 1, "unscoped incident silently ignored")
check(not rs.provider_history(dict(PROVIDER, providers=[{"host": "status.supabase.com", "components": ["region-service"]}]), status())["read_complete"],
      "undocumented custom history contract was asserted complete")
check(not rs.provider_history(PROVIDER, lambda host, path: (_ for _ in ()).throw(OSError("fixture")))["read_complete"], "failed provider read cleared")
check(not rs.provider_history(PROVIDER, lambda host, path: {"components": ["malformed"]})["read_complete"],
      "malformed component payload did not become incomplete evidence")

CONFIG = dict(version=1, task="history-fixture", terminal="fixture/t1", terminal_birth=1, session_id="fixture",
              cwd="/fixture/repo", origin="https://example.invalid/fixture/repo", boundary="work", project="fixture",
              expires="2026-12-15T09:00:00Z", rollout_scope=SCOPE, templates=[PROVIDER])
class Registry:
    origin = staticmethod(lambda cwd: CONFIG["origin"])
    resolve = staticmethod(lambda *a, **k: ([dict(provider="provider-status", route="public-history", kind="api")], "work", "fixture"))
    locate = staticmethod(lambda *a: ({}, dict(readOnly=True, publicStatusHosts=["www.cloudflarestatus.com"]), "fixture"))
    route_windows = staticmethod(lambda *a: [])
    quiet_block = staticmethod(lambda *a: None)
    secret_location = staticmethod(lambda raw: raw.get("secret"))
    record = staticmethod(lambda *a, **k: None)
calls = []
class Response:
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self, size): return json.dumps(self.value).encode()
def opener(req, **kwargs):
    calls.append(req)
    check(req.get_method() == "GET" and req.data is None and not req.has_header("Authorization"), "status request used credentials or mutation")
    from urllib.parse import urlparse
    return Response(status()("www.cloudflarestatus.com", urlparse(req.full_url).path))
result = db.execute_template(CONFIG, PROVIDER, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "ran" and result["rows"][0]["read_complete"] and len(calls) == 5, "account-free fixed GET route failed")
with mock.patch.object(Registry, "quiet_block", return_value=True):
    result = db.execute_template(CONFIG, PROVIDER, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "deferred" and len(calls) == 5, "connector quiet window made an HTTP call")
with mock.patch.object(Registry, "locate", return_value=({}, {"readOnly": True, "publicStatusHosts": ["www.cloudflarestatus.com"], "secret": {"path": "not-read"}}, "fixture")):
    result = db.execute_template(CONFIG, PROVIDER, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "refused" and len(calls) == 5, "public route consumed secret metadata")
clock = iter([AT, AT, AT.replace(minute=25)])
result = db.execute_template(CONFIG, PROVIDER, registry=Registry, opener=opener, clock=lambda: next(clock))
check(result["verdict"] == "deferred" and len(calls) == 5, "quiet transition mid-read was signed as finished")

gh_calls = []
def gh(args):
    gh_calls.append(args)
    check(len(args) == 2 and args[0] == "api" and args[1].startswith("repos/fixture/repo/"), "history adapter emitted non-GET argument shape")
    return base_get(args[1])
gh.route = {"provider": "github", "route": "native-read"}
with mock.patch("guarded_rollback.github", return_value=gh) as helper:
    result = db.execute_template(CONFIG, DEPLOY, registry=Registry, opener=opener, now=AT)
check(helper.call_args.kwargs == {"capability": "github.read"} and gh_calls and result["verdict"] == "ran",
      "deployment reader did not use scoped read-only native helper")

# An unsuccessful newest read receives a signed veto; direct worker delivery requires no chat turn.
with tempfile.TemporaryDirectory() as directory, mock.patch("guarded_rollback.dispatch_result") as dispatch:
    delivered = []
    broker = db.TaskBroker(CONFIG, execute=lambda *a, **kw: {"verdict": "refused", "reason": "fixture failure"},
                           send=lambda terminal, body: delivered.append((terminal, body)), now=lambda: AT,
                           log=str(Path(directory) / "receipts.jsonl"), key=b"fixture-only")
    broker.collect("DATA REQUEST:\n- capability: provider-status.read | query: template:fixture.history.v1 | answers: source check | why: checkpoint | checkpoint-minutes: 60\n", 1)
    broker.step()
    records = [json.loads(s) for s in Path(broker.log).read_text().splitlines()]
    receipts = [r for r in records if r.get("t") == "data-broker-result"]
    check(len(receipts) == 1 and db.verify_result_receipt(receipts[0], b"fixture-only"), "failed read lacks signed source receipt")
    check(not receipts[0]["result"][0]["read_complete"] and receipts[0]["result"][0]["source_gap_count"] > 0,
          "failed newest read did not veto old clear")
    check(len(delivered) == 1 and delivered[0][0] == "fixture/t1" and dispatch.call_count == 1,
          "failure receipt did not reach worker and mitigation re-evaluation")
    broker.execute = lambda *a, **kw: {"verdict": "ran", "rows": [{"window_start": "wrong"}], "route": {"provider": "fixture", "route": "fixture"}}
    # Missing fields must be treated as a malformed history result, not an old-clear refresh.
    broker.collect("DATA REQUEST:\n- capability: provider-status.read | query: template:fixture.history.v1 | answers: source check | why: checkpoint | checkpoint-minutes: 60 | request-id: again\n", 2)
    broker.step()
    records = [json.loads(s) for s in Path(broker.log).read_text().splitlines()]
    receipts = [r for r in records if r.get("t") == "data-broker-result"]
    check(len(receipts) == 2 and receipts[-1]["result"][0]["source_gap_count"] > 0 and dispatch.call_count == 2,
          "malformed newest result did not produce signed veto")

if failures:
    print("\n".join("FAIL: " + f for f in failures))
    raise SystemExit(1)
print("rollout_sources: PASS")
