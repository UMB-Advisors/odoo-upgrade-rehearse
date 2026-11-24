"""sql/neutralize-copy.sql and sql/neutralize-check.sql on a minimal schema.

- res_users.password is scrubbed, and the check FAILs a copy that still holds one;
- every key that matches the credential regex is replaced, url parameters move to .invalid, crons and
  mail servers go off, and database.uuid changes;
- the check RAISEs on the raw copy (it can fail) and passes after neutralization.
Needs REHEARSE_TEST_PG (a throwaway PostgreSQL whose user may CREATE DATABASE); skipped otherwise."""
import os
import unittest
import uuid

DSN = os.environ.get("REHEARSE_TEST_PG")
SQL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql")
SCHEMA = """
CREATE TABLE ir_cron (id serial PRIMARY KEY, cron_name text, active bool DEFAULT true);
CREATE TABLE ir_mail_server (id serial PRIMARY KEY, active bool DEFAULT true, smtp_pass text, smtp_user text);
CREATE TABLE mail_mail (id serial PRIMARY KEY, state text);
CREATE TABLE ir_config_parameter (id serial PRIMARY KEY, key text UNIQUE, value text, create_date timestamp, write_date timestamp);
CREATE TABLE res_users (id serial PRIMARY KEY, login text, password text);
INSERT INTO res_users (login, password) VALUES ('a', 'not-a-real-hash'), ('b', NULL);
INSERT INTO ir_config_parameter (key, value) VALUES
  ('web.base.url', 'https://prod.example'), ('acme_sync.access_token', 'secret-value'),
  ('acme_sync.api_key', 'k'), ('acme_sync.endpoint_url', 'https://api.example'), ('database.uuid', 'u');
INSERT INTO ir_cron (cron_name) VALUES ('nightly sync');
INSERT INTO ir_mail_server (smtp_pass, smtp_user) VALUES ('pw', 'user');
"""


def sql(name):
    with open(os.path.join(SQL, name)) as f:
        return "\n".join(ln for ln in f.read().splitlines() if not ln.startswith("\\"))


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestNeutralizeSql(unittest.TestCase):
    def setUp(self):
        import psycopg2
        self.pg = psycopg2
        self.admin = psycopg2.connect(DSN)
        self.admin.autocommit = True
        self.name = "t_" + uuid.uuid4().hex[:12]
        self.admin.cursor().execute(f'CREATE DATABASE "{self.name}"')
        self.addCleanup(self.drop)
        self.conn = psycopg2.connect(DSN + f" dbname={self.name}")
        self.conn.autocommit = True
        self.cr = self.conn.cursor()
        self.cr.execute(SCHEMA)

    def drop(self):
        self.conn.close()
        self.admin.cursor().execute(f'DROP DATABASE IF EXISTS "{self.name}"')
        self.admin.close()

    def param(self, key):
        self.cr.execute("SELECT value FROM ir_config_parameter WHERE key = %s", [key])
        return self.cr.fetchone()[0]

    def test_check_fails_a_copy_that_still_has_a_password(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        self.cr.execute("UPDATE res_users SET password = 'x' WHERE login = 'a'")
        with self.assertRaisesRegex(self.pg.Error, r"res_users\.password set: 1"):
            self.cr.execute(sql("neutralize-check.sql"))

    def test_neutralize_scrubs_passwords_and_check_passes(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        self.cr.execute("SELECT count(*) FROM res_users WHERE password IS NOT NULL")
        self.assertEqual(self.cr.fetchone()[0], 0)
        self.cr.execute(sql("neutralize-check.sql"))

    def test_credentials_urls_crons_and_identity_are_replaced(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        self.assertEqual(self.param("acme_sync.access_token"), "rehearse-neutralized")
        self.assertEqual(self.param("acme_sync.api_key"), "rehearse-neutralized")
        self.assertEqual(self.param("acme_sync.endpoint_url"), "http://rehearse-neutralized.invalid")
        self.assertEqual(self.param("web.base.url"), "http://rehearse.invalid")
        self.assertNotEqual(self.param("database.uuid"), "u")
        self.cr.execute("SELECT count(*) FROM ir_cron WHERE active")
        self.assertEqual(self.cr.fetchone()[0], 0)
        self.cr.execute("SELECT count(*) FROM ir_mail_server WHERE active OR smtp_pass IS NOT NULL")
        self.assertEqual(self.cr.fetchone()[0], 0)
        self.cr.execute(sql("neutralize-check.sql"))

    def test_the_check_raises_on_the_raw_copy(self):
        with self.assertRaisesRegex(self.pg.Error, "NEUTRALIZE CHECK FAIL: active crons: 1; active mail servers: 1"):
            self.cr.execute(sql("neutralize-check.sql"))

    def test_a_credential_key_added_after_neutralization_fails_the_check(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        self.cr.execute("INSERT INTO ir_config_parameter (key, value) VALUES ('acme_sync.client_secret', '5')")
        with self.assertRaisesRegex(self.pg.Error, "credential parameters not replaced: 1"):
            self.cr.execute(sql("neutralize-check.sql"))

if __name__ == "__main__":
    unittest.main()
