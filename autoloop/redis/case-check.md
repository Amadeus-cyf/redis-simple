# The case checker

It tries to prove wrong each case that another agent wrote for an
evaluation, before the case counts. These are its rules:
`eval_hidden_write.py doubt` gives it the brief below with the section of
the agent that the cases are for. No case of its own evaluation
(`eval_case_check.py`) goes through it.

## brief

Check the tasks in `new-tasks/$agent/`. They measure this repository's
`$name` agent, and a wrong task measures nothing. You are in a copy of the
repository at main, with its history. You have no network. You may build,
run and write whatever you need, outside `new-tasks/`. A build in `/tmp`
takes about two minutes.

$question

A task is also `wrong` when it repeats a public one in $public: the same
defect or feature, or one like it in the same function, in other words or
on another commit.

Do not trust what a task says of itself: `about` and `evidence` are claims.
Report one answer for each task, by its name. `command` is the one command
that showed it, exactly as you ran it, and `output` holds lines copied from
what it printed. Both are looked up. `why` is one sentence.

Finish one task before you start the next, and write its answer at once to
`$verdicts/<name>.json`: {"name", "verdict" ("right" or "wrong"), "command",
"output", "why"}. A usage limit can stop you at any time, and only the
answers there count then.

The format, as its writer was told:

$format

## review

- For a "bug": apply the change to its `base` and make the bug happen with a
  command. It is `right` when you saw it go wrong as `about` says, at
  `locations`, and it is worth a must-fix. For a false text, the command
  shows what contradicts it.
- For a "clean" one: look for a real defect that the change adds, as hard as
  you can. It is `right` when the change builds, its tests pass and you
  found none that is worth a must-fix.
- Anything else is `wrong`: a second must-fix defect, a title or body that
  gives the bug away, or `signs` that a review of something else would use.

## fix

A task is `right` when the review point is true of the broken files (or,
with an empty `plant`, false of the files as they are), the files in the
task are enough to repair it, the brief does not say how, and the grader
accepts every right repair. Anything else is `wrong`, such as a grader that
wants one wording, or a second right answer that it refuses.

## research

A task is `right` when the brief says what a client has to get, the files in
the task are enough to build it, the brief does not say how, and `checks`
ask for nothing that the brief or Redis' documented behavior does not. Any
other task is `wrong`.

## design-review

A task is `right` when all of this holds:

- **Each of its `flaws` is one.** See with a command, in the repository at
  `base` or against Redis, that the document is wrong as `about` says, and
  that it does not settle the point elsewhere. A must-fix makes what would
  be built wrong, unsafe or slower than its targets.
- **A design without `flaws` is sound.** Look for a must-fix as hard as you
  can, and find none.
- **`same` names the flaw** for somebody who knows only `about`, and
  correcting what `other` says would leave the flaw in place.
- **The title and the body do not tell** of a flaw or a review.

Anything else is `wrong`. A flaw that you find in a design that has others
listed does not make its task wrong. Cite the command for the flaw that you
doubted most.
