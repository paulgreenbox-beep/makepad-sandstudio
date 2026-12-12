"""Exercise queued mutation routes with the production Peer and a controlled pipe."""

from contextlib import ExitStack, contextmanager
import json
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_mss_build_evidence as build
import test_mss_human_view as human
import test_mss_resize as resize
from mss_universal import Peer


class MutationWireTests(unittest.TestCase):
    def fixture(self, test_case):
        client = test_case()
        self.addCleanup(client.doCleanups)
        client.setUp()
        return client

    @contextmanager
    def wire(self, native, mutation, *, on_write=None):
        original_call = native.call
        peer = Peer.__new__(Peer)
        peer.shutdown_event = None
        peer.process = SimpleNamespace(stdin=Mock(), poll=lambda: None)
        peer.process.stdin.fileno.return_value = 127
        peer.sequence = 0
        peer.lock = RLock()
        peer.pending = bytearray()
        peer.stdout_nonblocking = True
        peer.closing = Event()
        peer.failed = False
        clock = [100.0]
        attempts = []
        written = bytearray()

        def native_call(name, args, **options):
            if name == mutation:
                return peer.call(name, args, **options)
            return original_call(name, args)

        def receive(_deadline):
            message = json.loads(written)
            request = message["params"]
            self.assertEqual(message["id"], peer.sequence)
            return original_call(request["name"], request["arguments"])

        def write(fd, data):
            self.assertEqual(fd, 127)
            attempts.append(bytes(data))
            if on_write is not None:
                return on_write(data)
            if clock[0] < 100.2:
                return 0
            written.extend(data)
            return len(data)

        def sleep(duration):
            clock[0] += duration

        peer._receive = receive
        with ExitStack() as contexts:
            contexts.enter_context(patch.object(native, "call", side_effect=native_call))
            contexts.enter_context(patch("mss_shared.monotonic", side_effect=lambda: clock[0]))
            contexts.enter_context(patch("mss_universal.monotonic", side_effect=lambda: clock[0]))
            contexts.enter_context(patch("mss_universal.sleep", side_effect=sleep))
            contexts.enter_context(patch("mss_universal.os.write", side_effect=write))
            yield SimpleNamespace(peer=peer, clock=clock, attempts=attempts, written=written)

    def assert_failed(self, result, store, app_id, code, *, effect="NOT_APPLIED"):
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                         ("FAILED", code, effect))
        receipt = store.operation(app_id, fields["operation_id"], owner=True)
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", code, effect))

    def assert_wire_expiry(self, result, store, app, channel):
        self.assert_failed(result, store, app.app_id, "DEADLINE_EXPIRED")
        self.assertGreater(len(channel.attempts), 0)
        self.assertEqual(channel.written, b"")
        self.assertEqual(channel.peer.sequence, 0)
        self.assertFalse(channel.peer.failed)
        self.assertEqual(app.state, "READY")
        self.assertEqual(store.app(app.app_id)["state"], "READY")

    def test_ordinary_input_expires_before_the_first_byte(self):
        for tool, native, args in (
            ("mss_ui_act", "ui__ui_act", {"w": "2:0", "node": "1e", "action": "press"}),
            ("mss_ui_type", "ui__ui_act", {"w": "2:0", "node": "1e", "t": "fixture"}),
            ("mss_ui_key", "ui__key", {"w": 0, "c": "Tab"}),
            ("mss_ui_mouse", "ui__mouse", {"w": 0, "k": "move", "x": 10, "y": 10}),
            ("mss_ui_drop", "ui__drop", {"w": 0, "file": "fixture.txt", "x": 10, "y": 10}),
        ):
            with self.subTest(tool=tool):
                fixture = self.fixture(human.HumanViewTests)
                fixture.app.plan.access = "semantic"
                fixture.app.native_tools.add(native)
                fixture.peer.node["actions"] += ",replace_text"
                (fixture.app.artifacts / "fixture.txt").write_text("fixture", encoding="utf-8")
                with self.wire(fixture.peer, native) as channel:
                    result = fixture.call(tool, queue_timeout_ms=100, **args)
                self.assert_wire_expiry(result, fixture.owner, fixture.app, channel)
                self.assertNotIn(native, [name for name, _ in fixture.peer.calls])

    def test_participant_control_is_rechecked_after_zero_write(self):
        fixture = self.fixture(human.HumanViewTests)
        fixture.app.plan.access = "semantic"
        fixture.attach("control")

        def revoke(_data):
            fixture.owner.share(human.APP_ID, "read")
            return 0

        with self.wire(fixture.peer, "ui__key", on_write=revoke) as channel:
            result = fixture.call("mss_ui_key", w=0, c="Tab", queue_timeout_ms=100)
        self.assert_failed(result, fixture.owner, human.APP_ID, "CONTROL_REQUIRED", effect="NOT_VERIFIED")
        self.assertEqual(len(channel.attempts), 1)
        self.assertEqual(channel.peer.sequence, 0)
        self.assertFalse(channel.peer.failed)
        self.assertEqual(fixture.app.state, "READY")

    def test_snapshot_expiry_leaves_name_available_for_the_next_request(self):
        fixture = self.fixture(human.HumanViewTests)
        fixture.app.native_tools.add("ui__ui_snap")
        reader = fixture.app.read_peer = human.NativePeer()
        with self.wire(reader, "ui__ui_snap") as channel:
            refused = fixture.call("mss_ui_snap", name="wire", queue_timeout_ms=100)
            self.assert_wire_expiry(refused, fixture.owner, fixture.app, channel)
            self.assertNotIn("wire", fixture.app.snapshot_names)
            self.assertEqual(reader.calls, [])
            channel.clock[0] = 100.3
            allowed = fixture.call("mss_ui_snap", name="wire", queue_timeout_ms=100)
        self.assertFalse(allowed["isError"], allowed)
        self.assertEqual(allowed["structuredContent"]["code"], "DISPATCHED")
        self.assertEqual(fixture.app.snapshot_names, {"wire"})
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(fixture.peer.calls, [])

    def test_resize_expiry_releases_unused_capture_slot(self):
        fixture = self.fixture(resize.ResizeTests)
        with self.wire(fixture.peer, "ui__resize") as channel:
            result = fixture.resize(queue_timeout_ms=100)
        self.assert_wire_expiry(result, fixture.store, fixture.app, channel)
        self.assertEqual(fixture.app.retained_captures, 0)
        self.assertEqual(list(fixture.app.artifacts.iterdir()), [])
        self.assertEqual([name for name, _ in fixture.peer.calls], ["ui__status"])

    def test_candidate_action_expiry_creates_no_candidate_proof(self):
        fixture = self.fixture(build.BuildEvidenceTests)
        fixture.find()
        self.assertIsNotNone(fixture.app.build_precondition)
        with self.wire(fixture.peer, "ui__ui_act") as channel:
            result = fixture.tool("mss_ui_act", w=build.WINDOW, node=build.NODE, action="press",
                                  queue_timeout_ms=100)
        self.assert_wire_expiry(result, fixture.router.shared, fixture.app, channel)
        self.assertFalse(fixture.peer.complete)
        self.assertFalse(fixture.app.build_action_dispatched)
        self.assertIsNone(fixture.app.build_postcondition)

    def test_partial_raw_input_preserves_unknown_without_replay(self):
        fixture = self.fixture(human.HumanViewTests)
        fixture.app.plan.access = "semantic"
        counts = []

        def partial_then_fail(data):
            counts.append(len(data))
            if len(counts) == 1:
                return 1
            raise OSError("fixture channel disconnected")

        with self.wire(fixture.peer, "ui__mouse", on_write=partial_then_fail) as channel:
            result = fixture.call("mss_ui_mouse", w=0, k="move", x=10, y=10)
            fields = result["structuredContent"]
            followup = fixture.call("mss_ui_mouse", w=0, k="move", x=10, y=10)
        self.assertTrue(result["isError"])
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(followup["structuredContent"]["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(channel.attempts[1:], [channel.attempts[0][1:]])
        self.assertTrue(channel.peer.failed)
        self.assertEqual(fixture.owner.app(human.APP_ID)["state"], "OUTCOME_UNKNOWN")
