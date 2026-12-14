"""Model-free tests for the limited Toolkit compatibility compiler."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import compile_aiui_sequence as compiler


APP_ID = "app_" + "a" * 32
WINDOW = "1:0"
SESSION = "app"
# Argument names and Toolkit ID form from public-form.aiui.json at c3b168ba.
AUTOMATION_ID = "window.main/body/form.main/input.name"
PATH = "root/form/input_name"
VALUE = "Toolkit demo Привет ✓"
BINDINGS = {AUTOMATION_ID: PATH}
CONTEXT = {"app_id": APP_ID, "window": WINDOW, "session": SESSION, "if_user_seq": 95}


def step(op, value=VALUE, **extra):
    return dict({"op": op, "session": SESSION, "id": AUTOMATION_ID, "value": value}, **extra)


def script(*steps, **extra):
    return dict({"version": 1, "name": "limited-public-form", "application": {},
                 "options": {"stop_on_error": True}, "steps": list(steps)}, **extra)


class ToolkitSequenceTests(unittest.TestCase):
    def compile(self, source, bindings=BINDINGS, **overrides):
        return compiler.compile_sequence(source, bindings, **dict(CONTEXT, **overrides))

    def test_exact_set_and_wait_keep_window_and_independent_verification(self):
        source = script(step("set_value"), step("wait_for_value", contains=False, timeout_ms=350))
        original = deepcopy(source)
        target = {"path": PATH}
        verify = {"target": target, "value": VALUE}
        self.assertEqual(self.compile(source), {
            "app_id": APP_ID, "w": WINDOW, "if_user_seq": 95, "timeout_ms": 10000,
            "steps": [
                {"action": "set_value", "target": target, "value": VALUE, "verify": verify},
                {"action": "expect", "verify": verify, "wait_ms": 350},
            ],
        })
        self.assertEqual(source, original)

    def test_wait_for_empty_literal_and_pinned_default_timeout(self):
        self.assertEqual(self.compile(script(step("wait_for_value", "")))["steps"], [{
            "action": "expect", "verify": {"target": {"path": PATH}, "value": ""},
            "wait_ms": 5000,
        }])

    def test_late_physical_step_refuses_entire_script(self):
        source = script(step("set_value"), {
            "op": "click", "session": SESSION, "id": "window.main/body/form.main/button.create",
            "postcondition": {"value_changes": {"id": "window.main/body/result.message",
                                               "to": "Result: Toolkit demo"}},
        })
        with self.assertRaisesRegex(compiler.UnsupportedScript, r"step 2 operation"):
            self.compile(source)

    def test_unsupported_toolkit_operations_are_not_approximated(self):
        for op in ["session.open", "session.close", "inspect_ui", "wait_for_automation_id",
                   "input", "focus", "get_runtime_health", "screenshot_window",
                   "windows_export_evidence", "press", "keyboard_press", "pointer_click"]:
            with self.subTest(op=op), self.assertRaisesRegex(compiler.UnsupportedScript, "operation"):
                self.compile(script(step(op)))

    def test_unapproved_flow_launch_and_claims_rejected(self):
        for extra in [
            {"application": {"command": "canary.exe"}},
            {"application": {"window_title": "Todo"}},
            {"options": {"stop_on_error": True, "evidence_on_failure": True}},
            {"options": {"stop_on_error": False}},
            {"options": {"stop_on_error": 1}},
            {"setup": [{"op": "session.open"}]},
            {"teardown": [{"op": "session.close"}]},
            {"claims": {"result": "PASS"}},
            {"version": True},
        ]:
            with self.subTest(extra=extra), self.assertRaises(compiler.UnsupportedScript):
                self.compile(script(step("set_value"), **extra))

    def test_step_extras_cannot_change_arguments_or_conditions(self):
        for extra in [
            {"session": "foreign"},
            {"w": "2:0"},
            {"app_id": "app_foreign"},
            {"postcondition": {"value_changes": {"id": AUTOMATION_ID, "to": VALUE}}},
            {"expect_error": "PASS"},
            {"retry": 1},
            {"repeat_until": {"value": VALUE}},
            {"when": {"var": "go", "equals": True}},
            {"save_as": "observation"},
        ]:
            with self.subTest(extra=extra), self.assertRaises(compiler.UnsupportedScript):
                self.compile(script(step("set_value", **extra)))

    def test_no_heuristic_bindings_or_substitution(self):
        for bindings in [{PATH: PATH}, {AUTOMATION_ID: ""}, {AUTOMATION_ID: "  "},
                         {AUTOMATION_ID: "\nroot/input"}, {AUTOMATION_ID: "a" * 257}]:
            with self.subTest(bindings=bindings), self.assertRaises(compiler.UnsupportedScript):
                self.compile(script(step("set_value")), bindings)
        with self.assertRaises(compiler.UnsupportedScript):
            self.compile(script(step("set_value", id="${selector}")), {"${selector}": PATH})
        with self.assertRaises(compiler.UnsupportedScript):
            self.compile(script(step("set_value", "${text}")))

    def test_wait_bounds_and_exactness(self):
        for extra in [{"contains": True}, {"contains": 0}, {"timeout_ms": 0},
                      {"timeout_ms": 10001}, {"timeout_ms": True}, {"poll_ms": 100}]:
            with self.subTest(extra=extra), self.assertRaises(compiler.UnsupportedScript):
                self.compile(script(step("wait_for_value", **extra)))

    def test_request_identity_shape_and_budget(self):
        for overrides in [{"app_id": "invalid"}, {"window": "1"},
                          {"if_user_seq": True}, {"if_user_seq": -1},
                          {"if_user_seq": 1 << 63}, {"timeout_ms": 30001}, {"timeout_ms": 0}]:
            with self.subTest(overrides=overrides), self.assertRaises(compiler.UnsupportedScript):
                self.compile(script(step("set_value")), **overrides)

    def test_counts_types_unicode_and_serialized_bytes(self):
        cases = [
            (script(), "between 1 and 8"),
            (script(*[step("wait_for_value") for _ in range(9)]), "between 1 and 8"),
            (script(step("set_value", 123)), "literal Unicode"),
            (script(step("set_value", "a" * 1025)), "literal Unicode"),
            (script(step("set_value", "\ud800")), "literal Unicode"),
            (script(step("set_value", "x\x00y")), "literal Unicode"),
            (script(step("set_value", "я" * 700)), "exceed 8192"),
        ]
        for source, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(compiler.UnsupportedScript, reason):
                self.compile(source)

    def test_cli_writes_only_argument_json_then_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "sample.aiui.json"
            bindings = Path(temporary) / "bindings.json"
            source.write_text(json.dumps(script(step("set_value"))), encoding="utf-8")
            bindings.write_text(json.dumps(BINDINGS), encoding="utf-8")
            argv = [str(source), "--bindings", str(bindings), "--app-id", APP_ID,
                    "--window", WINDOW, "--session", SESSION, "--if-user-seq", "95"]
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(compiler.main(argv), 0)
            self.assertEqual(json.loads(stdout.getvalue()), self.compile(script(step("set_value"))))
            self.assertEqual(stderr.getvalue(), "")
            source.write_text('{"version":1,"version":2}', encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(compiler.main(argv), 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("UNSUPPORTED: JSON object has duplicate keys", stderr.getvalue())

    def test_cli_json_reader_refuses_invalid_encodings_and_unbounded_documents(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "sample.aiui.json"
            cases = {
                "invalid UTF-8": b"\xff",
                "NaN": b'{"number":NaN}',
                "float overflow": b'{"number":1e9999}',
                "long integer": b"1" * 5000,
                "deep nesting": b"[" * 2500 + b"]" * 2500,
                "oversize": b" " * (compiler.MAX_FILE_BYTES + 1),
            }
            for name, payload in cases.items():
                with self.subTest(name=name):
                    source.write_bytes(payload)
                    with self.assertRaises(compiler.UnsupportedScript):
                        compiler.load_json(source)


if __name__ == "__main__":
    unittest.main()
