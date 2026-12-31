#!/usr/bin/env python3
"""Agent roles from contracts/agent_roles.json, the one source (who owns what, where an out-of-scope
message goes).

  agent_roles.py show            every role: space, owns, routes down, escalates to
  agent_roles.py route <role> <topic words...>
                                 which role owns a topic for a message typed in <role>'s space: prints
                                 "handle", "up <role>" or "down <role>". A routes_down phrase matches as a
                                 substring; a routes_down_intent matches a self cue AND an act stem with typos
                                 fixed per word ("i wqant to test it"), unless an agent-directed cue matches.
  agent_roles.py owner [kind]    who owns each kind of decision between agents and the command it is made by
                                 (`decisions.owners`; bin/decision_owner.py remarks on an order that goes around it)
  agent_roles.py walk-setup <text...>
                                 the phrase that makes an agent brief set up a walk, preview or copilot test for
                                 Simon (the Reviewer owns setup)
  agent_roles.py find  <role> [--cwd DIR]
                                 the live role agent of DIR's profile (bin/boundaries.py); exit 1 if none
  agent_roles.py start <role> [--cwd DIR] [--handover] <brief...>
                                 one per profile: refused while that profile has a live one, unless --handover
                                 (moving the role, e.g. to Codex when the Claude quota ends); start it TOP-LEVEL as a tab named for its
                                 role in its home space (contracts/agent_roles.json `home`)
                                 `sub-orchestrator --scope config` is the shared area role: one on the home machine, for
                                 every profile. Everything that changes or doubts the config goes to it.
  agent_roles.py start <role> --from-page [--area A]   lead in place of one whose machine stays away, from its shared page (tab_resume.py)
  agent_roles.py repoint --from <old address> --to <new address> [--dry-run]
                                 an orchestrator handover: tell every live agent the old terminal launched to
                                 report to the new one (Herdr cannot re-parent a live terminal), and move the
                                 role and profile labels from the old terminal to the new one, so find returns
                                 only the new one while the old finishes; exit 1 if a send failed
  agent_roles.py send  <role> [--area AREA | --scope config] [--cwd DIR] <message...>
                                 send to whoever holds the role, the same from every machine; `sub-orchestrator --area pr-checks` is that
                                 area's lead. Exit 3, typing nothing, when it is blocked on a dialog. Simon's view never moves.
                                 On the home machine an absent role is started with the message as its brief, an area's lead only by the
                                 Orchestrator. Exit 5, KEPT: nobody was reached from here, so the home machine hands it over in seconds, or
                                 once somebody holds the role. Exit 4: not sent, not kept.

The Orchestrator and Reviewer have no parent and a pane in their role's space: the Agents mod puts such an agent in the Team
section and nests the workers it starts with `hc run`. `hc run` cannot make one (it parents the new terminal
to the caller), so their launches go through start/send; the Sub-orchestrator instead uses a real hc child. `--argv '<json list>'` replaces the agent command (default bin/claude-launch.py) for a test.
"""
import contextlib
import difflib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

CONFIG = Path(os.environ.get("AGENT_HOME") or Path.home() / ".agents")
HOME_CONFIG = Path.home() / ".agents"
ROLES_FILE = Path(__file__).resolve().parent.parent / "contracts" / "agent_roles.json"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_setup  # noqa: E402
import boundaries  # noqa: E402

ROLE_NAMES = [r["role"] for r in json.loads(ROLES_FILE.read_text())["roles"] if r["role"] != "worker"]


SUB = "sub-orchestrator"


def scoped_args(args):
    """Explicit scope and area; role names never double as scope aliases."""
    rest, scope, area = [], "project", ""
    args = iter(args)
    for arg in args:
        if arg == "--scope": scope = next(args)
        elif arg == "--area": area = next(args)
        else: rest.append(arg)
    if scope not in ("project", "config"): raise ValueError("scope must be project or config")
    if area and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,14}",area): raise ValueError("area needs a lowercase slug of at most 15 characters")
    return rest,scope,area


def load(path=ROLES_FILE):
    data = json.loads(Path(path).read_text())
    return {r["role"]: r for r in data["roles"]}


def level_of(owner, table=None):
    """The level that holds an open row, by its owner: a role's name, `simon`, an area, or a terminal (a worker's until its label says more)."""
    levels = table or json.loads(ROLES_FILE.read_text())["decisions"]["levels"]
    owner = str(owner or "").lower()
    if owner == "simon":
        return "human"
    for row in levels:
        if owner in (row["level"], *row["roles"]):
            return row["level"]
    return "lead" if owner == "config" else "worker"


def open_rows(root=None):
    """Every open row with its level and its owner."""
    import obligations
    table = json.loads(ROLES_FILE.read_text())["decisions"]["levels"]
    rows = [r for r in obligations.store_state(root or HOME_CONFIG)[0].values() if r["state"] in ("open", "blocked")]
    order = [x["level"] for x in table][::-1]
    return "\n".join(f"{level_of(r.get('owner'), table)} | {r.get('owner') or 'NO OWNER'} | {r['id']} | {r.get('item', '')[:90]}"
                     for r in sorted(rows, key=lambda r: (order.index(level_of(r.get("owner"), table)), r.get("owner") or "", r["id"])))


def ask_up(ident, question, root=None):
    """Hand one open row to the level above its owner, with the question on it. No message: the row is what the other one reads."""
    import obligations
    root = root or HOME_CONFIG
    row = obligations.store_state(root)[0].get(ident)
    if not row or row["state"] not in ("open", "blocked"):
        raise ValueError(f"no open row {ident}")
    order = [x["level"] for x in json.loads(ROLES_FILE.read_text())["decisions"]["levels"]]
    at = order.index(level_of(row.get("owner")))
    if at + 2 >= len(order):
        raise ValueError("the level above is Simon: put it on his list with obligations.py needs-you, with the exact question and your pick")
    parent = ((seats() or {}).get("me") or {}).get("parent") if at == 0 else None
    up = parent or ("config" if at == 0 else "orchestrator")
    obligations.store_add(root, {"t": "block", "id": ident, "owner": up, "reason": f"{up} decides: {question}", "asked_by": row.get("owner") or ""})
    with contextlib.suppress(Exception, SystemExit):  # his words go up with the row; the row went up already
        import raw_words
        items = obligations.store_state(root)[0]
        obligations.link_words(root, row, items, raw_words.needed(row, items))
    return up


def decides(role="", path=ROLES_FILE):
    """The lines of the one table of who decides what: all levels, or the role's own level and whom it asks. '' for an unknown role."""
    levels = json.loads(Path(path).read_text())["decisions"]["levels"]
    out = []
    for at, row in enumerate(levels):
        if role and role not in (row["level"], *row["roles"]):
            continue
        who = "Simon" if row["level"] == "human" else ", ".join(row["roles"])
        out.append(f"{who} decides alone: {'; '.join(row['decides'])}.")
        if row["asks"]:
            up = levels[at + 1]
            out.append(f"  asks {'Simon' if up['level'] == 'human' else 'the ' + ' or '.join(r for r in up['roles'] if r != 'reviewer')}: {'; '.join(row['asks'])}.")
    return "\n".join(out)


def _swapped(a, b):
    """True when a is b with two neighbouring letters swapped ("tset" -> "test")."""
    diff = [i for i in range(len(a)) if len(a) == len(b) and a[i] != b[i]]
    return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]


def _normalize(text, vocab):
    """Lowercased words with each typo of 4+ letters snapped to the closest vocabulary word ("wqant" -> "want")."""
    out = []
    for tok in re.findall(r"[a-z0-9#']+", text.lower().replace("\u2019", "'")):
        if len(tok) >= 4 and tok not in vocab:
            near = difflib.get_close_matches(tok, [v for v in vocab if abs(len(v) - len(tok)) <= 1], n=1, cutoff=0.8)
            near = near or [v for v in vocab if _swapped(tok, v)]
            tok = near[0] if near else tok
        out.append(tok)
    return out


def intent(rule, text):
    """True when text is a first-person ask matching rule's self cue and act stem and none of its unless cues."""
    vocab = {w for key in ("self", "acts", "unless") for cue in rule[key] for w in cue.split() if len(w) >= 4}
    words = _normalize(text, vocab)
    padded = f" {' '.join(words)} "
    if any(f" {cue} " in padded for cue in rule["unless"]):
        return False
    return (any(f" {cue} " in padded for cue in rule["self"])
            and any(w.startswith(stem) for w in words for stem in rule["acts"]))


WHO = r"(?:simon|the user|him|he)"
ACT = r"(?:test|try|walk|click|verify|check|preview|experience|tap)"
WALK_SETUP = [re.compile(p, re.I) for p in (
    rf"\b(?:for|so|let|lets|let's|until|while)\s+{WHO}\s+(?:can\s+|could\s+|to\s+|will\s+|may\s+)?{ACT}",
    rf"\b(?:simon|the user)\s+(?:can|will|could|wants to|is going to|to|then)\s+{ACT}",
    rf"\b(?:walk|guide|pace|take|step)\s+(?:simon|him|the user)\b",
    r"\b(?:test-copilot|copilot (?:test|walk)|walkthrough|walk-through|human walk)\b",
    r"\b(?:his|simon's)\s+(?:walk|test run|preview|phone test)\b",
    r"\b(?:set ?up|boot|bring up|stand up|spin up|prepare)\b[^.\n]{0,80}\bwalk\b",
)]
REVIEWER_ASKED = re.compile(r"\b(?:the )?reviewer (?:asked|requested|wants|needs)\b|\b(?:asked|requested) by the reviewer\b", re.I)


def walk_setup(text):
    """The phrase that makes an agent brief set up a walk for Simon, or '' (also '' when the Reviewer asked for it)."""
    text = str(text or "")
    if REVIEWER_ASKED.search(text):
        return ""
    for pattern in WALK_SETUP:
        m = pattern.search(text)
        if m:
            return m.group(0)
    return ""


def route(roles, role, topic):
    """'handle' when role owns topic, 'down <r>' when it routes topic to a child role, else 'up <target>'."""
    topic = topic.lower()
    me = roles[role]
    # A config ask often names walks, videos or tests as its subject; it stays here unless it also names a PR.
    if any(word in topic for word in me.get("keeps", [])) and not re.search(r"#\d", topic):
        return "handle"
    for key, target in me.get("routes_down", {}).items():
        if key.lower() in topic:
            return f"down {target}"
    for rule in me.get("routes_down_intent", []):
        if intent(rule, topic):
            return f"down {rule['to']}"
    if role == "orchestrator":
        return "handle"
    if any(word in topic for own in me["owns"] for word in _keywords(own)):
        return "handle"
    return f"up {me['escalates_to']}"


def _keywords(text):
    return [w for w in text.lower().replace(",", " ").replace(":", " ").split() if len(w) > 4] or [text.lower()]


SHELLS = {"zsh", "bash", "sh", "fish", "dash", None, ""}


def _run(cmd):
    import machine_allocator
    return machine_allocator.run_hc(cmd, capture_output=True, text=True, timeout=60)


def _terminals(*label):
    p = _run(["hc", "ls", "--json", *(["--label", label[0]] if label else [])])
    if p.returncode:
        raise SystemExit(f"agent_roles: hc ls failed: {p.stderr.strip()}")
    return json.loads(p.stdout)["terminals"]


def has_app():
    """Whether the Herdr app is on this machine. Only it can open a role's space; a server has none."""
    try:
        _run(["herdr-app", "ls"])
        return True
    except FileNotFoundError:
        return False


def _spaces():
    try:
        p = _run(["herdr-app", "ls"])
    except FileNotFoundError:
        raise SystemExit("agent_roles: no Herdr app on this machine, so no role agent starts here; `send` reaches the live one") from None
    return json.loads(p.stdout or "{}").get("spaces", []) if p.returncode == 0 else []


def _herdr(command, args):
    p = _run(["herdr-app", "do", command, json.dumps(args)])
    if p.returncode:
        raise SystemExit(f"agent_roles: herdr-app do {command} failed: {(p.stderr or p.stdout).strip()}")


def profile_here(cwd, ident=None):
    """(profile name, is the owner's) for the repo at cwd. Each profile has its own Orchestrator and Reviewer, so a
    company's or client's role agents never take another's work (2026-12-13, Simon's ask for separate spaces)."""
    name = boundaries.profile_of(boundaries.origin(cwd), str(cwd), ident)
    return name, bool(boundaries.profiles(ident)[name]["owner"])


def repo_name(cwd):
    """The repo's folder name at cwd (its git top level, else the folder itself): the name of its space."""
    return Path(_toplevel(cwd)).name


def _toplevel(cwd):
    p = _run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"])
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else str(Path(cwd).resolve())


def home_folder(roles, role, cwd, profile=None, ident=None):
    """Where a new role space opens: the repo for a role whose home is the repo; else the profile's `home`, Simon's
    home folder for his own profile (this computer: its Orchestrator drives Herdr and every machine), the repo
    otherwise."""
    if roles[role].get("home") == "repo":
        return _toplevel(cwd)
    prof = (boundaries.profiles(ident).get(profile) or {}) if profile else {}
    if prof.get("home"):
        return os.path.expanduser(prof["home"])
    return str(Path.home()) if prof.get("owner") else str(Path(cwd).resolve())


def space_for(roles, role, profile=None, ident=None, cwd=None):
    """The space a role agent's tab lives in: the repo's for a role whose home is the repo, else its profile's,
    named by the profile's label. Personal agents with a login of their own (class personal, a declared login home)
    all stand in their profile's space, their own area (Simon, 2026-12-24).
    In Herdr a space is a place (a project folder on one machine) and agents are tabs in it, so a role agent is a
    tab named for its role, never a space of its own (herdr.dev concepts; Simon, 2026-12-13). None for a worker."""
    if not roles[role]["space"]:
        return None
    p = boundaries.profiles(ident).get(profile) or {} if profile else {}
    own_area = p.get("class") == "personal" and bool(p.get("logins"))
    if roles[role].get("home") == "repo" and cwd and not own_area:  # it sits with the work it reviews (Simon, 2026-12-13)
        return repo_name(cwd)
    return p.get("label") or (profile.title() if profile else roles[role]["space"])


def tab_for(roles, role):
    """The role agent's tab name: the role's own name ("Orchestrator", "Reviewer")."""
    return roles[role]["space"]


def is_role_agent(t, role, space, profile=None, owner=True, tab=None, scope="project"):
    """A live agent (not a shell) on this machine of one scope/profile: labelled with the role, named for it, or
    parentless in its tab; a labelled one must carry this profile's label (the owner's also takes an unlabelled
    legacy agent). An unlabelled agent counts when it sits in the role's tab of this space, or (the owner's only)
    in a space of its own named for the role. A Sub-orchestrator and a config-scope agent are found by label only."""
    if t.get("state") != "live" or "/" in str(t.get("address", "")):
        return False
    labels = t.get("labels") or {}
    where = str(t.get("where") or "").split(" / ")[0]
    if (labels.get("scope") or "project") != scope:
        return False
    if scope == "config":  # one for every profile, and only its labels make it one
        return labels.get("role") == role
    if labels.get("role") == role:  # set by start, before the agent reports what it is
        mine = labels.get("profile")
        return mine == profile if role == SUB or mine or profile is None else owner
    if role == SUB:
        return False
    if t.get("agent") in SHELLS or t.get("parent"):
        return owner and t.get("name") == role and t.get("agent") not in SHELLS
    full = str(t.get("where") or "")
    return ((owner and t.get("name") == role) or (bool(tab) and full == f"{space} / {tab}")
            or (owner and bool(tab) and where == tab))


def find(roles, role, terminals=None, profile=None, owner=True, ident=None, cwd=None, scope="project", area=""):
    if scope not in roles[role].get("scopes",["project"]): return None
    space = space_for(roles, role, profile, ident, cwd)
    if terminals is None:  # `hc ls --json` omits labels: ask for the labelled ones first, then the rest
        config = {t["address"] for t in _terminals("scope=config")}
        tagged = {}
        for name in boundaries.profiles(ident):
            for t in _terminals(f"profile={name}"):
                tagged[t["address"]] = name
        labelled = [dict(t, labels={"role": role, **({"profile": tagged[t["address"]]} if t["address"] in tagged else {})})
                    for t in _terminals(f"role={role}")]
        terminals = labelled
        if role != SUB:  # one without the label still counts; a second one is never started beside it
            known = {t["address"] for t in labelled}
            terminals = labelled + [t for t in _terminals() if t["address"] not in known]
        if role == SUB:
            for t in terminals:
                native = _run(["hc","get",t["address"],"--json"])
                if native.returncode: continue
                t.update(json.loads(native.stdout))
        for t in terminals:
            if t["address"] in config:
                t["labels"] = dict(t.get("labels") or {}, scope="config")
    area = "config" if role == SUB and scope == "config" else area
    found = [t for t in terminals if is_role_agent(t, role, space, profile, owner, tab_for(roles, role), scope)
             and (role != SUB or t.get("parent") and (t.get("labels") or {}).get("area") == area)]
    found.sort(key=lambda t: (t.get("labels") or {}).get("role") != role)  # the labelled one first
    return found[0] if found else None


def led_by(old, terminals=None):
    """Every live terminal `old` leads: its label `lead` names it or, without that label, `old` started it. Herdr fixes a parent at
    the start, so the label is what changes; the sidebar draws its tree from `lead`, else from the parent."""
    named = {t["address"] for t in _terminals(f"lead={old}")}
    rows = _terminals() if terminals is None else terminals
    return [t for t in rows if t.get("state") == "live" and (t["address"] in named or t.get("parent") == old and not _labels(t["address"]).get("lead"))]


def _labels(address):
    """`hc ls` lists none."""
    p = _run(["hc", "get", address, "--json"])
    return json.loads(p.stdout).get("labels") or {} if p.returncode == 0 else {}


def repoint_targets(old, terminals):
    """The agents (not shells) among them: the workers whose reports still go to `old`."""
    return [t for t in led_by(old, terminals) if t.get("agent") not in SHELLS]


def follow(old, new, terminals=None):
    """Put every live terminal of `old` under `new`, by label only: nothing is typed or restarted. Returns those terminals."""
    led = [t for t in led_by(old, terminals) if t["address"] != new]
    for t in led:
        _run(["hc", "label", t["address"], f"lead={new}"])
    return led


def repoint(old, new, terminals=None, send=None, label=None, way=""):
    """Put each live worker of `old` under `new` and tell it to report there. A brief names the role, so a worker reaches the new holder by
    itself; one that still writes to an address does not, as Herdr has no command that re-parents a live terminal (2026-12-11: remote
    workers kept reporting to the Claude orchestrator after the Codex one took over). `way`: the command for that role. Returns [(address, ok)]."""
    if send is None:
        from worker_liveness import dispatch
        send = lambda addr, text: dispatch(addr, text)['delivered']
    way = way or way_to(_labels(old)) or f"hc send {new}"
    text = (f"[from agent-roles] YOUR LEAD CHANGED: {old} handed over to {new}. Send every report, READY, BLOCKED and DONE line "
            f"from now on with `{way} \"...\"`, not to {old}. Reply `{way} \"ack repoint\"` now.")
    results = [(t["address"], bool(send(t["address"], text))) for t in follow(old, new, terminals) if t.get("agent") not in SHELLS]
    move_labels(old, new, label=label)
    return results


def take_over(new, labels):
    """A lead that starts for an area leads what a gone lead of that area left running, as a ReplicaSet takes over the pods
    that match its selector and have no owner left (https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)."""
    tags = [x for pair in labels.items() for x in ("--label", "=".join(pair))]
    try:
        for t in json.loads(_run(["hc", "ls", "--all", "--json", *tags]).stdout or "{}").get("terminals") or []:
            if t.get("state") != "live":
                repoint(t["address"], new, way=way_to(labels))
    except (OSError, ValueError, KeyError, SystemExit, subprocess.SubprocessError) as error:
        print(f"agent_roles: {new} runs, but its area's workers were not all taken over ({error}): agent_roles.py repoint --from <old lead> --to {new}",
              file=sys.stderr)


def move_labels(old, new, label=None, labelled=None):
    """Give `new` the role and profile labels `old` carries and clear them on `old`: the old orchestrator keeps
    running until its work ends, but find, send and the sidebar see one role agent per profile again."""
    label = label or (lambda addr, *pairs: _run(["hc", "label", addr, *pairs]))
    if labelled is None:
        labelled = {}
        for key, values in (("role", ROLE_NAMES), ("profile", boundaries.profiles()), ("scope", ("config",))):
            for value in values:
                for t in _terminals(f"{key}={value}"):
                    labelled.setdefault(t["address"], {})[key] = value
    tags = labelled.get(old) or {}
    if tags:
        label(new, *[f"{k}={v}" for k, v in tags.items()])
        label(old, *[f"{k}=" for k in tags])
    return tags


# Who is handed a row: decided here and nowhere else (Simon, 2026-12-24: "are you sure you're the top orchestrator as
# planned and you're just talking to sub orchestrators"). Rows stay in the one store; only who is handed them changes.
# An area session gets its rows; the Orchestrator gets one that needs Simon, is a risk, crosses two areas, or whose
# area is gone, silent or absent, always with that reason. When the terminals cannot be read, nothing moves.
SILENT_S = 30 * 60
HIS_WORDS = frozenset(("request", "simon", "ask", "ask-audit", "relayed", "subagent-typed", "symptom", "decision",
                       "pr-question", "reply-watch"))
ADDRESS = re.compile(r"^((?:[\w.-]+/)?t\d[a-z0-9]*)(?![\w@-])")  # `t17@<machine>` is nobody here
NEEDS_SIMON = re.compile(r"(?i)\b(?:waits?|waiting|blocked|needs?) (?:on |for )?simon\b")


def terminal_of(owner):
    """The terminal address a row's owner names ("t4 export-page" -> "t4"), or ""."""
    found = ADDRESS.match(str(owner or "").strip())
    return found[1] if found else ""


def role_of(address, run=None, timeout=2):
    """The role label of one terminal, '' when there is none or it cannot be read: one read, where seats() takes several."""
    try:
        p = (run or _hc_quick)(["hc", "get", address, "--json"], capture_output=True, text=True, timeout=timeout)
        return str((json.loads(p.stdout or "{}").get("labels") or {}).get("role") or "") if p.returncode == 0 else ""
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return ""


def seats(me=None, run=None, timeout=2):
    """{"terms": {address: {parent, name, live}}, "subs": {address: {scope, profile, area, blocked}}, "tops",
    "reviewers", "me": {address, role, scope, profile, area}} from one `hc ls` and the role labels; None when the
    terminals cannot be read. AGENT_SEATS (or the obligation tests' OBLIGATIONS_LIVE) replaces the read."""
    me = os.environ.get("HC_TERMINAL_ID", "") if me is None else me

    def read(*args):
        p = (run or _hc_quick)(["hc", *args], capture_output=True, text=True, timeout=timeout)
        if p.returncode:
            raise ValueError("hc " + args[0] + " failed")
        return json.loads(p.stdout)

    try:
        stub = os.environ.get("AGENT_SEATS", os.environ.get("OBLIGATIONS_LIVE"))
        if stub is not None:
            data = json.loads(stub or "[]")
            terminals = data.get("terminals") if isinstance(data, dict) else data
            labels = {t["address"]: t.get("labels") or {} for t in terminals}
        else:
            terminals = read("ls", "--json")["terminals"]
            labels = {}
            for role in (SUB, "orchestrator", "reviewer"):
                for t in read("ls", "--json", "--label", "role=" + role)["terminals"]:
                    labels[t["address"]] = {"role": role}
            for address in [a for a, v in labels.items() if v["role"] == SUB] + ([me] if me else []):
                labels[address] = read("get", address, "--json").get("labels") or {}
        out = {"terms": {}, "subs": {}, "tops": set(), "reviewers": set(), "me": {"address": me, "role": ""}}
        for t in terminals:
            address, found = t["address"], labels.get(t["address"]) or {}
            live = t.get("state", "live") == "live" and ("agent" not in t or t["agent"] not in SHELLS)
            out["terms"][address] = {"parent": t.get("parent"), "name": t.get("name") or "", "live": live,
                                     "working": live and _state(t) == "working"}
            role, scope = found.get("role", ""), found.get("scope") or "project"
            if address == me:
                out["me"] = {"address": me, "role": role, "scope": scope, "profile": found.get("profile"),
                             "area": found.get("area", "")}
            if not live:
                continue
            if role == SUB:
                out["subs"][address] = {"scope": scope, "profile": found.get("profile"), "area": found.get("area", ""),
                                        "blocked": _state(t) == "blocked"}
            elif role == "orchestrator":
                out["tops"].add(address)
            elif role == "reviewer":
                out["reviewers"].add(address)
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return None


def area_seats(me=None, run=None, timeout=2):
    """seats() for whoever hands out rows: None once `takes_rows` is false, the one way back, so every reader of rows
    then does what it did before there were areas. None too for a session that is no Orchestrator or area lead: its
    hooks cost one `hc get` on every message, not the whole fleet's read."""
    me = os.environ.get("HC_TERMINAL_ID", "") if me is None else me
    if not load().get(SUB, {}).get("takes_rows", True):
        return None
    if me and os.environ.get("AGENT_SEATS", os.environ.get("OBLIGATIONS_LIVE")) is None:
        if role_of(me, run, timeout) not in ("orchestrator", SUB):
            return None
    return seats(me, run=run, timeout=timeout)


def _hc_quick(cmd, **kwargs):
    import machine_allocator
    return machine_allocator.run_hc(cmd, **kwargs)


def role_addresses():
    """Terminals the Orchestrator may talk to now: the live Sub-orchestrators and Reviewers."""
    live = seats(me="")
    return set(live["subs"]) | live["reviewers"] if live else set()


def area_of(address, live):
    """The Sub-orchestrator `address` is, or descends from, else ""."""
    seen = set()
    while address and address not in seen and len(seen) < 32:
        if address in live["subs"]:
            return address
        seen.add(address)
        address = (live["terms"].get(address) or {}).get("parent")
    return ""


def on_it(live, row):
    """True when a working agent below an area lead owns the row: someone is on it, so its area is not silent."""
    address = terminal_of(row.get("owner"))
    lead = address in live["subs"] or address in live["tops"]
    return not lead and bool((live["terms"].get(address) or {}).get("working"))


def pr_areas(rows, live):
    """{PR number: Sub-orchestrators holding it}: an area holds the PRs its own rows name and its people are named for."""
    import work_queue
    out = {}
    held = [(r.get("pr"), terminal_of(r.get("owner"))) for r in rows]
    held += [(n, address) for address, t in live["terms"].items() if t["live"] for n in work_queue.named_prs(t["name"])]
    for number, address in held:
        holder = area_of(address, live) if number else ""
        if holder:
            out.setdefault(str(number), set()).add(holder)
    return out


def _came_up(row, words):
    """Why a row is the Orchestrator's whoever works it, or ""."""
    kinds = json.loads(ROLES_FILE.read_text())["messages"]["kinds"]
    said = lambda kind: re.search(r"\b(?:%s)\b" % "|".join(kinds[kind]["labels"]), words)  # noqa: E731
    if (row.get("status") == "simon" or str(row.get("owner") or "").lower().startswith(("simon", "you"))
            or NEEDS_SIMON.search(words) or said("question")):
        return "needs Simon"
    if row.get("merge_order"):
        return "his merge word"
    if row.get("smoke_failed") or "This watch FAILED" in words or said("risk"):
        return "a risk"
    if said("conflict"):
        return "a conflict between areas"
    return ""


def home(row, live, profile, prs=None, config_root=False):
    """(the Sub-orchestrator that is handed this row, why the Orchestrator is handed it). Both set: the area works it
    and the Orchestrator hears of it. Both empty: it stays with the session that holds it."""
    settings = load()[SUB]
    standing = settings.get("standing_area", "")
    subs = {a: s for a, s in live["subs"].items() if s["scope"] == "config" or s["profile"] == profile}
    areas = {s["area"]: a for a, s in subs.items() if s["scope"] == "project"}
    config = next((a for a, s in subs.items() if s["scope"] == "config"), "")
    source, address = row.get("source"), terminal_of(row.get("owner"))
    words = " ".join(str(row.get(k) or "") for k in ("item", "next", "report"))
    why = _came_up(row, words)
    silent = "its area was told over %d minutes ago and has not acted" % (SILENT_S // 60) if row.get("silent") else ""
    holders = {area_of(address, live), area_of(terminal_of(row.get("from")), live)} & set(subs)
    of_pr = (prs or {}).get(str(row["pr"]), set()) & set(subs) if row.get("pr") else set()
    # A row in the config repository is config work when nothing names another owner: not marked for a project, held
    # by no area and by no live session. 24 Dec 2026: every row there went to the config lead, whosever it was.
    unowned = (row.get("scope") != "project" and not (holders or of_pr)
               and not (live["terms"].get(address) or {}).get("live"))
    if row.get("scope") == "config" or row.get("owner") == SUB or config_root and unowned:
        if config:
            return config, why or silent
        return "", why or "the config Sub-orchestrator is not live"
    named = re.fullmatch(SUB + r":([\w-]+)", str(row.get("owner") or ""))
    if named:  # held by an area's role, not by a terminal: a step after a merge
        if named[1] in areas:
            return areas[named[1]], why or silent
        return "", why or "no Sub-orchestrator of area %s is live" % named[1]
    if source == "scheduled":  # a session's own timer
        return "", ""
    holders = holders or of_pr
    if len(holders) > 1:
        return "", why or "it crosses " + " and ".join(sorted(subs[a]["area"] for a in holders))
    if holders:
        area = holders.pop()
        blocked = "area %s waits on a dialog" % subs[area]["area"] if subs[area]["blocked"] else ""
        return area, why or blocked or silent
    if row.get("merge_order") and row.get("pr") and standing in areas:  # his word on a pull request, whoever wrote it down: its lead lands it
        return areas[standing], why or silent
    default = not address or address in live["tops"]
    if not default and not (live["terms"].get(address) or {}).get("live"):
        if "/" not in address or address in live["terms"]:  # a far terminal that is not listed here proves nothing
            if row.get("area") in areas:  # noted while its owner lived (obligations.rehome)
                return areas[row["area"]], why or silent
            return "", why or "its owner %s is gone" % address
    if default and source in HIS_WORDS:
        return "", why
    if not default and not row.get("pr") and source != "queue":
        return "", why or "its worker %s is in no area" % address
    if row.get("pr") or source in ("product", "queue"):
        if standing in areas:
            blocked = "area %s waits on a dialog" % standing if subs[areas[standing]]["blocked"] else ""
            return areas[standing], why or blocked or silent
        return "", why or "no Sub-orchestrator holds it and %s is not live" % standing
    return "", why or ("" if source in HIS_WORDS else "no area holds it")


def handed(rows, live, config_root=False):
    """The rows this session is handed: an area session its own, the Orchestrator those no area takes plus those that
    came up, each with `up`, the reason. Any other session, and a failed terminal read, gets them unchanged."""
    me = (live or {}).get("me") or {}
    if me.get("role") not in ("orchestrator", SUB):
        return rows
    if me["role"] == "orchestrator" and me.get("scope", "project") != "project":
        return rows
    prs, out = pr_areas(rows, live), []
    for row in rows:
        area, why = home(row, live, me.get("profile"), prs, config_root)
        if me["role"] == SUB:
            if area == me["address"]:
                out.append(row)
        elif why:
            out.append(dict(row, up=why))
        elif not area:
            out.append(row)
    return out


def _one_at_a_time():
    """Two agents that find no live one at the same moment must not both start it."""
    import fcntl
    path = Path(os.environ.get("AGENT_ROLES_LOCK") or Path.home() / ".agents" / "state" / "agent-roles.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(path, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def sub_parent(roles, cwd, profile, owner, ident=None, *, automatic=False, scope="project"):
    """(address, profile) of the Top it is started for. Read native identity; direct creation belongs to the Top, config service
    wake resolves its home Top. The config folder names a profile of its own, but its one service serves every Top."""
    caller = os.environ.get("HC_TERMINAL_ID", "")
    p = _run(["hc","get",caller,"--json"]) if caller else None
    native = json.loads(p.stdout) if p and not p.returncode else {}
    labels = native.get("labels") or {}
    if (labels.get("role") == "orchestrator" and (labels.get("scope") or "project") == "project"
            and (labels.get("profile") == profile or scope == "config" and labels.get("profile"))):
        return native["address"], labels["profile"]
    if automatic:
        top = find(roles,"orchestrator",profile=profile,owner=owner,ident=ident,cwd=cwd)
        if top: return top["address"], profile
    raise SystemExit("agent_roles: only the native Orchestrator starts a Sub-orchestrator; send config work to its service with --scope config")


def own_login(profile, argv, ident=None):
    """argv on the profile's own login, or a refusal. 24 Dec 2026: a restarted personal role named no login folder, so it
    would have opened on the work login, which is the default one."""
    ident = boundaries.identity() if ident is None else ident
    program = Path(argv[0]).name.split("-")[0].split(".")[0]
    if program not in boundaries.LOGIN_ENV:
        return list(argv)
    import worker_launch
    provider = {agent: name for name, agent in worker_launch.AGENT_KIND.items()}[program]
    env = boundaries.start_env(profile, program, ident)
    dropped = {value for flag, value in zip(env, env[1:]) if flag == "-u"}

    def run(cmd, **kwargs):  # the login is read in the environment the start will have
        return subprocess.run(cmd, env={k: v for k, v in os.environ.items() if k not in dropped}, **kwargs)

    problem = worker_launch.login_problem(provider, boundaries.profiles(ident)[profile]["class"], None, ident, run, profile)
    try:  # side work: counting a start never stops it
        import orchestrator_log
        orchestrator_log._append([dict(t="role-login", at=time.time(), refused=bool(problem))], orchestrator_log.log_path())
    except Exception:
        pass
    if problem:
        raise SystemExit(f"agent_roles: nobody is started for {profile}: {problem}")
    return ["env", *env, *argv]


def start_sub(roles,cwd,brief,argv,ident,scope,area,*,automatic=False):
    profile,owner=profile_here(cwd,ident)
    parent,profile=sub_parent(roles,cwd,profile,owner,ident,automatic=automatic and scope == "config",scope=scope)
    area="config" if scope == "config" else area
    if not area: raise SystemExit("agent_roles: a project Sub-orchestrator needs --area <slug>")
    if argv is None:
        provider=agent_setup.current_provider()
        if provider not in ("openai","anthropic"): raise SystemExit("agent_roles: no native subscription provider identified")
        launcher="codex-launch.py" if provider == "openai" else "claude-launch.py"
        flags=agent_setup.launch_flags(provider,"lead")
        if provider == "openai": flags=["--model",agent_setup.resolve_tier(provider,"top"),"-c",'model_reasoning_effort="high"']
        argv=[str(ROLES_FILE.parent.parent/'bin'/launcher),*flags]
    argv=own_login(profile,argv,ident)
    command=["hc","run","--bg","--name",f"sub-orchestrator-{area}","--cwd",str(cwd),"--parent",parent,"--outlive-parent","--keep",
             "--label","role="+SUB,"--label","scope="+scope,"--label","area="+area,"--label","profile="+profile,
             "env","AGENT_DELEGATED_WORKER=0",*argv,f"/sk:{roles[SUB]['skill']} "+brief]
    result=_run(command)
    if result.returncode: raise SystemExit("agent_roles: native Sub-orchestrator start failed: "+(result.stderr or result.stdout).strip())
    made=json.loads(result.stdout)
    if made.get("parent") != parent or not made.get("address"):
        raise SystemExit("agent_roles: native start did not prove the parent; inspect hc get before any retry")
    try:
        import orchestrator_log
        orchestrator_log._append([dict(t='sub-orchestrator-start',at=time.time(),scope=scope,parent_verified=True)],orchestrator_log.log_path())
    except OSError: pass
    take_over(made["address"],dict(role=SUB,scope=scope,area=area,profile=profile))
    return made["address"]


def start(roles, role, cwd, brief, argv=None, ident=None, handover=False, terminals=None, scope="project", area="", automatic=False):
    import machine_allocator
    if machine_allocator.quiet_active(machine_allocator.read_hold()):
        raise SystemExit("agent_roles: machine quiet by verified sleep order")
    row = roles[role]
    if scope not in row.get("scopes",["project"]): raise SystemExit("agent_roles: role does not hold this scope")
    if not row["space"] and role != SUB:
        raise SystemExit(f"agent_roles: role {role!r} has no space, so it is a worker: use worker_launch.py")
    if scope == "config":
        import config_home
        if not config_home.is_home()[0]:
            raise SystemExit("agent_roles: the config Sub-orchestrator runs on the home machine only; report to your parent")
        cwd = str(CONFIG)
    profile, owner = profile_here(cwd, ident)
    live = find(roles, role, terminals, profile, owner, ident, cwd, scope, area)
    if live and not handover:  # one per profile; a second only while the role moves (Simon, 2026-12-13 and -14)
        raise SystemExit(f"agent_roles: the {'config' if scope == 'config' else profile} {role} is live at "
                         f"{live['address']}: use `send`, or "
                         f"`start --handover` to move the role, then `repoint --from {live['address']} --to <new>`")
    if role == SUB: return start_sub(roles,cwd,brief,argv,ident,scope,area,automatic=automatic)
    space, tab = space_for(roles, role, profile, ident, cwd), tab_for(roles, role)
    if scope == "config":
        tab = json.loads(ROLES_FILE.read_text())["scopes"]["config"]["prefix"] + " " + tab
    argv = argv or [str(ROLES_FILE.parent.parent / "bin" / "claude-launch.py"),
                    *agent_setup.launch_flags("anthropic", role.lower())]
    argv = own_login(profile, argv, ident)
    task = (f"/sk:{row['skill']} " if row.get("skill") else "") + brief
    before = {t["address"] for t in _terminals()}
    home = next((s for s in _spaces() if s.get("name") == space and not s.get("machine")), None)
    common = {"folder": cwd if scope == "config" else home_folder(roles, role, cwd, profile, ident), "argv": argv, "task": task, "focus": False}
    if home:  # the role's home space exists: the role agent is a new tab in it
        _herdr("tab.new", {"name": tab, "space": home["id"], **common})
    else:
        _herdr("space.new", {"name": space, "tab": tab, **common})
    for _ in range(40):
        new = [t for t in _terminals() if t["address"] not in before and t.get("state") == "live"
               and "/" not in str(t["address"])]
        if new:
            _run(["hc", "label", new[0]["address"], f"role={role}", f"profile={profile}",
                  *(["scope=config"] if scope == "config" else [])])
            _run(["hc", "keep", new[0]["address"]])  # the same address after a restart: servers' workers may write to that one only
            return new[0]["address"]
        time.sleep(0.25)
    raise SystemExit(f"agent_roles: started {role} but no new terminal appeared in 10 s; read `herdr-app ls`")


def _state(t):
    s = t.get("status")
    return s if isinstance(s, str) else (s or {}).get("state")


def above(role, profile, scope="project", area=""):
    """The live agent of this role (and area) of this profile over the calling terminal, or None; the config lead is every profile's. `hc ls` on a server shows no terminal of another
    machine, but each parent's address leads there."""
    import agent_door
    at = os.environ.get("HC_TERMINAL_ID", "")
    for _ in range(agent_door.CLIMB):
        t = agent_door._get(at) if at else {}
        labels, status = t.get("labels") or {}, t.get("status")
        if (labels.get("role"), labels.get("scope") or "project", t.get("state")) == (role, scope, "live") and (
                scope == "config" or (labels.get("profile"), labels.get("area") if area else "") == (profile, area)):
            return dict(t, agent=t.get("agent") or (status.get("app") if isinstance(status, dict) else None))
        at = t.get("parent") or ""
    return None


KEPT = 5  # send()'s exit code for a text that waits for the home machine: on its way, not delivered


def kept_as(role, profile, scope="project", area=""):
    """Who a kept text is for. `profile` is the sender's: when a lead stays away the text goes to that profile's own Orchestrator."""
    return dict(role=role, profile=profile, **({"scope": scope} if scope == "config" else {"area": area} if area else {}))


def way_to(labels):
    """The command that reaches whoever holds the role in these labels, from any machine, or "" for a terminal without a role."""
    role = labels.get("role")
    where = " --scope config" if labels.get("scope") == "config" else f" --area {labels.get('area')}" if role == SUB else ""
    return f"python3 ~/.agents/bin/agent_roles.py send {role}{where}" if role in ROLE_NAMES else ""


def keep_for(role, profile, message, to="", scope="project", area=""):
    """(exit code, line): the text waits for whoever holds the role, and the home machine hands it over (bin/session-reaper.py
    relay_lost). It waits in the shared database. One that may not stand there, one that no terminal sent and one from a machine whose
    database is away waits in a file here, on its sender's mark. Nothing is promised for a text the home machine could not find."""
    import config_feed
    import worker_liveness
    me = os.environ.get("HC_TERMINAL_ID", "")
    name, whose = ("config Sub-orchestrator", "") if scope == "config" else (f"lead of {area}" if area else role, f" of {profile}")
    kept = [dict(kept_as(role, profile, scope, area), to=to or name, text=message, at=time.time())]
    if me and config_feed.role_message(profile, config_feed.role_row(kept[0], me)):
        worker_liveness.ring(me, worker_liveness.IN_DATABASE + "=1")
        found = True
    else:
        found = worker_liveness.keep_marked(me, kept, or_none=True) if me else worker_liveness.keep_texts(worker_liveness.PROGRAM, kept)
    if found:
        return KEPT, (f"KEPT: the {name}{whose} could not be reached from this machine now. The home machine hands the text over "
                   "within seconds, or as soon as somebody holds that role. Don't send it again")
    return 4, (f"NOT SENT: the {name}{whose} could not be reached from this machine, and the home machine would not find a kept text. "
               "Write the whole report as your final message")


def send(roles, role, cwd, message, argv=None, scope="project", area="", target_profile=None, wake=True, typed=False):
    """(exit code, line): the address it reached, or the blocked notice. It never moves Simon's view (2026-12-22).
    wake=False starts nobody. typed=True: an agent wrote the message; exit code 4 when it was refused. KEPT is on its way, not delivered."""
    stands, cwd = cwd, str(CONFIG) if scope == "config" else cwd
    profile, owner = profile_here(cwd)
    if target_profile is not None:
        profiles=boundaries.profiles()
        if role not in ("orchestrator", SUB) or scope != "project" or target_profile not in profiles:
            return 2,"WAITING: unknown profile Orchestrator route; the row stays open"
        profile,owner=target_profile,bool(profiles[target_profile].get("owner"))
    t = find(roles, role, profile=profile, owner=owner, cwd=cwd, scope=scope, area=area)
    mine = {}
    if role != "orchestrator" and scope != "config":
        import agent_door
        mine = agent_door.who(os.environ.get("HC_TERMINAL_ID", "")) if os.environ.get("HC_TERMINAL_ID") else {}
        why = agent_door.across_profiles(t["address"]) if t else ""
        if why or not t and mine.get("profile") and mine["profile"] != profile and mine["scope"] != "config":
            return 2, "NOT SENT: " + (why or f"{agent_door.ACROSS} {profile} has no live {role}. Give it to the Orchestrator of {profile}: "
                                             f"agent_roles.py send orchestrator --cwd {cwd} \"<message>\"")
    if not t and target_profile is not None:
        import config_home
        if not config_home.is_home()[0]:  # its terminal may be on the home machine, which no other one sees
            return keep_for(role, profile, message)
        return 2,"WAITING: the originating profile Orchestrator is absent; the row stays open"
    if not t and scope == "config" and not argv:
        import config_home
        if not config_home.is_home()[0]:  # it runs on the home machine alone, so nobody is started here
            import agent_door
            me = os.environ.get("HC_TERMINAL_ID")
            profile = (agent_door.who(me).get("profile") if me else "") or profile_here(stands)[0]
            t = above(role, profile, scope)
            if not t:
                return keep_for(role, profile, message, scope=scope)
    if not t and not wake:
        return 2, f"WAITING: no live {role}; nobody is started for this message"
    # Only the Orchestrator starts an area's lead, and only where the Herdr app is.
    if not t and not argv and (area or role != SUB) and not ((not area or mine.get("role") == "orchestrator") and has_app()):
        t = above(role, profile, area=area)
        if not t:
            return keep_for(role, profile, message, area=area)
    far = bool(t) and "/" in t["address"]
    if not t:
        with _one_at_a_time():
            t = find(roles, role, profile=profile, owner=owner, cwd=cwd, scope=scope, area=area)
            address = None if t else start(roles, role, cwd, message, argv, scope=scope, area=area, automatic=True)
    if not t:
        pass
    elif _state(t) == "blocked":
        where = t.get("where") or f"{space_for(roles, role, profile, cwd=cwd)} / {tab_for(roles, role)}"
        kept = ""
        if typed:  # a program sends its own again; an agent's text goes out by itself (bin/session-reaper.py relay_lost)
            import worker_liveness
            kept = " " + worker_liveness.keep_and_hand_over(os.environ.get("HC_TERMINAL_ID"), [dict(
                to=t["address"], text=message, at=time.time(), **(kept_as(role, profile, scope, area) if far else {}))])
        return 3, (f"BLOCKED: {role} ({t['address']}) waits on a dialog in Herdr tab \"{where}\", and Herdr has "
                   f"notified Simon. Read its prompt with hc read {t['address']}; tell him the tab and the input it needs.{kept}")
    else:
        from worker_liveness import dispatch
        result = dispatch(t['address'], message, **({"typed": True} if typed else {}))
        if result.get('remark'):
            print(result['remark'], file=sys.stderr)
        if result.get('refused'):
            if typed and result.get('held'):
                import worker_liveness
                return 4, result['next'] + ' ' + worker_liveness.keep_sent([(t['address'], message)])
            return 4, result['next']
        if far and not result['delivered'] and not result.get('pending'):
            return keep_for(role, profile, message, t['address'], scope, area)
        if not result['delivered'] and not result.get('pending'):
            raise SystemExit(f"agent_roles: unconfirmed dispatch to {t['address']}; next: {result['next']}")
        address = t["address"]
    if t and result.get('pending'):
        return 2, f"PENDING {address}: delivery not yet confirmed; {result['next']}"
    return 0, address


def forward(roles, role, args):
    """Relay Simon's words to another role verbatim (bin/ask_binding.py forward_text verifies he typed them here);
    a subject guess rides on its own "Relayer's guess (unverified)" line, never mixed into his words."""
    import ask_binding
    dry = "--dry-run" in args
    args = [a for a in args if a != "--dry-run"]
    args, scope, area = scoped_args(args)
    opts = {k: v for k, v in zip(args[::2], args[1::2])}
    if role not in roles or not opts.get("--quote"):
        print("usage: agent_roles.py forward <role> --cwd <repo> --quote \"<his words>\" [--guess \"<subject>\"] "
              "[--transcript <this session's transcript>]", file=sys.stderr)
        return 2
    try:
        text = ask_binding.forward_text(opts["--quote"], ask_binding.transcript_for(opts.get("--transcript", "")),
                                        opts.get("--guess", ""), os.environ.get("HC_TERMINAL_ID", ""))
    except ValueError as err:
        print(f"agent_roles: {err}", file=sys.stderr)
        return 1
    if dry:
        print(text)
        return 0
    code, line = send(roles, role, opts.get("--cwd") or os.getcwd(), text, scope=scope, area=area)
    print(line)
    return code


def _opts(args):
    cwd, argv, rest = os.getcwd(), None, []
    handover = "--handover" in args
    args = [a for a in args if a != "--handover"]
    it = iter(args)
    for a in it:
        if a == "--cwd":
            cwd = next(it)
        elif a == "--argv":
            argv = json.loads(next(it))
        else:
            rest.append(a)
    return cwd, argv, " ".join(rest), handover


def reply_route(cwd=None, *, source=None):
    """The existing row stores a role/profile, never a terminal address or message text."""
    if source:
        native=_run(["hc","get",source,"--json"])
        item=json.loads(native.stdout) if not native.returncode else {}
        profile=(item.get("labels") or {}).get("profile")
    else:
        cwd=str(cwd or CONFIG)
        native=_run(["git","-C",cwd,"rev-parse","--show-toplevel"])
        if native.returncode or not native.stdout.strip(): return None
        profile=profile_here(cwd)[0]
    return dict(role="orchestrator",profile=profile) if isinstance(profile,str) and profile in boundaries.profiles() else None


def report_to_origin(roles,root,row_id,text,*,own_fault=False):
    import obligations
    route=reply_route(str(CONFIG)) if own_fault else obligations.store_state(Path(root))[0].get(row_id,{}).get("reply_to")
    if not isinstance(route,dict) or route.get("role") != "orchestrator" or not isinstance(route.get("profile"),str) or route["profile"] not in boundaries.profiles():
        return 2,"WAITING: missing originating profile route; the row stays open"
    result=send(roles,"orchestrator",str(root),text,target_profile=route["profile"],typed=True)
    try:
        import orchestrator_log
        orchestrator_log._append([dict(t='sub-orchestrator-route',at=time.time(),kind='own-fault' if own_fault else 'origin',delivered=result[0]==0)],orchestrator_log.log_path())
    except OSError: pass
    return result


def config_idle(root,terminals=None):
    """A status check, never a kill: unknown inventory and every open config row retain the service."""
    import obligations
    rows=sum(row.get('state') in ('open','blocked') for row in obligations.ours(obligations.store_state(Path(root))[0].values()))
    workers,unknown=0,0
    if terminals is None:
        try:
            terminals=[]
            for item in _terminals('scope=config'):
                native=_run(["hc","get",item['address'],"--json"])
                if native.returncode: unknown+=1
                else: terminals.append(dict(item,**json.loads(native.stdout)))
        except (OSError,ValueError,KeyError,SystemExit): unknown+=1
    for item in terminals:
        if item.get('state') != 'live': continue
        labels=item.get('labels') or {}
        if labels.get('role') in ('orchestrator','reviewer',SUB): continue
        status=item.get('status') or {}
        app=item.get('agent') or (status.get('app') if isinstance(status,dict) else None)
        if not app or labels.get('scope') != 'config': unknown+=1
        elif app not in SHELLS: workers+=1
    return dict(rows=rows,workers=workers,unknown_workers=unknown,can_close=not(rows or workers or unknown))


def migrate_config_rows(root,at=None):
    """One explicit migration, not an accepted role alias; preserve source, proof and state."""
    import obligations
    changed=0
    for row in obligations.store_state(Path(root))[0].values():
        if row.get('owner') == 'config-orchestrator':
            obligations.store_add(Path(root),dict(t='update',id=row['id'],ts=at or time.time(),
                changes=dict(owner=SUB,scope='config',next_check_at=row.get('next_check_at'))))
            changed+=1
    return changed


def main(argv):
    if argv == ["role-hook"]:
        try:
            payload=json.load(sys.stdin)
            if isinstance(payload,dict):
                role_hook(payload)
        except Exception as error:
            try:
                from config_events import record_hook_error
                record_hook_error('bin/agent_roles.py',error)
            except Exception:
                pass
        return 0
    roles = load()
    if argv[:1] == ["decides"]:
        text = decides(*argv[1:2])
        print(text or f"no role {argv[1]}; roles: {', '.join(roles)}")
        return 0 if text else 2
    if argv[:1] == ["owner"]:
        import decision_owner
        rows = decision_owner.owners()
        wanted = argv[1:2] or list(rows)
        print("\n".join(f"{kind}: {decision_owner.whose(kind)}" for kind in wanted if kind in rows) or f"no kind {argv[1]}; kinds: {', '.join(rows)}")
        return 0 if set(wanted) <= set(rows) else 2
    if argv[:1] == ["rows"]:
        print(open_rows())
        return 0
    if argv[:1] == ["up"]:
        try:
            print(f"{argv[1]} waits for {ask_up(argv[1], argv[2])} now")
            return 0
        except (IndexError, ValueError, OSError) as why:
            print(f"usage: agent_roles.py up <row id> \"<question>\": {why}", file=sys.stderr)
            return 2
    if argv[:1] == ["source-route"]:
        opts=dict(zip(argv[1::2],argv[2::2]))
        route=reply_route(source=opts.get("--from")) if opts.get("--from") else None
        print(json.dumps(route))
        return 0 if route else 2
    if argv[:1] == ["config-idle"]:
        cwd,_a,_t,_h=_opts(argv[1:])
        print(json.dumps(config_idle(cwd)))
        return 0
    if argv[:1] in (["report-to-origin"],["report-own-fault"]):
        own=argv[0]=="report-own-fault"
        if not own and len(argv)<2: return 2
        cwd,_a,text,_h=_opts(argv[1:] if own else argv[2:])
        code,line=report_to_origin(roles,cwd,"" if own else argv[1],text,own_fault=own)
        print(line)
        return code
    if argv[:1] == ["migrate-config-rows"]:
        cwd,_a,_t,_h=_opts(argv[1:])
        print(migrate_config_rows(cwd))
        return 0
    if argv[:1] == ["walk-setup"]:
        hit = walk_setup(" ".join(argv[1:]))
        print(hit)
        return 0 if hit else 1
    if argv[:1] == ["route"] and len(argv) >= 3:
        print(route(roles, argv[1], " ".join(argv[2:])))
        return 0
    if argv[:1] == ["forward"] and len(argv) >= 2:
        return forward(roles, argv[1], argv[2:])
    if argv[:1] in (["find"], ["start"], ["send"]) and len(argv) >= 2:
        action, role = argv[:2]
        options,scope,area=scoped_args(argv[2:])
        if role not in roles:
            print(f"agent_roles: no role {role!r}", file=sys.stderr)
            return 2
        if action == "find":
            cwd, _a, _t, _h = _opts(options)
            profile, owner = profile_here(cwd)
            t = find(roles, role, profile=profile, owner=owner, cwd=cwd, scope=scope, area=area)
            if t:
                print(t["address"])
            return 0 if t else 1
        page = action == "start" and "--from-page" in options  # its machine stays away (tab_resume.py)
        cwd, agent_argv, text, handover = _opts([o for o in options if o != "--from-page"])
        if "--cwd" not in options and os.environ.get("AGENT_DELEGATED_WORKER") == "1" and os.environ.get("HC_TERMINAL_ID"):
            import agent_door  # wherever its shell stands now, a worker writes as part of the project it was started in
            cwd = agent_door._get(os.environ["HC_TERMINAL_ID"]).get("cwd") or cwd
        if page:
            import tab_resume
            whose, owner = profile_here(cwd)
            whose = sub_parent(roles, cwd, whose, owner, scope=scope)[1] if role == SUB else whose
            row, read = tab_resume.shared_page(role, scope, area, whose)
            made = start(roles, role, cwd, " ".join([text, read]).strip(), agent_argv, handover=handover, scope=scope, area=area)
            tab_resume.moved(whose, row, made)
            print(made)
            return 0
        if not text:
            print(f"agent_roles: {action} needs a brief or message", file=sys.stderr)
            return 2
        import raw_words
        text = raw_words.along(text, CONFIG if scope == "config" else cwd)
        if action == "start":
            print(start(roles, role, cwd, text, agent_argv, handover=handover, scope=scope, area=area))
            return 0
        code, line = send(roles, role, cwd, text, agent_argv, scope=scope, area=area, typed=True)
        print(line)
        return code
    if argv[:1] == ["repoint"]:
        opts = dict(zip(argv[1::2], argv[2::2]))
        if not opts.get("--from") or not opts.get("--to"):
            print("agent_roles: repoint needs --from <old address> --to <new address>", file=sys.stderr)
            return 2
        if "--dry-run" in argv:
            for t in repoint_targets(opts["--from"], _terminals()):
                print(f"would repoint {t['address']} ({t.get('name') or t.get('agent')})")
            return 0
        results = repoint(opts["--from"], opts["--to"])
        for addr, ok in results:
            print(f"{'repointed' if ok else 'FAILED'} {addr} -> {opts['--to']}")
        print(f"{len(results)} live worker(s) of {opts['--from']} told to report to {opts['--to']}")
        return 0 if all(ok for _, ok in results) else 1
    for name, r in roles.items():
        print(f"{name}: space={r['space']} owns={'; '.join(r['owns'])} down={r['routes_down'] or '-'} "
              f"up={r['escalates_to'] or '-'} talks_to_simon={r['talks_to_simon']}")
    return 0



STATE = Path(os.environ.get("AGENT_ROLE_STATE_DIR") or ROLES_FILE.parents[1] / "state" / "agent-role")
KEEP_S = 14 * 86400
ROLE = "orchestrator"

def role_skill(path=ROLES_FILE):
    rows = json.loads(Path(path).read_text())["roles"]
    return next(r["skill"] for r in rows if r["role"] == ROLE)


def delegated(payload):
    return (os.environ.get("AGENT_DELEGATED_WORKER") == "1" or bool(payload.get("agent_id"))
            or bool(payload.get("agent_type"))
            or "/subagents/" in str(payload.get("transcript_path") or "").replace(os.sep, "/"))


def _marker(session_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id))
    return STATE / safe if safe else None


def mark(session_id):
    path = _marker(session_id)
    if not path:
        return
    STATE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in STATE.iterdir():
        try:
            if now - old.stat().st_mtime > KEEP_S:
                old.unlink()
        except OSError:
            pass
    path.write_text(ROLE + "\n")


def is_orchestrator(payload):
    if delegated(payload):
        return False
    env_role = os.environ.get("AGENT_ROLE", "")
    if env_role:
        return env_role == ROLE
    path = _marker(payload.get("session_id") or "")
    return bool(path) and path.is_file() and path.read_text().strip() == ROLE


def role_hook(payload):
    event = payload.get('hook_event_name')
    skill = role_skill()
    if event == 'UserPromptSubmit':
        prompt = str(payload.get('prompt') or '')
        if not delegated(payload) and re.search(r'(?m)^\s*/(?:sk:)?' + re.escape(skill) + r'\b', prompt):
            mark(payload.get('session_id') or '')
    elif event == 'PostToolUse' and payload.get('tool_name') == 'Skill':
        name = str((payload.get('tool_input') or {}).get('skill') or '').split(':')[-1]
        if name == skill and not delegated(payload):
            mark(payload.get('session_id') or '')


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
