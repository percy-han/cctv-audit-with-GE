"""Round 92: 20s default evidence-clip cap (60s only for causal-chain rules), no confirm-anchor
stretching across merged occurrences, and the generalized A4 bare-hand SOP alignment."""

from __future__ import annotations

from typing import Any

import pytest

from cctv_audit import portal
from cctv_audit.agentic_auditor import (
    CAUSAL_CHAIN_CLIP_RULES,
    CLIP_MAX_SEC,
    CLIP_STANDARD_MAX_SEC,
    Disposition,
    Finding,
    Severity,
    aggregate_video_findings_by_rule,
    apply_clip_window,
    clip_anchor_member,
    compute_single_video_clip_window,
    consolidate_intra_video_findings,
    max_clip_duration_for_rule,
)
from cctv_audit.prompt_manager import DEFAULT_CHAGEE_V25_RULES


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


def _rule(rule_id: str):
    return next(r for r in DEFAULT_CHAGEE_V25_RULES if r.rule_id == rule_id)


# ───────────────────────────── Part 2: clip cap ─────────────────────────────


def test_max_clip_duration_for_rule_causal_chain_only() -> None:
    assert CLIP_STANDARD_MAX_SEC == 20.0 and CLIP_MAX_SEC == 60.0
    assert CAUSAL_CHAIN_CLIP_RULES == frozenset({"A2", "A3", "B2", "C8"})
    for rid in ("A2", "a3", "B2 soak", "C8"):
        assert max_clip_duration_for_rule(rid) == 60.0
    for rid in ("A4", "B5", "C1", "C4", "B3", ""):
        assert max_clip_duration_for_rule(rid) == 20.0
        assert max_clip_duration_for_rule(rid, origin_from_prior_segment=True) == 60.0


def test_legacy_three_arg_window_keeps_60s_cap() -> None:
    w = compute_single_video_clip_window(10.0, 100.0, 300.0)
    assert (w.clip_start, w.clip_end, w.capped_at_60s, w.truncated_reason) == (7.0, 67.0, True, "capped_at_60s")
    assert w.clip_confirm_sec is None


def test_standard_20s_cap_is_not_reported_as_60s_cap() -> None:
    # Non-causal persistence confirm 60s after onset: clip is cut at 20s, no confirm anchor inside it.
    w = compute_single_video_clip_window(178.0, 238.0, 300.0, max_duration_sec=20.0)
    assert w.clip_start == 175.0 and w.clip_end == 195.0 and w.clip_duration == 20.0
    assert w.capped_at_60s is False and w.truncated_reason == "capped_at_20s"
    assert w.clip_action_sec == 3.0 and w.clip_confirm_sec is None
    # A confirm inside 20s is kept; a point event stays at the 12s minimum.
    w2 = compute_single_video_clip_window(10.0, 20.0, 300.0, max_duration_sec=20.0)
    assert (w2.clip_start, w2.clip_end, w2.clip_confirm_sec, w2.truncated_reason) == (7.0, 23.0, 13.0, "")
    w3 = compute_single_video_clip_window(10.0, None, 300.0, max_duration_sec=20.0)
    assert w3.clip_duration == 12.0
    # The cap never goes below the 12s minimum.
    assert compute_single_video_clip_window(10.0, None, 300.0, max_duration_sec=5.0).clip_duration == 12.0
    # A causal-chain rule keeps the 60s window.
    w4 = compute_single_video_clip_window(10.0, 50.0, 300.0, max_duration_sec=max_clip_duration_for_rule("A2"))
    assert (w4.clip_end, w4.clip_confirm_sec, w4.capped_at_60s) == (53.0, 43.0, False)


def test_20s_capped_anchor_line_and_portal_card_show_clean_point_anchor() -> None:
    f = _f("C4", "02:58", confirm_timestamp_in_clip="03:58", evidence="Staff_A apron left on counter")
    assert f.confirm_global_offset_sec == 238.0
    w = compute_single_video_clip_window(
        f.global_offset_sec, f.confirm_global_offset_sec, 300.0, max_duration_sec=max_clip_duration_for_rule(f.rule_id)
    )
    clipped = apply_clip_window(f, w).model_copy(update={"evidence_drive_url": "https://drive.google.com/file/d/c/view"})
    line = portal.build_tab1_anchor_line(clipped)
    assert line == "📍 Clip 00:03 (Source 02:58 · 20s)"
    assert "60s cap" not in line and "03:58" not in line
    _, anchor = portal.split_tab1_col_h_description(portal.build_tab1_col_h_description(clipped))
    assert anchor["clip_capped_at_60s"] is False
    assert anchor["source_confirm_mmss"] == "" and anchor["clip_confirm_mmss"] == ""
    assert anchor["source_action_mmss"] == "02:58" and anchor["clip_duration_sec"] == 20


# ─────────────────────── Part 2: no stretching across occurrences ───────────────────────


def test_job_843d46_c4_mask_and_apron_never_stretch_to_60s() -> None:
    mask = _f("C4", "00:00", sub_item="MASK", evidence="Staff_A mask below nose")
    apron = _f("C4", "02:49", sub_item="OTHER", evidence="Staff_A apron left on counter")
    merged = aggregate_video_findings_by_rule([apron, mask])[0]
    assert merged.evidence.startswith("① [NORMAL · 00:00]") and "② [NORMAL · 02:49]" in merged.evidence
    assert merged.global_offset_sec == 0.0 and merged.confirm_global_offset_sec is None
    w = compute_single_video_clip_window(
        merged.global_offset_sec, merged.confirm_global_offset_sec, 300.0,
        max_duration_sec=max_clip_duration_for_rule(merged.rule_id),
    )
    line = portal.build_tab1_anchor_line(apply_clip_window(merged, w))
    assert w.clip_duration <= 20.0 and "60s cap" not in line and "02:49" not in line


def test_clip_anchor_member_prefers_red_line_then_non_origin_then_earliest() -> None:
    normal = _f("B5", "00:10", evidence="lid open")
    red = _f("B5", "01:30", severity=Severity.RED_LINE, confirm_timestamp_in_clip="01:36", evidence="scoop in bin")
    assert clip_anchor_member([normal, red]) is red
    merged = aggregate_video_findings_by_rule([normal, red])[0]
    assert merged.severity == Severity.RED_LINE
    assert merged.global_offset_sec == 90.0 and merged.confirm_global_offset_sec == 96.0
    assert merged.evidence.startswith("① [NORMAL · 00:10]")  # display order stays chronological
    origin = _f("A2", "00:05", seg=1, start=300.0, origin_from_prior_segment=True, evidence="o")
    later = _f("A2", "00:40", seg=1, start=300.0, evidence="n")
    assert clip_anchor_member([origin, later]) is later


def test_consolidate_keeps_head_own_confirm_anchor() -> None:
    windows = {"A4": 300}
    a = _f("A4", "00:10", sub_item="GLOVE_WEAR", confirm_timestamp_in_clip="00:14", evidence="Staff_A no gloves")
    b = _f("A4", "03:00", sub_item="GLOVE_WEAR", confirm_timestamp_in_clip="03:40", evidence="Staff_A no gloves at ice")
    (m,) = consolidate_intra_video_findings([a, b], windows)
    assert m.global_offset_sec == 10.0 and m.confirm_global_offset_sec == 14.0
    assert m.confirm_timestamp_in_clip == "00:14"


# ───────────────────────────── Part 3: SOP rules ─────────────────────────────


def test_a4_bare_hand_visual_verification_and_b5_c1_c4_alignment() -> None:
    a4 = _rule("A4").check_instruction
    assert (
        "- **Bare-Hand Visual Verification (Rule-Local Uncertainty Exemption)**: Before logging bare hands in "
        "`person_trajectories` or `findings`, inspect an unobstructed **open-view frame within ±5s**"
    ) in a4
    assert "clear of dark equipment cavities/rims and attire where black/dark gloves blend into dark backgrounds" in a4
    assert "never infer glove removal from temporary occlusion" in a4
    assert "cannot distinguish dark or translucent gloves from skin, **DO NOT report**." in a4
    b5 = _rule("B5").check_instruction
    assert '**bare-handed (`sub_item="RTE_BAREHAND"`)** is strictly prohibited (apply A4 bare-hand visual verification)' in b5
    c1 = _rule("C1").check_instruction
    assert '**must set `sub_item="RTE_BAREHAND"`**; apply A4 bare-hand visual verification;' in c1
    c4 = _rule("C4")
    assert "GLOVE_WEAR" not in c4.check_instruction
    assert "(glove compliance is graded under A4, not C4)" in c4.check_instruction
    assert "gloves" not in c4.pass_criteria
    a2 = _rule("A2").check_instruction
    assert "R09" not in a2 and "**Re-Contamination Exception**" in a2
    total = sum(len(r.check_instruction) for r in DEFAULT_CHAGEE_V25_RULES)
    assert total <= 31_450, total


@pytest.mark.parametrize("anchor", [
    "water distribution tube", "door panel / white cover", "water curtain", "interior of ice maker door",
    "all interior / evaporator grid / water trough", "Manitowoc threshold >= 5 minutes",
    "Langtuo / Unconfirmed threshold >= 10 minutes", "sides of the white cover",
    "do not wipe the sides of white cover thoroughly", "Soak period truncated by end of video",
])
def test_b2_trim_keeps_components_thresholds_and_edges(anchor: str) -> None:
    assert anchor in _rule("B2").check_instruction


def test_b3_trim_keeps_yellow_bottle_rule() -> None:
    b3 = _rule("B3").check_instruction
    for anchor in ("Ecolab KAY-5 Sanitizer", "Multipurpose chemical in yellow bottle", "yellow spray bottle / yellow bottle",
                   "never let `B2`/`A1` swallow it", "Mixed use of chemicals", "SUSPECTED · Unidentified chemical container"):
        assert anchor in b3


def test_analyze_segment_wires_rule_clip_cap(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from cctv_audit import agentic_auditor
    from cctv_audit.agentic_auditor import AgenticAuditor, WindowResult
    from cctv_audit.prompt_manager import PromptModelConfig
    from cctv_audit.video_ingestor import VideoSliceSegment

    src = tmp_path / "seg.mp4"
    src.write_bytes(b"x")
    raw = [
        Finding(rule_id="C4", disposition=Disposition.CONFIRMED, timestamp_in_clip="00:10",
                confirm_timestamp_in_clip="01:30", evidence="Staff_A apron on counter"),
        Finding(rule_id="A2", disposition=Disposition.CONFIRMED, severity=Severity.RED_LINE,
                timestamp_in_clip="00:20", confirm_timestamp_in_clip="00:50", evidence="Staff_B gloved without wash"),
    ]
    seen: list[tuple[str, float]] = []
    real = agentic_auditor.compute_single_video_clip_window

    def _spy(act, conf, dur, *, max_duration_sec=CLIP_MAX_SEC):
        seen.append((round(act, 1), max_duration_sec))
        return real(act, conf, dur, max_duration_sec=max_duration_sec)

    async def _gen(**_kw):
        return SimpleNamespace(parsed=WindowResult(findings=raw), text="", usage_metadata=None)

    async def _cut(*_a, **_kw):
        return True

    monkeypatch.setattr(agentic_auditor, "generate_content_with_retry", _gen)
    monkeypatch.setattr(agentic_auditor, "compute_single_video_clip_window", _spy)
    monkeypatch.setattr(agentic_auditor, "cut_continuous_clip", _cut)
    seg = VideoSliceSegment(source_file_id="v", source_filename="001.mp4", segment_index=0,
                            start_offset_sec=0.0, end_offset_sec=300.0, local_path=src)
    parsed, _ = asyncio.run(AgenticAuditor(gemini_concurrency=1).analyze_segment(
        audit_id="r92", folder_id="f", segment=seg,
        prompt_cfg=PromptModelConfig(active_model_version="gemini-2.5-flash", system_instruction="SYS"),
        evidence_dir=tmp_path,
    ))
    assert sorted(seen) == [(10.0, 20.0), (20.0, 60.0)]
    by_rule = {f.rule_id: f for f in parsed.findings}
    assert by_rule["C4"].clip_duration_sec == 20.0 and by_rule["C4"].clip_capped_at_60s is False
    assert by_rule["A2"].clip_confirm_sec == 33.0
