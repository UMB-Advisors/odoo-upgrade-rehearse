# SPDX-License-Identifier: AGPL-3.0-or-later
# Piped into `odoo shell` by make-demo-db.sh: synthetic records that no module owns (no xmlid), so the
# rehearsal's cannot-pass proof has non-module targets. Demo data only; prints ids and counts, never values.
import base64

partner = env["res.partner"].create({"name": "Rehearsal Seed Customer", "is_company": True})
att = env["ir.attachment"].create({
    "name": "seed-note.txt", "res_model": "res.partner", "res_id": partner.id,
    "datas": base64.b64encode(b"a file the upgrade must keep, byte for byte\n"),
})
vals = {"name": "Rehearsal Seed Widget", "list_price": 42.5, "standard_price": 17.25}
if "is_storable" in env["product.product"]._fields:
    vals.update(type="consu", is_storable=True)
product = env["product.product"].create(vals)
print(f"SEED partner {partner.id} attachment {att.id} (stored {bool(att.store_fname)}) product {product.id}")
if "account.move" in env:
    move = env["account.move"].create({
        "move_type": "out_invoice", "partner_id": partner.id,
        "invoice_line_ids": [(0, 0, {"product_id": product.id, "quantity": 3, "price_unit": 42.5})],
    })
    move.action_post()
    print(f"SEED invoice {move.id} state {move.state}")
if "sale.order" in env:
    so = env["sale.order"].create({"partner_id": partner.id,
                                   "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 2})]})
    so.action_confirm()
    print(f"SEED sale order {so.id} state {so.state}, {len(so.picking_ids)} pickings")
    if product.type == "consu" and "stock.picking" in env:
        for picking in so.picking_ids:
            for move in picking.move_ids:
                move.quantity = move.product_uom_qty
            picking.button_validate()
            print(f"SEED picking {picking.id} state {picking.state}")
env.cr.commit()
print("SEED DONE")
