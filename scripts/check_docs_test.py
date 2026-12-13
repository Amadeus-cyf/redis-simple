#!/usr/bin/env python3
"""Tests of check_docs.py.

Run with: python3 scripts/check_docs_test.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_docs  # noqa: E402


def lines(count, prefix="word"):
    return "\n".join(f"{prefix} {i}" for i in range(count))


class ProseBlocksTest(unittest.TestCase):
    def test_paragraphs_split_on_blank_lines(self):
        text = lines(3) + "\n\n" + lines(9)
        self.assertEqual(check_docs.prose_blocks(text), [(1, 3), (5, 9)])

    def test_each_list_item_is_a_block_with_its_continuation(self):
        text = "- one\n  more\n  more\n- two\n1. three\n   more"
        self.assertEqual(check_docs.prose_blocks(text),
                         [(1, 3), (4, 1), (5, 2)])

    def test_nested_items_are_blocks_of_their_own(self):
        text = "- outer\n  - inner\n    more\n- next"
        self.assertEqual(check_docs.prose_blocks(text),
                         [(1, 1), (2, 2), (4, 1)])

    def test_code_tables_headings_and_comments_are_not_prose(self):
        text = "\n".join([
            "# Title", "```sh", *(["cmd"] * 20), "```",
            "| a | b |", "| --- | --- |", *(["| x | y |"] * 20),
            "<!-- a", "comment -->", "text"])
        self.assertEqual(check_docs.prose_blocks(text), [(48, 1)])

    def test_unindented_lines_after_an_item_continue_it(self):
        # Markdown's lazy continuation: only a blank line ends the item.
        text = "- item\n  more\nlazy\nmore\n\nparagraph"
        self.assertEqual(check_docs.prose_blocks(text), [(1, 4), (6, 1)])


class LimitTest(unittest.TestCase):
    def check(self, text, maximum=check_docs.MAX_LINES):
        return [count for _, count in check_docs.prose_blocks(text)
                if count > maximum]

    def test_eight_lines_pass_and_nine_fail(self):
        self.assertEqual(self.check(lines(8)), [])
        self.assertEqual(self.check(lines(9)), [9])
        self.assertEqual(self.check("- " + lines(9)), [9])


if __name__ == "__main__":
    unittest.main()
