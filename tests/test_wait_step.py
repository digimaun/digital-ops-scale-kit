# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Unit tests for the `type: wait` step.

Covers parsing, polling, dry-run behavior, scope compatibility, manifest
validation, and plain-plan rendering.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from siteops import azure_cli_errors, process_supervision
from siteops.arm_failures import (
    SERVER_ERROR_CODES,
    THROTTLING_CODES,
    CallEndCause,
    CallEnded,
    FailureClass,
    LocalDiagnostic,
    Opaque,
    ServerResponse,
    TransportFailure,
    failure_class,
)
from siteops.azure_cli_errors import Command
from siteops.diagnostics import ProviderFailure
from siteops.executor import (
    DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS,
    WAIT_MAX_CONSECUTIVE_ERRORS,
    AzCliExecutor,
    ToolCallResult,
    UnconfirmedCompletion,
    WaitResult,
    WaitState,
)
from siteops.models import (
    ArmTagCondition,
    Site,
    WaitStep,
    _parse_inline_step,
)
from siteops.orchestrator import Orchestrator
from tests.azure_cli_stderr import ROWS

ARC_ID = "/subscriptions/s/resourceGroups/r/providers/Microsoft.HybridCompute/machines/m"


def _wait_step_data(**overrides):
    """Build a minimal valid `type: wait` step dict, with overrides."""
    data = {
        "name": "wait-bootstrap",
        "type": "wait",
        "condition": {
            "type": "arm-tag",
            "resourceId": ARC_ID,
            "tagKey": "siteops.bootstrap.state",
            "expectedValue": "succeeded",
            "failurePattern": "failed-*",
        },
        "timeoutMinutes": 45,
        "pollIntervalSeconds": 30,
    }
    data.update(overrides)
    return data


def _condition(**overrides) -> ArmTagCondition:
    params = {
        "type": "arm-tag",
        "resource_id": ARC_ID,
        "tag_key": "siteops.bootstrap.state",
        "expected_value": "succeeded",
        "failure_pattern": "failed-*",
    }
    params.update(overrides)
    return ArmTagCondition(**params)


def _tags_json(value):
    """Mocked `az resource show --query tags` stdout for one tag."""
    import json

    return json.dumps({"siteops.bootstrap.state": value})


# ---------------------------------------------------------------------------
# Model: parse + validation
# ---------------------------------------------------------------------------


class TestWaitStepParse:
    """Parsing a `type: wait` step into a WaitStep."""

    def test_parse_happy_path(self):
        step = _parse_inline_step(_wait_step_data(), Path("m.yaml"), 0)
        assert isinstance(step, WaitStep)
        assert step.timeout_minutes == 45
        assert step.poll_interval_seconds == 30
        assert step.condition.type == "arm-tag"
        assert step.condition.resource_id == ARC_ID
        assert step.condition.expected_value == "succeeded"
        assert step.condition.failure_pattern == "failed-*"

    def test_parse_defaults(self):
        data = _wait_step_data()
        del data["timeoutMinutes"]
        del data["pollIntervalSeconds"]
        del data["condition"]["failurePattern"]
        step = _parse_inline_step(data, Path("m.yaml"), 0)
        assert step.timeout_minutes == 30
        assert step.poll_interval_seconds == 30
        assert step.condition.failure_pattern is None

    def test_parse_coerces_expected_value_to_str(self):
        data = _wait_step_data()
        data["condition"]["expectedValue"] = True  # YAML bool
        data["condition"]["failurePattern"] = None
        step = _parse_inline_step(data, Path("m.yaml"), 0)
        assert step.condition.expected_value == "True"

    def test_missing_condition_errors(self):
        data = _wait_step_data()
        del data["condition"]
        with pytest.raises(ValueError, match="requires a 'condition' mapping"):
            _parse_inline_step(data, Path("m.yaml"), 0)

    def test_condition_not_mapping_errors(self):
        data = _wait_step_data()
        data["condition"] = "arm-tag"
        with pytest.raises(ValueError, match="requires a 'condition' mapping"):
            _parse_inline_step(data, Path("m.yaml"), 0)

    def test_missing_condition_type_errors(self):
        data = _wait_step_data()
        del data["condition"]["type"]
        with pytest.raises(ValueError, match="condition requires a 'type' field"):
            _parse_inline_step(data, Path("m.yaml"), 0)

    def test_unknown_condition_type_errors(self):
        data = _wait_step_data()
        data["condition"]["type"] = "bogus"
        with pytest.raises(ValueError, match="unknown condition type 'bogus'"):
            _parse_inline_step(data, Path("m.yaml"), 0)

    @pytest.mark.parametrize("missing", ["resourceId", "tagKey", "expectedValue"])
    def test_missing_required_condition_field_errors(self, missing):
        data = _wait_step_data()
        del data["condition"][missing]
        with pytest.raises(ValueError, match=f"missing '{missing}'"):
            _parse_inline_step(data, Path("m.yaml"), 0)

    def test_non_integer_timer_errors(self):
        data = _wait_step_data(timeoutMinutes="not-a-number")
        with pytest.raises(ValueError, match="must be an integer"):
            _parse_inline_step(data, Path("m.yaml"), 0)


class TestArmTagConditionValidation:
    """ArmTagCondition post-init validation."""

    @pytest.mark.parametrize("field", ["resource_id", "tag_key", "expected_value"])
    def test_empty_field_rejected(self, field):
        with pytest.raises(ValueError, match="non-empty"):
            _condition(**{field: "  "})

    def test_expected_value_matching_failure_glob_rejected(self):
        with pytest.raises(ValueError, match="also matches failurePattern"):
            _condition(expected_value="succeeded", failure_pattern="succ*")

    def test_no_failure_pattern_is_valid(self):
        cond = _condition(failure_pattern=None)
        assert cond.failure_pattern is None


class TestWaitStepValidation:
    """WaitStep post-init validation of timers and `when`."""

    def test_zero_timeout_rejected(self):
        with pytest.raises(ValueError, match="timeoutMinutes must be positive"):
            WaitStep(name="w", condition=_condition(), timeout_minutes=0)

    def test_negative_poll_rejected(self):
        with pytest.raises(ValueError, match="pollIntervalSeconds must be positive"):
            WaitStep(name="w", condition=_condition(), poll_interval_seconds=-1)

    def test_poll_greater_than_timeout_rejected(self):
        with pytest.raises(ValueError, match="exceeds timeoutMinutes"):
            WaitStep(name="w", condition=_condition(), timeout_minutes=1, poll_interval_seconds=120)

    def test_invalid_when_rejected(self):
        with pytest.raises(ValueError, match="Invalid 'when' condition syntax"):
            WaitStep(name="w", condition=_condition(), when="not a template")

    def test_valid_when_accepted(self):
        step = WaitStep(
            name="w",
            condition=_condition(),
            when="{{ site.labels.environment == 'prod' }}",
        )
        assert step.when is not None


# ---------------------------------------------------------------------------
# Executor: error classification
# ---------------------------------------------------------------------------

TRANSIENT, UNKNOWN, NOT_FOUND = FailureClass.TRANSIENT, FailureClass.UNKNOWN, FailureClass.NOT_FOUND
PERMANENT, SUBSCRIPTION = FailureClass.PERMANENT, FailureClass.SUBSCRIPTION


class TestClassifyAzError:
    """A wait step's poll, `az resource show`, read in its Azure SDK client's forms."""

    @pytest.mark.parametrize(
        "stderr,expected",
        [
            ("ERROR: (ResourceNotFound) The Resource was not found", NOT_FOUND),
            ("ERROR: status code: 404 Not Found", NOT_FOUND),
            ("ERROR: (AuthorizationFailed) The client does not have authorization.", PERMANENT),
            ("ERROR: status code: 403 Forbidden", PERMANENT),
            ("Please run 'az login' to setup account", PERMANENT),
            ("ERROR: (SubscriptionNotFound) The subscription 'x' could not be found.", SUBSCRIPTION),
            # Azure CLI refuses a subscription its account cannot see before
            # sending anything, so the failure is definite.
            (
                "ERROR: Subscription '00000000-0000-0000-0000-000000000001' not "
                "found. Check the spelling and casing and try again.",
                SUBSCRIPTION,
            ),
            (
                "ERROR: Subscription '00000000-0000-0000-0000-000000000001' not "
                "found. Profile has tenant-level account only.",
                SUBSCRIPTION,
            ),
            ("ERROR: status code: 429 TooManyRequests", TRANSIENT),
            ("ERROR: status code: 503 ServiceUnavailable", TRANSIENT),
            # ARM codes for a temporary server fault, a 408 or 5xx response, or throttling.
            ("ERROR: (InternalServerError) Encountered internal server error.", TRANSIENT),
            ("ERROR: (BadGateway) The gateway received an invalid response.", TRANSIENT),
            ("ERROR: (GatewayTimeout) The gateway did not receive a response in time.", TRANSIENT),
            ("Code: RequestTimeout\nMessage: The request was not completed in time.", TRANSIENT),
            ("ERROR: (SubscriptionRequestsThrottled) Please try again after '6' seconds.", TRANSIENT),
            # AKS's resource provider names a throttled request `Throttled`.
            ("ERROR: (Throttled) Please try again after '6' seconds.", TRANSIENT),
            # A code counts only where it leads the first error record, never in details or on a later line.
            ("ERROR: (OperationNotAllowed) Too many requests.\n\t(TooManyRequests) Retry later.", UNKNOWN),
            ("ERROR: Deployment failed.\nCode: Throttled\nMessage: Retry later.", UNKNOWN),
            # `az resource show` frames every response, so a JSON error object is not one of its forms.
            ('ERROR: {"error": {"code": "Throttled", "message": "Retry later."}}', UNKNOWN),
            # A message's own words are not a code, whatever the code that leads it.
            ("ERROR: (Conflict) Another operation on the resource was throttled.", UNKNOWN),
            ("ERROR: (InvalidParameter) The value 'ServiceUnavailable' is not allowed.", UNKNOWN),
            ("Code: Conflict\nMessage: Requests were Throttled.", UNKNOWN),
            ("ServiceUnavailable", UNKNOWN),
            # The same words inside an identifier are not those codes.
            ("ERROR: (InvalidParameter) 'retryOnInternalServerErrorCount' is not valid.", UNKNOWN),
            ("ERROR: (InvalidParameter) 'isThrottledByDefault' is not valid.", UNKNOWN),
            ("ERROR: (InvalidParameter) 'maxBadGatewayRetries' is not valid.", UNKNOWN),
            ("ERROR: (InvalidParameter) 'backendGatewayTimeoutSeconds' is not valid.", UNKNOWN),
            ("ERROR: (InvalidParameter) 'http_RequestTimeout_ms' is not valid.", UNKNOWN),
            # A connection's failure counts only as Azure CLI's own report of it.
            ("ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))", TRANSIENT),
            ("connection reset by peer", UNKNOWN),
            ("some unrecognized failure", UNKNOWN),
            ("", UNKNOWN),
            # Words that only look like Azure CLI's forms are opaque: a code without its parentheses,
            # Site Ops' own timeout as text, and validation's result line, which `az resource show` never prints.
            ("AuthorizationFailed: does not have authorization", UNKNOWN),
            ("SubscriptionNotFound: subscription was not recognized", UNKNOWN),
            ("ERROR: AuthorizationFailed: the client could not be found in tenant", UNKNOWN),
            ("Command timed out after 60s", UNKNOWN),
            ("ERROR: InvalidTemplate - parameter 'timeouts' is not valid", UNKNOWN),
            ("The Resource 'x' under resource group 'y' was not found.", UNKNOWN),
            (
                "AADSTS700016: Application with identifier 'x' was not found in "
                "the directory 'y'",
                PERMANENT,
            ),
            (
                "ERROR: status code: 503 ServiceUnavailable. Resource was not found",
                TRANSIENT,
            ),
        ],
    )
    def test_classification(self, stderr, expected):
        assert failure_class(azure_cli_errors.parse(stderr, command=Command.SDK)) is expected

    @pytest.mark.parametrize(
        "command,form",
        [
            (Command.SDK, "ERROR: ({code}) Synthetic message."),
            (Command.DEPLOYMENT, 'ERROR: {{"error": {{"code": "{code}", "message": "Synthetic message."}}}}'),
        ],
    )
    @pytest.mark.parametrize("code", [*THROTTLING_CODES, *SERVER_ERROR_CODES])
    def test_every_code_a_read_reports_as_throttling_or_a_server_fault_is_transient(self, code, command, form):
        assert failure_class(azure_cli_errors.parse(form.format(code=code), command=command)) is TRANSIENT


# ---------------------------------------------------------------------------
# Executor: single observation (_evaluate_arm_tag)
# ---------------------------------------------------------------------------


_READS_TRANSIENT = "ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))\n"
_READS_NOT_FOUND = "ERROR: (ResourceNotFound) The Resource was not found.\n"
_SDK_ROWS = [row for row in ROWS if row.values[1] is Command.SDK]

# What `az resource show` prints for a read Azure refused.
_DENIED = (
    "ERROR: (AuthorizationFailed) The client does not have authorization.\nCode: AuthorizationFailed\n"
    "Message: The client does not have authorization.\n"
)


class TestEvaluateArmTag:
    def _executor(self, tmp_workspace):
        return AzCliExecutor(workspace=tmp_workspace, dry_run=False)

    # Python converts no integer of more than 4,300 digits, so `json.loads` raises a plain ValueError, and a
    # deep enough array makes it raise a RecursionError.
    @pytest.mark.parametrize("stdout", [
        "{not json", '{"phase": ' + "1" * 5000 + "}", '{"phase": ' + "[" * 100000 + "]" * 100000 + "}",
    ], ids=["malformed", "long-integer", "deep-nesting"])
    def test_tags_that_cannot_be_read_keep_polling(self, tmp_workspace, stdout):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, stdout, "")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
        assert call.state == WaitState.PENDING and call.error.startswith("could not parse tags JSON")

    # Stderr that `az resource show`'s forms read the other way, so a rule that read it fails these tests.
    @pytest.mark.parametrize(("evidence", "stderr", "state", "error"), [
        (ServerResponse("ResourceNotFound"), _READS_TRANSIENT, WaitState.FAILED, "resource not found: "),
        (ServerResponse(reason="Not Found"), _READS_TRANSIENT, WaitState.FAILED, "resource not found: "),
        (ServerResponse("SubscriptionNotFound"), _READS_TRANSIENT, WaitState.FAILED,
         "The target subscription is not visible"),
        (LocalDiagnostic("SUBSCRIPTION_MISSING"), _READS_TRANSIENT, WaitState.FAILED,
         "The target subscription is not visible"),
        (ServerResponse("AuthorizationFailed"), _READS_TRANSIENT, WaitState.FAILED, "permanent error polling tags: "),
        (LocalDiagnostic("TOOL_MISSING"), _READS_TRANSIENT, WaitState.FAILED, "permanent error polling tags: "),
        (LocalDiagnostic("INVALID_ENDPOINT"), _READS_TRANSIENT, WaitState.FAILED,
         "Azure CLI refused to send the request, because the active cloud's Resource Manager endpoint"),
        # A process that never started can start on the next poll, which the consecutive error limit bounds.
        (LocalDiagnostic("TOOL_NOT_STARTED"), _READS_NOT_FOUND, WaitState.PENDING, "ERROR: (ResourceNotFound)"),
        (ServerResponse("TooManyRequests"), _READS_NOT_FOUND, WaitState.PENDING, "ERROR: (ResourceNotFound)"),
        (TransportFailure(), _READS_NOT_FOUND, WaitState.PENDING, "ERROR: (ResourceNotFound)"),
        (Opaque(), _READS_NOT_FOUND, WaitState.PENDING, "ERROR: (ResourceNotFound)"),
        (CallEnded(CallEndCause.TIMEOUT), _READS_NOT_FOUND, WaitState.PENDING, "ERROR: (ResourceNotFound)"),
    ], ids=repr)
    def test_a_failed_read_is_decided_by_its_evidence_alone(self, tmp_workspace, evidence, stderr, state, error):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", stderr, evidence=evidence)):
            call = ex._evaluate_arm_tag(_condition(), "sub")
        assert call.state == state and call.error.startswith(error)

    # Azure answered, so the message names its code. Azure CLI's own refusal has none to name.
    @pytest.mark.parametrize(("evidence", "named"), [
        (ServerResponse("SubscriptionNotFound"), True), (LocalDiagnostic("SUBSCRIPTION_MISSING"), False),
    ], ids=repr)
    def test_a_subscription_refusal_names_azures_code_when_azure_answered(self, tmp_workspace, evidence, named):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", _READS_TRANSIENT, evidence=evidence)):
            call = ex._evaluate_arm_tag(_condition(), "sub")
        assert call.state == WaitState.FAILED
        assert ("Azure reported SubscriptionNotFound." in call.error) is named

    @pytest.mark.parametrize(("stderr", "command", "read", "resend"), _SDK_ROWS)
    def test_a_failed_read_acts_on_each_form_of_a_show_by_its_class(self, tmp_workspace, stderr, command, read,
                                                                    resend):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", stderr.decode())):
            call = ex._evaluate_arm_tag(_condition(), "sub")
        # A wait fails fast only on these. A request never sent can start on the next poll.
        fails = failure_class(azure_cli_errors.parse(stderr.decode(), command=command)) in {
            FailureClass.NOT_FOUND, FailureClass.SUBSCRIPTION, FailureClass.PERMANENT,
        }
        assert call.state == (WaitState.FAILED if fails else WaitState.PENDING)

    # A process the system did not start, such as one out of file handles or a bound executable that an upgrade
    # replaced, can start on the next poll.
    @pytest.mark.parametrize(("errno", "reason"), [(24, "Too many open files"), (2, "No such file or directory")])
    def test_a_wait_azure_cli_cannot_start_keeps_polling_to_the_error_limit(self, tmp_workspace, monkeypatch, errno,
                                                                            reason):
        monkeypatch.setenv("SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS", "2")
        ex = self._executor(tmp_workspace)
        ex._az_path = "private-az"
        started = []

        def run_text(*args, **kwargs):
            started.append(args[0])
            raise process_supervision.ProcessStartError(errno, reason)

        monkeypatch.setattr("siteops.executor.process_supervision.run_text", run_text)
        with patch("siteops.executor.time.sleep"):
            result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is False and len(started) == 2
        assert result.unconfirmed is UnconfirmedCompletion.OBSERVATION_LOST
        assert result.failure == ProviderFailure("tool-unavailable")
        assert "2 consecutive polling errors" in result.error
        assert f"Failed to execute az command: [Errno {errno}] {reason}" in result.error

    def test_a_wait_starts_no_poll_once_its_time_is_up(self, tmp_workspace, monkeypatch):
        clock = [1000.0]
        ex = self._executor(tmp_workspace)
        ex._az_path = "private-az"
        polls = []

        def run_text(*args, **kwargs):
            polls.append((clock[0], kwargs["timeout"]))
            if len(polls) == 1:
                raise process_supervision.ProcessStartError(24, "Too many open files")
            return subprocess.CompletedProcess(args[0], 0, _tags_json("succeeded"), "")

        monkeypatch.setattr("siteops.executor.process_supervision.run_text", run_text)
        monkeypatch.setattr("siteops.executor.time.monotonic", lambda: clock[0])
        monkeypatch.setattr("siteops.executor._wait_or_stop", lambda seconds, stop: clock.__setitem__(0, clock[0] + seconds))

        result = ex.wait_for_condition(_condition(), 1, 60, "sub", "step", "site")

        assert polls == [(1000.0, DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS)]
        assert result.success is False and "timed out after 1m" in result.error
        assert result.failure == ProviderFailure("timeout")

    def test_each_wait_poll_is_capped_to_the_time_left(self, tmp_workspace, monkeypatch):
        clock = [1000.0]
        ex = self._executor(tmp_workspace)
        ex._az_path = "private-az"
        timeouts = []

        def run_text(*args, **kwargs):
            timeouts.append(kwargs["timeout"])
            return subprocess.CompletedProcess(args[0], 0, _tags_json("running"), "")

        monkeypatch.setattr("siteops.executor.process_supervision.run_text", run_text)
        monkeypatch.setattr("siteops.executor.time.monotonic", lambda: clock[0])
        monkeypatch.setattr("siteops.executor._wait_or_stop", lambda seconds, stop: clock.__setitem__(0, clock[0] + seconds))

        result = ex.wait_for_condition(_condition(), 1, 45, "sub", "step", "site")

        assert timeouts == [DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS, 15]
        assert result.success is False and "timed out after 1m" in result.error

    # Each poll takes a fraction of a second, so the time left before the next one is fractional.
    @pytest.mark.parametrize(("interval", "run", "polls", "pauses"), [
        # 0.4 seconds left after the pause: no poll starts, and the wait times out with less than a whole
        # second left.
        (59, 0.6, [(1000.0, 60)], [59]),
        # 1.5 seconds left: the poll is capped at 1 second, and the last pause ends at the deadline.
        (58, 0.5, [(1000.0, 60), (1058.5, 1)], [58, 1.0]),
    ], ids=["less-than-a-second-left", "a-second-and-a-half-left"])
    def test_a_wait_polls_only_with_a_whole_second_left_and_caps_the_poll_to_it(
        self, tmp_workspace, monkeypatch, interval, run, polls, pauses,
    ):
        clock = [1000.0]
        ex = self._executor(tmp_workspace)
        ex._az_path = "private-az"
        started, waited = [], []

        def run_text(*args, **kwargs):
            started.append((round(clock[0], 6), kwargs["timeout"]))
            clock[0] += run
            return subprocess.CompletedProcess(args[0], 0, _tags_json("running"), "")

        def pause(seconds, stop):
            waited.append(round(seconds, 6))
            clock[0] += seconds

        monkeypatch.setattr("siteops.executor.process_supervision.run_text", run_text)
        monkeypatch.setattr("siteops.executor.time.monotonic", lambda: clock[0])
        monkeypatch.setattr("siteops.executor._wait_or_stop", pause)

        result = ex.wait_for_condition(_condition(), 1, interval, "sub", "step", "site")

        assert started == polls and waited == pauses
        assert clock[0] <= 1060.0
        assert result.success is False and "timed out after 1m" in result.error

    def test_satisfied(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("succeeded"), "")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, observed, error = call.state, call.observed, call.error
        assert state == WaitState.SATISFIED
        assert observed == "succeeded"
        assert error is None

    def test_failure_glob(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("failed-phase-2"), "")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, observed, error = call.state, call.observed, call.error
        assert state == WaitState.FAILED
        assert observed == "failed-phase-2"
        assert "failurePattern" in error

    def test_intermediate_value_is_pending(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("running"), "")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, observed, error = call.state, call.observed, call.error
        assert state == WaitState.PENDING
        assert observed == "running"
        assert error is None

    def test_tag_absent_is_pending(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, "{}", "")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, observed, _error = call.state, call.observed, call.error
        assert state == WaitState.PENDING
        assert observed is None

    def test_permanent_error_fails(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", _DENIED)):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, _observed, error = call.state, call.observed, call.error
        assert state == WaitState.FAILED
        assert "permanent error" in error

    def test_resource_not_found_fails(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", "(ResourceNotFound) was not found")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, _observed, error = call.state, call.observed, call.error
        assert state == WaitState.FAILED
        assert "resource not found" in error

    def test_transient_error_is_pending_with_error(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", "status code: 429 TooManyRequests")):
            call = ex._evaluate_arm_tag(_condition(), "sub")
            state, _observed, error = call.state, call.observed, call.error
        assert state == WaitState.PENDING
        assert error is not None

    def test_satisfied_before_failure_glob(self, tmp_workspace):
        # expectedValue exact match wins even if a loose failure glob could match.
        ex = self._executor(tmp_workspace)
        cond = _condition(expected_value="done", failure_pattern="d*g")  # no overlap at construct
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("done"), "")):
            call = ex._evaluate_arm_tag(cond, "sub")
            state, _observed, _error = call.state, call.observed, call.error
        assert state == WaitState.SATISFIED

    def test_subscription_passed_inline(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("succeeded"), "")) as mock_az:
            ex._evaluate_arm_tag(_condition(), "my-sub")
        args = mock_az.call_args[0][0]
        assert "--subscription" in args
        assert "my-sub" in args
        # short per-poll timeout, not the 3600s deploy default
        assert mock_az.call_args.kwargs.get("timeout") == DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Executor: poll loop (wait_for_condition)
# ---------------------------------------------------------------------------


class TestWaitForCondition:
    def _executor(self, tmp_workspace, dry_run=False):
        return AzCliExecutor(workspace=tmp_workspace, dry_run=dry_run)

    def test_satisfied_first_poll(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("succeeded"), "")):
            result = ex.wait_for_condition(_condition(), 1, 1, "sub", "step", "site")
        assert isinstance(result, WaitResult)
        assert result.success is True
        assert result.error is None

    def test_satisfied_after_pending(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        responses = [
            ToolCallResult(True, _tags_json("running"), ""),
            ToolCallResult(True, _tags_json("running"), ""),
            ToolCallResult(True, _tags_json("succeeded"), ""),
        ]
        with patch.object(ex, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is True

    def test_failure_glob_fails_fast(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("failed-phase-3"), "")):
            with patch("siteops.executor.time.sleep") as mock_sleep:
                result = ex.wait_for_condition(_condition(), 45, 30, "sub", "step", "site")
        assert result.success is False
        assert "failed-phase-3" in result.error
        mock_sleep.assert_not_called()

    @pytest.mark.parametrize("code", ["InternalServerError", "BadGateway", "GatewayTimeout"])
    def test_an_azure_server_error_keeps_polling(self, tmp_workspace, code):
        ex = self._executor(tmp_workspace)
        responses = [
            ToolCallResult(False, "", f"ERROR: ({code}) The server could not complete the request."),
            ToolCallResult(True, _tags_json("succeeded"), ""),
        ]
        with patch.object(ex, "_run_az", side_effect=responses) as run:
            with patch("siteops.executor.time.sleep"):
                result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is True
        assert run.call_count == 2

    def test_permanent_error_fails_fast(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", _DENIED)):
            with patch("siteops.executor.time.sleep") as mock_sleep:
                result = ex.wait_for_condition(_condition(), 45, 30, "sub", "step", "site")
        assert result.success is False
        mock_sleep.assert_not_called()

    def test_timeout_carries_last_value_and_poll_count(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        # monotonic: start, then a value past the deadline on the remaining check.
        clock = iter([0.0, 0.0, 0.0, 10_000.0, 10_000.0])

        def fake_monotonic():
            try:
                return next(clock)
            except StopIteration:
                return 10_000.0

        with patch.object(ex, "_run_az", return_value=ToolCallResult(True, _tags_json("running"), "")):
            with patch("siteops.executor.time.monotonic", side_effect=fake_monotonic):
                with patch("siteops.executor.time.sleep"):
                    result = ex.wait_for_condition(_condition(), 1, 30, "sub", "step", "site")
        assert result.success is False
        assert "timed out" in result.error
        assert "running" in result.error
        assert "Polls:" in result.error

    def test_circuit_breaker_on_consecutive_errors(self, tmp_workspace):
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", "status code: 503")):
            with patch("siteops.executor.time.sleep"):
                result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is False
        assert "consecutive" in result.error

    def test_circuit_breaker_reads_its_limit_when_the_step_runs(self, tmp_workspace, monkeypatch):
        monkeypatch.setenv("SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS", "2")
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", return_value=ToolCallResult(False, "", "status code: 503")) as poll:
            with patch("siteops.executor.time.sleep"):
                result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is False
        assert "2 consecutive polling errors" in result.error
        assert poll.call_count == 2

    def test_an_unusable_breaker_limit_fails_the_step_before_polling(self, tmp_workspace, monkeypatch):
        monkeypatch.setenv("SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS", "ten")
        ex = self._executor(tmp_workspace)
        with patch.object(ex, "_run_az", side_effect=AssertionError("must not poll")):
            result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is False
        assert result.error == (
            "SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS must be a whole number of polling errors "
            "from 1 to 999999999. Correct it, or unset it to use the default of 10."
        )

    def test_transient_errors_reset_on_success(self, tmp_workspace):
        # A run of transient errors shorter than the breaker, then satisfied.
        ex = self._executor(tmp_workspace)
        responses = [ToolCallResult(False, "", "status code: 503")] * (WAIT_MAX_CONSECUTIVE_ERRORS.default - 1)
        responses.append(ToolCallResult(True, _tags_json("succeeded"), ""))
        with patch.object(ex, "_run_az", side_effect=responses):
            with patch("siteops.executor.time.sleep"):
                result = ex.wait_for_condition(_condition(), 600, 1, "sub", "step", "site")
        assert result.success is True

    def test_dry_run_never_polls(self, tmp_workspace):
        ex = self._executor(tmp_workspace, dry_run=True)
        with patch.object(ex, "_run_az", side_effect=AssertionError("must not poll in dry-run")):
            result = ex.wait_for_condition(_condition(), 45, 30, "sub", "step", "site")
        assert result.success is True
        assert result.error is None


# ---------------------------------------------------------------------------
# Orchestrator: dispatch, resolution, runtime guard, validation, preview
# ---------------------------------------------------------------------------


def _site(**overrides) -> Site:
    params = {
        "name": "munich-dev",
        "subscription": "00000000-0000-0000-0000-000000000000",
        "resource_group": "rg-test",
        "location": "westus2",
        "labels": {"environment": "dev"},
        "properties": {},
        "parameters": {"aksee": {"machineName": "arc-vm-1"}},
    }
    params.update(overrides)
    return Site(**params)


class TestWaitStepDispatch:
    def test_compatibility_runs_on_any_site(self, tmp_workspace):
        orch = Orchestrator(tmp_workspace)
        step = WaitStep(name="w", condition=_condition())
        assert orch._check_step_site_compatibility(step, _site()) is None

class TestWaitStepManifestValidation:
    """Output-reference validation for wait conditions via validate_manifest."""

    def _write_manifest(self, tmp_workspace, steps):
        import yaml

        # A site so the manifest has targeting.
        site = {
            "apiVersion": "siteops/v1",
            "kind": "Site",
            "name": "munich-dev",
            "subscription": "00000000-0000-0000-0000-000000000000",
            "resourceGroup": "rg-test",
            "location": "westus2",
            "labels": {"environment": "dev"},
        }
        (tmp_workspace / "sites" / "munich-dev.yaml").write_text(yaml.dump(site), encoding="utf-8")

        manifest = {
            "apiVersion": "siteops/v1",
            "kind": "Manifest",
            "name": "test",
            "description": "test",
            "siteSelector": "environment=dev",
            "steps": steps,
        }
        path = tmp_workspace / "manifests" / "test.yaml"
        path.write_text(yaml.dump(manifest), encoding="utf-8")
        return path

    def test_reference_to_unknown_step_errors(self, tmp_workspace):
        steps = [
            {
                "name": "wait-bs",
                "type": "wait",
                "condition": {
                    "type": "arm-tag",
                    "resourceId": "{{ steps.nonexistent.outputs.id.value }}",
                    "tagKey": "k",
                    "expectedValue": "succeeded",
                },
            }
        ]
        path = self._write_manifest(tmp_workspace, steps)
        orch = Orchestrator(tmp_workspace)
        errors = orch.validate(path).local_messages()
        assert any("references unknown step 'nonexistent'" in e for e in errors)

    def test_reference_to_later_step_errors(self, tmp_workspace):
        steps = [
            {
                "name": "wait-bs",
                "type": "wait",
                "condition": {
                    "type": "arm-tag",
                    "resourceId": "{{ steps.later.outputs.id.value }}",
                    "tagKey": "k",
                    "expectedValue": "succeeded",
                },
            },
            {"name": "later", "template": "templates/x.bicep"},
        ]
        (tmp_workspace / "templates" / "x.bicep").write_text("// noop", encoding="utf-8")
        path = self._write_manifest(tmp_workspace, steps)
        orch = Orchestrator(tmp_workspace)
        errors = orch.validate(path).local_messages()
        assert any("does not execute before it" in e for e in errors)

    def test_valid_prior_reference_passes(self, tmp_workspace):
        steps = [
            {"name": "bootstrap", "template": "templates/x.bicep"},
            {
                "name": "wait-bs",
                "type": "wait",
                "condition": {
                    "type": "arm-tag",
                    "resourceId": "{{ steps.bootstrap.outputs.id.value }}",
                    "tagKey": "k",
                    "expectedValue": "succeeded",
                },
            },
        ]
        (tmp_workspace / "templates" / "x.bicep").write_text("// noop", encoding="utf-8")
        path = self._write_manifest(tmp_workspace, steps)
        orch = Orchestrator(tmp_workspace)
        errors = orch.validate(path).local_messages()
        assert not any("wait condition" in e for e in errors)


class TestWaitStepDryRunPreview:
    def test_preview_renders_wait_step(self, tmp_workspace, capsys):
        import yaml

        site = {
            "apiVersion": "siteops/v1",
            "kind": "Site",
            "name": "munich-dev",
            "subscription": "00000000-0000-0000-0000-000000000000",
            "resourceGroup": "rg-test",
            "location": "westus2",
            "labels": {"environment": "dev"},
        }
        (tmp_workspace / "sites" / "munich-dev.yaml").write_text(yaml.dump(site), encoding="utf-8")
        manifest = {
            "apiVersion": "siteops/v1",
            "kind": "Manifest",
            "name": "test",
            "description": "test",
            "siteSelector": "environment=dev",
            "steps": [_wait_step_data()],
        }
        path = tmp_workspace / "manifests" / "test.yaml"
        path.write_text(yaml.dump(manifest), encoding="utf-8")

        orch = Orchestrator(tmp_workspace)
        orch.show_plan(path)
        out = capsys.readouterr().out
        assert "wait-bootstrap (wait)" in out
        assert "siteops.bootstrap.state == succeeded" in out
        assert "failurePattern: failed-*" in out
