"""The in-flight Writer fragment wire contract for MSS private transfers."""

import hashlib
import json


FORMAT = "writer-rich-text"
EXPORT_TOOL = "writer__export_fragment"
PASTE_TOOL = "writer__paste_fragment"
REFUSALS = (
    "DESTINATION_NOT_READY",
    "EMPTY_CLIPBOARD",
    "EMPTY_SELECTION",
    "SOURCE_NOT_READY",
    "INVALID_FRAGMENT",
    "FRAGMENT_TOO_LARGE",
    "PASTE_REFUSED",
)
MAX_RUNS = 64
MAX_FRAGMENT_BYTES = 8192
MAX_ESCAPED_ARGS_BYTES = 16000
COUNT_FIELDS = ("inserted_chars", "bold_chars", "italic_chars")


class WriterFragmentError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def refusal_code(value):
    if isinstance(value, dict) and value.get("status") == "refused":
        code = value.get("code")
        if isinstance(code, str) and code in REFUSALS:
            return code
    return None


def fragment_metadata(fragment):
    if not (isinstance(fragment, dict) and fragment.keys() == {"format", "version", "runs"}
            and fragment["format"] == FORMAT and type(fragment["version"]) is int
            and fragment["version"] == 1 and isinstance(fragment["runs"], list)
            and 0 < len(fragment["runs"]) <= MAX_RUNS):
        raise WriterFragmentError("INVALID_FRAGMENT",
                                  "Source did not export a supported Writer fragment.")
    runs = fragment["runs"]
    if not all(isinstance(run, dict) and run.keys() == {"text", "style"}
               and isinstance(run["text"], str) and bool(run["text"]) and isinstance(run["style"], dict)
               and all(type(run["style"].get(key)) is bool for key in ("bold", "italic")) for run in runs):
        raise WriterFragmentError("INVALID_FRAGMENT", "Source exported invalid Writer runs.")
    try:
        encoded = json.dumps(fragment, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        escaped_args = json.dumps({"fragment": fragment}, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError) as error:
        raise WriterFragmentError("INVALID_FRAGMENT", "Source exported invalid Writer data.") from error
    if len(encoded) > MAX_FRAGMENT_BYTES or len(escaped_args) > MAX_ESCAPED_ARGS_BYTES:
        raise WriterFragmentError("FRAGMENT_TOO_LARGE", "Writer fragment exceeds the transfer limit.")
    return {
        "fragment_sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded), "runs": len(runs),
        "inserted_chars": sum(len(run["text"]) for run in runs),
        "bold_chars": sum(len(run["text"]) for run in runs if run["style"]["bold"]),
        "italic_chars": sum(len(run["text"]) for run in runs if run["style"]["italic"]),
    }


def matches_paste(reply, metadata):
    return (isinstance(reply, dict) and reply.get("status") == "applied" and reply.get("model_match") is True
            and all(type(reply.get(key)) is int and reply[key] == metadata[key] for key in COUNT_FIELDS))
