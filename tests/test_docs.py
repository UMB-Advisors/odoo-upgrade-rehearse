"""The README links the known limitations, and the verifier's docstring documents its rendition pin options."""
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p)) as f:
        return f.read()


class TestDocs(unittest.TestCase):
    def test_readme_links_known_limitations(self):
        self.assertTrue(os.path.exists(os.path.join(ROOT, "known-limitations.md")))
        self.assertIn("](known-limitations.md)", read("README.md"))

    def test_verifier_docstring_names_the_pin_options(self):
        doc = ast.get_docstring(ast.parse(read("tools", "parity_verify.py")))
        for flag in ("--rendition-pins", "--target-image"):
            self.assertIn(flag, doc)


if __name__ == "__main__":
    unittest.main()
