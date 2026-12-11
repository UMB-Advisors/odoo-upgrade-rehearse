# SPDX-License-Identifier: AGPL-3.0-or-later
"""tests/run-tests.sh verdict: a green run means every test ran. The script is copied into a temp tree whose
tests/ holds a small fake suite (one passing test_neutralize_sql test plus the case under test), so this runs no
database and does not recurse into the real suite."""
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run-tests.sh")
REALPG = """
import unittest
class T(unittest.TestCase):
    def test_ok(self):
        pass
"""


def run(other, realpg=True):
    t = tempfile.mkdtemp()
    try:
        tests = os.path.join(t, "tests")
        os.makedirs(tests)
        shutil.copy(SCRIPT, tests)
        if realpg:
            with open(os.path.join(tests, "test_neutralize_sql.py"), "w") as f:
                f.write(REALPG)
        with open(os.path.join(tests, "test_other.py"), "w") as f:
            f.write(textwrap.dedent(other))
        p = subprocess.run(["bash", os.path.join(tests, "run-tests.sh")], capture_output=True,
                           text=True, timeout=120, env={k: v for k, v in os.environ.items() if k != "REHEARSE_TEST_PG"})
        return p.returncode, p.stdout + p.stderr
    finally:
        shutil.rmtree(t)


class TestCiToolTests(unittest.TestCase):
    def test_all_passing_is_green(self):
        rc, out = run("""
            import unittest
            class O(unittest.TestCase):
                def test_ok(self):
                    pass
            """)
        self.assertEqual(rc, 0, out)

    def test_a_skip_for_rehearse_test_pg_fails(self):
        rc, out = run("""
            import unittest
            @unittest.skipUnless(False, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
            class O(unittest.TestCase):
                def test_db(self):
                    pass
            """)
        self.assertEqual(rc, 1, out)

    def test_a_skip_for_any_other_reason_fails(self):
        for body in ('''
            import unittest
            class O(unittest.TestCase):
                def test_db(self):
                    self.skipTest("no database here")
            ''', '''
            import unittest
            class O(unittest.TestCase):
                @unittest.skip("later")
                def test_db(self):
                    """A docstring moves the verdict to its own line under -v."""
            ''', '''
            import unittest
            raise unittest.SkipTest("whole module skipped")
            '''):
            with self.subTest(body=body.strip().splitlines()[-1].strip()):
                rc, out = run(body)
                self.assertEqual(rc, 1, out)
                self.assertIn("skipped", out)

    def test_no_real_postgres_test_passing_fails(self):
        rc, out = run("""
            import unittest
            class O(unittest.TestCase):
                def test_ok(self):
                    pass
            """, realpg=False)
        self.assertEqual(rc, 1, out)
        self.assertIn("no test_neutralize_sql test passed", out)


if __name__ == "__main__":
    unittest.main()
