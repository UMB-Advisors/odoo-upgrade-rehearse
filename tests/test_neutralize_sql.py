# SPDX-License-Identifier: AGPL-3.0-or-later
"""sql/neutralize-copy.sql and sql/neutralize-check.sql on a minimal schema.

- res_users.password is scrubbed, and the check FAILs a copy that still holds one;
- every key that matches the credential regex is replaced, url parameters move to .invalid, crons and
  mail servers go off, and database.uuid changes;
- the check RAISEs on the raw copy (it can fail) and passes after neutralization;
- each optional table (payment_provider, fetchmail_server, iap_account, base_automation, queue_job) and each
  outbound token column is caught raw by the check and neutralized by the copy script.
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
    def test_a_webhook_url_parameter_gets_the_url_sentinel_and_passes(self):
        self.cr.execute("INSERT INTO ir_config_parameter (key, value) VALUES ('acme.webhook_url', 'https://api.example/hook')")
        self.cr.execute(sql("neutralize-copy.sql"))
        self.assertEqual(self.param("acme.webhook_url"), "http://rehearse-neutralized.invalid")
        self.cr.execute(sql("neutralize-check.sql"))

    def test_a_url_parameter_passes_only_with_a_invalid_host(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        put = "UPDATE ir_config_parameter SET value = %s WHERE key = 'acme_sync.endpoint_url'"
        # userinfo is refused: a credential in it would survive, and a backslash in it hides the real host
        for value in ("https://api.example/.invalid/", "https://x.invalid@api.example/", "https://h.invalid.example/",
                      "https://u:p@h.invalid:8443/x?y", "https://api.example\\@h.invalid/"):
            self.cr.execute(put, [value])
            with self.assertRaisesRegex(self.pg.Error, "url parameters not on .invalid: 1", msg=value):
                self.cr.execute(sql("neutralize-check.sql"))
        for value in ("http://h.invalid", "https://h.invalid:8443/x?y", "HTTP://H.INVALID/"):
            self.cr.execute(put, [value])
            self.cr.execute(sql("neutralize-check.sql"))


OPTIONAL = """
CREATE TABLE payment_provider (id serial PRIMARY KEY, state text, stripe_secret_key text, stripe_webhook_secret text,
                               allow_tokenization bool);
CREATE TABLE fetchmail_server (id serial PRIMARY KEY, active bool, password text);
CREATE TABLE iap_account (id serial PRIMARY KEY, account_token text);
CREATE TABLE base_automation (id serial PRIMARY KEY, active bool);
CREATE TABLE queue_job (id serial PRIMARY KEY, state text);
CREATE TABLE res_users_settings (id serial PRIMARY KEY, google_calendar_rtoken text, microsoft_calendar_sync_token text);
CREATE TABLE acme_link (id serial PRIMARY KEY, acme_refresh_token text);
ALTER TABLE ir_mail_server ADD COLUMN google_gmail_refresh_token text, ADD COLUMN microsoft_outlook_access_token text;
INSERT INTO payment_provider (state, stripe_secret_key, stripe_webhook_secret, allow_tokenization)
     VALUES ('enabled', 'sk', 'wh', true), ('disabled', 'sk2', NULL, true);
INSERT INTO fetchmail_server (active, password) VALUES (true, 'pw'), (false, 'pw2');
INSERT INTO iap_account (account_token) VALUES ('t');
INSERT INTO base_automation (active) VALUES (true);
INSERT INTO queue_job (state) VALUES ('pending'), ('done');
INSERT INTO res_users_settings (google_calendar_rtoken, microsoft_calendar_sync_token) VALUES ('g', 'm');
INSERT INTO acme_link (acme_refresh_token) VALUES ('r');
UPDATE ir_mail_server SET google_gmail_refresh_token = 'g', microsoft_outlook_access_token = 'o';
"""
OPTIONAL_FAILS = ("fetchmail servers active or with password: 2", "active automations: 1", "iap accounts: 1",
                  "live payment providers: 1", "payment providers holding keys: 2", "queued jobs: 1",
                  "ir_mail_server.google_gmail_refresh_token set: 1",
                  "ir_mail_server.microsoft_outlook_access_token set: 1",
                  "res_users_settings.google_calendar_rtoken set: 1",
                  "res_users_settings.microsoft_calendar_sync_token set: 1", "acme_link.acme_refresh_token set: 1")


@unittest.skipUnless(DSN, "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
class TestNeutralizeSqlOptional(TestNeutralizeSql):
    """The optional branches: each one RAISEs raw, and the copy script neutralizes it."""

    def setUp(self):
        super().setUp()
        self.cr.execute(OPTIONAL)

    def one(self, query):
        self.cr.execute(query)
        return self.cr.fetchone()

    def test_each_optional_branch_raises_on_the_raw_copy(self):
        with self.assertRaises(self.pg.Error) as e:
            self.cr.execute(sql("neutralize-check.sql"))
        for item in OPTIONAL_FAILS:
            self.assertIn(item, str(e.exception))

    def test_each_optional_branch_is_neutralized(self):
        self.cr.execute(sql("neutralize-copy.sql"))
        self.cr.execute(sql("neutralize-check.sql"))
        self.assertEqual(self.one("SELECT count(*) FILTER (WHERE state <> 'disabled'), count(stripe_secret_key), "
                                  "count(stripe_webhook_secret), bool_and(allow_tokenization) FROM payment_provider"),
                         (0, 0, 0, True))
        self.assertEqual(self.one("SELECT count(*) FILTER (WHERE active), count(password) FROM fetchmail_server"), (0, 0))
        self.assertEqual(self.one("SELECT count(*) FROM iap_account"), (0,))
        self.assertEqual(self.one("SELECT count(*) FROM base_automation WHERE active"), (0,))
        self.assertEqual(self.one("SELECT string_agg(state, ',' ORDER BY id) FROM queue_job"), ("cancelled,done",))
        self.assertEqual(self.one("SELECT count(google_calendar_rtoken), count(microsoft_calendar_sync_token), "
                                  "(SELECT count(acme_refresh_token) FROM acme_link) FROM res_users_settings"), (0, 0, 0))
        self.assertEqual(self.one("SELECT count(google_gmail_refresh_token), count(microsoft_outlook_access_token) "
                                  "FROM ir_mail_server"), (0, 0))


if __name__ == "__main__":
    unittest.main()
