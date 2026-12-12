# SPDX-License-Identifier: AGPL-3.0-or-later
"""The README links the known limitations, each limitation row keeps its number, its effect and the facts checked
against the code, and the verifier's docstring documents its rendition pin options."""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p)) as f:
        return f.read()


def rows(text):
    """{number: (shape, effect)} of the known-limitations tables"""
    return {int(m.group(1)): (m.group(2), m.group(3))
            for m in re.finditer(r"^\| (\d+) \| (.*) \| ([^|]*) \|$", text, re.M)}


# the effect column of every row: a row that changes its effect, or disappears, must be changed here on purpose
P, PP, F = "false PASS", "false PASS (plausible)", "false FAIL"
EFFECTS = {1: P, 2: P, 3: P, 4: P, 5: P, 6: PP, 7: P, 8: PP, 9: P, 10: P, 11: P, 12: P, 13: P, 14: P, 15: P,
           16: PP, 17: PP, 18: P, 19: "false PASS on the tamper proof", 20: "false PASS on the tamper proof",
           21: "unclear", 22: F, 23: P, 24: P, 25: F, 26: F, 27: "out of scope", 28: "no proof on the demo copy",
           29: PP, 30: "fails closed, no verdict", 31: "false FAIL on the tamper proof"}

# (row, text the shape must hold, text it must not hold): facts read from tools/parity_verify.py,
# tools/pin_renditions.py and bin/odoo-upgrade-rehearse
FACTS = [
    (8, "sequence -1", "not compared"),
    # the tamper selectors: an empty result is a SKIP for most, not FAILing for some; tamper 32's source probe
    (20, "tampers 4, 6, 10 and 12", "(tampers 1-31)"),
    (20, "the row picks of tampers 15 and 17", None),
    (20, "source `to_regclass('product_image')` probe", None),
    (20, "its template has an xmlid and both the template and the image have an image_256 attachment row",
     "hold an image_256 file"),
    (20, "tamper 22's new id", None),
    (20, "free-slot test reads a failed lookup as a free slot", None),
    (26, "unless another of its xmlids has a pin", None),
    # pin_renditions.py: what gets no pin (webp and conflicting images are file= records too)
    (26, "a `file=` that names no file on the addons path, a webp file, or an xmlid whose records name different images",
     "not a `file=`"),
    (28, "no variant for a new template", "no website_sale"),
    (28, "after their lookup fails", None),
    # _u_variants: no pin and no files skips the image check only
    (29, "no image files", None),
    (29, "no extra image", None),
    (29, "its variants are still compared", "is not checked,"),
    (29, "drops every image attachment row", "drops every image file"),
    (30, "when a checked template selects it", None),
    (30, "no PARITY line", None),
    (30, "A JSON null entry is read as no pin", None),
    (30, "gets no image check when it holds none (row 29); that case gives a verdict", "is not checked when it holds none"),
]


class TestDocs(unittest.TestCase):
    def test_readme_links_known_limitations(self):
        self.assertTrue(os.path.exists(os.path.join(ROOT, "known-limitations.md")))
        self.assertIn("](known-limitations.md)", read("README.md"))

    def test_known_limitation_rows_keep_their_numbers_and_effects(self):
        got = rows(read("known-limitations.md"))
        self.assertEqual(sorted(got), sorted(EFFECTS))
        self.assertEqual({n: e for n, (_s, e) in got.items()}, EFFECTS)

    def test_known_limitation_rows_hold_the_checked_facts(self):
        got = rows(read("known-limitations.md"))
        for n, present, absent in FACTS:
            with self.subTest(row=n, fact=present):
                self.assertIn(present, got[n][0])
                if absent:
                    self.assertNotIn(absent, got[n][0])

    def test_readme_gate_example_parses_and_its_claims_hold(self):
        text = read("README.md")
        ini = text.split("```ini\n", 1)[1].split("```", 1)[0]
        for line in ini.splitlines():
            # the gate parser keeps everything after "=", so a comment must be on a line of its own
            if line.strip() and not line.lstrip().startswith("#"):
                self.assertRegex(line, r"^[a-z_]+=[^\s#]+$")
        self.assertNotIn("rows without an owner always FAIL", text)
        self.assertIn("tamper 13 runs the verifier on the migrated database", text)
        self.assertIn("a moved subscription next invoice date", text)
        self.assertIn("the same wrong image_256 rendition on a template and its extra image", text)
        self.assertIn("**PASS**: 34 pass, 0 fail, 4 skip, 6 info", text)
        self.assertNotIn("tampers 8 and 9 SKIP (", text)
        # the tool has no release yet: the older rows are from its first revision, not "an earlier release"
        self.assertNotIn("earlier release", text)
        # every results row is rerun at the current revision; unrerun rows were dropped before publishing
        self.assertIn("rerun at this revision", text)
        self.assertNotIn("were not rerun", text)
        table = text.split("| Database | Parity |", 1)[1].split("\n\n", 1)[0]
        table_rows = [line for line in table.splitlines()[2:] if line.startswith("|")]
        self.assertEqual(len(table_rows), 1, table_rows)
        self.assertTrue(table_rows[0].startswith("| `DEMO=0` + seed, `examples/demo/gate.conf` |"), table_rows[0])

    def test_verifier_docstring_names_the_pin_options(self):
        doc = ast.get_docstring(ast.parse(read("tools", "parity_verify.py")))
        for flag in ("--rendition-pins", "--target-image"):
            self.assertIn(flag, doc)
        # pins cover the templates -u creates; bad pins FAIL whether or not the target has product_product
        self.assertIn("get no pin", doc)
        self.assertNotIn("creates or updates", doc)
        self.assertIn("target without product_product too", doc)


if __name__ == "__main__":
    unittest.main()
