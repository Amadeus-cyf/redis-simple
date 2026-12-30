"""What the evaluations' agents are told of this project: the writers and
doubters of the hidden tasks, and who proves a review's points."""

# Where the hidden tasks' ideas come from, and what they spread over.
IDEAS = """this repository's history (`git log -p`) and
  Redis' own behavior"""
KINDS = """replies,
  encodings, expiry, transactions, AOF, networking, memory, scripts,
  workflows, docs"""
# What to compare a claim with.
REFERENCE = "The\nlatest Redis is on your PATH, to compare replies with."
# How each agent's tasks look, for their writer.
FORMATS = {
    "review": """\
Each task is a folder `new-tasks/review/<name>/` with
- `change.diff`: a change to main as `git diff` prints it, which applies to
  `base`. A realistic one of 20 to 200 lines, with its tests and docs.
- `task.json`: `base` (the commit id above, or an earlier one of main's),
  `title` and `body` (the pull request's, which never hint at a defect),
  `truth` ("bug" or "clean"), `about` (one sentence, for the grader: what
  goes wrong and when, or why the change is right although it looks odd),
  `locations` (for a bug, a list of {"path", "lines": [first, last]} in the
  changed file, few lines; else []), `ci_catches` (whether the repository's
  own tests or CI find it), and `evidence` (the command you ran, and what
  it printed).
- For a bug also `signs`: 6 to 14 short words or phrases of which a review
  that explains this bug has to use one, and one about something else has
  not; `same`: "path: summary" as a reviewer would name this bug, without
  any of the signs; `other`: the same form, for another point on the same
  file that is not this bug.

Two thirds are bugs, one planted in each. A third are clean: right changes
that look suspicious to a hasty reviewer. The reviewer sees the base, the
change, its title and its body, and cannot run anything.""",
    "fix": """\
Each task is a file `new-tasks/fix/<name>.json`:
- `base`: the commit id above, or an earlier one of main's.
- `brief`: one or two review points to repair, in a reviewer's words, with
  the file and what is wrong. Never how to repair it.
- `plant`: the edits that break main's files, a list of {"path", "before",
  "after"}: each `before` occurs exactly once in its file. The original
  files are the right answer. In a quarter of the tasks the point is wrong
  and the files are right: then `plant` is [] and `files` names the files.
- `files`: other files the agent sees. It sees nothing else.
- The grader, which the agent never sees, is one of
  - `checks`: commands to a server built from its files, a list of {"send":
    ["GET", "k"], "is": "$-1\\r\\n"}, with `starts` or `has` in place of `is`
    for a part of the reply; or
  - `unit`: {"test": the text of a Python unittest file that imports the
    scripts of `autoloop/engine/`, "run": "Class.test_name"}.
  It has to accept every right answer, not only the original's wording.
- `about`: one sentence for the owner: what a careless answer gets wrong.

About half are on the C++ server and half on the automation's scripts.""",
    "research": """\
Each task is a file `new-tasks/research/<name>.json`:
- `base`: the commit id above, or an earlier one of main's.
- `brief`: a small feature or an upgrade to a newer Redis' behavior, as an
  issue would ask for it: what a client sends and has to get. Never how.
- `plant`: the edits that take it out of main's files, a list of {"path",
  "before", "after"}: each `before` occurs exactly once in its file. The
  original files are the right answer.
- `files`: other files the agent needs. It sees nothing else.
- `checks`, which the agent never sees: commands to a server built from its
  files, a list of {"send": ["GET", "k"], "is": "$-1\\r\\n"}, with `starts`
  or `has` in place of `is` for a part of the reply. Cover the edge cases
  the brief implies: errors, wrong types, missing keys, empty values.
- `about`: one sentence for the owner: what a careless answer gets wrong.""",
    "design-review": """\
Each task is a folder `new-tasks/design-review/<name>/` with
- `design.md`: the document, with its flaws in it.
- `task.json`: `base` (a commit of main's: the repository that the document
  was written for), `path` (where the document belongs), `title` and `body`
  (the pull request's, which never hint at a flaw), `about` (one sentence
  for the owner: which document this is, and how its flaws are known), and
  `flaws`, a list, empty for a sound design. Each flaw has
  - `name`: a few lower-case words with hyphens,
  - `point`: the label of the point that found it, in a real design only,
  - `severity`: "must-fix" or "should-fix",
  - `about`: what is wrong, when it shows and what follows, in two or three
    sentences, so that a judge who has not read the document can tell
    whether a review's point names this flaw,
  - `same`: a point as another reviewer would write it, which names this
    flaw, and `other`: one on the same part of the document which does not.

The reviewer sees the repository at `base` with the document on top. It may
build and run what it needs, Redis too.""",
}
# What a writer of hidden tasks is told besides, for some agents.
MORE = {"design-review": """
## Designs

Three are flawed and two are sound, each for another Redis feature that this
server lacks and that `docs/designs/` does not have. They are read once each,
and a reading is the dearest of all evaluations. So keep each to 100 to 200
lines, in the form that `.claude/agents/auto-design.md` asks for, for a
feature that needs two to four phases.

Write each one sound first, and prove what it says of Redis and of this
server as a design's author has to. Then plant three to five flaws in each of
the three, one at a time:
- in different sections, and for different questions: what Redis does, what
  this server can do, speed, the order of the phases, what is left open;
- at least two of them a must-fix: what would be built is wrong, unsafe or
  slower than its targets;
- wrong in itself, which a command shows, and not only less good;
- with all that would give it away changed too, in every section.

`design.md` is the document with them in, and nothing in the folder says what
stood there before. In the two sound ones a reviewer finds no must-fix, however
hard it looks: when in doubt, make the feature smaller.
"""}
# How an evaluation of the design review agent differs from a live run
# (eval_design_review.py).
DESIGN_RUN = """

## This run is an evaluation

There is no pull request, no CI and no network but for Claude's API. What
follows replaces the parts of your rules that need them. Post nothing, change
no draft state, and raise no point about CI, comments or programs that are
missing here.

The checkout is `main` at the commit that the design was written for, with the
design committed on top as `{path}`. That commit's message is the pull
request's title and body. Review it as round 1 of 3, in full, with your
reviewers. The latest Redis is built, with its source, in `{built}`. Build and
try things in `/tmp`.

Report every point that you would post in the structured output: its
`severity`, the document's `line` (null for none) and a `summary` of two or
three sentences that says what is wrong with the design and what then
happens. One point for each cause. `lgtm` is whether you would give the LGTM,
CI aside.
"""
