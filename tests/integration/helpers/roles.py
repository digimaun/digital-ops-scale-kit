"""Role assignments that AIO content makes, for the E2E role assignment modes.

The content names each assignment with Azure Resource Manager's `guid()` over its
scope, principal and role, so a redeploy finds the same assignment. A Site
without a role skip gets those names, which the install, Secret Sync and OPC UA
modules check. The `skip-all` and `storage-existing` modes grant roles under
other names, as an administrator would.

Standard output from `run_az` stays private here, as in `azure.py`, and every
resource ID, principal ID and assignment name is redacted from Azure CLI errors.
Each check fails through `require`, so a failure prints its message alone.
"""

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from siteops.orchestrator import Orchestrator
from siteops.results import RunResult
from siteops.sanitize import site_name_for_output
from tests.integration.helpers.assertions import assert_output_exists, find_step
from tests.integration.helpers.azure import is_transient_az_failure, poll_az_observation, run_az

MODE_ENV = "E2E_ROLE_ASSIGNMENT_MODE"
MODES = ("managed", "skip-all", "storage-existing")
FEATURE = "aio.role-assignment-control/v1"

STORAGE_BLOB_DATA_CONTRIBUTOR = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
DEVICE_REGISTRY_ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
KEY_VAULT_SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
KEY_VAULT_READER = "21090545-7ca7-4776-b22c-e363652d74d2"
EVENT_HUBS_DATA_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"

# The Site parameter that skips each kind of grant, besides `skipAllRoleAssignments`.
_SKIPS = {
    "storage": "skipSchemaRegistryStorageRoleAssignments",
    "registry": "skipAioSchemaRegistryRoleAssignments",
    "vault": "skipSecretSyncKeyVaultRoleAssignments",
}

# Azure Resource Manager's guid() is a version 5 UUID in this namespace over its
# arguments joined by hyphens.
_ARM_GUID_NAMESPACE = uuid.UUID("11fb06fb-712d-4ddd-98c7-e71bbd588830")


def arm_guid(*parts: str) -> str:
    """The value of `guid(parts...)` in a template."""
    return str(uuid.uuid5(_ARM_GUID_NAMESPACE, "-".join(parts)))


def role_assignment_mode() -> str:
    """The run's mode, `managed` when the variable is unset or empty."""
    mode = os.environ.get(MODE_ENV, "").strip() or "managed"
    if mode not in MODES:
        raise ValueError(f"{MODE_ENV} must be one of: {', '.join(MODES)}.")
    return mode


def require(condition: bool, message: str) -> None:
    """Fail the check with `message` alone when `condition` is false.

    pytest explains a failed `assert` statement with both sides of its
    comparison and the repr of each object the expression reads, which can hold
    role assignment rows, principal IDs, scopes and account names, and test
    output reaches public logs. So each check computes its result first, and
    its message names only the Site, the role and counts.
    """
    __tracebackhide__ = True
    if not condition:
        raise AssertionError(message)


@dataclass(frozen=True)
class Grant:
    """One role the content assigns, and the name the content gives the assignment."""

    kind: str
    label: str
    scope: str
    principal_id: str
    role_id: str
    content_name: str

    @property
    def redact(self) -> tuple[str, ...]:
        return (self.scope, self.principal_id, self.content_name)


def install_grants(schema_registry: dict, storage_account: dict, aio_extension: dict) -> tuple[Grant, Grant]:
    """The storage and schema registry grants, from the `schema-registry` and `aio-instance` outputs."""
    registry_id = schema_registry["id"]
    container = storage_account["containerUrl"].rstrip("/").rsplit("/", 1)[1]
    container_id = f"{storage_account['id']}/blobServices/default/containers/{container}"
    principal = aio_extension["identityPrincipalId"]
    return (
        Grant("storage", "Storage Blob Data Contributor on the schema registry's storage container",
              container_id, schema_registry["principalId"], STORAGE_BLOB_DATA_CONTRIBUTOR,
              arm_guid(container_id, registry_id, STORAGE_BLOB_DATA_CONTRIBUTOR)),
        Grant("registry", "Azure Device Registry Administrator on the schema registry",
              registry_id, principal, DEVICE_REGISTRY_ADMINISTRATOR,
              arm_guid(registry_id, principal, DEVICE_REGISTRY_ADMINISTRATOR)),
    )


def vault_grants(vault_id: str, principal_id: str) -> tuple[Grant, Grant]:
    """The two Key Vault grants, from the `secretsync` outputs."""
    return tuple(
        Grant("vault", f"{label} on the Key Vault", vault_id, principal_id, role,
              arm_guid(vault_id, principal_id, role))
        for label, role in (("Key Vault Secrets User", KEY_VAULT_SECRETS_USER), ("Key Vault Reader", KEY_VAULT_READER))
    )


def event_hubs_grant(namespace_id: str, extension_id: str, principal_id: str) -> Grant:
    """The OPC UA solution sample's grant, named for the AIO extension rather than its principal."""
    return Grant("event-hubs", "Azure Event Hubs Data Sender on the sample's Event Hubs namespace",
                 namespace_id, principal_id, EVENT_HUBS_DATA_SENDER,
                 arm_guid(namespace_id, extension_id, EVENT_HUBS_DATA_SENDER))


def content_grants(grants, parameters: dict) -> list[Grant]:
    """The grants the content makes for a Site with these admitted parameters.

    A Site in any role assignment mode can set a skip, so the Site decides, not
    the mode. The OPC UA sample also skips its grant with `createRoleAssignment: false`.
    """
    if parameters.get("skipAllRoleAssignments") is True:
        return []
    return [
        grant for grant in grants
        if parameters.get(_SKIPS.get(grant.kind, "")) is not True
        and not (grant.kind == "event-hubs" and parameters.get("createRoleAssignment") is False)
    ]


def admitted_parameters(orchestrator: Orchestrator, site_name: str) -> dict:
    """The Site's parameters as the content receives them, each renamed setting under its new name."""
    return dict(orchestrator.admitted_site(orchestrator.load_site(site_name)).parameters)


def deployed_install_grants(result: RunResult, site_name: str) -> tuple[Grant, Grant]:
    registry = find_step(result, site_name, "schema-registry")
    return install_grants(
        assert_output_exists(registry, "schemaRegistry"),
        assert_output_exists(registry, "storageAccount"),
        assert_output_exists(find_step(result, site_name, "aio-instance"), "aioExtension"),
    )


def deployed_vault_grants(result: RunResult, site_name: str) -> tuple[Grant, Grant]:
    step = find_step(result, site_name, "secretsync")
    return vault_grants(
        assert_output_exists(step, "keyVaultResourceId"), assert_output_exists(step, "managedIdentityPrincipalId"),
    )


def deployed_event_hubs_grant(site_name: str, install: RunResult, sample: RunResult) -> Grant:
    """The sample's grant, with IDs in the casing Azure Resource Manager gave the AIO extension's ID.

    The sample forms both IDs from the deployment's resource group as Azure Resource
    Manager names it, which can differ in case from the Site's resourceGroup, and
    `guid()` compares exact text.
    """
    step = find_step(sample, site_name, "opc-ua-solution")
    extension = assert_output_exists(find_step(install, site_name, "aio-instance"), "aioExtension")
    return event_hubs_grant(
        *sample_ids(extension["id"], assert_output_exists(step, "eventHub")["namespace"],
                    assert_output_exists(step, "resolvedExtensionName")),
        extension["identityPrincipalId"],
    )


def sample_ids(extension_id: str, namespace: str, extension: str) -> tuple[str, str]:
    """The OPC UA sample's Event Hubs namespace ID and AIO extension ID, as its template forms them."""
    group = extension_id.split("/providers/", 1)[0]
    return (
        f"{group}/providers/Microsoft.EventHub/namespaces/{namespace}",
        f"{extension_id.rsplit('/', 1)[0]}/{extension}",
    )


def assert_content_names(grants: list[Grant], site_name: str) -> None:
    """Each grant has exactly one assignment, under the name the content gives it.

    A failure names the role and counts, never an ID or a name, since the
    message reaches public logs.
    """
    for grant in grants:
        rows = wait_for_assignment(grant)
        named = [row for row in rows if str(row.get("name", "")).casefold() == grant.content_name]
        require(len(rows) == 1 and len(named) == 1, (
            f"Site '{site_name_for_output(site_name)}': {grant.label} has {len(rows)} assignments, "
            f"{len(named)} under the name the content gives it. Expected exactly one, under that name."
        ))


def assignments_at(scope: str, *, timeout: float = 120) -> list[dict]:
    """Every role assignment made at exactly this scope, neither inherited nor below it."""
    proc = run_az(
        ["az", "role", "assignment", "list", "--scope", scope, "--fill-principal-name", "false",
         "--fill-role-definition-name", "false", "-o", "json"],
        timeout=timeout,
        redact=(scope,),
    )
    try:
        rows = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("The role assignment listing was not valid JSON.") from None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AssertionError("The role assignment listing was not a list of objects.")
    return [row for row in rows if str(row.get("scope", "")).casefold() == scope.casefold()]


def matching(rows: list[dict], grant: Grant) -> list[dict]:
    """The assignments of the grant's role to its principal."""
    return [
        row for row in rows
        if str(row.get("principalId", "")).casefold() == grant.principal_id.casefold()
        and str(row.get("roleDefinitionId", "")).rsplit("/", 1)[-1].casefold() == grant.role_id
    ]


def wait_for_assignment(grant: Grant, *, budget_seconds: float = 180, interval_seconds: float = 15) -> list[dict]:
    """The grant's assignments once at least one is listed, or an empty list when none is listed in time."""
    rows, _ = poll_az_observation(
        lambda timeout: matching(assignments_at(grant.scope, timeout=timeout), grant),
        budget_seconds=budget_seconds,
        interval_seconds=interval_seconds,
    )
    return rows or []


def assign(
    grant: Grant,
    name: str,
    *,
    budget_seconds: float = 300,
    interval_seconds: float = 15,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Assign the grant's role under `name`, as an administrator would after the deployment.

    A new identity can take minutes to reach the directory that Azure checks, so
    `PrincipalNotFound` is retried with transient failures. A retry repeats the
    same assignment name, which Azure accepts when an earlier attempt succeeded.
    No attempt starts at or runs past the budget's end, even when a wait ends
    late, and the last failure is raised instead.
    """
    deadline = clock() + budget_seconds
    last: RuntimeError | None = None
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise last or RuntimeError("The time to assign the role ended before the first attempt.")
        try:
            run_az(
                ["az", "role", "assignment", "create", "--assignee-object-id", grant.principal_id,
                 "--assignee-principal-type", "ServicePrincipal", "--role", grant.role_id,
                 "--scope", grant.scope, "--name", name, "-o", "none"],
                timeout=min(120.0, remaining),
                redact=(*grant.redact, name),
            )
            return
        except RuntimeError as error:
            retry = is_transient_az_failure(error) or "PrincipalNotFound" in str(error)
            if not retry or deadline - clock() <= interval_seconds:
                raise
            last = error
        sleep(interval_seconds)


def grant_stage(grants: list[Grant]) -> tuple[dict[str, list[dict]], dict[Grant, str | RuntimeError]]:
    """Read each grant's scope, then assign each role under a new name, as an administrator would.

    Every scope is read before the first grant, so the reads show what the
    deployments left. A failed grant is kept as its error, and the rest still run.
    """
    before = {scope: assignments_at(scope) for scope in dict.fromkeys(grant.scope for grant in grants)}
    granted: dict[Grant, str | RuntimeError] = {}
    for grant in grants:
        name = str(uuid.uuid4())
        try:
            assign(grant, name)
            granted[grant] = name
        except RuntimeError as error:
            granted[grant] = error
    return before, granted
