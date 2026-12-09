param location string
param containerAppName string
param containerAppsEnvironmentId string
param containerImage string
param registryLoginServer string
param identityResourceId string
param persistentStorageName string
param keyVaultName string
param applicationInsightsConnectionString string
param tags object

var placeholderImage = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var isPlaceholder = containerImage == placeholderImage
var appPort = 7860
var effectivePort = isPlaceholder ? 80 : appPort

var plainEnvironment = [
  {
    name: 'PORT'
    value: string(effectivePort)
  }
  {
    name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
    value: applicationInsightsConnectionString
  }
  {
    name: 'DATA_DIR'
    value: '/mnt/data'
  }
  {
    name: 'SQLITE_DATA_DIR'
    value: '/mnt/data'
  }
  {
    name: 'SQLITE_JOURNAL_MODE'
    value: 'DELETE'
  }
  {
    name: 'GROQ_MODEL'
    value: 'openai/gpt-oss-120b'
  }
]

var appSecrets = [
  { envName: 'TELEGRAM_BOT_TOKEN', secretName: 'telegram-bot-token' }
  { envName: 'TELEGRAM_CHAT_ID', secretName: 'telegram-chat-id' }
  { envName: 'GROQ_API_KEY', secretName: 'groq-api-key' }
  { envName: 'DASHBOARD_USERNAME', secretName: 'dashboard-username' }
  { envName: 'DASHBOARD_PASSWORD', secretName: 'dashboard-password' }
  { envName: 'API_FOOTBALL_KEY', secretName: 'api-football-key' }
  { envName: 'API_KEY', secretName: 'api-key' }
  { envName: 'API_BEARER_TOKEN', secretName: 'api-bearer-token' }
]

resource keyVault 'Microsoft.KeyVault/vaults@2026-05-15' existing = {
  name: keyVaultName
}

resource keyVaultSecrets 'Microsoft.KeyVault/vaults/secrets@2026-05-15' existing = [
  for secret in appSecrets: {
    parent: keyVault
    name: secret.secretName
  }
]

var secretEnvironment = [
  for secret in appSecrets: {
    name: secret.envName
    secretRef: secret.secretName
  }
]

var keyVaultSecretReferences = [
  for (secret, index) in appSecrets: {
    name: secret.secretName
    #disable-next-line no-hardcoded-env-urls
    keyVaultUrl: 'https://${keyVaultName}.vault.azure.net/secrets/${keyVaultSecrets[index].name}'
    identity: identityResourceId
  }
]

resource app 'Microsoft.App/containerApps@2026-07-01' = {
  name: containerAppName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned, UserAssigned'
    userAssignedIdentities: {
      '${identityResourceId}': {}
    }
  }
  properties: {
    managedEnvironmentId: containerAppsEnvironmentId
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: effectivePort
        transport: 'auto'
        allowInsecure: false
        corsPolicy: {
          allowedOrigins: [
            '*'
          ]
          allowedMethods: [
            'GET'
            'POST'
            'OPTIONS'
          ]
          allowedHeaders: [
            '*'
          ]
          allowCredentials: false
        }
      }
      registries: [
        {
          server: registryLoginServer
          identity: identityResourceId
        }
      ]
      secrets: isPlaceholder ? [] : keyVaultSecretReferences
    }
    template: {
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
      volumes: [
        {
          name: 'persistent-data'
          storageType: 'AzureFile'
          storageName: persistentStorageName
        }
      ]
      containers: [
        {
          name: 'foot-predictor-bot'
          image: containerImage
          resources: {
            #disable-next-line BCP036
            cpu: json('"0.5"')
            memory: '1Gi'
          }
          volumeMounts: [
            {
              volumeName: 'persistent-data'
              mountPath: '/mnt/data'
            }
          ]
          env: concat(plainEnvironment, isPlaceholder ? [] : secretEnvironment)
          probes: [
            {
              type: 'Liveness'
              tcpSocket: {
                port: effectivePort
              }
              initialDelaySeconds: 30
              periodSeconds: 10
              failureThreshold: 3
            }
            {
              type: 'Readiness'
              tcpSocket: {
                port: effectivePort
              }
              initialDelaySeconds: 10
              periodSeconds: 10
              failureThreshold: 3
            }
          ]
        }
      ]
    }
  }
}

output fqdn string = app.properties.configuration.ingress.fqdn
