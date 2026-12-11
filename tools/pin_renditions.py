#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rendition pins: the sha1 of every image.mixin rendition of each product.template data record's image.

Runs inside the TARGET image (the one the -u runs in), with no database: python3 -I pin_renditions.py IMAGE_ID OUT.json
ADDONS_PATH. For every module on ADDONS_PATH (comma-separated, first directory wins, as Odoo resolves modules), it reads
the manifest's data and demo XML files, and for each <record model="product.template"> whose image_1920 field names a
file= it computes what Odoo stores: image_1920 = image_process(file bytes, size=(1920, 1920), verify_resolution=True),
and each related rendition (image_1024 ... image_128) = image_process(image_1920's value, size=(N, N), ...), which is
what the Image field's _process_related does with the related value. The sha1 of those bytes is the stored
ir.attachment checksum. The pins come from the module's own data file and the image's own code, never from the target
database, so a rendition -u stored wrong on a template and on its extra image alike still differs from its pin.

Output: {"image": IMAGE_ID, "templates": {"module.xmlid": {rendition: sha1}}, "unpinned": {"module.xmlid": reason}}.
A record this cannot reproduce (no file, a webp file, two different images for one xmlid) is unpinned, so the verifier
FAILs a -u template of it that holds image files rather than trusting the target."""
import ast
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET

RENDITIONS = (("image_1920", 1920), ("image_1024", 1024), ("image_512", 512), ("image_256", 256), ("image_128", 128))


def modules(addons_path):
    """{module: its directory}, the first directory of ADDONS_PATH that holds it"""
    out = {}
    for root in [p for p in addons_path.split(",") if p]:
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if name not in out and os.path.isfile(os.path.join(path, "__manifest__.py")):
                out[name] = path
    return out


def image_records(mods):
    """[(xmlid, file path or None, where)] for each product.template record with an image_1920 field, in load order"""
    out = []
    for mod, path in sorted(mods.items()):
        with open(os.path.join(path, "__manifest__.py")) as f:
            manifest = ast.literal_eval(f.read())
        for rel in list(manifest.get("data", [])) + list(manifest.get("demo", [])):
            if not rel.endswith(".xml") or not os.path.isfile(os.path.join(path, rel)):
                continue
            for rec in ET.parse(os.path.join(path, rel)).iter("record"):
                if rec.get("model") != "product.template" or not rec.get("id"):
                    continue
                xid = rec.get("id") if "." in rec.get("id") else f"{mod}.{rec.get('id')}"
                for field in rec.findall("field"):
                    if field.get("name") == "image_1920":
                        ref = field.get("file")
                        target = None
                        if ref and ref.split("/", 1)[0] in mods and "/" in ref:
                            target = os.path.join(mods[ref.split("/", 1)[0]], ref.split("/", 1)[1])
                        out.append((xid, target, f"{mod}/{rel}"))
    return out


def renditions(data, process):
    """{rendition: sha1} of what Odoo stores for image bytes DATA, PROCESS being odoo.tools.image.image_process"""
    main = process(data, size=(1920, 1920), verify_resolution=True)
    out = {}
    for field, n in RENDITIONS:
        out[field] = hashlib.sha1(main if n == 1920 else process(main, size=(n, n), verify_resolution=True)).hexdigest()
    return out


def pins(image_id, addons_path, process):
    templates, unpinned = {}, {}
    for xid, path, where in image_records(modules(addons_path)):
        if xid in unpinned:
            continue
        if not path or not os.path.isfile(path):
            reason = f"{where}: image_1920 names no file on the addons path"
        else:
            with open(path, "rb") as f:
                data = f.read()
            if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                reason = f"{where}: a webp image (Odoo does not resize it here)"
            else:
                got = renditions(data, process)
                if templates.get(xid, got) == got:
                    templates[xid] = got
                    continue
                reason = f"{where}: another image than an earlier record of the same xmlid"
        templates.pop(xid, None)
        unpinned[xid] = reason
    return {"image": image_id, "templates": templates, "unpinned": unpinned}


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: pin_renditions.py IMAGE_ID OUT.json ADDONS_PATH")
    from odoo.tools.image import image_process  # noqa: PLC0415 (only inside the Odoo image)
    out = pins(sys.argv[1], sys.argv[3], image_process)
    with open(sys.argv[2], "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
    print(f"rendition pins for {out['image']}: {len(out['templates'])} templates pinned, {len(out['unpinned'])} unpinned"
          + "".join(f"\n  unpinned {k}: {v}" for k, v in sorted(out["unpinned"].items())))


if __name__ == "__main__":
    main()
