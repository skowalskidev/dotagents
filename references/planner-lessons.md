# What the last plans taught

Read by the planner (`skills/sk/agents/planner.md`) before each plan. One line each: what went wrong or well, and what the next plan does. The
nightly run adds a line only when a plan's result differs from the plan, joins it with a line that says the same, and keeps at most 20.

- 27 Dec 2026: the independent reader found ten faults after the first full test run, so the tests ran again. A reader who can still change the code
  comes before the long test run, not after it.
- 27 Dec 2026: tests written before the last design change failed on old expectations. Write the test with the part, run it with the group.
- 27 Dec 2026: a test run longer than the 10-minute call limit was cut off. Split it by file before the start, and run the parts side by side.
- 27 Dec 2026: a rule on byte size and section names failed late. Run the checks that take seconds on each file type right after the edit.
