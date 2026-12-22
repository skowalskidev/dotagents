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


def test_minor_upgrades_and_tests_major_is_held():
    calls = []
    rows = [{"name": "jq", "old": "1.7.1", "new": "1.8.0"}, {"name": "ripgrep", "old": "15.2.0", "new": "16.0.0"}]
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes={"jq": "Faster parsing."}, calls=calls)), \
            mock.patch.object(mod, "run_test", return_value=True), \
            mock.patch.object(mod, "tests_for", return_value=[HERE / "x.test.py"]):
        result = mod.run(apply=True)
        status = {r["name"]: r["status"] for r in result["brew"]}
        check(status == {"jq": "upgraded", "ripgrep": "held"}, f"statuses: {status}")
        check(("brew", "upgrade", "--formula", "jq") in calls, "the minor upgrade did not run")
        check(("brew", "upgrade", "--formula", "ripgrep") not in calls, "a major upgrade ran unattended")
        check(("brew", "pin", "--formula", "ripgrep") in calls, "the held formula was not pinned")
        check(any("ripgrep 15.2.0 -> 16.0.0: major" in d for d in mod.decisions()), f"decision: {mod.decisions()}")
        check(mod.decision_line().startswith("DEPS DECISION"), "no SessionStart line for a held upgrade")


def test_breaking_notes_and_failing_tests_become_decisions():
    rows = [{"name": "gitleaks", "old": "8.20.0", "new": "8.21.0"}, {"name": "uv", "old": "0.9.1", "new": "0.9.2"}]
    notes = {"gitleaks": "## BREAKING CHANGE\nconfig key renamed", "uv": "Bug fixes"}
    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"AGENT_DEPS_UPDATE_STATE": td}), \
            mock.patch.object(mod, "sh", fake(rows, notes=notes)), \
            mock.patch.object(mod, "run_test", side_effect=[True, False]), \
            mock.patch.object(mod, "tests_for", return_value=[mod.CODE / "dotfiles" / "secret-scan.test.sh"]):
        result = mod.run(apply=True)
        by = {r["name"]: r for r in result["brew"]}
        check(by["gitleaks"]["status"] == "held" and "BREAKING" in by["gitleaks"]["reason"], f"notes: {by['gitleaks']}")
        check(by["uv"]["status"] == "failed" and "tests fail" in by["uv"]["reason"], f"tests: {by['uv']}")
        check(len(mod.decisions()) == 2, f"two decisions expected: {mod.decisions()}")
        mod.keep("gitleaks")
        check(not any(d.startswith("gitleaks") for d in mod.decisions()), "keep did not silence the decision")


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


def test_codex_cask_upgrades_on_a_minor_waits_while_running_and_holds_on_breaking_notes():
    check(mod.casks().get("codex") is True, "the Brewfile no longer keeps Codex as a rolling cask")
    rows = [{"name": "codex", "old": "0.171.0", "new": "0.179.0", "cask": True}]
    live = "/opt/homebrew/Caskroom/codex/0.171.0/bin/codex\n/bin/zsh\n"
    between = {"rust-v0.175.0": "Removed the legacy `codex cloud` and `codex apply` commands", "codex": "New features"}
    for notes, running, new, want in (("New features", "/bin/zsh\n", "0.179.0", "upgraded"),
                                      ("New features", "codex\n", "0.179.0", "deferred"),
                                      ("New features", ["/bin/zsh\n", live], "0.179.0", "deferred"),
                                      (between, "/bin/zsh\n", "0.179.0", "held"),
                                      ({}, "/bin/zsh\n", "0.179.0", "deferred"),
                                      ("New features", live, "0.179.0", "deferred"),
                                      ("## Breaking changes\nauth moved", "/bin/zsh\n", "0.179.0", "held"),
                                      ("New features", "/bin/zsh\n", "1.0.0", "held")):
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
                check(not mod.decisions(), "a deferral became a decision for Simon")
                check("live process" in mod.upgrade("codex"), "upgrade() replaced a running Codex")


def test_nightly_failure_is_isolated():
    with mock.patch.object(mod, "run", side_effect=RuntimeError("boom")):
        check(mod.nightly() == "failed: RuntimeError", "a crash escaped the nightly entry")


def main():
    for test in (test_minor_upgrades_and_tests_major_is_held, test_breaking_notes_and_failing_tests_become_decisions,
                 test_a_test_red_before_the_upgrade_does_not_blame_it, test_a_failed_brew_upgrade_names_brews_own_error,
                 test_pins_report_newer_releases_and_check_changes_nothing,
                 test_codex_cask_upgrades_on_a_minor_waits_while_running_and_holds_on_breaking_notes, test_nightly_failure_is_isolated):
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
