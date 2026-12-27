# Codex fallback for both automation loops

Use a dedicated, owner-controlled **private** automation repository and
a dedicated Linux runner. Only a reviewed copy of the worker runs there.
Never register that runner with a public repository. Keep it separate
from evaluation infrastructure, developer machines and other jobs.

Use [ChatGPT sign-in only on trusted private infrastructure](https://learn.chatgpt.com/docs/auth/ci-cd-auth).
Leave the fallback off if you cannot isolate the runner or trust the work
sent to it. Runs use the signed-in account's allowance and any applicable
credits. The worker requires a ChatGPT login and
[restricts the CLI to it](https://learn.chatgpt.com/docs/config-file/config-reference).

| File | Responsibility |
| --- | --- |
| [codex_policy.py](codex_policy.py) | Check the daily limit and which assignments can run during a confirmed Claude pause. |
| [codex_fallback.py](codex_fallback.py) | Bind Decide's plan, prepare a review or edit and route the reply to the publisher. |
| [codex_implement.py](codex_implement.py) | Prepare code tasks and validate patches and destinations before publishing. |
| [private_codex.py](private_codex.py) | Dispatch one assignment, run the private CLI and check the returned artifact. |
| [private-codex.yml.example](private-codex.yml.example) | Workflow template for the private repository only. |

Claude quota detection stays in [the engine](../engine/model_quota.py).
Both reviewers use [the same publication checks](../engine/review-fix/review_publish.py).

## What crosses the boundary

1. The existing hosted job rechecks the plan. It uploads a one-day request
   containing the prepared prompt, review context, schema, revisions and
   plan digest. This is public data. Never put secrets in a brief.
2. Both loops queue before dispatch. The worker verifies the source run
   and request hash. It rechecks main, PR head, branch, draft status,
   eligibility and the quota deadline after checkout. A moved assignment
   returns a stale receipt. This skips both the model and the publisher.
3. In the private job the worker downloads public sources anonymously.
   The CLI starts with an isolated home, network disabled for commands,
   no inherited GitHub tokens, connected apps or plugins. Only an edit assignment
   grants write access under `source/candidate/`. Tests needing network
   access may be unavailable. Treat unverified work as blocked.
4. The private artifact contains the request hash and either a stale receipt
   or the answer and optional patch. The public job accepts it from the pinned revision and first run
   attempt only. The existing publisher independently checks the current
   plan, PR context, proposal and destination. A worker failure stops the
   attempt. The normal quota cap, deferrals and publication rules still apply.

## Install the private side first

- Create an empty private repository under the same owner. Protect its
  `main` branch. Allow only trusted maintainers to write or start workflows.
  Do not add other workflows there. Restrict the `codex-account` environment
  to `main`. Use required reviewers for the first trial and for any work
  that needs human vetting. The public job waits up to 100 minutes.
- Copy [private_codex.py](private_codex.py) to the private repository root
  and [private-codex.yml.example](private-codex.yml.example) to
  `.github/workflows/private-codex.yml`. Review and commit both on private
  `main`. Save that commit's full SHA. The template stays inert here.
- Register a single dedicated, unprivileged Linux runner with the private
  repository only, labeled `codex-private`. Use a disposable VM per job
  with a protected persistent account directory. No sudo, host sockets or
  unrelated credentials. Provide working Linux sandbox support, Git, gh,
  Python 3.10+, build tools, LLVM, Valgrind and a reviewed Codex CLI
  supporting permission profiles, `--ignore-user-config` and `--ignore-rules`.
- Under the runner identity, sign in with ChatGPT using a fresh, private
  `CODEX_HOME` outside the workspace and temporary directories. Verify
  `codex login status` there. Keep that directory private to the runner.
  Never upload a login file. Serialize access and let the CLI persist
  refreshes. Do not share the session with another runner or workstation.
- Preserve `CODEX_HOME/autoloop-starts.jsonl` across jobs. Immediately before
  a model start the worker locks this file and reserves a slot using the
  Tokyo date, source run and step key. Concurrent plans cannot spend the
  same slot. A failed start still consumes the reservation.

Set these values in the **private** repository.

| Setting | Value |
| --- | --- |
| Repository variable `CODEX_SOURCE` | Exact public `owner/repository` name, updated after a rename |
| Repository variable `DISPATCH_ACTOR` | GitHub login of the owner of the dispatch token |
| Variable `CODEX_HOME` | Absolute path to the runner's dedicated login directory |
| Environment secret `SOURCE_READ_TOKEN` | Fine-grained token scoped to the source repository with read access to Actions, Contents and Pull requests only |

## Opt in on the public side

1. Disable new fallback starts with `CODEX_FALLBACK_LIMIT=0` while configuring.
   Retain the [main-only publisher credential](../operations.md#codex-fallback).
2. Set repository variables `CODEX_WORKER_REPO` to the private
   `owner/repository` and `CODEX_WORKER_SHA` to the full private commit SHA.
   In the main-only `agents` environment set `CODEX_WORKER_TOKEN` to a
   fine-grained token with Actions read/write only on the private worker
   repository. This allows dispatch and retrieval of the result.
3. Set `CODEX_FALLBACK_LIMIT=1` for the first trial. Check the next eligible
   live run, the private approval and the recorded outcome. A missing
   worker repository or SHA disables fallback even if a cap remains set.
   Missing tokens stop the job before dispatch.
4. To stop new attempts, set the cap to zero. Update the SHA after every
   reviewed change to private main.

## Test before enabling

Run `python3 -m unittest discover -s autoloop/codex -p '*_test.py'`
from the repository root. PR CI runs the same suite with disposable
Git repositories and a fake CLI. Branch dispatches plan only. A real
handoff requires an eligible first attempt from main and the protected
private worker.
