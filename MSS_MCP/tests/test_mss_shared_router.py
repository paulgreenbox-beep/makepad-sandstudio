"""Focused connector races; no applications or OS input are involved."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
from time import monotonic
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import mss_universal as mss
from mss_universal import App, Router, ToolFailure
from mss_shared import SharedError, Store


class Client:
    def __init__(self):
        self.closed = 0
        self.process = SimpleNamespace(poll=lambda: None)

    def close(self, *, deadline=None):
        self.closed += 1


class SharedRouterTests(unittest.TestCase):
    def test_scoped_discovery_skips_owned_history_before_sweeping_or_encoding(self):
        with TemporaryDirectory(prefix="mss-discovery-budget-") as root:
            path = Path(root) / "fixture.sqlite"
            live = {1, 2, 3, 4}

            def connection(name, pid, session=1):
                return Store(path, name, {"pid": pid, "birth": pid + 20, "windows_session": session},
                             lambda identity: identity["pid"] in live)

            owner = connection("owner", 1)
            neighbor = connection("neighbor", 2)
            cross_session = connection("other-session", 3, session=2)
            unavailable = connection("unavailable", 4)
            record = {"profile": "rudraoffice", "pid": 501, "app_sha256": "a" * 64,
                      "app_birth_utc": "2026-11-15T00:00:00Z", "windows_session_id": 1}
            for store, app_id, mode in ((owner, "app_own_shared", "control"),
                                       (owner, "app_own_private", "private"),
                                       (neighbor, "app_neighbor", "read"),
                                       (cross_session, "app_cross_session", "read"),
                                       (unavailable, "app_unavailable", "read")):
                store.publish(app_id, record)
                if mode != "private":
                    store.share(app_id, mode)
            live.remove(4)

            synthetic_history = json.dumps(record)
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany("INSERT INTO apps VALUES (?, 'owner', ?, 'read', 'CLOSED')",
                               ((f"app_h{index:032x}", synthetic_history) for index in range(2400)))

            router = Router.__new__(Router)
            router.shared, router.root, router.initialized = owner, Path(root) / "owner", True

            def discover(args):
                return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "mss_list_instances", "arguments": args,
                }})

            with patch.object(owner, "_sweep", wraps=owner._sweep) as sweep:
                scoped = discover({"shared_ready_only": True})

            connect = sqlite3.connect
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
                  patch.object(owner, "_sweep", wraps=owner._sweep) as broad_sweep):
                broad = discover({})
            print(f"Default discovery SQLite work for 2400 closed apps: {steps} instructions and "
                  f"{broad_sweep.call_count} sweeps")
            self.assertFalse(broad["result"]["isError"])
            full_list = broad["result"]["structuredContent"]["instances"]
            self.assertEqual(sum(item["state"] == "CLOSED" for item in full_list), 2400)
            self.assertEqual(len(full_list), 2403)
            self.assertGreater(len(mss.json_bytes(broad)), 1024 * 1024)
            self.assertFalse(scoped["result"]["isError"], scoped)
            instances = scoped["result"]["structuredContent"]["instances"]
            self.assertEqual(instances, [item for item in full_list
                                         if item["state"] == "READY" and item["share_mode"] in ("read", "control")])
            self.assertEqual([item["app_id"] for item in instances], ["app_neighbor", "app_own_shared"])
            self.assertEqual([call.args[1] for call in sweep.call_args_list],
                             ["app_neighbor", "app_own_shared", "app_unavailable"])
            self.assertLess(len(mss.json_bytes(scoped)), 4096)
            print(f"Discovery wire bytes: default={len(mss.json_bytes(broad))}, "
                  f"shared_ready_only={len(mss.json_bytes(scoped))}")
            self.assertEqual(discover({"shared_ready_only": False}), broad)
            self.assertEqual(discover({"shared_ready_only": "true"})["result"]["structuredContent"]["code"],
                             "INVALID_ARGUMENT")
            self.assertEqual(broad_sweep.call_count, 3)
            self.assertEqual([call.args[1] for call in broad_sweep.call_args_list],
                             ["app_neighbor", "app_own_private", "app_own_shared"])

    def test_discovery_does_not_retain_large_private_metadata_per_historical_app(self):
        with TemporaryDirectory(prefix="mss-discovery-projected-") as root:
            path = Path(root) / "fixture.sqlite"
            is_live = Mock(return_value=True)
            owner = Store(path, "owner", {"pid": 1, "birth": 2, "windows_session": 1}, is_live)
            profile = {"profile": "todo", "pid": 501, "windows_session_id": 1}
            legacy = json.dumps(profile | {"native_tools": ["unused__" + "x" * (256 * 1024)]})
            order = [f"app_h{index:02d}" for index in range(32)]
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany("INSERT INTO apps VALUES (?, 'owner', ?, 'private', 'CLOSED')",
                               ((app_id, legacy) for app_id in order))

            router = Router.__new__(Router)
            router.shared, router.root, router.initialized = owner, Path(root) / "owner", True
            is_live.reset_mock()
            tracemalloc.start()
            try:
                reply = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "mss_list_instances", "arguments": {},
                }})["result"]
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertFalse(reply["isError"], reply)
            rows = reply["structuredContent"]["instances"]
            self.assertEqual([row["app_id"] for row in rows], order)
            self.assertTrue(all(row["state"] == "CLOSED" and row["profile"] == "todo"
                                and "native_tools" not in row for row in rows))
            with closing(sqlite3.connect(path)) as db:
                record, count = db.execute("SELECT min(record),count(*) FROM apps").fetchone()
                self.assertEqual((record, count), (legacy, len(order)))
                self.assertEqual(db.execute("SELECT count(*) FROM apps WHERE record <> ?", (legacy,)).fetchone()[0], 0)
            print(f"Discovery traced peak Python bytes: {peak}, archived payload bytes: {len(legacy) * len(order)}, "
                  f"owner liveness queries: {is_live.call_count}")
            with self.subTest("closed rows add no process probes"):
                is_live.assert_called_once_with({"pid": 1, "birth": 2, "windows_session": 1})
            with self.subTest("unused per-app payload does not accumulate"):
                self.assertLess(peak, 4 * 1024 * 1024)
            self.assertEqual(owner.app(order[0])["native_tools"], json.loads(legacy)["native_tools"])

    def activation_fixture(self, *, mode='private', verified=3, running=False, unknown=False):
        router = Router.__new__(Router)
        self.activations = []
        self.activation_steps = []

        def publish():
            self.activation_steps.append('publish')

        def prepare(*_, deadline, before_read, before_publish):
            self.assertGreater(deadline, monotonic())
            before_read()
            return {'verified': True}, publish

        app = SimpleNamespace(app_id='app_candidate', state='READY', read_lock=RLock(),
                              build_postcondition={'operation_sequence': verified},
                              activation_evidence=prepare,
                              clear_build_evidence=lambda: None)
        def permission(app_id, *, control=False, owner=False, timeout=5):
            self.assertTrue(owner)
            self.assertTrue(control)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
            if unknown:
                raise SharedError('OUTCOME_UNKNOWN', 'Unknown')
        row = {'state': 'READY', 'share_mode': mode}
        router.shared = SimpleNamespace(permission=permission, app=lambda _, **__: row,
            operations=lambda _, **__: [{'tool': 'mss_ui_type', 'sequence': 3, 'state': 'RUNNING' if running else 'APPLIED'}])
        router.apps = {app.app_id: app}
        def activate(*args, before_replace, **_):
            before_replace()
            self.activations.append(args)
            self.activation_steps.append('activate')
            return {'active': 'candidate'}

        def begin_dispatch(*, defer_record=False):
            self.activation_steps.append('check' if defer_record else 'dispatch')

        registry = SimpleNamespace(activate=activate)
        router.catalog = SimpleNamespace(build_registry=lambda _: registry)
        router.queued = lambda app, name, args, dispatch, *, deadline, **_: dispatch(deadline, begin_dispatch)
        arguments = {'app_id': app.app_id, 'profile': 'rudraoffice', 'build_id': 'candidate',
                     'expected_active': 'baseline', 'verification': 'Observed exact postcondition'}
        return router, arguments

    def test_shared_candidate_cannot_activate(self):
        router, args = self.activation_fixture(mode='control')
        with self.assertRaises(ToolFailure) as caught:
            router.run_tool('mss_activate_build', args)
        self.assertEqual(caught.exception.code, 'VERIFICATION_REQUIRED')
        self.assertEqual(self.activations, [])

    def test_participant_mutation_invalidates_owner_verification(self):
        router, args = self.activation_fixture(verified=2)
        with self.assertRaises(ToolFailure):
            router.run_tool('mss_activate_build', args)
        self.assertEqual(self.activations, [])

    def test_unknown_shared_outcome_blocks_owner_activation(self):
        router, args = self.activation_fixture(unknown=True)
        with self.assertRaises(SharedError) as caught:
            router.run_tool('mss_activate_build', args)
        self.assertEqual(caught.exception.code, 'OUTCOME_UNKNOWN')
        self.assertEqual(self.activations, [])

    def test_running_mutation_cannot_be_claimed_as_verified(self):
        router, args = self.activation_fixture(running=True)
        with self.assertRaises(ToolFailure):
            router.run_tool('mss_activate_build', args)
        self.assertEqual(self.activations, [])

    def test_private_candidate_fresh_verification_preserves_activation_contract(self):
        router, args = self.activation_fixture()
        self.assertFalse(router.run_tool('mss_activate_build', args)['isError'])
        self.assertEqual(len(self.activations), 1)
        self.assertEqual(self.activation_steps, ['check', 'publish', 'dispatch', 'activate'])

    def test_sharing_transition_clears_candidate_evidence(self):
        router, app = self.fixture(lambda _: None)
        app.build_tree_observed, app.build_png, app.build_action_dispatched = True, ('png', 'sha'), True
        app.build_postcondition = {'operation_sequence': 1}
        def share(*_, record_change_attempt, **__):
            record_change_attempt()
            return {'app_id': app.app_id, 'owner_connection_id': 'owner', 'share_mode': 'private'}

        router.store = lambda: SimpleNamespace(share=share)
        router.run_tool('mss_share_app', {'app_id': app.app_id, 'mode': 'private'})
        self.assertFalse(app.build_tree_observed)
        self.assertFalse(app.build_action_dispatched)
        self.assertIsNone(app.build_png)
        self.assertIsNone(app.build_postcondition)

    def attachment_fixture(self):
        state = TemporaryDirectory(prefix="mss-final-attachment-")
        self.addCleanup(state.cleanup)
        root = Path(state.name).resolve()
        connections = root / "proof" / "mss-universal" / "connections"
        app_id = "app_" + "a" * 32
        directory = connections / "owner" / app_id
        sessions = directory / "sessions"
        session_id = "1" * 32
        receipt_path = sessions / f"todo-{session_id}" / "session.json"
        receipt_path.parent.mkdir(parents=True)
        work = directory / "work"
        work.mkdir()
        image, remote_image = directory / "app.exe", directory / "remote.exe"
        image.write_bytes(b"inert application fixture")
        remote_image.write_bytes(b"inert Remote fixture")
        app_digest = hashlib.sha256(image.read_bytes()).hexdigest()
        remote_digest = hashlib.sha256(remote_image.read_bytes()).hexdigest()
        profile = {
            "app_executable": str(image), "remote_executable": str(remote_image),
            "app_sha256": app_digest, "remote_sha256": remote_digest, "makepad_revision": "c" * 40,
            "working_directory": str(work), "session_root": str(sessions),
        }
        profile_bytes = json.dumps(profile).encode()
        (directory / "profile.json").write_bytes(profile_bytes)
        process = {"pid": 31, "birth": 33, "windows_session": 1, "image": str(image)}
        identity = {"app_pid": process["pid"], "app_birth_utc": "2026-11-13T01:00:00Z",
                    "app_image": str(image), "session_id": session_id}
        receipt = identity | {
            "status": "READY", "profile_id": "todo", "profile_sha256": hashlib.sha256(profile_bytes).hexdigest(),
            "app_sha256": app_digest, "remote_sha256": remote_digest,
            "makepad_revision_declared": "c" * 40,
        }
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        owner_liveness = {"live": True}

        def is_live(value):
            return value["pid"] != 1 or owner_liveness["live"]

        database = root / "control.sqlite3"
        owner = Store(database, "owner", {"pid": 1, "birth": 10, "windows_session": 1}, is_live)
        owner.publish(app_id, {
            "profile": "todo", "state": "READY", "directory": str(directory),
            "launcher_receipt": str(receipt_path), "identity": identity, "os_identity": process, "native_tools": [],
            "app_sha256": receipt["app_sha256"],
            "launch_policy": {"access": "semantic", "allowed_press_paths": []},
        })
        owner.share(app_id, "control")
        router = Router.__new__(Router)
        router.root, router.apps, router.apps_lock = connections / "observer", {}, RLock()
        router.attachment_capture_budget = mss.CaptureBudget()
        router.direct_peer_logs = mss.DirectPeerLogBudget()
        router.catalog = SimpleNamespace(repo=root, data_root=root, entries={"todo": {"access": "semantic"}},
                                         press_paths=lambda *_: ())
        router.shared = Store(database, "observer", {"pid": 2, "birth": 20, "windows_session": 1}, is_live)
        router.pending_memberships = set()
        return router, owner, app_id, process, owner_liveness

    def test_attach_lost_membership_reply_rolls_back_only_a_new_record(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                router, owner, app_id, _, _ = self.attachment_fixture()
                store = router.shared
                transaction = store._transaction
                attempted = False

                @contextmanager
                def lose_reply(*args, **kwargs):
                    nonlocal attempted
                    initial = not attempted
                    attempted = True
                    with transaction(*args, **kwargs) as db:
                        yield db
                        if initial and not committed:
                            raise sqlite3.OperationalError("fixture rollback")
                    if initial and committed:
                        raise sqlite3.OperationalError("fixture lost reply after commit")

                with (patch.object(store, "_transaction", side_effect=lose_reply),
                      patch.object(store, "attach", wraps=store.attach) as attach,
                      patch.object(store, "detach", wraps=store.detach) as detach,
                      patch.object(App, "direct_peer") as peer):
                    with self.assertRaises(sqlite3.Error):
                        router.attach(app_id)
                attach.assert_called_once()
                self.assertEqual(detach.call_count, int(committed))
                peer.assert_not_called()
                self.assertNotIn(app_id, router.apps)
                self.assertEqual([entry["connection_id"] for entry in owner.participants(app_id)["participants"]],
                                 ["owner"])
                self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_unconfirmed_attachment_membership_does_not_grant_operation_access(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        store = router.shared
        transaction = store._transaction
        attempted = False

        @contextmanager
        def lose_reply(*args, **kwargs):
            nonlocal attempted
            initial = not attempted
            attempted = True
            with transaction(*args, **kwargs) as db:
                yield db
            if initial:
                raise sqlite3.OperationalError("fixture lost reply after commit")

        with (patch.object(store, "_transaction", side_effect=lose_reply),
              patch.object(store, "attachment_membership", side_effect=sqlite3.OperationalError("fixture locked")),
              patch.object(store, "attach", wraps=store.attach) as attach,
              patch.object(store, "detach", wraps=store.detach) as detach,
              patch.object(App, "direct_peer") as peer):
            with self.assertRaises(ToolFailure) as pending:
                router.attach(app_id)
            self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
        attach.assert_called_once()
        detach.assert_not_called()
        peer.assert_not_called()
        self.assertNotIn(app_id, router.apps)
        store.attachment_membership(app_id)

        queued = store.enqueue(app_id, "mss_ui_type")
        operations = ("mss_app_participants", "mss_operations_list", "mss_operation_status", "mss_cancel_operation")
        for name in operations:
            args = {"app_id": app_id}
            if name in {"mss_operation_status", "mss_cancel_operation"}:
                args["operation_id"] = queued["operation_id"]
            with self.subTest(name=name), self.assertRaises(SharedError) as denied:
                router.run_tool(name, args)
            self.assertEqual(denied.exception.code, "OWNER_REQUIRED")
        self.assertEqual(owner.operation(app_id, queued["operation_id"])["state"], "QUEUED")

        with (patch.object(store, "attach", wraps=store.attach) as attach,
              self.assertRaises(ToolFailure) as denied):
            router.run_tool("mss_attach_app", {"app_id": app_id})
        self.assertEqual(denied.exception.code, "CLEANUP_PENDING")
        attach.assert_not_called()
        with patch.object(store, "detach", wraps=store.detach) as detach:
            self.assertEqual(router.run_tool("mss_detach_app", {"app_id": app_id})["structuredContent"]["state"],
                             "DETACHED")
        detach.assert_called_once_with(app_id, timeout=0.25)
        self.assertEqual(owner.operation(app_id, queued["operation_id"])["state"], "CANCELLED")

    def test_attach_does_not_replace_existing_membership_and_owner_can_read_closed_history(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id)
        with (patch.object(router.shared, "detach", wraps=router.shared.detach) as detach,
              patch.object(App, "direct_peer") as peer,
              patch.object(mss, "confirm_app") as identity,
              self.assertRaises(SharedError) as pending):
            router.attach(app_id)
        self.assertEqual(pending.exception.code, "ALREADY_ATTACHED")
        detach.assert_not_called()
        peer.assert_not_called()
        identity.assert_not_called()
        router.shared.attachment_membership(app_id)

        queued = owner.enqueue(app_id, "mss_ui_type")
        owner.update_state(app_id, "CLOSED")
        router.shared = owner
        result = router.run_tool("mss_operation_status", {"app_id": app_id, "operation_id": queued["operation_id"]})
        self.assertEqual(result["structuredContent"]["state"], "CANCELLED")

    def test_participants_reads_current_grants_while_sqlite_writer_is_reserved(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id, fresh=True)
        router.initialized = True
        owner_router = Router.__new__(Router)
        owner_router.initialized, owner_router.shared, owner_router.apps = True, owner, {}
        app = App("todo", app_id, router.root / app_id)
        app.state, app.participant = "READY", True
        router.apps[app_id] = app

        def participants(connection):
            return connection.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "mss_app_participants",
                                                 "arguments": {"app_id": app_id}}})["result"]

        expected = {
            "app_id": app_id, "owner_connection_id": "owner", "share_mode": "control",
            "participants": [
                {"connection_id": "owner", "mode": "owner", "owner": True, "live": True},
                {"connection_id": "observer", "mode": "control", "owner": False, "live": True},
            ],
        }
        with closing(sqlite3.connect(owner.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                for connection in (owner_router, router):
                    observed = participants(connection)
                    self.assertFalse(observed["isError"], observed)
                    self.assertEqual(observed["structuredContent"], expected)
                del router.apps[app_id]
                unbound = participants(router)
                self.assertTrue(unbound["isError"], unbound)
                self.assertEqual(unbound["structuredContent"]["code"], "OWNER_REQUIRED")
                router.apps[app_id] = app
            finally:
                writer.rollback()

        owner.share(app_id, "private")
        revoked = participants(router)
        self.assertTrue(revoked["isError"], revoked)
        self.assertEqual(revoked["structuredContent"]["code"], "NOT_ATTACHED")
        self.assertEqual(participants(owner_router)["structuredContent"]["participants"],
                         expected["participants"][:1])

    def test_participant_roster_pages_preserve_authority_and_cursor_order(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id, fresh=True)
        router.initialized = True
        owner_router = Router.__new__(Router)
        owner_router.initialized, owner_router.shared, owner_router.apps = True, owner, {}
        app = App("todo", app_id, router.root / app_id)
        app.state, app.participant = "READY", True
        router.apps[app_id] = app
        for connection_id in ("zzz", "aaa"):
            added = Store(owner.path, connection_id, {"pid": 123, "birth": 10, "windows_session": 1},
                          lambda _: True)
            added.attach(app_id)

        def roster(connection, **args):
            return connection.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "mss_app_participants", "arguments": {"app_id": app_id, **args},
            }})["result"]

        spec = mss.SCHEMAS["mss_app_participants"]["properties"]
        self.assertEqual(spec["limit"], {"type": "integer", "minimum": 1, "maximum": 128})
        self.assertEqual(spec["after_connection_id"], {"type": "string", "minLength": 1, "maxLength": 128})
        with patch("mss_shared.MAX_PARTICIPANT_PAGE", 2):
            full = roster(owner_router)
            self.assertTrue(full["isError"], full)
            self.assertEqual(full["structuredContent"]["code"], "ROSTER_PAGE_REQUIRED")
            first = roster(router, limit=2)
            self.assertFalse(first["isError"], first)
            fields = first["structuredContent"]
            self.assertEqual([row["connection_id"] for row in fields["participants"]], ["owner", "aaa", "observer"])
            self.assertEqual(fields["next_after_connection_id"], "observer")
            cursor = {"limit": 2, "after_connection_id": fields["next_after_connection_id"]}
            later = roster(router, **cursor)
            self.assertFalse(later["isError"], later)
            fields = later["structuredContent"]
            self.assertEqual([row["connection_id"] for row in fields["participants"]], ["owner", "zzz"])
            self.assertIsNone(fields["next_after_connection_id"])

            del router.apps[app_id]
            unbound = roster(router, **cursor)
            self.assertTrue(unbound["isError"], unbound)
            self.assertEqual(unbound["structuredContent"]["code"], "OWNER_REQUIRED")
            router.apps[app_id] = app
            router.shared.detach(app_id)
            revoked = roster(router, **cursor)
            self.assertTrue(revoked["isError"], revoked)
            self.assertEqual(revoked["structuredContent"]["code"], "NOT_ATTACHED")
            # A cursor is still an exclusive lower bound after its row is gone.
            later = roster(owner_router, **cursor)
            self.assertFalse(later["isError"], later)
            self.assertEqual([row["connection_id"] for row in later["structuredContent"]["participants"]],
                             ["owner", "zzz"])

        with patch.object(owner, "_transaction", side_effect=AssertionError("Unexpected database read")):
            for invalid in ({"limit": 0}, {"limit": True}, {"limit": 2.0}, {"limit": 129},
                            {"after_connection_id": "observer"}, {"limit": 2, "after_connection_id": ""},
                            {"limit": 2, "after_connection_id": "a" * 129}):
                result = roster(owner_router, **invalid)
                self.assertTrue(result["isError"], result)
                self.assertEqual(result["structuredContent"]["code"], "INVALID_ARGUMENT")

    def test_operation_status_observes_live_receipts_and_only_cancel_changes_queue(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared, router.initialized = owner, True
        # The owner can inspect receipts without opening a Remote client.
        running = owner.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
        running = owner.wait_turn(running["operation_id"])
        waiting = owner.enqueue(app_id, "mss_ui_type", timeout_ms=60000)

        def call(tool, operation):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": tool, "arguments": {"app_id": app_id, "operation_id": operation["operation_id"]},
            }})["result"]

        with patch.object(owner, "cancel", wraps=owner.cancel) as cancel:
            observed = [call("mss_operation_status", op) for op in (waiting, running)]
            durable = [owner.operation(app_id, op["operation_id"]) for op in (waiting, running)]
            self.assertEqual(durable, [waiting, running])
            for result, expected in zip(observed, (waiting, running)):
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["structuredContent"], expected)
            cancel.assert_not_called()

            result = call("mss_cancel_operation", waiting)
            self.assertFalse(result["isError"], result)
            self.assertEqual((result["structuredContent"]["state"], result["structuredContent"]["code"]),
                             ("CANCELLED", "CANCELLED_BY_CALLER"))
            cancel.assert_called_once_with(app_id, waiting["operation_id"], owner=True,
                                           timeout=mss.OPERATION_CONTROL_SQLITE_TIMEOUT)

        self.assertEqual(owner.operation(app_id, running["operation_id"]), running)
        receipt = owner.operation(app_id, waiting["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"]), ("CANCELLED", "CANCELLED_BY_CALLER"))

    def test_operation_controls_remain_available_during_unrelated_attachment(self):
        router, owner, attaching_id, process, _ = self.attachment_fixture()
        router.initialized = True
        held, release = Event(), Event()
        app_id = "app_observer_owned"
        store = router.shared
        store.publish(app_id, {"profile": "todo", "state": "READY"})
        running = store.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
        running = store.wait_turn(running["operation_id"])
        queued = store.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
        unpublished = owner.enqueue(attaching_id, "mss_ui_type", timeout_ms=60000)
        client = Client()

        def connect(_, *, before_client_start):
            before_client_start()
            held.set()
            self.assertTrue(release.wait(10), "Attachment fixture did not release")
            return client

        def call(tool, app, ticket):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": tool, "arguments": {"app_id": app, "operation_id": ticket["operation_id"]},
            }})["result"]

        def inspect_and_cancel():
            observed = call("mss_operation_status", app_id, queued)
            self.assertFalse(observed["isError"], observed)
            self.assertEqual(observed["structuredContent"], queued)
            cancelled = call("mss_cancel_operation", app_id, queued)
            self.assertFalse(cancelled["isError"], cancelled)
            self.assertEqual((cancelled["structuredContent"]["state"], cancelled["structuredContent"]["code"]),
                             ("CANCELLED", "CANCELLED_BY_CALLER"))
            for tool in ("mss_operation_status", "mss_cancel_operation"):
                refused = call(tool, attaching_id, unpublished)
                self.assertTrue(refused["isError"], refused)
                self.assertEqual(refused["structuredContent"]["code"], "OWNER_REQUIRED")

        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", side_effect=connect),
              ThreadPoolExecutor(max_workers=2) as executor):
            attachment = executor.submit(router.run_tool, "mss_attach_app", {"app_id": attaching_id})
            try:
                self.assertTrue(held.wait(5), "Attachment did not reach the held Remote connection")
                executor.submit(inspect_and_cancel).result(timeout=2)
                self.assertFalse(attachment.done())
            finally:
                release.set()
            self.assertFalse(attachment.result(timeout=5)["isError"])

        self.assertEqual(store.operation(app_id, running["operation_id"]), running)
        self.assertEqual(store.operation(app_id, queued["operation_id"])["code"], "CANCELLED_BY_CALLER")
        self.assertEqual(owner.operation(attaching_id, unpublished["operation_id"]), unpublished)
        self.assertEqual(router.detach(attaching_id)["structuredContent"]["state"], "DETACHED")
        self.assertEqual(client.closed, 1)

    def test_pending_read_does_not_start_remote_work_after_shutdown(self):
        for role, tool, args in (
            ("owner", "mss_ui_tree", {}),
            ("participant", "mss_grab", {"w": 0}),
            ("candidate", "mss_ui_tree", {}),
            ("share", "mss_share_app", {"mode": "private"}),
        ):
            with self.subTest(role=role):
                router, owner, app_id, _, _ = self.attachment_fixture()
                if role == "participant":
                    router.shared.attach(app_id, fresh=True)
                else:
                    router.shared = owner
                router.initialized = True
                router.shutdown_event = Event()
                app = App("todo", app_id, router.root / app_id,
                          "candidate" if role == "candidate" else None,
                          shutdown_event=router.shutdown_event)
                app.state = "READY"
                app.participant = role == "participant"
                router.apps[app_id] = app

                lock, entered = RLock(), Event()

                class ObservedReadLock:
                    def acquire(self, *, timeout=-1):
                        entered.set()
                        return lock.acquire(timeout=timeout)

                    def release(self):
                        lock.release()

                    def __enter__(self):
                        self.acquire()

                    def __exit__(self, *_):
                        self.release()

                app.read_lock = ObservedReadLock()
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": tool, "arguments": {"app_id": app_id, **args},
                }}
                with (patch.object(app, "ensure_ready") as ready,
                      patch.object(app, "direct_peer") as create_peer,
                      patch.object(app, "call", return_value=mss.result_json({"fixture": True})) as native,
                      patch.object(router, "build_revision", wraps=router.build_revision) as revision,
                      patch.object(router.shared, "share", wraps=router.shared.share) as share,
                      ThreadPoolExecutor(max_workers=1) as executor):
                    with lock:
                        worker = executor.submit(router.handle, request)
                        self.assertTrue(entered.wait(3), "Public tool did not reach the held read lock")
                        self.assertFalse(worker.done())
                        router.begin_shutdown()
                        reply = worker.result(timeout=2)["result"]
                    self.assertTrue(reply["isError"], reply)
                    self.assertEqual(reply["structuredContent"]["code"], "CONNECTION_CLOSING")
                    ready.assert_not_called()
                    create_peer.assert_not_called()
                    native.assert_not_called()
                    revision.assert_not_called()
                    share.assert_not_called()
                self.assertEqual(owner.app(app_id)["state"], "READY")
                self.assertEqual(owner.app(app_id)["share_mode"], "control")

    def test_share_waiting_on_sqlite_writer_refuses_shutdown(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        participant = router.shared
        participant.attach(app_id, fresh=True)
        ticket = participant.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
        router.shared = owner
        router.initialized = True
        router.shutdown_event = Event()
        app = App("todo", app_id, router.root / app_id, "candidate", shutdown_event=router.shutdown_event)
        app.state = "READY"
        app.build_postcondition = {"operation_sequence": 1}
        router.apps[app_id] = app
        entered = Event()
        transaction = owner._transaction

        @contextmanager
        def observe_transaction(*args, **kwargs):
            entered.set()
            with transaction(*args, **kwargs) as db:
                yield db

        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mss_share_app", "arguments": {"app_id": app_id, "mode": "private"},
        }}
        with (patch.object(owner, "_transaction", side_effect=observe_transaction),
              ThreadPoolExecutor(max_workers=2) as executor,
              closing(sqlite3.connect(owner.path, isolation_level=None)) as writer):
            writer.execute("BEGIN IMMEDIATE")
            try:
                worker = executor.submit(router.handle, request)
                self.assertTrue(entered.wait(3), "Share did not reach the held SQLite writer")
                self.assertFalse(worker.done())
                shutdown = executor.submit(router.begin_shutdown)
                self.assertTrue(router.shutdown_event.wait(3))
                self.assertFalse(worker.done())
            finally:
                writer.rollback()
            reply = worker.result(timeout=5)["result"]
            shutdown.result(timeout=5)

        self.assertTrue(reply["isError"], reply)
        self.assertEqual(reply["structuredContent"]["code"], "CONNECTION_CLOSING")
        self.assertEqual(owner.app(app_id)["share_mode"], "control")
        self.assertEqual([p["connection_id"] for p in owner.participants(app_id)["participants"]],
                         ["owner", "observer"])
        receipt = participant.operation(app_id, ticket["operation_id"])
        self.assertEqual(receipt["state"], "QUEUED")
        self.assertEqual(app.build_postcondition, {"operation_sequence": 1})

    def test_participant_read_waits_for_lock_then_rechecks_revoked_access(self):
        for tool, args in (
            ("mss_ui_tree", {}),
            ("mss_ui_find", {"q": "button"}),
            ("mss_ui_wait", {"q": "button"}),
            ("mss_logs", {}),
            ("mss_status", {}),
            ("mss_grab", {"w": 0, "preview": True}),
            ("mss_grab", {"w": 0}),
        ):
            with self.subTest(tool=tool, args=args):
                router, owner, app_id, _, _ = self.attachment_fixture()
                router.shared.attach(app_id, fresh=True)
                router.initialized = True
                app = App("todo", app_id, router.root / app_id)
                app.state, app.participant = "READY", True
                router.apps[app_id] = app
                lock, entered = RLock(), Event()

                @contextmanager
                def observed_lock():
                    entered.set()
                    with lock:
                        yield

                app.read_lock = observed_lock()
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": tool, "arguments": {"app_id": app_id, **args},
                }}
                with (patch.object(app, "ensure_ready") as ready,
                      patch.object(app, "direct_peer") as create_peer,
                      patch.object(app, "call", return_value=mss.result_json({"fixture": True})) as native,
                      ThreadPoolExecutor(max_workers=1) as executor):
                    with lock:
                        worker = executor.submit(router.handle, request)
                        self.assertTrue(entered.wait(3), "Observation did not reach the held read lock")
                        owner.share(app_id, "private")
                    reply = worker.result(timeout=3)["result"]
                    self.assertTrue(reply["isError"], reply)
                    self.assertEqual(reply["structuredContent"]["code"], "NOT_ATTACHED")
                    ready.assert_not_called()
                    create_peer.assert_not_called()
                    native.assert_not_called()
                self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_participant_read_suppresses_result_after_revocation_during_native_reply(self):
        for shared_mode in ("private", "read"):
            with self.subTest(shared_mode=shared_mode):
                router, owner, app_id, _, _ = self.attachment_fixture()
                router.shared.attach(app_id, fresh=True)
                router.initialized = True
                app = App("todo", app_id, router.root / app_id)
                app.state, app.participant, app.read_peer = "READY", True, Client()
                router.apps[app_id] = app

                def read(*args, **_):
                    owner.share(app_id, shared_mode)
                    return mss.result_json({"observation": "fixture semantic tree"})

                request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "mss_ui_tree", "arguments": {"app_id": app_id},
                }}
                with (patch.object(app, "ensure_ready"),
                      patch.object(app, "call", side_effect=read) as native):
                    reply = router.handle(request)["result"]
                native.assert_called_once()
                self.assertEqual(reply["isError"], shared_mode == "private", reply)
                data = reply["structuredContent"]
                if shared_mode == "private":
                    self.assertEqual(data["code"], "NOT_ATTACHED")
                    self.assertNotIn("fixture semantic tree", repr(reply))
                else:
                    self.assertEqual(data["observation"], "fixture semantic tree")
                self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_participant_read_rechecks_access_after_opening_the_native_reader(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id, fresh=True)
        router.initialized = True
        app = App("todo", app_id, router.root / app_id)
        app.state, app.participant, app.native_tools = "READY", True, {"ui__ui"}
        router.apps[app_id] = app
        reader = Client()
        reader.call = Mock(return_value=mss.result_json({"fixture": True}))

        def open_reader(_, *, before_client_start):
            before_client_start()
            owner.share(app_id, "private")
            return reader

        request = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "mss_ui_tree", "arguments": {"app_id": app_id},
        }}
        with (patch.object(app, "ensure_ready"),
              patch.object(app, "direct_peer", side_effect=open_reader) as opened):
            reply = router.handle(request)["result"]
        opened.assert_called_once()
        reader.call.assert_not_called()
        self.assertIs(app.read_peer, reader)
        self.assertEqual(reader.closed, 0)
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["structuredContent"]["code"], "NOT_ATTACHED")
        self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_participant_capture_rechecks_access_after_window_status(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id, fresh=True)
        router.initialized = True
        app = App("todo", app_id, router.root / app_id)
        app.state, app.participant, app.native_tools = "READY", True, {"ui__status", "ui__grab"}
        app.artifacts.mkdir(parents=True)
        reader = Client()
        reader.call = Mock(return_value=mss.result_json({"fixture": True}))
        app.read_peer = reader
        router.apps[app_id] = app

        def window(*args, **kwargs):
            owner.share(app_id, "private")
            return {}, {"i": 0, "px": [800, 600]}

        request = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "mss_grab", "arguments": {"app_id": app_id, "w": 0},
        }}
        with (patch.object(app, "ensure_ready"),
              patch.object(app, "window_status", side_effect=window) as probed,
              patch.object(app, "reserve_retained_capture") as reserve):
            reply = router.handle(request)["result"]
        probed.assert_called_once()
        reader.call.assert_not_called()
        reserve.assert_not_called()
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["structuredContent"]["code"], "NOT_ATTACHED")
        self.assertEqual(list(app.artifacts.iterdir()), [])

    def test_participant_closed_status_requires_access_in_the_record_snapshot(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared.attach(app_id, fresh=True)
        router.initialized = True
        app = App("todo", app_id, router.root / app_id)
        app.state, app.participant = "READY", True
        router.apps[app_id] = app
        original_permission = router.permission

        def revoke_after_initial_permission(*args, **kwargs):
            mode = original_permission(*args, **kwargs)
            owner.share(app_id, "private")
            owner.update_state(app_id, "CLOSED")
            return mode

        request = {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
            "name": "mss_status", "arguments": {"app_id": app_id},
        }}
        with (patch.object(router, "permission", side_effect=revoke_after_initial_permission),
              patch.object(app, "record", wraps=app.record) as record,
              patch.object(app, "read_call") as remote):
            response = router.handle(request)["result"]
        self.assertTrue(response["isError"], response)
        self.assertEqual(response["structuredContent"]["code"], "NOT_ATTACHED")
        record.assert_not_called()
        remote.assert_not_called()

    def test_participant_status_reports_current_state_without_stale_closed_windows(self):
        for state in ("OUTCOME_UNKNOWN", "CLOSED"):
            with self.subTest(state=state):
                router, owner, app_id, process, _ = self.attachment_fixture()
                router.shared.attach(app_id, fresh=True)
                router.initialized = True
                app = App("todo", app_id, router.root / app_id)
                app.state, app.participant, app.read_peer = "READY", True, Client()
                app.os_identity = process
                router.apps[app_id] = app

                def observed(*args, **kwargs):
                    owner.update_state(app_id, state)
                    return mss.result_json({"w": [{"i": 1}], "pid": process["pid"]})

                request = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "mss_status", "arguments": {"app_id": app_id},
                }}
                with (patch.object(app, "ensure_ready"),
                      patch.object(app, "call", side_effect=observed) as native):
                    reply = router.handle(request)["result"]
                native.assert_called_once()
                data = reply["structuredContent"]
                if state == "CLOSED":
                    self.assertFalse(reply["isError"], reply)
                    self.assertEqual((data["state"], data["w"]), ("CLOSED", []))
                    with patch.object(app, "read_call") as started:
                        next_reply = router.handle(request)["result"]
                    self.assertFalse(next_reply["isError"], next_reply)
                    closed = next_reply["structuredContent"]
                    self.assertEqual((closed["state"], closed["w"]), ("CLOSED", []))
                    started.assert_not_called()
                else:
                    self.assertFalse(reply["isError"], reply)
                    self.assertEqual((data["state"], data["windows_session_id"]), ("OUTCOME_UNKNOWN", 1))
                self.assertEqual(owner.app(app_id)["state"], state)

    def test_operation_controls_bound_sqlite_writer_wait_without_stale_receipts(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        router.shared, router.initialized = owner, True
        with patch("mss_shared.monotonic", return_value=120.0) as clock:
            expired = owner.enqueue(app_id, "mss_ui_type", timeout_ms=1000)
            waiting = owner.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
            clock.return_value = expired["deadline"] + 1

            def call(tool, operation=None):
                arguments = {"app_id": app_id}
                if operation is not None:
                    arguments["operation_id"] = operation["operation_id"]
                return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": arguments}})["result"]

            with closing(sqlite3.connect(owner.path, isolation_level=None)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    for tool, target in (("mss_operation_status", expired), ("mss_operations_list", None),
                                         ("mss_cancel_operation", waiting)):
                        with self.subTest(tool=tool):
                            started = monotonic()
                            result = call(tool, target)
                            elapsed = monotonic() - started
                            self.assertTrue(result["isError"], result)
                            fields = result["structuredContent"]
                            self.assertEqual(fields["code"], "COORDINATION_UNAVAILABLE")
                            if tool == "mss_cancel_operation":
                                self.assertEqual(fields["operation_id"], waiting["operation_id"])
                                self.assertEqual(fields["operation_state"], "NOT_VERIFIED")
                            self.assertLess(elapsed, 2, f"SQLite writer wait took {elapsed:.3f} seconds")
                    rows = writer.execute("SELECT state, code FROM operations ORDER BY sequence").fetchall()
                    self.assertEqual(rows, [("QUEUED", None), ("QUEUED", None)])
                finally:
                    writer.rollback()

            result = call("mss_operation_status", expired)
            self.assertFalse(result["isError"], result)
            receipt = result["structuredContent"]
            self.assertEqual((receipt["state"], receipt["code"], receipt["effect"], receipt["started_at"]),
                             ("CANCELLED", "DEADLINE_EXPIRED", expired["effect"], None))
            self.assertEqual(owner.operation(app_id, expired["operation_id"]), receipt)
            listed = call("mss_operations_list")
            self.assertFalse(listed["isError"], listed)
            self.assertEqual(listed["structuredContent"]["operations"], [receipt, waiting])
            self.assertEqual(owner.operation(app_id, waiting["operation_id"]), waiting)

    def test_read_participant_can_observe_owner_ticket_without_cancel_authority(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        owner.share(app_id, "read")
        router.shared.attach(app_id)
        app = App("todo", app_id, router.root)
        app.participant, app.state = True, "READY"
        router.apps[app_id] = app
        router.initialized = True
        ticket = owner.enqueue(app_id, "mss_ui_type", timeout_ms=60000)
        args = {"app_id": app_id, "operation_id": ticket["operation_id"]}

        def call(tool):
            return router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": tool, "arguments": args}})["result"]

        result = call("mss_operation_status")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"], ticket)
        refused = call("mss_cancel_operation")
        self.assertTrue(refused["isError"], refused)
        self.assertEqual(refused["structuredContent"]["code"], "OPERATION_OWNER_REQUIRED")
        self.assertEqual(owner.operation(app_id, ticket["operation_id"]), ticket)

    def test_shutdown_releases_only_its_pending_membership_and_confirms_lost_detach_reply(self):
        router, owner, app_id, _, _ = self.attachment_fixture()
        store = router.shared
        store.attach(app_id)
        router.pending_memberships.add(app_id)
        neighbor = Store(store.path, "neighbor", {"pid": 3, "birth": 30, "windows_session": 1},
                         store.is_live)
        neighbor.attach(app_id)
        detach_membership = store.detach

        def lost_release_reply(app_id, **kwargs):
            detach_membership(app_id, **kwargs)
            raise sqlite3.OperationalError("fixture lost detach reply")

        router.begin_shutdown()
        with patch.object(store, "detach", side_effect=lost_release_reply) as detach:
            self.assertTrue(router.close())
        detach.assert_called_once_with(app_id, timeout=0.25)
        self.assertFalse(router.pending_memberships)
        self.assertEqual([entry["connection_id"] for entry in owner.participants(app_id)["participants"]],
                         ["owner", "neighbor"])
        self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_shutdown_visits_other_pending_memberships_after_failed_release(self):
        self.check_shutdown_visits_other_pending_memberships()

    def test_shutdown_visits_other_pending_memberships_with_broken_stderr(self):
        stderr = Mock()
        stderr.write.side_effect = BrokenPipeError("fixture diagnostic pipe closed")
        with patch.object(sys, "stderr", stderr):
            self.check_shutdown_visits_other_pending_memberships()
        stderr.write.assert_called_once()

    def check_shutdown_visits_other_pending_memberships(self):
        router, owner, first, _, _ = self.attachment_fixture()
        store = router.shared
        second = "app_" + "b" * 32
        for app_id in (first, second):
            if app_id == second:
                owner.publish(app_id, {"state": "READY"})
                owner.share(app_id, "read")
            store.attach(app_id)
        router.pending_memberships = {first, second}
        calls = []
        release = store.detach

        def fail_first(app_id, **kwargs):
            calls.append(app_id)
            if len(calls) == 1:
                raise sqlite3.OperationalError("fixture failed isolate")
            return release(app_id, **kwargs)

        retire = store.retire_connection

        def inspect_then_retire():
            self.assertEqual(set(calls), {first, second})
            self.assertEqual(len(calls), 2)
            for app_id, participant_expected in zip(calls, (True, False)):
                participants = owner.participants(app_id)["participants"]
                self.assertEqual(any(not entry["owner"] for entry in participants), participant_expected)
            retire()

        with (patch.object(store, "detach", side_effect=fail_first),
              patch.object(store, "retire_connection", side_effect=inspect_then_retire) as retire_once):
            self.assertFalse(router.close())
        retire_once.assert_called_once_with()
        self.assertEqual(router.pending_memberships, {calls[0]})
        for app_id in (first, second):
            participants = owner.participants(app_id)["participants"]
            self.assertTrue(all(entry["owner"] for entry in participants))
            self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_attach_revoked_during_connection_is_unpublished_and_can_reattach(self):
        router, owner, app_id, process, _ = self.attachment_fixture()
        failed_peer, admitted_peer = Client(), Client()

        def lose_membership(_, *, before_client_start):
            before_client_start()
            owner.share(app_id, "private")
            return failed_peer

        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1})):
            with (patch.object(App, "direct_peer", side_effect=lose_membership),
                  self.assertRaises(SharedError) as denied):
                router.run_tool("mss_attach_app", {"app_id": app_id})
            self.assertEqual(denied.exception.code, "NOT_ATTACHED")
            self.assertNotIn(app_id, router.apps)
            self.assertEqual(failed_peer.closed, 1)
            self.assertEqual([p["connection_id"] for p in owner.participants(app_id)["participants"]], ["owner"])

            owner.share(app_id, "read")
            with patch.object(App, "direct_peer", return_value=admitted_peer):
                result = router.run_tool("mss_attach_app", {"app_id": app_id})
            self.assertEqual(result["structuredContent"]["mode"], "read")
            self.assertIs(router.apps[app_id].peer, admitted_peer)
            self.assertEqual(failed_peer.closed, 1)
            self.assertEqual(admitted_peer.closed, 0)

    def test_refused_attachment_does_not_create_app_history(self):
        for expected_code, guest_refused, session_id in (
            ("MSS_ERROR", OSError("fixture guest identity unavailable"), 1),
            ("ACCESS_DENIED", None, 2),
        ):
            with self.subTest(expected_code=expected_code):
                router, owner, app_id, process, _ = self.attachment_fixture()
                router.initialized = True
                self.assertFalse(router.root.exists())

                def attach(request_id):
                    return router.handle({
                        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                        "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                    })["result"]

                with (patch.object(mss, "confirm_app", side_effect=guest_refused, return_value=process),
                      patch.object(mss, "process_identity", return_value={"windows_session": session_id}),
                      patch.object(App, "direct_peer") as peer):
                    for request_id in range(1, 4):
                        refused = attach(request_id)
                        self.assertTrue(refused["isError"])
                        self.assertEqual(refused["structuredContent"]["code"], expected_code)
                        self.assertNotIn(app_id, router.apps)
                        self.assertNotIn(app_id, router.pending_memberships)
                        self.assertEqual([p["connection_id"] for p in owner.participants(app_id)["participants"]],
                                         ["owner"])
                    peer.assert_not_called()
                self.assertFalse(router.root.exists(), "refused attempts created attachment history")
                self.assertEqual(owner.app(app_id)["state"], "READY")

                client = Client()

                def open_peer(_, *, before_client_start):
                    before_client_start()
                    return client

                with (patch.object(mss, "confirm_app", return_value=process),
                      patch.object(mss, "process_identity", return_value={"windows_session": 1}),
                      patch.object(App, "direct_peer", side_effect=open_peer) as peer):
                    admitted = attach(4)
                self.assertFalse(admitted["isError"])
                self.assertIs(router.apps[app_id].peer, client)
                self.assertTrue(router.apps[app_id].artifacts.is_dir())
                peer.assert_called_once()

    def test_attachment_rechecks_guest_identity_before_starting_remote(self):
        router, owner, app_id, process, _ = self.attachment_fixture()
        router.initialized = True

        def open_peer(_, *, before_client_start):
            self.assertTrue(router.root.is_dir())
            before_client_start()
            self.fail("Remote client start was admitted after identity changed")

        with (patch.object(mss, "confirm_app",
                           side_effect=(process, OSError("fixture guest identity changed"))) as confirm,
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", side_effect=open_peer) as peer):
            refused = router.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
            })["result"]

        self.assertTrue(refused["isError"])
        self.assertEqual(refused["structuredContent"]["code"], "MSS_ERROR")
        self.assertEqual(confirm.call_count, 2)
        peer.assert_called_once()
        self.assertNotIn(app_id, router.apps)
        self.assertNotIn(app_id, router.pending_memberships)
        self.assertEqual([p["connection_id"] for p in owner.participants(app_id)["participants"]], ["owner"])
        self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_mcp_shutdown_during_attachment_does_not_publish_ready(self):
        for stop_at in ("store", "membership", "identity", "ready"):
            with self.subTest(stop_at=stop_at):
                router, owner, app_id, process, _ = self.attachment_fixture()
                router.initialized = True
                client = Client()

                def store():
                    if stop_at == "store":
                        router.begin_shutdown()
                    return router.shared

                attach = router.shared.attach

                def admit_membership(*args, **kwargs):
                    result = attach(*args, **kwargs)
                    if stop_at == "membership":
                        router.begin_shutdown()
                    return result

                def confirm(*_):
                    if stop_at == "identity":
                        router.begin_shutdown()
                    return process

                def open_peer(_, *, before_client_start):
                    before_client_start()
                    router.begin_shutdown()
                    return client

                with (patch.object(router, "store", side_effect=store),
                      patch.object(router.shared, "attach", side_effect=admit_membership) as admit,
                      patch.object(mss, "confirm_app", side_effect=confirm) as confirm_identity,
                      patch.object(mss, "process_identity", return_value={"windows_session": 1}),
                      patch.object(App, "direct_peer", side_effect=open_peer) as open_remote):
                    result = router.handle({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                    })["result"]

                self.assertTrue(result["isError"])
                self.assertEqual(result["structuredContent"]["code"], "CONNECTION_CLOSING")
                self.assertEqual(admit.call_count, int(stop_at != "store"))
                if stop_at in {"store", "membership"}:
                    confirm_identity.assert_not_called()
                self.assertEqual(open_remote.call_count, int(stop_at == "ready"))
                self.assertEqual(client.closed, int(stop_at == "ready"))
                self.assertNotIn(app_id, router.apps)
                self.assertNotIn(app_id, router.pending_memberships)
                self.assertEqual([p["connection_id"] for p in owner.participants(app_id)["participants"]], ["owner"])
                self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_attach_owner_lost_during_connection_cannot_publish_ready(self):
        router, _, app_id, process, owner_liveness = self.attachment_fixture()
        client = Client()

        def lose_owner(_, *, before_client_start):
            before_client_start()
            owner_liveness["live"] = False
            return client

        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", side_effect=lose_owner)):
            with self.assertRaises(ToolFailure) as denied:
                router.run_tool("mss_attach_app", {"app_id": app_id})
        self.assertEqual(denied.exception.code, "APP_UNAVAILABLE")
        self.assertNotIn(app_id, router.apps)
        self.assertEqual(client.closed, 1)
        self.assertEqual(router.shared.app(app_id)["state"], "OWNER_LOST")

    def test_attach_close_failure_still_releases_membership_and_reports_uncertainty(self):
        router, _, app_id, process, owner_liveness = self.attachment_fixture()
        client = Client()

        def lose_owner(_, *, before_client_start):
            before_client_start()
            owner_liveness["live"] = False
            return client

        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", side_effect=lose_owner),
              patch.object(client, "close", side_effect=ToolFailure("CLEANUP_PENDING", "fixture timeout")) as close):
            with self.assertRaises(ToolFailure) as failed:
                router.run_tool("mss_attach_app", {"app_id": app_id})
        self.assertEqual(failed.exception.code, "CLEANUP_PENDING")
        self.assertEqual(failed.exception.__cause__.code, "APP_UNAVAILABLE")
        self.assertIn("Remote client exit", str(failed.exception))
        retained = router.apps[app_id]
        self.assertEqual((retained.state, retained.detach_membership), ("DETACHING", "RELEASED"))
        self.assertIs(retained.peer, client)
        close.assert_called_once_with()
        with self.assertRaises(ToolFailure) as denied:
            router.attach(app_id)
        self.assertEqual(denied.exception.code, "CLEANUP_PENDING")
        with self.assertRaises(ToolFailure) as waiting:
            router.detach(app_id)
        self.assertEqual(waiting.exception.code, "CLEANUP_PENDING")
        client.process.poll = lambda: 0
        with patch.object(router.shared, "detach", wraps=router.shared.detach) as detach:
            self.assertEqual(router.detach(app_id)["structuredContent"]["state"], "DETACHED")
        detach.assert_not_called()
        self.assertNotIn(app_id, router.apps)
        with self.assertRaises(SharedError) as denied:
            router.shared.permission(app_id)
        self.assertEqual(denied.exception.code, "NOT_ATTACHED")

    def test_failed_initial_remote_handshake_keeps_only_cleanup_authority(self):
        router, owner, app_id, process, _ = self.attachment_fixture()
        remote_dir = router.root.parent / "remote-fixture"
        remote_dir.mkdir()
        (remote_dir / "makepad-remote-31.json").write_text(json.dumps({
            "pid": 31, "app": "app.exe", "socket": "tcp:127.0.0.1:1234", "token": "a" * 64,
        }), encoding="utf-8")
        store = router.shared
        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "discovery_directory", return_value=remote_dir),
              patch.object(mss, "Peer") as create,
              patch.object(router, "release_attachment_membership", return_value=False)):
            client = create.return_value
            client.request.side_effect = mss.TransportFailure("synthetic handshake failure")
            client.close.side_effect = ToolFailure("CLEANUP_PENDING", "synthetic wait expired")
            client.process.poll.return_value = None
            with self.assertRaises(ToolFailure) as failed:
                router.attach(app_id)
            self.assertEqual(failed.exception.code, "CLEANUP_PENDING")
            self.assertIn("membership release", str(failed.exception))
            client.close.assert_called_once_with()
            client.call.assert_not_called()
        self.assertIs(router.apps[app_id].peer, client)
        self.assertEqual(router.apps[app_id].state, "DETACHING")
        self.assertNotIn(app_id, router.pending_memberships)
        self.assertEqual(router.run_tool("mss_find_app", {})["structuredContent"]["apps"], [])
        with self.assertRaises(ToolFailure) as denied:
            router.run_tool("mss_status", {"app_id": app_id})
        self.assertEqual(denied.exception.code, "CLEANUP_PENDING")

        with patch.object(store, "detach", wraps=store.detach) as detach:
            with self.assertRaises(ToolFailure) as pending:
                router.detach(app_id)
            self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
            self.assertEqual(router.apps[app_id].detach_membership, "RELEASED")
            client.process.poll.return_value = 0
            self.assertEqual(router.detach(app_id)["structuredContent"]["state"], "DETACHED")
        detach.assert_called_once_with(app_id)
        client.close.assert_called_once_with()
        self.assertNotIn(app_id, router.apps)
        self.assertEqual(owner.app(app_id)["state"], "READY")
        fresh = Client()
        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", return_value=fresh)):
            self.assertEqual(router.attach(app_id)["structuredContent"]["state"], "READY")
        self.assertIs(router.apps[app_id].peer, fresh)
        self.assertEqual(router.detach(app_id)["structuredContent"]["state"], "DETACHED")
        self.assertEqual(fresh.closed, 1)

    def fixture(self, detach):
        router = Router.__new__(Router)
        router.store = lambda: SimpleNamespace(detach=detach)
        router.pending_memberships = set()
        app = App('todo', 'app_fixture', Path('unused'))
        app.participant, app.state, app.peer = True, 'READY', Client()
        router.apps = {app.app_id: app}
        return router, app

    def test_detach_serializes_with_lazy_read_client_creation(self):
        router, app = self.fixture(lambda app_id: None)
        creating, release, done = Event(), Event(), Event()
        reader_client = Client()
        primary = app.peer
        app.ensure_ready = lambda **kwargs: None
        def create(directory):
            creating.set()
            self.assertTrue(release.wait(2))
            return reader_client
        app.direct_peer = create
        app.call = lambda *args, **kwargs: {'content': []}
        read = Thread(target=app.read_call, args=('mss_ui_tree', {}))
        read.start()
        self.assertTrue(creating.wait(2))
        def detach():
            router.detach(app.app_id)
            done.set()
        detach_thread = Thread(target=detach)
        detach_thread.start()
        self.assertFalse(done.wait(.05))
        release.set()
        read.join(2)
        detach_thread.join(2)
        self.assertTrue(done.is_set())
        self.assertEqual(reader_client.closed, 1)
        self.assertEqual(primary.closed, 1)
        self.assertIsNone(app.peer)
        self.assertIsNone(app.read_peer)
        self.assertNotIn(app.app_id, router.apps)

    def test_detach_closes_own_clients_when_membership_commit_is_uncertain(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                router, owner, app_id, process, _ = self.attachment_fixture()
                primary, reader = Client(), Client()
                with (patch.object(mss, "confirm_app", return_value=process),
                      patch.object(mss, "process_identity", return_value={"windows_session": 1}),
                      patch.object(App, "direct_peer", return_value=primary)):
                    router.attach(app_id)
                router.apps[app_id].read_peer = reader
                detach_membership = router.shared.detach

                def lose_reply(app_id):
                    if committed:
                        detach_membership(app_id)
                    raise sqlite3.OperationalError("fixture membership write failure")

                with (patch.object(router.shared, "detach", side_effect=lose_reply) as detach,
                      closing(sqlite3.connect(router.shared.path, isolation_level=None)) as writer):
                    if not committed:
                        writer.execute("BEGIN IMMEDIATE")
                    if committed:
                        result = router.detach(app_id)["structuredContent"]
                        self.assertEqual(result["state"], "DETACHED")
                    else:
                        with self.assertRaises(ToolFailure) as failure:
                            router.detach(app_id)
                        self.assertEqual(failure.exception.code, "CLEANUP_PENDING")
                        self.assertEqual(router.apps[app_id].state, "DETACHING")
                        self.assertEqual(router.apps[app_id].detach_membership, "ACTIVE")
                        writer.rollback()
                        listed = router.run_tool("mss_find_app", {})["structuredContent"]["apps"]
                        self.assertEqual(listed, [])
                    detach.assert_called_once_with(app_id)
                self.assertEqual((primary.closed, reader.closed), (1, 1))
                self.assertEqual(owner.app(app_id)["state"], "READY")
                if not committed:
                    result = router.detach(app_id)["structuredContent"]
                    self.assertEqual(result["state"], "DETACHED")
                    self.assertEqual((primary.closed, reader.closed), (1, 1))
                self.assertNotIn(app_id, router.apps)

    def test_detach_closes_own_peers_independently_with_one_deadline(self):
        router, owner, app_id, process, _ = self.attachment_fixture()
        primary, reader = Client(), Client()
        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(App, "direct_peer", return_value=primary)):
            router.attach(app_id)
        app = router.apps[app_id]
        app.read_peer = reader
        primary_closed = Event()
        reader_saw_primary = []

        def close_primary(*, deadline=None):
            primary_closed.set()

        def close_reader(*, deadline=None):
            reader_saw_primary.append(primary_closed.wait(1))
            raise ToolFailure("CLEANUP_PENDING", "fixture reader exit not yet observed")

        with (patch.object(primary, "close", side_effect=close_primary) as first,
              patch.object(reader, "close", side_effect=close_reader) as second):
            with self.assertRaises(ToolFailure) as pending:
                router.detach(app_id)
            self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
            self.assertEqual(reader_saw_primary, [True])
            self.assertEqual(first.call_count, 1)
            self.assertEqual(second.call_count, 1)
            self.assertEqual(first.call_args.kwargs, second.call_args.kwargs)
            self.assertIsInstance(first.call_args.kwargs.get("deadline"), float)
            self.assertIsNone(app.peer)
            self.assertIs(app.read_peer, reader)
            self.assertEqual(owner.app(app_id)["state"], "READY")

            reader.process.poll = lambda: 0
            result = router.detach(app_id)["structuredContent"]
            self.assertEqual(result, {"app_id": app_id, "state": "DETACHED", "app_closed": False})
            self.assertEqual(first.call_count, 1)
            self.assertEqual(second.call_count, 1)
        self.assertNotIn(app_id, router.apps)
        self.assertEqual(owner.app(app_id)["state"], "READY")

    def test_detach_keeps_uncertain_submission_and_finishes_other_channel(self):
        for rejected, accepted in (("read_peer", False), ("peer", False), ("read_peer", True)):
            with self.subTest(rejected=rejected, accepted=accepted):
                detach_membership = Mock()
                router, app = self.fixture(detach_membership)
                clients = {"peer": app.peer, "read_peer": Client()}
                app.read_peer = clients["read_peer"]
                uncertain = clients[rejected]
                other = clients["peer" if rejected == "read_peer" else "read_peer"]

                class FailingSubmission(mss.ThreadPoolExecutor):
                    def submit(self, callback, *args, **kwargs):
                        if callback.__self__ is uncertain:
                            if accepted:
                                super().submit(callback, *args, **kwargs)
                            raise RuntimeError("fixture close submission failed")
                        return super().submit(callback, *args, **kwargs)

                with patch.object(mss, "ThreadPoolExecutor", FailingSubmission):
                    with self.assertRaises(ToolFailure) as pending:
                        router.detach(app.app_id)
                self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                self.assertEqual(app.state, "DETACHING")
                self.assertIs(getattr(app, rejected), uncertain)
                self.assertEqual(other.closed, 1)
                self.assertEqual(uncertain.closed, int(accepted))

                with self.assertRaises(ToolFailure) as still_pending:
                    router.detach(app.app_id)
                self.assertEqual(still_pending.exception.code, "CLEANUP_PENDING")
                uncertain.process.poll = lambda: 0
                result = router.detach(app.app_id)["structuredContent"]
                self.assertEqual(result, {"app_id": app.app_id, "state": "DETACHED", "app_closed": False})
                self.assertEqual((other.closed, uncertain.closed), (1, int(accepted)))
                detach_membership.assert_called_once_with(app.app_id)
                self.assertNotIn(app.app_id, router.apps)

    def test_detach_observes_failed_reader_without_repeating_either_close(self):
        router, app = self.fixture(lambda app_id: None)
        primary, reader = app.peer, Client()
        app.read_peer = reader
        with patch.object(reader, "close", side_effect=ToolFailure("CLEANUP_PENDING", "fixture EOF")) as close:
            with self.assertRaises(ToolFailure) as pending:
                router.detach(app.app_id)
            self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
            self.assertEqual(primary.closed, 1)
            self.assertEqual(app.state, "DETACHING")
            with self.assertRaises(ToolFailure) as still_pending:
                router.detach(app.app_id)
            self.assertEqual(still_pending.exception.code, "CLEANUP_PENDING")
            reader.process.poll = lambda: 0
            result = router.detach(app.app_id)["structuredContent"]
            self.assertEqual(result["state"], "DETACHED")
            close.assert_called_once()
            self.assertIsInstance(close.call_args.kwargs.get("deadline"), float)
        self.assertEqual(primary.closed, 1)
        self.assertNotIn(app.app_id, router.apps)

    def test_detach_does_not_repeat_membership_write_without_readback(self):
        store = SimpleNamespace()
        with (patch.object(store, "detach", create=True, side_effect=sqlite3.OperationalError("write")) as detach,
              patch.object(store, "attachment_membership", create=True,
                           side_effect=sqlite3.OperationalError("read")) as read):
            router, app = self.fixture(detach)
            router.store = lambda: store
            primary = app.peer
            for _ in range(2):
                with self.assertRaises(ToolFailure) as pending:
                    router.detach(app.app_id)
                self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
            detach.assert_called_once_with(app.app_id)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(app.detach_membership, "UNKNOWN")
            self.assertEqual(primary.closed, 1)

    def test_detach_with_stale_local_reference_leaves_new_attachment_intact(self):
        detach = Mock()
        router, old = self.fixture(detach)
        current = App(old.profile, old.app_id, old.directory)
        current.participant, current.state, current.peer = True, "READY", Client()
        router.apps[old.app_id] = current

        with (patch.object(router, "get_app", return_value=old),
              self.assertRaises(ToolFailure) as rejected):
            router.detach(old.app_id)

        self.assertEqual(rejected.exception.code, "NOT_ATTACHED")
        detach.assert_not_called()
        self.assertEqual(old.peer.closed, 0)
        self.assertEqual(current.peer.closed, 0)
        self.assertIs(router.apps[old.app_id], current)

    def test_revoked_participant_can_still_release_its_own_clients(self):
        def revoked(app_id):
            raise SharedError('NOT_ATTACHED', 'Owner already revoked')
        router, app = self.fixture(revoked)
        primary, reader = app.peer, Client()
        app.read_peer = reader
        result = router.detach(app.app_id)
        self.assertFalse(result['isError'])
        self.assertEqual(primary.closed, 1)
        self.assertEqual(reader.closed, 1)
        self.assertIsNone(app.peer)
        self.assertIsNone(app.read_peer)
        self.assertNotIn(app.app_id, router.apps)


if __name__ == '__main__':
    unittest.main()
