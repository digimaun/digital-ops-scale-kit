"""Full resource IDs that content reads or writes through: their form, and the Site's scope.

The checks run offline through `az bicep snapshot`, in the deployment context of a Site in
subscription SITE_SUBSCRIPTION and resource group rg-plant.
"""

import json
import re
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest
import yaml

from siteops.models import Manifest
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanIntent, PlanStatus, resolve_plan_value
from tests.workspace.bicep_snapshot_helpers import _bicep
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.plan_helpers import _parameters, _session

LIBRARY = "templates/common/site-scope.bicep"
# Letters in the Site's subscription let a test change the case of every segment that is compared.
SITE_SUBSCRIPTION = "aaaaaaaa-0000-0000-0000-000000000001"
VAULT_SUBSCRIPTION = "00000000-0000-0000-0000-000000000002"
SITE_GROUP = f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg-plant"
LOCATION_TYPE = "Microsoft.ExtendedLocation/customLocations"
CLUSTER_TYPE = "Microsoft.Kubernetes/connectedClusters"
VAULT_TYPE = "Microsoft.KeyVault/vaults"
# Each refusal says where the Site stopped and what to do next.
STOPPED = "so Site Ops stopped this Site before reading it, and no later step ran."
MALFORMED = f"{STOPPED} Inspect the resource that names this ID in Azure."
MANAGE = "Manage this instance with the Azure CLI, such as az iot ops, or your own templates."
LAYOUT = (
    "Site Ops supports an instance whose custom location and Arc cluster are in the Site's subscription and "
    "resource group."
)
RESOLVERS = {
    "custom location": ("templates/common/modules/resolve-custom-location.bicep", "customLocationResourceId",
                        LOCATION_TYPE, "plant-location"),
    "Arc cluster": ("templates/common/modules/resolve-cluster.bicep", "connectedClusterResourceId", CLUSTER_TYPE,
                    "plant-arc"),
}


def _form(kind: str) -> str:
    return f"/subscriptions/<subscription>/resourceGroups/<group>/providers/{kind}/<name>"


@pytest.fixture(scope="module")
def site(tmp_path_factory) -> Path:
    """A copy of the templates these checks deploy, so snapshots write nothing into the workspace."""
    root = tmp_path_factory.mktemp("site-scope")
    for relative in ("common", "secretsync", "aio/modules"):
        shutil.copytree(WORKSPACE_PATH / "templates" / relative, root / "templates" / relative)
    (root / "probe.bicep").write_text(
        f"import {{ isResourceIdOf, siteResourceProblem }} from '{LIBRARY}'\n"
        "param cases array\n"
        "output shapes array = map(cases, case => isResourceIdOf(case[0], case[1]))\n"
        "output problems array = map(cases, case => siteResourceProblem('custom location', case[0], case[1], 'S.'))\n",
        encoding="utf-8",
    )
    return root


def _snapshot(folder: Path, name: str, template: str, parameters: dict) -> subprocess.CompletedProcess:
    """`az bicep snapshot` of a template, deployed by a Site in rg-plant."""
    lines = [f"using '{template}'"] + [f"param {key} = {_bicep(value)}" for key, value in parameters.items()]
    (folder / f"{name}.bicepparam").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return subprocess.run(
        [az_path(), "bicep", "snapshot", "--file", str(folder / f"{name}.bicepparam"),
         "--subscription-id", SITE_SUBSCRIPTION, "--resource-group", "rg-plant",
         "--tenant-id", "00000000-0000-0000-0000-0000000000aa", "--location", "westeurope"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=folder,
    )


def _document(folder: Path, name: str, template: str, parameters: dict) -> dict:
    result = _snapshot(folder, name, template, parameters)
    assert result.returncode == 0, result.stderr
    return json.loads((folder / f"{name}.snapshot.json").read_text(encoding="utf-8"))


def _refused(folder: Path, name: str, template: str, parameters: dict) -> str:
    result = _snapshot(folder, name, template, parameters)
    assert result.returncode != 0, f"{name} was not refused"
    assert not (folder / f"{name}.snapshot.json").exists()
    return " ".join(result.stderr.split())


def _id(kind: str, name: str, group: str = SITE_GROUP) -> str:
    return f"{group}/providers/{kind}/{name}"


class TestForm:
    @pytest.mark.parametrize(("value", "kind"), [
        pytest.param("", LOCATION_TYPE, id="empty"),
        pytest.param(f"/subscriptions//resourceGroups/rg-plant/providers/{LOCATION_TYPE}/plant-location",
                     LOCATION_TYPE, id="empty-subscription"),
        pytest.param(f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups//providers/{LOCATION_TYPE}/plant-location",
                     LOCATION_TYPE, id="empty-group"),
        pytest.param(_id(LOCATION_TYPE, ""), LOCATION_TYPE, id="empty-name"),
        pytest.param(_id(LOCATION_TYPE, "plant-location") + "/", LOCATION_TYPE, id="trailing-slash"),
        pytest.param(_id(VAULT_TYPE, "plant-location"), LOCATION_TYPE, id="another-type"),
        pytest.param(_id(LOCATION_TYPE, "plant-location").lstrip("/"), LOCATION_TYPE, id="no-leading-slash"),
        pytest.param(_id(LOCATION_TYPE, "plant-location").replace("resourceGroups", "resourceGroupz"),
                     LOCATION_TYPE, id="another-segment"),
        pytest.param(_id(CLUSTER_TYPE, "plant-arc") + "/providers/Microsoft.KubernetesConfiguration/extensions/x",
                     CLUSTER_TYPE, id="child-resource"),
        pytest.param("plant-location", LOCATION_TYPE, id="name-only"),
        pytest.param(_id(LOCATION_TYPE, "plant-location") + "?api-version=2021-08-31-preview", LOCATION_TYPE,
                     id="query-string"),
        pytest.param(_id(LOCATION_TYPE, "plant-location") + "#fragment", LOCATION_TYPE, id="fragment"),
        pytest.param(_id(LOCATION_TYPE, "plant-location%2fother"), LOCATION_TYPE, id="percent-encoding"),
        pytest.param(_id(LOCATION_TYPE, "plant-location", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg\\plant"),
                     LOCATION_TYPE, id="backslash"),
        pytest.param(_id(LOCATION_TYPE, "plant-location", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/ "),
                     LOCATION_TYPE, id="whitespace-group"),
        pytest.param(f"/subscriptions/  /resourceGroups/rg-plant/providers/{LOCATION_TYPE}/plant-location",
                     LOCATION_TYPE, id="whitespace-subscription"),
        pytest.param(_id(LOCATION_TYPE, " plant-location"), LOCATION_TYPE, id="leading-whitespace"),
        pytest.param(_id(LOCATION_TYPE, "."), LOCATION_TYPE, id="dot-name"),
        pytest.param(_id(LOCATION_TYPE, "plant-location", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/.."),
                     LOCATION_TYPE, id="dot-dot-group"),
        pytest.param(f"/subscriptions/../resourceGroups/rg-plant/providers/{LOCATION_TYPE}/plant-location",
                     LOCATION_TYPE, id="dot-dot-subscription"),
        pytest.param(_id(LOCATION_TYPE, "plant location"), LOCATION_TYPE, id="interior-space"),
        pytest.param(_id(LOCATION_TYPE, "plant-location", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg\tplant"),
                     LOCATION_TYPE, id="interior-tab"),
        pytest.param(_id(LOCATION_TYPE, "plant\nlocation"), LOCATION_TYPE, id="interior-newline"),
        pytest.param(_id(LOCATION_TYPE, "plant\rlocation"), LOCATION_TYPE, id="interior-carriage-return"),
    ])
    def test_a_malformed_id_is_refused_before_any_segment_is_read(self, site, value, kind):
        outputs = _document(site, f"form-{zlib.crc32(value.encode())}", "probe.bicep", {"cases": [[value, kind]]})
        assert outputs["outputs"]["shapes"] == [False]
        assert outputs["outputs"]["problems"] == [
            f"The custom location ID '{value}' does not have the form {_form(kind)}, {MALFORMED}"
        ]

    def test_an_id_in_the_sites_group_passes_whatever_its_case(self, site):
        cases = [
            [_id(LOCATION_TYPE, "plant-location"), LOCATION_TYPE],
            [_id(LOCATION_TYPE, "plant-location").upper(), LOCATION_TYPE],
            [_id("microsoft.extendedlocation/customlocations", "plant-location").replace("resourceGroups",
                                                                                        "resourcegroups"),
             LOCATION_TYPE],
            [_id(LOCATION_TYPE, "plant.location_(1)"), LOCATION_TYPE],
        ]
        outputs = _document(site, "form-site", "probe.bicep", {"cases": cases})["outputs"]
        assert outputs == {"shapes": [True] * 4, "problems": [""] * 4}

    def test_the_whitespace_rule_has_the_bound_that_the_library_states(self, site, workspace):
        """The form check refuses ASCII whitespace anywhere in a segment and any whitespace around it. Other
        whitespace inside a segment is for the provider's name rules to refuse."""
        library = (workspace / LIBRARY).read_text(encoding="utf-8")
        assert "no ASCII space, tab, carriage return or line feed" in " ".join(library.replace("//", "").split())
        cases = [
            [_id(LOCATION_TYPE, "\u00a0plant-location"), LOCATION_TYPE],
            [_id(LOCATION_TYPE, "plant-location\u2003"), LOCATION_TYPE],
            [_id(LOCATION_TYPE, "plant location"), LOCATION_TYPE],
            [_id(LOCATION_TYPE, "plant\u00a0location"), LOCATION_TYPE],
        ]
        outputs = _document(site, "form-whitespace-bound", "probe.bicep", {"cases": cases})["outputs"]
        assert outputs["shapes"] == [False, False, False, True]

    def test_an_id_outside_the_sites_group_is_named_with_the_stop_and_nothing_it_did_not_read(self, site):
        """The refusal names the ID it was given and says that the Site stopped before the read, without
        an ID of a resource with the same name in the Site's group, which Site Ops never read."""
        others = [
            _id(LOCATION_TYPE, "plant-location", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg-other"),
            _id(LOCATION_TYPE, "plant-location", f"/subscriptions/{VAULT_SUBSCRIPTION}/resourceGroups/rg-plant"),
        ]
        outputs = _document(site, "form-other", "probe.bicep", {"cases": [[other, LOCATION_TYPE] for other in others]})
        assert outputs["outputs"]["problems"] == [
            f"The custom location {other} is outside the Site's subscription and resource group, {STOPPED} S. {MANAGE}"
            for other in others
        ]

    def test_the_migration_guide_quotes_the_refusal_of_the_resolve_aio_route(self, site, workspace):
        guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
        section = guide.replace("\r\n", "\n").split("### Instance resources in the Site's resource group\n", 1)[1]
        (quoted,) = re.findall(r"```text\n(.*?)\n```", section.split("\n### ", 1)[0], re.DOTALL)
        subject = _resolve_aio_subjects(workspace)["resolvedCl"]
        named = re.match(rf"The {re.escape(subject)} (\S+) ", quoted).group(1)
        message = _refused(site, "resolver-guide", RESOLVERS["custom location"][0],
                           {"customLocationResourceId": named, "subject": subject})
        assert quoted in message


class TestResolvers:
    @pytest.mark.parametrize("what", RESOLVERS)
    @pytest.mark.parametrize("group", [
        pytest.param(f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg-other", id="another-group"),
        pytest.param(f"/subscriptions/{VAULT_SUBSCRIPTION}/resourceGroups/rg-plant", id="another-subscription"),
    ])
    def test_an_id_outside_the_site_is_refused_before_the_read(self, site, what, group):
        template, parameter, kind, name = RESOLVERS[what]
        other = _id(kind, name, group)
        message = _refused(site, f"resolver-{name}-{group.split('/')[-1]}-{group.split('/')[2][-1]}", template,
                           {parameter: other})
        assert (f"The {what} {other} is outside the Site's subscription and resource group, {STOPPED} {LAYOUT} "
                f"{MANAGE}") in message

    @pytest.mark.parametrize("what", RESOLVERS)
    @pytest.mark.parametrize("value", ["", "/", "?api-version=2024-07-15-preview"],
                             ids=["empty", "trailing-slash", "query-string"])
    def test_a_malformed_id_is_refused_with_its_form(self, site, what, value):
        template, parameter, kind, name = RESOLVERS[what]
        given = "" if value == "" else _id(kind, name) + value
        message = _refused(site, f"resolver-form-{name}-{zlib.crc32(value.encode())}", template, {parameter: given})
        assert f"The {what} ID '{given}' does not have the form {_form(kind)}, {MALFORMED}" in message

    @pytest.mark.parametrize("what", RESOLVERS)
    def test_an_id_in_the_sites_group_resolves_whatever_its_case(self, site, what):
        template, parameter, kind, name = RESOLVERS[what]
        document = _document(site, f"resolver-case-{name}", template, {parameter: _id(kind, name).upper()})
        assert document["outputs"]["name"] == name.upper()

    def test_resolve_aio_reads_through_both_resolvers(self, workspace):
        source = (workspace / "templates" / "aio" / "resolve-aio.bicep").read_text(encoding="utf-8")
        assert "module resolvedCl '../common/modules/resolve-custom-location.bicep'" in source
        assert "module resolvedCluster '../common/modules/resolve-cluster.bicep'" in source
        assert "connectedClusterResourceId: resolvedCl.outputs.hostResourceId" in source

    def test_every_route_names_the_owner_of_the_id_it_refuses(self, workspace):
        """Both routes that read an instance's custom location and its Arc cluster name what owns each ID,
        as the upgrade checks do."""
        assert _resolve_aio_subjects(workspace) == {
            "resolvedCl": "instance's custom location", "resolvedCluster": "custom location's Arc cluster",
        }
        upgrade = _compiled_resources(workspace / "templates" / "aio" / "upgrade" / "resolve-aio-extension.bicep")
        assert upgrade["customLocation"]["properties"]["parameters"]["subject"] == {
            "value": "instance's custom location",
        }

    @pytest.mark.parametrize("what", RESOLVERS)
    def test_a_subject_names_the_owner_in_each_refusal(self, site, what):
        template, parameter, kind, name = RESOLVERS[what]
        subject = f"instance's {what}"
        other = _id(kind, name, f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/rg-other")
        outside = _refused(site, f"resolver-subject-{name}", template, {parameter: other, "subject": subject})
        assert f"The {subject} {other} is outside the Site's subscription and resource group" in outside
        malformed = _refused(site, f"resolver-subject-form-{name}", template, {parameter: name, "subject": subject})
        assert f"The {subject} ID '{name}' does not have the form {_form(kind)}, {MALFORMED}" in malformed


SECRETSYNC = "templates/secretsync/enable-secretsync.bicep"
SYNC = "templates/secretsync/sync-secrets.bicep"
ENABLEMENT = {
    "aioInstanceName": "plant-aio",
    "customLocationId": _id(LOCATION_TYPE, "plant-location"),
    "customLocationName": "plant-location",
    "customLocationNamespace": "azure-iot-operations",
    "connectedClusterName": "plant-arc",
    "oidcIssuerUrl": "https://oidc.example.test/plant/",
    "instanceLocation": "westeurope",
    "schemaRegistryResourceId": _id("Microsoft.DeviceRegistry/schemaRegistries", "plant-registry"),
    "aioApiVersion": "2026-07-01",
}
SECRETS = {
    "keyVaultName": "shared-kv",
    "customLocationName": "plant-location",
    "spcName": "spc-plant",
    "managedIdentityClientId": "00000000-0000-0000-0000-0000000000cc",
    "instanceLocation": "westeurope",
    "secrets": [{"secretName": "written"}, {"secretName": "present", "createInKv": False}],
    "secretValues": {"written": "sample-value"},
}


def _vault(subscription: str, group: str, name: str = "shared-kv") -> str:
    return _id(VAULT_TYPE, name, f"/subscriptions/{subscription}/resourceGroups/{group}")


BACKSLASH_VAULT = _vault(VAULT_SUBSCRIPTION, "rg\\vault")
SHARED_VAULT = _vault(VAULT_SUBSCRIPTION, "rg-shared")
ENABLED_VAULT = _vault(SITE_SUBSCRIPTION, "rg-plant", "enabled-kv")
# The parameter file that the v1.0.0b7 sample and Secret Sync guide attach to the sync-secrets step.
B7_SYNC_INPUTS = {
    "keyVaultName": "{{ steps.secretsync.outputs.keyVaultName }}",
    "spcName": "{{ steps.secretsync.outputs.spcResourceName }}",
    "managedIdentityClientId": "{{ steps.secretsync.outputs.managedIdentityClientId }}",
    "customLocationName": "{{ steps.resolve-aio.outputs.customLocationName }}",
    "instanceLocation": "{{ steps.resolve-aio.outputs.instanceLocation }}",
}


def _resources(document: dict, kind: str) -> list[dict]:
    return [resource for resource in document["predictedResources"] if resource["type"] == kind]


class TestEnablementVault:
    @pytest.mark.parametrize("subscription", [SITE_SUBSCRIPTION, VAULT_SUBSCRIPTION],
                             ids=["another-group", "another-subscription"])
    def test_roles_are_assigned_on_the_vault_where_it_is(self, site, subscription):
        vault = _vault(subscription, "rg-vault")
        document = _document(site, f"enable-{subscription[-1]}", SECRETSYNC,
                             {**ENABLEMENT, "existingKeyVaultResourceId": vault})
        roles = _resources(document, "Microsoft.Authorization/roleAssignments")
        assert len(roles) == 2
        assert all(role["id"].startswith(f"[extensionResourceId('{vault}', ") for role in roles), roles
        (spc,) = _resources(document, "Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses")
        assert spc["properties"]["keyvaultName"] == "shared-kv"
        assert not _resources(document, VAULT_TYPE)

    @pytest.mark.parametrize("value", [
        pytest.param(_vault(VAULT_SUBSCRIPTION, "rg-vault") + "/", id="trailing-slash"),
        pytest.param(_id("Microsoft.KeyVault/managedHSMs", "shared-hsm"), id="another-type"),
        pytest.param("shared-kv", id="name-only"),
        pytest.param(_vault(VAULT_SUBSCRIPTION, "rg-vault") + "?api-version=2023-07-01", id="query-string"),
        pytest.param(_vault(VAULT_SUBSCRIPTION, ".."), id="dot-dot-group"),
    ])
    def test_a_value_that_is_not_a_vault_id_is_refused(self, site, value):
        message = _refused(site, f"enable-form-{zlib.crc32(value.encode())}", SECRETSYNC,
                           {**ENABLEMENT, "existingKeyVaultResourceId": value})
        # The refusal names only the writes that take the vault from the checked ID. The managed identity and
        # its federated credential do not, so it claims nothing about them.
        assert (f"'{value}' is not a Key Vault resource ID, so Secret Sync enablement stopped before it assigned any "
                "Key Vault role or wrote the Secret Provider Class. Set existingKeyVaultResourceId to "
                f"{_form(VAULT_TYPE)}.") in message
        assert "changed anything" not in message

    def test_without_a_vault_id_a_new_vault_is_created_in_the_sites_group(self, site):
        document = _document(site, "enable-new", SECRETSYNC, ENABLEMENT)
        (vault,) = _resources(document, VAULT_TYPE)
        assert vault["id"].startswith(f"{SITE_GROUP}/providers/{VAULT_TYPE}/kvaio")
        roles = _resources(document, "Microsoft.Authorization/roleAssignments")
        assert len(roles) == 2 and all(f"'{vault['id']}'" in role["id"] for role in roles), roles


# Each guide that states the permissions for an existing vault covers a vault in another subscription.
VAULT_PERMISSION_GUIDES = (
    "docs/secret-sync.md", "docs/ci-cd-setup.md", "workspaces/iot-operations/manifests/aio-install/README.md",
    "workspaces/iot-operations/manifests/secretsync/README.md", "plugins/siteops/skills/deploy-aio/SKILL.md",
)


@pytest.mark.parametrize("guide", VAULT_PERMISSION_GUIDES)
def test_every_vault_permission_note_covers_another_subscription(guide):
    text = " ".join((WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").split())
    assert "another resource group or subscription" in text, guide


@pytest.mark.parametrize("guide", VAULT_PERMISSION_GUIDES)
def test_every_vault_permission_note_says_when_enablement_deploys_in_the_vaults_group(guide):
    """Enablement deploys in another vault group only for the role assignments, so skipping them needs no
    permission there."""
    text = " ".join((WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").replace("`", "").split())
    assert "unless skipSecretSyncKeyVaultRoleAssignments or skipAllRoleAssignments is true" in text, guide


def test_the_guides_reach_a_vault_in_another_subscription():
    """A vault in another subscription is reached through its own subscription, and the guided answer that
    reads only the Site's subscription points to the configured Site's vault ID."""
    root = WORKSPACE_PATH.parents[1] / "docs"
    lookup = (root / "secret-sync.md").read_text(encoding="utf-8")
    assert 'az keyvault show --name "$vault" --subscription "<vault-subscription-ID>"' in lookup
    for guide in ("secret-sync.md", "ci-cd-setup.md"):
        text = " ".join((root / guide).read_text(encoding="utf-8").replace("`", "").split())
        # sync-secrets writes each secret whose createInKv is true or absent, and a write needs both permissions.
        assert "sync-secrets deploys there to write each secret whose createInKv is true or omitted" in text, guide
        assert "permission to write the vault's secrets" in text, guide
    guided = " ".join((root / "guided-inputs.md").read_text(encoding="utf-8").split())
    assert guided.count("set `parameters.existingKeyVaultResourceId` on a configured Site") == 2


def test_the_vault_form_note_names_only_the_writes_it_guards():
    """A malformed existing vault ID stops the writes that take the vault from it, not the managed identity or its
    federated credential, so the guide claims no more than the refusal does."""
    text = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "secret-sync.md").read_text(encoding="utf-8").split())
    note = text.split("The value must be a Key Vault resource ID", 1)[1].split("The guided `existingVault`", 1)[0]
    assert ("When it is not, enablement stops before it assigns any Key Vault role or writes the Secret Provider "
            "Class") in note
    assert "before any change" not in note


SPC_TYPE = "Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses"
# sync-secrets refuses a vault before it writes a secret, and says so.
SYNC_STOPPED = "before it wrote any secret to a Key Vault."


class TestEnablementBoundClass:
    @pytest.mark.parametrize("value", [
        pytest.param(_id(SPC_TYPE, "spc-plant") + "/", id="trailing-slash"),
        pytest.param(_id(LOCATION_TYPE, "spc-plant"), id="another-type"),
        pytest.param("spc-plant", id="name-only"),
        pytest.param(_id(SPC_TYPE, "spc-plant", f"/subscriptions/{SITE_SUBSCRIPTION}/resourceGroups/.."),
                     id="dot-dot-group"),
    ])
    def test_a_bound_class_id_of_another_form_is_refused_before_the_read(self, site, value):
        message = _refused(site, f"enable-spc-{zlib.crc32(value.encode())}", SECRETSYNC,
                           {**ENABLEMENT, "existingSpcResourceId": value})
        assert (f"The instance's Secret Provider Class ID '{value}' does not have the form {_form(SPC_TYPE)}, so "
                "Secret Sync cannot read its objects, and enablement stopped before it wrote the class or updated the "
                "instance. Declare the Site's secrets, or set preserveExistingSpcObjects to false in the Site's "
                "parameters to skip the read and write the class with no objects.") in message
        assert "changed anything" not in message

    @pytest.mark.parametrize("parameters", [
        pytest.param({"preserveExistingSpcObjects": False}, id="read-skipped"),
        pytest.param({"secrets": [{"secretName": "declared"}]}, id="secrets-declared"),
    ])
    def test_a_bound_class_id_that_is_not_read_is_not_checked(self, site, parameters):
        document = _document(site, f"enable-spc-unread-{zlib.crc32(json.dumps(parameters).encode())}", SECRETSYNC,
                             {**ENABLEMENT, "existingSpcResourceId": "spc-plant", **parameters})
        assert len(_resources(document, SPC_TYPE)) == 1


class TestSyncSecretsVault:
    @pytest.mark.parametrize("vault_id", [None, ""], ids=["omitted", "cleared"])
    def test_without_a_vault_id_secrets_are_written_in_the_sites_group(self, site, vault_id):
        """The name alone keeps working for callers that pass no ID, and clearing the ID returns to it."""
        parameters = SECRETS if vault_id is None else {**SECRETS, "keyVaultResourceId": vault_id}
        document = _document(site, f"sync-name-{'omitted' if vault_id is None else 'cleared'}", SYNC, parameters)
        assert [secret["id"] for secret in _resources(document, "Microsoft.KeyVault/vaults/secrets")] == [
            f"{_vault(SITE_SUBSCRIPTION, 'rg-plant')}/secrets/written",
        ]
        (spc,) = _resources(document, "Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses")
        assert spc["properties"]["keyvaultName"] == "shared-kv"

    @pytest.mark.parametrize("subscription", [SITE_SUBSCRIPTION, VAULT_SUBSCRIPTION],
                             ids=["another-group", "another-subscription"])
    @pytest.mark.parametrize("name", [None, "Shared-KV", "stale-kv"], ids=["no-name", "same-name", "other-name"])
    def test_a_vault_id_decides_the_vault_whatever_name_another_tier_sets(self, site, subscription, name):
        """The ID names and locates the vault. A keyVaultName that a lower parameter tier or the Site sets, even
        for another vault, does not change where the secrets go or the vault that the class names."""
        vault = _vault(subscription, "rg-vault", "Shared-KV")
        parameters = {**SECRETS, "keyVaultResourceId": vault}
        if name is None:
            del parameters["keyVaultName"]
        else:
            parameters["keyVaultName"] = name
        document = _document(site, f"sync-id-{subscription[-1]}-{name or 'none'}", SYNC, parameters)
        assert [secret["id"] for secret in _resources(document, "Microsoft.KeyVault/vaults/secrets")] == [
            f"{vault}/secrets/written",
        ]
        (spc,) = _resources(document, "Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses")
        assert spc["properties"]["keyvaultName"] == "Shared-KV"
        assert len(_resources(document, "Microsoft.SecretSyncController/secretSyncs")) == 2

    def test_a_vault_id_with_no_secret_to_write_deploys_no_module(self, site, workspace):
        document = _document(site, "sync-id-none", SYNC, {
            **SECRETS, "keyVaultResourceId": _vault(VAULT_SUBSCRIPTION, "rg-vault"),
            "secrets": [{"secretName": "present", "createInKv": False}], "secretValues": {},
        })
        assert not _resources(document, "Microsoft.KeyVault/vaults/secrets")
        (module,) = [resource for name, resource in _compiled_resources(workspace / SYNC).items()
                     if resource["type"] == "Microsoft.Resources/deployments"]
        assert module["condition"].startswith("[and(not(empty(parameters('keyVaultResourceId')))")
        assert "kv-secrets-" in module["name"] and "resourceGroup().id" in module["name"]
        assert module["properties"]["parameters"]["secretValues"] == {"value": "[parameters('secretValues')]"}
        inner = module["properties"]["template"]["parameters"]["secretValues"]
        assert inner["type"] == "secureObject"

    @pytest.mark.parametrize(("value", "message"), [
        pytest.param(_vault(VAULT_SUBSCRIPTION, "rg-vault") + "/",
                     f"'{_vault(VAULT_SUBSCRIPTION, 'rg-vault')}/' is not a Key Vault resource ID, so Site Ops stopped {SYNC_STOPPED} Set "
                     f"keyVaultResourceId to {_form(VAULT_TYPE)}.", id="trailing-slash"),
        pytest.param(BACKSLASH_VAULT,
                     f"'{BACKSLASH_VAULT}' is not a Key Vault resource ID, so Site Ops stopped {SYNC_STOPPED} Set keyVaultResourceId to "
                     f"{_form(VAULT_TYPE)}.", id="backslash"),
        pytest.param(_vault(VAULT_SUBSCRIPTION, "rg-vault", "shared-kv%20"),
                     f"'{_vault(VAULT_SUBSCRIPTION, 'rg-vault', 'shared-kv%20')}' is not a Key Vault resource ID, so Site Ops "
                     f"stopped {SYNC_STOPPED} Set "
                     f"keyVaultResourceId to {_form(VAULT_TYPE)}.", id="percent-encoding"),
    ])
    def test_a_value_that_is_not_a_vault_id_is_refused(self, site, value, message):
        assert message in _refused(site, f"sync-refused-{zlib.crc32(value.encode())}", SYNC,
                                   {**SECRETS, "keyVaultResourceId": value})

    def test_without_a_vault_id_or_name_nothing_is_written(self, site):
        parameters = {key: value for key, value in SECRETS.items() if key != "keyVaultName"}
        assert ("sync-secrets names no Key Vault, so Site Ops stopped before it wrote any secret to a Key Vault. Set "
                "keyVaultResourceId to the Key Vault's resource ID, or keyVaultName to the name of a Key Vault in the "
                "deployment's resource group.") in _refused(site, "sync-no-vault", SYNC, parameters)

    def test_the_sample_passes_the_vault_that_enablement_used(self, workspace):
        inputs = yaml.safe_load((workspace / "samples" / "secretsync-sample" / "inputs.yaml").read_text(
            encoding="utf-8"))
        assert inputs["keyVaultResourceId"] == "{{ steps.secretsync.outputs.keyVaultResourceId }}"

    @pytest.mark.parametrize("source", ["site", "manifest"])
    @pytest.mark.parametrize(("remedy", "vault"), [
        pytest.param(None, SHARED_VAULT, id="released-binding"),
        pytest.param("chain", ENABLED_VAULT, id="chained"),
        pytest.param("clear", _vault(SITE_SUBSCRIPTION, "rg-plant", "plant-kv"), id="cleared"),
    ])
    def test_a_step_that_chains_only_the_name_takes_a_shared_id_until_the_guides_remedy(
        self, site, workspace, tmp_path, monkeypatch, source, remedy, vault,
    ):
        """v1.0.0b7's sync-secrets declared no keyVaultResourceId, so a step that chained only keyVaultName never
        received a shared one. It now does, and the ID decides the vault. Each remedy of the migration guide, added
        to the step as written, chooses the vault it says."""
        selectors = _planned_vault(workspace, tmp_path, monkeypatch, source, remedy)
        document = _document(site, f"sync-replay-{source}-{remedy}", SYNC, {**SECRETS, **selectors})
        assert [secret["id"] for secret in _resources(document, "Microsoft.KeyVault/vaults/secrets")] == [
            f"{vault}/secrets/written",
        ]
        (spc,) = _resources(document, SPC_TYPE)
        assert spc["properties"]["keyvaultName"] == vault.rsplit("/", 1)[1]


def _planned_vault(workspace: Path, folder: Path, monkeypatch, source: str, remedy: str | None) -> dict:
    """The vault parameters that sync-secrets receives in the prepared plan of a Manifest that keeps the step
    binding of v1.0.0b7 while its Site or a Manifest parameter file sets a shared vault ID."""
    path = workspace / "samples" / "secretsync-sample" / "manifest.yaml"
    manifest = Manifest.from_file(path, workspace_root=workspace)
    shared = {"keyVaultResourceId": SHARED_VAULT}
    (folder / "sites").mkdir()
    (folder / "sites" / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SITE_SUBSCRIPTION,
        "resourceGroup": "rg-plant", "location": "westeurope", "properties": {"aioRelease": "2609"},
        "parameters": {"aioInstanceName": "plant-aio", **(shared if source == "site" else {})},
    }), encoding="utf-8")
    if source == "manifest":
        (folder / "shared.yaml").write_text(yaml.safe_dump(shared), encoding="utf-8")
        manifest.parameters.append(str(folder / "shared.yaml"))
    step = next(step for step in manifest.steps if step.name == "sync-secrets")
    (folder / "inputs.yaml").write_text(yaml.safe_dump(B7_SYNC_INPUTS), encoding="utf-8")
    step.parameters[:] = [str(folder / "inputs.yaml")]
    if remedy is not None:
        guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
        section = guide.split("### Key Vault for synced secrets\n", 1)[1].split("\n### ", 1)[0]
        examples = dict(zip(("chain", "clear"), re.findall(r"```yaml\n(.*?)```", section, re.DOTALL), strict=True))
        (folder / "remedy.yaml").write_text(examples[remedy], encoding="utf-8")
        step.parameters.append(str(folder / "remedy.yaml"))
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: _session(folder))
    built = Orchestrator(workspace, site_config_root=folder).build_plan(
        path, selector="name=plant", intent=PlanIntent.EXECUTABLE, manifest=manifest,
    )
    assert built.status is PlanStatus.PLANNED and not built.diagnostics, built.diagnostics
    enabled = next(op.identity for op in built.plan.targets[0].operations if op.identity.step == "secretsync")
    outputs = {enabled: {"keyVaultName": "plant-kv", "keyVaultResourceId": ENABLED_VAULT}}
    return {
        name: resolve_plan_value(value, outputs) for name, value in _parameters(built.plan, "sync-secrets").items()
        if name in {"keyVaultName", "keyVaultResourceId"}
    }


def _compiled_resources(template: Path) -> dict:
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(template), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    resources = json.loads(result.stdout)["resources"]
    return resources if isinstance(resources, dict) else dict(enumerate(resources))


def _resolve_aio_subjects(workspace: Path) -> dict:
    """The subject that resolve-aio passes to each resolver module, by module."""
    resources = _compiled_resources(workspace / "templates" / "aio" / "resolve-aio.bicep").values()
    modules = {"resolvedCl": "'resolve-cl-", "resolvedCluster": "'resolve-cluster-"}
    return {
        module: next(resource for resource in resources if prefix in resource["name"])["properties"]["parameters"]
        .get("subject", {}).get("value")
        for module, prefix in modules.items()
    }


def test_the_migration_guide_claims_only_the_reads_that_are_checked(workspace):
    """The guide claims the protection for the custom location and the Arc cluster, which the routes
    check, says how the ADR namespace is found while resolve-aio takes it by name alone, and gives a
    way on for a layout that Site Ops does not run."""
    text = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
    (row,) = [line for line in text.splitlines() if line.startswith("| Run `secretsync`, `aio-resources`")]
    guide = " ".join(text.split())
    section = guide.split("### Instance resources in the Site's resource group", 1)[1].split(" ### ", 1)[0]
    for text in (section, row):
        assert "stops before it reads one in another subscription or resource group" in text, text
        assert "Azure CLI" in text, text
    resolve = (workspace / "templates" / "aio" / "resolve-aio.bicep").read_text(encoding="utf-8")
    if "last(split(activeInstance.adrNamespaceResourceId, '/'))" in resolve:
        assert "finds the ADR namespace by its name in the Site's resource group" in section
    # Only the consumers that take the namespace's name find it in the Site's group. Secret Sync takes its ID.
    reference = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "secret-sync.md").read_text(encoding="utf-8").split())
    for text in (section, reference):
        assert "the OPC UA solution sample take only the" in text, text
        assert "Secret Sync passes on the" in text, text
    assert "custom location, Arc cluster and ADR namespace are in the Site's" not in section
    assert "passes on only the name of the instance's ADR namespace" not in reference


def test_every_reader_of_a_named_id_checks_its_form_first(workspace):
    """Each template that turns the full ID of a custom location, an Arc cluster, a Key Vault or a
    Secret Provider Class into a lookup or a scope checks the ID's form first, and none of them reads a
    segment of such an ID through `last(split(...))` alone."""
    for relative, expected in {
        "templates/common/modules/resolve-custom-location.bicep": [
            "param subject string = 'custom location'", "siteResourceProblem(subject, customLocationResourceId",
        ],
        "templates/common/modules/resolve-cluster.bicep": [
            "param subject string = 'Arc cluster'", "siteResourceProblem(subject, connectedClusterResourceId",
        ],
        "templates/aio/upgrade/resolve-aio-extension.bicep": [
            "siteResourceProblem(\n  'instance\\'s custom location'", "siteResourceProblem(\n  'custom location\\'s Arc cluster'",
        ],
        "templates/secretsync/enable-secretsync.bicep": [
            "isResourceIdOf(existingKeyVaultResourceId", "isResourceIdOf(existingSpcResourceId",
        ],
        "templates/secretsync/sync-secrets.bicep": ["isResourceIdOf(keyVaultResourceId"],
    }.items():
        source = (workspace / relative).read_text(encoding="utf-8").replace("\r\n", "\n")
        for text in expected:
            assert text in source, (relative, text)
        assert not re.search(r"resourceId\([^)]*last\(split\(", source), relative
