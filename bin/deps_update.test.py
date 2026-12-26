#!/usr/bin/env python3
"""bin/deps_update.py offline: a fake `sh` stands in for brew, gh and git, so no fixture touches the host."""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("deps_update", HERE / "deps_update.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
FAILS = []


def check(cond, label):
    if not cond:
        FAILS.append(label)


def fake(outdated, notes=None, upgrade_rc=0, pins_files="", latest=None, calls=None, upgrade_err="", running="", tags=()):
    notes, latest, calls = notes or {}, latest or {}, calls if calls is not None else []

    def sh(*cmd, timeout=600, cwd=None, err=False):
        calls.append(cmd)
        if cmd[:3] == ("brew", "bundle", "list"):
            return 0, "\n".join(r["name"] for r in outdated if not r.get("cask")) + "\n"
        if cmd == ("brew", "--prefix"):
            return 0, "/opt/homebrew\n"
        if cmd[0] == "ps":
            return 0, running if isinstance(running, str) else running.pop(0)
        if cmd[:2] == ("brew", "outdated") and "--cask" in cmd:
            return 0, json.dumps({"formulae": [], "casks": [
                {"name": r["name"], "installed_versions": [r["old"]], "current_version": r["new"],
                 "pinned": r.get("pinned", False)} for r in outdated if r.get("cask")]})
        if cmd[:2] == ("brew", "info") and "--cask" in cmd:
            return 0, json.dumps({"casks": [{"homepage": f"https://github.com/o/{cmd[-1]}", "url":
                                  f"https://github.com/o/{cmd[-1]}/releases/download/rust-v0.179.0/x.tar.gz"}]})
        if cmd[:2] == ("brew", "outdated"):
            return 0, json.dumps({"formulae": [{"name": r["name"], "installed_versions": [r["old"]],
                                                "current_version": r["new"], "pinned": r.get("pinned", False)}
                                               for r in outdated if not r.get("cask")]})
        if cmd[:2] == ("brew", "info"):
            return 0, json.dumps({"formulae": [{"homepage": f"https://github.com/o/{cmd[-1]}"}]})
        if cmd[:3] == ("gh", "api", "--paginate"):
            return (1, "") if tags is None else (0, "".join(f"refs/tags/{t}\n" for t in tags))
        if cmd[:2] == ("gh", "api") and "/releases/tags/" in cmd[2]:
            body = notes.get(cmd[2].rsplit("/", 1)[1], notes.get(cmd[2].split("/")[2]))
            return (0, body) if body is not None else (1, "")
        if cmd[:2] == ("gh", "api") and cmd[2].endswith("/releases/latest"):
            return 0, latest.get(cmd[2].split("/")[1] + "/" + cmd[2].split("/")[2], "")
        if cmd[:2] == ("git", "-C"):
            return 0, pins_files
        if cmd[:2] == ("brew", "upgrade"):
            return upgrade_rc, upgrade_err if err else ""
        return 0, ""
    return sh


def test_every_release_goes_in_a_major_one_too():
    calls = []
    rows = [{"name": "jq", "old": "1.7.1", "new": "1.8.0"}, {"name": "ripgrep", "old": "15.2.0", "new": "16.0.0"}]
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes={"jq": "Faster parsing."}, calls=calls)), \
            mock.patch.object(mod, "run_test", return_value=True), \
            mock.patch.object(mod, "tests_for", return_value=[HERE / "x.test.py"]):
        result = mod.run(apply=True)
        status = {r["name"]: r["status"] for r in result["brew"]}
        check(status == {"jq": "upgraded", "ripgrep": "upgraded"}, f"statuses: {status}")
        check(("brew", "upgrade", "--formula", "jq") in calls, "the minor upgrade did not run")
        check(("brew", "upgrade", "--formula", "ripgrep") in calls, "a major release did not go in by itself")
        check(not any(c[:2] == ("brew", "pin") for c in calls), "an upgrade was pinned")
        check(mod.repair_line() == "" and "ripgrep 15.2.0 -> 16.0.0" in mod.summary(result), "the summary does not name what went in")


def test_only_what_the_config_uses_holds_a_release():
    note = "- Removed the legacy `codex cloud` and `codex apply` commands. Use `codex exec --cloud` for Cloud runs.\n- Faster `codex exec`"
    head = "## Breaking changes\n- `approval_mode` is now `ask_for`; `true` stays\n## Fixes\n- `codex resume` starts sooner"
    check(mod.named_as_gone(note) == ["codex cloud", "codex apply"], f"names: {mod.named_as_gone(note)}")
    fix = "- `--config` values no longer fail when empty"
    check(mod.named_as_gone(fix) == [], "a repaired flag was called gone")
    check(mod.named_as_gone("Removed `ls` and `--old-flag`") == ["--old-flag"], "the words between two names were taken for a name")
    check(mod.named_as_gone(head) == ["approval_mode", "ask_for"], f"under a heading: {mod.named_as_gone(head)}")
    for text, notes, want in (("codex exec --cloud\n", note, ""), ("run codex cloud now\n", note, "`codex cloud` in bin/x.sh"),
                              ('["codex", "apply"]\n', note, "`codex apply` in bin/x.sh"), ("codex approval_mode=1\n", head, "`approval_mode` in bin/x.sh"),
                              ("codex cloudy\n", note, "")):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "bin").mkdir()
            (Path(td) / "bin/x.sh").write_text(text)
            with mock.patch.object(mod, "sh", fake([], pins_files="bin/x.sh\n")):
                got = mod.used("codex", notes, Path(td))
        check(got == want, f"{text!r}: {got!r}, not {want!r}")


def test_a_project_is_suggested_a_newer_node_once_and_only_near_the_end():
    dates = {"v0.12": {"end": "2016-12-31"}, "v22": {"lts": "2024-10-29", "end": "2027-04-30"}, "v24": {"lts": "2025-10-28", "end": "2028-04-30"},
             "v26": {"lts": "2026-10-28", "end": "2029-04-30"}, "v27": {"start": "2027-04-01", "lts": "2027-10-01", "end": "2030-04-30"}}
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", return_value=(1, "")):
        project = Path(td) / "p"
        project.mkdir()
        (project / ".nvmrc").write_text("v22.12.0\n")
        check(mod.project_line(str(project), "2026-12-26") == "", "a hint without Node's own dates")
        (Path(td) / "node-schedule.json").write_text(json.dumps(dates))
        check(mod.project_line(str(project), "2026-10-10") == "", "a hint while half a year of support is left")
        said = mod.project_line(str(project), "2026-12-26")
        check("Node 22 (.nvmrc), whose support ends 2027-04-30" in said and "Node 26, supported to 2029-04-30" in said, said)
        check("before his yes" in said and mod.project_line(str(project), "2026-12-27") == "", "the hint came twice")
        (project / ".nvmrc").write_text("24\n")
        check(mod.project_line(str(project), "2026-12-26") == "", "a supported version was called old only because a newer one exists")
        (project / ".nvmrc").write_text("lts/*\n")
        check(mod.project_line(str(project), "2026-12-26") == "", "a version without a number")


def test_what_is_used_and_failing_tests_become_repairs():
    rows = [{"name": "gitleaks", "old": "8.20.0", "new": "8.21.0"}, {"name": "uv", "old": "0.9.1", "new": "0.9.2"}]
    notes = {"gitleaks": "## BREAKING CHANGE\n`--no-git` is gone", "uv": "Bug fixes"}
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes=notes)), \
            mock.patch.object(mod, "used", side_effect=lambda name, notes: "`--no-git` in bin/x.sh" if "--no-git" in notes else ""), \
            mock.patch.object(mod, "run_test", side_effect=[True, False, False, True]), \
            mock.patch.object(mod, "tests_for", return_value=[mod.CODE / "bin" / "deps_update.test.py"]):
        result = mod.run(apply=True)
        by = {r["name"]: r for r in result["brew"]}
        check(by["gitleaks"]["status"] == "held" and "--no-git" in by["gitleaks"]["reason"], f"notes: {by['gitleaks']}")
        check(by["uv"]["status"] == "failed" and "tests fail" in by["uv"]["reason"], f"tests: {by['uv']}")
        check(len(mod.repairs()) == 2, f"two repairs expected: {mod.repairs()}")
        check(mod.repair_line().startswith("DEPS REPAIR") and "never a question for Simon" in mod.repair_line(), "no line at session start")
        mod.keep("gitleaks")
        check(not any(d.startswith("gitleaks") for d in mod.repairs()), "keep did not silence the repair")
        with mock.patch.object(mod, "brew_outdated", return_value=[]):  # brew calls uv current from now on
            check([r["name"] for r in mod.run(apply=True)["brew"]] == ["uv"], "a failing upgrade was forgotten after one night")
            check(mod.run(apply=True)["brew"] == [], "it stays listed after its test passes")


def test_keep_skips_one_release_and_a_hand_pin_stays():
    for kept, new, want in (({"jq": "1.8.0"}, "1.8.0", "held"), ({"jq": "1.8.0"}, "1.9.0", "upgraded"), ({}, "1.9.0", "held")):
        calls = []
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
                mock.patch.object(mod, "sh", fake([{"name": "jq", "old": "1.7.1", "new": new, "pinned": True}], notes={"jq": "ok"}, calls=calls)), \
                mock.patch.object(mod, "tests_for", return_value=[]):
            (Path(td) / "kept.json").write_text(json.dumps(kept))
            check(mod.run(apply=True)["brew"][0]["status"] == want, f"{kept} {new}: not {want}")
            check((("brew", "unpin", "--formula", "jq") in calls) == (want == "upgraded"), f"unpin for {want}")
            check(mod.repairs() == [], "a pin became a repair")


def test_a_test_red_before_the_upgrade_does_not_blame_it():
    rows = [{"name": "ffmpeg", "old": "9.0.2_1", "new": "9.1_1"}]
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes={"ffmpeg": "fixes"})), \
            mock.patch.object(mod, "run_test", return_value=False), \
            mock.patch.object(mod, "tests_for", return_value=[HERE / "pr-evidence.test.py"]):
        result = mod.run(apply=True)
        check(result["brew"][0]["status"] == "upgraded", f"a pre-existing red test blamed the upgrade: {result['brew'][0]}")


def test_a_failed_brew_upgrade_names_brews_own_error():
    rows = [{"name": "ripgrep", "old": "15.1.0", "new": "15.2.0"}]
    msg = "==> Upgrading ripgrep\nError: ripgrep is pinned. You must unpin it to upgrade it.\n"
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes={"ripgrep": "fixes"}, upgrade_rc=1, upgrade_err=msg)), \
            mock.patch.object(mod, "run_test", return_value=True), \
            mock.patch.object(mod, "tests_for", return_value=[]):
        row = mod.run(apply=True)["brew"][0]
        check(row["status"] == "failed" and "is pinned" in row["reason"], f"cause dropped: {row}")
        check("is pinned" in mod.upgrade("ripgrep"), "upgrade() dropped brew's error")


def test_pins_report_newer_releases_and_check_changes_nothing():
    calls = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "setup.sh").write_text("  rg_version=15.0.0  # deps: github BurntSushi/ripgrep\nfoo_version=1.0\n")
        with mock.patch.object(mod, "sh", fake([], pins_files="setup.sh\n", latest={"BurntSushi/ripgrep": "15.1.0"},
                                                notes={"ripgrep": "fixes"}, calls=calls)):
            bumps = mod.pins(root)
        check(bumps == [{"file": "setup.sh", "name": "rg", "old": "15.0.0", "new": "15.1.0",
                         "repo": "BurntSushi/ripgrep", "breaking": ""}], f"pins: {bumps}")
    rows = [{"name": "jq", "old": "1.7.1", "new": "1.8.0"}]
    calls = []
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes={"jq": "ok"}, calls=calls)):
        mod.run(apply=False)
        check(not any(c[:2] in (("brew", "upgrade"), ("brew", "pin")) for c in calls), "check mutated the machine")
        check(not (Path(td) / "last.json").exists(), "check wrote state")


def test_codex_cask_upgrades_by_itself_and_waits_while_running():
    check(mod.casks().get("codex") is True, "the Brewfile no longer keeps Codex as a rolling cask")
    rows = [{"name": "codex", "old": "0.171.0", "new": "0.179.0", "cask": True}]
    live = "/opt/homebrew/Caskroom/codex/0.171.0/bin/codex\n/bin/zsh\n"
    between = {"rust-v0.175.0": "Removed the legacy `codex cloud` and `codex apply` commands", "codex": "New features"}
    for notes, running, new, want in (("New features", "/bin/zsh\n", "0.179.0", "upgraded"),
                                      ("New features", "codex\n", "0.179.0", "deferred"),
                                      ("New features", ["/bin/zsh\n", live], "0.179.0", "deferred"),
                                      (between, "/bin/zsh\n", "0.179.0", "upgraded"),
                                      ({}, "/bin/zsh\n", "0.179.0", "deferred"),
                                      ("New features", live, "0.179.0", "deferred"),
                                      ("## Breaking changes\nauth moved", "/bin/zsh\n", "0.179.0", "upgraded"),
                                      ("New features", "/bin/zsh\n", "1.0.0", "upgraded")):
        calls = []
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
                mock.patch.object(mod, "sh", fake([{**rows[0], "new": new}], notes=notes if isinstance(notes, dict) else {"codex": notes}, calls=calls,
                                                  running=running, tags=("rust-v0.171.0", "rust-v0.175.0", "rust-v0.180.0-alpha.1"))), \
                mock.patch.object(mod, "tests_for", return_value=[]):
            row = mod.run(apply=True)["brew"][0]
            check(row["status"] == want, f"codex {new} {want}: {row}")
            check((("brew", "upgrade", "--cask", "codex") in calls) == (want == "upgraded"), f"upgrade call for {want}")
            check(any("/releases/tags/rust-v0.179.0" in c[2] or new == "1.0.0" or not notes for c in calls if c[:2] == ("gh", "api")),
                  "the cask's own release tag was not read")
            if want == "deferred" and running == live:
                check(not mod.repairs(), "a deferral became a repair")
                check("live process" in mod.upgrade("codex"), "upgrade() replaced a running Codex")


def test_each_night_leaves_one_count():
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td, "AGENT_ORCHESTRATOR_LOG": f"{td}/log"}), \
            mock.patch.object(mod, "sh", fake([{"name": "jq", "old": "1.7.1", "new": "2.0.0"}], notes={"jq": "ok"})), \
            mock.patch.object(mod, "fetch_schedule"), mock.patch.object(mod, "tests_for", return_value=[]):
        mod.nightly()
        row = json.loads((Path(td) / "log").read_text())
    check((row["t"], row["upgraded"], row["repairs"]) == ("deps-nightly", 1, 0), f"row: {row}")


def test_an_upgrade_done_by_hand_ends_its_notice():
    row = {"name": "codex", "old": "0.171.0", "new": "0.180.0", "status": "held", "reason": "release notes"}
    with tempfile.TemporaryDirectory() as td, mock.patch.object(mod, "sh", return_value=(0, td + "\n")):
        check(len(mod.repairs({"brew": [row]})) == 1, "a held upgrade must be named")
        (Path(td) / "Caskroom/codex/0.180.0").mkdir(parents=True)
        check(mod.repairs({"brew": [row]}) == [], "the notice stayed after the upgrade")
        check(len(mod.repairs({"brew": [{**row, "tests": ["bin/x.test.py"]}]})) == 1, "tests that fail after it must stay named")


def test_nightly_failure_is_isolated():
    with mock.patch.object(mod, "run", side_effect=RuntimeError("boom")), mock.patch.object(mod, "fetch_schedule"):
        check(mod.nightly() == "failed: RuntimeError", "a crash escaped the nightly entry")


def main():
    for test in (test_every_release_goes_in_a_major_one_too, test_only_what_the_config_uses_holds_a_release,
                 test_a_project_is_suggested_a_newer_node_once_and_only_near_the_end, test_what_is_used_and_failing_tests_become_repairs,
                 test_keep_skips_one_release_and_a_hand_pin_stays,
                 test_a_test_red_before_the_upgrade_does_not_blame_it, test_a_failed_brew_upgrade_names_brews_own_error,
                 test_pins_report_newer_releases_and_check_changes_nothing,
                 test_codex_cask_upgrades_by_itself_and_waits_while_running, test_each_night_leaves_one_count,
                 test_an_upgrade_done_by_hand_ends_its_notice, test_nightly_failure_is_isolated):
        try:
            test()
        except Exception as e:  # noqa: BLE001
            FAILS.append(f"{test.__name__} crashed: {e!r}")
    if FAILS:
        print("\n".join("FAIL: " + f for f in FAILS))
        return 1
    print("ok: deps_update")
    return 0


if __name__ == "__main__":
    sys.exit(main())
