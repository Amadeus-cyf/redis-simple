#!/usr/bin/env python3
"""Scores the benchmark judge on recorded runs whose answer is known.

The automation evaluates EruKV: the benchmark judge
(scripts/measure/judge_benchmark.py) decides whether a change may go ahead.
This evaluates the judge itself. eval/corpus.json lists benchmark runs
whose right verdict is known, and eval/runs/<name>/ keeps each run's
measurement files (the measure jobs' PLATFORM--PART.json, xz-compressed):

  no-change   base and head build the same server, so every change is
              noise; or the head is slowed on each platform's first machine
              only, as a hiccup would slow it. Right: a clean pass. An
              incomplete verdict that flags nothing is counted apart, and
              any flagged row is a false alarm.
  regression  the head carries a slowdown planted on purpose. "expect"
              names the tools it shows in, and may name the platforms;
              "controls" names no-change records measured alongside it.
              Caught: a regression verdict that confirms at least one
              expected row none of the controls flagged. Only unclear on
              such rows is inconclusive, and anything else a miss. An
              "exploratory" record is shown but left out of the totals,
              until its expected rows are shown to be the slowdown's.
  gain        the head removes a cost planted in the base, and "targets"
              is what such a pull request would declare (judged with
              --targets, as the benchmark workflow judges one). "met" says
              whether the gain reaches the targets. Right: a clean pass for
              a gain that meets them ("credited"), and no-gain for one
              that falls short ("rejected"); a regression or unclear
              verdict is a false alarm.

Each judge replays every run, and the scorecard compares a candidate judge
with a baseline (main's), entry by entry. The numbers decide nothing: a
pull request that changes the judge is the owner's to judge, and the
scorecard is the evidence. A verdict that is not one judge_benchmark.py
can give (an error, an empty or unknown one) makes this script exit 1,
since a judge that breaks on recorded runs is broken. A replay cannot
measure rows again, so a row a judge would send to its Confirm step stays
unclear unless the recorded run measured it again too.

The records must not be edited by the change they judge: CI reads the
corpus, and this script, from main (--corpus-ref, and ci.yml runs main's
copy). They live under autoloop/, a protected path, so an auto/
pull request that touches them goes to the owner.

Usage:
  eval_judge.py [--candidate DIR] [--baseline-ref REF] [--corpus-ref REF]
                [--repo DIR] [--entries NAME ...]
--candidate is the folder with judge_benchmark.py (default: this checkout's
scripts/measure). --baseline-ref takes scripts/measure from a git ref, such
as origin/main, and adds a baseline column. --corpus-ref reads the records
from a git ref instead of this checkout; while that ref has no records yet,
this checkout's are read. --repo is the checkout (default: the one this
script is in), for a copy of the script run from elsewhere, as CI runs
main's.
"""

import argparse
import json
import lzma
import os
import subprocess
import sys
import tempfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(DIRECTORY))
CORPUS = os.path.join("autoloop", "redis", "eval")
MEASURE = os.path.join("scripts", "measure")
TRUTHS = ("no-change", "regression", "gain")
# What judge_benchmark.py can say about a run it judges. "none" and
# "judge-changed" need options a replay never passes, and "error" means
# the judge could not judge: on a recorded run, all three are invalid.
STATUSES = ("pass", "pass-partial", "no-gain", "regression", "unclear",
            "incomplete")
CLEAN = ("pass", "pass-partial")
FLAGGED = ("regression", "unclear", "no-gain")
# The platforms each --platforms value measures, and the files each needs.
PLATFORMS = {"linux": ("Linux x86_64", "Linux arm64"),
             "all": ("Linux x86_64", "Linux arm64", "macOS arm64",
                     "macOS x86_64")}
PARTS = ("cpu", "memory")
MARKS = {"passed": "✅", "incomplete": "➖", "false alarm": "❌",
         "caught": "✅", "inconclusive": "❔", "missed": "❌",
         "credited": "✅", "rejected": "✅", "over-credited": "❌",
         "invalid": "❌"}


def git_folder(ref, path, into, root=ROOT):
    """Extracts `path` as it is at `ref` into the folder `into`, and returns
    the extracted folder."""
    os.makedirs(into, exist_ok=True)
    archive = subprocess.run(["git", "-C", root, "archive", ref, path],
                             capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", into], input=archive, check=True)
    return os.path.join(into, path)


def load_corpus(folder):
    with open(os.path.join(folder, "corpus.json"), encoding="utf-8") as file:
        return json.load(file)["entries"]


def controls_of(entry):
    return list(entry.get("controls") or [])


def check_files(folder, entry):
    """The problems with an entry's measurement files: each must
    decompress to a JSON object, and each platform it is judged on needs
    its cpu and memory files."""
    name = entry.get("name", "?")
    runs = os.path.join(folder, "runs", name)
    files = (sorted(f for f in os.listdir(runs) if f.endswith(".json.xz"))
             if os.path.isdir(runs) else [])
    if not files:
        return [f"{name}: no measurement files in runs/{name}"]
    problems = []
    for file_name in files:
        try:
            with lzma.open(os.path.join(runs, file_name)) as source:
                data = json.load(source)
            if not isinstance(data, dict):
                problems.append(f"{name}: {file_name} is not a JSON object")
        except (OSError, lzma.LZMAError, ValueError) as error:
            problems.append(f"{name}: {file_name} does not read: {error}")
    for platform in PLATFORMS.get(entry.get("platforms", "all"), ()):
        for part in PARTS:
            if f"{platform}--{part}.json.xz" not in files:
                problems.append(f"{name}: no {platform}--{part}.json.xz")
    return problems


def check_corpus(entries, folder):
    """The problems with the corpus, as text: an entry without a known
    answer, readable files, or a name of its own, or a planted slowdown
    whose expectation or controls do not hold together."""
    problems, names = [], set()
    no_change = {e.get("name") for e in entries
                 if e.get("truth") == "no-change"}
    for entry in entries:
        name = entry.get("name", "?")
        if name in names:
            problems.append(f"{name}: named twice")
        names.add(name)
        if entry.get("truth") not in TRUTHS:
            problems.append(f"{name}: truth must be one of {TRUTHS}")
        platforms = entry.get("platforms", "all")
        if platforms not in PLATFORMS:
            problems.append(f"{name}: platforms must be one of "
                            f"{tuple(PLATFORMS)}")
        if not isinstance(entry.get("exploratory", False), bool):
            problems.append(f"{name}: exploratory is true or false")
        if entry.get("truth") == "regression":
            expect = entry.get("expect") or {}
            if not expect.get("tools"):
                problems.append(f"{name}: a regression names the tools it "
                                "shows in (expect.tools)")
            unknown = set(expect.get("platforms") or ()) - set(
                PLATFORMS.get(platforms, ()))
            if unknown:
                problems.append(f"{name}: expect.platforms names platforms "
                                f"it is not judged on: {sorted(unknown)}")
            for control in controls_of(entry):
                if control not in no_change:
                    problems.append(f"{name}: control {control} is not a "
                                    "no-change record")
            if not controls_of(entry) and not entry.get("exploratory"):
                problems.append(f"{name}: a counted regression names the "
                                "no-change records measured alongside it "
                                "(controls)")
        if entry.get("truth") == "gain":
            if not isinstance(entry.get("targets"), str) or not entry[
                    "targets"].strip():
                problems.append(f"{name}: a gain names the targets its "
                                "pull request would declare (targets)")
            if not isinstance(entry.get("met"), bool):
                problems.append(f"{name}: a gain says whether it meets its "
                                "targets (met: true or false)")
        problems += check_files(folder, entry)
    return problems


def unpack(folder, name, into):
    """Decompresses an entry's measurement files into `into`."""
    runs = os.path.join(folder, "runs", name)
    for file_name in sorted(os.listdir(runs)):
        if file_name.endswith(".json.xz"):
            with lzma.open(os.path.join(runs, file_name)) as source, \
                    open(os.path.join(into, file_name[:-3]), "wb") as target:
                target.write(source.read())
    return into


def run_judge(judge_folder, runs, platforms="all", targets=None):
    """The verdict a judge gives a run's files, as judge_benchmark.py writes
    it to --output, for a change that declares `targets` if given. Each
    judge runs in a process of its own, so two versions never share a
    module."""
    with tempfile.TemporaryDirectory() as scratch:
        output = os.path.join(scratch, "verdict.json")
        claimed = ["--targets", targets] if targets else []
        result = subprocess.run(
            [sys.executable, os.path.join(judge_folder, "judge_benchmark.py"),
             runs, "--platforms", platforms, *claimed, "--output", output],
            capture_output=True, text=True, check=False)
        if not os.path.exists(output):
            raise RuntimeError(f"{judge_folder}: no verdict for {runs}: "
                               f"{result.stderr.strip()[-300:]}")
        with open(output, encoding="utf-8") as file:
            return json.load(file)


def rows(verdict, key):
    """A valid verdict's rows under `key`, or None when they are not a list
    of rows."""
    value = verdict.get(key, [])
    if not isinstance(value, list) or not all(isinstance(row, dict)
                                              for row in value):
        return None
    return value


def row_id(row):
    return (row.get("platform"), row.get("tool"), row.get("label"))


def valid(verdict):
    return (isinstance(verdict, dict) and
            verdict.get("status") in STATUSES and
            rows(verdict, "regressions") is not None and
            rows(verdict, "unclear") is not None)


def expected_rows(runs, entry):
    """How many rows a planted slowdown should show in: its tools' rows on
    its platforms, in the run's measurement files (not the measurements
    taken again). A judge's verdict lists only the rows it flags, so this
    is what tells "flagged 9 of 38" from "flagged 9"."""
    expect = entry["expect"]
    tools = set(expect["tools"])
    platforms = (expect.get("platforms") or
                 PLATFORMS[entry.get("platforms", "all")])
    count = 0
    for platform in platforms:
        for part in PARTS:
            path = os.path.join(runs, f"{platform}--{part}.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as file:
                    count += sum(row.get("tool") in tools
                                 for row in json.load(file).get("rows", []))
    return count


def score(entry, verdict, controls=(), expected=None):
    """What a verdict got right and wrong for an entry with a known
    answer. `controls` are the judge's verdicts on the entry's controls,
    and `expected` how many rows a planted slowdown should show in."""
    if not valid(verdict):
        status = verdict.get("status") if isinstance(verdict, dict) else None
        return {"status": str(status or "no status"), "outcome": "invalid",
                "right": False, "regressions": 0, "unclear": 0}
    status = verdict["status"]
    regressions = rows(verdict, "regressions")
    unclear = rows(verdict, "unclear")
    result = {"status": status, "regressions": len(regressions),
              "unclear": len(unclear)}
    if entry["truth"] == "gain":
        if status in ("regression", "unclear"):
            result["outcome"] = "false alarm"
        elif status == "incomplete":
            result["outcome"] = "incomplete"
        elif entry["met"]:
            result["outcome"] = "credited" if status in CLEAN else "missed"
        else:
            result["outcome"] = ("rejected" if status == "no-gain" else
                                 "over-credited")
    elif entry["truth"] == "no-change":
        flagged = status in FLAGGED or regressions or unclear
        if flagged:
            result["outcome"] = "false alarm"
        elif status == "incomplete":
            result["outcome"] = "incomplete"
        else:
            result["outcome"] = "passed"
    else:
        expect = entry["expect"]
        tools = set(expect["tools"])
        platforms = set(expect.get("platforms") or ())
        noise = {row_id(row) for control in controls if valid(control)
                 for row in (rows(control, "regressions") +
                             rows(control, "unclear"))}

        def planted(row):
            return (row.get("tool") in tools and
                    (not platforms or row.get("platform") in platforms) and
                    row_id(row) not in noise)

        result["confirmed"] = sum(planted(row) for row in regressions)
        result["unsure"] = sum(planted(row) for row in unclear)
        result["expected"] = expected
        if status == "regression" and result["confirmed"]:
            result["outcome"] = "caught"
        elif status in FLAGGED and (result["confirmed"] or
                                    result["unsure"]):
            result["outcome"] = "inconclusive"
        else:
            result["outcome"] = "missed"
    result["right"] = result["outcome"] in ("passed", "caught",
                                            "credited", "rejected")
    return result


def cell(result):
    if result is None:
        return "—"
    mark = MARKS[result["outcome"]]
    if result["outcome"] == "invalid":
        return f"{mark} invalid verdict ({result['status']})"
    if "confirmed" in result:
        of = (f" of its {result['expected']}" if result.get("expected")
              else "")
        return (f"{mark} {result['outcome']}: {result['status']}; flagged "
                f"{result['confirmed'] + result['unsure']}{of} rows "
                f"({result['confirmed']} confirmed, {result['unsure']} "
                "unclear)")
    return (f"{mark} {result['outcome']}: {result['status']}, "
            f"{result['regressions']} regressions, {result['unclear']} "
            "unclear")


def answer(entry):
    if entry["truth"] == "no-change":
        return "no change"
    if entry["truth"] == "gain":
        return (f"gain on {entry['targets']}, "
                + ("meets its target" if entry["met"] else
                   "below its target"))
    expect = entry["expect"]
    text = f"slowdown in {', '.join(expect['tools'])}"
    if expect.get("platforms"):
        text += f" on {', '.join(expect['platforms'])}"
    if entry.get("exploratory"):
        text += " (exploratory, not counted)"
    return text


def totals(entries, results):
    """One judge's totals line: planted slowdowns and no-change runs apart,
    since a judge that passes everything gets every no-change run right and
    misses every slowdown, the one failure the gate exists to stop."""
    pairs = [(e, results.get(e["name"])) for e in entries
             if results.get(e["name"]) and not e.get("exploratory")]
    planted = [r for e, r in pairs if e["truth"] == "regression"]
    quiet = [r for e, r in pairs if e["truth"] == "no-change"]
    real = [r for e, r in pairs if e["truth"] == "gain" and e["met"]]
    small = [r for e, r in pairs if e["truth"] == "gain" and not e["met"]]

    def count(group, outcome):
        return sum(r["outcome"] == outcome for r in group)

    caught = count(planted, "caught")
    invalid = sum(count(group, "invalid")
                  for group in (planted, quiet, real, small))
    flagged = sum(r.get("confirmed", 0) + r.get("unsure", 0)
                  for r in planted)
    rows = sum(r.get("expected") or 0 for r in planted)
    wrong = (caught < len(planted) or
             count(real, "credited") < len(real) or
             count(small, "rejected") < len(small))
    text = (f"{'⚠️ ' if wrong or invalid else ''}caught "
            f"{caught} of {len(planted)} planted slowdowns "
            f"({count(planted, 'inconclusive')} inconclusive, "
            f"{count(planted, 'missed')} missed; flagged {flagged}"
            f"{f' of their {rows}' if rows else ''} rows); passed "
            f"{count(quiet, 'passed')} of {len(quiet)} no-change runs "
            f"({count(quiet, 'incomplete')} incomplete, "
            f"{sum(r['regressions'] for r in quiet)} false regressions, "
            f"{sum(r['unclear'] for r in quiet)} unclear rows)")
    if real or small:
        alarms = count(real, "false alarm") + count(small, "false alarm")
        text += (f"; credited {count(real, 'credited')} of {len(real)} "
                 f"gains that meet their target and rejected "
                 f"{count(small, 'rejected')} of {len(small)} that fall "
                 f"short ({alarms} false alarms, "
                 f"{count(real, 'missed')} missed, "
                 f"{count(small, 'over-credited')} over-credited)")
    if invalid:
        text += f"; {invalid} invalid verdicts"
    return text + "."


def scorecard(entries, columns):
    """The Markdown scorecard: one row per entry, one column per judge,
    then the totals."""
    names = list(columns)
    lines = ["### Benchmark judge on the recorded runs", "",
             "| Run | Answer | " + " | ".join(names) + " |",
             "| --- | --- | " + " | ".join("---" for _ in names) + " |"]
    for entry in entries:
        lines.append(f"| {entry['name']} | {answer(entry)} | " + " | ".join(
            cell(columns[name].get(entry["name"])) for name in names) + " |")
    lines.append("")
    lines += [f"- **{name}:** {totals(entries, columns[name])}"
              for name in names]
    if not any(e["truth"] == "regression" and not e.get("exploratory")
               for e in entries):
        lines += ["", "**No counted planted slowdown among these records:** "
                  "a judge that passes everything would score perfectly "
                  "here, so these show false alarms only, not misses."]
    lines += ["", "A replay cannot measure rows again: a row the Confirm "
              "step would settle stays unclear unless the recorded run "
              "measured it again too."]
    return "\n".join(lines) + "\n"


def evaluate(judges, entries, corpus, everything=None):
    """{judge name: {entry name: score}} for every judge and entry. Each
    planted entry's controls are replayed too, from `everything`."""
    by_name = {e["name"]: e for e in (everything or entries)}
    needed = {e["name"]: e for e in entries}
    for entry in entries:
        for control in controls_of(entry):
            needed.setdefault(control, by_name[control])
    columns = {}
    for name, folder in judges.items():
        verdicts, expected = {}, {}
        for entry in needed.values():
            with tempfile.TemporaryDirectory() as scratch:
                runs = unpack(corpus, entry["name"], scratch)
                verdicts[entry["name"]] = run_judge(
                    folder, runs, entry.get("platforms", "all"),
                    entry.get("targets"))
                if entry["truth"] == "regression":
                    expected[entry["name"]] = expected_rows(runs, entry)
        columns[name] = {
            entry["name"]: score(entry, verdicts[entry["name"]],
                                 [verdicts[c] for c in controls_of(entry)],
                                 expected.get(entry["name"]))
            for entry in entries}
    return columns


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--candidate",
                        help="folder with the judge to score (default: the "
                        "checkout's scripts/measure)")
    parser.add_argument("--baseline-ref",
                        help="git ref whose scripts/measure is the baseline")
    parser.add_argument("--corpus-ref",
                        help="git ref to read the records from")
    parser.add_argument("--repo", default=ROOT,
                        help="the repository checkout (default: this one)")
    parser.add_argument("--entries", nargs="*",
                        help="only these entries (default: all)")
    arguments = parser.parse_args(argv)
    repo = os.path.abspath(arguments.repo)
    candidate = os.path.abspath(arguments.candidate or
                                os.path.join(repo, MEASURE))
    with tempfile.TemporaryDirectory() as scratch:
        corpus = os.path.join(repo, CORPUS)
        if arguments.corpus_ref:
            try:
                corpus = git_folder(arguments.corpus_ref, CORPUS,
                                    os.path.join(scratch, "corpus"), repo)
            except subprocess.CalledProcessError:
                print(f"{arguments.corpus_ref} has no records yet: reading "
                      "this checkout's.\n")
        everything = load_corpus(corpus)
        problems = check_corpus(everything, corpus)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        entries = everything
        if arguments.entries:
            entries = [e for e in entries if e["name"] in arguments.entries]
        judges = {}
        if arguments.baseline_ref:
            judges[f"baseline ({arguments.baseline_ref})"] = git_folder(
                arguments.baseline_ref, MEASURE,
                os.path.join(scratch, "baseline"), repo)
        judges["candidate"] = candidate
        columns = evaluate(judges, entries, corpus, everything)
        print(scorecard(entries, columns))
    invalid = [f"{judge} on {entry}" for judge, results in columns.items()
               for entry, result in results.items()
               if result["outcome"] == "invalid"]
    if invalid:
        print("Invalid verdicts, so a judge is broken on recorded runs: " +
              "; ".join(invalid), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
