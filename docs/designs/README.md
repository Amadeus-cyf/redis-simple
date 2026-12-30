# Designs of large Redis features

A Redis feature too large for one pull request (replication, cluster,
pub/sub) starts here, as `docs/designs/<name>.md`. A design on `main` is
approved: its phases may be built, one pull request each.

1. The design agent ([auto-design](../../.claude/agents/auto-design.md))
   chooses the feature, or takes the one the owner asked for, and opens the
   design as a pull request of its own.
2. The design review agent
   ([auto-design-review](../../.claude/agents/auto-design-review.md)) checks
   it with independent reviewers: against Redis, against this server, for
   speed, phase by phase, and the design itself, for a clearly better way
   and for what is unclear or not settled yet. The two agents have three
   rounds and a final check to agree, with one more fix and check when that
   one leaves at most two must-fix points. A design they do not agree on is
   closed, unless the owner comments: each comment gives one more check.
3. The owner approves it, with all of its phases, by merging it, closes it,
   or comments to have it changed. The agents check that change too, but no
   longer close the design.
4. The research agent builds the first phase whose needs are built. That
   pull request also sets the phase's `Status` to `built`, so the document
   always says how far `main` is. The usual reviews, CI and benchmark apply.
   A phase that passes them all merges by itself, and the next one starts.

The feature itself has to be fast, not only harmless to who does not use it.
`Performance` gives each hot path's measured cost and a target against the
latest Redis, and each phase's `Speed` says what its pull request measures.

A phase that shows the design to be wrong, or that still misses its `Speed`
after two more tries, corrects the document first. That correction goes
through steps 2 and 3 again. No phase's own pull request may change the list
of phases, their `Needs` or `Speed`, or `Performance`.

## Form

[designs.py](../../autoloop/engine/designs.py) reads the phases. The form
is in [auto-design.md](../../.claude/agents/auto-design.md#the-form), and
this checks it:

```sh
python3 autoloop/engine/designs.py check
```

To change an approved design by hand, open a pull request as usual. To stop
one, delete its file or close the open phase without merging: no other phase
of it starts until the owner asks for it
([how](../../autoloop/engine/auto-research/README.md#large-features)).
