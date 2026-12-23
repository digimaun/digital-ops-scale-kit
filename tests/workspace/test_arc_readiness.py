"""Arc cluster readiness before AIO writes, on installation and on aio-upgrade.

The decision runs offline through `az bicep snapshot`.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.workspace.bicep_snapshot_helpers import _snapshot_document
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.readiness_helpers import INSTALL_EXPIRED, STOPPED, _readiness

LIBRARY = "templates/common/arc-readiness.bicep"
CHECK = Path("templates") / "aio" / "check-prerequisites.bicep"
INSTALL_COMPOSITIONS = (
    "manifests/aio-install/manifest.yaml",
    "samples/aio-with-opc-ua/manifest.yaml",
    "samples/aio-with-aksee-bootstrap/manifest.yaml",
)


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
    # A successful check proves the cluster ready, so the check returns only a status for fail() to decide.
    assert {name: output["type"] for name, output in template["outputs"].items()} == {"status": "string"}
    source = " ".join((workspace / CHECK).read_text(encoding="utf-8").split())
    assert ("arcReadinessProblem( clusterName, cluster.properties.?connectivityStatus ?? '', "
            "cluster.properties.?provisioningState ?? '', 'so Site Ops stopped this Site before any AIO write in "
            f"resource group \\'${{resourceGroup().name}}\\'', 'deploy again', '{INSTALL_EXPIRED}' )") in source
    assert "output status string = empty(readinessRefusal) ? 'ready' : fail(readinessRefusal)" in source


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
    # Automation that asserts operation counts reads the readiness entry, not the duplicate step bullet.
    # Against v1.0.0b7 the install also plans the Secret Sync check, so a count needs both.
    assert ("Against v1.0.0b7, aio-install plans two more operations for each Site: this check and "
            "check-secretsync-prerequisites, which a Site without Secret Sync plans as skipped.") in section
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


@pytest.mark.parametrize("guide", [
    "docs/getting-started.md", "docs/migrating.md", "docs/troubleshooting.md",
    "workspaces/iot-operations/manifests/aio-install/README.md",
])
def test_every_guide_reads_the_cluster_state_without_an_azure_cli_extension(guide):
    """The guides that tell the operator to check the cluster's state give one read only command that needs no
    Azure CLI extension and takes the subscription from the cluster's ID."""
    text = (WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8")
    assert ('az resource show --ids <cluster-ID> --query '
            '"[properties.connectivityStatus, properties.provisioningState]" --output tsv') in text, guide
    assert '--query "[connectivityStatus, provisioningState]"' not in text, guide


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
