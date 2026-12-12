"""Model-free regression tests for the production shared coordination store."""

import json
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import sys
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_process import is_live, process_identity
from mss_shared import SharedError, Store
from mss_test_fixtures import add_owned_directory_cleanup


class SharedStoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory(prefix="mss-shared-test-")
        add_owned_directory_cleanup(self, self.fixture)
        self.path = Path(self.fixture.name) / "shared.sqlite3"
        self.live = {1: 101, 2: 202, 3: 303}
        self.owner = self.store("owner", 1)
        self.member = self.store("member", 2)
        self.other = self.store("other", 3)
        self.owner.publish("app_one", self.record(501))
        self.owner.publish("app_two", self.record(502))

    def record(self, pid):
        return {"profile": "rudraoffice", "state": "READY", "pid": pid,
                "app_sha256": "a" * 64, "directory": str(self.path.parent / str(pid))}

    def store(self, connection_id, pid, session=1, queue_limit=8):
        return Store(self.path, connection_id, {"pid": pid, "birth": self.live.get(pid, 999), "windows_session": session},
                     lambda identity: self.live.get(identity["pid"]) == identity["birth"], queue_limit=queue_limit)

    def denied(self, expected_code, callback, *args, **kwargs):
        with self.assertRaises(SharedError) as caught:
            callback(*args, **kwargs)
        self.assertEqual(caught.exception.code, expected_code)

    def test_operation_binding_privacy_and_cancellation(self):
        self.share("read")
        operation = self.owner.enqueue("app_one", "mss_ui_act", target={"requested_window": "1:0"})
        op_id = operation["operation_id"]
        owner_receipt = self.owner.operation("app_one", op_id, include_binding=True)
        self.assertEqual(owner_receipt["verified_receipt"]["dispatch"], "NOT_DISPATCHED")
        self.assertNotIn("verified_receipt", self.member.operation("app_one", op_id, include_binding=True))
        self.assertNotIn("verified_receipt", self.member.operations("app_one", include_binding=True)[0])
        self.owner.cancel("app_one", op_id)
        cancelled = self.owner.operation("app_one", op_id, include_binding=True)
        self.assertEqual(cancelled["verified_receipt"]["reason"], "CANCELLED_BY_CALLER")
        self.assertEqual(cancelled["verified_receipt"]["dispatch"], "NOT_DISPATCHED")

    def test_dispatch_binding_never_confuses_claim_send_and_lost_outcome(self):
        queued = self.owner.enqueue("app_one", "mss_ui_act")
        op_id = queued["operation_id"]
        self.owner.wait_turn(op_id, admission=queued)
        self.assertEqual(self.owner.operation("app_one", op_id, include_binding=True)
                         ["verified_receipt"]["dispatch"], "NOT_DISPATCHED")
        self.owner.mark_operation_dispatch(op_id, deadline=queued["deadline"])
        self.assertEqual(self.owner.operation("app_one", op_id, include_binding=True)
                         ["verified_receipt"]["dispatch"], "DISPATCH_POSSIBLE")
        self.owner.recover_operation(op_id, dispatched=True)
        uncertain = self.owner.operation("app_one", op_id, include_binding=True)
        self.assertEqual(uncertain["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(uncertain["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        self.assertEqual(uncertain["verified_receipt"]["verification"]["status"], "NOT_VERIFIED")

    def share(self, mode="control"):
        self.owner.share("app_one", mode)
        return self.member.attach("app_one")

    def running(self, store=None, app_id="app_one"):
        store = store or self.owner
        op = store.enqueue(app_id, "mss_ui_act")
        self.assertEqual(store.wait_turn(op["operation_id"])["state"], "RUNNING")
        return op

    def test_frame_sequence_survives_receipt_pruning_and_does_not_change_neighbors(self):
        self.share()
        first = self.running()
        self.owner.finish(first["operation_id"], "DISPATCHED")
        self.assertEqual(self.member.frame_sequence("app_one"), first["sequence"])
        for _ in range(128):
            op = self.owner.enqueue("app_one", "mss_ui_act")
            self.owner.cancel("app_one", op["operation_id"])
        self.denied("UNKNOWN_OPERATION", self.owner.operation, "app_one", first["operation_id"])
        self.assertEqual(self.member.frame_sequence("app_one"), first["sequence"])
        self.assertEqual(self.owner.frame_sequence("app_two"), 0)

    def test_frame_sequence_compares_after_earlier_queued_ticket_releases_fifo(self):
        self.share()
        before = self.owner.frame_sequence("app_one")
        earlier = self.owner.enqueue("app_one", "mss_ui_act")
        pointer = self.member.enqueue("app_one", "mss_ui_mouse")
        later = self.owner.enqueue("app_one", "mss_ui_act")
        self.assertEqual(self.owner.wait_turn(earlier["operation_id"])["state"], "RUNNING")
        self.owner.finish(earlier["operation_id"], "DISPATCHED")
        stale = self.member.wait_turn(pointer["operation_id"], if_frame_sequence=before)
        self.assertEqual((stale["state"], stale["code"], stale["started_at"]), ("CANCELLED", "STALE_FRAME", None))
        self.assertEqual(self.owner.frame_sequence("app_one"), earlier["sequence"])
        self.assertEqual(self.owner.wait_turn(later["operation_id"])["state"], "RUNNING")

    def test_private_app_id_alone_confers_no_access(self):
        self.denied("NOT_ATTACHED", self.member.permission, "app_one")
        self.denied("SHARE_DISABLED", self.member.attach, "app_one")
        self.denied("UNKNOWN_APP", self.member.app, "app_missing")
        self.assertEqual(self.owner.app("app_one")["state"], "READY")

    def test_read_attachment_cannot_control_close_or_share(self):
        self.assertEqual(self.share("read")["mode"], "read")
        self.assertEqual(self.member.permission("app_one"), "read")
        self.denied("CONTROL_REQUIRED", self.member.enqueue, "app_one", "mss_ui_type")
        self.denied("OWNER_REQUIRED", self.member.enqueue, "app_one", "mss_close_app")
        self.denied("OWNER_REQUIRED", self.member.share, "app_one", "control")
        self.denied("OWNER_REQUIRED", self.member.update_state, "app_one", "CLOSED")
        self.assertEqual(self.owner.operations("app_one"), [])

    def test_control_attachment_participants_and_no_ownership_transfer(self):
        self.share()
        self.assertEqual(self.member.permission("app_one", control=True), "control")
        self.denied("OWNER_REQUIRED", self.member.permission, "app_one", owner=True)
        participants = self.member.participants("app_one")
        self.assertEqual(participants["owner_connection_id"], "owner")
        self.assertEqual({r["connection_id"]: r["mode"] for r in participants["participants"]},
                         {"owner": "owner", "member": "control"})
        self.assertEqual([row["app_id"] for row in self.member.list_instances()], ["app_one"])

    def test_participant_pages_bound_work_without_removing_grants(self):
        self.share("read")
        connect = sqlite3.connect
        identity = json.dumps({"pid": 9999, "birth": 1, "windows_session": 1})

        def seed(indices):
            ids = [f"p{index:04}" for index in indices]
            with closing(connect(self.path)) as db, db:
                db.executemany("INSERT INTO connections VALUES(?,?,1,0.0)",
                               ((connection_id, identity) for connection_id in ids))
                db.executemany("INSERT INTO participants VALUES(?,?,'read')",
                               (("app_one", connection_id) for connection_id in ids))

        def measure(cursor):
            steps = 0

            def tick():
                nonlocal steps
                steps += 1
                return 0

            def observe(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_progress_handler(tick, 1)
                return db

            with (patch("mss_shared.sqlite3.connect", side_effect=observe),
                  patch.object(self.owner, "is_live", wraps=self.owner.is_live) as liveness):
                page = self.owner.participants("app_one", limit=2, after_connection_id=cursor)
            self.assertEqual(liveness.call_count, 4)
            return page, steps

        seed(range(1000, 1006))
        first, first_steps = measure(None)
        later, later_steps = measure("p1002")
        self.assertEqual([row["connection_id"] for row in first["participants"]], ["owner", "member", "p1000"])
        self.assertEqual(first["next_after_connection_id"], "p1000")
        self.assertEqual([row["connection_id"] for row in later["participants"]], ["owner", "p1003", "p1004"])
        self.assertEqual(later["next_after_connection_id"], "p1004")
        self.assertFalse(later["participants"][1]["live"])
        seed(range(2000, 3000))
        first_after, first_after_steps = measure(None)
        seed(range(1000))
        later_after, later_after_steps = measure("p1002")
        self.assertEqual(first_after, first)
        self.assertEqual(later_after, later)
        self.assertLessEqual(first_after_steps, first_steps + 32)
        self.assertLessEqual(later_after_steps, later_steps + 32)
        print(f"Participant page VM instructions: first {first_steps}->{first_after_steps}, "
              f"deep {later_steps}->{later_after_steps}")

        with patch.object(self.owner, "is_live", wraps=self.owner.is_live) as liveness:
            self.denied("ROSTER_PAGE_REQUIRED", self.owner.participants, "app_one")
        self.assertEqual(liveness.call_count, 1)
        with closing(connect(self.path)) as db:
            count, = db.execute("SELECT count(*) FROM participants WHERE app_id='app_one'").fetchone()
        self.assertEqual(count, 2007)

    def test_empty_discovery_does_not_require_the_sqlite_writer_lock(self):
        connect = sqlite3.connect

        def bounded_connect(path, *, timeout=5, **kwargs):
            return connect(path, timeout=min(timeout, 0.05), **kwargs)

        with closing(connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch("mss_shared.sqlite3.connect", side_effect=bounded_connect):
                self.assertEqual(self.member.list_instances(), [])

    def test_discovery_of_settled_owned_history_does_not_require_writer_lock(self):
        finished = self.running(app_id="app_two")
        receipt = self.owner.finish(finished["operation_id"], "DISPATCHED")
        self.owner.update_state("app_two", "CLOSED")
        connect = sqlite3.connect

        def bounded_connect(path, *, timeout=5, **kwargs):
            return connect(path, timeout=min(timeout, 0.05), **kwargs)

        with closing(connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch("mss_shared.sqlite3.connect", side_effect=bounded_connect):
                rows = self.owner.list_instances()
            self.assertTrue(writer.in_transaction)

        self.assertEqual([(row["app_id"], row["state"]) for row in rows],
                         [("app_one", "READY"), ("app_two", "CLOSED")])
        self.assertEqual(self.owner.operation("app_two", receipt["operation_id"]), receipt)

    def test_discovery_reconciles_running_receipt_for_a_closed_owned_app(self):
        self.share("control")
        operation = self.member.enqueue("app_one", "mss_ui_type")
        ticket = self.member.wait_turn(operation["operation_id"])
        self.assertEqual(ticket["state"], "RUNNING")
        self.owner.update_state("app_one", "CLOSED")
        del self.live[2]

        rows = self.owner.list_instances()
        self.assertEqual([(row["app_id"], row["state"]) for row in rows],
                         [("app_one", "CLOSED"), ("app_two", "READY")])
        with closing(sqlite3.connect(self.path)) as reader:
            settled = reader.execute("SELECT state, code, effect FROM operations WHERE operation_id=?",
                                     (operation["operation_id"],)).fetchone()
        self.assertEqual(settled, ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))

    def test_discovery_keeps_terminal_receipt_cap_and_reconciles_active_owner_lost(self):
        self.share("control")
        running = self.running(self.member)
        self.owner.update_state("app_one", "OWNER_LOST")
        del self.live[2]
        self.owner.update_state("app_two", "CLOSED")
        self.owner.publish("app_settled", self.record(503))
        self.owner.update_state("app_settled", "OWNER_LOST")

        with closing(sqlite3.connect(self.path)) as db, db:
            for app, count in (("app_two", 129), ("app_settled", 128)):
                db.executemany(
                    "INSERT INTO operations(operation_id,app_id,connection_id,tool,state,queued_at,deadline,effect)"
                    " VALUES(?,?,'owner','mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')",
                    [(f"op_{app}_{index}", app) for index in range(count)],
                )

        with patch.object(self.owner, "_sweep", wraps=self.owner._sweep) as sweep:
            rows = self.owner.list_instances()
        self.assertEqual([(row["app_id"], row["state"]) for row in rows],
                         [("app_one", "OWNER_LOST"), ("app_settled", "OWNER_LOST"), ("app_two", "CLOSED")])

        with closing(sqlite3.connect(self.path)) as db:
            receipt = db.execute("SELECT state,code,effect FROM operations WHERE operation_id=?",
                                 (running["operation_id"],)).fetchone()
            self.assertEqual(receipt, ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))
            for app, first in (("app_two", 1), ("app_settled", 0)):
                ids = db.execute("SELECT operation_id FROM operations WHERE app_id=? ORDER BY sequence",
                                 (app,)).fetchall()
                self.assertEqual(ids, [(f"op_{app}_{index}",) for index in range(first, first + 128)])
        self.assertEqual([call.args[1] for call in sweep.call_args_list], ["app_one", "app_two"])

    def test_discovery_sql_work_does_not_scale_with_unrelated_app_history(self):
        self.share("read")
        connect = sqlite3.connect
        steps = 0

        def count_step():
            nonlocal steps
            steps += 1
            return 0

        def observed_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_progress_handler(count_step, 1)
            return db

        def discover():
            nonlocal steps
            steps = 0
            with patch("mss_shared.sqlite3.connect", side_effect=observed_connect):
                self.assertEqual([row["app_id"] for row in self.member.list_instances()], ["app_one"])
            return steps

        before = discover()
        history_size = 5000
        with closing(connect(self.path)) as db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,?,?)", (
                (f"app_history_{index:05}", "other", "{}", "private" if index % 2 else "control", "CLOSED")
                for index in range(history_size)
            ))
            db.commit()
        after = discover()
        self.assertLessEqual(after, before + 128, f"SQLite VM steps for 0 and {history_size} historical apps")
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM apps WHERE owner='other'").fetchone()[0], history_size)

    def discovery_vm_steps(self, connect):
        steps = 0

        def count_step():
            nonlocal steps
            steps += 1
            return 0

        def observed_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_progress_handler(count_step, 1)
            return db

        def discover(shared_ready_only):
            nonlocal steps
            steps = 0
            with patch("mss_shared.sqlite3.connect", side_effect=observed_connect):
                rows = self.owner.list_instances(shared_ready_only=shared_ready_only)
            expected = ["app_one"] if shared_ready_only else ["app_one", "app_two"]
            self.assertEqual([row["app_id"] for row in rows], expected)
            return steps

        return [discover(mode) for mode in (False, True)]
    def test_discovery_sql_work_does_not_scale_with_other_windows_sessions(self):
        self.share("read")
        self.owner.update_state("app_two", "CLOSED")
        connect = sqlite3.connect
        before = self.discovery_vm_steps(connect)
        owners, shares_per_owner = 64, 16
        with closing(connect(self.path)) as db:
            db.executemany("INSERT INTO connections VALUES(?,?,1,0)", (
                (f"foreign-{index}", json.dumps({"pid": 1000 + index, "birth": 999,
                                                 "windows_session": 2 + index % 4}))
                for index in range(owners)
            ))
            db.executemany("INSERT INTO apps VALUES(?,?,?,?,?)", (
                (f"app_foreign_{index:03}_{share:02}", f"foreign-{index}", "{}", "read", "READY")
                for index in range(owners)
                for share in range(shares_per_owner)
            ))
            db.commit()
        after = self.discovery_vm_steps(connect)
        print(f"Discovery VM instructions with {owners * shares_per_owner} foreign shares: {before} -> {after}")
        with closing(connect(self.path)) as db:
            untouched = db.execute("SELECT count(*) FROM apps WHERE owner LIKE 'foreign-%' AND state='READY'").fetchone()
            self.assertEqual(untouched[0], owners * shares_per_owner)
        for scoped, empty, populated in zip((False, True), before, after, strict=True):
            with self.subTest(shared_ready_only=scoped):
                self.assertLessEqual(populated, empty + 128)

    def test_discovery_sql_work_does_not_scale_with_idle_same_session_connections(self):
        self.share("read")
        self.owner.update_state("app_two", "CLOSED")
        connect = sqlite3.connect
        before = self.discovery_vm_steps(connect)
        idle_count = 512
        with closing(connect(self.path)) as db:
            db.executemany("INSERT INTO connections VALUES(?,?,1,0)", (
                (f"idle-{index}", json.dumps({"pid": 1000 + index, "birth": 999, "windows_session": 1}))
                for index in range(idle_count)
            ))
            db.executemany("INSERT INTO apps VALUES(?,?,?,?,?)", (
                (f"app_idle_{index:03}", f"idle-{index}", "{}", "private", "CLOSED")
                for index in range(idle_count)
            ))
            db.commit()
        after = self.discovery_vm_steps(connect)
        print(f"Discovery VM instructions with {idle_count} idle same-session connections: {before} -> {after}")
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM apps WHERE owner LIKE 'idle-%' AND state='CLOSED'")
                             .fetchone()[0], idle_count)
        for scoped, empty, populated in zip((False, True), before, after, strict=True):
            with self.subTest(shared_ready_only=scoped):
                self.assertLessEqual(populated, empty + 128)

    def test_discovery_recovers_from_busy_snapshot_and_rechecks_sharing(self):
        self.share("control")
        self.other.attach("app_one")
        pending = self.other.enqueue("app_one", "mss_ui_act")
        self.live[3] = 999
        transaction = self.member._transaction
        attempts = []
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")

            def release_and_revoke_on_retry(*args, **kwargs):
                write = kwargs.get("write", True)
                attempts.append(write)
                if write:
                    writer.rollback()
                    self.owner.share("app_one", "private")
                return transaction(*args, **kwargs)

            with patch.object(self.member, "_transaction", side_effect=release_and_revoke_on_retry):
                self.assertEqual(self.member.list_instances(), [])

        self.assertEqual(attempts, [False, True])
        self.assertEqual(self.owner.app("app_one")["share_mode"], "private")
        receipt = self.owner.operation("app_one", pending["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"]), ("CANCELLED", "CALLER_LOST"))

    def test_discovery_indexes_are_added_when_opening_an_existing_database(self):
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.execute("DROP INDEX IF EXISTS apps_owner_order")
            legacy.execute("DROP INDEX IF EXISTS apps_shared_ready_order")
            legacy.execute("DROP INDEX IF EXISTS apps_shared_ready_owner_order")
            legacy.execute("DROP INDEX IF EXISTS connections_active_session")
            legacy.executemany("INSERT INTO connections VALUES(?,?,1,0)", (
                ("invalid-json", "{"),
                ("string-session", '{"pid":4,"birth":404,"windows_session":"1"}'),
            ))
            legacy.executemany("INSERT INTO apps VALUES(?,?,?,?,?)", (
                ("app_invalid", "invalid-json", "{}", "read", "READY"),
                ("app_string", "string-session", "{}", "read", "READY"),
            ))
            legacy.commit()
        self.share("read")
        running = self.running(self.owner)
        restarted = self.store("member", 2)
        self.assertEqual([row["app_id"] for row in restarted.list_instances()], ["app_one"])
        self.assertEqual(restarted.operation("app_one", running["operation_id"])["state"], "RUNNING")
        with closing(sqlite3.connect(self.path)) as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(apps)")}
            connection_indexes = {row[1] for row in db.execute("PRAGMA index_list(connections)")}
            self.assertEqual(db.execute("SELECT count(*) FROM connections WHERE active=1").fetchone()[0], 5)
        self.assertTrue({"apps_owner_order", "apps_shared_ready_order", "apps_shared_ready_owner_order"} <= indexes)
        self.assertIn("connections_active_session", connection_indexes)

    def test_discovery_keeps_own_history_and_sweeps_only_visible_shared_candidates(self):
        self.share("control")
        running = self.running(self.owner)
        self.owner.update_state("app_two", "CLOSED")
        self.member.publish("app_member", self.record(601))
        self.member.share("app_member", "read")
        self.live[4] = 404
        foreign = self.store("foreign", 4, session=2)
        foreign.publish("app_foreign", self.record(701))
        foreign.share("app_foreign", "read")

        own = self.owner.list_instances()
        self.assertEqual([(row["app_id"], row["state"]) for row in own],
                         [("app_member", "READY"), ("app_one", "READY"), ("app_two", "CLOSED")])
        self.assertEqual([row["app_id"] for row in self.member.list_instances()], ["app_member", "app_one"])
        self.live[1] = 999
        self.assertEqual([row["app_id"] for row in self.member.list_instances()], ["app_member"])
        # Verify the list itself committed the liveness sweep without invoking another sweep.
        with closing(sqlite3.connect(self.path)) as db:
            states = dict(db.execute("SELECT app_id, state FROM apps"))
            self.assertEqual(states["app_one"], "OWNER_LOST")
            self.assertEqual(states["app_two"], "CLOSED")
            self.assertEqual(states["app_foreign"], "READY")
            receipt = db.execute("SELECT state, code FROM operations WHERE operation_id=?",
                                 (running["operation_id"],)).fetchone()
            self.assertEqual(receipt, ("OUTCOME_UNKNOWN", "CALLER_LOST"))

    def test_downgrade_and_revoke_cancel_pending_work(self):
        self.share()
        pending = self.member.enqueue("app_one", "mss_ui_act")
        self.owner.share("app_one", "read")
        self.assertEqual(self.member.operation("app_one", pending["operation_id"])["state"], "CANCELLED")
        self.denied("CONTROL_REQUIRED", self.member.permission, "app_one", control=True)
        self.owner.share("app_one", "private")
        self.denied("NOT_ATTACHED", self.member.permission, "app_one")

    def test_detach_preserves_owner_and_cancels_only_members_queue(self):
        self.share()
        member_op = self.member.enqueue("app_one", "mss_ui_key")
        owner_op = self.owner.enqueue("app_one", "mss_ui_act")
        self.assertEqual(self.member.detach("app_one")["state"], "DETACHED")
        self.assertEqual(self.owner.operation("app_one", member_op["operation_id"])["state"], "CANCELLED")
        self.assertEqual(self.owner.operation("app_one", owner_op["operation_id"])["state"], "QUEUED")
        self.assertEqual(self.owner.app("app_one")["state"], "READY")
        self.denied("OWNER_CANNOT_DETACH", self.owner.detach, "app_one")

    def test_other_windows_session_cannot_attach(self):
        self.live[4] = 404
        other_session = self.store("other-session", 4, session=2)
        self.owner.share("app_one", "control")
        self.denied("SESSION_MISMATCH", other_session.attach, "app_one")

    def test_connection_id_cannot_be_reused_for_different_birth(self):
        self.live[1] = 909
        self.denied("CONNECTION_CONFLICT", self.store, "owner", 1)

    def test_owner_pid_reuse_blocks_attach_and_dispatch(self):
        self.owner.share("app_one", "control")
        self.live[1] = 999
        self.denied("APP_UNAVAILABLE", self.member.attach, "app_one")
        self.assertEqual(self.member.app("app_one")["state"], "OWNER_LOST")

    def test_retiring_participant_never_closes_owners_app(self):
        self.share()
        pending = self.member.enqueue("app_one", "mss_ui_drop")
        self.member.retire_connection()
        self.assertEqual(self.owner.app("app_one")["state"], "READY")
        self.assertEqual(self.owner.operation("app_one", pending["operation_id"])["state"], "CANCELLED")
        self.denied("CONNECTION_CLOSED", self.member.permission, "app_one")

    def test_retirement_releases_only_its_grants_and_keeps_operation_receipts(self):
        self.share()
        self.other.attach("app_one")
        self.owner.share("app_two", "read")
        self.member.attach("app_two")
        completed = self.running(self.member)
        prior = self.member.finish(completed["operation_id"], "DISPATCHED", "DISPATCHED")
        pending = self.member.enqueue("app_one", "mss_ui_type")
        with closing(sqlite3.connect(self.path)) as db:
            before = db.execute("SELECT identity,active,created_at FROM connections WHERE connection_id='member'").fetchone()

        self.member.retire_connection()
        self.member.retire_connection()

        with closing(sqlite3.connect(self.path)) as db:
            after = db.execute("SELECT identity,active,created_at FROM connections WHERE connection_id='member'").fetchone()
        self.assertEqual(after, (before[0], 0, before[2]))

        self.assertEqual(self.owner.operation("app_one", prior["operation_id"]), prior)
        waiting = self.owner.operation("app_one", pending["operation_id"])
        self.assertEqual((waiting["state"], waiting["code"]), ("CANCELLED", "CALLER_LOST"))
        for app_id, retained in (("app_one", {"owner", "other"}), ("app_two", {"owner"})):
            result = self.owner.participants(app_id)
            self.assertEqual({member["connection_id"] for member in result["participants"]}, retained)
            self.assertEqual(self.owner.app(app_id)["state"], "READY")
        self.assertEqual(self.other.permission("app_one", control=True), "control")
        self.denied("CONNECTION_CLOSED", self.member.permission, "app_one")
        self.denied("CONNECTION_CONFLICT", self.store, "member", 2)

    def test_retirement_rolls_back_memberships_and_receipts_on_failure(self):
        self.share()
        pending = self.member.enqueue("app_one", "mss_ui_type")
        transaction = self.member._transaction

        @contextmanager
        def fail_before_commit(*args, **kwargs):
            with transaction(*args, **kwargs) as db:
                yield db
                raise sqlite3.OperationalError("synthetic retirement commit refusal")

        with patch.object(self.member, "_transaction", side_effect=fail_before_commit):
            with self.assertRaises(sqlite3.OperationalError):
                self.member.retire_connection()

        self.assertEqual(self.member.permission("app_one", control=True), "control")
        self.assertEqual(self.owner.operation("app_one", pending["operation_id"]), pending)

    def test_retiring_owner_marks_unclosed_apps_lost_but_keeps_closed_receipt(self):
        self.share()
        self.owner.update_state("app_two", "CLOSED")
        self.owner.retire_connection()
        self.assertEqual(self.member.app("app_one")["state"], "OWNER_LOST")
        self.assertEqual(self.member.app("app_two")["state"], "CLOSED")
        self.denied("APP_UNAVAILABLE", self.member.enqueue, "app_one", "mss_ui_act")

    def test_retirement_skips_settled_owned_history_but_reconciles_active_tickets(self):
        self.share("control")
        participant_running = self.running(self.member)
        self.owner.update_state("app_one", "CLOSED")
        self.live[2] = 999

        self.other.publish("app_foreign", self.record(701))
        self.other.share("app_foreign", "control")
        self.owner.attach("app_foreign")
        foreign_pending = self.owner.enqueue("app_foreign", "mss_ui_act", timeout_ms=60000)

        with closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,'private','CLOSED')",
                           [(f"app_archive_{index}", self.owner.connection_id, "{}") for index in range(64)])
            db.execute("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                       "queued_at,deadline,effect) VALUES(?,?,'owner','mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')",
                       ("op_archive", "app_archive_0"))
            history = db.execute("SELECT * FROM apps WHERE app_id LIKE 'app_archive_%' ORDER BY app_id").fetchall()
            terminal = db.execute("SELECT * FROM operations WHERE operation_id='op_archive'").fetchone()
            db.commit()

        with patch.object(self.owner, "_sweep", wraps=self.owner._sweep) as sweep:
            self.owner.retire_connection()

        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM apps WHERE app_id LIKE 'app_archive_%' ORDER BY app_id").fetchall(),
                             history)
            self.assertEqual(db.execute("SELECT * FROM operations WHERE operation_id='op_archive'").fetchone(),
                             terminal)
            active_states = dict(db.execute("SELECT app_id,state FROM apps WHERE app_id NOT LIKE 'app_archive_%'"))
            self.assertEqual(active_states, {"app_one": "CLOSED", "app_two": "OWNER_LOST", "app_foreign": "READY"})
            for ticket, expected in (
                (participant_running, ("OUTCOME_UNKNOWN", "CALLER_LOST")),
                (foreign_pending, ("CANCELLED", "CALLER_LOST")),
            ):
                receipt = db.execute("SELECT state,code FROM operations WHERE operation_id=?",
                                     (ticket["operation_id"],)).fetchone()
                self.assertEqual(receipt, expected)
            retired_grant = db.execute("SELECT 1 FROM participants WHERE app_id='app_foreign' AND connection_id='owner'")
            self.assertIsNone(retired_grant.fetchone())
        self.assertCountEqual([call.args[1] for call in sweep.call_args_list], ["app_one", "app_two", "app_foreign"])

    def test_retirement_sql_ignores_owned_closed_history_and_unrelated_active_work(self):
        self.share("control")
        running = self.running(self.member)
        # A revoked membership does not make an already-dispatched result known.
        self.owner.share("app_one", "private")
        self.owner.update_state("app_one", "CLOSED")
        self.live[2] = 999

        self.other.publish("app_foreign", self.record(701))
        self.other.share("app_foreign", "control")
        self.owner.attach("app_foreign")
        foreign_ticket = self.owner.enqueue("app_foreign", "mss_ui_act", timeout_ms=60000)
        transaction = self.owner._transaction

        def measure_retirement():
            steps = 0

            def count_step():
                nonlocal steps
                steps += 1
                return 0

            @contextmanager
            def measure_then_rollback(*args, **kwargs):
                with transaction(*args, **kwargs) as db:
                    db.set_progress_handler(count_step, 1)
                    yield db
                    db.set_progress_handler(None, 0)
                    db.rollback()

            with patch.object(self.owner, "_transaction", side_effect=measure_then_rollback):
                self.owner.retire_connection()
            return steps

        before = measure_retirement()
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,'private','CLOSED')",
                           [(f"app_own_history_{i}", self.owner.connection_id, "{}") for i in range(2048)])
            db.execute("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                       "queued_at,deadline,effect) VALUES('op_own_history','app_own_history_0','owner',"
                       "'mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')")
            db.commit()
        after_history = measure_retirement()

        with closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,'private','READY')",
                           [(f"app_other_active_{i}", self.other.connection_id, "{}") for i in range(512)])
            db.executemany("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                           "queued_at,deadline,effect) VALUES(?,?,'other','mss_ui_act','RUNNING',1,2,'NOT_VERIFIED')",
                           [(f"op_other_active_{i}", f"app_other_active_{i}") for i in range(512)])
            db.commit()
        after_unrelated = measure_retirement()

        lost = [(f"app_lost_history_{i}", self.owner.connection_id, '{"evidence":"retained"}',
                 "private", "OWNER_LOST") for i in range(2048)]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,?,?)", lost)
            db.execute("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                       "queued_at,deadline,effect) VALUES('op_lost_history','app_lost_history_0','owner',"
                       "'mss_ui_act','OUTCOME_UNKNOWN',1,2,'OUTCOME_UNKNOWN')")
            lost_receipt = db.execute("SELECT * FROM operations WHERE operation_id='op_lost_history'").fetchone()
        after_lost = measure_retirement()

        self.owner.retire_connection()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM apps WHERE owner='owner' AND state='CLOSED'").fetchone()[0],
                             2049)
            self.assertEqual(db.execute("SELECT state FROM operations WHERE operation_id='op_own_history'").fetchone()[0],
                             "DISPATCHED")
            self.assertCountEqual(db.execute("SELECT * FROM apps WHERE app_id LIKE 'app_lost_history_%'").fetchall(),
                                  lost)
            self.assertEqual(db.execute("SELECT * FROM operations WHERE operation_id='op_lost_history'").fetchone(),
                             lost_receipt)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM operations WHERE connection_id='other' AND state='RUNNING'"
                                        ).fetchone()[0], 512)
            self.assertEqual(db.execute("SELECT state FROM apps WHERE app_id='app_two'").fetchone()[0], "OWNER_LOST")
            for ticket, state in ((running, "OUTCOME_UNKNOWN"), (foreign_ticket, "CANCELLED")):
                self.assertEqual(db.execute("SELECT state,code FROM operations WHERE operation_id=?",
                                            (ticket["operation_id"],)).fetchone(), (state, "CALLER_LOST"))
        print(f"Retirement SQLite VM instructions: before={before}, owned_history={after_history}, "
              f"owned_history_and_unrelated_active={after_unrelated}, plus_owner_lost={after_lost}")
        self.assertLessEqual(after_history, before + 300, (before, after_history))
        self.assertLessEqual(after_unrelated, after_history + 300, (after_history, after_unrelated))
        self.assertLessEqual(after_lost, after_unrelated + 300, (after_unrelated, after_lost))

    def test_repeat_retirement_and_readback_bound_settled_owner_lost_history(self):
        self.assertFalse(self.owner.retirement_confirmed(timeout=0.25))
        self.owner.retire_connection()
        connect = sqlite3.connect

        def measure(operation):
            steps = 0

            def tick():
                nonlocal steps
                steps += 1
                return 0

            def observe(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_progress_handler(tick, 1)
                return db

            with patch("mss_shared.sqlite3.connect", side_effect=observe):
                result = operation()
            return result, steps

        def confirm():
            return self.owner.retirement_confirmed(timeout=0.25)

        _, retire_before = measure(self.owner.retire_connection)
        confirmed, read_before = measure(confirm)
        self.assertTrue(confirmed)

        history_size = 2048
        with closing(connect(self.path)) as db, db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,'private','OWNER_LOST')",
                           ((f"old_loss_{index}", "owner", "{}") for index in range(history_size)))
        _, retire_after = measure(self.owner.retire_connection)
        confirmed, read_after = measure(confirm)
        self.assertTrue(confirmed)
        print(f"Retirement repeat and confirmation VM instructions: "
              f"write {retire_before}->{retire_after}, read {read_before}->{read_after}")
        self.assertLessEqual(retire_after, retire_before + 128)
        self.assertLessEqual(read_after, read_before + 128)

        with closing(connect(self.path)) as db:
            count, = db.execute("SELECT count(*) FROM apps WHERE owner='owner' AND state='OWNER_LOST'").fetchone()
        self.assertEqual(count, history_size + 2)
        for state in ("STARTING", "READY", "OUTCOME_UNKNOWN", "TRANSPORT_LOST", "CLEANUP_PENDING"):
            with self.subTest(state=state), closing(connect(self.path)) as db, db:
                db.execute("UPDATE apps SET state=? WHERE app_id='old_loss_0'", (state,))
            self.assertFalse(confirm(), state)

    def test_retirement_checks_active_tickets_on_owner_lost_and_closed_apps(self):
        self.share("control")
        lost_ticket = self.running(self.member, "app_one")
        self.owner.update_state("app_one", "OWNER_LOST")
        self.live[2] = 999

        self.owner.share("app_two", "control")
        self.other.attach("app_two")
        living_ticket = self.running(self.other, "app_two")
        self.owner.update_state("app_two", "CLOSED")

        with patch.object(self.owner, "_sweep", wraps=self.owner._sweep) as sweep:
            self.owner.retire_connection()
        self.assertCountEqual([call.args[1] for call in sweep.call_args_list], ["app_one", "app_two"])
        self.assertTrue(self.owner.retirement_confirmed(timeout=0.25))
        with closing(sqlite3.connect(self.path)) as db:
            lost = db.execute("SELECT state,code,effect FROM operations WHERE operation_id=?",
                              (lost_ticket["operation_id"],)).fetchone()
            living = db.execute("SELECT state,code,effect FROM operations WHERE operation_id=?",
                                (living_ticket["operation_id"],)).fetchone()
        self.assertEqual(lost, ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))
        self.assertEqual(living, ("RUNNING", None, "NOT_VERIFIED"))

    def test_retirement_index_migration_and_old_writer_transitions_are_atomic(self):
        path = self.path.with_name("existing-coordination.sqlite3")

        def open_owner():
            return Store(path, "owner", {"pid": 1, "birth": 101, "windows_session": 1},
                         lambda identity: self.live.get(identity["pid"]) == identity["birth"])

        # Model a database created before the retirement index existed.
        with patch.object(Store, "_ensure_retirement_index", return_value=None):
            old_writer = open_owner()
            old_writer.publish("app_history", self.record(701))
            old_writer.update_state("app_history", "CLOSED")
            old_writer.publish("app_legacy", self.record(702))
            first = self.running(old_writer, "app_legacy")
            second = old_writer.enqueue("app_legacy", "mss_ui_act", timeout_ms=60000)

        ensure_index = Store._ensure_retirement_index

        def interrupt_migration(db):
            ensure_index(db)
            raise sqlite3.OperationalError("synthetic initialization interruption")

        with patch.object(Store, "_ensure_retirement_index", side_effect=interrupt_migration):
            with self.assertRaisesRegex(sqlite3.OperationalError, "initialization interruption"):
                open_owner()

        with closing(sqlite3.connect(path)) as db:
            names = db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'active_owned_apps%' "
                               "OR name IN ('apps_unclosed_owner_order', 'apps_unsettled_owner_order')").fetchall()
            self.assertEqual(names, [])
            self.assertEqual(db.execute("SELECT state FROM operations ORDER BY sequence").fetchall(),
                             [("RUNNING",), ("QUEUED",)])

        open_owner()
        # Model the intermediate schema with the active-ticket table but only the old index.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP INDEX apps_unsettled_owner_order")
            selected = db.execute("SELECT app_id FROM apps INDEXED BY apps_unclosed_owner_order "
                                  "WHERE owner='owner' AND state<>'CLOSED'").fetchall()
            self.assertEqual(selected, [("app_legacy",)])

        upgraded = open_owner()
        with closing(sqlite3.connect(path)) as db:
            selected = db.execute("SELECT app_id FROM apps INDEXED BY apps_unsettled_owner_order "
                                  "WHERE owner='owner' AND state<>'CLOSED' AND state<>'OWNER_LOST'").fetchall()
            self.assertEqual(selected, [("app_legacy",)])

        def indexed(db):
            return [tuple(row) for row in db.execute(
                "SELECT owner,app_id FROM active_owned_apps ORDER BY owner,app_id")]

        with upgraded._transaction(write=False) as db:
            self.assertEqual(indexed(db), [("owner", "app_legacy")])
        old_writer.finish(first["operation_id"], "APPLIED")
        with upgraded._transaction(write=False) as db:
            self.assertEqual(indexed(db), [("owner", "app_legacy")])

        # Closing the last ticket and its derived index entry is one transaction.
        with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic rollback"):
            with upgraded._transaction() as db:
                db.execute("DELETE FROM operations WHERE operation_id=?", (second["operation_id"],))
                self.assertEqual(indexed(db), [])
                raise sqlite3.OperationalError("synthetic rollback")
        with open_owner()._transaction(write=False) as db:
            self.assertEqual(indexed(db), [("owner", "app_legacy")])
            self.assertEqual(db.execute("SELECT state FROM operations WHERE operation_id=?",
                                        (second["operation_id"],)).fetchone()[0], "QUEUED")

        old_writer.update_state("app_legacy", "CLOSED")
        # The old positional apps INSERT and the existing operation INSERT still work.
        old_writer.publish("app_later", self.record(703))
        later = old_writer.enqueue("app_later", "mss_ui_act", timeout_ms=60000)
        with upgraded._transaction(write=False) as db:
            self.assertEqual(indexed(db), [("owner", "app_later")])
            self.assertEqual(db.execute("SELECT state FROM operations WHERE operation_id=?",
                                        (second["operation_id"],)).fetchone()[0], "CANCELLED")

        upgraded.retire_connection()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(indexed(db), [])
            self.assertEqual(db.execute("SELECT state,code FROM operations WHERE operation_id=?",
                                        (later["operation_id"],)).fetchone(), ("CANCELLED", "CALLER_LOST"))
            self.assertEqual(dict(db.execute("SELECT app_id,state FROM apps")),
                             {"app_history": "CLOSED", "app_legacy": "CLOSED", "app_later": "OWNER_LOST"})

    @unittest.skipUnless(sys.platform == "win32", "Windows process identity")
    def test_abrupt_windows_owner_exit_preserves_receipts_and_refuses_takeover(self):
        path = self.path.with_name("native-owner-exit.sqlite3")
        member_identity = process_identity(os.getpid())
        member = Store(path, "observer", member_identity, is_live)
        member.publish("app_neighbor", self.record(os.getpid()))
        child_source = """
import json
import os
import sys

sys.path.insert(0, sys.argv[1])
from mss_process import is_live, process_identity
from mss_shared import Store

identity = process_identity(os.getpid())
owner = Store(sys.argv[2], "original-owner", identity, is_live)
owner.publish("app_owned", {"profile": "fixture", "state": "READY"})
owner.share("app_owned", "control")
observer = Store(sys.argv[2], "observer", process_identity(int(sys.argv[3])), is_live)
observer.attach("app_owned")
running = owner.enqueue("app_owned", "mss_ui_act", timeout_ms=60000)
assert owner.wait_turn(running["operation_id"])["state"] == "RUNNING"
waiting = observer.enqueue("app_owned", "mss_ui_type", timeout_ms=60000)
assert observer.require_observation_access("app_owned") == ("READY", True)
print(json.dumps({"identity": identity, "running": running["operation_id"],
                  "waiting": waiting["operation_id"]}), flush=True)
os._exit(23)
"""
        child = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child_source,
             str(Path(__file__).resolve().parents[1] / "tools"), str(path), str(os.getpid())],
            capture_output=True, check=False, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(child.returncode, 23, child.stderr.decode(errors="replace"))
        receipts = json.loads(child.stdout)
        identity = receipts["identity"]
        self.assertNotEqual(identity["pid"], member_identity["pid"])
        self.assertEqual(identity["windows_session"], member_identity["windows_session"])
        self.assertFalse(is_live(identity))

        # The read-only authorization sees the lost owner even before the first sweep.
        self.denied("OWNER_LOST", member.require_observation_access, "app_owned")
        self.assertEqual(member.app("app_owned", require_access=True)["state"], "OWNER_LOST")
        running = member.operation("app_owned", receipts["running"])
        waiting = member.operation("app_owned", receipts["waiting"])
        self.assertEqual((running["state"], running["code"], running["effect"]),
                         ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))
        self.assertEqual((waiting["state"], waiting["code"], waiting["started_at"]),
                         ("CANCELLED", "OWNER_LOST", None))
        self.denied("APP_UNAVAILABLE", member.enqueue, "app_owned", "mss_ui_act")
        self.denied("OWNER_REQUIRED", member.enqueue, "app_owned", "mss_close_app")
        self.denied("CONNECTION_CONFLICT", Store, path, "original-owner", member_identity, is_live)
        self.assertEqual(member.operation("app_owned", receipts["running"]), running)
        self.assertEqual(member.operation("app_owned", receipts["waiting"]), waiting)
        self.assertEqual(member.app("app_neighbor", require_access=True)["state"], "READY")
        self.assertEqual(member.operations("app_neighbor"), [])

    def test_first_observation_keeps_owner_loss_and_unknown_operation_distinct(self):
        self.share()
        running = self.running(self.owner)
        pending = self.member.enqueue("app_one", "mss_ui_type")
        self.live[1] = 999

        self.assertEqual(self.member.app("app_one")["state"], "OWNER_LOST")
        receipt = self.member.operation("app_one", running["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"]), ("OUTCOME_UNKNOWN", "CALLER_LOST"))
        cancelled = self.member.operation("app_one", pending["operation_id"])
        self.assertEqual((cancelled["state"], cancelled["code"]), ("CANCELLED", "OWNER_LOST"))
        self.denied("APP_UNAVAILABLE", self.member.enqueue, "app_one", "mss_ui_type")

    def test_late_unknown_receipt_does_not_overwrite_owner_loss_or_closed_app(self):
        for app_id, terminal in (("app_one", "CLOSED"), ("app_two", "OWNER_LOST")):
            with self.subTest(app_id=app_id, terminal=terminal):
                self.owner.share(app_id, "control")
                self.member.attach(app_id)
                running = self.running(self.member, app_id=app_id)
                if terminal == "CLOSED":
                    self.owner.update_state(app_id, "CLOSED")
                else:
                    self.owner.retire_connection()

                receipt = self.member.finish(running["operation_id"], "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN")
                self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
                # A subsequent sweep could mask the overwrite if the owner was lost.
                with closing(sqlite3.connect(self.path)) as db:
                    state = db.execute("SELECT state FROM apps WHERE app_id=?", (app_id,)).fetchone()[0]
                self.assertEqual(state, terminal)

    def test_queued_owner_close_survives_unknown_finish_and_recovery(self):
        for app_id, recover in (("app_one", False), ("app_two", True)):
            with self.subTest(app_id=app_id, recover=recover):
                self.owner.share(app_id, "control")
                self.member.attach(app_id)
                running = self.running(self.member, app_id=app_id)
                pending = self.member.enqueue(app_id, "mss_ui_type")
                close_op = self.owner.enqueue(app_id, "mss_close_app")

                if recover:
                    receipt = self.member.recover_operation(running["operation_id"], dispatched=True)
                else:
                    receipt = self.member.finish(running["operation_id"], "OUTCOME_UNKNOWN")
                self.assertEqual(receipt["state"], "OUTCOME_UNKNOWN")
                cancelled = self.member.operation(app_id, pending["operation_id"])
                self.assertEqual((cancelled["state"], cancelled["code"]), ("CANCELLED", "OUTCOME_UNKNOWN"))
                self.denied("OWNER_REQUIRED", self.member.enqueue, app_id, "mss_close_app")
                self.assertEqual(self.owner.wait_turn(close_op["operation_id"])["state"], "RUNNING")
                self.owner.finish(close_op["operation_id"], "APPLIED")

    def test_queued_owner_close_does_not_preempt_running_operation(self):
        running = self.running()
        close_op = self.owner.enqueue("app_one", "mss_close_app", timeout_ms=10)
        result = self.owner.wait_turn(close_op["operation_id"])
        self.assertEqual((result["state"], result["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "RUNNING")

    def test_deadline_includes_initial_sqlite_admission(self):
        transaction = self.owner._transaction

        def slow_admission(timeout=5):
            self.assertLessEqual(timeout, 0.04)
            clock.return_value += 0.07
            return transaction(timeout)

        with patch("mss_shared.monotonic", return_value=100.0) as clock:
            with patch.object(self.owner, "_transaction", side_effect=slow_admission):
                self.denied("DEADLINE_EXPIRED", self.owner.enqueue, "app_one", "mss_ui_act", timeout_ms=40)
        self.assertEqual(self.owner.operations("app_one"), [])

    def test_writer_contention_does_not_extend_accepted_ticket_deadline(self):
        running = self.running()
        waiting_close = self.owner.enqueue("app_one", "mss_close_app", timeout_ms=80)
        operation_id = waiting_close["operation_id"]

        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            started = monotonic()
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.owner.wait_turn(operation_id)
            wait_seconds = monotonic() - started
            self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            stored = writer.execute("SELECT state, started_at FROM operations WHERE operation_id=?", (operation_id,))
            self.assertEqual(stored.fetchone(), ("QUEUED", None))

        expired = self.owner.wait_turn(operation_id)
        self.assertEqual((expired["state"], expired["code"], expired["started_at"]),
                         ("CANCELLED", "DEADLINE_EXPIRED", None))
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "RUNNING")
        self.owner.finish(running["operation_id"], "APPLIED")
        new_close = self.owner.enqueue("app_one", "mss_close_app")
        self.assertEqual(self.owner.wait_turn(new_close["operation_id"])["state"], "RUNNING")
        self.assertLess(wait_seconds, 0.75, "queue wait used SQLite's default lock budget")

    def test_recovery_classifies_exact_expired_queued_ticket_without_touching_running(self):
        running = self.running()
        with patch("mss_shared.monotonic", return_value=100.0) as clock:
            pending = self.owner.enqueue("app_one", "mss_close_app", timeout_ms=40)
            clock.return_value = 100.1
            receipt = self.owner.recover_operation(pending["operation_id"], dispatched=False)
        expected = ("CANCELLED", "DEADLINE_EXPIRED", "NOT_APPLIED", None)
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"], receipt["started_at"]), expected)
        self.assertEqual(self.owner.wait_turn(pending["operation_id"]), receipt)
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "RUNNING")

    def test_exclusive_writer_blocks_ticket_lookup_without_default_wait(self):
        ticket = self.owner.enqueue("app_one", "mss_ui_act", timeout_ms=1000)
        operation_id = ticket["operation_id"]
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            started = monotonic()
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.owner.wait_turn(operation_id)
            wait_seconds = monotonic() - started
            self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            stored = writer.execute("SELECT state, started_at FROM operations WHERE operation_id=?", (operation_id,))
            self.assertEqual(stored.fetchone(), ("QUEUED", None))
        self.assertLess(wait_seconds, 0.75, "ticket lookup used SQLite's default lock budget")

    def test_claim_refuses_admission_with_a_different_stored_identity(self):
        ticket = self.owner.enqueue("app_one", "mss_ui_act", timeout_ms=1000)
        for field, different in (("app_id", "other_app"), ("tool", "mss_close_app"),
                                 ("sequence", ticket["sequence"] + 1), ("deadline", ticket["deadline"] + 10)):
            with self.subTest(field=field), self.assertRaises(SharedError) as caught:
                self.owner.wait_turn(ticket["operation_id"], admission=ticket | {field: different})
            self.assertEqual(caught.exception.code, "OPERATION_IDENTITY_UNVERIFIED")
            self.assertEqual(self.owner.operation("app_one", ticket["operation_id"]), ticket)
        claimed = self.owner.wait_turn(ticket["operation_id"], admission=ticket)
        self.assertEqual(claimed["state"], "RUNNING")
        self.assertEqual(claimed["deadline"], ticket["deadline"])

    def test_expiry_between_reauthorization_and_claim_does_not_dispatch(self):
        authorize = self.owner._authorize
        with patch("mss_shared.monotonic", return_value=100.0) as clock:
            pending = self.owner.enqueue("app_one", "mss_ui_act", timeout_ms=40)

            def slow_authorize(*args, **kwargs):
                result = authorize(*args, **kwargs)
                clock.return_value += 0.07
                return result

            for _ in range(128):
                newer = self.owner.enqueue("app_one", "mss_ui_act")
                self.owner.cancel("app_one", newer["operation_id"])
            with patch.object(self.owner, "_authorize", side_effect=slow_authorize):
                expired = self.owner.wait_turn(pending["operation_id"])
        self.assertEqual((expired["state"], expired["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertIsNone(expired["started_at"])
        with closing(sqlite3.connect(self.path)) as db:
            count = db.execute("SELECT count(*) FROM operations WHERE app_id='app_one' AND state='CANCELLED'").fetchone()[0]
        self.assertEqual(count, 128)
        self.assertEqual(self.owner.operation("app_one", pending["operation_id"]), expired)
        valid = self.running()
        self.assertGreater(valid["sequence"], expired["sequence"])

    def test_fifo_between_two_connections_and_distinct_operation_ids(self):
        self.share()
        first = self.running(self.owner)
        second = self.member.enqueue("app_one", "mss_ui_type")
        third = self.owner.enqueue("app_one", "mss_ui_key")
        self.assertEqual(len({v["operation_id"] for v in (first, second, third)}), 3)
        completed = []

        def dispatch(store, op):
            state = store.wait_turn(op["operation_id"])
            if state["state"] == "RUNNING":
                completed.append(state["operation_id"])
                store.finish(state["operation_id"], "APPLIED")

        threads = [Thread(target=dispatch, args=(self.member, second)), Thread(target=dispatch, args=(self.owner, third))]
        for thread in threads:
            thread.start()
        sleep(0.04)
        self.assertEqual(completed, [])
        self.owner.finish(first["operation_id"], "APPLIED")
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(completed, [second["operation_id"], third["operation_id"]])
        self.assertTrue(all(op["state"] == "APPLIED" for op in self.owner.operations("app_one")))

    def test_other_app_dispatches_while_first_has_running_and_queued_work(self):
        first = self.running()
        self.owner.enqueue("app_one", "mss_ui_key")
        other = self.running(app_id="app_two")
        self.owner.finish(other["operation_id"], "APPLIED")
        self.assertEqual(self.owner.operation("app_one", first["operation_id"])["state"], "RUNNING")

    def test_queue_capacity_counts_pending_and_returns_queue_full(self):
        limited = self.store("owner", 1, queue_limit=2)
        self.running(limited)
        limited.enqueue("app_one", "mss_ui_act")
        limited.enqueue("app_one", "mss_ui_act")
        self.denied("QUEUE_FULL", limited.enqueue, "app_one", "mss_ui_act")
        self.assertEqual(len(limited.operations("app_one")), 3)

    def test_deadline_cancels_queued_action_and_never_dispatches_later(self):
        first = self.running()
        pending = self.owner.enqueue("app_one", "mss_ui_type", timeout_ms=10)
        sleep(0.03)
        self.assertEqual(self.owner.wait_turn(pending["operation_id"])["state"], "CANCELLED")
        self.owner.finish(first["operation_id"], "APPLIED")
        self.assertEqual(self.owner.wait_turn(pending["operation_id"])["state"], "CANCELLED")

    def test_wall_clock_rollback_cannot_extend_monotonic_queue_deadline(self):
        first = self.running()
        pending = self.owner.enqueue("app_one", "mss_ui_type", timeout_ms=10)
        self.assertEqual(pending["deadline_clock"], "monotonic")
        with patch("mss_shared.time", return_value=0):
            sleep(0.03)
            expired = self.owner.wait_turn(pending["operation_id"])
        self.assertEqual(expired["state"], "CANCELLED")
        self.assertEqual(expired["code"], "DEADLINE_EXPIRED")
        self.assertEqual(expired["completed_at"], 0)
        self.owner.finish(first["operation_id"], "APPLIED")
        self.assertEqual(self.owner.wait_turn(pending["operation_id"])["state"], "CANCELLED")
        self.assertTrue(all(op["deadline_clock"] == "monotonic" for op in self.owner.operations("app_one")))

    def test_expired_cancel_keeps_same_cause_as_an_earlier_status_read(self):
        self.share()
        running = self.running(self.member)
        with patch("mss_shared.monotonic", return_value=100.0) as clock:
            cancel_first = self.member.enqueue("app_one", "mss_ui_act", timeout_ms=40)
            status_first = self.member.enqueue("app_one", "mss_ui_act", timeout_ms=40)
            still_live = self.member.enqueue("app_one", "mss_ui_act", timeout_ms=1000)
            clock.return_value = 100.1

            cancelled = self.owner.cancel("app_one", cancel_first["operation_id"])
            observed = self.owner.operation("app_one", status_first["operation_id"])
            cancelled_after_status = self.member.cancel("app_one", status_first["operation_id"])
            live_cancellation = self.member.cancel("app_one", still_live["operation_id"])
            for op in (cancel_first, status_first):
                expired = self.member.wait_turn(op["operation_id"])
                self.assertEqual((expired["state"], expired["code"], expired["started_at"]),
                                 ("CANCELLED", "DEADLINE_EXPIRED", None))
            self.denied("CANNOT_CANCEL", self.owner.cancel, "app_one", running["operation_id"])

        self.assertEqual((cancelled["state"], cancelled["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertEqual(cancelled_after_status, observed)
        self.assertEqual((live_cancellation["state"], live_cancellation["code"]),
                         ("CANCELLED", "CANCELLED_BY_CALLER"))
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "RUNNING")

    def test_only_queued_actions_can_be_cancelled(self):
        self.share()
        running = self.running(self.member)
        queued = self.member.enqueue("app_one", "mss_ui_act")
        self.assertEqual(self.owner.cancel("app_one", queued["operation_id"])["state"], "CANCELLED")
        self.denied("CANNOT_CANCEL", self.owner.cancel, "app_one", running["operation_id"])

    def test_other_participant_cannot_cancel_or_finish_operation(self):
        self.share()
        self.other.attach("app_one")
        pending = self.member.enqueue("app_one", "mss_ui_act")
        self.denied("OPERATION_OWNER_REQUIRED", self.other.cancel, "app_one", pending["operation_id"])
        self.denied("OPERATION_OWNER_REQUIRED", self.other.wait_turn, pending["operation_id"])
        self.member.wait_turn(pending["operation_id"])
        self.denied("OPERATION_OWNER_REQUIRED", self.owner.finish, pending["operation_id"], "APPLIED")

    def test_unknown_result_quarantines_without_replay(self):
        first = self.running()
        pending = self.owner.enqueue("app_one", "mss_ui_act")
        self.owner.finish(first["operation_id"], "OUTCOME_UNKNOWN", code="TRANSPORT_LOST", effect="OUTCOME_UNKNOWN")
        self.assertEqual(self.owner.app("app_one")["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.owner.wait_turn(pending["operation_id"])["state"], "CANCELLED")
        self.denied("OUTCOME_UNKNOWN", self.owner.enqueue, "app_one", "mss_ui_act")
        self.denied("RECOVERY_REQUIRED", self.owner.update_state, "app_one", "READY")
        self.assertEqual(len(self.owner.operations("app_one")), 2)

    def test_dead_running_caller_is_unknown_and_dead_queued_caller_is_cancelled(self):
        self.share()
        running = self.running(self.member)
        queued = self.member.enqueue("app_one", "mss_ui_act")
        self.live[2] = 999
        observed = self.owner.operations("app_one")
        states = {op["operation_id"]: op["state"] for op in observed}
        self.assertEqual(states[running["operation_id"]], "OUTCOME_UNKNOWN")
        self.assertEqual(states[queued["operation_id"]], "CANCELLED")
        self.assertEqual(self.owner.app("app_one")["state"], "OUTCOME_UNKNOWN")

    def test_owner_can_close_quarantined_app_but_control_member_cannot(self):
        self.share()
        op = self.running()
        self.owner.finish(op["operation_id"], "OUTCOME_UNKNOWN")
        self.denied("OWNER_REQUIRED", self.member.enqueue, "app_one", "mss_close_app")
        closing = self.owner.enqueue("app_one", "mss_close_app")
        self.assertEqual(self.owner.wait_turn(closing["operation_id"])["state"], "RUNNING")
        self.owner.finish(closing["operation_id"], "APPLIED")
        self.owner.update_state("app_one", "CLOSED")
        self.assertEqual(self.member.app("app_one")["state"], "CLOSED")

    def test_transfer_is_target_queued_and_source_has_no_nested_ticket(self):
        self.share()
        transfer = self.owner.enqueue("app_one", "mss_transfer_fragment")
        independent = self.running(app_id="app_two")
        self.assertEqual(self.owner.wait_turn(transfer["operation_id"])["state"], "RUNNING")
        self.owner.finish(transfer["operation_id"], "APPLIED", effect="VERIFIED")
        self.owner.finish(independent["operation_id"], "APPLIED")

    def test_failed_action_does_not_quarantine_and_raw_ack_is_not_verified(self):
        failed = self.running()
        self.owner.finish(failed["operation_id"], "FAILED", code="UNSUPPORTED", effect="NOT_APPLIED")
        self.assertEqual(self.owner.app("app_one")["state"], "READY")
        next_op = self.running()
        finished = self.owner.finish(next_op["operation_id"], "APPLIED")
        self.assertEqual(finished["effect"], "NOT_VERIFIED")
        self.denied("OPERATION_NOT_RUNNING", self.owner.finish, next_op["operation_id"], "APPLIED")

    def test_operation_lookup_cannot_cross_app_boundary(self):
        pending = self.owner.enqueue("app_one", "mss_ui_act")
        self.denied("UNKNOWN_OPERATION", self.owner.operation, "app_two", pending["operation_id"])

    def test_journal_is_bounded_and_does_not_store_command_arguments(self):
        for _ in range(132):
            op = self.running()
            self.owner.finish(op["operation_id"], "APPLIED")
        self.assertEqual(len(self.owner.operations("app_one")), 128)
        with closing(sqlite3.connect(self.path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(operations)")}
        self.assertNotIn("arguments", columns)
        self.denied("INVALID_ARGUMENT", self.owner.publish, "app_payload", {"text": "private document"})
        self.denied("INVALID_ARGUMENT", self.owner.finish, "missing", "FAILED", code="private document")
        self.assertNotIn("private document", self.path.read_bytes().decode("utf-8", errors="ignore"))

    def test_terminal_writes_keep_limits_and_receipts_before_a_read_sweep(self):
        actions = (
            ("cancel", "CANCELLED_BY_CALLER"),
            ("recover", "COORDINATION_UNAVAILABLE"),
            ("recover_running", "COORDINATION_UNAVAILABLE"),
            ("share_read", "CONTROL_REVOKED"),
            ("share_private", "SHARE_REVOKED"),
            ("detach", "DETACHED"),
            ("close", "CLOSED"),
            ("eof", "CONNECTION_CLOSING"),
        )
        for index, (action, cause) in enumerate(actions):
            with self.subTest(action=action):
                app_id = f"app_limit_{index}"
                self.owner.publish(app_id, self.record(700 + index))
                self.owner.share(app_id, "control")
                self.member.attach(app_id)
                pending = self.member.enqueue(app_id, "mss_ui_act")
                op_id = pending["operation_id"]
                other = self.owner.enqueue(app_id, "mss_close_app")["operation_id"]
                if action == "recover_running":
                    self.assertEqual(self.member.wait_turn(op_id)["state"], "RUNNING")

                with closing(sqlite3.connect(self.path)) as db:
                    db.executemany("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                                   "queued_at,deadline,effect) VALUES(?,?,?,?,?,?,?,?)",
                                   [(f"op_history_{index}_{ordinal}", app_id, self.owner.connection_id,
                                     "mss_ui_act", "DISPATCHED", 1.0, 2.0, "NOT_VERIFIED")
                                    for ordinal in range(128)])
                    db.commit()

                mutations = {
                    "cancel": lambda: self.owner.cancel(app_id, op_id),
                    "recover": lambda: self.member.recover_operation(op_id, dispatched=False),
                    "recover_running": lambda: self.member.recover_operation(op_id, dispatched=True),
                    "share_read": lambda: self.owner.share(app_id, "read"),
                    "share_private": lambda: self.owner.share(app_id, "private"),
                    "detach": lambda: self.member.detach(app_id),
                    "close": lambda: self.owner.update_state(app_id, "CLOSED"),
                    "eof": self.member.cancel_pending,
                }
                mutations[action]()

                with closing(sqlite3.connect(self.path)) as db:
                    rows = db.execute("SELECT operation_id,state,code FROM operations WHERE app_id=?",
                                      (app_id,)).fetchall()
                receipts = {key: (state, code) for key, state, code in rows}
                terminal = [(state, code) for _, state, code in rows if state not in {"QUEUED", "RUNNING"}]
                self.assertEqual(len(terminal), 128)
                expected = "OUTCOME_UNKNOWN" if action == "recover_running" else "CANCELLED"
                self.assertEqual(receipts[op_id], (expected, cause))
                self.assertEqual(receipts[other], ("CANCELLED", "CLOSED") if action == "close" else ("QUEUED", None))
                # Leave earlier scenarios without live member work for the EOF check.
                if action != "close":
                    self.owner.cancel(app_id, other)

    def test_prune_limits_sql_work_at_cap_and_keeps_exact_protected_receipts(self):
        active = self.running()
        neighbor = self.running(app_id="app_two")
        recorded = self.owner.finish(neighbor["operation_id"], "DISPATCHED", "DISPATCHED")
        history = [(f"op_history_{index}", -2 * (index + 1)) for index in range(128)]

        def seed(db, rows):
            db.executemany(
                "INSERT INTO operations(operation_id,sequence,app_id,connection_id,tool,state,"
                "queued_at,deadline,effect) VALUES(?,?,'app_one','owner','mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')",
                rows,
            )

        def terminal_ids(db):
            return [row["operation_id"] for row in db.execute(
                "SELECT operation_id FROM operations WHERE app_id='app_one' AND state='DISPATCHED' "
                "ORDER BY sequence DESC"
            )]

        protected = (history[-1][0], history[0][0])
        with self.owner._transaction() as db:
            seed(db, history)
            steps = 0

            def tick():
                nonlocal steps
                steps += 1
                return 0

            db.set_progress_handler(tick, 1)
            try:
                self.owner._prune(db, "app_one", protected)
            finally:
                db.set_progress_handler(None, 0)
            self.assertLess(steps, 3000, steps)
            self.assertEqual(terminal_ids(db), [key for key, _ in history])

            overflow = [("op_old", -257), ("op_new", 1000)]
            seed(db, overflow)
            self.owner._prune(db, "app_one", protected)
            expected = ["op_new", *[key for key, _ in history[:-2]], protected[0]]
            self.assertEqual(terminal_ids(db), expected)

            seed(db, [("op_extra", 1001)])
            self.owner._prune(db, "app_one", expected)
            self.assertEqual(terminal_ids(db), expected)
            self.assertEqual(self.owner._operation(db, active["operation_id"])["state"], "RUNNING")
            self.assertEqual(self.owner._operation(db, neighbor["operation_id"]), recorded)

    def test_late_completion_remains_readable_after_newer_cancellations(self):
        running = self.running()
        for _ in range(128):
            newer = self.owner.enqueue("app_one", "mss_ui_act")
            self.owner.cancel("app_one", newer["operation_id"])
        operation_id = running["operation_id"]
        finished = self.owner.finish(operation_id, "DISPATCHED", "DISPATCHED")
        self.assertEqual(finished["state"], "DISPATCHED")
        self.assertEqual(self.owner.operation("app_one", operation_id), finished)
        self.assertEqual(self.owner.recover_operation(operation_id, dispatched=True), finished)
        self.assertEqual(len(self.owner.operations("app_one")), 128)
        following = self.owner.enqueue("app_one", "mss_ui_act")
        self.assertEqual(self.owner.wait_turn(following["operation_id"])["state"], "RUNNING")

    def test_caller_loss_preserves_old_running_receipt_for_status_and_list(self):
        ids = {}
        for app_id in ("app_one", "app_two"):
            self.owner.share(app_id, "control")
            self.member.attach(app_id)
            ids[app_id] = self.running(app_id=app_id)["operation_id"]
            for _ in range(128):
                newer = self.owner.enqueue(app_id, "mss_ui_act")
                self.owner.cancel(app_id, newer["operation_id"])
        self.live[1] = 999

        receipt = self.member.operation("app_one", ids["app_one"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"))
        listed = self.member.operations("app_two")
        self.assertEqual(listed[0]["operation_id"], ids["app_two"])
        self.assertEqual((listed[0]["state"], listed[0]["code"]), ("OUTCOME_UNKNOWN", "CALLER_LOST"))
        self.assertEqual(len(listed), 128)
        self.assertEqual(self.member.operation("app_two", ids["app_two"]), listed[0])
        self.assertEqual(self.member.operation("app_one", ids["app_one"]), receipt)
        self.assertEqual(len(self.member.operations("app_one")), 128)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM apps ORDER BY app_id").fetchall(),
                             [("OWNER_LOST",), ("OWNER_LOST",)])

    def test_wait_turn_retains_expiry_and_newly_lost_running_receipt(self):
        self.share()
        with patch("mss_shared.monotonic", return_value=10):
            running = self.running()
            pending = self.member.enqueue("app_one", "mss_ui_act")
            neighbor = self.running(app_id="app_two")
            for _ in range(128):
                newer = self.owner.enqueue("app_one", "mss_ui_act")
                self.owner.cancel("app_one", newer["operation_id"])
        self.live[1] = 999
        with patch("mss_shared.monotonic", return_value=30):
            expired = self.member.wait_turn(pending["operation_id"])
            receipt = self.member.operation("app_one", running["operation_id"])
            self.assertEqual(self.member.operation("app_one", pending["operation_id"]), expired)
            self.assertEqual(len(self.member.operations("app_one")), 128)
        self.assertEqual((expired["state"], expired["code"]), ("CANCELLED", "DEADLINE_EXPIRED"))
        self.assertEqual((receipt["state"], receipt["code"]), ("OUTCOME_UNKNOWN", "CALLER_LOST"))
        with closing(sqlite3.connect(self.path)) as db:
            state = db.execute("SELECT state FROM operations WHERE operation_id=?",
                               (neighbor["operation_id"],)).fetchone()[0]
        self.assertEqual(state, "RUNNING")

    def test_app_id_cannot_be_republished_or_reopened(self):
        self.denied("APP_EXISTS", self.member.publish, "app_one", self.record(999))
        self.owner.update_state("app_one", "CLOSED")
        self.denied("RECOVERY_REQUIRED", self.owner.update_state, "app_one", "READY")

    def test_actual_router_metadata_preserves_bindings_without_credentials(self):
        record = self.record(700) | {
            "windows_session_id": 1,
            "os_identity": {"pid": 700, "birth": 123456, "image": "C:\\admitted\\app.exe", "windows_session": 1},
            "identity": {"app_pid": 700, "app_birth_utc": "2026-11-07T07:00:00Z",
                         "app_image": "C:\\admitted\\app.exe", "session_id": "owned-launch-uuid"},
            "native_tools": ["ui__status", "ui__ui", "ui__ui_act"],
        }
        published = self.owner.publish("app_router", record)
        self.assertEqual(published["os_identity"], record["os_identity"])
        self.assertEqual(published["identity"], record["identity"])
        self.assertEqual(published["native_tools"], record["native_tools"])
        self.denied("INVALID_ARGUMENT", self.owner.publish, "app_token", record | {"token": "never publish"})

    def test_control_revocation_during_running_does_not_promise_rollback(self):
        self.share()
        running = self.running(self.member)
        self.owner.share("app_one", "read")
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "RUNNING")
        self.member.finish(running["operation_id"], "APPLIED")
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "APPLIED")
        self.denied("CONTROL_REQUIRED", self.member.enqueue, "app_one", "mss_ui_act")

    def test_private_revocation_keeps_inflight_receipt_but_blocks_further_access(self):
        self.share()
        running = self.running(self.member)
        self.owner.share("app_one", "private")
        self.member.finish(running["operation_id"], "APPLIED")
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "APPLIED")
        self.denied("NOT_ATTACHED", self.member.permission, "app_one")

    def test_revoked_running_caller_crash_is_unknown_without_retry(self):
        self.share()
        running = self.running(self.member)
        self.owner.share("app_one", "private")
        self.live.pop(2)
        self.assertEqual(self.owner.operation("app_one", running["operation_id"])["state"], "OUTCOME_UNKNOWN")
        self.denied("OUTCOME_UNKNOWN", self.owner.enqueue, "app_one", "mss_ui_act")
        self.assertEqual(len(self.owner.operations("app_one")), 1)

    def test_shutdown_sql_work_is_independent_of_unrelated_terminal_history(self):
        self.share()
        self.other.attach("app_one")
        close = self.owner.enqueue("app_one", "mss_close_app")
        self.owner.enqueue("app_one", "mss_ui_act")
        first_member = self.member.enqueue("app_one", "mss_ui_act")
        connect = sqlite3.connect

        def measure(action):
            steps = 0

            def count_step():
                nonlocal steps
                steps += 1
                return 0

            def observed_connect(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_progress_handler(count_step, 1)
                return db

            with patch("mss_shared.sqlite3.connect", side_effect=observed_connect):
                result = action()
            return steps, result

        before_cancel, result = measure(self.owner.cancel_pending)
        self.assertEqual(result["cancelled"], 1)
        before_retire, _ = measure(self.member.retire_connection)
        self.assertEqual(self.owner.operation("app_one", first_member["operation_id"])["code"], "CALLER_LOST")

        archive = self.store("archive", 1)
        history_apps = [f"app_finished_{index}" for index in range(16)]
        history = [(f"op_history_{index}_{ticket}", app_id, archive.connection_id,
                    "mss_ui_act", "DISPATCHED", 1.0, 2.0, "NOT_VERIFIED")
                   for index, app_id in enumerate(history_apps) for ticket in range(64)]
        with closing(connect(self.path)) as db:
            db.executemany("INSERT INTO apps VALUES(?,?,?,'private','CLOSED')",
                           [(app_id, archive.connection_id, "{}") for app_id in history_apps])
            db.executemany("INSERT INTO operations(operation_id,app_id,connection_id,tool,state,"
                           "queued_at,deadline,effect) VALUES(?,?,?,?,?,?,?,?)", history)
            unrelated_grants = [
                (app_id, f"historical_viewer_{index}", "read")
                for app_id in history_apps
                for index in range(128)
            ]
            db.executemany("INSERT INTO participants VALUES(?,?,?)", unrelated_grants)
            db.commit()

        queued = self.owner.enqueue("app_one", "mss_ui_act")
        other = self.other.enqueue("app_one", "mss_ui_act")
        after_cancel, result = measure(self.owner.cancel_pending)
        self.assertEqual(result["cancelled"], 1)
        self.assertEqual(self.owner.operation("app_one", queued["operation_id"])["code"], "CONNECTION_CLOSING")
        self.assertEqual(self.owner.operation("app_one", other["operation_id"])["state"], "QUEUED")
        self.assertEqual(self.owner.operation("app_one", close["operation_id"])["state"], "QUEUED")
        after_retire, _ = measure(self.other.retire_connection)
        self.assertEqual(self.owner.operation("app_one", other["operation_id"])["code"], "CALLER_LOST")
        self.assertEqual(self.owner.operation("app_one", close["operation_id"])["state"], "QUEUED")
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM operations WHERE connection_id=?",
                                        (archive.connection_id,)).fetchone()[0], len(history))
            self.assertEqual(db.execute("SELECT count(*) FROM participants").fetchone()[0], len(unrelated_grants))
        for name, before, after in (("cancel", before_cancel, after_cancel),
                                    ("retire", before_retire, after_retire)):
            with self.subTest(shutdown=name):
                self.assertLessEqual(after, before + 300, (before, after, len(history)))

    def test_active_fifo_lookups_do_not_scan_same_app_terminal_receipts(self):
        connect = sqlite3.connect
        queries = set()

        def record_active_lookup(sql):
            if (sql.startswith("SELECT ") and "FROM operations WHERE app_id=" in sql
                    and "state IN ('QUEUED','RUNNING')" in sql):
                queries.add(sql)

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(record_active_lookup)
            return db

        # Exercise schema installation on an already populated coordination DB.
        with closing(connect(self.path)) as db:
            db.execute("DROP INDEX IF EXISTS operations_active_app_order")
            db.commit()
        first = self.owner.enqueue("app_one", "mss_ui_act")
        second = self.owner.enqueue("app_one", "mss_ui_key")
        restarted = self.store("owner", 1)
        with patch("mss_shared.sqlite3.connect", side_effect=traced_connect):
            self.assertEqual(restarted.wait_turn(first["operation_id"])["state"], "RUNNING")
        self.assertEqual(len(queries), 2)
        self.assertTrue(any("ORDER BY sequence LIMIT 1" in query for query in queries))

        def measure(db):
            steps = {}
            for query in sorted(queries):
                count = 0

                def tick():
                    nonlocal count
                    count += 1
                    return 0

                db.set_progress_handler(tick, 1)
                try:
                    rows = db.execute(query).fetchall()
                finally:
                    db.set_progress_handler(None, 0)
                steps[query] = (count, rows)
            return steps

        history = [(-offset - 1, f"op_history_{offset}") for offset in range(128)]
        with closing(connect(self.path)) as db:
            before = measure(db)
            db.executemany(
                "INSERT INTO operations(sequence,operation_id,app_id,connection_id,tool,state,"
                "queued_at,deadline,effect) VALUES(?,?,'app_one','owner','mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')",
                history,
            )
            db.commit()
            after = measure(db)
            for query, (steps, rows) in before.items():
                with self.subTest(fifo_head="LIMIT 1" in query):
                    plan = db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
                    self.assertTrue(any("operations_active_app_order" in row[3] for row in plan), plan)
                    self.assertEqual(after[query][1], rows)
                    self.assertLessEqual(after[query][0], steps + 16, (steps, after[query][0]))
            stored = db.execute(
                "SELECT sequence,operation_id FROM operations WHERE state='DISPATCHED' ORDER BY sequence DESC"
            ).fetchall()
            self.assertEqual(stored, history)

        self.owner.finish(first["operation_id"], "DISPATCHED", "DISPATCHED")
        self.assertEqual(self.owner.wait_turn(second["operation_id"])["state"], "RUNNING")
        self.assertEqual(self.owner.operation("app_one", first["operation_id"])["state"], "DISPATCHED")

    def test_distinct_connections_in_same_process_still_have_separate_permissions_and_fifo(self):
        same_process = self.store("same-process-peer", 1)
        self.owner.share("app_one", "control")
        same_process.attach("app_one")
        self.assertEqual(same_process.permission("app_one", control=True), "control")
        self.denied("OWNER_REQUIRED", same_process.permission, "app_one", owner=True)
        first = self.running(self.owner)
        second = same_process.enqueue("app_one", "mss_ui_act")
        observed = []
        worker = Thread(target=lambda: observed.append(same_process.wait_turn(second["operation_id"])))
        worker.start()
        sleep(0.03)
        self.assertEqual(observed, [])
        self.owner.finish(first["operation_id"], "APPLIED")
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(observed[0]["state"], "RUNNING")
        same_process.finish(second["operation_id"], "APPLIED")

    def test_shutdown_cancels_only_own_queued_non_close_work_and_retains_cleanup_authority(self):
        self.share()
        running = self.running(self.owner)
        pending = self.owner.enqueue("app_one", "mss_ui_act")
        closing = self.owner.enqueue("app_one", "mss_close_app")
        other_pending = self.member.enqueue("app_one", "mss_ui_key")
        self.assertEqual(self.owner.cancel_pending(), {"connection_id": "owner", "cancelled": 1})
        observed = {op["operation_id"]: op for op in self.owner.operations("app_one")}
        self.assertEqual(observed[running["operation_id"]]["state"], "RUNNING")
        self.assertEqual(observed[pending["operation_id"]]["state"], "CANCELLED")
        self.assertEqual(observed[pending["operation_id"]]["code"], "CONNECTION_CLOSING")
        self.assertEqual(observed[closing["operation_id"]]["state"], "QUEUED")
        self.assertEqual(observed[other_pending["operation_id"]]["state"], "QUEUED")
        self.assertEqual(self.owner.permission("app_one", owner=True), "owner")
        self.owner.finish(running["operation_id"], "APPLIED")
        self.assertEqual(self.owner.wait_turn(closing["operation_id"])["state"], "RUNNING")
        self.owner.finish(closing["operation_id"], "APPLIED")
        self.owner.update_state("app_one", "CLOSED")
        self.assertEqual(self.member.app("app_one")["state"], "CLOSED")

    def test_missing_clock_marker_cancels_legacy_queued_tickets_but_keeps_running_receipt(self):
        running = self.running()
        legacy_queued = self.owner.enqueue("app_one", "mss_ui_type")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE meta_clockversion")
            db.execute("UPDATE operations SET deadline=9999999999 WHERE operation_id=?", (legacy_queued["operation_id"],))
            db.commit()
        reconnected = self.store("owner", 1)
        expired = reconnected.operation("app_one", legacy_queued["operation_id"])
        self.assertEqual(expired["state"], "CANCELLED")
        self.assertEqual(expired["code"], "DEADLINE_CLOCK_MIGRATED")
        self.assertEqual(reconnected.operation("app_one", running["operation_id"])["state"], "RUNNING")
        reconnected.finish(running["operation_id"], "APPLIED")
        fresh = reconnected.enqueue("app_one", "mss_ui_act")
        self.assertEqual(reconnected.wait_turn(fresh["operation_id"])["state"], "RUNNING")
        reconnected.finish(fresh["operation_id"], "APPLIED")
        unchanged = self.store("owner", 1)
        self.assertEqual(unchanged.operation("app_one", fresh["operation_id"])["state"], "APPLIED")

    def test_clock_migration_retains_cancelled_tickets_within_cap_before_reads(self):
        running = self.running()
        queued = [self.owner.enqueue("app_one", tool, timeout_ms=60000)
                  for tool in ("mss_ui_type", "mss_close_app")]
        queued_ids = {op["operation_id"] for op in queued}
        neighbor = self.running(app_id="app_two")
        self.owner.finish(neighbor["operation_id"], "DISPATCHED")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM meta_clockversion")
            db.execute("UPDATE operations SET deadline=9999999999 WHERE state='QUEUED'")
            db.executemany(
                "INSERT INTO operations(operation_id,app_id,connection_id,tool,state,queued_at,deadline,effect) "
                "VALUES(?,'app_one','owner','mss_ui_act','DISPATCHED',1,2,'NOT_VERIFIED')",
                [(f"op_clock_history_{index}",) for index in range(128)],
            )
            before = db.execute("SELECT * FROM operations WHERE app_id='app_two'").fetchall()
            db.commit()

        self.store("owner", 1)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT operation_id,state,code,started_at,effect "
                              "FROM operations WHERE app_id='app_one'").fetchall()
            after = db.execute("SELECT * FROM operations WHERE app_id='app_two'").fetchall()

        self.assertEqual(len(rows), 129)  # 128 terminal receipts plus the existing running ticket.
        receipts = {operation_id: fields for operation_id, *fields in rows}
        self.assertTrue(queued_ids <= receipts.keys())
        for operation_id in queued_ids:
            self.assertEqual(receipts[operation_id],
                             ["CANCELLED", "DEADLINE_CLOCK_MIGRATED", None, "NOT_VERIFIED"])
        self.assertEqual(receipts.keys() - queued_ids - {running["operation_id"]},
                         {f"op_clock_history_{index}" for index in range(2, 128)})
        self.assertEqual(receipts[running["operation_id"]][0], "RUNNING")
        self.assertEqual(after, before)

    def test_build_activation_is_owner_only_and_serialized_after_shared_mutations(self):
        self.share()
        self.denied("OWNER_REQUIRED", self.member.enqueue, "app_one", "mss_activate_build")
        running = self.running(self.member)
        activation = self.owner.enqueue("app_one", "mss_activate_build")
        observed = []
        worker = Thread(target=lambda: observed.append(self.owner.wait_turn(activation["operation_id"])))
        worker.start()
        sleep(0.03)
        self.assertEqual(observed, [])
        self.member.finish(running["operation_id"], "APPLIED")
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(observed[0]["state"], "RUNNING")
        self.assertGreater(observed[0]["sequence"], running["sequence"])
        self.owner.finish(activation["operation_id"], "APPLIED")

    def test_unknown_blocks_build_activation_but_still_allows_owner_close(self):
        running = self.running()
        activation = self.owner.enqueue("app_one", "mss_activate_build")
        self.owner.finish(running["operation_id"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.owner.operation("app_one", activation["operation_id"])["state"], "CANCELLED")
        self.denied("OUTCOME_UNKNOWN", self.owner.enqueue, "app_one", "mss_activate_build")
        closing = self.owner.enqueue("app_one", "mss_close_app")
        self.assertEqual(self.owner.wait_turn(closing["operation_id"])["state"], "RUNNING")
        self.owner.finish(closing["operation_id"], "APPLIED")

    def test_shutdown_cancels_queued_activation_and_preserves_only_owner_close(self):
        running = self.running()
        activation = self.owner.enqueue("app_one", "mss_activate_build")
        closing = self.owner.enqueue("app_one", "mss_close_app")
        self.owner.cancel_pending()
        self.assertEqual(self.owner.operation("app_one", activation["operation_id"])["state"], "CANCELLED")
        self.assertEqual(self.owner.operation("app_one", closing["operation_id"])["state"], "QUEUED")
        self.owner.finish(running["operation_id"], "APPLIED")
        self.assertEqual(self.owner.wait_turn(closing["operation_id"])["state"], "RUNNING")
        self.owner.finish(closing["operation_id"], "APPLIED")


if __name__ == "__main__":
    unittest.main()
