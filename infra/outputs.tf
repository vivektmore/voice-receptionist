# Every output that names an endpoint or a resource is sensitive: read one with
# `terraform output -raw <name>` and keep it out of anything committed.

output "app_url" {
  description = "The app's public address (PUBLIC_BASE_URL)."
  value       = local.public_base_url
  sensitive   = true
}

output "resource_group_name" {
  description = "The resource group holding everything."
  value       = azurerm_resource_group.main.name
  sensitive   = true
}

output "resource_group_id" {
  description = "Scope for the deploy workflow's role assignment (docs/deploying.md)."
  value       = azurerm_resource_group.main.id
  sensitive   = true
}

output "container_app_name" {
  description = "The app's container app, updated by the deploy workflow."
  value       = azurerm_container_app.app.name
  sensitive   = true
}

output "migration_job_name" {
  description = "The container apps job that runs `alembic upgrade head`."
  value       = azurerm_container_app_job.migrate.name
  sensitive   = true
}

output "seed_job_name" {
  description = "The container apps job that replaces providers, patients and appointments with synthetic data."
  value       = azurerm_container_app_job.seed.name
  sensitive   = true
}

output "communication_service_id" {
  description = "The ACS resource's Azure resource ID: the source of the Event Grid subscription (not ACS_RESOURCE_ID, the token audience)."
  value       = azurerm_communication_service.main.id
  sensitive   = true
}

output "recordings_storage_account_url" {
  description = "RECORDING_STORAGE_ACCOUNT_URL as the app has it."
  value       = trimsuffix(azurerm_storage_account.recordings.primary_blob_endpoint, "/")
  sensitive   = true
}
