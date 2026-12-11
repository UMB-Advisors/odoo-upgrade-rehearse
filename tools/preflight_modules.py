#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pre-flight for a rehearsal: is every module installed in the dump on the addons path?

    preflight_modules.py ADDONS_PATH SERIES INSTALLED_FILE [--apriori APRIORI.py] [--manifest MANIFEST.json]

ADDONS_PATH is comma-separated; INSTALLED_FILE has "name latest_version" lines from
the restored copy. Exits 1 if any installed module is missing (then -u would leave it
at its old version and a 19->19 run would not be a no-op). Version differences are
reported, not failed: -u migrates those modules.

--apriori (target side of an OpenUpgrade run only) names the checkout's
openupgrade_scripts/apriori.py. An installed module absent from the path is then
expected, not missing, only if apriori merges or renames it, its destination is on
the path as an installable module (not chained into a further merge/rename, and not
in both dicts), and, with --manifest (a JSON {"modules": {name: {"fate": "merged->X" or
"renamed->X", "destination": "X"}}}), the manifest records the same fate and destination. Anything else stays missing. apriori.py is parsed, never
executed.
"""
import argparse
import ast
import json
import os
import sys


def read_apriori(path):
    """merged_modules and renamed_modules of an apriori.py, by literal_eval of the assignments.

    Each must be one top-level `name = {literal}`; any other statement that names either
    (a second assignment, `merged_modules.clear()`, an assignment under `if`, ...) is refused,
    because the parse would not see what the import does."""
    names = ("merged_modules", "renamed_modules")
    found = {}
    with open(path) as fh:
        tree = ast.parse(fh.read(), path)
    allowed = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in names:
                if node.targets[0].id in found:
                    raise SystemExit(f"preflight: {path}: {node.targets[0].id} is assigned more than once")
                try:
                    found[node.targets[0].id] = ast.literal_eval(node.value)
                except ValueError:
                    raise SystemExit(f"preflight: {path}: {node.targets[0].id} is not a literal")
                allowed.add(id(node.targets[0]))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            bound = [node.id] if id(node) not in allowed else []
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound = node.names
        elif isinstance(node, ast.alias):
            bound = [node.asname or node.name.partition(".")[0]]
        else:
            continue
        for n in bound:
            if n in names:
                raise SystemExit(f"preflight: {path}: line {getattr(node, 'lineno', '?')} touches {n} "
                                 "outside its one literal assignment")
    for name in names:
        if not isinstance(found.get(name), dict):
            raise SystemExit(f"preflight: {path} has no literal dict {name}")
    return found["merged_modules"], found["renamed_modules"]


def expected_reason(name, installable, merged, renamed, manifest):
    """None if `name` may be absent from the path (apriori merge/rename, agreed by the manifest), else why not."""
    if name in merged and name in renamed:
        return f"apriori both merges ({merged[name]}) and renames ({renamed[name]}) it"
    if name in merged:
        kind, dest = "merged", merged[name]
    elif name in renamed:
        kind, dest = "renamed", renamed[name]
    else:
        return "not in apriori merged_modules/renamed_modules"
    if dest in merged or dest in renamed:
        return f"apriori {kind}->{dest}, but apriori also merges or renames {dest} (chain)"
    if dest not in installable:
        return f"apriori {kind}->{dest}, but {dest} is not an installable module on the addons path"
    if manifest is not None:
        entry = manifest.get(name)
        if not isinstance(entry, dict):
            return f"apriori {kind}->{dest}, but the manifest has no entry"
        if entry.get("fate") != f"{kind}->{dest}" or entry.get("destination") != dest:
            return (f"apriori {kind}->{dest}, but the manifest says "
                    f"{entry.get('fate')} (destination {entry.get('destination')})")
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("addons_path")
    ap.add_argument("series")
    ap.add_argument("installed")
    ap.add_argument("--apriori")
    ap.add_argument("--manifest")
    a = ap.parse_args(argv)
    if a.manifest and not a.apriori:
        ap.error("--manifest needs --apriori")
    avail, installable = {}, set()
    for d in a.addons_path.split(","):
        for m in sorted(os.listdir(d)) if os.path.isdir(d) else ():
            f = os.path.join(d, m, "__manifest__.py")
            if m not in avail and os.path.isfile(f):
                with open(f) as fh:
                    mf = ast.literal_eval(fh.read())
                v = str(mf.get("version", "1.0"))
                if mf.get("installable", True):
                    installable.add(m)
                avail[m] = v if v.startswith(a.series + ".") else f"{a.series}.{v}"
    merged, renamed = read_apriori(a.apriori) if a.apriori else ({}, {})
    manifest = None
    if a.manifest:
        with open(a.manifest) as fh:
            manifest = json.load(fh).get("modules")
        if not isinstance(manifest, dict):
            raise SystemExit(f"preflight: {a.manifest} has no 'modules' object")
    missing, why, expected, differ = [], [], [], []
    with open(a.installed) as fh:
        for line in fh:
            name, _, have = line.strip().partition(" ")
            if not name:
                continue
            if name not in avail:
                reason = expected_reason(name, installable, merged, renamed, manifest) if a.apriori else ""
                if reason is None:
                    expected.append(f"{name}->{merged.get(name) or renamed[name]}")
                else:
                    missing.append(name)
                    if reason:
                        why.append(f"{name}: {reason}")
            elif have and avail[name] != have:
                differ.append(f"{name} {have} -> {avail[name]}")
    print(f"preflight: {len(missing)} installed modules missing from the addons path: {missing}")
    if a.apriori:
        src = "OpenUpgrade apriori" + (" + manifest" if manifest is not None else "")
        print(f"preflight: {len(expected)} installed modules absent but expected ({src} merge/rename, "
              f"destination on the path): {expected}")
        for w in why:
            print(f"preflight: missing {w}")
    print(f"preflight: {len(differ)} installed versions differ from the addons path "
          f"(-u migrates them): {differ}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
