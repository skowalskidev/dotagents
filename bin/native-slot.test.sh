#!/usr/bin/env bash
# Offline compatibility tests. No simulator is booted and no native build runs.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
NS="$HERE/native-slot.sh"
TMP="$(mktemp -d)"
TMP="$(cd "$TMP" && pwd -P)"
export LOCAL_CAPACITY_ROOT="$TMP/capacity" HC_TERMINAL_ID=  # its claims belong to no chat of this machine
export NATIVE_SLOT_DIR="$TMP/legacy"
export LOCAL_CAPACITY_SIMCTL_JSON="$LOCAL_CAPACITY_ROOT/booted.json"
export LOCAL_CAPACITY_PRESSURE_JSON="$LOCAL_CAPACITY_ROOT/pressure.json"
export LOCAL_CAPACITY_HOST_JSON="$LOCAL_CAPACITY_ROOT/host.json"
mkdir -p "$LOCAL_CAPACITY_ROOT" "$NATIVE_SLOT_DIR"
printf '{"devices":{}}\n' > "$LOCAL_CAPACITY_SIMCTL_JSON"
printf '{"load":0,"cores":8}\n' > "$LOCAL_CAPACITY_PRESSURE_JSON"
printf '{}\n' > "$LOCAL_CAPACITY_HOST_JSON"
FAILS=0
trap 'rm -rf "$TMP"' EXIT
check() {
  if [ "$2" = "$3" ]; then printf 'ok   %s\n' "$1"; else
    printf 'FAIL %s: expected [%s], got [%s]\n' "$1" "$2" "$3"; FAILS=$((FAILS + 1)); fi
}
SIM=AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE
SIM2=11111111-2222-3333-4444-555555555555

check 'empty status uses the shared gate' 'heavy slot 1: free:' "$("$NS" list | head -1 | cut -c1-19)"
AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --for 'unit tests' -- sh -c 'exit 7' >/dev/null
check 'run passes child status' 7 "$?"
check 'run releases completed command' 'heavy slot 1: free:' "$("$NS" list | head -1 | cut -c1-19)"

AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --priority high --for 'first' -- true >/dev/null
check 'run takes its priority' 0 "$?"
AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --priority soon --for 'first' -- true >/dev/null 2>&1
check 'a level nobody knows is refused' 2 "$?"

AGENT_NATIVE_SESSION=alpha "$NS" claim-sim "$SIM" --for 'iOS tests' --priority low >/dev/null
check 'claim-sim passes its priority on' yes "$(grep -q '"level": "low"' "$LOCAL_CAPACITY_ROOT/holder-$SIM" && echo yes || echo no)"
check 'claim visible through shared status' yes "$("$NS" list | grep -q "simulator claim: $SIM owner=alpha" && echo yes || echo no)"
AGENT_NATIVE_SESSION=beta "$NS" claim-sim "$SIM" --wait-min 0 >/dev/null 2>&1
check 'another owner cannot claim simulator' 75 "$?"
AGENT_NATIVE_SESSION=beta "$NS" release-sim "$SIM" >/dev/null 2>&1
check 'another owner cannot release simulator' 1 "$?"
AGENT_NATIVE_SESSION=beta "$NS" claim-sim "$SIM2" --wait-min 0 >/dev/null 2>&1
check 'a second simulator is refused machine-wide while one is claimed' 75 "$?"
AGENT_NATIVE_SESSION=beta "$NS" run --wait-min 0 --for 'second sim' --udid "$SIM2" -- true >/dev/null 2>&1
check 'a second simulator run is refused before its command starts' 75 "$?"
check 'status names the simulator cap' yes "$("$NS" list | grep -q "simulators in use: 1 of 1" && echo yes || echo no)"
AGENT_NATIVE_SESSION=alpha "$NS" release-sim "$SIM" >/dev/null
check 'owner releases shut-down simulator' 0 "$?"

AGENT_NATIVE_SESSION=alpha "$NS" claim-sim "$SIM" >/dev/null
printf '{"sessions":["/w/alpha/apps/ios"]}\n' > "$LOCAL_CAPACITY_HOST_JSON"
"$NS" reclaim-sim "$SIM" >/dev/null 2>&1
check 'reclaim-sim refuses while the claim owner has a live session' 1 "$?"
check 'refused reclaim keeps the claim' yes "$("$NS" list | grep -q "simulator claim: $SIM owner=alpha" && echo yes || echo no)"
check 'status prints no reclaim command for a live owner' no "$("$NS" list | grep -q 'reclaim-sim' && echo yes || echo no)"
printf '{"sessions":[]}\n' > "$LOCAL_CAPACITY_HOST_JSON"
check 'status prints the reclaim command for an ended owner' yes "$("$NS" list | grep -q "reclaim it: python3 ~/.agents/bin/local-capacity.py reclaim-sim --udid $SIM" && echo yes || echo no)"
"$NS" reclaim-sim "$SIM" >/dev/null 2>&1
check 'reclaim-sim drops the claim of an ended owner' 0 "$?"
check 'reclaimed claim is gone' no "$("$NS" list | grep -q "simulator claim: $SIM" && echo yes || echo no)"
printf '{}\n' > "$LOCAL_CAPACITY_HOST_JSON"

OUT="$(AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 90 --for 'long wait' -- true 2>&1)"
check 'a wait above the cap fails before admission' 1 "$?"
check 'the wait error names the cap in minutes' yes "$(printf '%s' "$OUT" | grep -q -- '--wait-min must be 0..60 minutes (got 90)' && echo yes || echo no)"

mkdir -p "$NATIVE_SLOT_DIR/slot.d"
AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --for 'blocked build' -- true >/dev/null 2>&1
check 'legacy slot blocks admission without reaping' 75 "$?"
check 'legacy slot still exists' yes "$([ -d "$NATIVE_SLOT_DIR/slot.d" ] && echo yes || echo no)"
rmdir "$NATIVE_SLOT_DIR/slot.d"
printf '%s\tlegacy-owner\t/missing-workspace\t1\told tests\n' "$SIM" > "$NATIVE_SLOT_DIR/sims.tsv"
AGENT_NATIVE_SESSION=alpha "$NS" claim-sim "$SIM" >/dev/null 2>&1
check 'unverified legacy simulator claim remains reserved' 75 "$?"
check 'legacy ledger is preserved' 1 "$(wc -l < "$NATIVE_SLOT_DIR/sims.tsv" | tr -d ' ')"

LEGACY_LOCK="$TMP/legacy.lock"
python3 - "$LOCAL_CAPACITY_ROOT/bridge.json" "$LEGACY_LOCK" <<'PY'
import json, sys
with open(sys.argv[1], 'w') as stream:
    json.dump({'lockPaths': [sys.argv[2]]}, stream)
PY
# lockf (macOS) and flock (Linux) take the same flock(2) lock.
HOLD="$(command -v lockf >/dev/null && echo 'lockf -k' || echo flock)"
$HOLD "$LEGACY_LOCK" python3 - "$TMP/lock-ready" "$TMP/lock-release" <<'PY' &
import sys, time
from pathlib import Path
ready, release = map(Path, sys.argv[1:])
ready.touch()  # lockf has acquired the lock before starting this child
deadline = time.monotonic() + 120
while not release.exists():
    if time.monotonic() >= deadline:
        raise SystemExit("legacy lock fixture timed out waiting for release")
    time.sleep(0.05)
PY
LOCKER=$!
python3 - "$TMP/lock-ready" <<'PY'
import sys, time
from pathlib import Path
ready = Path(sys.argv[1])
deadline = time.monotonic() + 30
while not ready.exists():
    if time.monotonic() >= deadline:
        raise SystemExit("legacy lock fixture did not acquire its lock")
    time.sleep(0.05)
PY
check 'legacy holder acquired its lock before admission' 0 "$?"
OUT="$(AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --for 'bridge blocked' -- true 2>&1)"
check 'old lockf holder blocks new gate' 75 "$?"
check 'the refusal names the live lock holder' yes "$(printf '%s' "$OUT" | grep -q 'held for over 3s by pid' && echo yes || echo no)"
if ! printf '%s' "$OUT" | grep -q 'held for over 3s by pid'; then printf 'lock refusal diagnostic: %s\n' "$OUT"; fi
touch "$TMP/lock-release"  # keep the holder live until its diagnostic has been checked
wait "$LOCKER"
check 'legacy holder exits after explicit release' 0 "$?"
AGENT_NATIVE_SESSION=alpha "$NS" run --wait-min 0 --for 'bridge released' -- true >/dev/null
check 'new gate runs after old lockf exits' 0 "$?"
OUT="$(AGENT_NATIVE_SESSION=alpha "$NS" run --for 'bounded waiting' --wait-min 1 -- true 2>&1)"
check 'bounded admission waiting delegates to the engine' 0 "$?"
if [ -n "$OUT" ]; then printf 'bounded waiting diagnostic: %s\n' "$OUT"; fi

JOBS="$(cd "$(dirname "$NS")" && python3 -c 'import host_platform; print(host_platform.build_jobs(100, cores=12))')"
check '12-core host still caps native jobs at four' 4 "$JOBS"

# Regression: with no LOCAL_CAPACITY_ROOT the root array is empty, and macOS /bin/bash 3.2 reports an
# empty "${ROOT[@]}" as an unbound variable under set -u. Run under that bash with a throwaway HOME
# so the default state root stays out of the real config.
mkdir -p "$TMP/home"
# Without --root the engine intentionally ignores its simulator fixture. Supply a host with no devices.
printf '{"os":"macos","capabilities":{"ios-simulator":false}}\n' > "$TMP/platform.json"
OUT="$(HOME="$TMP/home" AGENT_HOST_PLATFORM_FIXTURE="$TMP/platform.json" env -u LOCAL_CAPACITY_ROOT /bin/bash "$NS" list 2>&1)"
check 'empty root array works under /bin/bash' 0 "$?"
check 'empty root array reaches the engine' 'heavy slot 1: ' "$(printf '%s' "$OUT" | head -1 | cut -c1-14)"
case "$OUT" in *unbound*) check 'no unbound variable error' none unbound ;; esac

[ "$FAILS" -eq 0 ] && { echo 'ALL PASSED'; exit 0; }
echo "$FAILS FAILED"; exit 1
