"""Model-free tests for addressed resize and its pixel-frame postcondition."""

import base64
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
from random import Random
import sqlite3
import struct
import sys
import tempfile
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib


helpers = os.environ.get("MSS_TEST_HELPERS")
if helpers:
    sys.path.insert(0, helpers)
tools = Path(os.environ.get("MSS_TEST_TOOLS", Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(tools))

from mss_profiles import _rename_opened_file, _set_file_information, hold_regular_read
from mss_shared import Store
from mss_universal import App, RemoteShutdown, Router, ToolFailure, TransportFailure, json_bytes, local_path, result_json, write_capture_receipt


WINDOW = 17
PID = 201
START = [320, 240]
REQUESTED = [641, 360]
OBSERVED = [640.8, 360]
PIXELS = [801, 450]


def window_status(points, pixels, pid=PID):
    return {"pid": pid, "app": "app.exe", "w": [{"i": WINDOW, "sz": points, "px": pixels, "dpi": 1.25}]}


def png_chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def png_bytes(width, height, *, shade=0x80, rgba=False):
    header = struct.pack(">IIBBBBB", width, height, 8, 6 if rgba else 0, 0, 0, 0)
    pixel = bytes([shade, shade, shade, 0xff] if rgba else [shade])
    scanlines = (b"\x00" + pixel * width) * height
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
            + png_chunk(b"IDAT", zlib.compress(scanlines)) + png_chunk(b"IEND", b""))


def png_with_16bit_samples(width, height, samples, *, transparent=None):
    color = {1: 0, 3: 2}[len(samples)]
    header = struct.pack(">IIBBBBB", width, height, 16, color, 0, 0, 0)
    pixel = struct.pack(f">{len(samples)}H", *samples)
    key = b"" if transparent is None else png_chunk(b"tRNS", struct.pack(f">{len(samples)}H", *transparent))
    rows = (b"\0" + pixel * width) * height
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header) + key
            + png_chunk(b"IDAT", zlib.compress(rows)) + png_chunk(b"IEND", b""))


def indexed_png_bytes(width, height, depth, palette_size, scanlines, *, interlaced=False, split=False):
    header = struct.pack(">IIBBBBB", width, height, depth, 3, 0, 0, int(interlaced))
    compressed = zlib.compress(scanlines)
    parts = (b"", compressed[:5], compressed[5:-1], compressed[-1:] + b"\0\0") if split else (compressed,)
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header) + png_chunk(b"PLTE", bytes(3 * palette_size))
            + b"".join(png_chunk(b"IDAT", part) for part in parts) + png_chunk(b"IEND", b""))


def png_with_exif_orientation(png, orientation):
    # Little-endian TIFF with one SHORT Orientation entry and no next IFD.
    tiff = bytes.fromhex("49492a000800000001001201030001000000")
    tiff += struct.pack("<H", orientation) + bytes(6)
    return png[:33] + png_chunk(b"eXIf", tiff) + png[33:]


class ResizePeer:
    def __init__(self):
        self.process = SimpleNamespace(poll=lambda: None)
        self.calls = []
        self.statuses = [window_status(START, [400, 300]), window_status(OBSERVED, PIXELS),
                         window_status(OBSERVED, PIXELS)]
        self.ack = {"resize": REQUESTED}
        self.frame_window = WINDOW
        self.frame_pixels = PIXELS
        self.corrupt_file = False

    def call(self, name, args, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        self.calls.append((name, dict(args)))
        if name == "ui__status":
            return result_json(self.statuses.pop(0))
        if name == "ui__resize":
            if isinstance(self.ack, Exception):
                raise self.ack
            return result_json(self.ack)
        if name == "ui__grab":
            image = png_bytes(*self.frame_pixels)
            Path(args["out"]).write_bytes(image if not self.corrupt_file else b"wrong content")
            result = result_json({"png": args["out"], "w": self.frame_window,
                                  "sz": self.frame_pixels, "capture_kind": "pixels"})
            result["content"].append({"type": "image", "mimeType": "image/png",
                                      "data": base64.b64encode(image).decode("ascii")})
            return result
        raise AssertionError(f"Unexpected call {name}")


class ResizeTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-resize-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        directory = self.root / "app_resize"
        self.app = App("todo", "app_resize", directory)
        self.app.artifacts.mkdir(parents=True)
        sessions = directory / "sessions"
        session = sessions / "fixture"
        session.mkdir(parents=True)
        self.app.plan = SimpleNamespace(access="semantic", session_root=sessions, app_image=directory / "app.exe",
                                       app_sha256="a" * 64, remote_sha256="b" * 64,
                                       profile_sha256="c" * 64, makepad_revision="d" * 40, build_id="baseline")
        self.app.identity = {"app_pid": PID, "app_birth_utc": "2026-11-11T00:00:00Z",
                             "app_image": str(self.app.plan.app_image), "session_id": "fixture"}
        receipt = self.app.identity | {"status": "READY", "profile_sha256": self.app.plan.profile_sha256,
                                       "app_sha256": self.app.plan.app_sha256,
                                       "remote_sha256": self.app.plan.remote_sha256,
                                       "makepad_revision_declared": self.app.plan.makepad_revision}
        (session / "session.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.app.native_tools = {"ui__resize", "ui__status", "ui__grab"}
        self.app.state = "READY"
        self.peer = self.app.peer = ResizePeer()
        self.store_path = self.root / "control.sqlite3"
        self.store = Store(self.store_path, "owner", {"pid": 1, "birth": 100, "windows_session": 1}, lambda _: True)
        self.store.publish(self.app.app_id, {"state": "READY", "profile": "todo"})
        self.router = Router.__new__(Router)
        self.router.initialized = True
        self.router.apps = {self.app.app_id: self.app}
        self.router.shared = self.store
        self.app.check_capture_storage = lambda directory, deadline: self.router.check_capture_storage(
            directory, deadline)

    def resize(self, *, admitted_at=None, **overrides):
        arguments = {"app_id": self.app.app_id, "w": WINDOW, "width": REQUESTED[0], "height": REQUESTED[1]}
        response = self.router.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "mss_resize", "arguments": arguments | overrides},
        }, admitted_at=admitted_at)
        return response["result"]

    def assert_error(self, result, code):
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], code)

    def attach_participant_for_resize(self):
        self.store.share(self.app.app_id, "control")
        member = Store(self.store_path, "participant", {"pid": 2, "birth": 200, "windows_session": 1},
                       lambda _: True)
        member.attach(self.app.app_id)
        self.router.shared = member
        self.app.participant = True

    def test_revoked_resize_control_during_preflight_refuses_before_dispatch(self):
        self.attach_participant_for_resize()
        native = self.peer.call

        def revoke_after_status(name, args, **options):
            result = native(name, args, **options)
            if name == "ui__status":
                self.store.share(self.app.app_id, "read")
            return result

        with patch.object(self.peer, "call", side_effect=revoke_after_status):
            result = self.resize()
        self.assert_error(result, "CONTROL_REQUIRED")
        op = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("FAILED", "NOT_APPLIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.retained_captures, 0)
        self.assertEqual(self.app.state, "READY")

    def test_revoked_resize_read_access_after_dispatch_keeps_outcome_unknown(self):
        self.attach_participant_for_resize()
        native = self.peer.call

        def revoke_after_resize(name, args, **options):
            result = native(name, args, **options)
            if name == "ui__resize":
                self.store.share(self.app.app_id, "private")
            return result

        with patch.object(self.peer, "call", side_effect=revoke_after_resize):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        op = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.retained_captures, 0)

    def test_revoked_resize_read_access_after_frame_validation_refuses_publication(self):
        self.attach_participant_for_resize()
        verify = self.app.verify_capture

        def revoke_after_verify(*args, **kwargs):
            result = verify(*args, **kwargs)
            self.store.share(self.app.app_id, "private")
            return result

        with patch.object(self.app, "verify_capture", side_effect=revoke_after_verify):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        op = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertTrue(any(self.app.artifacts.glob("*.png")), "already captured fixture kept for diagnostics")
        self.assertEqual(self.app.retained_captures, 1)

    def test_participant_resize_keeps_frame_when_control_becomes_read(self):
        self.attach_participant_for_resize()
        self.app.profile = "rudraoffice"
        self.app.native_tools.update({"ui__activity", "ui__key", "ui__mouse"})
        native = self.peer.call

        def downgrade_after_resize(name, args, **options):
            result = native(name, args, **options)
            if name == "ui__resize":
                self.store.share(self.app.app_id, "read")
            return result

        with patch.object(self.peer, "call", side_effect=downgrade_after_resize):
            result = self.resize()
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["code"], "RESIZED")
        self.assertIs(data.get("human_view_resize"), False)
        self.assertIs(data.get("human_view_control"), False)
        op = self.store.operation(self.app.app_id, data["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("APPLIED", "VERIFIED"))
        self.assertEqual(self.router.shared.require_observation_access(self.app.app_id), ("READY", False))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(len(list(self.app.artifacts.glob("*.json"))), 1)
        self.assertEqual(hashlib.sha256(Path(data["png"]).read_bytes()).hexdigest(), data["sha256"])

    def test_participant_resize_reports_verified_control_for_human_view(self):
        self.attach_participant_for_resize()
        self.app.profile = "rudraoffice"
        self.app.native_tools.update({"ui__activity", "ui__key", "ui__mouse"})

        result = self.resize(preview=True)

        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertIs(data.get("human_view_resize"), True)
        self.assertIs(data.get("human_view_control"), True)
        op = self.store.operation(self.app.app_id, data["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("APPLIED", "VERIFIED"))

    def test_unapplied_resize_refuses_publication_when_read_grant_lost(self):
        self.attach_participant_for_resize()
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        verify = self.app.verify_capture

        def revoke_after_verify(*args, **kwargs):
            result = verify(*args, **kwargs)
            self.store.share(self.app.app_id, "private")
            return result

        with patch.object(self.app, "verify_capture", side_effect=revoke_after_verify):
            result = self.resize()
        self.assert_error(result, "NOT_ATTACHED")
        op = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("FAILED", "NOT_APPLIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

    def test_late_resize_preserves_pending_detach_fence(self):
        self.attach_participant_for_resize()
        self.router.pending_memberships = set()
        native = self.peer.call

        def detach_during_resize(name, args, **options):
            result = native(name, args, **options)
            if name == "ui__resize":
                with self.assertRaises(ToolFailure) as failure:
                    self.router.detach(self.app.app_id)
                self.assertEqual(failure.exception.code, "CLEANUP_PENDING")
            return result

        with (patch.object(self.peer, "call", side_effect=detach_during_resize),
              patch.object(self.router, "closing_attachment_peers", return_value=nullcontext()),
              patch.object(self.router.shared, "detach", side_effect=sqlite3.OperationalError("fixture"))):
            result = self.resize()

        self.assert_error(result, "OUTCOME_UNKNOWN")
        op = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize"])
        self.assertEqual(self.app.detach_membership, "ACTIVE")
        self.assertEqual(self.app.state, "DETACHING")
        with self.assertRaises(ToolFailure) as failure:
            self.router.get_app(self.app.app_id)
        self.assertEqual(failure.exception.code, "CLEANUP_PENDING")
        self.assertIs(self.router.get_app(self.app.app_id, allow_detaching=True), self.app)
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_resize_verifies_rounded_layout_and_matching_pixels(self):
        result = self.resize()
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["code"], "RESIZED")
        self.assertEqual((data["app_id"], data["w"]), (self.app.app_id, WINDOW))
        self.assertEqual((data["layout_size"], data["dpi"], data["sz"]), (OBSERVED, 1.25, PIXELS))
        self.assertEqual(data["status"], window_status(OBSERVED, PIXELS))
        self.assertEqual(data["native_ack"], {"resize": REQUESTED})
        self.assertEqual(data["effect"], "VERIFIED")
        self.assertEqual(self.store.operation(self.app.app_id, data["operation_id"])["effect"], "VERIFIED")
        path = Path(data["png"])
        self.assertEqual(path.parent, self.app.artifacts)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), data["sha256"])
        self.assertEqual([p["type"] for p in result["content"]], ["text"])
        self.assertEqual(self.peer.calls[:3], [
            ("ui__status", {}), ("ui__resize", {"w": 641, "h": 360, "window": WINDOW}), ("ui__status", {}),
        ])
        self.assertEqual(self.peer.calls[3:], [
            ("ui__grab", {"w": WINDOW, "scale": 1, "out": str(path)}), ("ui__status", {}),
        ])

    def test_resize_rechecks_geometry_after_png_verification(self):
        verify = self.app.verify_capture
        changed = window_status([320.4, 180], PIXELS)
        changed["w"][0]["dpi"] = 2.5

        def verify_then_change(*args, **kwargs):
            captured = verify(*args, **kwargs)
            # The native pixels are unchanged, but the matching layout and DPI are gone.
            self.peer.statuses[:] = [changed]
            return captured

        with patch.object(self.app, "verify_capture", side_effect=verify_then_change):
            result = self.resize()

        self.assert_error(result, "OUTCOME_UNKNOWN")
        self.assertNotIn("png", result["structuredContent"])
        self.assertEqual(self.peer.statuses, [])
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        [diagnostic] = self.app.artifacts.glob("*.png")
        self.assertEqual(diagnostic.read_bytes(), png_bytes(*PIXELS))

        native_calls = self.peer.calls.copy()
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.peer.calls, native_calls)
        self.assertEqual([name for name, _ in native_calls if name != "ui__status"],
                         ["ui__resize", "ui__grab"])
        self.assertEqual(len(self.store.operations(self.app.app_id)), 1)


    def resize_after_slow_geometry_read(self):
        clock = 100.0
        call = self.peer.call

        def read_then_expire(name, arguments, **options):
            nonlocal clock
            result = call(name, arguments, **options)
            if name == "ui__status":
                clock += 1.0
            return result

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=read_then_expire)):
            return self.resize(queue_timeout_ms=100)

    def test_ordinary_resize_checks_original_deadline_after_geometry_read(self):
        with patch("mss_universal.MAX_RETAINED_CAPTURES", 1):
            for _ in range(2):
                self.peer.calls.clear()
                self.peer.statuses = [window_status(START, [400, 300])]
                result = self.resize_after_slow_geometry_read()
                self.assert_error(result, "DEADLINE_EXPIRED")
                fields = result["structuredContent"]
                self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_APPLIED"))
                op = self.store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((op["state"], op["code"], op["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                self.assertEqual(self.peer.calls, [("ui__status", {})])
                self.assertEqual(list(self.app.artifacts.iterdir()), [])
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")

            self.peer.calls.clear()
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            verified = self.resize()
            self.assertFalse(verified["isError"], verified)
            self.assertEqual(verified["structuredContent"]["effect"], "VERIFIED")
            self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
            self.assertEqual(self.app.retained_captures, 1)
            png = Path(verified["structuredContent"]["png"])
            self.assertTrue(png.is_file())
            self.assertTrue(png.with_suffix(".json").is_file())

    def test_resize_initial_status_refused_before_first_byte_leaves_no_capture(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        clock = 100.0
        call = self.peer.call

        def expire_before_first_status_write(name, args, **options):
            nonlocal clock
            if name == "ui__status":
                clock += 1.0
                deadline = options.get("dispatch_deadline")
                if deadline is not None and clock >= deadline:
                    raise ToolFailure("DEADLINE_EXPIRED", "Fixture expired before status write")
            return call(name, args, **options)

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=expire_before_first_status_write)):
            result = self.resize(queue_timeout_ms=100)

        self.assert_error(result, "DEADLINE_EXPIRED")
        fields = result["structuredContent"]
        self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_APPLIED"))
        receipt = self.store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.retained_captures, 0)
        self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")

    def test_resize_keeps_post_dispatch_proof_after_queue_deadline(self):
        clock = 100.0
        exchanges = []
        call = self.peer.call

        def advance_after_resize(name, args, **options):
            nonlocal clock
            exchanges.append((name, options.get("dispatch_deadline"), options.get("reply_deadline")))
            result = call(name, args, **options)
            if name == "ui__resize":
                clock += 1.0
            return result

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=advance_after_resize)):
            result = self.resize(queue_timeout_ms=100)

        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["effect"], "VERIFIED")
        self.assertEqual(exchanges, [
            ("ui__status", 100.1, None),
            ("ui__resize", 100.1, None),
            ("ui__status", None, None),
            ("ui__grab", None, None),
            ("ui__status", None, None),
        ])

    def test_resize_counts_time_spent_in_authorization_before_enqueue(self):
        permission = self.store.permission
        clock = 100.0
        waits = []

        def slow_permission(*args, **kwargs):
            nonlocal clock
            waits.append(kwargs.get("timeout"))
            result = permission(*args, **kwargs)
            if len(waits) == 1:
                clock += 0.25
            return result

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.store, "permission", side_effect=slow_permission)):
            result = self.resize(queue_timeout_ms=100)

        self.assert_error(result, "DEADLINE_EXPIRED")
        self.assertEqual(result["structuredContent"]["effect"], "NOT_DISPATCHED")
        self.assertNotIn("operation_id", result["structuredContent"])
        self.assertEqual(len(waits), 1)
        self.assertAlmostEqual(waits[0], 0.1)
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_resize_preserves_executor_admission_timestamp(self):
        with (patch("mss_shared.monotonic", return_value=100.0),
              patch("mss_universal.monotonic", return_value=100.0)):
            expired = self.resize(admitted_at=99.8, queue_timeout_ms=100)
            self.assert_error(expired, "DEADLINE_EXPIRED")
            self.assertEqual(expired["structuredContent"]["effect"], "NOT_DISPATCHED")
            self.assertNotIn("operation_id", expired["structuredContent"])
            self.assertEqual(self.peer.calls, [])
            self.assertEqual(self.store.operations(self.app.app_id), [])

            verified = self.resize(admitted_at=99.95, queue_timeout_ms=100)
            self.assertFalse(verified["isError"], verified)
            fields = verified["structuredContent"]
            self.assertEqual(fields["effect"], "VERIFIED")
            operation = self.store.operation(self.app.app_id, fields["operation_id"])
            self.assertAlmostEqual(operation["deadline"], 100.05)

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing is required")
    def test_capture_holds_verified_png_until_receipt_publication(self):
        cases = (("mss_grab", False, False), ("mss_grab", True, False),
                 ("mss_resize", False, True), ("mss_resize", False, False),
                 ("mss_resize", True, False))
        for trial, (name, preview, changed) in enumerate(cases):
            with self.subTest(name=name, preview=preview, changed=changed):
                if trial:
                    self.doCleanups()
                    self.setUp()
                current = window_status(OBSERVED, PIXELS)
                args = {"app_id": self.app.app_id, "w": WINDOW, "preview": preview}
                if name == "mss_resize":
                    args.update(width=REQUESTED[0], height=REQUESTED[1])
                    self.peer.statuses = [window_status(START, [400, 300]), current, current] if changed else [current] * 2
                else:
                    self.app.read_peer = self.peer
                    self.peer.statuses = [current] * 2
                record = self.app.record_capture
                write_allowed = []
                replacements = []
                alternate = self.root / "alternate.png"
                alternate.write_bytes(png_bytes(*PIXELS, shade=1))

                def inspect_and_publish(output, metadata, digest, **options):
                    self.assertEqual(output.parent, self.app.artifacts)
                    self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), digest)
                    try:
                        with output.open("r+b"):
                            write_allowed.append(True)
                    except PermissionError:
                        write_allowed.append(False)
                    try:
                        os.replace(alternate, output)
                        replacements.append(True)
                    except PermissionError:
                        replacements.append(False)
                    record(output, metadata, digest, **options)

                with patch.object(self.app, "record_capture", side_effect=inspect_and_publish) as publish:
                    result = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": name, "arguments": args}})["result"]
                self.assertFalse(result["isError"], result)
                publish.assert_called_once()
                self.assertEqual(write_allowed, [False])
                self.assertEqual(replacements, [False])
                frame = result["structuredContent"]
                output = Path(frame["png"])
                receipt = json.loads(output.with_suffix(".json").read_bytes())
                with output.open("r+b") as released:
                    self.assertEqual(hashlib.sha256(released.read()).hexdigest(), frame["sha256"])
                self.assertEqual(receipt["sha256"], frame["sha256"])
                self.assertEqual(receipt["w"], WINDOW)
                self.assertEqual(sum(method == "ui__resize" for method, _ in self.peer.calls), int(changed))

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing is required")
    def test_resize_capture_pin_releases_when_receipt_write_fails(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    self.doCleanups()
                    self.setUp()
                else:
                    self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                entered = []

                def fail_capture_receipt(path, record, **options):
                    self.assertEqual(path.parent, self.app.artifacts)
                    output = path.with_suffix(".png")
                    with self.assertRaises(PermissionError), output.open("r+b"):
                        pass
                    entered.append(output)
                    raise OSError("fixture capture receipt write failed")

                with patch("mss_universal.write_capture_receipt", side_effect=fail_capture_receipt):
                    result = self.resize()
                code = "OUTCOME_UNKNOWN" if changed else "CAPTURE_UNVERIFIED"
                state = "OUTCOME_UNKNOWN" if changed else "FAILED"
                effect = "NOT_VERIFIED" if changed else "NOT_APPLIED"
                self.assert_error(result, code)
                output, = entered
                with output.open("r+b") as released:
                    self.assertEqual(released.read(), png_bytes(*PIXELS))
                self.assertFalse(output.with_suffix(".json").exists())
                fields = result["structuredContent"]
                receipt = self.store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]), (state, code, effect))
                self.assertEqual(self.app.state, "OUTCOME_UNKNOWN" if changed else "READY")
                self.assertEqual(sum(method == "ui__resize" for method, _ in self.peer.calls), int(changed))

    def test_capture_rejects_a_same_digest_file_at_another_opened_path(self):
        for trial, different_directory in enumerate((False, True)):
            with self.subTest(different_directory=different_directory):
                if trial:
                    self.doCleanups()
                    self.setUp()
                self.app.read_peer = self.peer
                self.peer.statuses = [window_status(OBSERVED, PIXELS)]
                alternate_dir = self.root if different_directory else self.app.artifacts
                output_paths = []
                alternate_paths = []
                call = self.peer.call

                def materialize_fixture(name, args, **options):
                    result = call(name, args, **options)
                    if name == "ui__grab":
                        output = Path(args["out"])
                        alternate = (alternate_dir / output.name if different_directory
                                     else output.with_name("another-capture.png"))
                        alternate.write_bytes(output.read_bytes())
                        output_paths.append(output)
                        alternate_paths.append(alternate)
                    return result

                def observe_leaf(value, *, directory=False):
                    if not directory and output_paths and Path(value) == output_paths[0]:
                        return local_path(alternate_paths[0])
                    return local_path(value, directory=directory)

                with (patch.object(self.peer, "call", side_effect=materialize_fixture),
                      patch("mss_universal.local_path", side_effect=observe_leaf)):
                    result = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW}},
                    })["result"]
                self.assert_error(result, "CAPTURE_UNVERIFIED")
                output, = output_paths
                alternate, = alternate_paths
                self.assertEqual(output.read_bytes(), alternate.read_bytes())
                self.assertFalse(output.with_suffix(".json").exists())
                with alternate.open("r+b"):
                    pass
                self.assertEqual(self.app.state, "READY")

    def test_grab_refuses_a_late_hardlink_to_another_png(self):
        self.app.read_peer = self.peer
        protected = self.root / "separately-owned.png"
        linked_bytes = png_bytes(*PIXELS, shade=0x41)
        protected.write_bytes(linked_bytes)
        outputs = []
        call = self.peer.call

        def grab(preview):
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            arguments = {"app_id": self.app.app_id, "w": WINDOW}
            if preview:
                arguments["preview"] = True
            return self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_grab", "arguments": arguments}})["result"]

        def materialize_link(name, args, **options):
            result = call(name, args, **options)
            if name == "ui__grab":
                output = Path(args["out"])
                output.unlink()
                os.link(protected, output)
                outputs.append(output)
                result["content"][-1]["data"] = base64.b64encode(linked_bytes).decode("ascii")
            return result

        for preview in (False, True):
            with self.subTest(preview=preview):
                control = grab(preview)
                self.assertFalse(control["isError"], control)
                current = Path(control["structuredContent"]["png"])
                current_receipt = current.with_suffix(".json")
                self.assertEqual(current.stat().st_nlink, 1)
                self.assertEqual(hashlib.sha256(current.read_bytes()).hexdigest(),
                                 json.loads(current_receipt.read_bytes())["sha256"])
                previous_receipt = current_receipt.read_bytes()

                self.peer.calls.clear()
                with patch.object(self.peer, "call", side_effect=materialize_link):
                    rejected = grab(preview)
                output = outputs[-1]
                self.assertTrue(output.samefile(protected))
                self.assertEqual(protected.read_bytes(), linked_bytes)
                self.assert_error(rejected, "CAPTURE_UNVERIFIED")
                self.assertNotIn("png", rejected["structuredContent"])
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])
                self.assertEqual(current_receipt.read_bytes(), previous_receipt)
                if not preview:
                    self.assertFalse(output.with_suffix(".json").exists())
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_unchanged_geometry_still_supplies_verified_frame_after_read(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        result = self.resize_after_slow_geometry_read()
        self.assertFalse(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("UNCHANGED", "APPLIED", "VERIFIED"))
        self.assertIsNone(fields["native_ack"])
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        png = Path(fields["png"])
        self.assertEqual(hashlib.sha256(png.read_bytes()).hexdigest(), fields["sha256"])

    def test_unchanged_resize_journal_loss_does_not_quarantine(self):
        finish = self.store.finish

        for committed in (False, True):
            with self.subTest(committed=committed):
                self.peer.calls.clear()
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2

                def interrupted(*args, **kwargs):
                    if committed:
                        finish(*args, **kwargs)
                    raise sqlite3.OperationalError("synthetic completion result unavailable")

                with patch.object(self.store, "finish", side_effect=interrupted) as persist:
                    outcome = self.resize()
                persist.assert_called_once()
                fields = outcome["structuredContent"]
                op = self.store.operation(self.app.app_id, fields["operation_id"])
                if committed:
                    self.assertFalse(outcome["isError"], outcome)
                    self.assertEqual((fields["code"], fields["effect"]), ("UNCHANGED", "VERIFIED"))
                    self.assertEqual((op["state"], op["code"], op["effect"]), ("APPLIED", "UNCHANGED", "VERIFIED"))
                else:
                    self.assert_error(outcome, "COORDINATION_UNAVAILABLE")
                    self.assertEqual(fields["effect"], "NOT_DISPATCHED")
                    self.assertEqual((op["state"], op["code"], op["effect"]),
                                     ("CANCELLED", "COORDINATION_UNAVAILABLE", "NOT_APPLIED"))
                self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])

    def test_duplicate_size_captures_without_dispatching_resize(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        result = self.resize()
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], "UNCHANGED")
        self.assertIsNone(result["structuredContent"]["native_ack"])
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        self.assertFalse(self.app.build_action_dispatched)

    def test_transient_resize_reuses_one_pair_and_spares_retained_evidence(self):
        first = self.resize()["structuredContent"]
        retained = Path(first["png"])
        retained_receipt = retained.with_suffix(".json")
        preserved = (retained.read_bytes(), retained_receipt.read_bytes())

        before = window_status(OBSERVED, PIXELS)
        for index in range(8):
            points, pixels = (START, [400, 300]) if index % 2 == 0 else (OBSERVED, PIXELS)
            requested = START if index % 2 == 0 else REQUESTED
            after = window_status(points, pixels)
            self.peer.statuses = [before, after, after]
            self.peer.frame_pixels = pixels
            self.peer.ack = {"resize": requested}
            result = self.resize(width=requested[0], height=requested[1], preview=True)
            self.assertFalse(result["isError"], result)
            data = result["structuredContent"]
            self.assertEqual(data["code"], "RESIZED")
            self.assertEqual(data["effect"], "VERIFIED")
            self.assertEqual(data["sz"], pixels)
            if index == 0:
                first_digest = data["sha256"]
            self.assertEqual(Path(data["png"]), self.app.artifacts / "resize-preview.png")
            self.assertEqual(hashlib.sha256(Path(data["png"]).read_bytes()).hexdigest(), data["sha256"])
            before = after
        self.assertNotEqual(first_digest, data["sha256"])
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 9)
        self.assertEqual(len(list(self.app.artifacts.iterdir())), 4)
        self.assertEqual((retained.read_bytes(), retained_receipt.read_bytes()), preserved)

        self.peer.statuses = [before] * 2
        grabbed = self.app.call("mss_grab", {"w": WINDOW, "preview": True})
        self.assertEqual(Path(grabbed["structuredContent"]["png"]), self.app.artifacts / "preview.png")
        self.assertEqual(len(list(self.app.artifacts.iterdir())), 6)

    def test_default_resize_keeps_distinct_evidence_even_at_same_size(self):
        paths = []
        self.peer.frame_pixels = [400, 300]
        for _ in range(3):
            self.peer.statuses = [window_status(START, [400, 300])] * 2
            response = self.resize(width=320, height=240)
            self.assertFalse(response["isError"], response)
            data = response["structuredContent"]
            self.assertEqual(data["code"], "UNCHANGED")
            paths.append(Path(data["png"]))
        self.assertEqual(len(set(paths)), 3)
        self.assertEqual(len(list(self.app.artifacts.iterdir())), 6)
        self.assertTrue(all(path.is_file() and path.with_suffix(".json").is_file() for path in paths))

    def test_retained_capture_budget_is_shared_and_refuses_resize_before_dispatch(self):
        self.app.read_peer = self.peer
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        with patch("mss_universal.MAX_RETAINED_CAPTURES", 2, create=True):
            first = self.app.call("mss_grab", {"w": WINDOW})
            self.assertFalse(first["isError"], first)
            retained = Path(first["structuredContent"]["png"])
            original = (retained.read_bytes(), retained.with_suffix(".json").read_bytes())

            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            second = self.resize()
            self.assertFalse(second["isError"], second)
            self.assertNotEqual(second["structuredContent"]["png"], str(retained))

            self.peer.calls.clear()
            self.peer.statuses = [window_status(START, [400, 300]), window_status(OBSERVED, PIXELS),
                                  window_status(OBSERVED, PIXELS)]
            limited = self.resize()
            self.assert_error(limited, "CAPTURE_QUOTA_EXHAUSTED")
            self.assertEqual(limited["structuredContent"]["effect"], "NOT_APPLIED")
            self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
            self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")
            self.assertEqual((retained.read_bytes(), retained.with_suffix(".json").read_bytes()), original)

            self.peer.statuses = [window_status(OBSERVED, PIXELS)]
            with self.assertRaises(ToolFailure) as caught:
                self.app.call("mss_grab", {"w": WINDOW})
            self.assertEqual(caught.exception.code, "CAPTURE_QUOTA_EXHAUSTED")
            self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__status"])
            self.assertEqual(len(list(self.app.artifacts.iterdir())), 4)

            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            self.assertFalse(self.preview(geometry=True)["isError"])
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            self.assertFalse(self.resize(preview=True)["isError"])

    def test_storage_pressure_refuses_retained_frame_before_remote_or_queue(self):
        self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
        self.router.minimum_free_bytes = 100
        self.app.read_peer = self.peer
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=99)) as usage:
            refused = self.resize()
            self.assert_error(refused, "STORAGE_PRESSURE")
            self.assertEqual(refused["structuredContent"]["effect"], "NOT_DISPATCHED")
            grabbed = self.router.handle({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW}},
            })["result"]
            self.assert_error(grabbed, "STORAGE_PRESSURE")
            self.assertEqual(self.peer.calls, [])
            self.assertEqual(self.store.operations(self.app.app_id, owner=True), [])
            self.assertFalse(list(self.app.artifacts.iterdir()))
            self.assertEqual(self.app.retained_captures, 0)
            self.assertEqual(usage.call_count, 2)
            usage.assert_called_with(self.root.resolve())
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            self.assertFalse(self.preview(geometry=True)["isError"])
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            self.assertFalse(self.resize(preview=True)["isError"])
            self.assertEqual(usage.call_count, 2)

    def test_mutating_compact_resize_checks_storage_before_remote_dispatch(self):
        self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        existing = self.resize(preview=True)
        self.assertFalse(existing["isError"], existing)
        frame = Path(existing["structuredContent"]["png"])
        original = (frame.read_bytes(), frame.with_suffix(".json").read_bytes())
        self.router.minimum_free_bytes = 100

        for measured, code in [(SimpleNamespace(free=99), "STORAGE_PRESSURE"),
                               (OSError("fixture"), "STORAGE_UNVERIFIED")]:
            with self.subTest(code=code):
                self.peer.calls.clear()
                self.peer.statuses = [window_status(START, [400, 300]), window_status(OBSERVED, PIXELS),
                                      window_status(OBSERVED, PIXELS)]
                with patch("shutil.disk_usage", side_effect=[measured]) as usage:
                    refused = self.resize(preview=True)
                self.assert_error(refused, code)
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
                self.assertEqual(refused["structuredContent"]["effect"], "NOT_APPLIED")
                self.assertEqual(refused["structuredContent"]["operation_state"], "FAILED")
                operation_id = refused["structuredContent"]["operation_id"]
                receipt = self.store.operation(self.app.app_id, operation_id)
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", code, "NOT_APPLIED"))
                self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.app.retained_captures, 0)
                self.assertEqual((frame.read_bytes(), frame.with_suffix(".json").read_bytes()), original)
                usage.assert_called_once_with(self.root.resolve())

        self.peer.calls.clear()
        self.peer.statuses = [window_status(START, [400, 300]), window_status(OBSERVED, PIXELS),
                              window_status(OBSERVED, PIXELS)]
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=100)) as usage:
            admitted = self.resize(preview=True)
        self.assertFalse(admitted["isError"], admitted)
        self.assertEqual(admitted["structuredContent"]["code"], "RESIZED")
        self.assertEqual([name for name, _ in self.peer.calls].count("ui__resize"), 1)
        self.assertEqual(self.app.retained_captures, 0)
        usage.assert_called_once_with(self.root.resolve())

    def test_retained_resize_rechecks_storage_after_geometry(self):
        for mode, changed in [("owner", True), ("participant", False), ("candidate", True)]:
            with self.subTest(mode=mode, changed=changed):
                self.doCleanups()
                self.setUp()
                if mode == "participant":
                    self.attach_participant_for_resize()
                if mode == "candidate":
                    self.app.requested_build = "candidate"
                self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
                self.router.minimum_free_bytes = 100
                if not changed:
                    self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                with patch("shutil.disk_usage", side_effect=[
                    SimpleNamespace(free=100), SimpleNamespace(free=99),
                ]) as usage:
                    refused = self.resize()
                self.assert_error(refused, "STORAGE_PRESSURE")
                fields = refused["structuredContent"]
                self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_APPLIED"))
                receipt = self.store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", "STORAGE_PRESSURE", "NOT_APPLIED"))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
                self.assertEqual([entry.args[0] for entry in usage.call_args_list],
                                 [self.root.resolve(), self.app.artifacts.resolve()])
                self.assertEqual(self.app.retained_captures, 0)
                self.assertEqual(list(self.app.artifacts.iterdir()), [])
                self.assertEqual(self.app.state, "READY")

    def test_retained_resize_refuses_png_on_storage_pressure_after_dispatch(self):
        self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
        self.router.minimum_free_bytes = 100
        with patch("shutil.disk_usage", side_effect=[
            SimpleNamespace(free=100), SimpleNamespace(free=100), SimpleNamespace(free=99),
        ]) as usage:
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        fields = result["structuredContent"]
        receipt = self.store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize", "ui__status"])
        self.assertEqual([entry.args[0] for entry in usage.call_args_list],
                         [self.root.resolve(), self.app.artifacts.resolve(), self.app.artifacts.resolve()])
        self.assertEqual(self.app.retained_captures, 0)
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        channel = json.loads((self.app.directory / "channel-state.json").read_bytes())
        self.assertEqual((channel["state"], channel["reason"]), ("OUTCOME_UNKNOWN", "STORAGE_PRESSURE"))
        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=100)):
            self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls].count("ui__resize"), 1)
        self.assertEqual([name for name, _ in self.peer.calls].count("ui__grab"), 0)

    def test_retained_grab_rechecks_storage_after_geometry(self):
        for mode in ("owner", "participant", "candidate"):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.setUp()
                self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
                self.router.minimum_free_bytes = 100
                self.app.read_peer = self.peer
                if mode == "participant":
                    self.attach_participant_for_resize()
                    self.store.share(self.app.app_id, "read")
                if mode == "candidate":
                    self.app.requested_build = "candidate"
                with patch("shutil.disk_usage", side_effect=[
                    SimpleNamespace(free=100), OSError("fixture measurement failure"),
                ]) as usage:
                    refused = self.router.handle({
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW}},
                    })["result"]
                self.assert_error(refused, "STORAGE_UNVERIFIED")
                self.assertEqual(refused["structuredContent"]["effect"], "NOT_DISPATCHED")
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
                self.assertEqual([entry.args[0] for entry in usage.call_args_list],
                                 [self.root.resolve(), self.app.artifacts.resolve()])
                self.assertEqual(self.app.retained_captures, 0)
                self.assertEqual(list(self.app.artifacts.iterdir()), [])
                self.assertEqual(self.app.state, "READY")

    def test_retained_resize_checks_deadline_and_shutdown_after_storage_sample(self):
        for code in ("DEADLINE_EXPIRED", "CONNECTION_CLOSING"):
            with self.subTest(code=code):
                self.doCleanups()
                self.setUp()
                self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
                self.router.minimum_free_bytes = 100
                clock_offset = 0

                def measure(directory):
                    nonlocal clock_offset
                    if directory == self.app.artifacts.resolve():
                        if code == "DEADLINE_EXPIRED":
                            clock_offset = 60
                        else:
                            self.router.stopping = True
                    return SimpleNamespace(free=100)

                with (patch("shutil.disk_usage", side_effect=measure),
                      patch("mss_universal.monotonic", side_effect=lambda: monotonic() + clock_offset)):
                    result = self.resize()
                self.assert_error(result, code)
                fields = result["structuredContent"]
                receipt = self.store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", code, "NOT_APPLIED"))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
                self.assertEqual(self.app.retained_captures, 0)
                self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_storage_pressure_is_read_again_and_allows_exact_headroom(self):
        self.router.catalog = SimpleNamespace(repo=self.root, data_root=self.root)
        self.router.minimum_free_bytes = 100
        available = SimpleNamespace(free=100)
        with patch("shutil.disk_usage", side_effect=[OSError("fixture"), available, available, available]) as usage:
            refused = self.resize()
            self.assert_error(refused, "STORAGE_UNVERIFIED")
            self.assertEqual(refused["structuredContent"]["effect"], "NOT_DISPATCHED")
            self.assertEqual(self.peer.calls, [])
            self.assertFalse(self.resize()["isError"])
        self.assertEqual([entry.args[0] for entry in usage.call_args_list],
                         [self.root.resolve()] * 2 + [self.app.artifacts.resolve()] * 2)

    def test_disabled_storage_pressure_does_not_query_the_volume(self):
        with patch("shutil.disk_usage", side_effect=AssertionError("unexpected query")) as usage:
            self.assertFalse(self.resize()["isError"])
            usage.assert_not_called()

    def test_retained_grab_rejects_unverified_directory_before_remote_and_quota(self):
        def check_capture_path(path, *, directory=False):
            if directory and Path(path) == self.app.artifacts:
                raise ValueError("fixture rejected the artifact directory")
            return local_path(path, directory=directory)

        with patch("mss_universal.MAX_RETAINED_CAPTURES", 1):
            with patch("mss_universal.local_path", side_effect=check_capture_path) as check:
                with self.assertRaises(ToolFailure) as refused:
                    self.app.call("mss_grab", {"w": WINDOW})
            check.assert_called_with(self.app.artifacts, directory=True)
            self.assertEqual(refused.exception.code, "CAPTURE_UNVERIFIED")
            self.assertEqual(self.peer.calls, [])
            self.assertEqual(self.app.retained_captures, 0)
            self.assertEqual(list(self.app.artifacts.iterdir()), [])
            self.assertEqual(self.app.state, "READY")

            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            admitted = self.app.call("mss_grab", {"w": WINDOW})
            self.assertFalse(admitted["isError"], admitted)
            self.assertEqual(self.app.retained_captures, 1)
            self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])

    def test_retained_capture_budget_counts_unverified_png_without_deleting_it(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        self.peer.corrupt_file = True
        with patch("mss_universal.MAX_RETAINED_CAPTURES", 1, create=True):
            with self.assertRaises(ToolFailure) as failed:
                self.app.call("mss_grab", {"w": WINDOW})
            self.assertEqual(failed.exception.code, "CAPTURE_UNVERIFIED")
            with self.assertRaises(ToolFailure) as refused:
                self.app.call("mss_grab", {"w": WINDOW})
            self.assertEqual(refused.exception.code, "CAPTURE_QUOTA_EXHAUSTED")

        [retained] = self.app.artifacts.iterdir()
        self.assertEqual(retained.suffix, ".png")
        self.assertEqual(retained.read_bytes(), b"wrong content")
        self.assertEqual(sum(name == "ui__grab" for name, _ in self.peer.calls), 1)

    def test_transient_resize_preserves_uncertain_mutation(self):
        self.peer.frame_window = WINDOW + 1
        self.assert_error(self.resize(preview=True), "OUTCOME_UNKNOWN")
        self.assert_error(self.resize(preview=True), "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertFalse((self.app.artifacts / "resize-preview.json").exists())

    def test_transient_resize_refuses_linked_sink_before_dispatch(self):
        protected = self.app.artifacts / "retained.png"
        protected.write_bytes(b"retained")
        os.link(protected, self.app.artifacts / "resize-preview.png")
        self.assert_error(self.resize(preview=True), "CAPTURE_UNVERIFIED")
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(self.app.state, "READY")
        self.assertEqual(protected.read_bytes(), b"retained")

    def test_resize_refuses_sidecar_linked_after_png_verification(self):
        protected = self.root / "unrelated-receipt.json"
        original = b"fixture receipt outside app artifacts"
        protected.write_bytes(original)
        receipt = self.app.artifacts / "resize-preview.json"
        verify = self.app.verify_capture

        def link_after_verification(*args, **kwargs):
            checked = verify(*args, **kwargs)
            os.link(protected, receipt)
            return checked

        with patch.object(self.app, "verify_capture", side_effect=link_after_verification):
            result = self.resize(preview=True)

        self.assertEqual(protected.read_bytes(), original)
        self.assertEqual(receipt.read_bytes(), original)
        self.assert_error(result, "OUTCOME_UNKNOWN")
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls if name == "ui__resize"], ["ui__resize"])
        self.assertEqual(set(self.app.artifacts.iterdir()), {receipt, receipt.with_suffix(".png")})

    def test_preview_receipt_replacement_refusal_does_not_accumulate_owned_stages(self):
        receipt = self.app.artifacts / "preview.json"
        previous_stage = self.app.artifacts / "preview-existing.tmp"
        previous_stage.write_bytes(b"pre-existing evidence")
        write_capture_receipt(receipt, {"revision": 0}, replace_existing=False)
        initial = receipt.read_bytes()

        with hold_regular_read(receipt, expected_path=receipt):
            for revision in (1, 2, 3):
                with self.subTest(revision=revision), self.assertRaises(OSError) as rejected:
                    write_capture_receipt(receipt, {"revision": revision}, replace_existing=True)
                self.assertIn(rejected.exception.winerror, (5, 32))
                self.assertEqual(receipt.read_bytes(), initial)
        self.assertEqual(list(self.app.artifacts.glob("preview-*.tmp")), [previous_stage])
        self.assertEqual(previous_stage.read_bytes(), b"pre-existing evidence")

        write_capture_receipt(receipt, {"revision": 4}, replace_existing=True)
        self.assertEqual(json.loads(receipt.read_bytes()), {"revision": 4})
        self.assertEqual(list(self.app.artifacts.glob("preview-*.tmp")), [previous_stage])

    def test_preview_receipt_replacement_lost_rename_result_preserves_published_file(self):
        receipt = self.app.artifacts / "preview.json"
        write_capture_receipt(receipt, {"revision": 0}, replace_existing=False)
        lost = OSError("fixture lost the result after a real rename")

        def rename_and_lose_result(kernel, handle, destination, replace):
            _rename_opened_file(kernel, handle, destination, replace)
            raise lost

        with patch("mss_profiles._rename_opened_file", side_effect=rename_and_lose_result) as rename:
            with self.assertRaises(OSError) as rejected:
                write_capture_receipt(receipt, {"revision": 1}, replace_existing=True)

        self.assertIs(rejected.exception, lost)
        rename.assert_called_once()
        self.assertEqual(json.loads(receipt.read_bytes()), {"revision": 1})
        self.assertEqual(list(self.app.artifacts.glob("preview-*.tmp")), [])

    def test_preview_receipt_replacement_stage_collision_preserves_existing_files(self):
        receipt = self.app.artifacts / "preview.json"
        protected = self.root / "unrelated-stage.json"
        stage = self.app.artifacts / "preview-pending.tmp"
        protected.write_bytes(b"another record")
        os.link(protected, stage)
        with self.assertRaises(FileExistsError):
            write_capture_receipt(receipt, {"revision": 0}, replace_existing=True)
        self.assertFalse(receipt.exists())
        write_capture_receipt(receipt, {"revision": 0}, replace_existing=False)
        original = receipt.read_bytes()

        with self.assertRaises(FileExistsError):
            write_capture_receipt(receipt, {"revision": 1}, replace_existing=True)

        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(protected.read_bytes(), b"another record")
        self.assertTrue(stage.samefile(protected))

    def test_preview_receipt_replacement_discard_refusal_bounds_staging(self):
        receipt = self.app.artifacts / "preview.json"
        write_capture_receipt(receipt, {"revision": 0}, replace_existing=False)
        initial = receipt.read_bytes()
        set_info = _set_file_information

        def refuse_discard(kernel, handle, kind, info):
            if kind == 4:
                raise PermissionError("fixture could not mark staging for deletion")
            return set_info(kernel, handle, kind, info)

        with (hold_regular_read(receipt, expected_path=receipt),
              patch("mss_profiles._set_file_information", side_effect=refuse_discard) as change):
            with self.assertRaises(OSError) as rejected:
                write_capture_receipt(receipt, {"revision": 1}, replace_existing=True)
            self.assertIn(rejected.exception.winerror, (5, 32))
            self.assertEqual(len(change.call_args_list), 2)
        self.assertEqual(receipt.read_bytes(), initial)
        stage, = self.app.artifacts.glob("preview-*.tmp")
        staged_bytes = stage.read_bytes()
        self.assertEqual(json.loads(staged_bytes), {"revision": 1})

        for revision in (2, 3):
            with self.subTest(revision=revision), self.assertRaises(FileExistsError):
                write_capture_receipt(receipt, {"revision": revision}, replace_existing=True)
        self.assertEqual(receipt.read_bytes(), initial)
        self.assertEqual(list(self.app.artifacts.glob("preview-*.tmp")), [stage])
        self.assertEqual(stage.read_bytes(), staged_bytes)

    def test_preview_receipt_replacement_first_publish_refuses_a_late_target(self):
        receipt = self.app.artifacts / "preview.json"
        protected = self.root / "unrelated-first-receipt.json"
        protected.write_bytes(b"new concurrent record")

        def insert_target(kernel, handle, destination, replace):
            self.assertFalse(replace)
            os.link(protected, destination)
            _rename_opened_file(kernel, handle, destination, replace)

        with patch("mss_profiles._rename_opened_file", side_effect=insert_target) as rename:
            with self.assertRaises(OSError):
                write_capture_receipt(receipt, {"revision": 0}, replace_existing=True)
        rename.assert_called_once()
        self.assertEqual(receipt.read_bytes(), b"new concurrent record")
        self.assertTrue(receipt.samefile(protected))
        self.assertEqual(list(self.app.artifacts.glob("preview-*.tmp")), [])

    def test_capture_receipt_replacement_does_not_write_through_a_new_link(self):
        protected = self.root / "unrelated-receipt.json"
        original = b"fixture receipt outside app artifacts"
        protected.write_bytes(original)
        receipt = self.app.artifacts / "resize-preview.json"
        previous = self.root / "previous-preview.json"
        receipt.write_bytes(b"old preview receipt")
        def publish(kernel, handle, destination, replace):
            staging, = self.app.artifacts.glob("resize-preview-*.tmp")
            self.assertEqual(destination, receipt)
            self.assertEqual(staging.parent, self.app.artifacts)
            os.replace(destination, previous)
            os.link(protected, destination)
            _rename_opened_file(kernel, handle, destination, replace)

        with patch("mss_profiles._rename_opened_file", side_effect=publish) as publish_call:
            result = self.resize(preview=True)

        publish_call.assert_called_once()
        self.assertFalse(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["operation_state"], fields["effect"]), ("APPLIED", "VERIFIED"))
        self.assertEqual(protected.read_bytes(), original)
        self.assertEqual(json.loads(receipt.read_bytes())["sha256"], fields["sha256"])
        self.assertFalse(receipt.samefile(protected))
        self.assertEqual(previous.read_bytes(), b"old preview receipt")
        self.assertEqual(set(self.app.artifacts.iterdir()), {receipt, receipt.with_suffix(".png")})

    def test_retained_resize_does_not_replace_an_existing_receipt(self):
        verify = self.app.verify_capture
        old = b"previous retained capture receipt"
        collision = []

        def publish_existing_receipt(result, output, window_id, **options):
            verified = verify(result, output, window_id, **options)
            receipt = output.with_suffix(".json")
            receipt.write_bytes(old)
            collision.append(receipt)
            return verified

        with patch.object(self.app, "verify_capture", side_effect=publish_existing_receipt):
            result = self.resize()

        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt, = collision
        self.assertEqual(receipt.read_bytes(), old)
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)

    def test_resize_does_not_supply_candidate_activation_evidence(self):
        self.app.requested_build = self.app.plan.build_id
        self.app.build_tree_observed = True
        self.app.build_postcondition = {"operation_sequence": 0}
        self.assertFalse(self.resize()["isError"])
        self.assertFalse(self.app.build_action_dispatched)
        self.assertIsNone(self.app.build_png)
        self.assertIsNone(self.app.build_postcondition)

    def test_bad_input_rejected_before_queue_or_native_calls(self):
        for args in ({"w": -1}, {"width": 0}, {"height": 16385}, {"width": True}, {"height": "360"}, {"preview": "true"}):
            with self.subTest(args=args):
                self.assert_error(self.resize(**args), "INVALID_ARGUMENT")
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_user_closed_slot_in_current_status_is_refused_before_resize(self):
        self.peer.statuses[0]["closed"] = [{"i": WINDOW, "t": "Dismissed", "by": "user"}]
        self.assert_error(self.resize(), "UNKNOWN_WINDOW")
        self.assertEqual(self.peer.calls, [("ui__status", {})])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.state, "READY")

    def test_unknown_window_is_refused_before_resize(self):
        self.assert_error(self.resize(w=WINDOW + 1), "UNKNOWN_WINDOW")
        self.assertEqual(self.peer.calls, [("ui__status", {})])

    def test_wrong_process_is_refused_before_resize(self):
        self.peer.statuses[0] = window_status(START, [400, 300], pid=PID + 1)
        self.assert_error(self.resize(), "IDENTITY_UNVERIFIED")
        self.assertEqual(self.peer.calls, [("ui__status", {})])

    def test_missing_native_resize_is_unsupported(self):
        self.app.native_tools.remove("ui__resize")
        self.assert_error(self.resize(), "UNSUPPORTED")
        self.assertEqual(self.peer.calls, [])

    def test_read_only_profile_is_denied_without_dispatch(self):
        self.app.plan.access = "read-only"
        self.assert_error(self.resize(), "READ_ONLY_PROFILE")
        self.assertEqual(self.peer.calls, [])

    def test_read_only_preview_reuses_only_its_own_frame_files(self):
        self.app.plan.access = "read-only"
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 4
        for _ in range(2):
            result = self.app.call("mss_grab", {"w": WINDOW, "preview": True})
            self.assertFalse(result["isError"], result)
            data = result["structuredContent"]
            self.assertEqual((data["app_id"], data["pid"], data["w"]), (self.app.app_id, PID, WINDOW))
            path = Path(data["png"])
            self.assertEqual(path, self.app.artifacts / "preview.png")
            self.assertEqual(data["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual([part["type"] for part in result["content"]], ["text"])
        self.assertEqual(sorted(path.name for path in self.app.artifacts.iterdir()), ["preview.json", "preview.png"])
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__grab", "ui__status"] * 2)

    def test_owned_semantic_preview_does_not_issue_resize(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        response = self.app.call("mss_grab", {"w": WINDOW, "preview": True})
        self.assertEqual(response["structuredContent"]["sz"], PIXELS)
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])

    def test_geometry_preview_observes_exact_mapping_before_and_after_pixels(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        response = self.app.call("mss_grab", {"w": WINDOW, "preview": True, "geometry": True})
        fields = response["structuredContent"]
        self.assertEqual((fields["layout_size"], fields["dpi"], fields["sz"]), (OBSERVED, 1.25, PIXELS))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        self.assertNotIn("geometry", self.peer.calls[1][1])

    def use_pinned_geometry_contract(self):
        revision = "2271c0eb350cedd497c84373f17ad2b0b662cb72"
        path = self.app.plan.session_root / "fixture" / "session.json"
        receipt = json.loads(path.read_bytes())
        receipt["makepad_revision_declared"] = revision
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.app.plan.makepad_revision = revision

    def test_pinned_geometry_preview_refuses_impossible_pixel_dimensions(self):
        self.use_pinned_geometry_contract()
        self.app.read_peer = self.peer
        status = window_status([8, 8], [1, 1])
        status["w"][0]["dpi"] = 1.0
        self.peer.statuses = [status] * 2
        self.peer.frame_pixels = [1, 1]

        response = self.preview(geometry=True)
        self.assert_error(response, "RESIZE_STATUS_UNVERIFIED")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.state, "READY")

    def test_pinned_geometry_preview_accepts_layout_and_dpi_rounding(self):
        self.use_pinned_geometry_contract()
        self.app.read_peer = self.peer
        # 112/96 Windows DPI at 2000 px gives 1714.286 reported points and DPI 1.167.
        status = window_status([1714.286, 0.857], [2000, 1])
        status["w"][0]["dpi"] = 1.167
        self.peer.statuses = [status] * 2
        self.peer.frame_pixels = [2000, 1]

        response = self.preview(geometry=True)
        self.assertFalse(response["isError"], response)
        fields = response["structuredContent"]
        self.assertEqual((fields["layout_size"], fields["dpi"], fields["sz"]),
                         ([1714.286, 0.857], 1.167, [2000, 1]))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        self.assertTrue((self.app.artifacts / "preview.json").is_file())

    def test_pinned_geometry_preview_refuses_axes_requiring_different_dpi(self):
        self.use_pinned_geometry_contract()
        self.app.read_peer = self.peer
        # Each axis is individually possible at one end of the rounding interval.
        # A single reported DPI cannot produce both pixel dimensions.
        status = window_status([1000, 1000], [999, 1001])
        status["w"][0]["dpi"] = 1.0
        self.peer.statuses = [status] * 2
        self.peer.frame_pixels = [999, 1001]

        response = self.preview(geometry=True)
        self.assert_error(response, "RESIZE_STATUS_UNVERIFIED")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_pinned_geometry_resize_keeps_unknown_after_impossible_status(self):
        self.use_pinned_geometry_contract()
        inconsistent = window_status(OBSERVED, [800, 450])
        self.peer.statuses = [window_status(START, [400, 300]), inconsistent, inconsistent]
        self.peer.frame_pixels = [800, 450]

        response = self.resize()
        self.assert_error(response, "OUTCOME_UNKNOWN")
        fields = response["structuredContent"]
        row = self.store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((row["state"], row["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize", "ui__status"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_geometry_preview_rejects_mapping_changed_at_same_pixel_size(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS), window_status([320.4, 180], PIXELS)]
        self.peer.statuses[1]["w"][0]["dpi"] = 2.5
        with self.assertRaises(ToolFailure) as caught:
            self.app.call("mss_grab", {"w": WINDOW, "preview": True, "geometry": True})
        self.assertEqual(caught.exception.code, "STALE_GEOMETRY")
        self.assertFalse((self.app.artifacts / "preview.json").exists())
        self.assertEqual(self.app.state, "READY")


    def test_geometry_preview_rechecks_window_after_png_verification(self):
        self.app.read_peer = self.peer
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        initial = self.preview(geometry=True)
        self.assertFalse(initial["isError"], initial)
        receipt = self.app.artifacts / "preview.json"
        original_receipt = receipt.read_bytes()
        verify = self.app.verify_capture
        changed = window_status([320.4, 180], PIXELS)
        changed["w"][0]["dpi"] = 2.5
        closed = window_status(OBSERVED, PIXELS)
        closed["closed"] = [{"i": WINDOW}]

        for late, expected in ((changed, "STALE_GEOMETRY"), (closed, "UNKNOWN_WINDOW")):
            with self.subTest(expected=expected):
                self.peer.calls.clear()
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                verification_order = []

                def verify_then_change(*args, **kwargs):
                    captured = verify(*args, **kwargs)
                    verification_order.extend(name for name, _ in self.peer.calls)
                    self.peer.statuses[:] = [late]
                    return captured

                with patch.object(self.app, "verify_capture", side_effect=verify_then_change):
                    reply = self.preview(geometry=True)
                self.assert_error(reply, expected)
                self.assertEqual(verification_order, ["ui__status", "ui__grab"])
                self.assertEqual([name for name, _ in self.peer.calls],
                                 ["ui__status", "ui__grab", "ui__status"])
                self.assertNotIn("png", reply["structuredContent"])
                self.assertEqual(receipt.read_bytes(), original_receipt)
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_preview_refuses_frame_when_launcher_exits_after_capture(self):
        reader = self.app.read_peer = ResizePeer()
        receipt = self.app.artifacts / "preview.json"
        output = self.app.artifacts / "preview.png"
        for geometry in (False, True):
            with self.subTest(geometry=geometry):
                expected_calls = ["ui__status", "ui__grab"] + (["ui__status"] if geometry else [])
                reader.calls.clear()
                reader.statuses = [window_status(OBSERVED, PIXELS)] * 2
                reader.frame_pixels = PIXELS
                self.peer.process.poll = lambda: None
                first = self.preview(geometry=geometry)
                self.assertFalse(first["isError"], first)
                previous = receipt.read_bytes()

                reader.calls.clear()
                reader.statuses = [window_status(START, [400, 300])] * (2 if geometry else 1)
                reader.frame_pixels = [400, 300]
                self.peer.process.poll = lambda: 23 if len(reader.calls) == len(expected_calls) else None
                response = self.preview(geometry=geometry)
                self.assert_error(response, "APP_UNAVAILABLE")
                self.assertNotIn("png", response["structuredContent"])
                self.assertEqual(receipt.read_bytes(), previous)
                self.assertNotEqual(hashlib.sha256(output.read_bytes()).hexdigest(),
                                    first["structuredContent"]["sha256"])
                self.assertEqual([name for name, _ in reader.calls], expected_calls)
                self.assertEqual(self.peer.calls, [])
                self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_retained_grab_refuses_exit_before_publishing_evidence(self):
        reader = self.app.read_peer = ResizePeer()
        window = f"1:{WINDOW}"
        request = {"jsonrpc": "2.0", "id": 37, "method": "tools/call", "params": {
            "name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW},
        }}
        for candidate in (False, True):
            self.app.requested_build = self.app.plan.build_id if candidate else None
            self.app.build_action = {"operation_sequence": 0, "before": {"window": window}} if candidate else None
            self.app.build_postcondition = {"window": window} if candidate else None
            for exited in (self.peer, reader):
                with self.subTest(candidate=candidate, source="reader" if exited is reader else "launcher"):
                    reader.calls.clear()
                    reader.statuses = [window_status(OBSERVED, PIXELS)]
                    self.app.build_png = None
                    prior_receipts = set(self.app.artifacts.glob("*.json"))
                    with patch.object(exited.process, "poll",
                                      side_effect=lambda: 23 if len(reader.calls) == 2 else None):
                        reply = self.router.handle(request)
                    self.assertEqual(reply["id"], 37)
                    self.assert_error(reply["result"], "APP_UNAVAILABLE")
                    self.assertNotIn("png", reply["result"]["structuredContent"])
                    self.assertEqual([item["type"] for item in reply["result"]["content"]], ["text"])
                    self.assertEqual(set(self.app.artifacts.glob("*.json")), prior_receipts)
                    self.assertIsNone(self.app.build_png)
                    self.assertEqual([name for name, _ in reader.calls], ["ui__status", "ui__grab"])
                    self.assertTrue(Path(reader.calls[-1][1]["out"]).is_file())
                    self.assertEqual(self.peer.calls, [])
                    self.assertEqual(self.store.operations(self.app.app_id), [])
                    self.assertEqual(self.app.state, "READY")

    def test_preview_retains_read_access_after_unknown_mutation(self):
        self.app.state = "OUTCOME_UNKNOWN"
        self.store.update_state(self.app.app_id, "OUTCOME_UNKNOWN")
        self.app.read_peer = self.peer
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2

        response = self.preview(geometry=True)
        self.assertFalse(response["isError"], response)
        receipt = json.loads((self.app.artifacts / "preview.json").read_bytes())
        self.assertEqual(receipt["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])

    def preview(self, *, geometry):
        return self.router.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "mss_grab", "arguments": {
                "app_id": self.app.app_id, "w": WINDOW, "preview": True, "geometry": geometry,
            }},
        })["result"]

    def test_geometry_arg_requires_unscaled_preview(self):
        for given in ({"geometry": True}, {"preview": True, "geometry": True, "w": WINDOW, "scale": 0.5}):
            response = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "mss_grab", "arguments": {"app_id": self.app.app_id} | given}})["result"]
            self.assert_error(response, "INVALID_ARGUMENT")
        self.assertEqual(self.peer.calls, [])

    def test_preview_refuses_wrong_window(self):
        self.app.plan.access = "read-only"
        self.peer.frame_window = WINDOW + 1
        with self.assertRaisesRegex(ToolFailure, "different window"):
            self.app.call("mss_grab", {"w": WINDOW, "preview": True})
        self.assertFalse((self.app.artifacts / "preview.json").exists())

    def test_oversize_resize_is_refused_before_any_native_mutation(self):
        result = self.resize(width=4096, height=4096)
        self.assert_error(result, "CAPTURE_LIMIT")
        self.assertEqual(self.peer.calls, [("ui__status", {})])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])
        self.assertEqual(self.app.state, "READY")

    def test_oversize_observed_resize_keeps_uncertainty_and_does_not_capture(self):
        self.peer.statuses[1] = window_status(OBSERVED, [4097, 4096])
        result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__resize", "ui__status"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_grab_refuses_malformed_png_before_writing_a_receipt(self):
        image = png_bytes(*self.peer.frame_pixels)
        malformed = {
            "incomplete IHDR": image[:24],
            "missing image data": image[:33] + image[-12:],
            "missing IEND": image[:-12],
            "trailing bytes": image + b"\0",
            "invalid IDAT checksum": image[:-13] + bytes([image[-13] ^ 1]) + image[-12:],
        }
        invalid_headers = {
            "unknown color type": (8, 5, 0, 0, 0),
            "illegal grayscale depth": (3, 0, 0, 0, 0),
            "illegal truecolor depth": (4, 2, 0, 0, 0),
            "illegal palette depth": (16, 3, 0, 0, 0),
            "unknown compression method": (8, 0, 1, 0, 0),
            "unknown filter method": (8, 0, 0, 1, 0),
            "unknown interlace method": (8, 0, 0, 0, 2),
        }
        for reason, fields in invalid_headers.items():
            header = image[12:24] + bytes(fields)
            malformed[reason] = image[:12] + header + struct.pack(">I", zlib.crc32(header)) + image[33:]
        for reason, data in malformed.items():
            with self.subTest(reason=reason):
                self.peer.statuses = [window_status(OBSERVED, PIXELS)]
                with patch(f"{__name__}.png_bytes", return_value=data):
                    with self.assertRaises(ToolFailure) as caught:
                        self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

    def test_grab_bounds_combined_png_text_chunk_count_and_payload(self):
        image = png_bytes(*self.peer.frame_pixels)
        text = png_chunk(b"tEXt", b"Comment\0Example")
        international = png_chunk(b"iTXt", b"Title\0\0\0\0\0Example")

        def padded_comment(kind, prefix, size):
            return png_chunk(kind, prefix.ljust(size, b"a"))

        wide_text = padded_comment(b"tEXt", b"Comment\0", 32768)
        wide_international = padded_comment(b"iTXt", b"Title\0\0\0\0\0", 32768)
        wide_international_extra = padded_comment(b"iTXt", b"Title\0\0\0\0\0", 32769)
        count_boundary = (text + international) * 32
        cases = (
            ("count at limit", count_boundary, True),
            ("count above limit", count_boundary + text, False),
            ("payload at limit", wide_text + wide_international, True),
            ("payload above limit", wide_text + wide_international_extra, False),
        )
        for label, chunks, accepted in cases:
            with self.subTest(label=label):
                receipts = set(self.app.artifacts.glob("*.json"))
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * (2 if accepted else 1)
                png = image[:33] + chunks + image[33:]
                with patch(f"{__name__}.png_bytes", return_value=png):
                    if accepted:
                        result = self.app.call("mss_grab", {"w": WINDOW})
                        self.assertFalse(result["isError"], result)
                        self.assertEqual(result["structuredContent"]["sha256"], hashlib.sha256(png).hexdigest())
                        self.assertEqual(len(set(self.app.artifacts.glob("*.json")) - receipts), 1)
                    else:
                        with self.assertRaises(ToolFailure) as caught:
                            self.app.call("mss_grab", {"w": WINDOW})
                        self.assertEqual(caught.exception.code, "CAPTURE_LIMIT")
                        self.assertEqual(set(self.app.artifacts.glob("*.json")), receipts)

    def test_grab_checks_itxt_field_boundaries_before_publishing(self):
        self.peer.frame_pixels = [1, 1]
        image = png_bytes(1, 1, rgba=True)
        cases = (
            ("empty keyword", b"\0" * 5, False),
            ("keyword too long", b"K" * 80 + b"\0" * 5, False),
            ("truncated fixed fields", b"Title\0\0", False),
            ("missing language separator", b"Title\0\0\0en", False),
            ("missing translation separator", b"Title\0\0\0en\0Title", False),
            ("compressed text", b"Title\0\x01\0\0\0" + zlib.compress(b"example"), False),
            ("undefined compression flag", b"Title\0\x02\0\0\0plain", False),
            ("empty optional fields", b"Title\0\0\0\0\0", True),
            ("79-byte keyword", b"K" * 79 + b"\0" * 5, True),
            ("both field separators", b"Title\0\0\0en\0Title\0Example", True),
        )
        for label, payload, accepted in cases:
            with self.subTest(label=label):
                receipts = set(self.app.artifacts.glob("*.json"))
                self.peer.statuses = [window_status(OBSERVED, [1, 1])] * 2
                png = image[:33] + png_chunk(b"iTXt", payload) + image[33:]
                with patch(f"{__name__}.png_bytes", return_value=png):
                    if accepted:
                        result = self.app.call("mss_grab", {"w": WINDOW})
                        self.assertFalse(result["isError"], result)
                        self.assertEqual(result["structuredContent"]["sha256"], hashlib.sha256(png).hexdigest())
                        self.assertEqual(len(set(self.app.artifacts.glob("*.json")) - receipts), 1)
                    else:
                        with self.assertRaisesRegex(ToolFailure, "iTXt") as caught:
                            self.app.call("mss_grab", {"w": WINDOW})
                        self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
                        self.assertEqual(set(self.app.artifacts.glob("*.json")), receipts)
                self.assertEqual(self.app.state, "READY")

    def test_resize_with_truncated_itxt_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)
        malformed = image[:33] + png_chunk(b"iTXt", b"Title\0\0") + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=malformed):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_png_chunk_type_requires_ascii_letters(self):
        image = png_bytes(*self.peer.frame_pixels)
        for kind in (b"vpAg", b"vpag"):
            with self.subTest(kind=kind):
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                candidate = image[:33] + png_chunk(kind, b"x") + image[33:]
                with patch(f"{__name__}.png_bytes", return_value=candidate):
                    result = self.app.call("mss_grab", {"w": WINDOW})
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["structuredContent"]["sha256"], hashlib.sha256(candidate).hexdigest())

        previous = {p: p.read_bytes() for p in self.app.artifacts.glob("*.json")}
        for kind in (b"v1Ag", b"vp\0g", b"vpA\x80", b"\x81pAg"):
            with self.subTest(kind=kind):
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                candidate = image[:33] + png_chunk(kind, b"x") + image[33:]
                with patch(f"{__name__}.png_bytes", return_value=candidate):
                    with self.assertRaisesRegex(ToolFailure, "chunk type") as failure:
                        self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(failure.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual({p: p.read_bytes() for p in self.app.artifacts.glob("*.json")}, previous)

    def test_resize_with_invalid_png_chunk_type_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)
        invalid = image[:33] + png_chunk(b"v1Ag", b"x") + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_refuses_bad_idat_with_valid_chunk_checksums(self):
        image = png_bytes(*self.peer.frame_pixels)
        length, = struct.unpack_from(">I", image, 33)
        compressed = image[41:41 + length]
        width, height = self.peer.frame_pixels
        malformed = {
            "header only": png_chunk(b"IDAT", compressed[:2]),
            "missing zlib checksum": png_chunk(b"IDAT", compressed[:-4]),
            "invalid zlib checksum": png_chunk(b"IDAT", compressed[:-1] + bytes([compressed[-1] ^ 1])),
            "short scanlines": png_chunk(b"IDAT", zlib.compress(b"\0")),
            "excess scanlines": png_chunk(b"IDAT", zlib.compress(bytes((width + 1) * height + 1))),
            "nonconsecutive IDAT": (png_chunk(b"IDAT", compressed[:2])
                                    + png_chunk(b"tEXt", b"key\0value")
                                    + png_chunk(b"IDAT", compressed[2:])),
        }
        for reason, chunks in malformed.items():
            with self.subTest(reason=reason):
                self.peer.statuses = [window_status(OBSERVED, PIXELS)]
                with patch(f"{__name__}.png_bytes", return_value=image[:33] + chunks + image[-12:]):
                    with self.assertRaises(ToolFailure) as caught:
                        self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

    def test_grab_refuses_reserved_png_filter_after_first_output_block(self):
        width, height = self.peer.frame_pixels
        image = png_bytes(width, height, shade=0x80)
        row_bytes = width + 1
        selector = (65536 // row_bytes + 1) * row_bytes
        scanlines = bytearray((b"\x00" + b"\x80" * width) * height)
        scanlines[selector] = 5
        invalid = image[:33] + png_chunk(b"IDAT", zlib.compress(scanlines)) + image[-12:]
        self.peer.statuses = [window_status(OBSERVED, PIXELS)]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            with self.assertRaisesRegex(ToolFailure, "unknown filter") as caught:
                self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

    def test_grab_accepts_split_idat_for_packed_adam7_scanlines(self):
        self.peer.frame_pixels = [5, 5]
        self.peer.statuses = [window_status([4, 4], [5, 5])] * 2
        header = struct.pack(">IIBBBBB", 5, 5, 4, 0, 0, 0, 1)
        # Adam7 passes for a 5 x 5 image. Each row includes its own filter byte.
        passes = [(1, 1), (1, 1), (2, 1), (1, 2), (3, 1), (2, 3), (5, 2)]
        scanlines = b"".join(bytes([(index + row) % 5]) + bytes((width + 1) // 2)
                             for index, (width, height) in enumerate(passes) for row in range(height))
        compressed = zlib.compress(scanlines)
        image = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
                 + png_chunk(b"IDAT", b"") + png_chunk(b"IDAT", compressed[:-1])
                 + png_chunk(b"IDAT", compressed[-1:] + b"\0\0") + png_chunk(b"IEND", b""))
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.app.call("mss_grab", {"w": WINDOW})
        self.assertFalse(result["isError"])
        fields = result["structuredContent"]
        self.assertEqual((fields["sz"], fields["sha256"]), ([5, 5], hashlib.sha256(image).hexdigest()))

    def test_resize_with_invalid_idat_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)
        invalid = image[:33] + png_chunk(b"IDAT", image[41:43]) + image[-12:]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_resize_with_reserved_png_filter_keeps_dispatched_effect_unknown(self):
        width, height = self.peer.frame_pixels
        image = png_bytes(width, height)
        scanlines = bytearray((width + 1) * height)
        scanlines[0] = 5
        invalid = image[:33] + png_chunk(b"IDAT", zlib.compress(scanlines)) + image[-12:]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_capture_refuses_exif_orientation_before_publishing(self):
        self.peer.frame_pixels = [2, 1]
        image = png_bytes(2, 1, rgba=True)
        for orientation in (2, 6):
            with self.subTest(orientation=orientation):
                self.peer.statuses = [window_status(OBSERVED, [2, 1])]
                tagged = png_with_exif_orientation(image, orientation)
                with (patch(f"{__name__}.png_bytes", return_value=tagged),
                      self.assertRaises(ToolFailure) as caught):
                    self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
                self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

    def test_resize_with_exif_orientation_preserves_unknown_without_replay(self):
        image = png_bytes(*self.peer.frame_pixels, rgba=True)
        with patch(f"{__name__}.png_bytes", return_value=png_with_exif_orientation(image, 6)):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_bounds_total_png_chunks(self):
        image = png_bytes(*self.peer.frame_pixels, rgba=True)
        ancillary = png_chunk(b"vpAg", b"x")
        # The fixture already contains IHDR, IDAT, and IEND.
        boundary = image[:33] + ancillary * 4093 + image[33:]

        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        with patch(f"{__name__}.png_bytes", return_value=boundary):
            result = self.app.call("mss_grab", {"w": WINDOW})
        self.assertFalse(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual(fields["sha256"], hashlib.sha256(boundary).hexdigest())
        receipt = Path(fields["png"]).with_suffix(".json")

        excess = boundary[:33] + ancillary + boundary[33:]
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        with (patch(f"{__name__}.png_bytes", return_value=excess),
              self.assertRaisesRegex(ToolFailure, "PNG chunk count") as refused):
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(refused.exception.code, "CAPTURE_LIMIT")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [receipt])
        self.assertEqual(self.app.state, "READY")

    def test_resize_over_total_png_chunks_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels, rgba=True)
        excess = image[:33] + png_chunk(b"vpAg", b"x") * 4094 + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=excess):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_png_chunk_accepts_unknown_ancillary_and_refuses_unknown_critical(self):
        self.peer.frame_pixels = [2, 1]
        image = png_bytes(2, 1, rgba=True)
        ancillary = image[:33] + png_chunk(b"vpAg", b"x") + image[33:]
        critical = image[:33] + png_chunk(b"VpAg", b"x") + image[33:]

        self.peer.statuses = [window_status(OBSERVED, [2, 1])] * 2
        with patch(f"{__name__}.png_bytes", return_value=ancillary):
            result = self.app.call("mss_grab", {"w": WINDOW})
        self.assertFalse(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual(fields["sha256"], hashlib.sha256(ancillary).hexdigest())
        receipt = Path(fields["png"]).with_suffix(".json")

        self.peer.statuses = [window_status(OBSERVED, [2, 1])]
        with (patch(f"{__name__}.png_bytes", return_value=critical),
              self.assertRaisesRegex(ToolFailure, "unknown critical") as refused):
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(refused.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [receipt])
        self.assertEqual(self.app.state, "READY")

    def test_resize_with_compressed_itxt_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)
        metadata = b"Title\0\x01\0\0\0" + zlib.compress(b"example")
        compressed = image[:33] + png_chunk(b"iTXt", metadata) + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=compressed):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")

    def test_png_chunk_unknown_critical_keeps_dispatched_resize_unknown(self):
        image = png_bytes(*self.peer.frame_pixels, rgba=True)
        critical = image[:33] + png_chunk(b"VpAg", b"x") + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=critical):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_validates_png_palette_and_transparency(self):
        self.peer.frame_pixels = [1, 1]
        gray = png_bytes(1, 1)
        rgba = png_bytes(1, 1, rgba=True)
        indexed = (gray[:8] + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 1, 3, 0, 0, 0))
                   + png_chunk(b"IDAT", zlib.compress(b"\0\0")) + gray[-12:])
        palette = png_chunk(b"PLTE", b"\0\0\0\xff\xff\xff")
        alpha = png_chunk(b"tRNS", b"\0")
        gray_alpha = png_chunk(b"tRNS", b"\0\x80")

        invalid = {
            "RGBA transparency": rgba[:33] + png_chunk(b"tRNS", bytes(6)) + rgba[33:],
            "gray suggested palette": gray[:33] + palette + gray[33:],
            "missing indexed palette": indexed,
            "incomplete palette entry": indexed[:33] + png_chunk(b"PLTE", bytes(4)) + indexed[33:],
            "empty indexed palette": indexed[:33] + png_chunk(b"PLTE", b"") + indexed[33:],
            "palette exceeds indexed depth": indexed[:33] + png_chunk(b"PLTE", bytes(9)) + indexed[33:],
            "repeated palette": indexed[:33] + palette * 2 + indexed[33:],
            "late suggested palette": rgba[:-12] + palette + rgba[-12:],
            "transparency before indexed palette": indexed[:33] + alpha + palette + indexed[33:],
            "transparency exceeds palette": indexed[:33] + palette + png_chunk(b"tRNS", bytes(3)) + indexed[33:],
            "gray sample has wrong length": gray[:33] + alpha + gray[33:],
            "duplicate transparency": gray[:33] + gray_alpha * 2 + gray[33:],
            "late transparency": gray[:-12] + gray_alpha + gray[-12:],
            "asymmetric 16-bit gray transparency": png_with_16bit_samples(
                1, 1, (0x1234,), transparent=(0x1234,)),
            "asymmetric 16-bit RGB third channel": png_with_16bit_samples(
                1, 1, (0x1212, 0x3434, 0x5678), transparent=(0x1212, 0x3434, 0x5678)),
        }
        for reason, image in invalid.items():
            with self.subTest(reason=reason):
                self.peer.statuses = [window_status(OBSERVED, [1, 1])] * 2
                with patch(f"{__name__}.png_bytes", return_value=image):
                    with self.assertRaises(ToolFailure) as caught:
                        self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

        valid = {
            "indexed with partial alpha": indexed[:33] + palette + alpha + indexed[33:],
            "indexed opaque": indexed[:33] + palette + indexed[33:],
            "gray transparency": gray[:33] + gray_alpha + gray[33:],
            "RGBA suggested palette": rgba[:33] + palette + rgba[33:],
            "16-bit gray without transparency": png_with_16bit_samples(1, 1, (0x1234,)),
            "symmetric 16-bit gray transparency": png_with_16bit_samples(
                1, 1, (0x1212,), transparent=(0x1212,)),
            "symmetric 16-bit RGB transparency": png_with_16bit_samples(
                1, 1, (0x1212, 0x3434, 0x5656), transparent=(0x1212, 0x3434, 0x5656)),
        }
        for reason, image in valid.items():
            with self.subTest(reason=reason):
                self.peer.statuses = [window_status(OBSERVED, [1, 1])] * 2
                with patch(f"{__name__}.png_bytes", return_value=image):
                    result = self.app.call("mss_grab", {"w": WINDOW})
                self.assertFalse(result["isError"], result)
                fields = result["structuredContent"]
                self.assertEqual((fields["sz"], fields["sha256"]),
                                 ([1, 1], hashlib.sha256(image).hexdigest()))

    def test_resize_with_invalid_png_transparency_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels, rgba=True)
        invalid = image[:33] + png_chunk(b"tRNS", bytes(6)) + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_resize_with_ambiguous_16bit_transparency_keeps_dispatched_effect_unknown(self):
        image = png_with_16bit_samples(*self.peer.frame_pixels, (0x1234,), transparent=(0x1234,))
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def assert_palette_sample_check(self, pixels, image, *, valid):
        self.peer.frame_pixels = pixels
        self.peer.statuses = [window_status(OBSERVED, pixels)] * (2 if valid else 1)
        existing_receipts = set(self.app.artifacts.glob("*.json"))
        with patch(f"{__name__}.png_bytes", return_value=image):
            if valid:
                result = self.app.call("mss_grab", {"w": WINDOW})
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["structuredContent"]["sha256"], hashlib.sha256(image).hexdigest())
            else:
                with self.assertRaises(ToolFailure) as caught:
                    self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
                self.assertIn("palette", str(caught.exception))
                self.assertEqual(set(self.app.artifacts.glob("*.json")), existing_receipts)
                self.assertEqual(self.app.state, "READY")

    def test_indexed_png_checks_samples_after_each_filter(self):
        # Previous row is [1,0,1,1]. Each pair encodes [0,1,1,0] and [0,1,2,0].
        filtered = (
            ("00 01 01 00", "00 01 02 00"),  # None
            ("00 01 00 ff", "00 01 01 fe"),  # Sub
            ("ff 01 00 ff", "ff 01 01 ff"),  # Up
            ("00 01 00 ff", "00 01 01 ff"),  # Average
            ("ff 01 00 ff", "ff 01 01 fe"),  # Paeth
        )
        for selector, (valid, invalid) in enumerate(filtered):
            for data, accepted in ((valid, True), (invalid, False)):
                with self.subTest(filter=selector, accepted=accepted):
                    scanlines = bytes((0, 1, 0, 1, 1, selector)) + bytes.fromhex(data)
                    image = indexed_png_bytes(4, 2, 8, 2, scanlines)
                    self.assert_palette_sample_check([4, 2], image, valid=accepted)

        # Paeth must choose the upper-left byte here. Average sums before dividing.
        wide_values = (
            (4, 254, bytes((0, 127, 253, 4, 129)), (130, 127)),
            (3, 255, bytes((0, 100, 250, 3, 150)), (29, 30)),
        )
        for selector, palette, prefix, (valid, invalid) in wide_values:
            for data, accepted in ((valid, True), (invalid, False)):
                with self.subTest(filter=selector, accepted=accepted, wide_values=True):
                    image = indexed_png_bytes(2, 2, 8, palette, prefix + bytes((data,)))
                    self.assert_palette_sample_check([2, 2], image, valid=accepted)

    def test_full_palette_and_rgba_bypass_indexed_png_reconstruction(self):
        rgba = png_bytes(1, 1, rgba=True)
        indexed = indexed_png_bytes(1, 1, 8, 256, b"\0\xff")
        with patch("mss_universal.IndexedPngRows", side_effect=AssertionError("No sample walk needed")):
            for image in (rgba, indexed):
                self.assert_palette_sample_check([1, 1], image, valid=True)

    def test_indexed_png_checks_only_packed_samples_but_keeps_padding_for_filters(self):
        for depth, palette, valid, invalid in ((1, 1, 0x7f, 0xff),
                                                (2, 2, 0x7f, 0xbf), (4, 2, 0x1f, 0x2f)):
            for data, accepted in ((valid, True), (invalid, False)):
                with self.subTest(depth=depth, accepted=accepted):
                    image = indexed_png_bytes(1, 1, depth, palette, bytes((0, data)))
                    self.assert_palette_sample_check([1, 1], image, valid=accepted)

        # The previous row's low nibble affects addition in the Up filter.
        for scanlines, accepted in ((b"\x00\x0f\x02\xf9", True), (b"\x00\x1f\x02\x01", False)):
            image = indexed_png_bytes(1, 2, 4, 2, scanlines)
            self.assert_palette_sample_check([1, 2], image, valid=accepted)

    def test_indexed_png_resets_filter_history_at_each_adam7_pass(self):
        passes = ((1, 1), (1, 1), (2, 1), (1, 2), (3, 1), (2, 3), (5, 2))
        scanlines = bytearray()
        for width, height in passes:
            stride = (width + 1) // 2
            scanlines.extend(bytes((2,)) + bytes((0x10,)) * stride)
            scanlines.extend((bytes((2,)) + bytes(stride)) * (height - 1))
        valid = indexed_png_bytes(5, 5, 4, 2, scanlines, interlaced=True, split=True)
        self.assert_palette_sample_check([5, 5], valid, valid=True)
        scanlines[-1] = 0x10  # Up prediction makes the final row's last actual sample index 2.
        invalid = indexed_png_bytes(5, 5, 4, 2, scanlines, interlaced=True, split=True)
        self.assert_palette_sample_check([5, 5], invalid, valid=False)

    def test_indexed_png_keeps_a_partial_row_across_inflate_and_idat_blocks(self):
        width = 16_384
        scanlines = bytearray(b"\x00" + bytes((1,)) * width + (b"\x02" + bytes(width)) * 3)
        valid = indexed_png_bytes(width, 4, 8, 2, scanlines, split=True)
        self.assert_palette_sample_check([width, 4], valid, valid=True)
        scanlines[-1] = 1  # The last row straddles the 64 KiB inflated block boundary.
        invalid = indexed_png_bytes(width, 4, 8, 2, scanlines, split=True)
        self.assert_palette_sample_check([width, 4], invalid, valid=False)

    def test_resize_with_invalid_indexed_png_sample_preserves_unknown_effect(self):
        width, height = self.peer.frame_pixels
        scanlines = bytearray((width + 1) * height)
        scanlines[1] = 2
        image = indexed_png_bytes(width, height, 8, 2, scanlines)
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_checks_png_gamma_chunk_length_before_publishing(self):
        self.peer.frame_pixels = [1, 1]
        rgba = png_bytes(1, 1, rgba=True)
        for length in (3, 5):
            with self.subTest(length=length):
                self.peer.statuses = [window_status(OBSERVED, [1, 1])]
                image = rgba[:33] + png_chunk(b"gAMA", bytes(length)) + rgba[33:]
                with patch(f"{__name__}.png_bytes", return_value=image):
                    with self.assertRaises(ToolFailure) as caught:
                        self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(caught.exception.code, "CAPTURE_UNVERIFIED")
                self.assertIn("gAMA", str(caught.exception))
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")

        image = rgba[:33] + png_chunk(b"gAMA", struct.pack(">I", 45455)) + rgba[33:]
        self.peer.statuses = [window_status(OBSERVED, [1, 1])] * 2
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.app.call("mss_grab", {"w": WINDOW})
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["sha256"], hashlib.sha256(image).hexdigest())

    def test_resize_with_invalid_png_gamma_preserves_unknown_effect(self):
        rgba = png_bytes(*self.peer.frame_pixels, rgba=True)
        image = rgba[:33] + png_chunk(b"gAMA", bytes(3)) + rgba[33:]
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_rgba8_capture_keeps_the_pinned_makepad_format(self):
        self.peer.frame_pixels = [1, 1]
        self.peer.statuses = [window_status([0.8, 0.8], [1, 1])] * 2
        image = png_bytes(1, 1, rgba=True)
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.app.call("mss_grab", {"w": WINDOW})
        self.assertFalse(result["isError"])
        fields = result["structuredContent"]
        receipt = json.loads(Path(fields["png"]).with_suffix(".json").read_bytes())
        self.assertEqual((fields["sz"], fields["sha256"]), ([1, 1], hashlib.sha256(image).hexdigest()))
        self.assertEqual(receipt["sha256"], fields["sha256"])

    def test_resize_with_invalid_ihdr_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)
        header = image[12:26] + b"\x01" + image[27:29]
        invalid = image[:12] + header + struct.pack(">I", zlib.crc32(header)) + image[33:]
        with patch(f"{__name__}.png_bytes", return_value=invalid):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__resize", "ui__status", "ui__grab"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_resize_with_truncated_png_keeps_dispatched_effect_unknown(self):
        image = png_bytes(*self.peer.frame_pixels)[:24]
        with patch(f"{__name__}.png_bytes", return_value=image):
            result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        receipt = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_verified_capture_metadata_stays_within_compact_and_receipt_budgets(self):
        self.app.read_peer = self.peer
        pixels = [5, 5]
        points = [4, 4]
        self.peer.frame_pixels = pixels
        image = png_bytes(*pixels)
        digest = hashlib.sha256(image).hexdigest()
        optional_native_details = "x" * (1024 * 1024)
        native = self.peer.call

        def capture_with_optional_details(method, args, **options):
            reply = native(method, args, **options)
            if method == "ui__grab":
                metadata = reply["structuredContent"] | {"extra": optional_native_details}
                reply["content"][0]["text"] = json.dumps(metadata)
            return reply

        preview_flags = {"preview": True, "geometry": True, "frame_binding": True}
        outputs = {}
        with patch.object(self.peer, "call", side_effect=capture_with_optional_details):
            for mode, flags in (
                ("legacy", {}), ("metadata_only", {"metadata_only": True}),
                ("preview", preview_flags), ("repeat_preview", preview_flags),
            ):
                with self.subTest(mode=mode):
                    self.peer.statuses = [window_status(points, pixels)] * 2
                    self.peer.calls.clear()
                    arguments = {"app_id": self.app.app_id, "w": WINDOW} | flags
                    wire = self.router.handle({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                                               "params": {"name": "mss_grab", "arguments": arguments}})
                    result = wire["result"]
                    self.assertFalse(result["isError"])
                    frame = result["structuredContent"]
                    png = outputs[mode] = Path(frame["png"])
                    receipt_bytes = png.with_suffix(".json").read_bytes()
                    receipt = json.loads(receipt_bytes)
                    wire_size = len(json_bytes(wire))
                    print(f"Capture metadata {mode}: PNG={len(image)}, reply={wire_size}, receipt={len(receipt_bytes)}")
                    self.assertEqual(png.read_bytes(), image)
                    metadata = {"png": str(png), "w": WINDOW, "sz": pixels,
                                "capture_kind": "pixels", "sha256": digest}
                    for key, value in metadata.items():
                        self.assertEqual(frame[key], value)
                        self.assertEqual(receipt[key], value)
                    self.assertEqual((receipt["app_id"], receipt["pid"], receipt["app_birth_utc"]),
                                     (self.app.app_id, PID, self.app.identity["app_birth_utc"]))
                    self.assertEqual([name for name, _ in self.peer.calls],
                                     ["ui__status", "ui__grab", "ui__status"])
                    if mode == "legacy":
                        native_text, encoded_image = result["content"]
                        self.assertTrue(json.loads(native_text["text"])["extra"] == optional_native_details)
                        self.assertTrue(frame["extra"] == optional_native_details)
                        self.assertEqual(base64.b64decode(encoded_image["data"]), image)
                    else:
                        if flags.get("preview"):
                            metadata |= {"app_id": self.app.app_id, "pid": PID, "layout_size": points,
                                         "dpi": 1.25, "frame_sequence": 0}
                        self.assertLessEqual(wire_size, 1024 * 1024)
                        self.assertEqual(frame, metadata)
                        self.assertEqual([part["type"] for part in result["content"]], ["text"])
                    self.assertLessEqual(len(receipt_bytes), 1024 * 1024)
                    self.assertNotIn("extra", receipt)
        self.assertEqual(outputs["preview"], outputs["repeat_preview"])
        self.assertEqual(set(self.app.artifacts.glob("*.png")), set(outputs.values()))
        self.assertEqual(len(set(outputs.values())), 3)
        self.assertEqual(self.app.retained_captures, 2)

    def test_retained_grab_metadata_only_keeps_verified_receipt_and_legacy_image(self):
        self.app.read_peer = self.peer
        setup = self.router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
        width, height = PIXELS
        rng = Random(12)
        scanlines = b"".join(b"\x00" + rng.randbytes(width * 4) for _ in range(height))
        header = png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        image = b"\x89PNG\r\n\x1a\n" + header + png_chunk(b"IDAT", zlib.compress(scanlines)) + png_chunk(b"IEND", b"")
        digest = hashlib.sha256(image).hexdigest()

        def grab(**flags):
            self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
            self.peer.calls.clear()
            return self.router.handle({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {
                "name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW} | flags,
            }})

        outputs = set()
        sizes = {}
        with patch(f"{__name__}.png_bytes", return_value=image):
            for flags in ({}, {"metadata_only": True}, {"metadata_only": False}):
                with self.subTest(flags=flags):
                    wire = grab(**flags)
                    result = wire["result"]
                    self.assertFalse(result["isError"], result["structuredContent"])
                    frame = result["structuredContent"]
                    png = Path(frame["png"])
                    receipt = json.loads(png.with_suffix(".json").read_bytes())
                    self.assertEqual(png.read_bytes(), image)
                    self.assertEqual((frame["w"], frame["sz"], frame["sha256"]), (WINDOW, PIXELS, digest))
                    self.assertEqual((receipt["app_id"], receipt["pid"], receipt["w"], receipt["sha256"]),
                                     (self.app.app_id, PID, WINDOW, digest))
                    self.assertEqual(receipt["png"], str(png))
                    self.assertNotIn(png, outputs)
                    self.assertNotEqual(png.name, "preview.png")
                    outputs.add(png)
                    self.assertEqual([method for method, _ in self.peer.calls],
                                     ["ui__status", "ui__grab", "ui__status"])
                    self.assertNotIn("metadata_only", self.peer.calls[1][1])
                    parts = [part for part in result["content"] if part["type"] == "image"]
                    if flags.get("metadata_only"):
                        self.assertEqual(parts, [])
                    else:
                        self.assertEqual(len(parts), 1)
                        self.assertEqual(base64.b64decode(parts[0]["data"]), image)
                    sizes[flags.get("metadata_only", False)] = len(json_bytes(wire))

            conflicting = grab(preview=True, metadata_only=True)["result"]
            self.assert_error(conflicting, "INVALID_ARGUMENT")
            self.assertEqual(self.peer.calls, [])
            self.assertEqual(self.app.retained_captures, 3)

        native = self.peer.call

        def capture_with_extra_metadata(method, args):
            reply = native(method, args)
            if method == "ui__grab":
                metadata = reply["structuredContent"] | {"extra": "fixture metadata"}
                reply["content"][0]["text"] = json.dumps(metadata)
            return reply

        with patch.object(self.peer, "call", side_effect=capture_with_extra_metadata):
            compact = grab(metadata_only=True)["result"]
        self.assertFalse(compact["isError"], compact)
        self.assertEqual(set(compact["structuredContent"]), {"png", "w", "sz", "capture_kind", "sha256"})
        self.assertIn("mss.retained_grab_metadata_only", setup["result"]["capabilities"]["experimental"])
        self.assertEqual(len(outputs), 3)
        self.assertGreater(sizes[False], 1024 * 1024)
        self.assertLess(sizes[True], 4096)
        print(f"Retained capture wire bytes: PNG={len(image)}, default={sizes[False]}, metadata_only={sizes[True]}")

    def test_unscaled_grab_binds_png_to_reported_window_pixels(self):
        self.app.read_peer = self.peer

        for mode in ({}, {"preview": True, "scale": 1.0}):
            with self.subTest(mode=mode):
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "mss_grab", "arguments": {"app_id": self.app.app_id, "w": WINDOW} | mode,
                }}
                self.peer.calls.clear()
                self.peer.frame_pixels = PIXELS
                self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                accepted = self.router.handle(request)["result"]
                self.assertFalse(accepted["isError"], accepted)
                frame = accepted["structuredContent"]
                self.assertEqual(frame["sz"], PIXELS)
                output = Path(frame["png"])
                self.assertEqual(frame["sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
                self.assertTrue(output.with_suffix(".json").is_file())
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])

                previous = {path: path.read_bytes() for path in self.app.artifacts.glob("*.json")}
                self.peer.calls.clear()
                self.peer.frame_pixels = [400, 300]
                self.peer.statuses = [window_status(OBSERVED, PIXELS)]
                refused = self.router.handle(request)["result"]
                self.assert_error(refused, "CAPTURE_UNVERIFIED")
                self.assertIn("geometry", refused["structuredContent"]["message"])
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])
                self.assertEqual({path: path.read_bytes() for path in self.app.artifacts.glob("*.json")}, previous)
                self.assertEqual(self.app.state, "READY")

    def test_unscaled_grab_refuses_reported_oversize_before_capture(self):
        self.app.read_peer = self.peer
        for arguments in ({"w": WINDOW}, {"w": WINDOW, "preview": True, "scale": 1.0}):
            for pixels in ([16385, 1], [4097, 4096]):
                with self.subTest(arguments=arguments, pixels=pixels):
                    self.peer.calls.clear()
                    self.peer.statuses = [window_status(OBSERVED, pixels)]
                    result = self.router.handle({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "mss_grab", "arguments": {"app_id": self.app.app_id} | arguments},
                    })["result"]
                    self.assert_error(result, "CAPTURE_LIMIT")
                    self.assertEqual(self.peer.calls, [("ui__status", {})])
                    self.assertEqual(self.app.retained_captures, 0)
                    self.assertEqual(list(self.app.artifacts.iterdir()), [])
                    self.assertEqual(self.app.state, "READY")

    def test_grab_refuses_a_selected_window_that_closes_before_publication(self):
        self.app.read_peer = self.peer
        for preview in (False, True):
            for disappeared in (False, True):
                with self.subTest(preview=preview, disappeared=disappeared):
                    initial = window_status(OBSERVED, PIXELS)
                    initial["w"].append({"i": WINDOW + 1})
                    observed = window_status(OBSERVED, PIXELS)
                    observed["w"].append({"i": WINDOW + 1})
                    if disappeared:
                        observed["w"] = [{"i": WINDOW + 1}]
                    else:
                        observed["closed"] = [{"i": WINDOW}]
                    self.peer.calls.clear()
                    self.peer.statuses = [initial, observed]
                    args = {"app_id": self.app.app_id, "w": WINDOW}
                    if preview:
                        args["preview"] = True
                    reply = self.router.handle({
                        "jsonrpc": "2.0", "id": 43, "method": "tools/call",
                        "params": {"name": "mss_grab", "arguments": args},
                    })
                    self.assertEqual(reply["id"], 43)
                    result = reply["result"]
                    self.assert_error(result, "UNKNOWN_WINDOW")
                    self.assertNotIn("png", result["structuredContent"])
                    self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
                    grab = self.peer.calls[1][1]
                    self.assertEqual(grab["w"], WINDOW)
                    self.assertTrue(Path(grab["out"]).is_file())
                    self.assertFalse(Path(grab["out"]).with_suffix(".json").exists())
                    self.assertEqual(self.app.state, "READY")
                    self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")

    def test_grab_refuses_a_changed_process_basename_before_publishing(self):
        self.app.read_peer = self.peer
        current = window_status(OBSERVED, PIXELS)
        for preview, geometry in ((False, False), (True, False), (True, True)):
            with self.subTest(preview=preview, geometry=geometry):
                self.peer.calls.clear()
                self.peer.statuses = [current, current | {"app": "neighbor.exe"}]
                self.peer.frame_pixels = PIXELS
                args = {"app_id": self.app.app_id, "w": WINDOW}
                if preview:
                    args["preview"] = True
                if geometry:
                    args["geometry"] = True
                result = self.router.handle({
                    "jsonrpc": "2.0", "id": 43, "method": "tools/call",
                    "params": {"name": "mss_grab", "arguments": args},
                })["result"]
                self.assert_error(result, "IDENTITY_UNVERIFIED")
                self.assertNotIn("png", result["structuredContent"])
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
                candidate = Path(self.peer.calls[1][1]["out"])
                self.assertTrue(candidate.is_file())
                self.assertFalse(candidate.with_suffix(".json").exists())
                self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")

    def test_resize_keeps_unknown_when_post_dispatch_status_names_another_app(self):
        self.peer.statuses = [window_status(START, [400, 300]),
                              window_status(OBSERVED, PIXELS) | {"app": "neighbor.exe"},
                              window_status(OBSERVED, PIXELS)]
        result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        fields = result["structuredContent"]
        receipt = self.store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize", "ui__status"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_grab_classifies_shutdown_and_transport_loss_during_final_status(self):
        self.app.read_peer = self.peer
        for failure, code, state in (
            (RemoteShutdown("fixture connection closing"), "CONNECTION_CLOSING", "READY"),
            (TransportFailure("fixture transport lost"), "TRANSPORT_LOST", "TRANSPORT_LOST"),
        ):
            with self.subTest(code=code):
                self.peer.calls.clear()
                self.peer.statuses = [window_status(OBSERVED, PIXELS)]
                send = self.peer.call

                def break_final_status(name, args):
                    if name == "ui__status" and len(self.peer.calls) == 2:
                        self.peer.calls.append((name, args.copy()))
                        raise failure
                    return send(name, args)

                with patch.object(self.peer, "call", side_effect=break_final_status):
                    result = self.preview(geometry=False)
                self.assert_error(result, code)
                self.assertNotIn("png", result["structuredContent"])
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
                self.assertFalse((self.app.artifacts / "preview.json").exists())
                self.assertEqual(self.app.state, state)
                self.assertEqual(self.store.operations(self.app.app_id), [])

    def test_grab_keeps_scaled_and_legacy_capture_compatibility(self):
        scenarios = (
            ({"scale": 0.5}, {"i": WINDOW, "px": [20000, 4]}),
            ({"preview": True}, {"i": WINDOW}),
            ({}, {"i": WINDOW, "px": [True, 65536]}),
        )
        for arguments, window in scenarios:
            with self.subTest(arguments=arguments, window=window):
                self.peer.calls.clear()
                self.peer.statuses = [{"pid": PID, "app": "app.exe", "w": [window]}] * 2
                result = self.app.call("mss_grab", {"w": WINDOW} | arguments)
                self.assertFalse(result["isError"], result)
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
                fields = result["structuredContent"]
                self.assertEqual((fields["w"], fields["sz"]), (WINDOW, PIXELS))
                self.assertEqual(fields["sha256"], hashlib.sha256(Path(fields["png"]).read_bytes()).hexdigest())

    def test_capture_limit_refuses_png_bytes_before_publication(self):
        self.peer.statuses = [window_status([204.8, 204.8], [256, 256])]
        self.peer.frame_pixels = [257, 257]
        with patch("mss_universal.MAX_FRAME_PIXELS", 256 * 256):
            with self.assertRaises(ToolFailure) as caught:
                self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(caught.exception.code, "CAPTURE_LIMIT")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_capture_axis_limit_matches_desktop(self):
        self.peer.frame_pixels = [16385, 1]
        with self.assertRaises(ToolFailure) as caught:
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(caught.exception.code, "CAPTURE_LIMIT")
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_capture_limit_bounds_encoded_png_before_base64_decode(self):
        with patch("mss_universal.MAX_PNG_BYTES", 8):
            with patch("mss_universal.base64.b64decode") as decode:
                with self.assertRaises(ToolFailure) as caught:
                    self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(caught.exception.code, "CAPTURE_LIMIT")
        decode.assert_not_called()
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_grab_wrong_window_never_has_a_receipt(self):
        self.peer.frame_window = WINDOW + 1
        with self.assertRaisesRegex(ToolFailure, "different window"):
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])

    def test_grab_implicit_selection_uses_first_verified_status_window(self):
        self.peer.statuses[0]["w"].append({"i": WINDOW + 1})
        self.peer.statuses[1]["w"].insert(0, {"i": WINDOW + 1})
        result = self.app.call("mss_grab", {"scale": 0.5})
        self.assertFalse(result["isError"])
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        grab = self.peer.calls[1][1]
        self.assertEqual((grab["w"], grab["scale"]), (WINDOW, 0.5))
        evidence = json.loads(Path(grab["out"]).with_suffix(".json").read_bytes())
        self.assertEqual((evidence["app_id"], evidence["pid"], evidence["w"]),
                         (self.app.app_id, PID, WINDOW))

    def test_grab_selects_an_explicit_non_first_window(self):
        self.peer.statuses[0]["w"].append({"i": WINDOW + 1})
        self.peer.statuses[1]["w"].append({"i": WINDOW + 1})
        self.peer.frame_window = WINDOW + 1
        result = self.app.call("mss_grab", {"w": WINDOW + 1})
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
        grab = self.peer.calls[1][1]
        evidence = json.loads(Path(grab["out"]).with_suffix(".json").read_bytes())
        self.assertFalse(result["isError"])
        self.assertEqual((grab["w"], evidence["w"]), (WINDOW + 1, WINDOW + 1))


    def test_grab_rejects_windows_from_another_process(self):
        self.peer.statuses[0]["pid"] = PID + 1
        with self.assertRaisesRegex(ToolFailure, "different process"):
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(self.peer.calls, [("ui__status", {})])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_grab_refuses_missing_or_ambiguous_window(self):
        for windows in ([{"i": WINDOW + 1}], [{"i": WINDOW}, {"i": WINDOW}], [{"i": True}]):
            with self.subTest(windows=windows):
                self.peer.statuses = [{"pid": PID, "app": "app.exe", "w": windows}]
                self.peer.calls.clear()
                with self.assertRaisesRegex(ToolFailure, "current status"):
                    self.app.call("mss_grab", {"w": WINDOW})
                self.assertEqual(self.peer.calls, [("ui__status", {})])
                self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_grab_requires_typed_window_number_in_pixel_metadata(self):
        self.peer.frame_window = float(WINDOW)
        with self.assertRaisesRegex(ToolFailure, "different window"):
            self.app.call("mss_grab", {"w": WINDOW})
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])

    def test_attached_read_only_participant_cannot_resize(self):
        self.store.share(self.app.app_id, "read")
        reader = Store(self.store_path, "reader", {"pid": 2, "birth": 200, "windows_session": 1}, lambda _: True)
        reader.attach(self.app.app_id)
        self.router.shared = reader
        for preview in (False, True):
            self.assert_error(self.resize(preview=preview), "CONTROL_REQUIRED")
        self.assertEqual(self.peer.calls, [])

    def test_transport_loss_quarantines_after_one_resize_request(self):
        self.peer.ack = TransportFailure("fixture reply lost")
        result = self.resize()
        self.assert_error(result, "OUTCOME_UNKNOWN")
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["code"], operation["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize"])

    def test_boolean_resize_acknowledgement_quarantines_without_capture(self):
        self.peer.ack = {"resize": [True, 1]}
        after = window_status([1, 1], [1, 1])
        self.peer.statuses[1:] = [after, after]
        self.peer.frame_pixels = [1, 1]

        result = self.resize(width=1, height=1)
        self.assert_error(result, "OUTCOME_UNKNOWN")
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize"])
        self.assertEqual(list(self.app.artifacts.iterdir()), [])

    def test_numeric_resize_acknowledgement_at_one_point_is_verified(self):
        self.peer.ack = {"resize": [1.0, 1.0]}
        after = window_status([1, 1], [1, 1])
        self.peer.statuses[1:] = [after, after]
        self.peer.frame_pixels = [1, 1]

        result = self.resize(width=1, height=1)
        self.assertFalse(result["isError"], result)
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("APPLIED", "VERIFIED"))

    def test_wrong_acknowledgement_quarantines_without_capture(self):
        self.peer.ack = {"resize": START}
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize"])

    def test_wrong_post_resize_geometry_is_unknown(self):
        self.peer.statuses[1] = window_status(START, [400, 300])
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__resize", "ui__status"])

    def test_resize_detects_geometry_change_during_capture(self):
        shifted = window_status([320.4, 180], PIXELS)
        shifted["w"][0]["dpi"] = 2.5
        self.peer.statuses[-1] = shifted
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__resize", "ui__status", "ui__grab", "ui__status"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")


    def test_resize_exit_after_frame_does_not_publish_verified_receipt(self):
        first = self.resize()["structuredContent"]
        retained = Path(first["png"])
        retained_receipt = retained.with_suffix(".json")
        preserved = (retained.read_bytes(), retained_receipt.read_bytes())

        self.peer.calls.clear()
        self.peer.statuses = [window_status(OBSERVED, PIXELS), window_status(START, [400, 300]),
                              window_status(START, [400, 300])]
        self.peer.ack = {"resize": START}
        self.peer.frame_pixels = [400, 300]
        self.peer.process.poll = lambda: 23 if not self.peer.statuses else None

        result = self.resize(width=START[0], height=START[1])
        self.assert_error(result, "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__resize", "ui__status", "ui__grab", "ui__status"])
        operation = self.store.operation(self.app.app_id, result["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["code"], operation["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        channel = json.loads((self.app.directory / "channel-state.json").read_bytes())
        self.assertEqual((channel["state"], channel["reason"]), ("OUTCOME_UNKNOWN", "APP_UNAVAILABLE"))
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual((retained.read_bytes(), retained_receipt.read_bytes()), preserved)
        new_pngs = set(self.app.artifacts.glob("*.png")) - {retained}
        self.assertEqual(len(new_pngs), 1)
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [retained_receipt])
        self.assert_error(self.resize(width=START[0], height=START[1]), "OUTCOME_UNKNOWN")
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)


    def test_resize_unserializable_status_does_not_publish_capture(self):
        cases = [(changed, preview) for changed in (False, True) for preview in (False, True)]
        for i, (changed, preview) in enumerate(cases):
            with self.subTest(changed=changed, preview=preview):
                if i:
                    self.doCleanups()
                    self.setUp()
                if preview:
                    self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
                    self.assertFalse(self.resize(preview=True)["isError"])
                prior = {path: path.read_bytes() for path in self.app.artifacts.glob("*.json")}
                self.peer.calls.clear()
                status = window_status(OBSERVED, PIXELS)
                self.peer.statuses = [window_status(START, [400, 300]), status, status] if changed else [status] * 2
                call = self.peer.call

                def with_overflow(name, args, **options):
                    response = call(name, args, **options)
                    if name == "ui__status" and not self.peer.statuses:
                        text = json.dumps(response["structuredContent"])
                        text = text[:-1] + ', "optional": {"value": 1e400}}'
                        return {"content": [{"type": "text", "text": text}]}
                    return response

                with (patch.object(self.peer, "call", side_effect=with_overflow),
                      patch.object(self.app, "record_capture", wraps=self.app.record_capture) as publish):
                    response = self.resize(preview=preview)
                publish.assert_not_called()
                self.assertEqual({p: p.read_bytes() for p in self.app.artifacts.glob("*.json")}, prior)
                code = "OUTCOME_UNKNOWN" if changed else "CAPTURE_UNVERIFIED"
                state = "OUTCOME_UNKNOWN" if changed else "FAILED"
                effect = "NOT_VERIFIED" if changed else "NOT_APPLIED"
                app_state = "OUTCOME_UNKNOWN" if changed else "READY"
                self.assert_error(response, code)
                fields = response["structuredContent"]
                receipt = self.store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]), (state, code, effect))
                self.assertEqual(self.app.state, app_state)
                self.assertEqual(self.store.app(self.app.app_id)["state"], app_state)
                self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), int(changed))
                self.assertEqual(sum(name == "ui__grab" for name, _ in self.peer.calls), 1)

    def test_transient_resize_exit_does_not_replace_previous_receipt(self):
        first = self.resize(preview=True)["structuredContent"]
        output = Path(first["png"])
        receipt = output.with_suffix(".json")
        previous = receipt.read_bytes()

        self.peer.calls.clear()
        self.peer.statuses = [window_status(OBSERVED, PIXELS), window_status(START, [400, 300]),
                              window_status(START, [400, 300])]
        self.peer.ack = {"resize": START}
        self.peer.frame_pixels = [400, 300]
        self.peer.process.poll = lambda: 23 if not self.peer.statuses else None

        self.assert_error(self.resize(width=START[0], height=START[1], preview=True), "OUTCOME_UNKNOWN")
        self.assertEqual(receipt.read_bytes(), previous)
        self.assertNotEqual(hashlib.sha256(output.read_bytes()).hexdigest(), first["sha256"])
        self.assertEqual(set(self.app.artifacts.iterdir()), {output, receipt})
        self.assertEqual(sum(name == "ui__resize" for name, _ in self.peer.calls), 1)

    def test_unchanged_resize_refuses_stale_capture_without_quarantine(self):
        shifted = window_status([320.4, 180], PIXELS)
        shifted["w"][0]["dpi"] = 2.5
        self.peer.statuses = [window_status(OBSERVED, PIXELS), shifted]
        self.assert_error(self.resize(), "STALE_GEOMETRY")
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__grab", "ui__status"])
        self.assertEqual(list(self.app.artifacts.glob("*.json")), [])
        self.assertEqual(self.app.state, "READY")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")

    def test_capture_from_wrong_window_is_unknown(self):
        self.peer.frame_window = WINDOW + 1
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")

    def test_capture_must_match_status_pixel_dimensions(self):
        self.peer.frame_pixels = [800, 450]
        self.assert_error(self.resize(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")

    def test_duplicate_size_capture_failure_does_not_quarantine_mutation(self):
        self.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        self.peer.corrupt_file = True
        self.assert_error(self.resize(), "CAPTURE_UNVERIFIED")
        self.assertEqual(self.store.app(self.app.app_id)["state"], "READY")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])


if __name__ == "__main__":
    unittest.main()
