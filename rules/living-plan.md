# One record per session

Goal: nothing he asked is lost over a tangent, a restart or a compaction. Keep one current record,
`.context/<slug>-plan.md` (`python3 ~/.agents/bin/workflow-dashboard.py init --root .`), sized to the job: every ask and
standing order goes in when it comes and stays until it is done, across all work in flight. A second plan or a stale one is how asks get lost.
Build its page only when he asks. A delegated worker (`AGENT_DELEGATED_WORKER=1`) writes none of it and returns results.
How: `references/planning-and-tracking.md`, `references/workflow-loops.md`.
