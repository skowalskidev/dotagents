#!/usr/bin/env python3
"""The home machine answers a remote worker's one-off reads through its own connectors, CLI logins and signed-in
browser, so a task whose only Mac need is a read still runs on the worker (machine_allocator.py place --needs
brokers it) and remote machines stay credential-free (references/connectors-setup.md § Remote data requests).
This is the ONE request channel from a worker to the orchestrator; add a read kind here, never a second channel.

Read kinds (capability field): a connector capability (supabase.read, the connector_registry.py route),
browser.read (a signed-in page read in the orchestrator's browser: look, never click, submit, pay or sign in) and
cli.<tool>.read (a read through one of its CLI logins, e.g. cli.gh.read).

A remote session that needs a connector it lacks ends its turn with:

    DATA REQUEST:
    - capability: supabase.read | query: <the read> | answers: <the question it settles> | why: <the decision it informs>

  data_broker.py gate --task <id> --terminal <machine>/<tN> [--file F]   parse the block (stdin or F), verdict
                                                                         each read, log it; JSON out
  data_broker.py reply --task <id> --terminal <machine>/<tN> --file R    redact R, send it back with hc send
  data_broker.py count --task <id>                                       the hand-back line for that task

Automatic mode: start --config FILE [--parent TERMINAL] dispatches one task-bound serve process.
It subscribes to hc events and executes fixed home-owned aggregate templates; no orchestrator turn
is needed per checkpoint. Other read kinds keep the manual gate/reply path.

Verdicts: `run` (the home machine runs it through connector_registry.py), `refused` (a write, an
unknown capability, a credential ask), `deferred` (the production quiet window :20-:35) or `redirected` (a read
that only probed a secret's value: answered from code or the non-secret owner). A secret-value clause inside a
read (a digest, a hash compared to guesses, a listing with digests, a printed key) is cut out, refused and
noted in the task's notes.md (--notes); the rest of the read is gated as usual. Every existing gate
stays: read-only, spend approval for a billable read, a secret never echoed.
`serve` subscribes to the task terminal and ends with the task or at its explicit deadline: no daemon.
"""
import argparse
import datetime as dt
import json
import hashlib
import fcntl
import hmac
import selectors
import time
from pathlib import Path
import urllib.request
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "data-requests.jsonl")
HEADER = "DATA REQUEST:"
QUIET = (20, 35)  # production quiet window, minutes past each hour
WRITE_CAP = re.compile(r"\b(write|send|post|deploy|delete|admin|mutate)\b|\.write\b", re.I)
WRITE_QUERY = re.compile(r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|upsert|merge\s+into"
                         r"|put|patch|post|send|publish|deploy)\b", re.I)
# A probe of a secret's VALUE: its digest, hash or checksum, a comparison against guessed values, a listing
# with digests, or printing a key. Even a hash comparison leaks the value one guess at a time, and the
# security classifier flags it as credential exploration (the fix for a delegated agent comparing a
# budget variable's digest to guessed values, 2026-12-01).
SECRET_VALUE = re.compile(
    r"\b(digest|hash(es|ed)?|sha-?\d*|md5|checksum|fingerprint)\b"
    r"|\bcompare\b[^.;]{0,60}\b(value|digest|hash)\b"
    r"|\b(print|show|echo|cat|reveal|dump)\b[^.;]{0,30}\b(key|secret|token|env(ironment)? var(iable)?s?|value of)\b"
    r"|\blist\b[^.;]{0,30}\bsecrets?\b", re.I)
REDIRECT = ("a secret's value, digest or hash is never read, compared or listed; the home machine answers the "
            "question from code or the non-secret owner instead (e.g. the owning service's own config-drift row)")
CREDENTIAL_ASK = re.compile(r"\b(tokens?|api[ _-]?keys?|passwords?|secrets?|credentials?|private keys?|\.env)\b"
                            r"|export-credentials|--show-token|\bauth\s+(token|status\s+(-t|--show-token))", re.I)
REDACT = [
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[email]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[abpr]|AKIA)[A-Za-z0-9_-]{8,}\b"), "[secret]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[secret]"),
    # a secret-named field's value in JSON, YAML, env or key=value form, whatever its shape
    (re.compile(r"(?i)([\"']?\b[\w.-]*(password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)s?[\w.-]*[\"']?"
                r"\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,}]+)"), r"\1[secret]"),
    (re.compile(r"\b[0-9a-f]{40,}\b", re.I), "[secret]"),
    (re.compile(r"(?<![A-Za-z0-9/+])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"), "[secret]"),  # AWS secret access key shape
    (re.compile(r"(?<![\w.])\+?\d[\d\s().-]{8,}\d\b"), "[phone]"),
]


def _now():
    return dt.datetime.now(dt.timezone.utc)


def parse(text: str) -> list:
    """The reads in the LAST 'DATA REQUEST:' block: one '- capability: ... | query: ... | answers: ... | why: ...'
    line each, up to the first blank line."""
    at = (text or "").rfind(HEADER)
    if at < 0:
        return []
    reqs = []
    for line in text[at + len(HEADER):].splitlines()[1:] if "\n" in text[at:] else []:
        if not line.strip():
            if reqs:
                break
            continue
        if not line.lstrip().startswith("-"):
            break
        fields = {}
        for part in line.lstrip()[1:].split("|"):
            key, _, value = part.partition(":")
            fields[key.strip().lower()] = value.strip()
        row = {k: fields.get(k, "") for k in ("capability", "query", "answers", "why")}
        if fields.get("request-id"):
            row["request_id"] = fields["request-id"]
        reqs.append(row)
    return reqs


def split_secret(query: str) -> tuple:
    """(the query without its secret-value clauses, [the refused clauses]). Clauses split on ';' and ' and '."""
    parts = [p.strip() for p in re.split(r";|\band\b", query or "") if p.strip()]
    probe = [p for p in parts if SECRET_VALUE.search(p)]
    keep = [p for p in parts if not SECRET_VALUE.search(p)]
    return (" and ".join(keep) if probe else (query or "")), probe


def verdict(req: dict, known=lambda cap: True, now=None) -> tuple:
    now = now or _now()
    cap, query = req.get("capability", ""), req.get("query", "")
    if not cap or not query or not req.get("answers"):
        return "refused", "each read needs a capability, a query and what it answers"
    if CREDENTIAL_ASK.search(query) or CREDENTIAL_ASK.search(cap):
        return "refused", "a credential is never sent to a remote machine"
    if WRITE_CAP.search(cap) or WRITE_QUERY.search(query):
        return "refused", "read-only: a write runs only on Simon's own ask, from the home machine"
    if kind_reason(req):
        return "refused", kind_reason(req)
    if not known(cap):
        return "refused", f"no route for {cap} on the home machine either"
    if QUIET[0] <= now.minute <= QUIET[1]:
        return "deferred", "production quiet window :%d-:%d; it runs at :%d" % (QUIET[0], QUIET[1], QUIET[1] + 1)
    return "run", "read-only; run it through connector_registry.py on this machine"


BROWSER_ACTION = re.compile(r"\b(click|submit|buy|purchase|pay|checkout|sign[ -]?(in|up)|log[ -]?in|fill|type|upload"
                            r"|accept|confirm|subscribe)\b", re.I)
CLI_READ = re.compile(r"^cli\.([a-z0-9-]+)\.read$")
# A CLI read is allowed only as a known read subcommand (an allowlist: write verbs are too many to block).
# A CLI read is judged by its COMMAND words, never words anywhere in the query: the first read verb among the first
# three non-flag tokens (after the tool name) decides, so `gh run view 123` reads and `gh issue edit 5 --title status`
# does not. `gh api` reads only as a GET with no fields.
CLI_READ_VERBS = {"list", "ls", "view", "show", "status", "get", "describe", "diff", "checks", "log", "logs", "search",
                  "info", "whoami"}
CLI_WRITE_FLAG = re.compile(r"(^|\s)(-X|--method)\s*=?\s*(?!GET\b)\w+|(^|\s)(-f|-F|--field|--raw-field|--input)(\s|=)", re.I)


def cli_is_read(tool: str, query: str) -> bool:
    words = [w for w in (query or "").split() if not w.startswith("-")]
    if words and words[0] == tool:
        words = words[1:]
    if words[:1] == ["api"]:
        return not CLI_WRITE_FLAG.search(query)
    head = [w.lower() for w in words[:3]]
    return any(w in CLI_READ_VERBS for w in head) and not CLI_WRITE_FLAG.search(query)


def kind_reason(req: dict):
    """A refusal reason for a browser or CLI read that would act rather than read, else None."""
    cap, query = req.get("capability", ""), req.get("query", "")
    if cap == "browser.read" and BROWSER_ACTION.search(query):
        return "browser.read only looks at a signed-in page; an action (click, submit, pay, sign in) needs Simon's own ask"
    m = CLI_READ.match(cap)
    if m and not cli_is_read(m.group(1), query):
        return "cli reads run only a read subcommand (list, view, status, get, diff, logs ...); anything else needs Simon's own ask"
    return None


def registry_knows(cap: str) -> bool:
    """A browser read and a CLI read are known when this machine has the browser or that CLI's login; a connector
    capability when connector_registry.py resolves it."""
    import host_platform
    if cap == "browser.read":
        return bool(host_platform.probe()["capabilities"].get("chrome"))
    m = CLI_READ.match(cap)
    if m:
        return m.group(1) in host_platform.inventory()["logins"]
    p = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "connector_registry.py"),
                        "resolve", cap], capture_output=True, text=True, timeout=30)
    return p.returncode == 0 and bool(p.stdout.strip())


def redact(text: str) -> str:
    for pattern, mask in REDACT:
        text = pattern.sub(mask, text)
    return text


def _log(rows: list, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        fh.flush()


def note(notes: str, at: str, task: str, terminal: str, refused: list) -> None:
    """One line per refused secret-value clause in the task's notes.md: what was refused and why."""
    if not notes or not refused:
        return
    with open(notes, "a") as fh:
        for part in refused:
            fh.write("- %s data request from %s (%s): refused \"%s\": %s\n" % (at, terminal, task, part, REDIRECT))


def gate(text: str, task: str, terminal: str, path: str = LOG, known=registry_knows, now=None,
         notes: str = "notes.md") -> list:
    """Each read with its verdict. A secret-value clause is cut out and refused (noted in notes.md); the rest
    of the read is gated as usual, and a read that was nothing but the probe becomes `redirected`: its
    question is answered from code or the non-secret owner."""
    at = (now or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for req in parse(text):
        rest, refused = split_secret(req.get("query", ""))
        if refused and not rest:
            row = dict(req, verdict="redirected", reason=REDIRECT)
        else:
            v, why = verdict(dict(req, query=rest), known, now)
            row = dict(req, query=rest, verdict=v, reason=why)
            if refused:
                row["reason"] = why + "; refused the secret-value part: " + REDIRECT
        if refused:
            row["refused"] = refused
        note(notes, at, task, terminal, refused)
        out.append(row)
    _log([dict(r, t="request", at=at, task=task, terminal=terminal) for r in out], path)
    return out


def reply(task: str, terminal: str, body: str, path: str = LOG, send=None) -> str:
    text = "DATA RESULT (from the home machine; secrets and personal data redacted):\n" + redact(body)
    (send or (lambda t, m: subprocess.run(["hc", "send", t, m], check=True)))(terminal, text)
    _log([{"t": "reply", "at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"), "task": task, "terminal": terminal}], path)
    return text


def count(task: str, path: str = LOG) -> str:
    rows = []
    if os.path.exists(path):
        with open(path) as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    asked = [r for r in rows if r.get("t") == "request" and r.get("task") == task]
    ran = [r for r in asked if r.get("verdict") == "run"]
    if not asked:
        return "used the home machine for 0 data requests"
    lines = ["used the home machine for %d data requests" % len(ran)]
    lines += ["- %s: %s (%s)" % (r["capability"], r["answers"], r["verdict"]) for r in asked]
    return "\n".join(lines)



# Automatic execution accepts immutable home-owned templates, never worker-supplied code or SQL.
PII_COLUMN = re.compile(r"(?:email|phone|password|passwd|secret|token|credential|address|full_?name|first_?name|last_?name|user_?id|customer_?id)", re.I)
MAX_BODY = 1024 * 1024


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def project_rows(value, columns):
    """A positive column allowlist plus sensitive-column removal; no nested/free-form objects."""
    if not isinstance(value, list) or len(value) > 10000:
        raise ValueError("read result must be a bounded list of aggregate rows")
    allowed = {c for c in columns if isinstance(c, str) and not PII_COLUMN.search(c)}
    out = []
    for row in value:
        if not isinstance(row, dict):
            raise ValueError("read result rows must be objects")
        clean = {}
        for key, item in row.items():
            if key not in allowed or isinstance(item, (list, dict)):
                continue
            if item is None or isinstance(item, (bool, int, float)):
                clean[key] = item
            elif isinstance(item, str):
                clean[key] = redact(item[:500])
        out.append(clean)
    return out


def result_receipt(config, template, rows, route, now=None, key=None):
    """Measurement provenance only: this receipt never grants human authorization."""
    import decision_ledger
    rows = project_rows(rows, template["columns"])
    scope = config.get("rollout_scope") or {}
    entry = dict(t="data-broker-result", at=(now or _now()).isoformat(), task=config["task"],
                 terminal=config["terminal"], terminal_birth=config["terminal_birth"],
                 session_id=config["session_id"], template_id=template["id"],
                 template=template, template_sha256=digest(template), query_sha256=digest(template["query"]),
                 provider=route["provider"], route=route["route"], project=config["project"],
                 boundary=config["boundary"], result=rows, result_sha256=digest(rows),
                 scope=scope)
    entry["sig"] = decision_ledger._sig(entry, key)
    return entry


def verify_result_receipt(entry, key=None):
    import decision_ledger
    return (isinstance(entry, dict) and entry.get("t") == "data-broker-result"
            and isinstance(entry.get("result"), list)
            and entry.get("result_sha256") == digest(entry["result"])
            and entry.get("template_sha256") == digest(entry.get("template"))
            and hmac.compare_digest(str(entry.get("sig", "")), decision_ledger._sig(entry, key)))


def load_service_config(path, now=None, registry=None):
    """Bind immutable local template bytes to one task, terminal birth and selected project."""
    import connector_registry
    registry = registry or connector_registry
    path = Path(path)
    stat = path.stat()
    if path.is_symlink() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise ValueError("broker config must be a home-owned, non-symlink mode-600 file")
    config = json.loads(path.read_text())
    required = ("task", "terminal", "terminal_birth", "session_id", "cwd", "origin", "boundary", "project", "expires", "templates")
    if any(k not in config for k in required) or config.get("version") != 1:
        raise ValueError("broker config is missing its task/project/lifetime binding")
    expires = dt.datetime.fromisoformat(config["expires"].replace("Z", "+00:00"))
    at = now or _now()
    if not at < expires <= at + dt.timedelta(hours=10):
        raise ValueError("broker lifetime must be positive and at most 10 hours")
    if registry.origin(config["cwd"]) != config["origin"]:
        raise ValueError("broker project origin changed")
    _, manifest, boundary = registry.select(config["cwd"], strict=True)
    if boundary != config["boundary"] or manifest.get("project") != config["project"]:
        raise ValueError("broker project or credential boundary differs from dispatch")
    # The monitor owns the actual Supabase target; a worker cannot substitute a project ref.
    conf = (manifest.get("monitor") or {}).get("supabase") or {}
    config["supabase_ref"] = conf.get("ref")
    config["token_env"] = conf.get("tokenEnv", "SUPABASE_ACCESS_TOKEN")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", config["task"]):
        raise ValueError("invalid task identifier")
    ids = set()
    for template in config["templates"]:
        if not isinstance(template, dict) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", template.get("id", "")):
            raise ValueError("invalid read template id")
        if template["id"] in ids:
            raise ValueError("duplicate read template id")
        ids.add(template["id"])
        if template.get("adapter") != "supabase-sql" or template.get("capability") != "supabase.read":
            raise ValueError("automatic templates support the Supabase read-only adapter; other kinds stay gated")
        if template.get("cost") != "unmetered":
            raise ValueError("metered/free-trial calls require per-call spend approval outside the runner")
        if not config["supabase_ref"] or not isinstance(template.get("columns"), list) or not template["columns"]:
            raise ValueError("read template needs the registry project ref and explicit output columns")
        req = dict(capability=template["capability"], query=template.get("query", ""), answers="template validation")
        v, _ = verdict(req, lambda cap: True, at.replace(minute=0))
        if v != "run" or not re.match(r"^\s*(select|with)\b", req["query"], re.I):
            raise ValueError("read template is not a read-only SELECT/WITH")
    if not ids:
        raise ValueError("broker config needs at least one fixed read template")
    return config


def execute_template(config, template, registry=None, opener=None, now=None):
    """Resolve and try routes in order, rechecking quiet gates before loading any credential."""
    import connector_registry
    registry = registry or connector_registry
    opener = opener or urllib.request.urlopen
    at = now or _now()
    routes, boundary, project = registry.resolve(template["capability"], config["cwd"], at=at)
    if boundary != config["boundary"] or project != config["project"]:
        raise ValueError("read route identity differs from dispatch")
    for route in routes:
        if route.get("blocker") or route.get("related"):
            continue
        provider, route_id = route["provider"], route["route"]
        located = registry.locate(provider, route_id, config["cwd"])
        root, raw, _ = located
        hit = registry.quiet_block(registry.route_windows(root, raw), at, project)
        if hit:
            return {"verdict": "deferred", "reason": "connector quiet window"}
        # An MCP-only path cannot run in a stdlib process; record it and take the next route.
        secret = registry.secret_location(raw) or {}
        if provider != "supabase" or route.get("kind") != "api" or config["token_env"] not in secret.get("var", []):
            registry.record(provider, route_id, "fail", config["cwd"], reason="automatic read-only SQL adapter unavailable on this route")
            continue
        try:
            env = registry.route_env(provider, route_id, config["cwd"], located=located)
            token = env.get(config["token_env"])
            if not token:
                raise ValueError("configured read token variable missing")
            query = template["query"]
            url = "https://api.supabase.com/v1/projects/" + config["supabase_ref"] + "/database/query/read-only"
            request = urllib.request.Request(url, method="POST", headers={"Authorization": "Bearer " + token,
                      "Content-Type": "application/json"}, data=json.dumps({"query": "set local statement_timeout = '15s'; " + query}).encode())
            with opener(request, timeout=30) as response:
                raw_body = response.read(MAX_BODY + 1)
            if len(raw_body) > MAX_BODY:
                raise ValueError("result exceeds aggregate response budget")
            result = json.loads(raw_body)
            if isinstance(result, dict) and "result" in result:
                result = result["result"]
            rows = result
            # Mask the actual key too, not only familiar credential shapes.
            rows = json.loads(json.dumps(rows).replace(token, "[secret]"))
            registry.record(provider, route_id, "ok", config["cwd"], reason="task broker aggregate read completed")
            return {"verdict": "ran", "rows": rows, "route": route}
        except Exception:
            # Provider exception strings may include a request header or returned data.
            registry.record(provider, route_id, "fail", config["cwd"], reason="task broker read failed; no provider body retained")
    return {"verdict": "refused", "reason": "no capable authorized automatic read route"}


class TaskBroker:
    """One task's bounded state machine; callbacks keep clocks, transport and reads independently testable."""
    def __init__(self, config, *, execute=execute_template, send=None, audit=None, now=_now, log=LOG, key=None):
        self.config, self.execute, self.send, self.audit, self.now = config, execute, send, audit, now
        self.log, self.key, self.pending, self.done = log, key, {}, set()
        self.reads = 0

    def audit_line(self, verdict):
        line = "BROKER %s %s %s" % (self.config["task"], self.config["terminal"], verdict)
        if self.audit:
            self.audit(line)

    def collect(self, screen, turn):
        # A DATA RESULT after a request acknowledges the last block; don't replay history.
        if screen.rfind("DATA RESULT") > screen.rfind(HEADER):
            return
        for req in parse(screen):
            request_id = req.get("request_id") or str(turn)
            rid = digest([request_id, req["capability"], req["query"]])
            if rid not in self.done and rid not in self.pending:
                self.pending[rid] = req

    def step(self):
        for rid, req in list(self.pending.items()):
            v, why = verdict(req, lambda cap: True, self.now())
            template = next((t for t in self.config["templates"] if req["capability"] == t["capability"]
                             and req["query"] in (t["query"], "template:" + t["id"])), None)
            if v == "run" and template is None:
                v, why = "refused", "request does not match a home-approved read template"
            if v == "run" and self.reads >= 100:
                v, why = "refused", "task read budget exhausted"
            if v == "deferred":
                continue  # stays pending; event loop wakes at the first permitted minute
            receipt = None
            if v == "run":
                result = self.execute(self.config, template, now=self.now())
                v, why = result["verdict"], result.get("reason", "")
                if v == "deferred":
                    continue
                if v == "ran":
                    self.reads += 1
                    receipt = result_receipt(self.config, template, result["rows"], result["route"], self.now(), self.key)
                    _log([receipt], self.log)
                    body = json.dumps({"receipt": digest(receipt)[:24], "result": receipt["result"]}, ensure_ascii=False)
                else:
                    body = v + ": " + why
            else:
                body = v + ": " + why
            _log([dict(t="request", at=self.now().isoformat(), task=self.config["task"],
                       terminal=self.config["terminal"], capability=req["capability"],
                       answers=redact(req["answers"]), verdict="run" if v == "ran" else v,
                       request_id=rid)], self.log)
            # Direct reply, never via the orchestrator's chat turn.
            reply(self.config["task"], self.config["terminal"], body, self.log, self.send)
            self.done.add(rid)
            del self.pending[rid]
            self.audit_line(v)
            if receipt and receipt.get("scope"):
                import guarded_rollback
                guarded_rollback.dispatch_result(receipt, self.config["cwd"])


def start_service(path, parent=None, run=subprocess.run):
    """Dispatch one bounded home-side reader beside a worker, not an always-on service."""
    config = load_service_config(path)
    meta = run(["hc", "get", config["terminal"]], capture_output=True, text=True, timeout=20, check=True)
    terminal = json.loads(meta.stdout)
    if terminal.get("state") != "live" or terminal.get("created_ms") != config["terminal_birth"]:
        raise ValueError("worker is not the live terminal bound to the task")
    cmd = ["hc", "run", "--bg", "--name", "broker-" + re.sub(r"[^a-zA-Z0-9_-]", "-", config["task"])[:60],
           "--cwd", config["cwd"], "--outlive-parent"]
    if parent:
        cmd += ["--parent", parent]
    cmd += [sys.executable, str(Path(__file__).resolve()), "serve", "--config", str(Path(path).resolve())]
    child = run(cmd, capture_output=True, text=True, timeout=30, check=True)
    return child.stdout.strip()


def serve(path, max_seconds=36000):
    """A task-owned event subscription, stopped by task completion, terminal exit or deadline. No daemon."""
    import config_home
    if not config_home.is_home()[0]:
        raise ValueError("task broker runs only on the home machine")
    config = load_service_config(path)
    deadline = min(time.monotonic() + max(1, min(max_seconds, 36000)), time.monotonic() +
                   (dt.datetime.fromisoformat(config["expires"].replace("Z", "+00:00")) - _now()).total_seconds())
    terminal = config["terminal"]
    def hc_json(verb):
        run = subprocess.run(["hc", verb, terminal, "--json"], capture_output=True, text=True, timeout=20, check=True)
        return json.loads(run.stdout)
    def audit(line):
        target = config.get("audit_terminal")
        if target:
            subprocess.run(["hc", "label", target, "broker.audit=" + line], capture_output=True, text=True, timeout=20, check=True)
        print(line, flush=True)
    broker = TaskBroker(config, audit=audit)
    # Subscribe before the initial snapshot so no transition is lost between read and subscribe.
    events = subprocess.Popen(["hc", "events", "--terminal", terminal, "--json"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    selector = selectors.DefaultSelector()
    selector.register(events.stdout, selectors.EVENT_READ)
    try:
        while time.monotonic() < deadline:
            state = hc_json("get")
            if state.get("created_ms") != config["terminal_birth"]:
                raise ValueError("worker terminal identity changed")
            if state.get("state") != "live":
                return 0
            status = state.get("status") or {}
            if status.get("state") in ("done", "blocked", "idle"):
                screen = hc_json("read").get("text", "")
                if "BROKER DONE: " + config["task"] in screen:
                    return 0
                broker.collect(screen, state.get("turn", 0))
            broker.step()
            if events.poll() is not None:
                raise ValueError("worker event subscription ended before task completion")
            # Event-driven except for a pending quiet-window deadline; no periodic screen polling.
            timeout = max(0, deadline - time.monotonic())
            if broker.pending:
                now = _now()
                retry = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
                if QUIET[0] <= now.minute <= QUIET[1]:
                    retry = now.replace(minute=QUIET[1] + 1, second=0, microsecond=0)
                timeout = min(timeout, max(0.1, (retry - now).total_seconds()))
            if selector.select(timeout):
                if not events.stdout.readline():
                    raise ValueError("worker event stream closed")
        raise ValueError("task broker deadline reached; task must be re-dispatched explicitly")
    finally:
        selector.close()
        events.terminate()
        try:
            events.wait(timeout=5)
        except subprocess.TimeoutExpired:
            events.kill()
            events.wait(timeout=5)
        events.stdout.close()


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--task", required=True)
    g.add_argument("--terminal", required=True)
    g.add_argument("--file")
    g.add_argument("--notes", default="notes.md", help="the task's notes file; each refused secret-value part is noted")
    r = sub.add_parser("reply")
    r.add_argument("--task", required=True)
    r.add_argument("--terminal", required=True)
    r.add_argument("--file", required=True)
    start = sub.add_parser("start")
    start.add_argument("--config", required=True)
    start.add_argument("--parent")
    service = sub.add_parser("serve")
    service.add_argument("--config", required=True)
    service.add_argument("--max-seconds", type=int, default=36000)
    c = sub.add_parser("count")
    c.add_argument("--task", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "gate":
        text = open(a.file).read() if a.file else sys.stdin.read()
        print(json.dumps(gate(text, a.task, a.terminal, notes=a.notes), indent=2))
    elif a.cmd == "reply":
        reply(a.task, a.terminal, open(a.file).read())
        print("sent to %s" % a.terminal)
    elif a.cmd == "start":
        print(start_service(a.config, a.parent))
    elif a.cmd == "serve":
        return serve(a.config, a.max_seconds)
    else:
        print(count(a.task))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
