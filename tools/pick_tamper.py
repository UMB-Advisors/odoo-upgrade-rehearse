#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Choose tamper targets for the probe cannot-pass proofs (prints ids/names only).

    pick_tamper.py cell PROBE_JSON       -> "MODEL OP ROLE GROUP": a cell ROLE is denied at model
                                            level, and one of ROLE's groups (for a 20 grant)
    pick_tamper.py page HTTP_JSON        -> website.page id answering 200 on the source ("" if none)
    pick_tamper.py restricted HTTP_JSON  -> restricted website.page id NOT answering 200 on the
                                            source ("" if none)
    pick_tamper.py cdvalue PROBE_JSON    -> "MODEL FIELD COMPANY ID VALUE": a non-zero float of a
                                            company-dependent field of the "other" group that the
                                            probe read on this side ("" if none)
"""
import json
import re
import sys

kind, path = sys.argv[1:3]
data = json.load(open(path))
if kind == "cell":
    cells = sorted({(m, op, r) for r in map(str, data["roles"]) if isinstance(data["access"].get(r), dict)
                    and data.get("role_groups", {}).get(r)
                    for m, row in data["access"][r].items() for op, c in row.items() if c[0] is False},
                   key=lambda c: (c[0].startswith("ir."), c[1] != "read", c[0], c[1],
                                  tuple(int(x) for x in c[2].split("@"))))
    if cells:
        m, op, r = cells[0]
        print(m, op, r, data["role_groups"][r][0])
elif kind == "page":
    ids = [k.split("|")[0] for k, v in sorted(data["pages"].items()) if (v[0] if isinstance(v, list) else v) == 200
           and not k.startswith("0|") and not k.endswith("|restricted")]
    print(ids[0] if ids else "")
elif kind == "restricted":
    ids = [k.split("|")[0] for k, v in sorted(data["pages"].items()) if k.endswith("|restricted")
           and isinstance(v, list) and v[0] != 200]
    print(ids[0] if ids else "")
elif kind == "cdvalue":
    missing = {f"{m}.{f}" for m, f in data.get("missing_fields", [])}
    skip = {"product.template.sale_delay", "product.product.qty_available"} | missing
    # a float (a price, a limit), which the probe writes as its decimal text: a many2one reads as a
    # plain int id (id + 97 may not exist) and a char code may look like an integer
    num = lambda v: isinstance(v, (float, str)) and re.fullmatch(r"-?\d+\.\d+", str(v)) and float(v) != 0
    hit = next(((name, c, rid, v) for c in map(str, data.get("companies", []))
                for name, vals in sorted(data.get("company", {}).get(c, {}).items()) if name not in skip and "ERR" not in vals
                for rid, v in sorted(vals.items(), key=lambda kv: int(kv[0]))
                if num(v)), None)
    if hit:
        name, c, rid, v = hit
        m, f = name.rsplit(".", 1)
        print(m, f, c, rid, v)
else:
    sys.exit(f"unknown kind {kind}")
