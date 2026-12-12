// resolve-cluster.bicep
// -------------------------------------------------------------------------------------
// Reusable module: resolves a connected cluster from its full ARM resource ID.
//
// Accepts the full resource ID (e.g., from customLocation.properties.hostResourceId),
// parses the name, declares the cluster as an existing resource, and outputs
// its OIDC issuer URLs for workload identity federation. Clusters without
// workload identity do not expose oidcIssuerProfile, so those outputs are
// empty strings rather than failed output evaluations.
//
// The lookup is by name in the Site's subscription and resource group. The
// module fails before it reads anything when the ID is not an Arc cluster ID,
// or names one in another subscription or resource group, so it never reads a
// cluster with the same name in the Site's resource group.
//
// The module boundary converts the runtime resource ID into a compile-time
// parameter, allowing the existing resource lookup that Bicep otherwise
// prohibits on runtime values.
// -------------------------------------------------------------------------------------

import { siteResourceProblem, supportedInstanceLayout } from '../site-scope.bicep'

@description('Full ARM resource ID of the Arc-connected cluster, in the Site\'s subscription and resource group.')
param connectedClusterResourceId string

@description('What owns the ID, as a refusal names it, such as "custom location\'s host cluster".')
param subject string = 'Arc cluster'

var siteProblem = siteResourceProblem(subject, connectedClusterResourceId, 'Microsoft.Kubernetes/connectedClusters', supportedInstanceLayout())

resource connectedCluster 'Microsoft.Kubernetes/connectedClusters@2024-07-15-preview' existing = {
  name: empty(siteProblem) ? last(split(connectedClusterResourceId, '/')) : fail(siteProblem)
}

@description('Connected cluster name (parsed from resource ID).')
output name string = connectedCluster.name

@description('Full ARM resource ID of the connected cluster. Used by upgrade flow to compute the AIO Arc extension name via aioExtensionName(clusterResourceId), mirroring the install-time derivation.')
output id string = connectedCluster.id

@description('Public OIDC issuer URL for workload identity federation. Empty when the cluster has no OIDC issuer profile.')
output oidcIssuerUrl string = connectedCluster.properties.?oidcIssuerProfile.?issuerUrl ?? ''

@description('Self-hosted OIDC issuer URL (empty string if not configured).')
output selfHostedIssuerUrl string = connectedCluster.properties.?oidcIssuerProfile.?selfHostedIssuerUrl ?? ''
