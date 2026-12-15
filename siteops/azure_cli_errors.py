# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read a failed Azure CLI call's stderr: the ARM code and reason phrase it reports, and its category.

Azure CLI reports a failed request in a few forms. `az rest` writes
`ERROR: <reason phrase>(<response body>)`, where an ARM body is
`{"error": {"code": ...}}`, and just `ERROR: <reason phrase>` without a
body. A command that uses an Azure SDK client, such as `az resource show`
or `az deployment group create`, writes `ERROR: (<code>) <message>`, or
`Operation returned an invalid status '<reason phrase>'` for a body without
a code. `az deployment` writes an error it rejected before the deployment
started as the JSON error object itself, `ERROR: {"code": ..., "message":
...}`. Any other `ERROR: ` line is Azure CLI's own message about a failure
of its own, such as a sign in that expired. The first `ERROR: ` line
decides, by its ARM code and then its reason phrase, and after it the
messages Azure CLI writes for its own failures. A code counts only in one
of these positions, never where a message or a body quotes it. Azure CLI's
refusal to send a token to an endpoint without TLS counts only as the whole
of that line.

An `az rest` line is told from Azure CLI's own message by its body: the
first parenthesis on the line that a JSON object follows, as an ARM error
body does and none of Azure CLI's own messages does, starts the body, and
whatever comes before it is the reason phrase. Without such a body, the line
is a response only when it starts with a reason phrase of words, then a
parenthesis or the line's end.

The code and reason tuples and `extract` are shared, so a read, a
deployment's submission and a wait step's poll agree on what Azure CLI
reported and on which codes mean throttling and which a temporary server
fault.
"""

from __future__ import annotations

import json
import re
from types import MappingProxyType
from typing import NamedTuple

# ARM's codes for a throttled request (429). AKS's resource provider answers with `Throttled`.
THROTTLING_CODES = ("TooManyRequests", "SubscriptionRequestsThrottled", "TenantRequestsThrottled", "Throttled")
# ARM's codes for a temporary server fault (5xx).
SERVER_ERROR_CODES = ("InternalServerError", "BadGateway", "ServiceUnavailable", "GatewayTimeout", "ServerTimeout")
# The HTTP reason phrases of the same responses, for a response without a code.
THROTTLING_REASONS = ("Too Many Requests",)
SERVER_ERROR_REASONS = ("Internal Server Error", "Bad Gateway", "Service Unavailable", "Gateway Timeout", "Gateway Time-out")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(value: str) -> str:
    return value.translate(_ASCII_LOWER)


def folded(value: str) -> str:
    """A code or reason phrase as the tables here compare it: ASCII lowercase, with single spaces."""
    return _fold(" ".join(value.split()))


_CODES = MappingProxyType({
    **dict.fromkeys(map(_fold, THROTTLING_CODES), "THROTTLED"),
    **dict.fromkeys(map(_fold, SERVER_ERROR_CODES), "SERVER_ERROR"),
    "authorizationfailed": "FORBIDDEN",
    "resourcenotfound": "NOT_FOUND",
    "resourcegroupnotfound": "NOT_FOUND",
    "subscriptionnotfound": "SUBSCRIPTION_MISSING",
    "invalidsubscriptionid": "SUBSCRIPTION_MISSING",
})
_REASONS = MappingProxyType({
    **dict.fromkeys(map(folded, THROTTLING_REASONS), "THROTTLED"),
    **dict.fromkeys(map(folded, SERVER_ERROR_REASONS), "SERVER_ERROR"),
    "forbidden": "FORBIDDEN",
    "not found": "NOT_FOUND",
})
_ERROR_LINE = re.compile(r"^ERROR: ", re.MULTILINE)
# `az rest` without a JSON object body, after `ERROR: `: an HTTP reason phrase, words of letters
# joined by spaces, tabs, hyphens or apostrophes, or none, then the body in parentheses unless it is
# empty. Azure CLI's own messages have other characters, or a space, before any parenthesis.
_REST_FORM = re.compile(r"(?P<reason>[A-Za-z]+(?:[ \t'-]+[A-Za-z]+)*)?(?:(?P<body>\()|\r?$)", re.MULTILINE)
_PARENTHESIS = re.compile(r"\(")
# A reason phrase holds few parentheses, so a line with more is not looked at further.
_MOST_PARENTHESES = 8
# An Azure SDK client: the ARM code in parentheses leads the message, then a space or the line's end.
# A code can hold dots, underscores and hyphens, such as Microsoft Graph's `Authorization_RequestDenied`.
_SDK_CODE = re.compile(r"\((?P<code>[A-Za-z][A-Za-z0-9._-]{0,63})\)(?=[ \t\r\n]|\Z)")
# Without an `ERROR: ` line, a form counts only where it leads the text: an Azure SDK code, its `Code:`
# line or the status line of a response without a code.
_LEADING_FORM = re.compile(
    r"\A[ \t]*(?:\((?P<sdk>[A-Za-z][A-Za-z0-9._-]{0,63})\)(?=[ \t\r\n]|\Z)"
    r"|Code:[ \t]*(?P<line>[A-Za-z][A-Za-z0-9._-]{0,63})[ \t]*(?=\r?\n|\Z)"
    r"|Operation returned an invalid status '(?P<reason>[^'\r\n]*)')"
)
_SDK_STATUS = re.compile(r"Operation returned an invalid status '(?P<reason>[^'\r\n]*)'")
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
_LINE_END = re.compile(r"\r?(?:\n|\Z)")
_LINE_REST = re.compile(r"[ \t]*\r?(?:\n|\Z)")
# Azure CLI's own failures, and older forms without a code, in this order.
_LOCAL_ERRORS = (
    (
        # Azure CLI's local "Subscription '<id>' not found." includes the
        # variant for an account that has tenant access only.
        re.compile(
            r"SubscriptionNotFound|InvalidSubscriptionId|"
            r"subscription (?:'[^'\r\n]*' )?(?:was |is )?not found|"
            r"tenant-level account only",
            re.IGNORECASE,
        ),
        "SUBSCRIPTION_MISSING",
    ),
    (
        re.compile(
            r"az login|not logged in|not logged into|LoginRequired|"
            r"Please run ['\"]?az login",
            re.IGNORECASE,
        ),
        "NOT_LOGGED_IN",
    ),
    (
        re.compile(
            r"AuthorizationFailed|Forbidden|status code:\s*403|"
            r"does not have authorization",
            re.IGNORECASE,
        ),
        "FORBIDDEN",
    ),
    (
        re.compile(
            r"ResourceNotFound|ResourceGroupNotFound|status code:\s*404|"
            r"\bresource (?:was |is )?not found\b",
            re.IGNORECASE,
        ),
        "NOT_FOUND",
    ),
)
# azure-core refuses to send a token to an `http` endpoint before any request, and Azure CLI writes
# that refusal as the whole of its first error line. Anywhere else, such as in a provider's message,
# the sentence is someone's quotation of it.
_HTTP_REFUSAL = re.compile(
    r"Bearer token authentication is not permitted for non-TLS protected \(non-https\) URLs\.[ \t]*(?=\r?\n|\Z)"
)


def _rest_body(text: str, start: int) -> tuple[object, int] | None:
    """The JSON body that starts at `start`, and the index just past it."""
    try:
        # JSON may start with whitespace, which `raw_decode` does not skip.
        return json.JSONDecoder().raw_decode(text, _JSON_SPACE.match(text, start).end())
    except (ValueError, RecursionError):
        return None


def _rest_body_code(body: tuple[object, int] | None) -> str | None:
    document = body[0] if body is not None else None
    error = document.get("error") if isinstance(document, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _mapped(table: MappingProxyType, key: str | None) -> str | None:
    return None if key is None else table.get(folded(key))


def _json_error_code(text: str, start: int) -> str | None:
    """The ARM code of a JSON error object that fills the line at `start`, or None.

    An ARM error envelope, `{"error": {"code": ...}}`, has its code there. `az deployment` writes a
    refused deployment's error object itself, with a code and a message beside them and no `error`.
    Any other JSON, or one that the line goes on after, names no code.
    """
    body = _rest_body(text, start)
    if body is None or not isinstance(body[0], dict) or not _LINE_REST.match(text, body[1]):
        return None
    document = body[0]
    if "error" in document:
        return _rest_body_code(body)
    code, message = document.get("code"), document.get("message")
    return code if isinstance(code, str) and isinstance(message, str) else None


class _Response(NamedTuple):
    """An `az rest` response on the first error line."""

    reason: str
    has_body: bool
    # The JSON object body and the index just past it, or None.
    body: tuple[object, int] | None


def _response(text: str, start: int) -> _Response | None:
    """The `az rest` response on the error line at `start`, or None for a message Azure CLI wrote itself."""
    end = len(text) if (newline := text.find("\n", start)) < 0 else newline
    for count, parenthesis in enumerate(_PARENTHESIS.finditer(text, start, end)):
        if count == _MOST_PARENTHESES:
            break
        if not text.startswith("{", _JSON_SPACE.match(text, parenthesis.end()).end()):
            continue
        body = _rest_body(text, parenthesis.end())
        if body is not None and isinstance(body[0], dict):
            return _Response(text[start:parenthesis.start()], True, body)
    words = _REST_FORM.match(text, start)
    if words is None:
        return None
    return _Response(words.group("reason") or "", bool(words.group("body")), None)


def _azure_cli_text(text: str, line: int, response: _Response) -> str:
    """What Azure CLI wrote itself around an `az rest` line at `line`: stderr without the response body.

    The body is the server's text and can hold anything, including a parenthesis and lines that read
    like Azure CLI's. Azure CLI closes it with the last parenthesis it writes, and after a 401 with a
    claims challenge adds `az login` lines of its own, which hold none. So text after the body counts
    only when the body is a JSON object, its closing parenthesis ends a line, and no parenthesis
    follows. Otherwise only the text before the line is Azure CLI's.
    """
    if not response.has_body:
        return text
    if response.body is not None:
        close = _JSON_SPACE.match(text, response.body[1]).end()
        after = close + 1
        if text.startswith(")", close) and _LINE_END.match(text, after) and ")" not in text[after:]:
            return text[:line] + text[after:]
    return text[:line]


class Reported(NamedTuple):
    """What Azure CLI's stderr reports, read by `extract`."""

    # The ARM error code as written, from a code position on the first `ERROR: ` line, or None.
    code: str | None
    # The HTTP reason phrase of a response without a code, as written, or None.
    reason: str | None
    # The text Azure CLI wrote itself, without any response body or JSON error the server wrote.
    own: str


def extract(text: str) -> Reported:
    """The ARM code and reason phrase Azure CLI's stderr reports, and the text Azure CLI wrote itself.

    Only the first `ERROR: ` line counts, and only an Azure SDK code that leads it, an invalid status
    line, a JSON error that fills it, or an `az rest` reason phrase and body. A code that a message,
    a body or a later line quotes is not a code. Without an `ERROR: ` line, only such a form at the
    start of the text counts.
    """
    line = _ERROR_LINE.search(text)
    if line is None:
        lead = _LEADING_FORM.match(text)
        if lead is not None:
            return Reported(lead["sdk"] or lead["line"], lead["reason"], text)
        start = _JSON_SPACE.match(text).end()
        if text.startswith("{", start):
            return Reported(_json_error_code(text, start), None, "")
        return Reported(None, None, text)
    start = line.end()
    sdk = _SDK_CODE.match(text, start)
    if sdk is not None:
        return Reported(sdk["code"], None, text)
    status = _SDK_STATUS.match(text, start)
    if status is not None:
        return Reported(None, status["reason"], text)
    if text.startswith("{", start):
        # The server's error fills the line, so only the text before it is Azure CLI's.
        return Reported(_json_error_code(text, start), None, text[:line.start()])
    response = _response(text, start)
    if response is not None:
        return Reported(
            _rest_body_code(response.body), response.reason, _azure_cli_text(text, line.start(), response),
        )
    return Reported(None, None, text)


def classify(stderr: bytes) -> str:
    """Return the `ArmResourceError` code for a failed Azure CLI call's stderr, `FAILED` when none fits.

    The first `ERROR: ` line names the failure, as `extract` reads it. An `az rest` body after its
    reason phrase can hold any text, including lines that look like another form or like Azure CLI's
    own messages, so no later line decides, and the messages Azure CLI writes for its own failures
    count only outside the body.
    """
    text = stderr.decode("utf-8", errors="replace")
    line = _ERROR_LINE.search(text)
    if line is not None and _HTTP_REFUSAL.match(text, line.end()):
        return "INVALID_ENDPOINT"
    reported = extract(text)
    category = _mapped(_CODES, reported.code) or _mapped(_REASONS, reported.reason)
    if category is not None:
        return category
    for pattern, category in _LOCAL_ERRORS:
        if pattern.search(reported.own):
            return category
    return "FAILED"
