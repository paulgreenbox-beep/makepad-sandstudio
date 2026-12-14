"""Windows process and file fixtures for the shared evidence quota."""

import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

TEST_ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(TEST_ROOT), str(TEST_ROOT.parent / "tools")]

import mss_shared as mss
from mss_test_fixtures import add_owned_directory_cleanup


WAIT = 20
ARTIFACTS = Path("proof/mss-universal/connections/fixture-connection/fixture-app/artifacts")


def worker(root, name, size):
    quota = mss.StorageQuota(root)
    print("READY", flush=True)
    if input() != "RESERVE":
        raise AssertionError("Unexpected reservation command")
    try:
        token = quota.reserve(size)
    except mss.SharedError as error:
        print(error.code, flush=True)
        return
    if not isinstance(token, str) or not token:
        raise AssertionError("Expected one persisted reservation")
    print("RESERVED", flush=True)
    command = input()
    if command == "EXIT":
        return
    if command != "WRITE":
        raise AssertionError("Unexpected publication command")
    # Keep the charge until the complete retained file exists.
    with (root / ARTIFACTS / name).open("xb") as stream:
        stream.write(b"x" * size)
    quota.release(token)
    print("WRITTEN", flush=True)


@unittest.skipUnless(sys.platform == "win32", "isolated Windows process and file fixtures")
class StorageQuotaTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-storage-quota-")
        add_owned_directory_cleanup(self, fixture)
        self.root = Path(fixture.name)
        self.artifacts = self.root / ARTIFACTS
        self.artifacts.mkdir(parents=True)
        self.policy = self.root / "mss-storage-quota.json"

    def set_limit(self, limit):
        self.policy.write_text(json.dumps({"max_bytes": limit}), encoding="utf-8")

    def start_worker(self, name, size):
        argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                "--quota-worker", str(self.root), name, str(size)]
        process = subprocess.Popen(argv, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        messages = Queue()

        def read_messages():
            try:
                for line in process.stdout:
                    messages.put(line.decode("ascii").strip())
            finally:
                messages.put(None)

        reader = Thread(target=read_messages, daemon=True)
        self.addCleanup(self.stop_worker, process, reader)
        reader.start()
        return process, messages

    @staticmethod
    def stop_worker(process, reader):
        if process.poll() is None:
            process.kill()
            process.wait(timeout=WAIT)
        if reader.ident is not None:
            reader.join(timeout=WAIT)
            if reader.is_alive():
                raise AssertionError("Owned quota worker stdout did not close")
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()

    def send(self, process, command):
        process.stdin.write(command.encode("ascii") + b"\n")
        process.stdin.flush()

    def reply(self, process, messages):
        try:
            answer = messages.get(timeout=WAIT)
        except Empty:
            self.fail(f"Timed out waiting for owned worker {process.pid} (exit {process.poll()})")
        if answer is None:
            self.assert_child_exit(process)
            self.fail(f"Worker {process.pid} exited before its reply")
        return answer

    def assert_child_exit(self, process):
        code = process.wait(timeout=WAIT)
        diagnostic = process.stderr.read().decode("utf-8", errors="replace")
        self.assertEqual(code, 0, diagnostic)

    def expect_refusal(self, code, callback, *arguments):
        with self.assertRaises(mss.SharedError) as refused:
            callback(*arguments)
        self.assertEqual(refused.exception.code, code)

    def test_independent_processes_cannot_both_reserve_one_remaining_slot(self):
        existing = self.artifacts / "existing.log"
        existing.write_bytes(b"preserved")
        initial_digest = hashlib.sha256(existing.read_bytes()).hexdigest()
        size = 16
        self.set_limit(existing.stat().st_size + size * 2 - 1)

        names = ["first.log", "second.log"]
        children = [self.start_worker(name, size) for name in names]
        for process, messages in children:
            self.assertEqual(self.reply(process, messages), "READY")
        # Start both attempts before observing either result. The successful
        # child keeps its reservation until the other attempt completes.
        for process, _ in children:
            self.send(process, "RESERVE")
        results = [self.reply(process, messages) for process, messages in children]
        self.assertCountEqual(results, ["RESERVED", "STORAGE_QUOTA_EXHAUSTED"])
        self.assertEqual(len({process.pid for process, _ in children}), 2)
        self.assertEqual(set(self.artifacts.iterdir()), {existing})

        winner = results.index("RESERVED")
        process, messages = children[winner]
        self.send(process, "WRITE")
        self.assertEqual(self.reply(process, messages), "WRITTEN")
        for child, _ in children:
            self.assert_child_exit(child)
        written = self.artifacts / names[winner]
        self.assertEqual(written.read_bytes(), b"x" * size)
        self.assertEqual(set(self.artifacts.iterdir()), {existing, written})
        self.assertEqual(hashlib.sha256(existing.read_bytes()).hexdigest(), initial_digest)
        # The reservation has been released. Retained file bytes still count.
        self.expect_refusal("STORAGE_QUOTA_EXHAUSTED", mss.StorageQuota(self.root).reserve, size)

    def test_outstanding_reservation_remains_charged_after_process_exit(self):
        size = 16
        self.set_limit(size)
        original, messages = self.start_worker("abandoned.log", size)
        self.assertEqual(self.reply(original, messages), "READY")
        self.send(original, "RESERVE")
        self.assertEqual(self.reply(original, messages), "RESERVED")
        self.send(original, "EXIT")
        self.assert_child_exit(original)
        self.assertEqual(list(self.artifacts.iterdir()), [])

        reopened, new_messages = self.start_worker("reopened.log", 1)
        self.assertEqual(self.reply(reopened, new_messages), "READY")
        self.send(reopened, "RESERVE")
        self.assertEqual(self.reply(reopened, new_messages), "STORAGE_QUOTA_EXHAUSTED")
        self.assert_child_exit(reopened)
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_released_reservation_exposes_exact_retained_byte_boundary(self):
        self.set_limit(32)
        quota = mss.StorageQuota(self.root)
        token = quota.reserve(32)
        self.assertIsInstance(token, str)
        retained = self.artifacts / "retained.log"
        retained.write_bytes(b"r" * 17)
        quota.release(token)

        reopened = mss.StorageQuota(self.root)
        self.expect_refusal("STORAGE_QUOTA_EXHAUSTED", reopened.reserve, 16)
        boundary_token = reopened.reserve(15)
        self.assertIsInstance(boundary_token, str)
        reopened.release(boundary_token)
        self.assertEqual(retained.read_bytes(), b"r" * 17)

    def test_explorer_request_and_response_count_against_the_shared_quota(self):
        self.set_limit(32)
        quota = mss.StorageQuota(self.root)
        token = quota.reserve(24)
        transaction = self.root / "proof" / "explorer-dialogs" / "dialog"
        transaction.mkdir(parents=True)
        request = transaction / "request.json"
        response = transaction / "response.json"
        request.write_bytes(b"r" * 12)
        response.write_bytes(b"s" * 6)
        quota.release(token)

        reopened = mss.StorageQuota(self.root)
        self.expect_refusal("STORAGE_QUOTA_EXHAUSTED", reopened.reserve, 15)
        boundary = reopened.reserve(14)
        reopened.release(boundary)
        self.assertEqual(request.read_bytes(), b"r" * 12)
        self.assertEqual(response.read_bytes(), b"s" * 6)

    def test_invalid_policy_refuses_before_evidence_write(self):
        self.policy.write_bytes(b'{"max_bytes":true}')
        self.expect_refusal("STORAGE_QUOTA_UNVERIFIED",
                            lambda: mss.StorageQuota(self.root).reserve(1))
        self.assertEqual(self.policy.read_bytes(), b'{"max_bytes":true}')
        self.assertEqual(list(self.artifacts.iterdir()), [])


@unittest.skipUnless(sys.platform == "win32", "isolated Windows Router fixtures")
class StorageQuotaRouterTests(unittest.TestCase):
    def test_log_and_frame_compete_before_opening_either_output(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from types import SimpleNamespace
        from unittest.mock import patch

        import mss_universal as router_module
        from test_mss_discovery import DiscoveryTests
        from test_mss_resize import OBSERVED, PIXELS, WINDOW, ResizeTests, window_status

        root_fixture = tempfile.TemporaryDirectory(prefix="mss-quota-routes-")
        add_owned_directory_cleanup(self, root_fixture)
        root = Path(root_fixture.name).resolve()
        connections = root / "proof/mss-universal/connections"
        connections.mkdir(parents=True)
        prior = connections / "prior.log"
        prior.write_bytes(b"previous evidence")
        previous_digest = hashlib.sha256(prior.read_bytes()).hexdigest()
        log, frame = DiscoveryTests(), ResizeTests()
        new_directory = tempfile.TemporaryDirectory

        with patch.object(tempfile, "TemporaryDirectory",
                          side_effect=lambda *args, **kw: new_directory(*args, dir=connections, **kw)):
            for case in (log, frame):
                self.addCleanup(case.doCleanups)
                case.setUp()

        aux_router = router_module.Router.__new__(router_module.Router)
        aux_router.storage_quota = mss.StorageQuota(root)
        aux_router.direct_peer_logs = router_module.DirectPeerLogBudget()
        log.app.can_retain_direct_log = aux_router.can_retain_direct_log
        log.app.reserve_direct_log = aux_router.reserve_direct_log
        frame.router.storage_quota = mss.StorageQuota(root)
        frame.router.catalog = SimpleNamespace(repo=root, data_root=root)
        frame.app.read_peer = frame.peer
        frame.peer.statuses = [window_status(OBSERVED, PIXELS)] * 2
        spawn, processes = log.direct_stderr_fixture(256, lambda _: "ready")
        log_bytes = router_module.MAX_PEER_STDERR_BYTES + router_module.STDERR_RECEIPT_ALLOWANCE_BYTES
        frame_bytes = router_module.CAPTURE_QUOTA_BYTES
        existing = sum(path.stat().st_size for path in connections.rglob("*") if path.is_file())
        limit = existing + log_bytes + frame_bytes - 1
        (root / "mss-storage-quota.json").write_text(json.dumps({"max_bytes": limit}), encoding="utf-8")

        both_decided = Barrier(2, timeout=15)

        def reserve(router, bytes_requested):
            try:
                return router.reserve_storage_quota(bytes_requested)
            finally:
                # Keep the successful reservation active until its rival has been decided.
                both_decided.wait()

        log.app.reserve_storage_quota = lambda size: reserve(aux_router, size)
        frame.app.reserve_storage_quota = lambda size: reserve(frame.router, size)
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mss_grab", "arguments": {"app_id": frame.app.app_id, "w": WINDOW, "metadata_only": True},
        }}

        with patch.object(router_module, "Peer", side_effect=spawn):
            with ThreadPoolExecutor(max_workers=2) as executor:
                launch_log = executor.submit(log.app.direct_peer, log.app.directory)
                capture = executor.submit(frame.router.handle, message)
                peer = launch_log.result(timeout=40)
                result = capture.result(timeout=40)["result"]
            self.assertEqual(peer.close(), 0)

        self.assertEqual(len(processes), 1)
        self.assertEqual(processes[0].process.poll(), 0)
        kept_log = log.direct_log_files()
        kept_frame = list(frame.app.artifacts.iterdir())
        self.assertNotEqual(bool(kept_log), bool(kept_frame))
        if kept_log:
            self.assertEqual(len(kept_log), 2)
            self.assertTrue(result["isError"], result)
            fields = result["structuredContent"]
            self.assertEqual((fields["code"], fields["effect"]),
                             ("STORAGE_QUOTA_EXHAUSTED", "NOT_DISPATCHED"))
            self.assertEqual([name for name, _ in frame.peer.calls], ["ui__status"])
            self.assertEqual(frame.app.retained_captures, 0)
        else:
            self.assertFalse(result["isError"], result)
            self.assertCountEqual([path.suffix for path in kept_frame], [".png", ".json"])
            self.assertEqual(aux_router.direct_peer_logs.info()["attempts_without_stderr_retention"], 1)
        self.assertEqual(hashlib.sha256(prior.read_bytes()).hexdigest(), previous_digest)
        print(f"Competing Router writes admitted: log={bool(kept_log)} frame={bool(kept_frame)} "
              f"retained_prior_sha256={previous_digest}")

    def test_launch_refuses_quota_before_directory_and_process(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        import mss_universal as router_module
        from test_mss_cleanup import APP_ID, CleanupAppTests

        owner = CleanupAppTests()
        self.addCleanup(owner.doCleanups)
        owner.setUp()
        _, router, _, call, _ = owner.failed_launch_fixture(APP_ID)
        router.catalog = SimpleNamespace(repo=owner.root, data_root=owner.root,
                                         apps=lambda: [{"profile": "todo"}])
        router.storage_quota = mss.StorageQuota(owner.root)
        (owner.root / "mss-storage-quota.json").write_text('{"max_bytes":1}', encoding="utf-8")

        with (patch.object(router, "launch_directory") as directory,
              patch.object(router_module, "App") as start):
            result = call("mss_launch_app", profile="todo")
        self.assertTrue(result["isError"], result)
        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["effect"]), ("STORAGE_QUOTA_EXHAUSTED", "NOT_DISPATCHED"))
        directory.assert_not_called()
        start.assert_not_called()


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--quota-worker":
        worker(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    else:
        unittest.main()
