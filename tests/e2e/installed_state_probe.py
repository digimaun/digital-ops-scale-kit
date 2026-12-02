#!/usr/bin/env python3
"""Probe the ARM reads that guided detection of an installed AIO release needs.

Each read is a GET. By default it runs vanilla `az rest --method get --url @-` with the
relative URL on stdin, as the Site Ops Azure CLI adapter does, and the probe follows each
`nextLink` itself. `--transport http` is a local evidence mode that sends the same GETs
with the Python standard library and a token from `az account get-access-token`. The
token stays in memory and is never printed, logged or written.

`--capture-fail` also records the error ARM returns when a template calls `fail()`. It
submits two templates that declare no resources with the `az deployment group create
--no-wait` and `show` calls that Site Ops makes, then deletes their deployment records.
It needs an identity that can create deployments in the resource group. `--max-seconds`
bounds the whole probe, and `--public-report` writes only codes, states, versions, counts
and booleans. Run with `--plan` first to see every request without starting a process.

Exit codes: 0 when every observed proof point passes, 1 when one fails, 2 for invalid
input, 3 for an internal error, 130 when interrupted.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import http.client
import json
import locale
import os
import re
import secrets
import signal
import ssl
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, unquote, urlsplit

REPORT_SCHEMA = "scalekit-installed-state-probe/v4"
USER_AGENT = "scalekit-installed-state-probe/4"

RESOURCE_GROUPS_API = "2021-04-01"
INSTANCES_JULY_API = "2026-07-01"
INSTANCES_OCTOBER_API = "2026-10-01"
CUSTOM_LOCATIONS_API = "2021-08-31-preview"
CONNECTED_CLUSTERS_API = "2024-07-15-preview"
EXTENSIONS_API = "2023-05-01"
KEY_VAULTS_API = "2023-07-01"

API_VERSIONS = {
    "Microsoft.Resources/resourceGroups": {
        "apiVersion": RESOURCE_GROUPS_API,
        "source": "Resource Groups - Get, for the missing group evidence read",
    },
    "Microsoft.IoTOperations/instances, July": {
        "apiVersion": INSTANCES_JULY_API,
        "source": "workspaces/iot-operations/manifests/secretsync/inputs.yaml and "
        "manifests/aio-upgrade/inputs.yaml pin the instance read to this API",
    },
    "Microsoft.IoTOperations/instances, October": {
        "apiVersion": INSTANCES_OCTOBER_API,
        "source": "The aioApiVersion of AIO release 2610",
    },
    "Microsoft.ExtendedLocation/customLocations": {
        "apiVersion": CUSTOM_LOCATIONS_API,
        "source": "workspaces/iot-operations/templates/common/modules/resolve-custom-location.bicep",
    },
    "Microsoft.Kubernetes/connectedClusters": {
        "apiVersion": CONNECTED_CLUSTERS_API,
        "source": "workspaces/iot-operations/templates/common/modules/resolve-cluster.bicep",
    },
    "Microsoft.KubernetesConfiguration/extensions": {
        "apiVersion": EXTENSIONS_API,
        "source": "workspaces/iot-operations/templates/aio/upgrade/modules/read-aio-extension.bicep",
    },
    "Microsoft.KeyVault/vaults": {
        "apiVersion": KEY_VAULTS_API,
        "source": "workspaces/iot-operations/templates/secretsync/sync-secrets.bicep",
    },
}

INSTANCE_NAMESPACE, INSTANCE_TYPE = "Microsoft.IoTOperations", "instances"
CUSTOM_LOCATION_NAMESPACE, CUSTOM_LOCATION_TYPE = "Microsoft.ExtendedLocation", "customLocations"
CLUSTER_NAMESPACE, CLUSTER_TYPE = "Microsoft.Kubernetes", "connectedClusters"
EXTENSION_NAMESPACE, EXTENSION_TYPE = "Microsoft.KubernetesConfiguration", "extensions"
VAULT_NAMESPACE, VAULT_TYPE = "Microsoft.KeyVault", "vaults"
AIO_EXTENSION_TYPE = "microsoft.iotoperations"
# Valid names that the probe expects to be absent, for the 403 and 404 evidence reads.
ABSENT_CLUSTER_NAME = "installed-state-probe-absent"
ABSENT_GROUP_SUFFIX = "-installed-state-probe-absent"
VERIFY_DISABLED_VARIABLE = "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION"

# Each listing has its own page, entry, byte and time budget inside the probe budget. One
# Azure CLI call gets 60 seconds and one read, a listing with its pages, gets 120.
LIST_MAX_PAGES = 4
LIST_MAX_ENTRIES = 64
LIST_MAX_BYTES = 2 * 1024 * 1024
LIST_MAX_SECONDS = 120.0
GET_MAX_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 60.0
PROBE_MAX_READS = 11
PROBE_MAX_READS_WITH_VAULT = 12
PROBE_MAX_BYTES = 10 * 1024 * 1024
PROBE_MAX_SECONDS = 300.0
GUIDED_CHAIN_SECONDS = 180.0
CLI_TIMEOUT_SECONDS = 60.0
CLI_MAX_BYTES = 64 * 1024
STDERR_MAX_BYTES = 64 * 1024
STDERR_TEXT_MAX_CHARS = 4096
ERROR_BODY_MAX_BYTES = 64 * 1024
STOP_SECONDS = 5.0

# Inferred action names. A denial's own action string confirms or corrects each one.
EXPECTED_ACTIONS = {
    "getInstanceJuly": "Microsoft.IoTOperations/instances/read",
    "getInstanceOctober": "Microsoft.IoTOperations/instances/read",
    "getCustomLocation": "Microsoft.ExtendedLocation/customLocations/read",
    "getCluster": "Microsoft.Kubernetes/connectedClusters/read",
    "listExtensions": "Microsoft.KubernetesConfiguration/extensions/read",
    "getKeyVault": "Microsoft.KeyVault/vaults/read",
    "getAbsentGroup": "Microsoft.Resources/subscriptions/resourceGroups/read",
    "getAbsentCluster": "Microsoft.Kubernetes/connectedClusters/read",
    "listAbsentClusterExtensions": "Microsoft.KubernetesConfiguration/extensions/read",
}
# Recorded as evidence. Guided detection does not need these reads to succeed.
INFORMATIONAL_STEPS = frozenset(
    {"getInstanceOctober", "getAbsentGroup", "getAbsentCluster", "listAbsentClusterExtensions"}
)
# The reads the guided Secret Sync chain makes, which share one time budget.
GUIDED_CHAIN_STEPS = frozenset({"getInstanceJuly", "getCustomLocation", "getCluster", "listExtensions", "getKeyVault"})

# The fail() capture submits these templates. Neither declares a resource. `parameters`
# refuses from its parameters alone and `existing` from an existing resource that the
# deployment reads, the two shapes that check templates use. Each deployment is named
# `isp-<capture ID>-<template>`, and each refusal message carries a new marker, so the
# capture attributes an error to fail() only when the marker comes back.
FAIL_DEPLOYMENT_PREFIX = "isp-"
FAIL_MESSAGE = "Installed state probe refusal {marker} from a template that declares no resources."
FAIL_SUBMIT_SECONDS = 60.0
FAIL_SHOW_SECONDS = 30.0
FAIL_POLL_SECONDS = 90.0
FAIL_POLL_INTERVAL_SECONDS = 5.0
FAIL_OPERATIONS_SECONDS = 30.0
FAIL_DELETE_SECONDS = 60.0
# Time a submitted template keeps for its cleanup: show, delete and show again.
FAIL_CLEANUP_RESERVE_SECONDS = 2 * FAIL_SHOW_SECONDS + FAIL_DELETE_SECONDS
FAIL_VARIANT_MIN_SECONDS = FAIL_SUBMIT_SECONDS + FAIL_SHOW_SECONDS + FAIL_CLEANUP_RESERVE_SECONDS
_CAPTURE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,48}")
_TEMPLATE_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
_PARAMETERS_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
FAIL_TEMPLATES: dict[str, dict[str, Any]] = {
    "parameters": {
        "$schema": _TEMPLATE_SCHEMA,
        "contentVersion": "1.0.0.0",
        "parameters": {"message": {"type": "string"}, "refuse": {"type": "bool", "defaultValue": True}},
        "resources": [],
        "outputs": {
            "status": {"type": "string", "value": "[if(parameters('refuse'), fail(parameters('message')), 'unchanged')]"}
        },
    },
    "existing": {
        "$schema": _TEMPLATE_SCHEMA,
        "contentVersion": "1.0.0.0",
        "parameters": {"message": {"type": "string"}, "instanceName": {"type": "string"}},
        "resources": [],
        "outputs": {
            "status": {
                "type": "string",
                "value": f"[if(empty(reference(resourceId('{INSTANCE_NAMESPACE}/{INSTANCE_TYPE}', "
                f"parameters('instanceName')), '{INSTANCES_JULY_API}')), 'unread', fail(parameters('message')))]",
            }
        },
    },
}

# The guided map: exact versions, with train and state compared ASCII case insensitively.
# 2607 to 2609 follow templates/aio/upgrade/upgrade-paths.yaml. 2610 and its 1.5.41
# upgrade source follow AIO release 2610.
RELEASE_ROWS = (
    {"currentVersion": "1.4.41", "version": "1.4.41", "releaseTrain": "stable", "provisioningState": "Succeeded", "aioRelease": "2607"},
    {"currentVersion": "1.4.73", "version": "1.4.73", "releaseTrain": "stable", "provisioningState": "Succeeded", "aioRelease": "2608"},
    {"currentVersion": "1.4.112", "version": "1.4.112", "releaseTrain": "stable", "provisioningState": "Succeeded", "aioRelease": "2609"},
    {"currentVersion": "1.5.45", "version": "1.5.45", "releaseTrain": "stable", "provisioningState": "Succeeded", "aioRelease": "2610"},
    {
        "currentVersion": "1.5.41",
        "version": "1.5.41",
        "releaseTrain": "stable",
        "provisioningState": "Succeeded",
        "refuse": "The instance runs AIO 1.5.41. Run aio-upgrade to move it to AIO release 2610 first.",
    },
)
TUPLE_FIELDS = ("currentVersion", "version", "releaseTrain", "provisioningState")
PROOF_NAMES = {
    1: "instanceRead",
    2: "customLocationMembership",
    3: "permissions",
    4: "acceptEncodingIdentity",
}

SUBSCRIPTION_PLACEHOLDER = "<subscription>"
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_GROUP = re.compile(r"[-\w.()]{1,90}")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.()-]{0,259}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TOKEN = re.compile(r"[A-Za-z0-9._-]{20,16384}")
_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,99}")
_LEADING_CODE = re.compile(r"(?m)^\s*ERROR:\s*\(([A-Za-z][A-Za-z0-9_.]{0,99})\)")
_CODE_LINE = re.compile(r"(?m)^\s*Code:\s*([A-Za-z][A-Za-z0-9_.]{0,99})\s*$")
_HTTP_REASON = re.compile(r"ERROR:\s*([A-Za-z][A-Za-z ]{1,40}?)\s*\(")
_ACTION = re.compile(r"perform action(?:\(s\))? '([^'\r\n]{1,300})'")
_SCOPE = re.compile(r"(?:over|on the linked) scope(?:\(s\))? '([^'\r\n]{1,600})'")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_REASON_STATUS = {
    "bad request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "not found": 404,
    "conflict": 409,
    "too many requests": 429,
    "internal server error": 500,
    "bad gateway": 502,
    "service unavailable": 503,
    "gateway timeout": 504,
}


def fold(value: str) -> str:
    """Fold ASCII letters only, which is how ARM compares identifiers."""
    return value.translate(_ASCII_LOWER)


class InputError(ValueError):
    """An argument the probe refuses before any request."""


class IdError(ValueError):
    """A string that is not the expected ARM resource ID."""


@dataclasses.dataclass(frozen=True)
class GroupResource:
    id: str
    subscription: str
    group: str
    name: str

    def in_group(self, subscription: str, group: str) -> bool:
        return fold(self.subscription) == fold(subscription) and fold(self.group) == fold(group)


def _check_id_text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise IdError("is empty")
    lowered = fold(value)
    if "://" in value or lowered.startswith(("http:", "https:")):
        raise IdError("is a URL, not a resource ID")
    if "?" in value or "#" in value:
        raise IdError("carries a query string or fragment")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in '%"\\@&' for ch in value):
        raise IdError("contains characters a resource ID does not use")
    if not value.startswith("/") or value.endswith("/") or "//" in value:
        raise IdError("is not a rooted resource ID")
    return value


def _check_scope_segments(parts: list[str], namespace: str, rtype: str) -> None:
    expected = ("subscriptions", None, "resourcegroups", None, "providers", fold(namespace), fold(rtype), None)
    for index, literal in enumerate(expected):
        if literal is not None and fold(parts[index]) != literal:
            raise IdError(f"is not a {namespace}/{rtype} resource ID")
    if not _GUID.fullmatch(parts[1]):
        raise IdError("does not name a subscription ID")
    if not _GROUP.fullmatch(parts[3]) or parts[3].endswith("."):
        raise IdError("does not name a valid resource group")
    if not _NAME.fullmatch(parts[7]):
        raise IdError("does not end in a valid resource name")


def parse_group_resource(value: Any, namespace: str, rtype: str) -> GroupResource:
    """Parse `/subscriptions/S/resourceGroups/G/providers/NS/T/N` exactly, with no extra segments."""
    text = _check_id_text(value)
    parts = text.split("/")[1:]
    if len(parts) != 8:
        raise IdError(f"is not a {namespace}/{rtype} resource ID")
    _check_scope_segments(parts, namespace, rtype)
    return GroupResource(id=text, subscription=parts[1], group=parts[3], name=parts[7])


def parse_extension_id(value: Any, cluster: GroupResource) -> str:
    """Return the extension name when the ID is an extension directly under the cluster."""
    text = _check_id_text(value)
    parts = text.split("/")[1:]
    if len(parts) != 12:
        raise IdError("is not a cluster extension resource ID")
    _check_scope_segments(parts[:8], CLUSTER_NAMESPACE, CLUSTER_TYPE)
    if (
        fold(parts[8]) != "providers"
        or fold(parts[9]) != fold(EXTENSION_NAMESPACE)
        or fold(parts[10]) != fold(EXTENSION_TYPE)
        or not _NAME.fullmatch(parts[11])
    ):
        raise IdError("is not a cluster extension resource ID")
    if fold("/" + "/".join(parts[:8])) != fold(cluster.id):
        raise IdError("belongs to another cluster")
    return parts[11]


def redact(text: str, subscription: str) -> str:
    return re.sub(re.escape(subscription), SUBSCRIPTION_PLACEHOLDER, text, flags=re.IGNORECASE)


def scrub(text: str, subscription: str, limit: int = 300) -> str:
    """Remove the subscription, principals and other GUIDs from free text for the report."""
    cleaned = redact(text, subscription)
    cleaned = _EMAIL.sub("<principal>", cleaned)
    cleaned = _GUID.sub("<guid>", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def scrub_identities(text: str, subscription: str) -> str:
    """Keep Azure CLI text exact except the subscription, principals and other GUIDs."""
    return _GUID.sub("<guid>", _EMAIL.sub("<principal>", redact(text, subscription)))


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False), errors="replace")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError("duplicate key")
        document[key] = value
    return document


def parse_document(data: bytes) -> dict[str, Any]:
    document = json.loads(_decode(data), object_pairs_hook=_unique_object)
    if not isinstance(document, dict):
        raise ValueError("not a JSON object")
    return document


def _json_objects(text: str) -> list[dict[str, Any]]:
    """Return the JSON objects embedded in text, in order and without overlap."""
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    index = text.find("{")
    attempts = 0
    while index != -1 and attempts < 50:
        attempts += 1
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            value = None
        if isinstance(value, dict):
            found.append(value)
            index = text.find("{", end)
        else:
            index = text.find("{", index + 1)
    return found


def _first_json_object(text: str) -> dict[str, Any] | None:
    objects = _json_objects(text)
    return objects[0] if objects else None


def error_codes(node: Any, depth: int = 0) -> list[str]:
    """List the codes of an ARM error and its nested details, depth first."""
    if not isinstance(node, dict) or depth > 8:
        return []
    if isinstance(node.get("error"), dict):
        return error_codes(node["error"], depth + 1)
    code = node.get("code")
    codes = [code] if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else []
    details = node.get("details")
    for item in details[:16] if isinstance(details, list) else []:
        codes.extend(error_codes(item, depth + 1))
    return codes


def cli_error_codes(text: str) -> dict[str, Any]:
    """Read every error code Azure CLI printed: the `(Code)` that leads its first `ERROR:` line,
    each `Code:` line and the codes of any JSON error it printed."""
    leading = _LEADING_CODE.search(text)
    return {
        "leadingCode": leading.group(1) if leading else None,
        "codeLines": _CODE_LINE.findall(text)[:32],
        "jsonCodes": [code for document in _json_objects(text) for code in error_codes(document)][:32],
    }


def _error_fields(text: str, subscription: str) -> dict[str, Any]:
    """Read an ARM error code, denied action and scope from text without keeping identities."""
    fields: dict[str, Any] = {"errorCode": None, "deniedAction": None, "deniedScope": None, "detail": None}
    document = _first_json_object(text)
    error = None
    if isinstance(document, dict):
        error = document.get("error") if isinstance(document.get("error"), dict) else document
    message = None
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            fields["errorCode"] = code
        if isinstance(error.get("message"), str):
            message = error["message"]
    searched = message if message is not None else text
    action = _ACTION.search(searched)
    if action:
        fields["deniedAction"] = action.group(1)
    scope = _SCOPE.search(searched)
    if scope:
        fields["deniedScope"] = redact(scope.group(1), subscription)
    source = message if message is not None else next((line for line in text.splitlines() if line.strip()), "")
    fields["detail"] = scrub(source, subscription) or None
    return fields


def parse_cli_error(stderr: bytes, subscription: str) -> dict[str, Any]:
    """Classify a failed Azure CLI call from its stderr."""
    text = _decode(stderr)
    info: dict[str, Any] = {"outcome": "cliError", "httpStatus": None, "httpReason": None}
    reason = _HTTP_REASON.search(text)
    if reason:
        info["httpReason"] = reason.group(1).strip()
        info["httpStatus"] = _REASON_STATUS.get(fold(info["httpReason"]))
    info.update(_error_fields(text, subscription))
    if not info["errorCode"]:
        leading = _LEADING_CODE.search(text)
        info["errorCode"] = leading.group(1) if leading else None
    if info["errorCode"]:
        info["outcome"] = info["errorCode"]
    elif re.search(r"az login|not logged in|LoginRequired", text, re.IGNORECASE):
        info["outcome"] = "notLoggedIn"
    elif re.search(r"subscription\b.{0,80}\bnot found|SubscriptionNotFound", text, re.IGNORECASE):
        info["outcome"] = "subscriptionNotFound"
    elif info["httpStatus"] is not None:
        info["outcome"] = f"http{info['httpStatus']}"
    return info


def parse_http_error(status: int, body: bytes, subscription: str) -> dict[str, Any]:
    """Classify an ARM error response from its status and body."""
    info: dict[str, Any] = {"httpStatus": status, "httpReason": None}
    info.update(_error_fields(_decode(body), subscription))
    info["outcome"] = info["errorCode"] or f"http{status}"
    return info


# Process launch -----------------------------------------------------------------------


@dataclasses.dataclass
class RunResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    exceeded: bool = False
    launch_error: str | None = None


Runner = Callable[..., RunResult]
"""A runner takes `(argv, timeout, stdout_cap, stdin=None)` and returns a `RunResult`."""


def _system_directory() -> str:
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError("The Windows system directory could not be located.")
    return buffer.value


def _quote_batch_argument(argument: str) -> str:
    if any(
        ch in '%"' or ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in argument
    ):
        raise ValueError(
            "An argument holds a percent sign, double quote or control character, "
            "which the Windows az launcher cannot pass literally."
        )
    rendered = subprocess.list2cmdline([argument])
    if rendered.startswith('"'):
        return rendered
    # Quote every argument because cmd treats unquoted metacharacters such as & as syntax.
    trailing = len(argument) - len(argument.rstrip("\\"))
    return '"' + rendered + "\\" * trailing + '"'


def prepare_command(argv: list[str]) -> list[str] | str:
    """Keep native argv, and quote every argument for a Windows batch launcher such as az.cmd."""
    if os.name != "nt" or Path(argv[0].rstrip(" .")).suffix.lower() not in {".cmd", ".bat"}:
        return argv
    body = " ".join(_quote_batch_argument(argument) for argument in argv)
    interpreter = subprocess.list2cmdline([os.path.join(_system_directory(), "cmd.exe")])
    command = f'{interpreter} /d /v:off /s /c "{body}"'
    if len(command) > 8191:
        raise ValueError("The az command line exceeds the Windows limit.")
    return command


def find_az() -> str | None:
    """Find az on PATH, skipping relative entries so the working directory is never searched."""
    names = ("az.cmd", "az.exe", "az.bat") if os.name == "nt" else ("az",)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not os.path.isabs(entry):
            continue
        for name in names:
            candidate = os.path.join(entry, name)
            if os.path.isfile(candidate) and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return candidate
    return None


class _Capture:
    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.data = bytearray()
        self.exceeded = threading.Event()

    def pump(self, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                room = self.cap - len(self.data)
                if len(chunk) > room:
                    self.data.extend(chunk[: max(room, 0)])
                    self.exceeded.set()
                    # Keep draining so the child never blocks on a full pipe.
                    continue
                self.data.extend(chunk)
        except (OSError, ValueError):
            return


def _stop_tree(process: subprocess.Popen[bytes]) -> None:
    pid = process.pid
    if not isinstance(pid, int) or pid <= 0 or process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                [os.path.join(_system_directory(), "taskkill.exe"), "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=STOP_SECONDS,
                check=False,
            )
        else:
            os.killpg(pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=STOP_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _feed(stream: Any, data: bytes) -> None:
    try:
        stream.write(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_subprocess(argv: list[str], timeout: float, stdout_cap: int, stdin: bytes | None = None) -> RunResult:
    """Run one az call with a deadline and an output cap, and stop its process tree on either."""
    try:
        command = prepare_command(argv)
    except (OSError, ValueError) as exc:
        return RunResult(None, b"", b"", launch_error=str(exc))
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
        "bufsize": 0,
    }
    if os.name != "nt":
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **options)
    except OSError:
        return RunResult(None, b"", b"", launch_error="az could not be started.")
    out, err = _Capture(stdout_cap), _Capture(STDERR_MAX_BYTES)
    readers = [
        threading.Thread(target=out.pump, args=(process.stdout,), daemon=True),
        threading.Thread(target=err.pump, args=(process.stderr,), daemon=True),
    ]
    if stdin is not None:
        readers.append(threading.Thread(target=_feed, args=(process.stdin, stdin), daemon=True))
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + max(timeout, 0.0)
    timed_out = False
    try:
        while True:
            if out.exceeded.is_set():
                break
            if process.poll() is not None and not any(reader.is_alive() for reader in readers):
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.02)
    finally:
        _stop_tree(process)
        for reader in readers:
            reader.join(timeout=STOP_SECONDS)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    exceeded = out.exceeded.is_set()
    return RunResult(
        process.returncode if not (timed_out or exceeded) else None,
        bytes(out.data),
        bytes(err.data),
        timed_out=timed_out and not exceeded,
        exceeded=exceeded,
    )


# Transports ----------------------------------------------------------------------------


@dataclasses.dataclass
class Reply:
    """One read's result. `kind` is ok, timeout, exceeded, launch, error, redirect, status,
    encoding or network."""

    kind: str
    body: bytes = b""
    http_status: int | str | None = None
    reason: str | None = None
    error: dict[str, Any] | None = None
    content_encoding: str | None = None
    headers_observed: bool = False
    exit_code: int | None = None
    stderr: str | None = None


# The relative URL travels on stdin, so no shell or batch launcher parses it.
AZ_REST_ARGS = ["rest", "--method", "get", "--url", "@-", "--output", "json", "--only-show-errors"]


def encode_query(params: list[tuple[str, str]]) -> str:
    return "&".join(f"{quote(key, safe='$')}={quote(value, safe=chr(39) + '/')}" for key, value in params)


def relative_url(path: str, params: list[tuple[str, str]]) -> str:
    return f"{path}?{encode_query(params)}"


def _stderr_text(stderr: bytes) -> str | None:
    text = _decode(stderr).strip()
    return text[:STDERR_TEXT_MAX_CHARS] if text else None


class AzTransport:
    name = "az"

    def __init__(self, runner: Runner, az: str, subscription: str) -> None:
        self.runner, self.az, self.subscription = runner, az, subscription

    def get(self, url: str, timeout: float, cap: int) -> Reply:
        result = self.runner([self.az, *AZ_REST_ARGS], timeout, cap, stdin=url.encode("utf-8"))
        stderr = _stderr_text(result.stderr)
        if result.launch_error:
            return Reply("launch", reason=result.launch_error)
        if result.timed_out:
            return Reply("timeout", body=result.stdout, stderr=stderr)
        if result.exceeded:
            return Reply("exceeded", body=result.stdout, stderr=stderr)
        if result.returncode != 0:
            return Reply(
                "error",
                body=result.stdout,
                error=parse_cli_error(result.stderr, self.subscription),
                exit_code=result.returncode,
                stderr=stderr,
            )
        if not result.stdout.strip():
            return Reply("empty", exit_code=0, stderr=stderr)
        return Reply("ok", body=result.stdout, http_status="2xx", exit_code=0, stderr=stderr)


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an error so the bearer token never follows one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _read_capped(stream: Any, cap: int) -> tuple[bytes, bool]:
    data = bytearray()
    while True:
        chunk = stream.read(min(65536, cap + 1 - len(data)))
        if not chunk:
            return bytes(data), False
        data.extend(chunk)
        if len(data) > cap:
            return bytes(data[:cap]), True


class HttpTransport:
    """Local evidence mode: HTTPS GETs with the standard library. One attempt, no redirects,
    HTTP 200 only."""

    name = "http"

    def __init__(
        self,
        origin: str,
        token: str,
        subscription: str,
        https_handler: urllib.request.BaseHandler | None = None,
    ) -> None:
        self.origin = origin
        self._token = token
        self.subscription = subscription
        handler = https_handler or urllib.request.HTTPSHandler(context=_tls_context())
        self._opener = urllib.request.build_opener(_RefuseRedirect(), handler)

    def __repr__(self) -> str:
        return f"HttpTransport(origin={self.origin!r})"

    def get(self, url: str, timeout: float, cap: int) -> Reply:
        request = urllib.request.Request(
            f"{self.origin}{url}",
            method="GET",
            headers={"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": USER_AGENT},
        )
        request.add_unredirected_header("Authorization", "Bearer " + self._token)
        box: dict[str, Reply] = {}
        worker = threading.Thread(target=self._send, args=(request, timeout, cap, box), daemon=True)
        worker.start()
        worker.join(max(timeout, 0.0))
        if worker.is_alive() or "reply" not in box:
            return Reply("timeout")
        return box["reply"]

    def _send(self, request: urllib.request.Request, timeout: float, cap: int, box: dict[str, Reply]) -> None:
        try:
            with self._opener.open(request, timeout=max(timeout, 0.001)) as response:
                status = response.status
                encoding = response.headers.get("Content-Encoding")
                if status != 200:
                    box["reply"] = Reply("status", http_status=status, content_encoding=encoding, headers_observed=True)
                    return
                if encoding and fold(encoding.strip()) != "identity":
                    box["reply"] = Reply("encoding", http_status=status, content_encoding=encoding, headers_observed=True)
                    return
                length = response.headers.get("Content-Length")
                if length and length.strip().isdigit() and int(length) > cap:
                    box["reply"] = Reply("exceeded", http_status=status, content_encoding=encoding, headers_observed=True)
                    return
                body, exceeded = _read_capped(response, cap)
                box["reply"] = Reply(
                    "exceeded" if exceeded else "ok",
                    body=body,
                    http_status=status,
                    content_encoding=encoding,
                    headers_observed=True,
                )
        except urllib.error.HTTPError as exc:
            headers = exc.headers
            encoding = headers.get("Content-Encoding") if headers is not None else None
            if 300 <= exc.code < 400:
                box["reply"] = Reply("redirect", http_status=exc.code, content_encoding=encoding, headers_observed=True)
            else:
                try:
                    body, _ = _read_capped(exc, ERROR_BODY_MAX_BYTES)
                except (OSError, ValueError, http.client.HTTPException):
                    body = b""
                if encoding and fold(encoding.strip()) != "identity":
                    body = b""
                box["reply"] = Reply(
                    "error",
                    http_status=exc.code,
                    error=parse_http_error(exc.code, body, self.subscription),
                    content_encoding=encoding,
                    headers_observed=True,
                )
            exc.close()
        except TimeoutError:
            box["reply"] = Reply("timeout")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                box["reply"] = Reply("timeout")
            else:
                box["reply"] = Reply("network", reason=f"The connection failed ({type(exc.reason).__name__}).")
        except (OSError, http.client.HTTPException, ValueError) as exc:
            box["reply"] = Reply("network", reason=f"The connection failed ({type(exc).__name__}).")


def _cli_call(
    runner: Runner, argv: list[str], display: str, subscription: str, timeout: float = CLI_TIMEOUT_SECONDS
) -> tuple[RunResult | None, dict[str, Any]]:
    started = time.monotonic()
    result = runner(argv, timeout, CLI_MAX_BYTES)
    record: dict[str, Any] = {"command": display, "elapsedSeconds": round(time.monotonic() - started, 3)}
    if result.launch_error:
        record.update(outcome="azNotStarted", reason=result.launch_error)
    elif result.timed_out:
        record.update(outcome="timeout", reason=f"No answer within the {timeout:g} second Azure CLI limit.")
    elif result.exceeded:
        record.update(outcome="responseLimit", reason="The Azure CLI output exceeded its limit.")
    elif result.returncode != 0:
        record.update(parse_cli_error(result.stderr, subscription))
    else:
        record["outcome"] = "success"
        return result, record
    return None, record


CLOUD_SHOW_ARGS = ["cloud", "show", "--query", "endpoints.resourceManager", "--output", "tsv", "--only-show-errors"]
VERSION_ARGS = ["version", "--output", "json", "--only-show-errors"]


def azure_cli_version(az: str, runner: Runner, subscription: str, timeout: float = CLI_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Record `az version`: the core packages and any installed extensions."""
    result, record = _cli_call(runner, [az, *VERSION_ARGS], "az " + " ".join(VERSION_ARGS), subscription, timeout)
    if result is None:
        return record
    try:
        document = parse_document(result.stdout)
    except ValueError:
        record["outcome"] = "malformed"
        return record
    for key in ("azure-cli", "azure-cli-core", "azure-cli-telemetry"):
        record[key] = _project(document.get(key))
    extensions = document.get("extensions")
    record["extensions"] = (
        {name: _project(value) for name, value in extensions.items() if isinstance(name, str)}
        if isinstance(extensions, dict)
        else None
    )
    return record


def token_args(subscription: str) -> list[str]:
    return [
        "account", "get-access-token", "--resource-type", "arm", "--subscription", subscription,
        "--query", "accessToken", "--output", "tsv", "--only-show-errors",
    ]


def prepare_http(
    az: str,
    runner: Runner,
    inputs: Inputs,
    https_handler: urllib.request.BaseHandler | None = None,
) -> tuple[HttpTransport | None, list[dict[str, Any]], str | None]:
    """Check the az cloud's ARM origin, then hold an ARM token in memory for the HTTPS reads."""
    calls: list[dict[str, Any]] = []
    result, record = _cli_call(runner, [az, *CLOUD_SHOW_ARGS], "az " + " ".join(CLOUD_SHOW_ARGS), inputs.subscription)
    calls.append(record)
    if result is None:
        return None, calls, f"az cloud show failed: {describe_outcome(record)}"
    origin = _decode(result.stdout).strip()
    parts = urlsplit(origin)
    record["armEndpoint"] = f"https://{parts.hostname}" if parts.hostname else None
    if fold(parts.scheme) != "https" or fold(parts.hostname or "") != fold(inputs.arm_host):
        record["outcome"] = "armEndpointMismatch"
        return None, calls, (
            f"the az cloud's ARM endpoint is {record['armEndpoint']}, not {inputs.arm_endpoint}. "
            "Pass that endpoint with --arm-endpoint"
        )
    display = "az " + " ".join(token_args(SUBSCRIPTION_PLACEHOLDER))
    result, record = _cli_call(runner, [az, *token_args(inputs.subscription)], display, inputs.subscription)
    calls.append(record)
    if result is None:
        return None, calls, f"az account get-access-token failed: {describe_outcome(record)}"
    try:
        token = result.stdout.decode("ascii").strip()
    except UnicodeDecodeError:
        token = ""
    if not _TOKEN.fullmatch(token):
        record["outcome"] = "tokenUnusable"
        return None, calls, "az account get-access-token returned no usable token"
    return HttpTransport(inputs.arm_endpoint, token, inputs.subscription, https_handler), calls, None


# Probe ---------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Inputs:
    subscription: str
    group: str
    instance: GroupResource
    identity_label: str
    arm_endpoint: str
    arm_host: str
    key_vault: GroupResource | None = None


@dataclasses.dataclass
class _Scope:
    started: float
    bytes: int = 0


def extension_list_path(cluster_id: str) -> str:
    return f"{cluster_id}/providers/{EXTENSION_NAMESPACE}/{EXTENSION_TYPE}"


def _project(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _next_link_state(document: dict[str, Any]) -> str:
    """Name how a page ended: no nextLink key, a null one, a URL, or something else."""
    if "nextLink" not in document:
        return "absent"
    link = document["nextLink"]
    if link is None:
        return "null"
    return "present" if isinstance(link, str) and link else "invalid"


def map_release(observed: dict[str, Any]) -> dict[str, Any]:
    """Apply the exact match rule to one AIO extension tuple."""
    for row in RELEASE_ROWS:
        if (
            observed.get("currentVersion") == row["currentVersion"]
            and observed.get("version") == row["version"]
            and isinstance(observed.get("releaseTrain"), str)
            and fold(observed["releaseTrain"]) == fold(row["releaseTrain"])
            and isinstance(observed.get("provisioningState"), str)
            and fold(observed["provisioningState"]) == fold(row["provisioningState"])
        ):
            return {
                "matchedRow": {field: row[field] for field in TUPLE_FIELDS},
                "aioRelease": row.get("aioRelease"),
                "refusal": row.get("refuse"),
            }
    return {
        "matchedRow": None,
        "aioRelease": None,
        "refusal": "The AIO extension matches no row of the guided map, so guided detection refuses it.",
    }


def describe_outcome(record: dict[str, Any]) -> str:
    outcome = record.get("outcome")
    if outcome == "success" and record.get("responseError"):
        return f"malformed response ({record['responseError']})"
    text = str(outcome)
    if record.get("httpStatus") not in (None, "2xx", 200):
        text += f" (HTTP {record['httpStatus']})"
    if record.get("deniedAction"):
        text += f", denied action {record['deniedAction']}"
    if record.get("reason"):
        text += f", {record['reason'].rstrip('.')}"
    return text


class Probe:
    def __init__(
        self,
        inputs: Inputs,
        transport: AzTransport | HttpTransport | None,
        clock: Callable[[], float] = time.monotonic,
        transport_name: str = "az",
        setup_failure: str | None = None,
        cli_calls: list[dict[str, Any]] | None = None,
        azure_cli: dict[str, Any] | None = None,
        deadline: float | None = None,
    ) -> None:
        self.inputs = inputs
        self.transport = transport
        self.transport_name = transport_name
        self.setup_failure = setup_failure
        self.cli_calls = cli_calls or []
        self.azure_cli = azure_cli
        self.clock = clock
        self.deadline = deadline
        self.max_reads = PROBE_MAX_READS_WITH_VAULT if inputs.key_vault else PROBE_MAX_READS
        self.started = 0.0
        self.started_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        self.reads = 0
        self.bytes = 0
        self.requests: list[dict[str, Any]] = []
        self.steps: dict[str, dict[str, Any]] = {}
        self.observations: dict[str, Any] = {}
        self.reasons: dict[int, list[str]] = {number: [] for number in PROOF_NAMES}
        self.cancelled = False

    # Request plumbing --------------------------------------------------------------

    def _limits(self, scope: _Scope | None) -> tuple[float, str, int, str, str | None]:
        now = self.clock()
        if self.reads >= self.max_reads:
            return 0.0, "", 0, "", f"the probe budget of {self.max_reads} ARM reads is spent"
        times = [
            (REQUEST_TIMEOUT_SECONDS, f"the {REQUEST_TIMEOUT_SECONDS:g} second request limit"),
            (PROBE_MAX_SECONDS - (now - self.started), f"the {PROBE_MAX_SECONDS:g} second probe limit"),
        ]
        if self.deadline is not None:
            times.append((self.deadline - now, "the --max-seconds budget"))
        sizes = [(PROBE_MAX_BYTES - self.bytes, "the 10 MiB probe limit")]
        if scope is not None:
            times.append((LIST_MAX_SECONDS - (now - scope.started), f"the {LIST_MAX_SECONDS:g} second listing limit"))
            sizes.append((LIST_MAX_BYTES - scope.bytes, "the 2 MiB listing limit"))
        else:
            sizes.append((GET_MAX_BYTES, "the 2 MiB response limit"))
        timeout, time_bound = min(times, key=lambda item: item[0])
        cap, size_bound = min(sizes, key=lambda item: item[0])
        if timeout <= 0:
            return 0.0, time_bound, 0, size_bound, f"{time_bound} is spent"
        if cap <= 0:
            return timeout, time_bound, 0, size_bound, f"{size_bound} is spent"
        return timeout, time_bound, cap, size_bound, None

    def _execute(
        self,
        step: str,
        page: int,
        path: str,
        url: str,
        api_version: str,
        scope: _Scope | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        record: dict[str, Any] = {
            "step": step,
            "page": page,
            "method": "GET",
            "path": path,
            "apiVersion": api_version,
            "expectedAction": EXPECTED_ACTIONS[step],
        }
        pairs = parse_qsl(urlsplit(url).query, keep_blank_values=True)
        if page == 1:
            record["query"] = {key: value for key, value in pairs if fold(key) != "api-version"}
        else:
            record["continuationKeys"] = [key for key, _ in pairs]
        self.requests.append(record)
        timeout, time_bound, cap, size_bound, refusal = self._limits(scope)
        if refusal:
            record.update(outcome="notAttempted", reason=refusal)
            return record, None
        if self.transport is None:
            raise RuntimeError("The probe has no transport.")
        started = self.clock()
        try:
            reply = self.transport.get(url, timeout, cap)
        except KeyboardInterrupt:
            self.reads += 1
            record.update(outcome="cancelled", elapsedSeconds=round(max(0.0, self.clock() - started), 3))
            raise
        elapsed = max(0.0, self.clock() - started)
        self.reads += 1
        self.bytes += len(reply.body)
        if scope is not None:
            scope.bytes += len(reply.body)
        record.update(
            bytes=len(reply.body),
            elapsedSeconds=round(elapsed, 3),
            timeoutSeconds=round(timeout, 3),
            byteCap=cap,
            httpStatus=reply.http_status,
        )
        if self.transport_name == "az":
            stderr = scrub_identities(reply.stderr, self.inputs.subscription) if reply.stderr else None
            record.update(exitCode=reply.exit_code, stderr=stderr)
        if reply.headers_observed:
            record.update(headersObserved=True, contentEncoding=reply.content_encoding)
        if reply.kind == "launch":
            record.update(outcome="azNotStarted", reason=reply.reason)
        elif reply.kind == "timeout":
            record.update(outcome="timeout", reason=f"No answer within {time_bound}.")
        elif reply.kind == "exceeded":
            record.update(outcome="responseLimit", reason=f"The response exceeded {size_bound}.")
        elif reply.kind == "error":
            record.update(reply.error or {"outcome": "cliError"})
        elif reply.kind == "empty":
            record.update(outcome="emptyOutput", reason="az rest exited 0 with no output.")
        elif reply.kind == "redirect":
            record.update(outcome="redirectRefused", reason="ARM answered with a redirect, which the probe never follows.")
        elif reply.kind == "status":
            record.update(outcome="unexpectedStatus", reason=f"Only HTTP 200 is accepted, and ARM answered {reply.http_status}.")
        elif reply.kind == "encoding":
            record.update(
                outcome="unexpectedContentEncoding",
                reason=f"The response used Content-Encoding {reply.content_encoding}, so the probe did not decode it.",
            )
        elif reply.kind == "network":
            record.update(outcome="networkError", reason=reply.reason)
        else:
            record["outcome"] = "success"
            try:
                return record, parse_document(reply.body)
            except ValueError:
                record["responseError"] = "The response is not one JSON object with unique keys."
        return record, None

    def _continuation(self, link: Any, path: str, api_version: str) -> tuple[str | None, str | None]:
        """Return the relative URL for a nextLink that keeps the origin, path and query pinned."""
        if not isinstance(link, str) or not link:
            return None, "nextLink is not a nonempty string"
        if any(ord(ch) <= 32 or ord(ch) == 127 for ch in link):
            return None, "nextLink holds whitespace or control characters"
        parts = urlsplit(link)
        if fold(parts.scheme) != "https":
            return None, "nextLink does not use https"
        if "@" in parts.netloc:
            return None, "nextLink carries credentials"
        try:
            port = parts.port
        except ValueError:
            return None, "nextLink has an invalid port"
        if port is not None:
            return None, "nextLink names a port"
        if fold(parts.hostname or "") != fold(self.inputs.arm_host):
            return None, f"nextLink host {parts.hostname or '(none)'} is not {self.inputs.arm_host}"
        if parts.fragment:
            return None, "nextLink has a fragment"
        if fold(unquote(parts.path)) != fold(path):
            return None, "nextLink changes the collection path"
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None, "nextLink query does not parse"
        keys = [fold(key) for key, _ in pairs]
        if len(keys) != len(set(keys)) or not all(keys):
            return None, "nextLink repeats or omits a query parameter name"
        versions = [value for key, value in pairs if fold(key) == "api-version"]
        if versions != [api_version]:
            return None, f"nextLink does not keep api-version {api_version}"
        return f"{path}?{parts.query}", None

    def _list(
        self, step: str, path: str, params: list[tuple[str, str]], api_version: str
    ) -> tuple[dict[str, Any], list[Any]]:
        scope = _Scope(self.clock())
        entries: list[Any] = []
        summary: dict[str, Any] = {
            "status": "incomplete", "pages": 0, "pageSizes": [], "nextLinkStates": [], "continuationKeys": [],
        }
        reason = None
        url = relative_url(path, params)
        for page in range(1, LIST_MAX_PAGES + 1):
            record, document = self._execute(step, page, path, url, api_version, scope)
            if record["outcome"] == "notAttempted":
                reason = f"page {page} was not attempted because {record['reason']}"
                break
            summary["pages"] = page
            if document is None:
                reason = f"page {page} failed: {describe_outcome(record)}"
                break
            value = document.get("value")
            if not isinstance(value, list):
                record["responseError"] = "The page has no value array."
                reason = f"page {page} has no value array"
                break
            state = _next_link_state(document)
            record.update(entries=len(value), nextLinkState=state)
            summary["pageSizes"].append(len(value))
            summary["nextLinkStates"].append(state)
            entries.extend(value)
            if len(entries) > LIST_MAX_ENTRIES:
                reason = f"the listing returned more than {LIST_MAX_ENTRIES} entries"
                break
            link = document.get("nextLink")
            if link is None:
                summary["status"] = "complete"
                break
            if page == LIST_MAX_PAGES:
                reason = f"page {page} returned a nextLink, so the listing needs more than {LIST_MAX_PAGES} pages"
                break
            next_url, error = self._continuation(link, path, api_version)
            if error or next_url is None:
                record["continuationError"] = error
                reason = f"page {page} returned an invalid continuation: {error}"
                break
            url = next_url
            summary["continuationKeys"].append(
                [key for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)]
            )
        summary.update(
            entries=len(entries),
            bytes=scope.bytes,
            elapsedSeconds=round(max(0.0, self.clock() - scope.started), 3),
            reason=reason,
        )
        self.steps[step] = summary
        return summary, entries

    def _get(self, step: str, resource_id: str, api_version: str) -> tuple[dict[str, Any] | None, str | None]:
        url = relative_url(resource_id, [("api-version", api_version)])
        record, document = self._execute(step, 1, resource_id, url, api_version)
        if document is None:
            if record["outcome"] == "notAttempted":
                reason = f"not attempted because {record['reason']}"
            else:
                reason = describe_outcome(record)
            self.steps[step] = {"status": "failed", "reason": reason}
            return None, reason
        record["entries"] = 1
        self.steps[step] = {"status": "complete", "reason": None}
        return document, None

    def _skip(self, step: str, why: str) -> None:
        self.steps[step] = {"status": "skipped", "reason": why}

    def _fail_step(self, step: str, reason: str) -> None:
        self.steps[step]["status"] = "failed"
        self.steps[step]["reason"] = self.steps[step].get("reason") or reason

    def _custom_location_from(self, location: Any, subject: str) -> tuple[GroupResource | None, list[str]]:
        """Return the custom location an extendedLocation names, when it is one in the group."""
        if location is None:
            return None, [f"{subject} omits extendedLocation."]
        if not isinstance(location, dict):
            return None, [f"{subject} has an extendedLocation that is not an object."]
        problems = []
        location_type = location.get("type")
        type_ok = isinstance(location_type, str) and fold(location_type) == "customlocation"
        if not type_ok:
            problems.append(f"{subject} has extendedLocation type {location_type!r}, not CustomLocation.")
        try:
            custom_location = parse_group_resource(location.get("name"), CUSTOM_LOCATION_NAMESPACE, CUSTOM_LOCATION_TYPE)
        except IdError as exc:
            return None, problems + [f"{subject} has an extendedLocation name that {exc}."]
        if not custom_location.in_group(self.inputs.subscription, self.inputs.group):
            return None, problems + [f"{subject} names a custom location in another resource group or subscription."]
        return (custom_location if type_ok else None), problems

    # Proof point 1 ------------------------------------------------------------------

    def _read_instance(self, step: str, api_version: str) -> tuple[dict[str, Any], GroupResource | None]:
        document, failure = self._get(step, self.inputs.instance.id, api_version)
        record = self.requests[-1]
        summary: dict[str, Any] = {
            "apiVersion": api_version,
            "outcome": record.get("outcome"),
            "httpStatus": record.get("httpStatus"),
            "readable": False,
            "version": None,
            "provisioningState": None,
            "propertyNames": None,
            "customLocationId": None,
            "problems": [],
        }
        if document is None:
            summary["problems"].append(failure)
            return summary, None
        problems = summary["problems"]
        if not isinstance(document.get("id"), str) or fold(document["id"]) != fold(self.inputs.instance.id):
            problems.append("The instance read returned another ID.")
        if not isinstance(document.get("type"), str) or fold(document["type"]) != fold(
            f"{INSTANCE_NAMESPACE}/{INSTANCE_TYPE}"
        ):
            problems.append("The instance read returned another type.")
        properties = document.get("properties")
        if isinstance(properties, dict):
            summary["version"] = _project(properties.get("version"))
            summary["provisioningState"] = _project(properties.get("provisioningState"))
            summary["propertyNames"] = sorted(key for key in properties if isinstance(key, str))
        else:
            problems.append("The instance has no properties object.")
        location = document.get("extendedLocation")
        if isinstance(location, dict):
            summary["customLocationId"] = _project(location.get("name"))
        custom_location, location_problems = self._custom_location_from(location, f"The {api_version} instance read")
        summary["customLocationProblems"] = location_problems
        summary["readable"] = not problems
        if problems:
            self._fail_step(step, problems[0])
        return summary, custom_location

    def _read_july(self) -> GroupResource | None:
        july, location = self._read_instance("getInstanceJuly", INSTANCES_JULY_API)
        self.observations["instanceReads"] = {"july": july, "october": None}
        reasons = self.reasons[1]
        if not july["readable"]:
            detail = next((item for item in july["problems"] if item), "no usable response")
            reasons.append(f"The {INSTANCES_JULY_API} instance read failed: {detail.rstrip('.')}.")
        reasons.extend(july.get("customLocationProblems", []))
        if reasons:
            self._fail_step("getInstanceJuly", reasons[0])
        return location

    def _read_october(self) -> None:
        october, _ = self._read_instance("getInstanceOctober", INSTANCES_OCTOBER_API)
        reads = self.observations["instanceReads"]
        reads["october"] = october
        if reads["july"]["readable"] and october["readable"]:
            reads["versionsAgree"] = reads["july"]["version"] == october["version"]

    # Absence and denial evidence ------------------------------------------------------

    def _signal(self, document: dict[str, Any] | None) -> dict[str, Any]:
        record = self.requests[-1]
        observed = {
            "path": record["path"],
            "outcome": record.get("outcome"),
            "httpStatus": record.get("httpStatus"),
            "errorCode": record.get("errorCode"),
            "exitCode": record.get("exitCode"),
            "stderr": record.get("stderr"),
        }
        if document is not None and isinstance(document.get("value"), list):
            observed.update(entries=len(document["value"]), nextLinkState=_next_link_state(document))
        return observed

    def _probe_absence(self) -> None:
        """Read a missing group outside the scope and a missing cluster inside it, GET only."""
        inputs = self.inputs
        group = (inputs.group + ABSENT_GROUP_SUFFIX)[:90].rstrip(".")
        group_id = f"/subscriptions/{inputs.subscription}/resourceGroups/{group}"
        self._get("getAbsentGroup", group_id, RESOURCE_GROUPS_API)
        out_of_scope = self._signal(None)
        cluster_id = (
            f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.group}"
            f"/providers/{CLUSTER_NAMESPACE}/{CLUSTER_TYPE}/{ABSENT_CLUSTER_NAME}"
        )
        self._get("getAbsentCluster", cluster_id, CONNECTED_CLUSTERS_API)
        missing_cluster = self._signal(None)
        path = extension_list_path(cluster_id)
        record, document = self._execute(
            "listAbsentClusterExtensions", 1, path, relative_url(path, [("api-version", EXTENSIONS_API)]), EXTENSIONS_API
        )
        self.steps["listAbsentClusterExtensions"] = {
            "status": "complete" if document is not None else "failed",
            "reason": None if document is not None else describe_outcome(record),
        }
        missing_list = self._signal(document)
        # True when a missing parent fails as not found, False when it reads as a list.
        distinguishable = None
        if document is not None:
            distinguishable = False
        elif record.get("httpStatus") == 404 or fold(str(record.get("errorCode") or "")).endswith("notfound"):
            distinguishable = True
        self.observations["absenceSignals"] = {
            "outOfScopeGroup": out_of_scope,
            "missingCluster": missing_cluster,
            "missingClusterExtensionList": missing_list,
            "missingParentDistinguishable": distinguishable,
        }

    # Proof point 2 ------------------------------------------------------------------

    def _read_custom_location(self, custom_location: GroupResource) -> tuple[GroupResource | None, list[str] | None]:
        reasons = self.reasons[2]
        document, failure = self._get("getCustomLocation", custom_location.id, CUSTOM_LOCATIONS_API)
        observation: dict[str, Any] = {"hostResourceId": None, "hostType": None, "clusterExtensionIds": None}
        self.observations["customLocation"] = observation
        if document is None:
            if failure and ("ResourceNotFound" in failure or "404" in failure):
                reasons.append(f"The custom location is missing: {failure}.")
            else:
                reasons.append(f"The custom location read failed: {failure}.")
            return None, None
        local: list[str] = []
        if not isinstance(document.get("id"), str) or fold(document["id"]) != fold(custom_location.id):
            local.append("The custom location read returned another ID.")
        if not isinstance(document.get("type"), str) or fold(document["type"]) != fold(
            f"{CUSTOM_LOCATION_NAMESPACE}/{CUSTOM_LOCATION_TYPE}"
        ):
            local.append("The custom location read returned another type.")
        properties = document.get("properties")
        if not isinstance(properties, dict):
            local.append("The custom location has no properties object.")
            properties = {}
        observation["hostType"] = _project(properties.get("hostType"))
        host = None
        try:
            host = parse_group_resource(properties.get("hostResourceId"), CLUSTER_NAMESPACE, CLUSTER_TYPE)
        except IdError as exc:
            local.append(f"The custom location's hostResourceId {exc}.")
        else:
            observation["hostResourceId"] = host.id
            if not host.in_group(self.inputs.subscription, self.inputs.group):
                local.append("The custom location's host cluster is in another resource group or subscription.")
                host = None
        members = properties.get("clusterExtensionIds")
        member_ids: list[str] | None = None
        if members is None:
            local.append("The custom location lists no clusterExtensionIds.")
            member_ids = []
        elif not isinstance(members, list) or not all(isinstance(item, str) for item in members):
            local.append("The custom location's clusterExtensionIds is not a list of strings.")
        else:
            member_ids = list(members)
            folded = [fold(item) for item in member_ids]
            if len(folded) != len(set(folded)):
                local.append("The custom location lists one extension ID more than once.")
        observation["clusterExtensionIds"] = member_ids
        if local:
            self._fail_step("getCustomLocation", local[0])
            reasons.extend(local)
        return host, member_ids

    def _read_cluster(self, host: GroupResource) -> None:
        document, failure = self._get("getCluster", host.id, CONNECTED_CLUSTERS_API)
        if document is None:
            self.reasons[2].append(f"The host cluster read failed: {failure}.")
            return
        local: list[str] = []
        if not isinstance(document.get("id"), str) or fold(document["id"]) != fold(host.id):
            local.append("The cluster read returned another ID.")
        if not isinstance(document.get("type"), str) or fold(document["type"]) != fold(
            f"{CLUSTER_NAMESPACE}/{CLUSTER_TYPE}"
        ):
            local.append("The cluster read returned another type.")
        if local:
            self._fail_step("getCluster", local[0])
            self.reasons[2].extend(local)

    def _list_extensions(self, host: GroupResource) -> list[dict[str, Any]] | None:
        reasons = self.reasons[2]
        summary, entries = self._list(
            "listExtensions", extension_list_path(host.id), [("api-version", EXTENSIONS_API)], EXTENSIONS_API
        )
        local: list[str] = []
        if summary["status"] != "complete":
            reasons.append(f"The cluster extension list is incomplete: {summary['reason']}.")
        projected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                local.append(f"Extension entry {index} is not an object.")
                continue
            try:
                parse_extension_id(entry.get("id"), host)
            except IdError as exc:
                local.append(f"Extension entry {index} has an ID that {exc}.")
                continue
            entry_type = entry.get("type")
            if not isinstance(entry_type, str) or fold(entry_type) != fold(f"{EXTENSION_NAMESPACE}/{EXTENSION_TYPE}"):
                local.append(f"Extension entry {index} has type {entry_type!r}.")
            name = entry.get("name")
            if not isinstance(name, str) or fold(name) != fold(entry["id"].rsplit("/", 1)[-1]):
                local.append(f"Extension entry {index} has a name that disagrees with its ID.")
            if fold(entry["id"]) in seen:
                local.append(f"Extension entry {index} repeats an ID listed earlier.")
                continue
            seen.add(fold(entry["id"]))
            properties = entry.get("properties")
            if not isinstance(properties, dict):
                local.append(f"Extension entry {index} has no properties object.")
                properties = {}
            item = {"id": entry["id"], "name": _project(name), "extensionType": _project(properties.get("extensionType"))}
            for field in TUPLE_FIELDS:
                item[field] = _project(properties.get(field))
            projected.append(item)
        if local:
            self._fail_step("listExtensions", local[0])
            reasons.extend(local)
        self.observations["clusterExtensions"] = [
            {"id": item["id"], "name": item["name"], "extensionType": item["extensionType"]} for item in projected
        ]
        return projected if summary["status"] == "complete" else None

    def _evaluate_membership(
        self, host: GroupResource, member_ids: list[str] | None, extensions: list[dict[str, Any]] | None
    ) -> None:
        reasons = self.reasons[2]
        membership: dict[str, Any] = {
            "aioExtensionsOnCluster": None,
            "aioMembers": None,
            "staleMembers": None,
            "membersOnOtherHosts": None,
        }
        self.observations["membership"] = membership
        if member_ids is None or extensions is None:
            reasons.append("Membership was not evaluated because a required read did not complete.")
            return
        on_other_hosts = []
        for member in member_ids:
            try:
                parse_extension_id(member, host)
            except IdError:
                on_other_hosts.append(member)
        listed = {fold(item["id"]) for item in extensions}
        member_keys = {fold(member) for member in member_ids}
        stale = [member for member in member_ids if fold(member) not in listed and member not in on_other_hosts]
        aio = [
            item
            for item in extensions
            if isinstance(item["extensionType"], str) and fold(item["extensionType"]) == AIO_EXTENSION_TYPE
        ]
        aio_members = [item for item in aio if fold(item["id"]) in member_keys]
        membership.update(
            aioExtensionsOnCluster=[item["id"] for item in aio],
            aioMembers=[item["id"] for item in aio_members],
            staleMembers=stale,
            membersOnOtherHosts=on_other_hosts,
        )
        if on_other_hosts:
            reasons.append(
                f"The custom location lists {len(on_other_hosts)} extension ID(s) that are not on its host cluster."
            )
        if stale:
            reasons.append(
                f"Stale membership: the custom location lists {len(stale)} extension(s) that the cluster does not return."
            )
        if not aio_members:
            if aio:
                reasons.append("The cluster returns an AIO extension, but the custom location does not list it.")
            else:
                reasons.append("No AIO extension that the cluster returns is listed by the custom location.")
        elif len(aio_members) > 1:
            reasons.append(f"The custom location lists {len(aio_members)} AIO extensions that the cluster returns.")
        if len(aio_members) == 1:
            member = aio_members[0]
            observed = {field: member[field] for field in TUPLE_FIELDS}
            self.observations["aioExtension"] = {"id": member["id"], "name": member["name"], **observed}
            self.observations["releaseMapping"] = map_release(observed)

    # Optional vault ---------------------------------------------------------------

    def _read_vault(self, vault: GroupResource) -> None:
        document, failure = self._get("getKeyVault", vault.id, KEY_VAULTS_API)
        self.observations["keyVault"] = {"sameResourceGroup": vault.in_group(self.inputs.subscription, self.inputs.group)}
        if document is None:
            return
        local = []
        if not isinstance(document.get("id"), str) or fold(document["id"]) != fold(vault.id):
            local.append("The Key Vault read returned another ID.")
        if not isinstance(document.get("type"), str) or fold(document["type"]) != fold(f"{VAULT_NAMESPACE}/{VAULT_TYPE}"):
            local.append("The Key Vault read returned another type.")
        if local:
            self._fail_step("getKeyVault", local[0])
            self.observations["keyVault"]["problems"] = local

    # Chain and report ---------------------------------------------------------------

    def _steps_in_order(self) -> list[str]:
        steps = ["getInstanceJuly", "getCustomLocation", "getCluster", "listExtensions"]
        steps += ["getKeyVault"] if self.inputs.key_vault else []
        return steps + ["getInstanceOctober", "getAbsentGroup", "getAbsentCluster", "listAbsentClusterExtensions"]

    def _chain(self) -> None:
        custom_location = self._read_july()
        chain = ["getCustomLocation", "getCluster", "listExtensions"]
        if custom_location is None:
            why = "the instance read named no custom location in the resource group"
            for step in chain:
                self._skip(step, why)
            self.reasons[2].append(f"Not evaluated because {why}.")
        else:
            host, member_ids = self._read_custom_location(custom_location)
            if host is None:
                why = "the custom location did not yield a host cluster in the resource group"
                for step in chain[1:]:
                    self._skip(step, why)
                if not self.reasons[2]:
                    self.reasons[2].append(f"Not evaluated because {why}.")
            else:
                self._read_cluster(host)
                extensions = self._list_extensions(host)
                self._evaluate_membership(host, member_ids, extensions)
        if self.inputs.key_vault is not None:
            self._read_vault(self.inputs.key_vault)
        # Evidence reads come last, so they never spend budget the checked reads need.
        self._read_october()
        self._probe_absence()

    def _timing(self) -> dict[str, Any]:
        chain = [
            record for record in self.requests
            if record["step"] in GUIDED_CHAIN_STEPS and record.get("outcome") not in ("notAttempted", None)
        ]
        seconds = round(sum(record.get("elapsedSeconds", 0) for record in chain), 3)
        return {
            "guidedChainReads": len(chain),
            "guidedChainSeconds": seconds,
            "guidedChainBudgetSeconds": GUIDED_CHAIN_SECONDS,
            "guidedChainWithinBudget": seconds <= GUIDED_CHAIN_SECONDS,
            "slowestReadSeconds": max((record.get("elapsedSeconds", 0) for record in self.requests), default=0),
        }

    def _permission_reasons(self) -> list[str]:
        reasons = []
        for record in self.requests:
            if record.get("outcome") == "success" or record["step"] in INFORMATIONAL_STEPS:
                continue
            reasons.append(f"{record['step']} page {record['page']}: {describe_outcome(record)}.")
        for step, summary in self.steps.items():
            if summary["status"] == "skipped" and step not in INFORMATIONAL_STEPS:
                reasons.append(f"{step} was not attempted because {summary['reason']}.")
        if self.cancelled:
            reasons.append("The probe was interrupted.")
        return reasons

    def _encoding_reasons(self) -> list[str]:
        observed = [record for record in self.requests if record.get("headersObserved")]
        if not observed:
            return ["No response carried headers to check."]
        reasons = []
        for record in observed:
            encoding = record.get("contentEncoding")
            if encoding and fold(encoding.strip()) != "identity":
                reasons.append(f"{record['step']} page {record['page']} returned Content-Encoding {encoding}.")
        return reasons

    def run(self) -> dict[str, Any]:
        self.started = self.clock()
        self.started_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        if self.transport is None:
            why = f"the {self.transport_name} transport did not start: {self.setup_failure}"
            for step in self._steps_in_order():
                self._skip(step, why)
            for number in (1, 2):
                self.reasons[number].append(f"Not evaluated because {why}.")
        else:
            try:
                self._chain()
            except KeyboardInterrupt:
                self.cancelled = True
        self.reasons[3] = self._permission_reasons()
        if self.transport_name == "http" and self.transport is not None:
            self.reasons[4] = self._encoding_reasons()
        return self.report()

    def _proof_points(self) -> list[dict[str, Any]]:
        points = []
        for number, name in PROOF_NAMES.items():
            reasons = self.reasons[number]
            if number == 4 and self.transport_name != "http":
                reasons = ["Response headers are not observable through az rest. Use --transport http locally."]
                points.append({"id": number, "name": name, "status": "notObserved", "passed": None, "reasons": reasons})
                continue
            if number == 4 and self.transport is None:
                reasons = ["The http transport did not start."]
            passed = not reasons and not self.cancelled
            points.append(
                {"id": number, "name": name, "status": "pass" if passed else "fail", "passed": passed, "reasons": reasons}
            )
        return points

    def _url_from_stdin(self) -> str:
        """Whether `az rest --url @-` read the relative URL from stdin: a read that exits 0 with
        one JSON object proves it, and reads that all fail do not."""
        if self.transport_name != "az":
            return "notObserved"
        attempted = [record for record in self.requests if record.get("exitCode") is not None]
        if any(
            record.get("exitCode") == 0 and record.get("outcome") == "success" and not record.get("responseError")
            for record in attempted
        ):
            return "works"
        return "failed" if attempted else "notRun"

    def report(self) -> dict[str, Any]:
        inputs = self.inputs
        proof = self._proof_points()
        attempted = [record for record in self.requests if record.get("outcome") not in ("notAttempted", None)]
        matrix = [
            {
                "step": record["step"],
                "page": record["page"],
                "expectedAction": record["expectedAction"],
                "outcome": record.get("outcome"),
                "httpStatus": record.get("httpStatus"),
                "deniedAction": record.get("deniedAction"),
                "deniedActionMatchesExpected": (
                    None
                    if not record.get("deniedAction")
                    else fold(record["deniedAction"]) == fold(record["expectedAction"])
                ),
            }
            for record in self.requests
        ]
        mapping = self.observations.get("releaseMapping")
        observations = dict(self.observations)
        observations["timing"] = self._timing()
        extension_list = self.steps.get("listExtensions")
        if extension_list and "pageSizes" in extension_list:
            observations["extensionListPaging"] = {
                key: extension_list[key] for key in ("pages", "pageSizes", "nextLinkStates", "continuationKeys")
            }
        return {
            "schema": REPORT_SCHEMA,
            "identityLabel": inputs.identity_label,
            "transport": self.transport_name,
            "azureCli": self.azure_cli,
            "azRestUrlFromStdin": self._url_from_stdin(),
            "startedAt": self.started_at,
            "armEndpoint": inputs.arm_endpoint,
            "subscription": inputs.subscription,
            "resourceGroup": inputs.group,
            "expectedInstanceId": inputs.instance.id,
            "keyVaultId": inputs.key_vault.id if inputs.key_vault else None,
            "apiVersions": API_VERSIONS,
            "limits": {
                "listing": {
                    "pages": LIST_MAX_PAGES,
                    "entries": LIST_MAX_ENTRIES,
                    "bytes": LIST_MAX_BYTES,
                    "seconds": LIST_MAX_SECONDS,
                    "attempts": 1,
                },
                "requestSeconds": REQUEST_TIMEOUT_SECONDS,
                "getBytes": GET_MAX_BYTES,
                "azureCliCallSeconds": CLI_TIMEOUT_SECONDS,
                "guidedChainSeconds": GUIDED_CHAIN_SECONDS,
                "probe": {"reads": self.max_reads, "bytes": PROBE_MAX_BYTES, "seconds": PROBE_MAX_SECONDS},
            },
            "passed": all(item["passed"] is not False for item in proof),
            "cancelled": self.cancelled,
            "proofPoints": proof,
            "wouldMapTo": mapping.get("aioRelease") if mapping else None,
            "observations": observations,
            "steps": self.steps,
            "permissions": matrix,
            "cliCalls": self.cli_calls,
            "requests": self.requests,
            "totals": {
                "reads": len(attempted),
                "succeeded": sum(1 for record in attempted if record.get("outcome") == "success"),
                "failed": sum(1 for record in attempted if record.get("outcome") != "success"),
                "notAttempted": len(self.requests) - len(attempted),
                "bytes": self.bytes,
                "elapsedSeconds": round(max(0.0, self.clock() - self.started), 3),
            },
        }


# fail() capture ------------------------------------------------------------------------


_NOT_FOUND_OUTCOMES = frozenset({"DeploymentNotFound", "ResourceNotFound", "NotFound", "http404"})
# ARM returns these before it accepts a deployment, so a refused submission leaves no record.
_DEFINITE_REFUSALS = frozenset({"AuthorizationFailed", "InvalidTemplate", "InvalidTemplateDeployment"})
_TERMINAL_STATES = ("Succeeded", "Failed", "Canceled")
CAPTURE_RESULTS = ("proved", "inconclusive", "notRun")


def fail_deployment_name(capture_id: str, variant: str) -> str:
    return f"{FAIL_DEPLOYMENT_PREFIX}{capture_id}-{variant}"


def _marker_paths(node: Any, marker: str, path: str, depth: int = 0) -> list[str]:
    """Name each node of an ARM error that carries the marker, such as `deployment.error.details[0]`."""
    if not isinstance(node, dict) or depth > 8:
        return []
    if isinstance(node.get("error"), dict):
        return _marker_paths(node["error"], marker, path, depth + 1)
    message = node.get("message")
    found = [path] if isinstance(message, str) and marker in message else []
    details = node.get("details")
    for index, item in enumerate(details[:16] if isinstance(details, list) else []):
        found.extend(_marker_paths(item, marker, f"{path}.details[{index}]", depth + 1))
    return found


class FailCapture:
    """Record the error ARM returns for `fail()` through the deployment calls Site Ops makes.

    Each template is submitted with `--no-wait` as `isp-<capture ID>-<template>`, a name the
    ledger records before the submission. The capture polls `show` to a terminal state and reads
    the failed operations. Then it deletes the deployment record, when one exists, and confirms
    that it is gone. An error counts as fail() evidence only when it carries the template's
    marker. Every call ends by the deadline, and a template starts only when its cleanup still
    fits. Recorded messages keep their shape, with the subscription, principals, GUIDs, local
    paths and the deployment, resource group and instance names replaced.
    """

    def __init__(
        self,
        inputs: Inputs,
        runner: Runner,
        az: str,
        work_dir: Path,
        capture_id: str,
        ledger: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        deadline: float | None = None,
    ) -> None:
        self.inputs, self.runner, self.az, self.work_dir = inputs, runner, az, work_dir
        self.capture_id, self.ledger = capture_id, ledger
        self.clock, self.sleep, self.deadline = clock, sleep, deadline
        self.cancelled = False

    def _remaining(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - self.clock()

    def _hide(self, text: str, name: str) -> str:
        shaped = scrub_identities(text, self.inputs.subscription)
        replacements = {
            name: "<deployment>",
            str(self.work_dir): "<scratch>",
            self.inputs.group: "<resourceGroup>",
            self.inputs.instance.name: "<instance>",
        }
        for value, placeholder in sorted(replacements.items(), key=lambda item: -len(item[0])):
            shaped = re.sub(re.escape(value), placeholder, shaped, flags=re.IGNORECASE)
        return shaped[:STDERR_TEXT_MAX_CHARS]

    def _tree(self, node: Any, name: str, depth: int = 0) -> dict[str, Any] | None:
        """Keep an ARM error's code, message shape and nested details."""
        if not isinstance(node, dict) or depth > 8:
            return None
        if isinstance(node.get("error"), dict):
            return self._tree(node["error"], name, depth + 1)
        code, message, details = node.get("code"), node.get("message"), node.get("details")
        children = [self._tree(item, name, depth + 1) for item in (details[:16] if isinstance(details, list) else [])]
        return {
            "code": code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else None,
            "message": self._hide(message, name) if isinstance(message, str) else None,
            "details": [child for child in children if child is not None],
        }

    def _az(
        self, args: list[str], name: str, timeout: float, files: dict[str, str] | None = None, reserve: float = 0.0
    ) -> tuple[RunResult, dict[str, Any]]:
        """Run one Azure CLI call that ends `reserve` seconds before the deadline, or skip it."""
        placeholders = {
            self.inputs.subscription: SUBSCRIPTION_PLACEHOLDER,
            self.inputs.group: "<resourceGroup>",
            name: "<deployment>",
            **(files or {}),
        }
        record: dict[str, Any] = {"command": "az " + " ".join(placeholders.get(arg, arg) for arg in args)}
        timeout = min(timeout, self._remaining() - reserve)
        if timeout < 1:
            record.update(outcome="notAttempted", exitCode=None)
            return RunResult(None, b"", b""), record
        started = self.clock()
        result = self.runner([self.az, *args], timeout, CLI_MAX_BYTES)
        record.update(exitCode=result.returncode, elapsedSeconds=round(max(0.0, self.clock() - started), 3))
        if result.launch_error:
            record["outcome"] = "azNotStarted"
        elif result.timed_out:
            record["outcome"] = "timeout"
        elif result.exceeded:
            record["outcome"] = "responseLimit"
        elif result.returncode == 0:
            record["outcome"] = "success"
        else:
            record["outcome"] = parse_cli_error(result.stderr, self.inputs.subscription)["outcome"]
        stderr = _stderr_text(result.stderr)
        if stderr:
            record["stderr"] = self._hide(stderr, name)
        return result, record

    def _scope(self) -> list[str]:
        return ["--subscription", self.inputs.subscription, "--resource-group", self.inputs.group]

    def _show(self, name: str, timeout: float = FAIL_SHOW_SECONDS, reserve: float = 0.0) -> tuple[RunResult, dict[str, Any]]:
        args = ["deployment", "group", "show", *self._scope(), "--name", name, "--output", "json"]
        return self._az(args, name, timeout, reserve=reserve)

    def _note(self, name: str, state: str) -> bool:
        """Append the deployment name to the private ledger, which a later cleanup reads."""
        if self.ledger is None:
            return True
        try:
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(self.ledger, flags, 0o600), "wb") as handle:
                handle.write((json.dumps({"name": name, "state": state}) + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            return False
        return True

    @staticmethod
    def _record_found(observed: dict[str, Any]) -> bool | None:
        if observed["outcome"] == "success":
            return True
        return False if observed["outcome"] in _NOT_FOUND_OUTCOMES else None

    def _poll(self, record: dict[str, Any], name: str, marker: str) -> None:
        deadline = self.clock() + FAIL_POLL_SECONDS
        polls = 0
        while True:
            timeout = min(FAIL_SHOW_SECONDS, max(1.0, deadline - self.clock()))
            result, observed = self._show(name, timeout, reserve=FAIL_CLEANUP_RESERVE_SECONDS)
            polls += 1
            document, state = None, None
            if observed["outcome"] == "success":
                try:
                    document = parse_document(result.stdout)
                except ValueError:
                    observed["outcome"] = "malformed"
                else:
                    properties = document.get("properties")
                    state = _project(properties.get("provisioningState")) if isinstance(properties, dict) else None
            if state in _TERMINAL_STATES or observed["outcome"] == "notAttempted" or self.clock() >= deadline:
                break
            pause = min(FAIL_POLL_INTERVAL_SECONDS, deadline - self.clock())
            if pause > 0:
                self.sleep(pause)
        deployment: dict[str, Any] = {"polls": polls, "provisioningState": state, "lastShow": observed}
        record["deployment"] = deployment
        if state in ("Failed", "Canceled") and document is not None:
            node = document["properties"].get("error")
            deployment.update(error=self._tree(node, name), errorCodes=error_codes(node))
            record["markerLocations"].extend(_marker_paths(node, marker, "deployment.error"))
            record["operations"] = self._operations(record, name, marker)

    def _operations(self, record: dict[str, Any], name: str, marker: str) -> dict[str, Any]:
        args = ["deployment", "operation", "group", "list", *self._scope(), "--name", name, "--output", "json"]
        result, observed = self._az(args, name, FAIL_OPERATIONS_SECONDS, reserve=FAIL_CLEANUP_RESERVE_SECONDS)
        summary: dict[str, Any] = {**observed, "count": None, "failed": []}
        if observed["outcome"] != "success":
            return summary
        try:
            operations = json.loads(_decode(result.stdout))
        except ValueError:
            operations = None
        if not isinstance(operations, list):
            summary["outcome"] = "malformed"
            return summary
        summary["count"] = len(operations)
        for operation in operations[:32]:
            properties = operation.get("properties") if isinstance(operation, dict) else None
            if not isinstance(properties, dict) or properties.get("provisioningState") != "Failed":
                continue
            status = properties.get("statusMessage")
            index = len(summary["failed"])
            record["markerLocations"].extend(_marker_paths(status, marker, f"operations[{index}]"))
            summary["failed"].append(
                {
                    "statusCode": _project(properties.get("statusCode")),
                    "error": self._tree(status, name),
                    "errorCodes": error_codes(status),
                }
            )
        return summary

    def _cleanup(self, name: str, seen: bool, never_created: bool) -> dict[str, Any]:
        """Delete the record and confirm it is gone. A missing record counts as gone only when the
        record was seen before it was deleted, or the submission proved no record can appear."""
        _, before = self._show(name)
        found = self._record_found(before)
        cleanup: dict[str, Any] = {"recordFound": found, "deleted": False, "recordAbsent": False, "pending": True}
        if found is None:
            cleanup["show"] = before
        if found is False:
            confirmed = seen or never_created
            cleanup.update(recordAbsent=confirmed, pending=not confirmed)
            return cleanup
        args = ["deployment", "group", "delete", *self._scope(), "--name", name]
        _, deleted = self._az(args, name, FAIL_DELETE_SECONDS)
        cleanup["delete"] = deleted
        if deleted["outcome"] == "notAttempted":
            return cleanup
        _, after = self._show(name)
        confirmed = self._record_found(after) is False and (seen or found is True or never_created)
        cleanup.update(
            deleted=deleted["outcome"] == "success" and confirmed, recordAbsent=confirmed, pending=not confirmed
        )
        if not confirmed:
            cleanup["showAfterDelete"] = after
        return cleanup

    @staticmethod
    def _never_created(record: dict[str, Any]) -> bool:
        """Whether the submission proves that no deployment record can appear: Azure CLI never started,
        or ARM refused it with the refusal marker or a validation or authorization code."""
        submit = record.get("submit")
        if submit is None or submit["outcome"] == "success":
            return False
        if submit["outcome"] == "azNotStarted":
            return True
        if submit["outcome"] in ("timeout", "responseLimit") or not submit.get("exitCode"):
            return False
        first = submit["leadingCode"] or next(iter(submit["codeLines"] + submit["jsonCodes"]), None)
        return "submit.stderr" in record["markerLocations"] or first in _DEFINITE_REFUSALS

    @staticmethod
    def _attribute(record: dict[str, Any]) -> None:
        """Prove fail() only from its marker: in Azure CLI's error when the submission was refused,
        or in ARM's error details when the deployment failed. Anything else stays inconclusive."""
        submit = record.get("submit")
        if submit is None:
            if record.get("cancelled"):
                record.update(captureResult="inconclusive", inconclusiveCode="cancelled")
            return
        locations = record["markerLocations"]
        state = record.get("deployment", {}).get("provisioningState")
        if submit["outcome"] != "success" and "submit.stderr" in locations:
            record.update(captureResult="proved", phase="validation")
        elif state in ("Failed", "Canceled") and any(location != "submit.stderr" for location in locations):
            record.update(captureResult="proved", phase="deployment")
        else:
            codes = [submit["outcome"]] if submit["outcome"] != "success" else []
            codes += record.get("deployment", {}).get("errorCodes", [])
            fallback = "cancelled" if record.get("cancelled") else state or "noRefusal"
            record.update(captureResult="inconclusive", inconclusiveCode=next(iter(codes), fallback))

    def _variant(self, variant: str) -> dict[str, Any]:
        name = fail_deployment_name(self.capture_id, variant)
        marker = f"isp-refusal-{secrets.token_hex(8)}"
        record: dict[str, Any] = {
            "variant": variant, "deploymentName": name, "template": FAIL_TEMPLATES[variant],
            "captureResult": "notRun", "phase": None, "markerLocations": [],
        }
        if self._remaining() < FAIL_VARIANT_MIN_SECONDS:
            record["reason"] = "timeBudget"
            return record
        template = self.work_dir / f"{variant}.json"
        parameters = self.work_dir / f"{variant}.parameters.json"
        values: dict[str, Any] = {"message": FAIL_MESSAGE.format(marker=marker)}
        if variant == "existing":
            values["instanceName"] = self.inputs.instance.name
        try:
            write_report(template, json.dumps(FAIL_TEMPLATES[variant], indent=2))
            write_report(
                parameters,
                json.dumps({
                    "$schema": _PARAMETERS_SCHEMA,
                    "contentVersion": "1.0.0.0",
                    "parameters": {key: {"value": value} for key, value in values.items()},
                }),
            )
        except OSError:
            record["reason"] = "templateNotWritten"
            return record
        if not self._note(name, "submitted"):
            record["reason"] = "ledgerNotWritten"
            return record
        try:
            args = [
                "deployment", "group", "create", *self._scope(), "--template-file", str(template), "--name", name,
                "--output", "json", "--parameters", f"@{parameters}", "--no-wait", "--no-prompt",
            ]
            files = {str(template): "<template>", f"@{parameters}": "@<parameters>"}
            result, submit = self._az(args, name, FAIL_SUBMIT_SECONDS, files, reserve=FAIL_CLEANUP_RESERVE_SECONDS)
            stderr = _decode(result.stderr)
            submit.update(cli_error_codes(stderr))
            if marker in stderr:
                record["markerLocations"].append("submit.stderr")
            record["submit"] = submit
            if submit["outcome"] == "success":
                self._poll(record, name, marker)
        except KeyboardInterrupt:
            self.cancelled = True
            record["cancelled"] = True
        finally:
            seen = record.get("deployment", {}).get("provisioningState") is not None
            record["cleanup"] = self._cleanup(name, seen, self._never_created(record))
            if record["cleanup"]["recordAbsent"]:
                self._note(name, "absent")
        self._attribute(record)
        return record

    def run(self) -> dict[str, Any]:
        """Run each template. The capture is proved only when every template proved fail()."""
        variants = []
        for variant in FAIL_TEMPLATES:
            if self.cancelled:
                variants.append({
                    "variant": variant, "template": FAIL_TEMPLATES[variant], "captureResult": "notRun",
                    "phase": None, "markerLocations": [], "reason": "cancelled",
                })
                continue
            variants.append(self._variant(variant))
        results = [item["captureResult"] for item in variants]
        if all(result == "notRun" for result in results):
            overall = "notRun"
        elif all(result == "proved" for result in results):
            overall = "proved"
        else:
            overall = "inconclusive"
        return {"captureResult": overall, "captureId": self.capture_id, "cancelled": self.cancelled, "variants": variants}


# Public reports --------------------------------------------------------------------

# A public report and every log line hold only these value shapes: codes and states,
# versions, Azure RBAC actions, API versions, property and query key names, marker paths,
# counts, booleans and fixed text. Provider messages, Azure CLI output, resource IDs and
# names never leave the full report.
_PUBLIC_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,99}")
_PUBLIC_VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}(?:-[A-Za-z0-9.]{1,40})?")
_PUBLIC_API = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-preview)?")
_PUBLIC_ACTION = re.compile(r"[A-Za-z][A-Za-z0-9.]{0,99}(?:/[A-Za-z][A-Za-z0-9.]{0,99}){1,8}")
_PUBLIC_KEY = re.compile(r"\$?[A-Za-z][A-Za-z0-9_-]{0,63}")
_PUBLIC_MARKER_PATH = re.compile(r"(?:submit\.stderr|deployment\.error|operations\[[0-9]{1,2}\])(?:\.details\[[0-9]{1,2}\]){0,8}")
_PUBLIC_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")
_PUBLIC_RELEASE = re.compile(r"[0-9]{4}")
_STEP_STATES = frozenset({"complete", "failed", "incomplete", "skipped"})
_LINK_STATES = frozenset({"absent", "null", "present", "invalid"})


def _allow(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _one_of(value: Any, allowed: Any) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _number(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _status(value: Any) -> int | str | None:
    return value if value == "2xx" else _number(value)


def _codes(values: Any, pattern: re.Pattern[str] = _PUBLIC_TOKEN) -> list[str]:
    return [value for value in values[:32] if _allow(value, pattern)] if isinstance(values, list) else []


def _count(value: Any) -> int | None:
    return len(value) if isinstance(value, list) else None


def _public_read(read: Any) -> dict[str, Any] | None:
    if not isinstance(read, dict):
        return None
    return {
        "apiVersion": _allow(read.get("apiVersion"), _PUBLIC_API),
        "outcome": _allow(read.get("outcome"), _PUBLIC_TOKEN),
        "httpStatus": _status(read.get("httpStatus")),
        "readable": _flag(read.get("readable")),
        "version": _allow(read.get("version"), _PUBLIC_VERSION),
        "provisioningState": _allow(read.get("provisioningState"), _PUBLIC_TOKEN),
        "propertyNames": _codes(read.get("propertyNames"), _PUBLIC_KEY),
        "customLocationValid": isinstance(read.get("customLocationId"), str) and not read.get("customLocationProblems"),
        "problemCount": len(read.get("problems") or []) + len(read.get("customLocationProblems") or []),
    }


def _public_signal(observed: Any) -> dict[str, Any] | None:
    if not isinstance(observed, dict):
        return None
    return {
        "outcome": _allow(observed.get("outcome"), _PUBLIC_TOKEN),
        "httpStatus": _status(observed.get("httpStatus")),
        "errorCode": _allow(observed.get("errorCode"), _PUBLIC_TOKEN),
        "exitCode": _number(observed.get("exitCode")),
        "entries": _number(observed.get("entries")),
        "nextLinkState": _one_of(observed.get("nextLinkState"), _LINK_STATES),
    }


def _public_observations(observations: dict[str, Any]) -> dict[str, Any]:
    public: dict[str, Any] = {}
    reads = observations.get("instanceReads")
    if isinstance(reads, dict):
        public["instanceReads"] = {
            "july": _public_read(reads.get("july")),
            "october": _public_read(reads.get("october")),
            "versionsAgree": _flag(reads.get("versionsAgree")),
        }
    location = observations.get("customLocation")
    if isinstance(location, dict):
        public["customLocation"] = {
            "hostType": _allow(location.get("hostType"), _PUBLIC_TOKEN),
            "hostResourceIdPresent": isinstance(location.get("hostResourceId"), str),
            "clusterExtensionCount": _count(location.get("clusterExtensionIds")),
        }
    extensions = observations.get("clusterExtensions")
    if isinstance(extensions, list):
        public["clusterExtensions"] = {
            "count": len(extensions),
            "extensionTypes": _codes([item.get("extensionType") for item in extensions if isinstance(item, dict)]),
        }
    membership = observations.get("membership")
    if isinstance(membership, dict):
        public["membership"] = {key: _count(value) for key, value in membership.items() if key in (
            "aioExtensionsOnCluster", "aioMembers", "staleMembers", "membersOnOtherHosts",
        )}
    extension = observations.get("aioExtension")
    if isinstance(extension, dict):
        public["aioExtension"] = {
            "currentVersion": _allow(extension.get("currentVersion"), _PUBLIC_VERSION),
            "version": _allow(extension.get("version"), _PUBLIC_VERSION),
            "releaseTrain": _allow(extension.get("releaseTrain"), _PUBLIC_TOKEN),
            "provisioningState": _allow(extension.get("provisioningState"), _PUBLIC_TOKEN),
        }
    mapping = observations.get("releaseMapping")
    if isinstance(mapping, dict):
        public["releaseMapping"] = {
            "aioRelease": _allow(mapping.get("aioRelease"), _PUBLIC_RELEASE),
            "matched": mapping.get("matchedRow") is not None,
            "refused": bool(mapping.get("refusal")),
        }
    signals = observations.get("absenceSignals")
    if isinstance(signals, dict):
        public["absenceSignals"] = {
            label: _public_signal(signals.get(label))
            for label in ("outOfScopeGroup", "missingCluster", "missingClusterExtensionList")
        }
        public["absenceSignals"]["missingParentDistinguishable"] = _flag(signals.get("missingParentDistinguishable"))
    timing = observations.get("timing")
    if isinstance(timing, dict):
        public["timing"] = {key: _number(value) if not isinstance(value, bool) else value for key, value in timing.items()}
    paging = observations.get("extensionListPaging")
    if isinstance(paging, dict):
        public["extensionListPaging"] = {
            "pages": _number(paging.get("pages")),
            "pageSizes": [size for size in paging.get("pageSizes", []) if _number(size) is not None],
            "nextLinkStates": [state for state in paging.get("nextLinkStates", []) if state in _LINK_STATES],
            "continuationKeys": [_codes(keys, _PUBLIC_KEY) for keys in paging.get("continuationKeys", [])],
        }
    vault = observations.get("keyVault")
    if isinstance(vault, dict):
        public["keyVault"] = {"sameResourceGroup": _flag(vault.get("sameResourceGroup"))}
    return public


def _public_request(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "step": _one_of(record.get("step"), EXPECTED_ACTIONS),
        "page": _number(record.get("page")),
        "apiVersion": _allow(record.get("apiVersion"), _PUBLIC_API),
        "expectedAction": _allow(record.get("expectedAction"), _PUBLIC_ACTION),
        "outcome": _allow(record.get("outcome"), _PUBLIC_TOKEN),
        "responseError": bool(record.get("responseError")),
        "httpStatus": _status(record.get("httpStatus")),
        "exitCode": _number(record.get("exitCode")),
        "deniedAction": _allow(record.get("deniedAction"), _PUBLIC_ACTION),
        "deniedActionMatchesExpected": (
            None if not record.get("deniedAction")
            else fold(str(record["deniedAction"])) == fold(str(record.get("expectedAction")))
        ),
        "entries": _number(record.get("entries")),
        "bytes": _number(record.get("bytes")),
        "elapsedSeconds": _number(record.get("elapsedSeconds")),
        "nextLinkState": _one_of(record.get("nextLinkState"), _LINK_STATES),
        "continuationError": bool(record.get("continuationError")),
        "headersObserved": _flag(record.get("headersObserved")),
        "contentEncoding": _allow(record.get("contentEncoding"), _PUBLIC_TOKEN),
    }


def _public_capture(capture: Any) -> dict[str, Any] | None:
    if not isinstance(capture, dict):
        return None
    variants = []
    for item in capture.get("variants", []):
        variant = _one_of(item.get("variant"), FAIL_TEMPLATES)
        submit, deployment = item.get("submit") or {}, item.get("deployment") or {}
        operations, cleanup = item.get("operations") or {}, item.get("cleanup") or {}
        variants.append({
            "variant": variant,
            "template": FAIL_TEMPLATES.get(variant) if variant else None,
            "captureResult": _one_of(item.get("captureResult"), CAPTURE_RESULTS),
            "phase": _one_of(item.get("phase"), ("validation", "deployment")),
            "inconclusiveCode": _allow(item.get("inconclusiveCode"), _PUBLIC_TOKEN),
            "reason": _allow(item.get("reason"), _PUBLIC_TOKEN),
            "markerLocations": _codes(item.get("markerLocations"), _PUBLIC_MARKER_PATH),
            "submit": {
                "outcome": _allow(submit.get("outcome"), _PUBLIC_TOKEN),
                "exitCode": _number(submit.get("exitCode")),
                "elapsedSeconds": _number(submit.get("elapsedSeconds")),
                "leadingCode": _allow(submit.get("leadingCode"), _PUBLIC_TOKEN),
                "codeLines": _codes(submit.get("codeLines")),
                "jsonCodes": _codes(submit.get("jsonCodes")),
            } if submit else None,
            "deployment": {
                "provisioningState": _allow(deployment.get("provisioningState"), _PUBLIC_TOKEN),
                "polls": _number(deployment.get("polls")),
                "errorCodes": _codes(deployment.get("errorCodes")),
            } if deployment else None,
            "operations": {
                "outcome": _allow(operations.get("outcome"), _PUBLIC_TOKEN),
                "count": _number(operations.get("count")),
                "failedCodes": [_codes(entry.get("errorCodes")) for entry in operations.get("failed", [])],
            } if operations else None,
            "cleanup": {
                "recordFound": _flag(cleanup.get("recordFound")),
                "deleted": _flag(cleanup.get("deleted")),
                "recordAbsent": _flag(cleanup.get("recordAbsent")),
                "pending": _flag(cleanup.get("pending")),
                "deleteOutcome": _allow((cleanup.get("delete") or {}).get("outcome"), _PUBLIC_TOKEN),
            } if cleanup else None,
        })
    return {
        "captureResult": _one_of(capture.get("captureResult"), CAPTURE_RESULTS),
        "reason": _allow(capture.get("reason"), _PUBLIC_TOKEN),
        "cancelled": _flag(capture.get("cancelled")),
        "variants": variants,
    }


def public_report(report: dict[str, Any]) -> dict[str, Any]:
    """Project a report onto the fields a public artifact or log may hold."""
    cli = report.get("azureCli") if isinstance(report.get("azureCli"), dict) else {}
    extensions = cli.get("extensions") if isinstance(cli.get("extensions"), dict) else {}
    internal = report.get("internalError")
    return {
        "schema": REPORT_SCHEMA,
        "publicReport": True,
        "identityLabel": _allow(report.get("identityLabel"), _LABEL),
        "transport": _one_of(report.get("transport"), ("az", "http")),
        "azureCli": {
            "outcome": _allow(cli.get("outcome"), _PUBLIC_TOKEN),
            **{key: _allow(cli.get(key), _PUBLIC_VERSION) for key in ("azure-cli", "azure-cli-core", "azure-cli-telemetry")},
            "extensions": {
                name: _allow(version, _PUBLIC_VERSION)
                for name, version in extensions.items() if _allow(name, _LABEL)
            },
        },
        "azRestUrlFromStdin": _one_of(report.get("azRestUrlFromStdin"), ("works", "failed", "notRun", "notObserved")),
        "startedAt": _allow(report.get("startedAt"), _PUBLIC_TIME),
        "keyVaultRead": report.get("keyVaultId") is not None,
        "apiVersions": API_VERSIONS,
        "limits": report.get("limits"),
        "passed": _flag(report.get("passed")),
        "cancelled": _flag(report.get("cancelled")),
        "internalError": _allow(str(internal).split(":", 1)[0], _PUBLIC_TOKEN) if internal else None,
        "proofPoints": [
            {
                "id": _number(item.get("id")),
                "name": _one_of(item.get("name"), PROOF_NAMES.values()),
                "status": _one_of(item.get("status"), ("pass", "fail", "notObserved")),
                "passed": _flag(item.get("passed")),
                "reasonCount": _count(item.get("reasons")),
            }
            for item in report.get("proofPoints", [])
        ],
        "wouldMapTo": _allow(report.get("wouldMapTo"), _PUBLIC_RELEASE),
        "observations": _public_observations(report.get("observations") or {}),
        "steps": {
            step: {"status": _one_of(summary.get("status"), _STEP_STATES)}
            for step, summary in (report.get("steps") or {}).items() if step in EXPECTED_ACTIONS
        },
        "cliCalls": [
            {
                "command": _one_of(" ".join(str(call.get("command", "")).split()[:2]), ("az cloud", "az account")),
                "outcome": _allow(call.get("outcome"), _PUBLIC_TOKEN),
                "elapsedSeconds": _number(call.get("elapsedSeconds")),
            }
            for call in report.get("cliCalls", [])
        ],
        "requests": [_public_request(record) for record in report.get("requests", [])],
        "totals": {key: _number(value) for key, value in (report.get("totals") or {}).items()},
        **({"failCapture": _public_capture(report["failCapture"])} if "failCapture" in report else {}),
    }


# Inputs, plan and summary ------------------------------------------------------------


def build_inputs(args: argparse.Namespace) -> Inputs:
    subscription = args.subscription or ""
    if not _GUID.fullmatch(subscription):
        raise InputError("--subscription must be a subscription ID, which is a GUID.")
    group = args.resource_group or ""
    if not _GROUP.fullmatch(group) or group.endswith("."):
        raise InputError("--resource-group must be a resource group name.")
    try:
        instance = parse_group_resource(args.instance_id, INSTANCE_NAMESPACE, INSTANCE_TYPE)
    except IdError as exc:
        raise InputError(f"--instance-id {exc}. Pass the full Microsoft.IoTOperations/instances resource ID.") from None
    if not instance.in_group(subscription, group):
        raise InputError("--instance-id must be in the --subscription and --resource-group given.")
    if not _LABEL.fullmatch(args.identity_label or ""):
        raise InputError("--identity-label must be 1 to 64 letters, digits, periods, underscores or hyphens.")
    vault = None
    if args.key_vault_id is not None:
        try:
            vault = parse_group_resource(args.key_vault_id, VAULT_NAMESPACE, VAULT_TYPE)
        except IdError as exc:
            raise InputError(f"--key-vault-id {exc}.") from None
        if fold(vault.subscription) != fold(subscription):
            raise InputError("--key-vault-id must be in the --subscription given.")
    endpoint = urlsplit(args.arm_endpoint or "")
    try:
        port = endpoint.port
    except ValueError:
        port = -1
    if (
        fold(endpoint.scheme) != "https"
        or not endpoint.hostname
        or "@" in endpoint.netloc
        or port is not None
        or endpoint.path not in ("", "/")
        or endpoint.query
        or endpoint.fragment
    ):
        raise InputError("--arm-endpoint must be an https origin such as https://management.azure.com.")
    host = fold(endpoint.hostname)
    return Inputs(
        subscription=subscription,
        group=group,
        instance=instance,
        identity_label=args.identity_label,
        arm_endpoint=f"https://{host}",
        arm_host=host,
        key_vault=vault,
    )


def render_plan(inputs: Inputs, az: str, transport: str, capture_fail: bool = False) -> str:
    def request(path: str, params: list[tuple[str, str]], step: str) -> list[str]:
        url = relative_url(path, params)
        if transport == "http":
            line = f"   HTTPS GET {inputs.arm_endpoint}{url}"
        else:
            line = f"   stdin {url} | {subprocess.list2cmdline([az, *AZ_REST_ARGS])}"
        return [line, f"   needs (inferred): {EXPECTED_ACTIONS[step]}"]

    cluster = "{hostResourceId}"
    absent_group = (inputs.group + ABSENT_GROUP_SUFFIX)[:90].rstrip(".")
    absent_cluster = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.group}"
        f"/providers/{CLUSTER_NAMESPACE}/{CLUSTER_TYPE}/{ABSENT_CLUSTER_NAME}"
    )
    reads = PROBE_MAX_READS_WITH_VAULT if inputs.key_vault else PROBE_MAX_READS
    vault = 1 if inputs.key_vault else 0
    lines = [
        "Installed state probe plan. Plan mode starts no process and makes no Azure request.",
        f"Identity label: {inputs.identity_label}",
        f"Transport: {transport}",
        f"Resource group: {inputs.group}",
        f"Expected instance: {inputs.instance.id}",
        f"ARM endpoint (every nextLink must keep this host): {inputs.arm_endpoint}",
        f"Limits: each Azure CLI call {REQUEST_TIMEOUT_SECONDS:g} seconds and one attempt. Each listing at most "
        f"{LIST_MAX_PAGES} pages, {LIST_MAX_ENTRIES} entries, 2 MiB and {LIST_MAX_SECONDS:g} seconds. The probe "
        f"at most {reads} ARM reads, 10 MiB and {PROBE_MAX_SECONDS:g} seconds. The guided chain is timed against "
        f"{GUIDED_CHAIN_SECONDS:g} seconds.",
        f"The probe refuses to run when {VERIFY_DISABLED_VARIABLE} is set.",
        "",
        f"Before the first read, within {CLI_TIMEOUT_SECONDS:g} seconds each:",
        f"   az {' '.join(VERSION_ARGS)}",
    ]
    if transport == "http":
        lines += [
            f"   az {' '.join(CLOUD_SHOW_ARGS)}   (must name {inputs.arm_endpoint})",
            f"   az {' '.join(token_args(SUBSCRIPTION_PLACEHOLDER))}   (the token stays in memory)",
            "Each read sends Accept-Encoding: identity and the bearer token, refuses redirects and accepts "
            "only HTTP 200.",
        ]
    else:
        lines.append("Each read runs az rest with the relative URL on stdin.")
    lines += [
        "",
        "Checked reads, in order:",
        f"1. GET {inputs.instance.id}?api-version={INSTANCES_JULY_API}",
        *request(inputs.instance.id, [("api-version", INSTANCES_JULY_API)], "getInstanceJuly"),
        f"2. GET {{customLocationId}}?api-version={CUSTOM_LOCATIONS_API}, from the instance read, only when it "
        f"is a custom location in {inputs.group}.",
        *request("{customLocationId}", [("api-version", CUSTOM_LOCATIONS_API)], "getCustomLocation"),
        f"3. GET {cluster}?api-version={CONNECTED_CLUSTERS_API}, from the custom location, only when it is a "
        f"connected cluster in {inputs.group}.",
        *request(cluster, [("api-version", CONNECTED_CLUSTERS_API)], "getCluster"),
        f"4. GET {extension_list_path(cluster)}?api-version={EXTENSIONS_API}",
        *request(extension_list_path(cluster), [("api-version", EXTENSIONS_API)], "listExtensions"),
        f"5 to 7. GET the nextLink of the previous extension page, only while one is returned. It must keep "
        f"{inputs.arm_host}, the path above and api-version {EXTENSIONS_API}.",
    ]
    if inputs.key_vault:
        lines += [
            f"8. GET {inputs.key_vault.id}?api-version={KEY_VAULTS_API}",
            *request(inputs.key_vault.id, [("api-version", KEY_VAULTS_API)], "getKeyVault"),
        ]
    lines += [
        "",
        "Evidence reads, after the checked reads:",
        f"{8 + vault}. GET {inputs.instance.id}?api-version={INSTANCES_OCTOBER_API}",
        *request(inputs.instance.id, [("api-version", INSTANCES_OCTOBER_API)], "getInstanceOctober"),
        f"{9 + vault}. GET /subscriptions/{inputs.subscription}/resourceGroups/{absent_group}"
        f"?api-version={RESOURCE_GROUPS_API}, a missing group outside the identity's scope.",
        *request(f"/subscriptions/{inputs.subscription}/resourceGroups/{absent_group}",
                 [("api-version", RESOURCE_GROUPS_API)], "getAbsentGroup"),
        f"{10 + vault}. GET {absent_cluster}?api-version={CONNECTED_CLUSTERS_API}, a missing cluster in the group.",
        *request(absent_cluster, [("api-version", CONNECTED_CLUSTERS_API)], "getAbsentCluster"),
        f"{11 + vault}. GET {extension_list_path(absent_cluster)}?api-version={EXTENSIONS_API}, one page only.",
        *request(extension_list_path(absent_cluster), [("api-version", EXTENSIONS_API)], "listAbsentClusterExtensions"),
    ]
    if capture_fail:
        scope = f"--subscription {inputs.subscription} --resource-group {inputs.group}"
        lines += ["", f"fail() capture, after the reads, for each template ({', '.join(FAIL_TEMPLATES)}):"]
        lines += [
            f"   az deployment group create {scope} --template-file <template> --name "
            f"{FAIL_DEPLOYMENT_PREFIX}<capture ID>-<template> --output json --parameters @<parameters> --no-wait "
            "--no-prompt, after --fail-ledger records the name",
            f"   az deployment group show {scope} --name <deployment> --output json, every "
            f"{FAIL_POLL_INTERVAL_SECONDS:g} seconds for up to {FAIL_POLL_SECONDS:g} seconds",
            f"   az deployment operation group list {scope} --name <deployment> --output json, when it failed",
            f"   az deployment group delete {scope} --name <deployment>, when a record exists, then show again",
            f"Neither template declares a resource. The existing template reads the instance at {INSTANCES_JULY_API}.",
            "Each refusal message carries a new marker. Only an error that returns it proves fail().",
            f"A template starts only with {FAIL_VARIANT_MIN_SECONDS:g} seconds left in --max-seconds, which keeps "
            f"{FAIL_CLEANUP_RESERVE_SECONDS:g} seconds for its cleanup.",
        ]
    lines += ["", "Api-versions:"]
    lines += [f"- {name}: {item['apiVersion']} ({item['source']})" for name, item in API_VERSIONS.items()]
    return redact("\n".join(lines), inputs.subscription)


def render_summary(public: dict[str, Any], output: Path) -> str:
    """Summarize a public report for the log. Every value comes from the public projection."""
    lines = [
        f"Installed state probe {'PASSED' if public['passed'] else 'FAILED'} for identity "
        f"{public['identityLabel']} over {public['transport']}."
    ]
    for item in public["proofPoints"]:
        state = {"pass": "pass", "fail": "FAIL", "notObserved": "not observed"}.get(item["status"], "unknown")
        lines.append(f"  {item['id']}. {item['name']}: {state}, {item['reasonCount']} reason(s) in the full report")
    observations = public["observations"]
    for label, read in (observations.get("instanceReads") or {}).items():
        if isinstance(read, dict):
            lines.append(
                f"  Instance read {read['apiVersion']}: {read['outcome']}, HTTP {read['httpStatus']}, "
                f"version {read['version']}, provisioningState {read['provisioningState']}, "
                f"custom location valid {read['customLocationValid']}"
            )
    paging = observations.get("extensionListPaging")
    if paging:
        lines.append(f"  Extension list pages: sizes {paging['pageSizes']}, nextLink {paging['nextLinkStates']}")
    signals = observations.get("absenceSignals")
    if signals:
        for label in ("outOfScopeGroup", "missingCluster", "missingClusterExtensionList"):
            item = signals[label] or {}
            lines.append(
                f"  {label}: {item.get('outcome')}, HTTP {item.get('httpStatus')}, exit {item.get('exitCode')}, "
                f"{item.get('entries')} entries"
            )
        lines.append(f"  Missing parent distinguishable from an empty list: {signals['missingParentDistinguishable']}")
    timing = observations.get("timing")
    if timing:
        lines.append(
            f"  Guided chain: {timing.get('guidedChainReads')} reads in {timing.get('guidedChainSeconds')} s of "
            f"{timing.get('guidedChainBudgetSeconds')}, slowest read {timing.get('slowestReadSeconds')} s"
        )
    cli = public["azureCli"]
    lines.append(f"  Azure CLI {cli.get('azure-cli')}, extensions {sorted(cli.get('extensions') or {})}")
    lines.append(f"  az rest --url @- read the URL from stdin: {public['azRestUrlFromStdin']}")
    extension, mapping = observations.get("aioExtension"), observations.get("releaseMapping")
    if extension and mapping:
        tuple_text = ", ".join(f"{field} {extension[field]}" for field in TUPLE_FIELDS)
        lines.append(f"  AIO extension: {tuple_text}. Guided map: {public['wouldMapTo'] or 'refused'}")
    else:
        lines.append("  AIO extension: not observed")
    lines.append("  Requests:")
    for record in public["requests"]:
        encoding = ""
        if record["headersObserved"]:
            encoding = f", Content-Encoding {record['contentEncoding'] or 'none'}"
        lines.append(
            f"    {record['step']} p{record['page']} api {record['apiVersion']}: {record['outcome']}, "
            f"HTTP {record['httpStatus']}, exit {record['exitCode']}, {record['entries'] or 0} entries, "
            f"{record['bytes'] or 0} bytes, {record['elapsedSeconds'] or 0} s{encoding}"
        )
    totals = public["totals"]
    lines.append(
        f"  Totals: {totals.get('reads')} reads, {totals.get('failed')} failed, "
        f"{totals.get('notAttempted')} not attempted, {totals.get('bytes')} bytes, {totals.get('elapsedSeconds')} s"
    )
    capture = public.get("failCapture")
    if capture:
        lines.append(f"  fail() capture: {capture['captureResult']}")
        for item in capture["variants"]:
            submit, deployment, cleanup = item["submit"] or {}, item["deployment"] or {}, item["cleanup"] or {}
            lines.append(
                f"    {item['variant']}: {item['captureResult']}, phase {item['phase']}, "
                f"code {item['inconclusiveCode'] or submit.get('leadingCode') or deployment.get('errorCodes')}, "
                f"marker at {item['markerLocations']}, record found {cleanup.get('recordFound')}, "
                f"absent after cleanup {cleanup.get('recordAbsent')}, pending {cleanup.get('pending')}"
            )
    lines.append(f"  Report: {output}")
    return "\n".join(lines)


def write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(text.encode("utf-8"))


# Run summary -----------------------------------------------------------------------

# Each leg writes `<release>-<label>.json`, and the run summary reports every leg, run or not.
SUMMARY_LEGS = ("reader", "deploy", "deploy-azure-cli-floor")
_STEP_OUTCOMES = frozenset({"success", "failure", "skipped", "cancelled", ""})
_TEST_NAME = re.compile(r"[A-Za-z0-9_.]{1,200}::[A-Za-z0-9_]{1,200}")
SUMMARY_MAX_FAILED_TESTS = 50


def junit_summary(path: Path) -> dict[str, Any]:
    """Count the results in a JUnit file and name failed tests without their parameters."""
    if not path.is_file():
        return {"found": False}
    try:
        root = xml.etree.ElementTree.parse(path).getroot()
    except (xml.etree.ElementTree.ParseError, OSError):
        return {"found": True, "readable": False}
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    failed: list[str] = []
    unnamed = 0
    for case in root.iter("testcase"):
        counts["tests"] += 1
        tags = {child.tag for child in case}
        result = next((tag for tag in ("failure", "error", "skipped") if tag in tags), None)
        if result is None:
            continue
        counts["failures" if result == "failure" else "errors" if result == "error" else "skipped"] += 1
        if result == "skipped":
            continue
        name = f"{case.get('classname', '')}::{case.get('name', '').split('[', 1)[0]}"
        if _TEST_NAME.fullmatch(name) and len(failed) < SUMMARY_MAX_FAILED_TESTS:
            failed.append(name)
        else:
            unnamed += 1
    passed = counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
    return {"found": True, "readable": True, **counts, "passed": passed, "failedTests": failed, "unnamedFailures": unnamed}


def _leg_row(label: str, report: dict[str, Any] | None, state: str, planned: bool | None) -> str:
    if report is None:
        if planned is None:
            why = "the probe did not start"
        elif not planned:
            why = "skipped to keep the teardown reserve"
        elif state == "skipped":
            why = "skipped after an earlier step failed"
        elif state in ("failure", "cancelled"):
            why = f"step {state}, no report"
        else:
            why = "not started"
        return f"| {label} | no, {why} | | | | | | |"
    public = public_report(report)
    proof = {item["name"]: item["status"] for item in public["proofPoints"]}
    capture = public.get("failCapture")
    if capture is None:
        capture_text = "not requested"
    else:
        details = [
            f"{item['variant']} {item['captureResult']}"
            + (f" at {item['phase']}" if item["phase"] else "")
            + (f" ({item['inconclusiveCode']})" if item["inconclusiveCode"] else "")
            for item in capture["variants"]
        ]
        capture_text = f"{capture['captureResult']}: {', '.join(details) or 'no template ran'}"
    return (
        f"| {label} | yes | {public['azureCli'].get('azure-cli')} | {proof.get('instanceRead')} | "
        f"{'pass' if public['passed'] else 'FAIL'} | {public['wouldMapTo'] or 'none'} | "
        f"{public['azRestUrlFromStdin']} | {capture_text} |"
    )


def render_run_summary(
    release: str,
    reports: dict[str, dict[str, Any] | None],
    states: dict[str, str],
    planned: dict[str, bool | None],
    junit: dict[str, Any],
) -> str:
    """Render the per cell Markdown summary of the E2E results and every probe leg."""
    lines = [f"### Installed state probe, AIO {_allow(release, _PUBLIC_RELEASE) or 'unknown'}", ""]
    if not junit.get("found"):
        lines.append("E2E tests: no JUnit results.")
    elif not junit.get("readable"):
        lines.append("E2E tests: the JUnit results could not be read.")
    else:
        lines.append(
            f"E2E tests: {junit['tests']} run, {junit['passed']} passed, {junit['failures']} failed, "
            f"{junit['errors']} errors, {junit['skipped']} skipped. JUnit stays on the runner."
        )
        lines.extend(f"- Failed: `{name}`" for name in junit["failedTests"])
        if junit["unnamedFailures"]:
            lines.append(f"- {junit['unnamedFailures']} more failed test(s) without a publishable name.")
    lines += [
        "",
        "| Leg | Ran | Azure CLI | Instance read at 2026-07-01 | Probe | wouldMapTo | `az rest --url @-` | fail() capture |",
        "|---|---|---|---|---|---|---|---|",
    ]
    lines += [
        _leg_row(label, reports.get(label), states.get(label, ""), planned.get(label))
        for label in SUMMARY_LEGS
    ]
    return "\n".join(lines) + "\n"


def summarize(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="installed_state_probe.py summarize")
    parser.add_argument("--release", required=True)
    parser.add_argument("--reports", required=True, help="Directory of the public probe reports.")
    parser.add_argument("--junit", required=True, help="JUnit file of the install tests.")
    parser.add_argument(
        "--leg", nargs=3, action="append", default=[], metavar=("LABEL", "OUTCOME", "PLANNED"),
        help="A leg label, its probe step outcome, and true or false as the budget planned it, empty when it did not plan.",
    )
    args = parser.parse_args(argv)
    states: dict[str, str] = {}
    planned: dict[str, bool | None] = {}
    for label, outcome, chosen in args.leg:
        if label in SUMMARY_LEGS and outcome in _STEP_OUTCOMES:
            states[label] = outcome
            planned[label] = {"true": True, "false": False}.get(chosen)
    reports: dict[str, dict[str, Any] | None] = {}
    for label in SUMMARY_LEGS:
        path = Path(args.reports) / f"{args.release}-{label}.json"
        try:
            reports[label] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            reports[label] = None
    print(render_run_summary(args.release, reports, states, planned, junit_summary(Path(args.junit))), end="")
    return 0


# Command line ----------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Probe the ARM reads that guided detection of an installed AIO release needs."
    )
    parser.add_argument("--subscription", required=True, help="Subscription ID of the instance.")
    parser.add_argument("--resource-group", required=True, help="Resource group of the instance.")
    parser.add_argument("--instance-id", required=True, help="Full resource ID of the expected AIO instance.")
    parser.add_argument("--identity-label", required=True, help="Label for the signed in identity, such as reader.")
    parser.add_argument("--output", help="Path of the JSON report. The file must not exist yet.")
    parser.add_argument("--key-vault-id", help="Optional Key Vault ID to read as the last request.")
    parser.add_argument("--arm-endpoint", default="https://management.azure.com", help="ARM origin of the az cloud.")
    parser.add_argument("--az", help="Path of the az executable. The default searches absolute PATH entries.")
    parser.add_argument(
        "--transport", choices=("az", "http"), default="az",
        help="az, the default, runs az rest with the URL on stdin. http is a local evidence mode that sends the "
        "GETs with the standard library and an az token.",
    )
    parser.add_argument(
        "--public-report", action="store_true",
        help="Write only codes, states, versions, counts and booleans, with no provider text, IDs or names.",
    )
    parser.add_argument(
        "--capture-fail", action="store_true",
        help="After the reads, submit two templates that call fail() and declare no resources, record ARM's error "
        "and delete their deployment records. Needs an identity that can create deployments.",
    )
    parser.add_argument(
        "--fail-capture-id",
        help="Names the deployments isp-<ID>-<template>. Letters, digits, periods and hyphens, at most 49. "
        "The default is random.",
    )
    parser.add_argument("--fail-ledger", help="Private file that records each deployment name before it is submitted.")
    parser.add_argument(
        "--max-seconds", type=float,
        help="Wall clock budget for the whole probe. Every Azure CLI call ends within it.",
    )
    parser.add_argument("--plan", action="store_true", help="Print every request and exit without starting a process.")
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    runner: Runner | None = None,
    clock: Callable[[], float] | None = None,
    https_handler: urllib.request.BaseHandler | None = None,
    sleep: Callable[[float], None] | None = None,
    scratch_dir: Path | None = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["summarize"]:
        return summarize(argv[1:])
    args = parse_args(argv)
    clock = clock or time.monotonic
    try:
        inputs = build_inputs(args)
        capture_id = args.fail_capture_id or secrets.token_hex(6)
        if not _CAPTURE_ID.fullmatch(capture_id):
            raise InputError("--fail-capture-id must be 1 to 49 letters, digits, periods or hyphens.")
        if args.max_seconds is not None and not 0 < args.max_seconds <= 86400:
            raise InputError("--max-seconds must be more than 0 and at most 86400.")
    except InputError as exc:
        print(f"installed_state_probe: {exc}", file=sys.stderr)
        return 2
    deadline = None if args.max_seconds is None else clock() + args.max_seconds
    if args.plan:
        print(render_plan(inputs, args.az or "az", args.transport, args.capture_fail))
        return 0
    if not args.output:
        print("installed_state_probe: --output is required unless --plan is given.", file=sys.stderr)
        return 2
    output = Path(args.output)
    if output.exists():
        print(f"installed_state_probe: {output} exists. Choose a new report path.", file=sys.stderr)
        return 2
    if os.environ.get(VERIFY_DISABLED_VARIABLE):
        print(
            f"installed_state_probe: {VERIFY_DISABLED_VARIABLE} turns off Azure CLI certificate verification. "
            "Unset it and run again.",
            file=sys.stderr,
        )
        return 2
    if args.az is not None:
        if not Path(args.az).is_file():
            print("installed_state_probe: --az does not name a file.", file=sys.stderr)
            return 2
        az = str(Path(args.az).resolve())
    else:
        az = find_az() if runner is None else "az"
        if az is None:
            print("installed_state_probe: Azure CLI was not found on an absolute PATH entry. Pass --az.", file=sys.stderr)
            return 2
    run = runner or run_subprocess
    version_timeout = CLI_TIMEOUT_SECONDS if deadline is None else max(1.0, min(CLI_TIMEOUT_SECONDS, deadline - clock()))
    azure_cli = azure_cli_version(az, run, inputs.subscription, version_timeout)
    cli_calls: list[dict[str, Any]] = []
    failure = None
    transport: AzTransport | HttpTransport | None
    if args.transport == "http":
        transport, cli_calls, failure = prepare_http(az, run, inputs, https_handler)
    else:
        transport = AzTransport(run, az, inputs.subscription)
    probe = Probe(
        inputs, transport, clock=clock, transport_name=args.transport,
        setup_failure=failure, cli_calls=cli_calls, azure_cli=azure_cli, deadline=deadline,
    )
    exit_code = 0
    try:
        report = probe.run()
        if args.capture_fail and report["cancelled"]:
            report["failCapture"] = {"captureResult": "notRun", "reason": "cancelled", "variants": []}
        elif args.capture_fail:
            ledger = Path(args.fail_ledger) if args.fail_ledger else None
            with tempfile.TemporaryDirectory(prefix="installed-state-probe-", dir=scratch_dir) as work:
                capture = FailCapture(
                    inputs, run, az, Path(work), capture_id, ledger, clock, sleep or time.sleep, deadline
                )
                report["failCapture"] = capture.run()
                report["cancelled"] = capture.cancelled
    except Exception as exc:  # A probe bug must still leave evidence rather than a traceback alone.
        report = probe.report()
        report["passed"] = False
        report["internalError"] = scrub(f"{type(exc).__name__}: {exc}", inputs.subscription)
        exit_code = 3
    public = public_report(report)
    written = public if args.public_report else report
    text = redact(json.dumps(written, indent=2), inputs.subscription) + "\n"
    try:
        write_report(output, text)
    except OSError as exc:
        print(f"installed_state_probe: the report could not be written ({exc.strerror}).", file=sys.stderr)
        return 2
    print(redact(render_summary(public, output), inputs.subscription), file=sys.stderr)
    if exit_code:
        return exit_code
    if report["cancelled"]:
        return 130
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # The log is public, so an unexpected failure names only its type.
        print(f"installed_state_probe: internal error ({type(error).__name__}).", file=sys.stderr)
        sys.exit(3)
