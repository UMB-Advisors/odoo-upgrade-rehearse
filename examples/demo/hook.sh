# SPDX-License-Identifier: AGPL-3.0-or-later
# Example gate hook (gate file hook=): sourced by bin/hooks.sh in a subshell after the parity verifier, with the
# run's psql_db available. hook() must return (never exit); a non-zero return FAILs the run.
# The business check here: every sale order and invoice keeps its state, by id, across the upgrade.
hook() {
  local q="SELECT 'sale_order', id, state::text FROM sale_order UNION ALL
           SELECT 'account_move', id, state::text FROM account_move WHERE move_type <> 'entry' ORDER BY 1, 2"
  local a b
  a=$(psql_db src -At -c "$q") || { echo "hook: cannot read src"; return 1; }
  b=$(psql_db mig -At -c "$q") || { echo "hook: cannot read mig"; return 1; }
  [ -n "$a" ] || { echo "hook: no sale order or invoice on src (fail closed)"; return 1; }
  if [ "$a" = "$b" ]; then echo "hook: $(wc -l <<< "$a") sale orders and invoices keep their state: PASS"; return 0; fi
  echo "hook: sale order or invoice states changed: FAIL"; diff <(echo "$a") <(echo "$b") | head -20
  return 1
}
