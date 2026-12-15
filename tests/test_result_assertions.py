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
from tests.integration.helpers.assertions import assert_same_resource_id, assert_step_succeeded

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

CLUSTER = ("/subscriptions/0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e/resourceGroups/rg-private-marker/providers/"
           "Microsoft.Kubernetes/connectedClusters/private-arc")


def _step_run(step, outputs):
    operation = OperationResult(
        identity=OperationIdentity("private-site", step), kind=OperationKind.DEPLOYMENT,
        status=OperationStatus.SUCCEEDED, elapsed=0.0, _private_outputs=outputs,
    )
    site = SiteResult.from_operations(
        target="private-site", kind=TargetKind.RESOURCE_GROUP, operations=(operation,), elapsed=0.0,
    )
    return RunResult.from_sites((site,), elapsed=0.0)


def _live_checks():
    from tests.integration.test_aio_install_manifest import TestAioInstallDeployment
    from tests.integration.test_aio_upgrade_manifest import TestAioUpgradeResolveAioExtension

    upgrade = TestAioUpgradeResolveAioExtension()
    ready = {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Succeeded"}
    return {
        "check-aio-prerequisites": (TestAioInstallDeployment().test_arc_cluster_readiness_check_passes, "check-aio-prerequisites", {
            "clusterId": CLUSTER.lower()}, [
            {"clusterId": CLUSTER.replace("connectedClusters", "provisionedClusters")}, {"clusterId": ["private-arc"]},
        ]),
        "settled": (upgrade.test_aio_extension_is_settled, "resolve-aio-extension", {
            "aio": {"provisioningState": "Succeeded"}}, [
            {"aio": {"provisioningState": "Updating", "id": CLUSTER}}, {"aio": CLUSTER},
        ]),
        "ready": (upgrade.test_arc_cluster_is_ready, "resolve-aio-extension", {"identity": ready}, [
            {"identity": {"clusterConnectivityStatus": "Offline", "clusterId": CLUSTER}},
            {"identity": {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Updating",
                          "clusterId": CLUSTER}},
            {"identity": CLUSTER},
        ]),
    }


@pytest.mark.parametrize("check", ["check-aio-prerequisites", "settled", "ready"])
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


def test_live_settle_check_accepts_the_states_that_the_upgrade_accepts():
    """aio-upgrade decides on an AIO extension in each state that settleProblem lists, so a repair can
    start from a change that failed or was canceled. The live check accepts those labels and refuses the
    others, and like settleProblem it ignores surrounding whitespace and letter case."""
    from tests.integration.test_aio_upgrade_manifest import (
        EXTENSION_PROVISIONING,
        TestAioUpgradeResolveAioExtension,
    )

    source = (ROOT / "workspaces" / "iot-operations" / "templates" / "aio" / "upgrade" / "upgrade-path.bicep")
    settled = re.findall(r"'(\w+)'", re.search(r"func settledProblem\(.*?contains\(\[([^\]]*)\]",
                                               source.read_text(encoding="utf-8"), re.S)[1])
    assert {state.lower() for state in settled} <= {state.lower() for state in EXTENSION_PROVISIONING}, settled
    check = TestAioUpgradeResolveAioExtension().test_aio_extension_is_settled
    for state in EXTENSION_PROVISIONING:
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

MARKER = "plantmarkerqz"
# Each published check with a step output that holds an unconfigured name, and the fixed text its failure
# prints instead of that name.
MARKED_CASES = [
    ("check-aio-prerequisites", "check-aio-prerequisites", {"clusterId": MARKER}, "is not an Arc cluster resource ID"),
    ("settled", "resolve-aio-extension", {"aio": {"provisioningState": MARKER}}, "is not a state Azure documents"),
    ("ready", "resolve-aio-extension",
     {"identity": {"clusterConnectivityStatus": MARKER, "clusterProvisioningState": "Succeeded"}},
     "connectivity status is missing or is not a state Azure documents"),
    ("ready", "resolve-aio-extension",
     {"identity": {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": MARKER}},
     "provisioning state is missing or is not a state Azure documents"),
    ("fields", "resolve-extensions", {"aio": {"id": MARKER}}, "the aio snapshot is missing"),
]


def test_live_readiness_failures_publish_no_unrecognized_value(tmp_path):
    """An unexpected value in a readiness output can be a name that no masker knows. Each published check
    fails on it with fixed text, and prints neither that name nor the Site in its run result, in pytest's
    long report or in JUnit, as the E2E workflow runs them with the integration conftest."""
    script = tmp_path / "test_marked_values.py"
    # The script reads the cases by index, so no marked value appears in the source that pytest prints.
    script.write_text(textwrap.dedent(f"""
        import pytest

        import tests.integration.test_aio_install_manifest as install
        import tests.integration.test_aio_upgrade_manifest as upgrade
        from tests.test_result_assertions import MARKED_CASES, _step_run

        # Module attributes rather than imported names, so this module collects no live test class.
        CHECKS = {{
            "check-aio-prerequisites": install.TestAioInstallDeployment().test_arc_cluster_readiness_check_passes,
            "settled": upgrade.TestAioUpgradeResolveAioExtension().test_aio_extension_is_settled,
            "ready": upgrade.TestAioUpgradeResolveAioExtension().test_arc_cluster_is_ready,
            "fields": upgrade.TestAioUpgradeResolveExtensions().test_aio_snapshot_fields,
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
