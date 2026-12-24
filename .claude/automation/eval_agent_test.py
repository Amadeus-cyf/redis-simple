"""Offline tests for the auto-research evaluator. No requests to GitHub."""

import base64
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import agent_evidence as evidence
import eval_agent
import review_step
import next_step_test as fixtures

BASE = evidence.BASE
HEAD = "a" * 40
TARGET = "instructions/rdb-save-load"


def submission(number=1, **fields):
    return {"pr": number, "head": HEAD, "auto": True, "ci": "success",
            "verdict": "pass", "experiment": True, "state": "merged",
            "reviews": 2, "verified": 1, "findings": 3,
            "jobs": {"seconds": {"ubuntu": 90}, "partial": False}, **fields}


def snapshot(*rows):
    return {"as_of": "2026-12-16", "pulls": list(rows), "activity": []}


class ScoresTest(unittest.TestCase):
    def test_different_denominators_and_no_invented_ground_truth(self):
        data = snapshot(submission(), submission(2, ci="failure"),
                        submission(3, verdict="no-gain"),
                        submission(4, verdict="incomplete", state="open"),
                        submission(5, verdict="unclear"),
                        submission(6, verdict="regression"),
                        submission(7, ci="pending", experiment=False),
                        submission(8, auto=False, experiment=False))
        text = eval_agent.report(data)
        self.assertIn("decisive benchmark | 4/6", text)
        self.assertIn("meeting all targets | 2/4", text)
        self.assertIn("per published experiment | 1/6", text)
        self.assertIn("Merged successful optimizations | 1 |", text)
        self.assertIn("among passes and failures | 5/6", text)
        self.assertIn("Verified fixes per must-fix or should-fix point | 8/24", text)
        self.assertIn("Review recall | n/a | 0/8", text)
        self.assertIn("Correct implementations | n/a | 0/7", text)

    def test_no_experiments_is_not_a_perfect_or_failing_score(self):
        text = eval_agent.report(snapshot())
        self.assertIn("per published experiment | n/a", text)
        self.assertIn("Review precision | n/a", text)

    def test_one_experiment_and_workflow_failures_are_not_agent_rates(self):
        data = snapshot(submission())
        data["activity"] = [
            {"run": 1, "agent": "auto-implement", "usage": None,
             "outcome": "failure"},
            {"run": 2, "agent": "auto-implement", "usage": None,
             "outcome": "no-progress"}]
        text = eval_agent.report(data)
        self.assertIn("per published experiment | 1/1 |", text)
        self.assertIn("Only one published experiment", text)
        self.assertIn("| failure | 1 | 0 |", text)
        self.assertIn("| no-progress | 1 | 0 |", text)
        data["activity"][0]["started"] = False
        self.assertIn("| failure | 1 | 1 |", eval_agent.report(data))
        self.assertNotIn("auto-implement recorded success", text)

    def test_a_run_without_a_transcript_never_started_the_model(self):
        def artifacts(*names):
            return {"artifacts": [{"name": n, "id": i}
                                  for i, n in enumerate(names)]}
        rest = fixtures.FakeRest({
            f"{BASE}/actions/runs/1/artifacts": artifacts("plan",
                                                          "transcript"),
            f"{BASE}/actions/runs/2/artifacts": artifacts("plan")})
        self.assertTrue(evidence.started(rest, 1))
        self.assertFalse(evidence.started(rest, 2))
        self.assertIsNone(evidence.started(rest, 3))

    def test_human_audit_precision_recall_and_coverage(self):
        data = snapshot(submission(), submission(2))
        audit = [{"pr": 1, "head": HEAD, "worthwhile": True, "correct": False,
                  "review": {"valid": 2, "invalid": 1, "missed": 2}}]
        text = eval_agent.report(data, audit)
        self.assertIn("Ideas judged worthwhile | 1/1 (100.0%) | 1/2", text)
        self.assertIn("Correct implementations | 0/1 (0.0%) | 1/2", text)
        self.assertIn("Review precision | 2/3", text)
        self.assertIn("Review recall | 2/4", text)

    def test_rejects_stale_duplicate_or_inconsistent_assessments(self):
        data = snapshot(submission())
        item = {"pr": 1, "head": HEAD}
        for audit in ([item, item], [{**item, "head": HEAD[:7]}],
                      [{**item, "correct": "yes"}], [{**item, "pr": 2}],
                      [{**item, "review": {"valid": 3, "invalid": 1,
                                           "missed": 0}}]):
            with self.assertRaises(ValueError):
                eval_agent.report(data, audit)
        with self.assertRaises(ValueError):
            eval_agent.report(snapshot(submission(), submission()))

    def test_cost_requires_all_rates_and_complete_job_evidence(self):
        data = snapshot(submission())
        self.assertIn("$0.75", eval_agent.report(data, rates={"ubuntu": 0.5}))
        self.assertNotIn("$", eval_agent.report(data, rates={"mac": 2}))
        data["pulls"][0]["jobs"]["partial"] = True
        self.assertNotIn("$", eval_agent.report(data, rates={"ubuntu": 0.5}))
        for bad in (-1, float("nan"), True):
            with self.assertRaises(ValueError):
                eval_agent.report(data, rates={"ubuntu": bad})

    def test_saved_snapshot_replays_without_api_access(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps(snapshot(submission())))
            with mock.patch.object(eval_agent, "Rest", side_effect=AssertionError), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(eval_agent.main(["--snapshot", str(path)]), 0)
            self.assertIn("per published experiment | 1/1", output.getvalue())


class EvidenceTest(unittest.TestCase):
    def test_recorded_review_checks_and_body_points(self):
        rest = fixtures.FakeRest(json.loads(
            fixtures.testdata("review-loop-pr142.json")))
        data = evidence.review_loop.gather(rest, evidence.REPOSITORY, 142)
        self.assertEqual(evidence.review(data, fixtures.NOW),
                         {"reviews": 2, "verified": 2, "findings": 2})

    def test_selection_ignores_forks_and_maintenance_is_not_an_experiment(self):
        pull = {"number": 10, "state": "closed",
                "body": "Benchmark-Targets: " + TARGET,
                "head": {"ref": "auto/fix-flake-x", "sha": HEAD,
                         "repo": {"full_name": evidence.REPOSITORY}}}
        fork = {"number": 11, "head": {"ref": "auto/x", "repo": None}}
        rest = mock.Mock()
        rest.get.return_value = [fork, pull]
        rest.get_all.return_value = []
        self.assertEqual(evidence.recent(rest, 5), [10])
        data = {"pull": pull, "files": [], "reviews": [], "commits": [],
                "issue_comments": [], "review_comments": []}
        with mock.patch.object(evidence.review_loop, "gather", return_value=data):
            result = evidence.observe(rest, 10, fixtures.NOW, [])
        self.assertTrue(result["auto"])
        self.assertFalse(result["experiment"])
        self.assertEqual(result["ci"], "missing")
        self.assertTrue(result["jobs"]["partial"])

    def test_repair_counts_dispatched_benchmark_time_without_a_gain(self):
        # #179 had no target. Its incomplete rerun used main's SHA, so the
        # head's Actions list showed only the original PR run.
        pull = {"number": 179, "state": "open", "body": "",
                "head": {"ref": "auto/fix-flake-fe61283", "sha": HEAD,
                         "repo": {"full_name": evidence.REPOSITORY}}}
        direct = {"id": 1, "event": "pull_request", "head_sha": HEAD,
                  "path": review_step.BENCHMARK_WORKFLOW,
                  "head_branch": pull["head"]["ref"],
                  "head_repository": pull["head"]["repo"]}
        rerun = {"id": 2, "event": "workflow_dispatch", "head_branch": "main",
                 "path": review_step.BENCHMARK_WORKFLOW, "status": "completed",
                 "display_title": "Benchmark pull request #179"}
        job = {"started_at": "2026-12-14T10:00:00Z",
               "completed_at": "2026-12-14T10:01:00Z", "labels": ["ubuntu"]}
        rest = fixtures.FakeRest({
            f"{BASE}/actions/runs?head_sha={HEAD}": {"workflow_runs": [direct]},
            f"{BASE}/actions/runs/1/jobs?filter=all": {"jobs": [job]},
            f"{BASE}/actions/runs/2/jobs?filter=all": {"jobs": [job, job]},
            f"{BASE}/actions/runs/2": rerun})

        def observe(head=HEAD[:7], run=2, dispatches=(rerun,)):
            comment = {"id": 3, "created_at": "2026-12-14T10:05:00Z",
                       "user": {"login": "github-actions[bot]"},
                       "body": "<!-- benchmark-workflow -->\n"
                       f"head `{head}` from [run {run}] **Verdict: incomplete**"}
            data = {"pull": pull, "files": [], "reviews": [], "commits": [],
                    "issue_comments": [comment], "review_comments": []}
            with mock.patch.object(evidence.review_loop, "gather", return_value=data):
                row = evidence.observe(rest, 179, fixtures.NOW, dispatches)
            self.assertFalse(row["experiment"])
            self.assertNotIn("verdict", row)
            self.assertNotIn("benchmark_run", row)
            return row["jobs"]

        both = {"seconds": {"ubuntu": 180}, "partial": False}
        original = {"seconds": {"ubuntu": 60}, "partial": False}
        self.assertEqual(observe(), both)
        self.assertEqual(observe(dispatches=[]), both)  # older than the list
        self.assertEqual(observe(run=1), original)  # cited twice, charged once
        self.assertEqual(observe(head=HEAD[:7] + "b" * 33), original)
        for change in ({"head_branch": "feature"},
                       {"display_title": "Benchmark pull request #180"}):
            self.assertEqual(observe(dispatches=[{**rerun, **change}]), original)
        rest.responses[f"{BASE}/actions/runs/2"] = {**rerun, "path": "other.yml"}
        self.assertEqual(observe(dispatches=[]), original)
        del rest.responses[f"{BASE}/actions/runs/2/jobs?filter=all"]
        self.assertEqual(observe(), {**original, "partial": True})

    def test_head_filters_out_pushes_other_prs_and_forks(self):
        head = {"sha": HEAD, "ref": "auto/x"}
        good = {"event": "pull_request", "head_sha": HEAD,
                "head_branch": "auto/x", "pull_requests": [],
                "head_repository": {"full_name": evidence.REPOSITORY}}
        runs = [good, {**good, "head_sha": "b" * 40},
                {**good, "head_repository": {"full_name": "fork/repo"}},
                {**good, "pull_requests": [{"number": 2}]},
                {**good, "event": "push"}]
        rest = fixtures.FakeRest({f"{BASE}/actions/runs?head_sha={HEAD}":
                                  {"workflow_runs": runs}})
        self.assertEqual(evidence.head_runs(rest, {"number": 1, "head": head}),
                         [good])

    def test_an_explicit_owner_pr_counts_for_review_only(self):
        data = {"pull": {"number": 1, "head": {"sha": HEAD, "ref": "feature",
                         "repo": {"full_name": evidence.REPOSITORY}},
                         "state": "open", "body": "Benchmark-Targets: " + TARGET},
                "files": [], "reviews": [], "issue_comments": [], "review_comments": [],
                "commits": []}
        with mock.patch.object(evidence.review_loop, "gather", return_value=data):
            row = evidence.observe(fixtures.FakeRest({}), 1, fixtures.NOW, [])
        self.assertFalse(row["auto"])
        self.assertFalse(row["labeled"])
        self.assertFalse(row["experiment"])
        self.assertNotIn("jobs", row)

    def test_the_loops_labeled_prs_are_selected_for_review_only(self):
        # #192: a codex/ branch the owner labeled auto-loop, which the loop
        # reviewed and fixed. An unlabeled branch and a fork's stay out.
        repo = {"full_name": evidence.REPOSITORY}
        loop = {"name": review_step.ci_failures.OPT_IN_LABEL}
        labeled = {"number": 192, "state": "closed", "merged_at": "2026-12-17",
                   "body": "Benchmark-Targets: " + TARGET, "labels": [loop],
                   "head": {"ref": "codex/idea-evaluation", "sha": HEAD,
                            "repo": repo}}
        plain = {"number": 190, "labels": [],
                 "head": {"ref": "auto-research-trust", "repo": repo}}
        fork = {"number": 189, "labels": [loop],
                "head": {"ref": "codex/x", "repo": None}}
        rest = mock.Mock()
        rest.get.return_value = [labeled, plain, fork]
        self.assertEqual(evidence.recent(rest, 5), [192])
        data = {"pull": labeled, "files": [], "reviews": [], "issue_comments": [],
                "review_comments": [], "commits": []}
        with mock.patch.object(evidence.review_loop, "gather", return_value=data):
            row = evidence.observe(fixtures.FakeRest({}), 192, fixtures.NOW, [])
        self.assertEqual((row["auto"], row["labeled"], row["experiment"]),
                         (False, True, False))
        self.assertNotIn("jobs", row)
        # Its review round counts; its author is not the agent's submission.
        reviewed = dict(row, reviews=2, findings=3, verified=3)
        text = eval_agent.report(snapshot(submission(), reviewed))
        self.assertIn("| labeled, review only | merged |", text)
        self.assertIn("must-fix or should-fix point | 4/6", text)
        self.assertIn("Review recall | n/a | 0/2", text)
        self.assertIn("Correct implementations | n/a | 0/1", text)
        self.assertIn("1.5 runner minutes", text)

    def test_the_auto_prs_bound_the_window_and_unreviewed_labels_drop(self):
        repo = {"full_name": evidence.REPOSITORY}
        loop = [{"name": review_step.ci_failures.OPT_IN_LABEL}]

        def pull(number, ref, labels=()):
            return {"number": number, "labels": list(labels),
                    "head": {"ref": ref, "repo": repo}}
        rest = mock.Mock()
        rest.get.return_value = [
            pull(195, "codex/a", loop), pull(194, "auto/a"),
            pull(193, "owner", loop), pull(192, "auto/b"),
            pull(191, "older", loop)]
        self.assertEqual(evidence.recent(rest, 2), [195, 194, 193, 192])
        self.assertEqual(evidence.recent(rest, 1), [195, 194])
        rows = {194: {"pr": 194, "labeled": False, "reviews": 0},
                195: {"pr": 195, "labeled": True, "reviews": 0},
                193: {"pr": 193, "labeled": True, "reviews": 1}}
        rest.get.return_value = {"workflow_runs": []}
        with mock.patch.object(evidence, "recent",
                               return_value=[195, 194, 193]), \
                mock.patch.object(evidence, "observe",
                                  side_effect=lambda _r, n, *_: rows[n]):
            # Labeled but never reviewed: the loop did nothing there.
            self.assertEqual([p["pr"] for p in evidence.collect(
                rest, None, 2, 0)["pulls"]], [194, 193])
            # A PR named with --pr stays.
            self.assertEqual([p["pr"] for p in evidence.collect(
                rest, [195], 2, 0)["pulls"]], [195])

    def test_only_current_complete_target_evidence_earns_a_gain(self):
        data = {"pull": {"number": 1, "head": {"sha": HEAD, "ref": "x"}},
                "issue_comments": []}
        verdict = {"source": "artifact", "status": "pass", "run": 5,
                   "targets": [{"target": TARGET, "met": True}]}

        def status(**changes):
            with mock.patch.object(review_step, "benchmark_state",
                                   return_value={**verdict, **changes}):
                return evidence.measurement(None, data, [], [TARGET], [])[0]

        self.assertEqual(status(), "pass")
        for changes in ({"source": "comment"}, {"targets": []},
                        {"targets": [{"target": "other", "met": True}]},
                        {"targets": [{"target": TARGET, "met": False}]},
                        {"missing": ["cpu"]}, {"unclear": ["cpu"]},
                        {"regressions": ["memory"]}):
            self.assertEqual(status(**changes), "unverified")
        self.assertEqual(status(status="pass-partial"), "pass-partial")
        with mock.patch.object(review_step, "linux_only", return_value=True):
            self.assertEqual(status(status="no-gain"), "partial")

    def test_old_head_or_changed_target_does_not_inherit_a_pass(self):
        old = HEAD[:7] + "b" * 33
        data = {"pull": {"number": 1, "head": {"sha": HEAD, "ref": "x"}},
                "issue_comments": [{"user": {"login": "github-actions[bot]"},
                                    "body": "<!-- benchmark-workflow -->\n"
                                    f"head `{old}` from [run 1] **Verdict: pass**"}]}
        status, _ = evidence.measurement(None, data, [], [TARGET], [])
        self.assertEqual(status, "missing")

    def test_all_job_attempts_count_skips_and_missing_runs_do_not(self):
        job = {"started_at": "2026-12-12T10:10:10Z",
               "completed_at": "2026-12-12T10:12:00Z", "labels": ["ubuntu"]}
        jobs = [job, {**job, "conclusion": "failure"},
                {**job, "conclusion": "skipped"}]
        rest = fixtures.FakeRest({f"{BASE}/actions/runs/1/jobs?filter=all":
                                  {"jobs": jobs}})
        self.assertEqual(evidence.job_time(rest, [1]),
                         {"seconds": {"ubuntu": 220}, "partial": False})
        self.assertTrue(evidence.job_time(rest, [1, 2])["partial"])


class UsageTest(unittest.TestCase):
    def archive(self, events):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as file:
            file.writestr("claude-execution-output.json", json.dumps(events))
        return buffer.getvalue()

    def test_only_cumulative_usage_survives(self):
        counts = dict.fromkeys(evidence.TOKENS, 10)
        result = {"type": "result", "usage": counts, "total_cost_usd": 0.2,
                  "result": "private"}
        archive = self.archive([{"type": "assistant", "usage": counts}, result])
        self.assertEqual(evidence.usage(archive), {**counts, "total_cost_usd": 0.2})
        self.assertIsNone(evidence.usage(self.archive([{"type": "assistant"}])))
        counts["input_tokens"] = -1
        self.assertIsNone(evidence.usage(self.archive([result])))

    def test_parallel_agents_get_their_own_usage_and_start_evidence(self):
        first = {"mode": "live", "run": 42, "agent": "auto-review",
                 "outcome": "success", "time": fixtures.NOW.isoformat()}
        second = dict(first, slot=2, agent="auto-implement")
        raw = "\n".join(json.dumps(row) for row in
                        (first, second, dict(second, attempt=1),
                         dict(second, slot="2"))).encode()
        rest = mock.Mock()
        rest.get.return_value = {"encoding": "base64", "content": base64.b64encode(raw)}
        one = {"name": "transcript", "id": 71}
        two = {"name": "transcript-2", "id": 72}
        def download(path):
            value = {71: 1, 72: 2}[int(path.split("/")[-2])]
            return self.archive([dict(type="result", total_cost_usd=value,
                                      usage=dict.fromkeys(evidence.TOKENS, value))])
        rest.download.side_effect = download
        # A slot started when its transcript is listed, even one that has
        # expired or is listed twice: only its usage is unknown then.
        for artifacts, started, expected in (
                ([two, one], [True, True], [1, 2]),
                ([two], [False, True], [None, 2]),
                ([one], [True, False], [1, None]),
                ([one, two, two], [True, True], [1, None]),
                ([one, dict(two, expired=True)], [True, True], [1, None])):
            rest.get_all.return_value = artifacts
            rows = evidence.activity(rest, 20)
            self.assertEqual([r["slot"] for r in rows], [1, 2])
            self.assertEqual([r["started"] for r in rows], started)
            self.assertEqual([(r["usage"] or {}).get("total_cost_usd")
                              for r in rows], expected)
            self.assertEqual([(r["usage"] or {}).get("input_tokens")
                              for r in rows], expected)

    def test_retry_does_not_inherit_the_previous_agents_transcript(self):
        first = dict(mode="live", run=42, agent="auto-review", outcome="success",
                     time=fixtures.NOW.isoformat())
        later = dict(first, attempt=2, agent="auto-implement", outcome="failure")
        rest = mock.Mock()
        rest.get_all.return_value = [{"name": "transcript", "id": 71}]
        rest.download.return_value = self.archive([
            dict(type="result", total_cost_usd=1.50,
                 usage=dict.fromkeys(evidence.TOKENS, 123))])

        def collect(*records):
            raw = "\n".join(json.dumps(r) for r in records).encode()
            rest.get.return_value = dict(encoding="base64", content=base64.b64encode(raw))
            return evidence.activity(rest, 20)

        for records in ((first, later), (later,), (dict(first, attempt=True),),
                        (dict(first, attempt="1"),), (dict(first, attempt=0),),
                        (first, dict(later, outcome="skipped"))):
            with self.subTest(records=records):
                rows = collect(*records)
                self.assertEqual(len(rows), 1)
                self.assertIsNone(rows[0]["started"])
                self.assertIsNone(rows[0]["usage"])
                self.assertNotIn("$", "\n".join(eval_agent.costs([], rows, {})))
        rest.download.assert_not_called()
        first_slot, retry = collect(first, dict(first, slot=2), dict(later, slot=2))
        self.assertEqual(first_slot["usage"]["total_cost_usd"], 1.50)
        self.assertEqual((retry["attempt"], retry["outcome"]), (2, "failure"))
        self.assertIsNone(retry["started"])
        self.assertIsNone(retry["usage"])
        rest.download.assert_called_once()

    def test_multiple_transcripts_or_expired_data_are_not_attributed(self):
        rest = mock.Mock()
        artifact = {"name": "transcript", "id": 4}
        for batch in ([artifact, artifact], [{**artifact, "expired": True}]):
            rest.get_all.return_value = batch
            self.assertIsNone(evidence.agent_usage(rest, 1))
        rest.download.assert_not_called()

    def test_missing_usage_is_not_zero_and_runs_do_not_double_count(self):
        # Coordinator logs use isoformat with an explicit UTC offset.
        record = {"mode": "live", "run": 1, "agent": "auto-review",
                  "outcome": "success", "time": fixtures.NOW.isoformat()}
        log = [record, {**record, "attempt": 2},
               {**record, "mode": "dry-run", "run": 2},
               {**record, "ref": "test", "run": 3},
               {**record, "agent": "smoke", "run": 4}]
        raw = "\n".join(json.dumps(r) for r in log).encode()
        rest = fixtures.FakeRest({
            f"{BASE}/contents/runs.jsonl?ref=auto-research-state":
                {"encoding": "base64", "content": base64.b64encode(raw)}})
        runs = evidence.activity(rest, 10)
        self.assertEqual(len(runs), 1)
        self.assertIsNone(runs[0]["usage"])
        self.assertNotIn("$", "\n".join(eval_agent.costs([], runs, {})))


if __name__ == "__main__":
    unittest.main()
