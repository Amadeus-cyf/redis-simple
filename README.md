# auto-research-state

The auto-research coordinator's own records
(`.claude/automation/coordinator.py` on `main`). Only the
`auto-research` workflow's record job writes this branch.

| File | Holds |
| --- | --- |
| `runs.jsonl` | one line for each run in the last 90 days: its plan and how it ended |
| `ledger.md` | what the agents learned, one line each |
| `tried-and-rejected.md` | ideas not to try again (the owner's) |
