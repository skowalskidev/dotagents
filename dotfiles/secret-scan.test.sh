#!/usr/bin/env bash
# Proves dotfiles/secret-scan.sh's IDENTIFIER guard: it blocks a commit that stages one of the user's
# real identifiers (from identity.local.json), case- and hyphen-flexibly, and no-ops when the overlay
# is absent or SKIP_IDENTITY_GUARD is set. Runs in a throwaway git repo with a fixture overlay, so it
# touches nothing real.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCAN="$HERE/secret-scan.sh"
FAIL=0
pass(){ printf '  ok   %s\n' "$1"; }
fail(){ printf '  FAIL %s\n' "$1"; FAIL=1; }

command -v jq >/dev/null 2>&1 || { echo "  skip jq not installed; identity-guard test skipped"; echo PASS; exit 0; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
REPO="$TMP/repo"; mkdir -p "$REPO"
git -C "$REPO" init -q
git -C "$REPO" config user.email t@t.test; git -C "$REPO" config user.name t
OVER="$TMP/identity.local.json"
cat > "$OVER" <<'JSON'
{"workOrgMatch":"AcmeCorp","workEmail":"me@acme.test","personalEmail":"home@acme.test","workCloudProjects":["acme-prod"],"personalCloudProject":"side-project","privateNames":["Moon-Bakery","Jordanna"]}
JSON

# Stage <content>, run the scan with the given env, return its exit code, then unstage.
run_with_staged(){
  local content="$1"; shift
  printf '%s\n' "$content" > "$REPO/f.md"
  git -C "$REPO" add f.md
  ( cd "$REPO" && env "$@" bash "$SCAN" >/dev/null 2>&1 ); local rc=$?
  git -C "$REPO" reset -q
  return $rc
}

echo "secret-scan.sh identity guard"

run_with_staged "we use AcmeCorp for billing" AGENT_IDENTITY_FILE="$OVER" \
  && fail "did not block exact identifier" || pass "blocks an exact identifier (AcmeCorp)"

run_with_staged "acmecorp rocks" AGENT_IDENTITY_FILE="$OVER" \
  && fail "did not block case variant" || pass "blocks a case variant (acmecorp)"

run_with_staged "the sideproject repo" AGENT_IDENTITY_FILE="$OVER" \
  && fail "did not block hyphen variant" || pass "blocks a hyphen variant (side-project -> sideproject)"

run_with_staged "you did not message jordanna after merging" AGENT_IDENTITY_FILE="$OVER" \
  && fail "did not block a teammate's name" || pass "blocks a private name (privateNames)"

printf 'ask Jordanna first\nthe rest\n' > "$REPO/n.md"; git -C "$REPO" add n.md; git -C "$REPO" commit -q -m "chore: a name that slipped in"
printf 'ask Sam first\nthe rest\n' > "$REPO/n.md"; git -C "$REPO" add n.md
( cd "$REPO" && env AGENT_IDENTITY_FILE="$OVER" bash "$SCAN" >/dev/null 2>&1 ) \
  && pass "taking a name out is not blocked" || fail "blocked the removal of a private name"
git -C "$REPO" reset -q --hard

run_with_staged "nothing sensitive here at all" AGENT_IDENTITY_FILE="$OVER" \
  && pass "passes clean content" || fail "blocked clean content"

run_with_staged "we use AcmeCorp" AGENT_IDENTITY_FILE="$TMP/nope.json" \
  && pass "no-ops when the overlay is absent" || fail "blocked with no overlay present"

run_with_staged "AcmeCorp again" AGENT_IDENTITY_FILE="$OVER" SKIP_IDENTITY_GUARD=1 \
  && pass "SKIP_IDENTITY_GUARD=1 allows a reviewed exception" || fail "override did not allow"

commit_text(){ git -C "$REPO" commit -q --allow-empty -m "$1"; }
range(){ ( cd "$REPO" && env AGENT_IDENTITY_FILE="$OVER" bash "$SCAN" --range HEAD~1..HEAD >/dev/null 2>&1 ); }
commit_text "chore: start"
commit_text "fix: a clean text"
range && pass "passes a range with a clean commit text" || fail "blocked a clean commit text"
commit_text "fix: retry

Evidence: the suite failed on acme-prod-2"
range && fail "did not block an identifier in a commit text" || pass "blocks an identifier in a commit text (--range)"
commit_text "fix: a later clean text"
range && pass "a text outside the range blocks nothing" || fail "blamed a commit outside the range"

# What a profile holds, and a ticket number (the overlay's `profiles` and `ticketUrls`).
cat > "$TMP/profiles.json" <<'JSON'
{"profiles":{"shop":{"match":["ShopCo-Inc/widget-api","~/dev/gizmo-store"],"emails":["w@shopco.test"],"cloudProjects":["shopco-live"],"logins":{"claude":"~/.claude-shopco","codex":"~/.codex"}},"me":{"logins":{"claude":"~/.claude"}}},"ticketUrls":{"SHP":"https://tickets.test/"}}
JSON
blocks(){  # <what> <content>
  run_with_staged "$2" AGENT_IDENTITY_FILE="$TMP/profiles.json" && fail "did not block $1" || pass "blocks $1"
}
blocks "a profile's match" "clone ShopCo-Inc/widget-api first"
blocks "a repo name at the end of a match" "the widgetapi build"
blocks "a repo name at the end of a path match" "as gizmo-store does"
blocks "a profile's email" "write to W@ShopCo.test"
blocks "a profile's cloud project" "deploy to shopco-live"
blocks "a profile's login folder, however it is spelled" 'export X=$HOME/.claude-shopco'
blocks "a ticket number" "closes SHP-41."
run_with_staged "the ~/.claude and ~/.codex folders, SHP- alone, and FLASHP-12" AGENT_IDENTITY_FILE="$TMP/profiles.json" \
  && pass "a default login folder and a look-alike pass" || fail "blocked a default folder or a look-alike"
printf 'closes SHP-41\n' > "$REPO/f.md"; git -C "$REPO" add f.md
out="$(cd "$REPO" && env AGENT_IDENTITY_FILE="$TMP/profiles.json" bash "$SCAN" 2>&1)"; git -C "$REPO" reset -q
if [[ "$out" == *SHP-41* ]]; then fail "printed the ticket number it blocked"
elif [[ "$out" == *ticketUrls* ]]; then pass "names the kind, never the ticket number"
else fail "no reason for the ticket: $out"; fi
commit_text "chore: before the ticket"
commit_text "fix: retry, see SHP-41"
( cd "$REPO" && env AGENT_IDENTITY_FILE="$TMP/profiles.json" bash "$SCAN" --range HEAD~1..HEAD >/dev/null 2>&1 ) \
  && fail "did not block a ticket number in a commit text" || pass "blocks a ticket number in a commit text"
blocks "a match at the start of a large diff" "shopco-live
$(head -c 400000 /dev/zero | tr '\0' a | fold -w 80)"

# A file's name is published too, and a pure rename, an empty or a binary file shows it in no added line.
named(){  # <what> <file name>
  mkdir -p "$(dirname "$REPO/$2")"; : > "$REPO/$2"; git -C "$REPO" add -- "$2"
  ( cd "$REPO" && env AGENT_IDENTITY_FILE="$TMP/profiles.json" bash "$SCAN" >/dev/null 2>&1 ); local rc=$?
  git -C "$REPO" reset -q; rm -f "$REPO/$2"; return "$rc"
}
named "empty" "docs/shopco-live.md" && fail "did not block a name in the name of an empty file" || pass "blocks a name in a file's name"
named "accents" "docs/Zoë shopco-live.md" && fail "did not block a name beside an accent in a file's name" || pass "blocks a name beside an accent in a file's name"
named "plain" "docs/plain.md" && pass "passes an ordinary file name" || fail "blocked an ordinary file name"

# A conflict resolution is in no commit's own diff. The token is made here, so no scanner finds one in this file.
merged(){  # <what the resolution of the clash holds>
  git -C "$REPO" switch -q -C side && printf 'side\n' > "$REPO/m.md" && git -C "$REPO" add m.md && git -C "$REPO" commit -q -m "chore: side"
  git -C "$REPO" switch -q -C other HEAD~1 && printf 'other\n' > "$REPO/m.md" && git -C "$REPO" add m.md && git -C "$REPO" commit -q -m "chore: other"
  git -C "$REPO" merge -q side >/dev/null 2>&1
  printf '%s\n' "$1" > "$REPO/m.md" && git -C "$REPO" add m.md && git -C "$REPO" commit -q -m "chore: merge"
}
if gitleaks git --help >/dev/null 2>&1; then
  merged "both sides" && range && pass "passes a range with a clean merge" || fail "blocked a clean merge"
  git -C "$REPO" rm -q m.md && git -C "$REPO" commit -q -m "chore: again"
  merged "key = ghp_$(openssl rand -hex 18)" || fail "the merge fixture did not build"
  range && fail "did not block a token added while resolving a merge" || pass "blocks a token added while resolving a merge"
else
  echo "  skip gitleaks not installed; merge-resolution case skipped"
fi

[ "$FAIL" = 0 ] && echo PASS || echo FAIL
exit "$FAIL"
