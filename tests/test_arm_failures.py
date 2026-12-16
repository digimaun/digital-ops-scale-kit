# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""The rules that read a failed ARM call's typed evidence, apart from any provider's text."""

import ast
from pathlib import Path

import pytest

from siteops import arm_failures, arm_resources, diagnostics
from siteops.arm_failures import (
    CallEndCause,
    CallEnded,
    FailureClass,
    LocalDiagnostic,
    Opaque,
    ServerResponse,
    TransportFailure,
    deployment_absent,
    failure_class,
    public_failure,
    read_error_code,
)
from siteops.diagnostics import CHECK_REFUSED, OTHER_FAILURE, ProviderFailure

TRANSIENT, UNKNOWN, NOT_FOUND = FailureClass.TRANSIENT, FailureClass.UNKNOWN, FailureClass.NOT_FOUND
PERMANENT, SUBSCRIPTION, NOT_SENT = FailureClass.PERMANENT, FailureClass.SUBSCRIPTION, FailureClass.NOT_SENT
_SOURCE = Path(arm_failures.__file__).parent

# Every code a table names: its class for a deployment's calls, the `ArmResourceError` code a read reports
# and the public category. A read and a write differ where they mean different things: a read names what
# failed, and a write's class decides whether it is sent again or reported as definite.
_CODES = [
    ("TooManyRequests", TRANSIENT, "THROTTLED", "other"),
    ("SubscriptionRequestsThrottled", TRANSIENT, "THROTTLED", "other"),
    ("TenantRequestsThrottled", TRANSIENT, "THROTTLED", "other"),
    ("Throttled", TRANSIENT, "THROTTLED", "other"),
    ("InternalServerError", TRANSIENT, "SERVER_ERROR", "other"),
    ("BadGateway", TRANSIENT, "SERVER_ERROR", "other"),
    ("ServiceUnavailable", TRANSIENT, "SERVER_ERROR", "other"),
    ("GatewayTimeout", TRANSIENT, "SERVER_ERROR", "other"),
    ("ServerTimeout", TRANSIENT, "SERVER_ERROR", "other"),
    # A 408 can pass, so a write is sent again, but a read has no category for it.
    ("RequestTimeout", TRANSIENT, "FAILED", "other"),
    ("ResourceNotFound", NOT_FOUND, "NOT_FOUND", "other"),
    ("ResourceGroupNotFound", NOT_FOUND, "NOT_FOUND", "other"),
    # A write's target or a deployment that is missing. A read reports only a missing resource or group.
    ("ParentResourceNotFound", NOT_FOUND, "FAILED", "other"),
    ("DeploymentNotFound", NOT_FOUND, "FAILED", "other"),
    ("NotFound", NOT_FOUND, "FAILED", "other"),
    ("AuthorizationFailed", PERMANENT, "FORBIDDEN", "authorization-failed"),
    ("LinkedAuthorizationFailed", PERMANENT, "FORBIDDEN", "other"),
    # Refusals that a read reports as a failure without a category.
    ("InvalidAuthenticationToken", PERMANENT, "FAILED", "other"),
    ("InvalidAuthenticationTokenTenant", PERMANENT, "FAILED", "other"),
    ("InvalidAuthenticationTokenAudience", PERMANENT, "FAILED", "other"),
    ("ExpiredAuthenticationToken", PERMANENT, "FAILED", "other"),
    ("InvalidResourceId", PERMANENT, "FAILED", "other"),
    ("InvalidTemplate", PERMANENT, "FAILED", "template-invalid"),
    # Validation's rejection of a deployment, whose cause is in its inner errors, so no category names it.
    ("InvalidTemplateDeployment", PERMANENT, "FAILED", "other"),
    ("SubscriptionNotFound", SUBSCRIPTION, "SUBSCRIPTION_MISSING", "subscription-not-visible"),
    # A malformed subscription ID can be a read's typo, but a write keeps it unknown, as before.
    ("InvalidSubscriptionId", UNKNOWN, "SUBSCRIPTION_MISSING", "other"),
    ("Conflict", UNKNOWN, "FAILED", "other"),
    ("DeploymentActive", UNKNOWN, "FAILED", "other"),
    ("DeploymentFailed", UNKNOWN, "FAILED", "other"),
]


@pytest.mark.parametrize(("code", "expected", "read", "category"), _CODES, ids=[row[0] for row in _CODES])
def test_each_code_has_one_class_one_read_code_and_one_category(code, expected, read, category):
    for written in (code, code.upper(), code.lower()):
        evidence = ServerResponse(written)
        assert failure_class(evidence) is expected
        assert read_error_code(evidence) == read
        # The public allowlist admits a code only as Azure spells it.
        assert public_failure(evidence) == ProviderFailure(category if written == code else "other")


def test_every_code_in_a_table_has_a_pinned_row():
    pinned = {arm_failures.folded(row[0]) for row in _CODES}
    tables = (
        arm_failures.TRANSIENT_CODES | arm_failures.NOT_FOUND_CODES | arm_failures.REFUSAL_CODES
        | arm_failures.SUBSCRIPTION_CODES | set(arm_failures._READ_CODES)
        | set(map(arm_failures.folded, diagnostics._AZURE_CODES))
    )
    assert tables <= pinned


_REASONS = [
    ("Too Many Requests", TRANSIENT, "THROTTLED"),
    ("Service Unavailable", TRANSIENT, "SERVER_ERROR"),
    ("Gateway Time-out", TRANSIENT, "SERVER_ERROR"),
    ("Request Timeout", TRANSIENT, "FAILED"),
    ("Not Found", NOT_FOUND, "NOT_FOUND"),
    ("Forbidden", PERMANENT, "FORBIDDEN"),
    ("Unauthorized", UNKNOWN, "FAILED"),
    ("Conflict", UNKNOWN, "FAILED"),
]


@pytest.mark.parametrize(("reason", "expected", "read"), _REASONS, ids=[row[0] for row in _REASONS])
def test_a_reason_phrase_without_a_code_has_its_own_class(reason, expected, read):
    evidence = ServerResponse(reason=reason)
    assert failure_class(evidence) is expected
    assert read_error_code(evidence) == read
    assert public_failure(evidence) == OTHER_FAILURE


@pytest.mark.parametrize(("evidence", "expected"), [
    # A code decides first, whatever the reason phrase beside it.
    (ServerResponse("AuthorizationFailed", "Service Unavailable"), PERMANENT),
    (ServerResponse("TooManyRequests", "Forbidden"), TRANSIENT),
    # An unmapped code can still be transient by its reason phrase.
    (ServerResponse("Conflict", "Service Unavailable"), TRANSIENT),
    # But a reason phrase makes a failure definite only without a code.
    (ServerResponse("Conflict", "Not Found"), UNKNOWN),
    (ServerResponse("Conflict", "Forbidden"), UNKNOWN),
    # Azure CLI's advice to sign in again, after a 401 with a claims challenge.
    (ServerResponse(sign_in=True), PERMANENT),
    (ServerResponse("Conflict", sign_in=True), PERMANENT),
    (ServerResponse("TooManyRequests", sign_in=True), TRANSIENT),
    (ServerResponse("Conflict", "Service Unavailable", sign_in=True), TRANSIENT),
    (ServerResponse(), UNKNOWN),
], ids=repr)
def test_a_code_outranks_a_reason_phrase(evidence, expected):
    assert failure_class(evidence) is expected


@pytest.mark.parametrize(("category", "expected", "read", "public"), [
    ("SUBSCRIPTION_MISSING", SUBSCRIPTION, "SUBSCRIPTION_MISSING", "subscription-not-visible"),
    ("NOT_LOGGED_IN", PERMANENT, "NOT_LOGGED_IN", "other"),
    ("INVALID_ENDPOINT", PERMANENT, "INVALID_ENDPOINT", "other"),
    ("FORBIDDEN", PERMANENT, "FORBIDDEN", "other"),
    ("NOT_FOUND", NOT_FOUND, "NOT_FOUND", "other"),
    ("THROTTLED", TRANSIENT, "THROTTLED", "other"),
    ("SERVER_ERROR", TRANSIENT, "SERVER_ERROR", "other"),
    # A deployment's own categories, which a read never reports as its own.
    ("PARAMETERS_MISSING", PERMANENT, "FAILED", "template-invalid"),
    ("TOOL_MISSING", PERMANENT, "FAILED", "tool-unavailable"),
    ("TOOL_NOT_STARTED", NOT_SENT, "FAILED", "tool-unavailable"),
    ("SOMETHING_ELSE", UNKNOWN, "FAILED", "other"),
])
def test_a_local_diagnostic_has_its_own_class(category, expected, read, public):
    evidence = LocalDiagnostic(category)
    assert failure_class(evidence) is expected
    assert read_error_code(evidence) == read
    assert public_failure(evidence) == ProviderFailure(public)


@pytest.mark.parametrize(("evidence", "expected", "public"), [
    (TransportFailure(), TRANSIENT, OTHER_FAILURE),
    (CallEnded(CallEndCause.TIMEOUT), UNKNOWN, ProviderFailure("timeout")),
    (CallEnded(CallEndCause.OUTPUT_LIMIT), UNKNOWN, OTHER_FAILURE),
    (CallEnded(CallEndCause.SUPERVISION), UNKNOWN, OTHER_FAILURE),
    (Opaque(), UNKNOWN, OTHER_FAILURE),
    (None, UNKNOWN, OTHER_FAILURE),
], ids=repr)
def test_a_call_without_a_response_is_never_definite(evidence, expected, public):
    assert failure_class(evidence) is expected
    assert not failure_class(evidence).definite
    assert read_error_code(evidence) == "FAILED"
    assert public_failure(evidence) == public


def test_only_a_refusal_or_a_request_never_sent_is_definite():
    assert {member for member in FailureClass if member.definite} == {NOT_FOUND, PERMANENT, SUBSCRIPTION, NOT_SENT}


@pytest.mark.parametrize("evidence", [
    ServerResponse("TemplateFailed"),
    ServerResponse("templatefailed"),
    ServerResponse("TemplateFailed", "Service Unavailable"),
])
def test_a_templates_own_check_refusal_is_definite(monkeypatch, evidence):
    monkeypatch.setattr(diagnostics, "TEMPLATE_EVALUATION_CODES", frozenset({"TemplateFailed"}))
    refused = evidence.code == "TemplateFailed"
    assert failure_class(evidence) is (PERMANENT if refused else UNKNOWN)
    assert public_failure(evidence) == (CHECK_REFUSED if refused else OTHER_FAILURE)


def _every_evidence():
    yield from (ServerResponse(row[0]) for row in _CODES)
    yield from (ServerResponse(reason=row[0]) for row in _REASONS)
    yield from (LocalDiagnostic(category) for category in (*arm_failures._LOCAL_CLASSES, "SOMETHING_ELSE"))
    yield from (TransportFailure(), Opaque(), None, ServerResponse(sign_in=True))
    yield from (CallEnded(cause) for cause in CallEndCause)


def test_no_public_category_carries_an_azure_code():
    assert all(public_failure(evidence).azure_code is None for evidence in _every_evidence())


def test_a_read_reports_only_its_own_error_codes():
    assert {read_error_code(evidence) for evidence in _every_evidence()} <= set(arm_resources._ERROR_TEXT)


@pytest.mark.parametrize(("evidence", "absent"), [
    (ServerResponse("DeploymentNotFound"), True),
    (ServerResponse("deploymentnotfound", "Not Found"), True),
    (ServerResponse("ResourceNotFound"), False),
    (ServerResponse("ResourceGroupNotFound"), False),
    (ServerResponse("NotFound"), False),
    (ServerResponse(reason="Not Found"), False),
    (LocalDiagnostic("NOT_FOUND"), False),
    (TransportFailure(), False),
    (Opaque(), False),
    (None, False),
], ids=repr)
def test_only_azures_own_code_shows_a_deployment_is_absent(evidence, absent):
    assert deployment_absent(evidence) is absent


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module


def test_the_rules_import_no_provider():
    assert set(_imports(_SOURCE / "arm_failures.py")) <= {
        "__future__", "dataclasses", "enum", "types", "siteops.diagnostics",
    }


def test_the_rules_module_stays_provider_free_through_diagnostics():
    for name in _imports(_SOURCE / "diagnostics.py"):
        assert not name.startswith(("azure", "siteops.azure_cli_errors", "siteops.process_supervision")), name
        assert name not in {"subprocess", "siteops.executor"}, name


def test_the_executor_reads_azure_cli_stderr_only_where_an_arm_call_returns():
    tree = ast.parse((_SOURCE / "executor.py").read_text(encoding="utf-8"))
    readers = {"parse", "deployment_evidence", "classify"}
    owners = []
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Attribute) and node.attr in readers
                    and isinstance(node.value, ast.Name) and node.value.id == "azure_cli_errors"
                ):
                    owners.append(function.name)
    assert owners and set(owners) == {"_arm_call"}
