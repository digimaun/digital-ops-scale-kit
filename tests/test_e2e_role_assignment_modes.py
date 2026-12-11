"""The E2E role assignment modes, checked without Azure.

The live cells deploy only on an approved dispatch. These tests hold the parts
that decide what such a run does: the integration helpers that name and grant
roles, the Site renderer, the workflow's input checks, jobs and steps, and the
warning that a Site with the earlier vault skip name gets on both CI platforms.
"""

import importlib.util
import json
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

from siteops.orchestrator import Orchestrator
from tests.integration.helpers import roles
from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "workspaces" / "iot-operations"
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-test.yaml"
TEMPLATE = ROOT / "tests" / "e2e" / "sites" / "e2e-test.yaml.tmpl"
FEATURE = "aio.role-assignment-control/v1"
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-Plant"
SKIP_ALL_PHASES = ("aio-install", "enable-secretsync", "sync-secrets", "opc-ua-solution")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_e2e_site = _load("render_e2e_site_roles", ROOT / "scripts" / "render-e2e-site.py")
render_output = _load("render_siteops_output_roles", ROOT / "scripts" / "render-siteops-output.py")


def _workflow() -> dict:
    return cached_safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step(job: str, name: str) -> dict:
    return next(step for step in _workflow()["jobs"][job]["steps"] if step.get("name") == name)


# --- Integration helpers -----------------------------------------------------------------------

def test_arm_guid_matches_values_that_bicep_computed():
    # From `az bicep snapshot` of `guid(a)` and `guid(a, b, c)` with these arguments.
    container = ("/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-E2e/providers/"
                 "Microsoft.Storage/storageAccounts/st1/blobServices/default/containers/schemas")
    assert roles.arm_guid(container) == "342eb39a-a1cb-5a72-aca0-cec4e00df8f1"
    assert roles.arm_guid(container, "Ünïcode-ß", roles.STORAGE_BLOB_DATA_CONTRIBUTOR) == (
        "4a309fb0-b8f9-5a94-8eb2-715d864306b1"
    )


def _install_outputs():
    registry = {"id": f"{GROUP}/providers/Microsoft.DeviceRegistry/schemaRegistries/plant-registry",
                "principalId": "registry-principal"}
    storage = {"id": f"{GROUP}/providers/Microsoft.Storage/storageAccounts/srjhb72ynxgvobw",
               "containerUrl": "https://srjhb72ynxgvobw.blob.core.windows.net/schemas"}
    extension = {"identityPrincipalId": "extension-principal"}
    return registry, storage, extension


def test_install_grants_use_the_template_scopes_principals_and_names():
    storage, registry = roles.install_grants(*_install_outputs())
    container = f"{GROUP}/providers/Microsoft.Storage/storageAccounts/srjhb72ynxgvobw/blobServices/default/containers/schemas"
    assert (storage.kind, storage.scope, storage.principal_id, storage.role_id) == (
        "storage", container, "registry-principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR,
    )
    # The name `az bicep snapshot` gives the container grant for this registry in this group.
    assert storage.content_name == "123b59e5-f8f1-5e30-b781-d0d6761a8de8"
    assert (registry.kind, registry.scope, registry.principal_id, registry.role_id) == (
        "registry", f"{GROUP}/providers/Microsoft.DeviceRegistry/schemaRegistries/plant-registry",
        "extension-principal", roles.DEVICE_REGISTRY_ADMINISTRATOR,
    )
    assert registry.content_name == roles.arm_guid(registry.scope, "extension-principal",
                                                   roles.DEVICE_REGISTRY_ADMINISTRATOR)


@pytest.mark.parametrize("parameters,kinds", [
    ({}, ["storage", "registry", "vault", "vault", "event-hubs"]),
    ({"skipAllRoleAssignments": False, "skipStorageRoleAssignment": False}, [
        "storage", "registry", "vault", "vault", "event-hubs"]),
    ({"skipStorageRoleAssignment": True}, ["registry", "vault", "vault", "event-hubs"]),
    ({"skipSchemaRegistryRoleAssignment": True}, ["storage", "vault", "vault", "event-hubs"]),
    ({"skipKeyVaultRoleAssignments": True}, ["storage", "registry", "event-hubs"]),
    ({"skipKeyVaultRoleAssignments": None}, ["storage", "registry", "vault", "vault", "event-hubs"]),
    ({"createRoleAssignment": False}, ["storage", "registry", "vault", "vault"]),
    ({"skipAllRoleAssignments": True}, []),
])
def test_a_site_skip_leaves_its_grants_to_someone_else(parameters, kinds):
    grants = [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity"),
              roles.event_hubs_grant("namespace", "extension", "extension-principal")]
    assert [grant.kind for grant in roles.content_grants(grants, parameters)] == kinds


def test_the_earlier_vault_skip_name_reaches_the_grant_check_under_its_new_name(tmp_path):
    (tmp_path / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SUBSCRIPTION,
        "resourceGroup": "rg-plant", "location": "eastus2",
        "parameters": {"clusterName": "arc-plant", "skipRoleAssignments": True},
    }), encoding="utf-8")
    parameters = roles.admitted_parameters(Orchestrator(WORKSPACE, extra_trusted_sites_dirs=[tmp_path]), "plant")
    assert roles.content_grants(roles.vault_grants("vault", "identity"), parameters) == []


@pytest.mark.parametrize("value,expected", [(None, "managed"), ("", "managed"), (" skip-all ", "skip-all"),
                                            ("storage-existing", "storage-existing")])
def test_the_role_assignment_mode_defaults_to_managed(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(roles.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(roles.MODE_ENV, value)
    assert roles.role_assignment_mode() == expected


def test_an_unknown_role_assignment_mode_is_refused(monkeypatch):
    monkeypatch.setenv(roles.MODE_ENV, "skip-some")
    with pytest.raises(ValueError, match="managed, skip-all, storage-existing"):
        roles.role_assignment_mode()


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def test_assignments_are_read_at_exactly_the_scope(monkeypatch):
    scope = f"{GROUP}/providers/Microsoft.KeyVault/vaults/kvaio"
    rows = [
        {"name": "a", "scope": scope.upper(), "principalId": "P", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "b", "scope": GROUP, "principalId": "p", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "c", "scope": f"{scope}/secrets/s", "principalId": "p",
         "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "d", "scope": scope, "principalId": "other", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "e", "scope": scope, "principalId": "p", "roleDefinitionId": f"/x/{roles.KEY_VAULT_SECRETS_USER}"},
    ]
    calls = []
    monkeypatch.setattr(roles, "run_az", lambda args, **kwargs: calls.append((args, kwargs)) or _completed(
        json.dumps(rows)))
    found = roles.assignments_at(scope)
    assert [row["name"] for row in found] == ["a", "d", "e"]
    (args, kwargs), = calls
    assert args[:4] == ["az", "role", "assignment", "list"] and args[args.index("--scope") + 1] == scope
    assert scope in kwargs["redact"]
    reader = roles.Grant("vault", "Key Vault Reader", scope, "p", roles.KEY_VAULT_READER, "n")
    assert [row["name"] for row in roles.matching(found, reader)] == ["a"]


@pytest.mark.parametrize("stdout", ["not json", '{"value": []}', "[1]"])
def test_an_unreadable_listing_fails_without_its_text(monkeypatch, stdout):
    monkeypatch.setattr(roles, "run_az", lambda args, **kwargs: _completed(stdout))
    with pytest.raises(AssertionError) as raised:
        roles.assignments_at("scope")
    assert stdout not in str(raised.value)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("failure", ["PrincipalNotFound: the principal does not exist", "Too Many Requests"])
def test_a_grant_retries_until_the_principal_is_found(monkeypatch, failure):
    attempts = []

    def run_az(args, **kwargs):
        attempts.append(args)
        if len(attempts) < 3:
            raise RuntimeError(f"az role failed (exit 1): {failure}")
        return _completed("")

    monkeypatch.setattr(roles, "run_az", run_az)
    clock = _Clock()
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    roles.assign(grant, "granted", clock=clock, sleep=clock.sleep)
    assert len(attempts) == 3 and clock.now == 30
    assert all(args[args.index("--name") + 1] == "granted" for args in attempts)
    assert attempts[0][attempts[0].index("--assignee-principal-type") + 1] == "ServicePrincipal"


def test_a_grant_raises_other_failures_and_stops_at_its_budget(monkeypatch):
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    attempts = []

    def refused(args, **kwargs):
        attempts.append(args)
        raise RuntimeError("az role failed (exit 1): RoleAssignmentExists")

    monkeypatch.setattr(roles, "run_az", refused)
    clock = _Clock()
    with pytest.raises(RuntimeError, match="RoleAssignmentExists"):
        roles.assign(grant, "granted", clock=clock, sleep=clock.sleep)
    assert len(attempts) == 1

    def missing(args, **kwargs):
        attempts.append(args)
        raise RuntimeError("az role failed (exit 1): PrincipalNotFound")

    attempts.clear()
    monkeypatch.setattr(roles, "run_az", missing)
    with pytest.raises(RuntimeError, match="PrincipalNotFound"):
        roles.assign(grant, "granted", budget_seconds=60, clock=clock, sleep=clock.sleep)
    assert len(attempts) == 4


def test_the_grant_stage_reads_every_scope_before_its_first_grant(monkeypatch):
    calls = []

    def run_az(args, **kwargs):
        calls.append(args[3])
        if args[3] == "create" and args[args.index("--role") + 1] == roles.KEY_VAULT_READER:
            raise RuntimeError("az role failed (exit 1): AuthorizationFailed")
        return _completed("[]")

    monkeypatch.setattr(roles, "run_az", run_az)
    grants = [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity")]
    before, granted = roles.grant_stage(grants)
    assert before == {grant.scope: [] for grant in grants}
    assert calls == ["list", "list", "list", "create", "create", "create", "create"]
    assert isinstance(granted[grants[3]], RuntimeError)
    names = [granted[grant] for grant in grants[:3]]
    assert len(set(names)) == 3 and not {grant.content_name for grant in grants} & set(names)
    assert all(str(uuid.UUID(name)) == name for name in names)


@pytest.mark.parametrize("names,passes", [
    (["content"], True), (["CONTENT"], True), ([], False), (["other"], False), (["content", "other"], False),
])
def test_content_names_need_exactly_one_assignment_under_the_content_name(monkeypatch, names, passes):
    grant = roles.Grant("registry", "Azure Device Registry Administrator on the schema registry",
                        "/subscriptions/private-scope", "private-principal", roles.DEVICE_REGISTRY_ADMINISTRATOR,
                        "content")
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: [{"name": name} for name in names])
    if passes:
        roles.assert_content_names([grant], "plant")
        return
    with pytest.raises(AssertionError) as raised:
        roles.assert_content_names([grant], "plant")
    message = str(raised.value)
    assert grant.label in message and f"has {len(names)} assignments" in message
    assert all(private not in message for private in ("private-scope", "private-principal", "content'"))
