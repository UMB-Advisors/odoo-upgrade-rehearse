# SPDX-License-Identifier: AGPL-3.0-or-later
"""check_effective_access against the widenings / narrowings TSVs.

A widened cell is excused only by a widenings row whose decided-by is the configured signer's sign-off
("decided-by: SIGNER YYYY-MM-DD", --signer / the gate file's signer=). An unsigned (proposed) row does not
excuse the cell, but moves it from the FAIL detail to an INFO line. Without a signer nothing is signed.
Plain unittest, no database."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import parity_verify as pv  # noqa: E402

TITLE = "no widening: effective access per role"
UNTESTED = "company contexts NOT tested"  # the untested company contexts: an INFO line on every run
SIGNER = "jane.doe"
PROPOSED = "Accept. decided-by: proposed by a reviewer 2026-11-14; sign-off owed"
SIGNED = "Accept. decided-by: jane.doe 2026-11-15"
HDR = "# model\top\trole\tmax\treason\n"


def probe(grants):
    """grants: {(role, model, op): (acl, [record ids])}; every other cell is denied with no records"""
    roles = sorted({r for r, _m, _o in grants} | {3, 8})
    models = sorted({m for _r, m, _o in grants} | {"account.account"})
    access = {str(r): {m: {op: [False, []] for op in pv.OPS} for m in models} for r in roles}
    for (r, m, op), (acl, ids) in grants.items():
        access[str(r)][m][op] = [acl, [[i, i] for i in ids]]
    return {"roles": roles, "models": models, "model_ids": {m: [[1, 10]] for m in models},
            "access": access, "active_users": roles}


# the source: role 8 posts on 1 message; the target lets it post on 3 (a +2 widening)
SRC = {(8, "mail.message", "create"): (True, [1])}
MIG = {(8, "mail.message", "create"): (True, [1, 2, 3])}
# tamper 4: a grant on account.account for the public role 3, which the target denies
TAMPER = {**MIG, (3, "account.account", "read"): (True, list(range(1, 11)))}


class Base(unittest.TestCase):
    def tsv(self, rows):
        f = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False)
        f.write(HDR + "".join("\t".join(map(str, r)) + "\n" for r in rows))
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def verdict(self, widen_rows, signer=SIGNER, mig=MIG, narrow_rows=(), src=SRC):
        run = pv.Run()
        rules = pv.AccessRules(pv.read_narrowings(self.tsv(narrow_rows)), pv.read_widenings(self.tsv(widen_rows), signer),
                               signer)
        pv.check_effective_access(run, probe(src), probe(mig), rules, ({}, []))
        (res,) = [r for r in run.results if r["check"].startswith(TITLE)]
        return res, run.results


class TestWidenings(Base):
    def test_widened_cell_with_no_row_fails_and_is_listed(self):
        res, _ = self.verdict([])
        self.assertEqual(res["status"], "FAIL", res)
        self.assertEqual(len(res["data"]["unrowed"]), 1, res)
        self.assertIn("8/mail.message/create", res["detail"])

    def test_signed_row_explains_the_cell(self):
        res, results = self.verdict([("mail.message", "create", 8, 2, SIGNED)])
        self.assertEqual(res["status"], "PASS", res)
        self.assertEqual(res["data"]["signed"], 1, res)
        self.assertFalse([r for r in results if r["status"] == "INFO" and not r["check"].startswith(UNTESTED)], results)

    def test_proposed_row_does_not_explain_but_goes_to_info(self):
        res, results = self.verdict([("mail.message", "create", 8, 3, PROPOSED)])
        self.assertEqual(res["status"], "FAIL", res)
        self.assertEqual(res["data"]["unrowed"], [], res)
        self.assertEqual(len(res["data"]["unsigned"]), 1, res)
        self.assertNotIn("8/mail.message/create:", res["detail"].split(" (")[0])  # only gaps before the counts
        (info,) = [r for r in results if r["status"] == "INFO" and not r["check"].startswith(UNTESTED)]
        self.assertFalse(info["check"].startswith("no widening"), info)  # tamper 4 reads the first such line
        self.assertIn("mail.message/create/8", info["detail"])
        self.assertIn("sign-off owed", info["detail"])

    def test_without_a_signer_nothing_is_signed(self):
        res, _ = self.verdict([("mail.message", "create", 8, 3, SIGNED)], signer=None)
        self.assertEqual(res["status"], "FAIL", res)
        self.assertEqual(len(res["data"]["unsigned"]), 1, res)

    def test_another_signer_does_not_sign(self):
        res, _ = self.verdict([("mail.message", "create", 8, 3, SIGNED)], signer="john")
        self.assertEqual(res["status"], "FAIL", res)

    def test_exact_role_row_wins_over_star(self):
        rows = [("mail.message", "create", "*", 3, SIGNED)]
        self.assertEqual(self.verdict(rows)[0]["status"], "PASS")
        # a proposed row for role 8 shadows the signed * row
        rows.append(("mail.message", "create", 8, 3, PROPOSED))
        self.assertEqual(self.verdict(rows)[0]["status"], "FAIL")

    def test_signed_row_over_its_bound_fails(self):
        res, _ = self.verdict([("mail.message", "create", 8, 1, SIGNED)])
        self.assertEqual(res["status"], "FAIL", res)
        self.assertTrue(res["data"]["over"], res)

    def test_tamper_4_flips_once_every_real_cell_is_signed(self):
        rows = [("mail.message", "create", 8, 3, SIGNED)]
        self.assertEqual(self.verdict(rows)[0]["status"], "PASS")
        res, _ = self.verdict(rows, mig=TAMPER)
        self.assertEqual(res["status"], "FAIL", res)
        # bin/odoo-upgrade-rehearse widened_cell: the chosen cell is listed as widened, with no errors
        self.assertTrue(any(w.startswith("3/account.account/read:") for w in res["data"]["widened"]), res)
        self.assertTrue(any(w.startswith("3/account.account/read:") for w in res["data"]["unrowed"]), res)
        self.assertFalse(res["data"]["errors"], res)


class TestParser(Base):
    def test_sign_off_must_be_the_signer_with_a_date_at_the_end(self):
        def signed(reason):
            rows, bad = pv.read_widenings(self.tsv([("res.users", "write", 6, 1, reason)]), SIGNER)
            self.assertFalse(bad)
            return rows[("res.users", "write", "6")][1]
        self.assertTrue(signed(SIGNED))
        self.assertFalse(signed(PROPOSED))
        self.assertFalse(signed("decided-by: jane.doe"))
        self.assertFalse(signed("decided-by: jane.doe 2026-11-15; reopened"))
        self.assertFalse(signed("decided-by: jane-doe 2026-11-15"))  # the signer is matched literally

    def test_a_signer_with_regex_or_space_characters_is_refused(self):
        for bad in ("jane doe", ".*", "a|b"):
            with self.assertRaises(ValueError):
                pv.signed_re(bad)

    def test_malformed_and_duplicate_rows_fail(self):
        rows = [("mail.message", "create", 8, 3, SIGNED), ("mail.message", "create", 8, 3, SIGNED),
                ("res.users", "delete", 6, 1, SIGNED), ("res.users", "write", "admin", 1, SIGNED),
                ("res.users", "write", 6, 1)]
        res, _ = self.verdict(rows)
        self.assertEqual(res["status"], "FAIL", res)
        self.assertIn("widenings TSV malformed", res["detail"])

    def test_example_files_parse(self):
        demo = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "demo")
        nar, bad_n = pv.read_narrowings(os.path.join(demo, "narrowings.tsv"))
        wid, bad_w = pv.read_widenings(os.path.join(demo, "widenings.tsv"), SIGNER)
        self.assertEqual((bad_n, bad_w), ([], []))


class TestNarrowings(Base):
    def test_narrowing_row_excuses_its_role_only(self):
        src = {(7, "report.project.task.user", "read"): (True, [1, 2])}
        mig = {(7, "report.project.task.user", "read"): (False, [])}
        for role, status in ((7, "PASS"), (9, "FAIL")):
            row = [("report.project.task.user", "read", role, 2, "the report is admin-only on the target")]
            _, results = self.verdict([], src=src, mig=mig, narrow_rows=row)
            (res,) = [r for r in results if r["check"].startswith("narrowings documented")]
            self.assertEqual(res["status"], status, (role, res))



class TestCompanyContexts(Base):
    """A user with several companies is also probed as UID@CID (that company selected alone). Its cells are
    compared like any other; a TSV row for UID@CID, or a * row, covers them (the UID row does not)."""

    @staticmethod
    def snap(ids):
        s = probe(SRC)
        s["roles"].append("8@2")
        s["access"]["8@2"] = {m: {op: [False, []] for op in pv.OPS} for m in s["models"]}
        s["access"]["8@2"]["mail.message"]["create"] = [True, [[i, i] for i in ids]]
        return s

    def company_verdict(self, rows, mig_ids):
        run = pv.Run()
        rules = pv.AccessRules(pv.read_narrowings(self.tsv([])), pv.read_widenings(self.tsv(rows), SIGNER), SIGNER)
        pv.check_effective_access(run, self.snap([1]), self.snap(mig_ids), rules, ({}, []))
        (res,) = [r for r in run.results if r["check"].startswith(TITLE)]
        return res

    def test_a_widening_with_one_company_selected_fails(self):
        res = self.company_verdict([], [1, 2])
        self.assertEqual(res["status"], "FAIL", res)
        self.assertIn("8@2/mail.message/create", res["detail"])

    def test_a_company_context_is_covered_by_its_own_row_only_not_by_its_uid_row(self):
        # UID@CID matches UID@CID or *, never the UID row, which is the
        # user's default context. A signed UID row no longer covers the company context it used to cover.
        res = self.company_verdict([("mail.message", "create", "8@2", 1, SIGNED)], [1, 2])
        self.assertEqual(res["status"], "PASS", res)
        for rows in ([("mail.message", "create", "8", 1, SIGNED)], [("mail.message", "create", "8@3", 1, SIGNED)]):
            res = self.company_verdict(rows, [1, 2])
            self.assertEqual(res["status"], "FAIL", (rows, res))
            self.assertIn("8@2/mail.message/create", res["detail"])

    def test_one_row_bounds_a_record_once_across_the_contexts_that_reach_it(self):
        # no double count: roles 8 and 8@2 both gain records 2 and 3, and a * row bounds them at 2. That is 2
        # distinct records (PASS), not 2 + 2 (a false over-bound FAIL); a bound of 1 still FAILs
        src, mig = self.snap([1]), self.snap([1, 2, 3])
        mig["access"]["8"]["mail.message"]["create"] = [True, [[1, 1], [2, 3]]]
        for bound, status in ((2, "PASS"), (1, "FAIL")):
            run = pv.Run()
            rules = pv.AccessRules(pv.read_narrowings(self.tsv([])),
                                   pv.read_widenings(self.tsv([("mail.message", "create", "*", bound, SIGNED)]), SIGNER),
                                   SIGNER)
            pv.check_effective_access(run, src, mig, rules, ({}, []))
            (res,) = [r for r in run.results if r["check"].startswith(TITLE)]
            self.assertEqual(res["status"], status, (bound, res))

    def test_two_users_or_two_operations_gaining_one_record_still_count_twice(self):
        # the dedupe collapses one user's contexts only: users 8 and 9 each gaining record 2 are 2 widenings under a * row, and so
        # are create and write of one user on record 2 under an op-* row
        for grants, row in (({(8, "mail.message", "create"): [1, 2], (9, "mail.message", "create"): [1, 2]},
                             ("mail.message", "create", "*")),
                            ({(8, "mail.message", "create"): [1, 2], (8, "mail.message", "write"): [1, 2]},
                             ("mail.message", "*", "8"))):
            src = probe({k: (True, [1]) for k in grants})
            mig = probe({k: (True, v) for k, v in grants.items()})
            for bound, status in ((2, "PASS"), (1, "FAIL")):
                rows = [row + (bound, SIGNED)]
                run = pv.Run()
                rules = pv.AccessRules(pv.read_narrowings(self.tsv([])), pv.read_widenings(self.tsv(rows), SIGNER), SIGNER)
                pv.check_effective_access(run, src, mig, rules, ({}, []))
                (res,) = [r for r in run.results if r["check"].startswith(TITLE)]
                self.assertEqual(res["status"], status, (row, bound, res))

    def test_a_narrowing_bound_sums_the_cells_it_covers_contexts_included(self):
        # the narrowings TSV bounds the records an entry excuses summed over every cell it covers. Roles 8 and 8@2 each
        # lose record 2: two cells, 2 records against a * row's bound, so a bound of 1 FAILs (the widenings' per-user
        # dedupe is not the narrowings' rule
        src, mig = self.snap([1, 2]), self.snap([1])
        src["access"]["8"]["mail.message"]["create"] = [True, [[1, 2]]]
        for bound, status in ((2, "PASS"), (1, "FAIL")):
            run = pv.Run()
            rules = pv.AccessRules(pv.read_narrowings(self.tsv([("mail.message", "create", "*", bound, "lost")])),
                                   pv.read_widenings(self.tsv([]), SIGNER), SIGNER)
            pv.check_effective_access(run, src, mig, rules, ({}, []))
            (res,) = [r for r in run.results if r["check"].startswith("narrowings documented")]
            self.assertEqual(res["status"], status, (bound, res))

    def test_the_company_contexts_not_tested_are_named_on_their_own_line(self):
        # a PASS says which company contexts it did not test, and which UID@CID roles it did
        run = pv.Run()
        rules = pv.AccessRules(pv.read_narrowings(self.tsv([])),
                               pv.read_widenings(self.tsv([("mail.message", "create", "8@2", 1, SIGNED)]), SIGNER), SIGNER)
        pv.check_effective_access(run, self.snap([1]), self.snap([1, 2]), rules, ({}, []))
        lines = [r for r in run.results if r["check"].startswith(UNTESTED)]
        self.assertEqual(len(lines), 1, run.results)
        line = lines[0]
        self.assertIn("primary-company selection", line["check"])
        self.assertIn("enabled subsets", line["check"])
        self.assertIn("8@2", line["detail"])
        run = pv.Run()
        pv.check_effective_access(run, probe(SRC), probe(MIG), rules, ({}, []))
        lines = [r for r in run.results if r["check"].startswith(UNTESTED)]
        self.assertEqual(len(lines), 1, run.results)
        line = lines[0]
        self.assertIn("no user with several companies", line["detail"])


if __name__ == "__main__":
    unittest.main()
