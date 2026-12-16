#!/usr/bin/env python3
"""PreToolUse (Write/Edit/MultiEdit, Bash): ask for the mainstream option at the moment an agent is about to
write a new utility, add a dependency or start a heavy test/build run, instead of finding a tool's limits by
failing (rules/engineering-standards.md § Choose mainstream; references/code-best-practices.md § Mainstream first).

  1. New utility in the config repo: a Write that CREATES a script under bin/, hooks/ or scripts/ of ~/.agents
     (worktrees included) is denied until the file carries a structured `mainstream:` JSON receipt naming the maintained mainstream
     option and selected solution, primary adoption and maintenance evidence, and a verified material gap for a departure.
     Niche or unmaintained selections are refused, including departures. Existing files remain untouched. Tests (*.test.*, *_test.*, test_*) pass.
  2. New utility in any other repo: the same question as a non-blocking note (team code takes no marker line).
  3. New dependency: an edit that adds a name to package.json, deno.json, pubspec.yaml, Brewfile, requirements*.txt or
     pyproject.toml, or a Bash `flutter|dart pub add`, or a Bash `npm|pnpm|yarn|bun add/install <pkg>`, `deno add`, `pip install <pkg>`,
     `uv add`, `brew install`, `cargo add`, `go get`, gets a non-blocking note naming the added packages.
  4. Heavy run: the first `playwright test`, `jest`, `vitest`, `pytest`, `xcodebuild test`, `cargo test|build`
     of a session with no worker cap on the command gets one note: size workers to the box from the tool's
     documented per-worker needs (references/testing-strategy.md § Resource preflight).
  5. Dropped dependency: an edit that removes a name from one of those manifests, or a Bash `npm|pnpm|yarn|bun
     remove|uninstall`, `flutter|dart pub remove`, `pip uninstall`, `uv remove`, `cargo remove`, gets a note: a
     blocker on a proven package is resolved (constraint bump, supported version, override, upstream fix) and a
     feature gap gets a thin extension beside it, before our own code replaces it (the fix for a health-data
     package swapped for a hand-written native bridge over a version-pin clash a one-line bump would clear).

Notes go through hookSpecificOutput.additionalContext (code.claude.com/docs/en/hooks, "Add context for Claude").
Fails open on a malformed payload or any error.

mainstream: Claude Code's own PreToolUse hook API is the facility (https://code.claude.com/docs/en/hooks); no
package checks "was the mainstream option considered", so this stays a 1-file stdlib hook.
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from urllib.parse import unquote, urlsplit
import os
import re
import sys
import subprocess
import tempfile
from pathlib import Path

GUIDE = "references/code-best-practices.md § Mainstream first"
# Official backing is an identity claim, not an arbitrary nonempty string. Other packages use
# source-linked repository/registry adoption research; this is not a network attestation service.
OFFICIAL = {
    'python': ({'python stdlib','python standard library','python standard library and existing native ci'},
               {'python software foundation','python software foundation and platform owners'}, {'python.org','www.python.org','docs.python.org'}),
    'git': ({'git'}, {'git project'}, {'git-scm.com','www.git-scm.com'}),
    'openai': ({'openai realtime api','gpt-realtime'}, {'openai'},
               {'openai.com','developers.openai.com','platform.openai.com'}),
    'github': ({'github actions','github checks'}, {'github'}, {'docs.github.com','github.com'}),
}
UTILITY = re.compile(r"/(?:bin|hooks|scripts)/[^/]+$")
CODE_EXT = {"", ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb"}
CONFIG_REPO = re.compile(r"/\.agents/")
MARKER = re.compile(r"(?im)^[\s#/*\"'-]*mainstream:\s*(.+)$")


def primary_link(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == 'https' and bool(url.hostname) and not (url.username or url.password or url.query or url.fragment)
    except ValueError:
        return False


def option_errors(proof, today, option=''):
    if not isinstance(proof, dict):
        return ['selected option needs adoption and maintenance evidence']
    errors = []
    if not isinstance(option,str) or not option.strip():
        return ['selected option needs a concrete identity']
    adoption, maintenance = proof.get('adoption'), proof.get('maintenance')
    if not isinstance(adoption, dict) or not primary_link(adoption.get('source')):
        errors.append('adoption needs a primary HTTPS source')
    else:
        kind, value = adoption.get('kind'), adoption.get('value')
        eligible = False
        if kind == 'official':
            eligible = any(option.lower() in names and isinstance(value,str) and value.lower() in owners
                           and urlsplit(adoption['source']).hostname in hosts
                           and isinstance(maintenance,dict) and primary_link(maintenance.get('source'))
                           and urlsplit(maintenance['source']).hostname in hosts
                           for names,owners,hosts in OFFICIAL.values())
        elif isinstance(value, (int,float)) and not isinstance(value,bool) and math.isfinite(value):
            link=urlsplit(adoption['source'])
            repo=link.path.strip('/').split('/')
            if link.hostname=='api.github.com' and repo[:1]==['repos']:
                repo=repo[1:]
            canonical=(len(repo)==2 and all(re.fullmatch(r'[A-Za-z0-9_.-]+',part) and part not in ('.','..') for part in repo)
                       and (link.hostname=='github.com' or link.hostname=='api.github.com' and link.path.startswith('/repos/')))
            identity=(canonical and
                      (option.lower()==repo[-1].lower() or option.lower().removeprefix('github.com/').removeprefix('@')=='/'.join(repo[-2:]).lower()))
            package_link=urlsplit(proof.get('package_source',''))
            package_identity=(package_link.hostname in ('www.npmjs.com','npmjs.com','pypi.org','pkg.go.dev','crates.io','rubygems.org') and
                              package_link.path.rstrip('/').endswith('/'+option))
            # Package/repository aliases require both primary identities in the research receipt;
            # the independent source review verifies the registry's repository binding.
            identity=identity or (canonical and package_identity)
            registry=(link.hostname in ('www.npmjs.com','npmjs.com','pypi.org') and
                      link.path.rstrip('/').endswith('/'+option))
            maintenance_link=urlsplit(maintenance.get('source','')) if isinstance(maintenance,dict) else urlsplit('')
            source_path=unquote(link.path).rstrip('/')
            release_path=unquote(maintenance_link.path).rstrip('/')
            linked=(maintenance_link.hostname==link.hostname and bool(source_path) and
                    not any(part in ('.','..') for part in (source_path+'/'+release_path).split('/')) and
                    (release_path==source_path or release_path.startswith(source_path+'/')))
            eligible = (kind == 'stars' and value >= 1000 or kind == 'downloads' and value >= 1000000 and
                        adoption.get('period') in ('npm-weekly','pypi-monthly')) and (identity if kind=='stars' else registry) and linked
        if not eligible:
            errors.append('niche option refused: require official/OS backing, 1000 stars or 1M registry downloads')
    try:
        checked = date.fromisoformat(maintenance.get('at', ''))
        maintained = today-timedelta(days=365) <= checked <= today and primary_link(maintenance.get('source'))
        maintained = maintained and isinstance(maintenance.get('event'),str) and bool(maintenance['event'].strip())
    except (AttributeError, TypeError, ValueError):
        maintained = False
    if not maintained:
        errors.append('unmaintained or unknown option refused: cite maintenance within 365 days')
    return errors


def owner_document(link, record):
    """Tie a capability citation to the primary identity already checked for this option."""
    if not isinstance(link,str) or not primary_link(link.split('#',1)[0]):
        return False
    target=urlsplit(link)
    if not target.path.strip('/') or any(part in ('.','..') for part in unquote(target.path).split('/')):
        return False
    option=record['option'].lower()
    for names,_,hosts in OFFICIAL.values():
        if option in names and target.hostname in hosts:
            return target.hostname!='github.com' or target.path.startswith(('/github/','/actions/'))
    for field in ('adoption','maintenance'):
        evidence=record.get(field)
        if not isinstance(evidence,dict) or not primary_link(evidence.get('source')):
            continue
        origin=urlsplit(evidence['source'])
        if target.hostname!=origin.hostname:
            continue
        # Multi-tenant registries and repositories establish ownership only below the
        # selected project's path, not merely on the same public hosting service.
        path=origin.path.rstrip('/')
        if path and (target.path==path or target.path.startswith(path+'/')):
            return True
    return False


def decision_errors(record,today):
    decision=record.get('decision')
    departure=record['selected']!=record['option']
    if decision is None and not departure:
        return []
    kinds=('reuse','extend','alternative','custom','unavailable')
    if not isinstance(decision,dict) or decision.get('kind') not in kinds:
        return ['record a structured mainstream decision for this selection']
    replacement=decision['kind'] in ('alternative','custom')
    rejection=replacement or decision['kind']=='unavailable'
    if decision['kind']!='unavailable' and replacement!=departure:
        return ['decision kind and selected implementation basis disagree']
    rows=decision.get('capabilities',[])
    trigger=decision.get('underperformance')
    if not rejection and rows==[] and trigger is None:
        return []
    errors=[]
    def filled(mapping,*keys):
        return isinstance(mapping,dict) and all(isinstance(mapping.get(k),str) and mapping[k].strip() for k in keys)
    try:
        decided=date.fromisoformat(decision['decided_at'])
        if not today-timedelta(days=1)<=decided<=today:
            raise ValueError()
        if trigger is not None and (not filled(trigger,'source','outcome')
                                    or date.fromisoformat(trigger['observed_at'])>decided):
            raise ValueError()
    except (KeyError,TypeError,ValueError):
        return ['date the decision after the observed shortfall and cite its outcome and source']
    if not isinstance(rows,list) or not rows:
        return ['recheck current owner capabilities before rejecting or revisiting an option']
    seen=set()
    material=False
    for row in rows:
        if not filled(row,'id','finding','source') or row['id'] in seen:
            errors.append('capability table needs distinct named findings and owner links')
            continue
        seen.add(row['id'])
        status=row.get('status')
        if status not in ('supported','unsupported','unknown') or not owner_document(row['source'],record):
            errors.append('cite the option owner and classify each capability as supported, unsupported or unknown')
        try:
            checked=date.fromisoformat(row['checked_at'])
            if not decided-timedelta(days=1)<=checked<=decided or (trigger and checked<date.fromisoformat(trigger['observed_at'])):
                raise ValueError()
        except (ValueError,KeyError,TypeError):
            errors.append('recheck the current owner docs or changelog at decision time and after any shortfall')
        if status!='unsupported':
            continue
        probe=row.get('probe')
        if not filled(probe,'evidence') or probe.get('kind') not in ('free','unavailable','metered'):
            errors.append('unsupported claim needs a free probe result or the reason a free probe was unavailable')
        if row['id']==decision.get('blocking'):
            material=row.get('impact')=='blocks-requested-outcome' and filled(row,'requirement','quote','request_source','consequence')
    if rejection and (not material or not filled(decision,'extension_limit')):
        errors.append('replacement needs a verified unsupported requested outcome, its source quote, impact and why a thin extension cannot cover it')
    return errors


def validate_capability(record, today=None):
    """One acceptance-evidence owner, shared by the write hook, ship gate and KPI reader.

    Receipts name the primary evidence checked by the agent. This validates their structure and
    thresholds; it does not claim that a URL or asserted star count independently proves adoption.
    """
    today = today or date.today()
    if not isinstance(record, dict):
        return ['mainstream evidence must be an object']
    errors = []
    for field in ('capability','option','selected'):
        if not isinstance(record.get(field),str) or not record[field].strip():
            errors.append(field+' is required')
    if errors:
        return errors
    errors += option_errors(record, today,record.get('option',''))
    errors += decision_errors(record,today)
    if record.get('selected') != record.get('option'):
        if not isinstance(record.get('reason'), str) or not record['reason'].strip():
            errors.append('departure from the mainstream option needs a named reason')
        errors += option_errors(record.get('selected_evidence'), today,record.get('selected',''))
    return errors


def dependency_errors(root, base, head, records):
    """Compare actual added manifest identities with researched selections, including empty inventories."""
    try:
        paths=subprocess.check_output(['git','-C',str(root),'diff','--name-only',base,head],text=True,timeout=5).splitlines()
        added=set()
        for path in paths:
            name=Path(path).name
            if not is_manifest(name):continue
            def content(rev):
                result=subprocess.run(['git','-C',str(root),'show',rev+':'+path],capture_output=True,text=True,timeout=5)
                return result.stdout if result.returncode==0 else ''
            added.update(dep_names(name,content(head))-dep_names(name,content(base)))
    except (OSError,subprocess.SubprocessError):
        return ['cannot compare actual dependency changes with mainstream selections']
    normalize=lambda x:re.sub(r'[-_.]+','-',x.lower())
    selected={normalize(r['selected']) for r in records}
    return ['added dependency lacks a matching maintained mainstream selection: '+name
            for name in sorted(added) if normalize(name) not in selected]


def capability_records(text, today=None):
    records, errors, seen = [], [], set()
    for match in MARKER.finditer(text or ''):
        try:
            record = json.loads(match[1])
        except ValueError:
            errors.append('mainstream: needs a structured JSON receipt')
            continue
        # Native commit ranges are newest first. A corrected research receipt supersedes the old
        # receipt for the same capability; unrelated capabilities retain their own denominator.
        capability=record.get('capability') if isinstance(record,dict) else None
        if isinstance(capability,str):
            if capability in seen:continue
            seen.add(capability)
        failures = validate_capability(record,today)
        errors.extend(failures)
        if not failures:
            records.append(record)
    return records, errors


def capability_inventory(text, today=None):
    names, records, errors = [], {}, []
    for value in re.findall(r'(?im)^\s*Capabilities:\s*(.+)$', text or ''):
        try:
            declared = json.loads(value)
            if not isinstance(declared,list) or not declared or any(not isinstance(n,str) or not n.strip() for n in declared):
                raise ValueError()
            names.extend(n.strip() for n in declared)
        except ValueError:
            errors.append('Capabilities: needs a nonempty JSON list of acceptance capability IDs')
    accepted, receipt_errors = capability_records(text,today)
    errors.extend(receipt_errors)
    records = {record['capability']:record for record in accepted}
    if not names:
        errors.append('missing upfront capability inventory')
    names = list(dict.fromkeys(names))
    for name in names:
        if name not in records:
            errors.append('missing maintained mainstream check for capability '+name)
    return names, records, errors


def config_feature_units(root, landings, now=None):
    """Join actual landings to their commit receipts; missing history/inventory stays unknown.

    The prior successful landing is the range boundary, including when the new tip is a merge.
    This prevents one old valid receipt crediting every later landing.
    """
    today = date.fromtimestamp(now) if isinstance(now,(int,float)) else date.today()
    units = []
    try:
        common = subprocess.check_output(['git','-C',str(root),'rev-parse','--path-format=absolute','--git-common-dir'],text=True,timeout=5).strip()
        history = [json.loads(line) for line in (Path(common)/'agent-config-land-history.jsonl').read_text().splitlines()]
        history = sorted((r for r in history if r.get('result')=='landed' and r.get('sha') and r.get('landed_at')),key=lambda r:r['landed_at'])
    except (OSError,ValueError,subprocess.SubprocessError):
        history = []
    # The caller also supplies independently witnessed direct pushes, which the marshal
    # did not enqueue. Keep those range boundaries instead of crediting the prior receipt.
    by_sha = {r['sha']:r for r in history}
    for row in landings:
        sha = row.get('sha') or row.get('key')
        if sha and isinstance(row.get('landed_at'),(int,float)):
            by_sha.setdefault(sha,dict(sha=sha,landed_at=row['landed_at']))
    history = sorted(by_sha.values(),key=lambda row:row['landed_at'])
    for landing in landings:
        sha = landing.get('sha') or landing.get('key','')
        prior = landing.get('previous_sha')
        if not prior:
            matching = next((i for i,r in enumerate(history) if r['sha']==sha),None)
            prior = history[matching-1]['sha'] if matching is not None and matching>0 else None
        if not re.fullmatch(r'[0-9a-f]{40}',str(sha)) or not re.fullmatch(r'[0-9a-f]{40}',str(prior or '')):
            units.append(dict(key=str(sha)+':unknown',mainstream_checked=None));continue
        try:
            bodies = subprocess.check_output(['git','-C',str(root),'log','--no-merges','--format=%B',str(prior)+'..'+str(sha)],text=True,timeout=5)
            at=landing.get('landed_at')
            recorded_day=date.fromtimestamp(at) if isinstance(at,(int,float)) else today
            names, records, errors = capability_inventory(bodies,recorded_day)
        except (OSError,subprocess.SubprocessError):
            names, records, errors = [], {}, ['history unavailable']
        if not names:
            units.append(dict(key=str(sha)+':unknown',mainstream_checked=None))
        else:
            units.extend(dict(key=str(sha)+':'+n,mainstream_checked=n in records and not errors) for n in names)
    return units

JSON_DEPS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "imports")
BREW = re.compile(r'^\s*(?:brew|cask)\s+"([^"]+)"', re.M)
REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.\[\]-]*)", re.M)
SEP = re.compile(r"[;&|]|\s(?:&&|\|\|)\s")
INSTALL = re.compile(
    r"(?:^|[\s;&|(])(?:(?:npm|pnpm|yarn|bun)\s+(?:add|install|i)|deno\s+(?:add|install)|pip3?\s+install"
    r"|python3?\s+-m\s+pip\s+install|uv\s+(?:add|pip\s+install)|brew\s+install|cargo\s+add|go\s+get|gem\s+install"
    r"|(?:flutter|dart)\s+pub\s+add)"
    r"\s+([^;&|\n]*)")
REMOVE = re.compile(
    r"(?:^|[\s;&|(])(?:(?:npm|pnpm|yarn|bun)\s+(?:remove|uninstall|rm|un)|pip3?\s+uninstall|uv\s+remove"
    r"|cargo\s+remove|(?:flutter|dart)\s+pub\s+remove)\s+([^;&|\n]*)")
PUB_SECTIONS = ("dependencies", "dev_dependencies")
PUB_KEY = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_]*)\s*:")
HEAVY = {
    "playwright": re.compile(r"\bplaywright\s+test\b"),
    "jest": re.compile(r"(?:^|[\s/])jest(?:\s|$)"),
    "vitest": re.compile(r"(?:^|[\s/])vitest(?:\s|$)"),
    "pytest": re.compile(r"(?:^|[\s/])pytest(?:\s|$)"),
    "xcodebuild": re.compile(r"\bxcodebuild\b.*\b(?:test|test-without-building|build-for-testing)\b"),
    "cargo": re.compile(r"\bcargo\s+(?:test|build)\b"),
}
WORKER_CAP = re.compile(r"(?:--workers|--max-?workers|--maxWorkers|--jobs|--pool|-j\s*\d|-n\s*\w"
                        r"|-parallel-testing-worker-count|-maximum-concurrent-test-simulator-destinations"
                        r"|-parallel-testing-enabled\s+NO|--runInBand|-i\b)", re.I)


def note(text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


def deny(text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": text}}


def is_utility(path: str) -> bool:
    name = Path(path).name
    if not UTILITY.search(path) or Path(name).suffix not in CODE_EXT:
        return False
    return not (".test." in name or "_test." in name or name.startswith("test_"))


def dep_names(name: str, text: str) -> set[str]:
    """Dependency names a manifest declares; empty when the text does not parse."""
    try:
        if name in ("package.json", "deno.json", "deno.jsonc"):
            data = json.loads(text or "{}")
            return {k for key in JSON_DEPS for k in (data.get(key) or {})}
        if name == "pubspec.yaml":
            names, section = set(), None
            for line in (text or "").splitlines():
                if line and not line.startswith((" ", "#")):
                    section = line.split(":", 1)[0].strip()
                elif section in PUB_SECTIONS and PUB_KEY.match(line):
                    names.add(PUB_KEY.match(line).group(1))
            return names
        if name == "Brewfile":
            return set(BREW.findall(text or ""))
        if name.startswith("requirements") and name.endswith(".txt"):
            return {m.lower() for m in REQ.findall(text or "") if not m.startswith("-")}
        if name == "pyproject.toml":
            import tomllib
            data = tomllib.loads(text or "")
            proj = data.get("project") or {}
            deps = list(proj.get("dependencies") or [])
            deps += [d for group in (proj.get("optional-dependencies") or {}).values() for d in group]
            return {re.split(r"[\s<>=!~;\[]", d, 1)[0].lower() for d in deps if d}
        if name == 'Cargo.toml':
            import tomllib
            data=tomllib.loads(text or '')
            names=set()
            for obj in [data]+list(data.get('target',{}).values()):
                for section in ('dependencies','dev-dependencies','build-dependencies'):
                    names.update(obj.get(section,{}) if isinstance(obj,dict) else {})
            names.update(data.get('workspace',{}).get('dependencies',{}))
            return names
        if name == 'go.mod':
            return set(re.findall(r'(?m)^\s*(?:require\s+)?([\w.-]+(?:/[\w./-]+)+)\s+v\S+',text or ''))
        if name == 'Gemfile':
            return set(re.findall(r'''(?m)^\s*gem\s+["']([^"']+)["']''',text or ''))
    except Exception:
        return set()
    return set()


def is_manifest(name: str) -> bool:
    return name in ("package.json", "deno.json", "deno.jsonc", "pubspec.yaml", "Brewfile", "pyproject.toml",'Cargo.toml','go.mod','Gemfile') or (
        name.startswith("requirements") and name.endswith(".txt"))


def after_edit(tool: str, ti: dict, before: str) -> str:
    if tool == "Write":
        return ti.get("content", "")
    edits = ti.get("edits") if tool == "MultiEdit" else [ti]
    text = before
    for e in edits or []:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def added_message(names) -> str:
    return (f"mainstream-first: this adds {', '.join(sorted(names))}. Before it lands, each one is the widest-"
            "adopted option for the job (adoption signal from its own repo or registry: stars, weekly downloads, "
            "official or OS backing, a release this year), the mainstream alternative rejected is named, and its "
            f"documented resource limits are read. The commit or PR body cites the signal. {GUIDE}.")


def removed_message(names) -> str:
    return (f"keep-the-package: this drops {', '.join(sorted(names))}. When a proven package blocks the build, "
            "resolve the blocker first: bump the constraint it clashes with, pick the release that supports the "
            "platform, add an override, or take the fix upstream. When it lacks a feature, keep it for what it "
            "covers and add a thin extension for the gap. Replacing it with our own code is a deviation: name the "
            f"blockers tried and put the switch to Simon as a decision. {GUIDE}.")


def file_decision(tool: str, ti: dict) -> dict | None:
    path = str(ti.get("file_path", ""))
    name = Path(path).name
    if tool == "Write" and is_utility(path) and not os.path.exists(path):
        records, failures = capability_records(ti.get("content", ""))
        if records and not failures:
            return None
        ask = ("a new utility reimplements something a mainstream package or OS facility may already do "
               "(retries, locking, schema checks, scheduling, waiting, process supervision, port allocation, "
               "file watching). Name the mainstream option, its adoption signal and a primary link, or the "
               "closest one checked and why it does not fit.")
        if CONFIG_REPO.search(path):
            return deny(f"mainstream-first: {ask} Add one comment line `mainstream: <JSON receipt>` "
                        f"as structured JSON with capability, option, selected, adoption and maintenance evidence; then write it again. {GUIDE}.")
        return note(f"mainstream-first: {ask} Say which in the reply or PR body. {GUIDE}.")
    if is_manifest(name):
        try:
            before = Path(path).read_text() if os.path.exists(path) else ""
        except OSError:
            before = ""
        old, new = dep_names(name, before), dep_names(name, after_edit(tool, ti, before))
        if new - old:
            return note(added_message(new - old))
        if old - new and new:  # a parseable manifest that lost a name, not one emptied or unparsed
            return note(removed_message(old - new))
    return None


def install_targets(command: str, pattern: re.Pattern = INSTALL) -> set[str]:
    names = set()
    for m in pattern.finditer(command):
        skip = False
        for tok in m.group(1).split():
            if skip:  # the value of -r/-c/-e/--requirement: a file or path, not a new package
                skip = False
                continue
            if tok in ("-r", "-c", "-e", "--requirement", "--constraint", "--editable"):
                skip = True
                continue
            if tok.startswith("-") or tok.startswith((".", "/", ">")) or tok.isdigit():
                continue
            names.add(tok)
    return names


def marker_path(session: str, runner: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "nosession")
    return Path(tempfile.gettempdir()) / "agent-mainstream-first" / f"{safe}.{runner}"


def bash_decision(command: str, session: str) -> dict | None:
    names = install_targets(command)
    if names:
        return note(added_message(names))
    dropped = install_targets(command, REMOVE)
    if dropped:
        return note(removed_message(dropped))
    for runner, pattern in HEAVY.items():
        if not pattern.search(command) or WORKER_CAP.search(command):
            continue
        mark = marker_path(session, runner)
        if mark.exists():
            return None
        try:
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.touch()
        except OSError:
            pass
        return note(f"heavy-run preflight: {runner} sizes its worker count from the CPU count unless capped. "
                    "Before the first run on this box: read the tool's documented per-worker memory and its "
                    "worker flag, compare with free memory (Linux `free -g`, macOS `memory_pressure`), and cap "
                    "workers so workers x per-worker memory stays under it. references/testing-strategy.md "
                    "§ Resource preflight.")
    return None


def decide(payload: dict) -> dict | None:
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    if tool in ("Write", "Edit", "MultiEdit"):
        return file_decision(tool, ti)
    if tool == "Bash":
        return bash_decision(str(ti.get("command", "")), str(payload.get("session_id", "")))
    return None


def main() -> int:
    try:
        out = decide(json.load(sys.stdin))
    except Exception:
        return 0
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
