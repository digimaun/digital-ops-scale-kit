"""Provider completion and cooperative stopping use the real execution boundary."""

import ast
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import siteops.executor as executor_module
from siteops import azure_cli_errors, process_supervision
from siteops.arm_failures import (
    CallEndCause,
    CallEnded,
    FailureClass,
    LocalDiagnostic,
    Opaque,
    ServerResponse,
    TransportFailure,
    failure_class,
)
from siteops.diagnostics import ProviderFailure
from siteops.executor import (
    DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES,
    DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS,
    ENGINE_TIMEOUT_SENTINEL,
    AzCliExecutor,
    ConditionObservation,
    DeploymentResult,
    KubectlResult,
    ProxySession,
    ToolCallResult,
    UnconfirmedCompletion,
    WaitResult,
    WaitState,
    _probe_arc_proxy_ready,
    _wait_or_stop,
)
from siteops.models import ArmTagCondition
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanExecutionMode
from siteops.results import OperationStatus, OutcomeReasonCode, RunStatus
from siteops.runtime import RuntimePaths
from tests.azure_cli_stderr import RECORDED_DEPLOYMENT, ROWS, SDK
from tests.test_orchestrator_results import _plan_result


@pytest.fixture
def executor(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "subprocess.Popen", MagicMock(side_effect=AssertionError("No real process")),
    )
    executor = AzCliExecutor(
        tmp_path / "workspace",
        runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"),
    )
    executor.bind_tool_paths(
        azure_cli=tmp_path / "az", kubectl=tmp_path / "kubectl",
    )
    try:
        yield executor
    finally:
        executor.close()


def _deployment(executor, stop, *, parameters=None):
    return executor.deploy_resource_group(
        "subscription", "rg", Path("template.json"), parameters or {},
        "deployment", "step", "site", stop_requested=stop,
    )


def _envelope(code, message):
    """What `az deployment ... create` prints for a request Azure refused: the response's ARM error body."""
    return "ERROR: " + json.dumps({"error": {"code": code, "message": message}}) + "\n"


@pytest.mark.parametrize(
    ("state", "unconfirmed"),
    [("Succeeded", None), ("Failed", None), ("Canceled", None)],
)
def test_terminal_observation_survives_a_simultaneous_stop(
    executor, monkeypatch, state, unconfirmed,
):
    stop = threading.Event()

    def observe(*args, **kwargs):
        stop.set()
        return ToolCallResult(True, json.dumps({"properties": {"provisioningState": state}}), "")

    monkeypatch.setattr(executor, "_run_az", observe)
    result = executor._poll_deployment([], [], "deployment", "step", "site", stop)

    assert result.success is (state == "Succeeded")
    assert result.unconfirmed is unconfirmed
    assert not result.stopped_before_start


@pytest.mark.parametrize(
    ("observation", "setting", "unconfirmed"),
    [
        (ToolCallResult(False, "", "ERROR: (DeploymentNotFound) Deployment 'deployment' could not be found."),
         "DEPLOYMENT_NOTFOUND_GRACE_SECONDS", UnconfirmedCompletion.NEVER_VISIBLE),
        (ToolCallResult(False, "", "AuthorizationFailed"), "DEPLOYMENT_OBSERVATION_GRACE_SECONDS",
         UnconfirmedCompletion.OBSERVATION_LOST),
        (ToolCallResult(True, '{"properties":{"provisioningState":"Running"}}', ""),
         "DEFAULT_AZ_TIMEOUT_SECONDS", UnconfirmedCompletion.DEADLINE_EXCEEDED),
    ],
)
def test_observation_deadlines_do_not_claim_remote_failure(
    executor, monkeypatch, observation, setting, unconfirmed,
):
    monkeypatch.setattr(f"siteops.executor.{setting}", -1)
    monkeypatch.setattr(executor, "_run_az", lambda *a, **k: observation)

    result = executor._poll_deployment([], [], "deployment", "step", "site")

    assert not result.success
    assert result.unconfirmed is unconfirmed
    assert result.deployment_name == "deployment"
    assert _CONFIRM in result.error


@pytest.mark.parametrize(
    ("message", "unconfirmed"),
    [(_envelope("AuthorizationFailed", "The client does not have authorization."), None),
     ("unrecognized client failure", UnconfirmedCompletion.SUBMIT_UNCLASSIFIED)],
)
def test_submit_rejection_is_distinct_from_unclassified_failure(
    executor, monkeypatch, message, unconfirmed,
):
    monkeypatch.setattr(executor, "_run_az", lambda *a, **k: ToolCallResult(False, "", message))

    proceed, result = executor._submit_deployment([], "deployment", "step", "site")

    assert not proceed
    assert result.unconfirmed is unconfirmed
    assert not result.success


# What Azure CLI 2.94.1 writes when its HTTP client loses the connection on Linux.
_RESET = ToolCallResult(
    False, "", "ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n",
)
_MISSING = ToolCallResult(False, "", "ERROR: (DeploymentNotFound) Deployment 'deployment' could not be found.")
_RUNNING = ToolCallResult(True, json.dumps({"properties": {"provisioningState": "Running"}}))


def _scripted(monkeypatch, executor, responses, on_show=None):
    """Answer each `create` and `show` from its own list, and record the verbs."""
    verbs = []

    def run(args, **kwargs):
        verbs.append(args[0])
        if args[0] == "show" and on_show is not None:
            on_show()
        return responses[args[0]].pop(0)

    monkeypatch.setattr(executor, "_run_az", run)
    monkeypatch.setattr("siteops.executor._wait_or_stop", lambda *args: False)
    return verbs


_SERVER_ERRORS = [
    ToolCallResult(False, "", _envelope("InternalServerError", "Encountered internal server error.")),
    ToolCallResult(False, "", _envelope("BadGateway", "The gateway received an invalid response.")),
    ToolCallResult(False, "", _envelope("GatewayTimeout", "The gateway did not receive a response in time.")),
]


@pytest.mark.parametrize("failure", _SERVER_ERRORS, ids=["internal", "bad-gateway", "gateway-timeout"])
@pytest.mark.parametrize("seen", [True, False], ids=["found", "missing"])
def test_a_submission_azure_answers_with_a_server_error_is_observed_by_name(executor, monkeypatch, failure, seen):
    """A server error may follow a PUT that reached ARM, so the deployment is looked up before any resubmit."""
    verbs = _scripted(monkeypatch, executor, {
        "create": [failure, ToolCallResult(True)], "show": [_RUNNING if seen else _MISSING],
    })
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert result == (True, _RUNNING if seen else None)
    assert verbs == (["create", "show"] if seen else ["create", "show", "create"])


_THROTTLED = ToolCallResult(False, "", _envelope("Throttled", "Please try again after '6' seconds."))
_THROTTLED_IN_PROSE = ToolCallResult(False, "", _envelope("Conflict", "Another operation on the resource was throttled."))
# `az deployment group create` prints a failed request's body as Azure sent it, here wrapped with CRLF, as
# Azure CLI 2.70.0's and 2.94.1's template handler renders it.
_WRAPPED_THROTTLED = ToolCallResult(
    False, "", 'ERROR: {\r\n  "error": {\r\n    "code": "TooManyRequests",\r\n    "message": "Retry later."\r\n'
    "  }\r\n}\n",
)


@pytest.mark.parametrize("failure", [_THROTTLED, _WRAPPED_THROTTLED], ids=["code", "wrapped-body"])
def test_a_throttled_submission_is_observed_by_name_before_it_is_sent_again(executor, monkeypatch, failure):
    verbs = _scripted(monkeypatch, executor, {"create": [failure, ToolCallResult(True)], "show": [_MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert result == (True, None)
    assert verbs == ["create", "show", "create"]


def _provider_message(message):
    return ToolCallResult(False, "", _envelope("InvalidParameter", message))


@pytest.mark.parametrize("failure", [
    pytest.param(_THROTTLED_IN_PROSE, id="word-in-prose"),
    pytest.param(_provider_message("The value '{\"code\": \"Throttled\"}' is not allowed."), id="quoted-json-code"),
    pytest.param(_provider_message("Upstream reported ERROR: (Throttled) while validating."), id="quoted-error-line"),
    pytest.param(_provider_message("The value 'HTTP status code: 429' is not allowed."), id="quoted-status"),
    pytest.param(_provider_message("The value 'connection reset' is not allowed."), id="quoted-connection-reset"),
])
def test_a_providers_message_does_not_send_a_submission_again(executor, monkeypatch, failure):
    """A framed response's message never marks a submission as safe to repeat. Only its code does."""
    verbs = _scripted(monkeypatch, executor, {"create": [failure, ToolCallResult(True)], "show": [_MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert verbs == ["create"]


# What Azure CLI writes when its HTTP client loses the connection on Windows, or a read times out.
_RECORDED_RESET = ToolCallResult(
    False, "", "ERROR: ('Connection aborted.', ConnectionResetError(10054, 'An existing connection was forcibly "
    "closed by the remote host', None, 10054, None))\n",
)
_READ_TIMED_OUT = ToolCallResult(
    False, "", "ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): Read timed out. (read timeout=300)\n",
)


@pytest.mark.parametrize(
    "failure", [_RESET, _RECORDED_RESET, _READ_TIMED_OUT], ids=["reset-linux", "reset-windows", "read-timed-out"],
)
def test_an_ambiguous_submission_is_sent_again_only_after_azure_confirms_it_absent(executor, monkeypatch, failure):
    verbs = _scripted(monkeypatch, executor, {"create": [failure, ToolCallResult(True)], "show": [_MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert result == (True, None)
    assert verbs == ["create", "show", "create"]


# Python converts no integer of more than 4,300 digits, so `json.loads` raises a plain ValueError, and a
# deep enough array makes it raise a RecursionError.
_UNREADABLE = {"long-integer": "1" * 5000, "deep-nesting": "[" * 100000 + "]" * 100000}


@pytest.mark.parametrize("value", _UNREADABLE.values(), ids=_UNREADABLE)
def test_a_show_that_json_cannot_read_does_not_confirm_a_submission(executor, monkeypatch, value):
    unreadable = ToolCallResult(True, '{"properties": {"provisioningState": "Running", "n": ' + value + "}}")
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET], "show": [unreadable]})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert verbs == ["create", "show"]


@pytest.mark.parametrize("value", _UNREADABLE.values(), ids=_UNREADABLE)
def test_a_poll_that_json_cannot_read_is_no_observation(executor, monkeypatch, value):
    verbs = _scripted(monkeypatch, executor, {"show": [
        ToolCallResult(True, '{"properties": {"provisioningState": "Running", "n": ' + value + "}}"),
        ToolCallResult(True, json.dumps({"properties": {"provisioningState": "Succeeded"}})),
    ]})

    result = executor._poll_deployment(["show"], ["operations"], "deployment", "step", "site")

    assert result.success and verbs == ["show", "show"]


@pytest.mark.parametrize("value", _UNREADABLE.values(), ids=_UNREADABLE)
def test_failed_operations_that_json_cannot_read_keep_the_deployment_error(executor, monkeypatch, value):
    failed = {"properties": {"provisioningState": "Failed", "error": {"code": "Conflict", "message": "Rejected."}}}
    verbs = _scripted(monkeypatch, executor, {
        "show": [ToolCallResult(True, json.dumps(failed))],
        "operations": [ToolCallResult(True, '[{"n": ' + value + "}]")],
    })

    result = executor._poll_deployment(["show"], ["operations"], "deployment", "step", "site")

    assert not result.success and result.unconfirmed is None and "Rejected." in result.error
    assert verbs == ["show", "operations"]


# Stderr that Azure CLI's forms read the other way from the evidence beside it, so a rule that read stderr
# instead of the evidence fails these tests.
_READS_DEFINITE = "ERROR: Subscription 'subscription' not found. Check the spelling and casing and try again.\n"
_READS_TRANSIENT = "ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n"
_READS_ABSENT = "ERROR: (DeploymentNotFound) Deployment 'deployment' could not be found.\n"


# What every unconfirmed deployment outcome asks of the operator.
_CONFIRM = "Check the deployment by name and its operations in Azure before you deploy again."


def _typed(evidence, stderr=None):
    """A failed call with typed evidence, beside stderr that reads differently."""
    if stderr is None:
        stderr = _READS_TRANSIENT if failure_class(evidence).definite else _READS_DEFINITE
    return ToolCallResult(False, "", stderr, evidence=evidence)


def _absent():
    return _typed(ServerResponse("DeploymentNotFound"))


@pytest.mark.parametrize("evidence", [
    ServerResponse("TooManyRequests"), ServerResponse(reason="Bad Gateway"), ServerResponse("RequestTimeout"),
    TransportFailure(),
], ids=repr)
def test_a_submission_is_sent_again_on_transient_evidence_alone(executor, monkeypatch, evidence):
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(evidence), ToolCallResult(True)],
                                              "show": [_absent()]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert result == (True, None)
    assert verbs == ["create", "show", "create"]


@pytest.mark.parametrize(("evidence", "failure", "message"), [
    (ServerResponse("AuthorizationFailed"), ProviderFailure("authorization-failed"), None),
    (ServerResponse("InvalidTemplateDeployment"), ProviderFailure(), None),
    (ServerResponse("ResourceGroupNotFound"), ProviderFailure(), None),
    (ServerResponse(reason="Forbidden"), ProviderFailure(), None),
    (ServerResponse("SubscriptionNotFound"), ProviderFailure("subscription-not-visible"), "No deployment was started."),
    (LocalDiagnostic("SUBSCRIPTION_MISSING"), ProviderFailure("subscription-not-visible"),
     "No deployment was started."),
    (LocalDiagnostic("PARAMETERS_MISSING"), ProviderFailure("template-invalid"), "Template parameters have no value"),
    (LocalDiagnostic("TOOL_MISSING"), ProviderFailure("tool-unavailable"), None),
    (LocalDiagnostic("TOOL_NOT_STARTED"), ProviderFailure("tool-unavailable"), None),
    (LocalDiagnostic("INVALID_ENDPOINT"), ProviderFailure(),
     "Run `az cloud show` and check `endpoints.resourceManager`."),
], ids=repr)
def test_a_submission_fails_definitely_on_definite_evidence_alone(executor, monkeypatch, evidence, failure, message):
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(evidence)], "show": [_absent()]})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and not result.success and result.unconfirmed is None
    assert result.failure == failure
    assert verbs == ["create"]
    if message is None:
        assert "No deployment was started." not in result.error
    else:
        assert message in result.error


@pytest.mark.parametrize("evidence", [
    ServerResponse("Conflict"), ServerResponse(), Opaque(), CallEnded(CallEndCause.OUTPUT_LIMIT),
    CallEnded(CallEndCause.SUPERVISION), ServerResponse("Conflict", "Not Found"),
], ids=repr)
def test_a_submission_without_definite_or_transient_evidence_is_unconfirmed(executor, monkeypatch, evidence):
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(evidence, _READS_DEFINITE)], "show": [_absent()]})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert "No deployment was started." not in result.error
    assert verbs == ["create"]


def test_a_submission_site_ops_ended_is_polled_by_its_evidence(executor, monkeypatch):
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(CallEnded(CallEndCause.TIMEOUT))], "show": []})

    assert executor._submit_deployment(["create"], "deployment", "step", "site") == (True, None)
    assert verbs == ["create"]


def test_typed_evidence_outranks_the_timeout_message_in_stderr(executor, monkeypatch):
    stderr = ENGINE_TIMEOUT_SENTINEL.format(timeout=DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS)
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(Opaque(), stderr)], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site")

    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert verbs == ["create"]


@pytest.mark.parametrize("evidence", [
    ServerResponse("ResourceNotFound"), ServerResponse("ResourceGroupNotFound"), ServerResponse(reason="Not Found"),
    LocalDiagnostic("NOT_FOUND"), Opaque(),
], ids=repr)
def test_only_azures_deployment_not_found_code_confirms_absence(executor, monkeypatch, evidence):
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET, ToolCallResult(True)],
                                              "show": [_typed(evidence, _READS_ABSENT)]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert verbs == ["create", "show"]


@pytest.mark.parametrize(("evidence", "stderr", "unconfirmed"), [
    (ServerResponse("DeploymentNotFound"), _READS_TRANSIENT, UnconfirmedCompletion.NEVER_VISIBLE),
    (ServerResponse("ResourceNotFound"), _READS_TRANSIENT, UnconfirmedCompletion.NEVER_VISIBLE),
    (TransportFailure(), _READS_ABSENT, UnconfirmedCompletion.OBSERVATION_LOST),
    (ServerResponse("AuthorizationFailed"), _READS_ABSENT, UnconfirmedCompletion.OBSERVATION_LOST),
    (Opaque(), _READS_ABSENT, UnconfirmedCompletion.OBSERVATION_LOST),
], ids=repr)
def test_a_poll_reads_a_deployment_missing_from_its_evidence_alone(executor, monkeypatch, evidence, stderr,
                                                                   unconfirmed):
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", -1)
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_OBSERVATION_GRACE_SECONDS", -1)
    monkeypatch.setattr(executor, "_run_az", lambda *a, **k: _typed(evidence, stderr))

    result = executor._poll_deployment(["show"], ["operations"], "deployment", "step", "site")

    assert not result.success and result.unconfirmed is unconfirmed


def _class(stderr, command):
    return failure_class(azure_cli_errors.parse(stderr, command=command))


def _recorded_stderr(case):
    return next(param.values[0] for param in RECORDED_DEPLOYMENT if param.id.startswith(case))


@pytest.mark.parametrize(("stderr", "parsed", "expected"), RECORDED_DEPLOYMENT)
def test_a_submission_acts_on_each_recorded_form_by_its_class(executor, monkeypatch, stderr, parsed, expected):
    verbs = _scripted(monkeypatch, executor, {"create": [ToolCallResult(False, "", stderr), ToolCallResult(True)],
                                              "show": [_MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    category = failure_class(expected)
    if category is FailureClass.TRANSIENT:
        assert (proceed, result) == (True, None) and verbs == ["create", "show", "create"]
    else:
        assert not proceed and verbs == ["create"]
        assert result.unconfirmed is (None if category.definite else UnconfirmedCompletion.SUBMIT_UNCLASSIFIED)


_SDK_ROWS = [row for row in ROWS if row.values[1] is SDK]


@pytest.mark.parametrize(("stderr", "command", "read", "resend"), _SDK_ROWS)
def test_a_poll_acts_on_each_form_of_a_show_by_its_class(executor, monkeypatch, stderr, command, read, resend):
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", -1)
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_OBSERVATION_GRACE_SECONDS", -1)
    monkeypatch.setattr(executor, "_run_az", lambda *a, **k: ToolCallResult(False, "", stderr.decode()))

    result = executor._poll_deployment(["show"], ["operations"], "deployment", "step", "site")

    missing = _class(stderr.decode(), command) is FailureClass.NOT_FOUND
    assert result.unconfirmed is (
        UnconfirmedCompletion.NEVER_VISIBLE if missing else UnconfirmedCompletion.OBSERVATION_LOST
    )


def test_one_not_found_does_not_confirm_absence_within_the_grace(executor, monkeypatch):
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET], "show": [_MISSING, _RUNNING]})

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert result == (True, _RUNNING)
    assert verbs == ["create", "show", "show"]


@pytest.mark.parametrize(("observation", "reason"), [
    (ToolCallResult(False, "", "ERROR: (AuthorizationFailed) The client does not have authorization."),
     "Azure reported AuthorizationFailed"),
    (ToolCallResult(True, json.dumps({"id": "/subscriptions/s/deployments/deployment", "properties": None})),
     "Azure returned no provisioning state"),
    (ToolCallResult(False, "", "status code: 503 ServiceUnavailable"),
     "Azure CLI reported: status code: 503 ServiceUnavailable"),
    (ToolCallResult(True, ""), "Azure returned no provisioning state"),
    (ToolCallResult(False, "", "ERROR: (ResourceGroupNotFound) Resource group 'rg' could not be found."),
     "Azure reported ResourceGroupNotFound"),
    (ToolCallResult(False, "", "ERROR: Operation returned an invalid status code 'Not Found'. status code: 404"),
     "Azure CLI reported: ERROR: Operation returned an invalid status code"),
    (ToolCallResult(False, "", "ERROR: Deployment 'deployment' could not be found."),
     "Azure CLI reported: ERROR: Deployment 'deployment' could not be found."),
], ids=["denied", "no-state", "transient", "empty", "group-missing", "bare-404", "prose-only"])
def test_an_ambiguous_submission_azure_cannot_confirm_is_reported_unknown(executor, monkeypatch, observation, reason):
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET, ToolCallResult(True)], "show": [observation]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert verbs == ["create", "show"]
    assert not proceed and not result.success
    assert result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert "could not confirm whether it exists" in result.error and "Connection reset" in result.error
    assert f"confirm whether it exists: {reason}" in result.error


def test_an_ambiguous_submission_with_nothing_to_observe_is_reported_unknown(executor, monkeypatch):
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site")

    assert verbs == ["create"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED


_DENIED = ToolCallResult(False, "", "ERROR: (AuthorizationFailed) The client does not have authorization.")


@pytest.mark.parametrize("stop_at", ["show", "show-denied", "wait"])
def test_a_stop_while_observing_an_ambiguous_submission_sends_nothing_more(executor, monkeypatch, stop_at):
    stop = threading.Event()
    verbs = _scripted(
        monkeypatch, executor, {"create": [_RESET], "show": [_DENIED if stop_at == "show-denied" else _MISSING]},
        on_show=stop.set if stop_at.startswith("show") else None,
    )
    if stop_at == "wait":
        monkeypatch.setattr("siteops.executor._wait_or_stop", lambda *args: stop.set())

    proceed, result = executor._submit_deployment(
        ["create"], "deployment", "step", "site", stop, show_args=["show"],
    )

    assert verbs == ["create", "show"]
    assert not proceed and not result.success and not result.stopped_before_start
    assert result.unconfirmed is UnconfirmedCompletion.STOPPED_OBSERVING
    assert _CONFIRM in result.error


def test_a_deployment_seen_as_a_stop_arrives_is_handed_to_polling(executor, monkeypatch):
    stop = threading.Event()
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET], "show": [_RUNNING]}, on_show=stop.set)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", stop, show_args=["show"])

    assert result == (True, _RUNNING)
    assert verbs == ["create", "show"]


@pytest.mark.parametrize("stop", [False, True])
def test_a_success_seen_while_observing_a_submission_is_the_result(executor, monkeypatch, stop):
    """Polling starts from the `show` that found the deployment, so a later failed read cannot hide it."""
    event = threading.Event()
    verbs = []
    succeeded = ToolCallResult(True, json.dumps({"properties": {
        "provisioningState": "Succeeded", "outputs": {"id": {"type": "String", "value": "resource-id"}}}}))

    def run(args, **kwargs):
        verbs.append(args[2])
        if args[2] == "create":
            return _RESET
        if stop:
            event.set()
        return succeeded if verbs.count("show") == 1 else _DENIED

    monkeypatch.setattr(executor, "_run_az", run)
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_OBSERVATION_GRACE_SECONDS", -1)

    result = _deployment(executor, event)

    assert verbs == ["create", "show"]
    assert result.success and result.outputs == {"id": {"type": "String", "value": "resource-id"}}


class _Clock:
    """A monotonic clock that moves only when a call or a wait spends time."""

    def __init__(self):
        self.now = 1000.0
        self.timeouts = []

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop=None):
        self.now += max(0.0, seconds)
        return False


def test_observing_a_submission_stops_at_the_deadline_with_capped_calls(executor, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("siteops.executor.time.monotonic", clock.monotonic)
    monkeypatch.setattr("siteops.executor._wait_or_stop", clock.wait)

    def run(args, *, timeout, **kwargs):
        clock.timeouts.append((timeout, deadline - clock.now))
        clock.now += min(30, timeout)
        return _MISSING

    monkeypatch.setattr(executor, "_run_az", run)
    deadline = clock.now + 40

    presence = executor._observe_submission(["show"], "site", None, deadline)

    assert presence == ("unknown", None)
    assert clock.now <= deadline
    assert clock.timeouts and all(1 <= timeout <= remaining for timeout, remaining in clock.timeouts)


def test_submission_retries_and_polling_share_one_deadline(executor, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("siteops.executor.time.monotonic", clock.monotonic)
    monkeypatch.setattr("siteops.executor._wait_or_stop", clock.wait)
    monkeypatch.setattr("siteops.executor.DEFAULT_AZ_TIMEOUT_SECONDS", 100)
    start = clock.now
    calls = []

    def run(args, *, timeout, **kwargs):
        calls.append((args[2], timeout, start + 100 - clock.now))
        if args[2] == "create":
            return _RESET
        clock.now += min(30, timeout)
        return _RUNNING

    monkeypatch.setattr(executor, "_run_az", run)

    result = _deployment(executor, threading.Event())

    assert result.unconfirmed is UnconfirmedCompletion.DEADLINE_EXCEEDED
    assert clock.now <= start + 100
    assert all(1 <= timeout <= remaining for verb, timeout, remaining in calls if verb == "show")


def _timed(monkeypatch, executor, clock, answers, show_seconds=30):
    """Answer each verb from its list, spending `show_seconds` of the fake clock on each `show`."""
    calls = []

    def run(args, *, timeout, **kwargs):
        calls.append((args[0], clock.now, timeout))
        if args[0] == "show":
            clock.now += min(show_seconds, timeout)
        return answers[args[0]].pop(0)

    monkeypatch.setattr("siteops.executor.time.monotonic", clock.monotonic)
    monkeypatch.setattr("siteops.executor._wait_or_stop", clock.wait)
    monkeypatch.setattr(executor, "_run_az", run)
    return calls


def test_a_not_found_from_a_show_started_inside_the_grace_does_not_confirm_absence(executor, monkeypatch):
    """A slow `show` that returns after the grace began before it, so one more must start after it."""
    clock = _Clock()
    calls = _timed(monkeypatch, executor, clock, {"show": [_MISSING, _MISSING, _MISSING]}, show_seconds=60)
    start = clock.now

    presence = executor._observe_submission(["show"], "site", None, start + 3600)

    assert presence == ("absent", None)
    assert [at - start for _, at, _ in calls] == [0, 80, 140]


def test_a_show_that_ends_past_the_deadline_leaves_the_submission_unknown(executor, monkeypatch):
    """A `show` can return after the deadline, so the wait before the next one must not be negative."""
    clock = _Clock()
    monkeypatch.setattr("siteops.executor.time.monotonic", clock.monotonic)

    def run(args, *, timeout, **kwargs):
        clock.now += timeout + 5
        return _MISSING

    monkeypatch.setattr(executor, "_run_az", run)

    presence = executor._observe_submission(["show"], "site", None, clock.now + 50)

    assert presence == ("unknown", None)


@pytest.mark.parametrize("stop", [None, threading.Event()], ids=["sleep", "event"])
def test_a_negative_wait_returns_at_once(stop):
    assert _wait_or_stop(-5, stop) is False


def test_no_room_for_a_show_after_the_grace_leaves_the_submission_unknown(executor, monkeypatch):
    clock = _Clock()
    calls = _timed(
        monkeypatch, executor, clock, {"create": [_RESET, ToolCallResult(True)], "show": [_MISSING, _MISSING]},
        show_seconds=60,
    )

    proceed, result = executor._submit_deployment(
        ["create"], "deployment", "step", "site", show_args=["show"], deadline=clock.now + 130.5,
    )

    assert [verb for verb, _, _ in calls] == ["create", "show", "show"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert "confirm whether it exists: its deadline passed first" in result.error


def test_a_retried_submission_is_capped_to_the_time_left(executor, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)
    calls = _timed(monkeypatch, executor, clock, {"create": [_RESET, ToolCallResult(True)], "show": [_MISSING]})
    deadline = clock.now + 100

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"], deadline=deadline)

    assert result == (True, None)
    assert [(verb, at, timeout) for verb, at, timeout in calls] == [
        ("create", deadline - 100, 100), ("show", deadline - 100, 60), ("create", deadline - 70, 70),
    ]


def test_a_submission_that_times_out_at_its_capped_limit_is_followed(executor, monkeypatch):
    clock = _Clock()
    calls = _timed(monkeypatch, executor, clock, {"create": [ToolCallResult(False, "", "Command timed out after 100s")]})

    result = executor._submit_deployment(
        ["create"], "deployment", "step", "site", show_args=["show"], deadline=clock.now + 100,
    )

    assert result == (True, None)
    assert [(verb, timeout) for verb, _, timeout in calls] == [("create", 100)]


def test_no_retry_starts_without_time_left(executor, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)
    calls = _timed(monkeypatch, executor, clock, {"create": [_RESET], "show": [_MISSING]})

    proceed, result = executor._submit_deployment(
        ["create"], "deployment", "step", "site", show_args=["show"], deadline=clock.now + 30.5,
    )

    assert [verb for verb, _, _ in calls] == ["create", "show"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.DEADLINE_EXCEEDED
    assert result.failure.category == "timeout"
    assert "may have reached Azure" in result.error and "not submitted again" in result.error
    assert "DeploymentNotFound" in result.error and "Connection reset" in result.error


@pytest.mark.parametrize("left", [0.5, 30])
def test_failure_detail_is_read_only_within_the_deadline(executor, monkeypatch, left):
    clock = _Clock()
    failed = ToolCallResult(True, json.dumps({"properties": {
        "provisioningState": "Failed", "error": {"code": "Conflict", "message": "shown failure"}}}))
    calls = _timed(monkeypatch, executor, clock, {"operations": [ToolCallResult(True, "[]")]})

    result = executor._poll_deployment(
        ["show"], ["operations"], "deployment", "step", "site", deadline=clock.now + left, observed=failed,
    )

    assert not result.success and "shown failure" in result.error
    assert calls == ([] if left < 1 else [("operations", clock.now, 30)])


def test_the_last_ambiguous_attempt_is_polled_rather_than_observed(executor, monkeypatch):
    verbs = _scripted(monkeypatch, executor, {"create": [_RESET, _RESET, _RESET], "show": [_MISSING, _MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    # Polling carries the last submission's report, in case the deployment never appears.
    assert result == (True, executor_module._FailedSubmissions(_RESET.stderr, ProviderFailure()))
    assert verbs == ["create", "show", "create", "show", "create"]


def test_a_refusal_of_a_submission_sent_again_stays_unknown(executor, monkeypatch):
    """A deployment Azure reported missing may still exist, so a later refusal cannot make the step definite."""
    refusal = "Subscription 'test' not found. Check the spelling and casing and try again."
    verbs = _scripted(
        monkeypatch, executor, {"create": [_RESET, ToolCallResult(False, "", refusal)], "show": [_MISSING]},
    )
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert verbs == ["create", "show", "create"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert result.error.startswith("Deployment 'deployment' may have reached Azure.")
    assert "The target subscription is not visible" in result.error
    assert "No deployment was started" not in result.error


@pytest.mark.parametrize(("evidence", "failure", "detail"), [
    (ServerResponse("AuthorizationFailed"), ProviderFailure("authorization-failed"), "Azure reported AuthorizationFailed."),
    (LocalDiagnostic("PARAMETERS_MISSING"), ProviderFailure("template-invalid"), "Template parameters have no value."),
    (LocalDiagnostic("TOOL_NOT_STARTED"), ProviderFailure("tool-unavailable"), "The submission sent again reported:"),
    (LocalDiagnostic("SUBSCRIPTION_MISSING"), ProviderFailure("subscription-not-visible"),
     "The target subscription is not visible"),
    (LocalDiagnostic("INVALID_ENDPOINT"), ProviderFailure(), "Run `az cloud show`"),
], ids=repr)
def test_a_definite_answer_to_a_submission_sent_again_is_unknown(executor, monkeypatch, evidence, failure, detail):
    verbs = _scripted(monkeypatch, executor, {"create": [_typed(TransportFailure()), _typed(evidence)],
                                              "show": [_absent()]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert verbs == ["create", "show", "create"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert result.failure == failure
    assert "may have reached Azure" in result.error and detail in result.error
    assert _CONFIRM in result.error
    assert "No deployment was started" not in result.error
    assert "before any resource changed" not in result.error


def test_a_subscription_refusal_in_a_traceback_names_azures_code(executor, monkeypatch):
    traceback = _recorded_stderr("row-109 ").replace(
        "azure.core.exceptions.HttpResponseError: (AuthorizationFailed)",
        "azure.core.exceptions.ResourceNotFoundError: (SubscriptionNotFound)",
    )
    assert "(SubscriptionNotFound)" in traceback
    verbs = _scripted(monkeypatch, executor, {"create": [ToolCallResult(False, "", traceback)], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site")

    assert verbs == ["create"]
    assert not proceed and result.unconfirmed is None
    assert result.failure == ProviderFailure("subscription-not-visible")
    assert "No deployment was started." in result.error
    assert f"Azure reported SubscriptionNotFound. Azure CLI reported: {traceback.strip()}" in result.error


@pytest.mark.parametrize("failure", [
    pytest.param(ToolCallResult(False, "", "ERROR: <html><body>502 Bad Gateway</body></html>\n"), id="html"),
    pytest.param(ToolCallResult(False, "", "ERROR: InvalidTemplateDeployment - The template failed validation.\n"),
                 id="validation-result-line"),
])
def test_an_unreadable_submission_error_asks_to_check_azure(executor, monkeypatch, failure):
    verbs = _scripted(monkeypatch, executor, {"create": [failure], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert verbs == ["create"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert result.error.startswith("Deployment 'deployment' may have reached Azure")
    assert _CONFIRM in result.error and result.error.endswith(failure.stderr)


# What `cmd.exe` printed, on Windows in English, for an `az.cmd` that was removed with its folder or alone.
_REMOVED_BATCH = "The system cannot find the path specified.\n"
_REMOVED_BATCH_FILE = (
    "'\"C:\\azure-cli\\wbin\\az.cmd\"' is not recognized as an internal or external command,\n"
    "operable program or batch file.\n"
)


@pytest.mark.parametrize(("failure", "cause"), [
    pytest.param(
        ToolCallResult(False, "", "Site Ops stopped Azure CLI and every process it started because it wrote "
                       "more than 64 MiB to stdout.", evidence=CallEnded(CallEndCause.OUTPUT_LIMIT)),
        "Deployment 'deployment' may have reached Azure: Site Ops stopped Azure CLI during its submission, "
        "before Azure CLI reported whether Azure accepted it.",
        id="output-limit",
    ),
    pytest.param(
        ToolCallResult(False, "", "Site Ops could not supervise Azure CLI, so it did not let it run.",
                       evidence=CallEnded(CallEndCause.SUPERVISION)),
        "Site Ops could not supervise Azure CLI through the submission of deployment 'deployment', so it "
        "reports the outcome as unknown.",
        id="supervision",
    ),
    # `cmd.exe` starts, so Site Ops reads only its words, which name no refusal Site Ops can rely on.
    pytest.param(
        ToolCallResult(False, "", _REMOVED_BATCH),
        "Deployment 'deployment' may have reached Azure: its submission failed, and Site Ops could not "
        "confirm that Azure refused it.",
        id="removed-az-cmd-folder",
    ),
    pytest.param(
        ToolCallResult(False, "", _REMOVED_BATCH_FILE),
        "Deployment 'deployment' may have reached Azure: its submission failed, and Site Ops could not "
        "confirm that Azure refused it.",
        id="removed-az-cmd",
    ),
])
def test_an_unconfirmed_submission_names_why_site_ops_could_not_confirm_it(executor, monkeypatch, failure, cause):
    verbs = _scripted(monkeypatch, executor, {"create": [failure], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert verbs == ["create"]
    assert not proceed and result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
    assert result.error == f"{cause} {_CONFIRM} The submission reported: {failure.stderr}"


def test_every_unconfirmed_deployment_result_is_built_with_the_check_before_deploying_again():
    """Only `_unconfirmed_deployment` builds a deployment result with an unconfirmed outcome, and it adds the check."""
    tree = ast.parse(Path(executor_module.__file__).read_text(encoding="utf-8"))
    enclosing = {}
    # `ast.walk` goes breadth first, so an inner function's name replaces its outer function's.
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            enclosing.update((id(node), function.name) for node in ast.walk(function))
    builders = {
        enclosing.get(id(node), "<module>") for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "DeploymentResult"
        and (len(node.args) > 6 or any(keyword.arg in {"unconfirmed", None} for keyword in node.keywords))
    }
    assert builders == {"_unconfirmed_deployment"}
    result = executor_module._unconfirmed_deployment(
        "step", "site", "deployment", UnconfirmedCompletion.OBSERVATION_LOST, "Cause.", "Reported.",
    )
    assert result.error == f"Cause. {_CONFIRM} Reported."
    assert result.unconfirmed is UnconfirmedCompletion.OBSERVATION_LOST


def test_a_definite_refusal_leads_with_azures_code(executor, monkeypatch):
    traceback = _recorded_stderr("row-109 ")
    verbs = _scripted(monkeypatch, executor, {"create": [ToolCallResult(False, "", traceback)], "show": []})

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site")

    assert verbs == ["create"]
    assert not proceed and result.unconfirmed is None
    assert result.error == f"Azure reported AuthorizationFailed. {traceback}"


def _scripted_deployment(monkeypatch, executor, responses):
    """Answer a whole deployment's `create` and `show` calls, whose verb is the argument after its scope."""
    verbs = []

    def run(args, **kwargs):
        verbs.append(args[2])
        return responses[args[2]].pop(0)

    monkeypatch.setattr(executor, "_run_az", run)
    monkeypatch.setattr("siteops.executor._wait_or_stop", lambda *args: False)
    return verbs


def test_submissions_that_all_fail_report_their_cause_when_the_deployment_never_appears(executor, monkeypatch):
    throttled = ToolCallResult(False, "", _recorded_stderr("row-112 "))
    verbs = _scripted_deployment(monkeypatch, executor, {
        "create": [throttled] * DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES,
        "show": [_MISSING] * (DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES + 1),
    })
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", -1)

    result = _deployment(executor, None)

    assert verbs == ["create", "show"] * DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES
    assert not result.success and result.unconfirmed is UnconfirmedCompletion.NEVER_VISIBLE
    assert result.error.startswith("Deployment 'deployment' may have reached Azure. Each of its "
                                   f"{DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES} submissions failed")
    assert "Check the deployment by name and its operations in Azure before you deploy again." in result.error
    assert "The last read: Azure reported DeploymentNotFound." in result.error
    assert result.error.endswith(f"The last submission reported: {throttled.stderr}")
    assert "deploy again" not in result.error.replace("Check the deployment by name and its operations in Azure before you deploy again.", "")
    assert result.failure == ProviderFailure()


def test_submissions_that_all_fail_give_the_last_read_when_the_group_is_missing(executor, monkeypatch):
    throttled = ToolCallResult(False, "", _recorded_stderr("row-112 "))
    group_missing = ToolCallResult(False, "", "ERROR: (ResourceGroupNotFound) Resource group 'rg' could not be found.\n")
    _scripted_deployment(monkeypatch, executor, {
        "create": [throttled] * DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES,
        "show": [_MISSING] * (DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES - 1) + [group_missing],
    })
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", -1)

    result = _deployment(executor, None)

    assert result.unconfirmed is UnconfirmedCompletion.NEVER_VISIBLE
    assert "The last read: Azure reported ResourceGroupNotFound." in result.error


def test_a_deployment_that_never_appears_after_an_accepted_submission_keeps_the_targeting_advice(executor, monkeypatch):
    verbs = _scripted_deployment(monkeypatch, executor, {"create": [ToolCallResult(True)], "show": [_MISSING]})
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", -1)

    result = _deployment(executor, None)

    assert verbs == ["create", "show"]
    assert result.unconfirmed is UnconfirmedCompletion.NEVER_VISIBLE
    # Targeting is a check to make, not the diagnosed cause.
    assert "Check the deployment by name and its operations in Azure before you deploy again." in result.error
    assert "check that the step's subscription and resource group are the ones you expect" in result.error


def test_a_submission_azure_cli_cannot_start_fails_definitely(executor, monkeypatch):
    def run_text(*args, **kwargs):
        raise process_supervision.ProcessStartError(24, "Too many open files")

    monkeypatch.setattr("siteops.executor.process_supervision.run_text", run_text)

    proceed, result = executor._submit_deployment(["create"], "deployment", "step", "site", show_args=["show"])

    assert not proceed and result.unconfirmed is None
    assert result.failure == ProviderFailure("tool-unavailable")
    assert result.error == "Failed to execute az command: [Errno 24] Too many open files"


def test_a_deployment_passes_its_show_arguments_to_the_submission(executor, monkeypatch):
    verbs = []

    def run(args, **kwargs):
        verbs.append(args[2])
        if args[2] == "create":
            return _RESET
        return ToolCallResult(False, "", "ERROR: (AuthorizationFailed) The client does not have authorization.")

    monkeypatch.setattr(executor, "_run_az", run)

    result = _deployment(executor, threading.Event())

    assert verbs == ["create", "show"]
    assert result.unconfirmed is UnconfirmedCompletion.SUBMIT_UNCLASSIFIED


@pytest.mark.parametrize("mode", [PlanExecutionMode.PREVIEW, "preview"])
@pytest.mark.parametrize("bound", ["live", "mock", "claims-dry-run"])
def test_a_preview_never_reaches_the_executor_it_is_given(tmp_path, executor, monkeypatch, bound, mode):
    """Whatever executor the orchestrator holds, a preview runs no command through it."""
    orchestrator = Orchestrator(tmp_path)
    if bound == "live":
        command = MagicMock(side_effect=AssertionError("No command in a preview"))
        monkeypatch.setattr(executor, "_run_az", command)
        monkeypatch.setattr(executor, "_run_kubectl", command)
        monkeypatch.setattr("siteops.executor.subprocess.run", command)
        monkeypatch.setattr("siteops.process_supervision.run_text", command)
        orchestrator.executor = executor
    else:
        orchestrator.executor = MagicMock(side_effect=AssertionError("No call in a preview"))
        if bound == "claims-dry-run":
            orchestrator.executor.dry_run = True

    result = orchestrator.execute_plan(_plan_result(step_count=2), mode=mode)

    assert result.status is RunStatus.SUCCEEDED
    if bound == "live":
        command.assert_not_called()
    else:
        assert [call[0] for call in orchestrator.executor.method_calls] == []


def test_two_runs_in_the_same_second_name_their_deployments_apart(tmp_path, monkeypatch):
    """A run follows deployments by name, so another run's deployment must never share it."""

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 4, 12, 0, 0, tzinfo=tz)

    run_ids = ["0a1b2c3d-0000-4000-8000-000000000001", "9f8e7d6c-0000-4000-8000-000000000002"]
    monkeypatch.setattr("siteops.orchestrator.datetime", Frozen)
    monkeypatch.setattr("siteops.orchestrator._new_run_id", lambda: run_ids[len(names)])
    names = []

    def deploy(**kwargs):
        names.append(kwargs["deployment_name"])
        return DeploymentResult(True, kwargs["step_name"], kwargs["site_name"], kwargs["deployment_name"])

    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = MagicMock()
    orchestrator.executor.deploy_resource_group.side_effect = deploy

    first = orchestrator.execute_plan(_plan_result(step_count=1))
    second = orchestrator.execute_plan(_plan_result(step_count=1))

    assert names[0].endswith("-20261204120000-0a1b2c3d") and names[1].endswith("-20261204120000-9f8e7d6c")
    assert names[0].rsplit("-", 2)[0] == names[1].rsplit("-", 2)[0]
    assert [first.run_id, second.run_id] == run_ids


def test_one_operation_submits_and_observes_one_deployment_name(executor, monkeypatch):
    names = []
    answers = {"create": [_RESET, ToolCallResult(True)], "show": [_MISSING, ToolCallResult(True, json.dumps({"properties": {"provisioningState": "Succeeded"}}))]}

    def run(args, **kwargs):
        names.append(args[args.index("--name") + 1])
        return answers[args[2]].pop(0)

    monkeypatch.setattr(executor, "_run_az", run)
    monkeypatch.setattr("siteops.executor.DEPLOYMENT_NOTFOUND_GRACE_SECONDS", 0)

    result = _deployment(executor, threading.Event())

    assert result.success
    assert names == ["deployment"] * 4


def test_a_dry_run_orchestrator_previews_without_a_mode(tmp_path):
    orchestrator = Orchestrator(tmp_path, dry_run=True)
    orchestrator.executor = MagicMock(side_effect=AssertionError("No call in a preview"))

    result = orchestrator.execute_plan(_plan_result(step_count=2))

    assert result.status is RunStatus.SUCCEEDED
    assert orchestrator.executor.method_calls == []


@pytest.mark.parametrize("mode", [PlanExecutionMode.APPLY, "apply"])
def test_a_dry_run_orchestrator_refuses_an_explicit_apply(tmp_path, mode):
    orchestrator = Orchestrator(tmp_path, dry_run=True)
    orchestrator.executor = MagicMock(side_effect=AssertionError("No call when refused"))

    with pytest.raises(ValueError, match="cannot apply a plan"):
        orchestrator.execute_plan(_plan_result(step_count=1), mode=mode)
    assert orchestrator.executor.method_calls == []


@pytest.mark.parametrize("mode", ["Preview", "dry-run", 1])
def test_an_unknown_execution_mode_is_refused_before_any_operation(tmp_path, executor, monkeypatch, mode):
    orchestrator = Orchestrator(tmp_path)
    monkeypatch.setattr(executor, "_run_az", MagicMock(side_effect=AssertionError("No provider call")))
    orchestrator.executor = executor

    with pytest.raises(ValueError, match="Execution mode must be 'apply' or 'preview'"):
        orchestrator.execute_plan(_plan_result(step_count=1), mode=mode)


@pytest.mark.parametrize(
    ("message", "unconfirmed"),
    [
        (_envelope("AuthorizationFailed", "The client does not have authorization."), None),
        (_envelope("InvalidTemplate", "Deployment template validation failed."), None),
        (_envelope("ResourceGroupNotFound", "Resource group 'rg' could not be found."), None),
        ("unrecognized client failure", UnconfirmedCompletion.STOPPED_OBSERVING),
        (_envelope("ServiceUnavailable", "The service is unavailable."), UnconfirmedCompletion.STOPPED_OBSERVING),
        (
            ENGINE_TIMEOUT_SENTINEL.format(
                timeout=DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS,
            ),
            UnconfirmedCompletion.STOPPED_OBSERVING,
        ),
    ],
)
def test_submit_response_survives_a_simultaneous_stop(
    executor, monkeypatch, message, unconfirmed,
):
    stop = threading.Event()

    def submit(*args, **kwargs):
        stop.set()
        return ToolCallResult(False, "", message)

    call = MagicMock(side_effect=submit)
    monkeypatch.setattr(executor, "_run_az", call)
    proceed, result = executor._submit_deployment(
        [], "deployment", "step", "site", stop,
    )

    assert not proceed
    assert not result.success
    assert not result.stopped_before_start
    assert result.unconfirmed is unconfirmed
    if unconfirmed is None:
        assert result.error.startswith("Azure reported ") and result.error.endswith(message)
    else:
        assert _CONFIRM in result.error
    call.assert_called_once()


@pytest.mark.parametrize("stop_at", ["deploy_resource_group", "_submit_deployment"])
def test_stop_before_provider_call_records_only_cancellation(
    executor, monkeypatch, tmp_path, stop_at,
):
    stop = threading.Event()
    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = executor
    original = getattr(executor, stop_at)

    def stop_before_call(*args, **kwargs):
        stop.set()
        return original(*args, **kwargs)

    command = MagicMock(side_effect=AssertionError("No provider call after stopping"))
    monkeypatch.setattr(executor, stop_at, stop_before_call)
    monkeypatch.setattr(executor, "_run_az", command)

    result = orchestrator.execute_plan(_plan_result(step_count=2), stop_requested=stop)

    assert result.status is RunStatus.CANCELLED
    assert result.interrupted
    assert result.exit_code == 130
    for operation in result.sites[0].operations:
        assert operation.status is OperationStatus.CANCELLED
        assert operation.reason.code is OutcomeReasonCode.CANCELLED_BEFORE_START
        assert "failed" not in operation.reason.local_message()
        assert "earlier submission" not in operation.reason.local_message()
    command.assert_not_called()


def test_stop_before_submission_allocates_nothing(executor, monkeypatch):
    stop = threading.Event()
    stop.set()
    call = MagicMock(side_effect=AssertionError("Must not submit"))
    monkeypatch.setattr(executor, "_run_az", call)

    result = _deployment(executor, stop, parameters={"secret": "synthetic"})

    assert result.stopped_before_start
    assert result.unconfirmed is None
    assert executor._scratch_dir is None
    call.assert_not_called()


def test_stopping_after_submit_retains_uncertain_completion(executor, monkeypatch):
    stop = threading.Event()

    def submit(*args, **kwargs):
        stop.set()
        return ToolCallResult(True, "", "")

    call = MagicMock(side_effect=submit)
    monkeypatch.setattr(executor, "_run_az", call)

    result = _deployment(executor, stop, parameters={"value": "synthetic"})

    assert not result.success
    assert result.unconfirmed is UnconfirmedCompletion.STOPPED_OBSERVING
    assert _CONFIRM in result.error
    assert not result.stopped_before_start
    assert list(executor.tmp_dir.iterdir()) == []
    assert call.call_count == 1


def test_stop_wakes_submit_backoff_without_another_attempt(executor, monkeypatch):
    stop = threading.Event()
    call = MagicMock(side_effect=[
        ToolCallResult(False, "", _envelope("ServiceUnavailable", "The service is unavailable.")), _MISSING,
    ])
    monkeypatch.setattr(executor, "_run_az", call)

    def wait(seconds):
        stop.set()
        return True

    monkeypatch.setattr(stop, "wait", wait)
    proceed, result = executor._submit_deployment(
        [], "deployment", "step", "site", stop, show_args=["show"],
    )

    assert not proceed
    assert result.unconfirmed is UnconfirmedCompletion.STOPPED_OBSERVING
    assert _CONFIRM in result.error
    assert call.call_count == 2


@pytest.mark.parametrize("state", [WaitState.PENDING, WaitState.SATISFIED])
def test_stop_after_wait_observation_preserves_known_success(
    executor, monkeypatch, state,
):
    stop = threading.Event()

    def observe(*args):
        stop.set()
        return ConditionObservation(state, "ready" if state is WaitState.SATISFIED else "waiting")

    monkeypatch.setattr(executor, "_evaluate_condition", observe)
    result = executor.wait_for_condition(
        ArmTagCondition(
            type="arm-tag", resource_id="/resource", tag_key="state", expected_value="ready",
        ),
        5, 30, "subscription", "wait", "site", stop_requested=stop,
    )

    assert result.success is (state is WaitState.SATISFIED)
    assert result.unconfirmed is (
        None if state is WaitState.SATISFIED else UnconfirmedCompletion.STOPPED_OBSERVING
    )


def test_cancelled_proxy_probe_never_starts_a_call(executor):
    process = MagicMock()
    stop = threading.Event()
    stop.set()

    assert not _probe_arc_proxy_ready(process, 47021, stop_requested=stop)
    process.poll.assert_not_called()
    assert _wait_or_stop(3600, stop)


def test_failed_kubectl_apply_does_not_claim_no_changes(executor, monkeypatch):
    monkeypatch.setattr(executor, "_arc_proxy", lambda *a, **k: nullcontext(ProxySession("fake-config")))
    monkeypatch.setattr(executor, "_run_kubectl", lambda *a, **k: ToolCallResult(False, "", "connection lost"))

    result = executor.kubectl_apply(
        "cluster", "rg", "subscription", ["https://example.invalid/manifest"],
        "apply", "site",
    )

    assert not result.success
    assert result.unconfirmed is UnconfirmedCompletion.APPLY_INCOMPLETE


def test_real_executor_stop_is_recorded_by_typed_core(executor, monkeypatch, tmp_path):
    stop = threading.Event()
    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = executor
    plan = _plan_result(step_count=2)

    def command(args, **kwargs):
        if "create" in args:
            stop.set()
            return ToolCallResult(True, "", "")
        raise AssertionError("No new observations after stopping")

    monkeypatch.setattr(executor, "_run_az", command)
    result = orchestrator.execute_plan(plan, stop_requested=stop)

    assert result.interrupted
    assert result.exit_code == 130
    assert result.status is RunStatus.UNKNOWN
    first, second = result.sites[0].operations
    assert first.status is OperationStatus.UNKNOWN
    assert first.deployment_name
    assert second.status is OperationStatus.NOT_RUN
    assert executor._scratch_dir is None


@pytest.mark.parametrize("result_type", [DeploymentResult, KubectlResult, WaitResult])
@pytest.mark.parametrize(
    "flags",
    [
        {"success": True, "unconfirmed": UnconfirmedCompletion.OBSERVATION_LOST},
        {"success": True, "stopped_before_start": True},
        {"success": False, "stopped_before_start": True,
         "unconfirmed": UnconfirmedCompletion.OBSERVATION_LOST},
    ],
)
def test_provider_completion_cannot_contradict_itself(result_type, flags):
    keywords = {"step_name": "step", "site_name": "site", **flags}
    if result_type is DeploymentResult:
        keywords["deployment_name"] = "deployment"
    with pytest.raises(ValueError):
        result_type(**keywords)


@pytest.mark.parametrize("message", ["synthetic internal defect", "", " \t\n"])
def test_unexpected_later_failure_keeps_prior_success(
    executor, monkeypatch, tmp_path, message,
):
    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = executor
    plan = _plan_result(step_count=3)
    calls = 0

    def deploy(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError(message)
        return DeploymentResult(
            True, kwargs["step_name"], kwargs["site_name"], kwargs["deployment_name"],
            outputs={"value": {"type": "String", "value": "retained"}},
        )

    monkeypatch.setattr(executor, "deploy_resource_group", deploy)
    result = orchestrator.execute_plan(plan)

    assert result.exit_code == 1
    assert [op.status for op in result.sites[0].operations] == [
        OperationStatus.SUCCEEDED, OperationStatus.UNKNOWN, OperationStatus.NOT_RUN,
    ]
    assert result.sites[0].operations[0].copy_outputs()["value"]["value"] == "retained"
    assert result.sites[0].operations[1].reason.private_detail == (
        message if message.strip() else "RuntimeError"
    )
    assert calls == 2


def test_parallel_stop_joins_provider_workers_before_cleanup(
    executor, monkeypatch, tmp_path,
):
    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = executor
    plan = _plan_result(step_count=1, target_count=3, parallel_sites=2)
    stop = threading.Event()
    rendezvous = threading.Barrier(2)
    lock = threading.Lock()
    active = 0
    close = executor.close
    closed = []

    def command(args, **kwargs):
        nonlocal active
        if "create" in args:
            return ToolCallResult(True, "", "")
        with lock:
            active += 1
        try:
            rendezvous.wait(timeout=5)
            stop.set()
            return ToolCallResult(True, '{"properties":{"provisioningState":"Running"}}', "")
        finally:
            with lock:
                active -= 1

    def safe_close():
        assert active == 0
        closed.append(True)
        close()

    monkeypatch.setattr(executor, "_run_az", command)
    monkeypatch.setattr(executor, "close", safe_close)
    result = orchestrator.execute_plan(plan, stop_requested=stop)

    assert result.interrupted
    assert result.exit_code == 130
    assert [site.target for site in result.sites] == ["site-0", "site-1", "site-2"]
    assert [site.operations[0].status for site in result.sites] == [
        OperationStatus.UNKNOWN, OperationStatus.UNKNOWN, OperationStatus.CANCELLED,
    ]
    assert closed == [True]


def test_a_second_interrupt_while_joining_still_waits_for_live_workers(
    executor, monkeypatch, tmp_path,
):
    """Without the CLI handler, a second Ctrl+C raises while the run joins its workers.

    The join resumes, so scratch is released only after every worker returns,
    and each accepted deployment keeps its unknown outcome.
    """
    orchestrator = Orchestrator(tmp_path)
    orchestrator.executor = executor
    stop, resumed = threading.Event(), threading.Event()
    polling = threading.Barrier(2, action=stop.set, timeout=30)
    interrupts, returned, close = [], [], executor.close

    class InterruptedJoin(ThreadPoolExecutor):
        def shutdown(self, *args, **kwargs):
            if not interrupts:
                interrupts.append(True)
                raise KeyboardInterrupt
            resumed.set()
            return super().shutdown(*args, **kwargs)

    def command(args, **kwargs):
        if "create" in args:
            return ToolCallResult(True, "", "")
        polling.wait()
        resumed.wait(timeout=10)
        returned.append(True)
        return ToolCallResult(True, '{"properties":{"provisioningState":"Running"}}', "")

    def safe_close():
        assert len(returned) == 2, "scratch was released while a provider call was running"
        close()

    monkeypatch.setattr(executor, "_run_az", command)
    monkeypatch.setattr(executor, "close", safe_close)
    monkeypatch.setattr("siteops.orchestrator.ThreadPoolExecutor", InterruptedJoin)
    result = orchestrator.execute_plan(
        _plan_result(step_count=1, target_count=2, parallel_sites=2), stop_requested=stop,
    )

    assert interrupts == [True] and result.exit_code == 130
    assert [site.operations[0].status for site in result.sites] == [
        OperationStatus.UNKNOWN, OperationStatus.UNKNOWN,
    ]
    assert all(site.operations[0].deployment_name for site in result.sites)
