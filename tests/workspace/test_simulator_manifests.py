"""Both OPC PLC simulator copies keep the runtime contract that the live checks rely on.

The live suite waits for each simulator's readiness, reads its pods by label and records its
restarts, so the names it uses and the probe, resources and trust Job of each copy are checked
here, where a refresh of a copy from upstream would otherwise drop them unnoticed.
"""

from pathlib import Path

import pytest
import yaml

from tests.integration import test_opc_ua_solution_manifest as opc_ua
from tests.integration import test_resource_set_samples_manifest as resource_set
from tests.shell_helpers import run_script

SAMPLES = Path(__file__).resolve().parents[2] / "workspaces" / "iot-operations" / "samples"
COPIES = {
    "opc-ua-solution": (
        SAMPLES / "opc-ua-solution" / "opc-plc-simulator.k8s",
        (opc_ua.SIMULATOR_DEPLOYMENT_NAME, opc_ua.SIMULATOR_SERVICE_NAME,
         opc_ua.SIMULATOR_SELECTOR),
    ),
    "resource-set-composition": (
        SAMPLES / "resource-set-composition" / "opc-plc.k8s",
        (resource_set._SIMULATOR_DEPLOYMENT, resource_set._SIMULATOR_SERVICE,
         resource_set._SIMULATOR_SELECTOR),
    ),
}


def _objects(path: Path) -> dict[str, list[dict]]:
    objects: dict[str, list[dict]] = {}
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        objects.setdefault(document["kind"], []).append(document)
    return objects


@pytest.mark.parametrize("copy", COPIES)
def test_the_live_checks_name_the_simulator_the_copy_deploys(copy):
    path, (deployment_name, service_name, selector) = COPIES[copy]
    objects = _objects(path)
    [deployment], [service] = objects["Deployment"], objects["Service"]

    labels = deployment["spec"]["selector"]["matchLabels"]
    assert deployment["metadata"]["name"] == deployment_name
    assert service["metadata"]["name"] == service_name
    assert ",".join(f"{key}={value}" for key, value in sorted(labels.items())) == selector
    assert service["spec"]["selector"] == labels


@pytest.mark.parametrize("copy", COPIES)
def test_the_simulator_is_ready_only_while_its_port_accepts_connections(copy):
    objects = _objects(COPIES[copy][0])
    [container] = objects["Deployment"][0]["spec"]["template"]["spec"]["containers"]
    [service] = objects["Service"]

    assert [item["containerPort"] for item in container["ports"]] == [50000]
    assert container["readinessProbe"] == {
        "tcpSocket": {"port": 50000}, "initialDelaySeconds": 5, "periodSeconds": 5,
    }
    assert [item["targetPort"] for item in service["spec"]["ports"]] == [50000]


@pytest.mark.parametrize("copy", COPIES)
def test_each_simulator_requests_and_limits_the_reviewed_resources(copy):
    [container] = _objects(COPIES[copy][0])["Deployment"][0]["spec"]["template"]["spec"]["containers"]

    assert container["resources"] == {
        "requests": {"cpu": "100m", "memory": "256Mi"},
        "limits": {"cpu": "500m", "memory": "1Gi"},
    }


# Each copy's trust list and certificate. The connector's certificate and trust list are shared.
TRUST = {
    "opc-ua-solution": ("opc-plc-trust-list", "opc-plc-default-application-cert"),
    "resource-set-composition": ("resource-set-opc-plc-trust", "resource-set-opc-plc-cert"),
}
CONNECTOR_CERTIFICATE = "aio-opc-opcuabroker-default-application-cert"
CONNECTOR_TRUST = "aio-opc-ua-broker-trust-list"
# A Secret is missing at its first read and present after that. Reads and patches are logged.
KUBECTL = r"""
kubectl() {
  case "$*" in
    *"get secret "*)
      name=$(printf '%s\n' "$*" | sed -n 's/.*get secret \([^ ]*\).*/\1/p')
      echo "read $name" >> calls.log
      if [ ! -e "seen-$name" ]; then
        : > "seen-$name"
        case "$*" in *jsonpath*) return 0 ;; *) return 1 ;; esac
      fi
      case "$*" in *jsonpath*) printf 'Y2VydA==' ;; esac ;;
    *"create secret generic temp "*) printf '{"cert":"Y2VydA=="}' ;;
    *"patch secret "*)
      echo "patch $(printf '%s\n' "$*" | sed -n 's/.*patch secret \([^ ]*\).*/\1/p')" >> calls.log ;;
    *) echo "unexpected $*" >> calls.log; return 1 ;;
  esac
}
sleep() { :; }
"""


@pytest.mark.parametrize("copy", COPIES)
def test_the_trust_job_patches_each_trust_list_once_its_secrets_exist(copy, tmp_path):
    objects = _objects(COPIES[copy][0])
    [job], [script] = objects["Job"], objects["ConfigMap"]
    [body] = script["data"].values()
    simulator_trust, simulator_certificate = TRUST[copy]

    result = run_script(body, tmp_path, {}, shell_options=(), functions=KUBECTL)

    assert job["spec"]["backoffLimit"] == 6 and body.splitlines()[:2] == ["#!/bin/sh", "set -eu"]
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines() == [
        *[f"read {CONNECTOR_CERTIFICATE}"] * 2, f"patch {simulator_trust}",
        *[f"read {simulator_certificate}"] * 2, *[f"read {CONNECTOR_TRUST}"] * 2,
        f"patch {CONNECTOR_TRUST}",
    ]
