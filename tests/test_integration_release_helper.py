"""Fast contracts for the AIO release helpers used by integration tests."""

import json
from types import SimpleNamespace

import pytest

from tests.integration.helpers import releases
from tests.integration.helpers.releases import load_aio_release

GROUP_ID = "/subscriptions/sub/resourceGroups/rg"
CUSTOM_LOCATION_ID = f"{GROUP_ID}/providers/Microsoft.ExtendedLocation/customLocations/cl"


class FakeOrchestrator:
    def __init__(self, properties: dict[str, object], **site: object):
        self.site = SimpleNamespace(properties=properties, **site)

    def load_site(self, site_name: str) -> SimpleNamespace:
        return self.site


def test_loads_the_selected_release_key_and_mapping(tmp_path):
    release_dir = tmp_path / "parameters" / "aio-releases"
    release_dir.mkdir(parents=True)
    (release_dir / "2608.yaml").write_text(
        'aioVersion: "1.4.73"\naioReleaseConfiguration: {}\n'
    )

    key, release = load_aio_release(
        FakeOrchestrator({"aioRelease": "2608"}),
        "test-site",
        tmp_path,
    )

    assert key == "2608"
    assert release["aioVersion"] == "1.4.73"


def test_missing_site_release_is_reported(tmp_path):
    with pytest.raises(AssertionError, match="properties.aioRelease"):
        load_aio_release(FakeOrchestrator({}), "test-site", tmp_path)


def test_non_mapping_release_is_rejected(tmp_path):
    release_dir = tmp_path / "parameters" / "aio-releases"
    release_dir.mkdir(parents=True)
    (release_dir / "2608.yaml").write_text("null\n")

    with pytest.raises(AssertionError, match="is not a mapping"):
        load_aio_release(
            FakeOrchestrator({"aioRelease": "2608"}),
            "test-site",
            tmp_path,
        )


def _fake_arm(monkeypatch, responses: list[list[dict]]) -> list[dict]:
    calls = []

    def run(args, **kwargs):
        calls.append({"url": args[args.index("--url") + 1], "redact": kwargs["redact"]})
        return SimpleNamespace(stdout=json.dumps({"value": responses[len(calls) - 1]}))

    monkeypatch.setattr(releases, "run_az", run)
    monkeypatch.setattr(releases.time, "sleep", lambda seconds: None)
    return calls


def _site_orchestrator() -> FakeOrchestrator:
    return FakeOrchestrator({}, subscription="sub", resource_group="rg", parameters={"clusterName": "cluster"})


def _extension(extension_type: str, current_version: str) -> dict:
    return {"properties": {"extensionType": extension_type, "currentVersion": current_version}}


def test_installed_aio_version_waits_for_the_aio_extension_to_report_the_expected_version(monkeypatch):
    store = _extension("microsoft.azure.secretstore", "1.6.1")
    calls = _fake_arm(
        monkeypatch,
        [
            [store, _extension("Microsoft.IoTOperations", "1.4.112")],
            [store, _extension("Microsoft.IoTOperations", "1.5.45")],
        ],
    )

    assert releases.installed_aio_version(_site_orchestrator(), "site", "1.5.45") == "1.5.45"
    cluster_id = f"{GROUP_ID}/providers/Microsoft.Kubernetes/connectedClusters/cluster"
    assert [call["url"] for call in calls] == [
        f"{cluster_id}/providers/Microsoft.KubernetesConfiguration/extensions?api-version=2023-05-01"
    ] * 2
    assert cluster_id in calls[0]["redact"]


def test_installed_aio_version_requires_one_aio_extension(monkeypatch):
    _fake_arm(monkeypatch, [[_extension("microsoft.iotoperations", "1.5.45")] * 2])

    with pytest.raises(AssertionError, match="2 AIO extensions"):
        releases.installed_aio_version(_site_orchestrator(), "site", "1.5.45")


def test_installed_extension_version_reads_the_requested_extension(monkeypatch):
    _fake_arm(
        monkeypatch,
        [[_extension("Microsoft.IoTOperations", "1.5.45"), _extension("Microsoft.Azure.SecretStore", "1.6.1")]],
    )

    assert releases.installed_extension_version(
        _site_orchestrator(), "site", releases.SECRET_STORE_EXTENSION_TYPE, "1.6.1", timeout=0,
    ) == "1.6.1"


def test_installed_extension_version_names_the_missing_extension(monkeypatch):
    _fake_arm(monkeypatch, [[_extension("microsoft.iotoperations", "1.5.45")]])

    with pytest.raises(AssertionError, match="0 Secret Store extensions"):
        releases.installed_extension_version(
            _site_orchestrator(), "site", releases.SECRET_STORE_EXTENSION_TYPE, "1.6.1",
        )


def _paged(monkeypatch, *links):
    """One extension on each page. Each link starts the next page, and calls record the URL of each request."""
    calls = []

    def run(args, *, input=None, **_):
        calls.append(input or args[args.index("--url") + 1])
        page = {"value": [_extension(f"contoso.e{len(calls)}", "1")]}
        if len(calls) <= len(links):
            page["nextLink"] = links[len(calls) - 1]
        return SimpleNamespace(stdout=json.dumps(page))

    monkeypatch.setattr(releases, "run_az", run)
    return calls


EXTENSIONS = f"{GROUP_ID}/providers/Microsoft.Kubernetes/connectedClusters/cluster/providers/Microsoft.KubernetesConfiguration/extensions"


def test_a_listing_follows_every_page_on_the_signed_in_cloud(monkeypatch):
    query = "api-version=2023-05-01&$skiptoken=t%2B1"
    calls = _paged(monkeypatch, f"https://management.azure.com:443{EXTENSIONS.upper()}?{query}", "")
    rows = releases.cluster_extensions(_site_orchestrator(), "site")
    assert [row["properties"]["extensionType"] for row in rows] == ["contoso.e1", "contoso.e2"]
    # The path alone, so Azure CLI sends the request to the endpoint of its own cloud.
    assert calls == [f"{EXTENSIONS}?api-version=2023-05-01", f"{EXTENSIONS.upper()}?{query}"]


@pytest.mark.parametrize("link", [
    "https://management.azure.com/subscriptions/planted?$skiptoken=t", f"http://management.azure.com{EXTENSIONS}?a=b",
    f"{EXTENSIONS}?a=b", 7, "https://[planted",
], ids=["other-path", "http", "relative", "number", "malformed"])
def test_a_listing_refuses_a_link_that_leaves_its_collection(monkeypatch, link):
    calls = _paged(monkeypatch, link)
    with pytest.raises(AssertionError, match="^The ARM listing continues outside its collection.$") as error:
        releases.cluster_extensions(_site_orchestrator(), "site")
    assert len(calls) == 1 and error.value.__suppress_context__ | (error.value.__context__ is None)


def test_a_listing_that_never_ends_fails_instead_of_returning_part_of_it(monkeypatch):
    calls = _paged(monkeypatch, *[f"https://management.azure.com{EXTENSIONS}?a=b"] * 50)
    with pytest.raises(AssertionError, match="more than 10 pages"):
        releases.cluster_extensions(_site_orchestrator(), "site")
    assert len(calls) == 10


def test_opcua_endpoint_types_come_from_the_instance_on_the_custom_location(monkeypatch):
    instance_id = f"{GROUP_ID}/providers/Microsoft.IoTOperations/instances/site-aio"
    calls = _fake_arm(
        monkeypatch,
        [
            [
                {"id": f"{instance_id}-other", "extendedLocation": {"name": f"{CUSTOM_LOCATION_ID}-other"}},
                {"id": instance_id, "extendedLocation": {"name": CUSTOM_LOCATION_ID.lower()}},
            ],
            [
                {
                    "name": "azureiotoperationsconnectorforopcua-ab12",
                    "properties": {
                        "deviceInboundEndpointTypes": [
                            {"endpointType": "Microsoft.OpcUa"},
                            {"endpointType": "Microsoft.OpcUa.WoT"},
                        ]
                    },
                },
                {
                    "name": "custom-connector",
                    "properties": {"deviceInboundEndpointTypes": [{"endpointType": "Contoso.Http"}]},
                },
            ],
        ],
    )

    endpoint_types = releases.opcua_connector_endpoint_types(
        _site_orchestrator(), "site", CUSTOM_LOCATION_ID, "2026-10-01"
    )

    assert endpoint_types == [{"Microsoft.OpcUa", "Microsoft.OpcUa.WoT"}]
    assert calls[1]["url"] == f"{instance_id}/akriConnectorTemplates?api-version=2026-10-01"
