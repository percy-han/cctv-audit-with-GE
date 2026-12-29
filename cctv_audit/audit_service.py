"""Orchestrator Service (`audit_service.py`, adapted from `percy-han/cctv-audit/cctv_audit/audit_service.py`).

Implements the two-step controlled workflow required by Gemini Enterprise's 602s/900s timeout limits:
1. `preflight(user_id, drive_url, session_id)` -> Calls `VideoIngestor.inspect_drive_videos`.
   If any video is `< 720P`, transitions job to `REJECTED` (0 token spend).
   If all pass `>= 720P`, transitions job to `READY` and returns the preflight summary for confirmation.
2. `start_audit(user_id, job_id)` -> Detaches execution into a background task (or Cloud Tasks),
   immediately returning the running `AuditJob` so GE never times out.
   The background worker loads `[Tab 0]` `Active_Prompt_Version` & `Active_Model_Version` from
   Google Sheets (`PromptManager`), slices/strips audio (`VideoIngestor`), runs `AgenticAuditor`
   with 100-word cross-segment state relay, and writes the in-folder `Evidence/` clips and
   Dual-Tab Google Sheet (`WorkspaceReporter`).
3. `get_status(user_id, job_id)` -> Returns live job progress or the completed Google Sheet URL.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
import shutil
import time
from typing import Any, Dict, List, Optional, Sequence, Set

from .agentic_auditor import (
    CROSS_VIDEO_ADJACENT_OSD_SEC,
    FRAMEABLE,
    PRIOR_TAIL_SEC,
    AgenticAuditor,
    ClipWindow,
    Finding,
    ResolvedPriorState,
    Status,
    TokenLedgerRow,
    UnclosedCarryoverState,
    aggregate_video_findings_by_rule,
    is_aggregated_finding,
    _osd_seconds,
    _rule_key,
    apply_clip_window,
    build_evidence_clip_filename,
    compute_cross_video_fallback_window,
    compute_cross_video_stitch_window,
    compute_single_video_clip_window,
    consolidate_intra_video_findings,
    max_clip_duration_for_rule,
    cut_continuous_clip,
    deduplicate_overlapping_findings,
    extract_video_tail,
    mmss_to_seconds,
    osd_clock_plus_seconds,
    osd_clocks_contiguous,
    probe_media_duration_sec,
    rule_merge_window_map,
    seconds_to_mmss,
    serialize_carryover_payload,
    split_violation_counts,
    stitch_cross_video_clip,
    supersede_prior_unverified,
)
from .config import config
from .gcp import WorkspaceConfigError, gemini_timeout_ms_for_slice
from .gcs_gateway import build_source_video_url, safe_storage_id_slug
from .jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from .prompt_manager import (
    MasterSheetConfigError,
    MasterSheetUnavailableError,
    PromptManager,
    PromptModelConfig,
    TAB4_SPOT_CHECK_TITLE,
    apply_country_override_to_prompt_config,
    gcs_uri_ancestor_names,
    resolve_overrides,
)
from .gcs_uri import is_gcs_target
from .video_ingestor import (
    InspectFolderResponse,
    VideoIngestor,
    VideoMetadataItem,
    VideoSliceSegment,
    calculate_sliding_windows,
    extract_drive_id,
)
from .second_check import SecondChecker, SliceRef, second_check_model
from .workspace_reporter import EVIDENCE_SUBFOLDER_NAME, WorkspaceReporter

logger = logging.getLogger("cctv_audit.service")

HEARTBEAT_INTERVAL_SEC: float = 30.0
STALE_WORKER_HEARTBEAT_SEC: float = 180.0
MAX_AUTO_RESUMES: int = 3
SLICE_STALL_TIMEOUT_SEC: float = 1920.0  # source download + FFmpeg slicing only (not Gemini calls)
CLEANUP_TIMEOUT_SEC: float = 30.0


def _slice_stall_timeout_sec(slice_duration_sec: float = 0.0) -> float:
    """In-container watchdog timeout for `analyze_segment`: the slice's Gemini timeout
    (`gcp.gemini_timeout_ms_for_slice`: 2.5 x slice length, at least `config.gemini_timeout_ms`)
    plus 120s headroom (for 20s evidence clip cutting) so the container watchdog never kills an
    in-flight Gemini call before the SDK HTTP timeout (5-min slice: 750s -> 870s; 10-min: 1620s).
    """
    return max(600.0, gemini_timeout_ms_for_slice(slice_duration_sec) / 1000.0 + 120.0)


def _rule_key_of(rule_id: str) -> str:
    return _rule_key(rule_id)


def _checkpoint_end_osd(ckpt: SegmentCheckpoint) -> str:
    """End-of-slice OSD clock = calibrated start + slice length ('' when the start is unreadable)."""
    start = getattr(ckpt, "calibrated_wall_clock_start", "") or ""
    if not start:
        return ""
    return osd_clock_plus_seconds(start, float(getattr(ckpt, "slice_duration_sec", 0.0) or 0.0))


def _carryover_from_checkpoint(ckpt: SegmentCheckpoint) -> str:
    """Next-slice carryover payload (summary + structured states + end OSD) rebuilt from a checkpoint."""
    return serialize_carryover_payload(
        ckpt.carryover_state_summary, ckpt.unclosed_states, _checkpoint_end_osd(ckpt)
    )


@dataclass
class _SliceEntry:
    """One inferred slice in processing order (input of the cross-slice Filter 3 pass)."""

    filename: str
    ckpt: SegmentCheckpoint
    findings: List[Finding] = field(default_factory=list)
    resolved_prior_states: List[ResolvedPriorState] = field(default_factory=list)
    # True when this slice's video already ran intra-video Filter 3 + dedup + Plan A aggregation
    # before its clips were cut (so the report-time pass must not close its intra-video pairs again).
    intra_video_closed: bool = False

    def __post_init__(self) -> None:
        self.findings = list(self.ckpt.findings)
        self.resolved_prior_states = list(getattr(self.ckpt, "resolved_prior_states", []) or [])


def _supersede_adjacent_slices(entries: Sequence[_SliceEntry], *, skip_closed_same_video: bool = False) -> int:
    """Filter 3 (R13-M-04 ④): 1-to-1 closure of each slice's truncated UNVERIFIED rows by the NEXT
    slice's confirmed origin rows or COMPLIANT `resolved_prior_states` (contiguous OSD clocks only).

    With `skip_closed_same_video`, a pair of slices of one video already closed before its clips were
    cut (`intra_video_closed`) is skipped, so a 1-to-1 closure never fires twice.
    """
    removed_total = 0
    for pos in range(1, len(entries)):
        prev_e, cur_e = entries[pos - 1], entries[pos]
        if skip_closed_same_video:
            same_video = prev_e.ckpt.file_id == cur_e.ckpt.file_id
            if same_video and prev_e.intra_video_closed and cur_e.intra_video_closed:
                continue
            if not same_video and getattr(cur_e.ckpt, "prior_video_closed", False):
                continue  # closed pre-aggregation against this video's raw origin rows
        prev_ckpt, cur_ckpt = prev_e.ckpt, cur_e.ckpt
        if not osd_clocks_contiguous(_checkpoint_end_osd(prev_ckpt), cur_ckpt.calibrated_wall_clock_start):
            continue  # non-contiguous footage never closes the previous slice's UNVERIFIED
        kept_prev, removed = supersede_prior_unverified(
            prev_e.findings,
            cur_e.findings,
            cur_e.resolved_prior_states,
            current_wall_clock_start=cur_ckpt.calibrated_wall_clock_start,
        )
        if removed:
            prev_e.findings = kept_prev
            removed_total += removed
    return removed_total


@dataclass
class _PriorVideoContext:
    """What a cross-video stitch needs from the previous video (F-24): its <=60s tail and last slice."""

    filename: str
    file_id: str
    duration_sec: float
    tail_path: Optional[Path]
    tail_start_sec: float
    last_slice: Optional[SegmentCheckpoint]
    first_clock: str = ""


@dataclass
class _ClipContext:
    job_id: str
    video_item: VideoMetadataItem
    vid_idx: int
    source_path: Optional[Path]
    source_duration_sec: float
    evidence_dir: Path
    work_dir: Path
    evidence_subfolder_id: Optional[str]
    prev_video: Optional[_PriorVideoContext]


def _matching_unclosed_state(
    finding: Finding, states: List[UnclosedCarryoverState]
) -> Optional[UnclosedCarryoverState]:
    key = _rule_key(finding.rule_id)
    for s in states or []:
        if _rule_key(s.rule_id) == key:
            return s
    return None


def _videos_adjacent(prev: _PriorVideoContext, curr_clock: str) -> bool:
    """OSD continuity between two consecutive videos (<= 120s gap); unknown clocks count as adjacent."""
    prev_sec, curr_sec = _osd_seconds(prev.first_clock), _osd_seconds(curr_clock)
    if prev_sec is None or curr_sec is None:
        return True
    prev_end = (prev_sec + int(round(prev.duration_sec))) % 86_400
    gap = abs(curr_sec - prev_end)
    return min(gap, 86_400 - gap) <= CROSS_VIDEO_ADJACENT_OSD_SEC


def _download_gcs_object_to_path(gcs_uri: str, dest: Path, timeout_sec: float = 300.0) -> bool:
    """Streams one GCS object (e.g. a checkpointed slice) to `dest` via the JSON API (blocking)."""
    import shutil as _shutil
    import urllib.parse
    import urllib.request

    import google.auth
    import google.auth.transport.requests

    from .gcs_gateway import parse_gcs_uri

    bucket, obj = parse_gcs_uri(gcs_uri)
    if not bucket or not obj:
        return False
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
    creds.refresh(google.auth.transport.requests.Request())
    url = (
        f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(bucket, safe='')}"
        f"/o/{urllib.parse.quote(obj, safe='')}?alt=media"
    )
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {creds.token}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp, dest.open("wb") as out:
        _shutil.copyfileobj(resp, out)
    return dest.exists() and dest.stat().st_size > 0


class AuditService:
    """Stateless orchestrator tying together Ingestor, PromptManager, Auditor, and WorkspaceReporter."""

    _slice_stall_timeout_sec = staticmethod(_slice_stall_timeout_sec)

    def __init__(
        self,
        *,
        job_store: Optional[UserScopedJobStore] = None,
        ingestor: Optional[VideoIngestor] = None,
        prompt_manager: Optional[PromptManager] = None,
        auditor: Optional[AgenticAuditor] = None,
        reporter: Optional[WorkspaceReporter] = None,
        second_checker: Optional[SecondChecker] = None,
    ) -> None:
        self.jobs = job_store or UserScopedJobStore()
        self.ingestor = ingestor or VideoIngestor()
        self.prompt_manager = prompt_manager or PromptManager()
        self.auditor = auditor or AgenticAuditor()
        self.second_checker = second_checker or SecondChecker()
        self.reporter = reporter or WorkspaceReporter()
        self._background_tasks: Set[asyncio.Task] = set()
        self._warmup_tasks: Set[asyncio.Task] = set()
        self._in_flight_jobs: Set[str] = set()

    async def _warm_prompt_config_quietly(self, folder_id: str = "", target_prompt_tab: str = "") -> None:
        """Pre-warms the PromptManager Sheet TTL cache in the background after preflight
        so the subsequent `confirm` turn (`start_audit`) hits memory in <1ms without
        adding any latency to the `inspect` turn response.
        """
        try:
            sop_src = config.effective_sop_source(folder_id)
            if (target_prompt_tab or "").strip():
                await self.prompt_manager.load_config_for_tab(
                    target_prompt_tab.strip(),
                    sheet_id=sop_src,
                    probe_model=True,
                )
            else:
                await self.prompt_manager.load_active_config(sheet_id=sop_src)
        except (asyncio.CancelledError, Exception) as exc:
            logger.debug("Background prompt config warm-up skipped/cancelled: %s", exc)

    def _schedule_prompt_config_warmup(self, folder_id: str = "", target_prompt_tab: str = "") -> asyncio.Task:
        task = asyncio.create_task(self._warm_prompt_config_quietly(folder_id, target_prompt_tab))
        self._warmup_tasks.add(task)
        task.add_done_callback(self._warmup_tasks.discard)
        return task

    async def _load_prompt_config_for_job(
        self, job: AuditJob, *, probe_model: bool = True
    ) -> PromptModelConfig:
        """Loads either the active master config (`Tab0`) or the explicit spot-check tab (`Tab4_专项测试表`)."""
        sop_src = config.effective_sop_source(job.folder_id)
        tab_override = (job.target_prompt_tab or "").strip()
        if tab_override:
            cfg = await self.prompt_manager.load_config_for_tab(
                tab_override,
                sheet_id=sop_src,
                probe_model=probe_model,
            )
            rule_ids = [r.rule_id for r in cfg.rules]
            rule_label = ",".join(rule_ids[:6]) + ("..." if len(rule_ids) > 6 else "")
            version_tag = f"{tab_override}[{rule_label}]" if rule_label else tab_override
            return cfg.model_copy(update={"active_prompt_version": version_tag})
        base_cfg = await self.prompt_manager.load_active_config(sheet_id=sop_src)
        return await self._apply_country_profile(job, base_cfg, sop_src)

    async def _resolve_job_ancestry(self, job: AuditJob) -> tuple[List[str], bool]:
        """Leaf-first folder names of the job's store folder (design §4.2): persisted scheduled-discovery
        ancestry when present, `gs://` `/` segments, else the gateway's cached Drive parent walk."""
        if job.ancestor_names:
            return list(job.ancestor_names), bool(job.ancestor_boundary_reached)
        folder_id = job.folder_id or ""
        if is_gcs_target(folder_id):
            return gcs_uri_ancestor_names(folder_id), False
        gateway = self.reporter._gateway
        resolver = getattr(gateway, "resolve_folder_ancestry", None) if gateway is not None else None
        if not callable(resolver):
            return ([job.folder_name] if job.folder_name else []), True
        try:
            names, boundary = await asyncio.wait_for(resolver(folder_id, max_depth=8), timeout=30.0)
        except Exception as exc:
            logger.warning("Folder ancestry for job %s unavailable: %s", job.job_id, exc)
            return ([job.folder_name] if job.folder_name else []), True
        return list(names or []), bool(boundary)

    async def _apply_country_profile(
        self, job: AuditJob, base_cfg: PromptModelConfig, sop_src: str
    ) -> PromptModelConfig:
        """Overlays the matching `Tab5_Country_Overrides` profile (if any) onto the active config.

        Test doubles without `load_country_overrides` keep the global baseline (R13-L-06)."""
        loader = getattr(self.prompt_manager, "load_country_overrides", None)
        if not callable(loader):
            return base_cfg
        try:
            profiles = await loader(sop_src)
        except Exception as exc:
            logger.warning("Country overrides unavailable for job %s: %s", job.job_id, exc)
            return base_cfg
        if not profiles or not any(getattr(p, "enabled", False) for p in profiles):
            return base_cfg
        names, boundary = await self._resolve_job_ancestry(job)
        profile, matched, note = resolve_overrides(names, profiles)
        if profile is None:
            if not note and boundary:
                note = "DEFAULT (ancestor boundary reached)"
            return apply_country_override_to_prompt_config(base_cfg, None, match_note=note)
        if not note and boundary:
            note = "ancestor boundary reached"
        logger.info(
            "Job %s matched country profile %s via folder %r (ancestry=%s)",
            job.job_id,
            profile.country_code,
            matched,
            names,
        )
        return apply_country_override_to_prompt_config(
            base_cfg, profile, matched_folder=matched, match_note=note
        )

    async def _load_prompt_config_or_fail_job(
        self, job: AuditJob, *, is_restart: bool = False, probe_model: bool = True
    ) -> PromptModelConfig:
        """`_load_prompt_config_for_job`, persisting a terminal FAILED job before re-raising when the Master
        SOP source cannot be loaded (design §2.2.2 rows 4/7).

        A configuration error (`MasterSheetConfigError`) sets `needs_operator_fix=True` so the watchdog never
        retries it; a transient outage counts as one resume so `MAX_AUTO_RESUMES` bounds the retries. The
        exception is re-raised so callers never report the audit as started.
        """
        try:
            return await self._load_prompt_config_for_job(job, probe_model=probe_model)
        except MasterSheetUnavailableError as exc:
            is_cfg_err = isinstance(exc, MasterSheetConfigError) or bool(getattr(exc, "is_config_error", False))
            failed = job.model_copy(
                update={
                    "state": JobState.FAILED,
                    "completed_at": time.time(),
                    "error_message": str(exc)[:500],
                    "needs_operator_fix": is_cfg_err,
                    "resume_count": job.resume_count + (1 if is_restart else 0),
                }
            )
            try:
                await self.jobs.save(failed)
            except Exception as save_exc:  # never mask the root cause
                logger.error("Could not persist FAILED state for job %s: %s", job.job_id, save_exc)
            logger.error(
                "Master SOP source unavailable for job %s (config_error=%s): %s", job.job_id, is_cfg_err, exc
            )
            raise
    async def preflight(
        self,
        *,
        user_id: str,
        drive_url: str,
        session_id: str = "",
        preloaded_items: Optional[List[VideoMetadataItem]] = None,
        target_prompt_tab: str = "",
    ) -> AuditJob:
        """Step 1 (`/inspect`): Runs `< 720P` resolution check in `< 3s` (zero token estimation)."""
        folder_id = extract_drive_id(drive_url)
        cleaned_tab = (target_prompt_tab or "").strip()
        job = AuditJob(
            user_id=user_id,
            session_id=session_id,
            folder_id=folder_id,
            drive_url=drive_url,
            state=JobState.PROBING,
            target_prompt_tab=cleaned_tab,
        )
        await self.jobs.save(job)

        setup_res = await self._workspace_setup_problem_with_name(folder_id)
        # Defensive: an adapter / double answering None (or a bare string) means "no setup problem detected".
        if isinstance(setup_res, (tuple, list)) and len(setup_res) == 2:
            setup_problem, detected_folder_name = str(setup_res[0] or ""), str(setup_res[1] or "")
        else:
            setup_problem, detected_folder_name = (str(setup_res) if isinstance(setup_res, str) else ""), ""
        if setup_problem:
            rejected = InspectFolderResponse(
                folder_id=folder_id,
                passed=False,
                total_videos=0,
                total_duration_sec=0.0,
                planned_segments_count=0,
                estimated_tokens=0,
                estimated_cost_usd=0.0,
                estimated_minutes=0.0,
                rejected_videos=[],
                videos=[],
                message_to_user=(
                    f"❌ Preflight failed (Preflight ID `{job.job_id}`, 0 Tokens consumed): {setup_problem}\n"
                    "• Once resolved, simply resend this folder link (no need to re-upload the videos)."
                ),
            )
            job = job.model_copy(
                update={
                    "state": JobState.REJECTED,
                    "folder_name": detected_folder_name or job.folder_name,
                    "preflight_report": rejected,
                    "error_message": rejected.message_to_user,
                }
            )
            return await self.jobs.save(job)

        spot_cfg: Optional[PromptModelConfig] = None
        if cleaned_tab:
            try:
                spot_cfg = await self.prompt_manager.load_config_for_tab(
                    cleaned_tab,
                    sheet_id=config.effective_sop_source(folder_id),
                    probe_model=False,
                )
            except (ValueError, MasterSheetUnavailableError) as exc:
                rejected = InspectFolderResponse(
                    folder_id=folder_id,
                    passed=False,
                    total_videos=0,
                    total_duration_sec=0.0,
                    planned_segments_count=0,
                    estimated_tokens=0,
                    estimated_cost_usd=0.0,
                    estimated_minutes=0.0,
                    rejected_videos=[],
                    videos=[],
                    message_to_user=(
                        f"❌ Targeted Spot-Check / New SOP Test preflight failed (Preflight ID `{job.job_id}`, 0 Tokens consumed): {exc}\n"
                        f"• 💡 If you intended to run a **Full Daily Audit**, mention the Agent in the Gemini Enterprise chat box and send: \"`@{config.agent_display_name} [Full Daily Audit] Please audit store videos: {drive_url}`\""
                    ),
                )
                job = job.model_copy(
                    update={
                        "state": JobState.REJECTED,
                        "folder_name": detected_folder_name or job.folder_name,
                        "preflight_report": rejected,
                        "error_message": rejected.message_to_user,
                    }
                )
                return await self.jobs.save(job)

        inspect_res = await self.ingestor.inspect_drive_videos(
            drive_url, preloaded_items=preloaded_items, job_id=job.job_id
        )
        audited_rule_ids: List[str] = []
        active_prompt_ver = job.active_prompt_version
        if inspect_res.passed:
            if cleaned_tab and spot_cfg is not None:
                audited_rule_ids = [r.rule_id for r in spot_cfg.rules]
                rule_summary = ", ".join(
                    f"`{r.rule_id}` ({r.name})" for r in spot_cfg.rules[:6]
                )
                if len(spot_cfg.rules) > 6:
                    rule_summary += f" and {len(spot_cfg.rules)} rules total"
                rule_label = ",".join(audited_rule_ids[:6]) + (
                    "..." if len(audited_rule_ids) > 6 else ""
                )
                active_prompt_ver = f"{cleaned_tab}[{rule_label}]"
                mode_banner = (
                    f"⚠️ **[Targeted Spot-Check / New SOP Test Mode (Non-Full Audit)]**\n"
                    f"• 🧪 **Locked Rule Tab**: `{cleaned_tab}` (checking only {len(spot_cfg.rules)} rule(s): {rule_summary}; all other official SOP rules are skipped in this run)\n"
                    f"• 💡 **Anti-Misclick Tip**: If you intended to run a **Full Daily Audit**, do NOT confirm — instead mention the Agent in Gemini Enterprise and send: \"`@{config.agent_display_name} [Full Daily Audit] Please audit store videos: {drive_url}`\"\n\n"
                )
                inspect_res = inspect_res.model_copy(
                    update={"message_to_user": mode_banner + inspect_res.message_to_user}
                )
            else:
                mode_banner = (
                    "✅ **Audit Mode: [Full Daily Audit]** (automatically loads the active master rule set from `Tab0`, covering all official SOP rules)\n"
                )
                inspect_res = inspect_res.model_copy(
                    update={"message_to_user": mode_banner + inspect_res.message_to_user}
                )

        new_state = JobState.READY if inspect_res.passed else JobState.REJECTED
        job = job.model_copy(
            update={
                "state": new_state,
                "folder_name": detected_folder_name or job.folder_name,
                "preflight_report": inspect_res,
                "audited_rule_ids": audited_rule_ids,
                "active_prompt_version": active_prompt_ver,
                "error_message": None if inspect_res.passed else inspect_res.message_to_user,
            }
        )
        saved_job = await self.jobs.save(job)
        if new_state == JobState.READY and preloaded_items is None:
            self._schedule_prompt_config_warmup(folder_id, cleaned_tab)
        return saved_job

    async def _workspace_setup_problem_with_name(self, folder_id: str) -> tuple[str, str]:
        """Returns `(problem_message, folder_name)` after probing `folder_id` and SOP Sheet."""
        gateway = self.reporter._gateway
        if gateway is None:
            return "", ""
        checks = [asyncio.wait_for(gateway.probe_write_access(folder_id), timeout=30.0)]
        sop_id = config.effective_sop_source(folder_id)
        if sop_id:
            checks.append(
                asyncio.wait_for(gateway.check_sheet_readable(sop_id), timeout=15.0)
            )
        results = await asyncio.gather(*checks, return_exceptions=True)
        for res in results:
            if isinstance(res, WorkspaceConfigError):
                logger.warning("Workspace setup check failed for folder %s: %s", folder_id, res)
                return str(res), ""
            if isinstance(res, BaseException):
                raise res
        folder_name = str(results[0]).strip() if results and isinstance(results[0], str) else ""
        return "", folder_name

    async def _workspace_setup_problem(self, folder_id: str) -> str:
        """'' when the Workspace identity can write `folder_id` and read the SOP Sheet.

        Otherwise the operator-actionable reason (who to share with / DWD not authorised / bot has
        no Drive storage). Transient API faults propagate unchanged: they are not setup problems.
        """
        problem, _ = await self._workspace_setup_problem_with_name(folder_id)
        return problem

    async def start_audit(
        self,
        *,
        user_id: str,
        job_id: Optional[str] = None,
        session_id: str = "",
        wait_for_completion: bool = False,
        job_id_from_context: bool = False,
    ) -> AuditJob:
        """Step 2 (`/execute`): Confirms a `READY` job (or resumes a `FAILED` / stale `RUNNING` job)
        and dispatches execution so GE returns immediately.
        """
        if job_id:
            job = await self.jobs.get(user_id, job_id)
        else:
            job = await self.jobs.latest_ready_job(user_id, session_id=session_id)
            if job is None:
                # A session that already owns a job only ever acts on its own job (concurrent
                # sessions of one supervisor must never confirm/resume each other's jobs).
                session_job = await self.jobs.latest_for_session(user_id, session_id)
                if session_job is not None:
                    if session_job.state == JobState.FAILED or (
                        session_job.state == JobState.RUNNING
                        and (time.time() - session_job.heartbeat_at) > STALE_WORKER_HEARTBEAT_SEC
                    ):
                        job = session_job
                    elif session_job.state == JobState.RUNNING:
                        raise ValueError(
                            f"Job `{session_job.job_id}` in this session is already running in the background; no need to confirm again. "
                            "Ask 'What is the current progress?' anytime to check real-time status."
                        )
                    else:
                        raise ValueError(
                            f"Job `{session_job.job_id}` is currently in state `{session_job.state.value}` and cannot be started again."
                        )
                else:
                    recent_list = await self.jobs.list_for_user(user_id, limit=5)
                    for candidate in recent_list:
                        if candidate.state == JobState.FAILED or (
                            candidate.state == JobState.RUNNING
                            and (time.time() - candidate.heartbeat_at) > STALE_WORKER_HEARTBEAT_SEC
                        ):
                            job = candidate
                            break

        if job is None:
            raise ValueError(
                "No preflighted job awaiting confirmation (or interrupted job eligible for checkpoint resume) was found. Please send a Google Drive or GCS CCTV folder link to run preflight first."
            )
        # Re-running a DONE job needs the supervisor to name it; a job ID merely recovered from the
        # thread history ("Confirm and start" after completion) must not silently restart a finished audit.
        if job.state not in (JobState.READY, JobState.FAILED, JobState.RUNNING) and not (
            job_id and not job_id_from_context and job.state == JobState.DONE
        ):
            raise ValueError(
                f"Job `{job.job_id}` is currently in state `{job.state.value}` and cannot be started again."
            )

        # Every restart of a FAILED / stale-RUNNING job counts toward MAX_AUTO_RESUMES -- including one
        # that failed before its first checkpoint; otherwise the watchdog would retry it forever.
        is_restart = job.state in (JobState.FAILED, JobState.RUNNING)
        should_send_start = (
            not job.start_notification_sent and not is_restart and not job.batch_id
        )
        prompt_cfg = await self._load_prompt_config_or_fail_job(job, is_restart=is_restart)
        audited_rule_ids = (
            [r.rule_id for r in prompt_cfg.rules]
            if (job.target_prompt_tab or "").strip()
            else []
        )
        job = job.model_copy(
            update={
                "state": JobState.RUNNING,
                "active_model_version": prompt_cfg.active_model_version,
                "active_prompt_version": prompt_cfg.active_prompt_version,
                "prompt_source": prompt_cfg.prompt_source,
                "audited_rule_ids": audited_rule_ids,
                "country_code": str(getattr(prompt_cfg, "country_code", "") or ""),
                "matched_country_folder": str(getattr(prompt_cfg, "matched_country_folder", "") or ""),
                "country_exempt_items": list(getattr(prompt_cfg, "country_exempt_items", None) or []),
                "country_match_note": str(getattr(prompt_cfg, "country_match_note", "") or ""),
                "resume_count": job.resume_count + (1 if is_restart else 0),
                "error_message": None,
                "needs_operator_fix": False,
                "start_notification_sent": job.start_notification_sent or should_send_start,
            }
        )
        job = await self.jobs.save(job)

        if should_send_start:
            try:
                await self.reporter.send_job_start_notification(
                    user_email=job.user_id,
                    audit_id=job.job_id,
                    folder_id=job.folder_id,
                    folder_name=job.folder_name,
                    video_count=(
                        job.preflight_report.total_videos if job.preflight_report else 0
                    ),
                    total_duration_sec=(
                        job.preflight_report.total_duration_sec
                        if job.preflight_report
                        else 0.0
                    ),
                    estimated_minutes=(
                        job.preflight_report.estimated_minutes
                        if job.preflight_report
                        else 0.0
                    ),
                    model_version=prompt_cfg.active_model_version,
                    prompt_version=prompt_cfg.active_prompt_version,
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "Non-fatal error sending job start notification for %s: %s",
                    job.job_id,
                    exc,
                )

        if wait_for_completion:
            await self._run_detached_audit(job, prompt_cfg)
            refreshed = await self.jobs.get(user_id, job.job_id)
            return refreshed or job

        task = asyncio.create_task(self._dispatch_or_run_detached(job, prompt_cfg))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return job

    async def _dispatch_or_run_detached(
        self, job: AuditJob, prompt_cfg: PromptModelConfig
    ) -> None:
        """Dispatches heavy FFmpeg slicing + multimodal inference to the elastic Cloud Run Worker Pool
        when `CLOUD_RUN_WORKER_URL` is configured, or executes in-process as fallback.
        """
        import os

        worker_url = os.environ.get("CLOUD_RUN_WORKER_URL", "").strip().rstrip("/")
        if worker_url:
            dispatched = await asyncio.to_thread(
                self._post_to_cloud_run_worker_sync, worker_url, job.user_id, job.job_id
            )
            if dispatched:
                logger.info(
                    "Dispatched job %s for %s to Cloud Run Worker Pool %s",
                    job.job_id,
                    job.user_id,
                    worker_url,
                )
                return
            latest = await self.jobs.get(job.user_id, job.job_id)
            if latest is not None:
                if latest.state == JobState.DONE:
                    logger.info(
                        "Cloud Run Worker HTTP connection dropped for job %s, but remote worker already completed it (state=DONE); skipping local fallback.",
                        job.job_id,
                    )
                    return
                if latest.state == JobState.FAILED:
                    # M2-M-01: the remote worker persisted a terminal FAILED (config error OR transient
                    # error); never re-run it in-process in FAILED state -- the watchdog owns retries.
                    logger.warning(
                        "Cloud Run Worker failed job %s (needs_operator_fix=%s, error=%s); not re-running it locally.",
                        job.job_id,
                        latest.needs_operator_fix,
                        latest.error_message,
                    )
                    return
                if (
                    latest.state == JobState.RUNNING
                    and (
                        latest.heartbeat_at > job.heartbeat_at
                        or len(latest.completed_segments) > len(job.completed_segments)
                    )
                    and (time.time() - latest.heartbeat_at) < STALE_WORKER_HEARTBEAT_SEC
                ):
                    logger.info(
                        "Cloud Run Worker HTTP connection dropped for job %s, but remote worker is still actively heartbeating (%.1fs ago, %d segments); skipping duplicate local fallback.",
                        job.job_id,
                        time.time() - latest.heartbeat_at,
                        len(latest.completed_segments),
                    )
                    return
                job = latest
            logger.warning(
                "Cloud Run Worker dispatch to %s failed for job %s; falling back to local execution",
                worker_url,
                job.job_id,
            )
        await self._run_detached_audit(job, prompt_cfg)

    @staticmethod
    def _post_to_cloud_run_worker_sync(worker_url: str, user_id: str, job_id: str) -> bool:
        """Sends an OIDC-authenticated POST to `${CLOUD_RUN_WORKER_URL}/internal/jobs/execute`."""
        import json
        import urllib.error
        import urllib.request

        target_url = f"{worker_url}/internal/jobs/execute"
        payload = json.dumps(
            {"user_id": user_id, "job_id": job_id, "hold_connection": True}
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        try:
            import google.auth.transport.requests
            import google.oauth2.id_token

            auth_req = google.auth.transport.requests.Request()
            id_token = google.oauth2.id_token.fetch_id_token(auth_req, worker_url)
            headers["Authorization"] = f"Bearer {id_token}"
        except Exception as exc:
            logger.debug("OIDC token fetch skipped/failed for %s: %s", worker_url, exc)

        backoff_schedule = (1.0, 2.0, 4.0)
        for attempt in range(len(backoff_schedule) + 1):
            try:
                req = urllib.request.Request(target_url, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=3600) as resp:
                    return 200 <= resp.status < 300
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < len(backoff_schedule):
                    delay = backoff_schedule[attempt]
                    logger.info(
                        "Cloud Run Worker %s returned HTTP %d during scale-out for job %s (attempt %d/%d); retrying in %.1fs",
                        target_url,
                        exc.code,
                        job_id,
                        attempt + 1,
                        len(backoff_schedule) + 1,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                logger.warning("HTTP dispatch to Cloud Run Worker %s failed: %s", target_url, exc)
                return False
            except Exception as exc:
                logger.warning("HTTP dispatch to Cloud Run Worker %s failed: %s", target_url, exc)
                return False
        return False

    async def _intra_slice_heartbeat(self, user_id: str, job_id: str) -> None:
        """Background ticker that refreshes `heartbeat_at` in GCS every 30s while Tier-2 is alive.
        If the Tier-2 container crashes (OOM / SIGKILL / host preemption), this ticker stops immediately,
        allowing the unattended Watchdog (`sweep_and_resume_stale_jobs`) to detect the dead heartbeat
        within 180s even if the supervisor has closed the GE chat window.
        """
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
                await self.jobs.touch_heartbeat(user_id, job_id)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Heartbeat ticker warning for %s: %s", job_id, exc)

    @staticmethod
    async def _await_with_bounded_cleanup(coro, *, timeout_sec: float, label: str):
        """Runs `coro` with a watchdog timeout (`SLICE_STALL_TIMEOUT_SEC`) and bounded cleanup (`CLEANUP_TIMEOUT_SEC`).
        Directly adopts `percy-han/cctv-audit/cctv_audit/audit_service.py:_watch/_cancel` so a wedged FFmpeg/Drive/Gemini
        call inside a live container never hangs the worker forever.
        """
        task = asyncio.ensure_future(coro)
        done, _ = await asyncio.wait({task}, timeout=timeout_sec)
        if done:
            return task.result()
        task.cancel()
        cleaned, _ = await asyncio.wait({task}, timeout=CLEANUP_TIMEOUT_SEC)
        if not cleaned:
            logger.error(
                "%s did not stop within %.0fs of cancellation; abandoning hung coroutine.",
                label,
                CLEANUP_TIMEOUT_SEC,
            )
        else:
            if not task.cancelled():
                try:
                    task.exception()
                except Exception:
                    pass
        raise TimeoutError(
            f"{label} did not return within {int(timeout_sec)} seconds and was terminated by the in-container watchdog (will automatically resume from the latest segment checkpoint)"
        )

    async def _persist_segment_checkpoint(
        self,
        job: AuditJob,
        completed_map: dict,
        ckpt_key: str,
        ckpt: SegmentCheckpoint,
    ) -> AuditJob:
        """Flushes one slice checkpoint to the job store, merging segments persisted by another worker
        so checkpoints stay monotonic."""
        latest_remote = await self.jobs.get(job.user_id, job.job_id)
        if latest_remote is not None and latest_remote.completed_segments:
            for r_key, r_ckpt in latest_remote.completed_segments.items():
                completed_map.setdefault(r_key, r_ckpt)
        completed_map[ckpt_key] = ckpt
        base_job = latest_remote if latest_remote is not None else job
        job = base_job.model_copy(
            update={
                "completed_segments": dict(completed_map),
                "total_tokens_used": sum(
                    c.total_tokens for c in completed_map.values()
                ),
            }
        )
        return await self.jobs.save(job)

    async def _persist_segment_checkpoints(
        self,
        job: AuditJob,
        completed_map: dict,
        updates: Dict[str, SegmentCheckpoint],
    ) -> AuditJob:
        """Flushes several slice checkpoints of one video in ONE job save, so a crash never leaves a
        video half post-processed (some slices aggregated + clipped, others still raw)."""
        latest_remote = await self.jobs.get(job.user_id, job.job_id)
        if latest_remote is not None and latest_remote.completed_segments:
            for r_key, r_ckpt in latest_remote.completed_segments.items():
                completed_map.setdefault(r_key, r_ckpt)
        completed_map.update(updates)
        base_job = latest_remote if latest_remote is not None else job
        job = base_job.model_copy(
            update={
                "completed_segments": dict(completed_map),
                "total_tokens_used": sum(
                    c.total_tokens for c in completed_map.values()
                ),
            }
        )
        return await self.jobs.save(job)

    async def _postprocess_video_and_clip(
        self,
        job: AuditJob,
        completed_map: dict,
        clip_ctx: _ClipContext,
        video_keys: List[str],
        prompt_cfg: PromptModelConfig,
        prior_entry: Optional[_SliceEntry] = None,
    ) -> tuple[AuditJob, List[SegmentCheckpoint]]:
        """Store-report Plan A for one source video, while its source is still on local disk:
        intra-video Filter 3 -> cross-slice dedup -> second check (v2.1, optional) -> one formal Finding
        per rule -> ONE clip per row.

        Every slice keeps its own `unclosed_states` / `resolved_prior_states` / `ledger_row`; each final
        finding is stored on the slice it is anchored to (`segment_index`, else slice 0), and all slices
        are persisted with `clips_completed=True, video_aggregated=True` in one save. With the second
        check on, its result is persisted first (`second_checked=True`, together with the Filter 3 closure
        of the previous video), so a crash while cutting clips repeats neither. A crash during the second
        check itself repeats the questions of this one video.
        """
        video_item = clip_ctx.video_item
        ckpts = [completed_map[k] for k in video_keys]
        rules = getattr(prompt_cfg, "rules", None) or []
        if all(c.second_checked for c in ckpts):
            return await self._aggregate_and_clip_video(
                job, completed_map, clip_ctx, video_keys, rules, [f for c in ckpts for f in c.findings], {},
                prior_closed=ckpts[0].prior_video_closed,
            )
        entries = [_SliceEntry(video_item.filename, c) for c in ckpts]
        updates: Dict[str, SegmentCheckpoint] = {}
        prior_closed = False
        if prior_entry is not None and entries and prior_entry.ckpt.file_id != video_item.file_id:
            # Cross-video Filter 3 BEFORE aggregation: every raw origin row of this video's slice 0
            # (e.g. Staff_A and Staff_B both confirmed) closes its own prior-video UNVERIFIED 1-to-1.
            before = len(prior_entry.findings)
            cross_removed = _supersede_adjacent_slices([prior_entry, entries[0]])
            prior_closed = True
            if cross_removed or len(prior_entry.findings) != before:
                prior_key = f"{prior_entry.ckpt.file_id}:{prior_entry.ckpt.segment_index}"
                updates[prior_key] = prior_entry.ckpt.model_copy(update={"findings": list(prior_entry.findings)})
                prior_entry.ckpt = updates[prior_key]
                logger.info(
                    "Job %s cross-video superseded_unverified_count=%d (%s -> %s)",
                    job.job_id,
                    cross_removed,
                    prior_entry.filename,
                    video_item.filename,
                )
        superseded = _supersede_adjacent_slices(entries)
        if superseded:
            logger.info(
                "Job %s %s intra-video superseded_unverified_count=%d", job.job_id, video_item.filename, superseded
            )
        second_check_on = bool(second_check_model(prompt_cfg))
        deduped = deduplicate_overlapping_findings(
            [f for e in entries for f in e.findings],
            overlap_window_sec=float(config.segment_overlap_sec),
            # Repeats are folded into one row only after each of them was checked on its own footage.
            rule_merge_windows=None if second_check_on else rule_merge_window_map(rules),
        )
        if second_check_on:
            result = await self.second_checker.check_video(
                audit_id=job.job_id,
                folder_id=job.folder_id,
                video_filename=video_item.filename,
                findings=deduped,
                slices={
                    c.segment_index: SliceRef(
                        uri=c.slice_gcs_uri,
                        start_sec=c.slice_start_offset_sec,
                        duration_sec=c.slice_duration_sec,
                        wall_clock_start=c.calibrated_wall_clock_start,
                    )
                    for c in ckpts
                },
                face_contacts={c.segment_index: c.face_contacts for c in ckpts},
                prompt_cfg=prompt_cfg,
            )
            deduped = consolidate_intra_video_findings(result.findings, rule_merge_window_map(rules))
            by_seg = self._group_by_segment(ckpts, deduped)
            for pos, (key, ckpt) in enumerate(zip(video_keys, ckpts)):
                updates[key] = ckpt.model_copy(
                    update={
                        "findings": by_seg[ckpt.segment_index],
                        "second_checked": True,
                        "prior_video_closed": ckpt.prior_video_closed or (pos == 0 and prior_closed),
                        "second_check_ledger_row": result.ledger_row if pos == 0 else None,
                    }
                )
            job = await self._persist_segment_checkpoints(job, completed_map, updates)
            updates = {}
        return await self._aggregate_and_clip_video(
            job, completed_map, clip_ctx, video_keys, rules, deduped, updates, prior_closed=prior_closed
        )

    @staticmethod
    def _group_by_segment(
        ckpts: Sequence[SegmentCheckpoint], findings: Sequence[Finding]
    ) -> Dict[int, List[Finding]]:
        by_seg: Dict[int, List[Finding]] = {c.segment_index: [] for c in ckpts}
        first_seg = ckpts[0].segment_index
        for f in findings:
            by_seg[f.segment_index if f.segment_index in by_seg else first_seg].append(f)
        return by_seg

    async def _aggregate_and_clip_video(
        self,
        job: AuditJob,
        completed_map: dict,
        clip_ctx: _ClipContext,
        video_keys: List[str],
        rules: Sequence[Any],
        deduped: List[Finding],
        updates: Dict[str, SegmentCheckpoint],
        *,
        prior_closed: bool,
    ) -> tuple[AuditJob, List[SegmentCheckpoint]]:
        """Second half of `_postprocess_video_and_clip`: one row per rule, one clip per row, one save."""
        ckpts = [completed_map[k] for k in video_keys]
        source_ok = clip_ctx.source_path is not None and Path(clip_ctx.source_path).exists()
        aggregated = aggregate_video_findings_by_rule(deduped, rules, reset_clips=source_ok)

        by_seg = self._group_by_segment(ckpts, aggregated)

        new_ckpts: List[SegmentCheckpoint] = []
        prev_slice_ckpt: Optional[SegmentCheckpoint] = None
        for pos, (key, ckpt) in enumerate(zip(video_keys, ckpts)):
            staged = ckpt.model_copy(update={"findings": by_seg.get(ckpt.segment_index, [])})
            clipped = await self._materialize_and_upload_segment_clips(clip_ctx, staged, prev_slice_ckpt)
            done_update: dict = {"findings": clipped, "clips_completed": True, "video_aggregated": True}
            if pos == 0 and prior_closed:
                done_update["prior_video_closed"] = True
            done = staged.model_copy(update=done_update)
            updates[key] = done
            new_ckpts.append(done)
            prev_slice_ckpt = ckpt
        job = await self._persist_segment_checkpoints(job, completed_map, updates)
        return job, new_ckpts

    async def _resolve_prior_tail(
        self, ctx: _ClipContext
    ) -> tuple[Optional[Path], float, float, float]:
        """(tail file, file origin sec, prior duration, prior last-slice offset) in one coordinate frame.

        Prefers the cached `prev_video_tail.mp4` of the full prior source; on a resume without it, lazily
        fetches the prior video's last checkpointed slice from GCS (`slice_gcs_uri`) and works in that
        slice's local coordinates.
        """
        prev = ctx.prev_video
        if prev is None:
            return None, 0.0, 0.0, 0.0
        last = prev.last_slice
        last_offset = float(getattr(last, "slice_start_offset_sec", 0.0) or 0.0) if last else 0.0
        if prev.tail_path is not None and prev.tail_path.exists():
            prev_d = prev.duration_sec
            if not last_offset and last is not None and last.segment_index > 0:
                last_offset = max(0.0, prev_d - float(last.slice_duration_sec or 0.0))
            return prev.tail_path, prev.tail_start_sec, prev_d, last_offset
        slice_uri = (getattr(last, "slice_gcs_uri", "") or "") if last else ""
        if not slice_uri.startswith("gs://"):
            return None, 0.0, 0.0, 0.0
        dest = ctx.work_dir / f"prev_last_slice_{safe_storage_id_slug(prev.file_id)}.mp4"
        try:
            if not dest.exists():
                ok = await asyncio.wait_for(
                    asyncio.to_thread(_download_gcs_object_to_path, slice_uri, dest), timeout=330.0
                )
                if not ok:
                    return None, 0.0, 0.0, 0.0
        except Exception as exc:
            logger.warning("Job %s lazy fetch of prior slice %s failed: %s", ctx.job_id, slice_uri, exc)
            return None, 0.0, 0.0, 0.0
        slice_d = await probe_media_duration_sec(dest) or float(last.slice_duration_sec or 0.0)
        return dest, 0.0, float(slice_d), 0.0

    async def _materialize_and_upload_segment_clips(
        self,
        ctx: _ClipContext,
        ckpt: SegmentCheckpoint,
        prev_slice_ckpt: Optional[SegmentCheckpoint],
    ) -> List[Finding]:
        """Cuts adaptive continuous evidence clips (§3.4.2 / §3.4.3) for one slice's FRAMEABLE findings,
        uploads them and returns the enriched findings. UNVERIFIED rows bind the full source video
        (Module 4), except those the second check sent to manual review: they get a short clip too. Any
        clip/upload failure falls back to the source video with a reason."""
        video_item = ctx.video_item
        source_video_url = build_source_video_url(video_item.file_id)
        gateway = self.reporter._gateway
        out: List[Finding] = []
        for f_item in ckpt.findings:
            needs_clip = (
                (f_item.disposition in FRAMEABLE or (f_item.second_check_verdict and f_item.status == Status.VIOLATION))
                and not f_item.clip_fallback_reason
                and (not f_item.evidence_drive_url or f_item.evidence_drive_url == source_video_url)
                and not f_item.evidence_clip_local_path
            )
            if needs_clip:
                f_item = await self._cut_one_clip(ctx, ckpt, prev_slice_ckpt, f_item)
            # A clip already cut by the auditor itself (direct `evidence_dir` callers / legacy doubles)
            # is uploaded the same way.
            if f_item.evidence_clip_local_path and gateway is not None and ctx.evidence_subfolder_id:
                f_item = await self._upload_one_clip(ctx, ckpt, f_item)
            if f_item.status == Status.VIOLATION and not f_item.evidence_drive_url and source_video_url:
                f_item = f_item.model_copy(update={"evidence_drive_url": source_video_url})
            out.append(f_item)
        return out

    async def _cut_one_clip(
        self,
        ctx: _ClipContext,
        ckpt: SegmentCheckpoint,
        prev_slice_ckpt: Optional[SegmentCheckpoint],
        f_item: Finding,
    ) -> Finding:
        video_item = ctx.video_item
        source = ctx.source_path
        D = ctx.source_duration_sec
        if source is None or not Path(source).exists():
            return f_item.model_copy(update={"clip_fallback_reason": "source_unavailable"})
        if D <= 0.0:
            D = await probe_media_duration_sec(Path(source)) or 0.0
        conf_global = f_item.confirm_global_offset_sec
        act_global = float(f_item.global_offset_sec)
        stitched_name = ""
        origin_ts = f_item.origin_timestamp_in_clip
        origin_video = ""
        window: ClipWindow
        # "非必要不超过 20 秒": 20s cap unless a causal-chain rule or a cross-slice origin.
        clip_cap = max_clip_duration_for_rule(
            f_item.rule_id, origin_from_prior_segment=f_item.origin_from_prior_segment
        )
        tail_file: Optional[Path] = None
        tail_origin = 0.0
        if f_item.origin_from_prior_segment and ckpt.segment_index > 0 and prev_slice_ckpt is not None:
            # Same video, across a 600s slice boundary: one closed-form cut from the full source.
            state = _matching_unclosed_state(f_item, prev_slice_ckpt.unclosed_states)
            confirm = conf_global if conf_global is not None else act_global
            if state is not None:
                trig = mmss_to_seconds(state.trigger_timestamp_in_clip) or 0.0
                prev_start = float(getattr(prev_slice_ckpt, "slice_start_offset_sec", 0.0) or 0.0)
                origin_global = prev_start + trig
                window = compute_single_video_clip_window(origin_global, confirm, D, max_duration_sec=clip_cap)
                origin_ts = seconds_to_mmss(origin_global)
            elif is_aggregated_finding(f_item) and act_global < confirm:
                # Plan A row whose origin trigger state is unknown: still span every constituent item.
                window = compute_single_video_clip_window(act_global, confirm, D, max_duration_sec=clip_cap)
            else:
                window = compute_single_video_clip_window(confirm, None, D, max_duration_sec=clip_cap)
        elif f_item.origin_from_prior_segment and ckpt.segment_index == 0:
            confirm = conf_global if conf_global is not None else act_global
            prev = ctx.prev_video
            state = (
                _matching_unclosed_state(f_item, prev.last_slice.unclosed_states)
                if prev is not None and prev.last_slice is not None
                else None
            )
            if prev is None or state is None:
                window = compute_cross_video_fallback_window(confirm, D, "missing_prior_tail")
            else:
                adjacent = _videos_adjacent(prev, ckpt.calibrated_wall_clock_start)
                tail_file, tail_origin, prev_d, last_offset = (
                    await self._resolve_prior_tail(ctx) if adjacent else (None, 0.0, prev.duration_sec, 0.0)
                )
                trig = mmss_to_seconds(state.trigger_timestamp_in_clip) or 0.0
                window = compute_cross_video_stitch_window(
                    prev_duration_sec=prev_d,
                    prev_last_slice_offset_sec=last_offset,
                    trigger_local_sec=trig,
                    curr_duration_sec=D,
                    conf_sec=confirm,
                    prev_tail_available=tail_file is not None,
                    adjacent=adjacent,
                )
                origin_video = prev.filename
                # Prior-source (global) time of the trigger, whatever frame the stitch geometry used.
                prev_slice_start = float(getattr(prev.last_slice, "slice_start_offset_sec", 0.0) or 0.0)
                origin_ts = seconds_to_mmss(prev_slice_start + trig)
                if window.mode == "stitch":
                    stitched_name = prev.filename
        else:
            window = compute_single_video_clip_window(act_global, conf_global, D, max_duration_sec=clip_cap)

        clip_name = build_evidence_clip_filename(
            audit_id=ctx.job_id,
            video_file_id=video_item.file_id,
            segment_index=ckpt.segment_index,
            rule_id=f_item.rule_id,
            timestamp_in_clip=f_item.timestamp_in_clip,
            evidence=f_item.evidence,
            vid_idx=ctx.vid_idx,
            is_xvid=bool(stitched_name),
        )
        clip_out = ctx.evidence_dir / clip_name
        if window.mode == "stitch" and tail_file is not None:
            prev_tail_start = max(0.0, window.clip_start - window.tail_ss)
            ok = await stitch_cross_video_clip(
                tail_file,
                max(0.0, prev_tail_start - tail_origin) + window.tail_ss,
                window.tail_dur,
                Path(source),
                window.head_dur,
                clip_out,
            )
        else:
            ok = await cut_continuous_clip(Path(source), window.clip_start, window.clip_duration, clip_out)
        update: dict = {
            "stitched_from_prior_video": stitched_name,
            "origin_video_filename": origin_video,
            "origin_timestamp_in_clip": origin_ts,
        }
        if f_item.origin_from_prior_segment and f_item.confirm_global_offset_sec is None:
            # The model put the visible confirm moment in `timestamp_in_clip` (confirm left ''): record it
            # as the confirm anchor so capped / stitched anchors print the true confirm moment.
            update["confirm_global_offset_sec"] = act_global
        if not ok:
            update["clip_fallback_reason"] = "ffmpeg_or_duration_check_failed"
            return f_item.model_copy(update=update)
        if window.fallback_reason:
            update["clip_fallback_reason"] = window.fallback_reason
        update["evidence_clip_local_path"] = str(clip_out)
        logger.info(
            "Job %s clip %s: mode=%s dur=%.1fs capped_at_60s=%s",
            ctx.job_id,
            clip_name,
            window.mode,
            window.clip_duration,
            window.capped_at_60s,
        )
        return apply_clip_window(f_item, window).model_copy(update=update)

    async def _upload_one_clip(
        self, ctx: _ClipContext, ckpt: SegmentCheckpoint, f_item: Finding
    ) -> Finding:
        clip_path = Path(f_item.evidence_clip_local_path or "")
        if not clip_path.exists():
            return f_item
        upload_failed = False
        try:
            # The gateway bounds its own 3 attempts by a 165s monotonic deadline, so this 180s guard
            # never abandons a still-uploading worker thread.
            uploaded_url = await asyncio.wait_for(
                self.reporter._gateway.upload_evidence_mp4(ctx.evidence_subfolder_id, clip_path),
                timeout=180.0,
            )
            if uploaded_url:
                f_item = f_item.model_copy(
                    update={"evidence_drive_url": uploaded_url, "evidence_clip_local_path": None}
                )
                clip_path.unlink(missing_ok=True)
            else:
                upload_failed = True
        except WorkspaceConfigError:
            # Storage quota / access errors fail fast: stop before burning more tokens.
            raise
        except Exception as exc:
            upload_failed = True
            logger.warning(
                "Job %s slice %s:%d clip upload warning: %s",
                ctx.job_id,
                ckpt.file_id,
                ckpt.segment_index,
                exc,
            )
        if upload_failed:
            # M2-H-02: drop the abandoned temp clip so tmpfs is freed and the reporter never
            # re-uploads it (a second 165s attempt).
            f_item = f_item.model_copy(
                update={"clip_fallback_reason": "upload_failed", "evidence_clip_local_path": None}
            )
            try:
                clip_path.unlink(missing_ok=True)
            except Exception:
                pass
        return f_item

    async def _run_detached_audit(
        self, job: AuditJob, prompt_cfg: PromptModelConfig
    ) -> None:
        """Executes slicing, Agentic inference, 20s evidence clipping, and in-folder Sheet reporting.
        Persists a per-segment `SegmentCheckpoint` to GCS (`gs://${STAGING_BUCKET}/jobs/...`) after
        every completed 30-min slice so that if Tier-1 or Tier-2 crashes/restarts mid-flight, a resumed
        worker skips all completed slices (0 duplicate Gemini token charges) and continues seamlessly.
        """
        self._in_flight_jobs.add(job.job_id)
        hb_task = asyncio.create_task(self._intra_slice_heartbeat(job.user_id, job.job_id))
        completed_map = dict(job.completed_segments)
        work_dir: Optional[Path] = None
        try:
            findings_by_video: List[tuple[str, List[Finding]]] = []
            ledger_rows: List[TokenLedgerRow] = []
            from cctv_audit.video_ingestor import natural_video_sort_key

            videos = sorted(
                (
                    job.preflight_report.videos
                    if job.preflight_report is not None
                    else []
                ),
                key=lambda v: natural_video_sort_key(v.filename),
            )
            work_dir = config.local_work_dir / job.job_id
            work_dir.mkdir(parents=True, exist_ok=True)
            evidence_dir = work_dir / "evidence"
            evidence_dir.mkdir(parents=True, exist_ok=True)

            evidence_subfolder_id: Optional[str] = None
            gateway = self.reporter._gateway
            if gateway is not None:
                # Fail fast BEFORE the first Gemini call: a setup problem (DWD not authorised, folder
                # not shared as Editor, bot out of Drive storage) would otherwise surface only at
                # Sheet creation, after every slice had been billed. A WorkspaceConfigError here
                # marks the job FAILED with the supervisor-facing fix-it message.
                await asyncio.wait_for(gateway.probe_write_access(job.folder_id), timeout=60.0)
                evidence_subfolder_id = await asyncio.wait_for(
                    gateway.ensure_subfolder(job.folder_id, EVIDENCE_SUBFOLDER_NAME),
                    timeout=30.0,
                )

            carryover = ""
            prev_ctx: Optional[_PriorVideoContext] = None
            slice_entries: List[_SliceEntry] = []
            for vid_idx, video_item in enumerate(videos):
                win_list = calculate_sliding_windows(
                    video_item.duration_sec,
                    config.segment_duration_sec,
                    config.segment_overlap_sec,
                )
                num_windows = len(win_list)
                seg_keys = [f"{video_item.file_id}:{idx}" for idx in range(num_windows)]
                # R13-M-03: a fully-inferred video whose clips were not all uploaded still needs its
                # source (clip-only resume: 0 FFmpeg window slicing, 0 Gemini calls).
                all_inferred = all(k in completed_map for k in seg_keys)
                any_clips_incomplete = any(
                    not getattr(completed_map[k], "clips_completed", True)
                    for k in seg_keys
                    if k in completed_map
                )
                need_source_download = (not all_inferred) or any_clips_incomplete
                needs_tail_for_next = vid_idx + 1 < len(videos)

                source_path: Optional[Path] = None
                sliced_segments: List[VideoSliceSegment] = []
                if need_source_download:
                    source_path = await self._await_with_bounded_cleanup(
                        self.ingestor.materialise_source(
                            video_item, work_dir / video_item.filename
                        ),
                        timeout_sec=SLICE_STALL_TIMEOUT_SEC,
                        label=f"Job {job.job_id} materialise_source({video_item.filename})",
                    )
                    if not all_inferred:
                        sliced_segments = await self._await_with_bounded_cleanup(
                            self.ingestor.slice_and_strip_audio(
                                source_path, video_item, work_dir, timeout_sec=SLICE_STALL_TIMEOUT_SEC
                            ),
                            timeout_sec=SLICE_STALL_TIMEOUT_SEC,
                            label=f"Job {job.job_id} slice_and_strip_audio({video_item.filename})",
                        )
                source_duration = float(video_item.duration_sec or 0.0)
                if source_duration <= 0.0 and source_path is not None:
                    source_duration = float(await probe_media_duration_sec(Path(source_path)) or 0.0)
                clip_ctx = _ClipContext(
                    job_id=job.job_id,
                    video_item=video_item,
                    vid_idx=vid_idx,
                    source_path=source_path,
                    source_duration_sec=source_duration,
                    evidence_dir=evidence_dir,
                    work_dir=work_dir,
                    evidence_subfolder_id=evidence_subfolder_id,
                    prev_video=prev_ctx,
                )

                prev_slice_ckpt: Optional[SegmentCheckpoint] = None
                # Phase 1 (per slice): inference only, checkpointed with `clips_completed=False` (F-06).
                for idx, (s_sec, e_sec) in enumerate(win_list):
                    ckpt_key = f"{video_item.file_id}:{idx}"
                    if ckpt_key in completed_map:
                        ckpt = completed_map[ckpt_key]
                        carryover = _carryover_from_checkpoint(ckpt)
                        ledger_rows.append(ckpt.ledger_row)
                        logger.info(
                            "Job %s resumed segment %s from GCS checkpoint (0 duplicate tokens)",
                            job.job_id,
                            ckpt_key,
                        )
                        continue

                    # Grab the actual transcoded slice for this window index
                    try:
                        seg = next(s for s in sliced_segments if s.segment_index == idx)
                    except StopIteration:
                        raise RuntimeError(f"Missing transcoded segment {idx} for {video_item.file_id}")

                    # GCS Upload Offload to bypass Gemini 256MB inline chunk limits (v1beta File API natively supports gs:// URIs)
                    if self.jobs._should_sync_live_gcs() and self.jobs._gcs_bucket:
                        gcs_obj_name = f"jobs/media/{job.job_id}/{safe_storage_id_slug(video_item.file_id)}/seg_{idx}.mp4"
                        logger.info("Offloading video slice %s to gs://%s/%s to bypass 256MB inline constraints", ckpt_key, self.jobs._gcs_bucket, gcs_obj_name)

                        def _upload_media() -> None:
                            import urllib.parse
                            import urllib.request
                            import google.auth
                            import google.auth.transport.requests
                            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
                            creds.refresh(google.auth.transport.requests.Request())
                            url = (
                                f"https://storage.googleapis.com/upload/storage/v1/b/"
                                f"{urllib.parse.quote(self.jobs._gcs_bucket, safe='')}/o"
                                f"?uploadType=media&name={urllib.parse.quote(gcs_obj_name, safe='')}"
                            )
                            file_size = seg.local_path.stat().st_size
                            with seg.local_path.open("rb") as f_stream:
                                req = urllib.request.Request(url, data=f_stream, method="POST")
                                req.add_header("Authorization", f"Bearer {creds.token}")
                                req.add_header("Content-Type", "video/mp4")
                                req.add_header("Content-Length", str(file_size))
                                with urllib.request.urlopen(req, timeout=120):
                                    pass

                        await asyncio.to_thread(_upload_media)
                        seg.gcs_uri = f"gs://{self.jobs._gcs_bucket}/{gcs_obj_name}"
                    try:
                        # Allow 2x the single-call stall budget so that if Attempt 1 hits Vertex AI's
                        # 600s GFE gateway timeout (504 DEADLINE_EXCEEDED), tenacity Retry #1 inside
                        # `generate_content_with_retry` still gets a full slice budget (~750s) instead
                        # of being terminated at 875s (~274s into Retry #1, seconds before finishing).
                        # Evidence clips are NOT cut inside this watchdog (evidence_dir=None): they are
                        # cut from the full source after the checkpoint below (F-06).
                        win_res, ledger = await self._await_with_bounded_cleanup(
                            self.auditor.analyze_segment(
                                audit_id=job.job_id,
                                folder_id=job.folder_id,
                                segment=seg,
                                prompt_cfg=prompt_cfg,
                                prior_carryover_summary=carryover,
                                evidence_dir=None,
                            ),
                            timeout_sec=_slice_stall_timeout_sec(seg.end_offset_sec - seg.start_offset_sec) * 2.0,
                            label=f"Job {job.job_id} slice {ckpt_key}",
                        )
                    finally:
                        # Free the slice MP4 from /tmp (tmpfs RAM) right after inference
                        try:
                            if seg.local_path and seg.local_path.exists():
                                seg.local_path.unlink(missing_ok=True)
                        except Exception:
                            pass

                    # Phase 1 (F-06): persist inference BEFORE clip cutting/uploading, so a crash or a
                    # slow upload never re-bills Gemini for this slice.
                    ckpt = SegmentCheckpoint(
                        file_id=video_item.file_id,
                        filename=video_item.filename,
                        segment_index=idx,
                        carryover_state_summary=win_res.carryover_state_summary,
                        findings=list(win_res.findings),
                        ledger_row=ledger,
                        end_of_clip_verification=getattr(win_res, "end_of_clip_verification", "") or "",
                        resolved_prior_states=list(getattr(win_res, "resolved_prior_states", []) or []),
                        unclosed_states=list(getattr(win_res, "unclosed_states", []) or []),
                        slice_gcs_uri=seg.gcs_uri or "",
                        slice_duration_sec=float(e_sec - s_sec),
                        slice_start_offset_sec=float(s_sec),
                        calibrated_wall_clock_start=getattr(win_res, "calibrated_wall_clock_start", "") or "",
                        clips_completed=False,
                        face_contacts=list(getattr(win_res, "face_contacts", None) or []),
                    )
                    job = await self._persist_segment_checkpoint(job, completed_map, ckpt_key, ckpt)
                    carryover = _carryover_from_checkpoint(ckpt)
                    ledger_rows.append(ledger)

                # Phase 2 (per video, source still on disk): intra-video Filter 3 + dedup + Plan A
                # per-(video, rule_id) aggregation, THEN one clip per final row (resume-safe).
                video_ckpts = [completed_map[k] for k in seg_keys if k in completed_map]
                if any(not getattr(c, "clips_completed", True) for c in video_ckpts):
                    job, video_ckpts = await self._postprocess_video_and_clip(
                        job,
                        completed_map,
                        clip_ctx,
                        seg_keys,
                        prompt_cfg,
                        prior_entry=slice_entries[-1] if slice_entries else None,
                    )
                    intra_closed = True
                    logger.info(
                        "Job %s post-processed + clipped %s (%d slices, 0 duplicate Gemini calls)",
                        job.job_id,
                        video_item.filename,
                        len(video_ckpts),
                    )
                else:
                    intra_closed = bool(video_ckpts) and all(
                        getattr(c, "video_aggregated", False) for c in video_ckpts
                    )
                for c in video_ckpts:
                    entry = _SliceEntry(video_item.filename, c)
                    entry.intra_video_closed = intra_closed
                    slice_entries.append(entry)
                ledger_rows.extend(c.second_check_ledger_row for c in video_ckpts if c.second_check_ledger_row)
                prev_slice_ckpt = video_ckpts[-1] if video_ckpts else None

                # Keep only a <=60s silent tail of this video for a cross-video stitch (F-24), then free
                # the multi-GB source.
                tail_path: Optional[Path] = None
                tail_start = 0.0
                if (
                    needs_tail_for_next
                    and source_path is not None
                    and prev_slice_ckpt is not None
                    and prev_slice_ckpt.unclosed_states
                ):
                    tail_out = work_dir / "prev_video_tail.mp4"
                    try:
                        tail_out.unlink(missing_ok=True)
                        got = await extract_video_tail(source_path, source_duration, tail_out)
                        if got is not None:
                            tail_path, tail_start = tail_out, got
                    except Exception as exc:
                        logger.warning("Job %s prior-video tail extraction failed: %s", job.job_id, exc)
                first_ckpt = completed_map.get(seg_keys[0]) if seg_keys else None
                prev_ctx = _PriorVideoContext(
                    filename=video_item.filename,
                    file_id=video_item.file_id,
                    duration_sec=source_duration,
                    tail_path=tail_path,
                    tail_start_sec=tail_start,
                    last_slice=prev_slice_ckpt,
                    first_clock=(first_ckpt.calibrated_wall_clock_start if first_ckpt else ""),
                )

                # Free downloaded raw source media in work_dir once all its slices are completed,
                # and any lazily fetched prior-video slice (only the NEXT video may stitch onto this one).
                try:
                    downloaded_src = work_dir / video_item.filename
                    if downloaded_src.exists() and downloaded_src != video_item.local_path:
                        downloaded_src.unlink(missing_ok=True)
                    for stale in work_dir.glob("prev_last_slice_*.mp4"):
                        stale.unlink(missing_ok=True)
                except Exception:
                    pass

            # Filter 3 (R13-M-04 ④): 1-to-1 closure of the previous slice's truncated UNVERIFIED rows
            # by this slice's confirmed origin rows or COMPLIANT `resolved_prior_states`.
            # Intra-video pairs already closed before clip cutting are skipped (cross-video pairs and
            # legacy un-aggregated checkpoints are closed here).
            superseded_total = _supersede_adjacent_slices(slice_entries, skip_closed_same_video=True)
            if superseded_total:
                logger.info("Job %s superseded_unverified_count=%d", job.job_id, superseded_total)

            per_video: dict[str, List[Finding]] = {}
            per_video_closed: dict[str, bool] = {}
            for entry in slice_entries:
                per_video.setdefault(entry.filename, []).extend(entry.findings)
                per_video_closed[entry.filename] = per_video_closed.get(entry.filename, True) and entry.intra_video_closed
            report_rules = getattr(prompt_cfg, "rules", None) or []
            for video_item in videos:
                video_findings = per_video.get(video_item.filename, [])
                if not per_video_closed.get(video_item.filename, False):
                    # Legacy / un-aggregated checkpoints: dedup here (already done pre-clip otherwise).
                    video_findings = deduplicate_overlapping_findings(
                        video_findings,
                        overlap_window_sec=float(config.segment_overlap_sec),
                        rule_merge_windows=rule_merge_window_map(report_rules),
                    )
                # Idempotent Plan A guard: at most 1 formal Finding per (video, rule_id) reaches Tab1.
                video_findings = aggregate_video_findings_by_rule(video_findings, report_rules, reset_clips=False)
                findings_by_video.append((video_item.filename, video_findings))

            spot_rule_ids = (
                list(job.audited_rule_ids or [r.rule_id for r in prompt_cfg.rules])
                if (job.target_prompt_tab or "").strip()
                else None
            )
            report = await self.reporter.publish_in_folder_report(
                audit_id=job.job_id,
                user_email=job.user_id,
                parent_folder_id=job.folder_id,
                findings_by_video=findings_by_video,
                ledger_rows=ledger_rows,
                suppress_notification=bool(getattr(job, "batch_id", "")),
                audited_rule_ids=spot_rule_ids,
            )
            # F-15: post-dedup split counts (formal CONFIRMED+SUSPECTED vs Pending Manual Check).
            final_findings = [f for _name, fs in findings_by_video for f in fs]
            if spot_rule_ids is not None:
                allowed = {_rule_key_of(r) for r in spot_rule_ids}
                final_findings = [f for f in final_findings if _rule_key_of(f.rule_id) in allowed]
            formal_cnt, unverified_cnt, red_cnt = split_violation_counts(final_findings)
            done_job = job.model_copy(
                update={
                    "state": JobState.DONE,
                    "completed_segments": dict(completed_map),
                    "report_sheet_url": report.report_sheet_url,
                    "total_tokens_used": sum(r.total_token_count for r in ledger_rows),
                    "violations_found": formal_cnt,
                    "unverified_count": unverified_cnt,
                    "red_line_count": red_cnt,
                    "counts_split_v2": True,
                    "error_message": None,
                }
            )
            await self.jobs.save(done_job)
        except Exception as exc:
            needs_fix = isinstance(exc, WorkspaceConfigError)
            if needs_fix:
                logger.error("Detached audit job %s blocked by Workspace setup: %s", job.job_id, exc)
            else:
                logger.exception("Detached audit job %s failed: %s", job.job_id, exc)
            latest_remote = await self.jobs.get(job.user_id, job.job_id)
            if latest_remote is not None and latest_remote.state == JobState.DONE:
                logger.info(
                    "Job %s already marked DONE in store by another worker; not overwriting with FAILED.",
                    job.job_id,
                )
                return
            if latest_remote is not None and latest_remote.completed_segments:
                for r_key, r_ckpt in latest_remote.completed_segments.items():
                    completed_map.setdefault(r_key, r_ckpt)
            base_job = latest_remote if latest_remote is not None else job
            failed_job = base_job.model_copy(
                update={
                    "state": JobState.FAILED,
                    "completed_segments": dict(completed_map),
                    "total_tokens_used": sum(
                        c.total_tokens for c in completed_map.values()
                    ),
                    "error_message": str(exc),
                    "needs_operator_fix": needs_fix,
                }
            )
            await self.jobs.save(failed_job)
        finally:
            self._in_flight_jobs.discard(job.job_id)
            hb_task.cancel()
            # §3.4.3: the per-job work dir (prior-video tail, lazily fetched slices, evidence clips,
            # aborted sources/slices) lives on Cloud Run's RAM-backed /tmp: always free it. A resume
            # re-materialises whatever it needs from the source / GCS checkpoints.
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)

    async def sweep_and_resume_stale_jobs(
        self,
        *,
        stale_timeout_sec: float = STALE_WORKER_HEARTBEAT_SEC,
        max_auto_resumes: int = MAX_AUTO_RESUMES,
        now: Optional[float] = None,
        wait_for_completion: bool = False,
    ) -> List[AuditJob]:
        """Unattended Watchdog (`POST /internal/jobs/sweep` called every 2 min by Cloud Scheduler + Tier-1 loop):
        Scans `gs://${STAGING_BUCKET}/jobs/*/*.json` across all supervisors. If any Tier-2 worker crashed
        20 minutes after confirmation (leaving a stale `RUNNING` heartbeat > 180s or `FAILED` state) while
        the supervisor is away from GE chat, this method automatically resumes the job on a healthy Tier-2
        instance from the last GCS `SegmentCheckpoint` with zero human intervention.
        """
        import os

        if self.has_active_work() and not os.environ.get("CLOUD_RUN_WORKER_URL", "").strip():
            logger.info(
                "Skipping stale job sweep on this instance because active_jobs_count=%d (strict 1-job-per-container isolation)",
                self.active_jobs_count(),
            )
            return []

        candidates = await self.jobs.list_recoverable_jobs(
            stale_timeout_sec=stale_timeout_sec,
            max_auto_resumes=max_auto_resumes,
            now=now,
        )
        resumed_list: List[AuditJob] = []
        for candidate in candidates:
            logger.warning(
                "Unattended Watchdog auto-resuming crashed/stale job %s for %s (state=%s, completed_segments=%d, resume_count=%d)",
                candidate.job_id,
                candidate.user_id,
                candidate.state.value,
                len(candidate.completed_segments),
                candidate.resume_count,
            )
            try:
                resumed = await self.start_audit(
                    user_id=candidate.user_id,
                    job_id=candidate.job_id,
                    wait_for_completion=wait_for_completion,
                )
            except Exception as exc:
                # One broken job (e.g. Master SOP Sheet unreachable -> persisted FAILED) never aborts
                # the sweep of its healthy siblings.
                logger.warning(
                    "Unattended Watchdog could not resume job %s for %s: %s",
                    candidate.job_id,
                    candidate.user_id,
                    exc,
                )
                continue
            resumed_list.append(resumed)
        return resumed_list

    async def get_status(
        self,
        user_id: str,
        job_id: Optional[str] = None,
        *,
        session_id: str = "",
        auto_resume_stale: bool = True,
        stale_timeout_sec: float = STALE_WORKER_HEARTBEAT_SEC,
    ) -> Optional[AuditJob]:
        if job_id:
            job = await self.jobs.get(user_id, job_id)
        else:
            # This session's own newest job first; the user-wide most recently updated job is only a
            # fallback for sessions that never created one (another session's heartbeating job must
            # not answer this session's "好了么").
            job = await self.jobs.latest_for_session(user_id, session_id)
            if job is None:
                # M5: background scheduled stores (`cloud_run_job`, incl. QUEUED ones) never answer a chat
                # session's status question; fall back to them only when the user has nothing else.
                recent = await self.jobs.list_for_user(
                    user_id, limit=int(getattr(self.jobs, "MAX_JOBS_PER_USER", 2500))
                )
                interactive = [j for j in recent if (j.execution_backend or "") != "cloud_run_job"]
                job = interactive[0] if interactive else (recent[0] if recent else None)

        if job is None:
            return None

        # Auto-heal stale RUNNING jobs when a Tier-2 worker instance was killed/preempted mid-slice.
        # Cloud Run Job executions are owned by their own container retries / the scheduled tick, never
        # re-run inside this Service container.
        if (
            auto_resume_stale
            and job.state == JobState.RUNNING
            and (job.execution_backend or "") != "cloud_run_job"
            and len(self._background_tasks) == 0
            and len(self._in_flight_jobs) == 0
            and (time.time() - job.heartbeat_at) > stale_timeout_sec
        ):
            logger.warning(
                "Detected stale RUNNING job %s (last heartbeat %.1fs ago); auto-resuming from %d checkpointed segments",
                job.job_id,
                time.time() - job.heartbeat_at,
                len(job.completed_segments),
            )
            try:
                prompt_cfg = await self._load_prompt_config_for_job(job)
            except MasterSheetUnavailableError as exc:
                logger.warning(
                    "Auto-heal of stale job %s postponed: Master SOP source unavailable (%s)", job.job_id, exc
                )
                return job
            job = job.model_copy(
                update={
                    "resume_count": job.resume_count + 1,
                    "error_message": None,
                    "prompt_source": prompt_cfg.prompt_source,
                }
            )
            job = await self.jobs.save(job)
            task = asyncio.create_task(self._dispatch_or_run_detached(job, prompt_cfg))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        return job

    def active_jobs_count(self) -> int:
        """Returns number of active jobs executing in this container process."""
        import os

        if os.environ.get("CLOUD_RUN_WORKER_URL", "").strip():
            # Tier-1 dispatcher: outbound HTTP hold-connections in `_background_tasks` run on
            # Tier-2 Cloud Run, not locally. Count only jobs actually executing in-process here.
            return len(self._in_flight_jobs)
        local_in_flight = max(len(self._background_tasks), len(self._in_flight_jobs))
        if self.jobs._should_sync_live_gcs():
            return local_in_flight
        return max(local_in_flight, self.jobs.active_running_count())

    def has_active_work(self) -> bool:
        """True if any detached background audit or preflight probe is in flight in this process."""
        return self.active_jobs_count() > 0

    async def run_scheduled_tick(self, *, now_utc: Optional[Any] = None) -> dict[str, Any]:
        """Executes one daily scheduled auto-audit tick (`REQ-009`)."""
        from .scheduled_auditor import ScheduledAuditEngine

        engine = ScheduledAuditEngine(audit_service=self)
        return await engine.run_scheduled_tick(now_utc=now_utc)



