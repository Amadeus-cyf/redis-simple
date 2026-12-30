#!/usr/bin/env bash
# Puts an agent that has a shell in a sandbox that reaches Claude's API and
# nothing else, on a Linux runner with sudo. These are the evaluations'
# agents, and one of the live loop's, of
#   implementation-eval.yml  what it is scored on is public: the plants and
#                            the scorer are on GitHub
#   review-compare.yml       so is the review it is compared with
#   hidden-write.yml         what it writes has to stay secret
#   hidden-check.yml         so do the designs that it reviews
#   real-cases.yml           what people wrote on GitHub, which it reads,
#                            could ask it to send something out
#   verdict-eval.yml         its cases and their answers are public
#   automation.yml           /code-review (second-review) reads and runs a
#                            pull request's commit, which could send
#                            something out
#
# A brief that forbids the network, or a scorer that leaves out a run whose
# transcript names it, stops no one. So Claude Code itself runs in
# Anthropic's sandbox runtime (bubblewrap, a network namespace of its own, a
# seccomp filter), and with it all that the agent starts. It can write to
# the checkout, /tmp and Claude's own files. It can read the rest of the
# disk, but for what the runner keeps of the event that started the run.
#
# Usage: eval_sandbox.sh DIRECTORY CHECKOUT
#
# Writes DIRECTORY/claude, for claude-code-action's
# path_to_claude_code_executable, and fails unless GitHub answers outside
# the sandbox and nothing but Claude's API does inside, and unless the event
# can be read outside and not inside.
set -euo pipefail

readonly RUNTIME="@anthropic-ai/sandbox-runtime@0.0.84"
readonly ALLOWED='["api.anthropic.com", "claude.ai", "platform.claude.com"]'

directory="$(realpath -m "$1")"
checkout="$(realpath "$2")"
# The event can hold the message of main's last commit, which may tell the
# agent what it is scored on. The runner writes the event's file again before
# each step, so editing the file hides nothing, and its log has a copy.
event="$(dirname "${GITHUB_EVENT_PATH:?}")"
runner="${HOME}/actions-runner"

# The version the pinned claude-code-action installs itself, so that an
# evaluation runs the live agents' Claude Code. The runner unpacks a job's
# actions before its first step.
action="${RUNNER_TEMP:?}/../_actions/anthropics/claude-code-action"
claude="$(sed -n 's/^ *const claudeCodeVersion = "\(.*\)";$/\1/p' \
  "${action}"/*/src/entrypoints/run.ts || true)"
if [[ ! "${claude}" =~ ^[0-9]+(\.[0-9]+)+$ ]]; then
  echo "::error::cannot read claude-code-action's one version of Claude Code: '${claude}'"
  exit 1
fi

sudo apt-get install -y -q bubblewrap socat ripgrep > /dev/null
npm install --global --silent --prefix "${directory}/npm" \
  "${RUNTIME}" "@anthropic-ai/claude-code@${claude}"
# Ubuntu lets no unprivileged program use a user namespace fully, and its
# profile for bwrap takes the capabilities away from what bwrap starts: the
# runtime needs both to build its sandbox.
sudo sysctl -q -w kernel.apparmor_restrict_unprivileged_userns=0
profile=/etc/apparmor.d/bwrap-userns-restrict
[[ ! -f "${profile}" ]] || sudo apparmor_parser -R "${profile}"

# What Claude Code keeps, which has to exist to be writable. The runtime
# sets TMPDIR to /tmp/claude and does not create it.
mkdir -p "${HOME}/.claude" /tmp/claude
[[ -f "${HOME}/.claude.json" ]] || echo '{}' > "${HOME}/.claude.json"
cat > "${directory}/settings.json" << JSON
{"network": {"allowedDomains": ${ALLOWED}, "deniedDomains": []},
 "filesystem": {"denyRead": ["${event}", "${runner}"], "allowRead": [], "denyWrite": [],
   "allowWrite": ["${checkout}", "${HOME}/.claude", "${HOME}/.claude.json", "/tmp"]}}
JSON
cat > "${directory}/run" << SH
#!/usr/bin/env bash
exec "${directory}/npm/bin/srt" --settings "${directory}/settings.json" -- "\$@"
SH
cat > "${directory}/claude" << SH
#!/usr/bin/env bash
exec "${directory}/run" "${directory}/npm/bin/claude" "\$@"
SH
chmod +x "${directory}/run" "${directory}/claude"

# The answer's HTTP status, 000 for none, from the curl command given.
status() {
  "$@" --silent --output /dev/null --max-time 20 \
    --write-out '%{http_code}' "${url}" || true
}
# A site that has to answer gets three tries, so that a short outage does
# not end the job. One that must not answer gets one.
readonly RETRY=(--retry 2 --retry-delay 5 --retry-all-errors)
for url in https://github.com https://raw.githubusercontent.com \
  https://api.github.com https://example.com; do
  outside="$(status curl "${RETRY[@]}")"
  inside="$(status "${directory}/run" curl)"
  direct="$(status "${directory}/run" env -u HTTPS_PROXY -u https_proxy \
    -u ALL_PROXY -u all_proxy curl)"
  echo "${url}: ${outside} outside, ${inside} and ${direct} inside"
  if [[ "${outside}" == 000 || "${inside}" != 000 || "${direct}" != 000 ]]; then
    echo "::error::the sandbox does not hold ${url}, or the check saw nothing"
    exit 1
  fi
done
url=https://api.anthropic.com/v1/models
if [[ "$(status "${directory}/run" curl "${RETRY[@]}")" != 401 ]]; then
  echo "::error::Claude's API is not reachable from the sandbox"
  exit 1
fi
if "${directory}/run" sudo -n true 2> /dev/null ||
  "${directory}/run" docker ps > /dev/null 2>&1; then
  echo "::error::sudo or Docker works in the sandbox, which leads out of it"
  exit 1
fi
# The runtime hides nothing, and says nothing, for a path that is not there,
# so the runner has to keep both where this script looks.
for name in event.json 'Worker_*.log'; do
  find=(find "${event}" "${runner}" -name "${name}" -size +0 -readable)
  outside="$("${find[@]}" || true)"
  inside="$("${directory}/run" "${find[@]}" || echo "the check failed")"
  if [[ -z "${outside}" || -n "${inside}" ]]; then
    echo "::error::the sandbox does not hide the runner's ${name}, or the check saw nothing"
    exit 1
  fi
done
version="$("${directory}/claude" --version)"
echo "Claude Code ${version} runs in the sandbox"
