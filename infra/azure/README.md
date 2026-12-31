# azure

## Overview
Azure Bicep infrastructure-as-code templates (`main.bicep`, `main.bicepparam`) and operational shell scripts (`deploy.sh`, `teardown.sh`) for provisioning, updating, and tearing down the cloud deployment of PH Stocks Advisor on Azure Container Apps, Azure Database for PostgreSQL Flexible Server, Azure Container Registry, and Log Analytics.

## Interface
- **Bicep Parameters (`[main.bicep]`, `[main.bicepparam]`)**:
  - `appName` (`[main.bicep:appName]`): Application prefix string (default `'phstocks'`).
  - `location` (`[main.bicep:location]`): Azure region string (default `resourceGroup().location`; `'southeastasia'` in `[main.bicepparam]`).
  - `pgAdminUser` (`[main.bicep:pgAdminUser]`): PostgreSQL administrator username (default `'phadmin'`).
  - `pgAdminPassword` (`[main.bicep:pgAdminPassword]`): Secure PostgreSQL administrator password (required).
  - `deployApps` (`[main.bicep:deployApps]`): Create the mcp, web and worker apps (default `true`; set to `false` until the image is in the registry).
  - `llmProvider` (`[main.bicep:llmProvider]`): `'openai'` (default) or `'anthropic'`.
  - `openaiApiKey`, `anthropicApiKey` (`[main.bicep:openaiApiKey]`, `[main.bicep:anthropicApiKey]`): Secure LLM keys (default `''`; the one for the selected provider is needed).
  - `tavilyApiKey` (`[main.bicep:tavilyApiKey]`): Secure Tavily API key (default `''`).
  - `openaiModel` (`[main.bicep:openaiModel]`): OpenAI model name (default `'gpt-4o-mini'`).
  - `langfusePublicKey`, `langfuseSecretKey`, `langfuseHost`, `langfuseEnvironment` (`[main.bicep:langfusePublicKey]`, `[main.bicep:langfuseSecretKey]`, `[main.bicep:langfuseHost]`, `[main.bicep:langfuseEnvironment]`): Langfuse observability parameters.
  - `entraClientId`, `entraClientSecret`, `entraTenantId` (`[main.bicep:entraClientId]`, `[main.bicep:entraClientSecret]`, `[main.bicep:entraTenantId]`): Microsoft Entra ID OAuth parameters.
  - `googleClientId`, `googleClientSecret` (`[main.bicep:googleClientId]`, `[main.bicep:googleClientSecret]`): Google OAuth parameters.
  - `flaskSecretKey` (`[main.bicep:flaskSecretKey]`): Secure Flask session key (required; use a long random value).
  - `apiKeyEncryptionKey` (`[main.bicep:apiKeyEncryptionKey]`): Secure key for encrypting customers' own LLM keys (falls back to `flaskSecretKey`).
  - `webauthnRpId`, `webauthnOrigin` (`[main.bicep:webauthnRpId]`, `[main.bicep:webauthnOrigin]`): Passkey domain and exact https origin (empty = passkeys off).
  - `zeptomailApiKey`, `emailFromAddress`, `appBaseUrl` (`[main.bicep:zeptomailApiKey]`, `[main.bicep:emailFromAddress]`, `[main.bicep:appBaseUrl]`): Email delivery and the public base URL used in email links (defaults to `webauthnOrigin`, then the web app URL).
  - `pgSkuName`, `pgSkuTier` (`[main.bicep:pgSkuName]`, `[main.bicep:pgSkuTier]`): PostgreSQL SKU settings (defaults `'Standard_B1ms'`, `'Burstable'`).
  - `imageTag` (`[main.bicep:imageTag]`): Container image tag (default `'latest'`).
  - `webCpu`, `webMemory`, `workerCpu`, `workerMemory`, `mcpCpu`, `mcpMemory`, `redisCpu`, `redisMemory`, `redisMaxMemory` (`[main.bicep:webCpu]`, `[main.bicep:webMemory]`, `[main.bicep:workerCpu]`, `[main.bicep:workerMemory]`, `[main.bicep:mcpCpu]`, `[main.bicep:mcpMemory]`, `[main.bicep:redisCpu]`, `[main.bicep:redisMemory]`, `[main.bicep:redisMaxMemory]`): Container resource limits.
  - `webWorkers`, `pgPoolMax`, `redisMaxConnections`, `webMaxReplicas`, `workerMaxReplicas`, `celeryConcurrency` (`[main.bicep:webWorkers]`, `[main.bicep:pgPoolMax]`, `[main.bicep:redisMaxConnections]`, `[main.bicep:webMaxReplicas]`, `[main.bicep:workerMaxReplicas]`, `[main.bicep:celeryConcurrency]`): Concurrency, connection pool, and replica scaling parameters.
- **Bicep Outputs (`[main.bicep]`)**:
  - `acrLoginServer` (`[main.bicep:acrLoginServer]`): ACR login server hostname.
  - `acrName` (`[main.bicep:acrName]`): ACR resource name.
  - `webAppUrl` (`[main.bicep:webAppUrl]`): External HTTPS URL for the web Container App.
  - `pgServerFqdn` (`[main.bicep:pgServerFqdn]`): PostgreSQL Flexible Server FQDN.
  - `redisInternalFqdn` (`[main.bicep:redisInternalFqdn]`): Internal Redis Container App FQDN.
- **Deployment CLI (`[deploy.sh]`)**:
  - Flags: `--update` (`[deploy.sh:--update]`, rebuild/push the image and roll it out to the existing apps; no secrets needed) and `--infra-only` (`[deploy.sh:--infra-only]`, provision everything except the mcp, web and worker apps; no image push).
  - Deployment variables: `AZURE_RESOURCE_GROUP`, `AZURE_LOCATION`, `AZURE_APP_NAME`, `AZURE_PG_ADMIN_USER`, `AZURE_PG_PASSWORD`, `IMAGE_TAG`.
  - Application variables passed to Bicep: `LLM_PROVIDER`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_MODEL`, `TAVILY_API_KEY`, `LANGFUSE_*`, `ENTRA_*`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `FLASK_SECRET_KEY`, `API_KEY_ENCRYPTION_KEY`, `WEBAUTHN_RP_ID`, `WEBAUTHN_ORIGIN`, `ZEPTOMAIL_API_KEY`, `EMAIL_FROM_ADDRESS`, `APP_BASE_URL`. Other application settings use their code defaults.
  - Shell functions: `info`, `ok`, `warn`, `deploy_bicep <true|false>` (the argument is `deployApps`).
- **Teardown CLI (`[teardown.sh]`)**:
  - Flag: `--yes` (`[teardown.sh:--yes]`, skip confirmation prompt).
  - Environment variable: `AZURE_RESOURCE_GROUP` (`[teardown.sh:AZURE_RESOURCE_GROUP]`, default `'ph-stocks-advisor-rg'`).

## Invariants
- **Two-Phase Deploy** (`[deploy.sh:deploy_bicep]`): The mcp, web and worker apps run an image from the registry that the same template creates, so a full deploy runs Bicep with `deployApps=false`, pushes the image, then runs it again with `deployApps=true`.
- **Upgrading an Older Deployment** (`[deploy.sh:--update]`): Deployments made before the `mcp` app existed need one full `deploy.sh` run. Until then `--update`, and with it the `deploy-azure` CI job, stops with a message saying so.
- **Resource Group Scope & Constraints** (`[main.bicep:targetScope]`, `[main.bicep:appName]`, `[main.bicep:pgSkuTier]`): Bicep `targetScope` is `'resourceGroup'`; `appName` length must be between 3 and 16 characters; `pgSkuTier` must be `'Burstable'` or `'GeneralPurpose'`.
- **Optional Secret Sentinel** (`[main.bicep:secrets]`): Optional secret parameters (`openaiApiKey`, `anthropicApiKey`, `zeptomailApiKey`, `apiKeyEncryptionKey`, `tavilyApiKey`, `langfusePublicKey`, `langfuseSecretKey`, `entraClientId`, `entraClientSecret`, `googleClientId`, `googleClientSecret`) fall back to the literal string `'NOTSET'` when empty so Container App secret definitions remain valid; the application treats `'NOTSET'` as unset.
- **Internal Redis URL** (`[main.bicep:redisInternalUrl]`): Derived as `'redis://${appName}-redis:6379/0'` with internal TCP ingress on port `6379` (`minReplicas: 1`, `maxReplicas: 1`).
- **Ingress & Health Probe Boundaries** (`[main.bicep:webApp]`, `[main.bicep:mcpApp]`): `webApp` exposes external HTTPS ingress on `targetPort: 5000` with liveness and readiness probes targeting `GET /healthz`; `mcpApp` uses internal-only ingress (`external: false`) on `targetPort: 8000` because it has no authentication. The worker keeps at least one replica, since nothing scales on queue depth.
- **Fail-Fast Script Execution** (`[deploy.sh:set -euo pipefail]`, `[teardown.sh:set -euo pipefail]`): Both shell scripts run under `set -euo pipefail`. Except with `--update`, `deploy.sh` exits immediately if both LLM keys are missing, if `AZURE_PG_PASSWORD` is missing, or if `FLASK_SECRET_KEY` is missing or a placeholder. It always rejects unknown flags. `teardown.sh` requires interactive `'yes'` confirmation unless `--yes` is provided.

## Side Effects
- **Azure Resource Provisioning** (`[main.bicep]`, `[deploy.sh]`): Creates/updates an Azure Resource Group (`az group create`) and deploys Azure Container Registry (`acr`), Log Analytics Workspace (`logAnalytics`), PostgreSQL Flexible Server v16 (`pgServer`, firewall rule `AllowAzureServices`, database `ph_advisor`), Container Apps Managed Environment (`containerAppEnv`), and four Container Apps (`${appName}-redis`, `${appName}-mcp`, `${appName}-web`, `${appName}-worker`). There is no admin app: a `${appName}-admin` app left by an older deployment is not removed and must be deleted by hand.
- **Local Environment & Docker Operations** (`[deploy.sh]`): Sources `$PROJECT_ROOT/.env` if present, authenticates local Docker against ACR (`az acr login`), builds and pushes a `linux/amd64` container image, and rolls out updated images with `DEPLOY_TIMESTAMP` via `az containerapp update`.
- **Resource Group Deletion** (`[teardown.sh:az group delete]`): Initiates asynchronous deletion (`--yes --no-wait`) of the target Azure Resource Group and all contained resources.

## Verification
- Run: `pytest`
