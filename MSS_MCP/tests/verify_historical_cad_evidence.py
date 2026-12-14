"""Reconstruct one already verified CAD result in a new SQLite journal.

The three historical input manifests are fixed below. No process, MCP connection,
production database or source artifact is modified.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_shared import Store
from mss_universal import Router


LOG_SHA = "5d4111e9173744ef01baab3bebcbbf3c679d4ae30a00e74bcd59a3004f24f33f"
NATIVE_SHA = "54b086ae0509d96fb75f6411130078443dc18679c26a43c72402644871a98b41"
SESSION_SHA = "1f40578492faef5f406d48d16f8055ceeb8b708062126a55793f17249bdb6651"
CONNECTION = "34abf154546c4ead8bffda0e86023311"
SESSION = "6dff81ba52294dc9849937c0bd7d05ba"
APP_ID = "app_2bd420873d9d434694bab51e94d98ca8"
OP_ID = "op_2a36e939d7174ac39e51727d0ba6c5d8"
PILOT_MANIFEST = "03aefe3088d56feab23a0bc5db476766a460c5a30f8c8f9399a7a77155f4f56d"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def pinned(root, relative, digest):
    path = (root / relative).resolve(strict=True)
    check(path.is_relative_to(root), "Evidence escapes the historical run directory.")
    with path.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    check(len(raw) <= 16 * 1024 * 1024 and sha256(raw).hexdigest() == digest,
          f"Historical evidence does not match the fixed pin: {relative}")
    return raw


def details(row, tool, number):
    check(row["tool"] == tool and row["number"] == number and not row["result"].get("isError"),
          f"Unexpected proof step: {number}")
    return row["result"]["structuredContent"]


def read_subject(root):
    native = json.loads(pinned(root, "e/RESULT.json", NATIVE_SHA))
    check(native["status"] == "VERIFIED_CLOSED"
          and native["broker"]["source_manifest"]["aggregate_sha256"] == PILOT_MANIFEST,
          "The native run software or result is not the expected one.")
    rows = [json.loads(line) for line in pinned(root, "e/mcp-calls.jsonl", LOG_SHA).splitlines()]
    launch = details(rows[1], "mss_launch_app", 2)
    sent = details(rows[50], "mss_transfer_fragment", 51)
    observed = details(rows[51], "mss_table_grid_state", 52)
    source = rows[50]["arguments"]
    check(launch["state"] == "READY" and launch["launch_mode"] == "hidden"
          and launch["app_id"] == APP_ID and source["target_app_id"] == APP_ID
          and sent["target_app_id"] == APP_ID and observed["app_id"] == APP_ID,
          "Launch, dispatch and independent readback refer to different apps.")
    check(sent["operation_id"] == OP_ID and sent["operation_state"] == "DISPATCHED"
          and sent["effect"] == "NOT_VERIFIED" and sent["action_dispatched"] is True
          and sent["table_operation_id"] == source["operation_id"]
          and rows[51]["arguments"]["app_id"] == APP_ID
          and rows[50]["started_utc"] < rows[51]["started_utc"],
          "The readback does not follow the recorded operation.")
    terminal_path = (f"d/proof/mss-universal/connections/{CONNECTION}/{APP_ID}"
                     f"/sessions/ai-cad-{SESSION}/session.json")
    terminal = json.loads(pinned(root, terminal_path, SESSION_SHA))
    check(Path(launch["launcher_receipt"]).resolve() == (root / terminal_path).resolve()
          and terminal["session_id"] == SESSION and terminal["status"] == "CLOSED"
          and terminal["app_pid"] == launch["pid"] and terminal["app_birth_utc"] == launch["app_birth_utc"]
          and terminal["app_sha256"].lower() == launch["app_sha256"].lower(),
          "Launcher receipt identity does not confirm the admitted session.")
    requested = source["target"]
    revision = sent["revision"]
    check(type(revision) is int and revision == requested["revision"] + 1
          and observed["state"]["binding"] == requested | {"revision": revision},
          "The independent read did not return the exact subject at the expected revision.")
    fragment = observed["state"]["fragment"]
    result = json.dumps(fragment, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    check(fragment["rows"] == 7 and fragment["cols"] == 5
          and len(result) == sent["bytes"] and sha256(result).hexdigest() == sent["fragment_sha256"],
          "Independent readback bytes differ from the committed result identity.")
    return launch, requested, revision, result, sent["operation_sequence"]


def replay(root, output):
    launch, requested, revision, result, source_sequence = read_subject(root)
    target = {
        "object_kind": "cad-table", "object_id": requested["document_uuid"],
        "document_generation": requested["document_generation"], "sheet_id": requested["sheet_id"],
        "table_id": requested["table_id"], "expected_revision": str(requested["revision"]),
        "expected_result_revision": str(revision),
    }
    output.mkdir(exist_ok=False)
    store = Store(output / "historical-replay.sqlite3", CONNECTION,
                  {"pid": 1, "birth": 1, "windows_session": launch["windows_session_id"]}, lambda _: True)
    binding = {key: launch[key] for key in ("profile", "pid", "app_birth_utc", "app_sha256", "windows_session_id")}
    store.publish(APP_ID, binding | {"identity": {"session_id": SESSION}, "state": "READY", "launch_mode": "hidden"})
    # Preserve the historical ID without dispatching anything. The local FIFO
    # sequence and wall-clock timings are those of this replay, not the capture.
    with patch("mss_shared.uuid4", return_value=UUID(hex=OP_ID.removeprefix("op_"))):
        ticket = store.enqueue(APP_ID, "mss_transfer_fragment", target=target)
    store.wait_turn(OP_ID, admission=ticket)
    store.mark_operation_dispatch(OP_ID, deadline=ticket["deadline"])
    store.finish(OP_ID, "DISPATCHED", dispatched=True)
    store.update_state(APP_ID, "CLOSED")

    router = Router.__new__(Router)
    router.shared, router.apps, router.initialized = store, {}, True
    args = {"app_id": APP_ID, "operation_id": OP_ID, "include_binding": True}
    before = router.run_tool("mss_operation_status", args)["structuredContent"]
    attestation = {
        "version": 1, "source": "historical-cad-grid-readback",
        "subject": {"app_id": APP_ID, "operation_id": OP_ID, "connection_id": CONNECTION,
                    "session_id": SESSION, "tool": "mss_transfer_fragment", "target": target, **binding},
        "result_revision": str(revision), "result_sha256": sha256(result).hexdigest(),
    }
    wire = json.dumps(attestation, sort_keys=True, separators=(",", ":")).encode()
    # This digest is admitted here only after verifying the hard-pinned source
    # trace and independent readback. None of these pins come from an MCP caller.
    pin = sha256(wire).hexdigest()
    accepted = store.attach_independent_evidence(APP_ID, OP_ID, attestation=wire,
                                                pinned_sha256=pin, result_bytes=result)
    after = router.run_tool("mss_operation_status", args)["structuredContent"]
    check(accepted == after and before["effect"] == after["effect"] == "NOT_VERIFIED"
          and before["state"] == after["state"] == "DISPATCHED"
          and before["verified_receipt"]["dispatch"] == after["verified_receipt"]["dispatch"]
          and before["verified_receipt"]["verification"]["status"] == "NOT_VERIFIED"
          and after["verified_receipt"]["verification"]["status"] == "VERIFIED",
          "Evidence attachment altered the transport or did not confirm the subject.")
    report = {
        "mode": "OFFLINE_RECONSTRUCTION", "actual_app_launches": 0, "actual_mutations": 0,
        "source_sequence": source_sequence, "source_transport_state": "DISPATCHED",
        "input_sha256": {"mcp_log": LOG_SHA, "native_result": NATIVE_SHA, "terminal_launcher": SESSION_SHA},
        "attestation": attestation, "before": before, "after": after,
    }
    (output / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("historical_run", type=Path)
    parser.add_argument("fresh_output", type=Path)
    args = parser.parse_args()
    replay(args.historical_run.resolve(strict=True), args.fresh_output.resolve())
