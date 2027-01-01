// ---------------------------------------------------------------------------
// PH Stocks Advisor — Azure Infrastructure (Bicep)
//
// Deploys:
//   1. Azure Container Registry (ACR)
//   2. Azure Database for PostgreSQL — Flexible Server
//   3. Log Analytics Workspace
//   4. Azure Container Apps Environment
//   5. Container App: redis (Redis 7 Alpine — fast, no managed-service wait)
//   6. Container App: mcp (PSE data tools, internal only)
//   7. Container App: web (Flask)
//   8. Container App: worker (Celery)
//
// Apps 6-8 run the image from the registry in step 1, so they can only be
// created once it has been pushed. deploy.sh therefore deploys twice: first
// with deployApps=false, then — after the push — with deployApps=true.
//
// NOTE: Redis runs as a Container App instead of Azure Cache for Redis
// because the managed service takes 20-40 min to provision.
// ---------------------------------------------------------------------------

targetScope = 'resourceGroup'

// ── Parameters ──────────────────────────────────────────────────────────────

@description('Base name prefix for all resources (lowercase, no special chars).')
@minLength(3)
@maxLength(16)
param appName string = 'phstocks'

@description('Azure region for all resources.')
param location string = resourceGroup().location

@description('PostgreSQL administrator login name.')
param pgAdminUser string = 'phadmin'

@secure()
@description('PostgreSQL administrator password.')
param pgAdminPassword string

@description('Create the web, worker and mcp apps. Set to false until the image exists in the registry.')
param deployApps bool = true

@description('Default LLM provider.')
@allowed(['openai', 'anthropic'])
param llmProvider string = 'openai'

@secure()
@description('OpenAI API key (required when any agent runs on OpenAI).')
param openaiApiKey string = ''

@secure()
@description('Anthropic API key (required when any agent runs on Anthropic).')
param anthropicApiKey string = ''

@secure()
@description('Tavily API key (optional — leave empty to skip web search).')
param tavilyApiKey string = ''

@description('OpenAI model for the large tier (legacy OPENAI_MODEL variable).')
param openaiModel string = 'gpt-4o-mini'

@secure()
@description('Langfuse public key (optional — for tracing).')
param langfusePublicKey string = ''

@secure()
@description('Langfuse secret key (optional — for tracing).')
param langfuseSecretKey string = ''

@description('Langfuse host (e.g. https://cloud.langfuse.com).')
param langfuseHost string = 'https://cloud.langfuse.com'

@description('Langfuse tracing environment label.')
param langfuseEnvironment string = 'production'

@secure()
@description('Microsoft Entra ID application (client) ID (optional — leave empty to disable auth).')
param entraClientId string = ''

@secure()
@description('Microsoft Entra ID client secret.')
param entraClientSecret string = ''

@description('Microsoft Entra ID tenant ID (or "common" for multi-tenant).')
param entraTenantId string = 'common'

@secure()
@description('Flask session signing key. Use a long random value.')
param flaskSecretKey string

@secure()
@description('Optional dedicated key for encrypting customer BYOK API keys (falls back to flaskSecretKey when empty).')
param apiKeyEncryptionKey string = ''

@secure()
@description('Google OAuth2 client ID (optional — leave empty to disable Google login).')
param googleClientId string = ''

@secure()
@description('Google OAuth2 client secret.')
param googleClientSecret string = ''

@description('WebAuthn relying-party ID — the domain passkeys bind to (optional — leave empty to disable passkeys).')
param webauthnRpId string = ''

@description('Exact https origin that passkeys are verified against, e.g. https://stocks.example.com.')
param webauthnOrigin string = ''

@secure()
@description('ZeptoMail API key (optional — without it emails are only logged).')
param zeptomailApiKey string = ''

@description('Verified sender address for ZeptoMail.')
param emailFromAddress string = ''

@description('Public base URL used in email links (defaults to webauthnOrigin, then the web app URL).')
param appBaseUrl string = ''

@description('PostgreSQL SKU name. Use Standard_B1ms (Burstable) for low traffic, Standard_D2ds_v5 (GeneralPurpose) for high traffic.')
param pgSkuName string = 'Standard_B1ms'

@description('PostgreSQL SKU tier. Must match pgSkuName: Burstable for B-series, GeneralPurpose for D-series.')
@allowed(['Burstable', 'GeneralPurpose'])
param pgSkuTier string = 'Burstable'

@description('Docker image tag to deploy.')
param imageTag string = 'latest'

// ── Scaling parameters ──────────────────────────────────────────────────────
// Defaults are sized for hobby / low-traffic (~100 users/month).
// Override via deploy parameters for higher tiers — see README.

@description('Web container CPU cores. 0.25 hobby, 0.5 small, 2 high traffic.')
param webCpu string = '0.25'

@description('Web container memory. 0.5Gi hobby, 1Gi small, 4Gi high traffic.')
param webMemory string = '0.5Gi'

@description('Worker container CPU cores. 0.25 hobby, 0.5 small, 1 high traffic.')
param workerCpu string = '0.25'

@description('Worker container memory. 0.5Gi hobby, 1Gi small, 2Gi high traffic.')
param workerMemory string = '0.5Gi'

@description('MCP data-server container CPU cores. 0.25 hobby, 0.5 small, 1 high traffic.')
param mcpCpu string = '0.25'

@description('MCP data-server container memory. 0.5Gi hobby, 1Gi small, 2Gi high traffic.')
param mcpMemory string = '0.5Gi'

@description('Redis container CPU cores. 0.25 hobby/small, 0.5 high traffic.')
param redisCpu string = '0.25'

@description('Redis container memory. 0.5Gi hobby/small, 1Gi high traffic.')
param redisMemory string = '0.5Gi'

@description('Redis maxmemory limit. 64mb hobby, 128mb small, 512mb high traffic.')
param redisMaxMemory string = '64mb'

@description('Gunicorn worker processes. 1 hobby, 2 small, 4 high traffic.')
param webWorkers string = '1'

@description('Max PostgreSQL connections in the pool. 5 hobby, 10 small, 20 high traffic.')
param pgPoolMax string = '5'

@description('Max Redis connections in the shared pool. 10 hobby, 20 small, 50 high traffic.')
param redisMaxConnections string = '10'

@description('Max web replicas for autoscaling. 1 hobby, 3 small, 10 high traffic.')
param webMaxReplicas int = 1

@description('Max worker replicas for autoscaling. 1 hobby, 3 small, 10 high traffic.')
param workerMaxReplicas int = 1

@description('Celery worker concurrency (prefork processes). 2 hobby, 4 small/high traffic.')
param celeryConcurrency string = '2'

// ── Derived names ───────────────────────────────────────────────────────────

var uniqueSuffix = uniqueString(resourceGroup().id)
var acrName = '${appName}acr${uniqueSuffix}'
var pgServerName = '${appName}-pg-${uniqueSuffix}'
var logAnalyticsName = '${appName}-logs-${uniqueSuffix}'
var envName = '${appName}-env'
var pgDatabaseName = 'ph_advisor'

// ── Container Registry ──────────────────────────────────────────────────────

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: acrName
  location: location
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: true
  }
}

// ── Log Analytics ───────────────────────────────────────────────────────────

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: logAnalyticsName
  location: location
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
  }
}

// ── Azure Database for PostgreSQL — Flexible Server ─────────────────────────

resource pgServer 'Microsoft.DBforPostgreSQL/flexibleServers@2023-06-01-preview' = {
  name: pgServerName
  location: location
  sku: {
    name: pgSkuName
    tier: pgSkuTier
  }
  properties: {
    version: '16'
    administratorLogin: pgAdminUser
    administratorLoginPassword: pgAdminPassword
    storage: {
      storageSizeGB: 32
    }
    backup: {
      backupRetentionDays: 7
      geoRedundantBackup: 'Disabled'
    }
    highAvailability: {
      mode: 'Disabled'
    }
  }
}

// Allow Azure services to connect to the database
resource pgFirewallRule 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2023-06-01-preview' = {
  parent: pgServer
  name: 'AllowAzureServices'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
}

// Create the application database
resource pgDatabase 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2023-06-01-preview' = {
  parent: pgServer
  name: pgDatabaseName
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

// ── Container Apps Environment ──────────────────────────────────────────────

resource containerAppEnv 'Microsoft.App/managedEnvironments@2023-05-01' = {
  name: envName
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
  }
}

// ── Container App: Redis ────────────────────────────────────────────────────
// Runs Redis 7 Alpine as an internal-only container app (deploys in seconds).

resource redisApp 'Microsoft.App/containerApps@2023-05-01' = {
  name: '${appName}-redis'
  location: location
  properties: {
    managedEnvironmentId: containerAppEnv.id
    configuration: {
      ingress: {
        external: false
        targetPort: 6379
        exposedPort: 6379
        transport: 'tcp'
      }
    }
    template: {
      containers: [
        {
          name: 'redis'
          image: 'docker.io/redis:7-alpine'
          command: ['redis-server']
          args: ['--maxmemory', redisMaxMemory, '--maxmemory-policy', 'allkeys-lru']
          resources: {
            cpu: json(redisCpu)
            memory: redisMemory
          }
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
}

// ── Shared environment variables (mirroring docker-compose) ─────────────────

// Internal apps are reached by their short app name (not FQDN)
var redisInternalUrl = 'redis://${appName}-redis:6379/0'
var mcpInternalUrl = 'http://${appName}-mcp/mcp'
var webAppOrigin = 'https://${appName}-web.${containerAppEnv.properties.defaultDomain}'
var publicBaseUrl = !empty(appBaseUrl) ? appBaseUrl : (!empty(webauthnOrigin) ? webauthnOrigin : webAppOrigin)

// The MCP server runs every external data and web-search call.
var mcpEnv = [
  { name: 'MCP_HOST', value: '0.0.0.0' }
  { name: 'MCP_PORT', value: '8000' }
  { name: 'TAVILY_API_KEY', secretRef: 'tavily-api-key' }
  { name: 'HTTP_TIMEOUT', value: '15' }
  { name: 'TIMEZONE', value: 'Asia/Manila' }
]

var sharedEnv = [
  { name: 'LLM_PROVIDER', value: llmProvider }
  { name: 'OPENAI_API_KEY', secretRef: 'openai-api-key' }
  { name: 'ANTHROPIC_API_KEY', secretRef: 'anthropic-api-key' }
  { name: 'OPENAI_MODEL', value: openaiModel }
  { name: 'MCP_SERVER_URL', value: mcpInternalUrl }
  { name: 'TAVILY_API_KEY', secretRef: 'tavily-api-key' }
  { name: 'DB_BACKEND', value: 'postgres' }
  { name: 'POSTGRES_DSN', secretRef: 'postgres-dsn' }
  { name: 'REDIS_URL', secretRef: 'redis-url' }
  { name: 'HTTP_TIMEOUT', value: '15' }
  { name: 'TIMEZONE', value: 'Asia/Manila' }
  { name: 'OUTPUT_DIR', value: '/app/output' }
  { name: 'LANGFUSE_PUBLIC_KEY', secretRef: 'langfuse-public-key' }
  { name: 'LANGFUSE_SECRET_KEY', secretRef: 'langfuse-secret-key' }
  { name: 'LANGFUSE_HOST', value: langfuseHost }
  { name: 'LANGFUSE_TRACING_ENABLED', value: 'true' }
  { name: 'LANGFUSE_TRACING_ENVIRONMENT', value: langfuseEnvironment }
  { name: 'ENTRA_CLIENT_ID', secretRef: 'entra-client-id' }
  { name: 'ENTRA_CLIENT_SECRET', secretRef: 'entra-client-secret' }
  { name: 'ENTRA_TENANT_ID', value: entraTenantId }
  { name: 'ENTRA_REDIRECT_PATH', value: '/auth/callback' }
  { name: 'FLASK_SECRET_KEY', secretRef: 'flask-secret-key' }
  { name: 'API_KEY_ENCRYPTION_KEY', secretRef: 'api-key-encryption-key' }
  { name: 'GOOGLE_CLIENT_ID', secretRef: 'google-client-id' }
  { name: 'GOOGLE_CLIENT_SECRET', secretRef: 'google-client-secret' }
  { name: 'GOOGLE_REDIRECT_PATH', value: '/auth/google/callback' }
  { name: 'WEBAUTHN_RP_ID', value: webauthnRpId }
  { name: 'WEBAUTHN_ORIGIN', value: webauthnOrigin }
  { name: 'ZEPTOMAIL_API_KEY', secretRef: 'zeptomail-api-key' }
  { name: 'EMAIL_FROM_ADDRESS', value: emailFromAddress }
  { name: 'APP_BASE_URL', value: publicBaseUrl }
  // Gunicorn tuning — custom gevent worker skips SSL monkey-patching
  // to avoid infinite recursion on Python 3.12+ with OpenSSL ≥ 3.5
  { name: 'WEB_WORKERS', value: webWorkers }
  { name: 'WEB_WORKER_CLASS', value: 'ph_stocks_advisor.web.worker.GeventWorkerNoSSL' }
  { name: 'WEB_WORKER_CONNECTIONS', value: '1000' }
  { name: 'WEB_TIMEOUT', value: '120' }
  // Connection pools
  { name: 'PG_POOL_MIN', value: '2' }
  { name: 'PG_POOL_MAX', value: pgPoolMax }
  { name: 'REDIS_MAX_CONNECTIONS', value: redisMaxConnections }
]

var secrets = [
  { name: 'openai-api-key', value: empty(openaiApiKey) ? 'NOTSET' : openaiApiKey }
  { name: 'anthropic-api-key', value: empty(anthropicApiKey) ? 'NOTSET' : anthropicApiKey }
  { name: 'zeptomail-api-key', value: empty(zeptomailApiKey) ? 'NOTSET' : zeptomailApiKey }
  { name: 'tavily-api-key', value: empty(tavilyApiKey) ? 'NOTSET' : tavilyApiKey }
  { name: 'postgres-dsn', value: 'postgresql://${uriComponent(pgAdminUser)}:${uriComponent(pgAdminPassword)}@${pgServer.properties.fullyQualifiedDomainName}:5432/${pgDatabaseName}?sslmode=require' }
  { name: 'redis-url', value: redisInternalUrl }
  { name: 'langfuse-public-key', value: empty(langfusePublicKey) ? 'NOTSET' : langfusePublicKey }
  { name: 'langfuse-secret-key', value: empty(langfuseSecretKey) ? 'NOTSET' : langfuseSecretKey }
  { name: 'entra-client-id', value: empty(entraClientId) ? 'NOTSET' : entraClientId }
  { name: 'entra-client-secret', value: empty(entraClientSecret) ? 'NOTSET' : entraClientSecret }
  { name: 'flask-secret-key', value: flaskSecretKey }
  { name: 'api-key-encryption-key', value: empty(apiKeyEncryptionKey) ? 'NOTSET' : apiKeyEncryptionKey }
  { name: 'google-client-id', value: empty(googleClientId) ? 'NOTSET' : googleClientId }
  { name: 'google-client-secret', value: empty(googleClientSecret) ? 'NOTSET' : googleClientSecret }
  { name: 'acr-password', value: acr.listCredentials().passwords[0].value }
]

var mcpSecrets = [
  { name: 'tavily-api-key', value: empty(tavilyApiKey) ? 'NOTSET' : tavilyApiKey }
  { name: 'acr-password', value: acr.listCredentials().passwords[0].value }
]

var registries = [
  {
    server: acr.properties.loginServer
    username: acr.listCredentials().username
    passwordSecretRef: 'acr-password'
  }
]

var imageName = '${acr.properties.loginServer}/ph-stocks-advisor:${imageTag}'

// ── Container App: mcp ──────────────────────────────────────────────────────
// Internal only: the worker and web apps are its only clients, and it has no
// authentication of its own.

resource mcpApp 'Microsoft.App/containerApps@2023-05-01' = if (deployApps) {
  name: '${appName}-mcp'
  location: location
  properties: {
    managedEnvironmentId: containerAppEnv.id
    configuration: {
      ingress: {
        external: false
        targetPort: 8000
        transport: 'auto'
        allowInsecure: true // plain HTTP inside the environment
      }
      registries: registries
      secrets: mcpSecrets
    }
    template: {
      containers: [
        {
          name: 'mcp'
          image: imageName
          command: ['ph-advisor-mcp']
          resources: {
            cpu: json(mcpCpu)
            memory: mcpMemory
          }
          env: mcpEnv
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
}

// ── Container App: web ──────────────────────────────────────────────────────

resource webApp 'Microsoft.App/containerApps@2023-05-01' = if (deployApps) {
  name: '${appName}-web'
  location: location
  properties: {
    managedEnvironmentId: containerAppEnv.id
    configuration: {
      ingress: {
        external: true
        targetPort: 5000
        transport: 'auto'
        allowInsecure: false
      }
      registries: registries
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: 'web'
          image: imageName
          command: ['ph-advisor-web']
          args: ['--host', '0.0.0.0', '--port', '5000']
          // Gunicorn with gevent workers handles SSE streams
          // efficiently — each stream is a lightweight greenlet.
          resources: {
            cpu: json(webCpu)
            memory: webMemory
          }
          env: sharedEnv
          probes: [
            {
              type: 'liveness'
              httpGet: {
                path: '/healthz'
                port: 5000
              }
              initialDelaySeconds: 10
              periodSeconds: 15
              failureThreshold: 3
              timeoutSeconds: 5
            }
            {
              type: 'readiness'
              httpGet: {
                path: '/healthz'
                port: 5000
              }
              initialDelaySeconds: 5
              periodSeconds: 10
              failureThreshold: 3
              timeoutSeconds: 5
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: webMaxReplicas
        rules: [
          {
            name: 'http-scaling'
            http: {
              metadata: {
                concurrentRequests: '100'
              }
            }
          }
        ]
      }
    }
  }
}

// ── Container App: worker ───────────────────────────────────────────────────

resource workerApp 'Microsoft.App/containerApps@2023-05-01' = if (deployApps) {
  name: '${appName}-worker'
  location: location
  properties: {
    managedEnvironmentId: containerAppEnv.id
    configuration: {
      registries: registries
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: 'worker'
          image: imageName
          command: ['celery']
          args: ['-A', 'ph_stocks_advisor.web.celery_app:celery_app', 'worker', '--loglevel=info', '--concurrency=${celeryConcurrency}', '--pool=prefork']
          resources: {
            cpu: json(workerCpu)
            memory: workerMemory
          }
          env: sharedEnv
        }
      ]
      scale: {
        // Nothing scales on queue depth, so at zero replicas queued analyses
        // would never start.
        minReplicas: 1
        maxReplicas: workerMaxReplicas
      }
    }
  }
}

// ── Outputs ─────────────────────────────────────────────────────────────────

output acrLoginServer string = acr.properties.loginServer
output acrName string = acr.name
output webAppUrl string = webAppOrigin
output pgServerFqdn string = pgServer.properties.fullyQualifiedDomainName
output redisInternalFqdn string = redisApp.properties.configuration.ingress.fqdn
