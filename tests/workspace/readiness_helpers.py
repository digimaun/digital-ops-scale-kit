"""The Arc cluster readiness refusals as the documented messages word them, for the install check and the
upgrade routing tests. A module, not a test file, so both can share it without importing each other.
"""

STOPPED = "so Site Ops stopped this Site before any AIO write in resource group 'rg-plant'"
# Reconnecting deletes the cluster's Arc extensions, so the installation's remedy checks them first.
INSTALL_EXPIRED = "Check which extensions the cluster runs, connect it to Azure Arc again, then deploy again."
EXPIRED = (
    "Its Arc certificate expired. Connecting the cluster to Azure Arc again, as "
    "https://learn.microsoft.com/azure/azure-arc/kubernetes/faq#how-do-i-address-expired-azure-arc-enabled-kubernetes-resources "
    f"describes, deletes the cluster's Arc extensions. {INSTALL_EXPIRED}"
)


def _readiness(connectivity: str, provisioning: str) -> str:
    """The refusal for a cluster's state, an oracle written from the documented messages. Surrounding
    whitespace is not part of a state."""
    connectivity, provisioning = connectivity.strip(), provisioning.strip()
    if not connectivity:
        return f"Arc cluster 'plant-arc' reports no connectivity status, {STOPPED}. Inspect the cluster in Azure, then deploy again."
    if connectivity.lower() == "expired":
        return f"Arc cluster 'plant-arc' reports connectivity status {connectivity}, {STOPPED}. {EXPIRED}"
    if connectivity.lower() != "connected":
        return (f"Arc cluster 'plant-arc' reports connectivity status {connectivity}, not Connected, {STOPPED}. Check "
                "that the cluster's Arc agents are running and can reach Azure, then deploy again when the cluster "
                "shows Connected.")
    if not provisioning:
        return f"Arc cluster 'plant-arc' reports no provisioning state, {STOPPED}. Inspect the cluster in Azure, then deploy again."
    if provisioning.lower() != "succeeded":
        return (f"Arc cluster 'plant-arc' reports provisioning state {provisioning}, not Succeeded, {STOPPED}. Wait for "
                "the operation on the cluster to finish, or repair its Arc connection if it failed, then deploy again.")
    return ""
