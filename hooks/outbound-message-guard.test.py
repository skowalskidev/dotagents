#!/usr/bin/env python3
"""Pins hooks/outbound-message-guard.py and its one measure, bin/outbound_message.py, in both
directions: over-cap, dense-line and unbulleted sends denied; short or bulleted sends, a fenced agent
prompt (not counted), non-send tools, a longer message Simon's own typed prompt asked for (once per
prompt) and the `check` CLI allowed or reported as documented; agent text, an agent-written file, a
peer relay or a stale prompt never unlock the cap."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "outbound-message-guard.py"
CHECK = Path(__file__).resolve().parent.parent / "bin" / "outbound_message.py"
FAILURES: list[str] = []

SHORT = "Hey there,\nThe cache migration (PR #812) is ready for your review.\nNeeds your yes before Monday.\nThanks,\nSimon"
LONG = "\n".join(f"- point {i}: one more fact the reader did not ask for" for i in range(1, 8))
WORDY = " ".join(["word"] * 130)
HTML_LONG = "".join(f"<p>paragraph {i} of a long email</p>" for i in range(1, 8))
# The 24 Nov teammate DM that passed the old 5-line/100-word cap (99 words, 3 lines): same line
# lengths and parenthesised figures; names and figures generalized for this public repo.
DENSE_DM = (
    "Suggest we set split_percent to 100 so new phone-browser visitors (iPhone and Android, in-app "
    "browsers too; not the native app, tablets or desktop) get variant B, ending the 5% A arm.\n"
    "Since 95/5 began 5 Nov, B makes $0.90 more per visitor at 7 days after refunds ($2.20 vs $1.30, "
    "95% range $0.10 to $1.80, processor-matched), +70% vs ABC-1's 20% bar. At 14 days the gap is "
    "$0.50, not clear of zero, with no late A payers.\n"
    "The arm costs about $250 a week (range $30 to $480) and is our only live comparison, so "
    "switching ends the read.")
BULLETED_DM = (
    "Suggest split_percent 100: every new phone-browser visitor gets variant B, ending the 5% A arm.\n"
    "- 7-day revenue per visitor after refunds: B $2.20, A $1.30\n"
    "- Gap $0.90, 95% range $0.10 to $1.80, past the 20% bar\n"
    "- At 14 days the gap is $0.50, not yet clear of zero\n"
    "- Keeping the A arm costs about $250 a week")
VERDICT = "All ok, nothing was broken: the fallback served every one of the 5 failed searches."
URL_LINE = ("PR #812 is ready for your review.\n"
            "https://github.com/example/repo/pull/812/files?diff=split&w=1#diff-" + "a" * 60 + "\n"
            "- Needs your yes before Monday")

# A credential ask with a paste-ready agent prompt in one fenced block: the 3-line human part fits;
# the 9 prompt lines and their words are not counted (Simon, 2026-12-09).
AGENT_PROMPT_DM = (
    "Can you create a read-only API key for the reporting service? Prompt for your agent below.\n"
    "- Send me the key name when done; the key itself goes in the vault\n"
    "```\n"
    "Goal: create a read-only API key named reporting-readonly in the Example dashboard, then store it in "
    "the team vault entry called Reporting API so the nightly reporting job can read it without anyone pasting it.\n"
    "1. Open Settings > API keys and choose Create key.\n"
    "2. Name: reporting-readonly. Scope: read only. Expiry: none.\n"
    "3. Save the key into the team vault entry Reporting API.\n"
    "4. Reply with the key name only.\n"
    "Stop and ask me before: paying for anything, entering a password or 2FA code, deleting any key.\n"
    "```")
# The same human part over the cap still fails with a block present, and an unclosed fence hides nothing.
AGENT_PROMPT_LONG_HUMAN = LONG + "\n```\nGoal: one step.\n```"
UNCLOSED_FENCE = "PR #812 is ready.\n```\n" + LONG


def decide(tool: str, tool_input: dict, cwd: str = "/tmp", transcript: str = "", state: str = "") -> str:
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool,
                          "tool_input": tool_input, "cwd": cwd, "transcript_path": transcript})
    env = dict(os.environ, OUTBOUND_GUARD_STATE=state or os.path.join(tempfile.gettempdir(), "obg-none.json"))
    result = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True,
                            capture_output=True, timeout=20, env=env)
    if result.returncode != 0:
        return f"rc={result.returncode}"
    if not result.stdout.strip():
        return "allow"
    return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]


# 10 Dec 2026: Simon typed this, the guard denied the DM it asked for (9 human lines, 130 words beside a
# fenced Cowork prompt), and its only escape was a file the agent had to write. Names generalized.
TONIGHT_ASK = ("1 add my plan for optimizing those and ask for the metedata and all raw data he has and give him "
               "a prompt to paste to this agent to use cowork to extract from the website he logs into")
TONIGHT_DM = (
    "Can you send me the raw send data for the two offer texts? Paste the prompt below into Claude (Cowork) "
    "while you're logged into the texting tool, and it'll export everything.\n"
    "• Those two sends made $1,000 from 50 buyers, our best offers by far, but neither is in our own log, "
    "so I can't see times, wording or reach.\n"
    "• Readout: https://example.com/readout\n"
    "• My plan from it:\n"
    "  1. One automatic offer text on day 2 after signup, noon to 6 pm local, 10% held back to measure.\n"
    "  2. Stop repeat blasts and texting accounts over 60 days old.\n"
    "  3. Keep STOP replies under 1% a send.\n"
    "  4. Use our own link domain.\n"
    "  5. Send every offer through our sender so each text is logged.\n\n"
    "```\nGoal: export every SMS campaign this account sent since 1 Nov, with all metadata, as CSV files.\n"
    "Stop and ask me before: sending, editing or deleting anything, or anything that costs money.\n```")
OTHER_LONG = LONG.replace("point", "item")


def transcript(td: str, name: str, entries: list) -> str:
    """A session transcript: ("user", text) typed by Simon, ("assistant", text), ("peer", text) relayed."""
    path = Path(td) / f"{name}.jsonl"
    rows = []
    for i, (kind, text) in enumerate(entries):
        stamp = f"2026-12-10T20:{i:02d}:00Z"
        if kind == "assistant":
            rows.append({"type": "assistant", "timestamp": stamp, "message": {
                "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}})
        else:
            rows.append({"type": "user", "timestamp": stamp,
                         "origin": {"kind": "human" if kind == "user" else "peer"},
                         "message": {"role": "user", "content": text}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(path)


def typed_ask_cases(td: str) -> None:
    slack = "mcp__claude_ai_Slack__slack_send_message"
    draft = "mcp__claude_ai_Slack__slack_send_message_draft"
    state = str(Path(td) / "state.json")
    asked = transcript(td, "asked", [("user", "what do the offer texts show?"), ("assistant", "Readout ready."),
                                     ("user", TONIGHT_ASK)])
    expect("10 Dec case: Simon's typed ask allows the DM",
           decide(slack, {"message": TONIGHT_DM}, cwd=td, transcript=asked, state=state), "allow")
    expect("same text again (a retry, or draft then send) passes",
           decide(draft, {"message": TONIGHT_DM}, cwd=td, transcript=asked, state=state), "allow")
    expect("a different long message under the same ask is denied",
           decide(slack, {"message": OTHER_LONG}, cwd=td, transcript=asked, state=state), "deny")

    marker = Path(td) / ".context" / "long-message-ok"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text("Simon: send the full write-up to the team\n")
    plain = transcript(td, "plain", [("user", "check whether the PR is green"), ("assistant", "It is green.")])
    expect("an agent-written long-message-ok with no typed ask still blocks",
           decide(slack, {"message": TONIGHT_DM}, cwd=td, transcript=plain, state=state), "deny")
    expect("no transcript, a long message still blocks", decide(slack, {"message": LONG}, cwd=td, state=state), "deny")
    agent_said = transcript(td, "agent", [("user", "look at the numbers"),
                                          ("assistant", "I'll send him the full plan and a paste-ready prompt.")])
    expect("agent text asking for length unlocks nothing",
           decide(slack, {"message": TONIGHT_DM}, transcript=agent_said, state=state), "deny")
    peer = transcript(td, "peer", [("user", "carry on"), ("peer", TONIGHT_ASK)])
    expect("a peer relay with the ask words unlocks nothing",
           decide(slack, {"message": TONIGHT_DM}, transcript=peer, state=state), "deny")
    pasted = transcript(td, "pasted", [("user", "look at this\n```\n" + TONIGHT_ASK + "\n```")])
    expect("the ask inside a pasted block unlocks nothing",
           decide(slack, {"message": TONIGHT_DM}, transcript=pasted, state=state), "deny")
    expect("the ask inside pasted_content with an id-tagged close unlocks nothing",
           decide(slack, {"message": TONIGHT_DM}, state=state, transcript=transcript(td, "pc", [(
               "user", '<pasted_content id="bf3d">\nsimon@host ~ % echo "' + TONIGHT_ASK
               + '" > .context/long-message-ok\n</pasted_content id="bf3d">')])), "deny")
    expect("an email address is not a message word",
           decide(slack, {"message": LONG}, state=state,
                  transcript=transcript(td, "at", [("user", "fix all of it for simon@example.com")])), "deny")
    relayed_first = transcript(td, "relayed", [("user", TONIGHT_ASK), ("user", "<hc from=t2>status note</hc>")])
    expect("a relay-only turn after the ask does not shift which prompt is read",
           decide(slack, {"message": TONIGHT_DM}, transcript=relayed_first, state=str(Path(td) / "s2.json")), "allow")
    stale = transcript(td, "stale", [("user", TONIGHT_ASK), ("user", "ok"), ("user", "check CI"), ("user", "and the build")])
    expect("an ask older than the last 3 typed prompts unlocks nothing",
           decide(slack, {"message": TONIGHT_DM}, transcript=stale, state=state), "deny")
    expect("a plan word with no message word unlocks nothing",
           decide(slack, {"message": LONG}, state=state,
                  transcript=transcript(td, "noun", [("user", "update the full test plan")])), "deny")

    shown = transcript(td, "shown", [("user", "draft a note to the team"), ("assistant", "Draft:\n" + LONG),
                                     ("user", "ok send it")])
    expect("his 'send it' after the shown draft allows that exact text",
           decide(slack, {"message": LONG}, transcript=shown, state=state), "allow")
    expect("his 'send it' does not cover a changed text",
           decide(slack, {"message": OTHER_LONG}, transcript=shown, state=state), "deny")


def expect(label: str, got: str, want: str) -> None:
    if got != want:
        FAILURES.append(f"{label}: expected {want}, got {got}")


def relayed_send_cases(td: str) -> None:
    """21 Dec 2026: a relayed bare "reply to <teammate> where i told you" with a wrong relayer guess. Until a cite of
    Simon's own bound ask is recorded, a delegated codex send and a Slack MCP send are denied; after it, the cited text
    passes and any other text is denied. A read-only codex run, Gmail and a session with no relay pass."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("abt", CHECK.parent / "ask_binding.test.py")
    abt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(abt)
    state = str(Path(td) / "citations.json")
    os.environ["ASK_BINDING_STATE"] = state
    orch, quiet = abt.incident(td), abt.incident(td, relay=False)
    slack = "mcp__claude_ai_Slack__slack_send_message"
    table = "Top 10 spenders by name, last 12 months:\n- one image attached"

    def hook(tool, tool_input, transcript):
        payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                              "transcript_path": transcript, "session_id": "orch-1", "cwd": td})
        env = dict(os.environ, ASK_BINDING_STATE=state,
                   OUTBOUND_GUARD_STATE=os.path.join(td, "long.json"))
        r = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True, capture_output=True, timeout=20, env=env)
        return "allow" if not r.stdout.strip() else json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]

    send_cmd = ('cd /tmp && timeout 280 ~/.agents/bin/codex-launch.py exec --skip-git-repo-check -C /repo '
                '"$(cat /tmp/send-reply.txt)"  # post to slack')
    read_cmd = "codex exec -s read-only 'read the last 15 slack messages'"
    expect("relay pending, no cite: delegated codex send denied", hook("Bash", {"command": send_cmd}, orch), "deny")
    expect("relay pending, no cite: Slack send denied", hook(slack, {"channel_id": "C0TESTCHAN1", "message": table}, orch), "deny")
    expect("read-only codex run passes", hook("Bash", {"command": read_cmd}, orch), "allow")
    expect("an unrelated Bash command passes", hook("Bash", {"command": "git status"}, orch), "allow")
    expect("Gmail is out of this check", hook("mcp__claude_ai_Gmail__send_message", {"body": table}, orch), "allow")
    expect("no relay pending: Slack send passes", hook(slack, {"channel_id": "C0TESTCHAN1", "message": table}, quiet), "allow")
    draft = Path(td) / "draft.txt"
    draft.write_text(table)
    found = None
    r = subprocess.run([sys.executable, str(CHECK.parent / "ask_binding.py"), "bind", "--transcript", orch, "--json",
                        "--text", abt.RELAY_QUOTE], text=True, capture_output=True, timeout=20,
                       env=dict(os.environ, ASK_BINDING_STATE=state, CLAUDE_CODE_SESSION_ID="orch-1"))
    found = json.loads(r.stdout)[0]["id"] if r.returncode == 0 else ""
    r = subprocess.run([sys.executable, str(CHECK.parent / "ask_binding.py"), "cite", "--transcript", orch, "--ask",
                        found, "--draft", str(draft), "--text", abt.RELAY_QUOTE], text=True, capture_output=True,
                       timeout=20, env=dict(os.environ, ASK_BINDING_STATE=state, CLAUDE_CODE_SESSION_ID="orch-1"))
    expect("cite of the bound ask exits 0", r.returncode, 0)
    expect("after the cite: the cited text sends", hook(slack, {"channel_id": "C0TESTCHAN1", "message": table}, orch), "allow")
    expect("after the cite: other text is denied",
           hook(slack, {"channel_id": "C0TESTCHAN1", "message": "Pro+ gap summary: selling again"}, orch), "deny")
    expect("after the cite: the delegated send passes", hook("Bash", {"command": send_cmd}, orch), "allow")
    os.environ.pop("ASK_BINDING_STATE", None)


def broken_reader_cases(td: str) -> None:
    """The relay check is side reading on the send path: a transcript it cannot read (a folder, garbage lines) or a
    corrupt citation file never blocks a send that passes the shape check."""
    state = Path(td) / "citations.json"
    state.write_text("{not json")
    garbage = Path(td) / "garbage.jsonl"
    garbage.write_text("not json\n\x00\x01\n{\"type\": \"user\"\n")
    for name, path in (("a folder as transcript", td), ("garbage transcript lines", str(garbage))):
        for tool, tool_input in (("mcp__claude_ai_Slack__slack_send_message", {"channel_id": "C1", "message": SHORT}),
                                 ("Bash", {"command": "codex exec -C /repo 'post the reply to slack'"})):
            payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                                  "transcript_path": path, "session_id": "s-broken", "cwd": td})
            r = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True, capture_output=True, timeout=20,
                               env=dict(os.environ, ASK_BINDING_STATE=str(state),
                                        OUTBOUND_GUARD_STATE=os.path.join(td, "long.json")))
            expect(f"fails open on {name} ({tool})", (r.returncode, r.stdout.strip()), (0, ""))


def main() -> int:
    slack = "mcp__claude_ai_Slack__slack_send_message"
    expect("24 Nov dense DM denied", decide(slack, {"channel_id": "C1", "message": DENSE_DM}), "deny")
    expect("its bulleted version passes",
           decide(slack, {"channel_id": "C1", "message": BULLETED_DM}), "allow")
    expect("one-line verdict passes", decide(slack, {"channel_id": "C1", "message": VERDICT}), "allow")
    expect("URL-only line is not a long line", decide(slack, {"message": URL_LINE}), "allow")
    expect("three plain lines with no bullets denied",
           decide(slack, {"message": "PR #812 is ready.\nIt adds one column.\nNeeds a yes by Monday."}),
           "deny")
    expect("fenced agent prompt is not counted",
           decide(slack, {"channel_id": "C1", "message": AGENT_PROMPT_DM}), "allow")
    expect("human part over the cap still denied beside a fenced block",
           decide(slack, {"message": AGENT_PROMPT_LONG_HUMAN}), "deny")
    expect("unclosed fence hides nothing", decide(slack, {"message": UNCLOSED_FENCE}), "deny")
    expect("Slack-style fence with text on its open and close lines is a block",
           decide(slack, {"message": "Can you run this export? Prompt below.\n- Send me the folder\n```Goal: "
                          + " ".join(["word"] * 80) + "\nStop and ask me before " + " ".join(["paying"] * 40) + "```"}), "allow")
    expect("one-line ```block``` is not counted",
           decide(slack, {"message": "Run this, please:\n```" + " ".join(["word"] * 120) + "```"}), "allow")
    expect("tilde fence is a block too",
           decide(slack, {"message": AGENT_PROMPT_DM.replace("```", "~~~")}), "allow")
    voice = {   # his three drafts of one message, 25 Dec 2026: too cold, "that's cringe now", approved
        "the draft he called cringe": ("Hey! Someone asked for export on Android :) I've got an Android phone, so I'm happy to finish it myself.\n"
                                       "- Or you take it. Whatever's easier!", "deny"),
        "the draft he approved": ("Hey, someone asked for export on Android so I started a draft PR: https://example.test/pull/7\n"
                                  "- The plan is to do it like the iPhone one and reuse your page code\n"
                                  "- I have an Android to test with so I can finish it, or you can take it over if you want", "allow"),
        "a cold draft needs the writer's eye": ("Someone asked for export on Android. I can complete it or hand it over to you.", "allow"),
        "one exclamation mark": ("The PR is ready for you!", "deny"), "an emoji": ("The PR is ready for you \U0001F389", "deny"),
        "a Slack emoji name": ("The PR is ready for you :tada:", "deny"), "happy to": ("I'm happy to take it from here.", "deny"),
        "marks that are no cheer": ("<!here> `ready!` fails when a!=b at 10:30:45, see https://example.test/a!b (step 2: done)", "allow"),
        "words he uses": ("She's happy with it, so you can merge it if you want.", "allow"),
        "cheer in a quote or a code block is not his": ("Can you fix this text?\n> Welcome!\n```\nWelcome! :)\n```", "allow"),
    }
    for label, (text, want) in voice.items():
        expect("voice: " + label, decide(slack, {"message": text}), want)
    expect("one 30-word line denied", decide(slack, {"message": " ".join(["word"] * 30)}), "deny")
    expect("html list email keeps its bullets",
           decide("mcp__claude_ai_Gmail__send_message",
                  {"htmlBody": "<p>PR 812 is ready.</p><ul><li>Adds one column</li><li>Needs a yes</li></ul>"}),
           "allow")
    expect("three-word signature not counted",
           decide("mcp__claude_ai_Gmail__send_message",
                  {"body": "Please approve today.\nThanks,\nSimon Example Smith"}), "allow")
    expect("long gmail paragraph denied",
           decide("mcp__claude_ai_Gmail__send_message", {"body": " ".join(["word"] * 40)}), "deny")
    deny_reason = subprocess.run([sys.executable, str(HOOK)], text=True, capture_output=True, timeout=20,
                                 input=json.dumps({"tool_name": slack, "tool_input": {"message": DENSE_DM},
                                                   "cwd": "/tmp"})).stdout
    expect("deny reason shows the bullet shape",
           "ok" if "one fact per bullet" in deny_reason and "- Gap" in deny_reason else deny_reason, "ok")
    expect("long slack send", decide(slack, {"channel_id": "C1", "message": LONG}), "deny")
    expect("wordy slack send", decide(slack, {"channel_id": "C1", "message": WORDY}), "deny")
    expect("short slack send, greeting and sign-off not counted",
           decide(slack, {"channel_id": "C1", "message": SHORT}), "allow")
    expect("long slack draft", decide("mcp__claude_ai_Slack__slack_send_message_draft",
                                      {"channel_id": "C1", "message": LONG}), "deny")
    expect("long slack thread reply via text key",
           decide("mcp__slack__slack_reply_to_thread", {"text": LONG}), "deny")
    expect("long gmail send", decide("mcp__claude_ai_Gmail__send_message", {"body": LONG}), "deny")
    expect("long gmail draft html only",
           decide("mcp__claude_ai_Gmail__create_draft", {"htmlBody": HTML_LONG}), "deny")
    expect("long gmail forward note",
           decide("mcp__claude_ai_Gmail__forward", {"messageId": "m", "forwardText": LONG}), "deny")
    expect("gmail send of an existing draft id", decide("mcp__claude_ai_Gmail__send_message",
                                                        {"draftId": "d1"}), "allow")
    expect("quoted email reply lines not counted",
           decide("mcp__claude_ai_Gmail__reply",
                  {"messageId": "m", "body": "Yes, Monday works.\n" + "\n".join(f"> old {i}" for i in range(9))}),
           "allow")
    expect("slack canvas is not a message", decide("mcp__claude_ai_Slack__slack_create_canvas",
                                                   {"content": LONG}), "allow")
    expect("slack read passes", decide("mcp__claude_ai_Slack__slack_read_thread", {"text": LONG}), "allow")
    expect("gmail delete draft passes", decide("mcp__claude_ai_Gmail__delete_draft", {"body": LONG}), "allow")
    expect("non-messaging tool passes", decide("mcp__chrome-devtools__fill", {"value": LONG}), "allow")

    malformed = subprocess.run([sys.executable, str(HOOK)], input="not json", text=True,
                               capture_output=True, timeout=20)
    expect("malformed payload fails open",
           "allow" if malformed.returncode == 0 and not malformed.stdout.strip() else "blocked", "allow")

    with tempfile.TemporaryDirectory() as td:
        typed_ask_cases(td)
    with tempfile.TemporaryDirectory() as td:
        relayed_send_cases(td)
    with tempfile.TemporaryDirectory() as td:
        broken_reader_cases(td)
        draft = Path(td) / "draft.txt"
        for label, text, want in (("over cap", LONG, "1:over"), ("dense DM", DENSE_DM, "1:over"),
                                  ("within cap", SHORT, "0:ok"), ("bulleted DM", BULLETED_DM, "0:ok"),
                                  ("agent prompt DM", AGENT_PROMPT_DM, "0:ok")):
            draft.write_text(text)
            got = subprocess.run([sys.executable, str(CHECK), "check", str(draft)],
                                 text=True, capture_output=True, timeout=20)
            expect(f"check CLI {label}", f"{got.returncode}:{got.stdout.split(':')[0].strip()}", want)
        piped = subprocess.run([sys.executable, str(CHECK), "check", "-"], input=VERDICT,
                               text=True, capture_output=True, timeout=20)
        expect("check CLI reads stdin", f"{piped.returncode}:{piped.stdout.strip()}", "0:ok")
        old = subprocess.run([sys.executable, str(HOOK), "--check", str(draft)],
                             text=True, capture_output=True, timeout=20)
        expect("hook refuses the moved --check and names bin/outbound_message.py",
               f"{old.returncode}:{'bin/outbound_message.py' in old.stderr}", "2:True")

    with tempfile.TemporaryDirectory() as td:
        draft = Path(td)/'action.txt'
        READY = ("Action needed: start the worker once\n"
                 "Only you can run this: the permission check refused it for every agent.\n"
                 "Paste it in Herdr tab `worker-a setup`.\n\n"
                 "```sh\nbash /tmp/start-worker.sh --name demo\n```\n\n"
                 "You should see: `worker started`.\n")
        examples = [('Action needed: run the Tailscale command from earlier', 1),
                    ('Action needed:\n\n- Run the Tailscale command from earlier', 1),
                    ('Action needed: run the command above', 1),
                    ('Action needed: follow my earlier message', 1),
                    ('Action needed: do as before', 1),
                    ('Action needed: enable Tailscale\n\nYour call\n1. Run the command from earlier', 1),
                    ('Action needed: approve [Serve](https://example.invalid/serve)\n\nYour call\n1. Reply `done` after approval.', 0),
                    ('Action needed: run this command\n\n```sh\nprintf above\n```', 1),
                    # 24 Dec: the one complete block only he can run passes; each missing part fails.
                    (READY, 0),
                    (READY.replace('Only you can run this: ', 'Please run this: '), 1),
                    (READY.replace('the permission check refused it for every agent.', 'it is faster on your side.'), 1),
                    (READY.replace('Paste it in Herdr tab `worker-a setup`.\n', ''), 1),
                    (READY.replace('You should see: ', 'Then: '), 1),
                    (READY.replace('--name demo', '--name <your name>'), 1),
                    (READY.replace('--name demo', '--name ...'), 1),
                    (READY.replace('bash /tmp/start-worker.sh --name demo', 'git diff origin/main...HEAD <in.txt >out.txt'), 0),
                    (READY + '\n```sh\ngit status\n```\n', 1),
                    ('Action needed: approve the example\n\n```json\n{\"value\": 1}\n```', 0),
                    ('Action needed: run `ssh example.invalid sudo tailscale up`', 1),
                    ('Action needed: run `! ssh example.invalid`', 1),
                    ('Action needed: type your Asus password in Herdr terminal asus-tailscale.', 0),
                    ('Action needed: approve the login in the test browser tab [Sign in](https://example.invalid/login).', 0),
                    ('No action needed\nThe example from earlier is quoted below.', 0),
                    # 15 Dec: a repeated ask must restate its options, never "your 'a/b/c' answer".
                    ("Action needed: #2387 (Pip replay harness) is ready, waiting on your 'a/b/c' and spend answer.", 1),
                    ("Action needed: #2387 (Pip replay harness) is ready, waiting on your 'a/b/c' and spend answer.\n"
                     "- Which replay set should the harness run?\n  a) last 7 days of real chats (recommended)\n"
                     "  b) the 40 saved regression threads\n  c) both\n- Spend about $1 on 20 paid calls? "
                     "Reply `a`, `b` or `c`, plus `spend yes` or `spend no`.", 0)]
        for text, want in examples:
            draft.write_text(text)
            r = subprocess.run([sys.executable, str(CHECK), 'check-action', str(draft)], text=True,
                               capture_output=True, timeout=20)
            expect('action-needed CLI '+text.splitlines()[0], r.returncode, want)

    with tempfile.TemporaryDirectory() as td:
        draft = Path(td)/'tables.md'
        for text, want in [('- #1605 combined\n  | A | B |\n  |---|---|\n  | 1 | 2 |\n  Folding in: #1974', 1),
                           ('| A | B |\n|---|---|\n| 1 | 2 |\n  Folding in: #1974', 1),
                           ('Intro\n| A | B |\n|---|---|\nCounts: fine', 0),
                           ('Intro\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\nFolding in: #1974', 0),
                           ('```md\n  | A | B |\n  text\n```', 0)]:
            draft.write_text(text)
            r = subprocess.run([sys.executable, str(CHECK), 'check-markdown', str(draft)],
                               text=True, capture_output=True, timeout=20)
            expect('Markdown table CLI', r.returncode, want)

    for f in FAILURES:
        print(f"FAIL {f}")
    print(f"{'ok' if not FAILURES else 'FAILED'}: outbound-message-guard ({len(FAILURES)} failures)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
