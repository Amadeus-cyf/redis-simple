# Private Codex worker

Use a dedicated, owner-controlled **private** automation repository and
a dedicated Linux runner. Only a reviewed copy of the worker runs there.
Never register that runner with a public repository. Keep it separate
from evaluation infrastructure, developer machines and other jobs.

[OpenAI recommends API keys for CI](https://learn.chatgpt.com/docs/auth/ci-cd-auth).
Account authentication is for trusted private infrastructure only.
Leave this option off if you cannot isolate the runner or trust the work
sent to it. An account run uses that account's allowance and any applicable
credits. The usual fallback needs no changes to keep using the API.

## What crosses the boundary

1. The existing hosted job rechecks the plan. It uploads a one-day request
   containing the prepared prompt, review context, schema, revisions and
   plan digest. This is public data. Never put secrets in a brief.
2. It dispatches the private workflow once and waits for the returned run ID.
   The worker checks the source repository, workflow, current main commit,
   attempt, active run, exact request hash and quota deadline.
3. In the private job the worker downloads public sources anonymously.
   The CLI starts with an isolated home, network disabled for commands,
   no inherited GitHub tokens and no user config. Only an edit assignment
   grants write access under `source/candidate/`. Tests needing network
   access may be unavailable. Treat unverified work as blocked.
4. The private artifact contains only the answer, optional patch and request
   hash. The public job accepts it from the pinned revision and first run
   attempt only. The existing publisher independently checks the current
   plan, PR context, proposal and destination. A failure never retries via
   the API. The normal quota cap, deferrals and publication rules still apply.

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
  Python 3.10+, build tools, and a reviewed Codex CLI version supporting
  permission profiles, `--ignore-user-config` and `--ignore-rules`.
- Under the runner identity, sign in with ChatGPT using a fresh, private
  `CODEX_HOME` outside the workspace and temporary directories. Verify
  `codex login status` there. Keep that directory private to the runner.
  Never upload a login file. Serialize access and let the CLI persist
  refreshes. Do not share the session with another runner or workstation.

Set these values in the **private** repository.

| Setting | Value |
| --- | --- |
| Repository variable `CODEX_SOURCE` | Exact public `owner/repository` name, updated after a rename |
| Repository variable `DISPATCH_ACTOR` | GitHub login of the owner of the dispatch token |
| Variable `CODEX_HOME` | Absolute path to the runner's dedicated login directory |
| Environment secret `SOURCE_READ_TOKEN` | Fine-grained token scoped to the source repository with Actions and Contents read access only |

## Opt in on the public side

1. Disable new fallback starts with `CODEX_FALLBACK_LIMIT=0` while configuring.
   Retain the [main-only publisher credential](../operations.md#codex-fallback).
2. Set repository variables `CODEX_WORKER_REPO` to the private
   `owner/repository` and `CODEX_WORKER_SHA` to the full private commit SHA.
   In the main-only `agents` environment set `CODEX_WORKER_TOKEN` to a
   fine-grained token with Actions read/write only on the private worker
   repository. This allows dispatch and retrieval of the result.
3. Set `CODEX_FALLBACK_LIMIT=1` for the first trial. Check the next eligible
   live run, the private approval and the recorded outcome. No API key is
   needed on this route. One missing private setting fails the job.
4. To stop, set the cap to zero. To switch back to paid API usage, remove
   all three worker settings, configure `OPENAI_API_KEY` and restore the cap.
   Update the SHA after every reviewed change to private main.
