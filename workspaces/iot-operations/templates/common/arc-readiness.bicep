// arc-readiness.bicep
// -------------------------------------------------------------------------------------
// Import-only library: decides whether an Arc cluster is ready for AIO writes,
// as the AIO CLI checks before it installs or upgrades.
//
// A cluster is ready when its connectivityStatus is Connected and its
// provisioningState is Succeeded, compared without regard to case. Either
// one missing is not ready. The check never waits. A cluster that is not
// ready refuses before any AIO write with the state it reports and the next
// action:
//   connectivityStatus missing         inspect the cluster in Azure
//   connectivityStatus Expired         connect the cluster to Azure Arc again
//   another connectivityStatus         check that the Arc agents reach Azure
//   provisioningState missing          inspect the cluster in Azure
//   another provisioningState          wait for the operation, or repair it
// -------------------------------------------------------------------------------------

@export()
@description('Why AIO must not write through the Arc cluster, or empty when it reports connectivity status Connected and provisioning state Succeeded. Surrounding whitespace is not part of a state. stopped says what stopped, such as "so aio-upgrade stopped before any change", and retry names the command to run again, such as "run aio-upgrade again".')
func arcReadinessProblem(clusterName string, connectivityStatus string, provisioningState string, stopped string, retry string) string =>
  readinessProblem(clusterName, trim(connectivityStatus), trim(provisioningState), stopped, retry)

func readinessProblem(clusterName string, connectivityStatus string, provisioningState string, stopped string, retry string) string =>
  empty(connectivityStatus)
    ? 'Arc cluster \'${clusterName}\' reports no connectivity status, ${stopped}. Inspect the cluster in Azure, then ${retry}.'
    : toLower(connectivityStatus) == 'expired'
      ? 'Arc cluster \'${clusterName}\' reports connectivity status ${connectivityStatus}, ${stopped}. Its Arc certificate expired, so connect the cluster to Azure Arc again as https://learn.microsoft.com/azure/azure-arc/kubernetes/faq#how-do-i-address-expired-azure-arc-enabled-kubernetes-resources describes, then ${retry}.'
      : toLower(connectivityStatus) != 'connected'
        ? 'Arc cluster \'${clusterName}\' reports connectivity status ${connectivityStatus}, not Connected, ${stopped}. Check that the cluster\'s Arc agents are running and can reach Azure, then ${retry} when the cluster shows Connected.'
        : empty(provisioningState)
          ? 'Arc cluster \'${clusterName}\' reports no provisioning state, ${stopped}. Inspect the cluster in Azure, then ${retry}.'
          : toLower(provisioningState) != 'succeeded'
            ? 'Arc cluster \'${clusterName}\' reports provisioning state ${provisioningState}, not Succeeded, ${stopped}. Wait for the operation on the cluster to finish, or repair its Arc connection if it failed, then ${retry}.'
            : ''
