"""The release fleet scripts expect exactly the plan that aio-install makes for a fleet Site.

Fleet acceptance saves each Site from the answers in deploy-release-fleet.py, then plans and deploys
aio-install for both. The steps and dispositions that its scripts expect must match the plan of those
answers with the input contract's defaults, or a release candidate fails acceptance late.
"""

import importlib.util
from pathlib import Path

from siteops.arm_resources import ArmResourceObservation
from siteops.guided_inputs import load_contract
from siteops.planning import PlanIntent, PlanStatus

ROOT = Path(__file__).resolve().parents[2]
CLUSTER = (
    "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-fleet-one/providers/"
    "Microsoft.Kubernetes/connectedClusters/fleet-one-arc"
)


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_fleet_expects_the_plan_of_its_own_answers(workspace, orchestrator, monkeypatch, tmp_path):
    from tests.workspace.test_aio_extension_settings import _session

    deploy, probe = _script("deploy-release-fleet"), _script("probe-fleet-plan")
    manifest = workspace / "manifests" / "aio-install" / "manifest.yaml"
    contract = load_contract(manifest)
    bound = contract.bind(inline=[
        f"{name}={str(value).lower() if isinstance(value, bool) else value}"
        for name, value in deploy.fleet_answers("one", "2607", CLUSTER).items()
    ])
    site = contract.build_site(bound, {"cluster": ArmResourceObservation(
        CLUSTER, "Microsoft.Kubernetes/connectedClusters", "eastus", "fleet-one-arc",
        {fact: True for fact in bound.resources[0].required_facts},
    )})
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: _session(tmp_path))
    result = orchestrator.build_plan(manifest, sites=[site], intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    (target,) = result.plan.targets
    planned = [(operation.identity.step, operation.disposition.value) for operation in target.operations]
    assert planned == list(probe.EXPECTED_STEPS.items())
    outcomes = {"execute": "succeeded", "skip": "skipped"}
    assert [(step, outcomes[disposition]) for step, disposition in planned] == list(
        deploy.EXPECTED_OPERATIONS.items())
