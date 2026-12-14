"""Model-free sequence regressions through the public MCP router and SQLite queue."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import mss_universal as mss


APP_ID = "app_" + "a" * 32
NEIGHBOR_ID = "app_" + "b" * 32
WINDOW = "1:0"
INPUT_PATH = "body.task"
TEST_TEXT = "MSS Привет ✓"


class Guest:
    def __init__(self, pid, text):
        self.pid = pid
        self.text = text
        self.user_seq = 7
        self.items = []
        self.calls = []
        self.write_timing = []
        self.read_count = 0
        self.root = "fixture-root"
        self.hide_target = False
        self.duplicate_target = False
        self.ignore_write = False
        self.lose_reply = False
        self.after_action = lambda: None
        self.after_read = lambda: None

    def tree(self, args):
        nodes = [
            {"id": "input", "path": INPUT_PATH, "value": self.text, "actions": "set_value"},
            {"id": "add", "path": "body.add", "name": "Add", "actions": "press"},
        ]
        if self.hide_target:
            nodes.pop(0)
        if self.duplicate_target:
            nodes.append(nodes[0] | {"id": "duplicate"})
        nodes.extend({"id": f"item-{index}", "name": name} for index, name in enumerate(self.items))
        if "node" in args:
            nodes = [node for node in nodes if node["id"] == args["node"]]
        return mss.result_json({"trees": [{"window": WINDOW, "root": self.root, "nodes": nodes}]})


class Peer:
    def __init__(self, guest, *, reader=False):
        self.guest = guest
        self.reader = reader
        self.process = SimpleNamespace(poll=lambda: None)

    def call(self, name, args, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        guest = self.guest
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        guest.calls.append((name, deepcopy(args)))
        if name == "ui__status":
            return mss.result_json({"pid": guest.pid, "app": "fixture.exe",
                                    "w": [{"i": 0, "sz": [800, 600]}]})
        if name == "ui__activity":
            return mss.result_json({"user_seq": guest.user_seq})
        if name == "ui__ui":
            reply = guest.tree(args)
            if self.reader:
                guest.read_count += 1
                guest.after_read()
            return reply
        if name != "ui__ui_act":
            raise AssertionError(f"Unexpected synthetic Remote call: {name}")
        assert not self.reader and args["w"] == WINDOW and args["if_user_seq"] == guest.user_seq
        assert reply_deadline is not None
        guest.write_timing.append((mss.monotonic(), reply_deadline))
        if args["action"] == "set_value":
            assert args["node"] == "input"
            if not guest.ignore_write:
                guest.text = args["v"]
        elif args["action"] == "press":
            assert args["node"] == "add"
            guest.items.append(guest.text)
            guest.text = ""
        else:
            raise AssertionError(f"Unexpected mutation: {args['action']}")
        guest.after_action()
        if guest.lose_reply:
            raise mss.TransportFailure("Synthetic reply loss after dispatch")
        return mss.result_json({"result": "handled"})


class SequenceTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="mss-sequence-")
        self.addCleanup(fixture.cleanup)
        self.directory = Path(fixture.name)
        self.database = self.directory / "coordination.sqlite3"
        self.router = self.make_router("owner", 1)
        self.app, self.guest = self.make_app(APP_ID, 1734, "")
        self.other_app, self.other = self.make_app(NEIGHBOR_ID, 1735, "independent")
        identity = patch.object(mss, "confirm_app", side_effect=lambda _, expected: expected)
        identity.start()
        self.addCleanup(identity.stop)

    def make_router(self, connection_id, pid):
        router = mss.Router.__new__(mss.Router)
        router.initialized = True
        router.apps, router.closed_apps = {}, {}
        router.shared = mss.Store(self.database, connection_id,
                                  {"pid": pid, "birth": pid, "windows_session": 1}, lambda _: True)
        return router

    def make_app(self, app_id, pid, text):
        directory = self.directory / app_id
        app = mss.App("todo", app_id, directory, launch_mode="visible")
        guest = Guest(pid, text)
        image, sessions = directory / "fixture.exe", directory / "sessions"
        app.plan = SimpleNamespace(access="semantic", app_image=image, app_sha256="a" * 64,
                                   remote_sha256="b" * 64, profile_sha256="d" * 64,
                                   makepad_revision="e" * 40, session_root=sessions, build_id=None,
                                   allowed_press_paths=())
        app.identity = {"app_pid": pid, "app_birth_utc": "2026-11-17T00:00:00.0000000Z",
                        "app_image": str(image)}
        app.os_identity = {"pid": pid, "birth": pid, "image": str(image), "windows_session": 1}
        app.receipt_path = sessions / "fixture" / "session.json"
        app.receipt_path.parent.mkdir(parents=True)
        app.receipt_path.write_text(json.dumps({
            "status": "READY", **app.identity, "session_id": "fixture",
            "launch_mode": "visible", "window_visibility": "VISIBLE_AT_READY",
            "profile_sha256": app.plan.profile_sha256, "app_sha256": app.plan.app_sha256,
            "remote_sha256": app.plan.remote_sha256,
            "makepad_revision_declared": app.plan.makepad_revision,
        }), encoding="utf-8")
        app.native_tools = {"ui__ui", "ui__status", "ui__activity", "ui__ui_act"}
        app.peer, app.read_peer = Peer(guest), Peer(guest, reader=True)
        app.state = "READY"
        self.router.apps[app_id] = app
        self.router.shared.publish(app_id, {"state": "READY", "profile": "todo"})
        return app, guest

    def rpc(self, name, arguments, *, router=None, admitted_at=None):
        router = self.router if router is None else router
        reply = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}},
                              admitted_at=admitted_at)
        self.assertEqual(reply["id"], 1)
        return reply["result"]

    @staticmethod
    def set_text(text=TEST_TEXT):
        return {"action": "set_value", "target": {"path": INPUT_PATH}, "value": text,
                "verify": {"target": {"path": INPUT_PATH}, "value": text}, "wait_ms": 400}

    def sequence(self, *steps, router=None, admitted_at=None, **overrides):
        return self.rpc("mss_run_sequence", {"app_id": APP_ID, "w": WINDOW, "if_user_seq": 7,
                                            "steps": list(steps)} | overrides,
                        router=router, admitted_at=admitted_at)

    def assert_failure(self, outcome, code):
        self.assertTrue(outcome.get("isError"), outcome)
        result = outcome["structuredContent"]
        self.assertEqual(result["code"], code)
        return result

    def mutations(self):
        return [args for name, args in self.guest.calls if name == "ui__ui_act"]

    def test_verified_sequence_uses_independent_reads_and_real_fifo_receipts(self):
        result = self.sequence(
            self.set_text(),
            {"action": "press", "target": {"name": "Add"},
             "verify": {"target": {"name": TEST_TEXT}, "count": 1}},
            {"action": "expect", "verify": {"target": {"path": INPUT_PATH}, "value": ""}},
        )
        self.assertFalse(result.get("isError"), result)
        body = result["structuredContent"]
        self.assertEqual((body["status"], body["app_id"], body["w"]), ("VERIFIED", APP_ID, WINDOW))
        self.assertEqual([step["status"] for step in body["steps"]], ["VERIFIED"] * 3)
        self.assertEqual(self.guest.read_count, 5)
        self.assertEqual([args["action"] for args in self.mutations()], ["set_value", "press"])
        self.assertEqual(self.guest.items, [TEST_TEXT])
        operations = self.router.shared.operations(APP_ID)
        self.assertEqual(len(operations), 2)
        self.assertEqual([op["operation_id"] for op in operations],
                         [step["dispatch"]["operation_id"] for step in body["steps"][:2]])
        self.assertLess(operations[0]["sequence"], operations[1]["sequence"])
        self.assertEqual([(op["state"], op["effect"]) for op in operations],
                         [("DISPATCHED", "NOT_VERIFIED")] * 2)
        self.assertEqual((self.app.state, self.other_app.state), ("READY", "READY"))
        self.assertEqual((self.other.text, self.other.calls), ("independent", []))

    def test_prevalidates_entire_sequence_and_rejects_raw_input_and_limits(self):
        cases = [
            ("UNSUPPORTED", (self.set_text(), {"action": "click"}), {}),
            ("INVALID_ARGUMENT", (self.set_text(), self.set_text() | {"app_id": NEIGHBOR_ID}), {}),
            ("INVALID_ARGUMENT", (self.set_text(),) * (mss.SEQUENCE_MAX_STEPS + 1), {}),
            ("INVALID_ARGUMENT", (self.set_text("x" * 1024),) * mss.SEQUENCE_MAX_STEPS, {}),
            ("INVALID_ARGUMENT", (self.set_text(),), {"timeout_ms": 30001}),
        ]
        for code, steps, args in cases:
            with self.subTest(code=code, steps=len(steps), args=args):
                self.assert_failure(self.sequence(*steps, **args), code)
        self.assertEqual(self.guest.calls, [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])

    def test_unproven_transition_stops_with_dispatch_receipt_and_preserves_neighbor(self):
        self.guest.ignore_write = True
        clock = SimpleNamespace(current=mss.monotonic())
        run_tool = self.router.run_tool

        def finish_wait_before_poll(tool, *args, **kwargs):
            if tool == "mss_ui_tree" and self.guest.read_count == 2:
                # The last read missed the step window after an earlier false readback.
                clock.current = kwargs["sequence_deadline"]
            return run_tool(tool, *args, **kwargs)

        with (patch.object(self.router, "run_tool", side_effect=finish_wait_before_poll),
              patch.object(mss, "monotonic", side_effect=lambda: clock.current),
              patch.object(mss, "sleep", side_effect=lambda delta: setattr(clock, "current", clock.current + delta))):
            body = self.assert_failure(self.sequence(self.set_text(), self.set_text("do not run")),
                                       "POSTCONDITION_NOT_MET")
        self.assertEqual(len(body["steps"]), 1)
        step = body["steps"][0]
        self.assertEqual((step["stage"], step["dispatch"]["operation_state"]), ("verify", "DISPATCHED"))
        self.assertEqual(step["postcondition"], {"matched_count": 1, "verified": False})
        self.assertEqual(len(self.mutations()), 1)
        self.assertEqual((self.guest.text, self.other.text), ("", "independent"))
        self.assertEqual(self.other.calls, [])

    def test_lost_reply_after_dispatch_preserves_unknown_and_never_replays(self):
        self.guest.lose_reply = True
        body = self.assert_failure(self.sequence(self.set_text(), self.set_text("do not run")),
                                   "OUTCOME_UNKNOWN")
        self.assertEqual(len(body["steps"]), 1)
        self.assertEqual(body["steps"][0]["dispatch"]["operation_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.mutations()), 1)
        self.assertEqual(self.guest.text, TEST_TEXT)
        self.assertEqual(self.router.shared.operations(APP_ID)[0]["state"], "OUTCOME_UNKNOWN")
        self.assertEqual(self.router.shared.operations(NEIGHBOR_ID), [])

    def test_reply_deadline_after_write_is_unknown_without_replay(self):
        started = mss.monotonic()
        clock = SimpleNamespace(current=started)

        def expire_without_reply():
            sent_at, deadline = self.guest.write_timing[-1]
            self.assertEqual(deadline, started + 5)
            self.assertLess(sent_at, deadline)
            clock.current = deadline
            raise mss.TransportFailure("Synthetic reply deadline expired")

        self.guest.after_action = expire_without_reply
        with patch.object(mss, "monotonic", side_effect=lambda: clock.current):
            body = self.assert_failure(
                self.sequence(self.set_text(), self.set_text("do not run"), timeout_ms=5000),
                "OUTCOME_UNKNOWN",
            )
        self.assertEqual(len(body["steps"]), 1)
        dispatch = body["steps"][0]["dispatch"]
        self.assertEqual((dispatch["operation_state"], dispatch["effect"]),
                         ("OUTCOME_UNKNOWN", "NOT_VERIFIED"))
        self.assertEqual(self.guest.text, TEST_TEXT)
        self.assertEqual(len(self.mutations()), 1)
        self.assertEqual(self.router.shared.operation(APP_ID, dispatch["operation_id"])["state"],
                         "OUTCOME_UNKNOWN")

    def test_human_intervention_between_steps_does_not_refresh_guard(self):
        def intervene():
            self.guest.user_seq = 8

        self.guest.after_action = intervene
        body = self.assert_failure(self.sequence(self.set_text(), self.set_text("stale")),
                                   "REFUSED_STALE_USER_SEQ")
        self.assertEqual([step["status"] for step in body["steps"]], ["VERIFIED", "FAILED"])
        self.assertIs(body["steps"][1]["dispatch"]["action_dispatched"], False)
        self.assertEqual([args["if_user_seq"] for args in self.mutations()], [7])
        self.assertEqual(self.guest.text, TEST_TEXT)

    def test_deadline_between_observation_and_mutation_refuses_without_enqueue(self):
        clock = SimpleNamespace(current=10.0)
        self.guest.after_read = lambda: setattr(clock, "current", 11.0)
        with patch.object(mss, "monotonic", side_effect=lambda: clock.current):
            body = self.assert_failure(self.sequence(self.set_text(), timeout_ms=100),
                                       "DEADLINE_EXPIRED")
        self.assertEqual(body["steps"][0]["stage"], "dispatch")
        self.assertEqual(self.guest.read_count, 1)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])

    def test_changed_window_root_stops_before_next_mutation(self):
        def change_after_first_postcondition():
            if self.guest.read_count == 2:
                self.guest.root = "different-root"

        self.guest.after_read = change_after_first_postcondition
        body = self.assert_failure(self.sequence(self.set_text(), self.set_text("wrong window")),
                                   "UNKNOWN_WINDOW")
        self.assertEqual([step["status"] for step in body["steps"]], ["VERIFIED", "FAILED"])
        self.assertEqual(body["steps"][1]["stage"], "observe")
        self.assertEqual(len(self.mutations()), 1)
        self.assertEqual(self.guest.text, TEST_TEXT)

    def test_owner_access_rechecked_immediately_before_mutation(self):
        real_permission = self.router.shared.permission

        def may_read_only_before_revocation(app_id, **options):
            if self.guest.read_count:
                raise mss.SharedError("NOT_ATTACHED", "Synthetic access revocation")
            return real_permission(app_id, **options)

        with patch.object(self.router.shared, "permission", side_effect=may_read_only_before_revocation):
            body = self.assert_failure(self.sequence(self.set_text()), "NOT_ATTACHED")
        self.assertEqual(body["steps"][0]["stage"], "dispatch")
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])

    def test_attached_controller_and_unattached_connection_cannot_run_sequence(self):
        controller = self.make_router("controller", 2)
        self.assert_failure(self.sequence(self.set_text(), router=controller), "UNKNOWN_APP")
        self.router.shared.share(APP_ID, "control")
        controller.shared.attach(APP_ID)
        controller.apps[APP_ID] = SimpleNamespace(participant=True, state="READY")
        self.assert_failure(self.sequence(self.set_text(), router=controller), "OWNER_REQUIRED")
        self.assertEqual(self.guest.calls, [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])

    def test_closed_app_stops_before_native_io(self):
        self.router.shared.update_state(APP_ID, "CLOSED")
        body = self.assert_failure(self.sequence(self.set_text()), "CLOSED")
        self.assertEqual(body["steps"][0]["stage"], "observe")
        self.assertEqual(self.guest.calls, [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])
        self.assertEqual(self.other_app.state, "READY")

    def test_ambiguous_and_missing_selector_never_dispatched(self):
        for field in ("duplicate_target", "hide_target"):
            with self.subTest(field=field):
                setattr(self.guest, field, True)
                self.assert_failure(self.sequence(self.set_text()), "TARGET_NOT_UNIQUE")
                setattr(self.guest, field, False)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.router.shared.operations(APP_ID), [])
