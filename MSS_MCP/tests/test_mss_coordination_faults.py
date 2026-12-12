"""SQLite fault regressions against the production store and router, with no guests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, RLock
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from mss_test_fixtures import add_owned_directory_cleanup
from mss_shared import SharedError, Store
from mss_universal import OPERATION_CONTROL_SQLITE_TIMEOUT, Router, result_json


class CoordinationFaultTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-coordination-")
        add_owned_directory_cleanup(self, fixture)
        self.path = Path(fixture.name) / "control.sqlite3"
        self.owner = Store(self.path, "owner", self.identity(1), lambda _: True)
        self.member = Store(self.path, "member", self.identity(2), lambda _: True)
        for app_id, pid in (("app_a", 81), ("app_b", 82)):
            self.owner.publish(app_id, {"profile": "todo", "state": "READY", "pid": pid,
                                       "app_sha256": "a" * 64, "directory": str(self.path.parent)})
        self.owner.share("app_a", "control")
        self.member.attach("app_a")
        self.router = Router.__new__(Router)
        self.router.shared = self.owner
        self.router.operation_recovery_lock = RLock()
        self.router.pending_operation_recovery = {}
        self.router.pending_close_admissions = {}
        self.router.initialized = True
        self.app = SimpleNamespace(app_id="app_a", state="READY")
        self.dispatches = 0
        self.router.run_tool = lambda name, args: self.router.queued(self.app, name, args, self.dispatch)

    @staticmethod
    def identity(pid):
        return {"pid": pid, "birth": pid + 20, "windows_session": 1}

    def dispatch(self):
        self.dispatches += 1
        return result_json({"code": "DISPATCHED", "effect": "NOT_VERIFIED"})

    def request(self):
        return self.router.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                   "params": {"name": "mss_ui_type", "arguments": {}}})["result"]

    def test_sqlite_refusal_before_admission_has_rpc_response_and_no_dispatch(self):
        transaction = self.owner._transaction
        with (closing(sqlite3.connect(self.path, isolation_level=None)) as writer,
              patch.object(self.owner, "_transaction", side_effect=lambda timeout=5: transaction(min(timeout, 0.05)))):
            writer.execute("BEGIN IMMEDIATE")
            result = self.request()
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
        self.assertEqual(result["structuredContent"]["effect"], "NOT_DISPATCHED")
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(self.owner.operations("app_a"), [])

    def test_lost_admission_reply_cancels_only_its_committed_ticket(self):
        next_ticket = self.member.enqueue("app_a", "mss_ui_type")
        transaction = self.owner._transaction
        admitted = []

        @contextmanager
        def lose_reply(timeout=5):
            with transaction(timeout) as db:
                yield db
                if not admitted:
                    admitted.append(db.execute(
                        "SELECT operation_id FROM operations WHERE connection_id='owner'").fetchone()[0])
            if not lost[0]:
                lost[0] = True
                raise sqlite3.OperationalError("admission reply lost after commit")

        lost = [False]
        with (patch.object(self.owner, "_transaction", side_effect=lose_reply),
              patch.object(self.owner, "wait_turn", wraps=self.owner.wait_turn) as wait_turn):
            fields = self.request()["structuredContent"]
        wait_turn.assert_not_called()
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        self.assertEqual(self.dispatches, 0)
        rows = self.owner.operations("app_a")
        self.assertEqual([(row["operation_id"], row["state"]) for row in rows],
                         [(next_ticket["operation_id"], "QUEUED"), (admitted[0], "CANCELLED")])
        self.assertEqual(fields["operation_id"], admitted[0])
        self.assertEqual(fields["operation_state"], "CANCELLED")
        self.assertEqual(fields["operation_sequence"], rows[1]["sequence"])
        self.assertEqual(rows[1]["effect"], "NOT_APPLIED")
        self.assertEqual(self.member.wait_turn(next_ticket["operation_id"])["state"], "RUNNING")
        following = self.owner.enqueue("app_a", "mss_ui_type")
        self.member.finish(next_ticket["operation_id"], "DISPATCHED")
        self.assertEqual(self.owner.wait_turn(following["operation_id"])["state"], "RUNNING")

    def test_uncommitted_admission_is_not_reinserted(self):
        transaction = self.owner._transaction
        attempted = []

        @contextmanager
        def rollback_admission(timeout=5):
            with transaction(timeout) as db:
                yield db
                if not attempted:
                    attempted.append(db.execute("SELECT operation_id FROM operations").fetchone()[0])
                    raise sqlite3.OperationalError("fixture rollback before admission commit")

        with (patch.object(self.owner, "_transaction", side_effect=rollback_admission),
              patch.object(self.owner, "enqueue", wraps=self.owner.enqueue) as enqueue):
            fields = self.request()["structuredContent"]
        enqueue.assert_called_once()
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        self.assertEqual(self.dispatches, 0)
        self.assertNotEqual(fields.get("operation_state"), "CANCELLED")
        self.assertEqual(self.owner.operations("app_a"), [])

    def test_lost_admission_reply_with_busy_recovery_remains_unconfirmed(self):
        transaction = self.owner._transaction
        timeouts = []
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            @contextmanager
            def lose_reply_and_lock(timeout=5):
                timeouts.append(timeout)
                with transaction(min(timeout, 0.03)) as db:
                    yield db
                if len(timeouts) == 1:
                    writer.execute("BEGIN IMMEDIATE")
                    raise sqlite3.OperationalError("fixture reply lost before a concurrent writer")

            with (patch.object(self.owner, "_transaction", side_effect=lose_reply_and_lock),
                  patch.object(self.owner, "enqueue", wraps=self.owner.enqueue) as enqueue):
                fields = self.request()["structuredContent"]
            enqueue.assert_called_once()
            writer.rollback()
        self.assertEqual(timeouts, [5, 0.25])
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(fields["operation_state"], "NOT_VERIFIED")
        self.assertNotIn("operation_sequence", fields)
        stored = self.owner.operation("app_a", fields["operation_id"])
        self.assertEqual((stored["state"], stored["effect"]), ("QUEUED", "NOT_VERIFIED"))
        with patch("mss_shared.monotonic", return_value=stored["deadline"] + 1):
            self.assertEqual(self.owner.operation("app_a", fields["operation_id"])["code"], "DEADLINE_EXPIRED")
        following = self.owner.enqueue("app_a", "mss_ui_type")
        self.assertEqual(self.owner.wait_turn(following["operation_id"])["state"], "RUNNING")

    def test_admission_recovery_does_not_change_mismatched_or_running_tickets(self):
        pending = self.member.enqueue("app_a", "mss_ui_type")
        operation_id = pending["operation_id"]
        self.assertIsNone(self.owner._cancel_unconfirmed_admission(operation_id, "app_a", "mss_ui_type"))
        self.assertIsNone(self.member._cancel_unconfirmed_admission(operation_id, "app_b", "mss_ui_type"))
        self.assertIsNone(self.member._cancel_unconfirmed_admission(operation_id, "app_a", "mss_ui_act"))
        self.assertEqual(self.owner.operation("app_a", operation_id), pending)
        running = self.member.wait_turn(operation_id)
        self.assertIsNone(self.member._cancel_unconfirmed_admission(operation_id, "app_a", "mss_ui_type"))
        self.assertEqual(self.owner.operation("app_a", operation_id), running)
        finished = self.member.finish(operation_id, "DISPATCHED")
        self.assertIsNone(self.member._cancel_unconfirmed_admission(operation_id, "app_a", "mss_ui_type"))
        self.assertEqual(self.owner.operation("app_a", operation_id), finished)

    def test_error_after_running_but_before_dispatch_cancels_exact_ticket(self):
        with patch.object(self.router, "permission", side_effect=sqlite3.OperationalError("detail must stay local")):
            result = self.request()
        fields = result["structuredContent"]
        self.assertEqual(fields["code"], "COORDINATION_UNAVAILABLE")
        self.assertEqual(fields["effect"], "NOT_DISPATCHED")
        self.assertNotIn("detail must stay local", str(result))
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(self.owner.operation("app_a", fields["operation_id"])["state"], "CANCELLED")

    def test_finish_failure_persists_unknown_and_cancels_queued_participant(self):
        waiting = []


        original = self.dispatch
        self.router.run_tool = lambda name, args: self.router.queued(self.app, name, args, dispatch_once)

        def dispatch_once():
            waiting.append(self.member.enqueue("app_a", "mss_ui_type")["operation_id"])
            return original()

        with patch.object(self.owner, "finish", side_effect=sqlite3.OperationalError("disk failure")):
            result = self.request()
        fields = result["structuredContent"]
        self.assertTrue(result["isError"])
        self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.dispatches, 1)
        self.assertEqual(self.owner.operation("app_a", fields["operation_id"])["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.member.operation("app_a", waiting[0])["state"], "CANCELLED")

    def test_failed_recovery_keeps_running_fence_and_neighbor_can_progress(self):
        transaction = self.owner._transaction
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            original = self.dispatch

            def dispatch():
                value = original()
                writer.execute("BEGIN IMMEDIATE")
                return value

            with (patch.object(self, "dispatch", side_effect=dispatch),
                  patch.object(self.owner, "_transaction",
                               side_effect=lambda timeout=5: transaction(min(timeout, 0.05)))):
                result = self.request()
        fields = result["structuredContent"]
        self.assertTrue(result["isError"])
        self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.dispatches, 1)
        self.assertEqual(self.owner.operation("app_a", fields["operation_id"])["state"], "RUNNING")
        queued = self.member.enqueue("app_a", "mss_ui_type", timeout_ms=30)
        self.assertEqual(self.member.wait_turn(queued["operation_id"])["state"], "CANCELLED")
        other = self.owner.enqueue("app_b", "mss_ui_type")
        self.assertEqual(self.owner.wait_turn(other["operation_id"])["state"], "RUNNING")

    def test_owner_loss_during_dispatch_returns_already_settled_receipt(self):
        neighbor = self.owner.enqueue("app_b", "mss_ui_key", timeout_ms=60000)
        original = self.dispatch
        observed = []
        pending = []

        def dispatch():
            original()
            pending.append(self.member.enqueue("app_a", "mss_ui_type", timeout_ms=60000))
            with patch.object(self.member, "is_live", side_effect=lambda identity: identity["pid"] != 1):
                self.assertEqual(self.member.app("app_a")["state"], "OWNER_LOST")
                observed.extend(self.member.operations("app_a"))
            return result_json({"code": "DISPATCHED", "effect": "NOT_VERIFIED"})

        with (patch.object(self, "dispatch", side_effect=dispatch),
              patch.object(self.owner, "recover_operation", wraps=self.owner.recover_operation) as recover):
            result = self.request()

        self.assertEqual(self.dispatches, 1)
        recover.assert_not_called()
        running, waiting = observed
        self.assertEqual((running["state"], running["code"], running["effect"]),
                         ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))
        self.assertEqual((waiting["operation_id"], waiting["state"], waiting["code"]),
                         (pending[0]["operation_id"], "CANCELLED", "OWNER_LOST"))
        self.assertEqual(self.member.operations("app_a"), observed)
        self.assertEqual(self.member.app("app_a")["state"], "OWNER_LOST")
        self.assertEqual(self.owner.operation("app_b", neighbor["operation_id"]), neighbor)

        self.assertTrue(result["isError"])
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_id"], fields["operation_sequence"],
                          fields["operation_state"], fields["operation_code"], fields["effect"]),
                         ("OUTCOME_UNKNOWN", running["operation_id"], running["sequence"],
                          "OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))

    def test_unexpected_dispatch_exception_keeps_unknown_when_finish_also_fails(self):
        original = self.dispatch

        def dispatch():
            original()
            raise RuntimeError("detail must stay local")

        with (patch.object(self, "dispatch", side_effect=dispatch),
              patch.object(self.owner, "finish", side_effect=sqlite3.OperationalError("fixture"))):
            result = self.request()
        fields = result["structuredContent"]
        self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(fields["effect"], "OUTCOME_UNKNOWN")
        self.assertNotIn("detail must stay local", str(result))
        self.assertEqual(self.dispatches, 1)
        self.assertEqual(self.owner.operation("app_a", fields["operation_id"])["state"], "OUTCOME_UNKNOWN")

    def test_finish_uncertain_commit_does_not_overwrite_committed_terminal_record(self):
        finish = self.owner.finish

        def committed_finish(*args, **kwargs):
            finish(*args, **kwargs)
            raise sqlite3.OperationalError("post-commit failure")

        with patch.object(self.owner, "finish", side_effect=committed_finish):
            result = self.request()
        fields = result["structuredContent"]
        self.assertEqual(self.dispatches, 1)
        row = self.owner.operation("app_a", fields["operation_id"])
        self.assertEqual((row["state"], row["code"], row["effect"]), ("DISPATCHED", "DISPATCHED", "NOT_VERIFIED"))
        self.assertFalse(result["isError"])
        self.assertEqual(fields["effect"], "NOT_VERIFIED")

    def test_router_permission_fault_before_queue_is_not_dispatched(self):
        self.router.apps = {self.app.app_id: self.app}
        arguments = {"app_id": self.app.app_id, "node": "node", "w": "1:0", "t": "fixture"}
        self.router.run_tool = lambda name, _: Router.run_tool(self.router, name, arguments)
        with patch.object(self.owner, "permission", side_effect=sqlite3.OperationalError("fixture")):
            result = self.request()
        self.assertEqual(result["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
        self.assertEqual(result["structuredContent"]["effect"], "NOT_DISPATCHED")
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(self.owner.operations("app_a"), [])

    def test_expired_queued_reply_preserves_durable_cancellation_cause(self):
        running = self.owner.enqueue("app_a", "mss_ui_act")
        self.assertEqual(self.owner.wait_turn(running["operation_id"])["state"], "RUNNING")
        clock = [100.0]
        wait = self.owner.wait_turn

        def expire(operation_id, **kwargs):
            clock[0] += 20
            return wait(operation_id, **kwargs)

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.owner, "wait_turn", side_effect=expire)):
            result = self.request()
        fields = result["structuredContent"]
        self.assertTrue(result["isError"], result)
        self.assertEqual((fields["code"], fields["effect"]), ("CANCELLED", "NOT_DISPATCHED"))
        persisted = self.owner.operation("app_a", fields["operation_id"])
        self.assertEqual(persisted["code"], "DEADLINE_EXPIRED")
        self.assertEqual(fields.get("operation_code"), persisted["code"])
        self.assertEqual(fields.get("operation_state"), persisted["state"])
        self.assertEqual(fields.get("operation_sequence"), persisted["sequence"])
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(self.owner.operation("app_a", running["operation_id"])["state"], "RUNNING")

    def test_expired_claim_after_authority_check_does_not_dispatch(self):
        permission = self.router.permission
        clock = [0.0]

        def check_then_expire(*args, **kwargs):
            result = permission(*args, **kwargs)
            clock[0] = float("inf")
            return result

        with (patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.router, "permission", side_effect=check_then_expire)):
            result = self.request()
        fields = result["structuredContent"]
        self.assertTrue(result["isError"])
        self.assertEqual((fields["code"], fields["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual(self.dispatches, 0)
        row = self.owner.operation("app_a", fields["operation_id"])
        self.assertEqual((row["code"], row["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        neighbor = self.owner.enqueue("app_b", "mss_ui_type")
        self.assertEqual(self.owner.wait_turn(neighbor["operation_id"])["state"], "RUNNING")

    def test_waiting_worker_cancels_its_ticket_after_shutdown_write_fails(self):
        active = self.member.enqueue("app_a", "mss_ui_type", timeout_ms=60000)
        active = self.member.wait_turn(active["operation_id"])
        neighbor = self.member.enqueue("app_a", "mss_ui_type", timeout_ms=60000)
        cleanup = self.owner.enqueue("app_b", "mss_close_app", timeout_ms=60000)
        clock = [active["deadline"] - 30]
        waits = []
        transaction = self.owner._transaction

        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            def poll(delay):
                waits.append(delay)
                if len(waits) > 1:
                    clock[0] += 61
                    return
                writer.execute("BEGIN IMMEDIATE")
                try:
                    with patch.object(self.owner, "_transaction",
                                      side_effect=lambda _timeout: transaction(timeout=0)):
                        self.router.begin_shutdown()
                finally:
                    writer.rollback()

            with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
                  patch("mss_shared.sleep", side_effect=poll)):
                result = self.request()

            self.assertTrue(self.router.coordination_shutdown_failed)
            self.assertTrue(result["isError"], result)
            fields = result["structuredContent"]
            self.assertEqual((fields["code"], fields["operation_code"], fields["effect"]),
                             ("CANCELLED", "CONNECTION_CLOSING", "NOT_DISPATCHED"))
            self.assertEqual(len(waits), 1)
            self.assertEqual(self.dispatches, 0)
            settled = self.owner.operation("app_a", fields["operation_id"])
            self.assertEqual((settled["state"], settled["code"]), ("CANCELLED", "CONNECTION_CLOSING"))
            self.assertEqual(self.member.operation("app_a", active["operation_id"]), active)
            self.assertEqual(self.member.operation("app_a", neighbor["operation_id"]), neighbor)
            self.assertEqual(self.owner.operation("app_b", cleanup["operation_id"]), cleanup)
            claimed = self.owner.wait_turn(cleanup["operation_id"], stop_requested=lambda: True)
            self.assertEqual(claimed["state"], "RUNNING")

    def test_owner_close_still_expires_between_queue_sweep_and_claim(self):
        cleanup = self.owner.enqueue("app_b", "mss_close_app", timeout_ms=60000)
        clock = [cleanup["deadline"] - 10]
        authorize = self.owner._authorize

        def expire_after_sweep(*args, **kwargs):
            granted = authorize(*args, **kwargs)
            clock[0] = cleanup["deadline"]
            return granted

        with (patch.object(self.owner, "_authorize", side_effect=expire_after_sweep),
              patch("mss_shared.monotonic", side_effect=lambda: clock[0])):
            receipt = self.owner.wait_turn(cleanup["operation_id"], stop_requested=lambda: True)

        self.assertEqual((receipt["state"], receipt["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertEqual(self.owner.operation("app_b", cleanup["operation_id"]), receipt)

    def test_already_retired_connection_marks_bulk_shutdown_cancellation_failed(self):
        self.owner.retire_connection()
        self.router.begin_shutdown()
        self.assertTrue(self.router.stopping)
        self.assertTrue(self.router.coordination_shutdown_failed)

    def test_shutdown_bounds_bulk_cancel_writer_wait_before_owned_cleanup(self):
        self.router.shutdown_event = Event()
        self.router.apps = {self.app.app_id: self.app}
        self.app.participant = self.app.cleanup_started = False
        self.router.run_tool = Mock(return_value=result_json({}))
        active = self.member.enqueue("app_a", "mss_ui_type", timeout_ms=60000)
        active = self.member.wait_turn(active["operation_id"])
        own_waiting = self.owner.enqueue("app_a", "mss_ui_type", timeout_ms=60000)
        other_waiting = self.member.enqueue("app_a", "mss_ui_type", timeout_ms=60000)
        owner_close = self.owner.enqueue("app_b", "mss_close_app", timeout_ms=60000)
        pending = {op["operation_id"]: op["state"]
                   for op in (active, own_waiting, other_waiting, owner_close)}

        with (closing(sqlite3.connect(self.path, isolation_level=None)) as writer,
              patch.object(self.owner, "_transaction", wraps=self.owner._transaction) as transaction):
            writer.execute("BEGIN IMMEDIATE")
            started = monotonic()
            self.router.begin_shutdown()
            elapsed = monotonic() - started
            self.assertTrue(writer.in_transaction)
            self.assertTrue(self.router.stopping and self.router.shutdown_event.is_set())
            self.assertTrue(self.router.coordination_shutdown_failed)
            uri = self.path.as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                states = dict(reader.execute("SELECT operation_id, state FROM operations"))
            self.assertEqual(states, pending)
            self.assertLess(elapsed, 1.5, "Shutdown held the input loop waiting for a busy SQLite writer")
            transaction.assert_called_once_with(OPERATION_CONTROL_SQLITE_TIMEOUT)

        with (patch.object(self.owner, "cancel_pending", wraps=self.owner.cancel_pending) as bulk_cancel,
              patch.object(self.owner, "retire_connection", wraps=self.owner.retire_connection) as retire):
            self.assertFalse(self.router.close())
        bulk_cancel.assert_not_called()
        retire.assert_called_once_with()
        self.router.run_tool.assert_called_once_with(
            "mss_close_app", {"app_id": self.app.app_id, "queue_timeout_ms": 30000}
        )
        self.assertEqual(self.dispatches, 0)

    def test_shutdown_coordination_fault_does_not_skip_owned_cleanup_loop(self):
        calls = []
        self.router.apps = {self.app.app_id: self.app}
        self.app.participant = self.app.cleanup_started = False
        self.router.run_tool = lambda name, args: calls.append((name, args["app_id"])) or result_json({})
        with (patch.object(self.owner, "cancel_pending", side_effect=sqlite3.OperationalError("fixture")),
              patch.object(self.owner, "retire_connection", side_effect=sqlite3.OperationalError("fixture"))):
            self.router.begin_shutdown()
            self.assertFalse(self.router.close())
        self.assertTrue(self.router.stopping)
        self.assertEqual(calls, [("mss_close_app", self.app.app_id)])

    def test_shutdown_refuses_retirement_without_matching_registration(self):
        self.router.apps = {}
        for case in ("missing", "wrong-identity", "invalid-active"):
            with self.subTest(case=case):
                store = Store(self.path, f"retiring-{case}", self.identity(3), lambda _: True)
                store.attach("app_a")
                app_id = f"app_retiring_{case}"
                store.publish(app_id, {"state": "READY"})
                running = store.enqueue(app_id, "mss_ui_type")
                self.assertEqual(store.wait_turn(running["operation_id"])["state"], "RUNNING")
                pending = store.enqueue("app_a", "mss_ui_type")
                with closing(sqlite3.connect(self.path)) as db:
                    with db:
                        if case == "missing":
                            db.execute("DELETE FROM connections WHERE connection_id=?", (store.connection_id,))
                        elif case == "wrong-identity":
                            db.execute("UPDATE connections SET identity=? WHERE connection_id=?",
                                       (self.member._encoded_identity(), store.connection_id))
                        else:
                            db.execute("UPDATE connections SET active=2 WHERE connection_id=?", (store.connection_id,))
                    before = tuple(db.iterdump())

                    self.router.shared = store
                    self.router.coordination_shutdown_failed = False
                    with (patch("mss_universal.report_diagnostic") as diagnostic,
                          patch.object(store, "retirement_confirmed",
                                       wraps=store.retirement_confirmed) as readback):
                        self.router.begin_shutdown()
                        closed = self.router.close()
                    after = tuple(db.iterdump())
                    self.assertEqual(after, before, "A stale connection changed coordination state.")
                    self.assertTrue(self.router.coordination_shutdown_failed)
                    self.assertFalse(closed)
                    readback.assert_not_called()
                    self.assertIn("Connection retirement is unconfirmed", str(diagnostic.call_args_list))
                    for ticket, state in ((running, "RUNNING"), (pending, "QUEUED")):
                        self.assertEqual(db.execute("SELECT state FROM operations WHERE operation_id=?",
                                                    (ticket["operation_id"],)).fetchone(), (state,))
                self.assertEqual(self.member.permission("app_a", control=True), "control")

    def test_retirement_refuses_to_create_a_missing_coordination_database(self):
        self.router.apps = {}
        self.owner.path = self.path.parent / "missing-control.sqlite3"
        with patch("mss_universal.report_diagnostic") as diagnostic:
            self.assertFalse(self.router.close())
        self.assertFalse(self.owner.path.exists())
        self.assertIn("Connection retirement is unconfirmed", str(diagnostic.call_args_list))
        self.assertEqual(self.member.permission("app_a", control=True), "control")

    def test_close_reconciles_only_confirmed_connection_retirement_after_lost_reply(self):
        self.router.apps = {}
        for label, committed, unreadable, earlier_failure in (
                ("before", False, False, False),
                ("after", True, False, False),
                ("unreadable", True, True, False),
                ("wrong-identity", True, False, False),
                ("earlier-failure", True, False, True)):
            with self.subTest(case=label):
                app_id = f"app_retire_{label}"
                store = Store(self.path, label, self.identity(3), lambda _: True)
                store.attach("app_a")
                store.publish(app_id, {"state": "READY"})
                ticket = store.enqueue(app_id, "mss_ui_type")
                self.assertEqual(store.wait_turn(ticket["operation_id"])["state"], "RUNNING")
                self.router.shared = store
                self.router.coordination_shutdown_failed = earlier_failure
                actual_retire = store.retire_connection
                actual_transaction = store._transaction

                def lost_reply():
                    if committed:
                        actual_retire()
                    if label == "wrong-identity":
                        with closing(sqlite3.connect(self.path)) as database, database:
                            database.execute("UPDATE connections SET identity=? WHERE connection_id=?",
                                             (self.member._encoded_identity(), label))
                    raise sqlite3.OperationalError("fixture retirement reply lost")

                def observe(*args, **kwargs):
                    if unreadable and kwargs.get("write") is False:
                        raise sqlite3.OperationalError("fixture readback unavailable")
                    return actual_transaction(*args, **kwargs)

                with (patch.object(store, "retire_connection", side_effect=lost_reply) as retire,
                      patch.object(store, "_transaction", side_effect=observe) as transactions):
                    result = self.router.close()
                retire.assert_called_once_with()
                writes = [call for call in transactions.call_args_list if call.kwargs.get("write", True)]
                reads = [call for call in transactions.call_args_list if not call.kwargs.get("write", True)]
                self.assertEqual(len(writes), int(committed))
                with closing(sqlite3.connect(self.path)) as database:
                    self.assertEqual(database.execute(
                        "SELECT active FROM connections WHERE connection_id=?", (label,)).fetchone(),
                        (int(not committed),))
                    self.assertEqual(database.execute(
                        "SELECT state FROM apps WHERE app_id=?", (app_id,)).fetchone(),
                        ("OWNER_LOST" if committed else "READY",))
                    self.assertEqual(database.execute(
                        "SELECT state,effect FROM operations WHERE operation_id=?",
                        (ticket["operation_id"],)).fetchone(),
                        ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN") if committed else ("RUNNING", "NOT_VERIFIED"))
                    for connection_id, present in ((label, not committed), ("member", True)):
                        self.assertEqual(database.execute(
                            "SELECT 1 FROM participants WHERE app_id='app_a' AND connection_id=?",
                            (connection_id,)).fetchone(), (1,) if present else None)
                self.assertEqual(result, label == "after")
                self.assertEqual(len(reads), 1)
                self.assertEqual(reads[0].kwargs, {
                    "timeout": OPERATION_CONTROL_SQLITE_TIMEOUT, "write": False, "existing_only": True,
                })

    def test_unconfirmed_close_admission_does_not_block_shutdown_after_sqlite_recovers(self):
        for committed in (True, False):
            with self.subTest(committed=committed):
                app_id = f"app_close_{int(committed)}"
                self.owner.publish(app_id, {"state": "READY"})
                self.app.app_id = app_id
                self.app.read_lock = RLock()
                self.app.participant = self.app.cleanup_started = False
                self.router.apps = {app_id: self.app}
                self.router.shared = self.owner
                self.router.stopping = False
                transaction = self.owner._transaction
                attempted = []
                close_calls = []

                @contextmanager
                def lose_admission(timeout=5):
                    with transaction(timeout) as db:
                        yield db
                        attempted.append(db.execute("SELECT operation_id FROM operations WHERE app_id=?",
                                                    (app_id,)).fetchone()[0])
                        if not committed:
                            raise sqlite3.OperationalError("fixture insert rolled back")
                    raise sqlite3.OperationalError("fixture commit reply unavailable")

                def close_fixture():
                    close_calls.append(app_id)
                    prior = [row for row in self.owner.operations(app_id) if row["operation_id"] == attempted[0]]
                    if committed:
                        self.assertEqual([(row["state"], row["effect"]) for row in prior],
                                         [("CANCELLED", "NOT_APPLIED")])
                    else:
                        self.assertEqual(prior, [])
                    self.owner.update_state(app_id, "CLOSED")
                    return result_json({"state": "CLOSED"})

                with (patch.object(self.owner, "_transaction", side_effect=lose_admission),
                      patch.object(self.owner, "_cancel_unconfirmed_admission",
                                   side_effect=sqlite3.OperationalError("fixture readback unavailable")),
                      patch.object(self.owner, "wait_turn", wraps=self.owner.wait_turn) as wait):
                    first = self.router.queued(self.app, "mss_close_app", {}, close_fixture)
                wait.assert_not_called()
                self.assertEqual(close_calls, [])
                fields = first["structuredContent"]
                self.assertEqual((fields["operation_id"], fields["operation_state"], fields["effect"]),
                                 (attempted[0], "NOT_VERIFIED", "NOT_DISPATCHED"))
                rows = self.owner.operations(app_id)
                self.assertEqual([row["state"] for row in rows], ["QUEUED"] if committed else [])

                self.router.run_tool = lambda name, args: self.router.queued(
                    self.app, name, args | {"queue_timeout_ms": 250}, close_fixture)
                self.router.begin_shutdown()
                with patch.object(self.owner, "retire_connection"):
                    self.assertTrue(self.router.close())
                self.assertEqual(close_calls, [app_id])
                rows = self.owner.operations(app_id)
                self.assertEqual([row["state"] for row in rows], ["CANCELLED", "APPLIED"] if committed else ["APPLIED"])

    def test_exact_terminal_close_observation_releases_pending_admission(self):
        self.router.apps = {}
        del self.router.run_tool
        transaction = self.owner._transaction

        @contextmanager
        def lose_admission(timeout=5):
            with transaction(timeout) as db:
                yield db
            raise sqlite3.OperationalError("fixture commit response unavailable")

        def control(name, app_id, operation_id):
            return self.router.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": name, "arguments": {"app_id": app_id, "operation_id": operation_id},
            }})["result"]["structuredContent"]

        def attempt(app_id):
            app = SimpleNamespace(app_id=app_id)
            with (patch.object(self.owner, "_transaction", side_effect=lose_admission),
                  patch.object(self.owner, "_cancel_unconfirmed_admission",
                               side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
                result = self.router.queued(app, "mss_close_app", {}, self.dispatch)
            fields = result["structuredContent"]
            self.assertEqual((fields["operation_state"], fields["effect"]), ("NOT_VERIFIED", "NOT_DISPATCHED"))
            return fields["operation_id"]

        by_status = attempt("app_a")
        by_cancel = attempt("app_b")
        pending = self.router.pending_close_admissions
        queued_a = self.owner.operation("app_a", by_status)
        queued_b = self.owner.operation("app_b", by_cancel)
        admission_a = ("app_a", queued_a["sequence"])
        admission_b = ("app_b", queued_b["sequence"])
        self.assertEqual(pending, {by_status: admission_a, by_cancel: admission_b})
        self.assertEqual(control("mss_operation_status", "app_a", by_status)["state"], "QUEUED")
        self.assertEqual(control("mss_operation_status", "app_b", by_status)["code"], "UNKNOWN_OPERATION")
        self.assertEqual(pending, {by_status: admission_a, by_cancel: admission_b})

        receipt = self.owner.cancel("app_a", by_status)
        self.assertEqual(receipt["state"], "CANCELLED")
        for mismatch in (("app_b", receipt["sequence"]), ("app_a", queued_b["sequence"])):
            pending[by_status] = mismatch
            self.assertEqual(control("mss_operation_status", "app_a", by_status), receipt)
            self.assertEqual(pending[by_status], mismatch)
        pending[by_status] = admission_a
        self.assertEqual(control("mss_operation_status", "app_a", by_status), receipt)
        self.assertEqual(pending, {by_cancel: admission_b})
        receipt_b = control("mss_cancel_operation", "app_b", by_cancel)
        self.assertEqual((receipt_b["state"], receipt_b["code"]), ("CANCELLED", "CANCELLED_BY_CALLER"))
        self.assertEqual(receipt_b["effect"], "NOT_VERIFIED")
        self.assertEqual(pending, {})
        self.assertEqual(self.owner.operation("app_a", by_status), receipt)
        self.assertEqual(self.owner.operation("app_b", by_cancel), receipt_b)
        with patch.object(self.owner, "reconcile_close_admission") as reconcile:
            self.assertTrue(self.router.reconcile_operation_receipts())
        reconcile.assert_not_called()
        self.assertEqual(self.dispatches, 0)

    def test_later_fifo_claim_releases_pruned_close_admissions_for_its_app(self):
        transaction = self.owner._transaction
        started = monotonic()

        @contextmanager
        def lose_reply(timeout=5):
            with transaction(timeout) as db:
                yield db
            raise sqlite3.OperationalError("fixture lost commit reply")

        def attempt(app, deadline_ms):
            with (patch.object(self.owner, "_transaction", side_effect=lose_reply),
                  patch.object(self.owner, "_cancel_unconfirmed_admission",
                               side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
                result = self.router.queued(app, "mss_close_app", {"queue_timeout_ms": deadline_ms}, self.dispatch)
            fields = result["structuredContent"]
            self.assertTrue(result["isError"])
            self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                             ("COORDINATION_UNAVAILABLE", "NOT_VERIFIED", "NOT_DISPATCHED"))
            self.assertNotIn("operation_sequence", fields)
            return fields["operation_id"]

        with patch("mss_shared.monotonic", return_value=started):
            neighbor_id = attempt(SimpleNamespace(app_id="app_b"), 60000)
        expired = []
        for index in range(130):
            with patch("mss_shared.monotonic", return_value=started + index / 10):
                expired.append(attempt(self.app, 10))
        self.assertEqual(self.dispatches, 0)
        self.assertEqual(set(self.router.pending_close_admissions), {*expired, neighbor_id})

        with (patch("mss_shared.monotonic", return_value=started + 15),
              patch("mss_universal.monotonic", return_value=started + 15),
              patch.object(self.router, "permission")):
            result = self.router.queued(self.app, "mss_ui_type", {}, self.dispatch)
        self.assertFalse(result.get("isError", False))
        self.assertEqual(self.dispatches, 1)
        self.assertEqual(set(self.router.pending_close_admissions), {neighbor_id})

        rows = self.owner.operations("app_a")
        self.assertEqual(len(rows), 128)
        self.assertNotIn(expired[0], {row["operation_id"] for row in rows})
        self.assertEqual((rows[-2]["state"], rows[-2]["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertEqual(self.owner.operation("app_b", neighbor_id)["state"], "QUEUED")
        self.router.begin_shutdown()
        with patch.object(self.owner, "reconcile_close_admission",
                          wraps=self.owner.reconcile_close_admission) as reconcile:
            self.assertTrue(self.router.reconcile_operation_receipts())
        reconcile.assert_called_once()
        self.assertEqual(reconcile.call_args.args, (neighbor_id, "app_b"))
        self.assertEqual(self.owner.operation("app_b", neighbor_id)["state"], "CANCELLED")
        self.assertEqual(self.dispatches, 1)

    def test_operations_list_releases_only_the_exact_terminal_close_admission(self):
        self.router.apps = {}
        del self.router.run_tool
        transaction = self.owner._transaction

        @contextmanager
        def lose_reply(timeout=5):
            with transaction(timeout) as db:
                yield db
            raise sqlite3.OperationalError("fixture lost commit reply")

        with (patch.object(self.owner, "_transaction", side_effect=lose_reply),
              patch.object(self.owner, "_cancel_unconfirmed_admission",
                           side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
            first = self.router.queued(self.app, "mss_close_app", {}, self.dispatch)
            neighbor = SimpleNamespace(app_id="app_b")
            second = self.router.queued(neighbor, "mss_close_app", {}, self.dispatch)
        op_id = first["structuredContent"]["operation_id"]
        neighbor_id = second["structuredContent"]["operation_id"]
        receipt = self.owner.cancel("app_a", op_id)
        result = self.router.run_tool("mss_operations_list", {"app_id": "app_a"})
        self.assertEqual(result["structuredContent"]["operations"], [receipt])
        self.assertEqual(set(self.router.pending_close_admissions), {neighbor_id})
        self.assertEqual(self.owner.operation("app_b", neighbor_id)["state"], "QUEUED")
        self.assertEqual(self.dispatches, 0)

    def test_admission_failure_after_later_claim_checks_attempted_sequence(self):
        transaction = self.owner._transaction
        started = monotonic()
        for committed, app in ((True, self.app), (False, SimpleNamespace(app_id="app_b"))):
            with self.subTest(committed=committed):
                first = True
                attempted = {}

                @contextmanager
                def lose_first_reply(timeout=5):
                    nonlocal first
                    lose_reply, first = first, False
                    with transaction(timeout) as db:
                        yield db
                        if lose_reply and not committed:
                            raise sqlite3.OperationalError("fixture rollback before commit")
                    if lose_reply:
                        raise sqlite3.OperationalError("fixture lost commit reply")

                def overlap_later_claim(operation_id, app_id, tool):
                    attempted.update(operation_id=operation_id, app_id=app_id, tool=tool)
                    self.assertEqual(self.router.pending_close_admissions, {})
                    with (patch("mss_shared.monotonic", return_value=started + 1),
                          patch("mss_universal.monotonic", return_value=started + 1)):
                        outcome = self.router.queued(app, "mss_ui_type", {}, self.dispatch)
                    self.assertFalse(outcome.get("isError", False))
                    raise sqlite3.OperationalError("fixture readback unavailable")

                with (patch("mss_shared.monotonic", return_value=started),
                      patch.object(self.router, "permission"),
                      patch.object(self.owner, "_transaction", side_effect=lose_first_reply),
                      patch.object(self.owner, "_cancel_unconfirmed_admission", side_effect=overlap_later_claim)):
                    outcome = self.router.queued(app, "mss_close_app", {"queue_timeout_ms": 10}, self.dispatch)
                fields = outcome["structuredContent"]
                op_id = fields["operation_id"]
                self.assertEqual(attempted, {"operation_id": op_id, "app_id": app.app_id, "tool": "mss_close_app"})
                self.assertEqual((fields["operation_state"], fields["effect"]), ("NOT_VERIFIED", "NOT_DISPATCHED"))
                self.assertNotIn("operation_sequence", fields)

                rows = self.owner.operations(app.app_id)
                self.assertEqual(rows[-1]["tool"], "mss_ui_type")
                if committed:
                    self.assertEqual(rows[-2]["operation_id"], op_id)
                    self.assertEqual(rows[-2]["state"], "CANCELLED")
                    self.assertEqual(self.router.pending_close_admissions, {})
                else:
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(self.router.pending_close_admissions,
                                     {op_id: (app.app_id, rows[-1]["sequence"])})
        self.assertTrue(self.router.reconcile_operation_receipts())
        self.assertEqual(self.dispatches, 2)

    def test_shutdown_close_admission_recheck_preserves_mismatches_and_running(self):
        other = self.owner.enqueue("app_b", "mss_close_app")
        candidate = self.owner.enqueue("app_a", "mss_close_app")
        active = self.owner.wait_turn(candidate["operation_id"])
        for ticket, code in ((other, "UNKNOWN_OPERATION"), (active, "CANNOT_CANCEL")):
            with self.subTest(code=code), self.assertRaises(SharedError) as refusal:
                self.owner.reconcile_close_admission(ticket["operation_id"], "app_a", timeout=0.05)
            self.assertEqual(refusal.exception.code, code)
        self.assertEqual(self.owner.operation("app_b", other["operation_id"]), other)
        self.assertEqual(self.owner.operation("app_a", active["operation_id"]), active)

        terminal = self.owner.finish(active["operation_id"], "APPLIED", "CLOSED", "VERIFIED")
        self.assertEqual(self.owner.reconcile_close_admission(active["operation_id"], "app_a", timeout=0.05),
                         terminal)
        self.assertEqual(self.owner.operation("app_a", active["operation_id"]), terminal)

    def test_shutdown_busy_admission_recheck_leaves_close_queue_intact(self):
        ticket = self.owner.enqueue("app_a", "mss_close_app")
        op_id = ticket["operation_id"]
        self.router.pending_close_admissions[op_id] = ("app_a", ticket["sequence"])
        self.router.begin_shutdown()
        with patch.object(self.owner, "reconcile_close_admission",
                          side_effect=sqlite3.OperationalError("fixture busy")) as reconcile:
            self.assertFalse(self.router.reconcile_operation_receipts())

        reconcile.assert_called_once()
        self.assertEqual(reconcile.call_args.args, (op_id, "app_a"))
        self.assertGreater(reconcile.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(reconcile.call_args.kwargs["timeout"], 0.25)
        self.assertEqual(self.router.pending_close_admissions, {op_id: ("app_a", ticket["sequence"])})
        self.assertEqual(self.owner.operation("app_a", op_id), ticket)

    def test_shutdown_reconciles_attempted_ticket_before_owned_close(self):
        self.app.read_lock = RLock()
        self.app.participant = self.app.cleanup_started = False
        self.router.apps = {self.app.app_id: self.app}
        waiting = []
        close_calls = []
        close_observed = []
        finish = self.owner.finish

        def dispatch_then_save_waiting():
            waiting.append(self.member.enqueue(self.app.app_id, "mss_ui_type")["operation_id"])
            return self.dispatch()

        def close_fixture():
            close_calls.append(self.app.app_id)
            close_observed.append((self.owner.app(self.app.app_id)["state"],
                                   self.member.operation(self.app.app_id, waiting[0])["state"]))
            self.owner.update_state(self.app.app_id, "CLOSED")
            return result_json({"state": "CLOSED"})

        self.router.run_tool = lambda name, args: self.router.queued(
            self.app, name, args | {"queue_timeout_ms": 80 if name == "mss_close_app" else 1000},
            close_fixture if name == "mss_close_app" else dispatch_then_save_waiting)
        with (patch.object(self.owner, "finish", side_effect=sqlite3.OperationalError("fixture journal unavailable")),
              patch.object(self.owner, "recover_operation",
                           side_effect=sqlite3.OperationalError("fixture recovery unavailable"))):
            result = self.request()

        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["effect"]), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
        op_id = fields["operation_id"]
        self.assertEqual(self.owner.operation(self.app.app_id, op_id)["state"], "RUNNING")
        self.assertEqual(self.owner.operation(self.app.app_id, waiting[0])["state"], "QUEUED")
        self.router.begin_shutdown()
        started = monotonic()
        with (patch("mss_universal.monotonic", return_value=started),
              patch("mss_shared.monotonic", return_value=started),
              patch.object(self.owner, "finish", wraps=finish) as writes):
            self.assertTrue(self.router.close())
        writes.assert_called_once()
        self.assertEqual(close_calls, [self.app.app_id])
        self.assertEqual(close_observed, [("OUTCOME_UNKNOWN", "CANCELLED")])
        with closing(sqlite3.connect(self.path)) as observer:
            receipt = observer.execute("SELECT state,code,effect FROM operations WHERE operation_id=?",
                                       (op_id,)).fetchone()
            close_receipt = observer.execute("SELECT state,effect,deadline FROM operations WHERE tool='mss_close_app' "
                                             "AND app_id=?", (self.app.app_id,)).fetchone()
        self.assertEqual(receipt, ("OUTCOME_UNKNOWN", "COORDINATION_UNAVAILABLE", "OUTCOME_UNKNOWN"))
        self.assertEqual(close_receipt[:2], ("APPLIED", "VERIFIED"))
        self.assertAlmostEqual(close_receipt[2], started + 0.08)
        self.assertEqual(self.member.app(self.app.app_id)["state"], "CLOSED")
        self.assertEqual(self.dispatches, 1)

    def test_shutdown_never_bypasses_unresolved_attempted_fence(self):
        self.app.read_lock = RLock()
        self.app.participant = self.app.cleanup_started = False
        self.router.apps = {self.app.app_id: self.app}
        connection = self.owner._transaction
        permission = self.router.permission

        for sent in (False, True):
            with self.subTest(sent=sent), closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
                app_id = f"app_shutdown_{int(sent)}"
                self.owner.publish(app_id, {"state": "READY"})
                self.app.app_id = app_id
                self.router.apps = {app_id: self.app}
                self.router.stopping = False
                self.dispatches = 0
                close_calls = []

                def fail_before_dispatch(*args, **kwargs):
                    writer.execute("BEGIN IMMEDIATE")
                    return permission(*args, **kwargs)

                def fail_after_dispatch():
                    result = self.dispatch()
                    writer.execute("BEGIN IMMEDIATE")
                    return result

                def close_fixture():
                    close_calls.append(app_id)
                    return result_json({"state": "CLOSED"})

                self.router.run_tool = lambda name, args: self.router.queued(
                    self.app, name, args | {"queue_timeout_ms": 40 if name == "mss_close_app" else 1000},
                    close_fixture if name == "mss_close_app" else
                    (fail_after_dispatch if sent else self.dispatch))
                with (patch.object(self.router, "permission",
                                   side_effect=permission if sent else fail_before_dispatch),
                      patch.object(self.owner, "_transaction",
                                   side_effect=lambda timeout=5: connection(min(timeout, 0.01)))):
                    fields = self.request()["structuredContent"]
                writer.rollback()
                op_id = fields["operation_id"]
                self.assertEqual(self.dispatches, int(sent))
                self.assertEqual(fields["effect"], "OUTCOME_UNKNOWN" if sent else "NOT_DISPATCHED")
                self.assertEqual(self.owner.operation(app_id, op_id)["state"], "RUNNING")

                self.router.begin_shutdown()
                recovery = self.owner.recover_operation

                def confirm_or_fail(*args, **kwargs):
                    if sent:
                        raise sqlite3.OperationalError("fixture recovery still unavailable")
                    return recovery(*args, **kwargs)

                # Advance the short close deadline only when the FIFO really has to wait.
                clock = 100.0

                def advance_clock(seconds):
                    nonlocal clock
                    clock += seconds

                with (patch.object(self.owner, "retire_connection"),
                      patch.object(self.owner, "recover_operation", side_effect=confirm_or_fail) as reconcile,
                      patch("mss_universal.monotonic", side_effect=lambda: clock),
                      patch("mss_shared.monotonic", side_effect=lambda: clock),
                      patch("mss_shared.sleep", side_effect=advance_clock)):
                    self.assertEqual(self.router.close(), not sent)
                reconcile.assert_called_once()
                self.assertIs(reconcile.call_args.kwargs["dispatched"], sent)
                self.assertEqual(close_calls, [] if sent else [app_id])
                row = self.owner.operation(app_id, op_id)
                self.assertEqual((row["state"], row["effect"]), ("RUNNING", "NOT_VERIFIED") if sent
                                 else ("CANCELLED", "NOT_APPLIED"))
                [close_receipt] = [row for row in self.owner.operations(app_id) if row["tool"] == "mss_close_app"]
                self.assertEqual((close_receipt["state"], close_receipt["code"], close_receipt["effect"]),
                                 ("CANCELLED", "DEADLINE_EXPIRED", "NOT_VERIFIED") if sent
                                 else ("APPLIED", None, "VERIFIED"))
                self.assertAlmostEqual(clock, 100.04 if sent else 100.0)
                self.assertEqual(self.dispatches, int(sent))

    def test_shutdown_neighbor_closes_while_participant_fences_other_app(self):
        apps = {
            app_id: SimpleNamespace(app_id=app_id, state="READY", participant=False,
                                    cleanup_started=False, read_lock=RLock())
            for app_id in ("app_a", "app_b")
        }
        self.router.apps = apps
        active = self.member.enqueue("app_a", "mss_ui_type")
        ticket_id = active["operation_id"]
        self.assertEqual(self.member.wait_turn(ticket_id)["state"], "RUNNING")
        self.router.begin_shutdown()

        waiting, neighbor_done = Event(), Event()
        neighbor_during_wait = []
        closed = []
        clock = [100.0]

        def wait_behind_participant(_seconds):
            waiting.set()
            neighbor_during_wait.append(neighbor_done.wait(2))
            clock[0] += 31.0

        def close_app(name, args):
            app_id = args["app_id"]
            if app_id == "app_b":
                self.assertTrue(waiting.wait(3), "First app did not reach its original FIFO fence.")

            def close_fixture():
                closed.append(app_id)
                self.owner.update_state(app_id, "CLOSED")
                return result_json({"state": "CLOSED"})

            outcome = self.router.queued(apps[app_id], name, args, close_fixture)
            if app_id == "app_b":
                neighbor_done.set()
            return outcome

        self.router.run_tool = close_app
        with (patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_shared.sleep", side_effect=wait_behind_participant)):
            self.assertFalse(self.router.close())

        self.assertEqual(neighbor_during_wait, [True])
        self.assertEqual(closed, ["app_b"])
        with closing(sqlite3.connect(self.path)) as reader:
            prior = reader.execute("SELECT state,effect FROM operations WHERE operation_id=?",
                                   (ticket_id,)).fetchone()
            closes = reader.execute("SELECT app_id,state,code FROM operations WHERE tool='mss_close_app' "
                                    "ORDER BY app_id").fetchall()
            retired = reader.execute("SELECT active FROM connections WHERE connection_id='owner'").fetchone()
        self.assertEqual(prior, ("RUNNING", "NOT_VERIFIED"))
        self.assertEqual(closes, [("app_a", "CANCELLED", "DEADLINE_EXPIRED"), ("app_b", "APPLIED", None)])
        self.assertEqual(retired, (0,))
        self.assertEqual(self.member.app("app_b")["state"], "CLOSED")

    def test_close_claim_uses_known_budget_during_exclusive_commit_window(self):
        app = self.app
        app.read_lock = RLock()
        app.participant = app.cleanup_started = False
        wait_turn, transaction = self.owner.wait_turn, self.owner._transaction
        wait_budgets = []
        closes = []

        def close_fixture():
            closes.append(app.app_id)
            self.owner.update_state(app.app_id, "CLOSED")
            return result_json({"state": "CLOSED"})

        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            def wait_during_commit(operation_id, **options):
                writer.execute("BEGIN EXCLUSIVE")
                try:
                    return wait_turn(operation_id, **options)
                finally:
                    writer.rollback()

            def continue_at_bounded_wait(timeout=5, **options):
                if writer.in_transaction:
                    wait_budgets.append(timeout)
                    writer.rollback()
                return transaction(timeout, **options)

            with (patch("mss_universal.monotonic", return_value=100.0),
                  patch("mss_shared.monotonic", return_value=100.0),
                  patch.object(self.owner, "wait_turn", side_effect=wait_during_commit),
                  patch.object(self.owner, "_transaction", side_effect=continue_at_bounded_wait)):
                outcome = self.router.queued(
                    app, "mss_close_app", {"queue_timeout_ms": 125}, close_fixture)

        self.assertFalse(outcome["isError"], outcome)
        [wait] = wait_budgets
        self.assertAlmostEqual(wait, 0.125)
        self.assertEqual(closes, [app.app_id])
        [receipt] = self.owner.operations(app.app_id)
        self.assertEqual((receipt["state"], receipt["effect"]), ("APPLIED", "VERIFIED"))
        self.assertAlmostEqual(receipt["deadline"], 100.125)

    def test_shutdown_never_repeats_ambiguous_close_submission(self):
        self.router.apps = {
            app_id: SimpleNamespace(app_id=app_id, participant=False, cleanup_started=False)
            for app_id in ("app_a", "app_b")
        }
        closed = []
        self.router.begin_shutdown()

        def close_app(_name, args):
            app_id = args["app_id"]
            closed.append(app_id)
            self.owner.update_state(app_id, "CLOSED")
            return result_json({"state": "CLOSED"})

        class AmbiguousSubmission(ThreadPoolExecutor):
            def submit(self, fn, app):
                future = super().submit(fn, app)
                if app.app_id == "app_a":
                    raise RuntimeError("fixture lost submission reply")
                return future

        self.router.run_tool = close_app
        with patch("mss_universal.ThreadPoolExecutor", AmbiguousSubmission):
            self.assertFalse(self.router.close())
        self.assertCountEqual(closed, ["app_a", "app_b"])
        self.assertEqual([self.member.app(app_id)["state"] for app_id in self.router.apps],
                         ["CLOSED", "CLOSED"])

    def test_shutdown_recovery_stops_at_sqlite_fault_and_visits_owned_app(self):
        self.router.pending_operation_recovery = {
            "op_one": (("app_a", "mss_ui_type", 1, "owner"), False, False),
            "op_two": (("app_b", "mss_ui_type", 2, "owner"), False, False),
        }
        self.app.participant = self.app.cleanup_started = False
        self.router.apps = {self.app.app_id: self.app}
        self.router.run_tool = Mock(return_value=result_json({"state": "CLOSED"}))
        with (patch.object(self.owner, "recover_operation", side_effect=sqlite3.OperationalError("locked")) as repair,
              patch.object(self.owner, "retire_connection")):
            self.assertFalse(self.router.close())
        repair.assert_called_once()
        self.assertEqual(repair.call_args.args, ("op_one",))
        self.assertGreater(repair.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(repair.call_args.kwargs["timeout"], 0.25)
        self.assertEqual(set(self.router.pending_operation_recovery), {"op_one", "op_two"})
        self.router.run_tool.assert_called_once_with("mss_close_app", {"app_id": "app_a", "queue_timeout_ms": 30000})

    def test_shutdown_recovery_checks_exact_identity_and_can_observe_committed_receipt(self):
        ticket = self.owner.enqueue("app_a", "mss_ui_type")
        operation_id = ticket["operation_id"]
        expected = ("app_a", "mss_ui_type", ticket["sequence"], "owner")
        self.owner.wait_turn(operation_id)
        for dispatched in (False, True):
            with self.subTest(dispatched=dispatched):
                self.router.pending_operation_recovery[operation_id] = (("app_b", *expected[1:]), dispatched, False)
                self.assertFalse(self.router.reconcile_operation_receipts())
                self.assertEqual(self.owner.operation("app_a", operation_id)["state"], "RUNNING")

        terminal = self.owner.finish(operation_id, "FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED")
        self.router.pending_operation_recovery[operation_id] = (expected, False, True)
        self.assertTrue(self.router.reconcile_operation_receipts())
        self.assertEqual(self.owner.operation("app_a", operation_id), terminal)

    def test_shutdown_observes_committed_attempted_receipt_without_overwriting_it(self):
        finish = self.owner.finish

        def commit_then_lose_reply(*args, **kwargs):
            finish(*args, **kwargs)
            raise sqlite3.OperationalError("fixture reply unavailable")

        with (patch.object(self.owner, "finish", side_effect=commit_then_lose_reply),
              patch.object(self.owner, "recover_operation",
                           side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
            result = self.request()
        fields = result["structuredContent"]
        self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
        operation_id = fields["operation_id"]
        prior = self.owner.operation("app_a", operation_id)
        self.assertEqual((prior["state"], prior["effect"]), ("DISPATCHED", "NOT_VERIFIED"))

        self.assertTrue(self.router.reconcile_operation_receipts())
        self.assertEqual(self.owner.operation("app_a", operation_id), prior)
        self.assertEqual(self.router.pending_operation_recovery, {})
        self.assertEqual(self.owner.app("app_a")["state"], "READY")
        self.assertEqual(self.dispatches, 1)

    def test_operation_status_releases_only_exact_terminal_recovery(self):
        finish = self.owner.finish

        def commit_then_lose_reply(*args, **kwargs):
            finish(*args, **kwargs)
            raise sqlite3.OperationalError("fixture lost completion reply")

        with (patch.object(self.owner, "finish", side_effect=commit_then_lose_reply),
              patch.object(self.owner, "recover_operation",
                           side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
            attempted = self.request()["structuredContent"]
        self.assertEqual(attempted["code"], "OUTCOME_UNKNOWN")
        operation_id = attempted["operation_id"]
        confirmed = self.owner.operation("app_a", operation_id)
        self.assertEqual((confirmed["state"], confirmed["effect"]), ("DISPATCHED", "NOT_VERIFIED"))
        active = self.owner.enqueue("app_b", "mss_ui_type")
        active = self.owner.wait_turn(active["operation_id"])
        active_id = active["operation_id"]
        pending = self.router.pending_operation_recovery
        original = pending[operation_id]
        pending[active_id] = (("app_b", active["tool"], active["sequence"], active["connection_id"]), True, False)
        self.router.apps = {}
        self.router.store = lambda: self.owner
        del self.router.run_tool

        def status(app_id, op_id):
            return self.router.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "mss_operation_status", "arguments": {"app_id": app_id, "operation_id": op_id},
            }})["result"]["structuredContent"]

        self.assertEqual(status("app_b", operation_id)["code"], "UNKNOWN_OPERATION")
        self.assertEqual(pending[operation_id], original)
        mismatched = (("app_b", *original[0][1:]), *original[1:])
        pending[operation_id] = mismatched
        self.assertEqual(status("app_a", operation_id), confirmed)
        self.assertEqual(pending[operation_id], mismatched)
        self.assertEqual(status("app_b", active_id)["state"], "RUNNING")
        self.assertIn(active_id, pending)

        pending[operation_id] = original
        self.assertEqual(status("app_a", operation_id), confirmed)
        self.assertNotIn(operation_id, pending)
        self.assertEqual(set(pending), {active_id})
        with patch.object(self.owner, "recover_operation", wraps=self.owner.recover_operation) as recovery:
            self.assertTrue(self.router.reconcile_operation_receipts())
            self.assertEqual([call.args[0] for call in recovery.call_args_list], [active_id])
        self.assertEqual(self.owner.operation("app_a", operation_id), confirmed)
        self.assertEqual(self.dispatches, 1)

    def test_later_fifo_claim_releases_settled_recovery_without_rewriting_receipts(self):
        neighbor = SimpleNamespace(app_id="app_b")
        finish = self.owner.finish

        def lose_committed_reply(*args, **kwargs):
            finish(*args, **kwargs)
            raise sqlite3.OperationalError("fixture reply lost after completion commit")

        def attempt(app):
            with (patch.object(self.owner, "finish", side_effect=lose_committed_reply),
                  patch.object(self.owner, "recover_operation",
                               side_effect=sqlite3.OperationalError("fixture readback unavailable"))):
                return self.router.queued(app, "mss_ui_type", {}, self.dispatch)["structuredContent"]

        neighbor_fault = attempt(neighbor)
        neighbor_id = neighbor_fault["operation_id"]
        neighbor_recovery = self.router.pending_operation_recovery[neighbor_id]
        neighbor_receipt = self.owner.operation("app_b", neighbor_id)
        prior_receipts = []
        for _ in range(4):
            fields = attempt(self.app)
            self.assertEqual((fields["code"], fields["operation_state"]), ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
            operation_id = fields["operation_id"]
            prior_receipts.append(self.owner.operation("app_a", operation_id))
        self.assertEqual(self.dispatches, 5)
        self.assertEqual(set(self.router.pending_operation_recovery), {neighbor_id, operation_id})
        self.assertEqual(self.router.pending_operation_recovery[neighbor_id], neighbor_recovery)
        self.assertEqual(self.owner.operations("app_a"), prior_receipts)
        self.assertEqual(self.owner.operation("app_b", neighbor_id), neighbor_receipt)
        self.assertTrue(all(row["state"] == "DISPATCHED" for row in prior_receipts))



    def test_cancel_lost_reply_confirms_only_exact_committed_receipt(self):
        del self.router.run_tool
        self.router.apps = {}
        self.router.apps_lock = RLock()
        for fault in ("committed", "expired", "rolled_back", "unreadable", "different_receipt"):
            with self.subTest(fault=fault), patch("mss_shared.monotonic", return_value=120.0) as clock:
                ticket = self.owner.enqueue("app_a", "mss_ui_type")
                neighbor = self.owner.enqueue("app_b", "mss_ui_key", timeout_ms=60000)
                operation_id = ticket["operation_id"]
                transaction = self.owner._transaction
                attempts = []
                if fault == "expired":
                    clock.return_value = ticket["deadline"] + 1

                @contextmanager
                def lose_reply(timeout=5, *, write=True):
                    attempts.append((timeout, write))
                    if not write and fault == "unreadable":
                        raise sqlite3.OperationalError("private path")
                    try:
                        with transaction(timeout, write=write) as db:
                            yield db
                            if write and fault in {"rolled_back", "different_receipt"}:
                                raise sqlite3.OperationalError("fixture rollback")
                    except sqlite3.OperationalError:
                        if fault == "different_receipt":
                            with transaction() as db:
                                db.execute(
                                    "UPDATE operations SET state='CANCELLED',code='CONNECTION_CLOSING',completed_at=1 "
                                    "WHERE operation_id=?", (operation_id,))
                        raise
                    if write:
                        raise sqlite3.OperationalError("fixture lost response after commit")

                with (patch.object(self.owner, "_transaction", side_effect=lose_reply),
                      patch.object(self.owner, "cancel", wraps=self.owner.cancel) as cancel):
                    result = self.router.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "mss_cancel_operation",
                                   "arguments": {"app_id": "app_a", "operation_id": operation_id}}})["result"]
                cancel.assert_called_once()
                expected_state = "QUEUED" if fault == "rolled_back" else "CANCELLED"
                expected_code = {"committed": "CANCELLED_BY_CALLER", "expired": "DEADLINE_EXPIRED",
                                 "unreadable": "CANCELLED_BY_CALLER", "different_receipt": "CONNECTION_CLOSING",
                                 "rolled_back": None}[fault]
                saved = self.owner.operation("app_a", operation_id)
                self.assertEqual((saved["state"], saved["code"], saved["started_at"]),
                                 (expected_state, expected_code, None))
                self.assertEqual(self.owner.operation("app_b", neighbor["operation_id"]), neighbor)
                if fault in {"committed", "expired"}:
                    self.assertFalse(result.get("isError", False))
                    self.assertEqual(result["structuredContent"], saved)
                else:
                    self.assertTrue(result["isError"])
                    self.assertEqual(result["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
                    self.assertEqual(result["structuredContent"]["operation_id"], operation_id)
                    self.assertEqual(result["structuredContent"]["operation_state"], "NOT_VERIFIED")
                    self.assertNotIn("private path", str(result))
                self.assertEqual(attempts, [(0.25, True), (0.25, False)])
                if expected_state == "QUEUED":
                    self.owner.cancel("app_a", operation_id)
                # Readback must not mutate anything; clean up fixture tickets explicitly.
                self.owner.cancel("app_b", neighbor["operation_id"])

    def test_sqlite_failure_outside_queue_is_returned_in_mcp_envelope(self):
        self.router.run_tool = lambda *_: self.owner.permission("app_a")
        with patch.object(self.owner, "_transaction", side_effect=sqlite3.OperationalError("private path")):
            result = self.request()
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
        self.assertNotIn("private path", str(result))


if __name__ == "__main__":
    unittest.main()