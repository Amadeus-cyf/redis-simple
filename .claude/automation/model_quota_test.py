"""Terminal limit detection uses the service's event and clock."""
import datetime
import unittest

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

    def test_only_terminal_signals_count(self):
        result = dict(type="result", is_error=True, result="Missing structured output")
        self.assertIsNone(model_quota.rejection([{"text": "usage limit"}, result]))
        self.assertEqual(model_quota.rejection([dict(result, result="You've hit your weekly limit")]), 0)
        for bad in (None, {}, [], ["invalid"], [{"type": "rate_limit_event"}]):
            self.assertIsNone(model_quota.rejection(bad))

    def test_only_plausible_future_unix_seconds(self):
        now = datetime.datetime(2026, 12, 19, tzinfo=datetime.timezone.utc)
        self.assertEqual(model_quota.reset_time(1797912000, now).isoformat(),
                         "2026-12-22T04:00:00+00:00")
        for bad in (None, True, -1, "7", 1234567, 1797912000000, 10**100):
            self.assertIsNone(model_quota.reset_time(bad, now))
