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

    [port] = [item["containerPort"] for item in container["ports"]]
    assert container["readinessProbe"]["tcpSocket"]["port"] == port
    assert [item["targetPort"] for item in service["spec"]["ports"]] == [port]


def test_both_simulators_request_and_limit_the_same_resources():
    resources = []
    for path, _ in COPIES.values():
        [container] = _objects(path)["Deployment"][0]["spec"]["template"]["spec"]["containers"]
        resources.append(container["resources"])

    assert resources[0] == resources[1]
    assert set(resources[0]) == {"requests", "limits"}
    assert all(set(resources[0][kind]) == {"cpu", "memory"} for kind in ("requests", "limits"))


@pytest.mark.parametrize("copy", COPIES)
def test_the_trust_job_waits_for_its_certificates_and_retries(copy):
    objects = _objects(COPIES[copy][0])
    [job], [script] = objects["Job"], objects["ConfigMap"]
    [body] = script["data"].values()

    assert job["spec"]["backoffLimit"] == 6
    lines = body.splitlines()
    assert lines[:2] == ["#!/bin/sh", "set -eu"]
    assert "wait_for_certificate() {" in lines and "wait_for_secret() {" in lines
