"""Windows stdio deadline checks with owned Python helpers, never a GUI guest."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from mss_shared import SharedError, Store
from mss_universal import App, Peer, Router, ToolFailure, TransportFailure, drain_peer_stderr


@unittest.skipUnless(sys.platform == "win32", "Windows anonymous pipe fixture")
class PeerDeadlineTests(unittest.TestCase):
    def peer(self, code, *, configure=True):
        fixture = tempfile.TemporaryDirectory(prefix="mss-peer-test-")
        self.addCleanup(fixture.cleanup)
        path = Path(fixture.name)
        self.fixture_root = path
        return self.retain_peer(Peer(
            SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", code], cwd=path, env=None),
            path / "stderr.log", configure=configure,
        ))

    def retain_peer(self, peer):
        def reap():
            if peer.process.poll() is None:
                peer.process.kill()
                peer.process.wait(timeout=3)
            if peer.log_thread is not None:
                peer.log_thread.join(timeout=3)
            if peer._stderr_log is not None:
                peer._stderr_log.close()
            for stream in (peer.process.stdin, peer.process.stdout, peer.process.stderr):
                if not stream.closed:
                    stream.close()
        self.addCleanup(reap)
        return peer

    def test_peer_passes_admitted_executable_separately_from_command_line(self):
        from unittest.mock import patch

        source = "import sys; assert not sys.stdin.buffer.read(); sys.exit(23)"
        api = subprocess._winapi
        with patch.object(api, "CreateProcess", wraps=api.CreateProcess) as create:
            peer = self.peer(source)
        self.assertEqual(peer.close(), 23)
        self.assertEqual(peer.process.poll(), 23)
        create.assert_called_once()
        self.assertEqual(create.call_args.args[0], sys.executable)
        self.assertEqual(create.call_args.args[1], subprocess.list2cmdline(
            [sys.executable, "-I", "-B", "-u", "-c", source]))

    def test_write_deadline_includes_pipe_that_never_drains(self):
        peer = self.peer("import time; time.sleep(2)")
        start = monotonic()
        with self.assertRaises(TransportFailure):
            peer.request("test", {"synthetic": "x" * 150_000}, timeout=0.08)
        self.assertLess(monotonic() - start, 1)
        with self.assertRaises(TransportFailure):
            peer.request("test", {}, timeout=0.08)

    def test_full_windows_pipe_refuses_first_byte_then_reuses_request_id(self):
        peer = self.peer("""
import json, sys, time
from pathlib import Path
gate = Path("read-pipe")
end = time.monotonic() + 8
while not gate.is_file():
    if time.monotonic() >= end:
        raise SystemExit(3)
    time.sleep(0.01)
for line in sys.stdin.buffer:
    if line.strip():
        request = json.loads(line)
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "result": {"method": request["method"]}}), flush=True)
""")
        fd = peer.process.stdin.fileno()
        sent = 0
        filler = b"\n" * 65536
        for _ in range(64):
            try:
                count = os.write(fd, filler)
            except BlockingIOError:
                count = 0
            if count == 0:
                break
            sent += count
        else:
            self.fail("Fixture pipe did not report zero write progress.")
        self.assertGreater(sent, 0)

        write_started = []

        def prepare():
            return lambda: write_started.append(True)

        with self.assertRaises(ToolFailure) as refused:
            peer.request("expired-fixture", {}, timeout=2,
                         dispatch_deadline=monotonic() + 0.1, before_send=prepare)
        self.assertEqual(refused.exception.code, "DEADLINE_EXPIRED")
        self.assertEqual(write_started, [])
        self.assertEqual(peer.sequence, 0)
        self.assertFalse(peer.failed)

        (self.fixture_root / "read-pipe").touch()
        response = peer.request("allowed-fixture", {}, timeout=2,
                                dispatch_deadline=monotonic() + 1.5, before_send=prepare)
        self.assertEqual(response, {"method": "allowed-fixture"})
        self.assertEqual(write_started, [True])
        self.assertEqual(peer.sequence, 1)
        self.assertEqual(peer.close(), 0)

    def test_reply_deadline_bounds_a_pending_window_observation(self):
        peer = self.peer("""
import json, sys
from pathlib import Path
request = json.loads(sys.stdin.buffer.readline())
args = request["params"]
assert request["method"] == "tools/call"
assert args == {"name": "ui__status", "arguments": {}}
Path("status-observed").touch()
sys.stdin.read()
""")
        start = monotonic()
        deadline = start + 0.15
        with self.assertRaisesRegex(TransportFailure, "Makepad MCP response timed out"):
            peer.call("ui__status", {}, dispatch_deadline=deadline, reply_deadline=deadline)
        self.assertLess(monotonic() - start, 1.5)
        self.assertEqual(peer.sequence, 1)
        self.assertTrue(peer.failed)
        self.assertEqual(peer.close(), 0)
        self.assertTrue((self.fixture_root / "status-observed").is_file())

    def test_pipe_setup_failure_never_reads_unconfigured_stdout(self):
        from unittest.mock import patch

        for failed_call in (1, 2):
            for stays_alive in (False, True):
                with self.subTest(failed_call=failed_call, stays_alive=stays_alive):
                    code = (
                        "import sys,time\n"
                        "sys.stdin.read()\n"
                        + ("time.sleep(3)\n" if stays_alive else "")
                    )
                    with tempfile.TemporaryDirectory(prefix="mss-pipe-setup-") as temporary:
                        root = Path(temporary)
                        plan = SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", code],
                                               cwd=root, env=None)
                        start_process = subprocess.Popen
                        set_blocking = os.set_blocking
                        raw_read = os.read
                        children = []
                        blocked_reads = []
                        configurations = 0

                        def capture_process(*args, **kwargs):
                            process = start_process(*args, **kwargs)
                            children.append(process)
                            return process

                        def configure(fd, blocking):
                            nonlocal configurations
                            configurations += 1
                            if configurations >= failed_call:
                                raise OSError("synthetic persistent Windows pipe setup failure")
                            return set_blocking(fd, blocking)

                        def guard_read(fd, count):
                            if children and fd == children[0].stdout.fileno():
                                blocked_reads.append(fd)
                                raise AssertionError("MSS read unconfigured stdout")
                            return raw_read(fd, count)

                        try:
                            with (patch("mss_universal.subprocess.Popen", side_effect=capture_process),
                                  patch("mss_universal.os.set_blocking", side_effect=configure),
                                  patch("mss_universal.os.read", side_effect=guard_read),
                                  patch("mss_universal.PEER_CLOSE_TIMEOUT", 0.8)):
                                error = ToolFailure if stays_alive else TransportFailure
                                with self.assertRaises(error) as refused:
                                    Peer(plan, root / "stderr.log")
                            self.assertEqual(blocked_reads, [])
                            if stays_alive:
                                self.assertEqual(configurations, failed_call + 1)
                            else:
                                self.assertIn(configurations, (failed_call, failed_call + 1))
                            [owned] = children
                            self.assertTrue(owned.stdin.closed)
                            self.assertTrue(owned.stdout.closed)
                            if stays_alive:
                                self.assertEqual(refused.exception.code, "CLEANUP_PENDING")
                                self.assertIsNone(owned.poll())
                            else:
                                self.assertEqual(owned.poll(), 0)
                        finally:
                            for owned in children:
                                if owned.poll() is None:
                                    owned.kill()
                                    owned.wait(timeout=3)
                                for stream in (owned.stdin, owned.stdout):
                                    if not stream.closed:
                                        stream.close()
                            deadline = monotonic() + 3
                            while children and not (root / "stderr.json").is_file() and monotonic() < deadline:
                                sleep(.01)


    def test_pipe_cleanup_drains_owned_tail_after_transient_setup_failure(self):
        from unittest.mock import patch

        code = """
import sys
from pathlib import Path
assert sys.stdin.buffer.read() == b""
sys.stdout.buffer.write(b"x" * (256 * 1024))
sys.stdout.buffer.flush()
Path("after-flush").write_text("EOF observed")
"""
        for failing_stream in ("stdin", "stdout"):
            with self.subTest(failing_stream=failing_stream):
                fixture = tempfile.TemporaryDirectory(prefix="mss-pipe-cleanup-tail-")
                self.addCleanup(fixture.cleanup)
                root = Path(fixture.name)
                peer = self.retain_peer(Peer(
                    SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", code],
                                    cwd=root, env=None),
                    root / "stderr.log",
                    configure=False,
                ))
                child = peer.process
                failed_fd = getattr(child, failing_stream).fileno()
                stdout = child.stdout.fileno()
                set_blocking, read = os.set_blocking, os.read
                attempts = []
                received = 0
                stdout_configured = False
                injected = False

                def configure(fd, blocking):
                    nonlocal injected, stdout_configured
                    attempts.append((fd, blocking))
                    if fd == failed_fd and not injected:
                        injected = True
                        raise OSError("synthetic initial Windows pipe failure")
                    set_blocking(fd, blocking)
                    if fd == stdout:
                        stdout_configured = not blocking

                def guarded_read(fd, size):
                    nonlocal received
                    if fd == stdout:
                        self.assertTrue(stdout_configured, "read began before nonblocking setup")
                    chunk = read(fd, size)
                    if fd == stdout:
                        received += len(chunk)
                    return chunk

                with (patch("mss_universal.os.set_blocking", side_effect=configure),
                      patch("mss_universal.os.read", side_effect=guarded_read)):
                    with self.assertRaisesRegex(TransportFailure, "pipes could not be configured"):
                        peer.configure_pipes()
                    count_at_failure = len(attempts)
                    with self.assertRaises(TransportFailure):
                        peer.request("initialize", {})
                    refused_sequence = peer.sequence
                    self.assertEqual(peer.close(deadline=monotonic() + 2), 0)

                self.assertEqual(attempts[count_at_failure:], [(stdout, False)])
                self.assertGreater(received, 0)
                self.assertEqual((root / "after-flush").read_text(), "EOF observed")
                self.assertEqual(child.poll(), 0)
                self.assertTrue(child.stdin.closed and child.stdout.closed)
                self.assertTrue(peer.failed and peer.closing.is_set())
                self.assertEqual(peer.sequence, refused_sequence)
                self.assertEqual(peer.pending, b"")

    def test_stderr_worker_start_failure_retains_process_for_bounded_cleanup(self):
        from unittest.mock import Mock, patch

        for failed_stage in ("construction", "start"):
            for stays_alive in (False, True):
                with self.subTest(failed_stage=failed_stage, stays_alive=stays_alive):
                    code = "import sys,time\nsys.stdin.read()\n" + ("time.sleep(5)\n" if stays_alive else "")
                    with tempfile.TemporaryDirectory(prefix="mss-stderr-start-") as temporary:
                        root = Path(temporary)
                        plan = SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", code],
                                               cwd=root, env=None)
                        start_process = subprocess.Popen
                        children = []
                        failure = RuntimeError("synthetic thread allocation failure")
                        worker = Mock()
                        thread = Mock(return_value=worker)
                        if failed_stage == "construction":
                            thread.side_effect = failure
                        else:
                            worker.start.side_effect = failure

                        def capture_process(*args, **kwargs):
                            owned = start_process(*args, **kwargs)
                            children.append(owned)
                            return owned

                        try:
                            with (patch("mss_universal.subprocess.Popen", side_effect=capture_process),
                                  patch("mss_universal.Thread", thread),
                                  patch("mss_universal.os.set_blocking") as set_blocking):
                                peer = Peer(plan, root / "stderr.log", configure=False)
                                thread.assert_not_called()
                                with self.assertRaisesRegex(TransportFailure, "stderr worker"):
                                    peer.configure_pipes()
                            [owned] = children
                            self.assertIs(peer.process, owned)
                            self.assertIsNone(peer.log_thread)
                            set_blocking.assert_not_called()
                            with patch("mss_universal.write_pipe") as write:
                                with self.assertRaises(TransportFailure):
                                    peer.request("test", {})
                            write.assert_not_called()
                            if stays_alive:
                                with self.assertRaises(ToolFailure) as pending:
                                    peer.close(deadline=monotonic() + 0.1)
                                self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                                self.assertIsNone(owned.poll())
                            else:
                                self.assertEqual(peer.close(deadline=monotonic() + 2), 0)
                                self.assertEqual(owned.poll(), 0)
                            worker.join.assert_not_called()
                            self.assertTrue(all(stream.closed for stream in (owned.stdin, owned.stdout, owned.stderr)))
                            self.assertEqual((root / "stderr.log").read_bytes(), b"")
                            receipt = json.loads((root / "stderr.json").read_bytes())
                            self.assertEqual((receipt["status"], receipt["drained"], receipt["error"]),
                                             ("INCOMPLETE", False, "LOG_THREAD_NOT_STARTED"))
                            self.assertEqual((receipt["observed_bytes"], receipt["written_bytes"]), (0, 0))
                        finally:
                            for owned in children:
                                if owned.poll() is None:
                                    owned.kill()
                                    owned.wait(timeout=3)
                                for stream in (owned.stdin, owned.stdout, owned.stderr):
                                    stream.close()

    def test_close_interrupts_a_backpressured_request(self):
        self.assert_backpressure_interrupted(router_shutdown=False)

    def test_router_shutdown_interrupts_backpressure_before_eof(self):
        self.assert_backpressure_interrupted(router_shutdown=True)

    def assert_backpressure_interrupted(self, *, router_shutdown):
        from unittest.mock import patch

        peer = self.peer(
            "import sys, time\n"
            "from pathlib import Path\n"
            "deadline = time.monotonic() + 6\n"
            "while not Path('drain').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(.01)\n"
            "sys.stdin.read()\n"
        )
        peer.shutdown_event = Event()
        stalled = Event()
        write = os.write
        stdin = peer.process.stdin.fileno()

        def observe_backpressure(fd, data):
            try:
                count = write(fd, data)
            except BlockingIOError:
                if fd == stdin:
                    stalled.set()
                raise
            if fd == stdin and count == 0:
                stalled.set()
            return count

        with patch("mss_universal.os.write", observe_backpressure), ThreadPoolExecutor(2) as pool:
            request = pool.submit(peer.request, "test", {"synthetic": "x" * 150_000}, 10)
            try:
                self.assertTrue(stalled.wait(2), "The native pipe never applied backpressure")
                if router_shutdown:
                    peer.shutdown_event.set()
                    with self.assertRaisesRegex(TransportFailure, "MSS connection is closing"):
                        request.result(timeout=1)
                    self.assertFalse(peer.closing.is_set())
                    self.assertFalse(peer.process.stdin.closed)
                    close = pool.submit(peer.close)
                else:
                    close = pool.submit(peer.close)
                    self.assertTrue(peer.closing.wait(2))
                    with self.assertRaisesRegex(TransportFailure, "no longer usable"):
                        request.result(timeout=1)
            finally:
                (self.fixture_root / "drain").touch()
            self.assertEqual(close.result(timeout=3), 0)
        self.assertEqual(peer.sequence, 1)
        self.assertTrue(peer.process.stdin.closed)
        self.assertEqual(peer.shutdown_event.is_set(), router_shutdown)

    def eof_pair(self, root):
        def child(label, other):
            return self.peer(
                "import sys, time\n"
                "from pathlib import Path\n"
                "sys.stdin.read()\n"
                f"Path({str(root / label)!r}).touch()\n"
                f"other = Path({str(root / other)!r})\n"
                "deadline = time.monotonic() + 2\n"
                "while not other.is_file():\n"
                "    if time.monotonic() >= deadline:\n"
                "        sys.exit(17)\n"
                "    time.sleep(.01)\n"
                "sys.stdout.buffer.write(b'x' * (256 * 1024))\n"
            )

        return child("primary-eof", "auxiliary-eof"), child("auxiliary-eof", "primary-eof")

    def test_router_shutdown_interrupts_sent_input_before_eof(self):
        from contextlib import closing
        import sqlite3
        from unittest.mock import patch

        peer = self.peer("""
import json, sys
from pathlib import Path
status = json.loads(sys.stdin.readline())
assert status["params"]["name"] == "ui__status"
print(json.dumps({"jsonrpc": "2.0", "id": status["id"], "result": {"content": [
    {"type": "text", "text": json.dumps({"pid": 42, "app": "stub.exe", "w": [{"i": 0, "sz": [800, 600]}]})}
]}}), flush=True)
request = json.loads(sys.stdin.readline())
assert request["params"]["name"] == "ui__key"
Path("input-received").touch()
assert sys.stdin.read() == "", "no replay"
Path("eof").touch()
""")
        app_id = "app_" + "c" * 32
        root = self.fixture_root
        app = App("fixture", app_id, root)
        app.peer, app.state = peer, "READY"
        app.launcher_start_attempted = True
        app.native_tools = {"ui__status", "ui__key"}
        app.plan = SimpleNamespace(access="semantic", app_image=root / "stub.exe",
                                   build_id=None, app_sha256="a" * 64)
        app.identity = {"app_pid": 42}
        app.receipt = lambda: {"status": "READY"}

        owner = Store(root / "control.sqlite3", "owner", {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        owner.publish(app_id, {"state": "READY"})
        router = Router.__new__(Router)
        router.apps = {app_id: app}
        router.closed_apps = {}
        router.recent_graceful_closes = deque(maxlen=8)
        router.shared = owner
        router.shutdown_event = peer.shutdown_event = Event()

        with ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(router.run_tool, "mss_ui_key", {"app_id": app_id, "w": 0, "c": "Tab"})
            try:
                deadline = monotonic() + 3
                while not (root / "input-received").is_file() and monotonic() < deadline:
                    sleep(0.01)
                self.assertTrue((root / "input-received").is_file())
                router.begin_shutdown()
                outcome = request.result(timeout=0.8)
            finally:
                if not request.done():
                    peer.closing.set()
        fields = outcome["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertFalse(peer.process.stdin.closed)
        self.assertIsNone(peer.process.poll())
        self.assertFalse((root / "eof").exists())

        with patch.object(app, "read_cleanup_receipt",
                          return_value=({}, {"state": "CLOSED", "reason": "fixture"})):
            self.assertTrue(router.close())
        self.assertEqual(peer.process.poll(), 0)
        self.assertTrue((root / "eof").is_file())
        with closing(sqlite3.connect(owner.path)) as reader:
            receipts = reader.execute("SELECT tool,state,code,effect FROM operations ORDER BY sequence").fetchall()
        self.assertEqual(receipts, [
            ("mss_ui_key", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"),
            ("mss_close_app", "APPLIED", None, "VERIFIED"),
        ])

    def test_native_tool_is_error_flag_preserves_unknown_after_sent_input(self):
        for flag in (None, 0, "", [], {}, "false"):
            with self.subTest(flag=flag):
                peer = self.peer(f"flag = {flag!r}\n" + """
import json, sys

def reply(name, value, **fields):
    request = json.loads(sys.stdin.readline())
    assert request["method"] == "tools/call"
    assert request["params"]["name"] == name
    result = {"content": [{"type": "text", "text": json.dumps(value)}], **fields}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)

reply("ui__status", {"pid": 42, "app": "stub.exe", "w": [{"i": 0, "sz": [800, 600]}]})
reply("ui__key", {"ok": 1}, isError=flag)
assert sys.stdin.read() == "", "no replay"
""")
                root = self.fixture_root
                app_id = "app_" + "c" * 32
                app = App("fixture", app_id, root)
                app.peer, app.state = peer, "READY"
                app.native_tools = {"ui__status", "ui__key"}
                app.plan = SimpleNamespace(access="semantic", app_image=root / "stub.exe",
                                           build_id=None, app_sha256="a" * 64)
                app.identity = {"app_pid": 42}
                app.receipt = lambda: {"status": "READY"}
                identity = {"pid": 1, "birth": 1, "windows_session": 1}
                owner = Store(root / "control.sqlite3", "owner", identity, lambda _: True)
                owner.publish(app_id, {"state": "READY"})
                router = Router.__new__(Router)
                router.apps = {app_id: app}
                router.shared = owner
                args = {"app_id": app_id, "w": 0, "c": "Tab"}
                try:
                    outcome = router.run_tool("mss_ui_key", args)
                    fields = outcome["structuredContent"]
                    self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                                     ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
                    self.assertTrue(outcome["isError"])
                    self.assertTrue(peer.failed)
                    self.assertEqual(app.state, "OUTCOME_UNKNOWN")
                    [receipt] = owner.operations(app_id)
                    self.assertEqual((receipt["operation_id"], receipt["state"], receipt["code"], receipt["effect"]),
                                     (fields["operation_id"], "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
                    with self.assertRaises(SharedError) as fenced:
                        router.run_tool("mss_ui_key", args)
                    self.assertEqual(fenced.exception.code, "OUTCOME_UNKNOWN")
                    self.assertEqual(owner.operations(app_id), [receipt])
                finally:
                    self.assertEqual(peer.close(), 0)

    def test_native_ack_rejects_duplicate_decoded_json_members(self):
        cases = (
            ("outer_flag", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", True),
            ("outer_id", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", True),
            ("inner_ok", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", False),
            ("preflight_status", "FAILED", "TRANSPORT_LOST", True),
            ("valid", "DISPATCHED", "DISPATCHED", False),
        )
        for case, state, code, failed_peer in cases:
            with self.subTest(case=case):
                peer = self.peer(f"case = {case!r}\n" + r"""
import json, sys
from pathlib import Path

methods = []
for line in sys.stdin:
    request = json.loads(line)
    assert request["method"] == "tools/call"
    name = request["params"]["name"]
    methods.append(name)
    if name == "ui__status":
        status = {"pid": 42, "app": "stub.exe", "w": [{"i": 0, "sz": [800, 600]}]}
        body = json.dumps(status)
    else:
        assert name == "ui__key"
        body = r'{"ok": 0, "o\u006b": 1}' if case == "inner_ok" else '{"ok": 1}'

    result = {"content": [{"type": "text", "text": body}], "isError": False}
    response = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})
    if name == "ui__key" and case == "outer_flag":
        assert response.count('"isError": false') == 1
        response = response.replace('"isError": false', r'"isError": true, "is\u0045rror": false')
    if (case, name) in {("outer_id", "ui__key"), ("preflight_status", "ui__status")}:
        assert response.startswith("{")
        response = '{"id": -1,' + response[1:]
    print(response, flush=True)

Path("methods.json").write_text(json.dumps(methods), encoding="utf-8")
""")
                root = self.fixture_root
                app_id = "app_" + "c" * 32
                app = App("fixture", app_id, root)
                app.peer, app.state = peer, "READY"
                app.native_tools = {"ui__status", "ui__key"}
                app.plan = SimpleNamespace(access="semantic", app_image=root / "stub.exe",
                                           build_id=None, app_sha256="a" * 64)
                app.identity = {"app_pid": 42}
                app.receipt = lambda: {"status": "READY"}
                owner = Store(root / "control.sqlite3", "owner",
                              {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
                owner.publish(app_id, {"state": "READY"})
                router = Router.__new__(Router)
                router.apps = {app_id: app}
                router.shared = owner
                args = {"app_id": app_id, "w": 0, "c": "Tab"}
                try:
                    outcome = router.run_tool("mss_ui_key", args)
                    fields = outcome["structuredContent"]
                    self.assertEqual((fields["operation_state"], fields["code"], fields["effect"]),
                                     (state, code, "NOT_VERIFIED"))
                    self.assertIs(outcome["isError"], case != "valid")
                    self.assertIs(peer.failed, failed_peer)
                    self.assertEqual(app.state, "READY" if case == "valid" else code)
                    [receipt] = owner.operations(app_id)
                    self.assertEqual((receipt["operation_id"], receipt["state"], receipt["code"], receipt["effect"]),
                                     (fields["operation_id"], state, code, "NOT_VERIFIED"))
                    if state == "OUTCOME_UNKNOWN":
                        with self.assertRaises(SharedError) as fenced:
                            router.run_tool("mss_ui_key", args)
                        self.assertEqual(fenced.exception.code, "OUTCOME_UNKNOWN")
                        self.assertEqual(owner.operations(app_id), [receipt])
                finally:
                    self.assertEqual(peer.close(), 0)
                methods = json.loads((root / "methods.json").read_bytes())
                self.assertEqual(methods, ["ui__status"] if case == "preflight_status" else ["ui__status", "ui__key"])

    def test_native_tool_is_error_flag_accepts_optional_boolean(self):
        peer = self.peer("""
import json, sys
for extra in ({}, {"isError": False}, {"isError": True}):
    request = json.loads(sys.stdin.readline())
    assert request["method"] == "tools/call"
    result = {"content": [{"type": "text", "text": "fixture"}], **extra}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
assert sys.stdin.read() == ""
""")
        try:
            for extra in ({}, {"isError": False}, {"isError": True}):
                with self.subTest(extra=extra):
                    result = {"content": [{"type": "text", "text": "fixture"}], **extra}
                    self.assertEqual(peer.call("fixture", {}), result)
                    self.assertFalse(peer.failed)
        finally:
            self.assertEqual(peer.close(), 0)

    def test_router_shutdown_releases_request_waiting_on_peer_lock(self):
        peer = self.peer("import sys; assert sys.stdin.read() == ''")
        peer.shutdown_event = Event()
        waiting = Event()
        lock = peer.lock

        def wait_on_held_lock(*args, **kwargs):
            waiting.set()
            return lock.acquire(*args, **kwargs)

        peer.lock = SimpleNamespace(acquire=wait_on_held_lock, release=lock.release)
        with ThreadPoolExecutor(max_workers=1) as executor:
            with lock:
                worker = executor.submit(peer.request, "test", {}, timeout=10)
                self.assertTrue(waiting.wait(1))
                peer.shutdown_event.set()
                try:
                    with self.assertRaises(TransportFailure):
                        worker.result(timeout=0.6)
                finally:
                    if not worker.done():
                        peer.closing.set()
                self.assertEqual(peer.sequence, 0)
                self.assertFalse(peer.process.stdin.closed)

        peer.lock = lock
        self.assertEqual(peer.close(), 0)

    def test_shutdown_interrupts_unpublished_launcher_initialization(self):
        from contextlib import nullcontext
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-stop-unpublished-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        child = """
import json, sys
from pathlib import Path
request = json.loads(sys.stdin.readline())
assert request["method"] == "initialize"
Path("initialization-received").touch()
assert sys.stdin.read() == "", "no further startup RPC or replay"
Path("eof").touch()
"""
        plan = SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", child],
                               cwd=root, env=None, app_image=root / "fixture.exe",
                               build_id=None, app_sha256="a" * 64)
        router = Router.__new__(Router)
        router.root = root
        router.apps, router.closed_apps = {}, {}
        router.pending_memberships = set()
        router.recent_graceful_closes = deque(maxlen=8)
        router.shared = None
        router.shutdown_event = Event()
        router.catalog = SimpleNamespace(launcher_sha256="b" * 64, apps=lambda: [{"profile": "fixture"}],
                                         prepare=lambda *_: nullcontext(plan))
        peers = []

        def observe_peer(*args, **kwargs):
            peer = self.retain_peer(Peer(*args, **kwargs))
            peers.append(peer)
            return peer

        with (patch("mss_universal.Peer", side_effect=observe_peer),
              patch.object(router, "publish") as publish,
              patch.object(App, "read_cleanup_receipt",
                           return_value=({}, {"state": "CLOSED", "reason": "fixture"})),
              ThreadPoolExecutor(max_workers=1) as executor):
            launch = executor.submit(router.run_tool, "mss_launch_app", {"profile": "fixture"})
            try:
                deadline = monotonic() + 3
                while not (root / "initialization-received").is_file() and monotonic() < deadline:
                    sleep(0.01)
                self.assertTrue((root / "initialization-received").is_file())
                self.assertEqual(router.apps, {})
                router.begin_shutdown()
                outcome = launch.result(timeout=1.5)
            finally:
                if not launch.done():
                    for peer in peers:
                        peer.closing.set()

        publish.assert_not_called()
        self.assertTrue(outcome["isError"])
        fields = outcome["structuredContent"]
        self.assertEqual((fields["code"], fields["state"]), ("LAUNCH_FAILED", "FAILED_CLOSED"))
        [peer] = peers
        self.assertIs(peer.shutdown_event, router.shutdown_event)
        self.assertEqual(peer.process.poll(), 0)
        self.assertTrue((root / "eof").is_file())
        self.assertEqual(router.apps, {})
        app_directory = root / fields["app_id"]
        failure = json.loads((app_directory / "launch-failure.json").read_bytes())
        self.assertEqual(failure["error_code"], "CONNECTION_CLOSING")
        self.assertFalse((app_directory / "ownership.json").exists())

    def test_owned_close_delivers_both_eofs_while_draining_both_peers(self):
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-dual-eof-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        app = App("fixture", "app_fixture", root)
        app.peer, app.read_peer = self.eof_pair(root)
        app.state = "READY"
        app.launcher_start_attempted = True
        with (patch.object(app, "receipt", return_value={}),
              patch("mss_universal.cleanup_classification", return_value={"state": "CLOSED", "reason": "fixture"})):
            self.assertEqual(app.close()["state"], "CLOSED")

        self.assertTrue((root / "primary-eof").is_file())
        self.assertTrue((root / "auxiliary-eof").is_file())
        for peer in (app.peer, app.read_peer):
            self.assertEqual(peer.process.returncode, 0)
            self.assertTrue(peer.process.stdin.closed)
            self.assertTrue(peer.process.stdout.closed)

    def test_router_shutdown_delivers_neighbor_eof_while_the_first_app_waits(self):
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-shutdown-independent-apps-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        database = root / "control.sqlite3"
        identity = {"pid": 1, "birth": 1, "windows_session": 1}
        owner = Store(database, "owner", identity, lambda _: True)
        observer = Store(database, "observer", identity | {"pid": 2}, lambda _: True)
        first = App("fixture", "app_" + "a" * 32, root / "first")
        neighbor = App("fixture", "app_" + "b" * 32, root / "neighbor")
        neighbor_eof = root / "neighbor-eof"
        first.peer = self.peer(
            "import sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            f"neighbor = Path({str(neighbor_eof)!r})\n"
            "deadline = time.monotonic() + 2\n"
            "while not neighbor.is_file() and time.monotonic() < deadline:\n"
            "    time.sleep(.01)\n"
            "raise SystemExit(17 if neighbor.is_file() else 18)\n"
        )
        neighbor.peer = self.peer(
            "import sys\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            f"Path({str(neighbor_eof)!r}).touch()\n"
        )
        for app in (first, neighbor):
            app.directory.mkdir()
            app.state = "READY"
            app.launcher_start_attempted = True
            owner.publish(app.app_id, {"profile": "fixture", "state": "READY"})
        router = Router.__new__(Router)
        router.apps = {app.app_id: app for app in (first, neighbor)}
        router.closed_apps = {}
        router.recent_graceful_closes = deque(maxlen=8)
        router.shared = owner
        router.begin_shutdown()
        observed_before_retirement = []
        retire = owner.retire_connection

        def retire_after_cleanup():
            observed_before_retirement.append([
                (app.peer.process.poll(), app.state, owner.operations(app.app_id))
                for app in (first, neighbor)
            ])
            return retire()

        with (patch.object(first.peer, "close", wraps=first.peer.close) as first_close,
              patch.object(neighbor.peer, "close", wraps=neighbor.peer.close) as neighbor_close,
              patch.object(first, "read_cleanup_receipt", side_effect=ToolFailure(
                  "IDENTITY_UNVERIFIED", "Fixture has no qualified exit receipt.")),
              patch.object(neighbor, "read_cleanup_receipt",
                           return_value=({}, {"state": "CLOSED", "reason": "fixture"})),
              patch.object(owner, "retire_connection", side_effect=retire_after_cleanup) as retirement):
            self.assertFalse(router.close())

        first_close.assert_called_once()
        neighbor_close.assert_called_once()
        retirement.assert_called_once_with()
        self.assertEqual(len(observed_before_retirement), 1)
        first_observed, other_observed = observed_before_retirement[0]
        first_exit, first_state, first_tickets = first_observed
        other_exit, other_state, other_tickets = other_observed
        self.assertEqual((first_exit, first_state), (17, "CLEANUP_PENDING"))
        self.assertEqual((other_exit, other_state), (0, "CLOSED"))
        self.assertEqual([(row["state"], row["code"]) for row in first_tickets],
                         [("FAILED", "CLEANUP_PENDING")])
        self.assertEqual([(row["state"], row["effect"]) for row in other_tickets],
                         [("APPLIED", "VERIFIED")])
        self.assertTrue(all(app.peer.process.stdin.closed for app in (first, neighbor)))
        self.assertEqual(set(router.apps), {first.app_id})
        self.assertEqual(observer.app(first.app_id)["state"], "OWNER_LOST")
        self.assertEqual(observer.app(neighbor.app_id)["state"], "CLOSED")

    def test_shutdown_isolates_row_local_sqlite_recovery_failure(self):
        from contextlib import closing
        import sqlite3
        from threading import RLock
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-recovery-isolation-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        database = root / "control.sqlite3"
        identity = {"pid": 1, "birth": 1, "windows_session": 1}
        owner = Store(database, "owner", identity, lambda _: True)
        first = App("fixture", "app_" + "a" * 32, root / "first")
        neighbor = App("fixture", "app_" + "b" * 32, root / "neighbor")
        router = Router.__new__(Router)
        router.apps = {app.app_id: app for app in (first, neighbor)}
        router.closed_apps = {}
        router.recent_graceful_closes = deque(maxlen=8)
        router.shared = owner
        router.operation_recovery_lock = RLock()
        router.pending_operation_recovery = {}
        for app in (first, neighbor):
            app.directory.mkdir()
            app.state = "READY"
            app.launcher_start_attempted = True
            eof = app.directory / "eof"
            app.peer = self.peer(
                "import sys\n"
                "from pathlib import Path\n"
                "assert sys.stdin.read() == '', 'no replay'\n"
                f"Path({str(eof)!r}).touch()\n"
            )
            owner.publish(app.app_id, {"profile": "fixture", "state": "READY"})
            ticket = owner.enqueue(app.app_id, "mss_ui_key")
            operation_id = ticket["operation_id"]
            self.assertEqual(owner.wait_turn(operation_id)["state"], "RUNNING")
            expected = (app.app_id, ticket["tool"], ticket["sequence"], owner.connection_id)
            router.pending_operation_recovery[operation_id] = (expected, True, False)
        first_id, neighbor_id = router.pending_operation_recovery
        first_recovery = router.pending_operation_recovery[first_id]
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE fixture_failed_recovery (operation_id TEXT NOT NULL)")
            db.execute("INSERT INTO fixture_failed_recovery VALUES (?)", (first_id,))
            db.execute("""
                CREATE TRIGGER fixture_block_recovery BEFORE UPDATE ON operations
                WHEN NEW.code = 'COORDINATION_UNAVAILABLE'
                  AND OLD.operation_id = (SELECT operation_id FROM fixture_failed_recovery)
                BEGIN SELECT RAISE(ABORT, 'fixture row-specific failure'); END
            """)

        def close_with_fixture_deadline(name, args):
            self.assertEqual(name, "mss_close_app")
            self.assertEqual(args["queue_timeout_ms"], 30000)
            return run_tool(name, args | {"queue_timeout_ms": 1000})

        run_tool = router.run_tool
        recover_operation = owner.recover_operation
        failures = []

        def record_recovery(operation_id, **options):
            try:
                return recover_operation(operation_id, **options)
            except sqlite3.IntegrityError as error:
                failures.append((operation_id, error.sqlite_errorcode))
                raise

        router.begin_shutdown()
        try:
            with (patch.object(router, "run_tool", side_effect=close_with_fixture_deadline),
                  patch.object(owner, "recover_operation", side_effect=record_recovery) as recover,
                  patch.object(first.peer, "close", wraps=first.peer.close) as first_close,
                  patch.object(neighbor.peer, "close", wraps=neighbor.peer.close) as neighbor_close,
                  patch.object(neighbor, "read_cleanup_receipt",
                               return_value=({}, {"state": "CLOSED", "reason": "fixture"}))):
                self.assertFalse(router.close())

            self.assertTrue((neighbor.directory / "eof").is_file(), "Unrelated owned app did not receive EOF.")
            self.assertEqual(neighbor.peer.process.poll(), 0)
            self.assertEqual(neighbor.state, "CLOSED")
            neighbor_close.assert_called_once()
            first_close.assert_not_called()
            self.assertIsNone(first.peer.process.poll())
            self.assertFalse(first.peer.process.stdin.closed)
            self.assertFalse((first.directory / "eof").exists())
            self.assertEqual(router.pending_operation_recovery, {first_id: first_recovery})
            self.assertEqual(failures, [(first_id, sqlite3.SQLITE_CONSTRAINT_TRIGGER)])
            self.assertEqual([call.args[0] for call in recover.call_args_list], [first_id, neighbor_id])
            for call in recover.call_args_list:
                self.assertGreater(call.kwargs["timeout"], 0)
                self.assertLessEqual(call.kwargs["timeout"], 0.25)
            self.assertTrue(owner.retirement_confirmed(timeout=1))
            with closing(sqlite3.connect(database)) as db:
                rows = db.execute("SELECT app_id,tool,state,code,effect FROM operations ORDER BY sequence").fetchall()
            self.assertCountEqual(rows, [
                (first.app_id, "mss_ui_key", "OUTCOME_UNKNOWN", "CALLER_LOST", "OUTCOME_UNKNOWN"),
                (first.app_id, "mss_close_app", "CANCELLED", "DEADLINE_EXPIRED", "NOT_VERIFIED"),
                (neighbor.app_id, "mss_ui_key", "OUTCOME_UNKNOWN", "COORDINATION_UNAVAILABLE", "OUTCOME_UNKNOWN"),
                (neighbor.app_id, "mss_close_app", "APPLIED", None, "VERIFIED"),
            ])
        finally:
            # Release the test's own pipes after recording the Router outcome.
            for app in (first, neighbor):
                if not app.peer.process.stdin.closed:
                    self.assertEqual(app.peer.close(deadline=monotonic() + 3), 0)

    def test_shutdown_isolates_a_malformed_close_admission(self):
        from contextlib import closing
        import sqlite3
        from threading import RLock
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-shutdown-admission-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        database = root / "control.sqlite3"
        identity = {"pid": 1, "birth": 1, "windows_session": 1}
        owner = Store(database, "owner", identity, lambda _: True)
        history_id = "app_" + "b" * 32
        owner.publish(history_id, {"profile": "fixture", "state": "READY"})
        malformed = owner.enqueue(history_id, "mss_close_app", timeout_ms=60000)
        healthy = owner.enqueue(history_id, "mss_close_app", timeout_ms=60000)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE operations SET deadline=? WHERE operation_id=?",
                       ("fixture-malformed", malformed["operation_id"]))

        owned = App("fixture", "app_" + "a" * 32, root / "owned")
        owned.directory.mkdir()
        owned.state = "READY"
        owned.launcher_start_attempted = True
        eof = root / "owned-eof"
        owned.peer = self.peer(
            "import sys\n"
            "from pathlib import Path\n"
            "assert not sys.stdin.read()\n"
            f"Path({str(eof)!r}).touch()\n"
        )
        owner.publish(owned.app_id, {"profile": "fixture", "state": "READY"})
        router = Router.__new__(Router)
        router.apps = {owned.app_id: owned}
        router.closed_apps = {}
        router.recent_graceful_closes = deque(maxlen=8)
        router.shared = owner
        router.operation_recovery_lock = RLock()
        router.pending_close_admissions = {
            ticket["operation_id"]: (history_id, ticket["sequence"])
            for ticket in (malformed, healthy)
        }
        router.begin_shutdown()
        with patch.object(owned, "read_cleanup_receipt",
                          return_value=({}, {"state": "CLOSED", "reason": "fixture"})):
            self.assertFalse(router.close())

        self.assertEqual(set(router.pending_close_admissions), {malformed["operation_id"]})
        self.assertTrue(eof.is_file())
        self.assertEqual(owned.peer.process.poll(), 0)
        self.assertEqual(owned.state, "CLOSED")
        self.assertTrue(owner.retirement_confirmed(timeout=1))
        with closing(sqlite3.connect(database)) as db:
            history = db.execute(
                "SELECT operation_id, state, code, effect, deadline FROM operations "
                "WHERE app_id=? ORDER BY sequence", (history_id,)
            ).fetchall()
            owned_receipts = db.execute(
                "SELECT tool, state, effect FROM operations WHERE app_id=?", (owned.app_id,)
            ).fetchall()
        self.assertEqual(history, [
            (malformed["operation_id"], "CANCELLED", "CALLER_LOST", "NOT_VERIFIED", "fixture-malformed"),
            (healthy["operation_id"], "CANCELLED", "COORDINATION_UNAVAILABLE", "NOT_APPLIED", healthy["deadline"]),
        ])
        self.assertEqual(owned_receipts, [("mss_close_app", "APPLIED", "VERIFIED")])

    def test_pending_membership_shutdown_does_not_delay_owned_eof(self):
        import sqlite3
        from threading import RLock
        from unittest.mock import patch

        for release_fails in (False, True):
            with self.subTest(release_fails=release_fails):
                fixture = tempfile.TemporaryDirectory(prefix="mss-shutdown-pending-neighbor-")
                self.addCleanup(fixture.cleanup)
                root = Path(fixture.name)
                identity = {"pid": 10, "birth": 1, "windows_session": 1}
                database = root / "control.sqlite3"
                store = Store(database, "closing", identity, lambda _: True)
                foreign = Store(database, "foreign", identity | {"pid": 11}, lambda _: True)
                neighbor = Store(database, "neighbor", identity | {"pid": 12}, lambda _: True)
                pending = "app_" + "b" * 32
                foreign.publish(pending, {"state": "READY"})
                foreign.share(pending, "read")
                store.attach(pending)
                neighbor.attach(pending)

                owned = App("fixture", "app_" + "a" * 32, root / "owned")
                owned.directory.mkdir()
                owned.state = "READY"
                owned.launcher_start_attempted = True
                eof = root / "owned-eof"
                owned.peer = self.peer(
                    "import sys\n"
                    "from pathlib import Path\n"
                    "assert not sys.stdin.read()\n"
                    f"Path({str(eof)!r}).touch()\n"
                )
                store.publish(owned.app_id, {"profile": "fixture", "state": "READY"})
                router = Router.__new__(Router)
                router.apps = {owned.app_id: owned}
                router.closed_apps = {}
                router.recent_graceful_closes = deque(maxlen=8)
                router.pending_memberships = {pending}
                router.apps_lock = RLock()
                router.shared = store
                router.begin_shutdown()

                checking_membership = Event()
                release_check = Event()
                owned_finished = Event()
                membership = store.attachment_membership
                detach_membership = store.detach
                close_owned = router.close_app_for_shutdown
                retire_connection = store.retire_connection
                receipts_before_retirement = []

                def retire_after_both():
                    receipts_before_retirement.extend(store.operations(owned.app_id))
                    retire_connection()

                def wait_before_read(app_id):
                    checking_membership.set()
                    if not release_check.wait(10):
                        raise sqlite3.OperationalError("fixture membership wait expired")
                    return membership(app_id)

                def detach_pending(app_id, *, timeout):
                    if release_fails:
                        raise sqlite3.OperationalError("fixture leaves membership active")
                    return detach_membership(app_id, timeout=timeout)

                def record_owner_close(app):
                    result = close_owned(app)
                    owned_finished.set()
                    return result

                with (patch.object(store, "attachment_membership", side_effect=wait_before_read),
                      patch.object(store, "detach", side_effect=detach_pending) as detach,
                      patch.object(router, "close_app_for_shutdown", side_effect=record_owner_close),
                      patch.object(owned, "read_cleanup_receipt",
                                   return_value=({}, {"state": "CLOSED", "reason": "fixture"})),
                      patch.object(store, "retire_connection", side_effect=retire_after_both) as retirement,
                      ThreadPoolExecutor(max_workers=1) as caller):
                    result = caller.submit(router.close)
                    try:
                        self.assertTrue(checking_membership.wait(4))
                        finished_before_release = owned_finished.wait(3)
                        eof_before_release = eof.is_file()
                        retirement.assert_not_called()
                    finally:
                        release_check.set()
                    self.assertEqual(result.result(timeout=6), not release_fails)
                self.assertTrue(finished_before_release, "Pending membership delayed owned cleanup")
                self.assertTrue(eof_before_release)
                self.assertEqual(owned.peer.process.poll(), 0)
                self.assertEqual(owned.state, "CLOSED")
                detach.assert_called_once_with(pending, timeout=0.25)
                retirement.assert_called_once_with()
                self.assertEqual(router.pending_memberships, {pending} if release_fails else set())
                self.assertEqual(foreign.app(pending)["state"], "READY")
                self.assertEqual({row["connection_id"] for row in foreign.participants(pending)["participants"]},
                                 {"foreign", "neighbor"})
                [receipt] = receipts_before_retirement
                self.assertEqual((receipt["state"], receipt["effect"]), ("APPLIED", "VERIFIED"))

    def test_participant_detach_delivers_both_eofs_without_affecting_other_work(self):
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-participant-dual-eof-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        database = root / "control.sqlite3"
        identity = {"pid": 1, "birth": 1, "windows_session": 1}
        owner = Store(database, "owner", identity, lambda _: True)
        member = Store(database, "member", identity | {"pid": 2}, lambda _: True)
        first_id, neighbor_id = "app_fixture", "app_neighbor"
        for app_id in (first_id, neighbor_id):
            owner.publish(app_id, {"profile": "fixture", "state": "READY"})
            owner.share(app_id, "control")
            member.attach(app_id)
        selected = member.enqueue(first_id, "mss_ui_key", timeout_ms=30000)
        owner_work = owner.enqueue(first_id, "mss_ui_key", timeout_ms=30000)
        neighbor_work = member.enqueue(neighbor_id, "mss_ui_key", timeout_ms=30000)

        app = App("fixture", first_id, root / first_id)
        primary, reader = self.eof_pair(root)
        self.assertNotEqual(primary.process.pid, reader.process.pid)
        app.participant, app.state = True, "READY"
        app.peer, app.read_peer = primary, reader
        router = Router.__new__(Router)
        router.initialized = True
        router.apps = {first_id: app}
        router.pending_memberships = set()
        router.store = lambda: member

        def detach():
            return router.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "mss_detach_app", "arguments": {"app_id": first_id}},
            })["result"]

        membership_started, release_membership = Event(), Event()
        detach_membership = member.detach

        def hold_membership_write(app_id):
            membership_started.set()
            if not release_membership.wait(10):
                raise RuntimeError("Fixture did not release the membership write")
            return detach_membership(app_id)

        def close_after_membership_starts(close):
            def close_client(*, deadline):
                if not membership_started.wait(4):
                    raise ToolFailure("CLEANUP_PENDING", "Membership release did not start")
                return close(deadline=deadline)
            return close_client

        with (patch.object(primary, "close", side_effect=close_after_membership_starts(primary.close)) as primary_close,
              patch.object(reader, "close", side_effect=close_after_membership_starts(reader.close)) as reader_close,
              patch("mss_universal.PEER_CLOSE_TIMEOUT", 6),
              patch.object(member, "detach", side_effect=hold_membership_write) as membership,
              ThreadPoolExecutor(max_workers=1) as caller):
            pending = caller.submit(detach)
            try:
                self.assertTrue(membership_started.wait(4), "Detach did not attempt membership release")
                deadline = monotonic() + 3
                for client in (primary, reader):
                    try:
                        code = client.process.wait(timeout=max(0, deadline - monotonic()))
                    except subprocess.TimeoutExpired:
                        self.fail("Owned client did not finish EOF while membership release was paused")
                    self.assertEqual(code, 0)
                self.assertFalse(pending.done(), "Detach replied without confirming membership release")
                with self.assertRaises(ToolFailure) as inaccessible:
                    router.get_app(first_id)
                self.assertEqual(inaccessible.exception.code, "CLEANUP_PENDING")
                self.assertIsNone(member.attachment_membership(first_id))
            finally:
                release_membership.set()
            result = pending.result(timeout=8)
            self.assertFalse(result["isError"], result)
            self.assertEqual(result["structuredContent"],
                             {"app_id": first_id, "state": "DETACHED", "app_closed": False})
            self.assertEqual(detach()["structuredContent"]["code"], "UNKNOWN_APP")
            for close in (primary_close, reader_close):
                close.assert_called_once()
            self.assertEqual(primary_close.call_args.kwargs["deadline"], reader_close.call_args.kwargs["deadline"])
            membership.assert_called_once_with(first_id)

        for label, peer in (("primary-eof", primary), ("auxiliary-eof", reader)):
            self.assertTrue((root / label).is_file())
            self.assertEqual(peer.process.poll(), 0)
            self.assertTrue(peer.process.stdin.closed)
            self.assertTrue(peer.process.stdout.closed)
        with self.assertRaises(SharedError) as released:
            member.attachment_membership(first_id)
        self.assertEqual(released.exception.code, "NOT_ATTACHED")
        self.assertIsNone(member.attachment_membership(neighbor_id))
        receipt = owner.operation(first_id, selected["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"]), ("CANCELLED", "DETACHED"))
        self.assertIsNone(receipt["started_at"])
        self.assertEqual(owner.operation(first_id, owner_work["operation_id"])["state"], "QUEUED")
        self.assertEqual(owner.operation(neighbor_id, neighbor_work["operation_id"])["state"], "QUEUED")
        self.assertTrue(all(owner.app(owned)["state"] == "READY" for owned in (first_id, neighbor_id)))

    def test_owned_close_does_not_wait_for_auxiliary_lock_before_primary_eof(self):
        from unittest.mock import patch

        primary = self.peer("import sys; sys.stdin.read()")
        auxiliary = self.peer("import sys; sys.stdin.read()")
        app = App("fixture", "app_fixture", self.fixture_root)
        app.peer, app.read_peer = primary, auxiliary
        app.state = "READY"
        app.launcher_start_attempted = True
        with (auxiliary.lock, patch("mss_universal.PEER_CLOSE_TIMEOUT", 1.5),
              patch.object(app, "receipt", return_value={}),
              patch("mss_universal.cleanup_classification", return_value={"state": "CLOSED", "reason": "fixture"}),
              patch.object(primary, "close", wraps=primary.close) as primary_close,
              patch.object(auxiliary, "close", wraps=auxiliary.close) as auxiliary_close):
            with self.assertRaisesRegex(ToolFailure, "AUXILIARY_EXIT_UNCONFIRMED"):
                app.close()

            self.assertEqual(app.state, "CLEANUP_PENDING")
            self.assertTrue(primary.process.stdin.closed)
            self.assertEqual(primary.process.poll(), 0)
            self.assertIsNone(auxiliary.process.poll())
            self.assertFalse(auxiliary.process.stdin.closed)
            self.assertEqual(app.reconcile_cleanup()["state"], "CLEANUP_PENDING")
            primary_close.assert_called_once()
            auxiliary_close.assert_called_once()
            self.assertEqual(primary_close.call_args.kwargs["deadline"],
                             auxiliary_close.call_args.kwargs["deadline"])

    def test_peer_close_keeps_exit_after_stderr_warning_fails(self):
        from unittest.mock import Mock, patch

        entered, release = Event(), Event()

        def delay_drain(*args):
            entered.set()
            release.wait(8)
            drain_peer_stderr(*args)

        with patch("mss_universal.drain_peer_stderr", delay_drain):
            peer = self.peer("import sys; assert not sys.stdin.buffer.read(); sys.exit(19)")
        warning = Mock()
        warning.write.side_effect = BrokenPipeError("fixture diagnostic pipe closed")
        try:
            self.assertTrue(entered.wait(2))
            with patch.object(sys, "stderr", warning):
                self.assertEqual(peer.close(deadline=monotonic() + 3), 19)
            self.assertEqual(peer.process.poll(), 19)
            self.assertTrue(peer.process.stdin.closed and peer.process.stdout.closed)
            self.assertTrue(peer.log_thread.is_alive())
            self.assertFalse((self.fixture_root / "stderr.json").exists())
            warning.write.assert_called_once()
        finally:
            release.set()
            peer.log_thread.join(timeout=3)
        self.assertFalse(peer.log_thread.is_alive())
        receipt = json.loads((self.fixture_root / "stderr.json").read_bytes())
        self.assertTrue(receipt["drained"])

    def test_peer_close_keeps_exit_or_timeout_when_stderr_receipt_warning_fails(self):
        from io import StringIO
        from unittest.mock import Mock, patch

        for mode, stays_live in (("broken", False), ("broken", True), ("absent", False)):
            with self.subTest(mode=mode, stays_live=stays_live):
                delay = "time.sleep(6)\n" if stays_live else ""
                peer = self.peer(
                    "import sys,time\nassert not sys.stdin.buffer.read()\n" + delay + "sys.exit(19)\n",
                    configure=False,
                )
                evidence = self.fixture_root / "stderr.json"
                original = b"previous fixture diagnostic"
                evidence.write_bytes(original)
                warning = Mock() if mode == "broken" else None
                if warning is not None:
                    warning.write.side_effect = BrokenPipeError("fixture diagnostic pipe closed")
                replies = StringIO()
                with patch.object(sys, "stderr", warning), patch.object(sys, "stdout", replies):
                    if stays_live:
                        with self.assertRaises(ToolFailure) as pending:
                            peer.close(deadline=monotonic() + 0.2)
                        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                        self.assertIsInstance(pending.exception.__cause__, subprocess.TimeoutExpired)
                        self.assertIsNone(peer.process.poll())
                    else:
                        self.assertEqual(peer.close(deadline=monotonic() + 3), 19)
                        self.assertEqual(peer.process.poll(), 19)

                self.assertEqual(replies.getvalue(), "")
                if warning is not None:
                    warning.write.assert_called_once()
                self.assertEqual(evidence.read_bytes(), original)
                self.assertTrue(all(stream.closed for stream in
                                    (peer.process.stdin, peer.process.stdout, peer.process.stderr)))

    def test_peer_close_preserves_process_result_after_stdout_close_error(self):
        from io import StringIO
        from unittest.mock import patch

        for stays_live in (False, True):
            with self.subTest(stays_live=stays_live):
                delay = "time.sleep(8)\n" if stays_live else ""
                peer = self.peer(
                    "import sys,time\nassert not sys.stdin.buffer.read()\n" + delay + "sys.exit(23)\n",
                )
                stdout = peer.process.stdout
                close_stream = stdout.close

                def close_then_fail():
                    close_stream()
                    raise OSError("injected stdout pipe close failure")

                diagnostics, replies = StringIO(), StringIO()
                with (patch.object(stdout, "close", side_effect=close_then_fail) as close,
                      patch.object(sys, "stderr", diagnostics), patch.object(sys, "stdout", replies)):
                    if stays_live:
                        with self.assertRaises(ToolFailure) as pending:
                            peer.close(deadline=monotonic() + 0.2)
                        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                        self.assertIsInstance(pending.exception.__cause__, subprocess.TimeoutExpired)
                        self.assertIsNone(peer.process.poll())
                    else:
                        self.assertEqual(peer.close(deadline=monotonic() + 3), 23)
                        self.assertEqual(peer.process.poll(), 23)
                    close.assert_called_once_with()
                self.assertTrue(peer.process.stdin.closed)
                self.assertTrue(stdout.closed)
                self.assertEqual(replies.getvalue(), "")
                self.assertIn("Peer stdout close failed.", diagnostics.getvalue())


    def test_peer_close_observes_exit_after_stdout_drain_error(self):
        from io import StringIO
        from unittest.mock import patch

        for stays_live in (False, True):
            with self.subTest(stays_live=stays_live):
                gate = "allow-exit" if stays_live else "read-fault"
                peer = self.peer(f"""
import sys, time
from pathlib import Path

assert not sys.stdin.buffer.read()
deadline = time.monotonic() + 8
while not Path({gate!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
sys.exit(23 if Path({gate!r}).exists() else 7)
""")
                root = self.fixture_root
                stdout = peer.process.stdout
                descriptor = stdout.fileno()
                read = os.read
                read_faults = []

                def fail_stdout(fd, size):
                    if fd != descriptor:
                        return read(fd, size)
                    self.assertTrue(peer.process.stdin.closed)
                    read_faults.append(fd)
                    (root / "read-fault").touch()
                    raise OSError("injected stdout drain failure")

                real_wait = peer.process.wait

                def wait_after_output_close(*, timeout):
                    self.assertTrue(stdout.closed, "Retire unreadable stdout before waiting")
                    return real_wait(timeout=timeout)

                diagnostics, replies = StringIO(), StringIO()
                with (patch("mss_universal.os.read", side_effect=fail_stdout),
                      patch.object(stdout, "close", wraps=stdout.close) as close,
                      patch.object(peer.process, "wait", side_effect=wait_after_output_close),
                      patch.object(sys, "stderr", diagnostics), patch.object(sys, "stdout", replies)):
                    if stays_live:
                        with self.assertRaises(ToolFailure) as pending:
                            peer.close(deadline=monotonic() + 0.25)
                        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                        self.assertIsInstance(pending.exception.__cause__, subprocess.TimeoutExpired)
                        self.assertIsNone(peer.process.poll())
                    else:
                        self.assertEqual(peer.close(deadline=monotonic() + 3), 23)
                        self.assertEqual(peer.process.poll(), 23)
                    close.assert_called_once_with()

                self.assertEqual(read_faults, [descriptor])
                self.assertTrue(stdout.closed)
                self.assertEqual(replies.getvalue(), "")
                self.assertIn("Peer stdout drain failed.", diagnostics.getvalue())
                if stays_live:
                    (root / "allow-exit").touch()
                    self.assertEqual(peer.process.wait(timeout=3), 23)

    def test_peer_close_observes_process_result_after_stdin_close_error(self):
        from io import StringIO
        from unittest.mock import patch

        for case in ("exit", "timeout", "open"):
            with self.subTest(case=case):
                delay = "time.sleep(8)\n" if case == "timeout" else ""
                peer = self.peer(
                    "import sys,time\nassert not sys.stdin.buffer.read()\n"
                    "sys.stdout.buffer.write(b'x' * (256 * 1024))\nsys.stdout.flush()\n"
                    + delay + "sys.exit(23)\n",
                )
                stdin = peer.process.stdin
                close_stream = stdin.close

                def fail_close():
                    if case != "open":
                        close_stream()
                    raise OSError("injected stdin pipe close failure")

                diagnostics, replies = StringIO(), StringIO()
                with (patch.object(stdin, "close", side_effect=fail_close) as close,
                      patch.object(sys, "stderr", diagnostics), patch.object(sys, "stdout", replies)):
                    if case == "exit":
                        self.assertEqual(peer.close(deadline=monotonic() + 3), 23)
                        self.assertEqual(peer.process.poll(), 23)
                    else:
                        with self.assertRaises(ToolFailure) as pending:
                            peer.close(deadline=monotonic() + 0.2)
                        self.assertEqual(pending.exception.code, "CLEANUP_PENDING")
                        cause = subprocess.TimeoutExpired if case == "timeout" else OSError
                        self.assertIsInstance(pending.exception.__cause__, cause)
                        self.assertIsNone(peer.process.poll())
                    close.assert_called_once_with()
                self.assertEqual(stdin.closed, case != "open")
                self.assertTrue(peer.process.stdout.closed)
                self.assertEqual(replies.getvalue(), "")
                if case != "open":
                    self.assertIn("Peer stdin close failed.", diagnostics.getvalue())

    def test_stderr_limit_keeps_native_reply_and_eof(self):
        peer = self.peer(
            "import json, sys\n"
            "req = json.loads(sys.stdin.readline())\n"
            "sys.stderr.buffer.write(b'x' * (2 * 1024 * 1024 + 777))\n"
            "print(json.dumps(dict(jsonrpc='2.0', id=req['id'], result={'ok': True})))\n"
            "sys.stdin.read()\n"
        )
        self.assertEqual(peer.request("test", {}, timeout=5), {"ok": True})
        self.assertEqual(peer.close(), 0)
        evidence = self.fixture_root / "stderr.log"
        self.assertEqual(evidence.read_bytes(), b"x" * (2 * 1024 * 1024))
        receipt = json.loads(evidence.with_suffix(".json").read_bytes())
        self.assertEqual(receipt, {
            "status": "TRUNCATED_BY_LIMIT",
            "limit_bytes": 2 * 1024 * 1024,
            "observed_bytes": 2 * 1024 * 1024 + 777,
            "written_bytes": 2 * 1024 * 1024,
            "discarded_by_limit_bytes": 777,
            "drained": True,
            "error": None,
        })

    def test_stderr_disk_write_failure_still_drains_and_is_not_complete(self):
        class FailedSink:
            def write(self, _payload):
                raise OSError("synthetic unavailable log")
            def close(self):
                pass

        from io import BytesIO
        from unittest.mock import patch

        fixture = tempfile.TemporaryDirectory(prefix="mss-peer-stderr-error-")
        self.addCleanup(fixture.cleanup)
        log = Path(fixture.name) / "stderr.log"
        source = BytesIO(b"a" * 65537)
        with patch("mss_universal.MAX_PEER_STDERR_BYTES", 5):
            drain_peer_stderr(source, FailedSink(), log)
        self.assertTrue(source.closed)
        self.assertEqual(json.loads(log.with_suffix(".json").read_bytes()), {
            "status": "INCOMPLETE", "limit_bytes": 5, "observed_bytes": 65537,
            "written_bytes": 0, "discarded_by_limit_bytes": 65532,
            "drained": True, "error": "LOG_WRITE_FAILED",
        })

    def test_oversize_reply_releases_buffer_before_peer_exit(self):
        from unittest.mock import patch

        limit = 4096
        peer = self.peer(
            "import sys\n"
            "assert sys.stdin.buffer.readline()\n"
            f"sys.stdout.buffer.write(b'x' * {limit + 1})\n"
            "sys.stdout.buffer.flush()\n"
            "sys.exit(17 if sys.stdin.buffer.read() else 0)\n"
        )
        with patch("mss_universal.MAX_REPLY", limit):
            with self.assertRaisesRegex(TransportFailure, "response exceeds its limit"):
                peer.request("test", {}, timeout=3)
            self.assertTrue(peer.failed)
            self.assertIsNone(peer.process.poll())
            buffered = len(peer.pending)
            with self.assertRaisesRegex(TransportFailure, "transport is no longer usable"):
                peer.request("test", {}, timeout=0.2)
        self.assertEqual(peer.close(deadline=monotonic() + 3), 0)
        self.assertTrue(peer.process.stdin.closed)
        self.assertTrue(peer.process.stdout.closed)
        self.assertEqual(buffered, 0)

    def test_response_timeout_discards_late_reply_and_closes_by_eof(self):
        peer = self.peer(
            "import sys, time; sys.stdin.readline(); time.sleep(.3); "
            "print('{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}'); sys.stdin.read()"
        )
        with self.assertRaises(TransportFailure):
            peer.request("test", {}, timeout=0.08)
        with self.assertRaises(TransportFailure):
            peer.request("test", {}, timeout=1)
        self.assertEqual(peer.close(), 0)
        self.assertTrue(peer.process.stdout.closed)

    def test_router_closes_if_mcp_client_never_reads_replies(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-output-test-")
        self.addCleanup(fixture.cleanup)
        env = dict(os.environ, MSS_DATA_ROOT=fixture.name)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        with subprocess.Popen([sys.executable, "-I", "-B", str(script)], cwd=fixture.name,
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                initialize = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
                listing = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
                child.stdin.write(initialize + listing * 12)
                child.stdin.flush()
                self.assertEqual(child.wait(timeout=6), 1)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)

    def test_router_eof_drops_unsent_responses_and_drains_started_frames(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-output-eof-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        source = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = """
import json, os, runpy, sys
from pathlib import Path
from threading import Event, current_thread

source, mode = sys.argv[1:]
del sys.argv[1:]
sys.path.insert(0, str(Path(source).parent))
module = runpy.run_path(source)
router_type = module["Router"]
original_write = os.write
original_begin = router_type.begin_shutdown
original_close = router_type.close
original_handle = router_type.handle
stopping = Event()
progress = {"after_eof": 0, "prefix": 0}
blocked = Path("blocked")

def backpressure(fd, data):
    if fd != sys.stdout.fileno():
        return original_write(fd, data)
    if mode.startswith("synchronous_"):
        if b'"id":2,' not in data.tobytes():
            return original_write(fd, data)
        blocked.touch()
        return 0
    if not current_thread().name.startswith("mss-request"):
        return original_write(fd, data)
    if mode != "unsent" and not progress["prefix"]:
        progress["prefix"] = original_write(fd, data[:1])
        return progress["prefix"]
    blocked.touch()
    if stopping.is_set():
        progress["after_eof"] += 1
        if mode in {"drains", "output_lock"}:
            return original_write(fd, data)
    return 0

def handle(router, message, **kwargs):
    response = original_handle(router, message, **kwargs)
    if mode == "output_lock" and message.get("id") == 3:
        Path("waiting").touch()
    return response

def begin(router):
    original_begin(router)
    stopping.set()

def close(router):
    cleaned = original_close(router)
    Path("teardown.json").write_text(json.dumps(progress | {"cleaned": cleaned}), encoding="utf-8")
    return cleaned

os.write = backpressure
router_type.begin_shutdown, router_type.close, router_type.handle = begin, close, handle
raise SystemExit(module["main"]())
"""
        initialize = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        initialized = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        catalog = b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"mss_list_instances"}}\n'
        ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        cases = (
            ("unsent", 0), ("drains", 0), ("partial_timeout", 1),
            ("synchronous_unsent", 0), ("synchronous_truncated", 1), ("output_lock", 0),
        )
        for mode, expected_exit in cases:
            with self.subTest(mode=mode):
                directory = root / mode
                directory.mkdir()
                with subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", code, str(source), mode], cwd=directory,
                    env=dict(os.environ, MSS_DATA_ROOT=str(directory)), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
                ) as child:
                    try:
                        request = ping if mode.startswith("synchronous_") else catalog
                        child.stdin.write(initialize + initialized + request)
                        child.stdin.flush()
                        deadline = monotonic() + 5
                        while not (directory / "blocked").is_file() and child.poll() is None and monotonic() < deadline:
                            sleep(0.01)
                        self.assertTrue((directory / "blocked").is_file(), "Fixture did not reach backpressure.")
                        if mode == "output_lock":
                            child.stdin.write(ping.replace(b'"id":2', b'"id":3'))
                            child.stdin.flush()
                            deadline = monotonic() + 5
                            while not (directory / "waiting").is_file() and child.poll() is None and monotonic() < deadline:
                                sleep(0.01)
                            self.assertTrue((directory / "waiting").is_file(), "Fixture did not reach the second reply.")
                        if mode == "synchronous_truncated":
                            child.stdin.write(b'{"jsonrpc":"2.0","method":"ping"')
                            child.stdin.flush()
                        child.stdin.close()
                        child.stdin = None
                        stdout, stderr = child.communicate(timeout=8)
                        self.assertEqual(child.returncode, expected_exit, stderr)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=3)
                proof = json.loads((directory / "teardown.json").read_bytes())
                self.assertTrue(proof["cleaned"])
                unsent = mode == "unsent" or mode.startswith("synchronous_")
                self.assertEqual(proof["prefix"], 0 if unsent else 1)
                if unsent:
                    self.assertEqual(proof["after_eof"], 0)
                    initialization, = stdout.splitlines()
                    self.assertEqual(json.loads(initialization)["id"], 1)
                    if mode == "synchronous_truncated":
                        self.assertIn(b"Input exceeded the MCP request boundary", stderr)
                elif mode in {"drains", "output_lock"}:
                    self.assertGreater(proof["after_eof"], 0)
                    initialization, completed = map(json.loads, stdout.splitlines())
                    self.assertEqual(initialization["id"], 1)
                    self.assertEqual(completed["id"], 2)
                    self.assertEqual(completed["result"]["structuredContent"]["instances"], [])
                else:
                    self.assertGreater(proof["after_eof"], 0)
                    initialization, partial = stdout.splitlines()
                    self.assertEqual(json.loads(initialization)["id"], 1)
                    self.assertEqual(partial, b"{")
                    self.assertFalse(stdout.endswith(b"\n"))

    def test_router_exit_distinguishes_input_boundary_failure_from_clean_eof(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-input-boundary-")
        self.addCleanup(fixture.cleanup)
        env = dict(os.environ, MSS_DATA_ROOT=fixture.name)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        initialize = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        for label, suffix, code in (
                ("clean EOF", b"", 0),
                ("complete parse error", b'not-json\n', 0),
                ("truncated request", b'{"jsonrpc":"2.0","method":"ping"', 1),
                ("oversized request", b" " * (256 * 1024) + b"\n", 1)):
            with self.subTest(label=label):
                result = subprocess.run([sys.executable, "-I", "-B", str(script)],
                                        cwd=fixture.name, env=env, input=initialize + suffix,
                                        capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
                received = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual(received[0]["id"], 1)
                if label == "complete parse error":
                    self.assertEqual(received[1]["error"]["code"], -32700)
                else:
                    self.assertEqual(len(received), 1)
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    self.assertIn(b"Input exceeded the MCP request boundary", result.stderr)

    def test_router_rejects_nonfinite_requests_without_losing_the_channel(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-input-number-")
        self.addCleanup(fixture.cleanup)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        env = dict(os.environ, MSS_DATA_ROOT=fixture.name)
        numeric_ids = ("NaN", "Infinity", "-Infinity", "1e999")
        requests = "".join('{"jsonrpc":"2.0","id":' + token + ',"method":"ping"}\n'
                           for token in numeric_ids)
        requests += '{"jsonrpc":"2.0","id":7,"method":"ping","params":{"sample":[1e999]}}\n'
        requests += '{"jsonrpc":"2.0","id":8,"method":"ping","params":{"sample":[1.25e2]}}\n'
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(script)], cwd=fixture.name, env=env,
            input=requests.encode("ascii"), capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        received = [json.loads(line) for line in result.stdout.splitlines()]
        parse_error = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        self.assertEqual(received, [parse_error] * 5 + [{"jsonrpc": "2.0", "id": 8, "result": {}}])

    def test_wire_unicode_rejects_unpaired_surrogates_without_losing_mcp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-input-unicode-")
        self.addCleanup(fixture.cleanup)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        env = dict(os.environ, MSS_DATA_ROOT=fixture.name)
        requests = [
            br'{"jsonrpc":"2.0","id":"\ud800","method":"ping"}',
            br'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"values":["\udc00"]}}',
            br'{"jsonrpc":"2.0","id":3,"method":"ping","params":{"\ud800":1}}',
            b'{"jsonrpc":"2.0","id":"\xed\xa0\x80","method":"ping"}',
            br'{"jsonrpc":"2.0","id":"\ud83d\ude80","method":"ping","params":{"string":"\\ud800"}}',
            '{"jsonrpc":"2.0","id":"Привет ✓","method":"ping"}'.encode("utf-8"),
        ]
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(script)], cwd=fixture.name, env=env,
            input=b"\n".join(requests) + b"\n", capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        received = [json.loads(line) for line in result.stdout.splitlines()]
        parse_error = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        self.assertEqual(received, [parse_error] * 4 + [
            {"jsonrpc": "2.0", "id": "🚀", "result": {}},
            {"jsonrpc": "2.0", "id": "Привет ✓", "result": {}},
        ])

    def test_router_input_stream_fault_is_not_clean_eof(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-input-read-")
        self.addCleanup(fixture.cleanup)
        env = dict(os.environ, MSS_DATA_ROOT=fixture.name)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = """
import os, runpy, sys
from pathlib import Path
path = sys.argv.pop(1)
sys.path.insert(0, str(Path(path).parent))
module = runpy.run_path(path)
read = os.read
def fail_stdin(fd, size):
    if fd == sys.stdin.fileno():
        raise OSError("synthetic read fault")
    return read(fd, size)
fault, mode = sys.argv[1:3]
if fault == "read":
    os.read = fail_stdin
elif fault == "closed":
    sys.stdin.close()
elif fault == "missing":
    sys.stdin = None

close = module["Router"].close
def record_close(router):
    with Path(fault + "-" + mode + ".txt").open("a", encoding="utf-8") as trace:
        trace.write("close\\n")
    return close(router)
module["Router"].close = record_close
if mode == "closed":
    sys.stderr.close()
sys.argv[1:] = []
raise SystemExit(module["main"]())
"""
        for fault, mode in (("read", "open"), ("read", "closed"),
                            ("closed", "open"), ("missing", "open")):
            with self.subTest(stdin=fault, stderr=mode):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(script), fault, mode],
                                        cwd=fixture.name, env=env, input=b"", capture_output=True,
                                        timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                if mode == "open":
                    self.assertIn(b"Unable to read the MCP input stream", result.stderr)
                else:
                    self.assertEqual(result.stderr, b"")
                self.assertEqual((Path(fixture.name) / f"{fault}-{mode}.txt").read_text(),
                                 "close\n")

    def test_launcher_diagnostic_pipe_keeps_finalizer_responsive(self):
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("PowerShell 7.4+ is required for the native launcher fixture.")
        tests = Path(__file__).resolve().parent
        launcher = tests.parent / "tools" / "Start-MakepadMcp.ps1"

        for full in (False, True):
            with self.subTest(full=full), tempfile.TemporaryDirectory(prefix="mss-launcher-diag-") as directory:
                root = Path(directory)
                read_fd, write_fd = os.pipe()
                with os.fdopen(read_fd, "rb", buffering=0) as sink:
                    filled = 0
                    try:
                        if full:
                            os.set_blocking(write_fd, False)
                            for chunk in (b"x" * 1024, b"x"):
                                while filled < 256 * 1024:
                                    try:
                                        count = os.write(write_fd, chunk)
                                    except BlockingIOError:
                                        break
                                    if not count:
                                        break
                                    filled += count
                                else:
                                    self.fail("The private stderr pipe did not reach its limit.")
                            self.assertGreater(filled, 0)
                            os.set_blocking(write_fd, True)
                        child = subprocess.Popen(
                            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                             str(tests / "Test-GuestLogCapture.ps1"), "-Launcher", str(launcher),
                             "-EvidenceRoot", directory, "-DiagnosticPipeProbe"],
                            cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=write_fd,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    finally:
                        os.close(write_fd)

                    try:
                        startup_deadline = monotonic() + 30
                        while (not list(root.glob("*/diagnostic-ready")) and child.poll() is None
                               and monotonic() < startup_deadline):
                            sleep(0.01)
                        self.assertTrue(list(root.glob("*/diagnostic-ready")), (full, child.poll()))
                        started = monotonic()
                        self.assertEqual(child.wait(timeout=5), 0)
                        elapsed = monotonic() - started
                        [result_path] = list(root.glob("*/results.json"))
                        result = json.loads(result_path.read_bytes())
                        self.assertEqual(result["status"], "PASS", result)
                        self.assertIn("diagnostic pipe leaves owned close, pending receipt and disposal independent",
                                      result["checks"])
                        stderr = sink.read()
                        if full:
                            self.assertEqual(stderr, b"x" * filled)
                        else:
                            self.assertIn(b"[MSS] MCP cleanup:", stderr)
                        print(f"Launcher diagnostic fixture: full={full}, filler_bytes={filled}, "
                              f"finalizer_to_exit_seconds={elapsed:.3f}, checks={len(result['checks'])}")
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=3)

    def test_router_full_diagnostic_pipe_does_not_stop_remaining_cleanup(self):
        from contextlib import closing
        import sqlite3

        fixture = tempfile.TemporaryDirectory(prefix="mss-diagnostic-pressure-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        source = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = """
import json, runpy, sqlite3, sys
from pathlib import Path

source = sys.argv.pop(1)
sys.path.insert(0, str(Path(source).parent))
module = runpy.run_path(source)
Router, Store = module["Router"], module["Store"]
init, close = Router.__init__, Router.close
app_ids = ("app_" + "a" * 32, "app_" + "b" * 32)
db_path = Path.cwd() / "shutdown.sqlite3"

def prepare(router, *args, **kwargs):
    init(router, *args, **kwargs)
    owner = Store(db_path, "owner", {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
    viewer = Store(db_path, "viewer", {"pid": 2, "birth": 2, "windows_session": 1}, lambda _: True)
    for app_id in app_ids:
        owner.publish(app_id, {"state": "READY"})
        owner.share(app_id, "read")
        viewer.attach(app_id)
    router.shared = viewer
    router.pending_memberships = set(app_ids)
    calls = []
    detach, retire = viewer.detach, viewer.retire_connection

    def fail_first(app_id, **options):
        calls.append(app_id)
        if len(calls) == 1:
            Path("first-detach").write_text(app_id, encoding="ascii")
            raise sqlite3.OperationalError("fixture detach refused")
        return detach(app_id, **options)

    def inspect_then_retire():
        prior = [any(row["connection_id"] == "viewer" for row in
                     owner.participants(app_id)["participants"]) for app_id in calls]
        Path("pre-retirement.json").write_text(json.dumps({"calls": calls, "prior": prior}), encoding="utf-8")
        retire()

    viewer.detach, viewer.retire_connection = fail_first, inspect_then_retire
    Path("ready").touch()

def observe_close(router):
    cleaned = close(router)
    Path("close-result.json").write_text(json.dumps(cleaned), encoding="ascii")
    return cleaned

Router.__init__, Router.close = prepare, observe_close
exit_code = module["main"]()
module["report_diagnostic"]("fixture late diagnostic")
raise SystemExit(exit_code)
"""
        for full in (True, False):
            with self.subTest(full=full):
                directory = root / ("full" if full else "open")
                directory.mkdir()
                read_fd, write_fd = os.pipe()
                with os.fdopen(read_fd, "rb", buffering=0) as sink:
                    written = 0
                    try:
                        if full:
                            os.set_blocking(write_fd, False)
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

                        child = subprocess.Popen(
                            [sys.executable, "-I", "-B", "-u", "-c", code, str(source)],
                            cwd=directory, env=dict(os.environ, MSS_DATA_ROOT=str(directory)),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=write_fd,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    finally:
                        os.close(write_fd)

                    with child:
                        try:
                            deadline = monotonic() + 3
                            while not (directory / "ready").exists() and monotonic() < deadline:
                                if child.poll() is not None:
                                    break
                                sleep(0.01)
                            self.assertTrue((directory / "ready").is_file())
                            child.stdin.close()
                            try:
                                exit_code = child.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                self.assertTrue((directory / "first-detach").is_file())
                                self.fail("Router did not return while its private stderr pipe remained full.")
                            self.assertEqual(exit_code, 1)
                            self.assertEqual(child.stdout.read(), b"")
                        finally:
                            if child.poll() is None:
                                child.kill()
                                child.wait(timeout=3)
                    diagnostic = sink.read()
                if full:
                    self.assertEqual(diagnostic, b"x" * written)
                else:
                    self.assertIn(b"Attachment membership release is unresolved during shutdown", diagnostic)
                    self.assertNotIn(b"fixture late diagnostic", diagnostic)
                self.assertFalse(json.loads((directory / "close-result.json").read_bytes()))
                proof = json.loads((directory / "pre-retirement.json").read_bytes())
                app_ids = {"app_" + "a" * 32, "app_" + "b" * 32}
                self.assertEqual(set(proof["calls"]), app_ids)
                self.assertEqual(proof["calls"][0], (directory / "first-detach").read_text(encoding="ascii"))
                self.assertEqual(proof["prior"], [True, False])
                with closing(sqlite3.connect(directory / "shutdown.sqlite3")) as db:
                    self.assertEqual(dict(db.execute("SELECT connection_id,active FROM connections")),
                                     {"owner": 1, "viewer": 0})
                    self.assertEqual(set(db.execute("SELECT app_id,state FROM apps")),
                                     {(app_id, "READY") for app_id in app_ids})
                    self.assertEqual(db.execute("SELECT connection_id FROM participants").fetchall(), [])

    def test_router_stops_admitted_work_before_join_after_submit_failure(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-submit-failure-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = """
import json, os, runpy, sys
from pathlib import Path
from threading import Event
root = Path.cwd()
os.environ["MSS_DATA_ROOT"] = str(root)
source = sys.argv.pop(1)
sys.path.insert(0, str(Path(source).parent))
module = runpy.run_path(source)
entry = module["main"]
Router, Pool, Store = module["Router"], module["ThreadPoolExecutor"], module["Store"]
events = []
entered, stopping = Event(), Event()
init, begin, close = Router.__init__, Router.begin_shutdown, Router.close

def prepare(router, *args, **kwargs):
    init(router, *args, **kwargs)
    store = router.shared = Store(root / "shutdown.sqlite3", "owner",
                                 {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
    store.publish("app_fixture", {"state": "READY"})
    router.fixture_ticket = store.enqueue("app_fixture", "mss_ui_type", timeout_ms=20000)["operation_id"]

def handle(router, message, *, admitted_at=None):
    if message.get("id") != 2:
        return original_handle(router, message, admitted_at=admitted_at)
    assert admitted_at is not None
    events.append("worker_entered")
    entered.set()
    if not stopping.wait(2):
        events.append("worker_released_before_shutdown")
        return None
    row = router.shared.operation("app_fixture", router.fixture_ticket)
    events.append([row["state"], row["code"], row["started_at"]])

def shutdown(router):
    begin(router)
    events.append("shutdown_started")
    stopping.set()

def teardown(router):
    events.append("teardown")
    return close(router)

class RejectSecond(Pool):
    def submit(self, function, message, slots, *, admitted_at):
        if message["id"] == 3:
            if not entered.wait(2):
                raise RuntimeError("fixture worker did not start")
            raise RuntimeError("synthetic submission failure")
        return super().submit(function, message, slots, admitted_at=admitted_at)

original_handle = Router.handle
Router.__init__, Router.handle = prepare, handle
Router.begin_shutdown, Router.close = shutdown, teardown
entry.__globals__["ThreadPoolExecutor"] = RejectSecond
try:
    raise SystemExit(entry())
except RuntimeError:
    raise SystemExit(1)
finally:
    (root / "events.json").write_text(json.dumps(events), encoding="utf-8")
"""
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mss_list_instances"}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mss_find_app"}},
        ]
        request_bytes = "".join(json.dumps(message) + "\n" for message in requests).encode()
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, str(script)], cwd=root, input=request_bytes,
            capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual([json.loads(line)["id"] for line in result.stdout.splitlines()], [1])
        events = json.loads((root / "events.json").read_bytes())
        self.assertEqual(events, ["worker_entered", "shutdown_started",
                                  ["CANCELLED", "CONNECTION_CLOSING", None], "teardown"])

    def test_slow_admission_does_not_hold_jsonrpc_control_loop(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-admission-deadline-")
        self.addCleanup(fixture.cleanup)
        path = Path(fixture.name)
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = """
import os, runpy, sys
import json
from pathlib import Path
from time import monotonic, sleep
sys.path.insert(0, str(Path(sys.argv[1]).parent))
module = runpy.run_path(sys.argv.pop(1))
original = module["Router"].run_tool
def delayed(router, name, args, *, admitted_at=None):
    if name != "mss_list_builds":
        return original(router, name, args, admitted_at=admitted_at)
    root = Path(os.environ["MSS_DATA_ROOT"])
    (root / "entered").touch()
    deadline = monotonic() + 6
    while not (root / "release").is_file() and monotonic() < deadline:
        sleep(.01)
    return module["result_json"]({"completed": True})
module["Router"].run_tool = delayed
raise SystemExit(module["main"]())
"""
        peer = Peer(SimpleNamespace(command=[sys.executable, "-I", "-B", "-u", "-c", code, str(script)],
                                    cwd=path, env=dict(os.environ, MSS_DATA_ROOT=str(path))), path / "stderr.log")

        try:
            peer.request("initialize", {}, timeout=3)
            def send(identifier, method, params):
                peer.send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})

            send(10, "tools/call", {"name": "mss_list_builds", "arguments": {"profile": "fixture"}})
            deadline = monotonic() + 3
            while not (path / "entered").is_file() and monotonic() < deadline:
                sleep(.01)
            self.assertTrue((path / "entered").is_file(), "The synthetic admission never started")
            send(11, "ping", {})
            send(12, "tools/call", {"name": "mss_list_builds", "arguments": {"profile": "fixture"}})
            pending = bytearray()

            def read_reply():
                deadline = monotonic() + 1
                while monotonic() < deadline:
                    if b"\n" in pending:
                        end = pending.index(b"\n")
                        answer = json.loads(pending[:end])
                        del pending[:end + 1]
                        return answer
                    try:
                        pending.extend(os.read(peer.process.stdout.fileno(), 8192))
                    except BlockingIOError:
                        sleep(.01)
                self.fail("MSS did not answer while admission was blocked")

            ping = read_reply()
            busy = read_reply()
            self.assertEqual((ping["id"], busy["id"]), (11, 12))
            self.assertEqual(busy["result"]["structuredContent"]["code"], "SERVER_BUSY")
            (path / "release").touch()
            completed = read_reply()
            self.assertEqual(completed["id"], 10)
            self.assertTrue(completed["result"]["structuredContent"]["completed"])
            self.assertEqual(peer.close(), 0)
        finally:
            (path / "release").touch()
            if peer.process.poll() is None:
                peer.process.kill()
                peer.process.wait(timeout=3)
            peer.log_thread.join(timeout=3)
            for stream in (peer.process.stdin, peer.process.stdout):
                if not stream.closed:
                    stream.close()

    def test_unbound_build_activation_keeps_ping_and_eof_responsive(self):
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = f"source = {str(script)!r}\n" + """
import os, runpy, sys
from pathlib import Path
from time import monotonic, sleep
root = Path.cwd()
os.environ["MSS_DATA_ROOT"] = str(root)
module = runpy.run_path(source)
Router, Catalog = module["Router"], module["Catalog"]

def held_registry(catalog, profile):
    (root / "entered").touch(exist_ok=False)
    deadline = monotonic() + 6
    while not (root / "release").exists():
        if monotonic() >= deadline:
            raise RuntimeError("Catalog fixture was not released")
        sleep(.01)
    return object()

begin = Router.begin_shutdown
def signal_shutdown(router):
    begin(router)
    (root / "shutdown").touch(exist_ok=False)

Catalog.build_registry = held_registry
Router.begin_shutdown = signal_shutdown
raise SystemExit(module["main"]())
"""
        for mode in ("ping", "eof"):
            with self.subTest(mode=mode):
                peer = self.peer(code)
                root = self.fixture_root
                release = root / "release"
                self.addCleanup(release.touch, exist_ok=True)

                def wait_for(name, timeout):
                    until = monotonic() + timeout
                    while not (root / name).exists() and monotonic() < until:
                        sleep(.01)
                    self.assertTrue((root / name).exists(), f"Did not observe {name} while catalog was held")

                peer.request("initialize", {}, timeout=3)
                peer.send({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {
                    "name": "mss_activate_build", "arguments": {
                        "profile": "fixture", "app_id": "app_" + "a" * 32, "build_id": "fixture-build",
                        "expected_active": "baseline", "verification": "synthetic fixture",
                    },
                }})
                wait_for("entered", 3)
                if mode == "ping":
                    self.assertEqual(peer.request("ping", {}, timeout=1.5), {})
                    release.touch()
                    peer.sequence = 10
                    result = peer._receive(monotonic() + 1.5)
                    self.assertTrue(result["isError"], result)
                    self.assertEqual(result["structuredContent"]["code"], "UNKNOWN_APP")
                else:
                    peer.process.stdin.close()
                    wait_for("shutdown", 1.5)
                    self.assertIsNone(peer.process.poll())
                    release.touch()
                self.assertEqual(peer.close(), 0)

    def test_pending_membership_cleanup_keeps_stdio_responsive(self):
        script = Path(__file__).resolve().parents[1] / "tools" / "mss_universal.py"
        code = f"source = {str(script)!r}\n" + """
import os, runpy, sys
from pathlib import Path
from time import monotonic, sleep
root = Path.cwd()
os.environ["MSS_DATA_ROOT"] = str(root)
sys.path.insert(0, str(Path(source).parent))
module = runpy.run_path(source)
Router, Store = module["Router"], module["Store"]
app_id = "app_" + "a" * 32
neighbor = "app_" + "b" * 32
identity = {"pid": 1, "birth": 1, "windows_session": 1}
owner = Store(root / "fixture.sqlite3", "owner", identity, lambda _: True)
for owned in (app_id, neighbor):
    owner.publish(owned, {"profile": "todo", "state": "READY"})
    owner.share(owned, "control")

init = Router.__init__
def prepare(router, *args, **kwargs):
    init(router, *args, **kwargs)
    router.shared = Store(root / "fixture.sqlite3", "participant", identity | {"pid": 2}, lambda _: True)
    router.shared.attach(app_id)
    router.shared.attach(neighbor)
    router.pending_memberships.add(app_id)

release = Router.release_attachment_membership
def held_release(router, store, selected, **options):
    (root / "detach-entered").touch(exist_ok=False)
    deadline = monotonic() + 6
    while not (root / "detach-release").exists() and monotonic() < deadline:
        sleep(0.01)
    return release(router, store, selected, **options)

Router.__init__ = prepare
Router.release_attachment_membership = held_release
raise SystemExit(module["main"]())
"""
        peer = self.peer(code)
        root = self.fixture_root
        app_id = "app_" + "a" * 32
        neighbor = "app_" + "b" * 32
        release = root / "detach-release"
        self.addCleanup(release.touch, exist_ok=True)

        def send(identifier, method, params):
            peer.send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})

        def receive(identifier):
            peer.sequence = identifier
            return peer._receive(monotonic() + 1.5)

        peer.request("initialize", {}, timeout=3)
        send(10, "tools/call", {"name": "mss_detach_app", "arguments": {"app_id": app_id}})
        deadline = monotonic() + 3
        while not (root / "detach-entered").exists() and monotonic() < deadline:
            sleep(0.01)
        self.assertTrue((root / "detach-entered").exists(), "Pending membership cleanup never started")
        send(11, "ping", {})
        self.assertEqual(receive(11), {})
        send(12, "tools/call", {"name": "mss_list_apps", "arguments": {}})
        self.assertEqual(receive(12)["structuredContent"], {"apps": []})
        release.touch()
        detached = receive(10)["structuredContent"]
        self.assertEqual(detached, {"app_id": app_id, "state": "DETACHED", "app_closed": False})

        owner = Store(root / "fixture.sqlite3", "owner",
                      {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        self.assertEqual([member["connection_id"] for member in owner.participants(app_id)["participants"]],
                         ["owner"])
        self.assertEqual([member["connection_id"] for member in owner.participants(neighbor)["participants"]],
                         ["owner", "participant"])
        self.assertEqual(owner.app(app_id)["state"], "READY")
        self.assertEqual(owner.app(neighbor)["state"], "READY")
        self.assertEqual(peer.close(), 0)

    def test_reply_id_requires_exact_type_and_retires_connection(self):
        for response_id in (True, 1.0, "1", 2):
            with self.subTest(response_id=response_id):
                response = json.dumps({"jsonrpc": "2.0", "id": response_id, "result": {"ok": True}})
                peer = self.peer(
                    "import sys; sys.stdin.readline(); print(" + repr(response) + "); sys.stdin.read()"
                )
                with self.assertRaisesRegex(TransportFailure, "does not match"):
                    peer.request("test", {}, timeout=2)
                with self.assertRaisesRegex(TransportFailure, "no longer usable"):
                    peer.request("test", {}, timeout=2)
                self.assertEqual(peer.close(), 0)

    def test_reply_with_conflicting_outcome_retires_connection(self):
        response = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {},
                               "error": {"code": -32602, "message": "Synthetic fixture"}})
        peer = self.peer(
            "import sys; sys.stdin.readline(); print(" + repr(response) + "); sys.stdin.read()"
        )
        with self.assertRaisesRegex(TransportFailure, "malformed"):
            peer.request("test", {}, timeout=2)
        with self.assertRaisesRegex(TransportFailure, "no longer usable"):
            peer.request("test", {}, timeout=2)
        self.assertEqual(peer.close(), 0)

    def test_nonfinite_remote_reply_retires_only_its_peer(self):
        healthy = self.peer(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    print(json.dumps(dict(jsonrpc='2.0', id=json.loads(line)['id'], "
            "result={'point': [2.5, 100, 0.00125]})))\n"
        )
        for token in ("NaN", "Infinity", "-Infinity", "1e999"):
            with self.subTest(token=token):
                response = (
                    '{"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"rows":[{"value":'
                    + token + '}]}}}'
                )
                peer = self.peer(
                    "import sys; sys.stdin.readline(); print(" + repr(response) + "); sys.stdin.read()"
                )
                with self.assertRaises(TransportFailure):
                    peer.request("tools/call", {}, timeout=3)
                self.assertEqual(peer.pending, bytearray())
                with self.assertRaisesRegex(TransportFailure, "no longer usable"):
                    peer.request("tools/call", {}, timeout=3)
                self.assertEqual(peer.close(), 0)
                self.assertEqual(healthy.request("tools/call", {}, timeout=3),
                                 {"point": [2.5, 100, 0.00125]})
        self.assertEqual(healthy.close(), 0)

    def test_wire_unicode_retires_only_the_peer_with_an_unpaired_surrogate(self):
        healthy = self.peer(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    print(json.dumps(dict(jsonrpc='2.0', id=json.loads(line)['id'], "
            "result={'text': '\\u041f\\u0440\\u0438\\u0432\\u0435\\u0442 \\U0001f680', "
            "'literal': '\\\\ud800'})))\n"
        )
        for invalid in (r'{"nested":[{"value":"\ud800"}]}', r'{"nested":{"\udc00":1}}'):
            with self.subTest(invalid=invalid):
                response = '{"jsonrpc":"2.0","id":1,"result":' + invalid + '}'
                peer = self.peer(
                    "import sys; sys.stdin.readline(); print(" + repr(response) + "); sys.stdin.read()"
                )
                with self.assertRaises(TransportFailure):
                    peer.request("tools/call", {}, timeout=3)
                self.assertEqual(peer.pending, bytearray())
                with self.assertRaisesRegex(TransportFailure, "no longer usable"):
                    peer.request("tools/call", {}, timeout=3)
                self.assertEqual(peer.close(), 0)
                self.assertEqual(healthy.request("tools/call", {}, timeout=3),
                                 {"text": "Привет 🚀", "literal": r"\ud800"})
        self.assertEqual(healthy.close(), 0)

    def test_wire_decode_completion_after_deadline_or_shutdown_is_unknown(self):
        from unittest.mock import patch

        from mss_universal import parse_wire_json

        for case in ("deadline", "shutdown"):
            with self.subTest(case=case):
                peer = self.peer("""
import json, sys
from pathlib import Path
status = json.loads(sys.stdin.readline())
assert status["params"]["name"] == "ui__status"
response = {"pid": 42, "app": "stub.exe", "w": [{"i": 0, "sz": [800, 600]}]}
print(json.dumps({"jsonrpc": "2.0", "id": status["id"], "result": {"content": [
    {"type": "text", "text": json.dumps(response)}
]}}), flush=True)
request = json.loads(sys.stdin.readline())
assert request["params"]["name"] == "ui__key"
Path("input-received").touch()
print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"content": [
    {"type": "text", "text": json.dumps({"ok": 1})}
]}}), flush=True)
assert sys.stdin.read() == "", "no replay"
""")
                root = self.fixture_root
                app_id = "app_" + "c" * 32
                app = App("fixture", app_id, root)
                app.peer, app.state = peer, "READY"
                app.native_tools = {"ui__status", "ui__key"}
                app.plan = SimpleNamespace(access="semantic", app_image=root / "stub.exe",
                                           build_id=None, app_sha256="a" * 64)
                app.identity = {"app_pid": 42}
                app.receipt = lambda: {"status": "READY"}

                store = Store(root / "control.sqlite3", "owner",
                              {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
                store.publish(app_id, {"state": "READY"})
                router = Router.__new__(Router)
                router.apps = {app_id: app}
                router.shared = store
                peer.shutdown_event = Event()
                offset = 0

                def decode(payload):
                    nonlocal offset
                    result = parse_wire_json(payload)
                    if result.get("id") == 2:
                        if case == "deadline":
                            offset = 60
                        else:
                            peer.shutdown_event.set()
                    return result

                args = {"app_id": app_id, "w": 0, "c": "Tab"}
                with (patch("mss_universal.parse_wire_json", side_effect=decode),
                      patch("mss_universal.monotonic", side_effect=lambda: monotonic() + offset)):
                    result = router.run_tool("mss_ui_key", args)
                self.assertTrue((root / "input-received").is_file())
                fields = result["structuredContent"]
                receipt = store.operation(app_id, fields["operation_id"])
                self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                                 ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "NOT_VERIFIED"))
                self.assertEqual(fields["code"], "OUTCOME_UNKNOWN")
                self.assertTrue(peer.failed)
                self.assertEqual(peer.pending, bytearray())
                with self.assertRaises(SharedError) as blocked:
                    router.run_tool("mss_ui_key", args)
                self.assertEqual(blocked.exception.code, "OUTCOME_UNKNOWN")
                self.assertEqual(peer.sequence, 2)
                self.assertEqual(peer.close(), 0)

    def test_wire_decode_late_completed_observation_preserves_peer(self):
        from unittest.mock import patch

        from mss_universal import parse_wire_json

        peer = self.peer("""
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    assert request["params"]["name"] == "ui__status"
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                      "result": {"pid": 42}}), flush=True)
""")
        offset = 0

        def decode(payload):
            nonlocal offset
            response = parse_wire_json(payload)
            offset = 10
            return response

        with (patch("mss_universal.parse_wire_json", side_effect=decode),
              patch("mss_universal.monotonic", side_effect=lambda: monotonic() + offset)):
            with self.assertRaises(ToolFailure) as expired:
                peer.call("ui__status", {}, reply_deadline=monotonic() + 3)
        self.assertEqual(expired.exception.code, "DEADLINE_EXPIRED")
        self.assertFalse(peer.failed)
        self.assertEqual(peer.pending, bytearray())
        self.assertEqual(peer.call("ui__status", {}), {"pid": 42})
        self.assertEqual(peer.sequence, 2)
        self.assertEqual(peer.close(), 0)

    def test_valid_rpc_error_keeps_connection_usable(self):
        peer = self.peer(
            "import json, sys\n"
            "first = json.loads(sys.stdin.readline())\n"
            "print(json.dumps(dict(jsonrpc='2.0', id=first['id'], "
            "error=dict(code=-32602, message='Synthetic rejection'))))\n"
            "second = json.loads(sys.stdin.readline())\n"
            "print(json.dumps(dict(jsonrpc='2.0', id=second['id'], result={'ok': True})))\n"
            "sys.stdin.read()\n"
        )
        with self.assertRaises(ToolFailure) as rejected:
            peer.request("test", {}, timeout=2)
        self.assertEqual(rejected.exception.code, "REMOTE_ERROR")
        self.assertEqual(peer.request("test", {}, timeout=2), {"ok": True})
        self.assertEqual(peer.close(), 0)

    def test_single_large_reply_is_parsed_from_the_existing_pipe_buffer(self):
        from unittest.mock import patch

        size = 2 * 1024 * 1024
        peer = self.peer(
            "import json,sys\n"
            "request=json.loads(sys.stdin.readline())\n"
            "print(json.dumps(dict(jsonrpc='2.0', id=request['id'], "
            f"result={{'content': [{{'type': 'image', 'data': 'A' * {size}}}]}})))\n"
            "sys.stdin.read()\n"
        )
        loads = json.loads
        inputs = []

        def inspect(data, **options):
            inputs.append((data is peer.pending, len(data)))
            return loads(data, **options)

        with patch("mss_universal.json.loads", side_effect=inspect):
            result = peer.request("fixture", {}, timeout=5)
        self.assertEqual(peer.close(), 0)
        self.assertEqual(result["content"][0]["data"], "A" * size)
        self.assertEqual(len(inputs), 1)
        reused, length = inputs[0]
        self.assertGreater(length, size)
        self.assertTrue(reused, "the JSON decoder received a second complete frame buffer")
        self.assertEqual(peer.pending, bytearray())

    def test_notification_and_fragmented_reply_are_consumed_in_one_request(self):
        peer = self.peer(
            "import json,sys,time; request=json.loads(sys.stdin.readline()); "
            "print('{\"jsonrpc\":\"2.0\",\"method\":\"notifications/test\"}'); "
            "sys.stdout.write('{\"jsonrpc\":\"2.0\",'); time.sleep(.03); "
            "print('\"id\":%d,\"result\":{\"ok\":true}}' % request['id']); sys.stdin.read()"
        )
        self.assertEqual(peer.request("test", {}, timeout=2), {"ok": True})
        self.assertEqual(peer.close(), 0)

if __name__ == "__main__":
    unittest.main()
