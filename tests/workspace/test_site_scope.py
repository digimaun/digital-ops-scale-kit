"""Full resource IDs that content reads or writes through: their form, and the Site's scope.

The checks run offline through `az bicep snapshot`, in the deployment context of a Site in
subscription SITE_SUBSCRIPTION and resource group rg-plant.
"""

import json
import re
import shutil
import subprocess
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from siteops.models import Manifest
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanIntent, PlanStatus, resolve_plan_value
from tests.workspace.bicep_snapshot_helpers import _bicep, _given_reads
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.plan_helpers import _session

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
    return f"/subscriptions/<subscription-ID>/resourceGroups/<group>/providers/{kind}/<name>"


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

    def test_only_a_guid_is_a_subscription_id(self, site):
        """A display name is refused with the ID and its form. A GUID passes in either letter case, and in another
        subscription than the Site's."""
        guid = "0f8fad5b-d9cb-469f-a165-70867728950e"
        refused = ["Production", "not-a-subscription", guid.replace("-", ""), f"{{{guid}}}", guid[:-1], f"{guid}0",
                   guid.replace("d9cb-469f", "d9cb4-69f"), guid.replace("0f8f", "0g8f"), "-" * 36,
                   guid.replace("0f8f", "\uff10f8f"), "a" * 12_000]
        cases = [[_id(LOCATION_TYPE, "plant-location", f"/subscriptions/{value}/resourceGroups/rg-plant"), LOCATION_TYPE]
                 for value in [*refused, guid, guid.upper(), VAULT_SUBSCRIPTION]]
        outputs = _document(site, "form-subscription", "probe.bicep", {"cases": cases})["outputs"]
        assert outputs["shapes"] == [False] * len(refused) + [True] * 3
        for (value, kind), problem in zip(cases[:len(refused)], outputs["problems"], strict=False):
            assert problem == f"The custom location ID '{value}' does not have the form {_form(kind)}, {MALFORMED}"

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
        quoted = quoted.replace("<subscription>", SITE_SUBSCRIPTION)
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
    @pytest.mark.parametrize("change", [
        pytest.param(lambda given: "", id="empty"),
        pytest.param(lambda given: given + "/", id="trailing-slash"),
        pytest.param(lambda given: given + "?api-version=2024-07-15-preview", id="query-string"),
        pytest.param(lambda given: given.replace(SITE_SUBSCRIPTION, "Production"), id="subscription-name"),
    ])
    def test_a_malformed_id_is_refused_with_its_form(self, site, what, change):
        template, parameter, kind, name = RESOLVERS[what]
        given = change(_id(kind, name))
        message = _refused(site, f"resolver-form-{name}-{zlib.crc32(given.encode())}", template, {parameter: given})
        assert f"The {what} ID '{given}' does not have the form {_form(kind)}, {MALFORMED}" in message

    @pytest.mark.parametrize("what", RESOLVERS)
    def test_an_id_in_the_sites_group_resolves_whatever_its_case(self, site, what):
        template, parameter, kind, name = RESOLVERS[what]
        document = _document(site, f"resolver-case-{name}", template, {parameter: _id(kind, name).upper()})
        assert document["outputs"]["name"] == name.upper()

    @pytest.mark.parametrize("api", ["2025-10-01", "2026-03-01", "2026-07-01", "2026-10-01"])
    def test_an_instance_that_names_no_custom_location_gives_an_empty_id(self, site, api):
        """The resolver refuses the empty ID with its form, where the missing property would end the read with a
        template evaluation error."""
        reader = f"templates/aio/modules/resolve-instance-{api}.bicep"
        (site / "templates" / "aio" / "modules" / f"given-instance-{api}.bicep").write_text(
            _given_reads((site / reader).read_text(encoding="utf-8"), "instance"), encoding="utf-8")
        answer = {"location": "westeurope", "properties": {"schemaRegistryRef": {"resourceId": "registry"}}}
        location = _id(LOCATION_TYPE, "plant-location")
        for name, given, expected in (
            ("absent", {}, ""), ("unnamed", {"extendedLocation": {"type": "CustomLocation"}}, ""),
            ("null", {"extendedLocation": {"name": None}}, ""),
            ("named", {"extendedLocation": {"name": location}}, location),
        ):
            document = _document(site, f"instance-{api}-{name}", f"templates/aio/modules/given-instance-{api}.bicep",
                                 {"aioInstanceName": "plant-aio", "instance": {**answer, **given}})
            assert document["outputs"]["customLocationResourceId"] == expected, name

    def test_a_custom_location_that_names_no_cluster_gives_an_empty_id(self, site):
        template, parameter, kind, name = RESOLVERS["custom location"]
        folder = (site / template).parent
        (folder / "given-custom-location.bicep").write_text(
            _given_reads((site / template).read_text(encoding="utf-8"), "customLocation"), encoding="utf-8")
        cluster = _id(CLUSTER_TYPE, "plant-arc")
        for case, given, expected in (("absent", {}, ""), ("null", {"hostResourceId": None}, ""),
                                      ("named", {"hostResourceId": cluster}, cluster)):
            document = _document(site, f"location-{case}", "templates/common/modules/given-custom-location.bicep", {
                parameter: _id(kind, name),
                "customLocation": {"name": name, "id": _id(kind, name), "properties": {"namespace": "aio", **given}},
            })
            assert document["outputs"]["hostResourceId"] == expected, case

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
OPERATORS_VAULT = _vault(VAULT_SUBSCRIPTION, "rg-operators", "operators-kv")
# Where an operator can set a vault for sync-secrets, and what: each value omitted, cleared or set to the vault that
# enablement used, a vault of the operator or a shared one.
TIERS = ("manifest", "site", "earlier-step-file", "later-step-file")
OVERRIDES = [
    {key: value for key, value in (("keyVaultName", name), ("keyVaultResourceId", vault_id)) if value is not None}
    for name in (None, "", "Enabled-KV", "operators-kv")
    for vault_id in (None, "", ENABLED_VAULT, OPERATORS_VAULT, SHARED_VAULT)
]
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
        pytest.param(_vault("Production", "rg-vault"), id="subscription-name"),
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
        pytest.param(_id(SPC_TYPE, "spc-plant", "/subscriptions/Production/resourceGroups/rg-plant"),
                     id="subscription-name"),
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
    @pytest.mark.parametrize("name", [None, "", "sHARED-kv"], ids=["no-name", "cleared-name", "same-name"])
    def test_a_vault_id_locates_the_vault_with_or_without_its_name(self, site, subscription, name):
        """The ID alone is enough, and a name that differs from it only in case is the same vault."""
        vault = _vault(subscription, "rg-vault", "Shared-KV")
        parameters = {**SECRETS, "keyVaultResourceId": vault}
        if name is None:
            del parameters["keyVaultName"]
        else:
            parameters["keyVaultName"] = name
        document = _document(site, f"sync-id-{subscription[-1]}-{name}", SYNC, parameters)
        assert [secret["id"] for secret in _resources(document, "Microsoft.KeyVault/vaults/secrets")] == [
            f"{vault}/secrets/written",
        ]
        (spc,) = _resources(document, "Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses")
        assert spc["properties"]["keyvaultName"] == "Shared-KV"
        assert len(_resources(document, "Microsoft.SecretSyncController/secretSyncs")) == 2

    @pytest.mark.parametrize("secrets", [SECRETS["secrets"], [{"secretName": "present", "createInKv": False}]],
                             ids=["with-a-write", "no-write"])
    def test_two_vaults_are_refused_with_both_named(self, site, secrets):
        """The refusal also stops a deployment that writes no secret, because the class would name one of them."""
        assert _two_vaults("other-kv", "shared-kv") in _refused(site, f"sync-two-{len(secrets)}", SYNC, {
            **SECRETS, "keyVaultResourceId": _vault(SITE_SUBSCRIPTION, "rg-plant", "other-kv"), "secrets": secrets,
        })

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

    @pytest.mark.parametrize("name", ["shared-kv", ""], ids=["with-the-name", "id-alone"])
    @pytest.mark.parametrize("secrets", [SECRETS["secrets"], [{"secretName": "present", "createInKv": False}], []],
                             ids=["with-a-write", "no-write", "no-secrets"])
    def test_a_vault_id_with_a_subscription_name_never_rebinds_the_class(self, site, secrets, name):
        """The Secret Provider Class takes the vault's name from the ID, so the ID is refused also when there is no
        secret to write."""
        value = _vault("Production", "rg-shared")
        assert (f"'{value}' is not a Key Vault resource ID, so Site Ops stopped {SYNC_STOPPED} Set keyVaultResourceId to "
                f"{_form(VAULT_TYPE)}.") in _refused(site, f"sync-subscription-{len(secrets)}-{len(name)}", SYNC, {
                    **SECRETS, "keyVaultName": name, "keyVaultResourceId": value, "secrets": secrets})

    def test_without_a_vault_id_or_name_nothing_is_written(self, site):
        parameters = {key: value for key, value in SECRETS.items() if key != "keyVaultName"}
        assert ("sync-secrets names no Key Vault, so Site Ops stopped before it wrote any secret to a Key Vault. Set "
                "keyVaultResourceId to the Key Vault's resource ID, or keyVaultName to the name of a Key Vault in the "
                "deployment's resource group.") in _refused(site, "sync-no-vault", SYNC, parameters)

    @pytest.mark.parametrize("tier", TIERS)
    @pytest.mark.parametrize("binding", ["v1.0.0b7", "shipped"])
    def test_no_source_moves_the_secrets_to_a_vault_that_another_source_does_not_name(
        self, site, content, tmp_path, monkeypatch, vault_outcomes, binding, tier,
    ):
        """Each pair of values, set where an operator can set it, over the v1.0.0b7 chaining file and over the one
        in this content. The secrets and the class go to one vault that every nonempty value names, or nothing is
        written. A Manifest that v1.0.0b7 ran writes to the vault it wrote to there, unless the operator clears its
        name. The chained file outranks a value that the Site, a Manifest file or an earlier step file sets for the
        same parameter."""
        planned = _planned_vaults(content, tmp_path, monkeypatch, binding, tier, OVERRIDES)
        for override, selectors, outcome in zip(OVERRIDES, planned, vault_outcomes(site, planned), strict=True):
            chained = {"keyVaultName": "enabled-kv", **({} if binding == "v1.0.0b7" else
                                                        {"keyVaultResourceId": ENABLED_VAULT})}
            assert selectors == ({**chained, **override} if tier == "later-step-file" else {**override, **chained})
            name, vault_id = (selectors.get(key, "") for key in ("keyVaultName", "keyVaultResourceId"))
            if not name and not vault_id:
                assert "sync-secrets names no Key Vault, so Site Ops stopped" in outcome, override
            elif name and vault_id and name.casefold() != _name(vault_id).casefold():
                assert _two_vaults(_name(vault_id), name) in outcome, override
            else:
                assert outcome == (vault_id or _vault(SITE_SUBSCRIPTION, "rg-plant", name)), override
                released = override.get("keyVaultName", "enabled-kv") if tier == "later-step-file" else "enabled-kv"
                assert not released or _name(outcome).casefold() == released.casefold(), override

    @pytest.mark.parametrize(("binding", "tier", "override"), [
        pytest.param("shipped", "later-step-file", {"keyVaultName": "operators-kv"}, id="name-after-the-shipped-file"),
        pytest.param("v1.0.0b7", "site", {"keyVaultResourceId": SHARED_VAULT}, id="shared-id-on-the-site"),
        pytest.param("v1.0.0b7", "manifest", {"keyVaultResourceId": SHARED_VAULT}, id="shared-id-in-the-manifest"),
    ])
    def test_the_migration_guide_resolves_each_refusal_it_describes(
        self, site, content, tmp_path, monkeypatch, vault_outcomes, binding, tier, override,
    ):
        """Without a change, the step stops. Each example of the guide, added as written, chooses the vault it says:
        the one that keyVaultName names in the deployment resource group, or the one that the ID names."""
        guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
        section = guide.split("### Key Vault for synced secrets\n", 1)[1].split("\n### ", 1)[0]
        (quoted,) = re.findall(r"```text\n(.*?)\n```", section, re.DOTALL)
        assert quoted == _two_vaults("shared-kv", "plant-kv")
        keep_name, keep_id = re.findall(r"```yaml\n(.*?)```", section, re.DOTALL)

        for remedy in (None, keep_name, keep_id):
            folder = tmp_path / str(zlib.crc32((remedy or "").encode()))
            folder.mkdir()
            planned = _planned_vaults(content, folder, monkeypatch, binding, tier, [override], remedy)
            (outcome,) = vault_outcomes(site, planned)
            name = override.get("keyVaultName", "enabled-kv")
            vault_id = override.get("keyVaultResourceId", ENABLED_VAULT)
            assert {
                None: lambda: _two_vaults(_name(vault_id), name) in outcome,
                keep_name: lambda: outcome == _vault(SITE_SUBSCRIPTION, "rg-plant", name),
                keep_id: lambda: outcome == vault_id,
            }[remedy](), (remedy, outcome)


def _name(vault_id: str) -> str:
    return vault_id.rsplit("/", 1)[1]


def _two_vaults(from_id: str, name: str) -> str:
    return (f"keyVaultResourceId names the Key Vault {from_id}, and keyVaultName names {name}, so Site Ops stopped "
            f"{SYNC_STOPPED} In the step's last parameter file, set both to the same Key Vault, or clear one with an "
            "empty string.")


@pytest.fixture(scope="module")
def vault_outcomes():
    """For each set of vault parameters that sync-secrets receives, the vault that it writes to and that its Secret
    Provider Class names, or the refusal. Each distinct set is deployed once."""
    seen = {}

    def outcome(site: Path, key: tuple) -> str:
        name = f"sync-outcome-{zlib.crc32(repr(key).encode())}"
        others = {parameter: value for parameter, value in SECRETS.items() if parameter != "keyVaultName"}
        result = _snapshot(site, name, SYNC, {**others, **dict(key)})
        snapshot = site / f"{name}.snapshot.json"
        if result.returncode != 0:
            assert not snapshot.exists()
            return " ".join(result.stderr.split())
        document = json.loads(snapshot.read_text(encoding="utf-8"))
        (secret,) = _resources(document, "Microsoft.KeyVault/vaults/secrets")
        (spc,) = _resources(document, SPC_TYPE)
        vault = secret["id"].removesuffix("/secrets/written")
        assert spc["properties"]["keyvaultName"] == _name(vault)
        return vault

    def outcomes(site: Path, planned: list[dict]) -> list[str]:
        keys = [tuple(sorted(selectors.items())) for selectors in planned]
        new = [key for key in dict.fromkeys(keys) if key not in seen]
        with ThreadPoolExecutor(max_workers=4) as pool:
            seen.update(zip(new, pool.map(lambda key: outcome(site, key), new), strict=True))
        return [seen[key] for key in keys]

    return outcomes


@pytest.fixture(scope="module")
def content(tmp_path_factory) -> Path:
    """A copy of the workspace, because a parameter path that names a Site must be inside it."""
    return Path(shutil.copytree(WORKSPACE_PATH, tmp_path_factory.mktemp("content") / "iot-operations",
                                ignore=shutil.ignore_patterns("sites.local", ".siteops")))


def _planned_vaults(content: Path, folder: Path, monkeypatch, binding: str, tier: str, overrides: list[dict],
                    remedy: str | None = None) -> list[dict]:
    """The vault parameters that sync-secrets receives in the prepared plan, for a Site with each override. The
    override is set in one source, over the v1.0.0b7 chaining file or the one that the sample ships. A remedy is the
    step's last parameter file."""
    path = content / "samples" / "secretsync-sample" / "manifest.yaml"
    manifest = Manifest.from_file(path, workspace_root=content)
    (folder / "sites").mkdir()
    (content / "overrides").mkdir(exist_ok=True)
    for index, override in enumerate(overrides):
        (folder / "sites" / f"plant-{index:02}.yaml").write_text(yaml.safe_dump({
            "apiVersion": "siteops/v1", "kind": "Site", "name": f"plant-{index:02}", "subscription": SITE_SUBSCRIPTION,
            "resourceGroup": "rg-plant", "location": "westeurope", "properties": {"aioRelease": "2609"},
            "labels": {"fleet": "plants"},
            "parameters": {"aioInstanceName": "plant-aio", **(override if tier == "site" else {})},
        }), encoding="utf-8")
        (content / "overrides" / f"plant-{index:02}.yaml").write_text(yaml.safe_dump(override), encoding="utf-8")
    source = "overrides/{{ site.name }}.yaml"
    step = next(step for step in manifest.steps if step.name == "sync-secrets")
    if binding == "v1.0.0b7":
        (folder / "inputs.yaml").write_text(yaml.safe_dump(B7_SYNC_INPUTS), encoding="utf-8")
        step.parameters[:] = [str(folder / "inputs.yaml")]
    if tier == "manifest":
        manifest.parameters.append(source)
    elif tier == "earlier-step-file":
        step.parameters.insert(0, source)
    elif tier == "later-step-file":
        step.parameters.append(source)
    if remedy is not None:
        (folder / "remedy.yaml").write_text(remedy, encoding="utf-8")
        step.parameters.append(str(folder / "remedy.yaml"))
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: _session(folder))
    built = Orchestrator(content, site_config_root=folder).build_plan(
        path, selector="fleet=plants", intent=PlanIntent.EXECUTABLE, manifest=manifest,
    )
    assert built.status is PlanStatus.PLANNED and not built.diagnostics, built.diagnostics
    received = {}
    for target in built.plan.targets:
        operations = {operation.identity.step: operation for operation in target.operations}
        outputs = {operations["secretsync"].identity: {"keyVaultName": "enabled-kv",
                                                       "keyVaultResourceId": ENABLED_VAULT}}
        received[operations["sync-secrets"].identity.target] = {
            entry.key.value: resolve_plan_value(entry.value, outputs)
            for entry in operations["sync-secrets"].details.parameters.entries
            if entry.key.value in {"keyVaultName", "keyVaultResourceId"}
        }
    assert len(received) == len(overrides)
    return [received[key] for key in sorted(received)]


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
