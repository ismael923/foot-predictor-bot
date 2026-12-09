targetScope = 'subscription'

@minLength(1)
@maxLength(64)
param environmentName string

@minLength(1)
param location string

param sessionId string
param deployedBy string
param createdAt string
param deployerObjectId string

param resourceGroupName string = 'rg-foot-dev-97f5'
param containerAppName string = 'ca-foot-dev-97f5'
param containerAppsEnvironmentName string = 'cae-foot-dev-97f5'
param containerRegistryName string = 'crfootdev97f5'
param storageAccountName string = 'stfootdev97f5'
param fileShareName string = 'appdata'
param identityName string = 'id-foot-dev-97f5'
param keyVaultName string = 'kv-foot-dev-97f5'
param logAnalyticsWorkspaceName string = 'log-foot-dev-97f5'
param applicationInsightsName string = 'appi-foot-dev-97f5'
param containerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

var tags = {
  'app-onboard-skill': 'true'
  'app-onboard-session-id': sessionId
  'created-at': createdAt
  environment: environmentName
  'deployed-by': deployedBy
}

resource resourceGroup 'Microsoft.Resources/resourceGroups@2026-06-01' = {
  name: resourceGroupName
  location: location
  tags: tags
}

module logAnalytics './modules/log-analytics.bicep' = {
  name: 'logAnalytics'
  scope: resourceGroup
  params: {
    location: location
    workspaceName: logAnalyticsWorkspaceName
    tags: tags
  }
}

module keyVault './modules/key-vault.bicep' = {
  name: 'keyVault'
  scope: resourceGroup
  params: {
    location: location
    keyVaultName: keyVaultName
    tags: tags
  }
}

module persistentStorage './modules/persistent-storage.bicep' = {
  name: 'persistentStorage'
  scope: resourceGroup
  params: {
    location: location
    storageAccountName: storageAccountName
    fileShareName: fileShareName
    tags: tags
  }
}

module containerRegistry './modules/container-registry.bicep' = {
  name: 'containerRegistry'
  scope: resourceGroup
  params: {
    location: location
    registryName: containerRegistryName
    tags: tags
  }
}

module managedIdentity './modules/managed-identity.bicep' = {
  name: 'managedIdentity'
  scope: resourceGroup
  params: {
    location: location
    identityName: identityName
    tags: tags
  }
}

module applicationInsights './modules/application-insights.bicep' = {
  name: 'applicationInsights'
  scope: resourceGroup
  params: {
    location: location
    componentName: applicationInsightsName
    workspaceId: logAnalytics.outputs.workspaceId
    tags: tags
  }
}

module containerAppsEnvironment './modules/container-apps-environment.bicep' = {
  name: 'containerAppsEnvironment'
  scope: resourceGroup
  dependsOn: [
    logAnalytics
  ]
  params: {
    location: location
    environmentName: containerAppsEnvironmentName
    workspaceName: logAnalyticsWorkspaceName
    storageAccountName: persistentStorage.outputs.storageAccountName
    storageAccountKey: persistentStorage.outputs.storageAccountKey
    fileShareName: persistentStorage.outputs.fileShareName
    tags: tags
  }
}

module roleAssignments './modules/role-assignments.bicep' = {
  name: 'roleAssignments'
  scope: resourceGroup
  dependsOn: [
    keyVault
    containerRegistry
    managedIdentity
  ]
  params: {
    registryName: containerRegistryName
    keyVaultName: keyVaultName
    identityName: identityName
    deployerObjectId: deployerObjectId
  }
}

module containerApp './modules/container-app.bicep' = {
  name: 'containerApp'
  scope: resourceGroup
  dependsOn: [
    roleAssignments
  ]
  params: {
    location: location
    containerAppName: containerAppName
    containerAppsEnvironmentId: containerAppsEnvironment.outputs.environmentId
    containerImage: containerImage
    registryLoginServer: containerRegistry.outputs.loginServer
    identityResourceId: managedIdentity.outputs.identityResourceId
    persistentStorageName: 'persistent-data'
    keyVaultName: keyVaultName
    applicationInsightsConnectionString: applicationInsights.outputs.connectionString
    tags: tags
  }
}

output containerAppFqdn string = containerApp.outputs.fqdn
output resourceGroupId string = resourceGroup.id
