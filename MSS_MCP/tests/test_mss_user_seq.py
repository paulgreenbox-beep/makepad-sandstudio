"""Model-free dispatch-boundary regressions; no native app or OS input."""

from copy import deepcopy
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get('MSS_TEST_TOOLS', str(Path(__file__).resolve().parents[1] / 'tools')))
import mss_universal as mss


APP_ID = 'app_' + 'a' * 32
NATIVE_ERROR = {'content': [{'type': 'text', 'text':
    'failed: {"err":"user_intervened: read activity and retry after inspecting the result"}'}], 'isError': True}


class Peer:
    def __init__(self):
        self.process = SimpleNamespace(poll=lambda: None)
        self.calls = []
        self.activity = mss.result_json({'user_seq': 7})
        self.action_result = mss.result_json({'result': 'handled'})
        self.actions = 'select,replace_text,focus'

    def call(self, name, args, *, dispatch_deadline=None, before_send=None, reply_deadline=None):
        if before_send is not None:
            assert dispatch_deadline is not None
            before_send()()
        self.calls.append((name, deepcopy(args)))
        if name == 'ui__ui':
            return mss.result_json({'trees': [{'window': '1:0', 'nodes': [
                {'id': 'node', 'actions': self.actions}]}]})
        if name == 'ui__status':
            return mss.result_json({'pid': 1734, 'app': 'not-executed.exe', 'w': [{'i': 0, 'sz': [800, 600]}]})
        if name == 'ui__activity':
            if isinstance(self.activity, Exception):
                raise self.activity
            return deepcopy(self.activity)
        if isinstance(self.action_result, Exception):
            raise self.action_result
        return deepcopy(self.action_result)


class Queue:
    """Only the queue interface is a fixture; Router.queued executes unchanged."""
    def __init__(self, app):
        self.row = {'state': 'READY'}
        self.finished = []
        self.on_turn = lambda: None
        self.allowed = True

    def permission(self, app_id, **kwargs):
        if not self.allowed:
            raise mss.SharedError('ACCESS_DENIED', 'Fixture revoked')
        return 'owner'

    def app(self, app_id, *, timeout=5):
        return self.row

    def enqueue(self, app_id, name, timeout, *, deadline=None, target=None):
        return {'operation_id': 'op_fixture'}

    def wait_turn(self, operation_id, *, stop_requested=None, admission=None):
        self.on_turn()
        return {'operation_id': operation_id, 'state': 'RUNNING', 'sequence': 1, 'deadline': float('inf')}

    def mark_operation_dispatch(self, operation_id, *, deadline):
        assert operation_id == 'op_fixture'

    def finish(self, operation_id, state, code=None, effect='NOT_VERIFIED', **_receipt):
        self.finished.append((state, code, effect))
        if state == 'OUTCOME_UNKNOWN':
            self.row['state'] = state
        return {'operation_id': operation_id, 'state': state, 'sequence': 1, 'effect': effect}


class UserSequenceTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='mss-user-sequence-')
        self.addCleanup(fixture.cleanup)
        directory = Path(fixture.name)
        self.app = mss.App('todo', APP_ID, directory)
        image = directory / 'not-executed.exe'
        sessions = directory / 'sessions'
        session = sessions / 'fixture'
        session.mkdir(parents=True)
        self.app.plan = SimpleNamespace(access='semantic', app_image=image, app_sha256='a' * 64,
            remote_sha256='b' * 64, profile_sha256='d' * 64, makepad_revision='e' * 40,
            session_root=sessions, build_id=None)
        self.app.identity = {'app_pid': 1734, 'app_birth_utc': '2026-11-07T00:00:00.0000000Z',
                             'app_image': str(image)}
        self.receipt = {'status': 'READY', **self.app.identity, 'session_id': 'fixture',
            'profile_sha256': 'd' * 64, 'app_sha256': 'a' * 64, 'remote_sha256': 'b' * 64,
            'makepad_revision_declared': 'e' * 40}
        (session / 'session.json').write_text(json.dumps(self.receipt), encoding='utf-8')
        self.app.os_identity = {'pid': 1734, 'birth': 123, 'image': str(image), 'windows_session': 1}
        # Process identity observation is synthetic; the real receipt and
        # ensure_ready/window/permission/queued/call code paths remain active.
        identity_patch = patch.object(mss, 'confirm_app', return_value=self.app.os_identity)
        self.identity_check = identity_patch.start()
        self.addCleanup(identity_patch.stop)
        self.app.state, self.app.peer = 'READY', Peer()
        self.peer = self.app.peer
        self.app.native_tools = {'ui__ui_act', 'ui__activity', 'ui__ui', 'ui__key', 'ui__mouse', 'ui__drop'}
        self.router = mss.Router.__new__(mss.Router)
        self.router.apps = {APP_ID: self.app}
        self.router.closed_apps = {}
        self.router.shared = mss.Store(
            directory / 'coordination.sqlite3', 'fixture-owner',
            {'pid': 1, 'birth': 1, 'windows_session': 1}, lambda _: True,
        )
        self.router.shared.publish(APP_ID, {'state': 'READY', 'profile': self.app.profile})

    def args(self, **overrides):
        return {'app_id': APP_ID, 'node': 'node', 'w': '1:0', 'action': 'select',
                'v': 'red', 'if_user_seq': 7} | overrides

    def run_action(self, args=None, name='mss_ui_act'):
        return self.router.run_tool(name, self.args() if args is None else args)

    def native_mutations(self):
        return [(name, args) for name, args in self.peer.calls
                if name not in {'ui__activity', 'ui__ui', 'ui__status'}]

    def assert_refused(self, result, code):
        self.assertTrue(result['isError'])
        self.assertEqual(result['structuredContent']['code'], code)
        self.assertIs(result['structuredContent']['action_dispatched'], False)
        self.assertEqual(self.native_mutations(), [])
        self.assertEqual(self.app.state, 'READY')

    def assert_failed_receipt(self, result, code):
        self.assertTrue(result['isError'])
        fields = result['structuredContent']
        self.assertEqual((fields['code'], fields['operation_state']), (code, 'FAILED'))
        operation = self.router.shared.operation(APP_ID, fields['operation_id'])
        self.assertEqual((operation['code'], operation['state']), (code, 'FAILED'))

    def test_stale_sequence_refused_without_native_action(self):
        result = self.run_action(self.args(if_user_seq=999999))
        self.assert_refused(result, 'REFUSED_STALE_USER_SEQ')
        self.assertEqual(result['structuredContent']['observed_user_seq'], 7)
        self.assertEqual(result['structuredContent']['expected_user_seq'], 999999)
        self.identity_check.assert_called_once_with(self.app.identity, self.app.os_identity)

    def test_visible_launch_keeps_the_public_schema_compatible(self):
        self.router.initialized = True
        listed = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        schemas = {tool["name"]: tool["inputSchema"] for tool in listed}
        existing_names = set(mss.ROUTES) | {
            "mss_server_info", "mss_recheck_cleanup", "mss_list_apps", "mss_list_builds",
            "mss_register_build", "mss_launch_app", "mss_activate_build", "mss_rollback_build",
            "mss_find_app", "mss_transfer_fragment", "mss_close_app", "mss_list_instances",
            "mss_share_app", "mss_attach_app", "mss_detach_app", "mss_app_participants",
            "mss_operations_list", "mss_operation_status", "mss_cancel_operation",
        }
        document_names = {
            "mss_document_state", "mss_save_document", "mss_list_save_folders", "mss_list_saved_files",
        }
        self.assertEqual(len(existing_names), 35)
        self.assertEqual(len(listed), 40)
        sequence_names = {"mss_run_sequence"}
        self.assertEqual(set(schemas) - document_names - sequence_names, existing_names)
        self.assertEqual(set(schemas) - existing_names, document_names | sequence_names)
        self.assertEqual(schemas["mss_save_document"]["required"],
                         ["app_id", "document_id", "expected_revision", "filename"])
        self.assertEqual([tool for tool, schema in schemas.items() if "launch_mode" in schema["properties"]],
                         ["mss_launch_app"])
        launch = schemas["mss_launch_app"]
        self.assertEqual(launch["required"], ["profile"])
        self.assertEqual(launch["properties"]["launch_mode"],
                         {"type": "string", "enum": ["hidden", "visible"], "default": "hidden"})
        for value in (None, False, 1, [], "", "Visible", "external"):
            with self.subTest(value=value), patch.object(mss.App, "start") as start:
                reply = self.router.handle({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "mss_launch_app", "arguments": {"profile": "todo", "launch_mode": value}},
                })["result"]
                self.assertTrue(reply["isError"], reply)
                self.assertEqual(reply["structuredContent"]["code"], "INVALID_ARGUMENT")
                start.assert_not_called()

    def test_visible_launch_refuses_non_native_or_unadmitted_profile_before_spawn(self):
        self.router.initialized = True
        for kind, profile in (("onlyoffice", {"visible_native_supported": True}), ("native", {}),
                              ("native", {"visible_native_supported": 1})):
            with self.subTest(kind=kind, profile=profile):
                self.router.catalog = SimpleNamespace(apps=lambda: [{"profile": "todo"}],
                    entries={"todo": {"kind": kind}}, native_template=lambda _: profile)
                with (patch.object(mss.App, "start") as start,
                      patch.object(self.router, "reserve_storage_quota") as reserve):
                    reply = self.router.handle({
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "mss_launch_app",
                                   "arguments": {"profile": "todo", "launch_mode": "visible"}},
                    })["result"]
                self.assertTrue(reply["isError"], reply)
                self.assertEqual(reply["structuredContent"]["code"], "UNSUPPORTED_LAUNCH_MODE")
                start.assert_not_called()
                reserve.assert_not_called()

    def test_visible_stale_request_stays_failed_before_a_fresh_same_app_operation(self):
        mode = {"launch_mode": "visible", "window_visibility": "VISIBLE_AT_READY"}
        self.app.launch_mode = "visible"
        self.app.plan.launch_mode = "visible"
        self.app.identity |= mode
        self.receipt |= mode
        receipt = self.app.plan.session_root / "fixture" / "session.json"
        receipt.write_text(json.dumps(self.receipt), encoding="utf-8")
        self.peer.activity = mss.result_json({"user_seq": 8})
        rejected = self.run_action(self.args(if_user_seq=7))
        self.assert_refused(rejected, "REFUSED_STALE_USER_SEQ")
        self.assert_failed_receipt(rejected, "REFUSED_STALE_USER_SEQ")
        refused = rejected["structuredContent"]
        self.assertEqual((refused["expected_user_seq"], refused["observed_user_seq"]), (7, 8))
        self.assertIs(self.router.apps[APP_ID], self.app)

        observer = Peer()
        observer.activity = self.peer.activity
        self.app.read_peer = observer
        activity = self.router.run_tool("mss_activity", {"app_id": APP_ID})["structuredContent"]
        self.assertEqual(observer.calls, [("ui__activity", {})])
        self.assertEqual(activity["user_seq"], 8)
        fresh = self.run_action(self.args(v="blue", if_user_seq=activity["user_seq"]))["structuredContent"]
        self.assertEqual(fresh["operation_state"], "DISPATCHED")
        self.assertGreater(fresh["operation_sequence"], refused["operation_sequence"])
        self.assertNotEqual(fresh["operation_id"], refused["operation_id"])
        self.assertEqual(self.native_mutations(), [
            ("ui__ui_act", {"node": "node", "w": "1:0", "action": "select",
                            "v": "blue", "if_user_seq": 8, "json": True}),
        ])
        self.assertIs(self.router.apps[APP_ID], self.app)
        self.assert_failed_receipt(rejected, "REFUSED_STALE_USER_SEQ")

    def test_missing_or_invalid_activity_never_defaults_to_zero(self):
        for value in ({}, {'user_seq': None}, {'user_seq': True}, {'user_seq': '0'},
                      {'user_seq': -1}, {'user_seq': 1.5}, {'user_seq': 2**64}, [], None):
            with self.subTest(activity=value):
                self.peer.calls.clear()
                self.peer.activity = mss.result_json(value)
                self.assert_refused(self.run_action(self.args(if_user_seq=0)), 'REFUSED_ACTIVITY_UNAVAILABLE')

    def test_error_malformed_json_or_transport_before_action_is_controlled_refusal(self):
        for value in (NATIVE_ERROR, {'content': [{'type': 'text', 'text': 'not json'}]},
                      {'content': [{'type': 'text', 'text': '{"user_seq":NaN}'}]},
                      mss.TransportFailure('fixture read loss'), mss.ToolFailure('REMOTE_ERROR', 'fixture error')):
            with self.subTest(kind=type(value).__name__):
                self.peer.calls.clear()
                self.peer.activity = value
                self.assert_refused(self.run_action(), 'REFUSED_ACTIVITY_UNAVAILABLE')

    def test_shutdown_in_activity_read_keeps_the_shutdown_refusal(self):
        queue = self.router.shared = Queue(self.app)
        self.peer.activity = mss.RemoteShutdown("The MSS connection is closing.")

        result = self.run_action()

        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["code"], "CONNECTION_CLOSING")
        self.assertEqual(queue.finished, [("FAILED", "CONNECTION_CLOSING", "NOT_VERIFIED")])
        self.assertEqual(self.native_mutations(), [])
        self.assertEqual(self.app.state, "READY")

    def test_activity_capability_missing_does_not_dispatch(self):
        self.app.native_tools.remove('ui__activity')
        self.assert_refused(self.run_action(), 'REFUSED_ACTIVITY_UNAVAILABLE')
        self.assertNotIn('ui__activity', [name for name, _ in self.peer.calls])

    def test_deeply_nested_activity_is_refused_before_dispatch_in_queue(self):
        queue = self.router.shared = Queue(self.app)
        self.peer.activity = {'content': [{'type': 'text', 'text': '[' * 2000 + '0' + ']' * 2000}]}
        self.assert_refused(self.run_action(), 'REFUSED_ACTIVITY_UNAVAILABLE')
        self.assertEqual(queue.finished, [('FAILED', 'REFUSED_ACTIVITY_UNAVAILABLE', 'NOT_VERIFIED')])

    def test_matching_sequence_dispatched_once_with_original_native_guard(self):
        result = self.run_action()
        self.assertFalse(result['isError'])
        self.assertEqual(len(self.native_mutations()), 1)
        self.assertEqual(self.native_mutations()[0][1]['if_user_seq'], 7)
        self.assertEqual([name for name, _ in self.peer.calls], ['ui__ui', 'ui__activity', 'ui__ui_act'])
        self.assertNotEqual(result['structuredContent'].get('code'), 'PASS')

    def test_zero_is_a_real_sequence_not_a_missing_default(self):
        self.peer.activity = mss.result_json({'user_seq': 0})
        self.assertFalse(self.run_action(self.args(if_user_seq=0))['isError'])
        self.assertEqual(self.native_mutations()[0][1]['if_user_seq'], 0)

    def test_u64_activity_sequence_not_narrowed_or_float_converted(self):
        self.peer.activity = mss.result_json({'user_seq': 2**64 - 1})
        result = self.run_action()
        self.assert_refused(result, 'REFUSED_STALE_USER_SEQ')
        self.assertEqual(result['structuredContent']['observed_user_seq'], 2**64 - 1)

    def test_no_explicit_guard_keeps_existing_call_path(self):
        args = self.args()
        del args['if_user_seq']
        self.assertFalse(self.run_action(args)['isError'])
        self.assertNotIn('ui__activity', [name for name, _ in self.peer.calls])
        self.assertNotIn('if_user_seq', self.native_mutations()[0][1])

    def test_foreign_app_is_refused_before_any_native_read(self):
        with self.assertRaises(mss.ToolFailure) as caught:
            self.run_action(self.args(app_id='app_' + 'b' * 32))
        self.assertEqual(caught.exception.code, 'UNKNOWN_APP')
        self.assertEqual(self.peer.calls, [])

    def test_neighbor_activity_cannot_satisfy_this_apps_guard(self):
        neighbor = mss.App('todo', 'app_' + 'b' * 32, self.app.directory / 'neighbor')
        neighbor.peer, neighbor.state = Peer(), 'READY'
        neighbor.peer.activity = mss.result_json({'user_seq': 999999})
        self.router.apps[neighbor.app_id] = neighbor
        self.assert_refused(self.run_action(self.args(if_user_seq=999999)), 'REFUSED_STALE_USER_SEQ')
        self.assertEqual(neighbor.peer.calls, [])
        self.assertEqual(neighbor.state, 'READY')

    def test_stale_process_identity_is_refused_before_activity(self):
        self.identity_check.side_effect = OSError('fixture replaced process')
        self.assert_failed_receipt(self.run_action(), 'IDENTITY_UNVERIFIED')
        self.assertEqual(self.peer.calls, [])

    def test_wrong_window_is_refused_before_activity(self):
        self.assert_failed_receipt(self.run_action(self.args(w='2:0')), 'UNKNOWN_NODE')
        self.assertEqual([name for name, _ in self.peer.calls], ['ui__ui'])

    def test_read_only_profile_cannot_gain_dispatch_authority(self):
        self.app.plan.access = 'read-only'
        self.assert_failed_receipt(self.run_action(), 'READ_ONLY_PROFILE')
        self.assertEqual(self.peer.calls, [])

    def test_activity_guard_accepts_exact_wire_integer_for_each_route(self):
        self.router.initialized = True
        catalog = self.router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        schemas = {item["name"]: item["inputSchema"]["properties"] for item in catalog}
        self.peer.action_result = mss.result_json({"result": "handled", "ok": 1})
        self.app.artifacts.mkdir()
        (self.app.artifacts / "fixture.txt").write_text("fixture", encoding="utf-8")
        routes = (
            ("mss_ui_act", {"node": "node", "w": "1:0", "action": "select", "v": "red"}),
            ("mss_ui_type", {"node": "node", "w": "1:0", "t": "text"}),
            ("mss_ui_key", {"w": 0, "c": "Tab"}),
            ("mss_ui_mouse", {"w": 0, "k": "click", "x": 1, "y": 1}),
            ("mss_ui_drop", {"w": 0, "x": 1, "y": 1, "file": "fixture.txt"}),
        )
        for tool, target in routes:
            for sequence in (2**31, 2**63 - 1):
                with self.subTest(tool=tool, sequence=sequence):
                    self.peer.calls.clear()
                    self.peer.activity = mss.result_json({"user_seq": sequence})
                    response = self.router.handle({
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": tool, "arguments": target | {"app_id": APP_ID, "if_user_seq": sequence}},
                    })["result"]
                    self.assertFalse(response["isError"], response)
                    [(native, sent)] = self.native_mutations()
                    self.assertEqual(native, mss.ROUTES[tool][0])
                    self.assertIs(type(sent["if_user_seq"]), int)
                    self.assertEqual(sent["if_user_seq"], sequence)
                    self.assertEqual(schemas[tool]["if_user_seq"],
                                     {"type": "integer", "minimum": 0, "maximum": 2**63 - 1})

    def test_invalid_requested_sequence_rejected_by_public_validation(self):
        for value in (-1, True, '7', 1.5, 2**63, 2**64 - 1):
            with self.subTest(requested=value), self.assertRaises(mss.ToolFailure) as caught:
                self.run_action(self.args(if_user_seq=value))
            self.assertEqual(caught.exception.code, 'INVALID_ARGUMENT')
        self.assertEqual(self.peer.calls, [])

    def test_semantic_type_keeps_replace_text_and_guard(self):
        args = {'app_id': APP_ID, 'node': 'node', 'w': '1:0', 't': 'text', 'if_user_seq': 7}
        self.assertFalse(self.run_action(args, 'mss_ui_type')['isError'])
        sent = self.native_mutations()[0][1]
        self.assertEqual((sent['action'], sent['if_user_seq'], sent['t']), ('replace_text', 7, 'text'))

    def test_raw_key_mouse_and_drop_keep_guard_and_clipboard_policy(self):
        self.peer.action_result = mss.result_json({'ok': 1})
        self.app.artifacts.mkdir()
        (self.app.artifacts / 'fixture.txt').write_text('fixture', encoding='utf-8')
        for name, args in (
            ('mss_ui_key', {'w': 0, 'c': 'Tab'}),
            ('mss_ui_mouse', {'w': 0, 'k': 'click', 'x': 1, 'y': 1}),
            ('mss_ui_drop', {'w': 0, 'x': 1, 'y': 1, 'file': 'fixture.txt'}),
        ):
            with self.subTest(tool=name):
                self.peer.calls.clear()
                self.assertFalse(self.run_action(args | {'app_id': APP_ID, 'if_user_seq': 7}, name)['isError'])
                self.assertEqual(len(self.native_mutations()), 1)
                self.assertEqual(self.native_mutations()[0][1]['if_user_seq'], 7)
        self.peer.calls.clear()
        with self.assertRaises(mss.ToolFailure) as caught:
            self.run_action({'app_id': APP_ID, 'w': 0, 'c': 'KeyV', 'ctrl': True, 'if_user_seq': 7}, 'mss_ui_key')
        self.assertEqual(caught.exception.code, 'SHARED_CLIPBOARD')
        self.assertEqual(self.peer.calls, [])

    def test_race_error_after_matching_preflight_stays_unknown_and_never_replayed(self):
        self.peer.action_result = NATIVE_ERROR
        result = self.run_action()
        self.assertEqual(result['structuredContent']['code'], 'OUTCOME_UNKNOWN')
        self.assertEqual(self.app.state, 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)
        with self.assertRaises(mss.SharedError) as caught:
            self.run_action()
        self.assertEqual(caught.exception.code, 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)

    def test_timeout_after_dispatch_is_unknown_without_replay(self):
        self.peer.action_result = mss.TransportFailure('fixture timeout')
        result = self.run_action()
        self.assertTrue(result['isError'])
        fields = result['structuredContent']
        self.assertEqual((fields['code'], fields['operation_state']), ('OUTCOME_UNKNOWN', 'OUTCOME_UNKNOWN'))
        journal = self.router.shared.operation(APP_ID, fields['operation_id'])
        self.assertEqual((journal['state'], journal['code']), ('OUTCOME_UNKNOWN', 'OUTCOME_UNKNOWN'))
        self.assertEqual(self.app.state, 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)

    def test_native_error_after_applied_action_stays_unknown(self):
        self.peer.action_result = {'content': [{'type': 'text', 'text':
            'failed: {"err":"user_intervened: inspect before retrying an applied action"}'}], 'isError': True}
        result = self.run_action()
        self.assertEqual(result['structuredContent']['code'], 'OUTCOME_UNKNOWN')
        self.assertIsNot(result['structuredContent'].get('action_dispatched'), False)
        self.assertEqual(self.app.state, 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)

    def test_select_fallback_after_dispatch_is_still_unknown(self):
        self.peer.action_result = mss.result_json({'result': 'fallback'})
        result = self.run_action()
        self.assertEqual(result['structuredContent']['code'], 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)

    def test_expired_ordinary_input_does_not_reach_remote_mutation(self):
        self.app.artifacts.mkdir()
        (self.app.artifacts / "fixture.txt").write_text("fixture", encoding="utf-8")
        store = mss.Store(self.app.directory / "deadline.sqlite3", "owner",
                          {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(APP_ID, {"state": "READY"})
        self.router.shared = store
        clock = 100.0
        deadlines = []
        call = self.peer.call

        def expire_on_matching_activity(name, args, **options):
            nonlocal clock
            deadlines.append((options.get("dispatch_deadline"), options.get("reply_deadline")))
            reply = call(name, args, **options)
            if name == "ui__activity":
                clock += 1.0
            return reply

        for tool, target, lookup in (
            ("mss_ui_act", {"node": "node", "w": "1:0", "action": "select", "v": "red"}, "ui__ui"),
            ("mss_ui_type", {"node": "node", "w": "1:0", "t": "text"}, "ui__ui"),
            ("mss_ui_key", {"w": 0, "c": "Tab"}, "ui__status"),
            ("mss_ui_mouse", {"w": 0, "k": "click", "x": 1, "y": 1}, "ui__status"),
            ("mss_ui_drop", {"w": 0, "x": 1, "y": 1, "file": "fixture.txt"}, "ui__status"),
        ):
            with self.subTest(tool=tool):
                clock = 100.0
                deadlines.clear()
                self.peer.calls.clear()
                self.peer.action_result = mss.result_json({"result": "handled", "ok": 1})
                args = target | {"app_id": APP_ID, "if_user_seq": 7, "queue_timeout_ms": 100}
                with (patch("mss_shared.monotonic", side_effect=lambda: clock),
                      patch.object(mss, "monotonic", side_effect=lambda: clock),
                      patch.object(self.peer, "call", side_effect=expire_on_matching_activity)):
                    result = self.run_action(args, tool)
                fields = result["structuredContent"]
                self.assertTrue(result["isError"], result)
                self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                                 ("DEADLINE_EXPIRED", "FAILED", "NOT_APPLIED"))
                op = store.operation(APP_ID, fields["operation_id"])
                self.assertEqual((op["tool"], op["state"], op["code"], op["effect"]),
                                 (tool, "FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
                self.assertEqual(self.app.state, "READY")
                self.assertEqual(store.app(APP_ID)["state"], "READY")
                self.assertEqual([name for name, _ in self.peer.calls], [lookup, "ui__activity"])
                self.assertEqual(deadlines, [(100.1, 100.1), (100.1, 100.1)])

    def test_late_semantic_target_stops_before_activity(self):
        store = mss.Store(self.app.directory / "target.sqlite3", "owner",
                          {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(APP_ID, {"state": "READY"})
        self.router.shared = store
        clock = 100.0
        call = self.peer.call

        def expire_after_target(name, args, **options):
            nonlocal clock
            reply = call(name, args, **options)
            if name == "ui__ui":
                clock += 1.0
            return reply

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch.object(mss, "monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=expire_after_target)):
            result = self.run_action(self.args(queue_timeout_ms=100))

        fields = result["structuredContent"]
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("DEADLINE_EXPIRED", "FAILED", "NOT_APPLIED"))
        receipt = store.operation(APP_ID, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "DEADLINE_EXPIRED", "NOT_APPLIED"))
        self.assertEqual([name for name, _ in self.peer.calls], ["ui__ui"])
        self.assertEqual(self.app.state, "READY")
        self.assertEqual(store.app(APP_ID)["state"], "READY")

    def test_semantic_activity_lost_after_deadline_keeps_existing_refusal(self):
        store = mss.Store(self.app.directory / "activity.sqlite3", "owner",
                          {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(APP_ID, {"state": "READY"})
        self.router.shared = store
        clock = 100.0
        call = self.peer.call
        self.peer.activity = mss.TransportFailure("Fixture activity reply lost")

        def expire_during_activity(name, args, **options):
            nonlocal clock
            if name == "ui__activity":
                clock += 1.0
            return call(name, args, **options)

        with (patch("mss_shared.monotonic", side_effect=lambda: clock),
              patch.object(mss, "monotonic", side_effect=lambda: clock),
              patch.object(self.peer, "call", side_effect=expire_during_activity)):
            result = self.run_action(self.args(queue_timeout_ms=100))

        self.assert_refused(result, "REFUSED_ACTIVITY_UNAVAILABLE")
        fields = result["structuredContent"]
        receipt = store.operation(APP_ID, fields["operation_id"])
        self.assertEqual((receipt["state"], receipt["code"], receipt["effect"]),
                         ("FAILED", "REFUSED_ACTIVITY_UNAVAILABLE", "NOT_VERIFIED"))
        self.assertEqual(self.app.state, "READY")
        self.assertEqual(store.app(APP_ID)["state"], "READY")

    def test_ordinary_activity_refusal_with_lost_journal_write_keeps_app_available(self):
        store = mss.Store(self.app.directory / "preflight.sqlite3", "owner",
                          {"pid": 1, "birth": 1, "windows_session": 1}, lambda _: True)
        store.publish(APP_ID, {"state": "READY"})
        self.router.shared = store
        self.peer.activity = mss.result_json({"user_seq": 8})
        with patch.object(store, "finish", side_effect=sqlite3.OperationalError("fixture write unavailable")):
            refused = self.run_action()
        fields = refused["structuredContent"]
        self.assertTrue(refused["isError"])
        self.assertEqual((fields["code"], fields["operation_state"], fields["effect"]),
                         ("COORDINATION_UNAVAILABLE", "CANCELLED", "NOT_DISPATCHED"))
        op = store.operation(APP_ID, fields["operation_id"])
        self.assertEqual((op["state"], op["effect"]), ("CANCELLED", "NOT_APPLIED"))
        self.assertEqual(self.native_mutations(), [])
        self.assertEqual(store.app(APP_ID)["state"], "READY")

        followup = self.run_action(self.args(if_user_seq=8))
        self.assertFalse(followup["isError"], followup)
        self.assertEqual((followup["structuredContent"]["operation_state"], followup["structuredContent"]["effect"]),
                         ("DISPATCHED", "NOT_VERIFIED"))
        self.assertEqual(len(self.native_mutations()), 1)

    def test_queued_preflight_runs_after_turn_and_records_failed_not_unknown(self):
        queue = self.router.shared = Queue(self.app)
        queue.on_turn = lambda: setattr(self.peer, 'activity', mss.result_json({'user_seq': 8}))
        self.assert_refused(self.run_action(), 'REFUSED_STALE_USER_SEQ')
        self.assertEqual(queue.finished, [('FAILED', 'REFUSED_STALE_USER_SEQ', 'NOT_VERIFIED')])

    def test_revoked_permission_is_refused_before_activity(self):
        queue = self.router.shared = Queue(self.app)
        queue.allowed = False
        with self.assertRaises(mss.SharedError):
            self.run_action()
        self.assertEqual(self.peer.calls, [])

    def test_permission_revoked_while_waiting_is_rechecked_before_activity(self):
        queue = self.router.shared = Queue(self.app)
        queue.on_turn = lambda: setattr(queue, 'allowed', False)
        result = self.run_action()
        self.assertTrue(result['isError'])
        self.assertEqual(result['structuredContent']['code'], 'ACCESS_DENIED')
        self.assertEqual(queue.finished, [('FAILED', 'ACCESS_DENIED', 'NOT_VERIFIED')])
        self.assertEqual(self.peer.calls, [])

    def test_queued_postdispatch_error_marks_unknown(self):
        queue = self.router.shared = Queue(self.app)
        self.peer.action_result = NATIVE_ERROR
        result = self.run_action()
        self.assertEqual(result['structuredContent']['code'], 'OUTCOME_UNKNOWN')
        self.assertEqual(queue.finished, [('OUTCOME_UNKNOWN', 'OUTCOME_UNKNOWN', 'NOT_VERIFIED')])
        self.assertEqual(queue.row['state'], 'OUTCOME_UNKNOWN')
        self.assertEqual(len(self.native_mutations()), 1)


if __name__ == '__main__':
    unittest.main()
