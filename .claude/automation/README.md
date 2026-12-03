# Auto-research automation

The scripts the auto-research routine runs to choose each run's step. The
agents they start are defined in `.claude/agents/`. Run them from the
repository root.

The auto-research automation is a cloud routine that runs three times a week and
does one step per run: it opens one `auto/` pull request, answers what it
needs, or reviews it, with the agents in `.claude/agents/`. These scripts
only read; they call GitHub's REST API through `gh api`, since GraphQL is
blocked in the cloud sandbox:

- `next_step.py [--upstream FILE]` prints the run's step as JSON: `upgrade`,
  `implement`, `fix`, `review`, `final-check`, or `none`, with the pull request
  and why. It counts review rounds from the review agent's tagged reviews, reads
  CI and the benchmark verdict (the `verdict` artifact) for the head, waits
  while either still runs, and keeps one `auto/` pull request open at a time. It
  checks the changed files itself for edits to the benchmark judge, since a pull
  request's benchmark run uses its own copy of the workflow.
- `check_upstream.py [--json]` lists what is behind its latest release: the
  Redis release `CLAUDE.md` follows, CI's LLVM pin, the submodules, and the
  GitHub Actions. Its `--json` output is `next_step.py`'s `--upstream`, which
  skips an upgrade an open pull request already makes. It reminds the reader to
  check the Google style guide's C++ version, a web page. A cloud run's `gh`
  reaches only this repository, so when the API refuses another, it reads the
  releases as git tags (`git ls-remote`) and compares a submodule with its
  release by commit date. Git cannot tell a release from a tag, so every tag
  without a suffix counts, and each item read that way says in its detail
  that the tag may have no published release yet.
- `hot_functions.py DIR --function NAME` shows each function's share of a
  workload's instructions, from the callgrind files
  `scripts/measure/profile_server.sh` keeps in `PROFILE_OUTPUT_DIR`, and whether
  a function's inclusive share can reach the judge's 2% gain. An idea whose
  function cannot is dropped before an agent spends anything on it.

Their tests use recorded GitHub responses and a callgrind file in
`testdata/`, and run in CI's Quality job:

```sh
python3 -m unittest discover -s .claude/automation -p '*_test.py'
```
