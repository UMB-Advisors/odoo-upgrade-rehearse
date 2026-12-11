"""probe_odoo._filtered asks the ORM about a bounded batch of ids at a time.

Odoo 20 evaluates some record rules record by record, each with a nested access check on a
related record, so one _filtered_access call grows quadratically with the batch: 4,000
account.move.line ids took 6 s and 16,000 over 60 s for one user, and a probe over 286,000
lines ran for hours. Chunking must not change the answer: the same accessible ids and the
same raising ids (still bisected down to single records) as one unbounded call.
Plain unittest, no database: _filtered is lifted out of the probe and driven by a fake model."""
import ast
import contextlib
import os
import unittest

PROBE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "probe_odoo.py")


def load_filtered(chunk=None):
    tree = ast.parse(open(PROBE).read())
    keep = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name == "_filtered")
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "ACCESS_CHUNK" for t in n.targets))]
    ns = {"env": FakeEnv()}
    exec(compile(ast.Module(body=keep, type_ignores=[]), PROBE, "exec"), ns)
    if chunk is not None:
        ns["ACCESS_CHUNK"] = chunk
    return ns["_filtered"]


class FakeCr:
    @contextlib.contextmanager
    def savepoint(self):
        yield


class FakeEnv:
    cr = FakeCr()


class FakeModel:
    """Accessible: even ids. Raising: any batch that holds a multiple of 7, like a rule that errors on one record."""
    def __init__(self):
        self.calls = []

    def browse(self, ids):
        model = self

        class Recs:
            def _filtered_access(self, op):
                model.calls.append(len(ids))
                if any(i % 7 == 0 for i in ids):
                    raise ValueError("rule raises on a record")
                return type("R", (), {"ids": [i for i in ids if i % 2 == 0]})()
        return Recs()


class TestChunkedAccess(unittest.TestCase):
    def test_no_orm_call_exceeds_the_chunk(self):
        f = load_filtered(chunk=50)
        m = FakeModel()
        f(m, list(range(1, 1001)), "read")
        self.assertLessEqual(max(m.calls), 50, "one _filtered_access call got more ids than the chunk")

    def test_chunking_changes_no_answer(self):
        ids = list(range(1, 1001))
        unbounded = load_filtered(chunk=10 ** 9)(FakeModel(), ids, "read")
        chunked = load_filtered(chunk=50)(FakeModel(), ids, "read")
        self.assertEqual(chunked, unbounded)
        self.assertEqual(len(chunked[1]), len([i for i in ids if i % 7 == 0]), "raising ids are still bisected to single records")

    def test_default_chunk_is_bounded(self):
        m = FakeModel()
        load_filtered()(m, list(range(1, 20001)), "read")
        self.assertLessEqual(max(m.calls), 5000, "the shipped ACCESS_CHUNK must bound each call")


if __name__ == "__main__":
    unittest.main()
