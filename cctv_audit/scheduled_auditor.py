"""REQ-009: Daily Scheduled Auto-Audit Engine (Root Folder + Lookback Window + Cloud Run Jobs 24h).

Implements the 6 architectural components approved in SDD v4.2:
1. `[Tab 2: 定时巡检配置表]` (`Tab2_定时巡检配置表`) rule loading & `Last_Run_Status` write-back.
2. Timezone-aware trigger evaluation + GCS atomic daily lock (`ifGenerationMatch=0`).
3. Bottom-up Google Drive `createdTime` incremental discovery + Time-Agnostic Closest-Ancestor
   Carve-Out (`无视触发时间的全表 ENABLED 行就近归属`) + smallest-`row_index` tie-breaker.
4. 3-state per-file deduplication ledger (`DISPATCHED` / `COMPLETED` / `FAILED`) with automatic
   re-claim when a prior `DISPATCHED` job failed.
5. Leaf-folder store job splitting (`execution_backend="cloud_run_job"`) and Cloud Run Jobs v2
   `:run` API execution with container env overrides (`CCTV_AUDIT_JOB_ID`, `CCTV_AUDIT_USER_ID`,
   `CCTV_AUDIT_BATCH_ID`).
6. Optimistic-concurrency (`ifGenerationMatch`) batch fan-in aggregator that sends a single
   consolidated multi-store Google Chat summary card when the last store in the batch finishes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import posixpath
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from .config import config
from .gcp import LEGACY_EVIDENCE_SUBFOLDER_NAMES, WorkspaceConfigError
from .gcs_gateway import EVIDENCE_DIR_MARKER, is_gcs_target, parse_gcs_uri
from .jobs import TERMINAL_STATES, AuditJob, JobState
from .prompt_manager import (
    MasterSheetConfigError,
    PromptManager,
    ScheduledAuditRule,
    ScheduledEvalRule,
    gcs_uri_ancestor_names,
)
from .video_ingestor import VideoMetadataItem, natural_video_sort_key
from .workspace_reporter import EVIDENCE_SUBFOLDER_NAME

logger = logging.getLogger(__name__)


def _effective_cloud_run_job_name() -> str:
    """This stack's worker Cloud Run Job: `config.cloud_run_job_name` (CLOUD_RUN_JOB_NAME), else the built-in
    `CLOUD_RUN_JOB` env var Cloud Run Jobs sets in every execution container (read at call time)."""
    return (config.cloud_run_job_name or os.environ.get("CLOUD_RUN_JOB", "")).strip()


def _safe_slug(raw: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip()).strip("_")
    digest = hashlib.sha256((raw or "").encode("utf-8")).hexdigest()[:12]
    return f"{cleaned[:max_len]}_{digest}" if cleaned else digest


class FileLedgerState(str, Enum):
    DISPATCHED = "DISPATCHED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REJECTED_LOW_RES = "REJECTED_LOW_RES"


class FileLedgerEntry(BaseModel):
    """Per-video deduplication ledger stored at `schedules/ledgers/files/{safe_file_id}.json`."""

    file_id: str
    filename: str
    leaf_folder_id: str
    rule_id: str
    batch_id: str
    job_id: str
    user_id: str
    state: FileLedgerState = FileLedgerState.DISPATCHED
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    error_message: str = ""


class ScheduledStoreTask(BaseModel):
    """Status of one leaf-folder store `AuditJob` within a scheduled batch."""

    job_id: str
    user_id: str
    folder_id: str
    folder_name: str
    video_file_ids: List[str] = Field(default_factory=list)
    video_count: int = 0
    skipped_low_res_videos: List[str] = Field(default_factory=list)
    state: str = "RUNNING"
    violations_found: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    report_sheet_url: str = ""
    error_message: str = ""
    # V2 incremental default fields (appended only; legacy batch JSON stays loadable):
    unverified_count: int = 0
    red_line_count: int = 0
    country_code: str = ""
    matched_country_folder: str = ""
    # M5 fencing-token dispatch bookkeeping (states persisted upper-case:
    # "QUEUED" | "DISPATCHING" | "RUNNING" | "DONE" | "FAILED" | "REJECTED").
    dispatch_token: str = ""
    dispatched_at: float = 0.0
    dispatch_attempts: int = 0
    dispatch_uncertain: bool = False  # `:run` timed out / 429 / 5xx: outcome unknown until claimed or reconciled


class ScheduledBatchRecord(BaseModel):
    """Multi-store batch state record stored at `batches/{batch_id}.json` with CAS optimistic locking."""

    batch_id: str
    rule_id: str
    rule_name: str
    row_index: int
    root_folder_id: str
    root_folder_url: str
    supervisor_email: str
    local_date: str
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    store_tasks: Dict[str, ScheduledStoreTask] = Field(default_factory=dict)
    start_notification_sent: bool = False
    notification_sent: bool = False
    status_written: bool = False
    # V2 incremental default fields (appended only):
    progress_seq: int = 0  # monotonic counter incremented on every store-completion CAS
    final_status_text: str = ""  # canonical terminal Tab2 text, re-applied by the 15m tick self-heal
    # M5: per-rule concurrency (Tab2 Col J) and the effective value after the global clamp.
    max_concurrent_stores: int = 10
    effective_concurrent_stores: int = 10
    concurrency_clamped_note: str = ""


class ActiveSlotLease(BaseModel):
    """One global concurrency slot held by a dispatching / running scheduled store."""

    job_id: str
    batch_id: str = ""
    rule_id: str = ""
    user_id: str = ""
    state: str = "DISPATCHING"  # "DISPATCHING" | "RUNNING"
    dispatch_token: str = ""
    leased_at: float = Field(default_factory=time.time)
    heartbeat_at: float = 0.0
    updated_at: float = 0.0


class ActiveConcurrencyLeasePool(BaseModel):
    """`schedules/active_slots.json`: deployment-wide lease pool, CAS-guarded so the number of active
    scheduled stores across all rules never exceeds `config.max_concurrent_scheduled_stores`."""

    slots: Dict[str, ActiveSlotLease] = Field(default_factory=dict)
    updated_at: float = Field(default_factory=time.time)


ACTIVE_SLOTS_KEY = "schedules/active_slots.json"
ACTIVE_BATCHES_PREFIX = "schedules/active_batches/"
SCHEDULED_PREFLIGHT_CONCURRENCY = 8
DISPATCH_UNCERTAIN_TIMEOUT_SEC = 300.0
RUNNING_DEAD_HEARTBEAT_SEC = 600.0
ORPHAN_LEASE_GRACE_SEC = 60.0
MAX_DISPATCH_ATTEMPTS = 3
IN_FLIGHT_TASK_STATES = frozenset({"DISPATCHING", "RUNNING"})
TERMINAL_TASK_STATES = frozenset({"DONE", "FAILED", "REJECTED"})


# `finalize_store_in_batch` CAS budget (design §2.4): 20 attempts of AWS Full Jitter
# `U(0, min(2.0, 0.05 * 2^attempt))` -> sleep upper bound 0.05*(1+2+4+8+16+32) + 14*2.0 = 31.15s,
# expectation ~15.58s; no network dispatch or Sheets write ever happens inside the CAS loop.
BATCH_CAS_MAX_ATTEMPTS = 20
BATCH_CAS_BASE_SEC = 0.05
BATCH_CAS_CAP_SEC = 2.0
# How long a completed batch stays eligible for the 15m tick Tab2 final-status self-heal.
BATCH_STATUS_SELF_HEAL_WINDOW_SEC = 24 * 3600.0


def compute_full_jitter_backoff_sec(
    attempt: int, *, base_sec: float = BATCH_CAS_BASE_SEC, cap_sec: float = BATCH_CAS_CAP_SEC
) -> float:
    """AWS Full Jitter: `random.uniform(0, min(cap, base * 2**attempt))` for a 0-based `attempt`."""
    return random.uniform(0.0, min(cap_sec, base_sec * (2 ** max(0, int(attempt)))))


class DiscoveredVideoCandidate(BaseModel):
    """One newly uploaded video matched to its closest-ancestor enabled rule and leaf store folder."""

    file_id: str
    filename: str
    leaf_folder_id: str
    leaf_folder_name: str
    owner_rule_id: str
    created_time_iso: str = ""
    width: int = 1920
    height: int = 1080
    duration_sec: float = 300.0
    mime_type: str = "video/mp4"
    size_bytes: int = 0
    # M4 (design §4.2): folder names from the leaf store folder upward, continuing up to 4 parents above
    # the matched rule root; `ancestor_boundary_reached` = an unshared / 403 / 404 parent stopped the walk.
    ancestor_names: List[str] = Field(default_factory=list)
    ancestor_boundary_reached: bool = False


class ScheduledEvalTaskRecord(BaseModel):
    """State record for one Sheet-triggered golden-set evaluation (`Tab3_黄金集评测工作台`) stored at `eval_tasks/{eval_task_id}.json`."""

    eval_task_id: str
    eval_id: str
    eval_name: str
    row_index: int
    prompt_tab_name: str
    model_version: str
    golden_videos_folder_url: str = ""
    golden_videos_folder_id: str = ""
    golden_sheet_url: str
    golden_source_id: str
    results_folder_url: str = ""
    results_folder_id: str = ""
    supervisor_email: str
    state: str = "RUNNING"
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    report_sheet_url: str = ""
    summary_text: str = ""
    error_message: str = ""


class PreconditionFailedError(RuntimeError):
    """Raised when a GCS `ifGenerationMatch` CAS precondition fails (HTTP 412)."""


class ScheduledStateStore:
    """Atomic CAS state store for daily locks, 3-state file ledgers, and batch records.

    Uses live GCS (`gs://<staging_bucket>/...`) with `if_generation_match` when configured, and
    supports an in-memory / local directory store with exact generation numbers for unit tests.
    """

    def __init__(
        self,
        *,
        gcs_bucket_name: Optional[str] = None,
        local_dir: Optional[Path] = None,
        memory_store: Optional[Dict[str, str]] = None,
    ) -> None:
        self._bucket_name = (
            gcs_bucket_name if gcs_bucket_name is not None else (config.staging_bucket or "")
        ).replace("gs://", "").strip("/")
        self._local_dir = local_dir
        self._memory: Dict[str, str] = memory_store if memory_store is not None else {}
        self._generations: Dict[str, int] = {}
        self._use_memory = memory_store is not None or not self._bucket_name or bool(
            os.environ.get("PYTEST_CURRENT_TEST") and gcs_bucket_name is None
        )
        self._creds: Any = None
        # The in-memory / local backend is shared by `asyncio.to_thread` workers: make read-compare-write atomic.
        self._mem_lock = threading.RLock()

    ACTIVE_SLOTS_KEY = ACTIVE_SLOTS_KEY
    ACTIVE_BATCHES_PREFIX = ACTIVE_BATCHES_PREFIX

    def _get_token(self) -> str:
        import google.auth
        import google.auth.transport.requests

        if self._creds is None:
            self._creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/devstorage.read_write"]
            )
        if not getattr(self._creds, "valid", False):
            self._creds.refresh(google.auth.transport.requests.Request())
        return str(self._creds.token)

    def _request_gcs(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes] = None,
        content_type: str = "",
        timeout: float = 20.0,
    ) -> Tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self._get_token()}")
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read() or b""

    def read_text_with_generation(self, key: str) -> Tuple[Optional[str], int]:
        """Returns `(raw_json_text, generation)` or `(None, 0)` if the object does not exist."""
        if self._use_memory:
            with self._mem_lock:
                return self._read_memory_locked(key)

        return self._read_gcs(key)

    def _read_memory_locked(self, key: str) -> Tuple[Optional[str], int]:
        if True:
            if key in self._memory:
                return self._memory[key], self._generations.get(key, 1)
            if self._local_dir is not None:
                p = self._local_dir / key
                if p.exists():
                    raw = p.read_text(encoding="utf-8")
                    gen = self._generations.setdefault(key, 1)
                    self._memory[key] = raw
                    return raw, gen
            return None, 0

    def _read_gcs(self, key: str) -> Tuple[Optional[str], int]:
        bkt = urllib.parse.quote(self._bucket_name, safe="")
        obj = urllib.parse.quote(key, safe="")
        meta_url = f"https://storage.googleapis.com/storage/v1/b/{bkt}/o/{obj}?fields=generation"
        status, meta_body = self._request_gcs("GET", meta_url)
        if status == 404:
            return None, 0
        if status >= 400:
            raise RuntimeError(
                f"GCS metadata GET gs://{self._bucket_name}/{key} failed (HTTP {status}): "
                f"{meta_body[:200].decode('utf-8', 'replace')}"
            )
        meta_doc = json.loads(meta_body.decode("utf-8") or "{}")
        gen = int(meta_doc.get("generation") or 1)
        media_url = f"https://storage.googleapis.com/storage/v1/b/{bkt}/o/{obj}?alt=media&generation={gen}"
        m_status, m_body = self._request_gcs("GET", media_url)
        if m_status == 404:
            return None, 0
        if m_status >= 400:
            raise RuntimeError(
                f"GCS media GET gs://{self._bucket_name}/{key}#{gen} failed (HTTP {m_status}): "
                f"{m_body[:200].decode('utf-8', 'replace')}"
            )
        return m_body.decode("utf-8"), gen

    def write_text_cas(
        self, key: str, payload: str, *, if_generation_match: Optional[int] = None
    ) -> int:
        """Writes `payload` to `key` with optional `if_generation_match` precondition.

        - `if_generation_match == 0`: succeeds only if `key` does not exist yet.
        - `if_generation_match == N` (`N > 0`): succeeds only if current generation is `N`.
        - Raises `PreconditionFailedError` on generation mismatch.
        Returns the new generation number.
        """
        if self._use_memory:
            with self._mem_lock:
                current_raw, current_gen = self._read_memory_locked(key)
                exists = current_raw is not None
                if if_generation_match is not None:
                    if if_generation_match == 0 and exists:
                        raise PreconditionFailedError(f"Key {key} already exists (gen={current_gen})")
                    if if_generation_match > 0 and current_gen != if_generation_match:
                        raise PreconditionFailedError(
                            f"Key {key} generation mismatch: expected {if_generation_match}, got {current_gen}"
                        )
                new_gen = current_gen + 1
                self._memory[key] = payload
                self._generations[key] = new_gen
                if self._local_dir is not None:
                    p = self._local_dir / key
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(payload, encoding="utf-8")
                return new_gen

        bkt = urllib.parse.quote(self._bucket_name, safe="")
        obj = urllib.parse.quote(key, safe="")
        upload_url = f"https://storage.googleapis.com/upload/storage/v1/b/{bkt}/o?uploadType=media&name={obj}"
        if if_generation_match is not None:
            upload_url += f"&ifGenerationMatch={int(if_generation_match)}"
        status, resp_body = self._request_gcs(
            "POST",
            upload_url,
            body=payload.encode("utf-8"),
            content_type="application/json; charset=utf-8",
        )
        if status == 412:
            raise PreconditionFailedError(
                f"GCS CAS precondition failed (ifGenerationMatch={if_generation_match}) on gs://{self._bucket_name}/{key}"
            )
        if status >= 400:
            raise RuntimeError(
                f"GCS CAS upload gs://{self._bucket_name}/{key} failed (HTTP {status}): "
                f"{resp_body[:200].decode('utf-8', 'replace')}"
            )
        resp_doc = json.loads(resp_body.decode("utf-8") or "{}")
        return int(resp_doc.get("generation") or 1)

    def delete_key(self, key: str) -> bool:
        """Deletes `key` (idempotent: a missing object counts as deleted). Returns False on backend errors."""
        if self._use_memory:
            with self._mem_lock:
                self._memory.pop(key, None)
                self._generations.pop(key, None)
                if self._local_dir is not None:
                    p = self._local_dir / key
                    try:
                        p.unlink()
                    except FileNotFoundError:
                        pass
            return True
        bkt = urllib.parse.quote(self._bucket_name, safe="")
        obj = urllib.parse.quote(key, safe="")
        status, _ = self._request_gcs("DELETE", f"https://storage.googleapis.com/storage/v1/b/{bkt}/o/{obj}")
        return status in (200, 204, 404)

    @staticmethod
    def active_batch_key(batch_id: str) -> str:
        return f"{ACTIVE_BATCHES_PREFIX}{batch_id}.json"

    @staticmethod
    def lock_key(rule_id: str, local_date: str) -> str:
        return f"schedules/locks/{_safe_slug(rule_id)}_{local_date}.json"

    @staticmethod
    def file_ledger_key(file_id: str) -> str:
        return f"schedules/ledgers/files/{_safe_slug(file_id)}.json"

    @staticmethod
    def batch_key(batch_id: str) -> str:
        return f"batches/{batch_id}.json"

    @staticmethod
    def eval_lock_key(eval_id: str) -> str:
        return f"schedules/eval_locks/{_safe_slug(eval_id)}.json"

    @staticmethod
    def eval_task_key(eval_task_id: str) -> str:
        return f"eval_tasks/{eval_task_id}.json"

    def list_keys(self, prefix: str, *, limit: int = 200, max_pages: int = 20) -> List[str]:
        """Lists object keys starting with `prefix` (memory, local_dir, or GCS), newest-name first.

        GCS (R13-H-05): every `nextPageToken` page is fetched (bounded by `max_pages` x 1000 objects) and
        the full set is reverse-sorted BEFORE `[:limit]`, so lexicographic page order can never hide the
        newest batches once more than one page of history exists."""
        clean_pfx = (prefix or "").lstrip("/")
        if self._use_memory:
            with self._mem_lock:
                found: set[str] = {k for k in self._memory if k.startswith(clean_pfx)}
            if self._local_dir is not None and self._local_dir.exists():
                for p in self._local_dir.rglob("*.json"):
                    rel = str(p.relative_to(self._local_dir)).replace("\\", "/")
                    if rel.startswith(clean_pfx):
                        found.add(rel)
            return sorted(found, reverse=True)[:limit]

        bkt = urllib.parse.quote(self._bucket_name, safe="")
        pfx_q = urllib.parse.quote(clean_pfx, safe="")
        names: List[str] = []
        page_token = ""
        for _ in range(max(1, int(max_pages))):
            list_url = (
                f"https://storage.googleapis.com/storage/v1/b/{bkt}/o"
                f"?prefix={pfx_q}&maxResults=1000&fields=items(name),nextPageToken"
            )
            if page_token:
                list_url += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
            status, body = self._request_gcs("GET", list_url, timeout=10.0)
            if status >= 400:
                break
            try:
                doc = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                break
            names.extend(
                str(it.get("name") or "")
                for it in (doc.get("items") or [])
                if str(it.get("name") or "").endswith(".json")
            )
            page_token = str(doc.get("nextPageToken") or "")
            if not page_token:
                break
        names.sort(reverse=True)
        return names[:limit]

    def list_eval_tasks(self, *, limit: int = 50) -> List[ScheduledEvalTaskRecord]:
        """Loads recent `ScheduledEvalTaskRecord` entries from `eval_tasks/*.json` sorted by `created_at` desc."""
        keys = self.list_keys("eval_tasks/", limit=limit)
        records: List[ScheduledEvalTaskRecord] = []
        for k in keys:
            try:
                raw, _ = self.read_text_with_generation(k)
                if raw:
                    records.append(ScheduledEvalTaskRecord.model_validate_json(raw))
            except Exception as exc:
                logger.debug("Skipping unreadable eval task record %s: %s", k, exc)
        records.sort(key=lambda r: (r.created_at, r.updated_at), reverse=True)
        return records[:limit]

    def list_batches(self, *, limit: int = 50) -> List[ScheduledBatchRecord]:
        """Loads recent `ScheduledBatchRecord` entries from `batches/*.json` sorted by `created_at` desc."""
        keys = self.list_keys("batches/", limit=limit)
        records: List[ScheduledBatchRecord] = []
        for k in keys:
            try:
                raw, _ = self.read_text_with_generation(k)
                if raw:
                    records.append(ScheduledBatchRecord.model_validate_json(raw))
            except Exception as exc:
                logger.debug("Skipping unreadable batch record %s: %s", k, exc)
        records.sort(key=lambda r: (r.created_at, r.updated_at), reverse=True)
        return records[:limit]


def is_rule_due(
    rule: ScheduledAuditRule,
    now_utc: datetime,
    *,
    grace_minutes: int = 120,
) -> Tuple[bool, str]:
    """Evaluates whether `rule` is within its daily trigger window `[Trigger_Time, Trigger_Time + grace]`.

    Checks both today's local trigger timestamp and yesterday's local trigger timestamp so a
    late-night schedule (e.g. `23:30` with a 120-minute grace window spanning into `00:00–01:30`
    the next day) is never missed across the midnight boundary and always binds to its scheduled
    cycle date (`YYYY-MM-DD`).
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(rule.timezone)
    local_now = now_utc.astimezone(tz)
    local_date = local_now.strftime("%Y-%m-%d")
    if not rule.enabled:
        return False, local_date

    parts = rule.trigger_time.strip().split(":")
    hh, mm = int(parts[0]), int(parts[1])
    grace_sec = grace_minutes * 60.0

    target_today = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    delta_today = (local_now - target_today).total_seconds()
    if 0.0 <= delta_today <= grace_sec:
        return True, target_today.strftime("%Y-%m-%d")

    target_yesterday = target_today - timedelta(days=1)
    delta_yesterday = (local_now - target_yesterday).total_seconds()
    if 0.0 <= delta_yesterday <= grace_sec:
        return True, target_yesterday.strftime("%Y-%m-%d")

    return False, local_date


def resolve_canonical_enabled_rules(
    rules: Sequence[ScheduledAuditRule],
) -> Tuple[List[ScheduledAuditRule], List[Tuple[ScheduledAuditRule, ScheduledAuditRule]]]:
    """Resolves all `ENABLED` rules and applies the smallest-`row_index` tie-breaker for identical roots.

    Returns:
      - `canonical_rules`: One winning `ScheduledAuditRule` per unique `root_folder_id`.
      - `shadowed_pairs`: List of `(duplicate_rule, winner_rule)` pairs where two or more enabled
        rules pointed to the exact same `root_folder_id`.
    """
    by_root: Dict[str, List[ScheduledAuditRule]] = {}
    for r in rules:
        if not r.enabled or not r.root_folder_id:
            continue
        by_root.setdefault(r.root_folder_id, []).append(r)

    canonical: List[ScheduledAuditRule] = []
    shadowed: List[Tuple[ScheduledAuditRule, ScheduledAuditRule]] = []
    for root_id, group in by_root.items():
        group_sorted = sorted(group, key=lambda item: (item.row_index, item.rule_id))
        winner = group_sorted[0]
        canonical.append(winner)
        for dup in group_sorted[1:]:
            shadowed.append((dup, winner))
    canonical.sort(key=lambda item: item.row_index)
    return canonical, shadowed


def _parse_rfc3339_utc(ts_str: str) -> Optional[datetime]:
    cleaned = (ts_str or "").strip()
    if not cleaned:
        return None
    try:
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def discover_and_route_drive_videos_sync(
    drive_service: Any,
    *,
    canonical_enabled_rules: Sequence[ScheduledAuditRule],
    max_lookback_hours: float,
    now_utc: datetime,
    ffprobe_fallback: Optional[Callable[[str], Tuple[int, int, float]]] = None,
) -> Dict[str, List[DiscoveredVideoCandidate]]:
    """Bottom-up Google Drive incremental video discovery with Time-Agnostic Closest-Ancestor Carve-Out.

    1. Queries all non-trashed videos with `createdTime >= now_utc - max_lookback_hours`.
    2. For each video, walks up its `parents` folder chain (`max_depth = 15`), caching folder
       metadata (`id, name, parents, trashed`) so thousands of videos in the same store folders
       reuse cached parent lookups.
    3. Ignores any video inside `📁 违规证据切片_Evidence` or a trashed ancestor.
    4. At the FIRST ancestor folder (starting from `leaf_folder_id` upward) that matches ANY rule
       in `canonical_enabled_rules` (`enabled_root_owners`), assigns the video exclusively to that
       closest-ancestor rule, **regardless of each rule's `Trigger_Time`**.
    5. Filters each matched video against its assigned rule's own `lookback_hours` window.
    """
    if not canonical_enabled_rules:
        return {}
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    enabled_root_owners: Dict[str, ScheduledAuditRule] = {
        r.root_folder_id: r for r in canonical_enabled_rules if not is_gcs_target(r.root_folder_id)
    }
    if not enabled_root_owners:
        return {}

    global_cutoff = now_utc - timedelta(hours=max(1.0, float(max_lookback_hours)))
    cutoff_iso = global_cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_files: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    query = (
        f"mimeType contains 'video/' and trashed = false and createdTime >= '{cutoff_iso}'"
    )
    while True:
        resp = (
            drive_service.files()
            .list(
                q=query,
                fields=(
                    "nextPageToken, "
                    "files(id, name, mimeType, size, parents, createdTime, videoMediaMetadata)"
                ),
                pageSize=500,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(num_retries=3)
        )
        raw_files.extend(resp.get("files", []) or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    folder_cache: Dict[str, Dict[str, Any]] = {}

    def _get_folder_meta(fid: str) -> Optional[Dict[str, Any]]:
        if fid in folder_cache:
            return folder_cache[fid]
        try:
            meta = (
                drive_service.files()
                .get(
                    fileId=fid,
                    fields="id, name, parents, trashed",
                    supportsAllDrives=True,
                )
                .execute(num_retries=3)
            )
            folder_cache[fid] = meta
            return meta
        except Exception as exc:
            logger.debug("Could not fetch Drive folder metadata for %s: %s", fid, exc)
            folder_cache[fid] = {}
            return None

    routed: Dict[str, List[DiscoveredVideoCandidate]] = {
        r.rule_id: [] for r in canonical_enabled_rules
    }

    for f in raw_files:
        vid_id = str(f.get("id") or "").strip()
        vid_name = str(f.get("name") or "").strip()
        parents = f.get("parents") or []
        if not vid_id or not vid_name or not parents:
            continue
        leaf_folder_id = str(parents[0]).strip()
        if not leaf_folder_id:
            continue

        # Walk bottom-up from leaf_folder_id to find the FIRST ancestor matching any enabled rule
        curr_id: Optional[str] = leaf_folder_id
        leaf_folder_name = leaf_folder_id
        matched_rule: Optional[ScheduledAuditRule] = None
        skip_video = False
        visited: set[str] = set()
        ancestor_names: List[str] = []
        ancestor_boundary_reached = False

        for depth in range(15):
            if not curr_id or curr_id in visited:
                break
            visited.add(curr_id)
            meta = _get_folder_meta(curr_id)
            if not meta:
                break
            if meta.get("trashed"):
                skip_video = True
                break
            fname = str(meta.get("name") or curr_id).strip()
            if depth == 0:
                leaf_folder_name = fname
            ancestor_names.append(fname)
            if (
                fname == EVIDENCE_SUBFOLDER_NAME
                or fname in LEGACY_EVIDENCE_SUBFOLDER_NAMES
                or EVIDENCE_DIR_MARKER in fname
                or "Evidence_Clips" in fname
                or "违规证据切片" in fname
            ):
                skip_video = True
                break
            if curr_id in enabled_root_owners:
                matched_rule = enabled_root_owners[curr_id]
                # M4 (R13-M-06): keep walking up to 4 parents ABOVE the rule root (country folders often
                # sit above it), reusing the cached metadata; an unshared/403/404 parent stops cleanly.
                p_list = meta.get("parents") or []
                above_id: Optional[str] = str(p_list[0]).strip() if p_list else None
                for _ in range(4):
                    if not above_id or above_id in visited:
                        break
                    visited.add(above_id)
                    above_meta = _get_folder_meta(above_id)
                    if not above_meta:
                        ancestor_boundary_reached = True
                        break
                    ancestor_names.append(str(above_meta.get("name") or above_id).strip())
                    ap = above_meta.get("parents") or []
                    above_id = str(ap[0]).strip() if ap else None
                break
            p_list = meta.get("parents") or []
            curr_id = str(p_list[0]).strip() if p_list else None

        if skip_video or matched_rule is None:
            continue

        # Verify the video's createdTime is within the matched rule's own lookback_hours
        created_str = str(f.get("createdTime") or "")
        created_dt = _parse_rfc3339_utc(created_str)
        if created_dt is not None:
            rule_cutoff = now_utc - timedelta(hours=float(matched_rule.lookback_hours))
            if created_dt < rule_cutoff:
                continue

        vmeta = f.get("videoMediaMetadata") or {}
        width = int(vmeta.get("width") or 0)
        height = int(vmeta.get("height") or 0)
        dur_ms = int(vmeta.get("durationMillis") or 0)
        duration_sec = round(dur_ms / 1000.0, 2) if dur_ms > 0 else 0.0
        if (width <= 0 or height <= 0 or duration_sec <= 0.0) and ffprobe_fallback is not None:
            try:
                pw, ph, pd = ffprobe_fallback(vid_id)
                width = width or pw
                height = height or ph
                duration_sec = duration_sec or pd
            except Exception:
                pass
        if width <= 0 or height <= 0:
            width, height = 1920, 1080
        if duration_sec <= 0.0:
            duration_sec = 300.0

        routed[matched_rule.rule_id].append(
            DiscoveredVideoCandidate(
                file_id=vid_id,
                filename=vid_name,
                leaf_folder_id=leaf_folder_id,
                leaf_folder_name=leaf_folder_name,
                owner_rule_id=matched_rule.rule_id,
                created_time_iso=created_str,
                width=width,
                height=height,
                duration_sec=duration_sec,
                mime_type=str(f.get("mimeType") or "video/mp4"),
                size_bytes=int(f.get("size") or 0),
                ancestor_names=list(ancestor_names),
                ancestor_boundary_reached=ancestor_boundary_reached,
            )
        )

    for r_id in routed:
        routed[r_id].sort(
            key=lambda c: (c.leaf_folder_name, natural_video_sort_key(c.filename))
        )
    return routed


def discover_and_route_gcs_videos_sync(
    gcs_gateway: Any,
    *,
    canonical_enabled_rules: Sequence[ScheduledAuditRule],
    now_utc: datetime,
) -> Dict[str, List[DiscoveredVideoCandidate]]:
    """GCS prefix hierarchical video discovery with Time-Agnostic Closest-Ancestor Carve-Out."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    gcs_rules = [r for r in canonical_enabled_rules if is_gcs_target(r.root_folder_id)]
    if not gcs_rules:
        return {}

    enabled_prefix_owners: Dict[str, ScheduledAuditRule] = {}
    buckets_to_scan: Dict[str, List[ScheduledAuditRule]] = {}
    for r in gcs_rules:
        bkt, pfx = parse_gcs_uri(r.root_folder_id)
        norm_uri = f"gs://{bkt}/{pfx}".rstrip("/")
        enabled_prefix_owners[norm_uri] = r
        buckets_to_scan.setdefault(bkt, []).append(r)

    routed: Dict[str, List[DiscoveredVideoCandidate]] = {r.rule_id: [] for r in gcs_rules}
    for bucket, b_rules in buckets_to_scan.items():
        # List all objects under each top-level prefix
        seen_objects: Dict[str, Dict[str, Any]] = {}
        for r in b_rules:
            _, pfx = parse_gcs_uri(r.root_folder_id)
            page_token = ""
            while True:
                url = (
                    f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(bucket, safe='')}/o"
                    f"?prefix={urllib.parse.quote(pfx + '/' if pfx else '', safe='')}"
                    "&fields=nextPageToken,items(name,size,contentType,timeCreated,updated,metadata)"
                )
                if page_token:
                    url += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
                status, body = gcs_gateway._request("GET", url, timeout=20.0)
                if status >= 400:
                    break
                page = json.loads(body.decode("utf-8") or "{}")
                for item in page.get("items", []) or []:
                    obj_name = str(item.get("name") or "")
                    if obj_name and gcs_gateway._is_video_object(item):
                        seen_objects[obj_name] = item
                page_token = str(page.get("nextPageToken") or "")
                if not page_token:
                    break

        for obj_name, item in seen_objects.items():
            parent_dir = posixpath.dirname(obj_name).strip("/")
            leaf_uri = f"gs://{bucket}/{parent_dir}".rstrip("/")
            curr_dir = parent_dir
            matched_rule: Optional[ScheduledAuditRule] = None
            while True:
                cand_uri = f"gs://{bucket}/{curr_dir}".rstrip("/")
                if cand_uri in enabled_prefix_owners:
                    matched_rule = enabled_prefix_owners[cand_uri]
                    break
                if not curr_dir:
                    break
                curr_dir = posixpath.dirname(curr_dir).strip("/") if "/" in curr_dir else ""

            if matched_rule is None:
                continue

            created_str = str(item.get("timeCreated") or item.get("updated") or "")
            created_dt = _parse_rfc3339_utc(created_str)
            if created_dt is not None:
                rule_cutoff = now_utc - timedelta(hours=float(matched_rule.lookback_hours))
                if created_dt < rule_cutoff:
                    continue

            w, h, d = gcs_gateway._object_dims(bucket, item)
            if w <= 0 or h <= 0:
                w, h = 1920, 1080
            if d <= 0.0:
                d = 300.0
            routed[matched_rule.rule_id].append(
                DiscoveredVideoCandidate(
                    file_id=f"gs://{bucket}/{obj_name}",
                    filename=posixpath.basename(obj_name),
                    leaf_folder_id=leaf_uri,
                    leaf_folder_name=posixpath.basename(parent_dir) or bucket,
                    owner_rule_id=matched_rule.rule_id,
                    created_time_iso=created_str,
                    width=w,
                    height=h,
                    duration_sec=d,
                    mime_type=str(item.get("contentType") or "video/mp4"),
                    size_bytes=int(item.get("size") or 0),
                    ancestor_names=gcs_uri_ancestor_names(leaf_uri),
                )
            )

    for r_id in routed:
        routed[r_id].sort(
            key=lambda c: (c.leaf_folder_name, natural_video_sort_key(c.filename))
        )
    return routed


class ScheduledAuditEngine:
    """Orchestrates daily scheduled rules, 3-state file ledgers, Cloud Run Jobs dispatch, and Batch fan-in."""

    def __init__(
        self,
        *,
        audit_service: Any,
        state_store: Optional[ScheduledStateStore] = None,
        drive_service_factory: Optional[Callable[[str], Any]] = None,
        cloud_run_job_dispatcher: Optional[Callable[[AuditJob], Any]] = None,
        eval_runner: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.service = audit_service
        self.state_store = state_store if state_store is not None else ScheduledStateStore()
        self._drive_service_factory = drive_service_factory
        self._cloud_run_job_dispatcher = cloud_run_job_dispatcher
        self._eval_runner = eval_runner
        # True when the last `execute_scheduled_store_job` call was fenced off (stale token / live owner /
        # already terminal): job_runner then exits 0 so Cloud Run never retries a no-op execution.
        self.last_store_job_fenced_exit = False

    def _get_drive_service(self, supervisor_email: str) -> Any:
        if self._drive_service_factory is not None:
            return self._drive_service_factory(supervisor_email)
        from .gcp import GoogleWorkspaceGateway

        gw = GoogleWorkspaceGateway(impersonate_user=supervisor_email)
        return gw._drive_service()

    def try_acquire_daily_rule_lock(
        self, rule: ScheduledAuditRule, local_date: str, now_utc: datetime
    ) -> bool:
        """Atomically acquires `schedules/locks/{rule_id}_{local_date}.json` (`if_generation_match=0`).

        If a lock for `(rule_id, local_date)` already exists, inspects its stored `trigger_time` and
        `timezone`: if the operator changed `Trigger_Hour_UTC` / `Trigger_Minute_UTC` in the Sheet
        on the same day, CAS-updates the lock (`if_generation_match=existing_gen`) so the rescheduled
        time executes immediately without being blocked by an earlier hour's lock.
        """
        key = self.state_store.lock_key(rule.rule_id, local_date)
        payload = json.dumps(
            {
                "rule_id": rule.rule_id,
                "rule_name": rule.rule_name,
                "local_date": local_date,
                "timezone": rule.timezone,
                "trigger_time": rule.trigger_time,
                "acquired_at": now_utc.isoformat(),
            },
            ensure_ascii=False,
        )
        try:
            self.state_store.write_text_cas(key, payload, if_generation_match=0)
            return True
        except PreconditionFailedError:
            raw_existing, existing_gen = self.state_store.read_text_with_generation(key)
            if raw_existing and existing_gen > 0:
                try:
                    existing_doc = json.loads(raw_existing)
                except Exception:
                    existing_doc = {}
                prev_time = str(existing_doc.get("trigger_time") or "").strip()
                prev_tz = str(existing_doc.get("timezone") or "").strip()
                if prev_time != rule.trigger_time or prev_tz != rule.timezone:
                    try:
                        self.state_store.write_text_cas(
                            key, payload, if_generation_match=existing_gen
                        )
                        return True
                    except PreconditionFailedError:
                        return False
            return False

    async def claim_video_file(
        self,
        candidate: DiscoveredVideoCandidate,
        *,
        rule: ScheduledAuditRule,
        batch_id: str,
        provisional_job_id: str,
    ) -> bool:
        """Attempts to claim `candidate` in the 3-state file ledger (`DISPATCHED` / `COMPLETED` / `FAILED`).

        - If no ledger exists: creates with `if_generation_match=0` (`DISPATCHED`) -> `True`.
        - If `COMPLETED`: skips -> `False`.
        - If `FAILED`: re-claims with `if_generation_match=gen` -> `True`.
        - If `DISPATCHED`: inspects the referenced `AuditJob`:
          - If `DONE`: upgrades ledger to `COMPLETED` and returns `False`.
          - If `FAILED` or missing or stale (`> 24h`): re-claims with `if_generation_match=gen` -> `True`.
          - Otherwise (actively running): returns `False`.
        """
        key = self.state_store.file_ledger_key(candidate.file_id)
        raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, key)
        now_ts = time.time()

        if raw is None:
            entry = FileLedgerEntry(
                file_id=candidate.file_id,
                filename=candidate.filename,
                leaf_folder_id=candidate.leaf_folder_id,
                rule_id=rule.rule_id,
                batch_id=batch_id,
                job_id=provisional_job_id,
                user_id=rule.supervisor_email,
                state=FileLedgerState.DISPATCHED,
                created_at=now_ts,
                updated_at=now_ts,
            )
            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    key,
                    entry.model_dump_json(indent=2),
                    if_generation_match=0,
                )
                return True
            except PreconditionFailedError:
                return False

        try:
            existing = FileLedgerEntry.model_validate_json(raw)
        except Exception:
            existing = None

        if existing is not None:
            if existing.state in (
                FileLedgerState.COMPLETED,
                FileLedgerState.REJECTED_LOW_RES,
            ):
                return False
            if existing.state == FileLedgerState.DISPATCHED:
                prev_job = await self.service.jobs.get(existing.user_id, existing.job_id)
                if prev_job is not None:
                    if prev_job.state == JobState.DONE:
                        completed_entry = existing.model_copy(
                            update={"state": FileLedgerState.COMPLETED, "updated_at": now_ts}
                        )
                        try:
                            await asyncio.to_thread(
                                self.state_store.write_text_cas,
                                key,
                                completed_entry.model_dump_json(indent=2),
                                if_generation_match=gen,
                            )
                        except PreconditionFailedError:
                            pass
                        return False
                    if (
                        prev_job.state in (JobState.RUNNING, JobState.QUEUED)
                        and (now_ts - max(prev_job.heartbeat_at, prev_job.updated_at)) < 86400.0
                    ):
                        # A QUEUED store keeps its videos locked until it runs (or 24h pass).
                        return False
                elif (now_ts - existing.updated_at) < 3600.0:
                    return False

        reclaimed = FileLedgerEntry(
            file_id=candidate.file_id,
            filename=candidate.filename,
            leaf_folder_id=candidate.leaf_folder_id,
            rule_id=rule.rule_id,
            batch_id=batch_id,
            job_id=provisional_job_id,
            user_id=rule.supervisor_email,
            state=FileLedgerState.DISPATCHED,
            created_at=existing.created_at if existing else now_ts,
            updated_at=now_ts,
        )
        try:
            await asyncio.to_thread(
                self.state_store.write_text_cas,
                key,
                reclaimed.model_dump_json(indent=2),
                if_generation_match=gen,
            )
            return True
        except PreconditionFailedError:
            return False

    async def mark_file_ledger_terminal(
        self,
        file_id: str,
        *,
        job_id: str,
        succeeded: bool,
        error_message: str = "",
        terminal_state: Optional[FileLedgerState] = None,
    ) -> None:
        """Transitions a file's ledger entry to `COMPLETED`, `REJECTED_LOW_RES`, or `FAILED` when its store job finishes."""
        key = self.state_store.file_ledger_key(file_id)
        target_state = (
            terminal_state
            if terminal_state is not None
            else (FileLedgerState.COMPLETED if succeeded else FileLedgerState.FAILED)
        )
        for _ in range(3):
            raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, key)
            if raw is None:
                return
            try:
                entry = FileLedgerEntry.model_validate_json(raw)
            except Exception:
                return
            if (
                entry.job_id
                and entry.job_id != job_id
                and entry.state in (FileLedgerState.COMPLETED, FileLedgerState.REJECTED_LOW_RES)
            ):
                return
            updated = entry.model_copy(
                update={
                    "job_id": job_id,
                    "state": target_state,
                    "updated_at": time.time(),
                    "error_message": (
                        ""
                        if target_state == FileLedgerState.COMPLETED
                        else (error_message or "")[:240]
                    ),
                }
            )
            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    key,
                    updated.model_dump_json(indent=2),
                    if_generation_match=gen,
                )
                return
            except PreconditionFailedError:
                await asyncio.sleep(0.05)

    # ------------------------------------------------------------------
    # M5 (design §5.3): global lease pool, active-batch index, fencing-token dispatch
    # ------------------------------------------------------------------

    @staticmethod
    def global_concurrency_cap() -> int:
        try:
            return max(1, int(config.max_concurrent_scheduled_stores))
        except Exception:  # pragma: no cover - defensive
            return 20

    @classmethod
    def effective_concurrency(cls, rule: ScheduledAuditRule) -> Tuple[int, int, str]:
        """(requested Col J value, effective value after the deployment-wide clamp, clamp note)."""
        requested = int(getattr(rule, "max_concurrent_stores", 10) or 10)
        cap = cls.global_concurrency_cap()
        if requested > cap:
            return requested, cap, f"(clamped to global limit {cap})"
        return requested, requested, ""

    async def _read_lease_pool(self) -> Tuple[ActiveConcurrencyLeasePool, int]:
        raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, ACTIVE_SLOTS_KEY)
        if not raw:
            return ActiveConcurrencyLeasePool(), 0
        try:
            return ActiveConcurrencyLeasePool.model_validate_json(raw), gen
        except Exception as exc:
            logger.error("Corrupt %s (%s); treating as empty pool", ACTIVE_SLOTS_KEY, exc)
            return ActiveConcurrencyLeasePool(), gen

    async def _lease_pool_cas(
        self, mutate: Callable[[ActiveConcurrencyLeasePool], Tuple[bool, Any]]
    ) -> Any:
        """Independent CAS on `schedules/active_slots.json`; `mutate(pool) -> (changed, result)`."""
        for attempt in range(BATCH_CAS_MAX_ATTEMPTS):
            pool, gen = await self._read_lease_pool()
            changed, result = mutate(pool)
            if not changed:
                return result
            pool.updated_at = time.time()
            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    ACTIVE_SLOTS_KEY,
                    pool.model_dump_json(indent=2),
                    if_generation_match=gen,
                )
                return result
            except PreconditionFailedError:
                await asyncio.sleep(compute_full_jitter_backoff_sec(attempt))
        logger.error("Lease pool CAS exhausted %d attempts", BATCH_CAS_MAX_ATTEMPTS)
        return None

    async def _release_lease(self, job_id: str, *, only_token: str = "") -> bool:
        def _mut(pool: ActiveConcurrencyLeasePool) -> Tuple[bool, bool]:
            lease = pool.slots.get(job_id)
            if lease is None:
                return False, False
            if only_token and lease.dispatch_token and lease.dispatch_token != only_token:
                return False, False
            pool.slots.pop(job_id, None)
            return True, True

        return bool(await self._lease_pool_cas(_mut))

    async def _mark_lease_running(self, job_id: str, token: str) -> None:
        def _mut(pool: ActiveConcurrencyLeasePool) -> Tuple[bool, None]:
            lease = pool.slots.get(job_id)
            if lease is None or (token and lease.dispatch_token and lease.dispatch_token != token):
                return False, None
            now = time.time()
            lease.state = "RUNNING"
            lease.heartbeat_at = now
            lease.updated_at = now
            return True, None

        await self._lease_pool_cas(_mut)

    async def _batch_cas(
        self, batch_id: str, mutate: Callable[[ScheduledBatchRecord], Tuple[bool, Any]]
    ) -> Any:
        """Independent CAS on `batches/{batch_id}.json`; `mutate(batch) -> (changed, result)`."""
        b_key = self.state_store.batch_key(batch_id)
        for attempt in range(BATCH_CAS_MAX_ATTEMPTS):
            raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, b_key)
            if raw is None:
                return None
            batch = ScheduledBatchRecord.model_validate_json(raw)
            changed, result = mutate(batch)
            if not changed:
                return result
            batch.updated_at = time.time()
            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    b_key,
                    batch.model_dump_json(indent=2),
                    if_generation_match=gen,
                )
                return result
            except PreconditionFailedError:
                await asyncio.sleep(compute_full_jitter_backoff_sec(attempt))
        logger.error("Batch %s CAS exhausted %d attempts", batch_id, BATCH_CAS_MAX_ATTEMPTS)
        return None

    async def _read_batch(self, batch_id: str) -> Optional[ScheduledBatchRecord]:
        raw, _ = await asyncio.to_thread(
            self.state_store.read_text_with_generation, self.state_store.batch_key(batch_id)
        )
        if not raw:
            return None
        try:
            return ScheduledBatchRecord.model_validate_json(raw)
        except Exception as exc:
            logger.warning("Unreadable batch record %s: %s", batch_id, exc)
            return None

    async def _write_active_batch_index(self, batch: ScheduledBatchRecord) -> None:
        doc = {
            "batch_id": batch.batch_id,
            "rule_id": batch.rule_id,
            "row_index": batch.row_index,
            "created_at": batch.created_at,
        }
        try:
            await asyncio.to_thread(
                self.state_store.write_text_cas,
                self.state_store.active_batch_key(batch.batch_id),
                json.dumps(doc),
                if_generation_match=None,
            )
        except Exception as exc:
            logger.error("Could not write active batch index for %s: %s", batch.batch_id, exc)

    async def _delete_active_batch_index(self, batch_id: str) -> None:
        try:
            await asyncio.to_thread(self.state_store.delete_key, self.state_store.active_batch_key(batch_id))
        except Exception as exc:
            logger.warning("Could not delete active batch index for %s: %s", batch_id, exc)

    async def _list_active_batches(self) -> List[ScheduledBatchRecord]:
        try:
            keys = await asyncio.to_thread(self.state_store.list_keys, ACTIVE_BATCHES_PREFIX, limit=1000)
        except Exception as exc:
            logger.warning("Cannot list active batch index: %s", exc)
            return []
        out: List[ScheduledBatchRecord] = []
        for key in keys:
            batch_id = posixpath.basename(key)[: -len(".json")] if key.endswith(".json") else posixpath.basename(key)
            rec = await self._read_batch(batch_id)
            if rec is None:
                continue
            out.append(rec)
        return out

    @staticmethod
    def _task_sort_key(t: ScheduledStoreTask) -> Tuple[str, str]:
        return (t.folder_name, t.job_id)

    @staticmethod
    def _batch_counts(batch: ScheduledBatchRecord) -> Dict[str, int]:
        counts = {"total": len(batch.store_tasks), "terminal": 0, "in_flight": 0, "queued": 0, "done": 0}
        for t in batch.store_tasks.values():
            st = (t.state or "").upper()
            if st in TERMINAL_TASK_STATES:
                counts["terminal"] += 1
                if st == "DONE":
                    counts["done"] += 1
            elif st in IN_FLIGHT_TASK_STATES:
                counts["in_flight"] += 1
            elif st == "QUEUED":
                counts["queued"] += 1
        return counts

    async def _reserve_next_store(self) -> Optional[Tuple[str, ScheduledStoreTask, str]]:
        """Fair, starvation-free pick across all active batches + slot lease + batch QUEUED->DISPATCHING.

        Priority `(in_flight / effective_cap, created_at, batch_id)` ascending. Lease first (slot CAS), then the
        batch CAS; a lost batch CAS is compensated by releasing the temporary lease. No CAS is nested."""
        cap = self.global_concurrency_cap()
        pool, _ = await self._read_lease_pool()
        if len(pool.slots) >= cap:
            return None
        candidates: List[Tuple[Tuple[float, float, str], ScheduledBatchRecord, ScheduledStoreTask]] = []
        for rec in await self._list_active_batches():
            counts = self._batch_counts(rec)
            eff = max(1, int(rec.effective_concurrent_stores or 1))
            if counts["queued"] <= 0 or counts["in_flight"] >= eff:
                continue
            queued = sorted(
                (t for t in rec.store_tasks.values() if (t.state or "").upper() == "QUEUED"),
                key=self._task_sort_key,
            )
            candidates.append(((counts["in_flight"] / eff, float(rec.created_at), rec.batch_id), rec, queued[0]))
        candidates.sort(key=lambda c: c[0])
        for _prio, rec, task in candidates:
            tok = f"dt_{uuid.uuid4().hex[:16]}"
            now = time.time()

            def _take_slot(p: ActiveConcurrencyLeasePool) -> Tuple[bool, str]:
                if task.job_id in p.slots:
                    return False, "held"
                if len(p.slots) >= cap:
                    return False, "full"
                p.slots[task.job_id] = ActiveSlotLease(
                    job_id=task.job_id,
                    batch_id=rec.batch_id,
                    rule_id=rec.rule_id,
                    user_id=task.user_id,
                    state="DISPATCHING",
                    dispatch_token=tok,
                    leased_at=now,
                )
                return True, "ok"

            slot_res = await self._lease_pool_cas(_take_slot)
            if slot_res == "full" or slot_res is None:
                return None
            if slot_res != "ok":
                continue

            def _to_dispatching(b: ScheduledBatchRecord) -> Tuple[bool, Optional[ScheduledStoreTask]]:
                cur = b.store_tasks.get(task.job_id)
                if cur is None or (cur.state or "").upper() != "QUEUED":
                    return False, None
                if self._batch_counts(b)["in_flight"] >= max(1, int(b.effective_concurrent_stores or 1)):
                    return False, None
                upd = cur.model_copy(
                    update={
                        "state": "DISPATCHING",
                        "dispatch_token": tok,
                        "dispatched_at": now,
                        "dispatch_attempts": int(cur.dispatch_attempts) + 1,
                        "dispatch_uncertain": False,
                    }
                )
                b.store_tasks[task.job_id] = upd
                return True, upd

            reserved = await self._batch_cas(rec.batch_id, _to_dispatching)
            if reserved is None:
                await self._release_lease(task.job_id, only_token=tok)  # compensating release
                continue
            return rec.batch_id, reserved, tok
        return None

    async def _fill_slots(self, *, max_dispatches: int = 500) -> int:
        """Dispatches QUEUED stores while global + per-batch capacity remains. Returns the number dispatched."""
        dispatched = 0
        for _ in range(max_dispatches):
            try:
                picked = await self._reserve_next_store()
            except Exception as exc:
                logger.error("Slot backfill selection failed: %s", exc)
                break
            if picked is None:
                break
            batch_id, task, tok = picked
            try:
                await self._dispatch_reserved_store(batch_id, task, tok)
            except Exception as exc:
                logger.error("Dispatch of store %s (batch %s) failed: %s", task.job_id, batch_id, exc)
            dispatched += 1
        return dispatched

    async def _job_with_generation(self, user_id: str, job_id: str) -> Tuple[Optional[AuditJob], Optional[str]]:
        reader = getattr(self.service.jobs, "get_with_generation", None)
        if callable(reader):
            return await reader(user_id, job_id)
        return await self.service.jobs.get(user_id, job_id), None

    async def _job_cas(
        self, job: AuditJob, expected_generation: Optional[str], *, touch_heartbeat: bool = False
    ) -> Tuple[bool, Optional[AuditJob]]:
        writer = getattr(self.service.jobs, "save_cas", None)
        if callable(writer):
            ok, saved, _gen = await writer(job, expected_generation=expected_generation, touch_heartbeat=touch_heartbeat)
            return bool(ok), saved
        return True, await self.service.jobs.save(job)

    async def _dispatch_reserved_store(self, batch_id: str, task: ScheduledStoreTask, tok: str) -> str:
        """`AuditJob.pending_dispatch_token = tok` (outside every other CAS), then the Cloud Run `:run`."""
        job: Optional[AuditJob] = None
        for _ in range(5):
            cur, gen = await self._job_with_generation(task.user_id, task.job_id)
            if cur is None or cur.state != JobState.QUEUED:
                break
            ok, saved = await self._job_cas(
                cur.model_copy(update={"pending_dispatch_token": tok, "batch_id": batch_id}), gen
            )
            if ok:
                job = saved
                break
        if job is None:
            cur = await self.service.jobs.get(task.user_id, task.job_id)
            logger.warning(
                "Store job %s is not QUEUED (%s); rolling back its reservation",
                task.job_id, cur.state.value if cur else "missing",
            )
            await self._rollback_reservation(batch_id, task.job_id, tok, terminal_job=cur)
            return "skipped"
        outcome = await self._invoke_dispatcher(job, tok)
        if outcome == "ok":
            return outcome
        if outcome == "uncertain":
            def _flag(b: ScheduledBatchRecord) -> Tuple[bool, None]:
                cur_t = b.store_tasks.get(task.job_id)
                if cur_t is None or cur_t.dispatch_token != tok or (cur_t.state or "").upper() != "DISPATCHING":
                    return False, None
                b.store_tasks[task.job_id] = cur_t.model_copy(update={"dispatch_uncertain": True})
                return True, None

            await self._batch_cas(batch_id, _flag)
            return outcome
        await self._rollback_dispatch(batch_id, task.user_id, task.job_id, tok, reason="Cloud Run Job :run was rejected")
        return outcome

    async def _invoke_dispatcher(self, job: AuditJob, tok: str) -> str:
        """'ok' | 'failed' (deterministic) | 'uncertain' (timeout / network / 429 / 5xx)."""
        if self._cloud_run_job_dispatcher is not None:
            try:
                res = self._cloud_run_job_dispatcher(job)
                if asyncio.iscoroutine(res):
                    res = await res
            except Exception as exc:
                logger.error("Injected dispatcher failed for job %s: %s", job.job_id, exc)
                return "failed"
            if res is False:
                return "failed"
            return "ok"
        effective_job_name = _effective_cloud_run_job_name()
        if effective_job_name and not os.environ.get("PYTEST_CURRENT_TEST"):
            # Never fall back to an in-process task once a Cloud Run Job is configured (R13-H-03).
            return await asyncio.to_thread(self._trigger_cloud_run_job_sync, job, tok)
        if os.environ.get("CLOUD_RUN_EXECUTION", "").strip() and not effective_job_name:
            # Inside a Cloud Run Job execution the store must get its own execution: running it in-process here
            # would recurse through finalize -> _fill_slots and break per-store container isolation (M6 live bug).
            logger.error(
                "Refusing in-process dispatch of job %s (batch=%s) inside Cloud Run execution %s: "
                "neither CLOUD_RUN_JOB_NAME nor CLOUD_RUN_JOB is set",
                job.job_id, job.batch_id, os.environ.get("CLOUD_RUN_EXECUTION", "").strip(),
            )
            return "failed"
        # Local / development deployment without a Cloud Run Job: run the store in this process.
        await self.execute_scheduled_store_job(
            job_id=job.job_id, user_id=job.user_id, batch_id=job.batch_id, dispatch_token=tok
        )
        return "ok"

    async def _rollback_reservation(
        self, batch_id: str, job_id: str, tok: str, *, terminal_job: Optional[AuditJob] = None
    ) -> None:
        """Batch DISPATCHING(tok) -> QUEUED (or the job's terminal state), then release the lease."""
        terminal_state = (
            terminal_job.state.value.upper()
            if terminal_job is not None and terminal_job.state in (TERMINAL_STATES | {JobState.RUNNING})
            else ""
        )

        def _back(b: ScheduledBatchRecord) -> Tuple[bool, None]:
            cur = b.store_tasks.get(job_id)
            if cur is None or cur.dispatch_token != tok or (cur.state or "").upper() != "DISPATCHING":
                return False, None
            new_state = terminal_state or ("QUEUED" if terminal_job is not None else "FAILED")
            b.store_tasks[job_id] = cur.model_copy(
                update={
                    "state": new_state,
                    "dispatch_token": "",
                    "dispatch_uncertain": False,
                    "error_message": cur.error_message
                    or ("" if new_state in ("QUEUED", "DONE") else "Store job record missing at dispatch"),
                }
            )
            return True, None

        await self._batch_cas(batch_id, _back)
        if terminal_job is not None and terminal_job.state == JobState.RUNNING:
            return  # already owned by a live container: it keeps the slot
        await self._release_lease(job_id, only_token=tok)
        if terminal_job is not None and terminal_job.state in TERMINAL_STATES:
            await self.finalize_store_in_batch(batch_id, terminal_job)

    async def _rollback_dispatch(
        self, batch_id: str, user_id: str, job_id: str, tok: str, *, reason: str
    ) -> bool:
        """Fixed 3-step rollback (R2-L-06): AuditJob CAS -> Batch CAS -> Slot CAS. Returns False (and changes
        nothing) when the container already claimed the token."""
        # ① AuditJob: clear the pending token only if no container claimed it meanwhile.
        failed_job: Optional[AuditJob] = None
        job_missing = False
        for _ in range(5):
            cur, gen = await self._job_with_generation(user_id, job_id)
            if cur is None:
                job_missing = True
                break
            if cur.state != JobState.QUEUED or cur.pending_dispatch_token != tok:
                logger.info("Rollback of %s aborted: token %s already claimed (state=%s)", job_id, tok, cur.state.value)
                return False
            ok, saved = await self._job_cas(cur.model_copy(update={"pending_dispatch_token": ""}), gen)
            if ok:
                failed_job = saved
                break
        if failed_job is None and not job_missing:
            # Never touch batch / slot while the job may still carry the token (a container could claim it).
            logger.warning("Rollback of %s postponed: AuditJob CAS kept losing races", job_id)
            return False
        # ② Batch: DISPATCHING(tok) -> QUEUED (or FAILED after MAX_DISPATCH_ATTEMPTS).
        exhausted = {"v": False}

        def _back(b: ScheduledBatchRecord) -> Tuple[bool, None]:
            cur_t = b.store_tasks.get(job_id)
            if cur_t is None or cur_t.dispatch_token != tok or (cur_t.state or "").upper() != "DISPATCHING":
                return False, None
            exhausted["v"] = int(cur_t.dispatch_attempts) >= MAX_DISPATCH_ATTEMPTS
            b.store_tasks[job_id] = cur_t.model_copy(
                update={
                    "state": "FAILED" if exhausted["v"] else "QUEUED",
                    "dispatch_token": "",
                    "dispatch_uncertain": False,
                    "error_message": (f"{reason} ({cur_t.dispatch_attempts} attempt(s))" if exhausted["v"] else cur_t.error_message),
                }
            )
            return True, None

        await self._batch_cas(batch_id, _back)
        # ③ Slot: release the token's lease.
        await self._release_lease(job_id, only_token=tok)
        if exhausted["v"] and failed_job is not None:
            ok, terminal = await self._job_cas(
                failed_job.model_copy(
                    update={
                        "state": JobState.FAILED,
                        "error_message": f"{reason} after {MAX_DISPATCH_ATTEMPTS} attempts",
                        "needs_operator_fix": True,
                    }
                ),
                None,
            )
            if ok and terminal is not None:
                await self._mark_store_file_ledgers_terminal(terminal)
                await self.finalize_store_in_batch(batch_id, terminal)
        return True

    def _trigger_cloud_run_job_sync(self, job: AuditJob, dispatch_token: str = "") -> Any:
        """Calls Cloud Run Admin API v2 `jobs/{job_name}:run` once with container env overrides.

        Returns 'ok' (HTTP 2xx), 'failed' (deterministic 400/401/403/404 or not configured) or 'uncertain'
        (timeout / network error / 429 / 5xx -- the execution may or may not exist; the fencing token and the
        paginated `executions.list` reconciliation make either outcome safe)."""
        job_name = _effective_cloud_run_job_name()
        project = (config.gcp_project or "").strip()
        region = (config.gcp_location or "").strip()
        if not job_name or not project or not region:
            return "failed"

        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid:
            creds.refresh(google.auth.transport.requests.Request())

        url = (
            f"https://run.googleapis.com/v2/projects/{urllib.parse.quote(project, safe='')}"
            f"/locations/{urllib.parse.quote(region, safe='')}"
            f"/jobs/{urllib.parse.quote(job_name, safe='')}:run"
        )
        env = [
            {"name": "CCTV_AUDIT_JOB_ID", "value": job.job_id},
            {"name": "CCTV_AUDIT_USER_ID", "value": job.user_id},
            {"name": "CCTV_AUDIT_BATCH_ID", "value": job.batch_id},
        ]
        tok = dispatch_token or job.pending_dispatch_token
        if tok:
            env.append({"name": "CCTV_DISPATCH_TOKEN", "value": tok})
        body = {"overrides": {"containerOverrides": [{"env": env}]}}
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                if 200 <= resp.status < 300:
                    logger.info(
                        "Triggered Cloud Run Job %s for AuditJob %s (batch=%s, token=%s)",
                        job_name, job.job_id, job.batch_id, tok,
                    )
                    return "ok"
                return "uncertain"
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code in (400, 401, 403, 404):
                logger.error("Cloud Run Job %s :run rejected for job %s (HTTP %s): %s", job_name, job.job_id, exc.code, detail)
                return "failed"
            logger.warning("Cloud Run Job %s :run uncertain for job %s (HTTP %s): %s", job_name, job.job_id, exc.code, detail)
            return "uncertain"
        except Exception as exc:
            logger.warning("Cloud Run Job %s :run uncertain for job %s: %s", job_name, job.job_id, exc)
            return "uncertain"

    def _has_live_execution_sync(self, job_id: str, token: str = "") -> bool:
        """Paginated `executions.list`: True when an unfinished execution carries `CCTV_AUDIT_JOB_ID == job_id`
        (or `CCTV_DISPATCH_TOKEN == token`). Any API error answers True (never roll back on doubt)."""
        job_name = _effective_cloud_run_job_name()
        project = (config.gcp_project or "").strip()
        region = (config.gcp_location or "").strip()
        if not job_name or not project or not region or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        try:
            import google.auth
            import google.auth.transport.requests

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            if not creds.valid:
                creds.refresh(google.auth.transport.requests.Request())
            base = (
                f"https://run.googleapis.com/v2/projects/{urllib.parse.quote(project, safe='')}"
                f"/locations/{urllib.parse.quote(region, safe='')}"
                f"/jobs/{urllib.parse.quote(job_name, safe='')}/executions?pageSize=100"
            )
            page_token = ""
            for _ in range(20):
                url = base + (f"&pageToken={urllib.parse.quote(page_token, safe='')}" if page_token else "")
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {creds.token}"})
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    doc = json.loads(resp.read().decode("utf-8") or "{}")
                for ex in doc.get("executions") or []:
                    if ex.get("completionTime"):
                        continue
                    containers = ((ex.get("template") or {}).get("containers") or [{}])
                    env = {
                        str(e.get("name")): str(e.get("value") or "")
                        for e in ((containers[0] if containers else {}).get("env") or [])
                    }
                    if env.get("CCTV_AUDIT_JOB_ID") == job_id or (token and env.get("CCTV_DISPATCH_TOKEN") == token):
                        return True
                page_token = str(doc.get("nextPageToken") or "")
                if not page_token:
                    return False
            return True
        except Exception as exc:
            logger.warning("executions.list check for %s failed (assuming alive): %s", job_id, exc)
            return True

    async def dispatch_store_job(self, job: AuditJob) -> None:
        """Back-compat entry: dispatches an already token-stamped store `AuditJob` (see `_fill_slots`)."""
        await self._invoke_dispatcher(job, job.pending_dispatch_token)

    @staticmethod
    def _container_identity() -> Tuple[str, int]:
        my_exec = os.environ.get("CLOUD_RUN_EXECUTION", "").strip()
        try:
            my_attempt = int(os.environ.get("CLOUD_RUN_TASK_ATTEMPT", "0") or 0)
        except ValueError:
            my_attempt = 0
        return my_exec, my_attempt

    @staticmethod
    def _max_infra_retries() -> int:
        raw = os.environ.get("CCTV_JOB_MAX_RETRIES", "").strip()
        if raw:
            try:
                return max(0, min(3, int(raw)))
            except ValueError:
                pass
        return int(getattr(config, "worker_job_max_retries", 1))

    async def _claim_store_job(
        self, job_id: str, user_id: str, my_tok: str, my_exec: str, my_attempt: int, batch_id: str
    ) -> Tuple[Optional[AuditJob], str]:
        """Container-entry CAS claim (R13-H-04). Returns `(job, verdict)`; verdict 'claimed' | 'legacy' | 'exit'."""
        for _ in range(5):
            job, gen = await self._job_with_generation(user_id, job_id)
            if job is None:
                return None, "exit"
            if job.state in TERMINAL_STATES:
                logger.info("Store job %s already terminal (%s); exiting 0", job_id, job.state.value)
                return job, "exit"
            tok = my_tok
            if not tok and not job.pending_dispatch_token and not job.active_dispatch_token:
                return job, "legacy"  # v1 job record without fencing tokens
            if not tok and not my_exec:
                # In-process / local invocation (no Cloud Run identity): adopt the record's token.
                tok = job.pending_dispatch_token or job.active_dispatch_token
            if not tok or tok not in (job.pending_dispatch_token, job.active_dispatch_token):
                logger.warning("Store job %s: dispatch token %r is stale; exiting 0", job_id, tok)
                return job, "exit"
            now = time.time()
            first_claim = job.state == JobState.QUEUED and job.pending_dispatch_token == tok
            same_exec_retry = bool(my_exec) and job.active_execution == my_exec and my_attempt > job.active_task_attempt
            dead_owner = (
                job.state == JobState.RUNNING
                and job.active_dispatch_token == tok
                and (now - job.heartbeat_at) >= RUNNING_DEAD_HEARTBEAT_SEC
            )
            in_process_same = job.state == JobState.RUNNING and job.active_dispatch_token == tok and not my_exec and not job.active_execution
            if not (first_claim or same_exec_retry or dead_owner or in_process_same):
                if job.state == JobState.RUNNING and job.active_execution != my_exec and (now - job.heartbeat_at) < RUNNING_DEAD_HEARTBEAT_SEC:
                    logger.warning("Store job %s is owned by live execution %s; exiting 0", job_id, job.active_execution)
                else:
                    logger.warning("Store job %s cannot be claimed (state=%s); exiting 0", job_id, job.state.value)
                return job, "exit"
            claimed = job.model_copy(
                update={
                    "state": JobState.RUNNING,
                    "active_dispatch_token": tok,
                    "pending_dispatch_token": "",
                    "active_execution": my_exec,
                    "active_task_attempt": my_attempt,
                    "execution_backend": "cloud_run_job",
                    "batch_id": batch_id or job.batch_id,
                }
            )
            ok, saved = await self._job_cas(claimed, gen, touch_heartbeat=True)
            if ok and saved is not None:
                eff_batch = saved.batch_id
                if eff_batch:
                    await self._mark_lease_running(job_id, tok)

                    def _run_state(b: ScheduledBatchRecord) -> Tuple[bool, None]:
                        cur_t = b.store_tasks.get(job_id)
                        if cur_t is None or (cur_t.state or "").upper() not in ("QUEUED", "DISPATCHING"):
                            return False, None
                        b.store_tasks[job_id] = cur_t.model_copy(
                            update={"state": "RUNNING", "dispatch_uncertain": False, "dispatch_token": tok}
                        )
                        return True, None

                    await self._batch_cas(eff_batch, _run_state)
                return saved, "claimed"
        return None, "exit"

    async def _prepare_job_for_next_attempt_cas(self, job_id: str, user_id: str, my_exec: str, my_attempt: int) -> Optional[AuditJob]:
        """Leaves the job RUNNING (owned by this execution) so attempt `my_attempt + 1` takes it over at once."""
        for _ in range(5):
            cur, gen = await self._job_with_generation(user_id, job_id)
            if cur is None:
                return None
            ok, saved = await self._job_cas(
                cur.model_copy(
                    update={
                        "state": JobState.RUNNING,
                        "completed_at": 0.0,
                        "active_execution": my_exec or cur.active_execution,
                        "active_task_attempt": my_attempt,
                    }
                ),
                gen,
            )
            if ok:
                return saved
        return await self.service.jobs.get(user_id, job_id)

    async def execute_scheduled_store_job(
        self, *, job_id: str, user_id: str, batch_id: str = "", dispatch_token: Optional[str] = None
    ) -> Optional[AuditJob]:
        """Container entry point: fencing-token CAS claim, then one store's scheduled `AuditJob` to completion,
        3-state file ledgers and the CAS batch fan-in / slot backfill.

        Failure contract (design §2.2.2 row 8 / §5.3.2): any exception persists a terminal `FAILED` job
        (`needs_operator_fix` for configuration errors), releases the store's non-checkpointed file-ledger locks
        and finalizes the batch exactly once in `finally:`. The only exception is a transient failure inside a
        Cloud Run execution with an infra retry left (`CLOUD_RUN_TASK_ATTEMPT < CCTV_JOB_MAX_RETRIES`): job and
        ledgers stay as they are (RUNNING, owned by this execution) so the next task attempt takes over at once,
        and the non-terminal job is returned so the runner exits non-zero.
        """
        my_tok = (dispatch_token if dispatch_token is not None else os.environ.get("CCTV_DISPATCH_TOKEN", "")).strip()
        my_exec, my_attempt = self._container_identity()
        self.last_store_job_fenced_exit = False
        job, verdict = await self._claim_store_job(job_id, user_id, my_tok, my_exec, my_attempt, batch_id)
        if job is None:
            logger.error("Scheduled store job %s (user=%s) not found in JobStore", job_id, user_id)
            return None
        if verdict == "exit":
            self.last_store_job_fenced_exit = True
            return job

        effective_batch_id = batch_id or job.batch_id
        max_infra_retries = self._max_infra_retries()
        finished_job: Optional[AuditJob] = None
        should_finalize_batch = True
        try:
            sop_src = config.effective_sop_source(job.folder_id)
            prompt_cfg = await self.service.prompt_manager.load_active_config(sop_src)
            # M4: overlay the store's `Tab5_Country_Overrides` profile (folder ancestry persisted at discovery).
            applier = getattr(self.service, "_apply_country_profile", None)
            if applier is not None and asyncio.iscoroutinefunction(applier):
                overlaid = await applier(job, prompt_cfg, sop_src)
                if isinstance(overlaid, type(prompt_cfg)):
                    prompt_cfg = overlaid
            latest = await self.service.jobs.get(user_id, job_id) or job
            running_job = latest.model_copy(
                update={
                    "state": JobState.RUNNING,
                    "active_model_version": prompt_cfg.active_model_version,
                    "active_prompt_version": prompt_cfg.active_prompt_version,
                    "prompt_source": getattr(prompt_cfg, "prompt_source", "") or "",
                    "batch_id": effective_batch_id,
                    "execution_backend": "cloud_run_job",
                    "country_code": str(getattr(prompt_cfg, "country_code", "") or ""),
                    "matched_country_folder": str(getattr(prompt_cfg, "matched_country_folder", "") or ""),
                    "country_exempt_items": list(getattr(prompt_cfg, "country_exempt_items", None) or []),
                    "country_match_note": str(getattr(prompt_cfg, "country_match_note", "") or ""),
                }
            )
            running_job = await self.service.jobs.save(running_job)

            # R3-L-01: real `_run_detached_audit(running_job, prompt_cfg)` signature; re-read the terminal state.
            await self.service._run_detached_audit(running_job, prompt_cfg)
            finished_job = await self.service.jobs.get(user_id, job_id)
            if (
                finished_job is not None
                and finished_job.state == JobState.FAILED
                and not finished_job.needs_operator_fix
                and my_exec
                and my_attempt < max_infra_retries
            ):
                should_finalize_batch = False
                logger.warning(
                    "Scheduled store job %s finished FAILED in execution %s attempt %d/%d; delegating to Cloud Run retry",
                    job_id, my_exec, my_attempt, max_infra_retries,
                )
                return await self._prepare_job_for_next_attempt_cas(job_id, user_id, my_exec, my_attempt)
        except Exception as exc:
            is_cfg_err = (
                isinstance(exc, (MasterSheetConfigError, WorkspaceConfigError))
                or bool(getattr(exc, "is_config_error", False))
            )
            latest = await self.service.jobs.get(user_id, job_id) or job
            if not is_cfg_err and my_exec and my_attempt < max_infra_retries:
                should_finalize_batch = False
                logger.warning(
                    "Scheduled store job %s hit a transient failure in Cloud Run execution %s attempt %d/%d (%s); "
                    "leaving it for the next task attempt",
                    job_id, my_exec, my_attempt, max_infra_retries, exc,
                )
                if latest.state != JobState.RUNNING:
                    return await self._prepare_job_for_next_attempt_cas(job_id, user_id, my_exec, my_attempt)
                return latest
            logger.error(
                "Scheduled store job %s failed (config_error=%s): %s", job_id, is_cfg_err, exc
            )
            finished_job = latest.model_copy(
                update={
                    "state": JobState.FAILED,
                    "completed_at": time.time(),
                    "error_message": str(exc)[:500],
                    "needs_operator_fix": is_cfg_err,
                    "batch_id": effective_batch_id,
                }
            )
            try:
                finished_job = await self.service.jobs.save(finished_job)
            except Exception as save_exc:
                logger.error("Could not persist FAILED state for job %s: %s", job_id, save_exc)
        finally:
            if should_finalize_batch and finished_job is not None:
                try:
                    await self._mark_store_file_ledgers_terminal(finished_job)
                except Exception as ledger_exc:
                    logger.error("File-ledger update failed for job %s: %s", job_id, ledger_exc)
                if effective_batch_id and finished_job.state in TERMINAL_STATES:
                    try:
                        await self.finalize_store_in_batch(effective_batch_id, finished_job)
                    except Exception as fin_exc:
                        logger.error(
                            "Batch finalization failed for job %s (batch %s): %s",
                            job_id, effective_batch_id, fin_exc,
                        )
        return finished_job

    async def _mark_store_file_ledgers_terminal(self, finished_job: AuditJob) -> None:
        """Per-file 3-state ledgers from the job outcome: checkpointed (or DONE) videos -> COMPLETED,
        every other dispatched video's lock -> FAILED."""
        videos = (
            finished_job.preflight_report.videos
            if finished_job.preflight_report and finished_job.preflight_report.videos
            else []
        )
        completed_file_ids = {
            ckpt.file_id for ckpt in (finished_job.completed_segments or {}).values()
        }
        for v_item in videos:
            v_ok = (
                finished_job.state == JobState.DONE
                or v_item.file_id in completed_file_ids
            )
            await self.mark_file_ledger_terminal(
                v_item.file_id,
                job_id=finished_job.job_id,
                succeeded=v_ok,
                error_message=finished_job.error_message or "",
            )

    @staticmethod
    def _split_counts(finished_job: AuditJob) -> Tuple[int, int, int]:
        """(formal violations, unverified, formal red-line) via the shared `AuditJob.resolved_split_counts()`:
        `counts_split_v2` counters are trusted as stored (even 0); legacy jobs are recomputed per file with
        the production dedup so UNVERIFIED rows are never counted as formal / red-line violations."""
        resolver = getattr(finished_job, "resolved_split_counts", None)
        if callable(resolver):
            formal, unverified, red = resolver()
            return int(formal), int(unverified), int(red)
        return (
            int(getattr(finished_job, "violations_found", 0) or 0),
            int(getattr(finished_job, "unverified_count", 0) or 0),
            int(getattr(finished_job, "red_line_count", 0) or 0),
        )

    @classmethod
    def _red_line_and_unverified_counts(cls, finished_job: AuditJob) -> Tuple[int, int]:
        """(red_line_count, unverified_count) for a store task (see `_split_counts`)."""
        _formal, unverified, red = cls._split_counts(finished_job)
        return red, unverified

    async def write_batch_progress_status_if_current(
        self, batch_id: str, row_index: int, status_text: str, *, my_progress_seq: int
    ) -> bool:
        """Writes an intermediate (`🔄 Running ...`) Tab2 status only if it is still current (design §2.5.2).

        Re-reads `batches/{batch_id}.json` first and skips the write when the batch already sent its
        summary / wrote its terminal status, or another container advanced `progress_seq` past
        `my_progress_seq` -- a slow container can never overwrite a newer or final status."""
        raw, _ = await asyncio.to_thread(
            self.state_store.read_text_with_generation, self.state_store.batch_key(batch_id)
        )
        if raw is not None:
            try:
                latest = ScheduledBatchRecord.model_validate_json(raw)
            except Exception:
                latest = None
            if latest is not None and (
                latest.notification_sent
                or latest.status_written
                or latest.progress_seq > int(my_progress_seq)
            ):
                logger.info(
                    "Skipping stale Tab2 progress write for batch %s (notification_sent=%s, status_written=%s, "
                    "progress_seq=%d > %d?)",
                    batch_id, latest.notification_sent, latest.status_written, latest.progress_seq, my_progress_seq,
                )
                return False
        await self.service.prompt_manager.update_scheduled_rule_status(row_index, status_text)
        return True

    async def _persist_batch_final_status(self, batch_id: str, status_text: str, written: bool) -> None:
        """CAS-stores the canonical terminal Tab2 text (and whether the Sheet write succeeded)."""
        b_key = self.state_store.batch_key(batch_id)
        for attempt in range(BATCH_CAS_MAX_ATTEMPTS):
            raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, b_key)
            if raw is None:
                return
            batch = ScheduledBatchRecord.model_validate_json(raw)
            batch.final_status_text = status_text
            batch.status_written = bool(written or batch.status_written)
            batch.updated_at = time.time()
            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    b_key,
                    batch.model_dump_json(indent=2),
                    if_generation_match=gen,
                )
                return
            except PreconditionFailedError:
                await asyncio.sleep(compute_full_jitter_backoff_sec(attempt))
        logger.error("Could not persist final Tab2 status for batch %s after %d CAS attempts", batch_id, BATCH_CAS_MAX_ATTEMPTS)

    async def finalize_store_in_batch(self, batch_id: str, finished_job: AuditJob) -> bool:
        """CAS-updates `batches/{batch_id}.json` with `finished_job`'s outcome and, if this is the
        last store to reach a terminal state, atomically claims `notification_sent = True` and sends
        the single consolidated multi-store Google Chat summary card + Tab 2 status write-back.

        Up to `BATCH_CAS_MAX_ATTEMPTS` (20) optimistic attempts with AWS Full Jitter between them
        (`compute_full_jitter_backoff_sec`, <= 31.15s total sleep); the loop body only reads / writes
        the batch object. Exhaustion logs an error for the reconciler instead of failing silently.
        """
        b_key = self.state_store.batch_key(batch_id)
        claimed_for_notification = False
        final_batch: Optional[ScheduledBatchRecord] = None
        formal_cnt, unverified_cnt, red_line_cnt = self._split_counts(finished_job)
        all_terminal = False

        # Step 1 (M5 §5.3.3): CAS the store's terminal outcome into the batch (index NOT deleted here).
        for attempt in range(BATCH_CAS_MAX_ATTEMPTS):
            raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, b_key)
            if raw is None:
                if finished_job.state in TERMINAL_STATES:
                    await self._release_lease(finished_job.job_id)
                return False
            batch = ScheduledBatchRecord.model_validate_json(raw)
            task_entry = batch.store_tasks.get(finished_job.job_id)
            if task_entry is not None:
                cost_usd = round(
                    sum(
                        r.estimated_cost_usd
                        for c in (finished_job.completed_segments or {}).values()
                        for r in c.ledger_rows
                    ),
                    4,
                )
                resolved_err = (
                    finished_job.error_message
                    or (
                        finished_job.preflight_report.message_to_user[:300]
                        if finished_job.preflight_report is not None
                        and not finished_job.preflight_report.passed
                        else ""
                    )
                    or task_entry.error_message
                    or ""
                )
                task_entry = task_entry.model_copy(
                    update={
                        "state": finished_job.state.value.upper(),
                        "violations_found": formal_cnt,
                        "total_tokens": finished_job.total_tokens_used,
                        "cost_usd": cost_usd,
                        "report_sheet_url": finished_job.report_sheet_url or "",
                        "error_message": resolved_err[:300],
                        "red_line_count": red_line_cnt,
                        "unverified_count": unverified_cnt,
                        "country_code": str(getattr(finished_job, "country_code", "") or ""),
                        "matched_country_folder": str(
                            getattr(finished_job, "matched_country_folder", "") or ""
                        ),
                        "dispatch_uncertain": False,
                    }
                )
                batch.store_tasks[finished_job.job_id] = task_entry
                batch.progress_seq = int(batch.progress_seq) + 1

            all_terminal = all(
                t.state.upper() in ("DONE", "FAILED", "REJECTED")
                for t in batch.store_tasks.values()
            )
            should_claim_notify = all_terminal and not batch.notification_sent
            if should_claim_notify:
                batch.notification_sent = True
                # Persisted together with the claim (R2-L-04): a crash before the Tab2 write still leaves the
                # canonical terminal text for `drain_queued_batches` / the 15m self-heal to apply.
                batch.final_status_text = self._build_batch_final_status_text(batch)
            batch.updated_at = time.time()

            try:
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    b_key,
                    batch.model_dump_json(indent=2),
                    if_generation_match=gen,
                )
                claimed_for_notification = should_claim_notify
                final_batch = batch
                break
            except PreconditionFailedError:
                await asyncio.sleep(compute_full_jitter_backoff_sec(attempt))
        else:
            logger.error(
                "finalize_store_in_batch exhausted %d CAS attempts for batch %s (job %s); "
                "leaving reconciliation to the next scheduled tick",
                BATCH_CAS_MAX_ATTEMPTS, batch_id, finished_job.job_id,
            )
            return False

        # Step 2: release this store's global slot lease (independent CAS, after the batch CAS).
        if finished_job.state in TERMINAL_STATES:
            try:
                await self._release_lease(finished_job.job_id)
            except Exception as exc:
                logger.error("Lease release failed for job %s: %s", finished_job.job_id, exc)
        # Step 3: fair cross-rule backfill of the freed capacity (outside every CAS loop).
        try:
            await self._fill_slots()
        except Exception as exc:
            logger.error("Backfill after store %s failed: %s", finished_job.job_id, exc)

        if not claimed_for_notification or final_batch is None:
            if final_batch is not None and not all_terminal:
                await self._write_queue_progress_status(batch_id, final_batch.progress_seq)
            return False

        summaries = [
            t.model_dump()
            for t in sorted(
                final_batch.store_tasks.values(),
                key=lambda x: (x.folder_name, x.job_id),
            )
        ]
        notify_ok = True
        try:
            sent = await self.service.reporter.send_batch_summary_notification(
                batch_id=final_batch.batch_id,
                rule_id=final_batch.rule_id,
                rule_name=final_batch.rule_name,
                supervisor_email=final_batch.supervisor_email,
                root_folder_url=final_batch.root_folder_url,
                store_summaries=summaries,
            )
            if sent is False and await self._chat_notification_active():
                notify_ok = False
        except Exception as exc:
            notify_ok = False
            logger.warning("Batch summary notification failed for %s: %s", final_batch.batch_id, exc)
        if not notify_ok:
            # Real delivery failure: give the claim back so the next reconcile re-sends the card.
            await self._revert_notification_claim(final_batch.batch_id)

        status_msg = final_batch.final_status_text or self._build_batch_final_status_text(final_batch)
        status_ok = False
        try:
            await self.service.prompt_manager.update_scheduled_rule_status(
                final_batch.row_index, status_msg
            )
            status_ok = True
        except Exception as exc:
            logger.warning(
                "Tab2 final status write failed for batch %s (the 15m tick will self-heal it): %s",
                final_batch.batch_id, exc,
            )
        await self._persist_batch_final_status(final_batch.batch_id, status_msg, status_ok)
        # Step 4 (R2-L-04): drop the active-batch index only once the summary card (delivered, or Chat disabled)
        # AND the Tab2 terminal status are both confirmed; otherwise `drain_queued_batches` finishes it later.
        if notify_ok and status_ok:
            await self._delete_active_batch_index(final_batch.batch_id)
        return True

    @staticmethod
    def _build_batch_final_status_text(batch: ScheduledBatchRecord) -> str:
        """Canonical terminal Tab2 Col I text for a fully terminal batch."""
        summaries = [
            t.model_dump() for t in sorted(batch.store_tasks.values(), key=lambda x: (x.folder_name, x.job_id))
        ]
        total_stores = len(summaries)
        ok_stores = sum(1 for s in summaries if s["state"] == "DONE")
        total_videos = sum(int(s["video_count"]) for s in summaries)
        total_viol = sum(int(s["violations_found"]) for s in summaries)
        total_tok = sum(int(s["total_tokens"]) for s in summaries)
        skipped_low_res_cnt = sum(
            len(s.get("skipped_low_res_videos") or []) for s in summaries if s["state"] == "DONE"
        )
        failed_notes = [
            f"[{s['folder_name']}] {(s.get('error_message') or 'Preflight/execution failed').replace(chr(10), ' ')[:140]}"
            for s in summaries
            if s["state"] != "DONE"
        ]
        prefix_icon = "✅" if ok_stores == total_stores else "⚠️"
        status_msg = (
            f"{prefix_icon} Completed ({batch.local_date} Batch {batch.batch_id}) | "
            f"Stores: {ok_stores}/{total_stores} ({total_videos} videos) | "
            f"Violations: {total_viol} | Tokens: {total_tok:,}"
        )
        if skipped_low_res_cnt > 0:
            status_msg += f" (auto-skipped {skipped_low_res_cnt} <720P low-res video(s))"
        if failed_notes:
            status_msg += f"; Failed: {'; '.join(failed_notes)}"
        return status_msg

    async def _chat_notification_active(self) -> bool:
        """True only when Google Chat batch notifications are enabled AND a webhook is configured
        (a disabled / unconfigured channel counts as 'delivered')."""
        reporter = getattr(self.service, "reporter", None)
        is_enabled = getattr(reporter, "_is_notification_enabled", None)
        try:
            enabled = bool(is_enabled()) if callable(is_enabled) else bool(config.enable_google_chat_notification)
            if not enabled:
                return False
            resolver = getattr(reporter, "_resolve_webhook_url_sync", None)
            if callable(resolver):
                return bool(await asyncio.to_thread(resolver))
            return bool(config.google_chat_webhook_url)
        except Exception:  # pragma: no cover - defensive
            return bool(config.enable_google_chat_notification)

    async def _revert_notification_claim(self, batch_id: str) -> None:
        def _revert(b: ScheduledBatchRecord) -> Tuple[bool, None]:
            if not b.notification_sent:
                return False, None
            b.notification_sent = False
            return True, None

        await self._batch_cas(batch_id, _revert)

    async def _write_queue_progress_status(self, batch_id: str, my_progress_seq: int) -> None:
        """Live Tab2 Col I progress (`Done X/N | Running K | Queued Q`) for queue-limited batches."""
        try:
            rec = await self._read_batch(batch_id)
            if rec is None or rec.notification_sent or rec.status_written:
                return
            counts = self._batch_counts(rec)
            eff = max(1, int(rec.effective_concurrent_stores or 1))
            if counts["total"] <= eff and counts["queued"] == 0:
                return  # never queue-limited: keep the original single running status
            msg = (
                f"🔄 Running (Batch {rec.batch_id}, triggered {rec.local_date}): "
                f"Done {counts['terminal']}/{counts['total']} stores | Running: {counts['in_flight']} | "
                f"Queued: {counts['queued']} (max {eff} concurrent"
                + (f" {rec.concurrency_clamped_note}" if rec.concurrency_clamped_note else "")
                + ")"
            )
            await self.write_batch_progress_status_if_current(
                batch_id, rec.row_index, msg, my_progress_seq=my_progress_seq
            )
        except Exception as exc:
            logger.warning("Tab2 queue progress write failed for batch %s: %s", batch_id, exc)

    async def drain_queued_batches(self, *, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """15m reconciler (design §5.3.3 / R3-L-02), run first in every tick.

        1. Dead-lease cleanup -- a lease is removed ONLY when (a) its AuditJob is terminal, (b) the job is RUNNING
           with a heartbeat older than 600s and no live Cloud Run execution, (c) it is DISPATCHING for over 300s
           with no live execution (3-step rollback AuditJob -> Batch -> Slot), or (d) its job is in no active
           batch's RUNNING/DISPATCHING set. A healthy-heartbeat RUNNING store is never evicted by lease age.
        2. Batches whose stores finished without a finalize (crashed container) are finalized; fully terminal
           batches still indexed get their summary / Tab2 terminal status completed and the index deleted.
        3. Fair backfill of every free slot.
        """
        now = time.time() if now_ts is None else float(now_ts)
        report: Dict[str, Any] = {"released": [], "rolled_back": [], "finalized": [], "closed": [], "dispatched": 0}
        batches = await self._list_active_batches()
        by_id = {b.batch_id: b for b in batches}
        in_flight_ids = {
            t.job_id
            for b in batches
            for t in b.store_tasks.values()
            if (t.state or "").upper() in IN_FLIGHT_TASK_STATES
        }
        pool, _ = await self._read_lease_pool()
        for job_id, lease in list(pool.slots.items()):
            try:
                job = await self.service.jobs.get(lease.user_id, job_id) if lease.user_id else None
                age = now - float(lease.leased_at or 0.0)
                if job is not None and job.state in TERMINAL_STATES:
                    if lease.batch_id:
                        await self.finalize_store_in_batch(lease.batch_id, job)
                    await self._release_lease(job_id)
                    report["released"].append(job_id)
                    continue
                if job is not None and job.state == JobState.RUNNING:
                    if (now - job.heartbeat_at) > RUNNING_DEAD_HEARTBEAT_SEC and not await asyncio.to_thread(
                        self._has_live_execution_sync, job_id, job.active_dispatch_token
                    ):
                        failed = await self._fail_dead_running_job(job)
                        if failed is not None and lease.batch_id:
                            await self.finalize_store_in_batch(lease.batch_id, failed)
                        await self._release_lease(job_id)
                        report["released"].append(job_id)
                    continue
                if (lease.state or "").upper() == "DISPATCHING" and age > DISPATCH_UNCERTAIN_TIMEOUT_SEC:
                    if not await asyncio.to_thread(self._has_live_execution_sync, job_id, lease.dispatch_token):
                        if lease.batch_id:
                            # False = a container claimed the token meanwhile (or the job CAS kept losing):
                            # the lease then belongs to a live store and must be kept.
                            if await self._rollback_dispatch(
                                lease.batch_id, lease.user_id, job_id, lease.dispatch_token,
                                reason="Cloud Run execution never claimed the dispatch token",
                            ):
                                report["rolled_back"].append(job_id)
                        elif job is None or job.state != JobState.RUNNING:
                            await self._release_lease(job_id, only_token=lease.dispatch_token)
                            report["released"].append(job_id)
                    continue
                if job_id not in in_flight_ids and age > ORPHAN_LEASE_GRACE_SEC and (
                    job is None or job.state != JobState.RUNNING
                ):
                    await self._release_lease(job_id, only_token=lease.dispatch_token)
                    report["released"].append(job_id)
            except Exception as exc:
                logger.error("Lease reconciliation failed for %s: %s", job_id, exc)

        for batch in await self._list_active_batches():
            try:
                for t in list(batch.store_tasks.values()):
                    if (t.state or "").upper() not in IN_FLIGHT_TASK_STATES:
                        continue
                    job = await self.service.jobs.get(t.user_id, t.job_id)
                    if job is not None and job.state in TERMINAL_STATES:
                        await self.finalize_store_in_batch(batch.batch_id, job)
                        report["finalized"].append(t.job_id)
                rec = await self._read_batch(batch.batch_id)
                if rec is None:
                    await self._delete_active_batch_index(batch.batch_id)
                    continue
                counts = self._batch_counts(rec)
                if counts["total"] and counts["terminal"] == counts["total"]:
                    if await self._close_terminal_batch(rec):
                        report["closed"].append(rec.batch_id)
            except Exception as exc:
                logger.error("Active batch reconciliation failed for %s: %s", batch.batch_id, exc)
        _ = by_id
        report["dispatched"] = await self._fill_slots()
        return report

    async def _fail_dead_running_job(self, job: AuditJob) -> Optional[AuditJob]:
        for _ in range(5):
            cur, gen = await self._job_with_generation(job.user_id, job.job_id)
            if cur is None or cur.state != JobState.RUNNING:
                return cur if cur is not None and cur.state in TERMINAL_STATES else None
            ok, saved = await self._job_cas(
                cur.model_copy(
                    update={
                        "state": JobState.FAILED,
                        "error_message": f"Worker heartbeat lost for over {int(RUNNING_DEAD_HEARTBEAT_SEC)}s (container crashed)",
                    }
                ),
                gen,
            )
            if ok and saved is not None:
                try:
                    await self._mark_store_file_ledgers_terminal(saved)
                except Exception as exc:
                    logger.warning("Ledger release for dead job %s failed: %s", job.job_id, exc)
                return saved
        return None

    async def _close_terminal_batch(self, rec: ScheduledBatchRecord) -> bool:
        """Idempotent close of a fully terminal batch still in the active index (crash between steps 1 and 4)."""
        if not rec.notification_sent:
            any_task = next(iter(rec.store_tasks.values()), None)
            if any_task is None:
                await self._delete_active_batch_index(rec.batch_id)
                return True
            job = await self.service.jobs.get(any_task.user_id, any_task.job_id)
            if job is None or job.state not in TERMINAL_STATES:
                job = AuditJob(
                    job_id=any_task.job_id,
                    user_id=any_task.user_id,
                    folder_id=any_task.folder_id,
                    state=JobState.FAILED if (any_task.state or "").upper() != "DONE" else JobState.DONE,
                    error_message=any_task.error_message or None,
                )
            return await self.finalize_store_in_batch(rec.batch_id, job)
        if not rec.status_written:
            text = rec.final_status_text or self._build_batch_final_status_text(rec)
            try:
                await self.service.prompt_manager.update_scheduled_rule_status(rec.row_index, text)
            except Exception as exc:
                logger.warning("Tab2 terminal status re-write for batch %s failed: %s", rec.batch_id, exc)
                return False
            await self._persist_batch_final_status(rec.batch_id, text, True)
        await self._delete_active_batch_index(rec.batch_id)
        return True

    async def self_heal_batch_final_statuses(
        self, rules: Sequence[ScheduledAuditRule], *, now_ts: Optional[float] = None
    ) -> List[str]:
        """15m tick self-heal (design §2.5.2): re-applies `final_status_text` to Tab2 for batches completed
        within the last 24h whose terminal write failed or whose row still shows a stale `🔄` / `⏳`
        progress text (e.g. overwritten by a slower container). Returns the healed batch IDs."""
        now = time.time() if now_ts is None else float(now_ts)
        rows = {int(r.row_index): r for r in rules}
        healed: List[str] = []
        try:
            batches = await asyncio.to_thread(self.state_store.list_batches, limit=50)
        except Exception as exc:
            logger.debug("Batch final-status self-heal skipped (cannot list batches): %s", exc)
            return healed
        # M2-H-01: `list_batches` is newest-first, so only the NEWEST batch per (row, rule) may ever be
        # evaluated -- an older (<24h) completed batch must never overwrite a newer running/completed one.
        seen_rule_rows: set[Tuple[int, str]] = set()
        for rec in batches:
            rule = rows.get(int(rec.row_index))
            if rule is None or (rec.rule_id and rule.rule_id != rec.rule_id):
                continue
            rule_key = (int(rec.row_index), str(rule.rule_id or ""))
            if rule_key in seen_rule_rows:
                continue
            seen_rule_rows.add(rule_key)
            if not (rec.notification_sent and rec.final_status_text):
                continue
            if now - float(rec.updated_at or rec.created_at or 0.0) > BATCH_STATUS_SELF_HEAL_WINDOW_SEC:
                continue
            current = (rule.last_run_status or "").strip()
            if rec.status_written and not current.startswith(("🔄", "⏳")):
                continue
            if current.startswith(("🔄", "⏳")):
                m = re.search(r"Batch\s+([A-Za-z0-9_-]+)", current)
                if m and m.group(1) != rec.batch_id:
                    continue
            if current == rec.final_status_text:
                continue
            try:
                await self.service.prompt_manager.update_scheduled_rule_status(rec.row_index, rec.final_status_text)
            except Exception as exc:
                logger.warning("Self-heal of Tab2 row %s (batch %s) failed: %s", rec.row_index, rec.batch_id, exc)
                continue
            if not rec.status_written:
                await self._persist_batch_final_status(rec.batch_id, rec.final_status_text, True)
            healed.append(rec.batch_id)
        return healed

    def try_acquire_eval_lock(self, eval_id: str, eval_task_id: str, now_ts: float) -> bool:
        """Atomically acquires `schedules/eval_locks/{safe_eval_id}.json` (`if_generation_match=0`).

        If an older lock exists whose `state` is terminal (`DONE` / `FAILED`) or stale (`> 24h`),
        CAS-updates it (`if_generation_match=existing_gen`) to claim the new run.
        """
        key = self.state_store.eval_lock_key(eval_id)
        payload = json.dumps(
            {
                "eval_id": eval_id,
                "eval_task_id": eval_task_id,
                "state": "RUNNING",
                "acquired_at": now_ts,
                "updated_at": now_ts,
            },
            ensure_ascii=False,
        )
        try:
            self.state_store.write_text_cas(key, payload, if_generation_match=0)
            return True
        except PreconditionFailedError:
            raw_existing, existing_gen = self.state_store.read_text_with_generation(key)
            if raw_existing and existing_gen > 0:
                try:
                    existing_doc = json.loads(raw_existing)
                except Exception:
                    existing_doc = {}
                prev_state = str(existing_doc.get("state") or "").upper()
                prev_ts = float(existing_doc.get("updated_at") or existing_doc.get("acquired_at") or 0.0)
                if prev_state in ("DONE", "FAILED", "IDLE") or (now_ts - prev_ts) >= 86400.0:
                    try:
                        self.state_store.write_text_cas(
                            key, payload, if_generation_match=existing_gen
                        )
                        return True
                    except PreconditionFailedError:
                        return False
            return False

    def finish_eval_lock(self, eval_id: str, eval_task_id: str, state: str) -> None:
        """Marks `schedules/eval_locks/{safe_eval_id}.json` as `DONE` or `FAILED` so future `START_EVAL` runs can acquire it."""
        key = self.state_store.eval_lock_key(eval_id)
        for _ in range(3):
            raw_existing, existing_gen = self.state_store.read_text_with_generation(key)
            if raw_existing is None or existing_gen <= 0:
                return
            try:
                doc = json.loads(raw_existing)
            except Exception:
                doc = {"eval_id": eval_id}
            if doc.get("eval_task_id") and doc.get("eval_task_id") != eval_task_id:
                return
            doc["state"] = state
            doc["updated_at"] = time.time()
            try:
                self.state_store.write_text_cas(
                    key, json.dumps(doc, ensure_ascii=False), if_generation_match=existing_gen
                )
                return
            except PreconditionFailedError:
                time.sleep(0.05)

    async def _preflight_scheduled_eval_rule(self, rule: ScheduledEvalRule) -> Tuple[bool, str, str]:
        """Runs a fast 0-Token preflight check on a `Tab3_黄金集评测工作台` row before dispatching a Cloud Run Job.

        Returns `(passed, error_message, effective_results_folder_id)`.
        """
        effective_results_folder_id = (
            str(rule.results_folder_id or "").strip()
            or os.environ.get("EVAL_RESULTS_FOLDER_ID", "").strip()
        )
        if not effective_results_folder_id:
            return (
                False,
                "❌ Eval Preflight Failed: Results_Folder_URL is not configured (and EVAL_RESULTS_FOLDER_ID is empty); cannot save 5-Tab Eval Report Sheet (0 Tokens used)",
                "",
            )

        # 1. Verify Prompt_Tab_Name exists and is parseable + Model_Version is valid
        load_tab_fn = getattr(self.service.prompt_manager, "load_config_for_tab", None)
        if callable(load_tab_fn):
            try:
                await load_tab_fn(
                    prompt_tab_name=rule.prompt_tab_name,
                    model_version=rule.model_version,
                )
            except Exception as exc:
                return (
                    False,
                    f"❌ Eval Preflight Failed: SOP tab '{rule.prompt_tab_name}' or model '{rule.model_version}' validation failed ({str(exc)[:180]}) (0 Tokens used)",
                    effective_results_folder_id,
                )

        # 2. If Drive service factory is configured or running in production, verify Golden_Videos_Folder_URL & Results_Folder_URL
        if self._drive_service_factory is not None:
            try:
                drive_svc = await asyncio.to_thread(
                    self._get_drive_service, rule.supervisor_email
                )
            except Exception as exc:
                return (
                    False,
                    f"❌ Eval Preflight Failed: Could not initialize Google Drive client: {str(exc)[:160]} (0 Tokens used)",
                    effective_results_folder_id,
                )
            if rule.golden_videos_folder_id:
                try:
                    await asyncio.to_thread(
                        lambda: drive_svc.files()
                        .get(
                            fileId=rule.golden_videos_folder_id,
                            fields="id,name,mimeType",
                            supportsAllDrives=True,
                        )
                        .execute()
                    )
                except Exception as exc:
                    return (
                        False,
                        f"❌ Eval Preflight Failed: Cannot access Golden Videos Folder ({rule.golden_videos_folder_id}): {str(exc)[:160]} (0 Tokens used)",
                        effective_results_folder_id,
                    )
            try:
                folder_meta = await asyncio.to_thread(
                    lambda: drive_svc.files()
                    .get(
                        fileId=effective_results_folder_id,
                        fields="id,name,capabilities(canAddChildren)",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                caps = folder_meta.get("capabilities") or {}
                if caps.get("canAddChildren") is False:
                    return (
                        False,
                        f"❌ Eval Preflight Failed: Results Folder ({effective_results_folder_id}) lacks write permission (canAddChildren=False) (0 Tokens used)",
                        effective_results_folder_id,
                    )
            except Exception as exc:
                return (
                    False,
                    f"❌ Eval Preflight Failed: Cannot access Results Folder ({effective_results_folder_id}): {str(exc)[:160]} (0 Tokens used)",
                    effective_results_folder_id,
                )

        return True, "", effective_results_folder_id

    def _trigger_cloud_run_eval_job_sync(self, eval_task_id: str) -> bool:
        """Calls Cloud Run Admin API v2 `jobs/{job_name}:run` with `CCTV_EVAL_TASK_ID` override."""
        job_name = (config.cloud_run_job_name or "").strip()
        project = (config.gcp_project or "").strip()
        region = (config.gcp_location or "").strip()
        if not job_name or not project or not region:
            return False

        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid:
            creds.refresh(google.auth.transport.requests.Request())

        url = (
            f"https://run.googleapis.com/v2/projects/{urllib.parse.quote(project, safe='')}"
            f"/locations/{urllib.parse.quote(region, safe='')}"
            f"/jobs/{urllib.parse.quote(job_name, safe='')}:run"
        )
        body = {
            "overrides": {
                "containerOverrides": [
                    {
                        "env": [
                            {"name": "CCTV_EVAL_TASK_ID", "value": eval_task_id},
                        ]
                    }
                ]
            }
        }
        data = json.dumps(body).encode("utf-8")
        for attempt in range(1, 4):
            req = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={
                    "Authorization": f"Bearer {creds.token}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    if 200 <= resp.status < 300:
                        logger.info(
                            "Triggered Cloud Run Job %s for ScheduledEvalTask %s",
                            job_name,
                            eval_task_id,
                        )
                        return True
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < 3:
                    time.sleep(1.0 * attempt)
                    continue
                logger.error(
                    "Cloud Run Job %s :run failed for eval_task %s (HTTP %s): %s",
                    job_name,
                    eval_task_id,
                    exc.code,
                    exc.read().decode("utf-8", "replace")[:300],
                )
                return False
            except Exception as exc:
                logger.error(
                    "Cloud Run Job %s :run error for eval_task %s: %s",
                    job_name,
                    eval_task_id,
                    exc,
                )
                return False
        return False

    async def dispatch_eval_job(self, task_rec: ScheduledEvalTaskRecord) -> None:
        """Dispatches a `ScheduledEvalTaskRecord` to Cloud Run Jobs (24h) or in-process fallback."""
        if config.cloud_run_job_name and not os.environ.get("PYTEST_CURRENT_TEST"):
            dispatched = await asyncio.to_thread(
                self._trigger_cloud_run_eval_job_sync, task_rec.eval_task_id
            )
            if dispatched:
                return
            logger.warning(
                "Cloud Run Job dispatch returned False for eval_task %s; falling back to in-process execution",
                task_rec.eval_task_id,
            )

        await self.execute_scheduled_eval_task(task_rec.eval_task_id)

    async def execute_scheduled_eval_task(
        self, eval_task_id: str
    ) -> Optional[ScheduledEvalTaskRecord]:
        """Executes a `ScheduledEvalTaskRecord` inside the 24h Cloud Run Job worker, writes the report
        link & metrics back to `Tab3_黄金集评测工作台`, and sends a Google Chat completion card.
        """
        t_key = self.state_store.eval_task_key(eval_task_id)
        raw, gen = await asyncio.to_thread(self.state_store.read_text_with_generation, t_key)
        if raw is None:
            logger.error("ScheduledEvalTaskRecord %s not found in GCS state store", eval_task_id)
            return None

        task_rec = ScheduledEvalTaskRecord.model_validate_json(raw)
        try:
            if self._eval_runner is not None:
                res = self._eval_runner(task_rec)
                summary = await res if asyncio.iscoroutine(res) else res
            else:
                from eval.run_gcp_round import run_sheet_triggered_eval

                summary = await run_sheet_triggered_eval(
                    eval_id=task_rec.eval_id,
                    eval_name=task_rec.eval_name,
                    prompt_tab_name=task_rec.prompt_tab_name,
                    model_version=task_rec.model_version,
                    golden_source_id=task_rec.golden_source_id,
                    golden_videos_folder_id=task_rec.golden_videos_folder_id,
                    results_folder_id=task_rec.results_folder_id,
                    supervisor_email=task_rec.supervisor_email,
                    eval_task_id=task_rec.eval_task_id,
                )

            sheet_url = str(summary.get("spreadsheet_url") or "")
            overall_pct = float(summary.get("overall_recall", 0.0)) * 100.0
            lenient_pct = float(
                summary.get("lenient_recall", summary.get("overall_recall", 0.0))
            ) * 100.0
            confirmed_pct = float(
                summary.get("confirmed_only_recall", summary.get("overall_recall", 0.0))
            ) * 100.0
            fpc = float(summary.get("findings_per_clip", 0.0))
            cost_usd = float(summary.get("total_cost_usd", 0.0))
            guardrails_ok = bool(summary.get("guardrails_passed", False))
            guard_tag = "Guardrails Passed" if guardrails_ok else "Guardrails Triggered"
            # Effective video mode (`agentic` / `static`): a model without agentic video serving
            # runs static, and a Tab3 model comparison must show that next to the recall.
            media_mode = str(summary.get("media_mode") or "").strip()
            report_msg = (
                f"✅ Completed ({task_rec.eval_task_id}) | Recall {overall_pct:.1f}% "
                f"(Lenient Partial=1: {lenient_pct:.1f}%, CONFIRMED-only {confirmed_pct:.1f}%) | "
                f"Density {fpc:.2f}/clip ({guard_tag}) | Cost ${cost_usd:.2f}"
            )
            if media_mode:
                report_msg += f" | Media Mode {media_mode}"
            if sheet_url:
                report_msg += f" | Report: {sheet_url}"
            elif summary.get("sheet_error"):
                report_msg += f" | ⚠️ Report Sheet Note: {str(summary['sheet_error'])[:120]}"

            finished_rec = task_rec.model_copy(
                update={
                    "state": "DONE",
                    "updated_at": time.time(),
                    "report_sheet_url": sheet_url,
                    "summary_text": report_msg,
                    "error_message": "",
                }
            )
            await asyncio.to_thread(
                self.state_store.write_text_cas,
                t_key,
                finished_rec.model_dump_json(indent=2),
                if_generation_match=gen,
            )
            await asyncio.to_thread(
                self.finish_eval_lock, task_rec.eval_id, task_rec.eval_task_id, "DONE"
            )
            update_eval_fn = getattr(
                self.service.prompt_manager, "update_scheduled_eval_row", None
            )
            if callable(update_eval_fn):
                await update_eval_fn(
                    task_rec.row_index,
                    trigger_action="DONE",
                    last_eval_report=report_msg,
                )
            send_eval_fn = getattr(
                self.service.reporter, "send_eval_completion_notification", None
            )
            if callable(send_eval_fn):
                await send_eval_fn(
                    eval_id=task_rec.eval_id,
                    eval_name=task_rec.eval_name,
                    run_id=task_rec.eval_task_id,
                    prompt_tab_name=task_rec.prompt_tab_name,
                    model_version=task_rec.model_version,
                    supervisor_email=task_rec.supervisor_email,
                    status="DONE",
                    summary=summary,
                )
            return finished_rec
        except Exception as exc:
            err_str = str(exc).replace("\n", " ")[:240]
            fail_msg = f"❌ Eval Failed ({task_rec.eval_task_id}): {err_str}"
            logger.error("Scheduled evaluation %s failed: %s", eval_task_id, exc)
            failed_rec = task_rec.model_copy(
                update={
                    "state": "FAILED",
                    "updated_at": time.time(),
                    "error_message": err_str,
                    "summary_text": fail_msg,
                }
            )
            try:
                _, latest_gen = await asyncio.to_thread(
                    self.state_store.read_text_with_generation, t_key
                )
                await asyncio.to_thread(
                    self.state_store.write_text_cas,
                    t_key,
                    failed_rec.model_dump_json(indent=2),
                    if_generation_match=latest_gen if latest_gen > 0 else None,
                )
            except Exception:
                pass
            await asyncio.to_thread(
                self.finish_eval_lock, task_rec.eval_id, task_rec.eval_task_id, "FAILED"
            )
            update_eval_fn = getattr(
                self.service.prompt_manager, "update_scheduled_eval_row", None
            )
            if callable(update_eval_fn):
                await update_eval_fn(
                    task_rec.row_index,
                    trigger_action="FAILED",
                    last_eval_report=fail_msg,
                )
            send_eval_fn = getattr(
                self.service.reporter, "send_eval_completion_notification", None
            )
            if callable(send_eval_fn):
                await send_eval_fn(
                    eval_id=task_rec.eval_id,
                    eval_name=task_rec.eval_name,
                    run_id=task_rec.eval_task_id,
                    prompt_tab_name=task_rec.prompt_tab_name,
                    model_version=task_rec.model_version,
                    supervisor_email=task_rec.supervisor_email,
                    status="FAILED",
                    error_message=err_str,
                )
            return failed_rec

    async def _process_scheduled_eval_rows(self, effective_now: datetime) -> Dict[str, Any]:
        """Scans `Tab3_黄金集评测工作台` for rows with `Trigger_Action == 'START_EVAL'`, runs fast preflight,
        acquires the atomic eval lock, transitions `START_EVAL -> RUNNING`, and dispatches the Cloud Run Job.
        """
        load_eval_fn = getattr(self.service.prompt_manager, "load_scheduled_eval_rules", None)
        if not callable(load_eval_fn):
            return {"triggered_evals": [], "invalid_eval_rows": []}

        update_eval_fn = getattr(self.service.prompt_manager, "update_scheduled_eval_row", None)
        eval_rules = await load_eval_fn()
        eval_errors = list(
            getattr(self.service.prompt_manager, "last_scheduled_eval_errors", []) or []
        )
        invalid_eval_rows: List[int] = []
        for err in eval_errors:
            invalid_eval_rows.append(err.row_index)
            prev_report = getattr(err, "previous_status", getattr(err, "previous_report", ""))
            if callable(update_eval_fn) and prev_report != err.error_message:
                try:
                    await update_eval_fn(
                        err.row_index,
                        trigger_action="FAILED",
                        last_eval_report=err.error_message,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to write Tab3 validation error on row %s: %s",
                        err.row_index,
                        exc,
                    )

        triggered_evals: List[Dict[str, Any]] = []
        for rule in eval_rules:
            if rule.trigger_action != "START_EVAL":
                continue

            passed, preflight_err, effective_folder_id = await self._preflight_scheduled_eval_rule(
                rule
            )
            if not passed:
                if callable(update_eval_fn):
                    await update_eval_fn(
                        rule.row_index,
                        trigger_action="FAILED",
                        last_eval_report=preflight_err,
                    )
                triggered_evals.append(
                    {
                        "eval_id": rule.eval_id,
                        "eval_task_id": None,
                        "status": "preflight_failed",
                        "error": preflight_err,
                    }
                )
                continue

            eval_task_id = (
                f"eval_{_safe_slug(rule.eval_id, 16)}_"
                f"{effective_now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            )
            acquired = await asyncio.to_thread(
                self.try_acquire_eval_lock,
                rule.eval_id,
                eval_task_id,
                effective_now.timestamp(),
            )
            if not acquired:
                continue

            task_rec = ScheduledEvalTaskRecord(
                eval_task_id=eval_task_id,
                eval_id=rule.eval_id,
                eval_name=rule.eval_name,
                row_index=rule.row_index,
                prompt_tab_name=rule.prompt_tab_name,
                model_version=rule.model_version,
                golden_videos_folder_url=rule.golden_videos_folder_url,
                golden_videos_folder_id=rule.golden_videos_folder_id,
                golden_sheet_url=rule.golden_sheet_url,
                golden_source_id=rule.golden_source_id,
                results_folder_url=rule.results_folder_url,
                results_folder_id=effective_folder_id,
                supervisor_email=rule.supervisor_email,
                state="RUNNING",
            )
            await asyncio.to_thread(
                self.state_store.write_text_cas,
                self.state_store.eval_task_key(eval_task_id),
                task_rec.model_dump_json(indent=2),
                if_generation_match=0,
            )
            if callable(update_eval_fn):
                await update_eval_fn(
                    rule.row_index,
                    trigger_action="RUNNING",
                    last_eval_report=(
                        f"⏳ Running golden-set evaluation ({eval_task_id}): "
                        f"SOP={rule.prompt_tab_name} | Model={rule.model_version}"
                    ),
                )
            send_eval_start_fn = getattr(
                self.service.reporter, "send_eval_start_notification", None
            )
            if callable(send_eval_start_fn):
                await send_eval_start_fn(
                    eval_id=rule.eval_id,
                    eval_name=rule.eval_name,
                    run_id=eval_task_id,
                    prompt_tab_name=rule.prompt_tab_name,
                    model_version=rule.model_version,
                    supervisor_email=rule.supervisor_email,
                    golden_videos_folder_url=rule.golden_videos_folder_url,
                    human_labels_sheet_url=rule.human_labels_sheet_url or rule.golden_sheet_url,
                    results_folder_url=rule.results_folder_url,
                )
            await self.dispatch_eval_job(task_rec)
            triggered_evals.append(
                {
                    "eval_id": rule.eval_id,
                    "eval_task_id": eval_task_id,
                    "status": "dispatched",
                }
            )

        return {
            "triggered_evals": triggered_evals,
            "invalid_eval_rows": invalid_eval_rows,
        }

    async def run_scheduled_tick(
        self, *, now_utc: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Executes one scheduled tick (triggered every 15m by Cloud Scheduler `POST /internal/jobs/scheduled-tick`)."""
        effective_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=timezone.utc)

        # M5 (R13-L-15): reconcile dead leases / crashed stores and backfill free slots before anything else.
        try:
            await self.drain_queued_batches()
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("drain_queued_batches failed (tick continues): %s", exc)

        ensure_fn = getattr(
            self.service.prompt_manager, "ensure_master_sheet_validations", None
        )
        if callable(ensure_fn):
            try:
                await ensure_fn()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Non-fatal error ensuring master sheet validations: %s", exc)

        eval_tick_res = await self._process_scheduled_eval_rows(effective_now)
        triggered_evals = eval_tick_res["triggered_evals"]
        invalid_eval_rows = eval_tick_res["invalid_eval_rows"]

        all_rules = await self.service.prompt_manager.load_scheduled_rules()
        row_errors = list(
            getattr(self.service.prompt_manager, "last_scheduled_rule_errors", []) or []
        )

        invalid_rows: List[int] = []
        for err in row_errors:
            invalid_rows.append(err.row_index)
            if err.previous_status != err.error_message:
                await self.service.prompt_manager.update_scheduled_rule_status(
                    err.row_index, err.error_message
                )

        if all_rules:
            try:
                await self.self_heal_batch_final_statuses(all_rules)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Non-fatal error in Tab2 final-status self-heal: %s", exc)

        if not all_rules:
            return {
                "status": "triggered" if triggered_evals else "no_rules",
                "evaluated_rules": 0,
                "invalid_rows": invalid_rows,
                "triggered_batches": [],
                "triggered_evals": triggered_evals,
                "invalid_eval_rows": invalid_eval_rows,
            }

        canonical_rules, shadowed_pairs = resolve_canonical_enabled_rules(all_rules)

        # Write tie-breaker overlap notice for shadowed duplicate rules that are due
        shadowed_notices: List[str] = []
        for dup_rule, winner_rule in shadowed_pairs:
            due, _ = is_rule_due(dup_rule, effective_now)
            if due:
                msg = (
                    f"⚠️ Overlap: delegated to Row {winner_rule.row_index} rule "
                    f"[{winner_rule.rule_id}] (no duplicate billing)"
                )
                await self.service.prompt_manager.update_scheduled_rule_status(
                    dup_rule.row_index, msg
                )
                shadowed_notices.append(dup_rule.rule_id)

        due_rules_with_date: List[Tuple[ScheduledAuditRule, str]] = []
        for rule in canonical_rules:
            due, local_date = is_rule_due(rule, effective_now)
            if due:
                if self.try_acquire_daily_rule_lock(rule, local_date, effective_now):
                    due_rules_with_date.append((rule, local_date))

        if not due_rules_with_date:
            return {
                "status": "triggered" if triggered_evals else "idle",
                "evaluated_rules": len(canonical_rules),
                "invalid_rows": invalid_rows,
                "shadowed_rules": shadowed_notices,
                "triggered_batches": [],
                "triggered_evals": triggered_evals,
                "invalid_eval_rows": invalid_eval_rows,
            }

        # Group due Drive rules by supervisor_email to run bottom-up discovery once per identity,
        # while passing ALL canonical_enabled_rules so the Time-Agnostic Closest-Ancestor Carve-Out
        # respects child rules even when their Trigger_Time has not arrived yet!
        routed_by_rule: Dict[str, List[DiscoveredVideoCandidate]] = {}
        drive_due_rules = [
            r for r, _ in due_rules_with_date if not is_gcs_target(r.root_folder_id)
        ]
        if drive_due_rules:
            by_supervisor: Dict[str, List[ScheduledAuditRule]] = {}
            for r in drive_due_rules:
                by_supervisor.setdefault(r.supervisor_email.lower(), []).append(r)
            for _, sup_rules in by_supervisor.items():
                max_lb = max(r.lookback_hours for r in sup_rules)
                drive_svc = await asyncio.to_thread(
                    self._get_drive_service, sup_rules[0].supervisor_email
                )
                discovered_map = await asyncio.to_thread(
                    discover_and_route_drive_videos_sync,
                    drive_svc,
                    canonical_enabled_rules=canonical_rules,
                    max_lookback_hours=max_lb,
                    now_utc=effective_now,
                )
                for r in sup_rules:
                    routed_by_rule[r.rule_id] = discovered_map.get(r.rule_id, [])

        gcs_due_rules = [
            r for r, _ in due_rules_with_date if is_gcs_target(r.root_folder_id)
        ]
        if gcs_due_rules:
            from .gcs_gateway import GcsStorageGateway

            gw = GcsStorageGateway()
            gcs_map = await asyncio.to_thread(
                discover_and_route_gcs_videos_sync,
                gw,
                canonical_enabled_rules=canonical_rules,
                now_utc=effective_now,
            )
            for r in gcs_due_rules:
                routed_by_rule[r.rule_id] = gcs_map.get(r.rule_id, [])

        triggered_batches: List[Dict[str, Any]] = []
        for rule, local_date in due_rules_with_date:
            candidates = routed_by_rule.get(rule.rule_id, [])
            batch_id = f"batch_{_safe_slug(rule.rule_id, 16)}_{local_date.replace('-', '')}_{uuid.uuid4().hex[:6]}"
            requested_cap, eff_cap, clamp_note = self.effective_concurrency(rule)

            # Group candidates by leaf_folder_id; ledger claims + preflight run with Semaphore(8) bounded parallelism.
            by_leaf: Dict[str, List[DiscoveredVideoCandidate]] = {}
            for cand in candidates:
                by_leaf.setdefault(cand.leaf_folder_id, []).append(cand)

            sem = asyncio.Semaphore(SCHEDULED_PREFLIGHT_CONCURRENCY)

            async def _prepare_leaf(
                leaf_id: str, leaf_cands: List[DiscoveredVideoCandidate], *, _rule: ScheduledAuditRule = rule,
                _batch_id: str = batch_id,
            ) -> Optional[Tuple[ScheduledStoreTask, Optional[AuditJob]]]:
                async with sem:
                    claimed_list: List[DiscoveredVideoCandidate] = []
                    for cand in leaf_cands:
                        if await self.claim_video_file(
                            cand, rule=_rule, batch_id=_batch_id, provisional_job_id=f"pending_{_batch_id}"
                        ):
                            claimed_list.append(cand)
                    if not claimed_list:
                        return None
                    return await self._preflight_store(_rule, _batch_id, leaf_id, claimed_list)

            prepared = await asyncio.gather(*(_prepare_leaf(l, c) for l, c in by_leaf.items()))
            prepared_ok = [p for p in prepared if p is not None]

            if not prepared_ok:
                days_val = getattr(rule, "lookback_days", round(rule.lookback_hours / 24.0, 2))
                days_str = (
                    str(int(days_val))
                    if float(days_val).is_integer()
                    else str(days_val)
                )
                no_vid_msg = (
                    f"✅ Completed ({local_date} {rule.trigger_time} SGT): "
                    f"No new videos found in the past {days_str} day(s) ({int(rule.lookback_hours)}h) (0 Tokens used)"
                )
                await self.service.prompt_manager.update_scheduled_rule_status(
                    rule.row_index, no_vid_msg
                )
                triggered_batches.append(
                    {
                        "rule_id": rule.rule_id,
                        "batch_id": None,
                        "stores_count": 0,
                        "videos_count": 0,
                        "status": "no_new_videos",
                    }
                )
                continue

            store_tasks: Dict[str, ScheduledStoreTask] = {t.job_id: t for t, _ in prepared_ok}
            queued_tasks = sorted(
                (t for t in store_tasks.values() if t.state == "QUEUED"), key=self._task_sort_key
            )

            batch_rec = ScheduledBatchRecord(
                batch_id=batch_id,
                rule_id=rule.rule_id,
                rule_name=rule.rule_name,
                row_index=rule.row_index,
                root_folder_id=rule.root_folder_id,
                root_folder_url=rule.root_folder_url,
                supervisor_email=rule.supervisor_email,
                local_date=local_date,
                store_tasks=store_tasks,
                start_notification_sent=True,
                max_concurrent_stores=requested_cap,
                effective_concurrent_stores=eff_cap,
                concurrency_clamped_note=clamp_note,
            )
            await asyncio.to_thread(
                self.state_store.write_text_cas,
                self.state_store.batch_key(batch_id),
                batch_rec.model_dump_json(indent=2),
                if_generation_match=0,
            )
            if queued_tasks:
                await self._write_active_batch_index(batch_rec)

            # First-round K: bounded by the rule's effective cap and the free global slots (K may be 0).
            pool, _ = await self._read_lease_pool()
            free_global = max(0, self.global_concurrency_cap() - len(pool.slots))
            k_first = min(len(queued_tasks), eff_cap, free_global)
            q_rest = len(queued_tasks) - k_first
            first_ids = {t.job_id for t in queued_tasks[:k_first]}

            total_vids = sum(t.video_count for t in store_tasks.values())
            if queued_tasks and k_first == 0:
                running_msg = (
                    f"⏳ Queued (Batch {batch_id}, triggered {local_date} {rule.trigger_time} SGT): "
                    f"{len(store_tasks)} store(s) / {total_vids} new video(s) waiting for a free concurrency slot | "
                    f"Running: 0 | Queued: {q_rest} (global limit {self.global_concurrency_cap()} reached)"
                )
            else:
                running_msg = (
                    f"🔄 Running (Batch {batch_id}, triggered {local_date} {rule.trigger_time} SGT): "
                    f"{len(store_tasks)} store(s) / {total_vids} new video(s) auditing in background..."
                )
                if q_rest > 0:
                    running_msg += (
                        f" | Running: {k_first} | Queued: {q_rest} (max {eff_cap} concurrent"
                        + (f" {clamp_note}" if clamp_note else "")
                        + ")"
                    )
            await self.write_batch_progress_status_if_current(
                batch_id, rule.row_index, running_msg, my_progress_seq=batch_rec.progress_seq
            )

            try:
                start_summaries = []
                for t in sorted(store_tasks.values(), key=self._task_sort_key):
                    d = t.model_dump()
                    if t.state == "QUEUED":
                        d["state"] = "RUNNING" if t.job_id in first_ids else "QUEUED"
                    start_summaries.append(d)
                await self.service.reporter.send_batch_start_notification(
                    batch_id=batch_id,
                    rule_id=rule.rule_id,
                    rule_name=rule.rule_name,
                    supervisor_email=rule.supervisor_email,
                    root_folder_url=rule.root_folder_url,
                    store_summaries=start_summaries,
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "Non-fatal error sending batch start notification for %s: %s",
                    batch_id,
                    exc,
                )

            if queued_tasks:
                await self._fill_slots()
            else:
                # All stores failed preflight; finalize batch notification immediately
                first_failed_job_id = next(iter(store_tasks.keys()))
                failed_job = await self.service.jobs.get(
                    rule.supervisor_email, first_failed_job_id
                )
                if failed_job is not None:
                    await self.finalize_store_in_batch(batch_id, failed_job)

            triggered_batches.append(
                {
                    "rule_id": rule.rule_id,
                    "batch_id": batch_id,
                    "stores_count": len(store_tasks),
                    "videos_count": total_vids,
                    "status": "dispatched" if (k_first > 0 or not queued_tasks) else "queued",
                    "running_count": k_first,
                    "queued_count": q_rest,
                    "max_concurrent_stores": eff_cap,
                }
            )

        return {
            "status": "triggered",
            "evaluated_rules": len(canonical_rules),
            "invalid_rows": invalid_rows,
            "shadowed_rules": shadowed_notices,
            "triggered_batches": triggered_batches,
            "triggered_evals": triggered_evals,
            "invalid_eval_rows": invalid_eval_rows,
        }

    async def _preflight_store(
        self,
        rule: ScheduledAuditRule,
        batch_id: str,
        leaf_id: str,
        leaf_cands: List[DiscoveredVideoCandidate],
    ) -> Tuple[ScheduledStoreTask, Optional[AuditJob]]:
        """Preflight one leaf store; a passing store becomes `AuditJob(state=QUEUED)` (G7: never dispatched here)."""
        leaf_name = leaf_cands[0].leaf_folder_name
        valid_cands = [c for c in leaf_cands if min(c.width, c.height) >= 720]
        low_res_cands = [c for c in leaf_cands if min(c.width, c.height) < 720]
        skipped_low_res_labels = [f"{c.filename} ({c.width}x{c.height})" for c in low_res_cands]

        # Option A: If a folder contains both >=720P and <720P videos, skip only the <720P
        # videos (marking them REJECTED_LOW_RES in the file ledger so they are not re-claimed
        # on subsequent days) and audit the remaining >=720P videos normally.
        cands_for_preflight = valid_cands if valid_cands else low_res_cands
        preloaded = [
            VideoMetadataItem(
                file_id=c.file_id,
                filename=c.filename,
                width=c.width,
                height=c.height,
                duration_sec=c.duration_sec,
                mime_type=c.mime_type,
                size_bytes=c.size_bytes,
            )
            for c in cands_for_preflight
        ]
        job = await self.service.preflight(
            user_id=rule.supervisor_email,
            drive_url=leaf_id,
            session_id=f"sched_{batch_id}_{_safe_slug(leaf_id, 12)}",
            preloaded_items=preloaded,
        )

        for low_c in low_res_cands:
            await self.mark_file_ledger_terminal(
                low_c.file_id,
                job_id=job.job_id,
                succeeded=False,
                error_message=(
                    f"Video resolution {low_c.width}x{low_c.height} is below the 720P gate ({low_c.filename})"
                ),
                terminal_state=FileLedgerState.REJECTED_LOW_RES,
            )

        if job.state != JobState.READY:
            err_reason = (
                (job.preflight_report.message_to_user if job.preflight_report else job.error_message)
                or "Preflight failed"
            )
            is_low_res_err = "REJECTED_LOW_RESOLUTION" in err_reason
            for c in valid_cands:
                await self.mark_file_ledger_terminal(
                    c.file_id,
                    job_id=job.job_id,
                    succeeded=False,
                    error_message=err_reason,
                    terminal_state=(
                        FileLedgerState.REJECTED_LOW_RES if is_low_res_err else FileLedgerState.FAILED
                    ),
                )
            return (
                ScheduledStoreTask(
                    job_id=job.job_id,
                    user_id=rule.supervisor_email,
                    folder_id=leaf_id,
                    folder_name=leaf_name,
                    video_file_ids=[c.file_id for c in cands_for_preflight],
                    video_count=len(cands_for_preflight),
                    skipped_low_res_videos=skipped_low_res_labels,
                    state=job.state.value.upper(),
                    error_message=err_reason[:300],
                ),
                None,
            )

        job = job.model_copy(
            update={
                "batch_id": batch_id,
                "rule_id": rule.rule_id,
                "folder_name": leaf_name or job.folder_name,
                "execution_backend": "cloud_run_job",
                "state": JobState.QUEUED,
                "pending_dispatch_token": "",
                "ancestor_names": list(leaf_cands[0].ancestor_names) if leaf_cands else [],
                "ancestor_boundary_reached": bool(leaf_cands and leaf_cands[0].ancestor_boundary_reached),
            }
        )
        job = await self.service.jobs.save(job)

        # Bind the real job_id into each claimed >=720P video's ledger entry
        for c in valid_cands:
            f_key = self.state_store.file_ledger_key(c.file_id)
            raw_f, gen_f = await asyncio.to_thread(self.state_store.read_text_with_generation, f_key)
            if raw_f is not None:
                try:
                    entry_f = FileLedgerEntry.model_validate_json(raw_f).model_copy(
                        update={"job_id": job.job_id, "updated_at": time.time()}
                    )
                    await asyncio.to_thread(
                        self.state_store.write_text_cas,
                        f_key,
                        entry_f.model_dump_json(indent=2),
                        if_generation_match=gen_f,
                    )
                except Exception:
                    pass

        return (
            ScheduledStoreTask(
                job_id=job.job_id,
                user_id=rule.supervisor_email,
                folder_id=leaf_id,
                folder_name=leaf_name,
                video_file_ids=[c.file_id for c in valid_cands],
                video_count=len(valid_cands),
                skipped_low_res_videos=skipped_low_res_labels,
                state="QUEUED",
            ),
            job,
        )
