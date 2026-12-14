"""Model-free exact-asset inventory checks for the Windows packaging recipe."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("stage_makepad_resources.py")
spec = spec_from_file_location("stage_makepad_resources", SCRIPT)
stage = module_from_spec(spec)
spec.loader.exec_module(stage)


def identity(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def synthetic_pe(manifest):
    """An inert x64 PE-shaped byte fixture containing only a resource manifest."""
    pe_offset = 0x80
    raw_offset = 0x100
    section_offset = pe_offset + 24
    pe = bytearray(raw_offset)
    pe[:2] = b"MZ"
    struct.pack_into("<I", pe, 0x3C, pe_offset)
    pe[pe_offset : pe_offset + 4] = b"PE\0\0"
    struct.pack_into("<HH", pe, pe_offset + 4, 0x8664, 1)
    pe[section_offset : section_offset + 8] = b".makepad"
    struct.pack_into("<IIII", pe, section_offset + 8, len(manifest), 0, len(manifest), raw_offset)
    return bytes(pe) + manifest


class InventoryTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-package-inventory-")
        self.addCleanup(fixture.cleanup)
        self.payload = Path(fixture.name)
        self.desktop = self.payload / "mss-desktop.exe"
        self.licenses = self.payload / "licenses"
        self.licenses.mkdir()
        self.inventory = self.licenses / "COMPONENTS.json"

        names = list(stage.FONT_SHA256)
        self.fonts = {name: f"Inert fixture for {name}".encode() for name in names}
        approved = {name: identity(data)["sha256"] for name, data in self.fonts.items()}
        publisher = {name: approved[name] for name in stage.PUBLISHER_FONT_SHA256}
        for key, digests in (("FONT_SHA256", approved), ("PUBLISHER_FONT_SHA256", publisher)):
            patcher = patch.object(stage, key, digests)
            patcher.start()
            self.addCleanup(patcher.stop)

        manifest = "".join(
            ["format=makepad.font-assets.v1\n", "set=International\n"]
            + [f"asset={stage.FONT_DIR / name}\n" for name in names]
        ).encode("ascii")
        self.pe = synthetic_pe(manifest)
        self.desktop.write_bytes(self.pe)
        self.record = {
            "schema": "mss.preview.windows.notice-components.v1",
            "makepad_source_revision": stage.MAKEPAD_REV,
            "desktop_executable": identity(self.pe),
            "font_asset_manifest": {"set": "International", "sha256": identity(manifest)["sha256"]},
            "fonts": [],
        }
        for name, data in self.fonts.items():
            relpath = f"resources/{stage.FONT_DIR / name}"
            path = self.payload / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.record["fonts"].append({"path": relpath, **identity(data)})

    def invoke(self, *options):
        self.inventory.write_text(json.dumps(self.record), encoding="utf-8")
        out, err = StringIO(), StringIO()
        status = 0
        with (patch.object(sys, "argv", [str(SCRIPT), "--payload", str(self.payload), *options]),
              redirect_stdout(out), redirect_stderr(err)):
            try:
                stage.main()
            except SystemExit as error:
                status = error.code
        return status, out.getvalue(), err.getvalue()

    def assert_refused(self, reason):
        status, out, err = self.invoke("--verify")
        self.assertEqual(status, 1, err)
        self.assertEqual(out, "")
        self.assertIn(reason, err)

    def test_exact_payload_passes(self):
        status, out, err = self.invoke("--verify")
        self.assertEqual(status, 0, err)
        receipt = json.loads(out)
        self.assertEqual(receipt["desktop_sha256"], identity(self.pe)["sha256"])
        self.assertEqual(receipt["component_inventory_sha256"], identity(self.inventory.read_bytes())["sha256"])
        self.assertEqual(receipt["font_manifest_sha256"], self.record["font_asset_manifest"]["sha256"])

    def test_stale_desktop_refused_despite_matching_embedded_manifest_and_size(self):
        changed_pe = bytearray(self.pe)
        changed_pe[2] = 42
        self.desktop.write_bytes(changed_pe)
        self.assertEqual(stage.font_manifest(changed_pe), stage.font_manifest(self.pe))
        self.assert_refused("Desktop executable does not match")

    def test_desktop_size_refused_even_when_digest_matches(self):
        self.record["desktop_executable"]["bytes"] += 1
        self.assert_refused("Desktop executable does not match")

    def test_stale_font_manifest_refused(self):
        self.record["font_asset_manifest"]["sha256"] = "0" * 64
        self.assert_refused("font manifest does not match")

    def test_existing_staging_cli_preserves_asset_layout_and_receipt(self):
        checkout = self.payload / "checkout"
        checkout_fonts = checkout / "widgets" / "resources"
        checkout_fonts.mkdir(parents=True)
        publishers = self.payload / "publisher"
        publishers.mkdir()
        for name, data in self.fonts.items():
            source = publishers if name in stage.PUBLISHER_FONT_SHA256 else checkout_fonts
            (source / name).write_bytes(data)
            (self.payload / "resources" / stage.FONT_DIR / name).unlink()

        status, out, err = self.invoke(
            "--exe", str(self.desktop), "--makepad-checkout", str(checkout),
            "--publisher-fonts", str(publishers),
        )
        self.assertEqual(status, 0, err)
        receipt = json.loads(out)
        self.assertEqual(receipt["makepad_revision"], stage.MAKEPAD_REV)
        self.assertEqual(receipt["desktop_sha256"], identity(self.pe)["sha256"])
        self.assertEqual(len(receipt["resources"]), len(self.fonts))
        for name, data in self.fonts.items():
            self.assertEqual((self.payload / "resources" / stage.FONT_DIR / name).read_bytes(), data)

    def test_wrong_revision_refused(self):
        self.record["makepad_source_revision"] = "0" * 40
        self.assert_refused("Makepad revision")

    def test_missing_and_duplicate_font_inventory_entries_refused(self):
        fonts = self.record["fonts"]
        first, second, *rest = fonts
        for entries in (fonts[:-1], [first, first, *rest]):
            with self.subTest(font_paths=[item["path"] for item in entries]):
                self.record["fonts"] = entries
                self.assert_refused("font paths")

    def test_missing_and_changed_staged_font_refused(self):
        font = self.record["fonts"][0]
        path = self.payload / font["path"]
        path.unlink()
        self.assert_refused("cannot verify staged payload")
        data = b"Unapproved font bytes"
        path.write_bytes(data)
        self.assert_refused("does not match the approved")
        font.update(identity(data))
        self.assert_refused("does not match the approved")

    def test_font_inventory_hash_or_size_mismatch_refused(self):
        font = self.record["fonts"][0]
        original = font.copy()
        for key, value in (("sha256", "0" * 64), ("bytes", 99)):
            with self.subTest(field=key):
                font.update(original)
                font[key] = value
                self.assert_refused("does not match the component inventory")


if __name__ == "__main__":
    unittest.main()
