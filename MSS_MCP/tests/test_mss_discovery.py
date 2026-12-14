"""Router checks for the owned Remote discovery directory, without native apps."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

tools = Path(os.environ.get("MSS_TEST_TOOLS", Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(tools))

import mss_universal as mss
from mss_shared import Store
from test_mss_resize import png_bytes


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.session_id = "a" * 32
        self.session = root / "sessions" / f"todo-{self.session_id}"
        self.session.mkdir(parents=True)
        self.remote = root / "MSS-Remote" / self.session_id
        self.remote.mkdir(parents=True)
        app_image = root / "todo.exe"
        profile = root / "profile.json"
        profile.write_text(json.dumps({"remote_executable": str(root / "makepad-remote.exe")}), encoding="utf-8")
        profile_digest = hashlib.sha256(profile.read_bytes()).hexdigest()
        self.remote_exe = root / "makepad-remote.exe"
        self.remote_exe.write_bytes(b"inert Remote fixture, never executed")
        remote_digest = hashlib.sha256(self.remote_exe.read_bytes()).hexdigest()
        self.app = mss.App("todo", "app_a", root)
        self.app.plan = mss.LaunchPlan([], root / "work", {"TEMP": "ignored", "TMP": "ignored"},
                                       self.session.parent, app_image, "a" * 64, remote_digest, "c" * 40,
                                       profile_digest, "semantic")
        self.app.receipt_path = self.session / "session.json"
        self.app.identity = {"app_pid": 321, "app_birth_utc": "2026-11-13T01:00:00Z",
                             "app_image": str(app_image), "session_id": self.session_id,
                             "remote_directory": str(self.remote)}
        self.receipt = self.app.identity | {
            "status": "READY", "profile_id": "todo", "profile_sha256": profile_digest,
            "app_sha256": "a" * 64, "remote_sha256": remote_digest,
            "makepad_revision_declared": "c" * 40,
        }
        self.discovery = {"pid": 321, "app": "todo.exe", "socket": "tcp:127.0.0.1:1234", "token": "9" * 64}

    def write_receipt(self):
        self.app.receipt_path.write_text(json.dumps(self.receipt), encoding="utf-8")

    def test_visible_ready_receipt_requires_mode_and_owned_window_evidence(self):
        self.app.launch_mode = "visible"
        for fields in ({}, {"launch_mode": "hidden", "window_visibility": "VISIBLE_AT_READY"},
                       {"launch_mode": "visible"}, {"launch_mode": "visible", "window_visibility": "GUESS"}):
            with self.subTest(fields=fields):
                self.app.receipt_path.write_text(json.dumps(self.receipt | fields), encoding="utf-8")
                with self.assertRaises(mss.ToolFailure) as refused:
                    self.app.receipt()
                self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
        visible = {"launch_mode": "visible", "window_visibility": "VISIBLE_AT_READY"}
        self.receipt |= visible
        self.write_receipt()
        self.assertEqual(self.app.receipt(), self.receipt)
        self.app.identity |= visible
        self.receipt.pop("window_visibility")
        self.receipt["status"] = "CLOSED"
        self.write_receipt()
        with self.assertRaises(mss.ToolFailure) as refused:
            self.app.receipt()
        self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")

    def test_visible_failure_receipt_remains_available_for_owned_cleanup(self):
        self.app.launch_mode = "visible"
        self.receipt.update(launch_mode="visible", status="FAILED_CLOSED")
        self.write_receipt()
        self.assertEqual(self.app.receipt(), self.receipt)

    def test_launcher_receipt_reads_only_limit_plus_one_before_decoding(self):
        self.write_receipt()
        path = self.app.receipt_path
        valid = path.read_bytes()
        limit = len(valid)
        open_file = mss.hold_regular_read
        read_sizes = []

        @contextmanager
        def observe_read(file, **kwargs):
            self.assertEqual(kwargs["expected_path"], path)
            with open_file(file, **kwargs) as stream:
                def read(size=-1):
                    read_sizes.append(size)
                    return stream.read(size)

                yield SimpleNamespace(read=read)

        with (patch.object(mss, "MAX_LAUNCHER_RECEIPT_BYTES", limit),
              patch.object(mss, "hold_regular_read", observe_read)):
            self.assertEqual(self.app.receipt(), self.receipt)

        path.write_bytes(valid + b" ")
        with (patch.object(mss, "MAX_LAUNCHER_RECEIPT_BYTES", limit),
              patch.object(mss, "hold_regular_read", observe_read),
              patch.object(mss.json, "loads", wraps=mss.json.loads) as decode,
              self.assertRaises(mss.ToolFailure) as refused):
            self.app.receipt()
        decode.assert_not_called()
        self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
        self.assertEqual(read_sizes, [limit + 1, limit + 1])

    def test_launcher_receipt_refuses_writers_and_observes_the_next_published_revision(self):
        self.receipt["receipt_revision"] = 1
        self.write_receipt()
        path = self.app.receipt_path
        open_file = mss.hold_regular_read

        @contextmanager
        def observe_sharing(file, **kwargs):
            self.assertTrue(kwargs["share_delete"])
            self.assertFalse(kwargs.get("share_updates", False))
            with open_file(file, **kwargs) as stream:
                with self.assertRaises(PermissionError):
                    with path.open("r+b"):
                        self.fail("A launcher receipt reader admitted a competing write handle")
                yield stream

        with patch.object(mss, "hold_regular_read", observe_sharing):
            self.assertEqual(self.app.receipt(), self.receipt)
            self.receipt["receipt_revision"] = 2
            replacement = path.with_suffix(".new")
            replacement.write_bytes(mss.json_bytes(self.receipt))
            os.replace(replacement, path)
            self.assertEqual(self.app.receipt(), self.receipt)

    def test_launcher_receipt_rejects_duplicate_decoded_identity(self):
        self.write_receipt()
        path = self.app.receipt_path
        valid = path.read_bytes()
        duplicate = rb'{"app_\u0070id":999,' + valid[1:]
        path.write_bytes(duplicate)

        with self.assertRaises(mss.ToolFailure) as refusal:
            self.app.receipt()
        self.assertEqual(refusal.exception.code, "IDENTITY_UNVERIFIED")
        self.assertEqual(path.read_bytes(), duplicate)

        path.write_bytes(valid)
        self.assertEqual(self.app.receipt(), self.receipt)

    def test_current_revision_receipt_requires_the_bound_launcher_source_digest(self):
        self.app.launcher_sha256 = "a1" * 32
        self.receipt.update(receipt_revision=1, launcher_script_sha256=self.app.launcher_sha256.upper())
        self.write_receipt()
        self.assertEqual(self.app.receipt(), self.receipt)

        for pin in (None, "b2" * 32):
            with self.subTest(pin=pin):
                if pin is None:
                    self.receipt.pop("launcher_script_sha256", None)
                else:
                    self.receipt["launcher_script_sha256"] = pin
                self.write_receipt()
                with self.assertRaises(mss.ToolFailure) as receipt_refused:
                    self.app.receipt()
                self.assertEqual(receipt_refused.exception.code, "IDENTITY_UNVERIFIED")
                with patch.object(mss, "Peer") as create, self.assertRaises(mss.ToolFailure) as refused:
                    self.app.direct_peer(self.session)
                self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                self.assertIn("Launcher source binding", str(refused.exception))
                create.assert_not_called()

    @staticmethod
    def invalid_bootstrap_statuses(image_name):
        valid = {"pid": 321, "app": image_name, "w": [{"i": 0}]}
        return [
            None, [], valid | {"pid": 321.0}, valid | {"app": []},
            valid | {"w": "0"}, valid | {"w": []}, valid | {"w": [{}]},
            valid | {"w": [{"i": 0.0}]}, valid | {"w": [{"i": 0}, {"i": 0}]},
        ]

    def test_native_status_refuses_invalid_owner_readiness(self):
        self.write_receipt()
        catalog = SimpleNamespace(launcher_sha256="a1" * 32,
                                  prepare=lambda *_: nullcontext(self.app.plan))
        for index, status in enumerate(self.invalid_bootstrap_statuses(self.app.plan.app_image.name)):
            with self.subTest(status=status):
                app = mss.App("todo", "app_owner_fixture", self.app.directory / f"start-{index}")
                self.addCleanup(app.stack.close)
                with (patch.object(mss, "Peer") as create,
                      patch.object(mss, "confirm_app", return_value={"windows_session": 1}) as confirm):
                    peer = create.return_value
                    peer.request.side_effect = [
                        {"protocolVersion": mss.VERSIONS[0]}, {"tools": [{"name": "ui__status"}]},
                    ]
                    peer.call.return_value = mss.result_json(status)
                    with self.assertRaises(mss.ToolFailure) as failure:
                        app.start(catalog)
                self.assertEqual(failure.exception.code, "IDENTITY_UNVERIFIED")
                self.assertEqual(app.state, "STARTING")
                self.assertIsNone(app.identity)
                self.assertFalse((app.directory / "ownership.json").exists())
                self.assertIs(app.peer, peer)
                peer.close.assert_not_called()
                confirm.assert_not_called()

    def test_owner_bootstrap_checks_launcher_discovery_handoff(self):
        target = self.remote / "makepad-remote-321.json"
        payload = json.dumps(self.discovery).encode()
        expected = hashlib.sha256(payload).hexdigest().upper()
        catalog = SimpleNamespace(launcher_sha256="a1" * 32,
                                  prepare=lambda *_: nullcontext(self.app.plan))

        extra = self.remote / "makepad-remote-322.json"
        for stage in ("stable", "wrong digest", "invalid digest", "extra before list", "extra during list",
                      "replace at tools/list", "remove at status", "extra during status"):
            with self.subTest(stage=stage):
                extra.unlink(missing_ok=True)
                if stage == "extra before list":
                    extra.write_bytes(b"{}")
                target.write_bytes(payload)
                staged = target.with_suffix(".new")
                staged.write_bytes(payload)
                self.receipt["remote_discovery_sha256"] = {
                    "wrong digest": "0" * 64, "invalid digest": True,
                }.get(stage, expected)
                self.write_receipt()
                app = mss.App("todo", "app_owner_fixture", self.app.directory / ("handoff-" + stage.replace("/", "-")))
                self.addCleanup(app.stack.close)

                def request(method, _params, **_options):
                    if method == "initialize":
                        return {"protocolVersion": mss.VERSIONS[0]}
                    self.assertEqual(method, "tools/list")
                    if stage == "replace at tools/list":
                        staged.replace(target)
                    if stage == "extra during list":
                        extra.write_bytes(b"{}")
                    return {"tools": [{"name": "ui__status"}]}

                def status(_method, _params):
                    if stage == "remove at status":
                        target.unlink()
                    if stage == "extra during status":
                        extra.write_bytes(b"{}")
                    return mss.result_json({"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})

                with (patch.object(mss, "Peer") as create,
                      patch.object(mss, "confirm_app", return_value={"windows_session": 1}) as confirm):
                    peer = create.return_value
                    peer.request.side_effect = request
                    peer.call.side_effect = status
                    if stage == "stable":
                        app.start(catalog)
                        self.assertEqual(app.state, "READY")
                        self.assertEqual(app.identity.get("remote_discovery_sha256"), expected)
                        self.assertTrue((app.directory / "ownership.json").is_file())
                        peer.call.assert_called_once_with("ui__status", {})
                        confirm.assert_called_once()
                    else:
                        with self.assertRaises(mss.ToolFailure) as refused:
                            app.start(catalog)
                        self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                        self.assertNotIn(self.discovery["token"], str(refused.exception))
                        self.assertIs(app.peer, peer)
                        self.assertEqual(app.state, "STARTING")
                        self.assertFalse((app.directory / "ownership.json").exists())
                        early = stage in {"wrong digest", "invalid digest", "extra before list"}
                        self.assertEqual(peer.request.call_count, 1 if early else 2)
                        if stage in {"remove at status", "extra during status"}:
                            peer.call.assert_called_once_with("ui__status", {})
                        else:
                            peer.call.assert_not_called()
                        peer.close.assert_not_called()
                        confirm.assert_not_called()

    @contextmanager
    def attachment_fixture(self, profile="todo", *, owner_access="semantic", owner_presses=(),
                           bind_discovery=False, native_tools=None, launch_mode="hidden"):
        root = self.app.directory
        connections = root / "proof" / "mss-universal" / "connections"
        owner_root, viewer_root = connections / "owner", connections / "viewer"
        app_id = "app_" + "1" * 32
        owned_app = mss.App(profile, app_id, owner_root / app_id, launch_mode=launch_mode)
        self.addCleanup(owned_app.stack.close)
        app_image = root / "owned-fixture.exe"
        app_image.write_bytes(b"inert app file")
        app_digest = hashlib.sha256(app_image.read_bytes()).hexdigest()
        launcher_digest = "a1" * 32
        remote_digest = self.app.plan.remote_sha256
        process = {"pid": 321, "birth": 42, "image": str(app_image), "windows_session": 1}
        discovery = self.discovery | {"app": app_image.name, "started_ms": 2, "caps": ["ui/1"]}
        discovery_file = self.remote / "makepad-remote-321.json"
        discovery_file.write_text(json.dumps(discovery), encoding="utf-8")
        status = mss.result_json({"pid": process["pid"], "app": app_image.name, "w": [{"i": 0}]})

        @contextmanager
        def prepare(profile_id, directory, _build, *, launch_mode="hidden"):
            work, sessions = directory / "work", directory / "sessions"
            receipt_directory = sessions / f"{profile_id}-{self.session_id}"
            work.mkdir()
            receipt_directory.mkdir(parents=True)
            mode_fields = ({"launch_mode": "visible", "visible_native_supported": True}
                           if launch_mode == "visible" else {})
            profile_bytes = json.dumps({"app_executable": str(app_image),
                                        "remote_executable": str(self.remote_exe),
                                        "app_sha256": app_digest, "remote_sha256": remote_digest,
                                        "makepad_revision": "c" * 40,
                                        "session_root": str(sessions),
                                        "working_directory": str(work)} | mode_fields).encode()
            (directory / "profile.json").write_bytes(profile_bytes)
            plan = mss.LaunchPlan([], work, {}, sessions, app_image, app_digest, remote_digest,
                                  "c" * 40, hashlib.sha256(profile_bytes).hexdigest(), owner_access,
                                  allowed_press_paths=owner_presses, launch_mode=launch_mode)
            launch_receipt = self.receipt | {
                "app_image": str(app_image), "profile_sha256": plan.profile_sha256,
                "app_sha256": plan.app_sha256, "receipt_revision": 1, "profile_id": profile_id,
                "launcher_script_sha256": launcher_digest.upper(),
            }
            if mode_fields:
                launch_receipt.update(launch_mode="visible", window_visibility="VISIBLE_AT_READY")
            if bind_discovery:
                launch_receipt["remote_discovery_sha256"] = hashlib.sha256(discovery_file.read_bytes()).hexdigest()
            (receipt_directory / "session.json").write_text(json.dumps(launch_receipt), encoding="utf-8")
            yield plan

        owner_catalog = SimpleNamespace(launcher_sha256=launcher_digest, prepare=prepare)
        owner = mss.Router.__new__(mss.Router)
        owner.apps_lock = RLock()
        owner.shared = Store(root / "attach-fixture.sqlite3", "owner",
                             {"pid": 3, "birth": 33, "windows_session": 1}, lambda _: True)

        def viewer(connection, pid, *, access="semantic", presses=()):
            viewer_catalog = SimpleNamespace(repo=root, data_root=root, entries={profile: {"access": access}},
                                             launcher_sha256="d4" * 32, press_paths=lambda *_: presses)
            router = mss.Router.__new__(mss.Router)
            router.apps_lock = RLock()
            router.attachment_capture_budget = mss.CaptureBudget()
            router.direct_peer_logs = mss.DirectPeerLogBudget()
            router.pending_memberships = set()
            router.root, router.catalog, router.apps = viewer_root / connection, viewer_catalog, {}
            router.shared = Store(root / "attach-fixture.sqlite3", connection,
                                  {"pid": pid, "birth": pid, "windows_session": 1}, lambda _: True)
            return router

        with (patch.object(mss, "confirm_app", return_value=process),
              patch.object(mss, "process_identity", return_value={"windows_session": 1}),
              patch.object(mss, "Peer") as create_peer):
            tools = ["ui__status"] if native_tools is None else native_tools
            create_peer.return_value.request.side_effect = [{"protocolVersion": mss.VERSIONS[0]},
                                                            {"tools": [{"name": name} for name in tools]}]
            create_peer.return_value.call.return_value = status
            create_peer.return_value.process.poll.return_value = None
            owned_app.start(owner_catalog)
            create_peer.return_value.request.side_effect = None
            yield owned_app, owner, viewer, create_peer

    def test_launch_refuses_linked_lifecycle_receipt_before_ownership_is_established(self):
        root = self.app.directory
        original = root / "other-ownership-evidence.json"
        keep = b'{"record":"unrelated ownership"}'
        original.write_bytes(keep)
        real_open = Path.open
        linked = []

        def open_at_ownership(path, mode="r", *args, **options):
            if path.name == "ownership.json" and mode in ("wb", "xb"):
                os.link(original, path)
                linked.append(path)
            return real_open(path, mode, *args, **options)

        with patch.object(Path, "open", open_at_ownership):
            with self.assertRaises(FileExistsError):
                with self.attachment_fixture():
                    self.fail("Ownership accepted pre-existing file")
        ownership, = linked
        self.assertEqual(original.stat().st_ino, ownership.stat().st_ino)
        self.assertEqual(original.read_bytes(), keep)
        self.assertEqual(ownership.read_bytes(), keep)

    def test_publish_rechecks_connection_after_entering_store_transaction(self):
        with self.attachment_fixture() as (app, owner, _, _):
            store = owner.shared
            owner.apps = {}
            store.publish("app_neighbor", {"profile": "todo", "state": "READY"})
            transaction = store._transaction

            @contextmanager
            def stop_at_writer_admission(*args, **options):
                with transaction(*args, **options) as db:
                    owner.stopping = True
                    yield db

            with (patch.object(store, "_transaction", side_effect=stop_at_writer_admission),
                  self.assertRaises(mss.ToolFailure) as error):
                owner.publish(app)

            self.assertEqual(error.exception.code, "CONNECTION_CLOSING")
            self.assertFalse(app.launch_publication_uncertain)
            self.assertNotIn(app.app_id, owner.apps)
            with self.assertRaises(mss.SharedError) as absent:
                store.app(app.app_id)
            self.assertEqual(absent.exception.code, "UNKNOWN_APP")
            self.assertEqual(store.app("app_neighbor")["state"], "READY")

    def test_visible_attachment_binds_the_launch_mode_and_keeps_read_permission(self):
        with self.attachment_fixture(launch_mode="visible") as (owned, owner, viewer, create):
            owner.publish(owned)
            owner.shared.share(owned.app_id, "read")
            observer = viewer("read-visible", 4)
            reply = observer.attach(owned.app_id)
            self.assertFalse(reply["isError"], reply)
            self.assertEqual(reply["structuredContent"]["launch_mode"], "visible")
            self.assertEqual(observer.permission(owned.app_id), "read")
            with self.assertRaises(mss.SharedError) as refused:
                observer.permission(owned.app_id, control=True)
            self.assertEqual(refused.exception.code, "CONTROL_REQUIRED")

            receipt = json.loads(owned.receipt_path.read_bytes())
            receipt["launch_mode"] = "hidden"
            receipt.pop("window_visibility")
            owned.receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            other = viewer("refused-visible", 5)
            create.reset_mock()
            with self.assertRaises(mss.ToolFailure) as inconsistent:
                other.attach(owned.app_id)
            self.assertEqual(inconsistent.exception.code, "IDENTITY_UNVERIFIED")
            create.assert_not_called()
            self.assertNotIn(owned.app_id, other.apps)

    def test_publish_retains_only_routed_native_capabilities_for_new_apps(self):
        supported = {"ui__status", "ui__activity", "ui__resize", "ui__grab", "ui__key", "ui__mouse",
                     "writer__export_fragment", "writer__paste_fragment", "logs__log"}
        extras = {f"unused__{index:03d}_{'x' * 256}" for index in range(512)}
        advertised = sorted(supported | extras)
        with self.attachment_fixture("rudraoffice", native_tools=advertised) as (app, owner, viewer, _):
            self.assertEqual(app.native_tools, supported | extras)
            legacy = owner.shared.publish("app_legacy", {"profile": "rudraoffice", "state": "CLOSED",
                                                        "native_tools": advertised})
            owner.publish(app)
            current = owner.shared.app(app.app_id)
            before = len(json.dumps(advertised, separators=(",", ":")))
            after = len(json.dumps(current["native_tools"], separators=(",", ":")))
            print(f"Native capability JSON bytes: advertised={before}, published={after}")
            self.assertEqual(current["native_tools"], sorted(supported))
            self.assertEqual(app.native_tools, supported | extras)
            self.assertEqual(owner.shared.app("app_legacy"), legacy)

            owner.shared.share(app.app_id, "control")
            observer = viewer("observer", 4)
            attached = observer.attach(app.app_id)
            self.assertFalse(attached["isError"], attached)
            self.assertIs(attached["structuredContent"]["human_view_resize"], True)
            self.assertIs(attached["structuredContent"]["human_view_control"], True)
            self.assertEqual(observer.apps[app.app_id].native_tools, supported)

    def test_native_status_refuses_invalid_attachment_and_releases_only_its_peer(self):
        with self.attachment_fixture() as (owned, owner, viewer, create):
            app_id = owned.app_id
            owner.publish(owned)
            owner.shared.share(app_id, "read")
            for index, status in enumerate(self.invalid_bootstrap_statuses(owned.plan.app_image.name)):
                with self.subTest(status=status):
                    observer = viewer(f"bad-status-{index}", index + 7)
                    observer.initialized = True
                    observer.pending_memberships = set()
                    peer = Mock()
                    peer.process.poll.return_value = None
                    peer.call.return_value = mss.result_json(status)
                    create.reset_mock()
                    create.return_value = peer
                    reply = observer.handle({
                        "jsonrpc": "2.0", "id": 37, "method": "tools/call",
                        "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                    })
                    self.assertEqual(reply["id"], 37)
                    refused = reply["result"]
                    self.assertTrue(refused["isError"], refused)
                    self.assertEqual(refused["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
                    create.assert_called_once()
                    peer.call.assert_called_once_with("ui__status", {})
                    peer.close.assert_called_once_with()
                    owned.peer.close.assert_not_called()
                    self.assertEqual(observer.apps, {})
                    self.assertEqual(observer.pending_memberships, set())
                    members = owner.shared.participants(app_id)["participants"]
                    self.assertEqual([row["connection_id"] for row in members], ["owner"])
                    self.assertEqual(owner.shared.app(app_id)["state"], "READY")

    def test_attachment_refuses_oversized_launcher_receipt_before_creating_client(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("receipt-observer", 7)
            observer.initialized = True
            path = owned_app.receipt_path
            valid = path.read_bytes()
            path.write_bytes(valid + b" ")
            create_peer.reset_mock()

            with patch.object(mss, "MAX_LAUNCHER_RECEIPT_BYTES", len(valid)):
                refusal = observer.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                })["result"]

            self.assertTrue(refusal["isError"], refusal)
            self.assertEqual(refusal["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            rows = owner.shared.participants(app_id)["participants"]
            self.assertEqual([row["connection_id"] for row in rows], ["owner"])
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            self.assertEqual(path.read_bytes(), valid + b" ")

    def test_attachment_refuses_duplicate_launcher_identity_before_client(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("duplicate-receipt-observer", 7)
            observer.initialized = True
            path = owned_app.receipt_path
            valid = path.read_bytes()
            duplicate = rb'{"app_\u0070id":999,' + valid[1:]
            path.write_bytes(duplicate)
            create_peer.reset_mock()
            refusal = observer.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
            })["result"]

            self.assertTrue(refusal["isError"], refusal)
            self.assertEqual(refusal["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertEqual([row["connection_id"] for row in owner.shared.participants(app_id)["participants"]],
                             ["owner"])
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            self.assertEqual(path.read_bytes(), duplicate)

    def test_attachment_refuses_a_receipt_opened_from_a_different_file_path(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("receipt-path-observer", 7)
            observer.initialized = True
            path = owned_app.receipt_path
            other = path.with_name("different.json")
            other.write_bytes(path.read_bytes())
            open_file = mss.hold_regular_read
            create_peer.reset_mock()

            def redirect(file, **kwargs):
                return open_file(other if file == path else file, **kwargs)

            with patch.object(mss, "hold_regular_read", redirect):
                result = observer.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                })["result"]

            self.assertTrue(result["isError"], result)
            self.assertEqual(result["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            members = owner.shared.participants(app_id)["participants"]
            self.assertEqual([row["connection_id"] for row in members], ["owner"])

    def test_attachment_refuses_a_profile_opened_from_a_different_file_path(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("profile-path-observer", 7)
            observer.initialized = True
            path = owned_app.directory / "profile.json"
            other = path.with_name("different.json")
            other.write_bytes(path.read_bytes())
            old_open, open_regular = Path.open, mss.hold_regular_read
            opened = []

            def redirect_path(file, *args, **kwargs):
                if file == path:
                    opened.append(other)
                    file = other
                return old_open(file, *args, **kwargs)

            def redirect_handle(file, **kwargs):
                if file == path:
                    opened.append(other)
                    file = other
                return open_regular(file, **kwargs)

            request = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
            }
            create_peer.reset_mock()
            with (patch.object(Path, "open", redirect_path),
                  patch("mss_profiles.hold_regular_read", redirect_handle)):
                result = observer.handle(request)["result"]

            self.assertTrue(result["isError"], "Same-byte profile at another path was admitted")
            self.assertEqual(opened, [other])
            self.assertEqual(result["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertFalse((observer.root / app_id).exists())
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            members = owner.shared.participants(app_id)["participants"]
            self.assertEqual([row["connection_id"] for row in members], ["owner"])

            recovered = observer.handle(request)["result"]
            self.assertFalse(recovered["isError"], recovered)
            self.assertEqual(recovered["structuredContent"]["state"], "READY")

    def test_attached_client_uses_owner_launcher_binding_after_publication(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            original = owned_app.receipt()
            receipt_variants = {
                "missing_digest": {key: value for key, value in original.items()
                                   if key != "launcher_script_sha256"},
                "different_digest": original | {"launcher_script_sha256": "b2" * 32},
                "without_markers": {key: value for key, value in original.items()
                                    if key not in {"receipt_revision", "launcher_script_sha256"}},
            }
            for index, (case, candidate) in enumerate(receipt_variants.items(), start=4):
                with self.subTest(case=case):
                    owned_app.receipt_path.write_text(json.dumps(candidate), encoding="utf-8")
                    observer = viewer(f"observer-{index}", index)
                    create_peer.reset_mock()
                    with self.assertRaises(mss.ToolFailure) as refused:
                        observer.attach(app_id)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    create_peer.assert_not_called()
                    self.assertNotIn(app_id, observer.apps)
                    self.assertEqual([entry["connection_id"] for entry in
                                      owner.shared.participants(app_id)["participants"]], ["owner"])

            owned_app.receipt_path.write_text(json.dumps(original), encoding="utf-8")
            observer = viewer("valid-observer", 7)
            attached = observer.attach(app_id)["structuredContent"]
            self.assertFalse(attached["owner"])
            self.assertEqual(attached["mode"], "read")
            self.assertEqual(observer.apps[app_id].receipt(), original)

    def test_launch_and_attach_share_capacity_until_cleanup_is_confirmed(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            owner.publish(app)
            owner.shared.share(app.app_id, "read")
            observer = viewer("observer", 4)
            observer.initialized = True
            observer.closed_apps = {}
            observer.catalog.apps = lambda: [{"profile": "todo"}]
            occupied = {f"app_existing_{index}": SimpleNamespace(state="READY")
                        for index in range(mss.MAX_APPS - 1)}
            occupied["app_existing_0"].state = "DETACHING"
            observer.apps.update(occupied)

            pending = "app_pending"
            owner.shared.publish(pending, {"state": "READY", "profile": "todo"})
            owner.shared.share(pending, "read")
            observer.shared.attach(pending, fresh=True)
            observer.pending_memberships = {pending}

            def call(name, **arguments):
                return observer.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })["result"]

            remote.reset_mock()
            for tool, args in (("mss_attach_app", {"app_id": app.app_id}),
                               ("mss_launch_app", {"profile": "todo"})):
                with self.subTest(tool=tool):
                    with (patch.object(observer.shared, "attach",
                                       side_effect=mss.ToolFailure("TEST_ATTACH", "Unexpected admission.")) as attach,
                          patch.object(observer, "launch_directory",
                                       side_effect=mss.ToolFailure("TEST_LAUNCH", "Unexpected admission.")) as directory):
                        reply = call(tool, **args)
                    self.assertTrue(reply["isError"], reply)
                    self.assertEqual(reply["structuredContent"]["code"], "APP_LIMIT")
                    attach.assert_not_called()
                    directory.assert_not_called()
            remote.assert_not_called()
            self.assertEqual(observer.apps, occupied)
            self.assertEqual(observer.pending_memberships, {pending})
            self.assertEqual(call("mss_attach_app", app_id=pending)["structuredContent"]["code"], "CLEANUP_PENDING")
            self.assertEqual(call("mss_attach_app", app_id="app_existing_0")["structuredContent"]["code"],
                             "CLEANUP_PENDING")
            self.assertEqual(call("mss_attach_app", app_id="app_existing_1")["structuredContent"]["code"],
                             "ALREADY_ATTACHED")
            self.assertEqual([item["connection_id"] for item in owner.shared.participants(app.app_id)["participants"]],
                             ["owner"])

            detached = call("mss_detach_app", app_id=pending)
            self.assertEqual(detached["structuredContent"]["state"], "DETACHED")
            self.assertFalse(observer.pending_memberships)
            self.assertEqual([item["connection_id"] for item in owner.shared.participants(pending)["participants"]],
                             ["owner"])
            reply = call("mss_attach_app", app_id=app.app_id)
            self.assertFalse(reply["isError"], reply)
            self.assertEqual(reply["structuredContent"]["mode"], "read")
            self.assertEqual(len(observer.apps), mss.MAX_APPS)
            self.assertEqual(set(observer.apps), set(occupied) | {app.app_id})
            self.assertEqual(owner.shared.app(app.app_id)["state"], "READY")

    def test_attachment_checks_configured_space_before_membership_and_preserves_history(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            owner.publish(app)
            owner.shared.share(app.app_id, "read")
            observer = viewer("observer", 4)
            observer.initialized = True
            observer.pending_memberships = set()
            observer.minimum_free_bytes = 100

            def call(name):
                return observer.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": {"app_id": app.app_id}},
                })["result"]

            with patch("shutil.disk_usage", return_value=SimpleNamespace(free=100)) as measurement:
                attached = call("mss_attach_app")
            self.assertFalse(attached["isError"], attached)
            local = observer.apps[app.app_id]
            self.assertEqual([call.args[0] for call in measurement.call_args_list],
                             [observer.catalog.data_root, local.directory])
            self.assertIsNone(remote.call_args.args[1])
            self.assertEqual(observer.direct_peer_logs.info()["retained_slots_reserved"], 0)
            self.assertEqual(observer.direct_peer_logs.info()["attempts_without_stderr_retention"], 1)
            prior = local.artifacts / "retained-evidence.json"
            prior.write_bytes(b"fixture evidence")
            with patch("shutil.disk_usage", return_value=SimpleNamespace(free=99)) as measurement:
                detached = call("mss_detach_app")
            self.assertEqual(detached["structuredContent"]["state"], "DETACHED")
            measurement.assert_not_called()

            for free, failure, expected in (
                (99, None, "STORAGE_PRESSURE"),
                (0, OSError("fixture measurement failed"), "STORAGE_UNVERIFIED"),
            ):
                with self.subTest(expected=expected):
                    remote.reset_mock()
                    with (patch("shutil.disk_usage", return_value=SimpleNamespace(free=free),
                                side_effect=failure) as measurement,
                          patch.object(observer.shared, "attach",
                                       side_effect=mss.ToolFailure("TEST_ATTACH", "Unexpected admission.")) as admit):
                        refused = call("mss_attach_app")
                    self.assertTrue(refused["isError"], refused)
                    self.assertEqual(refused["structuredContent"]["code"], expected)
                    self.assertEqual(refused["structuredContent"]["effect"], "NOT_DISPATCHED")
                    measurement.assert_called_once_with(observer.catalog.data_root)
                    admit.assert_not_called()
                    remote.assert_not_called()
                    self.assertEqual(list(local.directory.parent.iterdir()), [local.directory])
                    self.assertEqual(prior.read_bytes(), b"fixture evidence")
                    self.assertEqual(observer.apps, {})
                    self.assertEqual(observer.pending_memberships, set())
                    self.assertEqual([member["connection_id"] for member in
                                      owner.shared.participants(app.app_id)["participants"]], ["owner"])
                    self.assertEqual(owner.shared.app(app.app_id)["state"], "READY")

    def test_attachment_reports_effective_human_view_control(self):
        with self.attachment_fixture("rudraoffice") as (app, owner, viewer, remote):
            tools = {"ui__status", "ui__activity", "ui__resize", "ui__grab", "ui__key", "ui__mouse"}
            app.native_tools = tools - {"ui__activity"}
            self.assertEqual(app.human_view_capabilities(can_control=True),
                             {"human_view_resize": True, "human_view_control": False})
            app.native_tools = tools
            owner.apps, owner.closed_apps = {}, {}
            owner.initialized = True
            owner.catalog = SimpleNamespace(apps=lambda: [{"profile": "rudraoffice"}])
            owner.launch_directory = lambda _: app.directory
            with (patch.object(mss, "App", return_value=app),
                  patch.object(mss, "uuid4", return_value=SimpleNamespace(hex=app.app_id[4:])),
                  patch.object(app, "start")):
                launched = owner.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "mss_launch_app", "arguments": {"profile": "rudraoffice"}},
                })["result"]
            self.assertFalse(launched["isError"], launched)
            self.assertIs(launched["structuredContent"]["human_view_resize"], True)
            self.assertIs(launched["structuredContent"]["human_view_control"], True)

            for pid, (grant, access, expected) in enumerate((
                ("control", "semantic", True),
                ("control", "read-only", False),
                ("read", "semantic", False),
            ), start=4):
                with self.subTest(grant=grant, access=access):
                    owner.shared.share(app.app_id, grant)
                    observer = viewer(f"observer-{pid}", pid, access=access)
                    attached = observer.attach(app.app_id)["structuredContent"]
                    self.assertIs(attached.get("human_view_resize"), expected)
                    self.assertIs(attached.get("human_view_control"), expected)
                    self.assertEqual(attached["mode"], grant)

            self.assertEqual({call.args[0] for call in remote.return_value.call.call_args_list}, {"ui__status"})

    def assert_attachment_executable_path(self, executable):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("exe-path-observer", 7)
            observer.initialized = True
            target = owned_app.plan.app_image if executable == "guest" else self.remote_exe
            sibling = target.with_name("observed-sibling-fixture.exe")
            sibling.write_bytes(target.read_bytes())
            old_open, hold_regular = Path.open, mss.hold_regular_read
            observed = []

            def redirect_path(path, *args, **kwargs):
                if path == target:
                    observed.append(sibling)
                    path = sibling
                return old_open(path, *args, **kwargs)

            def redirect_handle(path, **kwargs):
                if path == target:
                    observed.append(sibling)
                    path = sibling
                return hold_regular(path, **kwargs)

            request = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
            }
            create_peer.reset_mock()
            with (patch.object(Path, "open", redirect_path),
                  patch("mss_profiles.hold_regular_read", redirect_handle),
                  patch.object(mss, "confirm_app", wraps=mss.confirm_app) as confirm):
                result = observer.handle(request)["result"]

            self.assertEqual(observed, [sibling])
            self.assertTrue(result["isError"], "Same-byte executable at another path was admitted")
            self.assertEqual(result["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            confirm.assert_not_called()
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertNotIn(app_id, observer.pending_memberships)
            self.assertFalse((observer.root / app_id).exists())
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            self.assertEqual([row["connection_id"] for row in owner.shared.participants(app_id)["participants"]],
                             ["owner"])

            recovered = observer.handle(request)["result"]
            self.assertFalse(recovered["isError"], recovered)
            self.assertEqual(recovered["structuredContent"]["state"], "READY")
            create_peer.assert_called_once()

    def test_attachment_requires_opened_executable_path_for_guest(self):
        self.assert_attachment_executable_path("guest")

    def test_attachment_requires_opened_executable_path_for_remote(self):
        self.assert_attachment_executable_path("remote")

    def test_attachment_requires_the_published_app_digest(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            owner.publish(app)
            owner.shared.share(app.app_id, "control")
            for pid, published_digest in enumerate(("0" * 64, None, 42, "invalid"), start=4):
                with self.subTest(published_digest=published_digest):
                    observer = viewer(f"observer-{pid}", pid)
                    read_app = observer.shared.app

                    def inconsistent_app(app_id, **kwargs):
                        row = read_app(app_id, **kwargs)
                        if published_digest is None:
                            row.pop("app_sha256")
                        else:
                            row["app_sha256"] = published_digest
                        return row

                    remote.reset_mock()
                    with (patch.object(observer.shared, "app", side_effect=inconsistent_app),
                          self.assertRaises(mss.ToolFailure) as refused):
                        observer.attach(app.app_id)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    remote.assert_not_called()
                    self.assertNotIn(app.app_id, observer.apps)
                    self.assertFalse((observer.root / app.app_id).exists())
                    self.assertEqual(
                        [row["connection_id"] for row in owner.shared.participants(app.app_id)["participants"]],
                        ["owner"],
                    )
                    self.assertEqual(owner.shared.app(app.app_id)["state"], "READY")

            # A mixed-case digest still names the same admitted executable.
            original = app.receipt()
            app.receipt_path.write_text(
                json.dumps(original | {"app_sha256": original["app_sha256"].upper()}), encoding="utf-8",
            )
            observer = viewer("valid-observer", 8)
            attached = observer.attach(app.app_id)["structuredContent"]
            self.assertEqual((attached["mode"], attached["state"]), ("control", "READY"))
            self.assertEqual(attached["app_sha256"].lower(), original["app_sha256"].lower())

    def test_attachment_profile_binding_refuses_inconsistent_legacy_receipt_and_profile(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            publish = owner.shared.publish

            def historical_publish(app_id, record, **options):
                return publish(app_id, {key: val for key, val in record.items() if key != "profile_sha256"}, **options)

            with patch.object(owner.shared, "publish", side_effect=historical_publish):
                owner.publish(app)
            owner.shared.share(app.app_id, "control")
            profile_path = app.directory / "profile.json"
            original_profile = profile_path.read_bytes()
            original_receipt = app.receipt()
            cases = (
                ({}, {"makepad_revision_declared": "d" * 40}),
                ({"remote_sha256": "1" * 64}, {}),
                ({"app_sha256": "2" * 64}, {}),
                ({"remote_sha256": None}, {}),
            )
            for pid, (profile_changes, receipt_changes) in enumerate(cases, start=4):
                with self.subTest(profile_changes=profile_changes, receipt_changes=receipt_changes):
                    profile = json.dumps(json.loads(original_profile) | profile_changes).encode()
                    profile_path.write_bytes(profile)
                    receipt = original_receipt | {"profile_sha256": hashlib.sha256(profile).hexdigest()}
                    app.receipt_path.write_text(json.dumps(receipt | receipt_changes), encoding="utf-8")
                    observer = viewer(f"observer-{pid}", pid)
                    remote.reset_mock()
                    with self.assertRaises(mss.ToolFailure) as refused:
                        observer.attach(app.app_id)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    remote.assert_not_called()
                    self.assertNotIn(app.app_id, observer.apps)
                    self.assertFalse((observer.root / app.app_id).exists())
                    self.assertEqual(
                        [row["connection_id"] for row in owner.shared.participants(app.app_id)["participants"]],
                        ["owner"],
                    )
                    self.assertEqual(owner.shared.app(app.app_id)["state"], "READY")

            profile_path.write_bytes(original_profile)
            original_receipt["remote_sha256"] = original_receipt["remote_sha256"].upper()
            app.receipt_path.write_text(json.dumps(original_receipt), encoding="utf-8")
            observer = viewer("legacy-valid", 9)
            self.assertEqual(observer.attach(app.app_id)["structuredContent"]["state"], "READY")

    def test_attachment_profile_binding_keeps_current_owners_published_digest(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            owner.publish(app)
            owner.shared.share(app.app_id, "control")
            profile_path = app.directory / "profile.json"
            original_profile = profile_path.read_bytes()
            original_receipt = app.receipt()
            revision = "d" * 40
            profile = json.dumps(json.loads(original_profile) | {"makepad_revision": revision}).encode()
            profile_path.write_bytes(profile)
            receipt = original_receipt | {"profile_sha256": hashlib.sha256(profile).hexdigest(),
                                          "makepad_revision_declared": revision}
            app.receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            observer = viewer("updated-receipt", 4)
            remote.reset_mock()
            with self.assertRaises(mss.ToolFailure) as refused:
                observer.attach(app.app_id)
            self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
            remote.assert_not_called()
            self.assertFalse((observer.root / app.app_id).exists())
            self.assertNotIn(app.app_id, observer.apps)
            self.assertEqual(
                [row["connection_id"] for row in owner.shared.participants(app.app_id)["participants"]],
                ["owner"],
            )
            self.assertEqual(owner.shared.app(app.app_id)["state"], "READY")

            profile_path.write_bytes(original_profile)
            app.receipt_path.write_text(
                json.dumps(original_receipt | {"profile_sha256": original_receipt["profile_sha256"].upper()}),
                encoding="utf-8",
            )
            attached = observer.attach(app.app_id)["structuredContent"]
            self.assertEqual(attached["state"], "READY")
            self.assertNotIn("profile_sha256", attached)

    def test_attachment_preserves_semantic_or_stricter_viewer_policy(self):
        with self.attachment_fixture() as (app, owner, viewer, _):
            owner.publish(app)
            owner.shared.share(app.app_id, "control")
            observer = viewer("semantic", 4)
            attached = observer.attach(app.app_id)["structuredContent"]
            self.assertEqual(attached["mode"], "control")
            self.assertIs(attached.get("human_view_control"), False)
            self.assertEqual(observer.apps[app.app_id].plan.access, "semantic")

            observer = viewer("stricter", 5, access="read-only")
            observer.attach(app.app_id)
            self.assertEqual(observer.apps[app.app_id].plan.access, "read-only")
            self.assertEqual(observer.apps[app.app_id].plan.allowed_press_paths, ())

            published = owner.shared.app(app.app_id)
            self.assertEqual(published["launch_policy"], {"access": "semantic", "allowed_press_paths": []})
            self.assertNotIn("launch_policy", published["identity"])

    def test_control_attachments_intersect_launch_and_viewer_profile_capabilities(self):
        own_paths = ("actions.overlap", "actions.owner_only")
        fixture = self.attachment_fixture("ai-cad", owner_access="read-only", owner_presses=own_paths)
        with fixture as (app, owner, viewer, remote):
            owner.publish(app)
            owner.shared.share(app.app_id, "control")
            cases = (
                ("semantic", (), own_paths),
                ("read-only", ("actions.overlap", "actions.viewer_only"), ("actions.overlap",)),
                ("read-only", ("actions.viewer_only", "actions.other"), ()),
            )
            for pid, (access, paths, expected) in enumerate(cases, start=4):
                with self.subTest(access=access, paths=paths):
                    observer = viewer(f"observer-{pid}", pid, access=access, presses=paths)
                    attached = observer.attach(app.app_id)["structuredContent"]
                    self.assertEqual(attached["mode"], "control")
                    self.assertEqual(observer.apps[app.app_id].plan.access, "read-only")
                    self.assertEqual(observer.apps[app.app_id].plan.allowed_press_paths, expected)
            self.assertEqual({call.args[0] for call in remote.return_value.call.call_args_list}, {"ui__status"})

    def test_invalid_owned_launch_policy_refused_before_opening_peer(self):
        with self.attachment_fixture() as (app, owner, viewer, remote):
            publish = owner.shared.publish

            def inconsistent_publish(app_id, record, **options):
                return publish(app_id, record | {"launch_policy": {
                    "access": "semantic", "allowed_press_paths": ["actions.unexpected"],
                }}, **options)

            with patch.object(owner.shared, "publish", side_effect=inconsistent_publish):
                owner.publish(app)
            owner.shared.share(app.app_id, "control")
            observer = viewer("observer", 4)
            remote.reset_mock()
            with self.assertRaises(mss.ToolFailure) as refused:
                observer.attach(app.app_id)
            self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
            self.assertNotIn(app.app_id, observer.apps)
            remote.assert_not_called()
            self.assertEqual([entry["connection_id"] for entry in
                              owner.shared.participants(app.app_id)["participants"]], ["owner"])

    def test_legacy_attachment_retains_observation_without_profile_mutation(self):
        with self.attachment_fixture("ai-cad") as (app, owner, viewer, remote):
            publish = owner.shared.publish

            def historical_publish(app_id, record, **options):
                return publish(app_id, {key: val for key, val in record.items()
                                        if key not in {"launch_policy", "profile_sha256"}}, **options)

            with patch.object(owner.shared, "publish", side_effect=historical_publish):
                owner.publish(app)
            owner.shared.share(app.app_id, "control")
            for pid, (access, presses) in enumerate((
                ("semantic", ()),
                ("read-only", ("actions.open", "actions.close")),
            ), start=4):
                with self.subTest(access=access):
                    observer = viewer(f"legacy-{pid}", pid, access=access, presses=presses)
                    observer.attach(app.app_id)
                    self.assertEqual(observer.apps[app.app_id].plan.access, "read-only")
                    self.assertEqual(observer.apps[app.app_id].plan.allowed_press_paths, ())
            self.assertEqual({call.args[0] for call in remote.return_value.call.call_args_list}, {"ui__status"})

    def test_unmarked_receipt_remains_compatible_with_existing_launcher_pin(self):
        self.app.launcher_sha256 = "a1" * 32
        self.assertNotIn("receipt_revision", self.receipt)
        self.assertNotIn("launcher_script_sha256", self.receipt)
        self.write_receipt()
        self.assertEqual(self.app.receipt(), self.receipt)

    def test_client_uses_exact_owned_temp_and_pid(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        self.app.plan.env["MSS_EXPECTED_PROFILE_SHA256"] = self.app.plan.profile_sha256
        self.app.plan.env["mss_expected_profile_sha256"] = self.app.plan.profile_sha256
        with patch.object(mss, "Peer") as create_peer:
            create_peer.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            self.app.direct_peer(self.session)
        plan = create_peer.call_args.args[0]
        self.assertEqual(plan.env, {"TEMP": str(self.remote), "TMP": str(self.remote)})
        self.assertEqual(plan.command[1:], ["mcp", "321"])

    def direct_stderr_fixture(self, payload, mode_for_attempt):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        child_code = """
import json
import sys

initialize = json.loads(sys.stdin.readline())
assert initialize["method"] == "initialize"
sys.stderr.buffer.write(b"L" * int(sys.argv[2]))
sys.stderr.buffer.flush()
reply = {"jsonrpc": "2.0", "id": initialize["id"]}
if sys.argv[1] == "refuse":
    reply["error"] = {"code": -32000, "message": "Synthetic initialization refusal"}
    print(json.dumps(reply), flush=True)
    assert not sys.stdin.read()
else:
    reply["result"] = {"protocolVersion": "2025-11-25"}
    print(json.dumps(reply), flush=True)
    assert json.loads(sys.stdin.readline())["method"] == "notifications/initialized"
    status = json.loads(sys.stdin.readline())
    assert status["params"]["name"] == "ui__status"
    content = {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]}
    print(json.dumps({
        "jsonrpc": "2.0", "id": status["id"],
        "result": {"content": [{"type": "text", "text": json.dumps(content)}]},
    }), flush=True)
    assert not sys.stdin.read()
"""
        real_peer = mss.Peer
        processes = []

        def cleanup(peer):
            if peer.process.poll() is None:
                peer.process.kill()
                peer.process.wait(timeout=5)

        def spawn(plan, log_path, **options):
            mode = mode_for_attempt(len(processes))
            cmd = [sys.executable, "-I", "-B", "-u", "-c", child_code, mode, str(payload)]
            peer = real_peer(replace(plan, command=cmd, cwd=self.app.directory, env=None), log_path, **options)
            processes.append(peer)
            self.addCleanup(cleanup, peer)
            return peer

        return spawn, processes

    def direct_log_files(self):
        return {path.name: path.read_bytes() for path in self.app.directory.glob("remote-client-*.*")}

    def test_direct_peer_log_budget_keeps_owned_bootstrap_and_cleanup_available(self):
        payload = 512 * 1024
        spawn, processes = self.direct_stderr_fixture(payload, lambda index: "ready" if index == 3 else "refuse")

        with (patch.object(mss, "MAX_DIRECT_PEER_LOGS", 2, create=True),
              patch.object(mss, "Peer", side_effect=spawn)):
            for attempt in range(3):
                with self.assertRaises(mss.ToolFailure) as refused:
                    self.app.direct_peer(self.app.directory)
                self.assertEqual(refused.exception.code, "REMOTE_ERROR")
                self.assertEqual(processes[-1].process.poll(), 0)
                if attempt == 1:
                    first = self.direct_log_files()
            recovered = self.app.direct_peer(self.app.directory)
            self.assertEqual(recovered.close(), 0)

        self.assertEqual(len(processes), 4)
        self.assertEqual(len(first), 4)
        after = self.direct_log_files()
        print(f"Auxiliary stderr artifacts after two and four starts: {len(first)}, {len(after)}")
        self.assertEqual(len(after), len(first))
        self.assertEqual(set(after), set(first))
        for name, contents in first.items():
            self.assertTrue(after[name] == contents, f"Retained evidence changed: {name}")
        for name, contents in first.items():
            if name.endswith(".log"):
                self.assertEqual(contents, b"L" * payload)
            else:
                receipt = json.loads(contents)
                self.assertEqual((receipt["status"], receipt["written_bytes"], receipt["drained"]),
                                 ("COMPLETE", payload, True))

    def test_optional_stderr_skips_pressure_and_recovers_without_losing_remote(self):
        payload = 512 * 1024
        spawn, processes = self.direct_stderr_fixture(payload, lambda _: "ready")
        router = mss.Router.__new__(mss.Router)
        router.direct_peer_logs = mss.DirectPeerLogBudget()
        router.minimum_free_bytes = 100
        self.app.reserve_direct_log = router.reserve_direct_log
        self.app.can_retain_direct_log = router.can_retain_direct_log
        exact = 100 + mss.MAX_PEER_STDERR_BYTES
        samples = [SimpleNamespace(free=exact), SimpleNamespace(free=exact - 1),
                   OSError("Fixture free space unavailable"), SimpleNamespace(free=exact)]
        first = None

        with (patch.object(mss, "MAX_DIRECT_PEER_LOGS", 2),
              patch("shutil.disk_usage", side_effect=samples) as usage,
              patch.object(mss, "Peer", side_effect=spawn)):
            for attempt in range(5):
                peer = self.app.direct_peer(self.app.directory)
                self.assertIs(peer, processes[-1])
                self.assertEqual(peer.close(), 0)
                self.assertEqual(peer.process.poll(), 0)
                kept = self.direct_log_files()
                if attempt == 0:
                    first = kept
                    self.assertEqual(len(first), 2)
                if attempt in (1, 2):
                    self.assertTrue(kept == first, "A storage refusal added or changed stderr evidence.")

            self.assertEqual(router.direct_peer_logs.info(), {
                "pair_limit": 2, "retained_slots_reserved": 2, "attempts_without_stderr_retention": 3,
            })

        self.assertEqual([call.args[0] for call in usage.call_args_list], [self.app.directory] * 4)
        self.assertEqual([peer.process.stderr is None for peer in processes], [False, True, True, False, True])
        remaining = self.direct_log_files()
        self.assertEqual(len(remaining), 4)
        self.assertTrue(all(remaining[name] == prior for name, prior in first.items()))
        for name, content in remaining.items():
            if name.endswith(".log"):
                self.assertEqual(content, b"L" * payload)
            else:
                record = json.loads(content)
                self.assertEqual((record["status"], record["written_bytes"], record["drained"]),
                                 ("COMPLETE", payload, True))

    def test_optional_stderr_sampling_preserves_start_gates(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        for expected in ("CONNECTION_CLOSING", "DEADLINE_EXPIRED", "ACCESS_DENIED"):
            with self.subTest(code=expected):
                router = mss.Router.__new__(mss.Router)
                router.direct_peer_logs = mss.DirectPeerLogBudget()
                router.minimum_free_bytes = 100
                self.app.shutdown_event = Event()
                self.app.reserve_direct_log = router.reserve_direct_log
                self.app.can_retain_direct_log = router.can_retain_direct_log
                clock = Mock(return_value=1.0)
                revoked = False

                def sample(_directory):
                    nonlocal revoked
                    if expected == "CONNECTION_CLOSING":
                        self.app.shutdown_event.set()
                    elif expected == "DEADLINE_EXPIRED":
                        clock.return_value = 2.0
                    else:
                        revoked = True
                    return SimpleNamespace(free=10**9)

                def authorize():
                    if revoked:
                        raise mss.ToolFailure("ACCESS_DENIED", "Fixture grant revoked")

                with (patch.object(mss, "monotonic", clock), patch("shutil.disk_usage", side_effect=sample) as usage,
                      patch.object(mss, "Peer") as start):
                    with self.assertRaises(mss.ToolFailure) as refused:
                        self.app.direct_peer(self.app.directory, before_client_start=authorize, deadline=2.0)
                self.assertEqual(refused.exception.code, expected)
                usage.assert_called_once_with(self.app.directory)
                start.assert_not_called()
                self.assertEqual(router.direct_peer_logs.info()["retained_slots_reserved"], 0)
                self.assertEqual(router.direct_peer_logs.info()["attempts_without_stderr_retention"], 0)
                self.assertEqual(self.direct_log_files(), {})

    def test_direct_peer_log_budget_survives_attach_failure_and_reattach(self):
        with (self.attachment_fixture() as (owned, owner, viewer, remote),
              patch.object(mss, "MAX_DIRECT_PEER_LOGS", 1)):
            owner.publish(owned)
            observer = viewer("observer", 7)
            remote.reset_mock()
            with self.assertRaises(mss.SharedError) as denied:
                observer.attach(owned.app_id)
            self.assertEqual(denied.exception.code, "SHARE_DISABLED")
            remote.assert_not_called()
            self.assertEqual(observer.direct_peer_logs.info()["retained_slots_reserved"], 0)

            owner.shared.share(owned.app_id, "read")
            remote.return_value.request.side_effect = mss.ToolFailure("REMOTE_ERROR", "Synthetic refusal")
            with self.assertRaises(mss.ToolFailure) as refused:
                observer.attach(owned.app_id)
            self.assertEqual(refused.exception.code, "REMOTE_ERROR")
            self.assertIsNotNone(remote.call_args.args[1])
            self.assertNotIn(owned.app_id, observer.apps)
            self.assertEqual(observer.direct_peer_logs.info()["retained_slots_reserved"], 1)

            remote.return_value.request.side_effect = None
            for _ in range(2):
                attached = observer.attach(owned.app_id)["structuredContent"]
                self.assertEqual(attached["state"], "READY")
                self.assertIsNone(remote.call_args.args[1])
                self.assertEqual(observer.detach(owned.app_id)["structuredContent"]["state"], "DETACHED")
            self.assertEqual(observer.direct_peer_logs.info(), {
                "pair_limit": 1, "retained_slots_reserved": 1, "attempts_without_stderr_retention": 2,
            })

            neighbor = viewer("neighbor", 8)
            self.assertEqual(neighbor.attach(owned.app_id)["structuredContent"]["state"], "READY")
            self.assertIsNotNone(remote.call_args.args[1])
            self.assertEqual(neighbor.detach(owned.app_id)["structuredContent"]["state"], "DETACHED")
            self.assertEqual(owner.shared.app(owned.app_id)["state"], "READY")

    def test_failed_reader_is_retained_until_its_exit_is_observed(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        self.app.ensure_ready = lambda **_: None
        for stage in ("configure_pipes", "request"):
            with self.subTest(stage=stage), patch.object(mss, "Peer") as create:
                client = create.return_value
                client.process.poll.return_value = None
                getattr(client, stage).side_effect = mss.TransportFailure("synthetic initialization fault")
                client.close.side_effect = mss.ToolFailure("CLEANUP_PENDING", "synthetic exit timeout")
                with self.assertRaises(mss.ToolFailure) as failed:
                    self.app.read_call("mss_activity", {})
                self.assertEqual(failed.exception.code, "CLEANUP_PENDING")

                with self.assertRaises(mss.ToolFailure) as pending:
                    self.app.read_call("mss_activity", {})
                self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                create.assert_called_once()
                client.close.assert_called_once_with()
                client.call.assert_not_called()
                client.process.poll.return_value = 0

            with patch.object(self.app, "direct_peer", return_value=object()) as reopen:
                with patch.object(self.app, "call") as read:
                    self.app.read_call("mss_activity", {})
                reopen.assert_called_once()
                read.assert_called_once()
            self.app.read_peer = None

    def test_profile_byte_budget_precedes_digest_and_remote_creation(self):
        target = self.app.directory / "profile.json"
        valid = target.read_bytes()
        discovery = self.remote / "makepad-remote-321.json"
        discovery.write_text(json.dumps(self.discovery), encoding="utf-8")
        open_regular = mss.hold_regular_read
        reads = []

        @contextmanager
        def observe_read(path, **kwargs):
            with open_regular(path, **kwargs) as stream:
                if path != target:
                    yield stream
                    return

                def read(size=-1):
                    reads.append(size)
                    return stream.read(size)

                yield SimpleNamespace(read=read)

        self.write_receipt()
        with (patch("mss_profiles.MAX_LAUNCH_PROFILE_BYTES", len(valid)),
              patch("mss_profiles.hold_regular_read", observe_read),
              patch.object(mss, "Peer") as create):
            create.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            self.assertIs(self.app.direct_peer(self.session), create.return_value)

        oversized = valid + b" "
        target.write_bytes(oversized)
        pin = hashlib.sha256(oversized).hexdigest()
        self.app.plan = replace(self.app.plan, profile_sha256=pin)
        self.receipt["profile_sha256"] = pin
        self.write_receipt()
        with (patch("mss_profiles.MAX_LAUNCH_PROFILE_BYTES", len(valid)),
              patch("mss_profiles.hold_regular_read", observe_read),
              patch.object(mss, "Peer") as create):
            create.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            with self.assertRaisesRegex(ValueError, "byte budget"):
                self.app.direct_peer(self.session)
        create.assert_not_called()
        self.assertEqual(reads, [len(valid) + 1, len(valid) + 1])

    def test_direct_peer_loads_only_profile_bytes_checked_by_the_pin(self):
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        profile = self.app.directory / "profile.json"
        admitted = json.dumps({"remote_executable": str(self.app.directory / "makepad-remote.exe")}).encode()
        profile.write_bytes(admitted)
        unrelated = self.app.directory / "unrelated-fixture.exe"
        unrelated.touch()
        opened = []
        open_regular = mss.hold_regular_read

        def observe(path, **kwargs):
            if path == profile:
                opened.append(path)
                if len(opened) > 1:
                    path.write_text(json.dumps({"remote_executable": str(unrelated)}), encoding="utf-8")
            return open_regular(path, **kwargs)

        digest = hashlib.sha256(admitted).hexdigest()
        self.app.plan = replace(self.app.plan, profile_sha256=digest)
        self.receipt["profile_sha256"] = digest
        self.write_receipt()
        with patch("mss_profiles.hold_regular_read", observe), patch.object(mss, "Peer") as create:
            create.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            self.app.direct_peer(self.session)
        self.assertEqual(opened, [profile])
        self.assertEqual(Path(create.call_args.args[0].command[0]), self.app.directory / "makepad-remote.exe")


    @unittest.skipUnless(sys.platform == "win32", "Windows sharing mode required")
    def test_direct_peer_retains_the_admitted_executable_only_during_creation(self):
        self.app.shutdown_event = Event()
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        events = []

        def open_for_write():
            descriptor = os.open(self.remote_exe, os.O_WRONLY | os.O_BINARY)
            os.close(descriptor)

        with patch.object(mss, "Peer") as create:
            peer = create.return_value
            peer.call.return_value = mss.result_json({"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})

            def construct(plan, _log_path, *, configure, shutdown_event):
                self.assertFalse(configure)
                self.assertIs(shutdown_event, self.app.shutdown_event)
                self.assertEqual(Path(plan.command[0]), self.remote_exe)
                with self.assertRaises(PermissionError):
                    open_for_write()
                events.append("creation")
                return peer

            def initialize(*_args):
                open_for_write()
                events.append("initialize")

            create.side_effect = construct
            peer.request.side_effect = initialize
            self.assertIs(self.app.direct_peer(self.session), peer)
        self.assertEqual(events, ["creation", "initialize"])

    def test_snapshot_shutdown_during_lazy_remote_keeps_name_available(self):
        app = self.app
        app.state = "READY"
        app.peer = Mock()
        app.peer.process.poll.return_value = None
        app.native_tools = {"ui__ui_snap"}
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        store = Store(self.remote / "control.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(app.app_id, {"state": "READY"})
        router = mss.Router.__new__(mss.Router)
        router.initialized = True
        router.apps, router.shared = {app.app_id: app}, store
        router.shutdown_event = app.shutdown_event = Event()

        def interrupt(*_args, dispatch_deadline, reply_deadline):
            self.assertGreater(dispatch_deadline, mss.monotonic())
            self.assertEqual(reply_deadline, dispatch_deadline)
            router.begin_shutdown()
            raise mss.RemoteShutdown("The MSS connection is closing.")

        with patch.object(mss, "Peer") as create:
            reader = create.return_value
            reader.request.side_effect = interrupt
            result = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "mss_ui_snap", "arguments": {"app_id": app.app_id, "name": "fixture"},
            }})["result"]
            reader.close.assert_called_once_with()
            reader.send.assert_not_called()

        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("CONNECTION_CLOSING", "FAILED", "NOT_APPLIED"))
        self.assertEqual(store.operation(app.app_id, fields["operation_id"])["code"], "CONNECTION_CLOSING")
        self.assertEqual(app.snapshot_names, set())
        self.assertEqual(app.state, "READY")
        self.assertIsNone(app.read_peer)
        self.assertIsNone(app.failed_read_peer)
        app.peer.close.assert_not_called()

    def test_snapshot_deadline_bounds_stalled_remote_bootstrap(self):
        app = self.app
        app.state = "READY"
        app.peer = Mock()
        app.peer.process.poll.return_value = None
        app.native_tools = {"ui__ui_snap"}
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        store = Store(self.remote / "control.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(app.app_id, {"state": "READY"})
        router = mss.Router.__new__(mss.Router)
        router.initialized = True
        router.apps, router.shared = {app.app_id: app}, store
        router.shutdown_event = app.shutdown_event = Event()
        real_peer = mss.Peer
        child_code = """
import json, sys, time
from pathlib import Path

phase = sys.argv[1]
request = json.loads(sys.stdin.readline())
assert request["method"] == "initialize"
if phase == "status":
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {}}), flush=True)
    assert json.loads(sys.stdin.readline())["method"] == "notifications/initialized"
    request = json.loads(sys.stdin.readline())
    assert request["params"] == {"name": "ui__status", "arguments": {}}
Path(phase + "-received").touch()
time.sleep(1.8)
print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                  "error": {"code": -32000, "message": "Delayed test reply"}}), flush=True)
assert not sys.stdin.read()
"""

        def reap(peer):
            if peer.process.poll() is None:
                peer.process.kill()
                peer.process.wait(timeout=5)

        for phase in ("initialize", "status"):
            with self.subTest(phase=phase):
                started = []

                def spawn(plan, log_path, **options):
                    command = [sys.executable, "-I", "-B", "-u", "-c", child_code, phase]
                    peer = real_peer(replace(plan, command=command, cwd=app.directory, env=None),
                                     log_path, **options)
                    started.append(peer)
                    self.addCleanup(reap, peer)
                    return peer

                with patch.object(mss, "Peer", side_effect=spawn):
                    result = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "mss_ui_snap", "arguments": {
                            "app_id": app.app_id, "name": "fixture", "queue_timeout_ms": 1200,
                        },
                    }})["result"]

                [peer] = started
                self.assertEqual(peer.process.poll(), 0)
                self.assertTrue((app.directory / f"{phase}-received").is_file())
                self.assertTrue(result["isError"], result)
                fields = result["structuredContent"]
                self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                                 ("DEADLINE_EXPIRED", "FAILED", "NOT_APPLIED"))
                receipt = store.operation(app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                self.assertEqual(app.snapshot_names, set())
                self.assertEqual(app.state, "READY")
                self.assertIsNone(app.read_peer)
                self.assertIsNone(app.failed_read_peer)
                app.peer.close.assert_not_called()

    def test_snapshot_bootstrap_does_not_start_after_grant_recheck_consumes_budget(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        clock = Mock(return_value=1.0)

        def granted():
            clock.return_value = 2.0

        with (patch.object(mss, "monotonic", clock), patch.object(mss, "Peer") as create,
              patch.object(self.app, "reserve_direct_log") as reserve):
            with self.assertRaises(mss.ToolFailure) as failed:
                self.app.direct_peer(self.session, before_client_start=granted, deadline=2.0)
            self.assertEqual(failed.exception.code, "DEADLINE_EXPIRED")
            create.assert_not_called()
            reserve.assert_not_called()

    def test_snapshot_bootstrap_timeout_with_unconfirmed_exit_keeps_pending_reader(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        self.app.ensure_ready = Mock()

        with (patch.object(mss, "monotonic", return_value=1.0), patch.object(mss, "Peer") as create):
            reader = create.return_value
            reader.request.side_effect = mss.PeerTimeout("Fixture initialization timeout", 2.0)
            reader.close.side_effect = mss.ToolFailure("CLEANUP_PENDING", "Fixture exit not confirmed")
            reader.process.poll.return_value = None
            for _ in range(2):
                with self.assertRaises(mss.ToolFailure) as failed:
                    self.app.read_call("mss_ui_snap", {}, dispatch_deadline=2.0)
                self.assertEqual(failed.exception.code, "CLEANUP_PENDING")
                self.assertIs(self.app.failed_read_peer, reader)
                self.assertIsNone(self.app.read_peer)
            create.assert_called_once()
            reader.close.assert_called_once_with()
            reader.call.assert_not_called()

    def test_direct_peer_refuses_other_native_registry_names_before_client_start(self):
        self.write_receipt()
        admitted = self.remote / "makepad-remote-321.json"
        admitted.write_text(json.dumps(self.discovery), encoding="utf-8")
        for name in ("makepad-remote-322.json", "makepad-remote-000321.json",
                     "makepad-remote-+321.json", "makepad-remote-4294967295.json"):
            extra = self.remote / name
            extra.write_bytes(b"{}")
            with self.subTest(name=name), patch.object(mss, "Peer") as create:
                create.return_value.call.return_value = mss.result_json(
                    {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
                with self.assertRaises(mss.ToolFailure) as refused:
                    self.app.direct_peer(self.session)
                self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                self.assertNotIn(name, str(refused.exception))
                create.assert_not_called()
            extra.unlink()

        for name in ("session.json", "makepad-remote-321.sock", "makepad-remote-4294967296.json",
                     "makepad-remote--1.json"):
            (self.remote / name).touch()
        neighbor = self.remote.parent / ("b" * 32)
        neighbor.mkdir()
        (neighbor / "makepad-remote-322.json").write_bytes(b"{}")
        with patch.object(mss, "Peer") as create:
            peer = create.return_value
            peer.call.return_value = mss.result_json({"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            self.assertIs(self.app.direct_peer(self.session), peer)
            peer.call.assert_called_once_with("ui__status", {})

    def test_direct_peer_requires_the_exact_opened_discovery_path(self):
        for layout in ("dedicated", "legacy"):
            with self.subTest(layout=layout):
                if layout == "legacy":
                    self.receipt.pop("remote_directory")
                    self.app.identity.pop("remote_directory")
                self.write_receipt()
                directory = self.app.discovery_directory(self.receipt)
                target = directory / "makepad-remote-321.json"
                sibling = directory / "observation-fixture.json"
                payload = json.dumps(self.discovery).encode("utf-8")
                target.write_bytes(payload)
                sibling.write_bytes(payload)
                open_regular_read = mss.hold_regular_read

                def open_redirected(path, **options):
                    return open_regular_read(sibling if path == target else path, **options)

                with (patch.object(mss, "hold_regular_read", open_redirected),
                      patch.object(mss, "discovery_endpoint_digest", wraps=mss.discovery_endpoint_digest) as decode,
                      patch.object(mss, "Peer") as create):
                    create.return_value.call.return_value = mss.result_json(
                        {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
                    with self.assertRaises(mss.ToolFailure) as refused:
                        self.app.direct_peer(self.session)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    self.assertEqual(str(refused.exception), "Owned Remote discovery is unavailable.")
                    decode.assert_not_called()
                    create.assert_not_called()

                with patch.object(mss, "Peer") as create:
                    create.return_value.call.return_value = mss.result_json(
                        {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
                    self.assertIs(self.app.direct_peer(self.session), create.return_value)
                    create.assert_called_once()

    def test_direct_peer_refuses_discovery_changed_during_bootstrap(self):
        self.write_receipt()
        target = self.remote / "makepad-remote-321.json"
        payload = json.dumps(self.discovery).encode()
        extra = self.remote / "makepad-remote-322.json"
        for change in ("replace", "rewrite", "delete", "add candidate"):
            with self.subTest(change=change):
                target.write_bytes(payload)
                original = target.stat()
                staged = target.with_suffix(".replacement")
                staged.write_bytes(payload)

                def status(*_):
                    if change == "replace":
                        staged.replace(target)
                    elif change == "rewrite":
                        target.write_bytes(payload.replace(b":1234", b":4321"))
                        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                    elif change == "delete":
                        target.unlink()
                    else:
                        extra.write_bytes(b"{}")
                    return mss.result_json({"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})

                with patch.object(mss, "Peer") as create:
                    peer = create.return_value
                    peer.call.side_effect = status
                    with self.assertRaises(mss.ToolFailure) as refused:
                        self.app.direct_peer(self.session)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    self.assertNotIn(self.discovery["token"], str(refused.exception))
                    peer.call.assert_called_once_with("ui__status", {})
                    peer.close.assert_called_once_with()

    def test_attachment_keeps_the_launcher_endpoint_binding(self):
        with self.attachment_fixture(bind_discovery=True) as (owned, owner, viewer, create):
            owner.publish(owned)
            owner.shared.share(owned.app_id, "read")
            target = self.remote / "makepad-remote-321.json"
            payload = target.read_bytes()
            original_receipt = owned.receipt_path.read_bytes()
            discovery = json.loads(payload)

            for index, changed in enumerate(("socket", "token", "started_ms", "duplicate", "receipt")):
                with self.subTest(changed=changed):
                    target.write_bytes(payload)
                    owned.receipt_path.write_bytes(original_receipt)
                    if changed == "duplicate":
                        target.write_bytes(b'{"socket":"tcp:127.0.0.1:4567",' + payload[1:])
                    elif changed == "receipt":
                        receipt = json.loads(original_receipt)
                        del receipt["remote_discovery_sha256"]
                        owned.receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    else:
                        changed_values = {"socket": "tcp:127.0.0.1:4567", "token": "a" * 64, "started_ms": 3}
                        target.write_text(json.dumps(discovery | {changed: changed_values[changed]}), encoding="utf-8")

                    observer = viewer(f"changed-endpoint-{index}", 7 + index)
                    observer.initialized = True
                    observer.pending_memberships = set()
                    create.reset_mock()
                    create.return_value.request.side_effect = None
                    reply = observer.handle({
                        "jsonrpc": "2.0", "id": 37, "method": "tools/call",
                        "params": {"name": "mss_attach_app", "arguments": {"app_id": owned.app_id}},
                    })
                    self.assertTrue(reply["result"]["isError"], reply)
                    self.assertEqual(reply["result"]["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
                    create.assert_not_called()
                    self.assertEqual(observer.apps, {})
                    self.assertEqual(observer.pending_memberships, set())
                    members = owner.shared.participants(owned.app_id)["participants"]
                    self.assertEqual([row["connection_id"] for row in members], ["owner"])
                    self.assertEqual(owner.shared.app(owned.app_id)["state"], "READY")
            owned.peer.close.assert_not_called()

    def test_attachment_accepts_a_late_capability_update(self):
        with self.attachment_fixture(bind_discovery=True) as (owned, owner, viewer, create):
            owner.publish(owned)
            owner.shared.share(owned.app_id, "read")
            target = self.remote / "makepad-remote-321.json"
            discovery = json.loads(target.read_bytes())
            updated = target.with_suffix(".json.new")
            updated.write_text(json.dumps(discovery | {"caps": ["ui/1", "writer/1"]}), encoding="utf-8")
            updated.replace(target)
            observer = viewer("late-capabilities", 7)
            create.reset_mock()
            create.return_value.request.side_effect = None
            reply = observer.attach(owned.app_id)
            self.assertFalse(reply.get("isError"), reply)
            create.assert_called_once()
            self.assertIn(owned.app_id, observer.apps)
            self.addCleanup(observer.apps[owned.app_id].stack.close)

    @contextmanager
    def retained_capture_fixture(self):
        with self.attachment_fixture(bind_discovery=True) as (owned, owner, viewer, create):
            app_id = owned.app_id
            owned.native_tools.update({"ui__grab", "ui__resize"})
            owner.publish(owned)
            owner.shared.share(app_id, "control")
            frame = png_bytes(2, 1, rgba=True)
            dispatches = []

            def native(method, args, *, before_send=None, dispatch_deadline=None):
                if before_send is not None:
                    before_send()()
                dispatches.append(method)
                if method == "ui__status":
                    return mss.result_json({"pid": 321, "app": owned.plan.app_image.name,
                                            "w": [{"i": 0, "sz": [2, 1], "px": [2, 1], "dpi": 1.0}]})
                if method == "ui__grab":
                    Path(args["out"]).write_bytes(frame)
                    reply = mss.result_json({"png": args["out"], "w": args["w"], "sz": [2, 1],
                                             "capture_kind": "pixels"})
                    reply["content"].append({"type": "image", "mimeType": "image/png",
                                             "data": base64.b64encode(frame).decode("ascii")})
                    return reply
                raise AssertionError(f"Unexpected fixture dispatch: {method}")

            def create_client(*_args, **_kwargs):
                peer = Mock()
                peer.process.poll.return_value = None
                peer.call.side_effect = native
                return peer

            create.side_effect = create_client

            def connection(name, pid):
                router = viewer(name, pid)
                router.initialized = True
                router.pending_memberships = set()
                return router

            def call(router, tool, **args):
                return router.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": tool, "arguments": {"app_id": app_id} | args}})["result"]

            yield owned, owner.shared, connection, call, dispatches

    def test_reattach_preserves_retained_capture_quota_and_old_evidence(self):
        with self.retained_capture_fixture() as (owned, store, connection, call, dispatches), \
                patch.object(mss, "MAX_RETAINED_CAPTURES", 1):
            observer = connection("retained-capture", 7)
            self.assertFalse(call(observer, "mss_attach_app")["isError"])
            first = observer.apps[owned.app_id]
            captured = call(observer, "mss_grab", w=0)
            self.assertFalse(captured["isError"], captured)
            png = Path(captured["structuredContent"]["png"])
            receipt = png.with_suffix(".json")
            before = png.read_bytes(), receipt.read_bytes()

            self.assertEqual(call(observer, "mss_detach_app")["structuredContent"]["state"], "DETACHED")
            self.assertFalse(call(observer, "mss_attach_app")["isError"])
            second = observer.apps[owned.app_id]
            self.assertIsNot(second, first)
            self.assertNotEqual(second.artifacts, first.artifacts)
            grab = call(observer, "mss_grab", w=0)
            resize = call(observer, "mss_resize", w=0, width=4, height=2)
            self.assertEqual(grab["structuredContent"].get("code"), "CAPTURE_QUOTA_EXHAUSTED")
            self.assertEqual(resize["structuredContent"]["code"], "CAPTURE_QUOTA_EXHAUSTED")
            self.assertEqual(resize["structuredContent"]["effect"], "NOT_APPLIED")
            self.assertTrue(grab["isError"])
            self.assertTrue(resize["isError"])
            self.assertEqual(dispatches.count("ui__grab"), 1)
            self.assertNotIn("ui__resize", dispatches)
            self.assertEqual(list(second.artifacts.iterdir()), [])

            self.assertFalse(call(observer, "mss_grab", w=0, preview=True)["isError"])
            neighbor = connection("separate-retained-capture", 8)
            self.assertFalse(call(neighbor, "mss_attach_app")["isError"])
            self.assertFalse(call(neighbor, "mss_grab", w=0)["isError"])
            self.assertEqual(dispatches.count("ui__grab"), 3)
            self.assertEqual((png.read_bytes(), receipt.read_bytes()), before)
            self.assertEqual(store.app(owned.app_id)["state"], "READY")

    def test_reattach_observes_retained_capture_reservation_until_old_resize_refunds(self):
        with self.retained_capture_fixture() as (owned, store, connection, call, dispatches), \
                patch.object(mss, "MAX_RETAINED_CAPTURES", 1):
            observer = connection("overlapped-capture", 7)
            self.assertFalse(call(observer, "mss_attach_app")["isError"])
            old = observer.apps[owned.app_id]
            reserve = old.reserve_retained_capture
            reserved, release = Event(), Event()

            def hold_after_reserve():
                reserve()
                reserved.set()
                self.assertTrue(release.wait(5), "Fixture did not release the old resize.")

            with (patch.object(old, "reserve_retained_capture", side_effect=hold_after_reserve),
                  ThreadPoolExecutor(max_workers=1) as worker):
                pending = worker.submit(call, observer, "mss_resize", w=0, width=4, height=2)
                try:
                    self.assertTrue(reserved.wait(5), "Old resize never reserved a capture.")
                    self.assertEqual(call(observer, "mss_detach_app")["structuredContent"]["state"], "DETACHED")
                    self.assertFalse(call(observer, "mss_attach_app")["isError"])
                    blocked = call(observer, "mss_grab", w=0)
                    self.assertEqual(blocked["structuredContent"].get("code"), "CAPTURE_QUOTA_EXHAUSTED")
                    self.assertTrue(blocked["isError"])
                    self.assertNotIn("ui__grab", dispatches)
                finally:
                    release.set()
                refused = pending.result(timeout=5)
            fields = refused["structuredContent"]
            self.assertTrue(refused["isError"], refused)
            self.assertEqual((fields["code"], fields["effect"]), ("NOT_ATTACHED", "NOT_APPLIED"))
            self.assertEqual(list(old.artifacts.iterdir()), [])
            self.assertNotIn("ui__resize", dispatches)

            self.assertFalse(call(observer, "mss_grab", w=0)["isError"])
            exhausted = call(observer, "mss_grab", w=0)
            self.assertEqual(exhausted["structuredContent"]["code"], "CAPTURE_QUOTA_EXHAUSTED")
            self.assertEqual(dispatches.count("ui__grab"), 1)
            self.assertEqual(store.app(owned.app_id)["state"], "READY")

    def test_removed_discovery_rolls_back_attachment_membership(self):
        with self.attachment_fixture() as (owned, owner, viewer, create):
            app_id = owned.app_id
            owner.publish(owned)
            owner.shared.share(app_id, "read")
            observer = viewer("removed-discovery", 7)
            observer.initialized = True
            observer.pending_memberships = set()
            target = self.remote / "makepad-remote-321.json"
            peer = Mock()
            peer.process.poll.return_value = None
            peer.request.side_effect = lambda *_: target.unlink()
            peer.call.return_value = mss.result_json(
                {"pid": 321, "app": owned.plan.app_image.name, "w": [{"i": 0}]})
            create.reset_mock()
            create.return_value = peer
            reply = observer.handle({
                "jsonrpc": "2.0", "id": 37, "method": "tools/call",
                "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
            })
            self.assertEqual(reply["id"], 37)
            self.assertTrue(reply["result"]["isError"], reply)
            self.assertEqual(reply["result"]["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            self.assertFalse(target.exists())
            create.assert_called_once()
            peer.call.assert_not_called()
            peer.close.assert_called_once_with()
            owned.peer.close.assert_not_called()
            self.assertEqual(observer.apps, {})
            self.assertEqual(observer.pending_memberships, set())
            members = owner.shared.participants(app_id)["participants"]
            self.assertEqual([row["connection_id"] for row in members], ["owner"])
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")


    def test_direct_peer_rechecks_admission_before_initial_native_status(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        grant = True

        def require_grant():
            if not grant:
                raise mss.ToolFailure("NOT_ATTACHED", "Fixture grant revoked during initialize.")

        def initialize(*args, **kwargs):
            nonlocal grant
            grant = False

        with patch.object(mss, "Peer") as create:
            peer = create.return_value
            peer.request.side_effect = initialize
            peer.call.return_value = mss.result_json({"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            with self.assertRaises(mss.ToolFailure) as refused:
                self.app.direct_peer(self.session, before_client_start=require_grant)
            self.assertEqual(refused.exception.code, "NOT_ATTACHED")
            create.assert_called_once()
            peer.request.assert_called_once()
            peer.call.assert_not_called()
            peer.close.assert_called_once()

    def test_attachment_revocation_before_pinned_client_start_refuses_bootstrap(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("revoked-observer", 7)
            observer.pending_memberships = set()
            hold = mss.hold_pinned
            create_peer.reset_mock()

            @contextmanager
            def revoke_after_pin(path, digest):
                with hold(path, digest):
                    owner.shared.share(app_id, "private")
                    yield

            with patch.object(mss, "hold_pinned", revoke_after_pin):
                with self.assertRaises(mss.SharedError) as refused:
                    observer.attach(app_id)
            self.assertEqual(refused.exception.code, "NOT_ATTACHED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertNotIn(app_id, observer.pending_memberships)
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")

    def test_attachment_shutdown_after_remote_executable_pin_prevents_client_start(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("closing-observer", 7)
            hold = mss.hold_pinned
            create_peer.reset_mock()
            pins = []

            @contextmanager
            def stop_after_pin(path, digest):
                with hold(path, digest):
                    pins.append(path)
                    observer.begin_shutdown()
                    yield

            with (patch.object(mss, "hold_pinned", side_effect=stop_after_pin),
                  self.assertRaises(mss.ToolFailure) as refused):
                observer.attach(app_id)

            self.assertEqual(refused.exception.code, "CONNECTION_CLOSING")
            self.assertEqual(pins, [self.remote_exe])
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            rows = owner.shared.participants(app_id)["participants"]
            self.assertEqual([row["connection_id"] for row in rows], ["owner"])

    def test_direct_peer_refuses_changed_executable_before_creation(self):
        self.write_receipt()
        (self.remote / "makepad-remote-321.json").write_text(json.dumps(self.discovery), encoding="utf-8")
        self.remote_exe.write_bytes(b"different inert fixture")
        with patch.object(mss, "Peer") as create, self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            self.app.direct_peer(self.session)
        create.assert_not_called()

    def test_legacy_receipt_without_remote_directory_keeps_old_layout(self):
        del self.receipt["remote_directory"]
        del self.app.identity["remote_directory"]
        self.write_receipt()
        self.assertEqual(self.app.discovery_directory(self.app.receipt()), self.session)

    def test_ready_receipt_cannot_remove_or_replace_a_bound_directory(self):
        for directory in (None, str(self.session)):
            with self.subTest(directory=directory):
                if directory is None:
                    self.receipt.pop("remote_directory", None)
                else:
                    self.receipt["remote_directory"] = directory
                self.write_receipt()
                with self.assertRaises(mss.ToolFailure) as error:
                    self.app.receipt()
                self.assertEqual(error.exception.code, "IDENTITY_UNVERIFIED")

    def test_legacy_identity_cannot_acquire_new_directory_through_receipt(self):
        del self.app.identity["remote_directory"]
        self.write_receipt()
        with self.assertRaises(mss.ToolFailure):
            self.app.receipt()

    def test_remote_directory_must_be_this_session_and_never_falls_back(self):
        other = self.remote.with_name("b" * 32)
        other.mkdir()
        for directory in (None, str(other), str(self.session)):
            with self.subTest(directory=directory):
                self.receipt["remote_directory"] = directory
                with self.assertRaises(mss.ToolFailure):
                    self.app.discovery_directory(self.receipt)

    def test_remote_discovery_byte_limit_applies_before_parse_and_client_start(self):
        self.write_receipt()
        target = self.remote / "makepad-remote-321.json"
        exact = json.dumps(self.discovery).encode() + b" " * 4
        oversized = exact + b" "
        target.write_bytes(exact)
        open_regular_read = mss.hold_regular_read
        reads = []

        @contextmanager
        def observe_read(file, **options):
            if file == self.app.receipt_path:
                self.assertEqual(options["expected_path"], file)
                with open_regular_read(file, **options) as stream:
                    yield stream
                return
            self.assertEqual(file, target)
            self.assertTrue(options["share_updates"])
            with open_regular_read(file, **options) as stream:
                def read(size=-1):
                    reads.append(size)
                    return stream.read(size)

                yield SimpleNamespace(read=read, fileno=stream.fileno)

        with (patch.object(mss, "MAX_REMOTE_DISCOVERY_BYTES", len(exact)),
              patch.object(mss, "hold_regular_read", observe_read),
              patch.object(mss, "Peer") as create,
              patch.object(mss.json, "loads", wraps=mss.json.loads) as decode):
            create.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            self.assertIs(self.app.direct_peer(self.session), create.return_value)
            create.assert_called_once()
            target.write_bytes(oversized)
            with self.assertRaises(mss.ToolFailure) as refused:
                self.app.direct_peer(self.session)

        self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
        self.assertNotIn(self.discovery["token"], str(refused.exception))
        self.assertEqual(reads, [len(exact) + 1] * 4)
        decoded = [call.args[0] for call in decode.call_args_list]
        self.assertIn(exact.decode("utf-8"), decoded)
        self.assertNotIn(oversized.decode("utf-8"), decoded)
        self.assertNotIn(oversized, decoded)
        create.assert_called_once()

    def test_malformed_remote_discovery_is_refused_without_parse_details(self):
        self.write_receipt()
        target = self.remote / "makepad-remote-321.json"
        secret = self.discovery["token"].encode()
        malformed = [
            b'{"token":"' + secret + b'"',
            b"[" * (sys.getrecursionlimit() + 1) + b'"' + secret + b'"',
        ]
        with patch.object(mss, "Peer") as create:
            for content in malformed:
                with self.subTest(size=len(content)):
                    target.write_bytes(content)
                    with self.assertRaises(mss.ToolFailure) as refused:
                        self.app.direct_peer(self.session)
                    self.assertEqual(refused.exception.code, "IDENTITY_UNVERIFIED")
                    self.assertEqual(str(refused.exception), "Owned Remote discovery is unavailable.")
        create.assert_not_called()

    def test_oversized_remote_discovery_rolls_back_attachment_membership(self):
        with self.attachment_fixture() as (owned_app, owner, viewer, create_peer):
            app_id = owned_app.app_id
            owner.publish(owned_app)
            owner.shared.share(app_id, "read")
            observer = viewer("remote-discovery-observer", 9)
            observer.initialized = True
            path = self.remote / "makepad-remote-321.json"
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            create_peer.reset_mock()
            with patch.object(mss, "MAX_REMOTE_DISCOVERY_BYTES", len(original)):
                response = observer.handle({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "mss_attach_app", "arguments": {"app_id": app_id}},
                })["result"]

            self.assertTrue(response["isError"], response)
            self.assertEqual(response["structuredContent"]["code"], "IDENTITY_UNVERIFIED")
            create_peer.assert_not_called()
            self.assertNotIn(app_id, observer.apps)
            self.assertEqual([row["connection_id"] for row in owner.shared.participants(app_id)["participants"]],
                             ["owner"])
            self.assertEqual(owner.shared.app(app_id)["state"], "READY")
            self.assertEqual(path.read_bytes(), original + b" ")

    def test_native_status_refuses_non_integer_discovery_pid_before_client_start(self):
        self.write_receipt()
        target = self.remote / "makepad-remote-321.json"
        target.write_text(json.dumps(self.discovery | {"pid": 321.0}), encoding="utf-8")
        with patch.object(mss, "Peer") as create:
            create.return_value.call.return_value = mss.result_json(
                {"pid": 321, "app": "todo.exe", "w": [{"i": 0}]})
            with self.assertRaises(mss.ToolFailure) as failure:
                self.app.direct_peer(self.session)
        self.assertEqual(failure.exception.code, "IDENTITY_UNVERIFIED")
        create.assert_not_called()

    def test_lost_or_foreign_discovery_does_not_start_a_client(self):
        self.write_receipt()
        leaf = "makepad-remote-321.json"
        (self.session / leaf).write_text(json.dumps(self.discovery), encoding="utf-8")
        invalid = [{"pid": 322}, {"app": "neighbor.exe"}, {"socket": "tcp:192.0.2.1:1234"},
                   {"token": "invalid"}]
        with patch.object(mss, "Peer") as create_peer:
            with self.assertRaises(mss.ToolFailure):
                self.app.direct_peer(self.session)
            for change in invalid:
                with self.subTest(change=change):
                    (self.remote / leaf).write_text(json.dumps(self.discovery | change), encoding="utf-8")
                    with self.assertRaises(mss.ToolFailure) as error:
                        self.app.direct_peer(self.session)
                    self.assertNotIn(self.discovery["token"], str(error.exception))
        create_peer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
