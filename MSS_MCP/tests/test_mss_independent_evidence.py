"""Contract tests for attaching pinned postconditions without changing dispatch."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_shared import SharedError, Store


class IndependentEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "operations.sqlite"
        self.owner = Store(self.database, "owner", {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        self.other = Store(self.database, "other", {"pid": 2, "birth": 2, "windows_session": 1}, lambda _: True)
        self.app_id = "app_bound"
        self.subject = {
            "profile": "sample", "pid": 13, "app_birth_utc": "2026-12-01T04:05:06Z",
            "app_sha256": "a" * 64, "windows_session_id": 1, "session_id": "app-session",
        }
        publication = {key: value for key, value in self.subject.items() if key != "session_id"}
        self.owner.publish(self.app_id, publication | {"identity": {"session_id": "app-session"}, "state": "READY"})
        self.target = {"object_kind": "record", "object_id": "42", "expected_revision": "4",
                       "expected_result_revision": "5", "requested_window": "1:0"}
        self.bytes = b"bounded independent postcondition bytes"

    def ticket(self, *, dispatch="unknown", target=None):
        queued = self.owner.enqueue(self.app_id, "mss_ui_act", target=self.target if target is None else target)
        operation_id = queued["operation_id"]
        if dispatch == "queued":
            return operation_id
        self.owner.wait_turn(operation_id, admission=queued)
        if dispatch == "lost_before_fence":
            return operation_id
        self.owner.mark_operation_dispatch(operation_id, deadline=queued["deadline"])
        if dispatch == "unknown":
            self.owner.recover_operation(operation_id, dispatched=True)
        else:
            self.owner.finish(operation_id, "DISPATCHED", dispatched=True)
        return operation_id

    def wire(self, op_id, *, subject=None, **overrides):
        subject = {"app_id": self.app_id, "operation_id": op_id, "connection_id": "owner",
                   "tool": "mss_ui_act", "target": self.target, **self.subject} | (subject or {})
        attestation = json.dumps({
            "version": 1, "source": "independent-test-reader", "subject": subject,
            "result_revision": "5", "result_sha256": sha256(self.bytes).hexdigest(),
        } | overrides, sort_keys=True).encode()
        return {"attestation": attestation, "pinned_sha256": sha256(attestation).hexdigest(),
                "result_bytes": self.bytes}

    def status(self, op_id):
        return self.owner.operation(self.app_id, op_id, include_binding=True)

    def test_confirmation_does_not_change_transport_or_unlock_quarantine(self):
        op_id = self.ticket()
        before = self.status(op_id)
        self.assertEqual(before["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        proof = self.wire(op_id)
        checked = self.owner.attach_independent_evidence(self.app_id, op_id, **proof)
        negative = {key: value for key, value in checked.items() if key != "verified_receipt"}
        self.assertEqual(negative, {key: value for key, value in before.items() if key != "verified_receipt"})
        self.assertEqual(checked["effect"], "OUTCOME_UNKNOWN")
        self.assertEqual(checked["verified_receipt"]["dispatch"], "OUTCOME_UNKNOWN")
        self.assertEqual(checked["verified_receipt"]["application"], before["verified_receipt"]["application"])
        self.assertEqual(checked["verified_receipt"]["verification"]["status"], "VERIFIED")
        self.assertEqual(checked["verified_receipt"]["verification"]["result_revision"], "5")
        self.assertEqual(checked["verified_receipt"]["verification"]["evidence"][0]["sha256"], sha256(self.bytes).hexdigest())
        self.assertEqual(checked, self.status(op_id))
        self.assertEqual(checked, self.owner.attach_independent_evidence(self.app_id, op_id, **proof))
        self.assertEqual(self.owner.operations(self.app_id, include_binding=True), [checked])
        with self.assertRaisesRegex(SharedError, "cannot accept mutations"):
            self.owner.enqueue(self.app_id, "mss_ui_act")

    def test_forged_and_substituted_evidence_is_never_attached(self):
        op_id = self.ticket()
        good = self.wire(op_id)
        for kwargs, expected in (
            (good | {"attestation": good["attestation"] + b" "}, "EVIDENCE_UNTRUSTED"),
            (good | {"result_bytes": b"modified artifact"}, "EVIDENCE_BYTES_MISMATCH"),
            (self.wire(op_id, subject={"app_id": "app_unrelated"}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"operation_id": "op_unrelated"}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"pid": 42}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"app_birth_utc": "2026-12-01T04:05:07Z"}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"session_id": "other"}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"windows_session_id": True}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, subject={"target": self.target | {"expected_revision": "3"}}), "EVIDENCE_BINDING_MISMATCH"),
            (self.wire(op_id, result_revision="6"), "EVIDENCE_REVISION_MISMATCH"),
        ):
            with self.subTest(expected=expected), self.assertRaises(SharedError) as refused:
                self.owner.attach_independent_evidence(self.app_id, op_id, **kwargs)
            self.assertEqual(refused.exception.code, expected)
        self.assertEqual(self.status(op_id)["verified_receipt"]["verification"], {"status": "NOT_VERIFIED", "evidence": []})

    def test_foreign_participant_cannot_write_and_conflict_cannot_replace(self):
        self.owner.share(self.app_id, "control")
        self.other.attach(self.app_id)
        op_id = self.ticket(dispatch="normal")
        proof = self.wire(op_id)
        with self.assertRaises(SharedError) as refused:
            self.other.attach_independent_evidence(self.app_id, op_id, **proof)
        self.assertEqual(refused.exception.code, "OWNER_REQUIRED")
        self.assertNotIn("verified_receipt", self.other.operation(self.app_id, op_id, include_binding=True))
        good = self.owner.attach_independent_evidence(self.app_id, op_id, **proof)
        with self.assertRaises(SharedError) as conflict:
            self.owner.attach_independent_evidence(self.app_id, op_id, **self.wire(op_id, source="another-reader"))
        self.assertEqual(conflict.exception.code, "EVIDENCE_CONFLICT")
        self.assertEqual(self.status(op_id), good)

    def test_pending_and_unbound_operations_cannot_be_promoted(self):
        queued = self.ticket(dispatch="queued")
        with self.assertRaises(SharedError) as refused:
            self.owner.attach_independent_evidence(self.app_id, queued, **self.wire(queued))
        self.assertEqual(refused.exception.code, "EVIDENCE_OPERATION_INELIGIBLE")
        self.owner.cancel(self.app_id, queued)
        unbound = self.ticket(dispatch="normal", target={"requested_window": "1:0"})
        with self.assertRaises(SharedError) as refused:
            self.owner.attach_independent_evidence(self.app_id, unbound, **self.wire(unbound))
        self.assertEqual(refused.exception.code, "EVIDENCE_BINDING_MISMATCH")

    def test_receipt_pruning_also_removes_its_independent_evidence(self):
        op_id = self.ticket(dispatch="normal")
        self.owner.attach_independent_evidence(self.app_id, op_id, **self.wire(op_id))
        with patch("mss_shared.TERMINAL_RECEIPT_LIMIT", 1):
            self.ticket(dispatch="normal")
        with self.owner._transaction(write=False) as db:
            remaining = db.execute("SELECT COUNT(*) FROM operation_independent_evidence").fetchone()[0]
        self.assertEqual(remaining, 0)
        with self.assertRaises(SharedError) as pruned:
            self.status(op_id)
        self.assertEqual(pruned.exception.code, "UNKNOWN_OPERATION")

    def test_bound_receipt_remains_visible_after_terminal_process_record(self):
        op_id = self.ticket(dispatch="normal")
        self.owner.update_state(self.app_id, "CLOSED")
        updated = self.owner.attach_independent_evidence(self.app_id, op_id, **self.wire(op_id))
        self.assertEqual(updated["verified_receipt"]["verification"]["status"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
