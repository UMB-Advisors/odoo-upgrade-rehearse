-- Fail-closed check that a copy is neutralized.
-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Run right after sql/neutralize-copy.sql, both before first boot and after every -u.
-- Exits non-zero (ON_ERROR_STOP) naming each failed check with a count; never prints values.
-- Usage: psql -v ON_ERROR_STOP=1 -d <copy> -f sql/neutralize-check.sql
\set QUIET on
DO $$
DECLARE
  bad text[] := '{}';
  n bigint;
  r record;
  prov_cols text;
BEGIN
  SELECT count(*) INTO n FROM ir_cron WHERE active;
  IF n > 0 THEN bad := bad || format('active crons: %s', n); END IF;
  SELECT count(*) INTO n FROM ir_mail_server WHERE active;
  IF n > 0 THEN bad := bad || format('active mail servers: %s', n); END IF;
  SELECT count(*) INTO n FROM mail_mail WHERE state IN ('outgoing', 'exception');
  IF n > 0 THEN bad := bad || format('queued mail: %s', n); END IF;
  IF to_regclass('fetchmail_server') IS NOT NULL THEN
    EXECUTE 'SELECT count(*) FROM fetchmail_server WHERE active OR password IS NOT NULL' INTO n;
    IF n > 0 THEN bad := bad || format('fetchmail servers active or with password: %s', n); END IF;
  END IF;
  IF to_regclass('base_automation') IS NOT NULL THEN
    EXECUTE 'SELECT count(*) FROM base_automation WHERE active' INTO n;
    IF n > 0 THEN bad := bad || format('active automations: %s', n); END IF;
  END IF;
  IF to_regclass('queue_job') IS NOT NULL THEN
    EXECUTE $q$SELECT count(*) FROM queue_job WHERE state IN ('pending', 'enqueued', 'started', 'wait_dependencies')$q$ INTO n;
    IF n > 0 THEN bad := bad || format('queued jobs: %s', n); END IF;
  END IF;
  IF to_regclass('iap_account') IS NOT NULL THEN
    EXECUTE 'SELECT count(*) FROM iap_account' INTO n;
    IF n > 0 THEN bad := bad || format('iap accounts: %s', n); END IF;
  END IF;
  IF to_regclass('payment_provider') IS NOT NULL THEN
    EXECUTE $q$SELECT count(*) FROM payment_provider WHERE state <> 'disabled'$q$ INTO n;
    IF n > 0 THEN bad := bad || format('live payment providers: %s', n); END IF;
    -- a disabled provider must not keep keys either (provider modules add their own columns)
    SELECT string_agg(format('%I IS NOT NULL AND %I::text <> %L', column_name, column_name, ''), ' OR ')
      INTO prov_cols FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = 'payment_provider'
       AND column_name ~ '(secret|_key$|password|token|webhook)' AND column_name !~ '^(allow|support)_';
    IF prov_cols IS NOT NULL THEN
      EXECUTE 'SELECT count(*) FROM payment_provider WHERE ' || prov_cols INTO n;
      IF n > 0 THEN bad := bad || format('payment providers holding keys: %s', n); END IF;
    END IF;
  END IF;
  -- outbound OAuth tokens on records (the set neutralize-copy.sql nulls)
  FOR r IN SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND (
                  column_name ~ '^(google_gmail|microsoft_outlook)_(access|refresh)_token$'
               OR column_name ~ '^(google|microsoft)_calendar_(token|rtoken|sync_token)$'
               OR column_name ~ 'refresh_token$'
               OR (table_name = 'ir_mail_server' AND column_name = 'smtp_pass'))
  LOOP
    EXECUTE format('SELECT count(*) FROM %I WHERE %I IS NOT NULL', r.table_name, r.column_name) INTO n;
    IF n > 0 THEN bad := bad || format('%s.%s set: %s', r.table_name, r.column_name, n); END IF;
  END LOOP;
  SELECT count(*) INTO n FROM ir_config_parameter
   WHERE key ~* '(token|secret|password|passwd|api[_.]?key|client[_.]?(id|secret)|refresh|credential|private[_.]?key|webhook)'
     AND key !~* '[._]url$'  -- endpoints: the url check below
     AND value IS DISTINCT FROM 'rehearse-neutralized';
  IF n > 0 THEN bad := bad || format('credential parameters not replaced: %s', n); END IF;
  SELECT count(*) INTO n FROM res_users WHERE password IS NOT NULL;
  IF n > 0 THEN bad := bad || format('res_users.password set: %s', n); END IF;
  SELECT count(*) INTO n FROM ir_config_parameter
   -- the URL's host must be a .invalid name: scheme://host.invalid[:port], then a path, query or the end. No
   -- userinfo: a credential there would survive, and a client may read a backslash in it as the end of the host
   WHERE key ~* '[._]url$' AND key NOT IN ('report.url')
     AND value !~* '^[a-z][a-z0-9+.-]*://[a-z0-9.-]*\.invalid(:[0-9]+)?([/?#]|$)';
  IF n > 0 THEN bad := bad || format('url parameters not on .invalid: %s', n); END IF;
  SELECT count(*) INTO n FROM ir_config_parameter WHERE key = 'web.base.url.freeze' AND value = 'True';
  IF n <> 1 THEN bad := bad || 'web.base.url not frozen'::text; END IF;
  SELECT count(*) INTO n FROM ir_config_parameter WHERE key = 'rehearse.neutralized_at';
  IF n <> 1 THEN bad := bad || 'rehearse.neutralized_at missing'::text; END IF;
  IF cardinality(bad) > 0 THEN
    RAISE EXCEPTION 'NEUTRALIZE CHECK FAIL: %', array_to_string(bad, '; ');
  END IF;
  RAISE NOTICE 'NEUTRALIZE CHECK PASS';
END $$;
