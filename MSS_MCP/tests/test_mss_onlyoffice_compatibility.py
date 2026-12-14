"""Retain the contract for an operator-pinned external read-only adapter."""

from contextlib import contextmanager, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mss_test_fixtures import add_owned_directory_cleanup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_builds import BuildError
from mss_profiles import (
    Catalog, FixtureCleanupUnconfirmed, FixtureLifecycleEvidenceMissing, hold_pinned, hold_regular_read,
)
import mss_universal as mss
from mss_universal import App, ToolFailure


ADAPTER = """\
from contextlib import contextmanager
import json

def read_config(base):
    return json.loads((base / "integration.json").read_bytes())

def load_fixture(base, expected):
    from hashlib import sha256
    data = (base / "fixture.json").read_bytes()
    if sha256(data).hexdigest() != expected:
        raise ValueError("Unexpected synthetic fixture pin")
    return json.loads(data)

def stage_profile(base, run, config):
    for name in ("work", "sessions"):
        (run / name).mkdir()
    mode = config.get("stage_mode", "noncanonical")
    staged = run / "adapter-profile.json"
    if mode == "canonical":
        staged = run / "profile.json"
    if mode == "case-alias":
        staged = run / "Profile.JSON"
    if mode == "outside":
        staged = base / "adapter-profile.json"
    if mode == "conflict":
        (run / "profile.json").write_bytes(b'{"keep":"original"}')
    staged.write_text(json.dumps({
        "app_executable": config["app_executable"],
        "app_sha256": config["app_sha256"],
        "remote_sha256": config["remote_sha256"],
        "makepad_revision": config["makepad_revision"],
        "working_directory": str(run / "work"),
        "session_root": str(run / "sessions"),
    }), encoding="utf-8")
    return staged

@contextmanager
def loopback_fixture(fixture, directory, evidence):
    # This fixture reserves no port and starts no process.
    directory.mkdir()
    try:
        yield fixture
    finally:
        mode = fixture.get("teardown_mode")
        evidence["fixture_listeners_closed"] = mode != "unconfirmed"
        if mode in ("error", "exit-error"):
            raise RuntimeError("synthetic teardown failure after setting the flag")

def isolated_environment(run, endpoints):
    if endpoints.get("teardown_mode") in ("error", "setup-error"):
        raise ValueError("synthetic setup failure before the launcher")
    return {"MSS_FIXTURE_MARKER": endpoints["marker"], "mss_expected_profile_sha256": "fixture alias"}
"""


@unittest.skipUnless(sys.platform == "win32", "Windows launch admission required")
class OnlyOfficeCompatibilityTests(unittest.TestCase):
    def prepare_fixture(self, stage_mode="noncanonical", *, teardown_mode="verified", bootstrap_source=None,
                        diagnostic_submit=None):
        fixture = tempfile.TemporaryDirectory(prefix="mss-onlyoffice-adapter-")
        add_owned_directory_cleanup(self, fixture)
        root = Path(fixture.name).resolve()
        runtime = root / "runtime"
        tools = root / "MSS_MCP" / "tools"
        profiles = root / "MSS_MCP" / "profiles"
        adapter_dir = profiles / "adapter"
        for directory in (runtime, tools, adapter_dir):
            directory.mkdir(parents=True)
        python, pwsh = runtime / "python.exe", runtime / "pwsh.exe"
        launcher = tools / "Start-MakepadMcp.ps1"
        for path in (python, pwsh, launcher):
            path.write_bytes(b"inert fixture, never executed")
        bootstrap = adapter_dir / "bootstrap.py"
        bootstrap.write_bytes(ADAPTER.encode("utf-8") if bootstrap_source is None else bootstrap_source)
        fixture_data = adapter_dir / "fixture.json"
        fixture_data.write_text(json.dumps({"marker": "synthetic", "teardown_mode": teardown_mode}), encoding="utf-8")
        integration = adapter_dir / "integration.json"
        integration.write_text(json.dumps({
            "launcher": str(launcher), "pwsh_executable": str(pwsh),
            "fixture_sha256": self.digest(fixture_data), "stage_mode": stage_mode,
            "app_executable": str(root / "unused-guest.exe"), "app_sha256": "a" * 64,
            "remote_sha256": "b" * 64, "makepad_revision": "c" * 40,
        }), encoding="utf-8")
        entry = {"profile": "external-fixture", "title": "External adapter fixture",
                 "kind": "onlyoffice", "access": "read-only",
                 "bootstrap_file": str(bootstrap.relative_to(root)),
                 "bootstrap_sha256": self.digest(bootstrap),
                 "integration_sha256": self.digest(integration)}
        (profiles / "local.apps.json").write_text(json.dumps({
            "schema_version": 1, "launcher_sha256": self.digest(launcher),
            "pwsh_executable": str(pwsh), "pwsh_sha256": self.digest(pwsh),
            "profiles": [entry],
        }), encoding="utf-8")
        run = root / "run"
        run.mkdir()
        with patch.dict(os.environ):
            os.environ.pop("MSS_PWSH_EXE", None)
            catalog = Catalog(root, python, diagnostic_submit=diagnostic_submit)
        return catalog, run, launcher

    def test_operator_pinned_read_only_adapter_retains_profile_and_cleanup_contract(self):
        catalog, run, launcher = self.prepare_fixture()
        entry = catalog.entries["external-fixture"]
        self.assertEqual(catalog.apps(), [{"profile": "external-fixture", "title": entry["title"],
                                           "access": "read-only"}])
        with self.assertRaises(BuildError) as refused:
            with catalog.prepare("external-fixture", run, "build_fixture"):
                self.fail("External read-only adapter was admitted for dynamic builds")
        self.assertEqual(refused.exception.code, "BUILDS_DISABLED")
        self.assertEqual(list(run.iterdir()), [])

        staged = run / "adapter-profile.json"
        canonical = run / "profile.json"
        lifecycle = run / "fixture-lifecycle.json"
        with catalog.prepare("external-fixture", run) as plan:
            self.assertEqual(plan.access, "read-only")
            self.assertIsNone(plan.build_id)
            self.assertEqual(plan.command[-4:], ["-File", str(launcher), "-Profile", str(canonical)])
            self.assertEqual(plan.cwd.parent / "profile.json", canonical)
            self.assertEqual(plan.profile_sha256, self.digest(canonical).upper())
            self.assertEqual(canonical.read_bytes(), staged.read_bytes())
            self.assertEqual(plan.env, {"MSS_FIXTURE_MARKER": "synthetic",
                                        "MSS_EXPECTED_PROFILE_SHA256": plan.profile_sha256})
            self.assertFalse(lifecycle.exists())
        self.assertEqual(json.loads(lifecycle.read_bytes()), {"fixture_listeners_closed": True})

    def test_oversized_bootstrap_stops_at_one_byte_over_budget_before_compile(self):
        budget = 2 * 1024 * 1024
        source = ADAPTER.encode("utf-8").ljust(budget + 1, b" ")
        catalog, run, _ = self.prepare_fixture(bootstrap_source=source)
        entry = catalog.entries["external-fixture"]
        bootstrap = catalog.repo_file(entry["bootstrap_file"])
        self.assertEqual(entry["bootstrap_sha256"], hashlib.sha256(source).hexdigest())
        requested = []

        @contextmanager
        def observe_bootstrap(path, **options):
            with hold_regular_read(path, **options) as stream:
                if path == bootstrap:
                    self.assertEqual(options, {"expected_path": bootstrap})
                    observed = Mock(wraps=stream)
                    try:
                        yield observed
                    finally:
                        requested.extend(call.args for call in observed.read.call_args_list)
                else:
                    yield stream

        with (patch("mss_profiles.hold_regular_read", side_effect=observe_bootstrap),
              patch("mss_profiles.compile", create=True,
                    side_effect=AssertionError("Oversized bootstrap reached compilation")) as compile_source,
              self.assertRaisesRegex(ValueError, "ONLYOFFICE adapter bootstrap exceeds the MSS byte budget")):
            with catalog.prepare("external-fixture", run):
                self.fail("Oversized bootstrap returned a launch plan")
        compile_source.assert_not_called()
        self.assertEqual(requested, [(budget + 1,)])
        self.assertEqual(list(run.iterdir()), [])

    def test_bootstrap_at_byte_limit_compiles_exact_verified_bytes(self):
        budget = 2 * 1024 * 1024
        source = ADAPTER.encode("utf-8").ljust(budget, b" ")
        catalog, run, _ = self.prepare_fixture(bootstrap_source=source)
        path = catalog.repo_file(catalog.entries["external-fixture"]["bootstrap_file"])
        with patch("mss_profiles.compile", create=True, wraps=compile) as compile_source:
            with catalog.prepare("external-fixture", run) as plan:
                self.assertEqual(plan.access, "read-only")
                self.assertEqual(plan.env["MSS_FIXTURE_MARKER"], "synthetic")
        self.assertEqual(compile_source.call_count, 1)
        actual_source, filename, mode = compile_source.call_args.args
        self.assertEqual((filename, mode), (str(path), "exec"))
        self.assertTrue(actual_source == source)
        evidence = json.loads((run / "fixture-lifecycle.json").read_bytes())
        self.assertEqual(evidence, {"fixture_listeners_closed": True})

    def test_bootstrap_with_wrong_digest_is_refused_before_compilation(self):
        catalog, run, _ = self.prepare_fixture()
        entry = catalog.entries["external-fixture"]
        bootstrap = catalog.repo_file(entry["bootstrap_file"])
        with bootstrap.open("ab") as stream:
            stream.write(b"\n# changed after admission\n")
        with (patch("mss_profiles.compile", create=True,
                    side_effect=AssertionError("Unverified bootstrap reached compilation")) as compile_source,
              self.assertRaisesRegex(ValueError, "SHA-256 mismatch: bootstrap.py")):
            with catalog.prepare("external-fixture", run):
                self.fail("A bootstrap with a wrong digest returned a launch plan")
        compile_source.assert_not_called()
        self.assertEqual(list(run.iterdir()), [])

    def test_verified_fixture_teardown_can_be_recorded_after_diagnostic_write_failure(self):
        catalog, run, _ = self.prepare_fixture()
        app = App("external-fixture", "app_fixture", run)
        app.plan = app.stack.enter_context(catalog.prepare(app.profile, run))

        with (patch("mss_profiles.write_object", side_effect=OSError("synthetic evidence write")) as write,
              patch.object(app.stack, "close", wraps=app.stack.close) as close):
            with self.assertRaises(ToolFailure):
                app.close()
            write.assert_called_once_with(run / "fixture-lifecycle.json", {"fixture_listeners_closed": True})
            self.assertEqual(app.record()["cleanup_reason"], "FIXTURE_LIFECYCLE_EVIDENCE_NOT_WRITTEN")
            self.assertEqual(app.state, "CLEANUP_PENDING")
            self.assertEqual(app.reconcile_cleanup()["state"], "FAILED_CLOSED")
            close.assert_called_once_with()

        [recheck] = run.glob("cleanup-recheck-*.json")
        self.assertIs(json.loads(recheck.read_bytes())["fixture_listeners_closed"], True)
        self.assertFalse((run / "fixture-lifecycle.json").exists())

    def test_missing_fixture_proof_or_teardown_error_cannot_reconcile_to_closed(self):
        for mode in ("unconfirmed", "exit-error"):
            with self.subTest(mode=mode):
                catalog, run, _ = self.prepare_fixture(teardown_mode=mode)
                app = App("external-fixture", "app_fixture", run)
                app.plan = app.stack.enter_context(catalog.prepare(app.profile, run))
                with patch.object(app.stack, "close", wraps=app.stack.close) as close:
                    with self.assertRaises(ToolFailure):
                        app.close()
                    self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
                    self.assertEqual(app.record()["cleanup_reason"], "RESOURCE_RELEASE_UNCONFIRMED")
                    close.assert_called_once_with()
                lifecycle = json.loads((run / "fixture-lifecycle.json").read_bytes())
                self.assertIs(lifecycle["fixture_listeners_closed"], False)

    def test_setup_failure_with_unconfirmed_fixture_exit_stays_pending(self):
        catalog, run, _ = self.prepare_fixture(teardown_mode="error")
        app = App("external-fixture", "app_fixture", run / "app")

        with (patch("mss_universal.Peer") as peer,
              patch("mss_profiles.write_object", side_effect=TypeError("synthetic evidence encoding"))):
            with self.assertRaises(FixtureCleanupUnconfirmed):
                app.start(catalog)
            peer.assert_not_called()

        with self.assertRaises(ToolFailure):
            app.close()
        result = app.reconcile_cleanup()
        self.assertEqual(result["state"], "CLEANUP_PENDING")
        self.assertEqual(result["cleanup_reason"], "RESOURCE_RELEASE_UNCONFIRMED")
        self.assertFalse((app.directory / "fixture-lifecycle.json").exists())

    def test_closed_or_missing_stderr_cannot_hide_unconfirmed_fixture_cleanup(self):
        class BrokenDiagnostic:
            def write(self, _message):
                raise BrokenPipeError("synthetic stderr failure")

        for stderr in (BrokenDiagnostic(), None):
            with self.subTest(stderr=type(stderr).__name__):
                submit = Mock(wraps=stderr.write) if stderr is not None else None
                catalog, run, _ = self.prepare_fixture(teardown_mode="error", diagnostic_submit=submit)
                app = App("external-fixture", "app_fixture", run / "app")
                with (patch("mss_universal.Peer") as peer,
                      patch("mss_profiles.write_object", side_effect=TypeError("synthetic report error")) as write,
                      patch.object(sys, "stderr", stderr), redirect_stdout(StringIO()) as stdout):
                    with self.assertRaises(FixtureCleanupUnconfirmed):
                        app.start(catalog)
                    peer.assert_not_called()
                    write.assert_called_once_with(app.directory / "fixture-lifecycle.json",
                                                  {"fixture_listeners_closed": False})
                self.assertEqual(stdout.getvalue(), "")
                if submit is not None:
                    submit.assert_called_once_with(
                        "[mss] Unable to record unconfirmed ONLYOFFICE fixture exit.")
                self.assertFalse(app.launcher_start_attempted)
                with self.assertRaises(ToolFailure) as pending:
                    app.close()
                self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                result = app.reconcile_cleanup()
                self.assertEqual(result["state"], "CLEANUP_PENDING")
                self.assertEqual(result["cleanup_reason"], "RESOURCE_RELEASE_UNCONFIRMED")
                self.assertFalse((app.directory / "fixture-lifecycle.json").exists())

    def test_full_stderr_pipe_does_not_hold_unconfirmed_fixture_cleanup(self):
        catalog, run, _ = self.prepare_fixture(teardown_mode="error")
        app = App("external-fixture", "app_fixture", run / "app")
        direct_write, returned = Event(), Event()
        failures = []
        read_fd, write_fd = os.pipe()

        class PipeDiagnostic:
            encoding = "utf-8"

            def fileno(self):
                return write_fd

            def write(self, message):
                direct_write.set()
                return os.write(write_fd, message.encode(self.encoding))

        def start():
            try:
                app.start(router.catalog)
            except Exception as error:
                failures.append(error)
            finally:
                returned.set()

        with (os.fdopen(read_fd, "rb", buffering=0) as reader,
              os.fdopen(write_fd, "wb", buffering=0)):
            os.set_blocking(write_fd, False)
            written = 0
            for chunk in (b"x" * 1024, b"x"):
                while written < 256 * 1024:
                    try:
                        count = os.write(write_fd, chunk)
                    except BlockingIOError:
                        break
                    if not count:
                        break
                    written += count
                else:
                    self.fail("The private stderr pipe did not reach its limit.")
            self.assertGreater(written, 0)
            os.set_blocking(write_fd, True)

            stderr = PipeDiagnostic()
            diagnostics = mss.StdioDiagnostics(stderr)
            self.assertIsNotNone(diagnostics.worker)
            with (patch.object(mss, "_stdio_diagnostics", diagnostics),
                  patch.object(diagnostics, "submit", wraps=diagnostics.submit) as submitted,
                  patch.dict(os.environ, MSS_DATA_ROOT=str(catalog.repo)),
                  patch.object(sys, "stderr", stderr),
                  patch("mss_universal.Peer") as peer,
                  patch("mss_profiles.write_object", side_effect=TypeError("synthetic report error")) as write,
                  redirect_stdout(StringIO()) as stdout):
                os.environ.pop("MSS_PWSH_EXE", None)
                router = mss.Router(catalog.repo)
                worker = Thread(target=start, daemon=True)
                worker.start()
                try:
                    if not returned.wait(2):
                        self.assertTrue(direct_write.is_set(), "The fixture did not reach diagnostics.")
                        self.fail("The adapter waited on the full stderr pipe.")
                    self.assertFalse(direct_write.is_set())
                    self.assertEqual(len(failures), 1)
                    self.assertIsInstance(failures[0], FixtureCleanupUnconfirmed)
                    submitted.assert_called_once_with(
                        "[mss] Unable to record unconfirmed ONLYOFFICE fixture exit.")
                    peer.assert_not_called()
                    write.assert_called_once_with(app.directory / "fixture-lifecycle.json",
                                                  {"fixture_listeners_closed": False})
                    self.assertEqual(stdout.getvalue(), "")
                finally:
                    reader.close()
                    worker.join(timeout=3)
                    diagnostics.finish()
                    self.assertFalse(worker.is_alive(), "The fixture's startup thread did not exit.")
            self.assertFalse(diagnostics.worker.is_alive(), "The private diagnostic writer did not exit.")

        self.assertFalse(app.launcher_start_attempted)
        with self.assertRaises(ToolFailure) as pending:
            app.close()
        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
        result = app.reconcile_cleanup()
        self.assertEqual(result["state"], "CLEANUP_PENDING")
        self.assertEqual(result["cleanup_reason"], "RESOURCE_RELEASE_UNCONFIRMED")
        self.assertFalse((app.directory / "fixture-lifecycle.json").exists())

    def test_setup_refusal_with_confirmed_fixture_exit_can_settle(self):
        catalog, run, _ = self.prepare_fixture(teardown_mode="setup-error")
        app = App("external-fixture", "app_fixture", run / "app")
        app.startup_failed = True
        with patch("mss_universal.Peer") as peer:
            with self.assertRaisesRegex(ValueError, "synthetic setup failure"):
                app.start(catalog)
            peer.assert_not_called()

        self.assertFalse(app.launcher_start_attempted)
        self.assertEqual(app.close()["state"], "FAILED_CLOSED")
        evidence = json.loads((app.directory / "fixture-lifecycle.json").read_bytes())
        self.assertEqual(evidence, {"fixture_listeners_closed": True})

    def test_setup_refusal_with_unwritten_exit_evidence_can_be_rechecked(self):
        catalog, run, _ = self.prepare_fixture(teardown_mode="setup-error")
        app = App("external-fixture", "app_fixture", run / "app")
        app.startup_failed = True
        with (patch("mss_universal.Peer") as peer,
              patch("mss_profiles.write_object", side_effect=OSError("synthetic evidence write")) as write):
            with self.assertRaises(FixtureLifecycleEvidenceMissing):
                app.start(catalog)
            peer.assert_not_called()
            write.assert_called_once_with(app.directory / "fixture-lifecycle.json", {"fixture_listeners_closed": True})

        self.assertFalse(app.launcher_start_attempted)
        self.assertFalse((app.directory / "fixture-lifecycle.json").exists())
        with self.assertRaises(ToolFailure) as pending:
            app.close()
        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
        self.assertEqual(app.record()["cleanup_reason"], "FIXTURE_LIFECYCLE_EVIDENCE_NOT_WRITTEN")
        self.assertEqual(app.reconcile_cleanup()["state"], "FAILED_CLOSED")
        [proof] = app.directory.glob("cleanup-recheck-*.json")
        self.assertIs(json.loads(proof.read_bytes())["fixture_listeners_closed"], True)

    def test_failed_final_profile_pin_preserves_confirmed_fixture_cleanup(self):
        catalog, run, _ = self.prepare_fixture()
        app = App("external-fixture", "app_fixture", run / "app")
        app.startup_failed = True

        def verify(path, digest):
            if path == app.directory / "profile.json":
                raise ValueError("synthetic final profile pin refusal")
            return hold_pinned(path, digest)

        with (patch("mss_profiles.hold_pinned", side_effect=verify) as pins,
              patch("mss_universal.Peer") as peer):
            with self.assertRaisesRegex(ValueError, "synthetic final profile pin refusal"):
                app.start(catalog)
            peer.assert_not_called()
            self.assertEqual(pins.call_args.args[0], app.directory / "profile.json")

        self.assertEqual(app.close()["state"], "FAILED_CLOSED")
        evidence = json.loads((app.directory / "fixture-lifecycle.json").read_bytes())
        self.assertEqual(evidence, {"fixture_listeners_closed": True})

    def test_adapter_already_using_canonical_profile_keeps_it(self):
        catalog, run, _launcher = self.prepare_fixture("canonical")
        canonical = run / "profile.json"
        with catalog.prepare("external-fixture", run) as plan:
            self.assertEqual(Path(plan.command[-1]), canonical)
            self.assertEqual(plan.profile_sha256, self.digest(canonical).upper())
        self.assertFalse((run / "adapter-profile.json").exists())

    def test_adapter_profile_case_alias_is_pinned_and_passed_with_opened_spelling(self):
        catalog, run, _launcher = self.prepare_fixture("case-alias")
        staged = run / "Profile.JSON"
        with catalog.prepare("external-fixture", run) as plan:
            self.assertEqual(plan.command[-2:], ["-Profile", str(staged)])
            self.assertEqual(plan.profile_sha256, self.digest(staged).upper())
            with self.assertRaises(PermissionError):
                with staged.open("r+b"):
                    self.fail("The staged profile was not held during use")
        self.assertEqual(json.loads((run / "fixture-lifecycle.json").read_bytes()),
                         {"fixture_listeners_closed": True})

    def test_existing_conflicting_canonical_profile_is_preserved(self):
        catalog, run, _launcher = self.prepare_fixture("conflict")
        with self.assertRaisesRegex(ValueError, "canonical"):
            with catalog.prepare("external-fixture", run):
                self.fail("Conflicting profile should not be admitted")
        self.assertEqual((run / "profile.json").read_bytes(), b'{"keep":"original"}')
        self.assertTrue((run / "adapter-profile.json").is_file())
        self.assertFalse((run / "fixture").exists())

    def test_staged_profile_outside_run_is_refused_before_fixture_setup(self):
        catalog, run, _launcher = self.prepare_fixture("outside")
        with self.assertRaisesRegex(ValueError, "launch directory"):
            with catalog.prepare("external-fixture", run):
                self.fail("Outside profile should not be admitted")
        self.assertFalse((run / "profile.json").exists())
        self.assertFalse((run / "fixture").exists())

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
