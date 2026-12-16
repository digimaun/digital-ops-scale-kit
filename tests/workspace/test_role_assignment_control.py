"""Role assignment control: every grant the content creates, and the Site settings that skip it."""

import dataclasses
import itertools
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from siteops.content_interface import local_interface_path, read_content_interface
from siteops.models import DeploymentStep, Manifest
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanDisposition,
    PlanIntent,
    PlanStatus,
    resolve_plan_value,
)
from siteops.site_admission import site_near_misses
from tests.integration.helpers import roles
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.test_aio_extension_settings import _session
from tests.workspace.test_aio_upgrade_paths import _bicep, _snapshot, _snapshot_document

FEATURE = "aio.role-assignment-control/v1"
SKIPS = ("skipAllRoleAssignments", "skipSchemaRegistryStorageRoleAssignments",
         "skipAioSchemaRegistryRoleAssignments", "skipSecretSyncKeyVaultRoleAssignments")
STORAGE = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
READER = "21090545-7ca7-4776-b22c-e363652d74d2"
DATA_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CONFLICT = "Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments, not both with different values."
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> Path:
    """A copy of the templates and the OPC UA sample, so snapshots write nothing into the workspace."""
    root = tmp_path_factory.mktemp("role-assignment-control")
    shutil.copytree(WORKSPACE_PATH / "templates", root / "templates")
    shutil.copytree(WORKSPACE_PATH / "samples" / "opc-ua-solution", root / "samples" / "opc-ua-solution")
    return root


def _roles(root: Path, name: str, template: str, parameters: dict) -> list[str]:
    document = _snapshot_document(root, name, template, parameters)
    return sorted(
        GUID.findall(resource["properties"]["roleDefinitionId"])[-1]
        for resource in document["predictedResources"]
        if resource["type"] == "Microsoft.Authorization/roleAssignments"
    )


def _skips(**values):
    """Template parameters for the skips that are set, leaving out the ones that are None."""
    return {name: value for name, value in values.items() if value is not None}


@pytest.mark.parametrize("skip_all,skip_storage", itertools.product([False, True], [False, True]))
def test_the_storage_grant_follows_its_skips(templates, skip_all, skip_storage):
    roles = _roles(templates, f"storage-{skip_all}-{skip_storage}", "templates/deps/schema-registry.bicep", {
        "schemaRegistryName": "plant-registry",
        **_skips(skipAllRoleAssignments=skip_all, skipSchemaRegistryStorageRoleAssignments=skip_storage),
    })
    assert roles == ([] if skip_all or skip_storage else [STORAGE])


@pytest.mark.parametrize("skip_all,skip_registry", itertools.product([False, True], [False, True]))
def test_the_schema_registry_grant_follows_its_skips(templates, skip_all, skip_registry):
    roles = _roles(templates, f"registry-{skip_all}-{skip_registry}", "templates/deps/schema-registry-role.bicep", {
        "schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa",
        **_skips(skipAllRoleAssignments=skip_all, skipAioSchemaRegistryRoleAssignments=skip_registry),
    })
    assert roles == ([] if skip_all or skip_registry else [ADMINISTRATOR])


VAULT = {
    "aioInstanceName": "aio", "customLocationName": "cl", "customLocationNamespace": "azure-iot-operations",
    "customLocationId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                        "Microsoft.ExtendedLocation/customLocations/cl",
    "connectedClusterName": "arc", "oidcIssuerUrl": "https://issuer.example/", "instanceLocation": "eastus",
    "schemaRegistryResourceId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                                "Microsoft.DeviceRegistry/schemaRegistries/sr",
    "aioApiVersion": "2025-10-01",
}


@pytest.mark.parametrize("skip_all,new,old", itertools.product([None, True], [None, True, False], [None, True, False]))
def test_the_vault_grants_follow_both_names_and_refuse_a_disagreement(templates, skip_all, new, old):
    name = f"vault-{skip_all}-{new}-{old}"
    parameters = {**VAULT, **_skips(skipAllRoleAssignments=skip_all, skipSecretSyncKeyVaultRoleAssignments=new,
                                    skipRoleAssignments=old)}
    if new is not None and old is not None and new != old:
        # The disagreement fails even when the global skip would skip the grants anyway.
        result = _snapshot(templates, name, "templates/secretsync/enable-secretsync.bicep", parameters)
        assert result.returncode != 0 and CONFLICT in result.stderr
        return
    skipped = skip_all or (new if new is not None else old if old is not None else False)
    roles = _roles(templates, name, "templates/secretsync/enable-secretsync.bicep", parameters)
    assert roles == ([] if skipped else sorted([SECRETS_USER, READER]))


@pytest.mark.parametrize("create,skip_all", itertools.product([True, False], [False, True]))
def test_the_sample_grant_follows_its_option_and_the_global_skip(templates, create, skip_all):
    roles = _roles(templates, f"sample-{create}-{skip_all}", "samples/opc-ua-solution/template.bicep", {
        "clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns",
        **_skips(createRoleAssignment=create, skipAllRoleAssignments=skip_all),
    })
    assert roles == ([DATA_SENDER] if create and not skip_all else [])


# A Site that writes the old name as null reaches the vault template as an explicit null under the new name.
EXPLICIT_NULL = "explicit null"


@pytest.mark.parametrize("new,old,skipped", [
    (EXPLICIT_NULL, None, False), (None, EXPLICIT_NULL, False), (EXPLICIT_NULL, EXPLICIT_NULL, False),
    (EXPLICIT_NULL, True, True), (False, EXPLICIT_NULL, False), (True, EXPLICIT_NULL, True),
])
def test_an_explicit_null_reads_as_unset_on_the_vault(templates, new, old, skipped):
    parameters = dict(VAULT)
    for name, value in (("skipSecretSyncKeyVaultRoleAssignments", new), ("skipRoleAssignments", old)):
        if value is not None:
            parameters[name] = None if value == EXPLICIT_NULL else value
    roles = _roles(templates, f"vault-null-{new}-{old}".replace(" ", "-"),
                   "templates/secretsync/enable-secretsync.bicep", parameters)
    assert roles == ([] if skipped else sorted([SECRETS_USER, READER]))


def test_the_interface_lists_each_skip_and_the_renamed_vault_skip(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    assert interface.listed_paths == {f"parameters.{name}": (FEATURE, False) for name in SKIPS}
    assert [(item.path, item.replacement) for item in interface.renamed] == [
        ("parameters.skipRoleAssignments", "parameters.skipSecretSyncKeyVaultRoleAssignments"),
    ]


ENTRY_TYPES = {bool: "boolean", str: "string", int: "integer"}


def test_entry_input_rows_name_and_type_each_listed_setting_as_the_interface_does(workspace):
    """Every listed setting has a row in an entry that lists inputs, with its neutral value's type. A row for a
    role assignment skip names a listed setting, never a renamed one or a near miss."""
    interface = read_content_interface(local_interface_path(workspace))
    renamed = {item.path for item in interface.renamed}
    rows: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(workspace.rglob("entry.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for row in document.get("inputs") or ():
            field = row["field"]
            assert field not in renamed, (path, field)
            if field in interface.listed_paths or re.fullmatch(r"parameters\.skip\w*RoleAssignments?", field):
                rows.setdefault(field, []).append((path.relative_to(workspace).as_posix(), row["type"]))
    assert set(rows) == set(interface.listed_paths)
    for field, found in rows.items():
        expected = ENTRY_TYPES[type(interface.listed_paths[field][1])]
        assert all(kind == expected for _, kind in found), (field, found)


def test_a_singular_skip_name_suggests_the_plural_one(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    site = dataclasses.replace(Orchestrator(workspace).load_site("munich-dev"), parameters={
        "clusterName": "arc", **{name.removesuffix("s"): True for name in SKIPS},
    })
    messages = site_near_misses(site, interface, frozenset({"clusterName"}))
    assert sorted(messages) == sorted(
        f"Site 'munich-dev' sets parameters.{name.removesuffix('s')}, which no template accepts. "
        f"Did you mean parameters.{name}?" for name in SKIPS
    )


def _run_templates(workspace: Path) -> set[Path]:
    """The templates that the workspace's manifests deploy."""
    found = set()
    for path in workspace.rglob("*.yaml"):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("kind") != "Manifest":
            continue
        manifest = Manifest.from_file(path, workspace_root=workspace)
        found.update(workspace / step.template for step in manifest.steps if getattr(step, "template", None))
    return found


def test_each_listed_and_renamed_setting_is_a_parameter_of_a_deployed_template(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    declared = {
        name for template in _run_templates(workspace) if template.suffix == ".bicep"
        for name in re.findall(r"^param (\w+) ", template.read_text(encoding="utf-8"), re.MULTILINE)
    }
    for path in (*interface.listed_paths, *(item.path for item in interface.renamed)):
        container, name = path.split(".")
        assert container == "parameters" and name in declared, path


_ROLE_RESOURCE = re.compile(r"^resource \w+ 'Microsoft\.Authorization/roleAssignments@[^']+' = (.*)$", re.MULTILINE)
_MODULE = re.compile(r"^module \w+ '([^']+)' = (?:if \((.+?)\) )?\{", re.MULTILINE)


def _variable(text: str, name: str) -> str:
    """Return a variable's definition, which continues on indented lines."""
    match = re.search(rf"^var {name} =(.*(?:\n[ \t]+.*)*)", text, re.MULTILINE)
    return match.group(1) if match else ""


def test_every_role_assignment_in_the_workspace_follows_the_global_skip(workspace):
    files = {path: path.read_text(encoding="utf-8") for path in workspace.rglob("*.bicep")}
    callers: dict[Path, list[tuple[Path, str | None]]] = {}
    for path, text in files.items():
        for module, condition in _MODULE.findall(text):
            callers.setdefault((path.parent / module).resolve(), []).append((path, condition or None))
    checked = 0
    for path, text in files.items():
        for declaration in _ROLE_RESOURCE.findall(text):
            checked += 1
            if declaration.startswith("if ("):
                assert "skipAllRoleAssignments" in declaration, (path, declaration)
                continue
            # A role assignment without its own condition sits in a module that every caller deploys only
            # when the global skip is false.
            assert callers.get(path.resolve()), path
            for caller, condition in callers[path.resolve()]:
                assert condition, (caller, path)
                names = re.findall(r"\w+", condition)
                assert "skipAllRoleAssignments" in names or any(
                    "skipAllRoleAssignments" in _variable(files[caller], name) for name in names
                ), (caller, condition)
    assert checked == 5


def _setup_section() -> str:
    text = (WORKSPACE_PATH.parents[1] / "docs" / "ci-cd-setup.md").read_text(encoding="utf-8")
    start = text.index("\n## Azure roles\n")
    return text[start:text.index("\n## ", start + 1)]


def test_the_setup_guide_lists_exactly_the_roles_the_content_assigns(templates):
    """The guide's table names the roles that the core templates and the OPC UA sample assign with no skip
    set, the sample's row by the sample, and both role lists of its example condition name the core roles."""
    core = {
        *_roles(templates, "guide-storage", "templates/deps/schema-registry.bicep",
                {"schemaRegistryName": "plant-registry"}),
        *_roles(templates, "guide-registry", "templates/deps/schema-registry-role.bicep",
                {"schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa"}),
        *_roles(templates, "guide-vault", "templates/secretsync/enable-secretsync.bicep", VAULT),
    }
    sample = set(_roles(templates, "guide-sample", "samples/opc-ua-solution/template.bicep", {
        "clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns",
    }))
    section = _setup_section()
    rows = re.findall(r"^\| [^|]+ \| `([0-9a-f-]{36})` \| ([^|]+) \|", section, re.MULTILINE)
    assert {role for role, _ in rows} == core | sample
    assert {role for role, writer in rows if writer.startswith("The OPC UA solution sample")} == sample
    assert core == {STORAGE, ADMINISTRATOR, SECRETS_USER, READER} and sample == {DATA_SENDER}
    conditions = re.findall(r"GuidEquals \{([^}]*)\}", section)
    assert len(conditions) == 2
    assert all({item.strip() for item in condition.split(",")} == core for condition in conditions)


def _project(tmp_path: Path, site: dict, fleet: dict | None = None) -> Path:
    project = tmp_path / "project"
    (project / "sites").mkdir(parents=True)
    if fleet is not None:
        (project / "sites" / "fleet.yaml").write_text(yaml.safe_dump(
            {"apiVersion": "siteops/v1", "kind": "SiteTemplate", **fleet}), encoding="utf-8")
    (project / "sites" / f"{site['name']}.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
    return project


def _site(**fields) -> dict:
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SUBSCRIPTION,
        "resourceGroup": "rg-existing", "location": "eastus",
        "properties": {"aioRelease": "2609", "deployOptions": {
            "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": False, "enableCertManager": True,
        }},
        **fields,
    }


@pytest.mark.parametrize("skip", SKIPS)
def test_a_configured_skip_needs_the_feature(workspace, tmp_path, skip):
    for features, codes in (([], ["content.site-feature-undeclared"]), ([FEATURE], [])):
        project = _project(tmp_path / str(bool(features)), _site(
            parameters={"clusterName": "existing-arc", skip: True},
            **({"requiredFeatures": features} if features else {}),
        ))
        result = Orchestrator(workspace, site_config_root=project).validate(
            workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant",
        )
        assert [diagnostic.code for diagnostic in result.diagnostics] == codes


def test_the_earlier_vault_skip_keeps_working_without_the_feature(workspace, tmp_path, caplog):
    project = _project(tmp_path, _site(parameters={"clusterName": "existing-arc", "skipRoleAssignments": True}))
    orchestrator = Orchestrator(workspace, site_config_root=project)
    result = orchestrator.validate(workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant")
    assert result.diagnostics == ()
    admitted = orchestrator.admitted_site(orchestrator.load_site("plant"))
    assert admitted.parameters == {"clusterName": "existing-arc", "skipSecretSyncKeyVaultRoleAssignments": True}
    assert "sites/plant.yaml sets parameters.skipRoleAssignments, renamed parameters.skipSecretSyncKeyVaultRoleAssignments." in (
        caplog.text
    )


def _planned_skips(workspace, tmp_path, monkeypatch, manifest: str, parameters: dict, *, secret_sync=False,
                   features=(FEATURE,)) -> dict:
    """Plan a manifest for a workspace Site with the given parameters, and return each step's skip values."""
    session = _session(tmp_path)
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("No real tools")))
    orchestrator = Orchestrator(workspace)
    base = orchestrator.load_site("munich-dev")
    properties = {**base.properties, "deployOptions": {**base.properties["deployOptions"],
                                                       "enableSecretSync": secret_sync}}
    site = dataclasses.replace(base, parameters={**base.parameters, **parameters}, properties=properties,
                               required_features=features, _layers=())
    path = workspace / manifest
    # The OPC UA sample's kubectl step needs a real tool, and reads no skip.
    selected = Manifest.from_file(path, workspace_root=workspace)
    selected.steps[:] = [step for step in selected.steps if isinstance(step, DeploymentStep)]
    result = orchestrator.build_plan(path, sites=[site], intent=PlanIntent.EXECUTABLE, manifest=selected)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    found = {}
    for operation in result.plan.targets[0].operations:
        if operation.disposition is not PlanDisposition.EXECUTE or not isinstance(
            operation.details, DeploymentOperation,
        ):
            continue
        values = {
            entry.key.value: resolve_plan_value(entry.value, {}) for entry in operation.details.parameters.entries
            if isinstance(entry.key, LiteralValue) and entry.key.value.startswith("skip")
        }
        if values:
            found[operation.identity.step] = values
    return found


@pytest.mark.parametrize("manifest,parameters,secret_sync,features,expected", [
    pytest.param("manifests/aio-install/manifest.yaml",
                 {"skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True,
                  "skipSecretSyncKeyVaultRoleAssignments": True}, True, (FEATURE,),
                 {"schema-registry": {"skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True},
                  "schema-registry-role": {"skipAllRoleAssignments": True},
                  "secretsync": {"skipAllRoleAssignments": True, "skipSecretSyncKeyVaultRoleAssignments": True}},
                 id="install with Secret Sync"),
    pytest.param("manifests/aio-install/manifest.yaml", {"skipAioSchemaRegistryRoleAssignments": True}, False,
                 (FEATURE,), {"schema-registry-role": {"skipAioSchemaRegistryRoleAssignments": True}},
                 id="install, registry skip"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipAllRoleAssignments": True}, True, (FEATURE,),
                 {"secretsync": {"skipAllRoleAssignments": True}}, id="secretsync, global skip"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipRoleAssignments": True}, True, (),
                 {"secretsync": {"skipSecretSyncKeyVaultRoleAssignments": True}}, id="secretsync, earlier name"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipRoleAssignments": None}, True, (),
                 {"secretsync": {"skipSecretSyncKeyVaultRoleAssignments": None}}, id="secretsync, earlier name null"),
    pytest.param("samples/opc-ua-solution/manifest.yaml", {"skipAllRoleAssignments": True}, False, (FEATURE,),
                 {"opc-ua-solution": {"skipAllRoleAssignments": True}}, id="OPC UA sample, global skip"),
])
def test_each_skip_reaches_the_steps_whose_templates_read_it(workspace, tmp_path, monkeypatch, manifest, parameters,
                                                             secret_sync, features, expected):
    """A planned step carries exactly the skips its template declares, and the earlier vault name arrives
    under the new one only, null included."""
    assert _planned_skips(workspace, tmp_path, monkeypatch, manifest, parameters, secret_sync=secret_sync,
                          features=features) == expected


def test_the_setup_guide_names_every_skip_and_how_to_find_each_principal():
    section = " ".join(_setup_section().split())
    for name in (*SKIPS, "skipRoleAssignments", "requiredFeatures", FEATURE, "RoleAssignmentExists"):
        assert name in section, name
    for command in ("az resource show", "az k8s-extension list", "az identity list", "az keyvault list",
                    "az eventhubs namespace list", "az role assignment create", "az role assignment list"):
        assert command in section, command

# The live managed check names each assignment with tests/integration/helpers/roles.py. A snapshot in a
# fixed group lets Bicep evaluate the same names, so the helper cannot drift from a template.
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-Plant"
PRINCIPAL = "00000000-0000-0000-0000-0000000000aa"
# The AIO extension's ID as aio-instance reports it. The sample names its own extension.
EXTENSION = (f"{GROUP}/providers/Microsoft.Kubernetes/connectedClusters/arc"
             "/providers/Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abc12")


def _in_group(root: Path, name: str, template: str, parameters: dict) -> list[dict]:
    lines = [f"using '{template}'", *(f"param {key} = {_bicep(value)}" for key, value in parameters.items())]
    (root / f"{name}.bicepparam").write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = subprocess.run(
        [az_path(), "bicep", "snapshot", "--file", str(root / f"{name}.bicepparam"), "--subscription-id",
         SUBSCRIPTION, "--resource-group", "rg-Plant", "--location", "eastus"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=root,
    )
    assert result.returncode == 0, result.stderr
    return json.loads((root / f"{name}.snapshot.json").read_text(encoding="utf-8"))["predictedResources"]


def _names(resources: list[dict]) -> dict[str, str]:
    return {
        GUID.findall(resource["properties"]["roleDefinitionId"])[-1]: resource["name"]
        for resource in resources if resource["type"] == "Microsoft.Authorization/roleAssignments"
    }


def test_the_integration_helpers_name_each_assignment_as_the_templates_do(templates):
    resources = _in_group(templates, "names-storage", "templates/deps/schema-registry.bicep",
                          {"schemaRegistryName": "plant-registry"})
    account = next(item for item in resources if item["type"] == "Microsoft.Storage/storageAccounts")
    registry = next(item for item in resources if item["type"] == "Microsoft.DeviceRegistry/schemaRegistries")
    storage, schema_registry = roles.install_grants(
        {"id": registry["id"], "principalId": "unused"},
        {"id": account["id"], "containerUrl": f"https://{account['name']}.blob.core.windows.net/schemas"},
        {"identityPrincipalId": PRINCIPAL},
    )
    assert _names(resources) == {STORAGE: storage.content_name}
    resources = _in_group(templates, "names-registry", "templates/deps/schema-registry-role.bicep",
                          {"schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": PRINCIPAL})
    assert _names(resources) == {ADMINISTRATOR: schema_registry.content_name}
    resources = _in_group(templates, "names-vault", "templates/secretsync/modules/keyvault-roles.bicep",
                          {"keyVaultName": "kvaio-plant", "principalId": PRINCIPAL})
    vault = roles.vault_grants(f"{GROUP}/providers/Microsoft.KeyVault/vaults/kvaio-plant", PRINCIPAL)
    assert _names(resources) == {grant.role_id: grant.content_name for grant in vault}
    resources = _in_group(templates, "names-sample", "samples/opc-ua-solution/template.bicep", {
        "clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns",
        "aioExtensionName": "aio-extension",
    })
    namespace = next(item for item in resources if item["type"] == "Microsoft.EventHub/namespaces")
    sample = roles.event_hubs_grant(
        *roles.sample_ids(EXTENSION, namespace["name"], "aio-extension"), PRINCIPAL,
    )
    assert namespace["id"] == sample.scope
    assert _names(resources) == {DATA_SENDER: sample.content_name}
