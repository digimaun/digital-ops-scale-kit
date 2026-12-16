# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""What a failed ARM call shows, and the rules that read it, for any provider.

A provider reads its own output into one `Evidence` value per failed call, and the engine decides
from that value alone. Azure CLI's forms live in `siteops.azure_cli_errors`. Nothing here reads
provider text.

- `ServerResponse`: Azure answered. Its root ARM error code and HTTP reason phrase, as sent.
- `LocalDiagnostic`: the provider refused before it sent the request, or reported a failure in a
  message of its own, named by a closed category.
- `TransportFailure`: the connection was lost, refused, unresolved or timed out, with no response.
- `CallEnded`: Site Ops ended the call. The request may have been sent.
- `Opaque`: none of these is proven.

A deployment's submission, its polls and a wait step read `failure_class`. A code decides first.
An unmapped code can still be transient by its reason phrase, but a reason phrase decides a definite
class only when there is no code. The provider's advice to sign in again is permanent when neither a
matched code nor a transient reason phrase decides. An HTTP status, which no provider reports yet,
will follow the same order after the code.

The public category comes from `public_failure` over the same value, so the class and the category
agree. A resource read's error code comes from `read_error_code`. The read and the deployment tables
differ where a read and a write mean different things, and `tests/test_arm_failures.py` pins each
difference.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

from siteops.diagnostics import CHECK_REFUSED, OTHER_FAILURE, ProviderFailure, arm_failure

# ARM's codes for a throttled request (429). AKS's resource provider answers with `Throttled`.
THROTTLING_CODES = ("TooManyRequests", "SubscriptionRequestsThrottled", "TenantRequestsThrottled", "Throttled")
# ARM's codes for a temporary server fault (5xx).
SERVER_ERROR_CODES = ("InternalServerError", "BadGateway", "ServiceUnavailable", "GatewayTimeout", "ServerTimeout")
# The HTTP reason phrases of the same responses, for a response without a code.
THROTTLING_REASONS = ("Too Many Requests",)
SERVER_ERROR_REASONS = ("Internal Server Error", "Bad Gateway", "Service Unavailable", "Gateway Timeout", "Gateway Time-out")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def folded(value: str) -> str:
    """A code or reason phrase as the tables here compare it: ASCII lowercase, with single spaces."""
    return " ".join(value.split()).translate(_ASCII_LOWER)


@dataclass(frozen=True)
class ServerResponse:
    """A response the server sent: its ARM code and HTTP reason phrase as written, each None when absent."""

    code: str | None = None
    reason: str | None = None
    # The provider's advice to sign in again, which Azure CLI adds after a 401 with a claims challenge.
    sign_in: bool = False


@dataclass(frozen=True)
class LocalDiagnostic:
    """A failure the provider reports in a message of its own, by a closed category.

    A resource read's categories are `ArmResourceError` codes. A deployment adds `PARAMETERS_MISSING`,
    template parameters without a value, `TOOL_MISSING`, a provider that is not installed, and
    `TOOL_NOT_STARTED`, a provider whose process the operating system did not start.
    """

    category: str


@dataclass(frozen=True)
class TransportFailure:
    """A connection that was lost, refused, unresolved or timed out before any response."""


class CallEndCause(Enum):
    """Why Site Ops ended a provider call."""

    TIMEOUT = "timeout"
    OUTPUT_LIMIT = "output-limit"
    SUPERVISION = "supervision"


@dataclass(frozen=True)
class CallEnded:
    """Site Ops ended the call before it finished, so the request may have been sent."""

    cause: CallEndCause


@dataclass(frozen=True)
class Opaque:
    """A failure that shows none of the other forms. Nothing in it counts."""


Evidence = ServerResponse | LocalDiagnostic | TransportFailure | CallEnded | Opaque


class FailureClass(Enum):
    """What a failed call shows about its request, for a deployment's submission, its polls and a wait step.

    `NOT_SENT` is a request the provider never sent: a submission fails definitely, and a read can try
    again, since the cause can clear. So `definite` is a submission's rule, and a wait fails fast only on
    `NOT_FOUND`, `SUBSCRIPTION` and `PERMANENT`.
    """

    TRANSIENT = "transient"
    UNKNOWN = "unknown"
    NOT_FOUND = "not found"
    PERMANENT = "permanent"
    SUBSCRIPTION = "subscription"
    NOT_SENT = "not sent"

    @property
    def definite(self) -> bool:
        """Whether a submission that failed this way failed definitely: refused, or never sent.

        A wait poll retries `NOT_SENT`, which this includes.
        """
        return self in _DEFINITE


_DEFINITE = frozenset({
    FailureClass.NOT_FOUND, FailureClass.PERMANENT, FailureClass.SUBSCRIPTION, FailureClass.NOT_SENT,
})


def _folded_set(*values: str) -> frozenset[str]:
    return frozenset(map(folded, values))


# A write: throttling, a temporary server fault or a request timeout (408) can pass, so the request is
# looked up and sent again only once Azure keeps reporting it missing.
TRANSIENT_CODES = _folded_set(*THROTTLING_CODES, *SERVER_ERROR_CODES, "RequestTimeout")
TRANSIENT_REASONS = _folded_set(*THROTTLING_REASONS, *SERVER_ERROR_REASONS, "Request Timeout")
NOT_FOUND_CODES = _folded_set(
    "ResourceNotFound", "ResourceGroupNotFound", "ParentResourceNotFound", "DeploymentNotFound", "NotFound",
)
NOT_FOUND_REASONS = _folded_set("Not Found")
# Azure refused the request, and the same request is refused the same way again.
REFUSAL_CODES = _folded_set(
    "AuthorizationFailed", "LinkedAuthorizationFailed", "InvalidAuthenticationToken",
    "InvalidAuthenticationTokenTenant", "InvalidAuthenticationTokenAudience", "ExpiredAuthenticationToken",
    "InvalidResourceId", "InvalidTemplate", "InvalidTemplateDeployment",
)
REFUSAL_REASONS = _folded_set("Forbidden")
SUBSCRIPTION_CODES = _folded_set("SubscriptionNotFound")
_CODE_CLASSES = (
    (SUBSCRIPTION_CODES, FailureClass.SUBSCRIPTION),
    (TRANSIENT_CODES, FailureClass.TRANSIENT),
    (NOT_FOUND_CODES, FailureClass.NOT_FOUND),
    (REFUSAL_CODES, FailureClass.PERMANENT),
)
_REASON_CLASSES = (
    (NOT_FOUND_REASONS, FailureClass.NOT_FOUND),
    (REFUSAL_REASONS, FailureClass.PERMANENT),
)
_LOCAL_CLASSES = MappingProxyType({
    "SUBSCRIPTION_MISSING": FailureClass.SUBSCRIPTION,
    "NOT_LOGGED_IN": FailureClass.PERMANENT,
    "INVALID_ENDPOINT": FailureClass.PERMANENT,
    "FORBIDDEN": FailureClass.PERMANENT,
    "NOT_FOUND": FailureClass.NOT_FOUND,
    "THROTTLED": FailureClass.TRANSIENT,
    "SERVER_ERROR": FailureClass.TRANSIENT,
    "PARAMETERS_MISSING": FailureClass.PERMANENT,
    "TOOL_MISSING": FailureClass.PERMANENT,
    "TOOL_NOT_STARTED": FailureClass.NOT_SENT,
})

_LOCAL_CATEGORIES = MappingProxyType({
    "PARAMETERS_MISSING": "template-invalid",
    "SUBSCRIPTION_MISSING": "subscription-not-visible",
    "TOOL_MISSING": "tool-unavailable",
    "TOOL_NOT_STARTED": "tool-unavailable",
})

# A read, by `ArmResourceError` code. A read changes nothing, so it names what failed rather than whether
# to send it again.
_READ_CODES = MappingProxyType({
    **dict.fromkeys(map(folded, THROTTLING_CODES), "THROTTLED"),
    **dict.fromkeys(map(folded, SERVER_ERROR_CODES), "SERVER_ERROR"),
    "authorizationfailed": "FORBIDDEN",
    "linkedauthorizationfailed": "FORBIDDEN",
    "resourcenotfound": "NOT_FOUND",
    "resourcegroupnotfound": "NOT_FOUND",
    "subscriptionnotfound": "SUBSCRIPTION_MISSING",
    "invalidsubscriptionid": "SUBSCRIPTION_MISSING",
})
_READ_REASONS = MappingProxyType({
    **dict.fromkeys(map(folded, THROTTLING_REASONS), "THROTTLED"),
    **dict.fromkeys(map(folded, SERVER_ERROR_REASONS), "SERVER_ERROR"),
    "forbidden": "FORBIDDEN",
    "not found": "NOT_FOUND",
})
# The local categories a read reports as its own `ArmResourceError` code. A deployment's own categories
# read as `FAILED`.
_READ_LOCAL_CODES = frozenset({
    "INVALID_ENDPOINT", "SUBSCRIPTION_MISSING", "NOT_LOGGED_IN", "FORBIDDEN", "NOT_FOUND", "THROTTLED",
    "SERVER_ERROR",
})


def _check_refused(code: str | None) -> bool:
    return code is not None and arm_failure([{"code": code}]) == CHECK_REFUSED


def failure_class(evidence: Evidence | None) -> FailureClass:
    """The class of a failed call's evidence. None, from a call that gave none, is unknown."""
    if isinstance(evidence, ServerResponse):
        code = None if evidence.code is None else folded(evidence.code)
        reason = None if evidence.reason is None else folded(evidence.reason)
        if _check_refused(evidence.code):
            return FailureClass.PERMANENT
        for codes, matched in _CODE_CLASSES:
            if code in codes:
                return matched
        if reason in TRANSIENT_REASONS:
            return FailureClass.TRANSIENT
        if evidence.sign_in:
            return FailureClass.PERMANENT
        if code is None:
            for reasons, matched in _REASON_CLASSES:
                if reason in reasons:
                    return matched
        return FailureClass.UNKNOWN
    if isinstance(evidence, LocalDiagnostic):
        return _LOCAL_CLASSES.get(evidence.category, FailureClass.UNKNOWN)
    if isinstance(evidence, TransportFailure):
        return FailureClass.TRANSIENT
    return FailureClass.UNKNOWN


def public_failure(evidence: Evidence | None) -> ProviderFailure:
    """The public category of a failed call's evidence, never with an Azure code.

    A code names a category only through `arm_failure`'s allowlist, which also names a template's own
    check refusal. The provider's own reports of missing parameters, a subscription it cannot see and a
    tool it cannot run name theirs, and so does Site Ops' own deadline. Anything else is `other`.
    """
    if isinstance(evidence, ServerResponse) and evidence.code is not None:
        failure = arm_failure([{"code": evidence.code}])
        return failure if failure == CHECK_REFUSED else ProviderFailure(failure.category)
    if isinstance(evidence, LocalDiagnostic):
        category = _LOCAL_CATEGORIES.get(evidence.category)
        return OTHER_FAILURE if category is None else ProviderFailure(category)
    if isinstance(evidence, CallEnded) and evidence.cause is CallEndCause.TIMEOUT:
        return ProviderFailure("timeout")
    return OTHER_FAILURE


def read_error_code(evidence: Evidence | None) -> str:
    """The `ArmResourceError` code of a failed read's evidence, else `FAILED`."""
    if isinstance(evidence, LocalDiagnostic):
        return evidence.category if evidence.category in _READ_LOCAL_CODES else "FAILED"
    if isinstance(evidence, ServerResponse):
        for table, key in ((_READ_CODES, evidence.code), (_READ_REASONS, evidence.reason)):
            if key is not None and (code := table.get(folded(key))) is not None:
                return code
        if evidence.sign_in:
            return "NOT_LOGGED_IN"
    return "FAILED"


def deployment_absent(evidence: Evidence | None) -> bool:
    """Whether a lookup's evidence is Azure's own answer that the deployment does not exist."""
    return isinstance(evidence, ServerResponse) and evidence.code is not None and (
        folded(evidence.code) == "deploymentnotfound"
    )
