"""3-part prompt rollback, generalized physical adjudication rules (Step 2.5) and SOP-Sheet optional
Column J `merge_window_sec` with safe intra-video consolidation.
"""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from typing import Optional

import yaml

from cctv_audit.agentic_auditor import (
    Disposition,
    Finding,
    Severity,
    Status,
    consolidate_intra_video_findings,
    deduplicate_overlapping_findings,
    rule_merge_window_map,
)
from cctv_audit.prompt_manager import (
    BUNDLED_SOP_YAML_PATH,
    DEFAULT_CHAGEE_V25_RULES,
    DEFAULT_LAYER1_TEMPLATE,
    DEFAULT_TAB4_SAMPLE_ROW,
    DEFAULT_VISUAL_SCAN_TARGETS,
    SHEET_RULE_HEADER,
    SopRuleItem,
    parse_rules_from_sheet_rows,
    rules_to_sheet_rows,
)
from eval.tune_loop import MAX_RULE_CHARS, MAX_TOTAL_RULE_CHARS, validate_layer2_rules

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = rule_merge_window_map(DEFAULT_CHAGEE_V25_RULES)


def _rule(rule_id: str) -> SopRuleItem:
    return next(r for r in DEFAULT_CHAGEE_V25_RULES if r.rule_id == rule_id)


def _baseline_text(path: str) -> Optional[str]:
    try:
        return subprocess.run(
            ["git", "show", f"a4fc306:./{path}"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout
    except Exception:  # pragma: no cover - git history unavailable (e.g. sdist)
        return None


# ───────────────────────────── Part 1: visual scan + Layer 1 ─────────────────────────────


def test_visual_scan_target5_and_target9_rollback_and_yaml_parity() -> None:
    t = {v.subject: v.question for v in DEFAULT_VISUAL_SCAN_TARGETS}
    assert len(DEFAULT_VISUAL_SCAN_TARGETS) == 10
    assert t["Hand Contact Sequence"] == (
        "List in chronological order every non-food-contact surface, personal item, cleaning tool, "
        "equipment component, or food utensil touched by each person's hands."
    )
    assert t["Consumables, Container Color Codes & Personal Items"] == (
        "What are the towel color codes, source containers, and spray/chemical bottle colors and labels used "
        "during tasks? Are any personal items present in the operating area, or is any staff member at the "
        "Front Bar (POS/Order Zone) using a personal mobile phone while simultaneously attending a customer?"
    )
    assert "hairnet" not in t["Head, Face & Accessories"].lower()
    baseline = _baseline_text("cctv_audit/prompt_manager.py")
    if baseline is not None:
        assert f'question="{t["Hand Contact Sequence"]}"' in baseline
        assert "Are any personal items present in the operating area?" in baseline
    raw = yaml.safe_load(BUNDLED_SOP_YAML_PATH.read_text(encoding="utf-8"))
    assert [(v["subject"], v["question"]) for v in raw["visual_scan"]] == [
        (v.subject, v.question) for v in DEFAULT_VISUAL_SCAN_TARGETS
    ]


def test_layer1_dark_glove_persistence_step25_and_principle6_untouched() -> None:
    tpl = DEFAULT_LAYER1_TEMPLATE
    assert (
        "- **PPE State Persistence Principle**: Once gloves/apron/mask are confirmed worn, assume they remain worn "
        "until a clear removal action is observed (when a dark-gloved hand enters a dark interior cavity or shadow "
        "leaving only the bare forearm/wrist lit, never mistake the bare forearm for bare hands or glove removal)."
    ) in tpl
    i24 = tpl.index("## 2.4 Hand-to-Mouth Actions")
    i25 = tpl.index("## 2.5 Object Release, Container Affordance & Task-Cycle Closure")
    i3 = tpl.index("# Step 3: SOP Checklist\n")
    assert i24 < i25 < i3
    step25 = tpl[i25:i3]
    for anchor in ("1. **Physical Release**", "2. **External Holder vs. Food Cavity Separation**", "3. **Task-Cycle Closure**"):
        assert anchor in step25
    assert (
        "2. **External Holder vs. Food Cavity Separation**: Strictly distinguish a separate external utensil "
        "holder/caddy (mounted on an equipment exterior wall or placed on a counter) from the main food/ice storage "
        "cavity itself — retrieving a utensil from inside a food/ice cavity and returning it into that same food/ice "
        "cavity remains a storage violation, never a compliant caddy return."
    ) in step25
    assert "pre-use retrieval and post-use return trajectory" not in tpl
    assert "Functional Container Affordance" not in tpl
    for banned in ("ice scoop", "stainless", "front-left", "4-second", "4 second", "tea maker"):
        assert banned not in step25.lower()
    def _principle6(text: str) -> str:
        start = text.index("## Principle 6:")
        return text[start : text.index("\n---\n", start)]

    assert "One-Action-One-Record" in _principle6(tpl)
    baseline = _baseline_text("cctv_audit/prompt_manager.py")
    if baseline is not None:
        # Principle 6 is byte-identical to a4fc306 (never touched by this change).
        assert _principle6(tpl) == _principle6(baseline)


# ───────────────────────────── Part 2: Layer 2 rules ─────────────────────────────


def test_b5_a2_a3_rollback_and_char_budget() -> None:
    b5 = _rule("B5").check_instruction
    assert "walking away" not in b5
    assert "set `timestamp_in_clip`" not in b5
    assert '- 🔴 **Ice scoop stored/left inside ice bin (`stored in ice bins`) = RED_LINE** (`sub_item=""`)\n' in b5
    assert "returned to its **covered dedicated storage caddy**" in b5
    assert "by the last 10 seconds of the clip is **100% COMPLIANT**" in b5
    assert '**bare-handed (`sub_item="RTE_BAREHAND"`)** is strictly prohibited' in b5
    assert "Ice buckets and ice maker lids must be covered when transporting ice" in b5

    a2 = _rule("A2").check_instruction
    assert (
        "> Food-contact tools & equipment list: ice maker machine door/ice bin, ice bucket, upright "
        "chiller/refrigerator door & internal food ingredients, tea brewer pot, tea filter net, tea base container, "
        "shaker cup, ice scoop, CHAGEE paper cups, straws, measuring cups, bar spoons, strainers"
    ) in a2

    a3 = _rule("A3").check_instruction
    for anchor in (
        "not rinse hand before applying handwashing gel",
        "(e.g., 2s water rinse then leaves)",
        "shaking / air-drying / wiping on cloth or apron / directly donning gloves",
        "wiping face then hands with the same towel is graded exclusively under `A2` `RED_LINE`, never `A3`",
    ):
        assert anchor in a3

    assert validate_layer2_rules(DEFAULT_CHAGEE_V25_RULES) == []
    total = sum(len(r.check_instruction) for r in DEFAULT_CHAGEE_V25_RULES)
    assert MAX_TOTAL_RULE_CHARS - total >= 500, total
    assert all(len(r.check_instruction) <= MAX_RULE_CHARS for r in DEFAULT_CHAGEE_V25_RULES)


def test_yaml_rules_mirror_python_including_merge_window() -> None:
    raw = yaml.safe_load(BUNDLED_SOP_YAML_PATH.read_text(encoding="utf-8"))
    assert [y["id"] for y in raw["rules"]] == [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES]
    for y, r in zip(raw["rules"], DEFAULT_CHAGEE_V25_RULES):
        assert (y["description"], y["pass_criteria"], y["fail_criteria"], y["merge_window_sec"]) == (
            r.check_instruction, r.pass_criteria, r.fail_criteria, r.merge_window_sec
        ), r.rule_id


# ───────────────────────────── Part 3: Sheet Col J ─────────────────────────────


def test_default_merge_windows() -> None:
    expected = {
        **{k: 300 for k in ("A4", "B3", "B5", "C4", "C5", "D4")},
        **{k: 180 for k in ("C1", "C3", "C6", "C7", "D1", "D2", "D3")},
        **{k: 0 for k in ("A1", "A2", "A3", "A5", "B0", "B1-1", "B1-2", "B2", "B4", "C2", "C8")},
    }
    assert {r.rule_id: r.merge_window_sec for r in DEFAULT_CHAGEE_V25_RULES} == expected
    assert len(DEFAULT_TAB4_SAMPLE_ROW) == 10 and DEFAULT_TAB4_SAMPLE_ROW[9] == "0"


def test_sheet_10_column_roundtrip_and_legacy_9_column_compat() -> None:
    assert SHEET_RULE_HEADER[-1] == "merge_window_sec" and len(SHEET_RULE_HEADER) == 10
    rows = rules_to_sheet_rows(list(DEFAULT_CHAGEE_V25_RULES))
    assert all(len(row) == 10 for row in rows)
    assert parse_rules_from_sheet_rows(rows) == list(DEFAULT_CHAGEE_V25_RULES)

    legacy = [row[:9] for row in rows]
    parsed = parse_rules_from_sheet_rows(legacy)
    assert [r.rule_id for r in parsed] == [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES]
    assert all(r.merge_window_sec == 0 for r in parsed)


def test_sheet_col_j_blank_invalid_negative_and_clamp() -> None:
    base = list(rules_to_sheet_rows([_rule("A4")])[1][:9])
    rows = [list(SHEET_RULE_HEADER)]
    for cell in ("", "   ", "abc", "-5", "99999", "120", "45.0"):
        rows.append(base + [cell])
    got = [r.merge_window_sec for r in parse_rules_from_sheet_rows(rows)]
    assert got == [0, 0, 0, 0, 3600, 120, 45]


def test_master_sheet_json_and_xlsx_in_sync() -> None:
    snap = json.loads((ROOT / "sop" / "master_sheet.json").read_text(encoding="utf-8"))
    tabs = {t["title"]: t["values"] for t in snap["tabs"]}
    assert tabs["Prompt_v1.0_Standard"] == rules_to_sheet_rows(list(DEFAULT_CHAGEE_V25_RULES))
    assert tabs["Tab4_Spot_Check"][0] == list(SHEET_RULE_HEADER)
    with zipfile.ZipFile(ROOT / "sop" / "master_sheet.xlsx") as zf:
        blob = "".join(zf.read(n).decode("utf-8", "ignore") for n in zf.namelist() if n.endswith(".xml"))
    assert "merge_window_sec" in blob
    assert "2.5 Object Release" not in blob  # Layer 1 is never in the Sheet
    assert "Food-contact tools &amp; equipment list" in blob


# ───────────────────────────── Part 3: consolidation ─────────────────────────────


def _f(
    rule_id: str,
    ts_sec: int,
    evidence: str,
    *,
    sub_item: str = "",
    severity: Severity = Severity.NORMAL,
    disposition: Disposition = Disposition.CONFIRMED,
    confirm_sec: Optional[int] = None,
    seg: int = 0,
    start: float = 0.0,
    contextualise: bool = True,
    confidence: float = 0.7,
) -> Finding:
    mm, ss = divmod(ts_sec, 60)
    data = dict(
        rule_id=rule_id,
        disposition=disposition,
        timestamp_in_clip=f"{mm:02d}:{ss:02d}",
        evidence=evidence,
        sub_item=sub_item,
        severity=severity,
        confidence=confidence,
    )
    if confirm_sec is not None:
        cm, cs = divmod(confirm_sec, 60)
        data["confirm_timestamp_in_clip"] = f"{cm:02d}:{cs:02d}"
    f = Finding(**data).sanitise()
    return f.with_segment_context(seg, start) if contextualise else f


def test_a4_glove_wear_merges_same_staff_190s_apart_head_keeps_own_anchor() -> None:
    a = _f("A4", 10, "Staff_A not wearing gloves while handling ice", sub_item="GLOVE_WEAR", confidence=0.6)
    b = _f("A4", 200, "Staff_A bare hands touching shaker cup", sub_item="GLOVE_WEAR", confirm_sec=215, confidence=0.9)
    out = consolidate_intra_video_findings([a, b], WINDOWS)
    assert len(out) == 1
    m = out[0]
    assert m.global_offset_sec == 10.0 and m.timestamp_in_clip.startswith("00:10")
    # Round 92: separate occurrences never stretch the head's confirm anchor (job 843d46 60s clips).
    assert m.confirm_global_offset_sec is None and m.confirm_timestamp_in_clip == ""
    assert m.confidence == 0.9
    assert m.evidence.startswith("Staff_A not wearing gloves") and "also observed at 03:20" in m.evidence


def test_a4_never_merges_different_staff_or_glove_change() -> None:
    a = _f("A4", 10, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR")
    b = _f("A4", 60, "Staff_B not wearing gloves", sub_item="GLOVE_WEAR")
    assert len(consolidate_intra_video_findings([a, b], WINDOWS)) == 2
    ab = _f("A4", 60, "Staff_A and Staff_B not wearing gloves", sub_item="GLOVE_WEAR")
    assert len(consolidate_intra_video_findings([a, ab], WINDOWS)) == 2
    c1 = _f("A4", 10, "Staff_A did not change gloves after handwash", sub_item="GLOVE_CHANGE")
    c2 = _f("A4", 40, "Staff_A did not change gloves after trash", sub_item="GLOVE_CHANGE")
    assert len(consolidate_intra_video_findings([c1, c2], WINDOWS)) == 2


def test_c1_rte_barehand_merges_40s_not_220s() -> None:
    a = _f("C1", 30, "Staff_A bare hand grabs lemon slice", sub_item="RTE_BAREHAND", severity=Severity.RED_LINE)
    b = _f("C1", 70, "Staff_A bare hand grabs mint", sub_item="RTE_BAREHAND", severity=Severity.RED_LINE)
    c = _f("C1", 290, "Staff_A bare hand grabs fruit", sub_item="RTE_BAREHAND", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([a, b], WINDOWS)) == 1
    assert len(consolidate_intra_video_findings([a, c], WINDOWS)) == 2


def test_a3_never_time_merges_two_short_handwashes_r11_guard() -> None:
    a = _f("A3", 20, "Staff_A net foam scrubbing 8s < 20s")
    b = _f("A3", 44, "Staff_A net foam scrubbing 10s < 20s")
    assert len(consolidate_intra_video_findings([a, b], WINDOWS)) == 2
    assert len(deduplicate_overlapping_findings([a, b], 60.0, rule_merge_windows=WINDOWS)) == 2


def test_c4_never_merges_across_severity_or_subclause() -> None:
    apron = _f("C4", 10, "Staff_A apron left on the counter")
    phone = _f("C4", 50, "Staff_A using mobile phone while attending customer at front bar", severity=Severity.RED_LINE)
    watch = _f("C4", 80, "Staff_A wearing a wrist watch")
    apron2 = _f("C4", 200, "Staff_A apron still on the counter")
    out = consolidate_intra_video_findings([apron, phone, watch, apron2], WINDOWS)
    assert len(out) == 3
    assert [f.severity for f in out] == [Severity.NORMAL, Severity.RED_LINE, Severity.NORMAL]
    assert "also observed" in out[0].evidence and "watch" not in out[0].evidence


def test_b5_never_merges_open_lid_with_scoop_in_bin() -> None:
    lid = _f("B5", 10, "Ice bin lid left open")
    scoop = _f("B5", 40, "Ice scoop left inside ice bin", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([lid, scoop], WINDOWS)) == 2


def test_no_windows_is_exact_noop_and_disposition_gate() -> None:
    a = _f("A4", 10, "Staff_A no gloves", sub_item="GLOVE_WEAR")
    b = _f("A4", 30, "Staff_A no gloves", sub_item="GLOVE_WEAR", disposition=Disposition.SUSPECTED)
    assert consolidate_intra_video_findings([b, a], None) == [b, a]
    assert consolidate_intra_video_findings([b, a], {}) == [b, a]
    assert len(consolidate_intra_video_findings([a, b], WINDOWS)) == 2


def test_slice_local_findings_merge_with_local_confirm_anchor() -> None:
    a = _f("C1", 30, "Staff_A bare hand", sub_item="RTE_BAREHAND", contextualise=False)
    b = _f("C1", 70, "Staff_A bare hand", sub_item="RTE_BAREHAND", confirm_sec=75, contextualise=False)
    out = consolidate_intra_video_findings([a, b], WINDOWS)
    assert len(out) == 1 and out[0].timestamp_in_clip == "00:30" and out[0].confirm_timestamp_in_clip == ""
    ctx = out[0].with_segment_context(1, 600.0)
    assert ctx.global_offset_sec == 630.0 and ctx.confirm_global_offset_sec is None
    # The head's OWN confirm anchor survives the merge.
    a2 = _f("C1", 30, "Staff_A bare hand", sub_item="RTE_BAREHAND", confirm_sec=36, contextualise=False)
    out2 = consolidate_intra_video_findings([a2, b], WINDOWS)
    assert len(out2) == 1 and out2[0].confirm_timestamp_in_clip == "00:36"


def test_dedup_merges_across_slices_but_keeps_best_clip_and_confirm_anchor() -> None:
    a = _f("A4", 500, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR", seg=0, start=0.0)
    b = _f("A4", 100, "Staff_A not wearing gloves at sink", sub_item="GLOVE_WEAR", seg=1, start=540.0)
    b = b.model_copy(update={"evidence_clip_local_path": "/tmp/b.mp4", "evidence_drive_url": "https://drive/b"})
    # Global 500 vs 640: beyond the 60s overlap window, so only Col J consolidation can merge them.
    out = deduplicate_overlapping_findings([a, b], 60.0, rule_merge_windows=WINDOWS)
    assert len(out) == 1
    # Round 92b: the row adopts the pre-cut clip AND that member's timing (clip + anchors in sync).
    assert out[0].global_offset_sec == 640.0 and out[0].segment_index == 1
    assert out[0].evidence_drive_url == "https://drive/b"
    assert out[0].evidence.startswith("Staff_A not wearing gloves")
    assert out[0].confirm_global_offset_sec is None
    assert len(deduplicate_overlapping_findings([a, b], 60.0)) == 2


def test_combine_cross_slice_precut_clip_never_renders_backwards_source_span() -> None:
    # Case A: unclipped head 08:20 (confirm 08:28) + slice #1 member 10:40 with a pre-cut clip [637, 650].
    from cctv_audit.portal import build_tab1_anchor_line

    head = _f("A4", 500, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR", confirm_sec=508, seg=0, start=0.0)
    b = _f("A4", 100, "Staff_A not wearing gloves at sink", sub_item="GLOVE_WEAR", confirm_sec=107, seg=1, start=540.0)
    b = b.model_copy(update={
        "evidence_clip_local_path": "/tmp/b.mp4", "evidence_drive_url": "https://drive/b",
        "clip_start_sec": 637.0, "clip_end_sec": 650.0, "clip_action_sec": 3.0, "clip_confirm_sec": 10.0,
        "clip_duration_sec": 13.0,
    })
    (m,) = consolidate_intra_video_findings([head, b], WINDOWS)
    assert (m.global_offset_sec, m.confirm_global_offset_sec, m.segment_index) == (640.0, 647.0, 1)
    line = build_tab1_anchor_line(m)
    assert line == "📍 Clip 00:03->00:10 (Source 10:40->10:47 · 13s)"
    assert "08:28" not in line


def test_combine_keeps_head_uploaded_clip_over_higher_confidence_unclipped_member() -> None:
    # Case B: head's clip was uploaded (local path cleared, duration kept); a later unclipped or
    # upload-failed member with higher confidence must not wipe it.
    head = _f("A4", 10, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR", confidence=0.8).model_copy(update={
        "evidence_clip_local_path": None, "evidence_drive_url": "https://drive.google.com/file/d/up/view",
        "clip_start_sec": 7.0, "clip_end_sec": 19.0, "clip_action_sec": 3.0, "clip_duration_sec": 12.0,
    })
    raw = _f("A4", 120, "Staff_A bare hands at ice", sub_item="GLOVE_WEAR", confidence=0.95).model_copy(
        update={"evidence_drive_url": "https://drive.google.com/file/d/source/view"}
    )
    failed = raw.model_copy(update={"clip_fallback_reason": "upload_failed", "clip_duration_sec": 12.0})
    for other in (raw, failed):
        (m,) = consolidate_intra_video_findings([head, other], WINDOWS)
        assert m.evidence_drive_url == "https://drive.google.com/file/d/up/view"
        assert m.clip_duration_sec == 12.0 and m.clip_fallback_reason == ""
        assert m.global_offset_sec == 10.0 and m.confidence == 0.95


def test_person_rules_without_staff_tags_never_merge() -> None:
    mop = _f("C1", 5, "Staff washed floor mop inside the tea-prep sink", severity=Severity.RED_LINE)
    cup = _f("C1", 8, "Staff fingers touching interior wall of beverage cup", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([mop, cup], WINDOWS)) == 2
    c4 = [_f("C4", 4 + 2 * i, f"Confirmed POS violation #{i}", severity=Severity.RED_LINE) for i in range(3)]
    assert len(consolidate_intra_video_findings(c4, WINDOWS)) == 3


def test_b5_equipment_rows_merge_staffless_only_within_same_subclause() -> None:
    lid1 = _f("B5", 10, "Ice bin lid left open")
    lid2 = _f("B5", 200, "Ice bin lid still open", confirm_sec=240)
    out = consolidate_intra_video_findings([lid1, lid2], WINDOWS)
    assert len(out) == 1 and out[0].global_offset_sec == 10.0 and out[0].confirm_global_offset_sec is None
    scoop = _f("B5", 20, "Ice scoop left inside ice bin", severity=Severity.RED_LINE)
    cup = _f("B5", 40, "Staff scooping ice with a cup", severity=Severity.RED_LINE)
    pour = _f("B5", 60, "Staff poured excess ice back into the ice bin", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([scoop, cup, pour], WINDOWS)) == 3


# ───────────────────────────── Round 88 referee fixes ─────────────────────────────


def test_r88_1_c1_tagged_distinct_zero_tolerance_hazards_never_merge() -> None:
    mop = _f("C1", 60, "Staff_A washing mop inside the food-prep sink", severity=Severity.RED_LINE)
    cup = _f("C1", 120, "Staff_A fingers touching interior wall of customer cup", severity=Severity.RED_LINE)
    drop = _f("C1", 130, "Staff_A reused dropped bar spoon from floor", severity=Severity.RED_LINE)
    step = _f("C1", 140, "Staff_A stepped onto operating countertop", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([mop, cup, drop, step], WINDOWS)) == 4
    mop2 = _f("C1", 90, "Staff_A washing mop inside the food-prep sink again", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([mop, mop2], WINDOWS)) == 2  # non-RTE C1 is per-occurrence


def test_r88_2_c4_attire_apron_trait_does_not_hijack_and_unspecified_never_merges() -> None:
    phone = _f("C4", 10, "Staff_A (wearing black apron) using mobile phone while attending customer", severity=Severity.RED_LINE)
    lean = _f("C4", 30, "Staff_A (wearing black apron) leaning on counter waiting for customers", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([phone, lean], WINDOWS)) == 2
    watch = _f("C4", 10, "Staff_A (in black apron) wearing a watch")
    removed = _f("C4", 40, "Staff_A removed apron and left it on the counter")
    assert len(consolidate_intra_video_findings([watch, removed], WINDOWS)) == 2
    clip = _f("C4", 10, "Staff_A wearing decorative hair clip")
    studs = _f("C4", 30, "Staff_A wearing ear studs")  # both ACCESSORY -> may merge (same sub-clause)
    assert len(consolidate_intra_video_findings([clip, studs], WINDOWS)) == 1
    unk1 = _f("C4", 10, "Staff_A grooming issue observed")
    unk2 = _f("C4", 30, "Staff_A grooming issue observed again")
    assert len(consolidate_intra_video_findings([unk1, unk2], WINDOWS)) == 2
    lean2 = _f("C4", 120, "Staff_A leaning on the counter again", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([lean, lean2], WINDOWS)) == 1


def test_r88_2_b5_incidental_keywords_and_compound_rows() -> None:
    lid = _f("B5", 10, "Ice bin lid left open after staff used ice scoop", severity=Severity.RED_LINE)
    scoop = _f("B5", 30, "Ice scoop left stored inside ice bin", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([lid, scoop], WINDOWS)) == 2
    scoop_bucket = _f("B5", 50, "Ice scoop left inside ice bin next to ice bucket", severity=Severity.RED_LINE)
    transport = _f("B5", 70, "Ice bucket transported without a lid", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([scoop_bucket, transport], WINDOWS)) == 2
    assert len(consolidate_intra_video_findings([scoop, scoop_bucket], WINDOWS)) == 1
    compound = _f("B5", 90, "Ice scoop left inside ice bin and lid left open", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([scoop, compound], WINDOWS)) == 2
    unclassified = _f("B5", 95, "Ice handling issue", severity=Severity.RED_LINE)
    unclassified2 = _f("B5", 99, "Ice handling issue", severity=Severity.RED_LINE)
    assert len(consolidate_intra_video_findings([unclassified, unclassified2], WINDOWS)) == 2


def test_r88_3_c3_c5_c6_c7_d3_d4_subclauses_never_cross_merge() -> None:
    pairs = [
        ("C3", "Staff_A smoking near back door", "Staff_A sleeping on stool", Severity.RED_LINE),
        ("C5", "Trash bin lid left open", "Standing water on prep floor uncleaned", Severity.RED_LINE),
        ("C6", "Staff_A did not wipe tea maker hot water nozzle", "Staff_A left chiller door open", Severity.NORMAL),
        ("C7", "Staff_A let customer wait 15s without greeting", "Staff_A handed receipt with one hand", Severity.RED_LINE),
        ("D3", "Staff_A understaffing causing order backlog", "Staff_A idle overstaffing", Severity.NORMAL),
        ("D4", "Staff_A skipped measuring cup", "Staff_A wrong ice-adding sequence", Severity.NORMAL),
    ]
    for rule, ev1, ev2, sev in pairs:
        a = _f(rule, 10, ev1, severity=sev)
        b = _f(rule, 40, ev2, severity=sev)
        assert len(consolidate_intra_video_findings([a, b], WINDOWS)) == 2, rule
    same = [_f("C5", 10 + 60 * i, "Trash bin lid left open", severity=Severity.RED_LINE) for i in range(3)]
    assert len(consolidate_intra_video_findings(same, WINDOWS)) == 1


def test_r88_4_tune_loop_deserialize_preserves_merge_window() -> None:
    from eval.tune_loop import deserialize_rules_json, serialize_rules_json, validate_single_layer_mutation

    restored = deserialize_rules_json(serialize_rules_json(DEFAULT_CHAGEE_V25_RULES))
    assert restored == list(DEFAULT_CHAGEE_V25_RULES)
    assert {r.rule_id: r.merge_window_sec for r in restored}["A4"] == 300
    legacy = [{k: v for k, v in d.items() if k != "merge_window_sec"} for d in serialize_rules_json(DEFAULT_CHAGEE_V25_RULES)]
    assert all(r.merge_window_sec == 0 for r in deserialize_rules_json(legacy))
    layer, _errs = validate_single_layer_mutation(
        DEFAULT_LAYER1_TEMPLATE, DEFAULT_CHAGEE_V25_RULES, DEFAULT_LAYER1_TEMPLATE + "\n", restored
    )
    assert layer == "layer1"


def test_r88_5_origin_from_prior_segment_rows_never_merge() -> None:
    a = _f("A4", 10, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR")
    b = _f("A4", 40, "Staff_A not wearing gloves", sub_item="GLOVE_WEAR").model_copy(
        update={"origin_from_prior_segment": True}
    )
    out = consolidate_intra_video_findings([a, b], WINDOWS)
    assert len(out) == 2 and out[1].origin_from_prior_segment is True
    assert len(consolidate_intra_video_findings([b, a], WINDOWS)) == 2


def test_r88_6_col_j_non_finite_values_fall_back_to_zero() -> None:
    base = list(rules_to_sheet_rows([_rule("A4")])[1][:9])
    rows = [list(SHEET_RULE_HEADER)] + [base + [cell] for cell in ("inf", "-inf", "nan", "1e309", "Infinity")]
    assert [r.merge_window_sec for r in parse_rules_from_sheet_rows(rows)] == [0, 0, 0, 0, 0]
