"""Typed answers for the role assignment skips: optional, without defaults, and adding the feature they need."""

import pytest
import yaml

from siteops import cli
from siteops.guided_inputs import GuidedInputError, load_contract
from siteops.orchestrator import Orchestrator
from siteops.planning import resolve_plan_value
from tests.workspace.test_aio_extension_settings import MANUAL, _parameters, _plan
from tests.workspace.test_role_assignment_control import FEATURE, SKIPS, _project


def test_an_omitted_guided_skip_keeps_a_fleet_template_skip(workspace, tmp_path, monkeypatch):
    """Guided answers write no skip they leave out, so a saved Site that later inherits a fleet template
    keeps the fleet's skip rather than overriding it with false."""
    site = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml").resolve(inline=MANUAL)
    assert not set(SKIPS) & set(site.parameters)
    saved = {**cli._site_for_file(site), "inherits": "fleet.yaml"}
    project = _project(tmp_path, saved, {"requiredFeatures": [FEATURE], "parameters": {"skipAllRoleAssignments": True}})
    plan = _plan(workspace, tmp_path, "aio-install", monkeypatch, selector=f"name={site.name}",
                 site_config_root=project)
    for step in ("schema-registry", "schema-registry-role"):
        assert resolve_plan_value(_parameters(plan, step)["skipAllRoleAssignments"], {}) is True, step


def test_typed_skips_reach_the_site_and_need_the_feature(workspace):
    answers = ["skipAllRoleAssignments=true", "skipStorageRoleAssignments=true", "skipSchemaRegistryRoleAssignments=false"]
    site = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml").resolve(inline=[*MANUAL, *answers])
    assert {name: site.parameters[name] for name in SKIPS if name in site.parameters} == {
        "skipAllRoleAssignments": True, "skipStorageRoleAssignments": True, "skipSchemaRegistryRoleAssignments": False,
    }
    assert Orchestrator(workspace).declare_needed_features(site).required_features == (FEATURE,)


def test_the_vault_skip_is_asked_only_with_secret_sync(workspace):
    document = yaml.safe_load((workspace / "manifests" / "aio-install" / "inputs.yaml").read_text(encoding="utf-8"))
    field = next(field for field in document["inputs"] if field["name"] == "skipKeyVaultRoleAssignments")
    assert (field["sitePath"], field["when"]) == (
        "parameters.skipKeyVaultRoleAssignments", {"input": "enableSecretSync", "equals": True},
    )
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError):
        contract.resolve(inline=[*MANUAL, "skipKeyVaultRoleAssignments=true"])


def test_secret_sync_asks_for_the_global_and_vault_skips(workspace):
    inputs = {
        field["name"]: field for field in yaml.safe_load(
            (workspace / "manifests" / "secretsync" / "inputs.yaml").read_text(encoding="utf-8"),
        )["inputs"]
    }
    for name in ("skipAllRoleAssignments", "skipKeyVaultRoleAssignments"):
        assert inputs[name]["sitePath"] == f"parameters.{name}"
        assert inputs[name]["type"] == "boolean" and inputs[name]["required"] is False and "default" not in inputs[name]


def test_no_typed_skip_has_a_default(workspace):
    for manifest in ("aio-install", "secretsync"):
        document = yaml.safe_load((workspace / "manifests" / manifest / "inputs.yaml").read_text(encoding="utf-8"))
        for field in document["inputs"]:
            if field["name"] in SKIPS:
                assert field.get("required") is False and "default" not in field, (manifest, field["name"])
