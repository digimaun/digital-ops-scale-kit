"""Role assignment control: every grant the content creates, and the Site settings that skip it."""

import dataclasses
import functools
import itertools
import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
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
ALL = "skipAllRoleAssignments"
STORAGE_SKIP = "skipSchemaRegistryStorageRoleAssignments"
REGISTRY_SKIP = "skipAioSchemaRegistryRoleAssignments"
VAULT_SKIP = "skipSecretSyncKeyVaultRoleAssignments"
OLD_VAULT_SKIP = "skipRoleAssignments"
SAMPLE_OPTION = "createRoleAssignment"
SKIPS = (ALL, STORAGE_SKIP, REGISTRY_SKIP, VAULT_SKIP)
STORAGE = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
READER = "21090545-7ca7-4776-b22c-e363652d74d2"
DATA_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CONFLICT = "Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments, not both with different values."
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"

# Every role assignment that a workspace Manifest deploys, by the template that holds it, with the Site
# settings that leave it to the operator. Each per grant setting covers exactly its rows here and never
# widens: a new grant gets its own setting, named for the identity that receives it and then its target, in a
# new content interface feature. skipAllRoleAssignments covers every grant.
PINNED_GRANTS = {
    "samples/opc-ua-solution/template.bicep": ((DATA_SENDER, (ALL, SAMPLE_OPTION)),),
    "templates/deps/schema-registry-role.bicep": ((ADMINISTRATOR, (ALL, REGISTRY_SKIP)),),
    "templates/deps/schema-registry.bicep": ((STORAGE, (ALL, STORAGE_SKIP)),),
    "templates/secretsync/enable-secretsync.bicep": (
        (READER, (ALL, VAULT_SKIP, OLD_VAULT_SKIP)), (SECRETS_USER, (ALL, VAULT_SKIP, OLD_VAULT_SKIP)),
    ),
}
# The value of each setting that leaves its grants to the operator. Every other setting skips with true.
SKIP_VALUES = {SAMPLE_OPTION: False}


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
        if _is_role_assignment(resource["type"])
    )


def _skips(**values):
    """Template parameters for the skips that are set, leaving out the ones that are None."""
    return {name: value for name, value in values.items() if value is not None}


VAULT = {
    "aioInstanceName": "aio", "customLocationName": "cl", "customLocationNamespace": "azure-iot-operations",
    "customLocationId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                        "Microsoft.ExtendedLocation/customLocations/cl",
    "connectedClusterName": "arc", "oidcIssuerUrl": "https://issuer.example/", "instanceLocation": "eastus",
    "schemaRegistryResourceId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                                "Microsoft.DeviceRegistry/schemaRegistries/sr",
    "aioApiVersion": "2025-10-01",
}
SAMPLE = {"clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns"}
# The parameters each pinned template needs for a snapshot.
TEMPLATE_PARAMETERS = {
    "samples/opc-ua-solution/template.bicep": SAMPLE,
    "templates/deps/schema-registry-role.bicep": {
        "schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa",
    },
    "templates/deps/schema-registry.bicep": {"schemaRegistryName": "plant-registry"},
    "templates/secretsync/enable-secretsync.bicep": VAULT,
}
_EACH_SETTING = [
    (template, setting) for template, grants in PINNED_GRANTS.items()
    for setting in (None, *sorted({name for _, names in grants for name in names}))
]


@pytest.mark.parametrize("template,setting", _EACH_SETTING,
                         ids=[f"{Path(template).stem}-{setting or 'none'}" for template, setting in _EACH_SETTING])
def test_each_grant_follows_exactly_its_pinned_settings(templates, template, setting):
    """A snapshot shows which grants a setting leaves out, so a setting that reads inverted or skips another
    grant fails here, as the compiled map below cannot tell."""
    parameters = dict(TEMPLATE_PARAMETERS[template])
    if setting:
        parameters[setting] = SKIP_VALUES.get(setting, True)
    expected = sorted(role for role, names in PINNED_GRANTS[template] if setting not in names)
    assert _roles(templates, f"pinned-{Path(template).stem}-{setting}", template, parameters) == expected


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


@pytest.mark.parametrize("key", [
    "skipAioRoleAssignments", "skipAoiRoleAssignments", "skipAdrRoleAssignments", "skipArcRoleAssignments",
    "skipAksRoleAssignments", "skipAclRoleAssignments", "skipValutRoleAssignments", "skipVaultRoleAssignments",
])
def test_a_key_for_another_grant_is_never_offered_the_global_skip(workspace, key):
    """Each of these names a grant of its own, so offering skipAllRoleAssignments would skip every grant."""
    interface = read_content_interface(local_interface_path(workspace))
    site = dataclasses.replace(Orchestrator(workspace).load_site("munich-dev"), parameters={"clusterName": "arc", key: True})
    assert site_near_misses(site, interface, frozenset({"clusterName"})) == ()


def _manifests(workspace: Path) -> dict[str, Manifest]:
    """Each workspace Manifest, by its path from the workspace."""
    found = {}
    for path in sorted(workspace.rglob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("kind") == "Manifest":
            found[path.relative_to(workspace).as_posix()] = Manifest.from_file(path, workspace_root=workspace)
    return found


def _run_templates(workspace: Path) -> set[Path]:
    """The templates that the workspace's manifests deploy."""
    return {
        workspace / step.template for manifest in _manifests(workspace).values()
        for step in manifest.steps if getattr(step, "template", None)
    }


def test_each_listed_and_renamed_setting_is_a_parameter_of_a_deployed_template(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    declared = {
        name for template in _run_templates(workspace) if template.suffix == ".bicep"
        for name in re.findall(r"^param (\w+) ", template.read_text(encoding="utf-8"), re.MULTILINE)
    }
    for path in (*interface.listed_paths, *(item.path for item in interface.renamed)):
        container, name = path.split(".")
        assert container == "parameters" and name in declared, path


_MODULE = re.compile(r"^module \w+ '([^']+)'", re.MULTILINE)
# A Bicep declaration of a role assignment, in any case, as Microsoft.Authorization/roleAssignments or in the
# providers form that names it on a resource, such as Microsoft.Storage/storageAccounts/providers/roleAssignments.
_ROLE_DECLARATION = re.compile(r"^\s*resource\s+\w+\s+'(?:[^'@]*/)?roleassignments@", re.MULTILINE | re.IGNORECASE)
_PARAMETER = re.compile(r"parameters\('(\w+)'\)")
_VARIABLE = re.compile(r"variables\('(\w+)'\)")


def _is_role_assignment(kind: str) -> bool:
    """Whether an ARM resource type, in any case, is a role assignment, directly or in the providers form,
    including a child's short providers/roleAssignments."""
    parts = kind.lower().split("/")
    return parts == ["microsoft.authorization", "roleassignments"] or parts[-2:] == ["providers", "roleassignments"]


def _compile(path: Path) -> dict:
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(path), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, (path, result.stderr)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def deployed() -> dict[str, dict]:
    """Each template that a workspace Manifest deploys, compiled to ARM, so modules and loops are expanded."""
    paths = sorted(_run_templates(WORKSPACE_PATH))
    with ThreadPoolExecutor(max_workers=4) as pool:
        documents = list(pool.map(_compile, paths))
    return {path.relative_to(WORKSPACE_PATH).as_posix(): document for path, document in zip(paths, documents)}


@dataclasses.dataclass(frozen=True)
class _Scope:
    """One template in a compiled document: its own, or a module's inline template with the values its
    parent passes for each parameter."""

    template: dict
    bindings: dict
    parent: "_Scope | None" = None


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _root_parameters(expression: str, scope: _Scope, seen: frozenset = frozenset()) -> set[str]:
    """The parameters of the deployed template that an ARM expression reads, through variables and the values
    each module receives."""
    found = set()
    for name in _VARIABLE.findall(expression):
        if (id(scope), name) not in seen:
            value = (scope.template.get("variables") or {}).get(name, "")
            found |= _root_parameters(_text(value), scope, seen | {(id(scope), name)})
    for name in _PARAMETER.findall(expression):
        if scope.parent is None:
            found.add(name)
        elif name in scope.bindings:
            found |= _root_parameters(scope.bindings[name], scope.parent, seen)
    return found


def _role_ids(expression: str, scope: _Scope, seen: frozenset = frozenset()) -> list[str]:
    """The role definition IDs that an expression names, through variables, module values and defaults."""
    found = GUID.findall(expression)
    for name in _VARIABLE.findall(expression):
        if (id(scope), name) not in seen:
            value = (scope.template.get("variables") or {}).get(name, "")
            found += _role_ids(_text(value), scope, seen | {(id(scope), name)})
    for name in _PARAMETER.findall(expression):
        if scope.parent is not None and name in scope.bindings:
            found += _role_ids(scope.bindings[name], scope.parent, seen)
        else:
            found += GUID.findall(_text(((scope.template.get("parameters") or {}).get(name) or {}).get("defaultValue", "")))
    return list(dict.fromkeys(found))


def _grants(document: dict) -> list[tuple[str, set[str]]]:
    """Every role assignment that a compiled template creates, off by default or not, with the deployed
    template's parameters that its conditions and loop counts read, its own and every enclosing module's."""
    found = []

    def walk(resources, scope: _Scope, chain: list[tuple[str, _Scope]]) -> None:
        for resource in resources.values() if isinstance(resources, dict) else resources:
            gates = [
                *([(_text(resource["condition"]), scope)] if "condition" in resource else []),
                *([(_text(resource["copy"]["count"]), scope)] if "count" in (resource.get("copy") or {}) else []),
            ]
            conditions = [*chain, *gates]
            properties = resource.get("properties") or {}
            kind = "" if resource.get("existing") else str(resource.get("type", "")).lower()
            if _is_role_assignment(kind):
                roles = _role_ids(_text(properties.get("roleDefinitionId", "")), scope)
                assert roles, f"No role definition ID found in {resource}"
                names = set().union(*(_root_parameters(condition, owner) for condition, owner in conditions))
                found.extend((role, names) for role in roles)
            elif kind == "microsoft.resources/deployments":
                assert "templateLink" not in properties, f"A linked template hides its grants: {resource.get('name')}"
                if "template" in properties:
                    passed = properties.get("parameters") or {}
                    if isinstance(passed, dict):
                        bindings = {
                            name: _text(value.get("value", "") if isinstance(value, dict) else value)
                            for name, value in passed.items()
                        }
                    else:
                        # One expression passes every parameter, so each reads whatever that expression reads.
                        bindings = dict.fromkeys(properties["template"].get("parameters") or {}, _text(passed))
                    template = properties["template"]
                    walk(template.get("resources") or [], _Scope(template, bindings, scope), conditions)
            # ARM deploys a child resource whatever its parent's condition, so a child reads only its own gates
            # and the enclosing modules'.
            walk(resource.get("resources") or [], scope, chain)

    walk(document.get("resources") or [], _Scope(document, {}), [])
    return found


@functools.cache
def _settings() -> frozenset[str]:
    """The Site settings that the content interface lists or renamed."""
    interface = read_content_interface(local_interface_path(WORKSPACE_PATH))
    return frozenset(
        path.split(".", 1)[1] for path in (*interface.listed_paths, *(item.path for item in interface.renamed))
    )


def _skip_settings(names: set[str]) -> tuple[str, ...]:
    """The names that skip a grant: each setting the interface lists or renamed, and any parameter whose name
    says it controls role assignments, such as the OPC UA sample's createRoleAssignment."""
    return tuple(sorted(name for name in names if name in _settings() or "RoleAssignment" in name))


def _coverage(table: dict) -> dict[str, list[tuple[str, str]]]:
    """For each setting, the grants it leaves to the operator, as template and role."""
    covered: dict[str, list[tuple[str, str]]] = {}
    for template, grants in table.items():
        for role, names in grants:
            for name in names:
                covered.setdefault(name, []).append((template, role))
    return {name: sorted(grants) for name, grants in covered.items()}


def test_every_grant_the_workspace_deploys_is_pinned_to_the_settings_that_skip_it(deployed):
    """Compiled ARM shows every grant, behind any flag or loop, so a grant that no row names, a setting that
    starts to cover another grant, or a grant that skipAllRoleAssignments does not skip fails here."""
    found = {}
    for template, document in deployed.items():
        grants = sorted((role, _skip_settings(names)) for role, names in _grants(document))
        if grants:
            found[template] = tuple(grants)
    pinned = {
        template: tuple(sorted((role, tuple(sorted(names))) for role, names in grants))
        for template, grants in PINNED_GRANTS.items()
    }
    unskipped = [(template, role) for template, grants in found.items() for role, names in grants if ALL not in names]
    assert not unskipped, f"skipAllRoleAssignments must skip every grant: {unskipped}"
    found_coverage, pinned_coverage = _coverage(found), _coverage(pinned)
    for name in sorted((set(found_coverage) | set(pinned_coverage)) - {ALL}):
        assert found_coverage.get(name) == pinned_coverage.get(name), (
            f"{name} leaves {found_coverage.get(name)} to the operator, pinned {pinned_coverage.get(name)}. A per "
            "grant setting never widens: give a new grant its own setting, named for the identity that receives "
            "it and then its target, in a new content interface feature."
        )
    assert found == pinned, (
        "Pin each grant in PINNED_GRANTS with the settings that skip it, and its row in the CI/CD setup guide."
    )
    assert _settings() <= set(found_coverage), "Each listed and renamed setting skips a grant."
    for template, document in deployed.items():
        declared = set(_skip_settings(set(document.get("parameters") or {})))
        allowed = {name for _, names in pinned.get(template, ()) for name in names}
        assert declared <= allowed, f"{template} declares {sorted(declared - allowed)}, which skip none of its grants."


_ARM_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
_STORAGE_GRANT = {"roleDefinitionId": f"[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{STORAGE}')]"}
_UNLESS_ALL = f"[not(parameters('{ALL}'))]"


@pytest.mark.parametrize("resources,expected", [
    pytest.param([{"type": "Microsoft.Storage/storageAccounts", "name": "sa", "condition": _UNLESS_ALL, "resources": [
        {"type": "providers/roleAssignments", "name": "Microsoft.Authorization/grant", "properties": _STORAGE_GRANT},
    ]}], [(STORAGE, set())], id="child-of-a-resource"),
    pytest.param([{"type": "Microsoft.Storage/storageAccounts/providers/roleAssignments", "condition": _UNLESS_ALL,
                   "name": "sa/Microsoft.Authorization/grant", "properties": _STORAGE_GRANT}],
                 [(STORAGE, {ALL})], id="providers-form"),
    pytest.param([{"type": "Microsoft.Authorization/roleAssignments", "condition": _UNLESS_ALL, "copy": {
        "name": "grants", "count": f"[length(if(parameters('skipWidened'), createArray(), createArray('{STORAGE}')))]",
    }, "name": "grant", "properties": _STORAGE_GRANT}], [(STORAGE, {ALL, "skipWidened"})], id="loop-count"),
])
def test_the_grant_walk_reads_each_form_that_arm_holds(resources, expected):
    """ARM can hold a grant as a child of another resource, in the providers form that Bicep keeps for a type
    with a /providers/ segment, or in a loop whose count reads a setting, as Bicep writes
    [for role in (skipWidened ? [] : [...]): if (!skipAllRoleAssignments)]. Each one is a grant with the settings
    that its condition and count read. A parent's condition does not reach its child, since ARM deploys the child
    anyway."""
    document = {"$schema": _ARM_SCHEMA, "parameters": {ALL: {"type": "bool"}, "skipWidened": {"type": "bool"}},
                "resources": resources}
    assert _grants(document) == expected


def _reachable(templates: set[Path]) -> set[Path]:
    """The deployed templates and every local module they deploy, directly or through another module."""
    reached: set[Path] = set()
    pending = [path.resolve() for path in templates]
    while pending:
        path = pending.pop()
        if path in reached:
            continue
        reached.add(path)
        if path.suffix == ".bicep" and path.is_file():
            pending.extend(
                (path.parent / module).resolve() for module in _MODULE.findall(path.read_text(encoding="utf-8"))
                if ":" not in module
            )
    return reached


def _holds_a_grant(path: Path) -> bool:
    """Whether a Bicep file or ARM template declares a role assignment, in any case or form, at any depth."""
    if path.suffix.lower() == ".bicep":
        return bool(_ROLE_DECLARATION.search(path.read_text(encoding="utf-8")))
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() != ".json" or "deploymenttemplate" not in text.lower():
        return False
    pending = [json.loads(text)]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if isinstance(value.get("type"), str) and _is_role_assignment(value["type"]):
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _assert_no_orphan_grants(workspace: Path) -> None:
    holders = {path.resolve() for path in workspace.rglob("*") if path.is_file() and _holds_a_grant(path)}
    orphans = holders - _reachable(_run_templates(workspace))
    names = sorted(path.relative_to(workspace.resolve()).as_posix() for path in orphans)
    assert not orphans, f"No Manifest deploys these files that hold a grant: {names}"
    assert holders, "No workspace file declares a role assignment, so the scan read nothing."


def test_no_workspace_file_holds_a_grant_that_no_manifest_deploys(workspace):
    """A grant in a file that no Manifest deploys would escape the pinned map until a Manifest picks it up."""
    _assert_no_orphan_grants(workspace)


@pytest.mark.parametrize("name,text", [
    ("lowercase.bicep", "resource grant 'microsoft.authorization/roleassignments@2022-04-01' = {\n  name: guid('b')\n}\n"),
    ("providers.bicep", "resource grant 'Microsoft.Storage/storageAccounts/providers/roleAssignments@2022-04-01' = {\n"
                        "  name: 'sa/Microsoft.Authorization/${guid('c')}'\n}\n"),
    ("lowercase.json", json.dumps({"$schema": _ARM_SCHEMA, "resources": [
        {"type": "microsoft.authorization/roleassignments", "name": "d"},
    ]})),
    ("providers.json", json.dumps({"$schema": _ARM_SCHEMA, "resources": [
        {"type": "Microsoft.Storage/storageAccounts", "name": "sa", "resources": [
            {"type": "providers/roleAssignments", "name": "Microsoft.Authorization/e"},
        ]},
    ]})),
])
def test_the_orphan_scan_finds_a_grant_in_any_case_or_form(tmp_path, name, text):
    (tmp_path / "known.bicep").write_text(
        "resource grant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {\n  name: guid('a')\n}\n",
        encoding="utf-8",
    )
    (tmp_path / name).write_text(text, encoding="utf-8")
    with pytest.raises(AssertionError) as raised:
        _assert_no_orphan_grants(tmp_path)
    assert f"hold a grant: {sorted([name, 'known.bicep'])}" in str(raised.value)


def _setup_section() -> str:
    text = (WORKSPACE_PATH.parents[1] / "docs" / "ci-cd-setup.md").read_text(encoding="utf-8")
    start = text.index("\n## Azure roles\n")
    return text[start:text.index("\n## ", start + 1)]


def test_the_setup_guide_lists_exactly_the_roles_the_content_assigns(templates):
    """The guide's table names the roles that the core templates and the OPC UA sample assign with no skip
    set, the sample's row by the sample, and for each the settings that the pinned map says leave it to the
    operator. Both role lists of its example condition name the core roles."""
    core = {
        *_roles(templates, "guide-storage", "templates/deps/schema-registry.bicep",
                {"schemaRegistryName": "plant-registry"}),
        *_roles(templates, "guide-registry", "templates/deps/schema-registry-role.bicep",
                {"schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa"}),
        *_roles(templates, "guide-vault", "templates/secretsync/enable-secretsync.bicep", VAULT),
    }
    sample = set(_roles(templates, "guide-sample", "samples/opc-ua-solution/template.bicep", SAMPLE))
    section = _setup_section()
    rows = re.findall(r"^\| [^|]+ \| `([0-9a-f-]{36})` \| ([^|]+) \| ([^|]+) \|$", section, re.MULTILINE)
    assert {role for role, _, _ in rows} == core | sample
    assert {role for role, writer, _ in rows if writer.startswith("The OPC UA solution sample")} == sample
    assert core == {STORAGE, ADMINISTRATOR, SECRETS_USER, READER} and sample == {DATA_SENDER}
    # The global setting covers every row and the earlier vault name has its own section, so each row names
    # the settings that leave only its own grants.
    expected = {}
    for grants in PINNED_GRANTS.values():
        for role, names in grants:
            expected.setdefault(role, set()).update(
                (name, "false" if SKIP_VALUES.get(name, True) is False else "true")
                for name in names if name not in {ALL, OLD_VAULT_SKIP}
            )
    assert {role: set(re.findall(r"`(\w+): (true|false)`", setting)) for role, _, setting in rows} == expected
    conditions = re.findall(r"GuidEquals \{([^}]*)\}", section)
    assert len(conditions) == 2
    assert all({item.strip() for item in condition.split(",")} == core for condition in conditions)


def _pinned_steps(manifests) -> dict[str, set[str]]:
    """For each step that deploys a pinned template, the settings other than skipAllRoleAssignments and the
    earlier vault name that skip its grants."""
    steps: dict[str, set[str]] = {}
    templates: dict[str, str] = {}
    for manifest in manifests:
        for step in manifest.steps:
            template = Path(getattr(step, "template", None) or "").as_posix()
            if template in PINNED_GRANTS:
                assert templates.setdefault(step.name, template) == template, (step.name, template)
                steps.setdefault(step.name, set()).update(
                    name for _, names in PINNED_GRANTS[template] for name in names if name not in {ALL, OLD_VAULT_SKIP}
                )
    return steps


# Each guide that maps a failing step to the settings that skip its grants: the file, its table's header row,
# and the Manifests whose steps it lists, or None for every Manifest.
STEP_TABLES = (
    ("docs/troubleshooting.md", "| Failing step | Role it writes | Setting |", None),
    ("plugins/siteops/skills/troubleshoot-siteops/references/errors.md", "| Failing step | Skip |", None),
    ("plugins/siteops/skills/deploy-aio/SKILL.md", "| Step | Grant | Settings that skip it |",
     ("manifests/aio-install/manifest.yaml", "manifests/secretsync/manifest.yaml")),
)


@pytest.mark.parametrize("document,header,listed", STEP_TABLES, ids=[Path(item[0]).parent.name for item in STEP_TABLES])
def test_each_step_table_names_the_settings_pinned_for_its_grants(workspace, document, header, listed):
    """A table that maps a step to its skip names exactly the pinned settings for each step that deploys a grant,
    so a new grant or skip without its row fails here."""
    manifests = _manifests(workspace)
    steps = _pinned_steps(manifest for path, manifest in manifests.items() if listed is None or path in listed)
    text = (WORKSPACE_PATH.parents[1] / document).read_text(encoding="utf-8")
    assert text.count(f"\n{header}\n") == 1, header
    lines = text.split(f"\n{header}\n", 1)[1].splitlines()[1:]
    rows = {}
    for line in itertools.takewhile(lambda line: line.startswith("| "), lines):
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows[cells[0].strip("`")] = cells[-1]
    if listed is None:
        expected = {step: {(name, str(SKIP_VALUES.get(name, True)).lower()) for name in names}
                    for step, names in steps.items()}
        assert {step: set(re.findall(r"`(\w+): (true|false)`", cell)) for step, cell in rows.items()} == expected
    else:
        expected = {step: {*names, ALL} for step, names in steps.items()}
        assert {step: set(re.findall(r"`(\w+)`", cell)) for step, cell in rows.items()} == expected


def test_each_guided_manifest_asks_for_the_settings_that_skip_its_grants(workspace):
    """A Manifest under manifests/ with typed inputs asks for skipAllRoleAssignments and for each setting that
    skips one of its grants, as a boolean input written to that Site parameter."""
    asked_somewhere = False
    for path, manifest in _manifests(workspace).items():
        inputs = workspace / Path(path).parent / "inputs.yaml"
        if not path.startswith("manifests/") or not inputs.is_file():
            continue
        steps = _pinned_steps([manifest])
        expected = {ALL, *(name for names in steps.values() for name in names)} if steps else set()
        fields = {
            field["name"]: field for field in yaml.safe_load(inputs.read_text(encoding="utf-8"))["inputs"]
            if "RoleAssignment" in field["name"]
        }
        assert set(fields) == expected, path
        for name, field in fields.items():
            assert (field["type"], field["sitePath"]) == ("boolean", f"parameters.{name}"), (path, name)
        asked_somewhere = asked_somewhere or bool(fields)
    assert asked_somewhere, "No guided Manifest asks for a role assignment skip, so the check read nothing."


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


def test_the_migration_guide_says_when_the_renamed_vault_skip_needs_the_feature(workspace, tmp_path):
    """Renaming a false override of a parent's skipRoleAssignments: true changes what content without the new name
    reads, so the Site needs the feature then too. The migration row and entry say so, and quote the refusal."""
    guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
    (row,) = [" ".join(line.split()) for line in guide.splitlines() if line.startswith("| Set `skipRoleAssignments` |")]
    entry = " ".join(guide.split("\n### Key Vault role skip\n", 1)[1].split("\n### ", 1)[0].split())
    phrase = "overrides a different value that another of the Site's files sets under the old name"
    assert phrase in row and phrase in entry
    lookup = guide.split("## If you see this message", 1)[1].split("\n## ", 1)[0]
    (lookup_row,) = [line for line in lookup.splitlines() if "(#key-vault-role-skip)" in line]
    for case, (parent, child, features, codes) in {
        "override": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: False}, [], ["content.site-feature-undeclared"]),
        "override-with-feature": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: False}, [FEATURE], []),
        "same-value": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: True}, [], []),
        "new-name-alone": ({}, {VAULT_SKIP: False}, [], []),
    }.items():
        project = _project(tmp_path / case, _site(
            name="plant-a", inherits="fleet.yaml", parameters={"clusterName": "existing-arc", **child},
            **({"requiredFeatures": features} if features else {}),
        ), fleet={"parameters": parent})
        result = Orchestrator(workspace, site_config_root=project).validate(
            workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant-a",
        )
        assert [diagnostic.code for diagnostic in result.diagnostics] == codes, case
        if codes:
            (diagnostic,) = result.diagnostics
            assert diagnostic.private_detail in guide, "The entry quotes the refusal as the command prints it."
            assert "`which overrides parameters.skipRoleAssignments`" in lookup_row
            assert "which overrides parameters.skipRoleAssignments" in diagnostic.private_detail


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
