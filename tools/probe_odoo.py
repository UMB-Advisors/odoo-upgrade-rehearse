"""ORM probe for an Odoo upgrade rehearsal, executed inside `odoo shell`.

The harness pipes a preamble that sets REHEARSE_MODE and friends, then exec()s this
file, so `env` is the shell's environment. It never prints values, only counts.

REHEARSE_MODE = "keygen": create the probe API key on the neutralized source copy
    (never a production key) for one active internal user and write the plaintext
    key, login and uid to REHEARSE_SECRET (a mode-700 dir mounted only into probes).
    Commits. Run on `src` before `mig` is cloned, so the migrated copy inherits it.
REHEARSE_MODE = "snapshot": write a JSON snapshot to REHEARSE_OUT and roll back.
    Without REHEARSE_PLAN (the source side) it chooses the probe matrix; with REHEARSE_PLAN
    (a source snapshot) it probes exactly the source's matrix, so both sides have
    the same shape. Each side computes access through its own engine:
    19 via ir.model.access + ir.rule, 20 via ir.access (has_access/_filtered_access
    exist with the same contract in both).

Snapshot contents:
  roles      every active user (except the superuser), plus the public user and each website's public user;
             a user with several companies also as "UID@CID", once per company, with only CID selected
             (allowed_company_ids): UID alone is the default context, all of the user's companies
  models     every non-abstract, non-transient model backed by a table or SQL view,
             empty ones included (model-level access is what is compared on those).
             SQL views get record-level checks too: on 19->20 a view whose ids are
             row numbers can show a spurious widening, which must be investigated
  model_ids  ids per model (ranges)
  tables     {model: _table} of every non-abstract model of the registry, custom modules included
  access     [role][model][op] = [acl, accessible id ranges, raising id ranges].
             When the record-level check raises for the whole set, the set is
             bisected until every record either resolves or raises on its own, so
             one raising record cannot hide the others; the third item lists the
             records that raise on their own, as {exception name: id ranges}. ["ERR", exception name, None] when
             model-level access itself raises
             On the target, a plan model that is gone but has a successor in
             model_renames.tsv brings the successor into `models` (own name)
  company    [company][model.field] = {id: value} for sale_delay, qty_available
             and every company_dependent field of a model with rows
  pages      published, publicly visible website.page rows (+ "/" per website), and
             restricted ones (unpublished, not visible, inactive view, or a view
             visibility set) flagged "restricted": an anonymous visitor must keep
             getting the same answer for those
"""
import json
import time

OPS = ("create", "read", "write", "unlink")
REHEARSE_MODE = globals().get("REHEARSE_MODE")
REHEARSE_OUT = globals().get("REHEARSE_OUT")
REHEARSE_PLAN = globals().get("REHEARSE_PLAN")
REHEARSE_SECRET = globals().get("REHEARSE_SECRET")
REHEARSE_RENAMES = globals().get("REHEARSE_RENAMES", "/t/model_renames.tsv")


def read_renames(path):
    """model_renames.tsv: source model -> successor model ("-" when removed), with a reason."""
    out = {}
    for line in open(path):
        if line.strip() and not line.startswith("#"):
            src, dst, _reason = line.rstrip("\n").split("\t", 2)
            out[src] = dst
    return out


def _ranges(ids):
    out, start, prev = [], None, None
    for i in sorted(ids):
        if start is None:
            start = prev = i
        elif i == prev + 1:
            prev = i
        else:
            out.append([start, prev])
            start = prev = i
    if start is not None:
        out.append([start, prev])
    return out


VIEWS = set()  # SQL-view models, listed for the report (record-level access is compared on them too)


def _table_ids(Model):
    cr = env.cr
    cr.execute("SELECT relkind FROM pg_class WHERE oid = to_regclass(%s)", (Model._table,))
    row = cr.fetchone()
    if not row or row[0] not in ("r", "p", "v", "m"):
        return None
    if row[0] in ("v", "m"):
        VIEWS.add(Model._name)
    cr.execute(f'SELECT id FROM "{Model._table}" ORDER BY id')
    return [r[0] for r in cr.fetchall()]


def _plain(v):
    if hasattr(v, "_name") and hasattr(v, "ids"):
        return v.ids if len(v) != 1 else v.id
    if isinstance(v, float):
        return repr(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


# Odoo 20 evaluates some record rules record by record, each with a nested access check on a related
# record, so one _filtered_access call grows quadratically with its batch (16,000 account.move.line ids
# took over 60 s for one user). Record checks are independent, so asking in chunks changes no answer.
ACCESS_CHUNK = 2000


def _filtered(M, ids, op):
    """Accessible ids, and the ids whose record-level check raises on their own.

    Asked ACCESS_CHUNK ids at a time. A raising set is split in halves until each part
    resolves or is one record, so a record that makes the whole check raise cannot hide
    the access of the rest."""
    if len(ids) > ACCESS_CHUNK:
        acc, raising = [], []
        for i in range(0, len(ids), ACCESS_CHUNK):
            a, r = _filtered(M, ids[i:i + ACCESS_CHUNK], op)
            acc += a
            raising += r
        return acc, raising
    try:
        with env.cr.savepoint():
            return M.browse(ids)._filtered_access(op).ids, []
    except Exception as e:
        if len(ids) == 1:
            return [], [(ids[0], type(e).__name__)]
    half = len(ids) // 2
    a1, r1 = _filtered(M, ids[:half], op)
    a2, r2 = _filtered(M, ids[half:], op)
    return a1 + a2, r1 + r2


def keygen():
    users = env["res.users"].sudo().with_context(active_test=False)
    admin = env.ref("base.user_admin", raise_if_not_found=False)
    if admin and admin.active and not admin.share:
        user = admin
    else:
        user = users.search([("active", "=", True), ("share", "=", False), ("id", "!=", 1)], order="id", limit=1)
    assert user, "no active internal user to own the probe key"
    # scope None is what 19's own "New API Key" wizard stores, so the probe
    # behaves like the production keys do
    key = env["res.users.apikeys"].with_user(user).sudo()._generate(None, "rehearse-probe", None)
    env.cr.commit()
    for name, value in (("key", key), ("login", user.login), ("uid", str(user.id))):
        with open(f"{REHEARSE_SECRET}/{name}", "w") as f:
            f.write(value)
    print(f"REHEARSE-PROBE keygen: key created for uid {user.id}")


def snapshot():
    t0 = time.time()
    plan = json.load(open(REHEARSE_PLAN)) if REHEARSE_PLAN else None
    snap = {"version": __import__("odoo").release.version, "side": "dst" if plan else "src",
            "missing_models": [], "missing_fields": [], "seconds": {}}

    # ---- probe matrix
    if plan:
        models = list(plan["models"])
        renames = read_renames(REHEARSE_RENAMES)
        for name in plan["models"]:  # a successor stands in for a model gone on this side
            succ = renames.get(name)
            if name not in env.registry and succ and succ != "-" and succ in env.registry and succ not in models:
                models.append(succ)
        roles = plan["roles"]
        companies = plan["companies"]
        cd_fields = plan["company_fields"]
    else:
        models = []
        for name in sorted(env.registry):
            Model = env[name]
            if Model._abstract or Model._transient:
                continue
            if _table_ids(Model) is not None:
                models.append(name)
        Users = env["res.users"].sudo().with_context(active_test=False)
        # every user, not one per group set: a membership swap between two users
        # keeps the group counts and every group set, but changes who can do what
        roles = Users.search([("active", "=", True), ("id", "!=", 1)], order="id").ids
        public = env.ref("base.public_user", raise_if_not_found=False)
        if public and public.id not in roles:
            roles.append(public.id)
        # each website's own public user: anonymous visitors of that website run as it, not as
        # base.public_user; base.public_user stays as the fallback
        if "website" in env.registry:
            for wuid in env["website"].sudo().with_context(active_test=False).search([], order="id").user_id.ids:
                if wuid not in roles:
                    roles.append(wuid)
        # a user with several companies is also probed with each one selected alone ("UID@CID"): record rules
        # see company_id/company_ids from the selection, and the default context (UID) is all of them, main first
        for uid in list(roles):
            cids = Users.browse(uid).company_ids.ids
            if len(cids) > 1:
                roles += [f"{uid}@{cid}" for cid in sorted(cids)]
        companies = env["res.company"].sudo().with_context(active_test=False).search([], order="id").ids
        cd_fields = []
        for m, f in (("product.template", "sale_delay"), ("product.product", "qty_available")):
            if m in env.registry and f in env[m]._fields:
                cd_fields.append([m, f])
        for name in models:
            for fname, field in sorted(env[name]._fields.items()):
                if getattr(field, "company_dependent", False) and [name, fname] not in cd_fields:
                    cd_fields.append([name, fname])
    snap.update(models=models, roles=roles, companies=companies, company_fields=cd_fields)
    # every side lists its own active users: a user activated by the migration is outside the plan
    snap["active_users"] = env["res.users"].sudo().search([("active", "=", True)]).ids

    ids_by_model = {}
    for name in models:
        if name not in env.registry:
            snap["missing_models"].append(name)
            continue
        ids = _table_ids(env[name])
        ids_by_model[name] = ids or []
    snap["model_ids"] = {m: _ranges(i) for m, i in ids_by_model.items()}
    snap["views"] = sorted(VIEWS)
    # every concrete model's own table (a model may set _table), for the verifier's id diff of rows per model
    snap["tables"] = {name: env[name]._table for name in sorted(env.registry) if not env[name]._abstract}

    # ---- effective access
    t1 = time.time()
    access = {}
    role_groups = {}
    for role in roles:
        uid, _, cid = str(role).partition("@")
        uid, ctx = int(uid), {"active_test": False}
        user = env["res.users"].sudo().with_context(active_test=False).browse(uid)
        # a company the user lost on this side: the whole role is MISSING (the comparison FAILs it)
        if not user.exists() or (cid and int(cid) not in user.company_ids.ids):
            access[str(role)] = "MISSING"
            continue
        if cid:
            ctx["allowed_company_ids"] = [int(cid)]
        role_groups[str(role)] = sorted(user.all_group_ids.ids)
        cells = access[str(role)] = {}
        for name, ids in ids_by_model.items():
            row = cells[name] = {}
            for op in OPS:
                M = env[name].with_user(uid).with_context(**ctx)
                try:
                    with env.cr.savepoint():
                        acl = bool(M.browse().has_access(op))
                except Exception as e:
                    row[op] = ["ERR", type(e).__name__, None]
                    continue
                acc, raising = (_filtered(M, ids, op) if acl and ids else ([], []))
                by_exc = {}
                for i, exc in raising:
                    by_exc.setdefault(exc, []).append(i)
                row[op] = [acl, _ranges(acc), {exc: _ranges(i) for exc, i in sorted(by_exc.items())}]
            env.invalidate_all()
    snap["access"] = access
    snap["role_groups"] = role_groups
    snap["seconds"]["access"] = round(time.time() - t1, 1)

    # ---- company-dependent reads
    t2 = time.time()
    company = {}
    for cid in companies:
        per = company[str(cid)] = {}
        for m, f in cd_fields:
            if m not in env.registry or f not in env[m]._fields:
                if [m, f] not in snap["missing_fields"]:
                    snap["missing_fields"].append([m, f])
                continue
            ids = ids_by_model.get(m)
            if ids is None:
                ids = _table_ids(env[m]) or []
            recs = env[m].sudo().with_company(cid).with_context(allowed_company_ids=[cid], active_test=False).browse(ids)
            try:
                with env.cr.savepoint():
                    per[f"{m}.{f}"] = {str(r.id): _plain(r[f]) for r in recs}
            except Exception as e:
                per[f"{m}.{f}"] = {"ERR": type(e).__name__}
            env.invalidate_all()
    snap["company"] = company
    snap["seconds"]["company"] = round(time.time() - t2, 1)

    # ---- website page list
    pages = []
    if "website.page" in env.registry:
        Website = env["website"].sudo()
        default = Website.search([], order="sequence, id", limit=1)

        def host_of(site):
            dom = (site.domain or "").strip() if site else ""
            if not dom:
                return ""
            from urllib.parse import urlsplit
            return urlsplit(dom if "://" in dom else "http://" + dom).netloc
        for site in Website.search([], order="id"):
            pages.append({"id": 0, "url": "/", "website": site.id, "host": host_of(site)})
        for p in env["website.page"].sudo().with_context(active_test=False).search([], order="id"):
            if p.url == "/":
                continue
            view = p.view_id
            # restricted pages are probed too: one that turns public must be caught
            restricted = bool(not p.is_published or ("is_visible" in p._fields and not p.is_visible)
                              or not view.active or ("visibility" in view._fields and view.visibility))
            # a page shared by every website (no website_id) is asked on each of them:
            # another website's override must not stand in for the shared original
            for site in (p.website_id or Website.search([], order="id") or default):
                pages.append({"id": p.id, "url": p.url, "website": site.id, "host": host_of(site),
                              "restricted": restricted})
    snap["pages"] = pages
    snap["seconds"]["total"] = round(time.time() - t0, 1)
    with open(REHEARSE_OUT, "w") as f:
        json.dump(snap, f)
    env.cr.rollback()
    print(f"REHEARSE-PROBE snapshot {snap['side']}: {len(roles)} roles x {len(ids_by_model)} models x 4 ops, "
          f"{len(companies)} companies x {len(cd_fields)} fields, {len(pages)} pages "
          f"({sum(p.get('restricted', False) for p in pages)} restricted), "
          f"{len(snap['missing_models'])} missing models, {snap['seconds']}")


if REHEARSE_MODE == "keygen":
    keygen()
elif REHEARSE_MODE == "snapshot":
    snapshot()
else:
    raise SystemExit(f"REHEARSE_MODE must be keygen or snapshot, not {REHEARSE_MODE!r}")
