# Before your last report and the cleanup

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/process.md`

### Clean up after yourself

- Other sessions and Simon use this machine too. Leave nothing of yours running or lying around at the end (processes, ports, scratch,
  worktrees, containers, simulators, branches, Herdr spaces), and see on the disk or the port that it is gone:
  a branch deleted on GitHub still stands here. Keep build caches and the
  warmed `agent` simulator. `references/dev-server-hygiene.md` § Track what you started, `/sk:meta-cleanup-worktrees`.
- A key, login or permission he gave stays: a test stops using it, nothing removes it (`references/connectors-setup.md` § Secret homes).
