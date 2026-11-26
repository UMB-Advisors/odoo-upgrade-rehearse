# Known limitations of odoo-upgrade-rehearse 0.x

These are the shapes the parity gate does not yet catch, or catches wrongly. They are
open in this release.

- A "false PASS" row means a migration that is wrong in that shape still passes the gate.
- A "false FAIL" row means the gate reports FAIL on a correct migration (noise, not a miss).
- Rows marked "plausible" were reasoned from the code and not reproduced.

## High

| # | Shape | Effect |
|---|---|---|
| 1 | Tracking history is derived from the target, so a tracking message deleted by the migration still passes | false PASS |
| 2 | Tracking date and datetime values, and many2one names, are not compared | false PASS |
| 3 | A lost `-u` template gives "0 expected" instead of a missing expectation | false PASS |
| 4 | A variant's active state and its combination links are not read | false PASS |
| 5 | Variant exclusions are not filtered | false PASS |
| 6 | Whether a `-u` template gets an extra image follows website_sale's state on the target and the presence of its table (each rendition's content is pinned from the target image's data files) | false PASS (plausible) |
| 7 | An image with no content passes | false PASS |
| 8 | An extra image is matched by its name, which must equal the template's name on the target, and by sequence -1, so a migration that renames the template and its extra image together still passes | false PASS (plausible) |
| 9 | A planted xmlid exempts a surplus `ir.access` row from being explained | false PASS |
| 10 | The target's group graph (implied groups) is accepted as the reference | false PASS |
| 11 | A company context that exists only on the target is not flagged; primary-company coverage of the company-context line is missing | false PASS |
| 12 | Custom `ir.actions.*` models are not handled as their own subtype | false PASS |
| 13 | `gone()` takes the table name from the model name rather than from the source | false PASS |
| 14 | A bundle row with NULL/NULL keys passes | false PASS |
| 15 | The calendar fallback parameter (default privacy), the partner name and a share user's pointer are read from the target | false PASS |
| 16 | A neutralized end equal to reset passes | false PASS (plausible) |
| 17 | An always-line with no active values is reported as covered | false PASS (plausible) |
| 18 | Rows whose `res_model`/`res_id` point at a record with no creation evidence are accepted | false PASS |

## Medium

| # | Shape | Effect |
|---|---|---|
| 19 | `move_aside` does not move root ancestors, so the tamper-1 race is closed only for the leaf and the shard | false PASS on the tamper proof |
| 20 | A failed proof-selector query reads as an empty result. Where an empty result is a SKIP (tampers 1-3, 8, 9, 11, 13, 14, 16 and 18-31, tamper 7's website check, and the first checks of tampers 15 and 17), the tamper SKIPs instead of FAILing. Where it is not (tampers 4, 6, 10 and 12, the row picks of tampers 15 and 17, and tamper 22's new id), it counts as not FAILing, so the proof fails; tamper 17's own free-slot test reads a failed lookup as a free slot. Tamper 32 counts a failed query as not FAILing, except its source `to_regclass('product_image')` probe: when that probe fails, the cutoff stays 0 and any extra image on the migrated copy is a candidate for the tamper, as long as its template has an xmlid and both the template and the image have an image_256 attachment row | false PASS on the tamper proof |
| 21 | The tracking cutoff compares the transaction start (`create_date`) with a log line; telling per-write availability needs a captured write log | unclear |
| 22 | Two checks fail closed on a correct migration | false FAIL |
| 23 | Attendance name, `week_type` and sequence are not compared | false PASS |
| 24 | Per-operation origin picks admit names that no scan order writes (group, model, domain and operations stay exact) | false PASS |
| 25 | One more check fails closed on a correct migration | false FAIL |
| 26 | A `-u` template with image files has no rendition pin when its image cannot be reproduced from a `file=` of a product.template XML data record: an image set from code (no such record), a `file=` that names no file on the addons path, a webp file, or an xmlid whose records name different images (data and demo files of every module on the addons path count, installed or not). Such a template FAILs, unless another of its xmlids has a pin | false FAIL |
| 27 | Rendition pins are computed with the target image's own `image_process`: they check what `-u` stored, not Odoo's resize code itself | out of scope |
| 28 | On the demo copy tampers 23-24 SKIP because `-u` made no variant for a new template without attribute lines; tampers 25-26 SKIP after their lookup fails (the copy has no `product_image` table, row 20); tamper 32 SKIPs because `-u` made no extra image. Their proof needs a copy where `-u` makes both | no proof on the demo copy |
| 29 | A `-u` template with no rendition pin and no image files gets no image check (its variants are still compared), so a migration that drops every image attachment row of a template whose image cannot be pinned (row 26), and leaves no extra image of it either, still passes | false PASS (plausible) |
| 30 | A rendition pin entry that is neither a mapping nor JSON null (for example a string) stops the verifier with an exception when a checked template selects it: the lines of the checks before it are printed, but no PARITY line and no JSON report. A JSON null entry is read as no pin: the template FAILs when it holds image files (row 26) and gets no image check when it holds none (row 29); that case gives a verdict | fails closed, no verdict |
| 31 | Tamper 32 copies the image_128 file over image_256; when a template's two renditions are identical that changes nothing, parity correctly PASSes the scratch copy, and the tamper proof fails | false FAIL on the tamper proof |

## Planted rows

Rows planted on purpose to defeat the gate (rather than produced by a migration bug)
are outside what the gate is built to catch. Shapes of that kind found so far are
tracked as hardening work, not as limitations of a normal rehearsal.
