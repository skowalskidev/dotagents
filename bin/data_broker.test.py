#!/usr/bin/env python3
"""Tests for bin/data_broker.py: a remote session's DATA REQUEST gets a redacted result sent back to its
terminal; a write, a credential ask or an unknown capability is refused; the
hand-back line counts the reads."""
import datetime as dt
import importlib.util
import os
import sys
import tempfile

spec = importlib.util.spec_from_file_location(
    "db", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_broker.py"))
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


SCREEN = """working on the PR...
DATA REQUEST:
- capability: supabase.read | query: select count(*) from waits where created_at > now() - interval '7 days' | answers: how many waits last week | why: sizes the retry budget
- capability: supabase.read | query: update waits set done = true | answers: none | why: cleanup
- capability: github.read | query: the deploy token for the repo | answers: auth | why: push

next prompt >"""
FAKE_KEY = "sk" + "_live_" + "x" * 16  # built at runtime so the secret scan never sees a key shape
AT = dt.datetime(2026, 12, 1, 10, 5, tzinfo=dt.timezone.utc)
known = lambda cap: cap in ("supabase.read",)

with tempfile.TemporaryDirectory() as d:
    log = os.path.join(d, "requests.jsonl")
    got = db.gate(SCREEN, "finish-12", "box/t9", log, known, AT)
    check([r["verdict"] for r in got] == ["run", "refused", "refused"], f"verdicts {[r['verdict'] for r in got]}")
    check("read-only" in got[1]["reason"], f"the write was refused for {got[1]['reason']}")
    check("credential" in got[2]["reason"], f"the credential ask was refused for {got[2]['reason']}")
    check(db.gate(SCREEN, "other", "box/t9", log, known, AT.replace(minute=25))[0]["verdict"] == "run", "a read waits for no minute of the hour")
    unknown = db.verdict({"capability": "stripe.read", "query": "list refunds", "answers": "refund count"}, known, AT)
    check(unknown[0] == "refused" and "no route" in unknown[1], f"an unknown capability gave {unknown}")

    sent = []
    text = db.reply("finish-12", "box/t9", "42 waits; contact ops@example.com, key " + FAKE_KEY,
                    log, send=lambda t, m: sent.append((t, m)))
    check(sent and sent[0][0] == "box/t9", "the result was not sent to the requesting terminal")
    check("42 waits" in text and "[email]" in text and "[secret]" in text
          and "example.com" not in text and "sk_live" not in text, f"redaction failed: {text}")
    line = db.count("finish-12", log)
    check(line.startswith("used the home machine for 1 data requests") and "how many waits last week" in line,
          f"hand-back line {line!r}")
    check(db.count("nothing", log) == "used the home machine for 0 data requests", "a task with no reads counted some")
    check(db.parse("no block here") == [], "text with no block parsed as requests")

# A secret's value is never probed: the digest clause is refused and noted, the rest of the read still runs,
# and a read that is only a probe is redirected to code or the non-secret owner.
PROBE = """DATA REQUEST:
- capability: supabase.read | query: count budget rows this month and compare the digest of CASH_MONTH_BUDGET to sha256 of 500 | answers: is the monthly budget set | why: sizes the cap
- capability: supabase.read | query: list secrets with their digests | answers: which keys are set | why: drift
- capability: supabase.read | query: print the value of CASH_MONTH_BUDGET | answers: the budget | why: cap

"""
with tempfile.TemporaryDirectory() as d:
    notes = os.path.join(d, "notes.md")
    got = db.gate(PROBE, "sre-7", "box/t3", os.path.join(d, "r.jsonl"), known, AT, notes=notes)
    check(got[0]["verdict"] == "run" and got[0]["query"] == "count budget rows this month"
          and any("digest" in p for p in got[0].get("refused", [])), f"the probe was not cut from the read: {got[0]}")
    check("non-secret owner" in got[0]["reason"], f"the refused part's reason: {got[0]['reason']}")
    check([r["verdict"] for r in got[1:]] == ["redirected", "redirected"], f"probe-only reads gave {[r['verdict'] for r in got[1:]]}")
    written = open(notes).read() if os.path.exists(notes) else ""
    check(written.count("refused") == 3 and "compare the digest of CASH_MONTH_BUDGET" in written,
          f"notes.md did not record each refusal: {written!r}")
    plain = db.gate(SCREEN, "x", "box/t9", os.path.join(d, "r.jsonl"), known, AT, notes=notes)
    check(all("refused" not in r for r in plain) and open(notes).read() == written,
          "a read with no secret probe was cut or noted")

# The split-capability path, end to end: a server task needing a prod read and a signed-in page stays on the
# server, files ONE request, and gets a redacted result; an action in the browser and a secret value are refused.
SPLIT = """DATA REQUEST:
- capability: supabase.read | query: count paid rows today | answers: did today's payments land | why: verifies the PR
- capability: browser.read | query: open the billing dashboard and read the plan name | answers: which plan | why: copy
- capability: browser.read | query: click Upgrade and pay | answers: none | why: test
- capability: cli.gh.read | query: list open PRs on the repo | answers: is a fix open | why: dedupe
- capability: supabase.read | query: print the value of the service key | answers: auth | why: none

"""
known2 = lambda cap: cap in ("supabase.read", "browser.read", "cli.gh.read")
with tempfile.TemporaryDirectory() as d:
    log = os.path.join(d, "r.jsonl")
    got = db.gate(SPLIT, "split-1", "box/t4", log, known2, AT, notes=os.path.join(d, "n.md"))
    check([r["verdict"] for r in got] == ["run", "run", "refused", "run", "redirected"],
          f"split verdicts {[r['verdict'] for r in got]}")
    check("signed-in page" in got[2]["reason"], f"browser action reason: {got[2]['reason']}")
    check(got[4].get("refused") and "never read" in got[4]["reason"], f"the secret value was not refused: {got[4]}")
    sent = []
    text = db.reply("split-1", "box/t4", "paid rows today: 41, owner " + "a" + "@b.co", log, lambda t, m: sent.append((t, m)))
    check(sent and sent[0][0] == "box/t4" and "41" in text and "[email]" in text, f"result not sent back redacted: {sent}")
    check("used the home machine for 3 data requests" in db.count("split-1", log), db.count("split-1", log))

# Judge findings 2026-12-02: a CLI "read" carrying a write, and plural credential asks, must never run.
for cap, query in (("cli.gh.read", "gh pr merge 123 --squash"), ("cli.gh.read", "gh issue close 5"),
                   ("cli.aws.read", "aws configure export-credentials"), ("cli.gh.read", "gh auth status -t"),
                   ("cli.gh.read", "gh api -X DELETE repos/o/r"), ("supabase.read", "list the service credentials")):
    v, why = db.verdict({"capability": cap, "query": query, "answers": "x"}, known2, AT)
    check(v == "refused", f"{cap} {query!r} was {v}: {why}")
v, _ = db.verdict({"capability": "cli.gh.read", "query": "gh pr list --state open", "answers": "x"}, known2, AT)
check(v == "run", f"a plain gh pr list was {v}")
aws_shape = "A" * 20 + "/" + "b" * 19  # built at runtime: a 40-char AWS secret key shape
check("[secret]" in db.redact("key " + aws_shape), "an AWS secret key shape was not redacted")

# Codex judge findings 2026-12-03: command words decide a CLI read; secret-named fields are redacted by name.
for query, want in (("gh run view 123", "run"), ("gh issue edit 5 --title status", "refused"),
                    ("gh api repos/o/r/pulls", "run"), ("gh api repos/o/r/issues -f title=x", "refused"),
                    ("aws s3 ls s3://bucket", "run")):
    v, why = db.verdict({"capability": "cli." + query.split()[0] + ".read", "query": query, "answers": "x"},
                        lambda cap: True, AT)
    check(v == want, f"{query!r} was {v}, want {want}: {why}")
red = db.redact('{"password":"fixture-pass", "db_token": abc123, "name": "ok"}' + "\nAPI_KEY=xyz")
check("fixture-pass" not in red and "abc123" not in red and "xyz" not in red and '"ok"' in red, f"field redaction: {red}")


# Automatic task runner: a checkpoint runs at any minute and replies directly.
import copy
import json
from pathlib import Path
from unittest import mock

TEMPLATE = {"id": "arm-counts", "capability": "supabase.read", "adapter": "supabase-sql",
            "cost": "unmetered", "query": "select arm, count(*) as n from public.events group by arm",
            "columns": ["arm", "n"]}
CONFIG = {"version": 1, "task": "watch-12", "terminal": "box/t4", "terminal_birth": 42,
          "session_id": "original-session", "cwd": "/fixture/repo", "origin": "https://example.invalid/o/r",
          "boundary": "work", "project": "fixture", "expires": "2026-12-01T15:00:00+00:00",
          "templates": [TEMPLATE], "supabase_ref": "fixture", "token_env": "FIXTURE_TOKEN"}
BLOCK = "DATA REQUEST:\n- capability: supabase.read | query: template:arm-counts | answers: arm counts | why: checkpoint | request-id: checkpoint-15\n"
with tempfile.TemporaryDirectory() as d:
    clock = [AT.replace(minute=25)]
    executions, deliveries, audits = [], [], []
    def execute(config, template, **kwargs):
        executions.append(template["id"])
        return {"verdict": "ran", "rows": [{"arm": "new", "n": 200, "email": "private@example.com", "user_id": "private-id"}],
                "route": {"provider": "supabase", "route": "supabase-mgmt"}}
    broker = db.TaskBroker(CONFIG, execute=execute, send=lambda terminal, body: deliveries.append((terminal, body)),
                           audit=audits.append, now=lambda: clock[0], log=os.path.join(d, "r.jsonl"), key=b"fixture-key")
    broker.collect(BLOCK, 3)
    broker.step()
    check(executions == ["arm-counts"] and len(deliveries) == 1 and not broker.pending,
          "a checkpoint did not execute exactly once")
    check(deliveries[0][0] == "box/t4" and "200" in deliveries[0][1], "result did not reach the worker directly")
    check("private@example.com" not in deliveries[0][1] and "private-id" not in deliveries[0][1]
          and '"email"' not in deliveries[0][1], "unredacted PII column escaped the projection boundary")
    check(len(audits) == 1 and audits[0] == "BROKER watch-12 box/t4 ran", "audit was not one sanitized line")
    broker.collect(BLOCK, 4)
    broker.step()
    check(len(executions) == 1, "a repeated request-id executed twice")
    broker.collect("DATA REQUEST:\n- capability: supabase.read | query: update public.events set n=0 | answers: x | why: x\n", 5)
    broker.step()
    check(len(executions) == 1 and "refused" in deliveries[-1][1], "a write reached the automatic executor")
    broker.collect("DATA REQUEST:\n- capability: supabase.read | query: select arbitrary() | answers: x | why: x\n", 6)
    broker.step()
    check(len(executions) == 1 and "home-approved" in deliveries[-1][1], "untemplated read reached the executor")
    check(db.count("watch-12", broker.log).startswith("used the home machine for 1 data requests"),
          "automatic read was absent from the existing hand-back counter")
    rows = [json.loads(line) for line in Path(broker.log).read_text().splitlines()]
    receipt = next(row for row in rows if row.get("t") == "data-broker-result")
    check(db.verify_result_receipt(receipt, b"fixture-key"), "home result receipt does not verify")
    forged = copy.deepcopy(receipt); forged["result"][0]["n"] = 0
    check(not db.verify_result_receipt(forged, b"fixture-key"), "changed data retained a valid result receipt")
    forged = copy.deepcopy(receipt); forged["scope"] = {"original_pr": 99}
    check(not db.verify_result_receipt(forged, b"fixture-key"), "scope forgery retained a valid result receipt")

# The adapter uses the actual registry boundary and read-only HTTP endpoint, never worker command text.
class Registry:
    origin = staticmethod(lambda cwd: CONFIG["origin"])
    select = staticmethod(lambda cwd, **kw: (None, {"project": "fixture", "monitor": {"supabase": {"ref": "fixture", "tokenEnv": "FIXTURE_TOKEN"}}}, "work"))
    resolve = staticmethod(lambda cap, cwd, **kw: ([{"provider": "supabase", "route": "supabase-mgmt", "kind": "api"}], "work", "fixture"))
    locate = staticmethod(lambda *args: ({}, {}, "fixture"))
    as_list = staticmethod(lambda value: value if isinstance(value, list) else [value] if value else [])
    secret_location = staticmethod(lambda raw: {"var": ["FIXTURE_TOKEN"]})
    route_env = staticmethod(lambda *args, **kw: {"FIXTURE_TOKEN": "fixture-not-a-real-key"})
    records = []
    record = staticmethod(lambda *args, **kw: Registry.records.append((args, kw)))
class Response:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, size): return b'[{"arm":"new","n":200}]'
requests = []
def opener(request, **kwargs):
    requests.append(request)
    return Response()
config = dict(CONFIG)
result = db.execute_template(config, TEMPLATE, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "ran" and len(requests) == 1, "automatic read did not use the registry adapter")
check(requests[0].full_url.endswith("/database/query/read-only")
      and json.loads(requests[0].data)["query"] == "set local statement_timeout = '15s'; " + TEMPLATE["query"], "adapter did not enforce the provider read-only endpoint")
with mock.patch.object(Registry, "resolve", return_value=([], "personal", "fixture")):
    try:
        db.execute_template(config, TEMPLATE, registry=Registry, opener=opener, now=AT)
        check(False, "cross-boundary route accepted")
    except ValueError:
        pass
with tempfile.TemporaryDirectory() as d:
    path = Path(d) / "watch.json"
    path.write_text(json.dumps(CONFIG)); path.chmod(0o600)
    loaded = db.load_service_config(path, now=AT, registry=Registry)
    check(loaded["project"] == "fixture", "valid home-owned template refused")
    path.chmod(0o644)
    try:
        db.load_service_config(path, now=AT, registry=Registry)
        check(False, "publicly readable task template accepted")
    except ValueError:
        pass
    path.chmod(0o600)
    metered = copy.deepcopy(CONFIG); metered["templates"][0]["cost"] = "metered"
    path.write_text(json.dumps(metered))
    try:
        db.load_service_config(path, now=AT, registry=Registry)
        check(False, "metered template accepted without per-call spend approval")
    except ValueError:
        pass


# Lifecycle/dispatch test: start a task reader via Herdr once; audit never sends to the orchestrator.
class Completed:
    def __init__(self, data): self.stdout = json.dumps(data)
with mock.patch.object(db, "load_service_config", return_value=CONFIG):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return Completed({"state": "live", "created_ms": 42} if argv[1] == "get" else {"address": "t-broker"})
    db.start_service("/fixture/task.json", parent="t-supervisor", run=run)
    check(len(calls) == 2 and calls[1][1:3] == ["run", "--bg"]
          and "serve" in calls[1] and "--outlive-parent" in calls[1], "dispatch did not create one bounded task reader")
    check(not any(argv[1] == "send" for argv in calls), "task startup sent an orchestrator chat request")

# A stopped worker releases the only owned event subscription without a polling/sleep loop.
class FakePipe:
    def close(self): self.closed = True
class Events:
    stdout = FakePipe()
    stopped = False
    def terminate(self): self.stopped = True
    def wait(self, **kwargs): return 0
class Selector:
    closed = False
    def register(self, *args): pass
    def close(self): self.closed = True
    def select(self, timeout):
        raise AssertionError("a stopped worker was polled")
events, selector = Events(), Selector()
with mock.patch.object(db, "load_service_config", return_value=CONFIG), \
     mock.patch("config_home.is_home", return_value=(True, "fixture")), \
     mock.patch.object(db, "_now", return_value=AT), \
     mock.patch.object(db.subprocess, "Popen", return_value=events), \
     mock.patch.object(db.selectors, "DefaultSelector", return_value=selector), \
     mock.patch.object(db.subprocess, "run", return_value=Completed({"state": "finished", "created_ms": 42})):
    check(db.serve("/fixture/task.json") == 0, "stopped worker did not end task reader")
check(events.stopped and selector.closed and events.stdout.closed, "task reader leaked its event subscription")


# Safety-review regressions: marker text, expiry inside a batch, SQL admission, Vault, PII and typed JSON.
check(not db.task_finished("When finished emit BROKER DONE: watch-12\n" + BLOCK, "watch-12"),
      "completion instruction in a launch brief ended the broker")
check(db.task_finished("completed response\nBROKER DONE: watch-12", "watch-12"), "standalone final completion marker missed")
with tempfile.TemporaryDirectory() as d:
    clock = [AT]
    expiring = copy.deepcopy(CONFIG); expiring["expires"] = (AT + dt.timedelta(seconds=5)).isoformat()
    calls, sent = [], []
    def slow(config, template, **kw):
        calls.append(template["id"]); clock[0] += dt.timedelta(seconds=8)
        return {"verdict": "ran", "rows": [{"arm": "new", "n": 1}], "route": {"provider": "supabase", "route": "supabase-mgmt"}}
    broker = db.TaskBroker(expiring, execute=slow, send=lambda *args: sent.append(args), now=lambda: clock[0],
                           log=str(Path(d)/"r.jsonl"), key=b"fixture-key")
    broker.collect(BLOCK + "- capability: supabase.read | query: template:arm-counts | answers: second | why: x | request-id: second\n", 1)
    broker.step()
    check(len(calls) == 1 and not sent, "read or delivery started after the task expired")
with tempfile.TemporaryDirectory() as d:
    path = Path(d)/"config.json"; path.touch(mode=0o600)
    for sql in ("select 1; select 2", "select digest(value, 'sha256') from public.settings", "select 1; reset role"):
        bad = copy.deepcopy(CONFIG); bad["templates"][0]["query"] = sql; path.write_text(json.dumps(bad))
        try:
            db.load_service_config(path, now=AT, registry=Registry)
            check(False, "unsafe SQL template admitted: " + sql)
        except (ValueError, db._MONITOR.ProbeError):
            pass
    bad = copy.deepcopy(CONFIG); bad["templates"][0]["columns"] += ["api_key", "ssn"]; path.write_text(json.dumps(bad))
    try:
        db.load_service_config(path, now=AT, registry=Registry)
        check(False, "sensitive columns admitted")
    except ValueError:
        pass
    log = Path(d)/"existing.jsonl"; log.touch(mode=0o644); log.chmod(0o644)
    db._log([{"t":"fixture"}], str(log))
    check(log.stat().st_mode & 0o777 == 0o600, "existing broadly-readable log was not tightened")
with mock.patch.object(Registry, "secret_location", return_value={"store":"vault", "env":"FIXTURE_TOKEN"}):
    result = db.execute_template(CONFIG, TEMPLATE, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "ran", "valid Vault-backed read route refused before credential loader")
with tempfile.TemporaryDirectory() as d:
    sent = []
    def huge(config, template, **kw):
        return {"verdict":"ran", "rows":[{"arm":"new", "n":1234567890, "api_key":"fixture-sensitive", "ssn":"fixture-sensitive"}],
                "route":{"provider":"supabase", "route":"supabase-mgmt"}}
    broker = db.TaskBroker(CONFIG, execute=huge, send=lambda t,m: sent.append(m), now=lambda: AT,
                           log=str(Path(d)/"r.jsonl"), key=b"fixture-key")
    broker.collect(BLOCK, 1); broker.step()
    delivered = json.loads(sent[0].split("\n",1)[1])["result"]
    receipt = next(json.loads(line) for line in Path(broker.log).read_text().splitlines() if '"t": "data-broker-result"' in line)
    check(delivered == receipt["result"] == [{"arm":"new", "n":1234567890}], "typed delivery changed signed numeric aggregates")
    check(db.project_rows([{"api_key":"x", "ssn":"y"}], ["api_key","ssn"]) == [{}], "explicit PII allowlist bypassed projection")

# Checkpoint arguments are typed home bindings, not SQL interpolation. Nested schemas keep only approved data.
rollout = copy.deepcopy(CONFIG); rollout["rollout_scope"] = {"exposed_at":"2026-12-01T09:00:00Z", "original_merge_sha":"a"*40}
checkpoint = dict(TEMPLATE, bindings="rollout-checkpoint", query="select $1::timestamptz,$2::timestamptz,$3::text")
bound = db.bind_template(checkpoint, rollout, {"checkpoint-minutes":"15"}, AT)
check(bound["parameters"] == ["2026-12-01T09:00:00+00:00","2026-12-01T09:15:00+00:00","a"*40], "checkpoint parameters were not generated on home")
for request in ({"checkpoint-minutes":"15; drop table x"}, {"checkpoint-minutes":"16"}, {"checkpoint-minutes":"15","day-offset":"8"}):
    try:
        db.bind_template(checkpoint, rollout, request, AT)
        check(False,"invalid checkpoint input accepted")
    except ValueError:
        pass
schema = {"checkpoint":{"type":"object","properties":{"window":{"type":"object","properties":{"t0":{"type":"string","format":"date-time"}}},
          "arms":{"type":"array","items":{"type":"object","properties":{"arm":{"enum":["new","control"]},"n":{"type":"integer"}}}}}}}
rows = db.project_rows([{"checkpoint":{"window":{"t0":"2026-12-01T09:00:00Z","email":"private@example.com"},
                       "arms":[{"arm":"new","n":200,"api_key":"x"}],"ssn":"x"}}], ["checkpoint"], schema)
check(rows == [{"checkpoint":{"window":{"t0":"2026-12-01T09:00:00+00:00"},"arms":[{"arm":"new","n":200}]}}], "nested projection lost safe data or exposed extra fields")
logs_template = db.bind_template(dict(TEMPLATE, adapter="supabase-logs", bindings="rollout-checkpoint"), rollout,
                                 {"checkpoint-minutes":"15","day-offset":"2"}, AT)
result = db.execute_template(CONFIG, logs_template, registry=Registry, opener=opener, now=AT)
check(result["verdict"] == "ran" and requests[-1].get_method() == "GET" and "/analytics/endpoints/logs?" in requests[-1].full_url
      and "2026-11-29" in db.urllib.parse.unquote(requests[-1].full_url), "logs adapter did not use fixed SQL with a validated shifted window")


with tempfile.TemporaryDirectory() as d:
    bundle = Path(d)/"bundle.json"; bundle.touch(mode=0o600)
    bundle.write_text(json.dumps({"version":1,"templates":[TEMPLATE]}))
    with mock.patch("config_home.is_home", return_value=(True,"fixture")), \
         mock.patch.dict(os.environ, {"DECISION_LEDGER_HOME":str(Path(d)/"key-home")}):
        registration = db.register_templates(bundle, str(Path(d)/"registration.jsonl"))
    check(registration["active"] is False and registration["registered"] == ["arm-counts"],
          "template registration activated a pending rollout")


# Final confirmation regressions: actual credential SQL, simple-query typed binds, all eight log windows and provider errors.
try:
    db.validate_templates([dict(TEMPLATE, query="select password as n from public.settings")])
    check(False,"credential query hidden by a neutral alias was admitted")
except ValueError:
    pass
result = db.execute_template(rollout, bound, registry=Registry, opener=opener, now=AT)
outbound = json.loads(requests[-1].data)
check(result["verdict"] == "ran" and "parameters" not in outbound and "$1" not in outbound["query"]
      and "2026-12-01T09:00:00+00:00" in outbound["query"] and "statement_timeout" in outbound["query"],
      "checkpoint mixed extended bind parameters with multiple SQL commands")
check(db.inline_checkpoint_parameters("select '$1' as literal, $1 as bound, $2, $3", bound["parameters"]).startswith("select '$1' as literal, '2026"),
      "typed literal serialization modified a quoted placeholder")
with tempfile.TemporaryDirectory() as d:
    config = copy.deepcopy(rollout); config["templates"] = [dict(TEMPLATE, adapter="supabase-logs", bindings="rollout-checkpoint")]
    broker = db.TaskBroker(config, log=str(Path(d)/"r.jsonl"), key=b"fixture-key", now=lambda:AT)
    screen = "DATA REQUEST:\n" + "".join("- capability: supabase.read | query: template:arm-counts | answers: x | why: x | request-id: checkpoint-15 | checkpoint-minutes: 15 | day-offset: %d\n" % offset for offset in range(8))
    broker.collect(screen,1); broker.collect(screen,1)
    check(len(broker.pending)==8,"log offsets disappeared or exact replay duplicated a window")
class ErrorResponse(Response):
    def read(self,size): return b'{"error":"fixture query failed","result":[]}'
result = db.execute_template(CONFIG, TEMPLATE, registry=Registry, opener=lambda *a,**kw:ErrorResponse(), now=AT)
check(result["verdict"] == "refused" and "rows" not in result,"provider error became a signed empty observation")
for names in ("FIXTURE_TOKEN", ["FIXTURE_TOKEN"]):
    with mock.patch.object(Registry,"secret_location",return_value={"store":"vault","env":names}):
        result = db.execute_template(CONFIG,TEMPLATE,registry=Registry,opener=opener,now=AT)
    check(result["verdict"] == "ran","Vault variable list form was refused")
with mock.patch.object(db,"load_service_config",return_value=dict(CONFIG,task="A-very-long-checkpoint-task-name")):
    calls=[]
    def native(argv,**kw):
        calls.append(argv)
        return Completed({"state":"live","created_ms":42} if argv[1]=="get" else {"address":"t-broker"})
    db.start_service("/fixture/config.json",run=native)
    name=calls[-1][calls[-1].index("--name")+1]
    check(len(name)<=32 and db.re.fullmatch(r"[a-z0-9_-]+",name) and "--no-notify" in calls[-1],
          "broker startup violates Herdr names or sends parent exit notifications")


# A native completion label closes a worker task even with TUI footers; no new read is started.
events, selector = Events(), Selector()
with mock.patch.object(db,"load_service_config",return_value=CONFIG), \
     mock.patch("config_home.is_home",return_value=(True,"fixture")), \
     mock.patch.object(db,"_now",return_value=AT), \
     mock.patch.object(db.subprocess,"Popen",return_value=events) as popen, \
     mock.patch.object(db.selectors,"DefaultSelector",return_value=selector), \
     mock.patch.object(db.subprocess,"run",return_value=Completed({"state":"live","created_ms":42,"labels":{"broker.done":"watch-12"}})):
    check(db.serve("/fixture/config.json")==0,"native task-done metadata was ignored")
    check(popen.call_args.kwargs.get("bufsize")==0 and "text" not in popen.call_args.kwargs,
          "event stream reintroduced text read-ahead buffering")
check(events.stopped and selector.closed,"completion metadata leaked the subscription")

# A one-time sign-in code. The fakes are built here, so no code of a real shape stands in the file.
LONG = "Ab3_" * 12 + "#" + "Cd4-" * 11
for message in (LONG, "  " + LONG + "\n[Image #1]", "123456", "87654321", "code: 4421-90", "Login code: AB12CD34", "verification code : 004211"):
    check(db.only_sign_in_code(message), f"a message of {len(message)} characters that is a code counts as one with words")
    check(db.without_sign_in_codes(message).replace("[Image #1]", "").strip() == db.SIGN_IN, f"a code of {len(message)} characters still shows")
check(db.without_sign_in_codes(f"here it is\n123456\nthen go on") == f"here it is\n{db.SIGN_IN}\nthen go on", "a line that is only a code stays readable")
check(db.without_sign_in_codes(f"paste {LONG} into it") == f"paste {db.SIGN_IN} into it", "a login code inside a sentence stays readable")
for words in ("it costs 1234567 a year", "merge #3511", "call +1 415 555 0132 now", "$2,500,000", "12345", "123456789", "exit code: 1", "status code: 429",
              "code: P0002", "code: the new one", "see https://github.com/o/r/pull/12#issuecomment-" + "1" * 40,
              "docs/a-very-long-page-name-that-goes-on#and-an-anchor-as-long-as-the-name-is", "2026-12-31", "account 1234567 is closed"):
    check(db.without_sign_in_codes(words) == words and not db.only_sign_in_code(words), f"a normal text was masked: {words[:30]}")
check(db.redact(f"got {LONG}") == f"got {db.SIGN_IN}", "a read result carries a login code out")
check(db.redact("rows\n1234567\nrows") == "rows\n1234567\nrows", "a query result's line of digits was masked")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import decision_ledger  # noqa: E402
check(decision_ledger.sensitive(LONG) and not decision_ledger.sensitive("123456"), "the check before the database lets a login code through")
import overview_live  # noqa: E402
check(overview_live.kept("123456", None, "mac") == db.SIGN_IN and overview_live.kept(f"use {LONG}", None, "mac") == f"use {db.SIGN_IN}",
      "his words go out with their sign-in code")

for f in failures:
    print("FAIL", f)
print(f"data_broker: {'FAIL (%d)' % len(failures) if failures else 'PASS'}")
sys.exit(1 if failures else 0)
