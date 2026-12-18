"""Live checks of the readiness outputs that the AIO check steps add.

The live tests and the publication tests both call these functions. A failure raises fixed text: it names a
Site only through `site_name_for_output`, a state only by its label from the closed list that Azure documents
for it, and an output only by its field names, so no resource identity or unrecognized value reaches a public
log. Under redaction, the integration conftest also drops frame arguments from long reports, so the run result
that each function takes, which holds its Site targets, is never printed.
"""

from siteops.sanitize import site_name_for_output
from tests.integration.helpers.assertions import (
    assert_output_exists,
    assert_step_succeeded,
    site_names,
)

EXTENSION_PROVISIONING = ("Succeeded", "Failed", "Canceled", "Creating", "Updating", "Deleting")
# The states in which aio-upgrade decides on the AIO extension, as settleProblem in upgrade-path.bicep
# accepts them. A supported repair can start from a change that failed or was canceled.
EXTENSION_SETTLED = ("Succeeded", "Failed", "Canceled")
CLUSTER_CONNECTIVITY = ("Connected", "Connecting", "Offline", "Expired", "AgentNotInstalled")
CLUSTER_PROVISIONING = ("Succeeded", "Failed", "Canceled", "Provisioning", "Updating", "Deleting", "Accepted")
SNAPSHOT_FIELDS = ("id", "name", "extensionType", "version", "currentVersion", "releaseTrain", "provisioningState",
                   "configurationSettings", "identity", "releaseNamespace")


def _state_problem(snapshot, key: str, accepted: tuple[str, ...], states: tuple[str, ...], subject: str,
                   *, trim: bool = False) -> str:
    """Why a reported state is not an accepted one, or empty when it is, printing only a label from
    states. Any other value prints as a fixed category, since it could name something. With trim,
    surrounding whitespace is not part of the state, as settleProblem in upgrade-path.bicep reads it."""
    state = snapshot.get(key) if isinstance(snapshot, dict) else None
    if trim and isinstance(state, str):
        state = state.strip()
    label = next((known for known in states if isinstance(state, str) and state.lower() == known.lower()), None)
    if label in accepted:
        return ""
    expected = accepted[0] if len(accepted) == 1 else f"{', '.join(accepted[:-1])} or {accepted[-1]}"
    if label is None:
        return f"{subject} is missing or is not a state Azure documents, so it is not {expected}."
    return f"{subject} is {label}, not {expected}."


def check_install_readiness_output(result) -> None:
    """check-aio-prerequisites reads the Arc cluster before any AIO write and returns its ID only when the
    cluster is connected and provisioned."""
    for name in site_names(result):
        step = assert_step_succeeded(result, name, "check-aio-prerequisites")
        cluster_id = assert_output_exists(step, "clusterId")
        if not isinstance(cluster_id, str) or "/providers/microsoft.kubernetes/connectedclusters/" not in cluster_id.lower():
            raise AssertionError(
                f"Site '{site_name_for_output(name)}': check-aio-prerequisites output clusterId is not an "
                "Arc cluster resource ID."
            )


def check_aio_extension_settled(result) -> None:
    """resolve-aio-extension read the AIO extension in a state that aio-upgrade decides on."""
    for name in site_names(result):
        step = assert_step_succeeded(result, name, "resolve-aio-extension")
        problem = _state_problem(assert_output_exists(step, "aio"), "provisioningState", EXTENSION_SETTLED,
                                 EXTENSION_PROVISIONING, "the AIO extension's provisioning state", trim=True)
        if problem:
            raise AssertionError(f"Site '{site_name_for_output(name)}': {problem}")


def check_arc_cluster_ready(result) -> None:
    """resolve-aio-extension read the Arc cluster connected and provisioned."""
    for name in site_names(result):
        step = assert_step_succeeded(result, name, "resolve-aio-extension")
        identity = assert_output_exists(step, "identity")
        problem = _state_problem(identity, "clusterConnectivityStatus", ("Connected",), CLUSTER_CONNECTIVITY,
                                 "the Arc cluster's connectivity status", trim=True) or _state_problem(
            identity, "clusterProvisioningState", ("Succeeded",), CLUSTER_PROVISIONING,
            "the Arc cluster's provisioning state", trim=True)
        if problem:
            raise AssertionError(f"Site '{site_name_for_output(name)}': {problem}")


def check_aio_snapshot_fields(result) -> None:
    """resolve-extensions returns an AIO snapshot with every field that update-extensions writes back."""
    for name in site_names(result):
        step = assert_step_succeeded(result, name, "resolve-extensions")
        aio = assert_output_exists(step, "aio")
        missing = [key for key in SNAPSHOT_FIELDS if not isinstance(aio, dict) or key not in aio]
        if missing:
            raise AssertionError(
                f"Site '{site_name_for_output(name)}': the aio snapshot is missing {', '.join(missing)}."
            )
        if not str(aio["id"]).startswith("/subscriptions/"):
            raise AssertionError(f"Site '{site_name_for_output(name)}': the aio snapshot id is not a resource ID.")
        # configurationSettings must be non-empty: union(empty, overrides)
        # would silently wipe operator-applied config on the upgrade PUT.
        if not aio["configurationSettings"]:
            raise AssertionError(
                f"Site '{site_name_for_output(name)}': aio.configurationSettings is empty. "
                "upgrade would wipe operator config"
            )
