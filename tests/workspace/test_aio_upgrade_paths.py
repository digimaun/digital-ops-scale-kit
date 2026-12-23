"""AIO upgrade path check: the table, the decision and where aio-upgrade applies it.

The decision runs offline through `az bicep snapshot`, which evaluates the
Bicep functions and `fail()` without Azure.
"""

import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from tests.integration.helpers.extension_settings import (
    assert_settings_after_update,
    derived_aio_settings,
    release_and_site_settings,
)
from tests.workspace.bicep_snapshot_helpers import _bicep as _bicep
from tests.workspace.bicep_snapshot_helpers import _given_reads, _snapshot, _snapshot_document
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.readiness_helpers import _readiness

UPGRADE = Path("templates") / "aio" / "upgrade"
LIBRARY = UPGRADE / "upgrade-path.bicep"
TABLE = UPGRADE / "upgrade-paths.yaml"
# The regular expression that semver.org publishes for Semantic Versioning 2.0.0,
# with ASCII digit classes.
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?"
)

UNREADABLE = "aio-upgrade could not read the installed AIO version, so it did not check the upgrade path."
PENDING = "An earlier change to AIO 1.4.112 did not complete, and the instance still runs AIO 1.2.189."
NO_TARGET = "No target AIO version was given. Select the target AIO release explicitly to retry or replace that change."
NO_TARGET_UNREADABLE = (
    "aio-upgrade could not read the installed AIO version to keep it, and no target AIO version was given. "
    "Select the target AIO release explicitly."
)
MOVE = "Switching between preview and GA needs an uninstall and reinstall."
RECORD = "Make the extension's release train match the installed version, then run aio-upgrade again."
PAIR = "Set aioVersion and aioTrain to a matching pair."
DOWNGRADE = "Azure IoT Operations does not support a downgrade. Uninstall and reinstall to use an older version."
SINGLE_REPLICA = (
    "The default broker runs with a backend redundancy factor of 1, and Azure IoT Operations does not support "
    "broker upgrades for a single replica. The default broker cannot change after deployment, so uninstall Azure "
    "IoT Operations, then install the target AIO release with a backend redundancy factor of 2 or more."
)
FACTOR_UNREAD = (
    "aio-upgrade could not read the default broker's backend redundancy factor, so it did not check that the "
    "broker can upgrade. A broker with a factor of 1 cannot upgrade."
)
REPLICATED = {"name": "default", "redundancyFactor": 2}
SINGLE = {"name": "default", "redundancyFactor": 1}
# A floor below every version that a fixture table lists, so a fixture decides its paths with no source too old.
NO_FLOOR = {"version": "0.0.0", "upgradeWith": {"release": "none", "aioCli": "v0.0.0"}}
INCOMPLETE = (
    "The AIO upgrade path data needs releases and an oldestSource with a version, an upgradeWith release and an "
    "aioCli, so aio-upgrade stopped before any change. Complete the data as upgrade-paths.yaml does."
)
SITE_SCOPE = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-plant/providers"
OTHER_SCOPE = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-other/providers"
LOCATION = f"{SITE_SCOPE}/Microsoft.ExtendedLocation/customLocations/plant-location"
CLUSTER = f"{SITE_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc"
EXTENSIONS = f"{CLUSTER}/providers/Microsoft.KubernetesConfiguration/extensions"
# The full IDs that resolve-aio-extension reports for an instance whose related resources are where
# the Site is: the IDs that the resources name, and the IDs that it read, with a ready cluster.
IDENTITY = {
    "instanceId": f"{SITE_SCOPE}/Microsoft.IoTOperations/instances/plant-aio",
    "customLocationId": LOCATION, "customLocationReadId": LOCATION,
    "hostResourceId": CLUSTER, "clusterId": CLUSTER,
    "clusterConnectivityStatus": "Connected", "clusterProvisioningState": "Succeeded",
    "clusterExtensionIds": [f"{EXTENSIONS}/azure-iot-operations-abcde", f"{EXTENSIONS}/azure-secret-store"],
    "extensionId": f"{EXTENSIONS}/azure-iot-operations-abcde", "extensionType": "microsoft.iotoperations",
}
SUPPORTED_IDENTITY = (
    "aio-upgrade supports an instance whose custom location, Arc cluster and AIO extension are in the Site's "
    "subscription and resource group, with the extension listed by the custom location."
)
# The identity read's API version is a deliberate choice. It was the newest generation this content
# supported when it was chosen, the direction that the live upgrades from 2602 and 2608 qualified.
# It stays as a bridge for 2026-10-01, which adds only the instance SKU and a dataflow graph setting
# that this read does not use, and AIO 1.5.45 still serves 2026-07-01. So a 2610 source is read at an
# older API version than its own, and every other known source at its own or a newer one. Content
# that adds an AIO API version must decide again: adopt the new version once live runs qualify the
# identity read at it for every supported source, or keep the pin as a qualified bridge, and update
# both values here.
IDENTITY_API = "2026-07-01"
IDENTITY_API_DECIDED_FOR = ("2025-10-01", "2026-03-01", "2026-07-01", "2026-10-01")
# The table at its pinned revision lists every older release here, and each reaches
# the last one. This is data about today's table, not a rule for later releases, and
# a release that is retired as docs/aio-releases.md describes leaves it for the rest.
PINNED_CONNECTED_RELEASES = ("2512", "2602", "2603", "2604", "2605", "2606", "2607", "2608", "2609")
CATALOGS = pytest.mark.parametrize("variant", ["shipped", "retired", "added"])


def _unknown_train(installed: str, train: str, target: str, target_train: str) -> str:
    return (f"aio-upgrade checks upgrade paths on the stable and preview trains only, so it did not check the path "
            f"from AIO {installed} on the {train} train to {target} on the {target_train} train.")


def _missing_train(installed: str) -> str:
    return (f"aio-upgrade could not read the AIO extension's release train, so it did not check the upgrade path "
            f"from AIO {installed}.")


def _move(installed: str, installed_channel: str, target: str, target_channel: str) -> str:
    return f"The instance runs AIO {installed}, a {installed_channel} version, and {target} is a {target_channel} version. {MOVE}"


def _invalid_target(target: str) -> str:
    return (f'The target AIO version "{target}" is not a valid semantic version, such as 1.4.112 or '
            f"1.6.0-preview.60. Set aioVersion to the AIO version to apply.")


def _unlisted(target: str, train: str, installed: str) -> str:
    return (f"AIO {target} on the {train} train is not an AIO release this content lists, so aio-upgrade did "
            f"not check the path from AIO {installed}.")


def _no_path(release: str, version: str, installed: str) -> str:
    return (f"Microsoft's supported upgrade list for AIO release {release} ({version}) does not include AIO "
            f"{installed}, and the AIO releases in this content offer no path from it. "
            "Choose a path at https://aka.ms/aio-versions.")


def _too_old(installed: str) -> str:
    """The refusal of a GA source older than the table's oldest source, AIO 1.2."""
    minor = ".".join(installed.split(".")[:2])
    if minor == "1.1":
        return (f"The instance runs AIO {installed}, and aio-upgrade supports AIO 1.2 and later. Upgrade it to AIO "
                f"release 2606 (1.3.137) with AIO CLI v2.7.0, which runs the migrations AIO {minor} needs, then run "
                "aio-upgrade.")
    return (f"The instance runs AIO {installed}, and aio-upgrade supports AIO 1.2 and later. Choose a path at "
            "https://aka.ms/aio-versions, then run aio-upgrade.")


def _unchecked_target(version: str, train: str, checked: str, checked_train: str) -> str:
    return (f"update-extensions would apply AIO {version} on the {train} train, but check-upgrade-path checked "
            f"AIO {checked} on the {checked_train} train. Set the AIO target on the Site, or on the "
            "check-upgrade-path step in custom content, not on update-extensions.")


def _version_key(version: str) -> tuple:
    """Semantic Versioning precedence, as an oracle independent of the Bicep comparison."""
    match = SEMVER.fullmatch(version)
    assert match, version
    major, minor, patch, prerelease, _ = match.groups()
    core = (int(major), int(minor), int(patch))
    if prerelease is None:
        return (*core, 1, ())
    return (*core, 0, tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in prerelease.split(".")))


def _train_for(version: str) -> str:
    """The known train that matches a version: preview with a prerelease label, stable without."""
    return "preview" if SEMVER.fullmatch(version).group(4) else "stable"


def _table() -> dict:
    return yaml.safe_load((WORKSPACE_PATH / TABLE).read_text(encoding="utf-8"))


def _releases() -> dict[str, dict]:
    folder = WORKSPACE_PATH / "parameters" / "aio-releases"
    return {
        path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(folder.glob("*.yaml"))
    }


def _catalog(variant: str) -> tuple[dict, dict]:
    """The table rows and release files as shipped, after retiring 2512 as docs/aio-releases.md
    describes, or with a later release whose list omits the 1.3.x sources."""
    rows, releases = dict(_table()["releases"]), _releases()
    if variant == "retired":
        del rows["2512"], releases["2512"]
    elif variant == "added":
        rows.update(_with_2611()["releases"])
        releases["2611"] = {"aioVersion": "1.6.10", "aioTrain": "stable"}
    return rows, releases


def _sources(row: dict) -> list[str]:
    """Every version a row accepts: the versions page list, then each addition."""
    return row["upgradeFrom"] + [addition["version"] for addition in row.get("additionalUpgradeFrom", [])]


def _hops(rows: dict, target: str) -> dict[str, int]:
    """Listed hops from each release to the target, as an independent oracle."""
    hops = {target: 0}
    frontier = [target]
    while frontier:
        reached = []
        for name in frontier:
            for other, row in rows.items():
                if other not in hops and row["version"] in _sources(rows[name]):
                    hops[other] = hops[name] + 1
                    reached.append(other)
        frontier = reached
    return hops


def _expected(rows: dict, source: str, source_train: str, name: str, oldest: dict | None = None) -> tuple[str, str]:
    """The status and next hop that the design gives a listed target, from the path oracle. A GA
    source older than the table's oldest source is refused first, naming the release that the
    oldest source names when that release lists the source."""
    if oldest and _train_for(source) == "stable" and _version_key(source) < _version_key(oldest["version"]):
        release = oldest["upgradeWith"]["release"]
        return "refused", release if release in rows and source in _sources(rows[release]) else ""
    row = rows[name]
    if source == row["version"] and source_train == row["train"]:
        return "unchanged", ""
    if _train_for(source) != row["train"] or _version_key(source) > _version_key(row["version"]):
        return "refused", ""
    if source in _sources(row):
        return "supported", ""
    hops = _hops(rows, name)
    firsts = [key for key, other in rows.items() if source in _sources(other) and hops.get(key, 0) > 0]
    fewest = min((hops[key] for key in firsts), default=None)
    return "refused", max((key for key in firsts if hops[key] == fewest),
                          key=lambda key: _version_key(rows[key]["version"]), default="")


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> Path:
    """A copy of the upgrade templates, so snapshots write nothing into the workspace."""
    root = tmp_path_factory.mktemp("upgrade-path")
    for relative in (UPGRADE, Path("templates") / "common", Path("templates") / "aio" / "modules"):
        shutil.copytree(WORKSPACE_PATH / relative, root / relative)
    probe = (
        "import { targetDecision, upgradeDecision, upgradePaths } from 'templates/aio/upgrade/upgrade-path.bicep'\n"
        "param cases array\n"
        "param paths object = {}\n"
        "param raw bool = false\n"
        "var table = empty(paths) ? upgradePaths : paths\n"
        "output decisions array = map(cases, case => raw ? targetDecision(case[0], case[1], case[2], case[3], case[4], table) "
        ": upgradeDecision(case[0], case[1], case[2], case[3], table))\n"
    )
    (root / "probe.bicep").write_text(probe, encoding="utf-8")
    versions = (
        "import { compareVersions, isReadableVersion } from 'templates/aio/upgrade/upgrade-path.bicep'\n"
        "param versions array = []\n"
        "param pairs array = []\n"
        "output readable array = map(versions, version => isReadableVersion(version))\n"
        "output orders array = map(pairs, pair => compareVersions(pair[0], pair[1]))\n"
    )
    (root / "versions.bicep").write_text(versions, encoding="utf-8")
    snapshot = (
        "import { aioExtensionSnapshot } from 'templates/aio/upgrade/extension-snapshots.bicep'\n"
        "param properties object\n"
        "output aio object = aioExtensionSnapshot('extension-id', 'extension-name', properties, { type: 'None' }, "
        "'cluster-id')\n"
    )
    (root / "snapshot.bicep").write_text(snapshot, encoding="utf-8")
    return root


def _decide(templates: Path, name: str, cases: list[tuple[str, ...]], paths: dict | None = None,
            *, raw: bool = False) -> list[dict]:
    """Run upgradeDecision on (installed, train, target, target train) cases, or with `raw`
    targetDecision on (installed, train, requested, aioVersion, aioTrain) cases."""
    parameters = {"cases": [list(case) for case in cases], "raw": raw}
    if paths is not None:
        parameters["paths"] = paths
    return _snapshot_document(templates, name, "probe.bicep", parameters)["outputs"]["decisions"]


class TestTable:
    """Rules for every table this content may ship. Each runs on the shipped table, on the table
    after retiring a release, and on a table with a release that omits some older sources."""

    @CATALOGS
    def test_each_release_file_has_its_row(self, variant):
        rows, releases = _catalog(variant)
        assert sorted(rows) == sorted(releases)
        for name, release in releases.items():
            assert rows[name]["version"] == release["aioVersion"], name
            assert rows[name]["train"] == release["aioTrain"], name

    def test_the_source_is_pinned_and_dated(self):
        source = _table()["source"]
        assert source["url"] == "https://github.com/Azure/azure-iot-ops-cli-extension/wiki/IoT-Operations-versions"
        assert re.fullmatch(r"[0-9a-f]{40}", source["revision"])
        assert date.fromisoformat(source["retrieved"])

    @CATALOGS
    def test_targets_are_unambiguous_and_lists_hold_older_versions_once(self, variant):
        rows, _ = _catalog(variant)
        identities = [(row["version"], row["train"]) for row in rows.values()]
        assert len(set(identities)) == len(identities)
        for name, row in rows.items():
            assert {"version", "train", "upgradeFrom"} <= set(row) <= {
                "version", "train", "upgradeFrom", "additionalUpgradeFrom",
            }, name
            assert len(set(row["upgradeFrom"])) == len(row["upgradeFrom"]), name
            for source in _sources(row):
                assert _version_key(source) < _version_key(row["version"]), (name, source)

    @CATALOGS
    def test_each_release_train_matches_its_version(self, variant):
        """The decision refuses a preview version on the stable train, and a GA version on the preview train."""
        for name, row in _catalog(variant)[0].items():
            assert row["train"] == _train_for(row["version"]), name

    @CATALOGS
    def test_every_listed_hop_is_a_move_the_decision_allows(self, variant):
        """A row may omit sources, but each source it lists is older and on the same channel."""
        for name, row in _catalog(variant)[0].items():
            for source in _sources(row):
                assert SEMVER.fullmatch(source), (name, source)
                assert _train_for(source) == row["train"], (name, source)

    @CATALOGS
    def test_the_releases_pinned_today_are_connected(self, variant):
        """A fact of the table at its pinned revision, kept as data, for the pinned releases that
        remain. A later release may omit sources or start a disconnected train without changing a
        general rule, and a retired release leaves the claim for the rest."""
        rows, _ = _catalog(variant)
        connected = [name for name in PINNED_CONNECTED_RELEASES if name in rows]
        assert connected
        for name in connected:
            older = {rows[other]["version"] for other in connected
                     if _version_key(rows[other]["version"]) < _version_key(rows[name]["version"])}
            assert older <= set(rows[name]["upgradeFrom"]), name
        assert set(connected) <= set(_hops(rows, connected[-1]))

    def test_each_addition_names_a_version_and_its_microsoft_source(self):
        rows = _table()["releases"]
        additions = [(name, addition) for name, row in rows.items() for addition in row.get("additionalUpgradeFrom", [])]
        assert additions
        for name, addition in additions:
            assert set(addition) == {"version", "source"}, name
            assert SEMVER.fullmatch(addition["version"]), (name, addition)
            url = urlsplit(addition["source"])
            # GitHub hosts anyone's content, so a GitHub source must sit in a Microsoft organization.
            organization = url.path.split("/")[1] if url.path.count("/") > 1 else ""
            assert url.scheme == "https" and (
                url.hostname in {"learn.microsoft.com", "aka.ms"}
                or url.hostname == "github.com" and organization in {"Azure", "microsoft"}
            ), (name, addition)

    def test_additions_do_not_repeat_the_versions_page_list(self):
        for name, row in _table()["releases"].items():
            added = [addition["version"] for addition in row.get("additionalUpgradeFrom", [])]
            assert len(set(added)) == len(added), name
            assert not set(added) & set(row["upgradeFrom"]), name

    def test_2609_keeps_microsofts_list(self):
        assert _table()["releases"]["2609"]["upgradeFrom"] == [
            "1.4.73", "1.4.41", "1.3.137", "1.3.105", "1.3.70", "1.3.38", "1.2.189", "1.2.154", "1.2.112",
        ]

    def test_2610_keeps_microsofts_list_and_adds_its_first_build_from_the_release_notes(self):
        row = _table()["releases"]["2610"]
        assert row["upgradeFrom"] == ["1.4.112", "1.4.73", "1.4.41", "1.3.137", "1.3.105", "1.3.70", "1.3.38"]
        assert row["additionalUpgradeFrom"] == [
            {"version": "1.5.41", "source": "https://github.com/Azure/azure-iot-operations/releases/tag/v1.5.45"},
        ]


class TestDecision:
    def test_every_status_and_message(self, templates):
        cases = {
            ("1.1.69", "stable", "1.4.112", "stable"): ("refused", "2606", _too_old("1.1.69")),
            ("1.0.34", "stable", "1.4.112", "stable"): ("refused", "", _too_old("1.0.34")),
            ("1.2.112", "stable", "1.5.45", "stable"): ("refused", "2609", (
                "Microsoft's supported upgrade list for AIO release 2610 (1.5.45) does not include "
                "AIO 1.2.112. Upgrade to AIO release 2609 first."
            )),
            ("1.4.112", "stable", "1.4.73", "stable"): ("refused", "", (
                "AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. Azure IoT "
                "Operations does not support a downgrade. Uninstall and reinstall to use an older version."
            )),
            ("1.4.112", "stable", "1.4.99", "stable"): ("refused", "", (
                "AIO 1.4.99 is older than the installed AIO 1.4.112. Azure IoT Operations does not "
                "support a downgrade. Uninstall and reinstall to use an older version."
            )),
            ("1.6.0-preview.57", "preview", "1.4.112", "stable"): ("refused", "", _move(
                "1.6.0-preview.57", "preview", "AIO release 2609 (1.4.112)", "GA",
            )),
            ("1.4.112", "stable", "1.6.0-preview.57", "preview"): ("refused", "", _move(
                "1.4.112", "GA", "AIO 1.6.0-preview.57", "preview",
            )),
            ("1.4.112", "stable", "1.5.41", "stable"): ("unverified", "", (
                "AIO 1.5.41 on the stable train is not an AIO release this content lists, so "
                "aio-upgrade did not check the path from AIO 1.4.112."
            )),
            ("", "", "1.4.112", "stable"): ("unverified", "", UNREADABLE),
            ("1.4", "stable", "1.4.112", "stable"): ("unverified", "", UNREADABLE),
            ("1.4.73", "", "1.4.112", "stable"): ("unverified", "", _missing_train("1.4.73")),
            ("1.4.112", "Stable", "1.4.112", "stable"): ("unchanged", "", ""),
            ("1.4.73", "stable", "1.4.112", "stable"): ("supported", "", ""),
            ("1.3.38", "stable", "1.4.112", "stable"): ("supported", "", ""),
            ("1.2.154", "stable", "1.4.112", "stable"): ("supported", "", ""),
            ("1.2.189", "stable", "1.5.45", "stable"): ("refused", "2609", (
                "Microsoft's supported upgrade list for AIO release 2610 (1.5.45) does not include "
                "AIO 1.2.189. Upgrade to AIO release 2609 first."
            )),
            ("1.5.41", "stable", "1.5.45", "stable"): ("supported", "", ""),
            ("1.5.45", "stable", "1.5.41", "stable"): ("refused", "", (
                "AIO 1.5.41 is older than the installed AIO 1.5.45. Azure IoT Operations does not "
                "support a downgrade. Uninstall and reinstall to use an older version."
            )),
        }
        decisions = _decide(templates, "statuses", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            status, hop, message = cases[case]
            assert decision == {"status": status, "message": message, "nextHop": hop}, case

    def test_a_train_other_than_stable_or_preview_is_unverified(self, templates):
        cases = {
            ("1.4.73", "integration", "1.4.112", "stable"): (
                "unverified", _unknown_train("1.4.73", "integration", "AIO release 2609 (1.4.112)", "stable"),
            ),
            ("1.4.73", "stable", "1.4.112", "Integration"): (
                "unverified", _unknown_train("1.4.73", "stable", "AIO 1.4.112", "integration"),
            ),
            ("1.4.112", "integration", "1.4.73", "stable"): ("refused", (
                "AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. Azure IoT Operations does not "
                "support a downgrade. Uninstall and reinstall to use an older version."
            )),
            ("1.4.112", "insider", "1.4.112", "insider"): (
                "unverified", _unknown_train("1.4.112", "insider", "AIO 1.4.112", "insider"),
            ),
        }
        decisions = _decide(templates, "trains", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            status, message = cases[case]
            assert decision == {"status": status, "message": message, "nextHop": ""}, case

    def test_the_installed_version_decides_preview_or_ga(self, templates):
        """A preview build carries a prerelease label, and a GA version has none. The extension's
        release train is writable, so it must agree with the read only installed version."""
        cases = {
            ("1.4.73", "preview", "1.4.112", "stable"): (
                f"The AIO extension records the preview train, but the installed AIO 1.4.73 is a GA version. {RECORD}"
            ),
            ("1.6.0-preview.60", "stable", "1.6.0-preview.60", "stable"): (
                "The AIO extension records the stable train, but the installed AIO 1.6.0-preview.60 is a preview "
                f"version. {RECORD}"
            ),
            ("1.4.0-preview.5", "integration", "1.4.112", "stable"): _move(
                "1.4.0-preview.5", "preview", "AIO release 2609 (1.4.112)", "GA",
            ),
            ("1.4.73", "stable", "1.6.0-preview.60", "stable"): (
                f"The target AIO 1.6.0-preview.60 is a preview version, but the target train is stable. {PAIR}"
            ),
            ("1.4.73", "stable", "1.4.150", "preview"): (
                f"The target AIO 1.4.150 is a GA version, but the target train is preview. {PAIR}"
            ),
        }
        decisions = _decide(templates, "channels", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            assert decision == {"status": "refused", "message": cases[case], "nextHop": ""}, case

    def test_every_knowable_refusal_comes_before_a_warning(self, templates):
        """Missing or unknown train data, or an unreadable source, never hides a refusal
        that the versions and the target already establish."""
        cases = {
            # A missing recorded train with a readable installed version.
            ("1.4.112", "", "1.4.73", "stable"): (
                f"AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. {DOWNGRADE}"
            ),
            ("1.4.73", "", "1.6.0-preview.60", "preview"): _move("1.4.73", "GA", "AIO 1.6.0-preview.60", "preview"),
            # Readable versions decide the channel in both directions, with either train unknown.
            ("1.4.73", "stable", "1.6.0-preview.60", "integration"): _move(
                "1.4.73", "GA", "AIO 1.6.0-preview.60", "preview",
            ),
            ("1.4.73", "integration", "1.6.0-preview.60", "preview"): _move(
                "1.4.73", "GA", "AIO 1.6.0-preview.60", "preview",
            ),
            ("1.6.0-preview.57", "preview", "1.6.5", "integration"): _move(
                "1.6.0-preview.57", "preview", "AIO 1.6.5", "GA",
            ),
            ("1.6.0-preview.57", "integration", "1.6.5", "stable"): _move(
                "1.6.0-preview.57", "preview", "AIO 1.6.5", "GA",
            ),
            # The target alone decides these, whatever the installed version reads.
            ("", "stable", "1.6.0-preview.60", "stable"): (
                f"The target AIO 1.6.0-preview.60 is a preview version, but the target train is stable. {PAIR}"
            ),
            ("", "", "1.4.150", "preview"): f"The target AIO 1.4.150 is a GA version, but the target train is preview. {PAIR}",
            ("1.4.73", "stable", "1.4.112-preview.01", "preview"): _invalid_target("1.4.112-preview.01"),
            ("", "", "latest", "stable"): _invalid_target("latest"),
        }
        decisions = _decide(templates, "knowable", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            assert decision == {"status": "refused", "message": cases[case], "nextHop": ""}, case

    def test_a_move_the_data_cannot_check_still_warns(self, templates):
        cases = {
            ("1.4.73", "", "1.4.112", "stable"): _missing_train("1.4.73"),
            ("", "stable", "1.4.112", "stable"): UNREADABLE,
            ("1.4.112-preview.01", "preview", "1.6.0-preview.60", "preview"): UNREADABLE,
            ("1.4.73", "integration", "1.4.112", "integration"): _unknown_train(
                "1.4.73", "integration", "AIO 1.4.112", "integration",
            ),
        }
        decisions = _decide(templates, "warn-only", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            assert decision == {"status": "unverified", "message": cases[case], "nextHop": ""}, case

    @pytest.mark.parametrize("paths", [
        pytest.param(None, id="shipped"),
        pytest.param({"oldestSource": NO_FLOOR, "releases": {
            "ga-1": {"version": "1.0.0", "train": "stable", "upgradeFrom": ["0.9.0"]},
            "ga-2": {"version": "1.1.0", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "ga-3": {"version": "1.2.0", "train": "stable", "upgradeFrom": ["1.1.0"]},
            "pre-1": {"version": "1.2.0-preview.1", "train": "preview", "upgradeFrom": []},
            "pre-2": {"version": "1.2.0-preview.5", "train": "preview", "upgradeFrom": ["1.2.0-preview.1"]},
        }}, id="both-channels"),
    ])
    def test_every_listed_pair_matches_an_independent_oracle(self, templates, paths):
        """Each source the table names, on its own train, against each listed target on its train."""
        rows = (paths or _table())["releases"]
        oldest = (paths or _table())["oldestSource"]
        trains = {row["version"]: row["train"] for row in rows.values()}
        sources = sorted({row["version"] for row in rows.values()} | {
            version for row in rows.values() for version in _sources(row)
        }, key=_version_key)
        cases = [(source, trains.get(source, _train_for(source)), row["version"], row["train"])
                 for row in rows.values() for source in sources]
        decisions = _decide(templates, f"pairs-{'fixture' if paths else 'shipped'}", cases, paths)
        for case, decision in zip(cases, decisions, strict=True):
            name = next(key for key, row in rows.items() if (row["version"], row["train"]) == case[2:])
            assert (decision["status"], decision["nextHop"]) == _expected(rows, case[0], case[1], name, oldest), case

    def test_the_next_hop_follows_a_path_that_reaches_the_target(self, templates):
        paths = {"oldestSource": NO_FLOOR, "releases": {
            "old": {"version": "1.0.0", "train": "stable", "upgradeFrom": ["0.9.0"]},
            "viable": {"version": "1.1.0", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "newer": {"version": "1.1.5", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "dead-end": {"version": "1.2.0", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "target": {"version": "2.0.0", "train": "stable", "upgradeFrom": ["1.1.0", "1.1.5"]},
            "island": {"version": "3.0.0", "train": "stable", "upgradeFrom": []},
            "narrow": {"version": "4.0.0", "train": "stable", "upgradeFrom": ["1.1.0"]},
        }}
        decisions = _decide(templates, "fixture", [
            ("1.0.0", "stable", "2.0.0", "stable"),
            ("0.9.0", "stable", "2.0.0", "stable"),
            ("2.0.0", "stable", "3.0.0", "stable"),
            ("1.0.0", "stable", "4.0.0", "stable"),
            ("0.5.0", "stable", "2.0.0", "stable"),
        ], paths)
        assert [decision["nextHop"] for decision in decisions] == ["newer", "old", "", "viable", ""]
        assert {decision["status"] for decision in decisions} == {"refused"}

    def test_the_next_hop_prefers_fewer_hops_over_a_newer_release(self, templates):
        """A newer first hop that is farther from the target loses to an older one that is nearer."""
        paths = {"oldestSource": NO_FLOOR, "releases": {
            "near": {"version": "1.1.0", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "far": {"version": "1.5.0", "train": "stable", "upgradeFrom": ["1.0.0"]},
            "middle": {"version": "1.6.0", "train": "stable", "upgradeFrom": ["1.5.0"]},
            "target": {"version": "2.0.0", "train": "stable", "upgradeFrom": ["1.1.0", "1.6.0"]},
        }}
        decisions = _decide(templates, "fewer-hops", [("1.0.0", "stable", "2.0.0", "stable")], paths)
        assert [(decision["status"], decision["nextHop"]) for decision in decisions] == [("refused", "near")]


    def test_an_addition_is_a_supported_source_and_a_hop(self, templates):
        source = "https://learn.microsoft.com/azure/iot-operations/"
        paths = {"oldestSource": NO_FLOOR, "releases": {
            "first": {"version": "1.0.0", "train": "stable", "upgradeFrom": []},
            "patched": {"version": "1.0.5", "train": "stable", "upgradeFrom": [],
                        "additionalUpgradeFrom": [{"version": "1.0.0", "source": source}]},
            "next": {"version": "2.0.0", "train": "stable", "upgradeFrom": ["1.0.5"]},
        }}
        decisions = _decide(templates, "additions", [
            ("1.0.0", "stable", "1.0.5", "stable"),
            ("1.0.0", "stable", "2.0.0", "stable"),
        ], paths)
        assert [(decision["status"], decision["nextHop"]) for decision in decisions] == [
            ("supported", ""), ("refused", "patched"),
        ]

class TestVersions:
    """The decision reads versions as Semantic Versioning 2.0.0, checked against the grammar that
    semver.org publishes and an independent precedence oracle."""

    VALID = [
        "0.0.0", "1.4.112", "10.20.30", "1.10.0-preview.2", "1.6.0-preview.60", "1.1.0-main.20250425.8",
        "1.0.0-rc", "1.0.0-alpha.beta", "1.0.0-0A.is.legal", "1.0.0-x-y-z.--", "1.4.112+build.1",
        "1.4.112+001", "1.0.0-alpha+001", "1.0.0-preview.99999999999999999999",
    ]
    INVALID = [
        "", "1.4", "1.4.112.0", "01.4.112", "1.04.112", "1.4.0112", "1.4.112-", "1.4.112-.1",
        "1.4.112-preview..1", "1.4.112-preview.01", "1.4.112+", "1.4.112+build..1", "1.4.112-pre_view",
        "v1.4.112", " 1.4.112", "1.4.112 ", "1.4.112+a+b", "1.4.112-preview.1+", "-1.4.112", "1.4.x",
    ]
    # The precedence example from the specification, then AIO preview and integration
    # builds, long numeric identifiers and build metadata.
    ORDERED = [
        "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11",
        "1.0.0-rc.1", "1.0.0", "1.0.0+build.9", "1.1.0-main.20250425.9", "1.1.0-main.20250426.1",
        "1.1.0-preview.1", "1.6.0-preview.9", "1.6.0-preview.10", "1.6.0-preview.99999999999999999999",
        "1.6.0-preview.100000000000000000000", "2.0.0", "10.0.0",
    ]

    def test_a_readable_version_is_a_semantic_version(self, templates):
        versions = self.VALID + self.INVALID
        document = _snapshot_document(templates, "readable", "versions.bicep", {"versions": versions})
        assert dict(zip(versions, document["outputs"]["readable"], strict=True)) == {
            version: SEMVER.fullmatch(version) is not None for version in versions
        }
        assert all(SEMVER.fullmatch(version) for version in self.VALID)
        assert not any(SEMVER.fullmatch(version) for version in self.INVALID)

    def test_a_text_identifier_ranks_below_one_that_it_begins(self, templates):
        pairs = [["1.0.0-alpha", "1.0.0-alphabet"], ["1.0.0-alphabet", "1.0.0-alpha"], ["1.0.0-rc", "1.0.0-rc"]]
        document = _snapshot_document(templates, "text-prefix", "versions.bicep", {"pairs": pairs})
        assert document["outputs"]["orders"] == [-1, 1, 0]
        for (left, right), order in zip(pairs, document["outputs"]["orders"], strict=True):
            assert order == (_version_key(left) > _version_key(right)) - (_version_key(left) < _version_key(right))

    def test_precedence_follows_semantic_versioning(self, templates):
        pairs = [[left, right] for left in self.ORDERED for right in self.ORDERED]
        document = _snapshot_document(templates, "precedence", "versions.bicep", {"pairs": pairs})
        for (left, right), order in zip(pairs, document["outputs"]["orders"], strict=True):
            expected = (_version_key(left) > _version_key(right)) - (_version_key(left) < _version_key(right))
            assert order == expected, (left, right)

    def test_build_metadata_counts_for_identity_but_not_for_precedence(self, templates):
        """Precedence ignores build metadata, so a build is never newer or older than its release. The
        table and a rerun match the exact version, so a build is not the release the table lists."""
        cases = {
            ("1.4.112+build.1", "stable", "1.4.73", "stable"): ("refused", (
                f"AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112+build.1. {DOWNGRADE}"
            )),
            ("1.4.73", "stable", "1.4.112+support.1", "stable"): (
                "unverified", _unlisted("1.4.112+support.1", "stable", "1.4.73"),
            ),
            ("1.4.112+build.1", "stable", "1.4.112+build.2", "stable"): (
                "unverified", _unlisted("1.4.112+build.2", "stable", "1.4.112+build.1"),
            ),
            ("1.4.73+build.2", "stable", "1.4.112", "stable"): (
                "refused", _no_path("2609", "1.4.112", "1.4.73+build.2"),
            ),
            ("1.4.112+build.1", "stable", "1.4.112", "stable"): (
                "refused", _no_path("2609", "1.4.112", "1.4.112+build.1"),
            ),
            ("1.4.112+build.1", "stable", "1.4.112+build.1", "stable"): ("unchanged", ""),
        }
        decisions = _decide(templates, "build-metadata", list(cases))
        for case, decision in zip(cases, decisions, strict=True):
            status, message = cases[case]
            assert decision == {"status": status, "message": message, "nextHop": ""}, case


def _with_2611() -> dict:
    """The shipped table with a later release 2611 (1.6.10) whose list omits the 1.3.x sources."""
    releases = dict(_table()["releases"])
    releases["2611"] = {"version": "1.6.10", "train": "stable", "upgradeFrom": ["1.5.45", "1.4.112", "1.4.73"]}
    return {"releases": releases}


class TestInstalledVersion:
    """The decision starts from the version the extension runs, not the version it requests."""

    def test_an_incomplete_change_is_decided_from_the_installed_version(self, templates):
        cases = {
            ("1.2.189", "stable", "1.4.112", "1.5.45", "stable"): ("refused", "2609", (
                f"{PENDING} Microsoft's supported upgrade list for AIO release 2610 (1.5.45) does not include "
                "AIO 1.2.189. Upgrade to AIO release 2609 first."
            )),
            ("1.2.189", "stable", "1.4.112", "1.4.112", "stable"): ("supported", "", ""),
            ("1.2.189", "stable", "1.4.112", "1.2.189", "stable"): ("unchanged", "", ""),
        }
        decisions = _decide(templates, "pending", list(cases), raw=True)
        for case, decision in zip(cases, decisions, strict=True):
            status, hop, message = cases[case]
            assert decision == {
                "status": status, "message": message, "nextHop": hop, "warnings": [{"message": PENDING}],
            }, case

    def test_an_empty_target_keeps_only_a_settled_readable_version(self, templates):
        cases = {
            ("1.4.112", "stable", "1.4.112", "", ""): ("unchanged", "", []),
            ("1.4.112", "stable", "", "", ""): ("unchanged", "", []),
            ("1.2.189", "stable", "1.4.112", "", ""): ("refused", f"{PENDING} {NO_TARGET}", [{"message": PENDING}]),
            ("", "stable", "1.4.112", "", ""): ("refused", NO_TARGET_UNREADABLE, []),
            ("", "", "", "", ""): ("refused", NO_TARGET_UNREADABLE, []),
        }
        decisions = _decide(templates, "no-target", list(cases), raw=True)
        for case, decision in zip(cases, decisions, strict=True):
            status, message, warnings = cases[case]
            assert decision == {"status": status, "message": message, "nextHop": "", "warnings": warnings}, case

    def test_an_empty_installed_version_with_a_target_is_unverified(self, templates):
        decisions = _decide(templates, "no-current", [("", "stable", "1.4.112", "1.4.112", "stable")], raw=True)
        assert decisions == [
            {"status": "unverified", "message": UNREADABLE, "nextHop": "", "warnings": [{"message": UNREADABLE}]},
        ]

    def test_an_incomplete_move_to_preview_is_refused(self, templates):
        """The extension records the preview train of a change that did not complete, over a GA runtime."""
        decisions = _decide(templates, "train-record", [
            ("1.5.45", "preview", "1.6.0-preview.60", "1.6.0-preview.60", "preview"),
        ], raw=True)
        pending = "An earlier change to AIO 1.6.0-preview.60 did not complete, and the instance still runs AIO 1.5.45."
        assert decisions == [{
            "status": "refused", "nextHop": "", "warnings": [{"message": pending}],
            "message": (f"{pending} The AIO extension records the preview train, but the installed AIO 1.5.45 is "
                        f"a GA version. {RECORD}"),
        }]


CHECK = (UPGRADE / "check-upgrade-path.bicep").as_posix()
IDENTITY_TEMPLATE = (UPGRADE / "resolve-aio-extension.bicep").as_posix()
UPGRADE_STEPS = [
    "resolve-aio-extension", "check-upgrade-path", "resolve-aio", "resolve-extensions", "update-extensions",
    "deploy-release-resources",
]
DECLARATION = re.compile(r"^resource \w+ '([\w./]+)@([\w.-]+)'( existing)?", re.MULTILINE)
MODULE = re.compile(r"^module \w+ '([^']+)'", re.MULTILINE)


def _declared_reads(template: Path) -> list[tuple[str, str]]:
    """The resource types and API versions a template and its modules declare as `existing`, from
    the Bicep source, since a compiled template can inline a read into `reference()`."""
    text = template.read_text(encoding="utf-8")
    reads = []
    for kind, api, existing in DECLARATION.findall(text):
        assert existing, f"{template.name} declares a write of {kind}"
        reads.append((kind, api))
    for module in MODULE.findall(text):
        reads += _declared_reads((template.parent / module).resolve())
    return reads



def _compiled(template: Path) -> dict:
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(template), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _writes(template: dict) -> list[str]:
    """Resource types a compiled template would write, following nested module deployments."""
    resources = template.get("resources", [])
    resources = list(resources.values()) if isinstance(resources, dict) else resources
    found = []
    for resource in resources:
        if resource.get("existing") is True:
            continue
        if resource["type"] == "Microsoft.Resources/deployments":
            found += _writes(resource["properties"]["template"])
            continue
        found.append(resource["type"])
    return found


def _output_values(template: dict) -> list[str]:
    """Output expressions of a compiled template and its nested module deployments."""
    found = [str(output.get("value", "")) for output in template.get("outputs", {}).values()]
    resources = template.get("resources", [])
    for resource in resources.values() if isinstance(resources, dict) else resources:
        if resource["type"] == "Microsoft.Resources/deployments":
            found += _output_values(resource["properties"]["template"])
    return found


class TestPlacement:
    def test_the_check_decides_after_the_reads_and_before_any_write(self, workspace):
        from siteops.models import Manifest

        path = workspace / "manifests" / "aio-upgrade" / "manifest.yaml"
        assert [step.name for step in Manifest.from_file(path, workspace_root=workspace).steps] == UPGRADE_STEPS
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert manifest["requiredFeatures"] == ["step-reports/v1"]
        assert next(step for step in manifest["steps"] if step.get("name") == "check-upgrade-path") == {
            "name": "check-upgrade-path",
            "template": CHECK,
            "scope": "resourceGroup",
            "parameters": ["parameters/inputs/aio-upgrade-check-upgrade-path.yaml"],
            "reports": {"warnings": "warnings"},
        }

    def test_the_steps_before_the_check_only_read(self, workspace):
        from siteops.models import Manifest

        steps = Manifest.from_file(workspace / "manifests" / "aio-upgrade" / "manifest.yaml", workspace_root=workspace).steps
        before = steps[:[step.name for step in steps].index("check-upgrade-path")]
        assert [step.name for step in before] == ["resolve-aio-extension"]
        for step in before:
            assert _writes(_compiled(workspace / step.template)) == [], step.name

    def test_the_check_needs_no_read_at_the_target_api_version(self, workspace):
        """The identity read takes no API version from the AIO release, so a read that the target's
        API generation cannot serve comes after the decision. It reads the instance and its broker at
        IDENTITY_API, and no dependency extension."""
        allowed = _compiled(workspace / "templates" / "aio" / "resolve-aio.bicep")["parameters"]["aioApiVersion"]
        assert sorted(allowed["allowedValues"]) == sorted(IDENTITY_API_DECIDED_FOR), (
            "resolve-aio accepts another AIO API version. Decide the identity read's API version again, "
            "as IDENTITY_API explains."
        )
        assert set(_compiled(workspace / IDENTITY_TEMPLATE)["parameters"]) == {"aioInstanceName"}
        reads = _declared_reads(workspace / IDENTITY_TEMPLATE)
        assert sorted(reads) == [
            ("Microsoft.ExtendedLocation/customLocations", "2021-08-31-preview"),
            ("Microsoft.IoTOperations/instances", IDENTITY_API),
            ("Microsoft.IoTOperations/instances/brokers", IDENTITY_API),
            ("Microsoft.Kubernetes/connectedClusters", "2024-07-15-preview"),
            ("Microsoft.KubernetesConfiguration/extensions", "2023-05-01"),
        ]

    def test_both_extension_reads_return_one_snapshot_shape(self, workspace):
        for template in (IDENTITY_TEMPLATE, UPGRADE / "resolve-extensions.bicep"):
            values = _output_values(_compiled(workspace / template))
            assert any("aioExtensionSnapshot(" in value for value in values), template

    def test_the_check_reads_nothing_itself(self, workspace):
        template = _compiled(workspace / CHECK)
        assert _writes(template) == [] and not template.get("resources")
        assert set(template["parameters"]) == {"aio", "identity", "broker", "aioVersion", "aioTrain", "aioReleaseNotices"}
        assert {name: output["type"] for name, output in template["outputs"].items()} == {
            "status": "string", "installedVersion": "string", "targetVersion": "string", "targetTrain": "string",
            "warnings": "array",
        }

    def test_the_check_and_the_writer_share_the_snapshot_and_the_target(self, workspace):
        inputs = workspace / "parameters" / "inputs"
        assert yaml.safe_load((inputs / "aio-upgrade-check-upgrade-path.yaml").read_text(encoding="utf-8")) == {
            "aio": "{{ steps.resolve-aio-extension.outputs.aio }}",
            "identity": "{{ steps.resolve-aio-extension.outputs.identity }}",
            "broker": "{{ steps.resolve-aio-extension.outputs.broker }}",
        }
        writer = yaml.safe_load((inputs / "aio-upgrade-update-extensions.yaml").read_text(encoding="utf-8"))
        assert writer["connectedClusterName"] == "{{ steps.resolve-aio-extension.outputs.connectedClusterName }}"
        assert writer["aio"] == "{{ steps.resolve-aio-extension.outputs.aio }}"
        for name, output in (("aioVersion", "targetVersion"), ("aioTrain", "targetTrain"),
                             ("checkedAioVersion", "targetVersion"), ("checkedAioTrain", "targetTrain")):
            assert writer[name] == f"{{{{ steps.check-upgrade-path.outputs.{output} }}}}", name
        assert writer["pathCheckWarnings"] == "{{ steps.check-upgrade-path.outputs.warnings }}"
        # The dependency extensions are read at the cluster that the check verified, and the release resources
        # are written through the custom location that it verified.
        dependencies = yaml.safe_load((inputs / "aio-upgrade-resolve-extensions.yaml").read_text(encoding="utf-8"))
        for name in ("connectedClusterName", "connectedClusterResourceId"):
            assert dependencies[name] == f"{{{{ steps.resolve-aio-extension.outputs.{name} }}}}", name
        assert "resolvedClusterResourceId" not in dependencies
        release = yaml.safe_load((inputs / "aio-upgrade-deploy-release-resources.yaml").read_text(encoding="utf-8"))
        assert release["customLocationId"] == "{{ steps.resolve-aio-extension.outputs.identity.customLocationId }}"
        manifest = yaml.safe_load((workspace / "manifests" / "aio-upgrade" / "manifest.yaml").read_text(encoding="utf-8"))
        assert next(step for step in manifest["steps"] if step.get("name") == "update-extensions")["reports"] == {
            "warnings": "warnings",
        }

    def test_the_check_reports_its_decision_and_the_target_it_checked(self, templates):
        cases = {
            "pending": ({"aio": _writer("1.4.112", "1.2.189")["aio"], "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "1.4.112",
                         "aioTrain": "stable"}, {
                "status": "supported", "installedVersion": "1.2.189", "targetVersion": "1.4.112",
                "targetTrain": "stable", "warnings": [{"message": PENDING}],
            }),
            "kept": ({"aio": _writer("1.4.112")["aio"], "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "", "aioTrain": ""}, {
                "status": "unchanged", "installedVersion": "1.4.112", "targetVersion": "1.4.112",
                "targetTrain": "stable", "warnings": [],
            }),
        }
        for name, (parameters, outputs) in cases.items():
            document = _snapshot_document(templates, f"check-{name}", CHECK, parameters)
            assert document["predictedResources"] == []
            assert document["outputs"] == outputs, name

    def test_the_check_refuses_with_the_reason(self, templates):
        result = _snapshot(templates, "check-downgrade", CHECK, {
            "aio": _writer("1.4.112")["aio"], "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "1.4.73", "aioTrain": "stable",
        })
        assert result.returncode != 0
        assert f"AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. {DOWNGRADE}" in result.stderr


class TestBroker:
    """check-upgrade-path refuses a change to another AIO version when the default broker runs a single
    backend replica, which cannot upgrade, and warns when it cannot read the factor."""

    @pytest.mark.parametrize(("requested", "installed", "target", "train", "message"), [
        pytest.param("1.4.73", None, "1.4.112", "stable", SINGLE_REPLICA, id="supported-move"),
        pytest.param("1.4.112", "1.2.189", "1.4.112", "stable", f"{PENDING} {SINGLE_REPLICA}", id="incomplete-change"),
        pytest.param("1.4.112", None, "1.4.73", "stable", SINGLE_REPLICA, id="before-a-downgrade-refusal"),
        pytest.param("1.2.189", None, "1.5.45", "stable", SINGLE_REPLICA, id="before-next-hop-advice"),
        pytest.param("1.1.69", None, "1.4.112", "stable", SINGLE_REPLICA, id="before-the-oldest-source-refusal"),
        pytest.param("1.4.112", "1.4.73", "1.4.73", "stable",
                     "An earlier change to AIO 1.4.112 did not complete, and the instance still runs AIO 1.4.73. "
                     f"{SINGLE_REPLICA}", id="replacing-a-pending-request"),
        pytest.param("1.4.112", None, "1.4.112", "integration", SINGLE_REPLICA, id="same-version-on-another-train"),
    ])
    def test_a_single_replica_broker_stops_a_move_before_any_write(self, templates, requested, installed, target,
                                                                    train, message):
        name = f"check-single-{requested}-{installed}-{target}-{train}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer(requested, installed)["aio"], "identity": IDENTITY, "broker": SINGLE, "aioVersion": target,
            "aioTrain": train,
        })
        assert result.returncode != 0
        assert message in result.stderr
        assert "first." not in result.stderr and DOWNGRADE not in result.stderr
        assert "aio-upgrade supports AIO 1.2 and later" not in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    @pytest.mark.parametrize(("requested", "installed", "target", "train", "message"), [
        pytest.param("1.4.73", None, "latest", "stable", _invalid_target("latest"), id="invalid-version"),
        pytest.param("1.4.73", None, "1.6.0-preview.60", "stable",
                     f"The target AIO 1.6.0-preview.60 is a preview version, but the target train is stable. {PAIR}",
                     id="incoherent-pair"),
        pytest.param("1.4.112", "1.2.189", "", "", f"{PENDING} {NO_TARGET}", id="no-target-over-a-pending-change"),
    ])
    def test_a_target_problem_is_reported_before_the_broker(self, templates, requested, installed, target, train,
                                                           message):
        """An invalid or incoherent target names no usable version, so reinstall advice does not fit."""
        name = f"check-target-first-{len(message)}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer(requested, installed)["aio"], "identity": IDENTITY, "broker": SINGLE, "aioVersion": target,
            "aioTrain": train,
        })
        assert result.returncode != 0
        assert message in result.stderr
        assert SINGLE_REPLICA not in result.stderr

    @pytest.mark.parametrize("factor", [2, 5])
    def test_a_replicated_broker_lets_the_move_through(self, templates, factor):
        outputs = _snapshot_document(templates, f"check-replicated-{factor}", CHECK, {
            "aio": _writer("1.4.73")["aio"], "identity": IDENTITY, "broker": {"name": "default", "redundancyFactor": factor},
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })["outputs"]
        assert (outputs["status"], outputs["warnings"]) == ("supported", [])

    @pytest.mark.parametrize("broker", [
        pytest.param({"name": "default", "redundancyFactor": None}, id="no-factor"),
        pytest.param({}, id="no-broker"),
    ])
    def test_an_unreadable_factor_warns(self, templates, broker):
        """A broker that the read returns without a factor warns on a version change. A failed broker read fails
        resolve-aio-extension before the check, which no snapshot here can show."""
        outputs = _snapshot_document(templates, f"check-unread-{len(broker)}", CHECK, {
            "aio": _writer("1.4.73")["aio"], "identity": IDENTITY, "broker": broker, "aioVersion": "1.4.112", "aioTrain": "stable",
        })["outputs"]
        assert (outputs["status"], outputs["warnings"]) == ("supported", [{"message": FACTOR_UNREAD}])

    def test_an_unreadable_factor_warns_when_a_pending_request_is_replaced(self, templates):
        outputs = _snapshot_document(templates, "check-unread-pending", CHECK, {
            "aio": _writer("1.4.112", "1.4.73")["aio"], "identity": IDENTITY, "broker": {}, "aioVersion": "1.4.73",
            "aioTrain": "stable",
        })["outputs"]
        pending = "An earlier change to AIO 1.4.112 did not complete, and the instance still runs AIO 1.4.73."
        assert outputs["warnings"] == [{"message": pending}, {"message": FACTOR_UNREAD}]

    @pytest.mark.parametrize("requested", ["1.4.112", ""], ids=["requested", "no-request"])
    @pytest.mark.parametrize("broker", [SINGLE, {}], ids=["single-replica", "unread"])
    def test_a_settled_rerun_at_the_same_version_and_train_upgrades_no_broker(self, templates, broker, requested):
        outputs = _snapshot_document(templates, f"check-rerun-{len(broker)}-{requested or 'none'}", CHECK, {
            "aio": _writer(requested, "1.4.112")["aio"], "identity": IDENTITY, "broker": broker, "aioVersion": "1.4.112",
            "aioTrain": "Stable",
        })["outputs"]
        assert (outputs["status"], outputs["warnings"]) == ("unchanged", [])

def _with(**changes) -> dict:
    return {**IDENTITY, **changes}


class TestIdentity:
    """check-upgrade-path refuses before any write unless the extension that resolve-aio-extension read
    is the instance's own: full IDs compared without regard to case, as ARM compares them."""

    @pytest.mark.parametrize(("identity", "message"), [
        pytest.param(
            _with(hostResourceId=f"{OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc"),
            f"The custom location's Arc cluster is {OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc, "
            f"which is not {CLUSTER} in the Site's subscription and resource group. {SUPPORTED_IDENTITY}",
            id="same-cluster-name-in-another-resource-group",
        ),
        pytest.param(
            _with(clusterExtensionIds=[f"{EXTENSIONS}/azure-iot-operations-stale", f"{EXTENSIONS}/azure-secret-store"]),
            f"The custom location {LOCATION} does not list the AIO extension {EXTENSIONS}/azure-iot-operations-abcde "
            f"among its cluster extensions. {SUPPORTED_IDENTITY}",
            id="stale-member-id",
        ),
        pytest.param(
            _with(customLocationId=f"{OTHER_SCOPE}/Microsoft.ExtendedLocation/customLocations/plant-location"),
            f"The instance's custom location is {OTHER_SCOPE}/Microsoft.ExtendedLocation/customLocations/plant-location, "
            f"which is not {LOCATION} in the Site's subscription and resource group. {SUPPORTED_IDENTITY}",
            id="custom-location-in-another-resource-group",
        ),
        pytest.param(
            _with(extensionId=f"{SITE_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc-2/providers/"
                              "Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abcde"),
            f"The AIO extension {SITE_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc-2/providers/"
            f"Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abcde is not an extension of the "
            f"cluster {CLUSTER}. {SUPPORTED_IDENTITY}",
            id="extension-of-another-cluster",
        ),
        pytest.param(
            _with(extensionType="microsoft.azure.secretstore"),
            f"The extension {EXTENSIONS}/azure-iot-operations-abcde has the type microsoft.azure.secretstore, not "
            f"microsoft.iotoperations. {SUPPORTED_IDENTITY}",
            id="another-extension-type",
        ),
    ])
    def test_another_resource_than_the_instances_own_is_refused_before_any_write(self, templates, identity, message):
        name = f"check-identity-{len(message)}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer("1.4.73")["aio"], "identity": identity, "broker": REPLICATED,
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })
        assert result.returncode != 0
        assert message in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    def test_ids_that_differ_only_in_case_name_the_same_resources(self, templates):
        identity = _with(
            hostResourceId=CLUSTER.replace("rg-plant", "RG-PLANT"), customLocationId=LOCATION.upper(),
            clusterExtensionIds=[f"{EXTENSIONS}/AZURE-IOT-OPERATIONS-ABCDE".replace("rg-plant", "Rg-Plant")],
            extensionType="Microsoft.IoTOperations",
        )
        outputs = _snapshot_document(templates, "check-identity-case", CHECK, {
            "aio": _writer("1.4.73")["aio"], "identity": identity, "broker": REPLICATED,
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })["outputs"]
        assert (outputs["status"], outputs["warnings"]) == ("supported", [])

    def test_the_identity_refusal_comes_before_every_other(self, templates):
        result = _snapshot(templates, "check-identity-first", CHECK, {
            "aio": _writer("1.4.112")["aio"], "broker": SINGLE, "aioVersion": "1.4.73", "aioTrain": "stable",
            "identity": _with(hostResourceId=f"{OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc"),
        })
        assert result.returncode != 0
        assert "The custom location's Arc cluster is" in result.stderr
        assert SINGLE_REPLICA not in result.stderr and DOWNGRADE not in result.stderr

    def test_the_resolver_reads_nothing_outside_the_sites_resource_group(self, workspace):
        """resolve-aio-extension refuses before it reads a custom location or cluster that an ID names
        outside the Site's subscription and resource group, or whose ID is malformed, through the shared
        siteResourceProblem, so it never reads one with the same name there, and reports every full ID
        that the check compares."""
        source = (workspace / IDENTITY_TEMPLATE).read_text(encoding="utf-8")
        assert re.search(r"var locationOutsideSite = siteResourceProblem\(\s*'instance\\'s custom location',\s*"
                         r"customLocationId,\s*'Microsoft\.ExtendedLocation/customLocations',", source)
        assert re.search(r"var hostOutsideSite = siteResourceProblem\(\s*'custom location\\'s Arc cluster',\s*"
                         r"hostResourceId,\s*'Microsoft\.Kubernetes/connectedClusters',", source)
        assert re.search(r"customLocationResourceId: empty\(locationOutsideSite\)\s*\?\s*"
                         r"customLocationId\s*:\s*fail\(locationOutsideSite\)", source)
        assert re.search(r"connectedClusterName: empty\(hostOutsideSite\)\s*\?\s*last\(split\(hostResourceId, '/'\)\)"
                         r"\s*:\s*fail\(hostOutsideSite\)", source)
        identity = next(
            value for value in _output_values(_compiled(workspace / IDENTITY_TEMPLATE)) if "hostResourceId" in value
        )
        for key in IDENTITY:
            assert f"'{key}'" in identity, key
        location = (workspace / "templates" / "common" / "modules" / "resolve-custom-location.bicep").read_text(
            encoding="utf-8")
        assert "output clusterExtensionIds array = customLocation.properties.?clusterExtensionIds ?? []" in location

    @pytest.mark.parametrize(("name", "answer", "host", "problem"), [
        ("no-location", {}, CLUSTER, ("instance's custom location", "", "Microsoft.ExtendedLocation/customLocations")),
        ("unnamed-location", {"extendedLocation": {"type": "CustomLocation"}}, CLUSTER,
         ("instance's custom location", "", "Microsoft.ExtendedLocation/customLocations")),
        ("subscription-name", {"extendedLocation": {"name": LOCATION.replace(SITE_SCOPE.split("/")[2], "Production")}},
         CLUSTER, ("instance's custom location", LOCATION.replace(SITE_SCOPE.split("/")[2], "Production"),
                   "Microsoft.ExtendedLocation/customLocations")),
        ("no-cluster", {"extendedLocation": {"name": LOCATION}}, "",
         ("custom location's Arc cluster", "", "Microsoft.Kubernetes/connectedClusters")),
        ("complete", {"extendedLocation": {"name": LOCATION}}, CLUSTER, None),
    ], ids=["no-location", "unnamed-location", "subscription-name", "no-cluster", "complete"])
    def test_a_missing_or_malformed_id_is_refused_with_its_owner_and_form(self, templates, name, answer, host, problem):
        """The step evaluates its own expressions on the instance that the read answers and on the cluster ID that the
        custom location names, which resolve-custom-location gives as empty when it names none."""
        source = _given_reads((templates / IDENTITY_TEMPLATE).read_text(encoding="utf-8"), "instance", "broker")
        read = "var hostResourceId = customLocation.outputs.hostResourceId\n"
        assert source.count(read) == 1
        (templates / UPGRADE / "given-identity.bicep").write_text(source.replace(read, "param hostResourceId string\n"),
                                                                  encoding="utf-8")
        (templates / f"identity-{name}.bicepparam").write_text("\n".join([
            f"using '{(UPGRADE / 'given-identity.bicep').as_posix()}'", "param aioInstanceName = 'plant-aio'",
            f"param hostResourceId = {_bicep(host)}", "param broker = { name: 'default', properties: {} }",
            f"param instance = {_bicep({'id': IDENTITY['instanceId'], **answer})}",
        ]) + "\n", encoding="utf-8")
        result = subprocess.run(
            [az_path(), "bicep", "snapshot", "--file", str(templates / f"identity-{name}.bicepparam"),
             "--subscription-id", SITE_SCOPE.split("/")[2], "--resource-group", "rg-plant"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=templates,
        )
        if problem is None:
            assert result.returncode == 0, result.stderr
            return
        owner, value, kind = problem
        assert result.returncode != 0
        assert (f"The {owner} ID '{value}' does not have the form /subscriptions/<subscription-ID>/resourceGroups/<group>/"
                f"providers/{kind}/<name>, so Site Ops stopped this Site before reading it, and no later step ran."
                ) in " ".join(result.stderr.split())

def _writer(requested: str, installed: str | None = None, *, train: str = "stable", state: str | None = "Succeeded",
            **target) -> dict:
    """update-extensions parameters for an AIO extension that requests one version and runs another,
    the same one by default, in a settled provisioning state. A state of None leaves the field out."""
    snapshot = {"configurationSettings": {}, "identity": {"type": "None"}, "releaseTrain": "stable"}
    settled = {} if state is None else {"provisioningState": state}
    return {
        "connectedClusterName": "plant-arc",
        "aio": {**snapshot, "name": "azure-iot-operations-abcde", "extensionType": "microsoft.iotoperations",
                "version": requested, "currentVersion": requested if installed is None else installed,
                "releaseTrain": train, "releaseNamespace": "azure-iot-operations", "extensionSuffix": "abcde",
                **settled},
        "secretStore": {**snapshot, "name": "azure-secret-store", "extensionType": "microsoft.azure.secretstore",
                        "version": "1.5.3"},
        "certManager": {**snapshot, "name": "cert-manager", "extensionType": "microsoft.certmanagement",
                        "version": "1.1.2"},
        "enableCertManager": True,
        "aioApiVersion": "2026-07-01",
        **target,
    }


class TestWriter:
    TEMPLATE = str(UPGRADE / "update-extensions.bicep").replace("\\", "/")

    @pytest.mark.parametrize(("installed", "target"), [
        pytest.param("1.4.73", {"aioVersion": "1.4.112", "aioTrain": "stable"}, id="supported"),
        pytest.param("1.4.112", {"aioVersion": "1.4.112", "aioTrain": "stable"}, id="rerun"),
        pytest.param("1.4.112", {}, id="preserve-installed"),
        pytest.param("1.4.112", {"aioVersion": "1.4.150", "aioTrain": "stable"}, id="unlisted-override"),
        pytest.param("1.4.112", {"aioVersion": "", "aioTrain": ""}, id="empty-overrides"),
        pytest.param("1.4.73", {"aioVersion": "1.4.112", "aioTrain": ""}, id="empty-train"),
    ])
    def test_an_allowed_target_writes_every_extension(self, templates, installed, target):
        name = f"writer-{installed}-{target.get('aioVersion', 'kept') or 'empty'}-{target.get('aioTrain', 'kept') or 'empty'}"
        document = _snapshot_document(templates, name, self.TEMPLATE, _writer(installed, **target))
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions == {"azure-iot-operations-abcde": target.get("aioVersion") or installed,
                            "azure-secret-store": "1.5.3", "cert-manager": "1.1.2"}

    def test_the_extensions_update_in_installation_order(self, workspace):
        """cert-manager when the step updates it, then the secret store, then AIO. ARM orders the
        writes of one deployment only by dependsOn, and a skipped cert-manager satisfies its
        dependents."""
        resources = _compiled(workspace / self.TEMPLATE)["resources"]
        writes = {name: resource for name, resource in resources.items() if not resource.get("existing")}

        def after(name: str) -> set[str]:
            return {found for dependency in writes[name].get("dependsOn", []) for found in {dependency} | after(dependency)}

        order = ["certManagerExtensionUpdate", "secretStoreExtensionUpdate", "aioExtensionUpdate"]
        assert sorted(writes) == sorted(order)
        assert [after(name) for name in order] == [set(), set(order[:1]), set(order[:2])]
        assert writes[order[0]]["condition"] == "[parameters('enableCertManager')]"

    def test_a_refused_target_writes_nothing(self, templates):
        result = _snapshot(templates, "writer-downgrade", self.TEMPLATE, _writer(
            "1.4.112", aioVersion="1.4.73", aioTrain="stable",
        ))
        assert result.returncode != 0
        assert "AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112." in result.stderr
        assert not (templates / "writer-downgrade.snapshot.json").exists()

    @pytest.mark.parametrize("requested", [
        pytest.param("1.4.112", id="settled"),
        pytest.param("", id="no-requested-version"),
    ])
    def test_an_empty_target_keeps_the_installed_version(self, templates, requested):
        document = _snapshot_document(templates, f"writer-keep-{requested or 'none'}", self.TEMPLATE,
                                      _writer(requested, "1.4.112"))
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions["azure-iot-operations-abcde"] == "1.4.112"

    def test_a_2610_upgrade_keeps_other_settings_and_applies_the_release_and_site_settings(self, templates):
        release = _releases()["2610"]
        site = {"connectors.values.image.registry": "registry.contoso.example"}
        pre = {
            "operator.setting": "kept",
            "connectors.image.tag": "1.5.19",
            "connectors.values.securityPki.applicationUri": "urn:operator",
        }
        parameters = _writer(
            "1.5.41", aioVersion=release["aioVersion"], aioTrain=release["aioTrain"],
            aioApiVersion=release["aioApiVersion"], aioReleaseConfiguration=release["aioReleaseConfiguration"],
            aioConfigurationOverrides=site,
        )
        parameters["aio"]["configurationSettings"] = pre
        document = _snapshot_document(templates, "writer-2610", self.TEMPLATE, parameters)
        (aio,) = [item for item in document["predictedResources"] if item["name"] == "azure-iot-operations-abcde"]
        post = aio["properties"]["configurationSettings"]
        assert aio["properties"]["version"] == "1.5.45"
        assert (post["operator.setting"], post["connectors.image.tag"], post["connectors.values.image.registry"]) == (
            "kept", "1.5.22", "registry.contoso.example",
        )
        extension = release["aioReleaseConfiguration"]["extension"]
        assert_settings_after_update(
            name="plant", component="AIO", pre=pre, post=post,
            applied=release_and_site_settings(extension["configurationOverrides"], site),
            added_when_missing=derived_aio_settings(release["aioApiVersion"], extension),
        )

    @pytest.mark.parametrize(("requested", "installed", "message"), [
        pytest.param("1.4.112", "1.2.189", f"{PENDING} {NO_TARGET}", id="incomplete-change"),
        pytest.param("1.4.112", "", NO_TARGET_UNREADABLE, id="unreadable"),
        pytest.param("", "", NO_TARGET_UNREADABLE, id="nothing-to-keep"),
    ])
    def test_an_empty_target_without_a_settled_installed_version_writes_nothing(
        self, templates, requested, installed, message,
    ):
        name = f"writer-no-target-{requested or 'none'}-{installed or 'none'}"
        result = _snapshot(templates, name, self.TEMPLATE, _writer(requested, installed))
        assert result.returncode != 0
        assert message in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    def test_an_incomplete_change_is_refused_from_the_installed_version(self, templates):
        result = _snapshot(templates, "writer-incomplete", self.TEMPLATE, _writer(
            "1.4.112", "1.1.69", aioVersion="1.4.112", aioTrain="stable",
        ))
        assert result.returncode != 0
        assert ("An earlier change to AIO 1.4.112 did not complete, and the instance still runs AIO 1.1.69. "
                f"{_too_old('1.1.69')}") in result.stderr
        assert not (templates / "writer-incomplete.snapshot.json").exists()

    def test_an_incomplete_move_to_preview_writes_nothing(self, templates):
        result = _snapshot(templates, "writer-train-record", self.TEMPLATE, _writer(
            "1.6.0-preview.60", "1.5.45", train="preview", aioVersion="1.6.0-preview.60", aioTrain="preview",
        ))
        assert result.returncode != 0
        assert (f"The AIO extension records the preview train, but the installed AIO 1.5.45 is a GA version. "
                f"{RECORD}") in result.stderr
        assert not (templates / "writer-train-record.snapshot.json").exists()

    @pytest.mark.parametrize(("installed", "train", "target", "message"), [
        pytest.param("1.4.112", "", {"aioVersion": "1.4.73", "aioTrain": "stable"},
                     f"AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. {DOWNGRADE}",
                     id="downgrade-without-a-recorded-train"),
        pytest.param("1.4.73", "stable", {"aioVersion": "1.6.0-preview.60", "aioTrain": "integration"},
                     _move("1.4.73", "GA", "AIO 1.6.0-preview.60", "preview"), id="preview-on-an-unknown-train"),
        pytest.param("", "stable", {"aioVersion": "1.6.0-preview.60", "aioTrain": "stable"},
                     f"The target AIO 1.6.0-preview.60 is a preview version, but the target train is stable. {PAIR}",
                     id="incoherent-target-over-an-unread-source"),
        pytest.param("1.4.73", "stable", {"aioVersion": "1.4.112-preview.01", "aioTrain": "preview"},
                     _invalid_target("1.4.112-preview.01"), id="invalid-target"),
    ])
    def test_a_knowable_refusal_writes_nothing(self, templates, installed, train, target, message):
        name = f"writer-knowable-{len(message)}"
        result = _snapshot(templates, name, self.TEMPLATE, _writer(installed or "1.4.112", installed, train=train, **target))
        assert result.returncode != 0
        assert message in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    @pytest.mark.parametrize(("label", "installed", "reported", "expected"), [
        pytest.param("deferred", "1.2.189", None, [{"message": PENDING}], id="check-deferred"),
        pytest.param("same", "1.2.189", [{"message": PENDING}], [], id="check-reported-it"),
        pytest.param("other", "1.2.189", [{"message": UNREADABLE}], [{"message": PENDING}], id="check-saw-otherwise"),
        pytest.param("unreadable", "", None, [{"message": UNREADABLE}], id="writer-only-unreadable"),
    ])
    def test_the_writer_reports_only_warnings_the_check_did_not(self, templates, label, installed, reported, expected):
        parameters = _writer("1.4.112", installed, aioVersion="1.4.112", aioTrain="stable")
        if reported is not None:
            parameters["pathCheckWarnings"] = reported
        document = _snapshot_document(templates, f"writer-warnings-{label}", self.TEMPLATE, parameters)
        assert document["outputs"]["warnings"] == expected
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions["azure-iot-operations-abcde"] == "1.4.112"

    def test_a_build_of_a_listed_release_is_an_unlisted_target(self, templates):
        document = _snapshot_document(templates, "writer-build", self.TEMPLATE, _writer(
            "1.4.73", aioVersion="1.4.112+support.1", aioTrain="stable",
        ))
        assert document["outputs"]["warnings"] == [{"message": _unlisted("1.4.112+support.1", "stable", "1.4.73")}]
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions["azure-iot-operations-abcde"] == "1.4.112+support.1"

    @pytest.mark.parametrize(("installed", "checked", "target", "message"), [
        pytest.param("1.4.73", "1.4.73", {"aioVersion": "1.4.112", "aioTrain": "stable"},
                     _unchecked_target("1.4.112", "stable", "1.4.73", "stable"), id="to-a-move-the-check-allows"),
        pytest.param("1.4.112", "1.4.112", {"aioVersion": "1.4.73", "aioTrain": "stable"},
                     _unchecked_target("1.4.73", "stable", "1.4.112", "stable"), id="to-a-move-the-check-refuses"),
        pytest.param("1.4.112", "1.4.112", {"aioVersion": "1.4.112", "aioTrain": "preview"},
                     _unchecked_target("1.4.112", "preview", "1.4.112", "stable"), id="to-another-train"),
        pytest.param("1.4.73", "1.4.112", {"aioVersion": "", "aioTrain": ""},
                     _unchecked_target("1.4.73", "stable", "1.4.112", "stable"), id="to-the-installed-version"),
    ])
    def test_a_target_other_than_the_checked_one_writes_nothing(self, templates, installed, checked, target, message):
        """A parameter file on update-extensions that outranks the checked target stops the step,
        whether the decision would allow its target or not."""
        name = f"writer-unchecked-{installed}-{checked}-{target['aioVersion'] or 'empty'}-{target['aioTrain'] or 'empty'}"
        result = _snapshot(templates, name, self.TEMPLATE, _writer(
            installed, checkedAioVersion=checked, checkedAioTrain="stable", **target,
        ))
        assert result.returncode != 0
        assert message in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    def test_the_checked_target_is_written(self, templates):
        document = _snapshot_document(templates, "writer-checked", self.TEMPLATE, _writer(
            "1.4.73", aioVersion="1.4.112", aioTrain="Stable", checkedAioVersion="1.4.112", checkedAioTrain="stable",
        ))
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions["azure-iot-operations-abcde"] == "1.4.112"
        assert document["outputs"]["warnings"] == []


def test_the_target_override_entry_leads_with_what_the_check_protects():
    guide = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8").split())
    entry = guide.split("- `update-extensions would apply AIO`: ", 1)[1]
    assert entry.startswith("every AIO version change that `aio-upgrade` makes now passes its upgrade path check"), entry[:120]


def test_the_snapshot_after_the_update_mirrors_the_snapshot_before_it(workspace):
    """update-extensions reports the AIO extension after its PUT in the same fields as the snapshot that
    resolve-aio-extension and resolve-extensions read, so a caller compares the two field by field."""
    source = (workspace / UPGRADE / "extension-snapshots.bicep").read_text(encoding="utf-8").replace("\r\n", "\n")
    body = source.split("func aioExtensionSnapshot(", 1)[1].split("\n}\n", 1)[0]
    before = set(re.findall(r"^  (\w+):", body, re.MULTILINE))
    after = _compiled(workspace / TestWriter.TEMPLATE)["outputs"]["aioPostUpdate"]["value"]
    assert before and set(after) == before, sorted(before ^ set(after))


class TestOldestSource:
    """aio-upgrade starts at AIO 1.2. A GA source older than that needs the one time migrations that the
    AIO CLI runs, so it is refused for every target, a settled rerun at its own version included."""

    @pytest.mark.parametrize("installed", ["1.1.69", "1.1.59"])
    def test_an_aio_1_1_source_is_refused_for_every_target(self, templates, installed):
        targets = [(row["version"], row["train"]) for row in _table()["releases"].values()]
        targets += [("", ""), (installed, "stable"), ("1.4.150", "stable"), ("1.0.34", "stable"),
                    ("1.6.0-preview.60", "preview")]
        cases = [(installed, "stable", installed, version, train) for version, train in targets]
        cases.append((installed, "stable", "", "", ""))
        decisions = _decide(templates, f"oldest-{installed}", cases, raw=True)
        for case, decision in zip(cases, decisions, strict=True):
            assert decision == {
                "status": "refused", "message": _too_old(installed), "nextHop": "2606", "warnings": [],
            }, case

    def test_aio_1_2_is_the_oldest_source(self, templates):
        cases = {
            ("1.2.112", "stable", "1.2.112", "", ""): "unchanged",
            ("1.2.112", "stable", "1.2.112", "1.2.112", "stable"): "unchanged",
            ("1.2.112", "stable", "1.2.112", "1.4.112", "stable"): "supported",
            ("1.2.112", "stable", "1.2.112", "1.4.150", "stable"): "unverified",
        }
        decisions = _decide(templates, "oldest-1.2", list(cases), raw=True)
        assert [decision["status"] for decision in decisions] == list(cases.values())

    @pytest.mark.parametrize("guide", [
        "docs/migrating.md", "docs/aio-releases.md", "plugins/siteops/skills/upgrade-aio/SKILL.md",
        "workspaces/iot-operations/manifests/aio-upgrade/README.md",
    ])
    def test_every_guide_offers_the_aio_cli_route_only_for_a_listed_aio_1_1_version(self, guide):
        """The refusal names the AIO CLI route only when that release lists the installed version, so the
        guides qualify the route the same way and send any other version to Microsoft's paths."""
        release = _table()["oldestSource"]["upgradeWith"]["release"]
        text = " ".join((WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").replace("`", "").split())
        assert f"When AIO release {release} lists the instance's exact version" in text, guide

    @pytest.mark.parametrize(("name", "change"), [
        ("no-oldest-source", lambda table: table.pop("oldestSource")),
        ("no-version", lambda table: table["oldestSource"].pop("version")),
        ("unreadable-version", lambda table: table["oldestSource"].update(version="1.2")),
        ("no-upgrade-with", lambda table: table["oldestSource"].pop("upgradeWith")),
        ("empty-release", lambda table: table["oldestSource"]["upgradeWith"].update(release="")),
        ("no-aio-cli", lambda table: table["oldestSource"]["upgradeWith"].pop("aioCli")),
        ("no-releases", lambda table: table.pop("releases")),
    ])
    def test_data_without_a_complete_oldest_source_stops_the_decision(self, templates, name, change):
        """The floor keeps an AIO 1.1 source from skipping the migrations that only the AIO CLI runs, so data
        that drops any part of it decides nothing: the source that the floor refuses, an upgrade that the
        table supports and a settled rerun all stop."""
        table = json.loads(json.dumps(_table()))
        change(table)
        target = _table()["releases"]["2606"]["version"]
        cases = [("1.1.69", "stable", target, "stable"), ("1.4.73", "stable", "1.4.112", "stable"),
                 ("1.4.112", "stable", "1.4.112", "stable")]
        decisions = _decide(templates, f"incomplete-{name}", cases, table)
        assert decisions == [{"status": "refused", "message": INCOMPLETE, "nextHop": ""}] * len(cases)

    def test_a_preview_source_keeps_the_preview_rules(self, templates):
        """The floor applies to GA versions. A preview build is never upgraded to GA in place."""
        decisions = _decide(templates, "oldest-preview", [("1.1.0-preview.5", "preview", "1.4.112", "stable")])
        assert decisions == [{
            "status": "refused", "nextHop": "",
            "message": _move("1.1.0-preview.5", "preview", "AIO release 2609 (1.4.112)", "GA"),
        }]

    def test_2606_is_the_newest_release_that_lists_a_source_older_than_aio_1_2(self):
        table = _table()
        assert table["oldestSource"] == {"version": "1.2.0", "upgradeWith": {"release": "2606", "aioCli": "v2.7.0"}}
        older = [name for name, row in table["releases"].items()
                 if any(_version_key(source) < _version_key("1.2.0") for source in _sources(row))]
        assert max(older, key=lambda name: _version_key(table["releases"][name]["version"])) == "2606"
        assert {"1.1.69", "1.1.59"} <= set(_sources(table["releases"]["2606"]))

    def test_the_migration_summary_leads_with_why_the_upgrade_stops(self):
        """The summary row states why aio-upgrade refuses before it gives either path, and names the AIO
        release and CLI version that the upgrade data gives for AIO 1.1."""
        upgrade_with = _table()["oldestSource"]["upgradeWith"]
        guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
        (row,) = [line for line in guide.splitlines() if line.startswith("| Upgrade AIO with `aio-upgrade` |")]
        cell = row.split(" | ")[1]
        why = cell.split(". ")[0]
        assert why.startswith("`aio-upgrade` now stops before any change") and "AIO 1.1" in why, why
        assert f"AIO release {upgrade_with['release']} with AIO CLI {upgrade_with['aioCli']}" in cell
        # A refusal can name no release to take, such as a downgrade or an AIO version that no release lists.
        assert "When the message names an intermediate AIO release" in cell
        assert "the AIO release the message names first" not in cell

    def test_the_guide_gives_the_aio_cli_commands_that_upgrade_an_aio_1_1_instance(self, workspace):
        upgrade_with = _table()["oldestSource"]["upgradeWith"]
        guide = (workspace / "manifests" / "aio-upgrade" / "README.md").read_text(encoding="utf-8")
        assert (f"```bash\naz extension add --upgrade --name azure-iot-ops --version {upgrade_with['aioCli'][1:]}\n"
                "az iot ops ns create --subscription <subscription-ID> --resource-group <resource-group> "
                "--name <namespace>\n"
                "az iot ops upgrade --subscription <subscription-ID> --resource-group <resource-group> "
                "--name <instance> --ns-resource-id <namespace-resource-ID>\n```") in guide.replace("\r\n", "\n")
        prose = " ".join(guide.split())
        assert (f"lists the instance's exact version, upgrade it to {upgrade_with['release']} with AIO CLI "
                f"{upgrade_with['aioCli']}") in prose

    @pytest.mark.parametrize("target", [{}, {"aioVersion": "1.1.69", "aioTrain": "stable"}],
                             ids=["empty-target", "same-version"])
    def test_the_check_and_the_writer_refuse_a_settled_aio_1_1_rerun(self, templates, target):
        name = f"oldest-check-{len(target)}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer("1.1.69")["aio"], "identity": IDENTITY, "broker": REPLICATED,
            "aioVersion": target.get("aioVersion", ""), "aioTrain": target.get("aioTrain", ""),
        })
        assert result.returncode != 0
        assert _too_old("1.1.69") in " ".join(result.stderr.split())
        assert not (templates / f"{name}.snapshot.json").exists()
        name = f"oldest-writer-{len(target)}"
        result = _snapshot(templates, name, TestWriter.TEMPLATE, _writer("1.1.69", **target))
        assert result.returncode != 0
        assert _too_old("1.1.69") in " ".join(result.stderr.split())
        assert not (templates / f"{name}.snapshot.json").exists()


def _unsettled(state: str) -> str:
    if not state:
        return ("The AIO extension 'azure-iot-operations-abcde' reports no provisioning state, so aio-upgrade stopped "
                "before any change. Inspect the extension in Azure, then run aio-upgrade again.")
    return (f"The AIO extension 'azure-iot-operations-abcde' reports provisioning state {state}, so aio-upgrade "
            "stopped before any change. Wait for the change in progress to finish, then run aio-upgrade again.")


class TestSettle:
    """aio-upgrade decides only on an AIO extension whose provisioning state is settled: Succeeded, Failed or
    Canceled. The check and the writer refuse every other state, or none, on the same snapshot."""

    @pytest.mark.parametrize("state", ["Succeeded", "succeeded", "Failed", "Canceled", " Succeeded\t"])
    def test_a_settled_extension_is_decided(self, templates, state):
        outputs = _snapshot_document(templates, f"settle-{state.strip()}-{len(state)}", CHECK, {
            "aio": _writer("1.4.73", state=state)["aio"], "identity": IDENTITY, "broker": REPLICATED,
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })["outputs"]
        assert (outputs["status"], outputs["warnings"]) == ("supported", [])

    @pytest.mark.parametrize("state", ["Creating", "Updating", "Deleting", "Accepted", "", " \t", " Updating "])
    def test_a_change_in_progress_or_no_state_stops_the_check(self, templates, state):
        name = f"settle-check-{state.strip() or 'none'}-{len(state)}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer("1.4.73", state=state)["aio"], "identity": IDENTITY, "broker": REPLICATED,
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })
        assert result.returncode != 0
        assert _unsettled(state.strip()) in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    @pytest.mark.parametrize("state", ["Succeeded", "Updating"])
    def test_a_snapshot_without_a_name_is_checked_by_the_extension_that_identity_names(self, templates, state):
        """The migration guide asks custom content only for provisioningState, so the check names the
        extension from identity.extensionId when the snapshot has no name."""
        aio = {key: value for key, value in _writer("1.4.73", state=state)["aio"].items() if key != "name"}
        parameters = {"aio": aio, "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "1.4.112",
                      "aioTrain": "stable"}
        if state == "Succeeded":
            outputs = _snapshot_document(templates, "settle-unnamed", CHECK, parameters)["outputs"]
            assert outputs["status"] == "supported"
        else:
            result = _snapshot(templates, "settle-unnamed-updating", CHECK, parameters)
            assert result.returncode != 0 and _unsettled(state) in result.stderr, result.stderr

    @pytest.mark.parametrize("name", ["", "  "], ids=["empty", "whitespace"])
    def test_a_snapshot_with_an_empty_name_is_named_by_the_extension_that_identity_names(self, templates, name):
        """An empty name names no extension, so the refusal takes the name from identity.extensionId as it does
        when the snapshot has none."""
        aio = {**_writer("1.4.73", state="Updating")["aio"], "name": name}
        result = _snapshot(templates, f"settle-empty-name-{len(name)}", CHECK, {
            "aio": aio, "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "1.4.112", "aioTrain": "stable",
        })
        assert result.returncode != 0 and _unsettled("Updating") in result.stderr, result.stderr

    @pytest.mark.parametrize("template", [CHECK, TestWriter.TEMPLATE], ids=["check", "writer"])
    def test_a_padded_name_is_named_without_its_whitespace(self, templates, template):
        """Surrounding whitespace is not part of the extension's name, as it is not part of its state, so the
        check and the writer quote the name alone."""
        parameters = _writer("1.4.112", "1.4.73", state="Updating", aioVersion="1.4.112", aioTrain="stable")
        parameters["aio"]["name"] = " azure-iot-operations-abcde\t"
        if template == CHECK:
            parameters = {key: parameters[key] for key in ("aio", "aioVersion", "aioTrain")}
            parameters.update(identity=IDENTITY, broker=REPLICATED)
        name = f"settle-padded-name-{Path(template).stem}"
        result = _snapshot(templates, name, template, parameters)
        assert result.returncode != 0 and _unsettled("Updating") in result.stderr, result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    @pytest.mark.parametrize("guide", [
        "docs/migrating.md", "docs/aio-releases.md", "workspaces/iot-operations/manifests/aio-upgrade/README.md",
    ])
    def test_every_guide_repairs_a_failed_change_with_the_sites_release(self, guide):
        """aio-upgrade always has a target, the Site's AIO release, so a repair needs no other setting."""
        text = " ".join((WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8").replace("`", "").split())
        assert "aio-upgrade again with the Site's AIO release" in text, guide
        for old in ("release explicitly to repair", "explicit target repairs", "target selected explicitly repairs"):
            assert old not in text, (guide, old)

    def test_the_migration_entry_asks_for_one_writer_during_the_upgrade(self):
        guide = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8").split())
        assert ("The check and the extension update decide on the same snapshot of the extension, taken before any "
                "change, so make no other change to the cluster's extensions") in guide
        assert "The check reads the extension once" not in guide

    def test_the_guide_says_the_check_cannot_see_a_later_change(self, workspace):
        """The check and the extension update decide on the same snapshot of the extension. The operation guide
        says that a change starting after that snapshot goes unseen, and asks for no other writer until the
        upgrade finishes."""
        prose = " ".join((workspace / "manifests" / "aio-upgrade" / "README.md").read_text(encoding="utf-8").split())
        assert ("The check stops for a change that is in progress when it reads the extension, not for one that "
                "starts later, so until `aio-upgrade` finishes, make no other change to the cluster's extensions"
                ) in prose

    def test_a_snapshot_without_the_field_stops_the_check_and_the_writer(self, templates):
        result = _snapshot(templates, "settle-check-missing", CHECK, {
            "aio": _writer("1.4.73", state=None)["aio"], "identity": IDENTITY, "broker": REPLICATED,
            "aioVersion": "1.4.112", "aioTrain": "stable",
        })
        assert result.returncode != 0 and _unsettled("") in result.stderr
        result = _snapshot(templates, "settle-writer-missing", TestWriter.TEMPLATE, _writer(
            "1.4.73", state=None, aioVersion="1.4.112", aioTrain="stable",
        ))
        assert result.returncode != 0 and _unsettled("") in result.stderr
        assert not (templates / "settle-writer-missing.snapshot.json").exists()

    def test_the_settle_refusal_follows_the_identity_and_precedes_every_decision(self, templates):
        result = _snapshot(templates, "settle-after-identity", CHECK, {
            "aio": _writer("1.4.73", state="Updating")["aio"], "broker": REPLICATED, "aioVersion": "1.4.112",
            "aioTrain": "stable", "identity": _with(hostResourceId=f"{OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc"),
        })
        assert "The custom location's Arc cluster is" in result.stderr and "provisioning state" not in result.stderr
        for name, parameters in {
            "settle-before-target": {"aioVersion": "latest", "aioTrain": "stable", "broker": REPLICATED},
            "settle-before-broker": {"aioVersion": "1.4.112", "aioTrain": "stable", "broker": SINGLE},
            "settle-before-path": {"aioVersion": "1.4.41", "aioTrain": "stable", "broker": REPLICATED},
        }.items():
            result = _snapshot(templates, name, CHECK, {
                "aio": _writer("1.4.73", state="Updating")["aio"], "identity": IDENTITY, **parameters,
            })
            assert result.returncode != 0 and _unsettled("Updating") in result.stderr, name
            assert SINGLE_REPLICA not in result.stderr and DOWNGRADE not in result.stderr, name

    def test_the_writer_refuses_a_change_in_progress_and_repairs_a_failed_one(self, templates):
        result = _snapshot(templates, "settle-writer-updating", TestWriter.TEMPLATE, _writer(
            "1.4.112", "1.4.73", state="Updating", aioVersion="1.4.112", aioTrain="stable",
        ))
        assert result.returncode != 0 and _unsettled("Updating") in result.stderr
        assert not (templates / "settle-writer-updating.snapshot.json").exists()
        document = _snapshot_document(templates, "settle-writer-failed", TestWriter.TEMPLATE, _writer(
            "1.4.112", "1.4.73", state="Failed", aioVersion="1.4.112", aioTrain="stable",
        ))
        versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
        assert versions["azure-iot-operations-abcde"] == "1.4.112"

    def test_both_reads_carry_the_provisioning_state(self, templates):
        for name, properties, expected in (
            ("settle-snapshot-state", {"extensionType": "microsoft.iotoperations", "provisioningState": "Updating"},
             "Updating"),
            ("settle-snapshot-none", {"extensionType": "microsoft.iotoperations"}, ""),
        ):
            snapshot = _snapshot_document(templates, name, "snapshot.bicep", {"properties": properties})
            assert snapshot["outputs"]["aio"]["provisioningState"] == expected, name


class TestReadiness:
    """check-upgrade-path refuses an Arc cluster that does not report connectivity status Connected and
    provisioning state Succeeded, after the identity and before the settle refusal and every decision.
    tests/workspace/test_arc_readiness.py covers each state's message."""

    @pytest.mark.parametrize(("status", "state", "message"), [
        pytest.param("Offline", "Succeeded",
                     "Arc cluster 'plant-arc' reports connectivity status Offline, not Connected, so aio-upgrade stopped "
                     "before any change. Check that the cluster's Arc agents are running and can reach Azure, then run "
                     "aio-upgrade again when the cluster shows Connected.", id="offline"),
        pytest.param("Connected", "Updating",
                     "Arc cluster 'plant-arc' reports provisioning state Updating, not Succeeded, so aio-upgrade stopped "
                     "before any change. Wait for the operation on the cluster to finish, or repair its Arc connection "
                     "if it failed, then run aio-upgrade again.", id="updating"),
        pytest.param(None, None,
                     "Arc cluster 'plant-arc' reports no connectivity status, so aio-upgrade stopped before any change. "
                     "Inspect the cluster in Azure, then run aio-upgrade again.", id="not-read"),
        # Reconnecting an expired cluster deletes its extensions, AIO included, so an upgrade cannot resume.
        pytest.param("Expired", "Succeeded",
                     "Arc cluster 'plant-arc' reports connectivity status Expired, so aio-upgrade stopped before any "
                     "change. Its Arc certificate expired. Connecting the cluster to Azure Arc again, as "
                     "https://learn.microsoft.com/azure/azure-arc/kubernetes/faq#how-do-i-address-expired-azure-arc-"
                     "enabled-kubernetes-resources describes, deletes the cluster's Arc extensions. AIO is one of them, "
                     "so the instance then needs a new installation rather than an upgrade. Plan it with the cluster's "
                     "owner, connect the cluster to Azure Arc again, then run aio-install.", id="expired"),
    ])
    def test_a_cluster_that_is_not_ready_stops_the_upgrade_before_any_change(self, templates, status, state, message):
        identity = dict(IDENTITY)
        if status is None:
            del identity["clusterConnectivityStatus"], identity["clusterProvisioningState"]
        else:
            identity.update(clusterConnectivityStatus=status, clusterProvisioningState=state)
        name = f"ready-{status}-{state}"
        result = _snapshot(templates, name, CHECK, {
            "aio": _writer("1.4.73", state="Updating")["aio"], "identity": identity, "broker": SINGLE,
            "aioVersion": "latest", "aioTrain": "stable",
        })
        assert result.returncode != 0
        assert message in result.stderr
        assert "provisioning state Updating, so" not in result.stderr and SINGLE_REPLICA not in result.stderr
        if status == "Expired":
            assert "run aio-upgrade again" not in result.stderr
        assert not (templates / f"{name}.snapshot.json").exists()

    def test_the_identity_refusal_comes_first(self, templates):
        result = _snapshot(templates, "ready-after-identity", CHECK, {
            "aio": _writer("1.4.73")["aio"], "broker": REPLICATED, "aioVersion": "1.4.112", "aioTrain": "stable",
            "identity": _with(hostResourceId=f"{OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc",
                              clusterConnectivityStatus="Offline"),
        })
        assert "The custom location's Arc cluster is" in result.stderr and "Offline" not in result.stderr

    def test_the_identity_read_reports_the_clusters_readiness(self, workspace):
        values = " ".join(_output_values(_compiled(workspace / IDENTITY_TEMPLATE)))
        assert "'clusterConnectivityStatus'" in values and "'clusterProvisioningState'" in values
        module = (workspace / UPGRADE / "modules" / "read-aio-extension.bicep").read_text(encoding="utf-8")
        assert "output connectivityStatus string = cluster.properties.?connectivityStatus ?? ''" in module
        assert "output provisioningState string = cluster.properties.?provisioningState ?? ''" in module

    def test_the_migration_guide_names_each_cluster_field_that_custom_identity_needs(self, workspace):
        """Custom content that passes its own identity without these fields meets the readiness refusal, so the
        readiness entry names each field that the check reads."""
        source = (workspace / CHECK).read_text(encoding="utf-8")
        fields = re.findall(r"identity\.\?(\w+)", source)
        assert fields
        guide = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8").split())
        section = guide.split("### Arc cluster readiness", 1)[1].split("### ", 1)[0]
        assert "passes its own `identity` to `check-upgrade-path`" in section
        for field in fields:
            assert f"`{field}`" in section, field


RELEASE_RESOURCES = (UPGRADE / "deploy-release-resources.bicep").as_posix()
OTHER_LOCATION = f"{OTHER_SCOPE}/Microsoft.ExtendedLocation/customLocations/plant-location"


def test_a_release_resource_step_writes_through_its_custom_location(templates):
    """aio-upgrade chains the custom location that check-upgrade-path verified, and the step writes through it."""
    document = _snapshot_document(templates, "release-write", RELEASE_RESOURCES, {
        "aioInstanceName": "plant-aio", "aioApiVersion": "2026-07-01", "customLocationId": LOCATION,
        "aioReleaseConfiguration": {"resources": {"opcUaConnector": {"version": "1.4.0"}}},
    })
    assert [resource["extendedLocation"]["name"] for resource in document["predictedResources"]] == [LOCATION]


def test_the_early_check_and_the_writer_decide_from_the_same_versions(templates, workspace):
    cases = {
        ("1.4.112", "stable", "1.4.112", "", ""): "unchanged",
        ("1.4.112", "stable", "1.4.112", "", "stable"): "unchanged",
        ("1.4.112", "stable", "1.4.112", "1.4.112", ""): "unchanged",
        ("1.4.73", "stable", "1.4.73", "1.4.112", ""): "supported",
        ("1.4.112", "stable", "1.4.112", "1.4.73", ""): "refused",
    }
    decisions = _decide(templates, "empty-targets", list(cases), raw=True)
    assert [decision["status"] for decision in decisions] == list(cases.values())
    snapshot = _snapshot_document(templates, "extension-snapshot", "snapshot.bicep", {"properties": {
        "extensionType": "microsoft.iotoperations", "version": "1.4.112", "currentVersion": "1.2.189",
    }})["outputs"]["aio"]
    assert {key: snapshot[key] for key in ("version", "currentVersion", "releaseTrain", "releaseNamespace")} == {
        "version": "1.4.112", "currentVersion": "1.2.189", "releaseTrain": "", "releaseNamespace": "azure-iot-operations",
    }
    check = (workspace / CHECK).read_text(encoding="utf-8")
    writer = (workspace / UPGRADE / "update-extensions.bicep").read_text(encoding="utf-8")
    assert ("checkDecision(installedVersion, installedTrain, aio.?version ?? '', aioVersion, aioTrain, broker, "
            "upgradePaths)") in check
    assert "output warnings array = concat(decision.warnings, aioReleaseNotices)" in check
    assert "installedAioVersion = aio.?currentVersion ?? ''" in writer
    assert "targetDecision(installedAioVersion, aio.releaseTrain, aio.version, aioVersion, aioTrain, upgradePaths)" in writer
    assert "effectiveAioVersion = preserved(aioVersion, installedAioVersion)" in writer
    assert "effectiveAioTrain = preserved(aioTrain, aio.releaseTrain)" in writer



def test_the_published_descriptions_order_the_check_after_the_identity_read(workspace):
    """The catalog effect and the release guide describe where the check runs and which targets
    only warn. tests/workspace/test_content_index.py keeps the generated index in step."""
    entry = yaml.safe_load((workspace / "manifests" / "aio-upgrade" / "entry.yaml").read_text(encoding="utf-8"))
    effects = " ".join(entry["effects"])
    assert "Checks the upgrade path first" not in effects
    assert "before any read that the target release selects and before any change" in effects
    assert "when a version change finds the default broker at a backend redundancy factor of 1" in effects
    description = yaml.safe_load((workspace / "manifests" / "aio-upgrade" / "manifest.yaml").read_text(
        encoding="utf-8"))["description"]
    assert "when a version change finds the default broker on a single backend replica" in " ".join(description.split())
    guide = " ".join((WORKSPACE_PATH.parents[1] / "docs" / "aio-releases.md").read_text(encoding="utf-8").split())
    assert "For any other target it shows a warning" not in guide
    assert "a target that is not a valid semantic version" in guide
    assert "For any other valid target" in guide


def test_the_upgrade_guide_states_the_identity_and_broker_read_boundaries():
    """The operation guide states every read boundary that the upgrade path check applies."""
    text = " ".join(
        (WORKSPACE_PATH.parents[1] / "workspaces/iot-operations/manifests/aio-upgrade/README.md")
        .read_text(encoding="utf-8").split()
    )
    for phrase in (
        "differ only in letter case", "query string", "clusterExtensionIds", "Scale Kit did not name",
        "A failed broker read", "instances/brokers/read", "update-extensions would apply AIO",
    ):
        assert phrase in text, phrase


GUIDES_WITH_AZ_COMMANDS = (
    "docs/aio-releases.md", "docs/ci-cd-setup.md", "docs/diagnostics.md", "docs/e2e-testing.md",
    "docs/getting-started.md", "docs/guided-inputs.md", "docs/migrating.md", "docs/plan-output.md",
    "docs/run-output.md", "docs/secret-sync.md", "docs/troubleshooting.md",
    "plugins/siteops/skills/deploy-aio/SKILL.md", "plugins/siteops/skills/upgrade-aio/SKILL.md",
    "plugins/siteops/skills/troubleshoot-siteops/references/errors.md",
    "workspaces/iot-operations/manifests/aio-install/README.md",
    "workspaces/iot-operations/manifests/aio-upgrade/README.md",
    "workspaces/iot-operations/manifests/aksee-bootstrap/README.md",
    "workspaces/iot-operations/manifests/secretsync/README.md",
    "workspaces/iot-operations/samples/aio-with-aksee-bootstrap/README.md",
    "workspaces/iot-operations/templates/secretsync/enable-secretsync.bicep",
)


def _az_commands(text: str, *, code: bool = False) -> list[str]:
    """Each Azure CLI command in a guide: an inline code span, or a line of a code block with the lines that
    continue it. With code, every line counts as a code block line, as in a template's comments."""
    commands, fenced, prose = [], code, []
    lines = text.replace("\r\n", "\n").split("\n")
    for index, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            prose.append(line)
        elif re.search(r"\baz [a-z]", line):
            command = line
            while command.rstrip().endswith("\\") and index + 1 < len(lines):
                index += 1
                command = command.rstrip()[:-1] + " " + lines[index]
            commands.append(" ".join(command.split()))
    spans = re.findall(r"`([^`]+)`", "\n".join(prose))
    commands += [" ".join(span.split()) for span in spans if re.search(r"(?:^|\$\()az [a-z]", span)]
    return commands


@pytest.mark.parametrize("guide", GUIDES_WITH_AZ_COMMANDS)
def test_each_az_command_that_names_a_resource_group_names_its_subscription(guide):
    """The same resource group and resource names can exist in another subscription, so each Azure CLI command
    that a guide gives with a resource group also names the subscription, rather than act in the one that Azure
    CLI has selected."""
    text = (WORKSPACE_PATH.parents[1] / guide).read_text(encoding="utf-8")
    grouped = [command for command in _az_commands(text, code=guide.endswith(".bicep"))
               if re.search(r"(?:--resource-group|(?<!\S)-g)\s", command)]
    for command in grouped:
        assert re.search(r"--subscription\s+\S", command), (guide, command)
    if guide.endswith("aio-upgrade/README.md"):
        for start in ("az iot ops upgrade", "az k8s-extension show", "az k8s-extension list"):
            assert any(command.startswith(start) for command in grouped), start


def test_the_az_command_reader_finds_inline_split_and_template_commands():
    """A negative control for the guide check: each form of a command that names a group without a subscription
    is found."""
    text = ("Run `az connectedk8s show -n <cluster>\n-g <rg>` first.\n\n```bash\naz resource show \\\n"
            "  --resource-group <rg> --name <name>\nx=$(az identity list -g <rg>)\n```\n")
    assert _az_commands(text) == [
        "az resource show --resource-group <rg> --name <name>", "x=$(az identity list -g <rg>)",
        "az connectedk8s show -n <cluster> -g <rg>",
    ]
    assert _az_commands("//   az deployment group create -g <rg> -f main.bicep \\\n//     -p a=b", code=True) == [
        "// az deployment group create -g <rg> -f main.bicep // -p a=b",
    ]


def _plan(workspace: Path, tmp_path: Path, monkeypatch, *, release: str = "2609", cluster: str | None = "plant-arc",
          step: str | None = None, target: dict | None = None):
    """The executable aio-upgrade plan for one Site, with an optional target file appended to one step."""
    from siteops.models import Manifest
    from siteops.orchestrator import Orchestrator
    from siteops.planning import PlanIntent, PlanStatus
    from tests.workspace.plan_helpers import _session

    project = tmp_path / "project"
    (project / "sites").mkdir(parents=True)
    (project / "sites" / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant",
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-plant", "location": "eastus",
        "properties": {"aioRelease": release, "deployOptions": {"enableCertManager": True}},
        "parameters": {} if cluster is None else {"clusterName": cluster},
    }), encoding="utf-8")
    path = workspace / "manifests" / "aio-upgrade" / "manifest.yaml"
    manifest = Manifest.from_file(path, workspace_root=workspace)
    if step is not None:
        override = tmp_path / f"{step}-target.yaml"
        override.write_text(yaml.safe_dump(target), encoding="utf-8")
        next(item for item in manifest.steps if item.name == step).parameters.append(str(override))
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: _session(tmp_path))
    built = Orchestrator(workspace, site_config_root=project).build_plan(
        path, selector="name=plant", intent=PlanIntent.EXECUTABLE, manifest=manifest,
    )
    assert built.status is PlanStatus.PLANNED, built.diagnostics
    return built.plan


def _parameters(plan, step: str) -> dict:
    from tests.workspace.plan_helpers import _parameters as parameters

    return parameters(plan, step)


def _reference(value) -> tuple[str, tuple[str, ...]]:
    from siteops.planning import OutputValue

    assert isinstance(value, OutputValue), value
    return value.reference.source.step, value.reference.output_path


@pytest.mark.parametrize("cluster", [
    pytest.param("old-arc", id="stale"), pytest.param("PLANT-ARC", id="differently-cased"), pytest.param(None, id="missing"),
])
def test_the_cluster_name_on_the_site_cannot_change_the_checked_extension(workspace, tmp_path, monkeypatch, cluster):
    """resolve-aio-extension finds the cluster through the instance's custom location, and the check,
    the dependency reads and the writer use the AIO extension and the cluster it found there."""
    plan = _plan(workspace, tmp_path, monkeypatch, cluster=cluster)
    identity = _parameters(plan, "resolve-aio-extension")
    resolve = _parameters(plan, "resolve-extensions")
    check = _parameters(plan, "check-upgrade-path")
    writer = _parameters(plan, "update-extensions")
    release = _parameters(plan, "deploy-release-resources")
    assert set(identity) == {"aioInstanceName"}
    for name in ("connectedClusterName", "connectedClusterResourceId"):
        assert _reference(resolve[name]) == ("resolve-aio-extension", (name,)), name
    # The release resources are written through the custom location that the check verified.
    assert _reference(release["customLocationId"]) == ("resolve-aio-extension", ("identity", "customLocationId"))
    assert "resolvedClusterResourceId" not in resolve
    assert _reference(writer["connectedClusterName"]) == ("resolve-aio-extension", ("connectedClusterName",))
    assert "clusterName" not in check
    assert _reference(check["aio"]) == _reference(writer["aio"]) == ("resolve-aio-extension", ("aio",))


def test_the_check_comes_before_the_read_at_the_target_api_version(workspace, tmp_path, monkeypatch):
    """Targets on different API generations read the same identity and check before resolve-aio
    reads the instance at the target's API version."""
    from siteops.planning import resolve_plan_value

    seen = {}
    for release in ("2602", "2609"):
        plan = _plan(workspace, tmp_path / release, monkeypatch, release=release)
        steps = [operation.identity.step for operation in plan.targets[0].operations]
        assert steps.index("check-upgrade-path") < steps.index("resolve-aio"), release
        identity = _parameters(plan, "resolve-aio-extension")
        seen[release] = (
            {name: resolve_plan_value(value, {}) for name, value in identity.items()},
            resolve_plan_value(_parameters(plan, "resolve-aio")["aioApiVersion"], {}),
        )
    assert seen["2602"][0] == seen["2609"][0]
    assert (seen["2602"][1], seen["2609"][1]) == ("2025-10-01", "2026-07-01")


def test_a_target_set_on_the_check_is_the_target_the_writer_applies(templates, workspace, tmp_path, monkeypatch):
    """At installed 2609, a Site that selects 2608 and a check step file that keeps 2609 pass
    the check, and the writer applies the checked 2609 rather than the Site's release."""
    from siteops.planning import resolve_plan_value

    plan = _plan(workspace, tmp_path, monkeypatch, release="2608", step="check-upgrade-path",
                 target={"aioVersion": "1.4.112", "aioTrain": "stable"})
    check = _parameters(plan, "check-upgrade-path")
    writer = _parameters(plan, "update-extensions")
    assert {key: resolve_plan_value(check[key], {}) for key in ("aioVersion", "aioTrain")} == {
        "aioVersion": "1.4.112", "aioTrain": "stable",
    }
    for name, output in (("aioVersion", "targetVersion"), ("aioTrain", "targetTrain"),
                         ("checkedAioVersion", "targetVersion"), ("checkedAioTrain", "targetTrain")):
        assert _reference(writer[name]) == ("check-upgrade-path", (output,)), name
    outputs = _snapshot_document(templates, "check-step-target", CHECK, {
        "aio": _writer("1.4.112")["aio"], "identity": IDENTITY, "broker": REPLICATED, "aioVersion": "1.4.112", "aioTrain": "stable",
    })["outputs"]
    assert (outputs["status"], outputs["targetVersion"], outputs["targetTrain"]) == ("unchanged", "1.4.112", "stable")
    document = _snapshot_document(templates, "writer-checked-target", TestWriter.TEMPLATE, _writer(
        "1.4.112", aioVersion=outputs["targetVersion"], aioTrain=outputs["targetTrain"],
        checkedAioVersion=outputs["targetVersion"], checkedAioTrain=outputs["targetTrain"],
        aioApiVersion=resolve_plan_value(writer["aioApiVersion"], {}),
    ))
    versions = {resource["name"]: resource["properties"]["version"] for resource in document["predictedResources"]}
    assert versions["azure-iot-operations-abcde"] == "1.4.112"


@pytest.mark.parametrize(("release", "override", "refusal"), [
    pytest.param("2609", "1.4.73", _unchecked_target("1.4.73", "stable", "1.4.112", "stable"),
                 id="the-check-passes-the-site-target"),
    pytest.param("2608", "1.4.112", f"AIO release 2608 (1.4.73) is older than the installed AIO 1.4.112. {DOWNGRADE}",
                 id="the-check-refuses-the-site-target"),
])
def test_a_target_set_only_on_the_writer_stops_before_any_write(
    templates, workspace, tmp_path, monkeypatch, release, override, refusal,
):
    """At installed 2609, a parameter file on update-extensions alone never applies its target. When
    the check passes the Site's target, the writer stops on the target it was given. When the
    check refuses the Site's target, the run stops there."""
    from siteops.planning import resolve_plan_value

    plan = _plan(workspace, tmp_path, monkeypatch, release=release, step="update-extensions",
                 target={"aioVersion": override, "aioTrain": "stable"})
    check = {key: resolve_plan_value(value, {}) for key, value in _parameters(plan, "check-upgrade-path").items()
             if key in ("aioVersion", "aioTrain")}
    writer = _parameters(plan, "update-extensions")
    assert {key: resolve_plan_value(writer[key], {}) for key in ("aioVersion", "aioTrain")} == {
        "aioVersion": override, "aioTrain": "stable",
    }
    assert _reference(writer["checkedAioVersion"]) == ("check-upgrade-path", ("targetVersion",))
    result = _snapshot(templates, f"check-site-{release}", CHECK, {
        "aio": _writer("1.4.112")["aio"], "identity": IDENTITY, "broker": REPLICATED, **check,
    })
    if release == "2608":
        assert result.returncode != 0
        assert refusal in result.stderr
        return
    assert result.returncode == 0, result.stderr
    outputs = json.loads((templates / f"check-site-{release}.snapshot.json").read_text(encoding="utf-8"))["outputs"]
    name = f"writer-only-{release}"
    result = _snapshot(templates, name, TestWriter.TEMPLATE, _writer(
        "1.4.112", aioVersion=override, aioTrain="stable",
        checkedAioVersion=outputs["targetVersion"], checkedAioTrain=outputs["targetTrain"],
    ))
    assert result.returncode != 0
    assert refusal in result.stderr
    assert not (templates / f"{name}.snapshot.json").exists()


@pytest.mark.parametrize("kept", ["resolve-extensions", "update-extensions", "deploy-release-resources"])
def test_the_upgrade_steps_of_v1_0_0b7_stop_at_plan_with_the_message_the_migration_guide_quotes(
    workspace, tmp_path, monkeypatch, kept,
):
    """v1.0.0b7's aio-upgrade had no resolve-aio-extension or check-upgrade-path step. A Manifest that copied its
    steps, or only some of them, is refused before any deployment, and its message leads to the guide's entry."""
    from siteops.models import Manifest
    from siteops.orchestrator import Orchestrator
    from siteops.planning import PlanIntent, PlanStatus

    (tmp_path / "sites").mkdir()
    (tmp_path / "sites" / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant",
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-plant", "location": "eastus",
        "properties": {"aioRelease": "2609", "deployOptions": {"enableCertManager": True}}, "parameters": {},
    }), encoding="utf-8")
    path = workspace / "manifests" / "aio-upgrade" / "manifest.yaml"
    manifest = Manifest.from_file(path, workspace_root=workspace)
    released = ("resolve-aio", "resolve-extensions", "update-extensions", "deploy-release-resources")
    manifest.steps[:] = [step for step in manifest.steps if step.name in released[:released.index(kept) + 1]]
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession",
                        lambda: pytest.fail("a refused Manifest compiles nothing"))
    built = Orchestrator(workspace, site_config_root=tmp_path).build_plan(
        path, selector="name=plant", intent=PlanIntent.EXECUTABLE, manifest=manifest,
    )
    assert built.status is PlanStatus.INVALID and built.plan is None
    message = "references unknown step 'resolve-aio-extension'"
    assert any(f"Step '{kept}' {message}" in problem.detail for problem in built.diagnostics), built.diagnostics
    guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
    changes = guide.split("### Other changes in v1.0.0b8\n", 1)[1].split("\n## ", 1)[0]
    index = guide.split("## If you see this message\n", 1)[1]
    assert f"- `{message}`:" in changes and f"`{message}`" in index


def test_the_broker_is_read_with_the_extension_before_any_write(workspace, tmp_path, monkeypatch):
    """resolve-aio-extension reads the default broker at the identity read's API version, and
    check-upgrade-path decides on that factor before update-extensions runs."""
    plan = _plan(workspace, tmp_path, monkeypatch)
    steps = [operation.identity.step for operation in plan.targets[0].operations]
    assert steps.index("resolve-aio-extension") < steps.index("check-upgrade-path") < steps.index("update-extensions")
    assert _reference(_parameters(plan, "check-upgrade-path")["broker"]) == ("resolve-aio-extension", ("broker",))
    identity = (workspace / IDENTITY_TEMPLATE).read_text(encoding="utf-8")
    assert re.search(r"resource \w+ 'Microsoft\.IoTOperations/instances/brokers@[\w-]+' existing = \{\s*"
                     r"parent: instance\s*name: 'default'", identity)
    assert "properties.?cardinality.?backendChain.?redundancyFactor" in identity

def test_each_refusal_of_this_release_leads_to_one_troubleshooting_entry():
    """An agent that follows the troubleshooting reference finds exactly one entry for each refusal that
    aio-install and aio-upgrade can now show, and the entry it finds is the one for that refusal."""

    reference = (WORKSPACE_PATH.parents[1] / "plugins" / "siteops" / "skills" / "troubleshoot-siteops" / "references"
                 / "errors.md").read_text(encoding="utf-8")
    entries = {}
    for heading in re.findall(r"^### (.+)$", reference, re.MULTILINE):
        fragments = re.findall(r'"([^"]+)"', heading)
        if fragments:
            entries[heading] = [re.compile(".*?".join(map(re.escape, fragment.split("...")))) for fragment in fragments]
    layout = ("Site Ops supports an instance whose custom location and Arc cluster are in the Site's subscription and "
              "resource group.")
    other_cluster = f"{OTHER_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc"
    outside = ("is outside the Site's subscription and resource group, so Site Ops stopped this Site before reading "
               "it, and no later step ran.")
    manage = "Manage this instance with the Azure CLI, such as az iot ops, or your own templates."
    refusals = {
        # The refusals before a read, from resolve-aio and from resolve-aio-extension, with each caller's support.
        f"The instance's custom location {OTHER_LOCATION} {outside} {layout} {manage}": "is outside the Site's",
        f"The custom location's Arc cluster {other_cluster} {outside} {layout} {manage}": "is outside the Site's",
        f"The instance's custom location {OTHER_LOCATION} {outside} {SUPPORTED_IDENTITY} {manage}": "is outside the Site's",
        f"The custom location's Arc cluster {other_cluster} {outside} {SUPPORTED_IDENTITY} {manage}": "is outside the Site's",
        # The form checks of the IDs that the instance routes and Secret Sync read or write through.
        ("The instance's custom location ID 'plant-location' does not have the form /subscriptions/<subscription-ID>/"
         "resourceGroups/<group>/providers/Microsoft.ExtendedLocation/customLocations/<name>, so Site Ops stopped this "
         "Site before reading it, and no later step ran. Inspect the resource that names this ID in Azure."):
            "does not have the form",
        (f"'{SITE_SCOPE}/Microsoft.KeyVault/vaults/plant-kv/' is not a Key Vault resource ID, so Secret Sync "
         "enablement stopped before it assigned any Key Vault role or wrote the Secret Provider Class. Set "
         "existingKeyVaultResourceId to /subscriptions/"
         "<subscription-ID>/resourceGroups/<group>/providers/Microsoft.KeyVault/vaults/<name>."): "does not have the form",
        ("keyVaultResourceId names the Key Vault other-kv, and keyVaultName names plant-kv, so Site Ops stopped before "
         "it wrote any secret to a Key Vault. In the step's last parameter file, set both to the same Key Vault, or "
         "clear one with an empty string."): "names the Key Vault",
        ("sync-secrets names no Key Vault, so Site Ops stopped before it wrote any secret to a Key Vault. Set "
         "keyVaultResourceId to the Key Vault's resource ID, or keyVaultName to the name of a Key Vault in the "
         "deployment's resource group."): "names no Key Vault",
        # The identity refusals after the reads, as TestIdentity checks them.
        (f"The AIO extension {SITE_SCOPE}/Microsoft.Kubernetes/connectedClusters/plant-arc-2/providers/"
         f"Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abcde is not an extension of the cluster "
         f"{CLUSTER}. {SUPPORTED_IDENTITY}"): "which is not",
        (f"The extension {EXTENSIONS}/azure-iot-operations-abcde has the type microsoft.azure.secretstore, not "
         f"microsoft.iotoperations. {SUPPORTED_IDENTITY}"): "which is not",
        _readiness("Offline", "Succeeded"): "Arc cluster",
        _readiness("Connected", "Updating"): "Arc cluster",
        _readiness("", ""): "Arc cluster",
        _unsettled("Updating"): "The AIO extension",
        _unsettled(""): "The AIO extension",
        _too_old("1.1.69"): "supports AIO 1.2",
        _too_old("1.0.34"): "supports AIO 1.2",
        (f"The custom location {LOCATION} does not list the AIO extension {EXTENSIONS}/azure-iot-operations-abcde "
         f"among its cluster extensions. {SUPPORTED_IDENTITY}"): "among its cluster extensions",
        (f"The custom location's Arc cluster is {other_cluster}, which is not {CLUSTER} in the Site's subscription and "
         f"resource group. {SUPPORTED_IDENTITY}"): "which is not",
    }
    for message, entry in refusals.items():
        found = [heading for heading, patterns in entries.items() if any(p.search(message) for p in patterns)]
        assert len(found) == 1 and entry in found[0], (message, found)
    assert f"--version {_table()['oldestSource']['upgradeWith']['aioCli'][1:]}\n" in reference.replace("\r\n", "\n")
    # The AIO 1.1 entry gives the CLI commands only for the refusal that names a release, and Microsoft's
    # paths for the one that names none.
    floor = reference.replace("\r\n", "\n").split('### "supports AIO 1.2 and later"\n', 1)[1].split("\n### ", 1)[0]
    assert "https://aka.ms/aio-versions" in floor and "When the message names an AIO release" in floor, floor
    # The cause covers every version below the floor, not only AIO 1.1.
    cause = " ".join(floor.split("Cause:", 1)[1].split("Fix:", 1)[0].split())
    assert f"older than {_table()['oldestSource']['version'][:3]}" in cause, cause
