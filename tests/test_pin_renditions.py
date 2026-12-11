# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools/pin_renditions.py: the rendition pins come from the modules' own data files and the image's own image_process.

What must hold, or a pin vouches for nothing:
- every product.template data (or demo) record whose image_1920 names a file= is pinned under module.xmlid;
- image_1920 is the file processed at 1920, and each smaller rendition is image_1920's value processed at its size
  (the Image field's _process_related), not a resize of the next rendition;
- a module is the first one the addons path holds, and a file= resolves through that module's directory;
- a record it cannot reproduce (no file, a webp image, two different images for one xmlid) is unpinned, never pinned.
The real image_process is checked inside the target Odoo image against hand-computed pins; here it is a stand-in."""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import pin_renditions as pr  # noqa: E402


def process(data, size, verify_resolution):
    """a stand-in image_process: a size at or above the input's 'width' keeps the bytes (as Odoo keeps a small image)"""
    assert verify_resolution is True
    width = int(data.split(b":", 1)[0])
    return data if size[0] >= width else b"%d:" % size[0] + data


def sha(b):
    return hashlib.sha1(b).hexdigest()


class TestPins(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t)

    def module(self, root, name, data=(), demo=(), files=None):
        path = os.path.join(self.t, root, name)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "__manifest__.py"), "w") as f:
            f.write(repr({"name": name, "data": list(data), "demo": list(demo)}))
        for rel, body in (files or {}).items():
            os.makedirs(os.path.dirname(os.path.join(path, rel)), exist_ok=True)
            with open(os.path.join(path, rel), "wb") as f:
                f.write(body if isinstance(body, bytes) else body.encode())
        return os.path.join(self.t, root)

    @staticmethod
    def record(xid, file=None, model="product.template"):
        img = f'<field name="image_1920" type="bytes" file="{file}"/>' if file else '<field name="name">x</field>'
        return f'<record id="{xid}" model="{model}"><field name="name">X</field>{img}</record>'

    def xml(self, *records):
        return '<?xml version="1.0"?><odoo><data noupdate="1">' + "".join(records) + "</data></odoo>"

    def test_a_template_record_is_pinned_from_its_file(self):
        small, big = b"300:small", b"3000:big"
        root = self.module("a", "shop", data=["data/d.xml"], demo=["data/demo.xml"], files={
            "data/d.xml": self.xml(self.record("donation", "shop/static/d.png"), self.record("other.ext", "shop/static/b.png"),
                                   self.record("partner", "shop/static/d.png", model="res.partner"), self.record("plain")),
            "data/demo.xml": self.xml(self.record("demo_product", "shop/static/b.png")),
            "static/d.png": small, "static/b.png": big})
        out = pr.pins("sha256:x", root, process)
        self.assertEqual(out["image"], "sha256:x")
        self.assertEqual(sorted(out["templates"]), ["other.ext", "shop.demo_product", "shop.donation"])
        self.assertEqual(out["templates"]["shop.donation"], {f: sha(small) for f, _n in pr.RENDITIONS[:2]}
                         | {"image_512": sha(small), "image_256": sha(b"256:" + small), "image_128": sha(b"128:" + small)})
        # a large image: image_1920 is the resize, and each rendition resizes image_1920's value (not the file, not the
        # next rendition)
        main = b"1920:" + big
        self.assertEqual(out["templates"]["shop.demo_product"],
                         {"image_1920": sha(main), "image_1024": sha(b"1024:" + main), "image_512": sha(b"512:" + main),
                          "image_256": sha(b"256:" + main), "image_128": sha(b"128:" + main)})

    def test_the_first_addons_dir_holding_a_module_wins(self):
        first = self.module("first", "shop", data=["d.xml"], files={"d.xml": self.xml(self.record("t", "shop/i.png")),
                                                                     "i.png": b"10:one"})
        second = self.module("second", "shop", data=["d.xml"], files={"d.xml": self.xml(self.record("t", "shop/i.png")),
                                                                       "i.png": b"10:two"})
        self.assertEqual(pr.pins("i", f"{first},{second}", process)["templates"]["shop.t"]["image_1920"], sha(b"10:one"))

    def test_what_cannot_be_reproduced_is_unpinned(self):
        root = self.module("a", "shop", data=["d.xml", "e.xml"], files={
            "d.xml": self.xml(self.record("nofile", "shop/missing.png"), self.record("webp", "shop/w.webp"),
                              self.record("twice", "shop/i.png"), self.record("same", "shop/i.png")),
            "e.xml": self.xml(self.record("twice", "shop/j.png"), self.record("same", "shop/i.png")),
            "i.png": b"10:one", "j.png": b"10:two", "w.webp": b"RIFF\x00\x00\x00\x00WEBPVP8 "})
        out = pr.pins("i", root, process)
        self.assertEqual(sorted(out["templates"]), ["shop.same"])
        self.assertEqual(sorted(out["unpinned"]), ["shop.nofile", "shop.twice", "shop.webp"])


if __name__ == "__main__":
    unittest.main()
