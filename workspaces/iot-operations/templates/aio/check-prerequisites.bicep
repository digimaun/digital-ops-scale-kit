// check-prerequisites.bicep
// -------------------------------------------------------------------------------------
// Checks the Arc cluster that an AIO installation writes through, before any
// AIO write for the Site. It refuses a cluster that does not report
// connectivity status Connected and provisioning state Succeeded, with the
// state it reports and the next action, as arc-readiness.bicep decides. It
// never waits.
//
// Steps at subscription scope, such as the global Edge Site, and a host
// bootstrap that a composition runs first run before the check, so the
// refusal states that it stopped the Site before any AIO write.
//
// Reads only the cluster, and writes nothing.
// -------------------------------------------------------------------------------------

import { arcReadinessProblem } from '../common/arc-readiness.bicep'

@description('Name of the Arc cluster in the Site\'s resource group that AIO installs on.')
param clusterName string

resource cluster 'Microsoft.Kubernetes/connectedClusters@2024-07-15-preview' existing = {
  name: clusterName
}

var readinessRefusal = arcReadinessProblem(
  clusterName,
  cluster.properties.?connectivityStatus ?? '',
  cluster.properties.?provisioningState ?? '',
  'so Site Ops stopped this Site before any AIO write in resource group \'${resourceGroup().name}\'',
  'deploy again',
  'Check which extensions the cluster runs, connect it to Azure Arc again, then deploy again.'
)

@description('Full resource ID of the Arc cluster, which reports connectivity status Connected and provisioning state Succeeded. A cluster that does not fails the deployment with the reason.')
output clusterId string = empty(readinessRefusal) ? cluster.id : fail(readinessRefusal)
