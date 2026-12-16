"""Arc cluster readiness before AIO writes, on installation and on aio-upgrade.

The decision runs offline through `az bicep snapshot`.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.test_aio_upgrade_paths import _snapshot_document

LIBRARY = "templates/common/arc-readiness.bicep"
CHECK = Path("templates") / "aio" / "check-prerequisites.bicep"
INSTALL_COMPOSITIONS = (
    "manifests/aio-install/manifest.yaml",
    "samples/aio-with-opc-ua/manifest.yaml",
    "samples/aio-with-aksee-bootstrap/manifest.yaml",
)
STOPPED = "so Site Ops stopped this Site before any AIO write in resource group 'rg-plant'"
# Reconnecting deletes the cluster's Arc extensions, so the installation's remedy checks them first.
INSTALL_EXPIRED = "Check which extensions the cluster runs, connect it to Azure Arc again, then deploy again."
EXPIRED = (
    "Its Arc certificate expired. Connecting the cluster to Azure Arc again, as "
    "https://learn.microsoft.com/azure/azure-arc/kubernetes/faq#how-do-i-address-expired-azure-arc-enabled-kubernetes-resources "
    f"describes, deletes the cluster's Arc extensions. {INSTALL_EXPIRED}"
)


def _readiness(connectivity: str, provisioning: str) -> str:
    """The refusal for a cluster's state, an oracle written from the documented messages. Surrounding
    whitespace is not part of a state."""
    connectivity, provisioning = connectivity.strip(), provisioning.strip()
    if not connectivity:
        return f"Arc cluster 'plant-arc' reports no connectivity status, {STOPPED}. Inspect the cluster in Azure, then deploy again."
    if connectivity.lower() == "expired":
        return f"Arc cluster 'plant-arc' reports connectivity status {connectivity}, {STOPPED}. {EXPIRED}"
    if connectivity.lower() != "connected":
        return (f"Arc cluster 'plant-arc' reports connectivity status {connectivity}, not Connected, {STOPPED}. Check "
                "that the cluster's Arc agents are running and can reach Azure, then deploy again when the cluster "
                "shows Connected.")
    if not provisioning:
        return f"Arc cluster 'plant-arc' reports no provisioning state, {STOPPED}. Inspect the cluster in Azure, then deploy again."
    if provisioning.lower() != "succeeded":
        return (f"Arc cluster 'plant-arc' reports provisioning state {provisioning}, not Succeeded, {STOPPED}. Wait for "
                "the operation on the cluster to finish, or repair its Arc connection if it failed, then deploy again.")
    return ""


@pytest.fixture(scope="module")
def readiness(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("arc-readiness")
    shutil.copytree(WORKSPACE_PATH / "templates" / "common", root / "templates" / "common")
    (root / "probe.bicep").write_text(
        f"import {{ arcReadinessProblem }} from '{LIBRARY}'\n"
        "param cases array\n"
        "param stopped string\n"
        "param expired string\n"
        "output problems array = map(cases, case => arcReadinessProblem('plant-arc', case[0], case[1], stopped, "
        "'deploy again', expired))\n",
        encoding="utf-8",
    )
    return root


def test_each_connectivity_status_and_provisioning_state(readiness):
    cases = [
        ("Connected", "Succeeded"), ("connected", "SUCCEEDED"), ("Offline", "Succeeded"), ("Connecting", "Succeeded"),
        ("AgentNotInstalled", "Succeeded"), ("Expired", "Succeeded"), ("", "Succeeded"), ("Connected", "Updating"),
        ("Connected", "Accepted"), ("Connected", "Failed"), ("Connected", ""), ("Offline", "Updating"), ("", ""),
        (" \t", "Succeeded"), ("Connected", "  "), (" Connected ", "Succeeded\n"), ("Offline ", "Succeeded"),
    ]
    document = _snapshot_document(readiness, "states", "probe.bicep", {
        "cases": [list(case) for case in cases], "stopped": STOPPED, "expired": INSTALL_EXPIRED,
    })
    assert dict(zip(cases, document["outputs"]["problems"], strict=True)) == {
        case: _readiness(*case) for case in cases
    }


def test_the_install_check_reads_only_the_cluster_and_refuses_with_the_site_and_group(workspace):
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(workspace / CHECK), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    template = json.loads(result.stdout)
    resources = template["resources"]
    resources = list(resources.values()) if isinstance(resources, dict) else resources
    assert [(resource["type"], resource.get("existing")) for resource in resources] == [
        ("Microsoft.Kubernetes/connectedClusters", True),
    ]
    assert set(template["parameters"]) == {"clusterName"}
    source = " ".join((workspace / CHECK).read_text(encoding="utf-8").split())
    assert ("arcReadinessProblem( clusterName, cluster.properties.?connectivityStatus ?? '', "
            "cluster.properties.?provisioningState ?? '', 'so Site Ops stopped this Site before any AIO write in "
            f"resource group \\'${{resourceGroup().name}}\\'', 'deploy again', '{INSTALL_EXPIRED}' )") in source
    assert "output clusterId string = empty(readinessRefusal) ? cluster.id : fail(readinessRefusal)" in source


def test_the_migration_guide_quotes_the_refusals_as_the_check_words_them():
    guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = guide.split("### Arc cluster readiness\n", 1)[1].split("\n### ", 1)[0]
    (block,) = re.findall(r"```text\n(.*?)\n```", section, re.DOTALL)
    states = [("Offline", "Succeeded"), ("Connected", "Updating")]
    quoted = block.replace("munich-dev-arc", "plant-arc").replace("rg-iot-munich-dev", "rg-plant").splitlines()
    assert quoted == [_readiness(*state) for state in states]


def test_the_readiness_entry_names_what_the_check_reads_and_the_extra_operation():
    """Custom content that passes its own identity reaches the readiness refusal, so the readiness entry
    names the fields it must carry. The check is also one more operation for each Site."""
    guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = " ".join(guide.split("### Arc cluster readiness\n", 1)[1].split("\n### ", 1)[0].replace("`", "").split())
    assert ("passes its own identity to check-upgrade-path must include clusterConnectivityStatus and "
            "clusterProvisioningState") in section
    assert "runs it as one more operation for each Site" in " ".join(guide.split())


@pytest.mark.parametrize("guide", [
    "docs/migrating.md", "plugins/siteops/skills/troubleshoot-siteops/references/errors.md",
    "workspaces/iot-operations/manifests/aio-upgrade/README.md",
])
def test_every_guide_for_an_expired_cluster_warns_that_reconnecting_deletes_its_extensions(guide):
    """Reconnecting an expired cluster removes AIO with the other extensions, so an upgrade cannot resume
    and the instance needs a new installation."""
    text = (WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").replace("`", "")
    text = " ".join(re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text).split())
    assert "deletes the cluster's Arc extensions" in text, guide
    assert "new installation with aio-install" in text, guide


@pytest.mark.parametrize("guide", [
    "docs/getting-started.md", "docs/guided-inputs.md", "plugins/siteops/skills/deploy-aio/SKILL.md",
    "workspaces/iot-operations/manifests/aio-install/README.md", "workspaces/iot-operations/manifests/aio-install/entry.yaml",
])
def test_every_installation_guide_states_the_cluster_state_that_the_check_requires(guide):
    text = " ".join((WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").replace("`", "").split())
    assert "must report connectivity status Connected and provisioning state Succeeded" in text or (
        "unless the cluster reports connectivity status Connected and provisioning state Succeeded" in text
    ), guide


@pytest.mark.parametrize("composition", INSTALL_COMPOSITIONS)
def test_every_installation_checks_the_cluster_before_any_aio_write(workspace, composition):
    """check-aio-prerequisites follows the subscription step and any host bootstrap, and precedes every step that
    writes in the Site's resource group for AIO."""
    from siteops.models import Manifest

    steps = Manifest.from_file(workspace / composition, workspace_root=workspace).steps
    names = [step.name for step in steps]
    check = names.index("check-aio-prerequisites")
    assert names[check - 1] == "global-edge-site"
    assert {"edge-site", "schema-registry", "adr-ns", "aio-enablement", "aio-instance"} <= set(names[check + 1:])
    step = steps[check]
    assert (step.template, step.scope, step.when) == (CHECK.as_posix(), "resourceGroup", None)
