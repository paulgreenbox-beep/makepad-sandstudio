"""Local stdio router for admitted Makepad Remote development apps."""

if __name__ == "__main__":
    import sys as _bootstrap_sys

    if _bootstrap_sys.implementation.name != "cpython" or _bootstrap_sys.version_info < (3, 12):
        print("[mss] Install an approved CPython 3.12 or later to start MSS.", file=_bootstrap_sys.stderr)
        raise SystemExit(2)


# Freeze the server implementation before any MSS helper import. The small initial
# boot wrapper and the interpreter itself are outside this source attestation.
if __name__ == "__main__" and "_MSS_FROZEN_STARTUP" not in globals():
    import hashlib as _hashlib
    import importlib.abc as _abc
    import importlib.util as _util
    import json as _json
    import sys as _sys
    from datetime import datetime as _datetime, timezone as _timezone
    from pathlib import Path as _Path

    _base = _Path(__file__).resolve().parent
    _names = ("mss_universal", "mss_profiles", "mss_builds", "mss_process", "mss_shared")
    _paths = {_name: (_base / (_name + ".py"), _name + ".py") for _name in _names}
    _paths["MSS_buffer"] = (_base.parent.parent / "MSS_buffer/__init__.py", "MSS_buffer/__init__.py")
    if any(_name in _sys.modules for _name in _paths):
        raise RuntimeError("MSS source was imported before the startup snapshot")
    _frozen = {_name: (_path.read_bytes(), str(_path)) for _name, (_path, _) in _paths.items()}
    _digests = {_label: {"sha256": _hashlib.sha256(_frozen[_name][0]).hexdigest()}
                for _name, (_, _label) in sorted(_paths.items())}
    _MSS_FROZEN_STARTUP = {
        "capture_mode": "frozen_source_bytes_executed",
        "captured_at_utc": _datetime.now(_timezone.utc).isoformat(), "modules": _digests,
        "aggregate_sha256": _hashlib.sha256(_json.dumps(_digests, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "limitations": ["Initial bootstrap, Python interpreter, standard library and native modules are not attested.",
                        "Trusted local source snapshot; not a signed receipt or protection against host tampering.",
                        "Hashes identify frozen bytes, not later files on disk; external launcher is pinned separately."],
    }

    class _FrozenMss(_abc.MetaPathFinder, _abc.Loader):
        def find_spec(self, fullname, path=None, target=None):
            if fullname in _frozen and fullname != "mss_universal":
                return _util.spec_from_loader(fullname, self, origin=_frozen[fullname][1])
            return None

        def create_module(self, spec):
            return None

        def exec_module(self, module):
            source, filename = _frozen[module.__name__]
            module.__file__ = filename
            exec(compile(source, filename, "exec"), module.__dict__)

    _sys.meta_path.insert(0, _FrozenMss())
    exec(compile(_frozen["mss_universal"][0], _frozen["mss_universal"][1], "exec"), globals())
    raise SystemExit(0)

import base64
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import zlib
from unicodedata import category
from datetime import datetime, timezone
from threading import BoundedSemaphore, Event, Lock, RLock, Thread
from time import monotonic, sleep
from uuid import uuid4

if __name__ != "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import MSS_buffer as writer_buffer
from mss_profiles import (
    Catalog, DOCUMENT_OUTPUT_ENV, EXPECTED_PROFILE_SHA256_ENV, FixtureCleanupUnconfirmed, FixtureLifecycleEvidenceMissing,
    LAUNCH_MODES, LaunchPlan, MAX_LAUNCH_PROFILE_BYTES, SYSTEM_KEYS, check_pin, hold_pinned, hold_regular_read,
    local_directory, local_path, publish_staged_file, read_pinned_profile,
    runtime_data_root,
)
from mss_builds import BuildError
from mss_process import confirm_app, is_live, process_identity
from mss_shared import (
    AdmissionFailure, AttachmentAdmissionFailure, CancellationFailure, MUTATIONS, OperationAlreadyUnknown,
    MAX_PARTICIPANT_CURSOR_LENGTH, MAX_PARTICIPANT_PAGE, OWNER_ONLY_MUTATIONS, TERMINAL, SharedError,
    StorageQuota, Store,
)


VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PREVIEW_GUEST_REVISION = "2271c0eb350cedd497c84373f17ad2b0b662cb72"
MAX_REQUEST = 256 * 1024
MAX_REPLY = 24 * 1024 * 1024
MAX_DOCX_SAVE_BYTES = 16 * 1024 * 1024
MAX_SAVED_FILES = 256
MAX_SAVE_DIRECTORY_ENTRIES = 4096
WRITER_SAVE = "writer__save_new_docx"
WRITER_STATE = "writer__document_state"
WRITER_READ_PARAGRAPH = "writer__read_paragraph"
SAVE_REFUSALS = frozenset({
    "CREATE_FAILED", "DESTINATION_EXISTS", "DESTINATION_UNAVAILABLE", "DOCUMENT_MISMATCH",
    "DOCX_VALIDATION_FAILED", "DRAFT_PENDING", "EXPORT_FAILED", "FILE_TOO_LARGE",
    "INVALID_ARGUMENT", "INVALID_FILENAME", "INVALID_OUTPUT_DIRECTORY", "NO_DOCUMENT",
    "NOT_NEW_DOCX", "NOT_WRITER", "OUTPUT_NOT_CONFIGURED", "PUBLISH_FAILED", "STALE_REVISION", "WRITE_FAILED",
})
CAPTURE_METADATA_FIELDS = ("png", "w", "sz", "capture_kind")
MAX_PNG_BYTES = 16 * 1024 * 1024
MAX_PNG_CHUNKS = 4096
MAX_PNG_TEXT_CHUNKS = 64
MAX_PNG_TEXT_BYTES = 64 * 1024
MAX_FRAME_PIXELS = 16 * 1024 * 1024
MAX_FRAME_AXIS = 16384
PNG_BIT_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
MAX_PEER_STDERR_BYTES = 2 * 1024 * 1024
# Start-MakepadMcp.ps1 retains up to 2 MiB per guest stream (stdout and stderr).
LAUNCH_LOG_HEADROOM_BYTES = MAX_PEER_STDERR_BYTES + 2 * (2 * 1024 * 1024)
MAX_DIRECT_PEER_LOGS = 32
STDERR_RECEIPT_ALLOWANCE_BYTES = 4096
CAPTURE_QUOTA_BYTES = MAX_PNG_BYTES + 64 * 1024
MAX_LAUNCHER_RECEIPT_BYTES = 2 * 1024 * 1024
MAX_ARCHIVED_CLEANUP_BYTES = 2 * 1024 * 1024
MAX_REMOTE_DISCOVERY_BYTES = 256 * 1024
PEER_CLOSE_TIMEOUT = 60
OPERATION_CONTROL_SQLITE_TIMEOUT = 0.25
MAX_APPS = 8
MAX_SNAPSHOT_NAMES = 32
MAX_RETAINED_CAPTURES = 32
OWNER_SNAPSHOT_TOOLS = {"mss_ui_snap", "mss_ui_diff"}
QUERY = {
    key: "string" for key in ("q", "node", "w", "role", "name", "text", "value", "state", "path", "class")
}
QUERY.update({"nth": "integer", "depth": "integer", "json": "boolean"})
TARGET = {"node": "string", "w": "string", "if_user_seq": "integer", "json": "boolean"}
INPUT_WINDOW = {"w": "integer", "wait": "boolean", "if_user_seq": "integer"}
INPUT_GEOMETRY = {key: "number" for key in ("if_layout_width", "if_layout_height", "if_dpi")}
MODIFIERS = {key: "boolean" for key in ("ctrl", "shift", "alt")}
POINT = {"x": "number", "y": "number"}
POINTER_KINDS = {"move", "down", "up", "click", "scroll", "drag"}
RAW_INPUT = {"mss_ui_key", "mss_ui_mouse", "mss_ui_drop"}
SEMANTIC_ACTIONS = {
    "press", "focus", "set_value", "replace_text", "set_text_selection", "toggle",
    "select", "expand", "collapse", "increment", "decrement", "scroll", "show_menu",
    "dismiss", "custom",
}


SEQUENCE_ACTIONS = {"expect", "set_value", "press"}
SEQUENCE_MAX_STEPS = 8
SEQUENCE_MAX_BYTES = 8192


def tool(name, description, properties, required=(), *, read=True, destructive=False):
    fields = {key: {"type": kind} for key, kind in properties.items()}
    if "if_user_seq" in fields:
        # The official Remote MCP parser admits signed 64-bit JSON integers.
        fields["if_user_seq"].update(minimum=0, maximum=2**63 - 1)
    if "if_frame_sequence" in fields:
        fields["if_frame_sequence"].update(minimum=0, maximum=2**63 - 1)
    if "launch_mode" in fields:
        fields["launch_mode"].update(enum=list(LAUNCH_MODES), default="hidden")
    if name == "mss_run_sequence":
        fields["timeout_ms"].update(minimum=1, maximum=30000, default=10000)
        selector = {"type": "object", "minProperties": 1, "maxProperties": 1,
                    "additionalProperties": False, "properties": {
                        key: {"type": "string", "minLength": 1, "maxLength": 256} for key in ("path", "name")
                    }}
        value = {"type": "string", "maxLength": 1024}
        verify = {"type": "object", "additionalProperties": False, "required": ["target"],
                  "oneOf": [{"required": ["value"]}, {"required": ["count"]}],
                  "properties": {"target": selector, "value": value,
                                 "count": {"type": "integer", "minimum": 0, "maximum": 64}}}
        fields["steps"].update(minItems=1, maxItems=SEQUENCE_MAX_STEPS, items={
            "type": "object", "additionalProperties": False, "required": ["action", "verify"],
            "properties": {"action": {"enum": sorted(SEQUENCE_ACTIONS)}, "target": selector,
                           "value": value, "verify": verify,
                           "wait_ms": {"type": "integer", "minimum": 1, "maximum": 10000}},
        })
    if name == "mss_app_participants":
        fields["limit"].update(minimum=1, maximum=MAX_PARTICIPANT_PAGE)
        fields["after_connection_id"].update(minLength=1, maxLength=MAX_PARTICIPANT_CURSOR_LENGTH)
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": fields,
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": read,
            "destructiveHint": destructive,
            "idempotentHint": read,
            "openWorldHint": False,
        },
    }


ROUTES = {
    "mss_status": ("ui__status", "Read the owned process and window status.", {"w": "integer"}, (), True),
    "mss_activity": ("ui__activity", "Read the owned app's activity sequence.", {}, (), True),
    "mss_settled": ("ui__settled", "Read Makepad presentation readiness.", {}, (), True),
    "mss_ui_tree": ("ui__ui", "Read the semantic tree. JSON is the default.", QUERY, (), True),
    "mss_ui_find": ("ui__ui_find", "Find nodes by Makepad query q or semantic filters.", QUERY, (), True),
    "mss_ui_act": (
        "ui__ui_act", "Request an advertised action on a node in its owning window. Verify the result by readback.",
        TARGET | {"action": "string", "v": "string", "t": "string", "from": "integer",
                  "to": "integer", "dx": "number", "dy": "number", "name": "string", "wait": "boolean"},
        ("node", "w", "action"), False,
    ),
    "mss_ui_type": (
        "ui__ui_act", "Replace text on a node that advertises semantic text replacement.",
        TARGET | {"t": "string", "from": "integer", "to": "integer"},
        ("node", "w", "t"), False,
    ),
    "mss_ui_key": (
        "ui__key", "Send exactly one Makepad key (c) or nonempty app-local text (t) to the sole owned window. "
        "Use numeric w from status. Only c accepts k (press, down, or up) and modifiers. "
        "Shared clipboard chords are blocked. Supply all three geometry guards together.",
        INPUT_WINDOW | INPUT_GEOMETRY | MODIFIERS | {"c": "string", "t": "string", "k": "string"},
        ("w",), False,
    ),
    "mss_ui_mouse": (
        "ui__mouse", "Send move, down, up, click, scroll, or drag in window-local points. Use numeric w from status. "
        "For scroll pass dx/dy. For drag pass x1/y1 and optionally steps (1–60). "
        "Supply all three geometry guards together. Optional if_frame_sequence checks a bound compact preview.",
        INPUT_WINDOW | INPUT_GEOMETRY | MODIFIERS | POINT | {
            "if_frame_sequence": "integer", "k": "string", "b": "integer", "dx": "number", "dy": "number",
            "x1": "number", "y1": "number", "steps": "integer"},
        ("w", "k", "x", "y"), False,
    ),
    "mss_ui_drop": (
        "ui__drop", "Drop one existing file (basename in this app's artifact directory) on its sole window. "
        "Use numeric w from status and window-local x/y. Verify the app's response independently.",
        INPUT_WINDOW | POINT | {"file": "string"}, ("w", "file", "x", "y"), False,
    ),
    "mss_resize": (
        "ui__resize", "Resize the selected owned window in layout points and verify its new pixel frame. "
        "Use numeric w from mss_status. Preview reuses one transient frame path.",
        {"w": "integer", "width": "number", "height": "number", "preview": "boolean"},
        ("w", "width", "height"), False,
    ),
    "mss_ui_wait": (
        "ui__ui_wait", "Wait for a Makepad query condition, up to 15000 ms.",
        QUERY | {"gone": "boolean", "changed": "boolean", "count": "integer", "timeout_ms": "integer"},
        ("q",), True,
    ),
    "mss_ui_snap": (
        "ui__ui_snap", "Owner only: save a named semantic snapshot in this app.",
        {"name": "string", "w": "string", "json": "boolean"}, ("name",), False,
    ),
    "mss_ui_diff": (
        "ui__ui_diff", "Owner only: read semantic changes between this app's named snapshots.",
        {"a": "string", "b": "string", "w": "string", "json": "boolean"}, ("a",), True,
    ),
    "mss_grab": ("ui__grab", "Capture native pixels as PNG in this session's artifacts. "
                 "Use metadata_only for a retained capture or frame_binding for a geometry preview.",
                 {"w": "integer", "scale": "number", "preview": "boolean", "geometry": "boolean",
                  "metadata_only": "boolean", "frame_binding": "boolean"}, (), True),
    "mss_logs": ("logs__log", "Read this app's runtime log.", {"n": "integer", "since": "integer"}, (), True),
}

SHARED_NATIVE_TOOLS = frozenset(route[0] for route in ROUTES.values()) | {writer_buffer.EXPORT_TOOL, writer_buffer.PASTE_TOOL}

TOOLS = [
    tool("mss_server_info", "Read this server's frozen startup identity, Python source manifest and live Remote log retention counts.", {}),
    tool("mss_recheck_cleanup", "Reconcile a cleanup receipt owned by this connection without signalling a process. "
         "Never attaches or retries GUI actions.",
         {"app_id": "string"}, ("app_id",), read=False),
    tool("mss_list_apps", "List the operator-admitted application profiles.", {}),
    tool("mss_list_builds", "List a profile's baseline, registered builds, active build, and rollback target.",
         {"profile": "string"}, ("profile",)),
    tool("mss_register_build", "Register a hash-pinned EXE from the profile's operator-admitted roots. "
         "This leaves the active build unchanged.",
         {"profile": "string", "exe_path": "string", "sha256": "string", "git_sha": "string"},
         ("profile", "exe_path", "sha256"), read=False),
    tool("mss_launch_app", "Launch an independent owned instance of the active or explicitly selected build. "
         "Hidden is the default. Visible requires an explicitly admitted native profile.",
         {"profile": "string", "build_id": "string", "launch_mode": "string"},
         ("profile",), read=False),
    tool("mss_activate_build", "Switch future launches after verifying a live, explicitly selected candidate. "
         "Observe the exact window and query with ui_find before one semantic action. Then verify a "
         "count or gone transition with ui_wait in that window and collect its current tree and PNG. "
         "Describe the observed result in verification. Supply the current active ID as expected_active.",
         {"profile": "string", "build_id": "string", "expected_active": "string", "app_id": "string",
          "verification": "string"}, ("profile", "build_id", "expected_active", "app_id", "verification"),
         read=False, destructive=True),
    tool("mss_rollback_build", "Restore the profile's previous build for future launches. "
         "Supply the current active ID as expected_active.", {"profile": "string", "expected_active": "string"},
         ("profile", "expected_active"), read=False, destructive=True),
    tool("mss_find_app", "Find instances owned by or still attached to this MCP connection and read their state.",
         {"profile": "string", "app_id": "string"}),
    tool("mss_transfer_fragment", "Paste a private Writer fragment copied in one owned RudraOffice app "
         "into the current Writer selection of another owned RudraOffice app. "
         "Format is writer-rich-text. The result contains metadata only; independently verify the edit.",
         {"source_app_id": "string", "target_app_id": "string", "format": "string"},
         ("source_app_id", "target_app_id", "format"), read=False, destructive=True),
    tool("mss_document_state", "Read the Writer document ID and revision for an admitted save.",
         {"app_id": "string"}, ("app_id",)),
    tool("mss_save_document", "Save an owned Writer document as a new DOCX in the app's MSS artifact folder.",
         {"app_id": "string", "document_id": "string", "expected_revision": "string", "filename": "string",
          "queue_timeout_ms": "integer"}, ("app_id", "document_id", "expected_revision", "filename"), read=False),
    tool("mss_list_save_folders", "List available MSS document folders for this connection.", {}),
    tool("mss_list_saved_files", "List DOCX names and sizes in an authorized MSS document folder.",
         {"app_id": "string"}, ("app_id",)),
    tool("mss_close_app", "Close an owned app through the launcher and check its exit receipt.",
         {"app_id": "string"}, ("app_id",), read=False, destructive=True),
]
TOOLS.extend(
    tool(name, description, {"app_id": "string"} | fields, ("app_id", *required), read=read)
    for name, (_, description, fields, required, read) in ROUTES.items()
)
TOOLS.extend([
    tool("mss_list_instances", "List owned instances and ready, explicitly shared instances in the same Windows session. "
         "Set shared_ready_only to list only ready instances shared in read or control mode.",
         {"shared_ready_only": "boolean"}),
    tool("mss_share_app", "Owner only: allow local attachment in read/control mode, or revoke with private.",
         {"app_id": "string", "mode": "string"}, ("app_id", "mode"), read=False),
    tool("mss_attach_app", "Attach to an explicitly shared MSS instance in this Windows session.",
         {"app_id": "string"}, ("app_id",), read=False),
    tool("mss_detach_app", "Detach this participant only; never quits the application.",
         {"app_id": "string"}, ("app_id",), read=False),
    tool("mss_app_participants", "Read the owner and participant grants. Use limit for a page of grants and "
         "next_after_connection_id as after_connection_id for the next page.",
         {"app_id": "string", "limit": "integer", "after_connection_id": "string"}, ("app_id",)),
    tool("mss_run_sequence",
         "Run up to eight non-atomic semantic steps in an owned app and window. Use exact path or name selectors, "
         "one observed user sequence and independent readback. Stops on the first failure and leaves the app open.",
         {"app_id": "string", "w": "string", "if_user_seq": "integer", "timeout_ms": "integer", "steps": "array"},
         ("app_id", "w", "if_user_seq", "steps"), read=False),
    tool("mss_operations_list", "Read recent per-app mutation outcomes. Set include_binding for owned or submitted "
         "operation identity and available evidence metadata.",
         {"app_id": "string", "include_binding": "boolean"}, ("app_id",)),
    tool("mss_operation_status", "Read one operation without repeating it. Set include_binding for owned or submitted "
         "operation identity and available evidence metadata.",
         {"app_id": "string", "operation_id": "string", "include_binding": "boolean"}, ("app_id", "operation_id")),
    tool("mss_cancel_operation", "Cancel a queued operation only. RUNNING cannot be rolled back.",
         {"app_id": "string", "operation_id": "string"}, ("app_id", "operation_id"), read=False),
])
for item in TOOLS:
    if item["name"] in MUTATIONS:
        item["inputSchema"]["properties"]["queue_timeout_ms"] = {"type": "integer"}
SCHEMAS = {item["name"]: item["inputSchema"] for item in TOOLS}
TOOL_CATALOG = {
    "count": len(TOOLS),
    "sha256": hashlib.sha256(
        json.dumps(TOOLS, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest(),
}


class ToolFailure(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class StorageAdmissionFailure(ToolFailure):
    pass


class QuotaReservation:
    def __init__(self, quota, token):
        self.quota = quota
        self.token = token

    def release(self):
        try:
            self.quota.release(self.token)
        except SharedError:
            # A failed settlement keeps the durable reservation charged.
            report_diagnostic("[mss] The storage quota reservation could not be released.")


def release_quota(reservation):
    if reservation is not None:
        reservation.release()


class RemoteClientCleanupPending(ToolFailure):
    def __init__(self, peer):
        super().__init__("CLEANUP_PENDING", "Remote client exit could not be confirmed.")
        self.peer = peer


class TransportFailure(Exception):
    pass


class PeerTimeout(TransportFailure):
    def __init__(self, message, deadline):
        super().__init__(message)
        self.deadline = deadline


class RemoteShutdown(TransportFailure):
    code = "CONNECTION_CLOSING"


def check_transport_shutdown(event):
    if event is not None and event.is_set():
        raise RemoteShutdown("The MSS connection is closing.")


def require(condition, code, message):
    if not condition:
        raise ToolFailure(code, message)


@contextmanager
def lock_while_open(lock, shutdown_event, *, deadline=None):
    if shutdown_event is None and deadline is None:
        with lock:
            yield
        return

    expired_message = "The queue deadline passed while waiting for the app lock."
    while True:
        require(shutdown_event is None or not shutdown_event.is_set(),
                "CONNECTION_CLOSING", "This connection is closing.")
        remaining = 0.05 if deadline is None else deadline - monotonic()
        require(remaining > 0, "DEADLINE_EXPIRED", expired_message)
        wait = remaining if shutdown_event is None else min(0.05, remaining)
        if lock.acquire(timeout=wait):
            try:
                require(shutdown_event is None or not shutdown_event.is_set(),
                        "CONNECTION_CLOSING", "This connection is closing.")
                require(deadline is None or monotonic() < deadline, "DEADLINE_EXPIRED", expired_message)
                yield
            finally:
                lock.release()
            return
        if shutdown_event is None:
            raise ToolFailure("DEADLINE_EXPIRED", expired_message)


def read_limited_bytes(stream, limit, *, refusal_code, description):
    data = stream.read(limit + 1)
    require(len(data) <= limit, refusal_code, f"{description} exceeds the MSS byte budget.")
    return data


def read_launcher_receipt_bytes(path, *, refusal_code="IDENTITY_UNVERIFIED"):
    try:
        # Read one complete launcher revision from the admitted handle. There is no pin across reads.
        with hold_regular_read(path, share_delete=True, expected_path=path) as stream:
            return read_limited_bytes(stream, MAX_LAUNCHER_RECEIPT_BYTES, refusal_code=refusal_code,
                                      description="Launcher receipt")
    except (OSError, ValueError) as error:
        raise ToolFailure(refusal_code, "Launcher receipt file identity is unavailable.") from error


_JSON_SURROGATE = re.compile(r"[\ud800-\udfff]")


def check_wire_strings(value):
    if isinstance(value, str):
        if not value.isascii() and _JSON_SURROGATE.search(value) is not None:
            raise ValueError("JSON string contains an unpaired surrogate.")
    elif isinstance(value, dict):
        for key, item in value.items():
            check_wire_strings(key)
            check_wire_strings(item)
    elif isinstance(value, list):
        for item in value:
            check_wire_strings(item)


def unique_json_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("JSON object contains a duplicate member.")
    return fields


def parse_wire_json(payload):
    def finite_float(token):
        number = float(token)
        if not math.isfinite(number):
            raise ValueError("JSON number is not finite.")
        return number

    value = json.loads(payload, parse_float=finite_float, parse_constant=finite_float,
                       object_pairs_hook=unique_json_object)
    check_wire_strings(value)
    return value


def parse_launcher_receipt(payload, *, refusal_code="IDENTITY_UNVERIFIED"):
    try:
        receipt = parse_wire_json(payload)
    except (ValueError, RecursionError) as error:
        raise ToolFailure(refusal_code, "Launcher receipt JSON is invalid.") from error
    require(isinstance(receipt, dict), refusal_code, "Expected a launcher receipt object.")
    return receipt


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"


def write_record(path, value):
    path.write_bytes(json_bytes(value))


def write_cleanup_observation(path, evidence):
    try:
        directory = local_path(path.parent, directory=True)
    except ValueError as error:
        raise OSError("Cleanup evidence directory is unverified.") from error
    if directory != path.parent:
        raise OSError("Cleanup evidence directory changed.")
    payload = json_bytes(evidence)
    created = None
    try:
        with path.open("xb", buffering=0) as stream:
            created = os.fstat(stream.fileno())
            if stream.write(payload) != len(payload):
                raise OSError("Incomplete cleanup evidence write.")
    except OSError:
        # An error after exclusive creation can follow a complete write.
        # Recover only from the exact file this attempt created, without writing again.
        if created is not None and created.st_ino != 0:
            try:
                with hold_regular_read(local_path(path), expected_path=path) as stream:
                    observed = os.fstat(stream.fileno())
                    if ((observed.st_dev, observed.st_ino) == (created.st_dev, created.st_ino)
                            and stream.read(len(payload) + 1) == payload):
                        return
            except (OSError, ValueError):
                pass
        raise


def write_capture_receipt(path, value, *, replace_existing):
    directory = local_path(path.parent, directory=True)
    require(directory == path.parent, "CAPTURE_UNVERIFIED", "The capture receipt directory changed.")
    if replace_existing:
        try:
            with hold_regular_read(path, share_delete=True, expected_path=path) as previous:
                require(os.fstat(previous.fileno()).st_nlink == 1,
                        "CAPTURE_UNVERIFIED", "The capture receipt must have one file link.")
        except FileNotFoundError:
            existing = False
        else:
            existing = True
        # One slot per preview. Preserve unresolved staging and refuse another publication.
        staging = directory / (path.stem + "-pending.tmp")
        publish_staged_file(staging, path, json_bytes(value), replace=existing)
        return
    write_cleanup_observation(path, value)


def exact_file_sha256(stream, length):
    """Hash exactly length bytes and reject a different file length with one extra read."""
    digest = hashlib.sha256()
    remaining = length
    while remaining:
        chunk = stream.read(min(remaining, 65536))
        if not chunk:
            return None
        digest.update(chunk)
        remaining -= len(chunk)
    return None if stream.read(1) else digest.hexdigest()


LEGACY_LAUNCHER_SHA256 = "5a1db3a7aa86e32067623d44f5bfb065689a6e1a6eeb7f501380e2869d0945d1"
# Reviewed migration evidence, not a general assumption about every old receipt.
REVIEWED_LEGACY_EXIT = {
    ("app_2e6acdf2e4a744029ac9e850d9a1f96f",
     "ef6327196dd47c73bd5d4cf6be4106f5736b703d64726089e6cffb1d417735d6",
     "a92ae69ba991c0e1c3863b9909de3ffcb033968b2a1a3e50b416f25293a809ce"),
}
TERMINAL_LIFECYCLE = {"CLOSED", "FAILED_CLOSED"}


def cleanup_classification(receipt, *, launcher_code=None, launcher_pid=None, legacy_known=False):
    """No signalling: distinguish a failed lifecycle from unconfirmed process exit."""
    pending = lambda reason: {"state": "CLEANUP_PENDING", "reason": reason}
    if not (type(receipt.get("app_pid")) is int and receipt["app_pid"] > 0
            and isinstance(receipt.get("app_birth_utc"), str) and receipt["app_birth_utc"]
            and type(receipt.get("app_exit_code")) is int):
        return pending("MISSING_OWNED_PROCESS_EXIT_IDENTITY")
    try:
        from mss_process import birth_ticks
        birth = birth_ticks(receipt["app_birth_utc"])
    except (ValueError, TypeError, OverflowError):
        return pending("INVALID_BIRTH_IDENTITY")
    proof = receipt.get("exit_proof")
    if isinstance(proof, dict):
        if not (proof.get("kind") == "retained_process_handle" and proof.get("exit_observed") is True
                and type(proof.get("pid")) is int and type(proof.get("birth_filetime")) is int
                and type(receipt.get("app_birth_filetime")) is int
                and proof.get("pid") == receipt["app_pid"] and proof.get("birth_filetime") == birth
                and receipt.get("app_birth_filetime") == birth
                and type(proof.get("exit_code")) is int and proof["exit_code"] == receipt["app_exit_code"]):
            return pending("RETAINED_EXIT_PROOF_MISMATCH")
        if launcher_pid is not None and receipt.get("launcher_pid") != launcher_pid:
            return pending("LAUNCHER_PROCESS_MISMATCH")
        if launcher_code is not None and receipt.get("launcher_exit_code") != launcher_code:
            return pending("LAUNCHER_EXIT_MISMATCH")
        if type(receipt.get("mcp_started")) is not bool:
            return pending("OWNED_MCP_STATE_UNCONFIRMED")
        if "mcp_start_attempted" in receipt:
            attempted = receipt["mcp_start_attempted"]
            if type(attempted) is not bool:
                return pending("OWNED_MCP_STATE_UNCONFIRMED")
            if attempted and not receipt["mcp_started"]:
                return pending("OWNED_MCP_START_UNCONFIRMED")
            if not attempted and (receipt["mcp_started"] or receipt.get("mcp_exit_observed") is not False
                                  or receipt.get("mcp_exit_code") is not None):
                return pending("OWNED_MCP_STATE_UNCONFIRMED")
            if attempted and type(receipt.get("mcp_exit_code")) is not int:
                return pending("OWNED_MCP_EXIT_UNCONFIRMED")
        if receipt.get("mcp_started") is True and receipt.get("mcp_exit_observed") is not True:
            return pending("OWNED_MCP_EXIT_UNCONFIRMED")
        if "remote_helper_exit_confirmed" in receipt and receipt["remote_helper_exit_confirmed"] is not True:
            return pending("OWNED_REMOTE_HELPER_EXIT_UNCONFIRMED")
        if "remote_helper_release_failed" in receipt and receipt["remote_helper_release_failed"] is not False:
            return pending("OWNED_REMOTE_HELPER_RELEASE_UNCONFIRMED")
        proof_kind = "retained_process_handle_exit"
    elif (legacy_known and "exit_proof" not in receipt and "launcher_script_sha256" not in receipt
          and receipt.get("cleanup") == "GRACEFUL"):
        if launcher_code is not None and receipt.get("launcher_exit_code") != launcher_code:
            return pending("LAUNCHER_EXIT_MISMATCH")
        # GRACEFUL in the historical script only confirms the guest's retained exit.
        # Its long-lived MCP client has a separate exit code written after observation.
        if type(receipt.get("mcp_exit_code")) is not int:
            return pending("OWNED_MCP_EXIT_UNCONFIRMED")
        proof_kind = "legacy_GRACEFUL_retained_handle_branch"
    else:
        return pending("NO_BOUND_EXIT_PROOF")
    if "remote_directory" in receipt and receipt.get("remote_cleanup") != "REMOVED":
        return pending("OWNED_REMOTE_TEMP_CLEANUP_UNCONFIRMED")
    if receipt.get("status") not in {"CLOSED", "FAILED_CLOSED", "FAIL", "FAIL_APP_EXIT", "FAIL_MCP_EXIT"}:
        return pending("RECEIPT_NOT_FINAL")
    if not (type(receipt.get("launcher_exit_code")) is int and receipt.get("completed_utc")):
        return pending("FINAL_LAUNCHER_RECEIPT_MISSING")
    healthy = (receipt["status"] == "CLOSED" and receipt.get("cleanup") == "GRACEFUL"
               and bool(receipt.get("app_image"))
               and (proof_kind.startswith("legacy_") or receipt.get("startup_qualified") is True)
               and (proof_kind.startswith("legacy_") or receipt.get("app_image_verified") is True
                    and proof.get("image_verified") is True)
               and receipt["app_exit_code"] == 0 and receipt["launcher_exit_code"] == 0
               and receipt.get("mcp_exit_code") == 0 and receipt.get("log_capture") == "COMPLETE")
    return {"state": "CLOSED" if healthy else "FAILED_CLOSED", "reason": proof_kind,
            "app_pid": receipt["app_pid"], "app_birth_utc": receipt["app_birth_utc"],
            "app_exit_code": receipt["app_exit_code"], "launcher_exit_code": receipt["launcher_exit_code"],
            "app_image_observed": receipt.get("app_image"),
            "app_image_verified": receipt.get("app_image_verified", bool(receipt.get("app_image")))}


def result_json(value, *, error=False):
    return {"content": [{"type": "text", "text": json_bytes(value).decode("utf-8").rstrip()}],
            "structuredContent": value, "isError": error}


def expired_before_queue():
    return result_json({"code": "DEADLINE_EXPIRED", "effect": "NOT_DISPATCHED",
                        "message": "The queue deadline expired before admission."}, error=True)


def png_scanline_passes(width, height, bits_per_pixel, interlaced):
    """Return byte ranges, row strides and sample counts for nonempty passes."""
    pattern = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
               (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)) if interlaced else ((0, 0, 1, 1),)
    passes = []
    offset = 0
    for x, y, dx, dy in pattern:
        columns = (width - x + dx - 1) // dx
        rows = (height - y + dy - 1) // dy
        if columns and rows:
            row_bytes = 1 + (columns * bits_per_pixel + 7) // 8
            end = offset + rows * row_bytes
            passes.append((offset, end, row_bytes, columns))
            offset = end
    return passes


def unfilter_indexed_png_row(row, previous, selector):
    # Indexed samples occupy packed bytes for every admitted bit depth.
    # All index depths therefore use a filter byte distance of one.
    left = corner = 0
    if selector == 1:  # Sub
        for column, filtered in enumerate(row):
            row[column] = left = (filtered + left) & 255
    elif selector == 2:  # Up
        for column, (filtered, above) in enumerate(zip(row, previous)):
            row[column] = (filtered + above) & 255
    elif selector == 3:  # Average
        for column, (filtered, above) in enumerate(zip(row, previous)):
            row[column] = left = (filtered + (left + above) // 2) & 255
    elif selector == 4:  # Paeth
        for column, (filtered, above) in enumerate(zip(row, previous)):
            distance_left = abs(above - corner)
            distance_above = abs(left - corner)
            distance_corner = abs(left + above - 2 * corner)
            if distance_left <= distance_above and distance_left <= distance_corner:
                prediction = left
            else:
                prediction = above if distance_above <= distance_corner else corner
            row[column] = left = (filtered + prediction) & 255
            corner = above


class IndexedPngRows:
    """Check a short palette using only the current and preceding packed rows."""

    def __init__(self, passes, bit_depth, palette_entries):
        self.passes = iter(passes)
        self.bit_depth = bit_depth
        mask = (1 << bit_depth) - 1
        self.valid_bytes = bytes(value for value in range(256) if all(
            ((value >> shift) & mask) < palette_entries for shift in range(0, 8, bit_depth)))
        self.rows_left = 0
        self.partial = bytearray()

    def consume(self, inflated):
        data = memoryview(inflated)
        offset = 0
        while offset < len(data):
            if self.rows_left == 0:
                start, end, self.stride, columns = next(self.passes)
                self.rows_left = (end - start) // self.stride
                self.previous = bytes(self.stride - 1)
                self.padding = 8 * (self.stride - 1) - columns * self.bit_depth
            count = min(self.stride - len(self.partial), len(data) - offset)
            self.partial.extend(data[offset:offset + count])
            offset += count
            if len(self.partial) == self.stride:
                row = self.partial[1:]
                unfilter_indexed_png_row(row, self.previous, self.partial[0])
                # Ignore low padding bits for validation only. Keep them for the next filter.
                complete = row[:-1] if self.padding else row
                require(not complete.translate(None, self.valid_bytes)
                        and (not self.padding or (row[-1] & (255 << self.padding)) in self.valid_bytes),
                        "CAPTURE_UNVERIFIED", "PNG pixel index is outside its palette.")
                self.previous = row
                self.partial.clear()
                self.rows_left -= 1


def consume_png_idat(inflater, payload, scanline_passes, emitted, indexed_rows):
    block_size = 64 * 1024
    total = scanline_passes[-1][1]
    for offset in range(0, len(payload), block_size):
        if inflater.eof:
            break
        block = payload[offset:offset + block_size]
        while block and not inflater.eof:
            try:
                inflated = inflater.decompress(block, min(block_size, total - emitted + 1))
            except zlib.error as error:
                raise ToolFailure("CAPTURE_UNVERIFIED", "PNG image data has an invalid zlib stream.") from error
            end = emitted + len(inflated)
            require(end <= total, "CAPTURE_UNVERIFIED", "PNG image data exceeds its IHDR dimensions.")
            for pass_start, pass_end, row_bytes, _ in scanline_passes:
                start = max(pass_start, emitted)
                stop = min(pass_end, end)
                # Align to the pass's row starts, even when this block begins mid-row.
                first_filter = start + (pass_start - start) % row_bytes
                if first_filter < stop:
                    filters = inflated[first_filter - emitted:stop - emitted:row_bytes]
                    require(max(filters) <= 4, "CAPTURE_UNVERIFIED", "PNG scanline uses an unknown filter.")
            if indexed_rows is not None:
                indexed_rows.consume(inflated)
            emitted = end
            block = inflater.unconsumed_tail
    return emitted


def verify_png_chunks(image, scanline_passes, *, color, bit_depth):
    """Check the container, filtered rows, and samples of a short indexed palette."""
    data = memoryview(image)
    offset = 8
    emitted = 0
    inflater = zlib.decompressobj()
    indexed_rows = None
    saw_idat = False
    after_idat = False
    palette_entries = 0
    seen_transparency = False
    chunks = 0
    text_chunks = 0
    text_bytes = 0
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        require(kind.isalpha(), "CAPTURE_UNVERIFIED", "PNG chunk type must contain four ASCII letters.")
        require(offset == 8 or kind != b"IHDR", "CAPTURE_UNVERIFIED", "PNG has a second IHDR chunk.")
        end = offset + 8 + length
        require(end + 4 <= len(data), "CAPTURE_UNVERIFIED", "PNG chunk is truncated.")
        chunks += 1
        require(chunks <= MAX_PNG_CHUNKS, "CAPTURE_LIMIT", "PNG chunk count exceeds the MSS frame budget.")
        # Bit 5 of the first byte distinguishes ancillary chunks.
        require((kind[0] & 0x20) != 0 or kind in {b"IHDR", b"PLTE", b"IDAT", b"IEND"},
                "CAPTURE_UNVERIFIED", "PNG has an unknown critical chunk.")
        require(kind not in {b"acTL", b"fcTL", b"fdAT", b"iCCP", b"zTXt"},
                "CAPTURE_UNVERIFIED", "PNG animation or compressed metadata is not admitted.")
        require(kind != b"eXIf", "CAPTURE_UNVERIFIED", "PNG EXIF metadata is not admitted for guest frames.")
        require(kind != b"gAMA" or length == 4, "CAPTURE_UNVERIFIED", "PNG gAMA must contain four bytes.")
        if kind in (b"tEXt", b"iTXt"):
            text_chunks += 1
            text_bytes += length
            require(text_chunks <= MAX_PNG_TEXT_CHUNKS and text_bytes <= MAX_PNG_TEXT_BYTES,
                    "CAPTURE_LIMIT", "PNG text metadata exceeds the MSS frame budget.")
        checksum, = struct.unpack_from(">I", data, end)
        require(zlib.crc32(data[offset + 4:end]) == checksum,
                "CAPTURE_UNVERIFIED", "PNG chunk checksum does not match.")
        if kind == b"iTXt":
            start = offset + 8
            keyword_end = image.find(b"\0", start, min(end, start + 80))
            require(keyword_end > start, "CAPTURE_UNVERIFIED", "PNG iTXt has an invalid keyword length.")
            require(keyword_end + 3 <= end, "CAPTURE_UNVERIFIED", "PNG iTXt has incomplete compression fields.")
            require(image[keyword_end + 1] == 0, "CAPTURE_UNVERIFIED",
                    "PNG iTXt compressed text or an invalid compression flag is not admitted.")
            # Skip the keyword NUL and the two fixed compression bytes.
            language_end = image.find(b"\0", keyword_end + 3, end)
            require(language_end != -1 and image.find(b"\0", language_end + 1, end) != -1,
                    "CAPTURE_UNVERIFIED", "PNG iTXt is missing a field separator.")
        if kind == b"IDAT":
            require(not after_idat, "CAPTURE_UNVERIFIED", "PNG image data chunks must be consecutive.")
            require(color != 3 or palette_entries > 0,
                    "CAPTURE_UNVERIFIED", "Indexed PNG image data requires a palette.")
            if not saw_idat and color == 3 and palette_entries < (1 << bit_depth):
                indexed_rows = IndexedPngRows(scanline_passes, bit_depth, palette_entries)
            saw_idat = True
            emitted = consume_png_idat(inflater, data[offset + 8:end], scanline_passes, emitted, indexed_rows)
        else:
            after_idat = saw_idat
            if kind == b"PLTE":
                max_entries = (1 << bit_depth) if color == 3 else 256
                require(color in (2, 3, 6) and not (palette_entries or seen_transparency or saw_idat)
                        and 3 <= length <= 3 * max_entries and length % 3 == 0,
                        "CAPTURE_UNVERIFIED", "PNG palette length, placement or color type is invalid.")
                palette_entries = length // 3
            elif kind == b"tRNS":
                valid_length = ((color == 0 and length == 2) or (color == 2 and length == 6)
                                or (color == 3 and palette_entries > 0 and length <= palette_entries))
                require(not (seen_transparency or saw_idat) and valid_length,
                        "CAPTURE_UNVERIFIED", "PNG transparency length, placement or color type is invalid.")
                # The pinned Desktop decoder compares 16-bit tRNS keys in native byte order.
                require(bit_depth != 16 or all(data[i] == data[i + 1] for i in range(offset + 8, end, 2)),
                        "CAPTURE_UNVERIFIED", "PNG 16-bit transparency with unequal sample bytes is unsupported.")
                seen_transparency = True
        offset = end + 4
        if kind == b"IEND":
            require(length == 0 and offset == len(data) and inflater.eof and emitted == scanline_passes[-1][1],
                    "CAPTURE_UNVERIFIED", "PNG image data or final chunk is incomplete.")
            return
    raise ToolFailure("CAPTURE_UNVERIFIED", "PNG has no complete final chunk.")


def native_json(result):
    require(not result.get("isError"), "REMOTE_ERROR", "Makepad returned an error.")
    try:
        payload = "\n".join(part["text"] for part in result["content"] if part["type"] == "text")
        return json.loads(payload, object_pairs_hook=unique_json_object)
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise ToolFailure("REMOTE_ERROR", "Expected a structured Makepad response.") from error


def read_remote_discovery_snapshot(path):
    def identity(stream):
        observed = os.fstat(stream.fileno())
        return observed.st_dev, observed.st_ino, observed.st_size, observed.st_mtime_ns

    try:
        # The pinned PID selector reads every registry filename whose PID parses as u32.
        # This directory belongs to one guest. Refuse other candidates before the native walk.
        found = False
        with os.scandir(local_path(path.parent, directory=True)) as entries:
            for entry in entries:
                if entry.name == path.name:
                    found = True
                    continue
                match = re.fullmatch(r"makepad-remote-\+?([0-9]+)\.json", entry.name)
                if match:
                    digits = match[1].lstrip("0")
                    require(len(digits) > 10 or int(digits or "0") > 0xFFFFFFFF,
                            "IDENTITY_UNVERIFIED", "Owned Remote registry contains another candidate.")
        require(found, "IDENTITY_UNVERIFIED", "Owned Remote discovery file is missing.")
        with hold_regular_read(local_path(path), share_updates=True, expected_path=path) as stream:
            before = identity(stream)
            payload = stream.read(MAX_REMOTE_DISCOVERY_BYTES + 1)
            after = identity(stream)
        require(len(payload) <= MAX_REMOTE_DISCOVERY_BYTES, "IDENTITY_UNVERIFIED",
                "Owned Remote discovery exceeds the MSS byte budget.")
        require(before == after and after[1] != 0 and after[2] == len(payload),
                "IDENTITY_UNVERIFIED", "Owned Remote discovery changed during read.")
        return after, payload
    except (OSError, ValueError):
        raise ToolFailure("IDENTITY_UNVERIFIED", "Owned Remote discovery is unavailable.") from None


def remote_process_matches(value, pid, *, image_name):
    if not isinstance(value, dict) or type(value.get("pid")) is not int or value["pid"] != pid:
        return False
    application = value.get("app")
    return isinstance(application, str) and application.lower() == image_name.lower()


def discovery_endpoint_digest(payload, pid, image_name):
    def unique_fields(pairs):
        fields = dict(pairs)
        # Makepad selects the first matching field. Refuse ambiguous JSON.
        if len(fields) != len(pairs):
            raise ValueError("Duplicate discovery field")
        return fields

    try:
        discovery = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_fields)
        require(remote_process_matches(discovery, pid, image_name=image_name)
                and re.fullmatch(r"tcp:127\.0\.0\.1:[0-9]+", discovery.get("socket", ""))
                and re.fullmatch(r"[0-9a-f]{64}", discovery.get("token", "")),
                "IDENTITY_UNVERIFIED", "Owned Remote discovery changed.")
        # A late service registration may rewrite caps without changing the endpoint.
        endpoint = [discovery[key] for key in ("pid", "app", "socket", "token")]
        endpoint.append(discovery.get("started_ms"))
        return hashlib.sha256(json.dumps(endpoint, ensure_ascii=True).encode("ascii")).hexdigest()
    except (TypeError, ValueError, RecursionError):
        # Parse failures must not expose the token in error reporting.
        raise ToolFailure("IDENTITY_UNVERIFIED", "Owned Remote discovery is unavailable.") from None


def window_rows_by_id(rows):
    if not isinstance(rows, list):
        return None
    by_id = {}
    for row in rows:
        window_id = row.get("i") if isinstance(row, dict) else None
        if type(window_id) is not int or window_id < 0 or window_id in by_id:
            return None
        by_id[window_id] = row
    return by_id


def single_build_window(status, window_id):
    if not isinstance(status, dict):
        return False
    windows = window_rows_by_id(status.get("w"))
    closed = window_rows_by_id(status.get("closed", []))
    return (windows is not None and len(windows) == 1 and window_id in windows
            and closed is not None and window_id not in closed)


def build_observation(result, semantic_window):
    if result.get("isError") or not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", semantic_window):
        return None
    try:
        data = native_json(result)
        trees = data["trees"]
        count = data["count"]
        if not isinstance(trees, list) or len(trees) != 1 or not isinstance(trees[0], dict):
            return None
        tree = trees[0]
        updates, nodes = tree.get("updates"), tree.get("nodes")
        if (tree.get("window") == semantic_window and type(count) is int and isinstance(nodes, list)
                and count == len(nodes) and type(updates) is int and updates >= 0):
            return count, updates
    except (ToolFailure, KeyError, TypeError):
        return None
    return None


def raw_input_refusal(name, args, result, makepad_revision):
    # Makepad MCP prefixes built-in tool failures with the native outcome.
    try:
        part, = result["content"]
        text = part["text"]
        if part.get("type") != "text" or not text.startswith("failed: "):
            return None
        refusal = json.loads(text.removeprefix("failed: "))
        error = refusal.get("err")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None
    if not isinstance(error, str):
        return None
    if refusal.get("applied") is False and error in {"user_intervened", "user_interacting"}:
        return refusal
    if name == "mss_ui_key" and "c" in args and error == f"bad key code {args['c']}":
        return refusal
    # This pinned DropFile handler returns this exact error before injecting its sole event.
    if (name == "mss_ui_drop" and makepad_revision.lower() == PREVIEW_GUEST_REVISION
            and refusal == {"err": "drop coordinates are outside the window"}):
        return refusal
    return None


def valid_docx_filename(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w.-]{6,120}", name)
            or name.startswith(".") or not name.lower().endswith(".docx") or len(name.encode("utf-8")) > 120):
        return False
    stem = name[:-5]
    if stem.endswith("."):
        return False
    device = stem.split(".", 1)[0].upper()
    return re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]", device) is None


def writer_decimal(value):
    return (isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,19}", value) is not None
            and int(value) < 2**64)


def verified_saved_file(directory, name, reported_size):
    destination = directory / name
    with hold_regular_read(destination, expected_path=local_path(destination)) as stream:
        size = os.fstat(stream.fileno())
        require(size.st_nlink == 1 and size.st_size == reported_size,
                "SAVE_UNVERIFIED", "Saved file size or identity could not be verified.")
        digest = hashlib.sha256()
        remaining = reported_size
        while remaining:
            data = stream.read(min(remaining, 65536))
            require(bool(data), "SAVE_UNVERIFIED", "Saved file was truncated.")
            digest.update(data)
            remaining -= len(data)
        require(not stream.read(1), "SAVE_UNVERIFIED", "Saved file changed size.")
    return digest.hexdigest()


def validate(name, args):
    schema = SCHEMAS.get(name)
    require(schema is not None, "UNKNOWN_TOOL", "Unknown MSS tool.")
    require(isinstance(args, dict), "INVALID_ARGUMENT", "Arguments must be an object.")
    fields = schema["properties"]
    require(set(args) <= set(fields) and set(schema["required"]) <= set(args),
            "INVALID_ARGUMENT", "Unexpected or missing arguments. Use the tool schema.")
    for key, value in args.items():
        field = fields[key]
        if key in {"if_user_seq", "if_frame_sequence"}:
            label = "Activity sequence" if key == "if_user_seq" else "Frame sequence"
            require(type(value) is int and field["minimum"] <= value <= field["maximum"],
                    "INVALID_ARGUMENT", f"{label} must be an integer from 0 to 2^63-1.")
            continue
        kind = field["type"]
        valid = {
            "string": lambda: isinstance(value, str) and len(value) <= 32000 and "\x00" not in value,
            "integer": lambda: type(value) is int and -(2**31) <= value < 2**31,
            "number": lambda: type(value) in (int, float) and abs(value) <= 2**31 and math.isfinite(value),
            "boolean": lambda: type(value) is bool,
            "array": lambda: isinstance(value, list),
        }[kind]()
        require(valid and ("enum" not in field or value in field["enum"]),
                "INVALID_ARGUMENT", f"Invalid value for {key}.")
    if name == "mss_run_sequence":
        validate_sequence(args)
    elif "timeout_ms" in args:
        require(1 <= args["timeout_ms"] <= 15000, "INVALID_ARGUMENT", "timeout_ms must be 1–15000.")
    if "queue_timeout_ms" in args:
        require(1 <= args["queue_timeout_ms"] <= 30000,
                "INVALID_ARGUMENT", "queue_timeout_ms must be 1–30000; only limits time before dispatch.")
    if "n" in args:
        require(1 <= args["n"] <= 500, "INVALID_ARGUMENT", "n must be 1–500.")
    if "scale" in args:
        require(0.25 <= args["scale"] <= 2, "INVALID_ARGUMENT", "scale must be 0.25–2.")
    if name == "mss_grab":
        require(not args.get("frame_binding") or args.get("geometry"),
                "INVALID_ARGUMENT", "Frame binding requires a geometry preview.")
        if args.get("geometry"):
            require(args.get("preview") and args.get("scale", 1) == 1,
                    "INVALID_ARGUMENT", "Geometry requires an unscaled compact preview.")
        require(not (args.get("metadata_only") and args.get("preview")),
                "INVALID_ARGUMENT", "Metadata-only replies are for retained captures.")
    if name == "mss_resize":
        require(args["w"] >= 0 and all(1 <= args[key] <= 16384 for key in ("width", "height")),
                "INVALID_ARGUMENT", "Use a nonnegative window ID and width/height of 1–16384 layout points.")
    if name in RAW_INPUT:
        validate_input(name, args)


def validate_sequence(args):
    def valid_selector(selector):
        return (isinstance(selector, dict) and set(selector) in ({"path"}, {"name"})
                and all(isinstance(v, str) and 1 <= len(v) <= 256 and "\x00" not in v
                        for v in selector.values()))

    def valid_value(value):
        return isinstance(value, str) and len(value) <= 1024 and "\x00" not in value

    steps = args["steps"]
    require(1 <= len(steps) <= SEQUENCE_MAX_STEPS and 1 <= args.get("timeout_ms", 10000) <= 30000
            and len(json.dumps(args, separators=(",", ":"))) <= SEQUENCE_MAX_BYTES
            and re.fullmatch(r"[0-9]+:[0-9]+", args["w"]) is not None,
            "INVALID_ARGUMENT", "Sequence length, window, byte limit or deadline is invalid.")
    for step in steps:
        require(isinstance(step, dict) and isinstance(step.get("action"), str),
                "INVALID_ARGUMENT", "Each sequence step needs an action.")
        action = step["action"]
        require(action in SEQUENCE_ACTIONS, "UNSUPPORTED", "This sequence action is not supported.")
        fields = {"action", "verify"}
        if action != "expect":
            fields.add("target")
            require(valid_selector(step.get("target")), "INVALID_ARGUMENT", "Invalid action selector.")
        if action == "set_value":
            fields.add("value")
            require(valid_value(step.get("value")), "INVALID_ARGUMENT", "Invalid set_value text.")
        require(fields <= set(step) <= fields | {"wait_ms"} and type(step.get("wait_ms", 1000)) is int
                and 1 <= step.get("wait_ms", 1000) <= 10000,
                "INVALID_ARGUMENT", "Unexpected sequence fields or invalid wait_ms.")
        expected = step["verify"]
        require(isinstance(expected, dict) and set(expected) in ({"target", "count"}, {"target", "value"})
                and valid_selector(expected.get("target"))
                and (valid_value(expected["value"]) if "value" in expected else
                     type(expected["count"]) is int and 0 <= expected["count"] <= 64),
                "INVALID_ARGUMENT", "A sequence step needs one explicit count or value postcondition.")


def validate_input(name, args):
    require(args["w"] >= 0, "INVALID_ARGUMENT", "Window must be nonnegative.")
    geometry = INPUT_GEOMETRY.keys() & args.keys()
    require(not geometry or geometry == INPUT_GEOMETRY.keys() and all(args[key] > 0 for key in geometry),
            "INVALID_ARGUMENT", "Supply positive if_layout_width, if_layout_height and if_dpi together.")
    require("if_frame_sequence" not in args or geometry,
            "INVALID_ARGUMENT", "Frame sequence requires the geometry guards.")
    if name == "mss_ui_key":
        require(("c" in args) != ("t" in args), "INVALID_ARGUMENT", "Supply exactly one of c or t.")
        if "t" in args:
            require(not (args.keys() & (MODIFIERS.keys() | {"k"})),
                    "INVALID_ARGUMENT", "Text does not take a key kind or modifiers.")
            require(args["t"] and all(category(char) not in {"Cc", "Cs", "Zl", "Zp"} for char in args["t"]),
                    "INVALID_ARGUMENT", "Use nonempty text without control characters or invalid Unicode.")
            return
        code = args["c"].lower()
        require(re.fullmatch(r"[a-z0-9]{1,24}", code) and args.get("k", "press") in {"down", "up", "press"},
                "INVALID_ARGUMENT", "Use a Makepad key name and press, down, or up.")
        clipboard_chord = (
            args.get("ctrl") and code in {"c", "v", "x", "keyc", "keyv", "keyx", "insert"}
            or args.get("shift") and code in {"insert", "delete", "del"}
        )
        require(not clipboard_chord, "SHARED_CLIPBOARD", "Clipboard shortcuts are not app-local.")
        return

    require(args["x"] >= 0 and args["y"] >= 0, "INVALID_ARGUMENT", "Use nonnegative window-local points.")
    if name == "mss_ui_drop":
        file = args["file"]
        require(re.fullmatch(r"[\w.-]{1,240}", file) and not file.endswith(".") and not Path(file).is_reserved(),
                "INVALID_ARGUMENT", "Use a file basename from this app's artifact directory.")
        return

    kind = args["k"]
    require(kind in POINTER_KINDS and 0 <= args.get("b", 0) <= 2,
            "INVALID_ARGUMENT", "Use a supported pointer event and a button in 0–2.")
    if kind == "scroll":
        dx, dy = args.get("dx", 0), args.get("dy", 0)
        require(0 < max(abs(dx), abs(dy)) <= 10000,
                "INVALID_ARGUMENT", "Scroll needs a nonzero delta bounded to 10000 points.")
    else:
        require(not ({"dx", "dy"} & args.keys()), "INVALID_ARGUMENT", "Deltas belong to scroll.")
    if kind == "drag":
        require(args.get("x1", -1) >= 0 and args.get("y1", -1) >= 0 and 1 <= args.get("steps", 12) <= 60,
                "INVALID_ARGUMENT", "Drag needs a nonnegative endpoint and 1–60 steps.")
    else:
        require(not ({"x1", "y1", "steps"} & args.keys()), "INVALID_ARGUMENT", "Endpoints and steps belong to drag.")


def write_pipe(stream, data, deadline, *, closing=None, shutdown_event=None,
               dispatch_deadline=None, before_send=None):
    """Write one frame. Recheck dispatch until its first positive or uncertain write."""
    view = memoryview(data)
    fd = stream.fileno()
    while view:
        record_start = before_send() if before_send is not None else None
        check_transport_shutdown(shutdown_event)
        if closing is not None and closing.is_set():
            raise TransportFailure("Makepad MCP transport is no longer usable.")
        now = monotonic()
        wait_until = deadline
        if dispatch_deadline is not None:
            require(now < dispatch_deadline, "DEADLINE_EXPIRED",
                    "The queue deadline passed before any bytes were sent to Makepad.")
            require(now < deadline, "REMOTE_BUSY", "Makepad MCP could not accept the request.")
            wait_until = min(deadline, dispatch_deadline)
        elif now >= deadline:
            raise PeerTimeout("MSS pipe write timed out.", deadline)
        try:
            count = os.write(fd, view)
        except BlockingIOError as error:
            count = getattr(error, "characters_written", 0)
        except OSError:
            if record_start is not None:
                record_start()
            raise
        if count:
            if record_start is not None:
                record_start()
            dispatch_deadline = None
            before_send = None
            view = view[count:]
        else:
            sleep(max(0, min(0.01, wait_until - monotonic())))


def drain_peer_stderr(source, log, log_path):
    observed = written = discarded = 0
    error = None
    drained = False
    with source:
        try:
            while chunk := source.read(65536):
                keep = min(len(chunk), max(0, MAX_PEER_STDERR_BYTES - observed))
                observed += len(chunk)
                discarded += len(chunk) - keep
                if keep and error is None:
                    try:
                        actual = log.write(chunk[:keep])
                        written += actual
                        if actual != keep:
                            error = "LOG_WRITE_FAILED"
                    except OSError:
                        error = "LOG_WRITE_FAILED"
            drained = True
        except OSError:
            error = error or "LOG_READ_FAILED"
        finally:
            try:
                log.close()
            except OSError:
                written = None
                error = error or "LOG_CLOSE_FAILED"
    status = "INCOMPLETE" if error else "TRUNCATED_BY_LIMIT" if discarded else "COMPLETE"
    receipt = {"status": status, "limit_bytes": MAX_PEER_STDERR_BYTES, "observed_bytes": observed,
               "written_bytes": written, "discarded_by_limit_bytes": discarded, "drained": drained, "error": error}
    write_peer_stderr_receipt(log_path, receipt)


def write_peer_stderr_receipt(log_path, receipt):
    try:
        with log_path.with_suffix(".json").open("xb") as output:
            output.write(json_bytes(receipt))
    except OSError:
        report_diagnostic("[mss] Unable to persist the peer stderr receipt.")


class Peer:
    """The existing Makepad stdio connection, with one bounded request at a time."""

    def __init__(self, plan, log_path, *, configure=True, shutdown_event=None, before_start=None):
        self.shutdown_event = shutdown_event
        self.sequence = 0
        self.lock = RLock()
        self.pending = bytearray()
        self.failed = False
        self.closing = Event()
        self.stdout_nonblocking = False
        self.log_thread = None
        self._stderr_log_path = log_path
        self._stderr_log = log = log_path.open("xb", buffering=0) if log_path is not None else None
        try:
            if before_start is not None:
                before_start()
            self.process = subprocess.Popen(
                plan.command, executable=plan.command[0], cwd=plan.cwd, env=plan.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE if log is not None else subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                bufsize=0,
            )
        except BaseException:
            if log is not None:
                log.close()
            raise

        if configure:
            try:
                self.configure_pipes()
            except TransportFailure:
                self.close()
                raise

    def configure_pipes(self):
        # Deferred callers already retain this object if worker startup fails.
        if self._stderr_log is not None:
            try:
                worker = Thread(target=self._drain_stderr, name="mss-peer-stderr",
                                args=(self.process.stderr, self._stderr_log, self._stderr_log_path), daemon=True)
                worker.start()
            except (OSError, RuntimeError) as error:
                self.failed = True
                raise TransportFailure("Makepad MCP stderr worker could not be started.") from error
            self.log_thread = worker
            self._stderr_log = None
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        except OSError as error:
            self.failed = True
            raise TransportFailure("Makepad MCP pipes could not be configured.") from error
        self.stdout_nonblocking = True

    def _drain_stderr(self, source, log, path):
        try:
            drain_peer_stderr(source, log, path)
        finally:
            release_quota(getattr(self, "log_quota", None))

    def _check_ready(self):
        check_transport_shutdown(self.shutdown_event)
        if not self.stdout_nonblocking or self.failed or self.closing.is_set():
            raise TransportFailure("Makepad MCP transport is no longer usable.")

    def _send(self, message, deadline, *, dispatch_deadline=None, before_send=None):
        self._check_ready()
        write_pipe(self.process.stdin, json_bytes(message), deadline, closing=self.closing,
                   shutdown_event=self.shutdown_event, dispatch_deadline=dispatch_deadline, before_send=before_send)

    def send(self, message, *, dispatch_deadline=None, reply_deadline=None):
        self._exchange(message, 28, expect_reply=False, dispatch_deadline=dispatch_deadline,
                       reply_deadline=reply_deadline)

    def request(self, method, params, timeout=28, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        return self._exchange({"method": method, "params": params}, timeout, expect_reply=True,
                              dispatch_deadline=dispatch_deadline, before_send=before_send,
                              reply_deadline=reply_deadline)

    def _acquire_exchange_lock(self, deadline):
        if self.shutdown_event is None:
            return self.lock.acquire(timeout=max(0, deadline - monotonic()))
        while True:
            check_transport_shutdown(self.shutdown_event)
            remaining = deadline - monotonic()
            if self.lock.acquire(timeout=max(0, min(0.01, remaining))):
                return True
            if remaining <= 0:
                return False

    def _exchange(self, message, timeout, *, expect_reply, dispatch_deadline=None, before_send=None,
                  reply_deadline=None):
        deadline = monotonic() + timeout
        observation_deadline = reply_deadline is not None and reply_deadline <= deadline
        if observation_deadline:
            deadline = reply_deadline
        lock_deadline = deadline if dispatch_deadline is None else min(deadline, dispatch_deadline)
        if not self._acquire_exchange_lock(lock_deadline):
            if dispatch_deadline is not None:
                require(monotonic() < dispatch_deadline, "DEADLINE_EXPIRED",
                        "The queue deadline passed while waiting for the Makepad channel.")
                raise ToolFailure("REMOTE_BUSY", "Makepad MCP connection is busy.")
            raise TransportFailure("Makepad MCP connection is busy.")
        try:
            if dispatch_deadline is not None:
                now = monotonic()
                require(now < dispatch_deadline, "DEADLINE_EXPIRED",
                        "The queue deadline passed before sending to Makepad.")
                require(now < deadline, "REMOTE_BUSY", "Makepad MCP connection is busy.")
            if expect_reply:
                request_id = self.sequence + 1
                if dispatch_deadline is None:
                    self.sequence = request_id
                message = {"jsonrpc": "2.0", "id": request_id, **message}
            self._send(message, deadline, dispatch_deadline=dispatch_deadline, before_send=before_send)
            if expect_reply:
                self.sequence = request_id
                if observation_deadline:
                    result = self._receive(deadline, observation=True)
                else:
                    result = self._receive(deadline)
                if message["method"] == "tools/call" and type(result.get("isError", False)) is not bool:
                    raise TransportFailure("Makepad MCP returned a non-Boolean tool error flag.")
                return result
        except (OSError, ValueError, RecursionError, TransportFailure) as error:
            # A partial write or late response makes later use of this stream unsafe.
            self.failed = True
            self.pending.clear()
            if isinstance(error, TransportFailure):
                raise
            raise TransportFailure("Makepad MCP stdio failed.") from error
        finally:
            self.lock.release()

    def _receive(self, deadline, *, observation=False):
        while True:
            self._check_ready()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise PeerTimeout("Makepad MCP response timed out.", deadline)
            end = self.pending.find(b"\n")
            if (end < 0 and len(self.pending) >= MAX_REPLY) or end >= MAX_REPLY:
                raise TransportFailure("Makepad MCP response exceeds its limit.")
            if end < 0:
                try:
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                except BlockingIOError:
                    sleep(min(0.01, remaining))
                    continue
                if not chunk:
                    raise TransportFailure("Makepad MCP closed stdout.")
                self.pending.extend(chunk)
                continue
            # The final LF is valid JSON whitespace. Avoid copying a complete reply
            # when there is no following message in the buffer.
            message = self.pending if end + 1 == len(self.pending) else self.pending[:end]
            response = parse_wire_json(message)
            self._check_ready()
            del self.pending[:end + 1]
            if isinstance(response, dict) and "id" not in response and str(response.get("method", "")).startswith("notifications/"):
                continue
            if (not isinstance(response, dict) or type(response.get("id")) is not int
                    or response["id"] != self.sequence or response.get("jsonrpc") != "2.0"):
                raise TransportFailure("Makepad MCP response does not match the request.")
            has_error = "error" in response
            if has_error:
                error = response["error"]
                if ("result" in response or not isinstance(error, dict)
                        or type(error.get("code")) is not int or not isinstance(error.get("message"), str)):
                    raise TransportFailure("Makepad MCP returned a malformed error.")
            elif not isinstance(response.get("result"), dict):
                raise TransportFailure("Makepad MCP returned a malformed result.")
            if monotonic() >= deadline:
                if observation:
                    # This exact read-only reply is consumed. The stream is still synchronized.
                    raise ToolFailure("DEADLINE_EXPIRED", "The queue deadline passed while decoding the observation.")
                raise PeerTimeout("Makepad MCP response timed out.", deadline)
            if has_error:
                raise ToolFailure("REMOTE_ERROR", "Makepad rejected the MCP request.")
            return response["result"]

    def call(self, name, args, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        return self.request("tools/call", {"name": name, "arguments": args},
                            dispatch_deadline=dispatch_deadline, before_send=before_send,
                            reply_deadline=reply_deadline)

    def close(self, *, deadline=None):
        self.closing.set()
        if deadline is None:
            deadline = monotonic() + PEER_CLOSE_TIMEOUT
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise ToolFailure("CLEANUP_PENDING", "Launcher channel did not release its I/O lock.")
        receipt = None
        try:
            if self._stderr_log is not None:
                receipt = self._close_unstarted_stderr()
            code = self._drain_close(deadline)
            if self.log_thread is not None:
                self.log_thread.join(timeout=max(0, min(2, deadline - monotonic())))
                if self.log_thread.is_alive():
                    report_diagnostic("[mss] Peer stderr drainage was not confirmed at close.")
            return code
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ToolFailure("CLEANUP_PENDING", "Launcher did not finish after EOF.") from error
        finally:
            self.lock.release()
            if receipt is not None:
                try:
                    write_peer_stderr_receipt(self._stderr_log_path, receipt)
                finally:
                    release_quota(getattr(self, "log_quota", None))

    def _close_unstarted_stderr(self):
        log, self._stderr_log = self._stderr_log, None
        receipt = {"status": "INCOMPLETE", "limit_bytes": MAX_PEER_STDERR_BYTES, "observed_bytes": 0,
                   "written_bytes": 0, "discarded_by_limit_bytes": 0, "drained": False,
                   "error": "LOG_THREAD_NOT_STARTED"}
        try:
            self.process.stderr.close()
        except OSError:
            receipt["stream_close_failed"] = True
        try:
            log.close()
        except OSError:
            receipt["written_bytes"] = None
        return receipt

    def _drain_close(self, deadline):
        stdin_close_failed = False
        try:
            stdin = self.process.stdin
            try:
                stdin.close()
            except OSError:
                stdin_close_failed = True
                if not stdin.closed:
                    raise
                # The handle is no longer usable. Observe exit under the original
                # deadline rather than inferring that the guest received EOF.
            stdout = self.process.stdout
            drain_stdout = self.stdout_nonblocking
            if (not drain_stdout and not stdout.closed and self.process.poll() is None
                    and monotonic() < deadline):
                try:
                    os.set_blocking(stdout.fileno(), False)
                except (OSError, ValueError):
                    pass
                else:
                    # This is only for cleanup. The failed transport stays closed to requests.
                    drain_stdout = True
            if not drain_stdout or stdout.closed:
                return self.process.wait(timeout=max(0, deadline - monotonic()))
            # The launcher may be flushing the last native reply before processing EOF.
            while self.process.poll() is None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.process.args, PEER_CLOSE_TIMEOUT)
                try:
                    chunk = os.read(stdout.fileno(), 65536)
                except BlockingIOError:
                    sleep(min(0.01, remaining))
                    continue
                except BrokenPipeError:
                    chunk = b""
                except OSError:
                    # Retire the unreadable pipe before waiting on the retained launcher.
                    break
                if not chunk:
                    return self.process.wait(timeout=max(0, deadline - monotonic()))
            else:
                return self.process.returncode
        finally:
            try:
                self.process.stdout.close()
            except OSError:
                report_diagnostic("[mss] Peer stdout close failed.")
            if stdin_close_failed:
                report_diagnostic("[mss] Peer stdin close failed.")
        try:
            return self.process.wait(timeout=max(0, deadline - monotonic()))
        finally:
            report_diagnostic("[mss] Peer stdout drain failed.")


def call_native_mutation(peer, name, args, *, deadline, before_dispatch, record_start, reply_deadline=None):
    """Use the queued authorization until the first positive or uncertain pipe write."""
    if deadline is None:
        if before_dispatch is not None:
            before_dispatch()
        record_start()
        return peer.call(name, args)

    started = False

    def prepare_send():
        record_operation = before_dispatch(defer_record=True, sending=True)

        def mark_started():
            nonlocal started
            started = True
            record_operation()
            record_start()

        return mark_started

    try:
        options = {} if reply_deadline is None else {"reply_deadline": reply_deadline}
        return peer.call(name, args, dispatch_deadline=deadline, before_send=prepare_send, **options)
    except TransportFailure as error:
        if started:
            raise
        if isinstance(error, RemoteShutdown):
            raise ToolFailure(error.code, str(error)) from error
        raise ToolFailure("REMOTE_UNAVAILABLE", "Makepad channel was unavailable before sending the request.") from error


class CaptureBudget:
    """Retained capture attempts by App ID within one MCP connection."""

    def __init__(self):
        self.counts = {}
        self.lock = Lock()

    def count(self, app_id):
        with self.lock:
            return self.counts.get(app_id, 0)

    def reserve(self, app_id):
        with self.lock:
            count = self.counts.get(app_id, 0)
            require(count < MAX_RETAINED_CAPTURES, "CAPTURE_QUOTA_EXHAUSTED",
                    "The retained capture limit for this connection and app is reached. Use compact preview.")
            # An attempted grab can leave evidence at its unique output path.
            self.counts[app_id] = count + 1

    def release(self, app_id):
        with self.lock:
            remaining = self.counts[app_id] - 1
            if remaining:
                self.counts[app_id] = remaining
            else:
                del self.counts[app_id]


class DirectPeerLogBudget:
    """Reserve stderr artifact pairs for additional Remote clients in one MCP connection."""

    def __init__(self):
        self.reserved = 0
        self.unretained = 0
        self.lock = Lock()

    def can_reserve(self):
        with self.lock:
            return self.reserved < MAX_DIRECT_PEER_LOGS

    def reserve(self, *, allow_retention=True):
        with self.lock:
            if allow_retention and self.reserved < MAX_DIRECT_PEER_LOGS:
                # Creating a Peer can leave its exclusive log even when bootstrap fails.
                self.reserved += 1
                return True
            self.unretained += 1
            return False

    def info(self):
        with self.lock:
            return {"pair_limit": MAX_DIRECT_PEER_LOGS, "retained_slots_reserved": self.reserved,
                    "attempts_without_stderr_retention": self.unretained}


def require_launch_mode_receipt(receipt, launch_mode, *, refusal_code="IDENTITY_UNVERIFIED"):
    visibility = receipt.get("window_visibility")
    require(launch_mode in LAUNCH_MODES and receipt.get("launch_mode", "hidden") == launch_mode
            and (visibility is None or (launch_mode == "visible" and visibility == "VISIBLE_AT_READY")),
            refusal_code, "Launcher receipt does not match the admitted launch mode.")
    if launch_mode == "visible" and (receipt.get("status") == "READY" or receipt.get("startup_qualified") is True):
        require(visibility == "VISIBLE_AT_READY", refusal_code,
                "Launcher did not establish an owned visible window at readiness.")


class App:
    def __init__(self, profile, app_id, directory, build_id=None, *, shutdown_event=None, capture_budget=None,
                 check_capture_storage=None, reserve_direct_log=None, can_retain_direct_log=None,
                 reserve_storage_quota=None, launch_mode="hidden"):
        self.shutdown_event = shutdown_event
        self.reserve_storage_quota = reserve_storage_quota
        self.launch_quota = None
        self.document_save_quota = None
        self.check_capture_storage = check_capture_storage
        self.reserve_direct_log = reserve_direct_log if reserve_direct_log is not None else DirectPeerLogBudget().reserve
        self.can_retain_direct_log = can_retain_direct_log
        self.profile = profile
        self.launch_mode = launch_mode
        self.app_id = app_id
        self.directory = directory
        self.artifacts = directory / "artifacts"
        self.stack = ExitStack()
        self.peer = None
        self.plan = None
        self.identity = None
        self.remote_endpoint_sha256 = None
        self.receipt_path = None
        self.state = "STARTING"
        self.channel_state_lock = Lock()
        self.cleanup_started = False
        self.requested_build = build_id
        self.clear_build_evidence()
        self.os_identity = None
        self.participant = False
        self.detach_membership = "ACTIVE"
        self.detach_attempted_peers = set()
        self.read_peer = None
        self.failed_read_peer = None
        self.snapshot_names = set()
        self.capture_budget = capture_budget if capture_budget is not None else CaptureBudget()
        self.read_lock = RLock()
        self.terminal_receipt = None
        self.cleanup_detail = None
        self.last_cleanup_observation = None
        self.auxiliary_cleanup_pending = False
        self.resource_release_unconfirmed = False
        self.fixture_closed_without_report = False
        self.launcher_sha256 = None
        self.launcher_start_attempted = False
        self.startup_failed = False
        self.launch_publication_uncertain = False

    def clear_build_evidence(self):
        self.build_precondition = None
        self.build_action = None
        self.build_tree_observed = False
        self.build_png = None
        self.build_action_dispatched = False
        self.build_postcondition = None

    def record(self):
        process = self.identity or self.terminal_receipt or {}
        return {
            "app_id": self.app_id, "profile": self.profile, "state": self.state,
            "launch_mode": self.launch_mode, "pid": process.get("app_pid"),
            "app": self.plan.app_image.name if self.plan else None,
            "build_id": self.plan.build_id if self.plan else None,
            "app_sha256": self.plan.app_sha256 if self.plan else None,
            "app_birth_utc": process.get("app_birth_utc"),
            "artifact_dir": str(self.artifacts),
            "launcher_receipt": str(self.receipt_path) if self.receipt_path else None,
            "windows_session_id": self.os_identity["windows_session"] if self.os_identity else None,
            "cleanup_reason": self.cleanup_detail.get("reason") if self.cleanup_detail else None,
            "launcher_start_attempted": self.launcher_start_attempted,
            "startup_failed": self.startup_failed,
        }

    def human_view_capabilities(self, *, can_control):
        # Keep the current Human View admission scope separate from AI Direct.
        resize = (can_control and self.profile == "rudraoffice" and self.plan.access == "semantic"
                  and {"ui__status", "ui__grab", "ui__resize"} <= self.native_tools)
        return {"human_view_resize": resize,
                "human_view_control": resize and {"ui__activity", "ui__key", "ui__mouse"} <= self.native_tools}

    def receipt(self, *, failed_launcher_code=None):
        candidates = list(self.plan.session_root.glob("*/session.json"))
        require(len(candidates) == 1, "IDENTITY_UNVERIFIED", "Expected one owned launcher receipt.")
        try:
            self.receipt_path = local_path(candidates[0])
            receipt = parse_launcher_receipt(read_launcher_receipt_bytes(self.receipt_path))
            require_launch_mode_receipt(receipt, self.launch_mode)
            for field in ("profile_sha256", "app_sha256", "remote_sha256"):
                digest = receipt.get(field)
                require(isinstance(digest, str) and digest.lower() == getattr(self.plan, field).lower(),
                        "IDENTITY_UNVERIFIED", "Launcher receipt does not match the admitted profile.")
            require(
                receipt["makepad_revision_declared"] == self.plan.makepad_revision
                and Path(receipt.get("app_image_expected") or receipt["app_image"]) == self.plan.app_image
                and (receipt.get("app_image") is None or Path(receipt["app_image"]) == self.plan.app_image)
                and bool(receipt["session_id"]),
                "IDENTITY_UNVERIFIED", "Launcher receipt does not match the admitted profile.",
            )
            require(receipt.get("status") not in {"READY", "CLOSED"} or bool(receipt.get("app_image")),
                    "IDENTITY_UNVERIFIED", "A successful lifecycle needs the observed image identity.")
            if self.launcher_sha256 and ("receipt_revision" in receipt or "launcher_script_sha256" in receipt):
                launcher_digest = receipt.get("launcher_script_sha256")
                require(isinstance(launcher_digest, str) and launcher_digest.lower() == self.launcher_sha256.lower(),
                        "IDENTITY_UNVERIFIED", "Launcher source binding is missing or changed.")
            if receipt.get("profile_id"):
                require(candidates[0].parent.name == receipt["profile_id"] + "-" + receipt["session_id"],
                        "IDENTITY_UNVERIFIED", "Receipt session directory changed.")
            if receipt.get("app_start_attempted") is False:
                require(failed_launcher_code is not None, "IDENTITY_UNVERIFIED",
                        "A pre-start refusal requires an observed launcher exit.")
                self.confirm_prestart_refusal(receipt, failed_launcher_code)
                return receipt
            require(type(receipt["app_pid"]) is int and receipt["app_pid"] > 0 and bool(receipt["app_birth_utc"]),
                    "IDENTITY_UNVERIFIED", "The launcher receipt lacks guest process identity.")
            if self.identity:
                require(all(receipt[key] == value for key, value in self.identity.items())
                        and ("remote_directory" in receipt) == ("remote_directory" in self.identity),
                        "IDENTITY_UNVERIFIED", "Owned process, launcher, or Remote directory identity changed.")
            return receipt
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ToolFailure("IDENTITY_UNVERIFIED", "Owned launcher receipt is unavailable.") from error

    def confirm_prestart_refusal(self, receipt, code):
        # A launcher created by this App can settle only its own pre-start refusal.
        require(self.startup_failed and self.launcher_start_attempted and self.identity is None
                and self.plan.session_root == self.directory / "sessions" and self.launcher_sha256
                and re.fullmatch(r"[a-f0-9]{32}", receipt["session_id"]) is not None
                and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", receipt["profile_id"]) is not None
                and self.receipt_path.parent.name == f"{receipt['profile_id']}-{receipt['session_id']}"
                and receipt["launcher_script_sha256"].lower() == self.launcher_sha256.lower()
                and Path(receipt["launcher_image"]) == Path(self.plan.command[0])
                and type(receipt["launcher_pid"]) is int and receipt["launcher_pid"] > 0
                and receipt["launcher_pid"] == self.peer.process.pid
                and type(code) is int and code != 0
                and type(receipt["launcher_exit_code"]) is int and receipt["launcher_exit_code"] == code,
                "IDENTITY_UNVERIFIED", "Pre-start refusal does not match the retained launcher.")
        require(receipt["status"] == "FAILED_CLOSED" and receipt["cleanup"] == "APP_START_NOT_ATTEMPTED"
                and type(receipt["receipt_revision"]) is int and receipt["receipt_revision"] > 0
                and isinstance(receipt.get("completed_utc"), str) and bool(receipt["completed_utc"])
                and receipt["process_started"] is False and receipt["startup_qualified"] is False
                and receipt.get("mcp_start_attempted", False) is False
                and receipt["mcp_started"] is False and receipt["mcp_exit_observed"] is False
                and all(receipt[key] is None for key in ("app_pid", "app_birth_utc", "app_birth_filetime",
                                                         "app_image", "app_exit_code", "exit_proof", "mcp_exit_code"))
                and receipt["app_image_verified"] is False and receipt["log_capture"] == "NOT_RUN"
                and receipt["close_request"] == "NOT_SENT" and receipt["remote_cleanup"] == "REMOVED"
                and receipt["remote_helper_exit_confirmed"] is True and receipt["remote_helper_release_failed"] is False,
                "IDENTITY_UNVERIFIED", "Pre-start refusal lacks final cleanup evidence.")

    def read_cleanup_receipt(self, launcher_code):
        # Only owner cleanup carries exit from this App's retained launcher process.
        if self.startup_failed and type(launcher_code) is int and launcher_code != 0:
            receipt = self.receipt(failed_launcher_code=launcher_code)
            if receipt.get("app_start_attempted") is False:
                return receipt, {"state": "FAILED_CLOSED", "reason": "APP_START_NOT_ATTEMPTED"}
        else:
            receipt = self.receipt()
        return receipt, cleanup_classification(
            receipt, launcher_code=launcher_code,
            launcher_pid=getattr(self.peer.process, "pid", None) if self.peer else None,
            legacy_known=self.launcher_sha256 is not None and self.launcher_sha256.lower() == LEGACY_LAUNCHER_SHA256,
        )

    def start(self, catalog, *, check_connection=lambda: None):
        self.launcher_sha256 = catalog.launcher_sha256
        self.directory.mkdir(parents=True, exist_ok=False)
        try:
            options = {"launch_mode": self.launch_mode} if self.launch_mode == "visible" else {}
            self.plan = self.stack.enter_context(catalog.prepare(self.profile, self.directory, self.requested_build,
                                                               **options))
        except FixtureCleanupUnconfirmed:
            self.resource_release_unconfirmed = True
            raise
        except FixtureLifecycleEvidenceMissing:
            self.fixture_closed_without_report = True
            raise
        self.artifacts.mkdir()
        check_connection()

        def admit_launcher():
            check_connection()
            self.launcher_start_attempted = True

        self.peer = Peer(self.plan, self.directory / "launcher-stderr.log", configure=False,
                         shutdown_event=self.shutdown_event, before_start=admit_launcher)
        self.peer.configure_pipes()
        check_connection()
        initialized = self.peer.request(
            "initialize", {"protocolVersion": VERSIONS[0], "capabilities": {},
                           "clientInfo": {"name": "mss", "version": "1"}}, timeout=40,
        )
        require(initialized.get("protocolVersion") == VERSIONS[0],
                "REMOTE_ERROR", "Unexpected Makepad MCP protocol version.")
        check_connection()
        self.peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        receipt = self.receipt()
        require(receipt.get("status") == "READY",
                "IDENTITY_UNVERIFIED", "Launcher did not publish a READY receipt.")
        discovery_file = None
        endpoint_digest = None
        if "remote_discovery_sha256" in receipt:
            digest = receipt["remote_discovery_sha256"]
            require(isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                    and "remote_directory" in receipt,
                    "IDENTITY_UNVERIFIED", "Launcher Remote discovery handoff is invalid.")
            discovery_file = self.discovery_directory(receipt) / f'makepad-remote-{receipt["app_pid"]}.json'
            discovery_snapshot = read_remote_discovery_snapshot(discovery_file)
            require(hashlib.sha256(discovery_snapshot[1]).hexdigest() == digest.lower(),
                    "IDENTITY_UNVERIFIED", "Owned Remote discovery differs from the launcher snapshot.")
            endpoint_digest = discovery_endpoint_digest(discovery_snapshot[1], receipt["app_pid"],
                                                        self.plan.app_image.name)
        # The pinned Makepad client first resolves discovery at tools/list.
        check_connection()
        tools = self.peer.request("tools/list", {}).get("tools", [])
        if discovery_file is not None:
            require(read_remote_discovery_snapshot(discovery_file) == discovery_snapshot,
                    "IDENTITY_UNVERIFIED", "Owned Remote discovery changed during client initialization.")
        check_connection()
        status = native_json(self.peer.call("ui__status", {}))
        require(remote_process_matches(status, receipt["app_pid"], image_name=self.plan.app_image.name)
                and window_rows_by_id(status.get("w")),
                "IDENTITY_UNVERIFIED", "Makepad status did not identify the owned window.")
        if discovery_file is not None:
            require(read_remote_discovery_snapshot(discovery_file) == discovery_snapshot,
                    "IDENTITY_UNVERIFIED", "Owned Remote discovery changed during status verification.")
        self.native_tools = {item["name"] for item in tools}
        self.identity = {key: receipt[key] for key in ("app_pid", "app_birth_utc", "app_image", "session_id")}
        self.identity.update({key: receipt[key] for key in ("launch_mode", "window_visibility") if key in receipt})
        if "remote_directory" in receipt:
            self.discovery_directory(receipt)
            self.identity["remote_directory"] = receipt["remote_directory"]
        if self.launcher_sha256 and "launcher_script_sha256" in receipt:
            self.identity["launcher_script_sha256"] = receipt["launcher_script_sha256"]
        if endpoint_digest is not None:
            self.identity["remote_discovery_sha256"] = receipt["remote_discovery_sha256"]
            self.remote_endpoint_sha256 = endpoint_digest
        check_connection()
        self.os_identity = confirm_app(self.identity, None)
        check_connection()
        ownership = self.record() | self.identity | {"state": "READY"}
        write_cleanup_observation(self.directory / "ownership.json", ownership)
        self.state = "READY"

    def discovery_directory(self, receipt):
        """Use the immutable owned temp directory, or the documented legacy layout."""
        try:
            if "remote_directory" not in receipt:
                return local_path(self.receipt_path.parent, directory=True)
            value = receipt["remote_directory"]
            directory = local_path(value, directory=True)
            require(isinstance(value, str) and str(directory) == value
                    and directory.parent.name == "MSS-Remote"
                    and re.fullmatch(r"[a-f0-9]{32}", directory.name)
                    and directory.name == receipt["session_id"],
                    "IDENTITY_UNVERIFIED", "Launcher Remote temp directory does not match this session.")
            return directory
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ToolFailure("IDENTITY_UNVERIFIED", "Owned Remote temp directory is unavailable.") from error

    def reserve_quota(self, byte_count):
        if self.reserve_storage_quota is not None:
            return self.reserve_storage_quota(byte_count)
        return None

    def settle_launch_quota(self):
        release_quota(self.document_save_quota)
        self.document_save_quota = None
        if self.launch_quota is not None:
            worker = getattr(self.peer, "log_thread", None)
            if worker is None or not worker.is_alive():
                release_quota(self.launch_quota)
                self.launch_quota = None

    def direct_peer(self, directory, *, before_client_start=None, deadline=None):
        """A second official MCP client, bound to the owner's exact discovery directory."""
        def check_budget():
            require(deadline is None or monotonic() < deadline, "DEADLINE_EXPIRED",
                    "The queue deadline passed during Remote client setup.")

        check_budget()
        rpc_budget = {} if deadline is None else {"dispatch_deadline": deadline, "reply_deadline": deadline}
        receipt = self.receipt()
        profile_path = local_path(self.plan.cwd.parent / "profile.json")
        profile = json.loads(read_pinned_profile(profile_path, self.plan.profile_sha256))
        remote = local_path(profile["remote_executable"])
        temp = self.discovery_directory(receipt)
        env = {key: value for key, value in self.plan.env.items()
               if key.casefold() != EXPECTED_PROFILE_SHA256_ENV.casefold()}
        env.update(TEMP=str(temp), TMP=str(temp))
        discovery_file = temp / f'makepad-remote-{receipt["app_pid"]}.json'
        discovery_snapshot = read_remote_discovery_snapshot(discovery_file)
        endpoint_digest = discovery_endpoint_digest(discovery_snapshot[1], receipt["app_pid"],
                                                    self.plan.app_image.name)
        if "remote_discovery_sha256" in self.identity:
            require(endpoint_digest == self.remote_endpoint_sha256, "IDENTITY_UNVERIFIED",
                    "Owned Remote endpoint differs from the launcher snapshot.")
        plan = replace(self.plan, command=[str(remote), "mcp", str(receipt["app_pid"])], env=env)
        peer = None
        try:
            with hold_pinned(remote, self.plan.remote_sha256):
                check_transport_shutdown(self.shutdown_event)
                check_budget()
                allow_retention = self.can_retain_direct_log is None or self.can_retain_direct_log(directory)
                if before_client_start is not None:
                    before_client_start()
                check_transport_shutdown(self.shutdown_event)
                check_budget()
                log_path = None
                log_quota = None
                if allow_retention:
                    try:
                        log_quota = self.reserve_quota(MAX_PEER_STDERR_BYTES + STDERR_RECEIPT_ALLOWANCE_BYTES)
                    except StorageAdmissionFailure:
                        # The auxiliary channel remains usable without optional stderr retention.
                        allow_retention = False
                try:
                    if log_quota is not None:
                        if before_client_start is not None:
                            before_client_start()
                        check_transport_shutdown(self.shutdown_event)
                        check_budget()
                    if self.reserve_direct_log(allow_retention=allow_retention):
                        log_path = directory / f"remote-client-{uuid4().hex}.log"
                except BaseException:
                    release_quota(log_quota)
                    raise
                if log_path is None:
                    release_quota(log_quota)
                    log_quota = None
                # Retain the charge on an uncertain constructor failure.
                peer = Peer(plan, log_path, configure=False, shutdown_event=self.shutdown_event)
                if log_quota is not None:
                    peer.log_quota = log_quota
            peer.configure_pipes()
            peer.request("initialize", {"protocolVersion": VERSIONS[0], "capabilities": {},
                                       "clientInfo": {"name": "mss", "version": "1"}}, **rpc_budget)
            peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, **rpc_budget)
            check_budget()
            if before_client_start is not None:
                # Initialization can outlast the caller's current grant.
                before_client_start()
            # The stock MCP client's first tool call resolves the discovery file.
            require(read_remote_discovery_snapshot(discovery_file) == discovery_snapshot,
                    "IDENTITY_UNVERIFIED", "Owned Remote discovery changed before connection.")
            status = native_json(peer.call("ui__status", {}, **rpc_budget))
            require(remote_process_matches(status, self.identity["app_pid"], image_name=self.plan.app_image.name)
                    and window_rows_by_id(status.get("w")),
                    "IDENTITY_UNVERIFIED", "Attached Remote process or window changed.")
            require(read_remote_discovery_snapshot(discovery_file) == discovery_snapshot,
                    "IDENTITY_UNVERIFIED", "Owned Remote discovery changed during connection.")
            check_budget()
            return peer
        except Exception as error:
            if peer is not None:
                try:
                    peer.close()
                except Exception:
                    raise RemoteClientCleanupPending(peer) from error
            if isinstance(error, RemoteShutdown):
                raise ToolFailure(error.code, str(error)) from error
            if isinstance(error, PeerTimeout) and error.deadline == deadline:
                raise ToolFailure("DEADLINE_EXPIRED", "The queue deadline passed during Remote client setup.") from error
            raise

    def observe_failed_reader_exit(self):
        if self.failed_read_peer is not None:
            try:
                if self.failed_read_peer.process.poll() is None:
                    return False
            except (OSError, ValueError):
                return False
            self.failed_read_peer = None
        return True

    def read_call(self, name, args, directory=None, *, before_capture_publish=None, before_dispatch=None,
                  before_read=None, dispatch_deadline=None):
        # Separate native client lets observations progress during another client's long call.
        event = self.shutdown_event if before_read is not None else None
        with lock_while_open(self.read_lock, event, deadline=dispatch_deadline):
            if before_read is not None:
                before_read()
            self.ensure_ready(allow_unknown=True)
            require(self.observe_failed_reader_exit(), "CLEANUP_PENDING",
                    "The previous Remote observation client may still be running.")
            if self.read_peer is None:
                try:
                    options = {"before_client_start": before_read} if before_read is not None else {}
                    if dispatch_deadline is not None:
                        options["deadline"] = dispatch_deadline
                    self.read_peer = self.direct_peer(directory or self.directory, **options)
                except RemoteClientCleanupPending as error:
                    self.failed_read_peer = error.peer
                    raise
            options = {} if dispatch_deadline is None else {"dispatch_deadline": dispatch_deadline}
            return self.call(name, args, peer=self.read_peer, before_capture_publish=before_capture_publish,
                             before_dispatch=before_dispatch, **options)

    def action_target(self, tool_name, args, *, allowed_press_paths=(), deadline=None):
        require(re.fullmatch(r"[0-9]+:[0-9]+", args["w"]) and bool(args["node"]),
                "INVALID_ARGUMENT", "Use the exact node and window from this app's tree.")
        options = {}
        if deadline is not None:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before target confirmation.")
            options = {"dispatch_deadline": deadline, "reply_deadline": deadline}
        query = {"node": args["node"], "w": args["w"], "json": True}
        tree = native_json(self.peer.call("ui__ui", query, **options))
        if deadline is not None:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed during target confirmation.")
        nodes = [node for window in tree.get("trees", []) if window.get("window") == args["w"]
                 for node in window.get("nodes", []) if node.get("id") == args["node"]]
        require(len(nodes) == 1, "UNKNOWN_NODE", "This node is absent from the selected app window.")
        if allowed_press_paths:
            require(nodes[0].get("role") == "button" and nodes[0].get("path") in allowed_press_paths,
                    "READ_ONLY_PROFILE", "This button is outside the profile's permitted semantic presses.")
        actions = set(nodes[0].get("actions", "").split(","))
        action = "replace_text" if tool_name == "mss_ui_type" else args["action"]
        require(action in SEMANTIC_ACTIONS and action in actions, "UNSUPPORTED",
                "This node does not advertise the requested semantic action.")

    def focus_observed(self, args):
        # Stock Makepad may set app-local focus itself and report "fallback".
        query = {"node": args["node"], "w": args["w"], "json": True}
        tree = native_json(self.peer.call("ui__ui", query))
        return any(window["window"] == args["w"] and window["focus"] == args["node"]
                   and any(node["id"] == args["node"] for node in window["nodes"])
                   for window in tree["trees"])

    def preflight_user_seq(self, args, peer, *, deadline=None, report_transport_loss=False):
        """Read only. This observation never replaces Makepad's dispatch guard."""
        refusal = {"action_dispatched": False, "effect": "NOT_DISPATCHED"}
        if "ui__activity" not in self.native_tools:
            return result_json(refusal | {"code": "REFUSED_ACTIVITY_UNAVAILABLE"}, error=True)
        options = {}
        if deadline is not None:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before activity confirmation.")
            options = {"dispatch_deadline": deadline, "reply_deadline": deadline}
        try:
            activity = native_json(peer.call("ui__activity", {}, **options))
        except RemoteShutdown:
            raise
        except (ToolFailure, TransportFailure, AttributeError, KeyError, TypeError, ValueError, RecursionError) as error:
            if deadline is not None and ((report_transport_loss and isinstance(error, TransportFailure))
                                         or (isinstance(error, ToolFailure) and error.code == "DEADLINE_EXPIRED")):
                raise
            if not report_transport_loss:
                return result_json(refusal | {"code": "REFUSED_ACTIVITY_UNAVAILABLE"}, error=True)
            activity = None
        if deadline is not None:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed during activity confirmation.")
        actual = activity.get("user_seq") if isinstance(activity, dict) else None
        if type(actual) is not int or not 0 <= actual < 2**64:
            return result_json(refusal | {"code": "REFUSED_ACTIVITY_UNAVAILABLE"}, error=True)
        if actual != args["if_user_seq"]:
            return result_json(refusal | {"code": "REFUSED_STALE_USER_SEQ",
                "expected_user_seq": args["if_user_seq"], "observed_user_seq": actual}, error=True)
        return None

    def check_input_window(self, name, args, peer, *, deadline=None):
        status, window = self.window_status(peer, args["w"], status_error="UNKNOWN_WINDOW", deadline=deadline)
        # At this Makepad revision keys use process-wide focus and drop events have no window ID.
        require(name == "mss_ui_mouse" or len(status["w"]) == 1, "UNSUPPORTED",
                "Key and drop require exactly one live window on the admitted Makepad app.")
        size = window.get("sz")
        guarded = "if_dpi" in args
        if guarded or name != "mss_ui_key":
            require(isinstance(size, list) and len(size) == 2
                    and all(type(value) in (int, float) and 0 < value <= 2**31 for value in size),
                    "STALE_GEOMETRY", "The selected app window geometry is unavailable for input dispatch.")
        if guarded:
            expected = [args[key] for key in INPUT_GEOMETRY]
            dpi = window.get("dpi")
            require(type(dpi) in (int, float) and [*size, dpi] == expected,
                    "STALE_GEOMETRY", "The selected app window geometry changed before input dispatch.")
        if name == "mss_ui_key":
            return
        width, height = size
        require(args["x"] < width and args["y"] < height and
                args.get("x1", 0) < width and args.get("y1", 0) < height,
                "INVALID_ARGUMENT", "Input points must be inside the selected window.")

    def prepare_input_args(self, args):
        for key in INPUT_GEOMETRY:
            args.pop(key, None)
        if args.get("k") == "drag":
            args.setdefault("steps", 12)

    @contextmanager
    def pin_drop_file(self, args):
        with ExitStack() as pins:
            try:
                directory = local_path(self.artifacts, directory=True)
                path = local_path(directory / args.pop("file"))
                require(path.parent == directory and len(str(path).encode("utf-8")) <= 4096,
                        "INVALID_ARGUMENT", "Use a local file owned by this app's artifact directory.")
                opened = pins.enter_context(hold_regular_read(path, expected_path=path))
                require(os.fstat(opened.fileno()).st_nlink == 1,
                        "INVALID_ARGUMENT", "The drop file must have exactly one link.")
            except (OSError, ValueError) as error:
                raise ToolFailure("INVALID_ARGUMENT", "The app's drop file could not be pinned.") from error
            args["path"] = str(path)
            yield

    def verify_capture(self, result, output, window_id, *, pins, expected_pixels=None):
        """Verify the PNG and retain its read handle in the caller's publication scope."""
        metadata = native_json(result)
        require(isinstance(metadata, dict) and type(metadata.get("w")) is int and metadata["w"] == window_id,
                "CAPTURE_UNVERIFIED", "Makepad returned a different window for the pixel capture.")
        images = [part for part in result["content"] if part.get("type") == "image"]
        require(len(images) == 1 and images[0].get("mimeType") == "image/png",
                "CAPTURE_UNVERIFIED", "Makepad did not return a PNG image.")
        try:
            encoded = images[0]["data"]
            require(isinstance(encoded, str), "CAPTURE_UNVERIFIED", "Expected base64 PNG data.")
            require(len(encoded) <= ((MAX_PNG_BYTES + 2) // 3) * 4,
                    "CAPTURE_LIMIT", "The encoded frame exceeds the MSS PNG budget.")
            image = base64.b64decode(encoded, validate=True)
            require(len(image) <= MAX_PNG_BYTES, "CAPTURE_LIMIT", "The frame exceeds the MSS PNG byte budget.")
            require(len(image) >= 33 and image.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"),
                    "CAPTURE_UNVERIFIED", "Invalid PNG header.")
            dimensions = list(struct.unpack(">II", image[16:24]))
            require(all(dimensions), "CAPTURE_UNVERIFIED", "PNG dimensions must be positive.")
            require(max(dimensions) <= MAX_FRAME_AXIS and math.prod(dimensions) <= MAX_FRAME_PIXELS,
                    "CAPTURE_LIMIT", "The frame exceeds the MSS pixel budget.")
            require(expected_pixels is None or dimensions == expected_pixels,
                    "CAPTURE_UNVERIFIED", "The pixel frame disagrees with the verified window geometry.")
            bit_depth, color, compression, filtering, interlace = struct.unpack_from("5B", image, 24)
            require(bit_depth in PNG_BIT_DEPTHS.get(color, ()) and compression == 0
                    and filtering == 0 and interlace in (0, 1),
                    "CAPTURE_UNVERIFIED", "PNG has unsupported IHDR parameters.")
            channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
            scanline_passes = png_scanline_passes(*dimensions, channels * bit_depth, interlace)
            verify_png_chunks(image, scanline_passes, color=color, bit_depth=bit_depth)
            digest = hashlib.sha256(image).hexdigest()
            saved = pins.enter_context(hold_regular_read(local_path(output), expected_path=output))
            require(os.fstat(saved.fileno()).st_nlink == 1, "CAPTURE_UNVERIFIED",
                    "The owned PNG must have exactly one file link.")
            file_digest = exact_file_sha256(saved, len(image))
            require(file_digest is not None, "CAPTURE_UNVERIFIED",
                    "The owned PNG file length differs from the frame.")
            require(Path(metadata["png"]) == output and metadata["capture_kind"] == "pixels"
                    and metadata["sz"] == dimensions and all(type(value) is int for value in metadata["sz"])
                    and file_digest == digest,
                    "CAPTURE_UNVERIFIED", "Makepad image and owned PNG file disagree.")
            return metadata, digest
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ToolFailure("CAPTURE_UNVERIFIED", "The owned PNG could not be verified.") from error

    def ensure_capture_producer(self, peer):
        self.ensure_ready(allow_unknown=True)
        if peer is not None and peer is not self.peer:
            require(peer.process.poll() is None, "APP_UNAVAILABLE",
                    "The Remote client that supplied the capture has exited.")

    def record_capture(self, output, metadata, digest, *, replace_existing):
        try:
            frame = {key: metadata[key] for key in CAPTURE_METADATA_FIELDS}
            write_capture_receipt(output.with_suffix(".json"), frame | {"sha256": digest, **self.record()},
                                  replace_existing=replace_existing)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ToolFailure("CAPTURE_UNVERIFIED", "The owned PNG receipt could not be written.") from error

    def window_status(self, peer, window_id, *, status_error, deadline=None, require_reply_by_deadline=True):
        options = {}
        if deadline is not None:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before window confirmation.")
            options["dispatch_deadline"] = deadline
            if require_reply_by_deadline:
                options["reply_deadline"] = deadline
        reply = peer.call("ui__status", {}, **options)
        if deadline is not None and require_reply_by_deadline:
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed during window confirmation.")
        status = native_json(reply)
        require(remote_process_matches(status, self.identity["app_pid"], image_name=self.plan.app_image.name),
                "IDENTITY_UNVERIFIED", "Makepad returned a different process identity.")
        windows = status.get("w")
        require(isinstance(windows, list), status_error, "Window status is unavailable.")
        by_id = window_rows_by_id(windows)
        require(by_id is not None, "UNKNOWN_WINDOW", "Use exact, unique window IDs from current status.")
        if window_id is None:
            window_id = next(iter(by_id), None)
        require(type(window_id) is int and window_id in by_id,
                "UNKNOWN_WINDOW", "Use a window ID from this app's current status.")
        closed = status.get("closed", [])
        require(isinstance(closed, list), "UNKNOWN_WINDOW", "Window close history is invalid.")
        closed_ids = window_rows_by_id(closed)
        require(closed_ids is not None, "UNKNOWN_WINDOW", "Window close history must contain exact, unique window IDs.")
        require(window_id not in closed_ids, "UNKNOWN_WINDOW", "The selected window was reported closed.")
        return status, by_id[window_id]

    def resize_status(self, peer, window_id, *, dispatch_deadline=None):
        # An admitted status can finish late and prove the geometry was already current.
        status, window = self.window_status(peer, window_id, status_error="RESIZE_STATUS_UNVERIFIED",
                                            deadline=dispatch_deadline, require_reply_by_deadline=False)
        size, pixels, dpi = (window.get(key) for key in ("sz", "px", "dpi"))
        require(isinstance(size, list) and len(size) == 2
                and all(type(value) in (int, float) and 0 < value <= 2**31 for value in size)
                and isinstance(pixels, list) and len(pixels) == 2
                and all(type(value) is int and 0 < value <= 2**31 for value in pixels)
                and type(dpi) in (int, float) and 0 < dpi <= 2**31,
                "RESIZE_STATUS_UNVERIFIED", "Makepad window geometry is incomplete.")
        if getattr(self.plan, "makepad_revision", "").lower() == PREVIEW_GUEST_REVISION:
            # Remote rounds points and DPI independently to three decimals, plus f64 roundoff.
            # Both pixel axes must share one DPI that fits the reported rounding intervals.
            rounding = 0.000501
            dpi_min, dpi_max = max(0.0, dpi - rounding), dpi + rounding
            for points, count in zip(size, pixels):
                lower = (count - 0.5) / (points + rounding)
                dpi_min = max(dpi_min, math.nextafter(lower, -math.inf))
                if points > rounding:
                    upper = (count + 0.5) / (points - rounding)
                    dpi_max = min(dpi_max, math.nextafter(upper, math.inf))
            require(dpi_min <= dpi_max, "RESIZE_STATUS_UNVERIFIED",
                    "Makepad pixel dimensions disagree with the reported layout and DPI.")
        return status, window

    @property
    def retained_captures(self):
        return self.capture_budget.count(self.app_id)

    def reserve_retained_capture(self):
        self.capture_budget.reserve(self.app_id)

    def preview_output(self, name):
        directory = local_path(self.artifacts, directory=True)
        output = directory / name
        for path in (output, output.with_suffix(".json")):
            if path.exists() or path.is_symlink():
                require(local_path(path).parent == directory and path.stat().st_nlink == 1,
                        "CAPTURE_UNVERIFIED", "Preview path must be an owned, unlinked file.")
        return output

    def resize(self, args, peer, *, before_dispatch=None, before_observation=None, dispatch_deadline=None):
        require(self.plan.access == "semantic", "READ_ONLY_PROFILE", "This profile permits inspection only.")
        require({"ui__status", "ui__grab"} <= self.native_tools,
                "UNSUPPORTED", "The admitted Makepad server lacks resize verification tools.")
        retained = not args.get("preview")
        try:
            if not retained:
                output = self.preview_output("resize-preview.png")
            else:
                output = local_path(self.artifacts, directory=True) / f"{uuid4().hex}.png"
        except (OSError, ValueError) as error:
            raise ToolFailure("CAPTURE_UNVERIFIED", "The owned artifact directory is unavailable.") from error

        requested = [args["width"], args["height"]]
        window_id = args["w"]
        dispatched = False
        retained_without_capture = False
        acknowledgement = None
        frame_quota = None
        capture_unsettled = False

        def geometry_matches(window):
            # Windows rounds to a physical pixel, and Remote reports points to three decimals.
            tolerance = 0.5 / window["dpi"] + 0.001
            return all(abs(actual - wanted) <= tolerance for actual, wanted in zip(window["sz"], requested))

        def observe_status(*, deadline=None):
            if before_observation is not None:
                before_observation()
            return self.resize_status(peer, window_id, dispatch_deadline=deadline)

        def record_resize():
            nonlocal dispatched
            dispatched = True
            self.build_postcondition = None

        try:
            status, window = observe_status(deadline=dispatch_deadline)
            frame_quota = self.reserve_quota(CAPTURE_QUOTA_BYTES)
            needs_resize = not geometry_matches(window)
            if needs_resize:
                requested_pixels = [max(1, math.floor(value * window["dpi"] + 0.5)) for value in requested]
                require(max(requested_pixels) <= MAX_FRAME_AXIS and math.prod(requested_pixels) <= MAX_FRAME_PIXELS,
                        "CAPTURE_LIMIT", "The requested resize exceeds the MSS pixel budget.")
                if retained:
                    if self.check_capture_storage is not None:
                        self.check_capture_storage(output.parent, dispatch_deadline)
                    self.reserve_retained_capture()
                    retained_without_capture = True
                acknowledgement = native_json(call_native_mutation(
                    peer, "ui__resize", {"w": requested[0], "h": requested[1], "window": window_id},
                    deadline=dispatch_deadline, before_dispatch=before_dispatch, record_start=record_resize,
                ))
                size = acknowledgement.get("resize") if isinstance(acknowledgement, dict) else None
                require(isinstance(size, list) and all(type(axis) in (int, float) for axis in size)
                        and size == requested,
                        "RESIZE_ACK_UNVERIFIED", "Makepad did not acknowledge the requested layout size.")
                status, window = observe_status()
                require(geometry_matches(window), "RESIZE_GEOMETRY_MISMATCH",
                        "The observed layout size differs from the request.")
            require(max(window["px"]) <= MAX_FRAME_AXIS and math.prod(window["px"]) <= MAX_FRAME_PIXELS,
                    "CAPTURE_LIMIT", "The observed resize exceeds the MSS pixel budget.")
            if retained:
                if self.check_capture_storage is not None:
                    self.check_capture_storage(output.parent, None if dispatched else dispatch_deadline)
                if not retained_without_capture:
                    self.reserve_retained_capture()
                    retained_without_capture = True
            if before_observation is not None:
                before_observation()
            # An attempted grab can leave an artifact even when its reply is lost.
            retained_without_capture = False
            capture_unsettled = True
            frame = peer.call("ui__grab", {"w": window_id, "scale": 1, "out": str(output)})
            capture_unsettled = False
            if before_observation is not None:
                before_observation()
            with ExitStack() as pins:
                metadata, digest = self.verify_capture(frame, output, window_id, pins=pins,
                                                       expected_pixels=window["px"])
                status, observed = observe_status()
                require(all(observed[key] == window[key] for key in ("sz", "px", "dpi")),
                        "STALE_GEOMETRY", "The resize geometry changed before frame publication.")
                capabilities = {}
                if before_observation is not None:
                    capabilities = self.human_view_capabilities(can_control=before_observation())
                result = result_json({
                    "code": "RESIZED" if dispatched else "UNCHANGED", "effect": "VERIFIED",
                    "app_id": self.app_id, "w": window_id, "layout_size": window["sz"], "dpi": window["dpi"],
                    "png": str(output), "sz": metadata["sz"], "sha256": digest, "capture_kind": "pixels",
                    "native_ack": acknowledgement, "status": status,
                } | capabilities)
                self.ensure_ready()
                self.record_capture(output, metadata, digest, replace_existing=not retained)
        except (ToolFailure, SharedError, sqlite3.Error, TransportFailure, OSError, TypeError, ValueError) as error:
            if not dispatched and isinstance(error, RemoteShutdown):
                raise ToolFailure(error.code, str(error)) from error
            if dispatched or isinstance(error, TransportFailure):
                reason = error.code if isinstance(error, (ToolFailure, SharedError)) else type(error).__name__
                code = "OUTCOME_UNKNOWN" if dispatched else "TRANSPORT_LOST"
                self.record_channel_failure(code, reason=reason)
                raise ToolFailure(code, f"Resize verification failed ({reason}).") from error
            if isinstance(error, (ToolFailure, SharedError, sqlite3.Error)):
                raise
            raise ToolFailure("CAPTURE_UNVERIFIED", "The owned pixel frame could not be verified.") from error
        finally:
            if not capture_unsettled:
                release_quota(frame_quota)
            if retained_without_capture:
                self.capture_budget.release(self.app_id)

        return result

    def ensure_ready(self, *, allow_unknown=False):
        require(self.state in ({"READY", "OUTCOME_UNKNOWN"} if allow_unknown else {"READY"})
                and self.peer.process.poll() is None,
                "APP_UNAVAILABLE", "The app channel is unavailable. Close it to check cleanup.")
        require(self.receipt()["status"] == "READY", "APP_UNAVAILABLE", "The launcher is no longer ready.")
        if self.os_identity is not None:
            try:
                confirm_app(self.identity, self.os_identity)
            except OSError as error:
                raise ToolFailure("IDENTITY_UNVERIFIED", "Owned OS process identity changed.") from error

    def begin_detach(self):
        with self.channel_state_lock:
            self.state = "DETACHING"

    def record_channel_failure(self, code, *, reason=None):
        with self.channel_state_lock:
            # A late reply cannot reopen a detaching attachment or resolve earlier uncertainty.
            if self.state not in {"DETACHING", "OUTCOME_UNKNOWN"}:
                self.state = code
            record = self.record()
        if reason is not None:
            record["reason"] = reason
        try:
            write_record(self.directory / "channel-state.json", record)
        except OSError:
            report_diagnostic("[mss] Unable to save the channel state.")

    @staticmethod
    def snapshot_ack(result, args):
        content = result.get("content")
        if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
                or content[0].get("type") != "text" or not isinstance(content[0].get("text"), str)):
            return None
        name = args["name"]
        if args.get("json"):
            data = native_json(result)
            if (isinstance(data, dict) and data.get("snapshot") == name
                    and type(data.get("count")) is int and data["count"] >= 0):
                return {"snapshot": name, "count": data["count"]}
        elif re.fullmatch(re.escape(f"snapshot {name}: ") + r"[0-9]+ nodes", content[0]["text"]):
            return {"snapshot": name}
        return None

    def call(self, name, args, *, peer=None, before_dispatch=None, before_capture_publish=None,
             dispatch_deadline=None, reply_deadline=None):
        native, _, _, _, read = ROUTES[name]
        self.ensure_ready(allow_unknown=read)
        require(native in self.native_tools, "UNSUPPORTED", "The admitted Makepad server does not expose this tool.")
        if name == "mss_resize":
            return self.resize(args, peer or self.peer, before_dispatch=before_dispatch,
                               before_observation=before_capture_publish, dispatch_deadline=dispatch_deadline)
        raw_input = name in RAW_INPUT
        snapshot = name == "mss_ui_snap"
        preview = name == "mss_grab" and args.pop("preview", False)
        preview_geometry = name == "mss_grab" and args.pop("geometry", False)
        metadata_only = name == "mss_grab" and args.pop("metadata_only", False)
        expected_pixels = None
        mutating_dispatch = False
        frame_quota = None
        capture_unsettled = False
        try:
            if not read and not snapshot:
                allowed_press_paths = ()
                if self.plan.access != "semantic":
                    allowed_press_paths = getattr(self.plan, "allowed_press_paths", ())
                    require(allowed_press_paths and name == "mss_ui_act" and args.get("action") == "press"
                            and args.keys() <= (TARGET.keys() | {"action", "wait"}),
                            "READ_ONLY_PROFILE", "This profile does not permit the requested mutation.")
                native_peer = peer or self.peer
                if raw_input:
                    self.check_input_window(name, args, native_peer, deadline=dispatch_deadline)
                else:
                    self.action_target(name, args, allowed_press_paths=allowed_press_paths,
                                       deadline=dispatch_deadline)
                    args.setdefault("json", True)
                if "if_user_seq" in args:
                    refusal = self.preflight_user_seq(args, native_peer, deadline=dispatch_deadline,
                                                      report_transport_loss=raw_input)
                    if refusal is not None:
                        return refusal
                    if raw_input:
                        if before_dispatch is not None and dispatch_deadline is not None:
                            # Recheck authority for the observation without recording an input dispatch.
                            before_dispatch(defer_record=True)
                        self.check_input_window(name, args, native_peer, deadline=dispatch_deadline)
                if raw_input:
                    self.prepare_input_args(args)
            if name == "mss_ui_type":
                args.update(action="replace_text", wait=True)
            if name == "mss_ui_tree":
                args.setdefault("json", True)
            if name == "mss_ui_wait":
                args.setdefault("timeout_ms", 5000)
            if name == "mss_grab":
                if preview:
                    require(self.plan.access in {"read-only", "semantic"},
                            "PREVIEW_UNAVAILABLE", "Preview requires an admitted readable profile.")
                    require(args.get("w", -1) >= 0, "INVALID_ARGUMENT", "Use the owned window ID.")
                    try:
                        output = self.preview_output("preview.png")
                    except (OSError, ValueError) as error:
                        raise ToolFailure("CAPTURE_UNVERIFIED", "The owned preview path is unavailable.") from error
                else:
                    try:
                        output = local_path(self.artifacts, directory=True) / f"{uuid4().hex}.png"
                    except (OSError, ValueError) as error:
                        raise ToolFailure("CAPTURE_UNVERIFIED", "The owned artifact directory is unavailable.") from error
                require("ui__status" in self.native_tools, "UNSUPPORTED",
                        "The admitted Makepad server lacks window status for pixel capture.")
                if before_dispatch is not None:
                    before_dispatch()
                if preview_geometry:
                    _, window = self.resize_status(peer or self.peer, args["w"])
                    expected_pixels = window["px"]
                    require(max(expected_pixels) <= MAX_FRAME_AXIS and math.prod(expected_pixels) <= MAX_FRAME_PIXELS,
                            "CAPTURE_LIMIT", "The preview exceeds the MSS pixel budget.")
                else:
                    _, window = self.window_status(peer or self.peer, args.get("w"),
                                                   status_error="CAPTURE_UNVERIFIED")
                    # Older status replies may omit pixel geometry. The actual PNG is still checked.
                    pixels = window.get("px")
                    if (args.get("scale", 1) == 1 and isinstance(pixels, list) and len(pixels) == 2
                            and all(type(axis) is int and axis > 0 for axis in pixels)):
                        require(max(pixels) <= MAX_FRAME_AXIS and math.prod(pixels) <= MAX_FRAME_PIXELS,
                                "CAPTURE_LIMIT", "The reported window exceeds the MSS pixel budget.")
                        expected_pixels = pixels
                if not preview and self.check_capture_storage is not None:
                    self.check_capture_storage(output.parent, None)
                frame_quota = self.reserve_quota(CAPTURE_QUOTA_BYTES)
                if before_dispatch is not None:
                    before_dispatch()
                if not preview:
                    self.reserve_retained_capture()
                args.update(w=window["i"], out=str(output))
            if snapshot:
                label = args["name"]
                require(0 < len(label) <= 128, "INVALID_ARGUMENT", "Use a snapshot name of 1–128 characters.")
                require(label in self.snapshot_names or len(self.snapshot_names) < MAX_SNAPSHOT_NAMES,
                        "SNAPSHOT_LIMIT", "The app's snapshot-name limit is reached.")
            if read:
                if name != "mss_grab" and before_dispatch is not None:
                    before_dispatch()
                options = {} if dispatch_deadline is None else {
                    "dispatch_deadline": dispatch_deadline, "reply_deadline": dispatch_deadline,
                }
                capture_unsettled = name == "mss_grab"
                result = (peer or self.peer).call(native, args, **options)
                capture_unsettled = False
            else:
                def record_mutation():
                    nonlocal mutating_dispatch
                    mutating_dispatch = True
                    if snapshot:
                        # A possible snapshot write reserves its name even when the reply is lost.
                        self.snapshot_names.add(label)

                with (self.pin_drop_file(args) if name == "mss_ui_drop" else nullcontext()):
                    result = call_native_mutation(
                        peer or self.peer, native, args, deadline=dispatch_deadline,
                        before_dispatch=before_dispatch, record_start=record_mutation, reply_deadline=reply_deadline,
                    )
            if name == "mss_grab" and not result.get("isError"):
                with ExitStack() as pins:
                    metadata, digest = self.verify_capture(result, output, args["w"], pins=pins,
                                                           expected_pixels=expected_pixels)
                    self.ensure_capture_producer(peer)
                    if before_dispatch is not None:
                        before_dispatch()
                    if preview_geometry:
                        _, observed = self.resize_status(peer or self.peer, args["w"])
                        require(all(observed[key] == window[key] for key in ("sz", "px", "dpi")),
                                "STALE_GEOMETRY", "The preview geometry changed during capture.")
                    else:
                        self.window_status(peer or self.peer, args["w"], status_error="CAPTURE_UNVERIFIED")
                    self.ensure_capture_producer(peer)
                    capabilities = {}
                    if before_capture_publish is not None:
                        can_control = before_capture_publish()
                        if preview:
                            capabilities = self.human_view_capabilities(can_control=can_control and self.state == "READY")
                    self.record_capture(output, metadata, digest, replace_existing=preview)
                if preview or metadata_only:
                    verified = {key: metadata[key] for key in CAPTURE_METADATA_FIELDS} | {"sha256": digest}
                    if preview:
                        geometry = {"layout_size": window["sz"], "dpi": window["dpi"]} if preview_geometry else {}
                        verified |= geometry | capabilities | {"app_id": self.app_id, "pid": self.identity["app_pid"]}
                    return result_json(verified)
                return result | {"structuredContent": metadata | {"sha256": digest}}
        except TransportFailure as error:
            if not mutating_dispatch and isinstance(error, RemoteShutdown):
                raise ToolFailure(error.code, str(error)) from error
            code = "OUTCOME_UNKNOWN" if mutating_dispatch else "TRANSPORT_LOST"
            self.record_channel_failure(code)
            raise ToolFailure(code, "Makepad transport failed. No request was replayed.") from error
        except ToolFailure as error:
            if not mutating_dispatch:
                raise
            self.record_channel_failure("OUTCOME_UNKNOWN")
            raise ToolFailure("OUTCOME_UNKNOWN", "Makepad did not confirm the action outcome.") from error
        finally:
            if not capture_unsettled:
                release_quota(frame_quota)
        if mutating_dispatch and result.get("isError"):
            refusal = (raw_input_refusal(name, args, result, getattr(self.plan, "makepad_revision", ""))
                       if raw_input else None)
            if refusal is not None:
                return result_json({"code": "NOT_DISPATCHED", "native_refusal": refusal}, error=True)
            self.record_channel_failure("OUTCOME_UNKNOWN")
            return result_json({"code": "OUTCOME_UNKNOWN", "message": "Makepad reported an error after dispatch.",
                                "native_result": result}, error=True)
        if mutating_dispatch:
            try:
                if raw_input:
                    acknowledgement = native_json(result)
                    ok = acknowledgement.get("ok")
                    handled = type(ok) is int and ok == 1
                elif snapshot:
                    acknowledgement = self.snapshot_ack(result, args)
                    handled = acknowledgement is not None
                elif args["json"]:
                    outcome = native_json(result).get("result")
                    handled = outcome == "handled" or (outcome == "fallback" and args.get("action") == "focus"
                                                       and self.focus_observed(args))
                else:
                    reply = next((part["text"] for part in result.get("content", []) if part.get("type") == "text"), "")
                    handled = reply.startswith("handled:") or (reply.startswith("fallback:")
                              and args.get("action") == "focus" and self.focus_observed(args))
            except (ToolFailure, TransportFailure, AttributeError, KeyError, TypeError):
                handled = False
            if not handled:
                self.record_channel_failure("OUTCOME_UNKNOWN")
                return result_json({"code": "OUTCOME_UNKNOWN", "message": "Makepad did not acknowledge the expected dispatch.",
                                    "native_result": result}, error=True)
            if snapshot:
                return result | {"structuredContent": acknowledgement | {"code": "DISPATCHED"}}
            self.build_action_dispatched = True
            self.build_postcondition = None
            if raw_input:
                return result_json({"code": "DISPATCHED", "effect": "NOT_VERIFIED", "native_ack": acknowledgement})
        if name == "mss_status" and not result.get("isError"):
            status = native_json(result)
            require(remote_process_matches(status, self.identity["app_pid"], image_name=self.plan.app_image.name),
                    "IDENTITY_UNVERIFIED", "Makepad returned a different process identity.")
            require(window_rows_by_id(status.get("w")) is not None
                    and window_rows_by_id(status.get("closed", [])) is not None,
                    "UNKNOWN_WINDOW", "Makepad window status or close history is invalid.")
            return result_json(status | {"build_id": self.plan.build_id, "app_sha256": self.plan.app_sha256})
        return result

    def activation_evidence(self, profile, build_id, statement, pins, *, deadline, before_read, before_publish):
        """Prepare verification and return a publisher for the locked registry switch."""
        def check_observation():
            before_read()
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed during build verification.")

        require(self.state == "READY" and self.profile == profile and self.requested_build == build_id
                and self.plan.build_id == build_id and self.build_tree_observed and self.build_png
                and self.build_postcondition is not None,
                "VERIFICATION_REQUIRED", "Use an owned, explicitly launched build with tree, PNG, and verified ui_wait.")
        window = self.build_postcondition["window"]
        status = native_json(self.call("mss_status", {}, before_dispatch=check_observation,
                                       dispatch_deadline=deadline))
        check_observation()
        require(single_build_window(status, int(window.split(":")[1])), "VERIFICATION_REQUIRED",
                "The verified candidate window is unavailable, ambiguous, or reported closed.")
        read_options = {"before_read": check_observation, "dispatch_deadline": deadline}
        tree = self.read_call("mss_ui_tree", {"w": window, "json": True}, **read_options)
        current = build_observation(tree, window)
        check_observation()
        require(current is not None and current[0] > 0 and current[1] >= self.build_postcondition["after_updates"],
                "VERIFICATION_REQUIRED", "The tested semantic window is no longer current.")
        query = self.build_action["before"]["query"]
        matches = self.read_call("mss_ui_find", {"w": window, "q": query, "json": True}, **read_options)
        observed = build_observation(matches, window)
        check_observation()
        require(observed is not None and observed[0] == self.build_postcondition["count"]
                and observed[1] >= current[1],
                "VERIFICATION_REQUIRED", "The verified postcondition no longer holds in the tested window.")
        png, digest = self.build_png
        try:
            saved = pins.enter_context(hold_regular_read(local_path(png), expected_path=png))
            length = os.fstat(saved.fileno()).st_size
            require(0 < length <= MAX_PNG_BYTES, "VERIFICATION_REQUIRED",
                    "The tested app's PNG exceeds the capture budget or is empty.")
            require(isinstance(digest, str) and exact_file_sha256(saved, length) == digest.lower(),
                    "VERIFICATION_REQUIRED", "The tested app's PNG is unavailable or changed.")
        except (OSError, ValueError) as error:
            raise ToolFailure("VERIFICATION_REQUIRED", "The tested app's PNG is unavailable or changed.") from error
        evidence = self.directory / f"build-verification-{uuid4().hex}.json"
        record = self.record() | {"statement": statement, "png_sha256": digest,
                                  "png": str(png), "postcondition": self.build_postcondition}
        expected_bytes = json_bytes(record)

        def publish():
            before_publish(evidence.parent, len(expected_bytes))
            quota = self.reserve_quota(len(expected_bytes))
            try:
                write_record(evidence, record)
            except OSError as error:
                # Keep an app evidence failure distinct from registry I/O under the lock.
                raise RuntimeError("The build verification record could not be written.") from error
            finally:
                release_quota(quota)
            try:
                saved_record = pins.enter_context(hold_regular_read(local_path(evidence), expected_path=evidence))
                require(saved_record.read(len(expected_bytes) + 1) == expected_bytes, "VERIFICATION_REQUIRED",
                        "The build verification record differs from the prepared evidence.")
            except (OSError, ValueError) as error:
                raise ToolFailure("VERIFICATION_REQUIRED", "The build verification record is unavailable.") from error

        verification = {"statement": statement, "app_id": self.app_id, "launcher_receipt": str(self.receipt_path),
                        "evidence": str(evidence), "png": str(png), "sha256": self.plan.app_sha256}
        return verification, publish

    def close(self):
        with self.read_lock:
            return self._close_owned()

    def _close_owned_peers(self):
        if self.read_peer is None:
            return self.peer.close() if self.peer else None

        deadline = monotonic() + PEER_CLOSE_TIMEOUT
        self.auxiliary_cleanup_pending = True
        # Drain both owned stdout pipes independently so either child can handle EOF.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="mss-peer-close") as executor:
            primary = None
            primary_submission_error = None
            if self.peer:
                try:
                    primary = executor.submit(self.peer.close, deadline=deadline)
                except (OSError, RuntimeError) as error:
                    # The executor may have accepted this work. Observe exit later.
                    primary_submission_error = error
            try:
                executor.submit(self.read_peer.close, deadline=deadline).result()
            except (ToolFailure, OSError, RuntimeError, ValueError):
                pass  # Keep the pending flag until a later exit observation.
            else:
                self.auxiliary_cleanup_pending = False
            if primary_submission_error is not None:
                raise primary_submission_error
            return primary.result() if primary else None

    def _close_owned(self):
        if self.cleanup_started and self.state in TERMINAL_LIFECYCLE:
            return self.record()
        require(not self.cleanup_started, "CLEANUP_PENDING", "Cleanup was already requested.")
        self.cleanup_started = True
        self.state = "CLOSING"
        code = None
        detail = {"state": "CLEANUP_PENDING", "reason": "LAUNCHER_EXIT_UNCONFIRMED"}
        try:
            code = self._close_owned_peers()
            if self.peer is None and not self.launcher_start_attempted:
                detail = {"state": "FAILED_CLOSED", "reason": "NO_LAUNCHER_START_ATTEMPT"}
            if self.peer:
                receipt, detail = self.read_cleanup_receipt(code)
                self.terminal_receipt = receipt
                if detail["state"] == "CLOSED" and self.startup_failed:
                    detail.update(state="FAILED_CLOSED", reason="ROUTER_STARTUP_FAILED_PROCESS_CLOSED")
        except Exception as error:
            detail = {"state": "CLEANUP_PENDING", "reason": getattr(error, "code", type(error).__name__)}
        try:
            self.stack.close()
        except FixtureLifecycleEvidenceMissing:
            self.fixture_closed_without_report = True
        except Exception:
            self.resource_release_unconfirmed = True
        if self.resource_release_unconfirmed:
            detail = {"state": "CLEANUP_PENDING", "reason": "RESOURCE_RELEASE_UNCONFIRMED"}
        elif self.fixture_closed_without_report and detail["state"] in TERMINAL_LIFECYCLE:
            detail = {"state": "CLEANUP_PENDING", "reason": "FIXTURE_LIFECYCLE_EVIDENCE_NOT_WRITTEN"}
        reader_pending = not self.observe_failed_reader_exit()
        if (self.auxiliary_cleanup_pending or reader_pending) and detail["state"] in TERMINAL_LIFECYCLE:
            detail = {"state": "CLEANUP_PENDING", "reason": "AUXILIARY_EXIT_UNCONFIRMED"}
        self.cleanup_detail = detail
        try:
            if self.launcher_start_attempted or self.directory.is_dir():
                write_cleanup_observation(self.directory / "closure.json", self.record() | {
                    "state": detail["state"], "launcher_exit_code": code,
                })
        except OSError:
            self.state = "CLEANUP_PENDING"
            if detail["state"] in TERMINAL_LIFECYCLE:
                self.cleanup_detail = {"state": self.state, "reason": "CLOSURE_EVIDENCE_NOT_WRITTEN"}
            raise
        self.state = detail["state"]
        if self.state == "CLEANUP_PENDING":
            raise ToolFailure("CLEANUP_PENDING", f"Cleanup is unresolved: {detail['reason']}. See the owned session directory.")
        self.settle_launch_quota()
        return self.record()

    def reconcile_cleanup(self):
        """Only receipt/retained launcher observation; never send quit or repeat close."""
        with self.read_lock:
            if self.state in TERMINAL_LIFECYCLE:
                return self.record()
            require(self.state != "READY", "APP_RUNNING", "A ready app is not a cleanup record.")
            receipt = code = None
            auxiliary_pending = self.auxiliary_cleanup_pending
            try:
                if self.cleanup_started and self.peer is None and not self.launcher_start_attempted:
                    detail = {"state": "FAILED_CLOSED", "reason": "NO_LAUNCHER_START_ATTEMPT"}
                else:
                    code = self.peer.process.poll() if self.peer else None
                    if code is None:
                        detail = {"state": "CLEANUP_PENDING", "reason": "LAUNCHER_EXIT_UNCONFIRMED"}
                    else:
                        receipt, detail = self.read_cleanup_receipt(code)
                if detail["state"] == "CLOSED" and self.startup_failed:
                    detail.update(state="FAILED_CLOSED", reason="ROUTER_STARTUP_FAILED_PROCESS_CLOSED")
                if self.auxiliary_cleanup_pending:
                    if self.read_peer.process.poll() is None:
                        if detail["state"] in TERMINAL_LIFECYCLE:
                            detail = {"state": "CLEANUP_PENDING", "reason": "AUXILIARY_EXIT_UNCONFIRMED"}
                    else:
                        auxiliary_pending = False
            except (ToolFailure, OSError, ValueError) as error:
                detail = {"state": "CLEANUP_PENDING", "reason": getattr(error, "code", type(error).__name__)}
            reader_pending = not self.observe_failed_reader_exit()
            if reader_pending and detail["state"] in TERMINAL_LIFECYCLE:
                detail = {"state": "CLEANUP_PENDING", "reason": "AUXILIARY_EXIT_UNCONFIRMED"}
            if self.resource_release_unconfirmed:
                detail = {"state": "CLEANUP_PENDING", "reason": "RESOURCE_RELEASE_UNCONFIRMED"}
            process = self.identity or receipt or self.terminal_receipt or {}
            receipt_digest = None if receipt is None else hashlib.sha256(
                json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            evidence = self.record() | detail | {
                "pid": process.get("app_pid"), "app_birth_utc": process.get("app_birth_utc"),
                "cleanup_reason": detail["reason"], "observed_launcher_exit_code": code,
                "launcher_receipt_observation_sha256": receipt_digest,
                "auxiliary_exit_unconfirmed": auxiliary_pending or reader_pending,
            }
            if self.fixture_closed_without_report:
                evidence["fixture_listeners_closed"] = True
            if evidence != self.last_cleanup_observation:
                write_cleanup_observation(self.directory / ("cleanup-recheck-" + uuid4().hex + ".json"), evidence)
                self.last_cleanup_observation = evidence
            if receipt is not None:
                self.terminal_receipt = receipt
            self.auxiliary_cleanup_pending = auxiliary_pending
            self.state, self.cleanup_detail = detail["state"], detail
            if self.state in TERMINAL_LIFECYCLE:
                self.settle_launch_quota()
            return self.record()


_stdio_diagnostics = None


class StdioDiagnostics:
    def __init__(self, stream):
        self.messages = Queue(maxsize=8)
        self.closing = Event()
        self.worker = None
        if stream is None:
            return
        fd = None
        try:
            encoding = stream.encoding or "utf-8"
            fd = os.dup(stream.fileno())
            os.set_inheritable(fd, False)
            worker = Thread(target=self._write, args=(fd, encoding), name="mss-diagnostics", daemon=True)
            worker.start()
        except (AttributeError, OSError, RuntimeError, ValueError):
            if fd is not None:
                self._close_fd(fd)
        else:
            self.worker = worker

    @staticmethod
    def _close_fd(fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def _write(self, fd, encoding):
        try:
            while True:
                message = self.messages.get_nowait() if self.closing.is_set() else self.messages.get()
                if message is None:
                    return
                pending = memoryview((message + "\n").encode(encoding, errors="backslashreplace"))
                while pending:
                    count = os.write(fd, pending)
                    if count <= 0:
                        return
                    pending = pending[count:]
        except (Empty, OSError, ValueError):
            pass
        finally:
            self.closing.set()
            self._close_fd(fd)

    def submit(self, message):
        if self.worker is None or self.closing.is_set():
            return
        try:
            self.messages.put_nowait(message)
        except Full:
            pass

    def finish(self):
        self.closing.set()
        if self.worker is not None:
            try:
                self.messages.put_nowait(None)
            except Full:
                pass
            # The daemon owns a raw descriptor. It cannot take a buffered stderr lock
            # or hold up interpreter finalization if the inherited pipe stops draining.
            self.worker.join(timeout=0.25)


def report_diagnostic(message):
    if _stdio_diagnostics is not None:
        _stdio_diagnostics.submit(message)
        return
    stderr = sys.stderr
    if stderr is None:
        return
    try:
        print(message, file=stderr)
    except (OSError, ValueError):
        pass


class Router:
    def __init__(self, repo, *, minimum_free_bytes=0):
        self.minimum_free_bytes = minimum_free_bytes
        data_root = runtime_data_root(repo, os.environ.get("MSS_DATA_ROOT"))
        diagnostics = _stdio_diagnostics
        self.catalog = Catalog(
            repo, Path(sys.executable), data_root=data_root,
            diagnostic_submit=diagnostics.submit if diagnostics is not None else None,
        )
        self.storage_quota = StorageQuota(self.data_root)
        self.root = self.data_root / "proof" / "mss-universal" / "connections" / uuid4().hex
        self.apps = {}
        self.closed_apps = {}
        self.recent_graceful_closes = deque(maxlen=MAX_APPS)
        self.pending_memberships = set()
        self.attachment_capture_budget = CaptureBudget()
        self.direct_peer_logs = DirectPeerLogBudget()
        self.initialized = False
        self.mcp_protocol_version = None
        self.shared = None
        self.pending_store_registration = None
        self.apps_lock = RLock()
        self.operation_recovery_lock = RLock()
        self.pending_operation_recovery = {}
        self.pending_close_admissions = {}
        self.shutdown_event = Event()
        self.stopping = False
        process = process_identity(os.getpid())
        seconds, fraction = divmod(process["birth"] - 116444736000000000, 10_000_000)
        started = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{fraction:07d}Z"
        snapshot = globals().get("_MSS_FROZEN_STARTUP")
        if snapshot is None:
            snapshot = {"capture_mode": "imported_test_context_NOT_ATTESTED", "modules": {},
                        "aggregate_sha256": None, "limitations": ["Use the actual stdio entry point for a frozen source identity."]}
        commit = None
        if (repo / ".git").exists():
            try:
                found = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, timeout=2,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                candidate = found.stdout.decode("ascii").strip()
                if found.returncode == 0 and re.fullmatch(r"[a-f0-9]{40,64}", candidate):
                    commit = candidate
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        self.runtime_info = {
            "server_pid": os.getpid(), "server_started_utc": started, "connection_id": self.root.name,
            "mss_version": "0.1.0-preview.2", "mss_commit": commit, "commit_is_runtime_revision": False,
            "source_manifest": snapshot, "tool_catalog": dict(TOOL_CATALOG),
            "minimum_free_bytes": self.minimum_free_bytes,
        }

    @property
    def data_root(self):
        return getattr(self.catalog, "data_root", self.catalog.repo)

    def storage_refusal(self, directory=None, *, write_bytes=0):
        minimum_free = getattr(self, "minimum_free_bytes", 0)
        if not minimum_free:
            return None
        if directory is None:
            directory = self.data_root
        try:
            free = shutil.disk_usage(local_path(directory, directory=True)).free
        except (OSError, ValueError):
            return result_json({"code": "STORAGE_UNVERIFIED", "effect": "NOT_DISPATCHED",
                                "message": "Could not measure free space on the MSS data volume."}, error=True)
        if free < minimum_free + write_bytes:
            message = ("The MSS data volume cannot preserve its configured free-space floor for this write."
                       if write_bytes else "The MSS data volume is below its configured free-space floor.")
            return result_json({"code": "STORAGE_PRESSURE", "effect": "NOT_DISPATCHED", "message": message},
                               error=True)
        return None

    def reserve_storage_quota(self, byte_count):
        quota = getattr(self, "storage_quota", None)
        if quota is None:
            return None
        self.require_connection_open()
        try:
            token = quota.reserve(byte_count)
        except SharedError as error:
            raise StorageAdmissionFailure(error.code, str(error)) from error
        return QuotaReservation(quota, token) if token is not None else None

    def check_capture_storage(self, directory, deadline):
        if not getattr(self, "minimum_free_bytes", 0):
            return

        def check_admission():
            self.require_connection_open()
            require(deadline is None or monotonic() < deadline, "DEADLINE_EXPIRED",
                    "The queue deadline passed before retained capture admission.")

        check_admission()
        refusal = self.storage_refusal(directory)
        check_admission()
        if refusal is not None:
            details = refusal["structuredContent"]
            raise StorageAdmissionFailure(details["code"], details["message"])

    def begin_shutdown(self):
        self.stopping = True
        event = getattr(self, "shutdown_event", None)
        if event is not None:
            event.set()
        if self.shared is not None:
            try:
                self.shared.cancel_pending(timeout=OPERATION_CONTROL_SQLITE_TIMEOUT)
            except (sqlite3.Error, SharedError):
                self.coordination_shutdown_failed = True
                report_diagnostic("[mss] Unable to persist cancellation during shutdown.")

    def cached_cleanup(self, app_id):
        completed = self.closed_apps.get(app_id)
        if completed is None:
            recent = getattr(self, "recent_graceful_closes", None)
            if recent is not None:
                completed = next((record for record in reversed(recent.copy())
                                  if record["app_id"] == app_id), None)
        if completed and completed.get("state") in TERMINAL_LIFECYCLE:
            return completed | {"already_reconciled": True}
        return None

    def recheck_cleanup(self, app_id, *, during_shutdown=False):
        require(re.fullmatch(r"app_[a-f0-9]{32}", app_id) is not None,
                "INVALID_ARGUMENT", "Use an exact MSS-generated App ID.")
        if (completed := self.cached_cleanup(app_id)) is not None:
            return completed
        try:
            app = self.get_app(app_id, allow_failed_launch=True)
        except ToolFailure as error:
            # Close publishes to the local cache before removing the active app.
            if error.code == "UNKNOWN_APP" and (completed := self.cached_cleanup(app_id)) is not None:
                return completed
            raise
        require(not app.participant, "OWNER_REQUIRED", "Only this launch's owner can reconcile cleanup.")
        shutdown_event = None if during_shutdown else getattr(self, "shutdown_event", None)
        with lock_while_open(app.read_lock, shutdown_event):
            if (completed := self.cached_cleanup(app_id)) is not None:
                return completed
            store = self.cleanup_store(app)
            if (store is not None and not app.launch_publication_uncertain
                    and app.state not in TERMINAL_LIFECYCLE):
                try:
                    store.permission(app_id, owner=True)
                except SharedError as error:
                    if error.code != "UNKNOWN_APP":
                        raise
            record = app.reconcile_cleanup()
            if record["state"] in TERMINAL_LIFECYCLE:
                try:
                    self.finalize_owned_cleanup(app, record)
                except (ToolFailure, sqlite3.Error, OSError) as error:
                    if isinstance(error, ToolFailure) and error.code != "COORDINATION_UNAVAILABLE":
                        raise
                    return record | {
                        "state": "CLEANUP_PENDING", "code": "COORDINATION_UNAVAILABLE",
                        "cleanup_reason": "COORDINATION_UNAVAILABLE", "cleanup_publication": "NOT_VERIFIED",
                    }
            if app.launch_publication_uncertain:
                return record | {"cleanup_publication": "NOT_VERIFIED"}
            return record

    def cleanup_store(self, app):
        if app.startup_failed and not app.launch_publication_uncertain:
            # A definite launch refusal cannot authorize closing a pre-existing row.
            return None
        return self.shared

    def finalize_owned_cleanup(self, app, record):
        store = self.cleanup_store(app)
        app_id = app.app_id
        if store is None:
            require(app.startup_failed and not app.launch_publication_uncertain,
                    "COORDINATION_UNAVAILABLE", "The app's terminal state could not be checked in the coordination store.")
        else:
            try:
                row = (store.owned_app_snapshot(app_id) if app.launch_publication_uncertain
                       else store.app(app_id, require_access=True))
            except SharedError as error:
                if error.code != "UNKNOWN_APP":
                    raise
                require(app.launch_publication_uncertain, "COORDINATION_UNAVAILABLE",
                        "The previously published app is missing from the coordination store.")
            else:
                require(row["owner_connection_id"] == store.connection_id, "OWNER_REQUIRED",
                        "Only the process owner can publish cleanup.")
                if app.launch_publication_uncertain:
                    require(app.identity is not None and app.os_identity is not None
                            and row.get("directory") == str(app.directory)
                            and row.get("identity") == app.identity and row.get("os_identity") == app.os_identity,
                            "IDENTITY_UNVERIFIED", "The shared record belongs to a different launch.")
                # A lost write reply may already have committed CLOSED.
                if row["state"] != "CLOSED":
                    store.update_state(app_id, "CLOSED")
        app.launch_publication_uncertain = False
        self.closed_apps[app_id] = record
        self.apps.pop(app_id, None)

    def _reconcile_archived_cleanup(self, app_id, archive_directory):
        """Read an exact trusted archive directory. This helper is not exposed through MCP."""
        require(re.fullmatch(r"app_[a-f0-9]{32}", app_id) is not None,
                "INVALID_ARGUMENT", "Use an exact MSS-generated App ID.")
        directory = local_path(archive_directory, directory=True)
        require(directory.name == app_id, "OWNERSHIP_UNVERIFIED", "Archive directory does not match this App ID.")
        def read_archive(path, limit):
            try:
                with hold_regular_read(local_path(path), share_delete=True, expected_path=path) as stream:
                    return read_limited_bytes(stream, limit, refusal_code="OWNERSHIP_UNVERIFIED",
                                              description=f"Archived cleanup file {path.name}")
            except FileNotFoundError:
                raise
            except (OSError, ValueError) as error:
                raise ToolFailure("OWNERSHIP_UNVERIFIED", "Archived cleanup file identity is unavailable.") from error

        files = {}
        for name in ("profile.json", "closure.json", "launch-failure.json"):
            path = directory / name
            if path.exists():
                limit = MAX_LAUNCH_PROFILE_BYTES if name == "profile.json" else MAX_ARCHIVED_CLEANUP_BYTES
                files[name] = read_archive(path, limit)
        require("profile.json" in files and any(name in files for name in ("closure.json", "launch-failure.json")),
                "OWNERSHIP_UNVERIFIED", "No MSS launch/closure evidence. No process was targeted.")
        router_records = {}
        for name in ("closure.json", "launch-failure.json"):
            if name not in files:
                continue
            try:
                entry = parse_wire_json(files[name])
            except (ValueError, RecursionError) as error:
                raise ToolFailure("OWNERSHIP_UNVERIFIED", "Archived router cleanup record is invalid.") from error
            require(isinstance(entry, dict) and entry.get("app_id") == app_id
                    and entry.get("state") in ("CLEANUP_PENDING", "FAILED_CLOSED", "CLOSED")
                    and all(entry.get(field) is None or isinstance(entry[field], str)
                            for field in ("profile", "cleanup_reason", "launcher_receipt", "app_sha256"))
                    and (entry.get("startup_failed") is None or type(entry["startup_failed"]) is bool),
                    "OWNERSHIP_UNVERIFIED", "Archived router cleanup record is invalid.")
            router_records[name] = entry
        metadata = router_records.get("launch-failure.json", router_records.get("closure.json"))
        require(len({entry["profile"] for entry in router_records.values() if entry.get("profile") is not None}) <= 1,
                "OWNERSHIP_UNVERIFIED", "Archived router profiles disagree.")
        profile = json.loads(files["profile.json"])
        require(Path(profile["working_directory"]).parent == directory
                and Path(profile["session_root"]) == directory / "sessions"
                and profile.get("admission") == "TRUSTED_DEVELOPMENT",
                "OWNERSHIP_UNVERIFIED", "Materialized profile is outside this recorded MSS launch.")
        receipts = list((directory / "sessions").glob("*/session.json"))
        require(len(receipts) == 1, "OWNERSHIP_UNVERIFIED", "Expected one launch receipt.")
        receipt_path = local_path(receipts[0])
        files[str(receipt_path.relative_to(directory))] = read_launcher_receipt_bytes(
            receipt_path, refusal_code="OWNERSHIP_UNVERIFIED")
        receipt = parse_launcher_receipt(files[str(receipt_path.relative_to(directory))],
                                         refusal_code="OWNERSHIP_UNVERIFIED")
        require(receipt["profile_sha256"].lower() == hashlib.sha256(files["profile.json"]).hexdigest()
                and receipt["app_sha256"].lower() == profile["app_sha256"].lower()
                and receipt["remote_sha256"].lower() == profile["remote_sha256"].lower()
                and receipt["makepad_revision_declared"] == profile["makepad_revision"]
                and receipt.get("profile_id") == profile["id"]
                and receipt_path.parent.name == profile["id"] + "-" + receipt["session_id"]
                and re.fullmatch(r"[a-f0-9]{32}", receipt["session_id"]) is not None,
                "OWNERSHIP_UNVERIFIED", "Profile, receipt and launch session do not agree.")
        for entry in router_records.values():
            for field, value in (("pid", receipt.get("app_pid")), ("app_birth_utc", receipt.get("app_birth_utc")),
                                 ("launcher_exit_code", receipt.get("launcher_exit_code"))):
                observed = entry.get(field)
                require(observed is None or (type(observed) is type(value) and observed == value),
                        "OWNERSHIP_UNVERIFIED", "Archived process binding conflicts.")
            digest = entry.get("app_sha256")
            launcher_receipt = entry.get("launcher_receipt")
            require((digest is None or digest.lower() == receipt["app_sha256"].lower())
                    and (launcher_receipt is None or Path(launcher_receipt) == receipt_path),
                    "OWNERSHIP_UNVERIFIED", "Archived launcher receipt binding conflicts.")
        expected_image = profile["app_executable"]
        require(receipt.get("app_image_expected", receipt.get("app_image", expected_image)) == expected_image
                and receipt.get("app_image") in (None, expected_image),
                "OWNERSHIP_UNVERIFIED", "Archived executable binding conflicts.")
        evidence = {name: hashlib.sha256(value).hexdigest() for name, value in files.items()}
        latest_path = directory / "cleanup-reconciliation.json"

        def latest_snapshot():
            try:
                return read_archive(latest_path, MAX_ARCHIVED_CLEANUP_BYTES)
            except FileNotFoundError:
                return None

        legacy_path = self.catalog.repo / "proof/mss-cleanup-remediation/source-before/MSS_MCP/tools/Start-MakepadMcp.ps1"
        reviewed = (app_id, hashlib.sha256(files[str(receipt_path.relative_to(directory))]).hexdigest(),
                    hashlib.sha256(files["profile.json"]).hexdigest()) in REVIEWED_LEGACY_EXIT
        legacy_known = (reviewed and legacy_path.is_file()
                        and hashlib.sha256(read_archive(legacy_path, MAX_ARCHIVED_CLEANUP_BYTES)).hexdigest()
                        == LEGACY_LAUNCHER_SHA256)
        detail = cleanup_classification(receipt, legacy_known=legacy_known)
        if not legacy_known and "exit_proof" not in receipt and receipt.get("cleanup") == "GRACEFUL":
            detail = {"state": "CLEANUP_PENDING", "reason": "LEGACY_LAUNCHER_PROVENANCE_NOT_VERIFIED"}
        if detail["state"] in TERMINAL_LIFECYCLE:
            # Launcher exit proof cannot settle resources observed only by the original router.
            for entry in router_records.values():
                reason = entry.get("cleanup_reason")
                if entry["state"] == "CLEANUP_PENDING" and reason in (
                        "AUXILIARY_EXIT_UNCONFIRMED", "RESOURCE_RELEASE_UNCONFIRMED",
                        "FIXTURE_LIFECYCLE_EVIDENCE_NOT_WRITTEN"):
                    detail = {"state": "CLEANUP_PENDING", "reason": reason}
                    break
        if detail["state"] == "CLOSED" and any(entry.get("startup_failed") is True for entry in router_records.values()):
            detail.update(state="FAILED_CLOSED", reason="ROUTER_STARTUP_FAILED_PROCESS_CLOSED")
        previous_bytes = latest_snapshot()
        previous = None
        if previous_bytes is not None:
            previous = json.loads(previous_bytes)
            if (detail["state"] in TERMINAL_LIFECYCLE and previous.get("state") == detail["state"]
                    and previous.get("source_evidence") == evidence):
                return previous | {"already_reconciled": True}
        observation = {"kind": "NOT_QUERIED", "no_process_action": True}
        if detail["state"] in TERMINAL_LIFECYCLE:
            try:
                from mss_process import birth_ticks
                current = process_identity(receipt["app_pid"])
                if current["birth"] == birth_ticks(receipt["app_birth_utc"]):
                    observation["kind"] = "ORIGINAL_PROCESS_STILL_LIVE"
                    detail = {"state": "CLEANUP_PENDING", "reason": "EXIT_RECEIPT_CONTRADICTS_LIVE_ORIGINAL"}
                else:
                    observation["kind"] = "PID_REUSED_NO_AUTHORITY_OVER_REPLACEMENT"
            except OSError as error:
                if error.errno == 87:  # ERROR_INVALID_PARAMETER: PID absent; receipt still supplies the exit proof.
                    observation["kind"] = "PID_ABSENT_BOUND_EXIT_RECEIPT_REQUIRED"
                else:
                    observation.update(kind="QUERY_UNAVAILABLE", error_code=error.errno)
                    detail = {"state": "CLEANUP_PENDING", "reason": "CURRENT_IDENTITY_QUERY_UNAVAILABLE"}
        record = {"app_id": app_id, "profile": metadata.get("profile"), **detail,
                  "pid": receipt.get("app_pid"), "app_birth_utc": receipt.get("app_birth_utc"),
                  "app_image_expected": expected_image, "app_sha256": receipt["app_sha256"],
                  "launcher_receipt": str(receipt_path), "source_evidence": evidence,
                  "legacy_source_sha256": LEGACY_LAUNCHER_SHA256 if legacy_known else None,
                  "observation": observation, "reviewed_utc": datetime.now(timezone.utc).isoformat(),
                  "evidence_trust": "Trusted local MSS receipt files, not a cryptographically signed OS attestation."}
        # Keep the first review time for the same observation. Only the published latest can deduplicate it.
        if (detail["state"] == "CLEANUP_PENDING" and isinstance(previous, dict)
                and isinstance(previous.get("reviewed_utc"), str)
                and previous == (record | {"reviewed_utc": previous["reviewed_utc"]})):
            return previous

        record_bytes = json_bytes(record)
        require(len(record_bytes) <= MAX_ARCHIVED_CLEANUP_BYTES, "OWNERSHIP_UNVERIFIED",
                "Generated cleanup review exceeds the MSS byte budget.")
        require(latest_snapshot() == previous_bytes, "OWNERSHIP_UNVERIFIED",
                "Published cleanup review changed during reconciliation.")
        # Append immutable review evidence; preserve the original receipt/closure/failure.
        review_path = directory / ("cleanup-reconciliation-" + uuid4().hex + ".json")
        with review_path.open("xb") as stream:
            stream.write(record_bytes)
        if previous_bytes is not None:
            archive = directory / ("cleanup-reconciliation-prior-" + uuid4().hex + ".json")
            with archive.open("xb") as stream:
                stream.write(previous_bytes)
        temporary = directory / ("cleanup-reconciliation-" + uuid4().hex + ".tmp")
        # A failed exclusive open grants no authority over an existing leaf.
        staging = temporary.open("xb")
        try:
            with staging:
                staging.write(record_bytes)
            os.replace(temporary, latest_path)
        except BaseException as error:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                error.add_note("Could not remove the current cleanup review staging file.")
            raise
        return record

    def require_settled_registration(self):
        require(getattr(self, "pending_store_registration", None) is None, "CLEANUP_PENDING",
                "The coordination connection registration is unconfirmed.")

    def store(self):
        shared = self.shared
        if shared is not None:
            return shared
        with lock_while_open(self.apps_lock, getattr(self, "shutdown_event", None)):
            self.require_connection_open()
            if self.shared is None:
                self.require_settled_registration()
                identity = process_identity(os.getpid())
                self.require_connection_open()
                base = local_directory(self.data_root / "MSS_MCP/profiles/local.shared", create=True)
                self.require_connection_open()
                attempted = None

                def record_attempt(store):
                    nonlocal attempted
                    attempted = store

                try:
                    self.shared = Store(base / "control.sqlite3", self.root.name, identity, is_live,
                                        check_admission=self.require_connection_open,
                                        record_registration_attempt=record_attempt)
                except (sqlite3.Error, OSError):
                    self.pending_store_registration = attempted
                    raise
                # A returned Store remains available to close even during shutdown.
            self.require_connection_open()
            return self.shared

    def permission(self, app_id, *, control=False, owner=False, deadline=None):
        store = self.shared
        require(store is not None, "COORDINATION_UNAVAILABLE", "The MSS coordination store is unavailable.")
        options = {} if deadline is None else {"timeout": max(0, min(5, deadline - monotonic()))}
        mode = store.permission(app_id, control=control, owner=owner, **options)
        if deadline is not None:
            options["timeout"] = max(0, min(5, deadline - monotonic()))
        require(store.app(app_id, **options)["state"] != "OWNER_LOST",
                "OWNER_LOST", "The process owner disconnected; no takeover or further dispatch is allowed.")
        return mode

    def confirm_observation_access(self, app, *, allow_closed=False, timeout=0.25):
        def require_same_attachment():
            self.require_connection_open()
            require(self.apps.get(app.app_id) is app and app.participant and app.state != "DETACHING",
                    "NOT_ATTACHED", "The local attachment is no longer available.")

        require_same_attachment()
        observed = self.shared.require_observation_access(app.app_id, allow_closed=allow_closed, timeout=timeout)
        require_same_attachment()
        return observed

    def build_revision(self, app_id, *, timeout=None):
        budget = {} if timeout is None else {"timeout": timeout}
        operations = [op for op in self.shared.operations(app_id, **budget)
                      if op["tool"] in MUTATIONS - {"mss_activate_build", "mss_close_app", "mss_ui_snap"}
                      and op["state"] not in {"QUEUED", "CANCELLED"}]
        return (max((op["sequence"] for op in operations if op["state"] != "RUNNING"), default=0),
                next((op["sequence"] for op in operations if op["state"] == "RUNNING"), None))

    def build_action(self, app, name, args, deadline, before_dispatch):
        with lock_while_open(app.read_lock, getattr(self, "shutdown_event", None), deadline=deadline):
            remaining = deadline - monotonic()
            require(remaining > 0, "DEADLINE_EXPIRED", "The queue deadline passed before candidate verification.")
            self.require_connection_open()
            revision, running = self.build_revision(app.app_id, timeout=min(5, remaining))
            self.require_connection_open()
            before = app.build_precondition
            app.clear_build_evidence()
            if (name not in {"mss_ui_act", "mss_ui_type"} or before is None or running is None
                    or before["operation_sequence"] != revision or before["window"] != args.get("w")):
                before = None
            else:
                window = before["window"]
                query = before["query"]
                before["query_sha256"] = hashlib.sha256(query.encode("utf-8")).hexdigest()
                require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before candidate verification.")
                sampled = app.read_call("mss_ui_find", {"w": window, "q": query, "json": True},
                                        before_read=self.require_connection_open, dispatch_deadline=deadline)
                current = build_observation(sampled, window)
                if current is None or current[0] != before["count"] or current[1] < before["updates"]:
                    before = None
                else:
                    before["updates"] = current[1]
        require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
        self.require_connection_open()
        result = app.call(name, args, before_dispatch=before_dispatch, dispatch_deadline=deadline)
        if before is not None and app.build_action_dispatched and not result.get("isError"):
            with app.read_lock:
                app.build_action = {"operation_sequence": running, "before": before}
        return result

    def require_connection_open(self):
        require(not getattr(self, "stopping", False), "CONNECTION_CLOSING", "This connection is closing.")

    def build_read(self, app, name, args):
        with lock_while_open(app.read_lock, getattr(self, "shutdown_event", None)):
            self.require_connection_open()
            revision = self.build_revision(app.app_id)
            result = app.read_call(name, args.copy(), before_read=self.require_connection_open)
            if revision[1] is not None or self.build_revision(app.app_id) != revision:
                return result
            if name == "mss_ui_find":
                if args.keys() == {"w", "q", "json"} and args["json"] and args["q"].strip():
                    app.build_precondition = None
                    observation = build_observation(result, args["w"])
                    if observation is not None:
                        window_id = int(args["w"].split(":")[1])
                        try:
                            status = native_json(app.read_call("mss_status", {}, before_read=self.require_connection_open))
                        except ToolFailure:
                            status = {}
                        if single_build_window(status, window_id) and self.build_revision(app.app_id) == revision:
                            count, updates = observation
                            app.build_precondition = {"operation_sequence": revision[0], "window": args["w"],
                                                      "query": args["q"], "count": count, "updates": updates}
                return result
            action = app.build_action
            if action is None or action["operation_sequence"] != revision[0]:
                return result
            before = action["before"]
            window = before["window"]
            if name == "mss_ui_wait":
                self.observe_build_wait(app, args, result, action)
            elif app.build_postcondition is not None and name == "mss_ui_tree" and args.get("json", True):
                observation = build_observation(result, window)
                if observation and observation[0] > 0 and observation[1] >= app.build_postcondition["after_updates"]:
                    app.build_tree_observed = True
            elif app.build_postcondition is not None and name == "mss_grab" and not args.get("preview"):
                app.build_png = None
                metadata = result.get("structuredContent", {})
                if not result.get("isError") and metadata.get("w") == int(window.split(":")[1]) and "sha256" in metadata:
                    app.build_png = (Path(metadata["png"]), metadata["sha256"])
            return result

    def observe_build_wait(self, app, args, result, action):
        app.build_postcondition = None
        app.build_tree_observed = False
        app.build_png = None
        before = action["before"]
        expected = 0 if args.get("gone") is True else args.get("count")
        if (args.keys() - {"q", "w", "json", "timeout_ms", "count", "gone"} or args.get("json") is not True
                or ("gone" in args) == ("count" in args) or type(expected) is not int or expected < 0
                or before["window"] != args.get("w") or before["count"] == expected
                or before["query_sha256"] != hashlib.sha256(args["q"].encode("utf-8")).hexdigest()):
            return
        observation = build_observation(result, before["window"])
        if observation and observation[0] == expected and observation[1] > before["updates"]:
            app.build_postcondition = {"query_sha256": before["query_sha256"], "window": before["window"],
                                       "operation_sequence": action["operation_sequence"],
                                       "before_count": before["count"], "count": observation[0],
                                       "before_updates": before["updates"], "after_updates": observation[1]}

    def publish(self, app):
        record = {key: value for key, value in app.record().items()
                  if key not in {"cleanup_reason", "launcher_start_attempted", "startup_failed"}}
        store = self.store()
        self.require_connection_open()
        publication = record | {
            "directory": str(app.directory), "os_identity": app.os_identity,
            "identity": app.identity, "native_tools": sorted(app.native_tools & SHARED_NATIVE_TOOLS),
            "remote_endpoint_sha256": app.remote_endpoint_sha256,
            "profile_sha256": app.plan.profile_sha256,
            "launch_policy": {"access": app.plan.access, "allowed_press_paths": list(app.plan.allowed_press_paths)},
        }
        try:
            store.publish(app.app_id, publication, before_insert=self.require_connection_open)
        except (sqlite3.Error, OSError):
            app.launch_publication_uncertain = True
            raise

    def attachment_policy(self, row, app_sha256):
        profile = row["profile"]
        viewer_access = self.catalog.entries[profile]["access"]
        viewer_paths = self.catalog.press_paths(profile, app_sha256)
        if "launch_policy" not in row:
            return "read-only", ()
        owner = row["launch_policy"]
        require(isinstance(owner, dict) and owner.keys() == {"access", "allowed_press_paths"}
                and owner["access"] in ("semantic", "read-only")
                and isinstance(owner["allowed_press_paths"], list),
                "IDENTITY_UNVERIFIED", "Invalid owned launch policy.")
        owner_access = owner["access"]
        owner_paths = tuple(owner["allowed_press_paths"])
        if owner_paths:
            try:
                Catalog.validate_allowed_presses(
                    profile, "native", owner_access, {"app_sha256": app_sha256, "paths": list(owner_paths)})
            except ValueError as error:
                raise ToolFailure("IDENTITY_UNVERIFIED", "Invalid owned launch policy.") from error
        if owner_access == "semantic":
            return viewer_access, viewer_paths
        if viewer_access == "semantic":
            return "read-only", owner_paths
        return "read-only", tuple(path for path in owner_paths if path in viewer_paths)

    def require_app_capacity(self):
        # Stdio serializes launch and attachment admission in the same worker slot.
        occupied = len(self.apps) + len(getattr(self, "pending_memberships", ()))
        require(occupied < MAX_APPS, "APP_LIMIT",
                "Close an owned app, detach an attachment, or confirm pending cleanup before admitting another app.")

    def attach(self, app_id):
        self.require_connection_open()
        existing = self.apps.get(app_id)
        if existing is not None:
            require(existing.state != "DETACHING", "CLEANUP_PENDING", "Finish detaching the previous Remote client.")
            raise ToolFailure("ALREADY_ATTACHED", "This connection already holds the app.")
        require(app_id not in getattr(self, "pending_memberships", ()), "CLEANUP_PENDING",
                "Release the unconfirmed membership before attaching again.")
        self.require_app_capacity()
        if (refusal := self.storage_refusal()) is not None:
            return refusal
        store = self.store()
        self.require_connection_open()
        try:
            store.attach(app_id, fresh=True)
        except AttachmentAdmissionFailure as error:
            if not self.release_attachment_membership(store, app_id, verify_first=True):
                self.pending_memberships.add(app_id)
                raise ToolFailure("CLEANUP_PENDING", "Attachment membership release is unconfirmed.") from error
            raise
        app = None
        try:
            self.require_connection_open()
            row = store.app(app_id, require_access=True)
            base = local_path(self.data_root / "proof/mss-universal/connections", directory=True)
            directory = local_path(row["directory"], directory=True)
            require(directory.is_relative_to(base) and directory.name == app_id,
                    "IDENTITY_UNVERIFIED", "Shared app directory is not an MSS launch.")
            profile_path = local_path(directory / "profile.json")
            receipt_path = local_path(row["launcher_receipt"])
            receipt = parse_launcher_receipt(read_launcher_receipt_bytes(receipt_path))

            def matching_sha256(expected, *digests):
                return (isinstance(expected, str) and re.fullmatch(r"[a-fA-F0-9]{64}", expected)
                        and all(isinstance(digest, str) and digest.lower() == expected.lower()
                                for digest in digests))

            receipt_profile_sha256 = receipt.get("profile_sha256")
            # Older owners only published the app digest. Their launcher receipt still pins the profile.
            profile_sha256 = row.get("profile_sha256", receipt_profile_sha256)
            require(matching_sha256(profile_sha256, receipt_profile_sha256),
                    "IDENTITY_UNVERIFIED", "Launcher receipt does not match the owner's profile digest.")
            try:
                profile_bytes = read_pinned_profile(profile_path, profile_sha256)
            except (OSError, ValueError) as error:
                raise ToolFailure("IDENTITY_UNVERIFIED", "Launch profile file identity is unavailable.") from error
            profile = json.loads(profile_bytes)
            require(isinstance(profile, dict), "IDENTITY_UNVERIFIED", "Expected a launch profile object.")
            require(receipt["status"] == "READY" and row["profile"] in self.catalog.entries,
                    "APP_UNAVAILABLE", "Shared launcher is not ready.")
            launch_mode = profile.get("launch_mode", "hidden")
            require_launch_mode_receipt(receipt, launch_mode)
            require(row.get("launch_mode", "hidden") == launch_mode
                    and (launch_mode == "hidden" or profile.get("visible_native_supported") is True),
                    "IDENTITY_UNVERIFIED", "Shared app launch mode does not match the owner's admitted profile.")
            app_sha256 = row.get("app_sha256")
            require(matching_sha256(app_sha256, receipt.get("app_sha256"), profile.get("app_sha256")),
                    "IDENTITY_UNVERIFIED", "Launcher receipt and profile must match the owner's app digest.")
            remote_sha256 = profile.get("remote_sha256")
            require(matching_sha256(remote_sha256, receipt.get("remote_sha256")),
                    "IDENTITY_UNVERIFIED", "Launcher receipt does not match the profile's Remote digest.")
            makepad_revision = profile.get("makepad_revision")
            require(isinstance(makepad_revision, str) and re.fullmatch(r"[a-fA-F0-9]{40}", makepad_revision)
                    and makepad_revision == receipt.get("makepad_revision_declared"),
                    "IDENTITY_UNVERIFIED", "Launcher receipt does not match the profile's Makepad revision.")
            access, allowed_press_paths = self.attachment_policy(row, app_sha256)
            try:
                check_pin(local_path(profile["app_executable"]), app_sha256)
                check_pin(local_path(profile["remote_executable"]), remote_sha256)
            except (OSError, ValueError) as error:
                raise ToolFailure("IDENTITY_UNVERIFIED", "Pinned guest or Remote executable identity is unavailable.") from error
            identity, os_identity = row["identity"], row["os_identity"]
            require(identity.get("launch_mode", "hidden") == launch_mode
                    and identity.get("window_visibility") == receipt.get("window_visibility"),
                    "IDENTITY_UNVERIFIED", "Shared app launch mode does not match the owner's process identity.")

            def confirm_attachment_access():
                self.require_connection_open()
                confirm_app(identity, os_identity)
                require(os_identity["windows_session"] == process_identity(os.getpid())["windows_session"],
                        "ACCESS_DENIED", "Only the current Windows session is supported.")
                self.require_connection_open()
                state, _ = store.require_observation_access(app_id)
                require(state == "READY", "APP_UNAVAILABLE", "The shared app is no longer ready.")

            env = {key: os.environ[key] for key in SYSTEM_KEYS if key in os.environ}
            windows = Path(env["SystemRoot"])
            env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
            plan = LaunchPlan([], Path(profile["working_directory"]), env, Path(profile["session_root"]),
                              Path(profile["app_executable"]), app_sha256, remote_sha256,
                              makepad_revision, profile_sha256,
                              access, row.get("build_id"), allowed_press_paths=allowed_press_paths,
                              launch_mode=launch_mode)
            native_tools = set(row["native_tools"])
            confirm_attachment_access()

            parent = self.launch_directory(app_id)
            parent.mkdir(exist_ok=True)
            parent = local_path(parent, directory=True)
            own_directory = parent / ("attachment-" + uuid4().hex)
            own_directory.mkdir()
            app = App(row["profile"], app_id, own_directory, capture_budget=self.attachment_capture_budget,
                      launch_mode=launch_mode, shutdown_event=getattr(self, "shutdown_event", None),
                      check_capture_storage=self.check_capture_storage, reserve_direct_log=self.reserve_direct_log,
                      can_retain_direct_log=self.can_retain_direct_log,
                      reserve_storage_quota=self.reserve_storage_quota)
            app.artifacts.mkdir()
            app.plan = plan
            app.identity, app.os_identity = identity, os_identity
            app.remote_endpoint_sha256 = row.get("remote_endpoint_sha256")
            app.native_tools = native_tools
            app.receipt_path, app.participant = receipt_path, True
            app.peer = app.direct_peer(own_directory, before_client_start=confirm_attachment_access)
            app.state = "READY"
            app.ensure_ready()
            confirmed = store.app(app_id, require_access=True)
            require(confirmed["state"] == "READY", "APP_UNAVAILABLE", "The shared app is no longer ready.")
            mode = confirmed["share_mode"]
            response = result_json(app.record() | {"mode": mode, "owner": False}
                                   | app.human_view_capabilities(can_control=mode == "control"))
            self.require_connection_open()
            self.apps[app_id] = app
            return response
        except Exception as error:
            cleanup_pending = []
            if isinstance(error, RemoteClientCleanupPending):
                app.peer = error.peer
                cleanup_pending.append("Remote client exit")
            elif app is not None and app.peer is not None:
                try:
                    app.peer.close()
                except Exception:
                    cleanup_pending.append("Remote client exit")
                else:
                    app.peer = None
            released = self.release_attachment_membership(store, app_id)
            if app is not None and app.peer is not None:
                app.begin_detach()
                app.detach_membership = "RELEASED" if released else "UNKNOWN"
                app.detach_attempted_peers.add("peer")
                self.apps[app_id] = app
            elif not released:
                self.pending_memberships.add(app_id)
            if not released:
                cleanup_pending.append("membership release")
            if cleanup_pending:
                raise ToolFailure("CLEANUP_PENDING",
                                  "Attachment failed. Could not confirm " + " or ".join(cleanup_pending) + ".") from error
            raise

    @staticmethod
    def attachment_membership(store, app_id):
        try:
            store.attachment_membership(app_id)
        except SharedError as error:
            return "RELEASED" if error.code == "NOT_ATTACHED" else "UNKNOWN"
        except sqlite3.Error:
            return "UNKNOWN"
        return "ACTIVE"

    def release_attachment_membership(self, store, app_id, *, verify_first=False):
        if verify_first:
            state = self.attachment_membership(store, app_id)
            if state != "ACTIVE":
                return state == "RELEASED"
        try:
            store.detach(app_id, timeout=0.25)
        except SharedError as error:
            return error.code == "NOT_ATTACHED"
        except sqlite3.Error:
            return self.attachment_membership(store, app_id) == "RELEASED"
        return True

    def detach(self, app_id):
        if app_id in self.pending_memberships:
            with self.apps_lock:
                require(app_id in self.pending_memberships, "NOT_ATTACHED", "The pending membership was released.")
                require(self.release_attachment_membership(self.store(), app_id, verify_first=True),
                        "CLEANUP_PENDING", "Attachment membership release is unconfirmed.")
                self.pending_memberships.remove(app_id)
            return result_json({"app_id": app_id, "state": "DETACHED", "app_closed": False})
        app = self.get_app(app_id, allow_detaching=True)
        require(app.participant, "OWNER_CANNOT_DETACH", "Owner closes its app; ownership is not transferred.")
        store = self.store()
        with app.read_lock:
            require(self.apps.get(app_id) is app, "NOT_ATTACHED", "This attachment has already been released.")
            app.begin_detach()
            with self.closing_attachment_peers(app):
                # A later detach may write only after readback proves the membership remains active.
                if app.detach_membership == "UNKNOWN":
                    app.detach_membership = self.attachment_membership(store, app_id)
                if app.detach_membership == "ACTIVE":
                    try:
                        store.detach(app_id)
                    except SharedError as error:
                        app.detach_membership = "RELEASED" if error.code == "NOT_ATTACHED" else "UNKNOWN"
                    except sqlite3.Error:
                        app.detach_membership = self.attachment_membership(store, app_id)
                    else:
                        app.detach_membership = "RELEASED"

            reader_exited = app.observe_failed_reader_exit()
            require(app.detach_membership == "RELEASED" and app.peer is None and app.read_peer is None and reader_exited,
                    "CLEANUP_PENDING", "Attachment membership release or Remote client exit is unconfirmed.")
            self.apps.pop(app_id)
        return result_json({"app_id": app_id, "state": "DETACHED", "app_closed": False})

    @staticmethod
    @contextmanager
    def closing_attachment_peers(app):
        """Start local client cleanup while the caller releases SQLite membership."""
        to_close = {}
        for name in ("read_peer", "peer"):
            client = getattr(app, name)
            if client is None:
                continue
            if name not in app.detach_attempted_peers:
                to_close[name] = client
                continue
            # A prior close may already have delivered EOF. Observe the retained process.
            try:
                exited = client.process.poll() is not None
            except (OSError, ValueError):
                exited = False
            if exited:
                setattr(app, name, None)

        if not to_close:
            yield
            return
        deadline = monotonic() + PEER_CLOSE_TIMEOUT
        with ThreadPoolExecutor(max_workers=len(to_close), thread_name_prefix="mss-detach-peer") as executor:
            closing = {}
            for name, client in to_close.items():
                app.detach_attempted_peers.add(name)
                try:
                    closing[name] = executor.submit(client.close, deadline=deadline)
                except (OSError, RuntimeError):
                    # Submission may have queued the close before raising. Keep this
                    # client for exit observation and continue with the other client.
                    continue
            try:
                yield
            finally:
                for name, closed in closing.items():
                    try:
                        closed.result()
                    except (ToolFailure, OSError, RuntimeError, ValueError):
                        continue  # Keep only the unresolved client for later observation.
                    setattr(app, name, None)

    def get_app(self, app_id, *, allow_detaching=False, allow_failed_launch=False):
        app = self.apps.get(app_id)
        require(app is not None, "UNKNOWN_APP", "App ID is not owned by this MCP connection.")
        require(app.state != "STARTING", "APP_STARTING", "The launch has not finished admission.")
        require(allow_detaching or app.state != "DETACHING",
                "CLEANUP_PENDING", "This attachment is being released.")
        require(allow_failed_launch or not getattr(app, "startup_failed", False),
                "CLEANUP_PENDING", "Recheck the failed launch before using its shared record.")
        return app

    def can_retain_direct_log(self, directory):
        return (self.direct_peer_logs.can_reserve()
                and self.storage_refusal(directory, write_bytes=MAX_PEER_STDERR_BYTES) is None)

    def reserve_direct_log(self, *, allow_retention):
        return self.direct_peer_logs.reserve(allow_retention=allow_retention)

    def launch_directory(self, app_id):
        return local_directory(self.root, create=True) / app_id

    def save_admitted(self, profile, digest):
        pin = self.catalog.entries.get(profile, {}).get("document_save_sha256")
        return isinstance(digest, str) and isinstance(pin, str) and digest.lower() == pin.lower()

    def save_folder(self, app):
        require(self.save_admitted(app.profile, app.plan.app_sha256), "UNSUPPORTED",
                "The application build is not admitted for document saving.")
        # Attached callers use the owner's already verified launch path.
        directory = app.plan.session_root.parent / "artifacts" if app.participant else app.artifacts
        try:
            require(local_path(directory, directory=True) == directory, "SAVE_FOLDER_UNAVAILABLE",
                    "The MSS save folder is unavailable.")
        except (ValueError, OSError) as error:
            raise ToolFailure("SAVE_FOLDER_UNAVAILABLE", "The MSS save folder is unavailable.") from error
        return directory

    def document_state(self, args):
        app = self.get_app(args["app_id"])
        self.permission(app.app_id, owner=True)
        require(not app.participant and self.save_admitted(app.profile, app.plan.app_sha256), "UNSUPPORTED",
                "This connection does not own an admitted Writer instance.")
        with lock_while_open(app.read_lock, getattr(self, "shutdown_event", None)):
            self.require_connection_open()
            app.ensure_ready(allow_unknown=True)
            if WRITER_STATE in app.native_tools:
                reply = native_json(app.peer.call(WRITER_STATE, {}))
            else:
                require(WRITER_READ_PARAGRAPH in app.native_tools, "UNSUPPORTED",
                        "The Writer document state is unavailable.")
                reply = native_json(app.peer.call(WRITER_READ_PARAGRAPH, {"paragraph_index": 0, "max_bytes": 1}))
            require(isinstance(reply, dict) and reply.get("status") == "ok"
                    and writer_decimal(reply.get("document_id")) and writer_decimal(reply.get("revision")),
                    "DOCUMENT_STATE_UNAVAILABLE", "The active Writer document has no verified identity or revision.")
        metadata = {key: reply[key] for key in ("is_new", "draft_pending") if type(reply.get(key)) is bool}
        return result_json({"app_id": app.app_id, "document_id": reply["document_id"], "revision": reply["revision"]}
                           | metadata)

    def list_save_folders(self):
        folders = []
        for app in tuple(self.apps.values()):
            if app.plan is None or not self.save_admitted(app.profile, app.plan.app_sha256):
                continue
            try:
                self.permission(app.app_id, owner=not app.participant)
                if app.participant:
                    self.confirm_observation_access(app)
            except (ToolFailure, SharedError):
                continue
            folders.append({"app_id": app.app_id, "profile": app.profile, "state": app.state})
        for record in getattr(self, "recent_graceful_closes", ()):
            if self.save_admitted(record["profile"], record.get("app_sha256")):
                folders.append({key: record[key] for key in ("app_id", "profile", "state")})
        return result_json({"folders": folders})

    def list_saved_files(self, args):
        app_id = args["app_id"]
        app = self.apps.get(app_id)
        if app is None:
            closed = next((record for record in getattr(self, "recent_graceful_closes", ())
                           if record["app_id"] == app_id), None)
            require(closed is not None and self.save_admitted(closed["profile"], closed.get("app_sha256")),
                    "APP_NOT_FOUND", "No accessible MSS save folder matches this app ID.")
            directory = local_path(self.root / app_id / "artifacts", directory=True)
            files = self.saved_file_rows(directory)
        else:
            with lock_while_open(app.read_lock, getattr(self, "shutdown_event", None)):
                self.permission(app_id, owner=not app.participant)
                if app.participant:
                    self.confirm_observation_access(app)
                files = self.saved_file_rows(self.save_folder(app))
                if app.participant:
                    self.confirm_observation_access(app)
        return result_json({"app_id": app_id, "files": files})

    @staticmethod
    def saved_file_rows(directory):
        files = []
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries, 1):
                require(count <= MAX_SAVE_DIRECTORY_ENTRIES, "SAVE_FOLDER_LIMIT",
                        "The MSS save folder contains too many entries.")
                if not valid_docx_filename(entry.name):
                    continue
                try:
                    details = os.stat(entry.path, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (stat.S_ISREG(details.st_mode) and details.st_nlink == 1
                        and not getattr(details, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        and 0 < details.st_size <= MAX_DOCX_SAVE_BYTES):
                    files.append({"filename": entry.name, "size_bytes": details.st_size})
                    require(len(files) <= MAX_SAVED_FILES, "SAVE_FOLDER_LIMIT",
                            "The MSS save folder contains too many DOCX files.")
        return sorted(files, key=lambda row: (row["filename"].casefold(), row["filename"]))

    def save_document(self, args, *, deadline):
        filename = args["filename"]
        require(valid_docx_filename(filename), "INVALID_FILENAME", "Specify a simple Windows .docx filename.")
        require(writer_decimal(args["document_id"]) and writer_decimal(args["expected_revision"]),
                "INVALID_ARGUMENT", "Document ID and revision must be unsigned decimal strings.")
        app = self.get_app(args["app_id"])
        self.permission(app.app_id, control=True, owner=True, deadline=deadline)
        require(not app.participant and app.plan.access == "semantic" and WRITER_SAVE in app.native_tools,
                "UNSUPPORTED", "The owned app does not expose the Writer save operation.")
        directory = self.save_folder(app)
        require(app.plan.env.get(DOCUMENT_OUTPUT_ENV) == str(directory), "UNSUPPORTED",
                "This launch did not receive a trusted MSS save folder.")
        return self.queued(
            app, "mss_save_document", args,
            lambda ticket_deadline, before_dispatch: self.write_document(
                app, args, deadline=ticket_deadline, before_dispatch=before_dispatch),
            deadline=deadline, controls_dispatch=True,
        )

    def write_document(self, app, args, *, deadline, before_dispatch):
        app.ensure_ready()
        directory = self.save_folder(app)
        filename = args["filename"]
        if os.path.lexists(directory / filename):
            return result_json({"code": "FILE_EXISTS", "message": "The destination already exists."}, error=True)
        refusal = self.storage_refusal(directory, write_bytes=MAX_DOCX_SAVE_BYTES)
        if refusal is not None:
            return refusal
        quota = app.reserve_quota(MAX_DOCX_SAVE_BYTES)
        dispatched = settled = False

        def record_send():
            nonlocal dispatched
            dispatched = True

        native_args = {key: args[key] for key in ("document_id", "expected_revision", "filename")}
        native_args["max_bytes"] = MAX_DOCX_SAVE_BYTES
        try:
            reply = native_json(call_native_mutation(
                app.peer, WRITER_SAVE, native_args, deadline=deadline,
                before_dispatch=before_dispatch, record_start=record_send,
            ))
            if isinstance(reply, dict) and reply.get("status") == "refused" and reply.get("code") in SAVE_REFUSALS:
                settled = True
                code = "FILE_EXISTS" if reply["code"] == "DESTINATION_EXISTS" else reply["code"]
                return result_json({"code": code, "effect": "NOT_APPLIED",
                                    "message": "Writer refused the save before changing the file."}, error=True)
            require(isinstance(reply, dict) and reply.get("status") == "saved"
                    and reply.get("document_id") == args["document_id"]
                    and reply.get("revision") == args["expected_revision"]
                    and reply.get("filename") == filename and type(reply.get("size_bytes")) is int
                    and 0 < reply["size_bytes"] <= MAX_DOCX_SAVE_BYTES,
                    "SAVE_UNVERIFIED", "Writer returned an unverified save receipt.")
            digest = verified_saved_file(self.save_folder(app), filename, reply["size_bytes"])
            settled = True
            return result_json({"code": "SAVED", "effect": "VERIFIED", "filename": filename,
                                "app_id": app.app_id, "document_id": args["document_id"],
                                "revision": args["expected_revision"], "size_bytes": reply["size_bytes"],
                                "sha256": digest})
        except (ToolFailure, TransportFailure, OSError, ValueError, TypeError):
            if not dispatched:
                raise
            app.record_channel_failure("OUTCOME_UNKNOWN")
            return result_json({"code": "OUTCOME_UNKNOWN", "effect": "OUTCOME_UNKNOWN",
                                "message": "The Writer save could not be confirmed. It was not replayed."}, error=True)
        finally:
            if dispatched and not settled:
                app.document_save_quota = quota
            else:
                release_quota(quota)

    def export_fragment(self, args, *, deadline):
        require(args["format"] == writer_buffer.FORMAT, "UNSUPPORTED_FORMAT", "Only writer-rich-text is supported.")
        source = self.get_app(args["source_app_id"])
        target = self.get_app(args["target_app_id"])
        require(not source.participant and not target.participant, "OWNER_REQUIRED",
                "This connection must own both Writer instances.")
        self.permission(source.app_id, owner=True, deadline=deadline)
        self.permission(target.app_id, control=True, owner=True, deadline=deadline)
        require(source is not target, "INVALID_ARGUMENT", "Select two distinct app IDs.")
        source.ensure_ready()
        target.ensure_ready()
        require(source.identity["app_pid"] != target.identity["app_pid"],
                "INVALID_ARGUMENT", "Transfer requires two distinct processes.")
        require(source.profile == target.profile == "rudraoffice" and source.plan.access == target.plan.access == "semantic"
                and source.plan.makepad_revision == target.plan.makepad_revision
                and writer_buffer.EXPORT_TOOL in source.native_tools and writer_buffer.PASTE_TOOL in target.native_tools,
                "UNSUPPORTED", "Both owned apps must expose compatible Writer transfer tools.")
        self.require_connection_open()
        if monotonic() >= deadline:
            return expired_before_queue()
        try:
            fragment = native_json(source.peer.call(
                writer_buffer.EXPORT_TOOL, {"source": "clipboard"}, dispatch_deadline=deadline, reply_deadline=deadline,
            ))
        except ToolFailure as error:
            if error.code != "DEADLINE_EXPIRED":
                raise
            return expired_before_queue()
        except RemoteShutdown as error:
            raise ToolFailure(error.code, str(error)) from error
        except TransportFailure as error:
            source.state = "TRANSPORT_LOST"
            raise ToolFailure("TRANSPORT_LOST", "Source export failed before paste was sent.") from error
        refusal = writer_buffer.refusal_code(fragment)
        if refusal:
            return result_json({"code": "TRANSFER_REFUSED", "phase": "export", "reason": refusal}, error=True)
        try:
            metadata = writer_buffer.fragment_metadata(fragment)
        except writer_buffer.WriterFragmentError as error:
            raise ToolFailure(error.code, str(error)) from error
        return target, fragment, metadata

    def transfer_fragment(self, args, *, deadline):
        exported = self.export_fragment(args, deadline=deadline)
        if isinstance(exported, dict):
            return exported  # Export refusal; no target action was enqueued or sent.
        target, fragment, metadata = exported
        if monotonic() >= deadline:
            return expired_before_queue()

        def paste_with_deadline(deadline, begin_dispatch):
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before paste.")
            return self.paste_fragment(target, args, fragment, metadata,
                                       deadline=deadline, before_dispatch=begin_dispatch)

        return self.queued(target, "mss_transfer_fragment", args, paste_with_deadline,
                           deadline=deadline, controls_dispatch=True)

    def paste_fragment(self, target, args, fragment, metadata, *, deadline, before_dispatch):
        target.ensure_ready()
        dispatched = False

        def record_paste():
            nonlocal dispatched
            dispatched = True

        try:
            reply = native_json(call_native_mutation(
                target.peer, writer_buffer.PASTE_TOOL, {"fragment": fragment}, deadline=deadline,
                before_dispatch=before_dispatch, record_start=record_paste,
            ))
        except (ToolFailure, TransportFailure, RecursionError):
            if not dispatched:
                raise
            reply = None
        refusal = writer_buffer.refusal_code(reply)
        if refusal:
            return result_json({"code": "TRANSFER_REFUSED", "phase": "paste", "reason": refusal}, error=True)
        if writer_buffer.matches_paste(reply, metadata):
            target.build_action_dispatched = True
            target.build_postcondition = None
            return result_json({"code": "DISPATCHED", "effect": "NOT_VERIFIED",
                                "model_match": True, **args, **metadata})

        target.record_channel_failure("OUTCOME_UNKNOWN")
        raise ToolFailure("OUTCOME_UNKNOWN", "Writer paste outcome is unconfirmed. The request was not replayed.")

    def forget_observed_recovery(self, receipt, connection_id):
        pending = getattr(self, "pending_operation_recovery", {})
        close_admissions = getattr(self, "pending_close_admissions", {})
        if receipt["state"] not in TERMINAL or not (pending or close_admissions):
            return
        operation_id = receipt["operation_id"]
        identity = (receipt["app_id"], receipt["tool"], receipt["sequence"], receipt["connection_id"])
        with self.operation_recovery_lock:
            observed = pending.get(operation_id)
            if observed is not None and observed[0] == identity:
                del pending[operation_id]
            if (receipt["tool"] == "mss_close_app" and receipt["connection_id"] == connection_id
                    and close_admissions.get(operation_id) == (receipt["app_id"], receipt["sequence"])):
                del close_admissions[operation_id]

    def forget_settled_recovery(self, app, claimed):
        pending = getattr(self, "pending_operation_recovery", {})
        close_admissions = getattr(self, "pending_close_admissions", None)
        if close_admissions is None and not pending:
            return
        # A committed FIFO claim proves earlier same-app tickets no longer hold the queue.
        with self.operation_recovery_lock:
            app.last_claimed_sequence = max(getattr(app, "last_claimed_sequence", 0), claimed["sequence"])
            for operation_id, (identity, _, _) in list(pending.items()):
                app_id, _, sequence, connection_id = identity
                if (app_id == claimed["app_id"] and connection_id == claimed["connection_id"]
                        and sequence < claimed["sequence"]):
                    del pending[operation_id]
            for operation_id, (app_id, sequence) in list((close_admissions or {}).items()):
                if app_id == claimed["app_id"] and sequence < claimed["sequence"]:
                    del close_admissions[operation_id]

    def queued(self, app, name, args, dispatch, *, deadline=None,
               controls_dispatch=False, preflight_effect="NOT_APPLIED"):
        require(not getattr(self, "stopping", False) or name == "mss_close_app",
                "CONNECTION_CLOSING", "This connection is closing; no new GUI mutation was accepted.")
        store = self.shared
        op = None
        dispatched = False
        dispatch_fenced = False
        completion = None
        diagnostic = None

        def queued_refusal(receipt):
            code = "STALE_FRAME" if receipt["code"] == "STALE_FRAME" else receipt["state"]
            return result_json({"code": code, "operation_id": receipt["operation_id"],
                                "operation_state": receipt["state"], "operation_code": receipt["code"],
                                "operation_sequence": receipt["sequence"], "effect": "NOT_DISPATCHED"}, error=True)

        def record_dispatch():
            nonlocal dispatched
            dispatched = True

        def begin_dispatch(*, defer_record=False, sending=False):
            nonlocal dispatch_fenced
            require(not getattr(self, "stopping", False) or name == "mss_close_app",
                    "CONNECTION_CLOSING", "The connection closed before dispatch.")
            require(monotonic() < op["deadline"], "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
            # Compact resize reaches this guard only when it will change geometry.
            if name == "mss_resize" and args.get("preview") and getattr(self, "minimum_free_bytes", 0):
                refusal = self.storage_refusal()
                self.require_connection_open()
                require(monotonic() < op["deadline"], "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
                if refusal is not None:
                    details = refusal["structuredContent"]
                    raise ToolFailure(details["code"], details["message"])
            if getattr(app, "participant", False):
                timeout = max(0, min(0.25, op["deadline"] - monotonic()))
                _, control = self.confirm_observation_access(app, timeout=timeout)
                require(control, "CONTROL_REQUIRED", "Shared control was revoked before dispatch.")
                require(monotonic() < op["deadline"], "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
            if not dispatch_fenced and (sending or not defer_record):
                store.mark_operation_dispatch(op["operation_id"], deadline=op["deadline"])
                dispatch_fenced = True
                require(monotonic() < op["deadline"], "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
            if defer_record:
                return record_dispatch
            record_dispatch()

        try:
            target = {}
            window = args.get("w")
            if ((type(window) is int and 0 <= window < 2**64)
                    or (isinstance(window, str) and re.fullmatch(r"[0-9]{1,20}:[0-9]{1,20}", window))):
                # The native handler validates window membership before dispatch.
                target["requested_window"] = window
            if name == "mss_save_document":
                target |= {"object_kind": "document", "object_id": args["document_id"],
                           "expected_revision": args["expected_revision"]}
            op = store.enqueue(app.app_id, name, args.get("queue_timeout_ms", 10000), deadline=deadline, target=target)
            options = {"if_frame_sequence": args["if_frame_sequence"]} if "if_frame_sequence" in args else {}
            op = store.wait_turn(op["operation_id"], admission=op,
                                 stop_requested=lambda: getattr(self, "stopping", False), **options)
            if op["state"] != "RUNNING":
                return queued_refusal(op)
            self.forget_settled_recovery(app, op)
            try:
                self.permission(app.app_id, control=name != "mss_close_app",
                                owner=name in OWNER_ONLY_MUTATIONS, deadline=op["deadline"])
                require(not getattr(self, "stopping", False) or name == "mss_close_app",
                        "CONNECTION_CLOSING", "The connection closed before dispatch.")
                with ExitStack() as guards:
                    if name in {"mss_close_app", "mss_activate_build", "mss_ui_snap"}:
                        closing_app = name == "mss_close_app"
                        shutdown = None if closing_app else getattr(self, "shutdown_event", None)
                        guards.enter_context(lock_while_open(app.read_lock, shutdown, deadline=op["deadline"]))
                        if not closing_app:
                            self.require_connection_open()
                    if name == "mss_close_app":
                        self.ensure_new_close(app)
                    if controls_dispatch:
                        result = dispatch(op["deadline"], begin_dispatch)
                    else:
                        begin_dispatch()
                        result = dispatch()
            except (ToolFailure, SharedError) as error:
                result = result_json({"code": error.code, "message": str(error)}, error=True)
            except sqlite3.Error:
                raise
            except Exception as error:
                if not dispatched:
                    if not controls_dispatch:
                        raise
                    if isinstance(error, BuildError):
                        result = result_json({"code": error.code, "message": str(error)}, error=True)
                    else:
                        diagnostic = f"[mss] Pre-dispatch verification failed: {type(error).__name__}"
                        result = result_json({"code": "MSS_ERROR", "message": "Pre-dispatch verification failed."}, error=True)
                else:
                    diagnostic = f"[mss] Dispatch outcome unresolved: {type(error).__name__}"
                    result = result_json({"code": "OUTCOME_UNKNOWN", "effect": "OUTCOME_UNKNOWN",
                                          "message": "The dispatch result is unavailable. The operation was not replayed."},
                                         error=True)
            details = result.get("structuredContent", {})
            state, effect = "DISPATCHED", "NOT_VERIFIED"
            if result.get("isError"):
                state = "OUTCOME_UNKNOWN" if details.get("code") == "OUTCOME_UNKNOWN" else "FAILED"
                if state == "OUTCOME_UNKNOWN" and details.get("effect") == "OUTCOME_UNKNOWN":
                    effect = "OUTCOME_UNKNOWN"
                elif name == "mss_save_document" and details.get("effect") == "NOT_APPLIED":
                    effect = "NOT_APPLIED"
                elif not dispatched:
                    if name == "mss_activate_build" or details.get("code") in {"DEADLINE_EXPIRED", "CLEANUP_PENDING"}:
                        effect = "NOT_APPLIED"
                    elif controls_dispatch:
                        effect = preflight_effect
            elif ((name in {"mss_resize", "mss_save_document"} and details.get("effect") == "VERIFIED")
                  or (name == "mss_close_app" and details.get("state") in TERMINAL_LIFECYCLE)
                  or name == "mss_activate_build"):
                state, effect = "APPLIED", "VERIFIED"
            completion = (state, details.get("code"), effect)
            observation = None
            if name == "mss_save_document" and dispatched:
                # write_document accepts only replies from the admitted Writer peer and confirms
                # the exact returned document/revision and file bytes before returning SAVED.
                if state == "APPLIED" and details.get("code") == "SAVED":
                    observation = {
                        "application": {"status": "COMPLETED", "code": "SAVED",
                                        "source": "ADMITTED_APP_REPLY", "revision": details["revision"]},
                        "verification": {"status": "NOT_VERIFIED", "evidence": [
                            {"id": op["operation_id"] + ":file", "kind": "FILE_SHA256",
                             "source": "MSS_FILE_READBACK", "sha256": details["sha256"],
                             "size_bytes": details["size_bytes"]},
                        ]},
                    }
                elif effect == "NOT_APPLIED":
                    observation = {"application": {"status": "REFUSED_BEFORE_WRITE",
                                                   "code": details["code"], "source": "ADMITTED_APP_REPLY"}}
            budget = 0 if not dispatched and completion == ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED") else 5
            op = store.finish(op["operation_id"], *completion, timeout=budget,
                              dispatched=dispatched, application=observation)
        except OperationAlreadyUnknown as error:
            receipt = error.receipt
            return result_json({"code": "OUTCOME_UNKNOWN", "effect": "OUTCOME_UNKNOWN",
                                "message": "The operation has an unresolved result in the journal.",
                                "operation_id": receipt["operation_id"], "operation_sequence": receipt["sequence"],
                                "operation_state": receipt["state"], "operation_code": receipt["code"]}, error=True)
        except AdmissionFailure as error:
            if name == "mss_close_app" and error.reconciliation_failed:
                with self.operation_recovery_lock:
                    # A concurrent worker could have claimed a later ticket while readback was pending.
                    if error.attempted_sequence >= getattr(app, "last_claimed_sequence", 0):
                        self.pending_close_admissions[error.operation_id] = (app.app_id, error.attempted_sequence)
            receipt = error.receipt
            code = "COORDINATION_UNAVAILABLE"
            if receipt is not None and receipt["code"] == "DEADLINE_EXPIRED":
                code = "DEADLINE_EXPIRED"
            details = {"code": code, "message": str(error), "effect": "NOT_DISPATCHED",
                       "operation_id": error.operation_id,
                       "operation_state": receipt["state"] if receipt is not None else "NOT_VERIFIED"}
            if receipt is not None:
                details["operation_sequence"] = receipt["sequence"]
            return result_json(details, error=True)
        except SharedError as error:
            if op is None and error.code == "DEADLINE_EXPIRED":
                return expired_before_queue()
            raise
        except sqlite3.Error:
            recovered = None
            if op is not None:
                expected = (op["app_id"], op["tool"], op["sequence"], op["connection_id"])
                deadline_refused = completion == ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED")
                try:
                    recovered = store.recover_operation(
                        op["operation_id"], dispatched=dispatched, deadline_refused=deadline_refused, expected=expected)
                except (sqlite3.Error, SharedError):
                    # Retain the worker's dispatch observation for orderly teardown.
                    with self.operation_recovery_lock:
                        self.pending_operation_recovery[op["operation_id"]] = (expected, dispatched, deadline_refused)
            if (not dispatched and "if_frame_sequence" in args and recovered is not None
                    and (recovered["state"], recovered["code"], recovered["started_at"]) == ("CANCELLED", "STALE_FRAME", None)):
                return queued_refusal(recovered)
            if (recovered is None or completion is None or
                    (recovered["state"], recovered["code"], recovered["effect"]) != completion):
                code = "OUTCOME_UNKNOWN" if dispatched else "COORDINATION_UNAVAILABLE"
                message = ("Coordination failed after dispatch. The operation was not replayed."
                           if dispatched else "Coordination failed before dispatch.")
                if not dispatched and recovered and recovered["code"] == "DEADLINE_EXPIRED":
                    code, message = "DEADLINE_EXPIRED", "The queue deadline passed before dispatch."
                receipt = {} if op is None else {
                    "operation_id": op["operation_id"], "operation_sequence": op["sequence"],
                    "operation_state": recovered["state"] if recovered is not None else "NOT_VERIFIED",
                }
                return result_json({"code": code, "message": message,
                                    "effect": "OUTCOME_UNKNOWN" if dispatched else "NOT_DISPATCHED",
                                    **receipt}, error=True)
            op = recovered
        if diagnostic is not None:
            report_diagnostic(diagnostic)
        journal = {"operation_id": op["operation_id"], "operation_state": op["state"],
                   "operation_sequence": op["sequence"], "effect": op["effect"]}
        if name == "mss_ui_snap" and not result.get("isError"):
            return result | {"structuredContent": details | journal}
        try:
            data = native_json(result) if not result.get("isError") else details
        except ToolFailure:
            data = {"effect": "NOT_VERIFIED"}
        return result_json(data | journal, error=bool(result.get("isError")))

    @staticmethod
    def ensure_new_close(app):
        require(app.state not in TERMINAL_LIFECYCLE, "CLEANUP_PENDING",
                "The process exit is known. Use mss_recheck_cleanup to confirm its shared record.")
        require(not app.cleanup_started, "CLEANUP_PENDING",
                "Cleanup was already requested. Use mss_recheck_cleanup to check its result.")

    def write_build_registry(self, change, *args, before_stage=None):
        replacement_started = False

        def before_replace():
            nonlocal replacement_started
            self.require_connection_open()
            replacement_started = True

        try:
            options = {} if before_stage is None else {"before_stage": before_stage}
            return result_json(change(*args, before_replace=before_replace, **options))
        except Exception as error:
            if not replacement_started:
                raise
            report_diagnostic(f"[mss] Build registry replacement outcome unresolved: {type(error).__name__}.")
            return result_json({"code": "OUTCOME_UNKNOWN", "effect": "OUTCOME_UNKNOWN",
                                "message": "The build registry update was not replayed. Read mss_list_builds before deciding again."},
                               error=True)

    def run_sequence(self, args, deadline):
        app_id, window = args["app_id"], args["w"]
        app = self.get_app(app_id)
        require(not app.participant, "OWNER_REQUIRED", "Only the owning connection may run a sequence.")
        require(app.requested_build is None, "UNSUPPORTED", "Use individual tools for candidate build verification.")
        steps = []
        root = None

        def call(name, options, edge=None, *, cutoff=deadline):
            require(monotonic() < cutoff, "DEADLINE_EXPIRED", "The sequence observation or action budget has expired.")
            require(self.get_app(app_id) is app, "IDENTITY_UNVERIFIED", "The sequence app context changed.")
            self.permission(app_id, owner=True, deadline=cutoff)
            reply = self.run_tool(name, options | {"app_id": app_id}, sequence_deadline=cutoff)
            body = reply.get("structuredContent", {})
            if edge is not None:
                edge.update({key: body[key] for key in (
                    "operation_id", "operation_state", "operation_sequence", "effect", "action_dispatched",
                ) if key in body})
            if reply.get("isError"):
                raise ToolFailure(body.get("code", "REMOTE_ERROR"), "An MSS sequence operation was refused.")
            return reply

        def nodes(cutoff=deadline):
            nonlocal root
            reply = call("mss_ui_tree", {"w": window, "json": True}, cutoff=cutoff)
            rows = [row for row in native_json(reply)["trees"] if row.get("window") == window]
            require(len(rows) == 1 and isinstance(rows[0].get("root"), str) and rows[0]["root"],
                    "UNKNOWN_WINDOW", "The sequence window was not uniquely observed.")
            if root is None:
                root = rows[0]["root"]
            require(rows[0]["root"] == root, "UNKNOWN_WINDOW", "The sequence window root changed.")
            return rows[0]["nodes"]

        def matches(rows, selector):
            key, expected = next(iter(selector.items()))
            return [node for node in rows if node.get(key) == expected]

        def observe(rows, condition):
            hits = matches(rows, condition["target"])
            if "value" in condition:
                verified = len(hits) == 1 and hits[0].get("value") == condition["value"]
            else:
                verified = len(hits) == condition["count"]
            return {"matched_count": len(hits), "verified": verified}

        for index, plan in enumerate(args["steps"], start=1):
            action = plan["action"]
            step = {"step": index, "action": action}
            steps.append(step)
            stage = "observe"
            try:
                wait_seconds = plan.get("wait_ms", 1000) / 1000
                until = min(deadline, monotonic() + wait_seconds) if action == "expect" else deadline
                before = nodes(until)
                observed = observe(before, plan["verify"])
                if action != "expect":
                    require(not observed["verified"], "PRECONDITION_ALREADY_MET",
                            "A mutation requires an independently observable transition.")
                    targets = matches(before, plan["target"])
                    require(len(targets) == 1, "TARGET_NOT_UNIQUE", "The action selector must match exactly one node.")
                    selected = targets[0]
                    require(isinstance(selected.get("actions"), str) and action in selected["actions"].split(","),
                            "UNSUPPORTED", "The selected node does not advertise the exact action.")
                    send = {"w": window, "node": selected["id"], "action": action,
                            "if_user_seq": args["if_user_seq"], "json": True, "queue_timeout_ms": 30000}
                    if action == "set_value":
                        send["v"] = plan["value"]
                    stage = "dispatch"
                    dispatch = step["dispatch"] = {}
                    call("mss_ui_act", send, edge=dispatch)
                    require(dispatch.get("operation_id") and dispatch.get("operation_state") in {"DISPATCHED", "APPLIED"},
                            "OUTCOME_UNKNOWN", "The sequence action lacks its exact operation receipt.")
                    stage = "verify"
                    until = min(deadline, monotonic() + wait_seconds)
                    observed = observe(nodes(until), plan["verify"])
                while not observed["verified"] and monotonic() < until:
                    self.require_connection_open()
                    sleep(max(0, min(.05, until - monotonic())))
                    if monotonic() >= until:
                        break
                    try:
                        observed = observe(nodes(until), plan["verify"])
                    except (ToolFailure, SharedError) as error:
                        if error.code != "DEADLINE_EXPIRED" or monotonic() < until:
                            raise
                        break
                step["postcondition"] = observed
                require(monotonic() < deadline, "DEADLINE_EXPIRED", "The sequence budget expired during verification.")
                require(observed["verified"], "POSTCONDITION_NOT_MET", "Independent readback did not meet the condition.")
                step["status"] = "VERIFIED"
            except (ToolFailure, SharedError) as error:
                step.update(status="FAILED", stage=stage, code=error.code)
                return result_json({"app_id": app_id, "w": window, "code": error.code, "steps": steps}, error=True)
            except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error) as error:
                # A transport or receipt exception at the dispatch boundary is never replayed.
                code = "OUTCOME_UNKNOWN" if stage == "dispatch" else "OBSERVATION_UNAVAILABLE"
                report_diagnostic(f"[mss] Sequence step failed: {type(error).__name__}.")
                step.update(status="FAILED", stage=stage, code=code)
                return result_json({"app_id": app_id, "w": window, "code": code, "steps": steps}, error=True)
        return result_json({"app_id": app_id, "w": window, "status": "VERIFIED", "steps": steps})

    def run_tool(self, name, args, *, admitted_at=None, sequence_deadline=None):
        started = monotonic() if admitted_at is None else admitted_at
        validate(name, args)
        require(not getattr(self, "stopping", False) or name == "mss_close_app",
                "CONNECTION_CLOSING", "This connection is closing.")
        deadline = started + args.get("queue_timeout_ms", 10000) / 1000 if name in MUTATIONS else None
        if sequence_deadline is not None:
            deadline = sequence_deadline if deadline is None else min(deadline, sequence_deadline)
            require(monotonic() < deadline, "DEADLINE_EXPIRED", "The sequence budget has expired.")
        if name == "mss_run_sequence":
            return self.run_sequence(args, started + args.get("timeout_ms", 10000) / 1000)
        if name == "mss_server_info":
            return result_json(json.loads(json.dumps(self.runtime_info)) | {
                "mcp_protocol_version": self.mcp_protocol_version,
                "mcp_supported_protocol_versions": list(VERSIONS),
                "mcp_server_version": "1.0.0",
                "direct_peer_logs": self.direct_peer_logs.info(),
            })
        if name == "mss_recheck_cleanup":
            record = self.recheck_cleanup(args["app_id"])
            if record["state"] in TERMINAL_LIFECYCLE and "cleanup_publication" not in record:
                record = record | {"cleanup_publication": "VERIFIED"}
            return result_json(record)
        if name == "mss_list_instances":
            fields = ("app_id", "profile", "state", "pid", "app_birth_utc", "app_sha256", "build_id",
                      "windows_session_id", "owner_connection_id", "share_mode", "launch_mode")
            rows = self.store().list_instances(shared_ready_only=args.get("shared_ready_only", False), fields=fields)
            for row in rows:
                if row["launch_mode"] is None:
                    row["launch_mode"] = "hidden"
            return result_json({"connection_id": self.root.name, "instances": rows})
        if name == "mss_attach_app":
            with lock_while_open(self.apps_lock, getattr(self, "shutdown_event", None)):
                return self.attach(args["app_id"])
        if name == "mss_detach_app":
            return self.detach(args["app_id"])
        if name in {"mss_share_app", "mss_app_participants", "mss_operations_list", "mss_operation_status", "mss_cancel_operation"}:
            store = self.store()
            if name == "mss_share_app":
                app = self.get_app(args["app_id"])
                with lock_while_open(app.read_lock, getattr(self, "shutdown_event", None)):
                    self.require_connection_open()
                    change_attempted = False

                    def record_change_attempt():
                        nonlocal change_attempted
                        change_attempted = True
                        # Evidence from the previous sharing state cannot authorize promotion.
                        app.clear_build_evidence()

                    try:
                        row = store.share(args["app_id"], args["mode"], before_change=self.require_connection_open,
                                          record_change_attempt=record_change_attempt)
                    except sqlite3.Error:
                        if not change_attempted:
                            raise
                        return result_json({"code": "OUTCOME_UNKNOWN", "effect": "NOT_VERIFIED",
                                            "message": "The sharing change could not be confirmed."}, error=True)
                return result_json({key: row[key] for key in ("app_id", "share_mode", "owner_connection_id")})
            app_id = args["app_id"]
            app = self.apps.get(app_id)
            # A stored participant row alone does not grant this connection local attachment access.
            owner = app is None or app.state in {"STARTING", "DETACHING"}
            if name == "mss_app_participants":
                return result_json(store.participants(app_id, owner=owner, limit=args.get("limit"),
                                                      after_connection_id=args.get("after_connection_id")))
            if name == "mss_operations_list":
                receipts = store.operations(app_id, owner=owner, timeout=OPERATION_CONTROL_SQLITE_TIMEOUT,
                                            include_binding=args.get("include_binding", False))
                for receipt in receipts:
                    self.forget_observed_recovery(receipt, store.connection_id)
                return result_json({"operations": receipts})
            operation_id = args["operation_id"]
            if name == "mss_cancel_operation":
                require(not getattr(app, "startup_failed", False), "CLEANUP_PENDING",
                        "Recheck the failed launch before using its shared record.")
                try:
                    receipt = store.cancel(app_id, operation_id, owner=owner,
                                           timeout=OPERATION_CONTROL_SQLITE_TIMEOUT)
                except CancellationFailure:
                    return result_json({"code": "COORDINATION_UNAVAILABLE", "operation_id": operation_id,
                                        "operation_state": "NOT_VERIFIED",
                                        "message": "The cancellation receipt could not be confirmed."}, error=True)
            else:
                receipt = store.operation(app_id, operation_id, owner=owner,
                                          timeout=OPERATION_CONTROL_SQLITE_TIMEOUT,
                                          include_binding=args.get("include_binding", False))
            self.forget_observed_recovery(receipt, store.connection_id)
            return result_json(receipt)
        if name == "mss_document_state":
            return self.document_state(args)
        if name == "mss_save_document":
            return self.save_document(args, deadline=deadline)
        if name == "mss_list_save_folders":
            return self.list_save_folders()
        if name == "mss_list_saved_files":
            return self.list_saved_files(args)
        if name == "mss_transfer_fragment":
            return self.transfer_fragment(args, deadline=deadline)
        if name == "mss_list_apps":
            return result_json({"apps": self.catalog.apps()})
        if name == "mss_list_builds":
            return result_json(self.catalog.build_registry(args["profile"]).list())
        if name == "mss_register_build":
            registry = self.catalog.build_registry(args["profile"])
            def admit_write(directory, size):
                self.require_connection_open()
                refusal = self.storage_refusal(directory, write_bytes=size)
                self.require_connection_open()
                if refusal is not None:
                    details = refusal["structuredContent"]
                    raise StorageAdmissionFailure(details["code"], details["message"])

            return self.write_build_registry(registry.register, args["exe_path"], args["sha256"],
                                             args.get("git_sha"), before_stage=admit_write)
        if name == "mss_activate_build":
            statement = args["verification"].strip()
            require(0 < len(statement) <= 512, "INVALID_ARGUMENT", "Describe the verification in 1–512 characters.")
            registry = self.catalog.build_registry(args["profile"])
            app = self.get_app(args["app_id"])
            self.permission(app.app_id, control=True, owner=True, deadline=deadline)
            def activate_owned(deadline, begin_dispatch):
                def remaining():
                    budget = deadline - monotonic()
                    require(budget > 0, "DEADLINE_EXPIRED", "The queue deadline passed before build activation.")
                    return min(5, budget)

                def admit_write(directory, size):
                    begin_dispatch(defer_record=True)
                    if not getattr(self, "minimum_free_bytes", 0):
                        return
                    refusal = self.storage_refusal(directory, write_bytes=size)
                    begin_dispatch(defer_record=True)
                    if refusal is not None:
                        details = refusal["structuredContent"]
                        raise StorageAdmissionFailure(details["code"], details["message"])

                require(self.shared.app(app.app_id, timeout=remaining())["share_mode"] == "private",
                        "VERIFICATION_REQUIRED", "Revoke sharing and reverify the candidate before activation.")
                revision, running = self.build_revision(app.app_id, timeout=remaining())
                require(not running and app.build_postcondition is not None
                        and app.build_postcondition.get("operation_sequence") == revision,
                        "VERIFICATION_REQUIRED", "Candidate verification is stale after a shared or concurrent mutation.")
                try:
                    with ExitStack() as pins:
                        remaining()
                        evidence, publish = app.activation_evidence(
                            args["profile"], args["build_id"], statement, pins,
                            deadline=deadline, before_read=self.require_connection_open, before_publish=admit_write,
                        )
                        remaining()

                        def publish_then_dispatch():
                            # The registry has checked expected_active and staged its replacement.
                            begin_dispatch(defer_record=True)
                            publish()
                            begin_dispatch()

                        selected = registry.activate(args["build_id"], args["expected_active"], evidence,
                                                     deadline=deadline, check_open=self.require_connection_open,
                                                     before_stage=admit_write, before_replace=publish_then_dispatch)
                        return result_json(selected)
                finally:
                    app.clear_build_evidence()
            return self.queued(app, name, args, activate_owned, deadline=deadline, controls_dispatch=True)
        if name == "mss_rollback_build":
            registry = self.catalog.build_registry(args["profile"])
            return self.write_build_registry(registry.rollback, args["expected_active"])
        if name == "mss_find_app":
            app_id = args.get("app_id")
            closed = getattr(self, "closed_apps", {})
            if app_id is not None:
                completed = closed.get(app_id)
                if completed is not None:
                    return result_json({"apps": [completed]})
                try:
                    candidates = [self.get_app(app_id, allow_failed_launch=True)]
                except ToolFailure as error:
                    # Cleanup publishes locally before removing the active entry.
                    completed = closed.get(app_id)
                    if error.code != "UNKNOWN_APP" or completed is None:
                        raise
                    return result_json({"apps": [completed]})
            else:
                candidates = list(self.apps.values())
            records = {}
            for app in candidates:
                if app.state == "DETACHING":
                    continue
                if "profile" in args and args["profile"] != app.profile:
                    continue
                if getattr(app, "startup_failed", False):
                    record = app.record()
                    if app.launch_publication_uncertain:
                        record["cleanup_publication"] = "NOT_VERIFIED"
                    records[app.app_id] = record
                    continue
                row = None
                if getattr(self, "shared", None) is not None:
                    try:
                        row = self.shared.app(app.app_id, require_access=True)
                    except SharedError as error:
                        if app.participant and error.code in {"NOT_ATTACHED", "UNKNOWN_APP"} and "app_id" not in args:
                            continue
                        if app.participant or error.code != "UNKNOWN_APP":
                            raise
                        # A failed owned launch may be known locally but never published.
                record = app.record()
                if row is not None:
                    record["state"] = row["state"]
                records[app.app_id] = record
            if app_id is None:
                for key, record in closed.copy().items():
                    if "profile" not in args or args["profile"] == record.get("profile"):
                        records[key] = record
            else:
                completed = closed.get(app_id)
                if completed is not None:
                    return result_json({"apps": [completed]})
            return result_json({"apps": list(records.values())})
        if name == "mss_launch_app":
            self.require_settled_registration()
            require(args["profile"] in {item["profile"] for item in self.catalog.apps()},
                    "UNKNOWN_PROFILE", "Choose an admitted profile from mss_list_apps.")
            launch_mode = args.get("launch_mode", "hidden")
            if launch_mode == "visible":
                entry = self.catalog.entries[args["profile"]]
                require(entry["kind"] == "native"
                        and self.catalog.native_template(entry).get("visible_native_supported") is True,
                        "UNSUPPORTED_LAUNCH_MODE", "Visible launch requires an explicitly admitted native profile.")
            self.require_app_capacity()
            app_id = "app_" + uuid4().hex
            require(app_id not in self.apps and self.cached_cleanup(app_id) is None,
                    "APP_EXISTS", "An existing App ID cannot be reused.")
            if (refusal := self.storage_refusal(write_bytes=LAUNCH_LOG_HEADROOM_BYTES)) is not None:
                return refusal
            build_id = args.get("build_id")
            if build_id is not None:
                self.catalog.preflight_explicit_build(args["profile"], build_id)
            launch_quota = self.reserve_storage_quota(LAUNCH_LOG_HEADROOM_BYTES + STDERR_RECEIPT_ALLOWANCE_BYTES)
            try:
                self.require_connection_open()
                directory = self.launch_directory(app_id)
            except BaseException:
                release_quota(launch_quota)
                raise
            app = App(args["profile"], app_id, directory, build_id,
                      launch_mode=launch_mode, shutdown_event=getattr(self, "shutdown_event", None),
                      check_capture_storage=self.check_capture_storage, reserve_direct_log=self.reserve_direct_log,
                      can_retain_direct_log=self.can_retain_direct_log,
                      reserve_storage_quota=self.reserve_storage_quota)
            try:
                app.launch_quota = launch_quota
                app.start(self.catalog, check_connection=self.require_connection_open)
                self.require_connection_open()
                self.publish(app)
            except Exception as error:
                app.startup_failed = True
                try:
                    record = app.close()
                    self.finalize_owned_cleanup(app, record)
                except (ToolFailure, SharedError, OSError, sqlite3.Error):
                    self.apps[app_id] = app
                evidence = {"cleanup_publication": "NOT_VERIFIED"} if app.launch_publication_uncertain else {}
                try:
                    if app.directory.is_dir():
                        write_cleanup_observation(app.directory / "launch-failure.json", app.record() | {
                            "error_type": type(error).__name__, "error_code": getattr(error, "code", None),
                        })
                except OSError:
                    evidence["launch_failure_evidence"] = "NOT_WRITTEN"
                    report_diagnostic("[mss] Unable to save launch failure evidence.")
                if isinstance(error, BuildError):
                    if app.state != "CLEANUP_PENDING" and not evidence:
                        raise
                    return result_json({"code": error.code, "message": str(error),
                                        **app.record(), **evidence}, error=True)
                return result_json({"code": "LAUNCH_FAILED", "message": "Launch did not qualify; no GUI action was retried.",
                                    **app.record(), **evidence}, error=True)
            self.apps[app_id] = app
            return result_json(app.record() | app.human_view_capabilities(can_control=True))
        completed = getattr(self, "closed_apps", {}).get(args["app_id"])
        if completed and name in {"mss_close_app", "mss_status"}:
            return result_json(completed | {"already_closed": True, "w": []})
        app = self.get_app(args["app_id"])
        sole_owner = name == "mss_close_app" or name in OWNER_SNAPSHOT_TOOLS
        self.permission(app.app_id, control=name in MUTATIONS and not sole_owner, owner=sole_owner, deadline=deadline)
        if name == "mss_close_app":
            self.ensure_new_close(app)
        if deadline is not None and monotonic() >= deadline:
            return expired_before_queue()
        if name in OWNER_SNAPSHOT_TOOLS:
            require(not app.participant, "OWNER_REQUIRED", "Only the owning connection can use named snapshots.")
        if name == "mss_ui_snap":
            app.ensure_ready()
        options = {} if deadline is None else {"timeout": max(0, min(5, deadline - monotonic()))}
        row = (self.shared.app(app.app_id, require_access=True, **options) if app.participant
               else self.shared.app(app.app_id, **options))
        if row["state"] == "CLOSED":
            if name == "mss_status":
                return result_json(app.record() | {"state": "CLOSED", "w": []})
            raise ToolFailure("CLOSED", "The owner closed this application.")
        if name == "mss_close_app":
            def close_owned():
                closed = app.close()
                self.shared.update_state(app.app_id, "CLOSED" if closed["state"] == "FAILED_CLOSED" else closed["state"])
                return result_json(closed)
            result = self.queued(app, name, args, close_owned, deadline=deadline)
            if not result.get("isError"):
                closed = result["structuredContent"]
                if closed["state"] == "FAILED_CLOSED":
                    self.closed_apps[app.app_id] = app.record()
                else:
                    # Retain recent, published graceful exits for owner recheck only.
                    self.recent_graceful_closes.append(app.record())
                self.apps.pop(app.app_id, None)
            return result
        if name in {"mss_grab", "mss_resize"} and not args.get("preview"):
            if (refusal := self.storage_refusal()) is not None:
                return refusal
        router_fields = {"app_id", "queue_timeout_ms", "frame_binding", "if_frame_sequence"}
        native_args = {key: value for key, value in args.items() if key not in router_fields}
        candidate = app.requested_build is not None and not app.participant
        if name in MUTATIONS:
            if candidate and name != "mss_ui_snap":
                return self.queued(
                    app, name, args,
                    lambda ticket_deadline, begin_dispatch: self.build_action(
                        app, name, native_args, ticket_deadline, begin_dispatch),
                    deadline=deadline, controls_dispatch=True,
                )
            def call_with_deadline(deadline, begin_dispatch):
                require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline passed before dispatch.")
                if name == "mss_ui_snap":
                    return app.read_call(name, native_args, before_dispatch=begin_dispatch,
                                         before_read=self.require_connection_open, dispatch_deadline=deadline)
                if name == "mss_resize" and app.participant:
                    return app.call(name, native_args, before_dispatch=begin_dispatch, dispatch_deadline=deadline,
                                    before_capture_publish=lambda: self.confirm_observation_access(app)[1])
                options = {} if sequence_deadline is None else {"reply_deadline": sequence_deadline}
                return app.call(name, native_args, before_dispatch=begin_dispatch, dispatch_deadline=deadline, **options)

            # Keep the established receipt labels for ordinary input refusals.
            effect = "NOT_APPLIED" if name in {"mss_resize", "mss_ui_snap"} else "NOT_VERIFIED"
            return self.queued(app, name, args, call_with_deadline, deadline=deadline,
                               controls_dispatch=True, preflight_effect=effect)
        frame_sequence = self.shared.frame_sequence(app.app_id) if args.get("frame_binding") else None
        observed_state = None
        if candidate and name in {"mss_ui_find", "mss_ui_wait", "mss_ui_tree", "mss_grab"}:
            result = self.build_read(app, name, native_args)
        elif app.participant:
            def confirm_observation_access(*, allow_closed=False):
                return self.confirm_observation_access(app, allow_closed=allow_closed)

            try:
                result = app.read_call(
                    name, native_args, before_read=confirm_observation_access,
                    before_dispatch=confirm_observation_access,
                    before_capture_publish=(lambda: confirm_observation_access()[1]) if name == "mss_grab" else None,
                )
                if name != "mss_grab" or result.get("isError"):
                    observed_state, _ = confirm_observation_access()
            except SharedError as error:
                if name != "mss_status" or error.code != "CLOSED":
                    raise
                state, _ = confirm_observation_access(allow_closed=True)
                require(state == "CLOSED", "IDENTITY_UNVERIFIED", "The observed terminal app state changed.")
                return result_json(app.record() | {"state": "CLOSED", "w": []})
        else:
            options = {} if sequence_deadline is None else {"dispatch_deadline": deadline}
            result = app.read_call(name, native_args, before_read=self.require_connection_open, **options)
        if (frame_sequence is not None and not result.get("isError")
                and self.shared.frame_sequence(app.app_id) == frame_sequence):
            return result_json(result["structuredContent"] | {"frame_sequence": frame_sequence})
        if name == "mss_status" and not result.get("isError"):
            if observed_state is None:
                observed_state = self.shared.app(app.app_id)["state"]
            return result_json(native_json(result) | {"state": observed_state, "app_id": app.app_id,
                                                     "launch_mode": app.launch_mode,
                                                     "windows_session_id": app.os_identity["windows_session"]})
        return result

    def handle(self, message, *, admitted_at=None):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if "id" not in message:
            return None
        response = {"jsonrpc": "2.0", "id": message["id"]}
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(params, dict):
            return response | {"error": {"code": -32602, "message": "Invalid params"}}
        if method == "initialize":
            version = params.get("protocolVersion")
            self.mcp_protocol_version = version if version in VERSIONS else VERSIONS[0]
            self.initialized = True
            return response | {"result": {
                "protocolVersion": self.mcp_protocol_version,
                "serverInfo": {"name": "mss", "version": "1.0.0"},
                "capabilities": {"tools": {}, "experimental": {
                    "mss.retained_grab_metadata_only": {}, "mss.frame_sequence": {},
                }},
            }}
        if method == "ping":
            return response | {"result": {}}
        if self.initialized and method == "tools/list":
            return response | {"result": {"tools": TOOLS}}
        if self.initialized and method == "tools/call":
            try:
                timing = {} if admitted_at is None else {"admitted_at": admitted_at}
                outcome = self.run_tool(params.get("name"), params.get("arguments", {}), **timing)
            except StorageAdmissionFailure as error:
                outcome = result_json({"code": error.code, "message": str(error),
                                       "effect": "NOT_DISPATCHED"}, error=True)
            except (ToolFailure, BuildError, SharedError) as error:
                outcome = result_json({"code": error.code, "message": str(error)}, error=True)
            except sqlite3.Error:
                fields = {"code": "COORDINATION_UNAVAILABLE",
                          "message": "The MSS coordination store is unavailable."}
                name = params.get("name")
                if isinstance(name, str) and name in MUTATIONS:
                    # queued() classifies faults from the dispatch boundary onward.
                    fields["effect"] = "NOT_DISPATCHED"
                outcome = result_json(fields, error=True)
            except (OSError, KeyError, ValueError, TypeError, RuntimeError) as error:
                report_diagnostic(f"[mss] Request failed: {type(error).__name__}")
                outcome = result_json({"code": "MSS_ERROR", "message": "Request failed. See local evidence."}, error=True)
            return response | {"result": outcome}
        return response | {"error": {"code": -32601, "message": "Method unavailable"}}

    def reconcile_operation_receipts(self):
        # The request executor has joined before connection teardown.
        pending = getattr(self, "pending_operation_recovery", {})
        admissions = getattr(self, "pending_close_admissions", {})
        deadline = monotonic() + 0.25
        for operation_id in (*pending, *admissions):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                if operation_id in pending:
                    expected, dispatched, deadline_refused = pending[operation_id]
                    self.shared.recover_operation(operation_id, dispatched=dispatched, deadline_refused=deadline_refused,
                                                  expected=expected, timeout=remaining)
                    del pending[operation_id]
                else:
                    app_id, _ = admissions[operation_id]
                    self.shared.reconcile_close_admission(operation_id, app_id, timeout=remaining)
                    del admissions[operation_id]
            except (sqlite3.IntegrityError, SharedError, TypeError, ValueError):
                # Leave a rejected receipt pending while reconciling independent ones.
                continue
            except sqlite3.Error:
                break
        if pending or admissions:
            report_diagnostic("[mss] Unable to reconcile all operation receipts during shutdown.")
        return not (pending or admissions)

    def close_app_for_shutdown(self, app):
        try:
            if app.participant:
                self.detach(app.app_id)
                return True
            if app.cleanup_started:
                return self.recheck_cleanup(app.app_id, during_shutdown=True)["state"] in TERMINAL_LIFECYCLE
            outcome = self.run_tool("mss_close_app", {"app_id": app.app_id, "queue_timeout_ms": 30000})
            return not outcome.get("isError")
        except Exception as error:
            report_diagnostic(f"[mss] Cleanup unresolved for {app.app_id} ({type(error).__name__}).")
            return False

    def close_pending_memberships(self, app_ids):
        ok = True
        for app_id in app_ids:
            try:
                self.detach(app_id)
            except (ToolFailure, SharedError, sqlite3.Error, OSError, RuntimeError):
                ok = False
                report_diagnostic("[mss] Attachment membership release is unresolved during shutdown.")
        return ok

    def close_app_contexts(self):
        # Request workers have joined. Admission retains a context in only one of these sets.
        tasks = [(app.app_id, self.close_app_for_shutdown, app) for app in self.apps.values()]
        pending = tuple(getattr(self, "pending_memberships", ()))
        if pending:
            # Pending-only detach already serializes on apps_lock.
            tasks.append(("pending attachment memberships", self.close_pending_memberships, pending))
        if not tasks:
            return True
        if len(tasks) == 1:
            _, cleanup, context = tasks[0]
            return cleanup(context)

        ok = True
        with ThreadPoolExecutor(max_workers=min(len(tasks), MAX_APPS), thread_name_prefix="mss-app-close") as executor:
            jobs = []
            for label, cleanup, context in tasks:
                try:
                    jobs.append(executor.submit(cleanup, context))
                except (OSError, RuntimeError):
                    # A submit error can follow queueing. Preserve the unresolved result.
                    report_diagnostic(f"[mss] Cleanup submission unconfirmed for {label}.")
                    ok = False
            for job in jobs:
                ok &= job.result()
        return ok

    def close(self):
        ok = not getattr(self, "coordination_shutdown_failed", False)
        ok &= self.reconcile_operation_receipts()
        ok &= self.close_app_contexts()
        if self.shared is not None:
            try:
                self.shared.retire_connection()
                retired = True
            except SharedError:
                retired = False
            except sqlite3.Error:
                try:
                    retired = (local_path(self.shared.path) == self.shared.path
                               and self.shared.retirement_confirmed(timeout=OPERATION_CONTROL_SQLITE_TIMEOUT))
                except (OSError, ValueError, sqlite3.Error):
                    retired = False
            if not retired:
                ok = False
                report_diagnostic("[mss] Connection retirement is unconfirmed.")
        elif (pending := getattr(self, "pending_store_registration", None)) is not None:
            try:
                require(local_path(pending.path) == pending.path, "IDENTITY_UNVERIFIED",
                        "The coordination database location changed.")
                pending.retire_unconfirmed_registration()
            except (ToolFailure, SharedError, OSError, ValueError, sqlite3.Error):
                ok = False
                report_diagnostic("[mss] Coordination registration retirement is unconfirmed.")
            else:
                self.pending_store_registration = None
        return ok


def storage_quota_command(action, value):
    """Private local Desktop bridge. Stdio MCP has no raw quota commands."""
    try:
        root = runtime_data_root(Path(__file__).resolve().parents[2], os.environ.get("MSS_DATA_ROOT"))
        quota = StorageQuota(root)
        if action == "--storage-quota-reserve" and re.fullmatch(r"[0-9]{1,19}", value):
            token = quota.reserve(int(value))
            print(f"OK {token or '-'}")
        elif action == "--storage-quota-release" and re.fullmatch(r"[0-9a-f]{32}", value):
            quota.release(value)
            print("OK")
        else:
            print("STORAGE_QUOTA_UNVERIFIED")
            return 2
    except SharedError as error:
        print(error.code)
        return 1
    except (OSError, ValueError):
        print("STORAGE_QUOTA_UNVERIFIED")
        return 1
    return 0


def main():
    if (sys.platform == "win32" and len(sys.argv) == 3
            and sys.argv[1] in {"--storage-quota-reserve", "--storage-quota-release"}):
        return storage_quota_command(*sys.argv[1:])
    global _stdio_diagnostics
    diagnostics = _stdio_diagnostics = StdioDiagnostics(sys.stderr)
    try:
        return serve_stdio()
    except (OSError, ValueError, RuntimeError) as error:
        report_diagnostic(f"[mss] Startup failed: {type(error).__name__}")
        return 1
    finally:
        # Late diagnostics from retiring daemon workers must never fall back to synchronous stderr.
        diagnostics.finish()


def serve_stdio():
    if sys.platform != "win32" or len(sys.argv) != 1:
        report_diagnostic("[mss] Use the local Windows stdio entry point without arguments.")
        return 2
    minimum_free = os.environ.get("MSS_MIN_FREE_BYTES", "0")
    if re.fullmatch(r"[0-9]{1,19}", minimum_free) is None:
        report_diagnostic("[mss] MSS_MIN_FREE_BYTES must be 1 to 19 decimal digits, in bytes.")
        return 2
    router = Router(Path(__file__).resolve().parents[2], minimum_free_bytes=int(minimum_free))
    output_lock = RLock()
    regular_slots = BoundedSemaphore(14)
    control_slots = BoundedSemaphore(2)
    admission_slot = BoundedSemaphore(1)
    admission_tools = {"mss_launch_app", "mss_attach_app", "mss_list_builds",
                       "mss_register_build", "mss_rollback_build"}
    # These paths can read storage even without an entry in router.apps.
    regular_tools = {"mss_list_instances", "mss_find_app", "mss_detach_app",
                     "mss_app_participants", "mss_share_app", "mss_activate_build", "mss_run_sequence"}
    operation_controls = {"mss_operations_list", "mss_operation_status", "mss_cancel_operation"}
    transport_closed = Event()
    input_eof = Event()
    input_failure = None
    output_failed = Event()
    incoming = Queue(maxsize=24)
    os.set_blocking(sys.stdout.fileno(), False)

    def emit(response):
        if transport_closed.is_set():
            return
        deadline = monotonic() + 2
        acquired = output_lock.acquire(blocking=False)
        blocked = not acquired
        while not acquired:
            if transport_closed.is_set() or input_eof.is_set():
                return
            remaining = deadline - monotonic()
            if remaining <= 0:
                output_failed.set()
                transport_closed.set()
                return
            acquired = output_lock.acquire(timeout=min(0.01, remaining))

        def before_send():
            nonlocal blocked
            check_transport_shutdown(transport_closed)
            if blocked:
                check_transport_shutdown(input_eof)
            blocked = True

        try:
            if not transport_closed.is_set():
                # The callback stops after the first byte. A started frame keeps its deadline.
                write_pipe(sys.stdout, json_bytes(response), deadline, before_send=before_send)
        except RemoteShutdown:
            pass
        except (OSError, ValueError, TransportFailure):
            output_failed.set()
            transport_closed.set()
        finally:
            output_lock.release()

    def offer(value):
        while not transport_closed.is_set():
            try:
                incoming.put(value, timeout=0.1)
                return
            except Full:
                pass

    def read_input():
        nonlocal input_failure
        # Raw reads avoid a daemon retaining BufferedReader's lock at interpreter shutdown.
        pending = bytearray()
        try:
            if sys.stdin is None:
                raise OSError("MCP stdin is unavailable.")
            descriptor = sys.stdin.fileno()
            while not transport_closed.is_set():
                chunk = os.read(descriptor, 8192)
                if not chunk:
                    # Wake stalled response attempts while the main loop drains buffered input.
                    input_eof.set()
                    if pending:
                        offer(bytes(pending))
                    offer(None)
                    return
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _, remainder = pending.partition(b"\n")
                    pending = bytearray(remainder)
                    offer(bytes(line) + b"\n")
                if len(pending) > MAX_REQUEST:
                    offer(bytes(pending))
                    return
        except (OSError, ValueError):
            input_failure = "[mss] Unable to read the MCP input stream."
            transport_closed.set()

    def respond(message, slots=None, *, admitted_at=None):
        try:
            response = router.handle(message, admitted_at=admitted_at)
            if response is not None:
                emit(response)
        finally:
            if slots is not None:
                slots.release()

    def stop_input():
        transport_closed.set()
        if not router.stopping:
            router.begin_shutdown()

    try:
        Thread(target=read_input, name="mss-stdin", daemon=True).start()
        with ThreadPoolExecutor(max_workers=17, thread_name_prefix="mss-request") as executor, ExitStack() as pool_exit:
            # Fence dispatch even on exceptions before the executor joins its workers.
            pool_exit.callback(stop_input)
            while not transport_closed.is_set():
                try:
                    line = incoming.get(timeout=0.1)
                except Empty:
                    continue
                if line is None or transport_closed.is_set():
                    break
                if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
                    input_failure = "[mss] Input exceeded the MCP request boundary."
                    break
                try:
                    message = parse_wire_json(line)
                except (ValueError, RecursionError):
                    emit({"jsonrpc": "2.0", "id": None,
                          "error": {"code": -32700, "message": "Parse error"}})
                    continue
                # Keep initialization and immediate refusals ordered. Admission and
                # catalog I/O must not block the reader or use the control reserve.
                params = message.get("params", {}) if isinstance(message, dict) else {}
                args = params.get("arguments", {}) if isinstance(params, dict) else {}
                bound = isinstance(args, dict) and any(isinstance(args.get(key), str)
                         and args[key] in router.apps for key in ("app_id", "target_app_id"))
                if isinstance(message, dict) and message.get("method") == "tools/call" and "id" in message:
                    tool_name = params.get("name") if isinstance(params, dict) else None
                    slots = None
                    if isinstance(tool_name, str):
                        if tool_name in operation_controls:
                            slots = control_slots
                        elif tool_name in admission_tools:
                            slots = admission_slot
                        elif bound or tool_name in regular_tools:
                            slots = regular_slots
                    if slots is not None:
                        if slots.acquire(blocking=False):
                            executor.submit(respond, message, slots, admitted_at=monotonic())
                        else:
                            emit({"jsonrpc": "2.0", "id": message["id"],
                                  "result": result_json({"code": "SERVER_BUSY", "effect": "NOT_DISPATCHED",
                                                         "message": "MSS has no available request slot."}, error=True)})
                        continue
                respond(message)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        stop_input()
        cleaned = router.close()
        # Diagnostics must not prevent the read fault from reaching owned cleanup.
        if input_failure is not None:
            report_diagnostic(input_failure)
    return 0 if cleaned and input_failure is None and not output_failed.is_set() else 1


if __name__ == "__main__":
    raise SystemExit(main())
