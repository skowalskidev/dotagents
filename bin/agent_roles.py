#!/usr/bin/env python3
"""Agent roles from contracts/agent_roles.json, the one source (who owns what, where an out-of-scope
message goes).

  agent_roles.py show            every role: space, owns, routes down, escalates to
  agent_roles.py route <role> <topic words...>
                                 which role owns a topic for a message typed in <role>'s space: prints
                                 "handle", "up <role>" or "down <role>"
"""
import json
import sys
from pathlib import Path

ROLES_FILE = Path(__file__).resolve().parent.parent / "contracts" / "agent_roles.json"


def load(path=ROLES_FILE):
    data = json.loads(Path(path).read_text())
    return {r["role"]: r for r in data["roles"]}


def route(roles, role, topic):
    """'handle' when role owns topic, 'down <r>' when it routes topic to a child role, else 'up <target>'."""
    topic = topic.lower()
    me = roles[role]
    for key, target in me.get("routes_down", {}).items():
        if key.lower() in topic:
            return f"down {target}"
    if role == "orchestrator":
        return "handle"
    if any(word in topic for own in me["owns"] for word in _keywords(own)):
        return "handle"
    return f"up {me['escalates_to']}"


def _keywords(text):
    return [w for w in text.lower().replace(",", " ").replace(":", " ").split() if len(w) > 4] or [text.lower()]


def main(argv):
    roles = load()
    if argv[:1] == ["route"] and len(argv) >= 3:
        print(route(roles, argv[1], " ".join(argv[2:])))
        return 0
    for name, r in roles.items():
        print(f"{name}: space={r['space']} owns={'; '.join(r['owns'])} down={r['routes_down'] or '-'} "
              f"up={r['escalates_to'] or '-'} talks_to_simon={r['talks_to_simon']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
