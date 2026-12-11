# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Classify a failed Azure CLI read from what it wrote to stderr.

Azure CLI reports a failed request in one of two forms. `az rest` writes
`ERROR: <reason phrase>(<response body>)`, where an ARM body is
`{"error": {"code": ...}}`, and just `ERROR: <reason phrase>` without a
body. A command that uses an Azure SDK client, such as `az resource show`,
writes `ERROR: (<code>) <message>`, or `Operation returned an invalid
status '<reason phrase>'` for a body without a code. The first `ERROR: `
line decides, by its ARM code and then its reason phrase, and after it the
messages Azure CLI writes for its own failures before it sends anything.

The code tuples are shared, so a wait step's poll and a read agree on which
ARM codes mean throttling and which a temporary server fault.
"""

from __future__ import annotations

import json
import re
from types import MappingProxyType

# ARM's codes for a throttled request (429).
THROTTLING_CODES = ("TooManyRequests", "SubscriptionRequestsThrottled", "TenantRequestsThrottled")
# ARM's codes for a temporary server fault (5xx).
SERVER_ERROR_CODES = ("InternalServerError", "BadGateway", "ServiceUnavailable", "GatewayTimeout", "ServerTimeout")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(value: str) -> str:
    return value.translate(_ASCII_LOWER)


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
    "too many requests": "THROTTLED",
    "internal server error": "SERVER_ERROR",
    "bad gateway": "SERVER_ERROR",
    "service unavailable": "SERVER_ERROR",
    "gateway timeout": "SERVER_ERROR",
    "gateway time-out": "SERVER_ERROR",
    "forbidden": "FORBIDDEN",
    "not found": "NOT_FOUND",
})
# `az rest`: the reason phrase, then the body in parentheses unless it is empty.
_REST_FORM = re.compile(r"^ERROR: (?P<reason>[^(\r\n]*)(?P<body>\()?", re.MULTILINE)
# An Azure SDK client: the ARM code in parentheses leads the message.
_SDK_CODE = re.compile(r"\((?P<code>[A-Za-z][A-Za-z0-9]*)\)")
# The same form on a line of its own, for stderr without an `ERROR: ` line.
_SDK_FORM = re.compile(r"^\((?P<code>[A-Za-z][A-Za-z0-9]*)\)", re.MULTILINE)
_SDK_STATUS = re.compile(r"Operation returned an invalid status '(?P<reason>[^'\r\n]*)'")
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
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


def _rest_body_code(text: str, start: int) -> str | None:
    try:
        # JSON may start with whitespace, which `raw_decode` does not skip.
        body, _ = json.JSONDecoder().raw_decode(text, _JSON_SPACE.match(text, start).end())
    except (ValueError, RecursionError):
        return None
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _mapped(table: MappingProxyType, key: str | None) -> str | None:
    return None if key is None else table.get(_fold(key.strip()))


def _error_line(text: str, error: re.Match[str]) -> str | None:
    """The category that the first `ERROR: ` line names, by its ARM code and then its reason phrase."""
    reason = error.group("reason")
    if error.group("body"):
        category = _mapped(_CODES, _rest_body_code(text, error.end()))
        if category is None and not reason:
            sdk = _SDK_CODE.match(text, error.start("body"))
            category = _mapped(_CODES, sdk.group("code") if sdk else None)
        if category is not None:
            return category
    status = _SDK_STATUS.match(reason.strip())
    return _mapped(_REASONS, status.group("reason") if status else reason)


def classify(stderr: bytes) -> str:
    """Return the `ArmResourceError` code for a failed Azure CLI call's stderr, `FAILED` when none fits.

    The first `ERROR: ` line names the failure. An `az rest` body after its reason phrase can hold any
    text, including lines that look like another form, so no later line decides.
    """
    text = stderr.decode("utf-8", errors="replace")
    error = _REST_FORM.search(text)
    if error is not None:
        category = _error_line(text, error)
    else:
        sdk = _SDK_FORM.search(text)
        status = _SDK_STATUS.search(text)
        category = _mapped(_CODES, sdk.group("code") if sdk else None) or _mapped(
            _REASONS, status.group("reason") if status else None,
        )
    if category is not None:
        return category
    for pattern, category in _LOCAL_ERRORS:
        if pattern.search(text):
            return category
    return "FAILED"
