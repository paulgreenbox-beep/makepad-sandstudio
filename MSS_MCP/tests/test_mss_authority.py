"""Policy checks without live processes, archived user data, or GUI transport."""

from io import StringIO
from pathlib import Path
import sqlite3
from time import monotonic, time
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import mss_universal as mss
from mss_shared import SharedError, Store


APP_ID = "app_" + "a" * 32


class RouterAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.router = mss.Router.__new__(mss.Router)
        self.router.catalog = SimpleNamespace(repo=Path("synthetic-fixture"))
        self.router.apps = {}
        self.router.closed_apps = {}
        self.router.shared = None

    def test_live_routes_require_coordination_before_dispatch(self):
        self.router.initialized = True
        app = mss.App("fixture", APP_ID, self.router.catalog.repo)
        app.state = "READY"
        app.call = Mock(return_value=mss.result_json({"synthetic": True}))
        app.read_call = Mock(return_value=mss.result_json({"synthetic": True}))
        self.router.apps[APP_ID] = app
        for name, arguments in (
            ("mss_status", {"app_id": APP_ID}),
            ("mss_ui_act", {"app_id": APP_ID, "w": "1:0", "node": "node", "action": "focus"}),
        ):
            with self.subTest(name=name):
                response = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": name, "arguments": arguments,
                }})["result"]
                self.assertEqual(
                    (response["isError"], response["structuredContent"].get("code"),
                     app.call.call_count, app.read_call.call_count),
                    (True, "COORDINATION_UNAVAILABLE", 0, 0),
                )

    def test_catalog_error_still_returns_json_rpc_without_stderr(self):
        self.router.initialized = True
        self.router.catalog.apps = Mock(side_effect=OSError("fixture private path"))
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mss_list_apps", "arguments": {},
        }}
        with (patch.object(sys, "stderr", None),
              patch.object(sys, "stdout", new_callable=StringIO) as stdout):
            response = self.router.handle(request)
            ping = self.router.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(response["id"], 1)
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"]["code"], "MSS_ERROR")
        self.assertNotIn("private path", str(response))
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_terminal_and_local_routes_work_without_coordination(self):
        app = mss.App("fixture", APP_ID, self.router.catalog.repo)
        app.state = "FAILED_CLOSED"
        self.router.closed_apps[APP_ID] = app.record()
        for name in ("mss_status", "mss_close_app"):
            with self.subTest(name=name):
                result = self.router.run_tool(name, {"app_id": APP_ID})["structuredContent"]
                self.assertEqual(result["app_id"], APP_ID)
                self.assertEqual(result["state"], "FAILED_CLOSED")
                self.assertTrue(result["already_closed"])
        found = self.router.run_tool("mss_find_app", {"app_id": APP_ID})["structuredContent"]["apps"]
        self.assertEqual(found, [app.record()])
        self.assertIsNone(self.router.shared)


    def test_cleanup_denies_unknown_id_without_opening_archive(self):
        with patch.object(mss, "local_path", side_effect=AssertionError("Archive access is forbidden")) as open_path:
            with self.assertRaises(mss.ToolFailure) as refused:
                self.router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})
        self.assertEqual(refused.exception.code, "UNKNOWN_APP")
        open_path.assert_not_called()

    def test_cleanup_denies_attached_app_before_reconciliation(self):
        reconcile = Mock(side_effect=AssertionError("Receipt access is forbidden"))
        self.router.apps[APP_ID] = SimpleNamespace(state="READY", participant=True, reconcile_cleanup=reconcile)
        with self.assertRaises(mss.ToolFailure) as refused:
            self.router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})
        self.assertEqual(refused.exception.code, "OWNER_REQUIRED")
        reconcile.assert_not_called()

    def test_writer_transfer_requires_ownership_of_both_endpoints_before_dispatch(self):
        for shared_endpoint in ("source", "target"):
            with self.subTest(shared_endpoint=shared_endpoint):
                source, target = (
                    SimpleNamespace(app_id="app_" + role, state="READY", participant=role == shared_endpoint,
                                    ensure_ready=Mock(side_effect=AssertionError("Readiness probing is forbidden")))
                    for role in ("source", "target")
                )
                self.router.apps = {app.app_id: app for app in (source, target)}
                with self.assertRaises(mss.ToolFailure) as refused:
                    self.router.run_tool("mss_transfer_fragment", {
                        "source_app_id": source.app_id, "target_app_id": target.app_id,
                        "format": "writer-rich-text",
                    })
                self.assertEqual(refused.exception.code, "OWNER_REQUIRED")
                source.ensure_ready.assert_not_called()
                target.ensure_ready.assert_not_called()

    def test_cleanup_reuses_only_owned_terminal_result_without_new_reconciliation(self):
        reconcile = Mock(return_value={"app_id": APP_ID, "state": "FAILED_CLOSED"})
        app = mss.App("fixture", APP_ID, self.router.catalog.repo)
        app.state = "CLEANUP_PENDING"
        app.startup_failed = True
        app.reconcile_cleanup = reconcile
        self.router.apps[APP_ID] = app
        first = self.router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})["structuredContent"]
        second = self.router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})["structuredContent"]
        self.assertEqual(first["state"], "FAILED_CLOSED")
        self.assertEqual(first["cleanup_publication"], "VERIFIED")
        self.assertTrue(second["already_reconciled"])
        self.assertEqual(second["cleanup_publication"], "VERIFIED")
        reconcile.assert_called_once_with()


class StoreAuthorityTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-authority-")
        self.addCleanup(fixture.cleanup)
        self.path = Path(fixture.name) / "coordination.sqlite3"
        self.owner = self.store(1, 1)
        self.member = self.store(2, 1)

    def store(self, identity, session):
        return Store(self.path, str(identity), {"pid": identity, "birth": identity, "windows_session": session},
                     lambda identity: True)

    def test_discovery_only_sweeps_and_returns_own_or_visible_shared_entries(self):
        remote = self.store(3, 2)
        self.owner.publish("app_private", {})
        self.owner.publish("app_shared", {})
        self.owner.share("app_shared", "read")
        self.member.publish("app_own", {})
        remote.publish("app_other_session", {})
        remote.share("app_other_session", "control")
        with patch.object(self.member, "_sweep", wraps=self.member._sweep) as sweep:
            rows = self.member.list_instances()
        self.assertEqual([row["app_id"] for row in rows], ["app_own", "app_shared"])
        self.assertEqual([call.args[1] for call in sweep.call_args_list], ["app_own", "app_shared"])

    def test_owned_terminal_recheck_recovers_coordination_fault_before_or_after_commit(self):
        for commit_first in (False, True):
            with self.subTest(commit_first=commit_first):
                app_id = "app_" + ("b" if commit_first else "c") * 32
                self.owner.publish(app_id, {"state": "CLEANUP_PENDING"})
                router = mss.Router.__new__(mss.Router)
                router.initialized, router.shared = True, self.owner
                app = mss.App("fixture", app_id, self.path.parent)
                app.state = "FAILED_CLOSED"
                router.apps, router.closed_apps = {app_id: app}, {}

                def recheck():
                    return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "mss_recheck_cleanup", "arguments": {"app_id": app_id},
                    }})["result"]

                publish = self.owner.update_state
                expected_state = "CLOSED" if commit_first else "CLEANUP_PENDING"

                def publish_and_interrupt(app_id, state):
                    if commit_first:
                        publish(app_id, state)
                    raise sqlite3.OperationalError("synthetic missing update result")

                with patch.object(app, "close") as close, patch.object(app, "receipt") as read_receipt:
                    with patch.object(self.owner, "update_state", side_effect=publish_and_interrupt):
                        first = recheck()
                    self.assertFalse(first["isError"], first)
                    pending = first["structuredContent"]
                    self.assertEqual((pending["code"], pending["state"], pending["cleanup_publication"]),
                                     ("COORDINATION_UNAVAILABLE", "CLEANUP_PENDING", "NOT_VERIFIED"))
                    self.assertEqual(app.state, "FAILED_CLOSED")
                    self.assertEqual(self.owner.app(app_id)["state"], expected_state)
                    self.assertIs(router.apps.get(app_id), app)
                    self.assertNotIn(app_id, router.closed_apps)
                    with patch.object(self.owner, "update_state", wraps=publish) as publish_again:
                        second = recheck()
                        self.assertFalse(second["isError"], second)
                        self.assertEqual(second["structuredContent"]["state"], "FAILED_CLOSED")
                        self.assertEqual(second["structuredContent"]["cleanup_publication"], "VERIFIED")
                        self.assertNotIn(app_id, router.apps)
                        self.assertEqual(self.owner.app(app_id)["state"], "CLOSED")
                        third = recheck()
                        self.assertTrue(third["structuredContent"]["already_reconciled"])
                        self.assertEqual(publish_again.call_count, int(not commit_first))
                    close.assert_not_called()
                    read_receipt.assert_not_called()

    def test_cleanup_requires_row_for_previously_published_app(self):
        router = mss.Router.__new__(mss.Router)
        router.shared = self.owner
        app = mss.App("fixture", APP_ID, self.path.parent)
        app.state = "FAILED_CLOSED"
        router.apps, router.closed_apps = {APP_ID: app}, {}
        with patch.object(self.owner, "update_state") as update:
            pending = router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})["structuredContent"]
        update.assert_not_called()
        self.assertEqual((pending["state"], pending["cleanup_publication"]),
                         ("CLEANUP_PENDING", "NOT_VERIFIED"))
        self.assertEqual(app.state, "FAILED_CLOSED")
        self.assertIs(router.apps[APP_ID], app)
        self.assertNotIn(APP_ID, router.closed_apps)


    def test_owned_launch_that_never_published_can_still_recheck_cleanup(self):
        router = mss.Router.__new__(mss.Router)
        router.shared = self.owner
        app = mss.App("fixture", APP_ID, self.path.parent)
        app.state = "FAILED_CLOSED"
        app.startup_failed = True
        router.apps, router.closed_apps = {APP_ID: app}, {}
        result = router.run_tool("mss_recheck_cleanup", {"app_id": APP_ID})
        self.assertEqual(result["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertNotIn(APP_ID, router.apps)
        self.assertIn(APP_ID, router.closed_apps)

    def test_control_attachment_cannot_enqueue_writer_transfer(self):
        self.owner.publish("app_target", {})
        self.owner.share("app_target", "control")
        self.member.attach("app_target")
        with self.assertRaises(SharedError) as refused:
            self.member.enqueue("app_target", "mss_transfer_fragment")
        self.assertEqual(refused.exception.code, "OWNER_REQUIRED")
        self.assertEqual(self.owner.operations("app_target"), [])


    def test_find_app_refuses_revoked_attachment_before_reading_its_metadata(self):
        self.owner.publish(APP_ID, {})
        self.owner.share(APP_ID, "read")
        self.member.attach(APP_ID)
        router = mss.Router.__new__(mss.Router)
        router.shared = self.member
        router.closed_apps = {}
        record = Mock(return_value={"app_id": APP_ID})
        router.apps = {APP_ID: SimpleNamespace(app_id=APP_ID, state="READY", profile="fixture", participant=True, record=record)}
        visible = router.run_tool("mss_find_app", {"app_id": APP_ID})["structuredContent"]
        self.assertEqual(visible["apps"], [{"app_id": APP_ID, "state": "READY"}])
        self.owner.share(APP_ID, "private")
        record.reset_mock(side_effect=True)
        record.side_effect = AssertionError("Revoked metadata must not be materialized")
        with self.assertRaises(SharedError) as refused:
            router.run_tool("mss_find_app", {"app_id": APP_ID})
        self.assertEqual(refused.exception.code, "NOT_ATTACHED")
        listing = router.run_tool("mss_find_app", {})["structuredContent"]
        self.assertEqual(listing["apps"], [])
        record.assert_not_called()

    def test_retiring_connection_does_not_sweep_unrelated_private_app(self):
        self.member.publish("app_own", {})
        self.owner.publish("app_private", {})
        self.owner.publish("app_shared", {})
        self.owner.share("app_shared", "control")
        self.member.attach("app_shared")
        queued = self.member.enqueue("app_shared", "mss_ui_act")
        with patch.object(self.member, "_sweep", wraps=self.member._sweep) as sweep:
            self.member.retire_connection()
        self.assertEqual({call.args[1] for call in sweep.call_args_list}, {"app_own", "app_shared"})
        self.assertEqual(self.owner.operation("app_shared", queued["operation_id"])["state"], "CANCELLED")

    def test_legacy_queued_writer_ticket_is_cancelled_without_dispatching(self):
        self.owner.publish("app_target", {})
        self.owner.share("app_target", "control")
        self.member.attach("app_target")
        with self.member._transaction() as db:
            db.execute("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,queued_at,deadline,effect) "
                       "VALUES(?,?,?,?,'QUEUED',?,?,'NOT_VERIFIED')",
                       ("op_fixture", "app_target", self.member.connection_id, "mss_transfer_fragment",
                        time(), monotonic() + 60))
        result = self.member.wait_turn("op_fixture")
        self.assertEqual((result["state"], result["code"]), ("CANCELLED", "OWNER_REQUIRED"))
        self.assertIsNone(result["started_at"])
