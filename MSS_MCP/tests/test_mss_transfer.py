"""Exercise the production MSS transfer router without launching GUI processes."""

from contextlib import redirect_stderr
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_shared import Store
from mss_universal import App, Peer, PeerTimeout, Router, TransportFailure


FORMAT = "writer-rich-text"
SOURCE_TOOL = "writer__export_fragment"
TARGET_TOOL = "writer__paste_fragment"
TEXT = "Приватный фрагмент"
STYLE = {
    "font_family": "Arial", "size_half_points": 32,
    "bold": True, "italic": False, "underline": True, "strikethrough": False,
    "foreground": None, "background": None,
}


def native(value, *, error=False):
    message = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"content": [{"type": "text", "text": message}], "isError": error}


def fragment():
    return {"format": FORMAT, "version": 1, "runs": [{"text": TEXT, "style": STYLE.copy()}]}


def pasted(**overrides):
    return {
        "status": "applied", "model_match": True, "inserted_chars": len(TEXT),
        "bold_chars": len(TEXT), "italic_chars": 0, "underline_chars": len(TEXT),
        "strikethrough_chars": 0,
    } | overrides


class FakePeer:
    def __init__(self, tool, response):
        self.tool = tool
        self.response = response
        self.process = SimpleNamespace(poll=lambda: None)
        self.calls = []

    def call(self, tool, arguments, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        self.calls.append((tool, deepcopy(arguments)))
        if tool != self.tool:
            raise AssertionError(f"Unexpected native tool: {tool}")
        if isinstance(self.response, Exception):
            raise self.response
        return deepcopy(self.response)


class TransferTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.router = Router.__new__(Router)
        self.router.root = Path(fixture.name)
        self.router.initialized = True
        self.source = self.app("app_source", 1001, SOURCE_TOOL, native(fragment()))
        self.target = self.app("app_target", 1002, TARGET_TOOL, native(pasted()))
        self.router.apps = {app.app_id: app for app in (self.source, self.target)}
        self.owner = self.router.shared = Store(
            self.router.root / "coordination.sqlite3", "fixture-owner",
            {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True,
        )
        for app in (self.source, self.target):
            self.owner.publish(app.app_id, {"state": "READY", "profile": app.profile})
        self.arguments = {"source_app_id": self.source.app_id, "target_app_id": self.target.app_id,
                          "format": FORMAT}

    def app(self, app_id, pid, tool, response):
        directory = self.router.root / app_id
        session_root = directory / "sessions"
        receipt_dir = session_root / "owned"
        receipt_dir.mkdir(parents=True)
        app = App("rudraoffice", app_id, directory)
        app.state = "READY"
        app.peer = FakePeer(tool, response)
        app.native_tools = {tool}
        app.plan = SimpleNamespace(
            access="semantic", makepad_revision="a" * 40, session_root=session_root,
            app_image=directory / "rudra-office-app.exe", build_id="test-build",
            app_sha256="b" * 64, remote_sha256="c" * 64, profile_sha256="d" * 64,
        )
        app.identity = {
            "app_pid": pid, "app_birth_utc": "2026-11-06T10:00:00Z",
            "app_image": str(app.plan.app_image), "session_id": app_id,
        }
        receipt = {
            "status": "READY", "profile_sha256": app.plan.profile_sha256,
            "app_sha256": app.plan.app_sha256, "remote_sha256": app.plan.remote_sha256,
            "makepad_revision_declared": app.plan.makepad_revision,
        } | app.identity
        (receipt_dir / "session.json").write_text(json.dumps(receipt), encoding="utf-8")
        return app

    def transfer(self, **overrides):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mss_transfer_fragment", "arguments": self.arguments | overrides,
        }}
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            response = self.router.handle(request)
        self.assertNotIn(TEXT, json.dumps(response, ensure_ascii=False))
        self.assertNotIn(TEXT, stderr.getvalue())
        return response["result"]

    def assert_denied(self, code, **arguments):
        result = self.transfer(**arguments)
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], code, result)
        return result["structuredContent"]

    def assert_no_native_call(self):
        self.assertEqual(self.source.peer.calls, [])
        self.assertEqual(self.target.peer.calls, [])

    def update_target_receipt(self, **fields):
        path = self.target.plan.session_root / "owned" / "session.json"
        receipt = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(receipt | fields), encoding="utf-8")

    def assert_unknown_and_no_retry(self):
        result = self.assert_denied("OUTCOME_UNKNOWN")
        self.assertEqual(result["operation_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.target.state, "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.source.peer.calls), 1)
        self.assertEqual(len(self.target.peer.calls), 1)
        self.assert_denied("OUTCOME_UNKNOWN")
        journal = self.owner.operations(self.target.app_id)
        self.assertEqual([(op["operation_id"], op["state"]) for op in journal],
                         [(result["operation_id"], "OUTCOME_UNKNOWN")])
        self.assertEqual(len(self.source.peer.calls), 1)
        self.assertEqual(len(self.target.peer.calls), 1)
        receipt = (self.target.directory / "channel-state.json").read_text(encoding="utf-8")
        self.assertNotIn(TEXT, receipt)
        self.assertEqual(json.loads(receipt)["state"], "OUTCOME_UNKNOWN")

    def test_writer_requires_coordination_before_export_or_paste(self):
        self.router.shared = None
        result = self.transfer()
        self.assertEqual(
            (result["isError"], result["structuredContent"].get("code"),
             len(self.source.peer.calls), len(self.target.peer.calls)),
            (True, "COORDINATION_UNAVAILABLE", 0, 0),
        )
        self.assertEqual((self.source.state, self.target.state), ("READY", "READY"))


    def test_valid_transfer_sends_one_typed_fragment_and_returns_only_metadata(self):
        result = self.transfer()
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.source.peer.calls, [(SOURCE_TOOL, {"source": "clipboard"})])
        [(tool, arguments)] = self.target.peer.calls
        self.assertEqual(tool, TARGET_TOOL)
        self.assertEqual(arguments["fragment"], fragment())
        self.assertEqual(result["structuredContent"]["code"], "DISPATCHED")
        self.assertEqual(result["structuredContent"]["effect"], "NOT_VERIFIED")
        self.assertEqual(result["structuredContent"]["inserted_chars"], len(TEXT))
        self.assertTrue(result["structuredContent"]["model_match"])
        self.assertEqual(result["structuredContent"]["runs"], 1)
        self.assertNotIn("fragment", result["structuredContent"])
        self.assertEqual(self.target.state, "READY")
        operation_id = result["structuredContent"]["operation_id"]
        [operation] = self.owner.operations(self.target.app_id)
        self.assertEqual((operation["operation_id"], operation["state"], operation["effect"]),
                         (operation_id, "DISPATCHED", "NOT_VERIFIED"))
        self.assertEqual(self.owner.operations(self.source.app_id), [])

    def test_writer_export_refuses_shutdown_during_readiness(self):
        owner = self.owner
        ensure_ready = self.target.ensure_ready

        def stop_after_target_check():
            ensure_ready()
            self.router.begin_shutdown()

        with patch.object(self.target, "ensure_ready", side_effect=stop_after_target_check):
            self.assert_denied("CONNECTION_CLOSING")
        self.assert_no_native_call()
        for app in (self.source, self.target):
            self.assertEqual(app.state, "READY")
            self.assertEqual(owner.app(app.app_id)["state"], "READY")
            self.assertEqual(owner.operations(app.app_id), [])

    def test_writer_export_spends_the_original_queue_budget(self):
        owner = self.owner
        export = self.source.peer.call
        clock = 100.0

        def slow_export(*args, **kwargs):
            nonlocal clock
            result = export(*args, **kwargs)
            clock += 0.25
            return result

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.source.peer, "call", side_effect=slow_export)):
            detail = self.assert_denied("DEADLINE_EXPIRED", queue_timeout_ms=100)
        self.assertEqual(detail["effect"], "NOT_DISPATCHED")
        self.assertNotIn("operation_id", detail)
        self.assertEqual(self.source.peer.calls, [(SOURCE_TOOL, {"source": "clipboard"})])
        self.assertEqual(self.target.peer.calls, [])
        self.assertEqual(self.target.state, "READY")
        for app in (self.source, self.target):
            self.assertEqual(owner.operations(app.app_id), [])

    def install_peer_pipe(self, app):
        peer = Peer.__new__(Peer)
        peer.shutdown_event = None
        peer.process = SimpleNamespace(poll=lambda: None, stdin=Mock())
        peer.process.stdin.fileno.return_value = 127
        peer.sequence = 0
        peer.pending = bytearray()
        peer.stdout_nonblocking = True
        peer.failed = False
        peer.closing = Event()
        peer.lock = RLock()
        peer._receive = Mock(return_value=app.peer.response)
        app.peer = peer
        return peer

    def test_writer_export_respects_queue_deadline_waiting_for_source_channel(self):
        peer = self.install_peer_pipe(self.source)
        peer.lock = Mock()
        clock = 100.0

        def wait_for_source_channel(*, timeout):
            nonlocal clock
            clock += timeout
            return False

        peer.lock.acquire.side_effect = wait_for_source_channel
        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch("mss_universal.os.write", side_effect=lambda _fd, data: len(data)) as write):
            result = self.transfer(queue_timeout_ms=100)

        self.assertAlmostEqual(peer.lock.acquire.call_args.kwargs["timeout"], 0.1)
        self.assertTrue(result["isError"], result)
        details = result["structuredContent"]
        self.assertEqual((details["code"], details["effect"]), ("DEADLINE_EXPIRED", "NOT_DISPATCHED"))
        self.assertNotIn("operation_id", details)
        write.assert_not_called()
        peer._receive.assert_not_called()
        self.assertEqual(peer.sequence, 0)
        self.assertFalse(peer.failed)
        self.assertEqual(self.source.state, "READY")
        self.assertEqual(self.target.state, "READY")
        self.assertEqual(self.target.peer.calls, [])
        for app in (self.source, self.target):
            self.assertEqual(self.owner.operations(app.app_id), [])

    def test_writer_export_respects_queue_deadline_waiting_for_sent_read(self):
        peer = self.install_peer_pipe(self.source)

        def lose_response(deadline, *, observation=False):
            raise PeerTimeout("fixture lost source reply", deadline)

        peer._receive.side_effect = lose_response
        with (patch("mss_shared.monotonic", return_value=100.0),
              patch("mss_universal.monotonic", return_value=100.0),
              patch("mss_universal.os.write", side_effect=lambda _fd, data: len(data)) as write):
            details = self.assert_denied("TRANSPORT_LOST", queue_timeout_ms=100)

        self.assertAlmostEqual(peer._receive.call_args.args[0], 100.1)
        self.assertEqual(peer._receive.call_args.kwargs, {"observation": True})
        write.assert_called_once()
        sent = json.loads(bytes(write.call_args.args[1]))
        self.assertEqual(sent["params"], {"name": SOURCE_TOOL, "arguments": {"source": "clipboard"}})
        self.assertNotIn("operation_id", details)
        self.assertEqual(peer.sequence, 1)
        self.assertTrue(peer.failed)
        self.assertEqual(self.source.state, "TRANSPORT_LOST")
        self.assertEqual(self.target.state, "READY")
        self.assertEqual(self.target.peer.calls, [])
        for app in (self.source, self.target):
            self.assertEqual(self.owner.operations(app.app_id), [])

    def test_writer_paste_refuses_deadline_expired_waiting_for_peer_lock(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)
        peer.lock = Mock()
        clock = 100.0

        def wait_for_read_to_release_channel(*, timeout):
            nonlocal clock
            clock += 0.25
            return acquired

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch("mss_universal.os.write", side_effect=lambda _fd, data: len(data)) as write):
            peer.lock.acquire.side_effect = wait_for_read_to_release_channel
            for acquired in (False, True):
                with self.subTest(acquired=acquired):
                    peer.lock.reset_mock()
                    detail = self.assert_denied("DEADLINE_EXPIRED", queue_timeout_ms=100)
                    self.assertEqual((detail["operation_state"], detail["effect"]), ("FAILED", "NOT_APPLIED"))
                    receipt = owner.operation(self.target.app_id, detail["operation_id"])
                    self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                     ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                    self.assertAlmostEqual(peer.lock.acquire.call_args.kwargs["timeout"], 0.1)
                    self.assertEqual(peer.lock.release.call_count, int(acquired))
                    write.assert_not_called()
                    peer._receive.assert_not_called()
                    self.assertEqual(peer.sequence, 0)
                    self.assertFalse(peer.failed)
                    self.assertEqual(self.target.state, "READY")
                    self.assertEqual(owner.app(self.target.app_id)["state"], "READY")

            # A separate explicit request can use the same still-healthy stream.
            peer.lock.acquire.side_effect = None
            peer.lock.acquire.return_value = True
            later = self.transfer(queue_timeout_ms=100)
            self.assertFalse(later["isError"], later)
            self.assertEqual(later["structuredContent"]["code"], "DISPATCHED")
            self.assertEqual(write.call_count, 1)
            self.assertEqual(peer.sequence, 1)
            self.assertEqual(len(owner.operations(self.target.app_id)), 3)
            self.assertEqual(owner.operations(self.source.app_id), [])

    def test_writer_first_byte_refuses_queue_expiry_after_zero_writes(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)
        clock = 100.0
        attempts = []
        written = bytearray()

        def advance(seconds):
            nonlocal clock
            clock += seconds

        def pipe_write(fd, data):
            self.assertEqual(fd, 127)
            attempts.append(clock)
            if clock < 100.2:
                if len(attempts) % 2:
                    raise BlockingIOError()
                return 0
            written.extend(data)
            return len(data)

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch("mss_universal.sleep", side_effect=advance),
              patch("mss_universal.os.write", side_effect=pipe_write)):
            detail = self.assert_denied("DEADLINE_EXPIRED", queue_timeout_ms=100)
            self.assertEqual((detail["operation_state"], detail["effect"]), ("FAILED", "NOT_APPLIED"))
            receipt = owner.operation(self.target.app_id, detail["operation_id"])
            self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                             ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
            self.assertGreater(len(attempts), 1)
            self.assertTrue(all(instant < 100.1 for instant in attempts))
            self.assertEqual(written, b"")
            peer._receive.assert_not_called()
            self.assertEqual(peer.sequence, 0)
            self.assertFalse(peer.failed)
            self.assertEqual(self.target.state, "READY")
            self.assertEqual(owner.app(self.target.app_id)["state"], "READY")

            advance(0.15)
            later = self.transfer(queue_timeout_ms=100)
            self.assertFalse(later["isError"], later)
            self.assertEqual(later["structuredContent"]["code"], "DISPATCHED")
            message = json.loads(written)
            self.assertEqual(written.count(b"\n"), 1)
            self.assertEqual((message["id"], message["params"]["name"]), (1, TARGET_TOOL))
            self.assertEqual(message["params"]["arguments"]["fragment"], fragment())
            self.assertEqual(peer.sequence, 1)
            self.assertEqual(len(owner.operations(self.target.app_id)), 2)

    def test_writer_first_byte_partial_write_preserves_unknown_without_replay(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)
        clock = 100.0
        writes = []

        def pipe_write(_fd, data):
            nonlocal clock
            writes.append(bytes(data))
            if len(writes) == 1:
                clock += 0.25
                return 1
            raise OSError("synthetic partial-frame loss")

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch("mss_universal.os.write", side_effect=pipe_write)):
            detail = self.assert_denied("OUTCOME_UNKNOWN", queue_timeout_ms=100)
            self.assert_denied("OUTCOME_UNKNOWN", queue_timeout_ms=100)

        receipt = owner.operation(self.target.app_id, detail["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[1], writes[0][1:])
        self.assertTrue(peer.failed)
        peer._receive.assert_not_called()
        self.assertEqual(self.target.state, "OUTCOME_UNKNOWN")
        self.assertEqual(owner.app(self.target.app_id)["state"], "OUTCOME_UNKNOWN")

    def test_writer_first_byte_uncertain_write_never_replays(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)

        with patch("mss_universal.os.write", side_effect=OSError("synthetic ambiguous first write")) as write:
            detail = self.assert_denied("OUTCOME_UNKNOWN")
            self.assert_denied("OUTCOME_UNKNOWN")

        self.assertEqual(write.call_count, 1)
        peer._receive.assert_not_called()
        self.assertTrue(peer.failed)
        receipt = owner.operation(self.target.app_id, detail["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))

    def test_writer_first_byte_rechecks_shutdown_after_zero_write(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)
        self.router.shutdown_event = peer.shutdown_event = Event()

        def block_then_shutdown(_fd, _data):
            self.router.begin_shutdown()
            return 0

        with patch("mss_universal.os.write", side_effect=block_then_shutdown) as write:
            detail = self.assert_denied("CONNECTION_CLOSING")

        self.assertEqual(write.call_count, 1)
        peer._receive.assert_not_called()
        self.assertFalse(peer.failed)
        self.assertEqual(peer.sequence, 0)
        receipt = owner.operation(self.target.app_id, detail["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "CONNECTION_CLOSING", "NOT_APPLIED"))

    def test_writer_first_byte_refuses_already_closed_pipe(self):
        owner = self.owner
        peer = self.install_peer_pipe(self.target)
        peer.closing.set()

        with patch("mss_universal.os.write") as write:
            detail = self.assert_denied("REMOTE_UNAVAILABLE")

        write.assert_not_called()
        peer._receive.assert_not_called()
        receipt = owner.operation(self.target.app_id, detail["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "REMOTE_UNAVAILABLE", "NOT_APPLIED"))
        self.assertEqual(peer.sequence, 0)
        self.assertEqual(self.target.state, "READY")
        self.assertEqual(owner.app(self.target.app_id)["state"], "READY")

    def test_writer_paste_refuses_deadline_expired_during_target_readiness(self):
        owner = self.owner
        ensure_ready = self.target.ensure_ready
        readiness_checks = 0
        clock = 100.0

        def slow_target():
            nonlocal readiness_checks, clock
            ensure_ready()
            readiness_checks += 1
            if readiness_checks == 2:
                clock += 1.0

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch("mss_universal.monotonic", side_effect=lambda: clock),
              patch.object(self.target, "ensure_ready", side_effect=slow_target)):
            details = self.assert_denied("DEADLINE_EXPIRED", queue_timeout_ms=100)

        op = owner.operation(self.target.app_id, details["operation_id"])
        self.assertEqual((op["state"], op["code"], op["effect"]), ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual((details["operation_state"], details["effect"]), ("FAILED", "NOT_APPLIED"))
        self.assertEqual(readiness_checks, 2)
        self.assertEqual(self.source.peer.calls, [(SOURCE_TOOL, {"source": "clipboard"})])
        self.assertEqual(self.target.peer.calls, [])
        self.assertEqual(self.target.state, "READY")
        self.assertEqual(owner.app(self.target.app_id)["state"], "READY")
        self.assertEqual(owner.operations(self.source.app_id), [])

    def test_writer_paste_timeout_after_invocation_keeps_unknown_receipt(self):
        owner = self.owner
        self.target.peer.response = TransportFailure("synthetic paste timeout")
        details = self.assert_denied("OUTCOME_UNKNOWN")

        op = owner.operation(self.target.app_id, details["operation_id"])
        self.assertEqual((op["state"], op["code"], op["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(owner.app(self.target.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assert_denied("OUTCOME_UNKNOWN")
        self.assertEqual(len(self.source.peer.calls), 1)
        self.assertEqual(len(self.target.peer.calls), 1)

    def test_writer_reply_and_sqlite_journal_agree_that_effect_is_unverified(self):
        owner = self.owner

        result = self.transfer()
        self.assertFalse(result["isError"], result)
        details = result["structuredContent"]
        self.assertEqual((details["code"], details["effect"]), ("DISPATCHED", "NOT_VERIFIED"))
        self.assertEqual(details["operation_state"], "DISPATCHED")
        self.assertTrue(details["model_match"])
        self.assertEqual(details["inserted_chars"], len(TEXT))
        self.assertEqual(details["bold_chars"], len(TEXT))
        operation = owner.operation(self.target.app_id, details["operation_id"])
        self.assertEqual((operation["code"], operation["state"], operation["effect"]),
                         ("DISPATCHED", "DISPATCHED", "NOT_VERIFIED"))
        self.assertEqual(owner.operations(self.source.app_id), [])
        self.assertEqual(len(self.source.peer.calls), 1)
        self.assertEqual(len(self.target.peer.calls), 1)

    def test_unknown_source_or_target_is_refused_before_export(self):
        for key in ("source_app_id", "target_app_id"):
            with self.subTest(key=key):
                self.assert_denied("UNKNOWN_APP", **{key: "app_foreign"})
                self.assert_no_native_call()

    def test_same_app_is_refused_before_export(self):
        self.assert_denied("INVALID_ARGUMENT", target_app_id=self.source.app_id)
        self.assert_no_native_call()

    def test_two_app_ids_for_one_pid_are_refused_before_export(self):
        self.target.identity["app_pid"] = self.source.identity["app_pid"]
        self.update_target_receipt(app_pid=self.target.identity["app_pid"])
        self.assert_denied("INVALID_ARGUMENT")
        self.assert_no_native_call()

    def test_incompatible_format_is_refused_before_export(self):
        self.assert_denied("UNSUPPORTED_FORMAT", format="text/plain")
        self.assert_no_native_call()

    def test_client_cannot_supply_fragment_payload(self):
        self.assert_denied("INVALID_ARGUMENT", fragment=fragment())
        self.assert_no_native_call()

    def test_incompatible_profile_is_refused_before_export(self):
        self.target.profile = "todo"
        self.assert_denied("UNSUPPORTED")
        self.assert_no_native_call()

    def test_read_only_target_is_refused_before_export(self):
        self.target.plan.access = "read-only"
        self.assert_denied("UNSUPPORTED")
        self.assert_no_native_call()

    def test_missing_native_capability_is_refused_before_export(self):
        self.target.native_tools.clear()
        self.assert_denied("UNSUPPORTED")
        self.assert_no_native_call()

    def test_incompatible_makepad_revision_is_refused_before_export(self):
        self.target.plan.makepad_revision = "e" * 40
        self.update_target_receipt(makepad_revision_declared=self.target.plan.makepad_revision)
        self.assert_denied("UNSUPPORTED")
        self.assert_no_native_call()

    def test_missing_ownership_receipt_is_refused_before_export(self):
        self.target.plan.session_root = self.target.directory / "unowned"
        self.assert_denied("IDENTITY_UNVERIFIED")
        self.assert_no_native_call()

    def test_malformed_exports_do_not_reach_target(self):
        for invalid in (
            fragment() | {"format": "text/plain"},
            fragment() | {"version": True},
            fragment() | {"runs": "not an array"},
            fragment() | {"runs": [{"text": TEXT, "style": False}]},
        ):
            with self.subTest(invalid=invalid):
                self.source.peer.response = native(invalid)
                self.assert_denied("INVALID_FRAGMENT")
                self.assertEqual(self.target.peer.calls, [])
                self.assertEqual(self.target.state, "READY")

    def test_oversize_utf8_export_does_not_reach_target(self):
        data = fragment()
        data["runs"][0]["text"] = "я" * 9000
        self.source.peer.response = native(data)
        self.assert_denied("FRAGMENT_TOO_LARGE")
        self.assertEqual(self.target.peer.calls, [])

    def test_oversize_escaped_transport_does_not_reach_target(self):
        data = fragment()
        data["runs"][0]["text"] = "я" * 3000
        self.source.peer.response = native(data)
        self.assert_denied("FRAGMENT_TOO_LARGE")
        self.assertEqual(self.target.peer.calls, [])

    def test_explicit_source_refusal_does_not_reach_target(self):
        self.source.peer.response = native({"status": "refused", "code": "EMPTY_CLIPBOARD"})
        result = self.assert_denied("TRANSFER_REFUSED")
        self.assertEqual((result["phase"], result["reason"]), ("export", "EMPTY_CLIPBOARD"))
        self.assertEqual(self.target.peer.calls, [])
        self.assertEqual(self.target.state, "READY")

    def test_explicit_destination_refusal_does_not_freeze_app_or_retry(self):
        self.target.peer.response = native({"status": "refused", "code": "DESTINATION_NOT_READY"})
        result = self.assert_denied("TRANSFER_REFUSED")
        self.assertEqual((result["phase"], result["reason"]), ("paste", "DESTINATION_NOT_READY"))
        self.assertEqual(len(self.target.peer.calls), 1)
        self.assertEqual(self.target.state, "READY")

    def test_export_transport_loss_never_writes_target(self):
        self.source.peer.response = TransportFailure(TEXT)
        self.assert_denied("TRANSPORT_LOST")
        self.assertEqual(self.source.state, "TRANSPORT_LOST")
        self.assertEqual(self.target.peer.calls, [])
        self.assertEqual(self.target.state, "READY")

    def test_target_timeout_marks_uncertain_and_never_replays(self):
        self.target.peer.response = TransportFailure(TEXT)
        self.assert_unknown_and_no_retry()

    def test_writer_lost_paste_reply_survives_failed_evidence_and_diagnostics(self):
        self.target.peer.response = TransportFailure(TEXT)
        stderr = Mock()
        stderr.write.side_effect = BrokenPipeError("fixture diagnostic pipe")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mss_transfer_fragment", "arguments": self.arguments,
        }}
        with (patch("mss_universal.write_record", side_effect=OSError("fixture evidence failed")) as evidence,
              patch.object(sys, "stderr", stderr),
              patch.object(sys, "stdout", new_callable=io.StringIO) as stdout):
            first = self.router.handle(request)["result"]
            second = self.router.handle(request | {"id": 2})["result"]
        self.assertEqual(stdout.getvalue(), "")
        stderr.write.assert_called_once()
        evidence.assert_called_once_with(self.target.directory / "channel-state.json", self.target.record())
        self.assertTrue(first["isError"], first)
        self.assertTrue(second["isError"], second)
        fields = first["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(fields["message"], "Writer paste outcome is unconfirmed. The request was not replayed.")
        self.assertEqual(second["structuredContent"]["code"], "OUTCOME_UNKNOWN")
        self.assertNotIn(TEXT, json.dumps((first, second), ensure_ascii=False))
        [operation] = self.owner.operations(self.target.app_id)
        self.assertEqual((operation["operation_id"], operation["state"], operation["effect"]),
                         (fields["operation_id"], "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(len(self.source.peer.calls), 1)
        self.assertEqual(len(self.target.peer.calls), 1)

    def test_malformed_target_response_marks_uncertain_and_never_replays(self):
        self.target.peer.response = native(f"malformed: {TEXT}")
        self.assert_unknown_and_no_retry()

    def test_target_transport_error_is_sanitized_and_never_replayed(self):
        self.target.peer.response = native(f"failed: {TEXT}", error=True)
        self.assert_unknown_and_no_retry()

    def test_target_readback_mismatch_marks_uncertain_and_never_replays(self):
        self.target.peer.response = native(pasted(model_match=False))
        self.assert_unknown_and_no_retry()

    def test_untyped_destination_refusal_marks_uncertain_and_never_replays(self):
        self.target.peer.response = native({"status": "refused", "code": {"secret": TEXT}})
        self.assert_unknown_and_no_retry()

    def test_deeply_nested_target_json_marks_uncertain_and_never_replays(self):
        self.target.peer.response = native("[" * 1500 + "null" + "]" * 1500)
        self.assert_unknown_and_no_retry()


if __name__ == "__main__":
    unittest.main()
