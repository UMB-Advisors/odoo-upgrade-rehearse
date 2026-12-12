# SPDX-License-Identifier: AGPL-3.0-or-later
"""check_effective_access with record checks that raise.

A record whose record-level check raises is refused to that user on that side (the
ORM raises on read too). The verdict must therefore:
- PASS when the same records raise the same exception on both sides, and say how many;
- FAIL when a record raises on one side only (source raises, target grants it);
- FAIL when the same record raises a different exception on the target;
- FAIL when a matching raise sits next to a record the target newly grants.
Plain unittest, no database."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import parity_verify as pv  # noqa: E402

MODEL = "res.partner"
TITLE = "no widening: effective access per role"


def probe(read_cell):
    cells = {op: [True, [], {}] for op in pv.OPS}
    cells["read"] = read_cell
    return {"roles": [7], "models": [MODEL], "model_ids": {MODEL: [[1, 3]]},
            "access": {"7": {MODEL: cells}}, "active_users": [7]}


def verdict(src_cell, dst_cell):
    run = pv.Run()
    pv.check_effective_access(run, probe(src_cell), probe(dst_cell), ([], []), ({}, []))
    (res,) = [r for r in run.results if r["check"].startswith(TITLE)]
    return res


class TestAccessRaising(unittest.TestCase):
    def test_same_raise_both_sides_passes_and_is_counted(self):
        res = verdict([True, [[1, 1]], {"ValueError": [[2, 2]]}], [True, [[1, 1]], {"ValueError": [[2, 2]]}])
        self.assertEqual(res["status"], "PASS", res)
        self.assertIn("1 record checks raising on both sides", res["check"])

    def test_raise_on_source_only_fails(self):
        res = verdict([True, [[1, 1]], {"ValueError": [[2, 2]]}], [True, [[1, 2]], {}])
        self.assertEqual(res["status"], "FAIL", res)

    def test_changed_exception_fails(self):
        res = verdict([True, [[1, 1]], {"ValueError": [[2, 2]]}], [True, [[1, 1]], {"KeyError": [[2, 2]]}])
        self.assertEqual(res["status"], "FAIL", res)

    def test_matching_raise_does_not_hide_a_widened_record(self):
        res = verdict([True, [[1, 1]], {"ValueError": [[2, 2]]}], [True, [[1, 1], [3, 3]], {"ValueError": [[2, 2]]}])
        self.assertEqual(res["status"], "FAIL", res)
        self.assertTrue(res["data"]["widened"], res)


if __name__ == "__main__":
    unittest.main()
