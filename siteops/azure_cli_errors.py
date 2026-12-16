# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read a failed Azure CLI call's stderr in the forms of the command that wrote it.

Each command writes its own forms, so the caller names the command, and
`parse` reads only the first error record: the first `ERROR: ` line and
what follows it, or all of stderr when there is no such line. It returns
the provider neutral evidence of `siteops.arm_failures`, which the rules
there classify, so no rule reads Azure CLI's text.

A closed list of Azure CLI's own messages counts where the record starts:
its refusal to send a token to an endpoint without TLS, which must fill
the line, a subscription it cannot find and a sign in it needs. For
`Command.SDK` and `Command.DEPLOYMENT`, which send their requests through an
Azure SDK client, a connection that the HTTP client lost, could not open,
could not resolve or timed out on counts only as the whole record, in the
exact form that `urllib3` 1.26 or 2 gives it. `Command.SDK`, whose responses
Azure CLI always frames, also counts a leading `status code: <status>`.

Otherwise the record counts only in one of the command's own forms:

- `Command.REST`, `az rest`: `<reason phrase>(<response body>)`, or the
  reason phrase alone. The reason phrase is words of letters, or none. The
  body runs from the parenthesis right after it to the parenthesis that
  ends stderr, which only the advice Azure CLI adds to a 401 with a claims
  challenge can follow. The code is a string `error.code` at the root of a
  body that is one JSON document.
- `Command.SDK`, a command that uses an Azure SDK client, such as
  `az resource show`: `(<code>) <message>`, or `Operation returned an
  invalid status '<reason phrase>'` alone on its line for a response
  without a code. Without an `ERROR: ` line, a leading `Code: <code>` line
  also counts. The code `None` is the client's word for a missing code.
- `Command.DEPLOYMENT`, `az deployment ... create`: its handler prints a
  failed request's raw body as the record, so the record can hold any text
  the server sent, and no Azure SDK form counts. A JSON error that starts
  the record and ends its line counts, across lines if the server wrapped
  it: an ARM error envelope, `{"error": {"code": ...}}`, or the error object
  Azure CLI writes for a deployment that validation refused. Only a code
  at its root counts. The object, and the rest of the line it ends, must
  fit in the record's first 65,536 characters, where text that `run_text`
  decoded has one character for each line break. JSON's own grammar
  applies, so `NaN` and `Infinity` are not JSON. Azure CLI 2.73.0 to
  2.94.1 cannot print a failed PUT's body and print a traceback instead,
  which counts only in its exact shape, whatever the size of its message:
  the header Azure CLI writes for it, at most 64 indented frame lines that
  pass through the deployment PUT, one exception line from azure-core, and
  the error handler's own failure at the end. Only the code, or the reason
  phrase alone on the line, that starts the exception line counts.
- `Command.LOCAL`, a command that sends no request, such as `az cloud show`,
  has no server forms.

Anything else is opaque, and no message, body or later line is searched. So
nothing a server writes inside a response names a local failure, and only a
code or a reason phrase in its own position names a response. A raw body
that Azure CLI prints as the record, as 2.70.0 to 2.72.0 do and as releases
with the fix for the traceback above will, is the exception: it reads as if
Azure CLI wrote it. The absence check before a resend, not the parser,
guards against a body that imitates a transient failure, and ARM's JSON
error bodies do not imitate Azure CLI's own refusals.

`parse` neither bounds nor changes its text. Its callers pass stderr as
`process_supervision.run_text` decodes it, at most 64 MiB with universal
newlines, or a resource read's stderr, at most 32 KiB.
"""

from __future__ import annotations

import json
import re
from enum import Enum
from types import MappingProxyType

from siteops.arm_failures import (
    SERVER_ERROR_CODES,
    SERVER_ERROR_REASONS,
    THROTTLING_CODES,
    THROTTLING_REASONS,
    Evidence,
    LocalDiagnostic,
    Opaque,
    ServerResponse,
    TransportFailure,
    folded,
    read_error_code,
)

__all__ = [
    "SERVER_ERROR_CODES",
    "SERVER_ERROR_REASONS",
    "THROTTLING_CODES",
    "THROTTLING_REASONS",
    "Command",
    "LocalDiagnostic",
    "Opaque",
    "ServerResponse",
    "TransportFailure",
    "classify",
    "deployment_evidence",
    "folded",
    "missing_parameter_detail",
    "parse",
]


class Command(Enum):
    """The Azure CLI command whose stderr is read, which decides the forms it can hold."""

    REST = "az rest"
    SDK = "a command that uses an Azure SDK client"
    DEPLOYMENT = "az deployment create"
    LOCAL = "a command that sends no request"


_ERROR_LINE = re.compile(r"^ERROR: ", re.MULTILINE)
# Azure CLI 2.94.1's own messages, from `azure.cli.core`: `_profile`, `auth.msal_credentials`,
# `auth.identity`, the advice in `util`, Microsoft Entra ID's `AADSTS` errors, and the refusal of the
# HTTP policy in `aaz` and azure-core to send a token to an `http` endpoint.
_LOCAL_MESSAGES = (
    (
        re.compile(r"Bearer token authentication is not permitted for non-TLS protected \(non-https\) URLs\."
                   r"[ \t]*(?=\r?\n|\Z)"),
        "INVALID_ENDPOINT",
    ),
    (re.compile(r"Subscription '[^'\r\n]*' not found\b|No subscription found\."), "SUBSCRIPTION_MISSING"),
    (
        re.compile(
            r"Please run 'az login'|AADSTS[0-9]+:|Interactive authentication is needed\.|"
            r"User '[^'\r\n]*' does not exist in MSAL token cache\.|Can't find token from MSAL cache\.|"
            r"Could not retrieve credential from local cache for service principal "
        ),
        "NOT_LOGGED_IN",
    ),
)
# What Azure CLI 2.70.0 to 2.94.1 print, through azure-core, for a connection that `requests` and `urllib3`
# report lost, refused, unresolved or timed out, as the whole record. `urllib3` 1.26, which Azure CLI 2.70.0
# to 2.74.0 ship, names a connection by its object, and `urllib3` 2.6 and later by its host and port.
# `urllib3` 2.5, in Azure CLI 2.75.0 to 2.81.0, names it by its object in a name failure.
_HOST = r"host='[^'\r\n]+', port=[0-9]+"
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_OS_ERROR = r"\[(?:Errno|WinError) -?[0-9]+\] [^\r\n]+"
_CONNECTION_OBJECT = r"<urllib3\.connection\.HTTPS?Connection object at 0x[0-9A-Fa-f]+>"
_CONNECTION = rf"HTTPS?Connection\({_HOST}\)"
_CONNECTION_REPR = rf"<HTTPS?Connection\({_HOST}\) at 0x[0-9A-Fa-f]+>"
_TRANSPORT = re.compile(
    r"(?:\('Connection aborted\.', [A-Za-z][A-Za-z0-9_]*\([^\r\n]*\)\)"
    rf"|HTTPS?ConnectionPool\({_HOST}\): Read timed out\. \(read timeout={_NUMBER}\)"
    rf"|\((?:{_CONNECTION_OBJECT}|{_CONNECTION_REPR}), 'Connection to [^'\r\n]+ timed out\. "
    rf"\(connect timeout={_NUMBER}\)'\)"
    rf"|(?:{_CONNECTION_OBJECT}|{_CONNECTION}): Failed to establish a new connection: {_OS_ERROR}"
    rf"|(?:{_CONNECTION_OBJECT}|{_CONNECTION}): Failed to resolve '[^'\r\n]+' \({_OS_ERROR}\))"
    r"[ \t]*(?:\r?\n)?"
)
_TRANSPORT_COMMANDS = frozenset({Command.SDK, Command.DEPLOYMENT})
# A status line that leads the record, which only a command with an Azure SDK client counts: `az rest` writes
# none, and `az deployment ... create` can print a raw body that holds one.
_STATUS = re.compile(r"status code:[ \t]*(?P<status>403|404|429|5[0-9][0-9])\b", re.IGNORECASE)
_STATUS_CATEGORIES = MappingProxyType({"403": "FORBIDDEN", "404": "NOT_FOUND", "429": "THROTTLED"})
# `az rest`: a reason phrase of words of letters, joined by spaces, tabs, hyphens or apostrophes, then the
# body in parentheses right after it. Either can be missing, and the body ends with the last parenthesis.
_REST_RECORD = re.compile(r"(?P<reason>[A-Za-z]+(?:[ \t'-]+[A-Za-z]+)*)?(?:\((?P<body>.*)\))?(?:\r?\n)?", re.DOTALL)
# The advice Azure CLI 2.94.1 adds after a 401 with a claims challenge, in `azure.cli.core.util`.
_SIGN_IN_ADVICE = re.compile(
    r"\r?\nInteractive authentication is needed\. Please run:\r?\naz logout\r?\naz login[ \t]*(?:\r?\n)?\Z"
)
# An ARM code: letters, digits, dots, underscores and hyphens, such as Microsoft Graph's
# `Authorization_RequestDenied`. An Azure SDK client writes `None` for a response without one.
_CODE = r"[A-Za-z][A-Za-z0-9._-]{0,63}"
_CODE_TOKEN = re.compile(_CODE)
_NO_CODE = "None"
# An Azure SDK client: the ARM code in parentheses leads the message, then a space or the line's end.
_SDK_CODE = re.compile(rf"\((?P<code>{_CODE})\)(?=[ \t\r\n]|\Z)")
# azure-core's message for a response without a code, which fills its line.
_INVALID_STATUS = re.compile(r"Operation returned an invalid status '(?P<reason>[^'\r\n]*)'[ \t]*(?=\r?\n|\r?\Z)")
_CODE_LINE = re.compile(rf"[ \t]*Code:[ \t]*(?P<code>{_CODE})[ \t]*(?=\r?\n|\Z)")
_JSON_SPACE = " \t\r\n"
_LINE_END = re.compile(r"[ \t]*(?:\r?\n|\Z)")
# The characters of a deployment record, from its start, that hold its JSON error object and the rest of the
# line the object ends. White space at the record's start counts toward the limit. Text before the record and
# a long tail after the object's line cost no work.
_JSON_LIMIT = 65536
# Azure CLI 2.73.0 to 2.94.1, for a failed deployment PUT: `handle_template_based_exception` reads a body
# the SDK already consumed, and `handle_exception` prints the traceback. Frames are indented by two spaces,
# so no server text can stand among them, and the first line that is not indented is the exception that the
# PUT raised. A pip or package install prints source lines and caret lines in the frames as well, so the
# walk is bounded by indented lines rather than frames.
_TRACEBACK_HEAD = re.compile(
    r"The command failed with an unexpected error\. Here is the traceback:\r?\n"
    r"ERROR: The content for this response was already consumed\r?\n"
    r"Traceback \(most recent call last\):\r?\n"
)
_TRACEBACK_FRAME_LINES = 64
_SUBMISSION_FRAME = re.compile(
    r'  File "[^"\r\n]+", line [0-9]+, in _create_or_update(?:_at_subscription_scope)?_initial\r?'
)
_RAISED = re.compile(
    r"azure\.core\.exceptions\.(?:HttpResponseError|ClientAuthenticationError|ResourceNotFoundError|"
    r"ResourceExistsError|ResourceNotModifiedError): "
)
_TRACEBACK_TAIL_LINES = 20
_TRACEBACK_TAIL = re.compile(
    r'  File "[^"\r\n]+", line [0-9]+, in handle_template_based_exception\r?\n'
    r"(?:  [^\r\n]+\r?\n){1,16}"
    r"RuntimeError: The content for this response was already consumed\r?\n"
    r"To check existing issues, please visit: https://github\.com/Azure/azure-cli/issues[ \t]*(?:\r?\n)?\Z"
)
# Azure CLI's own lines for template parameters without a value. With `--no-prompt` it warns and still asks
# Azure to validate the deployment, so the warning counts only beside the template rejection that follows
# it. Azure CLI 2.73.0 to 2.77.0 print the bare consumed line below for any failed validation, which sends no
# PUT, so beside the warning that line counts too. Without `--no-prompt` Azure CLI refuses, or, where stdin
# counts as a terminal, asks on stdout and fails to read the answer.
_MISSING_PARAMETERS = "Missing input parameters: "
_MISSING_PARAMETERS_WARNING = re.compile(r"^WARNING: Missing input parameters: ", re.MULTILINE)
_END_OF_INPUT = re.compile(
    r"(?:The command failed with an unexpected error\. Here is the traceback:\r?\nERROR: )?"
    r"EOF when reading a line[ \t]*(?:\r?\n|\Z)"
)
_PARAMETER_PROMPT = re.compile(r"Please provide \S+ value for '[^'\r\n]+'")
_PROMPT_LIMIT = 8192
_TEMPLATE_REJECTIONS = frozenset({"invalidtemplate", "invalidtemplatedeployment"})
_FAILED_VALIDATION = re.compile(r"The content for this response was already consumed[ \t]*(?:\r?\n)?")


def _not_json(constant: str) -> object:
    """Refuse `NaN`, `Infinity` and `-Infinity`, which Python's decoder admits but JSON does not."""
    raise ValueError(f"{constant} is not JSON")


_DECODER = json.JSONDecoder(parse_constant=_not_json)


def _document(text: str) -> object:
    """The JSON document that all of `text` holds, or None."""
    try:
        return _DECODER.decode(text)
    except (ValueError, RecursionError):
        return None


def _code(value: object) -> str | None:
    """`value` when it is an ARM code, else None."""
    return value if isinstance(value, str) and value != _NO_CODE and _CODE_TOKEN.fullmatch(value) else None


def _envelope_code(document: object) -> str | None:
    """The `error.code` of an ARM error envelope at the root of `document`, if it is an ARM code, or None."""
    error = document.get("error") if isinstance(document, dict) else None
    return _code(error.get("code")) if isinstance(error, dict) else None


def _rest_response(text: str, start: int) -> ServerResponse | Opaque:
    advice = _SIGN_IN_ADVICE.search(text, start)
    record = _REST_RECORD.fullmatch(text, start, len(text) if advice is None else advice.start())
    if record is None or record["reason"] is None and record["body"] is None:
        return Opaque()
    body = record["body"]
    return ServerResponse(None if body is None else _envelope_code(_document(body)), record["reason"], advice is not None)


def _deployment_error(window: str, start: int, whole: bool) -> ServerResponse | Opaque:
    """The code of the JSON object at `start` of `window`, which must also hold the rest of its line.

    `window` is the record's budget, and `whole` says whether it reaches the end of stderr. The object is an
    ARM error envelope, `{"error": {"code": ...}}`, or the error object itself, with a message beside its
    code. It can span lines, as a server wraps it. Anything that is not one whole object is opaque, and what
    follows its line, such as Azure CLI's inner errors or another record, is not read.
    """
    try:
        document, end = _DECODER.raw_decode(window, start)
    except (ValueError, RecursionError):
        return Opaque()
    line_end = _LINE_END.match(window, end)
    # A match at the window's end is a line end only when the window is the rest of stderr.
    if line_end is None or not whole and not window.endswith("\n", 0, line_end.end()):
        return Opaque()
    if not isinstance(document, dict):
        return Opaque()
    if "error" in document:
        return ServerResponse(_envelope_code(document))
    message = document.get("message")
    return ServerResponse(_code(document.get("code")) if isinstance(message, str) else None)


def _last_lines(text: str, count: int) -> str:
    """The last `count` lines of `text`, a final line break included."""
    position = len(text) - 1 if text.endswith("\n") else len(text)
    for _ in range(count):
        position = text.rfind("\n", 0, position)
        if position < 0:
            return text
    return text[position + 1:]


def _put_traceback(text: str, start: int) -> ServerResponse | None:
    """The response that a failed deployment PUT's traceback at `start` names, or None in any other shape."""
    head = _TRACEBACK_HEAD.match(text, start)
    if head is None or _TRACEBACK_TAIL.search(_last_lines(text, _TRACEBACK_TAIL_LINES)) is None:
        return None
    position, submitted = head.end(), False
    for _ in range(_TRACEBACK_FRAME_LINES + 1):
        end = text.find("\n", position)
        line = text[position:] if end < 0 else text[position:end]
        if line.startswith("  "):
            submitted = submitted or _SUBMISSION_FRAME.fullmatch(line) is not None
            if end < 0:
                return None
            position = end + 1
            continue
        raised = _RAISED.match(line) if submitted else None
        if raised is None:
            return None
        if (code := _SDK_CODE.match(line, raised.end())) is not None:
            return ServerResponse(_code(code["code"]))
        if (status := _INVALID_STATUS.match(line, raised.end())) is not None:
            return ServerResponse(reason=status["reason"])
        return ServerResponse()
    return None


def _deployment_record(text: str, start: int) -> ServerResponse | Opaque:
    if (response := _put_traceback(text, start)) is not None:
        return response
    window = text[start:start + _JSON_LIMIT]
    value = len(window) - len(window.lstrip(_JSON_SPACE))
    if window.startswith("{", value):
        return _deployment_error(window, value, start + len(window) == len(text))
    return Opaque()


def parse(text: str, *, command: Command) -> Evidence:
    """What the first error record of `command`'s stderr reports, read only in that command's forms."""
    if not isinstance(command, Command):
        raise TypeError(f"command must be a Command, not {type(command).__name__}")
    line = _ERROR_LINE.search(text)
    start = 0 if line is None else line.end()
    for pattern, category in _LOCAL_MESSAGES:
        if pattern.match(text, start):
            return LocalDiagnostic(category)
    if command in _TRANSPORT_COMMANDS and _TRANSPORT.fullmatch(text, start):
        return TransportFailure()
    if command is Command.DEPLOYMENT:
        return _deployment_record(text, start)
    status = _STATUS.match(text, start) if command is Command.SDK else None
    if status is not None:
        return LocalDiagnostic(_STATUS_CATEGORIES.get(status["status"], "SERVER_ERROR"))
    if command is Command.REST:
        return _rest_response(text, start)
    if command is Command.LOCAL:
        return Opaque()
    if (sdk := _SDK_CODE.match(text, start)) is not None:
        return ServerResponse(_code(sdk["code"]))
    if (status := _INVALID_STATUS.match(text, start)) is not None:
        return ServerResponse(reason=status["reason"])
    if line is None and (code := _CODE_LINE.match(text)) is not None:
        return ServerResponse(_code(code["code"]))
    return Opaque()


def _missing_parameters(stdout: str, stderr: str, reported: Evidence) -> bool:
    line = _ERROR_LINE.search(stderr)
    start = 0 if line is None else line.end()
    if stderr.startswith(_MISSING_PARAMETERS, start):
        return True
    if _END_OF_INPUT.match(stderr, start) and _PARAMETER_PROMPT.search(stdout[:_PROMPT_LIMIT]):
        return True
    if line is None or _MISSING_PARAMETERS_WARNING.search(stderr, 0, line.start()) is None:
        return False
    if _FAILED_VALIDATION.fullmatch(stderr, start):
        return True
    return isinstance(reported, ServerResponse) and reported.code is not None and (
        folded(reported.code) in _TEMPLATE_REJECTIONS
    )


def deployment_evidence(stdout: str, stderr: str) -> Evidence:
    """What a failed `az deployment ... create` shows, with Azure CLI's own report of missing parameters.

    Template parameters without a value read as `LocalDiagnostic("PARAMETERS_MISSING")` only on Azure CLI's
    own lines: its refusal at the record's start, its question on stdout with the end of input error, or its
    warning before the first record when that record is the template rejection that follows it, or the
    whole bare line that Azure CLI 2.73.0 to 2.77.0 print for a failed validation.
    """
    reported = parse(stderr, command=Command.DEPLOYMENT)
    if _missing_parameters(stdout, stderr, reported):
        return LocalDiagnostic("PARAMETERS_MISSING")
    return reported


def missing_parameter_detail(stdout: str, stderr: str) -> str:
    """Azure CLI's question and report for template parameters without a value, as private detail."""
    parts = []
    if (asked := _PARAMETER_PROMPT.search(stdout[:_PROMPT_LIMIT])) is not None:
        parts.append(f"Azure CLI asked: {asked.group(0)}")
    if reported := stderr.strip():
        parts.append(f"Azure CLI reported: {reported}")
    return " ".join(parts)


def classify(stderr: bytes, *, command: Command) -> str:
    """Return the `ArmResourceError` code for `command`'s failed stderr, as `parse` reads it, else `FAILED`."""
    return read_error_code(parse(stderr.decode("utf-8", errors="replace"), command=command))
