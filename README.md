# odoo-upgrade-rehearse

Rehearse an Odoo major-version upgrade on a **copy** of your database, then prove the migrated copy kept
your data, your files and your access rules. Default path: Odoo 19.0 to 20.0, with or without
[OpenUpgrade](https://github.com/OCA/OpenUpgrade).

**Rehearse on a copy, never on production.** The tool only ever restores a dump file into throwaway
containers on an internal Docker network. It never connects to the database the dump came from.

## What it proves

One run is a pipeline. Each stage is timed in `out/timings.tsv` and `out/report.md`.

1. **Isolation.** The run creates a Docker network with `--internal` and no host address on the bridge
   (`inhibit_ipv4`). An egress guard (`tools/egress_guard.py`) then runs a fixed probe set from that network:
   TCP to two external addresses (1.1.1.1:443, 8.8.8.8:53), one external name lookup, and 11 common TCP
   ports (SSH, mail, DNS, HTTP(S), Docker, PostgreSQL, Odoo, a local model server) on at most two host
   addresses on the bridge. If any probe answers, the run stops before Odoo boots. It is a probe set, not a
   scan of every port: the isolation itself comes from the network options.
2. **Neutralization, checked.** `sql/neutralize-copy.sql` turns off what reaches the outside world:
   crons, mail servers (and their user and password), fetchmail, automations, queued jobs, payment providers
   (and their key, secret, token and webhook columns), IAP accounts, credential-looking
   `ir.config_parameter` values, `*_url` parameters other than `report.url` (their host must end up a
   `.invalid` name), and password hashes. Token
   columns on records are nulled only for these: the Gmail and Outlook mail-server tokens, the Google and
   Microsoft calendar tokens, and any column ending in `refresh_token`. It also gives the copy a new
   `database.uuid`. `sql/neutralize-check.sql` then fails closed on anything left over.
   - **Left as they are:** `report.url` (the report renderer's own address), `smtp_host` (the server is
     off and has no credentials), outgoing `sms.sms` rows, portal `access_token` share links, and any other
     integration's access-token or API-key column. Nothing on the isolated network can reach those
     endpoints, but a copy you later move to a connected host still holds them: add your integrations to
     the gate's `neutralize_sql`.
   - This happens before the first boot and after the upgrade, because `-u` re-activates crons. It also
     happens on every scratch clone.
   - Your gate file can add its own SQL for your own integrations. That check must `RAISE` on the raw
     copy first, so it is proven able to fail.
3. **The upgrade itself.** `-u all` runs on the target image, optionally with OpenUpgrade. A preflight
   step first fails any module that is installed but missing from the addons path. Afterwards a failure
   list (`out/failures.json`) records every ERROR/CRITICAL line and every module not at the target series.
4. **Parity** (`tools/parity_verify.py`), source copy against migrated copy:
   - **Rows by id:** every model the source registers, compared by id even when the count is unchanged. A
     model empty on the source is compared too: each row it has on the target is a new id that must be
     explained. So is a model only the target registers (one the new version adds, such as 20.0's
     `ir.access`): every row it has is a new id. A new row is explained when `-u` created it as module data
     (an xmlid of an installed module, created after the upgrade started) or hangs it off such a row
     through its `res_model`/`res_id` (or `model`/`res_id`) pair: a message, attachment or follower of a
     module record. A cascade foreign key to module data is no owner: a copied row would pass.
     `ir.access` rows have one more explanation and lose the second: base 20.0's end-migration makes rows from
     your custom 19.0 ACLs and record rules, and the verifier reruns that `ir_access()` on the source's own
     data. The migrated rows must equal what it makes, by group, model, domain, operations and origin names
     (one row per group, model and domain): a row it does not make FAILs, and so does a row it makes that is
     absent. Where the migration's result depends on an unordered query (which ACL wrote a key last, whether
     a rule may build on a key another rule made), the rows may follow either reading; nothing else is let by.
     Its group or model is never treated as its owner. Each model is read from its own table (the probe
     snapshot lists every model's `_table`; without a probe, core's `ir_act_*` and the like come from a
     built-in map).
   - **Accounting:** posted debit, credit, balance and amount_currency per account, month, company and
     currency, plus each posted move's total.
   - **Stock:** each stock move's quantity, unit and state; quants; lots; BoM lines; units of measure.
   - **Audit:** messages and tracking values by id.
   - **Group membership:** users per group.
   - **Effective access:** each side's own ORM computes every (user, model, create/read/write/unlink)
     cell, and the two sides are compared cell by cell. A user with several companies is probed in the
     default context (all of them) and again with each company selected alone (role `UID@CID`, which
     only a `UID@CID` or `*` row of the TSVs covers). A primary company chosen first of several, and
     subsets of enabled companies, are not probed; an INFO line says so on every run.
   - **API keys:** a probe key made on the source authenticates on the target through XML-RPC and
     `/json/2`, and a wrong key is refused. Every key row (the probe key's too) keeps its owner, scope,
     expiry and hash.
   - **Company-dependent values:** read per company.
   - **Website:** published pages still answer 200, and restricted pages still refuse.
   - **Files:** every stored attachment's file exists with its sha1, on both sides, including
     attachments the upgrade creates.
   - **Subscriptions** (OCA `subscription_oca`): unchanged.
5. **Differences must be explained mechanically.** A gone or new id passes only if the upgrade log shows
   `-u` deleting or creating module data, or if an OpenUpgrade `removed_data.md` documents the deletion and
   that module's migration stage logged it. Anything else FAILs, and rows without an owner FAIL, except
   `ir.access` rows that 20.0's end-migration made from custom 19.0 access, each matched to the source's
   access data.
   The child rows `-u` makes through a parent that is not a `(res_model, res_id)` pair are derived exactly,
   one `counts: -u children: ...` line per class, where a missing row and a surplus row both FAIL: tracking
   values of `-u`'s own tracked writes (none on a message made before `mail_tracking` loads), the variants,
   website_sale extra image and image files of a product template `-u` creates, the attendances a calendar
   data record declares (pinned per xmlid in `U_CALENDAR_DATA`), and one primary calendar per internal user
   from OpenUpgrade's calendar post-migration.
   Each explained difference is listed on an INFO line. Two exceptions, both from
   `tools/model_renames.tsv`, are reported as INFO without a row comparison: a model the target removes
   outright, and a model merged into a successor that already had rows (see "What it does not prove").
6. **Access changes need a person.** A cell that **loses** access needs a row in your narrowings TSV.
   A cell that **gains** access needs a row in your widenings TSV, *signed* by the one name your gate file
   trusts (`decided-by: NAME YYYY-MM-DD`). An unsigned row excuses nothing.
7. **`--cannot-pass-proof`: the verifier is shown able to FAIL.** The tool tampers with one thing at a
   time. Each tamper must FAIL its own check line, a line that PASSes untampered. Tampers 1 (file), 2 (stock
   quantity) and 9 (subscription date) change the migrated database or its filestore in place and revert
   it; tamper 13 runs the verifier on the migrated database with a changed copy of the upgrade log; the
   others run in a scratch copy. The proof is judged only when the untampered parity PASSes;
   otherwise the report says "not judged". The tampers are:
   - a missing file (one whose `store_fname` has Odoo's own form, so the move stays in the filestore)
   - a changed stock quantity
   - a deleted posted journal item
   - a widened access row
   - a revoked API key
   - a changed company value
   - an unpublished page
   - a restricted page made public
   - a moved subscription next invoice date
   - a deleted owner-less partner
   - a deleted live attachment
   - a changed kept company-dependent value
   - two removed_data.md tampers
   - a row planted in a model only the target has (an `ir.access` copy of a module row, without its xmlid)
   - a copy of a row whose cascade foreign key points at module data (no xmlid)
   - a forged `Migrated from v19 (<a custom source ACL>)` row for a group that ACL does not give (SKIP when
     the source has no custom ACL)
   - three shapes only a rebuild of `ir_access()` catches: a read row and the write row under a rule's
     domain merged into one unrestricted row, a create row from a rule no ACL grants create, and a module
     ACL padded with a custom one (each SKIPs when the source lacks its rows)
   - the child rows `-u` makes (each SKIPs when `-u` made none): a tracking value deleted or planted, a
     variant deleted or planted, an extra image's file deleted or planted, an attendance of a calendar `-u`
     loaded deleted or changed, a primary calendar deleted or planted for a share user, a calendar `-u` loaded
     deleted with its attendances, and the same wrong image_256 rendition on a template and its extra image

   After the last tamper, the untampered verifier must PASS again. That also shows the in-place tampers
   were reverted.

A run that boots a source image other than a dated build (a `pin=` naming a floating tag such as
`odoo:19.0` does not make it one), or other than your gate file's `pin=` (with its
registry host, and its `@sha256:` digest if the pin carries one; pull a digest-pinned source image before
the run, since the digest is read from the local image), is
reported as **CONTROL, NOT A GATE**. So is a run whose gate check SQL cannot fail. It still gives a
verdict, but that verdict does not prove the build your production runs.

## What it does not prove

- **That your business processes work on the new version.** Parity is about data and access, not about
  workflows. Put your own checks in a gate hook (`hook=`), and click through the copy yourself.
- **Custom code.** You pass your ported addons with `--addons`. The rehearsal shows how they upgrade the
  data. It does not review them.
- **Anything about production timing beyond this copy.** The report gives wall-clock seconds per stage on
  the machine that ran it.
- **Signing, payments, e-invoicing or any other integration against the outside world.** Those are
  neutralized on purpose.
- **Known limitations of the parity gate** are listed in [known-limitations.md](known-limitations.md): the
  shapes it does not catch yet (false PASS) and the ones it reports wrongly (false FAIL).
- **Known limitation:** the company-dependent check reads values per record, and does not yet consult the
  id explanations. A record the upgrade deletes on purpose therefore shows up there as "missing", even
  when the counts line explains it.
- **Known limitation: removed and merged models.** `tools/model_renames.tsv` lists 19.0 models that 20.0
  removes (`-`: `account.group`, `product.template.attribute.exclusion`, `stock.scrap`) and models merged
  into a successor (`res.bank` into `res.partner.bank`). A removed model's rows, and a merged model's rows
  when the successor already had rows, are reported on an INFO line with their count and are not compared.
  For `res.bank` the merge copies each bank's name, BIC and address onto the accounts that pointed to it,
  and creates no rows. So parity does not prove those rows survived in their new form; check them yourself
  (for example in a gate hook) if you have them.

## Quick start

Requirements: bash, Docker, and python3 on the host (for a few small helpers). Everything else runs in
the official `odoo` and `postgres` images.

```bash
# 1. a dump and a filestore of the database you want to rehearse (taken the way you take backups)
pg_dump -Fc -d mydb -f mydb.dump
tar -czf mydb-filestore.tar.gz -C ~/.local/share/Odoo/filestore mydb

# 2. OpenUpgrade 20.0 and openupgradelib checkouts
git clone -b 20.0 https://github.com/OCA/OpenUpgrade
git clone https://github.com/OCA/openupgradelib

# 3. the rehearsal
bin/odoo-upgrade-rehearse --label try1 --dump mydb.dump --filestore mydb-filestore.tar.gz \
  --from 19.0 --to 20.0 --from-image odoo:19.0-20260723 --to-image odoo:20.0 \
  --openupgrade ./OpenUpgrade --oulib ./openupgradelib --cannot-pass-proof
```

Exit 0 means parity PASS and every requested proof held. Exit 1 means anything else. Exit 2 means a bad
argument or gate file, and nothing was started.

Read `out/report.md` first, then `out/parity.txt`. The output lands in
`~/.local/share/odoo-upgrade-rehearse/rehearse-try1/out` (`PREFIX-LABEL`, with `--prefix` defaulting to
`rehearse`), or under `REHEARSE_HOME` if you set it.

Your own addons go on `--addons DIR[:DIR]` (ported code, target side) and `--src-addons DIR[:DIR]` (the
code production runs today).

`bin/odoo-upgrade-rehearse --help` lists every option.

## The gate file: everything specific to your copy

Keep the gate file and the files it names next to your copy's runbook, not in this tool. The file is
parsed, never sourced. Its format is `key=value`. Paths are absolute or relative to the gate file. See
the header of `bin/odoo-upgrade-rehearse` for the exact rules.

```ini
# the source build production runs
pin=odoo:19.0-20260723
# your integrations' credentials and endpoints
neutralize_sql=neutralize-mine.sql
# must RAISE on a leftover (and on the raw copy)
neutralize_check_sql=check-mine.sql
# defines hook(); your business checks after parity (a container it starts carries
# --label "$run_label", so cleanup removes it)
hook=hook.sh
# documented access losses (role: uid, uid@company or *)
narrowings=narrowings.tsv
# access gains, each signed by...
widenings=widenings.tsv
# ...this name: "decided-by: jane.doe 2026-11-23"
signer=jane.doe
# data fixes production gets before its final dump
pre_src_sql=fix-before-dump.sql
# modules the upgrade must add
install=my_new_module
```

## Worked example: an Odoo demo database

`examples/demo/make-demo-db.sh` builds an Odoo 19 database to rehearse on, from Odoo's own demo data plus a
few synthetic records that no module owns (`seed_demo.py`). It holds no real data.

```bash
examples/demo/make-demo-db.sh ./demo                                  # with Odoo demo data
DEMO=0 examples/demo/make-demo-db.sh ./demo-nd                        # without (closer to production)
bin/odoo-upgrade-rehearse --label demo --dump demo-nd/demo.dump --filestore demo-nd/demo-filestore.tar.gz \
  --from-image odoo:19.0-20260723 --to-image odoo:20.0 \
  --openupgrade ./OpenUpgrade --oulib ./openupgradelib \
  --gate-file examples/demo/gate.conf --cannot-pass-proof
```

These are the results on odoo:19.0-20260723 to odoo:20.0 (image 0550719a), using an OpenUpgrade 20.0
checkout with the modules `contacts,mail,account,sale_management,stock,website`. The first row was rerun
at this revision; the other two are from the repository's first revision and were not rerun.

| Database | Parity | Cannot-pass proof | Why |
|---|---|---|---|
| `DEMO=0` + seed, `examples/demo/gate.conf` | **PASS**: 34 pass, 0 fail, 4 skip, 6 info | **held**: each tamper that ran FAILed its own check line, then the restored copy PASSed again; tampers 8, 9 and 17-32 SKIP (no restricted page, no subscriptions, no custom ACL, and `-u` made none of the child rows they need) | 5 access narrowings that 20.0's rules make are documented in `examples/demo/narrowings.tsv`, each citing the 20.0 file that removes the access |
| `DEMO=0` + seed, no gate file | FAIL: 29 pass, 1 fail | not judged (needs a PASS baseline) | the same 5 narrowings, undocumented |
| with Odoo demo data | FAIL: 23 pass, 7 fail | not judged | see below |

**Why the run with demo data FAILs.** Two real effects of upgrading a database that carries demo data:

- **Demo records disappear.** `-u` deletes 19.0 demo records that 20.0 no longer ships. Some of those
  deletes fail on a foreign key, yet the record's chatter messages are already gone (for example
  messages 322 and 323, whose partners 24 and 32 survive). The verifier reports them as unexplained deletions.
- **Access gains for the demo user.** The demo user gains access in 20.0 to `sale.order`, `mail.message`,
  `mail.activity` and `res.users`. These are widenings, and only a signed row in your widenings file can
  accept them.

Both effects are what this tool is for: decide them before you upgrade. They are also why the worked
example uses `DEMO=0`. A production database loads no demo data.

`examples/demo/gate.conf` shows each gate key at work:

- **A neutralization the copy needs** (`neutralize-emails.sql`). Its check (`check-emails.sql`) RAISEs on
  the raw copy, as it must, then passes after every neutralization.
- **A business hook** (`hook.sh`): every sale order and invoice keeps its state.
- **The access TSVs.** The widenings file has no rows.

## Tests

```bash
REHEARSE_TEST_PG="host=127.0.0.1 user=postgres password=... dbname=postgres" bash tests/run-tests.sh
```

The database tests need a throwaway PostgreSQL whose user may `CREATE DATABASE`. The runner fails if any
test skips, so a green run means every test ran. CI (`.github/workflows/ci.yml`) runs the suite against a
`postgres:16` service. It does not run a rehearsal, which needs a Docker host and a copy.

## Layout

| Path | What |
|---|---|
| `bin/odoo-upgrade-rehearse` | the pipeline (bash) |
| `bin/hooks.sh` | the hook stages (sourced) |
| `sql/` | neutralization and its fail-closed check |
| `tools/parity_verify.py` | the verifier |
| `tools/probe_odoo.py`, `tools/http_probe.py` | ORM and HTTP probes, run on throwaway clones |
| `tools/egress_guard.py`, `tools/preflight_modules.py`, `tools/failure_list.py`, `tools/pick_tamper.py` | helpers |
| `tools/model_renames.tsv`, `tools/expected_renames.tsv` | 19.0 to 20.0 model and unit renames the verifier accepts |
| `examples/demo/` | the worked example |

## License

AGPL-3.0-or-later, the same as OpenUpgrade. See `LICENSE`.
