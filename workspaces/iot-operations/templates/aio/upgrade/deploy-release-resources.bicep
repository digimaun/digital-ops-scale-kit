// deploy-release-resources.bicep
// -------------------------------------------------------------------------------------
// Routes upgrade-time AIO child resources to a typed module for the selected
// control-plane API generation. Extension configuration remains in
// update-extensions.bicep.
//
// In aio-upgrade, checkedCustomLocationId records the custom location that
// check-upgrade-path verified. resolve-extensions already stopped the upgrade
// before any extension write when resolve-aio read another one, so a mismatch
// here comes from a parameter file on this step. It stops this step before it
// writes any release resource. The extension updates of earlier steps stay.
//
// Adding a new API version:
//   1. Extend @allowed on aioApiVersion.
//   2. Add one conditional module with the same parameter surface.
//   3. Add the matching version module under upgrade/modules/.
// -------------------------------------------------------------------------------------

@description('Name of the existing IoT Operations instance.')
param aioInstanceName string

@description('Full resource ID of the custom location associated with the instance.')
param customLocationId string

@description('Full resource ID of the custom location that check-upgrade-path verified. When set, this step fails before any write if customLocationId names another custom location, compared without regard to case. Empty when no check ran.')
param checkedCustomLocationId string = ''

@description('IoT Operations API version for release-required resource deployment.')
@allowed([
  '2025-10-01'
  '2026-03-01'
  '2026-07-01'
  '2026-10-01'
])
param aioApiVersion string

@description('Release-owned AIO settings that distinguish releases sharing an ARM API generation.')
param aioReleaseConfiguration object = {}

@description('Resolved features of the existing IoT Operations instance.')
param features object = {}

var checkedLocation = empty(checkedCustomLocationId) || toLower(customLocationId) == toLower(checkedCustomLocationId)
  ? customLocationId
  : fail('${empty(customLocationId) ? 'deploy-release-resources has no custom location to write through' : 'deploy-release-resources would write through the custom location ${customLocationId}'}, but check-upgrade-path checked ${checkedCustomLocationId}, so it stopped before it wrote any release resource. Earlier steps may have updated the AIO extensions. Remove any custom customLocationId override from your own parameter files so the step uses the custom location that check-upgrade-path checked, then run aio-upgrade again.')

module releaseResources_2025 './modules/deploy-release-resources-2025-10-01.bicep' = if (aioApiVersion == '2025-10-01') {
  name: 'deploy-release-resources-2025-10-${uniqueString(aioInstanceName)}'
  params: {
    aioInstanceName: aioInstanceName
    aioReleaseConfiguration: aioReleaseConfiguration
    customLocationId: checkedLocation
    features: features
  }
}

module releaseResources_2026_03 './modules/deploy-release-resources-2026-03-01.bicep' = if (aioApiVersion == '2026-03-01') {
  name: 'deploy-release-resources-2026-03-${uniqueString(aioInstanceName)}'
  params: {
    aioInstanceName: aioInstanceName
    aioReleaseConfiguration: aioReleaseConfiguration
    customLocationId: checkedLocation
    features: features
  }
}

module releaseResources_2026_07 './modules/deploy-release-resources-2026-07-01.bicep' = if (aioApiVersion == '2026-07-01') {
  name: 'deploy-release-resources-2026-07-${uniqueString(aioInstanceName)}'
  params: {
    aioInstanceName: aioInstanceName
    aioReleaseConfiguration: aioReleaseConfiguration
    customLocationId: checkedLocation
    features: features
  }
}

module releaseResources_2026_10 './modules/deploy-release-resources-2026-10-01.bicep' = if (aioApiVersion == '2026-10-01') {
  name: 'deploy-release-resources-2026-10-${uniqueString(aioInstanceName)}'
  params: {
    aioInstanceName: aioInstanceName
    aioReleaseConfiguration: aioReleaseConfiguration
    customLocationId: checkedLocation
    features: features
  }
}
