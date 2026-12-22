"""Catalog family entry points compile.

`scripts/validate-bicep.ps1` compiles every template in the workspace, and the
E2E workflow runs it before provisioning. Both are CI-side. This runs in the
fast suite so a family template that stopped compiling is caught while it is
being written rather than on push.

Cost is bounded by design. A Bicep module is compiled as part of its parent, so
building `templates/aio/<family>/main.bicep` also builds every module
the family composes, with a child's diagnostics reported against the child's own
file and line. One `az` invocation therefore covers a whole family no matter how
many resource kinds it grows, and adding a family adds exactly one invocation.

Warnings are failures here, matching `validate-bicep.ps1`. `az bicep build`
exits zero on warnings, and BCP081 (no types available for a resource type and
API version) is warning severity, so warnings are failures here
by.

ARM also refuses, at deployment validation, a template with more than 64
user-defined functions, a limit that neither `az bicep build` nor
`az bicep snapshot` enforces. A later test compiles each template that a
shipped manifest step deploys and counts them.
"""

import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from siteops.models import DeploymentStep, Manifest
from tests.workspace import catalog_harness as harness
from tests.workspace.conftest import az_path

# `<file>(LINE,COL) : Error BCP104: ...` or the same at Warning severity. The
# code is matched loosely because linter rules report a named code such as
# `no-unused-params` rather than a `BCP` number, and those are warnings this
# repository treats as failures.
_DIAGNOSTIC = re.compile(
    r"^(?P<file>.+?)\((\d+),\d+\)\s*:\s*(Error|Warning)\s+([\w-]+):\s*(.*)$"
)

# The CLI prints this on stderr when a newer Bicep exists. It carries the word
# "warning" in some locales and never carries a source location, so it is
# matched by name rather than filtered by severity.
_UPGRADE_NOTICE = "A new Bicep release is available"


def _family_entry_points(workspace: Path) -> list[Path]:
    """Every catalog family's composing template.

    Discovered by location rather than listed, so a family added under
    `templates/aio/<family>/` is compiled without editing this file. A family
    is exactly a subdirectory of `templates/aio/` carrying a `main.bicep`.

    Deliberately not read from `catalog_harness.CATALOG_FAMILIES`. A family
    template that compiles is worth checking before anyone registers a spec for
    it, and the registry is held against this same layout in
    `test_catalog_family_contracts.py`.
    """
    return [
        workspace / "templates" / "aio" / family / "main.bicep"
        for family in harness.template_family_dirs(workspace)
    ]


def test_at_least_one_family_entry_point_is_discovered(workspace):
    """Discovery is by glob, so a moved directory would silently cover nothing.

    Without this the parametrized test below would collect zero cases and the
    suite would still report success.
    """
    found = _family_entry_points(workspace)
    assert found, (
        "No catalog family entry point found under templates/aio/*/main.bicep. "
        "Either the families moved, in which case update _family_entry_points, "
        "or the compile coverage below is running against nothing."
    )


@pytest.mark.parametrize(
    "entry_point",
    _family_entry_points(Path(__file__).parent.parent.parent / "workspaces" / "iot-operations"),
    ids=lambda p: p.parent.name,
)
def test_family_entry_point_compiles(entry_point: Path):
    """The family and every per-generation module it routes to compile clean."""
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run(
            [
                az_path(),
                "bicep",
                "build",
                "--file",
                str(entry_point),
                "--outfile",
                str(Path(tmp) / "family.json"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    diagnostics = [
        line.strip()
        for line in (result.stderr or "").splitlines()
        if _DIAGNOSTIC.match(line.strip()) and _UPGRADE_NOTICE not in line
    ]

    # A failure that produced no parsed diagnostic is a toolchain failure rather
    # than a clean compile. Without this, a Bicep download failure in CI would
    # report success having compiled nothing.
    assert result.returncode == 0 or diagnostics, (
        f"`az bicep build` failed on {entry_point.name} without emitting a "
        f"parseable diagnostic, so nothing was validated.\n"
        f"exit={result.returncode}\n{(result.stderr or '').strip()[:2000]}"
    )

    assert not diagnostics, (
        f"{entry_point.parent.name}/{entry_point.name} does not compile clean. "
        f"A diagnostic reported against another file is from a template this "
        f"family composes as a module.\n  " + "\n  ".join(diagnostics)
    )


# ARM counts the members of a template's `functions` namespaces, imported Bicep
# functions included, and fails validation above this, before any deployment
# record exists.
_ARM_FUNCTION_LIMIT = 64


def _step_templates(workspace: Path) -> list[Path]:
    """Every template that a step of a shipped manifest, partial or sample deploys."""
    from tests.workspace.test_manifest_validation import _all_manifest_files

    templates = set()
    for manifest in _all_manifest_files(workspace):
        for step in (yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}).get("steps") or []:
            if isinstance(step, dict) and "template" in step:
                templates.add(workspace / step["template"])
    return sorted(templates)


def _compiled(template: Path) -> dict:
    if template.suffix == ".json":
        return json.loads(template.read_text(encoding="utf-8"))
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(template), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, f"{template.name} does not compile: {result.stderr[:2000]}"
    return json.loads(result.stdout)


def _function_counts(template: dict, label: str):
    """The user-defined function count of a template and of each nested deployment's template,
    which ARM validates on its own."""
    yield label, sum(len(namespace.get("members", {})) for namespace in template.get("functions", []))
    resources = template.get("resources", [])
    for key, resource in resources.items() if isinstance(resources, dict) else enumerate(resources):
        properties = resource.get("properties")
        inner = properties.get("template") if isinstance(properties, dict) else None
        if resource.get("type") == "Microsoft.Resources/deployments" and isinstance(inner, dict):
            yield from _function_counts(inner, f"{label} > {key}")


def test_no_deployed_template_exceeds_the_arm_function_limit(workspace):
    templates = _step_templates(workspace)
    assert templates and all(template.is_file() for template in templates), templates
    with ThreadPoolExecutor(max_workers=min(8, len(templates))) as pool:
        compiled = dict(zip(templates, pool.map(_compiled, templates)))
    over = [
        f"{label}: {count} user-defined functions. ARM refuses a template with more than "
        f"{_ARM_FUNCTION_LIMIT} at deployment validation, observed live as InvalidTemplate, "
        f"'The number of template functions exceeded limit'."
        for template, document in compiled.items()
        for label, count in _function_counts(document, template.relative_to(workspace).as_posix())
        if count > _ARM_FUNCTION_LIMIT
    ]
    assert not over, "\n".join(over)


def _nested_deployments(template: dict, label: str, passed: dict | None = None):
    """Each nested deployment of a compiled template and of its nested templates: where it is, its
    name expression, and whether it sets its own resource group or subscription. A name reads each
    parameter as the expression that the step's own template passes for it."""

    def expression(value) -> str:
        text = str(value)
        text = text[1:-1] if text.startswith("[") and text.endswith("]") else f"'{text}'"
        return re.sub(r"parameters\('(\w+)'\)", lambda name: (passed or {}).get(name[1], name[0]), text)

    resources = template.get("resources", [])
    for key, resource in resources.items() if isinstance(resources, dict) else enumerate(resources):
        if str(resource.get("type")).casefold() != "microsoft.resources/deployments":
            continue
        where = f"{label} > {key}"
        yield where, expression(resource.get("name", "")), "resourceGroup" in resource or "subscriptionId" in resource
        properties = resource.get("properties")
        inner = properties.get("template") if isinstance(properties, dict) else None
        if isinstance(inner, dict):
            given = {name: expression(value["value"] if isinstance(value, dict) and "value" in value else value)
                     for name, value in properties.get("parameters", {}).items()}
            yield from _nested_deployments(inner, where, given)


# Parameters of the step templates that name a resource of one AIO instance in its resource group.
_INSTANCE_NAMES = {"aioInstanceName", "clusterName", "customLocationName", "spcName"}


def _shared_deployment_names(template: dict, label: str) -> list[str]:
    """Nested deployment names that two Sites deploying at once could both use.

    ARM keeps one deployment per name in a scope. While one Site's nested deployment runs, a second
    Site's deployment with the same name fails, and once it ends, the next one replaces its record.
    A name holds a `uniqueString` of a resource that belongs to one instance, not only of one that instances
    can share, such as a Device Registry namespace or a Key Vault. A module scoped to another resource group or
    subscription writes its deployment there, where Sites from several resource groups meet, so its
    name also holds the caller's `resourceGroup().id`."""
    shared = []
    for where, name, elsewhere in _nested_deployments(template, label):
        if "uniqueString(" not in name:
            shared.append(f"{where}: {name} is the same for every Site")
        elif not _INSTANCE_NAMES & set(re.findall(r"parameters\('(\w+)'\)", name)):
            shared.append(f"{where}: {name} is the same for Sites that share what it names")
        elif elsewhere and "resourceGroup().id" not in name:
            shared.append(f"{where}: {name} deploys to another scope without the caller's resourceGroup().id")
    return shared


def test_every_nested_deployment_name_is_unique_to_its_site_except_the_namespace_it_shares(workspace):
    """The namespace deployment belongs to the namespace, so Sites that share one share its name, as the
    migration guide says."""
    templates = _step_templates(workspace)
    with ThreadPoolExecutor(max_workers=min(8, len(templates))) as pool:
        compiled = dict(zip(templates, pool.map(_compiled, templates)))
    nested = [
        where for template, document in compiled.items()
        for where, _, _ in _nested_deployments(document, template.relative_to(workspace).as_posix())
    ]
    # Two levels deep: instance.bicep's per-API module composes the connector template, and
    # enable-secretsync.bicep's instance update composes its per-API module.
    assert any(where.count(" > ") >= 2 for where in nested), nested
    shared = [
        problem for template, document in compiled.items()
        for problem in _shared_deployment_names(document, template.relative_to(workspace).as_posix())
    ]
    assert [problem.split("uniqueString", 1)[0] for problem in shared] == [
        f"templates/deps/adr-ns.bicep > {index}: format('adr-ns-{version}-{{0}}', "
        for index, version in enumerate(("2025-10-01", "2026-04-01"))
    ], "\n".join(shared)


def test_a_shared_nested_deployment_name_is_found_at_any_depth():
    def deployment(name: str, template: dict | None = None, parameters: dict | None = None, **scope) -> dict:
        return {"type": "Microsoft.Resources/deployments", "apiVersion": "2022-09-01", "name": name, **scope,
                "properties": {"mode": "Incremental", "template": template or {"resources": []},
                               "parameters": {key: {"value": value} for key, value in (parameters or {}).items()}}}

    inner = {"resources": {
        "static": deployment("connector"),
        "elsewhere": deployment("[format('roles-{0}', uniqueString(parameters('owner')))]", resourceGroup="rg-vault"),
        "elsewhereSite": deployment(
            "[format('roles-{0}', uniqueString(resourceGroup().id, parameters('owner')))]", subscriptionId="sub",
        ),
        "namespace": deployment("[format('assets-{0}', uniqueString(parameters('shared')))]"),
    }}
    document = {"resources": [
        deployment("[format('instance-{0}', uniqueString(parameters('clusterName')))]", inner, {
            "owner": "[coalesce(parameters('aioInstanceName'), 'aio')]", "shared": "[parameters('adrNamespaceName')]",
        }),
        deployment("[format('update-{0}', uniqueString(parameters('aioInstanceName')))]"),
    ]}

    assert _shared_deployment_names(document, "main") == [
        "main > 0 > static: 'connector' is the same for every Site",
        "main > 0 > elsewhere: format('roles-{0}', uniqueString(coalesce(parameters('aioInstanceName'), 'aio'))) "
        "deploys to another scope without the caller's resourceGroup().id",
        "main > 0 > namespace: format('assets-{0}', uniqueString(parameters('adrNamespaceName'))) "
        "is the same for Sites that share what it names",
    ]


def _writes(template: dict, depth: int = 0) -> list[str]:
    """Name each resource a deployment of this compiled template would write."""
    resources = template.get("resources", [])
    symbolic = isinstance(resources, dict)
    writes = []
    for key, resource in resources.items() if symbolic else enumerate(resources):
        properties = resource.get("properties") or {}
        if symbolic and resource.get("existing") is True:
            continue
        if (
            str(resource.get("type")).casefold() == "microsoft.resources/deployments" and depth < 8
            and isinstance(properties.get("template"), dict) and "templateLink" not in properties
            and str(properties.get("mode", "Incremental")).casefold() == "incremental"
        ):
            writes.extend(f"{key} > {inner}" for inner in _writes(properties["template"], depth + 1))
        else:
            writes.append(str(key))
    return writes


def _read_only_violations(workspace: Path, manifests: list[Path]) -> tuple[list[Path], list[str]]:
    """Compile each template that a `check-` or `resolve-` step deploys, as the Manifest parser reads the steps,
    and name what each would write."""
    templates = sorted({
        workspace / step.template
        for manifest in manifests
        for step in Manifest.from_file(manifest, workspace_root=workspace).steps
        if isinstance(step, DeploymentStep) and step.name.startswith(("check-", "resolve-"))
    })
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(templates)))) as pool:
        compiled = dict(zip(templates, pool.map(_compiled, templates)))
    found = [f"{template.relative_to(workspace).as_posix()}: {', '.join(writes)}"
             for template, document in compiled.items() if (writes := _writes(document))]
    return templates, found


def test_official_check_and_resolve_steps_write_nothing(workspace):
    """Every `check-` and `resolve-` step only reads: its compiled template declares only `existing`
    resources and inline Incremental deployments that do the same. The docs promise this for
    official content, so a check that refuses never leaves a change behind."""
    from tests.workspace.test_manifest_validation import _all_manifest_files

    templates, found = _read_only_violations(workspace, _all_manifest_files(workspace))
    assert len(templates) >= 5, templates
    assert not found, "Check and resolve templates must only read:\n  " + "\n  ".join(found)


def test_a_nested_manifest_check_step_that_writes_is_found(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "check.json").write_text(json.dumps({
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "resources": [{"type": "Microsoft.Resources/tags", "apiVersion": "2022-09-01", "name": "default",
                       "properties": {"tags": {}}}],
    }), encoding="utf-8")
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Manifest", "metadata": {"name": "nested"},
        "spec": {"selector": "env=dev", "steps": [{"name": "check-writes", "template": "templates/check.json"}]},
    }), encoding="utf-8")

    templates, found = _read_only_violations(tmp_path, [manifest])

    assert templates == [tmp_path / "templates" / "check.json"]
    assert found == ["templates/check.json: 0"]
