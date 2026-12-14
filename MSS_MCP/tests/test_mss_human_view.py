"""Model-free contracts for compact attachment capture and pinned CAD presses."""

import base64
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch


helpers = os.environ.get("MSS_TEST_HELPERS")
if helpers:
    sys.path.insert(0, helpers)
tools = Path(os.environ.get("MSS_TEST_TOOLS", Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(tools))

from mss_profiles import Catalog, hold_regular_read
from mss_shared import Store
from mss_universal import App, MAX_SNAPSHOT_NAMES, Router, TOOLS, TransportFailure, result_json
from test_mss_resize import png_bytes


APP_ID = "app_" + "a" * 32
PID = 201
PNG = png_bytes(1, 1)
PATHS = (
    "body.app_view.file_toolbar.workspace_2d",
    "body.app_view.file_toolbar.workspace_3d",
)
APP_HASH = "A" * 64
GEOMETRY = {"if_layout_width": 320.5, "if_layout_height": 240, "if_dpi": 1.25}


def snapshot_ack(args):
    name = args["name"]
    text = json.dumps({"snapshot": name, "count": 0}) if args.get("json") else f"snapshot {name}: 0 nodes"
    return {"content": [{"type": "text", "text": text}], "isError": False}


class NativePeer:
    def __init__(self):
        self.process = SimpleNamespace(poll=lambda: None)
        self.calls = []
        self.node = {"id": "1e", "path": PATHS[0], "role": "button", "actions": "focus,press"}
        self.window = "2:0"
        self.frame_window = 0
        self.frame_png = PNG
        self.status = {"pid": PID, "app": "app.exe", "w": [{"i": 0, "sz": [320.5, 240], "dpi": 1.25}]}
        self.input_error = None
        self.input_ack = {"ok": 1}

    def call(self, name, args, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        self.calls.append((name, dict(args)))
        if name == "ui__ui":
            return result_json({"trees": [{"window": self.window, "nodes": [self.node]}]})
        if name == "ui__ui_act":
            return result_json({"result": "handled"})
        if name == "ui__status":
            return result_json(self.status)
        if name == "ui__activity":
            return result_json({"user_seq": 8})
        if name in {"ui__key", "ui__mouse", "ui__drop"}:
            if self.input_error is not None:
                return {"isError": True, "content": [
                    {"type": "text", "text": "failed: " + json.dumps(self.input_error)},
                ]}
            return result_json(self.input_ack)
        if name == "ui__ui_snap":
            return snapshot_ack(args)
        if name == "ui__ui_diff":
            return result_json({"native": name})
        if name == "ui__grab":
            Path(args["out"]).write_bytes(self.frame_png)
            response = result_json({"png": args["out"], "w": self.frame_window,
                                    "sz": [1, 1], "capture_kind": "pixels"})
            response["content"].append({"type": "image", "mimeType": "image/png",
                                        "data": base64.b64encode(self.frame_png).decode("ascii")})
            return response
        raise AssertionError(f"Unexpected call {name}")


class HumanViewTests(unittest.TestCase):
    def setUp(self):
        self.make_fixture()

    def make_fixture(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-human-view-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.store_path = root / "control.sqlite3"
        self.owner = self.store("owner", 1)
        self.owner.publish(APP_ID, {"state": "READY", "profile": "ai-cad"})
        self.app = App("ai-cad", APP_ID, root / "attachment-own")
        self.app.artifacts.mkdir(parents=True)
        self.app.plan = SimpleNamespace(access="read-only", allowed_press_paths=PATHS,
                                        app_image=root / "app.exe", app_sha256=APP_HASH, build_id=None)
        self.app.identity = {"app_pid": PID}
        self.app.receipt = lambda: {"status": "READY"}
        self.app.state = "READY"
        self.peer = self.app.peer = self.app.read_peer = NativePeer()
        self.app.native_tools = {"ui__grab", "ui__ui_act", "ui__key", "ui__mouse", "ui__status", "ui__activity"}
        self.router = Router.__new__(Router)
        self.router.initialized = True
        self.router.apps = {APP_ID: self.app}
        self.router.shared = self.owner

    def store(self, connection, pid):
        return Store(self.store_path, connection, {"pid": pid, "birth": 100, "windows_session": 1}, lambda _: True)

    def attach(self, mode):
        self.owner.share(APP_ID, mode)
        viewer = self.store("viewer", 2)
        viewer.attach(APP_ID)
        self.router.shared = viewer
        self.app.participant = True

    def call(self, tool_name, **args):
        return self.router.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"app_id": APP_ID} | args},
        })["result"]

    def act(self, **args):
        return self.call("mss_ui_act", **({"node": "1e", "w": "2:0", "action": "press"} | args))

    def assert_code(self, reply, code):
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["structuredContent"]["code"], code)

    def assert_preview(self):
        result = self.call("mss_grab", w=0, preview=True)
        self.assertFalse(result.get("isError", False), result)
        frame = result["structuredContent"]
        png = self.app.artifacts.resolve() / "preview.png"
        expected = {"png": str(png), "w": 0, "sz": [1, 1], "capture_kind": "pixels",
                    "app_id": APP_ID, "pid": PID, "sha256": hashlib.sha256(PNG).hexdigest()}
        if self.app.participant:
            expected |= {"human_view_resize": False, "human_view_control": False}
        self.assertEqual(frame, expected)
        self.assertEqual(png.read_bytes(), PNG)
        self.assertTrue(png.with_suffix(".json").is_file())
        self.assertTrue(all(part["type"] == "text" for part in result["content"]))
        self.assertEqual(self.peer.calls[-3:],
                         [("ui__status", {}), ("ui__grab", {"w": 0, "out": str(png)}), ("ui__status", {})])
        self.assertIsNone(self.app.build_png)

    def capture_bound_preview(self):
        self.app.plan.access = "semantic"
        self.peer.status["w"][0].update(sz=[1, 1], px=[1, 1], dpi=1)
        return self.call("mss_grab", w=0, preview=True, geometry=True, frame_binding=True)

    def test_bound_preview_refuses_stale_pointer_before_native_send(self):
        self.attach("control")
        self.app.native_tools.add("ui__ui")
        owner_router = Router.__new__(Router)
        owner_router.initialized = True
        owner_router.apps = {APP_ID: self.app}
        owner_router.shared = self.owner

        first = self.capture_bound_preview()
        self.assertFalse(first["isError"], first)
        initial = first["structuredContent"]
        self.assertEqual(initial["frame_sequence"], 0)

        with patch.object(self.app, "participant", False):
            mutation = owner_router.run_tool("mss_ui_act", {
                "app_id": APP_ID, "w": "2:0", "node": "1e", "action": "press",
            })
        self.assertFalse(mutation["isError"], mutation)
        self.assertEqual(mutation["structuredContent"]["effect"], "NOT_VERIFIED")
        sequence = mutation["structuredContent"]["operation_sequence"]
        pointer = {"w": 0, "k": "click", "x": 0.25, "y": 0.25,
                   "if_layout_width": 1, "if_layout_height": 1, "if_dpi": 1}

        stale = self.call("mss_ui_mouse", **pointer, if_frame_sequence=initial["frame_sequence"])
        self.assert_code(stale, "STALE_FRAME")
        self.assertEqual(stale["structuredContent"]["effect"], "NOT_DISPATCHED")
        self.assertEqual(stale["structuredContent"]["operation_state"], "CANCELLED")
        self.assertNotIn("ui__mouse", [name for name, _ in self.peer.calls])

        fresh = self.capture_bound_preview()
        self.assertFalse(fresh["isError"], fresh)
        current = fresh["structuredContent"]
        self.assertEqual(current, initial | {"frame_sequence": sequence})

        confirmed = self.call("mss_ui_mouse", **pointer, if_frame_sequence=sequence)
        self.assertFalse(confirmed["isError"], confirmed)
        self.assertEqual(confirmed["structuredContent"]["effect"], "NOT_VERIFIED")
        native = [args for name, args in self.peer.calls if name == "ui__mouse"]
        self.assertEqual(len(native), 1)
        self.assertNotIn("if_frame_sequence", native[0])

    def test_bound_pointer_recovers_the_committed_stale_refusal(self):
        for readback in (True, False):
            with self.subTest(readback=readback):
                self.make_fixture()
                self.attach("control")
                bound = self.capture_bound_preview()["structuredContent"]["frame_sequence"]
                self.assertEqual(bound, 0)
                mutation = self.owner.enqueue(APP_ID, "mss_ui_act")
                self.owner.wait_turn(mutation["operation_id"])
                self.owner.finish(mutation["operation_id"], "DISPATCHED")

                self.router.operation_recovery_lock = RLock()
                self.router.pending_operation_recovery = {}
                store = self.router.shared
                wait_turn = store.wait_turn
                recover = store.recover_operation
                committed = {}

                def lose_reply(operation_id, **kwargs):
                    committed.update(wait_turn(operation_id, **kwargs))
                    self.assertEqual((committed["state"], committed["code"], committed["started_at"]),
                                     ("CANCELLED", "STALE_FRAME", None))
                    raise sqlite3.OperationalError("fixture lost stale cancellation reply")

                recovery = recover if readback else sqlite3.OperationalError("fixture readback unavailable")
                previous_calls = self.peer.calls.copy()
                with (patch.object(store, "wait_turn", side_effect=lose_reply) as wait,
                      patch.object(store, "recover_operation", side_effect=recovery) as check):
                    result = self.call(
                        "mss_ui_mouse", w=0, k="click", x=0.25, y=0.25, if_frame_sequence=bound,
                        if_layout_width=1, if_layout_height=1, if_dpi=1,
                    )

                wait.assert_called_once()
                check.assert_called_once()
                self.assert_code(result, "STALE_FRAME" if readback else "COORDINATION_UNAVAILABLE")
                fields = result["structuredContent"]
                self.assertEqual(fields["effect"], "NOT_DISPATCHED")
                self.assertEqual(fields["operation_id"], committed["operation_id"])
                self.assertEqual(fields["operation_sequence"], committed["sequence"])
                if readback:
                    self.assertEqual(fields["operation_state"], "CANCELLED")
                    self.assertEqual(fields["operation_code"], "STALE_FRAME")
                else:
                    self.assertEqual(fields["operation_state"], "NOT_VERIFIED")
                    self.assertNotIn("operation_code", fields)
                    self.assertIn(committed["operation_id"], self.router.pending_operation_recovery)
                self.assertEqual(self.peer.calls, previous_calls)
                self.assertEqual(self.owner.operation(APP_ID, committed["operation_id"]), committed)
                self.assertEqual(self.owner.app(APP_ID)["state"], "READY")

    def test_bound_preview_omits_sequence_for_mutation_settled_during_capture(self):
        self.attach("control")
        original = self.peer.call

        def capture(name, args, **kwargs):
            result = original(name, args, **kwargs)
            if name == "ui__grab":
                queued = self.owner.enqueue(APP_ID, "mss_ui_act")
                self.assertEqual(self.owner.wait_turn(queued["operation_id"])["state"], "RUNNING")
                self.owner.finish(queued["operation_id"], "DISPATCHED")
            return result

        with patch.object(self.peer, "call", side_effect=capture):
            observed = self.capture_bound_preview()
        self.assertFalse(observed["isError"], observed)
        self.assertNotIn("frame_sequence", observed["structuredContent"])
        self.assertEqual(observed["structuredContent"]["sha256"], hashlib.sha256(PNG).hexdigest())

    def test_bound_preview_requires_control_for_sequence_and_geometry_for_input(self):
        self.attach("read")
        observed = self.capture_bound_preview()
        self.assertFalse(observed["isError"], observed)
        self.assertNotIn("frame_sequence", observed["structuredContent"])

        self.assert_code(self.call("mss_grab", w=0, preview=True, frame_binding=True), "INVALID_ARGUMENT")
        self.assert_code(self.call("mss_ui_mouse", w=0, k="click", x=0, y=0, if_frame_sequence=0),
                         "INVALID_ARGUMENT")
        mouse = {"w": 0, "k": "click", "x": 0, "y": 0,
                 "if_layout_width": 1, "if_layout_height": 1, "if_dpi": 1}
        for invalid in (True, -1, 2**63, 0.0):
            self.assert_code(self.call("mss_ui_mouse", **mouse, if_frame_sequence=invalid), "INVALID_ARGUMENT")
        self.assert_code(self.call("mss_ui_mouse", **mouse, if_frame_sequence=0), "CONTROL_REQUIRED")
        self.assertNotIn("ui__mouse", [name for name, _ in self.peer.calls])

    def test_bound_preview_omits_sequence_while_another_client_is_running(self):
        self.attach("control")
        op = self.owner.enqueue(APP_ID, "mss_ui_act")
        self.owner.wait_turn(op["operation_id"])
        observed = self.capture_bound_preview()
        self.assertFalse(observed["isError"], observed)
        self.assertNotIn("frame_sequence", observed["structuredContent"])

    def test_preview_uses_the_attachment_artifacts_for_both_admitted_access_modes(self):
        self.attach("read")
        for access in ("semantic", "read-only"):
            with self.subTest(access=access):
                self.app.plan.access = access
                self.assert_preview()

    def test_attached_preview_refuses_frame_after_read_client_exit(self):
        self.attach("read")
        reader = self.app.read_peer = NativePeer()
        receipt = self.app.artifacts / "preview.json"
        first = self.call("mss_grab", w=0, preview=True)
        self.assertFalse(first["isError"], first)
        previous = receipt.read_bytes()
        reader.calls.clear()
        reader.process.poll = lambda: 23 if len(reader.calls) == 2 else None

        reply = self.call("mss_grab", w=0, preview=True)

        self.assert_code(reply, "APP_UNAVAILABLE")
        self.assertNotIn("png", reply["structuredContent"])
        self.assertEqual(receipt.read_bytes(), previous)
        self.assertEqual([name for name, _ in reader.calls], ["ui__status", "ui__grab"])
        self.assertEqual(self.peer.calls, [])
        self.assertIsNone(self.peer.process.poll())
        self.assertEqual(self.owner.app(APP_ID)["state"], "READY")
        self.assertEqual(self.owner.operations(APP_ID), [])

    def test_same_frame_reports_control_downgrade_at_publication(self):
        self.app.profile = "rudraoffice"
        self.app.plan.access = "semantic"
        self.app.native_tools.add("ui__resize")
        self.attach("control")
        first = self.call("mss_grab", w=0, preview=True)["structuredContent"]
        native_call = self.peer.call

        def capture_then_downgrade(name, args):
            reply = native_call(name, args)
            if name == "ui__grab":
                self.owner.share(APP_ID, "read")
            return reply

        with patch.object(self.peer, "call", side_effect=capture_then_downgrade):
            result = self.call("mss_grab", w=0, preview=True)
        self.assertFalse(result["isError"], result)
        second = result["structuredContent"]
        self.assertEqual((first["png"], first["sha256"]), (second["png"], second["sha256"]))
        self.assertIs(first.get("human_view_control"), True)
        self.assertIs(second.get("human_view_control"), False)
        self.assertIs(second.get("human_view_resize"), False)
        self.assertEqual(self.owner.operations(APP_ID), [])

    def test_attached_preview_rechecks_read_grant_after_capture(self):
        for new_state, expected_code in (("read", None), ("private", "NOT_ATTACHED"), ("OUTCOME_UNKNOWN", None),
                                         ("OWNER_LOST", "OWNER_LOST"), ("CLOSED", "CLOSED")):
            with self.subTest(new_state=new_state):
                self.owner.publish("app_" + new_state.lower(), {"state": "READY", "profile": "ai-cad"})
                app_id = "app_" + new_state.lower()
                self.app.app_id = app_id
                self.router.apps = {app_id: self.app}
                self.app.artifacts = self.app.directory / new_state
                self.app.artifacts.mkdir()
                self.owner.share(app_id, "control")
                viewer = self.store("viewer", 2)
                viewer.attach(app_id)
                self.router.shared = viewer
                self.app.participant = True
                first = self.call("mss_grab", app_id=app_id, w=0, preview=True)
                self.assertFalse(first["isError"], first)
                receipt = self.app.artifacts / "preview.json"
                previous = receipt.read_bytes()
                self.peer.calls.clear()
                send = self.peer.call

                def capture_then_change_grant(name, args):
                    reply = send(name, args)
                    if name == "ui__grab":
                        if new_state in {"read", "private"}:
                            self.owner.share(app_id, new_state)
                        else:
                            self.owner.update_state(app_id, new_state)
                    return reply

                with (patch.object(self.peer, "call", side_effect=capture_then_change_grant),
                      patch.object(self.app, "record_capture", wraps=self.app.record_capture) as publish):
                    result = self.call("mss_grab", app_id=app_id, w=0, preview=True)
                self.assertEqual(publish.call_count, int(expected_code is None))
                expected_calls = ["ui__status", "ui__grab"] + (["ui__status"] if expected_code is None else [])
                self.assertEqual([name for name, _ in self.peer.calls], expected_calls)
                if expected_code is None:
                    self.assertFalse(result["isError"], result)
                    self.assertEqual(result["structuredContent"], first["structuredContent"])
                else:
                    self.assert_code(result, expected_code)
                    self.assertNotIn("png", result["structuredContent"])
                    self.assertEqual(receipt.read_bytes(), previous)
                self.assertEqual(self.owner.operations(app_id), [])

    def test_attached_retained_capture_checks_read_access_before_publishing(self):
        for transition, expected in (("read", None), ("OUTCOME_UNKNOWN", None), ("private", "NOT_ATTACHED"),
                                     ("OWNER_LOST", "OWNER_LOST"), ("CLOSED", "CLOSED")):
            with self.subTest(transition=transition):
                self.make_fixture()
                self.attach("control")
                first = self.call("mss_grab", w=0)
                self.assertFalse(first["isError"], first)
                original = Path(first["structuredContent"]["png"])
                sidecar = original.with_suffix(".json")
                original_bytes = (original.read_bytes(), sidecar.read_bytes())
                self.peer.calls.clear()
                send = self.peer.call

                def capture_then_transition(name, args):
                    reply = send(name, args)
                    if name == "ui__grab":
                        if transition in {"read", "private"}:
                            self.owner.share(APP_ID, transition)
                        else:
                            self.owner.update_state(APP_ID, transition)
                    return reply

                with patch.object(self.peer, "call", side_effect=capture_then_transition):
                    result = self.call("mss_grab", w=0)
                expected_calls = ["ui__status", "ui__grab"] + (["ui__status"] if expected is None else [])
                self.assertEqual([name for name, _ in self.peer.calls], expected_calls)
                attempted = Path(self.peer.calls[1][1]["out"])
                self.assertNotEqual(attempted, original)
                self.assertEqual((original.read_bytes(), sidecar.read_bytes()), original_bytes)
                self.assertEqual(self.app.retained_captures, 2)
                self.assertEqual(self.owner.operations(APP_ID), [])

                if expected is None:
                    self.assertFalse(result["isError"], result)
                    self.assertEqual(result["structuredContent"]["png"], str(attempted))
                    self.assertTrue(any(part.get("type") == "image" for part in result["content"]))
                    self.assertTrue(attempted.with_suffix(".json").is_file())
                else:
                    self.assert_code(result, expected)
                    self.assertNotIn("png", result["structuredContent"])
                    self.assertFalse(any(part.get("type") == "image" for part in result["content"]))
                    self.assertFalse(attempted.with_suffix(".json").exists())
                    self.assertEqual(attempted.read_bytes(), PNG)

    def test_grab_rechecks_attachment_access_after_final_window_status(self):
        for flags in ({}, {"metadata_only": True}, {"preview": True}):
            with self.subTest(flags=flags):
                self.make_fixture()
                self.attach("control")
                first = self.call("mss_grab", w=0, **flags)
                self.assertFalse(first["isError"], first)
                original = Path(first["structuredContent"]["png"]).with_suffix(".json")
                previous = original.read_bytes()
                self.peer.calls.clear()
                send = self.peer.call

                def close_grant_after_status(name, args):
                    reply = send(name, args)
                    if name == "ui__status" and len(self.peer.calls) == 3:
                        self.owner.share(APP_ID, "private")
                    return reply

                with patch.object(self.peer, "call", side_effect=close_grant_after_status):
                    reply = self.call("mss_grab", w=0, **flags)
                self.assert_code(reply, "NOT_ATTACHED")
                self.assertNotIn("png", reply["structuredContent"])
                self.assertFalse(any(part.get("type") == "image" for part in reply["content"]))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab", "ui__status"])
                attempted = Path(self.peer.calls[1][1]["out"])
                self.assertEqual(attempted.read_bytes(), PNG)
                self.assertEqual(original.read_bytes(), previous)
                if not flags.get("preview"):
                    self.assertFalse(attempted.with_suffix(".json").exists())
                self.assertEqual(self.owner.operations(APP_ID), [])
                self.assertEqual(self.app.state, "READY")

    def test_attached_retained_capture_requires_same_live_read_client(self):
        self.attach("read")
        reader = self.app.read_peer = NativePeer()
        reader.process.poll = lambda: 23 if len(reader.calls) == 2 else None

        result = self.call("mss_grab", w=0)

        self.assert_code(result, "APP_UNAVAILABLE")
        self.assertNotIn("png", result["structuredContent"])
        self.assertFalse(any(part.get("type") == "image" for part in result["content"]))
        self.assertEqual([name for name, _ in reader.calls], ["ui__status", "ui__grab"])
        self.assertFalse(Path(reader.calls[-1][1]["out"]).with_suffix(".json").exists())
        self.assertEqual(self.peer.calls, [])
        self.assertIsNone(self.peer.process.poll())
        self.assertEqual(self.owner.app(APP_ID)["state"], "READY")
        self.assertEqual(self.owner.operations(APP_ID), [])

    def test_attached_preview_rechecks_owner_liveness_without_sweeping(self):
        self.attach("read")
        viewer = self.router.shared
        owner_live = True
        send = self.peer.call

        def capture_then_lose_owner(name, args):
            nonlocal owner_live
            result = send(name, args)
            if name == "ui__grab":
                owner_live = False
            return result

        with (patch.object(self.peer, "call", side_effect=capture_then_lose_owner),
              patch.object(viewer, "is_live", side_effect=lambda identity: identity["pid"] != 1 or owner_live)):
            reply = self.call("mss_grab", w=0, preview=True)

        self.assert_code(reply, "OWNER_LOST")
        self.assertFalse((self.app.artifacts / "preview.json").exists())
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__grab"])
        self.assertEqual(self.owner.owned_app_snapshot(APP_ID)["state"], "READY")

    def test_stable_view_replaces_pixels_after_separate_owner_action_without_resize(self):
        owner_app = self.app
        owner_app.plan.access = "semantic"
        owner_router = self.router
        renderer = self.peer
        layout, dpi = [1, 1], 1.0
        renderer.status["w"][0].update(sz=layout, px=[1, 1], dpi=dpi)

        self.owner.share(APP_ID, "read")
        viewer = self.store("stable-view", 3)
        viewer.attach(APP_ID)
        viewing_copy = App(owner_app.profile, APP_ID, owner_app.directory.parent / "stable-view")
        viewing_copy.participant = True
        viewing_copy.state = "READY"
        viewing_copy.artifacts.mkdir(parents=True)
        viewing_copy.identity = owner_app.identity
        viewing_copy.plan = SimpleNamespace(access="read-only", app_image=owner_app.plan.app_image,
                                            app_sha256=APP_HASH, build_id=None)
        viewing_copy.receipt = owner_app.receipt
        viewing_copy.peer = NativePeer()
        viewing_copy.native_tools = {"ui__grab", "ui__status"}
        reader = viewing_copy.read_peer = NativePeer()
        reader.status = renderer.status
        viewer_router = Router.__new__(Router)
        viewer_router.initialized = True
        viewer_router.apps = {APP_ID: viewing_copy}
        viewer_router.shared = viewer

        def invoke(router, tool, **options):
            return router.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": {"app_id": APP_ID, **options}},
            })["result"]

        def preview():
            response = invoke(viewer_router, "mss_grab", w=0, preview=True, geometry=True)
            self.assertFalse(response["isError"], response)
            return response["structuredContent"]

        changed = png_bytes(1, 1, shade=0x40)
        original_send, reader_send = renderer.call, reader.call

        def act_then_render(name, args, **options):
            result = original_send(name, args, **options)
            if name == "ui__ui_act":
                renderer.frame_png = changed
            return result

        def read_rendered_frame(name, args):
            reader.frame_png = renderer.frame_png
            return reader_send(name, args)

        with (patch.object(renderer, "call", side_effect=act_then_render),
              patch.object(reader, "call", side_effect=read_rendered_frame)):
            before = preview()
            path = Path(before["png"])
            self.assertEqual(path.read_bytes(), PNG)
            pressed = invoke(owner_router, "mss_ui_act", w="2:0", node="1e", action="press")
            self.assertFalse(pressed["isError"], pressed)
            self.assertEqual(pressed["structuredContent"]["effect"], "NOT_VERIFIED")
            after = preview()

        self.assertEqual(path.parent, viewing_copy.artifacts)
        self.assertEqual(after, before | {"sha256": hashlib.sha256(changed).hexdigest()})
        self.assertEqual((before["app_id"], before["pid"], before["w"]), (APP_ID, PID, 0))
        self.assertEqual((before["layout_size"], before["dpi"], before["sz"]), (layout, dpi, [1, 1]))
        self.assertEqual(before["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertNotEqual(before["sha256"], after["sha256"])
        self.assertEqual(path.read_bytes(), changed)
        self.assertEqual(json.loads(path.with_suffix(".json").read_bytes())["sha256"], after["sha256"])
        self.assertEqual(sorted(artifact.name for artifact in viewing_copy.artifacts.iterdir()),
                         ["preview.json", "preview.png"])
        self.assertEqual(list(owner_app.artifacts.iterdir()), [])
        self.assertEqual([name for name, _ in renderer.calls], ["ui__ui", "ui__ui_act"])
        self.assertEqual([name for name, _ in reader.calls], ["ui__status", "ui__grab", "ui__status"] * 2)
        self.assertEqual([op["tool"] for op in self.owner.operations(APP_ID)], ["mss_ui_act"])

    def test_preview_preserves_owned_read_only_and_rejects_wrong_window(self):
        self.assert_preview()
        self.peer.frame_window = 8
        self.assert_code(self.call("mss_grab", w=0, preview=True), "CAPTURE_UNVERIFIED")

    def test_snapshot_write_and_diff_are_owner_only(self):
        self.app.native_tools.update({"ui__ui_snap", "ui__ui_diff"})
        for permission in ("read", "control"):
            self.attach(permission)
            for tool, args in (("mss_ui_snap", {"name": "fixture"}), ("mss_ui_diff", {"a": "fixture"})):
                with self.subTest(permission=permission, tool=tool):
                    self.assert_code(self.call(tool, **args), "OWNER_REQUIRED")
        self.assertEqual(self.peer.calls, [])

    def test_snapshot_catalog_declares_observation_storage_mutation(self):
        tools = {item["name"]: item for item in TOOLS}
        annotations = tools["mss_ui_snap"]["annotations"]
        self.assertFalse(annotations["readOnlyHint"])
        self.assertFalse(annotations["idempotentHint"])
        self.assertTrue(tools["mss_ui_diff"]["annotations"]["readOnlyHint"])


    def test_owned_snapshot_bounded_names_and_owner_diff(self):
        self.app.native_tools.update({"ui__ui_snap", "ui__ui_diff"})
        self.assert_code(self.call("mss_ui_snap", name=""), "INVALID_ARGUMENT")
        for number in range(MAX_SNAPSHOT_NAMES):
            self.assertFalse(self.call("mss_ui_snap", name=f"frame{number}")["isError"])
        self.assert_code(self.call("mss_ui_snap", name="over-limit"), "SNAPSHOT_LIMIT")
        self.assertFalse(self.call("mss_ui_snap", name="frame0")["isError"])
        self.assertFalse(self.call("mss_ui_diff", a="frame0")["isError"])
        native_calls = self.peer.calls
        self.assertEqual(len(native_calls), MAX_SNAPSHOT_NAMES + 2)
        self.assertEqual(native_calls[-1], ("ui__ui_diff", {"a": "frame0"}))

    def test_snapshot_queue_deadline_refuses_while_prior_operation_is_running(self):
        self.app.native_tools.add("ui__ui_snap")
        prior = self.owner.enqueue(APP_ID, "mss_ui_key")
        self.owner.wait_turn(prior["operation_id"])

        blocked = self.call("mss_ui_snap", name="later", queue_timeout_ms=30)

        self.assert_code(blocked, "CANCELLED")
        details = blocked["structuredContent"]
        self.assertEqual((details["operation_code"], details["effect"]), ("DEADLINE_EXPIRED", "NOT_DISPATCHED"))
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(self.app.snapshot_names, set())
        self.owner.finish(prior["operation_id"], "DISPATCHED", "DISPATCHED")
        args = {"name": "later"}
        saved = self.call("mss_ui_snap", **args)
        self.assertFalse(saved["isError"], saved)
        self.assertEqual(saved["content"], snapshot_ack(args)["content"])
        record = self.owner.operation(APP_ID, saved["structuredContent"]["operation_id"])
        self.assertGreater(record["sequence"], details["operation_sequence"])
        self.assertEqual((record["tool"], record["state"], record["effect"]),
                         ("mss_ui_snap", "DISPATCHED", "NOT_VERIFIED"))
        self.assertEqual(self.peer.calls, [("ui__ui_snap", args)])

    def test_snapshot_json_ack_checks_name_and_count_without_replaying(self):
        for acknowledgement in ({"snapshot": "current", "count": 0},
                                 {"snapshot": "other", "count": 0},
                                 {"snapshot": "current", "count": True}):
            with self.subTest(ack=acknowledgement):
                self.make_fixture()
                self.app.native_tools.add("ui__ui_snap")
                args = {"name": "current", "w": "2:0", "json": True}
                native_result = {"content": [{"type": "text", "text": json.dumps(acknowledgement)}], "isError": False}
                def respond(_name, _args, *, dispatch_deadline, before_send):
                    self.assertIsNotNone(dispatch_deadline)
                    before_send()()
                    return native_result

                with patch.object(self.peer, "call", side_effect=respond) as remote:
                    result = self.call("mss_ui_snap", **args)
                    details = result["structuredContent"]
                    receipt = self.owner.operation(APP_ID, details["operation_id"])
                    if acknowledgement["snapshot"] == "current" and type(acknowledgement["count"]) is int:
                        self.assertFalse(result["isError"], result)
                        self.assertEqual(result["content"], native_result["content"])
                        self.assertEqual((details["snapshot"], details["count"]), ("current", 0))
                        expected = "DISPATCHED"
                    else:
                        self.assert_code(result, "OUTCOME_UNKNOWN")
                        self.assert_code(self.call("mss_ui_snap", **args), "APP_UNAVAILABLE")
                        expected = "OUTCOME_UNKNOWN"
                    self.assertEqual((receipt["state"], receipt["effect"]), (expected, "NOT_VERIFIED"))
                    remote.assert_called_once()
                    self.assertEqual(remote.call_args.args, ("ui__ui_snap", args))

    def test_snapshot_timeout_remains_unknown_and_not_retried(self):
        self.app.native_tools.add("ui__ui_snap")
        calls = []

        def lose_reply(name, args, *, dispatch_deadline, before_send):
            self.assertIsNotNone(dispatch_deadline)
            before_send()()
            calls.append((name, args))
            raise TransportFailure("synthetic reply loss")

        self.peer.call = lose_reply
        first = self.call("mss_ui_snap", name="fixture")
        self.assert_code(first, "OUTCOME_UNKNOWN")
        operation = self.owner.operation(APP_ID, first["structuredContent"]["operation_id"])
        self.assertEqual((operation["state"], operation["effect"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.owner.app(APP_ID)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")
        self.assert_code(self.call("mss_ui_snap", name="fixture"), "APP_UNAVAILABLE")
        self.assertEqual(calls, [("ui__ui_snap", {"name": "fixture"})])

    def test_snapshot_timeout_preserves_unknown_when_channel_report_cannot_be_written(self):
        self.app.native_tools.add("ui__ui_snap")
        def lose_reply(_name, _args, *, dispatch_deadline, before_send):
            self.assertIsNotNone(dispatch_deadline)
            before_send()()
            raise TransportFailure("private transport detail")

        with (patch.object(self.peer, "call", side_effect=lose_reply) as native,
              patch("mss_universal.write_record", side_effect=OSError("private disk detail")) as evidence,
              patch("sys.stderr", new_callable=StringIO) as diagnostics):
            result = self.call("mss_ui_snap", name="fixture")
            self.assert_code(result, "OUTCOME_UNKNOWN")
            self.assert_code(self.call("mss_ui_snap", name="fixture"), "APP_UNAVAILABLE")

        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")
        self.assertEqual(self.app.snapshot_names, {"fixture"})
        native.assert_called_once()
        self.assertEqual(native.call_args.args, ("ui__ui_snap", {"name": "fixture"}))
        evidence.assert_called_once_with(self.app.directory / "channel-state.json", self.app.record())
        self.assertFalse((self.app.directory / "channel-state.json").exists())
        self.assertIn("Unable to save the channel state", diagnostics.getvalue())
        self.assertNotIn("private", diagnostics.getvalue() + str(result))

    def test_observation_transport_loss_survives_channel_report_error(self):
        with (patch.object(self.peer, "call", side_effect=TransportFailure("synthetic transport loss")) as native,
              patch("mss_universal.write_record", side_effect=OSError("synthetic disk failure")) as evidence,
              patch.object(sys, "stderr", None),
              patch.object(sys, "stdout", new_callable=StringIO) as stdout):
            self.assert_code(self.call("mss_activity"), "TRANSPORT_LOST")
            self.assert_code(self.call("mss_activity"), "APP_UNAVAILABLE")

        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(self.app.state, "TRANSPORT_LOST")
        native.assert_called_once_with("ui__activity", {})
        evidence.assert_called_once_with(self.app.directory / "channel-state.json", self.app.record())

    def test_observation_transport_loss_preserves_existing_unknown_mutation(self):
        self.app.plan.access = "semantic"
        self.app.read_peer = reader = NativePeer()
        self.peer.input_ack = {}
        result = self.call("mss_ui_key", w=0, c="Tab")
        self.assert_code(result, "OUTCOME_UNKNOWN")
        operation_id = result["structuredContent"]["operation_id"]
        original = self.owner.operation(APP_ID, operation_id)
        self.assertEqual(original["state"], "OUTCOME_UNKNOWN")

        with patch.object(reader, "call", side_effect=TransportFailure("synthetic read failure")) as native:
            self.assert_code(self.call("mss_activity"), "TRANSPORT_LOST")
            native.assert_called_once_with("ui__activity", {})

        self.assertEqual(self.app.state, "OUTCOME_UNKNOWN")
        saved = json.loads((self.app.directory / "channel-state.json").read_bytes())
        self.assertEqual(saved["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.owner.app(APP_ID)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.owner.operation(APP_ID, operation_id), original)
        self.assert_code(self.call("mss_ui_key", w=0, c="Tab"), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__key"])

    def test_queued_input_keeps_unknown_receipt_when_channel_report_fails(self):
        self.app.plan.access = "semantic"
        self.peer.input_error = {"err": "synthetic result without an applied flag"}
        with patch("mss_universal.write_record", side_effect=OSError("synthetic disk failure")) as evidence:
            result = self.call("mss_ui_key", w=0, c="Tab")
            self.assert_code(result, "OUTCOME_UNKNOWN")
            self.assert_code(self.call("mss_ui_key", w=0, c="Tab"), "OUTCOME_UNKNOWN")

        fields = result["structuredContent"]
        operation = self.owner.operation(APP_ID, fields["operation_id"])
        self.assertEqual((operation["state"], operation["code"], operation["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertIn("native_result", fields)
        self.assertEqual(self.owner.app(APP_ID)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__key"])
        evidence.assert_called_once_with(self.app.directory / "channel-state.json", self.app.record())

    def test_read_viewer_cannot_dispatch_press(self):
        self.attach("read")
        self.assert_code(self.act(), "CONTROL_REQUIRED")
        self.assertEqual(self.peer.calls, [])

    def test_control_viewer_can_press_only_fresh_matching_native_buttons(self):
        self.attach("control")
        for path in PATHS:
            with self.subTest(path=path):
                self.peer.node["path"] = path
                reply = self.act()
                self.assertFalse(reply.get("isError", False), reply)
                self.assertEqual(reply["structuredContent"]["effect"], "NOT_VERIFIED")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__ui", "ui__ui_act"] * 2)

    def test_read_only_blocks_unrelated_action_before_native_dispatch(self):
        for patch in ({"action": "focus"}, {"v": "unexpected"}):
            self.assert_code(self.act(**patch), "READ_ONLY_PROFILE")
        self.assert_code(self.call("mss_ui_key", w=0, c="KeyA"), "READ_ONLY_PROFILE")
        self.assertEqual(self.peer.calls, [])

    def test_wrong_path_role_window_or_action_offer_cannot_dispatch(self):
        cases = [
            ("path", PATHS[0] + "_other", "READ_ONLY_PROFILE"),
            ("role", "text", "READ_ONLY_PROFILE"),
            ("actions", "focus", "UNSUPPORTED"),
            ("id", "wrong", "UNKNOWN_NODE"),
        ]
        for key, value, code in cases:
            with self.subTest(key=key):
                previous = self.peer.node[key]
                self.peer.node[key] = value
                self.assert_code(self.act(), code)
                self.peer.node[key] = previous
        self.assert_code(self.act(w="2:1"), "UNKNOWN_NODE")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__ui"] * 5)

    def test_catalog_policy_is_literal_and_bound_to_exact_app_digest(self):
        policy = {"app_sha256": APP_HASH, "paths": list(PATHS)}
        catalog = Catalog.__new__(Catalog)
        catalog.entries = {"ai-cad": {"allowed_presses": policy}, "todo": {}}
        catalog.validate_allowed_presses("ai-cad", "native", "read-only", policy)
        self.assertEqual(catalog.press_paths("ai-cad", APP_HASH.lower()), PATHS)
        self.assertEqual(catalog.press_paths("ai-cad", "B" * 64), ())
        self.assertEqual(catalog.press_paths("todo", APP_HASH), ())
        for profile, item in (("todo", policy), ("ai-cad", policy | {"paths": ["body.*", PATHS[1]]}),
                              ("ai-cad", policy | {"paths": [PATHS[0], PATHS[0]]})):
            with self.assertRaises(ValueError):
                catalog.validate_allowed_presses(profile, "native", "read-only", item)

    def test_app_local_text_dispatch_keeps_window_activity_and_queue(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        args = {"w": 0, "t": "MSS \u041f\u0440\u0438\u0432\u0435\u0442 \u2713",
                "wait": True, "if_user_seq": 8}
        result = self.call("mss_ui_key", **args, **GEOMETRY)
        self.assertFalse(result.get("isError", False), result)
        outcome = result["structuredContent"]
        self.assertEqual(outcome["code"], "DISPATCHED")
        self.assertEqual(outcome["operation_state"], "DISPATCHED")
        self.assertEqual(outcome["effect"], "NOT_VERIFIED")
        self.assertEqual(self.peer.calls,
                         [("ui__status", {}), ("ui__activity", {}), ("ui__status", {}), ("ui__key", args)])

    def test_revoked_control_during_activity_read_prevents_key_dispatch(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        native = self.peer.call

        def downgrade_after_activity(name, args, **options):
            result = native(name, args, **options)
            if name == "ui__activity":
                self.owner.share(APP_ID, "read")
            return result

        with patch.object(self.peer, "call", side_effect=downgrade_after_activity):
            result = self.call("mss_ui_key", w=0, t="MSS test", if_user_seq=8, **GEOMETRY)
        self.assert_code(result, "CONTROL_REQUIRED")
        op = self.owner.operation(APP_ID, result["structuredContent"]["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("FAILED", "NOT_VERIFIED"))
        self.assertEqual(self.peer.calls, [("ui__status", {}), ("ui__activity", {})])
        self.assertEqual(self.app.state, "READY")

    def test_matched_activity_does_not_validate_a_changed_raw_input_window(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        self.app.native_tools.add("ui__drop")
        (self.app.artifacts / "fixture.txt").write_text("fixture", encoding="utf-8")
        original_status = self.peer.status
        native = self.peer.call
        changed_size = original_status["w"][0] | {"sz": [330, 240]}
        second_window = {"i": 1, "sz": [200, 200], "dpi": 1}
        for tool, args, status, code in (
            ("mss_ui_key", {"c": "Tab"}, original_status | {"closed": [{"i": 0}]}, "UNKNOWN_WINDOW"),
            ("mss_ui_key", {"c": "Tab"}, original_status | {"app": "neighbor.exe"}, "IDENTITY_UNVERIFIED"),
            ("mss_ui_mouse", {"k": "click", "x": 11, "y": 12},
             original_status | {"w": [changed_size]}, "STALE_GEOMETRY"),
            ("mss_ui_drop", {"file": "fixture.txt", "x": 11, "y": 12},
             original_status | {"w": [*original_status["w"], second_window]}, "UNSUPPORTED"),
        ):
            with self.subTest(tool=tool, code=code):
                self.peer.status = original_status
                self.peer.calls.clear()

                def change_window_on_activity(name, args, **options):
                    reply = native(name, args, **options)
                    if name == "ui__activity":
                        self.peer.status = status
                    return reply

                geometry = {} if tool == "mss_ui_drop" else GEOMETRY
                with patch.object(self.peer, "call", side_effect=change_window_on_activity):
                    result = self.call(tool, w=0, if_user_seq=8, **args, **geometry)
                self.assert_code(result, code)
                fields = result["structuredContent"]
                self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_VERIFIED"))
                receipt = self.owner.operation(APP_ID, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", code, "NOT_VERIFIED"))
                self.assertEqual([name for name, _ in self.peer.calls],
                                 ["ui__status", "ui__activity", "ui__status"])
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.owner.app(APP_ID)["state"], "READY")

    def test_late_raw_input_preflight_stops_at_the_original_deadline(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        native = self.peer.call

        for late, expected in (
                ("ui__status", ["ui__status"]),
                ("ui__activity", ["ui__status", "ui__activity"])):
            with self.subTest(late=late):
                deadline_clock = [100.0]
                deadlines = []
                self.peer.calls.clear()

                def observe(name, args, **options):
                    deadlines.append((options.get("dispatch_deadline"), options.get("reply_deadline")))
                    reply = native(name, args, **options)
                    if name == late:
                        deadline_clock[0] = 100.051
                        if name == "ui__activity":
                            return result_json({"user_seq": 9})
                    return reply

                with (patch("mss_universal.monotonic", side_effect=lambda: deadline_clock[0]),
                      patch("mss_shared.monotonic", side_effect=lambda: deadline_clock[0]),
                      patch.object(self.peer, "call", side_effect=observe)):
                    result = self.call("mss_ui_key", w=0, c="Tab", if_user_seq=8, queue_timeout_ms=50, **GEOMETRY)

                self.assert_code(result, "DEADLINE_EXPIRED")
                fields = result["structuredContent"]
                receipt = self.owner.operation(APP_ID, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_APPLIED"))
                self.assertEqual([name for name, _ in self.peer.calls], expected)
                self.assertEqual(deadlines, [(100.05, 100.05)] * len(expected))
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(self.owner.app(APP_ID)["state"], "READY")

    def test_lost_raw_activity_reply_keeps_transport_failure_separate_from_expiry(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        clock = [100.0]
        native = self.peer.call

        def lose_activity(name, args, **options):
            reply = native(name, args, **options)
            if name == "ui__activity":
                self.assertEqual(options["reply_deadline"], options["dispatch_deadline"])
                clock[0] = options["reply_deadline"] + 0.001
                raise TransportFailure("fixture lost activity reply")
            return reply

        with (patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.peer, "call", side_effect=lose_activity)):
            result = self.call("mss_ui_key", w=0, c="Tab", if_user_seq=8, queue_timeout_ms=50, **GEOMETRY)

        self.assert_code(result, "TRANSPORT_LOST")
        fields = result["structuredContent"]
        self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_VERIFIED"))
        receipt = self.owner.operation(APP_ID, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "TRANSPORT_LOST", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__activity"])
        self.assertEqual(self.app.state, "TRANSPORT_LOST")

    def test_late_window_confirmation_keeps_expired_input_undispatched(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        clock = 100.0
        native = self.peer.call

        def expire_during_confirmation(name, args, **options):
            nonlocal clock
            reply = native(name, args, **options)
            if name == "ui__status" and len(self.peer.calls) == 3:
                self.assertEqual(options["reply_deadline"], options["dispatch_deadline"])
                clock = options["reply_deadline"] + 0.001
                return result_json(self.peer.status | {"closed": [{"i": 0}]})
            return reply

        with (patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=expire_during_confirmation)):
            result = self.call("mss_ui_key", w=0, c="Tab", if_user_seq=8, queue_timeout_ms=50, **GEOMETRY)

        self.assert_code(result, "DEADLINE_EXPIRED")
        fields = result["structuredContent"]
        receipt = self.owner.operation(APP_ID, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual((fields["operation_state"], fields["effect"]), ("FAILED", "NOT_APPLIED"))
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__activity", "ui__status"])
        self.assertEqual(self.app.state, "READY")

    def test_revoked_control_during_window_confirmation_prevents_wire_input(self):
        self.app.plan.access = "semantic"
        self.attach("control")
        native = self.peer.call

        def downgrade_during_confirmation(name, args, **options):
            reply = native(name, args, **options)
            if name == "ui__status" and len(self.peer.calls) == 3:
                self.owner.share(APP_ID, "read")
            return reply

        with patch.object(self.peer, "call", side_effect=downgrade_during_confirmation):
            result = self.call("mss_ui_key", w=0, c="Tab", if_user_seq=8, **GEOMETRY)
        self.assert_code(result, "CONTROL_REQUIRED")
        receipt = self.owner.operation(APP_ID, result["structuredContent"]["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("FAILED", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__activity", "ui__status"])
        self.assertEqual(self.app.state, "READY")

    def test_text_keeps_existing_ownership_profile_and_single_window_guards(self):
        self.assert_code(self.call("mss_ui_key", w=0, t="text"), "READ_ONLY_PROFILE")
        self.app.plan.access = "semantic"
        self.attach("read")
        self.assert_code(self.call("mss_ui_key", w=0, t="text"), "CONTROL_REQUIRED")
        self.attach("control")
        self.assert_code(self.call("mss_ui_key", w=1, t="text"), "UNKNOWN_WINDOW")
        self.peer.status["w"].append({"i": 1, "sz": [200, 200], "dpi": 1})
        self.assert_code(self.call("mss_ui_key", w=0, t="text"), "UNSUPPORTED")
        self.assertEqual(self.peer.calls, [("ui__status", {})] * 2)

    def test_invalid_text_combinations_and_clipboard_chord_never_dispatch(self):
        self.app.plan.access = "semantic"
        invalid = [{}, {"c": "KeyA", "t": "text"}, {"t": ""}, {"t": "a\x00b"},
                   {"t": "a\nb"}, {"t": "a\x85b"}, {"t": "a\u2028b"}, {"t": "\ud800"}]
        invalid.extend({"t": "text", key: False} for key in ("ctrl", "shift", "alt"))
        invalid.append({"t": "text", "k": "press"})
        for args in invalid:
            with self.subTest(args=args):
                self.assert_code(self.call("mss_ui_key", w=0, **args), "INVALID_ARGUMENT")
        self.assert_code(self.call("mss_ui_key", w=0, c="KeyV", ctrl=True), "SHARED_CLIPBOARD")
        self.assertEqual(self.peer.calls, [])

    def test_pointer_guards_compare_current_geometry_and_stay_inside_router(self):
        self.app.plan.access = "semantic"
        args = {"w": 0, "k": "click", "x": 11, "y": 12}
        invalid_guards = [{"if_dpi": 1}, GEOMETRY | {"if_layout_width": 0},
                          GEOMETRY | {"if_dpi": float("inf")}]
        for guards in invalid_guards:
            self.assert_code(self.call("mss_ui_mouse", **args, **guards), "INVALID_ARGUMENT")
        self.assertEqual(self.peer.calls, [])
        for key in GEOMETRY:
            stale = GEOMETRY | {key: GEOMETRY[key] + 1}
            result = self.call("mss_ui_mouse", **args, **stale)
            self.assert_code(result, "STALE_GEOMETRY")
            self.assertEqual(result["structuredContent"]["operation_state"], "FAILED")
        self.assert_code(self.call("mss_ui_key", w=0, c="Escape", **(GEOMETRY | {"if_dpi": 1})),
                         "STALE_GEOMETRY")
        self.assertEqual(self.peer.calls, [("ui__status", {})] * 4)
        self.assertFalse(self.call("mss_ui_mouse", **args, **GEOMETRY).get("isError", False))
        self.assertEqual(self.peer.calls[-1], ("ui__mouse", args))

    def test_native_status_refuses_untyped_identity_and_window_table(self):
        self.app.os_identity = {"windows_session": 1}
        request = {"jsonrpc": "2.0", "id": 37, "method": "tools/call", "params": {
            "name": "mss_status", "arguments": {"app_id": APP_ID},
        }}
        valid = {"pid": PID, "app": "app.exe", "w": []}
        invalid = [
            (None, "IDENTITY_UNVERIFIED"), ([], "IDENTITY_UNVERIFIED"), (1, "IDENTITY_UNVERIFIED"),
            ({"w": []}, "IDENTITY_UNVERIFIED"),
            (valid | {"pid": float(PID)}, "IDENTITY_UNVERIFIED"),
            (valid | {"pid": PID + 1}, "IDENTITY_UNVERIFIED"),
            (valid | {"pid": True}, "IDENTITY_UNVERIFIED"),
            ({"pid": PID, "w": []}, "IDENTITY_UNVERIFIED"),
            (valid | {"app": 123}, "IDENTITY_UNVERIFIED"),
            (valid | {"app": "other.exe"}, "IDENTITY_UNVERIFIED"),
            (valid | {"app": str(self.app.plan.app_image)}, "IDENTITY_UNVERIFIED"),
            (valid | {"w": True}, "UNKNOWN_WINDOW"),
            (valid | {"w": [{"i": 0.0}]}, "UNKNOWN_WINDOW"),
            (valid | {"w": [{"i": 0}, {"i": 0}]}, "UNKNOWN_WINDOW"),
            (valid | {"closed": [{"i": True}]}, "UNKNOWN_WINDOW"),
        ]
        with patch("mss_universal.confirm_app"):
            for status, code in invalid:
                with self.subTest(status=status):
                    self.peer.status = status
                    self.peer.calls.clear()
                    reply = self.router.handle(request)
                    self.assertEqual(reply["id"], 37)
                    self.assert_code(reply["result"], code)
                    self.assertEqual(self.peer.calls, [("ui__status", {})])

            for status in (valid, valid | {"app": "APP.ExE", "w": [{"i": 0}],
                                           "closed": [{"i": 0, "by": "user"}]}):
                with self.subTest(status=status):
                    self.peer.status = status
                    reply = self.router.handle(request)
                    self.assertEqual(reply["id"], 37)
                    result = reply["result"]
                    self.assertFalse(result["isError"], result)
                    data = result["structuredContent"]
                    self.assertEqual((data["pid"], data["w"], data["state"], data["windows_session_id"]),
                                     (PID, status["w"], "READY", 1))
                    self.assertEqual(data.get("closed"), status.get("closed"))

        self.assertEqual(self.app.state, "READY")
        self.assertEqual(self.owner.operations(APP_ID), [])

    def test_raw_input_refuses_untyped_window_status_before_native_dispatch(self):
        self.app.plan.access = "semantic"
        window = self.peer.status["w"][0]
        examples = (
            ("float PID", float(PID), [window], 0, "IDENTITY_UNVERIFIED"),
            ("float slot", PID, [window | {"i": 0.0}], 0, "UNKNOWN_WINDOW"),
            ("Boolean slot", PID, [window | {"i": False}], 0, "UNKNOWN_WINDOW"),
            ("duplicate slot", PID, [window, window], 0, "UNKNOWN_WINDOW"),
            ("untyped neighbor", PID, [window, {"i": 1.0}], 0, "UNKNOWN_WINDOW"),
            ("malformed table", PID, {}, 0, "UNKNOWN_WINDOW"),
            ("unbounded geometry", PID, [window | {"sz": [1e100, 240]}], 0, "STALE_GEOMETRY"),
        )
        for label, pid, windows, slot, expected in examples:
            with self.subTest(label=label):
                calls = []

                def status_only(name, _args, *, dispatch_deadline, reply_deadline):
                    self.assertEqual(dispatch_deadline, reply_deadline)
                    calls.append(name)
                    if name != "ui__status":
                        return result_json({"ok": 1})
                    return result_json({"pid": pid, "app": "app.exe", "w": windows})

                with patch.object(self.peer, "call", side_effect=status_only):
                    result = self.call("mss_ui_mouse", w=slot, k="click", x=11, y=12)
                self.assert_code(result, expected)
                self.assertEqual(calls, ["ui__status"])

    def test_raw_input_refuses_closed_or_malformed_window_history_before_dispatch(self):
        self.app.plan.access = "semantic"
        for closed in ([{"i": 0, "t": "Dismissed", "by": "user"}],
                       {"i": 0}, [{"i": False}], [{"i": 9}, {"i": 9}]):
            with self.subTest(closed=closed):
                self.peer.calls.clear()
                self.peer.status["closed"] = closed
                self.assert_code(self.call("mss_ui_key", w=0, t="fixture"), "UNKNOWN_WINDOW")
                self.assertEqual(self.peer.calls, [("ui__status", {})])

    def test_raw_input_accepts_unrelated_well_typed_closed_history(self):
        self.app.plan.access = "semantic"
        self.peer.status["closed"] = [{"i": 9, "t": "Other window", "by": "user"}]
        outcome = self.call("mss_ui_key", w=0, t="fixture")
        self.assertFalse(outcome["isError"], outcome)
        self.assertEqual(outcome["structuredContent"]["code"], "DISPATCHED")
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__key"])

    def test_raw_input_ack_requires_exact_integer_and_keeps_receipt(self):
        for acknowledgement in ({"ok": 1}, {"ok": True}, {"ok": 1.0}, {"ok": "1"}, {"ok": 0}, {}):
            with self.subTest(ack=acknowledgement):
                self.make_fixture()
                self.app.plan.access = "semantic"
                self.peer.input_ack = acknowledgement
                result = self.call("mss_ui_key", w=0, t="fixture")
                details = result["structuredContent"]
                receipt = self.owner.operation(APP_ID, details["operation_id"], owner=True)
                accepted = type(acknowledgement.get("ok")) is int and acknowledgement["ok"] == 1
                expected = "DISPATCHED" if accepted else "OUTCOME_UNKNOWN"
                self.assertEqual(result["isError"], not accepted)
                self.assertEqual((details["code"], details["operation_state"], details["effect"]),
                                 (expected, expected, "NOT_VERIFIED"))
                self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]),
                                 (expected, expected, "NOT_VERIFIED"))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__key"])
                if not accepted:
                    self.assert_code(self.call("mss_ui_key", w=0, t="fixture"), "OUTCOME_UNKNOWN")
                    self.assertEqual([name for name, _ in self.peer.calls].count("ui__key"), 1)

    def test_drop_pins_opened_artifact_until_transport_finishes(self):
        for lost_reply in (False, True):
            with self.subTest(lost_reply=lost_reply):
                self.make_fixture()
                self.app.plan.access = "semantic"
                self.app.native_tools.add("ui__drop")
                path = self.app.artifacts / "fixture.txt"
                moved = path.with_name("moved.txt")
                expected = b"admitted fixture"
                path.write_bytes(expected)
                native = self.peer.call
                attempts = []

                def call_and_try_writers(name, args, **options):
                    result = native(name, args, **options)
                    if name == "ui__drop":
                        self.assertEqual(Path(args["path"]), path)
                        self.assertEqual(path.read_bytes(), expected)
                        try:
                            with path.open("r+b"):
                                attempts.append("write opened")
                        except PermissionError:
                            attempts.append("write refused")
                        try:
                            os.replace(path, moved)
                        except PermissionError:
                            attempts.append("rename refused")
                        else:
                            attempts.append("rename performed")
                            os.replace(moved, path)
                        if lost_reply:
                            raise TransportFailure("fixture lost the reply after dispatch")
                    return result

                with patch.object(self.peer, "call", side_effect=call_and_try_writers):
                    reply = self.call("mss_ui_drop", w=0, x=10, y=10, file=path.name)
                self.assertEqual(attempts, ["write refused", "rename refused"])
                fields = reply["structuredContent"]
                outcome = "OUTCOME_UNKNOWN" if lost_reply else "DISPATCHED"
                stored = self.owner.operation(APP_ID, fields["operation_id"])
                self.assertEqual((stored["state"], stored["effect"]), (outcome, "NOT_VERIFIED"))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__drop"])

                os.replace(path, moved)
                self.assertEqual(moved.read_bytes(), expected)

    def test_drop_refuses_a_link_at_handle_open_without_dispatch(self):
        self.app.plan.access = "semantic"
        self.app.native_tools.add("ui__drop")
        path = self.app.artifacts / "fixture.txt"
        alias = path.with_name("fixture-link.txt")
        path.write_bytes(b"admitted fixture")

        def link_before_open(file, **options):
            self.assertEqual(file, path)
            os.link(path, alias)
            return hold_regular_read(file, **options)

        with patch("mss_universal.hold_regular_read", side_effect=link_before_open) as opened:
            result = self.call("mss_ui_drop", w=0, x=10, y=10, file=path.name)
        opened.assert_called_once_with(path, expected_path=path)
        self.assert_code(result, "INVALID_ARGUMENT")
        fields = result["structuredContent"]
        stored = self.owner.operation(APP_ID, fields["operation_id"])
        self.assertEqual((stored["state"], stored["effect"]), ("FAILED", "NOT_VERIFIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
        self.assertEqual(self.owner.app(APP_ID)["state"], "READY")
        self.assertTrue(alias.samefile(path))
        self.assertEqual(alias.read_bytes(), b"admitted fixture")

    def test_drop_late_geometry_refusal_requires_exact_pinned_reply(self):
        revision = "2271c0eb350cedd497c84373f17ad2b0b662cb72"
        reason = "drop coordinates are outside the window"
        for pin, native, known in (
            (revision, {"err": reason}, True),
            ("a" * 40, {"err": reason}, False),
            (revision, {"err": reason + " after processing"}, False),
            (revision, {"err": reason, "applied": True}, False),
            (revision, {"err": {"message": reason}, "applied": False}, False),
        ):
            with self.subTest(pin=pin, native=native):
                self.make_fixture()
                self.app.plan.access = "semantic"
                self.app.plan.makepad_revision = pin
                self.app.native_tools.add("ui__drop")
                (self.app.artifacts / "fixture.txt").write_text("fixture", encoding="utf-8")
                self.peer.input_error = native

                result = self.call("mss_ui_drop", w=0, x=10, y=10, file="fixture.txt")
                code = "NOT_DISPATCHED" if known else "OUTCOME_UNKNOWN"
                state = "FAILED" if known else "OUTCOME_UNKNOWN"
                lifecycle = "READY" if known else "OUTCOME_UNKNOWN"
                self.assert_code(result, code)
                details = result["structuredContent"]
                receipt = self.owner.operation(APP_ID, details["operation_id"], owner=True)
                self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]),
                                 (code, state, "NOT_VERIFIED"))
                self.assertEqual((self.app.state, self.owner.app(APP_ID)["state"]), (lifecycle, lifecycle))
                self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__drop"])

                self.peer.input_error = None
                subsequent = self.call("mss_ui_key", w=0, c="Tab")
                self.assertEqual(subsequent["isError"], not known)
                self.assertEqual([name for name, _ in self.peer.calls].count("ui__drop"), 1)
                if known:
                    self.assertEqual(details["native_refusal"], native)
                    self.assertEqual(subsequent["structuredContent"]["code"], "DISPATCHED")
                else:
                    self.assert_code(subsequent, "OUTCOME_UNKNOWN")
                    self.assertEqual([name for name, _ in self.peer.calls], ["ui__status", "ui__drop"])

    def test_key_refusal_and_unknown_text_result_do_not_retry(self):
        self.app.plan.access = "semantic"
        self.peer.input_error = {"err": "user_intervened", "applied": False}
        self.assert_code(self.call("mss_ui_key", w=0, t="text", if_user_seq=8), "NOT_DISPATCHED")
        self.peer.input_error = {"err": "bad key code KeyUnknown"}
        self.assert_code(self.call("mss_ui_key", w=0, c="KeyUnknown"), "NOT_DISPATCHED")
        self.assert_code(self.call("mss_ui_key", w=0, t="text"), "OUTCOME_UNKNOWN")
        self.assert_code(self.call("mss_ui_key", w=0, t="text"), "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls],
                         ["ui__status", "ui__activity", "ui__status", "ui__key"]
                         + ["ui__status", "ui__key"] * 2)


if __name__ == "__main__":
    unittest.main()
