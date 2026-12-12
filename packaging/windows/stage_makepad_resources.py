"""Stage pinned Makepad fonts or verify the staged Desktop and font inventory."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import struct


MAKEPAD_REV = "130be1d0318adcf69453d925342607466353152c"
FONT_DIR = PurePosixPath("makepad_widgets/resources")
FONT_SHA256 = {
    "IBMPlexSans-Text.ttf": "8c358c56c56f76a28cecb8ca10734c1c9cafa01a752dc8364b9ef7de412437dc",
    "IBMPlexSans-SemiBold.ttf": "391bd290357cb19bacccd66dc82f3213e0c66c34025a4dd3e15c49d3db7c585e",
    "IBMPlexSans-Italic.ttf": "21effb0b8dabbbd6548db1c581c68c6335f6ffaabd6946a6a73ade24dec050eb",
    "IBMPlexSans-BoldItalic.ttf": "451f1e35cf09ef4411c9f38e7eb7d4967aef427c52e048dff26cc36393937882",
    "LiberationMono-Regular.ttf": "3e396ddd3d1c7d3dca1fb16dd64802b32f295f856ac10c0c1f2ab1c738196045",
    "fa-solid-900.ttf": "d2f0593540b0e33ba6de255a54f272d466e31144806956bea8cfdbf7edffc9bd",
    "LXGWWenKaiRegular.ttf": "0819604ad9357afbc6e7cc097328a16ed85143ee0848ffda09fda35a30da6506",
    "LXGWWenKaiBold.ttf": "7a356605eb36c92e29cc64090e2856e4675694572a2ae4da84adbadffecae907",
    "NotoColorEmoji.ttf": "39ee3c587e10e89669b9ff32703261d10d5f9c4dd5ad147b6b5a1c5200591817",
}


# Exact unmodified publisher binaries for the corresponding Makepad asset slots.
PUBLISHER_FONT_SHA256 = {
    "IBMPlexSans-Italic.ttf": "395956f8597ccfedf776655f7e23288a4d039e22c1c5ac8f05fb688d98eec933",
    "IBMPlexSans-BoldItalic.ttf": "bd996b25c7e82c8aa8afd0913fdcc593f62ef1976ad1aba81f311c9f2195bc01",
    "LiberationMono-Regular.ttf": "f2b83c763e8afd21709333370bed4774337fae82267937e2b5aea7e2fbd922c1",
    "fa-solid-900.ttf": "af19d135d3a935b3ebfbd80320716ffe1202052c5f68dc2c5f1abc57005ac605"
}


def font_manifest(pe):
    pe_offset = struct.unpack_from("<I", pe, 0x3C)[0]
    if pe[:2] != b"MZ" or pe[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        raise ValueError("expected a Windows PE executable")
    machine, count = struct.unpack_from("<HH", pe, pe_offset + 4)
    if machine != 0x8664:
        raise ValueError("expected the Windows x64 Desktop executable")

    optional_size = struct.unpack_from("<H", pe, pe_offset + 20)[0]
    first_section = pe_offset + 24 + optional_size
    for index in range(count):
        offset = first_section + index * 40
        if pe[offset : offset + 8] != b".makepad":
            continue
        virtual_size, _, raw_size, raw_offset = struct.unpack_from("<IIII", pe, offset + 8)
        if virtual_size > raw_size or raw_offset + raw_size > len(pe):
            raise ValueError("invalid .makepad section bounds")
        manifest = pe[raw_offset : raw_offset + virtual_size]
        lines = manifest.decode("ascii").splitlines()
        expected = ["format=makepad.font-assets.v1", "set=International"]
        expected.extend(f"asset={FONT_DIR / name}" for name in FONT_SHA256)
        if lines != expected:
            raise ValueError("unexpected Makepad asset manifest; review the WiX resources and notices")
        return manifest
    raise ValueError("Desktop PE is missing the .makepad resource manifest")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def stage(exe, checkout, publisher_fonts, payload):
    desktop = exe.read_bytes()
    manifest = font_manifest(desktop)
    assets = {}
    for name, expected_hash in FONT_SHA256.items():
        if name in PUBLISHER_FONT_SHA256:
            source = publisher_fonts / name
            expected_hash = PUBLISHER_FONT_SHA256[name]
        else:
            source = checkout / "widgets" / "resources" / name
        data = source.read_bytes()
        if sha256(data) != expected_hash:
            raise ValueError(f"{name} does not match the approved source SHA-256")
        assets[name] = data

    directory = payload / "resources" / FONT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in assets.items():
        (directory / name).write_bytes(data)

    return {
        "makepad_revision": MAKEPAD_REV,
        "desktop_sha256": sha256(desktop),
        "font_manifest_sha256": sha256(manifest),
        "resources": [
            {
                "path": f"resources/{FONT_DIR / name}",
                "bytes": len(data),
                "sha256": sha256(data),
                "source": "publisher" if name in PUBLISHER_FONT_SHA256 else "makepad",
            }
            for name, data in assets.items()
        ],
    }


def matches_inventory_file(entry, size, digest):
    return (isinstance(entry, dict) and type(entry.get("bytes")) is int
            and entry["bytes"] == size and entry.get("sha256") == digest)


def verify_staged(payload):
    """Check that the staged Desktop and nine fonts match the supplied inventory."""
    inventory_data = (payload / "licenses" / "COMPONENTS.json").read_bytes()
    inventory = json.loads(inventory_data)
    if not isinstance(inventory, dict) or inventory.get("schema") != "mss.preview.windows.notice-components.v1":
        raise ValueError("invalid component inventory schema")
    if inventory.get("makepad_source_revision") != MAKEPAD_REV:
        raise ValueError("component inventory has a different declared Makepad revision")

    desktop = (payload / "mss-desktop.exe").read_bytes()
    desktop_digest = sha256(desktop)
    if not matches_inventory_file(inventory.get("desktop_executable"), len(desktop), desktop_digest):
        raise ValueError("Desktop executable does not match the component inventory")
    manifest_digest = sha256(font_manifest(desktop))
    font_metadata = inventory.get("font_asset_manifest")
    if (not isinstance(font_metadata, dict) or font_metadata.get("set") != "International"
            or font_metadata.get("sha256") != manifest_digest):
        raise ValueError("embedded font manifest does not match the component inventory")

    files = {f"resources/{FONT_DIR / name}": PUBLISHER_FONT_SHA256.get(name, digest)
             for name, digest in FONT_SHA256.items()}
    entries = inventory.get("fonts")
    if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("path"), str) for entry in entries):
        raise ValueError("invalid component inventory font paths")
    by_path = {entry["path"]: entry for entry in entries}
    if len(by_path) != len(entries) or by_path.keys() != files.keys():
        raise ValueError("component inventory font paths do not match the required assets")
    resources = []
    for relative, expected_hash in files.items():
        data = (payload / relative).read_bytes()
        actual_hash = sha256(data)
        if actual_hash != expected_hash:
            raise ValueError(f"{relative} does not match the approved font")
        if not matches_inventory_file(by_path[relative], len(data), actual_hash):
            raise ValueError(f"{relative} does not match the component inventory")
        resources.append({"path": relative, "bytes": len(data), "sha256": actual_hash})

    return {
        "makepad_revision_declared": inventory["makepad_source_revision"],
        "desktop_sha256": desktop_digest,
        "desktop_bytes": len(desktop),
        "font_manifest_sha256": manifest_digest,
        "component_inventory_sha256": sha256(inventory_data),
        "resources": resources,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="check the staged assets against COMPONENTS.json")
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--makepad-checkout", type=Path)
    parser.add_argument("--publisher-fonts", type=Path)
    parser.add_argument("--payload", type=Path, required=True)
    args = parser.parse_args()
    stage_inputs = (args.exe, args.makepad_checkout, args.publisher_fonts)
    if args.verify:
        if any(value is not None for value in stage_inputs):
            parser.error("--verify takes only --payload")
        try:
            receipt = verify_staged(args.payload)
        except (OSError, ValueError, struct.error) as error:
            parser.exit(1, f"cannot verify staged payload: {error}\n")
    else:
        if any(value is None for value in stage_inputs):
            parser.error("staging requires --exe, --makepad-checkout and --publisher-fonts")
        try:
            receipt = stage(*stage_inputs, args.payload)
        except (OSError, ValueError, struct.error) as error:
            parser.exit(1, f"cannot stage Makepad resources: {error}\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
