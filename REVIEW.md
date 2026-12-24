# Review instructions

For `/code-review` only. The project's rules are in `CLAUDE.md`.

## What is Important here

- A wrong reply, a crash, a leak, a race, or lost data in the server.
- A reply, error or side effect that differs from Redis.
- A broken rule in `CLAUDE.md`, or a weaker safeguard in the automation.
- A sentence in the docs, a comment or the pull request's body that is
  false of the code.
- A new behavior, or a new condition in a script or workflow, that no test
  would catch if it were wrong.

Style and wording are nits at most. Report at most five.

## Always check

- **Claims.** Take each sentence the change adds, edits or makes outdated
  that says what the code does, never does, or who may do it. Open the code
  that makes it true, and look for one caller, job or mode where it is
  false.
- **Tests.** For each condition the change adds, ask which test fails when
  it is inverted, its boundary moves, or a conversion in it is dropped. A
  test that looks for a line's text does not test what the line does.
- **Server code.** Edge cases, error paths, ownership and lifetimes,
  threads, and `fork` safety.
- **Redis parity.** A new or changed command has cases in both compare
  scripts and its command-family test, in RESP2 and RESP3.
- **Consistency.** Docs, version pins, and rules written in two places move
  together.

## Evidence

Cite the file and line for each finding, and the input or state that goes
wrong. Leave out what you could not confirm.

## Do not report

- What CI enforces: formatting, lint, and compiler warnings.
- The benchmark's verdict, which has its own gate.
