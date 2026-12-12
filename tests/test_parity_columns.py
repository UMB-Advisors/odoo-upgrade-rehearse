# SPDX-License-Identifier: AGPL-3.0-or-later
"""parity_verify column handling against a real PostgreSQL.

- a subscription column present on the source but dropped on the migrated copy FAILs
  (it used to be intersected away and pass);
- 20.0's uom_id renames (stock_move.product_uom, mrp_bom_line.product_uom_id) are read
  through DST_COLUMN, so equal values PASS and a changed unit still FAILs, also when the
  19.0 column was left behind next to uom_id.

Needs REHEARSE_TEST_PG = a libpq DSN of a throwaway server whose user may CREATE DATABASE
(tests/run-tests.sh, as CI runs it); skipped otherwise."""
import os
import sys
import unittest
import uuid

DSN = os.environ.get("REHEARSE_TEST_PG")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestParityColumns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        import parity_verify
        cls.pv, cls.pg = parity_verify, psycopg2
        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        cls.admin, cls.dbs = admin, []

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cr:
            for db in cls.dbs:
                cr.execute(f'DROP DATABASE IF EXISTS "{db}"')
        cls.admin.close()

    def db(self, sql):
        name = "t_" + uuid.uuid4().hex[:12]
        with self.admin.cursor() as cr:
            cr.execute(f'CREATE DATABASE "{name}"')
        self.dbs.append(name)
        conn = self.pg.connect(DSN + f" dbname={name}")
        conn.autocommit = True
        cr = conn.cursor()
        cr.execute(sql)
        return cr

    def results(self, fn, src_sql, dst_sql):
        run = self.pv.Run()
        fn(run, self.db(src_sql), self.db(dst_sql))
        return {r["check"]: r["status"] for r in run.results}

    STAGE = ("CREATE TABLE sale_subscription_stage (id int, name text, sequence int{extra});"
             "INSERT INTO sale_subscription_stage VALUES (1, 'Draft', 1{val});")

    def stage(self, extra, val):
        return self.STAGE.format(extra=extra, val=val) + "CREATE TABLE sale_subscription (id int, recurring_next_date date);"

    def test_dropped_subscription_column_fails(self):
        src = self.stage(", fold bool", ", true")
        res = self.results(self.pv.check_business, src, self.stage("", ""))
        self.assertEqual(res.get("sale_subscription_stage rows unchanged"), "FAIL", res)

    def test_kept_subscription_columns_pass(self):
        src = self.stage(", fold bool", ", true")
        res = self.results(self.pv.check_business, src, src)
        self.assertIn("PASS", [v for k, v in res.items() if k.startswith("sale_subscription_stage")], res)
        self.assertNotIn("FAIL", [v for k, v in res.items() if k.startswith("sale_subscription_stage")], res)

    STOCK19 = ("CREATE TABLE stock_move (id int, product_id int, product_uom_qty numeric, quantity numeric, "
               "product_uom int, state text); INSERT INTO stock_move VALUES (1, 7, 2, 2, {uom}, 'done');"
               "CREATE TABLE mrp_bom_line (id int, bom_id int, product_id int, product_qty numeric, "
               "product_uom_id int); INSERT INTO mrp_bom_line VALUES (1, 1, 7, 3, {uom});")
    STOCK20 = ("CREATE TABLE stock_move (id int, product_id int, product_uom_qty numeric, quantity numeric, "
               "uom_id int, state text); INSERT INTO stock_move VALUES (1, 7, 2, 2, {uom}, 'done');"
               "CREATE TABLE mrp_bom_line (id int, bom_id int, product_id int, product_qty numeric, "
               "uom_id int); INSERT INTO mrp_bom_line VALUES (1, 1, 7, 3, {uom});")
    MOVE = "stock.move qty/quantity/uom/state per record (1 rows)"
    BOM = "BOM component qty + uom per line (1 rows)"

    def test_renamed_uom_columns_pass(self):
        res = self.results(self.pv.check_stock, self.STOCK19.format(uom=5), self.STOCK20.format(uom=5))
        self.assertEqual((res.get(self.MOVE), res.get(self.BOM)), ("PASS", "PASS"), res)

    def test_leftover_legacy_column_does_not_mask_uom_id(self):
        # the 19.0 column left behind with the old unit, the 20.0 uom_id changed: FAIL
        dst = ("CREATE TABLE stock_move (id int, product_id int, product_uom_qty numeric, quantity numeric, "
               "uom_id int, product_uom int, state text); INSERT INTO stock_move VALUES (1, 7, 2, 2, 6, 5, 'done');"
               "CREATE TABLE mrp_bom_line (id int, bom_id int, product_id int, product_qty numeric, "
               "uom_id int, product_uom_id int); INSERT INTO mrp_bom_line VALUES (1, 1, 7, 3, 6, 5);")
        res = self.results(self.pv.check_stock, self.STOCK19.format(uom=5), dst)
        self.assertEqual((res.get(self.MOVE), res.get(self.BOM)), ("FAIL", "FAIL"), res)

    def test_renamed_uom_columns_still_compare_values(self):
        res = self.results(self.pv.check_stock, self.STOCK19.format(uom=5), self.STOCK20.format(uom=6))
        self.assertEqual((res.get(self.MOVE), res.get(self.BOM)), ("FAIL", "FAIL"), res)


if __name__ == "__main__":
    unittest.main()
