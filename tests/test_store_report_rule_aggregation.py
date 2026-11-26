"""Store-report Plan A: one formal Finding per (video, rule_id) before clip cutting & Tab1 writing,
plus the portal video modal's dual Drive links (evidence clip + 5m original source video).

`AgenticAuditor.analyze_segment` (the eval golden-set path) must keep fine-grained sub-clause findings.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cctv_audit import portal
from cctv_audit.agentic_auditor import (
    Disposition,
    Finding,
    ResolvedPriorState,
    Severity,
    TokenLedgerRow,
    WindowResult,
    aggregate_video_findings_by_rule,
    aggregated_item_marker,
    deduplicate_overlapping_findings,
    probe_media_duration_sec,
)
from cctv_audit.audit_service import AuditService
from cctv_audit.gcs_gateway import build_source_video_url
from cctv_audit.jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from cctv_audit.video_ingestor import InspectFolderResponse, VideoIngestor, VideoMetadataItem
from cctv_audit.workspace_reporter import WorkspaceReporter

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not installed")

SCOOP = "Staff_A left the ice scoop inside the ice bin after scooping (OSD 14:02:57)"
LID = "Ice bin lid left open after Staff_A scooped ice (OSD 14:02:59)"


def _f(
    rule_id: str,
    ts: str,
    *,
    seg: int = 0,
    start: float = 0.0,
    disposition: Disposition = Disposition.CONFIRMED,
    severity: Severity = Severity.NORMAL,
    **kw: Any,
) -> Finding:
    return (
        Finding(rule_id=rule_id, disposition=disposition, severity=severity, timestamp_in_clip=ts, **kw)
        .sanitise()
        .with_segment_context(seg, start)
    )


# ---------------------------------------------------------------------------------------------
# Pure aggregation
# ---------------------------------------------------------------------------------------------


def test_same_video_same_rule_aggregates_highest_severity_max_conf_span_and_numbered_evidence() -> None:
    scoop = _f("B5", "02:57", severity=Severity.RED_LINE, confidence=0.82, evidence=SCOOP)
    lid = _f("B5", "02:59", confirm_timestamp_in_clip="03:20", confidence=0.91, evidence=LID,
             disposition=Disposition.SUSPECTED)
    out = aggregate_video_findings_by_rule([lid, scoop])
    assert len(out) == 1
    agg = out[0]
    assert agg.rule_id == "B5"
    assert agg.severity == Severity.RED_LINE  # 就高原则
    assert agg.disposition == Disposition.CONFIRMED
    assert agg.confidence == 0.91
    assert agg.global_offset_sec == 177.0 and agg.timestamp_in_clip.startswith("02:57")
    # Round 92: the clip anchors at the RED_LINE member's own moment (no 02:57 -> 03:20 stretch).
    assert agg.confirm_global_offset_sec is None and agg.confirm_timestamp_in_clip == ""
    lines = agg.evidence.split("\n")
    assert lines[0] == f"① [RED_LINE · 02:57] {SCOOP}"
    assert lines[1] == f"② [NORMAL · 02:59] {LID}"
    # Idempotent: re-aggregating its own output is a no-op.
    again = aggregate_video_findings_by_rule(out)
    assert again == out
    # Re-aggregating with a further item renumbers instead of nesting markers.
    third = _f("B5", "04:10", evidence="Scoop handle touching ice")
    three = aggregate_video_findings_by_rule(out + [third])
    assert len(three) == 1 and [ln[:1] for ln in three[0].evidence.split("\n")] == ["①", "②", "③"]
    assert aggregated_item_marker(11) == "(11)"


def test_different_rules_unverified_and_non_violations_stay_separate() -> None:
    a1 = _f("A1", "00:10", evidence="Staff_A touched trash bin")
    b5 = _f("B5", "01:00", evidence=SCOOP)
    c3 = _f("C3", "02:00", evidence="Staff_B eating at the bar")
    assert aggregate_video_findings_by_rule([a1, b5, c3]) == [a1, b5, c3]

    confirmed = _f("A2", "00:20", evidence="Staff_A gloved without handwash")
    confirmed2 = _f("A2", "03:20", evidence="Staff_B gloved without handwash", severity=Severity.RED_LINE)
    unv = _f("A2", "04:50", disposition=Disposition.UNVERIFIED, evidence="Staff_C left frame after trash")
    unv2 = _f("A2", "04:55", disposition=Disposition.UNVERIFIED, evidence="Staff_D left frame")
    compliant = _f("A2", "01:00", disposition=Disposition.COMPLIANT)
    out = aggregate_video_findings_by_rule([confirmed, unv, compliant, confirmed2, unv2])
    assert [f.disposition for f in out] == [
        Disposition.CONFIRMED, Disposition.UNVERIFIED, Disposition.COMPLIANT, Disposition.UNVERIFIED
    ]
    assert out[0].severity == Severity.RED_LINE and out[0].evidence.startswith("① ")
    assert out[1] is unv and out[3] is unv2


def test_reset_clips_clears_single_item_bindings_else_keeps_best_existing_clip() -> None:
    a = _f("C4", "00:10", evidence="Staff_A mask below nose").model_copy(
        update={"evidence_drive_url": "https://drive.google.com/file/d/clipA/view", "clip_duration_sec": 12.0}
    )
    b = _f("C4", "01:10", evidence="Staff_A using phone", severity=Severity.RED_LINE)
    reset = aggregate_video_findings_by_rule([a, b], reset_clips=True)[0]
    assert reset.evidence_drive_url is None and reset.clip_duration_sec is None
    kept = aggregate_video_findings_by_rule([b.model_copy(), a], reset_clips=False)[0]
    assert kept.evidence_drive_url == "https://drive.google.com/file/d/clipA/view"


def test_origin_row_anchors_the_aggregate_so_cross_slice_closure_and_stitch_survive() -> None:
    normal = _f("A2", "00:40", seg=1, start=60.0, evidence="Staff_B gloved without handwash")
    origin = _f("A2", "00:50", seg=1, start=60.0, origin_from_prior_segment=True,
                evidence="Staff_A resumed work without handwash")
    agg = aggregate_video_findings_by_rule([normal, origin])[0]
    # Round 92: equal severity -> the earliest NON-origin member anchors the single clip (no span).
    assert agg.origin_from_prior_segment is False and agg.segment_index == 1
    assert agg.global_offset_sec == 100.0 and agg.confirm_global_offset_sec is None
    # All members origin -> the earliest origin member anchors and keeps its origin flag.
    origin2 = _f("A2", "00:55", seg=1, start=60.0, origin_from_prior_segment=True, evidence="Staff_C resumed")
    only_origin = aggregate_video_findings_by_rule([origin2, origin])[0]
    assert only_origin.origin_from_prior_segment is True and only_origin.global_offset_sec == 110.0


def test_dedup_first_then_aggregate_never_double_lists_an_overlap_duplicate() -> None:
    # The same B5 scoop event seen by slices 0 and 1 inside the overlap zone + a distinct lid event.
    s0 = _f("B5", "01:05", seg=0, start=0.0, severity=Severity.RED_LINE, evidence=SCOOP, on_screen_clock="14:01:05")
    s1 = _f("B5", "00:06", seg=1, start=60.0, severity=Severity.RED_LINE, evidence=SCOOP, on_screen_clock="14:01:06")
    lid = _f("B5", "00:30", seg=1, start=60.0, evidence=LID, on_screen_clock="14:01:30")
    deduped = deduplicate_overlapping_findings([s0, s1, lid], overlap_window_sec=10.0)
    agg = aggregate_video_findings_by_rule(deduped)
    assert len(agg) == 1 and agg[0].evidence.count("\n") == 1  # exactly ① and ②


def test_analyze_segment_raw_output_keeps_distinct_subclauses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eval golden-set path: `analyze_segment` never collapses distinct same-rule sub-clauses (R11)."""
    from types import SimpleNamespace

    from cctv_audit import agentic_auditor
    from cctv_audit import prompt_manager as pm_mod
    from cctv_audit.video_ingestor import VideoSliceSegment

    raw = [
        Finding(rule_id="B5", disposition=Disposition.CONFIRMED, severity=Severity.RED_LINE,
                timestamp_in_clip="02:57", evidence=SCOOP),
        Finding(rule_id="B5", disposition=Disposition.CONFIRMED, severity=Severity.NORMAL,
                timestamp_in_clip="02:59", evidence=LID),
    ]

    async def _fake_gen(**kwargs: Any) -> Any:
        win = WindowResult(findings=raw)
        return SimpleNamespace(parsed=win, text=win.model_dump_json(), usage_metadata=None)

    monkeypatch.setattr(agentic_auditor, "generate_content_with_retry", _fake_gen)
    seg = VideoSliceSegment(
        source_file_id="v1", source_filename="001.mp4", segment_index=0, start_offset_sec=0.0,
        end_offset_sec=300.0, gcs_uri="gs://bkt/seg.mp4",
    )
    cfg = pm_mod.PromptModelConfig(active_model_version="gemini-2.5-flash", active_prompt_version="p", system_instruction="S")
    win, _ = asyncio.run(
        agentic_auditor.AgenticAuditor().analyze_segment(audit_id="a", folder_id="f", segment=seg, prompt_cfg=cfg)
    )
    b5 = [f for f in win.findings if f.rule_id == "B5"]
    assert len(b5) == 2 and not any("①" in f.evidence for f in b5)
    eval_src = (Path(__file__).resolve().parents[1] / "eval" / "run_gcp_round.py").read_text(encoding="utf-8")
    assert "aggregate_video_findings_by_rule" not in eval_src


# ---------------------------------------------------------------------------------------------
# AuditService pipeline: aggregation BEFORE clip cutting/uploading and BEFORE Sheet rows
# ---------------------------------------------------------------------------------------------


def _make_mp4(dest: Path, duration_sec: float, fps: int = 5) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            f"testsrc=duration={duration_sec}:size=320x180:rate={fps}", "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", str(fps), "-an", str(dest),
        ],
        check=True,
        timeout=60,
    )
    return dest


class _NoCallAuditor:
    calls = 0

    async def analyze_segment(self, **_kw: Any) -> Any:
        type(self).calls += 1
        raise AssertionError("Gemini must not be re-called for an already inferred slice")


class _Gateway:
    def __init__(self) -> None:
        self.uploads: List[Path] = []
        self.tab1_rows: List[List[Any]] = []

    async def probe_write_access(self, folder_id: str) -> str:
        return folder_id

    async def check_sheet_readable(self, sheet_id: str) -> str:
        return ""

    async def ensure_subfolder(self, parent_folder_id: str, name: str) -> str:
        return "evidence_sub"

    async def upload_evidence_mp4(self, subfolder_id: str, local_path: Path) -> str:
        self.uploads.append(local_path)
        return f"https://drive.google.com/file/d/clip_{len(self.uploads)}/view"

    async def create_dual_tab_report_sheet(self, parent_folder_id, title, tab1_rows, tab2_rows, **_kw):
        self.tab1_rows = [list(r.model_dump().values()) if hasattr(r, "model_dump") else list(r) for r in tab1_rows]
        return "sid", "https://docs.google.com/spreadsheets/d/sid/edit"


class _PM:
    async def load_active_config(self, sheet_id=None):
        from cctv_audit import prompt_manager as pm_mod

        return pm_mod.PromptModelConfig(active_model_version="m", active_prompt_version="p", system_instruction="S")


def _ledger(job_id: str, name: str) -> TokenLedgerRow:
    return TokenLedgerRow(
        audit_id=job_id, auditor_folder_id="fld", video_filename=name, video_duration_sec=60.0,
        resolution="320x180", model_version_used="m", prompt_version_used="p", total_token_count=10,
    )


def _run_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    videos: List[VideoMetadataItem],
    segments: Dict[str, SegmentCheckpoint],
    job_id: str = "agg001",
) -> tuple[AuditJob, _Gateway]:
    from cctv_audit.config import config

    monkeypatch.setattr(config, "local_work_dir", tmp_path / "work", raising=False)
    job = AuditJob(
        job_id=job_id,
        user_id="sup@chagee.com",
        folder_id="fld",
        state=JobState.FAILED,
        preflight_report=InspectFolderResponse(
            folder_id="fld", passed=True, total_videos=len(videos),
            total_duration_sec=sum(v.duration_sec for v in videos), planned_segments_count=len(segments),
            estimated_tokens=0, estimated_cost_usd=0.0, estimated_minutes=1.0, videos=videos, message_to_user="ok",
        ),
        completed_segments=segments,
    )
    store = UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="")
    gateway = _Gateway()
    svc = AuditService(
        job_store=store,
        ingestor=VideoIngestor(),
        prompt_manager=_PM(),  # type: ignore[arg-type]
        auditor=_NoCallAuditor(),  # type: ignore[arg-type]
        reporter=WorkspaceReporter(gateway=gateway, enable_notification=False),  # type: ignore[arg-type]
    )

    async def _run() -> AuditJob:
        await store.save(job)
        return await svc.start_audit(user_id=job.user_id, job_id=job.job_id, wait_for_completion=True)

    done = asyncio.run(_run())
    assert done.state == JobState.DONE, done.error_message
    return done, gateway


def _ckpt(job_id: str, vid: VideoMetadataItem, idx: int, findings: List[Finding], **kw: Any) -> SegmentCheckpoint:
    return SegmentCheckpoint(
        file_id=vid.file_id, filename=vid.filename, segment_index=idx, findings=findings,
        ledger_row=_ledger(job_id, vid.filename), clips_completed=False, **kw,
    )


@needs_ffmpeg
def test_pipeline_same_video_b5_scoop_and_lid_one_row_one_clip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _make_mp4(tmp_path / "src" / "001.mp4", 60.0)
    vid = VideoMetadataItem(file_id="vid1", filename="001.mp4", width=320, height=180, duration_sec=60.0, local_path=src)
    scoop = _f("B5", "00:20", severity=Severity.RED_LINE, confidence=0.8, evidence=SCOOP)
    lid = _f("B5", "00:24", confirm_timestamp_in_clip="00:30", confidence=0.9, evidence=LID)
    done, gw = _run_resume(tmp_path, monkeypatch, [vid], {"vid1:0": _ckpt("agg001", vid, 0, [scoop, lid])})
    assert _NoCallAuditor.calls == 0
    assert len(gw.uploads) == 1  # ONE unified clip cut & uploaded, not one per sub-item
    ckpt = done.completed_segments["vid1:0"]
    assert ckpt.clips_completed is True and ckpt.video_aggregated is True
    (row,) = ckpt.findings
    assert row.severity == Severity.RED_LINE and row.confidence == 0.9
    assert row.evidence_drive_url == "https://drive.google.com/file/d/clip_1/view"
    # Round 92: the clip shows the RED_LINE scoop's own moment (B5 is non-causal: <= 20s, no span
    # stretched to the lid's 00:30 confirm).
    assert row.clip_action_sec is not None and row.clip_confirm_sec is None
    assert row.clip_capped_at_60s is False and 0 < row.clip_duration_sec <= 20.0 + 0.5
    assert len(gw.tab1_rows) == 1 and gw.tab1_rows[0][3] == "B5" and gw.tab1_rows[0][5] == "RED_LINE"
    assert "① [RED_LINE · 00:20]" in gw.tab1_rows[0][7] and "② [NORMAL · 00:24]" in gw.tab1_rows[0][7]
    clean, anchor = portal.split_tab1_col_h_description(gw.tab1_rows[0][7])
    assert clean.startswith("① ") and "②" in clean and "📍" not in clean and anchor["clip_duration_sec"] > 0
    assert (done.violations_found, done.red_line_count) == (1, 1)


@needs_ffmpeg
def test_pipeline_cross_rule_cross_video_and_unverified_stay_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v1 = VideoMetadataItem(file_id="vidA", filename="001.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "001.mp4", 60.0))
    v2 = VideoMetadataItem(file_id="vidB", filename="002.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "002.mp4", 60.0))
    a1 = _f("A1", "00:05", evidence="Staff_A touched trash bin lid")
    b5 = _f("B5", "00:15", severity=Severity.RED_LINE, evidence=SCOOP)
    c3 = _f("C3", "00:25", evidence="Staff_B eating behind the bar")
    a2 = _f("A2", "00:35", severity=Severity.RED_LINE, evidence="Staff_C gloved without handwash")
    a2_unv = _f("A2", "00:55", disposition=Disposition.UNVERIFIED, evidence="Staff_D left frame after trash")
    b5_v2 = _f("B5", "00:10", severity=Severity.RED_LINE, evidence=SCOOP)
    done, gw = _run_resume(
        tmp_path, monkeypatch, [v1, v2],
        {
            "vidA:0": _ckpt("agg002", v1, 0, [a1, b5, c3, a2, a2_unv]),
            "vidB:0": _ckpt("agg002", v2, 0, [b5_v2]),
        },
        job_id="agg002",
    )
    rows = [(r[1], r[3], r[4]) for r in gw.tab1_rows]
    assert sorted(rows) == sorted([
        ("001.mp4", "A1", "CONFIRMED"), ("001.mp4", "B5", "CONFIRMED"), ("001.mp4", "C3", "CONFIRMED"),
        ("001.mp4", "A2", "CONFIRMED"), ("001.mp4", "A2", "UNVERIFIED"), ("002.mp4", "B5", "CONFIRMED"),
    ])
    assert len(gw.uploads) == 5  # 4 formal rows in 001 + 1 in 002; UNVERIFIED binds the source video
    unv_row = next(r for r in gw.tab1_rows if r[4] == "UNVERIFIED")
    assert unv_row[8] == build_source_video_url("vidA")
    assert (done.violations_found, done.unverified_count) == (5, 1)


@needs_ffmpeg
def test_pipeline_two_slices_intra_video_supersede_then_aggregate_and_resume_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cctv_audit.config import config

    monkeypatch.setattr(config, "segment_duration_sec", 70, raising=False)
    monkeypatch.setattr(config, "segment_overlap_sec", 10, raising=False)
    src = _make_mp4(tmp_path / "src" / "001.mp4", 120.0)
    vid = VideoMetadataItem(file_id="vid2", filename="001.mp4", width=320, height=180, duration_sec=120.0, local_path=src)
    # Slice 0 (0-70s): formal A2 + truncated UNVERIFIED A2 at the end.
    a2_s0 = _f("A2", "00:20", seg=0, start=0.0, severity=Severity.RED_LINE, evidence="Staff_A gloved without handwash")
    unv_s0 = _f("A2", "01:05", seg=0, start=0.0, disposition=Disposition.UNVERIFIED,
                evidence="Staff_B touched trash then left frame")
    # Slice 1 (60-120s): a confirmed origin A2 closing the UNVERIFIED + another formal A2.
    origin_s1 = _f("A2", "00:15", seg=1, start=60.0, origin_from_prior_segment=True,
                   evidence="Staff_B resumed cup handling without handwash")
    a2_s1 = _f("A2", "00:40", seg=1, start=60.0, evidence="Staff_C gloved without handwash")
    segs = {
        "vid2:0": _ckpt("agg003", vid, 0, [a2_s0, unv_s0], slice_start_offset_sec=0.0, slice_duration_sec=70.0),
        "vid2:1": _ckpt("agg003", vid, 1, [origin_s1, a2_s1], slice_start_offset_sec=60.0, slice_duration_sec=60.0,
                        resolved_prior_states=[]),
    }
    done, gw = _run_resume(tmp_path, monkeypatch, [vid], segs, job_id="agg003")
    assert [(r[3], r[4]) for r in gw.tab1_rows] == [("A2", "CONFIRMED")]  # UNVERIFIED closed, 3 formal -> 1
    assert len(gw.uploads) == 1
    assert gw.tab1_rows[0][7].count("\n①") + gw.tab1_rows[0][7].startswith("①") == 1
    assert all(c.video_aggregated and c.clips_completed for c in done.completed_segments.values())
    assert sum(len(c.findings) for c in done.completed_segments.values()) == 1
    assert done.unverified_count == 0 and done.violations_found == 1

    # A second resume of the finished checkpoints re-cuts nothing and never re-closes or re-merges.
    redo = done.model_copy(update={"state": JobState.FAILED})
    done2, gw2 = _run_resume(tmp_path / "again", monkeypatch, [vid], dict(redo.completed_segments), job_id="agg003")
    assert len(gw2.uploads) == 0
    assert [(r[3], r[4]) for r in gw2.tab1_rows] == [("A2", "CONFIRMED")]
    assert gw2.tab1_rows[0][7] == gw.tab1_rows[0][7]


@needs_ffmpeg
def test_pipeline_unverified_not_closed_by_resolved_violation_stays_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _make_mp4(tmp_path / "src" / "001.mp4", 60.0)
    vid = VideoMetadataItem(file_id="vid3", filename="001.mp4", width=320, height=180, duration_sec=60.0, local_path=src)
    a2 = _f("A2", "00:10", evidence="Staff_A gloved without handwash")
    unv = _f("A2", "00:50", disposition=Disposition.UNVERIFIED, evidence="Staff_B left frame")
    done, gw = _run_resume(
        tmp_path, monkeypatch, [vid],
        {"vid3:0": _ckpt("agg004", vid, 0, [a2, unv],
                         resolved_prior_states=[ResolvedPriorState(rule_id="A2", resolution="VIOLATION")])},
        job_id="agg004",
    )
    assert sorted(r[4] for r in gw.tab1_rows) == ["CONFIRMED", "UNVERIFIED"]
    assert (done.violations_found, done.unverified_count) == (1, 1)


# ---------------------------------------------------------------------------------------------
# Portal: C4 parent subtitle + source_video_url + modal dual Drive links
# ---------------------------------------------------------------------------------------------


def test_portal_c4_aggregated_or_multi_clause_gets_parent_subtitle() -> None:
    parent = (portal._CLEAN_SUBTITLE_BY_RULE["C4"], portal._CLEAN_SUBTITLE_ZH_BY_RULE["C4"])
    agg = "① [NORMAL · 00:10] Staff_A mask below nose\n② [RED_LINE · 01:10] Staff_A using phone at the bar"
    assert portal._infer_sub_clause_title_pair("C4", "", agg) == parent
    assert portal._infer_sub_clause_title_pair("C4", "", "Staff_A mask below nose while using phone") == parent
    phone_only = portal._infer_sub_clause_title_pair("C4", "", "Staff_A (wearing black apron) uses a phone")
    assert phone_only[0].startswith("1.4 On-Duty Red Line")
    assert portal._infer_sub_clause_title_pair("C4", "", "Staff_A mask below nose")[0].startswith("1.1")


def _row(v_file: str, disposition: str, drive_url: str, desc: str = "Staff_A scoop in ice bin") -> List[Any]:
    return ["job1", v_file, "00:20", "B5", disposition, "RED_LINE", 0.9, desc, drive_url, "PENDING", ""]


def test_portal_source_video_url_map_exact_stem_and_unverified_fallback() -> None:
    v1 = VideoMetadataItem(file_id="srcA", filename="001.mp4", width=1, height=1, duration_sec=300.0)
    v2 = VideoMetadataItem(file_id="srcB", filename="002.mp4", width=1, height=1, duration_sec=300.0)
    job = AuditJob(
        job_id="job1", user_id="u@x.com", folder_id="fld",
        preflight_report=InspectFolderResponse(
            folder_id="fld", passed=True, total_videos=2, total_duration_sec=600.0, planned_segments_count=2,
            estimated_tokens=0, estimated_cost_usd=0.0, estimated_minutes=1.0, videos=[v1], message_to_user="ok",
        ),
        completed_segments={
            "srcB:0": SegmentCheckpoint(file_id="srcB", filename="002.mp4", segment_index=0,
                                        ledger_row=_ledger("job1", "002.mp4")),
        },
    )
    urls = portal.build_source_video_url_map(job)
    assert portal.resolve_source_video_url(urls, "001.mp4") == "https://drive.google.com/file/d/srcA/view"
    assert portal.resolve_source_video_url(urls, "001") == "https://drive.google.com/file/d/srcA/view"
    assert portal.resolve_source_video_url(urls, "002.MP4") == "https://drive.google.com/file/d/srcB/view"
    assert portal.resolve_source_video_url(urls, "999.mp4") == ""
    # Ambiguous stems never resolve across videos.
    amb = portal.build_source_video_url_map(job.model_copy(update={"completed_segments": {
        "x:0": SegmentCheckpoint(file_id="x", filename="001.mov", segment_index=0, ledger_row=_ledger("job1", "001.mov")),
    }}))
    assert portal.resolve_source_video_url(amb, "001") == ""

    clip = "https://drive.google.com/file/d/clip_9/view"
    findings, _ = portal._build_findings_and_ledger_from_rows(
        audit_id="job1",
        tab1_rows=[
            _row("001.mp4", "CONFIRMED", clip),
            _row("ext.mp4", "UNVERIFIED", "https://drive.google.com/file/d/srcX/view"),
            _row("legacy.mp4", "CONFIRMED", clip),
        ],
        tab2_rows=[],
        sop_catalog=[],
        source_video_urls=urls,
    )
    assert findings[0]["source_video_url"] == "https://drive.google.com/file/d/srcA/view"
    assert findings[0]["drive_url"] == clip and findings[0]["full_source_video"] is False
    assert findings[1]["source_video_url"] == "https://drive.google.com/file/d/srcX/view"
    assert findings[1]["full_source_video"] is True
    assert findings[2]["source_video_url"] == ""


def test_portal_modal_has_dual_drive_links_with_bilingual_labels() -> None:
    html_out = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    assert 'id="mv-drive"' in html_out and 'id="mv-source-drive"' in html_out
    ma = re.search(r'<div class="ma">(.*?)</div>', html_out[html_out.index('id="modal-video"'):], re.S).group(1)
    order = [ma.index(k) for k in ('id="mv-prev"', 'id="mv-next"', 'id="mv-drive"', 'id="mv-source-drive"', 'id="mv-close"')]
    assert order == sorted(order)
    assert "Evidence Clip (Drive) ↗" in html_out and "Drive 观看证据切片 ↗" in html_out
    assert '"Drive 原片 ↗"' not in html_out
    assert "观看 5 分钟原始视频 ↗" in html_out and "5m Source Video (Drive) ↗" in html_out
    assert 'setTxt("mv-source-drive", srcVideoLabelEn(activeSourceUrl), srcVideoLabelZh(activeSourceUrl));' in html_out
    assert "setModalDriveLinks(f);" in html_out
    assert ".modal-head .ma { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;" in html_out


NODE = shutil.which("node")


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_portal_modal_drive_link_logic_in_js() -> None:
    """Executes the shipped `modalDriveLinks` / `setModalDriveLinks` JS with a tiny DOM stub."""
    src = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    start = src.index("/* ---------- Video modal Drive links")
    end = src.index("function openVideo(id) {")
    snippet = src[start:end]
    script = r"""
let lang = "en"; let authUser = null;
const isZh = () => lang === "zh";
const tr = (e, z) => isZh() ? z : e;
const isUnv = f => f.disposition === "UNVERIFIED";
const au = (url, sep) => authUser === null ? url : url + sep + "authuser=" + authUser;
const els = {};
function mk(id) { return els[id] = { id, hidden: true, href: "#", textContent: "", removeAttribute(k) { this[k] = undefined; } }; }
mk("mv-drive"); mk("mv-source-drive");
const document = { getElementById: id => els[id] };
""" + snippet + r"""
const out = [];
const clipped = { disposition: "CONFIRMED", drive_url: "https://drive.google.com/file/d/clip_1/view",
                  source_video_url: "https://drive.google.com/file/d/srcA/view", full_source_video: false };
setModalDriveLinks(clipped);
out.push([els["mv-drive"].hidden, els["mv-drive"].href, els["mv-source-drive"].hidden, els["mv-source-drive"].href, els["mv-source-drive"].textContent]);
const unv = { disposition: "UNVERIFIED", drive_url: "https://drive.google.com/file/d/srcA/view", source_video_url: "", full_source_video: true };
lang = "zh"; authUser = "1";
setModalDriveLinks(unv);
out.push([els["mv-drive"].hidden, els["mv-drive"].href === undefined, els["mv-source-drive"].hidden, els["mv-source-drive"].href, els["mv-source-drive"].textContent]);
const legacy = { disposition: "CONFIRMED", drive_url: "", source_video_url: "", full_source_video: false };
setModalDriveLinks(legacy);
out.push([els["mv-drive"].hidden, els["mv-source-drive"].hidden]);
const same = { disposition: "CONFIRMED", drive_url: "https://drive.google.com/file/d/srcA/view",
               source_video_url: "https://drive.google.com/file/d/srcA/view", full_source_video: false };
lang = "en"; authUser = null;
setModalDriveLinks(same);
out.push([els["mv-drive"].hidden, els["mv-source-drive"].hidden]);
const gcs = { disposition: "CONFIRMED", drive_url: "https://drive.google.com/file/d/clip_2/view",
              source_video_url: "https://console.cloud.google.com/storage/browser/_details/b/o.mp4", full_source_video: false };
setModalDriveLinks(gcs);
out.push([els["mv-source-drive"].textContent, srcVideoLabelZh(activeSourceUrl)]);
console.log(JSON.stringify(out));
"""
    res = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    import json

    out = json.loads(res.stdout.strip())
    assert out[0] == [False, "https://drive.google.com/file/d/clip_1/view", False,
                      "https://drive.google.com/file/d/srcA/view", "5m Source Video (Drive) ↗"]
    assert out[1] == [True, True, False, "https://drive.google.com/file/d/srcA/view?authuser=1", "观看 5 分钟原始视频 ↗"]
    assert out[2] == [True, True]
    assert out[3] == [True, False]
    assert out[4] == ["Original Video ↗", "观看原始视频 ↗"]


# ---------------------------------------------------------------------------------------------
# Round 90 referee fixes (#52)
# ---------------------------------------------------------------------------------------------


def _js_fn(src: str, header: str) -> str:
    """Source of one top-level JS function (from `header` to the first `\\n}\\n`)."""
    start = src.index(header)
    end = src.index("\n}\n", start) + 3
    return src[start:end]


def _run_node(script: str) -> Any:
    import json

    res = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip())


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_fix1_hl_renders_each_aggregated_item_on_its_own_line() -> None:
    src = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    esc_start = src.index("const esc = s =>")
    esc_src = src[esc_start: src.index(";\n", esc_start) + 2]
    script = esc_src + _js_fn(src, "function hl(text) {") + r"""
console.log(JSON.stringify([hl("① [RED_LINE · 02:57] Staff_A scoop\n② [NORMAL · 02:59] lid <open>"), hl("one line")]));
"""
    multi, single = _run_node(script)
    assert multi.count("<br />") == 1 and "&lt;open&gt;" in multi and multi.index("①") < multi.index("<br />") < multi.index("②")
    assert "<br />" not in single


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_fix2_fix5_set_auth_user_refreshes_open_modal_links_and_gcs_clip_label() -> None:
    src = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    drive_js = src[src.index("/* ---------- Video modal Drive links"): src.index("function openVideo(id) {")]
    script = r"""
let lang = "en"; let authUser = null; const AUTH_KEY = "k";
const isZh = () => lang === "zh";
const tr = (e, z) => isZh() ? z : e;
const isUnv = f => f.disposition === "UNVERIFIED";
const au = (url, sep) => authUser === null ? url : url + sep + "authuser=" + authUser;
const PREVIEW = f => au(f.preview_url, "?");
const localStorage = { setItem() {}, removeItem() {} };
const badThumbs = new Set();
function updateAccessBar() {} function renderSections() {} function toast() {}
const els = {};
function mk(id) { return els[id] = { id, hidden: true, href: "#", src: "", value: "", textContent: "",
  classList: { contains: c => id === "modal-video" }, removeAttribute(k) { this[k] = undefined; } }; }
["mv-drive", "mv-source-drive", "mv-iframe", "authuser-sel", "mv-authuser", "modal-video"].forEach(mk);
const document = { getElementById: id => els[id] };
const F = [{ id: 7, disposition: "CONFIRMED", preview_url: "https://drive.google.com/file/d/clip_1/preview",
             drive_url: "https://drive.google.com/file/d/clip_1/view",
             source_video_url: "https://drive.google.com/file/d/srcA/view", full_source_video: false }];
let activeId = 7;
""" + drive_js + _js_fn(src, "function setAuthUser(v) {") + r"""
setModalDriveLinks(F[0]);
const before = [els["mv-drive"].href, els["mv-source-drive"].href];
setAuthUser("1");
const after = [els["mv-drive"].href, els["mv-source-drive"].href, els["mv-iframe"].src];
const gcs = { disposition: "CONFIRMED", drive_url: "https://console.cloud.google.com/storage/browser/_details/b/clip.mp4",
              source_video_url: "https://console.cloud.google.com/storage/browser/_details/b/src.mp4", full_source_video: false };
setModalDriveLinks(gcs);
const gcsEn = [els["mv-drive"].textContent, els["mv-drive"].href, els["mv-source-drive"].textContent];
lang = "zh"; setModalDriveLinks(gcs);
const gcsZh = [els["mv-drive"].textContent, clipVideoLabelZh(activeClipUrl)];
setModalDriveLinks(F[0]);
const driveZh = els["mv-drive"].textContent;
console.log(JSON.stringify({ before, after, gcsEn, gcsZh, driveZh }));
"""
    out = _run_node(script)
    assert out["before"] == ["https://drive.google.com/file/d/clip_1/view", "https://drive.google.com/file/d/srcA/view"]
    assert out["after"] == [
        "https://drive.google.com/file/d/clip_1/view?authuser=1",
        "https://drive.google.com/file/d/srcA/view?authuser=1",
        "https://drive.google.com/file/d/clip_1/preview?authuser=1",
    ]
    # Non-Drive (gs:// / Console) URLs: no "(Drive)" claim and no authuser param.
    assert out["gcsEn"] == ["Evidence Clip ↗", "https://console.cloud.google.com/storage/browser/_details/b/clip.mp4", "Original Video ↗"]
    assert out["gcsZh"] == ["观看证据切片 ↗", "观看证据切片 ↗"]
    assert out["driveZh"] == "Drive 观看证据切片 ↗"
    assert 'setTxt("mv-drive", clipVideoLabelEn(activeClipUrl), clipVideoLabelZh(activeClipUrl));' in src


def test_fix3_reset_false_keeps_real_later_clip_over_head_fallback_and_its_anchor() -> None:
    # Reproduction A: head (00:10, RED_LINE) has only a 5m fallback URL (upload_failed); a later item has
    # the real uploaded 12s Drive clip -> the merged row keeps the real clip.
    head = _f("C4", "00:10", severity=Severity.RED_LINE, evidence="Staff_A using phone").model_copy(
        update={"evidence_drive_url": build_source_video_url("vidX"), "clip_fallback_reason": "upload_failed"}
    )
    later = _f("C4", "01:10", evidence="Staff_A mask below nose").model_copy(
        update={
            "evidence_drive_url": "https://drive.google.com/file/d/clipA/view",
            "clip_start_sec": 67.0, "clip_end_sec": 79.0, "clip_action_sec": 3.0, "clip_duration_sec": 12.0,
        }
    )
    for order in ([head, later], [later, head]):
        merged = aggregate_video_findings_by_rule(order, reset_clips=False)[0]
        assert merged.evidence_drive_url == "https://drive.google.com/file/d/clipA/view"
        assert merged.clip_fallback_reason == "" and merged.clip_duration_sec == 12.0
        assert merged.severity == Severity.RED_LINE and merged.evidence.startswith("① [RED_LINE · 00:10]")
        # Anchor timing follows the clip that was actually cut (01:10), never a 00:10 -> 01:10 span.
        assert merged.global_offset_sec == 70.0 and merged.confirm_global_offset_sec is None
    nothing = _f("C4", "00:10", severity=Severity.RED_LINE, evidence="phone")
    still = aggregate_video_findings_by_rule([nothing, later], reset_clips=False)[0]
    assert still.evidence_drive_url == "https://drive.google.com/file/d/clipA/view"


def test_fix3_reset_false_pre_cut_head_clip_anchor_never_stretched() -> None:
    # Reproduction B: the head already carries a cut 12s clip (source 00:17-00:29): merging a later
    # same-rule item at 02:00 must not rewrite the confirm anchor to 02:00 inside that 12s clip.
    from cctv_audit.portal import build_tab1_anchor_line

    cut = _f("B5", "00:20", confirm_timestamp_in_clip="00:25", severity=Severity.RED_LINE, evidence=SCOOP).model_copy(
        update={
            "evidence_drive_url": "https://drive.google.com/file/d/clipB/view",
            "clip_start_sec": 17.0, "clip_end_sec": 29.0, "clip_action_sec": 3.0, "clip_confirm_sec": 8.0,
            "clip_duration_sec": 12.0,
        }
    )
    late = _f("B5", "02:00", evidence=LID)
    merged = aggregate_video_findings_by_rule([cut, late], reset_clips=False)[0]
    assert merged.confirm_global_offset_sec == 25.0 and merged.confirm_timestamp_in_clip == "00:25"
    anchor = build_tab1_anchor_line(merged)
    assert "02:00" not in anchor and "12s" in anchor
    # With a source to re-cut from (reset_clips=True): the RED_LINE anchor member's own timing, no span.
    unified = aggregate_video_findings_by_rule([cut, late], reset_clips=True)[0]
    assert unified.confirm_global_offset_sec == 25.0 and unified.clip_duration_sec is None
    assert unified.global_offset_sec == 20.0


def test_fix4b_origin_head_spans_earlier_same_slice_item_and_lists_in_source_order() -> None:
    origin = _f("A2", "02:00", seg=1, start=270.0, origin_from_prior_segment=True, evidence="Staff_A resumed without handwash")
    early = _f("A2", "00:15", seg=1, start=270.0, evidence="Staff_B gloved without handwash")
    merged = aggregate_video_findings_by_rule([origin, early])[0]
    # Round 92: the earliest non-origin member anchors with its own timing (no 04:45 -> 06:30 span).
    assert merged.origin_from_prior_segment is False and merged.segment_index == 1
    assert merged.global_offset_sec == 285.0 and merged.timestamp_in_clip.startswith("04:45")
    assert merged.confirm_global_offset_sec is None and merged.confirm_timestamp_in_clip == ""
    lines = merged.evidence.split("\n")
    assert lines[0].startswith("① [NORMAL · 04:45]") and lines[1].startswith("② [NORMAL · 06:30]")


@needs_ffmpeg
def test_fix4a_cross_video_two_origin_rows_close_two_prior_unverified_before_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v1 = VideoMetadataItem(file_id="vX1", filename="001.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "001.mp4", 60.0))
    v2 = VideoMetadataItem(file_id="vX2", filename="002.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "002.mp4", 60.0))
    unv_a = _f("A2", "00:50", disposition=Disposition.UNVERIFIED, evidence="Staff_A touched trash then left frame")
    unv_b = _f("A2", "00:55", disposition=Disposition.UNVERIFIED, evidence="Staff_B touched floor then left frame")
    origin_a = _f("A2", "00:05", origin_from_prior_segment=True, evidence="Staff_A gloved without handwash")
    origin_b = _f("A2", "00:09", origin_from_prior_segment=True, evidence="Staff_B gloved without handwash")
    segs = {
        "vX1:0": _ckpt("agg005", v1, 0, [unv_a, unv_b]),
        "vX2:0": _ckpt("agg005", v2, 0, [origin_a, origin_b]),
    }
    done, gw = _run_resume(tmp_path, monkeypatch, [v1, v2], segs, job_id="agg005")
    assert [(r[1], r[3], r[4]) for r in gw.tab1_rows] == [("002.mp4", "A2", "CONFIRMED")]
    assert (done.violations_found, done.unverified_count) == (1, 0)
    assert done.completed_segments["vX1:0"].findings == []  # closure persisted on the prior video
    assert done.completed_segments["vX2:0"].prior_video_closed is True

    # Resume of the finished job: identical output, the pair is never closed twice.
    redo = done.model_copy(update={"state": JobState.FAILED})
    done2, gw2 = _run_resume(tmp_path / "again", monkeypatch, [v1, v2], dict(redo.completed_segments), job_id="agg005")
    assert len(gw2.uploads) == 0
    assert [(r[1], r[3], r[4]) for r in gw2.tab1_rows] == [("002.mp4", "A2", "CONFIRMED")]
    assert (done2.violations_found, done2.unverified_count) == (1, 0)


@needs_ffmpeg
def test_fix4a_cross_video_more_unverified_than_closers_keeps_the_extra_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v1 = VideoMetadataItem(file_id="vY1", filename="001.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "001.mp4", 60.0))
    v2 = VideoMetadataItem(file_id="vY2", filename="002.mp4", width=320, height=180, duration_sec=60.0,
                           local_path=_make_mp4(tmp_path / "src" / "002.mp4", 60.0))
    unvs = [_f("A2", f"00:5{i}", disposition=Disposition.UNVERIFIED, evidence=f"Staff_{c} left frame")
            for i, c in ((0, "A"), (3, "B"), (6, "C"))]
    origins = [_f("A2", f"00:0{i}", origin_from_prior_segment=True, evidence=f"Staff_{c} gloved w/o handwash")
               for i, c in ((5, "A"), (8, "B"))]
    segs = {"vY1:0": _ckpt("agg006", v1, 0, unvs), "vY2:0": _ckpt("agg006", v2, 0, origins)}
    done, gw = _run_resume(tmp_path, monkeypatch, [v1, v2], segs, job_id="agg006")
    assert (done.violations_found, done.unverified_count) == (1, 1)  # 2 closers close exactly 2 of 3


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_fix6_rectification_notice_indents_multi_line_observation() -> None:
    src = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    start = src.index("function indentCont(text, pad)")
    script = src[start: src.index("\n", start) + 1] + r"""
console.log(JSON.stringify([
  "· Observation: " + indentCont("① a\n② b", " ".repeat(15)),
  "   事实：" + indentCont("① a\r\n② b", "   　　　"),
  indentCont(null, "  "),
]));
"""
    en, zh, empty = _run_node(script)
    assert en == "· Observation: ① a\n               ② b"
    assert zh == "   事实：① a\n   　　　② b"
    assert empty == ""
    for needle in (
        '"· 事实：" + indentCont(f.description, "  　　　")',
        '"· Observation: " + indentCont(f.description, " ".repeat(15))',
        'L.push("   事实：" + indentCont(f.description, "   　　　"));',
        'L.push("   Observation: " + indentCont(f.description, " ".repeat(16)));',
    ):
        assert needle in src
