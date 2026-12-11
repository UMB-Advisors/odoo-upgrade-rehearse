-- Neutralize a restored copy of a production database before anything boots on it.
-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Run before a copy's first boot AND after every module update (-u), before any
-- cron may run. Idempotent; every optional table is guarded with to_regclass.
-- Usage: psql -v ON_ERROR_STOP=1 -d <copy> -f sql/neutralize-copy.sql
-- Prints counts only, never values: credentials must not reach logs.
\set QUIET on
BEGIN;

-- 1. crons off (including anything -u re-activated)
UPDATE ir_cron SET active = false WHERE active;

-- 2. outgoing mail servers off, inbound fetchers off, queue cleared
UPDATE ir_mail_server SET active = false WHERE active;
DO $$ BEGIN
  IF to_regclass('fetchmail_server') IS NOT NULL THEN
    EXECUTE 'UPDATE fetchmail_server SET active = false WHERE active';
  END IF;
END $$;
DELETE FROM mail_mail WHERE state IN ('outgoing', 'exception');

-- 3. automations and queued jobs off
DO $$ BEGIN
  IF to_regclass('base_automation') IS NOT NULL THEN
    EXECUTE 'UPDATE base_automation SET active = false WHERE active';
  END IF;
  IF to_regclass('queue_job') IS NOT NULL THEN
    EXECUTE $q$UPDATE queue_job SET state = 'cancelled' WHERE state IN ('pending', 'enqueued', 'started', 'wait_dependencies')$q$;
  END IF;
END $$;

-- 4. credentials and integration endpoints replaced; new database identity
-- (a key ending in .url or _url is an endpoint, even when it looks like a credential: it gets the url sentinel below)
UPDATE ir_config_parameter SET value = 'rehearse-neutralized'
 WHERE key ~* '(token|secret|password|passwd|api[_.]?key|client[_.]?(id|secret)|refresh|credential|private[_.]?key|webhook)'
   AND key !~* '[._]url$'
   AND value IS DISTINCT FROM 'rehearse-neutralized';
UPDATE ir_config_parameter SET value = 'http://rehearse.invalid' WHERE key = 'web.base.url';
-- integration endpoints kept as parameters (any key ending in .url or _url)
UPDATE ir_config_parameter SET value = 'http://rehearse-neutralized.invalid'
 WHERE key ~* '[._]url$' AND key NOT IN ('web.base.url', 'report.url')
   AND value IS DISTINCT FROM 'http://rehearse-neutralized.invalid';
INSERT INTO ir_config_parameter (key, value, create_date, write_date)
     VALUES ('web.base.url.freeze', 'True', now(), now())
ON CONFLICT (key) DO UPDATE SET value = 'True';
DELETE FROM ir_config_parameter WHERE key IN ('database.enterprise_code', 'database.expiration_date');
UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key = 'database.uuid';
UPDATE ir_mail_server SET smtp_pass = NULL, smtp_user = NULL;
-- password hashes: scrubbed before any boot. Rehearsal logins go through the probe API key, not a password.
UPDATE res_users SET password = NULL WHERE password IS NOT NULL;
DO $$ BEGIN
  IF to_regclass('fetchmail_server') IS NOT NULL THEN
    EXECUTE 'UPDATE fetchmail_server SET password = NULL';
  END IF;
  IF to_regclass('payment_provider') IS NOT NULL THEN
    EXECUTE $q$UPDATE payment_provider SET state = 'disabled' WHERE state <> 'disabled'$q$;
  END IF;
  IF to_regclass('iap_account') IS NOT NULL THEN
    EXECUTE 'DELETE FROM iap_account';
  END IF;
END $$;
-- outbound OAuth tokens stored on records (Gmail/Outlook mail-server and calendar tokens,
-- any *refresh_token column). Nulled, not deleted, so row counts stay comparable. Portal access_token columns are inbound share links and stay.
DO $$ DECLARE r record; BEGIN
  FOR r IN SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND (
                  column_name ~ '^(google_gmail|microsoft_outlook)_(access|refresh)_token$'
               OR column_name ~ '^(google|microsoft)_calendar_(token|rtoken|sync_token)$'
               OR column_name ~ 'refresh_token$'
               OR (table_name = 'payment_provider' AND column_name ~ '(secret|_key$|password|token|webhook)'
                   AND column_name !~ '^(allow|support)_'))
  LOOP
    EXECUTE format('UPDATE %I SET %I = NULL WHERE %I IS NOT NULL', r.table_name, r.column_name, r.column_name);
  END LOOP;
END $$;

INSERT INTO ir_config_parameter (key, value, create_date, write_date)
     VALUES ('rehearse.neutralized_at', now()::text, now(), now())
ON CONFLICT (key) DO UPDATE SET value = now()::text;
COMMIT;

\set QUIET off
SELECT 'neutralize-copy' AS step,
       (SELECT count(*) FROM ir_cron WHERE active)              AS active_crons,
       (SELECT count(*) FROM ir_mail_server WHERE active)       AS active_mail_servers,
       (SELECT count(*) FROM mail_mail WHERE state = 'outgoing') AS queued_mail,
       (SELECT CASE WHEN to_regclass('payment_provider') IS NULL THEN 0 ELSE
          (xpath('/row/c/text()', query_to_xml($q$SELECT count(*) AS c FROM payment_provider WHERE state <> 'disabled'$q$, false, true, '')))[1]::text::int END) AS live_payment_providers,
       (SELECT count(*) FROM ir_config_parameter WHERE value = 'rehearse-neutralized') AS params_replaced;
