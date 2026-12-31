#!/usr/bin/env python3
"""contracts/agent_roles.json is the one roles source and routes Simon's messages both ways (2026-12-03)."""
import importlib.util
import json
import os
import re
import sys
from unittest.mock import MagicMock, patch
from pathlib import Path
import atexit, os as _state_os, shutil as _state_shutil, tempfile as _state_tempfile  # noqa: E401,E402
_state = _state_tempfile.mkdtemp()  # a test never writes into the live message count or start lock
atexit.register(_state_shutil.rmtree, _state, True)
_state_os.environ.pop("HC_TERMINAL_ID", None)  # the sender is the case's, never the terminal the suite runs in
_state_os.environ.update(AGENT_DOOR_STATE=_state + "/door", AGENT_ROLES_LOCK=_state + "/lock", AGENT_ORCHESTRATOR_LOG=_state + "/events.jsonl")

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ar", ROOT / "bin" / "agent_roles.py")
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)
FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


roles = ar.load()


# No case here reaches the live fleet: these addresses can be real terminals, and a label move on them would strip
# a running orchestrator's role. The suite machine may also have no hc on its PATH.
_hc = []


def _fake_run(cmd):
    _hc.append(cmd)
    named = [{"address": "t1"}] if cmd[-1] == "role=orchestrator" else []
    return ar.subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": named}), "")


_live_run, ar._run = ar._run, _fake_run

# An orchestrator handover re-points the old one's live workers (Herdr cannot re-parent a live terminal).
_fleet = [{"address": "t1", "agent": "claude-code", "state": "live"},
          {"address": "t62", "agent": "claude-code", "parent": "t1", "state": "live", "status": "done"},
          {"address": "box/t4d", "agent": "claude-code", "parent": "t1", "state": "live", "status": "working"},
          {"address": "t3", "agent": "zsh", "parent": "t1", "state": "live"},
          {"address": "t70", "agent": "codex", "parent": "t1", "state": "finished"},
          {"address": "t6q", "agent": "codex", "parent": "t6g", "state": "live"}]
_sent = []
_res = ar.repoint("t1", "t6g", _fleet, lambda a, text: _sent.append((a, text)) or True)
check([c for c in _hc if c[1] == "label" and "lead=" not in c[3]] == [["hc", "label", "t6g", "role=orchestrator"], ["hc", "label", "t1", "role="]],
      f"a handover must move the role label from the old orchestrator to the new one: {_hc}")
check([a for a, _ in _res] == ["t62", "box/t4d"],
      f"repoint must reach every live agent child of the old orchestrator, remote ones included, no shells: {_res}")
check(all("hc send t6g" in text and "t1" in text for _, text in _sent),
      "the repoint message must name the new address to hc send to and the old one to stop using")
check(ar.repoint("t1", "t6g", _fleet, lambda a, text: a != "box/t4d") == [("t62", True), ("box/t4d", False)],
      "a failed send must be reported, not dropped")

# 31 Dec 2026: seven workers on a server stood under "Other machines", because the lead that started them was gone.
# Herdr fixes the parent at the start, so the label `lead` says who leads a terminal now; the sidebar draws its tree from it.
_labels = {"t1": {}, "t6q": {"lead": "t1"}, "t62": {"lead": "t9"}, "t6g": {}}


def _labelled_run(cmd):
    _hc.append(cmd)
    if cmd[1] == "get":
        return ar.subprocess.CompletedProcess(cmd, 0, json.dumps({"address": cmd[2], "labels": _labels.get(cmd[2], {})}), "")
    if cmd[1] == "label":
        _labels.setdefault(cmd[2], {}).update(p.split("=", 1) for p in cmd[3:])
    want = cmd[cmd.index("--label") + 1].split("=", 1) if "--label" in cmd else None
    return ar.subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": [
        t for t in [*_fleet, {"address": "t6g", "agent": "codex", "parent": "t1", "state": "live"}]
        if not want or _labels.get(t["address"], {}).get(want[0]) == want[1]]}), "")


if hasattr(ar, "follow"):
    ar._run = _labelled_run
    _sent.clear()
    ar.repoint("t1", "t6g", None, lambda a, text: _sent.append(a) or True)
    check({a for a, tags in _labels.items() if tags.get("lead") == "t6g"} == {"box/t4d", "t3", "t6q"},
          f"every live terminal the old lead led is labelled, a build and a taken-over one too: {_labels}")
    check(_labels["t62"]["lead"] == "t9", "one that another lead took over in the meantime stays with it")
    check("lead" not in _labels["t6g"], "the new lead is not put under itself")
    check(_sent == ["box/t4d", "t6q"], f"the agents among them are told, whoever started them: {_sent}")
    ar._run = _fake_run
else:
    check(False, "a change of lead writes no label, so the sidebar cannot show it")
ar._run = _live_run
check(roles["orchestrator"]["skill"] == "orchestrator-status", "orchestrator role uses the renamed skill")
check(set(roles) == {"orchestrator", "sub-orchestrator", "reviewer", "worker"}, f"roles: {sorted(roles)}")
check(ar.ROLE_NAMES == ["orchestrator", "sub-orchestrator", "reviewer"], f"only a role with a space is started as an agent: {ar.ROLE_NAMES}")
check(ar.route(roles, "reviewer", "update the config so every agent keeps its role") == "up orchestrator",
      "a config ask typed in the Reviewer must go up to the Orchestrator")
check(ar.route(roles, "reviewer", "load balancing on the server") == "up orchestrator", "load balancing goes up")
check(ar.route(roles, "orchestrator", "start the review belt on these PRs") == "down reviewer",
      "a review-belt ask typed in the Orchestrator must go down to the Reviewer")
check(ar.route(roles, "orchestrator", "update the config") == "handle", "the Orchestrator handles config")
for ask in ("should i test something?", "what should I test now", "is anything ready for review", "put me through to the reviewer",
            "I want to see #1922 in test Chrome before I greenlight it", "show me #1931 before I merge it"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a test or review question typed in the Orchestrator must go down to the Reviewer: {ask!r}")
for ask in ("bring up the test when ready for me to walk", "I want to walk #1938 myself",
            "/sk:test-copilot the experience walk on 1931", "send me the preview for 1938",
            "let me test it myself on my phone"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a walk or preview ask on a PR typed in the Orchestrator must go to the Reviewer, not a setup agent: {ask!r}")
# 2026-12-10: "i wqant to test it quickly to verify the happy path" matched no routes_down phrase, so the
# Orchestrator spawned its own setup agent. A first-person test, verify, walk or try ask goes down by intent.
for ask in ("i wqant to test it quickly to verify the happy path", "I want to test #2038", "test it quickly",
            "verify it myself", "check the happy path myself", "walk me through it", "let me check #2038",
            "can i tset it on my phone", "I'd like to verify the happy path", "lemme poke at it quickly"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a first-person test ask typed in the Orchestrator must go to the Reviewer: {ask!r}")
# 2026-12-22: a config message naming a walk was sent to the Reviewer.
for ask in ("fix the config so the walk window closes itself", "make the dotagents preview rule stick"):
    check(ar.route(roles, "orchestrator", ask) == "handle", f"a config ask stays with the Orchestrator: {ask!r}")
check(ar.route(roles, "orchestrator", "let me test the config screen on #2038") == "down reviewer",
      "a walk ask on a named PR goes to the Reviewer whatever it is about")
for ask in ("do you need me to test?", "run the tests on main", "i want the tests to pass on main",
            "I'll check the CI logs", "do you want me to verify it"):
    check(ar.route(roles, "orchestrator", ask) == "handle",
          f"an agent-directed test ask or a question to Simon stays with the Orchestrator: {ask!r}")
for brief in ("Set up the local stack for PR #2038 so Simon can test the happy path",
              "Boot the simulator and prepare the walk for #2038", "Pace Simon through #2038 one step at a time"):
    check(ar.walk_setup(brief), f"a brief that sets up a walk for Simon must be caught: {brief!r}")
for brief in ("Fix the flaky deno test on #2038 and push", "The Reviewer asked: set up the walk so Simon can test"):
    check(not ar.walk_setup(brief), f"a build brief or a Reviewer-asked setup must pass: {brief!r}")
check("spawns nothing for that walk" in json.loads((ROOT / "contracts" / "agent_roles.json").read_text())
      ["forwarding"]["down"], "the down-forwarding text must keep walk setup with the Reviewer")
check(ar.route(roles, "orchestrator", "the test suite is flaky on main") == "handle",
      "a config or CI test topic stays with the Orchestrator")
check(ar.route(roles, "reviewer", "next item on the review belt, here are my criticisms") == "handle",
      "the Reviewer handles its belt")
check(roles["worker"]["talks_to_simon"] is False and roles["worker"]["escalates_to"] == "parent",
      "a worker never addresses Simon and reports to its parent")
ref = (ROOT / "references" / "parallelization.md").read_text()
for name, r in roles.items():
    if r["space"]:
        check(re.search(rf"\| {r['space']} \| `{r['space']}` \| `/sk:{r['skill']}` \|", ref) is not None,
              f"parallelization.md Agent roles table does not match agent_roles.json for {name}")
        skill = (ROOT / "skills" / "sk" / "skills" / r["skill"] / "SKILL.md").read_text()
        check("contracts/agent_roles.json" in skill, f"{r['skill']} does not read contracts/agent_roles.json")
# 24 Dec 2026: the texts said two things about the same case.
_learn = (ROOT / "skills/sk/skills/agent-config-self-optimize-analysis-after-run/SKILL.md").read_text()
_by_repo = " ".join(ref[ref.index("**DO route work by the repo it changes"):].split("\n- **")[0].split())
check("send sub-orchestrator --scope config" in _by_repo, "config work typed in a client's space goes to the config Sub-orchestrator")
check("Role lookup uses labels only." not in ref, "only a Sub-orchestrator is found by labels alone")
check("DO run it twice, at most" not in ref and "TEST: a plan has at most 2 runs;" not in ref,
      "the limit of two plan checks holds for the runs by hand; the runs by itself come on top")
check("The active session owns the change" not in _learn, "the config Sub-orchestrator owns a config change")
_filing = ref[ref.index("### The check on open asks"):ref.index("### The plan check")]
check("for each side `FILES` in `bin/ask_audit.py` names" in _filing, "filing rows is asked for only for the sides that are switched on")
_tier = ref[ref.index("## There is no middle tier"):ref.index("## Never trust a sub-agent")]
_last = " ".join(_tier.strip().split("\n\n")[-1].split())
check("23 Dec 2026" in _last and "[Sub-orchestrator](#sub-orchestrator)" in _last,
      "the section that rejects a middle tier ends with its one dated exception")
# find: the live role agent, never its space's leftover shell, a remote row or a child in another space.
fleet = [
    {"address": "t34", "agent": "zsh", "state": "live", "where": "Reviewer / 1"},
    {"address": "t5n", "agent": "claude-code", "state": "live", "parent": "t1", "where": "Orchestrator / 1"},
    {"address": "box/t9", "agent": "claude-code", "state": "live", "where": "Reviewer / 1"},
    {"address": "t60", "agent": "claude-code", "state": "live", "where": "Reviewer / 2", "labels": {"role": "reviewer"}},
]
check((ar.find(roles, "reviewer", fleet) or {}).get("address") == "t60", "find picks the labelled live Reviewer agent")
check(ar.find(roles, "reviewer", fleet[:3]) is None, "a shell, a child elsewhere and a remote row are no Reviewer")
check((ar.find(roles, "reviewer", [{"address": "t61", "agent": "codex", "state": "live", "where": "Reviewer / 1"}])
       or {}).get("address") == "t61", "a parentless agent in the Reviewer space is the Reviewer")
# Profiles: each company or client gets its own role spaces and role agents; the owner keeps the plain names.
IDENT = {"profiles": {"personal": {"label": "Personal", "owner": True},
                      "acme": {"label": "Acme", "class": "work", "match": ["AcmeOrg/"]}}}
check(ar.space_for(roles, "orchestrator", "personal", IDENT) == "Personal", "the owner's Orchestrator is a tab in his profile's space")
check(ar.space_for(roles, "reviewer", "acme", IDENT) == "Acme", "a client's Reviewer is a tab in that profile's space")
check(ar.tab_for(roles, "reviewer") == "Reviewer", "a role agent's tab is named for its role, with no profile prefix")
check(ar.space_for(roles, "worker", "acme", IDENT) is None, "a worker has no space in any profile")
pfleet = [
    {"address": "t70", "agent": "claude-code", "state": "live", "where": "Reviewer / 1", "labels": {"role": "reviewer"}},
    {"address": "t71", "agent": "claude-code", "state": "live", "where": "Acme Reviewer / 1",
     "labels": {"role": "reviewer", "profile": "acme"}},
    {"address": "t72", "agent": "claude-code", "state": "live", "where": "Reviewer / 2",
     "labels": {"role": "reviewer", "profile": "personal"}},
]
check((ar.find(roles, "reviewer", pfleet, "acme", False, IDENT) or {}).get("address") == "t71",
      "a client's find picks its own labelled Reviewer")
check((ar.find(roles, "reviewer", pfleet[1:], "personal", True, IDENT) or {}).get("address") == "t72",
      "the owner's find skips a client's Reviewer")
check((ar.find(roles, "reviewer", pfleet[:1], "personal", True, IDENT) or {}).get("address") == "t70",
      "the owner's find takes a Reviewer labelled before profiles existed")
check(ar.find(roles, "reviewer", pfleet[:1] + pfleet[2:], "acme", False, IDENT) is None,
      "a client's find never takes the owner's Reviewer, labelled or legacy")
check((ar.find(roles, "reviewer", [{"address": "t73", "agent": "codex", "state": "live", "where": "Acme / Reviewer"}],
               "acme", False, IDENT) or {}).get("address") == "t73",
      "a parentless agent in the client space's Reviewer tab is its Reviewer")
check(ar.find(roles, "orchestrator", [{"address": "t74", "agent": "codex", "state": "live", "name": "orchestrator",
                                        "where": "x / 1"}], "acme", False, IDENT) is None,
      "an agent named orchestrator outside the client's space is not the client's Orchestrator")
# One role agent per profile: start refuses a second unless the role is moving; a handover moves the labels.
import tempfile as _tf
with _tf.TemporaryDirectory() as plain:  # no git origin: the owner's profile
    try:
        ar.start(roles, "reviewer", plain, "brief", ident=IDENT, terminals=pfleet)
        check(False, "start opened a second Reviewer for a profile that has a live one")
    except SystemExit as e:
        check("is live at t7" in str(e) and "--handover" in str(e), f"start's refusal names the live Reviewer and --handover: {e}")
from unittest.mock import patch
import worker_launch as _launch
# Each profile's role agent runs on that profile's own login. 24 Dec 2026: a restarted personal role named no login
# folder, so it would have opened on the work one, which is the default.
_KEYS = [a for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                     "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY") for a in ("-u", v)]


def _logins(folder):
    own = {"claude": folder + "/claude-own", "codex": folder + "/codex-own"}
    os.makedirs(own["claude"])
    return {"profiles": {"personal": {"label": "Personal", "class": "personal", "owner": True,
                                      "emails": ["me@home.test"], "logins": own},
                         "acme": {"label": "Acme", "class": "work", "match": ["AcmeOrg/"],
                                  "emails": ["me@acme.test"]}}}


def test_a_role_starts_only_on_its_profiles_own_login():
    _td = _tf.mkdtemp()
    atexit.register(_state_shutil.rmtree, _td, True)
    _LOGINS = _logins(_td)
    _own = _LOGINS["profiles"]["personal"]["logins"]
    for _name, _class, _env in (("personal", "personal", {
            "claude-launch.py": _KEYS + ["CLAUDE_CONFIG_DIR=" + _own["claude"]],
            "codex-launch.py": ["CODEX_HOME=" + _own["codex"]]}),
            ("acme", "work", {"claude-launch.py": _KEYS + ["-u", "CLAUDE_CONFIG_DIR"],
                              "codex-launch.py": ["-u", "CODEX_HOME"]})):
        for _program, _provider in (("claude-launch.py", "anthropic"), ("codex-launch.py", "openai")):
            with patch.object(_launch, "login_problem", return_value="") as _asked:
                _got = ar.own_login(_name, ["/x/bin/" + _program, "--flag"], _LOGINS)
            check(_got == ["env", *_env[_program], "/x/bin/" + _program, "--flag"],
                  f"{_name} starts {_program} on its own login and no other: {_got}")
            _call = _asked.call_args[0]
            check(_call[:3] == (_provider, _class, None) and _call[5] == _name,
                  f"{_name}'s own {_provider} login is checked: {_call[:3]}")
    check(ar.own_login("personal", ["fixture-agent"], _LOGINS) == ["fixture-agent"], "another program takes no login")
    # The login is read in the environment the start will have: none of the caller's login folder or keys.
    _seen = []

    def _read(provider, boundary, on, ident, run, profile):
        run(["true"], capture_output=True)
        return ""

    with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere", "ANTHROPIC_API_KEY": "fixture"}), \
            patch.object(_launch, "login_problem", side_effect=_read), \
            patch.object(ar.subprocess, "run", side_effect=lambda cmd, **kw: _seen.append(kw.get("env"))):
        ar.own_login("acme", ["claude"], _LOGINS)
    check(len(_seen) == 1 and _seen[0] is not None and "PATH" in _seen[0]
          and not {"CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY"} & set(_seen[0]),
          "the check drops the inherited login folder and key")
    with patch.object(ar.boundaries, "profiles", return_value=ar.boundaries.profiles(_LOGINS)), \
            patch.object(_launch, "login_problem", return_value="signed out"), \
            patch.object(ar, "_terminals", return_value=[]), patch.object(ar, "_spaces", return_value=[]), \
            patch.object(ar, "_herdr") as _opened, patch.object(ar, "_run") as _ran, \
            patch.object(ar, "profile_here", return_value=("personal", True)), \
            patch("machine_allocator.quiet_active", return_value=False), patch.object(ar, "sub_parent", return_value=("t1", "personal")):
        for _role, _more in (("orchestrator", {}), ("sub-orchestrator", {"area": "billing"})):
            try:
                ar.start(roles, _role, "/tmp", "brief", argv=["/x/bin/claude-launch.py"], ident=_LOGINS, terminals=[], **_more)
                check(False, f"a {_role} without its profile's login was started")
            except SystemExit as e:
                check("signed out" in str(e) and "personal" in str(e) and not _opened.called and not _ran.called,
                      f"without its login nobody is started, and the refusal says why: {e}")
    # A restart puts the tab on that login, in the personal agents' own space, though the Reviewer's home is the repo.
    _made, _live = [], []
    with patch.object(_launch, "login_problem", return_value=""), patch.object(ar, "_spaces", return_value=[]), \
            patch.object(ar, "_terminals", side_effect=lambda *a: list(_live)), patch.object(ar, "_run") as _ran, \
            patch.object(ar, "_herdr", side_effect=lambda c, a: _made.append((c, a)) or _live.append(
                {"address": "t8", "state": "live"})), \
            patch.object(ar, "profile_here", return_value=("personal", True)), \
            patch("machine_allocator.quiet_active", return_value=False):
        ar.start(roles, "reviewer", _td, "brief", ident=_LOGINS, terminals=[])
    check(len(_made) == 1 and _made[0][1]["name"] == "Personal" and _made[0][1]["tab"] == "Reviewer"
          and "CLAUDE_CONFIG_DIR=" + _own["claude"] in _made[0][1]["argv"],
          f"the personal Reviewer comes back in the personal space on the personal login: {_made}")
    check(["hc", "keep", "t8"] in [c.args[0] for c in _ran.call_args_list], "it keeps its address over a restart from its first second on")
    check(ar.space_for(roles, "reviewer", "personal", _LOGINS, cwd=_td) == "Personal",
          "the personal agents stand in their own area")
    check(ar.space_for(roles, "reviewer", "acme", _LOGINS, cwd=_td) == ar.repo_name(_td),
          "a work Reviewer still sits with the work it reviews")


def test_a_login_count_that_cannot_be_written_never_stops_a_start():
    import orchestrator_log
    with _tf.TemporaryDirectory() as folder, patch.object(_launch, "login_problem", return_value=""), \
            patch.object(orchestrator_log, "_append", side_effect=OSError("disk full")) as written:
        _got = ar.own_login("acme", ["claude"], _logins(folder))
    check(written.called and _got[-1] == "claude", f"the start goes on when its count cannot be written: {_got}")


test_a_role_starts_only_on_its_profiles_own_login()
test_a_login_count_that_cannot_be_written_never_stops_a_start()
calls = []
moved = ar.move_labels("t1", "t9", label=lambda a, *pairs: calls.append((a, pairs)),
                       labelled={"t1": {"role": "orchestrator", "profile": "acme"}})
check(calls == [("t9", ("role=orchestrator", "profile=acme")), ("t1", ("role=", "profile="))],
      f"a handover gives the new terminal the old one's labels and clears the old: {calls}")
calls.clear()
ar.move_labels("t5", "t9", label=lambda a, *pairs: calls.append((a, pairs)), labelled={})
check(calls == [], "a handover from an unlabelled terminal changes no labels")
# One Orchestrator per profile, whatever repo it was started from (Simon, 2026-12-14).
one = [{"address": "t80", "state": "live", "agent": "claude", "labels": {"role": "orchestrator", "profile": "personal"},
        "where": "Personal / Orchestrator"}]
renamed = [dict(one[0], where="My main brain / 1")]
check((ar.find(roles, "orchestrator", renamed, "personal", True, IDENT) or {}).get("address") == "t80",
      "renaming the orchestrator's space never hides it")
check(ar.space_for(roles, "orchestrator", "acme", IDENT, cwd="/tmp/star-atlas") == "Acme",
      "an Orchestrator started from any repo lives in its profile's space, never a repo's")
try:
    ar.start(roles, "orchestrator", "/tmp", "brief", ident=IDENT, terminals=one)
    check(False, "a second Orchestrator in a live profile is refused without --handover")
except SystemExit as e:
    check("--handover" in str(e), f"the refusal names the handover: {e}")
check("--project" not in Path(ar.__file__).read_text(), "no per-project Orchestrator option is left")

tabbed = [{"address": "t90", "state": "live", "agent": "claude", "where": "Acme / Orchestrator"},
          {"address": "t91", "state": "live", "agent": "claude", "where": "Orchestrator / 1"}]
check((ar.find(roles, "orchestrator", tabbed, "acme", False, IDENT) or {}).get("address") == "t90",
      "an unlabelled agent in the profile space's Orchestrator tab is that profile's Orchestrator")
check((ar.find(roles, "orchestrator", tabbed[1:], "personal", True, IDENT) or {}).get("address") == "t91",
      "the owner's old Orchestrator space still counts until its agent ends")
check(ar.find(roles, "orchestrator", tabbed[1:], "acme", False, IDENT) is None,
      "a client never takes the owner's old Orchestrator space")
both = [{"address": "t92", "state": "live", "agent": "claude", "where": "Personal / Orchestrator"}, dict(one[0])]
check((ar.find(roles, "orchestrator", both, "personal", True, IDENT) or {}).get("address") == "t80",
      "the labelled Orchestrator comes before an unlabelled one in its tab")
check(ar.find(roles, "sub-orchestrator", [{"address": "t93", "state": "live", "agent": "claude", "parent": "t1",
                                           "name": "sub-orchestrator", "where": "Personal / Orchestrator"}], "personal", True, IDENT) is None,
      "a Sub-orchestrator is found by its labels only")

from unittest.mock import patch as _patch
import worker_liveness as _live
_tab = {"address": "t90", "state": "live", "agent": "claude-code", "where": "Personal / Orchestrator"}
with _patch.object(ar, "_terminals", side_effect=lambda *tags: [] if tags else [dict(_tab)]), \
        _patch.object(ar, "profile_here", return_value=("personal", True)), \
        _patch.object(ar.boundaries, "profiles", return_value=IDENT["profiles"]), \
        _patch.object(ar, "start", return_value="second") as _started, \
        _patch.object(_live, "dispatch", return_value={"delivered": True}):
    _got = ar.send(roles, "orchestrator", "/repo", "a report")
    check(_got == (0, "t90") and not _started.called,
          f"send reaches the unlabelled Orchestrator in its own tab and starts no second one: {_got}")

# Homes: the Orchestrator lives in its profile's space (Simon's own opens at his home folder: this computer drives
# Herdr and every machine); the Reviewer lives in the space of the repo it reviews.
import tempfile as _tf
from pathlib import Path as _P
with _tf.TemporaryDirectory() as _td:
    repo = _P(_td) / "shop-app"; repo.mkdir()
    check(ar.space_for(roles, "reviewer", "acme", IDENT, cwd=str(repo)) == "shop-app",
          "the Reviewer's tab lives in the space of the repo it reviews")
    check(ar.space_for(roles, "orchestrator", "acme", IDENT, cwd=str(repo)) == "Acme",
          "the Orchestrator's tab lives in its profile's space")
    check(ar.home_folder(roles, "orchestrator", str(repo), "personal", IDENT) == str(_P.home()),
          "Simon's own Orchestrator space opens at his home folder")
    check(ar.home_folder(roles, "orchestrator", str(repo), "acme", IDENT) == str(repo.resolve()),
          "a client's Orchestrator space opens at the repo it was started from")
    check(ar.home_folder(roles, "reviewer", str(repo), "personal", IDENT) == str(repo.resolve()),
          "the Reviewer's space opens at the repo")
    rev = [{"address": "t95", "state": "live", "agent": "claude", "where": "shop-app / Reviewer"}]
    check((ar.find(roles, "reviewer", rev, "acme", False, IDENT, cwd=str(repo)) or {}).get("address") == "t95",
          "an unlabelled agent in the repo space's Reviewer tab is found from that repo")

from types import SimpleNamespace
from unittest.mock import patch
with patch.object(ar,'profile_here',return_value=('work',True)), patch.object(ar,'find',return_value={
        'address':'box/t7','status':'blocked','where':'shop / Reviewer'}), patch.object(ar,'_run') as ran:
    code, notice = ar.send(roles,'reviewer','/repo','review')
    check(code==3 and '"shop / Reviewer"' in notice and 'hc attach' not in notice,
          'a blocked role is named by its tab and its permission choice is left to Simon')
    check(not ran.called, 'a blocked role leaves the view unchanged: no command is run')
    with _tf.TemporaryDirectory() as kept_dir, patch.dict(os.environ, WORKER_LIVENESS_STATE=kept_dir, HC_TERMINAL_ID='t9'), \
            patch('machine_allocator.run_hc', return_value=SimpleNamespace(returncode=0, stdout='')) as hc_run, patch('worker_liveness.hand_over_now') as handed:
        import worker_liveness
        ar.send(roles,'reviewer','/repo','a list a program sends again')
        check(not worker_liveness.lost_dir().exists(), "a program's own message is not kept twice")
        code, notice = ar.send(roles,'reviewer','/repo','the brief contradicts the plan',typed=True)
        kept = json.loads((worker_liveness.lost_dir() / 't9.json').read_text())
        check(hc_run.call_args.args[0][:4]==['hc','label','t9','report.lost=1'] and handed.call_count==1,
              f'a kept text is not marked for the home machine or not handed over: {hc_run.call_args} {handed.call_count}')
        check(code==3 and 'goes out by itself' in notice and [(k['to'],k['text']) for k in kept]==[('box/t7','the brief contradicts the plan')],
              f'an agent that writes into an open dialog loses its text: {notice} {kept}')

# 22 Dec 2026: every hand-off ended in space.select, so Simon's view jumped while he typed. The whole hand-off runs
# against stand-ins for Herdr that keep the selected space and tab, live role and new role alike.
_view = {'space': 'sp-his', 'tab': 'tab-his'}
def _herdr_run(cmd, **kw):
    out = ''
    if cmd[:2] == ['herdr-app', 'ls']:
        out = json.dumps({'spaces': [{'id': 'sp-role', 'name': 'shop', 'machine': None, 'tabs': []}]})
    elif cmd[:2] == ['herdr-app', 'do']:
        opts = json.loads(cmd[3])
        if cmd[2] in ('space.new', 'tab.new') and opts.get('focus') is not False or 'select' in cmd[2] or 'focus' in cmd[2]:
            _view['space'] = opts.get('id') or opts.get('space') or 'new'
        _live.append({'address': 't8', 'state': 'live', 'agent': 'claude'})
    return subprocess.CompletedProcess(cmd, 0, out, '')
import subprocess
import worker_liveness as _wl
for _name, _found in (('live', {'address': 't7', 'status': 'idle', 'where': 'shop / Reviewer'}), ('not yet started', None)):
    _live = []
    with patch.object(ar, 'profile_here', return_value=('work', True)), patch.object(ar, 'find', return_value=_found), \
            patch.object(ar, '_run', side_effect=_herdr_run), patch.object(ar, '_terminals', side_effect=lambda *a: list(_live)), \
            patch.object(ar, 'space_for', return_value='shop'), patch.object(ar, 'home_folder', return_value='/repo'), \
            patch.object(ar, 'own_login', side_effect=lambda profile, argv, ident=None: argv), \
            patch.object(_wl, 'dispatch', return_value={'delivered': True}):
        code, address = ar.send(roles, 'reviewer', '/repo', 'review #1')
    check((code, address) == (0, 't7' if _found else 't8') and _view == {'space': 'sp-his', 'tab': 'tab-his'},
          f'a hand-off to a role that is {_name} arrives and leaves the selected space and tab unchanged')

# 21 Dec 2026: a Reviewer forward mixed its own guess of the subject into Simon's relayed words. forward sends his
# words verbatim (verified typed in the relayer's transcript) with the guess on its own marked line, and refuses
# words he did not type there.
import io, contextlib, os as _os
_spec = importlib.util.spec_from_file_location("abt", Path(__file__).resolve().parent / "ask_binding.test.py")
abt = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(abt)
with _tf.TemporaryDirectory() as _td:
    _os.environ["ASK_BINDING_STATE"] = str(_P(_td) / "c.json")
    rt = abt.write(_P(_td) / "reviewer.jsonl", [(0, "user", abt.RELAY_QUOTE)])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = ar.main(["forward", "orchestrator", "--quote", abt.RELAY_QUOTE, "--guess", abt.WRONG_GUESS,
                        "--transcript", rt, "--dry-run"])
    lines = out.getvalue().splitlines()
    check(code == 0 and lines[1] == "> " + abt.RELAY_QUOTE
          and "Relayer's guess (unverified): " + abt.WRONG_GUESS in lines,
          "forward relays Simon's words verbatim with the guess on its own marked line")
    with contextlib.redirect_stderr(io.StringIO()):
        code = ar.main(["forward", "orchestrator", "--quote", "reply to dana with the Pro+ facts",
                        "--transcript", rt, "--dry-run"])
    check(code == 1, "forward refuses words Simon did not type in the relayer's session")
    _os.environ.pop("ASK_BINDING_STATE", None)

def test_sub_orchestrator_native_parent_and_single_layer():
    if 'sub-orchestrator' not in roles:
        check(False,'the Sub-orchestrator role is missing');return
    sub=roles['sub-orchestrator']
    check((sub['parent'],sub['escalates_to'],sub['talks_to_simon'],sub['scopes']) ==
          ('orchestrator','parent',False,['project','config']),'one child role has both possible scopes and no human authority')
    check((sub['min_workers'],sub['max_workers'],sub['shared_hours'],sub['max_layers']) == (3,5,24,1),
          'one area uses three to five workers for work shared over a day and has only one layer')
    page=(ROOT/'skills/sk/skills'/sub['skill']/'SKILL.md').read_text()
    check('contracts/agent_roles.json' in page and 'Never create another Sub-orchestrator' in page,
          'one canonical Sub-orchestrator page covers the catalog and no second layer')
    top=dict(address='t-top',state='live',agent='codex',labels=dict(role='orchestrator',profile='personal'))
    live=[top];made=[]
    def seen(*tags):
        return [dict(t,labels=dict(t['labels'])) for t in live if not tags or t['labels'].get(tags[0].split('=')[0]) == tags[0].split('=')[1]]
    def native(cmd):
        if cmd[:2] == ['hc','get']:
            row=next((t for t in live if t['address']==cmd[2]),{})
            return subprocess.CompletedProcess(cmd,0,json.dumps(row),'')
        if cmd[:2] == ['hc','label']:
            next(t for t in live if t['address']==cmd[2])['labels'].update(p.split('=',1) for p in cmd[3:])
        if cmd[:2] == ['hc','ls']:
            tags=[cmd[i+1].split('=',1) for i,x in enumerate(cmd) if x=='--label']
            return subprocess.CompletedProcess(cmd,0,json.dumps({'terminals':[t for t in live if all(t['labels'].get(k)==v for k,v in tags)]}),'')
        if cmd[:2] == ['hc','run']:
            _time.sleep(.03)
            tags=dict(cmd[i+1].split('=',1) for i,x in enumerate(cmd) if x=='--label')
            row=dict(address='t-child',state='live',agent='codex',parent=cmd[cmd.index('--parent')+1],labels=tags,name=cmd[cmd.index('--name')+1])
            made.append(cmd);live.append(row)
            return subprocess.CompletedProcess(cmd,0,json.dumps(row),'')
        return subprocess.CompletedProcess(cmd,0,'','')
    import config_home,threading,time as _time
    with _tf.TemporaryDirectory() as td,patch.dict(_os.environ,{'HC_TERMINAL_ID':'t-top','AGENT_ROLES_LOCK':td+'/lock'}), \
         patch.object(ar,'profile_here',return_value=('personal',True)),patch.object(ar.boundaries,'profiles',return_value=IDENT['profiles']), \
         patch.object(ar,'_terminals',side_effect=seen),patch.object(ar,'_run',side_effect=native), \
         patch.object(config_home,'is_home',return_value=(True,'fixture')),patch('machine_allocator.quiet_active',return_value=False), \
         patch.object(_wl,'dispatch',return_value={'delivered':True}),patch('agent_door.check',return_value=''):
        address=ar.start(roles,'sub-orchestrator','/repo','area fixture',argv=['fixture-agent'],scope='project',area='billing')
        check(address=='t-child' and made[0][made[0].index('--parent')+1]=='t-top','project Sub-orchestrator is a native child of its Top')
        check('--outlive-parent' in made[0] and '--no-parent' not in made[0],'the real birth parent is retained without ending the child on handover')
        child=live[-1]
        check(ar.find(roles,'sub-orchestrator',[dict(child,name='wrong',where='wrong')],profile='personal',area='billing')['address']=='t-child',
              'role lookup is independent of names and tabs')
        check(ar.find(roles,'sub-orchestrator',[dict(child,labels={})],profile='personal',area='billing') is None,
              'a named but unlabelled terminal is no Sub-orchestrator')
        check(ar.find(roles,'sub-orchestrator',[dict(child,parent=None)],profile='personal',area='billing') is None,
              'labels do not invent a native parent')
        for source in ('worker','sub-orchestrator'):
            live[:]=[top,dict(address='t-leaf',state='live',parent='t-top',labels=dict(role=source,scope='project',profile='personal'))]
            with patch.dict(_os.environ,{'HC_TERMINAL_ID':'t-leaf'}):
                try:
                    ar.start(roles,'sub-orchestrator','/repo','nested',argv=['fixture-agent'],area='other')
                    check(False,source+' started a Sub-orchestrator')
                except SystemExit as e:check('only the native Orchestrator' in str(e),'native leaf creation is refused by role, not text')
        live[:]=[top];made.clear();got=[]
        both=[threading.Thread(target=lambda:got.append(ar.send(roles,'sub-orchestrator','/repo','config fixture',argv=['fixture-agent'],scope='config'))) for _ in range(2)]
        [t.start() for t in both];[t.join(3) for t in both]
        check(len(made)==1 and got==[(0,'t-child')]*2,'two concurrent config messages start exactly one native child')
        check(live[-1]['labels']==dict(role='sub-orchestrator',scope='config',area='config',profile='personal'),
              'the config child carries one scope and an area, not a made-up parent label')
        check(made[0][made[0].index('--name')+1]=='sub-orchestrator-config','the native lowercase config name is used')
        check(made[0][made[0].index('--cwd')+1]==str(ar.CONFIG),'config work stays in its own root')
        tags=dict(role='sub-orchestrator',scope='project',profile='personal',area='billing')
        gone,other=dict(address='t-gone',state='finished',labels=dict(tags)),dict(address='t-else',state='finished',labels=dict(tags,area='shop'))
        left=[dict(address=a,state='live',agent='codex',parent=p,labels={}) for a,p in (('box/t1','t-gone'),('box/t2','t-else'))]
        live[:]=[top,gone,other,*left];made.clear()
        ar.start(roles,'sub-orchestrator','/repo','area fixture',argv=['fixture-agent'],area='billing')
        check([t['labels'].get('lead') for t in left]==['t-child',None],'a new lead takes over the workers its gone predecessor left, and no other area\'s')
        with patch.object(ar,'repoint',side_effect=OSError('fixture')),contextlib.redirect_stderr(io.StringIO()) as said:
            gone['labels'],left[0]['labels']=dict(tags),{};live[:]=[top,gone,left[0]]
            started=ar.start(roles,'sub-orchestrator','/repo','x',argv=['fixture-agent'],area='billing')
        check(started=='t-child' and 'repoint' in said.getvalue(),
                  'a take-over that fails names its command and never undoes the start')
        check('--keep' in made[0],'a lead comes back in its place after a restart of the machine')
        live[:]=[dict(top,labels=dict(role='orchestrator',scope='project',profile='work'))];made.clear()
        try:ar.start(roles,'sub-orchestrator','/repo','config fixture',argv=['fixture-agent'],scope='config')
        except SystemExit:pass
        check(made and live[-1]['labels']['profile']=='work','the Top of another profile starts the config service, on its own login')
        try:
            ar.start(roles,'sub-orchestrator','/repo','fixture',argv=['fixture-agent'],area='other')
            check(False,'a Top started a project area of another profile')
        except SystemExit as e:check('only the native Orchestrator' in str(e),'a project area stays with the Top of its profile')
        with patch.object(config_home,'is_home',return_value=(False,'fixture')):
            live[:]=[top]
            try:
                ar.start(roles,'sub-orchestrator','/repo','fixture',argv=['fixture-agent'],scope='config')
                check(False,'a server started the config service')
            except SystemExit as e:check('home machine only' in str(e),'a server starts none')
    with contextlib.redirect_stderr(io.StringIO()):
        check(ar.main(['find','config-orchestrator'])==2,'the removed alias is not accepted as a role')


def test_sub_role_row_migration_keeps_evidence_and_deadline():
    if not getattr(ar,'migrate_config_rows',None):check(False,'explicit owner migration is missing');return
    import obligations
    with _tf.TemporaryDirectory() as td:
        root=_P(td)
        obligations.store_add(root,dict(t='open',id='fixture',ts=10,owner='config-orchestrator',item='made-up ask',
                                        evidence='https://example.invalid/proof',next_check_at=12345))
        check(ar.migrate_config_rows(root,at=20)==1 and ar.migrate_config_rows(root,at=21)==0,'owner migration is idempotent')
        row=obligations.store_state(root)[0]['fixture']
        check((row['owner'],row['scope'],row['evidence'],row['next_check_at'],row['state']) ==
              ('sub-orchestrator','config','https://example.invalid/proof',12345,'open'),'migration preserves state, proof and deadline')


def test_handover_child_lookup_survives_label_move_and_end_without_second_start():
    child=dict(address='cfg',state='live',agent='codex',parent='old',labels=dict(role='sub-orchestrator',scope='config',area='config',profile='personal'))
    old=dict(address='old',state='live',agent='codex',labels={})
    successor=dict(address='successor',state='live',agent='codex',labels=dict(role='orchestrator',profile='personal'))
    live=[child,old,successor]
    def seen(*tags):return [dict(t,labels=dict(t['labels'])) for t in live if not tags or t['labels'].get(tags[0].split('=')[0])==tags[0].split('=')[1]]
    def native(cmd):return subprocess.CompletedProcess(cmd,0,json.dumps(next((t for t in live if t['address']==cmd[2]),{})),'')
    with patch.object(ar,'_terminals',side_effect=seen),patch.object(ar,'_run',side_effect=native), \
         patch.object(ar,'profile_here',return_value=('personal',True)),patch.object(ar.boundaries,'profiles',return_value=IDENT['profiles']), \
         patch.object(ar,'start',return_value='unwanted-second') as started,patch.object(_wl,'dispatch',return_value=dict(delivered=True)),patch('agent_door.check',return_value=''):
        for state in ('live','finished'):
            old['state']=state
            got=ar.find(roles,'sub-orchestrator',[child],profile='personal',scope='config')
            check((got or {}).get('address')=='cfg','old parent '+state+' without Top label must not hide a born child')
        got=ar.send(roles,'sub-orchestrator','/fixture','next message',argv=['fixture-agent'],scope='config')
        check(got==(0,'cfg') and not started.called,'handover must not start a second config service')
        check(ar.find(roles,'sub-orchestrator',[dict(child,parent=None)],profile='personal',scope='config') is None,
              'a labelled terminal that never had a native parent stays rejected')


def test_sub_handover_keeps_one_child_and_reports_to_current_profile_top():
    if not getattr(ar,'report_to_origin',None):check(False,'role-routed config reporting is missing');return
    import obligations,config_home,threading
    top=dict(address='top-old',state='live',agent='codex',labels=dict(role='orchestrator',profile='personal'))
    successor=dict(address='top-new',state='live',agent='codex',labels={})
    work=dict(address='work-top',state='live',agent='codex',labels=dict(role='orchestrator',profile='acme'))
    child=dict(address='cfg',state='live',agent='codex',parent='top-old',labels=dict(role='sub-orchestrator',scope='config',area='config',profile='personal'))
    live=[top,successor,work,child];sent=[];made=[]
    def seen(*tags):return [dict(t,labels=dict(t['labels'])) for t in live if not tags or t['labels'].get(tags[0].split('=')[0])==tags[0].split('=')[1]]
    def native(cmd):
        if cmd[:2]==['hc','get']:return subprocess.CompletedProcess(cmd,0,json.dumps(next((t for t in live if t['address']==cmd[2]),{})),'')
        if cmd[:2]==['hc','run']:
            tags=dict(cmd[i+1].split('=',1) for i,x in enumerate(cmd) if x=='--label')
            row=dict(address='cfg-again',state='live',agent='codex',parent=cmd[cmd.index('--parent')+1],labels=tags)
            made.append(cmd);live.append(row)
            return subprocess.CompletedProcess(cmd,0,json.dumps(row),'')
        return subprocess.CompletedProcess(cmd,0,'','')
    def label(address,*tags):next(t for t in live if t['address']==address)['labels'].update(tag.split('=',1) for tag in tags)
    def send(address,text,typed=False):sent.append((address,text));return dict(delivered=True)
    with _tf.TemporaryDirectory() as td,patch.dict(_os.environ,{'HC_TERMINAL_ID':'cfg','AGENT_ROLES_LOCK':td+'/lock'}), \
         patch.object(ar,'profile_here',return_value=('personal',True)),patch.object(ar.boundaries,'profiles',return_value=IDENT['profiles']), \
         patch.object(ar,'_terminals',side_effect=seen),patch.object(ar,'_run',side_effect=native), \
         patch.object(_wl,'dispatch',side_effect=send),patch('agent_door.check',return_value=''), \
         patch.object(config_home,'is_home',return_value=(True,'fixture')),patch('machine_allocator.quiet_active',return_value=False):
        root=_P(td)
        for ident,profile in [('home-ask','personal'),('work-ask','acme')]:
            obligations.store_add(root,dict(t='open',id=ident,ts=10,owner='sub-orchestrator',scope='config',item='made-up config fix',
                                          reply_to=dict(role='orchestrator',profile=profile)))
        check(ar.report_to_origin(roles,root,'home-ask','proof A')==(0,'top-old'),'report initially resolves the old profile Top')
        ar.move_labels('top-old','top-new',label=label,labelled={'top-old':dict(top['labels'])})
        check(ar.find(roles,'sub-orchestrator',profile='personal',scope='config')['address']=='cfg',
              'moving the Top label does not hide its live Sub-orchestrator')
        check(ar.send(roles,'sub-orchestrator',str(root),'next config message',argv=['fixture-agent'],scope='config')==(0,'cfg') and not made,
              'a config message after handover reaches the existing child and starts no second one')
        check(ar.report_to_origin(roles,root,'home-ask','proof B')==(0,'top-new'),'the next report resolves the successor by role')
        top['state']='finished'
        check(ar.find(roles,'sub-orchestrator',profile='personal',scope='config')['address']=='cfg','an ended birth parent does not hide the child')
        check(ar.report_to_origin(roles,root,'work-ask','proof C')==(0,'work-top'),'config work returns to its originating profile Top')
        with patch.object(ar,'reply_route',return_value=dict(role='orchestrator',profile='personal')):
            check(ar.report_to_origin(roles,root,'work-ask','service fault',own_fault=True)==(0,'top-new'),'a service fault goes to the home Top')
        child['parent']=None
        check(ar.find(roles,'sub-orchestrator',profile='personal',scope='config') is None,'a never-parented labelled terminal is no Sub-orchestrator')
        child['parent']='top-old'
        before=len(sent)
        check(ar.report_to_origin(roles,root,'missing-origin','unknown')[0]==2 and len(sent)==before,'unknown origin sends nothing, rather than guessing home')
        work['state']='finished'
        check(ar.report_to_origin(roles,root,'work-ask','waiting')[0]==2 and not made,'an absent origin Top waits without starting a Top in the wrong profile')
        check(all(row['state']=='open' and not row['evidence'] for row in obligations.store_state(root)[0].values()),
              'reports and source routes never finish rows or mint state proof')
        check(not ar.config_idle(root,[])['can_close'],'open rows retain the config service without workers')
        for ident in ('home-ask','work-ask'):obligations.store_add(root,dict(t='close',id=ident,ts=20,evidence='https://example.invalid/proof'))
        check(ar.config_idle(root,[])['can_close'],'no open row and no worker permits closing')
        worker=dict(address='worker',state='live',status=dict(app='codex'),labels=dict(scope='config'))
        check(ar.config_idle(root,[worker])['workers']==1 and not ar.config_idle(root,[worker])['can_close'],
              'native status app counts a live config worker even without an agent field')
        unknown=dict(worker,labels={})
        check(ar.config_idle(root,[unknown])['unknown_workers']==1 and not ar.config_idle(root,[unknown])['can_close'],'unknown worker scope keeps the service open')
        with patch.object(ar,'_terminals',side_effect=SystemExit('fixture unavailable')):
            check(not ar.config_idle(root)['can_close'],'failed inventory is unknown, never idle')
        child['state']='finished';got=[]
        both=[threading.Thread(target=lambda:got.append(ar.send(roles,'sub-orchestrator',str(root),'reopened config work',argv=['fixture-agent'],scope='config'))) for _ in range(2)]
        [t.start() for t in both];[t.join(3) for t in both]
        check(len(made)==1 and got==[(0,'cfg-again')]*2,'two messages after idle close start exactly one service again')
        check(live[-1]['parent']=='top-new' and '--outlive-parent' in made[0],'the restarted service proves the successor as birth parent and survives its later handover')


def test_source_profile_route_is_metadata_and_unknown_stays_unknown():
    if not getattr(ar,'reply_route',None):check(False,'source-profile route metadata is missing');return
    with patch.object(ar.boundaries,'profiles',return_value=IDENT['profiles']), \
         patch.object(ar,'_run',return_value=subprocess.CompletedProcess([],0,json.dumps(dict(address='worker',labels=dict(profile='acme'))),'')):
        check(ar.reply_route(source='worker')==dict(role='orchestrator',profile='acme'),'a native source becomes a role/profile route without message text')
    with patch.object(ar,'_run',return_value=subprocess.CompletedProcess([],1,'','unknown')):
        check(ar.reply_route('/unknown') is None,'an unknown checkout is no known home profile')


def test_one_resolver_says_who_is_handed_a_row():
    """Simon, 2026-12-24: the Orchestrator talks to Sub-orchestrators only; no row may be lost by moving it."""
    def term(address, parent='t1', name='', state='working', **labels):
        return dict(address=address, parent=parent, name=name, state='live', agent='claude-code',
                    status=dict(state=state), labels=labels)
    def lead(address, area, profile='personal', parent='t1', state='working', scope='project'):
        return term(address, parent, state=state, role='sub-orchestrator', area=area, profile=profile, scope=scope)
    fleet = [term('t1', None, role='orchestrator', profile='personal'),
             lead('t10', 'pr-checks'), lead('t20', 'pay'), lead('t30', 'config', scope='config'),
             term('t11', 't10'), term('t21', 't20', name='PR #700 pay page'), term('t60'),
             term('t50', None, role='orchestrator', profile='work'), lead('t51', 'pr-checks', 'work', 't50'),
             term('t70', None, role='orchestrator', profile='third')]
    def row(id, owner='orchestrator', source='product', **more):
        return dict(dict(id=id, owner=owner, source=source, item='live check after the merge', next='run it', status='open'), **more)
    rows = [row('merged-pay', pr=700), row('merged-none', pr=800), row('gone', 't99', 'handoff'),
            row('his', 't21', 'ask', status='simon'), row('config', scope='config'), row('asked', source='ask'),
            row('loose', 't60', 'handoff'), row('far', 'box/t4', 'handoff', pr=900), row('mine', 't11', 'handoff'),
            row('risk', 't11', 'handoff', report='RISK: the backfill lost rows'),
            row('said', 't11', 'handoff', report='the live page contradicts the brief'),
            row('two', 't11', 'handoff', **{'from': 't21'}), row('timer', source='scheduled'),
            row('order', 't99', 'decision', pr=800, merge_order=True), row('order-pay', 't99', 'decision', pr=700, merge_order=True)]
    def given(me, rows=rows, fleet=fleet):
        with patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)):
            live = ar.seats(me)
        return {r['id']: r.get('up', '') for r in ar.handed(rows, live)}
    pay, standing, top = given('t20'), given('t10'), given('t1')
    check(set(pay) == {'merged-pay', 'his', 'order-pay'}, f"a merged PR's live check goes to its area's session: {pay}")
    check(set(standing) == {'merged-none', 'far', 'mine', 'risk', 'said', 'order'}, f"a PR no area holds goes to the standing area: {standing}")
    check(set(given('t30')) == {'config'}, f"the config row goes to config: {given('t30')}")
    check(top.get('gone') == 'its owner t99 is gone', f"an owner that is gone comes up with the reason: {top}")
    check(top.get('his') == 'needs Simon' and top.get('risk') == 'a risk', f"his rows and risks come up: {top}")
    check(top.get('order') == top.get('order-pay') == 'his merge word', f"his merge order is its lead's, and the top hears of it, also when the chat that wrote it down is gone: {top}")
    check('said' not in top, f"no set of phrases decides what comes up: {top}")
    check(top.get('loose') == 'its worker t60 is in no area' and top.get('two') == 'it crosses pay and pr-checks',
          f"a row no area holds, or two hold, comes up: {top}")
    check(top.get('asked') == '' and top.get('timer') == '', f"his own asks and the session's timers stay: {top}")
    check(not {'merged-pay', 'merged-none', 'config', 'mine', 'far'} & set(top), f"an area's row is not handed to the top: {top}")
    def here(me, rows):  # the same rows in the config repository's own ledger
        with patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)):
            live = ar.seats(me)
        return {r['id']: r.get('up', '') for r in ar.handed(rows, live, True)}
    own = [row('held-pr', pr=700), row('held', 't11', 'handoff'), row('loose', 't60', 'handoff'),
           row('gone', 't99', 'handoff'), row('nobody'), row('marked', scope='config'),
           row('project', source='ask', scope='project')]
    check(set(here('t30', own)) == {'gone', 'nobody', 'marked'}, f"only a row nothing else owns is config: {here('t30', own)}")
    check(set(here('t20', own)) == {'held-pr'} and set(here('t10', own)) == {'held'},
          f"an area keeps its rows in the config repository: {here('t20', own)} {here('t10', own)}")
    check({'loose', 'project'} <= set(here('t1', own)), f"its Orchestrator hears the rest: {here('t1', own)}")
    other = [row('w', pr=800)]
    check(set(given('t51', other)) == {'w'} and not given('t50', other) and set(given('t10', other)) == {'w'},
          'each profile gets its own rows from its own areas')
    check(set(given('t70')) == {r['id'] for r in rows} - {'config'}, 'a profile without a Sub-orchestrator keeps its project rows')
    check(set(given('t60')) == {r['id'] for r in rows}, 'a session that is neither is handed its rows unchanged')
    step = [row('step', 'sub-orchestrator:after-merge', 'after-merge', pr=700)]
    after = [*fleet, lead('t12', 'after-merge')]
    check(given('t12', step, after) == {'step': ''} and not given('t20', step, after) and not given('t10', step, after)
          and not given('t1', step, after), "a step after a merge goes to that role alone, not to the PR's area")
    check(given('t1', step) == {'step': 'no Sub-orchestrator of area after-merge is live'} and not given('t10', step),
          'with that role absent the step comes up with the reason')
    silent = given('t1', [row('quiet', pr=800, silent=True)])
    check(silent == {'quiet': 'its area was told over 30 minutes ago and has not acted'}, f'a silent area comes up: {silent}')
    ended = [dict(t, state='finished') if t['address'] == 't10' else t for t in fleet]
    lost = given('t1', [row('later', pr=800)], ended)
    check(lost == {'later': 'no Sub-orchestrator holds it and pr-checks is not live'}, f'an ended standing area: {lost}')
    stuck = [dict(t, status=dict(state='blocked')) if t['address'] == 't10' else t for t in fleet]
    check(given('t1', [row('later', pr=800)], stuck) == {'later': 'area pr-checks waits on a dialog'}, 'a blocked area comes up')
    with patch.dict(os.environ, AGENT_SEATS='not json'):
        check(ar.seats('t1') is None and ar.handed(rows, ar.seats('t1')) == rows, 'unreadable terminals move nothing')
    asked = []
    def one(cmd, **kwargs):
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(address='t21', labels={})), '')
    with patch.dict(os.environ):
        for name in ('AGENT_SEATS', 'OBLIGATIONS_LIVE'):
            os.environ.pop(name, None)
        check(ar.area_seats('t21', run=one) is None and asked == [['hc', 'get', 't21', '--json']],
              f"a worker's message costs one look at its own terminal: {asked}")
    back = json.loads(json.dumps(roles))
    back['sub-orchestrator']['takes_rows'] = False
    with patch.object(ar, 'load', return_value=back), patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)):
        check(ar.area_seats('t1') is None and ar.area_seats('t10') is None and ar.handed(rows, ar.area_seats('t1')) == rows,
              'one setting returns every row to the Orchestrator, as before there were areas')


test_one_resolver_says_who_is_handed_a_row()
test_handover_child_lookup_survives_label_move_and_end_without_second_start()
test_sub_handover_keeps_one_child_and_reports_to_current_profile_top()
test_source_profile_route_is_metadata_and_unknown_stays_unknown()


def test_a_message_to_another_profiles_reviewer_is_not_sent():
    """26 Dec 2026: config work went to another profile's Reviewer while that profile's Orchestrator was live."""
    import agent_door
    reviewer = {"address": "b-rev", "status": "idle", "labels": {"role": "reviewer", "profile": "b"}}
    me = {"address": "a-top", "role": "orchestrator", "scope": "project", "profile": "a", "parent": ""}
    sent = []
    for live, refused in ((reviewer, agent_door.ACROSS + " b-rev belongs to b."), (reviewer, ""), (None, "")):
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "a-top"}), patch.object(ar, "profile_here", return_value=("b", False)), \
                patch.object(ar, "find", return_value=live), patch.object(agent_door, "who", return_value=me), \
                patch.object(agent_door, "across_profiles", return_value=refused), \
                patch.object(ar, "start", side_effect=AssertionError("nobody is started")), \
                patch("worker_liveness.dispatch", side_effect=lambda to, *a, **k: sent.append(to) or {"delivered": True}):
            code, line = ar.send(roles, "reviewer", "/repo", "look")
        if live and not refused:
            check((code, line) == (0, "b-rev"), f"a message inside the rule arrives: {code} {line}")
        else:
            check(code == 2 and line.startswith("NOT SENT: " + agent_door.ACROSS), f"held back: {code} {line}")
    check(sent == ["b-rev"], f"only the allowed one was sent: {sent}")
    check("agent_roles.py send orchestrator --cwd /repo" in line, f"with no Reviewer there it names the command: {line}")


def test_one_table_says_who_decides():
    levels = json.loads(ar.ROLES_FILE.read_text())["decisions"]["levels"]
    check([r["level"] for r in levels] == ["worker", "lead", "orchestrator", "human"], "four levels, lowest first")
    check(sorted(r for row in levels for r in row["roles"]) == sorted(roles), "every role has exactly one level")
    sql = ROOT / "supabase/migrations/0001_roles.sql"
    if sql.exists():
        names = re.search(r"create type config\.level as enum \(([^)]*)\)", sql.read_text())
        check(names and re.findall(r"'(\w+)'", names[1]) == [r["level"] for r in levels], "the database has other levels")
    check("asks the sub-orchestrator:" in ar.decides("worker") and "asks Simon:" in ar.decides("orchestrator"), "each level knows whom it asks")
    check(ar.decides("human").startswith("Simon decides alone") and "asks" not in ar.decides("human"), "Simon asks nobody")
    check(len(ar.decides().splitlines()) == 7 and ar.decides("nobody") == "", "all levels, and none for an unknown role")
    asks = (ROOT / "references/planning-and-tracking.md").read_text().split("**DO keep asking Simon only for these:**", 1)[1].split("Each ask", 1)[0]
    asks = " ".join(asks.split())
    for item in levels[-1]["decides"][:-1]:
        check(item in asks, f"the table and references/planning-and-tracking.md differ on what is Simon's: {item}")


def test_one_table_says_who_owns_each_decision():
    import re as _re
    owners = json.loads(ar.ROLES_FILE.read_text())["decisions"]["owners"]
    check(len({r["kind"] for r in owners}) == len(owners) == 8, "each kind of decision has one owner")
    for row in owners:
        check(set(row["roles"]) <= set(roles), f"{row['kind']}: a role that does not exist")
        check(row.get("held_by") or row.get("marked_by"), f"{row['kind']}: nothing stops or marks a way around its owner")
        for program in [*filter(None, (row.get("held_by"), row.get("marked_by"))), *_re.findall(r"~/\.agents/(bin/[\w-]+\.py)", row["command"])]:
            check((ROOT / program).is_file(), f"{row['kind']}: {program} is not in the repo")
    with patch("builtins.print") as said:
        check(ar.main(["owner", "order"]) == 0 and "work_queue.py order" in said.call_args.args[0], "owner prints the command")
        check(ar.main(["owner", "nothing"]) == 2, "an unknown kind is refused")


def test_a_question_goes_one_level_up_on_its_own_row():
    import obligations
    with _state_tempfile.TemporaryDirectory() as folder, patch.object(ar, "seats", return_value={}):
        root = Path(folder)
        (root / ".context").mkdir()
        for ident, owner in (("a-1", "t7"), ("a-2", "config"), ("a-3", "orchestrator"), ("a-4", "simon")):
            obligations.store_add(root, {"t": "open", "id": ident, "item": f"work {ident}", "owner": owner, "next": "go on"})
        lines = ar.open_rows(root).splitlines()
        check([x.split(" | ")[0] for x in lines] == ["human", "orchestrator", "lead", "worker"], f"every open row with its level, highest first: {lines}")
        check(ar.ask_up("a-1", "which of the two?", root) == "config" and ar.ask_up("a-2", "may I?", root) == "orchestrator", "one level up, never two")
        row = obligations.store_state(root)[0]["a-1"]
        check(row["owner"] == "config" and "which of the two?" in row["next"], f"the row carries the question: {row}")
        full = 'Evidence and the complete question\n' + 'required context ' * 500
        obligations.store_add(root, {'t': 'open', 'id': 'a-long', 'item': 'complete question', 'owner': 't7', 'next': 'go on'})
        ar.ask_up('a-long', full, root)
        check(full in obligations.store_state(root)[0]['a-long']['next'], 'an agent escalation keeps every word and line')
        for ident in ("a-3", "gone"):  # the level above is Simon, or there is no such row
            try:
                ar.ask_up(ident, "?", root)
                check(False, f"{ident} went up")
            except ValueError as why:
                check(("Simon" in str(why)) == (ident == "a-3"), str(why))


def test_a_message_from_a_server_reaches_the_role_or_is_kept():
    """30 Dec 2026: a server has no Herdr app, so `send orchestrator` there ended in a FileNotFoundError and the report went through another chat."""
    import tempfile

    import worker_liveness as wl
    lead = {"address": "home/t2", "state": "live", "parent": "home/t1", "status": {"app": "claude-code", "state": "idle"}, "labels": {"role": ar.SUB, "profile": "p"}}
    boss = {"address": "home/t1", "state": "live", "status": {"app": "claude-code", "state": "idle"}, "labels": {"role": "orchestrator", "profile": "p"}}
    fleet, sent, labels, answer, handed = {}, [], [], {}, MagicMock()

    def run(cmd, **_):
        if cmd[0] == "herdr-app":
            raise FileNotFoundError(2, "No such file or directory", "herdr-app")
        labels.append(cmd)
        return subprocess.CompletedProcess(cmd, answer["label"], "", "")

    def dispatch(address, text, **_):
        sent.append((address, text))
        return dict(answer["send"], address=address, next="look")

    def send(role="orchestrator", me="t5", typed=True, area="", **fleet_now):
        fleet.clear()
        fleet.update({"t5": {"address": "t5", "state": "live", "parent": "home/t2"}, "home/t2": lead, "home/t1": boss}, **fleet_now)
        sent.clear(), labels.clear()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, WORKER_LIVENESS_STATE=folder, HC_TERMINAL_ID=me), \
                patch.object(ar, "profile_here", return_value=("p", False)), patch.object(ar, "find", return_value=None), patch.object(ar, "_run", side_effect=run), \
                patch.object(ar, "own_login", side_effect=lambda _p, argv, ident=None: argv), patch.object(ar, "_terminals", return_value=[]), \
                patch("machine_allocator.run_hc", side_effect=lambda cmd, *_a, **_k: run(cmd)), patch("agent_door._get", side_effect=lambda a: fleet.get(a) or {}), \
                patch("agent_door.across_profiles", return_value=""), patch.object(wl, "dispatch", side_effect=dispatch), patch.object(wl, "hand_over_now", handed):
            handed.reset_mock()
            code, line = ar.send(roles, role, "/repo", "RISK: the plan is wrong", typed=typed, area=area)
            kept = [k for f in wl.lost_dir().glob("*.json") for k in json.loads(f.read_text())]
        return code, line, [(k["to"], k.get("role"), k.get("profile"), k["text"]) for k in kept]

    answer.update(label=0, send={"delivered": True})
    check(send() == (0, "home/t1", []) and sent == [("home/t1", "RISK: the plan is wrong")], f"the Orchestrator above the worker is not reached: {sent}")
    row = ("orchestrator", "p", "RISK: the plan is wrong")
    for name, given in (("nobody above can be read", {"home/t2": {}}), ("the one above leads another profile", {"home/t1": dict(boss, labels={"role": "orchestrator", "profile": "q"})}),
                        ("the one above has ended", {"home/t1": dict(boss, state="finished")})):
        code, line, kept = send(**given)
        check(code == ar.KEPT != 0 and line.startswith("KEPT") and "Don't send it again" in line and kept == [("orchestrator", *row)] and not sent, f"{name}: {code} {line} {kept} {sent}")
        check(labels and labels[-1][:4] == ["hc", "label", "t5", "report.lost=1"], f"{name}: not marked for the home machine: {labels}")
    check(send(typed=False, **{"home/t2": {}})[2] == [("orchestrator", *row)], "a program's message is dropped")
    code, line, kept = send("reviewer")
    check(code == ar.KEPT and kept == [("reviewer", "reviewer", *row[1:])], f"a message to the Reviewer: {code} {line} {kept}")
    # 31 Dec 2026: a worker on a server wrote to its lead's address, and the lead had been replaced.
    checks, area = dict(lead, labels={"role": ar.SUB, "profile": "p", "area": "checks"}), dict(role=ar.SUB, area="checks")
    check(send(**area, **{"home/t2": checks}) == (0, "home/t2", []) and len(sent) == 1, f"the area's lead above the worker is not reached: {sent}")
    for name, given in (("the lead above has another area", {"home/t2": lead}), ("the lead has ended", {"home/t2": dict(checks, state="finished")})):
        code, line, kept = send(**area, **given)
        check(code == ar.KEPT and "lead of checks" in line and kept == [("lead of checks", ar.SUB, *row[1:])] and not sent, f"{name}: {code} {line} {kept} {sent}")
    with patch("config_feed.role_message", return_value=True) as stored:
        code, line, kept = send(**area, **{"home/t2": lead})
        profile, entry = stored.call_args[0]
        check(code == ar.KEPT and kept == [] and (profile, entry["role"], entry["body"]) == ("p", "checks", row[2]) and entry["sender"].startswith("t5 on ")
              and "report.stored=1" in labels[-1] and "report.lost=1" in labels[-1], f"it stands in the database and is kept beside it: {kept} {labels}")
    answer["send"] = {"delivered": False}
    code, line, kept = send()
    check(code == ar.KEPT and line.startswith("KEPT") and kept == [("home/t1", *row)] and len(sent) == 1, f"a send that fails: {code} {line} {kept}")
    answer["send"] = {"delivered": False, "pending": True}
    check(send()[0] == 2 and not send()[2], "one that waits in a busy chat is not kept beside it")
    answer["send"] = {"delivered": True}
    code, line, kept = send(**{"home/t1": dict(boss, status={"app": "claude-code", "state": "blocked"})})
    check(code == 3 and kept == [("home/t1", *row)] and not sent, f"an open dialog: {code} {line} {kept}")
    check(send(me="", **{"home/t2": {}})[::2] == (ar.KEPT, [("orchestrator", *row)]) and not labels, "a text no terminal sent is kept where the home machine reads it")
    answer["label"] = 1
    code, line, kept = send(**{"home/t2": {}})
    check(code == 4 and line.startswith("NOT SENT") and "final message" in line, f"a text the home machine cannot see is promised: {code} {line}")
    check(kept == [] and not handed.called, f"after NOT SENT a copy goes out later: {kept}")
    with patch.object(ar, "_run", side_effect=run):
        try:
            ar._spaces()
            check(False, "no Herdr app, and spaces were read")
        except SystemExit as why:
            check("no Herdr app" in str(why), f"a start on a server: {why}")


def test_a_message_from_a_server_reaches_the_config_lead_or_is_kept():
    """30 Dec 2026: on a server it went into a database that server does not have, and "send it again later" could never work there. It goes the
    way of every other message; a text that names another profile's work is in no database."""
    import tempfile

    import config_home
    import config_repair
    import worker_liveness as wl
    lead = {"address": "home/t8", "state": "live", "status": {"app": "claude-code", "state": "idle"}, "labels": {"role": ar.SUB, "scope": "config", "profile": "q"}}
    fleet, sent, text = {}, [], "Acme's lamp check lies"

    def send(me="t5", above="home/t2", label="work", delivered=True, marks=0, **more):
        fleet.clear()
        fleet.update({"t5": {"address": "t5", "state": "live", "parent": above, "labels": {"profile": label} if label else {}},
                      "home/t2": {"address": "home/t2", "state": "live", "labels": {"role": ar.SUB, "profile": "work"}}, "home/t8": lead}, **more)
        sent.clear()
        run = lambda cmd, *_, **_k: subprocess.CompletedProcess(cmd, marks, "", "")  # noqa: E731
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, WORKER_LIVENESS_STATE=folder, HC_TERMINAL_ID=me), \
                patch.object(config_home, "is_home", return_value=(False, "")), patch.object(ar, "find", return_value=None), \
                patch.object(ar, "profile_here", side_effect=lambda cwd, *_: ("work" if cwd == "/repo" else "personal", False)), \
                patch.object(ar, "start", side_effect=AssertionError("a server starts no config lead")), \
                patch.object(ar.boundaries, "names_other", side_effect=lambda words, profile: profile == "personal" and "Acme" in words), \
                patch.object(config_repair, "ask", side_effect=AssertionError("a report went to a database")), \
                patch("machine_allocator.run_hc", side_effect=run), patch("agent_door._get", side_effect=lambda a: fleet.get(a) or {}), \
                patch.object(wl, "dispatch", side_effect=lambda to, words, **_: sent.append((to, words)) or dict(delivered=delivered, address=to, next="look")), \
                patch.object(wl, "hand_over_now"):
            code, line = ar.send(roles, ar.SUB, "/repo", text, scope="config", typed=True)
            kept = [{k: v for k, v in row.items() if k not in ("at", "from")} for f in wl.lost_dir().glob("*.json") for row in json.loads(f.read_text())]
        return code, line, kept

    row = lambda to: dict(to=to, text=text, role=ar.SUB, scope="config", profile="work")  # noqa: E731
    check(send(above="home/t8") == (0, "home/t8", []) and sent == [("home/t8", text)], f"the config lead above its own worker is not reached: {sent}")
    for name, given in (("no config lead above", {}), ("no label on the terminal", dict(label=""))):
        code, line, kept = send(**given)
        check(code == ar.KEPT and line.startswith("KEPT") and "again later" not in line and kept == [row("config Sub-orchestrator")] and not sent, f"{name}: {code} {line} {kept}")
    code, line, kept = send(above="home/t8", delivered=False)
    check(code == ar.KEPT and kept == [row("home/t8")], f"a send that fails: {code} {line} {kept}")
    code, line, kept = send(above="home/t8", **{"home/t8": dict(lead, status={"app": "claude-code", "state": "blocked"})})
    check(code == 3 and kept == [row("home/t8")] and not sent, f"an open dialog: {code} {line} {kept}")
    code, line, kept = send(marks=1)
    check(code == 4 and line.startswith("NOT SENT") and "final message" in line and "again later" not in line and not kept, f"a terminal that cannot be marked: {code} {line} {kept}")


def test_the_command_from_a_workers_shell_on_a_server():
    """The real command in a process of its own, with a stand-in for hc and no Herdr app on its path: what a worker on a server sees."""
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        top = Path(folder)
        (top / "bin").mkdir()
        (top / "repo").mkdir()
        fake = top / "bin" / "hc"
        fake.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
open({str(top / "calls")!r}, "a").write(json.dumps(a) + "\\n")
fleet = json.load(open({str(top / "fleet.json")!r}))
if a[0] == "ls":
    print(json.dumps({{"terminals": []}}))
elif a[0] == "get":
    if a[1] not in fleet: sys.exit(3)
    taken = any(json.loads(line)[:2] == ["send", a[1]] for line in open({str(top / "calls")!r}))
    print(json.dumps(dict(fleet[a[1]], turn=7 if taken else 6)))
elif a[0] == "send":
    print(json.dumps({{"turn": 6}}))
elif a[0] == "read":
    print(json.dumps({{"text": "> ready"}}))
""")
        fake.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HC_", "HERDR", "AGENT_", "CLAUDE"))}
        env.update(HOME=folder, PATH=f"{top / 'bin'}:/usr/bin:/bin", HC_TERMINAL_ID="t5", WORKER_LIVENESS_STATE=str(top / "state"), AGENT_DOOR_STATE=str(top / "door"),
                   AGENT_ORCHESTRATOR_LOG=str(top / "log.jsonl"), AGENT_MACHINE_REGISTRY=str(top / "machines.json"), CONFIG_DB_HOME=str(top / "db"))
        (top / "machines.json").write_text(json.dumps({"machines": []}))
        profile = ar.boundaries.profile_of("", str(top / "repo"), {})
        boss = {"address": "home/t1", "state": "live", "agent": "claude-code", "created_ms": 1, "status": {"app": "claude-code", "state": "idle"},
                "labels": {"role": "orchestrator", "profile": profile}}
        worker = {"address": "t5", "state": "live", "parent": "home/t1", "labels": {"profile": profile}}

        def send(*words, fleet=None):
            (top / "calls").write_text("")
            (top / "fleet.json").write_text(json.dumps(fleet or {"t5": worker, "home/t1": boss}))
            p = subprocess.run([sys.executable, "-c", "import sys, config_home; config_home.is_home = lambda *_: (False, ''); import worker_liveness; "
                                "worker_liveness.hand_over_now = lambda *_: None; import agent_roles; sys.exit(agent_roles.main(sys.argv[1:]))",
                                "send", *words, "--cwd", str(top / "repo"), "RISK: the plan is wrong"], cwd=ROOT / "bin", env=env, capture_output=True, text=True, timeout=60)
            calls = [json.loads(line) for line in (top / "calls").read_text().splitlines()]
            return p.returncode, p.stdout.strip() + p.stderr.strip(), calls

        code, said, calls = send("orchestrator")
        check((code, said) == (0, "home/t1") and any(c[:2] == ["send", "home/t1"] for c in calls), f"the Orchestrator above a worker, from its shell: {code} {said} {calls}")
        for name, words in (("orchestrator", ["orchestrator"]), ("config lead", [ar.SUB, "--scope", "config"])):
            code, said, calls = send(*words, fleet={"t5": worker})
            kept = [json.loads(f.read_text()) for f in (top / "state").rglob("lost-reports/*.json")]
            check(code == ar.KEPT and said.startswith("KEPT") and ["label", "t5", "report.lost=1"] in [c[:3] for c in calls] and len(kept) == 1
                  and "RISK: the plan is wrong" in kept[0][-1]["text"] and not any(c[0] == "send" for c in calls), f"{name}, from a worker's shell: {code} {said} {calls} {kept}")


test_a_message_from_a_server_reaches_the_role_or_is_kept()
test_a_message_from_a_server_reaches_the_config_lead_or_is_kept()
test_the_command_from_a_workers_shell_on_a_server()
test_a_question_goes_one_level_up_on_its_own_row()
test_one_table_says_who_decides()
test_a_message_to_another_profiles_reviewer_is_not_sent()
test_sub_orchestrator_native_parent_and_single_layer()
test_sub_role_row_migration_keeps_evidence_and_deadline()

print("\n".join("FAIL " + f for f in FAILS) or "agent_roles: PASS")
sys.exit(1 if FAILS else 0)
