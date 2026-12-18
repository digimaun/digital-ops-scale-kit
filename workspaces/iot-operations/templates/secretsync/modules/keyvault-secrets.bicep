// keyvault-secrets.bicep
// -------------------------------------------------------------------------------------
// Module of sync-secrets.bicep: writes Key Vault secrets in the vault's own
// resource group, which can be in another subscription than the caller's. The
// caller sets the module scope from the vault's resource ID.
// -------------------------------------------------------------------------------------

@description('Name of the Key Vault in this resource group.')
param keyVaultName string

@description('Names of the secrets to write. Each needs a value in secretValues.')
param secretNames array

@secure()
@description('Secret values keyed by secret name.')
param secretValues object

@description('Tags applied to the secrets.')
param tags object = {}

resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: keyVaultName
}

resource secrets 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = [for name in secretNames: {
  parent: keyVault
  name: name
  tags: tags
  properties: {
    value: secretValues[name]
  }
}]
