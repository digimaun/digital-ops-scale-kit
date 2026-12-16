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
    answers = ["skipAllRoleAssignments=true", "skipSchemaRegistryStorageRoleAssignments=true", "skipAioSchemaRegistryRoleAssignments=false"]
    site = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml").resolve(inline=[*MANUAL, *answers])
    assert {name: site.parameters[name] for name in SKIPS if name in site.parameters} == {
        "skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True, "skipAioSchemaRegistryRoleAssignments": False,
    }
    assert Orchestrator(workspace).declare_needed_features(site).required_features == (FEATURE,)


def test_the_vault_skip_is_asked_only_with_secret_sync(workspace):
    document = yaml.safe_load((workspace / "manifests" / "aio-install" / "inputs.yaml").read_text(encoding="utf-8"))
    field = next(field for field in document["inputs"] if field["name"] == "skipSecretSyncKeyVaultRoleAssignments")
    assert (field["sitePath"], field["when"]) == (
        "parameters.skipSecretSyncKeyVaultRoleAssignments", {"input": "enableSecretSync", "equals": True},
    )
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError, match=(
        "Input 'skipSecretSyncKeyVaultRoleAssignments' applies only when 'enableSecretSync' is true. Remove it, or set "
        "'enableSecretSync' to true."
    )):
        contract.resolve(inline=[*MANUAL, "skipSecretSyncKeyVaultRoleAssignments=true"])


def test_the_earlier_vault_skip_name_suggests_only_the_vault_input(workspace):
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    renamed = {item.path: item.replacement for item in Orchestrator(workspace).content_interface().renamed}
    for answer, hint in (
        ("skipRoleAssignments=true", "Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?"),
        ("skipAllRoleAssignment=true", "Did you mean 'skipAllRoleAssignments'?"),
    ):
        with pytest.raises(GuidedInputError) as raised:
            contract.bind(inline=[*MANUAL, answer], renamed=renamed)
        assert raised.value.private_message.endswith(hint)
    # A similar name alone would suggest the global skip, which skips every grant, not only the vault's.
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[*MANUAL, "skipRoleAssignments=true"])
    assert raised.value.private_message.endswith("Did you mean 'skipAllRoleAssignments'?")
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=["skipRoleAssignments=true"], renamed={"parameters.skipRoleAssignments": "parameters.other"})
    assert raised.value.private_message.endswith("Run `siteops inputs MANIFEST` to list the declared inputs.")


@pytest.mark.parametrize("guess,hint", [
    ("skipVaultRoleAssignments", "Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?"),
    ("skipStorageRoleAssignments", "Did you mean 'skipSchemaRegistryStorageRoleAssignments'?"),
    ("skipAioRoleAssignments", "Did you mean 'skipAioSchemaRegistryRoleAssignments'?"),
    ("skipAioStorageRoleAssignments", "Run `siteops inputs MANIFEST` to list the declared inputs."),
    ("skipAllRoleAsignments", "Did you mean 'skipAllRoleAssignments'?"),
])
def test_a_guess_at_one_grant_never_suggests_a_broader_skip(workspace, guess, hint):
    """By spelling alone, a short guess at one grant's skip is closest to skipAllRoleAssignments, which skips every
    grant. The suggestion keeps every typed word that an input uses, and a guess that no one input holds gets the
    list instead. A misspelled word belongs to no input, so a typo still gets its nearest input."""
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[*MANUAL, f"{guess}=true"])
    assert raised.value.private_message == f"Inline inputs contain an unknown input '{guess}'. {hint}"


def test_typed_answers_with_the_earlier_vault_skip_name_point_to_the_vault_input(workspace, monkeypatch, capsys):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    for name in ("GITHUB_ACTIONS", "TF_BUILD"):
        monkeypatch.delenv(name, raising=False)
    arguments = [argument for answer in [*MANUAL, "skipRoleAssignments=true"] for argument in ("--input", answer)]
    monkeypatch.setattr("sys.argv", ["siteops", "-w", str(workspace), "inputs", "aio-install", *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code != 0
    assert "unknown input 'skipRoleAssignments'. Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?" in capsys.readouterr().err


def test_secret_sync_asks_for_the_global_and_vault_skips(workspace):
    inputs = {
        field["name"]: field for field in yaml.safe_load(
            (workspace / "manifests" / "secretsync" / "inputs.yaml").read_text(encoding="utf-8"),
        )["inputs"]
    }
    for name in ("skipAllRoleAssignments", "skipSecretSyncKeyVaultRoleAssignments"):
        assert inputs[name]["sitePath"] == f"parameters.{name}"
        assert inputs[name]["type"] == "boolean" and inputs[name]["required"] is False and "default" not in inputs[name]


def test_no_typed_skip_has_a_default(workspace):
    for manifest in ("aio-install", "secretsync"):
        document = yaml.safe_load((workspace / "manifests" / manifest / "inputs.yaml").read_text(encoding="utf-8"))
        for field in document["inputs"]:
            if field["name"] in SKIPS:
                assert field.get("required") is False and "default" not in field, (manifest, field["name"])
