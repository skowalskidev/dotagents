#!/usr/bin/env python3
"""Read-only macOS/Linux fleet snapshots, native history and a terminal status table.

No process arguments, environments, credentials or journal message text leave a probe.
Remote code is streamed over the existing authenticated Herdr route; nothing is installed.
"""
from __future__ import annotations
import argparse
import concurrent.futures
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE if (HERE / "host_platform.py").is_file() else Path.home() / ".agents/bin"))
import host_platform

GIB = 1024 ** 3
DAY = 86400
METRICS = ("cpu_percent", "ram_percent", "swap_percent", "disk_percent")
BLOCKS = "▁▂▃▄▅▆▇█"


def run(argv, timeout=8, env=None, diagnostics=None):
    try:
        call = subprocess.run
        if argv[:1] == ["hc"]:   # one door to every other machine
            import machine_allocator
            call = machine_allocator.run_hc
        p = call(argv, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        if diagnostics is not None and p.returncode:
            diagnostics['failure'] = ('sandbox-denied' if 'sandbox' in p.stderr.lower() else
                                      'permission-denied' if re.search('permission|access denied', p.stderr, re.I) else 'exit-%d' % p.returncode)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        if diagnostics is not None:
            diagnostics['failure'] = 'timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'unavailable'
        return -1, ""


def number(text):
    try:
        return float(text)
    except (ValueError, TypeError):
        return None


def herdr_update_status(now):
    """Read only bounded release metadata; the collector never starts an update or queries releases."""
    try:
        path = Path.home() / ".agents/state/herdr-update/latest.json"
        row = json.loads(path.read_text())
        if not isinstance(row, dict) or not isinstance(row.get("parts", []), list):
            raise ValueError("unreadable update metadata")
        verified = float(row.get("verified_at") or row.get("first_checked_at") or 0)
        return {"status": row["status"], "stale": not 0 <= now - verified <= 3 * DAY,
                "reason": row.get("reason", "") + (": " + ", ".join(map(str, row["busy"][:5])) if row.get("busy") else ""),
                "parts": [{k: p.get(k) for k in ("part", "version", "running", "latest")} for p in row.get("parts", [])]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "unknown", "stale": True, "reason": "no readable Herdr update record", "parts": []}


def percent(used, total):
    return round(100 * used / total, 1) if used is not None and total else None


def proc_kind(name):
    name = name.lower().rsplit("/", 1)[-1]
    if name in ("claude", "codex"):
        return "agents"
    if any(k in name for k in ("docker", "containerd", "com.docker")):
        return "containers"
    if any(k in name for k in ("deno", "gradle", "java", "xcodebuild", "clang", "ninja", "swift", "bazel")):
        return "builds"
    return "other"


def process_rows(text):
    """ps metadata only: pid, ppid, age seconds, RSS KiB, state, executable name."""
    rows = []
    for line in text.splitlines():
        fields = line.split(None, 5)
        if len(fields) != 6:
            continue
        try:
            pid, ppid, age, rss = map(int, fields[:4])
        except ValueError:
            continue
        name = fields[5].rsplit("/", 1)[-1]
        rows.append(dict(pid=pid, ppid=ppid, age_s=age, rss_mib=round(rss / 1024, 1),
                         zombie=fields[4].startswith("Z"), name=name, kind=proc_kind(name)))
    return rows


def terminal_rows(terms, details, procs, now):
    """Attach each process to its nearest terminal ancestor; done != safe to reap."""
    bypid = {p["pid"]: p for p in procs}
    roots, rows = {}, []
    for t in terms:
        if "/" in str(t.get("address")):
            continue
        info = details.get(t["address"], {})
        fg = info.get("foreground") or {}
        if fg.get("pid"):
            roots[fg["pid"]] = t["address"]
        state = t.get("status")
        age = max(0, now - float(info.get("status_ms") or now * 1000) / 1000)
        rows.append({"address": t["address"], "agent": t.get("agent"), "status": state,
                     "idle_s": int(age), "pid": fg.get("pid"),
                     "stale_candidate": state in ("done", "idle") and age >= 7200,
                     "status_ms": info.get("status_ms"),
                     "birth": process_birth(fg["pid"]) if fg.get("pid") and state in ("done", "idle") and age >= 7200 else None,
                     "metadata_available": bool(info)})
    for p in procs:
        cur, seen = p["pid"], set()
        while cur in bypid and cur not in seen:
            seen.add(cur)
            if cur in roots:
                p["terminal"] = roots[cur]
                break
            cur = bypid[cur]["ppid"]
        else:
            p["terminal"] = None
    return rows


def process_birth(pid):
    """Stable process identity only; argv/environment never leave the native probe."""
    if sys.platform.startswith('linux'):
        try:
            fields = Path('/proc/%d/stat' % pid).read_text().rpartition(')')[2].split()
            boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            return boot + ':' + fields[19]
        except (OSError, IndexError):
            return None
    rc, text = run(['ps', '-p', str(pid), '-o', 'lstart='])
    return text.strip() if rc == 0 and text.strip() else None


def zombie_identities(procs):
    bypid = {p['pid']: p for p in procs}
    rows = []
    for p in procs:
        if not p['zombie']:
            continue
        parent = bypid.get(p['ppid'], {})
        rows.append({k: p[k] for k in ('pid', 'ppid', 'name')})
        rows[-1].update(birth=process_birth(p['pid']), parent_birth=process_birth(p['ppid']),
                        parent_live=bool(parent and not parent['zombie']))
    return rows


def memory_kinds(procs):
    """Attribute per-session MCP/browser children to agents while keeping builds separate."""
    totals = {k: 0.0 for k in ('agents', 'builds', 'containers', 'other')}
    for p in procs:
        kind = p['kind']
        if p.get('terminal') and kind != 'builds':
            kind = 'agents'
        totals[kind] += p['rss_mib']
    return {k: round(v, 1) for k, v in totals.items()}


def journal_summary(text, since):
    """Retain only timestamps, unit names and fixed classifications, never MESSAGE."""
    rows, oom, latest, errors, seen = [], 0, None, 0, set()
    for line in text.splitlines():
        try:
            e = json.loads(line)
            ts = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
        except (ValueError, TypeError):
            continue
        msg = str(e.get("MESSAGE") or "")
        key = e.get("__CURSOR") or (ts, e.get("_SYSTEMD_USER_UNIT"), e.get("_SYSTEMD_UNIT"), msg)
        if key in seen:
            continue
        seen.add(key)
        kind = "kernel-oom" if re.search(r"(?:Out of memory: )?Killed process \d+", msg, re.I) else (
            "systemd-oom" if re.search(r"(?:result|failed with).*oom-kill|Killed .*memory pressure", msg, re.I) else None)
        if kind:
            latest = max(latest or 0, ts)
        if ts < since:
            continue
        if kind:
            oom += 1
        priority = str(e.get("PRIORITY") or "")
        if priority in ("0", "1", "2", "3"):
            errors += 1
        if kind or priority in ("0", "1", "2", "3"):
            unit = str(e.get("_SYSTEMD_USER_UNIT") or e.get("_SYSTEMD_UNIT") or "kernel")
            event = {"at": ts, "kind": kind or "journal-error", "unit": unit[:100]}
            if unit in ('networkd-dispatcher.service', 'kernel') and re.search(
                    r'Failed to get interface.*[\"\s](?:veth[\w.-]*|docker\d+|br-[a-f0-9]+).*No such device', msg, re.I):
                event['cause'] = 'virtual-interface-vanished'
            elif unit.startswith('getty@') and re.search(r'invalid.*login.*name|invalid.*character.*login', msg, re.I):
                event['cause'] = 'rejected-console-login'
            elif unit == 'networkd-dispatcher.service' and re.search(r'InvalidParameter|Invalid argument', msg, re.I):
                event['cause'] = 'network-query-invalid-parameter'
            rows.append(event)
    return {"new_oom_events": oom, "last_oom": latest, "journal_errors": errors,
            "events": rows[-100:], "bounded": True}


def linux_logs(since):
    # Read the last week for the last OOM timestamp, and the requested window for errors.
    common = ["journalctl", "--no-pager", "--quiet", "-o", "json", "--until", "@%d" % time.time()]
    rows, failures = [], []
    for scope in ([], ["--user"]):
        for args in (["--since", "@%d" % max(since - 7 * DAY, time.time() - 7 * DAY),
                      "--grep", "Killed process|oom-kill|memory pressure", "-n", "1000"],
                     ["--since", "@%d" % since, "-p", "err", "-n", "1000"]):
            rc, text = run(common + scope + args, 10)
            if rc == 1 and not text.strip() and '--grep' in args:
                # journalctl returns 1 for no grep matches. Prove this scope is
                # readable before treating that exit as an empty successful query.
                readable, _ = run(common + scope + ['--since', '@%d' % since, '-n', '1'], 10)
                if readable == 0:
                    rc = 0
            if rc:
                failures.append("user-journal" if scope else "system-journal")
            else:
                rows += text.splitlines()
                if len(text.splitlines()) >= 1000:
                    failures.append("journal-window-truncated")
    # Deduplicate errors/OOM returned by multiple queries and accessible user journals.
    result = journal_summary("\n".join(dict.fromkeys(rows)), since)
    result["unknown"] = sorted(set(failures))
    units = {}
    for scope in ([], ["--user"]):
        rc, text = run(["systemctl", *scope, "--failed", "--no-legend", "--plain", "--no-pager"])
        units["user" if scope else "system"] = [ln.split()[0] for ln in text.splitlines() if ln.strip()] if rc == 0 else None
    result["failed_units"] = units
    return result


def jetsam_summary(text):
    """Decode .ips header/body objects and keep only victim identity and fixed causes."""
    victims = []
    decoder = json.JSONDecoder()
    try:
        while text.strip():
            obj, end = decoder.raw_decode(text.lstrip())
            text = text.lstrip()[end:]
            for proc in obj.get('processes', []):
                if not proc.get('reason'):
                    continue
                reason = proc['reason'] if proc['reason'] in ('per-process-limit', 'vm-pageshortage', 'highwater', 'compressor-thrashing') else 'unknown'
                victims.append({'name': str(proc.get('name') or 'unknown')[:100],
                                'pid': proc.get('pid'), 'reason': reason})
    except (ValueError, TypeError, AttributeError):
        return {'scope': 'unknown', 'victims': []}
    scope = ('per-process-limit' if victims and all(p['reason'] == 'per-process-limit' for p in victims) else
             'system-pressure' if any(p['reason'] in ('vm-pageshortage', 'compressor-thrashing') for p in victims) else 'unknown')
    return {'scope': scope, 'victims': victims}


def mac_logs(since):
    events = []
    unknown = []
    for root in (Path("/Library/Logs/DiagnosticReports"), Path.home() / "Library/Logs/DiagnosticReports"):
        try:
            for p in root.glob("*Jetsam*"):
                at = p.stat().st_mtime
                if at >= since:
                    # Report existence/date, not a fabricated system-wide OOM cause.
                    try:
                        detail = jetsam_summary(p.read_text())
                    except (OSError, UnicodeError):
                        detail = {'scope': 'unknown', 'victims': []}
                    events.append({"at": at, "kind": "jetsam-report", **detail})
        except OSError:
            unknown.append("diagnostic-reports")
    start = dt.datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M:%S")
    end = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    diagnostic = {}
    rc, text = run(["/usr/bin/log", "show", "--style", "json", "--start", start,
                    "--end", end, "--predicate", 'messageType == fault OR messageType == error'], 10,
                   diagnostics=diagnostic)
    count = None
    if rc == 0:
        try:
            count = len(json.loads(text))
        except ValueError:
            unknown.append("unified-log-format")
    else:
        unknown.append("unified-log-" + diagnostic.get('failure', 'unavailable'))
    return {"new_oom_events": None, "jetsam_reports": len(events), "last_oom": None,
            "last_jetsam": max((e["at"] for e in events), default=None), "journal_errors": count,
            "events": sorted(events, key=lambda x: x["at"])[-100:], "unknown": unknown,
            "note": "Jetsam can be a per-process limit, not system-wide exhaustion; inspect before attributing cause."}


def sar_rows(text, date, total_gib):
    """LC_ALL=C S_TIME_FORMAT=ISO sar output; use kbavail for the same RAM definition as the live probe."""
    header, rows, previous = [], [], None
    current_date, last_clock = date, None
    for line in text.splitlines():
        parts = line.split()
        if not parts or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", parts[0]):
            continue
        clock = dt.time.fromisoformat(parts[0])
        seconds = clock.hour * 3600 + clock.minute * 60 + clock.second
        # A sysstat day file ends with the next day's midnight sample. It is real measured
        # coverage, not a gap or an idle interval; preserve its date across file rotation.
        if last_clock is not None and last_clock - seconds > 12 * 3600:
            current_date += dt.timedelta(days=1)
        last_clock = seconds
        stamp = dt.datetime.combine(current_date, clock).astimezone().timestamp()
        if "LINUX" in parts and "RESTART" in parts:
            previous = None
            continue
        if any(k in parts for k in ("%idle", "kbmemused", "kbswpused", "MBfsused")):
            header = parts[1:]
            if "%idle" in header:
                previous = stamp
            continue
        if not header or len(parts[1:]) != len(header):
            continue
        data = dict(zip(header, parts[1:]))
        row = {"at": stamp}
        if "%idle" in data and data.get("CPU") == "all":
            row["cpu_percent"] = 100 - float(data["%idle"])
            if "%steal" in data and "%iowait" in data:
                row["cpu_busy_percent"] = max(0.0, row["cpu_percent"] - float(data["%steal"]) - float(data["%iowait"]))
                row["steal_percent"] = float(data["%steal"])
                if previous is not None and previous < stamp:
                    row["start_at"] = previous
                previous = stamp
        if "kbavail" in data and total_gib:
            row["ram_percent"] = percent(total_gib - float(data["kbavail"]) / 1024 ** 2, total_gib)
        elif "%memused" in data:
            # A different definition must not silently populate the same series.
            continue
        if "%swpused" in data:
            row["swap_percent"] = float(data["%swpused"])
        if "%fsused" in data and data.get("FILESYSTEM") == "/":
            row["disk_percent"] = float(data["%fsused"])
        if len(row) > 1:
            rows.append(row)
    return rows


def native_history(now, total_gib, cpu_only=False):
    out = []
    if sys.platform.startswith("linux") and shutil.which("sar"):
        env = dict(os.environ, LC_ALL="C", S_TIME_FORMAT="ISO", S_COLORS="never")
        for offset in (1, 0):
            date = dt.datetime.fromtimestamp(now - offset * DAY).date()
            for base in (Path("/var/log/sysstat"), Path("/var/log/sa")):
                path = base / ("sa%02d" % date.day)
                if not path.is_file():
                    continue
                for flag in (("-u",) if cpu_only else ("-u", "-r", "-S", "-F")):
                    rc, text = run(["sar", flag, "-f", str(path)], 5, env)
                    if rc == 0:
                        out += sar_rows(text, date, total_gib)
                break
    return [dict(r, source="sysstat") for r in out if now - DAY <= r["at"] <= now]


def auth_status():
    # Reuse the native subscription checks; print no credential file or keychain contents.
    import agent_runtime
    env = agent_runtime.subscription_environment()
    alerts = agent_runtime.subscription_alerts(env=env, machine=socket.gethostname())
    rc, text = run(["claude", "auth", "status"], 8, env)
    try:
        data = json.loads(text) if rc == 0 else {}
    except ValueError:
        data = {}
    return {"alerts": alerts, "claude_account": data.get("email") or "unknown",
            "codex_account": "unknown (native login status exposes the login method)",
            "codex_home": str(agent_runtime.subscription_home())}


def network_counters():
    """Aggregate non-loopback counters. Interface names/addresses are not emitted."""
    try:
        rows = Path("/proc/net/dev").read_text().splitlines()[2:]
        pairs = [ln.split(":", 1) for ln in rows if ":" in ln and ln.split(":", 1)[0].strip() != "lo"]
        return [sum(int(v.split()[i]) for _, v in pairs) for i in (0, 8)]
    except (OSError, ValueError, IndexError):
        return None


def raw_load():
    """Reuse native samples without the allocator's persisted conservative smoothing."""
    linux = sys.platform.startswith('linux')
    if linux:
        steal, idle, swap = host_platform._linux_cpu()
    else:
        idle, swap = host_platform._mac_cpu()
        steal = None
    average = host_platform.linux_cpu_average() if linux else {}
    average.pop('cpu_history', None)
    return {**average, 'cpu_idle_percent': average.get('cpu_average_idle_percent', idle), 'cpu_idle_raw_percent': idle, 'steal_percent': average.get('cpu_average_steal_percent', steal),
            'swap_io_mib_s': swap, 'psi_cpu_some10': host_platform._psi_10('cpu'),
            'psi_memory_some10': host_platform._psi_10('memory')}


def network_rate(before, after, seconds):
    if before is None or after is None or seconds <= 0 or any(b > a for b, a in zip(before, after)):
        return {"rx_mib_s": None, "tx_mib_s": None, "iowait_percent": None}
    return dict(zip(("rx_mib_s", "tx_mib_s"), [round((a - b) / seconds / 1024 ** 2, 3)
                                              for a, b in zip(after, before)]), iowait_percent=None)


def storage_metadata():
    # Read the daemon only if its Unix socket already exists; no Docker startup,
    # prune, recursive cache walk or heavyweight du on a pressured box.
    socket_path = Path(os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").removeprefix("unix://"))
    if not socket_path.exists():
        return {"docker": "not running or nonlocal socket", "build_caches": "reaper owns cache classification"}
    rc, text = run(["docker", "system", "df", "--format", "{{json .}}"], 5)
    if rc:
        return {"docker": "unavailable", "build_caches": "unknown"}
    out = []
    for ln in text.splitlines():
        try:
            row = json.loads(ln)
            out.append({k: row.get(k) for k in ("Type", "Size", "Reclaimable", "TotalCount", "Active")})
        except ValueError:
            pass
    return {"docker": out, "build_caches": "Docker Build Cache above; other cache cleanup stays with reaper"}


def mark_agent_foregrounds(details, procs):
    """Only native foreground PID ownership identifies a version-named agent executable."""
    foreground = {int((d.get('foreground') or {}).get('pid') or 0) for d in details.values()}
    raw = sum(p['kind'] == 'agents' for p in procs)
    for proc in procs:
        if proc['pid'] in foreground:
            proc['kind'] = 'agents'
    return raw


def docker_firewall_state(now=None):
    """(state, public binds) of the DOCKER-USER host rule on a Docker box, read from the hourly reaper tick's
    record (bin/session-reaper.py docker_firewall; references/remote-machine-setup.md § 7 row 7d). State is
    None without Docker; 'active' when the tick found or applied the rule; its rule word when it could not;
    'unknown' when the record is missing or older than 2 hours. Read-only; no root."""
    if not (shutil.which("docker") or Path("/usr/bin/docker").exists()):
        return None, None
    state = Path(os.environ.get("AGENT_SESSION_REAPER_STATE") or Path.home() / ".agents/state/session-reaper")
    try:
        rec = json.loads((state / "docker-firewall.json").read_text())
    except (OSError, ValueError):
        return "unknown", None
    binds = len(rec.get("public_binds") or [])
    if (now or time.time()) - float(rec.get("at") or 0) > 2 * 3600:
        return "unknown", binds
    return ("active" if rec.get("rule") in ("present", "applied") else rec.get("rule") or "unknown"), binds


def snapshot(since):
    now = time.time()
    counters, counter_at = network_counters(), time.monotonic()
    load = raw_load()
    linux = sys.platform.startswith("linux")
    raw_idle = load.get('cpu_average_idle_percent', load['cpu_idle_raw_percent'])
    if hasattr(host_platform, "memory_capacity"):
        memory = host_platform.memory_capacity()
    elif linux:
        info = host_platform._meminfo()
        memory = {"ram_gib": host_platform._gib(info.get("MemTotal")),
                  "mem_available_gib": host_platform._gib(info.get("MemAvailable")),
                  "swap_total_gib": info.get("SwapTotal", 0) / 1024 ** 3,
                  "swap_free_gib": info.get("SwapFree", 0) / 1024 ** 3}
    else:
        memory = {"ram_gib": host_platform.hardware()["ram_gib"], "mem_available_gib": None}
        rc, vm = run(["/usr/bin/vm_stat"])
        page = re.search(r"page size of (\d+) bytes", vm)
        values = dict(re.findall(r"^Pages (free|inactive|speculative):\s+(\d+)\.", vm, re.M))
        if rc == 0 and page:
            memory["mem_available_gib"] = sum(map(int, values.values())) * int(page[1]) / GIB
        rc, swap = run(["/usr/sbin/sysctl", "-n", "vm.swapusage"])
        values = {k: float(v) / 1024 for k, v in re.findall(r"(total|free) = ([0-9.]+)M", swap)}
        memory.update(swap_total_gib=values.get("total"), swap_free_gib=values.get("free"))
        rc, pressure = run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
        memory["memory_pressure_level"] = int(pressure.strip()) if rc == 0 and pressure.strip().isdigit() else None
    total, available = memory.get("ram_gib"), memory.get("mem_available_gib")
    used = max(0, total - available) if total is not None and available is not None else None
    disk = shutil.disk_usage(str(Path.home()))
    fs = os.statvfs(str(Path.home()))
    rc, text = run(["ps", "-A", "-o", "pid=,ppid=,etimes=,rss=,stat=,comm="])
    if rc and not linux:
        # macOS lacks etimes. Convert elapsed [[dd-]hh:]mm:ss without argv.
        rc, text = run(["ps", "-A", "-o", "pid=,ppid=,etime=,rss=,stat=,comm="])
        lines = []
        for ln in text.splitlines():
            f = ln.split(None, 5)
            if len(f) != 6:
                continue
            day, _, clock = f[2].rpartition("-")
            vals = list(map(int, clock.split(":")))
            secs = int(day or 0) * DAY + sum(v * 60 ** i for i, v in enumerate(reversed(vals)))
            f[2] = str(secs)
            lines.append(" ".join(f))
        text = "\n".join(lines)
    procs = process_rows(text)
    processes_available = rc == 0
    rc, raw = run(["hc", "ls", "--json"])
    herdr_available = False
    try:
        listing = json.loads(raw) if rc == 0 else {}
        terms = listing.get('terminals') if isinstance(listing, dict) else None
        herdr_available = isinstance(terms, list)
        terms = terms if herdr_available else []
    except ValueError:
        terms = []
    details = {}
    def detail(t):
        import machine_allocator
        if t["address"].rpartition("/")[0] in machine_allocator.left_alone():
            return t["address"], {}
        code, raw = run(["hc", "get", t["address"], "--json"], 3)
        try:
            return t["address"], json.loads(raw) if code == 0 else {}
        except ValueError:
            return t["address"], {}
    local = [t for t in terms if "/" not in t.get("address", "") and t.get("agent") in ("claude-code", "codex")]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        details = dict(pool.map(detail, local))
    terminals = terminal_rows(local, details, procs, now)
    # Attribute only proven native foreground PIDs, never generic MainThread build children.
    raw_agents = mark_agent_foregrounds(details, procs) if processes_available else None
    totals = memory_kinds(procs)
    if linux:
        uptime = number(Path("/proc/uptime").read_text().split()[0])
    else:
        rc, boot = run(["/usr/sbin/sysctl", "-n", "kern.boottime"])
        match = re.search(r"sec = (\d+)", boot)
        uptime = now - int(match[1]) if match else None
    swap_total, swap_free = memory.get("swap_total_gib"), memory.get("swap_free_gib")
    swap_used = swap_total - swap_free if swap_total is not None and swap_free is not None else None
    firewall, public_binds = docker_firewall_state(now) if linux else (None, None)
    row = dict(at=now, host=socket.gethostname(), os="linux" if linux else "macos", since=since, cores=os.cpu_count() or 1,
               cpu_instant_percent=100-load["cpu_idle_raw_percent"] if load["cpu_idle_raw_percent"] is not None else None,
               cpu_average_source=load.get("cpu_average_source", "native macOS sample"),
               cpu_average_window_s=load.get("cpu_average_window_s"), cpu_average_at=load.get("cpu_average_at"),
               cpu_percent=round(100 - raw_idle, 1) if raw_idle is not None else None,
               load=list(os.getloadavg()), ram_used_gib=used, ram_total_gib=total, ram_percent=percent(used, total),
               ram_definition="total minus MemAvailable (Linux) or free+inactive+speculative pages (macOS)",
               swap_used_gib=swap_used, swap_total_gib=swap_total, swap_percent=percent(swap_used, swap_total),
               disk_used_gib=disk.used / GIB, disk_total_gib=disk.total / GIB,
               disk_percent=percent(disk.used, disk.total), inode_percent=percent(fs.f_files - fs.f_favail, fs.f_files),
               uptime_s=uptime, memory=memory, load_probe=load, process_rss_mib=totals,
               agent_processes=raw_agents,
               agent_sessions=host_platform.managed_agent_count(local) if herdr_available else None,
               agent_count_source='Herdr native sessions' if herdr_available else 'unavailable',
               zombies=sum(p["zombie"] for p in procs) if processes_available else None,
               simulators=sum(p.get("name") == "launchd_sim" for p in procs) if processes_available and not linux else None,
               processes_available=processes_available, zombie_processes=zombie_identities(procs),
               stale_candidates=sum(t["stale_candidate"] for t in terminals), terminals=terminals,
               top_processes=sorted(procs, key=lambda p: -p["rss_mib"])[:20],
               logs=linux_logs(since) if linux else mac_logs(since), auth=auth_status(),
               history=native_history(now, total), herdr_available=herdr_available,
               herdr_update=herdr_update_status(now),
               docker_firewall=firewall, docker_public_binds=public_binds,
               io_network=network_rate(counters, network_counters(), time.monotonic() - counter_at),
               storage_metadata=storage_metadata())
    return row


def state_dir():
    return Path(os.environ.get("AGENT_MACHINE_HEALTH_STATE") or Path.home() / ".agents/state/machine-health")


def why_silent(name, why, run=subprocess.run):
    """What is seen when Herdr gets no answer from a machine: whether ssh does. A file on Herdr's one connection can do that, a slow way there too."""
    import machine_allocator
    try:
        answers = run(machine_allocator.ssh_argv(name) + ["true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        answers = False
    return "it answers ssh, Herdr's line to it doesn't: wait, start nothing twice" if answers else why


def fleet(previous=None):
    previous = previous or {}
    rc, text = run(["hc", "machine", "ls", "--json"])
    if rc:
        machines, error = [], "Herdr machine discovery unavailable"
    else:
        try:
            machines, error = json.loads(text)["machines"], None
        except (ValueError, KeyError):
            machines, error = [], "Herdr machine discovery unreadable"
    now = time.time()
    import machine_allocator
    out_of_bounds = machine_allocator.left_alone()
    tasks = [("local", None)] + [(m["name"], m) for m in machines if m["name"] not in out_of_bounds]
    source = Path(__file__).read_text()
    def probe(item):
        name, machine = item
        since = float((previous.get(name) or {}).get("at") or now - DAY)
        try:
            if machine is None:
                row = snapshot(since)
            else:
                cmd = ["hc", "exec", "--on", name, "--timeout", "90", "-i", "python3", "-", "--probe", "--since", str(since)]
                p = machine_allocator.run_hc(cmd, input=source, capture_output=True, text=True, timeout=95)
                row = json.loads(p.stdout) if p.returncode == 0 else {"unknown": why_silent(name, "remote probe failed")}
            return name, dict(row, machine=name)
        except (OSError, ValueError, subprocess.TimeoutExpired, KeyError) as exc:
            why = "probe failed: " + type(exc).__name__
            return name, {"machine": name, "unknown": why_silent(name, why) if machine and isinstance(exc, subprocess.TimeoutExpired) else why}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        rows = dict(pool.map(probe, tasks))
    for m in machines:
        if m["name"] in out_of_bounds:
            rows[m["name"]] = {"machine": m["name"], "left_alone": True, "unknown": out_of_bounds[m["name"]] + ", not measured"}
    if error:
        rows["discovery"] = {"machine": "discovery", "unknown": error}
    return rows


def sparkline(samples, metric, now, width=24):
    """Hourly maxima on a fixed 0-100 scale; missing hours stay dots, not invented zeros."""
    buckets = [None] * width
    for row in samples:
        if row.get(metric) is None:
            continue
        age = now - float(row["at"])
        index = width - 1 - int(age // (DAY / width))
        if 0 <= index < width and age >= 0:
            v = max(0, min(100, row[metric]))
            buckets[index] = max(v, buckets[index] or 0)
    return "".join("·" if v is None else BLOCKS[min(7, int(v * 7 / 100))] for v in buckets)


def fmt(value, suffix="", digits=1):
    return "?" if value is None else ("%.*f" % (digits, value)) + suffix


def render(rows, samples=None):
    samples = samples or []
    columns = ["Machine", "CPU % avg/instant", "Load 1/5/15 (vCPU)", "RAM GiB", "Swap GiB", "Disk GiB (%)", "A/B/C RSS GiB", "Agents/stale", "Up h", "Last OOM (UTC)"]
    body = []
    for name, r in rows.items():
        if r.get("unknown"):
            body.append([name, r["unknown"], *["?"] * 8])
            continue
        totals = r["process_rss_mib"]
        stamp = (r.get("logs") or {}).get("last_oom")
        jetsam = (r.get("logs") or {}).get("last_jetsam")
        body.append([name, fmt(r.get("cpu_percent")) + "/" + fmt(r.get("cpu_instant_percent")),
                     "/".join(fmt(x) for x in r["load"]) + " (" + str(r.get("cores", "?")) + ")",
                     fmt(r.get("ram_used_gib")) + "/" + fmt(r.get("ram_total_gib")),
                     fmt(r.get("swap_used_gib")) + "/" + fmt(r.get("swap_total_gib")),
                     fmt(r.get("disk_used_gib"), digits=0) + "/" + fmt(r.get("disk_total_gib"), digits=0) + " (" + fmt(r.get("disk_percent"), "%") + ")",
                     "/".join(fmt(totals.get(k, 0) / 1024 if r.get('processes_available', True) else None)
                              for k in ("agents", "builds", "containers")),
                     str(r.get('agent_sessions') if r.get('agent_sessions') is not None else '?') + "/" + str(r["stale_candidates"]),
                     fmt(r.get("uptime_s") / 3600 if r.get("uptime_s") is not None else None),
                     dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime("%m-%d %H:%M") if stamp else ("Jetsam " + dt.datetime.fromtimestamp(jetsam, dt.timezone.utc).strftime("%m-%d %H:%M") if jetsam else "unknown/none in 7d")])
    widths = [max(len(str(row[i])) for row in [columns, *body]) for i in range(len(columns))]
    line = lambda row: " | ".join(str(v).ljust(widths[i]) for i, v in enumerate(row))
    out = [line(columns), "-+-".join("-" * w for w in widths), *map(line, body),
           "A/B/C = agents/builds/containers; RSS sums may include shared pages. Stale = idle >=2h, not permission to kill.",
           "RAM used = total minus reclaimable/available. ? = unmeasured. 24h bars = hourly maxima, 0-100%; · = missing."]
    for name, r in rows.items():
        if r.get("unknown"):
            continue
        measured_at = dt.datetime.fromtimestamp(r['cpu_average_at'], dt.timezone.utc).strftime('%H:%M:%S UTC') if r.get('cpu_average_at') else 'time unknown'
        out.append(f"{name} CPU headline: {r.get('cpu_average_source', 'unknown window')} {r.get('cpu_average_window_s', '?')}s at {measured_at}; instant is diagnostic, not the headline.")

        out.append(f"{name} agents: {r.get('agent_count_source', 'unavailable')}; raw executable-name lower bound={r.get('agent_processes', '?')}.")
        history = [s for s in samples if s.get("machine") == name] + r.get("history", []) + [r]
        out.append(name + "  " + "  ".join(m.replace("_percent", "").upper() + " " + sparkline(history, m, r["at"]) for m in METRICS))
        out.append("  inodes=" + fmt(r.get("inode_percent"), "%") + " zombies=" + str(r.get("zombies")) +
                   " failed units=" + str(r["logs"].get("failed_units", "n/a")) +
                   " log unknown=" + str(r["logs"].get("unknown", [])))
        if r.get("simulators"):  # its first minutes push the load over 15 per core (25 Dec 2026)
            out.append("  started simulators=" + str(r["simulators"]) + ": a high load beside this is theirs, not a stuck job")
        io = r.get('io_network', {})
        out.append('  network RX/TX MiB/s=' + fmt(io.get('rx_mib_s'), digits=3) + '/' +
                   fmt(io.get('tx_mib_s'), digits=3) + ' I/O wait=' + fmt(io.get('iowait_percent'), '%') +
                   ' Docker/cache metadata: --json storage_metadata')
        update = r.get('herdr_update', {})
        versions = ', '.join(str(p.get('part')) + ' ' + str(p.get('version')) + '/' + str(p.get('latest'))
                             + (' running=' + str(p['running']) if p.get('running') else '')
                             for p in update.get('parts', []))
        out.append('  Herdr update=' + str(update.get('status', 'unknown')) +
                   (' STALE' if update.get('stale', True) else '') + ' ' + versions +
                   ('; ' + update['reason'] if update.get('reason') else ''))
    return "\n".join(out)


def load_history():
    try:
        return [json.loads(x) for x in (state_dir() / "samples.jsonl").read_text().splitlines()]
    except (OSError, ValueError):
        return []


def save(rows):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "history.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load_history()
        now = time.time()
        for row in rows.values():
            if row.get("unknown"):
                continue
            old += [dict(s, machine=row["machine"]) for s in row.get("history", [])]
            sample = {k: row.get(k) for k in ("at", "machine", *METRICS)}
            load, cores = row.get("load") or [None], row.get("cores")
            if isinstance(load[0], (int, float)) and cores:
                sample["load_per_vcpu"] = round(load[0] / cores, 3)  # bin/usage_history.py reads it
            old.append(sample)
        unique = {(r["machine"], r["at"], tuple(r.get(m) for m in METRICS)): r
                  for r in old if r.get("at", 0) >= now - 7 * DAY}
        data = "".join(json.dumps(r) + "\n" for r in sorted(unique.values(), key=lambda r: r["at"]))
        atomic_json(root / "latest.json", rows)
        try:
            events = json.loads((root / "events.json").read_text())
        except (OSError, ValueError):
            events = []
        for row in rows.values():
            events += [dict(e, machine=row["machine"]) for e in row.get("logs", {}).get("events", [])]
        events = {json.dumps(e, sort_keys=True): e for e in events if e.get("at", 0) >= now - 30 * DAY}
        atomic_json(root / "events.json", list(events.values())[-10000:])
        temp = root / "samples.tmp"
        temp.write_text(data)
        temp.chmod(0o600)
        temp.replace(root / "samples.jsonl")


def atomic_json(path, value):
    # Same-directory exclusive temp plus replace; no secret values are ever stored.
    import tempfile
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--since", type=float, default=time.time() - DAY)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--cached", action="store_true")
    a = ap.parse_args(argv)
    if a.probe:
        print(json.dumps(snapshot(a.since)))
        return 0
    try:
        previous = json.loads((state_dir() / "latest.json").read_text())
    except (OSError, ValueError):
        previous = {}
    rows = previous if a.cached else fleet(previous)
    history = load_history()
    if not a.no_save and not a.cached:
        save(rows)
    print(json.dumps(rows, indent=1) if a.json else render(rows, history))
    return 1 if any(r.get("unknown") for r in rows.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
