"""Compile a bounded Toolkit subset to arguments for the existing MSS sequence tool."""

import argparse
import json
from pathlib import Path
import re
import sys


MAX_FILE_BYTES = 32768
MAX_REQUEST_BYTES = 8192
MAX_STEPS = 8
MAX_LOCATOR_CHARS = 256
MAX_VALUE_CHARS = 1024
TOOLKIT_DEFAULT_WAIT_MS = 5000


class UnsupportedScript(ValueError):
    """The request is outside the compiler's admitted subset."""


def require(condition, reason):
    if not condition:
        raise UnsupportedScript(reason)


def bounded_int(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def locator(value):
    return (isinstance(value, str) and 0 < len(value) <= MAX_LOCATOR_CHARS
            and value == value.strip() and value.isprintable())


def compile_sequence(script, bindings, *, app_id, window, session, if_user_seq,
                     timeout_ms=10000):
    """Return one request without reading state or calling MCP.

    Use explicit bindings from Toolkit IDs to current Makepad paths. The caller
    supplies the observed window, user sequence and one already-owned session
    alias. MSS verifies ownership, action availability and all effects at run
    time. Every translated mutation requires a fresh exact value readback.
    """
    require(isinstance(app_id, str) and re.fullmatch(r"app_[a-zA-Z0-9_-]{1,128}", app_id),
            "an explicit MSS App ID is required")
    require(isinstance(window, str) and re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", window),
            "an explicit composite Makepad window ID is required")
    require(locator(session) and "${" not in session,
            "one literal Toolkit session alias is required")
    require(bounded_int(if_user_seq, 0, (1 << 63) - 1),
            "an observed if_user_seq is required")
    require(bounded_int(timeout_ms, 1, 30000), "timeout_ms must be within 1–30000")
    require(isinstance(bindings, dict) and bindings
            and all(locator(key) and locator(path) for key, path in bindings.items()),
            "bindings must map Toolkit IDs to explicit Makepad paths")

    require(isinstance(script, dict)
            and set(script) == {"version", "name", "application", "options", "steps"},
            "version, name, empty application, options and steps are the only supported fields")
    require(type(script["version"]) is int and script["version"] == 1 and locator(script["name"]),
            "a named Toolkit version 1 script is required")
    require(script["application"] == {}, "application launch or selection fields are unsupported")
    options = script["options"]
    require(isinstance(options, dict) and set(options) == {"stop_on_error"}
            and options["stop_on_error"] is True, "options must contain only stop_on_error=true")

    source_steps = script["steps"]
    require(isinstance(source_steps, list) and 1 <= len(source_steps) <= MAX_STEPS,
            "script must contain between 1 and 8 steps")
    steps = []
    for index, step in enumerate(source_steps, 1):
        prefix = f"step {index}"
        require(isinstance(step, dict), f"{prefix} must be an object")
        operation = step.get("op")
        require(operation in ("set_value", "wait_for_value"),
                f"{prefix} operation is outside the supported subset")
        required = {"op", "session", "id", "value"}
        allowed = required if operation == "set_value" else required | {"contains", "timeout_ms"}
        require(required <= set(step) <= allowed, f"{prefix} has missing or unsupported fields")
        require(step["session"] == session, f"{prefix} does not use the declared session alias")
        require(locator(step["id"]) and "${" not in step["id"] and step["id"] in bindings,
                f"{prefix} requires an explicit Makepad path binding")
        value = step["value"]
        require(isinstance(value, str) and len(value) <= MAX_VALUE_CHARS
                and re.search(r"[\x00\ud800-\udfff]", value) is None and "${" not in value,
                f"{prefix} requires a literal Unicode value of at most 1024 characters")
        target = {"path": bindings[step["id"]]}
        verify = {"target": target, "value": value}
        if operation == "set_value":
            steps.append({"action": "set_value", "target": target, "value": value, "verify": verify})
        else:
            require(step.get("contains", False) is False, f"{prefix} supports only exact value waits")
            wait_ms = step.get("timeout_ms", TOOLKIT_DEFAULT_WAIT_MS)
            require(bounded_int(wait_ms, 1, 10000), f"{prefix} timeout_ms must be within 1–10000")
            steps.append({"action": "expect", "verify": verify, "wait_ms": wait_ms})

    request = {
        "app_id": app_id, "w": window, "if_user_seq": if_user_seq,
        "timeout_ms": timeout_ms, "steps": steps,
    }
    require(len(encode_request(request)) <= MAX_REQUEST_BYTES,
            "compiled tool arguments exceed 8192 bytes")
    return request


def encode_request(request):
    return json.dumps(request, separators=(",", ":"))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "JSON object has duplicate keys")
        result[key] = value
    return result


def bounded_json_integer(value):
    require(len(value.removeprefix("-")) <= 20, "JSON integer exceeds the admitted size")
    return int(value)


def reject_non_integer(_value):
    raise UnsupportedScript("JSON numbers must be finite integers")


def require_shallow_json(value, depth=0):
    require(depth <= 3, "JSON nesting exceeds the supported script shape")
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return
    for child in children:
        require_shallow_json(child, depth + 1)


def load_json(path):
    with path.open("rb") as source:
        payload = source.read(MAX_FILE_BYTES + 1)
    require(len(payload) <= MAX_FILE_BYTES, "JSON file exceeds 32768 bytes")
    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object,
                           parse_int=bounded_json_integer, parse_float=reject_non_integer,
                           parse_constant=reject_non_integer)
        require_shallow_json(value)
        return value
    except UnsupportedScript:
        raise
    except (ValueError, RecursionError) as exc:
        raise UnsupportedScript("input must be a UTF-8 JSON document") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", type=Path, help="version 1 .aiui.json document")
    parser.add_argument("--bindings", type=Path, required=True,
                        help="JSON object mapping Toolkit IDs to observed Makepad paths")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--window", required=True)
    parser.add_argument("--session", required=True, help="Toolkit alias for the owned MSS instance")
    parser.add_argument("--if-user-seq", type=int, required=True)
    parser.add_argument("--timeout-ms", type=int, default=10000)
    args = parser.parse_args(argv)
    try:
        request = compile_sequence(
            load_json(args.script), load_json(args.bindings), app_id=args.app_id,
            window=args.window, session=args.session, if_user_seq=args.if_user_seq,
            timeout_ms=args.timeout_ms,
        )
    except UnsupportedScript as exc:
        print(f"UNSUPPORTED: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("ERROR: cannot read script or bindings", file=sys.stderr)
        return 1
    # ASCII output keeps redirection portable across Windows shell encodings.
    print(encode_request(request))
    return 0


if __name__ == "__main__":
    sys.exit(main())
