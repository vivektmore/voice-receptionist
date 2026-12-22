# Azure infrastructure for the receptionist: one resource group holding the app, its
# database, telephony (ACS), Voice Live, recording storage and a budget. State is local and
# git-ignored. Owner steps that Terraform does not do are in docs/deploying.md.

terraform {
  required_version = ">= 1.17.0, < 2.0.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}

provider "azurerm" {
  features {}

  # The recordings account allows no shared keys, so storage data-plane calls use Entra ID.
  storage_use_azuread = true
}

locals {
  tags = {
    project = "voice-receptionist"
    env     = "prod"
    owner   = "vivek"
  }

  # Globally unique names take a random suffix, so no real resource name is committed.
  suffix = random_string.suffix.result

  app_name = "receptionist"
  db_name  = "receptionist-db"

  db_user     = "receptionist"
  db_database = "receptionist"
  # Inside the environment, a TCP app is reached by its name and exposed port.
  database_url = "postgresql+psycopg://${local.db_user}:${random_password.db.result}@${local.db_name}:5432/${local.db_database}"

  # The app's public address: an external app's FQDN is its name under the environment's
  # default domain. Built here, not read from the app, because the app needs it itself.
  public_base_url = "https://${local.app_name}.${azurerm_container_app_environment.main.default_domain}"

  voice_live_endpoint = "https://${azurerm_cognitive_account.voice_live.custom_subdomain_name}.services.ai.azure.com"

  # The postgres:16-alpine image runs as uid/gid 70. Azure Files (SMB) cannot chown, so the
  # mount presents every file as that user with the modes Postgres insists on for its data
  # directory (0700). See docs/deploying.md for the caveats of Postgres on Azure Files.
  db_mount_options = "uid=70,gid=70,dir_mode=0700,file_mode=0600,mfsymlinks"

  # Settings shared by the app and the migration job.
  app_secrets = {
    "database-url"          = local.database_url
    "access-key"            = var.access_key
    "acs-connection-string" = azurerm_communication_service.main.primary_connection_string
    "voice-live-api-key"    = azurerm_cognitive_account.voice_live.primary_access_key
  }
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

resource "random_password" "db" {
  length  = 32
  special = false
}

resource "azurerm_resource_group" "main" {
  name     = "rg-voice-receptionist"
  location = var.location
  tags     = local.tags
}

# --- Budget: alerts at half and all of monthly_budget_amount ---

resource "azurerm_consumption_budget_resource_group" "main" {
  name              = "budget-voice-receptionist"
  resource_group_id = azurerm_resource_group.main.id
  amount            = var.monthly_budget_amount
  time_grain        = "Monthly"

  time_period {
    # Budgets start on the first of a month; fixed at the first apply.
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp())
  }

  notification {
    enabled        = true
    operator       = "GreaterThanOrEqualTo"
    threshold      = 50
    threshold_type = "Actual"
    contact_emails = [var.budget_alert_email]
  }

  notification {
    enabled        = true
    operator       = "GreaterThanOrEqualTo"
    threshold      = 100
    threshold_type = "Actual"
    contact_emails = [var.budget_alert_email]
  }

  lifecycle {
    ignore_changes = [time_period]
  }
}

# --- Logs: capped so a noisy app cannot run up the bill ---

resource "azurerm_log_analytics_workspace" "main" {
  name                = "log-voice-receptionist"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.5
  tags                = local.tags
}

# --- Failure alert: an email when the app logs an error or a call ends as one ---

resource "azurerm_monitor_action_group" "owner" {
  name                = "ag-voice-receptionist"
  resource_group_name = azurerm_resource_group.main.name
  short_name          = "receptionist"
  tags                = local.tags

  email_receiver {
    name                    = "owner"
    email_address           = var.budget_alert_email
    use_common_alert_schema = true
  }
}

resource "azurerm_monitor_scheduled_query_rules_alert_v2" "failures" {
  name                = "alert-voice-receptionist-failures"
  display_name        = "Voice receptionist: a call failed or the app logged an error"
  description         = "What to do: docs/operations.md, When something is wrong."
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  scopes              = [azurerm_log_analytics_workspace.main.id]
  severity            = 1
  tags                = local.tags

  # The window is longer than the interval, so a line that reaches the workspace a few minutes
  # late is still counted.
  evaluation_frequency = "PT15M"
  window_duration      = "PT30M"

  # One email when failures start and one when they stop, not one per check.
  auto_mitigation_enabled = true

  # The log table exists only once a container has written to it, so on the first apply Azure
  # would refuse the query.
  skip_query_validation = true

  criteria {
    # A call can fail without an ERROR line (its audio never connected, for one), so its
    # outcome counts too. The field names come from log_setup.py and calls_log.py.
    query                   = <<-KQL
      ContainerAppConsoleLogs_CL
      | where ContainerAppName_s == "${local.app_name}"
      | extend entry = parse_json(Log_s)
      | where tostring(entry.level) == "ERROR"
          or (tostring(entry.event) == "call_finished" and tostring(entry.outcome) == "error")
    KQL
    time_aggregation_method = "Count"
    operator                = "GreaterThan"
    threshold               = 0
  }

  action {
    action_groups = [azurerm_monitor_action_group.owner.id]
  }
}

# --- Telephony and Voice Live ---

resource "azurerm_communication_service" "main" {
  name                = "acs-receptionist-${local.suffix}"
  resource_group_name = azurerm_resource_group.main.name
  data_location       = "United States"
  tags                = local.tags
}

# Voice Live runs on a Foundry (AI Services) resource. Its models are fully managed, so no
# model deployment is created. The app authenticates with the resource's key, held as a
# container app secret.
resource "azurerm_cognitive_account" "voice_live" {
  name                       = "ais-receptionist-${local.suffix}"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  kind                       = "AIServices"
  sku_name                   = "S0"
  custom_subdomain_name      = "ais-receptionist-${local.suffix}"
  project_management_enabled = true
  local_auth_enabled         = true
  tags                       = local.tags

  identity {
    type = "SystemAssigned"
  }
}

# --- Recordings: Blob Storage reached only with the app's managed identity ---

resource "azurerm_storage_account" "recordings" {
  name                            = "strec${local.suffix}"
  resource_group_name             = azurerm_resource_group.main.name
  location                        = azurerm_resource_group.main.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  tags                            = local.tags
}

resource "azurerm_storage_container" "recordings" {
  name                  = "recordings"
  storage_account_id    = azurerm_storage_account.recordings.id
  container_access_type = "private"
}

resource "azurerm_role_assignment" "app_recordings" {
  scope                = azurerm_storage_container.recordings.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_container_app.app.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

# --- Database files: an Azure Files share mounted into the Postgres container ---

# Container Apps mounts SMB shares with the account key, so this account (unlike the
# recordings one) keeps shared keys; it holds only the database share.
resource "azurerm_storage_account" "db" {
  name                            = "stpg${local.suffix}"
  resource_group_name             = azurerm_resource_group.main.name
  location                        = azurerm_resource_group.main.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  tags                            = local.tags
}

resource "azurerm_storage_share" "db" {
  name               = "pgdata"
  storage_account_id = azurerm_storage_account.db.id
  quota              = 5
  enabled_protocol   = "SMB"
}

# --- Container Apps ---

resource "azurerm_container_app_environment" "main" {
  name                       = "cae-voice-receptionist"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id
  tags                       = local.tags

  # Azure gives every new environment this profile; declaring it keeps plans from drifting.
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

resource "azurerm_container_app_environment_storage" "db" {
  name                         = "pgdata"
  container_app_environment_id = azurerm_container_app_environment.main.id
  account_name                 = azurerm_storage_account.db.name
  share_name                   = azurerm_storage_share.db.name
  access_key                   = azurerm_storage_account.db.primary_access_key
  access_mode                  = "ReadWrite"
}

# Postgres: exactly one replica, always on. Two Postgres processes must never share the data
# directory, so it never scales out, and it is reached only inside the environment over TCP.
resource "azurerm_container_app" "db" {
  name                         = local.db_name
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  tags                         = local.tags

  secret {
    name  = "postgres-password"
    value = random_password.db.result
  }

  ingress {
    external_enabled = false
    transport        = "tcp"
    target_port      = 5432
    exposed_port     = 5432

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas                     = 1
    max_replicas                     = 1
    termination_grace_period_seconds = 60

    container {
      name   = "postgres"
      image  = "docker.io/library/postgres:16.11-alpine"
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name  = "POSTGRES_USER"
        value = local.db_user
      }
      env {
        name  = "POSTGRES_DB"
        value = local.db_database
      }
      env {
        name        = "POSTGRES_PASSWORD"
        secret_name = "postgres-password"
      }
      env {
        # A directory below the mount point, as the image's documentation advises for
        # mounted volumes.
        name  = "PGDATA"
        value = "/var/lib/postgresql/data/pgdata"
      }

      volume_mounts {
        name = "pgdata"
        path = "/var/lib/postgresql/data"
      }
    }

    volume {
      name          = "pgdata"
      storage_type  = "AzureFile"
      storage_name  = azurerm_container_app_environment_storage.db.name
      mount_options = local.db_mount_options
    }
  }
}

# The app: scales to zero when idle and never past one replica, because calls in progress
# are held in the process's memory (docs/running-locally.md, "One replica only").
resource "azurerm_container_app" "app" {
  name                         = local.app_name
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type = "SystemAssigned"
  }

  dynamic "secret" {
    for_each = local.app_secrets
    content {
      name  = secret.key
      value = secret.value
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8000
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.app_min_replicas
    max_replicas = 1

    container {
      name   = "app"
      image  = var.app_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name        = "DATABASE_URL"
        secret_name = "database-url"
      }
      env {
        name        = "ACCESS_KEY"
        secret_name = "access-key"
      }
      env {
        name        = "ACS_CONNECTION_STRING"
        secret_name = "acs-connection-string"
      }
      env {
        name  = "ACS_RESOURCE_ID"
        value = var.acs_resource_id
      }
      # Phone settings are set only when given; without them the app takes browser calls only.
      dynamic "env" {
        for_each = nonsensitive(var.acs_phone_number != "") ? ["ACS_PHONE_NUMBER"] : []
        content {
          name  = env.value
          value = var.acs_phone_number
        }
      }
      dynamic "env" {
        for_each = nonsensitive(var.allowed_caller_numbers != "") ? ["ALLOWED_CALLER_NUMBERS"] : []
        content {
          name  = env.value
          value = var.allowed_caller_numbers
        }
      }
      env {
        name  = "VOICE_LIVE_ENDPOINT"
        value = local.voice_live_endpoint
      }
      env {
        name        = "VOICE_LIVE_API_KEY"
        secret_name = "voice-live-api-key"
      }
      env {
        name  = "VOICE_LIVE_MODEL"
        value = var.voice_live_model
      }
      env {
        name  = "VOICE_LIVE_VOICE"
        value = var.voice_live_voice
      }
      env {
        name  = "VOICE_LIVE_AUDIO_INPUT_USD_PER_1M"
        value = var.voice_live_prices_usd_per_1m.audio_input
      }
      env {
        name  = "VOICE_LIVE_AUDIO_OUTPUT_USD_PER_1M"
        value = var.voice_live_prices_usd_per_1m.audio_output
      }
      env {
        name  = "VOICE_LIVE_TEXT_USD_PER_1M"
        value = var.voice_live_prices_usd_per_1m.text
      }
      env {
        name  = "MAX_CALL_SECONDS"
        value = "300"
      }
      env {
        name  = "HANDOFF_RING_SECONDS"
        value = "20"
      }
      env {
        name  = "RECORDING_STORAGE_ACCOUNT_URL"
        value = trimsuffix(azurerm_storage_account.recordings.primary_blob_endpoint, "/")
      }
      env {
        name  = "RECORDING_CONTAINER"
        value = azurerm_storage_container.recordings.name
      }
      env {
        name  = "PUBLIC_BASE_URL"
        value = local.public_base_url
      }
      env {
        name  = "AUTOMATION_PAUSED"
        value = tostring(var.automation_paused)
      }
      env {
        name  = "TRUSTED_PROXY_HOPS"
        value = "1"
      }

      startup_probe {
        transport               = "HTTP"
        port                    = 8000
        path                    = "/health"
        interval_seconds        = 2
        failure_count_threshold = 30
      }

      # Not /health, which also checks the database: a failed liveness probe restarts the
      # app, and a database outage must not cut off calls in progress.
      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/live"
      }
    }
  }

  lifecycle {
    # The deploy workflow rolls out new images; Terraform sets only the first one.
    ignore_changes = [template[0].container[0].image]
  }
}

# Migrations: a manually started job running `alembic upgrade head` from the app's image.
# The deploy workflow points it at the new image and runs it before updating the app.
resource "azurerm_container_app_job" "migrate" {
  name                         = "receptionist-migrate"
  location                     = azurerm_resource_group.main.location
  resource_group_name          = azurerm_resource_group.main.name
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 600
  replica_retry_limit          = 0
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  secret {
    name  = "database-url"
    value = local.database_url
  }

  template {
    container {
      name    = "migrate"
      image   = var.app_image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["alembic", "upgrade", "head"]

      env {
        name        = "DATABASE_URL"
        secret_name = "database-url"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

# Synthetic data: a manually started job running `python scripts/seed.py` from the app's
# image. It replaces providers, patients and appointments, so only the owner starts it (after
# the first migration); the deploy workflow keeps its image current but never starts it.
resource "azurerm_container_app_job" "seed" {
  name                         = "receptionist-seed"
  location                     = azurerm_resource_group.main.location
  resource_group_name          = azurerm_resource_group.main.name
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 600
  replica_retry_limit          = 0
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  secret {
    name  = "database-url"
    value = local.database_url
  }

  template {
    container {
      name    = "seed"
      image   = var.app_image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "scripts/seed.py"]

      env {
        name        = "DATABASE_URL"
        secret_name = "database-url"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}
