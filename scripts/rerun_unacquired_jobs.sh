#!/usr/bin/env bash
#
# Reruns a failed workflow run when nothing in it failed except jobs that no
# hosted runner took, or whose runner GitHub lost. It gives up on the first
# after about 15 minutes, which happens to macOS arm64 jobs when it is short
# of them. It notices the second after about 45, mostly on macOS Intel. Any
# other failure, even next to such a job, is left alone.
#
# usage: rerun_unacquired_jobs.sh RUN_ID
# Environment: GITHUB_REPOSITORY, GH_TOKEN; DRY_RUN=1 only says what it would
# do; RERUN_DELAY is the seconds to wait before rerunning (default 60: the
# job already waited 15 minutes for a runner, and a pull request's benchmark
# waits for this one).

set -euo pipefail

readonly MAX_ATTEMPTS=4
readonly UNACQUIRED="was not acquired by Runner of type hosted"

run_id="$1"
runs="repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}"

run_field() {
  gh api "${runs}" --jq "$1"
}

# A rerun of an old commit would cancel the newer run in its concurrency
# group, so only the branch's current head is rerun.
is_current_head() {
  local branch head
  branch="$(run_field .head_branch)"
  head="$(gh api "repos/${GITHUB_REPOSITORY}/git/ref/heads/${branch}" \
    --jq .object.sha 2>/dev/null)" || return 1
  [[ "${head}" == "$(run_field .head_sha)" ]]
}

attempt="$(run_field .run_attempt)"
if [[ "$(run_field .conclusion)" != failure ]]; then
  echo "Run ${run_id} did not fail"
  exit 0
fi
head_repository="$(run_field .head_repository.full_name)"
if [[ "${head_repository}" != "${GITHUB_REPOSITORY}" ]]; then
  echo "Run ${run_id} is a fork's"
  exit 0
fi
if [[ "${attempt}" -ge "${MAX_ATTEMPTS}" ]]; then
  echo "Run ${run_id} has had ${attempt} attempts"
  exit 0
fi

# Passing and skipped jobs need nothing. The benchmark workflow's Report job
# only judges what the others measured (a job that did not run leaves its
# verdict incomplete), so it does not count by itself. Neither does the
# "Benchmark verdict" check it posts on the head. GitHub lists that check
# among the jobs of the run whose check suite it lands in: the benchmark
# run's own, or another run's on that commit. It is neutral when the verdict
# is incomplete and has no annotation, so in that run it looked like a job
# that failed by itself and stopped the rerun.
#
# A lost runner leaves a failed job with steps that never ended, and none that
# failed: the rule of ci_failures.py's lost_runner, which has to agree, or a
# job would wait for a rerun that does not come.
jobs="$(gh api "${runs}/attempts/${attempt}/jobs" --paginate --jq '.jobs[] |
  select(.conclusion != "success" and .conclusion != "skipped" and
    .name != "Report" and .name != "Benchmark verdict") |
  ([.steps[]?.conclusion] | (any(. == null) and
    all(. == null or . == "success" or . == "skipped"))) as $unfinished |
  "\(.id)\t\(.conclusion == "failure" and $unfinished)\t\(.name)"')"
unacquired=0
while IFS=$'\t' read -r id lost name; do
  [[ -n "${id}" ]] || continue
  messages="$(gh api "repos/${GITHUB_REPOSITORY}/check-runs/${id}/annotations" \
    --jq '.[].message')"
  if [[ "${messages}" == *"${UNACQUIRED}"* ]]; then
    echo "${name}: no runner took it"
  elif [[ "${lost}" == true ]]; then
    echo "${name}: its runner was lost"
  else
    echo "${name} failed by itself; not rerunning"
    exit 0
  fi
  unacquired=$((unacquired + 1))
done <<< "${jobs}"
if [[ "${unacquired}" -eq 0 ]]; then
  echo "Every job ran; not rerunning"
  exit 0
fi

if [[ "${DRY_RUN:-}" == 1 ]]; then
  echo "Would rerun ${unacquired} job(s) of run ${run_id}, attempt ${attempt}"
  exit 0
fi
sleep "${RERUN_DELAY:-60}"
if ! is_current_head; then
  echo "The branch has moved on; not rerunning"
  exit 0
fi
gh api -X POST "${runs}/rerun-failed-jobs" --silent
echo "Rerunning ${unacquired} job(s) of run ${run_id}"
