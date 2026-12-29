"""Strongly-typed configuration contract for Chagee CCTV AI Audit (SDD SSOT)."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .gcs_uri import is_gcs_target, normalize_gcs_target, split_generation

# Accepts both `/spreadsheets/d/<ID>` and the multi-account `/spreadsheets/u/<N>/d/<ID>`
# form that Google emits for users signed into more than one account.
_SHEET_URL_PATTERN = re.compile(r"/spreadsheets/(?:u/\d+/)?d/([a-zA-Z0-9_-]{15,})")
# A bare Spreadsheet ID never contains a scheme or a path separator.
_URL_SHAPED_PATTERN = re.compile(r"://|/")
# Object suffixes accepted for a GCS-hosted Master SOP workbook (Zero-GWS mode).
GCS_SOP_SUFFIXES = (".xlsx", ".json")

_LOGGER = logging.getLogger(__name__)


def _env_non_negative_float(name: str, default: float) -> float:
    """Reads a non-negative float from env `name`; unset/blank -> `default`; invalid or negative ->
    `default` plus a WARNING (a typo in a price env var must not crash the job or skew the ledger)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        _LOGGER.warning("%s=%r is not a number; falling back to default %s", name, raw, default)
        return default
    if value != value or value < 0:  # NaN or negative
        _LOGGER.warning("%s=%r must be a non-negative number; falling back to default %s", name, raw, default)
        return default
    return value


def _env_bounded_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """Reads an int from env `name`; unset/blank or non-integer -> `default` (non-integer logs a WARNING);
    out-of-range values are clamped into `[minimum, maximum]`."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        _LOGGER.warning("%s=%r is not an integer; falling back to default %d", name, raw, default)
        return default
    return max(minimum, min(maximum, val))


def extract_spreadsheet_id(raw_value: str) -> str:
    """Extract a clean Google Spreadsheet ID from a full docs.google.com URL or a bare ID.

    Fails fast on URL-shaped input we cannot parse (e.g. a Drive *folder* link pasted into
    `MASTER_PROMPT_SHEET_ID`) so the mistake surfaces as a container start-up crash, rather
    than being handed to the Sheets API verbatim and silently degrading every later audit to
    the bundled baseline prompt via the `load_active_config` exception fallback.
    """
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError("MASTER_PROMPT_SHEET_ID 不能为空")
    # Zero-GWS: a GCS-hosted Master SOP workbook (`gs://bucket/sop/master_sheet.xlsx` / `.json`,
    # or the Cloud Console / storage URL of that object) is normalised to `gs://bucket/<object>`.
    gcs_target = normalize_gcs_target(cleaned)
    if gcs_target is not None:
        # An optional `#<generation>` pins one archived version (GCS Object Versioning).
        obj = split_generation(gcs_target)[0][len("gs://"):].partition("/")[2]
        if not obj or not obj.lower().endswith(GCS_SOP_SUFFIXES):
            raise ValueError(
                f"MASTER_PROMPT_SHEET_ID 的 GCS 路径必须指向具体的 .xlsx 或 .json 文件对象"
                f"（如 gs://bucket/sop/master_sheet.xlsx，可选 #<generation> 锁定历史版本），当前为: {cleaned!r}"
            )
        return gcs_target
    match = _SHEET_URL_PATTERN.search(cleaned)
    if match:
        return match.group(1)
    if _URL_SHAPED_PATTERN.search(cleaned):
        raise ValueError(
            f"无法从 MASTER_PROMPT_SHEET_ID 解析出合法的 Google Spreadsheet ID: {cleaned!r}。"
            "请传入裸 ID，或形如 https://docs.google.com/spreadsheets/d/<ID>/edit 的完整链接。"
        )
    return cleaned


class AuditConfig(BaseModel):
    """Immutable runtime configuration aligned with Phase 2 SDD and CON-003."""

    # Deployment-specific values have no code default: main.tf sets them on the Cloud Run worker and
    # deploy/deploy_reasoning_engine.py on the ReasoningEngine. Empty = not configured; the code that
    # needs a value fails with the variable's name (gcp.get_genai_client, load_active_config).
    gcp_project: str = Field(
        default_factory=lambda: os.environ.get("GCP_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or ""
    )
    # The stack's region (main.tf var.region; CON-003 data residency of Cloud Run & GCS)
    gcp_location: str = Field(
        default_factory=lambda: os.environ.get("GCP_LOCATION", "")
    )
    # Vertex AI Gemini 3.8 Flash endpoint location (Gemini 3.x publisher models are served on 'global')
    vertex_model_location: str = Field(
        default_factory=lambda: os.environ.get("VERTEX_MODEL_LOCATION", "global")
    )
    staging_bucket: str = Field(
        default_factory=lambda: os.environ.get("STAGING_BUCKET", "")
    )
    # Empty = no Master Prompt Sheet configured (see PromptManager.load_active_config).
    master_prompt_sheet_id: str = Field(
        default_factory=lambda: os.environ.get("MASTER_PROMPT_SHEET_ID", "")
    )
    # Terraform-seeded gs://<project>-<prefix>-workspace/sop/master_sheet.xlsx (main.tf output gcs_sop_uri).
    # Empty = not provisioned. See `effective_sop_source`.
    gcs_sop_uri: str = Field(default_factory=lambda: os.environ.get("GCS_SOP_URI", ""))
    fallback_model_version: str = Field(
        default_factory=lambda: os.environ.get(
            "FALLBACK_MODEL_VERSION", "gemini-3.8-flash"
        )
    )
    default_prompt_version: str = Field(
        default_factory=lambda: os.environ.get(
            "DEFAULT_PROMPT_VERSION", "Prompt_v2.5_V10全量17条标准版"
        )
    )
    # SDD 1.1: Minimum resolution gate (>= 720P)
    min_short_edge_px: int = Field(default=720, ge=360)
    # SDD 1.1 / ADR-003: 10-minute (600s) segment duration with 1-minute (60s) overlap window for E2E multi-slice testing
    segment_duration_sec: int = Field(
        default_factory=lambda: int(os.environ.get("SEGMENT_DURATION_SEC", "600")),
        ge=60,
    )
    segment_overlap_sec: int = Field(
        default_factory=lambda: int(os.environ.get("SEGMENT_OVERLAP_SEC", "60")),
        ge=0,
    )
    # SDD 1.1 & 1.2: Dual-layer concurrency semaphores
    ffmpeg_concurrency: int = Field(default=2, ge=1, le=8)
    gemini_concurrency: int = Field(default=5, ge=1, le=20)
    # SDD 1.2: Explicit HTTPX timeout in milliseconds for one Gemini call on one video slice.
    # 750,000 ms = 12.5 min (2026-10-06, user decision): the customer's CCTV exports are at most
    # 5 min long (a few 10-min ones), and healthy agentic calls on such slices took 106-598 s in
    # production. The previous 30 min let one hung call stall a job for 32 min before the in-container
    # watchdog (`audit_service._slice_stall_timeout_sec`, this value + 120 s) cut it and the
    # sweep resumed it (job 42e5d3). Raise via env GEMINI_TIMEOUT_MS if longer clips become common.
    gemini_timeout_ms: int = Field(
        default_factory=lambda: int(os.environ.get("GEMINI_TIMEOUT_MS", "750000")),
        ge=30_000,
    )
    # How Gemini samples each video slice:
    #   "agentic" = the model picks moments to zoom into and pulls extra frames itself (Gemini 3.x only; default).
    #   "static"  = uniform frame sampling (~1 fps).
    video_media_processing: Literal["static", "agentic"] = Field(
        default_factory=lambda: os.environ.get("VIDEO_MEDIA_PROCESSING", "agentic").strip().lower(),
        validate_default=True,
    )
    # Token cost estimation rates (USD per 1M tokens for Gemini 3.8 Flash Standard Paid Tier:
    # https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash — $1.50 input / $7.50 output list price from Jan 1, 2027)
    # Override per customer contract / model via env INPUT_COST_PER_MILLION_USD / OUTPUT_COST_PER_MILLION_USD.
    input_cost_per_million_usd: float = Field(
        default_factory=lambda: _env_non_negative_float("INPUT_COST_PER_MILLION_USD", 1.5),
        ge=0.0,
    )
    output_cost_per_million_usd: float = Field(
        default_factory=lambda: _env_non_negative_float("OUTPUT_COST_PER_MILLION_USD", 7.5),
        ge=0.0,
    )
    # List price of the second-check model (Tab0 `Second_Check_Model`; default = gemini-4-argon, USD per 1M).
    second_check_input_cost_per_million_usd: float = Field(
        default_factory=lambda: _env_non_negative_float("SECOND_CHECK_INPUT_COST_PER_MILLION_USD", 4.0),
        ge=0.0,
    )
    second_check_output_cost_per_million_usd: float = Field(
        default_factory=lambda: _env_non_negative_float("SECOND_CHECK_OUTPUT_COST_PER_MILLION_USD", 20.0),
        ge=0.0,
    )
    enable_google_chat_notification: bool = Field(
        default_factory=lambda: os.environ.get("ENABLE_GOOGLE_CHAT_NOTIFICATION", "false").strip().lower()
        in ("1", "true", "yes", "on")
    )
    google_chat_webhook_url: str = Field(
        default_factory=lambda: os.environ.get("GOOGLE_CHAT_WEBHOOK_URL", "")
    )
    cloud_run_job_name: str = Field(
        # Falls back to Cloud Run Jobs' built-in `CLOUD_RUN_JOB` so a Job container always knows its own Job.
        default_factory=lambda: os.environ.get("CLOUD_RUN_JOB_NAME", "").strip()
        or os.environ.get("CLOUD_RUN_JOB", "").strip()
    )
    # M5 (design §5.2): deployment-wide cap of concurrently active scheduled stores across all Tab2 rules
    # (main.tf var.scheduled_max_concurrent_stores_total -> MAX_CONCURRENT_SCHEDULED_STORES).
    max_concurrent_scheduled_stores: int = Field(
        default_factory=lambda: _env_bounded_int("MAX_CONCURRENT_SCHEDULED_STORES", 20, minimum=1, maximum=100),
        ge=1,
        le=100,
    )
    # Cloud Run Worker Job task retry budget (main.tf local.worker_job_max_retries -> CCTV_JOB_MAX_RETRIES).
    worker_job_max_retries: int = Field(
        default_factory=lambda: _env_bounded_int("CCTV_JOB_MAX_RETRIES", 1, minimum=0, maximum=3),
        ge=0,
        le=3,
    )
    local_work_dir: Path = Field(
        default_factory=lambda: Path(os.environ.get("LOCAL_WORK_DIR", "/tmp/chagee_audit"))
    )
    agent_display_name: str = Field(
        default_factory=lambda: os.environ.get("AGENT_DISPLAY_NAME", "CHAGEE Store CCTV AI Auditor").strip()
        or "CHAGEE Store CCTV AI Auditor"
    )

    @field_validator("master_prompt_sheet_id", mode="before")
    @classmethod
    def _normalize_sheet_id(cls, v: str) -> str:
        return extract_spreadsheet_id(str(v)) if str(v).strip() else ""

    @field_validator("gcs_sop_uri", mode="before")
    @classmethod
    def _normalize_gcs_sop_uri(cls, v: str) -> str:
        raw = str(v or "").strip()
        if not raw:
            return ""
        normalized = extract_spreadsheet_id(raw)
        if not is_gcs_target(normalized):
            raise ValueError(f"GCS_SOP_URI 必须是 gs://<bucket>/<path>.xlsx|.json[#<generation>]，当前为: {raw!r}")
        return normalized

    def effective_sop_source(self, folder_id: str = "") -> str:
        """Resolves the active SOP source for `folder_id`.

        - If `master_prompt_sheet_id` is explicitly a `gs://` URI (including a `#<generation>` pin),
          it always wins.
        - Otherwise, when auditing a GCS folder (`gs://...`), prefer `gcs_sop_uri`
          (`gs://<workspace_bucket>/sop/master_sheet.xlsx`) if configured, so GCS mode runs with
          zero Google Workspace calls even on dual-mode deployments.
        - For Google Drive folders (or when `gcs_sop_uri` is unset), use `master_prompt_sheet_id`
          (falling back to `gcs_sop_uri` when `master_prompt_sheet_id` is empty).
        """
        primary = (self.master_prompt_sheet_id or "").strip()
        gcs_fallback = (self.gcs_sop_uri or "").strip()
        if is_gcs_target(primary):
            return primary
        if is_gcs_target(folder_id) and gcs_fallback:
            return gcs_fallback
        return primary or gcs_fallback


config = AuditConfig()
