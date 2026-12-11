#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Failure list of one 19 -> 20 rehearsal (bin/odoo-upgrade-rehearse, stage failure-list).

    failure_list.py OUT TARGET

Reads OUT/upgrade.log, OUT/modules.tsv (name, state, latest_version) and OUT/upgrade.rc,
writes OUT/failures.json and exits 1 when the upgrade exited non-zero, logged any
ERROR/CRITICAL line, or left a module not installed at TARGET.x. Names and counts only."""
import collections, json, re, sys
out, to = sys.argv[1], sys.argv[2]
line = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \d+ (ERROR|CRITICAL|WARNING) \S+ (\S+): (.*)")
fails, warns, tb = [], collections.Counter(), None
for raw in open(f"{out}/upgrade.log", errors="replace"):
    m = line.match(raw)
    if m:
        level, logger, msg = m.groups()
        mod = logger.split(".")[2] if logger.startswith("odoo.addons.") else None
        if level == "WARNING":
            warns[logger] += 1
            continue
        tb = {"level": level, "logger": logger, "module": mod, "message": msg[:500], "exception": None}
        fails.append(tb)
    elif tb is not None and re.match(r"^[A-Za-z_.]*(Error|Exception|Warning)\b", raw):
        tb["exception"] = raw.strip()[:500]
mods = [l.rstrip("\n").split("\t") for l in open(f"{out}/modules.tsv") if l.strip()]
off = [{"module": n, "state": s, "version": v} for n, s, v in mods
       if s != "installed" or not v.startswith(to + ".")]
rc = int(open(f"{out}/upgrade.rc").read().strip())
# Any ERROR/CRITICAL line or a non-zero -u exit fails the list, not only off-target modules
ok = not off and not fails and rc == 0
res = {"target": to, "upgrade_exit": rc, "errors": fails, "warnings_by_logger": dict(warns.most_common()),
       "modules_not_at_target": off}
json.dump(res, open(f"{out}/failures.json", "w"), indent=1)
print(f"failure list: upgrade exit {rc}, {len(fails)} ERROR/CRITICAL, {sum(warns.values())} WARNING, "
      f"{len(off)} modules not installed at {to}.x")
sys.exit(0 if ok else 1)
