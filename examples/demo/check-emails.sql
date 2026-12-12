-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Example fail-closed check (gate file neutralize_check_sql=): RAISE EXCEPTION (SQLSTATE P0001) on any address
-- left outside example.invalid. The rehearsal also runs it on the raw restored copy, where it must RAISE.
DO $$
DECLARE n bigint;
BEGIN
  SELECT count(*) INTO n FROM res_partner WHERE email IS NOT NULL AND email NOT LIKE '%@example.invalid';
  IF n > 0 THEN RAISE EXCEPTION 'EMAIL CHECK FAIL: % partner addresses outside example.invalid', n; END IF;
  RAISE NOTICE 'EMAIL CHECK PASS';
END $$;
