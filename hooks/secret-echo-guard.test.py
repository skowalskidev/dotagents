#!/usr/bin/env python3
"""
Both directions for hooks/secret-echo-guard.py: a guard is assumed vacuous until it has been seen to
fail, and assumed harmful until it has been seen NOT to fire on text that merely names a command or
on a credential that is USED rather than printed.

Drives the hook the way the harness does (a tool_use JSON payload on stdin). Nothing real is run:
the guard only parses the command text. Every command below is a string, never executed.

The MUST-NOT-FIRE block is the important half. The class that gets a guard switched off is a
false positive on legitimate use: a value piped into a consumer (`gh auth token | docker login`),
captured into an env var for one command, redirected to a file, or a help/status verb.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# These cases pin the keyword rules, which are also the fallback when the Haiku step gives no verdict; bin/haiku_judge.test.py
# covers the judged path with a stub. Off here so no case calls the model.
os.environ["CLAUDE_HAIKU_JUDGE"] = "off"

GUARD = Path(__file__).parent / "secret-echo-guard.py"

# (label, command, substring the deny reason must contain)
MUST_FIRE = [
    # stripe
    ("stripe config --list", "stripe config --list", "stripe config --list"),
    ("stripe config, double space", "stripe config  --list", "stripe config --list"),
    ("stripe config, absolute path", "/opt/homebrew/bin/stripe config --list", "stripe config --list"),
    ("stripe config, profile flag first", "stripe --project-name demo config --list", "stripe config --list"),
    ("stripe config inside sh -c", "sh -c 'stripe config --list'", "stripe config --list"),
    ("stripe config inside bash -lc double-quoted", 'bash -lc "stripe config --list"', "stripe config --list"),
    ("stripe config after &&", "cd /tmp && stripe config --list", "stripe config --list"),
    ("stripe config after ;", "echo hi; stripe config --list", "stripe config --list"),
    ("stripe config piped to head", "stripe config --list | head -20", "stripe config --list"),
    ("stripe config piped to grep (value lines)", "stripe config --list | grep test_mode", "stripe config --list"),
    ("stripe config 2>&1", "stripe config --list 2>&1", "stripe config --list"),
    ("stripe config under env prefix", "FOO=1 env stripe config --list", "stripe config --list"),
    ("stripe config under eval", "eval 'stripe config --list'", "stripe config --list"),
    ("stripe config in a subshell", "(stripe config --list)", "stripe config --list"),
    ("stripe config via xargs", "echo x | xargs stripe config --list", "stripe config --list"),
    ("stripe config echoed through $()", 'echo "$(stripe config --list)"', "stripe config --list"),
    ("stripe listen --print-secret", "stripe listen --print-secret", "--print-secret"),
    # stripe listen prints "Your webhook signing secret is whsec_..." on start (the fix for two
    # payment-walk workers that put a whsec_ value in the transcript)
    ("stripe listen, output visible", "stripe listen --forward-to localhost:54321/functions/v1/stripe-webhook",
     "stripe listen with visible output"),
    ("stripe listen piped to tee", "stripe listen --forward-to localhost:3000/hook | tee /tmp/listen.log",
     "stripe listen with visible output"),
    ("stripe listen 2>&1 piped to tee", "stripe listen -f localhost:3000/hook 2>&1 | tee /tmp/listen.log",
     "stripe listen with visible output"),
    ("stripe listen backgrounded, no redirect", "stripe listen --forward-to localhost:3000/hook &",
     "stripe listen with visible output"),
    ("stripe listen stdout to a file, stderr visible", "stripe listen --forward-to localhost:3000/hook > /tmp/l.log &",
     "stripe listen with visible output"),
    ("stripe listen json piped to jq", "stripe listen --format JSON --forward-to localhost:3000/hook | jq .",
     "stripe listen with visible output"),
    ("stripe listen under nohup, no redirect", "nohup stripe listen --forward-to localhost:3000/hook",
     "stripe listen with visible output"),
    ("stripe listen inside bash -c", "bash -c 'stripe listen --forward-to localhost:3000/hook'",
     "stripe listen with visible output"),
    ("stripe listen --print-secret echoed", 'echo "$(stripe listen --print-secret)"', "--print-secret"),
    # gh
    ("gh auth token", "gh auth token", "gh auth token"),
    ("gh auth token with hostname", "gh auth token --hostname github.com", "gh auth token"),
    ("gh auth token echoed", 'echo "token: $(gh auth token)"', "gh auth token"),
    ("gh auth token piped to cat", "gh auth token | cat", "gh auth token"),
    ("gh auth token to tee", "gh auth token | tee /tmp/t", "gh auth token"),
    ("gh auth status --show-token", "gh auth status --show-token", "--show-token"),
    ("gh auth status -t", "gh auth status -t", "--show-token"),
    # gcloud
    ("gcloud print-access-token", "gcloud auth print-access-token", "print-access-token"),
    ("gcloud print-identity-token", "gcloud auth print-identity-token --audiences=x", "print-identity-token"),
    ("gcloud adc print-access-token", "gcloud auth application-default print-access-token", "print-access-token"),
    # aws
    ("aws configure export-credentials", "aws configure export-credentials", "export-credentials"),
    ("aws export-credentials with profile", "aws --profile p configure export-credentials --format env", "export-credentials"),
    ("aws configure get secret key", "aws configure get aws_secret_access_key", "aws_secret_access_key"),
    ("aws configure get session token", "aws configure get aws_session_token --profile p", "aws_session_token"),
    # firebase
    ("firebase login:ci", "firebase login:ci", "firebase login:ci"),
    # macOS keychain
    ("security find-generic-password -w", "security find-generic-password -s svc -a me -w", "-w"),
    ("security find-internet-password -w", "security find-internet-password -s host -w", "-w"),
    ("security find-generic-password -g", "security find-generic-password -s svc -g", "-g"),
    ("security find-generic-password -g, stdout piped but stderr visible",
     "security find-generic-password -s svc -g | grep acct", "-g"),
    ("security find-generic-password cluster -wa", "security find-generic-password -wa me", "-w"),
    ("security dump-keychain -d", "security dump-keychain -d login.keychain", "dump-keychain"),
    # 1Password
    ("op read", "op read op://vault/item/field", "op read"),
    ("op item get --reveal", "op item get item --fields password --reveal", "--reveal"),
    # environment
    ("bare env", "env", "env"),
    ("bare printenv", "printenv", "printenv"),
    ("env piped to sort", "env | sort", "env"),
    ("env piped to grep for tokens", "env | grep -i token", "env"),
    ("env piped to grep for keys under sh -c", "sh -c 'env | grep KEY'", "env"),
    ("printenv of a token variable", "printenv GITHUB_TOKEN", "printenv"),
    ("printenv of an api key variable", "printenv STRIPE_API_KEY", "printenv"),
    # process arguments (a launcher argument can hold a key)
    ("ps aux", "ps aux", "ps with command arguments"),
    ("ps -ef", "ps -ef", "ps with command arguments"),
    ("ps default columns for one pid", "ps -p 123", "ps with command arguments"),
    ("ps command field", "ps -axo pid,command", "ps with command arguments"),
    ("ps attached args field", "ps -oargs= -p 3", "ps with command arguments"),
    ("ps -O adds to default columns", "ps -O rss -p 3", "ps with command arguments"),
    ("ps aux, a chain it cannot rewrite", "ps aux | grep -v node && echo hi", "ps with command arguments"),
    ("pgrep -fl inside quotes", "bash -c 'echo a; pgrep -fl node'", "pgrep -f"),
    ("pgrep -fl beside a heredoc", "pgrep -fl node; cat > n.md <<'E'\nx; pgrep -fl y\nE", "pgrep -f"),
    ("a second listing in the chain", "pgrep -fl node; ps aux", "pgrep -f"),
    ("pgrep -af with a substitution", "pgrep -af $(whoami)", "pgrep -f"),
    # a refused search names the private list, built from its pattern alone and ready to run
    ("ready list behind a step", "uptime; ps -Ao pid,etime,command | grep \"[r]eader_a\" | cut -c1-90", "Run instead: (ids=$(pgrep -f '[r]eader_a') && ps -o pid=,ppid=,etime=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\")\n"),
    ("ready list, one of two names", "ps -axo pid,command | grep -E 'a.test|b c' | grep -v grep | cut -c1-9", "Run instead: (ids=$(pgrep -f 'a.test|b c') && ps"),
    ("ready list, one of two names of a plain grep", "ps axww -o pid,command | grep -i 'a\\|b' | cut -c1-9", "Run instead: (ids=$(pgrep -if 'a|b') && ps"),
    ("ready list says what is not in it", "pgrep -l -f a.test | grep -v b.test", "a later step of yours, `grep -v` too, is not in it"),
    ("ready list for pgrep", "pgrep -l -f a.test | cut -c1-80", "Run instead: (ids=$(pgrep -f a.test) && ps"),
    # a later step chooses by the text, which the list no longer holds: refused, never rewritten
    *((f"text read later: {rest}", "ps aux | grep a.test" + rest, "Run instead: (ids=$(pgrep -f a.test)") for rest in (
        " | grep -v b.test | awk '{print $2}'", " | grep -v grep | grep -v b.test | awk '{print $2}' | xargs kill; pgrep -fl a.test", " | grep b.test", " | grep -c b.test; ps aux",
        " | awk '/b.test/ {print $2}'", " | awk '$11 ~ \"b\" {print $2}'", " | sed -n '/b.test/p'", " | cut -c1-90 | rg b.test", " | python3 -c 'import sys; print(sys.stdin.read())'",
        ' | while read -r l; do echo "$l"; done', " | tee l.txt; grep -v b.test l.txt", " | cut -c1-90 > l.txt; grep -v b.test l.txt; pgrep -fl b.test")),
    ("text read later, a group", "(ps aux | grep a.test; date) | grep -v b.test", "Run instead: (ids=$(pgrep -f a.test)"),
    ("text read later, braces", "{ date; ps aux | grep a.test; } 2>&1 | grep -v b.test", "Run instead: (ids=$(pgrep -f a.test)"),
    ("text read later, a loop", "for i in 1 2; do date; ps aux | grep a.test; done | grep -v b.test", "Run instead: (ids=$(pgrep -f a.test)"),
    ("text read later, a function", "l() {\n ps aux | grep a.test\n}\nl | grep -v b.test", "Run instead: (ids=$(pgrep -f a.test)"),
    ("text read later, a variable", "P=$(ps aux | grep a.test); echo \"$P\" | grep -v b.test; pgrep -fl a.test", "Run instead: (ids=$(pgrep -f a.test)"),
    ("text read later, pgrep", "pgrep -fl a.test | grep -v b.test", "a later step of yours, `grep -v` too, is not in it"),
    # a pattern longer than anybody types costs time, so it is refused before it is read
    ("a very long pattern", "ps aux | grep " + "a" * 100000, "ps with command arguments"),
    ("a very long pattern behind a step", "uptime; pgrep -l -f " + "a" * 60000 + " | cut -c1-90", "pgrep -f"),
    # too deep or too broken to read: refused when it names a program of the list
    ("nested too deep", "echo $(" * 8 + "gh auth token" + ")" * 8, "too deep"),
    ("nested past the reader's own depth", "echo $(" * 900 + "ps aux", "too deep"),
    ("nested too deep, the name split by a backslash", "echo $(" * 8 + "g\\h auth token" + ")" * 8, "too deep"),
    ("nested too deep, the name split by quotes", "echo $(" * 8 + "g''h auth token" + ")" * 8, "too deep"),
    ("nested too deep, the name split over two lines", "echo $(" * 8 + "g\\\nh auth token" + ")" * 8, "too deep"),
    ("nested too deep, a quoted text before the name", "echo $(" * 8 + "x='a'gh; gh auth token" + ")" * 8, "too deep"),
    # an error in the finer reading, or a shape it does not know, opens nothing
    ("a value behind eval of a substitution", 'eval "$(brew shellenv)" && gh auth token', "gh auth token"),
    ("a value behind eval of an agent", 'eval "$(ssh-agent -s)"; gh auth token', "gh auth token"),
    ("the environment behind a script from a file", 'sh -c "$(cat i.sh)"; env', "env"),
    ("a list behind eval of a substitution", 'eval "$(brew shellenv)" && ps eww -o pid,comm', "ps with the environment"),
    ("ps -C takes no value on a Mac", "ps -o pid= -Co args", "ps with command arguments"),
    ("ps found in a folder with a space", '"$(echo my dir)/ps" aux', "ps with command arguments"),
    ("a private list beside the environment", "ps aux | grep node; ps eww -o pid,comm", "ps with command arguments"),
    # the environment, or the arguments under another name, beside harmless columns
    ("ps with the environment", "ps eww -o pid,comm", "ps with the environment"),
    ("ps with the environment, options in another order", "ps -p 3 -o pid,comm ewwww", "ps with the environment"),
    ("ps with the environment of all", "ps axe -o pid=,comm=", "ps with the environment"),
    ("ps with the environment on a Mac", "ps -Eww -o pid,comm", "ps with the environment"),
    ("ps with the environment beside names only", "ps -c -E", "ps with the environment"),
    ("ps environment column", "ps -eo pid,environ", "ps with the environment"),
    ("ps arguments with a width", "ps -eo pid,args:200", "ps with command arguments"),
    ("ps arguments as a format", "ps -eo '%p %a'", "ps with command arguments"),
    ("ps arguments behind a harmless list", "ps -o pid --format=cmd", "ps with command arguments"),
    ("ps arguments behind a harmless list, in the next word", "ps -o pid= --format args", "ps with command arguments"),
    ("ps arguments behind a harmless list, without a dash", "ps -o pid= axo args", "ps with command arguments"),
    # a later step that prints what it read
    ("names and values out of an environment", "ps -E -o pid=,comm= -p 3 | grep -oE '[A-Z_]*=.*'", "ps with the environment"),
    ("ps read by a small perl program", "ps -ef | perl -ne 'print if /node/'", "ps with command arguments"),
    ("ps read by a small node program", "ps -ef | node -e 'process.stdin.pipe(process.stdout)'", "ps with command arguments"),
    ("ps read line by line, the rest of the line", "ps aux | while IFS= read u p rest; do sleep 0; printf '%s\\n' \"${rest}\"; done", "ps with command arguments"),
    ("ps read line by line without a name", "ps aux | while read; do echo $REPLY; done", "ps with command arguments"),
    ("ps read once in braces", "ps aux | { read l; echo $l; }", "ps with command arguments"),
    ("pgrep -fl read line by line", "pgrep -fl node | sort | while read l; do cat <<< \"$l\"; done", "pgrep -f"),
    ("ps in bash -c, read by a small program", "bash -c 'ps aux' | python3 -c 'print(input())'", "ps with command arguments"),
    # a command word that another command prints
    ("ps spelled by echo", "$(echo ps) aux", "ps with command arguments"),
    ("ps spelled by echo with its options", "`echo ps aux`", "ps with command arguments"),
    ("ps found by which", "$(which ps) aux", "ps with command arguments"),
    ("ps found by command -v, behind an assignment", "A=$(date) \"$(command -v ps)\" -ef | grep node", "ps with command arguments"),
    ("gh found by which", "$(which gh) auth token", "gh auth token"),
]

MUST_NOT_FIRE = [
    # help, status and list verbs
    ("stripe config --help", "stripe config --help"),
    ("stripe config --set (writes, prints nothing)", "stripe config --set color off"),
    ("stripe listen --help", "stripe listen --help"),
    ("stripe version", "stripe version"),
    ("gh auth status", "gh auth status"),
    ("gh auth status for a host", "gh auth status --hostname github.com"),
    ("gh pr list", "gh pr list"),
    ("gcloud auth list", "gcloud auth list"),
    ("gcloud config get-value project", "gcloud config get-value project"),
    ("aws configure list", "aws configure list"),
    ("aws configure get region", "aws configure get region"),
    ("aws configure get access key id", "aws configure get aws_access_key_id"),
    ("aws sts get-caller-identity", "aws sts get-caller-identity"),
    ("firebase login:list", "firebase login:list"),
    ("firebase deploy", "firebase deploy --only hosting"),
    ("npm token list (abbreviated tokens only)", "npm token list"),
    ("security find-generic-password without -w or -g", "security find-generic-password -s svc"),
    ("security list-keychains", "security list-keychains"),
    ("op whoami", "op whoami"),
    ("op item get without --reveal", "op item get item --fields label=username"),
    ("op run", "op run -- node server.js"),
    # env, but not a dump
    ("env VAR=x cmd", "env FOO=1 node x.js"),
    ("env -u VAR cmd", "env -u FOO node x.js"),
    ("env with options and an assignment", "env -i PATH=/usr/bin ls"),
    ("printenv of a plain variable", "printenv PATH"),
    ("env piped to grep for a plain name", "env | grep PORT"),
    ("env names only", "env | cut -d= -f1"),
    ("env line count", "env | wc -l"),
    # secret FILES stay readable (rules/security.md: no file-read blockers)
    ("grep display_name in the stripe config file", "grep display_name ~/.config/stripe/config.toml"),
    ("grep names out of the stripe config file", "grep -E '^\\[|display_name|account_id' ~/.config/stripe/config.toml"),
    ("cat a key file", "cat ~/.config/some-tool/keyfile"),
    # text that merely NAMES a command
    ("echo naming the command", 'echo "never run stripe config --list"'),
    ("printf note naming the command", "printf -- '- avoid: gh auth token\\n' > note.md"),
    ("heredoc body naming the command", "cat > note.md <<'EOF'\nstripe config --list\ngh auth token\nEOF"),
    ("grep for the command text", 'grep -rn "gcloud auth print-access-token" docs'),
    ("which stripe", "which stripe"),
    ("command -v", "command -v stripe"),
    ("ls the binary", "ls -l /opt/homebrew/bin/stripe"),
    ("python on a file named after the guard", "python3 -m py_compile hooks/secret-echo-guard.py"),
    ("git commit message naming the command", "git commit -F msg.txt"),
    ("a quoted sh -c that only echoes text", "sh -c 'echo stripe config --list'"),
    # a credential that is USED, not printed
    ("gh auth token into an env var for one command", "GH_TOKEN=$(gh auth token) node release.js"),
    ("gh auth token in an assignment", "TOKEN=$(gh auth token)"),
    ("gh auth token exported", 'export TOKEN="$(gh auth token)"'),
    ("gh auth token in a header argument", 'curl -H "Authorization: Bearer $(gh auth token)" https://api.github.com/user'),
    ("gh auth token piped to a login consumer", "gh auth token | docker login ghcr.io -u me --password-stdin"),
    ("gh auth token piped to pbcopy", "gh auth token | pbcopy"),
    ("gh auth token to a file", "gh auth token > /tmp/token"),
    ("gh auth token to /dev/null", "gh auth token > /dev/null"),
    ("gh auth token length only", "gh auth token | wc -c"),
    ("gh auth token grep -q", "gh auth token | grep -q ghp_"),
    ("gcloud token into a variable inside sh -c", "sh -c 'TOKEN=$(gcloud auth print-access-token) run-it'"),
    ("gcloud token in a header", 'curl -H "Authorization: Bearer $(gcloud auth print-access-token)" https://x.example'),
    ("stripe config --list redirected to a file", "stripe config --list > /tmp/stripe.txt"),
    ("stripe config --list to /dev/null", "stripe config --list >/dev/null 2>&1"),
    ("stripe listen redirected and backgrounded",
     'stripe listen --forward-to localhost:3000/hook >"$LOG" 2>&1 &'),
    ("stripe listen redirected with &>", "stripe listen --forward-to localhost:3000/hook &> /tmp/l.log &"),
    ("stripe listen with both streams to files",
     "stripe listen -f localhost:3000/hook >/tmp/l.out 2>/tmp/l.err &"),
    ("stripe listen with an api key, redirected, under nohup",
     'nohup stripe listen --api-key "$STRIPE_API_KEY" --forward-to localhost:3000/hook >"$LOG" 2>&1 &'),
    ("stripe signing secret captured into an export",
     'export STRIPE_WEBHOOK_SECRET="$(stripe listen --print-secret 2>/dev/null)"'),
    ("stripe signing secret into one command", "STRIPE_WEBHOOK_SECRET=$(stripe listen --print-secret) deno task dev"),
    ("listen log read redacted", 'sed -E "s/whsec_[A-Za-z0-9]+/whsec_[redacted]/" "$LOG"'),
    ("stripe login non-interactive (pairing code for the human, no key)", "stripe login --non-interactive"),
    ("aws credentials consumed by eval", 'eval "$(aws configure export-credentials --format env)"'),
    ("security password piped to a consumer", "security find-generic-password -s svc -w | pbcopy"),
    ("security -g with stderr hidden", "security find-generic-password -s svc -g 2>/dev/null"),
    ("op read to a file", "op read op://vault/item/field > /tmp/secret"),
    ("op read inside a command substitution argument", 'deploy --token "$(op read op://vault/item/field)"'),
    # process inspection with names and metadata only
    ("ps metadata for a known pid", "ps -p 123 -o pid=,ppid=,pgid=,comm="),
    ("ps elapsed time", "ps -p 3 -o etime="),
    ("ps -c names only", "ps -Ac"),
    ("ps counted, not printed", "ps aux | wc -l"),
    ("pgrep names", "pgrep -l node"),
    ("pgrep -f pids only", "pgrep -f next-server"),
    ("names out of an environment", "ps -E -o pid=,comm= -p 3 | tr ' ' '\\n' | grep -oE '^(HC|AGENT)_?[A-Z_]*='"),
    ("ps -C before the columns", "ps -axCo pid,comm"),
    ("ps for a user, in one word", "ps -Upeter -o pid,comm"),
    ("ps for a user whose name holds an e", "ps -U someone -o pid,comm"),
    ("ps sorted", "ps -eo pid,etimes,comm --sort -etimes | head -5"),
    ("ps for a name", "ps -C node -o pid,comm"),
    ("ps for all, in one cluster", "ps -Aeo pid=,comm="),
    ("ps for a pid without a dash", "ps -o pid=,comm= 123"),
    ("ps names read line by line", "ps -Ao pid=,comm= | while read p c; do echo \"$p $c\"; done"),
    ("ps by a found program, names only", "$(which ps) -Ao pid,comm"),
    ("ps counted by grep", "ps -axo pid,command | grep -c node"),
    ("ps read, only the pid printed", "ps aux | while read u p rest; do echo \"$p\"; done"),
    ("ps read, only the pid used", "ps aux | grep node | while read u p rest; do kill \"$p\"; done"),
    ("pgrep -fl narrowed to the pid first", "pgrep -fl node | awk '{print $1}' | while read p; do echo \"$p\"; done"),
    ("ps read by a program in a file", "ps aux | python3 count.py"),
    ("a kill of what the typed text picks runs as typed", "ps aux | grep a.test | grep -v b.test | awk '{print $2}' | xargs kill"),
    ("a value read into a variable", "gh auth token | while read t; do curl -H \"X: $t\" https://x.example; done"),
    ("a value used by a small program", "gh auth token | python3 -c 'import sys; send(sys.stdin.read())'"),
    ("a found program", "$(which node) x.mjs"),
    ("a command word nobody can read", "$(cat p) aux"),
    ("the rewritten private listing", "(ids=$(pgrep -f node) && ps -o pid=,ppid=,etime=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\")"),
    # robustness: fail open
    ("nested too deep, no program of the list", "echo $(" * 8 + "date" + ")" * 8),
    ("nested past the reader's own depth, no program of the list", "echo $(" * 900 + "date"),
    ("empty command", ""),
    ("malformed unterminated quote", "echo 'oops stripe config"),
    ("malformed unterminated substitution", "echo $(gh auth"),
]


# Refused, and no ready list: the pattern is not plain, or the list picks its processes another way.
NOT_READY = ["ps -axo pid,command | grep " + rest for rest in (
    "'$(rm x)' | cut -c1-9", '"$X" | cut -c1-9', "`x` | cut -c1-9", "'a;b' | cut -c1-9", "-- -x | cut -c1-9", "'a.*b' | cut -c1-9", "a b.txt | cut -c1-9",
    "-v a | cut -c1-9", '"a|b" | cut -c1-9', "sk_live_abc | cut -c1-9", "my-token-x | cut -c1-9", "Zq81kd02mZ77slqPw01x | cut -c1-9")] + [
    "ps -u max -f | grep a | cut -c1-9", "ps -p 3 | grep a | cut -c1-9", "pgrep -fl -u 0 a | cut -c1-9", "ps -ef", "ps -ef | sort", "ps aux |",
]


# The two searches agents reach for first are rewritten in place, never denied (127 denials in four weeks).
MUST_REWRITE = [
    ("pgrep -fl", "pgrep -fl node", "(ids=$(pgrep -f node) && ps -o pid=,ucomm=,ppid=,etime= -p \"$(echo \"$ids\" | paste -sd, -)\")"),
    ("pgrep -af quoted", "pgrep -af 'next dev'", "(ids=$(pgrep -f 'next dev') && ps"),
    ("ps aux | grep", "ps aux | grep node", "(ids=$(pgrep -f node) && ps -o user=,pid=,pcpu=,pmem=,vsz=,rss=,tt=,stat=,etime=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\")"),
    ("ps aux | grep -i", "ps aux | grep -i node", "(ids=$(pgrep -if node) && ps"),
    ("ps aux | grep, one of two names", "ps auxww | grep 'a\\|b'", "(ids=$(pgrep -f 'a|b') && ps"),
    ("pgrep -fl in a chain", "pgrep -fl node; echo done", "(ids=$(pgrep -f node) && ps -o pid=,ucomm=,ppid=,etime= -p \"$(echo \"$ids\" | paste -sd, -)\"); echo done"),
    ("ps aux | grep in a chain", "cd /x && ps aux | grep node | grep -v grep | head -3", "cd /x && (ids=$(pgrep -f node) && ps"),
    ("two searches in a chain", "pgrep -fl a || pgrep -fl 'b c'", "|| (ids=$(pgrep -f 'b c') && ps"),
    ("ps -ef | grep -v grep", "ps -ef | grep vite | grep -v grep", "(ids=$(pgrep -f vite) && ps -o user=,pid=,ppid=,pcpu=,etime=,tt=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\")"),
    ("ps -axww", "ps -axww | grep vite", "(ids=$(pgrep -f vite) && ps -o pid=,tt=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\")"),
    # every column stays where the typed command has it, so what stands behind reads the same
    ("the number stays the second column", "ps aux | grep node | awk '{print $2}'", "(ids=$(pgrep -f node) && ps -o user=,pid=,pcpu=,pmem=,vsz=,rss=,tt=,stat=,etime=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\") | awk '{print $2}'"),
    ("a kill still meets the process, not its parent", "ps aux | grep node | grep -v grep | awk '{system(\"kill \"$2)}'", "(ids=$(pgrep -f node) && ps -o user=,pid=,pcpu=,pmem=,vsz=,rss=,tt=,stat=,etime=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\") | awk"),
    ("the program stays the second column of pgrep", "pgrep -fl node | awk '{print $2}'", "(ids=$(pgrep -f node) && ps -o pid=,ucomm=,ppid=,etime= -p \"$(echo \"$ids\" | paste -sd, -)\") | awk '{print $2}'"),
    ("a variable written elsewhere is no group", "ps aux | grep node | cut -c1-90; echo done > d.txt; ls ${D} > l.txt", ") | cut -c1-90; echo done > d.txt"),
    ("cut, never the model", "ps aux | grep node | cut -c1-150", "(ids=$(pgrep -f node) && ps -o user=,pid=,pcpu=,pmem=,vsz=,rss=,tt=,stat=,etime=,time=,ucomm= -p \"$(echo \"$ids\" | paste -sd, -)\") | cut -c1-150"),
]


def rewrite(command: str):
    payload = {"tool_name": "Bash", "tool_input": {"command": command, "description": "d"}}
    p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True, capture_output=True)
    out = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}
    return out


def run(command: str) -> str:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    try:
        p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "CRASH: over 30 s, and past the hook's time a command passes"
    if p.returncode != 0:
        return f"CRASH rc={p.returncode} {p.stderr[-200:]}"
    if not p.stdout.strip():
        return ""
    out = json.loads(p.stdout)["hookSpecificOutput"]
    return out.get("permissionDecisionReason") or "REWRITE " + out.get("updatedInput", {}).get("command", "")


def main() -> int:
    failures, passes = [], 0
    for label, cmd, expect in MUST_FIRE:
        reason = run(cmd)
        if reason and not reason.startswith("CRASH") and expect in reason:
            passes += 1
        else:
            failures.append(f"MUST FIRE: {label}: {cmd!r} -> {reason[:120]!r}")
    for label, cmd in MUST_NOT_FIRE:
        reason = run(cmd)
        if not reason:
            passes += 1
        else:
            failures.append(f"MUST NOT FIRE: {label}: {cmd!r} -> {reason[:120]!r}")
    for label, cmd, expect in MUST_REWRITE:
        out = rewrite(cmd)
        new = out.get("updatedInput", {})
        if (expect in new.get("command", "") and "same match" not in out["additionalContext"] and "permissionDecision" not in out and new.get("description") == "d"
                and not run(new["command"])):
            passes += 1
        else:
            failures.append(f"MUST REWRITE: {label}: {cmd!r} -> {json.dumps(out)[:160]}")
    for cmd in NOT_READY:
        reason = run(cmd)
        if reason.startswith("Blocked") and "ucomm=" not in reason:
            passes += 1
        else:
            failures.append(f"MUST NOT BE READY: {cmd!r} -> {reason[:200]!r}")
    # The finer reading breaks: refused when the text names a program of the list.
    broken = GUARD.read_text().replace("def _named(cmd):\n", "def _named(cmd):\n    raise IndexError\n", 1)
    for cmd, stopped in (("gh auth token", True), ("ps aux", True), ("ps eww -o pid,comm", True), ("ls", False)):
        p = subprocess.run([sys.executable, "-c", broken.replace("__file__", repr(str(GUARD)))], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                           text=True, capture_output=True)
        if ('"deny"' in p.stdout) == stopped and not p.returncode:
            passes += 1
        else:
            failures.append(f"BROKEN FINER READING: {cmd!r} -> rc={p.returncode} {p.stdout[:120]!r} {p.stderr[-120:]!r}")
    # The list ends as the search ends, so `&&` and `||` behind it still tell a match from none (programs of our own stand for the real ones).
    with tempfile.TemporaryDirectory() as folder:
        for name, body in (("pgrep", 'case "$2" in none) exit 1;; esac; printf "11\\n12\\n"'), ("ps", 'echo "list $4"')):
            (Path(folder) / name).write_text("#!/bin/sh\n" + body + "\n")
            (Path(folder) / name).chmod(0o755)
        for name, said in (("some", "list 11,12\nup\n"), ("none", "down\n")):
            for shell in ("bash", "zsh"):
                for typed in (f"ps aux | grep {name} && echo up || echo down", f"pgrep -fl {name} && echo up || echo down", f"(ps aux | grep {name}) && echo up || echo down"):
                    new = rewrite(typed).get("updatedInput", {}).get("command", "exit 9")
                    if not shutil.which(shell):
                        continue
                    p = subprocess.run([shell, "-c", new], text=True, capture_output=True, env={**os.environ, "PATH": folder + os.pathsep + os.environ["PATH"]})
                    if p.stdout == said:
                        passes += 1
                    else:
                        failures.append(f"END OF THE SEARCH: {shell}: {typed!r} -> {new[:80]!r} {p.stdout!r} {p.stderr[:80]!r}")
    # Non-Bash tools and a garbage payload are never touched.
    for raw in ('{"tool_name": "Read", "tool_input": {"command": "gh auth token"}}', "not json"):
        p = subprocess.run([sys.executable, str(GUARD)], input=raw, text=True, capture_output=True)
        if p.returncode == 0 and not p.stdout.strip():
            passes += 1
        else:
            failures.append(f"MUST FAIL OPEN: {raw[:40]!r} -> rc={p.returncode} out={p.stdout[:80]!r}")
    for f in failures:
        print(f)
    print(f"{passes} pass, {len(failures)} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
