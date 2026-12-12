#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Parity verifier for an Odoo upgrade rehearsal: source copy vs migrated copy.

Diffs a source copy against a migrated copy and exits 1 on any FAIL.
Runs anywhere psycopg2 is importable (the odoo images ship it).

    parity_verify.py --src-dsn "dbname=src host=db user=odoo password=..." \
        --dst-dsn "dbname=mig ..." --src-filestore /fs/src --dst-filestore /fs/mig \
        --json out.json

Checks implemented today (each reports PASS/FAIL):
  counts       rows per model, compared by id even when the count is unchanged: every model the
               source registers, and every model only the target registers (all its rows are new
               ids) (documented exclusions only; each model's own table, from the probe's `tables` or MODEL_TABLES;
               SQL-view report models are skipped: their rows are computed, not stored)
  accounting   posted debit/credit/balance per account per month; posted move count;
               amount_total per posted move
  stock        stock.move qty/quantity/uom/state per record; quants per
               product/location/lot/package/owner incl. reservations; BOM line qty + uom
  audit        mail.message per model; mail.tracking.value count and dangling links
  access       user count per group; effective access per role (from the ORM probes):
               every (role, model, create/read/write/unlink) cell, computed by
               each side's own engine (19: ir.model.access + ir.rule, 20: ir.access).
               A widening PASSes only if a row of --widenings that the named --signer signed
               ("decided-by: SIGNER YYYY-MM-DD") covers it; a narrowing only if a row of
               --narrowings does. Rows are keyed by model, op and role, and bound the records they
               excuse; without the files (or without --signer) no access change is excused. A record whose check raises must
               raise on both sides. A source model gone on the target FAILs unless
               model_renames.tsv lists it; a successor is compared at model level.
               Source record ids of the matrix must survive on the target (no
               delete-and-reinsert), and the active users must be the same set
  apikeys      the probe key made on the neutralized source authenticates on both
               sides via XML-RPC common and /json/2; a wrong key is refused. Existing
               key rows keep owner, expiry and hash, and their scope (a 19 NULL scope
               must arrive as 'rpc' on 20, the only scope 20 accepts for RPC); a key only the target has FAILs
  company-dependent  sale_delay, qty_available and every company_dependent field,
               read per company context, identical on both sides
  website      no probed page gets a transport error or a 5xx on either side; every
               published, public page (+ "/") answering 200 on the source answers 200
               on the target; every other page, restricted ones included, keeps its
               status and Location
  files        EVERY ir.attachment with a store_fname (asset bundles included): row survives with the same
               checksum, and the file exists in both filestores with that sha1; the name must be Odoo's
               xx/<40 hex>, a plain file (no symlink) inside the filestore, and a NULL checksum FAILs unless
               the source held that row the same way
  business     subscription_oca: stages, templates, subscriptions, lines and next invoice dates
               unchanged; none paused by the update (runs only when sale_subscription exists)
The probe checks fail closed: a missing probe file, an empty matrix, page list or
product list is FAIL, never SKIP.

Image renditions of product templates that -u creates (counts: -u children) are checked against pins, never
against the target:
  --rendition-pins  tools/pin_renditions.py output, computed inside the target image with no database: the sha1 of
                    each rendition of a product.template data record's image file, keyed by xmlid (webp images, missing files
                    and xmlids with conflicting images get no pin; known-limitations.md). A -u template with
                    image files and no pin FAILs; without the option no template is pinned
  --target-image    the image id the -u ran in; pins computed in another image, or unreadable pins, FAIL, on a
                    target without product_product too

Retained records are verified id by id, not by raw counts. counts, audit, files and the access check's record ids compare ids, and a
difference does not FAIL only when it is explained mechanically (class Explain):
  gone    the id has an xmlid of an installed module on the source AND upgrade.log shows
          -u deleting it (odoo.models.unlink, ir_model "Deleting", OpenUpgrade DELETE ... WHERE
          id IN), or its xmlid is in
          the --analysis dir's merged-module-xmlids-dropped.csv, or its model is removed outright in
          model_renames.tsv; or it is an attachment, message, follower or ON DELETE
          CASCADE child of a row explained that way
  new     created after the -u started (first upgrade.log timestamp) AND it has an xmlid
          on the target, or hangs off (res_model/res_id, model/res_id: a message, attachment or
          follower of a record) a target row that has one or is itself explained new; a mail.message
          also when its author is module data (OdooBot). A cascade FK to module data is NOT an
          owner (a copied row would pass). An ir.access row (new in 20) is also explained when base
          20.0 end-migration made it from custom 19 access (Explain.migrated_access)
  changed an attachment of a binary field (res_field) whose owner record is module data
          (noupdate false), rewritten after the -u started
  split   a payment.method that payment 20.0.2.0 pre-migration copied for another provider
          (logged INSERT; equal to a kept source method linked to that provider), and its images
  documented  a gone source row (owner or not) that BOTH matches a `removed:` predicate of an
          OpenUpgrade <module>/<version>/removed_data.md (--removed-data) AND was deleted by a logged
          DELETE, merge or unlink on its table during a migration stage of that module: by id, the id
          must be in the logged list; by predicate, no more rows than the log's row count (else none)
Unexplained gone ids name the -u stage whose logged DELETE removed them; that never explains them.
users per group: a target-only (uid, base.group_user_regular) row is explained only when upgrade.log shows
          exactly one base [20.0.1.3>] post-migration res_groups() INSERT for the target's group_user_regular,
          group_user and group_system ids (no fewer rows than explained), the user was in group_user and not
          group_system on the source, and a group the user holds on both sides (not group_user) implies
          group_user_regular on the target; memberships are compared by (gid, uid) pair; anything else FAILs.
Explained differences are listed on an INFO line next to the verdict line; anything else
still FAILs, ids without an owner always. Without --upgrade-log nothing is explained.
company-dependent fields missing on the target that an OpenUpgrade upgrade_analysis.txt
(--removed-data, or --analysis/upgrade_analysis) lists as DEL are SKIP with that line cited; uom.uom renames in expected_renames.tsv are INFO.
Areas reported as SKIP (not implemented yet, so a PASS does not cover them):
  signing completion, your own business scenarios (only the subscription_oca check is built in).
"""
import argparse
import collections
import csv
import datetime
import glob
import hashlib
import itertools
import json
import os
import re
import sys

import psycopg2

# Models whose row counts legitimately change on any -u (regenerated metadata,
# caches and logs). Each needs a reason; nothing business-relevant belongs here.
COUNT_EXCLUDE = {
    "ir.ui.view": "views are re-generated on -u",
    "ir.model.data": "xmlids re-synced on -u",
    "ir.model": "registry metadata",
    "ir.model.fields": "registry metadata",
    "ir.model.fields.selection": "registry metadata",
    "ir.model.constraint": "registry metadata",
    "ir.model.relation": "registry metadata",
    "ir.model.access": "re-loaded from csv on -u (effective access checked under access)",
    "ir.model.inherit": "registry metadata",
    "ir.module.module": "module list refresh",
    "ir.module.module.dependency": "module list refresh",
    "ir.module.module.exclusion": "module list refresh",
    "ir.module.category": "module list refresh",
    "ir.asset": "asset bundle definitions re-loaded",
    "ir.attachment": "asset bundles regenerate; real attachments are checked one by one under files",
    "ir.logging": "log table",
    "bus.bus": "transient bus queue",
    "bus.presence": "presence pings",
    "ir.ui.menu": "menus re-loaded",
    "ir.translation": "translations re-loaded",
    "res.groups.implied.rel": "re-loaded",
    "ir.rule": "re-loaded (effective access checked under access)",
    "ir.actions.act_window.view": "re-loaded",
    "ir.config_parameter": "neutralization rewrites keys",
    "ir.cron.trigger": "scheduling queue; -u schedules cron runs (crons are neutralized)",
    "ir.actions.server.history": "version log of server-action code; -u rewrites actions and logs a row",
}
ASSET_URL = "/web/assets/%"
# Attachments regenerated by -u from other records (content may change; the row
# must still exist and its file must still match the row's own checksum).
GENERATED_ATTACHMENTS = {
    "res.company.scss": "web rebuilds company colour SCSS from res.company on -u",
}


class Run:
    def __init__(self):
        self.results = []

    def add(self, area, name, ok, detail=None, skip=False, data=None, info=False):
        status = "SKIP" if skip else ("FAIL" if not ok else ("INFO" if info else "PASS"))
        self.results.append({"area": area, "check": name, "status": status, "detail": detail, "data": data})
        print(f"[{status}] {area}: {name}" + (f" -- {detail}" if detail and status != "PASS" else ""))

    @property
    def failed(self):
        return [r for r in self.results if r["status"] == "FAIL"]


def q(cr, sql, args=None):
    cr.execute(sql, args)
    return cr.fetchall()


def table_exists(cr, table):
    return q(cr, "SELECT to_regclass(%s) IS NOT NULL", (table,))[0][0]


def columns(cr, table):
    return {r[0] for r in q(cr, "SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema='public' AND table_name=%s", (table,))}


def diff_rows(src, dst, limit=5):
    """Compare two {key: value} maps; return a short description or None."""
    missing = [k for k in src if k not in dst]
    extra = [k for k in dst if k not in src]
    changed = [k for k in src if k in dst and src[k] != dst[k]]
    if not (missing or extra or changed):
        return None
    parts = []
    if missing:
        parts.append(f"{len(missing)} missing e.g. {missing[:limit]}")
    if extra:
        parts.append(f"{len(extra)} extra e.g. {extra[:limit]}")
    if changed:
        parts.append(f"{len(changed)} changed e.g. " +
                     "; ".join(f"{k}: {src[k]} -> {dst[k]}" for k in changed[:limit]))
    return ", ".join(parts)


LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
LOG_UNLINK = re.compile(r"odoo\.models\.unlink: User #\d+ deleted (\S+) records with IDs: \[([\d, ]*)\]")
LOG_XMLID = re.compile(r"odoo\.addons\.base\.models\.ir_model: Deleting (\d+)@(\S+) \((\S+)\)")
# OpenUpgrade's logged_query of a delete by id (merge_records, delete_records_safely_by_xml_id, scripts), matched
# against the whole logged statement (header line plus continuation lines, whitespace collapsed): only a RETURNING
# clause may follow the id list (it deletes nothing more, whatever it returns: any other row gone stays unexplained), so
# a wider statement, or a second one, is a predicate
SQL_IDDEL = re.compile(r'DELETE FROM "?(\w+)"? WHERE "?id"? IN \(([\d, ]+)\)(?: RETURNING [^;]+)?\s*;?$')
LOG_DEL = re.compile(r"^(\S+)\s*/\s*(\S+)\s*/\s*(\S+) \([^)]*\)\s*:\s*DEL\b")
# children that point at their owner by (model column, id column) instead of a foreign key
# any other OpenUpgrade logged DELETE (a predicate, not ids): named in FAIL lines; an explanation only for
# rows a removed_data.md of the stage's module documents (Explain.documented)
LOG_ANYDEL = re.compile(r"OpenUpgrade: ([1-9]\d*) rows affected after \S+ running\s*$|OpenUpgrade: ([1-9]\d*) rows affected after \S+ running (.+)")
LOG_STAGE = re.compile(r"module (\w+): Running upgrade \[[^\]]*\] (\S+)")
# a migration script ended, or module loading moved on: later deletes belong to no migration stage
LOG_STAGE_END = re.compile(r"odoo\.modules\.migration\.\w+\.\w+: .* in [\d.]+ seconds|odoo\.modules\.loading: Loading module ")
# payment 20.0.2.0 pre-migration copies a method split across providers (new id, the source row's create_date)
# base 20.0.1.3 post-migration res_groups(): every group_user member not in group_system gets group_user_regular
LOG_REGULAR = re.compile(r"^INSERT INTO res_groups_users_rel \(uid, gid\) SELECT uid, (\d+) FROM res_groups_users_rel "
                         r"WHERE gid=(\d+) AND NOT EXISTS \(SELECT uid FROM res_groups_users_rel res_groups_users_rel2 "
                         r"WHERE gid=(\d+) AND uid=res_groups_users_rel\.uid \)$")
LOG_RUNNING = re.compile(r"OpenUpgrade: (\d+) rows affected after \S+ running\s*$")
LOG_BASE13_POST = re.compile(r"module base: Running upgrade \[20\.0\.1\.3>\] post-migration\s*$")
LOG_SPLIT = re.compile(r"^\s*INSERT INTO payment_method \(id, provider_id,")
# base 20.0 end-migration ir_access(): one ir.access per (group, model, domain) from custom 19 ACLs and record rules,
# named after the 19 rows it came from
LOG_BASE_END = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \d+ INFO \S+ odoo\.modules\.migration: "
                         r"module base: Running upgrade \[\$?20\.0\.[\d.]+\] end-migration\s*$")
# the types a tracking value can be compared for, and the column each stores its old/new value in (mail.tracking.value
# `_create_tracking_values`: a selection is stored as its label, a many2one as its id plus a name, a boolean as 0/1)
TRACKED_COLS = {"char": "char", "selection": "char", "text": "text", "integer": "integer", "boolean": "integer",
                "many2one": "integer", "float": "float", "monetary": "float"}
# a tracked field whose value sql/neutralize-copy.sql resets after -u (lines 10, 13, 16, 24, 55): -u may set it, the copy
# then holds this
NEUTRALIZED = {("ir.cron", "active"): False, ("ir.mail_server", "active"): False, ("fetchmail.server", "active"): False,
               ("base.automation", "active"): False, ("payment.provider", "state"): "disabled"}
# the attendances a resource.calendar data record -u loads declares (the 20.0 image, addons/mrp/data/mrp_data.xml:77-92:
# five Command.create rows, Monday to Friday, hour_from 8, hour_to 16, duration_hours 8): (module, xmlid) -> [(dayofweek,
# hour_from, hour_to, duration_hours)]. A new calendar -u loads that is not here has its attendances unexplained.
U_CALENDAR_DATA = {("mrp", "mrp_workcenter_calendar"): [(str(d), 8, 16, 8) for d in range(5)]}
# image.mixin's renditions (20.0 odoo/addons/base/models/image_mixin.py): each a stored attachment of the record
IMAGE_FIELDS = ("image_1920", "image_1024", "image_512", "image_256", "image_128")
# the rendition pins (tools/pin_renditions.py, --rendition-pins): {"image": the Odoo image id they were computed in,
# "templates": {"module.xmlid": {rendition: sha1}}}, the sha1 of every rendition of each product.template data record's
# image, computed by that image's own image_process from the module's data file, never read from the target. TARGET_IMAGE
# is the image id the -u ran in (--target-image); pins of another image are no pins. None: not given (main sets both)
RENDITION_PINS = None
TARGET_IMAGE = None
# the migration stage that makes every internal user's primary calendar (OpenUpgrade calendar/20.0.1.1/post-migration.py)
# mail_tracking (20.0: "Discuss Tracking", made by an OpenUpgrade rename of tracking out of mail) adds tracking_value_ids to what
# mail.thread._message_create accepts: a tracking message made before it loads has no value
LOG_TRACKING_LOAD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \d+ INFO \S+ odoo\.modules\.loading: Loading module mail_tracking \(")
LOG_CAL_POST = re.compile(r"odoo\.modules\.migration: module calendar: Running upgrade \[20\.0\.1\.1>\] post-migration\s*$")
MIGRATED_ACCESS = re.compile(r"^Migrated from v19 \((.+)\)$")
# OpenUpgrade's custom_record(): no xmlid, or only one of these modules'
CUSTOM_XMLID_MODULES = ("__export__", "__custom__", "studio_customization")
U_CHILD_MODELS = {"mail.tracking.value", "product.product", "product.image", "resource.calendar.attendance",
                  "calendar.calendar", "calendar.user"}
REF_PAIRS = {"ir.attachment": ("res_model", "res_id"), "mail.message": ("model", "res_id"),
             "mail.followers": ("res_model", "res_id")}


def simulate_ir_access(acls, rules, implied, everyone, widest):
    """OpenUpgrade base 20.0.1.3 end-migration ir_access() on plain data (preview base/20.0.1.3/end-migration.py):
    _ir_access_get_v19_permissions, _ir_access_postprocess_accesstuple2domains, then one ir.access per
    (group, model, domain). ACLS [(name, model, gid, perms, manual)], RULES [(name, model, gid, perms, domain)], IMPLIED
    {gid: groups it implies, itself included} (res.groups.all_implied_ids), EVERYONE base.group_everyone's id.
    The migration's result depends on the order of unordered SELECTs in two places only, so it is run in the two
    extreme ways: WIDEST False lets a rule use only the keys the ACLs made, True also those other rules made.
    -> {(gid, model, domain): (operations, {op: (origin names an ACL wrote, names of the rules that gave the domain)})}"""
    by = collections.defaultdict(set)  # all_implied_by_ids: the groups that imply a group, itself included
    for g, hs in implied.items():
        for h in hs:
            by[h].add(g)
    k2d, manual = {}, set()  # key (gid, model, op) -> {"o": origin names, "d": {domain: rule names}}
    for name, model, gid, perms, man in acls:
        for op in perms:
            if man:
                manual.add((gid, model, op))
            for g in (sorted(by[gid] | {gid}) if gid is not None else [None]):
                k2d.setdefault((g, model, op), {"o": set(), "d": {}})["o"].add(name)
    base = set(k2d)
    changed = True
    while changed:
        changed = False
        for name, model, gid, perms, dom in rules:
            for op in perms:
                key, gk = (gid, model, op), (None, model, op)
                avail = k2d if widest else base
                if key not in k2d:
                    if gk in avail:
                        k2d[key] = {"o": set(k2d[gk]["o"]), "d": {}}
                    elif gid is None and any(m == model and o == op for (_g, m, o) in avail):
                        k2d[key] = {"o": set().union(*(k2d[k]["o"] for k in avail if k[1] == model and k[2] == op)), "d": {}}
                    else:
                        continue
                    changed = True
                if name not in k2d[key]["d"].setdefault(dom, set()):
                    k2d[key]["d"][dom].add(name)
                    changed = True
        changed = changed and widest
    v19 = set(k2d)
    for key in list(k2d):
        doms = k2d[key]["d"]
        if not doms and key not in manual:
            del k2d[key]
            continue
        gid = key[0]
        for g in (implied.get(gid, {gid}) - {gid}) if gid is not None else ():
            if (g,) + key[1:] in k2d:
                for dom in k2d[(g,) + key[1:]]["d"]:
                    doms.pop(dom, None)
        if not doms:
            if key in manual:  # an empty (allow all) permission stays only when the user added it
                if gid is None and not any(k[1:] == key[1:] and k != key for k in v19) and everyone is not None:
                    k2d[(everyone,) + key[1:]] = k2d.pop(key)
            else:
                del k2d[key]
    ops = {}
    for (gid, model, op), v in k2d.items():
        for dom in (v["d"] or [None]):
            ops[(gid, model, dom)] = "".join(o for o in "crud" if o == op or o in ops.get((gid, model, dom), ""))
    return {key: (o, {c: (frozenset(k2d[(key[0], key[1], c)]["o"]), frozenset(k2d[(key[0], key[1], c)]["d"].get(key[2], ())))
                      for c in o}) for key, o in ops.items()}


# ir.actions.* models that are NOT actions: their own table and id sequence, no INHERITS (ir_actions) (19 and 20
# ir_actions.py; the subtypes are `CREATE TABLE ir_act_* (...) INHERITS (ir_actions)` in base_data.sql)
NOT_ACTIONS = {"ir.actions.act_window.view", "ir.actions.server.history", "ir.actions.todo"}


def fam(model):
    """ir.actions.* share one id sequence (and the ir_actions parent table): one id space."""
    return "ir.actions" if model.startswith("ir.actions.") and model not in NOT_ACTIONS else model


def model_table(model):
    """the relation that holds every id of MODEL's id space (ir_actions holds its subtypes' rows: INHERITS)"""
    return "ir_actions" if fam(model) == "ir.actions" else model.replace(".", "_")


def short(ids, limit=5):
    ids = sorted(ids)
    return f"{ids[:limit]}" + (f" (+{len(ids) - limit})" if len(ids) > limit else "")


class Explain:
    """Explains source/target id differences from the -u log and the optional analysis dir.

    gone(model, id) and new(model, id) return the reason, or None (then the caller FAILs)."""

    def __init__(self, s, d, log=None, analysis=None, renames=None, removed_data=None, tables=None):
        self.s, self.d, self.renames = s, d, renames or {}
        self.tables = tables or ({}, {})  # (source, target) {model: _table} from the probe snapshots
        self.start, self.removed, self.log_lines = None, {}, 0
        self.where, self.pred, self.split_rows, self.split_line, self.split_of = {}, {}, 0, None, {}
        self.staged = {}  # (module, table) -> {"ids": ids deleted by id, "rows": predicate rows, "line": first line}
        self.regular = None  # (line, rows, group_user_regular, group_user, group_system ids) of the logged insert
        regular_hits, base13, self.base_end, self.cal_post = [], False, None, None
        self.tracking_from = None  # when -u loaded mail_tracking (log time), None if the log does not show it
        lines = []
        if log and os.path.isfile(log):
            with open(log, errors="replace") as f:
                lines = f.readlines()
        if lines:
            stage = "?"
            for n, line in enumerate(lines, 1):
                if LOG_STAGE_END.search(line):
                    stage, base13 = "?", False
                m = LOG_STAGE.search(line)
                if m:
                    stage, base13 = f"{m.group(1)} {m.group(2)}", bool(LOG_BASE13_POST.search(line))
                    if self.base_end is None and LOG_BASE_END.search(line):
                        self.base_end = n
                    if self.cal_post is None and LOG_CAL_POST.search(line):
                        self.cal_post = n
                m = LOG_RUNNING.search(line)
                if m and base13:
                    sql = []
                    for nxt in lines[n:]:
                        if LOG_TS.match(nxt):
                            break
                        sql.append(nxt.strip())
                    rm = LOG_REGULAR.match(re.sub(r"\s+", " ", " ".join(sql)).strip().replace("( ", "("))
                    if rm:
                        regular_hits.append((n, int(m.group(1)), int(rm.group(1)), int(rm.group(2)), int(rm.group(3))))
                m = LOG_ANYDEL.search(line)
                if m:  # the whole statement: the rest of this line plus a multi-line logged_query's continuation lines
                    rows, sql = int(m.group(1) or m.group(2)), [m.group(3) or ""]
                    for nxt in lines[n:]:
                        if LOG_TS.match(nxt):
                            break
                        sql.append(nxt)
                    sql = re.sub(r"\s+", " ", " ".join(sql)).strip()
                    im, dm = SQL_IDDEL.match(sql), re.match(r'DELETE FROM "?(\w+)"?', sql)
                    if im:  # keyed by table: resolved against the model's table (or its successor's) in gone()
                        self.log_lines += 1
                        for i in im.group(2).split(","):
                            if i.strip():
                                self.removed.setdefault(("table:" + im.group(1), int(i)), f"upgrade.log:{n}")
                                self.where[("table:" + im.group(1), int(i))] = stage
                        self._stage_del(stage, im.group(1), n, ids=im.group(2))
                    elif dm:
                        self.pred.setdefault(dm.group(1), []).append((n, rows, stage))
                        self._stage_del(stage, dm.group(1), n, rows=rows)
                    if m.group(1) and n < len(lines) and LOG_SPLIT.match(lines[n]):
                        self.split_rows += rows
                        self.split_line = self.split_line or n
                m = LOG_TRACKING_LOAD.match(line)
                if m and self.tracking_from is None:
                    self.tracking_from = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f")
                if self.start is None and LOG_TS.match(line):
                    self.start = datetime.datetime.strptime(LOG_TS.match(line).group(1), "%Y-%m-%d %H:%M:%S")
                m = LOG_UNLINK.search(line)
                if m:
                    self.log_lines += 1
                    for i in m.group(2).split(","):
                        if i.strip():
                            self.removed.setdefault((fam(m.group(1)), int(i)), f"upgrade.log:{n}")
                    self._stage_del(stage, model_table(m.group(1)), n, ids=m.group(2))
                m = LOG_XMLID.search(line)
                if m:
                    self.log_lines += 1
                    self.removed.setdefault((fam(m.group(2)), int(m.group(1))), f"upgrade.log:{n}")
        self.regular = regular_hits[0] if len(regular_hits) == 1 else None  # two inserts: ambiguous, explain nothing
        self.dropped, self.fates = set(), {}
        if analysis:
            p = os.path.join(analysis, "merged-module-xmlids-dropped.csv")
            if os.path.isfile(p):
                with open(p) as f:
                    self.dropped = {(r["model"], r["from"], r["name"]) for r in csv.DictReader(f)}
            p = os.path.join(analysis, "migration-manifest.json")
            if os.path.isfile(p):
                with open(p) as f:
                    self.fates = {k: v["fate"] for k, v in json.load(f).get("modules", {}).items()}
        self.own = {"src": self._owners(s), "dst": self._owners(d)}
        self.cr = {"src": s, "dst": d}
        self.ids, self.rows, self.fks, self.memo_gone, self.memo_new, self.tmodel = {}, {}, {}, {}, {}, {}
        self.refs = {}  # (side, family, id) -> (model, id) of the reference pair (res_model/res_id) the row hangs off, or None
        self.access_state = None  # see _access_state()
        self.u_state = None  # see _u_state()
        self.docs, self.doc_errors, self.doc_why, self.doc_used = removed_data or [], [], {}, {}
        self.doc_sets = {}  # doc path -> {set name: ids}, as computed for this database pair
        self._documented()

    def _stage_del(self, stage, table, n, ids="", rows=0):
        """a logged delete on TABLE during the migration stage STAGE ('<module> <script>'; '?' = none)"""
        if stage == "?":
            return
        e = self.staged.setdefault((stage.split()[0], table), {"ids": set(), "rows": 0, "line": n})
        e["ids"].update(int(i) for i in ids.split(",") if i.strip())
        e["rows"] += rows

    def _documented(self):
        """(table, id) -> reason, for gone source rows a removed_data.md documents AND its module's stage
        logged deleting: by id (the id is in the logged list), or by predicate, all of a table's
        candidates only if they are no more than the predicate DELETEs' logged row count"""
        cand = {}  # (module, table) -> {id: reason}
        for doc in self.docs:
            errs = list(doc.get("errors", []))
            sets = {}
            for name, spec in doc.get("sets", {}).items():
                try:
                    if "source_sql" in spec:
                        sets[name] = {r[0] for r in q(self.s, spec["source_sql"])}
                    elif "absent_on_target" in spec:
                        t = spec["absent_on_target"]
                        sets[name] = (self.table_ids("src", t) or set()) - (self.table_ids("dst", t) or set())
                    else:  # target ids: only additions: (never an explanation) may use it
                        t = spec["absent_on_source"]
                        sets[name] = (self.table_ids("dst", t) or set()) - (self.table_ids("src", t) or set())
                except psycopg2.Error as e:
                    self.s.connection.rollback()
                    errs.append(f"set {name}: {str(e).splitlines()[0]}")
            self.doc_sets[doc["path"]] = sets
            for e in doc.get("removed", []):
                table = e["table"]
                where, bad = removed_where(e["where"], sets)
                if bad:
                    errs.append(f"{table}: set(s) {bad} not defined or not computed")
                    continue
                if not self.table_ids("src", table):
                    continue  # table absent or empty on this source: nothing to document
                try:
                    ids = {r[0] for r in q(self.s, f'SELECT id FROM "{table}" WHERE ({where})')}
                except psycopg2.Error as x:
                    self.s.connection.rollback()
                    errs.append(f"{table}: {str(x).splitlines()[0]}")
                    continue
                gone = ids - (self.table_ids("dst", table) or set())
                for i in gone:
                    cand.setdefault((doc["module"], table), {}).setdefault(i, (e["reason"], doc["path"]))
            self.doc_errors += [f"{doc['path']}: {x}" for x in errs]
        for (module, table), ids in cand.items():
            log = self.staged.get((module, table))
            if not log:
                continue
            rest = set(ids) - log["ids"]
            ok = (set(ids) & log["ids"]) | (rest if len(rest) <= log["rows"] else set())
            for i in ok:
                reason, path = ids[i]
                self.doc_why[(table, i)] = (f"{reason} ({path}; deleted in a {module} migration stage, "
                                            f"upgrade.log:{log['line']})", module)

    def table_ids(self, side, t):
        """ids of table T on SIDE (cached), or None without the table or an id column"""
        key = (side, t)
        if key not in self.ids:
            self.ids[key] = ({r[0] for r in q(self.cr[side], f'SELECT id FROM "{t}"')}
                             if table_exists(self.cr[side], t) and "id" in columns(self.cr[side], t) else None)
        return self.ids[key]

    @staticmethod
    def _owners(cr):
        """(family, id) -> [(module, xmlid name, noupdate, model)] for installed modules only
        (__export__/__import__ and uninstalled modules do not make a row module data)."""
        out = {}
        if not table_exists(cr, "ir_model_data") or not table_exists(cr, "ir_module_module"):
            return out
        for model, rid, module, name, noupd in q(
                cr, "SELECT d.model, d.res_id, d.module, d.name, coalesce(d.noupdate, false) FROM ir_model_data d "
                    "JOIN ir_module_module m ON m.name = d.module AND m.state = 'installed' WHERE d.res_id IS NOT NULL"):
            out.setdefault((fam(model), rid), []).append((module, name, noupd, model))
        return out

    def owner(self, side, model, rid):
        o = self.own[side].get((fam(model), rid))
        if o and model in ACTION_SUBTYPES:
            # the subtypes share one id space but each has its own table and primary key: an xmlid of another subtype
            # names another row, so it owns none of this one (a window action's xmlid explained a planted server
            # action of its id
            o = [x for x in o if x[3] == model or x[3] not in ACTION_SUBTYPES] or None
        return o

    def module_of(self, model, rid):
        """the owning module named in a FAIL line (source xmlid), with its manifest fate"""
        o = self.owner("src", model, rid)
        if not o:
            return "no owner"
        return f"{o[0][0]} ({self.fates.get(o[0][0], 'not in a manifest')})"

    def tab(self, side, model):
        """the table of MODEL's id space on SIDE: the probe's _table for it (custom _table included), else the core name.
        The ir.actions family stays on ir_actions: its subtype tables hold only their own ids (model_table)"""
        if fam(model) == "ir.actions":
            return model_table(model)
        return self.tables[0 if side == "src" else 1].get(model) or model_table(model)

    def alive(self, side, model, rid):
        ids = self.table_ids(side, self.tab(side, model))
        return ids is not None and rid in ids

    def _fks(self, side, table):
        """ON DELETE CASCADE single-column foreign keys of TABLE -> [(column, parent table)]"""
        key = (side, table)
        if key not in self.fks:
            self.fks[key] = q(self.cr[side], """
                SELECT a.attname, cf.relname FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
                  JOIN pg_class cf ON cf.oid = c.confrelid
                  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                 WHERE c.contype = 'f' AND c.confdeltype = 'c' AND array_length(c.conkey, 1) = 1
                   AND t.relname = %s AND cf.relname <> t.relname""", (table,))
        return self.fks[key]

    def prefetch(self, side, model, ids):
        """create_date, author and parents [(model, id)] of IDS on SIDE, one query per table"""
        table, cr = self.tab(side, model), self.cr[side]
        want = [i for i in ids if (side, fam(model), i) not in self.rows]
        if not want:
            return
        have = columns(cr, table) if table_exists(cr, table) else set()
        if side not in self.tmodel:
            self.tmodel[side] = ({r[0].replace(".", "_"): r[0] for r in q(cr, "SELECT model FROM ir_model")}
                                 if table_exists(cr, "ir_model") else {})
        tmodel = self.tmodel[side]
        fks = [(c, p) for c, p in self._fks(side, table) if c in have]
        pair = REF_PAIRS.get(model)
        pair = pair if pair and set(pair) <= have else None
        cols = ["id", "create_date" if "create_date" in have else "NULL",
                "author_id" if "author_id" in have else "NULL"]
        cols += list(pair or ()) + [f'"{c}"' for c, _ in fks]
        found, refs = {}, {}
        if "id" in have:
            for r in q(cr, f'SELECT {", ".join(cols)} FROM "{table}" WHERE id = ANY(%s)', (want,)):
                parents = []
                if pair and r[3] and r[4]:
                    parents.append((r[3], r[4]))
                    refs[r[0]] = (r[3], r[4])
                for (c, ptable), v in zip(fks, r[3 + (2 if pair else 0):]):
                    pm = tmodel.get(ptable) or ("ir.actions.actions" if ptable.startswith("ir_act") else None)
                    if v and pm:
                        parents.append((pm, v))
                found[r[0]] = (r[1], r[2], parents)
        for i in want:
            self.rows[(side, fam(model), i)] = found.get(i, (None, None, []))
            self.refs[(side, fam(model), i)] = refs.get(i)

    def gone(self, model, rid, depth=0):
        """reason a source id may be absent on the target, or None"""
        key = (fam(model), rid)
        if key in self.memo_gone:
            return self.memo_gone[key]
        self.memo_gone[key] = None  # cycle guard
        why = None
        if self.renames.get(model) == "-":
            why = f"model {model} removed in 20 (model_renames.tsv)"
        succ = self.renames.get(model)  # a 1:1 renamed model is deleted from under its successor's name
        logged = [k for k in (key, ("table:" + model_table(model), rid)) +
                  (((fam(succ), rid), ("table:" + model_table(succ), rid)) if succ and succ != "-" else ())
                  if k in self.removed]
        for module, name, _noupd, xmodel in self.owner("src", model, rid) or ():
            if logged:
                why = f"{module} data deleted by -u ({self.removed[logged[0]]})"
            elif (xmodel, module, name) in self.dropped:
                why = f"{module}.{name} dropped by the upgrade (merged-module-xmlids-dropped.csv)"
            if why:
                break
        if why is None and (model_table(model), rid) in self.doc_why:
            why, module = self.doc_why[(model_table(model), rid)]
            self.doc_used[f"{model}:{rid}"] = (model_table(model), module)
        if why is None and depth < 5:
            self.prefetch("src", model, [rid])
            for pm, pid in self.rows[("src", fam(model), rid)][2]:
                succ = self.renames.get(pm)  # a 1:1 renamed parent keeps its id at the successor
                tm = succ if succ and succ != "-" and not table_exists(self.d, model_table(pm)) else pm
                if self.alive("dst", tm, pid):
                    continue
                pw = self.gone(pm, pid, depth + 1)
                if pw:
                    why = f"its {pm} {pid} is gone: {pw}"
                    break
        self.memo_gone[key] = why
        return why

    def deleted_by(self, model, rid):
        """for a FAIL line: which -u stage deleted an unexplained gone id (by id, or a predicate DELETE
        on its table), or None. Names the owner; never explains."""
        for k in (("table:" + model_table(model), rid), (fam(model), rid)):
            if k in self.removed:
                return f"{self.where.get(k, 'an ORM unlink')} ({self.removed[k]})"
        p = self.pred.get(model_table(model))
        if p:
            n, rows, stage = p[0]
            return f"{stage} predicate DELETE (upgrade.log:{n}, {rows} rows)"
        return None

    def split_copy(self, rid):
        """payment 20.0.2.0 pre-migration splits a method offered by several providers: the other
        providers get a copy with a new id and the source row's create_date (removed_data.md: additions).
        A new payment.method is such a copy only if the log shows that INSERT, the copy equals a source
        method K that is kept on the target (code, name, sequence, create/write dates), and the copy's
        provider was linked to K on the source. Never more copies than the log's row count."""
        if rid in self.split_of:
            return self.split_of[rid]
        self.split_of[rid] = None
        if not self.split_rows or len([v for v in self.split_of.values() if v]) >= self.split_rows:
            return None
        if not table_exists(self.s, "payment_method_payment_provider_rel"):
            return None
        r = q(self.d, "SELECT code, name::text, sequence, create_date, write_date, provider_id FROM payment_method "
                      "WHERE id = %s", (rid,))
        if not r:
            return None
        code, name, seq, cdate, wdate, prov = r[0]
        for (k,) in q(self.s, """SELECT pm.id FROM payment_method pm
                JOIN payment_method_payment_provider_rel r ON r.payment_method_id = pm.id AND r.payment_provider_id = %s
               WHERE pm.code = %s AND pm.name::text = %s AND pm.sequence IS NOT DISTINCT FROM %s
                 AND pm.create_date = %s AND pm.write_date IS NOT DISTINCT FROM %s ORDER BY pm.id""",
                      (prov, code, name, seq, cdate, wdate)):
            if self.alive("dst", "payment.method", k):
                self.split_of[rid] = (k, f"split copy of kept payment.method {k} for payment.provider {prov} "
                                         f"(payment 20.0.2.0 pre-migration, upgrade.log:{self.split_line}; removed_data.md)")
                return self.split_of[rid]
        return None

    def _access_inputs(self):
        """the source rows base 20.0 end-migration ir_access() reads: ([(name, model, gid, perms, manual)] active
        ir.model.access, [(name, model, gid, perms, domain)] one per (custom active ir.rule, group); no group is None,
        the group relations of the source and of the target as {gid: groups it implies, itself included}
        custom_record() is `id NOT IN (xmlids of other modules)`, so one NULL res_id there makes it NULL: every ACL
        is manual and every rule is left out; the NULL is kept here (no `res_id IS NOT NULL`)."""
        mods = ", ".join(f"'{m}'" for m in CUSTOM_XMLID_MODULES)
        perm = lambda r: "".join(c for c, v in zip("crud", r) if v)

        def real(model):  # ids with an xmlid of a module outside CUSTOM_XMLID_MODULES, and whether one res_id is NULL
            rows = q(self.s, f"SELECT res_id FROM ir_model_data WHERE model = %s AND module NOT IN ({mods})", (model,))
            return {r[0] for r in rows if r[0] is not None}, any(r[0] is None for r in rows)
        acl_real, _ = real("ir.model.access")
        rule_real, rule_null = real("ir.rule")
        acls = [(r[0], r[1], r[2], perm(r[3:7]), r[7] not in acl_real) for r in q(self.s, """
                SELECT a.name, m.model, a.group_id, a.perm_create, a.perm_read, a.perm_write, a.perm_unlink, a.id
                  FROM ir_model_access a JOIN ir_model m ON m.id = a.model_id WHERE a.active ORDER BY a.id""")]
        rules = []
        if not rule_null:
            for rid, model, name, dom, gid, p in [(r[0], r[1], r[2], r[3], r[4], perm(r[5:9])) for r in q(self.s, """
                    SELECT r.id, m.model, COALESCE(r.name, 'ir.rule,' || r.id), r.domain_force, g.group_id,
                           r.perm_create, r.perm_read, r.perm_write, r.perm_unlink
                      FROM ir_rule r JOIN ir_model m ON m.id = r.model_id
                      LEFT JOIN rule_group_rel g ON g.rule_group_id = r.id
                     WHERE r.active AND (r.perm_create OR r.perm_read OR r.perm_write OR r.perm_unlink)
                     ORDER BY r.id, g.group_id""")]:
                if rid not in rule_real:
                    rules.append((name, model, gid, p, dom))

        def implied(cr):
            direct = collections.defaultdict(set)
            if table_exists(cr, "res_groups_implied_rel"):
                for gid, hid in q(cr, "SELECT gid, hid FROM res_groups_implied_rel"):
                    direct[gid].add(hid)
            out = {}
            for g in list(direct):
                seen, todo = {g}, [g]
                while todo:
                    for h in direct.get(todo.pop(), ()):
                        if h not in seen:
                            seen.add(h)
                            todo.append(h)
                out[g] = seen
            return out
        return acls, rules, implied(self.s), implied(self.d)

    def _access_expected(self):
        """what ir_access() makes from the source data, as the variants it cannot pin down from the data: the group
        relations as the source has them or as the target ends up with them, and the rules applied one by one in an
        order that lets a key a rule made serve a later rule or not. -> [{(gid, model, domain): (ops, slots)}]"""
        acls, rules, src_rel, dst_rel = self._access_inputs()
        everyone = q(self.d, "SELECT res_id FROM ir_model_data WHERE model = 'res.groups' AND module = 'base' "
                             "AND name = 'group_everyone'")
        everyone = everyone[0][0] if len(everyone) == 1 else None
        variants = []
        for rel in (src_rel, dst_rel):
            for widest in (False, True):
                v = simulate_ir_access(acls, rules, rel, everyone, widest)
                if v not in variants:
                    variants.append(v)
        return variants

    @staticmethod
    def _origin_names(text, known, cap=20000):
        """every way the origin list TEXT of a 'Migrated from v19 (...)' name splits into distinct names of KNOWN (a name
        may itself contain ', '), as frozensets; [] when none does. Memoized, and cut off after CAP steps (no split)"""
        tokens = text.split(", ")
        n, memo, steps, out = len(tokens), {}, [0], []

        def ok(i):  # the suffix from token i splits into known names (ignoring that a name may not repeat)
            if i == n:
                return True
            if i not in memo:
                memo[i] = False
                memo[i] = any(", ".join(tokens[i:j]) in known and ok(j) for j in range(i + 1, n + 1))
            return memo[i]

        def walk(i, used):
            steps[0] += 1
            if steps[0] > cap:
                return
            if i == n:
                out.append(frozenset(used))
                return
            for j in range(i + 1, n + 1):
                name = ", ".join(tokens[i:j])
                if name in known and name not in used and ok(j):
                    walk(j, used | {name})
        if ok(0):
            walk(0, frozenset())
        return out

    @staticmethod
    def _access_name_ok(name, slots):
        """NAME is 'Migrated from v19 (ORIGINS)' and ORIGINS is what ir_access() lists for these operation SLOTS: the
        names of every rule that gave the domain, and per operation one ACL (or propagating) origin that last wrote the key"""
        m = MIGRATED_ACCESS.match(name or "")
        if not m:
            return False
        rules = frozenset().union(*(r for _, r in slots.values()))
        known = rules.union(*(c for c, _ in slots.values()))
        for origins in Explain._origin_names(m.group(1), known):
            pools = [sorted(c & origins) for c, _ in slots.values()]
            if all(pools) and any(rules | set(pick) == origins for pick in itertools.product(*pools)):
                return True
        return False

    def _access_state(self):
        """compare the owner-less target ir.access rows with what ir_access() makes from the source data:
        -> None when this database pair has no ir.access / 19 access tables, else
        (expected row count, {ir.access id: reason} explained, [missing expected row texts], [unmatched row texts]).
        The target's rows must equal ONE variant of _access_expected() exactly (group, model, domain, operations and
        origin names; one row per key): the variant with the fewest differences is the one reported"""
        if self.access_state is not None:
            return self.access_state or None
        self.access_state = False
        if (not all(table_exists(self.s, t) for t in ("ir_model_access", "ir_rule", "rule_group_rel"))
                or not table_exists(self.d, "ir_access") or "operation" not in columns(self.d, "ir_access")):
            return None
        # ir_access() creates every row active (inactive only when its create fails, and then it is no access):
        # an inactive row is never one it makes
        rows = [r[:6] + (("",) if r[6] else ("x",)) for r in q(self.d, """SELECT a.id, a.name, m.model, a.group_id,
                    a.domain, a.operation, a.active FROM ir_access a JOIN ir_model m ON m.id = a.model_id ORDER BY a.id""")
                if not self.owner("dst", "ir.access", r[0])]
        best = None
        for variant in self._access_expected():
            seen, matched, extra = {}, {}, []
            for aid, name, model, gid, dom, op, off in rows:
                key = (gid, model, dom)
                exp = variant.get(key)
                if exp and not off and key not in seen and (op or "") == exp[0] and self._access_name_ok(name, exp[1]):
                    seen[key] = aid
                    matched[aid] = f"{model}[{op}] group {gid} domain {dom}"
                else:
                    extra.append(f"ir.access:{aid} {name!r} {model}[{op}] group {gid} domain {dom}")
            missing = [f"{m}[{exp[0]}] group {g} domain {dom}" for (g, m, dom), exp in variant.items() if (g, m, dom) not in seen]
            if best is None or len(missing) + len(extra) < len(best[1]) + len(best[2]):
                best = (len(variant), missing, extra, matched)
        n, missing, extra, matched = best
        why = {aid: (f"migrated by base end-migration from custom 19 access on {desc.split('[')[0]} "
                     f"(ir_access() of the source, upgrade.log:{self.base_end})") for aid, desc in matched.items()
               } if self.base_end is not None else {}
        self.access_state = (n, why, missing, extra)
        return self.access_state

    def migrated_access(self, rid):
        """why the owner-less target ir.access row RID may exist: base 20.0 end-migration made it. The log shows that
        stage, and the row is one ir_access() makes from the source data (see _access_state), by group, model, domain,
        operations and origin names. Its group_id and model_id are references, never an owner."""
        st = self._access_state()
        return st[1].get(rid) if st else None

    # ---- the rows -u makes through a parent that is not a (res_model, res_id) pair.
    # Each class is derived from what -u created and compared exactly: a row it does not make stays unexplained, and a
    # row it makes that is absent is a line of its own (check_u_children). A cascade foreign key is still no owner.
    def _u_state(self):
        """-> {"why": {(model, id): reason}, "lines": [(label, rows expected, [missing], [surplus keys])]}, computed once"""
        if self.u_state is None:
            self.u_state = {"why": {}, "lines": []}
            for fn in (self._u_tracking, self._u_variants, self._u_attendances, self._u_calendars):
                fn(self.u_state)
        return self.u_state

    def _u_why(self, model, rid):
        return self._u_state()["why"].get((model, rid))

    def _new_rows(self, table, cols):
        """[(id, *COLS)] of the rows of TABLE on the target whose id the source lacks (a column the table lacks reads None)"""
        if not table_exists(self.d, table):
            return []
        have = columns(self.d, table)
        old = self.table_ids("src", table) or set()
        sel = ", ".join(f'"{c}"' if c in have else "NULL" for c in cols)
        return [r for r in q(self.d, f'SELECT id, {sel} FROM "{table}" ORDER BY id') if r[0] not in old]

    def _in_u(self, created):
        return self.start is not None and created is not None and created >= self.start

    def _u_templates(self):
        """product.template ids -u created: a module's xmlid on a row the source lacks, made after -u started"""
        return [r[0] for r in self._new_rows("product_template", ["create_date"])
                if self._in_u(r[1]) and self.owner("dst", "product.template", r[0])]

    def _fmeta(self, model, name):
        """(ttype, stored, translated, related, relation) of the target's field, or None"""
        key = ("fmeta", model, name)
        if key not in self.ids:
            r = q(self.d, "SELECT ttype, store, COALESCE(translate, '') <> '', related, relation FROM ir_model_fields "
                          "WHERE model = %s AND name = %s", (model, name))
            self.ids[key] = r[0] if r else None
        return self.ids[key]

    @staticmethod
    def _norm(ttype, v):
        if ttype == "boolean":
            return bool(v)
        if ttype == "integer":
            return int(v or 0)
        if ttype in ("float", "monetary"):
            return round(float(v or 0), 6)
        return v or None

    def _fval(self, side, model, rid, name, depth=0):
        """the normalized value of field NAME of record RID on SIDE (empty is None; bool, int, float, str, a many2one's
        id, a selection's key, a translated char's en_US text). A field the table lacks is empty; a non-stored related
        field is followed through stored many2one hops. KeyError: a field this cannot read."""
        meta = self._fmeta(model, name)
        if meta is None or meta[0] not in TRACKED_COLS or depth > 3:
            raise KeyError(f"{model}.{name}")
        ttype, stored, translated, related, _rel = meta
        cr = self.cr[side]
        table = self.tab(side, model)
        if related and not stored:
            hop, _, rest = related.partition(".")
            hmeta = self._fmeta(model, hop) if rest else None
            if not hmeta or hmeta[0] != "many2one" or not hmeta[1]:
                raise KeyError(f"{model}.{name}")
            if hop not in columns(cr, table):
                return None
            row = q(cr, f'SELECT "{hop}" FROM "{table}" WHERE id = %s', (rid,))
            return self._fval(side, hmeta[4], row[0][0], rest, depth + 1) if row and row[0][0] else None
        if not stored:
            raise KeyError(f"{model}.{name}")
        v = None
        if name in columns(cr, table):
            row = q(cr, f'SELECT "{name}"{"->>%s" if translated else ""} FROM "{table}" WHERE id = %s',
                    (("en_US",) if translated else ()) + (rid,))
            v = row[0][0] if row else None
        return self._norm(ttype, v)

    def _u_tracking(self, st):
        """mail.tracking.value. -u's ORM writes of module data post one tracking message per write, with one value per
        tracked field the write changed. A new value is made by -u when
          - its message is new, a tracking message made after -u started and explained as a message about a module
            record, and its field is a tracked field of that record's model that this can read;
          - for one record and field the values chain in id order: one value per message, old differs from new, each
            old is the previous new; the first old is the source's value (empty for a field the source lacks) when the
            record exists on the source; the last new is the target's value, or, for a field neutralize-copy.sql resets
            after -u (NEUTRALIZED), the reset value.
        Absent rows: a new tracking message with no value; a tracked field of a record -u posted a tracking message for
        that differs between source and target, with no value. A record -u itself created has no source value to
        differ from. A tracked field that -u changed through SQL alone, on a record it also wrote through the ORM,
        shows as absent: it fails closed."""
        if not all(table_exists(self.d, t) for t in ("mail_tracking_value", "mail_message", "ir_model_fields")):
            return
        sufs = ("char", "text", "integer", "float")
        rows = self._new_rows("mail_tracking_value", ["mail_message_id", "field_id", "create_date"]
                              + [f"{p}_value_{c}" for p in ("old", "new") for c in sufs])
        msgs = {r[0]: r[1:] for r in self._new_rows("mail_message", ["model", "res_id", "message_type", "create_date"])}
        fields = {r[0]: r[1:] for r in q(self.d, "SELECT id, model, name, ttype, tracking IS NOT NULL FROM ir_model_fields")}
        tracked_fields = collections.defaultdict(list)  # model -> the tracked fields whose values this can read
        for fm, fname, ttype, tracked in fields.values():
            if tracked and ttype in TRACKED_COLS:
                tracked_fields[fm].append(fname)
        tracking_msgs = {m for m, v in msgs.items() if v[2] == "tracking" and self._in_u(v[3])}
        # a message made before mail_tracking loaded cannot carry a value (the field is not accepted yet): no value is expected
        # for it and one there is no write of -u's; a message made after must carry one
        early = {m for m in tracking_msgs if self.tracking_from is not None and msgs[m][3] < self.tracking_from}
        surplus, why, bad = [], {}, set()
        by = collections.defaultdict(list)  # (model, res_id, field) -> [(id, message, old values, new values, ttype)]
        for r in rows:
            f, m = fields.get(r[2]), msgs.get(r[1])
            if (not f or not m or r[1] not in tracking_msgs or r[1] in early or not self._in_u(r[3]) or f[2] not in TRACKED_COLS or not f[3]
                    or f[0] != m[0] or not m[1] or not self.new("mail.message", r[1])):
                surplus.append(r[0])
                continue
            by[(m[0], m[1], f[1])].append((r[0], r[1], dict(zip(sufs, r[4:8])), dict(zip(sufs, r[8:12])), f[2]))
        for (model, res, fname), chain in by.items():
            ttype = chain[0][4]
            col = TRACKED_COLS[ttype]
            try:
                shown = lambda v: v  # noqa: E731
                if ttype == "selection":  # the value tracked is its label in the 20.0 selection (the key when it has none)
                    labels = {r[1]: r[0] for r in q(self.d, """SELECT s.name->>'en_US', s.value FROM ir_model_fields_selection s
                              JOIN ir_model_fields f ON f.id = s.field_id WHERE f.model = %s AND f.name = %s""", (model, fname))}
                    shown = lambda v: labels.get(v, v) if v is not None else None  # noqa: E731
                norm = lambda v: self._norm(ttype, v)  # noqa: E731
                alive = self.alive("src", model, res)
                prev = shown(self._fval("src", model, res, fname)) if alive else None
                ok = len({c[1] for c in chain}) == len(chain)
                for k, (tid, mid, old, new, _t) in enumerate(chain):
                    o, n = norm(old[col]), norm(new[col])
                    # a boolean is tracked as 0 or 1: any other integer is no value -u wrote
                    ok = ok and (ttype != "boolean" or (old[col] in (None, 0, 1) and new[col] in (None, 0, 1)))
                    ok = ok and o != n and (o == prev if k or alive else True)
                    prev = n
                end = shown(self._fval("dst", model, res, fname))
                reset = shown(NEUTRALIZED[(model, fname)]) if (model, fname) in NEUTRALIZED else prev
                ok = ok and (prev == end or end == reset)
            except KeyError:
                ok = False
            for c in chain:
                if ok:
                    why[("mail.tracking.value", c[0])] = (f"tracked write by -u on {model} {res}: {fname} "
                                                          f"(chain from the source value to the target value)")
                else:
                    bad.add(c[0])
        missing = [f"mail.tracking.value:missing:message {m} has no value" for m in sorted(tracking_msgs - early)
                   if not any(c[1] == m for ch in by.values() for c in ch)]
        # a record whose -u tracking messages all predate mail_tracking can carry no value for any write: none is expected
        for model, res in sorted({(msgs[m][0], msgs[m][1]) for m in tracking_msgs - early if self.new("mail.message", m)}):
            if not self.alive("src", model, res):
                continue
            for fname in tracked_fields.get(model, ()):
                if (model, res, fname) in by or (model, fname) in NEUTRALIZED:
                    continue
                try:
                    if self._fval("src", model, res, fname) != self._fval("dst", model, res, fname):
                        missing.append(f"mail.tracking.value:missing:{model} {res} {fname} changed without a tracked write")
                except KeyError:
                    pass
        st["why"].update(why)
        st["lines"].append(("mail.tracking.value", len(why) + len(missing),
                            missing, [f"mail.tracking.value:{i}" for i in sorted(set(surplus) | bad)]))

    @staticmethod
    def _multiset_diff(actual, expected):
        """(actual items matched, actual items unmatched, expected items unmatched) of two lists of hashables"""
        left, matched, extra = collections.Counter(expected), [], []
        for a in actual:
            if left[a] > 0:
                left[a] -= 1
                matched.append(a)
            else:
                extra.append(a)
        return matched, extra, list(left.elements())

    def _u_variants(self, st):
        """product.product, product.image and the image files, for the product.template rows -u created.
        - variants: one per combination of the active values of the template's create_variant='always' attribute lines
          (a template with none has one variant with an empty combination; one with a dynamic line has none);
        - files (image.mixin, the fixed rendition set IMAGE_FIELDS): a template whose xmlid has a rendition pin holds
          exactly one file per rendition, with the pinned sha1; a template with image files and no pin (or pins of
          another image, or unreadable pins) FAILs, since nothing but the target could vouch for its files;
        - extra image (website_sale `_set_extra_image_from_main_image`, on a template written with an image_1920): when
          website_sale is installed and the template is pinned, exactly one product.image named like the template,
          sequence -1, made by -u, with one file per rendition holding the pinned sha1 (not the template's: the same wrong
          rendition on both owners would agree).
        Pins of another image, or unreadable pins, FAIL even on a target without product_product."""
        pins, bad_pins = RENDITION_PINS, None
        if pins is not None and (not isinstance(pins, dict) or not isinstance(pins.get("templates"), dict)):
            bad_pins = f"rendition pins unreadable: {pins.get('error') if isinstance(pins, dict) else repr(pins)}"
        elif pins is not None and pins.get("image") != TARGET_IMAGE:
            bad_pins = f"rendition pins are for image {pins.get('image')}, not the target image {TARGET_IMAGE}"
        if not table_exists(self.d, "product_product"):
            if bad_pins:
                st["lines"].append(("product.product, product.image and the image files", 0,
                                    [f"ir.attachment:missing:{bad_pins}"], []))
            return
        templates = self._u_templates()
        why, missing, surplus, expected = {}, [], [], 0
        have = {t: table_exists(self.d, t) for t in ("product_template_attribute_line", "product_template_attribute_value")}
        variants = collections.defaultdict(list)
        for r in self._new_rows("product_product", ["product_tmpl_id", "combination_indices", "create_date"]):
            variants[r[1]].append(r)
        for tid in templates:
            combos = []
            if all(have.values()):
                lcols = columns(self.d, "product_template_attribute_line")
                lines = q(self.d, f"""SELECT l.id FROM product_template_attribute_line l JOIN product_attribute a ON a.id = l.attribute_id
                     WHERE l.product_tmpl_id = %s AND a.create_variant = 'always'{' AND l.active' if 'active' in lcols else ''}
                     ORDER BY l.id""", (tid,))
                combos = [[r[0] for r in q(self.d, "SELECT id FROM product_template_attribute_value WHERE attribute_line_id = %s "
                                                   "AND ptav_active", (line[0],))] for line in lines]
                # 20.0 _create_variant_ids: a template with a dynamic attribute line (one with values) gets no variant at
                # all, not the product of its other lines
                dynamic = q(self.d, f"""SELECT 1 FROM product_template_attribute_line l JOIN product_attribute a ON a.id = l.attribute_id
                     WHERE l.product_tmpl_id = %s AND a.create_variant = 'dynamic'{' AND l.active' if 'active' in lcols else ''}
                     AND EXISTS (SELECT 1 FROM product_template_attribute_value v WHERE v.attribute_line_id = l.id)""", (tid,))
                combos = [[]] if dynamic else combos
            want = [",".join(str(i) for i in sorted(c)) for c in itertools.product(*combos)]
            expected += len(want)
            got = [r for r in variants.pop(tid, []) if self._in_u(r[3])]
            ok, _x, absent = self._multiset_diff([r[2] or "" for r in got], want)
            pool = list(got)
            for comb in ok:
                r = next(r for r in pool if (r[2] or "") == comb)
                pool.remove(r)
                why[("product.product", r[0])] = f"variant {comb or '(no attribute)'} of product.template {tid} made by -u"
            surplus += [f"product.product:{r[0]}" for r in pool]
            missing += [f"product.product:missing:template {tid} variant {c or '(no attribute)'}" for c in absent]
        surplus += [f"product.product:{r[0]}" for rs in variants.values() for r in rs]
        # the extra image and its files
        images = collections.defaultdict(list)
        for r in self._new_rows("product_image", ["product_tmpl_id", "name", "sequence", "create_date"]):
            images[r[1]].append(r)
        files = collections.defaultdict(list)
        for r in self._new_rows("ir_attachment", ["res_model", "res_id", "res_field", "checksum", "create_date"]):
            if r[1] == "product.image":
                files[r[2]].append(r)
        site = q(self.d, "SELECT 1 FROM ir_module_module WHERE name = 'website_sale' AND state = 'installed'") \
            if table_exists(self.d, "ir_module_module") else []
        if bad_pins:
            missing.append(f"ir.attachment:missing:{bad_pins}")
        for tid in templates:
            main = collections.defaultdict(list)
            for r in q(self.d, "SELECT res_field, checksum FROM ir_attachment WHERE res_model = 'product.template' "
                               "AND res_id = %s AND res_field LIKE 'image\\_%%'", (tid,)) if table_exists(self.d, "ir_attachment") else []:
                main[r[0]].append(r[1])
            tags = [f"{o[0]}.{o[1]}" for o in self.owner("dst", "product.template", tid) or []]
            tag = next((t for t in tags if pins and not bad_pins and t in pins["templates"]), tags[0] if tags else None)
            pin = None if bad_pins or pins is None else pins["templates"].get(tag)
            if pin is None:
                if main and not bad_pins:
                    missing.append(f"ir.attachment:missing:{tag} template {tid} has image files and no rendition pin")
                continue
            expected += len(IMAGE_FIELDS)
            missing += [f"ir.attachment:missing:{tag} template {tid} {f}" for f in IMAGE_FIELDS if main.get(f) != [pin.get(f)]]
            if not (site and table_exists(self.d, "product_image")):
                continue
            nm = q(self.d, "SELECT name FROM product_template WHERE id = %s", (tid,))[0][0]
            nm = nm.get("en_US") if isinstance(nm, dict) else nm
            expected += 1 + len(IMAGE_FIELDS)
            hit = [r for r in images.get(tid, []) if r[2] == nm and r[3] == -1 and self._in_u(r[4])]
            if len(hit) != 1:
                missing += [f"product.image:missing:template {tid} extra image {nm!r}"] if not hit else []
                surplus += [f"product.image:{r[0]}" for r in images.pop(tid, [])]
                continue
            img = hit[0][0]
            why[("product.image", img)] = f"extra image of product.template {tid} (website_sale) made by -u"
            surplus += [f"product.image:{r[0]}" for r in images.pop(tid) if r[0] != img]
            want = {f: pin.get(f) for f in IMAGE_FIELDS}
            for r in [r for r in files.pop(img, []) if self._in_u(r[5])]:
                if r[3] in want and want[r[3]] and r[4] == want[r[3]]:
                    del want[r[3]]
                    why[("ir.attachment", r[0])] = f"{r[3]} file of the extra image {img} of {tag}, the pinned sha1"
                else:
                    surplus.append(f"ir.attachment:{r[0]}")
            missing += [f"ir.attachment:missing:product.image {img} {f}" for f in want]
        surplus += [f"product.image:{r[0]}" for rs in images.values() for r in rs]
        surplus += [f"ir.attachment:{r[0]}" for rs in files.values() for r in rs]
        st["why"].update(why)
        st["lines"].append(("product.product, product.image and the image files", expected, missing, surplus))

    def _u_attendances(self, st):
        """resource.calendar.attendance rows of the resource.calendar rows -u created: the rows that calendar's data
        record declares, pinned by its xmlid in U_CALENDAR_DATA (the verifier runs in the 19.0 image and cannot read the
        20.0 data files); the attendances of any other new calendar, or any other new attendance, are unexplained"""
        if not table_exists(self.d, "resource_calendar_attendance"):
            return
        have = columns(self.d, "resource_calendar_attendance")
        cols = ["calendar_id", "dayofweek", "hour_from", "hour_to", "duration_hours", "create_date", "day_period", "date"]
        att = collections.defaultdict(list)
        for r in self._new_rows("resource_calendar_attendance", cols):
            att[r[1]].append(r)
        why, missing, expected, loaded = {}, [], 0, set()

        def period(a, b, dur):  # 20.0 resource.calendar.attendance _compute_day_period, the pinned calendars' 8 hours per day
            if dur is not None and dur > 0.75 * 8:
                return "full_day"
            return "afternoon" if a and b and (a > 12 or 12 - a <= b - 12) else "morning"
        for cid, created in [(r[0], r[1]) for r in self._new_rows("resource_calendar", ["create_date"])]:
            o = self.owner("dst", "resource.calendar", cid)
            pinned = U_CALENDAR_DATA.get((o[0][0], o[0][1])) if o else None
            if not pinned or not self._in_u(created):
                continue
            loaded.add((o[0][0], o[0][1]))
            want = [(str(d), float(a), float(b), None if dur is None or "duration_hours" not in have else float(dur),
                     period(a, b, dur) if "day_period" in have else None, None) for d, a, b, dur in pinned]
            expected += len(want)
            pool = [r for r in att.pop(cid, []) if self._in_u(r[6])]
            key = lambda r: (str(r[2]), float(r[3]), float(r[4]), None if r[5] is None or "duration_hours" not in have else float(r[5]),  # noqa: E731
                             r[7], r[8])
            ok, _x, absent = self._multiset_diff([key(r) for r in pool], want)
            for k in ok:
                r = next(r for r in pool if key(r) == k)
                pool.remove(r)
                why[("resource.calendar.attendance", r[0])] = (f"attendance {k[0]} {k[1]}-{k[2]} of {o[0][0]}.{o[0][1]}, the calendar "
                                                              f"record -u loaded")
            att[cid] = pool
            missing += [f"resource.calendar.attendance:missing:calendar {cid} {k[0]} {k[1]}-{k[2]}" for k in absent]
        # a pinned calendar the source lacks, of a module installed on the target, is one -u loads: gone with its attendances
        # (the parent is no source id, so no count sees it) it is missing, and so are they
        for (mod, name), pinned in sorted(U_CALENDAR_DATA.items()):
            if (mod, name) in loaded or not self._installed("dst", mod) or self._installed("src", mod) is None:
                continue
            if q(self.s, "SELECT 1 FROM ir_model_data WHERE model = 'resource.calendar' AND module = %s AND name = %s", (mod, name)):
                continue
            expected += len(pinned)
            missing.append(f"resource.calendar.attendance:missing:{mod}.{name}, the calendar -u loads, and its {len(pinned)} attendances")
        st["why"].update(why)
        st["lines"].append(("resource.calendar.attendance", expected, missing,
                            [f"resource.calendar.attendance:{r[0]}" for rs in att.values() for r in rs]))

    def _installed(self, side, module):
        """True/False: MODULE is installed on SIDE; None: SIDE has no ir_module_module or ir_model_data to tell"""
        cr = self.cr[side]
        if not (table_exists(cr, "ir_module_module") and table_exists(cr, "ir_model_data")):
            return None
        return bool(q(cr, "SELECT 1 FROM ir_module_module WHERE name = %s AND state = 'installed'", (module,)))

    def _u_calendars(self, st):
        """calendar.calendar and calendar.user: calendar 20.0.1.1 post-migration calls res.users._generate_primary_calendar
        for the users `share = false` (active or not) that have no primary calendar, which makes, per user, one calendar
        named like the user (privacy: the user's source settings value when it is public, private or confidential, else the
        calendar.default_privacy parameter, public by default) and one calendar.user: the user, primary, owner, filter
        active and checked, named like the user; res.users.primary_calendar_id points at it. The source has no calendar
        table, so every `share = false` user of the target is eligible; a user whose `share` differs between the two
        sides makes the whole derivation untrustworthy, and every row stays unexplained."""
        if not (table_exists(self.d, "calendar_calendar") and table_exists(self.d, "calendar_user")):
            return
        cals = {r[0]: r[1:] for r in self._new_rows("calendar_calendar", ["name", "calendar_default_privacy", "create_date"])}
        cus = {r[0]: r[1:] for r in self._new_rows("calendar_user", ["calendar_id", "user_id", "is_primary", "access_role",
                                                                      "is_filter_active", "is_filter_checked", "name", "create_date"])}
        why, missing, expected = {}, [], 0
        share_d = {r[0]: r[1] for r in q(self.d, "SELECT id, share FROM res_users")}
        share_s = {r[0]: r[1] for r in q(self.s, "SELECT id, share FROM res_users")} if table_exists(self.s, "res_users") else {}
        moved = sorted(u for u, sh in share_s.items() if u in share_d and share_d[u] != sh)
        # calendar installed on the target, no calendar table on the source (19): the stage must run, so without it every
        # eligible user's calendar is missing instead of "0 expected"
        if self.cal_post is None and not moved and not table_exists(self.s, "calendar_calendar") and self._installed("dst", "calendar"):
            eligible = [u for u, sh in share_d.items() if not sh]
            expected += 2 * len(eligible)
            missing.append(f"calendar.calendar:missing:calendar 20.0.1.1 post-migration not in the log ({len(eligible)} users)")
        if self.cal_post is not None and not moved:
            names = {r[0]: r[1] for r in q(self.d, "SELECT u.id, p.name FROM res_users u "
                                                   "JOIN res_partner p ON p.id = u.partner_id")}
            param = q(self.d, "SELECT value FROM ir_config_parameter WHERE key = 'calendar.default_privacy'")
            default = param[0][0] if param and param[0][0] else "public"
            # the privacy the post-migration copies is the 19 settings value: read it from the source, where -u cannot have
            # changed it (the target's copy only when the source has none to read)
            sset = self.s if table_exists(self.s, "res_users_settings") and "calendar_default_privacy" in columns(
                self.s, "res_users_settings") else self.d
            settings = {r[0]: r[1] for r in q(sset, "SELECT user_id, calendar_default_privacy FROM res_users_settings")} \
                if table_exists(sset, "res_users_settings") and "calendar_default_privacy" in columns(sset, "res_users_settings") else {}
            primary = {r[0]: r[1] for r in q(self.d, "SELECT id, primary_calendar_id FROM res_users")} \
                if "primary_calendar_id" in columns(self.d, "res_users") else {}
            for uid in sorted(u for u, sh in share_d.items() if not sh):
                expected += 2
                privacy = settings.get(uid) if settings.get(uid) in ("public", "private", "confidential") else default
                found = [(c, v) for c, v in cus.items() if v[1] == uid and v[2]]
                cid = found[0][1][0] if len(found) == 1 else None
                good = (cid in cals and len([1 for v in cus.values() if v[0] == cid]) == 1 and self._in_u(cals[cid][2])
                        and self._in_u(found[0][1][7]) and cals[cid][:2] == (names.get(uid), privacy)
                        and found[0][1][3:7] == ("owner", True, True, names.get(uid))
                        and (not primary or primary.get(uid) == cid))
                if not good:
                    missing.append(f"calendar.calendar:missing:user {uid} primary calendar")
                    continue
                why[("calendar.calendar", cid)] = (f"primary calendar of internal user {uid}, made by calendar 20.0.1.1 "
                                                   f"post-migration (upgrade.log:{self.cal_post})")
                why[("calendar.user", found[0][0])] = f"owner entry of the primary calendar {cid} of user {uid} (calendar post-migration)"
        if moved:
            missing.append(f"calendar.calendar:missing:res.users.share differs between source and target for users {moved[:10]}")
        st["why"].update(why)
        st["lines"].append(("calendar.calendar and calendar.user", expected, missing,
                            [f"calendar.calendar:{c}" for c in cals if ("calendar.calendar", c) not in why]
                            + [f"calendar.user:{c}" for c in cus if ("calendar.user", c) not in why]))

    def _same_image(self, kept, aid):
        """target attachment AID has the res_field and checksum of an attachment of source payment.method KEPT"""
        r = q(self.d, "SELECT res_field, checksum FROM ir_attachment WHERE id = %s", (aid,))
        return bool(r) and bool(q(self.s, "SELECT 1 FROM ir_attachment WHERE res_model = 'payment.method' AND res_id = %s "
                                          "AND res_field IS NOT DISTINCT FROM %s AND checksum IS NOT DISTINCT FROM %s",
                                  (kept, r[0][0], r[0][1])))

    def new(self, model, rid, depth=0):
        """reason a target id that the source lacks may exist, or None"""
        key = (model if model in ACTION_SUBTYPES else fam(model), rid)  # a subtype row is its own (see owner)
        if key in self.memo_new:
            return self.memo_new[key]
        self.memo_new[key] = None
        self.prefetch("dst", model, [rid])
        created, author, parents = self.rows[("dst", fam(model), rid)]
        why = None
        if model == "payment.method" and self.split_copy(rid):
            why = self.split_copy(rid)[1]
        elif model == "ir.attachment":  # an image the split copied with its method: same field and checksum as K's
            for pm, pid in parents:
                sc = pm == "payment.method" and not self.alive("src", pm, pid) and self.split_copy(pid)
                if sc and self._same_image(sc[0], rid):
                    why = f"copied with split payment.method {pid} from kept payment.method {sc[0]}"
                    break
        if why is None and self.start is not None and created is not None and created >= self.start:
            o = self.owner("dst", model, rid)
            if o:
                why = f"{o[0][0]} data created by -u"
            elif model == "ir.access":
                why = self.migrated_access(rid)
            elif model in U_CHILD_MODELS or (model == "ir.attachment" and (self.refs.get(("dst", "ir.attachment", rid)) or ("",))[0] == "product.image"):
                why = self._u_why(model, rid)  # exact per-class derivation; no pair or cascade rule explains these
            elif depth < 5 and self.refs.get(("dst", fam(model), rid)):
                # a row hangs off module data only through its (res_model, res_id) pair: a cascade FK is no owner
                pm, pid = self.refs[("dst", fam(model), rid)]
                po = self.owner("dst", pm, pid)
                if po or (not self.alive("src", pm, pid) and self.new(pm, pid, depth + 1)):
                    why = f"created by -u on {(po[0][0] + ' record ') if po else 'new '}{pm} {pid}"
            if why is None and model == "mail.message" and author and self.owner("dst", "res.partner", author):
                why = f"written by -u, author {self.owner('dst', 'res.partner', author)[0][0]} partner {author}"
        self.memo_new[key] = why
        return why

    def new_tag(self, model, rid):
        """why a new id stayed unexplained, for the FAIL line"""
        created, author, parents = self.rows.get(("dst", fam(model), rid), (None, None, []))
        if self.start is None or created is None or created < self.start:
            return "not created by -u"
        return "on " + ", ".join(f"{pm} {pid}" for pm, pid in parents[:2]) + \
            (f" by partner {author}" if author else "") if parents else "no owner"

    def split(self, side, model, ids):
        """-> ({id: reason} explained, [ids] unexplained), for gone (side src) or new (side dst) ids"""
        self.prefetch(side, model, ids)
        fn = self.gone if side == "src" else self.new
        why = {i: fn(model, i) for i in ids}
        return {i: w for i, w in why.items() if w}, sorted(i for i, w in why.items() if not w)

    def summary(self, why):
        """{id: reason} -> 'N <reason kind>' groups, reasons cut at their evidence"""
        c = collections.Counter(re.sub(r"\(upgrade\.log:\d+\)", "(upgrade.log)", re.sub(r" \d+ is gone", " is gone", w))
                                for w in why.values())
        return "; ".join(f"{n} {w}" for w, n in c.most_common(4)) + (f"; +{len(c) - 4} more kinds" if len(c) > 4 else "")


YAML_FENCE = re.compile(r"^```ya?ml[ \t]*\n(.*?)^```", re.M | re.S)
SET_KINDS = ("source_sql", "absent_on_target", "absent_on_source")
SET_REF = re.compile(r"\b(NOT\s+)?IN\s+<?([A-Za-z_]\w*)>?(?![\w(])", re.I)


def read_removed_data(root):
    """every <module>/<version>/removed_data.md under ROOT (an OpenUpgrade scripts path) -> [doc].

    The first fenced yaml block holds `sets:` (name -> {source_sql: one id column, run on the source},
    {absent_on_target: table}: the source ids of that table absent on the target, or
    {absent_on_source: table}: the target ids of that table absent on the source), `removed:`
    [{table, where, reason}] (`where` a SQL predicate on the source row, may use `IN <SET>`; an
    absent_on_source set is target ids, so an entry naming one is an error), and optional `moved:` /
    `additions:` (read, never an explanation). A doc or entry that does not fit explains nothing;
    doc["errors"] names why."""
    docs = []
    for p in sorted(glob.glob(os.path.join(root or "", "*", "*", "removed_data.md"))):
        rel = os.path.relpath(p, root)
        module, version = rel.split(os.sep)[:2]
        doc = {"path": rel, "module": module, "version": version, "sets": {}, "removed": [], "errors": []}
        docs.append(doc)
        with open(p, errors="replace") as f:
            m = YAML_FENCE.search(f.read())
        try:
            import yaml
            data = yaml.safe_load(m.group(1)) if m else None
        except Exception as e:  # ImportError or a YAML error: the doc explains nothing
            doc["errors"].append(f"yaml: {str(e).splitlines()[0]}")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("sets") or {}, dict) \
                or not isinstance(data.get("removed") or [], list):
            doc["errors"].append("no fenced yaml mapping with a sets: mapping and a removed: list")
            continue
        for name, spec in (data.get("sets") or {}).items():
            if (isinstance(spec, dict) and len(spec) == 1 and isinstance(next(iter(spec.values())), str)
                    and next(iter(spec)) in SET_KINDS
                    and (next(iter(spec)) == "source_sql" or re.fullmatch(r"\w+", next(iter(spec.values()))))):
                doc["sets"][str(name)] = spec
            else:
                doc["errors"].append(f"set {name}: needs exactly one of {' / '.join(SET_KINDS)} (a table)")
        for e in data.get("removed") or []:
            if not (isinstance(e, dict) and all(isinstance(e.get(k), str) and e[k].strip() for k in ("table", "where", "reason"))
                    and re.fullmatch(r"\w+", e["table"])):
                doc["errors"].append(f"removed entry {e!r}: needs table, where and reason")
                continue
            target = sorted({m.group(2) for m in SET_REF.finditer(e["where"])
                             if "absent_on_source" in doc["sets"].get(m.group(2), {})})
            if target:
                doc["errors"].append(f"removed entry {e['table']} ({e['where']!r}): set(s) {target} are absent_on_source "
                                     "(target ids), usable in additions: only")
                continue
            doc["removed"].append({k: e[k] for k in ("table", "where", "reason")})
        doc["moved"], doc["additions"] = data.get("moved") or [], data.get("additions") or []
    return docs


def removed_where(where, sets):
    """WHERE with each `IN <SET>` replaced by a literal id array -> (sql, [undefined set names])"""
    bad = []

    def sub(m):
        if m.group(2) not in sets:
            bad.append(m.group(2))
            return m.group(0)
        return ("<> ALL" if m.group(1) else "= ANY") + "(ARRAY[" + ", ".join(str(int(i)) for i in sorted(sets[m.group(2)])) + "]::int[])"
    return SET_REF.sub(sub, where), bad


def removed_fields(*roots):
    """(model, field) -> '<module>/<version>/upgrade_analysis.txt:<line>' for every upgrade_analysis DEL
    of a field that no module of the same model adds back (NEW). Each ROOT holds <module>/<version>/
    upgrade_analysis.txt files: an OpenUpgrade scripts path, or an analysis dir's upgrade_analysis/."""
    dels, news = {}, set()
    for p in sorted(x for r in roots if r for x in glob.glob(os.path.join(r, "*", "*", "upgrade_analysis.txt"))):
        base = os.path.dirname(os.path.dirname(os.path.dirname(p)))
        with open(p) as f:
            lines = f.readlines()
        for n, line in enumerate(lines, 1):
            m = LOG_DEL.match(line)
            if m:
                dels.setdefault((m.group(2), m.group(3)), f"{os.path.relpath(p, base)}:{n}")
            elif ": NEW" in line:
                parts = [x.strip() for x in line.split("/")]
                if len(parts) >= 3:
                    news.add((parts[1], parts[2].split(" ")[0]))
    return {k: v for k, v in dels.items() if k not in news}


# Columns 20.0 renamed: (table, source column) -> migrated column. compare_table reads
# the mapped name on the migrated side only when the source name is gone there.
DST_COLUMN = {
    ("stock_move", "product_uom"): "uom_id",
    ("mrp_bom_line", "product_uom_id"): "uom_id",
}


def keyed(cr, table, key_cols, val_cols, where="", optional=()):
    have = columns(cr, table)
    val_cols = [c for c in val_cols if c in have or c not in optional]
    miss = [c for c in key_cols + val_cols if c not in have]
    if miss:
        return None, f"columns missing on {table}: {miss}"
    sql = f"SELECT {', '.join(key_cols + val_cols)} FROM {table} {where}"
    out = {}
    for row in q(cr, sql):
        k = tuple(str(x) for x in row[:len(key_cols)])
        out[k] = tuple(str(x) for x in row[len(key_cols):])
    return out, None


def compare_table(run, area, name, s, d, table, key_cols, val_cols, where="", optional=(), ex=None, model=None):
    """rows keyed by KEY_COLS must keep VAL_COLS. With EX and MODEL (keyed by id), a target id the
    source lacks is INFO when Explain.new explains it as under counts; changed or missing rows FAIL"""
    # drop optional columns the source lacks, identically on both sides
    val_cols = [c for c in val_cols if c not in optional or c in columns(s, table)]
    optional = ()
    if not table_exists(s, table):
        run.add(area, name, True, f"{table} not on source", skip=True)
        return
    if not table_exists(d, table):
        run.add(area, name, False, f"{table} missing on migrated copy")
        return
    a, err = keyed(s, table, key_cols, val_cols, where, optional)
    if err:
        run.add(area, name, False, "source " + err)
        return
    have = columns(d, table)
    # the 20.0 column wins when it exists: a removed field's old column can stay behind
    dst_cols = [DST_COLUMN[(table, c)] if DST_COLUMN.get((table, c)) in have else c for c in val_cols]
    b, err = keyed(d, table, key_cols, dst_cols, where, optional)
    if err:
        run.add(area, name, False, "migrated " + err)
        return
    explained = {}
    if ex and model and key_cols == ["id"]:
        extra = [int(k[0]) for k in b if k not in a]
        explained = ex.split("dst", model, extra)[0] if extra else {}
        b = {k: v for k, v in b.items() if k in a or int(k[0]) not in explained}
    delta = diff_rows(a, b)
    keys = [f"{table}:{'/'.join(k)}" for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    run.add(area, f"{name} ({len(a)} rows)", delta is None, delta, data={"unexplained": keys})
    if explained:
        run.add(area, f"{name}: new rows explained by -u (as under counts)", True,
                f"{len(explained)} new: {ex.summary(explained)} (ids {short(explained)})", info=True)


def is_view(cr, table):
    """SQL-view models (_auto = False reports) hold derived rows, not migrated data."""
    return q(cr, "SELECT relkind IN ('v', 'm') FROM pg_class WHERE oid = to_regclass(%s)", (table,))[0][0]


def id_diff(ex, model, tmodel, gone, new):
    """explain gone source ids of MODEL and new target ids of TMODEL -> (blocking text, info text, unexplained keys)"""
    g_ok, g_bad = ex.split("src", model, gone) if ex else ({}, sorted(gone))
    n_ok, n_bad = ex.split("dst", tmodel, new) if ex else ({}, sorted(new))
    bad = info = None
    if g_bad or n_bad:
        owners = collections.Counter(ex.module_of(model, i) if ex else "?" for i in g_bad)
        by = collections.Counter(ex.deleted_by(model, i) for i in g_bad) if ex else collections.Counter()
        by.pop(None, None)
        bad = (f"{len(g_bad)} ids gone unexplained {short(g_bad)} (owner: "
               + ", ".join(f"{k} {v}" for k, v in owners.most_common(3))
               + ("; deleted by -u in " + ", ".join(f"{k}: {v} ids" for k, v in by.most_common(2)) if by else "")
               + ")" if g_bad else "")
        tags = collections.Counter(ex.new_tag(tmodel, i) if ex else "?" for i in n_bad)
        bad += (", " if g_bad and n_bad else "") + (f"{len(n_bad)} new ids unexplained {short(n_bad)} (" + ", ".join(
            f"{k} {v}" for k, v in tags.most_common(3)) + ")" if n_bad else "")
    if g_ok or n_ok:
        info = ", ".join(x for x in (f"{len(g_ok)} gone: {ex.summary(g_ok)}" if g_ok else "",
                                     f"{len(n_ok)} new: {ex.summary(n_ok)}" if n_ok else "") if x)
    keys = [f"{model}:{i}" for i in g_bad] + [f"{tmodel}:{i}" for i in n_bad]
    return bad, info, keys


def report(run, area, name, bad, info, keys, explained_name=None, data=None):
    """a verdict line (FAIL on anything unexplained) and an INFO line listing what was explained"""
    run.add(area, name, not bad, "; ".join(bad[:20]) + (f" (+{len(bad) - 20} more)" if len(bad) > 20 else "")
            if bad else None, data={"unexplained": keys, **(data or {})})
    if info:
        run.add(area, explained_name or f"{name}: differences explained by -u (upgrade.log)", True,
                "; ".join(info[:20]) + (f" (+{len(info) - 20} more)" if len(info) > 20 else ""), info=True)


# models whose _table is not model.replace(".", "_") in Odoo 19 and 20 core (grep `_table =` over both images); a
# probe snapshot's "tables" (every registered model's _table, custom modules included) overrides this
# the action subtypes with a table of their own (ir_act_*, INHERITS ir_actions): one id space, a row per table
ACTION_SUBTYPES = {"ir.actions.act_window", "ir.actions.act_url", "ir.actions.server", "ir.actions.client",
                   "ir.actions.report"}
MODEL_TABLES = {
    "ir.actions.actions": "ir_actions", "ir.actions.act_window": "ir_act_window", "ir.actions.act_url": "ir_act_url",
    "ir.actions.server": "ir_act_server", "ir.actions.client": "ir_act_client", "ir.actions.report": "ir_act_report_xml",
    "project.task.stage.personal": "project_task_user_rel",
}


def check_counts(run, s, d, ex=None, renames=None, tables=None):
    """TABLES: (source, target) {model: _table} from the probe snapshots, or None (the core map and the dotted name)"""
    models = q(s, "SELECT model FROM ir_model WHERE NOT transient ORDER BY model")
    renames = renames or {}
    bad, info, keys = [], [], []
    checked, compared, own = 0, set(), set()  # compared: target tables a source model's line covers; own: tables a model's own line did

    def tab(side, model):
        return (tables[side] if tables else {}).get(model) or MODEL_TABLES.get(model) or model.replace(".", "_")
    for (model,) in models:
        if model in COUNT_EXCLUDE:
            continue
        table = tab(0, model)
        if not table_exists(s, table) or is_view(s, table) or table in own:
            continue
        own.add(table)
        n = q(s, f'SELECT count(*) FROM "{table}"')[0][0]
        if not n:  # empty on the source: every target row is new and must be explained like any other new id
            if any(succ == model and pred not in COUNT_EXCLUDE and table_exists(s, tab(0, pred))
                   and not is_view(s, tab(0, pred)) and not table_exists(d, tab(1, pred))
                   and q(s, f'SELECT count(*) FROM "{tab(0, pred)}"')[0][0]
                   for pred, succ in renames.items()):
                continue  # a renamed model with rows was compared against this table: its line has these ids
            tmodel, ttable = model, tab(1, model)
            if not table_exists(d, ttable):  # renamed: its successor's rows, unless the successor has its own line
                succ = renames.get(model)
                if not succ or succ == "-" or table_exists(s, tab(0, succ)):
                    continue
                tmodel, ttable = succ, tab(1, succ)
            if (not table_exists(d, ttable) or is_view(d, ttable) or "id" not in columns(s, table)
                    or "id" not in columns(d, ttable)):
                continue
            compared.add(ttable)
            dids = {r[0] for r in q(d, f'SELECT id FROM "{ttable}"')}
            if dids:
                b, i, k = id_diff(ex, model, tmodel, set(), dids)
                if b:
                    bad.append(f"{model}: 0 -> {len(dids)}: {b}")
                if i:
                    info.append(f"{model}: 0 -> {len(dids)}: {i}")
                keys += k
            continue
        checked += 1
        tmodel, ttable = model, tab(1, model)
        if not table_exists(d, ttable):
            succ = renames.get(model)
            if succ == "-":
                info.append(f"{model}: {n} -> model removed in 20 (model_renames.tsv)")
                continue
            if not succ or not table_exists(d, tab(1, succ)):
                bad.append(f"{model}: {n} -> None")
                keys.append(f"{model}:*")
                continue
            if table_exists(s, tab(0, succ)) and q(s, f'SELECT count(*) FROM "{tab(0, succ)}"')[0][0]:
                # a merge into a model that already had rows: ids are not comparable here, and what
                # it brought in shows up as new rows on the successor's own line
                info.append(f"{model}: {n} -> merged into {succ} (model_renames.tsv)")
                continue
            tmodel, ttable = succ, tab(1, succ)
        compared.add(ttable)
        m = q(d, f'SELECT count(*) FROM "{ttable}"')[0][0]
        label = f"{model}: {n} -> {m}" + (f" (at {tmodel})" if tmodel != model else "")
        if "id" not in columns(s, table) or "id" not in columns(d, ttable):
            if m == n and ttable == table:
                continue
            bad.append(label + " (no id column)")
            keys.append(f"{model}:*")
            continue
        sids = {r[0] for r in q(s, f'SELECT id FROM "{table}"')}
        dids = {r[0] for r in q(d, f'SELECT id FROM "{ttable}"')}
        b, i, k = id_diff(ex, model, tmodel, sids - dids, dids - sids)
        if b:
            bad.append(f"{label}: {b}")
        if i:
            info.append(f"{label}: {i}")
        keys += k
    # models only the target registers, and models whose source line compared nothing (no table, a view, a successor
    # no predecessor line covered): a target table no line compared holds new ids, each explained or FAIL
    for (model,) in q(d, "SELECT model FROM ir_model WHERE NOT transient ORDER BY model"):
        table = tab(1, model)
        if (model in COUNT_EXCLUDE or table in compared or not table_exists(d, table) or is_view(d, table)):
            continue
        m = q(d, f'SELECT count(*) FROM "{table}"')[0][0]
        if not m:
            continue
        compared.add(table)
        checked += 1
        label = f"{model}: new on the target, 0 -> {m}"
        if "id" not in columns(d, table):
            bad.append(label + " (no id column)")
            keys.append(f"{model}:*")
            continue
        stable = tab(0, model)  # the source's own relation, when it is a real table (a view's ids are row numbers)
        sids = ({r[0] for r in q(s, f'SELECT id FROM "{stable}"')}
                if table_exists(s, stable) and not is_view(s, stable) and "id" in columns(s, stable) else set())
        dids = {r[0] for r in q(d, f'SELECT id FROM "{table}"')}
        b, i, k = id_diff(ex, model, model, sids - dids, dids - sids)
        if b:
            bad.append(f"{label}: {b}")
        if i:
            info.append(f"{label}: {i}")
        keys += k
    report(run, "counts", f"rows per model ({checked} models with rows)", bad, info, keys)


def check_accounting(run, s, d, ex=None):
    if not table_exists(s, "account_move_line"):
        run.add("accounting", "account module", True, "account not installed", skip=True)
        return
    sql = ("SELECT account_id, to_char(date, 'YYYY-MM'), round(sum(debit), 2), round(sum(credit), 2), "
           "round(sum(balance), 2), company_id, currency_id, round(sum(amount_currency), 2) FROM account_move_line WHERE parent_state = 'posted' GROUP BY 1, 2, 6, 7")
    a = {r[:2] + r[5:7]: r[2:5] + r[7:] for r in q(s, sql)}
    b = {r[:2] + r[5:7]: r[2:5] + r[7:] for r in q(d, sql)}
    run.add("accounting", f"posted debit/credit/balance/amount_currency per account, month, company, currency ({len(a)} buckets)",
            a == b, diff_rows(a, b))
    compare_table(run, "accounting", "amount_total per posted move", s, d, "account_move",
                  ["id"], ["amount_total", "state", "name", "company_id", "currency_id", "partner_id", "move_type"],
                  "WHERE state = 'posted'")


def check_stock(run, s, d):
    compare_table(run, "stock", "stock.move qty/quantity/uom/state per record", s, d, "stock_move",
                  ["id"], ["product_id", "product_uom_qty", "quantity", "product_uom", "state"])
    compare_table(run, "stock", "quants by product/location/lot/package/owner", s, d, "stock_quant",
                  ["id"], ["product_id", "location_id", "lot_id", "package_id", "owner_id",
                           "quantity", "reserved_quantity"])
    compare_table(run, "stock", "lots and expiry", s, d, "stock_lot", ["id"],
                  ["name", "product_id", "expiration_date", "use_date", "removal_date", "alert_date"],
                  optional=("expiration_date", "use_date", "removal_date", "alert_date"))
    compare_table(run, "stock", "BOM component qty + uom per line", s, d, "mrp_bom_line",
                  ["id"], ["bom_id", "product_id", "product_qty", "product_uom_id"])
    check_uom(run, s, d, read_expected_renames(EXPECTED_RENAMES))


EXPECTED_RENAMES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "expected_renames.tsv")


def read_expected_renames(path):
    """expected_renames.tsv: model, module.xmlid, field, lang, from, to, source -> {(model, module, name): row}"""
    rows, _bad = read_tsv(path, 7)
    return {(r[0],) + tuple(r[1].split(".", 1)): r for r in rows if "." in r[1]}


def check_uom(run, s, d, expected):
    """units of measure by id: name (all languages), factor, reference unit, active. A rename that
    expected_renames.tsv lists (that unit's xmlid, that language, from -> to, nothing else changed) is INFO"""
    if not table_exists(s, "uom_uom"):
        run.add("stock", "units of measure", True, "uom_uom not on source", skip=True)
        return
    if not table_exists(d, "uom_uom"):
        run.add("stock", "units of measure", False, "uom_uom missing on migrated copy")
        return
    cols = [c for c in ("name", "relative_factor", "relative_uom_id", "active") if c in columns(s, "uom_uom")]
    miss = [c for c in cols if c not in columns(d, "uom_uom")]
    if miss:
        run.add("stock", "units of measure", False, f"migrated columns missing on uom_uom: {miss}")
        return
    sql = f"SELECT id, {', '.join(cols)} FROM uom_uom"
    a, b = {r[0]: r[1:] for r in q(s, sql)}, {r[0]: r[1:] for r in q(d, sql)}
    xml = {}
    for rid, module, name in q(s, "SELECT res_id, module, name FROM ir_model_data WHERE model = 'uom.uom'"):
        xml.setdefault(rid, []).append((module, name))
    bad, info, keys = [], [], []
    for rid in sorted(set(a) | set(b)):
        if a.get(rid) == b.get(rid):
            continue
        hit = None
        if rid in a and rid in b and "name" in cols:
            i = cols.index("name")
            for module, name in xml.get(rid, []):
                e = expected.get(("uom.uom", module, name))
                if not e or e[2] != "name":
                    continue
                src, dst = a[rid][i], b[rid][i]
                if isinstance(src, dict) and isinstance(dst, dict) and src.get(e[3]) == e[4] and dst == {**src, e[3]: e[5]} \
                        and a[rid][:i] + a[rid][i + 1:] == b[rid][:i] + b[rid][i + 1:]:
                    hit = f"uom {rid} {module}.{name} {e[3]} {e[4]!r} -> {e[5]!r} ({e[6]})"
        if hit:
            info.append(hit)
        else:
            bad.append(f"uom {rid}: {a.get(rid)} -> {b.get(rid)}")
            keys.append(f"uom.uom:{rid}")
    report(run, "stock", f"units of measure (name, factor, reference unit, active; {len(a)} units)", bad, info, keys,
           "units of measure: renames listed in expected_renames.tsv")

def check_audit(run, s, d, ex=None, renames=None):
    """mail.message by id: each message keeps its model (or its model's successor); a message
    gone or new must be explained (see Explain), per model in the report"""
    renames = renames or {}
    a = dict(q(s, "SELECT id, model FROM mail_message"))
    b = dict(q(d, "SELECT id, model FROM mail_message"))
    bad, info, keys = [], [], []
    moved = [i for i in a if i in b and a[i] != b[i] and renames.get(a[i]) != b[i]]
    if moved:
        bad.append(f"{len(moved)} messages changed model e.g. " + "; ".join(f"{i}: {a[i]} -> {b[i]}" for i in sorted(moved)[:5]))
        keys += [f"mail.message:{i}" for i in moved]
    renamed = sum(1 for i in a if i in b and a[i] != b[i] and renames.get(a[i]) == b[i])
    if renamed:
        info.append(f"{renamed} messages follow a renamed model (model_renames.tsv)")
    gone, new = set(a) - set(b), set(b) - set(a)
    per = sorted({a[i] for i in gone} | {b[i] for i in new}, key=str)
    for model in per:
        bb, ii, kk = id_diff(ex, "mail.message", "mail.message", {i for i in gone if a[i] == model},
                             {i for i in new if b[i] == model})
        sa, sb = sum(1 for v in a.values() if v == model), sum(1 for v in b.values() if v == model)
        if bb:
            bad.append(f"{model}: {sa} -> {sb}: {bb}")
        if ii:
            info.append(f"{model}: {sa} -> {sb}: {ii}")
        keys += kk
    report(run, "audit", f"mail.message per model, by id ({len(a)} messages)", bad, info, keys)
    if table_exists(s, "mail_tracking_value"):
        n = q(s, "SELECT count(*) FROM mail_tracking_value")[0][0]
        if not table_exists(d, "mail_tracking_value"):
            run.add("audit", f"mail.tracking.value rows by id ({n})", False, f"{n} -> table missing",
                    data={"unexplained": ["mail.tracking.value:*"]})
        else:
            ta = {r[0] for r in q(s, "SELECT id FROM mail_tracking_value")}
            tb = {r[0] for r in q(d, "SELECT id FROM mail_tracking_value")}
            bb, ii, kk = id_diff(ex, "mail.tracking.value", "mail.tracking.value", ta - tb, tb - ta)
            report(run, "audit", f"mail.tracking.value rows by id ({n})", [f"{n} -> {len(tb)}: {bb}"] if bb else [],
                   [f"{n} -> {len(tb)}: {ii}"] if ii else [], kk)
        dangling = q(d, "SELECT count(*) FROM mail_tracking_value t LEFT JOIN mail_message m "
                        "ON m.id = t.mail_message_id WHERE m.id IS NULL")[0][0]
        run.add("audit", "mail.tracking.value links intact", dangling == 0, f"{dangling} dangling")


def xmlid_id(cr, name):
    r = q(cr, "SELECT res_id FROM ir_model_data WHERE module = 'base' AND name = %s AND model = 'res.groups'", (name,))
    return r[0][0] if len(r) == 1 else None


def regular_explained(s, d, ex):
    """target-only (uid, base.group_user_regular) pairs that OpenUpgrade's base 20.0.1.3 post-migration
    res_groups() insert (logged once, for exactly these group ids) added, and that another group the user
    held on BOTH sides (not base.group_user) implies on the target: (gid, uids, info) or None"""
    if not (ex and ex.regular):
        return None
    reg, user, system = (xmlid_id(d, n) for n in ("group_user_regular", "group_user", "group_system"))
    if None in (reg, user, system) or ex.regular[2:] != (reg, user, system):
        return None
    src = {r[0] for r in q(s, "SELECT uid FROM res_groups_users_rel WHERE gid = %s", (reg,))}
    dst = {r[0] for r in q(d, "SELECT uid FROM res_groups_users_rel WHERE gid = %s", (reg,))}
    extra = sorted(dst - src)
    if not extra:
        return None
    selected = {r[0] for r in q(s, "SELECT uid FROM res_groups_users_rel WHERE gid = %s AND uid <> ALL("
                                   "SELECT uid FROM res_groups_users_rel WHERE gid = %s)", (user, system))}
    held = {}  # uid -> groups held on the source (an implier must be held on both sides)
    for uid, gid in q(s, "SELECT uid, gid FROM res_groups_users_rel WHERE uid = ANY(%s)", (extra,)):
        held.setdefault(uid, set()).add(gid)
    implied = {}
    for uid, gid in q(d, """
        WITH RECURSIVE c(g, h) AS (SELECT gid, hid FROM res_groups_implied_rel
                                   UNION SELECT c.g, r.hid FROM c JOIN res_groups_implied_rel r ON r.gid = c.h)
        SELECT DISTINCT u.uid, u.gid FROM res_groups_users_rel u JOIN c ON c.g = u.gid
        WHERE c.h = %s AND u.gid <> ALL(%s) AND u.uid = ANY(%s)""", (reg, [reg, user], extra)):
        if gid in held.get(uid, ()):
            implied.setdefault(uid, gid)
    uids = [u for u in extra if u in selected and u in implied]
    if not uids or len(uids) > ex.regular[1]:
        return None
    return reg, uids, (f"base.group_user_regular ({reg}): {len(uids)} target-only members {uids[:10]} added by "
                       f"OpenUpgrade base 20.0.1.3 res_groups insert (upgrade.log:{ex.regular[0]}, {ex.regular[1]} rows), "
                       f"each implied by a group held on both sides (e.g. {[implied[u] for u in uids[:10]]})")


def check_access(run, s, d, ex=None):
    """every (gid, uid) membership row, by pair; the only target-only pairs not FAILed are the
    group_user_regular rows regular_explained() accounts for"""
    sql = "SELECT gid, uid, count(*) FROM res_groups_users_rel GROUP BY gid, uid"
    a = {(g, u): n for g, u, n in q(s, sql)}
    b = {(g, u): n for g, u, n in q(d, sql)}
    r = regular_explained(s, d, ex)
    if r:
        for u in r[1]:
            if b.get((r[0], u)) == 1:
                del b[(r[0], u)]
    run.add("access", "users per group", a == b, diff_rows(a, b))
    if r and a == b:
        run.add("access", "users per group: differences explained by -u (upgrade.log)", True, r[2], info=True)
    st = ex._access_state() if ex else None
    if st:
        n, _why, missing, extra = st
        bad = [f"missing {m}" for m in missing[:10]] + [f"unexpected {x}" for x in extra[:10]]
        run.add("access", f"migrated ir.access rows equal what base 20 ir_access() makes from the source's custom access "
                f"({n} expected)", not missing and not extra,
                f"{len(missing)} expected rows absent, {len(extra)} rows not expected: " + "; ".join(bad) if bad else None,
                data={"missing": missing, "unexpected": extra})


def check_u_children(run, ex):
    """one line per class of rows -u makes through a parent that is no (res_model, res_id) pair: the new rows equal what
    -u makes from what it created, so a row that should exist and does not FAILs as well as a row it does not make"""
    for label, n, missing, surplus in ex._u_state()["lines"] if ex else []:
        bad = [f"missing {m.split(':missing:', 1)[1]}" for m in missing[:10]] + [f"unexplained {s}" for s in surplus[:10]]
        run.add("counts", f"-u children: {label} equal what -u makes ({n} expected)", not missing and not surplus,
                f"{len(missing)} expected rows absent, {len(surplus)} new rows -u does not make: " + "; ".join(bad) if bad else None,
                data={"unexplained": missing + surplus, "missing": missing, "surplus": surplus})


def sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


STORE_FNAME = re.compile(r"[0-9a-f]{2}/[0-9a-f]{40}")


def stored_file_error(fs, fname):
    """why FNAME (an ir_attachment.store_fname) is not a plain file of the filestore FS, or None: Odoo writes
    `xx/<40 hex>` and nothing else, and a path that leaves the filestore (absolute, `..`, a symlink) is no file of it"""
    if not STORE_FNAME.fullmatch(fname):
        return "not an Odoo store_fname (xx/<40 hex>)"
    root = os.path.realpath(fs)
    path = os.path.join(root, fname)
    if os.path.islink(os.path.dirname(path)) or os.path.islink(path):
        return "a symlink"
    if not os.path.realpath(path).startswith(root + os.sep):
        return "outside the filestore"
    return None if os.path.isfile(path) else "file missing"


def check_files(run, s, d, src_fs, dst_fs, ex=None):
    sql = ("SELECT id, store_fname, checksum, res_model, name, res_id, res_field, "
           "md5(db_datas), write_date FROM ir_attachment WHERE (store_fname IS NOT NULL OR db_datas IS NOT NULL) "
           "AND (url IS NULL OR url NOT LIKE %s)")
    src_rows, dst_rows = q(s, sql, (ASSET_URL,)), q(d, sql, (ASSET_URL,))
    # asset bundles regenerate, so their rows are not diffed; their files are still resolved like any other
    fsql = "SELECT id, store_fname, checksum FROM ir_attachment WHERE store_fname IS NOT NULL"
    a = {r[0]: r[1:3] for r in q(s, fsql)}
    b = {r[0]: r[1:3] for r in q(d, fsql)}
    gen = {r[0] for r in src_rows if r[4] in GENERATED_ATTACHMENTS}

    def sig(r):  # owner + content; generated files keep owner but may change content
        # store_fname is content-addressed, so it changes with the content
        return (r[3], r[4], r[5], r[6]) + ((None, None, None) if r[0] in gen else (r[1], r[2], r[7]))
    sa, sb = {r[0]: sig(r) for r in src_rows}, {r[0]: sig(r) for r in dst_rows}
    bad, info, keys = [], [], []
    b_, i_, k_ = id_diff(ex, "ir.attachment", "ir.attachment", set(sa) - set(sb), set(sb) - set(sa))
    bad += [b_] if b_ else []
    info += [i_] if i_ else []
    keys += k_
    # same row, same owner and field, new content: a binary field of module data that -u re-loaded
    dst_by = {r[0]: r for r in dst_rows}
    reloaded, changed = {}, []
    for r in src_rows:
        if r[0] not in sb or sa[r[0]] == sb[r[0]]:
            continue
        t = dst_by[r[0]]
        own = ex.owner("src", r[3], r[5]) if ex and r[3] and r[5] else None
        if (ex and ex.start and sa[r[0]][:4] == sb[r[0]][:4] and r[6] and own and not any(o[2] for o in own)
                and t[8] is not None and t[8] >= ex.start and ex.alive("dst", r[3], r[5])):
            reloaded[r[0]] = f"{r[3]}.{r[6]} of {own[0][0]} data re-loaded by -u"
        else:
            changed.append(r[0])
    if changed:
        bad.append(f"{len(changed)} changed: " + "; ".join(f"{k}: {sa[k]} -> {sb[k]}" for k in changed[:3]))
        keys += [f"ir.attachment:{k}" for k in changed]
    if reloaded:
        info.append(f"{len(reloaded)} with new content: {ex.summary(reloaded)} (ids {short(reloaded)})")
    report(run, "files", f"attachment rows, owners and content survive ({len(src_rows)} attachments, "
           f"{sum(1 for r in src_rows if not r[1])} in db)", bad, info, keys)
    for label, fs, recs in (("source", src_fs, a), ("migrated", dst_fs, b)):
        bad, unsummed = [], 0
        for aid, (fname, checksum) in sorted(recs.items()):  # every target file too, new rows included
            err = stored_file_error(fs, fname)
            if err:
                bad.append(f"id={aid} {fname}: {err}")
            elif checksum is None:
                # a NULL checksum hashes nothing: only a row the source held the same way (a legacy row) is let by
                if label == "migrated" and a.get(aid) != (fname, None):
                    bad.append(f"id={aid} {fname}: no checksum, the file is unchecked")
                elif sha1(os.path.join(os.path.realpath(fs), fname)) != fname[3:]:
                    # Odoo names a stored object by the sha1 of its bytes: the name is the checksum
                    bad.append(f"id={aid} {fname}: no checksum and the content is not the sha1 its name says")
                else:
                    unsummed += 1
            elif sha1(os.path.join(os.path.realpath(fs), fname)) != checksum:
                bad.append(f"id={aid} {fname}: sha1 mismatch")
        run.add("files", f"every {label} attachment resolves to a file with its sha1 ({len(recs)})",
                not bad, "; ".join(bad[:10]) + (f" (+{len(bad) - 10} more)" if len(bad) > 10 else "")
                if bad else (f"{unsummed} legacy rows have no checksum: their content is checked against the sha1 their name says" if unsummed else None))


SUBSCRIPTION_COLS = {
    "sale_subscription": ["code", "name", "partner_id", "stage_id", "template_id", "company_id", "active",
                          "in_progress", "to_renew", "date_start", "date", "recurring_next_date",
                          "recurring_total", "currency_id", "pricelist_id", "sale_order_id", "journal_id"],
    "sale_subscription_line": ["sale_subscription_id", "product_id", "name", "product_uom_qty", "price_unit",
                               "discount", "price_subtotal", "price_total", "company_id"],
    "sale_subscription_template": ["name", "code", "recurring_interval", "recurring_rule_type",
                                   "recurring_rule_boundary", "recurring_rule_count", "invoicing_mode"],
    "sale_subscription_stage": ["name", "sequence", "category", "fold"],
}


def check_business(run, s, d):
    """Business: subscriptions (OCA subscription_oca) keep their rows, stages, lines and next invoice dates.

    Columns a vendored-module update adds (is_paused, paused_until) are not compared; a separate
    check asserts no subscription ends up paused by the update. Names carry counts, never values."""
    if not table_exists(s, "sale_subscription"):
        return
    for table, cols in SUBSCRIPTION_COLS.items():
        if not table_exists(s, table) or not table_exists(d, table):
            run.add("business", f"{table} present on both sides", False, "table missing")
            continue
        use = [c for c in cols if c in columns(s, table)]
        gone = [c for c in use if c not in columns(d, table)]
        if gone:  # every source column must survive; a dropped one is a FAIL, never skipped
            run.add("business", f"{table} rows unchanged", False, f"columns missing on migrated copy: {gone}")
            continue
        sql = f"SELECT id, {', '.join(use)} FROM {table}"
        a = {r[0]: r[1:] for r in q(s, sql)}
        b = {r[0]: r[1:] for r in q(d, sql)}
        extra = ""
        if table == "sale_subscription":
            dated = sum(1 for r in a.values() if r[use.index("recurring_next_date")] is not None)
            extra = f", {dated} with a next invoice date"
        run.add("business", f"{table} rows unchanged ({len(a)} rows{extra}; {len(use)} columns)",
                diff_rows(a, b) is None, diff_rows(a, b))
    if "is_paused" in columns(d, "sale_subscription"):
        n = q(d, "SELECT count(*) FROM sale_subscription WHERE is_paused IS TRUE OR paused_until IS NOT NULL")[0][0]
        run.add("business", "no subscription is paused by the update", n == 0, f"{n} paused")


SKIPPED = [
    ("signing", "partially signed request completes on 20; signed PDF verifies"),
    ("business", "your own business scenarios (only subscription_oca is covered; add yours as a gate hook)"),
]
OPS = ("create", "read", "write", "unlink")


def load(path):
    if not path or not os.path.isfile(path):
        return None
    with open(path) as f:
        return json.load(f)


def expand(ranges):
    return {i for a, b in ranges for i in range(a, b + 1)}


def read_tsv(path, ncols):
    """Rows of a tab-separated file (# comments); a malformed row is returned as an error."""
    rows, bad = [], []
    if path and os.path.isfile(path):
        for n, line in enumerate(open(path), 1):
            if line.strip() and not line.startswith("#"):
                parts = line.rstrip("\n").split("\t", ncols - 1)
                (rows if len(parts) == ncols else bad).append(parts if len(parts) == ncols else f"line {n}")
    return rows, bad


SIGNER = re.compile(r"[A-Za-z0-9._-]+")
AccessRules = collections.namedtuple("AccessRules", "narrowings widenings signer")


def signed_re(signer):
    """the sign-off a widening row's reason must end with; None (no signer) signs nothing"""
    if not signer:
        return None
    if not SIGNER.fullmatch(signer):
        raise ValueError(f"--signer must match [A-Za-z0-9._-]+, not {signer!r}")
    return re.compile(r"decided-by:\s*" + re.escape(signer) + r" \d{4}-\d{2}-\d{2}\s*$")


def read_access_rows(path):
    """narrowings/widenings TSV: model, op|*, role uid|uid@company|*, max records, reason
    -> ({(model, op, role): (max, reason)}, malformed rows). A duplicate key is malformed."""
    rows, bad = read_tsv(path, 5)
    out = {}
    for model, op, role, cap, reason in rows:
        key = (model, op, role)
        if (op not in OPS + ("*",) or not (role == "*" or re.fullmatch(r"\d+(@\d+)?", role))
                or not cap.isdigit() or key in out):
            bad.append("/".join(key))
            continue
        out[key] = (int(cap), reason)
    return out, bad


def read_narrowings(path):
    """-> ({(model, op, role): max}, malformed)"""
    rows, bad = read_access_rows(path)
    return {k: cap for k, (cap, _reason) in rows.items()}, bad


def read_widenings(path, signer=None):
    """-> ({(model, op, role): (max, signed, reason)}, malformed); only a row SIGNER signed excuses a cell"""
    rows, bad = read_access_rows(path)
    sig = signed_re(signer)
    return {k: (cap, bool(sig and sig.search(reason)), reason) for k, (cap, reason) in rows.items()}, bad


def who(role):
    """the user a role is: UID for "UID" and "UID@CID" (a widening bound counts one record of one user's contexts once;
    two users, or two operations, still count twice)"""
    return str(role).partition("@")[0]


def access_row(rows, model, op, role):
    """the most specific row for a cell: role ("UID@CID" only its own row, or *; never its UID's row, which covers the
    user's default context, not this company's), then op (exact before *)"""
    roles = (role, "*")
    keys = ((model, o, r) for r in roles for o in (op, "*"))
    return next((k for k in keys if k in rows), None)


def read_renames(path):
    rows, bad = read_tsv(path, 3)
    return {r[0]: r[1] for r in rows}, bad


def parse_cell(c):
    """-> (acl, accessible ids, {(id, exception)} raising) or None when model-level access raised."""
    if c[0] == "ERR":
        return None
    raising = c[2] if len(c) > 2 else {}
    if isinstance(raising, list):  # unnamed ranges
        raising = {"?": raising}
    return bool(c[0]), expand(c[1]), {(i, exc) for exc, r in raising.items() for i in expand(r)}


def check_effective_access(run, sp, dp, narrowings, renames=None, ex=None):
    """Widening = a cell gains model access, or gains a record that exists on both sides."""
    title = "no widening: effective access per role"
    if not sp or not dp:
        run.add("access", title, False, "probe snapshot missing")
        return
    if not sp.get("roles") or not sp.get("models"):
        run.add("access", title, False, "empty probe matrix")
        return
    rules = narrowings if isinstance(narrowings, AccessRules) else AccessRules(narrowings, ({}, []), None)
    narrowings, bad_narrowings = rules.narrowings if isinstance(rules.narrowings, tuple) else (rules.narrowings, [])
    widenings, bad_widenings = rules.widenings
    renames, bad_renames = renames if isinstance(renames, tuple) else (renames or {}, [])
    on_dst = dp.get("model_ids", {})
    both = {m: expand(sp["model_ids"][m]) & expand(on_dst.get(m, [])) for m in sp["model_ids"]}
    gone = [m for m in sp["models"] if m not in on_dst]
    unlisted = sorted(m for m in gone if m not in renames)
    successors = {}  # successor -> [source models it replaces], compared at model level only
    for m in gone:
        if renames.get(m, "-") != "-" and renames[m] not in sp["models"]:
            successors.setdefault(renames[m], []).append(m)
    widened, narrowed, errors, cells, unresolved = [], [], [], 0, 0
    errors += [f"{m}: gone on the target and not in model_renames.tsv" for m in unlisted]
    errors += [f"model_renames.tsv malformed: {b}" for b in bad_renames]
    for role in map(str, sp["roles"]):
        a, b = sp["access"].get(role), dp["access"].get(role)
        if not isinstance(a, dict) or not isinstance(b, dict):
            errors.append(f"role {role} missing on {'source' if not isinstance(a, dict) else 'target'}")
            continue
        for model in sp["models"]:
            if model in gone:
                continue
            for op in OPS:
                cells += 1
                tag = f"{role}/{model}/{op}"
                ca, cb = (a.get(model) or {}).get(op), (b.get(model) or {}).get(op)
                if ca is None or cb is None:
                    errors.append(f"{tag}: no cell on {'source' if ca is None else 'target'}")
                    continue
                pa, pb = parse_cell(ca), parse_cell(cb)
                if pa is None or pb is None:
                    errors.append(f"{tag}: model-level access raises on the {'source' if pa is None else 'target'}")
                    continue
                (acl_a, acc_a, err_a), (acl_b, acc_b, err_b) = pa, pb
                err_a = {e for e in err_a if e[0] in both[model]}
                err_b = {e for e in err_b if e[0] in both[model]}
                if err_a != err_b:  # same records, same exception, or it is a change
                    errors.append(f"{tag}: records whose check raises differ, or raise differently "
                                  f"({len(err_a)} on the source, {len(err_b)} on the target)")
                    continue
                unresolved += len(err_a)  # raises identically on both sides: refused on both
                ra, rb = acc_a & both[model], acc_b & both[model]
                if (acl_b and not acl_a) or rb - ra:  # the records themselves: one user's contexts count a record once
                    widened.append((role, model, op, {(who(role), op, model, i) for i in rb - ra},
                                    f"{tag}: acl {acl_a}->{acl_b}, +{len(rb - ra)} records"))
                if (acl_a and not acl_b) or ra - rb:
                    narrowed.append((role, model, op, {(who(role), op, model, i) for i in ra - rb},
                                     f"{tag}: acl {acl_a}->{acl_b}, -{len(ra - rb)} records"))
        for succ, olds in sorted(successors.items()):
            for op in OPS:
                cells += 1
                tag = f"{role}/{succ}/{op} (successor of {', '.join(olds)})"
                cb = (b.get(succ) or {}).get(op)
                srcs = [(a.get(m) or {}).get(op) for m in olds]
                if cb is None or any(c is None for c in srcs):
                    errors.append(f"{tag}: no cell")
                    continue
                pb, pas = parse_cell(cb), [parse_cell(c) for c in srcs]
                if pb is None or any(x is None for x in pas):
                    errors.append(f"{tag}: model-level access raises")
                    continue
                # bounded by the intersection: a role that could change ir.rule but not
                # ir.model.access must not gain the ir.access that holds both
                acl_a = all(x[0] for x in pas)
                if pb[0] and not acl_a:
                    widened.append((role, succ, op, set(), f"{tag}: acl {acl_a}->True"))
                elif any(x[0] for x in pas) and not pb[0]:
                    narrowed.append((role, succ, op, set(), f"{tag}: acl True->False"))
                if len(olds) == 1:  # a 1:1 rename keeps ids: records are compared too
                    ids = expand(sp["model_ids"][olds[0]]) & expand(on_dst.get(succ, []))
                    ra, rb = pas[0][1] & ids, pb[1] & ids
                    if rb - ra:
                        widened.append((role, succ, op, {(who(role), op, succ, i) for i in rb - ra}, f"{tag}: +{len(rb - ra)} records"))
                    if ra - rb:
                        narrowed.append((role, succ, op, {(who(role), op, succ, i) for i in ra - rb}, f"{tag}: -{len(ra - rb)} records"))
    lost = sorted(set(sp.get("active_users", [])) - set(dp.get("active_users", [])))
    new_users = sorted(set(dp.get("active_users", [])) - set(sp.get("active_users", [])))
    if "active_users" not in dp or "active_users" not in sp:
        errors.append("active user list missing from a probe")
    if new_users:
        errors.append(f"users active on the target only (outside the probe matrix): {new_users[:10]}")
    if lost:
        errors.append(f"users active on the source only (deactivated by the migration): {lost[:10]}")
    removed = [m for m in gone if renames.get(m) == "-"]
    shape = (f"{len(sp['roles'])} roles x {len(sp['models']) - len(gone)} models x 4 ops"
             + (f" + {len(successors)} successor models" if successors else "") + f" = {cells} cells, "
             f"{unresolved} record checks raising on both sides"
             + (f", {len(removed)} removed models not compared" if removed else ""))
    # widenings: each needs a row of the widenings TSV that the signer signed, within its
    # record bound. The verdict lists only cells with no row; proposed rows go to the INFO line below.
    used, unrowed, unsigned, signed = {}, [], [], 0
    for role, model, op, n, entry in widened:
        key = access_row(widenings, model, op, role)
        if key is None:
            unrowed.append(entry)
            continue
        used[key] = used.get(key, set()) | n  # (user, op, model, id): a record one user reaches in two contexts counts once
        if widenings[key][1]:
            signed += 1
        else:
            unsigned.append(f"{entry} <- row {'/'.join(key)} (max {widenings[key][0]}): {widenings[key][2]}")
    over = [f"{'/'.join(k)}: {len(n)} records widened, bound {widenings[k][0]}" for k, n in sorted(used.items())
            if len(n) > widenings[k][0]]
    gaps = unrowed + over + [f"widenings TSV malformed: {b}" for b in bad_widenings]
    run.add("access", f"{title} ({shape})", not gaps and not unsigned and not errors,
            "; ".join((gaps + errors)[:10]) + f" ({len(widened)} widened: {len(unrowed)} without a row, "
            f"{len(unsigned)} on proposed rows awaiting sign-off, {signed} signed; {len(over)} over bound, "
            f"{len(errors)} errors)" if widened or gaps or errors else None,
            data={"widened": [w[4] for w in widened], "unrowed": unrowed, "unsigned": unsigned, "signed": signed,
                  "over": over, "errors": errors, "unresolved": unresolved, "gone": gone, "successors": successors})
    # a PASS of this check says which company contexts it did not test (the probe runs each company of a
    # user with several alone, as UID@CID; it does not run the primary company first of a selection, nor enabled subsets)
    company_roles = sorted({str(r) for r in sp["roles"] if "@" in str(r)})
    run.add("access", f"company contexts NOT tested: primary-company selection (a company first of several) and enabled "
            f"subsets of companies; tested alone: {len(company_roles)} UID@CID roles", True,
            "untested: primary-company selection and enabled subsets of companies" + (
                f"; alone: {', '.join(company_roles[:10])}" + (" ..." if len(company_roles) > 10 else "")
                if company_roles else " (no user with several companies in the probe)"), info=True)
    if unsigned:
        run.add("access", f"widenings on unsigned rows of the widenings TSV, awaiting sign-off "
                f"({len(unsigned)} cells, signer {rules.signer or 'none'})", True, "; ".join(unsigned), info=True,
                data={"unsigned": unsigned})

    # narrowings: each must match an entry (exact role/op first), within that entry's record bound
    used, documented, undocumented = {}, 0, [f"narrowings TSV malformed: {b}" for b in bad_narrowings]
    for role, model, op, n, entry in narrowed:
        key = access_row(narrowings, model, op, role)
        if key is None:
            undocumented.append(entry)
            continue
        # summed over every cell the entry covers (access_narrowings.tsv): the widenings' per-user dedupe is not theirs
        used[key] = used.get(key, 0) + len(n)
        documented += 1
    over = [f"{'/'.join(k)}: {n} records narrowed, bound {narrowings[k]}" for k, n in sorted(used.items())
            if n > narrowings[k]]
    undocumented += over
    run.add("access", f"narrowings documented in the narrowings TSV ({documented} documented)",
            not undocumented, "; ".join(undocumented[:10]) + f" ({len(undocumented)} undocumented)" if undocumented else None,
            data={"undocumented": undocumented})

    # record identity: a source id gone on the target is a delete (or a delete-and-reinsert,
    # which keeps the counts and the access of the ids present on both sides)
    views = set(sp.get("views", []))
    lost = {m: expand(sp["model_ids"][m]) - expand(on_dst.get(m, [])) for m in sp["model_ids"]
            if m not in gone and m not in views and m not in COUNT_EXCLUDE}
    lost_ids, bad, info, keys = {}, [], [], []
    for m, ids in sorted(lost.items()):
        if not ids:
            continue
        lost_ids[m] = len(ids)
        b_, i_, k_ = id_diff(ex, m, m, ids, set())
        bad += [f"{m}: {b_}"] if b_ else []
        info += [f"{m}: {i_}"] if i_ else []
        keys += k_
    report(run, "access", f"record ids of the matrix survive on the target ({len(sp['model_ids']) - len(gone)} models)",
           bad, info, keys, data={"lost_ids": lost_ids})


def check_apikey_rows(run, s, d):
    """Existing keys cannot be tried (only hashes are stored); their rows must survive.

    Owner, expiry, index and hash stay as they are. The scope stays too, except that a
    19 key with a NULL scope (global, what 19's wizard stores) must arrive as 'rpc' on a
    20 target: 20 makes the scope required and authenticates RPC keys on scope 'rpc' only,
    so a NULL left behind is a key that silently stops working."""
    if not table_exists(s, "res_users_apikeys"):
        run.add("apikeys", "existing key rows", False, "res_users_apikeys missing on source")
        return
    ver = q(d, "SELECT latest_version FROM ir_module_module WHERE name = 'base'")
    major = int(str(ver[0][0]).split(".")[0]) if ver and ver[0][0] else 0
    # every key, the rehearsal's own probe key included: excluding by name would also hide a real key of that name
    sql = "SELECT id, user_id, scope, expiration_date, index, md5(key) FROM res_users_apikeys"
    a = {r[0]: r[1:] for r in q(s, sql)}
    if major >= 20:
        a = {k: (v[0], v[1] if v[1] is not None else "rpc") + v[2:] for k, v in a.items()}
    b = {r[0]: r[1:] for r in q(d, sql)} if table_exists(d, "res_users_apikeys") else {}
    bad = sorted({k for k in a if a[k] != b.get(k)} | (set(b) - set(a)))  # ids only: the row holds a key hash
    scope = "scope (NULL -> 'rpc' on 20)" if major >= 20 else "scope"
    run.add("apikeys", f"existing key rows keep owner, {scope}, expiry and hash ({len(a)} keys)", not bad,
            f"{len(bad)} keys changed, missing or only on the target, ids {bad[:10]}; target scopes "
            f"{dict(sorted(collections.Counter(str(v[1]) for v in b.values()).items()))}" if bad else None)


def check_apikeys(run, sh, dh):
    for side, h in (("source", sh), ("target", dh)):
        if not h or not h.get("health"):
            run.add("apikeys", f"probe key authenticates on the {side} (XML-RPC common)", False, "http probe missing or server unhealthy")
            run.add("apikeys", f"probe key authenticates on the {side} (/json/2)", False, "http probe missing or server unhealthy")
            continue
        uid = h["expected_uid"]
        run.add("apikeys", f"probe key authenticates on the {side} (XML-RPC common)", h["apikey"]["xmlrpc_uid"] == uid,
                f"returned {h['apikey']['xmlrpc_uid']!r}, expected the probe uid")
        run.add("apikeys", f"probe key authenticates on the {side} (/json/2)", h["apikey"]["json2"] == 200,
                f"HTTP {h['apikey']['json2']}")
        refused = h["control"]["xmlrpc_uid"] is False and h["control"]["json2"] in (401, 403)
        run.add("apikeys", f"wrong key refused on the {side} (control)", refused,
                f"xmlrpc {h['control']['xmlrpc_uid']!r}, json2 {h['control']['json2']}")


def check_company_dependent(run, sp, dp, removed=None):
    """REMOVED: (model, field) -> upgrade_analysis DEL line. A field the target probe lists as
    missing and an upgrade_analysis lists as DEL is SKIP with that line; one only missing still FAILs."""
    removed = removed or {}
    if not sp or not dp:
        run.add("company-dependent", "values per company context", False, "probe snapshot missing")
        return
    companies = [str(c) for c in sp.get("companies", [])]
    fields = [f"{m}.{f}" for m, f in sp.get("company_fields", [])]
    if not companies:
        run.add("company-dependent", "values per company context", False, "no companies on source")
        return
    groups = [("sale_delay", ["product.template.sale_delay"]), ("qty_available", ["product.product.qty_available"]),
              ("other company_dependent fields", [f for f in fields if f not in
               ("product.template.sale_delay", "product.product.qty_available")])]
    gone_on_dst = {f"{m}.{f}" for m, f in dp.get("missing_fields", [])}
    for name in fields:
        m, f = name.rsplit(".", 1)
        if name in gone_on_dst and (m, f) in removed:
            run.add("company-dependent", f"{name} removed by the upgrade", True, f"{removed[(m, f)]}: DEL", skip=True)
    skipped = {n for n in fields if n in gone_on_dst and tuple(n.rsplit(".", 1)) in removed}
    for label, names in groups:
        bad, n, keys = [], 0, []
        names = [x for x in names if x not in skipped]
        for name in names:
            if name not in fields:
                bad.append(f"{name} not on source")
                continue
            for c in companies:
                a = sp["company"].get(c, {}).get(name)
                b = dp["company"].get(c, {}).get(name)
                if a is None or "ERR" in a:
                    bad.append(f"{name} company {c}: source read failed")
                    continue
                n += len(a)
                if b is None or "ERR" in (b or {}):
                    bad.append(f"{name} company {c}: target read failed or field missing")
                    keys.append(f"{name} company {c}")
                    continue
                d = diff_rows({k: v for k, v in a.items()}, {k: v for k, v in b.items() if k in a})
                if d:
                    bad.append(f"{name} company {c}: {d}")
                    keys.append(f"{name} company {c}")
        if label != "other company_dependent fields" and names and names[0] in fields and not n:
            bad.append("no records to read (fail closed)")
        run.add("company-dependent", f"{label} per company ({len(companies)} companies, {len(names)} fields, {n} reads)",
                not bad, "; ".join(bad[:5]) if bad else None, data={"unexplained": keys})


def website_installed(cr):
    return bool(q(cr, "SELECT 1 FROM ir_module_module WHERE name = 'website' AND state = 'installed'"))


def check_website(run, sp, sh, dh, web=None):
    """web = (installed on source, installed on target), from ir_module_module; None = assume installed (fail closed).
    Only a copy with website installed on neither side SKIPs; website appearing on the target is a FAIL."""
    if web is not None and not any(web):
        run.add("website", "published pages answer HTTP 200", True, "website not installed on either side", skip=True)
        return
    if web is not None and not web[0]:
        run.add("website", "published pages answer HTTP 200", False, "website installed on the target, not on the source")
        return
    if not sp or not sh or not dh or not sh.get("health") or not dh.get("health"):
        run.add("website", "published pages answer HTTP 200", False, "probe snapshot or http probe missing")
        return
    st = lambda v: v[0] if isinstance(v, list) else v  # [status, redirect location], or "ERR <name>"
    real = lambda v: isinstance(v, list) and isinstance(v[0], int) and v[0] < 500
    broken = [f"{side} {k}: {v}" for side, h in (("source", sh), ("target", dh))
              for k, v in sorted(h["pages"].items()) if not real(v)]
    broken += [f"target {k}: not probed" for k in sorted(sh["pages"]) if k not in dh["pages"]]
    run.add("website", f"every probed page gets an HTTP answer below 500 on both sides ({len(sh['pages'])} pages)",
            not broken, "; ".join(broken[:10]) if broken else None)
    public = {k: v for k, v in sh["pages"].items() if not k.endswith("|restricted")}
    want = {k for k, v in public.items() if st(v) == 200}
    other = {k: v for k, v in sh["pages"].items() if k not in want}
    if not want:
        run.add("website", "published pages answer HTTP 200", False, "no page answers 200 on the source (fail closed)")
        return
    bad = [f"{k}: {dh['pages'].get(k)}" for k in sorted(want) if st(dh["pages"].get(k)) != 200]
    run.add("website", f"published pages answer HTTP 200 on the target ({len(want)} pages)", not bad,
            "; ".join(bad[:10]) if bad else None)
    # restricted pages land here too: one that turns public answers 200 where the source refused
    restricted = sum(k.endswith("|restricted") for k in other)
    moved = [f"{k}: {v} -> {dh['pages'].get(k)}" for k, v in sorted(other.items()) if dh["pages"].get(k) != v]
    run.add("website", f"other page answers unchanged, redirect targets included ({len(other)} not 200 on the source "
            f"or restricted, {restricted} restricted)", not moved, "; ".join(moved[:10]) if moved else None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src-dsn", required=True)
    ap.add_argument("--dst-dsn", required=True)
    ap.add_argument("--src-filestore", required=True)
    ap.add_argument("--dst-filestore", required=True)
    ap.add_argument("--src-probe", help="probe_odoo.py snapshot of a clone of the source")
    ap.add_argument("--dst-probe", help="probe_odoo.py snapshot of a clone of the target")
    ap.add_argument("--src-http", help="http_probe.py result against a clone of the source")
    ap.add_argument("--dst-http", help="http_probe.py result against a clone of the target")
    ap.add_argument("--narrowings", help="TSV of documented access narrowings (default: none)")
    ap.add_argument("--widenings", help="TSV of access widenings; only rows --signer signed excuse a cell (default: none)")
    ap.add_argument("--signer", help="the name whose 'decided-by: NAME YYYY-MM-DD' signs a widening row (default: none)")
    ap.add_argument("--renames", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                      "model_renames.tsv"))
    ap.add_argument("--upgrade-log", help="the -u log (upgrade.log): its deletions and start time explain id differences")
    ap.add_argument("--analysis", help="optional dir: merged-module-xmlids-dropped.csv, migration-manifest.json, "
                                       "upgrade_analysis/<module>/<version>/upgrade_analysis.txt")
    ap.add_argument("--removed-data", help="OpenUpgrade scripts path: its <module>/<version>/removed_data.md files")
    ap.add_argument("--rendition-pins", help="tools/pin_renditions.py output for the target image: the sha1 of each "
                                             "rendition of every product.template data record's image")
    ap.add_argument("--target-image", help="the image id the -u ran in; rendition pins of another image FAIL")
    ap.add_argument("--json")
    o = ap.parse_args()
    global RENDITION_PINS, TARGET_IMAGE
    TARGET_IMAGE = o.target_image
    if o.rendition_pins:
        try:
            RENDITION_PINS = load(o.rendition_pins) or {"error": f"{o.rendition_pins} missing or empty"}
        except (OSError, ValueError) as e:
            RENDITION_PINS = {"error": str(e)}
    try:
        signed_re(o.signer)
    except ValueError as e:
        ap.error(str(e))
    run = Run()
    s = psycopg2.connect(o.src_dsn).cursor()
    d = psycopg2.connect(o.dst_dsn).cursor()
    renames = read_renames(o.renames)
    docs = read_removed_data(o.removed_data) if o.removed_data else []
    sp, dp, sh, dh = load(o.src_probe), load(o.dst_probe), load(o.src_http), load(o.dst_http)
    tables = ((sp or {}).get("tables", {}), (dp or {}).get("tables", {}))
    ex = Explain(s, d, o.upgrade_log, o.analysis, renames[0], docs, tables)
    print(f"explain: upgrade start {ex.start or 'unknown'} (UTC), {ex.log_lines} deletion log lines, {len(ex.removed)} ids "
          f"deleted by -u, {len(ex.dropped)} dropped xmlids" + ("" if o.analysis else ", no analysis dir")
          + f", {len(docs)} removed_data.md, {len(ex.doc_why)} source rows documented and logged deleted"
          + "".join(f"\nexplain: removed_data unusable, explains nothing: {e}" for e in ex.doc_errors))
    for fn in (check_counts, check_accounting, check_stock, check_audit, check_access, check_business):
        try:
            if fn is check_counts:
                fn(run, s, d, ex, renames[0], tables)
            elif fn is check_audit:
                fn(run, s, d, ex, renames[0])
            elif fn in (check_accounting, check_access):
                fn(run, s, d, ex)
            else:
                fn(run, s, d)
        except psycopg2.Error as e:
            s.connection.rollback()
            d.connection.rollback()
            run.add(fn.__name__[6:], "query error", False, str(e).splitlines()[0])
    try:
        check_u_children(run, ex)
    except psycopg2.Error as e:
        s.connection.rollback()
        d.connection.rollback()
        run.add("counts", "-u children: query error", False, str(e).splitlines()[0])
    check_files(run, s, d, o.src_filestore, o.dst_filestore, ex)
    check_effective_access(run, sp, dp, AccessRules(read_narrowings(o.narrowings), read_widenings(o.widenings, o.signer),
                                                    o.signer),
                           renames, ex)
    check_apikey_rows(run, s, d)
    check_apikeys(run, sh, dh)
    check_company_dependent(run, sp, dp, removed_fields(o.removed_data, o.analysis and os.path.join(o.analysis, "upgrade_analysis")))
    try:
        web = (website_installed(s), website_installed(d))
    except psycopg2.Error:
        s.connection.rollback()
        d.connection.rollback()
        web = None  # unknown: the check stays fail closed
    check_website(run, sp, sh, dh, web)
    for area, name in SKIPPED:
        run.add(area, name, True, "not implemented", skip=True)
    verdict = "FAIL" if run.failed else "PASS"
    print(f"PARITY {verdict}: {sum(r['status'] == 'PASS' for r in run.results)} pass, "
          f"{len(run.failed)} fail, {sum(r['status'] == 'SKIP' for r in run.results)} skip, "
          f"{sum(r['status'] == 'INFO' for r in run.results)} info")
    if o.json:
        with open(o.json, "w") as f:
            json.dump({"verdict": verdict, "results": run.results,
                       "documented": [{"key": k, "table": t, "module": m} for k, (t, m) in sorted(ex.doc_used.items())]},
                      f, indent=1, default=str)
    sys.exit(1 if run.failed else 0)


if __name__ == "__main__":
    main()
