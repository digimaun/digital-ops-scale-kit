"""Offline tests for tests/e2e/installed_state_probe.py. No test starts the real Azure CLI or reaches Azure."""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.response
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import pytest

PROBE_PATH = Path(__file__).resolve().parent / "e2e" / "installed_state_probe.py"


def _load_probe():
    spec = importlib.util.spec_from_file_location("installed_state_probe", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load_probe()

SUB = "11111111-2222-3333-4444-555555555555"
RG = "rg-probe"
BASE = f"/subscriptions/{SUB}/resourceGroups/{RG}"
INSTANCE = f"{BASE}/providers/Microsoft.IoTOperations/instances/aio-one"
CL = f"{BASE}/providers/Microsoft.ExtendedLocation/customLocations/cl-one"
CLUSTER = f"{BASE}/providers/Microsoft.Kubernetes/connectedClusters/cluster-one"
EXT_PATH = f"{CLUSTER}/providers/Microsoft.KubernetesConfiguration/extensions"
AIO_EXT = f"{EXT_PATH}/azure-iot-operations-abcde"
SSC_EXT = f"{EXT_PATH}/azure-secret-store"
ABSENT_GROUP = f"/subscriptions/{SUB}/resourceGroups/{RG}-installed-state-probe-absent"
ABSENT_CLUSTER = f"{BASE}/providers/Microsoft.Kubernetes/connectedClusters/installed-state-probe-absent"
ABSENT_EXT = f"{ABSENT_CLUSTER}/providers/Microsoft.KubernetesConfiguration/extensions"
ARM = "https://management.azure.com"
EMAIL = "reader.person@contoso.example"
OBJECT_ID = "99999999-8888-7777-6666-000000000000"
TOKEN = "eyJ0eXAiOiJKV1QifQ.unit-test-token-value.c2lnbmF0dXJl"
JULY, OCTOBER = "2026-07-01", "2026-10-01"
AZ_VERSION = {"azure-cli": "2.94.0", "azure-cli-core": "2.94.0", "azure-cli-telemetry": "1.1.0", "extensions": {}}


# Fake ARM ---------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


Response = Callable[[float, int, "FakeAz"], Any]


def ok(body: dict[str, Any], seconds: float = 0.0) -> Response:
    data = json.dumps(body, indent=2).encode("utf-8")

    def respond(timeout: float, cap: int, fake: FakeAz) -> Any:
        if seconds > timeout:
            fake.clock.now += timeout
            return probe.RunResult(None, b"", b"", timed_out=True)
        fake.clock.now += seconds
        if len(data) > cap:
            return probe.RunResult(None, data[:cap], b"", exceeded=True)
        return probe.RunResult(0, data, b"")

    return respond


def sized(body: dict[str, Any], size: int) -> Response:
    padded = dict(body, padding="")
    overhead = len(json.dumps(padded, indent=2).encode("utf-8"))
    padded["padding"] = "x" * (size - overhead)
    return ok(padded)


def fail(stderr: str) -> Response:
    return lambda timeout, cap, fake: probe.RunResult(1, b"", stderr.encode("utf-8"))


def hang() -> Response:
    return lambda timeout, cap, fake: probe.RunResult(None, b"", b"", timed_out=True)


def arm_error(code: str, message: str, reason: str = "Bad Request") -> str:
    return f"ERROR: {reason}({json.dumps({'error': {'code': code, 'message': message}})})\n"


def denied(action: str, scope: str) -> str:
    message = (
        f"The client '{EMAIL}' with object id '{OBJECT_ID}' does not have authorization to perform action "
        f"'{action}' over scope '{scope}' or the scope is invalid. If access was recently granted, please "
        "refresh your credentials."
    )
    return arm_error("AuthorizationFailed", message, "Forbidden")


GROUP_DENIED = denied("Microsoft.Resources/subscriptions/resourceGroups/read", ABSENT_GROUP)
CLUSTER_MISSING = arm_error(
    "ResourceNotFound",
    "The Resource 'Microsoft.Kubernetes/connectedClusters/installed-state-probe-absent' under resource group "
    f"'{RG}' was not found.",
    "Not Found",
)
PARENT_MISSING = arm_error(
    "ParentResourceNotFound",
    "Can not perform requested operation on nested resource. Parent resource 'installed-state-probe-absent' "
    "not found.",
    "Not Found",
)


class FakeAz:
    """Answers `az version` and `az rest --method get --url @-` by the path, api-version and continuation
    token of the URL on stdin, hands `az deployment` commands to `deployments`, and rejects anything else."""

    def __init__(
        self, routes: dict[tuple, Response], clock: Clock | None = None, deployments: FakeDeployments | None = None
    ) -> None:
        self.routes = {}
        for key, response in routes.items():
            path, token = key[0], key[1]
            api = key[2] if len(key) > 2 else None
            self.routes[(probe.fold(path), token, api)] = response
        self.clock = clock or Clock()
        self.deployments = deployments
        self.calls: list[dict[str, Any]] = []
        self.version_calls = 0

    def sleep(self, seconds: float) -> None:
        self.clock.now += seconds

    def __call__(self, argv: list[str], timeout: float, cap: int, stdin: bytes | None = None) -> Any:
        if argv[1:] == probe.VERSION_ARGS:
            assert stdin is None and 0 < timeout <= probe.CLI_TIMEOUT_SECONDS
            self.version_calls += 1
            return probe.RunResult(0, json.dumps(AZ_VERSION).encode("utf-8"), b"")
        if argv[1] == "deployment":
            assert stdin is None and self.deployments is not None, argv
            return self.deployments(argv[1:], timeout, self.clock.now)
        assert argv[1:] == probe.AZ_REST_ARGS, argv
        assert stdin is not None, "az rest needs the URL on stdin"
        url = stdin.decode("utf-8")
        parts = urlsplit(url)
        assert not parts.scheme and not parts.netloc and url.startswith("/subscriptions/"), url
        params = parse_qsl(parts.query, keep_blank_values=True)
        self.calls.append(
            {"url": parts.path, "stdin": url, "params": params, "timeout": timeout, "cap": cap, "at": self.clock.now}
        )
        token = next((value for key, value in params if probe.fold(key) == "$skiptoken"), None)
        api = next(value for key, value in params if key == "api-version")
        url = parts.path
        response = self.routes.get((probe.fold(url), token, api)) or self.routes.get((probe.fold(url), token, None))
        assert response is not None, f"unexpected request {url} {params}"
        return response(timeout, cap, self)

    def urls(self) -> list[str]:
        return [call["url"] for call in self.calls]


def instance_entry(resource_id: str = INSTANCE, location: str | None = CL, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": resource_id,
        "name": resource_id.rsplit("/", 1)[-1],
        "type": "Microsoft.IoTOperations/instances",
        "location": "eastus2",
    }
    if location is not None:
        entry["extendedLocation"] = {"name": location, "type": "CustomLocation"}
    entry.update(extra)
    return entry


def instance_body(location: str | None = CL, version: str = "1.4.112") -> dict[str, Any]:
    return instance_entry(
        location=location,
        properties={"version": version, "provisioningState": "Succeeded", "schemaRegistryRef": {}},
    )


def extension(resource_id: str, extension_type: str, version: str = "1.4.112") -> dict[str, Any]:
    return {
        "id": resource_id,
        "name": resource_id.rsplit("/", 1)[-1],
        "type": "Microsoft.KubernetesConfiguration/extensions",
        "properties": {
            "extensionType": extension_type,
            "version": version,
            "currentVersion": version,
            "releaseTrain": "stable",
            "provisioningState": "Succeeded",
            "configurationSettings": {"secret": "never projected"},
        },
    }


def custom_location(members: list[str], host: str = CLUSTER) -> dict[str, Any]:
    return {
        "id": CL,
        "name": "cl-one",
        "type": "Microsoft.ExtendedLocation/customLocations",
        "properties": {"hostResourceId": host, "hostType": "Kubernetes", "clusterExtensionIds": members},
    }


def bodies(aio_version: str = "1.4.112") -> dict[tuple, dict[str, Any]]:
    return {
        (INSTANCE, None): instance_body(),
        (CL, None): custom_location([SSC_EXT, AIO_EXT]),
        (CLUSTER, None): {"id": CLUSTER, "name": "cluster-one", "type": "Microsoft.Kubernetes/connectedClusters"},
        (EXT_PATH, None): {
            "value": [
                extension(AIO_EXT, "microsoft.iotoperations", aio_version),
                extension(SSC_EXT, "microsoft.azure.secretstore", "1.1.0"),
            ]
        },
    }


def world(aio_version: str = "1.4.112") -> dict[tuple, Response]:
    routes = {key: ok(body) for key, body in bodies(aio_version).items()}
    routes[(ABSENT_GROUP, None)] = fail(GROUP_DENIED)
    routes[(ABSENT_CLUSTER, None)] = fail(CLUSTER_MISSING)
    routes[(ABSENT_EXT, None)] = fail(PARENT_MISSING)
    return routes


def next_link(path: str, token: str, host: str = ARM) -> str:
    query = [f"api-version={probe.EXTENSIONS_API}", "%24skiptoken=" + quote(token, safe="")]
    return f"{host}{path}?{'&'.join(query)}"


def arguments(work: Path, *extra: str, instance: str = INSTANCE) -> list[str]:
    return [
        "--subscription", SUB,
        "--resource-group", RG,
        "--instance-id", instance,
        "--identity-label", "reader",
        "--output", str(work / "report.json"),
        *extra,
    ]


def run(work: Path, fake: FakeAz, *extra: str) -> tuple[int, dict[str, Any], str]:
    code = probe.main(arguments(work, *extra), runner=fake, clock=fake.clock, sleep=fake.sleep, scratch_dir=work)
    text = (work / "report.json").read_text(encoding="utf-8")
    return code, json.loads(text), text


def proof(report: dict[str, Any], number: int) -> dict[str, Any]:
    return report["proofPoints"][number - 1]


CHECKED = [INSTANCE, CL, CLUSTER, EXT_PATH]
EVIDENCE = [INSTANCE, ABSENT_GROUP, ABSENT_CLUSTER, ABSENT_EXT]
CHAIN = CHECKED + EVIDENCE


# Pass and mapping -------------------------------------------------------------------


def test_pass_proves_every_point_and_maps_2609(tmp_path: Path) -> None:
    fake = FakeAz(world())
    code, report, text = run(tmp_path, fake)

    assert code == 0
    assert report["passed"] is True
    assert [item["status"] for item in report["proofPoints"]] == ["pass", "pass", "pass", "notObserved"]
    assert report["wouldMapTo"] == "2609"
    assert report["observations"]["aioExtension"]["currentVersion"] == "1.4.112"
    assert fake.urls() == CHAIN
    assert fake.calls[0]["stdin"] == f"{INSTANCE}?api-version={JULY}"
    assert [call["params"] for call in fake.calls[1:]] == [
        [("api-version", "2021-08-31-preview")],
        [("api-version", "2024-07-15-preview")],
        [("api-version", "2023-05-01")],
        [("api-version", OCTOBER)],
        [("api-version", "2021-04-01")],
        [("api-version", "2024-07-15-preview")],
        [("api-version", "2023-05-01")],
    ]
    assert all(call["timeout"] == probe.REQUEST_TIMEOUT_SECONDS == 60 for call in fake.calls)
    assert report["totals"]["reads"] == 8
    assert report["limits"]["probe"]["reads"] == 11
    assert report["limits"]["listing"]["seconds"] == 120
    assert report["azureCli"]["azure-cli"] == "2.94.0" and report["azureCli"]["extensions"] == {}
    assert fake.version_calls == 1
    assert report["observations"]["timing"]["guidedChainReads"] == 4
    assert report["observations"]["timing"]["guidedChainWithinBudget"] is True
    assert "failCapture" not in report
    assert SUB not in text
    assert report["requests"][0]["path"] == INSTANCE.replace(SUB, "<subscription>")
    assert report["requests"][0]["exitCode"] == 0
    assert "never projected" not in text


def test_the_instance_is_read_directly_without_a_group_listing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeAz(world())
    run(tmp_path, fake)
    probe.main(arguments(tmp_path, "--plan"))
    printed = capsys.readouterr().out

    assert not any(url.endswith("/resources") for url in fake.urls())
    assert all("$filter" not in call["stdin"] for call in fake.calls)
    assert "listInstances" not in probe.EXPECTED_ACTIONS
    assert "$filter" not in printed and "/resources?" not in printed
    assert f"1. GET {INSTANCE.replace(SUB, '<subscription>')}?api-version={JULY}" in printed


def test_2610_extension_maps_to_2610(tmp_path: Path) -> None:
    code, report, _ = run(tmp_path, FakeAz(world(aio_version="1.5.45")))

    assert code == 0
    assert report["wouldMapTo"] == "2610"


@pytest.mark.parametrize(
    ("observed", "release", "refused"),
    [
        (("1.4.112", "1.4.112", "Stable", "succeeded"), "2609", False),
        (("1.5.45", "1.5.45", "stable", "Succeeded"), "2610", False),
        (("1.5.45", "1.4.112", "stable", "Succeeded"), None, True),
        (("1.4.112", "1.4.112", "stable", "Updating"), None, True),
        (("1.5.41", "1.5.41", "stable", "Succeeded"), None, True),
        ((None, "1.4.112", "stable", "Succeeded"), None, True),
    ],
)
def test_release_map_uses_exact_versions(observed: tuple, release: str | None, refused: bool) -> None:
    mapping = probe.map_release(dict(zip(probe.TUPLE_FIELDS, observed)))

    assert mapping["aioRelease"] == release
    assert bool(mapping["refusal"]) is refused


# Cross generation instance reads ------------------------------------------------------


def test_instance_reads_record_both_generations(tmp_path: Path) -> None:
    routes = world()
    routes[(INSTANCE, None, OCTOBER)] = fail(
        arm_error("NoRegisteredProviderFound", "No registered resource provider found for API version 2026-10-01.")
    )
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 0, report["proofPoints"]
    reads = report["observations"]["instanceReads"]
    assert reads["july"]["readable"] is True
    assert reads["july"]["version"] == "1.4.112"
    assert reads["july"]["provisioningState"] == "Succeeded"
    assert reads["july"]["propertyNames"] == ["provisioningState", "schemaRegistryRef", "version"]
    assert reads["october"]["outcome"] == "NoRegisteredProviderFound"
    assert reads["october"]["httpStatus"] == 400
    assert proof(report, 3)["passed"] is True


def test_failed_july_read_fails_the_instance_point_and_skips_the_chain(tmp_path: Path) -> None:
    routes = world()
    routes[(INSTANCE, None, JULY)] = fail(arm_error("InvalidApiVersionParameter", "The api-version is invalid."))
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert proof(report, 1)["reasons"][0].startswith("The 2026-07-01 instance read failed: InvalidApiVersionParameter")
    assert fake.urls() == [INSTANCE, *EVIDENCE]
    assert report["steps"]["getCustomLocation"]["status"] == "skipped"
    assert proof(report, 2)["reasons"] == [
        "Not evaluated because the instance read named no custom location in the resource group."
    ]


# Proof point 1 ----------------------------------------------------------------------


def test_missing_extended_location_fails(tmp_path: Path) -> None:
    routes = world()
    routes[(INSTANCE, None)] = ok(instance_body(location=None))
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    assert proof(report, 1)["reasons"] == ["The 2026-07-01 instance read omits extendedLocation."]
    assert report["steps"]["getInstanceJuly"]["status"] == "failed"


def test_cross_group_custom_location_is_never_read(tmp_path: Path) -> None:
    other = CL.replace(f"/resourceGroups/{RG}/", "/resourceGroups/rg-other/")
    routes = world()
    routes[(INSTANCE, None)] = ok(instance_body(location=other))
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert any("another resource group" in reason for reason in proof(report, 1)["reasons"])
    assert fake.urls() == [INSTANCE, *EVIDENCE]
    assert report["steps"]["getCustomLocation"]["status"] == "skipped"


# Proof point 2 ----------------------------------------------------------------------


def test_member_that_the_cluster_does_not_return_fails(tmp_path: Path) -> None:
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [extension(SSC_EXT, "microsoft.azure.secretstore", "1.1.0")]})
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    assert proof(report, 1)["passed"] is True
    assert proof(report, 3)["passed"] is True
    reasons = proof(report, 2)["reasons"]
    assert any(reason.startswith("Stale membership") for reason in reasons)
    assert report["observations"]["membership"]["staleMembers"] == [AIO_EXT.replace(SUB, "<subscription>")]
    assert report["wouldMapTo"] is None


def test_cluster_extension_that_the_custom_location_does_not_list_fails(tmp_path: Path) -> None:
    routes = world()
    routes[(CL, None)] = ok(custom_location([SSC_EXT]))
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    assert proof(report, 2)["reasons"] == [
        "The cluster returns an AIO extension, but the custom location does not list it."
    ]
    assert report["observations"]["membership"]["aioMembers"] == []


# Paging and limits ------------------------------------------------------------------


def test_paging_follows_valid_next_links(tmp_path: Path) -> None:
    ext_link = next_link(EXT_PATH.replace("/resourceGroups/", "/resourcegroups/"), "e+2/==")
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [extension(SSC_EXT, "microsoft.azure.secretstore", "1.1.0")], "nextLink": ext_link})
    routes[(EXT_PATH, "e+2/==")] = ok({"value": [extension(AIO_EXT, "Microsoft.IoTOperations")], "nextLink": None})
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 0, report["proofPoints"]
    assert fake.urls() == [INSTANCE, CL, CLUSTER, EXT_PATH, EXT_PATH, *EVIDENCE]
    assert fake.calls[4]["params"] == [("api-version", "2023-05-01"), ("$skiptoken", "e+2/==")]
    # The nextLink query travels as ARM wrote it, behind the pinned path.
    assert fake.calls[4]["stdin"] == EXT_PATH + "?" + ext_link.split("?", 1)[1]
    assert report["observations"]["extensionListPaging"] == {
        "pages": 2,
        "pageSizes": [1, 1],
        "nextLinkStates": ["present", "null"],
        "continuationKeys": [["api-version", "$skiptoken"]],
    }


def test_page_cap_fails_after_four_pages(tmp_path: Path) -> None:
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [extension(AIO_EXT, "microsoft.iotoperations")], "nextLink": next_link(EXT_PATH, "p2")})
    for page in (2, 3, 4):
        routes[(EXT_PATH, f"p{page}")] = ok({"value": [], "nextLink": next_link(EXT_PATH, f"p{page + 1}")})
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert fake.urls().count(EXT_PATH) == 4
    assert "needs more than 4 pages" in proof(report, 2)["reasons"][0]


def test_entry_cap_fails_above_64_entries(tmp_path: Path) -> None:
    others = [extension(f"{EXT_PATH}/other-{n}", "microsoft.other") for n in range(64)]
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [extension(AIO_EXT, "microsoft.iotoperations"), *others]})
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    assert "more than 64 entries" in proof(report, 2)["reasons"][0]


def test_listing_byte_cap_counts_every_page(tmp_path: Path) -> None:
    first = 1536 * 1024
    routes = world()
    routes[(EXT_PATH, None)] = sized(
        {"value": [extension(AIO_EXT, "microsoft.iotoperations")], "nextLink": next_link(EXT_PATH, "p2")}, first
    )
    routes[(EXT_PATH, "p2")] = sized({"value": []}, 1024 * 1024)
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert fake.calls[4]["cap"] == probe.LIST_MAX_BYTES - first
    second = next(record for record in report["requests"] if record["step"] == "listExtensions" and record["page"] == 2)
    assert second["outcome"] == "responseLimit"
    assert "2 MiB listing limit" in second["reason"]
    assert report["steps"]["listExtensions"]["status"] == "incomplete"


@pytest.mark.parametrize(
    ("link", "error"),
    [
        (next_link(EXT_PATH, "p2", host="https://evil.example.com"), "nextLink host evil.example.com is not management.azure.com"),
        (next_link(EXT_PATH, "p2").replace("api-version=2023-05-01", "api-version=2024-03-01"), "does not keep api-version 2023-05-01"),
        (next_link(EXT_PATH, "p2").replace("/extensions?", "/configurations?"), "changes the collection path"),
        ("", "nextLink is not a nonempty string"),
    ],
    ids=["host", "api-version", "path", "empty"],
)
def test_invalid_next_link_fails_without_following_it(tmp_path: Path, link: str, error: str) -> None:
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [extension(AIO_EXT, "microsoft.iotoperations")], "nextLink": link})
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert fake.urls().count(EXT_PATH) == 1
    record = next(item for item in report["requests"] if item["step"] == "listExtensions")
    assert error in record["continuationError"]
    assert record["nextLinkState"] == ("present" if link else "invalid")
    assert fake.urls() == CHAIN


def test_listing_time_budget_bounds_later_pages(tmp_path: Path) -> None:
    aio = extension(AIO_EXT, "microsoft.iotoperations")
    routes = world()
    routes[(EXT_PATH, None)] = ok({"value": [aio], "nextLink": next_link(EXT_PATH, "p2")}, seconds=35)
    routes[(EXT_PATH, "p2")] = ok({"value": [], "nextLink": next_link(EXT_PATH, "p3")}, seconds=35)
    routes[(EXT_PATH, "p3")] = ok({"value": [], "nextLink": next_link(EXT_PATH, "p4")}, seconds=35)
    routes[(EXT_PATH, "p4")] = ok({"value": []}, seconds=19)
    fake = FakeAz(routes)
    code, report, _ = run(tmp_path, fake)

    assert code == 1
    assert fake.calls[6]["timeout"] == pytest.approx(15.0)
    fourth = next(record for record in report["requests"] if record["step"] == "listExtensions" and record["page"] == 4)
    assert fourth["outcome"] == "timeout"
    assert "120 second listing limit" in fourth["reason"]


# Failures from az -------------------------------------------------------------------


DENIED = (
    'ERROR: Forbidden({"error":{"code":"AuthorizationFailed","message":"The client \''
    + EMAIL
    + "' with object id '"
    + OBJECT_ID
    + "' does not have authorization to perform action "
    "'Microsoft.KubernetesConfiguration/extensions/read' over scope '/subscriptions/"
    + SUB
    + "/resourceGroups/rg-probe' or the scope is invalid. If access was recently granted, "
    'please refresh your credentials."}})\n'
)


def test_denied_extension_list_records_the_action_and_continues(tmp_path: Path) -> None:
    routes = world()
    routes[(EXT_PATH, None)] = fail(DENIED)
    fake = FakeAz(routes)
    code, report, text = run(tmp_path, fake)

    assert code == 1
    record = next(item for item in report["requests"] if item["step"] == "listExtensions")
    assert record["outcome"] == "AuthorizationFailed"
    assert record["httpStatus"] == 403
    assert record["deniedAction"] == "Microsoft.KubernetesConfiguration/extensions/read"
    assert record["deniedScope"] == "/subscriptions/<subscription>/resourceGroups/rg-probe"
    permission = next(item for item in report["permissions"] if item["step"] == "listExtensions")
    assert permission["deniedActionMatchesExpected"] is True
    assert any("denied action Microsoft.KubernetesConfiguration" in reason for reason in proof(report, 3)["reasons"])
    assert fake.urls() == CHAIN
    for secret in (SUB, EMAIL, OBJECT_ID):
        assert secret not in text


def test_not_logged_in_is_classified() -> None:
    info = probe.parse_cli_error(b"ERROR: Please run 'az login' to setup account.\n", SUB)

    assert info["outcome"] == "notLoggedIn"


def test_timeout_is_a_failed_read(tmp_path: Path) -> None:
    routes = world()
    routes[(CLUSTER, None)] = hang()
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    cluster = next(record for record in report["requests"] if record["step"] == "getCluster")
    assert cluster["outcome"] == "timeout"
    assert "60 second request limit" in cluster["reason"]
    assert report["steps"]["listExtensions"]["status"] == "complete"
    assert any("host cluster read failed" in reason for reason in proof(report, 2)["reasons"])


# Evidence for the az rest path ------------------------------------------------------


def test_absence_signals_keep_the_exact_stderr_and_exit_codes(tmp_path: Path) -> None:
    code, report, _ = run(tmp_path, FakeAz(world()))

    assert code == 0, report["proofPoints"]
    signals = report["observations"]["absenceSignals"]
    group = signals["outOfScopeGroup"]
    assert (group["outcome"], group["httpStatus"], group["exitCode"]) == ("AuthorizationFailed", 403, 1)
    assert group["stderr"] == probe.scrub_identities(GROUP_DENIED.strip(), SUB)
    cluster = signals["missingCluster"]
    assert (cluster["outcome"], cluster["httpStatus"], cluster["exitCode"]) == ("ResourceNotFound", 404, 1)
    assert cluster["stderr"] == CLUSTER_MISSING.strip()
    listing = signals["missingClusterExtensionList"]
    assert (listing["outcome"], listing["httpStatus"]) == ("ParentResourceNotFound", 404)
    assert signals["missingParentDistinguishable"] is True
    assert proof(report, 3)["passed"] is True
    assert {report["steps"][step]["status"] for step in ("getAbsentGroup", "getAbsentCluster")} == {"failed"}


def test_a_missing_parent_that_lists_as_empty_is_not_distinguishable(tmp_path: Path) -> None:
    routes = world()
    routes[(ABSENT_EXT, None)] = ok({"value": []})
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 0
    listing = report["observations"]["absenceSignals"]["missingClusterExtensionList"]
    assert (listing["outcome"], listing["exitCode"], listing["entries"], listing["nextLinkState"]) == (
        "success", 0, 0, "absent",
    )
    assert report["observations"]["absenceSignals"]["missingParentDistinguishable"] is False


def test_empty_az_output_fails_the_read(tmp_path: Path) -> None:
    routes = world()
    routes[(CL, None)] = lambda timeout, cap, fake: probe.RunResult(0, b"  \n", b"")
    code, report, _ = run(tmp_path, FakeAz(routes))

    assert code == 1
    record = next(item for item in report["requests"] if item["step"] == "getCustomLocation")
    assert (record["outcome"], record["exitCode"]) == ("emptyOutput", 0)


def test_disabled_certificate_verification_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(probe.VERIFY_DISABLED_VARIABLE, "1")
    fake = FakeAz(world())

    assert probe.main(arguments(tmp_path), runner=fake) == 2
    assert fake.calls == [] and fake.version_calls == 0
    assert not (tmp_path / "report.json").exists()


# HTTP transport ---------------------------------------------------------------------


class FakeCli:
    """Answers only `az version`, `az cloud show` and `az account get-access-token` with fixed values."""

    def __init__(self, cloud: str = ARM + "/\n", token_stderr: str | None = None, token: str = TOKEN) -> None:
        self.cloud, self.token_stderr, self.token = cloud, token_stderr, token
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float, cap: int, stdin: bytes | None = None) -> Any:
        assert stdin is None
        assert timeout == probe.CLI_TIMEOUT_SECONDS
        if argv[1:] == probe.VERSION_ARGS:
            return probe.RunResult(0, json.dumps(AZ_VERSION).encode("utf-8"), b"")
        self.calls.append(argv[1:])
        if argv[1:] == probe.CLOUD_SHOW_ARGS:
            return probe.RunResult(0, self.cloud.encode("utf-8"), b"")
        if argv[1:] == probe.token_args(SUB):
            if self.token_stderr is not None:
                return probe.RunResult(1, b"", self.token_stderr.encode("utf-8"))
            return probe.RunResult(0, (self.token + "\n").encode("utf-8"), b"")
        raise AssertionError(f"unexpected az command {argv[1:3]}")


class FakeHttps(urllib.request.HTTPSHandler):
    """A closed HTTPS handler in the real opener chain. It answers by path and counts requests."""

    def __init__(self, routes: dict[tuple, tuple[int, dict[str, str], bytes]]) -> None:
        super().__init__()
        self.routes = {}
        for key, response in routes.items():
            api = key[2] if len(key) > 2 else None
            self.routes[(probe.fold(key[0]), key[1], api)] = response
        self.requests: list[dict[str, Any]] = []

    def https_open(self, req: urllib.request.Request) -> Any:
        parts = urlsplit(req.full_url)
        params = parse_qsl(parts.query, keep_blank_values=True)
        path = unquote(parts.path)
        self.requests.append({
            "host": parts.hostname,
            "path": path,
            "params": params,
            "authorization": req.get_header("Authorization"),
            "acceptEncoding": req.get_header("Accept-encoding"),
        })
        token = next((value for key, value in params if probe.fold(key) == "$skiptoken"), None)
        api = next((value for key, value in params if key == "api-version"), None)
        status, headers, body = (
            self.routes.get((probe.fold(path), token, api))
            or self.routes.get((probe.fold(path), token, None))
            or (599, {}, b"")
        )
        message = http.client.HTTPMessage()
        message["Content-Type"] = "application/json"
        for name, value in headers.items():
            message[name] = value
        response = urllib.response.addinfourl(io.BytesIO(body), message, req.full_url, status)
        response.msg = http.client.responses.get(status, "Unknown")
        return response


def _error_body(stderr: str) -> bytes:
    return stderr[stderr.index("(") + 1:stderr.rindex(")")].encode("utf-8")


def http_world(aio_version: str = "1.4.112") -> dict[tuple, tuple[int, dict[str, str], bytes]]:
    routes = {key: (200, {}, json.dumps(body).encode("utf-8")) for key, body in bodies(aio_version).items()}
    routes[(ABSENT_GROUP, None)] = (403, {}, _error_body(GROUP_DENIED))
    routes[(ABSENT_CLUSTER, None)] = (404, {}, _error_body(CLUSTER_MISSING))
    routes[(ABSENT_EXT, None)] = (404, {}, _error_body(PARENT_MISSING))
    return routes


def run_http(tmp_path: Path, routes: dict, cli: FakeCli | None = None, *extra: str) -> tuple[int, dict, str, FakeHttps]:
    handler = FakeHttps(routes)
    code = probe.main(
        arguments(tmp_path, "--transport", "http", *extra), runner=cli or FakeCli(), clock=Clock(), https_handler=handler,
    )
    text = (tmp_path / "report.json").read_text(encoding="utf-8")
    return code, json.loads(text), text, handler


def test_http_transport_passes_and_checks_encoding(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli = FakeCli()
    code, report, text, handler = run_http(tmp_path, http_world(), cli)
    printed = capsys.readouterr()

    assert code == 0, report["proofPoints"]
    assert [item["status"] for item in report["proofPoints"]] == ["pass"] * 4
    assert [request["path"] for request in handler.requests] == CHAIN
    assert all(request["host"] == "management.azure.com" for request in handler.requests)
    assert all(request["authorization"] == "Bearer " + TOKEN for request in handler.requests)
    assert all(request["acceptEncoding"] == "identity" for request in handler.requests)
    assert [record["httpStatus"] for record in report["requests"]] == [200] * 5 + [403, 404, 404]
    assert report["observations"]["absenceSignals"]["missingParentDistinguishable"] is True
    assert [call[:2] for call in cli.calls] == [["cloud", "show"], ["account", "get-access-token"]]
    assert [call["outcome"] for call in report["cliCalls"]] == ["success", "success"]
    for output in (text, printed.out, printed.err):
        assert TOKEN not in output
        assert SUB not in output


def test_http_transport_refuses_a_compressed_response(tmp_path: Path) -> None:
    routes = http_world()
    status, _, body = routes[(CL, None)]
    routes[(CL, None)] = (status, {"Content-Encoding": "gzip"}, body)
    code, report, _, _ = run_http(tmp_path, routes)

    assert code == 1
    record = next(item for item in report["requests"] if item["step"] == "getCustomLocation")
    assert record["outcome"] == "unexpectedContentEncoding"
    assert proof(report, 4)["reasons"] == ["getCustomLocation page 1 returned Content-Encoding gzip."]


def test_http_transport_never_follows_a_redirect(tmp_path: Path) -> None:
    routes = http_world()
    routes[(INSTANCE, None)] = (302, {"Location": "https://evil.example.com/steal"}, b"")
    code, report, _, handler = run_http(tmp_path, routes)

    assert code == 1
    assert report["requests"][0]["outcome"] == "redirectRefused"
    assert report["requests"][0]["httpStatus"] == 302
    assert [request["path"] for request in handler.requests] == [INSTANCE, *EVIDENCE]
    assert all(request["host"] == "management.azure.com" for request in handler.requests)


@pytest.mark.parametrize(("status", "outcome"), [(202, "unexpectedStatus"), (403, "AuthorizationFailed")])
def test_http_transport_accepts_only_200(tmp_path: Path, status: int, outcome: str) -> None:
    routes = http_world()
    body = DENIED[len("ERROR: Forbidden("):-2].encode("utf-8") if status == 403 else b"{}"
    routes[(CLUSTER, None)] = (status, {}, body)
    code, report, text, _ = run_http(tmp_path, routes)

    assert code == 1
    record = next(item for item in report["requests"] if item["step"] == "getCluster")
    assert record["outcome"] == outcome
    assert record["httpStatus"] == status
    if status == 403:
        assert record["deniedAction"] == "Microsoft.KubernetesConfiguration/extensions/read"
        assert EMAIL not in text and OBJECT_ID not in text


def test_http_transport_checks_the_cloud_before_taking_a_token(tmp_path: Path) -> None:
    cli = FakeCli(cloud="https://management.usgovcloudapi.net/\n")
    code, report, _, handler = run_http(tmp_path, http_world(), cli)

    assert code == 1
    assert [call[:2] for call in cli.calls] == [["cloud", "show"]]
    assert handler.requests == []
    assert report["cliCalls"][0]["outcome"] == "armEndpointMismatch"
    assert report["steps"]["getInstanceJuly"]["status"] == "skipped"
    assert proof(report, 4)["status"] == "fail"


def test_http_transport_reports_a_missing_sign_in(tmp_path: Path) -> None:
    cli = FakeCli(token_stderr="ERROR: Please run 'az login' to setup account.\n")
    code, report, _, handler = run_http(tmp_path, http_world(), cli)

    assert code == 1
    assert handler.requests == []
    assert report["cliCalls"][1]["outcome"] == "notLoggedIn"
    assert "az account get-access-token failed: notLoggedIn" in proof(report, 1)["reasons"][0]


@pytest.mark.parametrize("token", ["tooShort19charsabcd", "a" * 30 + " " + "b" * 30, '{"accessToken": "' + TOKEN + '"}'])
def test_http_transport_refuses_an_unusable_token(tmp_path: Path, token: str) -> None:
    code, report, text, handler = run_http(tmp_path, http_world(), FakeCli(token=token))

    assert code == 1
    assert handler.requests == []
    assert report["cliCalls"][1]["outcome"] == "tokenUnusable"
    assert token not in text


PRINCIPAL = "svc-reader-prod"
ISSUER = "https://oidc.issuer.example/tenant-0042/v2.0"
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJyZXBvOmRpZ2ltYXVuIn0.c2lnbmF0dXJlLXZhbHVl"
OTHER_SUB = "22222222-3333-4444-5555-666666666666"


def test_public_report_publishes_only_allowlisted_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    other = CL.replace(SUB, OTHER_SUB)
    leaky = arm_error(
        "AuthorizationFailed",
        f"The client '{PRINCIPAL}' with issuer '{ISSUER}' and assertion '{JWT}' cannot read '{other}'.",
        "Forbidden",
    )
    routes = world()
    routes[(INSTANCE, None)] = ok(instance_body(location=other))
    routes[(ABSENT_GROUP, None)] = fail(leaky)
    code, report, text = run(tmp_path, FakeAz(routes), "--public-report")
    printed = capsys.readouterr().err

    assert code == 1
    assert report["publicReport"] is True
    july = report["observations"]["instanceReads"]["july"]
    assert (july["outcome"], july["version"], july["customLocationValid"]) == ("success", "1.4.112", False)
    group = report["observations"]["absenceSignals"]["outOfScopeGroup"]
    assert (group["outcome"], group["httpStatus"], group["exitCode"]) == ("AuthorizationFailed", 403, 1)
    assert [item["status"] for item in report["proofPoints"]] == ["fail", "fail", "fail", "notObserved"]
    assert report["azRestUrlFromStdin"] == "works"
    for value in (SUB, OTHER_SUB, RG, "aio-one", "cl-one", PRINCIPAL, ISSUER, "oidc.issuer.example", JWT,
                  "installed-state-probe-absent", "cannot read"):
        assert value not in text
        assert value not in printed


# fail() capture -------------------------------------------------------------------------


CAPTURE_ID = "41544427301-1-2609-disabled-Stable-deploy"
Reply = Callable[[dict[str, str]], Any]


class FakeDeployments:
    """Answers the fail() capture's `az deployment` commands from a script per command and template, and
    records each call with the template, parameters and ledger it saw at submission."""

    def __init__(self, script: dict[tuple[str, str], list[Reply]], ledger: Path | None = None) -> None:
        self.script = {key: list(value) for key, value in script.items()}
        self.ledger = ledger
        self.messages: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, args: list[str], timeout: float, at: float) -> Any:
        verb = "operations" if args[1] == "operation" else args[2]
        name = args[args.index("--name") + 1]
        variant = name.rsplit("-", 1)[1]
        call = {"verb": verb, "variant": variant, "name": name, "args": args, "timeout": timeout, "at": at}
        if verb == "create":
            call["template"] = json.loads(Path(args[args.index("--template-file") + 1]).read_text(encoding="utf-8"))
            call["parameters"] = json.loads(Path(args[args.index("--parameters") + 1][1:]).read_text(encoding="utf-8"))
            self.messages[variant] = call["parameters"]["parameters"]["message"]["value"]
            if self.ledger is not None:
                call["ledger"] = self.ledger.read_text(encoding="utf-8")
        self.calls.append(call)
        replies = self.script[(verb, variant)]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        return reply({"name": name, "message": self.messages.get(variant, "")})

    def verbs(self, variant: str) -> list[str]:
        return [call["verb"] for call in self.calls if call["variant"] == variant]


def _fill(text: str, context: dict[str, str]) -> str:
    return text.replace("NAME", context["name"]).replace("MESSAGE", context["message"])


def az_ok(body: Any = None) -> Reply:
    def reply(context: dict[str, str]) -> Any:
        if body is None:
            return probe.RunResult(0, b"", b"")
        document = body if isinstance(body, str) else json.dumps(body(context) if callable(body) else body)
        return probe.RunResult(0, _fill(document, context).encode("utf-8"), b"")

    return reply


def az_error(stderr: str) -> Reply:
    return lambda context: probe.RunResult(1, b"", _fill(stderr, context).encode("utf-8"))


NOT_FOUND = az_error(
    "ERROR: (DeploymentNotFound) Deployment 'NAME' could not be found.\n"
    "Code: DeploymentNotFound\nMessage: Deployment 'NAME' could not be found.\n"
)
VALIDATION_REFUSAL = (
    "ERROR: (InvalidTemplate) Deployment template validation failed: 'The template output 'status' is not valid: "
    "MESSAGE.'.\nCode: InvalidTemplate\n"
    "Message: Deployment template validation failed: 'The template output 'status' is not valid: MESSAGE.'.\n"
    'Additional Information:Type: TemplateViolation\nInfo: {\n    "lineNumber": 0,\n    "path": ""\n}\n'
)
INNER_ERRORS = (
    'ERROR: {"code": "InvalidTemplateDeployment", "message": "The template deployment \'NAME\' is not valid. '
    f'The tracking id is \'{OBJECT_ID}\'."}}\n\nInner Errors: \n'
    '{"code": "PreflightValidationCheckFailed", "message": "Preflight validation failed.", '
    '"details": [{"code": "InvalidTemplate", "message": "Refused."}]}\n'
)
DENIED_CREATE = (
    "ERROR: (AuthorizationFailed) The client does not have authorization to perform action "
    "'Microsoft.Resources/deployments/write'.\nCode: AuthorizationFailed\n"
)
OUTPUT_FAILURE = {
    "code": "DeploymentOutputEvaluationFailed",
    "message": "Unable to evaluate template outputs: 'status'.",
    "details": [
        {
            "code": "DeploymentOutputEvaluationFailed",
            "target": "status",
            "message": f"The template output 'status' is not valid: MESSAGE. Deployment 'NAME' in "
            f"resource group '{RG}' read '{INSTANCE}'. Tracking id '{OBJECT_ID}'.",
        }
    ],
}
OTHER_FAILURE = {
    "code": "DeploymentFailed",
    "message": "At least one resource deployment operation failed.",
    "details": [{"code": "QuotaExceeded", "message": "Operation could not be completed as it results in exceeding quota."}],
}


def deployment(state: str, error: dict[str, Any] | None = None) -> Reply:
    def body(context: dict[str, str]) -> dict[str, Any]:
        properties: dict[str, Any] = {"provisioningState": state}
        if error is not None:
            properties["error"] = json.loads(_fill(json.dumps(error), context))
        name = context["name"]
        return {"id": f"{BASE}/providers/Microsoft.Resources/deployments/{name}", "name": name, "properties": properties}

    return az_ok(body)


def proved_script() -> dict[tuple[str, str], list[Reply]]:
    return {
        ("create", "parameters"): [az_error(VALIDATION_REFUSAL)],
        ("show", "parameters"): [NOT_FOUND],
        ("create", "existing"): [az_ok()],
        ("show", "existing"): [
            deployment("Running"),
            deployment("Failed", OUTPUT_FAILURE),
            deployment("Failed", OUTPUT_FAILURE),
            NOT_FOUND,
        ],
        ("operations", "existing"): [az_ok([])],
        ("delete", "existing"): [az_ok()],
    }


@pytest.mark.parametrize(
    ("stderr", "leading", "lines", "nested"),
    [
        (VALIDATION_REFUSAL, "InvalidTemplate", ["InvalidTemplate"], []),
        ("WARNING: A warning first.\n" + VALIDATION_REFUSAL, "InvalidTemplate", ["InvalidTemplate"], []),
        (INNER_ERRORS, None, [], ["InvalidTemplateDeployment", "PreflightValidationCheckFailed", "InvalidTemplate"]),
    ],
    ids=["code-lines", "after-warning", "inner-errors"],
)
def test_cli_error_codes_read_both_azure_cli_formats(stderr: str, leading: str | None, lines: list, nested: list) -> None:
    assert probe.cli_error_codes(stderr) == {"leadingCode": leading, "codeLines": lines, "jsonCodes": nested}


def test_fail_capture_proves_each_phase_from_its_marker_and_removes_the_records(tmp_path: Path) -> None:
    ledger = tmp_path / "private" / "ledger.jsonl"
    deployments = FakeDeployments(proved_script(), ledger)
    fake = FakeAz(world(), deployments=deployments)
    code, report, text = run(
        tmp_path, fake, "--capture-fail", "--fail-capture-id", CAPTURE_ID, "--fail-ledger", str(ledger),
        "--public-report",
    )

    assert code == 0
    capture = report["failCapture"]
    assert capture["captureResult"] == "proved"
    variants = {item["variant"]: item for item in capture["variants"]}
    refused = variants["parameters"]
    assert (refused["captureResult"], refused["phase"], refused["markerLocations"]) == (
        "proved", "validation", ["submit.stderr"],
    )
    assert (refused["submit"]["outcome"], refused["submit"]["leadingCode"]) == ("InvalidTemplate", "InvalidTemplate")
    assert refused["cleanup"] == {
        "recordFound": False, "deleted": False, "recordAbsent": True, "pending": False, "deleteOutcome": None,
    }
    assert deployments.verbs("parameters") == ["create", "show"]
    failed = variants["existing"]
    assert (failed["captureResult"], failed["phase"]) == ("proved", "deployment")
    assert failed["markerLocations"] == ["deployment.error.details[0]"]
    assert failed["deployment"] == {
        "provisioningState": "Failed", "polls": 2, "errorCodes": ["DeploymentOutputEvaluationFailed"] * 2,
    }
    assert failed["operations"]["count"] == 0
    assert (failed["cleanup"]["recordFound"], failed["cleanup"]["deleted"], failed["cleanup"]["recordAbsent"]) == (
        True, True, True,
    )
    assert deployments.verbs("existing") == ["create", "show", "show", "operations", "show", "delete", "show"]
    creates = [call for call in deployments.calls if call["verb"] == "create"]
    names = [f"isp-{CAPTURE_ID}-parameters", f"isp-{CAPTURE_ID}-existing"]
    assert [call["name"] for call in creates] == names
    # Each name is in the ledger before its submission.
    assert [call["ledger"].splitlines()[-1] for call in creates] == [
        json.dumps({"name": name, "state": "submitted"}) for name in names
    ]
    assert [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()] == [
        {"name": names[0], "state": "submitted"}, {"name": names[0], "state": "absent"},
        {"name": names[1], "state": "submitted"}, {"name": names[1], "state": "absent"},
    ]
    markers = [re.search(r"isp-refusal-[0-9a-f]{16}", call["parameters"]["parameters"]["message"]["value"]) for call in creates]
    assert all(markers) and markers[0].group() != markers[1].group()
    for call in creates:
        args = call["args"]
        assert args[:8] == [
            "deployment", "group", "create", "--subscription", SUB, "--resource-group", RG, "--template-file",
        ]
        assert args[9:] == [
            "--name", call["name"], "--output", "json", "--parameters", args[14], "--no-wait", "--no-prompt",
        ]
        assert args[14].startswith("@")
        assert call["template"] == probe.FAIL_TEMPLATES[call["variant"]]
        assert call["template"]["resources"] == []
    assert creates[1]["parameters"]["parameters"]["instanceName"] == {"value": "aio-one"}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["private", "report.json"]
    for value in (SUB, RG, "aio-one", OBJECT_ID, CAPTURE_ID, "isp-refusal", "MESSAGE", "is not valid"):
        assert value not in text


def test_unrelated_failures_never_count_as_fail_evidence(tmp_path: Path) -> None:
    script = {
        ("create", "parameters"): [az_error(DENIED_CREATE)],
        ("show", "parameters"): [NOT_FOUND],
        ("create", "existing"): [az_ok()],
        ("show", "existing"): [deployment("Failed", OTHER_FAILURE), deployment("Failed", OTHER_FAILURE), NOT_FOUND],
        ("operations", "existing"): [az_ok([])],
        ("delete", "existing"): [az_ok()],
    }
    code, report, _ = run(tmp_path, FakeAz(world(), deployments=FakeDeployments(script)), "--capture-fail")

    assert code == 0
    capture = report["failCapture"]
    assert capture["captureResult"] == "inconclusive"
    variants = {item["variant"]: item for item in capture["variants"]}
    assert [
        (variants[name]["captureResult"], variants[name]["phase"], variants[name]["inconclusiveCode"])
        for name in ("parameters", "existing")
    ] == [("inconclusive", None, "AuthorizationFailed"), ("inconclusive", None, "DeploymentFailed")]
    assert variants["existing"]["markerLocations"] == []


def test_fail_capture_reports_a_record_it_could_not_delete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    denied_delete = az_error(
        "ERROR: (AuthorizationFailed) The client does not have authorization to perform action "
        "'Microsoft.Resources/deployments/delete'.\nCode: AuthorizationFailed\n"
    )
    script: dict[tuple[str, str], list[Reply]] = {}
    for variant in probe.FAIL_TEMPLATES:
        script[("create", variant)] = [az_ok()]
        script[("show", variant)] = [deployment("Failed", OUTPUT_FAILURE)]
        script[("operations", variant)] = [az_ok([])]
        script[("delete", variant)] = [denied_delete]
    ledger = tmp_path / "ledger.jsonl"
    code, report, _ = run(
        tmp_path, FakeAz(world(), deployments=FakeDeployments(script)), "--capture-fail", "--fail-ledger", str(ledger),
    )

    assert code == 0
    for item in report["failCapture"]["variants"]:
        cleanup = item["cleanup"]
        assert (cleanup["recordFound"], cleanup["deleted"], cleanup["recordAbsent"]) == (True, False, False)
        assert cleanup["delete"]["outcome"] == "AuthorizationFailed"
        assert cleanup["showAfterDelete"]["outcome"] == "success"
    # Unconfirmed names stay in the ledger as submitted, for the cleanup that follows the probe.
    states = [json.loads(line)["state"] for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert states == ["submitted", "submitted"]
    assert "absent after cleanup False" in capsys.readouterr().err


def test_an_interrupted_fail_capture_still_removes_its_record(tmp_path: Path) -> None:
    script = {
        ("create", "parameters"): [az_ok()],
        ("show", "parameters"): [deployment("Running"), deployment("Running"), NOT_FOUND],
        ("delete", "parameters"): [az_ok()],
    }
    deployments = FakeDeployments(script)
    fake = FakeAz(world(), deployments=deployments)

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    code = probe.main(
        arguments(tmp_path, "--capture-fail"), runner=fake, clock=fake.clock, sleep=interrupt, scratch_dir=tmp_path
    )
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))

    assert code == 130
    assert report["cancelled"] is True
    variant, skipped = report["failCapture"]["variants"]
    assert (variant["captureResult"], variant["inconclusiveCode"], variant["cleanup"]["deleted"]) == (
        "inconclusive", "cancelled", True,
    )
    assert (skipped["variant"], skipped["captureResult"], skipped["reason"]) == ("existing", "notRun", "cancelled")
    assert deployments.verbs("parameters") == ["create", "show", "show", "delete", "show"]
    assert deployments.verbs("existing") == []


def _interrupt(context: dict[str, str]) -> Any:
    raise KeyboardInterrupt


def test_the_capture_is_proved_only_when_both_templates_prove_fail(tmp_path: Path) -> None:
    script = {
        ("create", "parameters"): [az_ok()],
        ("show", "parameters"): [deployment("Failed", OUTPUT_FAILURE), deployment("Failed", OUTPUT_FAILURE), NOT_FOUND],
        ("operations", "parameters"): [_interrupt],
        ("delete", "parameters"): [az_ok()],
    }
    deployments = FakeDeployments(script)
    fake = FakeAz(world(), deployments=deployments)
    code = probe.main(
        arguments(tmp_path, "--capture-fail"), runner=fake, clock=fake.clock, sleep=fake.sleep, scratch_dir=tmp_path
    )
    capture = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["failCapture"]

    assert code == 130
    proved, skipped = capture["variants"]
    assert (proved["captureResult"], proved["phase"]) == ("proved", "deployment")
    assert (skipped["variant"], skipped["captureResult"]) == ("existing", "notRun")
    assert capture["captureResult"] == "inconclusive"
    assert deployments.verbs("existing") == []


def _timed_out(context: dict[str, str]) -> Any:
    return probe.RunResult(None, b"", b"", timed_out=True)


def test_an_ambiguous_submission_stays_pending_after_one_missing_read(tmp_path: Path) -> None:
    script = {
        ("create", "parameters"): [_timed_out],
        ("show", "parameters"): [NOT_FOUND],
        ("create", "existing"): [az_ok()],
        ("show", "existing"): [NOT_FOUND],
    }
    ledger = tmp_path / "ledger.jsonl"
    code, report, _ = run(
        tmp_path, FakeAz(world(), deployments=FakeDeployments(script)), "--capture-fail", "--fail-ledger", str(ledger),
    )

    assert code == 0
    variants = {item["variant"]: item for item in report["failCapture"]["variants"]}
    for name, code_seen in (("parameters", "timeout"), ("existing", "noRefusal")):
        cleanup = variants[name]["cleanup"]
        assert (cleanup["recordFound"], cleanup["recordAbsent"], cleanup["pending"]) == (False, False, True), name
        assert (variants[name]["captureResult"], variants[name]["inconclusiveCode"]) == ("inconclusive", code_seen)
    # Neither name is confirmed gone, so the cleanup that follows the probe checks both again.
    states = [json.loads(line)["state"] for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert states == ["submitted", "submitted"]


@pytest.mark.parametrize("capture_id", ["-leading-hyphen", "has space", "x" * 50, "semi;colon", "slash/name"])
def test_a_capture_id_that_cannot_name_a_deployment_is_refused(tmp_path: Path, capture_id: str) -> None:
    fake = FakeAz(world())

    assert probe.main(arguments(tmp_path, "--capture-fail", f"--fail-capture-id={capture_id}"), runner=fake) == 2
    assert fake.calls == [] and fake.version_calls == 0
    assert len(probe.fail_deployment_name("x" * 49, "parameters")) == 64


def test_max_seconds_bounds_every_call_and_skips_templates_that_no_longer_fit(tmp_path: Path) -> None:
    routes = {key: ok(body, seconds=10) for key, body in bodies().items()}
    routes[(ABSENT_GROUP, None)] = fail(GROUP_DENIED)
    routes[(ABSENT_CLUSTER, None)] = fail(CLUSTER_MISSING)
    routes[(ABSENT_EXT, None)] = fail(PARENT_MISSING)
    deployments = FakeDeployments({})
    fake = FakeAz(routes, deployments=deployments)
    started = fake.clock.now
    code, report, _ = run(tmp_path, fake, "--capture-fail", "--max-seconds", "100")

    assert code == 0, report["proofPoints"]
    assert all(call["timeout"] <= started + 100 - call["at"] for call in fake.calls)
    assert [call["timeout"] for call in fake.calls] == [60, 60, 60, 60, 60, 50, 50, 50]
    assert deployments.calls == []
    capture = report["failCapture"]
    assert capture["captureResult"] == "notRun"
    assert [(item["captureResult"], item["reason"]) for item in capture["variants"]] == [("notRun", "timeBudget")] * 2


# Run summary ------------------------------------------------------------------------


JUNIT = f"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="4">
<testcase classname="tests.integration.test_aio_install_manifest.TestAioInstall" name="test_no_failures"/>
<testcase classname="tests.integration.test_aio_install_manifest.TestAioInstall" name="test_ids[{RG}-aio-one]">
<failure message="assert '{INSTANCE}' == '{OTHER_SUB}'">{EMAIL} {OBJECT_ID}</failure></testcase>
<testcase classname="tests.integration.test_aio_install_manifest.TestAioInstall" name="test_pods">
<error message="{ISSUER}">{JWT}</error></testcase>
<testcase classname="tests.integration.test_aio_install_manifest.TestAioInstall" name="test_skipped">
<skipped message="{RG}"/></testcase>
</testsuite></testsuites>
"""


def test_run_summary_reports_every_leg_without_identifiers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    for label, extra, script in (("reader", (), {}), ("deploy", ("--capture-fail",), proved_script())):
        work = tmp_path / label
        work.mkdir()
        fake = FakeAz(world(), deployments=FakeDeployments(script))
        assert run(work, fake, "--public-report", *extra)[0] == 0
        (work / "report.json").replace(reports / f"2609-{label}.json")
    junit = tmp_path / "results.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    capsys.readouterr()

    assert probe.main([
        "summarize", "--release", "2609", "--reports", str(reports), "--junit", str(junit),
        "--leg", "reader", "success", "true", "--leg", "deploy", "success", "true",
        "--leg", "deploy-azure-cli-floor", "skipped", "false",
    ]) == 0
    summary = capsys.readouterr().out

    assert summary.splitlines()[0] == "### Installed state probe, AIO 2609"
    assert "E2E tests: 4 run, 1 passed, 1 failed, 1 errors, 1 skipped. JUnit stays on the runner." in summary
    assert "- Failed: `tests.integration.test_aio_install_manifest.TestAioInstall::test_ids`" in summary
    assert "- Failed: `tests.integration.test_aio_install_manifest.TestAioInstall::test_pods`" in summary
    assert "| reader | yes | 2.94.0 | pass | pass | 2609 | works | not requested |" in summary
    assert (
        "| deploy | yes | 2.94.0 | pass | pass | 2609 | works | proved: parameters proved at validation, "
        "existing proved at deployment |"
    ) in summary
    assert "| deploy-azure-cli-floor | no, skipped to keep the teardown reserve | | | | | | |" in summary
    for value in (SUB, OTHER_SUB, RG, "aio-one", EMAIL, OBJECT_ID, ISSUER, JWT, "/subscriptions/"):
        assert value not in summary


def test_run_summary_names_legs_that_never_started(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert probe.main([
        "summarize", "--release", "2610", "--reports", str(tmp_path), "--junit", str(tmp_path / "missing.xml"),
        "--leg", "reader", "", "", "--leg", "deploy", "", "", "--leg", "deploy-azure-cli-floor", "", "",
    ]) == 0
    summary = capsys.readouterr().out

    assert "E2E tests: no JUnit results." in summary
    for label in probe.SUMMARY_LEGS:
        assert f"| {label} | no, the probe did not start | | | | | | |" in summary


# Plan and input checks ----------------------------------------------------------------


@pytest.mark.parametrize("transport", ["az", "http"])
def test_plan_starts_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], transport: str
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("plan mode started a process or a request")

    monkeypatch.setattr(probe, "run_subprocess", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    vault = f"/subscriptions/{SUB}/resourceGroups/rg-vault/providers/Microsoft.KeyVault/vaults/kv-one"
    code = probe.main(arguments(tmp_path, "--plan", "--key-vault-id", vault, "--transport", transport, "--capture-fail"))
    printed = capsys.readouterr().out

    assert code == 0
    assert not (tmp_path / "report.json").exists()
    assert f"1. GET {INSTANCE.replace(SUB, '<subscription>')}?api-version={JULY}" in printed
    for version in ("2021-04-01", JULY, OCTOBER, "2021-08-31-preview", "2024-07-15-preview", "2023-05-01", "2023-07-01"):
        assert version in printed
    assert "8. GET" in printed and "12. GET" in printed and "13. GET" not in printed
    assert "az version --output json --only-show-errors" in printed
    assert "installed-state-probe-absent" in printed
    assert "az deployment group create --subscription <subscription> --resource-group rg-probe" in printed
    assert "az deployment group delete" in printed
    assert SUB not in printed
    if transport == "http":
        assert "az account get-access-token --resource-type arm --subscription <subscription>" in printed
        assert "HTTPS GET https://management.azure.com/subscriptions/<subscription>/" in printed
    else:
        assert "| az rest --method get --url @- --output json --only-show-errors" in printed


@pytest.mark.parametrize(
    "instance",
    [
        ARM + INSTANCE,
        INSTANCE + "?api-version=2026-07-01",
        INSTANCE + "/brokers/default",
        INSTANCE.replace(RG, "rg-other"),
    ],
)
def test_rejects_ids_that_are_not_the_instance(tmp_path: Path, instance: str) -> None:
    fake = FakeAz({})
    code = probe.main(arguments(tmp_path, instance=instance), runner=fake)

    assert code == 2
    assert fake.calls == []


def test_existing_report_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "report.json").write_text("earlier evidence", encoding="utf-8")
    fake = FakeAz(world())

    assert probe.main(arguments(tmp_path), runner=fake) == 2
    assert fake.calls == []
    assert (tmp_path / "report.json").read_text(encoding="utf-8") == "earlier evidence"


# Real subprocess path with a stub az ----------------------------------------------------


STUB = r'''
import json, os, sys, time
args = sys.argv[1:]
def refuse(why):
    sys.stderr.write("ERROR: stub refused " + why + "\n")
    sys.exit(9)
if args == ["version", "--output", "json", "--only-show-errors"]:
    sys.stdout.write(json.dumps({"azure-cli": "2.94.0", "azure-cli-core": "2.94.0", "extensions": {}}))
    sys.exit(0)
if args != ["rest", "--method", "get", "--url", "@-", "--output", "json", "--only-show-errors"]:
    refuse("an unexpected command")
url = sys.stdin.read()
with open(os.environ["INSTALLED_STATE_PROBE_STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"url": url, "pid": os.getpid()}) + "\n")
with open(os.environ["INSTALLED_STATE_PROBE_STUB_SCENARIO"], encoding="utf-8") as handle:
    entry = json.load(handle).get(url.split("?", 1)[0])
if entry is None:
    refuse("an unexpected URL")
time.sleep(entry.get("sleep", 0))
sys.stdout.write(entry.get("stdout", ""))
sys.stderr.write(entry.get("stderr", ""))
sys.exit(entry.get("exit", 0))
'''


def make_stub(work: Path, scenario: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> Path:
    for text in (str(work), sys.executable):
        assert "%" not in text and '"' not in text
    (work / "stub_az.py").write_text(STUB, encoding="utf-8")
    (work / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
    monkeypatch.setenv("INSTALLED_STATE_PROBE_STUB_SCENARIO", str(work / "scenario.json"))
    monkeypatch.setenv("INSTALLED_STATE_PROBE_STUB_LOG", str(work / "calls.log"))
    if os.name == "nt":
        launcher = work / "az.cmd"
        launcher.write_text(f'@echo off\r\n"{sys.executable}" "{work / "stub_az.py"}" %*\r\n', encoding="utf-8")
    else:
        launcher = work / "az"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{work / "stub_az.py"}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return launcher


def stub_calls(work: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (work / "calls.log").read_text(encoding="utf-8").splitlines()]


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def scenario_for_world() -> dict[str, dict[str, Any]]:
    scenario = {path: {"stdout": json.dumps(body)} for (path, _), body in bodies().items()}
    scenario[ABSENT_GROUP] = {"stderr": GROUP_DENIED, "exit": 1}
    scenario[ABSENT_CLUSTER] = {"stderr": CLUSTER_MISSING, "exit": 1}
    scenario[ABSENT_EXT] = {"stderr": PARENT_MISSING, "exit": 1}
    return scenario


def test_stub_az_through_the_real_launcher_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = make_stub(tmp_path, scenario_for_world(), monkeypatch)
    code = probe.main(arguments(tmp_path, "--az", str(launcher)))
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))

    assert code == 0, report["proofPoints"]
    calls = stub_calls(tmp_path)
    assert [call["url"].split("?", 1)[0] for call in calls] == CHAIN
    assert calls[0]["url"] == f"{INSTANCE}?api-version={JULY}"
    assert report["azureCli"]["azure-cli"] == "2.94.0"
    group = report["observations"]["absenceSignals"]["outOfScopeGroup"]
    assert (group["exitCode"], group["stderr"]) == (1, probe.scrub_identities(GROUP_DENIED.strip(), SUB))


def test_stub_az_timeout_stops_the_process_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = scenario_for_world()
    scenario[CL]["sleep"] = 60
    launcher = make_stub(tmp_path, scenario, monkeypatch)
    monkeypatch.setattr(probe, "REQUEST_TIMEOUT_SECONDS", 5.0)
    started = time.monotonic()
    code = probe.main(arguments(tmp_path, "--az", str(launcher)))
    elapsed = time.monotonic() - started
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))

    assert code == 1
    assert report["requests"][1]["outcome"] == "timeout"
    assert elapsed < 30
    pid = stub_calls(tmp_path)[1]["pid"]
    deadline = time.monotonic() + 5
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not alive(pid)
