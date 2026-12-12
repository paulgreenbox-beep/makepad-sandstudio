"""Verify persistence through one owned hidden Writer instance on Windows."""

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic, sleep
from types import SimpleNamespace
import xml.etree.ElementTree as ET
from zipfile import ZipFile


REPO = Path(__file__).resolve().parents[2]
DRIVER = (REPO.parents[2] / "proof/document-grid-optimization/20261107-b"
          / "local/doc-grid-measure/native_verify.py")
sys.path.insert(0, str(DRIVER.parent))
import native_verify as driver

require = driver.require
write_json = driver.write_json
WORD = "Привет"
TEXT = f"{WORD} {WORD} MSS"
FILENAME = "mss-writer-save.docx"
BUFFER_MODULE = "MSS_buffer/__init__.py"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class Client(driver.Client):
    """Reuse the MSS native driver with a pinned, isolated data root."""

    def __init__(self, data_root, evidence):
        self.evidence = evidence
        self.data_root = data_root
        self.repo = REPO
        tools = self.repo / "MSS_MCP/tools"
        for name in driver.MODULES:
            loaded = sys.modules.get(name)
            require(loaded is None or Path(loaded.__file__).resolve().parent == tools,
                    "Mixed MSS module sources")
        sys.path.insert(0, str(tools))
        self.mss = importlib.import_module("mss_universal")
        self.sources = {name + ".py": digest(tools / (name + ".py")) for name in driver.MODULES}
        self.sources[BUFFER_MODULE] = digest(self.repo / BUFFER_MODULE)
        self.sources["Start-MakepadMcp.ps1"] = digest(tools / "Start-MakepadMcp.ps1")
        self.calls, self.apps, self.close_attempted = 0, {}, set()
        env = {key: os.environ[key] for key in (*self.mss.SYSTEM_KEYS, "PATH") if key in os.environ}
        temporary = self.evidence / "server-temp"
        temporary.mkdir()
        env.update(TEMP=str(temporary), TMP=str(temporary), MSS_DATA_ROOT=str(data_root))
        self.command = [str(Path(sys.executable).resolve()), "-I", "-B", str(tools / "mss_universal.py")]
        self.peer = self.mss.Peer(SimpleNamespace(command=self.command, cwd=self.repo, env=env),
                                  self.evidence / "router-stderr.log")
        try:
            self._initialize()
        except BaseException:
            self.peer.close()
            raise

    def _initialize(self):
        self.init = self.peer.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "MSS-exact-source-native-verifier", "version": "1"},
        })
        self.peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.info = self.json("mss_server_info", {})
        require(self.info["server_pid"] == self.peer.process.pid
                and self.info["mcp_protocol_version"] == self.init["protocolVersion"],
                "MCP handshake returned a different server identity")
        manifest = self.info["source_manifest"]
        expected = {name: {"sha256": value} for name, value in self.sources.items() if name.endswith(".py")}
        aggregate = hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        require(manifest["capture_mode"] == "frozen_source_bytes_executed" and manifest["modules"] == expected
                and manifest["aggregate_sha256"] == aggregate, "MCP loaded a different source manifest")
        write_json(self.evidence / "server-info.json", self.info)

    def receipt(self, app):
        path = Path(app["launcher_receipt"]).resolve(strict=True)
        require(path.is_relative_to(self.data_root), "Receipt path escaped isolated data root")
        receipt = json.loads(path.read_bytes())
        require(receipt["app_pid"] == app["pid"] and receipt["app_birth_utc"] == app["app_birth_utc"]
                and receipt["app_sha256"].lower() == app["app_sha256"].lower(),
                "App/receipt identity mismatch")
        write_json(self.evidence / f"launcher-{receipt['status'].lower()}.json", {
            "path": path, "sha256": digest(path), "receipt": receipt,
        })
        return receipt

    def capture_owned(self, app_id, window, label):
        result = self.tool("mss_grab", {"app_id": app_id, "w": window})
        images = [part for part in result.get("content", []) if part.get("type") == "image"]
        require(len(images) == 1 and images[0].get("mimeType") == "image/png", "Expected one PNG")
        png = base64.b64decode(images[0]["data"], validate=True)
        metadata = driver.json_result(result)
        native_path = Path(metadata["png"]).resolve(strict=True)
        artifact_dir = Path(self.apps[app_id]["artifact_dir"]).resolve(strict=True)
        require(metadata["capture_kind"] == "pixels" and metadata["w"] == window
                and native_path.parent == artifact_dir and native_path.read_bytes() == png,
                "PNG provenance, window or file bytes mismatch")
        decoded = driver.decode_png(png)
        require(metadata["sz"] == [decoded["width"], decoded["height"]], "PNG dimensions mismatch")
        destination = self.evidence / (label + ".png")
        with destination.open("xb") as output:
            output.write(png)
        return {
            "path": str(destination), "source": str(native_path), "sha256": digest(destination),
            "pixel_sha256": decoded["pixel_sha256"], "size": metadata["sz"], "window": window,
        }


def document_state(client, app_id, label=None):
    state = client.json("mss_document_state", {"app_id": app_id})
    require(state.get("app_id") == app_id and all(
        isinstance(state.get(key), str) and re.fullmatch(r"[0-9]+", state[key])
        for key in ("document_id", "revision")), "Writer state lacks exact document identity/revision")
    if label:
        write_json(client.evidence / (label + ".json"), state)
    return state


def safe_file_list(client, app_id):
    listing = client.json("mss_list_saved_files", {"app_id": app_id})
    require(listing.get("app_id") == app_id and isinstance(listing.get("files"), list),
            "Invalid saved-file listing")
    return listing["files"]


def refuse_save(client, args, code):
    result = client.tool("mss_save_document", args, allow_error=True)
    fields = result.get("structuredContent")
    if not isinstance(fields, dict):
        fields = json.loads("\n".join(part["text"] for part in result.get("content", [])
                                     if part.get("type") == "text"))
    require(result.get("isError") is True and fields.get("code") == code,
            f"Expected save refusal {code}; received {driver.redact(fields)}")
    return fields


def apply_action(client, app_id, path, operation, **arguments):
    result = driver.act(client, app_id, path, operation, **arguments)
    require(result.get("result") == "handled", f"{path}: {operation} was not handled")


def with_paragraph(tree, expected):
    return [(window["window"], node)
            for window in tree["trees"] for node in window["nodes"]
            if node.get("role") == "paragraph" and node.get("name") == expected]


def paragraph(client, app_id, label):
    return driver.wait_tree(client, app_id, lambda tree: len(with_paragraph(tree, TEXT)) == 1, label)


def select(client, app_id, start, end):
    window, node = with_paragraph(client.tree(app_id), TEXT)[0]
    require("set_text_selection" in node.get("actions", "").split(","), "Paragraph lacks selection action")
    activity = client.json("mss_activity", {"app_id": app_id})
    require(type(activity.get("user_seq")) is int, "Missing native user sequence")
    result = client.json("mss_ui_act", {
        "app_id": app_id, "w": window, "node": node["id"], "action": "set_text_selection",
        "from": len(TEXT[:start].encode("utf-8")), "to": len(TEXT[:end].encode("utf-8")),
        "wait": True, "json": True, "if_user_seq": activity["user_seq"],
    })
    require(result.get("result") == "handled", "Writer selection was not handled")


def wait_value(client, app_id, path, value, label):
    def matches(tree):
        return any(node.get("path", "").split(".")[-1] == path and node.get("value") == value
                   for window in tree["trees"] for node in window["nodes"])

    return driver.wait_tree(client, app_id, matches, label)


def observe_styles(client, app_id, label):
    select(client, app_id, 0, len(WORD))
    wait_value(client, app_id, "writer_size_input", "26", label + "-first-26pt")
    second = len(WORD) + 1
    select(client, app_id, second, second + len(WORD))
    wait_value(client, app_id, "writer_size_input", "11", label + "-second-11pt")


def seed_document(client, app_id):
    apply_action(client, app_id, "home_new_docx_button", "press")
    initial = document_state(client, app_id, "unsaved-document-state")
    def editor_node(tree, suffix):
        return any(node.get("path", "").rsplit(".", 1)[-1] == suffix
                   for window in tree["trees"] for node in window["nodes"])

    tree = client.tree(app_id, "writer-before-draft")
    if not editor_node(tree, "writer_text_input"):
        control = ("writer_edit_text_button" if editor_node(tree, "writer_edit_text_button")
                   else "menu_home_button")
        apply_action(client, app_id, control, "press")
        driver.wait_tree(client, app_id, lambda value: editor_node(value, "writer_text_input"),
                         "writer-opened-editor")
    apply_action(client, app_id, "writer_text_input", "replace_text", t=TEXT)
    wait_value(client, app_id, "writer_text_input", TEXT, "draft-text")
    apply_action(client, app_id, "writer_text_apply_button", "press")
    paragraph(client, app_id, "seeded-text")
    select(client, app_id, 0, len(WORD))
    apply_action(client, app_id, "writer_bold_button", "press")
    wait_value(client, app_id, "writer_size_input", "11", "size-before-apply")
    apply_action(client, app_id, "writer_size_input", "replace_text", t="26", **{"from": 0, "to": 2})
    wait_value(client, app_id, "writer_size_input", "26", "size-draft")
    apply_action(client, app_id, "writer_font_apply_button", "press")
    observe_styles(client, app_id, "before-save")
    final = document_state(client, app_id, "edited-document-state")
    require(final["document_id"] == initial["document_id"]
            and int(final["revision"]) > int(initial["revision"]), "Writer revision did not advance")
    return initial, final


def inspect_docx(path):
    with ZipFile(path) as archive:
        require(archive.testzip() is None, "Invalid DOCX member CRC")
        require({"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= set(archive.namelist()),
                "Missing DOCX package members")
        root = ET.fromstring(archive.read("word/document.xml"))

    body = root.find(W + "body")
    require(root.tag == W + "document" and body is not None, "Invalid Writer document part")
    runs = []
    for run in body.iter(W + "r"):
        text = "".join(node.text or "" for node in run.iter(W + "t"))
        if not text:
            continue
        bold = run.find(f"{W}rPr/{W}b")
        size = run.find(f"{W}rPr/{W}sz")
        runs.append({"text": text,
                     "bold": bold is not None and bold.get(W + "val", "1") not in {"0", "false", "off"},
                     "size_half_points": size.get(W + "val") if size is not None else None})
    require("".join(run["text"] for run in runs) == TEXT, "On-disk DOCX text mismatch")
    require("".join(run["text"] for run in runs if run["bold"]) == WORD,
            "On-disk bold run does not match the selected Cyrillic word")
    require("".join(run["text"] for run in runs if run["size_half_points"] == "52") == WORD,
            "On-disk 26pt run does not match the selected Cyrillic word")
    return runs


def window_geometry(client, app):
    status = client.json("mss_status", {"app_id": app["app_id"]})
    require(status.get("pid") == app["pid"] and len(status.get("w", [])) == 1,
            "Remote status disagrees with owned single window")
    window, = status["w"]
    require(type(window["i"]) is int and len(window["sz"]) == 2 and min(window["sz"]) > 0,
            "Invalid native window geometry")
    return window


def launch_binding(client, options):
    catalog_path = client.data_root / "MSS_MCP/profiles/local.apps.json"
    catalog = json.loads(catalog_path.read_bytes())
    entry, = [item for item in catalog["profiles"] if item["profile"] == options.profile]
    require(entry["kind"] == "native" and entry["access"] == "semantic"
            and entry["document_save_sha256"].lower() == options.candidate_sha256,
            "Isolated launch does not admit this Writer save build")
    template = (client.data_root / entry["profile_file"]).resolve(strict=True)
    require(template.is_relative_to(client.data_root)
            and digest(template) == entry["profile_sha256"].lower(), "Isolated launch template mismatch")
    profile = json.loads(template.read_bytes())
    launch = {"profile": options.profile, "launch_mode": "hidden"}
    if options.build_id or "build_roots" in entry:
        builds = client.json("mss_list_builds", {"profile": options.profile})
        build_id = options.build_id or builds["active_build_id"]
        build, = [row for row in builds["builds"] if row["build_id"] == build_id]
        image, image_sha256 = build["exe_path"], build["sha256"]
        launch["build_id"] = build_id
    else:
        image, image_sha256 = profile["app_executable"], profile["app_sha256"]
    require(Path(image).resolve(strict=True) == options.candidate
            and image_sha256.lower() == options.candidate_sha256
            and digest(profile["remote_executable"]) == options.remote_sha256
            and profile["remote_sha256"].lower() == options.remote_sha256,
            "Launch profile resolves to a different EXE or Remote")
    return launch


def verify(client, options, report):
    listed = client.peer.request("tools/list", {})["tools"]
    require({"mss_document_state", "mss_save_document", "mss_list_saved_files"}
            <= {entry["name"] for entry in listed}, "Candidate document-save tools are missing")
    launch = launch_binding(client, options)
    app = client.json("mss_launch_app", launch, timeout=120)
    report["app"] = app
    app_id = app["app_id"]
    require(app["state"] == "READY" and app["launch_mode"] == "hidden"
            and type(app["pid"]) is int and app["pid"] > 0
            and app["app_sha256"].lower() == options.candidate_sha256,
            "Owned hidden Writer did not reach READY with the pinned binary")
    receipt = client.receipt(app)
    require(receipt["status"] == "READY" and receipt.get("launch_mode", "hidden") == "hidden"
            and Path(receipt["app_image"]).resolve(strict=True) == options.candidate
            and receipt["remote_sha256"].lower() == options.remote_sha256
            and receipt["app_image_verified"] is True,
            "Launcher readiness/pinned EXE or Makepad Remote mismatch")
    artifacts = Path(app["artifact_dir"]).resolve(strict=True)
    require(artifacts.is_relative_to(client.data_root), "Artifacts escaped isolated MSS_DATA_ROOT")
    saved = artifacts / FILENAME
    require(not saved.exists() and safe_file_list(client, app_id) == [], "Fresh save location is not empty")

    window = window_geometry(client, app)
    report["initial_window"] = window
    client.tree(app_id, "writer-home")

    initial, edited = seed_document(client, app_id)
    report["before_save_png"] = client.capture_owned(app_id, window["i"], "writer-before-save")
    report["pre_save_log_health"] = client.logs(app_id, "writer-before-save")
    args = {
        "app_id": app_id, "document_id": edited["document_id"],
        "expected_revision": edited["revision"], "filename": FILENAME,
    }
    report["stale_refusal"] = refuse_save(client, args | {"expected_revision": initial["revision"]},
                                          "STALE_REVISION")
    require(not saved.exists() and safe_file_list(client, app_id) == []
            and document_state(client, app_id) == edited, "Stale save had side effects")
    report["checks"]["stale_refusal_preserved_state_and_artifacts"] = "PASS"

    result = report["save_receipt"] = client.json("mss_save_document", args)
    require(result.get("code") == "SAVED" and result.get("app_id") == app_id
            and result.get("filename") == FILENAME and result.get("document_id") == edited["document_id"]
            and result.get("revision") == edited["revision"] and result.get("operation_state") == "APPLIED"
            and result.get("effect") == "VERIFIED", "Save receipt does not bind the requested operation")
    require(saved.resolve(strict=True).parent == artifacts and saved.stat().st_nlink == 1,
            "Saved DOCX escaped the owned artifact directory")
    saved_hash = digest(saved)
    saved_size = saved.stat().st_size
    require(saved_hash == result["sha256"].lower() and saved_size == result["size_bytes"],
            "Published bytes did not match save receipt")
    listing = safe_file_list(client, app_id)
    require(len(listing) == 1 and listing[0].get("filename") == FILENAME
            and listing[0].get("size_bytes") == saved_size, "Saved DOCX missing from actual listing")
    report["saved_artifact"] = {"path": str(saved), "sha256": saved_hash, "size_bytes": saved_size}
    report["docx_ooxml_runs"] = inspect_docx(saved)
    report["checks"]["saved_bytes_and_bold_cyrillic_ooxml"] = "PASS"

    saved_state = document_state(client, app_id, "saved-document-state")
    require(saved_state["document_id"] == edited["document_id"]
            and saved_state["revision"] == edited["revision"]
            and saved_state.get("is_new") is False and saved_state.get("draft_pending") is False,
            "Saving did not retain the document identity/revision or mark it saved")
    folders = client.json("mss_list_save_folders", {})
    require(any(row.get("app_id") == app_id and row.get("state") == "READY"
                for row in folders["folders"]), "The owned folder is absent from the MSS browser catalog")
    report["checks"]["mss_browser_catalog_and_file_metadata"] = "PASS"
    report["exists_refusal"] = refuse_save(client, args, "FILE_EXISTS")
    require(digest(saved) == saved_hash and safe_file_list(client, app_id) == listing
            and document_state(client, app_id) == saved_state, "Existing file refusal changed state or contents")
    report["checks"]["overwrite_refused_without_mutation"] = "PASS"

    activity = client.json("mss_activity", {"app_id": app_id})
    require(type(activity.get("user_seq")) is int, "Missing native user sequence before drop")
    report["drop_dispatch"] = client.tool("mss_ui_drop", {
        "app_id": app_id, "w": window["i"], "file": FILENAME,
        "x": window["sz"][0] / 2, "y": window["sz"][1] / 2,
        "wait": True, "if_user_seq": activity["user_seq"],
    })
    deadline = monotonic() + 8
    while True:
        reopen = document_state(client, app_id)
        if reopen["document_id"] != edited["document_id"]:
            break
        require(monotonic() < deadline, "File drop did not open a distinct Writer document")
        sleep(.1)
    report["reopened_document_state"] = reopen
    tree = paragraph(client, app_id, "reopened-writer-text")
    selected_file_tabs = [node for tree_window in tree["trees"] for node in tree_window["nodes"]
                          if node.get("role") == "tab" and node.get("class") == "Tab"
                          and "selected" in node.get("states", "").split(",")
                          and node.get("path", "").endswith("_tab")
                          and node.get("name", "").split(" · ", 1)[0] == FILENAME]
    require(len(selected_file_tabs) == 1, "Reopened DOCX was not independently observed as selected")
    observe_styles(client, app_id, "reopened")
    final_window = window_geometry(client, app)
    require(final_window["i"] == window["i"], "Owned Writer window changed")
    report["reopened_png"] = client.capture_owned(app_id, window["i"], "writer-reopened")
    report["post_reopen_log_health"] = client.logs(app_id, "writer-reopened")
    require(digest(saved) == saved_hash and document_state(client, app_id) == reopen,
            "Independent reopen and readback changed saved bytes or document revision")
    report["checks"]["independently_reopened_cyrillic_and_run_sizes"] = "PASS"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ("data-root", "evidence", "candidate"):
        parser.add_argument("--" + label, type=Path, required=True)
    for label in ("candidate-sha256", "remote-sha256", "profile"):
        parser.add_argument("--" + label, required=True)
    parser.add_argument("--build-id")
    options = parser.parse_args()
    require(os.name == "nt", "Native Writer proof requires Windows")
    options.candidate = options.candidate.resolve(strict=True)
    options.candidate_sha256 = options.candidate_sha256.lower()
    options.remote_sha256 = options.remote_sha256.lower()
    require(digest(options.candidate) == options.candidate_sha256
            and re.fullmatch(r"[0-9a-f]{64}", options.remote_sha256), "Invalid candidate or Remote SHA-256")
    data = options.data_root.resolve(strict=True)
    isolated = REPO.parent
    require(data.is_relative_to(isolated) and data != isolated and not data.is_relative_to(REPO),
            "MSS_DATA_ROOT must be an independent directory in the isolated package")
    evidence = options.evidence.resolve()
    require(evidence.is_relative_to(isolated) and not evidence.is_relative_to(REPO)
            and not evidence.is_relative_to(data), "Evidence must belong to this isolated package")
    evidence.mkdir(parents=True, exist_ok=False)
    report = {
        "status": "FAIL", "model_turns": 0, "started_utc": utc_now(), "source": str(REPO),
        "data_root": str(data), "harness_sha256": digest(__file__), "driver_sha256": digest(DRIVER),
        "candidate_sha256": options.candidate_sha256, "remote_sha256": options.remote_sha256, "checks": {},
    }
    client = None
    try:
        client = Client(data, evidence)
        report.update(router=client.info, router_command=client.command, sources=client.sources)
        verify(client, options, report)
        report["status"] = "PASS"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        report["remaining_mutations"] = "NOT_RUN_AFTER_FAILURE; no mutation replayed"
    finally:
        if client is not None:
            cleanup = {}
            for app_id, app in list(client.apps.items()):
                if app.get("state") in {"CLOSED", "FAILED_CLOSED"}:
                    continue
                if app.get("state") == "CLEANUP_PENDING":
                    client.close_attempted.add(app_id)
                    report["status"] = "FAIL"
                    cleanup[app_id] = {"status": "CLEANUP_PENDING", "not_replayed": True}
                    continue
                try:
                    connection_root = data / "proof/mss-universal/connections" / client.info["connection_id"]
                    receipt_path = Path(app["launcher_receipt"])
                    cleanup[app_id] = client.close(app_id)
                    terminal = client.receipt(app)
                    require(terminal["remote_cleanup"] == "REMOVED" and terminal["log_capture"] == "COMPLETE"
                            and not Path(terminal["remote_directory"]).exists()
                            and receipt_path.is_relative_to(connection_root),
                            "Launcher terminal receipt did not confirm Remote/ownership cleanup")
                except Exception as error:
                    report["status"] = "FAIL"
                    cleanup[app_id] = {"status": "NOT_VERIFIED", "error": f"{type(error).__name__}: {error}"}
            report["cleanup"] = cleanup
            try:
                report["router_cleanup"] = client.finish()
            except Exception as error:
                report["status"] = "FAIL"
                report["router_cleanup_error"] = f"{type(error).__name__}: {error}"
            report["mcp_calls"] = client.calls
        report["finished_utc"] = utc_now()
        write_json(evidence / "result.json", report)
    print(json.dumps({"status": report["status"], "evidence": str(evidence), "error": report.get("error")}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
