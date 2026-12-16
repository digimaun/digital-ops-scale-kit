"""Run results and marked outputs for the tests that prove what the live readiness checks publish. A module,
not a test file, so those tests and the script they run in a subprocess can share it without importing a test
module.
"""

from siteops.planning import OperationIdentity, OperationKind, TargetKind
from siteops.results import OperationResult, OperationStatus, RunResult, SiteResult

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
