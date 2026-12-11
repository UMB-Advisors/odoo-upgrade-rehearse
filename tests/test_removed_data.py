# SPDX-License-Identifier: AGPL-3.0-or-later
"""parity_verify reads OpenUpgrade removed_data.md files.

A gone source row is explained by a removed_data.md only when BOTH hold: it matches a documented
`removed` predicate, AND upgrade.log shows a logged DELETE/merge/unlink on its table during a
migration stage of that doc's module (by id: the id is listed; by predicate: no more rows than the
log's row count). Either alone FAILs.

Needs REHEARSE_TEST_PG for the DB tests (see test_parity_manifest.py); the parser tests run anyway."""
import os
import sys
import tempfile
import unittest
import uuid

DSN = os.environ.get("REHEARSE_TEST_PG")
HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures", "removed_data")
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import parity_verify as pv  # noqa: E402

META = ("CREATE TABLE ir_module_module (id serial, name text, state text);"
        "INSERT INTO ir_module_module (name, state) VALUES ('mod', 'installed'), ('base', 'installed');"
        "CREATE TABLE ir_model_data (id serial, model text, res_id int, module text, name text, noupdate bool);"
        "CREATE TABLE ir_model (id serial, model text, transient bool);"
        "INSERT INTO ir_model (model, transient) VALUES ('resource.calendar.attendance', false),"
        " ('discuss.channel', false), ('discuss.channel.member', false), ('product.template', false);"
        "CREATE TABLE resource_calendar_attendance (id int PRIMARY KEY, day_period text, create_date timestamp);"
        "CREATE TABLE discuss_channel (id int PRIMARY KEY, channel_type text, create_date timestamp);"
        "CREATE TABLE discuss_channel_member (id int PRIMARY KEY, channel_id int, create_date timestamp);")
OLD, NEW = "'2026-01-01 00:00:00'", "'2026-11-14 20:00:05'"
T = "2026-11-14 20:00:10,000 1 "
HEAD = "2026-11-14 20:00:00,000 1 INFO mig odoo.modules.loading: loading 1 modules...\n"


def stage(module, script="pre-migration"):
    return f"{T}INFO mig odoo.modules.migration: module {module}: Running upgrade [>20.0.1.1] {script}\n"


def sqldel(rows, sql):
    return f"{T}DEBUG mig OpenUpgrade: {rows} rows affected after 0:00:00.0002 running {sql}\n"


LUNCH = sqldel(2, "DELETE FROM resource_calendar_attendance WHERE day_period = 'lunch'")
ATT = (f"INSERT INTO resource_calendar_attendance VALUES (1, 'morning', {OLD}), (2, 'lunch', {OLD}),"
       f" (3, 'afternoon', {OLD}), (5, 'lunch', {OLD});")
ATT_KEPT = f"INSERT INTO resource_calendar_attendance VALUES (1, 'morning', {OLD}), (3, 'afternoon', {OLD});"
CHAT = (f"INSERT INTO discuss_channel VALUES (4, 'chat', {OLD}), (6, 'chat', {OLD}), (7, 'channel', {OLD});"
        f"INSERT INTO discuss_channel_member VALUES (8, 4, {OLD}), (9, 4, {OLD}), (10, 6, {OLD}), (11, 7, {OLD});")
CHAT_KEPT = (f"INSERT INTO discuss_channel VALUES (6, 'chat', {OLD}), (7, 'channel', {OLD});"
             f"INSERT INTO discuss_channel_member VALUES (10, 6, {OLD}), (11, 7, {OLD});")
MERGE = (stage("mail", "pre-migration-chat-member-indices")
         + sqldel(2, "DELETE FROM discuss_channel_member WHERE channel_id IN (4)")
         + sqldel(1, 'DELETE FROM "discuss_channel" WHERE id IN (4)'))


def write_doc(root, module, text):
    os.makedirs(os.path.join(root, module, "20.0.1.0"), exist_ok=True)
    with open(os.path.join(root, module, "20.0.1.0", "removed_data.md"), "w") as f:
        f.write(text)


class TestReader(unittest.TestCase):
    """DB-free: the parser and the IN <SET> substitution"""

    def test_fixtures_parse_without_errors(self):
        docs = {d["module"]: d for d in pv.read_removed_data(FIXTURES)}
        self.assertEqual(sorted(docs), ["mail", "payment", "resource"])
        for d in docs.values():
            self.assertEqual(d["errors"], [], d)
        self.assertEqual(docs["mail"]["sets"], {"D": {"absent_on_target": "discuss_channel"}})
        self.assertEqual(docs["mail"]["removed"][1]["where"], "channel_id IN <D>")
        self.assertEqual(docs["mail"]["path"], os.path.join("mail", "20.0.1.19", "removed_data.md"))
        self.assertEqual(len(docs["payment"]["additions"]), 7)

    def test_payment_doc_absent_on_source_sets_parse(self):  # the canonical payment schema
        pay = {d["module"]: d for d in pv.read_removed_data(FIXTURES)}["payment"]
        self.assertEqual(pay["sets"], {"P": {"absent_on_target": "payment_method"},
                                       "N": {"absent_on_source": "payment_method"},
                                       "NP": {"absent_on_source": "payment_provider"}})
        self.assertEqual([(e["table"], e["where"]) for e in pay["removed"]][:1], [("payment_method", "id IN P")])
        self.assertEqual(len(pay["removed"]), 6)

    def test_absent_on_source_set_in_removed_is_an_error_for_that_entry_only(self):
        root = tempfile.mkdtemp()
        write_doc(root, "mod", "```yaml\nsets:\n  P: {absent_on_target: t}\n  N: {absent_on_source: t}\n"
                               "removed:\n  - table: t\n    where: id IN P\n    reason: r\n"
                               "  - table: t\n    where: id IN <N> OR id IN P\n    reason: r2\n"
                               "additions:\n  - table: t\n    where: id IN N\n    reason: a\n```\n")
        doc = pv.read_removed_data(root)[0]
        self.assertEqual(sorted(doc["sets"]), ["N", "P"])
        self.assertEqual(doc["removed"], [{"table": "t", "where": "id IN P", "reason": "r"}])  # P rules still apply
        self.assertEqual(doc["errors"], ["removed entry t ('id IN <N> OR id IN P'): set(s) ['N'] are absent_on_source "
                                         "(target ids), usable in additions: only"])
        self.assertEqual(len(doc["additions"]), 1)

    def test_sets_source_sql_and_absent_on_target_bad_sets_and_entries_are_errors(self):
        root = tempfile.mkdtemp()
        write_doc(root, "mod", "x\n```yaml\nsets:\n  A:\n    source_sql: SELECT id FROM t\n  B:\n    absent_on_target: t\n"
                               "  C:\n    absent_on_target: t; DROP TABLE t\n  E:\n    other: 1\n"
                               "removed:\n  - table: t\n    where: id IN A OR id IN B\n    reason: r\n"
                               "  - table: t\n    where: x\n```\n")
        write_doc(root, "nofence", "no yaml here\n")
        write_doc(root, "broken", "```yaml\nremoved: [\n```\n")
        docs = {d["module"]: d for d in pv.read_removed_data(root)}
        self.assertEqual(docs["mod"]["sets"], {"A": {"source_sql": "SELECT id FROM t"}, "B": {"absent_on_target": "t"}})
        self.assertEqual(docs["mod"]["removed"], [{"table": "t", "where": "id IN A OR id IN B", "reason": "r"}])
        self.assertEqual(len(docs["mod"]["errors"]), 3, docs["mod"]["errors"])  # sets C, E and the entry without reason
        self.assertEqual(docs["nofence"]["errors"], ["no fenced yaml mapping with a sets: mapping and a removed: list"])
        self.assertTrue(docs["broken"]["errors"][0].startswith("yaml:"))

    def test_where_in_set_substitution(self):
        sql, bad = pv.removed_where("res_field IN ('image', 'x') AND res_id IN P AND id NOT IN <Q>", {"P": {3, 1}, "Q": set()})
        self.assertEqual(bad, [])
        self.assertEqual(sql, "res_field IN ('image', 'x') AND res_id = ANY(ARRAY[1, 3]::int[]) "
                              "AND id <> ALL(ARRAY[]::int[])")
        self.assertEqual(pv.removed_where("id IN Z", {"P": {1}})[1], ["Z"])


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestRemovedDataExplains(unittest.TestCase):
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

    def explain(self, s, d, log, docs=FIXTURES):
        path = os.path.join(self.tmp, uuid.uuid4().hex + ".log")
        with open(path, "w") as f:
            f.write(HEAD + log)
        return pv.Explain(s, d, path, None, {}, pv.read_removed_data(docs) if docs else [])

    def counts(self, src, dst, log, docs=FIXTURES):
        s, d = self.db(src), self.db(dst)
        run, ex = pv.Run(), self.explain(s, d, log, docs)
        pv.check_counts(run, s, d, ex, {})
        line = [r for r in run.results if r["check"].startswith("rows per model") and r["status"] != "INFO"]
        assert len(line) == 1, run.results
        return line[0], [r for r in run.results if r["status"] == "INFO"], ex

    # ---- resource lunch DELETE (a predicate)
    def test_documented_and_logged_predicate_delete_is_info_citing_file_and_reason(self):
        r, info, ex = self.counts(ATT, ATT_KEPT, stage("resource") + LUNCH)
        self.assertEqual(r["status"], "PASS", r)
        self.assertIn("lunch breaks are not attendances in 20.0", info[0]["detail"])
        self.assertIn(os.path.join("resource", "20.0.1.1", "removed_data.md"), info[0]["detail"])
        self.assertEqual(sorted(ex.doc_used), ["resource.calendar.attendance:2", "resource.calendar.attendance:5"])

    def test_documented_but_not_logged_in_that_modules_stage_fails(self):  # tamper (a)
        for log in ("",                                                         # no delete logged
                    stage("mail") + LUNCH,                                      # logged by another module
                    stage("resource") + f"{T}INFO mig odoo.modules.loading: Loading module resource (1/1)\n" + LUNCH):  # after it
            r, _, _ = self.counts(ATT, ATT_KEPT, log)
            self.assertEqual((r["status"], sorted(r["data"]["unexplained"])),
                             ("FAIL", ["resource.calendar.attendance:2", "resource.calendar.attendance:5"]), log)

    def test_logged_but_not_documented_fails(self):
        r, _, _ = self.counts(ATT, ATT_KEPT, stage("resource") + LUNCH, docs=None)
        self.assertEqual(r["status"], "FAIL", r)
        r, _, _ = self.counts(ATT, ATT_KEPT, stage("resource") + LUNCH, docs=tempfile.mkdtemp())
        self.assertEqual(r["status"], "FAIL", r)

    def test_row_outside_the_predicate_fails_documented_rows_stay_info(self):  # tamper (b)
        r, _, _ = self.counts(ATT, f"INSERT INTO resource_calendar_attendance VALUES (1, 'morning', {OLD});",
                              stage("resource") + LUNCH)
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["resource.calendar.attendance:3"]), r)

    def test_more_predicate_rows_gone_than_the_log_deleted_fail_all(self):
        r, _, _ = self.counts(ATT, ATT_KEPT, stage("resource") + LUNCH.replace(": 2 rows", ": 1 rows"))
        self.assertEqual((r["status"], len(r["data"]["unexplained"])), ("FAIL", 2), r)

    # ---- mail duplicate-chat merge (by id and by predicate, absent_on_target set)
    def test_merged_chat_and_its_members_are_info(self):
        r, info, _ = self.counts(CHAT, CHAT_KEPT, MERGE)
        self.assertEqual(r["status"], "PASS", r)
        self.assertIn("duplicate chat merged", info[0]["detail"])
        self.assertIn("member rows of a merged duplicate chat", info[0]["detail"])

    def test_by_id_log_explains_only_its_ids(self):
        # chat 6 also gone (absent on the target, so in set D and the predicate), but the log deleted id 4 only
        r, _, _ = self.counts(CHAT, f"INSERT INTO discuss_channel VALUES (7, 'channel', {OLD});"
                                    f"INSERT INTO discuss_channel_member VALUES (10, 6, {OLD}), (11, 7, {OLD});", MERGE)
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["discuss.channel:6"]), r)

    def test_multi_line_by_id_log_explains_only_its_ids(self):
        # a logged DELETE by id over two lines deleted chat 9 (not on the source): chat 6 stays unexplained,
        # whether the statement starts on the next line or is split inside it
        tgt = (f"INSERT INTO discuss_channel VALUES (4, 'chat', {OLD}), (7, 'channel', {OLD});"
               f"INSERT INTO discuss_channel_member VALUES (8, 4, {OLD}), (9, 4, {OLD}), (11, 7, {OLD});")
        head = f"{T}DEBUG mig OpenUpgrade: 1 rows affected after 0:00:00.001 running"
        for log in (head + "\n DELETE FROM discuss_channel WHERE id IN (9)\n",
                    head + " DELETE FROM discuss_channel\n WHERE id IN (9)\n"):
            r, _, _ = self.counts(CHAT, tgt, stage("mail") + log)
            self.assertIn("discuss.channel:6", r["data"]["unexplained"], log)
        r, _, _ = self.counts(CHAT, tgt, stage("mail") + head + " DELETE FROM discuss_channel\n WHERE id IN (6)\n")
        self.assertNotIn("discuss.channel:6", r["data"]["unexplained"], r)
        # a RETURNING clause deletes nothing more: still a delete of chat 9 only
        for ret in ("id", "*", "discuss_channel.id", "(id)", "id::integer", "id AS gone"):
            r, _, _ = self.counts(CHAT, tgt, stage("mail") + head + f" DELETE FROM discuss_channel WHERE id IN (9) RETURNING {ret}\n")
            self.assertIn("discuss.channel:6", r["data"]["unexplained"], ret)

    def test_matrix_ids_line_uses_the_same_explanation(self):
        s, d = self.db(CHAT + ATT), self.db(CHAT_KEPT + ATT_KEPT)
        ex = self.explain(s, d, MERGE + stage("resource") + LUNCH)
        for model, ids in (("discuss.channel", {4}), ("discuss.channel.member", {8, 9}),
                           ("resource.calendar.attendance", {2, 5})):
            bad, info, keys = pv.id_diff(ex, model, model, ids, set())
            self.assertEqual((bad, keys), (None, []), model)
            self.assertIn("removed_data.md", info)
        bad, _, keys = pv.id_diff(self.explain(s, d, ""), "discuss.channel", "discuss.channel", {4}, set())
        self.assertEqual(keys, ["discuss.channel:4"])

    # ---- counts compares ids even when a model's row count is unchanged
    def test_equal_count_with_an_unexplained_gone_id_fails(self):
        # afternoon 3 is gone (outside the lunch predicate, no log) and replaced by -u data row 9: 4 -> 4
        r, _, _ = self.counts(ATT, f"INSERT INTO resource_calendar_attendance VALUES (1, 'morning', {OLD}), (2, 'lunch', {OLD}),"
                                   f" (5, 'lunch', {OLD}), (9, 'morning', {NEW});"
                                   "INSERT INTO ir_model_data (model, res_id, module, name) VALUES ('resource.calendar.attendance', 9, 'mod', 'a9');",
                              "")
        self.assertEqual((r["status"], r["data"]["unexplained"]), ("FAIL", ["resource.calendar.attendance:3"]), r)

    def test_equal_count_with_documented_gone_ids_is_info(self):
        r, info, _ = self.counts(ATT, ATT_KEPT + f"INSERT INTO resource_calendar_attendance VALUES (9, 'morning', {NEW}),"
                                                 f" (10, 'afternoon', {NEW});"
                                                 "INSERT INTO ir_model_data (model, res_id, module, name) VALUES"
                                                 " ('resource.calendar.attendance', 9, 'mod', 'a9'),"
                                                 " ('resource.calendar.attendance', 10, 'mod', 'a10');",
                                 stage("resource") + LUNCH)
        self.assertEqual(r["status"], "PASS", r)
        self.assertIn("resource.calendar.attendance: 4 -> 4", info[0]["detail"])
        self.assertIn("lunch breaks are not attendances in 20.0", info[0]["detail"])

    # ---- absent_on_source sets are target ids, computed per pair, never an explanation
    def test_payment_sets_are_computed_per_side(self):
        pay = ("CREATE TABLE payment_method (id int PRIMARY KEY, create_date timestamp);"
               "CREATE TABLE payment_provider (id int PRIMARY KEY, create_date timestamp);")
        s = self.db(pay + f"INSERT INTO payment_method VALUES (1, {OLD}), (2, {OLD}), (3, {OLD});"
                          f"INSERT INTO payment_provider VALUES (1, {OLD});")
        d = self.db(pay + f"INSERT INTO payment_method VALUES (2, {OLD}), (3, {OLD}), (4, {NEW}), (5, {NEW});"
                          f"INSERT INTO payment_provider VALUES (1, {OLD}), (7, {NEW});")
        ex = self.explain(s, d, "")
        self.assertEqual(ex.doc_errors, [])
        self.assertEqual(ex.doc_sets[os.path.join("payment", "20.0.2.0", "removed_data.md")],
                         {"P": {1}, "N": {4, 5}, "NP": {7}})


if __name__ == "__main__":
    unittest.main()
