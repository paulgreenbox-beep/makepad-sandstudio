"""Model-free checks for the production document save route."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_shared import Store
from mss_universal import App, DOCUMENT_OUTPUT_ENV, Router, TransportFailure, WRITER_SAVE, WRITER_STATE


def native(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class DocumentSaveTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.router = Router.__new__(Router)
        self.router.root = self.root
        self.router.initialized = True
        self.router.storage_refusal = Mock(return_value=None)
        self.router.shared = Store(self.root / "store.db", "owner", {
            "pid": 1, "birth": 1, "windows_session": 1,
        }, lambda _: True)
        app_id = "app_" + "1" * 32
        self.app = App("rudraoffice", app_id, self.root / app_id)
        self.app.state = "READY"
        self.app.ensure_ready = Mock()
        self.app.artifacts.mkdir(parents=True)
        self.app.native_tools = {WRITER_SAVE, WRITER_STATE}
        self.app.plan = SimpleNamespace(access="semantic", app_sha256="a" * 64, env={
            DOCUMENT_OUTPUT_ENV: str(self.app.artifacts),
        })
        self.app.peer = SimpleNamespace(call=Mock(side_effect=self.native_call))
        self.router.catalog = SimpleNamespace(entries={"rudraoffice": {"document_save_sha256": "A" * 64}})
        self.router.shared.publish(app_id, {"state": "READY", "profile": "rudraoffice",
                                            "pid": 42, "app_birth_utc": "2026-11-28T12:00:00.0000000Z",
                                            "app_sha256": "a" * 64, "windows_session_id": 1,
                                            "identity": {"session_id": "fixture-writer"}})
        self.router.apps = {app_id: self.app}
        self.router.recent_graceful_closes = []
        self.args = {"app_id": app_id, "document_id": "4", "expected_revision": "17",
                     "filename": "\u0414\u043e\u043a\u0443\u043c\u0435\u043d\u0442.docx"}
        self.document = b"test fixture - the production witness covers real OOXML"
        self.reserve = Mock(return_value=Mock())
        self.app.reserve_storage_quota = self.reserve

    def native_call(self, tool, args, **guards):
        if tool == WRITER_STATE:
            return native({"status": "ok", "document_id": "4", "revision": "17"})
        self.assertEqual(tool, WRITER_SAVE)
        guards["before_send"]()()
        if args["expected_revision"] != "17":
            return native({"status": "refused", "code": "STALE_REVISION"})
        (self.app.artifacts / args["filename"]).write_bytes(self.document)
        return native({"status": "saved", "document_id": args["document_id"],
                       "revision": args["expected_revision"], "filename": args["filename"],
                       "size_bytes": len(self.document)})

    def call(self, name, args):
        result = self.router.handle({"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                                     "params": {"name": name, "arguments": args}})["result"]
        return result["structuredContent"]

    def save(self, **override):
        return self.call("mss_save_document", self.args | override)

    def status(self, saved, **override):
        return self.call("mss_operation_status", {"app_id": self.app.app_id,
                         "operation_id": saved["operation_id"], "include_binding": True} | override)

    def test_operation_readback_does_not_repeat_save_and_only_confirms_file(self):
        saved = self.save()
        initial = self.status(saved)
        receipt = initial["verified_receipt"]
        self.assertEqual((receipt["profile"], receipt["pid"], receipt["app_birth_utc"], receipt["session_id"]),
                         ("rudraoffice", 42, "2026-11-28T12:00:00.0000000Z", "fixture-writer"))
        self.assertEqual(initial["app_id"], self.app.app_id)
        self.assertEqual(initial["deadline_clock"], "monotonic")
        self.assertEqual(receipt["target"], {"object_kind": "document", "object_id": "4", "expected_revision": "17"})
        self.assertEqual(receipt["dispatch"], "RESPONSE_RECEIVED")
        self.assertEqual(receipt["application"], {"status": "COMPLETED", "code": "SAVED",
                                                  "source": "ADMITTED_APP_REPLY", "revision": "17"})
        self.assertEqual(receipt["verification"], {"status": "NOT_VERIFIED", "evidence": [{
            "id": initial["operation_id"] + ":file", "kind": "FILE_SHA256", "source": "MSS_FILE_READBACK",
            "sha256": sha256(self.document).hexdigest(), "size_bytes": len(self.document),
        }]})
        self.assertEqual(self.status(saved), initial)
        listed = self.call("mss_operations_list", {"app_id": self.app.app_id, "include_binding": True})
        self.assertEqual(listed["operations"], [initial])
        self.assertNotIn("verified_receipt", self.status(saved, include_binding=False))
        self.app.peer.call.assert_called_once()

    def test_legacy_publication_without_session_does_not_bind_evidence(self):
        with self.router.shared._transaction() as db:
            row = self.router.shared._row(db, self.app.app_id)
            record = json.loads(row["record"])
            del record["identity"]
            db.execute("UPDATE apps SET record=? WHERE app_id=?", (json.dumps(record), self.app.app_id))
        receipt = self.status(self.save())["verified_receipt"]
        self.assertNotIn("session_id", receipt)
        self.assertEqual(receipt["application"], {"status": "NOT_VERIFIED"})
        self.assertEqual(receipt["verification"], {"status": "NOT_VERIFIED", "evidence": []})

    def test_authenticated_rejection_before_write_is_not_verified(self):
        saved = self.save(expected_revision="16")
        receipt = self.status(saved)["verified_receipt"]
        self.assertEqual(receipt["dispatch"], "RESPONSE_RECEIVED")
        self.assertEqual(receipt["reason"], "STALE_REVISION")
        self.assertEqual(receipt["application"], {"status": "REFUSED_BEFORE_WRITE",
                                                  "source": "ADMITTED_APP_REPLY", "code": "STALE_REVISION"})
        self.assertEqual(receipt["verification"]["evidence"], [])
        self.assertFalse(list(self.app.artifacts.iterdir()))
        self.app.peer.call.assert_called_once()

    def test_persisted_bytes_do_not_settle_a_lost_reply(self):
        def lost_after_write(_tool, args, **guards):
            guards["before_send"]()()
            (self.app.artifacts / args["filename"]).write_bytes(self.document)
            raise TransportFailure("fixture lost answer")

        self.app.peer.call.side_effect = lost_after_write
        self.app.record_channel_failure = Mock()
        saved = self.save()
        self.assertEqual(saved["code"], "OUTCOME_UNKNOWN")
        initial = self.status(saved)
        self.assertEqual(initial["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        self.assertEqual(initial["verified_receipt"]["verification"], {"status": "NOT_VERIFIED", "evidence": []})
        self.assertEqual(self.status(saved), initial)
        self.app.peer.call.assert_called_once()
        self.app.settle_launch_quota()

    def test_independent_readback_after_lost_reply_does_not_dispatch_again(self):
        def lost_after_write(_tool, args, **guards):
            guards["before_send"]()()
            (self.app.artifacts / args["filename"]).write_bytes(self.document)
            raise TransportFailure("fixture lost answer")

        self.app.peer.call.side_effect = lost_after_write
        self.app.record_channel_failure = Mock()
        saved = self.save()
        before = self.status(saved)
        self.assertEqual(before["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        proof_binding = before["verified_receipt"]
        immutable = {key: proof_binding[key] for key in ("profile", "pid", "app_birth_utc", "app_sha256",
                     "windows_session_id", "session_id", "target")}
        result_bytes = (self.app.artifacts / self.args["filename"]).read_bytes()
        wire = json.dumps({
            "version": 1, "source": "writer-independent-model-fixture",
            "subject": {"app_id": self.app.app_id, "operation_id": before["operation_id"],
                        "connection_id": self.router.shared.connection_id, "tool": "mss_save_document",
                        **immutable},
            "result_revision": "17", "result_sha256": sha256(result_bytes).hexdigest(),
        }).encode()
        self.router.shared.attach_independent_evidence(
            self.app.app_id, before["operation_id"], attestation=wire,
            pinned_sha256=sha256(wire).hexdigest(), result_bytes=result_bytes,
        )
        after = self.status(saved)
        self.assertEqual(after["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(after["effect"], "OUTCOME_UNKNOWN")
        self.assertEqual(after["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        self.assertEqual(after["verified_receipt"]["verification"]["status"], "VERIFIED")
        self.app.peer.call.assert_called_once()
        self.app.settle_launch_quota()

    def test_mismatched_application_result_cannot_bind_existing_file(self):
        def wrong_document(tool, args, **guards):
            self.native_call(tool, args, **guards)
            return native({"status": "saved", "document_id": "5", "revision": "17",
                           "filename": args["filename"], "size_bytes": len(self.document)})

        self.app.peer.call.side_effect = wrong_document
        self.app.record_channel_failure = Mock()
        outcome = self.save()
        self.assertEqual(outcome["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.status(outcome)["verified_receipt"]["verification"]["evidence"], [])
        self.app.peer.call.assert_called_once()
        self.app.settle_launch_quota()

    def test_exact_readback_save_and_list(self):
        self.assertEqual(self.call("mss_document_state", {"app_id": self.app.app_id})["revision"], "17")
        saved = self.save()
        self.assertEqual(saved["code"], "SAVED", saved)
        self.assertEqual(saved["sha256"], sha256(self.document).hexdigest())
        self.assertEqual(saved["effect"], "VERIFIED")
        self.assertEqual(saved["operation_state"], "APPLIED")
        self.reserve.return_value.release.assert_called_once()
        self.assertEqual(self.call("mss_list_saved_files", {"app_id": self.app.app_id})["files"], [
            {"filename": self.args["filename"], "size_bytes": len(self.document)},
        ])
        self.assertEqual(self.save()["code"], "FILE_EXISTS")
        self.assertEqual(self.app.peer.call.call_count, 2)
        self.assertEqual((self.app.artifacts / self.args["filename"]).read_bytes(), self.document)

    def test_stale_revision_has_no_effect(self):
        result = self.save(expected_revision="16")
        self.assertEqual(result["code"], "STALE_REVISION")
        self.assertEqual(result["effect"], "NOT_APPLIED")
        self.assertFalse(list(self.app.artifacts.iterdir()))

    def test_invalid_windows_names_fail_before_dispatch(self):
        for name in ("../name.docx", "C:\\name.docx", "a:b.docx", "CON.docx",
                     "\\\\server\\share\\name.docx", "LPT\u00b9.docx", "name.docx ", ".docx"):
            with self.subTest(name=name):
                self.assertEqual(self.save(filename=name)["code"], "INVALID_FILENAME")
        self.app.peer.call.assert_not_called()
        self.reserve.assert_not_called()

    def test_unadmitted_or_foreign_app_has_no_access(self):
        self.assertEqual(self.save(app_id="app_" + "9" * 32)["code"], "UNKNOWN_APP")
        self.router.catalog.entries["rudraoffice"]["document_save_sha256"] = "b" * 64
        self.assertEqual(self.save()["code"], "UNSUPPORTED")
        self.app.peer.call.assert_not_called()

    def test_storage_preflight_has_no_dispatch(self):
        self.router.storage_refusal.return_value = {
            "structuredContent": {"code": "STORAGE_QUOTA_EXHAUSTED", "message": "fixture quota"},
            "isError": True,
        }
        self.assertEqual(self.save()["code"], "STORAGE_QUOTA_EXHAUSTED")
        self.app.peer.call.assert_not_called()

    def test_transport_loss_after_send_holds_reservation_until_cleanup(self):
        def lost(_tool, _args, **guards):
            guards["before_send"]()()
            raise TransportFailure("fixture lost answer")

        self.app.peer.call.side_effect = lost
        self.app.record_channel_failure = Mock()
        self.assertEqual(self.save()["code"], "OUTCOME_UNKNOWN")
        self.app.record_channel_failure.assert_called_once_with("OUTCOME_UNKNOWN")
        self.reserve.return_value.release.assert_not_called()
        self.assertIs(self.app.document_save_quota, self.reserve.return_value)
        self.app.settle_launch_quota()
        self.reserve.return_value.release.assert_called_once()
        self.app.peer.call.assert_called_once()

    def test_recent_closed_folder_remains_readable_for_its_connection(self):
        self.assertEqual(self.save()["code"], "SAVED")
        self.router.recent_graceful_closes.append({
            "app_id": self.app.app_id, "profile": "rudraoffice", "state": "CLOSED", "app_sha256": "a" * 64,
        })
        self.router.apps.clear()
        self.assertEqual(self.call("mss_list_save_folders", {})["folders"][0]["state"], "CLOSED")
        self.assertEqual(len(self.call("mss_list_saved_files", {"app_id": self.app.app_id})["files"]), 1)


if __name__ == "__main__":
    unittest.main()
