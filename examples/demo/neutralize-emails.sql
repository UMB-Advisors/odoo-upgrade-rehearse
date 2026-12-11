-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Example copy-specific neutralization (gate file neutralize_sql=): give every partner and user an address on
-- example.invalid, so nothing booted on the copy can reach a real mailbox. Runs after sql/neutralize-copy.sql
-- at every neutralization. Idempotent.
UPDATE res_partner SET email = 'partner-' || id || '@example.invalid'
 WHERE email IS NOT NULL AND email NOT LIKE '%@example.invalid';
