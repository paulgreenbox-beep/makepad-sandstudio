"""Exercise the promotion contract using the real app router and a model-free Remote fixture."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from threading import Event, RLock
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_builds import BuildRegistry
from mss_shared import Store
from mss_test_fixtures import add_owned_directory_cleanup
from mss_universal import App, Router, ToolFailure, TransportFailure, local_path, result_json, write_record
from test_mss_resize import png_bytes


WINDOW = "2:17"
FRAME_WINDOW = 17
PID = 201
QUESTION = 'text="Expected saved state"'
UNRELATED = 'role=button'
BUILD = "candidate"
NODE = "1"


class EvidencePeer:
    def __init__(self):
        self.process = SimpleNamespace(poll=lambda: None)
        self.complete = False
        self.apply_action = True
        self.windows = [{"i": FRAME_WINDOW}]
        self.closed_windows = None
        self.semantic_window = WINDOW
        self.tree_updates = 7
        self.calls = []

    def call(self, name, arguments, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        self.calls.append((name, dict(arguments)))
        if name == "ui__status":
            status = {"pid": PID, "app": "fixture.exe", "w": self.windows}
            if self.closed_windows is not None:
                status["closed"] = self.closed_windows
            return result_json(status)
        if name == "ui__grab":
            image = png_bytes(4, 4)
            Path(arguments["out"]).write_bytes(image)
            result = result_json({"png": arguments["out"], "w": arguments["w"], "sz": [4, 4],
                                  "capture_kind": "pixels"})
            result["content"].append({"type": "image", "mimeType": "image/png",
                                      "data": base64.b64encode(image).decode("ascii")})
            return result
        if name == "ui__ui_act":
            if self.apply_action and not self.complete:
                self.complete = True
                self.tree_updates += 1
            return result_json({"result": "handled"})
        if name in {"ui__ui_find", "ui__ui_wait", "ui__ui"}:
            selected = arguments.get("w", self.semantic_window) == self.semantic_window
            match = name == "ui__ui" or arguments.get("q") == UNRELATED or self.complete
            nodes = [{"id": NODE, "actions": "press", "role": "button"}] if match and selected else []
            trees = [{"window": self.semantic_window, "updates": self.tree_updates,
                      "nodes": nodes}] if selected else []
            return result_json({"trees": trees, "count": len(nodes)})
        raise AssertionError(f"Unexpected fixture call {name}")


class BuildEvidenceTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="mss-build-evidence-")
        add_owned_directory_cleanup(self, home)
        path = Path(home.name)
        self.app = App("todo", "app_fixture", path / "app", BUILD)
        self.app.artifacts.mkdir(parents=True)
        self.app.plan = SimpleNamespace(access="semantic", app_sha256="a" * 64,
                                        build_id=BUILD, app_image=path / "fixture.exe")
        self.app.identity = {"app_pid": PID}
        self.app.state = "READY"
        self.app.ensure_ready = lambda **_: None
        self.peer = self.app.peer = self.app.read_peer = EvidencePeer()
        self.app.native_tools = {"ui__status", "ui__grab", "ui__ui_find", "ui__ui_wait", "ui__ui", "ui__ui_act"}
        store = Store(path / "coordination.sqlite3", "owner", {"pid": 1, "birth": 42, "windows_session": 1},
                      lambda _: True)
        store.publish(self.app.app_id, {"state": "READY"})
        router = self.router = Router.__new__(Router)
        router.initialized = True
        router.shared = store
        router.operation_recovery_lock = RLock()
        router.pending_operation_recovery = {}
        router.apps = {self.app.app_id: self.app}
        self.activations = []
        def activate(*args, before_replace, **_):
            before_replace()
            self.activations.append(args)
            return {"active_build_id": BUILD}

        registry = SimpleNamespace(activate=activate)
        router.catalog = SimpleNamespace(build_registry=lambda _: registry)

    def tool(self, name, /, **kwargs):
        return self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": name, "arguments": {"app_id": self.app.app_id} | kwargs,
        }})["result"]

    def observed(self, name, **kwargs):
        outcome = self.tool(name, **kwargs)
        self.assertFalse(outcome.get("isError"), outcome)
        return outcome

    def find(self, q=QUESTION, w=WINDOW):
        self.observed("mss_ui_find", q=q, w=w, json=True)

    def action(self):
        self.observed("mss_ui_act", w=WINDOW, node=NODE, action="press")

    def wait(self, q=QUESTION, w=WINDOW):
        self.observed("mss_ui_wait", q=q, w=w, count=1, json=True)

    def current_pixels_and_tree(self):
        self.observed("mss_ui_tree", w=WINDOW, json=True)
        self.grab()

    def grab(self):
        self.observed("mss_grab", w=FRAME_WINDOW)

    def activate(self):
        return self.tool("mss_activate_build", profile="todo", build_id=BUILD,
                         expected_active="baseline", verification="Found exact expected saved state")

    def assert_promotion_refused(self):
        outcome = self.activate()
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual(outcome["structuredContent"]["code"], "VERIFICATION_REQUIRED")
        self.assertEqual(self.activations, [])

    def test_explicit_private_candidate_transitions_and_promotes_with_current_evidence(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        result = self.activate()
        self.assertFalse(result["isError"], result)
        self.assertEqual(len(self.activations), 1)
        self.assertEqual(self.activations[0][:2], (BUILD, "baseline"))
        self.assertTrue(self.activate()["isError"])
        self.assertEqual(len(self.activations), 1)

    def test_retained_metadata_only_grab_keeps_candidate_promotion_evidence(self):
        self.find()
        self.action()
        self.wait()
        self.observed("mss_ui_tree", w=WINDOW, json=True)
        capture = self.observed("mss_grab", w=FRAME_WINDOW, metadata_only=True)
        self.assertFalse(any(part.get("type") == "image" for part in capture["content"]))
        self.assertFalse(self.activate()["isError"])
        self.assertEqual(len(self.activations), 1)

    def test_owned_snapshot_preserves_candidate_revision_and_promotion_evidence(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        revision = self.router.build_revision(self.app.app_id)
        self.app.native_tools.add("ui__ui_snap")
        send = self.peer.call

        def snapshot_reply(name, arguments, *, dispatch_deadline=None, before_send=None):
            if name == "ui__ui_snap":
                self.assertIsNotNone(dispatch_deadline)
                before_send()()
                return result_json({"snapshot": arguments["name"], "count": 5})
            return send(name, arguments, dispatch_deadline=dispatch_deadline, before_send=before_send)

        with patch.object(self.peer, "call", side_effect=snapshot_reply):
            saved = self.tool("mss_ui_snap", name="observation", json=True)
        self.assertFalse(saved["isError"], saved)
        self.assertEqual(saved["structuredContent"]["operation_state"], "DISPATCHED")
        self.assertEqual(self.router.build_revision(self.app.app_id), revision)
        promoted = self.activate()
        self.assertFalse(promoted["isError"], promoted)
        self.assertEqual(len(self.activations), 1)

    def prepare_registry_activation(self, *, share_mode=None):
        root = self.app.directory.parent
        (root / "MSS_MCP" / "profiles").mkdir(parents=True)
        candidates = root / "candidates"
        candidates.mkdir()
        base = root / "fixture.exe"
        candidate = candidates / base.name
        base.write_bytes(b"MZ baseline fixture")
        candidate.write_bytes(b"MZ candidate fixture")
        registry = BuildRegistry(root, "todo", [str(candidates)], {
            "app_executable": str(base), "app_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
        })
        build = registry.register(str(candidate), hashlib.sha256(candidate.read_bytes()).hexdigest())
        self.app.receipt_path = self.app.directory / "synthetic-launcher-receipt.json"
        self.app.plan.build_id = self.app.requested_build = build["build_id"]
        self.router.catalog.build_registry = lambda _: registry
        if share_mode is not None:
            self.observed("mss_share_app", mode=share_mode)
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        return registry, build["build_id"]

    def activate_registered(self, build_id, expected_active="baseline"):
        return self.tool("mss_activate_build", profile="todo", build_id=build_id,
                         expected_active=expected_active, verification="Verified fixture predicate")

    def test_share_reply_loss_fences_evidence_collected_while_shared(self):
        registry, candidate = self.prepare_registry_activation(share_mode="control")
        store = self.router.shared
        self.assertIsNotNone(self.app.build_postcondition)
        self.assertEqual(store.app(self.app.app_id)["share_mode"], "control")
        original = store._transaction
        registry_bytes = registry.state_path.read_bytes()
        evidence = list(self.app.directory.glob("build-verification-*.json"))

        @contextmanager
        def commit_and_lose_reply(*args, **kwargs):
            with original(*args, **kwargs) as db:
                yield db
            raise sqlite3.OperationalError("fixture share commit reply lost")

        with patch.object(store, "_transaction", side_effect=commit_and_lose_reply) as change:
            share = self.tool("mss_share_app", mode="private")
        change.assert_called_once()
        self.assertTrue(share["isError"], share)
        shared = store.app(self.app.app_id)
        self.assertEqual((shared["share_mode"], shared["state"], self.app.state), ("private", "READY", "READY"))

        activation = self.activate_registered(candidate)
        self.assertTrue(activation["isError"], activation)
        self.assertEqual(activation["structuredContent"]["code"], "VERIFICATION_REQUIRED")
        self.assertEqual(registry.state_path.read_bytes(), registry_bytes)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), evidence)
        self.assertFalse(self.app.build_tree_observed)
        self.assertIsNone(self.app.build_png)
        self.assertIsNone(self.app.build_postcondition)
        self.assertEqual((share["structuredContent"]["code"], share["structuredContent"]["effect"]),
                         ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))

    def test_rolled_back_share_after_write_attempt_requires_reverification(self):
        registry, candidate = self.prepare_registry_activation()
        store = self.router.shared
        original = store._transaction
        registry_bytes = registry.state_path.read_bytes()

        @contextmanager
        def abort_after_update(*args, **kwargs):
            with original(*args, **kwargs) as db:
                yield db
                raise sqlite3.OperationalError("fixture share rollback")

        with patch.object(store, "_transaction", side_effect=abort_after_update) as change:
            share = self.tool("mss_share_app", mode="control")
        change.assert_called_once()
        self.assertTrue(share["isError"], share)
        self.assertEqual((share["structuredContent"]["code"], share["structuredContent"]["effect"]),
                         ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(store.app(self.app.app_id)["share_mode"], "private")
        self.assertEqual(self.app.state, "READY")
        self.assertIsNone(self.app.build_postcondition)
        activation = self.activate_registered(candidate)
        self.assertTrue(activation["isError"], activation)
        self.assertEqual(activation["structuredContent"]["code"], "VERIFICATION_REQUIRED")
        self.assertEqual(registry.state_path.read_bytes(), registry_bytes)

    def test_share_unavailable_before_transaction_preserves_verified_evidence(self):
        registry, candidate = self.prepare_registry_activation()
        store = self.router.shared
        postcondition = self.app.build_postcondition.copy()
        with patch.object(store, "_transaction", side_effect=sqlite3.OperationalError("fixture writer unavailable")):
            share = self.tool("mss_share_app", mode="control")
        self.assertTrue(share["isError"], share)
        self.assertEqual(share["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
        self.assertEqual(store.app(self.app.app_id)["share_mode"], "private")
        self.assertEqual(self.app.build_postcondition, postcondition)
        self.assertFalse(self.activate_registered(candidate)["isError"])
        self.assertEqual(registry.list()["active_build_id"], candidate)

    def test_conflict_before_replacement_is_a_definite_refusal(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        earlier = self.app.directory / "build-verification-earlier-fixture.json"
        earlier.write_bytes(b"earlier fixture evidence")
        evidence = {path: path.read_bytes() for path in self.app.directory.glob("build-verification-*.json")}
        with (patch("mss_universal.write_record", wraps=write_record) as publish,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            result = self.activate_registered(candidate, expected_active="outdated")
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("BUILD_CONFLICT", "FAILED", "NOT_APPLIED"))
        receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]),
                         ("BUILD_CONFLICT", "FAILED", "NOT_APPLIED"))
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual({path: path.read_bytes() for path in self.app.directory.glob("build-verification-*.json")},
                         evidence)
        publish.assert_not_called()
        replace.assert_not_called()

    def test_conflict_after_candidate_observation_does_not_publish_evidence(self):
        registry, candidate = self.prepare_registry_activation()
        other_path = self.app.directory.parent / "candidates" / "other" / "fixture.exe"
        other_path.parent.mkdir()
        other_bytes = b"MZ competing build fixture"
        other_path.write_bytes(other_bytes)
        other = registry.register(str(other_path), hashlib.sha256(other_bytes).hexdigest())["build_id"]
        prepare = self.app.activation_evidence
        selections = []

        def prepare_then_change_selection(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            registry.activate(other, "baseline", {
                "statement": "Previously verified competing fixture",
                "launcher_receipt": "other-fixture.json",
            })
            selections.append(registry.state_path.read_bytes())
            return prepared

        with (patch.object(self.app, "activation_evidence", side_effect=prepare_then_change_selection),
              patch("mss_universal.write_record", wraps=write_record) as publish):
            result = self.activate_registered(candidate)
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("BUILD_CONFLICT", "FAILED", "NOT_APPLIED"))
        receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]),
                         ("BUILD_CONFLICT", "FAILED", "NOT_APPLIED"))
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")
        expected, = selections
        self.assertEqual(registry.state_path.read_bytes(), expected)
        self.assertEqual(registry.list()["active_build_id"], other)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])
        publish.assert_not_called()

    def test_refusal_followed_by_sqlite_failure_does_not_quarantine(self):
        registry, candidate = self.prepare_registry_activation()
        store = self.router.shared
        prior = registry.state_path.read_bytes()
        with patch.object(store, "finish", side_effect=sqlite3.OperationalError("lost journal write")):
            result = self.activate_registered(candidate, expected_active="outdated")
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("CANCELLED", "NOT_APPLIED"))
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing is required")
    def test_activation_holds_verified_png_and_record_through_registry_replace(self):
        registry, candidate = self.prepare_registry_activation()
        png, digest = self.app.build_png
        evidence_paths = []
        observations = []
        replace = os.replace

        def writer_can_open(path):
            try:
                with path.open("r+b"):
                    return True
            except PermissionError:
                return False

        def inspect_evidence_write(path, value):
            evidence_paths.append(path)
            observations.append(("write evidence", writer_can_open(png)))
            write_record(path, value)

        def inspect_replace(source, target):
            if target == registry.state_path:
                evidence, = evidence_paths
                observations.append(("replace registry", writer_can_open(png), writer_can_open(evidence)))
            return replace(source, target)

        with (patch("mss_universal.MAX_PNG_BYTES", png.stat().st_size),
              patch("mss_universal.write_record", side_effect=inspect_evidence_write),
              patch("mss_builds.os.replace", side_effect=inspect_replace)):
            result = self.activate_registered(candidate)
        self.assertFalse(result["isError"], result)
        self.assertEqual(observations, [("write evidence", False), ("replace registry", False, False)])
        evidence, = evidence_paths
        with png.open("r+b") as released:
            self.assertEqual(hashlib.sha256(released.read()).hexdigest(), digest)
        with evidence.open("r+b") as released:
            self.assertEqual(json.load(released)["png_sha256"], digest)
        self.assertEqual(registry.list()["active_build_id"], candidate)

    def test_activation_refuses_a_changed_verification_record_before_replacement(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        png, _ = self.app.build_png

        def append_unexpected_bytes(path, value):
            write_record(path, value)
            with path.open("ab") as stream:
                stream.write(b" ")

        with (patch("mss_universal.write_record", side_effect=append_unexpected_bytes),
              patch("mss_builds.os.replace", wraps=os.replace) as switch):
            result = self.activate_registered(candidate)
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        expected = ("VERIFICATION_REQUIRED", "FAILED", "NOT_APPLIED")
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]), expected)
        store = self.router.shared
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]), expected)
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        switch.assert_not_called()
        self.assertEqual(registry.state_path.read_bytes(), prior)
        evidence, = self.app.directory.glob("build-verification-*.json")
        self.assertTrue(evidence.read_bytes().endswith(b"\n "))
        with png.open("r+b"), evidence.open("r+b"):
            pass

    def test_activation_refuses_missing_changed_or_over_budget_png_before_evidence(self):
        for mode in ("missing", "changed", "over budget"):
            with self.subTest(mode=mode):
                if mode != "missing":
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                png, _ = self.app.build_png
                cap = png.stat().st_size
                if mode == "missing":
                    png.rename(png.with_name("fixture-moved.png"))
                elif mode == "changed":
                    replacement = png_bytes(4, 4, shade=0x22)
                    cap = max(cap, len(replacement))
                    png.write_bytes(replacement)
                else:
                    cap -= 1

                with (patch("mss_universal.MAX_PNG_BYTES", cap),
                      patch.object(registry, "activate", wraps=registry.activate) as promote):
                    result = self.activate_registered(candidate)
                self.assertTrue(result["isError"], result)
                fields = result["structuredContent"]
                expected = ("VERIFICATION_REQUIRED", "FAILED", "NOT_APPLIED")
                self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]), expected)
                store = self.router.shared
                receipt = store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]), expected)
                self.assertEqual(store.app(self.app.app_id)["state"], "READY")
                self.assertEqual(registry.state_path.read_bytes(), prior)
                promote.assert_not_called()
                self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])
                self.assertIsNone(self.app.build_postcondition)

    def test_activation_refuses_a_matching_artifact_from_another_opened_path(self):
        for kind in ("png", "record"):
            with self.subTest(kind=kind):
                if kind == "record":
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                png, _ = self.app.build_png
                alternate = self.app.directory.parent / "alternate-evidence"
                alternate.mkdir()
                alternate_png = alternate / png.name
                alternate_png.write_bytes(png.read_bytes())
                proof_files = []

                def write_fixture_record(path, value):
                    write_record(path, value)
                    proof_files.append(path)
                    (alternate / path.name).write_bytes(path.read_bytes())

                def observe_leaf(value, *, directory=False):
                    path = Path(value)
                    if not directory and kind == "png" and path == png:
                        return local_path(alternate_png)
                    if not directory and kind == "record" and path in proof_files:
                        return local_path(alternate / path.name)
                    return local_path(value, directory=directory)

                with (patch("mss_universal.local_path", side_effect=observe_leaf),
                      patch("mss_universal.write_record", side_effect=write_fixture_record),
                      patch.object(registry, "activate", wraps=registry.activate) as promote,
                      patch("mss_builds.os.replace", wraps=os.replace) as switch):
                    result = self.activate_registered(candidate)
                self.assertTrue(result["isError"], result)
                fields = result["structuredContent"]
                self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                                 ("VERIFICATION_REQUIRED", "FAILED", "NOT_APPLIED"))
                switch.assert_not_called()
                self.assertEqual(registry.state_path.read_bytes(), prior)
                if kind == "record":
                    promote.assert_called_once()
                    proof, = proof_files
                    self.assertEqual(proof.read_bytes(), (alternate / proof.name).read_bytes())
                    with (alternate / proof.name).open("r+b"):
                        pass
                else:
                    promote.assert_not_called()
                    self.assertEqual(proof_files, [])
                    with alternate_png.open("r+b"):
                        pass
                self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")

    def test_activation_storage_refusals_preserve_existing_registry_and_evidence(self):
        cases = (("registry", False), ("registry", True), ("evidence", False), ("evidence", True))
        for index, (stage, measurement_fails) in enumerate(cases):
            with self.subTest(stage=stage, measurement_fails=measurement_fails):
                if index:
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                initial_files = set(registry.directory.iterdir())
                png = self.app.build_png[0]
                png_before = Path(png).read_bytes()
                old = self.app.directory / "build-verification-prior.json"
                old.write_bytes(b"Prior fixture evidence")
                self.router.minimum_free_bytes = 100
                bad_sample = (OSError("Fixture measurement unavailable") if measurement_fails
                              else SimpleNamespace(free=100))
                samples = [bad_sample] if stage == "registry" else [SimpleNamespace(free=10**9), bad_sample]

                with (patch("shutil.disk_usage", side_effect=samples) as measure,
                      patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage_file,
                      patch("mss_builds.os.replace", wraps=os.replace) as replace):
                    outcome = self.activate_registered(candidate)

                code = "STORAGE_UNVERIFIED" if measurement_fails else "STORAGE_PRESSURE"
                fields = outcome["structuredContent"]
                self.assertTrue(outcome["isError"], outcome)
                self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                                 ("FAILED", code, "NOT_APPLIED"))
                receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", code, "NOT_APPLIED"))
                expected = [registry.directory]
                if stage == "evidence":
                    expected.append(self.app.directory)
                self.assertEqual([call.args[0] for call in measure.call_args_list], expected)
                self.assertEqual(stage_file.call_count, int(stage == "evidence"))
                replace.assert_not_called()
                self.assertEqual(set(registry.directory.iterdir()), initial_files)
                self.assertEqual(registry.state_path.read_bytes(), prior)
                self.assertEqual(Path(png).read_bytes(), png_before)
                self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [old])
                self.assertEqual(old.read_bytes(), b"Prior fixture evidence")
                self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")

    def test_activation_storage_allows_exact_logical_payload_headroom(self):
        registry, candidate = self.prepare_registry_activation()
        self.router.minimum_free_bytes = 100
        refusal = self.router.storage_refusal
        sizes = []

        def exactly_enough(directory, *, write_bytes):
            sizes.append((directory, write_bytes))
            self.assertGreater(write_bytes, 0)
            with patch("shutil.disk_usage", return_value=SimpleNamespace(free=100 + write_bytes)) as measure:
                result = refusal(directory, write_bytes=write_bytes)
            measure.assert_called_once_with(directory)
            return result

        with patch.object(self.router, "storage_refusal", side_effect=exactly_enough):
            outcome = self.activate_registered(candidate)

        self.assertFalse(outcome["isError"], outcome)
        self.assertEqual(outcome["structuredContent"]["active_build_id"], candidate)
        [evidence] = list(self.app.directory.glob("build-verification-*.json"))
        self.assertEqual(sizes, [(registry.directory, registry.state_path.stat().st_size),
                                 (self.app.directory, evidence.stat().st_size)])

    def assert_activation_stopped_before_replacement(self, outcome, registry, prior):
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("CONNECTION_CLOSING", "FAILED", "NOT_APPLIED"))
        store = self.router.shared
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"], receipt["sequence"]),
                         ("CONNECTION_CLOSING", "FAILED", "NOT_APPLIED", fields["operation_sequence"]))
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(registry.list()["active_build_id"], "baseline")
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])

    def test_activation_refuses_wrong_opened_registry_lock(self):
        from msvcrt import locking

        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        wanted = registry.directory / "todo.lock"
        other = registry.directory / "other.lock"
        other.write_bytes(wanted.read_bytes())
        open_file = Path.open
        opened = []

        def redirect(path, *args, **kwargs):
            if path == wanted:
                opened.append(other)
                path = other
            return open_file(path, *args, **kwargs)

        with (patch.object(Path, "open", redirect),
              patch("mss_builds.msvcrt.locking", wraps=locking) as acquire,
              patch.object(registry, "_load", wraps=registry._load) as load,
              patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage,
              patch("mss_builds.os.replace", wraps=os.replace) as replace_file):
            outcome = self.activate_registered(candidate)

        self.assertEqual(opened, [other])
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("BUILD_STATE_INVALID", "FAILED", "NOT_APPLIED"))
        receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"], receipt["sequence"]),
                         ("BUILD_STATE_INVALID", "FAILED", "NOT_APPLIED", fields["operation_sequence"]))
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")
        acquire.assert_not_called()
        load.assert_not_called()
        stage.assert_not_called()
        replace_file.assert_not_called()
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(registry.list()["active_build_id"], "baseline")
        self.assertEqual(other.read_bytes(), wanted.read_bytes())
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])

    def test_activation_refuses_shutdown_before_registry_lock_retry(self):
        from msvcrt import locking

        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        self.router.minimum_free_bytes = 0

        def stop(delay):
            self.assertGreater(delay, 0)
            self.router.begin_shutdown()

        def acquire_after_first_failure(*args):
            if acquire.call_count == 1:
                raise OSError("fixture registry lock held")
            return locking(*args)

        with (patch("mss_builds.sleep", side_effect=stop) as wait,
              patch("mss_builds.msvcrt.locking", side_effect=acquire_after_first_failure) as acquire,
              patch.object(registry, "_load", wraps=registry._load) as load,
              patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage_file,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            outcome = self.activate_registered(candidate)

        self.assert_activation_stopped_before_replacement(outcome, registry, prior)
        wait.assert_called_once()
        acquire.assert_called_once()
        load.assert_not_called()
        stage_file.assert_not_called()
        replace.assert_not_called()

    def test_activation_refuses_shutdown_when_registry_lock_is_acquired(self):
        from msvcrt import locking

        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()

        def acquire_then_stop(*args):
            locking(*args)
            self.router.begin_shutdown()

        with (patch("mss_builds.msvcrt.locking", side_effect=acquire_then_stop) as acquire,
              patch.object(registry, "_load", wraps=registry._load) as load,
              patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage_file):
            outcome = self.activate_registered(candidate)

        self.assert_activation_stopped_before_replacement(outcome, registry, prior)
        acquire.assert_called_once()
        load.assert_not_called()
        stage_file.assert_not_called()

    def test_activation_refuses_shutdown_before_staging_without_storage_floor(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        self.router.minimum_free_bytes = 0
        hold_pin = registry._hold_pin

        @contextmanager
        def stop_after_pin(record):
            with hold_pin(record) as verified:
                self.router.begin_shutdown()
                yield verified

        with (patch.object(registry, "_hold_pin", side_effect=stop_after_pin) as pin,
              patch("shutil.disk_usage") as measure,
              patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage_file,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            outcome = self.activate_registered(candidate)

        self.assert_activation_stopped_before_replacement(outcome, registry, prior)
        pin.assert_called_once()
        measure.assert_not_called()
        stage_file.assert_not_called()
        replace.assert_not_called()

    def test_activation_rechecks_shutdown_after_sampling_before_staging(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        self.router.minimum_free_bytes = 100

        def stop(_directory):
            self.router.begin_shutdown()
            return SimpleNamespace(free=10**9)

        with (patch("shutil.disk_usage", side_effect=stop) as measure,
              patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage_file,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            outcome = self.activate_registered(candidate)

        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                         ("FAILED", "CONNECTION_CLOSING", "NOT_APPLIED"))
        measure.assert_called_once_with(registry.directory)
        stage_file.assert_not_called()
        replace.assert_not_called()
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])

    def test_activation_evidence_write_failure_precedes_registry_switch(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        store = self.router.shared
        with (patch("mss_universal.write_record", side_effect=OSError("fixture evidence write failed")) as write,
              patch("mss_builds.os.replace", wraps=os.replace) as switch):
            outcome = self.activate_registered(candidate)
        write.assert_called_once()
        self.assertTrue(write.call_args.args[0].name.startswith("build-verification-"))
        switch.assert_not_called()
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("MSS_ERROR", "FAILED", "NOT_APPLIED"))
        row = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((row["state"], row["code"], row["effect"]), ("FAILED", "MSS_ERROR", "NOT_APPLIED"))
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertIsNone(self.app.build_postcondition)

    def test_activation_registry_staging_failure_creates_no_verification_file(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        with (patch("mss_builds.os.fsync", side_effect=OSError("fixture state staging failed")) as stage,
              patch("mss_universal.write_record", wraps=write_record) as publish,
              patch("mss_builds.os.replace", wraps=os.replace) as switch):
            result = self.activate_registered(candidate)
        stage.assert_called_once()
        publish.assert_not_called()
        switch.assert_not_called()
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("BUILD_STATE_UNAVAILABLE", "FAILED", "NOT_APPLIED"))
        receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]),
                         ("BUILD_STATE_UNAVAILABLE", "FAILED", "NOT_APPLIED"))
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])

    def test_activation_sqlite_preflight_failure_is_known_undispatched(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        store = self.router.shared
        with (patch.object(self.router, "build_revision", side_effect=sqlite3.OperationalError("fixture lookup failed")),
              patch.object(registry, "activate", wraps=registry.activate) as promote):
            outcome = self.activate_registered(candidate)
        promote.assert_not_called()
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        row = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((row["state"], row["effect"]), ("CANCELLED", "NOT_APPLIED"))
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)

    def test_activation_shutdown_after_staging_does_not_replace_registry(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        save = registry._save

        def stage_then_stop(*args, before_replace, **kwargs):
            def stop():
                self.router.stopping = True
                before_replace()

            return save(*args, before_replace=stop, **kwargs)

        with (patch.object(registry, "_save", side_effect=stage_then_stop) as stage,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            outcome = self.activate_registered(candidate)
        stage.assert_called_once()
        replace.assert_not_called()
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"])
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("CONNECTION_CLOSING", "FAILED", "NOT_APPLIED"))
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])
        store = self.router.shared
        self.assertEqual(store.operation(self.app.app_id, fields["operation_id"])["effect"], "NOT_APPLIED")
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")

    def test_registry_stage_cleanup_failure_preserves_shutdown_refusal(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        files = set(registry.directory.iterdir())
        save = registry._save
        unlink = Path.unlink
        attempted_cleanup = []

        def stage_then_stop(*args, before_replace, **kwargs):
            def stop():
                self.router.begin_shutdown()
                before_replace()

            return save(*args, before_replace=stop, **kwargs)

        def refuse_stage_unlink(path, *args, **kwargs):
            if path.parent == registry.directory and path not in files:
                attempted_cleanup.append(path)
                raise PermissionError("fixture stage cleanup refused")
            return unlink(path, *args, **kwargs)

        with (patch.object(registry, "_save", side_effect=stage_then_stop) as stage,
              patch.object(Path, "unlink", autospec=True, side_effect=refuse_stage_unlink),
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            outcome = self.activate_registered(candidate)

        stage.assert_called_once()
        replace.assert_not_called()
        self.assertEqual(len(attempted_cleanup), 1)
        self.assertTrue(attempted_cleanup[0].exists())
        self.assert_activation_stopped_before_replacement(outcome, registry, prior)

    def test_registry_stage_name_is_preserved_after_replacement_attempt(self):
        for mode in ("confirmed", "lost", "refused"):
            with self.subTest(mode=mode):
                if mode != "confirmed":
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                original = registry.state_path.read_bytes()
                replace = os.replace

                def replace_with_fixture(source, destination):
                    self.assertEqual(destination, registry.state_path)
                    if mode == "refused":
                        raise PermissionError("fixture replacement refused")
                    replace(source, destination)
                    source.write_bytes(b"separate fixture file after the move")
                    if mode == "lost":
                        raise OSError("fixture replacement result unavailable")

                with patch("mss_builds.os.replace", side_effect=replace_with_fixture) as attempt:
                    outcome = self.activate_registered(candidate)

                attempt.assert_called_once()
                source, _ = attempt.call_args.args
                fields = outcome["structuredContent"]
                store = self.router.shared
                receipt = store.operation(self.app.app_id, fields["operation_id"])
                if mode == "confirmed":
                    self.assertFalse(outcome["isError"], outcome)
                    self.assertEqual(fields["active_build_id"], candidate)
                    self.assertEqual((receipt["state"], receipt["effect"]), ("APPLIED", "VERIFIED"))
                else:
                    self.assertTrue(outcome["isError"], outcome)
                    self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                                     ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
                    self.assertEqual((receipt["state"], receipt["effect"]),
                                     ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
                self.assertEqual(registry.list()["active_build_id"], "baseline" if mode == "refused" else candidate)
                if mode == "refused":
                    self.assertEqual(registry.state_path.read_bytes(), original)
                    self.assertEqual(json.loads(source.read_bytes())["active_build_id"], candidate)
                else:
                    self.assertEqual(source.read_bytes(), b"separate fixture file after the move")

    def prepare_registry_registration(self):
        registry, _ = self.prepare_registry_activation()
        candidate = self.app.directory.parent / "candidates" / "new" / "fixture.exe"
        candidate.parent.mkdir()
        candidate.write_bytes(b"MZ new inert candidate")
        return registry, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "mss_register_build", "arguments": {
                "profile": "todo", "exe_path": str(candidate),
                "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
            }},
        }

    def test_registration_storage_refuses_before_registry_staging(self):
        registry, request = self.prepare_registry_registration()
        self.router.minimum_free_bytes = 100
        prior = registry.state_path.read_bytes()
        files = set(registry.directory.iterdir())
        for code, sample in (
            ("STORAGE_PRESSURE", SimpleNamespace(free=self.router.minimum_free_bytes)),
            ("STORAGE_UNVERIFIED", OSError("Fixture measurement unavailable")),
        ):
            with (self.subTest(code=code),
                  patch("shutil.disk_usage", side_effect=[sample]) as measure,
                  patch("mss_builds.tempfile.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as stage,
                  patch("mss_builds.os.replace", wraps=os.replace) as replace):
                result = self.router.handle(request)["result"]
                self.assertTrue(result["isError"], result)
                fields = result["structuredContent"]
                self.assertEqual((fields["code"], fields["effect"]), (code, "NOT_DISPATCHED"))
                self.assertNotIn("operation_id", fields)
                measure.assert_called_once_with(registry.directory)
                stage.assert_not_called()
                replace.assert_not_called()
                self.assertEqual(registry.state_path.read_bytes(), prior)
                self.assertEqual(set(registry.directory.iterdir()), files)

    def test_registration_storage_accepts_exact_payload_and_idempotent_request(self):
        registry, request = self.prepare_registry_registration()
        self.router.minimum_free_bytes = 100
        refusal = self.router.storage_refusal
        sizes = []

        def measure_with_headroom(directory, *, write_bytes):
            sizes.append(write_bytes)
            with patch("shutil.disk_usage",
                       return_value=SimpleNamespace(free=self.router.minimum_free_bytes + write_bytes)) as measure:
                result = refusal(directory, write_bytes=write_bytes)
            measure.assert_called_once_with(registry.directory)
            return result

        selection_before = registry.list()
        with patch.object(self.router, "storage_refusal", side_effect=measure_with_headroom):
            result = self.router.handle(request)["result"]
        self.assertFalse(result["isError"], result)
        self.assertEqual(sizes, [registry.state_path.stat().st_size])
        new_entry = result["structuredContent"]
        self.assertEqual(registry.list(), selection_before | {"builds": selection_before["builds"] + [new_entry]})
        with (patch("shutil.disk_usage") as measure,
              patch("mss_builds.os.replace", wraps=os.replace) as replace):
            self.assertEqual(self.router.handle(request)["result"], result)
        measure.assert_not_called()
        replace.assert_not_called()

    def test_catalog_writes_stop_after_shutdown_before_registry_replacement(self):
        registry, candidate = self.prepare_registry_activation()
        activation = self.activate_registered(candidate)
        self.assertFalse(activation["isError"], activation)
        source = self.app.directory.parent / "candidates" / "other" / "fixture.exe"
        source.parent.mkdir()
        source.write_bytes(b"MZ another inert candidate")
        methods = {
            "mss_register_build": {"exe_path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest()},
            "mss_rollback_build": {"expected_active": candidate},
        }
        fsync = os.fsync
        prior = registry.state_path.read_bytes()
        files = set(registry.directory.iterdir())
        process = self.router.shared.app(self.app.app_id)
        for name, args in methods.items():
            with self.subTest(tool=name):
                self.router.stopping = False
                self.router.shutdown_event = Event()

                def sync_then_stop(fd):
                    fsync(fd)
                    self.router.begin_shutdown()

                with (patch("mss_builds.os.fsync", side_effect=sync_then_stop) as stage,
                      patch("mss_builds.os.replace", wraps=os.replace) as replace):
                    reply = self.router.handle({
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": name, "arguments": {"profile": "todo"} | args},
                    })
                stage.assert_called_once()
                self.assertTrue(self.router.shutdown_event.is_set())
                self.assertEqual(reply["result"]["structuredContent"].get("code"), "CONNECTION_CLOSING")
                self.assertTrue(reply["result"]["isError"])
                replace.assert_not_called()
                self.assertEqual(registry.state_path.read_bytes(), prior)
                self.assertEqual(set(registry.directory.iterdir()), files)
                self.assertEqual(self.router.shared.app(self.app.app_id), process)

    def test_activation_verification_lookups_share_remaining_sqlite_budget(self):
        registry, candidate = self.prepare_registry_activation()
        store = self.router.shared
        original_permission = self.router.permission
        original_app, original_operations = store.app, store.operations
        clock = [100.0]
        authority_checks = 0
        waits = []

        def permission(*args, **kwargs):
            nonlocal authority_checks
            mode = original_permission(*args, **kwargs)
            authority_checks += 1
            return mode

        def observe_app(*args, **kwargs):
            result = original_app(*args, **kwargs)
            if authority_checks == 2:
                waits.append(kwargs["timeout"])
                clock[0] += 0.125
            return result

        def observe_revision(*args, **kwargs):
            waits.append(kwargs["timeout"])
            return original_operations(*args, **kwargs)

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch("mss_builds.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.router, "permission", side_effect=permission),
              patch.object(store, "app", side_effect=observe_app),
              patch.object(store, "operations", side_effect=observe_revision)):
            outcome = self.tool("mss_activate_build", profile="todo", build_id=candidate,
                                expected_active="baseline", verification="Verified fixture predicate",
                                queue_timeout_ms=250)
        self.assertFalse(outcome["isError"], outcome)
        self.assertEqual(waits, [0.25, 0.125])
        self.assertEqual(registry.list()["active_build_id"], candidate)

    def test_lost_replace_result_stays_unknown_after_actually_switching(self):
        registry, candidate = self.prepare_registry_activation()
        replace = os.replace
        _, digest = self.app.build_png

        def replace_then_fail(source, destination):
            replace(source, destination)
            raise OSError("synthetic lost replacement result")

        with patch("mss_builds.os.replace", side_effect=replace_then_fail) as attempt:
            result = self.activate_registered(candidate)
        attempt.assert_called_once()
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
        state = registry.list()
        self.assertEqual(state["active_build_id"], candidate)
        active, = (item for item in state["builds"] if item["build_id"] == candidate)
        verification = Path(active["verification"]["evidence"])
        self.assertEqual(json.loads(verification.read_bytes())["png_sha256"], digest)
        store = self.router.shared
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["effect"]), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))
        self.assertEqual(store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")

    @contextmanager
    def registry_diagnostics(self, mode, before_failed_write=None):
        stdout = StringIO()
        if mode == "absent":
            stderr = None
        elif mode == "broken":
            stderr = Mock()

            def fail_write(_message):
                if before_failed_write is not None:
                    before_failed_write()
                raise BrokenPipeError("fixture diagnostic stream closed")

            stderr.write.side_effect = fail_write
        else:
            stderr = StringIO()
        with patch.object(sys, "stderr", stderr), redirect_stdout(stdout):
            yield stdout
        self.assertEqual(stdout.getvalue(), "")

    def test_activation_stores_result_before_failing_diagnostics(self):
        for phase in ("preflight", "replacement"):
            with self.subTest(phase=phase):
                if phase == "replacement":
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                store = self.router.shared
                replace = os.replace
                observed = []

                def replace_then_fail(source, destination):
                    self.assertEqual(destination, registry.state_path)
                    replace(source, destination)
                    raise OSError("fixture lost replacement reply")

                def observe_operation():
                    [row] = (op for op in store.operations(self.app.app_id) if op["tool"] == "mss_activate_build")
                    observed.append((row["state"], row["code"], row["effect"]))

                failure = (patch("mss_universal.write_record", side_effect=OSError("fixture evidence unavailable"))
                           if phase == "preflight" else patch("mss_builds.os.replace", side_effect=replace_then_fail))
                with (patch.object(registry, "activate", wraps=registry.activate) as promote,
                      patch("mss_builds.os.replace", wraps=replace) as switch,
                      failure as inject, self.registry_diagnostics("broken", observe_operation)):
                    response = self.activate_registered(candidate)

                if phase == "preflight":
                    expected = ("FAILED", "MSS_ERROR", "NOT_APPLIED")
                    switch.assert_not_called()
                    self.assertEqual(registry.state_path.read_bytes(), prior)
                    self.assertEqual(store.app(self.app.app_id)["state"], "READY")
                else:
                    expected = ("OUTCOME_UNKNOWN",) * 3
                    promote.assert_called_once()
                    self.assertEqual(registry.list()["active_build_id"], candidate)
                    self.assertEqual(store.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
                inject.assert_called_once()
                self.assertEqual(observed, [expected])
                fields = response["structuredContent"]
                self.assertTrue(response["isError"], response)
                self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]), expected)
                row = store.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((row["state"], row["code"], row["effect"]), expected)

    def test_catalog_write_lost_replace_result_stays_unknown(self):
        for mode in ("normal", "absent", "broken"):
            with self.subTest(diagnostics=mode):
                if mode != "normal":
                    self.doCleanups()
                    self.setUp()
                self.check_catalog_write_lost_replace_result(mode)

    def check_catalog_write_lost_replace_result(self, mode):
        registry, candidate = self.prepare_registry_activation()
        activated = self.activate_registered(candidate)
        self.assertFalse(activated["isError"], activated)
        exe = self.app.directory.parent / "candidates" / "second" / "fixture.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ inert registration fixture")
        digest = hashlib.sha256(exe.read_bytes()).hexdigest()
        replace = os.replace

        def catalog_tool(name, **args):
            return self.router.handle({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": {"profile": "todo"} | args},
            })["result"]

        def replace_then_fail(source, destination):
            self.assertEqual(destination, registry.state_path)
            replace(source, destination)
            raise OSError("synthetic lost replacement result")

        cases = (
            ("mss_register_build", {"exe_path": str(exe), "sha256": digest}, candidate, "baseline"),
            ("mss_rollback_build", {"expected_active": candidate}, "baseline", None),
        )
        for name, args, active, previous in cases:
            with self.subTest(tool=name):
                with (patch("mss_builds.os.replace", side_effect=replace_then_fail) as attempt,
                      self.registry_diagnostics(mode)):
                    outcome = catalog_tool(name, **args)
                attempt.assert_called_once()
                self.assertTrue(outcome["isError"], outcome)
                observation = catalog_tool("mss_list_builds")
                self.assertFalse(observation["isError"], observation)
                catalog = observation["structuredContent"]
                self.assertEqual((catalog["active_build_id"], catalog["previous_build_id"]), (active, previous))
                registered, = (row for row in catalog["builds"] if Path(row["exe_path"]) == exe)
                self.assertEqual(registered["sha256"], digest.upper())
                fields = outcome["structuredContent"]
                self.assertEqual((fields.get("code"), fields.get("effect")), ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"))

    def test_candidate_deadline_is_checked_after_each_read_only_preflight(self):
        for slow_read in ("ui__ui_find", "ui__ui"):
            with self.subTest(slow_read=slow_read):
                self.find()
                self.peer.calls.clear()
                original = self.peer.call
                clock = [100.0]
                observed = []

                def read_then_expire(name, arguments, **options):
                    observed.append((name, options.get("dispatch_deadline"), options.get("reply_deadline")))
                    result = original(name, arguments, **options)
                    if name == slow_read:
                        clock[0] += 1
                    return result

                with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
                      patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
                      patch.object(self.peer, "call", side_effect=read_then_expire)):
                    outcome = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press", queue_timeout_ms=100)
                data = outcome["structuredContent"]
                self.assertTrue(outcome["isError"], outcome)
                self.assertEqual((data["code"], data["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
                row = self.router.shared.operation(self.app.app_id, data["operation_id"])
                self.assertEqual((row["state"], row["code"], row["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                self.assertEqual(self.app.state, "READY")
                self.assertFalse(self.peer.complete)
                self.assertNotIn("ui__ui_act", [name for name, _ in self.peer.calls])
                self.assertIsNone(self.app.build_precondition)
                self.assertIsNone(self.app.build_action)
                self.assertIsNone(self.app.build_postcondition)
                expected = ["ui__ui_find"] if slow_read == "ui__ui_find" else ["ui__ui_find", "ui__ui"]
                self.assertEqual(observed, [(name, 100.1, 100.1) for name in expected])

    def test_candidate_query_startup_uses_the_same_admitted_deadline(self):
        self.find()
        self.peer.calls.clear()
        self.app.read_peer = None

        with (patch("mss_shared.monotonic", return_value=100.0),
              patch("mss_universal.monotonic", return_value=100.0),
              patch.object(self.app, "direct_peer", side_effect=ToolFailure(
                  "DEADLINE_EXPIRED", "Fixture Remote startup expired")) as connect):
            outcome = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press", queue_timeout_ms=100)

        data = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((data["operation_state"], data["code"], data["effect"]),
                         ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
        connect.assert_called_once()
        self.assertEqual(connect.call_args.kwargs.get("deadline"), 100.1)
        self.assertEqual(self.peer.calls, [])
        self.assertIsNone(self.app.build_precondition)
        self.assertIsNone(self.app.build_action)
        self.assertEqual(self.app.state, "READY")

    def test_candidate_lost_read_reply_remains_transport_loss_before_dispatch(self):
        reader = self.app.read_peer = EvidencePeer()
        self.find()
        reader.calls.clear()
        clock = [100.0]

        def lose_reply(name, _arguments, **_options):
            self.assertEqual(name, "ui__ui_find")
            clock[0] += 1.0
            raise TransportFailure("Fixture read reply lost")

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch.object(reader, "call", side_effect=lose_reply) as observed):
            outcome = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press", queue_timeout_ms=100)

        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"], outcome)
        self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                         ("FAILED", "TRANSPORT_LOST", "NOT_APPLIED"))
        receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "TRANSPORT_LOST", "NOT_APPLIED"))
        observed.assert_called_once()
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(self.app.state, "TRANSPORT_LOST")
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "READY")
        self.assertIsNone(self.app.build_precondition)
        self.assertIsNone(self.app.build_action)
        self.assertIsNone(self.app.build_postcondition)
        self.assertEqual(self.activations, [])

    def test_candidate_read_lock_refusal_keeps_the_original_deadline(self):
        store = self.router.shared
        clock = 100.0
        lock = Mock()
        lock.acquire.return_value = False
        self.app.read_lock = lock
        with (patch("mss_shared.monotonic", return_value=clock),
              patch("mss_universal.monotonic", return_value=clock),
              patch.object(store, "operations", wraps=store.operations) as operations):
            outcome = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press", queue_timeout_ms=100)
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"])
        self.assertEqual((fields["code"], fields["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertAlmostEqual(lock.acquire.call_args.kwargs["timeout"], 0.1)
        lock.release.assert_not_called()
        operations.assert_not_called()
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(store.operation(self.app.app_id, fields["operation_id"])["state"], "FAILED")

    def assert_waiting_tool_refuses_shutdown(self, tool, **args):
        store = self.router.shared
        earlier = {row["operation_id"]: row for row in store.operations(self.app.app_id)}
        self.router.shutdown_event = self.app.shutdown_event = Event()
        self.app.read_peer = None
        self.peer.calls.clear()
        lock, entered = self.app.read_lock, Event()

        class ObservedReadLock:
            def acquire(self, *, timeout):
                entered.set()
                return lock.acquire(timeout=timeout)

            def release(self):
                lock.release()

            def __enter__(self):
                lock.acquire()

            def __exit__(self, *_):
                lock.release()

        with (patch.object(self.app, "read_lock", ObservedReadLock()),
              patch.object(self.app, "direct_peer", return_value=self.peer) as connect,
              patch.object(self.router, "build_revision", wraps=self.router.build_revision) as revision,
              ThreadPoolExecutor(max_workers=1) as executor):
            with lock:
                worker = executor.submit(self.tool, tool, **args)
                self.assertTrue(entered.wait(3), "Public tool did not reach the held read lock")
                self.assertFalse(worker.done())
                [claimed] = [row for row in store.operations(self.app.app_id) if row["operation_id"] not in earlier]
                self.assertEqual((claimed["tool"], claimed["state"]), (tool, "RUNNING"))
                self.router.begin_shutdown()
                response = worker.result(timeout=3)
            self.assertTrue(response["isError"], response)
            fields = response["structuredContent"]
            self.assertEqual(fields["operation_id"], claimed["operation_id"])
            self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                             ("FAILED", "CONNECTION_CLOSING", "NOT_APPLIED"))
            connect.assert_not_called()
            revision.assert_not_called()
        self.assertEqual(self.peer.calls, [])
        repeated = self.tool(tool, **args)
        self.assertEqual(repeated["structuredContent"]["code"], "CONNECTION_CLOSING")
        receipts = {row["operation_id"]: row for row in store.operations(self.app.app_id)}
        receipt = receipts.pop(claimed["operation_id"])
        self.assertEqual(receipts, earlier)
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "CONNECTION_CLOSING", "NOT_APPLIED"))
        self.assertEqual(self.app.state, "READY")
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")

    def test_shutdown_while_candidate_action_waits_for_read_lock(self):
        self.find()
        before = self.app.build_precondition.copy()
        self.assert_waiting_tool_refuses_shutdown("mss_ui_act", w=WINDOW, node=NODE, action="press",
                                                queue_timeout_ms=10000)
        self.assertEqual(self.app.build_precondition, before)
        self.assertFalse(self.peer.complete)

    def test_shutdown_while_snapshot_waits_for_read_lock(self):
        self.app.native_tools.add("ui__ui_snap")
        self.assert_waiting_tool_refuses_shutdown("mss_ui_snap", name="observation", json=True, queue_timeout_ms=10000)
        self.assertEqual(self.app.snapshot_names, set())

    def test_shutdown_while_activation_waits_for_read_lock(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        evidence = self.app.build_postcondition.copy()

        with (patch.object(self.app, "activation_evidence", wraps=self.app.activation_evidence) as observe,
              patch.object(registry, "activate", wraps=registry.activate) as activate):
            self.assert_waiting_tool_refuses_shutdown(
                "mss_activate_build", profile="todo", build_id=candidate, expected_active="baseline",
                verification="Verified fixture predicate", queue_timeout_ms=10000,
            )
        observe.assert_not_called()
        activate.assert_not_called()
        self.assertEqual(registry.state_path.read_bytes(), prior)
        self.assertEqual(self.app.build_postcondition, evidence)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])

    def test_candidate_resize_does_not_send_after_slow_geometry_read(self):
        self.app.native_tools.add("ui__resize")
        self.peer.windows[0].update(sz=[4.0, 4.0], px=[4, 4], dpi=1.0)
        clock = [100.0]
        original = self.peer.call

        def read_then_expire(name, arguments, **options):
            result = original(name, arguments, **options)
            if name == "ui__status":
                clock[0] += 1
            return result

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.peer, "call", side_effect=read_then_expire)):
            outcome = self.tool("mss_resize", w=FRAME_WINDOW, width=320, height=240, queue_timeout_ms=100)
        fields = outcome["structuredContent"]
        self.assertTrue(outcome["isError"])
        self.assertEqual((fields["code"], fields["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__status"])
        self.assertEqual(self.app.state, "READY")

    def test_candidate_preflight_exception_does_not_strand_the_claimed_row(self):
        store = self.router.shared
        with patch.object(self.app, "action_target", side_effect=OSError("private fixture detail")):
            refusal = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press")
        fields = refusal["structuredContent"]
        self.assertTrue(refusal["isError"])
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("MSS_ERROR", "FAILED", "NOT_APPLIED"))
        self.assertNotIn("private fixture detail", str(refusal))
        self.assertEqual(store.operation(self.app.app_id, fields["operation_id"])["state"], "FAILED")
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(self.peer.calls, [])
        self.action()
        self.assertEqual([name for name, _ in self.peer.calls].count("ui__ui_act"), 1)

    def test_candidate_lost_reply_after_mutation_remains_unknown_without_replay(self):
        self.find()
        original = self.peer.call

        def lose_reply(name, arguments, **options):
            result = original(name, arguments, **options)
            if name == "ui__ui_act":
                raise TransportFailure("fixture lost reply")
            return result

        with patch.object(self.peer, "call", side_effect=lose_reply):
            first = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press")
            later = self.tool("mss_ui_act", w=WINDOW, node=NODE, action="press")
        data = first["structuredContent"]
        # Preserve the GUI transport receipt contract: unknown operation, unverified effect.
        self.assertTrue(first["isError"])
        self.assertEqual((data["code"], data["operation_state"], data["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        row = self.router.shared.operation(self.app.app_id, data["operation_id"])
        self.assertEqual((row["state"], row["code"], row["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.router.shared.app(self.app.app_id)["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(later["structuredContent"]["code"], "OUTCOME_UNKNOWN")
        self.assertEqual([name for name, _ in self.peer.calls].count("ui__ui_act"), 1)

    def test_activation_does_not_start_further_observations_after_expiry(self):
        expected = ["ui__status", "ui__ui", "ui__ui_find"]
        for stage, expired_at in enumerate(expected):
            with self.subTest(expired_at=expired_at):
                if stage:
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                clock = [100.0]
                calls = []
                native = self.peer.call

                def observe(name, arguments, **options):
                    calls.append((name, options.get("dispatch_deadline"), options.get("reply_deadline")))
                    result = native(name, arguments, **options)
                    if name == expired_at:
                        clock[0] += 1.0
                    return result

                with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
                      patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
                      patch.object(self.peer, "call", side_effect=observe),
                      patch.object(registry, "activate", wraps=registry.activate) as activate):
                    outcome = self.tool(
                        "mss_activate_build", profile="todo", build_id=candidate, expected_active="baseline",
                        verification="Verified fixture predicate", queue_timeout_ms=100,
                    )
                fields = outcome["structuredContent"]
                self.assertTrue(outcome["isError"], outcome)
                self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                receipt = self.router.shared.operation(self.app.app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                activate.assert_not_called()
                self.assertEqual(registry.state_path.read_bytes(), prior)
                self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])
                self.assertEqual(calls, [(name, 100.1, 100.1) for name in expected[:stage + 1]])
                self.assertIsNone(self.app.build_postcondition)

    def test_expiry_during_verification_never_switches_active_build(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        original = self.app.activation_evidence
        clock = [0.0]

        def verify_then_expire(*args, **kwargs):
            evidence = original(*args, **kwargs)
            clock[0] = float("inf")
            return evidence

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.app, "activation_evidence", side_effect=verify_then_expire)):
            result = self.activate()
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        persisted = self.router.shared.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((persisted["code"], persisted["effect"]), ("DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual(self.activations, [])

    def test_claimed_activation_reauthorization_uses_remaining_sqlite_budget(self):
        for index, lock_after_permission in enumerate((False, True)):
            with self.subTest(lock_after_permission=lock_after_permission):
                if index:
                    self.doCleanups()
                    self.setUp()
                registry, candidate = self.prepare_registry_activation()
                prior = registry.state_path.read_bytes()
                store = self.router.shared
                wait_turn, permission, transaction = store.wait_turn, store.permission, store._transaction
                attempts = []
                claimed = False

                with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
                    def claim(operation_id, **kwargs):
                        nonlocal claimed
                        receipt = wait_turn(operation_id, **kwargs)
                        claimed = True
                        if not lock_after_permission:
                            writer.execute("BEGIN IMMEDIATE")
                        return receipt

                    def authorize(*args, **kwargs):
                        mode = permission(*args, **kwargs)
                        if claimed and lock_after_permission:
                            writer.execute("BEGIN IMMEDIATE")
                        return mode

                    def observe(timeout=5, **kwargs):
                        if claimed and writer.in_transaction:
                            attempts.append(timeout)
                            timeout = min(timeout, 0.01)
                        return transaction(timeout, **kwargs)

                    with (patch.object(store, "wait_turn", side_effect=claim),
                          patch.object(store, "permission", side_effect=authorize),
                          patch.object(store, "_transaction", side_effect=observe)):
                        result = self.tool("mss_activate_build", profile="todo", build_id=candidate,
                                           expected_active="baseline", verification="Verified fixture predicate",
                                           queue_timeout_ms=250)
                fields = result["structuredContent"]
                self.assertEqual((fields["code"], fields["effect"]),
                                 ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
                self.assertEqual(len(attempts), 2, attempts)
                self.assertLessEqual(attempts[0], 0.25, attempts)
                self.assertEqual(attempts[1], 0.25)
                self.assertEqual(store.operation(self.app.app_id, fields["operation_id"])["state"], "RUNNING")
                self.assertEqual(registry.state_path.read_bytes(), prior)

    def test_expired_activation_receipt_does_not_wait_a_new_sqlite_budget(self):
        registry, candidate = self.prepare_registry_activation()
        prior = registry.state_path.read_bytes()
        store = self.router.shared
        verify, transaction = self.app.activation_evidence, store._transaction
        clock = [0.0]
        attempts = []
        with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
            def verify_then_expire(*args, **kwargs):
                evidence = verify(*args, **kwargs)
                writer.execute("BEGIN IMMEDIATE")
                clock[0] = float("inf")
                return evidence

            def observe(timeout=5, **kwargs):
                if writer.in_transaction:
                    attempts.append(timeout)
                    timeout = min(timeout, 0.01)
                return transaction(timeout, **kwargs)

            with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
                  patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
                  patch.object(self.app, "activation_evidence", side_effect=verify_then_expire),
                  patch.object(store, "_transaction", side_effect=observe)):
                result = self.activate_registered(candidate)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["effect"]), ("COORDINATION_UNAVAILABLE", "NOT_DISPATCHED"))
        self.assertEqual(attempts, [0, 0.25])
        self.assertEqual(store.operation(self.app.app_id, fields["operation_id"])["state"], "RUNNING")
        self.assertEqual(registry.state_path.read_bytes(), prior)

    def test_pre_dispatch_activation_expiry_survives_failed_receipt_write(self):
        registry, candidate = self.prepare_registry_activation()
        store = self.router.shared
        prior = registry.state_path.read_bytes()
        original = self.app.activation_evidence
        clock = [0.0]

        def verify_then_expire(*args, **kwargs):
            evidence = original(*args, **kwargs)
            clock[0] = float("inf")
            return evidence

        with (patch("mss_shared.monotonic", side_effect=lambda: clock[0]),
              patch("mss_universal.monotonic", side_effect=lambda: clock[0]),
              patch.object(self.app, "activation_evidence", side_effect=verify_then_expire),
              patch.object(store, "finish", side_effect=sqlite3.OperationalError("lost journal write"))):
            result = self.activate_registered(candidate)
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        expected = ("DEADLINE_EXPIRED", "FAILED", "NOT_APPLIED")
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]), expected)
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]), expected)
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior)

    def test_reported_closed_slot_cannot_supply_candidate_precondition(self):
        self.peer.closed_windows = [{"i": FRAME_WINDOW}]
        self.find()
        self.assertIsNone(self.app.build_precondition)

    def test_reported_closed_slot_cannot_promote_existing_candidate_evidence(self):
        registry, candidate = self.prepare_registry_activation()
        prior_registry = registry.state_path.read_bytes()
        prior_frame = self.app.build_png[0].read_bytes()
        self.peer.closed_windows = [{"i": FRAME_WINDOW}]
        result = self.activate_registered(candidate)
        fields = result["structuredContent"]
        self.assertTrue(result["isError"], result)
        expected = ("VERIFICATION_REQUIRED", "FAILED", "NOT_APPLIED")
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]), expected)
        store = self.router.shared
        receipt = store.operation(self.app.app_id, fields["operation_id"])
        self.assertEqual((receipt["code"], receipt["state"], receipt["effect"]), expected)
        self.assertEqual(store.app(self.app.app_id)["state"], "READY")
        self.assertEqual(registry.state_path.read_bytes(), prior_registry)
        self.assertEqual(list(self.app.directory.glob("build-verification-*.json")), [])
        frames = list(self.app.artifacts.glob("*.png"))
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].read_bytes(), prior_frame)
        self.assertIsNone(self.app.build_postcondition)

    def test_unrelated_closed_slot_allows_promotion(self):
        self.peer.closed_windows = [{"i": FRAME_WINDOW + 1}]
        registry, candidate = self.prepare_registry_activation()
        self.assertFalse(self.activate_registered(candidate)["isError"])
        self.assertEqual(registry.list()["active_build_id"], candidate)

    def test_multitude_of_native_windows_disqualifies_promotion(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        self.peer.windows.append({"i": FRAME_WINDOW + 1})
        self.assert_promotion_refused()

    def test_reverted_predicate_cannot_promote_or_reuse_old_evidence(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        self.peer.complete = False
        self.peer.tree_updates += 1
        self.assert_promotion_refused()
        self.peer.complete = True
        self.peer.tree_updates += 1
        self.assert_promotion_refused()

    def test_changed_wait_without_explicit_predicate_cannot_promote(self):
        self.find()
        self.action()
        self.observed("mss_ui_wait", q=QUESTION, w=WINDOW, changed=True, json=True)
        self.current_pixels_and_tree()
        self.assert_promotion_refused()

    def test_intervening_gui_action_invalidates_wait_tree_and_png(self):
        self.find()
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        self.action()
        self.assert_promotion_refused()

    def test_predicate_satisfied_before_dispatch_cannot_promote(self):
        self.find()
        self.peer.complete = True
        self.action()
        self.wait()
        self.current_pixels_and_tree()
        self.assert_promotion_refused()

    def test_stale_png_cannot_promote_even_with_fresh_tree_and_semantic_transition(self):
        self.grab()
        self.find()
        self.action()
        self.wait()
        self.observed("mss_ui_tree", w=WINDOW, json=True)
        self.assert_promotion_refused()

    def test_wrong_query_does_not_satisfy_the_pre_action_predicate(self):
        self.find()
        self.action()
        self.wait(q=UNRELATED)
        self.current_pixels_and_tree()
        self.assert_promotion_refused()

    def test_noop_action_cannot_promote_using_an_already_true_query(self):
        self.peer.apply_action = False
        self.find(q=UNRELATED)
        self.action()
        self.wait(q=UNRELATED)
        self.current_pixels_and_tree()
        self.assert_promotion_refused()
