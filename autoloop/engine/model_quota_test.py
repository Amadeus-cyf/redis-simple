"""Terminal limit detection uses the service's event and clock."""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import model_quota


class QuotaTest(unittest.TestCase):
    def test_rejected_weekly_limit_has_a_reset(self):
        event = {"type": "rate_limit_event",
                 "rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day",
                                     "resetsAt": 1797912000}}
        result = {"type": "result", "subtype": "success", "is_error": True}
        self.assertEqual(model_quota.rejection([event, result]), 1797912000)
        self.assertIsNone(model_quota.rejection([event, dict(result, is_error=False)]))
        event["rate_limit_info"]["status"] = "allowed_warning"
        self.assertIsNone(model_quota.rejection([event, result]))

    def test_the_script_runs_without_the_modules_beside_it(self):
        """automation.yml pipes the file into `python3 -I -` after an agent,
        and change-judge.yml runs it with `python3 -I`. Neither finds another
        module of this folder."""
        script = Path(model_quota.__file__).resolve()
        for name, call in (
                ("automation.yml", 'model_quota.py" | python3 -I - '),
                ("change-judge.yml", "python3 -I autoloop/engine/"
                                     "model_quota.py)")):
            self.assertIn(call, (script.parents[2] / ".github/workflows" / name
                                 ).read_text(encoding="utf-8"))
        event = {"type": "rate_limit_event",
                 "rate_limit_info": {"status": "rejected",
                                     "rateLimitType": "seven_day",
                                     "resetsAt": 1797912000}}
        result = {"type": "result", "subtype": "success", "is_error": True}
        source = script.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder, "transcript.json")
            transcript.write_text(json.dumps([event, result]),
                                  encoding="utf-8")
            for name in ("-", str(script)):
                run = subprocess.run(
                    [sys.executable, "-I", name], input=source, cwd=folder,
                    env={**os.environ, "TRANSCRIPT": str(transcript)},
                    capture_output=True, text=True, check=False)
                self.assertEqual(
                    (run.returncode, run.stdout, run.stderr),
                    (0, "limit=true\nreset=1797912000\n", ""), name)

    def test_only_terminal_signals_count(self):
        result = dict(type="result", is_error=True, result="Missing structured output")
        self.assertIsNone(model_quota.rejection([{"text": "usage limit"}, result]))
        self.assertEqual(model_quota.rejection([dict(result, result="You've hit your weekly limit")]), 0)
        for bad in (None, {}, [], ["invalid"], [{"type": "rate_limit_event"}]):
            self.assertIsNone(model_quota.rejection(bad))

    def test_the_weekly_reading_is_the_transcripts_last(self):
        def event(seven_day=None, **info):
            if seven_day:
                info["unifiedWindows"] = {
                    "five_hour": {"utilization": 0.97, "resetsAt": 1797930600},
                    "seven_day": seven_day}
            return {"type": "rate_limit_event", "rate_limit_info": info}

        result = {"type": "result", "is_error": False}
        week = {"utilization": 0.12, "resetsAt": 1798516800}
        # Run 51006874490 (2026-12-22): every turn's event carries both
        # windows, whichever one it is about.
        events = [event(week, status="allowed", rateLimitType="five_hour"),
                  {"type": "assistant"},
                  event(dict(week, utilization=0.13), status="allowed_warning",
                        rateLimitType="five_hour", utilization=0.97),
                  result]
        self.assertEqual(model_quota.weekly(events), (0.13, 1798516800))
        # An event without the week leaves the reading to an older one.
        events[2:3] = [event(status="rejected", rateLimitType="five_hour",
                             resetsAt=1797930600)]
        self.assertEqual(model_quota.weekly(events), (0.12, 1798516800))
        # One about the weekly limit itself counts without the windows.
        warned = event(status="allowed_warning", rateLimitType="seven_day",
                       utilization=0.99, resetsAt=1797912000)
        self.assertEqual(model_quota.weekly([warned]), (0.99, 1797912000))
        refused = event(status="rejected", rateLimitType="seven_day",
                        resetsAt=1797912000)
        self.assertEqual(model_quota.weekly([refused, result]),
                         (1.0, 1797912000))
        # Run 50966772371 (2026-12-22): the weekly limit's rejection. A
        # limit reads 1, or a little more (run 50103237321's 5-hour one).
        spent = {"utilization": 1, "resetsAt": 1797912000,
                 "status": "rejected", "surpassedThreshold": 1}
        for used in (1, 1.01):
            refused = event(dict(spent, utilization=used), status="rejected",
                            rateLimitType="seven_day", resetsAt=1797912000)
            self.assertEqual(model_quota.weekly([refused, result]),
                             (1.0, 1797912000))
        for bad in (None, {}, [], ["invalid"], [{"type": "rate_limit_event"}],
                    [event(status="rejected", rateLimitType="five_hour",
                           resetsAt=1797930600)],
                    [event(dict(week, utilization=13))],
                    [event(dict(week, utilization=-0.1))],
                    [event(dict(week, utilization=float("nan")))],
                    [event(dict(week, utilization=True))],
                    [event(dict(week, utilization="0.5"))],
                    [event(dict(week, resetsAt="soon"))],
                    [event(dict(week, resetsAt=10**12))]):
            self.assertIsNone(model_quota.weekly(bad), bad)

    def test_the_pace_spreads_what_the_head_start_leaves(self):
        reset = 1798516800
        opened = datetime.datetime(2026, 12, 22, 4,
                                   tzinfo=datetime.timezone.utc)

        def after(hours):
            return opened + datetime.timedelta(hours=hours)

        def resume(used, hours):
            return model_quota.pace((used, reset), after(hours))

        second = datetime.timedelta(seconds=1)
        # The head start is free as the window opens. Above it the wait
        # lasts until the line reaches what is used: 0.8 of the quota over
        # 168 hours, so 4% takes 8.4 hours.
        self.assertIsNone(resume(0.2, 0))
        self.assertAlmostEqual(resume(0.24, 0), after(8.4), delta=second)
        # 2026-12-22: 13% was used 4.6 hours in, which the pace allows.
        self.assertIsNone(resume(0.13, 4.6))
        # Halfway through the week the pace is at 60%.
        self.assertIsNone(resume(0.59, 84))
        self.assertAlmostEqual(resume(0.7, 84), after(105), delta=second)
        # The week before, all of it was used 70 hours in, about 1.4% an
        # hour. That waits for the reset; the pace would have held it
        # from 30%, 21 hours in.
        self.assertEqual(resume(1, 70), after(168))
        self.assertIsNone(resume(0.29, 21))
        self.assertAlmostEqual(resume(0.31, 21), after(23.1), delta=second)
        # Near the reset everything left may be used.
        self.assertIsNone(resume(0.99, 167))
        # A window that has ended, an implausible one, and no reading
        # hold nothing.
        self.assertIsNone(resume(1, 168))
        self.assertIsNone(resume(1, 200))
        self.assertIsNone(model_quota.pace((1, reset + 9 * 86400), opened))
        self.assertIsNone(model_quota.pace(None, opened))

    def test_only_plausible_future_unix_seconds(self):
        now = datetime.datetime(2026, 12, 19, tzinfo=datetime.timezone.utc)
        self.assertEqual(model_quota.reset_time(1797912000, now).isoformat(),
                         "2026-12-22T04:00:00+00:00")
        for bad in (None, True, -1, "7", 1234567, 1797912000000, 10**100):
            self.assertIsNone(model_quota.reset_time(bad, now))
