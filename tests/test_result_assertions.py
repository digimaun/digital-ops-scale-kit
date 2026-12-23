"""Integration result diagnostics respect the publication boundary."""

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from xml.etree import ElementTree

import pytest

from siteops.planning import OperationIdentity, OperationKind, TargetKind
from siteops.results import (
    OperationResult,
    OperationStatus,
    OutcomeReason,
    OutcomeReasonCode,
    RunResult,
    SiteResult,
)
from tests.integration.conftest import _assert_deployed
from tests.integration.helpers import readiness
from tests.integration.helpers.assertions import assert_same_resource_id, assert_step_succeeded
from tests.result_publication_helpers import CLUSTER, MARKED_CASES, MARKER, VAULT_CASES, _step_run

ROOT = Path(__file__).resolve().parents[1]


def _run(status, *, interrupted=False):
    reason = None
    if status is not OperationStatus.SUCCEEDED:
        reason = OutcomeReason(
            OutcomeReasonCode.CONDITION_FALSE
            if status is OperationStatus.SKIPPED
            else OutcomeReasonCode.OPERATION_FAILED,
            private_detail="opaque-provider-detail",
        )
    operation = OperationResult(
        identity=OperationIdentity("private-site", "deploy"),
        kind=OperationKind.DEPLOYMENT,
        status=status,
        elapsed=0.0,
        reason=reason,
    )
    site = SiteResult.from_operations(
        target="private-site",
        kind=TargetKind.RESOURCE_GROUP,
        operations=(operation,),
        elapsed=0.0,
    )
    return RunResult.from_sites((site,), elapsed=0.0, interrupted=interrupted)


@pytest.mark.parametrize("destination", ["local", "GITHUB_ACTIONS", "TF_BUILD"])
@pytest.mark.parametrize("boundary", ["run", "operation"])
def test_result_assertions_publish_only_fixed_failure_reasons(
    monkeypatch, destination, boundary,
):
    for marker in ("GITHUB_ACTIONS", "TF_BUILD"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0" if destination == "local" else "")
    if destination != "local":
        monkeypatch.setenv(destination, "true")
    result = _run(OperationStatus.FAILED)

    with pytest.raises(AssertionError) as error:
        if boundary == "run":
            _assert_deployed(result, "sample")
        else:
            assert_step_succeeded(result, "private-site", "deploy")

    message = str(error.value)
    if destination == "local":
        assert "opaque-provider-detail" in message
        assert "private-site" in message
    else:
        assert "opaque-provider-detail" not in message
        assert "private-site" not in message
        assert "The operation failed." in message


def test_deployment_assertion_requires_nonempty_results():
    with pytest.raises(AssertionError, match="no target results"):
        _assert_deployed(RunResult.from_sites((), elapsed=0.0), "sample")


def test_deployment_assertion_requires_executed_success():
    with pytest.raises(AssertionError, match="no executed successes"):
        _assert_deployed(_run(OperationStatus.SKIPPED), "sample")


def test_deployment_assertion_rejects_interrupted_observed_success():
    with pytest.raises(AssertionError, match="deployment did not complete"):
        _assert_deployed(_run(OperationStatus.SUCCEEDED, interrupted=True), "sample")


def test_deployment_assertion_retains_a_successful_result():
    result = _run(OperationStatus.SUCCEEDED)
    assert _assert_deployed(result, "sample") is result


def test_a_redeployed_resource_id_compares_without_case_and_fails_without_printing_it():
    before = ("/subscriptions/0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e/resourceGroups/rg-private-marker/providers/"
              "Microsoft.IoTOperations/instances/aio")
    assert_same_resource_id(before, before.upper(), "Site 'munich': aio")
    with pytest.raises(pytest.fail.Exception) as caught:
        assert_same_resource_id(before, before + "-2", "Site 'munich': aio")
    # The message names the output, never either ID.
    assert str(caught.value) == "Site 'munich': aio resource ID changed on redeploy."

def _live_checks():
    ready = {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Succeeded"}
    return {
        "settled": (readiness.check_aio_extension_settled, "resolve-aio-extension", {
            "aio": {"provisioningState": "Succeeded"}}, [
            {"aio": {"provisioningState": "Updating", "id": CLUSTER}}, {"aio": CLUSTER},
        ]),
        "ready": (readiness.check_arc_cluster_ready, "resolve-aio-extension", {"identity": ready}, [
            {"identity": {"clusterConnectivityStatus": "Offline", "clusterId": CLUSTER}},
            {"identity": {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Updating",
                          "clusterId": CLUSTER}},
            {"identity": CLUSTER},
        ]),
    }


@pytest.mark.parametrize("check", ["settled", "ready"])
def test_live_readiness_checks_fail_without_publishing_a_site_or_resource(monkeypatch, check):
    """The live checks that this release adds name neither the Site nor any resource identity in a
    failure that reaches a public log."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "")
    method, step, healthy, failures = _live_checks()[check]
    method(_step_run(step, healthy))
    for outputs in failures:
        with pytest.raises(AssertionError) as error:
            method(_step_run(step, outputs))
        message = str(error.value)
        for private in ("private-site", "private-arc", "rg-private-marker", "0b5d4c1e"):
            assert private not in message, (outputs, message)


def test_the_install_readiness_check_reads_the_check_steps_result(monkeypatch):
    """check-aio-prerequisites fails its deployment unless the Arc cluster is ready, so the live check needs
    only the step's success, not an output, and a failed step stops it without publishing the Site."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "")
    readiness.check_install_readiness(_step_run("check-aio-prerequisites", {}))
    operation = OperationResult(
        identity=OperationIdentity("private-site", "check-aio-prerequisites"), kind=OperationKind.DEPLOYMENT,
        status=OperationStatus.FAILED, elapsed=0.0,
        reason=OutcomeReason(OutcomeReasonCode.OPERATION_FAILED, private_detail="private-arc is Offline"),
    )
    site = SiteResult.from_operations(
        target="private-site", kind=TargetKind.RESOURCE_GROUP, operations=(operation,), elapsed=0.0,
    )
    with pytest.raises(AssertionError, match="did not succeed") as error:
        readiness.check_install_readiness(RunResult.from_sites((site,), elapsed=0.0))
    assert "private-site" not in str(error.value) and "private-arc" not in str(error.value)


def test_live_settle_check_accepts_the_states_that_the_upgrade_accepts():
    """aio-upgrade decides on an AIO extension in each state that settleProblem lists, so a repair can
    start from a change that failed or was canceled. The live check accepts those labels and refuses the
    others, and like settleProblem it ignores surrounding whitespace and letter case."""
    source = (ROOT / "workspaces" / "iot-operations" / "templates" / "aio" / "upgrade" / "upgrade-path.bicep")
    settled = re.findall(r"'(\w+)'", re.search(r"func settledProblem\(.*?contains\(\[([^\]]*)\]",
                                               source.read_text(encoding="utf-8"), re.S)[1])
    assert {state.lower() for state in settled} <= {state.lower() for state in readiness.EXTENSION_PROVISIONING}, settled
    check = readiness.check_aio_extension_settled
    for state in readiness.EXTENSION_PROVISIONING:
        run = _step_run("resolve-aio-extension", {"aio": {"provisioningState": state}})
        if state.lower() in settled:
            check(run)
        else:
            with pytest.raises(AssertionError, match=f"is {state}, not Succeeded, Failed or Canceled"):
                check(run)
    check(_step_run("resolve-aio-extension", {"aio": {"provisioningState": " \tsUcCeEdEd\n"}}))
    # A refusal names the state by its documented label, not as the output spelled it.
    with pytest.raises(AssertionError, match=r"is Updating, not Succeeded, Failed or Canceled\.$") as error:
        check(_step_run("resolve-aio-extension", {"aio": {"provisioningState": "\u00a0uPdAtInG\t"}}))
    assert "uPdAtInG" not in str(error.value)


def test_live_cluster_check_reads_the_states_as_the_readiness_check_does():
    """arcReadinessProblem, which check-aio-prerequisites and check-upgrade-path run, compares the Arc cluster's
    states without regard to surrounding whitespace or letter case. The live check reads them the same way, and
    names a refused state by its documented label."""
    source = (ROOT / "workspaces" / "iot-operations" / "templates" / "common" / "arc-readiness.bicep")
    assert "readinessProblem(clusterName, trim(connectivityStatus), trim(provisioningState)," in source.read_text(
        encoding="utf-8")
    check = readiness.check_arc_cluster_ready
    check(_step_run("resolve-aio-extension", {"identity": {
        "clusterConnectivityStatus": " cOnNeCtEd\t", "clusterProvisioningState": "\nsUcCeEdEd "}}))
    for key, state, message in (
        ("clusterConnectivityStatus", "\u00a0oFfLiNe\t", "connectivity status is Offline, not Connected."),
        ("clusterProvisioningState", " uPdAtInG\n", "provisioning state is Updating, not Succeeded."),
    ):
        identity = {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Succeeded", key: state}
        with pytest.raises(AssertionError, match=rf"{re.escape(message)}$") as error:
            check(_step_run("resolve-aio-extension", {"identity": identity}))
        assert state.strip() not in str(error.value)


def test_live_readiness_failures_publish_no_unrecognized_value(tmp_path):
    """An unexpected value in a readiness output can be a name that no masker knows. Each published check
    fails on it with fixed text, and prints neither that name nor the Site in its run result, in pytest's
    long report or in JUnit, as the E2E workflow runs them with the integration conftest."""
    script = tmp_path / "test_marked_values.py"
    # The script reads the cases by index, so no marked value appears in the source that pytest prints.
    script.write_text(textwrap.dedent(f"""
        import pytest

        from tests.integration.helpers import readiness
        from tests.result_publication_helpers import MARKED_CASES, _step_run

        CHECKS = {{
            "settled": readiness.check_aio_extension_settled,
            "ready": readiness.check_arc_cluster_ready,
            "fields": readiness.check_aio_snapshot_fields,
        }}

        @pytest.mark.parametrize("case", range({len(MARKED_CASES)}))
        def test_marked(case):
            check, step, outputs, _ = MARKED_CASES[case]
            CHECKS[check](_step_run(step, outputs))
    """), encoding="utf-8")
    junit = tmp_path / "results.xml"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(script), "-p", "no:cacheprovider", "-p", "tests.integration.conftest",
         "--tb=long", "-v",
         f"--junitxml={junit}", "--rootdir", str(ROOT)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        env={**os.environ, "GITHUB_ACTIONS": "true", "SITEOPS_REDACT_OUTPUT": ""},
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1 and junit.exists(), (result.returncode, output[-4000:])
    report = junit.read_text(encoding="utf-8")
    failures = {
        case.get("name"): case.find("failure").get("message", "")
        for case in ElementTree.fromstring(report).iter("testcase") if case.find("failure") is not None
    }
    # Each case fails on its own check's fixed text, not on a missing output or another check, and the
    # script runs no other test.
    assert re.search(rf'tests="{len(MARKED_CASES)}"', report), output[-4000:]
    assert sorted(failures) == [f"test_marked[{index}]" for index in range(len(MARKED_CASES))], output[-4000:]
    for index, (_, _, _, expected) in enumerate(MARKED_CASES):
        assert expected in failures[f"test_marked[{index}]"], (index, output[-4000:])
    for name, text in (("pytest", output), ("JUnit", report)):
        assert MARKER not in text, f"{name} published the unrecognized value."
        # The frames that the failure passes through take the run result, which holds its Site target.
        assert "private-site" not in text, f"{name} published the Site."


def test_live_vault_failures_publish_no_vault_that_the_run_did_not_create(tmp_path):
    """The maskers know the vault that the run created. When Secret Sync uses another vault, each live check fails
    with fixed text, and neither pytest's long report nor JUnit names that vault or its resource group."""
    script = tmp_path / "test_vaults.py"
    # The script reads the cases by index, so no marked value appears in the source that pytest prints.
    script.write_text(textwrap.dedent(f"""
        import pytest

        from tests.integration import test_enable_secretsync_manifest as live
        from tests.result_publication_helpers import VAULT_CASES, Redeploy, _step_run

        @pytest.mark.parametrize("case", range({len(VAULT_CASES)}))
        def test_vault(case, monkeypatch):
            check, created, outputs, _ = VAULT_CASES[case]
            monkeypatch.setenv("E2E_EXISTING_KEY_VAULT_ID", created)
            run = _step_run("secretsync", outputs)
            if check == "redeploy":
                live.TestSecretSyncIdempotency().test_redeploy_succeeds_with_same_outputs(Redeploy(), None, run)
            elif check == "created":
                live.TestSecretSyncEnablement().test_key_vault_created(run)
            else:
                live.TestSecretSyncEnablement().test_the_site_uses_the_vault_that_the_run_created_in_another_group(run)
    """), encoding="utf-8")
    junit = tmp_path / "results.xml"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(script), "-p", "no:cacheprovider", "-p", "tests.integration.conftest",
         "--tb=long", "-v", f"--junitxml={junit}", "--rootdir", str(ROOT)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        env={**os.environ, "GITHUB_ACTIONS": "true", "SITEOPS_REDACT_OUTPUT": ""},
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1 and junit.exists(), (result.returncode, output[-4000:])
    report = junit.read_text(encoding="utf-8")
    failures = {
        case.get("name"): case.find("failure").get("message", "")
        for case in ElementTree.fromstring(report).iter("testcase") if case.find("failure") is not None
    }
    assert sorted(failures) == [f"test_vault[{index}]" for index in range(len(VAULT_CASES))], output[-4000:]
    for index, (_, _, _, expected) in enumerate(VAULT_CASES):
        assert expected in failures[f"test_vault[{index}]"], (index, output[-4000:])
    for name, text in (("pytest", output), ("JUnit", report)):
        assert MARKER not in text, f"{name} published the unexpected vault."


def test_redacted_short_report_with_showlocals_publishes_no_local(tmp_path):
    """pytest's short report prints each frame's locals under --showlocals. Under redaction the integration
    conftest drops them and keeps the short report, in the job log and in JUnit."""
    script = tmp_path / "test_local.py"
    script.write_text(textwrap.dedent("""
        def test_local():
            held = "private" + "-local"
            raise RuntimeError("the check failed")
    """), encoding="utf-8")
    junit = tmp_path / "results.xml"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(script), "-p", "no:cacheprovider", "-p", "tests.integration.conftest",
         "--tb=short", "--showlocals", f"--junitxml={junit}", "--rootdir", str(ROOT)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        env={**os.environ, "GITHUB_ACTIONS": "true", "SITEOPS_REDACT_OUTPUT": ""},
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1 and junit.exists(), (result.returncode, output[-4000:])
    report = junit.read_text(encoding="utf-8")
    for name, text in (("pytest", output), ("JUnit", report)):
        assert "the check failed" in text, (name, text[-4000:])
        assert "private-local" not in text, f"{name} published a local."
    assert "in test_local" in output, output[-4000:]
