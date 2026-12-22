# Inputs. Values that are secret or identify the owner have no default and are marked
# sensitive: put them in infra/terraform.tfvars (git-ignored; see terraform.tfvars.example).

variable "location" {
  description = "Azure region for every resource. Voice Live offers gpt-realtime-mini only in these US regions (docs/adr/0002-model-and-voice-tier.md)."
  type        = string

  validation {
    condition     = contains(["centralus", "eastus2", "westus2"], var.location)
    error_message = "location must be one of centralus, eastus2 or westus2."
  }
}

variable "app_image" {
  description = "The app's image on GHCR, tagged with a version or commit SHA (ghcr.io/<owner>/voice-receptionist:<tag>). Used on the first apply only: later images are rolled out by the deploy workflow."
  type        = string

  validation {
    condition     = startswith(var.app_image, "ghcr.io/") && !endswith(var.app_image, ":latest")
    error_message = "app_image must be a GHCR image with a version or SHA tag, not :latest."
  }
}

variable "access_key" {
  description = "Owner-held key that protects the app (ACCESS_KEY), at least 32 characters."
  type        = string
  sensitive   = true

  validation {
    condition     = length(trimspace(var.access_key)) >= 32
    error_message = "access_key must be at least 32 characters."
  }
}

variable "acs_resource_id" {
  description = "ACS_RESOURCE_ID: the audience (aud) of Call Automation's tokens, copied from the app's log as docs/running-locally.md step 4 describes. Any placeholder until then."
  type        = string
  sensitive   = true
}

variable "acs_phone_number" {
  description = "ACS_PHONE_NUMBER: the clinic's number in E.164, or an empty string for browser calling only."
  type        = string
  sensitive   = true
}

variable "allowed_caller_numbers" {
  description = "ALLOWED_CALLER_NUMBERS: comma-separated E.164 numbers allowed to call; an empty string lets no phone call through."
  type        = string
  sensitive   = true
}

variable "budget_alert_email" {
  description = "Where budget alerts and failure alerts are sent."
  type        = string
  sensitive   = true
}

variable "app_min_replicas" {
  description = "The app's minimum replicas: 0 scales to zero when idle (a cold start on the next request), 1 keeps one replica warm and billed."
  type        = number
  default     = 0

  validation {
    condition     = contains([0, 1], var.app_min_replicas)
    error_message = "app_min_replicas must be 0 or 1: calls in progress live in one process's memory."
  }
}

variable "voice_live_model" {
  description = "VOICE_LIVE_MODEL (docs/adr/0002-model-and-voice-tier.md)."
  type        = string
  default     = "gpt-realtime-mini"
}

variable "voice_live_voice" {
  description = "VOICE_LIVE_VOICE (docs/adr/0002-model-and-voice-tier.md)."
  type        = string
  default     = "en-US-AvaNeural"
}

variable "voice_live_prices_usd_per_1m" {
  description = "Voice Live prices in US dollars per million tokens, read from the Azure pricing page; all 0 records no cost per call."
  type = object({
    audio_input  = string
    audio_output = string
    text         = string
  })
  default = {
    audio_input  = "0"
    audio_output = "0"
    text         = "0"
  }
}

variable "monthly_budget_amount" {
  description = "Monthly budget for this resource group, in the subscription's billing currency (USD, EUR, INR, ...); alerts fire at 50% and 100%. No default, because the same number means a different amount in each currency."
  type        = number
}

variable "automation_paused" {
  description = "Kill switch: true pauses automated actions (see docs/operations.md)."
  type        = bool
  default     = false
}
