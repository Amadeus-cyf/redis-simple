#!/usr/bin/env python3
"""Tests of hot_functions.py, on callgrind files in the format callgrind
writes, whose shares are worked out by hand: testdata/binary-collections.cg
(compressed names, inlined files, and a recursive call), and
testdata/aarch64-collections.cg (the shape of a Linux aarch64 profile of
the server, where callgrind loses track of returns: copies of functions in
false cycles, "name'2", and calls that cost more than the whole run).

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import hot_functions  # noqa: E402

PROFILE = os.path.join(DIRECTORY, "testdata", "binary-collections.cg")
LOST_RETURNS = os.path.join(DIRECTORY, "testdata", "aarch64-collections.cg")
NOW = "std::chrono::_V2::steady_clock::now()"
APPEND = ("redis_simple::reply::AppendBulkString(std::basic_string_view<char, "
          "std::char_traits<char> >, std::__cxx11::basic_string<char, "
          "std::char_traits<char>, std::allocator<char> >*)")


class HotFunctionsTest(unittest.TestCase):
    def report(self, *wanted, paths=(PROFILE,)):
        return hot_functions.report(hot_functions.load(paths), wanted, 20,
                                    2.0)

    def shares(self, result, workload="collections"):
        return {f["name"]: (f["self"], f["inclusive"])
                for f in result["workloads"][workload]["functions"]}

    def test_shares(self):
        result = self.report()
        self.assertEqual(result["workloads"]["collections"]["total"],
                         1_000_000)
        shares = self.shares(result)
        # Inclusive: own cost plus calls, without the recursive call, which
        # its own cost already holds.
        self.assertEqual(shares["Skiplist::Visit(...)"], (45.0, 45.0))
        self.assertEqual(
            shares["commands::zset::ZRange(Client&, CommandArgs const&)"],
            (15.0, 60.0))
        self.assertEqual(shares["EventLoop::Run()"], (5.3, 90.0))
        self.assertEqual(shares["Client::AddReply(std::string&&)"],
                         (23.2, 24.7))
        self.assertEqual(shares["main"], (0.3, 90.3))
        self.assertEqual(sum(s for s, _ in shares.values()), 100.0)
        first = result["workloads"]["collections"]["functions"][0]
        self.assertEqual(first["name"], "Skiplist::Visit(...)")
        self.assertTrue(result["workloads"]["collections"]["calls_tracked"])

    def test_gate(self):
        result = self.report("Client::Touch()")
        self.assertFalse(result["reachable"])
        match = result["workloads"]["collections"]["matches"][0]
        self.assertEqual((match["inclusive"], match["needed_cut"]),
                         (1.5, 133.3))
        result = self.report("ZRange")
        self.assertTrue(result["reachable"])
        match = result["workloads"]["collections"]["matches"][0]
        self.assertEqual(match["name"],
                         "commands::zset::ZRange(Client&, CommandArgs const&)")
        self.assertEqual(match["needed_cut"], 3.3)

    def test_exact_name_wins_over_substrings(self):
        result = self.report("main")
        names = [m["name"] for m in
                 result["workloads"]["collections"]["matches"]]
        self.assertEqual(names, ["main"])

    def test_directory_adds_the_load_servers(self):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(PROFILE, os.path.join(directory, "binary-aof-load.cg"))
            shutil.copy(PROFILE,
                        os.path.join(directory, "binary-aof-load.cg.load1"))
            shutil.copy(PROFILE, os.path.join(directory,
                                              "baseline-aof-load.cg"))
            result = self.report(paths=(directory,))
        self.assertEqual(list(result["workloads"]), ["aof-load"])
        self.assertEqual(result["workloads"]["aof-load"]["total"], 2_000_000)
        self.assertEqual(self.shares(result, "aof-load")["main"],
                         (0.3, 90.3))

    def test_other_layouts(self):
        # Two position columns (--dump-instr=yes), Ir not the first event,
        # and no totals line.
        text = ("positions: instr line\nevents: Dr Ir\n"
                "fn=(1) f\n0x10 3 7 30\ncfn=(2) g\ncalls=1 0x20 4\n"
                "0x11 3 1 70\nfn=(2)\n0x20 4 5 70\n")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "x.cg")
            with open(path, "w") as file:
                file.write(text)
            result = self.report(paths=(path,))
        self.assertEqual(result["workloads"]["x"]["total"], 100)
        self.assertEqual(self.shares(result, "x"),
                         {"f": (30.0, 100.0), "g": (70.0, 70.0)})

    def test_recursion_copies_count_as_the_function(self):
        # Callgrind names a function's copy in a cycle "f'2"; it is f.
        text = ("events: Ir\nfn=(1) f\n0 10\ncfn=(2) f'2\ncalls=1 0\n0 50\n"
                "fn=(2)\n0 30\ncfn=(3) g\ncalls=1 0\n0 20\nfn=(3)\n0 20\n")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "x.cg")
            with open(path, "w") as file:
                file.write(text)
            result = self.report("f", paths=(path,))
        self.assertEqual(self.shares(result, "x"),
                         {"f": (66.67, 100.0), "g": (33.33, 33.33)})
        self.assertEqual([m["name"] for m in
                          result["workloads"]["x"]["matches"]], ["f"])

    def test_lost_returns(self):
        result = self.report("steady_clock::now", "AppendBulkString",
                             paths=(LOST_RETURNS,))
        entry = result["workloads"]["aarch64-collections"]
        # Poll's call to now()'2 never returned: 1,372,000 of 1,000,000.
        self.assertFalse(entry["calls_tracked"])
        shares = self.shares(result, "aarch64-collections")
        self.assertFalse([name for name in shares if name.endswith("'2")])
        self.assertEqual(shares[NOW], (0.3, None))
        # Only now(), Poll, and the functions above them lose their
        # inclusive cost: AppendBulkString calls neither, so its memcpy
        # (the copy a self share hides in libc) counts.
        self.assertEqual(shares[APPEND], (3.0, 50.0))
        self.assertEqual(sum(s for s, _ in shares.values()), 100.0)
        matches = {m["name"]: m for m in entry["matches"]}
        self.assertEqual(list(matches), [NOW, APPEND])
        # now() was "500.1%" inclusive: its self share cannot tell.
        self.assertIsNone(matches[NOW]["reachable"])
        self.assertIsNone(matches[NOW]["needed_cut"])
        self.assertTrue(matches[APPEND]["reachable"])
        self.assertEqual(matches[APPEND]["needed_cut"], 4.0)
        self.assertTrue(result["reachable"])
        self.assertTrue(result["unknown"])

    def test_lost_returns_taint_only_their_callers(self):
        profile = hot_functions.load([LOST_RETURNS])["aarch64-collections"]
        distrusted = profile.distrusted()
        self.assertIn(NOW, distrusted)
        for name in ("main", "redis_simple::event_loop::Loop::Run()",
                     "redis_simple::event_loop::EpollPoller::Poll(timespec*)"):
            self.assertIn(name, distrusted)
        self.assertNotIn(APPEND, distrusted)
        self.assertTrue(profile.trusts(APPEND))
        self.assertFalse(profile.trusts(NOW))

    def test_main_exit_status(self):
        for path, wanted, status in (
                (PROFILE, ["--function", "Client::Touch()"], 1),
                (PROFILE, ["--function", "Visit"], 0), (PROFILE, [], 0),
                (LOST_RETURNS, ["--function", "steady_clock::now"], 2),
                (LOST_RETURNS, ["--function", "AppendBulkString"], 0),
                (LOST_RETURNS, ["--function", "Missing"], 1)):
            arguments = ["hot_functions.py", path, *wanted]
            with unittest.mock.patch.object(sys, "argv", arguments), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(hot_functions.main(), status)
            self.assertIn(": 1,000,000 instructions", output.getvalue())
        self.assertIn("lost track of returns", output.getvalue())

    def test_the_text_names_only_the_shares_a_lost_return_hides(self):
        def text(path, *wanted):
            arguments = ["hot_functions.py", path]
            for name in wanted:
                arguments += ["--function", name]
            with unittest.mock.patch.object(sys, "argv", arguments), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                hot_functions.main()
            return output.getvalue()

        lost = text(LOST_RETURNS, "steady_clock::now", "AppendBulkString")
        # The banner stands above a table that shows the inclusive shares
        # callgrind did track, and a verdict that uses one.
        self.assertIn("show n/a and reach the gate only by their self "
                      "share", lost)
        self.assertNotIn("inclusive shares are not shown", lost)
        self.assertIn("   3.00   50.00  redis_simple::reply::"
                      "AppendBulkString(", lost)
        self.assertIn("self 3.0%, inclusive 50.0%: can reach the 2.0% gate "
                      "with a 4.0% cut of its cost", lost)
        # now() is one of those the banner names: only its own verdict
        # says its inclusive cost is missing.
        self.assertIn("   0.30     n/a  " + NOW, lost)
        self.assertIn("self 0.3%, inclusive n/a: unknown: its self share is "
                      "below the 2.0% gate, and its inclusive cost is not "
                      "usable (callgrind lost a return in it or below it)",
                      lost)
        self.assertNotIn("this profile's inclusive costs", lost)
        self.assertNotIn("lost track of returns", text(PROFILE, "Visit"))


if __name__ == "__main__":
    unittest.main()
