# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Azure CLI's stderr, read in the forms of the command that wrote it, for a resource read and the executor."""

import json
import random
import re
from pathlib import Path

import pytest

from siteops import arm_resources, azure_cli_errors
from siteops.arm_failures import FailureClass, TransportFailure, failure_class
from siteops.azure_cli_errors import Command, LocalDiagnostic, Opaque, ServerResponse
from tests.azure_cli_stderr import RECORDED_DEPLOYMENT, ROWS, recorded_stderr, rest_form, sdk_form

# The commands the executor runs: `az deployment ... create` and Azure SDK reads of a deployment or a resource.
_EXECUTOR_COMMANDS = (Command.SDK, Command.DEPLOYMENT)


@pytest.mark.parametrize(("stderr", "command", "read", "resend"), ROWS)
def test_a_read_and_a_submission_take_each_failure_from_its_first_error_record(stderr, command, read, resend):
    assert azure_cli_errors.classify(stderr, command=command) == read
    if command in _EXECUTOR_COMMANDS:
        # A deployment's failed submission is looked up by name, and sent again, only after a transient failure.
        evidence = azure_cli_errors.parse(stderr.decode(), command=command)
        assert (failure_class(evidence) is FailureClass.TRANSIENT) is resend
    else:
        assert resend is None


_REST_THROTTLED = rest_form("Too Many Requests", "TooManyRequests")
_ERROR_OBJECT = b'ERROR: {"code": "Throttled", "message": "Retry later."}\n'


@pytest.mark.parametrize(("stderr", "command", "reported"), [
    pytest.param(_REST_THROTTLED, Command.REST, ServerResponse("TooManyRequests", "Too Many Requests"), id="rest"),
    pytest.param(_REST_THROTTLED, Command.SDK, Opaque(), id="rest-from-sdk"),
    pytest.param(_REST_THROTTLED, Command.DEPLOYMENT, Opaque(), id="rest-from-deployment"),
    pytest.param(sdk_form("TooManyRequests"), Command.SDK, ServerResponse("TooManyRequests"), id="sdk"),
    pytest.param(sdk_form("TooManyRequests"), Command.REST, Opaque(), id="sdk-from-rest"),
    pytest.param(sdk_form("TooManyRequests"), Command.LOCAL, Opaque(), id="sdk-from-local"),
    # `az deployment ... create` prints a raw body where an Azure SDK client frames a response, so a leading
    # `(Code)` there is the server's text.
    pytest.param(sdk_form("TooManyRequests"), Command.DEPLOYMENT, Opaque(), id="sdk-from-deployment"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Bad Gateway'\n", Command.DEPLOYMENT, Opaque(),
                 id="status-line-from-deployment"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Bad Gateway'\n", Command.REST, Opaque(),
                 id="status-line-from-rest"),
    pytest.param(_ERROR_OBJECT, Command.DEPLOYMENT, ServerResponse("Throttled"), id="error-object"),
    pytest.param(_ERROR_OBJECT, Command.SDK, Opaque(), id="error-object-from-sdk"),
    pytest.param(_ERROR_OBJECT, Command.REST, Opaque(), id="error-object-from-rest"),
    # A status line counts only for a command with an Azure SDK client, whose responses Azure CLI frames.
    pytest.param(b"ERROR: status code: 429\n", Command.SDK, LocalDiagnostic("THROTTLED"), id="status"),
    pytest.param(b"ERROR: status code: 429\n", Command.REST, Opaque(), id="status-from-rest"),
    pytest.param(b"ERROR: status code: 429\n", Command.DEPLOYMENT, Opaque(), id="status-from-deployment"),
    pytest.param(b"ERROR: status code: 429\n", Command.LOCAL, Opaque(), id="status-from-local"),
    pytest.param(b"ERROR: Please run 'az login' to setup account.\n", Command.LOCAL, LocalDiagnostic("NOT_LOGGED_IN"),
                 id="local-message"),
    # A code can hold dots, underscores and hyphens, such as Microsoft Graph's `Authorization_RequestDenied`.
    pytest.param(sdk_form("Authorization_RequestDenied"), Command.SDK, ServerResponse("Authorization_RequestDenied"),
                 id="underscore"),
    pytest.param(sdk_form("Auth.Denied"), Command.SDK, ServerResponse("Auth.Denied"), id="dot"),
    pytest.param(b"ERROR: (Token-Expired)\nPlease run 'az login' to setup account.\n", Command.SDK,
                 ServerResponse("Token-Expired"), id="code-at-the-line-end"),
])
def test_each_command_reads_only_its_own_forms(stderr, command, reported):
    assert azure_cli_errors.parse(stderr.decode(), command=command) == reported


@pytest.mark.parametrize(("stderr", "expected", "submitted"), RECORDED_DEPLOYMENT)
def test_a_deployment_reads_each_recorded_form(stderr, expected, submitted):
    for written in (stderr, stderr.replace("\n", "\r\n")):
        assert azure_cli_errors.parse(written, command=Command.DEPLOYMENT) == expected
        assert azure_cli_errors.deployment_evidence("", written) == submitted


def test_the_recorded_corpus_holds_each_stderr_once_and_nothing_of_the_run_that_recorded_it():
    rows = json.loads((Path(__file__).parent / "fixtures" / "azure_cli_deployment_stderr.json").read_text(encoding="utf-8"))
    assert len({row["id"] for row in rows}) == len({row["stderr"] for row in rows}) == len(rows)
    # A connection object's address differs on every run, so a recorded one keeps duplicates apart.
    assert [row["id"] for row in rows if re.search(r" at 0x(?!0000000000000001>)[0-9A-Fa-f]+>", row["stderr"])] == []
    builds = {source.split(" ", 1)[0] for row in rows for source in row["sources"]}
    assert all(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\+[a-z0-9.-]+)?|main-[0-9a-f]{10}", build) for build in builds)
    # Tests select a row by a source it names, so each source names one row.
    sources = [source for row in rows for source in row["sources"]]
    assert len(set(sources)) == len(sources)


# Azure CLI 2.94.1's traceback for a deployment PUT that Azure throttled.
_TRACEBACK = recorded_stderr("2.94.1 group-create-nowait put_429")
_TRACEBACK_LINES = _TRACEBACK.splitlines(keepends=True)
_RAISED = next(line for line in _TRACEBACK_LINES if line.startswith("azure.core.exceptions."))
_SUBMISSION = next(line for line in _TRACEBACK_LINES if line.endswith("in _create_or_update_initial\n"))
_FRAME = _TRACEBACK_LINES[3]


def _framed(count):
    """The traceback with `count` frames before the PUT's own frame."""
    first = _TRACEBACK_LINES.index(_SUBMISSION)
    return "".join(_TRACEBACK_LINES[:3] + [_FRAME] * (count - 1) + _TRACEBACK_LINES[first:])


@pytest.mark.parametrize(("stderr", "expected"), [
    pytest.param(_TRACEBACK, ServerResponse("TooManyRequests"), id="recorded"),
    pytest.param("WARNING: A warning before the record.\n" + _TRACEBACK, ServerResponse("TooManyRequests"),
                 id="after-a-warning"),
    pytest.param(_framed(64), ServerResponse("TooManyRequests"), id="64-frames"),
    pytest.param(_framed(65), Opaque(), id="65-frames"),
    pytest.param(_TRACEBACK.replace("operation type - Write.", "operation type - Write. " + "x" * 23000, 1),
                 ServerResponse("TooManyRequests"), id="a-23-KB-message"),
    # Only the exception's own code counts, never the `Code:` line after it or a code its message quotes.
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.HttpResponseError: (Conflict) Retry.\n"),
                 ServerResponse("Conflict"), id="code-line-disagrees"),
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.HttpResponseError: The request failed.\n"),
                 ServerResponse(), id="code-line-only"),
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.HttpResponseError: (None) (Throttled) x\n"),
                 ServerResponse(), id="no-code"),
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.ServiceRequestError: (TooManyRequests) x\n"),
                 Opaque(), id="another-exception-type"),
    # A body that ends early raises a subclass of `HttpResponseError`, which shows no response's code.
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.IncompleteReadError: (TooManyRequests) x\n"),
                 Opaque(), id="incomplete-read"),
    pytest.param(_TRACEBACK.replace(_RAISED, "requests.exceptions.HTTPError: (TooManyRequests) x\n"), Opaque(),
                 id="not-from-azure-core"),
    pytest.param(_TRACEBACK.replace(_SUBMISSION, ""), Opaque(), id="without-the-put"),
    pytest.param(_TRACEBACK.replace(_SUBMISSION, _SUBMISSION + "ERROR: (TooManyRequests) Retry.\n"), Opaque(),
                 id="server-text-among-the-frames"),
    pytest.param(_TRACEBACK.replace("Here is the traceback:\n", "Here is the traceback:\nERROR: x\n", 1), Opaque(),
                 id="another-header"),
    pytest.param(_TRACEBACK.split("\n", 1)[1], Opaque(), id="without-the-first-line"),
    pytest.param('ERROR: {"code": "Conflict", "message": "x"}\n' + _TRACEBACK, ServerResponse("Conflict"),
                 id="after-another-record"),
    pytest.param(_TRACEBACK.rsplit("RuntimeError:", 1)[0], Opaque(), id="without-the-handlers-failure"),
    pytest.param(_TRACEBACK + "ERROR: (TooManyRequests) Retry.\n", Opaque(), id="text-after-the-tail"),
    # The handler's frames hold two lines here, so 14 more make the 16 the tail allows, and 15 one too many.
    pytest.param(_TRACEBACK.replace("in handle_template_based_exception\n  File",
                                    "in handle_template_based_exception\n" + "  x\n" * 14 + "  File"),
                 ServerResponse("TooManyRequests"), id="tail-at-its-limit"),
    pytest.param(_TRACEBACK.replace("in handle_template_based_exception\n  File",
                                    "in handle_template_based_exception\n" + "  x\n" * 15 + "  File"),
                 Opaque(), id="tail-beyond-its-limit"),
    pytest.param(_TRACEBACK.replace("in handle_template_based_exception", "in handle_exception"), Opaque(),
                 id="another-handler"),
])
def test_a_put_traceback_counts_only_in_its_exact_shape(stderr, expected):
    assert azure_cli_errors.parse(stderr, command=Command.DEPLOYMENT) == expected
    assert azure_cli_errors.parse(stderr, command=Command.SDK) == Opaque()


@pytest.mark.parametrize(("stderr", "command", "expected"), [
    # urllib3 2.5, in Azure CLI 2.75.0 to 2.81.0, names a connection by its object when a name fails.
    ("ERROR: <urllib3.connection.HTTPSConnection object at 0x0000029A0867D510>: Failed to resolve "
     "'management.azure.com' ([Errno 11001] getaddrinfo failed)\n", Command.DEPLOYMENT, TransportFailure()),
    ("ERROR: HTTPSConnection(host='management.azure.com', port=443): Failed to resolve 'management.azure.com' "
     "([Errno -3] Temporary failure in name resolution)\n", Command.SDK, TransportFailure()),
    # `az rest` has no HTTP client forms, so the text is a reason phrase and a body without a code.
    ("ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n", Command.REST,
     ServerResponse()),
    ("ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n", Command.LOCAL,
     Opaque()),
    # The whole record, and nothing before or after it.
    ("ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\nMore.\n",
     Command.DEPLOYMENT, Opaque()),
    ("ERROR: Upstream: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n",
     Command.DEPLOYMENT, Opaque()),
    ("ERROR: connection reset by peer\n", Command.DEPLOYMENT, Opaque()),
    ("ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): Read timed out.\n", Command.DEPLOYMENT,
     Opaque()),
    ("ERROR: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate (_ssl.c:1006)\n",
     Command.DEPLOYMENT, Opaque()),
], ids=repr)
def test_a_lost_connection_counts_only_in_its_exact_form(stderr, command, expected):
    assert azure_cli_errors.parse(stderr, command=command) == expected


_MISSING = azure_cli_errors.LocalDiagnostic("PARAMETERS_MISSING")
_PROMPT = "Please provide string value for 'location' (? for help): "
_WARNING = "WARNING: Missing input parameters: location \n"


@pytest.mark.parametrize(("stdout", "stderr", "expected"), [
    pytest.param("", recorded_stderr("2.70.0 group-create-missing-param validate_400_invalid_template"), _MISSING,
                 id="recorded-warning-and-rejection"),
    pytest.param("", _WARNING + 'ERROR: {"error": {"code": "InvalidTemplateDeployment", "message": "x"}}\n',
                 _MISSING, id="warning-and-deployment-rejection"),
    # The warning counts only beside the template rejection that follows it.
    pytest.param("", _WARNING + 'ERROR: {"code": "AuthorizationFailed", "message": "x"}\n',
                 ServerResponse("AuthorizationFailed"), id="warning-and-another-failure"),
    pytest.param("", _WARNING + _TRACEBACK, ServerResponse("TooManyRequests"), id="warning-and-throttling"),
    pytest.param("", 'ERROR: {"code": "InvalidTemplate", "message": "x"}\n' + _WARNING,
                 ServerResponse("InvalidTemplate"), id="warning-after-the-record"),
    pytest.param("", "ERROR: Missing input parameters: location, name\n", _MISSING, id="refusal"),
    pytest.param(_PROMPT, "ERROR: EOF when reading a line\n", _MISSING, id="question-and-end-of-input"),
    pytest.param(_PROMPT, "ERROR: The command failed with an unexpected error. Here is the traceback:\n"
                 "ERROR: EOF when reading a line\nTraceback (most recent call last):\n", _MISSING,
                 id="question-and-end-of-input-traceback"),
    pytest.param("", "ERROR: EOF when reading a line\n", Opaque(), id="end-of-input-without-a-question"),
    pytest.param(_PROMPT, "ERROR: Upstream: EOF when reading a line\n", Opaque(), id="end-of-input-in-text"),
    pytest.param("x" * 8192 + _PROMPT, "ERROR: EOF when reading a line\n", Opaque(), id="question-out-of-reach"),
    # A server's message is never Azure CLI's own report.
    pytest.param("", 'ERROR: {"code": "Conflict", "message": "Missing input parameters: location"}\n',
                 ServerResponse("Conflict"), id="quoted-in-a-message"),
    pytest.param("", "ERROR: (InvalidTemplate) Missing input parameters: location\n", Opaque(), id="in-a-frame"),
    # Azure CLI 2.73.0 to 2.77.0 print this bare line for any failed validation, and only the whole line counts.
    pytest.param("", _WARNING + "ERROR: The content for this response was already consumed\n", _MISSING,
                 id="warning-and-bare-validation-failure"),
    pytest.param("", "ERROR: The content for this response was already consumed\n", Opaque(),
                 id="bare-validation-failure-alone"),
    pytest.param("", _WARNING + "ERROR: The content for this response was already consumed. More.\n", Opaque(),
                 id="warning-and-more-than-the-bare-line"),
    pytest.param("", _WARNING + "ERROR: The content for this response was already consumed\nMore.\n", Opaque(),
                 id="warning-and-a-line-after-the-bare-line"),
])
def test_missing_parameters_count_only_on_azure_clis_own_lines(stdout, stderr, expected):
    assert azure_cli_errors.deployment_evidence(stdout, stderr) == expected


_WHITE_SPACE = " " * 65000


def _exactly(size, padding, end="\n"):
    """A record of `size` characters: a JSON error padded inside its message to fill it, then `end`."""
    head, tail = '{"code": "TooManyRequests", "message": "', '"}' + padding + end
    return "ERROR: " + head + "x" * (size - len(head) - len(tail)) + tail


@pytest.mark.parametrize(("stderr", "expected"), [
    # The 65,536 character bound counts from the record's start, white space before the JSON included.
    pytest.param("ERROR: " + _WHITE_SPACE + '{"error": {"code": "TooManyRequests"}}\n',
                 ServerResponse("TooManyRequests"), id="within-the-bound"),
    pytest.param("ERROR: " + _WHITE_SPACE + " " * 600 + '{"error": {"code": "TooManyRequests"}}\n', Opaque(),
                 id="white-space-past-the-bound"),
    pytest.param("ERROR: " + " " * 70000 + "{\n", Opaque(), id="brace-past-the-bound"),
    # Anything but one whole JSON object that ends its line is opaque.
    pytest.param('ERROR: {"error": {"code": "TooManyRequests"}\n', Opaque(), id="truncated"),
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "x"} and more\n', Opaque(), id="text-after"),
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "x"}\nMore.\n', ServerResponse("TooManyRequests"),
                 id="line-after"),
    # Only a code in ARM's own form counts.
    pytest.param('ERROR: {"error": {"code": " TooManyRequests"}}\n', ServerResponse(), id="padded-code"),
    pytest.param('ERROR: {"error": {"code": "TooManyRequests\\u00a0"}}\n', ServerResponse(), id="unicode-padding"),
    pytest.param('ERROR: {"error": {"code": ""}}\n', ServerResponse(), id="empty-code"),
    pytest.param('ERROR: {"error": {"code": "None"}}\n', ServerResponse(), id="none-code"),
    pytest.param('ERROR: {"code": "Too Many", "message": "x"}\n', ServerResponse(), id="code-with-a-space"),
    # The window counts decoded characters, so three byte characters count once each.
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "' + "\u65e5" * 24000 + '"}\n',
                 ServerResponse("TooManyRequests"), id="multibyte-message"),
    pytest.param(_exactly(65536, ""), ServerResponse("TooManyRequests"), id="object-and-line-break-fill-the-window"),
    pytest.param(_exactly(65537, ""), Opaque(), id="line-break-past-the-window"),
    pytest.param(_exactly(65536, "", end=""), ServerResponse("TooManyRequests"), id="object-ends-stderr-at-the-window"),
    pytest.param(_exactly(65536, " " * 4), ServerResponse("TooManyRequests"), id="padding-and-line-break-fill-the-window"),
    pytest.param(_exactly(65536, " " * 5, end="") + " " * 5 + "\n", Opaque(), id="padding-runs-past-the-window"),
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "x"}' + " " * 70000 + "\n", Opaque(),
                 id="trailing-padding-past-the-window"),
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "x"}' + " " * 10, ServerResponse("TooManyRequests"),
                 id="trailing-padding-at-the-end"),
    # JSON has no NaN or Infinity, which Python's decoder admits.
    pytest.param('ERROR: {"error": {"code": "TooManyRequests", "retry": NaN}}\n', Opaque(), id="nan"),
    pytest.param('ERROR: {"code": "TooManyRequests", "message": "x", "n": -Infinity}\n', Opaque(), id="infinity"),
])
def test_a_deployment_reads_json_only_within_its_bound_and_form(stderr, expected):
    assert azure_cli_errors.parse(stderr, command=Command.DEPLOYMENT) == expected


@pytest.mark.parametrize(("stderr", "command", "expected"), [
    pytest.param('ERROR: Too Many Requests({"error": {"code": "TooManyRequests", "n": NaN}})\n', Command.REST,
                 ServerResponse(None, "Too Many Requests"), id="rest-nan"),
    pytest.param('ERROR: Too Many Requests({"error": {"code": "TooManyRequests"}})\n', Command.REST,
                 ServerResponse("TooManyRequests", "Too Many Requests"), id="rest-json"),
    pytest.param("ERROR: (None) Synthetic message.\nCode: None\n", Command.SDK, ServerResponse(), id="sdk-none"),
    pytest.param("Code: None\nMessage: Synthetic message.\n", Command.SDK, ServerResponse(), id="code-line-none"),
    pytest.param("ERROR: Operation returned an invalid status 'Bad Gateway'\n", Command.SDK,
                 ServerResponse(reason="Bad Gateway"), id="status-fills-its-line"),
    pytest.param("ERROR: Operation returned an invalid status 'Bad Gateway' from a proxy\n", Command.SDK, Opaque(),
                 id="status-with-more-on-its-line"),
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.HttpResponseError: Operation returned an invalid "
                                             "status 'Bad Gateway' from a proxy\n"),
                 Command.DEPLOYMENT, ServerResponse(), id="traceback-status-with-more-on-its-line"),
    pytest.param(_TRACEBACK.replace(_RAISED, "azure.core.exceptions.HttpResponseError: (None) x\n"), Command.DEPLOYMENT,
                 ServerResponse(), id="traceback-none"),
])
def test_a_code_or_reason_counts_only_in_its_own_form(stderr, command, expected):
    assert azure_cli_errors.parse(stderr, command=command) == expected


def test_a_reader_names_the_command_it_ran():
    with pytest.raises(TypeError):
        azure_cli_errors.parse("ERROR: (Throttled) Retry later.", command="az rest")


# Pieces of the forms Azure CLI writes, and of what a server or a broken pipe can put in them.
_STDERR_PIECES = (
    "ERROR: ", "ERROR: ", "(", ")", "({", "})", "{", "}", "[", "]", '"', "'", ":", ",", " ", "  ", "\t", "\r", "\n",
    "\r\n", '{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": 1}}', '"error"', '"code"',
    "Service Unavailable", "Conflict", "Unauthorized", "Not Found", "(ResourceNotFound)", "(Auth.Denied)",
    "Code: ", "Message: ", "Operation returned an invalid status '", "Please run 'az login'", "az login",
    "Subscription 'x' not found", "does not have authorization", "status code: 429", "503", "-", ".", "_",
    "('Connection aborted.', ", "HTTPSConnectionPool(host=", "timed out", "Interactive authentication is needed.",
    "\u00e9", "\u0130", "\ufffd", "\x00", "\\", "null", "true", "1e999", "[" * 64,
)


def _adversarial_stderr(rng):
    def pieces(most):
        return "".join(rng.choice(_STDERR_PIECES) for _ in range(rng.randrange(most)))

    shape = rng.random()
    if shape < 0.1:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 200)))
    if shape < 0.6:
        # The `az rest` layout, with anything in its reason, body and the text around them.
        body = rng.choice(('{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": "TooManyRequests"}}', ""))
        return f"{pieces(3)}ERROR: {pieces(6)}({pieces(2)}{body}{pieces(2)}){pieces(6)}".encode()
    return pieces(40).encode("utf-8")


@pytest.mark.parametrize("command", list(Command))
@pytest.mark.parametrize("stderr", [
    pytest.param(b'ERROR: Conflict\r(x)({"error": {"code": "ServiceUnavailable"}})\n', id="interior-cr"),
    pytest.param(b'ERROR: Conflict\r\n({"error": {"code": "ServiceUnavailable"}})\n', id="crlf-before-the-body"),
    pytest.param(b"ERROR: (" + b"[" * 100000 + b"\n", id="deep-nesting"),
    pytest.param(b"ERROR: (" + b"[" * 100000 + b")\n", id="deep-nesting-in-a-body"),
    pytest.param(b"ERROR: {" + b'"a":[' * 100000 + b"\n", id="deep-nesting-in-an-error-object"),
    pytest.param(b"ERROR: (" + b"(" * 5000 + b"{" * 5000 + b"\n", id="many-parentheses"),
    pytest.param(b"\xff\xfe\x00ERROR: \x80(\x81)\n", id="not-utf-8"),
    pytest.param(b"", id="empty"),
])
def test_the_classifier_names_a_category_for_any_stderr(stderr, command):
    assert azure_cli_errors.classify(stderr, command=command) in arm_resources._ERROR_TEXT


def test_the_classifier_names_a_category_for_random_stderr():
    rng = random.Random(20261212)
    for _ in range(3000):
        stderr = _adversarial_stderr(rng)
        for command in Command:
            try:
                code = azure_cli_errors.classify(stderr, command=command)
            except Exception as error:  # noqa: BLE001 - any exception is the failure under test
                pytest.fail(f"classify raised {type(error).__name__} for {command.name} and {stderr!r}")
            assert code in arm_resources._ERROR_TEXT, (command, stderr)
