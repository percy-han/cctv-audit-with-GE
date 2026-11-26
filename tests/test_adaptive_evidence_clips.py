"""Milestone M3 (Module 3): adaptive continuous evidence clips & cross-video anti-ghost carryover.

Covers design §3.1–§3.5 / §3.7 item 1: schema/truncation contract, R2-M-01 dual-flag placeholder
filters, static-state dedup + 1-to-1 UNVERIFIED closure, two-phase checkpoint clip-only resume, real
FFmpeg/ffprobe closed-form clip & stitch geometry, and the Tab1 Col H readable anchor round-trip.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, List

import pytest

from cctv_audit.agentic_auditor import (
    CarryoverFilterStats,
    Disposition,
    Finding,
    ResolvedPriorState,
    Severity,
    Status,
    TokenLedgerRow,
    UnclosedCarryoverState,
    WindowResult,
    _parse_window_result_or_repair,
    apply_carryover_filters,
    compute_cross_video_stitch_window,
    compute_single_video_clip_window,
    cut_continuous_clip,
    parse_carryover_payload,
    probe_media_duration_sec,
    serialize_carryover_payload,
    stitch_cross_video_clip,
    supersede_prior_unverified,
)
from cctv_audit.audit_service import AuditService
from cctv_audit.gcs_gateway import build_source_video_url
from cctv_audit.jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from cctv_audit.video_ingestor import InspectFolderResponse, VideoIngestor, VideoMetadataItem
from cctv_audit.workspace_reporter import WorkspaceReporter

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not installed")

RUNTIME_FIELDS = (
    "timestamp_is_full_clip",
    "timestamp_was_placeholder",
    "global_offset_sec",
    "confirm_global_offset_sec",
    "segment_index",
    "evidence_clip_local_path",
    "evidence_drive_url",
    "clip_start_sec",
    "clip_end_sec",
    "clip_action_sec",
    "clip_confirm_sec",
    "clip_duration_sec",
    "clip_capped_at_60s",
    "stitched_from_prior_video",
    "origin_video_filename",
    "origin_timestamp_in_clip",
    "clip_fallback_reason",
    "clip_truncated_reason",
    "country_review_hint",
)


def _make_mp4(dest: Path, duration_sec: float, fps: int = 5) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            f"testsrc=duration={duration_sec}:size=640x360:rate={fps}", "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", str(fps), "-an", str(dest),
        ],
        check=True,
        timeout=60,
    )
    return dest


def _violation(rule_id: str, ts: str, *, disposition: Disposition = Disposition.CONFIRMED, **kw: Any) -> Finding:
    return Finding(
        rule_id=rule_id,
        disposition=disposition,
        severity=kw.pop("severity", Severity.RED_LINE),
        timestamp_in_clip=ts,
        **kw,
    ).sanitise()


# ---------------------------------------------------------------------------------------------
# §3.1 schema contract
# ---------------------------------------------------------------------------------------------


def test_window_schema_has_no_runtime_fields_and_truncation_repair_validates() -> None:
    schema = WindowResult.model_json_schema()
    finding_props = schema["$defs"]["Finding"]["properties"]
    for name in RUNTIME_FIELDS:
        assert name not in finding_props, name
    for name in ("confirm_timestamp_in_clip", "origin_from_prior_segment", "sub_item", "unverified_observed"):
        assert name in finding_props
    assert list(WindowResult.model_fields) == [
        "calibrated_wall_clock_start",
        "people",
        "person_trajectories",
        "self_check_notes",
        "findings",
        "end_of_clip_verification",
        "resolved_prior_states",
        "unclosed_states",
        "carryover_state_summary",
    ]
    # Output truncated mid-way through the 2nd finding: the repair appends `]}` and every field after
    # `findings` is defaulted, so the complete 1st finding survives.
    full = WindowResult(
        findings=[_violation("A2", "01:12", confirm_timestamp_in_clip="01:37"), _violation("C4", "02:00")]
    ).model_dump_json()
    cut = full[: full.index('"rule_id":"C4"') + 20]
    repaired = _parse_window_result_or_repair(cut)
    assert [f.rule_id for f in repaired.findings] == ["A2"]
    assert repaired.findings[0].confirm_timestamp_in_clip == "01:37"
    assert repaired.unclosed_states == [] and repaired.end_of_clip_verification == ""

    # Dual-flag normalisation (R2-M-01) and confirm timestamp normalisation.
    full_clip = Finding(rule_id="C5", timestamp_in_clip="FULL_CLIP")
    na = Finding(rule_id="A2", timestamp_in_clip="N/A")
    literal = Finding(rule_id="A2", timestamp_in_clip="00:00:00")
    assert (full_clip.timestamp_in_clip, full_clip.timestamp_is_full_clip, full_clip.timestamp_was_placeholder) == ("00:00", True, False)
    assert (na.timestamp_in_clip, na.timestamp_is_full_clip, na.timestamp_was_placeholder) == ("00:00", False, True)
    assert (literal.timestamp_is_full_clip, literal.timestamp_was_placeholder) == (False, False)
    assert Finding(rule_id="A2", confirm_timestamp_in_clip="N/A").confirm_timestamp_in_clip == ""
    assert Finding(rule_id="A2", confirm_timestamp_in_clip="00:01:30").confirm_timestamp_in_clip == "01:30"
    assert Finding(rule_id="A2", sub_item="weird").sub_item == "OTHER"
    ctx = Finding(rule_id="A2", timestamp_in_clip="01:12", confirm_timestamp_in_clip="01:37").with_segment_context(1, 540.0)
    assert ctx.timestamp_in_clip == "10:12 (Slice#1 @01:12)"
    assert ctx.confirm_global_offset_sec == 637.0


# ---------------------------------------------------------------------------------------------
# §3.3 filters
# ---------------------------------------------------------------------------------------------


def test_first_segment_no_carryover_full_clip_c5_and_unmatched_na_placeholder_kept() -> None:
    stats = CarryoverFilterStats()
    findings = [
        _violation("C5", "FULL_CLIP", severity=Severity.NORMAL, evidence="Trash bin overflowing from frame 0"),
        _violation("A2", "N/A", evidence="Staff_A touched trash bag; onset unclear"),
        Finding(rule_id="", disposition=Disposition.CONFIRMED, timestamp_in_clip="00:05").sanitise(),
    ]
    kept = apply_carryover_filters(findings, [], stats)
    assert [f.rule_id for f in kept] == ["C5", "A2"]
    assert kept[0].timestamp_is_full_clip is True and kept[0].disposition == Disposition.CONFIRMED
    assert kept[1].disposition == Disposition.UNVERIFIED and kept[1].status == Status.VIOLATION
    assert kept[1].timestamp_in_clip == "00:00"
    assert "verify against 5m source video" in kept[1].unverified_missing
    assert stats.placeholder_kept_count == 1
    assert stats.empty_rule_id_dropped_count == 1
    assert stats.ghost_carryover_dropped == 0

    # Even WITH an unrelated prior state, FULL_CLIP is never dropped and the unmatched N/A is kept.
    prior = [UnclosedCarryoverState(rule_id="B2", state_code="SOAK_TIMER_ACTIVE")]
    kept2 = apply_carryover_filters(findings[:2], prior)
    assert [f.rule_id for f in kept2] == ["C5", "A2"]


def test_prior_carryover_matched_b5_scoop_with_na_placeholder_discarded() -> None:
    prior = [
        UnclosedCarryoverState(
            rule_id="B5",
            person_label="Staff_A",
            state_code="SCOOP_IN_ICE_BIN",
            station_or_target="ice_bin",
            trigger_timestamp_in_clip="04:52",
            trigger_description="Scoop still inside the ice bin",
        )
    ]
    payload = serialize_carryover_payload("OSD 14:05:00 scoop in bin", prior)
    text, states = parse_carryover_payload(payload)
    assert text == "OSD 14:05:00 scoop in bin" and states == prior
    assert parse_carryover_payload("plain summary") == ("plain summary", [])
    assert parse_carryover_payload("x\n[UNCLOSED_STATES_V2]\n{bad\n[/UNCLOSED_STATES_V2]") == ("x", [])

    stats = CarryoverFilterStats()
    ghost = _violation("B5", "N/A", evidence="Ice scoop still in ice bin (carried over)")
    replay = _violation("B5", "00:00", evidence="Continuous state carried over from the prior segment")
    origin_ghost = _violation("B5", "N/A", origin_from_prior_segment=True, evidence="carryover only")
    real = _violation("B5", "00:40", evidence="Staff_B drops a new scoop into the ice bin at 00:40")
    kept = apply_carryover_filters([ghost, replay, origin_ghost, real], states, stats)
    assert [f.timestamp_in_clip for f in kept] == ["00:40"]
    assert stats.ghost_carryover_dropped == 2
    assert stats.origin_without_evidence_dropped == 1


def test_intra_video_static_dedup_station_key_and_one_to_one_compliant_unverified_closure() -> None:
    prior = [
        UnclosedCarryoverState(
            rule_id="B5",
            person_label="Staff_A",
            state_code="SCOOP_IN_ICE_BIN",
            station_or_target="ice_bin",
            already_reported=True,
        )
    ]
    stats = CarryoverFilterStats()
    same_state = _violation("B5", "00:04", evidence="Staff_A scoop still lying in the ice bin")
    other_station = _violation("B5", "00:06", evidence="Staff_B left a scoop flat on the bar stool")
    later_new_action = _violation("B5", "03:10", evidence="Staff_A put the scoop back into the ice bin again")
    kept = apply_carryover_filters([same_state, other_station, later_new_action], prior, stats)
    assert [f.timestamp_in_clip for f in kept] == ["00:06", "03:10"]
    assert stats.static_state_suppressed == 1

    unv_a = _violation("A2", "04:40", disposition=Disposition.UNVERIFIED, on_screen_clock="14:04:40")
    unv_b = _violation("A2", "04:55", disposition=Disposition.UNVERIFIED, on_screen_clock="14:04:55")
    unv_c4 = _violation("C4", "04:58", disposition=Disposition.UNVERIFIED)
    remaining, removed = supersede_prior_unverified(
        [unv_a, unv_b, unv_c4],
        [],
        [ResolvedPriorState(rule_id="A2", state_code="HANDWASH_WINDOW_OPEN", resolution="COMPLIANT")],
    )
    assert removed == 1 and len(remaining) == 2
    assert sum(1 for f in remaining if f.rule_id == "A2") == 1 and unv_c4 in remaining

    confirmed_origin = _violation(
        "A2", "00:12", origin_from_prior_segment=True, on_screen_clock="14:05:12"
    )
    remaining2, removed2 = supersede_prior_unverified([unv_a, unv_b], [confirmed_origin])
    assert removed2 == 1 and remaining2 == [unv_a]  # nearest by OSD (14:04:55) is closed first
    far = _violation("A2", "00:12", origin_from_prior_segment=True, on_screen_clock="15:30:00")
    assert supersede_prior_unverified([unv_a], [far])[1] == 0  # > 300s apart: never paired
    assert supersede_prior_unverified([unv_a], [], [ResolvedPriorState(rule_id="A2", resolution="VIOLATION")])[1] == 0


# ---------------------------------------------------------------------------------------------
# §3.4.1 two-phase checkpoint: clip-only resume
# ---------------------------------------------------------------------------------------------


class _NoCallAuditor:
    def __init__(self) -> None:
        self.calls = 0

    async def analyze_segment(self, *, audit_id, folder_id, segment, prompt_cfg, prior_carryover_summary="", evidence_dir=None):
        self.calls += 1
        raise AssertionError("Gemini must not be re-called for an already inferred slice")


class _ClipGateway:
    def __init__(self) -> None:
        self.uploads: List[Path] = []
        self.durations: List[float] = []

    async def probe_write_access(self, folder_id: str) -> str:
        return folder_id

    async def check_sheet_readable(self, sheet_id: str) -> str:
        return ""

    async def ensure_subfolder(self, parent_folder_id: str, name: str) -> str:
        return "evidence_sub"

    async def upload_evidence_mp4(self, subfolder_id: str, local_path: Path) -> str:
        self.uploads.append(local_path)
        self.durations.append(await probe_media_duration_sec(local_path) or 0.0)
        return f"https://drive.google.com/file/d/clip_{len(self.uploads)}/view"

    async def create_dual_tab_report_sheet(self, parent_folder_id, title, tab1_rows, tab2_rows, **_kw):
        return "sid", "https://docs.google.com/spreadsheets/d/sid/edit"


class _PM:
    async def load_active_config(self, sheet_id=None):
        from cctv_audit import prompt_manager as pm_mod

        return pm_mod.PromptModelConfig(active_model_version="m", active_prompt_version="p", system_instruction="S")


@needs_ffmpeg
def test_checkpoint_clips_incomplete_downloads_source_for_clip_only_without_gemini_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cctv_audit.config import config

    monkeypatch.setattr(config, "local_work_dir", tmp_path / "work", raising=False)
    src = _make_mp4(tmp_path / "src" / "001.mp4", 60.0)
    finding = _violation(
        "A2", "00:10", confirm_timestamp_in_clip="00:35", evidence="trash bag -> cup"
    ).with_segment_context(0, 0.0)
    finding = finding.model_copy(update={"evidence_drive_url": build_source_video_url("vid_ck")})
    unv = _violation("A2", "00:50", disposition=Disposition.UNVERIFIED).with_segment_context(0, 0.0)
    ledger = TokenLedgerRow(
        audit_id="ckp001", auditor_folder_id="fld", video_filename="001.mp4", video_duration_sec=60.0,
        resolution="1280x720", model_version_used="m", prompt_version_used="p", total_token_count=10,
    )
    item = VideoMetadataItem(file_id="vid_ck", filename="001.mp4", width=1280, height=720, duration_sec=60.0, local_path=src)
    job = AuditJob(
        job_id="ckp001",
        user_id="sup@chagee.com",
        folder_id="fld",
        state=JobState.FAILED,
        preflight_report=InspectFolderResponse(
            folder_id="fld", passed=True, total_videos=1, total_duration_sec=60.0, planned_segments_count=1,
            estimated_tokens=0, estimated_cost_usd=0.0, estimated_minutes=1.0, videos=[item], message_to_user="ok",
        ),
        completed_segments={
            "vid_ck:0": SegmentCheckpoint(
                file_id="vid_ck", filename="001.mp4", segment_index=0, findings=[finding, unv],
                ledger_row=ledger, clips_completed=False,
            )
        },
    )
    store = UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="")
    auditor = _NoCallAuditor()
    gateway = _ClipGateway()
    svc = AuditService(
        job_store=store,
        ingestor=VideoIngestor(),
        prompt_manager=_PM(),  # type: ignore[arg-type]
        auditor=auditor,  # type: ignore[arg-type]
        reporter=WorkspaceReporter(gateway=gateway, enable_notification=False),  # type: ignore[arg-type]
    )

    async def _run() -> AuditJob:
        await store.save(job)
        return await svc.start_audit(user_id=job.user_id, job_id=job.job_id, wait_for_completion=True)

    done = asyncio.run(_run())
    assert done.state == JobState.DONE, done.error_message
    assert auditor.calls == 0
    ckpt = done.completed_segments["vid_ck:0"]
    assert ckpt.clips_completed is True
    assert len(gateway.uploads) == 1 and abs(gateway.durations[0] - 31.0) <= 0.5
    clipped, unverified = ckpt.findings
    assert clipped.evidence_drive_url == "https://drive.google.com/file/d/clip_1/view"
    assert (clipped.clip_start_sec, clipped.clip_end_sec, clipped.clip_action_sec, clipped.clip_confirm_sec) == (7.0, 38.0, 3.0, 28.0)
    assert unverified.evidence_drive_url == build_source_video_url("vid_ck")
    assert done.counts_split_v2 is True and (done.violations_found, done.unverified_count, done.red_line_count) == (1, 1, 1)


# ---------------------------------------------------------------------------------------------
# §3.4.2 / §3.4.3 closed-form geometry + real FFmpeg
# ---------------------------------------------------------------------------------------------


@needs_ffmpeg
def test_real_ffmpeg_intra_video_source_cut_cross_video_closed_form_geometry_and_gt_60s_fallback(tmp_path: Path) -> None:
    # Pure geometry (single video).
    point = compute_single_video_clip_window(20.0, None, 60.0)
    assert (point.clip_start, point.clip_end, point.clip_action_sec, point.clip_confirm_sec) == (17.0, 29.0, 3.0, None)
    interval = compute_single_video_clip_window(72.0, 97.0, 120.0)
    assert (interval.clip_start, interval.clip_end, interval.clip_confirm_sec) == (69.0, 100.0, 28.0)
    exact60 = compute_single_video_clip_window(10.0, 64.0, 120.0)
    assert exact60.clip_duration == 60.0 and exact60.capped_at_60s is False
    capped = compute_single_video_clip_window(20.0, 194.0, 240.0)
    assert (capped.clip_start, capped.clip_end, capped.capped_at_60s, capped.clip_confirm_sec) == (17.0, 77.0, True, None)
    assert capped.truncated_reason == "capped_at_60s"
    inverted = compute_single_video_clip_window(25.0, 15.0, 60.0)
    assert (inverted.clip_start, inverted.clip_end) == (22.0, 34.0)
    tail = compute_single_video_clip_window(58.0, None, 60.0)
    assert (tail.clip_start, tail.clip_end, tail.truncated_reason) == (48.0, 60.0, "clamped_video_tail")
    short = compute_single_video_clip_window(4.0, None, 11.0)
    assert (short.clip_start, short.clip_end, short.truncated_reason) == (0.0, 11.0, "short_source_video")
    clamped = compute_single_video_clip_window(500.0, 900.0, 60.0)
    assert 0.0 <= clamped.clip_start <= clamped.clip_end <= 60.0 and clamped.clip_duration == 12.0

    # Pure geometry (cross video).
    stitch = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=48.0,
        curr_duration_sec=60.0, conf_sec=12.0, prev_tail_available=True, adjacent=True,
    )
    assert stitch.mode == "stitch"
    assert (stitch.tail_ss, stitch.tail_dur, stitch.head_dur, stitch.clip_duration) == (45.0, 15.0, 15.0, 30.0)
    assert (stitch.clip_action_sec, stitch.clip_confirm_sec) == (3.0, 27.0)
    tiny = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=59.0,
        curr_duration_sec=60.0, conf_sec=1.0, prev_tail_available=True, adjacent=True,
    )
    assert tiny.mode == "stitch" and tiny.clip_duration == 12.0
    over = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=15.0,
        curr_duration_sec=60.0, conf_sec=27.0, prev_tail_available=True, adjacent=True,
    )
    assert over.mode == "stitch" and over.clip_duration == 60.0 and over.capped_at_60s is True
    assert over.clip_confirm_sec == 57.0
    head_too_long = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=15.0,
        curr_duration_sec=120.0, conf_sec=70.0, prev_tail_available=True, adjacent=True,
    )
    assert head_too_long.mode == "fallback" and head_too_long.fallback_reason == "cross_video_span_gt_60s"
    assert (head_too_long.clip_start, head_too_long.clip_end) == (13.0, 73.0)
    missing = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=48.0,
        curr_duration_sec=60.0, conf_sec=15.0, prev_tail_available=False, adjacent=True,
    )
    assert (missing.mode, missing.fallback_reason, missing.clip_start, missing.clip_end) == ("fallback", "missing_prior_tail", 0.0, 18.0)
    non_adj = compute_cross_video_stitch_window(
        prev_duration_sec=60.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=48.0,
        curr_duration_sec=60.0, conf_sec=15.0, prev_tail_available=True, adjacent=False,
    )
    assert non_adj.fallback_reason == "non_adjacent_videos"

    # Real FFmpeg cut + stitch with ffprobe verification.
    src_prev = _make_mp4(tmp_path / "001.mp4", 60.0)
    src_curr = _make_mp4(tmp_path / "002.mp4", 60.0)

    async def _run() -> tuple[float, float, float]:
        out_cut = tmp_path / "cut31.mp4"
        assert await cut_continuous_clip(src_curr, 7.0, 31.0, out_cut)
        out_stitch = tmp_path / "stitch30.mp4"
        assert await stitch_cross_video_clip(src_prev, stitch.tail_ss, stitch.tail_dur, src_curr, stitch.head_dur, out_stitch)
        out_capped = tmp_path / "stitch60.mp4"
        assert await stitch_cross_video_clip(src_prev, over.tail_ss, over.tail_dur, src_curr, over.head_dur, out_capped)
        return (
            await probe_media_duration_sec(out_cut) or 0.0,
            await probe_media_duration_sec(out_stitch) or 0.0,
            await probe_media_duration_sec(out_capped) or 0.0,
        )

    d_cut, d_stitch, d_capped = asyncio.run(_run())
    assert abs(d_cut - 31.0) <= 0.5
    assert abs(d_stitch - 30.0) <= 0.5
    assert abs(d_capped - 60.0) <= 0.5 and d_capped <= 60.5
    probe = json.loads(
        subprocess.run(
            [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", str(tmp_path / "stitch30.mp4")],
            capture_output=True, text=True, check=True,
        ).stdout
    )
    vstream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (vstream["width"], vstream["height"], vstream["codec_name"]) == (1280, 720, "h264")
    assert not any(s["codec_type"] == "audio" for s in probe["streams"])


# ---------------------------------------------------------------------------------------------
# §1.3 / §3.5 Tab1 Col H readable anchor
# ---------------------------------------------------------------------------------------------


def test_tab1_col_h_readable_anchor_stripped_before_osd_and_staff_extraction() -> None:
    from cctv_audit import portal
    from cctv_audit.workspace_reporter import WorkspaceReporter

    def _clip(f: Finding, window: Any, **extra: Any) -> Finding:
        from cctv_audit.agentic_auditor import apply_clip_window

        return apply_clip_window(f, window).model_copy(update=extra)

    interval = _clip(
        _violation("A2", "01:12", confirm_timestamp_in_clip="01:37", evidence="Staff A touched trash bag").with_segment_context(0, 0.0),
        compute_single_video_clip_window(72.0, 97.0, 300.0),
    )
    point = _clip(
        _violation("C4", "01:12", evidence="Staff A phone use").with_segment_context(0, 0.0),
        compute_single_video_clip_window(72.0, None, 300.0),
    )
    capped = _clip(
        _violation("A2", "00:20", confirm_timestamp_in_clip="03:10", evidence="Staff A floor -> cup").with_segment_context(0, 0.0),
        compute_single_video_clip_window(20.0, 190.0, 300.0),
    )
    # A prior filename carrying an OSD-like clock and a staff-like token must never leak into the card.
    stitched = _clip(
        _violation("A2", "00:12", confirm_timestamp_in_clip="00:12", origin_from_prior_segment=True, evidence="Staff A grabbed cup unwashed").with_segment_context(0, 0.0),
        compute_cross_video_stitch_window(
            prev_duration_sec=300.0, prev_last_slice_offset_sec=0.0, trigger_local_sec=290.0,
            curr_duration_sec=300.0, conf_sec=12.0, prev_tail_available=True, adjacent=True,
        ),
        stitched_from_prior_video="Staff9_cam_14:05:00.mp4",
        origin_timestamp_in_clip="04:50",
    )
    failed = _violation("B5", "01:12", evidence="Staff A scoop in bin", clip_fallback_reason="upload_failed").with_segment_context(0, 0.0)
    unverified = _violation(
        "A2", "04:50", disposition=Disposition.UNVERIFIED, evidence="Staff B touched floor",
        unverified_observed="04:50 floor touch", unverified_missing="handwash before prep",
    ).with_segment_context(0, 0.0)

    rows = WorkspaceReporter(gateway=None, enable_notification=False).build_tab1_rows(
        "aud1", "002.mp4", [interval, point, capped, stitched, failed, unverified], "src002"
    )
    col_h = [r.evidence_description for r in rows]
    assert col_h[0].endswith("\n📍 Clip 00:03->00:28 (Source 01:12->01:37 · 31s)")
    assert col_h[1].endswith("\n📍 Clip 00:03 (Source 01:12 · 12s)")
    assert col_h[2].endswith("\n📍 Clip 00:03->01:00 (Source 00:20->03:10 · 60s cap; confirm @Source 03:10)")
    assert col_h[3].endswith("\n📍 Clip 00:03->00:25 (Prior Staff9_cam_14:05:00.mp4 @04:50 -> Curr @00:12 · 28s stitched)")
    assert col_h[4].endswith("\n📍 Full 5m Source Video (Action @01:12; clip fallback: upload failed)")
    assert "Observed: 04:50 floor touch | To verify: handwash before prep" in col_h[5]
    assert col_h[5].endswith("📍 Full 5m Source Video (Action @04:50)")
    # Col C composite key and Col F severity are untouched by the anchor.
    assert [r.timestamp_in_clip for r in rows][:2] == ["01:12 (Slice#0 @01:12)", "01:12 (Slice#0 @01:12)"]
    assert {r.severity for r in rows} <= {"RED_LINE", "NORMAL"}

    tab1 = [
        [r.audit_id, r.video_filename, r.timestamp_in_clip, r.rule_id, r.disposition, r.severity,
         r.confidence, r.evidence_description, r.evidence_drive_url, r.human_review_status, r.human_review_note]
        for r in rows
    ]
    assert all(len(row) == 11 for row in tab1)
    cards, _ledger = portal._build_findings_and_ledger_from_rows(
        audit_id="aud1", tab1_rows=tab1, tab2_rows=[], sop_catalog=[]
    )
    st_card = cards[3]
    assert st_card["osd_clock"] == ""  # "14:05:00" in the prior filename was stripped first
    assert all("Staff9" not in s for s in st_card["staff_list"])
    assert "📍" not in st_card["description"]
    assert (st_card["stitched_from_prior_video"], st_card["prior_timestamp_mmss"]) == ("Staff9_cam_14:05:00.mp4", "04:50")
    assert (cards[0]["clip_action_mmss"], cards[0]["clip_confirm_mmss"], cards[0]["clip_duration_sec"]) == ("00:03", "00:28", 31)
    assert cards[2]["clip_capped_at_60s"] is True and cards[2]["source_confirm_mmss"] == "03:10"
    assert cards[4]["full_source_video"] is True
    assert cards[5]["full_source_video"] is True
    assert (cards[5]["unverified_observed"], cards[5]["unverified_missing"]) == ("04:50 floor touch", "handwash before prep")


# ---------------------------------------------------------------------------------------------
# Referee Round-1 fixes (M3-H-01, M3-H-03, M3-M-01, M3-M-02)
# ---------------------------------------------------------------------------------------------


class _OriginOnLastVideoAuditor:
    """Only the 3rd video is inferred: an A2 confirmed at 00:08 whose trigger is in 002.mp4 (confirm '')."""

    def __init__(self) -> None:
        self.calls: List[str] = []

    async def analyze_segment(self, *, audit_id, folder_id, segment, prompt_cfg, prior_carryover_summary="", evidence_dir=None):
        self.calls.append(segment.source_filename)
        finding = _violation(
            "A2", "00:08", origin_from_prior_segment=True, evidence="Staff A grabbed cup without washing"
        ).with_segment_context(segment.segment_index, segment.start_offset_sec)
        ledger = TokenLedgerRow(
            audit_id=audit_id, auditor_folder_id=folder_id, video_filename=segment.source_filename,
            video_duration_sec=segment.duration_sec, resolution="1280x720", model_version_used="m",
            prompt_version_used="p", total_token_count=10,
        )
        return WindowResult(calibrated_wall_clock_start="14:02:00", findings=[finding]), ledger


@needs_ffmpeg
def test_round1_multi_video_lazy_prior_slice_isolation_global_anchors_and_work_dir_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cctv_audit import audit_service as audit_service_mod
    from cctv_audit.config import config

    work_root = tmp_path / "work"
    monkeypatch.setattr(config, "local_work_dir", work_root, raising=False)
    slice_001 = _make_mp4(tmp_path / "gcs" / "s001.mp4", 30.0)
    slice_002 = _make_mp4(tmp_path / "gcs" / "s002.mp4", 60.0)
    src_003 = _make_mp4(tmp_path / "src" / "003.mp4", 60.0)
    blobs = {"gs://bkt/jobs/media/r1/v1/seg_0.mp4": slice_001, "gs://bkt/jobs/media/r1/v2/seg_0.mp4": slice_002}
    downloads: List[tuple[str, str]] = []

    def _fake_download(uri: str, dest: Path, timeout_sec: float = 300.0) -> bool:
        downloads.append((uri, dest.name))
        shutil.copyfile(blobs[uri], dest)
        return True

    monkeypatch.setattr(audit_service_mod, "_download_gcs_object_to_path", _fake_download)

    def _ledger(name: str) -> TokenLedgerRow:
        return TokenLedgerRow(
            audit_id="r1", auditor_folder_id="fld", video_filename=name, video_duration_sec=60.0,
            resolution="1280x720", model_version_used="m", prompt_version_used="p", total_token_count=10,
        )

    def _ckpt(fid: str, name: str, uri: str, dur: float, clock: str) -> SegmentCheckpoint:
        return SegmentCheckpoint(
            file_id=fid, filename=name, segment_index=0, ledger_row=_ledger(name),
            unclosed_states=[UnclosedCarryoverState(rule_id="A2", state_code="HANDWASH_WINDOW_OPEN", trigger_timestamp_in_clip="00:48")],
            slice_gcs_uri=uri, slice_duration_sec=dur, calibrated_wall_clock_start=clock,
        )

    items = [
        VideoMetadataItem(file_id="v1", filename="001.mp4", width=1280, height=720, duration_sec=30.0, local_path=slice_001),
        VideoMetadataItem(file_id="v2", filename="002.mp4", width=1280, height=720, duration_sec=60.0, local_path=slice_002),
        VideoMetadataItem(file_id="v3", filename="003.mp4", width=1280, height=720, duration_sec=60.0, local_path=src_003),
    ]
    job = AuditJob(
        job_id="r1",
        user_id="sup@chagee.com",
        folder_id="fld",
        state=JobState.FAILED,
        preflight_report=InspectFolderResponse(
            folder_id="fld", passed=True, total_videos=3, total_duration_sec=150.0, planned_segments_count=3,
            estimated_tokens=0, estimated_cost_usd=0.0, estimated_minutes=1.0, videos=items, message_to_user="ok",
        ),
        completed_segments={
            "v1:0": _ckpt("v1", "001.mp4", "gs://bkt/jobs/media/r1/v1/seg_0.mp4", 30.0, "14:00:00"),
            "v2:0": _ckpt("v2", "002.mp4", "gs://bkt/jobs/media/r1/v2/seg_0.mp4", 60.0, "14:01:00"),
        },
    )
    store = UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="")
    auditor = _OriginOnLastVideoAuditor()
    gateway = _ClipGateway()
    svc = AuditService(
        job_store=store,
        ingestor=VideoIngestor(),
        prompt_manager=_PM(),  # type: ignore[arg-type]
        auditor=auditor,  # type: ignore[arg-type]
        reporter=WorkspaceReporter(gateway=gateway, enable_notification=False),  # type: ignore[arg-type]
    )

    async def _run() -> AuditJob:
        await store.save(job)
        return await svc.start_audit(user_id=job.user_id, job_id=job.job_id, wait_for_completion=True)

    done = asyncio.run(_run())
    assert done.state == JobState.DONE, done.error_message
    assert auditor.calls == ["003.mp4"]
    # Only 002.mp4 (the video immediately before 003.mp4) is fetched, into a per-video name.
    assert [uri for uri, _ in downloads] == ["gs://bkt/jobs/media/r1/v2/seg_0.mp4"]
    assert downloads[0][1] == "prev_last_slice_v2.mp4"
    stitched = done.completed_segments["v3:0"].findings[0]
    assert stitched.stitched_from_prior_video == "002.mp4"
    # 002[45..60] (15s) + 003[0..11] (11s) = 26s; global prior trigger, confirm = the visible moment.
    assert abs(gateway.durations[0] - 26.0) <= 0.5
    assert stitched.origin_timestamp_in_clip == "00:48"
    assert stitched.confirm_global_offset_sec == 8.0
    col_h = WorkspaceReporter(gateway=None, enable_notification=False).build_tab1_rows("r1", "003.mp4", [stitched])[0]
    assert "(Prior 002.mp4 @00:48 -> Curr @00:08 · 26s stitched)" in col_h.evidence_description
    # §3.4.3: the whole per-job work dir (tail, fetched slices, evidence) is freed.
    assert not (work_root / "r1").exists()


def test_round1_osd_contiguity_gate_strict_station_and_case_b_window() -> None:
    from cctv_audit.agentic_auditor import osd_clock_plus_seconds, osd_clocks_contiguous, parse_carryover_prior_end_osd

    assert osd_clocks_contiguous("14:05:00", "14:09:59") is True
    assert osd_clocks_contiguous("08:05:00", "14:00:00") is False
    assert osd_clocks_contiguous("23:59:00", "00:01:00") is True  # midnight wrap
    assert osd_clocks_contiguous("2026-11-24 14:05:00", "25-11-2026 14:05:10") is False  # different dates
    assert osd_clocks_contiguous("", "14:00:00") is True  # unknown clock: contiguous
    assert osd_clock_plus_seconds("24-11-2026 23:59:30", 60.0) == "2026-11-25 00:00:30"
    states = [UnclosedCarryoverState(rule_id="B5", state_code="SCOOP_IN_ICE_BIN", already_reported=True)]
    payload = serialize_carryover_payload("summary", states, "14:05:00")
    assert parse_carryover_payload(payload) == ("summary", states)
    assert parse_carryover_prior_end_osd(payload) == "14:05:00"

    # M3-M-02: an equipment-bound state (no person) at `ice_bin` never suppresses a new violation
    # whose evidence names another station.
    ice_bin = [UnclosedCarryoverState(rule_id="B5", state_code="SCOOP_IN_ICE_BIN", station_or_target="ice_bin", already_reported=True)]
    kept = apply_carryover_filters(
        [_violation("B5", "00:05", evidence="Scoop left flat on the bar stool"),
         _violation("B5", "00:06", evidence="Scoop still standing in the ice bin")],
        ice_bin,
    )
    assert [f.timestamp_in_clip for f in kept] == ["00:05"]

    # M3-M-01 Filter 3 case B: the resolved moment's OSD (start + resolved ts) must be <= 300s from the
    # prior UNVERIFIED; without clocks the LATEST prior UNVERIFIED is closed.
    old = _violation("A2", "00:10", disposition=Disposition.UNVERIFIED, on_screen_clock="08:00:10").with_segment_context(0, 0.0)
    resolved = [ResolvedPriorState(rule_id="A2", resolution="COMPLIANT", resolved_timestamp_in_clip="00:05")]
    assert supersede_prior_unverified([old], [], resolved, current_wall_clock_start="14:00:00")[1] == 0
    near = _violation("A2", "04:58", disposition=Disposition.UNVERIFIED, on_screen_clock="13:59:58").with_segment_context(0, 0.0)
    assert supersede_prior_unverified([near], [], resolved, current_wall_clock_start="14:00:00")[1] == 1
    early = _violation("A2", "00:20", disposition=Disposition.UNVERIFIED).with_segment_context(0, 0.0)
    late = _violation("A2", "04:50", disposition=Disposition.UNVERIFIED).with_segment_context(0, 0.0)
    remaining, removed = supersede_prior_unverified([early, late], [], resolved)
    assert removed == 1 and remaining == [early]


def test_round1_analyze_segment_ignores_non_contiguous_carryover(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from cctv_audit import agentic_auditor
    from cctv_audit import prompt_manager as pm_mod
    from cctv_audit.video_ingestor import VideoSliceSegment

    findings = [_violation("B5", "00:05", evidence="Scoop placed into the ice bin")]

    def _resp(start: str) -> Any:
        win = WindowResult(calibrated_wall_clock_start=start, findings=findings)
        return SimpleNamespace(parsed=win, text=win.model_dump_json(), usage_metadata=None)

    starts: List[str] = []

    async def _fake_gen(**kwargs: Any) -> Any:
        return _resp(starts[-1])

    monkeypatch.setattr(agentic_auditor, "generate_content_with_retry", _fake_gen)
    seg = VideoSliceSegment(
        source_file_id="v2", source_filename="002.mp4", segment_index=0, start_offset_sec=0.0,
        end_offset_sec=300.0, gcs_uri="gs://bkt/seg.mp4",
    )
    cfg = pm_mod.PromptModelConfig(active_model_version="gemini-2.5-flash", active_prompt_version="p", system_instruction="S")
    payload = serialize_carryover_payload(
        "OSD 08:05:00 scoop in bin",
        [UnclosedCarryoverState(rule_id="B5", state_code="SCOOP_IN_ICE_BIN", station_or_target="ice_bin", already_reported=True)],
        "08:05:00",
    )

    async def _run(start: str) -> int:
        starts.append(start)
        win, _ledger = await agentic_auditor.AgenticAuditor().analyze_segment(
            audit_id="a", folder_id="f", segment=seg, prompt_cfg=cfg, prior_carryover_summary=payload
        )
        return len(win.findings)

    assert asyncio.run(_run("08:05:30")) == 0  # contiguous: already-reported static state suppressed
    assert asyncio.run(_run("14:00:00")) == 1  # 6h later: carryover ignored, the new B5 is kept
