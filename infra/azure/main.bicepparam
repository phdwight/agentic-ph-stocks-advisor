// ---------------------------------------------------------------------------
// Bicep parameters file — override for your environment
// ---------------------------------------------------------------------------
using 'main.bicep'

param appName = 'phstocks'
param location = 'southeastasia'
param pgAdminUser = 'phadmin'
// Secrets — pass via CLI or environment variables:
//   az deployment group create ... \
//     --parameters main.bicepparam \
//     --parameters pgAdminPassword='<password>' \
//                  openaiApiKey='<key>' \
//                  flaskSecretKey='<random secret>' \
//                  tavilyApiKey='<key>' \
//                  langfusePublicKey='<key>' \
//                  langfuseSecretKey='<key>'
param pgAdminPassword = ''
param openaiApiKey = ''
param flaskSecretKey = ''
param tavilyApiKey = ''
param langfusePublicKey = ''
param langfuseSecretKey = ''
param langfuseHost = 'https://cloud.langfuse.com'
param langfuseEnvironment = 'production'
param openaiModel = 'gpt-4o-mini'
param imageTag = 'latest'
