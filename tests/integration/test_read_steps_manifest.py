"""Integration tests for read steps, on a cluster that holds AIO.

One run of `tests/fixtures/read-steps-workspace` covers every check. The Site
under test lists its cluster's extensions, whole and filtered. A check template
accepts the whole list, then refuses an empty one, and the step after it does
not run. A second Site names a cluster that does not exist and fails at its
first step. Both failures are expected. The run submits two deployments for
each Site under test, and neither creates a resource.

The test also lists the extensions itself, before and after the run, so a read
that is wrong, or that changed something, disagrees with a listing.

Failures publish fixed text, counts and field names only, as `helpers/roles.py`
describes.
"""

import re
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from siteops import __version__
from siteops.models import Site
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanProjection
from siteops.reporting import render_plain_run, serialize_run_json
from siteops.results import OperationResult, OperationStatus, RunResult
from siteops.sanitize import site_name_for_output
from tests.integration.helpers import roles
from tests.integration.helpers.assertions import assert_output_exists, find_step, site_names
from tests.integration.helpers.azure import poll_az_observation
from tests.integration.helpers.releases import AIO_EXTENSION_TYPE, cluster_extensions
from tests.integration.helpers.roles import published_failure, require

pytestmark = [pytest.mark.integration]

WORKSPACE = Path(__file__).parents[1] / "fixtures" / "read-steps-workspace"
MANIFEST = WORKSPACE / "manifests" / "read-steps.yaml"
MISSING_SITE = "read-steps-missing-cluster"
MISSING_CLUSTER = "siteops-read-steps-missing"
REFUSAL = "The read step found no extension."
PROPERTIES = ("extensionType", "version", "currentVersion", "releaseTrain", "provisioningState")


@dataclass(frozen=True, repr=False)
class ReadRun:
    """The run, and what the test listed on each Site's cluster before and after it, by extension ID."""

    result: RunResult
    before: dict[str, dict[str, dict]]
    after: dict[str, dict[str, dict]]


def _is_aio(item: dict) -> bool:
    return str(item["extensionType"]).casefold() == AIO_EXTENSION_TYPE


def _listing(orchestrator: Orchestrator, name: str) -> dict[str, dict]:
    """The extensions on the Site's cluster, once AIO reports its installed version."""

    def read(_: float) -> dict[str, dict]:
        items = {
            row["id"].casefold(): {
                "id": row["id"], "name": row["name"], **{key: row["properties"].get(key) for key in PROPERTIES},
            }
            for row in cluster_extensions(orchestrator, name)
        }
        return items if any(_is_aio(item) and item["currentVersion"] for item in items.values()) else {}

    items, _ = poll_az_observation(read, budget_seconds=300, interval_seconds=15)
    require(bool(items), f"Site '{site_name_for_output(name)}': AIO did not report its installed version in time.")
    for item in items.values():
        roles.record_private(item["id"], item["name"])
    return items


def run_read_steps(orchestrator: Orchestrator, names: tuple[str, ...]) -> ReadRun:
    """Run the fixture Manifest on each named Site that has a resource group, and on one without a cluster."""
    sites = [
        Site(site.name, site.subscription, site.resource_group, site.location,
             parameters={"clusterName": site.parameters["clusterName"]})
        for site in map(orchestrator.load_site, names) if site.resource_group
    ]
    require(bool(sites), "No Site under test has a resource group.")
    before = {site.name: _listing(orchestrator, site.name) for site in sites}
    missing = replace(sites[0], name=MISSING_SITE, parameters={"clusterName": MISSING_CLUSTER})
    result = Orchestrator(WORKSPACE).deploy(MANIFEST, sites=[*sites, missing])
    return ReadRun(result, before, {site.name: _listing(orchestrator, site.name) for site in sites})


def _step(
    run: ReadRun, site: str, step: str, status: OperationStatus = OperationStatus.SUCCEEDED, category: str | None = None,
) -> OperationResult:
    """The step's result, which must have ended with this status and failure category."""
    operation = find_step(run.result, site, step)
    found = operation.failure.category if operation.failure is not None else None
    require((operation.status, found) == (status, category), (
        f"Site '{site_name_for_output(site)}': step '{step}' ended {operation.status.value} with category {found}. "
        f"Expected {status.value} with category {category}."
    ))
    return operation


def _read(run: ReadRun, site: str, step: str) -> dict:
    return _step(run, site, step).copy_outputs()["result"]


def _item_as_sent(item: dict) -> dict:
    """The item without the `resourceGroup` that Azure CLI adds, from the ID, to each object with an ARM ID it prints."""
    group = re.search("/resourceGroups/([^/]+)", str(item.get("id")), re.IGNORECASE)
    added = {"resourceGroup": group[1]} if group else {}
    return {key: value for key, value in item.items() if key not in added or added[key] != value}


def _differences(received: dict, result: dict) -> list[str]:
    """Name each part of the read result that the template received otherwise. Values stay out, since they are private.

    A null counts as an absent property, since Azure Resource Manager can leave one out of an object output.
    """
    found = [key for key in sorted(received.keys() | result.keys()) if key != "items" and received.get(key) != result.get(key)]
    got, given = ([_item_as_sent(item) for item in side["items"]] for side in (received, result))
    if len(got) != len(given):
        return [*found, "the number of items"]
    return found + sorted({
        f"items.{key}" for one, other in zip(got, given) for key in one.keys() | other.keys()
        if one.get(key) != other.get(key)
    })


@pytest.fixture(scope="module")
def read_run(orchestrator, aio_install_result) -> ReadRun:
    with published_failure("The read steps run"):
        return run_read_steps(orchestrator, site_names(aio_install_result))


class TestReadSteps:
    def test_the_read_agrees_with_an_independent_listing(self, read_run):
        """A value can settle between the two listings, so the read may hold either one."""
        with published_failure("The comparison with an independent listing"):
            for name, before in read_run.before.items():
                label, after = site_name_for_output(name), read_run.after[name]
                result = _read(read_run, name, "read-installed")
                items = {item["id"].casefold(): item for item in result["items"]}
                require(len(result["items"]) == len(items) and set(items) == set(before) == set(after), (
                    f"Site '{label}': the read holds {len(result['items'])} extensions, and the test listed "
                    f"{len(before)} before the run and {len(after)} after it. Expected the same ones each time."
                ))
                cluster = next(iter(before)).rsplit("/providers/", 1)[0]
                require(result["clusterId"].casefold() == cluster, f"Site '{label}': the read names another cluster.")
                fields = ("name", *PROPERTIES)
                require(all(set(item) == {"id", *fields} for item in items.values()),
                        f"Site '{label}': an extension that the read returned lacks a field or holds another.")
                wrong = [key for key in fields if any(
                    item[key] not in (before[extension][key], after[extension][key]) for extension, item in items.items()
                )]
                require(not wrong, f"Site '{label}': the read and the listings differ in {wrong}.")

    def test_a_filter_keeps_only_the_extensions_it_names(self, read_run):
        with published_failure("The filter check"):
            for name, before in read_run.before.items():
                expected = {"read-aio": {key for key, item in before.items() if _is_aio(item)}, "read-absent": set()}
                for step, wanted in expected.items():
                    items = _read(read_run, name, step)["items"]
                    require([item["id"].casefold() for item in items] == sorted(wanted), (
                        f"Site '{site_name_for_output(name)}': step '{step}' kept {len(items)} extensions. "
                        f"Expected the {len(wanted)} that its filter names."
                    ))

    def test_the_template_receives_the_whole_result(self, read_run):
        with published_failure("The check of what the template received"):
            for name in read_run.before:
                result = _read(read_run, name, "read-installed")
                accepted = _step(read_run, name, "accept-installed")
                wrong = _differences(assert_output_exists(accepted, "installed"), result)
                if assert_output_exists(accepted, "count") != len(result["items"]):
                    wrong.append("count")
                require(not wrong, f"Site '{site_name_for_output(name)}': what the template received differs from the "
                                   f"read in: {', '.join(wrong)}.")

    def test_a_check_that_refuses_stops_its_site(self, read_run):
        """Azure reports a `fail()` in an output as a failed deployment, which Site Ops files under `other`."""
        with published_failure("The check of the refusal"):
            for name in read_run.before:
                refused = _step(read_run, name, "refuse-absent", OperationStatus.FAILED, "other")
                require(refused.reason is not None and REFUSAL in refused.reason.local_message(),
                        f"Site '{site_name_for_output(name)}': the check failed for another reason than its refusal.")
                _step(read_run, name, "after-refusal", OperationStatus.NOT_RUN)

    def test_a_cluster_that_does_not_exist_is_a_definite_failure(self, read_run):
        with published_failure("The check of the missing cluster"):
            first, *later = next(
                site.operations for site in read_run.result.sites if site.target == MISSING_SITE
            )
            _step(read_run, MISSING_SITE, first.identity.step, OperationStatus.FAILED, "read-not-found")
            for operation in later:
                _step(read_run, MISSING_SITE, operation.identity.step, OperationStatus.NOT_RUN)

    def test_the_published_documents_hold_nothing_the_reads_returned(self, read_run):
        with published_failure("The check of the published documents"):
            published = "\n".join((
                serialize_run_json(read_run.result, PlanProjection.PUBLISHABLE, engine_version=__version__),
                render_plain_run(read_run.result, redacted=True),
            ))
            private = {
                value for items in read_run.before.values() for item in items.values()
                for value in (item["id"], *roles._resource_names(item["id"]))
            }
            found = [value for value in private
                     if re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", published, re.IGNORECASE)]
            require(not found, f"The published run documents hold {len(found)} values that the reads named or returned.")
