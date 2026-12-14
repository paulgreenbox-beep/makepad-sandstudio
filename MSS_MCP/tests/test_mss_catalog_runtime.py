"""Portable operator runtime selection; no application or Remote is launched."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

helpers = os.environ.get("MSS_TEST_HELPERS")
if helpers:
    sys.path.insert(0, helpers)
tools = Path(os.environ.get("MSS_TEST_TOOLS", Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(tools))
from mss_profiles import Catalog, check_pin, decode_object, hold_regular_read
from mss_shared import Store
from mss_universal import Router


class CatalogRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory(prefix="mss-runtime-catalog-")
        self.addCleanup(self.fixture.cleanup)
        self.repo = Path(self.fixture.name)
        (self.repo / "MSS_MCP/profiles").mkdir(parents=True)
        (self.repo / "MSS_MCP/tools").mkdir()
        (self.repo / "MSS_MCP/tools/Start-MakepadMcp.ps1").write_bytes(b"# fixture\n")
        self.python = self.repo / "unrelated-python/python.exe"
        self.python.parent.mkdir()
        self.python.write_bytes(b"not executed")
        self.pwsh = self.repo / "operator-runtime/pwsh.exe"
        self.pwsh.parent.mkdir()
        self.pwsh.write_bytes(b"not executed either")
        self.config = {
            "schema_version": 1, "profiles": [], "launcher_sha256": "",
            "pwsh_executable": str(self.pwsh),
            "pwsh_sha256": hashlib.sha256(self.pwsh.read_bytes()).hexdigest(),
        }

    def catalog(self):
        (self.repo / "MSS_MCP/profiles/local.apps.json").write_text(
            json.dumps(self.config), encoding="utf-8")
        return Catalog(self.repo, self.python)

    def document_picker_entry(self):
        guest = self.repo / "writer.exe"
        remote = self.repo / "remote.exe"
        explorer = self.repo / "mss-explorer.exe"
        for image in (guest, remote, explorer):
            image.write_bytes(image.name.encode())
        def pin(path):
            return hashlib.sha256(path.read_bytes()).hexdigest()

        template = self.repo / "MSS_MCP" / "profiles" / "writer.json"
        template.write_text(json.dumps({
            "schema_version": 1, "admission": "TRUSTED_DEVELOPMENT",
            "remote_supported": True, "hidden_native_supported": True,
            "makepad_revision": "1" * 40, "app_arguments": [],
            "app_executable": str(guest), "app_sha256": pin(guest),
            "remote_executable": str(remote), "remote_sha256": pin(remote),
        }), encoding="utf-8")
        entry = {
            "profile": "rudraoffice", "title": "Test writer", "kind": "native", "access": "semantic",
            "profile_file": str(template.relative_to(self.repo)), "profile_sha256": pin(template),
            "document_picker": {"app_sha256": pin(guest), "exe_path": str(explorer),
                                "exe_sha256": pin(explorer)},
        }
        self.config["profiles"] = [entry]
        self.config["launcher_sha256"] = pin(self.repo / "MSS_MCP/tools/Start-MakepadMcp.ps1")
        return entry, explorer

    def test_documents_picker_uses_catalog_pins_and_holds_chooser_for_two_distinct_runs(self):
        entry, explorer = self.document_picker_entry()
        entry["document_save_sha256"] = entry["document_picker"]["app_sha256"]
        catalog = self.catalog()
        launch_dirs = [self.repo / name for name in ("first-run", "second-run")]
        picker_dirs = []
        for run in launch_dirs:
            run.mkdir()
            with catalog.prepare("rudraoffice", run) as plan:
                self.assertEqual(plan.env["MSS_EXPLORER_MANAGED"], "1")
                self.assertEqual(Path(plan.env["MSS_EXPLORER_EXE"]), explorer)
                self.assertEqual(plan.env["MSS_EXPLORER_SHA256"],
                                 entry["document_picker"]["exe_sha256"].upper())
                self.assertEqual(Path(plan.env["MSS_EXPLORER_DIALOG_DIR"]), run / "file-dialogs")
                self.assertEqual(Path(plan.env["MSS_DOCUMENT_OUTPUT_DIR"]), run / "artifacts")
                self.assertFalse((run / "artifacts").exists())
                self.assertTrue((run / "file-dialogs").is_dir())
                self.assertNotIn("document_picker", json.loads((run / "profile.json").read_bytes()))
                with self.assertRaises(PermissionError):
                    explorer.write_bytes(b"should be protected while the plan is held")
                picker_dirs.append(plan.env["MSS_EXPLORER_DIALOG_DIR"])
        self.assertNotEqual(*picker_dirs)

    def test_stale_picker_pin_and_ambient_environment_do_not_authorize_a_guest(self):
        entry, _ = self.document_picker_entry()
        entry["document_picker"]["app_sha256"] = "f" * 64
        catalog = self.catalog()
        run = self.repo / "run-with-stale-pin"
        run.mkdir()
        ambient = {"MSS_EXPLORER_MANAGED": "1", "MSS_EXPLORER_EXE": "outside.exe",
                   "MSS_EXPLORER_SHA256": "e" * 64, "MSS_EXPLORER_DIALOG_DIR": "outside",
                   "MSS_DOCUMENT_OUTPUT_DIR": "outside"}
        with patch.dict(os.environ, ambient):
            with catalog.prepare("rudraoffice", run) as plan:
                self.assertTrue(set(ambient).isdisjoint(plan.env))
        self.assertFalse((run / "file-dialogs").exists())

    def test_document_picker_configuration_requires_exact_shape_and_native_semantic_access(self):
        entry, _ = self.document_picker_entry()
        original = entry["document_picker"]
        for bad in (None, {}, original | {"args": ["--remote"]},
                    original | {"exe_path": "relative.exe"}, original | {"exe_path": r"\\server\share\picker.exe"},
                    original | {"exe_sha256": "unreviewed"}):
            with self.subTest(bad=bad):
                entry["document_picker"] = bad
                with self.assertRaisesRegex(ValueError, "document picker"):
                    self.catalog()
        entry.update(document_picker=original, access="read-only")
        with self.assertRaisesRegex(ValueError, "document picker"):
            self.catalog()

    def test_matching_picker_rejects_changed_exe_before_materialization(self):
        _, explorer = self.document_picker_entry()
        catalog = self.catalog()
        explorer.write_bytes(b"different bytes after catalog admission")
        run = self.repo / "run-with-changed-exe"
        run.mkdir()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            with catalog.prepare("rudraoffice", run):
                self.fail("A modified picker must not yield any launch plan")
        self.assertFalse((run / "profile.json").exists())
        self.assertFalse((run / "file-dialogs").exists())

    def test_document_picker_requires_a_new_exchange_directory(self):
        entry, _ = self.document_picker_entry()
        catalog = self.catalog()
        run = self.repo / "run-with-existing-dialog-directory"
        initial_dir = run / "file-dialogs"
        initial_dir.mkdir(parents=True)
        marker = initial_dir / "marker.txt"
        marker.write_bytes(b"existing dialog data")
        with self.assertRaises(FileExistsError):
            catalog.prepare_native("rudraoffice", entry, run, None)
        self.assertEqual(marker.read_bytes(), b"existing dialog data")
        self.assertFalse((run / "profile.json").exists())

    def first_store_router(self, fixture_name):
        data = self.repo / fixture_name
        profiles = data / "MSS_MCP/profiles"
        profiles.mkdir(parents=True)
        with patch.dict(os.environ, {"MSS_DATA_ROOT": str(data)}):
            router = Router(self.repo)
        self.addCleanup(router.close)
        router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18"}})
        self.assertIsNone(router.shared)
        return router, profiles / "local.shared/control.sqlite3"

    def coordination_request(self, router, name="mss_list_instances", args=None):
        reply = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args or {}}})
        self.assertEqual(reply["id"], 1)
        return reply["result"]

    def assert_store_closing(self, reply):
        self.assertTrue(reply["isError"], reply)
        self.assertEqual(reply["structuredContent"]["code"], "CONNECTION_CLOSING")

    def test_first_store_wait_refuses_shutdown_while_apps_lock_is_held(self):
        for name, args in (
            ("mss_list_instances", {}),
            ("mss_attach_app", {"app_id": "app_" + "a" * 32}),
        ):
            with self.subTest(name=name):
                router, database = self.first_store_router(name)
                lock, entered = router.apps_lock, Event()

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

                router.apps_lock = ObservedLock()
                with (patch("mss_universal.Store", wraps=Store) as construct,
                      ThreadPoolExecutor(max_workers=1) as executor):
                    with lock:
                        worker = executor.submit(self.coordination_request, router, name, args)
                        self.assertTrue(entered.wait(3), "Request did not reach the held app lock")
                        self.assertFalse(worker.done())
                        router.begin_shutdown()
                        self.assert_store_closing(worker.result(timeout=2))
                    construct.assert_not_called()
                self.assertIsNone(router.shared)
                self.assertFalse(database.parent.exists())
                self.assertFalse(router.root.exists())

    def test_first_store_waiting_on_sqlite_refuses_before_registration(self):
        router, database = self.first_store_router("sqlite-wait")
        identity = {"pid": 1, "birth": 10, "windows_session": 1}
        Store(database, "neighbor", identity, lambda _: True)
        entered = Event()

        def construct(*args, **kwargs):
            entered.set()
            return Store(*args, **kwargs)

        with (patch("mss_universal.Store", side_effect=construct),
              ThreadPoolExecutor(max_workers=1) as executor,
              closing(sqlite3.connect(database, isolation_level=None)) as writer):
            writer.execute("BEGIN IMMEDIATE")
            try:
                worker = executor.submit(self.coordination_request, router)
                self.assertTrue(entered.wait(3), "Request did not reach Store initialization")
                self.assertFalse(worker.done())
                router.begin_shutdown()
            finally:
                writer.rollback()
            self.assert_store_closing(worker.result(timeout=5))
        self.assertIsNone(router.shared)
        with closing(sqlite3.connect(database)) as check:
            self.assertEqual(check.execute("SELECT connection_id,active FROM connections").fetchall(),
                             [("neighbor", 1)])

    def test_first_store_committed_during_shutdown_is_retired_by_close(self):
        router, database = self.first_store_router("commit")
        Store(database, "neighbor", {"pid": 1, "birth": 10, "windows_session": 1}, lambda _: True)

        def stop_after_registration(*args, **kwargs):
            shared = Store(*args, **kwargs)
            self.assertIsNone(router.shared)
            router.begin_shutdown()
            return shared

        with (patch("mss_universal.Store", side_effect=stop_after_registration),
              patch.object(Store, "list_instances", return_value=[]) as discover):
            self.assert_store_closing(self.coordination_request(router))
        discover.assert_not_called()
        self.assertEqual(router.shared.connection_id, router.root.name)
        with closing(sqlite3.connect(database)) as check:
            self.assertEqual(check.execute("SELECT active FROM connections WHERE connection_id=?",
                                          (router.root.name,)).fetchone(), (1,))
            self.assertTrue(router.close())
            self.assertEqual(dict(check.execute("SELECT connection_id,active FROM connections")),
                             {"neighbor": 1, router.root.name: 0})

    def lose_store_registration_reply(self, router, *, committed):
        transaction = Store._transaction

        @contextmanager
        def interrupted(store, *args, **kwargs):
            if store.connection_id != router.root.name:
                with transaction(store, *args, **kwargs) as db:
                    yield db
                return
            with transaction(store, *args, **kwargs) as db:
                yield db
                if not committed:
                    raise sqlite3.OperationalError("fixture registration rolled back")
            raise sqlite3.OperationalError("fixture registration commit reply lost")

        return patch.object(Store, "_transaction", interrupted)

    def test_store_registration_uncertainty_is_not_retried_and_close_reconciles(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                router, database = self.first_store_router(f"uncertain-{committed}")
                Store(database, "neighbor", {"pid": 1, "birth": 10, "windows_session": 1}, lambda _: True)
                with (self.lose_store_registration_reply(router, committed=committed),
                      patch("mss_universal.Store", wraps=Store) as construct,
                      patch.object(Store, "list_instances", return_value=[]) as discover):
                    reply = self.coordination_request(router)
                    self.assertTrue(reply["isError"], reply)
                    self.assertEqual(reply["structuredContent"]["code"], "COORDINATION_UNAVAILABLE")
                    refused = self.coordination_request(router)
                    self.assertTrue(refused["isError"], refused)
                    self.assertEqual(refused["structuredContent"]["code"], "CLEANUP_PENDING")
                construct.assert_called_once()
                discover.assert_not_called()
                self.assertIsNone(router.shared)
                with patch.object(router.catalog, "apps", side_effect=AssertionError("No new launch")):
                    refused = self.coordination_request(router, "mss_launch_app", {"profile": "fixture"})
                self.assertTrue(refused["isError"], refused)
                self.assertEqual(refused["structuredContent"]["code"], "CLEANUP_PENDING")
                self.assertFalse(router.root.exists())

                router.begin_shutdown()
                with closing(sqlite3.connect(database)) as check:
                    self.assertEqual(check.execute("SELECT active FROM connections WHERE connection_id=?",
                                                   (router.root.name,)).fetchone(), (1,) if committed else None)
                    self.assertTrue(router.close())
                    expected = {"neighbor": 1}
                    if committed:
                        expected[router.root.name] = 0
                    self.assertEqual(dict(check.execute("SELECT connection_id,active FROM connections")), expected)

    def test_store_registration_cleanup_preserves_foreign_identity_and_does_not_recreate_db(self):
        for refused in ("foreign", "missing"):
            with self.subTest(refused=refused):
                router, database = self.first_store_router(refused)
                with self.lose_store_registration_reply(router, committed=True):
                    outcome = self.coordination_request(router)
                self.assertTrue(outcome["isError"], outcome)
                router.begin_shutdown()

                if refused == "missing":
                    retained = database.rename(database.with_suffix(".retained"))
                    self.assertFalse(router.close())
                    self.assertFalse(database.exists())
                    self.assertTrue(retained.is_file())
                else:
                    with closing(sqlite3.connect(database)) as check:
                        raw, = check.execute("SELECT identity FROM connections WHERE connection_id=?",
                                             (router.root.name,)).fetchone()
                        changed = json.dumps(json.loads(raw) | {"image": "foreign.exe"},
                                             sort_keys=True, separators=(",", ":"))
                        with check:
                            check.execute("UPDATE connections SET identity=? WHERE connection_id=?",
                                          (changed, router.root.name))
                        self.assertFalse(router.close())
                        self.assertEqual(check.execute("SELECT identity,active FROM connections WHERE connection_id=?",
                                                       (router.root.name,)).fetchone(), (changed, 1))

    def test_store_registration_rechecks_identity_inside_retirement_transaction(self):
        router, database = self.first_store_router("retirement-identity-change")
        with self.lose_store_registration_reply(router, committed=True):
            self.assertTrue(self.coordination_request(router)["isError"])
        router.begin_shutdown()
        transaction = Store._transaction

        with closing(sqlite3.connect(database)) as check:
            raw, = check.execute("SELECT identity FROM connections WHERE connection_id=?",
                                 (router.root.name,)).fetchone()
            changed = json.dumps(json.loads(raw) | {"image": "replacement.exe"},
                                 sort_keys=True, separators=(",", ":"))

            @contextmanager
            def replace_after_read(store, *args, **kwargs):
                with transaction(store, *args, **kwargs) as db:
                    yield db
                if kwargs.get("existing_only") and kwargs.get("write") is False:
                    with check:
                        check.execute("UPDATE connections SET identity=? WHERE connection_id=?",
                                      (changed, router.root.name))

            with patch.object(Store, "_transaction", replace_after_read):
                self.assertFalse(router.close())
            self.assertEqual(check.execute("SELECT identity,active FROM connections WHERE connection_id=?",
                                           (router.root.name,)).fetchone(), (changed, 1))

    def test_explicit_operator_path_does_not_depend_on_python_layout(self):
        catalog = self.catalog()
        self.assertEqual(catalog.pwsh, self.pwsh.resolve())
        check_pin(catalog.pwsh, catalog.pwsh_sha256)
        self.assertEqual(catalog.apps(), [])

    def test_operator_catalog_accepts_exact_byte_budget(self):
        path = self.repo / "MSS_MCP/profiles/local.apps.json"
        payload = b"\xef\xbb\xbf" + json.dumps(self.config).encode("utf-8")
        path.write_bytes(payload.ljust(2 * 1024 * 1024, b" "))
        catalog = Catalog(self.repo, self.python)
        self.assertEqual(catalog.apps(), [])
        self.assertEqual(catalog.pwsh, self.pwsh.resolve())

    def test_router_refuses_catalog_one_byte_over_budget_before_json_or_state(self):
        data = self.repo / "separate-data"
        profiles = data / "MSS_MCP/profiles"
        profiles.mkdir(parents=True)
        path = profiles / "local.apps.json"
        payload = json.dumps(self.config).encode("utf-8")
        path.write_bytes(payload.ljust(2 * 1024 * 1024 + 1, b" "))
        with (patch.dict(os.environ, {"MSS_DATA_ROOT": str(data)}),
              patch("mss_profiles.decode_object", wraps=decode_object) as decode):
            with self.assertRaisesRegex(ValueError, "Catalog exceeds the MSS byte budget"):
                Router(self.repo)
            decode.assert_not_called()
        self.assertEqual(list(profiles.iterdir()), [path])
        self.assertFalse((data / "proof").exists())

    def test_operator_catalog_refuses_an_opened_sibling_before_decode(self):
        data = self.repo / "separate-data"
        profiles = data / "MSS_MCP/profiles"
        profiles.mkdir(parents=True)
        catalog_path = profiles / "local.apps.json"
        sibling = profiles / "sibling.apps.json"
        payload = json.dumps(self.config).encode("utf-8")
        catalog_path.write_bytes(payload)
        sibling.write_bytes(payload)

        def redirect_catalog(path, **kwargs):
            self.assertEqual(path, catalog_path)
            return hold_regular_read(sibling, **kwargs)

        with (patch.dict(os.environ, {"MSS_DATA_ROOT": str(data)}),
              patch("mss_profiles.hold_regular_read", side_effect=redirect_catalog) as opened,
              patch("mss_profiles.decode_object", wraps=decode_object) as decode):
            with self.assertRaisesRegex(ValueError, "does not match the admitted path"):
                Router(self.repo)
            opened.assert_called_once()
            decode.assert_not_called()
        self.assertFalse((data / "proof").exists())
        self.assertEqual(Catalog(self.repo, self.python, data).pwsh, self.pwsh.resolve())
        self.assertEqual(sibling.read_bytes(), payload)

    def test_operator_catalog_releases_handle_before_atomic_replacement(self):
        catalog = self.catalog()
        path = self.repo / "MSS_MCP/profiles/local.apps.json"
        staged = path.with_name("replacement.apps.json")
        digest = "a" * 64
        staged.write_text(json.dumps(self.config | {"launcher_sha256": digest}), encoding="utf-8")

        os.replace(staged, path)

        self.assertEqual(catalog.launcher_sha256, self.config["launcher_sha256"])
        self.assertEqual(Catalog(self.repo, self.python).launcher_sha256, digest)
        self.assertFalse(staged.exists())

    def test_existing_bundled_runtime_layout_remains_supported(self):
        del self.config["pwsh_executable"]
        bundled = self.python.parent.parent / "native/powershell/pwsh.exe"
        bundled.parent.mkdir(parents=True)
        bundled.write_bytes(self.pwsh.read_bytes())
        self.assertEqual(self.catalog().pwsh, bundled.resolve())

    def test_missing_explicit_path_never_falls_back_to_path(self):
        self.config["pwsh_executable"] = str(self.repo / "missing/pwsh.exe")
        with self.assertRaises(OSError):
            self.catalog()

    def test_relative_explicit_path_is_rejected(self):
        self.config["pwsh_executable"] = "pwsh.exe"
        with self.assertRaises(ValueError):
            self.catalog()

    def test_modified_runtime_is_rejected_by_same_pin_check(self):
        catalog = self.catalog()
        self.pwsh.write_bytes(b"modified fixture")
        with self.assertRaises(ValueError):
            check_pin(catalog.pwsh, catalog.pwsh_sha256)

    def test_missing_catalog_and_powershell_allow_empty_catalog_without_writes(self):
        data = self.repo / "new-user-state"
        with patch.object(Catalog, "prepare_onlyoffice", side_effect=AssertionError("unexpected adapter")) as adapter:
            catalog = Catalog(self.repo, self.python, data_root=data)
            self.assertEqual(catalog.apps(), [])
            adapter.assert_not_called()
        self.assertFalse(data.exists())
        self.assertFalse(catalog.pwsh.exists())

    def test_installed_router_defaults_outside_the_program_tree(self):
        local = self.repo / "local-appdata"
        expected = local / "Makepad SandStudio"
        (self.repo / "MSS_MCP/profiles/local.apps.json").write_text(
            "{invalid fixture deliberately in program root}", encoding="utf-8")
        env = {"LOCALAPPDATA": str(local)}
        with patch.dict(os.environ, env):
            os.environ.pop("MSS_DATA_ROOT", None)
            router = Router(self.repo)
            self.assertEqual(router.data_root, expected)
            self.assertEqual(router.catalog.apps(), [])
            self.assertTrue(router.root.is_relative_to(expected))
        self.assertFalse(expected.exists())
        self.assertFalse((self.repo / "proof").exists())

    def test_source_router_retains_workspace_default(self):
        (self.repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
        desktop = self.repo / "MSS_Desktop"
        desktop.mkdir()
        (desktop / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
        (self.repo / "MSS_MCP/tools/mss_universal.py").touch()
        with patch.dict(os.environ):
            os.environ.pop("MSS_DATA_ROOT", None)
            self.assertEqual(Router(self.repo).data_root, self.repo.resolve())

    def test_installed_router_refuses_missing_user_data_root(self):
        with patch.dict(os.environ):
            os.environ.pop("LOCALAPPDATA", None)
            os.environ.pop("MSS_DATA_ROOT", None)
            with self.assertRaisesRegex(ValueError, "MSS_DATA_ROOT"):
                Router(self.repo)
        self.assertFalse((self.repo / "proof").exists())


    def test_explicit_root_separates_catalog_profiles_and_router_runtime(self):
        data = self.repo / "new-user-state"
        profiles = data / "MSS_MCP/profiles"
        profiles.mkdir(parents=True)
        self.config["profiles"] = [
            {"profile": "external", "title": "External", "kind": "native", "access": "semantic",
             "profile_file": "MSS_MCP/profiles/external.json", "profile_sha256": ""},
        ]
        (profiles / "local.apps.json").write_text(json.dumps(self.config), encoding="utf-8")
        external = profiles / "external.json"
        external.write_text("{}", encoding="utf-8")
        with patch.dict(os.environ, {"MSS_DATA_ROOT": str(data)}):
            router = Router(self.repo)
            self.assertEqual(router.catalog.apps()[0]["profile"], "external")
            self.assertEqual(router.catalog.repo_file(router.catalog.entries["external"]["profile_file"]),
                             external.resolve())
            self.assertTrue(router.launch_directory("app_fixture").parent.is_relative_to(data))
            router.store()
            self.assertTrue((profiles / "local.shared/control.sqlite3").is_file())
        self.assertFalse((self.repo / "proof").exists())
        self.assertFalse((self.repo / "MSS_MCP/profiles/local.shared").exists())

    def test_disabled_explicit_build_does_not_create_owned_run_or_history(self):
        profile = self.repo / "MSS_MCP/profiles/external.json"
        profile.write_text(json.dumps({
            "schema_version": 1, "admission": "TRUSTED_DEVELOPMENT",
            "remote_supported": True, "hidden_native_supported": True, "makepad_revision": "a" * 40,
        }), encoding="utf-8")
        self.config["launcher_sha256"] = hashlib.sha256(
            (self.repo / "MSS_MCP/tools/Start-MakepadMcp.ps1").read_bytes()).hexdigest()
        self.config["profiles"] = [{
            "profile": "external", "title": "External", "kind": "native", "access": "semantic",
            "profile_file": "MSS_MCP/profiles/external.json",
            "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
        }]
        self.catalog()

        with patch.dict(os.environ, {"MSS_DATA_ROOT": str(self.repo)}):
            router = Router(self.repo)
            router.initialized = True
            with patch("mss_universal.Peer", side_effect=AssertionError("No launcher is admitted")) as peer:
                for request_id in range(1, 4):
                    result = router.handle({
                        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                        "params": {"name": "mss_launch_app",
                                   "arguments": {"profile": "external", "build_id": "candidate"}},
                    })["result"]
                    self.assertTrue(result["isError"], result)
                    self.assertEqual(result["structuredContent"]["code"], "BUILDS_DISABLED")
                    self.assertNotIn("app_id", result["structuredContent"])
            peer.assert_not_called()

        self.assertFalse(router.root.exists(), sorted(router.root.rglob("*.json")))
        self.assertEqual(router.apps, {})
        self.assertEqual(router.closed_apps, {})
        self.assertIsNone(router.shared)

        class LaunchBoundary(Exception):
            pass

        with patch.object(router, "launch_directory", side_effect=LaunchBoundary):
            with self.assertRaises(LaunchBoundary):
                router.run_tool("mss_launch_app", {"profile": "external"})

    def build_enabled_router(self):
        baseline = self.repo / "guest.exe"
        baseline.write_bytes(b"inert baseline")
        remote = self.repo / "makepad-remote.exe"
        remote.write_bytes(b"inert remote")
        candidates = self.repo / "candidates"
        candidates.mkdir()
        profile = self.repo / "MSS_MCP/profiles/external.json"
        profile.write_text(json.dumps({
            "schema_version": 1, "admission": "TRUSTED_DEVELOPMENT",
            "remote_supported": True, "hidden_native_supported": True, "makepad_revision": "a" * 40,
            "app_executable": str(baseline), "app_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest(),
            "remote_executable": str(remote), "remote_sha256": hashlib.sha256(remote.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        self.config["launcher_sha256"] = hashlib.sha256(
            (self.repo / "MSS_MCP/tools/Start-MakepadMcp.ps1").read_bytes()).hexdigest()
        self.config["profiles"] = [{
            "profile": "external", "title": "External", "kind": "native", "access": "semantic",
            "profile_file": "MSS_MCP/profiles/external.json",
            "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
            "build_roots": [str(candidates)],
        }]
        self.catalog()
        with patch.dict(os.environ, {"MSS_DATA_ROOT": str(self.repo)}):
            router = Router(self.repo)
        router.initialized = True
        return router, candidates

    def issue_build_launch(self, router, build_id, request_id=1):
        return router.handle({
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": "mss_launch_app",
                       "arguments": {"profile": "external", "build_id": build_id}},
        })["result"]

    def test_unregistered_build_refuses_before_creating_app_history(self):
        router, candidates = self.build_enabled_router()
        registry = router.catalog.build_registry("external")
        candidate = candidates / "guest.exe"
        candidate.write_bytes(b"registered inert candidate")
        registry.register(candidate, hashlib.sha256(candidate.read_bytes()).hexdigest())
        previous = registry.state_path.read_bytes()
        retained = router.root / "prior-evidence.json"
        retained.parent.mkdir(parents=True)
        retained.write_bytes(b"prior evidence fixture")

        with patch("mss_universal.Peer") as launcher:
            for request_id in range(1, 5):
                result = self.issue_build_launch(router, "unregistered", request_id)
                self.assertTrue(result["isError"], result)
                self.assertEqual(result["structuredContent"]["code"], "UNKNOWN_BUILD")
                self.assertNotIn("app_id", result["structuredContent"])
            launcher.assert_not_called()

        self.assertEqual(list(router.root.iterdir()), [retained])
        self.assertEqual(retained.read_bytes(), b"prior evidence fixture")
        self.assertEqual(registry.state_path.read_bytes(), previous)
        self.assertEqual(router.apps, {})
        self.assertEqual(router.closed_apps, {})
        self.assertIsNone(router.shared)

    def test_unregistered_build_does_not_mask_bad_runtime_pin(self):
        router, _ = self.build_enabled_router()
        self.pwsh.write_bytes(b"runtime pin no longer matches")
        with patch("mss_universal.Peer") as launcher:
            result = self.issue_build_launch(router, "unregistered")
            launcher.assert_not_called()
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], "LAUNCH_FAILED")
        app_id = result["structuredContent"]["app_id"]
        self.assertEqual(result["structuredContent"]["state"], "FAILED_CLOSED")
        self.assertIn(app_id, router.closed_apps)
        self.assertTrue((router.root / app_id / "closure.json").is_file())
        self.assertTrue((router.root / app_id / "launch-failure.json").is_file())

    def test_busy_registry_probe_leaves_the_authoritative_launch_check_in_place(self):
        router, _ = self.build_enabled_router()
        registry = router.catalog.build_registry("external")
        registry.list()
        from mss_builds import msvcrt
        lock = msvcrt.locking
        calls = []

        def busy_first(handle, mode, length):
            calls.append(mode)
            if len(calls) == 1:
                raise OSError("fixture registry contention")
            return lock(handle, mode, length)

        with (patch.object(msvcrt, "locking", side_effect=busy_first),
              patch("mss_builds.sleep") as wait,
              patch("mss_universal.Peer") as launcher):
            result = self.issue_build_launch(router, "unregistered")
            launcher.assert_not_called()
        wait.assert_not_called()
        self.assertEqual(calls, [msvcrt.LK_NBLCK, msvcrt.LK_NBLCK])
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], "UNKNOWN_BUILD")
        self.assertEqual(len(router.closed_apps), 1)

    def test_registered_build_still_checks_executable_pin_before_launch(self):
        router, candidates = self.build_enabled_router()
        registry = router.catalog.build_registry("external")
        candidate = candidates / "guest.exe"
        candidate.write_bytes(b"registered inert candidate")
        build = registry.register(candidate, hashlib.sha256(candidate.read_bytes()).hexdigest())
        candidate.write_bytes(b"candidate pin no longer matches")
        with patch("mss_universal.Peer") as launcher:
            result = self.issue_build_launch(router, build["build_id"])
            launcher.assert_not_called()
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], "BUILD_HASH_MISMATCH")
        self.assertEqual(len(router.closed_apps), 1)
        app_id, = router.closed_apps
        self.assertTrue((router.root / app_id / "closure.json").is_file())
        self.assertTrue((router.root / app_id / "launch-failure.json").is_file())

    def test_environment_powershell_override_uses_catalog_digest_without_fallback(self):
        self.config["profiles"] = [
            {"profile": "external", "title": "External", "kind": "native", "access": "semantic"},
        ]
        self.config["launcher_sha256"] = hashlib.sha256(
            (self.repo / "MSS_MCP/tools/Start-MakepadMcp.ps1").read_bytes()).hexdigest()
        candidate = self.repo / "custom.exe"
        candidate.write_bytes(b"wrong runtime bytes")
        run = self.repo / "run"
        run.mkdir()
        with patch.dict(os.environ, {"MSS_PWSH_EXE": str(candidate)}):
            catalog = self.catalog()
            self.assertEqual(catalog.pwsh, candidate)
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                with catalog.prepare("external", run):
                    self.fail("PowerShell digest mismatch admitted launch")
        self.assertEqual(list(run.iterdir()), [])

    def test_relative_and_traversal_data_roots_are_rejected(self):
        for value in (Path("relative-state"), self.repo / ".." / "elsewhere"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Catalog(self.repo, self.python, data_root=value)


if __name__ == "__main__":
    unittest.main()
