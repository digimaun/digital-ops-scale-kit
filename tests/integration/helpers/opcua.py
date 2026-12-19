"""Diagnostic helpers specific to the OPC UA data path.

These helpers live in their own module (rather than `kube.py`) because
they hardcode Azure IoT Operations and Azure Device Registry CRD names,
namespace defaults, and asset/dataflow status schemas. Generic kubectl
primitives stay in `kube.py`.

The OPC UA sample provisions namespace-scoped Device Registry resources
(`Microsoft.DeviceRegistry/namespaces/devices` and `.../assets`), not the
legacy root-asset + asset-endpoint-profile pair. The cluster CRs project
into the group `namespaces.deviceregistry.microsoft.com` (kinds `Asset`
and `Device`). The diagnostic prefers `-A` across all namespaces so the
helper is robust to projection-namespace changes between AIO releases, and
falls back to the AIO namespace for a caller that holds only a namespace-scoped
binding. The fallback reports the original error's category when it finds
nothing, since a bare empty result would read as "the resource does not exist"
when the truth is "the query was refused, and the fallback looked in one
namespace".
"""

import subprocess
from typing import Any

from tests.integration.helpers.kube import (
    KubectlError,
    error_category,
    kubectl_json,
    kubectl_text,
    node_pressure,
    text_for_output,
)

_READ_ERRORS = (KubectlError, subprocess.TimeoutExpired, OSError)

# A failure message carries each simulator log's last lines. Each line is masked whole by the
# output masker's own pass, credentials and configured values included, then cut to a bounded
# length at its last space within the bound where it has one. So the cut cannot leave part of a
# credential or a value that only the masker would have known. A cut line ends with `...`.
SIMULATOR_LOG_LINES = 40
SIMULATOR_LOG_LINE_CHARS = 300
# The whole diagnosis is bounded too, since it holds every matched pod, container and connector
# query. The bound applies after masking and cuts at the last line end within it, or at the bound
# itself when one line is longer, and the cut is marked.
DIAGNOSTIC_CHARS = 50_000

# The fields reported for each container state. A termination message is free text, so it is
# left out.
_STATE_FIELDS = {
    "running": ("startedAt",),
    "waiting": ("reason",),
    "terminated": ("reason", "exitCode", "signal", "startedAt", "finishedAt"),
}


def _fields(source: Any, names: tuple[str, ...]) -> list[str]:
    """`name=value` for each named scalar in `source`. Booleans read in lower case."""
    rendered = []
    for name in names:
        value = source.get(name) if isinstance(source, dict) else None
        if isinstance(value, bool):
            rendered.append(f"{name}={str(value).lower()}")
        elif isinstance(value, (str, int)):
            rendered.append(f"{name}={value}")
    return rendered


def _state(state: Any) -> str:
    for kind, names in _STATE_FIELDS.items():
        detail = state.get(kind) if isinstance(state, dict) else None
        if isinstance(detail, dict):
            return " ".join([kind, *_fields(detail, names)])
    return "none"


def _conditions(conditions: Any) -> str:
    """Each pod condition that does not hold, or that names the pod unschedulable, as
    `type=status(reason)`. A condition message is free text, so it is left out."""
    rendered = []
    for condition in conditions if isinstance(conditions, list) else ():
        if not isinstance(condition, dict):
            continue
        kind, status = condition.get("type"), condition.get("status")
        reason = condition.get("reason")
        if not isinstance(kind, str) or not isinstance(status, str):
            continue
        if status != "True" or reason == "Unschedulable":
            rendered.append(f"{kind}={status}" + (f"({reason})" if isinstance(reason, str) else ""))
    return " ".join(rendered)


def _cut(line: str) -> str:
    if len(line) <= SIMULATOR_LOG_LINE_CHARS:
        return line
    head = line[:SIMULATOR_LOG_LINE_CHARS]
    space = max(head.rfind(" "), head.rfind("\t"))
    return f"{head[:space] if space > 0 else head}..."


def bounded_diagnosis(text: str) -> str:
    """Cut masked `text` to `DIAGNOSTIC_CHARS` and mark the cut. Mask first, since a cut can
    split a value that the masker finds only whole."""
    if len(text) <= DIAGNOSTIC_CHARS:
        return text
    end = text.rfind("\n", 0, DIAGNOSTIC_CHARS + 1)
    return f"{text[:end if end > 0 else DIAGNOSTIC_CHARS]}\n(diagnosis cut at {DIAGNOSTIC_CHARS} characters)"


def _bounded_log(text: str, site_name: str | None) -> str:
    lines = text.splitlines()[-SIMULATOR_LOG_LINES:]
    return "\n".join(_cut(text_for_output(line, site_name)) for line in lines) or "(empty)"


def dump_simulator_status(namespace: str, label_selector: str, site_name: str | None = None) -> str:
    """Return each simulator pod's state, its containers' state and recent logs, and the nodes'
    pressure conditions.

    A pod reports its phase, its QoS class and each condition that does not hold. A container
    reports its restart count, its state and the reason, exit code, signal and times of its last
    termination, which tell a memory kill from a crash. Each of its current and previous logs
    keeps its last `SIMULATOR_LOG_LINES` lines, each cut near `SIMULATOR_LOG_LINE_CHARS`
    characters. A pod or log read that fails reports its category, and a failed node read reports
    `nodePressure=unavailable`. When output is published, the text is masked with `text_for_output`
    for `site_name`, and the failure message then reaches the job log through the output
    masker. The masked text is bounded as a whole by `DIAGNOSTIC_CHARS`.
    """
    parts = [f"[Simulator pods matching `{label_selector}`]"]
    try:
        pods = kubectl_json(["get", "pods", "-n", namespace, "-l", label_selector])
        items = pods.get("items") if isinstance(pods, dict) else None
        if not items:
            parts.append("(no pod matches)")
    except _READ_ERRORS as e:
        items = None
        parts.append(f"(pods unavailable: {error_category(e)})")
    for pod in items if isinstance(items, list) else ():
        metadata = pod.get("metadata") if isinstance(pod, dict) else None
        status = pod.get("status") if isinstance(pod, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(name, str) or not isinstance(status, dict):
            continue
        parts.append(" ".join([f"Pod `{name}`:", *_fields(status, ("phase", "qosClass"))]))
        if conditions := _conditions(status.get("conditions")):
            parts.append(f"  conditions: {conditions}")
        for container in status.get("containerStatuses") or ():
            if not isinstance(container, dict) or not isinstance(container.get("name"), str):
                continue
            parts.append(
                " ".join([
                    f"Container `{container['name']}`:",
                    *_fields(container, ("restartCount", "ready")),
                ])
            )
            parts.append(f"  state: {_state(container.get('state'))}")
            parts.append(f"  lastState: {_state(container.get('lastState'))}")
            for label, flags in (("Previous log", ["--previous"]), ("Current log", [])):
                parts.append(f"  {label}, last {SIMULATOR_LOG_LINES} lines:")
                args = [
                    "logs", name, "-n", namespace, "-c", container["name"],
                    f"--tail={SIMULATOR_LOG_LINES}", *flags,
                ]
                try:
                    parts.append(_bounded_log(kubectl_text(args), site_name))
                except _READ_ERRORS as e:
                    parts.append(f"({label.lower()} unavailable: {error_category(e)})")
    try:
        nodes = kubectl_json(["get", "nodes"])
    except _READ_ERRORS:
        nodes = None
    parts.extend(["[Node pressure]", f"nodePressure={node_pressure(nodes)}"])
    return bounded_diagnosis(text_for_output("\n".join(parts), site_name))


def dump_opc_ua_connector_status(
    asset_name: str,
    dataflow_name: str,
    namespace: str,
    device_name: str,
    simulator_selector: str | None = None,
    site_name: str | None = None,
) -> str:
    """Return the .status of the OPC UA device, asset, and dataflow plus AIO pod phases.

    Args:
        asset_name: name of the ADR namespace asset that drives the OPC UA
            connector.
        dataflow_name: name of the dataflow CR that routes asset data to
            its destination.
        namespace: AIO namespace where the dataflow and AIO operator pods
            live, and the fallback scope for the cluster-wide queries.
        device_name: name of the device carrying the inbound endpoint the
            asset refers to. Its `spec.enabled` and endpoint names are
            reported, since a device that is not enabled presents no
            endpoint and the supervisor then skips every asset on it.
        simulator_selector: label selector of the simulator pods the
            device's endpoint reaches. When given, `dump_simulator_status`
            adds their state, logs and the node pressure conditions.
        site_name: the Site the failure is for. When output is published,
            the text is scrubbed with `text_for_output` for it.

    Returns the diagnostic text. Status fields, broad listings and bounded
    simulator logs, for a `pytest.fail` message that the output masker reads.
    A query that fails reports its error's category, never kubectl's text. The
    masked text is bounded as a whole by `DIAGNOSTIC_CHARS`.
    """
    assets = "assets.namespaces.deviceregistry.microsoft.com"
    devices = "devices.namespaces.deviceregistry.microsoft.com"
    asset_status = (
        'jsonpath={range .items[?(@.metadata.name=="' + asset_name + '")]}'
        "{.metadata.namespace}/{.metadata.name}:\n{.status}\n{end}"
    )
    device_state = (
        'jsonpath={range .items[?(@.metadata.name=="' + device_name + '")]}'
        "{.metadata.namespace}/{.metadata.name} enabled={.spec.enabled} "
        "inbound={.spec.endpoints.inbound}\nstatus={.status}\n{end}"
    )

    # Each entry is a label, the preferred query, and a namespaced fallback
    # for when cluster-wide read is refused.
    queries: list[tuple[str, list[str], list[str] | None]] = [
        (
            "Namespace assets",
            ["get", assets, "-A"],
            ["get", assets, "-n", namespace],
        ),
        (
            "Namespace devices",
            ["get", devices, "-A"],
            ["get", devices, "-n", namespace],
        ),
        (
            f"Asset `{asset_name}` .status",
            ["get", assets, "-A", "-o", asset_status],
            ["get", assets, "-n", namespace, "-o", asset_status],
        ),
        (
            f"Device `{device_name}` enabled, endpoints, and .status",
            ["get", devices, "-A", "-o", device_state],
            ["get", devices, "-n", namespace, "-o", device_state],
        ),
        (
            f"Dataflow `{dataflow_name}` .status",
            ["get", "dataflows.connectivity.iotoperations.azure.com",
             dataflow_name, "-n", namespace, "-o", "jsonpath={.status}"],
            None,
        ),
        (
            f"Pods in `{namespace}`",
            ["get", "pods", "-n", namespace, "--no-headers"],
            None,
        ),
    ]

    def _text(args: list[str], fallback: list[str] | None) -> str:
        try:
            return kubectl_text(args).strip()
        except _READ_ERRORS as e:
            if fallback is None:
                return f"(diagnostic query failed: {error_category(e)})"
            first = error_category(e)
        try:
            out = kubectl_text(fallback).strip()
        except _READ_ERRORS as e:
            second = error_category(e)
            return f"(cluster-wide query failed: {first}. Fallback also failed: {second})"
        # An empty fallback result is ambiguous on its own, so it carries the
        # reason the broader query was not available.
        return out or (
            f"(cluster-wide query failed: {first}. The fallback searched only "
            f"`{namespace}` and found nothing)"
        )

    parts: list[str] = []
    for label, args, fallback in queries:
        parts.append(f"[{label}]")
        parts.append(_text(args, fallback) or "(empty)")
        parts.append("")
    if simulator_selector is not None:
        parts.append(dump_simulator_status(namespace, simulator_selector, site_name))
    return bounded_diagnosis(text_for_output("\n".join(parts).rstrip(), site_name))
