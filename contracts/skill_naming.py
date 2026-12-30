"""How Simon's own skills are named, as data.

The shape is `<group>-<what-it-does>`. Group first, because the group is what you filter the slash
menu on. Registered old command names below are excluded from canonical skill counts.

Why the tail stays long
-----------------------
Two naming rules, and for a skill they point the same way.

**Intention-revealing names** (Martin, Clean Code ch.2): the name says why the thing exists and what
it does, so nobody opens the implementation to find out. `eyeball` fails that on its own.

**Length proportional to scope** (Pike, Notes on Programming in C; the same rule in Uncle Bob's
"the length of a variable name should be proportional to its scope"): a loop index is `i` because
its declaration is one line away. A skill sits in a global menu with no surrounding context at all,
so it earns a long evocative name.

That second rule is also the limit: a shared helper used in rich local context can be generic. Long
is not automatically better. Clarity is the goal and length is the consequence, not the target. The
full statement lives in `references/code-best-practices.md`, which owns naming for the whole config.

Adding a group is a one-line edit here. `hooks/config-contract.test.py` reads this file and fails
when a skill matches nothing, so a loosely-named skill is caught the day it lands rather than
quietly widening the flat list this was built to fix.
"""

# prefix -> what belongs in it. The trailing hyphen is part of the prefix.
PREFIXES: dict[str, str] = {
    "agent-config-": "Changes ~/.agents itself: its rules, skills, contracts or sync.",
    "work-": "Starting or running a piece of work: scoping, planning, executing, parallelising.",
    "plan-": "Researching and deciding BEFORE building: gathering evidence, comparing options, ranking an approach.",
    "ship-": "Getting a change out and reporting on it: PR, review, the end report.",
    "test-": "Verifying something behaves: driving the UI, pacing a human through a flow.",
    "monitor-": "Watching live production read-only: daily health, capacity, errors and conversion.",
    "maintenance-code-": "Improving code that already exists: cleanup, performance.",
    "setup-": "Setting up a machine, project or account so agents can work there: connectors, credentials, remote boxes.",
    "meta-": "About Simon's own work, his dev environment, and how his config's skills are used rather "
             "than a single code change: reporting what he did, housekeeping his workspaces, or routing "
             "a task to the right skills.",
}

# Skills allowed to carry no prefix. An exception has to be declared here rather than just happening.
# Keep this near-empty: every entry is a skill that will not be found by filtering the menu.
UNPREFIXED: set[str] = {"orchestrator-status"}

# Old command names, not additional skills. All inventory readers use this one map.
# Targets are canonical, never another old name. Folder stubs use the template below.
OLD_NAMES: dict[str, str] = {
    "sk:work-no-pc-blocks-be-bold": "sk:work-uncensored",  # b6be436d
    "sk:meta-orchestrator-all-sessions-and-machines": "sk:orchestrator-status",  # b0cb507c
    "sk:claude-config-metrics-self-analysis": "sk:agent-config-metrics-self-analysis",  # 4c8833a1
    "sk:claude-config-self-development-research": "sk:agent-config-self-development-research",  # 4c8833a1
    "sk:claude-config-self-optimize-analysis-after-run": "sk:agent-config-self-optimize-analysis-after-run",  # 4c8833a1
    "sk:claude-config-sync": "sk:agent-config-sync",  # 4c8833a1
    "sk:claude-config-update": "sk:agent-config-update",  # 4c8833a1
    "sk:meta-dotclaude-copilot-make-best-decision": "sk:meta-dotagents-copilot-make-best-decision",  # 4c8833a1
    "sk:meta-dotclaude-copilot-start-here-for-any-task": "sk:meta-dotagents-copilot-start-here-for-any-task",  # 4c8833a1
    "sk:work-gauntlet-loop": "sk:work-full-detailed-workflow",  # ee6e079e
    "sk:test-acceptance-review-conveyor-belt": "sk:meta-reviewer-conveyor-belt-review-priority-queue",  # 5f59612f
    "sk:ship-screenshot-changes-advanced": "sk:ship-screenshot-changes",  # efb32926
    "sk:work-reply-in-full-before-after-artifact": "sk:work-ask-reply-in-full-before-after-artifact",  # 7d168bb4
}

OLD_NAME_SKILL = "---\nname: {name}\ndescription: Renamed.\n---\nRun /{target} with the same arguments.\n"

OLD_NAME_MANUAL_SKILL = "---\nname: {name}\ndescription: Renamed.\ndisable-model-invocation: true\n---\nOnly when the user invoked this old command, read ../{target_name}/SKILL.md relative to this folder and follow it with the same arguments. Do not call the Skill tool for the target or start this workflow on your own.\n"


def old_name_skill(name, target, target_metadata):
    """Derive the forwarding page from its canonical target's existing start rule."""
    manual = str(target_metadata.get('disable-model-invocation', '')).casefold() in ('true', 'yes', 'on', '1')
    template = OLD_NAME_MANUAL_SKILL if manual else OLD_NAME_SKILL
    return template.format(name=name, target=target, target_name=target.split(':', 1)[1])
