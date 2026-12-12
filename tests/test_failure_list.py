# SPDX-License-Identifier: AGPL-3.0-or-later
"""failure_list.py verdict: the failure list fails on any
ERROR/CRITICAL line or a non-zero -u exit, not only on modules left off the target."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "failure_list.py")
CLEAN_LOG = "2026-11-14 10:00:00,000 1 INFO mig odoo.modules.loading: 42 modules loaded\n"
ERROR_LOG = CLEAN_LOG + (
    "2026-11-14 10:00:01,000 1 ERROR mig odoo.addons.custom_billing.models.x: boom\n"
    "Traceback (most recent call last):\n"
    "ValueError: bad value\n"
)
AT_TARGET = "base\tinstalled\t20.0.1.3\ncustom_billing\tinstalled\t20.0.1.0.0\n"


def run(log=CLEAN_LOG, modules=AT_TARGET, rc=0):
    with tempfile.TemporaryDirectory() as out:
        for name, text in (("upgrade.log", log), ("modules.tsv", modules), ("upgrade.rc", f"{rc}\n")):
            with open(os.path.join(out, name), "w") as f:
                f.write(text)
        p = subprocess.run([sys.executable, SCRIPT, out, "20.0"], capture_output=True, text=True)
        with open(os.path.join(out, "failures.json")) as f:
            return p.returncode, json.load(f)


class TestFailureList(unittest.TestCase):
    def test_clean_upgrade_passes(self):
        code, res = run()
        self.assertEqual(code, 0)
        self.assertEqual((res["errors"], res["modules_not_at_target"], res["upgrade_exit"]), ([], [], 0))

    def test_error_line_fails(self):
        code, res = run(log=ERROR_LOG)
        self.assertEqual(code, 1)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["module"], "custom_billing")
        self.assertEqual(res["errors"][0]["exception"], "ValueError: bad value")

    def test_critical_line_fails(self):
        code, _ = run(log=CLEAN_LOG + "2026-11-14 10:00:02,000 1 CRITICAL mig odoo.service.server: dead\n")
        self.assertEqual(code, 1)

    def test_nonzero_exit_fails(self):
        code, res = run(rc=1)
        self.assertEqual((code, res["upgrade_exit"]), (1, 1))

    def test_module_off_target_fails(self):
        code, res = run(modules=AT_TARGET + "custom_sync\tto upgrade\t19.0.1.0.0\n")
        self.assertEqual(code, 1)
        self.assertEqual([m["module"] for m in res["modules_not_at_target"]], ["custom_sync"])

    def test_warnings_do_not_fail(self):
        code, res = run(log=CLEAN_LOG + "2026-11-14 10:00:03,000 1 WARNING mig odoo.models: meh\n")
        self.assertEqual(code, 0)
        self.assertEqual(res["warnings_by_logger"], {"odoo.models": 1})


if __name__ == "__main__":
    unittest.main()
