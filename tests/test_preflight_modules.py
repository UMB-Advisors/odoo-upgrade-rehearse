# SPDX-License-Identifier: AGPL-3.0-or-later
"""preflight_modules.py: OpenUpgrade apriori merges/renames are expected, anything else missing FAILs.

DB-free. A module installed on the copy but absent from the target addons path is expected only if
apriori.py merges or renames it into a module that IS on the path and, with --manifest, the
manifest records the same fate and destination. Without --apriori the old strict behaviour holds."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import preflight_modules as pm  # noqa: E402

APRIORI = '''"""stand-in apriori"""
import os
open(os.environ["REHEARSE_SIDE_EFFECT"], "w").write("executed")
renamed_modules = {
    "old_name": "new_name",
}
merged_modules = {
    "account_add_gln": "account",
    "gone_dest": "not_on_path",
}
renamed_models = {"a.b": "c.d"}
'''


class TestPreflightApriori(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addons = os.path.join(self.tmp, "addons")
        for m in ("base", "account", "new_name"):
            os.makedirs(os.path.join(self.addons, m))
            with open(os.path.join(self.addons, m, "__manifest__.py"), "w") as fh:
                fh.write("{'name': '%s', 'version': '20.0.1.0'}" % m)
        self.apriori = self.write("apriori.py", APRIORI)
        self.side_effect = os.path.join(self.tmp, "side-effect")
        os.environ["REHEARSE_SIDE_EFFECT"] = self.side_effect
        self.addCleanup(os.environ.pop, "REHEARSE_SIDE_EFFECT", None)
        self.manifest = self.write("manifest.json", json.dumps({"modules": {
            "base": {"fate": "kept", "destination": "base"},
            "account_add_gln": {"fate": "merged->account", "destination": "account"},
            "old_name": {"fate": "renamed->new_name", "destination": "new_name"},
            "gone_dest": {"fate": "merged->not_on_path", "destination": "not_on_path"},
        }}))

    def write(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def run_pm(self, installed, *extra):
        inst = self.write("installed.txt", "".join(f"{m} 19.0.1.0\n" for m in installed))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pm.main([self.addons, "20.0", inst, *extra])
        return rc, buf.getvalue()

    def full(self, installed):
        return self.run_pm(installed, "--apriori", self.apriori, "--manifest", self.manifest)

    def test_merged_and_renamed_are_expected(self):
        rc, out = self.full(["base", "account", "account_add_gln", "old_name"])
        self.assertEqual(rc, 0, out)
        self.assertIn("0 installed modules missing from the addons path: []", out)
        self.assertIn("2 installed modules absent but expected", out)
        self.assertIn("account_add_gln->account", out)
        self.assertIn("old_name->new_name", out)

    def test_missing_line_comes_first(self):
        # bin/odoo-upgrade-rehearse reports the first "missing from the addons path" line
        _, out = self.full(["base", "account_add_gln"])
        self.assertIn("missing from the addons path", out.splitlines()[0])

    def test_genuinely_missing_module_fails(self):
        rc, out = self.full(["base", "account_add_gln", "x_fake_missing"])
        self.assertEqual(rc, 1, out)
        self.assertIn("1 installed modules missing from the addons path: ['x_fake_missing']", out)
        self.assertIn("x_fake_missing: not in apriori", out)

    def test_destination_not_on_path_fails(self):
        rc, out = self.full(["base", "gone_dest"])
        self.assertEqual(rc, 1, out)
        self.assertIn("not_on_path is not an installable module on the addons path", out)

    def test_uninstallable_destination_fails(self):
        os.makedirs(os.path.join(self.addons, "dead_dest"))
        with open(os.path.join(self.addons, "dead_dest", "__manifest__.py"), "w") as fh:
            fh.write("{'name': 'dead_dest', 'version': '20.0.1.0', 'installable': False}")
        self.apriori = self.write("apriori.py", APRIORI.replace(
            '"gone_dest": "not_on_path",', '"gone_dest": "not_on_path",\n    "to_dead": "dead_dest",'))
        self.manifest = self.write("manifest.json", json.dumps({"modules": {
            "to_dead": {"fate": "merged->dead_dest", "destination": "dead_dest"}}}))
        rc, out = self.full(["base", "to_dead"])
        self.assertEqual(rc, 1, out)
        self.assertIn("dead_dest is not an installable module", out)

    def test_chain_fails(self):
        # old -> middle -> gone: middle is on the path, but OpenUpgrade carries old on to gone
        self.apriori = self.write("apriori.py", APRIORI.replace(
            '"gone_dest": "not_on_path",', '"gone_dest": "not_on_path",\n    "chain_old": "account",'
        ).replace('"old_name": "new_name",', '"old_name": "new_name",\n    "account": "gone_acc",'))
        self.manifest = self.write("manifest.json", json.dumps({"modules": {
            "chain_old": {"fate": "merged->account", "destination": "account"}}}))
        rc, out = self.full(["base", "account", "chain_old"])
        self.assertEqual(rc, 1, out)
        self.assertIn("chain_old: apriori merged->account, but apriori also merges or renames account (chain)", out)

    def test_name_in_both_dicts_fails(self):
        self.apriori = self.write("apriori.py", APRIORI.replace(
            '"old_name": "new_name",', '"old_name": "new_name",\n    "account_add_gln": "new_name",'))
        rc, out = self.full(["base", "account_add_gln"])
        self.assertEqual(rc, 1, out)
        self.assertIn("account_add_gln: apriori both merges (account) and renames (new_name) it", out)

    def test_manifest_wrong_fate_right_destination_fails(self):
        self.manifest = self.write("manifest.json", json.dumps({"modules": {
            "account_add_gln": {"fate": "kept", "destination": "account"}}}))
        rc, out = self.full(["base", "account_add_gln"])
        self.assertEqual(rc, 1, out)
        self.assertIn("manifest says kept (destination account)", out)

    def test_manifest_right_fate_wrong_destination_fails(self):
        self.manifest = self.write("manifest.json", json.dumps({"modules": {
            "account_add_gln": {"fate": "merged->account", "destination": "account_add_gln"}}}))
        rc, out = self.full(["base", "account_add_gln"])
        self.assertEqual(rc, 1, out)
        self.assertIn("manifest says merged->account (destination account_add_gln)", out)

    def test_manifest_without_entry_fails(self):
        self.manifest = self.write("manifest.json", json.dumps({"modules": {}}))
        rc, out = self.full(["base", "old_name"])
        self.assertEqual(rc, 1, out)
        self.assertIn("manifest has no entry", out)

    def test_without_apriori_strict(self):
        rc, out = self.run_pm(["base", "account_add_gln", "old_name"])
        self.assertEqual(rc, 1, out)
        self.assertIn("2 installed modules missing from the addons path: ['account_add_gln', 'old_name']", out)
        self.assertNotIn("expected", out)

    def test_apriori_without_manifest(self):
        rc, out = self.run_pm(["base", "account_add_gln"], "--apriori", self.apriori)
        self.assertEqual(rc, 0, out)
        self.assertIn("(OpenUpgrade apriori merge/rename", out)

    def test_apriori_is_parsed_not_executed(self):
        merged, renamed = pm.read_apriori(self.apriori)
        self.assertEqual(merged["account_add_gln"], "account")
        self.assertEqual(renamed, {"old_name": "new_name"})
        self.full(["base"])
        self.assertFalse(os.path.exists(self.side_effect), "apriori.py was executed")

    def test_apriori_without_dicts_refused(self):
        bad = self.write("bad.py", "merged_modules = dict(a='b')\n")
        with self.assertRaises(SystemExit):
            pm.read_apriori(bad)

    def test_apriori_other_statements_on_the_dicts_refused(self):
        for extra in ("merged_modules.clear()\n",
                      "merged_modules = {}\n",
                      "if True:\n    renamed_modules = {'x': 'y'}\n",
                      "merged_modules['x_fake_missing'] = 'base'\n",
                      "renamed_modules.update({'x_fake_missing': 'base'})\n",
                      "from os import environ as merged_modules\n",
                      "def renamed_modules():\n    pass\n",
                      "def f():\n    global merged_modules\n"):
            with self.subTest(extra=extra):
                bad = self.write("bad.py", APRIORI + extra)
                with self.assertRaises(SystemExit) as cm:
                    pm.read_apriori(bad)
                self.assertRegex(str(cm.exception), "assigned more than once|outside its one literal assignment")


if __name__ == "__main__":
    unittest.main()
