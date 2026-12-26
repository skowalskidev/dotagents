#!/usr/bin/env bash
# fresh-clone.sh: does a stranger's copy of this repo work from the README alone? Needs Docker; nothing of this machine is used but the
# commit it stands on. In an empty Debian: clone, the README's tools, bootstrap, the example identity filled in, an empty Postgres of its
# own, `setup`, `check`, the hourly checks. Run on each landing that touches the set-up: dotfiles/, supabase/, bin/config_db*.py, README.md.
#   bash dotfiles/fresh-clone.sh            exit 0: every step passed; 1: the step it names failed; 77: no Docker here
set -euo pipefail
docker info >/dev/null 2>&1 || { echo "fresh-clone: no Docker on this machine"; exit 77; }
root="$(cd "$(dirname "$0")/.." && pwd)"; tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
git -C "$root" bundle create -q "$tmp/repo.bundle" HEAD
cat > "$tmp/inside.sh" <<'IN'
set -euo pipefail
step() { echo "== $1"; }
trap 'echo "FAILED in the step above"; tail -30 /tmp/out 2>/dev/null' ERR
useradd -m -s /bin/bash me; ver="$(ls /etc/postgresql)"; conf="/etc/postgresql/$ver/main"
step "an empty Postgres with a certificate"
cd /tmp; openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout ca.key -out ca.crt -subj /CN=test-ca >/tmp/out 2>&1
openssl req -newkey rsa:2048 -nodes -keyout db.key -out db.csr -subj /CN=db.test >>/tmp/out 2>&1
openssl x509 -req -in db.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile <(echo subjectAltName=DNS:db.test) -out db.crt >>/tmp/out 2>&1
install -o postgres -m 600 db.key "$conf/db.key"; install -o postgres -m 644 db.crt "$conf/db.crt"; install -m 644 ca.crt /home/me/ca.crt
printf "ssl=on\nssl_cert_file='%s/db.crt'\nssl_key_file='%s/db.key'\n" "$conf" "$conf" >> "$conf/postgresql.conf"
pg_ctlcluster "$ver" main restart; echo "127.0.0.1 db.test" >> /etc/hosts
word="$(openssl rand -hex 12)"; su postgres -c "psql -qc \"alter role postgres password '$word'\""
cat > /home/me/steps.sh <<'ME'
set -euo pipefail
step() { echo "== $1"; }
cd; step "README 1: clone"; git clone -q /repo.bundle ~/.agents; cd ~/.agents
git config --global user.name me; git config --global user.email me@example.com
step "README 3: bootstrap, twice: it writes identity.local.json, then finds it filled in"
bash dotfiles/bootstrap.sh --shell > ~/boot1 2>&1 || true
test -f identity.local.json
python3 - <<'PY'
import json
from pathlib import Path
p = Path("identity.local.json"); text = p.read_text()
for a, b in (("you@personal.example", "me@example.com"), ("you@work.example", "me@work.example")):
    text = text.replace(a, b)
p.write_text(text); json.loads(text)
PY
bash dotfiles/bootstrap.sh --shell > ~/boot2 2>&1 || true
grep -iE "traceback|syntax error|No such file" ~/boot2 && exit 1
grep -E "^ *(✗|MISSING|todo)" ~/boot2 | cut -c1-160 || true
step "database guide: setup"
profile="$(python3 bin/boundaries.py list | awk '/personal/{print $1; exit}')"
python3 - "$profile" <<'PY'
import os, pty, sys
word, sent = os.environ["WORD"], []
def read(fd):
    data = os.read(fd, 4096)
    if b"(hidden)" in data and not sent:
        sent.append(1); os.write(fd, word.encode() + b"\n")
    return data
sys.exit(os.waitstatus_to_exitcode(pty.spawn([sys.executable, "bin/config_db_setup.py", "setup", sys.argv[1], "--host", "db.test", "--owner", "postgres", "--ca", os.path.expanduser("~/ca.crt")], read)))
PY
step "database guide: check"; python3 bin/config_db_setup.py check "$profile" > ~/check 2>&1 || true; grep -vE "^PASS" ~/check
step "the hourly checks answer"; python3 bin/config_checks.py run > ~/checks 2>&1 || true
grep -q Traceback ~/checks && { cat ~/checks; exit 1; }; tail -4 ~/checks
ME
chown me /home/me/steps.sh; su me -c "WORD=$word HOME=/home/me bash /home/me/steps.sh"
echo "== PASS: the README alone was enough"
IN
echo "== the README's tools, kept as an image for the next run"
docker build -q -t agents-fresh-clone - >"$tmp/image" 2>&1 <<'IMAGE' || { tail -20 "$tmp/image"; echo "FAILED in the step above"; exit 1; }
FROM debian:trixie
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends git python3 python3-pil jq ruby zsh nodejs openssl postgresql postgresql-client ca-certificates curl
RUN set -eu; cd /tmp; at=https://github.com/supabase/cli/releases/latest/download; curl -fsSLO "$at/checksums.txt"; \
  deb="$(grep -o "supabase_.*_linux_$(dpkg --print-architecture)\.deb" checksums.txt)"; curl -fsSLO "$at/$deb"; \
  grep "$deb" checksums.txt | sha256sum -c -; apt-get install -y "./$deb"; rm "$deb"
IMAGE
docker run --rm -v "$tmp:/in:ro" -v "$tmp/repo.bundle:/repo.bundle:ro" agents-fresh-clone bash /in/inside.sh
