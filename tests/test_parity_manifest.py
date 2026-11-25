"""parity_verify's id classification against a real PostgreSQL.

What -u removes or adds on purpose is INFO; everything else still FAILs:
- a gone id is explained only if it is module data (xmlid of an installed module) AND upgrade.log
  shows -u deleting it, or it hangs off (res_model/res_id, cascade FK) a row explained that way;
  owner-less ids and module ids the log does not show deleted FAIL;
- a new id is explained only if -u created it (after the first log timestamp) and it, or the
  record it hangs off, is module data; a mail.message also when its author is module data;
- an attachment with new content is explained only for module data with noupdate false;
- a uom rename is explained only as listed in expected_renames.tsv;
- a company-dependent field is SKIP only if the target lacks it AND an upgrade_analysis lists it as DEL.

Needs REHEARSE_TEST_PG = a libpq DSN of a throwaway server whose user may CREATE DATABASE
(tests/run-tests.sh, as CI runs it); DB-free tests run anyway."""
import os
import sys
import tempfile
import unittest
import uuid

DSN = os.environ.get("REHEARSE_TEST_PG")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import parity_verify as pv  # noqa: E402

META = ("CREATE TABLE ir_module_module (id serial, name text, state text);"
        "INSERT INTO ir_module_module (name, state) VALUES ('mod', 'installed'), ('base', 'installed'), ('gone', 'uninstalled');"
        "CREATE TABLE ir_model_data (id serial, model text, res_id int, module text, name text, noupdate bool);"
        "CREATE TABLE ir_model (id serial, model text, transient bool);"
        "INSERT INTO ir_model (model, transient) VALUES ('x.thing', false), ('x.child', false);"
        "CREATE TABLE x_thing (id int PRIMARY KEY, create_date timestamp);"
        "CREATE TABLE x_child (id int PRIMARY KEY, thing_id int REFERENCES x_thing ON DELETE CASCADE, create_date timestamp);")
OLD, NEW = "'2026-01-01 00:00:00'", "'2026-11-14 20:00:05'"
LOG_HEAD = "2026-11-14 20:00:00,000 1 INFO mig odoo.modules.loading: loading 1 modules...\n"


def unlink(model, ids):
    return f"2026-11-14 20:00:10,000 1 INFO mig odoo.models.unlink: User #1 deleted {model} records with IDs: {ids}\n"


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestManifestClassification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        cls.pg = psycopg2
        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        cls.admin, cls.dbs = admin, []
        cls.tmp = tempfile.mkdtemp()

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
        cr.execute(META + sql)
        return cr

    def explain(self, s, d, log, tables=None):
        path = os.path.join(self.tmp, uuid.uuid4().hex + ".log")
        with open(path, "w") as f:
            f.write(LOG_HEAD + log)
        return pv.Explain(s, d, path, None, {}, None, tables)

    def counts(self, src, dst, log="", renames=None, tables=None):
        s, d = self.db(src), self.db(dst)
        run = pv.Run()
        pv.check_counts(run, s, d, self.explain(s, d, log, tables), renames or {}, **({"tables": tables} if tables else {}))
        return run.results

    @staticmethod
    def line(results, prefix, status=None):
        hits = [r for r in results if r["check"].startswith(prefix) and r["status"] != "INFO"]
        assert len(hits) == 1, results
        return hits[0]

    @staticmethod
    def info(results):
        return [r for r in results if r["status"] == "INFO"]

    # ---- gone ids
    OWNED = "INSERT INTO ir_model_data (model, res_id, module, name, noupdate) VALUES ('x.thing', 1, 'mod', 'one', false);"

    def test_module_id_deleted_by_u_is_info(self):
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED,
                          f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED, unlink("x.thing", [1]))
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)
        self.assertIn("mod data deleted by -u", self.info(res)[0]["detail"])

    def test_module_id_gone_without_a_log_line_fails(self):
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED,
                          f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED, unlink("x.thing", [2]))
        r = self.line(res, "rows per model")
        self.assertEqual(r["status"], "FAIL", res)
        self.assertEqual(r["data"]["unexplained"], ["x.thing:1"])
        self.assertIn("owner: mod", r["detail"])

    def test_openupgrade_sql_delete_by_id_explains_a_module_row(self):
        sql = ("2026-11-14 20:00:10,000 1 DEBUG mig OpenUpgrade: 1 rows affected after 0:00:00.0002 running "
               "DELETE FROM \"x_thing\" WHERE id IN (1)\n")
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED,
                          f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED, sql)
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)
        zero = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED,
                           f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED, sql.replace(": 1 rows", ": 0 rows"))
        self.assertEqual(self.line(zero, "rows per model")["status"], "FAIL", zero)

    def test_ownerless_id_fails_even_when_logged(self):
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});",
                          f"INSERT INTO x_thing VALUES (2, {OLD});", unlink("x.thing", [1]))
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.thing:1"]), res)
        self.assertIn("no owner", r["detail"])

    def test_xmlid_of_uninstalled_module_is_no_owner(self):
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});"
                          "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.thing', 1, 'gone', 'one');",
                          f"INSERT INTO x_thing VALUES (2, {OLD});", unlink("x.thing", [1]))
        self.assertEqual(self.line(res, "rows per model")["status"], "FAIL", res)

    def test_cascade_child_of_a_removed_module_row_is_info_of_a_live_row_fails(self):
        src = (f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD}); INSERT INTO x_child VALUES (5, 1, {OLD}), (6, 2, {OLD});"
               + self.OWNED)
        ok = self.counts(src, f"INSERT INTO x_thing VALUES (2, {OLD}); INSERT INTO x_child VALUES (6, 2, {OLD});" + self.OWNED,
                         unlink("x.thing", [1]))
        self.assertEqual(self.line(ok, "rows per model")["status"], "PASS", ok)
        bad = self.counts(src, f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED, "")
        r = self.line(bad, "rows per model")
        self.assertEqual((r["status"], sorted(r["data"]["unexplained"])), ("FAIL", ["x.child:5", "x.child:6"]), bad)

    def test_ownerless_rows_of_a_predicate_delete_fail_and_name_the_stage(self):
        log = ("2026-11-14 20:00:09,000 1 INFO mig odoo.modules.migration: module mod: Running upgrade [20.0.1.1>] pre-migration\n"
               "2026-11-14 20:00:10,000 1 DEBUG mig OpenUpgrade: 1 rows affected after 0:00:00.0002 running "
               "DELETE FROM x_thing WHERE create_date < now()\n")
        res = self.counts(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});", f"INSERT INTO x_thing VALUES (2, {OLD});", log)
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.thing:1"]), res)
        self.assertIn("deleted by -u in mod pre-migration predicate DELETE (upgrade.log:3, 1 rows)", r["detail"])

    # ---- payment.method split copies (payment 20.0.2.0 pre-migration)
    PAY = ("INSERT INTO ir_model (model, transient) VALUES ('payment.method', false);"
           "CREATE TABLE payment_method (id int PRIMARY KEY, provider_id int, code text, name jsonb, sequence int,"
           " create_date timestamp, write_date timestamp);"
           "CREATE TABLE payment_method_payment_provider_rel (payment_method_id int, payment_provider_id int);")
    SPLIT = ("2026-11-14 20:00:10,000 1 DEBUG mig OpenUpgrade: 1 rows affected after 0:00:00.0005 running \n"
             "        INSERT INTO payment_method (id, provider_id, \"sequence\", \"code\")\n")

    def pay(self, dst_rows, src_extra="", log=None, files=False):
        src = (self.PAY + f"INSERT INTO payment_method VALUES (1, NULL, 'wire', '{{\"en_US\": \"Wire\"}}', 1, {OLD}, {OLD});"
               "INSERT INTO payment_method_payment_provider_rel VALUES (1, 7), (1, 8);" + src_extra)
        dst = self.PAY + f"INSERT INTO payment_method VALUES (1, 7, 'wire', '{{\"en_US\": \"Wire\"}}', 1, {OLD}, {OLD});" + dst_rows
        log = self.SPLIT if log is None else log
        if files:
            return self.files(src, dst, log)
        return self.counts(src, dst, log)

    COPY = f"INSERT INTO payment_method VALUES (5, 8, 'wire', '{{\"en_US\": \"Wire\"}}', 1, {OLD}, {OLD});"

    def test_split_copy_of_a_kept_method_is_info(self):
        ok = self.pay(self.COPY)
        self.assertEqual(self.line(ok, "rows per model")["status"], "PASS", ok)
        self.assertIn("split copy of kept payment.method 1 for payment.provider 8", self.info(ok)[0]["detail"])

    def test_new_method_that_is_not_a_logged_split_copy_fails(self):
        for rows, log in ((self.COPY.replace(", 8, ", ", 9, "), None),       # provider not linked to K on the source
                          (self.COPY.replace("'wire'", "'card'"), None),      # not equal to the kept method
                          (self.COPY, ""),                                     # no split INSERT in the log
                          (self.COPY + self.COPY.replace("(5,", "(6,"), None)):  # more copies than the log's 1 row
            res = self.pay(rows, log=log)
            r = self.line(res, "rows per model")
            self.assertEqual(r["status"], "FAIL", (rows, log, res))
            self.assertEqual(len(r["data"]["unexplained"]), 1, res)

    def test_image_copied_with_a_split_method_is_info_another_fails(self):
        att = (f"INSERT INTO ir_attachment VALUES (10, NULL, 'c1', 'payment.method', 'image', 1, 'image', 'a', NULL, {OLD}, {OLD});")
        copy = f"INSERT INTO ir_attachment VALUES (11, NULL, 'c1', 'payment.method', 'image', 5, 'image', 'a', NULL, {OLD}, {OLD});"
        ok = self.pay(self.COPY + att + copy, att, files=True)
        self.assertEqual(self.line(ok, "attachment rows")["status"], "PASS", ok)
        other = self.pay(self.COPY + att + copy.replace("'c1'", "'c2'"), att, files=True)
        self.assertEqual(self.line(other, "attachment rows")["data"]["unexplained"], ["ir.attachment:11"], other)

    # ---- new ids
    def test_new_module_row_after_start_is_info_before_start_or_ownerless_fails(self):
        src = f"INSERT INTO x_thing VALUES (1, {OLD});"
        own = "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.thing', 9, 'mod', 'nine');"
        ok = self.counts(src, f"INSERT INTO x_thing VALUES (1, {OLD}), (9, {NEW});" + own)
        self.assertEqual(self.line(ok, "rows per model")["status"], "PASS", ok)
        self.assertIn("created by -u", self.info(ok)[0]["detail"])
        early = self.counts(src, f"INSERT INTO x_thing VALUES (1, {OLD}), (9, {OLD});" + own)
        self.assertEqual(self.line(early, "rows per model")["data"]["unexplained"], ["x.thing:9"], early)
        orphan = self.counts(src, f"INSERT INTO x_thing VALUES (1, {OLD}), (9, {NEW});")
        self.assertEqual(self.line(orphan, "rows per model")["data"]["unexplained"], ["x.thing:9"], orphan)

    def test_rows_of_a_model_empty_on_the_source_are_compared(self):
        res = self.counts("", f"INSERT INTO x_thing VALUES (9, {NEW});")
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.thing:9"]), res)
        res = self.counts("", f"INSERT INTO x_thing VALUES (9, {NEW});"
                              "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.thing', 9, 'mod', 'nine');")
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)

    FRESH = ("INSERT INTO ir_model (model, transient) VALUES ('x.fresh', false), ('x.wizard', true);"
             "CREATE TABLE x_fresh (id int PRIMARY KEY, create_date timestamp);"
             "CREATE TABLE x_wizard (id int PRIMARY KEY, create_date timestamp);")

    def test_rows_of_a_model_only_the_target_has_are_compared(self):
        # x.fresh is a model the source does not register: every target row is a new id, explained or FAIL
        res = self.counts("", self.FRESH + f"INSERT INTO x_fresh VALUES (8, {OLD}), (9, {NEW});"
                                           f"INSERT INTO x_wizard VALUES (1, {NEW});"
                                           "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.fresh', 9, 'mod', 'nine');")
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.fresh:8"]), res)
        self.assertIn("x.fresh: new on the target", r["detail"])
        res = self.counts("", self.FRESH + f"INSERT INTO x_fresh VALUES (9, {NEW});"
                                           "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.fresh', 9, 'mod', 'nine');")
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)
        self.assertIn("created by -u", self.info(res)[0]["detail"])

    def test_a_source_view_or_missing_table_does_not_hide_the_target_table(self):
        # the source line skipped a view or a missing table before it compared anything, and the target loop then
        # skipped the model because the source registers it: a stored row 99 with no owner passed
        models = "INSERT INTO ir_model (model, transient) VALUES ('x.report', false), ('x.nothing', false);"
        dst = (models + f"CREATE TABLE x_report (id int PRIMARY KEY, create_date timestamp); INSERT INTO x_report VALUES (99, {NEW});"
               f"CREATE TABLE x_nothing (id int PRIMARY KEY, create_date timestamp); INSERT INTO x_nothing VALUES (98, {NEW});")
        res = self.counts(models + "CREATE VIEW x_report AS SELECT 1::int AS id;", dst)
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.nothing:98", "x.report:99"]), res)
        owned = ("INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.report', 99, 'mod', 'n99'),"
                 " ('x.nothing', 98, 'mod', 'n98');")
        res = self.counts(models + "CREATE VIEW x_report AS SELECT 1::int AS id;", dst + owned)
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)  # explained, so the row diff ran

    def test_an_empty_successor_of_a_view_is_compared(self):
        # an empty successor was skipped because a predecessor still had rows, though that predecessor is a
        # view that no line compared
        models = "INSERT INTO ir_model (model, transient) VALUES ('x.report', false), ('x.stored', false);"
        src = models + "CREATE VIEW x_report AS SELECT 1::int AS id; CREATE TABLE x_stored (id int PRIMARY KEY, create_date timestamp);"
        dst = models + f"CREATE TABLE x_stored (id int PRIMARY KEY, create_date timestamp); INSERT INTO x_stored VALUES (99, {NEW});"
        res = self.counts(src, dst, renames={"x.report": "x.stored"})
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.stored:99"]), res)

    ACTIONS = ("INSERT INTO ir_model (model, transient) VALUES ('ir.actions.server', false);"
               "CREATE TABLE ir_actions (id int PRIMARY KEY, create_date timestamp);"
               "CREATE TABLE ir_act_server (id int PRIMARY KEY, create_date timestamp);"
               f"INSERT INTO ir_actions VALUES (1, {OLD}); INSERT INTO ir_act_server VALUES (1, {OLD});")

    def test_rows_of_a_model_with_its_own_table_name_are_compared(self):
        # the table was always model.replace('.', '_'): ir.actions.server is ir_act_server, which nothing read
        src = self.ACTIONS
        dst = self.ACTIONS + f"INSERT INTO ir_actions VALUES (99, {NEW}); INSERT INTO ir_act_server VALUES (99, {NEW});"
        r = self.line(self.counts(src, dst), "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["ir.actions.server:99"]), r)
        owned = dst + "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.actions.server', 99, 'mod', 'act');"
        self.assertEqual(self.line(self.counts(src, owned), "rows per model")["status"], "PASS")
        gone = self.line(self.counts(src, self.ACTIONS.replace("INSERT INTO ir_act_server VALUES (1,", "SELECT 0 WHERE false; --")),
                         "rows per model")
        self.assertEqual(gone["status"], "FAIL", gone)  # a row lost from ir_act_server is a gone id

    INH = ("INSERT INTO ir_model (model, transient) VALUES ('ir.actions.actions', false), ('ir.actions.act_window', false),"
           " ('ir.actions.server', false), ('ir.actions.act_window.view', false);"
           "CREATE TABLE ir_actions (id int PRIMARY KEY, create_date timestamp);"
           "CREATE TABLE ir_act_window (PRIMARY KEY (id)) INHERITS (ir_actions);"
           "CREATE TABLE ir_act_server (PRIMARY KEY (id)) INHERITS (ir_actions);"
           "CREATE TABLE ir_act_window_view (id int PRIMARY KEY, create_date timestamp);"
           f"INSERT INTO ir_act_window VALUES (5, {OLD}); INSERT INTO ir_act_window_view VALUES (1, {OLD});"
           "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.actions.act_window', 5, 'mod', 'w5');")

    def test_a_window_view_xmlid_owns_no_action(self):
        # ir.actions.act_window.view is no action (own table and sequence, no INHERITS); fam() put it in
        # the actions' id space, so its xmlid res_id 7 explained a new action 7
        view7 = "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.actions.act_window.view', 7, 'mod', 'v7');"
        r = self.line(self.counts(self.INH + view7, self.INH + view7 + f"INSERT INTO ir_act_server VALUES (7, {NEW});"),
                      "rows per model")
        self.assertEqual(r["status"], "FAIL", r)
        self.assertIn("ir.actions.server:7", r["data"]["unexplained"], r)
        act7 = "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.actions.server', 7, 'mod', 'a7');"
        ok = self.counts(self.INH, self.INH + act7 + f"INSERT INTO ir_act_server VALUES (7, {NEW});")
        self.assertEqual(self.line(ok, "rows per model")["status"], "PASS", ok)  # an action's own xmlid still owns it

    def test_a_table_the_probe_names_is_compared(self):
        # a model with a custom _table that no map knows is read from the probe snapshot's tables
        models = "INSERT INTO ir_model (model, transient) VALUES ('x.custom', false);"
        base = models + f"CREATE TABLE x_weird (id int PRIMARY KEY, create_date timestamp); INSERT INTO x_weird VALUES (1, {OLD});"
        tables = ({"x.custom": "x_weird"}, {"x.custom": "x_weird"})
        r = self.line(self.counts(base, base + f"INSERT INTO x_weird VALUES (5, {NEW});", tables=tables), "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.custom:5"]), r)

    ACL_SRC = ("CREATE TABLE ir_model_access (id int PRIMARY KEY, name text, model_id int, group_id int, active bool,"
               " perm_create bool, perm_read bool, perm_write bool, perm_unlink bool);"
               "CREATE TABLE ir_rule (id int PRIMARY KEY, name text, model_id int, active bool, domain_force text,"
               " perm_create bool, perm_read bool, perm_write bool, perm_unlink bool);"
               "CREATE TABLE rule_group_rel (rule_group_id int, group_id int);"
               "CREATE TABLE res_groups_implied_rel (gid int, hid int);"
               # custom acl: group 7 reads and writes; module acl: group 7 reads; custom rule: group 7 writes under [x]
               "INSERT INTO ir_model_access VALUES (5, 'custom acl', 1, 7, true, false, true, true, false),"
               " (6, 'module acl', 1, 7, true, false, true, false, false);"
               "INSERT INTO ir_rule VALUES (8, 'custom rule', 1, true, '[x]', false, false, true, false),"
               " (9, 'old rule', 1, false, '[y]', false, false, true, false);"
               "INSERT INTO rule_group_rel VALUES (8, 7);"
               "INSERT INTO res_groups_implied_rel VALUES (9, 7), (10, 7);"  # groups 9 and 10 imply group 7
               "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.model.access', 6, 'mod', 'acl'),"
               " ('ir.model.access', 5, '__export__', 'acl5');")
    GROUPS = ("INSERT INTO ir_model (model, transient) VALUES ('res.groups', false);"
              "CREATE TABLE res_groups (id int PRIMARY KEY, create_date timestamp);"
              f"INSERT INTO res_groups VALUES (7, {OLD}), (8, {OLD}), (9, {OLD}), (10, {OLD});"
              "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('res.groups', 7, 'base', 'group_user');")
    ACL_DST = (GROUPS + "INSERT INTO ir_model (model, transient) VALUES ('ir.access', false);"
               "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.access', 1, 'mod', 'access_one');"
               "CREATE TABLE ir_access (id int PRIMARY KEY, name text, group_id int REFERENCES res_groups ON DELETE CASCADE,"
               " model_id int, domain text, operation text, create_date timestamp, active bool DEFAULT true);"
               "INSERT INTO ir_access VALUES"
               f" (1, 'module access', 7, 1, NULL, 'r', {NEW}),"
               f" (10, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[x]', 'u', {NEW}),"
               f" (11, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[x]', 'u', {NEW}),"  # a second row for one key
               f" (12, 'Migrated from v19 (module acl)', 7, 1, NULL, 'r', {NEW}),"  # no custom origin
               f" (14, 'Migrated from v19 (custom acl, old rule)', 7, 1, '[y]', 'u', {NEW}),"  # an inactive origin
               f" (13, 'module access', 7, 1, NULL, 'r', {NEW}),"  # a copy of a module row without its xmlid
               f" (15, 'Migrated from v19 (custom acl)', 8, 1, NULL, 'r', {NEW}),"  # forged: a group no origin names or implies
               f" (16, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[forged]', 'u', {NEW}),"  # forged: no origin has this domain
               f" (17, 'Migrated from v19 (custom acl)', 10, 1, NULL, 'd', {NEW}),"  # forged: no origin permits unlink
               f" (18, 'Migrated from v19 (custom acl)', 9, 1, NULL, 'r', {NEW});")  # group 9 implies the ACL's group 7
    BASE_END = ("2026-11-14 20:00:20,000 1 INFO mig odoo.modules.migration: module base: Running upgrade [$20.0.1.3] "
                "end-migration\n")

    def test_ir_access_rows_only_from_custom_19_access_are_explained(self):
        # ir.access is new in 20: module rows created by -u and rows base end-migration made from custom 19 ACLs and
        # rules are INFO; a duplicate, a module-only or inactive origin, a row hanging off a module group, or a row
        # that its origins do not derive (group, domain or operation) FAIL
        res = self.counts(self.GROUPS + self.ACL_SRC, self.ACL_DST, self.BASE_END)
        r = self.line(res, "rows per model")
        # ir_access() on this source, derived by hand: ACL 5 (custom, group 7: read, write) and ACL 6 (module, group 7:
        # read) write the keys (7|9|10, m, r) and ACL 5 (7|9|10, m, u), where 9 and 10 imply 7; rule 8 gives (7, m, u)
        # the domain [x]. Postprocess drops the keys of 9 and 10 (no domain, not added by hand: an implying group
        # keeps nothing of its own), keeps (7, m, r) (ACL 5 is custom: allow all) and (7, m, u) under [x]. So exactly
        # two rows: group 7 NULL r (origin ACL 5 or 6, whichever wrote the key last) and group 7 [x] u (rule 8 + ACL 5)
        self.assertEqual((r["status"], r["data"]["unexplained"]),
                         ("FAIL", [f"ir.access:{i}" for i in (11, 13, 14, 15, 16, 17, 18)]), res)
        detail = " ".join(i["detail"] for i in self.info(res))
        self.assertIn("migrated by base end-migration from custom 19 access on x.thing", detail)
        res = self.counts(self.GROUPS + self.ACL_SRC, self.ACL_DST)  # no end-migration stage in the log: nothing was migrated
        self.assertEqual(self.line(res, "rows per model")["data"]["unexplained"],
                         [f"ir.access:{i}" for i in (10, 11, 12, 13, 14, 15, 16, 17, 18)], res)

    def test_a_forged_migrated_from_v19_name_does_not_explain_a_row(self):
        # B1: the name alone explains nothing. Each forged row names real custom origins, and each differs from what
        # they derive in exactly one respect: group, domain, operation
        for fake in ("(15, 'Migrated from v19 (custom acl)', 8, 1, NULL, 'r')",              # unrelated group
                     "(15, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[forged]', 'u')",  # foreign domain
                     "(15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'd')",              # unlink: no origin has it
                     "(15, 'Migrated from v19 (custom acl)', 7, 1, '[x]', 'r')",             # a rule's domain, ACL-only origin
                     "(15, 'Migrated from v19 (custom rule)', 7, 1, NULL, 'u')"):            # a rule-only origin gives no unrestricted row
            dst = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0] + f"INSERT INTO ir_access VALUES {fake[:-1]}, {NEW});"
            res = self.counts(self.GROUPS + self.ACL_SRC, dst, self.BASE_END)
            self.assertEqual(self.line(res, "rows per model")["data"]["unexplained"], ["ir.access:15"], (fake, res))
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        ok = head + (f"INSERT INTO ir_access VALUES (15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'r', {NEW}),"
                     f" (16, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[x]', 'u', {NEW});")
        self.assertEqual(self.line(self.counts(self.GROUPS + self.ACL_SRC, ok, self.BASE_END), "rows per model")["status"],
                         "PASS")  # the two rows ir_access() makes: the derivable twin of the forged rows
        # H1(a): one unrestricted 'ru' row, though the custom write rule restricts the write to [x]
        a = head + f"INSERT INTO ir_access VALUES (15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'ru', {NEW});"
        self.assertEqual(self.line(self.counts(self.GROUPS + self.ACL_SRC, a, self.BASE_END), "rows per model")
                         ["data"]["unexplained"], ["ir.access:15"])

    # ---- migrated access, derived exactly (H1)
    def access_verdict(self, src, dst, log=BASE_END, extra=""):
        users = "CREATE TABLE res_groups_users_rel (gid int, uid int);"
        s, d = self.db(self.GROUPS + src + users), self.db(dst + users)
        run = pv.Run()
        pv.check_access(run, s, d, self.explain(s, d, log))
        return self.line(run.results, "migrated ir.access rows")

    TWO = (f"INSERT INTO ir_access VALUES (15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'r', {NEW}),"
           f" (16, 'Migrated from v19 (custom rule, custom acl)', 7, 1, '[x]', 'u', {NEW});")

    def test_the_migrated_access_rows_must_equal_what_ir_access_makes(self):
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        r = self.access_verdict(self.ACL_SRC, head + self.TWO)
        self.assertEqual(r["status"], "PASS", r)
        # a row ir_access() makes is absent: a custom ACL that stopped granting
        r = self.access_verdict(self.ACL_SRC, head + self.TWO.split("),")[0] + ");")
        self.assertEqual(r["status"], "FAIL", r)
        self.assertIn("1 expected rows absent", r["detail"])
        # a surplus row, a second row for one key, and no row at all
        r = self.access_verdict(self.ACL_SRC, head + self.TWO[:-1]
                                + f", (17, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'r', {NEW});")
        self.assertEqual((r["status"], r["data"]["unexpected"][0][:12]), ("FAIL", "ir.access:17"), r)
        self.assertEqual(self.access_verdict(self.ACL_SRC, head)["status"], "FAIL")

    def test_an_inactive_migrated_row_is_no_access(self):
        # ir_access() makes every row active; a row switched off on the target lost its permission
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        r = self.access_verdict(self.ACL_SRC, head + self.TWO + "UPDATE ir_access SET active = false WHERE id = 16;")
        self.assertEqual(r["status"], "FAIL", r)
        self.assertIn("unexpected ir.access:16", r["detail"])

    def test_h1_an_operation_a_source_rule_restricts_is_not_unrestricted(self):
        # H1(a): 'ru' with no domain, though the custom write rule limits the write to [x]
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        r = self.access_verdict(self.ACL_SRC, head + f"INSERT INTO ir_access VALUES (15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'ru', {NEW});")
        self.assertEqual(r["status"], "FAIL", r)
        self.assertIn("unexpected ir.access:15", r["detail"])

    def test_h1_a_rule_without_a_granting_acl_makes_no_row(self):
        # H1(b): a custom rule on create for group 7, but no ACL grants create to 7 (or anyone): ir_access() skips the key
        src = self.ACL_SRC + "INSERT INTO ir_rule VALUES (20, 'rule only', 1, true, '[z]', true, false, false, false);" \
                             "INSERT INTO rule_group_rel VALUES (20, 7);"
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        self.assertEqual(self.access_verdict(src, head + self.TWO)["status"], "PASS")  # nothing is made for it
        r = self.access_verdict(src, head + self.TWO[:-1]
                                + f", (17, 'Migrated from v19 (rule only)', 7, 1, '[z]', 'c', {NEW});")
        self.assertEqual((r["status"], r["data"]["unexpected"][0][:12]), ("FAIL", "ir.access:17"), r)

    def test_h1_a_module_acl_padded_with_an_unrelated_custom_origin_is_no_row(self):
        # H1(c): a module ACL for group 8 (no custom ACL or rule for it): ir_access() makes nothing for group 8, so a
        # row naming it with an unrelated custom origin is a forgery, not a migration
        src = self.ACL_SRC + ("INSERT INTO ir_model_access VALUES (21, 'module acl8', 1, 8, true, false, true, false, false);"
                              "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.model.access', 21, 'mod', 'acl8');")
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        self.assertEqual(self.access_verdict(src, head + self.TWO)["status"], "PASS")
        r = self.access_verdict(src, head + self.TWO[:-1]
                                + f", (17, 'Migrated from v19 (module acl8, custom acl)', 8, 1, NULL, 'r', {NEW});")
        self.assertEqual((r["status"], r["data"]["unexpected"][0][:12]), ("FAIL", "ir.access:17"), r)

    def test_h1_a_null_res_id_among_module_xmlids_changes_what_ir_access_reads(self):
        # custom_record() is `id NOT IN (...)`: one NULL res_id in ir_model_data makes it NULL, so every ACL is manual and
        # every rule is left out: ACL 5 now gives group 7 an unrestricted 'ru' row and rule 8 gives nothing
        src = self.ACL_SRC + "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('ir.rule', NULL, 'mod', 'broken');"
        head = self.ACL_DST.split("INSERT INTO ir_access VALUES")[0]
        self.assertEqual(self.access_verdict(src, head + self.TWO)["status"], "FAIL")
        self.assertEqual(self.access_verdict(
            src, head + f"INSERT INTO ir_access VALUES (15, 'Migrated from v19 (custom acl)', 7, 1, NULL, 'ru', {NEW});")["status"],
            "PASS")

    def test_a_log_line_that_only_ends_like_the_base_stage_does_not_start_it(self):
        # B5: the stage line is anchored to the migration logger; a message that merely ends with its text is not it
        for line in ("note: module base: Running upgrade [$20.0.1.3] end-migration\n",
                     "2026-11-14 20:00:20,000 1 INFO mig some.other.logger: module base: Running upgrade [$20.0.1.3] end-migration\n"):
            res = self.counts(self.GROUPS + self.ACL_SRC, self.ACL_DST, line)
            self.assertIn("ir.access:10", self.line(res, "rows per model")["data"]["unexplained"], (line, res))

    def test_an_origin_name_with_a_comma_is_split_by_the_names_the_source_has(self):
        # B4: 'Migrated from v19 (a, b)' may be one origin named 'a, b'; it is explained when the split names real origins
        src = (self.GROUPS + self.ACL_SRC).replace("'custom acl'", "'custom, acl'")
        dst = self.ACL_DST.replace("custom rule, custom acl", "custom rule, custom, acl").replace("(custom acl)", "(custom, acl)")
        res = self.counts(src, dst, self.BASE_END)
        un = self.line(res, "rows per model")["data"]["unexplained"]
        self.assertNotIn("ir.access:10", un, res)
        res = self.counts(src, dst.replace("custom rule, custom, acl", "custom rule, other, acl"), self.BASE_END)
        self.assertIn("ir.access:10", self.line(res, "rows per model")["data"]["unexplained"], res)  # 'other' is no origin

    def test_splitting_an_origin_list_is_not_exponential(self):
        # B4: names 'a', 'a, a', ... make every prefix a candidate; an unknown last token must not cost 2**n lookups
        class Counted(set):
            calls = 0

            def __contains__(self, x):
                Counted.calls += 1
                return set.__contains__(self, x)
        n = 18
        known = Counted(", ".join(["a"] * k) for k in range(1, n + 1))
        self.assertEqual(pv.Explain._origin_names(", ".join(["a"] * n + ["zz"]), known), [])
        self.assertLess(Counted.calls, 2000)
        self.assertIn(frozenset({"a, a, a"}), pv.Explain._origin_names("a, a, a", known))

    def test_a_long_origin_list_is_split_not_refused(self):
        # 41 origins used to fail closed at the 40-token cap, though every one is a known name
        known = {f"acl {i}" for i in range(41)}
        self.assertEqual(pv.Explain._origin_names(", ".join(sorted(known)), known), [frozenset(known)])

    def test_a_cascade_fk_to_module_data_is_no_owner_of_a_new_row(self):
        # B2: a new owner-less row whose cascade FK points at module data (an ir.filters row with action_id on a module
        # action) FAILs; a (model, res_id) message of module data stays explained
        src = f"INSERT INTO x_thing VALUES (1, {OLD});"
        parent = (f"INSERT INTO x_thing VALUES (1, {OLD}), (9, {NEW});"
                  "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.thing', 9, 'mod', 'nine');")
        res = self.counts(src, parent + f"INSERT INTO x_child VALUES (5, 9, {NEW});")
        r = self.line(res, "rows per model")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["x.child:5"]), res)
        res = self.counts(src, parent)  # without the child: the module row is INFO
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)

    RENAMED = ("INSERT INTO ir_model (model, transient) VALUES ('x.old', false), ('x.new', false);"
               "CREATE TABLE x_new (id int PRIMARY KEY, create_date timestamp);")

    def renamed_counts(self, src, dst):
        s, d = self.db(src), self.db(dst)
        renames = {"x.old": "x.new"}
        run = pv.Run()
        path = os.path.join(self.tmp, uuid.uuid4().hex + ".log")
        with open(path, "w") as f:
            f.write(LOG_HEAD)
        pv.check_counts(run, s, d, pv.Explain(s, d, path, None, renames), renames)
        return run.results

    def test_rows_of_a_renamed_model_empty_on_the_source_are_compared(self):
        # x.old is empty on the source and renamed to x.new, a model new in the target: x.new's row 9 is new
        res = self.renamed_counts("CREATE TABLE x_old (id int PRIMARY KEY, create_date timestamp);"
                                  "INSERT INTO ir_model (model, transient) VALUES ('x.old', false);",
                                  self.RENAMED + f"INSERT INTO x_new VALUES (9, {NEW});")
        self.assertEqual(self.line(res, "rows per model")["status"], "FAIL", res)

    def test_rows_a_rename_carried_into_a_successor_empty_on_the_source_are_not_new(self):
        # x.old's row 4 is kept as x.new's row 4; x.new is empty on the source: one comparison, no new row
        res = self.renamed_counts(self.RENAMED + "CREATE TABLE x_old (id int PRIMARY KEY, create_date timestamp);"
                                  f"INSERT INTO x_old VALUES (4, {OLD});",
                                  self.RENAMED + f"INSERT INTO x_new VALUES (4, {OLD});")
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)

    def test_no_log_explains_nothing(self):
        s = self.db(f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED)
        d = self.db(f"INSERT INTO x_thing VALUES (2, {OLD});")
        run = pv.Run()
        pv.check_counts(run, s, d, pv.Explain(s, d, None, None, {}), {})
        self.assertEqual(self.line(run.results, "rows per model")["status"], "FAIL")

    # ---- a model whose _table is not model_table(): the probe's tables map names it (tamper a5)
    CUSTOM = ("CREATE TABLE x_custom_t (id int PRIMARY KEY, create_date timestamp);"
              "INSERT INTO ir_model (model, transient) VALUES ('x.custom', false);")
    CUSTOM_TABLES = ({"x.custom": "x_custom_t"}, {"x.custom": "x_custom_t"})

    def test_a_row_of_a_model_with_its_own_table_is_read_from_that_table(self):
        owned = ("INSERT INTO ir_model_data (model, res_id, module, name, noupdate)"
                 " VALUES ('x.custom', 5, 'mod', 'five', false);")
        res = self.counts(self.CUSTOM, self.CUSTOM + f"INSERT INTO x_custom_t VALUES (5, {NEW});" + owned,
                          unlink("x.thing", [9]), tables=self.CUSTOM_TABLES)
        self.assertEqual(self.line(res, "rows per model")["status"], "PASS", res)  # created by -u: explained
        res = self.counts(self.CUSTOM, self.CUSTOM + f"INSERT INTO x_custom_t VALUES (5, {OLD});" + owned,
                          unlink("x.thing", [9]), tables=self.CUSTOM_TABLES)
        self.assertEqual(self.line(res, "rows per model")["status"], "FAIL", res)  # created before -u: not explained

    def test_an_action_subtype_is_read_from_ir_actions_not_its_own_table(self):
        # ir.actions.act_window's _table is ir_act_window (a subtype: only its own ids); its rows and ids are ir_actions'
        s = self.db("CREATE TABLE ir_actions (id int PRIMARY KEY, create_date timestamp);")
        ex = pv.Explain(s, s, None, None, {}, None, ({"ir.actions.act_window": "ir_act_window"}, {}))
        self.assertEqual(ex.tab("src", "ir.actions.act_window"), "ir_actions")
        self.assertEqual(ex.tab("dst", "x.custom"), "x.custom".replace(".", "_"))

    # ---- mail.message
    MSG = ("CREATE TABLE mail_message (id int PRIMARY KEY, model text, res_id int, author_id int, create_date timestamp);"
           "INSERT INTO ir_model (model, transient) VALUES ('res.partner', false);")

    def audit(self, src, dst, log=""):
        s, d = self.db(self.MSG + src), self.db(self.MSG + dst)
        run = pv.Run()
        pv.check_audit(run, s, d, self.explain(s, d, log), {})
        return self.line(run.results, "mail.message per model")

    def test_message_written_by_u_on_module_record_by_odoobot_is_info(self):
        own = ("INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('x.thing', 1, 'mod', 'one'),"
               " ('res.partner', 2, 'base', 'partner_root');")
        base = f"INSERT INTO mail_message VALUES (1, 'x.thing', 1, 2, {OLD});" + own
        self.assertEqual(self.audit(base, base + f"INSERT INTO mail_message VALUES (7, 'x.thing', 1, 2, {NEW});")["status"],
                         "PASS")
        self.assertEqual(self.audit(base, base + f"INSERT INTO mail_message VALUES (7, 'x.thing', 5, 2, {NEW});")
                         ["status"], "PASS")  # OdooBot wrote it during -u, on a user record
        self.assertEqual(self.audit(base, base + f"INSERT INTO mail_message VALUES (7, 'x.thing', 5, 3, {NEW});")
                         ["data"]["unexplained"], ["mail.message:7"])  # neither record nor author is module data
        self.assertEqual(self.audit(base, base + f"INSERT INTO mail_message VALUES (7, 'x.thing', 1, 2, {OLD});")
                         ["data"]["unexplained"], ["mail.message:7"])  # not written during -u
        self.assertEqual(self.audit(base, own)["data"]["unexplained"], ["mail.message:1"])  # a message lost

    # ---- files
    ATT = ("CREATE TABLE ir_attachment (id int PRIMARY KEY, store_fname text, checksum text, res_model text, name text,"
           " res_id int, res_field text, db_datas bytea, url text, create_date timestamp, write_date timestamp);")

    def files(self, src, dst, log="", fs=None):
        s, d = self.db(self.ATT + src), self.db(self.ATT + dst)
        run = pv.Run()
        pv.check_files(run, s, d, fs or self.tmp, fs or self.tmp, self.explain(s, d, log))
        return run.results

    def test_attachment_of_a_removed_parent_is_info_of_a_live_parent_fails(self):
        src = (f"INSERT INTO x_thing VALUES (1, {OLD}), (2, {OLD});" + self.OWNED +
               f"INSERT INTO ir_attachment VALUES (10, NULL, NULL, 'x.thing', 'img', 1, 'image', 'a', NULL, {OLD}, {OLD}),"
               f" (11, NULL, NULL, 'x.thing', 'doc', 2, NULL, 'b', NULL, {OLD}, {OLD});")
        ok = self.files(src, f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED +
                        f"INSERT INTO ir_attachment VALUES (11, NULL, NULL, 'x.thing', 'doc', 2, NULL, 'b', NULL, {OLD}, {OLD});",
                        unlink("x.thing", [1]))
        self.assertEqual(self.line(ok, "attachment rows")["status"], "PASS", ok)
        bad = self.files(src, f"INSERT INTO x_thing VALUES (2, {OLD});" + self.OWNED, unlink("x.thing", [1]))
        self.assertEqual(self.line(bad, "attachment rows")["data"]["unexplained"], ["ir.attachment:11"], bad)

    def test_the_file_of_an_attachment_the_upgrade_created_is_checked(self):
        src = f"INSERT INTO x_thing VALUES (1, {OLD});" + self.OWNED
        dst = src + (f"INSERT INTO ir_attachment VALUES (11, 'ab/0000000000000000000000000000000000000001', 'c', 'x.thing', 'new', 1, NULL,"
                     f" NULL, NULL, {NEW}, {NEW});")
        res = self.files(src, dst)
        self.assertEqual(self.line(res, "attachment rows")["status"], "PASS", res)  # the new row is explained
        r = self.line(res, "every migrated attachment")
        self.assertEqual(r["status"], "FAIL", res)
        self.assertIn("id=11 ab/0000000000000000000000000000000000000001: file missing", r["detail"])

    HEX = "ab/0123456789abcdef0123456789abcdef01234567"

    def stored(self, content=b"x"):
        """a filestore with the file HEX; -> (dir, sha1)"""
        fs = tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(os.path.join(fs, "ab"))
        with open(os.path.join(fs, self.HEX), "wb") as f:
            f.write(content)
        return fs, pv.sha1(os.path.join(fs, self.HEX))

    def new_attachment(self, fname, checksum, url="NULL", ident=11):
        base = f"INSERT INTO x_thing VALUES (1, {OLD});" + self.OWNED
        q = lambda v: "NULL" if v is None else f"'{v}'"
        return base, base + (f"INSERT INTO ir_attachment VALUES ({ident}, {q(fname)}, {q(checksum)}, 'x.thing', 'new', 1, NULL,"
                             f" NULL, {url}, {NEW}, {NEW});")

    def test_a_store_fname_that_leaves_the_filestore_is_no_file(self):
        # join() drops the filestore for an absolute name and isfile() follows `..` and symlinks
        fs, digest = self.stored()
        outside = os.path.join(self.tmp, "outside-file")
        with open(outside, "wb") as f:
            f.write(b"x")
        os.makedirs(os.path.join(fs, "cd"))
        os.symlink(outside, os.path.join(fs, "cd", "0123456789abcdef0123456789abcdef01234567"))
        os.symlink(os.path.join(fs, "ab"), os.path.join(fs, "ef"))
        for fname, why in ((self.HEX, None), ("../outside-file", "not an Odoo store_fname"), (outside, "not an Odoo store_fname"),
                           ("cd/0123456789abcdef0123456789abcdef01234567", "a symlink"),
                           ("ef/0123456789abcdef0123456789abcdef01234567", "a symlink"), ("ab/xyz", "not an Odoo store_fname")):
            src, dst = self.new_attachment(fname, digest)
            r = self.line(self.files(src, dst, fs=fs), "every migrated attachment")
            if why:
                self.assertEqual(r["status"], "FAIL", (fname, r))
                self.assertIn(why, r["detail"], (fname, r))
            else:
                self.assertEqual(r["status"], "PASS", (fname, r))

    def test_a_null_checksum_hashes_nothing_unless_the_source_row_was_the_same(self):
        # a NULL checksum skipped the sha1; a new row without one is unchecked, a legacy row the source held so is not
        fs, _ = self.stored()
        src, dst = self.new_attachment(self.HEX, None)
        r = self.line(self.files(src, dst, fs=fs), "every migrated attachment")
        self.assertEqual(r["status"], "FAIL", r)
        self.assertIn("no checksum", r["detail"])
        # a legacy row is checked against the sha1 its name carries (Odoo names an object by it)
        fs = tempfile.mkdtemp(dir=self.tmp)
        good = pv.hashlib.sha1(b"legacy").hexdigest()
        os.makedirs(os.path.join(fs, good[:2]))
        with open(os.path.join(fs, good[:2], good), "wb") as f:
            f.write(b"legacy")
        legacy = src + f"INSERT INTO ir_attachment VALUES (12, '{good[:2]}/{good}', NULL, 'x.thing', 'old', 1, NULL, NULL, NULL, {OLD}, {OLD});"
        res = self.files(legacy, legacy, fs=fs)
        self.assertEqual(self.line(res, "every migrated attachment")["status"], "PASS", res)
        with open(os.path.join(fs, good[:2], good), "wb") as f:  # same row, other bytes in the file
            f.write(b"replaced")
        res = self.files(legacy, legacy, fs=fs)
        r = self.line(res, "every migrated attachment")
        self.assertEqual(r["status"], "FAIL", res)
        self.assertIn("not the sha1 its name says", r["detail"])

    def test_an_asset_bundle_row_is_not_diffed_but_its_file_is_resolved(self):
        # url /web/assets/% left the file loop with the row diff, so a bundle row with no file passed
        fs, digest = self.stored()
        src, dst = self.new_attachment("ab/ffffffffffffffffffffffffffffffffffffffff", digest, url="'/web/assets/x/web.min.js'")
        res = self.files(src, dst, fs=fs)
        self.assertEqual(self.line(res, "attachment rows")["status"], "PASS", res)
        r = self.line(res, "every migrated attachment")
        self.assertEqual(r["status"], "FAIL", res)
        self.assertIn("file missing", r["detail"])

    # ---- api keys
    KEYS = ("ALTER TABLE ir_module_module ADD COLUMN latest_version text;"
            "UPDATE ir_module_module SET latest_version = '19.0.1.3' WHERE name = 'base';"
            "CREATE TABLE res_users_apikeys (id int PRIMARY KEY, name text, user_id int, scope text,"
            " expiration_date timestamp, index text, key text);"
            "INSERT INTO res_users_apikeys VALUES (12, 'rehearse-probe', 2, NULL, NULL, 'i12', 'h12'),"
            " (13, 'rehearse-probe', 2, NULL, NULL, 'i13', 'h13');")

    def test_a_key_only_the_target_has_fails(self):
        # only the source's ids were walked, so a key added on the target passed
        s, d = self.db(self.KEYS), self.db(self.KEYS + "INSERT INTO res_users_apikeys VALUES (999, 'backdoor', 2, 'rpc', NULL, 'i9', 'h9');")
        run = pv.Run()
        pv.check_apikey_rows(run, s, d)
        r = self.line(run.results, "existing key rows")
        self.assertEqual(r["status"], "FAIL", run.results)
        self.assertIn("999", r["detail"])

    def test_a_real_key_named_like_the_probe_key_is_compared(self):
        s, d = self.db(self.KEYS), self.db(self.KEYS.replace("'h12'", "'changed'"))
        run = pv.Run()
        pv.check_apikey_rows(run, s, d)
        r = self.line(run.results, "existing key rows")
        self.assertEqual(r["status"], "FAIL", run.results)
        self.assertIn("ids [12]", r["detail"])

    def test_reloaded_binary_of_module_data_is_info_only_without_noupdate(self):
        def run(noupdate, when):
            own = f"INSERT INTO ir_model_data (model, res_id, module, name, noupdate) VALUES ('x.thing', 1, 'mod', 'one', {noupdate});"
            src = (f"INSERT INTO x_thing VALUES (1, {OLD});" + own +
                   f"INSERT INTO ir_attachment VALUES (10, NULL, NULL, 'x.thing', 'flag', 1, 'flag', 'a', NULL, {OLD}, {OLD});")
            dst = (f"INSERT INTO x_thing VALUES (1, {OLD});" + own +
                   f"INSERT INTO ir_attachment VALUES (10, NULL, NULL, 'x.thing', 'flag', 1, 'flag', 'new', NULL, {OLD}, {when});")
            return self.line(self.files(src, dst), "attachment rows")["status"]
        self.assertEqual(run("false", NEW), "PASS")
        self.assertEqual(run("true", NEW), "FAIL")
        self.assertEqual(run("false", OLD), "FAIL")

    # ---- uom
    UOM = ("CREATE TABLE uom_uom (id int, name jsonb, relative_factor numeric, relative_uom_id int, active bool);"
           "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('uom.uom', 17, 'uom', 'product_uom_ton');")
    EXPECTED = {("uom.uom", "uom", "product_uom_ton"): ["uom.uom", "uom.product_uom_ton", "name", "en_US", "Ton", "t", "OU"]}

    def uom(self, dst_name, rid=17):
        s = self.db(self.UOM + f"""INSERT INTO uom_uom VALUES ({rid}, '{{"en_US": "Ton", "fr_FR": "Tonne"}}', 1000, 3, true);""")
        d = self.db(self.UOM + f"""INSERT INTO uom_uom VALUES ({rid}, '{dst_name}', 1000, 3, true);""")
        run = pv.Run()
        pv.check_uom(run, s, d, self.EXPECTED)
        return run.results

    def test_listed_uom_rename_is_info_anything_else_fails(self):
        ok = self.uom('{"en_US": "t", "fr_FR": "Tonne"}')
        self.assertEqual(self.line(ok, "units of measure")["status"], "PASS", ok)
        self.assertEqual(len(self.info(ok)), 1, ok)
        for name, rid in (('{"en_US": "T", "fr_FR": "Tonne"}', 17), ('{"en_US": "t", "fr_FR": "t"}', 17),
                          ('{"en_US": "t", "fr_FR": "Tonne"}', 18)):
            self.assertEqual(self.line(self.uom(name, rid), "units of measure")["status"], "FAIL", (name, rid))


class TestCompanyDependentRemoved(unittest.TestCase):
    """DB-free: the probe snapshots carry the reads"""

    @staticmethod
    def probe(fields, values, missing=()):
        return {"companies": [1], "company_fields": [f.rsplit(".", 1) for f in fields],
                "company": {"1": values}, "missing_fields": [list(m) for m in missing]}

    def run_check(self, dst_values, missing, removed):
        fields = ["product.template.sale_delay", "product.product.qty_available", "res.partner.credit_limit",
                  "product.template.service_to_purchase"]
        src = {"product.template.sale_delay": {"1": 0}, "product.product.qty_available": {"1": "0.0"},
               "res.partner.credit_limit": {"3": "5.0"}, "product.template.service_to_purchase": {"1": False}}
        run = pv.Run()
        pv.check_company_dependent(run, self.probe(fields, src), self.probe(fields, dst_values, missing), removed)
        return {r["check"]: r for r in run.results}

    BASE = {"product.template.sale_delay": {"1": 0}, "product.product.qty_available": {"1": "0.0"},
            "res.partner.credit_limit": {"3": "5.0"}}
    DEL = {("product.template", "service_to_purchase"): "sale_purchase/20.0.1.0/upgrade_analysis.txt:3"}
    MISSING = [("product.template", "service_to_purchase")]

    def other(self, res):
        return next(r for k, r in res.items() if k.startswith("other company_dependent"))

    def test_removed_field_is_skip_with_the_del_line(self):
        res = self.run_check(self.BASE, self.MISSING, self.DEL)
        skip = res["product.template.service_to_purchase removed by the upgrade"]
        self.assertEqual(skip["status"], "SKIP")
        self.assertIn("sale_purchase/20.0.1.0/upgrade_analysis.txt:3", skip["detail"])
        self.assertEqual(self.other(res)["status"], "PASS", res)

    def test_missing_field_without_a_del_line_fails(self):
        self.assertEqual(self.other(self.run_check(self.BASE, self.MISSING, {}))["status"], "FAIL")

    def test_changed_kept_field_fails_and_is_listed(self):
        r = self.other(self.run_check({**self.BASE, "res.partner.credit_limit": {"3": "102.0"}}, self.MISSING, self.DEL))
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["res.partner.credit_limit company 1"]))


class TestRemovedFields(unittest.TestCase):
    def test_del_lines_minus_fields_added_back(self):
        root = tempfile.mkdtemp()
        for mod, text in (("sale_purchase", "---Fields in module 'sale_purchase'---\n"
                                            "sale_purchase / product.template / service_to_purchase (boolean) : DEL\n"
                                            "sale_purchase / product.template / moved_field (boolean) : DEL\n"
                                            "sale_purchase / res.partner / peppol_eas (selection) : selection_keys is now x\n"),
                          ("purchase", "purchase / product.template / moved_field (boolean) : NEW\n")):
            os.makedirs(os.path.join(root, mod, "20.0.1.0"))
            with open(os.path.join(root, mod, "20.0.1.0", "upgrade_analysis.txt"), "w") as f:
                f.write(text)
        want = {("product.template", "service_to_purchase"): "sale_purchase/20.0.1.0/upgrade_analysis.txt:2"}
        self.assertEqual(pv.removed_fields(root), want)
        # an OpenUpgrade scripts path and an analysis dir's upgrade_analysis/ are read alike; a NEW in one root
        # adds back a DEL of another, and a root that is None is ignored
        self.assertEqual(pv.removed_fields(None, root), want)


if __name__ == "__main__":
    unittest.main()
