# SPDX-License-Identifier: AGPL-3.0-or-later
"""users per group: OpenUpgrade's base 20.0.1.3 group_user_regular insert.

A target-only (uid, base.group_user_regular) row is INFO, not FAIL, only when ALL hold:
(a) upgrade.log shows exactly one base [20.0.1.3>] post-migration res_groups() INSERT, for the target's
base.group_user_regular, base.group_user and base.group_system ids, with no fewer rows than are explained;
the user was in base.group_user and not in base.group_system on the source (the insert's own selection);
(b) the user holds, on both sides, another group (not base.group_user) that implies base.group_user_regular
on the target. Memberships are compared by (gid, uid) pair, so a loss or a same-size swap in any group
FAILs.

Needs REHEARSE_TEST_PG (see test_parity_manifest.py)."""
import os
import sys
import tempfile
import unittest
import uuid

DSN = os.environ.get("REHEARSE_TEST_PG")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
sys.path.insert(0, HERE)

import parity_verify as pv  # noqa: E402
from test_removed_data import HEAD, META, T, stage  # noqa: E402

GROUPS = ("CREATE TABLE res_groups_users_rel (gid int, uid int);"
          "CREATE TABLE res_groups_implied_rel (gid int, hid int);")
REG, USER, SYSTEM = 57, 1, 4
BASE_ROWS = "(1, 7), (36, 7), (1, 8), (40, 8), (1, 9), (4, 9), (36, 9)"  # 7, 8 internal; 9 an admin
SRC = GROUPS + f"INSERT INTO res_groups_users_rel VALUES {BASE_ROWS};"
XIDS = ("INSERT INTO ir_model_data (model, res_id, module, name, noupdate) VALUES "
        f"('res.groups', {REG}, 'base', 'group_user_regular', false), ('res.groups', {USER}, 'base', 'group_user', false),"
        f" ('res.groups', {SYSTEM}, 'base', 'group_system', false);")


def src(extra_rows=()):
    return GROUPS + f"INSERT INTO res_groups_users_rel VALUES {BASE_ROWS}" + "".join(f", {r}" for r in extra_rows) + ";"


def dst(extra_rows, implied="(36, 50), (50, 57)"):
    return (GROUPS + XIDS + f"INSERT INTO res_groups_users_rel VALUES {BASE_ROWS}"
            + "".join(f", {r}" for r in extra_rows) + ";"
            + (f"INSERT INTO res_groups_implied_rel VALUES {implied};" if implied else ""))


def insert(rows, reg=REG, user=USER, system=SYSTEM):  # the logged_query layout of an upgrade.log
    return (f"{T}DEBUG mig OpenUpgrade: {rows} rows affected after 0:00:00.000262 running \n"
            "        INSERT INTO\n            res_groups_users_rel\n            (uid, gid)\n        SELECT\n"
            f"            uid, {reg}\n        FROM\n            res_groups_users_rel\n        WHERE\n"
            f"            gid={user}\n        AND NOT EXISTS (\n"
            "            SELECT uid FROM res_groups_users_rel res_groups_users_rel2\n"
            f"            WHERE gid={system}\n            AND uid=res_groups_users_rel.uid\n        )\n        \n")


POST = f"{T}INFO mig odoo.modules.migration: module base: Running upgrade [20.0.1.3>] post-migration\n"


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestGroupUserRegular(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        cls.pg = psycopg2
        cls.admin = psycopg2.connect(DSN)
        cls.admin.autocommit = True
        cls.dbs, cls.tmp = [], tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cr:
            for db in cls.dbs:
                cr.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        cls.admin.close()

    def db(self, sql):
        name = "t_" + uuid.uuid4().hex[:12]
        with self.admin.cursor() as cr:
            cr.execute(f'CREATE DATABASE "{name}"')
        self.dbs.append(name)
        conn = self.pg.connect(DSN + f" dbname={name}")
        conn.autocommit = True
        cr = conn.cursor()
        cr.execute(META + sql)
        return cr

    def access(self, src_sql, dst_sql, log):
        s, d = self.db(src_sql), self.db(dst_sql)
        path = os.path.join(self.tmp, uuid.uuid4().hex + ".log")
        with open(path, "w") as f:
            f.write(HEAD + log)
        run = pv.Run()
        pv.check_access(run, s, d, pv.Explain(s, d, path, None, {}, []))
        verdict = [r for r in run.results if r["check"] == "users per group"]
        self.assertEqual(len(verdict), 1, run.results)
        return verdict[0], [r for r in run.results if r["status"] == "INFO"]

    def assertFails(self, src_sql, dst_sql, log, msg=None):
        r, info = self.access(src_sql, dst_sql, log)
        self.assertEqual(r["status"], "FAIL", msg)
        self.assertEqual(info, [], msg)
        return r

    def test_logged_insert_and_implied_by_a_held_group_is_info(self):
        r, info = self.access(SRC, dst(["(57, 7)"]), POST + insert(1))
        self.assertEqual(r["status"], "PASS", r)
        self.assertEqual(len(info), 1)
        self.assertIn("target-only members [7] ", info[0]["detail"])
        self.assertIn("upgrade.log:", info[0]["detail"])

    def test_real_log_layout_parses(self):
        s, d = self.db(SRC), self.db(dst([]))
        path = os.path.join(self.tmp, "real.log")
        with open(path, "w") as f:
            f.write(HEAD + POST + insert(8, reg=87))
        self.assertEqual(pv.Explain(s, d, path, None, {}, []).regular[1:], (8, 87, 1, 4))

    def test_without_log_fails(self):
        self.assertFails(SRC, dst(["(57, 7)"]), "")

    def test_insert_outside_base_20013_post_migration_fails(self):
        for log in (insert(1), stage("base", "post-migration") + insert(1),  # [>20.0.1.1]
                    stage("mail", "post-migration") + insert(1), stage("base", "pre-migration") + insert(1),
                    POST + f"{T}INFO mig odoo.modules.migration.base.post: base.post from 19.0.1.3 to 20.0.1.3 in 0.1 seconds\n"
                    + insert(1)):
            self.assertFails(SRC, dst(["(57, 7)"]), log, log)

    def test_insert_for_other_group_ids_fails(self):
        for kw in ({"reg": 99}, {"user": 2}, {"system": 5}):
            self.assertFails(SRC, dst(["(57, 7)"]), POST + insert(1, **kw), kw)

    def test_two_logged_inserts_fail(self):
        self.assertFails(SRC, dst(["(57, 7)"]), POST + insert(1) + insert(1))

    def test_user_without_a_held_implying_group_fails(self):
        for implied in ("(40, 57)", "(36, 50)", None, "(1, 57)"):  # user 8's group; chain broken; none; group_user
            self.assertFails(SRC, dst(["(57, 7)"], implied=implied), POST + insert(1), implied)

    def test_implying_group_held_only_on_the_target_fails(self):  # 41 moved from user 8 to user 7
        self.assertFails(src(["(41, 8)"]), dst(["(41, 7)", "(57, 7)"], implied="(41, 57)"), POST + insert(1))

    def test_user_the_insert_would_not_select_fails(self):  # 9 is in group_system on the source
        self.assertFails(SRC, dst(["(57, 9)"]), POST + insert(1))

    def test_more_rows_than_the_log_inserted_fails(self):
        self.assertFails(SRC, dst(["(57, 7)", "(57, 8)"], implied="(36, 57), (40, 57)"), POST + insert(1))
        self.assertFails(SRC, dst(["(57, 7)"]), POST + insert(0))

    def test_one_explained_one_not_fails(self):
        r = self.assertFails(SRC, dst(["(57, 7)", "(57, 8)"]), POST + insert(2))  # 8 has no implying group
        self.assertIn("57", r["detail"])

    def test_swap_inside_the_group_fails(self):  # 8 held it on the source and lost it; 7 gained it
        r = self.assertFails(src(["(57, 8)"]), dst(["(57, 7)"]), POST + insert(1))
        self.assertIn("(57, 8)", r["detail"])

    def test_duplicate_row_fails(self):
        self.assertFails(SRC, dst(["(57, 7)", "(57, 7)"]), POST + insert(2))

    def test_same_size_swap_in_another_group_fails(self):  # 40 moves from user 8 to user 7: counts equal
        r = self.assertFails(src([]), dst(["(57, 7)"]).replace("(40, 8)", "(40, 7)"), POST + insert(1))
        self.assertIn("(40, 8)", r["detail"])

    def test_same_size_swap_without_any_log_fails(self):
        self.assertFails(src([]), dst([]).replace("(40, 8)", "(40, 7)"), "")

    def test_other_group_differences_still_fail(self):
        r = self.assertFails(SRC, dst(["(57, 7)", "(40, 7)"]), POST + insert(1))
        self.assertIn("40", r["detail"])


if __name__ == "__main__":
    unittest.main()
