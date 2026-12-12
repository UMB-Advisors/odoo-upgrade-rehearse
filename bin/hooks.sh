# SPDX-License-Identifier: AGPL-3.0-or-later
# Sourced by bin/odoo-upgrade-rehearse: the hook stages. Needs, from the caller: here out verdict g_hook,
# the stage() helper, and whatever the hook files themselves use (psql_db, db, net, p, image, run_label, ...).
# A container a hook starts must carry --label "$run_label": cleanup removes exactly the containers with it.
#
# A gate file's hook= is MANDATORY once named: it runs after verify and is fail closed. A missing file, a
# file that does not define hook(), a hook() that exits instead of returning, or a non-zero rc sets verdict=1.
# REHEARSE_HOOK=FILE adds an extra, optional hook; its failure also fails the run, and a FILE that is the
# gate's hook itself is not run twice.
# Hooks are sourced in a subshell, so two of them never share or clobber each other's functions.
hook_file() {  # hook_file NAME FILE : source FILE in a subshell and run its hook()
  # hook() must be FILE's own (an exported BASH_FUNC_hook from the environment does not count), and hook() must
  # return: a file that exits while being sourced, or a hook() that calls exit, never reaches the sentinel and FAILs.
  local name=$1 file=${2:-} done rc
  [ -n "$file" ] || { echo "hook $name: not configured: FAIL (fail closed)"; return 1; }
  [ -f "$file" ] || { echo "hook $name: $file not found: FAIL (fail closed)"; return 1; }
  done=$(mktemp) || return 1
  ( unset -f hook
    . "$file" || exit 1
    declare -F hook >/dev/null || { echo "hook $name: $file defines no hook(): FAIL (fail closed)"; exit 1; }
    hook; rc=$?; echo "$rc" > "$done"; exit $rc )
  rc=$?
  if [ ! -s "$done" ]; then echo "hook $name: hook() did not return (exit while sourced or inside hook): FAIL (fail closed)"
    [ "$rc" != 0 ] || rc=1
  elif [ "$rc" = 0 ] && [ "$(cat "$done")" != 0 ]; then rc=1; fi
  rm -f "$done"; return $rc
}
run_hooks() {
  local file=${g_hook:-}
  [ -z "$file" ] || stage hook-gate hook_file gate "$file" || verdict=1
  if [ -n "${REHEARSE_HOOK:-}" ]; then
    if [ -n "$file" ] && [ "$(realpath -m "$REHEARSE_HOOK")" = "$(realpath -m "$file")" ]; then
      echo "hook-extra: REHEARSE_HOOK is the gate's hook, not run twice"
    else stage hook-extra hook_file extra "$REHEARSE_HOOK" || verdict=1; fi
  fi
}
