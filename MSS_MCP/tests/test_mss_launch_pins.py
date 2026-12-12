"""Validate retained local launch pins using owned inert files on Windows."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_builds import BuildError
from mss_profiles import Catalog, EXPECTED_PROFILE_SHA256_ENV, hold_regular_read, local_directory, local_path


@unittest.skipUnless(sys.platform == "win32", "Windows sharing mode required")
class LaunchPinsTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mss-launch-pins-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.run = self.root / "run"
        self.run.mkdir()
        self.catalog = Catalog.__new__(Catalog)
        self.catalog.pwsh = self.root / "pwsh.exe"
        self.catalog.launcher = self.root / "launcher.ps1"
        self.catalog.pwsh.write_bytes(b"inert runtime fixture")
        self.catalog.launcher.write_bytes(b"# inert launcher fixture")
        self.catalog.pwsh_sha256 = self.digest(self.catalog.pwsh)
        self.catalog.launcher_sha256 = self.digest(self.catalog.launcher)
        self.catalog.entries = {"fixture": {"kind": "native"}}
        self.profile = self.run / "profile.json"
        self.catalog.prepare_native = self.fixture_profile

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def fixture_profile(self, *_args):
        self.profile.write_text(json.dumps({"fixture": True}), encoding="utf-8")
        digest = self.digest(self.profile)
        profile = {"working_directory": str(self.run / "work"), "session_root": str(self.run / "sessions"),
                   "app_executable": str(self.root / "fixture.exe"), "makepad_revision": "c" * 40,
                   "app_sha256": "a" * 64, "remote_sha256": "b" * 64}
        return self.catalog.plan(profile, self.profile, digest, {}, "read-only")

    def test_admitted_runtime_launcher_and_profile_are_readable_and_held_during_use(self):
        expected = {self.catalog.pwsh: self.catalog.pwsh_sha256,
                    self.catalog.launcher: self.catalog.launcher_sha256}
        with (patch.object(self.catalog, "prepare_onlyoffice", side_effect=AssertionError("unexpected adapter")) as adapter,
              self.catalog.prepare("fixture", self.run) as plan):
            adapter.assert_not_called()
            expected[self.profile] = plan.profile_sha256
            for path, digest in expected.items():
                with self.subTest(path=path.name):
                    self.assertEqual(self.digest(path), digest)
                    with self.assertRaises(PermissionError):
                        descriptor = os.open(path, os.O_WRONLY | os.O_BINARY)
                        os.close(descriptor)
        for path in expected:
            with self.subTest(released=path.name):
                descriptor = os.open(path, os.O_WRONLY | os.O_BINARY)
                os.close(descriptor)

    def test_visible_mode_is_bound_to_the_per_launch_profile_and_its_sha(self):
        self.catalog.prepare_native = Catalog.prepare_native.__get__(self.catalog)
        self.catalog.entries["fixture"]["access"] = "read-only"
        app, remote = (self.root / name for name in ("fixture.exe", "remote.exe"))
        app.write_bytes(b"inert guest")
        remote.write_bytes(b"inert remote")
        template = {"app_executable": str(app), "app_sha256": self.digest(app),
                    "remote_executable": str(remote), "remote_sha256": self.digest(remote),
                    "makepad_revision": "c" * 40, "visible_native_supported": True}
        self.catalog.native_template = lambda _: template.copy()
        for mode, options in (("hidden", {}), ("visible", {"launch_mode": "visible"})):
            with self.subTest(mode=mode):
                directory = self.root / mode
                directory.mkdir()
                with self.catalog.prepare("fixture", directory, **options) as plan:
                    profile = directory / "profile.json"
                    self.assertEqual(plan.launch_mode, mode)
                    self.assertEqual(json.loads(profile.read_bytes()).get("launch_mode"),
                                     "visible" if mode == "visible" else None)
                    self.assertEqual(plan.profile_sha256.lower(), self.digest(profile))
                    self.assertEqual(plan.env[EXPECTED_PROFILE_SHA256_ENV], plan.profile_sha256)
        self.assertIs(template["visible_native_supported"], True)
        self.assertNotIn("launch_mode", template)

    def test_visible_refuses_the_external_adapter_before_pin_or_preparation(self):
        self.catalog.entries["fixture"]["kind"] = "onlyoffice"
        with patch.object(self.catalog, "pin_launch_tools") as pin:
            with self.assertRaises(ValueError):
                with self.catalog.prepare("fixture", self.run, launch_mode="visible"):
                    self.fail("Visible was admitted for a different profile mechanism")
            pin.assert_not_called()
        self.assertEqual(list(self.run.iterdir()), [])

    def test_visible_requires_literal_profile_admission(self):
        self.catalog.prepare_native = Catalog.prepare_native.__get__(self.catalog)
        self.catalog.entries["fixture"]["access"] = "read-only"
        for field in ({}, {"visible_native_supported": False}, {"visible_native_supported": 1},
                      {"visible_native_supported": "true"}):
            with self.subTest(field=field):
                with patch.object(self.catalog, "native_template", return_value=field):
                    with self.assertRaises(ValueError):
                        with self.catalog.prepare("fixture", self.run, launch_mode="visible"):
                            self.fail("Unadmitted Visible profile was prepared")
                self.assertEqual(list(self.run.iterdir()), [])

    def test_retained_leaf_matches_admitted_unicode_name_and_releases_on_refusal(self):
        artifact = self.run / "Кадр-✓.png"
        artifact.write_bytes(b"owned fixture")
        admitted = Path(str(artifact)[0].lower() + str(artifact)[1:])
        with hold_regular_read(artifact, expected_path=admitted) as stream:
            self.assertEqual(stream.read(), b"owned fixture")
        with self.assertRaisesRegex(ValueError, "does not match the admitted path"):
            with hold_regular_read(artifact, expected_path=artifact.with_name("another.png")):
                self.fail("A different expected leaf was admitted")
        with artifact.open("r+b") as released:
            self.assertEqual(released.read(), b"owned fixture")

    def test_catalog_uses_the_exact_powershell_path_admitted_for_both_profile_kinds(self):
        configured = self.catalog.pwsh
        validated = self.root / "validated-pwsh.exe"
        validated.write_bytes(configured.read_bytes())

        def resolve(value, *, directory=False):
            if value == configured:
                return validated
            return local_path(value, directory=directory)

        @contextmanager
        def prepare_external(*_args):
            yield self.fixture_profile()

        self.catalog.prepare_onlyoffice = prepare_external
        for kind in ("native", "onlyoffice"):
            with self.subTest(kind=kind):
                self.catalog.entries["fixture"]["kind"] = kind
                self.run = self.root / kind
                self.run.mkdir()
                self.profile = self.run / "profile.json"
                with patch("mss_profiles.local_path", side_effect=resolve):
                    with self.catalog.prepare("fixture", self.run) as plan:
                        self.assertEqual(plan.command[0], str(validated))
                        self.assertEqual(plan.command[-2:], ["-Profile", str(self.profile)])
                self.assertEqual(self.catalog.pwsh, configured)

    def test_admission_rejects_opened_runtime_at_a_different_path_with_same_sha256(self):
        admitted = self.catalog.pwsh
        opened = self.root / "other-pwsh.exe"
        opened.write_bytes(admitted.read_bytes())
        self.assertEqual(self.digest(opened), self.catalog.pwsh_sha256)

        def redirect_runtime(path, **kwargs):
            return hold_regular_read(opened if path == admitted else path, **kwargs)

        with (patch("mss_profiles.hold_regular_read", side_effect=redirect_runtime),
              patch.object(self.catalog, "prepare_native", wraps=self.catalog.prepare_native) as prepare):
            with self.assertRaisesRegex(ValueError, "does not match the admitted path"):
                with self.catalog.prepare("fixture", self.run):
                    self.fail("The differently named runtime was admitted")
            prepare.assert_not_called()

        self.assertFalse(self.profile.exists())
        for path in (opened, self.catalog.launcher):
            with path.open("r+b") as stream:
                self.assertTrue(stream.read())

    def test_failed_admission_releases_earlier_verified_files_without_entering_prepare(self):
        self.catalog.pwsh_sha256 = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            with self.catalog.prepare("fixture", self.run):
                self.fail("Invalid runtime was admitted")
        self.assertFalse(self.profile.exists())
        descriptor = os.open(self.catalog.launcher, os.O_WRONLY | os.O_BINARY)
        os.close(descriptor)


    def test_launcher_pin_rejects_a_different_opened_path_with_the_same_digest(self):
        pwsh = shutil.which("pwsh.exe")
        if pwsh is None:
            self.skipTest("An admitted PowerShell on PATH is required for the executable pin fixture")
        launcher = Path(__file__).resolve().parents[1] / "tools" / "Start-MakepadMcp.ps1"
        expected, other = (self.root / folder / "Гость.exe" for folder in ("admitted", "different"))
        for path in (expected, other):
            path.parent.mkdir()
            path.write_bytes(b"inert identical executable fixture")
        environment = dict(os.environ, MSS_PIN_TEST_LAUNCHER=str(launcher), MSS_PIN_TEST_EXPECTED=str(expected),
                           MSS_PIN_TEST_OTHER=str(other), MSS_PIN_TEST_HASH=self.digest(expected))
        code = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($env:MSS_PIN_TEST_LAUNCHER, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'Launcher syntax failed.' }
function Get-Helper([string]$Name) {
    $node = $ast.Find({
        param($candidate)
        $candidate -is [Management.Automation.Language.FunctionDefinitionAst] -and $candidate.Name -ceq $Name
    }, $true)
    if ($null -eq $node) { throw "Missing helper $Name" }
    return $node
}
. ([scriptblock]::Create((Get-Helper 'Initialize-OwnedProcessInterop').Extent.Text))
Initialize-OwnedProcessInterop
$pinDefinition = Get-Helper 'Open-PinnedExecutable'
. ([scriptblock]::Create($pinDefinition.Extent.Text))
$driveCase = $env:MSS_PIN_TEST_EXPECTED.Substring(0, 1).ToLowerInvariant() + $env:MSS_PIN_TEST_EXPECTED.Substring(1)
$pin = Open-PinnedExecutable $driveCase $env:MSS_PIN_TEST_HASH
try {
    if ($pin.Position -ne 0) { throw 'Verified stream was not rewound.' }
    $lease = $null
    try { $lease = [IO.File]::OpenWrite($env:MSS_PIN_TEST_EXPECTED) }
    catch [IO.IOException] { }
    if ($null -ne $lease) {
        $lease.Dispose()
        throw 'Write share was granted while the executable pin was held.'
    }
} finally { $pin.Dispose() }

# Fault injection replaces only the open operation with another inert file.
$assignment = $pinDefinition.Body.Find({
    param($candidate)
    $candidate -is [Management.Automation.Language.AssignmentStatementAst] -and
        $candidate.Left.Extent.Text -ceq '$stream'
}, $true)
if ($null -eq $assignment) { throw 'Missing production stream open.' }
$origin = $pinDefinition.Extent.StartOffset
$start = $assignment.Right.Extent.StartOffset - $origin
$end = $assignment.Right.Extent.EndOffset - $origin
$definition = $pinDefinition.Extent.Text
. ([scriptblock]::Create($definition.Substring(0, $start) +
    '[IO.File]::OpenRead($env:MSS_PIN_TEST_OTHER)' + $definition.Substring($end)))
$wrong = $null
$refused = $false
try { $wrong = Open-PinnedExecutable $env:MSS_PIN_TEST_EXPECTED $env:MSS_PIN_TEST_HASH }
catch {
    if ($_.Exception.Message -notlike '*Opened file path does not match the admitted path*') { throw }
    $refused = $true
}
finally { if ($null -ne $wrong) { $wrong.Dispose() } }
if (-not $refused) { throw 'A differently located executable with the same digest was admitted.' }
foreach ($path in @($env:MSS_PIN_TEST_EXPECTED, $env:MSS_PIN_TEST_OTHER)) {
    $unlocked = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    $unlocked.Dispose()
}
'PIN_BINDING_PASS'
"""
        result = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", code],
                                env=environment, cwd=self.root, check=False, capture_output=True,
                                text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "PIN_BINDING_PASS")
        self.assertEqual(expected.read_bytes(), other.read_bytes())
        self.assertFalse(self.profile.exists())

    def test_validate_only_checks_supplied_profile_digest_before_parsing(self):
        pwsh = shutil.which("pwsh.exe")
        if pwsh is None:
            self.skipTest("An admitted PowerShell on PATH is required for -ValidateOnly")
        launcher = Path(__file__).resolve().parents[1] / "tools" / "Start-MakepadMcp.ps1"
        app = self.root / "app.exe"
        remote = self.root / "remote.exe"
        app.write_bytes(b"inert app bytes; the script is invoked only with -ValidateOnly")
        remote.write_bytes(b"inert Remote bytes")
        work = self.run / "work"
        sessions = self.run / "sessions"
        work.mkdir()
        sessions.mkdir()
        self.profile.write_text(json.dumps({
            "schema_version": 1, "id": "fixture", "admission": "TRUSTED_DEVELOPMENT",
            "makepad_revision": "a" * 40, "hidden_native_supported": True, "remote_supported": True,
            "app_executable": str(app), "app_sha256": self.digest(app),
            "remote_executable": str(remote), "remote_sha256": self.digest(remote),
            "working_directory": str(work), "session_root": str(sessions),
        }), encoding="utf-8")
        environment = dict(os.environ)
        environment.pop("MSS_EXPECTED_PROFILE_SHA256", None)
        command = [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                   str(launcher), "-Profile", str(self.profile), "-ValidateOnly"]

        def validate(expected=None):
            env = environment if expected is None else environment | {"MSS_EXPECTED_PROFILE_SHA256": expected}
            return subprocess.run(command, env=env, check=False, capture_output=True, text=True,
                                  timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)

        for expected in (None, self.digest(self.profile).lower(), self.digest(self.profile).upper()):
            with self.subTest(expected=expected):
                result = validate(expected)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"], "VALIDATED")
        for expected in ("", "not-a-digest", "0" * 64):
            with self.subTest(expected=expected):
                result = validate(expected)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("profile SHA-256", result.stderr)
        configuration = self.profile.read_bytes()
        exact = configuration.ljust(2 * 1024 * 1024, b" ")
        self.profile.write_bytes(exact)
        admitted = validate(self.digest(self.profile))
        self.assertEqual(admitted.returncode, 0, admitted.stderr)
        self.assertEqual(json.loads(admitted.stdout)["status"], "VALIDATED")

        self.profile.write_bytes(exact + b" ")
        refused = validate(self.digest(self.profile))
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("byte budget", refused.stderr)

        self.profile.write_bytes(b"this fixture intentionally is not JSON")
        rejected = validate("0" * 64)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("profile SHA-256 mismatch", rejected.stderr)

        self.profile.write_bytes(b"[" + configuration + b"]")
        wrapped = validate(self.digest(self.profile))
        self.assertEqual(wrapped.returncode, 1, wrapped.stdout)
        self.assertIn("Profile must be a JSON object", wrapped.stderr)
        self.assertEqual(wrapped.stdout, "")
        self.assertEqual(list(sessions.iterdir()), [])
        self.assertEqual(list(work.iterdir()), [])

    def test_native_launch_executable_path_limit_matches_powershell(self):
        pwsh = shutil.which("pwsh.exe")
        if pwsh is None:
            self.skipTest("An admitted PowerShell on PATH is required for the native path-limit fixture")
        launcher = Path(__file__).resolve().parents[1] / "tools" / "Start-MakepadMcp.ps1"
        parent = self.root / ("a" * 90) / ("b" * 60)
        parent.mkdir(parents=True)
        suffix = "\U0001f642.exe"
        executables = {}
        for units in (259, 260):
            overhead = len(f"{parent}\\{suffix}".encode("utf-16-le")) // 2
            executable = parent / ("x" * (units - overhead) + suffix)
            staging = Path("\\\\?\\" + str(executable))
            staging.write_bytes(b"inert executable fixture")
            self.addCleanup(staging.unlink, missing_ok=True)
            self.assertEqual(len(str(executable).encode("utf-16-le")) // 2, units)
            executables[units] = executable
        short, long = executables[259], executables[260]
        digest = hashlib.sha256(b"inert executable fixture").hexdigest()

        # Reuse the real preparation method rather than the setUp fixture override.
        self.catalog.prepare_native = Catalog.prepare_native.__get__(self.catalog)
        self.catalog.entries["fixture"]["access"] = "read-only"
        for name, app, remote in (("supported", short, short),
                                  ("app_executable", long, short),
                                  ("remote_executable", short, long)):
            with self.subTest(case=name):
                run = self.run / name
                run.mkdir()
                work, sessions = self.root / (name + "-work"), self.root / (name + "-sessions")
                work.mkdir()
                sessions.mkdir()
                profile = {
                    "schema_version": 1, "id": "fixture", "admission": "TRUSTED_DEVELOPMENT",
                    "makepad_revision": "a" * 40, "hidden_native_supported": True, "remote_supported": True,
                    "app_executable": str(app), "app_sha256": digest,
                    "remote_executable": str(remote), "remote_sha256": digest,
                    "working_directory": str(work), "session_root": str(sessions),
                }
                self.catalog.native_template = lambda _: dict(profile)
                if name == "supported":
                    with self.catalog.prepare("fixture", run) as plan:
                        self.assertEqual(plan.app_image, short)
                else:
                    with self.assertRaises(BuildError) as refused, self.catalog.prepare("fixture", run):
                        self.fail("MSS must refuse before returning a launcher command")
                    self.assertEqual(refused.exception.code, "LAUNCH_PATH_UNSUPPORTED")
                    self.assertIn(name, str(refused.exception))
                    self.assertNotIn(str(long), str(refused.exception))
                    self.assertEqual(list(run.iterdir()), [])

                self.profile.write_text(json.dumps(profile), encoding="utf-8")
                environment = dict(os.environ, MSS_EXPECTED_PROFILE_SHA256=self.digest(self.profile))
                command = [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                           str(launcher), "-Profile", str(self.profile)]
                # The refusals also exercise the regular launcher entry point. The files are inert.
                modes = (("-ValidateOnly",),) if name == "supported" else (("-ValidateOnly",), ())
                for mode in modes:
                    result = subprocess.run([*command, *mode], env=environment, cwd=self.root, check=False,
                                            capture_output=True, text=True, timeout=15,
                                            creationflags=subprocess.CREATE_NO_WINDOW)
                    if name == "supported":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)["status"], "VALIDATED")
                    else:
                        self.assertEqual(result.returncode, 1, result.stdout)
                        self.assertIn("LAUNCH_PATH_UNSUPPORTED", result.stderr)
                        self.assertNotIn(str(long), result.stderr)
                        self.assertEqual(result.stdout, "")
                    self.assertEqual(list(work.iterdir()), [])
                    self.assertEqual(list(sessions.iterdir()), [])

    def test_local_path_refuses_static_junction_ancestor_without_touching_target(self):
        pwsh = shutil.which("pwsh.exe")
        if pwsh is None:
            self.skipTest("An admitted PowerShell on PATH is required for the Windows junction fixture")
        target = self.root / "ordinary"
        target.mkdir()
        marker = target / "marker.txt"
        marker.write_bytes(b"owned fixture")
        junction = self.root / "fixture-junction"
        self.assertEqual(local_path(marker), marker)
        self.assertEqual(local_directory(target), target)
        env = dict(os.environ, MSS_PIN_TEST_LINK=str(junction), MSS_PIN_TEST_TARGET=str(target))
        try:
            subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                            "New-Item -ItemType Junction -Path $env:MSS_PIN_TEST_LINK "
                            "-Target $env:MSS_PIN_TEST_TARGET -ErrorAction Stop | Out-Null"],
                           env=env, check=True, capture_output=True, timeout=15,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertTrue(junction.is_junction())
            self.assertEqual(junction.resolve(strict=True), target)
            with self.assertRaisesRegex(ValueError, "Reparse paths cannot be admitted"):
                local_path(junction / marker.name)
            with self.assertRaisesRegex(ValueError, "Reparse paths cannot be admitted"):
                local_directory(junction / "new", create=True)
        finally:
            if junction.is_junction() and junction.resolve(strict=True) == target:
                junction.rmdir()
        self.assertFalse(junction.exists())
        self.assertEqual(list(target.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b"owned fixture")
