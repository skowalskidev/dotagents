#!/usr/bin/env python3
"""merge_record.py: the one record of what was checked, and what was left open on purpose, per pull request and exact commit.

  merge_record.py show  --repo o/n --pr N --head SHA                       PASS, or what is still open (exit 1)
  merge_record.py waive --repo o/n --pr N --head SHA --why "<reason>" [--order ID] [--rows "Review,Money"]
                                          the live Orchestrator of the profile leaves missing evidence open, never a
                                          seen failure or a row of money, access or data
  merge_record.py waive --repo o/n --pr N --head SHA --owner --order ID    his own waiver: his logged merge order, checked,
                                          and only for the rows such an order covers. A merge needs no such waiver: his order
                                          for the pull request carries it, but for money, access and data (with_his_order)
  merge_record.py take  --on MACHINE --repo o/n --pr N --head SHA          copy the results a worker's machine holds for it
  merge_record.py send [--dry-run] FOLDER                                  this machine's lines about the project in FOLDER go to the config
                                          database (bin/record_sync.py on FOLDER and the nightly job do it too); --dry-run only counts

One line per event in state/landing-gates.jsonl, always. Once the project's folder is shared (bin/record_sync.py on) each line also goes to the
config database of the profile that owns the repository. A merge is judged by the files as if there were no database, and what the
database holds of other machines can then only hold it, never let it through. Who writes: bin/pr-landing-gate.py (each run: the missing rows by name, both
readers' verdicts, what his order waived), hooks/intent-ledger.sh gate (tier and stages), and this file (waivers, copies).
Who reads: hooks/merge-record-guard.py before a merge, bin/ask_audit.py after it, bin/pr_status.py.
WHY: 25 Dec 2026, 27 of 34 merges had no check on the merged commit: checking and merging were two acts only memory joined, and a
decision to leave two rows open stood in a chat alone.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
HIS_ORDER_HOLDS = True  # False: what still holds a merge he ordered becomes a note and an alert to the area that runs the checks
MERGE_RECORD_SCHEMA = 1  # bin/ask_audit.py counts by this record from the push that brought this line
CUT, STAGE_CUT = 200, 1000


class Until:
    """One end for everything a merge waits for outside this program, all its pull requests and machines together."""
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def left(self, most):
        return max(0, min(most, self.end - time.monotonic()))


def path():
    import orchestrator_log
    return Path(orchestrator_log.log_path()).with_name("landing-gates.jsonl")


KNOWN = ("PASS", "FAIL", "N/A", "WAIVED")
UNREADABLE = "Unreadable line in the record of this commit: run the check again"
RECORDS_FAIL = re.compile(r"\brecords (?:a )?FAIL\b")  # the words bin/pr-landing-gate.py gives a section that holds a FAIL


def sound(row):
    texts = all(row.get(k) is None or isinstance(row[k], str) for k in ("at", "repo", "branch", "tier", "source"))
    lists = all(row.get(k) is None or isinstance(row[k], list) and all(isinstance(t, str) for t in row[k]) for k in ("rows", "seen", "red", "no_agent"))
    return (texts and lists and isinstance(row.get("result"), str) and row["result"] in KNOWN
            and isinstance(row.get("pr") or "", (int, str)) and isinstance(row.get("waiver") or {}, dict))


def parsed(text):
    """The rows of a record's text, oldest first. A line about a commit that is torn or holds something else than a row is a FAIL
    of its own there, until a newer run of the landing gate stands after it."""
    out, last = [], ""
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            head = re.search(r'"head": ?"([0-9a-fA-F]{7,40})', line)
            row = {"head": head[1]} if head else None
        if not isinstance(row, dict) or not isinstance(row.get("head"), str):
            continue  # a crash of the guard, or nothing that names a commit
        if not sound(row):
            row = {"at": last, "head": row["head"], "source": "gate", "result": "FAIL", "rows": [UNREADABLE], "seen": [], "no_agent": [UNREADABLE]}
        last = max(last, row.get("at") or "")
        out.append(row)
    return sorted(out, key=lambda r: r.get("at") or "")


def rows():
    """Every row, oldest first. No file is no result; one that cannot be read raises OSError."""
    beside = [row for _, row, _ in waiting()]  # first: a row leaves its own file only once it stands in the record
    try:
        written = parsed(path().read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        written = []
    return sorted([*written, *beside], key=lambda r: r.get("at") or "") if beside else written


# --- a result the record could not be written with yet ----------------------------------------------------------------
MOST = 1 << 20  # bytes of one row set down beside the record; more than that is no row


def set_down(row):
    """One row in a small file of its own beside the record, named by its commit and its content: rows() reads it, the next add() takes it in."""
    text = json.dumps(row) + "\n"
    head = re.sub(r"[^0-9a-fA-F]", "", row["head"])[:40]
    file = path().with_name(f"{path().stem}.waiting-{head}-{hashlib.sha256(text.encode()).hexdigest()[:16]}.json")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=file.parent, prefix=file.stem + ".", suffix=".half", delete=False) as half:
        half.write(text)
        half.flush()
        os.fsync(half.fileno())
    os.replace(half.name, file)


def waiting():
    """[(file, row, whether it was read)] set down beside the record. One that cannot be read, a half-written one included, is a FAIL of the
    commit in its name from the time it was written, as a torn line of the record is."""
    out, files = [], sorted(path().parent.glob(path().stem + ".waiting-*"))
    for file in files:  # grows below
        head = file.name.split(".waiting-", 1)[1].split("-", 1)[0]
        try:
            with open(file, "rb") as stream:
                data = stream.read(MOST + 1)
            row = json.loads(data) if len(data) <= MOST else None
        except FileNotFoundError:  # taken in meanwhile, or a half one that got its final name since the listing
            if file.suffix == ".half":
                files.append(file.with_name(file.name.rsplit(".", 2)[0] + ".json"))
            continue
        except (OSError, ValueError):
            row = None
        if isinstance(row, dict) and isinstance(row.get("head"), str) and row["head"].startswith(head) and sound(row):
            out.append((file, row, True))
            continue
        try:
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(file.stat().st_mtime))
        except FileNotFoundError:
            continue
        out.append((file, {"at": at, "head": head, "source": "gate", "result": "FAIL", "rows": [UNREADABLE], "seen": [], "no_agent": [UNREADABLE]}, False))
    return out


def add(row):
    import orchestrator_log
    row = {"at": orchestrator_log._now(), **({"head": row["head"]} if "head" in row else {}), **row}  # the commit first: a line cut short still names it
    if row.get("source") in ("gate", "stages") and "from" not in row:  # who ran the check, so it cannot also wave it through
        row = {"terminal": os.environ.get("HC_TERMINAL_ID", ""), "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), **row}
    beside = [(file, set_row) for file, set_row, read in waiting() if read]
    orchestrator_log._append([*(set_row for _, set_row in beside), row], str(path()))
    for file, _ in beside:  # only now: an end in between leaves a row twice, never none
        with contextlib.suppress(OSError):
            file.unlink()
    if row.get("source") in ("gate", "stages", "waiver") and "from" not in row:
        send_later(row.get("repo") or "")
    return row


# --- the config database: a copy of every line, for the machines that cannot ask this one ----------------------------
STORE, DATABASE = "receipts", "the config database"


def database(repo):
    """(profile, project, login) of the config database for this repository, or None without a login here. The one place that picks it."""
    import boundaries
    import config_db
    try:
        profile = boundaries.profile_of("https://github.com/" + repo)
        return profile, repo.casefold(), config_db.login_for(profile, "hook")
    except (config_db.Away, config_db.Wrong, OSError, ValueError, KeyError):
        return None


def shared_by(repo):
    """The profiles of the shared folders here that hold this repository."""
    import record_sync as rs
    out = set()
    for root in rs.shared() if repo else ():
        try:
            profile, name = rs.known(root)
        except (OSError, ValueError, KeyError):
            continue
        out |= {profile} if name == repo.casefold() else set()
    return out


def send_later(repo):
    """Starts the sending and waits for nothing: who records a result must not wait for a database. What does not arrive goes out with the next
    result or in the night, which says how many are missing. A record that a test or a copy of this repository keeps elsewhere is never sent."""
    try:
        import config_db
        usual = str(Path.home() / ".agents/state/orchestrator-log.jsonl")  # hooks/intent-ledger.sh gate names it too
        if repo and path().parent.resolve() == Path(usual).parent.resolve() and (config_db.files() / "shared").exists():
            import subprocess
            subprocess.Popen([sys.executable, str(HERE / "merge_record.py"), "send", "--repo", repo], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except (Exception, SystemExit):  # the line is written: whoever called must not hear that it is not
        pass


def send(repo, limit_s, dry=False):
    """Copies to the database what it lacks of this repository; the file stays as it is. `why` is "" when nothing is missing there. A line that is
    cut off, looks like a key, names other work or names no repository goes nowhere (`stay`, `nobody`): every merge still reads the file."""
    import config_db
    import record_sync as rs
    said = SimpleNamespace(lines=0, had=0, lacks=0, stay=[], nobody=0, others=set(), why="")
    until = Until(limit_s)
    try:
        owners, where, go = shared_by(repo), database(repo), {}
        if not owners:
            return said
        if not where or owners != {where[0]}:
            said.why = f"its folder belongs to {', '.join(sorted(owners))} and its address to {where[0]}" if where else "no login for it on this machine"
            return said
        profile, name, login = where
        for line in rs.whole_lines(path()):
            row = rs.row_of(line)
            of = row.get("repo") if row else (re.search(r'"repo": ?"([^"]*)"', line) or ["", ""])[1]
            if not of or not isinstance(of, str):
                said.nobody += 1
            elif of.casefold() == name:
                if row and not rs.private(line, profile):
                    go[rs.made(line)] = line
                else:
                    said.stay.append(row)
            elif of.casefold() not in said.others and not shared_by(of):
                said.others.add(of.casefold())

        def lacking():
            got = config_db.query(profile, login, f"""select json_build_object('takes', (select coalesce(bool_or(pg_get_constraintdef(oid) like '%{STORE}%'), false)
                from pg_constraint where conrelid = 'config.record'::regclass and conname = 'record_store_check'), 'there', (select coalesce(json_agg(r.id), '[]')
                from config.record r where r.project = {config_db.literal(name)} and r.store = '{STORE}'
                and r.id in (select x::uuid from json_array_elements_text({config_db.literal(json.dumps(list(go)))}::json) x)));""", until.left(limit_s) or 0.1)
            if not got["takes"]:
                raise config_db.Wrong("this database does not take them yet: config_db_setup.py update")
            return [line for ident, line in go.items() if ident not in got["there"]]
        said.lines = said.lacks = len(go)  # until the database says otherwise
        lacks = lacking() if go else []
        said.had, said.lacks = len(go) - len(lacks), len(lacks)
        if lacks and not dry:
            said.why = rs._send(lacks, STORE, profile, name, login)[2]
            said.lacks = len(lacking())
        said.why = said.why or (f"{said.lacks} lines are missing there" if said.lacks else "")
    except Exception as exc:  # the lines stand in the file, so nothing that breaks here may stop who wrote them
        said.why = f"{type(exc).__name__}: {' '.join(str(exc).split())[:200]}"
    return said


def send_folder(root, dry=False):
    """All of it for the project in this folder, with its counts. 0, or 1 when a line is missing in the database."""
    import record_sync as rs
    try:
        repo = rs.known(str(Path(root).resolve()))[1]
        owners = shared_by(repo)
    except (OSError, ValueError, KeyError):
        owners = set()
    if not owners:
        print(f"receipts: this folder is not shared, so its results stand in {path()} alone")
        return int(dry)
    said = send(repo, 60, dry)
    print(f"receipts: {said.lines} lines for the database, {said.had} were there before, {said.lines - said.lacks} are there now"
          + (f"; {len(said.stay)} stay in the file alone: cut off, or they look like a key or name other work" if said.stay else "")
          + (f"; {said.nobody} name no repository and stay in the file alone" if said.nobody else "")
          + (f"; lines about {', '.join(sorted(said.others))} stay too: no shared folder has that name as its git origin" if said.others else ""))
    if said.why:
        print(f"receipts: not all there: {said.why}", file=sys.stderr)
    if not dry:
        import orchestrator_log
        orchestrator_log.signal("receipts-in-database", missing=said.lacks or int(bool(said.why)))
    return int(bool(said.why))


def in_database(wanted, limit=5):
    """({repository: what other machines recorded there for these commits}, {repository: why the database gave no answer}). Nothing for a repository
    without a shared folder here. A machine at rest is not contacted, and what it recorded before counts. A line under this machine's name that is not in its file is another machine's too: two may share a name."""
    import config_db
    import record_sync as rs
    from concurrent.futures import ThreadPoolExecutor

    def read(repo):
        try:
            heads = [head[:7] for _, head in wanted[repo] if re.fullmatch(r"[0-9a-f]{7,40}", head)]
            if not heads or not (where := database(repo)) or shared_by(repo) != {where[0]}:
                return [], ""
            got = config_db.query(where[0], where[2], f"""select coalesce(json_agg(x), '[]') from (select r.machine, r.line from config.record r
                where r.project = {config_db.literal(where[1])} and r.store = '{STORE}' and ({' or '.join(f"lower(r.line) like '%{head}%'" for head in heads)}) order by r.n) x;""", limit)
            mine = set(rs.whole_lines(path()))
            return [row for r in got if r["line"] not in mine for row in passed_on(r["line"], r["machine"])], ""
        except Exception as exc:  # whatever it is: a guard that breaks here would let the merge through unjudged
            return [], f"{type(exc).__name__}: {' '.join(str(exc).split())[:160]}"
    pool = ThreadPoolExecutor(max(1, len(wanted)))
    try:
        got = dict(zip(wanted, pool.map(read, wanted)))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {repo: found for repo, (found, _) in got.items() if found}, {repo: why for repo, (_, why) in got.items() if why}


def with_far(found, far):
    """These rows and those of the database that are not among them, oldest first; [] when it has nothing more."""
    same = lambda r: (r["head"].lower(), r.get("at"), r.get("source") or "gate", r["result"], r.get("rows"))  # noqa: E731
    known = [same(r) for r in found]
    more = [r for r in far if same(r) not in known]
    return sorted([*found, *more], key=lambda r: r.get("at") or "") if more else []


def passed_on(text, machine):
    """What another machine's lines say here: that a check passed or failed there. Never a waiver, his order, or what it had from a third one."""
    return [{**row, "from": machine} for row in parsed(text)
            if row["result"] in ("PASS", "FAIL") and "from" not in row and (row.get("repo") or row.get("rows") == [UNREADABLE])]


def short(texts, cut=CUT):
    return [" ".join(str(t).split())[:cut] for t in texts]


def events(name):
    """The rows of one event: `merge-record-crash`, a merge let through because the guard broke, or `merge-note`, one his order carried."""
    out = []
    try:
        lines = path().read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        if f'"{name}"' in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("event") == name:
                out.append(row)
    return out


def between(name, repo, since, until):
    """Those of a repository between two times written as in the rows; a crash may not know its repository."""
    return [r for r in events(name) if since <= str(r.get("at") or "") <= until and (not r.get("repo") or r["repo"].casefold() == repo.casefold())]


def about(found, repo, pr, head):
    """The rows of this exact commit. A result recorded without its pull request number still names the commit."""
    head = head.lower()
    return [r for r in found if len(r["head"]) >= 7 and (head.startswith(r["head"].lower()) or r["head"].lower().startswith(head))
            and (not r.get("repo") or not repo or r["repo"].casefold() == repo.casefold())
            and (not r.get("pr") or not pr or str(r["pr"]) == str(pr))]


def stands(waiver, repo, pr, head):
    """Is this waiver his: does the decision ledger hold, now, his signed merge order for this pull request under its id?"""
    if not waiver.get("order") or not waiver.get("root") or not pr:
        return False
    try:
        return bool(order_for(waiver["root"], waiver["order"], repo, pr, head))
    except (SystemExit, OSError, ValueError, KeyError, TypeError):
        return False


def left_open(mine, repo, pr, head):
    """The row texts somebody who may do so left open. Judged again at the merge: a waiver covers no row it could not cover when written."""
    out = set()
    for r in (r for r in mine if r["result"] == "WAIVED"):
        waiver, texts = r.get("waiver") or {}, r.get("rows") or []
        if waiver.get("by") == "owner":
            out |= set(covered_by_order(mine, texts)) if stands(waiver, repo, pr, head) else set()
        else:
            out |= set(texts) - set(no_agent(mine, texts))
    return out


def judge(found, repo, pr, head, before=""):
    """(True, []) when this commit may merge; else (False, what is open), and an empty list means the landing gate never ran on it.

    The newest landing-gate run decides, and the newest stage result beside it can only add to what is open: no stage result
    replaces the run or hides what it found. An N/A of the stages is no result; with his signed order it ends an older list of
    stages that did not run, and nothing else."""
    import ship_evidence
    mine = [r for r in about(found, repo, pr, head) if not before or str(r.get("at") or "") <= before]
    pr = pr or next((r["pr"] for r in mine if r.get("pr")), "")
    gate, stages = {}, {}
    for row in mine:
        if row["result"] in ("PASS", "FAIL"):
            if row.get("source") == "stages":
                stages = row
            else:
                gate = row
        elif row["result"] == "N/A" and stages.get("result") == "FAIL" and only_not_run(stages) and stands(row.get("waiver") or {}, repo, pr, head):
            stages = {}
    open_ = [t for row in (gate, stages) if row.get("result") == "FAIL"
             for t in row.get("rows") or [f"{row.get('missing') or 'some'} rows, names not kept: run the check again"]]
    rank = ship_evidence.TIER_RANK
    if stages.get("result") == "PASS" and stages.get("branch"):
        asked = [r["tier"] for r in found if r.get("branch") == stages["branch"] and r.get("tier") in rank
                 and (r.get("repo") or "").casefold() == (stages.get("repo") or "").casefold() and (not before or str(r.get("at") or "") <= before)]
        most = max(asked, key=rank.get, default="")
        if most and rank.get(stages.get("tier"), -1) < rank[most]:
            open_.append(f"Tier: the PASS is {stages.get('tier') or 'without a tier'}, below {most}, the tier recorded for this branch")
    left = left_open(mine, repo, pr, head) if open_ else set()
    open_ = [t for t in dict.fromkeys(open_) if t not in left]
    return bool(gate) and not open_, open_


def names(texts):
    return list(dict.fromkeys(t.split(":", 1)[0] for t in texts))


# --- who leaves a row open -----------------------------------------------------------------------------------------
def my_role(repo):
    """(this terminal's own role, is it the live Orchestrator of the repository's profile, that profile). Which terminal this is
    comes from HC_TERMINAL_ID, a variable a command can set, so `waive` also compares the sessions (terminal_session); the role
    comes from the live terminals. One that somebody started without a role is a "worker". None when the roles cannot be read."""
    import agent_roles
    import boundaries
    live = agent_roles.seats()
    if not live:
        return None
    try:
        profile = boundaries.profile_of("https://github.com/" + repo)
        owners = bool(boundaries.profiles()[profile]["owner"])
    except (OSError, ValueError, KeyError):
        return None
    me = live["me"]
    parent = (live["terms"].get(me["address"]) or {}).get("parent")
    role = "worker" if os.environ.get("AGENT_DELEGATED_WORKER") == "1" else me.get("role") or ("worker" if parent else "session")
    same = me.get("profile") == profile or not me.get("profile") and owners  # his own may still run without the label
    return role, role == "orchestrator" and me["address"] in live["tops"] and me.get("scope") == "project" and same, profile


def terminal_session(address, homes=()):
    """The Claude session that runs in this terminal now, or "" when it cannot be read (another host, no such program).
    HOMES: session folders of other logins, for a caller that must find a chat on any of them."""
    import machine_allocator
    import session_park
    import subprocess
    try:
        got = machine_allocator.run_hc(["hc", "get", address, "--json"], capture_output=True, text=True, timeout=5)
        pid = json.loads(got.stdout)["pid"] if got.returncode == 0 else 0
        return session_park.claude_session([pid, *session_park.descendants(pid)], homes)[0] or "" if pid else ""
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return ""


def i_recorded(found, repo, pr, head):
    """Did this terminal or session write a FAIL on this commit itself?"""
    mine = {os.environ.get("HC_TERMINAL_ID"), os.environ.get("CLAUDE_CODE_SESSION_ID")} - {None, ""}
    return any(r["result"] == "FAIL" and mine & {r.get("session"), "" if r.get("from") else r.get("terminal")} for r in about(found, repo, pr, head))


def order_for(root, ident, repo, pr, head):
    """His logged merge order for exactly this pull request, or SystemExit with what is wrong. `root` holds the project's ledger."""
    import decision_ledger
    order = decision_ledger.waiver_order(root, ident)
    if not order:
        if waits := decision_ledger.unproven(decision_ledger.replay(Path(root)).get(ident, {})):
            raise SystemExit(f"merge_record: his order {ident} is conditional, prove first: {waits}. It leaves no row open")
        raise SystemExit(f"merge_record: {ident} is no live merge order of his here (bin/decision_ledger.py list shows them)")
    where = decision_ledger.repo_of(root, order)
    if str(order.get("pr")) != str(pr) or str(where).casefold() != repo.casefold():
        raise SystemExit(f"merge_record: order {ident} is for {where}#{order.get('pr')}, not {repo}#{pr}")
    if not decision_ledger.order_at_head(order, head):
        raise SystemExit(f"merge_record: order {ident} does not hold at {head[:12]}")
    return order


def ledger_root(folder):
    import decision_ledger
    return str(decision_ledger.root_of(folder))


def landing_gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_pr_landing_gate", HERE / "pr-landing-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


def marks(mine):
    """(rows seen to fail, rows the gate marked for no agent, rows without a mark) of the landing-gate runs on this commit."""
    runs = [r for r in mine if r["result"] == "FAIL" and r.get("source") != "stages"]
    return ({t for r in runs for t in r.get("seen") or []}, {t for r in runs for t in r.get("no_agent") or []},
            {t for r in runs if r.get("seen") is None for t in r.get("rows") or []})


NOT_RUN = re.compile(r"Stages: (?:(?:hotfix|light|standard|deep) )?Not run: (?:sk:)?[a-z]+(?:-[a-z]+)+(?:, ?(?:sk:)?[a-z]+(?:-[a-z]+)+)*\.?"
                     r"(?:; stood in for by the open PR: [\w:, -]+)?", re.I)


def only_not_run(row):
    """Does a stage result say which stages did not run, and nothing more? Every other sentence in it may be a failure somebody saw."""
    return bool(row.get("rows")) and all(NOT_RUN.fullmatch(t) and len(t) < STAGE_CUT for t in row["rows"])


# A stage record is free words. Of 45 real ones (25 Dec 2026) one named a red test, and no list of words tells it from the others:
# whoever writes it says so. Without one of the two sentences it may be a failure.
NOTHING_FAILED = re.compile(r"(?<=^Stages: )Nothing failed\.\s*", re.I)
SAY_WHICH = 'write "Nothing failed." and behind it only the "Not run: <stage>, <stage>" list, or "Failed: <what>"'


def only_progress(text):
    """Does a stage record say that nothing failed: the list of what has not run, the sentence, or both, and not one word more?"""
    rest, said = NOTHING_FAILED.subn("", text, count=1)
    return len(text) < STAGE_CUT and (bool(said) and rest.strip() == "Stages:" or only_not_run({"rows": [rest]}))


def no_agent(mine, texts):
    """The open rows no agent leaves open: what was seen to fail; money, access, data and a reader's open finding, as
    bin/pr-landing-gate.py marks them; a stage result that says more than what did not run; and a check that never looked (no
    names or marks kept, a lower tier)."""
    seen, marked, bare = marks(mine)
    listed = set(landing_gate().no_agent_rows(texts))
    return [t for t in texts if t in seen | marked | bare | listed or t.startswith("Tier:") or "names not kept" in t
            or t.startswith("Stages:") and not only_not_run({"rows": [t]})]


def covered_by_order(mine, texts):
    """What his merge order alone covers: the evidence rows and text lines bin/pr-landing-gate.py names, never what was seen to fail."""
    gate, (seen, _, _) = landing_gate(), marks(mine)
    return [t for t in texts if t.split(":", 1)[0] in gate.EVIDENCE_ROWS + gate.TEXT_LINE_ROWS and t not in seen
            and gate.FOUND not in t and gate.REGRESSED not in t]


def waive(a):
    read = my_role(a.repo)
    if not read:
        print("merge_record: the roles of the live agents cannot be read, so no waiver is written. Run it again when `hc ls` answers", file=sys.stderr)
        return 2
    (role, decides, profile), found = read, rows()
    here, session = os.environ.get("HC_TERMINAL_ID", ""), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    runs = terminal_session(here) if here and session else ""
    if not runs or runs != session:
        print(f"merge_record: terminal {here or '(none named)'} " + ("runs another session than this one" if runs else "gives no session to compare with this one")
              + ", so its role is not proven yours and no waiver is written", file=sys.stderr)
        return 2
    own = i_recorded(found, a.repo, a.pr, a.head)
    if not decides and (role == "worker" or own or not a.owner):
        print(f"merge_record: this {role} may not leave rows open" + (", and it recorded the FAIL itself" if own else "")
              + f". Who can: the live Orchestrator of the {profile} profile, or his logged order for {a.repo}#{a.pr}, which the landing "
              "gate reads when it runs again (bin/pr-landing-gate.py)", file=sys.stderr)
        return 2
    passed, open_ = judge(found, a.repo, a.pr, a.head)
    if passed or not open_:
        print("merge_record: nothing to waive, " + ("it passes by the records of the machines. A result that only the config database has ends with a newer check here" if passed else "no check ran on this commit yet"), file=sys.stderr)
        return 2
    wanted = [w.strip().casefold() for w in a.rows.split(",") if w.strip()]
    strange = [w for w in wanted if w not in [n.casefold() for n in names(open_)]]
    if strange:
        print(f"merge_record: not open: {', '.join(strange)}. Open: {', '.join(names(open_))}", file=sys.stderr)
        return 2
    chosen, mine = [t for t in open_ if not wanted or t.split(":", 1)[0].casefold() in wanted], about(found, a.repo, a.pr, a.head)
    root = ledger_root(a.root) if a.order else ""
    order = order_for(root, a.order, a.repo, a.pr, a.head) if a.order else {}
    if a.owner:
        if not order:
            print("merge_record: his waiver names his logged order: --order ID", file=sys.stderr)
            return 2
        beyond = [t for t in chosen if t not in covered_by_order(mine, chosen)]
        if beyond:
            print(f"merge_record: his merge order does not cover: {', '.join(names(beyond))}. Finish them, or the Orchestrator "
                  "decides with --why; it is then recorded as its own", file=sys.stderr)
            return 2
    elif beyond := no_agent(mine, chosen):
        print(f"merge_record: no agent leaves open what was seen to fail, a row of money, access or data, or a reader's open finding: "
              f"{', '.join(names(beyond))}. Finish it and run the check again; name the others with --rows. A stage row counts as "
              "missing only when it reads \"Not run: <stage>, <stage>\" and nothing else", file=sys.stderr)
        return 2
    elif len(a.why.split()) < 3:
        print("merge_record: say why these rows stay open: --why \"<reason>\"", file=sys.stderr)
        return 2
    row = add({"repo": a.repo, "pr": a.pr, "head": a.head, "source": "waiver", "result": "WAIVED", "rows": chosen, "waiver": {
        "by": "owner" if a.owner else role, "terminal": os.environ.get("HC_TERMINAL_ID", ""), "order": a.order, "root": root,
        "why": " ".join((order.get("quote", "") if a.owner else a.why).split())[:300]}})
    print(f"recorded: {row['waiver']['by']} leaves open on {a.repo}#{a.pr} at {a.head[:12]}: {', '.join(names(chosen))}")
    return 0


# --- a merge on his own order --------------------------------------------------------------------------------------
def _ledgers(repo, cwd):
    """(roots, folders): the ledgers whose words of his speak for a merge run in `cwd`, and the checkouts they were typed in."""
    import decision_ledger
    import obligations
    followed = [d["root"] for d in obligations.product_inventories(path().parent) if d["repo"].casefold() == repo.casefold()]
    folders = [f for f in dict.fromkeys([cwd, *followed]) if f and os.path.isdir(f)]
    checkouts = list(dict.fromkeys(decision_ledger.checkout_of(f) for f in folders))
    return list(dict.fromkeys([*(decision_ledger.root_of(f) for f in folders), *checkouts])), checkouts


def his_stop(repo, pr, cwd):
    """Why this merge waits on a hold of his, "" for none: which words, how old, and how it is lifted. It reads the ledgers of
    the folder and the followed project, asks no model and no network; a passed check does not merge over it. A ledger that
    is there and cannot be read keeps the merge waiting; a project with no ledger does not."""
    import decision_ledger
    try:
        import obligations
        roots, folders = _ledgers(repo, cwd)
        beside = list(dict.fromkeys(decision_ledger.checkout_of(d["root"]) for d in obligations.product_inventories(path().parent)
                                    if os.path.isdir(d["root"])))  # a hold that links this repository may be typed in any project
        hold = decision_ledger.his_stop(roots, repo, pr, beside)
        waiting = "" if hold else next(filter(None, (decision_ledger.stop_waiting(f, pr, repo) for f in folders)), "")
    except (Exception, SystemExit) as failed:  # "no hold" and "nobody could read his holds" are not the same answer
        return f"his holds could not be read, run it again ({type(failed).__name__})"
    if waiting and (decision_ledger.mixed(waiting) or not decision_ledger.stop_word(waiting)):
        return f'his words "{waiting[:120]}" are being read, run it again in 20 s. If it says so for ten minutes, read them in his chat yourself and ask him if they leave it open; a new "merge #{pr or "N"}" of his ends the wait'
    if waiting:
        return f'he said "{waiting}" just now. His "go" or "merge it" in that chat lifts it'
    if not hold:
        return ""
    with contextlib.suppress(Exception):  # read in real use: which kind of hold refuses
        import orchestrator_log
        orchestrator_log.signal("hold-refused-merge", every=int(bool(hold.get("every"))), unproven=int(bool(hold.get("unproven"))))
    at, clock = decision_ledger._instant(str(hold.get("ts") or "")), decision_ledger._instant(decision_ledger.now())
    seconds = (clock - at).total_seconds() if at and clock else 0
    age = (f"{int(seconds // 86400)} days ago" if seconds >= 172800 else f"{int(seconds // 3600)} h ago" if seconds >= 3600
           else "under an hour ago")
    words = " ".join(str(hold.get("quote") or "").split())[:120]
    if hold.get("kind") == "unread":  # a wait of ours, no hold of his
        ends = f'; a new "merge #{pr or "N"}" of his ends the wait'
        if hold.get("asked"):
            return f'nobody could tell whether his words "{words}" stop it. Read them in the chat he typed them in, and ask him if they leave it open{ends}'
        return f'his words "{words}" are being read: no model answered yet whether they stop it, and it is asked again by itself. Run it again in five minutes{ends}'
    over = ", which holds every merge here" if hold.get("every") else ""
    again = f'a new "merge #{pr or "N"}" of his'
    lift = (f'His "go" or "merge it" in the chat where he said it lifts it, and so does {again}' if hold.get("stop")
            else f"It is lifted by {again}")
    who = "a message not proven his said" if hold.get("unproven") else "he said"
    return f'{who} "{words}" {age}{over}. {lift}'


def old_stops(repo, cwd):
    """What is told, and not enforced, about older stops of every merge, "" for nothing."""
    import decision_ledger
    try:
        return "; ".join(filter(None, map(decision_ledger.old_stops, _ledgers(repo, cwd)[0])))
    except (Exception, SystemExit):
        return ""


def his_order(repo, pr, head, folders, passed=False):
    """His signed merge order that names this pull request of this repository: its id, what it still waits for ("" when it counts now)
    and the words that may name a condition nobody wrote down. `first`: his "not before" or, on a passed commit, the pull request he puts first: no passed check ends them. id "" without one. Read in the ledger of the folder and of every
    followed project, since an order with a link may be typed in any of them. The newest of them decides, whatever an older one says.
    An order for a class of changes is not read here."""
    import decision_ledger
    import obligations
    followed = list(obligations.product_inventories(path().parent))
    merged = {str(p["number"]) for d in followed if d["repo"].casefold() == repo.casefold() for w in d["windows"] for p in w["prs"]}
    said, read = {}, set()
    for folder in [*folders, *(d["root"] for d in followed)] if pr else ():
        try:
            root = decision_ledger.root_of(folder)
            if root in read:
                continue
            read.add(root)
            state = decision_ledger.replay(root)
            for order in decision_ledger.merge_orders(root, repo, pr, head, state):
                if order.get("t") != "relay" or order["id"] not in said:  # a relayed copy carries the time it was sent, not the time he said it
                    at = decision_ledger._instant(order.get("ts"))
                    said[order["id"]] = (at.timestamp() if at else 0, len(said), order, state)
        except (Exception, SystemExit):  # a ledger that cannot be read holds no order
            continue
    try:
        *_, order, state = max(said.values(), key=lambda s: s[:2])
        first = decision_ledger.merged_first(order, state, merged) if passed else []
        for n in first:  # one that no record knows as merged yet is asked for, up to the first that is not
            if decision_ledger._gh_pr(Path(folders[0]) if folders else Path.cwd(), n, repo).get("state") != "MERGED":
                break
            merged.add(n)
        first = decision_ledger.time_first(order, passed) or " and ".join(f"#{n} to be merged" for n in first if n not in merged)
        why = decision_ledger.order_waits(order, state, passed, merged)
        return SimpleNamespace(id=str(order["id"]), waits=why, first=first, doubt="" if why else decision_ledger.order_doubt(order))
    except ValueError:  # none
        return SimpleNamespace(id="", waits="", first="", doubt="")


def changed_files(gate, repo, pr, head, folders, until):
    """The changed files of the pull request at this commit, or None when they cannot be read. The commit answers alone where it
    lies here and touches nothing of value; before it may hold a merge GitHub's own list is read once, because a checkout with an
    old main also counts what main brought in."""
    import monitoring_only
    import obligations
    import subprocess
    local = None
    for folder in folders:
        try:
            if (monitoring_only.origin_slug(folder) or "").casefold() == repo.casefold():
                got = subprocess.run(["git", "-C", folder, "diff", "--name-only", "--no-renames", f"{obligations.product_main(folder)}...{head}"],
                                     capture_output=True, text=True, timeout=until.left(2))
                local = got.stdout.splitlines() if got.returncode == 0 else None
                break
        except (OSError, ValueError, subprocess.SubprocessError):
            continue  # no main to compare with here
    if local and not gate.value_files(local):
        return local
    try:
        got = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{pr}/files", "--paginate", "--jq", ".[] | .filename, (.previous_filename // empty)"],
                             capture_output=True, text=True, timeout=until.left(4)) if until.left(4) else None
        listed = got.stdout.split("\n")[:-1] if got and got.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        listed = None
    return listed or local or None


def trouble(gate, mine, texts):
    """The open rows that say something is wrong, whatever they are called: seen to fail, a reader's open finding, a failed scenario,
    a stage that does not say nothing failed, a failure in an old row without marks. What a check recorded as only not proven
    (its `red` leaves the row out: blocked, not verified, not walked) is none of them."""
    seen, _, bare = marks(mine)
    apart = [r for r in mine if r.get("red") is not None]
    texts = [t for t in texts if t not in {t for r in apart for t in r.get("rows") or []} - {t for r in apart for t in r["red"]}
             or "open blocking result" in t or gate.FOUND in t or gate.REGRESSED in t]
    return [t for t in texts if t in seen or "open blocking result" in t or gate.FOUND in t or gate.REGRESSED in t or t in bare and re.search(r"FAIL|fail", t)
            or t.startswith("Stages:") and not only_progress(t)]


def with_his_order(found, repo, pr, head, open_, folders, passed=False, until=None, order=None):
    """What his order does for this merge: `order` its id or "", `waits` what a conditional one waits for, `why` what holds the merge
    all the same or "", `note` what stays open, failures first, `alert` what somebody must look at now, `files` those that hold it.

    Only on files of money, access or data does something hold: a failure somebody saw or a reader's open finding. Missing evidence
    never does, nor a commit without a result that can be read: that goes out as an alert at once. Nor does the name of a row."""
    order = order or his_order(repo, pr, head, folders, passed)
    said = SimpleNamespace(order=order.id, waits=order.waits, why="", note=[], alert="", files=[])
    if not order.id or order.waits:
        return said
    gate, mine, until = landing_gate(), about(found, repo, pr, head), until or Until(10)
    _, marked, _ = marks(mine)
    wrong = trouble(gate, mine, open_)
    blank = [t for t in open_ if "names not kept" in t or t == UNREADABLE]
    if not any(r["result"] in ("PASS", "FAIL") and r.get("source") != "stages" for r in mine):
        blank = blank or open_ or ["no check ran on this commit"]
    named = set(gate.value_rows(open_)) | {t for t in open_ if t in marked and not t.startswith("His word:")}
    said.note = sorted(open_ or blank, key=lambda t: t not in wrong and " FAIL" not in t)
    serious = [t for t in said.note if t in wrong or t in named or t in marks(mine)[0] or t.startswith("Stages:")]
    said.alert = "; ".join(([f"his words may name a condition: \"{order.doubt}\""] if order.doubt else []) + [t[:110] for t in serious[:4]])
    failed = [t for t in said.note if t not in serious and RECORDS_FAIL.search(t)]  # a walk or a table that no check marked as seen
    if not wrong and not blank and not failed:
        return said
    files = changed_files(gate, repo, pr, head, folders, until)
    if failed and (files is None or gate.value_files(files)):  # it holds nothing, and on money, access or data it is looked at now
        said.alert = "; ".join(filter(None, [said.alert, *(t[:110] for t in failed[:4])]))
    if blank and (files is None or gate.value_files(files)):
        said.alert = "; ".join(filter(None, [said.alert, "nobody can read what was checked on money, access or data: " + "; ".join(t[:110] for t in blank[:3])]))
    if not wrong:
        return said
    what = "; ".join(t[:110] for t in said.note if t in wrong)[:500]
    if all(t.startswith("Stages:") and not t.startswith("Stages: Failed:") for t in wrong):
        what += f". If nothing failed, write the stage record again (`intent-ledger.sh gate`): {SAY_WHICH}; then merge"
    if files is None:
        said.why = (f"its changed files cannot be read{'' if until.left(1) else ' in time'}, so nobody can say whether it touches money, access or data ({what}). "
                    f"One command settles it: `python3 ~/.agents/bin/pr-landing-gate.py --repo {repo} --pr {pr}`")
    elif touched := gate.value_files(files):
        said.why, said.files = f"it touches money, access or data ({', '.join(touched[:3])}) and {what}", touched[:20]
    return said


def leave_held(repo, pr, head, order, reason, files, seconds):
    """One row merge-order-held for each merge he ordered that waits all the same, and once per commit and reason an open row that is due
    now for the config lead: a wrong hold is seen the same hour. No failure in here changes the answer."""
    import machine_allocator
    import obligations
    row = {"event": "merge-order-held", "repo": repo, "pr": pr, "commit": head, "order": order, "reason": reason[:500], "files": files, "seconds": round(seconds, 1)}
    try:
        add(row)
    except OSError:
        pass
    now, ident = time.time(), obligations.step_id(str(pr), f"his order held {repo} {head} {reason}").replace("after-merge", "order-held")
    try:
        home = machine_allocator.agents_home()
        if ident in obligations.store_state(home)[0]:
            return
        obligations.set_down(home, obligations.shaped(dict(
            t="open", id=ident, source="real-use", session="", repo=repo, pr=str(pr), owner=obligations.CONFIG_CONTACT, scope="config", ts=now, due=now, next_check_at=now,
            item=f"A merge he ordered is held: {repo}#{pr} at {head[:12]}, order {order}: {reason[:300]}", evidence="",
            proof="the merge done, or the reason read and found right",
            next=f"Read whether the hold is right. A wrong one: repair bin/merge_record.py. Then: python3 ~/.agents/bin/obligations.py close {ident} --root ~/.agents --evidence \"...\"")), attempts=2)
    except (Exception, SystemExit):
        pass


def close_held(home, now=None):
    """Close the open rows about a held order whose pull request is merged since, with the merge as the reason. How many. The merge is
    read from what GitHub gave the five-minute reader, never from a command that was let through."""
    import obligations
    held = [r for r in obligations.store_state(home)[0].values() if r["state"] in ("open", "blocked") and str(r["id"]).startswith("order-held-")]
    merged = {(d["repo"].casefold(), str(p["number"])): p.get("mergedAt") for d in obligations.product_inventories(path().parent)
              for w in d["windows"] for p in w["prs"]} if held else {}
    gone = [(r, (str(r.get("repo")).casefold(), str(r.get("pr")))) for r in held]
    for row, key in [g for g in gone if g[1] in merged]:
        obligations.store_add(home, dict(t="close", id=row["id"], ts=time.time() if now is None else now, evidence=f"{row['repo']}#{row['pr']} merged {merged[key] or ''}".strip(),
                                         shows="the merge he ordered is done"), blocking=False)
    return sum(key in merged for _, key in gone)


def leave_note(repo, pr, head, order, note, unread, folders, alert=""):
    """One row merge-note, and one open row of the area that runs the checks, once for the same gaps. "commit", not "head": a note
    is no result. `alert`: what somebody must look at now; its open row is due at once. No failure in here holds the merge."""
    import obligations
    row = {"event": "merge-note", "repo": repo, "pr": pr, "commit": head, "order": order, "open": short(note), "unread": unread, **({"alert": alert[:600]} if alert else {})}
    try:
        if any(all(r.get(k) == row.get(k) for k in ("repo", "pr", "commit", "open", "alert")) for r in events("merge-note")):
            return
        add(row)
    except OSError:  # the record itself cannot be read or written: the open row still names it
        pass
    for folder in folders:
        try:
            obligations.open_left_checks(folder, repo, pr, head, [t[:110] for t in ([alert] if alert else []) + note], alert=bool(alert))
            return
        except (Exception, SystemExit):  # no checkout of this repository: the note itself stands
            continue


# --- results that lie elsewhere ------------------------------------------------------------------------------------
def machines(repo):
    """{name: why it may not be read, or ""} of the other machines that may run a check of this repository; one he ruled out runs none."""
    import connector_registry
    import machine_allocator
    kind = connector_registry.session_boundary("https://github.com/" + repo, connector_registry.read_identity())
    asleep = machine_allocator.left_alone()
    return {m.get("herdr") or m["name"]: asleep.get(m.get("herdr") or m["name"], "") for m in machine_allocator.read_registry().get("machines", [])
            if not m.get("local") and kind in machine_allocator.allowed_boundaries(m)}


def fetched(name, limit):
    """(the text of the record on that machine, "") or ("", why it could not be read)."""
    import machine_allocator
    import subprocess
    try:
        got = machine_allocator.run_hc(["hc", "file", "read", "--on", name, ".agents/state/landing-gates.jsonl"],
                                       capture_output=True, text=True, timeout=limit)
    except (OSError, subprocess.SubprocessError) as exc:
        return "", f"no answer in {round(limit, 1):g} s" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__
    return (got.stdout, "") if got.returncode == 0 else ("", " ".join((got.stderr or "it did not give its record").split())[:120])


def keep(text, name, repo, pr, head, unwritten=None):
    """Copy the results in another machine's record that are about this commit, with that machine's name. How many were new.
    When the caller gave a list, one that cannot be written goes to it, so that it counts now, and is set down beside the record, so that it
    counts from then on."""
    known = {(r.get("at"), r.get("source") or "gate", r["result"]) for r in about(rows(), repo, pr, head)}
    new = [row for row in about(passed_on(text, name), repo, pr, head) if (row.get("at"), row.get("source") or "gate", row["result"]) not in known]
    for row in new:
        try:
            add(row)
        except OSError:
            if unwritten is None:
                raise
            unwritten.append(row)
            with contextlib.suppress(OSError):  # no room beside the record either: it counts for this merge, and the answer names the record
                set_down(row)
    return len(new)


def silent(repo, unread):
    """Those of the unread machines that were asked and gave no answer; one at rest was not asked."""
    try:
        resting = {name for name, why in machines(repo).items() if why}
    except (OSError, ValueError, KeyError, TypeError, SystemExit):
        resting = set()
    return {name: why for name, why in unread.items() if name not in resting}


def elsewhere(wanted, limit=5, unwritten=None):
    """Keep what the other machines recorded for these commits, {repository: [(number, commit)]}; every machine is read once and all at
    the same time. {repository: {machine: why it was not read}}. `unwritten` takes the results this record cannot be written with."""
    from concurrent.futures import ThreadPoolExecutor
    there = {}
    for repo in wanted:
        try:
            there[repo] = machines(repo)
        except (OSError, ValueError, KeyError, TypeError, SystemExit) as exc:
            there[repo] = {"the other machines": f"their list cannot be read ({type(exc).__name__})"}
    awake = sorted({name for of in there.values() for name, why in of.items() if not why})
    pool = ThreadPoolExecutor(max(1, len(awake)))
    try:
        texts = dict(zip(awake, pool.map(lambda name: fetched(name, limit), awake)))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for repo, of in there.items():
        for name in [n for n, why in of.items() if not why]:
            text, of[name] = texts[name]
            for pr, head in wanted[repo] if not of[name] else ():
                keep(text, name, repo, pr, head, unwritten)
    return {repo: {name: why for name, why in of.items() if why} for repo, of in there.items()}


def not_read(unread):
    return "; not read: " + ", ".join(f"{name} ({why})" for name, why in unread.items()) if unread else ""


def take(a):
    """Read the same record on a worker's machine with `hc file read`. A machine he put to rest is not contacted."""
    import machine_allocator
    try:
        resting = machine_allocator.left_alone().get(a.on)
    except (OSError, ValueError, SystemExit):
        resting = "the machine list cannot be read"
    if resting:
        print(f"merge_record: {a.on} was not contacted ({resting}). Run the check here, or wait until it is back", file=sys.stderr)
        return 3
    text, why = fetched(a.on, 30)
    if why:
        print(f"merge_record: {a.on} did not give its record: {why}", file=sys.stderr)
        return 3
    print(f"{keep(text, a.on, a.repo, a.pr, a.head)} results taken from {a.on}")
    return show(a)


def show(a):
    found = rows()
    passed, open_ = judge(found, a.repo, a.pr, a.head)
    far, away = in_database({a.repo: [(str(a.pr), a.head)]})
    if passed and (more := with_far(found, far.get(a.repo, []))):
        passed, open_ = judge(more, a.repo, a.pr, a.head)
    if away:
        print(f"merge_record: not read: {DATABASE} ({away[a.repo]})", file=sys.stderr)
    print(f"PASS {a.repo}#{a.pr} at {a.head}" if passed else f"NOT READY {a.repo}#{a.pr} at {a.head[:12]}: "
          + ("; ".join(open_) or "no check ran on this commit"))
    return 0 if passed else 1


def stages(a):
    """One gate line of an evidence file, called by hooks/intent-ledger.sh gate once the line is written. Nothing here is proof:
    judge() counts a PASS only beside a landing-gate PASS, and a waiver only with his signed order."""
    import monitoring_only
    said = re.search(r"waived by Simon:(.*?)(?:\[order ([\w-]+)\s*\]|$)", a.reason) if a.status == "N/A" else None
    add({"repo": monitoring_only.origin_slug(a.root), "branch": a.branch, "head": a.head, "source": "stages", "tier": a.tier,
         "result": "FAIL" if a.status == "BLOCKED" else a.status, "rows": [] if a.status == "PASS" else short(["Stages: " + a.reason], STAGE_CUT),
         **({"waiver": {"by": "owner", "order": said[2] or "", "root": ledger_root(a.root) if said[2] else "", "why": " ".join(said[1].split())[:300]}} if said else {})})
    if a.status == "BLOCKED" and not re.match(r"Failed: \S", a.reason) and not only_progress("Stages: " + a.reason):
        print(f"merge_record: {SAY_WHICH}. Without either, his merge order for money, access or data waits", file=sys.stderr)
    if said and not said[2]:
        print("merge_record: a merge reads no waiver without his signed order: end the reason with [order <id>]", file=sys.stderr)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, does in (("show", show), ("waive", waive), ("take", take)):
        q = sub.add_parser(name)
        q.add_argument("--repo", required=True)
        q.add_argument("--pr", required=True, type=int)
        q.add_argument("--head", required=True, type=str.lower)
        q.set_defaults(does=does)
        if name == "waive":
            q.add_argument("--rows", default="", help="names, comma separated; without it every open row")
            q.add_argument("--why", default="")
            q.add_argument("--order", default="")
            q.add_argument("--owner", action="store_true")
            q.add_argument("--root", default=os.getcwd(), help="a checkout of the project his order was logged in")
        if name == "take":
            q.add_argument("--on", required=True)
    q = sub.add_parser("send")
    q.add_argument("root", nargs="?", default=os.getcwd())
    q.add_argument("--repo", default="", help="only this repository, without a word")
    q.add_argument("--dry-run", action="store_true")
    q.set_defaults(does=lambda a: int(bool(send(a.repo, 60, a.dry_run).why)) if a.repo else send_folder(a.root, a.dry_run))
    q = sub.add_parser("far")  # for the guard: {repository: [[number, commit]]}
    q.add_argument("wanted", type=json.loads)
    q.set_defaults(does=lambda a: print(json.dumps(dict(zip(("far", "away"), in_database(a.wanted))))))
    q = sub.add_parser("stages")
    for name in ("branch", "head", "status", "tier", "reason"):
        q.add_argument("--" + name, default="")
    q.add_argument("--root", default=os.getcwd())
    q.set_defaults(does=stages)
    a = p.parse_args(argv)
    if a.cmd not in ("stages", "send", "far") and not (re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo) and re.fullmatch(r"[0-9a-f]{40}", a.head)):
        p.error("--repo is owner/name and --head the full commit")
    return a.does(a)


if __name__ == "__main__":
    sys.exit(main())
