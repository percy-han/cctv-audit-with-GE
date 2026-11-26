"""Milestone M3 (design §3.5 / §3.6 / §3.7 item 2): UNVERIFIED split counting, Tab1 Col H readable
anchors, and the supervisor portal's Pending Manual Check (待人工确认) UI contract.

Hermetic: no Google APIs, no network; the job store is a local temp directory.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import time

from cctv_audit import portal
from cctv_audit.agentic_auditor import Disposition, Finding, Severity, Status, TokenLedgerRow
from cctv_audit.jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from cctv_audit.workspace_reporter import WorkspaceReporter

USER = "sup@chagee.com"
PORTAL_SRC = Path(portal.__file__).read_text(encoding="utf-8")


def _ledger(audit_id: str, folder: str) -> TokenLedgerRow:
    return TokenLedgerRow(
        audit_id=audit_id,
        auditor_folder_id=folder,
        video_filename="001.mp4",
        video_duration_sec=300.0,
        resolution="1920x1080",
        model_version_used="gemini-3.8-flash",
        prompt_version_used="Prompt_v1.0_Standard",
        prompt_token_count=2000,
        thoughts_token_count=200,
        candidates_token_count=100,
        total_token_count=2300,
        estimated_cost_usd=0.02,
        e2e_latency_ms=1250,
        flagged_events_count=2,
    )


def _formal(rule: str, ts: str, evidence: str, sev: Severity = Severity.RED_LINE, **kw) -> Finding:
    return Finding(
        rule_id=rule,
        status=Status.VIOLATION,
        disposition=Disposition.CONFIRMED,
        severity=sev,
        timestamp_in_clip=ts,
        evidence=evidence,
        **kw,
    )


def _unverified(ts: str, evidence: str, **kw) -> Finding:
    return Finding(
        rule_id="A2",
        status=Status.VIOLATION,
        disposition=Disposition.UNVERIFIED,
        severity=Severity.RED_LINE,
        timestamp_in_clip=ts,
        evidence=evidence,
        **kw,
    )


def test_unverified_binds_5m_source_video_and_post_dedup_split_counts_plus_legacy_recompute() -> None:
    # --- Tab1 Col H serialization (§1.3): every anchor variant, Col C / Col F untouched. ---
    continuous = _formal(
        "A2", "01:12", "01:12 touched trash bag, 01:37 touched cup rim",
        confirm_timestamp_in_clip="01:37",
        clip_start_sec=69.0, clip_end_sec=100.0, clip_action_sec=3.0, clip_confirm_sec=28.0,
        clip_duration_sec=31.0, confirm_global_offset_sec=97.0,
        evidence_drive_url="https://drive.google.com/file/d/clip31secondsAA/view",
    )
    instant = _formal(
        "C4", "01:12", "POS phone use", clip_start_sec=69.0, clip_action_sec=3.0, clip_duration_sec=12.0,
    )
    capped = _formal(
        "A2", "00:20", "00:20 floor, 03:10 cup", confirm_timestamp_in_clip="03:10",
        clip_start_sec=17.0, clip_end_sec=77.0, clip_action_sec=3.0, clip_confirm_sec=None,
        clip_duration_sec=60.0, clip_capped_at_60s=True, confirm_global_offset_sec=190.0,
    )
    stitched = _formal(
        "A2", "00:08", "floor touch in prior video, cup grab here", confirm_timestamp_in_clip="00:08",
        origin_from_prior_segment=True, clip_action_sec=3.0, clip_confirm_sec=21.0, clip_duration_sec=24.0,
        stitched_from_prior_video="Staff9.mp4", origin_timestamp_in_clip="04:50",
    )
    fallback = _formal(
        "C1", "01:12", "Mop in prep sink", clip_start_sec=69.0, clip_action_sec=3.0, clip_duration_sec=12.0,
        clip_fallback_reason="upload_failed",
    )
    unv = _unverified(
        "01:52", "01:52 touched floor; exited camera until 02:00", global_offset_sec=112.0,
        unverified_observed="01:52 Staff_A touched floor", unverified_missing="Handwash before next prep",
    )
    assert portal.build_tab1_anchor_line(continuous) == "📍 Clip 00:03->00:28 (Source 01:12->01:37 · 31s)"
    assert portal.build_tab1_anchor_line(instant) == "📍 Clip 00:03 (Source 01:12 · 12s)"
    assert portal.build_tab1_anchor_line(capped) == (
        "📍 Clip 00:03->01:00 (Source 00:20->03:10 · 60s cap; confirm @Source 03:10)"
    )
    assert portal.build_tab1_anchor_line(stitched) == (
        "📍 Clip 00:03->00:21 (Prior Staff9.mp4 @04:50 -> Curr @00:08 · 24s stitched)"
    )
    assert portal.build_tab1_anchor_line(fallback) == (
        "📍 Full 5m Source Video (Action @01:12; clip fallback: upload failed)"
    )
    assert portal.build_tab1_anchor_line(unv) == "📍 Full 5m Source Video (Action @01:52)"

    reporter = WorkspaceReporter(enable_notification=False)
    rows = reporter.build_tab1_rows("aud1", "001.mp4", [continuous, unv], source_video_file_id="src5mFileId01")
    assert [r.timestamp_in_clip for r in rows] == ["01:12", "01:52"]
    assert [r.severity for r in rows] == ["RED_LINE", "RED_LINE"]
    assert rows[0].evidence_description.endswith("\n📍 Clip 00:03->00:28 (Source 01:12->01:37 · 31s)")
    assert rows[0].evidence_drive_url.endswith("clip31secondsAA/view")
    unv_lines = rows[1].evidence_description.split("\n")
    assert unv_lines == [
        "01:52 touched floor; exited camera until 02:00",
        "Observed: 01:52 Staff_A touched floor | To verify: Handwash before next prep",
        "📍 Full 5m Source Video (Action @01:52)",
    ]
    # UNVERIFIED binds the 5-minute source video, never a short clip.
    assert rows[1].evidence_drive_url == "https://drive.google.com/file/d/src5mFileId01/view"
    # Idempotent: re-serializing an already-anchored description never stacks a second 📍 line.
    again = portal.build_tab1_col_h_description(continuous.model_copy(update={"evidence": rows[0].evidence_description}))
    assert again.count("📍") == 1

    # --- Portal parse order (R13-L-08): anchor stripped BEFORE OSD / staff extraction. ---
    stitched_row = reporter.build_tab1_rows("aud1", "002.mp4", [stitched])[0]
    findings, _ = portal._build_findings_and_ledger_from_rows(
        audit_id="aud1",
        tab1_rows=[list(r.model_dump().values()) for r in rows] + [list(stitched_row.model_dump().values())],
        tab2_rows=[],
        sop_catalog=[],
    )
    f_cont, f_unv, f_st = findings
    assert "📍" not in f_cont["description"] and f_cont["description"].startswith("01:12 touched trash bag")
    assert (f_cont["clip_action_mmss"], f_cont["clip_confirm_mmss"]) == ("00:03", "00:28")
    assert (f_cont["source_action_mmss"], f_cont["source_confirm_mmss"]) == ("01:12", "01:37")
    assert f_cont["clip_duration_sec"] == 31 and f_cont["full_source_video"] is False
    assert f_unv["full_source_video"] is True and "Observed:" not in f_unv["description"]
    assert f_unv["unverified_observed"] == "01:52 Staff_A touched floor"
    assert f_unv["unverified_missing"] == "Handwash before next prep"
    assert f_st["staff_tag"] == "On-duty Staff", "anchor file name `Staff9.mp4` must not leak into staff tags"
    assert f_st["stitched_from_prior_video"] == "Staff9.mp4" and f_st["prior_timestamp_mmss"] == "04:50"
    capped_desc, capped_fields = portal.split_tab1_col_h_description(portal.build_tab1_col_h_description(capped))
    assert capped_desc == "00:20 floor, 03:10 cup"
    assert capped_fields["clip_capped_at_60s"] is True and capped_fields["source_confirm_mmss"] == "03:10"
    # Legacy UNVERIFIED rows without structured text fall back to a regex split.
    legacy, _ = portal._build_findings_and_ledger_from_rows(
        audit_id="aud1",
        tab1_rows=[["aud1", "001.mp4", "00:16", "A2", "UNVERIFIED", "RED_LINE", 0.8,
                    "00:16 Staff_A touched trash bin; walked off-camera until clip end", "", "PENDING", ""]],
        tab2_rows=[],
        sop_catalog=[],
    )
    assert legacy[0]["unverified_observed"] == "00:16 Staff_A touched trash bin"
    assert legacy[0]["unverified_missing"].startswith("walked off-camera")

    # --- Split counts: v2 jobs trust stored counters; legacy v1 jobs are recomputed after dedup. ---
    v2 = AuditJob(job_id="v2job", user_id=USER, folder_id="fld", folder_name="S", state=JobState.DONE,
                  violations_found=3, unverified_count=2, red_line_count=2, counts_split_v2=True)
    assert portal.job_split_counts(v2) == (3, 2, 2)
    legacy_job = AuditJob(
        job_id="legv1", user_id=USER, folder_id="fld", folder_name="S", state=JobState.DONE,
        violations_found=5,
        completed_segments={
            "v1:0": SegmentCheckpoint(
                file_id="v1", filename="001.mp4", segment_index=0,
                findings=[
                    _formal("C1", "00:05", "Confirmed #1"),
                    _formal("B5", "00:08", "Confirmed #2"),
                    _formal("A3", "00:12", "Normal #3", sev=Severity.NORMAL),
                    _unverified("00:16", "Unverified #1"),
                    _unverified("00:18", "Unverified #2"),
                ],
                ledger_row=_ledger("legv1", "fld"),
            )
        },
    )
    assert portal.job_split_counts(legacy_job) == (3, 2, 2)


def test_portal_zero_mangqu_daihe_grep_amber_section_two_line_cards_open_report_and_fallback_rows(
    tmp_path: Path,
) -> None:
    # --- R13-L-04: all 7 legacy `盲区待核` strings replaced; no hard-coded 20s clip window copy. ---
    assert PORTAL_SRC.count("盲区待核") == 0
    assert "2s before to 18s after" not in PORTAL_SRC and "20s Evidence Clip" not in PORTAL_SRC
    for needle in (
        'setTxt("lbl-sev-UNVERIFIED", "🟠 Pending Manual Check", "🟠 待人工确认")',
        'tag-solid-amber-unv',
        '【待人工确认项·经督导核实纳入】',
        '[Pending Manual Check — Confirmed by Supervisor]',
        '待人工确认（Pending Manual Check）',
        '👁️ Observed Key Moment',
        '❓ Unseen Action to Verify',
        '"▶ 5m Full Source Video"',
        '"s Evidence Clip"',
        'id="mod-UNV"',
    ):
        assert needle in PORTAL_SRC, needle
    # openReport() keeps unconfirmed UNVERIFIED out of the 48h notice; the amber section renders after modules.
    open_report = re.search(r"function openReport\(\) \{.*?\n\}", PORTAL_SRC, re.S).group(0)
    assert 'stateOf(f.id).status !== "DISMISSED" && !isPendingUnv(f)' in open_report
    assert 'const isPendingUnv = f => isUnv(f) && stateOf(f.id).status !== "CONFIRMED_VIOLATION";' in PORTAL_SRC
    render_sections = re.search(r"function renderSections\(\) \{.*?\n\}", PORTAL_SRC, re.S).group(0)
    assert "groupData(visible.filter(f => !isPendingUnv(f)))" in render_sections
    assert render_sections.rstrip().endswith('}).join("") + unvSectionHtml(pendingUnv);\n}')
    open_video = re.search(r"function openVideo\(id\) \{.*?\n\}", PORTAL_SRC, re.S).group(0)
    assert 'getElementById("mv-cap-note").textContent = capNote(f)' in open_video

    # --- EC-10: running-job fallback rows no longer crash on TokenLedgerRow attribute names. ---
    running = AuditJob(
        job_id="runbug", user_id=USER, folder_id="gs://bkt/running_store", folder_name="Running_Store",
        state=JobState.RUNNING,
        completed_segments={
            "v1:0": SegmentCheckpoint(
                file_id="v1", filename="001.mp4", segment_index=0,
                findings=[
                    _formal("C1", "00:05", "Formal violation", clip_start_sec=2.0, clip_action_sec=3.0,
                            clip_duration_sec=12.0),
                    _unverified("00:18", "00:18 Unverified exit", global_offset_sec=18.0,
                                unverified_observed="00:18 touched bin", unverified_missing="handwash"),
                ],
                ledger_row=_ledger("runbug", "gs://bkt/running_store"),
            )
        },
    )
    tab1, tab2 = portal._fallback_rows_from_job(running)
    assert [len(r) for r in tab1] == [11, 11]
    assert tab1[0][7].endswith("📍 Clip 00:03 (Source 00:05 · 12s)")
    assert tab1[1][7].endswith("📍 Full 5m Source Video (Action @00:18)")
    assert tab2[0][3] == 300.0 and tab2[0][12] == 1.25

    async def _payload() -> dict:
        store = UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="")
        await store.save(running)
        exp = int(time.time()) + 3600
        sig = portal.compute_portal_signature(job_id="runbug", user_id=USER, exp=exp)
        return await portal.load_portal_payload(
            job_store=store, job_id="runbug", user_id=USER, exp=exp, sig=sig, audit_bucket="",
        )

    payload = asyncio.run(_payload())
    assert (payload["violations_found"], payload["unverified_count"], payload["red_line_count"]) == (1, 1, 1)
    assert len(payload["token_ledger"]) == 1
    unv_card = next(f for f in payload["findings"] if f["disposition"] == "UNVERIFIED")
    assert unv_card["full_source_video"] is True
    assert (unv_card["unverified_observed"], unv_card["unverified_missing"]) == ("00:18 touched bin", "handwash")
    assert "📍" not in unv_card["description"]
    html = portal.render_supervisor_portal_html(payload)
    assert "盲区待核" not in html and "🟠 Pending Manual Check" in html


# ---------------------------------------------------------------------------------------------
# Referee Round-1 fixes (M3-H-02, M3-M-03, M3-M-04, M3-L-04)
# ---------------------------------------------------------------------------------------------


def _job_with(findings_by_slice, **kw) -> AuditJob:
    segs = {}
    for idx, (start, findings) in enumerate(findings_by_slice):
        segs[f"vid:{idx}"] = SegmentCheckpoint(
            file_id="vid",
            filename="001.mp4",
            segment_index=idx,
            findings=[f.with_segment_context(idx, start) for f in findings],
            ledger_row=_ledger("j", "fld"),
        )
    return AuditJob(job_id="j", user_id=USER, folder_id="fld", state=JobState.DONE, completed_segments=segs, **kw)


def test_round1_shared_split_counts_v2_trusted_legacy_deduped_and_scheduler_never_counts_unverified_red() -> None:
    from cctv_audit.scheduled_auditor import ScheduledAuditEngine

    # v2 store: 0 formal, 2 UNVERIFIED (both RED_LINE severity) -> red_line_count stays 0.
    v2 = _job_with(
        [(0.0, [_unverified("00:10", "Staff A floor"), _unverified("00:40", "Staff B trash")])],
        violations_found=0,
        unverified_count=2,
        red_line_count=0,
        counts_split_v2=True,
    )
    assert v2.resolved_split_counts() == (0, 2, 0)
    assert ScheduledAuditEngine._split_counts(v2) == (0, 2, 0)
    assert ScheduledAuditEngine._red_line_and_unverified_counts(v2) == (0, 2)
    assert portal.job_split_counts(v2) == (0, 2, 0)

    # Legacy v1 multi-slice job: the same RED_LINE reported by both overlapping slices counts once,
    # and the UNVERIFIED row is never formal / red-line.
    dup_a = _formal("C1", "09:30", "Mop washed in prep sink", on_screen_clock="10:09:30")
    dup_b = _formal("C1", "00:30", "Mop rinsed in tea sink", on_screen_clock="10:09:31")
    legacy = _job_with(
        [(0.0, [dup_a, _unverified("05:00", "Staff A floor")]), (540.0, [dup_b])],
        violations_found=3,
    )
    assert legacy.counts_split_v2 is False
    assert legacy.resolved_split_counts() == (1, 1, 1)
    assert legacy.resolved_violation_and_unverified_counts() == (1, 1)
    assert portal.job_split_counts(legacy) == (1, 1, 1)
    assert ScheduledAuditEngine._split_counts(legacy) == (1, 1, 1)
    # Legacy job without checkpoints keeps its historical single count.
    bare = AuditJob(job_id="b", user_id=USER, folder_id="fld", violations_found=4)
    assert bare.resolved_split_counts() == (4, 0, 0)


def _js_function(name: str) -> str:
    start = PORTAL_SRC.index(f"function {name}(")
    nxt = PORTAL_SRC.find("\nfunction ", start + 10)
    return PORTAL_SRC[start:nxt]


def test_round1_portal_hero_and_xlsx_exclude_pending_unverified_from_violation_totals() -> None:
    hero = _js_function("renderHero")
    assert "if (formalF.length === 0)" in hero and "if (F.length === 0) {" not in hero
    assert "formalF.flatMap(f => f.staff_list || [f.staff_tag])" in hero
    assert "No formal SOP violations confirmed in this audit." in hero
    xlsx = _js_function("exportXLSX")
    assert "const formalF = F.filter(f => !isPendingUnv(f));" in xlsx
    assert 'const red = formalF.filter(f => f.severity === "RED_LINE");' in xlsx
    assert 'const nor = formalF.filter(f => f.severity === "NORMAL");' in xlsx
    assert "F.filter(isPendingUnv).length" in xlsx
    # Review-progress short-circuit only skips sheet-less jobs with neither violations nor pending items.
    assert PORTAL_SRC.count('int(getattr(j, "unverified_count", 0) or 0) == 0 and not j.report_sheet_url') == 2
