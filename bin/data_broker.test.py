#!/usr/bin/env python3
"""Tests for bin/data_broker.py: a remote session's DATA REQUEST gets a redacted result sent back to its
terminal; a write, a credential ask or an unknown capability is refused; the quiet window defers; the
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
    quiet = db.gate(SCREEN, "other", "box/t9", log, known, AT.replace(minute=25))
    check(quiet[0]["verdict"] == "deferred", f"a read in :20-:35 was {quiet[0]['verdict']}")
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

for f in failures:
    print("FAIL", f)
print(f"data_broker: {'FAIL (%d)' % len(failures) if failures else 'PASS'}")
sys.exit(1 if failures else 0)
