#!/usr/bin/env python3
"""The home machine answers a remote worker's one-off reads through its own connectors, CLI logins and signed-in
browser, so a task whose only Mac need is a read still runs on the worker (machine_allocator.py place --needs
brokers it) and remote machines hold no home key, only their server read-only role (references/connectors-setup.md
§ Remote data requests).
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
import stat
import math
import copy
import importlib.util
import urllib.parse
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
    (re.compile(r"(?<=://)([^\s/:@\"']*):[^\s/@\"'?&,]+@"), r"\1:[secret]@"),  # the password in a database or service address
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[email]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[abpr]|AKIA)[A-Za-z0-9_-]{8,}\b"), "[secret]"),
    (re.compile(r"\b(?:sbp|sb_secret|whsec)_[A-Za-z0-9_-]{8,}"), "[secret]"),  # Supabase account and service keys, Stripe webhook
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
        for name in ("checkpoint-minutes", "day-offset"):
            if fields.get(name):
                row[name] = fields[name]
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
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise ValueError("broker log is not a regular owner-held file")
    os.fchmod(fd, 0o600)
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


def _hc(argv, run=None, **kw):
    """hc through the one gate that sends nothing to a machine Simon ruled out."""
    import machine_allocator
    return machine_allocator.run_hc(argv, run, **kw)


def reply(task: str, terminal: str, body: str, path: str = LOG, send=None, projected=False, timeout=20) -> str:
    text = "[from data-broker] DATA RESULT (from the home machine; secrets and personal data redacted):\n" + (body if projected else redact(body))
    (send or (lambda t, m: _hc(["hc", "send", t, m], check=True, timeout=timeout)))(terminal, text)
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
PII_COLUMN = re.compile(r"(?:email|phone|password|passwd|secret|token|credential|address|full_?name|first_?name|last_?name|user_?id|customer_?id|api_?key|ssn|social_?security|tax_?id|date_?of_?birth)", re.I)
MAX_BODY = 1024 * 1024


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def project_value(value, schema=None):
    """Project a small JSON Schema subset, never pass unknown nested fields through."""
    schema = schema or {}
    if "enum" in schema:
        if value not in schema["enum"]:
            raise ValueError("aggregate enum outside approved schema")
        return redact(value) if isinstance(value, str) else value
    kind = schema.get("type")
    if value is None:
        if kind in (None, "null") or isinstance(kind, list) and "null" in kind:
            return None
        raise ValueError("unexpected null aggregate")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), None)
    if isinstance(value, dict):
        if kind != "object":
            raise ValueError("nested aggregate needs an explicit object schema")
        properties = schema.get("properties", {})
        return {k: project_value(v, properties[k]) for k, v in value.items()
                if k in properties and not PII_COLUMN.search(k)}
    if isinstance(value, list):
        if kind != "array" or not isinstance(schema.get("items"), dict) or len(value) > 10000:
            raise ValueError("nested aggregate needs a bounded array schema")
        return [project_value(v, schema["items"]) for v in value]
    if isinstance(value, bool):
        if kind not in (None, "boolean"):
            raise ValueError("aggregate type mismatch")
        return value
    if isinstance(value, (int, float)):
        if kind not in (None, "integer", "number") or not math.isfinite(value) or kind == "integer" and not isinstance(value, int):
            raise ValueError("aggregate numeric type mismatch")
        return value
    if not isinstance(value, str) or kind not in (None, "string"):
        raise ValueError("aggregate scalar type mismatch")
    if schema.get("format") == "date-time":
        return utc_time(value).isoformat()
    if len(value) > schema.get("maxLength", 500):
        raise ValueError("aggregate string exceeds approved length")
    if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
        raise ValueError("aggregate code outside approved pattern")
    return redact(value)


def utc_time(value):
    at = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None or at.utcoffset() != dt.timedelta(0):
        raise ValueError("checkpoint timestamps must be explicit UTC")
    return at


def project_rows(value, columns, schema=None):
    """Positive field projection, sensitive names removed even from an explicit allowlist."""
    if not isinstance(value, list) or len(value) > 10000:
        raise ValueError("read result must be a bounded list of aggregate rows")
    allowed = {c for c in columns if isinstance(c, str) and not PII_COLUMN.search(c)}
    out = []
    for row in value:
        if not isinstance(row, dict):
            raise ValueError("read result rows must be objects")
        clean = {}
        for key, item in row.items():
            if key not in allowed:
                continue
            if isinstance(item, (list, dict)) and key not in (schema or {}):
                continue
            clean[key] = project_value(item, (schema or {}).get(key))
        out.append(clean)
    return out


_MONITOR = None


def read_sql(query):
    """Reuse the monitor's one-statement SQL rule and the existing secret-probe gate."""
    global _MONITOR
    if SECRET_VALUE.search(query) or CREDENTIAL_ASK.search(query):
        raise ValueError("secret-value probes are not read templates")
    if _MONITOR is None:
        spec = importlib.util.spec_from_file_location("broker_monitor", str(Path(__file__).with_name("health-pulse.py")))
        _MONITOR = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_MONITOR)
    return _MONITOR.render_sql(query, _now(), _now())


def inline_checkpoint_parameters(query, values):
    """Serialize only the three home-generated typed values for the timeout-wrapped simple query."""
    if len(values) != 3:
        raise ValueError("checkpoint requires three typed parameters")
    first, last = utc_time(values[0]), utc_time(values[1])
    if first >= last or not re.fullmatch(r"[0-9a-f]{40}", values[2]):
        raise ValueError("invalid canonical checkpoint parameters")
    import connector_registry
    literals = [connector_registry.sql_literal(first.isoformat()), connector_registry.sql_literal(last.isoformat()),
                connector_registry.sql_literal(values[2])]
    parts = re.split(r"('(?:''|[^'])*')", query)
    for i in range(0, len(parts), 2):
        def literal(match):
            index = int(match[1])
            if index not in (1, 2, 3):
                raise ValueError("unknown checkpoint parameter")
            return literals[index - 1]
        parts[i] = re.sub(r"\$(\d+)", literal, parts[i])
    return "".join(parts)


def bind_template(template, config, request, now):
    """Generate typed checkpoint parameters on home; worker chooses only an approved checkpoint/offset."""
    bound = copy.deepcopy(template)
    if not template.get("bindings"):
        return bound
    if template["bindings"] != "rollout-checkpoint":
        raise ValueError("unknown checkpoint binding")
    scope = config.get("rollout_scope") or {}
    start = utc_time(scope["exposed_at"])
    minutes = int(request.get("checkpoint-minutes", ""))
    offset = int(request.get("day-offset", "0"))
    if minutes not in (15, 60, 120, 240, 480) or offset not in range(8):
        raise ValueError("checkpoint/offset outside approved set")
    end = start + dt.timedelta(minutes=minutes)
    if end > now:
        raise ValueError("checkpoint end has not elapsed")
    sha = scope.get("original_merge_sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("checkpoint needs its verified merge SHA")
    if template["adapter"] == "supabase-sql":
        if offset:
            raise ValueError("SQL checkpoint does not accept a log day offset")
        bound["parameters"] = [start.isoformat(), end.isoformat(), sha]
    elif template["adapter"] in ("github-deploy-history", "provider-status-history") and offset:
        raise ValueError("history checkpoint does not accept a log day offset")
    bound["window"] = [(start - dt.timedelta(days=offset)).isoformat(), (end - dt.timedelta(days=offset)).isoformat()]
    bound["day_offset"] = offset
    return bound


def task_finished(screen, task):
    """A standalone marker at the end of the completed response, never an instruction in its history."""
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    return bool(lines and lines[-1] == "BROKER DONE: " + task)


def result_receipt(config, template, rows, route, now=None, key=None):
    """Measurement provenance only: this receipt never grants human authorization."""
    import decision_ledger
    if template.get("adapter") in ("github-deploy-history", "provider-status-history"):
        import rollout_sources
        rollout_sources.validate_result(template, rows)
    rows = project_rows(rows, template["columns"], template.get("schema"))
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


def validate_templates(templates):
    """The shared admission check for registration and dispatched task configs."""
    ids = set()
    for template in templates:
        if not isinstance(template, dict) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", template.get("id", "")):
            raise ValueError("invalid read template id")
        if template["id"] in ids:
            raise ValueError("duplicate read template id")
        ids.add(template["id"])
        import rollout_sources
        history = template.get("adapter") in rollout_sources.ADAPTERS
        if history:
            rollout_sources.validate(template)
        elif template.get("adapter") not in ("supabase-sql", "supabase-logs") or template.get("capability") != "supabase.read":
            raise ValueError("automatic templates require a supported fixed read adapter")
        if template.get("cost") != "unmetered":
            raise ValueError("metered/free-trial calls require per-call spend approval outside the runner")
        if not isinstance(template.get("columns"), list) or not template["columns"]:
            raise ValueError("read template needs explicit output columns")
        req = dict(capability=template["capability"], query=template.get("query", ""), answers="template validation")
        v, _ = verdict(dict(req, query="SELECT 1"), lambda cap: True, _now().replace(minute=0))
        if v != "run":
            raise ValueError("read template capability is not read-only")
        if not history:
            read_sql(req["query"])
        if any(not isinstance(c, str) or PII_COLUMN.search(c) for c in template["columns"]):
            raise ValueError("read template includes a sensitive output column")
    if not ids:
        raise ValueError("broker config needs at least one fixed read template")
    return templates


def register_templates(path, log=LOG):
    """Record validated inactive definitions; no merge SHA, exposure or read is invented."""
    import config_home
    import decision_ledger
    if not config_home.is_home()[0]:
        raise ValueError("templates register only on the home machine")
    source = Path(path)
    info = source.stat()
    if source.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("template set must be a mode-600 home-owned regular file")
    bundle = json.loads(source.read_text())
    templates = validate_templates(bundle["templates"])
    entry = dict(t="data-broker-templates", at=_now().isoformat(), source=str(source),
                 templates=templates, template_set_sha256=digest(templates), active=False)
    entry["sig"] = decision_ledger._sig(entry)
    _log([entry], log)
    return {"registered": [t["id"] for t in templates], "template_set": entry["template_set_sha256"][:24], "active": False}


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
    if not config["supabase_ref"] and any(t.get("adapter") in ("supabase-sql", "supabase-logs") for t in config["templates"]):
        raise ValueError("registry project ref missing")
    validate_templates(config["templates"])
    return config


def execute_template(config, template, registry=None, opener=None, now=None, clock=None):
    """Resolve and try routes in order, rechecking quiet gates before loading any credential."""
    import connector_registry
    registry = registry or connector_registry
    opener = opener or urllib.request.urlopen
    at_time = clock or (lambda: now or _now())
    at = at_time()
    if QUIET[0] <= at.minute <= QUIET[1]:
        return {"verdict": "deferred", "reason": "production quiet window"}
    if registry.origin(config["cwd"]) != config["origin"]:
        raise ValueError("broker project origin changed")
    routes, boundary, project = registry.resolve(template["capability"], config["cwd"], at=at)
    if boundary != config["boundary"] or project != config["project"]:
        raise ValueError("read route identity differs from dispatch")
    if template["adapter"] in ("github-deploy-history", "provider-status-history"):
        import rollout_sources
        try:
            return execute_history_template(config, template, routes, registry, opener, at_time)
        except rollout_sources.Deferred:
            return {"verdict": "deferred", "reason": "source connector quiet window"}
    for route in routes:
        if route.get("blocker") or route.get("related"):
            continue
        provider, route_id = route["provider"], route["route"]
        at = at_time()
        located = registry.locate(provider, route_id, config["cwd"])
        root, raw, located_project = located
        if located_project != config["project"]:
            raise ValueError("route project changed")
        hit = registry.quiet_block(registry.route_windows(root, raw), at, project)
        if hit:
            return {"verdict": "deferred", "reason": "connector quiet window"}
        # An MCP-only path cannot run in a stdlib process; record it and take the next route.
        secret = registry.secret_location(raw) or {}
        if provider != "supabase" or route.get("kind") != "api" or config["token_env"] not in registry.as_list(secret.get("var") or secret.get("env")):
            registry.record(provider, route_id, "fail", config["cwd"], reason="automatic read-only SQL adapter unavailable on this route")
            continue
        try:
            def bounded_open(request, timeout=15):
                left = (utc_time(config["expires"]) - at_time()).total_seconds()
                if left <= 0:
                    raise ValueError("task expired before credential read")
                return opener(request, timeout=min(timeout, left))
            env = registry.route_env(provider, route_id, config["cwd"], located=located, opener=bounded_open)
            token = env.get(config["token_env"])
            if not token:
                raise ValueError("configured read token variable missing")
            query = read_sql(template["query"])
            base = "https://api.supabase.com/v1/projects/" + config["supabase_ref"]
            if template["adapter"] == "supabase-logs":
                window = template.get("window")
                if not window or len(window) != 2:
                    raise ValueError("logs template needs a bound elapsed window")
                params = {"sql": query, "iso_timestamp_start": window[0], "iso_timestamp_end": window[1]}
                request = urllib.request.Request(base + "/analytics/endpoints/logs?" + urllib.parse.urlencode(params),
                                                headers={"Authorization": "Bearer " + token})
            else:
                if "parameters" in template:
                    query = inline_checkpoint_parameters(query, template["parameters"])
                body = {"query": "set local statement_timeout = '15s'; " + query}
                request = urllib.request.Request(base + "/database/query/read-only", method="POST", headers={
                    "Authorization": "Bearer " + token, "Content-Type": "application/json"}, data=json.dumps(body).encode())
            at = at_time()
            remaining = (utc_time(config["expires"]) - at).total_seconds()
            if remaining <= 0:
                return {"verdict": "expired", "reason": "task expired before provider call"}
            if QUIET[0] <= at.minute <= QUIET[1] or registry.quiet_block(registry.route_windows(root, raw), at, project):
                return {"verdict": "deferred", "reason": "connector quiet window"}
            with opener(request, timeout=min(30, remaining)) as response:
                raw_body = response.read(MAX_BODY + 1)
            if len(raw_body) > MAX_BODY:
                raise ValueError("result exceeds aggregate response budget")
            result = json.loads(raw_body)
            if isinstance(result, dict) and result.get("error"):
                raise ValueError("provider reported a failed read")
            if isinstance(result, dict) and "result" in result:
                result = result["result"]
            if not isinstance(result, list):
                raise ValueError("provider did not return an aggregate result list")
            rows = result
            # Mask the actual key too, not only familiar credential shapes.
            rows = json.loads(json.dumps(rows).replace(token, "[secret]"))
            registry.record(provider, route_id, "ok", config["cwd"], reason="task broker aggregate read completed")
            return {"verdict": "ran", "rows": rows, "route": route}
        except Exception:
            # Provider exception strings may include a request header or returned data.
            registry.record(provider, route_id, "fail", config["cwd"], reason="task broker read failed; no provider body retained")
    return {"verdict": "refused", "reason": "no capable authorized automatic read route"}


def execute_history_template(config, template, routes, registry, opener, clock):
    """Fixed GET histories with the same registry, quiet-window and lifetime boundary."""
    import rollout_sources
    rollout_sources.validate(template)

    def guard(route):
        at = clock()
        if at >= utc_time(config["expires"]):
            raise ValueError("source task expired")
        root, raw, project = registry.locate(route["provider"], route["route"], config["cwd"])
        if project != config["project"] or registry.origin(config["cwd"]) != config["origin"]:
            raise ValueError("source project identity changed")
        if QUIET[0] <= at.minute <= QUIET[1] or registry.quiet_block(registry.route_windows(root, raw), at, project):
            raise rollout_sources.Deferred()
        return raw

    if template["adapter"] == "github-deploy-history":
        # The native helper owns named-login authentication and rejects all write argument shapes.
        # No token or raw provider body is returned by this adapter.
        candidates = [r for r in routes if not r.get("blocker") and not r.get("related")]
        if not candidates:
            return {"verdict": "refused", "reason": "no authorized history read route"}
        for route in candidates:
            guard(route)
        try:
            import guarded_rollback
            gh = guarded_rollback.github(config["cwd"], capability="github.read")
            route = gh.route
            def get(path):
                guard(route)
                return gh(["api", path])
            row = rollout_sources.deploy_history(template, config.get("rollout_scope") or {}, get)
            registry.record(route["provider"], route["route"], "ok" if row["read_complete"] else "fail", config["cwd"],
                            reason="bounded deployment history " + ("complete" if row["read_complete"] else "incomplete"))
            return {"verdict": "ran", "rows": [row], "route": route}
        except (AttributeError, TypeError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return {"verdict": "refused", "reason": "verified native history read unavailable"}
    hosts = {p["host"] for p in template["providers"]}
    for route in routes:
        if route.get("blocker") or route.get("related") or route.get("kind") != "api":
            continue
        raw = guard(route)
        if (registry.secret_location(raw) or raw.get("requires") or raw.get("cli")
                or raw.get("readOnly") is not True or not hosts <= set(raw.get("publicStatusHosts") or [])):
            continue
        try:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    raise ValueError("status redirect refused")
            status_open = opener if opener is not urllib.request.urlopen else urllib.request.build_opener(NoRedirect()).open
            def get(host, path):
                guard(route)
                # Hosts and paths are constructed by the home adapter, never returned links.
                if host not in hosts or not re.fullmatch(r"/api/v2/(?:summary|incidents|scheduled-maintenances)(?:/(?:active|unresolved))?\.json", path):
                    raise ValueError("unknown public status endpoint")
                request = urllib.request.Request("https://" + host + path, headers={"Accept": "application/json",
                    "User-Agent": "GuardedRolloutSourceReader/1.0"})
                remaining = (utc_time(config["expires"]) - clock()).total_seconds()
                with status_open(request, timeout=min(15, remaining)) as response:
                    body = response.read(MAX_BODY + 1)
                if len(body) > MAX_BODY:
                    raise ValueError("status history body exceeds budget")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise ValueError("status history shape invalid")
                return result
            row = rollout_sources.provider_history(template, get)
            registry.record(route["provider"], route["route"], "ok" if row["read_complete"] else "fail", config["cwd"],
                            reason="bounded provider history " + ("complete" if row["read_complete"] else "incomplete"))
            return {"verdict": "ran", "rows": [row], "route": route}
        except (OSError, ValueError, RuntimeError):
            registry.record(route["provider"], route["route"], "fail", config["cwd"], reason="provider history unavailable")
    return {"verdict": "refused", "reason": "no account-free authorized public history route"}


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
            bindings = []
            for name in ("checkpoint-minutes", "day-offset"):
                value = req.get(name, "0" if name == "day-offset" else "")
                try: value = int(value)
                except ValueError: pass
                bindings.append(value)
            rid = digest([request_id, req["capability"], req["query"], bindings])
            if rid not in self.done and rid not in self.pending:
                self.pending[rid] = req

    def step(self):
        for rid, req in list(self.pending.items()):
            remaining = (utc_time(self.config["expires"]) - self.now()).total_seconds()
            if remaining <= 0:
                self.done.add(rid)
                del self.pending[rid]
                self.audit_line("expired")
                continue
            template = next((t for t in self.config["templates"] if req["capability"] == t["capability"]
                             and req["query"] in (t["query"], "template:" + t["id"])), None)
            checked = dict(req, query="SELECT 1") if template else req
            v, why = verdict(checked, lambda cap: True, self.now())
            if v == "run" and template is None:
                v, why = "refused", "request does not match a home-approved read template"
            if v == "run" and self.reads >= 100:
                v, why = "refused", "task read budget exhausted"
            if v == "deferred":
                continue
            receipt = None
            bound = None
            if v == "run":
                try:
                    bound = bind_template(template, self.config, req, self.now())
                    self.reads += 1  # failed attempts consume the same bounded request budget
                    result = self.execute(self.config, bound, now=self.now(), clock=self.now)
                except (ValueError, KeyError):
                    result = {"verdict": "refused", "reason": "invalid checkpoint/template binding"}
                v, why = result["verdict"], result.get("reason", "")
                if v == "deferred":
                    self.reads -= 1
                    continue
                if self.now() >= utc_time(self.config["expires"]):
                    self.done.add(rid)
                    del self.pending[rid]
                    self.audit_line("expired")
                    continue
                if v == "ran":
                    try:
                        receipt = result_receipt(self.config, bound, result["rows"], result["route"], self.now(), self.key)
                        _log([receipt], self.log)
                        body = json.dumps({"receipt": digest(receipt)[:24], "result": receipt["result"]}, ensure_ascii=False)
                    except ValueError:
                        receipt = None
                        v, body = "refused", "read result does not match the approved aggregate schema"
                else:
                    body = v + ": " + why
                if receipt is None and template.get("adapter") in ("github-deploy-history", "provider-status-history") and bound is not None:
                    # A failed newest source read, including a malformed aggregate, vetoes old clear proof.
                    import rollout_sources
                    receipt = result_receipt(self.config, bound, [rollout_sources.incomplete(bound)],
                                             {"provider": "unavailable", "route": "unavailable"}, self.now(), self.key)
                    _log([receipt], self.log)
                    body = json.dumps({"receipt": digest(receipt)[:24], "result": receipt["result"]})
            else:
                body = v + ": " + why
            _log([dict(t="request", at=self.now().isoformat(), task=self.config["task"],
                       terminal=self.config["terminal"], capability=req["capability"],
                       answers=redact(req["answers"]), verdict="run" if v == "ran" else v,
                       request_id=rid)], self.log)
            remaining = (utc_time(self.config["expires"]) - self.now()).total_seconds()
            if remaining <= 0:
                self.audit_line("expired")
                return
            reply(self.config["task"], self.config["terminal"], body, self.log, self.send,
                  projected=bool(receipt), timeout=min(20, remaining))
            self.done.add(rid)
            del self.pending[rid]
            self.audit_line(v)
            if receipt and receipt.get("scope"):
                try:
                    import guarded_rollback
                    guarded_rollback.dispatch_result(receipt, self.config["cwd"])
                except ImportError:
                    # Observation succeeds; mitigation remains visibly unverified until its runtime lands.
                    self.audit_line("mitigation-blocked: guarded rollback runtime unavailable")


def start_service(path, parent=None, run=subprocess.run):
    """Dispatch one bounded home-side reader beside a worker, not an always-on service."""
    config = load_service_config(path)
    meta = _hc(["hc", "get", config["terminal"]], run, capture_output=True, text=True, timeout=20, check=True)
    terminal = json.loads(meta.stdout)
    if terminal.get("state") != "live" or terminal.get("created_ms") != config["terminal_birth"]:
        raise ValueError("worker is not the live terminal bound to the task")
    cmd = ["hc", "run", "--bg", "--name", "broker-" + re.sub(r"[^a-z0-9_-]", "-", config["task"].lower())[:16] + "-" + digest(config["task"])[:8],
           "--cwd", config["cwd"], "--outlive-parent", "--no-notify"]
    if parent:
        cmd += ["--parent", parent]
    cmd += [sys.executable, str(Path(__file__).resolve()), "serve", "--config", str(Path(path).resolve())]
    child = _hc(cmd, run, capture_output=True, text=True, timeout=30, check=True)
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
        run = _hc(["hc", verb, terminal, "--json"], capture_output=True, text=True, timeout=20, check=True)
        return json.loads(run.stdout)
    def audit(line):
        target = config.get("audit_terminal")
        if target:
            _hc(["hc", "label", target, "broker.audit=" + line], capture_output=True, text=True, timeout=20, check=True)
        print(line, flush=True)
    broker = TaskBroker(config, audit=audit)
    # Subscribe before the initial snapshot so no transition is lost between read and subscribe.
    events = subprocess.Popen(["hc", "events", "--terminal", terminal, "--json"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    selector = selectors.DefaultSelector()
    selector.register(events.stdout, selectors.EVENT_READ)
    initial_turn, saw_working = None, False
    try:
        while time.monotonic() < deadline:
            state = hc_json("get")
            if initial_turn is None:
                initial_turn = state.get("turn", 0)
            if state.get("created_ms") != config["terminal_birth"]:
                raise ValueError("worker terminal identity changed")
            if state.get("state") != "live" or (state.get("labels") or {}).get("broker.done") == config["task"]:
                return 0
            status = state.get("status") or {}
            saw_working = saw_working or status.get("state") == "working"
            if status.get("state") in ("done", "blocked", "idle"):
                screen = hc_json("read").get("text", "")
                if (saw_working or broker.reads or state.get("turn", 0) > initial_turn) and task_finished(screen, config["task"]):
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
                if not os.read(events.stdout.fileno(), 65536):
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
    register = sub.add_parser("register")
    register.add_argument("--file", required=True)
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
    elif a.cmd == "register":
        print(json.dumps(register_templates(a.file)))
    elif a.cmd == "start":
        print(start_service(a.config, a.parent))
    elif a.cmd == "serve":
        return serve(a.config, a.max_seconds)
    else:
        print(count(a.task))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
