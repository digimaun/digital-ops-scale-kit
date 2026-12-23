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
    ("settled", "resolve-aio-extension", {"aio": {"provisioningState": MARKER}}, "is not a state Azure documents"),
    ("ready", "resolve-aio-extension",
     {"identity": {"clusterConnectivityStatus": MARKER, "clusterProvisioningState": "Succeeded"}},
     "connectivity status is missing or is not a state Azure documents"),
    ("ready", "resolve-aio-extension",
     {"identity": {"clusterConnectivityStatus": "Connected", "clusterProvisioningState": MARKER}},
     "provisioning state is missing or is not a state Azure documents"),
    ("fields", "resolve-extensions", {"aio": {"id": MARKER}}, "the aio snapshot is missing"),
]
# The vault that the run created, whose name and group the maskers know, and each answer from enablement that names
# another one, with the fixed text that the failed check prints.
VAULT_ID = "/subscriptions/0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e/resourceGroups/{}/providers/Microsoft.KeyVault/vaults/{}"
CREATED_VAULT = VAULT_ID.format("rg-created", "kve2ecreated")
SITE_CLASS = CLUSTER.rsplit("/providers/", 1)[0] + "/providers/Microsoft.SecretSyncController/x/spc"
VAULT_CASES = [
    ("vault", CREATED_VAULT, {"keyVaultResourceId": VAULT_ID.format(f"rg-{MARKER}", f"kv-{MARKER}"),
                              "spcResourceId": SITE_CLASS}, "Secret Sync uses another vault than the run created."),
    ("vault", VAULT_ID.format(f"rg-{MARKER}", "kve2ecreated"),
     {"keyVaultResourceId": VAULT_ID.format(f"rg-{MARKER}", "kve2ecreated"),
      "spcResourceId": f"/subscriptions/x/resourceGroups/rg-{MARKER}/providers/a/b/spc"},
     "The vault is in the Site's resource group."),
    ("vault", CREATED_VAULT, {f"other-{MARKER}": MARKER}, "The vault check stopped with AssertionError."),
    ("redeploy", CREATED_VAULT, {"spcResourceId": SITE_CLASS, "managedIdentityResourceId": SITE_CLASS,
                                 "keyVaultResourceId": VAULT_ID.format(f"rg-{MARKER}", f"kv-{MARKER}")},
     "keyVaultResourceId resource ID changed on redeploy."),
    # A value that is not a resource ID, and an answer without the vault.
    ("created", CREATED_VAULT, {"keyVaultName": "kv", "keyVaultResourceId": VAULT_ID.format(
        f"rg-{MARKER}", f"kv-{MARKER}").lstrip("/")}, "Output 'keyVaultResourceId' does not start with '/subscriptions/'."),
    ("created", CREATED_VAULT, {"other": f"kv-{MARKER}"}, "Output 'keyVaultName' not found in step 'secretsync'."),
]


class Redeploy:
    """An orchestrator whose second deployment answers with the vault that the run created."""

    def deploy(self, **_):
        return _step_run("secretsync", {**VAULT_CASES[3][2], "keyVaultResourceId": CREATED_VAULT})
