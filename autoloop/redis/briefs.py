"""What the automation's agents are told of this project, beside their
definitions. The coordinator and the reviewers put it into their briefs."""

# What a pull request's kind means, for its label.
KINDS = {
    "feature": "A Redis command or option the auto-research automation added",
    "design": ("The design of a large Redis feature, or a correction to "
               "one, for the owner to approve"),
    "upgrade": ("An upgrade (Redis, the toolchain, a dependency) the "
                "auto-research automation opened"),
}
# The two kinds of research turn, by the run's focus.
FOCUS = {
    "feature": """\
## This run's focus: a Redis feature

Research runs take turns between a feature from the latest Redis and
a performance idea, and this one is a feature run. Run
`python3 autoloop/redis/redis_gaps.py --limit 20`: it lists the commands
the latest Redis has and this server lacks, in the families it covers,
newest first. Take the first one that no open or closed `auto/` pull
request, the ledger, or "Tried and rejected" already covers, and follow
your definition's rules for a Redis feature. When it lists nothing you can
take, do a performance idea instead and say so in your summary.""",
    "performance": """\
## This run's focus: performance

Research runs take turns between a feature from the latest Redis and
a performance idea, and this one is a performance run: step 2's
performance work. When no idea passes the screen, add a Redis feature
instead (`python3 autoloop/redis/redis_gaps.py`, the first gap no pull
request or note covers) and say so in your summary.""",
}

PHASE = """\
## This run's work: one phase of an approved design

Build phase {number} of {of}, "{title}", of `{path}`, and nothing of a later
phase. The owner approved the design by merging it, so its feature may need
what your definition leaves to the owner (replication, cluster, a new
command family). Do not look for another idea.

1. Read the whole design, and the merged pull requests of its earlier
   phases. If main has this phase already, only its `Status` line is wrong:
   correct that, as in step 4.
2. Do what the phase's `Adds` says, by your definition's rules for a Redis
   feature, and make each of its `Checks` a test that runs in CI. Compare
   with the latest Redis wherever both can answer.
   Then measure its `Speed` as it says and put the numbers, the command and
   the commit you measured in the body. When `Speed` says `no hot path`,
   there is nothing to measure: say in the body why that still holds for
   what you built.
   If it misses the target, find why, make it faster and measure again, at
   most twice. If it still misses, stop: open step 4's pull request in place
   of this one, without your code. It corrects the design to a way that
   meets the target, or to a lower target and why it has to be lower. The
   evidence is each try's numbers and where the cost goes. Post your code as
   a patch, so that others can measure it, in comments that start with
   `🛠️ **Implementation agent**`.
3. In the same pull request, set the phase's `Status` line to `built`. Put
   `Design-Phase: {design}/{number}` on a line of its own in the body. If a
   detail of the design turned out wrong, correct it there too, and say so
   under `## Design changes` with the evidence. Leave every phase's title,
   `Needs` and `Speed`, and all of `## Performance`, as they are: the owner
   approved them, and CI fails when they change. The phase merges by itself
   after its review, unless it changes `.github/`, a script that CI runs, or
   what agents load (`.claude/`, `.mcp.json`): beside new cases for the
   comparisons with Redis, leave those alone.
4. If the design is wrong in what a later phase needs, in its scope or in
   the numbers behind a target, build nothing. Open the pull request with
   the corrected design alone, titled `[autoresearch] Design: ...`, and the
   evidence. The design's reviewers take it, and a later run builds the
   phase.

designs.py chose the phase on this feature turn: a recheck by next_step.py
that says `implement` leaves it standing."""
DESIGN = """\
## This run's work: the design of a large Redis feature

{what} This lists what the latest Redis has and this server lacks, by area:
`python3 autoloop/redis/redis_gaps.py --areas`. A note that
says only that an area waits for the owner, or needs what this server lacks,
is no reason against a design: a design is how the owner is asked. Open the
pull request with the design alone, then stop: its review is a separate
run's. designs.py chose this step on a feature turn: a recheck by
`next_step.py --loop research` that says `implement` leaves it standing."""
# The smoke test's checks of the tools a build here needs.
SMOKE_TOOLS = """\
6. `cmake --version`, `python3 --version`, `clang-format --version` (it must
   be version 23), and `valgrind --version` each print a version.
7. `cmake --preset debug` configures the build."""
# For a reviewer that has no shell.
PARITY = """\
Redis parity without a shell: it is verified when the head's
"Redis Compatibility / Ubuntu" check succeeded (it runs
compare_with_redis.py, compare_side_effects.py and the AOF and RDB
interoperability checks against the latest Redis) and the diff adds cases
for each new or changed command to both compare scripts and its
command-family integration test. In place of seeding a mistake, name for
each new case the wrong reply it would catch. A missing case, or that
check not successful, is a must-fix.
"""
