"""Fast contracts for the OPC UA solution phase of the live suite.

The phase needs a live cluster, so these run its simulator fixture and its simulator diagnostic
with kubectl replaced.
"""

import importlib.util
import inspect
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration import test_opc_ua_solution_manifest as phase
from tests.integration.helpers import dataflow_sample, kube, opcua

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = "private-cluster-value"
GUID = "0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e"


def test_redeploys_run_after_the_runtime_and_telemetry_checks():
    """A redeploy runs Azure CLI, Bicep and the Arc proxy on the runner, so the checks run first."""
    order = [
        name for name, value in vars(phase).items()
        if inspect.isclass(value) and name.startswith("Test")
    ]

    redeploys = order.index("TestOpcUaSolutionIdempotency")
    assert redeploys > order.index("TestOpcUaSolutionSimulatorRuntime")
    assert redeploys > order.index("TestOpcUaSolutionDataFlowing")


def _finish_phase(monkeypatch, isolate, returncode=0):
    """Run the phase's simulator fixture around an empty phase, and return kubectl's calls before
    and after the phase."""
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        stderr = f"Error from server (Forbidden): {PRIVATE}"
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.delenv("SITEOPS_TEST_KUBECONFIG", raising=False)
    monkeypatch.setenv(dataflow_sample.ISOLATE_PHASE_ENV, isolate)
    monkeypatch.setattr(
        kube, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    )
    fixture = phase.stop_simulator_after_phase.__wrapped__("namespace")
    next(fixture)
    before = list(calls)
    with pytest.raises(StopIteration):
        next(fixture)
    return before, calls


@pytest.mark.parametrize("isolate", ["true", "false"])
def test_the_simulator_stops_after_the_phase_only_when_phases_are_isolated(monkeypatch, isolate):
    before, calls = _finish_phase(monkeypatch, isolate)

    scale = [
        "kubectl", "scale", "deployment/opc-plc-000000", "--replicas=0", "-n", "namespace",
        "--request-timeout=10s",
    ]
    assert before == []
    assert calls == ([scale] if isolate == "true" else [])


def test_a_simulator_that_does_not_stop_is_a_warning(monkeypatch):
    with pytest.warns(UserWarning, match="opc-plc-000000"):
        _, calls = _finish_phase(monkeypatch, "true", returncode=1)

    assert len(calls) == 1


def _masker():
    spec = importlib.util.spec_from_file_location(
        "mask_test_output", ROOT / "scripts" / "mask-test-output.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Masker()


def test_simulator_status_reports_container_state_and_bounded_logs(monkeypatch):
    terminated = {
        "reason": "OOMKilled", "exitCode": 137, "signal": 9, "message": PRIVATE,
        "startedAt": "2026-12-17T01:33:05Z", "finishedAt": "2026-12-17T01:33:15Z",
    }
    pod = {
        "metadata": {"name": "opc-plc-000000-abc", "annotations": {"note": PRIVATE}},
        "spec": {"containers": [{"name": "opc-plc", "env": [{"name": "NOTE", "value": PRIVATE}]}]},
        "status": {
            "phase": "Running", "qosClass": "Burstable", "message": PRIVATE,
            "containerStatuses": [{
                "name": "opc-plc", "restartCount": 6, "ready": False,
                "state": {"waiting": {"reason": "CrashLoopBackOff", "message": PRIVATE}},
                "lastState": {"terminated": terminated},
            }],
        },
    }
    pressure = {"type": "MemoryPressure", "status": "True", "message": PRIVATE}
    lists = {
        "pods": {"items": [pod]},
        "nodes": {"items": [{"metadata": {"name": PRIVATE}, "status": {"conditions": [pressure]}}]},
    }
    # The last line runs past the bound in the middle of a GUID.
    previous = "".join(f"line {index}\n" for index in range(100)) + "x" * 290 + GUID + "\n"

    def logs(args, **_kwargs):
        if "--previous" in args:
            return previous
        error = "kubectl logs failed (exit 1): the container has not started"
        raise kube.KubectlError(error, 1, "")

    monkeypatch.setattr(opcua, "kubectl_json", lambda args, **_kwargs: lists[args[1]])
    monkeypatch.setattr(opcua, "kubectl_text", logs)

    status = opcua.dump_simulator_status("namespace", "app=simulator")

    assert "Pod `opc-plc-000000-abc`: phase=Running qosClass=Burstable" in status
    assert "Container `opc-plc`: restartCount=6 ready=false" in status
    assert "state: waiting reason=CrashLoopBackOff" in status
    assert (
        "lastState: terminated reason=OOMKilled exitCode=137 signal=9 "
        "startedAt=2026-12-17T01:33:05Z finishedAt=2026-12-17T01:33:15Z"
    ) in status
    assert "the container has not started" in status
    assert "nodePressure=MemoryPressure:1" in status
    assert PRIVATE not in status
    kept = [line for line in status.splitlines() if line.startswith(("line ", "x"))]
    assert len(kept) == opcua.SIMULATOR_LOG_LINES and kept[0] == "line 61"
    assert all(len(line) <= opcua.SIMULATOR_LOG_LINE_CHARS + len("...") for line in kept)
    # A line cut inside a GUID ends with `...`, so the output masker hides the part that remains.
    assert GUID[:8] in status and GUID[:8] not in _masker()(status)
