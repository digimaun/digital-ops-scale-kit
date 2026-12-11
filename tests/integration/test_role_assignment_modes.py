"""Integration tests for the E2E role assignment modes.

`E2E_ROLE_ASSIGNMENT_MODE` selects how the run's Site treats the roles that AIO
content assigns:

- `managed`, the default: the content assigns every role, and the install,
  Secret Sync and OPC UA modules check the names it gives them. This module
  runs nothing.
- `skip-all`: the Site that `siteops inputs --save-site` wrote with
  `skipAllRoleAssignments=true` assigns none. After the install and the OPC UA
  solution sample deploy, this module checks that no role is assigned at the
  storage container, the schema registry, the Key Vault or the Event Hubs
  namespace, then grants every role as an administrator would. The later
  modules then need those grants for AIO health, a delivered secret, a schema
  write and telemetry.
- `storage-existing`: the Site skips only the storage role. This module grants
  that role under another name and redeploys the schema registry with the
  skip, which Azure would otherwise refuse with `RoleAssignmentExists`.

The workflow runs this module first, so the grants exist before the modules
that use them.
"""

import pytest
import yaml

from siteops.models import DeploymentStep, Manifest
from siteops.results import OperationStatus, RunStatus
from siteops.sanitize import site_name_for_output
from tests.integration.conftest import WORKSPACE_PATH, _extra_sites_dirs
from tests.integration.helpers.assertions import find_step, site_names
from tests.integration.helpers.roles import (
    FEATURE,
    deployed_event_hubs_grant,
    deployed_install_grants,
    deployed_vault_grants,
    grant_stage,
    matching,
    role_assignment_mode,
    wait_for_assignment,
)

pytestmark = [pytest.mark.integration]

INSTALL = WORKSPACE_PATH / "manifests" / "aio-install" / "manifest.yaml"


def _require_mode(mode: str) -> None:
    current = role_assignment_mode()
    if current != mode:
        pytest.skip(f"This check runs in the {mode} role assignment mode, and this run uses {current}.")


def _deployments(request: pytest.FixtureRequest, mode: str, *names: str) -> list:
    """The deployment fixtures a check uses, requested only in the check's own mode.

    A fixture named as a parameter would deploy before the mode is known, so a
    run in another mode would deploy content it never checks.
    """
    _require_mode(mode)
    return [request.getfixturevalue(name) for name in names]


def _skip_all_stage(request: pytest.FixtureRequest, orchestrator) -> dict:
    install, sample = _deployments(request, "skip-all", "aio_install_result", "opc_ua_solution_result")
    stage = {}
    for name in site_names(install):
        site = orchestrator.load_site(name)
        grants = [
            *deployed_install_grants(install, name),
            *deployed_vault_grants(install, name),
            deployed_event_hubs_grant(site, install, sample),
        ]
        stage[name] = (grants, *grant_stage(grants))
    return stage


@pytest.fixture(scope="module")
def skip_all_stage(request, orchestrator):
    """What each scope held after the deployments, and the outcome of each grant."""
    return _skip_all_stage(request, orchestrator)


class TestSkipAllRoleAssignments:
    """A Site saved with `skipAllRoleAssignments=true` deploys without any role assignment."""

    def test_the_saved_site_lists_the_feature_beside_the_skip(self, request):
        (install,) = _deployments(request, "skip-all", "aio_install_result")
        for name in site_names(install):
            paths = [path for directory in _extra_sites_dirs() if (path := directory / f"{name}.yaml").is_file()]
            assert len(paths) == 1, f"Site '{site_name_for_output(name)}' has no single saved Site file."
            document = yaml.safe_load(paths[0].read_text(encoding="utf-8"))
            assert document.get("requiredFeatures") == [FEATURE]
            assert document["parameters"].get("skipAllRoleAssignments") is True
            assert document["properties"]["deployOptions"].get("enableSecretSync") is True

    def test_no_role_is_assigned_at_any_scope(self, skip_all_stage):
        for name, (grants, before, _) in skip_all_stage.items():
            found = {grant.label: len(before[grant.scope]) for grant in grants if before[grant.scope]}
            assert not found, (
                f"Site '{site_name_for_output(name)}': assignments exist before the grant stage at the "
                f"scope of {found}."
            )

    def test_the_grant_stage_assigns_every_role(self, skip_all_stage):
        for name, (grants, _, granted) in skip_all_stage.items():
            label = site_name_for_output(name)
            failed = [grant.label for grant in grants if isinstance(granted[grant], RuntimeError)]
            assert not failed, f"Site '{label}': the grant stage could not assign {failed}."
            for grant in grants:
                rows = wait_for_assignment(grant)
                assert [str(row.get("name", "")).casefold() for row in rows] == [granted[grant]], (
                    f"Site '{label}': {grant.label} has {len(rows)} assignments after the grant stage. "
                    "Expected only the stage's own."
                )


def _storage_existing_stage(request: pytest.FixtureRequest, orchestrator, selector) -> tuple:
    (install,) = _deployments(request, "storage-existing", "aio_install_result")
    observed = {}
    for name in site_names(install):
        grant = deployed_install_grants(install, name)[0]
        before, granted = grant_stage([grant])
        observed[name] = (grant, matching(before[grant.scope], grant), granted[grant])
    if any(isinstance(assignment, RuntimeError) for _, _, assignment in observed.values()):
        return observed, None, {}
    manifest = Manifest.from_file(INSTALL, workspace_root=WORKSPACE_PATH)
    manifest.steps[:] = [
        step for step in manifest.steps if isinstance(step, DeploymentStep) and step.name == "schema-registry"
    ]
    assert manifest.steps, "aio-install has no schema-registry step to redeploy."
    sites = orchestrator.resolve_sites(manifest, selector)
    redeploy = orchestrator.deploy(manifest_path=INSTALL, manifest=manifest, sites=sites)
    # The read waits, since the redeploy can finish before the grant is listed.
    after = {name: wait_for_assignment(grant) for name, (grant, _, _) in observed.items()}
    return observed, redeploy, after


@pytest.fixture(scope="module")
def storage_existing_stage(request, orchestrator, selector):
    """Grant the storage role under another name, then redeploy the schema registry with the skip.

    A failed grant is kept as its error, and the redeploy then does not run.
    """
    return _storage_existing_stage(request, orchestrator, selector)


class TestStorageExistingRoleAssignment:
    """A storage role granted under another name survives a redeploy with `skipStorageRoleAssignment`."""

    def test_the_skipped_install_assigned_no_storage_role(self, storage_existing_stage):
        observed, _, _ = storage_existing_stage
        for name, (_, before, _) in observed.items():
            assert before == [], (
                f"Site '{site_name_for_output(name)}': the install assigned the storage role "
                f"{len(before)} times despite skipStorageRoleAssignment."
            )

    def test_the_redeploy_with_the_skip_succeeds(self, storage_existing_stage):
        observed, redeploy, _ = storage_existing_stage
        failed = [site_name_for_output(name) for name, (_, _, assignment) in observed.items()
                  if isinstance(assignment, RuntimeError)]
        assert not failed, f"The storage role could not be granted under another name for {failed}."
        assert redeploy.status is RunStatus.SUCCEEDED
        for name in observed:
            step = find_step(redeploy, name, "schema-registry")
            assert step.status is OperationStatus.SUCCEEDED, (
                f"Site '{site_name_for_output(name)}': the schema registry redeploy did not succeed."
            )

    def test_only_the_assignment_under_another_name_remains(self, storage_existing_stage):
        observed, _, after = storage_existing_stage
        for name, (grant, _, assignment) in observed.items():
            assert not isinstance(assignment, RuntimeError), (
                f"Site '{site_name_for_output(name)}': the storage role was not granted under another name."
            )
            names = [str(row.get("name", "")).casefold() for row in after[name]]
            assert names == [assignment] and assignment != grant.content_name, (
                f"Site '{site_name_for_output(name)}': the container holds {len(names)} storage role "
                "assignments after the redeploy. Expected only the one granted under another name."
            )
