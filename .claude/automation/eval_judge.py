#!/usr/bin/env python3
"""Scores the benchmark judge on recorded runs whose answer is known.

The automation evaluates redis-simple: the benchmark judge
(scripts/measure/judge_benchmark.py) decides whether a change may go ahead.
This evaluates the judge itself. eval/corpus.json lists benchmark runs
whose right verdict is known, and eval/runs/<name>/ keeps each run's
measurement files (the measure jobs' PLATFORM--PART.json, xz-compressed):

  no-change   base and head build the same server, so every change is
              noise: any regression is a false alarm, and every unclear row
              costs a measurement again for nothing
  regression  the head carries a slowdown planted on purpose ("expect"
              names the tools it shows in): the verdict must not pass, and
              at least one row it flags must be one of those tools'. A run
              flagged only for noise elsewhere missed the slowdown.

Each judge replays every run, and the scorecard compares a candidate judge
with a baseline (main's), entry by entry. It reports and decides nothing: a
pull request that changes the judge is the owner's to judge, and the
scorecard is the evidence. A replay cannot measure rows again, so a row a
judge would send to its Confirm step stays unclear unless the recorded run
measured it again too.

The records must not be edited by the change they judge: CI reads the
corpus, and this script, from main (--corpus-ref, and ci.yml runs main's
copy). They live under .claude/automation/, a protected path, so an auto/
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
CORPUS = os.path.join(".claude", "automation", "eval")
MEASURE = os.path.join("scripts", "measure")
TRUTHS = ("no-change", "regression")
FLAGGED = ("regression", "unclear")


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


def check_corpus(entries, folder):
    """The problems with the corpus, as text: an entry without a known
    answer, files, or a name of its own."""
    problems, names = [], set()
    for entry in entries:
        name = entry.get("name", "?")
        if name in names:
            problems.append(f"{name}: named twice")
        names.add(name)
        if entry.get("truth") not in TRUTHS:
            problems.append(f"{name}: truth must be one of {TRUTHS}")
        if entry.get("truth") == "regression" and not entry.get(
                "expect", {}).get("tools"):
            problems.append(f"{name}: a regression names the tools it "
                            "shows in (expect.tools)")
        runs = os.path.join(folder, "runs", name)
        files = (sorted(f for f in os.listdir(runs) if f.endswith(".json.xz"))
                 if os.path.isdir(runs) else [])
        if not files:
            problems.append(f"{name}: no measurement files in runs/{name}")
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


def run_judge(judge_folder, runs, platforms="all"):
    """The verdict a judge gives a run's files, as judge_benchmark.py writes
    it to --output. Each judge runs in a process of its own, so two versions
    never share a module."""
    with tempfile.TemporaryDirectory() as scratch:
        output = os.path.join(scratch, "verdict.json")
        result = subprocess.run(
            [sys.executable, os.path.join(judge_folder, "judge_benchmark.py"),
             runs, "--platforms", platforms, "--output", output],
            capture_output=True, text=True, check=False)
        if not os.path.exists(output):
            raise RuntimeError(f"{judge_folder}: no verdict for {runs}: "
                               f"{result.stderr.strip()[-300:]}")
        with open(output, encoding="utf-8") as file:
            return json.load(file)


def score(entry, verdict):
    """What a verdict got right and wrong for an entry with a known
    answer."""
    regressions = verdict.get("regressions") or []
    unclear = verdict.get("unclear") or []
    result = {"status": verdict.get("status"),
              "regressions": len(regressions), "unclear": len(unclear)}
    if entry["truth"] == "no-change":
        result["right"] = verdict.get("status") not in FLAGGED
    else:
        tools = set(entry["expect"]["tools"])
        result["hits"] = sum(row.get("tool") in tools
                             for row in regressions + unclear)
        # Flagged for the planted slowdown, not for noise elsewhere: a run
        # can end unclear on rows the slowdown never touched.
        result["right"] = (verdict.get("status") in FLAGGED and
                           result["hits"] > 0)
    return result


def cell(result):
    if result is None:
        return "—"
    mark = "✅" if result["right"] else "❌"
    text = (f"{mark} {result['status']}: {result['regressions']} "
            f"regressions, {result['unclear']} unclear")
    if "hits" in result:
        text += f", {result['hits']} rows of the planted slowdown"
    return text


def scorecard(entries, columns):
    """The Markdown scorecard: one row per entry, one column per judge,
    then the totals."""
    names = list(columns)
    lines = ["### Benchmark judge on the recorded runs", "",
             "| Run | Answer | " + " | ".join(names) + " |",
             "| --- | --- | " + " | ".join("---" for _ in names) + " |"]
    for entry in entries:
        answer = entry["truth"]
        if answer == "regression":
            answer += f" ({', '.join(entry['expect']['tools'])})"
        lines.append(f"| {entry['name']} | {answer} | " + " | ".join(
            cell(columns[name].get(entry["name"])) for name in names) + " |")
    lines.append("")
    # The two kinds of error never add up to one score: a judge that passes
    # everything gets every no-change run right and misses every
    # regression, the one failure the gate exists to stop.
    for name in names:
        pairs = [(e, columns[name].get(e["name"])) for e in entries]
        planted = [r for e, r in pairs if r and e["truth"] == "regression"]
        quiet = [r for e, r in pairs if r and e["truth"] == "no-change"]
        missed = sum(not r["right"] for r in planted)
        lines.append(
            f"- **{name}:** {'⚠️ ' if missed else ''}caught "
            f"{len(planted) - missed} of {len(planted)} planted regressions; "
            f"passed {sum(r['right'] for r in quiet)} of {len(quiet)} "
            f"no-change runs ({sum(r['regressions'] for r in quiet)} false "
            f"regressions, {sum(r['unclear'] for r in quiet)} unclear "
            "rows).")
    if not any(entry["truth"] == "regression" for entry in entries):
        lines += ["", "**No planted regression among these records:** a "
                  "judge that passes everything would score perfectly "
                  "here, so these show false alarms only, not misses."]
    lines += ["", "A replay cannot measure rows again: a row the Confirm "
              "step would settle stays unclear unless the recorded run "
              "measured it again too."]
    return "\n".join(lines) + "\n"


def evaluate(judges, entries, corpus):
    """{judge name: {entry name: score}} for every judge and entry."""
    columns = {}
    for name, folder in judges.items():
        columns[name] = {}
        for entry in entries:
            with tempfile.TemporaryDirectory() as scratch:
                runs = unpack(corpus, entry["name"], scratch)
                verdict = run_judge(folder, runs,
                                    entry.get("platforms", "all"))
            columns[name][entry["name"]] = score(entry, verdict)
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
        entries = load_corpus(corpus)
        if arguments.entries:
            entries = [e for e in entries if e["name"] in arguments.entries]
        problems = check_corpus(entries, corpus)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        judges = {}
        if arguments.baseline_ref:
            judges[f"baseline ({arguments.baseline_ref})"] = git_folder(
                arguments.baseline_ref, MEASURE,
                os.path.join(scratch, "baseline"), repo)
        judges["candidate"] = candidate
        print(scorecard(entries, evaluate(judges, entries, corpus)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
