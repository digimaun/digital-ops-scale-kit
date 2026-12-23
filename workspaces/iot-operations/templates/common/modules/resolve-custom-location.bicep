// resolve-custom-location.bicep
// -------------------------------------------------------------------------------------
// Reusable module: resolves a custom location from its full ARM resource ID.
//
// Accepts the full resource ID (e.g., from instance.extendedLocation.name),
// parses the name, declares the custom location as an existing resource, and
// outputs its key properties.
//
// The lookup is by name in the Site's subscription and resource group. The
// module fails before it reads anything when the ID is not a custom location
// ID, or names one in another subscription or resource group, so it never
// reads a custom location with the same name in the Site's resource group.
//
// The module boundary converts the runtime resource ID into a compile-time
// parameter, allowing the existing resource lookup that Bicep otherwise
// prohibits on runtime values.
// -------------------------------------------------------------------------------------

import { siteResourceProblem, supportedInstanceLayout } from '../site-scope.bicep'

@description('Full ARM resource ID of the custom location, in the Site\'s subscription and resource group.')
param customLocationResourceId string

@description('What owns the ID, as a refusal names it, such as "instance\'s custom location".')
param subject string = 'custom location'

var siteProblem = siteResourceProblem(subject, customLocationResourceId, 'Microsoft.ExtendedLocation/customLocations', supportedInstanceLayout())

resource customLocation 'Microsoft.ExtendedLocation/customLocations@2021-08-31-preview' existing = {
  name: empty(siteProblem) ? last(split(customLocationResourceId, '/')) : fail(siteProblem)
}

@description('Custom location name (parsed from resource ID).')
output name string = customLocation.name

@description('Full resource ID of the custom location.')
output id string = customLocation.id

@description('Kubernetes namespace associated with the custom location.')
output namespace string = customLocation.properties.namespace

@description('Full ARM resource ID of the host connected cluster. Empty when the custom location names none, which every reader of the cluster refuses.')
output hostResourceId string = customLocation.properties.?hostResourceId ?? ''

@description('Full ARM resource IDs of the cluster extensions the custom location serves.')
output clusterExtensionIds array = customLocation.properties.?clusterExtensionIds ?? []
