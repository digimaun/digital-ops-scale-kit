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


# --- Site renderer -----------------------------------------------------------------------------

RENDER_ENV = {
    "E2E_RESOURCE_GROUP": "rg-test", "E2E_CLUSTER_NAME": "cl-test", "E2E_AIO_RELEASE": "2609",
    "E2E_SITE_NAME": "e2e-unit-test", "E2E_SUBSCRIPTION": SUBSCRIPTION, "E2E_LOCATION": "eastus2",
    "E2E_ENABLE_SECRET_SYNC": "true", "E2E_OPCUA_MODE": "Stable",
}


@pytest.mark.parametrize("mode,skip", [
    (None, None), ("managed", None), ("skip-all", "skipAllRoleAssignments"),
    ("storage-existing", "skipStorageRoleAssignment"),
])
def test_the_rendered_site_carries_the_mode_skip_and_its_feature(tmp_path, mode, skip):
    values = render_e2e_site.compute_defaults({**RENDER_ENV, **({"E2E_ROLE_ASSIGNMENT_MODE": mode} if mode else {})})
    rendered = render_e2e_site.render(TEMPLATE, values)
    document = yaml.safe_load(rendered)
    skips = {key for key in document["parameters"] if key.startswith("skip")}
    assert skips == ({skip} if skip else set())
    assert document.get("requiredFeatures") == ([FEATURE] if skip else None)
    (tmp_path / "e2e-unit-test.yaml").write_text(rendered, encoding="utf-8")
    orchestrator = Orchestrator(WORKSPACE, extra_trusted_sites_dirs=[tmp_path])
    site = orchestrator.load_site("e2e-unit-test")
    result = orchestrator.validate(WORKSPACE / "manifests" / "aio-install" / "manifest.yaml", sites=[site])
    assert result.diagnostics == ()
    if skip:
        assert site.parameters[skip] is True


def test_the_renderer_refuses_an_unknown_role_mode():
    with pytest.raises(RuntimeError, match="E2E_ROLE_ASSIGNMENT_MODE"):
        render_e2e_site.compute_defaults({**RENDER_ENV, "E2E_ROLE_ASSIGNMENT_MODE": "skip-some"})


# --- The live checks, given recorded observations ----------------------------------------------

def _live_module():
    from tests.integration import test_role_assignment_modes

    return test_role_assignment_modes


def _grants():
    return [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity"),
            roles.event_hubs_grant("namespace", "extension", "extension-principal")]


def test_the_skip_all_zero_check_fails_on_any_assignment_at_any_scope():
    live = _live_module().TestSkipAllRoleAssignments()
    grants = _grants()
    empty = {grant.scope: [] for grant in grants}
    live.test_no_role_is_assigned_at_any_scope({"plant": (grants, empty, {})})
    for grant in grants:
        before = {**empty, grant.scope: [{"name": "made-by-content"}]}
        with pytest.raises(AssertionError) as raised:
            live.test_no_role_is_assigned_at_any_scope({"plant": (grants, before, {})})
        assert grant.label in str(raised.value)


def test_the_skip_all_grant_check_needs_only_the_stage_assignment(monkeypatch):
    module = _live_module()
    live = module.TestSkipAllRoleAssignments()
    grants = _grants()
    granted = {grant: str(uuid.uuid4()) for grant in grants}
    listed = {grant.scope + grant.role_id: [{"name": granted[grant]}] for grant in grants}
    monkeypatch.setattr(module, "wait_for_assignment", lambda grant: listed[grant.scope + grant.role_id])
    live.test_the_grant_stage_assigns_every_role({"plant": (grants, {}, granted)})
    listed[grants[1].scope + grants[1].role_id].append({"name": grants[1].content_name})
    with pytest.raises(AssertionError, match="Expected only the stage's own"):
        live.test_the_grant_stage_assigns_every_role({"plant": (grants, {}, granted)})
    with pytest.raises(AssertionError, match="could not assign"):
        live.test_the_grant_stage_assigns_every_role(
            {"plant": (grants, {}, {**granted, grants[0]: RuntimeError("AuthorizationFailed")})})


def test_the_saved_site_check_reads_the_file_in_the_extra_site_directory(tmp_path, monkeypatch):
    live = _live_module().TestSkipAllRoleAssignments()
    monkeypatch.setenv(roles.MODE_ENV, "skip-all")
    monkeypatch.setenv("SITEOPS_EXTRA_SITES_DIRS", str(tmp_path))
    result = type("Result", (), {"sites": (type("Site", (), {"target": "plant"})(),)})()
    document = {"requiredFeatures": [FEATURE], "parameters": {"skipAllRoleAssignments": True},
                "properties": {"deployOptions": {"enableSecretSync": True}}}
    (tmp_path / "plant.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    live.test_the_saved_site_lists_the_feature_beside_the_skip(result)
    for broken in ({"requiredFeatures": []}, {"parameters": {"skipAllRoleAssignments": False}}):
        (tmp_path / "plant.yaml").write_text(yaml.safe_dump({**document, **broken}), encoding="utf-8")
        with pytest.raises(AssertionError):
            live.test_the_saved_site_lists_the_feature_beside_the_skip(result)
    monkeypatch.setenv(roles.MODE_ENV, "managed")
    with pytest.raises(pytest.skip.Exception):
        live.test_the_saved_site_lists_the_feature_beside_the_skip(result)


def _storage_stage(before, assignment, after_names, status="succeeded"):
    from siteops.results import OperationStatus, RunStatus

    grant = roles.install_grants(*_install_outputs())[0]
    step = type("Step", (), {"identity": type("Identity", (), {"step": "schema-registry"})(),
                             "status": OperationStatus(status)})()
    site = type("Site", (), {"target": "plant", "operations": (step,)})()
    redeploy = type("Result", (), {"status": RunStatus(status), "sites": (site,)})()
    return {"plant": (grant, before, assignment)}, redeploy, {"plant": [{"name": name} for name in after_names]}


def test_the_storage_existing_checks_need_one_assignment_under_another_name():
    live = _live_module().TestStorageExistingRoleAssignment()
    foreign = str(uuid.uuid4())
    stage = _storage_stage([], foreign, [foreign])
    live.test_the_skipped_install_assigned_no_storage_role(stage)
    live.test_the_redeploy_with_the_skip_succeeds(stage)
    live.test_only_the_assignment_under_another_name_remains(stage)
    content = roles.install_grants(*_install_outputs())[0].content_name
    with pytest.raises(AssertionError, match="despite skipStorageRoleAssignment"):
        live.test_the_skipped_install_assigned_no_storage_role(_storage_stage([{"name": content}], foreign, [foreign]))
    with pytest.raises(AssertionError):
        live.test_the_redeploy_with_the_skip_succeeds(_storage_stage([], foreign, [foreign], status="failed"))
    for names in ([], [foreign, content], [content]):
        with pytest.raises(AssertionError, match="Expected only the one granted under another name"):
            live.test_only_the_assignment_under_another_name_remains(_storage_stage([], foreign, names))
    refused = _storage_stage([], RuntimeError("AuthorizationFailed"), [])
    for check in (live.test_the_redeploy_with_the_skip_succeeds, live.test_only_the_assignment_under_another_name_remains):
        with pytest.raises(AssertionError, match="granted under another name"):
            check(refused)
