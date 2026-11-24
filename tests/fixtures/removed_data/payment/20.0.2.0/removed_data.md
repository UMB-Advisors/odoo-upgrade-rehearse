# payment 20.0.2.0: data this migration removes on purpose

For tools that compare a 19.0 database with its migrated 20.0 copy (row counts,
attachments, many2many rows). Everything below is removed by design; anything else
missing is a defect.

payment.method ids are not stable across databases, so the removed rows are defined by
sets computed per database pair (`sets:` below):

- **P** (`absent_on_target: payment_method`) = the `payment_method.id` values present in
  the 19.0 database and absent from the migrated one. These are the rows
  `post-migration.py` (`_unlink_obsolete_methods`) deletes: methods with no provider
  left in 20.0 (only linked to placeholders of uninstalled provider modules, or to
  nothing), and hand-made duplicates merged into another row by `pre-migration.py`
  (`_deduplicate_codes`). A fresh 20.0 database has none of them; each provider module
  creates its own methods on install.

Kept rows keep their id (the keeper of each method) and their `supported_country_ids` /
`supported_currency_ids` rows. A method split across providers gets new ids for its
other rows, with copies of its images and country/currency rows; those are additions,
not removals (`additions:` below, over **N** (`absent_on_source: payment_method`), the
ids present only in the migrated database, and **NP**, the same for payment_provider:
providers created by 20.0 data).

Schema: `sets` maps a name to `{absent_on_target: <table>}` (ids of the 19.0 table
missing on 20.0) or `{absent_on_source: <table>}` (ids of the 20.0 table missing on
19.0). In `removed`, `where` is a SQL predicate over the 19.0 (source) row; in
`additions`, over the 20.0 (target) row. Both may use `IN <set>`. `obsolete_tables`
lists tables a parity tool must not compare.

```yaml
sets:
  P: {absent_on_target: payment_method}
  N: {absent_on_source: payment_method}
  NP: {absent_on_source: payment_provider}
removed:
  - table: payment_method
    where: "id IN P"
    reason:
      obsolete or merged payment method, deleted by payment 20.0.2.0 post-migration
  - table: ir_attachment
    where:
      "res_model = 'payment.method' AND res_field IN ('image', 'image_payment_form') AND
      res_id IN P"
    reason:
      image fields of a deleted payment.method (two attachments per method), removed by
      the ORM unlink or, for code 'unknown', in SQL with the file marked for garbage
      collection
  - table: payment_method_res_country_rel
    where: "payment_method_id IN P"
    reason:
      supported_country_ids rows of a deleted payment.method (FK ON DELETE CASCADE)
  - table: payment_method_res_currency_rel
    where: "payment_method_id IN P"
    reason:
      supported_currency_ids rows of a deleted payment.method (FK ON DELETE CASCADE)
  - table: ir_model_data
    where: "model = 'payment.method' AND res_id IN P"
    reason: xmlids of a deleted payment.method
  - table: ir_model_data
    where: "model = 'payment.method' AND module = 'payment'"
    reason:
      20.0 payment defines no payment methods; kept rows take the xmlid of their
      provider module's 20.0 data (e.g. payment_stripe.payment_method_card) or keep none
      (pre-migration _method_xmlids)
additions:
  - table: payment_method
    where:
      "id IN N AND NOT EXISTS (SELECT 1 FROM ir_model_data d WHERE d.model =
      'payment.method' AND d.res_id = payment_method.id)"
    reason:
      split copy of a 19.0 method shared by several providers, one row per extra
      provider (pre-migration _copy_rows); its provider is a 19.0 row
  - table: payment_method
    where:
      "id IN N AND EXISTS (SELECT 1 FROM ir_model_data d WHERE d.model =
      'payment.method' AND d.res_id = payment_method.id)"
    reason:
      created by 20.0 module data with its xmlid (e.g.
      payment_custom.payment_method_pay_on_invoice, left inactive; new methods of
      installed provider modules)
  - table: ir_attachment
    where:
      "res_model = 'payment.method' AND res_field IN ('image', 'image_payment_form') AND
      res_id IN N"
    reason:
      image fields of a split copy (copied from the kept row) or of a method created by
      20.0 module data
  - table: payment_method_res_country_rel
    where: "payment_method_id IN N"
    reason: supported_country_ids rows copied to a split copy
  - table: payment_method_res_currency_rel
    where: "payment_method_id IN N"
    reason: supported_currency_ids rows copied to a split copy
  - table: payment_provider
    where:
      "id IN NP AND EXISTS (SELECT 1 FROM ir_model_data d WHERE d.model =
      'payment.provider' AND d.res_id = payment_provider.id)"
    reason:
      created by 20.0 payment data with its xmlid (placeholders of provider modules new
      in 20.0, payment.payment_provider_pay_on_invoice, archived)
  - table: ir_attachment
    where: "res_model = 'payment.provider' AND res_field = 'image_128' AND res_id IN NP"
    reason: logo of a provider created by 20.0 payment data
obsolete_tables:
  - table: payment_method_payment_provider_rel
    reason: >-
      19.0 many2many payment.provider.payment_method_ids / payment.method.provider_ids;
      20.0 replaces it with payment.method.provider_id (many2one, required) and a
      one2many on payment.provider. Nothing reads the table in 20.0. It is not dropped,
      so it keeps the rows of kept methods and loses those of P by cascade; do not
      compare it.
```
