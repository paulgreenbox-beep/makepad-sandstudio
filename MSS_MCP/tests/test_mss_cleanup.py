"""Model-free cleanup policy tests; never launch or signal an application."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, RLock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, patch

helpers = os.environ.get("MSS_TEST_HELPERS")
if helpers:
    sys.path.insert(0, helpers)
tools = Path(os.environ.get("MSS_TEST_TOOLS", Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(tools))

import mss_universal as mss
from mss_process import birth_ticks
from mss_shared import Store
from mss_test_fixtures import add_owned_directory_cleanup


BIRTH = "2026-11-07T07:02:42.3335099Z"
BIRTH_TICKS = birth_ticks(BIRTH)
APP_ID = "app_" + "a" * 32
SESSION = "b" * 32


def receipt_fixture(*, healthy=False, early_exit=False):
    return {
        "schema_version": 1, "status": "CLOSED" if healthy else "FAILED_CLOSED",
        "cleanup": "GRACEFUL" if healthy else "ALREADY_EXITED",
        "app_pid": 1734, "app_birth_utc": BIRTH, "app_birth_filetime": BIRTH_TICKS,
        "app_image": None if early_exit else "app.exe", "app_image_expected": "app.exe",
        "app_image_verified": not early_exit, "app_exit_code": 0,
        "launcher_pid": 4321, "launcher_exit_code": 0 if healthy else 1,
        "launcher_script_sha256": "d" * 64,
        "startup_qualified": healthy, "mcp_started": healthy,
        "mcp_exit_observed": healthy, "mcp_exit_code": 0 if healthy else None,
        "log_capture": "COMPLETE", "completed_utc": "2026-11-07T07:03:00.0000000Z",
        "exit_proof": {"kind": "retained_process_handle", "pid": 1734,
                       "birth_filetime": BIRTH_TICKS, "exit_observed": True, "exit_code": 0,
                       "image_verified": not early_exit},
    }


class FakePeer:
    def __init__(self, code):
        self.code = code
        self.close_calls = 0
        self.process = SimpleNamespace(pid=4321, poll=lambda: self.code)

    def after_start_check(self, *_args, before_start, **_options):
        before_start()
        return self

    def close(self, *, deadline=None):
        self.close_calls += 1
        return self.code


class AdmissionCleanupTests(unittest.TestCase):
    def test_starting_app_is_unavailable_for_close_and_reconciliation(self):
        with tempfile.TemporaryDirectory(prefix="mss-admission-cleanup-") as data:
            router = mss.Router.__new__(mss.Router)
            router.closed_apps = {}
            router.apps = {APP_ID: mss.App("fixture", APP_ID, Path(data) / APP_ID)}
            router.shared = None
            router.initialized = True
            for name in ("mss_close_app", "mss_recheck_cleanup"):
                result = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": name, "arguments": {"app_id": APP_ID}}})["result"]
                self.assertEqual(result["structuredContent"]["code"], "APP_STARTING")
            self.assertEqual(router.apps[APP_ID].state, "STARTING")
            self.assertEqual(list(Path(data).iterdir()), [])


class CleanupClassificationTests(unittest.TestCase):
    def test_modern_startup_failure_cannot_use_known_legacy_source_to_claim_closed(self):
        receipt = receipt_fixture(healthy=True)
        receipt['startup_qualified'] = False
        self.assertEqual(mss.cleanup_classification(receipt,legacy_known=True)['state'],'FAILED_CLOSED')
    def classify(self, receipt, **overrides):
        return mss.cleanup_classification(receipt, **({"launcher_code": receipt.get("launcher_exit_code"),
                                                     "launcher_pid": 4321} | overrides))

    def test_startup_failure_with_bound_exit_is_failed_closed_even_exit_one(self):
        result = self.classify(receipt_fixture())
        self.assertEqual(result["state"], "FAILED_CLOSED")
        self.assertEqual(result["launcher_exit_code"], 1)

    def test_process_exits_before_image_query_without_invented_image(self):
        result = self.classify(receipt_fixture(early_exit=True))
        self.assertEqual(result["state"], "FAILED_CLOSED")
        self.assertIsNone(result["app_image_observed"])
        self.assertFalse(result["app_image_verified"])

    def test_ordinary_qualified_graceful_lifecycle_is_closed(self):
        self.assertEqual(self.classify(receipt_fixture(healthy=True))["state"], "CLOSED")

    def test_process_exit_alone_does_not_confirm_new_remote_temp_cleanup(self):
        receipt = receipt_fixture(healthy=True) | {"remote_directory": "fixture", "remote_cleanup": "CLEANUP_PENDING"}
        self.assertEqual(self.classify(receipt)["reason"], "OWNED_REMOTE_TEMP_CLEANUP_UNCONFIRMED")
        receipt["remote_cleanup"] = "REMOVED"
        self.assertEqual(self.classify(receipt)["state"], "CLOSED")

    def test_modern_receipt_requires_reported_remote_helper_cleanup(self):
        for field, reason in (("remote_helper_exit_confirmed", "OWNED_REMOTE_HELPER_EXIT_UNCONFIRMED"),
                              ("remote_helper_release_failed", "OWNED_REMOTE_HELPER_RELEASE_UNCONFIRMED")):
            good = field == "remote_helper_exit_confirmed"
            for invalid in (not good, int(good), None):
                with self.subTest(field=field, invalid=invalid):
                    receipt = receipt_fixture(healthy=True) | {field: invalid}
                    self.assertEqual(self.classify(receipt), {"state": "CLEANUP_PENDING", "reason": reason})
                    receipt[field] = good
                    self.assertEqual(self.classify(receipt)["state"], "CLOSED")

    def test_main_mcp_start_attempt_without_bound_exit_keeps_cleanup_pending(self):
        receipt = receipt_fixture() | {"mcp_start_attempted": True}
        self.assertEqual(self.classify(receipt),
                         {"state": "CLEANUP_PENDING", "reason": "OWNED_MCP_START_UNCONFIRMED"})
        receipt["mcp_started"] = True
        self.assertEqual(self.classify(receipt)["reason"], "OWNED_MCP_EXIT_UNCONFIRMED")
        receipt.update(mcp_exit_observed=True, mcp_exit_code=1)
        self.assertEqual(self.classify(receipt)["state"], "FAILED_CLOSED")
        for attempted in (False, 1, None):
            with self.subTest(attempted=attempted):
                receipt["mcp_start_attempted"] = attempted
                self.assertEqual(self.classify(receipt)["reason"], "OWNED_MCP_STATE_UNCONFIRMED")

    def test_successful_close_needs_observed_image_verification(self):
        for field in ("receipt", "proof"):
            receipt = receipt_fixture(healthy=True)
            if field == "receipt":
                receipt["app_image_verified"] = False
            else:
                receipt["exit_proof"]["image_verified"] = False
            with self.subTest(field=field):
                self.assertEqual(self.classify(receipt)["state"], "FAILED_CLOSED")

    def test_missing_exit_proof_remains_pending_even_when_old_source_exists(self):
        receipt = receipt_fixture()
        receipt["cleanup"] = "GRACEFUL"
        receipt.pop("exit_proof")
        self.assertEqual(self.classify(receipt, legacy_known=True)["state"], "CLEANUP_PENDING")

    def test_matching_legacy_result_preserves_cleanup_but_observed_conflict_stays_pending(self):
        receipt = receipt_fixture(healthy=True)
        receipt.pop("exit_proof")
        receipt.pop("launcher_script_sha256")
        self.assertEqual(self.classify(receipt, legacy_known=True)["state"], "CLOSED")
        self.assertEqual(mss.cleanup_classification(receipt, legacy_known=True)["state"], "CLOSED")
        self.assertEqual(
            self.classify(receipt, legacy_known=True, launcher_code=1),
            {"state": "CLEANUP_PENDING", "reason": "LAUNCHER_EXIT_MISMATCH"},
        )

    def test_legacy_graceful_exit_requires_integer_mcp_exit_code(self):
        receipt = {
            "status": "FAIL", "cleanup": "GRACEFUL", "app_pid": 1734, "app_birth_utc": BIRTH,
            "app_image": "app.exe", "app_exit_code": 0, "launcher_exit_code": 1,
            "log_capture": "COMPLETE", "completed_utc": "2026-11-07T07:03:00.0000000Z",
        }
        for fields in ({}, {"mcp_exit_code": None}, {"mcp_exit_code": "0"},
                       {"status": "CLOSED", "launcher_exit_code": 0, "mcp_exit_code": False},
                       {"status": "CLOSED", "launcher_exit_code": 0, "mcp_exit_code": 0.0}):
            with self.subTest(fields=fields):
                self.assertEqual(self.classify(receipt | fields, legacy_known=True),
                                 {"state": "CLEANUP_PENDING", "reason": "OWNED_MCP_EXIT_UNCONFIRMED"})
        self.assertEqual(self.classify(receipt | {"mcp_exit_code": 1}, legacy_known=True)["state"],
                         "FAILED_CLOSED")

    def test_unknown_exit_and_invalid_modern_binding_remain_pending(self):
        cases = []
        for proof_change in ({"pid": 9999}, {"birth_filetime": BIRTH_TICKS + 1},
                             {"exit_observed": False}, {"exit_code": 3}, {"pid": True}):
            receipt = receipt_fixture()
            receipt["exit_proof"].update(proof_change)
            cases.append(receipt)
        for receipt_change in ({"app_birth_filetime": True}, {"app_exit_code": None},
                               {"launcher_pid": 999}, {"launcher_exit_code": 3},
                               {"mcp_started": True, "mcp_exit_observed": False}):
            receipt = receipt_fixture()
            receipt.update(receipt_change)
            cases.append(receipt)
        for receipt in cases:
            with self.subTest(receipt=receipt):
                self.assertEqual(self.classify(receipt, launcher_code=1)["state"], "CLEANUP_PENDING")

    def test_missing_pid_cannot_be_closed_from_pid_absence(self):
        receipt = receipt_fixture()
        receipt["app_pid"] = None
        self.assertEqual(self.classify(receipt)["state"], "CLEANUP_PENDING")


class CleanupAppTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-cleanup-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)

    def app(self, name=APP_ID, *, healthy=False, proof=True):
        directory = self.root / name
        sessions = directory / "sessions"
        receipt_dir = sessions / ("fixture-" + SESSION)
        receipt_dir.mkdir(parents=True)
        image = directory / "app.exe"
        receipt = receipt_fixture(healthy=healthy, early_exit=not healthy)
        receipt.update({"app_image_expected": str(image), "app_image": str(image) if healthy else None,
                        "profile_sha256": "e" * 64, "app_sha256": "a" * 64,
                        "remote_sha256": "b" * 64, "makepad_revision_declared": "c" * 40,
                        "session_id": SESSION, "profile_id": "fixture"})
        if not proof:
            receipt.pop("exit_proof")
        path = receipt_dir / "session.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        app = mss.App("todo", name, directory)
        app.plan = SimpleNamespace(session_root=sessions, app_image=image, app_sha256="a" * 64,
                                   profile_sha256="e" * 64, remote_sha256="b" * 64,
                                   makepad_revision="c" * 40, build_id="baseline",
                                   access="semantic", allowed_press_paths=())
        app.launcher_sha256 = "d" * 64
        app.peer = FakePeer(0 if healthy else 1)
        return app, path


    def prestart_app(self, name=APP_ID):
        app, path = self.app(name)
        app.launcher_start_attempted = app.startup_failed = True
        app.plan.command = [str(self.root / "pwsh.exe")]
        receipt = json.loads(path.read_bytes())
        receipt.update(
            app_start_attempted=False, process_started=False, mcp_start_attempted=False, receipt_revision=2,
            app_pid=None, app_birth_utc=None, app_birth_filetime=None, app_exit_code=None,
            exit_proof=None, cleanup="APP_START_NOT_ATTEMPTED", close_request="NOT_SENT",
            log_capture="NOT_RUN", remote_cleanup="REMOVED", mcp_exit_observed=False,
            launcher_image=app.plan.command[0],
            remote_helper_exit_confirmed=True, remote_helper_release_failed=False,
        )
        path.write_text(json.dumps(receipt), encoding="utf-8")
        return app, path

    def test_confirmed_launcher_exit_before_guest_start_is_failed_closed(self):
        app, path = self.prestart_app()
        with self.assertRaises(mss.ToolFailure):
            app.receipt()
        with patch.object(mss, "process_identity") as query:
            result = app.close()
        query.assert_not_called()
        self.assertEqual((result["state"], result["cleanup_reason"], result["pid"], result["app_birth_utc"]),
                         ("FAILED_CLOSED", "APP_START_NOT_ATTEMPTED", None, None))
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(app.terminal_receipt, json.loads(path.read_bytes()))

    def test_prestart_receipt_waits_for_retained_launcher_exit_without_repeating_close(self):
        app, path = self.prestart_app()
        app.peer.code = None
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
        app.peer.code = 1
        result = app.reconcile_cleanup()
        self.assertEqual((result["state"], result["cleanup_reason"]), ("FAILED_CLOSED", "APP_START_NOT_ATTEMPTED"))
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(app.terminal_receipt, json.loads(path.read_bytes()))

    def test_prestart_receipt_with_uncertain_or_contradictory_evidence_stays_pending(self):
        for key, value in (
            ("app_start_attempted", True), ("app_start_attempted", 0),
            ("app_pid", 1734), ("app_image_verified", True), ("log_capture", "COMPLETE"),
            ("mcp_started", True), ("mcp_start_attempted", True), ("mcp_start_attempted", 0),
            ("remote_cleanup", "NOT_RUN"),
            ("remote_helper_exit_confirmed", False), ("remote_helper_release_failed", True),
            ("launcher_pid", 4322), ("launcher_pid", 4321.0), ("launcher_exit_code", 99),
            ("launcher_script_sha256", "f" * 64), ("launcher_image", "other.exe"),
            ("status", "READY"), ("profile_id", "unbound"), ("completed_utc", None),
        ):
            with self.subTest(key=key, value=value):
                app, path = self.prestart_app(f"fixture_{key}_{value}")
                receipt = json.loads(path.read_bytes())
                receipt[key] = value
                path.write_text(json.dumps(receipt), encoding="utf-8")
                with self.assertRaises(mss.ToolFailure):
                    app.close()
                self.assertEqual(app.state, "CLEANUP_PENDING")
                self.assertEqual(app.peer.close_calls, 1)

    def test_prestart_receipt_without_explicit_attempt_marker_stays_pending(self):
        app, path = self.prestart_app()
        receipt = json.loads(path.read_bytes())
        receipt.pop("app_start_attempted")
        path.write_text(json.dumps(receipt), encoding="utf-8")
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(app.state, "CLEANUP_PENDING")

    def test_failed_closed_is_terminal_and_keeps_process_identity(self):
        app, _ = self.app()
        result = app.close()
        self.assertEqual(result["state"], "FAILED_CLOSED")
        self.assertEqual((result["pid"], result["app_birth_utc"]), (1734, BIRTH))
        self.assertEqual(app.peer.close_calls, 1)

    def test_auxiliary_close_error_still_sends_primary_eof_once(self):
        app, _ = self.app(healthy=True)
        primary = app.peer

        def failed_close(*, deadline):
            raise mss.ToolFailure("CLEANUP_PENDING", "synthetic auxiliary failure")

        app.read_peer = SimpleNamespace(close=failed_close, process=SimpleNamespace(poll=lambda: None))
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(primary.close_calls, 1)
        self.assertEqual(app.state, "CLEANUP_PENDING")
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(primary.close_calls, 1)

    def test_close_preserves_other_owned_peer_when_submission_is_uncertain(self):
        for rejected in ("peer", "read_peer"):
            for accepted in (False, True):
                with self.subTest(rejected=rejected, accepted=accepted):
                    app, _ = self.app(f"app_{rejected}_{accepted}", healthy=True)
                    app.read_peer = FakePeer(0)
                    uncertain = getattr(app, rejected)
                    other = app.read_peer if rejected == "peer" else app.peer
                    uncertain.code = None
                    submissions = []

                    class UnconfirmedSubmission(mss.ThreadPoolExecutor):
                        def submit(self, callback, *args, **kwargs):
                            submissions.append((callback.__self__, kwargs["deadline"]))
                            if callback.__self__ is uncertain:
                                if accepted:
                                    super().submit(callback, *args, **kwargs)
                                raise RuntimeError("fixture close submission result lost")
                            return super().submit(callback, *args, **kwargs)

                    with patch.object(mss, "ThreadPoolExecutor", UnconfirmedSubmission):
                        with self.assertRaises(mss.ToolFailure) as pending:
                            app.close()
                        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                        self.assertEqual(app.state, "CLEANUP_PENDING")
                        self.assertEqual(len(submissions), 2)
                        self.assertCountEqual([peer for peer, _ in submissions], [app.peer, app.read_peer])
                        self.assertEqual(submissions[0][1], submissions[1][1])
                        self.assertEqual(other.close_calls, 1)
                        self.assertEqual(uncertain.close_calls, int(accepted))

                        closure = json.loads((app.directory / "closure.json").read_bytes())
                        self.assertEqual(closure["launcher_exit_code"], 0 if rejected == "read_peer" else None)
                        self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
                        with self.assertRaises(mss.ToolFailure):
                            app.close()

                        uncertain.code = 0
                        reconciled = app.reconcile_cleanup()
                        self.assertEqual((reconciled["state"], reconciled["pid"]), ("CLOSED", 1734))
                        self.assertEqual(other.close_calls, 1)
                        self.assertEqual(uncertain.close_calls, int(accepted))
                        self.assertEqual(len(submissions), 2)

    def test_unexpected_auxiliary_close_failure_cannot_confirm_live_reader(self):
        app, _ = self.app(healthy=True)
        reader = FakePeer(None)
        app.read_peer = reader
        with patch.object(reader, "close", side_effect=ValueError("synthetic worker failure")) as close:
            with self.assertRaises(mss.ToolFailure):
                app.close()
            self.assertEqual(app.peer.close_calls, 1)
            self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
            self.assertEqual(app.cleanup_detail["reason"], "AUXILIARY_EXIT_UNCONFIRMED")
            reader.code = 0
            self.assertEqual(app.reconcile_cleanup()["state"], "CLOSED")
            self.assertEqual(app.peer.close_calls, 1)
            close.assert_called_once()

    def test_owned_close_waits_for_failed_reader_exit_without_reclosing_reader(self):
        app, _ = self.app(healthy=True)
        reader = FakePeer(None)
        app.failed_read_peer = reader
        with self.assertRaises(mss.ToolFailure) as pending:
            app.close()
        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
        self.assertEqual(app.cleanup_detail["reason"], "AUXILIARY_EXIT_UNCONFIRMED")
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
        reader.code = 0
        self.assertEqual(app.reconcile_cleanup()["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(reader.close_calls, 0)

    def test_shutdown_during_profile_prepare_does_not_create_launcher(self):
        fixture, _ = self.app("prepared-plan", healthy=True)
        app = mss.App("todo", APP_ID, self.root / "stopped-launch")
        store = Store(self.root / "shutdown.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish("app_neighbor", {"state": "READY"})
        router = mss.Router.__new__(mss.Router)
        router.apps, router.closed_apps = {}, {}
        router.shared, router.initialized = store, True
        router.launch_directory = lambda _: app.directory
        lifecycle = []

        @contextmanager
        def prepare(*_):
            lifecycle.append("prepared")
            router.begin_shutdown()
            try:
                yield fixture.plan
            finally:
                lifecycle.append("released")

        router.catalog = SimpleNamespace(launcher_sha256="d" * 64, apps=lambda: [{"profile": "todo"}],
                                         prepare=prepare)
        with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
              patch.object(mss, "App", return_value=app),
              patch.object(mss, "Peer", side_effect=AssertionError("Fixture must not create a launcher")) as create,
              patch.object(store, "publish", wraps=store.publish) as publish):
            response = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "mss_launch_app", "arguments": {"profile": "todo"},
            }})["result"]
            create.assert_not_called()
            publish.assert_not_called()

        self.assertTrue(response["isError"], response)
        fields = response["structuredContent"]
        self.assertEqual((fields["code"], fields["state"], fields["cleanup_reason"]),
                         ("LAUNCH_FAILED", "FAILED_CLOSED", "NO_LAUNCHER_START_ATTEMPT"))
        self.assertIs(fields["launcher_start_attempted"], False)
        self.assertEqual(lifecycle, ["prepared", "released"])
        self.assertNotIn(APP_ID, router.apps)
        self.assertEqual(router.closed_apps[APP_ID]["state"], "FAILED_CLOSED")
        self.assertFalse((app.directory / "ownership.json").exists())
        failure = json.loads((app.directory / "launch-failure.json").read_bytes())
        closure = json.loads((app.directory / "closure.json").read_bytes())
        self.assertEqual(failure["error_code"], "CONNECTION_CLOSING")
        self.assertIs(closure["launcher_start_attempted"], False)
        self.assertEqual(store.app("app_neighbor")["state"], "READY")

    def test_shutdown_during_launcher_bootstrap_stops_new_traffic_and_closes_once(self):
        steps = ("configure", "initialize", "notify", "tools/list", "status", "identity", "ownership", "store")
        for index, stop_at in enumerate(steps):
            with self.subTest(stop_at=stop_at):
                fixture, path = self.app(f"prepared-{index}", healthy=True)
                terminal = path.read_bytes()
                path.write_text(json.dumps(json.loads(terminal) | {"status": "READY"}), encoding="utf-8")
                app = mss.App("todo", APP_ID, self.root / f"launch-{index}")
                self.addCleanup(app.stack.close)
                store = Store(self.root / f"bootstrap-{index}.sqlite3", "owner",
                              {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
                store.publish("app_neighbor", {"state": "READY"})
                router = mss.Router.__new__(mss.Router)
                router.apps, router.closed_apps = {}, {}
                router.shared, router.initialized = store, True
                router.launch_directory = lambda _: app.directory
                trace = []

                def visit(step):
                    trace.append(step)
                    if step == stop_at:
                        router.begin_shutdown()

                @contextmanager
                def prepare(*_, plan=fixture.plan, trace=trace):
                    try:
                        yield plan
                    finally:
                        trace.append("release")

                router.catalog = SimpleNamespace(launcher_sha256="d" * 64, apps=lambda: [{"profile": "todo"}],
                                                 prepare=prepare)
                peer = FakePeer(None)

                def request(method, _params, **_options):
                    visit(method)
                    if method == "initialize":
                        return {"protocolVersion": mss.VERSIONS[0]}
                    self.assertEqual(method, "tools/list")
                    return {"tools": [{"name": "ui__status"}]}

                def status(name, arguments):
                    self.assertEqual((name, arguments), ("ui__status", {}))
                    visit("status")
                    return mss.result_json({"pid": 1734, "app": "app.exe", "w": [{"i": 0}]})

                def confirm(*_):
                    visit("identity")
                    return {"pid": 1734, "birth": BIRTH_TICKS, "windows_session": 1}

                def get_store():
                    visit("store")
                    return store

                router.store = get_store

                def close(*, deadline=None):
                    trace.append("close")
                    path.write_bytes(terminal)
                    peer.code = 0
                    return FakePeer.close(peer, deadline=deadline)

                def write(path, value):
                    write_observation(path, value)
                    if path.name == "ownership.json":
                        visit("ownership")

                write_observation = mss.write_cleanup_observation
                peer.configure_pipes = lambda: visit("configure")
                peer.request = request
                peer.send = lambda _: visit("notify")
                peer.call = status
                peer.close = close
                with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
                      patch.object(mss, "App", return_value=app),
                      patch.object(mss, "Peer", side_effect=peer.after_start_check) as create,
                      patch.object(mss, "confirm_app", side_effect=confirm),
                      patch.object(mss, "write_cleanup_observation", side_effect=write),
                      patch.object(store, "publish", wraps=store.publish) as publish):
                    reply = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "mss_launch_app", "arguments": {"profile": "todo"},
                    }})["result"]
                self.assertEqual(trace, [*steps[:index + 1], "close", "release"])
                self.assertTrue(reply["isError"], reply)
                self.assertEqual((reply["structuredContent"]["code"], reply["structuredContent"]["state"]),
                                 ("LAUNCH_FAILED", "FAILED_CLOSED"))
                create.assert_called_once()
                publish.assert_not_called()
                self.assertEqual(peer.close_calls, 1)
                self.assertEqual(router.closed_apps[APP_ID]["cleanup_reason"], "ROUTER_STARTUP_FAILED_PROCESS_CLOSED")
                self.assertNotIn(APP_ID, router.apps)
                self.assertEqual((app.directory / "ownership.json").is_file(), stop_at in {"ownership", "store"})
                failure = json.loads((app.directory / "launch-failure.json").read_bytes())
                self.assertEqual(failure["error_code"], "CONNECTION_CLOSING")
                self.assertEqual(store.app("app_neighbor")["state"], "READY")

    def test_launcher_attempt_is_marked_at_popen_after_log_open_and_stop_check(self):
        prepared, _ = self.app("popen-boundary-plan")
        prepared.plan.command = [str(self.root / "fixture-launcher.exe")]
        prepared.plan.cwd = self.root
        prepared.plan.env = None

        for fault in ("log-open", "stop-after-open", "popen"):
            with self.subTest(fault=fault):
                app = mss.App("todo", APP_ID, self.root / fault)
                router = mss.Router.__new__(mss.Router)
                router.apps, router.closed_apps = {}, {}
                router.shared, router.initialized = None, True
                router.launch_directory = lambda _: app.directory
                router.catalog = SimpleNamespace(
                    launcher_sha256="d" * 64, apps=lambda: [{"profile": "todo"}],
                    prepare=lambda *_: nullcontext(prepared.plan),
                )
                log_path = app.directory / "launcher-stderr.log"
                opened = []
                real_open = Path.open

                def open_fixture_log(path, *args, **kwargs):
                    if path == log_path and fault == "log-open":
                        raise PermissionError("fixture log open refused")
                    stream = real_open(path, *args, **kwargs)
                    if path == log_path:
                        opened.append(stream)
                        if fault == "stop-after-open":
                            router.begin_shutdown()
                    return stream

                with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
                      patch.object(mss, "App", return_value=app),
                      patch.object(Path, "open", open_fixture_log),
                      patch.object(mss.subprocess, "Popen", side_effect=OSError("fixture outcome unknown")) as popen,
                      patch.object(router, "publish") as publish):
                    result = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "mss_launch_app", "arguments": {"profile": "todo"},
                    }})["result"]
                fields = result["structuredContent"]
                attempted = fault == "popen"
                state = "CLEANUP_PENDING" if attempted else "FAILED_CLOSED"
                reason = "LAUNCHER_EXIT_UNCONFIRMED" if attempted else "NO_LAUNCHER_START_ATTEMPT"
                self.assertTrue(result["isError"], result)
                self.assertEqual((fields["code"], fields["app_id"]), ("LAUNCH_FAILED", APP_ID))
                self.assertEqual((fields["state"], fields["cleanup_reason"], fields["launcher_start_attempted"],
                                  popen.call_count), (state, reason, attempted, int(attempted)))
                self.assertEqual(len(opened), int(fault != "log-open"))
                self.assertTrue(all(stream.closed for stream in opened))
                self.assertIsNone(app.peer)
                publish.assert_not_called()
                self.assertFalse((app.directory / "ownership.json").exists())
                closure = json.loads((app.directory / "closure.json").read_bytes())
                self.assertEqual((closure["state"], closure["launcher_start_attempted"]), (state, attempted))
                self.assertEqual(router.recheck_cleanup(APP_ID)["state"], state)
                if attempted:
                    self.assertIs(router.apps[APP_ID], app)
                    self.assertNotIn(APP_ID, router.closed_apps)
                else:
                    self.assertNotIn(APP_ID, router.apps)
                    self.assertEqual(router.closed_apps[APP_ID]["state"], "FAILED_CLOSED")
                if fault == "stop-after-open":
                    failure = json.loads((app.directory / "launch-failure.json").read_bytes())
                    self.assertEqual(failure["error_code"], "CONNECTION_CLOSING")

    def test_launcher_pipe_setup_failure_retains_owned_peer_for_reconciliation(self):
        fixture, _ = self.app(healthy=True)
        app = mss.App("todo", APP_ID, self.root / "pending")
        catalog = SimpleNamespace(launcher_sha256="d" * 64, apps=lambda: [{"profile": "todo"}],
                                  prepare=lambda *_: nullcontext(fixture.plan))
        router = mss.Router.__new__(mss.Router)
        router.apps, router.closed_apps = {}, {}
        router.shared, router.initialized, router.catalog = None, True, catalog
        router.launch_directory = lambda _: app.directory
        peer = FakePeer(None)

        def call(name, **arguments):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": name, "arguments": arguments,
            }})["result"]

        with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
              patch.object(mss, "App", return_value=app),
              patch.object(mss, "Peer", side_effect=peer.after_start_check) as create,
              patch.object(peer, "close", side_effect=mss.ToolFailure("CLEANUP_PENDING", "fixture waiting")) as close,
              patch.object(peer, "configure_pipes", create=True,
                           side_effect=mss.TransportFailure("fixture pipe setup")) as configure):
            result = call("mss_launch_app", profile="todo")
        self.assertEqual(result["structuredContent"]["state"], "CLEANUP_PENDING")
        self.assertIs(router.apps[APP_ID].peer, peer)
        create.assert_called_once_with(
            app.plan, app.directory / "launcher-stderr.log", configure=False, shutdown_event=None,
            before_start=ANY)
        self.assertTrue(app.launcher_start_attempted)
        configure.assert_called_once_with()
        close.assert_called_once_with()
        self.assertFalse((app.directory / "ownership.json").exists())

        self.assertEqual(call("mss_recheck_cleanup", app_id=APP_ID)["structuredContent"]["state"], "CLEANUP_PENDING")
        peer.code = 0
        self.assertEqual(call("mss_recheck_cleanup", app_id=APP_ID)["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertIn(APP_ID, router.closed_apps)
        self.assertNotIn(APP_ID, router.apps)
        self.assertEqual(peer.close_calls, 0)

    def test_router_startup_failure_is_not_a_successful_lifecycle_even_if_launcher_closed_normally(self):
        app, _ = self.app(healthy=True)
        app.startup_failed = True
        self.assertEqual(app.close()['state'], 'FAILED_CLOSED')
        self.assertEqual(app.cleanup_detail['reason'], 'ROUTER_STARTUP_FAILED_PROCESS_CLOSED')

    def test_no_launcher_attempt_is_explicit_evidence_not_inference_from_missing_pid(self):
        app, _ = self.app()
        app.peer = None
        self.assertFalse(app.launcher_start_attempted)
        self.assertEqual(app.close()['state'], 'FAILED_CLOSED')
        self.assertEqual(app.cleanup_detail['reason'], 'NO_LAUNCHER_START_ATTEMPT')

    def test_lost_launcher_handle_after_attempt_remains_pending(self):
        app, _ = self.app()
        app.peer = None
        app.launcher_start_attempted = True
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(app.state, 'CLEANUP_PENDING')

    def test_new_lifecycle_metadata_does_not_widen_shared_registry_contract(self):
        from mss_shared import Store
        store = Store(self.root/'registry.sqlite3', 'owner', {'pid':1,'birth':1,'windows_session':1}, lambda _: True)
        router = mss.Router.__new__(mss.Router)
        router.store = lambda: store
        app, _ = self.app()
        app.native_tools = {'ui__status'}
        router.publish(app)
        published = store.app(app.app_id)
        self.assertEqual(published['app_id'], app.app_id)
        for key in ('cleanup_reason','startup_failed','launcher_start_attempted'):
            self.assertNotIn(key,published)

    def owned_router(self, app):
        store = Store(app.directory / "close-registry.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(app.app_id, {"state": "READY", "pid": 1734})
        router = mss.Router.__new__(mss.Router)
        router.apps, router.closed_apps = {app.app_id: app}, {}
        router.recent_graceful_closes = deque(maxlen=mss.MAX_APPS)
        router.shared, router.initialized = store, True
        app.state = "READY"

        def call(name, **options):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": name, "arguments": {"app_id": app.app_id, **options},
            }})["result"]
        return router, store, call

    def test_owned_recheck_recovers_a_published_graceful_close_without_replay(self):
        app, _ = self.app(healthy=True)
        router, store, call = self.owned_router(app)

        closed = call("mss_close_app")
        self.assertFalse(closed["isError"], closed)
        self.assertEqual(closed["structuredContent"]["state"], "CLOSED")
        self.assertNotIn(app.app_id, router.apps)
        evidence = (app.directory / "closure.json").read_bytes()

        with patch.object(app, "reconcile_cleanup",
                          side_effect=AssertionError("A cached receipt needs no new observation")):
            checked = call("mss_recheck_cleanup")
        self.assertFalse(checked["isError"], checked)
        proof = checked["structuredContent"]
        self.assertEqual((proof["app_id"], proof["pid"], proof["app_birth_utc"]),
                         (app.app_id, 1734, BIRTH))
        self.assertEqual((proof["state"], proof["cleanup_publication"], proof["already_reconciled"]),
                         ("CLOSED", "VERIFIED", True))
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual((app.directory / "closure.json").read_bytes(), evidence)
        self.assertEqual(list(app.directory.glob("cleanup-recheck-*.json")), [])

        router.catalog = SimpleNamespace(apps=lambda: [{"profile": app.profile}])
        with patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=app.app_id[4:])), \
                patch.object(mss, "App", side_effect=AssertionError("App ID reuse is forbidden")):
            with self.assertRaises(mss.ToolFailure) as refused:
                router.run_tool("mss_launch_app", {"profile": app.profile})
        self.assertEqual(refused.exception.code, "APP_EXISTS")

    def test_owned_recheck_cannot_read_another_connections_graceful_exit(self):
        app, _ = self.app(healthy=True)
        _, store, call = self.owned_router(app)
        self.assertFalse(call("mss_close_app")["isError"])
        foreign = mss.Router.__new__(mss.Router)
        foreign.apps, foreign.closed_apps = {}, {}
        foreign.shared = Store(store.path, "neighbor", {"pid": 2, "birth": 2, "windows_session": 1},
                               lambda _: True)
        with self.assertRaises(mss.ToolFailure) as refused:
            foreign.run_tool("mss_recheck_cleanup", {"app_id": app.app_id})
        self.assertEqual(refused.exception.code, "UNKNOWN_APP")
        self.assertEqual(app.peer.close_calls, 1)

    def test_owned_recheck_survives_close_publishing_between_cache_and_active_lookup(self):
        app, _ = self.app(healthy=True)
        router, _, call = self.owned_router(app)
        original = router.get_app
        observed = False

        def active_lookup(app_id, **options):
            nonlocal observed
            if options.get("allow_failed_launch") and not observed:
                observed = True
                self.assertFalse(call("mss_close_app")["isError"])
            return original(app_id, **options)

        with patch.object(router, "get_app", side_effect=active_lookup):
            result = call("mss_recheck_cleanup")
        self.assertTrue(observed)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["cleanup_publication"], "VERIFIED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_graceful_recheck_window_bounds_memory_without_deleting_receipts(self):
        first, _ = self.app(healthy=True)
        router, store, _ = self.owned_router(first)
        apps = [first]
        self.assertFalse(router.run_tool("mss_close_app", {"app_id": first.app_id})["isError"])
        for index in range(mss.MAX_APPS):
            app, _ = self.app("app_" + f"{index:032x}", healthy=True)
            app.state = "READY"
            store.publish(app.app_id, {"state": "READY", "pid": 1734})
            router.apps[app.app_id] = app
            apps.append(app)
            self.assertFalse(router.run_tool("mss_close_app", {"app_id": app.app_id})["isError"])

        self.assertEqual(len(router.recent_graceful_closes), mss.MAX_APPS)
        with self.assertRaises(mss.ToolFailure) as refused:
            router.run_tool("mss_recheck_cleanup", {"app_id": first.app_id})
        self.assertEqual(refused.exception.code, "UNKNOWN_APP")
        self.assertTrue((first.directory / "closure.json").is_file())
        self.assertEqual(store.app(first.app_id)["state"], "CLOSED")
        retained = router.run_tool("mss_recheck_cleanup", {"app_id": apps[1].app_id})
        self.assertEqual(retained["structuredContent"]["cleanup_publication"], "VERIFIED")
        self.assertTrue(all(app.peer.close_calls == 1 for app in apps))

    def test_explicit_close_fault_keeps_receipt_and_does_not_replay(self):
        for i, (method, commit_first) in enumerate((
                ("update_state", False), ("update_state", True), ("finish", False), ("finish", True))):
            with self.subTest(method=method, commit_first=commit_first):
                app, _ = self.app("app_" + str(i) * 32, healthy=True)
                router, store, call = self.owned_router(app)
                original = getattr(store, method)

                def interrupted(*args, **kwargs):
                    if commit_first:
                        original(*args, **kwargs)
                    raise sqlite3.OperationalError("synthetic commit response lost")

                with patch.object(store, method, side_effect=interrupted):
                    result = call("mss_close_app")
                fields = result["structuredContent"]
                completion_committed = method == "finish" and commit_first
                self.assertEqual(result["isError"], not completion_committed)
                if not completion_committed:
                    self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
                self.assertEqual(app.peer.close_calls, 1)
                closure = app.directory / "closure.json"
                evidence = closure.read_bytes()
                self.assertEqual(json.loads(evidence)["state"], "CLOSED")
                prior = store.operation(app.app_id, fields["operation_id"])
                self.assertEqual(prior["state"], "APPLIED" if completion_committed else "OUTCOME_UNKNOWN")
                if completion_committed:
                    self.assertEqual(fields["state"], "CLOSED")
                    self.assertNotIn(app.app_id, router.apps)
                else:
                    self.assertIs(router.apps.get(app.app_id), app)
                    refused = call("mss_close_app")
                    self.assertTrue(refused["isError"], refused)
                    self.assertEqual(refused["structuredContent"]["code"], "CLEANUP_PENDING")
                    reconciled = call("mss_recheck_cleanup")
                    self.assertFalse(reconciled["isError"], reconciled)
                    self.assertEqual(reconciled["structuredContent"]["state"], "CLOSED")
                self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
                self.assertEqual(store.operation(app.app_id, fields["operation_id"]), prior)
                self.assertEqual(len(store.operations(app.app_id)), 1)
                self.assertEqual(closure.read_bytes(), evidence)
                self.assertEqual(app.peer.close_calls, 1)

    def test_close_refuses_if_terminal_receipt_arrives_before_queued_dispatch(self):
        app, _ = self.app(healthy=True)
        router, store, call = self.owned_router(app)
        queued = router.queued

        def accept_then_observe_exit(app, name, args, dispatch, *, deadline):
            app.close()
            return queued(app, name, args, dispatch, deadline=deadline)

        with (patch.object(router, "queued", side_effect=accept_then_observe_exit),
              patch.object(app, "close", wraps=app.close) as close):
            result = call("mss_close_app")
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual(fields["code"], "CLEANUP_PENDING")
        self.assertEqual(fields["effect"], "NOT_APPLIED")
        self.assertEqual(store.operation(app.app_id, fields["operation_id"])["state"], "FAILED")
        close.assert_called_once_with()
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(store.app(app.app_id)["state"], "READY")
        self.assertEqual(call("mss_recheck_cleanup")["structuredContent"]["state"], "CLOSED")

    def test_pending_close_refuses_new_ticket_without_replaying(self):
        app, _ = self.app(healthy=True, proof=False)
        _, store, call = self.owned_router(app)
        first = call("mss_close_app")
        self.assertTrue(first["isError"], first)
        self.assertTrue(app.cleanup_started)
        self.assertEqual(app.state, "CLEANUP_PENDING")
        receipt = (app.directory / "closure.json").read_bytes()

        with patch.object(store, "enqueue", wraps=store.enqueue) as enqueue:
            refused = call("mss_close_app")
        self.assertTrue(refused["isError"], refused)
        self.assertEqual(refused["structuredContent"]["code"], "CLEANUP_PENDING")
        enqueue.assert_not_called()
        self.assertEqual(len(store.operations(app.app_id)), 1)
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual((app.directory / "closure.json").read_bytes(), receipt)

    def test_close_refusal_after_admission_is_not_unknown_if_journal_write_fails(self):
        app, _ = self.app(healthy=True, proof=False)
        _, store, call = self.owned_router(app)
        wait_turn = store.wait_turn

        def observe_first_pending_close(operation_id, **kwargs):
            with self.assertRaises(mss.ToolFailure):
                app.close()
            return wait_turn(operation_id, **kwargs)

        with (patch.object(store, "wait_turn", side_effect=observe_first_pending_close),
              patch.object(store, "finish", side_effect=sqlite3.OperationalError("synthetic write fault")),
              patch.object(app, "close", wraps=app.close) as close):
            refused = call("mss_close_app")
        self.assertTrue(refused["isError"], refused)
        fields = refused["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("COORDINATION_UNAVAILABLE", "CANCELLED", "NOT_DISPATCHED"))
        op = store.operation(app.app_id, fields["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("CANCELLED", "NOT_APPLIED"))
        self.assertEqual(store.app(app.app_id)["state"], "READY")
        self.assertEqual((app.state, app.peer.close_calls), ("CLEANUP_PENDING", 1))
        close.assert_called_once_with()
        receipt = (app.directory / "closure.json").read_bytes()
        self.assertEqual(call("mss_recheck_cleanup")["structuredContent"]["state"], "CLEANUP_PENDING")
        self.assertEqual((app.directory / "closure.json").read_bytes(), receipt)

    def test_close_still_starts_when_pending_observation_has_not_attempted_eof(self):
        app, _ = self.app(healthy=True)
        _, _, call = self.owned_router(app)
        app.state = "CLEANUP_PENDING"
        self.assertFalse(app.cleanup_started)

        result = call("mss_close_app")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_owned_close_remains_admitted_after_shutdown(self):
        app, _ = self.app(healthy=True)
        router, store, _ = self.owned_router(app)
        router.shutdown_event = app.shutdown_event = Event()

        router.begin_shutdown()
        with patch.object(app, "close", wraps=app.close) as close:
            self.assertTrue(router.close_app_for_shutdown(app))
        close.assert_called_once_with()
        self.assertEqual(app.peer.close_calls, 1)
        self.assertNotIn(app.app_id, router.apps)
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        [receipt] = store.operations(app.app_id)
        self.assertEqual((receipt["tool"], receipt["state"], receipt["effect"]),
                         ("mss_close_app", "APPLIED", "VERIFIED"))

    def test_close_lock_wait_respects_original_queue_deadline(self):
        app, _ = self.app(healthy=True)
        _, store, call = self.owned_router(app)
        lock = app.read_lock
        locked, release = Event(), Event()
        clock = 100.0
        wait_turn = store.wait_turn
        timeouts = []

        def hold():
            with lock:
                locked.set()
                release.wait(5)

        def claim_after_wait(*args, **kwargs):
            nonlocal clock
            claimed = wait_turn(*args, **kwargs)
            self.assertEqual(claimed["state"], "RUNNING")
            clock += 0.075
            return claimed

        def acquire(*, timeout):
            timeouts.append(timeout)
            return lock.acquire(timeout=timeout)

        holder = Thread(target=hold)
        holder.start()
        try:
            self.assertTrue(locked.wait(1))
            with (patch("mss_shared.monotonic", side_effect=lambda: clock),
                  patch("mss_universal.monotonic", side_effect=lambda: clock),
                  patch.object(store, "wait_turn", side_effect=claim_after_wait),
                  patch.object(app, "read_lock", SimpleNamespace(acquire=acquire, release=lock.release))):
                result = call("mss_close_app", queue_timeout_ms=100)
            self.assertTrue(result["isError"], result)
            fields = result["structuredContent"]
            self.assertEqual((fields["code"], fields["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
            self.assertEqual(store.operation(app.app_id, fields["operation_id"])["state"], "FAILED")
            self.assertEqual(app.peer.close_calls, 0)
            self.assertEqual(len(timeouts), 1)
            self.assertAlmostEqual(timeouts[0], 0.025)
        finally:
            release.set()
            holder.join(timeout=1)
        self.assertFalse(holder.is_alive())

    def test_router_shutdown_reconciles_owned_close_without_replaying(self):
        for i, available in enumerate((False, True)):
            with self.subTest(available=available):
                app, _ = self.app("app_" + str(i + 4) * 32, healthy=True)
                router, store, call = self.owned_router(app)
                observer = Store(store.path, "observer",
                                 {"pid": 2, "birth": 2, "windows_session": 1}, lambda _: True)
                original = store.update_state

                def unavailable(*_):
                    raise sqlite3.OperationalError("synthetic failed CLOSED publication")

                with patch.object(store, "update_state", side_effect=unavailable):
                    result = call("mss_close_app")
                self.assertEqual(result["structuredContent"]["code"], "OUTCOME_UNKNOWN")
                router.begin_shutdown()
                with patch.object(store, "update_state", side_effect=original if available else unavailable):
                    self.assertEqual(router.close(), available)
                self.assertEqual(observer.app(app.app_id)["state"], "CLOSED" if available else "OWNER_LOST")
                self.assertEqual(app.peer.close_calls, 1)

    def test_closed_and_failed_closed_close_are_idempotent(self):
        for healthy in (False, True):
            app, _ = self.app("app_" + ("c" if healthy else "d") * 32, healthy=healthy)
            first = app.close()
            evidence = (app.directory / "closure.json").read_bytes()
            self.assertEqual(app.close(), first)
            self.assertEqual(app.peer.close_calls, 1)
            self.assertEqual((app.directory / "closure.json").read_bytes(), evidence)

    def test_unknown_failure_remains_pending_with_a_reason(self):
        app, _ = self.app(proof=False)
        with self.assertRaises(mss.ToolFailure) as error:
            app.close()
        self.assertEqual(error.exception.code, "CLEANUP_PENDING")
        self.assertEqual(app.state, "CLEANUP_PENDING")
        self.assertTrue(app.cleanup_detail["reason"])
        with self.assertRaises(mss.ToolFailure):
            app.close()
        self.assertEqual(app.peer.close_calls, 1)

    def test_oversized_launcher_receipt_keeps_owned_recheck_pending(self):
        app, path = self.app(healthy=True)
        valid = path.read_bytes()
        path.write_bytes(valid + b" ")
        app.cleanup_started, app.state = True, "CLEANUP_PENDING"

        with patch.object(mss, "MAX_LAUNCHER_RECEIPT_BYTES", len(valid)):
            pending = app.reconcile_cleanup()
            self.assertEqual((pending["state"], pending["cleanup_reason"]),
                             ("CLEANUP_PENDING", "IDENTITY_UNVERIFIED"))
            [observation] = app.directory.glob("cleanup-recheck-*.json")
            recorded = json.loads(observation.read_bytes())
            self.assertEqual(recorded["state"], "CLEANUP_PENDING")
            self.assertIsNone(recorded["launcher_receipt_observation_sha256"])
            self.assertEqual(path.read_bytes(), valid + b" ")
            path.write_bytes(valid)
            self.assertEqual(app.reconcile_cleanup()["state"], "CLOSED")

        self.assertEqual(app.peer.close_calls, 0)

    def test_recheck_reads_later_exit_proof_without_repeating_close(self):
        app, path = self.app(proof=False)
        with self.assertRaises(mss.ToolFailure):
            app.close()
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertEqual(app.reconcile_cleanup()["state"], "FAILED_CLOSED")
        count = len(list(app.directory.glob("cleanup-recheck-*.json")))
        self.assertEqual(app.reconcile_cleanup()["state"], "FAILED_CLOSED")
        self.assertEqual(len(list(app.directory.glob("cleanup-recheck-*.json"))), count)
        self.assertEqual(app.peer.close_calls, 1)

    def test_recheck_rejects_receipt_opened_at_a_different_path(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        exact_bytes = mss.json_bytes(receipt)
        path.write_bytes(exact_bytes)
        other = path.with_name("another-session.json")
        other.write_bytes(exact_bytes)
        self.assertEqual(path.read_bytes(), other.read_bytes())
        open_path, open_regular = Path.open, mss.hold_regular_read
        observed_paths = []

        def redirect(expected):
            if expected == path:
                observed_paths.append(other)
                return other
            return expected

        def legacy_open(expected, *args, **kwargs):
            return open_path(redirect(expected), *args, **kwargs)

        def pinned_open(expected, **kwargs):
            return open_regular(redirect(expected), **kwargs)

        with (patch.object(Path, "open", legacy_open),
              patch.object(mss, "hold_regular_read", pinned_open)):
            pending = call("mss_recheck_cleanup")["structuredContent"]
        self.assertEqual(observed_paths, [other])
        self.assertEqual((pending["state"], pending["cleanup_reason"]),
                         ("CLEANUP_PENDING", "IDENTITY_UNVERIFIED"))
        self.assertNotIn(app.app_id, router.closed_apps)
        self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(path.read_bytes(), exact_bytes)
        self.assertEqual(other.read_bytes(), exact_bytes)

        checked = call("mss_recheck_cleanup")["structuredContent"]
        self.assertEqual((checked["state"], checked["cleanup_publication"]),
                         ("FAILED_CLOSED", "VERIFIED"))
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_public_recheck_waiting_for_app_lock_refuses_shutdown(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_bytes(mss.json_bytes(receipt))
        router.shutdown_event = Event()
        lock, entered = RLock(), Event()

        class ObservedLock:
            def acquire(self, *, timeout=-1):
                entered.set()
                return lock.acquire(timeout=timeout)

            def release(self):
                lock.release()

            def __enter__(self):
                self.acquire()

            def __exit__(self, *_):
                self.release()

        app.read_lock = ObservedLock()
        with (patch.object(app, "reconcile_cleanup", wraps=app.reconcile_cleanup) as reconcile,
              ThreadPoolExecutor(max_workers=1) as executor):
            with lock:
                waiting = executor.submit(call, "mss_recheck_cleanup")
                self.assertTrue(entered.wait(timeout=3), "The public recheck did not reach the held lock")
                self.assertFalse(waiting.done())
                router.begin_shutdown()
                refused = waiting.result(timeout=2)
                self.assertTrue(refused["isError"], refused)
                self.assertEqual(refused["structuredContent"]["code"], "CONNECTION_CLOSING")
                reconcile.assert_not_called()
                self.assertEqual(list(app.directory.glob("cleanup-recheck-*.json")), [])
                self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
            self.assertTrue(router.close_app_for_shutdown(app))
            reconcile.assert_called_once_with()
        self.assertEqual(len(list(app.directory.glob("cleanup-recheck-*.json"))), 1)
        self.assertEqual(router.closed_apps[app.app_id]["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_identical_pending_rechecks_keep_one_evidence_record(self):
        app, path = self.app(proof=False)
        with self.assertRaises(mss.ToolFailure):
            app.close()
        with patch.object(app, "receipt", wraps=app.receipt) as read:
            first = app.reconcile_cleanup()
            self.assertEqual(app.reconcile_cleanup(), first)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(first["state"], "CLEANUP_PENDING")
        [original] = app.directory.glob("cleanup-recheck-*.json")
        original_bytes = original.read_bytes()
        receipt = json.loads(path.read_bytes())
        receipt["receipt_revision"] = 2
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertEqual(app.reconcile_cleanup(), first)
        self.assertEqual(len(list(app.directory.glob("cleanup-recheck-*.json"))), 2)
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(app.peer.close_calls, 1)

    @contextmanager
    def lose_cleanup_write_result(self, fault):
        open_file = Path.open

        def inject(path, mode="r", *args, **kwargs):
            stream = open_file(path, mode, *args, **kwargs)
            if mode not in {"wb", "xb"} or not path.name.startswith("cleanup-recheck-"):
                return stream

            @contextmanager
            def opened():
                with stream:
                    yield stream
                    if fault == "partial":
                        stream.truncate(16)
                if fault == "replaced":
                    original = path.rename(path.with_suffix(".original"))
                    with open_file(path, "xb") as replacement:
                        replacement.write(original.read_bytes())
                raise OSError("fixture lost the cleanup evidence write result")

            return opened()

        with patch.object(Path, "open", inject):
            yield

    def test_cleanup_recheck_lost_write_result_deduplicates_verified_bytes(self):
        app, _ = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        with self.lose_cleanup_write_result("complete"):
            first = call("mss_recheck_cleanup")
        self.assertFalse(first["isError"], first)
        self.assertEqual(first["structuredContent"]["state"], "CLEANUP_PENDING")
        [record] = app.directory.glob("cleanup-recheck-*.json")
        before = record.read_bytes()
        self.assertEqual(before, mss.json_bytes(app.last_cleanup_observation))
        with self.lose_cleanup_write_result("complete"):
            second = call("mss_recheck_cleanup")
        self.assertEqual(first, second)
        self.assertEqual(list(app.directory.glob("cleanup-recheck-*.json")), [record])
        self.assertEqual(record.read_bytes(), before)
        self.assertNotIn(app.app_id, router.closed_apps)
        self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_cleanup_recheck_lost_write_result_publishes_verified_terminal_evidence(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_bytes(mss.json_bytes(receipt))

        with self.lose_cleanup_write_result("complete"):
            result = call("mss_recheck_cleanup")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertEqual(router.closed_apps[app.app_id]["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        [record] = app.directory.glob("cleanup-recheck-*.json")
        self.assertEqual(record.read_bytes(), mss.json_bytes(app.last_cleanup_observation))
        self.assertEqual(json.loads(record.read_bytes())["state"], "FAILED_CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_cleanup_recheck_lost_write_result_refuses_partial_or_replaced_file(self):
        for index, fault in enumerate(("partial", "replaced"), 1):
            with self.subTest(fault=fault):
                app, path = self.app(name="app_" + f"{index:x}" * 32, proof=False)
                router, store, call = self.owned_router(app)
                self.assertTrue(call("mss_close_app", app_id=app.app_id)["isError"])
                receipt = json.loads(path.read_bytes())
                receipt["exit_proof"] = receipt_fixture()["exit_proof"]
                path.write_bytes(mss.json_bytes(receipt))
                with self.lose_cleanup_write_result(fault):
                    failed = call("mss_recheck_cleanup", app_id=app.app_id)
                self.assertTrue(failed["isError"], failed)
                self.assertEqual(app.state, "CLEANUP_PENDING")
                self.assertIsNone(app.last_cleanup_observation)
                self.assertNotIn(app.app_id, router.closed_apps)
                self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
                [evidence] = app.directory.glob("cleanup-recheck-*.json")
                data = evidence.read_bytes()
                if fault == "partial":
                    self.assertEqual(len(data), 16)
                else:
                    self.assertEqual(evidence.with_suffix(".original").read_bytes(), data)
                final = call("mss_recheck_cleanup", app_id=app.app_id)
                self.assertEqual(final["structuredContent"]["state"], "FAILED_CLOSED")
                self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
                self.assertEqual(evidence.read_bytes(), data)
                self.assertEqual(len(list(app.directory.glob("cleanup-recheck-*.json"))), 2)
                self.assertEqual(app.peer.close_calls, 1)

    def test_cleanup_recheck_lost_write_result_does_not_adopt_preexisting_bytes(self):
        app, _ = self.app(proof=False)
        with self.assertRaises(mss.ToolFailure):
            app.close()
        created_before_call = []
        open_file = Path.open
        serialize = mss.json_bytes

        def serialize_and_precreate(value):
            data = serialize(value)
            path = app.directory / ("cleanup-recheck-" + "c" * 32 + ".json")
            with open_file(path, "xb") as stream:
                stream.write(data)
            created_before_call.append((path, data))
            return data

        with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex="c" * 32)),
              patch.object(mss, "json_bytes", side_effect=serialize_and_precreate),
              patch.object(mss, "hold_regular_read", wraps=mss.hold_regular_read) as readback):
            with self.assertRaises(FileExistsError):
                app.reconcile_cleanup()
        [(path, data)] = created_before_call
        self.assertEqual(path.read_bytes(), data)
        receipt_path = app.receipt_path
        readback.assert_called_once_with(receipt_path, share_delete=True, expected_path=receipt_path)
        self.assertIsNone(app.last_cleanup_observation)
        self.assertEqual(app.state, "CLEANUP_PENDING")
        self.assertEqual(app.peer.close_calls, 1)

    def test_recheck_requires_written_evidence_before_terminal_publication(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        with patch.object(mss, "write_cleanup_observation", side_effect=OSError("synthetic evidence disk failure")):
            failed = call("mss_recheck_cleanup")
        self.assertTrue(failed["isError"], failed)
        self.assertEqual(app.state, "CLEANUP_PENDING")
        self.assertNotIn(app.app_id, router.closed_apps)
        self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(list(app.directory.glob("cleanup-recheck-*.json")), [])
        result = call("mss_recheck_cleanup")
        self.assertEqual(result["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        [evidence] = app.directory.glob("cleanup-recheck-*.json")
        self.assertEqual(json.loads(evidence.read_bytes())["state"], "FAILED_CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_find_app_has_one_terminal_record_when_cleanup_finishes_during_listing(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        original_closure = (app.directory / "closure.json").read_bytes()

        neighbor, _ = self.app(name="app_" + "f" * 32, healthy=True)
        neighbor.state = "READY"
        router.apps[neighbor.app_id] = neighbor
        store.publish(neighbor.app_id, {"state": "READY", "pid": 1734})

        original_app = store.app
        settled = []

        def read_then_finalize(app_id, **options):
            row = original_app(app_id, **options)
            if app_id == app.app_id and not settled:
                settled.append(None)
                settled[0] = router.recheck_cleanup(app_id)
            return row

        with patch.object(store, "app", side_effect=read_then_finalize):
            reply = router.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "mss_find_app", "arguments": {"profile": "todo"},
            }})["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertEqual(settled[0]["state"], "FAILED_CLOSED")
        self.assertEqual(reply["structuredContent"]["apps"], [settled[0], neighbor.record()])
        self.assertNotIn(app.app_id, router.apps)
        self.assertEqual((app.directory / "closure.json").read_bytes(), original_closure)
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(neighbor.peer.close_calls, 0)

    def test_find_exact_app_reads_terminal_record_if_cleanup_moves_it_during_lookup(self):
        app, path = self.app(proof=False)
        router, _, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        original_get = router.get_app
        settled = []

        def finalize_then_get(app_id, **options):
            if not settled:
                settled.append(None)
                settled[0] = router.recheck_cleanup(app_id)
            return original_get(app_id, **options)

        with patch.object(router, "get_app", side_effect=finalize_then_get):
            reply = call("mss_find_app")
        self.assertFalse(reply["isError"], reply)
        self.assertEqual(settled[0]["state"], "FAILED_CLOSED")
        self.assertEqual(reply["structuredContent"]["apps"], settled)
        self.assertEqual(app.peer.close_calls, 1)

    def test_recheck_rejects_non_string_receipt_digests_without_repeating_close(self):
        app, path = self.app(proof=False)
        router, store, call = self.owned_router(app)
        self.assertTrue(call("mss_close_app")["isError"])
        receipt = json.loads(path.read_bytes())
        receipt["exit_proof"] = receipt_fixture()["exit_proof"]
        for field, invalid in (("profile_sha256", None), ("app_sha256", 42),
                               ("remote_sha256", [receipt["remote_sha256"]])):
            with self.subTest(field=field):
                path.write_text(json.dumps(receipt | {field: invalid}), encoding="utf-8")
                result = call("mss_recheck_cleanup")
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["structuredContent"]["state"], "CLEANUP_PENDING")
                self.assertEqual(result["structuredContent"]["cleanup_reason"], "IDENTITY_UNVERIFIED")
                self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
                self.assertNotIn(app.app_id, router.closed_apps)
                self.assertEqual(app.peer.close_calls, 1)

        receipt["profile_sha256"] = receipt["profile_sha256"].upper()
        path.write_text(json.dumps(receipt), encoding="utf-8")
        final = call("mss_recheck_cleanup")["structuredContent"]
        self.assertEqual(final["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_close_refuses_linked_lifecycle_receipt_and_rechecks_without_replay(self):
        app, _ = self.app(healthy=True)
        _, store, call = self.owned_router(app)
        original = self.root / "other-close-evidence.json"
        keep = b'{"record":"unrelated close"}'
        original.write_bytes(keep)
        closure = app.directory / "closure.json"
        os.link(original, closure)
        self.assertEqual(original.stat().st_ino, closure.stat().st_ino)

        result = call("mss_close_app")["structuredContent"]
        self.assertEqual(original.read_bytes(), keep)
        self.assertEqual(closure.read_bytes(), keep)
        self.assertEqual((result["code"], result["operation_state"]), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
        self.assertEqual(app.record()["cleanup_reason"], "CLOSURE_EVIDENCE_NOT_WRITTEN")
        self.assertEqual(app.state, "CLEANUP_PENDING")
        self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")

        rechecked = call("mss_recheck_cleanup")["structuredContent"]
        self.assertEqual((rechecked["state"], rechecked["cleanup_publication"]), ("CLOSED", "VERIFIED"))
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(store.operation(app.app_id, result["operation_id"])["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(app.peer.close_calls, 1)
        self.assertEqual(original.read_bytes(), keep)
        self.assertEqual(closure.read_bytes(), keep)

    def test_launch_failure_refuses_linked_lifecycle_receipt_and_preserves_cleanup(self):
        app, _, store, call, launch = self.failed_launch_fixture(APP_ID)
        original = self.root / "other-launch-evidence.json"
        keep = b'{"record":"unrelated launch"}'
        original.write_bytes(keep)
        failure = app.directory / "launch-failure.json"
        os.link(original, failure)
        self.assertEqual(original.stat().st_ino, failure.stat().st_ino)

        with patch.object(store, "publish", side_effect=mss.ToolFailure("APP_EXISTS", "fixture refusal")):
            result = launch()
        self.assertEqual(original.read_bytes(), keep)
        self.assertEqual(failure.read_bytes(), keep)
        self.assertEqual((result["state"], result["launch_failure_evidence"]), ("FAILED_CLOSED", "NOT_WRITTEN"))
        self.assertEqual(call("mss_recheck_cleanup", app_id=APP_ID)["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_initial_close_evidence_failure_keeps_terminal_publication_pending(self):
        app, _ = self.app(healthy=True)
        _, store, call = self.owned_router(app)
        with patch.object(mss, "write_cleanup_observation", side_effect=OSError("closure evidence write failed")):
            result = call("mss_close_app")
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"]), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
        self.assertEqual(app.state, "CLEANUP_PENDING")
        self.assertNotEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertFalse((app.directory / "closure.json").exists())

        self.assertEqual(call("mss_recheck_cleanup")["structuredContent"]["state"], "CLOSED")
        [evidence] = app.directory.glob("cleanup-recheck-*.json")
        self.assertEqual(json.loads(evidence.read_bytes())["state"], "CLOSED")
        self.assertEqual(store.app(app.app_id)["state"], "CLOSED")
        self.assertEqual(store.operation(app.app_id, fields["operation_id"])["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(app.peer.close_calls, 1)

    def test_failed_launch_with_unwritable_evidence_keeps_app_id_for_recheck(self):
        for index, attempted in enumerate((False, True)):
            with self.subTest(attempted=attempted):
                app, _ = self.app("app_" + str(index + 7) * 32, healthy=True)
                if not attempted:
                    app.peer = app.plan = None
                app.launcher_start_attempted = attempted
                router = mss.Router.__new__(mss.Router)
                router.apps, router.closed_apps = {}, {}
                router.shared, router.initialized = None, True
                router.catalog = SimpleNamespace(apps=lambda: [{"profile": "todo"}])
                router.launch_directory = lambda _: app.directory
                stderr = StringIO()
                stderr.close()

                with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=app.app_id[4:])),
                      patch.object(mss, "App", return_value=app),
                      patch.object(app, "start", side_effect=mss.ToolFailure("REMOTE_ERROR", "fixture")),
                      patch.object(mss, "write_cleanup_observation", side_effect=OSError("evidence write failed")),
                      patch.object(sys, "stderr", stderr if attempted else None),
                      patch.object(sys, "stdout", new_callable=StringIO) as stdout):
                    result = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "mss_launch_app", "arguments": {"profile": "todo"},
                    }})["result"]
                fields = result["structuredContent"]
                self.assertEqual((fields.get("app_id"), fields.get("state")), (app.app_id, "CLEANUP_PENDING"))
                self.assertEqual(fields["launch_failure_evidence"], "NOT_WRITTEN")
                self.assertEqual(fields["code"], "LAUNCH_FAILED")
                self.assertEqual(stdout.getvalue(), "")
                self.assertIs(router.apps[app.app_id], app)

                with patch.object(app, "receipt", wraps=app.receipt) as read:
                    self.assertEqual(router.recheck_cleanup(app.app_id)["state"], "FAILED_CLOSED")
                    self.assertEqual(read.call_count, int(attempted))
                [evidence] = app.directory.glob("cleanup-recheck-*.json")
                expected_reason = ("ROUTER_STARTUP_FAILED_PROCESS_CLOSED" if attempted
                                   else "NO_LAUNCHER_START_ATTEMPT")
                self.assertEqual(json.loads(evidence.read_bytes())["reason"], expected_reason)
                if attempted:
                    self.assertEqual(app.peer.close_calls, 1)

    def failed_launch_fixture(self, app_id):
        app, _ = self.app(app_id, healthy=True)
        app.launcher_start_attempted = True
        app.state = "READY"
        app.identity = {"app_pid": 1734, "app_birth_utc": BIRTH, "session_id": SESSION,
                        "app_image": str(app.plan.app_image)}
        app.os_identity = {"pid": 1734, "birth": BIRTH_TICKS, "windows_session": 1}
        app.native_tools = {"ui__status"}
        store = Store(app.directory / "launch-registry.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        router = mss.Router.__new__(mss.Router)
        router.apps, router.closed_apps = {}, {}
        router.shared, router.initialized = store, True
        router.catalog = SimpleNamespace(apps=lambda: [{"profile": "todo"}])
        router.launch_directory = lambda _: app.directory
        router.store = lambda: store

        def call(name, **arguments):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": name, "arguments": arguments,
            }})["result"]

        def launch():
            with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=app_id[4:])),
                  patch.object(mss, "App", return_value=app),
                  patch.object(app, "start") as start):
                result = call("mss_launch_app", profile="todo")
                start.assert_called_once_with(router.catalog, check_connection=router.require_connection_open)
                self.assertTrue(result["isError"], result)
                self.assertEqual(result["structuredContent"]["app_id"], app_id)
                return result["structuredContent"]

        return app, router, store, call, launch

    def test_ready_publication_fault_before_or_after_commit_closes_once(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                app_id = "app_" + str(int(committed)) * 32
                app, router, store, call, launch = self.failed_launch_fixture(app_id)
                publish = store.publish

                def interrupted(*args, **options):
                    if committed:
                        publish(*args, **options)
                    raise sqlite3.OperationalError("synthetic READY publication fault")

                with patch.object(store, "publish", side_effect=interrupted) as write:
                    result = launch()
                write.assert_called_once()
                self.assertEqual(result["state"], "FAILED_CLOSED")
                self.assertEqual(call("mss_recheck_cleanup", app_id=app_id)["structuredContent"]["state"],
                                 "FAILED_CLOSED")
                self.assertIn(app_id, router.closed_apps)
                if committed:
                    self.assertEqual(store.app(app_id)["state"], "CLOSED")
                else:
                    self.assertEqual(store.list_instances(), [])
                self.assertEqual(app.peer.close_calls, 1)

    def test_cleanup_store_acquisition_failure_precedes_app_publication(self):
        app_id = "app_" + "a" * 32
        app, router, store, call, launch = self.failed_launch_fixture(app_id)
        router.shared = None
        states_at_close = []
        close = app.close

        def observe_close():
            states_at_close.append(app.launch_publication_uncertain)
            return close()

        with (patch.object(router, "store", side_effect=sqlite3.OperationalError("fixture registration failed")),
              patch.object(store, "publish", wraps=store.publish) as publish,
              patch.object(app, "close", side_effect=observe_close)):
            fields = launch()

        self.assertEqual((fields["code"], fields["state"]), ("LAUNCH_FAILED", "FAILED_CLOSED"))
        self.assertEqual(states_at_close, [False])
        publish.assert_not_called()
        self.assertEqual(store.list_instances(), [])
        self.assertNotIn(app_id, router.apps)
        self.assertTrue(call("mss_recheck_cleanup", app_id=app_id)["structuredContent"]["already_reconciled"])
        self.assertEqual(app.peer.close_calls, 1)

    def test_cleanup_store_loss_preserves_local_exit_and_unconfirmed_publication(self):
        app_id = "app_" + "b" * 32
        app, router, store, call, launch = self.failed_launch_fixture(app_id)
        publish = store.publish

        def lose_ready_reply(*args, **options):
            publish(*args, **options)
            raise sqlite3.OperationalError("fixture READY result lost")

        with (patch.object(store, "publish", side_effect=lose_ready_reply),
              patch.object(store, "update_state", side_effect=sqlite3.OperationalError("fixture terminal write failed"))):
            started = launch()
        self.assertEqual((started["state"], started["cleanup_publication"]), ("FAILED_CLOSED", "NOT_VERIFIED"))
        closure_path = app.directory / "closure.json"
        closure = closure_path.read_bytes()

        router.shared = None
        with (patch.object(app, "close") as close, patch.object(app, "receipt") as probe):
            pending = call("mss_recheck_cleanup", app_id=app_id)
            fields = pending["structuredContent"]
            self.assertFalse(pending["isError"], pending)
            self.assertEqual((fields["app_id"], fields["pid"], fields["app_birth_utc"]), (app_id, 1734, BIRTH))
            self.assertEqual((fields["state"], fields["cleanup_reason"], fields["cleanup_publication"]),
                             ("CLEANUP_PENDING", "COORDINATION_UNAVAILABLE", "NOT_VERIFIED"))
            self.assertEqual(app.state, "FAILED_CLOSED")
            self.assertTrue(app.launch_publication_uncertain)
            self.assertIs(router.apps[app_id], app)
            self.assertNotIn(app_id, router.closed_apps)
            self.assertFalse(router.close_app_for_shutdown(app))
            self.assertEqual(store.app(app_id)["state"], "READY")

            router.shared = store
            settled = call("mss_recheck_cleanup", app_id=app_id)["structuredContent"]
            self.assertEqual((settled["state"], settled["cleanup_publication"]), ("FAILED_CLOSED", "VERIFIED"))
            close.assert_not_called()
            probe.assert_not_called()
        self.assertEqual(store.app(app_id)["state"], "CLOSED")
        self.assertNotIn(app_id, router.apps)
        self.assertEqual(closure_path.read_bytes(), closure)
        self.assertEqual(app.peer.close_calls, 1)


    def test_terminal_publication_fault_preserves_evidence_for_explicit_recheck(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                app_id = "app_" + str(int(committed)) * 32
                app, router, store, call, launch = self.failed_launch_fixture(app_id)
                publish, update = store.publish, store.update_state

                def ready_reply_lost(*args, **options):
                    publish(*args, **options)
                    raise sqlite3.OperationalError("synthetic READY reply loss")

                def terminal_reply_lost(*args):
                    if committed:
                        update(*args)
                    raise sqlite3.OperationalError("synthetic CLOSED publication fault")

                with (patch.object(store, "publish", side_effect=ready_reply_lost),
                      patch.object(store, "update_state", side_effect=terminal_reply_lost) as write):
                    fields = launch()
                write.assert_called_once_with(app_id, "CLOSED")
                self.assertEqual(fields["state"], "FAILED_CLOSED")
                self.assertEqual(fields["cleanup_publication"], "NOT_VERIFIED")
                self.assertIs(router.apps[app_id], app)
                self.assertNotIn(app_id, router.closed_apps)
                self.assertEqual(store.app(app_id)["state"], "CLOSED" if committed else "READY")
                closure = (app.directory / "closure.json").read_bytes()

                found = call("mss_find_app", app_id=app_id)["structuredContent"]["apps"][0]
                self.assertEqual((found["state"], found["cleanup_publication"]),
                                 ("FAILED_CLOSED", "NOT_VERIFIED"))
                with patch.object(store, "update_state", wraps=update) as write:
                    rechecked = call("mss_recheck_cleanup", app_id=app_id)
                self.assertFalse(rechecked["isError"], rechecked)
                self.assertEqual(rechecked["structuredContent"]["state"], "FAILED_CLOSED")
                self.assertEqual(write.call_count, int(not committed))
                self.assertEqual(store.app(app_id)["state"], "CLOSED")
                self.assertEqual((app.directory / "closure.json").read_bytes(), closure)
                self.assertEqual(app.peer.close_calls, 1)

    def test_ambiguous_publication_refuses_owned_mismatch_and_foreign_rows(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                app_id = "app_" + str(int(foreign)) * 32
                app, router, store, call, launch = self.failed_launch_fixture(app_id)
                owner = Store(store.path, "foreign", {"pid": 2, "birth": 2, "windows_session": 1},
                              lambda _: True) if foreign else store
                owner.publish(app_id, {"state": "READY", "directory": str(self.root / "other")})
                with (patch.object(store, "publish", side_effect=sqlite3.OperationalError("synthetic reply loss")),
                      patch.object(store, "update_state", wraps=store.update_state) as write,
                      patch.object(store, "_sweep", wraps=store._sweep) as sweep):
                    fields = launch()
                    self.assertEqual(fields["cleanup_publication"], "NOT_VERIFIED")
                    refused = call("mss_recheck_cleanup", app_id=app_id)
                    self.assertTrue(refused["isError"], refused)
                    expected = "NOT_ATTACHED" if foreign else "IDENTITY_UNVERIFIED"
                    self.assertEqual(refused["structuredContent"]["code"], expected)
                    write.assert_not_called()
                    sweep.assert_not_called()
                self.assertIs(router.apps[app_id], app)
                self.assertEqual(owner.app(app_id)["state"], "READY")
                self.assertEqual(app.peer.close_calls, 1)

    def test_definite_publication_refusal_cannot_change_existing_record(self):
        app, router, store, call, launch = self.failed_launch_fixture(APP_ID)
        store.publish(APP_ID, {"state": "READY", "directory": str(self.root / "other")})
        ticket = store.enqueue(APP_ID, "mss_ui_act")
        closure = app.directory / "closure.json"
        write_observation = mss.write_cleanup_observation

        def unwritable_closure(path, record):
            if path == closure:
                raise OSError("synthetic closure I/O fault")
            return write_observation(path, record)

        with patch.object(mss, "write_cleanup_observation", side_effect=unwritable_closure):
            self.assertEqual(launch()["state"], "CLEANUP_PENDING")
        self.assertIs(router.apps[APP_ID], app)
        found = call("mss_find_app", app_id=APP_ID)["structuredContent"]["apps"][0]
        self.assertEqual(found["state"], "CLEANUP_PENDING")
        refused_share = call("mss_share_app", app_id=APP_ID, mode="control")
        self.assertEqual(refused_share["structuredContent"]["code"], "CLEANUP_PENDING")
        refused_cancel = call("mss_cancel_operation", app_id=APP_ID, operation_id=ticket["operation_id"])
        self.assertEqual(refused_cancel["structuredContent"]["code"], "CLEANUP_PENDING")
        rechecked = call("mss_recheck_cleanup", app_id=APP_ID)
        self.assertEqual(rechecked["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(APP_ID)["state"], "READY")
        self.assertEqual(store.app(APP_ID)["share_mode"], "private")
        self.assertEqual(store.operation(APP_ID, ticket["operation_id"])["state"], "QUEUED")
        self.assertEqual(app.peer.close_calls, 1)

    def test_storage_pressure_refuses_launch_in_two_connections_without_starting_apps(self):
        first, owner_router, _, launch_call, _ = self.failed_launch_fixture(APP_ID)
        other = "app_" + "f" * 32
        _, second_router, _, next_call, _ = self.failed_launch_fixture(other)
        owner, owner_store, owner_call = self.owned_router(first)
        for router in (owner_router, second_router, owner):
            router.minimum_free_bytes = 100
            router.catalog = SimpleNamespace(repo=self.root, data_root=self.root,
                                             apps=lambda: [{"profile": "todo"}])
        with (patch("shutil.disk_usage", return_value=SimpleNamespace(free=99)) as usage,
              patch.object(mss, "App", side_effect=AssertionError("unexpected launch")),
              patch.object(owner_router, "launch_directory") as owner_directory,
              patch.object(second_router, "launch_directory") as second_directory):
            for call in (launch_call, next_call):
                refused = call("mss_launch_app", profile="todo")
                self.assertTrue(refused["isError"])
                self.assertEqual(refused["structuredContent"]["code"], "STORAGE_PRESSURE")
                self.assertEqual(refused["structuredContent"]["effect"], "NOT_DISPATCHED")
            owner_directory.assert_not_called()
            second_directory.assert_not_called()
            self.assertEqual(usage.call_count, 2)
            self.assertEqual(usage.call_args_list[0], usage.call_args_list[1])

            result = owner_call("mss_close_app")
            self.assertFalse(result["isError"], result)
            self.assertEqual(owner_store.app(first.app_id)["state"], "CLOSED")
            self.assertEqual(first.peer.close_calls, 1)
            self.assertEqual(usage.call_count, 2)

    def test_launch_log_headroom_refusal_and_exact_boundary(self):
        app, router, store, call, _ = self.failed_launch_fixture(APP_ID)
        router.minimum_free_bytes = 100
        router.catalog = SimpleNamespace(repo=self.root, data_root=self.root, apps=lambda: [{"profile": "todo"}])
        required = 100 + 6 * 1024 * 1024

        with (patch("shutil.disk_usage", return_value=SimpleNamespace(free=required - 1)) as usage,
              patch.object(router, "launch_directory", wraps=router.launch_directory) as directory,
              patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
              patch.object(mss, "App", return_value=app) as constructor,
              patch.object(app, "start") as start):
            refused = call("mss_launch_app", profile="todo")
            self.assertTrue(refused["isError"], refused)
            fields = refused["structuredContent"]
            self.assertEqual((fields["code"], fields["effect"]), ("STORAGE_PRESSURE", "NOT_DISPATCHED"))
            self.assertNotIn(APP_ID, router.apps)
            self.assertNotIn(APP_ID, router.closed_apps)
            self.assertEqual(app.peer.close_calls, 0)
            directory.assert_not_called()
            constructor.assert_not_called()
            start.assert_not_called()

            usage.return_value = SimpleNamespace(free=required)
            admitted = call("mss_launch_app", profile="todo")
            self.assertFalse(admitted["isError"], admitted)
            self.assertEqual(admitted["structuredContent"]["app_id"], APP_ID)
            self.assertEqual(store.app(APP_ID)["state"], "READY")
            directory.assert_called_once_with(APP_ID)
            constructor.assert_called_once()
            start.assert_called_once_with(router.catalog, check_connection=router.require_connection_open)
            self.assertEqual([item.args for item in usage.call_args_list], [(self.root,), (self.root,)])

    def test_generated_app_id_cannot_replace_another_local_app(self):
        app, router, _, call, _ = self.failed_launch_fixture(APP_ID)
        router.apps[APP_ID] = app
        with (patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=APP_ID[4:])),
              patch.object(mss, "App") as start):
            refused = call("mss_launch_app", profile="todo")
            self.assertEqual(refused["structuredContent"]["code"], "APP_EXISTS")
            start.assert_not_called()
        self.assertIs(router.apps[APP_ID], app)
        self.assertNotIn(APP_ID, router.closed_apps)
        self.assertEqual(app.peer.close_calls, 0)

    def test_ready_app_cannot_be_reclassified_as_cleanup(self):
        app, _ = self.app(healthy=True)
        app.state = "READY"
        with self.assertRaises(mss.ToolFailure) as error:
            app.reconcile_cleanup()
        self.assertEqual(error.exception.code, "APP_RUNNING")
        self.assertEqual(app.peer.close_calls, 0)

    def test_failure_of_one_app_does_not_close_or_mutate_neighbor(self):
        failed, _ = self.app()
        neighbor, _ = self.app("app_" + "f" * 32, healthy=True)
        neighbor.state = "READY"
        router, store, _ = self.owned_router(failed)
        router.apps[neighbor.app_id] = neighbor
        store.publish(neighbor.app_id, {"state": "READY"})
        failed.close()
        self.assertEqual(router.recheck_cleanup(failed.app_id)["state"], "FAILED_CLOSED")
        self.assertEqual(store.app(failed.app_id)["state"], "CLOSED")
        self.assertIs(router.apps[neighbor.app_id], neighbor)
        self.assertEqual(neighbor.state, "READY")
        self.assertEqual(store.app(neighbor.app_id)["state"], "READY")
        self.assertEqual(neighbor.peer.close_calls, 0)
        self.assertEqual(failed.peer.close_calls, 1)


class ArchivedCleanupTests(unittest.TestCase):
    def test_unreviewed_legacy_record_is_not_authorized_by_a_generic_old_source_copy(self):
        receipt=json.loads(self.receipt_path.read_bytes())
        receipt.pop('exit_proof')
        receipt.pop('launcher_script_sha256')
        receipt.update(status='FAIL',cleanup='GRACEFUL')
        self.receipt_path.write_text(json.dumps(receipt),encoding='utf-8')
        source=b'reviewed legacy helper fixture'
        path=self.repo/'proof/mss-cleanup-remediation/source-before/MSS_MCP/tools/Start-MakepadMcp.ps1'
        path.parent.mkdir(parents=True)
        path.write_bytes(source)
        with patch.object(mss,'LEGACY_LAUNCHER_SHA256',hashlib.sha256(source).hexdigest()), patch.object(mss,'process_identity') as query:
            result=self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(result['state'],'CLEANUP_PENDING')
        self.assertEqual(result['reason'],'LEGACY_LAUNCHER_PROVENANCE_NOT_VERIFIED')
        query.assert_not_called()
        # A cached terminal label must not bypass current receipt/provenance checks.
        result['state']='FAILED_CLOSED'
        (self.directory/'cleanup-reconciliation.json').write_text(json.dumps(result),encoding='utf-8')
        with patch.object(mss,'process_identity') as query:
            repeated=self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(repeated['state'],'CLEANUP_PENDING')
        query.assert_not_called()
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-archive-cleanup-")
        add_owned_directory_cleanup(self, fixture)
        self.repo = Path(fixture.name)
        self.directory = self.repo / "proof/mss-universal/connections" / ("e" * 32) / APP_ID
        receipt_dir = self.directory / "sessions" / ("fixture-" + SESSION)
        receipt_dir.mkdir(parents=True)
        profile = {"id": "fixture", "admission": "TRUSTED_DEVELOPMENT",
                   "working_directory": str(self.directory / "work"),
                   "session_root": str(self.directory / "sessions"),
                   "app_executable": str(self.directory / "app.exe"), "app_sha256": "a" * 64,
                   "remote_sha256": "b" * 64, "makepad_revision": "c" * 40}
        profile_bytes = json.dumps(profile).encode()
        (self.directory / "profile.json").write_bytes(profile_bytes)
        receipt = receipt_fixture(early_exit=True)
        receipt.update({"app_image_expected": profile["app_executable"],
                        "profile_sha256": hashlib.sha256(profile_bytes).hexdigest(),
                        "app_sha256": profile["app_sha256"], "remote_sha256": profile["remote_sha256"],
                        "makepad_revision_declared": profile["makepad_revision"],
                        "profile_id": "fixture", "session_id": SESSION})
        self.receipt_path = receipt_dir / "session.json"
        self.receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        self.closure_path = self.directory / "closure.json"
        self.closure_path.write_text(json.dumps({"app_id": APP_ID, "profile": "todo",
            "state": "CLEANUP_PENDING", "pid": None, "app_birth_utc": None}), encoding="utf-8")
        self.router = mss.Router.__new__(mss.Router)
        self.router.catalog = SimpleNamespace(repo=self.repo)
        self.router.apps, self.router.closed_apps, self.router.shared = {}, {}, None

    def test_legacy_archive_cannot_reuse_terminal_review_without_mcp_exit(self):
        receipt = json.loads(self.receipt_path.read_bytes())
        receipt.pop("exit_proof")
        receipt.pop("launcher_script_sha256")
        receipt.update(status="FAIL", cleanup="GRACEFUL", mcp_exit_code=None)
        receipt_bytes = mss.json_bytes(receipt)
        self.receipt_path.write_bytes(receipt_bytes)
        profile_bytes = (self.directory / "profile.json").read_bytes()
        closure_bytes = self.closure_path.read_bytes()
        evidence = {
            str(self.receipt_path.relative_to(self.directory)): hashlib.sha256(receipt_bytes).hexdigest(),
            "profile.json": hashlib.sha256(profile_bytes).hexdigest(),
            "closure.json": hashlib.sha256(closure_bytes).hexdigest(),
        }
        reviewed = (APP_ID, evidence[str(self.receipt_path.relative_to(self.directory))], evidence["profile.json"])
        source = self.repo / "proof/mss-cleanup-remediation/source-before/MSS_MCP/tools/Start-MakepadMcp.ps1"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"inert legacy launcher fixture")
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        latest = self.directory / "cleanup-reconciliation.json"
        old_review = mss.json_bytes({
            "state": "FAILED_CLOSED", "reason": "legacy_GRACEFUL_retained_handle_branch",
            "source_evidence": evidence,
        })
        latest.write_bytes(old_review)

        with (patch.object(mss, "REVIEWED_LEGACY_EXIT", {reviewed}),
              patch.object(mss, "LEGACY_LAUNCHER_SHA256", source_digest),
              patch.object(mss, "process_identity") as query):
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual((result["state"], result["reason"]), ("CLEANUP_PENDING", "OWNED_MCP_EXIT_UNCONFIRMED"))
        self.assertEqual(result["observation"], {"kind": "NOT_QUERIED", "no_process_action": True})
        self.assertEqual(result["legacy_source_sha256"], source_digest)
        query.assert_not_called()
        [previous] = self.directory.glob("cleanup-reconciliation-prior-*.json")
        self.assertEqual(previous.read_bytes(), old_review)
        self.assertEqual(json.loads(latest.read_bytes()), result)
        self.assertEqual(self.receipt_path.read_bytes(), receipt_bytes)
        self.assertEqual(self.closure_path.read_bytes(), closure_bytes)

    def test_invalid_app_id_is_refused_before_process_query(self):
        with patch.object(mss, "process_identity") as query:
            for value in ("unknown", "app_../outside", "app_" + "x" * 32):
                with self.subTest(value=value), self.assertRaises(mss.ToolFailure) as error:
                    self.router._reconcile_archived_cleanup(value, self.directory)
                self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
            query.assert_not_called()

    def test_missing_pid_and_proof_stays_pending_without_process_query(self):
        receipt = json.loads(self.receipt_path.read_bytes())
        receipt["app_pid"] = None
        receipt.pop("exit_proof")
        self.receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        with patch.object(mss, "process_identity") as query:
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            self.assertEqual(result["state"], "CLEANUP_PENDING")
            self.assertEqual(result["reason"], "MISSING_OWNED_PROCESS_EXIT_IDENTITY")
            query.assert_not_called()

    def test_oversized_launcher_receipt_refuses_archive_without_new_evidence(self):
        valid = self.receipt_path.read_bytes()
        self.receipt_path.write_bytes(valid + b" ")
        with (patch.object(mss, "MAX_LAUNCHER_RECEIPT_BYTES", len(valid)),
              patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query,
              self.assertRaises(mss.ToolFailure) as refused):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(refused.exception.code, "OWNERSHIP_UNVERIFIED")
        query.assert_not_called()
        self.assertEqual(self.receipt_path.read_bytes(), valid + b" ")
        self.assertEqual(list(self.directory.glob("cleanup-reconciliation*.json")), [])

    def test_archived_cleanup_limits_each_evidence_read(self):
        limit = 4096
        for source in ("profile.json", "closure.json", "launch-failure.json", "cleanup-reconciliation.json", "legacy"):
            with self.subTest(source=source):
                self.setUp()
                profile_path = self.directory / "profile.json"
                latest = self.directory / "cleanup-reconciliation.json"
                failure = self.directory / "launch-failure.json"
                legacy = self.repo / "proof/mss-cleanup-remediation/source-before/MSS_MCP/tools/Start-MakepadMcp.ps1"
                if source == "legacy":
                    legacy.parent.mkdir(parents=True)
                    legacy.write_bytes(b"reviewed inert source")
                    path = legacy
                else:
                    path = self.directory / source
                    if path == failure:
                        path.write_bytes(self.closure_path.read_bytes())
                    elif path == latest:
                        path.write_bytes(b'{"state":"CLEANUP_PENDING"}')
                oversized = path.read_bytes().ljust(limit, b" ") + b" "
                path.write_bytes(oversized)
                if path == profile_path:
                    receipt = json.loads(self.receipt_path.read_bytes())
                    receipt["profile_sha256"] = hashlib.sha256(oversized).hexdigest()
                    self.receipt_path.write_bytes(json.dumps(receipt).encode())
                reviewed = (APP_ID, hashlib.sha256(self.receipt_path.read_bytes()).hexdigest(),
                            hashlib.sha256(profile_path.read_bytes()).hexdigest())
                before = {item: item.read_bytes() for item in self.directory.rglob("*") if item.is_file()}
                read_sizes = []
                open_file = mss.hold_regular_read

                @contextmanager
                def observe_read(file, *args, **kwargs):
                    with open_file(file, *args, **kwargs) as stream:
                        if file != path:
                            yield stream
                            return

                        def read(size=-1):
                            read_sizes.append(size)
                            return stream.read(size)

                        yield SimpleNamespace(read=read)

                with (patch.object(mss, "MAX_ARCHIVED_CLEANUP_BYTES", limit, create=True),
                      patch.object(mss, "MAX_LAUNCH_PROFILE_BYTES", limit, create=True),
                      patch.object(mss, "REVIEWED_LEGACY_EXIT", {reviewed}),
                      patch.object(mss, "LEGACY_LAUNCHER_SHA256", hashlib.sha256(oversized).hexdigest()),
                      patch.object(mss, "hold_regular_read", observe_read),
                      patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query,
                      self.assertRaises(mss.ToolFailure) as refused):
                    self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                self.assertEqual(refused.exception.code, "OWNERSHIP_UNVERIFIED")
                self.assertEqual(read_sizes, [limit + 1])
                query.assert_not_called()
                self.assertEqual(path.read_bytes(), oversized)
                self.assertEqual({item: item.read_bytes() for item in self.directory.rglob("*") if item.is_file()}, before)

    def test_archived_cleanup_rejects_evidence_opened_at_a_different_path(self):
        source = self.closure_path
        alternate = self.repo / "another-closure.json"
        original = source.read_bytes()
        alternate.write_bytes(original)
        open_path, open_regular = Path.open, mss.hold_regular_read
        redirected = []

        def redirect(expected):
            if expected == source:
                redirected.append(alternate)
                return alternate
            return expected

        def legacy_open(expected, *args, **kwargs):
            return open_path(redirect(expected), *args, **kwargs)

        def pinned_open(expected, **kwargs):
            return open_regular(redirect(expected), **kwargs)

        with (patch.object(Path, "open", legacy_open),
              patch.object(mss, "hold_regular_read", pinned_open),
              patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query,
              self.assertRaises(mss.ToolFailure) as refused):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)

        self.assertEqual(redirected, [alternate])
        self.assertEqual(refused.exception.code, "OWNERSHIP_UNVERIFIED")
        query.assert_not_called()
        self.assertEqual(list(self.directory.glob("cleanup-reconciliation*")), [])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(alternate.read_bytes(), original)

    def test_archived_cleanup_accepts_exact_limit_and_preserves_prior_bytes(self):
        limit = 4096
        latest = self.directory / "cleanup-reconciliation.json"
        original = b'{ "state": "CLEANUP_PENDING" }'.ljust(limit, b" ")
        latest.write_bytes(original)
        with (patch.object(mss, "MAX_ARCHIVED_CLEANUP_BYTES", limit, create=True),
              patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query):
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            repeated = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(result["state"], "FAILED_CLOSED")
        self.assertTrue(repeated["already_reconciled"])
        self.assertEqual(query.call_count, 1)
        backup, = self.directory.glob("cleanup-reconciliation-prior-*.json")
        self.assertEqual(backup.read_bytes(), original)

    def test_archived_cleanup_refuses_latest_changed_during_observation(self):
        limit = 4096
        for change in ("appeared", "changed", "disappeared", "oversized"):
            with self.subTest(change=change):
                self.setUp()
                latest = self.directory / "cleanup-reconciliation.json"
                before = b'{ "state": "CLEANUP_PENDING" }'
                after = before + b" "
                if change != "appeared":
                    latest.write_bytes(before)
                if change == "oversized":
                    after = after.ljust(limit + 1, b" ")

                def replace_during_observation(_pid):
                    if change == "disappeared":
                        latest.unlink()
                    else:
                        latest.write_bytes(after)
                    raise OSError(87, "PID absent")

                with (patch.object(mss, "MAX_ARCHIVED_CLEANUP_BYTES", limit, create=True),
                      patch.object(mss, "process_identity", side_effect=replace_during_observation) as query,
                      self.assertRaises(mss.ToolFailure) as refused):
                    self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                self.assertEqual(refused.exception.code, "OWNERSHIP_UNVERIFIED")
                query.assert_called_once_with(1734)
                if change == "disappeared":
                    self.assertFalse(latest.exists())
                else:
                    self.assertEqual(latest.read_bytes(), after)
                self.assertEqual(list(self.directory.glob("cleanup-reconciliation-*")), [])

    def test_archived_cleanup_refuses_oversized_generated_review(self):
        limit = 4096
        metadata = json.loads(self.closure_path.read_bytes())
        metadata["profile"] = "x" * (limit - len(self.closure_path.read_bytes()))
        self.closure_path.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertLessEqual(self.closure_path.stat().st_size, limit)
        with (patch.object(mss, "MAX_ARCHIVED_CLEANUP_BYTES", limit, create=True),
              patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")),
              self.assertRaises(mss.ToolFailure) as refused):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(refused.exception.code, "OWNERSHIP_UNVERIFIED")
        self.assertEqual(list(self.directory.glob("cleanup-reconciliation*")), [])

    def test_terminal_archive_recheck_is_idempotent_and_preserves_originals(self):
        originals = {p: p.read_bytes() for p in (self.receipt_path, self.closure_path, self.directory / "profile.json")}
        with patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query:
            first = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            self.assertEqual(first["state"], "FAILED_CLOSED")
            self.assertEqual(query.call_count, 1)
            evidence_count = len(list(self.directory.glob("cleanup-reconciliation-*.json")))
            second = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            self.assertTrue(second["already_reconciled"])
            self.assertEqual(query.call_count, 1)
            self.assertEqual(len(list(self.directory.glob("cleanup-reconciliation-*.json"))), evidence_count)
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)

    def test_repeated_pending_archive_observation_keeps_same_evidence(self):
        sources = (self.receipt_path, self.closure_path, self.directory / "profile.json")
        originals = {path: path.read_bytes() for path in sources}

        def review_files():
            return {path.name: path.read_bytes() for path in self.directory.glob("cleanup-reconciliation*.json")}

        with (patch.object(mss, "process_identity", side_effect=OSError(5, "access denied")) as query,
              patch.object(mss.subprocess, "Popen") as launch):
            first = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            retained = review_files()
            repeated = [self.router._reconcile_archived_cleanup(APP_ID, self.directory) for _ in range(32)]
        self.assertEqual(first["state"], "CLEANUP_PENDING")
        self.assertEqual(first["observation"], {"kind": "QUERY_UNAVAILABLE", "error_code": 5, "no_process_action": True})
        self.assertEqual(query.call_count, 33)
        launch.assert_not_called()
        self.assertEqual(len(retained), 2)
        self.assertEqual(len(review_files()), len(retained))
        self.assertEqual(review_files(), retained)
        self.assertEqual(repeated, [first] * 32)
        self.assertEqual({path: path.read_bytes() for path in sources}, originals)

    def test_changed_archive_observation_or_source_appends_review(self):
        latest = self.directory / "cleanup-reconciliation.json"

        def check(query_error):
            with patch.object(mss, "process_identity", side_effect=query_error) as query:
                record = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                query.assert_called_once_with(1734)
            return record

        first = check(OSError(5, "access denied"))
        first_bytes = latest.read_bytes()
        original_review, = self.directory.glob("cleanup-reconciliation-*.json")
        changed = check(OSError(6, "invalid handle"))
        self.assertEqual(first["reason"], changed["reason"])
        self.assertEqual(changed["observation"]["error_code"], 6)
        changed_bytes = latest.read_bytes()

        self.closure_path.write_bytes(self.closure_path.read_bytes() + b" ")
        changed_source = check(OSError(6, "invalid handle"))
        self.assertEqual(changed_source["observation"], changed["observation"])
        self.assertNotEqual(changed_source["source_evidence"], changed["source_evidence"])
        changed_source_bytes = latest.read_bytes()

        terminal = check(OSError(87, "PID absent"))
        self.assertEqual(terminal["state"], "FAILED_CLOSED")
        self.assertEqual(terminal["observation"]["kind"], "PID_ABSENT_BOUND_EXIT_RECEIPT_REQUIRED")
        self.assertEqual(original_review.read_bytes(), first_bytes)
        backups = list(self.directory.glob("cleanup-reconciliation-prior-*.json"))
        self.assertEqual(len(backups), 3)
        self.assertEqual({path.read_bytes() for path in backups},
                         {first_bytes, changed_bytes, changed_source_bytes})
        self.assertEqual(len(list(self.directory.glob("cleanup-reconciliation*.json"))), 8)

    def test_unpublished_archive_review_does_not_suppress_next_observation(self):
        latest = self.directory / "cleanup-reconciliation.json"
        with patch.object(mss, "process_identity", side_effect=OSError(5, "access denied")):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        published = latest.read_bytes()
        historic_stage = self.directory / "cleanup-reconciliation-prior-attempt.tmp"
        historic_stage.write_bytes(b"earlier scratch evidence")
        refusal = OSError(5, "fixture publication failed")

        with (patch.object(mss, "process_identity", side_effect=OSError(6, "invalid handle")),
              patch.object(mss.os, "replace", side_effect=refusal) as publish,
              self.assertRaises(OSError) as unpublished):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertIs(unpublished.exception, refusal)
        publish.assert_called_once()
        stage, target = publish.call_args.args
        self.assertEqual(target, latest)
        self.assertFalse(stage.exists())
        self.assertEqual(list(self.directory.glob("cleanup-reconciliation-*.tmp")), [historic_stage])
        self.assertEqual(historic_stage.read_bytes(), b"earlier scratch evidence")
        self.assertEqual(latest.read_bytes(), published)
        review_paths = list(self.directory.glob("cleanup-reconciliation-*.json"))
        self.assertEqual(len(review_paths), 3)
        retained = {path: path.read_bytes() for path in review_paths}
        self.assertIn(6, {json.loads(data)["observation"]["error_code"] for data in retained.values()})

        with patch.object(mss, "process_identity", side_effect=OSError(6, "invalid handle")) as query:
            confirmed = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            repeated = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(query.call_count, 2)
        self.assertEqual(confirmed["observation"]["error_code"], 6)
        self.assertEqual(confirmed, repeated)
        self.assertEqual(json.loads(latest.read_bytes()), confirmed)
        self.assertEqual({path: path.read_bytes() for path in review_paths}, retained)
        self.assertEqual(len(list(self.directory.glob("cleanup-reconciliation-*.json"))), 5)

    def test_archive_staging_collision_preserves_existing_leaf(self):
        existing = self.directory / "cleanup-reconciliation-fixture.tmp"
        existing.write_bytes(b"existing stage")
        replacements = [SimpleNamespace(hex="review"), SimpleNamespace(hex="fixture")]
        with (patch.object(mss, "process_identity", side_effect=OSError(5, "access denied")),
              patch.object(mss, "uuid4", side_effect=replacements),
              patch.object(mss.os, "replace") as publish,
              self.assertRaises(FileExistsError)):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        publish.assert_not_called()
        self.assertEqual(existing.read_bytes(), b"existing stage")
        self.assertFalse((self.directory / "cleanup-reconciliation.json").exists())
        self.assertTrue((self.directory / "cleanup-reconciliation-review.json").is_file())

    def test_archive_stage_removal_failure_preserves_publication_error(self):
        refusal = OSError(5, "fixture publication failed")
        with (patch.object(mss, "process_identity", side_effect=OSError(5, "access denied")),
              patch.object(mss.os, "replace", side_effect=refusal) as publish,
              patch.object(Path, "unlink", autospec=True, side_effect=PermissionError(13, "fixture locked")) as remove,
              self.assertRaises(OSError) as unpublished):
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertIs(unpublished.exception, refusal)
        publish.assert_called_once()
        stage, latest = publish.call_args.args
        remove.assert_called_once_with(stage, missing_ok=True)
        self.assertIn("Could not remove the current cleanup review staging file.", refusal.__notes__)
        self.assertFalse(latest.exists())
        immutable, = self.directory.glob("cleanup-reconciliation-*.json")
        self.assertEqual(stage.read_bytes(), immutable.read_bytes())

    def test_current_original_process_contradicts_exit_receipt_and_is_not_signalled(self):
        with patch.object(mss, "process_identity", return_value={"birth": BIRTH_TICKS}) as query, \
                patch.object(mss.subprocess, "Popen") as launch:
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            self.assertEqual(result["state"], "CLEANUP_PENDING")
            self.assertEqual(result["observation"]["kind"], "ORIGINAL_PROCESS_STILL_LIVE")
            query.assert_called_once_with(1734)
            launch.assert_not_called()

    def test_reused_pid_is_not_authority_over_replacement(self):
        with patch.object(mss, "process_identity", return_value={"birth": BIRTH_TICKS + 1}) as query, \
                patch.object(mss.subprocess, "Popen") as launch:
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
            self.assertEqual(result["state"], "FAILED_CLOSED")
            self.assertEqual(result["observation"]["kind"], "PID_REUSED_NO_AUTHORITY_OVER_REPLACEMENT")
            query.assert_called_once_with(1734)
            launch.assert_not_called()

    def test_access_denied_is_unknown_not_pid_absence(self):
        with patch.object(mss, "process_identity", side_effect=OSError(5, "access denied")):
            result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(result["state"], "CLEANUP_PENDING")
        self.assertEqual(result["reason"], "CURRENT_IDENTITY_QUERY_UNAVAILABLE")

    def test_archived_cleanup_preserves_independent_router_cleanup_blockers(self):
        closure = json.loads(self.closure_path.read_bytes())
        failure_path = self.directory / "launch-failure.json"
        for reason in ("AUXILIARY_EXIT_UNCONFIRMED", "RESOURCE_RELEASE_UNCONFIRMED",
                       "FIXTURE_LIFECYCLE_EVIDENCE_NOT_WRITTEN"):
            for pending_path in (self.closure_path, failure_path):
                with self.subTest(reason=reason, record=pending_path.name):
                    self.closure_path.write_bytes(mss.json_bytes(closure))
                    failure_path.write_bytes(mss.json_bytes(closure))
                    pending_path.write_bytes(mss.json_bytes(closure | {"cleanup_reason": reason}))
                    sources = (self.receipt_path, self.closure_path, failure_path)
                    originals = {path: path.read_bytes() for path in sources}
                    with patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query:
                        result = self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                    self.assertEqual((result["state"], result["reason"]), ("CLEANUP_PENDING", reason))
                    self.assertEqual(result["observation"]["kind"], "NOT_QUERIED")
                    self.assertTrue(result["observation"]["no_process_action"])
                    query.assert_not_called()
                    self.assertEqual({path: path.read_bytes() for path in sources}, originals)

    def test_archived_cleanup_refuses_conflicting_or_malformed_second_router_record(self):
        closure = json.loads(self.closure_path.read_bytes())
        failure_path = self.directory / "launch-failure.json"
        failure_path.write_bytes(mss.json_bytes(closure))
        invalid = (
            b"{",
            mss.json_bytes([]),
            mss.json_bytes(closure | {"state": []}),
            mss.json_bytes(closure | {"app_id": "app_" + "0" * 32}),
            mss.json_bytes(closure | {"pid": 9999}),
            mss.json_bytes(closure | {"pid": 1734.0}),
            mss.json_bytes(closure | {"app_birth_utc": "2020-01-01T00:00:00Z"}),
            mss.json_bytes(closure | {"app_sha256": "0" * 64}),
            mss.json_bytes(closure | {"launcher_receipt": str(self.directory / "unrelated.json")}),
            mss.json_bytes(closure | {"launcher_exit_code": 0}),
        )
        for written in invalid:
            with self.subTest(metadata=written):
                self.closure_path.write_bytes(written)
                with patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query:
                    with self.assertRaises(mss.ToolFailure) as error:
                        self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                self.assertEqual(error.exception.code, "OWNERSHIP_UNVERIFIED")
                query.assert_not_called()
        self.assertFalse((self.directory / "cleanup-reconciliation.json").exists())

    def test_archive_refuses_duplicate_launcher_and_router_evidence_before_query(self):
        for path, prefix in ((self.receipt_path, b'{"status":"READY",'),
                             (self.closure_path, b'{"state":"READY",')):
            with self.subTest(file=path.name):
                valid = path.read_bytes()
                duplicate = prefix + valid[1:]
                path.write_bytes(duplicate)
                try:
                    with (patch.object(mss, "process_identity", side_effect=OSError(87, "PID absent")) as query,
                          self.assertRaises(mss.ToolFailure) as refusal):
                        self.router._reconcile_archived_cleanup(APP_ID, self.directory)
                    self.assertEqual(refusal.exception.code, "OWNERSHIP_UNVERIFIED")
                    query.assert_not_called()
                    self.assertEqual(path.read_bytes(), duplicate)
                    self.assertFalse((self.directory / "cleanup-reconciliation.json").exists())
                finally:
                    path.write_bytes(valid)

    def test_conflicting_archived_pid_refused_before_current_process_query(self):
        metadata = json.loads(self.closure_path.read_bytes())
        metadata["pid"] = 9999
        self.closure_path.write_text(json.dumps(metadata), encoding="utf-8")
        with patch.object(mss, "process_identity") as query, self.assertRaises(mss.ToolFailure) as error:
            self.router._reconcile_archived_cleanup(APP_ID, self.directory)
        self.assertEqual(error.exception.code, "OWNERSHIP_UNVERIFIED")
        query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
