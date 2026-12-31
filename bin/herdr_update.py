#!/usr/bin/env python3
"""Keep installed Herdr releases current, only between local worker runs.

One bounded pass, called by the existing nightly job and by every cleanup pass (bin/session-reaper.py tick), whoever starts it.
No service, worker signals, package-manager migration, or downgrade.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import platform
import select
import shutil
import subprocess
import tempfile
import time
import sys

RELEASES = "https://releases.herdr.dev"
DAY = 86400
SEMVER = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def state_dir():
    return Path(os.environ.get("AGENT_HERDR_UPDATE_STATE") or Path.home() / ".agents/state/herdr-update")


def environment():
    env = dict(os.environ)
    env["PATH"] = str(Path.home() / ".local/bin") + os.pathsep + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    # A timer always services this machine's default core, not its launching terminal's peer/session.
    for key in list(env):
        if key.startswith("HC_") or key == "HERDR_RELEASES_URL":
            env.pop(key)
    return env


def command(argv, timeout=30):
    import herdr
    p = (herdr.run_process if argv[0] == "hc" else subprocess.run)(argv, capture_output=True, text=True, timeout=timeout,
                       env=environment(), stdin=subprocess.DEVNULL)
    if p.returncode:
        # Never log command output: it can include paths, terminal contents or installer environment.
        raise RuntimeError(f"{Path(argv[0]).name} exited {p.returncode}")
    return p.stdout


def read_state():
    try:
        value = json.loads((state_dir() / "latest.json").read_text())
        if (not isinstance(value, dict) or not isinstance(value.get("verified_at", 0), (int, float)) or
                not isinstance(value.get("parts", []), list)):
            return {}
        return value
    except (OSError, ValueError):
        return {}


def save(row):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = root / "latest.tmp"
    staged.write_text(json.dumps(row, sort_keys=True) + "\n")
    staged.replace(root / "latest.json")
    log = root / "history.jsonl"
    lines = log.read_text().splitlines()[-199:] if log.exists() else []
    log.write_text("\n".join(lines + [json.dumps(row, sort_keys=True)]) + "\n")
    return row


def version(binary):
    raw = command([str(binary), "--version"])
    match = SEMVER.search(raw)
    if not match or re.search(r"\d+\.\d+\.\d+[-+]", raw):
        raise RuntimeError("unrecognized or development Herdr version")
    return match[1]


def version_tuple(value):
    return tuple(map(int, value.split(".")))


def running_version(binary):
    row = json.loads(command([str(binary), "server", "status", "--json"]))
    value = row.get("version", "") if isinstance(row, dict) else ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise RuntimeError("running Herdr core version unreadable")
    return value


def inventory():
    """The vendor's native installs; fail visibly rather than overwrite an unrecognized installation."""
    parts = []
    for part, names in (("core", ("hc", "herdr-core")), ("app", ("herdr-app",))):
        binary = next((shutil.which(n, path=environment()["PATH"]) for n in names
                       if shutil.which(n, path=environment()["PATH"])), None)
        if binary:
            path = Path(binary).resolve()
            home = Path.home()
            if part == "core":
                native = path == home / ".local/bin/herdr-core" or path.is_relative_to(home / ".local/share/herdr-core")
            else:
                native = path.is_relative_to(home / "Applications/Herdr.app") or path.is_relative_to(home / ".local/share/herdr-app")
            parts.append(dict(part=part, binary=str(Path(binary)), version=version(binary),
                              method="hc update" if part == "core" else "vendor installer",
                              native=native))
            if part == "core":
                parts[-1]["running"] = running_version(binary)
    if shutil.which("herdr", path=environment()["PATH"]):
        raise RuntimeError("legacy herdr installed: migration required; not an hc release")
    return parts


def download(path):
    return command(["curl", "--proto", "=https", "--fail", "--silent", "--show-error", "--location",
                    "--max-time", "30", f"{RELEASES}/{path}"], timeout=40)


def latest(part):
    manifest = json.loads(download(f"{part}/latest.json"))
    if not isinstance(manifest, dict):
        raise RuntimeError("release manifest unreadable")
    value = manifest.get("version", "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", value) or not manifest.get("targets"):
        raise RuntimeError("release manifest is not a stable release")
    return value


def busy():
    """Unknown liveness is a hold. Only explicit stopped/done/idle local terminals are safe."""
    raw = json.loads(command(["hc", "ls", "--json"]))
    if not isinstance(raw, dict) or not isinstance(raw.get("terminals"), list):
        raise RuntimeError("Herdr terminal discovery unreadable")
    held = []
    for terminal in raw["terminals"]:
        if not isinstance(terminal, dict) or not isinstance(terminal.get("address"), str) or not terminal["address"]:
            raise RuntimeError("Herdr terminal identity unreadable")
        if "/" in terminal["address"]:
            continue  # another machine has its own maintenance pass
        if terminal.get("state") == "live" and terminal.get("agent"):
            held.append(terminal["address"])
            continue  # startup/done/idle agents still own live processes; the reaper ends finished workers
        if terminal.get("state") not in ("exited", "finished") and (
                terminal.get("state") != "live" or terminal.get("status") not in ("done", "idle")):
            held.append(terminal["address"])
    return held


def app_running():
    names = command(["ps", "-u", str(os.getuid()), "-o", "comm="])
    return any(Path(line.strip()).name in ("Herdr", "herdr-app") for line in names.splitlines())


@contextlib.contextmanager
def mutation_guard():
    """Managed launches take a shared admission lease through native liveness; swaps take exclusive."""
    with (state_dir() / "admission.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@contextlib.contextmanager
def launch_admission():
    """Serialize the final native start against both maintenance and a delivered quiet order."""
    import machine_allocator as alloc
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir() / "admission.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield not alloc.quiet_active(alloc.read_hold())


def admission_lease():
    """EOF from worker_launch releases the target's bounded native-start admission."""
    with launch_admission() as admitted:
        if not admitted:
            return 75
        print("ready", flush=True)
        if select.select([sys.stdin], [], [], 900)[0]:
            sys.stdin.read(1)
    return 0


@contextlib.contextmanager
def staged_core(want):
    """Use the vendor manifest/checksum/bundle rules, then its documented hc update --from swap."""
    manifest = json.loads(download(f"core/{want}/manifest.json"))
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x86_64"}.get(platform.machine())
    target = ("macos" if sys.platform == "darwin" else "linux") + "-" + str(arch)
    entry = manifest.get("targets", {}).get(target, {})
    url, checksum = entry.get("url", ""), entry.get("sha256", "")
    if manifest.get("version") != want or not url.startswith(RELEASES + "/core/") or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise RuntimeError("core release target unreadable")
    with tempfile.TemporaryDirectory(prefix="herdr-core-update-") as temp:
        root = Path(temp)
        archive = root / "core.tar.gz"
        command(["curl", "--proto", "=https", "--fail", "--silent", "--show-error", "--location",
                 "--max-time", "300", "--output", str(archive), url], timeout=310)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != checksum:
            raise RuntimeError("core release checksum mismatch")
        command(["tar", "-xzf", str(archive), "-C", str(root)])
        bundle = root / "Herdr Core.app"
        binary = bundle / "Contents/MacOS/herdr-core" if sys.platform == "darwin" else root / "herdr-core"
        if sys.platform == "darwin":
            command(["/usr/bin/codesign", "--verify", "--strict", "-R",
                     '=identifier "dev.herdr.core" and anchor apple generic and certificate leaf[subject.OU] = "2W9652Q7QR"',
                     str(bundle)])
        if version(binary) != want:
            raise RuntimeError("staged core version mismatch")
        yield binary


def update_app():
    # The vendor explicitly documents re-running this installer for standalone app upgrades.
    # It verifies the release checksum and (on macOS) the bundle signature. No curl | sh.
    installer = download("app/install.sh")
    with tempfile.TemporaryDirectory(prefix="herdr-update-") as temp:
        script = Path(temp) / "install.sh"
        script.write_text(installer)
        if busy() or app_running():
            return False
        command(["/bin/sh", str(script)], timeout=600)
    return True


def run(force=False):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "locked"}
        previous = read_state()
        now = time.time()
        if not force and previous.get("status") == "ok" and 0 <= now - previous.get("verified_at", 0) < DAY:
            return previous
        row = dict(at=now, first_checked_at=previous.get("first_checked_at", now), status="failed",
                   verified_at=previous.get("verified_at", 0), parts=[])
        try:
            row["parts"] = inventory()
            if not row["parts"]:
                raise RuntimeError("Herdr core not installed or not on maintenance PATH")
            for part in row["parts"]:
                part["latest"] = latest(part["part"])
                part["before"] = part["version"]
            pending = [p for p in row["parts"] if min(version_tuple(p["version"]),
                       version_tuple(p.get("running", p["version"]))) < version_tuple(p["latest"])]
            if any(not p["native"] for p in pending):
                raise RuntimeError("non-native Herdr installation: use its package manager")
            for part in pending:
                # Hold before downloading too: avoid wasting bandwidth on an already busy machine.
                held = busy()
                if held:
                    row.update(status="deferred", reason="local terminals busy", busy=held)
                    return save(row)
                stage = (staged_core(part["latest"]) if part["part"] == "core" and
                         version_tuple(part["version"]) < version_tuple(part["latest"]) else contextlib.nullcontext(None))
                with stage as candidate, mutation_guard() as admitted:
                    held = busy()
                    if not admitted or held:
                        row.update(status="deferred", reason="local terminals busy or worker admission in progress", busy=held)
                        return save(row)
                    if part["part"] == "core":
                        args = ["--from", str(candidate)] if candidate else ["--version", part["latest"]]
                        command([part["binary"], "update", *args], timeout=120)
                        part["running"] = running_version(part["binary"])
                        if version_tuple(part["running"]) < version_tuple(part["latest"]):
                            raise RuntimeError("running core still behind after update")
                    elif not update_app():
                        row.update(status="deferred", reason="desktop app open or terminals became busy")
                        return save(row)
                part["version"] = version(part["binary"])
                if version_tuple(part["version"]) < version_tuple(part["latest"]):
                    raise RuntimeError("Herdr version still behind after update")
            row.update(status="ok", verified_at=time.time())
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.TimeoutExpired) as exc:
            row.update(status="failed", reason=str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
        return save(row)


def scheduled():
    """An updater error cannot cancel cleanup or learning; its persisted failure remains observable."""
    if os.environ.get("AGENT_HERDR_UPDATE") == "off":
        return {"status": "disabled"}
    try:
        return run()
    except Exception as exc:
        return {"status": "failed", "reason": type(exc).__name__}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("run", "status", "inventory", "admission-lease"))
    ap.add_argument("--force", action="store_true", help="ignore daily cadence; never bypass worker safety")
    args = ap.parse_args()
    if args.command == "admission-lease":
        return admission_lease()
    result = inventory() if args.command == "inventory" else read_state() if args.command == "status" else run(args.force)
    print(json.dumps(result, sort_keys=True))
    return int(isinstance(result, dict) and result.get("status") == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
