"""Multi-tenant user-isolated job store (`jobs.py`, adapted from `percy-han/cctv-audit`).

Enforces `REQ-008` (Multi-user isolation) and `ADR-006` (Zero-DB Cloud State Persistence):
1. Every `JobStore` method requires `user_id` (the caller's verified Google Workspace email
   passed by Gemini Enterprise). There is deliberately NO `get(job_id)` without `user_id`.
2. Each job is bound to the supervisor's `folder_id` (`Folder-as-a-Workspace`).
3. To prevent multi-instance state split-brain across turns (`Turn 1: preflight` -> `Turn 2: confirm`
   -> `Turn 3: status`) without introducing Firestore/Cloud SQL (`ADR-006` Zero-DB), `UserScopedJobStore`
   persists every `AuditJob` as a JSON state blob under `state_dir/{user_hash}/{job_id}.json` and
   (when `STAGING_BUCKET` is configured in GCP) mirrors to `gs://{STAGING_BUCKET}/jobs/{user_hash}/{job_id}.json`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from .agentic_auditor import (
    FaceContact,
    Finding,
    ResolvedPriorState,
    TokenLedgerRow,
    UnclosedCarryoverState,
    deduplicate_overlapping_findings,
    split_violation_counts,
)
from .video_ingestor import InspectFolderResponse


def posixpath_basename(name: str) -> str:
    return name.rsplit("/", 1)[-1]

# Bucket name no stack derives (main.tf: <project>-<name_prefix>-staging) and that is never deployed:
# local runs / tests use it so that nothing reaches a live bucket unless explicitly running in the cloud.
LOCAL_PLACEHOLDER_BUCKET = "local-placeholder-bucket"

logger = logging.getLogger("cctv_audit.jobs")


class JobState(str, Enum):
    PROBING = "probing"
    READY = "ready"
    REJECTED = "rejected"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    # M5 (R13-M-09): scheduled store waiting for a global / per-rule concurrency slot (non-terminal).
    # Rolling back to a v1 image requires scripts/drain_or_downgrade_queued_jobs.py first.
    QUEUED = "queued"


TERMINAL_STATES = frozenset({JobState.REJECTED, JobState.DONE, JobState.FAILED})


def new_job_id() -> str:
    """Generates a 6-character hex job ID readable in chat."""
    return uuid.uuid4().hex[:6]


# Gemini Enterprise sends this placeholder when it has no real session ID (adk_agent.py fallback);
# it must never be used to correlate turns, or every such conversation would share one "session".
PLACEHOLDER_SESSION_ID = "000000"


def _normalize_session_id(session_id: str) -> str:
    """'' for a missing / placeholder session ID, else the stripped ID."""
    sid = (session_id or "").strip()
    return "" if not sid or sid == PLACEHOLDER_SESSION_ID else sid


def _user_bucket_slug(user_id: str) -> str:
    """Deterministic, path-safe tenant directory slug from supervisor email."""
    norm = user_id.strip().lower()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    safe_prefix = "".join(ch if ch.isalnum() else "_" for ch in norm.split("@")[0])[:24]
    return f"{safe_prefix}_{digest}"


class SegmentCheckpoint(BaseModel):
    """Durable per-slice checkpoint persisted to GCS after each 30-min segment completes."""

    file_id: str
    filename: str
    segment_index: int
    carryover_state_summary: str = ""
    findings: List[Finding] = Field(default_factory=list)
    ledger_row: TokenLedgerRow
    # M3 (§1.2.2): structured carryover + two-phase clip commit (all defaulted for legacy JSON).
    end_of_clip_verification: str = ""
    resolved_prior_states: List[ResolvedPriorState] = Field(default_factory=list)
    unclosed_states: List[UnclosedCarryoverState] = Field(default_factory=list)
    slice_gcs_uri: str = ""
    slice_duration_sec: float = 0.0
    slice_start_offset_sec: float = 0.0
    calibrated_wall_clock_start: str = ""
    # False right after inference is persisted and before its evidence clips are uploaded (F-06):
    # a resume then cuts the clips from the source without re-calling Gemini.
    clips_completed: bool = True
    # Store-report Plan A: True once this slice's video went through intra-video Filter 3 closure,
    # cross-slice dedup and per-(video, rule_id) aggregation before its clips were cut. Legacy
    # checkpoints (False) are closed / deduplicated / aggregated again at report time instead.
    video_aggregated: bool = False
    # Slice 0 only: True once the PREVIOUS video's last-slice UNVERIFIED rows were closed (Filter 3) by
    # this video's raw, pre-aggregation origin rows; that closure is persisted on the previous video's
    # checkpoint in the same save, so the report-time pass skips this cross-video pair.
    prior_video_closed: bool = False
    # v2.1. Hand-to-face list of the first pass (only with Tab0 `Face_Contact_List`), and True once Filter 3,
    # dedup and the second check of this slice's video are persisted: a resume never repeats them. The
    # tokens of the second check are kept on slice 0.
    face_contacts: List[FaceContact] = Field(default_factory=list)
    second_checked: bool = False
    second_check_ledger_row: Optional[TokenLedgerRow] = None

    @property
    def ledger_rows(self) -> List[TokenLedgerRow]:
        return [r for r in (self.ledger_row, self.second_check_ledger_row) if r is not None]

    @property
    def total_tokens(self) -> int:
        return sum(r.total_token_count for r in self.ledger_rows)


class AuditJob(BaseModel):
    """Strongly-typed state record for one supervisor audit session, persisted to GCS."""

    job_id: str = Field(default_factory=new_job_id)
    user_id: str = Field(description="Caller's verified Google Workspace email")
    session_id: str = Field(default="")
    folder_id: str = Field(description="Google Drive Folder ID (Folder-as-a-Workspace)")
    drive_url: str = Field(default="")
    state: JobState = Field(default=JobState.PROBING)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    heartbeat_at: float = Field(default_factory=time.time)
    completed_at: float = Field(
        default=0.0,
        description="Timestamp when the job entered a terminal state (DONE, FAILED, REJECTED); 0.0 while running",
    )
    preflight_report: Optional[InspectFolderResponse] = None
    completed_segments: Dict[str, SegmentCheckpoint] = Field(
        default_factory=dict,
        description="Keyed by '{file_id}:{segment_index}' so crashed Tier-2 workers resume without re-billing completed slices",
    )
    resume_count: int = Field(default=0, ge=0)
    report_sheet_url: Optional[str] = None
    active_model_version: str = ""
    active_prompt_version: str = ""
    total_tokens_used: int = 0
    violations_found: int = 0
    error_message: Optional[str] = None
    batch_id: str = Field(
        default="",
        description="Optional parent batch ID for scheduled multi-store audit runs",
    )
    rule_id: str = Field(
        default="",
        description="Optional scheduled rule ID from Tab2_定时巡检配置表",
    )
    execution_backend: str = Field(
        default="",
        description="Execution backend ('cloud_run_job' for 24h Cloud Run Jobs; '' for interactive Cloud Run Service)",
    )
    folder_name: str = Field(
        default="",
        description="Human-readable folder/store display name when available",
    )
    start_notification_sent: bool = Field(
        default=False,
        description="Idempotency guard ensuring Google Chat start notification is sent at most once per job",
    )
    needs_operator_fix: bool = Field(
        default=False,
        description=(
            "FAILED on a Drive/Sheets setup problem (folder not shared as Editor, domain-wide delegation "
            "not authorised, bot without Drive storage). The watchdog never auto-resumes such a job; the "
            "supervisor fixes the setup and replies 确认开始, which clears the flag."
        ),
    )
    target_prompt_tab: str = Field(
        default="",
        description=(
            "Optional fixed Prompt tab override (e.g. 'Tab4_专项测试表' for targeted SOP spot-check "
            "or new SOP rule testing without modifying Tab0)."
        ),
    )
    audited_rule_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Explicit list of SOP rule IDs audited when running a spot-check tab (`target_prompt_tab`), "
            "used for Rule-Scoped Same-Sheet Smart Append so other SOP rules' rows on the same video are preserved."
        ),
    )
    review_reviewed_count: int = Field(
        default=-1,
        description="Supervisor-reviewed findings count recorded by the portal after a review write (-1 = unknown)",
    )
    review_total_count: int = Field(
        default=-1,
        description="Total findings count in the report Sheet when review progress was last recorded (-1 = unknown)",
    )
    review_counts_updated_at: float = Field(default=0.0)
    prompt_source: str = Field(
        default="",
        description=(
            "Provenance of the SOP rules this job ran with: 'bundled_zero_gws', 'master_sheet/<tab>' or "
            "'cache@<UTC>/<tab>' when an in-process Master Sheet snapshot was served after a transient failure."
        ),
    )
    # M3 / Module 4 (F-15): `violations_found` counts formal CONFIRMED+SUSPECTED only once
    # `counts_split_v2` is True; UNVERIFIED (Pending Manual Check) events are counted separately.
    unverified_count: int = 0
    red_line_count: int = 0
    counts_split_v2: bool = False
    # M4 / Module 5: country override profile resolved from the folder ancestry (empty = global rules).
    country_code: str = ""
    matched_country_folder: str = ""
    country_exempt_items: List[str] = Field(default_factory=list)
    country_match_note: str = ""
    # Folder ancestry (leaf store folder first) captured by scheduled discovery; empty -> resolved at start.
    ancestor_names: List[str] = Field(default_factory=list)
    ancestor_boundary_reached: bool = False
    # M5 (R13-H-03 / R13-H-04): fencing-token single dispatch + Cloud Run container identity.
    pending_dispatch_token: str = ""
    active_dispatch_token: str = ""
    active_execution: str = ""
    active_task_attempt: int = -1
    # Set only on detail-less portal-home summaries built from GCS object metadata (never persisted).
    _summary_planned_segments: Optional[int] = PrivateAttr(default=None)

    @property
    def planned_segments_count(self) -> int:
        """Planned slice count: preflight report, else the summary metadata value, else checkpoints so far."""
        if self.preflight_report is not None:
            return int(self.preflight_report.planned_segments_count)
        if self._summary_planned_segments is not None:
            return int(self._summary_planned_segments)
        return len(self.completed_segments)

    @field_validator("state", mode="before")
    @classmethod
    def _unknown_state_to_ready(cls, v: Any) -> Any:
        """Unknown persisted states map to READY (never FAILED, which the watchdog would auto-resume)."""
        if isinstance(v, JobState):
            return v
        raw = getattr(v, "value", v)
        try:
            return JobState(str(raw).strip().lower())
        except ValueError:
            logger.warning("Unknown persisted AuditJob state %r; mapping to READY", v)
            return JobState.READY

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def resolved_violation_and_unverified_counts(self) -> tuple[int, int]:
        """(formal violations, pending-manual-check UNVERIFIED) for any job JSON generation.

        v2 jobs return their stored split; legacy jobs with checkpoints are recomputed per file with the
        production dedup; legacy jobs without checkpoints keep their old single count (and 0).
        """
        formal, unverified, _red = self.resolved_split_counts()
        return formal, unverified

    def resolved_split_counts(self) -> tuple[int, int, int]:
        """(formal violations, UNVERIFIED, formal RED_LINE) — the ONE split shared by jobs/portal/scheduler.

        `counts_split_v2` jobs are trusted as stored (even when 0). Legacy jobs with checkpoints are
        recomputed per file through `deduplicate_overlapping_findings` + `split_violation_counts`, so an
        overlap-zone duplicate or an UNVERIFIED row is never counted as a formal / red-line violation.
        """
        if self.counts_split_v2:
            return int(self.violations_found), int(self.unverified_count), int(self.red_line_count)
        if not self.completed_segments:
            return int(self.violations_found), 0, int(self.red_line_count)
        by_file: Dict[str, List[Finding]] = {}
        for key in sorted(
            self.completed_segments,
            key=lambda k: (self.completed_segments[k].file_id, self.completed_segments[k].segment_index),
        ):
            ckpt = self.completed_segments[key]
            by_file.setdefault(ckpt.file_id, []).extend(ckpt.findings)
        formal = unverified = red = 0
        for findings in by_file.values():
            f_cnt, u_cnt, r_cnt = split_violation_counts(deduplicate_overlapping_findings(findings))
            formal += f_cnt
            unverified += u_cnt
            red += r_cnt
        return formal, unverified, red


class UserScopedJobStore:
    """Write-through JobStore strictly partitioned by `user_id` (email) with Zero-DB disk/GCS state."""

    # M5 (EC-1): a 60-store daily batch keeps ~40 days of history per supervisor in memory / on the portal.
    MAX_JOBS_PER_USER: int = 2500
    # Pagination guard for `objects.list` (1000 items per page) on cold-start syncs.
    GCS_LIST_MAX_PAGES: int = 50

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        gcs_bucket: Optional[str] = None,
        gcs_store: Optional[Dict[str, str]] = None,
    ) -> None:
        self._by_user: Dict[str, Dict[str, AuditJob]] = {}
        default_dir = os.environ.get("JOB_STATE_DIR", "/tmp/chagee_cctv_staging/jobs")
        self._state_dir: Optional[Path] = state_dir if state_dir is not None else Path(default_dir)
        raw_bucket = gcs_bucket if gcs_bucket is not None else os.environ.get("STAGING_BUCKET", "")
        self._gcs_bucket: str = raw_bucket.replace("gs://", "").strip("/")
        self._gcs_store: Optional[Dict[str, str]] = gcs_store
        self._gcs_blob_versions: Dict[str, str] = {}
        # M5 (R2-L-08): portal-home summary channel, physically isolated from `_by_user` /
        # `_gcs_blob_versions` so detail-less metadata summaries can never poison `get()` / `save_cas()`.
        self._summaries_by_user: Dict[str, Dict[str, AuditJob]] = {}
        self._summary_blob_versions: Dict[str, str] = {}
        self._summary_legacy_index: Dict[str, tuple[str, str]] = {}
        # Serialises the read-compare-write of `save_cas` for the local / in-memory backends.
        self._cas_lock = threading.Lock()

    @staticmethod
    def _blob_version_token(item: Dict[str, Any]) -> str:
        parts = [
            str(item.get("generation") or ""),
            str(item.get("metageneration") or ""),
            str(item.get("etag") or ""),
            str(item.get("updated") or ""),
            str(item.get("md5Hash") or ""),
        ]
        return "|".join(p for p in parts if p)

    def _local_user_dir(self, user_id: str) -> Optional[Path]:
        if self._state_dir is None:
            return None
        d = self._state_dir / _user_bucket_slug(user_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _write_local(self, job: AuditJob) -> None:
        user_dir = self._local_user_dir(job.user_id)
        if user_dir is None:
            return
        target = user_dir / f"{job.job_id}.json"
        tmp = user_dir / f".{job.job_id}.json.tmp"
        tmp.write_text(job.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(target)

    def _sync_from_local(self, user_id: str) -> None:
        user_dir = self._local_user_dir(user_id)
        if user_dir is not None and user_dir.exists():
            bucket = self._by_user.setdefault(user_id.lower(), {})
            for path in user_dir.glob("*.json"):
                try:
                    loaded = AuditJob.model_validate_json(path.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Skipping corrupt job state file %s: %s", path, exc)
                    continue
                existing = bucket.get(loaded.job_id)
                if existing is None or loaded.updated_at >= existing.updated_at:
                    bucket[loaded.job_id] = loaded
        self._sync_from_gcs_sync(user_id)

    def _should_sync_live_gcs(self) -> bool:
        """True when running in Cloud Run / Vertex AI ReasoningEngine or with a real GCS bucket.

        `LOCAL_PLACEHOLDER_BUCKET` is a name that is never a real bucket (local runs and tests that
        inject `gcs_store`); it only reaches GCS when explicitly running in the cloud.
        """
        if not self._gcs_bucket:
            return False
        if self._gcs_bucket != LOCAL_PLACEHOLDER_BUCKET:
            return True
        return bool(
            os.environ.get("K_SERVICE")
            or os.environ.get("CLOUD_RUN_WORKER_URL")
            or os.environ.get("ENABLE_GCS_STATE_SYNC")
        )

    @staticmethod
    def _obj_name(job: AuditJob) -> str:
        return f"jobs/{_user_bucket_slug(job.user_id)}/{job.job_id}.json"

    @staticmethod
    def job_summary_metadata(job: AuditJob) -> Dict[str, str]:
        """GCS custom metadata (all string values, < 1.2 KB) carrying every column the portal home renders,
        so a cold `/api/portal/home` is served from `objects.list` alone (design §5.4.1, R3-L-03)."""
        planned = (
            job.preflight_report.planned_segments_count
            if job.preflight_report is not None
            else len(job.completed_segments)
        )
        return {
            "state": job.state.value,
            "batch_id": job.batch_id or "",
            "folder_name": (job.folder_name or "")[:120],
            "folder_id": job.folder_id or "",
            "drive_url": job.drive_url or "",
            "report_sheet_url": job.report_sheet_url or "",
            "user_id": job.user_id,
            "created_at": str(job.created_at),
            "updated_at": str(job.updated_at),
            "completed_at": str(job.completed_at or 0.0),
            "planned_segments_count": str(planned),
            "active_model_version": job.active_model_version or "",
            "active_prompt_version": job.active_prompt_version or "",
            "target_prompt_tab": job.target_prompt_tab or "",
            "violations_found": str(job.violations_found),
            "unverified_count": str(job.unverified_count),
            "red_line_count": str(job.red_line_count),
            "counts_split_v2": "1" if job.counts_split_v2 else "0",
            "review_reviewed_count": str(job.review_reviewed_count),
            "review_total_count": str(job.review_total_count),
            "country_code": job.country_code or "",
            "matched_country_folder": (job.matched_country_folder or "")[:80],
            "error_message": (job.error_message or "")[:200],
        }

    @staticmethod
    def summary_from_metadata(name: str, meta: Dict[str, Any]) -> Optional[AuditJob]:
        """Detail-less `AuditJob` built from `items[].metadata` (None when the object predates M5 metadata)."""
        if not isinstance(meta, dict) or not meta.get("state") or not meta.get("user_id"):
            return None

        def _f(key: str, default: float = 0.0) -> float:
            raw = meta.get(key)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default

        def _i(key: str, default: int = 0) -> int:
            raw = meta.get(key)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                return int(float(raw))
            except (TypeError, ValueError):
                return default

        job_id = posixpath_basename(name)[: -len(".json")] if name.endswith(".json") else posixpath_basename(name)
        try:
            summary = AuditJob(
                job_id=job_id,
                user_id=str(meta.get("user_id") or ""),
                folder_id=str(meta.get("folder_id") or ""),
                drive_url=str(meta.get("drive_url") or ""),
                state=str(meta.get("state") or ""),
                batch_id=str(meta.get("batch_id") or ""),
                folder_name=str(meta.get("folder_name") or ""),
                report_sheet_url=str(meta.get("report_sheet_url") or "") or None,
                created_at=_f("created_at"),
                updated_at=_f("updated_at"),
                heartbeat_at=_f("updated_at"),
                completed_at=_f("completed_at"),
                active_model_version=str(meta.get("active_model_version") or ""),
                active_prompt_version=str(meta.get("active_prompt_version") or ""),
                target_prompt_tab=str(meta.get("target_prompt_tab") or ""),
                violations_found=_i("violations_found"),
                unverified_count=_i("unverified_count"),
                red_line_count=_i("red_line_count"),
                counts_split_v2=str(meta.get("counts_split_v2") or "0") == "1",
                review_reviewed_count=_i("review_reviewed_count", -1),
                review_total_count=_i("review_total_count", -1),
                country_code=str(meta.get("country_code") or ""),
                matched_country_folder=str(meta.get("matched_country_folder") or ""),
                error_message=str(meta.get("error_message") or "") or None,
            )
        except Exception as exc:
            logger.debug("Unusable job summary metadata on %s: %s", name, exc)
            return None
        summary._summary_planned_segments = _i("planned_segments_count", 0)
        return summary

    def _multipart_upload_sync(
        self, job: AuditJob, *, if_generation_match: Optional[str] = None
    ) -> tuple[int, Dict[str, Any]]:
        """`uploadType=multipart` POST: part 1 = object resource incl. summary `metadata`, part 2 = job JSON.

        Returns `(http_status, response_doc)`; HTTP errors are returned, not raised."""
        import google.auth
        import google.auth.transport.requests

        obj_name = self._obj_name(job)
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
        creds.refresh(google.auth.transport.requests.Request())
        url = (
            f"https://storage.googleapis.com/upload/storage/v1/b/"
            f"{urllib.parse.quote(self._gcs_bucket, safe='')}/o?uploadType=multipart"
        )
        if if_generation_match is not None:
            url += f"&ifGenerationMatch={urllib.parse.quote(str(if_generation_match), safe='')}"
        boundary = f"cctv_{uuid.uuid4().hex}"
        resource = {
            "name": obj_name,
            "contentType": "application/json",
            "metadata": self.job_summary_metadata(job),
        }
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(resource, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\nContent-Type: application/json\r\n\r\n"
        ).encode("utf-8") + job.model_dump_json(indent=2).encode("utf-8") + f"\r\n--{boundary}--\r\n".encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Authorization", f"Bearer {creds.token}")
        req.add_header("Content-Type", f"multipart/related; boundary={boundary}")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8") or "{}"
                status = int(getattr(resp, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            return int(exc.code), {}
        try:
            doc = json.loads(raw)
        except Exception:
            doc = {}
        return status, doc if isinstance(doc, dict) else {}

    def _upload_gcs_sync(self, job: AuditJob) -> None:
        obj_name = self._obj_name(job)
        payload_str = job.model_dump_json(indent=2)
        if self._gcs_store is not None:
            self._gcs_store[obj_name] = payload_str
            return
        if not self._should_sync_live_gcs():
            return
        try:
            status, uploaded_meta = self._multipart_upload_sync(job)
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            ver_token = self._blob_version_token(uploaded_meta)
            if ver_token:
                self._gcs_blob_versions[obj_name] = ver_token
            else:
                self._gcs_blob_versions.pop(obj_name, None)
        except Exception as exc:
            logger.warning("Non-fatal GCS job state mirror warning for %s: %s", job.job_id, exc)

    def _sync_gcs_prefix_sync(self, prefix: str) -> None:
        import json as _json
        import google.auth
        import google.auth.transport.requests

        if not any(self._by_user.values()):
            self._gcs_blob_versions.clear()

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
        creds.refresh(google.auth.transport.requests.Request())
        items = self._list_gcs_items_sync(prefix, creds.token)

        to_download: List[tuple[str, str]] = []
        for item in items:
            name = item.get("name", "")
            if not name.endswith(".json"):
                continue
            ver_token = self._blob_version_token(item)
            if ver_token and self._gcs_blob_versions.get(name) == ver_token:
                continue
            to_download.append((name, ver_token))

        if not to_download:
            return

        token_str = creds.token
        bucket_quoted = urllib.parse.quote(self._gcs_bucket, safe="")

        def _fetch_one(pair: tuple[str, str]) -> Optional[tuple[str, str, AuditJob]]:
            name, ver_token = pair
            media_url = (
                f"https://storage.googleapis.com/storage/v1/b/"
                f"{bucket_quoted}/o/{urllib.parse.quote(name, safe='')}?alt=media"
            )
            mreq = urllib.request.Request(media_url, method="GET")
            mreq.add_header("Authorization", f"Bearer {token_str}")
            try:
                with urllib.request.urlopen(mreq, timeout=10) as mresp:
                    loaded = AuditJob.model_validate_json(mresp.read().decode("utf-8"))
                return (name, ver_token, loaded)
            except Exception as exc:
                logger.warning("Skipping unreadable/corrupt GCS job blob %s: %s", name, exc)
                return None

        if len(to_download) == 1:
            fetched = [_fetch_one(to_download[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(8, len(to_download))) as pool:
                fetched = list(pool.map(_fetch_one, to_download))

        for res in fetched:
            if res is None:
                continue
            name, ver_token, loaded = res
            bucket = self._by_user.setdefault(loaded.user_id.lower(), {})
            existing = bucket.get(loaded.job_id)
            if existing is None or loaded.updated_at >= existing.updated_at:
                bucket[loaded.job_id] = loaded
            if ver_token:
                self._gcs_blob_versions[name] = ver_token

    def _list_gcs_items_sync(self, prefix: str, token: str) -> List[Dict[str, Any]]:
        """All `objects.list` items under `prefix`, following `nextPageToken` (bounded by GCS_LIST_MAX_PAGES)."""
        items: List[Dict[str, Any]] = []
        page_token = ""
        for _ in range(self.GCS_LIST_MAX_PAGES):
            list_url = (
                f"https://storage.googleapis.com/storage/v1/b/"
                f"{urllib.parse.quote(self._gcs_bucket, safe='')}/o"
                f"?prefix={urllib.parse.quote(prefix, safe='')}&maxResults=1000"
            )
            if page_token:
                list_url += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
            req = urllib.request.Request(list_url, method="GET")
            req.add_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=10) as resp:
                listing = json.loads(resp.read().decode("utf-8") or "{}")
            items.extend(listing.get("items", []) or [])
            page_token = str(listing.get("nextPageToken") or "")
            if not page_token:
                break
        else:
            logger.warning("GCS listing of %s truncated after %d pages", prefix, self.GCS_LIST_MAX_PAGES)
        return items

    def _sync_from_gcs_sync(self, user_id: str) -> None:
        prefix = f"jobs/{_user_bucket_slug(user_id)}/"
        bucket = self._by_user.setdefault(user_id.lower(), {})
        if self._gcs_store is not None:
            for key, raw_json in list(self._gcs_store.items()):
                if key.startswith(prefix) and key.endswith(".json"):
                    try:
                        loaded = AuditJob.model_validate_json(raw_json)
                        existing = bucket.get(loaded.job_id)
                        if existing is None or loaded.updated_at >= existing.updated_at:
                            bucket[loaded.job_id] = loaded
                    except Exception as exc:
                        logger.warning("Skipping corrupt in-memory GCS state %s: %s", key, exc)
            return
        if not self._should_sync_live_gcs():
            return
        try:
            if not bucket:
                for k in [k for k in self._gcs_blob_versions if k.startswith(prefix)]:
                    self._gcs_blob_versions.pop(k, None)
            self._sync_gcs_prefix_sync(prefix)
        except Exception as exc:
            logger.warning("Non-fatal GCS job state sync warning for %s: %s", user_id, exc)

    async def save(self, job: AuditJob) -> AuditJob:
        if not job.user_id:
            raise ValueError("user_id (supervisor email) is required for tenant isolation")
        now = time.time()
        updates_dict: Dict[str, float] = {"updated_at": now, "heartbeat_at": now}
        if job.is_terminal and not getattr(job, "completed_at", 0.0):
            updates_dict["completed_at"] = now
        elif not job.is_terminal and getattr(job, "completed_at", 0.0):
            updates_dict["completed_at"] = 0.0
        updated = job.model_copy(update=updates_dict)
        user_bucket = self._by_user.setdefault(job.user_id.lower(), {})
        user_bucket[updated.job_id] = updated
        if len(user_bucket) > self.MAX_JOBS_PER_USER:
            terminal = sorted(
                (j for j in user_bucket.values() if j.is_terminal),
                key=lambda j: j.updated_at,
            )
            while len(user_bucket) > self.MAX_JOBS_PER_USER and terminal:
                oldest = terminal.pop(0)
                user_bucket.pop(oldest.job_id, None)
                # Drop the cached blob version too: otherwise a later sync sees an "unchanged" version and
                # never re-downloads the evicted job, making it vanish permanently from this process.
                self._gcs_blob_versions.pop(self._obj_name(oldest), None)
        await asyncio.to_thread(self._write_local, updated)
        if self._gcs_store is not None or self._should_sync_live_gcs():
            await asyncio.to_thread(self._upload_gcs_sync, updated)
        return updated

    # ------------------------------------------------------------------
    # M5 (design §1.2.2): conditional-write primitives (fencing / CAS)
    # ------------------------------------------------------------------

    @staticmethod
    def _local_generation_token(job: Optional[AuditJob]) -> Optional[str]:
        """Generation token of the local / in-memory backends: the persisted `updated_at` (every write bumps it)."""
        return None if job is None else repr(float(job.updated_at))

    def _read_persisted_sync(self, user_id: str, job_id: str) -> tuple[Optional[AuditJob], Optional[str]]:
        obj_name = f"jobs/{_user_bucket_slug(user_id)}/{job_id}.json"
        if self._gcs_store is None and self._should_sync_live_gcs():
            import google.auth
            import google.auth.transport.requests

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
            creds.refresh(google.auth.transport.requests.Request())
            base = (
                f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(self._gcs_bucket, safe='')}"
                f"/o/{urllib.parse.quote(obj_name, safe='')}"
            )
            req = urllib.request.Request(base, method="GET")
            req.add_header("Authorization", f"Bearer {creds.token}")
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    meta = json.loads(resp.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None, "0"
                raise
            gen = str(meta.get("generation") or "")
            mreq = urllib.request.Request(f"{base}?alt=media&generation={urllib.parse.quote(gen, safe='')}", method="GET")
            mreq.add_header("Authorization", f"Bearer {creds.token}")
            with urllib.request.urlopen(mreq, timeout=10) as mresp:
                loaded = AuditJob.model_validate_json(mresp.read().decode("utf-8"))
            bucket = self._by_user.setdefault(loaded.user_id.lower(), {})
            bucket[loaded.job_id] = loaded
            ver_token = self._blob_version_token(meta)
            if ver_token:
                self._gcs_blob_versions[obj_name] = ver_token
            return loaded, gen
        loaded: Optional[AuditJob] = None
        if self._gcs_store is not None and obj_name in self._gcs_store:
            try:
                loaded = AuditJob.model_validate_json(self._gcs_store[obj_name])
            except Exception:
                loaded = None
        user_dir = self._local_user_dir(user_id)
        if user_dir is not None:
            path = user_dir / f"{job_id}.json"
            if path.exists():
                try:
                    disk = AuditJob.model_validate_json(path.read_text(encoding="utf-8"))
                    if loaded is None or disk.updated_at >= loaded.updated_at:
                        loaded = disk
                except Exception as exc:
                    logger.warning("Corrupt job state file %s: %s", path, exc)
        if loaded is None:
            loaded = self._by_user.get(user_id.lower(), {}).get(job_id)
        if loaded is not None:
            self._by_user.setdefault(user_id.lower(), {})[job_id] = loaded
        return loaded, self._local_generation_token(loaded)

    async def get_with_generation(self, user_id: str, job_id: str) -> tuple[Optional[AuditJob], Optional[str]]:
        """Fresh persisted read of one job plus its generation token for `save_cas` (None, None if missing)."""
        if not user_id or not job_id:
            return None, None
        job, gen = await asyncio.to_thread(self._read_persisted_sync, user_id, job_id)
        if job is None:
            return None, None
        return job, gen

    def _save_cas_sync(
        self, job: AuditJob, expected_generation: Optional[str], touch_heartbeat: bool
    ) -> tuple[bool, Optional[AuditJob], Optional[str]]:
        now = time.time()
        updates: Dict[str, Any] = {"updated_at": max(now, float(job.updated_at) + 1e-6)}
        if touch_heartbeat:
            updates["heartbeat_at"] = now
        if job.is_terminal and not job.completed_at:
            updates["completed_at"] = now
        elif not job.is_terminal and job.completed_at:
            updates["completed_at"] = 0.0
        updated = job.model_copy(update=updates)
        obj_name = self._obj_name(updated)
        if self._gcs_store is None and self._should_sync_live_gcs():
            status, doc = self._multipart_upload_sync(updated, if_generation_match=expected_generation)
            if status == 412:
                return False, None, None
            if status >= 400:
                raise RuntimeError(f"GCS CAS upload of {obj_name} failed (HTTP {status})")
            self._by_user.setdefault(updated.user_id.lower(), {})[updated.job_id] = updated
            ver_token = self._blob_version_token(doc)
            if ver_token:
                self._gcs_blob_versions[obj_name] = ver_token
            self._write_local(updated)
            return True, updated, str(doc.get("generation") or "") or None
        with self._cas_lock:
            current, cur_gen = self._read_persisted_sync(updated.user_id, updated.job_id)
            if expected_generation is not None:
                if expected_generation == "0":
                    if current is not None:
                        return False, None, None
                elif cur_gen != expected_generation:
                    return False, None, None
            self._by_user.setdefault(updated.user_id.lower(), {})[updated.job_id] = updated
            self._write_local(updated)
            if self._gcs_store is not None:
                self._gcs_store[obj_name] = updated.model_dump_json(indent=2)
            return True, updated, self._local_generation_token(updated)

    async def save_cas(
        self, job: AuditJob, *, expected_generation: Optional[str], touch_heartbeat: bool = False
    ) -> tuple[bool, Optional[AuditJob], Optional[str]]:
        """Conditional write: succeeds only if the persisted generation still equals `expected_generation`
        (`"0"` = must not exist, `None` = unconditional). Returns `(ok, saved_job, new_generation)`.

        Unlike `save()`, `heartbeat_at` is only refreshed with `touch_heartbeat=True` (the container's own
        claim / intra-slice heartbeat): dispatchers, reconcilers and review counters never forge liveness."""
        if not job.user_id:
            raise ValueError("user_id (supervisor email) is required for tenant isolation")
        return await asyncio.to_thread(self._save_cas_sync, job, expected_generation, touch_heartbeat)

    # ------------------------------------------------------------------
    # M5 (design §5.4.1): portal-home summary channel
    # ------------------------------------------------------------------

    def _list_all_job_summaries_sync(self, limit: int) -> List[AuditJob]:
        if self._gcs_store is not None or not self._should_sync_live_gcs():
            self._sync_all_jobs_sync()
            merged = [j for b in self._by_user.values() for j in b.values()]
        else:
            import google.auth
            import google.auth.transport.requests

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
            creds.refresh(google.auth.transport.requests.Request())
            items = self._list_gcs_items_sync("jobs/", creds.token)
            legacy: List[Dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for item in items:
                name = str(item.get("name") or "")
                if not name.endswith(".json"):
                    continue
                ver_token = self._blob_version_token(item)
                summary = self.summary_from_metadata(name, item.get("metadata") or {})
                if summary is None:
                    legacy.append(item)
                    continue
                seen.add((summary.user_id.lower(), summary.job_id))
                if ver_token and self._summary_blob_versions.get(name) == ver_token:
                    continue
                self._summaries_by_user.setdefault(summary.user_id.lower(), {})[summary.job_id] = summary
                if ver_token:
                    self._summary_blob_versions[name] = ver_token
            if legacy:
                # Objects written before M5 carry no summary metadata: download ONLY those (unchanged versions
                # skipped) into the summary channel -- `_by_user` / `_gcs_blob_versions` stay untouched.
                for name, loaded in self._download_legacy_summaries_sync(legacy, creds.token):
                    seen.add((loaded.user_id.lower(), loaded.job_id))
                    self._summaries_by_user.setdefault(loaded.user_id.lower(), {})[loaded.job_id] = loaded
                for item in legacy:
                    nm = str(item.get("name") or "")
                    cached = self._summary_legacy_index.get(nm)
                    if cached is not None:
                        seen.add(cached)
            merged = [
                j for uid, b in self._summaries_by_user.items() for jid, j in b.items() if (uid, jid) in seen
            ]
        merged.sort(key=lambda j: (j.created_at, j.updated_at), reverse=True)
        return merged[:limit]

    def _download_legacy_summaries_sync(
        self, items: List[Dict[str, Any]], token: str
    ) -> List[tuple[str, AuditJob]]:
        bucket_quoted = urllib.parse.quote(self._gcs_bucket, safe="")
        todo: List[tuple[str, str]] = []
        for item in items:
            name = str(item.get("name") or "")
            ver = self._blob_version_token(item)
            if ver and self._summary_blob_versions.get(name) == ver:
                continue
            todo.append((name, ver))

        def _fetch(pair: tuple[str, str]) -> Optional[tuple[str, str, AuditJob]]:
            name, ver = pair
            req = urllib.request.Request(
                f"https://storage.googleapis.com/storage/v1/b/{bucket_quoted}/o/{urllib.parse.quote(name, safe='')}?alt=media",
                method="GET",
            )
            req.add_header("Authorization", f"Bearer {token}")
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return name, ver, AuditJob.model_validate_json(resp.read().decode("utf-8"))
            except Exception as exc:
                logger.warning("Skipping unreadable legacy job blob %s: %s", name, exc)
                return None

        if not todo:
            return []
        if len(todo) == 1:
            fetched = [_fetch(todo[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
                fetched = list(pool.map(_fetch, todo))
        out: List[tuple[str, AuditJob]] = []
        for res in fetched:
            if res is None:
                continue
            name, ver, loaded = res
            if ver:
                self._summary_blob_versions[name] = ver
            self._summary_legacy_index[name] = (loaded.user_id.lower(), loaded.job_id)
            out.append((name, loaded))
        return out

    async def list_all_job_summaries(self, limit: int = 2500) -> List[AuditJob]:
        """Newest-first job summaries for the portal home (live GCS: built from `objects.list` metadata only,
        zero per-job downloads). Summaries never enter `_by_user` / `_gcs_blob_versions`, so `get()` and
        `save_cas()` always operate on the complete JSON (checkpoints, preflight report)."""
        return await asyncio.to_thread(self._list_all_job_summaries_sync, int(limit))

    async def get(self, user_id: str, job_id: str) -> Optional[AuditJob]:
        """Strictly scoped by `user_id` — supervisor A can never query supervisor B's job."""
        if not user_id or not job_id:
            return None
        await asyncio.to_thread(self._sync_from_local, user_id)
        return self._by_user.get(user_id.lower(), {}).get(job_id)

    async def get_by_job_id(self, job_id: str, user_id: str = "") -> Optional[AuditJob]:
        """Resolves an `AuditJob` by `job_id` (using `user_id` when supplied, or scanning tenant buckets)."""
        clean_id = (job_id or "").strip()
        if not clean_id:
            return None
        clean_user = (user_id or "").strip()
        if clean_user:
            found = await self.get(clean_user, clean_id)
            if found is not None:
                return found
        await asyncio.to_thread(self._sync_all_jobs_sync)
        for bucket in self._by_user.values():
            if clean_id in bucket:
                return bucket[clean_id]
        return None

    async def latest_for_session(self, user_id: str, session_id: str) -> Optional[AuditJob]:
        """Newest job (by creation) created in `session_id`; None for a missing/placeholder session.

        Ordered by `created_at`, not `updated_at`: a running job's heartbeat keeps bumping
        `updated_at`, which must not let an older job shadow the one the user just preflighted.
        """
        sid = _normalize_session_id(session_id)
        if not user_id or not sid:
            return None
        await asyncio.to_thread(self._sync_from_local, user_id)
        matches = [j for j in self._by_user.get(user_id.lower(), {}).values() if j.session_id == sid]
        if not matches:
            return None
        matches.sort(key=lambda j: (j.created_at, j.updated_at), reverse=True)
        return matches[0]

    async def latest_ready_job(self, user_id: str, session_id: str = "") -> Optional[AuditJob]:
        """Most recent `READY` job awaiting confirmation for `user_id`.

        With a real `session_id` that already owns jobs, only that session's jobs are considered
        (never another concurrent session's READY job). The user-wide fallback applies only when
        the session is missing/placeholder or has created no job of its own.
        """
        sid = _normalize_session_id(session_id)
        await asyncio.to_thread(self._sync_from_local, user_id)
        user_jobs = list(self._by_user.get(user_id.lower(), {}).values())
        if sid:
            session_jobs = [j for j in user_jobs if j.session_id == sid]
            if session_jobs:
                ready = [j for j in session_jobs if j.state == JobState.READY]
                if not ready:
                    return None
                ready.sort(key=lambda j: (j.created_at, j.updated_at), reverse=True)
                return ready[0]
        ready_jobs = [j for j in user_jobs if j.state == JobState.READY]
        if not ready_jobs:
            return None
        ready_jobs.sort(key=lambda j: j.updated_at, reverse=True)
        return ready_jobs[0]

    async def list_for_user(self, user_id: str, limit: int = 10) -> List[AuditJob]:
        """Newest-updated jobs of one tenant (one sync; the 60-store workbench calls it with limit=2500)."""
        await asyncio.to_thread(self._sync_from_local, user_id)
        user_jobs = list(self._by_user.get(user_id.lower(), {}).values())
        user_jobs.sort(key=lambda j: j.updated_at, reverse=True)
        return user_jobs[:limit]

    async def list_all_jobs(self, limit: int = 200) -> List[AuditJob]:
        """Returns all jobs across all tenants sorted by `created_at` descending (newest first)."""
        await asyncio.to_thread(self._sync_all_jobs_sync)
        all_jobs: List[AuditJob] = []
        for bucket in self._by_user.values():
            all_jobs.extend(bucket.values())
        all_jobs.sort(key=lambda j: (j.created_at, j.updated_at), reverse=True)
        return all_jobs[:limit]

    def active_running_count(self) -> int:
        """Returns the number of jobs currently in RUNNING or non-stale PROBING state across all tenants."""
        now_ts = time.time()
        count = 0
        for bucket in self._by_user.values():
            for job in bucket.values():
                if job.state == JobState.RUNNING:
                    count += 1
                elif job.state == JobState.PROBING and (now_ts - job.updated_at) <= 60.0:
                    count += 1
        return count

    def _sync_all_jobs_sync(self) -> None:
        """Synchronizes all tenant jobs from local disk and GCS (`jobs/*/*.json`) for unattended watchdog sweeps."""
        if self._state_dir is not None and self._state_dir.exists():
            for path in self._state_dir.glob("*/*.json"):
                try:
                    loaded = AuditJob.model_validate_json(path.read_text(encoding="utf-8"))
                    bucket = self._by_user.setdefault(loaded.user_id.lower(), {})
                    existing = bucket.get(loaded.job_id)
                    if existing is None or loaded.updated_at >= existing.updated_at:
                        bucket[loaded.job_id] = loaded
                except Exception as exc:
                    logger.warning("Skipping corrupt local job file %s: %s", path, exc)

        if self._gcs_store is not None:
            for key, raw_json in list(self._gcs_store.items()):
                if key.startswith("jobs/") and key.endswith(".json"):
                    try:
                        loaded = AuditJob.model_validate_json(raw_json)
                        bucket = self._by_user.setdefault(loaded.user_id.lower(), {})
                        existing = bucket.get(loaded.job_id)
                        if existing is None or loaded.updated_at >= existing.updated_at:
                            bucket[loaded.job_id] = loaded
                    except Exception as exc:
                        logger.warning("Skipping corrupt in-memory GCS state %s: %s", key, exc)
            return

        if not self._should_sync_live_gcs():
            return
        try:
            self._sync_gcs_prefix_sync("jobs/")
        except Exception as exc:
            logger.warning("Non-fatal GCS global watchdog sweep sync warning: %s", exc)

    async def touch_heartbeat(self, user_id: str, job_id: str) -> Optional[AuditJob]:
        """Refreshes `heartbeat_at` and `updated_at` in GCS while a long 30-min slice is actively running."""
        job = await self.get(user_id, job_id)
        if job is None or job.state != JobState.RUNNING:
            return job
        return await self.save(job)

    async def list_recoverable_jobs(
        self,
        *,
        stale_timeout_sec: float = 180.0,
        max_auto_resumes: int = 3,
        now: Optional[float] = None,
    ) -> List[AuditJob]:
        """Finds all jobs across all tenants whose Tier-2 worker crashed (`FAILED` or stale `RUNNING` heartbeat)
        so the unattended Watchdog (`Cloud Scheduler` / Tier-1 background loop) can auto-resume them without
        waiting for the user to return to GE chat.
        """
        await asyncio.to_thread(self._sync_all_jobs_sync)
        current_ts = now if now is not None else time.time()
        recoverable: List[AuditJob] = []
        for bucket in self._by_user.values():
            for job in bucket.values():
                if getattr(job, "execution_backend", "") == "cloud_run_job":
                    # Cloud Run Jobs have native 24h timeout and task retry; never pull into 60m HTTP Service watchdog.
                    continue
                if job.resume_count >= max_auto_resumes:
                    continue
                if job.needs_operator_fix:
                    continue
                if job.state == JobState.QUEUED:
                    # Waiting for a scheduled concurrency slot: owned by the scheduled-batch reconciler only.
                    continue
                is_stale_running = (
                    job.state == JobState.RUNNING
                    and (current_ts - job.heartbeat_at) > stale_timeout_sec
                )
                is_crashed_failed = job.state == JobState.FAILED
                if is_stale_running or is_crashed_failed:
                    recoverable.append(job)
        recoverable.sort(key=lambda j: j.updated_at)
        return recoverable[:1]

