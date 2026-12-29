# Terraform IaC for Chagee Store CCTV AI Audit (Vertex AI Agent Engine BYOC + Zero-DB GCS State)
# Enforces CON-003 (Singapore Data Residency), REQ-008 (Multi-User Concurrency), REQ-012/013 (Pure Workspace Stack)

terraform {
  required_version = ">= 1.9.0" # `removed` blocks; cross-variable validation (portal_allowed_members)
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }

  # State lives in GCS, never on a laptop. Bucket + prefix come from the per-project file:
  #   terraform init -backend-config=<project_id>.gcs.tfbackend
  # The bucket is created once per project by bootstrap/create_state_bucket.sh.
  # Routine deploys run in Cloud Build (cloudbuild.yaml) as the deployer SA from bootstrap/.
  backend "gcs" {}
}

variable "project_id" {
  description = "Target GCP Project ID"
  type        = string
}

variable "name_prefix" {
  description = <<-EOT
    Stack identifier. Every resource name of this stack is derived from it, so several copies of the
    stack can live side by side in one project: worker SA / Cloud Run service <p>-worker, watchdog
    job <p>-watchdog, image repository <p>-images, staging bucket <project>-<p>-staging,
    ReasoningEngine <p>-agent, Gemini Enterprise app <p>-ge. Must equal name_prefix in
    bootstrap/<env>.tfvars (the worker SA and the image repository are created there).
    2-20 chars so that <p>-deployer (bootstrap/) stays within the 30-char service-account limit.
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,18}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 2-20 chars: lowercase letters, digits and '-', starting with a letter and not ending with '-'."
  }
}

variable "region" {
  description = "GCP region of the staging bucket, image repository, Cloud Run worker and watchdog (CON-003: data residency)"
  type        = string
}

variable "reasoning_engine_location" {
  description = "Vertex AI Agent Engine (ReasoningEngine) region; may differ from var.region (Agent Engine is not offered in every region)"
  type        = string
}

variable "vertex_model_location" {
  description = "Vertex AI location of the Gemini publisher models both tiers call (Gemini 3.x is served on global)"
  type        = string
  default     = "global"
}

# ---- Name overrides. Empty = derived from name_prefix. Only for adopting names that existed before
# ---- name_prefix did (legacy environments only); new stacks leave them empty.

variable "artifact_repository_id" {
  description = "Image repository ID (created by bootstrap/; must equal its artifact_repository_id). Empty = <name_prefix>-images."
  type        = string
  default     = ""
}

variable "staging_bucket_name" {
  description = "Staging / job-state bucket name. Empty = <project_id>-<name_prefix>-staging."
  type        = string
  default     = ""
}

variable "workspace_bucket_name" {
  description = "Versioned GCS bucket for Zero-GWS / GCS mode (stores sop/master_sheet.xlsx, store CCTV videos, 20s evidence clips, and .xlsx audit reports). Empty = <project_id>-<name_prefix>-workspace."
  type        = string
  default     = ""
}

variable "scheduler_time_zone" {
  description = "IANA time zone of the watchdog cron (runs every 2 minutes, so this only affects how the schedule is displayed) and of the timestamp in eval report Sheet names (output eval_report_time_zone)"
  type        = string
  default     = "Etc/UTC"
}

variable "reasoning_engine_display_name" {
  description = "ReasoningEngine display name; deploy/deploy_reasoning_engine.py finds the engine to update by it. Empty = <name_prefix>-agent."
  type        = string
  default     = ""
}

variable "legacy_reasoning_engine_display_names" {
  description = "Extra display names that also identify this stack's ReasoningEngine (engines deployed under an older name). Never list another stack's name."
  type        = list(string)
  default     = []
}

variable "container_image" {
  description = <<-EOT
    Worker image for both tiers, pinned by digest:
    <region>-docker.pkg.dev/<project>/<repo>/<image>@sha256:<64 hex>.
    Supplied by the deploy pipeline (cloudbuild.yaml), which builds the image for the exact source
    tree being deployed and passes the digest Artifact Registry returned. Deliberately not in tfvars.
    The placeholder default only allows `terraform destroy -var-file=<env>.tfvars` to run without
    passing `-var container_image=...`; `deploy_reasoning_engine.py create` refuses the placeholder.
  EOT
  type    = string
  default = "placeholder-docker.pkg.dev/project/repo/image@sha256:0000000000000000000000000000000000000000000000000000000000000000"

  # A mutable tag (`:latest`) keeps this string identical after a new push, so Terraform sees
  # "no changes" and new code silently never reaches Cloud Run or the ReasoningEngine.
  validation {
    condition     = can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/@:]+/[^/@:]+/[^@:]+@sha256:[0-9a-f]{64}$", var.container_image))
    error_message = "container_image must be pinned by digest (.../<image>@sha256:<64 hex>), not a tag such as :latest. Deploy through cloudbuild.yaml, which resolves the digest."
  }
}

variable "master_prompt_sheet_id" {
  description = "Google Sheet ID (bare ID or full docs.google.com/spreadsheets URL) for the Master Prompt & Model Config Center (REQ-013). Zero-GWS / GCS fallback mode: either a GCS-hosted SOP workbook (gs://<bucket>/sop/master_sheet.xlsx or .json, or its Cloud Console / storage URL; see scripts/init_sop_sheet.py --gcs-uri), or \"\" for the bundled V25 baseline rules. Neither needs Google Workspace."
  type        = string

  # Mirrors cctv_audit/config.py::extract_spreadsheet_id so a mis-pasted Drive *folder*
  # link is rejected at `terraform plan`, not at cold start. "" = Zero-GWS built-in rules;
  # gs://.../*.xlsx|*.json (or its Console / storage URL) = Zero-GWS GCS-hosted SOP workbook;
  # an optional #<generation> (gs://...xlsx#1728547200123456) pins one Object Versioning generation.
  validation {
    condition = var.master_prompt_sheet_id == "" || can(regex(
      "^([a-zA-Z0-9_-]{15,}|https://docs\\.google\\.com/spreadsheets/(u/[0-9]+/)?d/[a-zA-Z0-9_-]{15,}.*)$",
      var.master_prompt_sheet_id
      )) || can(regex(
      "^(gs://|https://console\\.cloud\\.google\\.com/storage/browser/(_details/)?|https://storage\\.(cloud\\.google|googleapis)\\.com/)[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]/[^?#;]*\\.(?i:xlsx|json)(#[0-9]+|[;?#].*)?$",
      var.master_prompt_sheet_id
    ))
    error_message = "master_prompt_sheet_id must be \"\" (Zero-GWS built-in rules), a gs://<bucket>/<path>.xlsx|.json[#<generation>] SOP workbook (or its Cloud Console / storage URL), a bare Spreadsheet ID (>=15 chars) or a https://docs.google.com/spreadsheets/[u/N/]d/<ID>/... URL."
  }
}

variable "enable_standalone_cloud_run" {
  description = "Deploy the Elastic Cloud Run Worker Pool (min=0, max=20, 4 vCPU / 8 GiB) for heavy FFmpeg .mov->.mp4 slicing and team-scale parallel Gemini multimodal inference, dispatched by the Vertex AI ReasoningEngine GE Gateway."
  type        = bool
  default     = true
}

variable "ge_engine_id" {
  description = "Gemini Enterprise (Discovery Engine) App/Engine ID this stack creates and binds its agent to. Empty = <name_prefix>-ge."
  type        = string
  default     = ""
}

variable "extra_ge_engine_ids" {
  description = <<-EOT
    Further, already existing Gemini Enterprise apps that should also expose this stack's agent.
    Nothing is created there; an app that does not exist is skipped. Only list apps this stack owns:
    the agent bound to this stack's ReasoningEngine (or named ge_agent_display_name) is updated in each.
  EOT
  type        = list(string)
  default     = []
}

variable "ge_company_name" {
  description = "Company name shown by a newly created Gemini Enterprise app (commonConfig.companyName) and in agent texts; empty = none"
  type        = string
  default     = ""
}

variable "ge_tenant_label" {
  description = "Brand label used in the agent's descriptions and in default display names (e.g. the customer's store brand); empty = none"
  type        = string
  default     = ""
}

variable "ge_app_display_name" {
  description = "Display name of a newly created Gemini Enterprise app. Empty = derived from ge_tenant_label / ge_company_name / name_prefix."
  type        = string
  default     = ""
}

variable "ge_agent_display_name" {
  description = "Display name of a newly created agent; also identifies this stack's agent in its apps. Empty = derived like ge_app_display_name."
  type        = string
  default     = ""
}

variable "ge_example_folder_url" {
  description = "Drive folder link used in the agent's first starter prompt; empty = a placeholder text"
  type        = string
  default     = ""
}

variable "workspace_impersonate_user" {
  description = <<-EOT
    Google Workspace bot user (e.g. cctv-audit-bot@customer.com) that owns every report Sheet and
    evidence clip. Both tiers act as this user through keyless domain-wide delegation: the runtime SA
    signs a JWT via the IAM Credentials API every hour -- no key file, no refresh token, no human
    login, nothing expires. One-time prerequisite: a Workspace super admin authorises output
    `workspace_dwd_client_id` for output `workspace_dwd_scopes` in admin.google.com, and the bot has
    Drive storage. Supervisors share their folders (Editor) and the SOP Sheet (Viewer) with this user.
    Empty = the runtime SA acts as itself, which Drive only allows inside Shared Drives.
  EOT
  type        = string
  default     = ""

  validation {
    condition = var.workspace_impersonate_user == "" || (
      can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.workspace_impersonate_user)) &&
      !endswith(lower(var.workspace_impersonate_user), ".gserviceaccount.com") &&
      !endswith(lower(var.workspace_impersonate_user), "@gmail.com")
    )
    error_message = "workspace_impersonate_user must be empty or a Google Workspace user email (not a service account or @gmail.com)."
  }
}

variable "eval_results_folder_id" {
  description = <<-EOT
    Google Drive folder ID in which every prompt-tuning eval run (eval/cloudbuild_round.yaml ->
    eval/run_gcp_round.py) creates its own timestamped Google Sheet report
    ("<brand> AI稽核测评_<round>_<run>_<YYYYMMDD-HHMMSS>", see eval/sheet_report.py). The Workspace identity -- output
    workspace_identity: workspace_impersonate_user, or the worker SA when that is empty (Shared Drives
    only) -- needs Editor on this folder. Only the eval Cloud Build job reads it (via output
    eval_results_folder_id); the Cloud Run worker and the ReasoningEngine do not. Empty = no report.
  EOT
  type        = string
  default     = ""

  validation {
    condition     = var.eval_results_folder_id == "" || can(regex("^[A-Za-z0-9_-]{10,}$", var.eval_results_folder_id))
    error_message = "eval_results_folder_id must be empty or a bare Google Drive folder ID ([A-Za-z0-9_-], >= 10 chars), not a URL."
  }
}

variable "eval_golden_uri" {
  description = <<-EOT
    Golden set (labelled ground truth) the prompt-tuning eval scores against: a gs://<bucket>/<path>.jsonl
    object, or a path inside the uploaded source tree (e.g. eval/data/<name>.jsonl). Its optional
    <name>.manifest.json sidecar (folders/clips, stable baseline items, item overrides) is read from
    the same place. Switching to a rebuilt golden set is a change of this value, never a code change;
    every run records golden_version = <name>@<content hash>, and recall is only compared within one
    version. Customer-private data: keep it out of public repos and out of the staging bucket (its
    objects are deleted after 30 days). Read only by the eval Cloud Build job (output
    eval_golden_uri -> _GOLDEN_URI); the worker SA needs read access when it is a gs:// URI.
    Empty = the job's built-in default (eval/data/golden_v1.jsonl in the uploaded source tree).
  EOT
  type        = string
  default     = ""

  validation {
    condition     = var.eval_golden_uri == "" || can(regex("^(gs://[a-z0-9][a-z0-9._-]{1,220}/.+|[^:]+)\\.jsonl$", var.eval_golden_uri))
    error_message = "eval_golden_uri must be empty, gs://<bucket>/<path>.jsonl, or a relative/absolute path ending in .jsonl."
  }
}

variable "eval_golden_sheet_id" {
  description = <<-EOT
    The customer's own label Sheet (bare Spreadsheet ID) the prompt-tuning eval reads its golden set
    from, live, on every run: the customer-maintained label tab plus a "测评配置" (eval config) tab that
    names the golden, the label range and the Drive folders holding the clips (eval/golden_sheet.py;
    format in eval/data/README.md). Keep it in the eval_results_folder_id folder. The Workspace
    identity (output workspace_identity) needs at least Viewer on the Sheet and on every video folder
    the config tab lists. Mutually exclusive with eval_golden_uri. Read only by the eval Cloud Build
    job (output eval_golden_sheet_id -> _GOLDEN_SHEET_ID). Empty = use eval_golden_uri / the default file.
  EOT
  type        = string
  default     = ""

  validation {
    condition     = var.eval_golden_sheet_id == "" || can(regex("^[a-zA-Z0-9_-]{15,}$", var.eval_golden_sheet_id))
    error_message = "eval_golden_sheet_id must be empty or a bare Spreadsheet ID (>= 15 chars of [a-zA-Z0-9_-]), not a URL."
  }
}

variable "enable_google_chat_notification" {
  description = "Deployment-time switch to enable or disable sending job completion notifications (with @-mention of the initiating supervisor) to the Google Chat space."
  type        = bool
  default     = false
}

variable "google_chat_webhook_url" {
  description = "Google Chat incoming webhook URL (`https://chat.googleapis.com/v1/spaces/.../messages?key=...&token=...`) or a `gs://<bucket>/<object>` URI whose content is the webhook URL, used when `enable_google_chat_notification = true`."
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.google_chat_webhook_url == "" || can(regex("^(https://chat\\.googleapis\\.com/|gs://[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]/.+)", var.google_chat_webhook_url))
    error_message = "google_chat_webhook_url must be empty, a https://chat.googleapis.com/... incoming webhook URL, or a gs://<bucket>/<object> URI storing the webhook URL."
  }
}

variable "enable_portal_iap" {
  description = <<-EOT
    Serve the supervisor portal (/portal, /api/portal/*) from a dedicated Cloud Run service
    <p>-portal protected by Cloud Run direct IAP (Google sign-in). Each viewer additionally only sees
    stores whose report they can open in Google Drive, and every review action is written to
    gs://<workspace bucket>/audit_logs/reviews/. The public worker then redirects /portal there and
    refuses the portal APIs. false = legacy behaviour: the worker serves the portal behind the signed
    link only (no viewer identity). Requires the project to belong to an organization.
  EOT
  type        = bool
  default     = true
}

variable "portal_quick_links" {
  description = <<-EOT
    Optional quick-access buttons on the unified portal homepage (<portal_url>/portal), e.g.
    [{ id = "ge", title_zh = "打开 GE 发起稽核", title_en = "Launch Audit in GE", url = "https://vertexaisearch.cloud.google.com/...", description = "" }].
    Empty (default) = only the auto-generated "Master SOP Control Sheet" button; existing
    deployments are unaffected until this is set.
  EOT
  type = list(object({
    id          = string
    title_zh    = string
    title_en    = string
    url         = string
    description = optional(string, "")
  }))
  default = []
  validation {
    condition     = alltrue([for l in var.portal_quick_links : can(regex("^https?://", l.url))])
    error_message = "Every portal_quick_links[*].url must start with https:// or http://."
  }
}

variable "scheduled_max_concurrent_stores_total" {
  description = "Deployment-wide cap on concurrently running scheduled store Cloud Run Job executions across all Tab2 rules (MAX_CONCURRENT_SCHEDULED_STORES)."
  type        = number
  default     = 20

  validation {
    condition     = var.scheduled_max_concurrent_stores_total >= 1 && var.scheduled_max_concurrent_stores_total <= 100
    error_message = "scheduled_max_concurrent_stores_total must be between 1 and 100."
  }
}

variable "portal_allowed_members" {
  description = <<-EOT
    Principals allowed through IAP to the portal (roles/iap.httpsResourceAccessor on <p>-portal),
    e.g. ["domain:customer.com"] or ["group:store-supervisors@customer.com"]. This only admits the
    Google sign-in; which stores a person sees is still decided by their Google Drive access.
    Required (non-empty) when enable_portal_iap = true.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.portal_allowed_members : can(regex("^(domain|group|user):[^\\s]+$", m))])
    error_message = "Each portal_allowed_members entry must start with domain:, group: or user: (e.g. \"domain:customer.com\")."
  }

  validation {
    condition     = !var.enable_portal_iap || length(var.portal_allowed_members) > 0
    error_message = "portal_allowed_members must list at least one domain:/group:/user: principal when enable_portal_iap = true."
  }
}

locals {
  # Scopes the Workspace super admin authorises for the runtime SA's OAuth client ID
  # (must stay identical to cctv_audit/gcp.py::_WORKSPACE_SCOPES + _CHAT_MENTION_SCOPES).
  workspace_dwd_scopes = "https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/spreadsheets,https://www.googleapis.com/auth/userinfo.profile"

  # Single source of truth for the Worker Job task retry budget (also injected as CCTV_JOB_MAX_RETRIES).
  worker_job_max_retries = 1

  # Every per-stack name, derived from var.name_prefix (overrides only where old names are adopted).
  # The worker SA and the image repository are created by bootstrap/ with the same derivation.
  artifact_repository_id = var.artifact_repository_id != "" ? var.artifact_repository_id : "${var.name_prefix}-images"
  worker_account_id       = "${var.name_prefix}-worker"
  worker_service_name     = "${var.name_prefix}-worker"
  worker_job_name         = "${var.name_prefix}-worker-job"
  watchdog_job_name       = "${var.name_prefix}-watchdog"
  scheduled_tick_job_name = "${var.name_prefix}-scheduled-tick"
  staging_bucket_name    = var.staging_bucket_name != "" ? var.staging_bucket_name : "${var.project_id}-${var.name_prefix}-staging"
  workspace_bucket_name  = var.workspace_bucket_name != "" ? var.workspace_bucket_name : "${var.project_id}-${var.name_prefix}-workspace"
  gcs_sop_uri            = "gs://${local.workspace_bucket_name}/sop/master_sheet.xlsx"
  ge_engine_id           = var.ge_engine_id != "" ? var.ge_engine_id : "${var.name_prefix}-ge"
  re_display_name        = var.reasoning_engine_display_name != "" ? var.reasoning_engine_display_name : "${var.name_prefix}-agent"

  # Supervisor portal service behind Cloud Run direct IAP (Round 86A) and its deterministic URL
  # ("" when the portal is not split out).
  portal_service_name = "${var.name_prefix}-portal"
  portal_url          = var.enable_portal_iap ? "https://${local.portal_service_name}-${data.google_project.current.number}.${var.region}.run.app" : ""
  # Portal links / redirect target for the worker service and job (empty map = legacy behaviour).
  worker_portal_env = var.enable_portal_iap ? {
    PORTAL_SERVICE_URL = local.portal_url
    PORTAL_BASE_URL    = local.portal_url
  } : {}

  # Environment of <p>-portal: what the portal needs to read jobs (GCS), report Sheets (DWD) and the
  # SOP catalog, and to verify the worker's signed links (the HMAC key derives from GCP_PROJECT,
  # STAGING_BUCKET and MASTER_PROMPT_SHEET_ID, so these must equal the worker's values).
  portal_env = merge(
    {
      GCP_PROJECT                   = var.project_id
      GCP_LOCATION                  = var.region
      VERTEX_MODEL_LOCATION         = var.vertex_model_location
      STAGING_BUCKET                = local.staging_bucket_name
      MASTER_PROMPT_SHEET_ID        = var.master_prompt_sheet_id
      GCS_SOP_URI                   = local.gcs_sop_uri
      AGENT_DISPLAY_NAME            = local.ge_agent_display_name
      WORKSPACE_DWD_SERVICE_ACCOUNT = data.google_service_account.audit_worker_sa.email
      PORTAL_MODE                   = "iap"
      ENABLE_BACKGROUND_WATCHDOG    = "false"
      ENFORCE_INTERNAL_OIDC_AUTH    = "true"
      PORTAL_PROJECT_NUMBER         = data.google_project.current.number
      AUDIT_LOG_BUCKET              = local.workspace_bucket_name
      PORTAL_BASE_URL               = local.portal_url
    },
    var.workspace_impersonate_user == "" ? {} : { WORKSPACE_IMPERSONATE_USER = var.workspace_impersonate_user },
    # Only set when configured, so existing deployments keep an identical portal env (no redeploy).
    length(var.portal_quick_links) == 0 ? {} : { PORTAL_QUICK_LINKS_JSON = jsonencode(var.portal_quick_links) },
  )
  # Passed to deploy/deploy_portal_service.py as one JSON object (jsonencode sorts the keys).
  portal_env_json = jsonencode(local.portal_env)

  # "<label> (<company>)", "<label>", "<company>" or, with neither set, the stack name.
  ge_brand = (
    var.ge_tenant_label != "" && var.ge_company_name != "" ? "${var.ge_tenant_label} (${var.ge_company_name})" :
    var.ge_tenant_label != "" ? var.ge_tenant_label :
    var.ge_company_name != "" ? var.ge_company_name : var.name_prefix
  )
  # Default display names always carry name_prefix, so two stacks with the same brand never share an
  # agent/app display name (the agent display name also identifies this stack's agent). Only an
  # explicit ge_*_display_name (e.g. prod's pinned legacy names) can drop it.
  ge_name_suffix        = local.ge_brand == var.name_prefix ? "" : " [${var.name_prefix}]"
  ge_app_display_name   = var.ge_app_display_name != "" ? var.ge_app_display_name : "${local.ge_brand} Store CCTV AI Audit Workbench${local.ge_name_suffix}"
  ge_agent_display_name = var.ge_agent_display_name != "" ? var.ge_agent_display_name : "${local.ge_brand} Store CCTV AI Auditor${local.ge_name_suffix}"

  # --legacy-display-name / --extra-ge-engine-id flags for deploy/deploy_reasoning_engine.py.
  re_legacy_name_flags  = join(" ", [for n in var.legacy_reasoning_engine_display_names : "--legacy-display-name \"${n}\""])
  extra_ge_engine_flags = join(" ", [for e in var.extra_ge_engine_ids : "--extra-ge-engine-id \"${e}\""])

  # Every Google API the application stack calls. Pipeline prerequisites (Cloud Build, the image
  # repo, the deployer SA) and every project/service-account IAM grant, including the worker SA
  # itself, come from bootstrap/, which must be applied once before the first deploy.
  required_apis = toset([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com", # keyless DWD: signJwt
    "drive.googleapis.com",
    "sheets.googleapis.com",
    "discoveryengine.googleapis.com",
    "monitoring.googleapis.com",
  ])
}

provider "google" {
  project = var.project_id
  region  = var.region
}

data "google_project" "current" {
  project_id = var.project_id
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# 1. Dedicated Least-Privilege Service Account (CON-004): runtime identity of both tiers.
# Created by bootstrap/ together with all of its IAM (self-TokenCreator for keyless DWD,
# roles/aiplatform.user, actAs for the deployer). The pipeline that applies this file can use the
# account but never change who holds which role.
# No depends_on on purpose: a data source that depends on a managed resource with pending changes
# is read only during apply, which makes its values unknown at plan time and would force a
# ReasoningEngine redeploy (terraform_data.vertex_reasoning_engine.triggers_replace).
data "google_service_account" "audit_worker_sa" {
  project    = var.project_id
  account_id = local.worker_account_id
}

# Previously managed here, now by bootstrap/. `removed` stops this stack from managing them
# without deleting them (on an existing project they leave this state once: bootstrap/main.tf).
removed {
  from = google_service_account.audit_worker_sa

  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account_iam_member.worker_self_token_creator

  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_member.vertex_ai_user

  lifecycle {
    destroy = false
  }
}

# 2. Regional GCS Staging + Zero-DB Job State Bucket with 30-Day Auto-Delete TTL (CON-003 / ADR-006)
# Stores both ephemeral 720p video slices AND multi-instance job state (`gs://<bucket>/jobs/<user>/<job_id>.json`).
resource "google_storage_bucket" "staging_bucket" {
  name                        = local.staging_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = true

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "staging_bucket_rw" {
  bucket = google_storage_bucket.staging_bucket.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# Bucket-metadata read (storage.buckets.get) for the worker SA. The Step 2 prompt-tuning rounds
# (eval/cloudbuild_round.yaml) run as the worker SA and use this bucket for source staging and
# build logs; Cloud Build rejects such a bucket with "service account ... does not have access to
# the bucket" unless the build SA can read bucket metadata, which objectAdmin does not include.
resource "google_storage_bucket_iam_member" "staging_bucket_meta_reader" {
  bucket = google_storage_bucket.staging_bucket.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# 2b. Versioned GCS workspace bucket for Zero-GWS / GCS mode: supervisors' store CCTV videos
# (gs://<bucket>/stores/<store>/), the .xlsx audit reports and 20s evidence clips written next to
# them, and the Master SOP workbook gs://<bucket>/sop/master_sheet.xlsx. Object Versioning keeps every
# overwritten SOP / report as an archived generation (Console "Version history" -> Restore, or pin
# master_prompt_sheet_id = "gs://.../master_sheet.xlsx#<generation>"). Unlike the staging bucket there
# is NO age-based delete: only archived versions beyond the 30 newest are pruned.
resource "google_storage_bucket" "workspace_bucket" {
  name                        = local.workspace_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = true

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 30
      with_state         = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "workspace_bucket_rw" {
  bucket = google_storage_bucket.workspace_bucket.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

resource "google_storage_bucket_iam_member" "workspace_bucket_meta_reader" {
  bucket = google_storage_bucket.workspace_bucket.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# 3. Reasoning Engine Service Agent Pull Permission on the image repository
# Mandatory for Vertex AI Agent Engine (`ReasoningEngine` BYOC `containerSpec`) so the deployed agent
# appears directly in the Gemini Enterprise Console -> `Agents` dropdown menu!
#
# The repository itself is created by bootstrap/ (the pipeline has to push the image before this
# stack's first apply). This stack used to own it; `removed` hands it over without deleting it or
# any image in it.
removed {
  from = google_artifact_registry_repository.cctv_audit_repo

  lifecycle {
    destroy = false
  }
}

# Per percy-han/cctv-audit/deploy/phase0/README.md:L169-L195:
# `service-<PROJECT_NUMBER>@gcp-sa-aiplatform-re.iam.gserviceaccount.com` holds no artifactregistry.*
# permissions by default; granting roles/artifactregistry.reader allows Vertex AI ReasoningEngine
# to pull our containerSpec image.
resource "google_artifact_registry_repository_iam_member" "reasoning_engine_image_puller" {
  project  = var.project_id
  location = var.region
  # Full resource name: the exact form already in state (it came from the repository's `name`
  # attribute when this stack still owned the repo), so the binding needs no update.
  repository = "projects/${var.project_id}/locations/${var.region}/repositories/${local.artifact_repository_id}"
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
}

# The Step 2 prompt-tuning rounds (eval/cloudbuild_round.yaml) run as the worker SA and use the
# digest-pinned worker image as their build-step image, so the worker SA must pull from this repo.
# (Cloud Run pulls through its own service agent, which is why the worker never needed this before.)
resource "google_artifact_registry_repository_iam_member" "worker_image_puller" {
  project    = var.project_id
  location   = var.region
  repository = "projects/${var.project_id}/locations/${var.region}/repositories/${local.artifact_repository_id}"
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# 4. Tier 2 Compute: Elastic Cloud Run Media Slicing & Multimodal Inference Worker Pool (`max_instance_count = 20`)
# Scales from 0 to 20 instances (strictly 1 active job per container via `max_instance_request_concurrency = 1`
# + `hold_connection = true`, up to 20 x 5 = 100 concurrent video slice streams across the audit team).
resource "google_cloud_run_v2_service" "cctv_audit_worker" {
  count                = var.enable_standalone_cloud_run ? 1 : 0
  name                 = local.worker_service_name
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  template {
    service_account                  = data.google_service_account.audit_worker_sa.email
    timeout                          = "3600s"
    session_affinity                 = true
    max_instance_request_concurrency = 1

    scaling {
      min_instance_count = 0
      max_instance_count = 20
    }

    containers {
      image = var.container_image

      resources {
        cpu_idle = false
        limits = {
          cpu    = "4"
          memory = "16Gi"
        }
      }

      env {
        name  = "GCP_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GCP_LOCATION"
        value = var.region
      }
      env {
        name  = "VERTEX_MODEL_LOCATION"
        value = var.vertex_model_location
      }
      env {
        name  = "STAGING_BUCKET"
        value = google_storage_bucket.staging_bucket.name
      }
      env {
        name  = "MASTER_PROMPT_SHEET_ID"
        value = var.master_prompt_sheet_id
      }
      env {
        name  = "GCS_SOP_URI"
        value = "gs://${google_storage_bucket.workspace_bucket.name}/sop/master_sheet.xlsx"
      }
      env {
        name  = "CLOUD_RUN_WORKER_URL"
        value = "https://${local.worker_service_name}-${data.google_project.current.number}.${var.region}.run.app"
      }
      env {
        name  = "CLOUD_RUN_JOB_NAME"
        value = local.worker_job_name
      }
      env {
        name  = "MAX_CONCURRENT_SCHEDULED_STORES"
        value = tostring(var.scheduled_max_concurrent_stores_total)
      }
      env {
        name  = "AGENT_DISPLAY_NAME"
        value = local.ge_agent_display_name
      }
      env {
        name  = "ENABLE_BACKGROUND_WATCHDOG"
        value = "false"
      }
      env {
        name  = "ENFORCE_INTERNAL_OIDC_AUTH"
        value = "true"
      }
      env {
        name  = "AUDIT_LOG_BUCKET"
        value = google_storage_bucket.workspace_bucket.name
      }
      dynamic "env" {
        for_each = local.worker_portal_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name  = "WORKSPACE_DWD_SERVICE_ACCOUNT"
        value = data.google_service_account.audit_worker_sa.email
      }
      dynamic "env" {
        for_each = var.workspace_impersonate_user == "" ? [] : [var.workspace_impersonate_user]
        content {
          name  = "WORKSPACE_IMPERSONATE_USER"
          value = env.value
        }
      }
      env {
        name  = "ENABLE_GOOGLE_CHAT_NOTIFICATION"
        value = tostring(var.enable_google_chat_notification)
      }
      dynamic "env" {
        for_each = var.enable_google_chat_notification && var.google_chat_webhook_url != "" ? [var.google_chat_webhook_url] : []
        content {
          name  = "GOOGLE_CHAT_WEBHOOK_URL"
          value = env.value
        }
      }
      dynamic "env" {
        for_each = var.eval_results_folder_id == "" ? [] : [var.eval_results_folder_id]
        content {
          name  = "EVAL_RESULTS_FOLDER_ID"
          value = env.value
        }
      }
    }
  }

  # Cloud Run fills in a service-level `scaling.maxInstanceCount` on its own (live value 37; no
  # request in the service's audit log ever set it). google provider 6.50 has no field for it, so
  # without this every plan tries to delete the block and never converges. No effect in practice:
  # the per-revision cap in `template.scaling` above (20) is lower and stays fully managed here.
  lifecycle {
    ignore_changes = [scaling]
  }

  # stack_teardown is destroyed (runs destroy-stack) only after this worker on a real destroy.
  # portal_service: the worker only starts redirecting to <p>-portal once it exists.
  depends_on = [google_project_service.required, terraform_data.stack_teardown, terraform_data.portal_service]
}

resource "google_cloud_run_v2_service_iam_member" "ge_discovery_engine_invoker" {
  count    = var.enable_standalone_cloud_run ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.cctv_audit_worker[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-discoveryengine.iam.gserviceaccount.com"
}

resource "google_cloud_run_v2_service_iam_member" "reasoning_engine_worker_invoker" {
  count    = var.enable_standalone_cloud_run ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.cctv_audit_worker[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# 4b. Tier 2 Batch Compute: Cloud Run Jobs (`timeout = "86400s"` = 24 hours) for Scheduled Store Audits (REQ-009)
# Reuses the identical digest-pinned container image (`python3 -m cctv_audit.job_runner`), isolating each
# store folder into its own 24-hour execution so 10+ hour store video backlogs never hit the 60-minute
# Cloud Run Service HTTP timeout.
resource "google_cloud_run_v2_job" "cctv_audit_job_worker" {
  count               = var.enable_standalone_cloud_run ? 1 : 0
  name                = local.worker_job_name
  location            = var.region
  deletion_protection = false

  template {
    template {
      service_account = data.google_service_account.audit_worker_sa.email
      timeout         = "86400s"
      max_retries     = local.worker_job_max_retries

      containers {
        image   = var.container_image
        command = ["python3", "-m", "cctv_audit.job_runner"]

        resources {
          limits = {
            cpu    = "4"
            memory = "16Gi"
          }
        }

        env {
          name  = "GCP_PROJECT"
          value = var.project_id
        }
        env {
          name  = "GCP_LOCATION"
          value = var.region
        }
        env {
          name  = "VERTEX_MODEL_LOCATION"
          value = var.vertex_model_location
        }
        env {
          name  = "STAGING_BUCKET"
          value = google_storage_bucket.staging_bucket.name
        }
        env {
          name  = "MASTER_PROMPT_SHEET_ID"
          value = var.master_prompt_sheet_id
        }
        env {
          name  = "GCS_SOP_URI"
          value = "gs://${google_storage_bucket.workspace_bucket.name}/sop/master_sheet.xlsx"
        }
        env {
          name  = "CLOUD_RUN_WORKER_URL"
          value = "https://${local.worker_service_name}-${data.google_project.current.number}.${var.region}.run.app"
        }
        env {
          name  = "CLOUD_RUN_JOB_NAME"
          value = local.worker_job_name
        }
        env {
          name  = "AGENT_DISPLAY_NAME"
          value = local.ge_agent_display_name
        }
        env {
          name  = "CCTV_JOB_MAX_RETRIES"
          value = tostring(local.worker_job_max_retries)
        }
        env {
          name  = "MAX_CONCURRENT_SCHEDULED_STORES"
          value = tostring(var.scheduled_max_concurrent_stores_total)
        }
        env {
          name  = "ENABLE_BACKGROUND_WATCHDOG"
          value = "false"
        }
        env {
          name  = "AUDIT_LOG_BUCKET"
          value = google_storage_bucket.workspace_bucket.name
        }
        dynamic "env" {
          for_each = local.worker_portal_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name  = "WORKSPACE_DWD_SERVICE_ACCOUNT"
          value = data.google_service_account.audit_worker_sa.email
        }
        dynamic "env" {
          for_each = var.workspace_impersonate_user == "" ? [] : [var.workspace_impersonate_user]
          content {
            name  = "WORKSPACE_IMPERSONATE_USER"
            value = env.value
          }
        }
        env {
          name  = "ENABLE_GOOGLE_CHAT_NOTIFICATION"
          value = tostring(var.enable_google_chat_notification)
        }
        dynamic "env" {
          for_each = var.enable_google_chat_notification && var.google_chat_webhook_url != "" ? [var.google_chat_webhook_url] : []
          content {
            name  = "GOOGLE_CHAT_WEBHOOK_URL"
            value = env.value
          }
        }
        dynamic "env" {
          for_each = var.eval_results_folder_id == "" ? [] : [var.eval_results_folder_id]
          content {
            name  = "EVAL_RESULTS_FOLDER_ID"
            value = env.value
          }
        }
      }
    }
  }

  depends_on = [google_project_service.required, terraform_data.stack_teardown]
}

resource "google_cloud_run_v2_job_iam_member" "worker_job_executor" {
  count    = var.enable_standalone_cloud_run ? 1 : 0
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.cctv_audit_job_worker[0].name
  role     = "roles/run.jobsExecutorWithOverrides"
  member   = "serviceAccount:${data.google_service_account.audit_worker_sa.email}"
}

# 5. Tier 1 Entrypoint: Vertex AI Agent Engine (`ReasoningEngine` BYOC Container)
# + Automatic Gemini Enterprise (Discovery Engine) App Creation & ADK Agent Integration
resource "terraform_data" "vertex_reasoning_engine" {
  triggers_replace = [
    var.project_id,
    var.reasoning_engine_location,
    var.container_image,
    var.master_prompt_sheet_id,
    local.ge_engine_id,
    google_storage_bucket.staging_bucket.name,
    data.google_service_account.audit_worker_sa.email,
    var.enable_standalone_cloud_run ? google_cloud_run_v2_service.cctv_audit_worker[0].uri : "",
    var.workspace_impersonate_user,
    var.enable_google_chat_notification ? var.google_chat_webhook_url : "",
    local.portal_url,
  ]

  provisioner "local-exec" {
    command = <<-EOT
      python3 ${path.module}/deploy/deploy_reasoning_engine.py \
        --project-id "${var.project_id}" \
        --location "${var.reasoning_engine_location}" \
        create \
        --display-name "${local.re_display_name}" ${local.re_legacy_name_flags} \
        --gcp-location "${var.region}" \
        --image-uri "${var.container_image}" \
        --master-prompt-sheet-id "${var.master_prompt_sheet_id}" \
        --gcs-sop-uri "gs://${google_storage_bucket.workspace_bucket.name}/sop/master_sheet.xlsx" \
        --staging-bucket "${google_storage_bucket.staging_bucket.name}" \
        --service-account "${data.google_service_account.audit_worker_sa.email}" \
        --cloud-run-worker-url "${var.enable_standalone_cloud_run ? google_cloud_run_v2_service.cctv_audit_worker[0].uri : ""}" \
        --vertex-model-location "${var.vertex_model_location}" \
        --workspace-dwd-service-account "${data.google_service_account.audit_worker_sa.email}" \
        --workspace-impersonate-user "${var.workspace_impersonate_user}" \
        --google-chat-webhook-url "${var.enable_google_chat_notification ? var.google_chat_webhook_url : ""}" \
        --portal-base-url "${local.portal_url}" \
        --wait-and-bind-ge \
        --ge-engine-id "${local.ge_engine_id}" ${local.extra_ge_engine_flags} \
        --ge-app-display-name "${local.ge_app_display_name}" \
        --ge-agent-display-name "${local.ge_agent_display_name}" \
        --ge-company-name "${var.ge_company_name}" \
        --ge-tenant-label "${var.ge_tenant_label}" \
        --ge-example-folder-url "${var.ge_example_folder_url}"
    EOT
  }

  # No destroy-time provisioner here: this resource is REPLACED whenever any trigger above
  # changes (every new container_image digest), and Terraform runs destroy-time provisioners on
  # replacement too. The full-stack teardown lives on terraform_data.stack_teardown, whose
  # triggers are stack-identity invariants only (Round 71b; incident 2026-10-10).

  lifecycle {
    precondition {
      condition = !can(regex(
        "^(gs://|https://console\\.cloud\\.google\\.com/storage/browser/(_details/)?|https://storage\\.(cloud\\.google|googleapis)\\.com/)${replace(local.staging_bucket_name, ".", "\\.")}/",
        lower(var.master_prompt_sheet_id)
      ))
      error_message = "master_prompt_sheet_id must not point into the staging bucket: its lifecycle rule deletes objects after 30 days. Keep the SOP workbook in a customer bucket with Object Versioning (gs://<bucket>/sop/master_sheet.xlsx)."
    }
  }

  # The worker's own IAM (roles/aiplatform.user, self-TokenCreator) is not listed: bootstrap/
  # grants it before the pipeline can run at all.
  depends_on = [
    terraform_data.stack_teardown,
    google_project_service.required,
    google_artifact_registry_repository_iam_member.reasoning_engine_image_puller,
    google_storage_bucket_iam_member.staging_bucket_rw,
    google_storage_bucket_iam_member.workspace_bucket_rw,
    terraform_data.seed_sop_workbook,
    google_cloud_run_v2_service.cctv_audit_worker,
    google_cloud_run_v2_service_iam_member.reasoning_engine_worker_invoker,
  ]
}

# 5b. Full-stack teardown on a real `terraform destroy` only. Its triggers are stack-identity
# invariants (never the image, SOP sheet, bot user or worker URL), so routine deploys never replace
# it and never run destroy-stack. On destroy, vertex_reasoning_engine and the Cloud Run worker
# (both depend on this) go first, then destroy-stack removes the GE engine/agent, the
# ReasoningEngine, the worker and the staging bucket contents before the bucket itself is deleted.
resource "terraform_data" "stack_teardown" {
  triggers_replace = [
    var.project_id,
    var.reasoning_engine_location,
    local.ge_engine_id,
    google_storage_bucket.staging_bucket.name,
    data.google_service_account.audit_worker_sa.email,
  ]

  provisioner "local-exec" {
    when    = destroy
    command = <<-EOT
      python3 ${path.module}/deploy/deploy_reasoning_engine.py \
        --project-id "${self.triggers_replace[0]}" \
        --location "${self.triggers_replace[1]}" \
        destroy-stack \
        --ge-engine-id "${self.triggers_replace[2]}" \
        --staging-bucket "${self.triggers_replace[3]}" \
        --service-account "${self.triggers_replace[4]}"
    EOT
  }

  depends_on = [
    google_project_service.required,
    google_storage_bucket_iam_member.staging_bucket_rw,
  ]
}

# Seeds the default SOP workbook (generated from sop/master_sheet.json by
# `scripts/init_sop_sheet.py --export-xlsx sop/master_sheet.xlsx`) into the workspace bucket ONCE.
# It is a conditional upload (`ifGenerationMatch=0`): if gs://<workspace>/sop/master_sheet.xlsx already
# exists it is left untouched, so customer edits (Excel / WPS re-upload, `init_sop_sheet.py --gcs-uri`)
# are never overwritten. A `google_storage_bucket_object` cannot do this: the google provider plans an
# in-place re-upload whenever the live object's MD5 differs from the local file, even with
# `ignore_changes` on source/content/md5 (Round 72b).
resource "terraform_data" "seed_sop_workbook" {
  triggers_replace = [
    google_storage_bucket.workspace_bucket.name,
    "sop/master_sheet.xlsx",
  ]

  provisioner "local-exec" {
    command = <<-EOT
      python3 ${path.module}/deploy/deploy_reasoning_engine.py \
        --project-id "${var.project_id}" \
        --location "${var.reasoning_engine_location}" \
        seed-object \
        --bucket "${google_storage_bucket.workspace_bucket.name}" \
        --name "sop/master_sheet.xlsx" \
        --source "${path.module}/sop/master_sheet.xlsx" \
        --content-type "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    EOT
  }

  depends_on = [google_storage_bucket_iam_member.workspace_bucket_rw]
}

# The seed used to be a managed google_storage_bucket_object; forget it without deleting the live
# object (which may already hold the customer's edited SOP).
removed {
  from = google_storage_bucket_object.default_sop_workbook

  lifecycle {
    destroy = false
  }
}

# Reference copy of the built-in prompt files (`cctv_audit/prompts/default/`). To change a prompt, copy
# files from here into a new folder gs://<workspace>/prompts/<version>/ and put <version> into
# Tab0 `System_Prompt_Version`. `_factory` itself is refreshed by every deployment and cannot be selected
# (version names start with a letter or digit), so an edit here is never picked up by mistake.
resource "google_storage_bucket_object" "prompt_reference" {
  for_each = setsubtract(fileset("${path.module}/cctv_audit/prompts/default", "*"), ["sop_rules.yaml"])
  bucket   = google_storage_bucket.workspace_bucket.name
  name     = "prompts/_factory/${each.value}"
  source   = "${path.module}/cctv_audit/prompts/default/${each.value}"

  content_type = "text/plain; charset=utf-8"
}

# 4c. Supervisor portal behind Cloud Run direct IAP (Round 86A).
# The GA google provider (6.x) has no `iap_enabled` on google_cloud_run_v2_service, so a managed
# service resource would let a later apply silently drop IAP. <p>-portal is therefore deployed
# ONLY by deploy/deploy_portal_service.py (Cloud Run Admin API v2 with iapEnabled=true, plus the IAP
# service agent and its run.invoker binding; stdlib + google-auth, because the Cloud Build terraform
# image has no gcloud), re-run whenever the image digest or any portal setting in triggers_replace
# changes. Deliberately NO destroy-time provisioner (a destroy provisioner on a replaced
# terraform_data once wiped prod, Round 71b): removing the stack or setting enable_portal_iap =
# false leaves the portal service in place; delete it with
# `gcloud run services delete <p>-portal` if it is no longer wanted.
resource "google_project_service" "iap" {
  count              = var.enable_portal_iap ? 1 : 0
  project            = var.project_id
  service            = "iap.googleapis.com"
  disable_on_destroy = false
}

resource "terraform_data" "portal_service" {
  count = var.enable_portal_iap ? 1 : 0

  triggers_replace = [
    var.project_id,
    var.region,
    var.container_image,
    local.portal_service_name,
    data.google_service_account.audit_worker_sa.email,
    sha256(local.portal_env_json),
  ]

  provisioner "local-exec" {
    environment = {
      PORTAL_ENV_JSON = local.portal_env_json
    }
    command = <<-EOT
      python3 ${path.module}/deploy/deploy_portal_service.py \
        --project-id "${var.project_id}" \
        --project-number "${data.google_project.current.number}" \
        --region "${var.region}" \
        --service "${local.portal_service_name}" \
        --image "${var.container_image}" \
        --service-account "${data.google_service_account.audit_worker_sa.email}" \
        --env-json "$PORTAL_ENV_JSON"
    EOT
  }

  depends_on = [
    google_project_service.required,
    google_project_service.iap,
    google_storage_bucket_iam_member.staging_bucket_rw,
    google_storage_bucket_iam_member.workspace_bucket_rw,
  ]
}

# Who may pass IAP to <p>-portal. Store-level visibility is still the viewer's own Drive access.
resource "google_iap_web_cloud_run_service_iam_member" "portal_accessors" {
  for_each               = var.enable_portal_iap ? toset(var.portal_allowed_members) : toset([])
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = local.portal_service_name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.value

  depends_on = [terraform_data.portal_service]
}

# 5. Unattended Watchdog (Cloud Scheduler -> POST /internal/jobs/sweep every 2 minutes)
# Ensures that if a Tier-2 Cloud Run Worker crashes 20+ minutes after the supervisor clicked "确认开始"
# (when the supervisor has already closed GE chat), Cloud Scheduler automatically sweeps GCS for any
# RUNNING job with a stale heartbeat (>180s) or FAILED state and resumes it from the last 30-min
# SegmentCheckpoint with zero human intervention and zero duplicate token charges.
resource "google_project_service" "cloud_scheduler_api" {
  project            = var.project_id
  service            = "cloudscheduler.googleapis.com"
  disable_on_destroy = false
}

resource "google_cloud_scheduler_job" "cctv_audit_watchdog" {
  count       = var.enable_standalone_cloud_run ? 1 : 0
  name        = local.watchdog_job_name
  description = "Sweeps GCS every 2 minutes to auto-resume any crashed/stale Tier-2 CCTV audit job from its last 30-min SegmentCheckpoint without waiting for human interaction."
  schedule    = "*/2 * * * *"
  time_zone   = var.scheduler_time_zone
  region      = var.region

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.cctv_audit_worker[0].uri}/internal/jobs/sweep"
    oidc_token {
      service_account_email = data.google_service_account.audit_worker_sa.email
      audience              = google_cloud_run_v2_service.cctv_audit_worker[0].uri
    }
  }

  depends_on = [
    google_project_service.cloud_scheduler_api,
    google_cloud_run_v2_service.cctv_audit_worker,
    google_cloud_run_v2_service_iam_member.reasoning_engine_worker_invoker,
  ]
}

resource "google_cloud_scheduler_job" "cctv_audit_scheduled_tick" {
  count       = var.enable_standalone_cloud_run ? 1 : 0
  name        = local.scheduled_tick_job_name
  description = "Evaluates Tab2 scheduled CCTV audit rules every 15 minutes and dispatches per-store Cloud Run Jobs."
  schedule    = "*/15 * * * *"
  time_zone   = var.scheduler_time_zone
  region      = var.region

  attempt_deadline = "600s"

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.cctv_audit_worker[0].uri}/internal/jobs/scheduled-tick"
    oidc_token {
      service_account_email = data.google_service_account.audit_worker_sa.email
      audience              = google_cloud_run_v2_service.cctv_audit_worker[0].uri
    }
  }

  depends_on = [
    google_project_service.cloud_scheduler_api,
    google_cloud_run_v2_service.cctv_audit_worker,
    google_cloud_run_v2_service_iam_member.reasoning_engine_worker_invoker,
    google_cloud_run_v2_job.cctv_audit_job_worker,
    google_cloud_run_v2_job_iam_member.worker_job_executor,
  ]
}

output "staging_bucket_name" {
  description = "Regional GCS bucket for ephemeral video slices and Zero-DB cross-instance job state"
  value       = google_storage_bucket.staging_bucket.name
}

output "workspace_bucket_name" {
  description = "Versioned GCS bucket for Zero-GWS / GCS mode: store videos (gs://<bucket>/stores/<store>/), reports, evidence clips and sop/master_sheet.xlsx"
  value       = google_storage_bucket.workspace_bucket.name
}

output "gcs_sop_uri" {
  description = "Default GCS Master SOP workbook (seeded by Terraform, never overwritten); used for gs:// audits unless master_prompt_sheet_id is itself a gs:// URI"
  value       = "gs://${google_storage_bucket.workspace_bucket.name}/sop/master_sheet.xlsx"
}

output "artifact_registry_repo" {
  description = "Artifact Registry Docker repository (created by bootstrap/) with ReasoningEngine Service Agent pull permissions"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${local.artifact_repository_id}"
}

output "container_image" {
  description = "Digest-pinned image currently deployed to Cloud Run and the ReasoningEngine"
  value       = var.container_image
}

output "cloud_run_worker_pool_url" {
  description = "Elastic Cloud Run Worker Pool URL (max_instance_count=20) invoked by ReasoningEngine for heavy FFmpeg slicing and multimodal inference"
  value       = var.enable_standalone_cloud_run ? google_cloud_run_v2_service.cctv_audit_worker[0].uri : null
}

output "portal_url" {
  description = "IAP-protected supervisor portal service (<p>-portal); null when enable_portal_iap = false"
  value       = var.enable_portal_iap ? local.portal_url : null
}

output "worker_service_account_email" {
  description = "Runtime SA of both tiers. With workspace_impersonate_user set, share folders/SOP Sheet with that bot instead; otherwise with this SA (Shared Drives only)."
  value       = data.google_service_account.audit_worker_sa.email
}

output "workspace_dwd_client_id" {
  description = "Client ID to enter in admin.google.com -> Security -> Access and data control -> API controls -> Manage Domain Wide Delegation -> Add new (one-time, never expires)"
  value       = data.google_service_account.audit_worker_sa.unique_id
}

output "workspace_dwd_scopes" {
  description = "OAuth scopes to authorise for workspace_dwd_client_id (comma-separated, paste as-is)"
  value       = local.workspace_dwd_scopes
}

output "workspace_identity" {
  description = "Account that owns report Sheets/evidence clips and must be granted access to supervisor folders"
  value       = var.workspace_impersonate_user != "" ? var.workspace_impersonate_user : data.google_service_account.audit_worker_sa.email
}

output "gemini_enterprise_engine_id" {
  description = "Gemini Enterprise (Discovery Engine) App ID where the CCTV Audit Agent is registered"
  value       = local.ge_engine_id
}

output "gemini_enterprise_console_url" {
  description = "GCP Console URL to open the Gemini Enterprise App & Agents panel"
  value       = "https://console.cloud.google.com/gen-app-builder/engines?project=${var.project_id}"
}

# Consumed by the eval Cloud Build job (eval/cloudbuild_round.yaml), not by the runtime:
#   --substitutions=...,_EVAL_RESULTS_FOLDER_ID=$(terraform output -raw eval_results_folder_id),\
#     _EVAL_REPORT_TIME_ZONE=$(terraform output -raw eval_report_time_zone),\
#     _GOLDEN_URI=$(terraform output -raw eval_golden_uri),\
#     _GOLDEN_SHEET_ID=$(terraform output -raw eval_golden_sheet_id)
output "eval_results_folder_id" {
  description = "Drive folder in which every eval run creates its own timestamped Google Sheet report (empty = report skipped)"
  value       = var.eval_results_folder_id
}

output "eval_golden_uri" {
  description = "Golden set the eval Cloud Build job scores against (_GOLDEN_URI); empty = the job's built-in default"
  value       = var.eval_golden_uri

  precondition {
    condition     = !startswith(var.eval_golden_uri, "gs://${local.staging_bucket_name}/")
    error_message = "eval_golden_uri must not point into the staging bucket: its lifecycle rule deletes objects after 30 days."
  }
}

output "eval_golden_sheet_id" {
  description = "Customer label Sheet (+ 测评配置 tab) the eval Cloud Build job reads its golden set from (_GOLDEN_SHEET_ID)"
  value       = var.eval_golden_sheet_id

  precondition {
    condition     = var.eval_golden_sheet_id == "" || var.eval_golden_uri == ""
    error_message = "Set only one of eval_golden_sheet_id and eval_golden_uri: the eval refuses to guess which golden set to use."
  }
}

output "eval_report_time_zone" {
  description = "IANA time zone of the timestamp in eval report Sheet names (= scheduler_time_zone)"
  value       = var.scheduler_time_zone
}
