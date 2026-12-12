"""Prepare reviewed app profiles for the existing MSS Makepad launcher."""

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from types import ModuleType


CATALOG_PATH = Path("MSS_MCP/profiles/local.apps.json")
LAUNCHER_PATH = Path("MSS_MCP/tools/Start-MakepadMcp.ps1")
EXPECTED_PROFILE_SHA256_ENV = "MSS_EXPECTED_PROFILE_SHA256"
DOCUMENT_OUTPUT_ENV = "MSS_DOCUMENT_OUTPUT_DIR"
EXPLORER_ENV = "MSS_EXPLORER_EXE"
EXPLORER_DIGEST_ENV = "MSS_EXPLORER_SHA256"
LAUNCH_MODES = ("hidden", "visible")
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_LAUNCH_PROFILE_BYTES = 2 * 1024 * 1024
MAX_ONLYOFFICE_BOOTSTRAP_BYTES = 2 * 1024 * 1024
SYSTEM_KEYS = (
    "SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "OS", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS",
)


PROFILE_LAUNCH_ENV = {
    "ai-cad": {
        "AI_REVIT_ACADSHARP_DOTNET": "path",
        "AI_REVIT_ACADSHARP_DOTNET_SHA256": "sha256",
        "AI_REVIT_ACADSHARP_WORKER": "path",
        "AI_REVIT_ACADSHARP_WORKER_SHA256": "sha256",
        "AI_REVIT_FILE_ROOTS": "work_directory",
        "AI_REVIT_IMPORT_ROOTS": "work_directory",
    },
}


@dataclass(frozen=True)
class LaunchPlan:
    command: list[str]
    cwd: Path
    env: dict[str, str]
    session_root: Path
    app_image: Path
    app_sha256: str
    remote_sha256: str
    makepad_revision: str
    profile_sha256: str
    access: str
    build_id: str | None = None
    allowed_press_paths: tuple[str, ...] = ()
    launch_mode: str = "hidden"


def local_path(value, *, directory=False):
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("A local absolute Windows path is required")
    for part in (path, *path.parents):
        attributes = getattr(part.lstat(), "st_file_attributes", 0)
        if part.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Reparse paths cannot be admitted")
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"Unexpected path type: {path.name}")
    return path.resolve(strict=True)


def local_directory(value, *, create=False):
    """Validate existing ancestors before optionally creating private runtime paths."""
    path = Path(value)
    if (not path.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", path.drive)
            or any(part == ".." or ":" in part or part.endswith((".", " "))
                   for part in path.parts[1:])):
        raise ValueError("A local absolute runtime directory is required")
    for part in (*reversed(path.parents), path):
        try:
            local_path(part, directory=True)
        except FileNotFoundError:
            if not create:
                return path
            part.mkdir(exist_ok=True)
            local_path(part, directory=True)
    return local_path(path, directory=True)


def _read_bounded_bytes(stream, limit, description):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{description} exceeds the MSS byte budget.")
    return data


def read_profile_bytes(path):
    with hold_regular_read(path, expected_path=path) as stream:
        return _read_bounded_bytes(stream, MAX_LAUNCH_PROFILE_BYTES, "Launch profile")


def read_pinned_profile(path, expected):
    data = read_profile_bytes(path)
    verify_digest(path, hashlib.sha256(data).hexdigest(), expected)
    return data


def check_pin(path, expected):
    with hold_pinned(path, expected):
        pass


def _verify_opened_path(kernel, handle, expected_path):
    final_name = kernel.GetFinalPathNameByHandleW
    final_name.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_name.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = final_name(handle, buffer, len(buffer), 0)  # normalized DOS path
    if length == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buffer):
        raise ValueError("The opened file path exceeds the Windows path budget")
    opened = buffer.value.removeprefix("\\\\?\\")
    expected = str(expected_path).removeprefix("\\\\?\\")
    # The drive letter is insensitive to case. Directory entries can be case-sensitive.
    if (not re.match(r"^[A-Za-z]:\\", expected) or opened[:2].upper() != expected[:2].upper()
            or opened[2:] != expected[2:]):
        raise ValueError("The opened file does not match the admitted path")


@contextmanager
def hold_regular_read(path, *, share_updates=False, share_delete=False, expected_path=None):
    """Open one regular leaf for bounded or pinned reads without inheriting the handle."""
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    # An observation can coexist with the owner's writes and deletion.
    share = 7 if share_updates else 1  # FILE_SHARE_READ, optionally WRITE | DELETE.
    if share_delete:
        share |= 4  # Allow a publisher to request delete access for a rename.
    handle = create_file(str(path), 0x80000000, share, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        kernel.CloseHandle(handle)
        raise
    try:
        stream = os.fdopen(descriptor, "rb")
    except OSError:
        os.close(descriptor)
        raise
    with stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Unexpected pinned file type: {path.name}")
        if expected_path is not None:
            _verify_opened_path(kernel, handle, expected_path)
        yield stream


class _FileRenameInfo(ctypes.Structure):
    _fields_ = [
        ("replace_if_exists", wintypes.DWORD),  # union containing BOOLEAN or Flags
        ("root_directory", wintypes.HANDLE),
        ("name_length", wintypes.DWORD),
        ("name", wintypes.WCHAR * 1),
    ]


def _set_file_information(kernel, handle, kind, info):
    set_info = kernel.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    if not set_info(handle, kind, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())


def _rename_opened_file(kernel, handle, destination, replace):
    name = str(destination).encode("utf-16-le")
    name_offset = _FileRenameInfo.name.offset
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(_FileRenameInfo), name_offset + len(name) + 2))
    info = _FileRenameInfo.from_buffer(buffer)
    info.replace_if_exists = int(replace)
    info.name_length = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + name_offset, name, len(name))
    _set_file_information(kernel, handle, 3, buffer)  # FileRenameInfo


def publish_staged_file(staging, destination, payload, *, replace):
    """Publish one newly created file, retaining its handle across write, rename and failure."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_WRITE | DELETE, exclusive sharing, CREATE_NEW, OPEN_REPARSE_POINT.
    handle = create_file(str(staging), 0x40010000, 0, None, 1, 0x00200080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    verified = False
    try:
        _verify_opened_path(kernel, handle, staging)
        verified = True
        write_file = kernel.WriteFile
        write_file.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        write_file.restype = wintypes.BOOL
        written = wintypes.DWORD()
        if not write_file(handle, payload, len(payload), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != len(payload):
            raise OSError("Incomplete staged evidence write.")
        _rename_opened_file(kernel, handle, destination, replace)
    except (OSError, ValueError) as error:
        if verified:
            try:
                # A lost result might have moved this handle to the published name.
                _verify_opened_path(kernel, handle, staging)
                _set_file_information(kernel, handle, 4, ctypes.c_ubyte(1))  # FileDispositionInfo
            except (OSError, ValueError):
                error.add_note("The staged evidence could not be safely discarded.")
        raise
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def hold_pinned(path, expected):
    """Verify the opened path and digest while disallowing write/delete sharing."""
    with hold_regular_read(path, expected_path=path) as stream:
        verify_digest(path, hashlib.file_digest(stream, "sha256").hexdigest(), expected)
        yield


def verify_digest(path, actual, expected):
    if not isinstance(expected, str) or actual != expected.lower():
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def decode_object(data):
    value = json.loads(data.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def write_object(path, value, *, max_profile_size=False):
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if max_profile_size and len(data) > MAX_LAUNCH_PROFILE_BYTES:
        raise ValueError("Launch profile exceeds the MSS byte budget.")
    with path.open("xb") as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest().upper()


def isolated_environment(run):
    env = {key: os.environ[key] for key in SYSTEM_KEYS if key in os.environ}
    windows = Path(env["SystemRoot"])
    env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    home, local, roaming, temp = (run / "profile" / name for name in (
        "home", "local", "roaming", "temp",
    ))
    for path in (home, local, roaming, temp):
        path.mkdir(parents=True)
    env.update({
        "USERPROFILE": str(home), "HOME": str(home), "HOMEDRIVE": home.drive,
        "HOMEPATH": str(home)[len(home.drive):], "LOCALAPPDATA": str(local),
        "APPDATA": str(roaming), "TEMP": str(temp), "TMP": str(temp),
    })
    return env


def runtime_data_root(program, explicit=None):
    if explicit is not None:
        return local_directory(explicit)
    if all((program / name).is_file() for name in (
            "Cargo.toml", "MSS_Desktop/Cargo.toml", "MSS_MCP/tools/mss_universal.py")):
        return local_directory(program)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise ValueError("Set MSS_DATA_ROOT to an absolute local data directory.")
    return local_directory(Path(local) / "Makepad SandStudio")


class FixtureCleanupUnconfirmed(RuntimeError):
    """The reviewed adapter did not establish that its listeners exited."""


class FixtureLifecycleEvidenceMissing(OSError):
    """The adapter reported closure after a normal exit, but its report could not be written."""


class CatalogTooLarge(ValueError):
    """The local operator catalog exceeds its startup input limit."""


class Catalog:
    def __init__(self, repo: Path, python: Path, data_root: Path | None = None, *, diagnostic_submit=None):
        self._diagnostic_submit = diagnostic_submit
        self.repo = local_path(repo, directory=True)
        self._data_root = self.repo if data_root is None else local_directory(data_root)
        python = local_path(python)
        catalog_path = self.data_root / CATALOG_PATH
        local_directory(catalog_path.parent)
        try:
            admitted = local_path(catalog_path)
            if admitted != catalog_path:
                raise ValueError("The operator catalog path changed during admission")
            # Read through the verified handle and release it before decoding.
            with hold_regular_read(catalog_path, expected_path=admitted) as stream:
                data = stream.read(MAX_CATALOG_BYTES + 1)
            if len(data) > MAX_CATALOG_BYTES:
                raise CatalogTooLarge("Catalog exceeds the MSS byte budget.")
            catalog = decode_object(data)
        except FileNotFoundError:
            catalog = {"schema_version": 1, "profiles": [], "launcher_sha256": "", "pwsh_sha256": ""}
        if type(catalog.get("schema_version")) is not int or catalog["schema_version"] != 1:
            raise ValueError("Unsupported MSS catalog schema")
        self.launcher = local_path(self.repo / LAUNCHER_PATH)
        self.launcher_sha256 = catalog["launcher_sha256"]
        # Operator-owned inputs only. Never take the executable from a tool argument or PATH.
        pwsh_override = os.environ.get("MSS_PWSH_EXE")
        if pwsh_override is not None:
            self.pwsh = Path(pwsh_override)
        elif "pwsh_executable" in catalog:
            self.pwsh = local_path(catalog["pwsh_executable"])
        else:
            self.pwsh = python.parent.parent / "native/powershell/pwsh.exe"
        self.pwsh_sha256 = catalog["pwsh_sha256"]
        self.entries = {}
        for entry in catalog["profiles"]:
            key = entry["profile"]
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key) or key in self.entries:
                raise ValueError("Invalid or duplicate MSS profile ID")
            if not isinstance(entry.get("title"), str) or not entry["title"]:
                raise ValueError("Missing MSS profile title")
            kind, access = entry.get("kind"), entry.get("access")
            if (kind, access) not in (("native", "semantic"), ("native", "read-only"), ("onlyoffice", "read-only")):
                raise ValueError("Invalid MSS profile capability")
            if "allowed_presses" in entry:
                self.validate_allowed_presses(key, kind, access, entry["allowed_presses"])
            if "document_save_sha256" in entry:
                pin = entry["document_save_sha256"]
                if (key != "rudraoffice" or kind != "native" or access != "semantic"
                        or not isinstance(pin, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", pin)):
                    raise ValueError("Invalid Writer save admission")
            if "document_picker" in entry:
                self.validate_document_picker(kind, access, entry["document_picker"])
            self.configured_builds(entry)
            self.entries[key] = entry

    @property
    def data_root(self):
        return getattr(self, "_data_root", self.repo)

    @staticmethod
    def validate_allowed_presses(profile_id, kind, access, policy):
        if ((profile_id, kind, access) != ("ai-cad", "native", "read-only")
                or not isinstance(policy, dict) or set(policy) != {"app_sha256", "paths"}):
            raise ValueError("Invalid MSS read-only semantic press policy")
        digest, paths = policy["app_sha256"], policy["paths"]
        if (not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)
                or not isinstance(paths, list) or len(paths) != 2
                or any(not isinstance(path, str)
                       or not re.fullmatch(r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+", path) for path in paths)
                or paths[0] == paths[1]):
            raise ValueError("Invalid pinned MSS semantic press paths")

    @staticmethod
    def validate_document_picker(kind, access, policy):
        from mss_builds import BuildError, _local_shape

        if ((kind, access) != ("native", "semantic")
                or not isinstance(policy, dict)
                or set(policy) != {"app_sha256", "exe_path", "exe_sha256"}
                or any(not isinstance(policy[key], str) or not re.fullmatch(r"[a-fA-F0-9]{64}", policy[key])
                       for key in ("app_sha256", "exe_sha256"))):
            raise ValueError("Invalid MSS document picker admission")
        try:
            executable = _local_shape(policy["exe_path"])
        except BuildError as error:
            raise ValueError("The MSS document picker needs an absolute local EXE path") from error
        if executable.suffix.lower() != ".exe":
            raise ValueError("The MSS document picker needs an absolute local EXE path")

    def press_paths(self, profile_id, app_sha256):
        policy = self.entries[profile_id].get("allowed_presses")
        if policy is not None and app_sha256.upper() == policy["app_sha256"].upper():
            return tuple(policy["paths"])
        return ()

    def repo_file(self, relative):
        path = Path(relative)
        if path.anchor or ".." in path.parts:
            raise ValueError("Catalog paths must be relative to MSS")
        return local_path(self.data_root / path)

    def apps(self):
        return [{key: entry[key] for key in ("profile", "title", "access")}
                for entry in self.entries.values()]

    @contextmanager
    def prepare(self, profile_id, run: Path, build_id=None, *, launch_mode="hidden"):
        if profile_id not in self.entries:
            raise ValueError("Unknown MSS profile")
        entry = self.entries[profile_id]
        if launch_mode not in LAUNCH_MODES or (launch_mode == "visible" and entry["kind"] != "native"):
            raise ValueError("Launch mode is unavailable for this profile")
        run = local_path(run, directory=True)
        if any(run.iterdir()):
            raise ValueError("A fresh MSS app directory is required")
        with ExitStack() as pins:
            pwsh = self.pin_launch_tools(pins)
            if entry["kind"] == "native":
                options = {"launch_mode": launch_mode} if launch_mode == "visible" else {}
                plan = self.prepare_native(profile_id, entry, run, build_id, **options)
                pins.enter_context(hold_pinned(run / "profile.json", plan.profile_sha256))
                if EXPLORER_ENV in plan.env:
                    pins.enter_context(hold_pinned(Path(plan.env[EXPLORER_ENV]), plan.env[EXPLORER_DIGEST_ENV]))
            else:
                if build_id is not None:
                    self.build_registry(profile_id)  # Reject explicit builds on read-only profiles.
                plan = pins.enter_context(self.prepare_onlyoffice(entry, run))
                pins.enter_context(hold_pinned(Path(plan.command[-1]), plan.profile_sha256))
            yield replace(plan, command=[str(pwsh), *plan.command[1:]])

    def pin_launch_tools(self, pins):
        pwsh = local_path(self.pwsh)
        if pwsh.suffix.lower() != ".exe":
            raise ValueError("The operator PowerShell runtime must be an EXE")
        pins.enter_context(hold_pinned(self.launcher, self.launcher_sha256))
        pins.enter_context(hold_pinned(pwsh, self.pwsh_sha256))
        return pwsh

    def native_template(self, entry):
        template = self.repo_file(entry["profile_file"])
        profile = decode_object(read_pinned_profile(template, entry["profile_sha256"]))
        if (type(profile.get("schema_version")) is not int or profile["schema_version"] != 1
                or profile.get("admission") != "TRUSTED_DEVELOPMENT"
                or profile.get("remote_supported") is not True
                or profile.get("hidden_native_supported") is not True
                or not re.fullmatch(r"[a-fA-F0-9]{40}", profile["makepad_revision"])):
            raise ValueError("App profile is not admitted for native MSS")
        return profile

    @staticmethod
    def configured_builds(entry):
        from mss_builds import _digest, _local_shape

        if "configured_builds" not in entry:
            return None
        rows = entry["configured_builds"]
        if (entry["kind"] != "native" or "build_roots" not in entry
                or not isinstance(rows, list) or len(rows) > 128):
            raise ValueError("Invalid native build configuration allowlist")
        result = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {
                    "exe_path", "sha256", "launch_config_file", "launch_config_sha256"}:
                raise ValueError("Invalid configured build entry")
            identity = (_local_shape(row["exe_path"]), _digest(row["sha256"], (64,), "app SHA-256"))
            if identity in result:
                raise ValueError("Duplicate configured build identity")
            result[identity] = (row["launch_config_file"],
                                _digest(row["launch_config_sha256"], (64,), "launch configuration SHA-256"))
        return result

    def apply_build_configuration(self, profile_id, build, profile, work):
        from mss_builds import BuildError, _digest, _existing, _local_shape, _no_duplicate_keys

        expected = build.get("launch_config_sha256")
        if expected is None:
            return {}
        binding = self.configured_builds(self.entries[profile_id])
        identity = (Path(build["exe_path"]), build["sha256"])
        if binding is None or identity not in binding or binding[identity][1] != expected:
            raise BuildError("BUILD_NOT_ADMITTED", "This build's launch configuration is not admitted.")
        relative, _ = binding[identity]
        try:
            path = _existing(_local_shape(self.repo_file(relative)), single_link=True)
            config = json.loads(read_pinned_profile(path, expected).decode("utf-8-sig"),
                                object_pairs_hook=_no_duplicate_keys)
            if (not isinstance(config, dict) or set(config) != {
                    "schema_version", "profile", "makepad_revision", "app_arguments", "files", "environment"}
                    or type(config["schema_version"]) is not int or config["schema_version"] != 1
                    or config["profile"] != profile_id):
                raise ValueError("Configuration must identify its exact native profile.")
            if config["makepad_revision"] != profile["makepad_revision"]:
                raise BuildError("BUILD_CONFIG_INCOMPATIBLE", "The build's Makepad revision does not match its admitted Remote profile.")
            arguments = config["app_arguments"]
            if (not isinstance(arguments, list) or len(arguments) > 64
                    or any(not isinstance(arg, str) or len(arg) > 4096 or "\0" in arg
                           or re.match(r"^--(?:remote|stdin-loop)(?:=|$)", arg, re.I) for arg in arguments)):
                raise ValueError("Launch arguments must be literal and cannot override Remote.")
            files = config["files"]
            if not isinstance(files, dict) or len(files) > 32:
                raise ValueError("Invalid pinned launch files.")
            for key, pin in files.items():
                if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", key) or not isinstance(pin, dict)
                        or set(pin) != {"path", "sha256"}):
                    raise ValueError("Invalid launch file pin.")
                file = _existing(_local_shape(pin["path"]), single_link=True)
                digest = _digest(pin["sha256"], (64,), "launch file SHA-256")
                check_pin(file, digest)
                files[key] = {"path": str(file), "sha256": digest}
            environment = config["environment"]
            policy = PROFILE_LAUNCH_ENV.get(profile_id, {})
            if not isinstance(environment, dict) or environment.keys() - policy.keys():
                raise ValueError("Environment keys must be explicitly allowed for this profile.")
            env = {}
            for name, reference in environment.items():
                if not isinstance(reference, dict) or len(reference) != 1:
                    raise ValueError("Invalid launch environment reference.")
                kind, key = next(iter(reference.items()))
                if (kind != policy[name] or not isinstance(key, str)
                        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", key)):
                    raise ValueError("Invalid launch environment reference.")
                if kind == "work_directory":
                    directory = work / key
                    directory.mkdir(exist_ok=True)
                    env[name] = str(directory)
                elif kind in {"path", "sha256"} and key in files:
                    env[name] = files[key][kind]
                else:
                    raise ValueError("Unknown launch environment reference.")
            worker_paths = ("AI_REVIT_ACADSHARP_DOTNET", "AI_REVIT_ACADSHARP_WORKER")
            if any(name in env or f"{name}_SHA256" in env for name in worker_paths):
                for name in worker_paths:
                    path_ref = environment.get(name, {}).get("path")
                    if path_ref is None or environment.get(f"{name}_SHA256", {}).get("sha256") != path_ref:
                        raise ValueError("The runtime and worker must each use one matching file and hash pin.")
            profile.update(app_arguments=arguments, launch_config_sha256=expected,
                           launch_files=files, launch_environment=env)
            return env
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            raise BuildError("BUILD_CONFIG_INVALID", f"Invalid pinned launch configuration: {error}") from error
    def require_build_profile(self, profile_id):
        from mss_builds import BuildError

        entry = self.entries.get(profile_id)
        if entry is None:
            raise BuildError("UNKNOWN_PROFILE", "Choose an admitted profile from mss_list_apps.")
        if entry["kind"] != "native" or "build_roots" not in entry:
            raise BuildError("BUILDS_DISABLED", "This profile has no operator-admitted build roots.")
        return entry

    def build_registry(self, profile_id, template=None):
        from mss_builds import BuildRegistry

        entry = self.require_build_profile(profile_id)
        configured = self.configured_builds(entry)
        return BuildRegistry(self.data_root, profile_id, entry["build_roots"],
                             self.native_template(entry) if template is None else template,
                             admissions=None if configured is None else {
                                 identity: pin[1] for identity, pin in configured.items()
                             })

    def preflight_explicit_build(self, profile_id, build_id):
        from mss_builds import BuildError

        self.require_build_profile(profile_id)
        try:
            self.build_registry(profile_id).require_registered(build_id)
        except BuildError as error:
            if error.code != "UNKNOWN_BUILD":
                return
            # Preserve launch-tool failures that the ordinary preparation would see first.
            try:
                with ExitStack() as pins:
                    self.pin_launch_tools(pins)
            except (OSError, ValueError):
                return
            raise
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            # The normal launch path records failures it encounters during preparation.
            return

    def prepare_native(self, profile_id, entry, run, build_id, *, launch_mode="hidden"):
        from mss_builds import BuildError, _existing, _local_shape

        profile = self.native_template(entry)
        if launch_mode not in LAUNCH_MODES or (launch_mode == "visible" and profile.get("visible_native_supported") is not True):
            raise ValueError("Launch mode is unavailable for this profile")
        build = None
        if build_id is not None or "build_roots" in entry:
            build = self.build_registry(profile_id, profile).select(build_id)
            build_id = build["build_id"]
            profile.update(app_executable=build["exe_path"], app_sha256=build["sha256"])
        for key in ("app", "remote"):
            exe = local_path(profile[f"{key}_executable"])
            if exe.suffix.lower() != ".exe":
                raise ValueError("Native MSS requires an executable")
            path = str(exe)
            # The PowerShell launcher uses .NET Process.Start for these executables.
            if len(path.encode("utf-16-le", errors="surrogatepass")) >= 260 * 2:
                raise BuildError("LAUNCH_PATH_UNSUPPORTED",
                                 f"Use a {key}_executable path shorter than 260 UTF-16 units.")
            check_pin(exe, profile[f"{key}_sha256"])
            profile[f"{key}_executable"] = path
        args = profile.get("app_arguments", [])
        if not isinstance(args, list) or any(not isinstance(arg, str) or "\0" in arg for arg in args):
            raise ValueError("Native profile app_arguments must be literal strings")
        work, sessions = run / "work", run / "sessions"
        work.mkdir()
        sessions.mkdir()
        profile.update(working_directory=str(work), session_root=str(sessions))
        profile_path = run / "profile.json"
        env = isolated_environment(run)
        if build is not None:
            env.update(self.apply_build_configuration(profile_id, build, profile, work))
        save_pin = entry.get("document_save_sha256")
        if save_pin and save_pin.lower() == profile["app_sha256"].lower():
            env[DOCUMENT_OUTPUT_ENV] = str(run / "artifacts")
        picker = entry.get("document_picker")
        if picker is not None and picker["app_sha256"].lower() == profile["app_sha256"].lower():
            executable = _existing(_local_shape(picker["exe_path"]), single_link=True)
            if executable.suffix.lower() != ".exe":
                raise ValueError("The MSS document picker needs an absolute local EXE path")
            check_pin(executable, picker["exe_sha256"])
            dialog_root = run / "file-dialogs"
            dialog_root.mkdir()
            dialog_root = local_directory(dialog_root)
            env.update({
                "MSS_EXPLORER_MANAGED": "1",
                EXPLORER_ENV: str(executable),
                EXPLORER_DIGEST_ENV: picker["exe_sha256"].upper(),
                "MSS_EXPLORER_DIALOG_DIR": str(dialog_root),
            })
        # Keep the materialized Hidden profile compatible with existing launchers.
        profile.pop("launch_mode", None)
        if launch_mode == "visible":
            profile["launch_mode"] = launch_mode
        digest = write_object(profile_path, profile, max_profile_size=True)
        return self.plan(profile, profile_path, digest, env, entry["access"], build_id,
                         allowed_press_paths=self.press_paths(profile_id, profile["app_sha256"]))

    @contextmanager
    def prepare_onlyoffice(self, entry, run):
        bootstrap = self.repo_file(entry["bootstrap_file"])
        with hold_regular_read(bootstrap, expected_path=bootstrap) as stream:
            source = _read_bounded_bytes(stream, MAX_ONLYOFFICE_BOOTSTRAP_BYTES, "ONLYOFFICE adapter bootstrap")
        verify_digest(bootstrap, hashlib.sha256(source).hexdigest(), entry["bootstrap_sha256"])
        base = bootstrap.parent
        config_path = local_path(base / "integration.json")
        with hold_pinned(config_path, entry["integration_sha256"]):
            adapter = ModuleType("mss_reviewed_onlyoffice_bootstrap")
            adapter.__file__ = str(bootstrap)
            exec(compile(source, str(bootstrap), "exec"), adapter.__dict__)
            config = adapter.read_config(base)
            if Path(config["launcher"]) != self.launcher or Path(config["pwsh_executable"]) != self.pwsh:
                raise ValueError("ONLYOFFICE launcher does not match the MSS catalog")
            fixture = adapter.load_fixture(base, config["fixture_sha256"])
            staged = local_path(adapter.stage_profile(base, run, config))
        if not staged.is_relative_to(run):
            raise ValueError("ONLYOFFICE profile must be staged within its launch directory")
        profile_bytes = read_profile_bytes(staged)
        profile = decode_object(profile_bytes)
        digest = hashlib.sha256(profile_bytes).hexdigest().upper()
        profile_path = run / "profile.json"
        if staged != profile_path:
            try:
                with profile_path.open("xb") as stream:
                    stream.write(profile_bytes)
            except FileExistsError as error:
                raise ValueError("ONLYOFFICE adapter returned a different canonical profile path") from error
        evidence = {"fixture_listeners_closed": False}
        confirmed = False
        preparation_error = None
        try:
            try:
                with adapter.loopback_fixture(fixture, run / "fixture", evidence) as endpoints:
                    try:
                        # Windows Path equality also matches different case spellings.
                        if staged == profile_path:
                            profile_path = local_path(profile_path)
                            if str(profile_path) != str(staged):
                                raise ValueError("ONLYOFFICE adapter returned a different canonical profile path")
                        env = adapter.isolated_environment(run, endpoints)
                        yield self.plan(profile, profile_path, digest, env, entry["access"])
                    except Exception as error:
                        preparation_error = error
                        raise
            except Exception as error:
                if error is not preparation_error:
                    raise FixtureCleanupUnconfirmed("ONLYOFFICE fixture exit failed.") from error
            confirmed = evidence.get("fixture_listeners_closed") is True
        finally:
            evidence["fixture_listeners_closed"] = confirmed
            try:
                write_object(run / "fixture-lifecycle.json", evidence)
            except (OSError, TypeError, ValueError, RecursionError) as error:
                if confirmed:
                    raise FixtureLifecycleEvidenceMissing("The ONLYOFFICE cleanup report could not be written.") from error
                # This warning cannot delay the cleanup outcome while stderr is blocked.
                if self._diagnostic_submit is not None:
                    try:
                        self._diagnostic_submit("[mss] Unable to record unconfirmed ONLYOFFICE fixture exit.")
                    except (OSError, RuntimeError, ValueError):
                        pass
        if not confirmed:
            raise FixtureCleanupUnconfirmed("ONLYOFFICE fixture cleanup was not confirmed.") from preparation_error
        if preparation_error is not None:
            raise preparation_error

    def plan(self, profile, path, digest, env, access, build_id=None, *, allowed_press_paths=()):
        launcher_env = {key: value for key, value in env.items()
                        if key.casefold() != EXPECTED_PROFILE_SHA256_ENV.casefold()}
        launcher_env[EXPECTED_PROFILE_SHA256_ENV] = digest
        return LaunchPlan(
            command=[str(self.pwsh), "-NoLogo", "-NoProfile", "-NonInteractive",
                     "-File", str(self.launcher), "-Profile", str(path)],
            cwd=Path(profile["working_directory"]), env=launcher_env,
            session_root=Path(profile["session_root"]), app_image=Path(profile["app_executable"]),
            app_sha256=profile["app_sha256"].upper(), remote_sha256=profile["remote_sha256"].upper(),
            makepad_revision=profile["makepad_revision"],
            profile_sha256=digest, access=access, build_id=build_id,
            allowed_press_paths=allowed_press_paths, launch_mode=profile.get("launch_mode", "hidden"),
        )
