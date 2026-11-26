"""Milestone M2 · Module 1 (SOP tightening, design §2.1 / §2.6): REQ-016 / REQ-021 rule surfaces.

Covers the 8 rule surfaces of §2.1.1 (bundled YAML visual scan + rules, DEFAULT_CHAGEE_V25_RULES,
DEFAULT_VISUAL_SCAN_TARGETS, DEFAULT_LAYER1_TEMPLATE, the sop/master_sheet snapshot, portal copy),
the deterministic same-slice A1/A2 guard (§2.1.4), the severity-aware rectification formatter (§2.1.5)
and the golden-set v1 -> v1.1 retirement ruler (§2.1.6).
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest
import yaml

from cctv_audit import agentic_auditor
from cctv_audit.agentic_auditor import (
    Disposition,
    Finding,
    Severity,
    Status,
    WindowResult,
    _reconcile_a1_and_a2_findings,
)
from cctv_audit.config import config
from cctv_audit.prompt_manager import (
    BUNDLED_SOP_YAML_PATH,
    DEFAULT_CHAGEE_V25_RULES,
    DEFAULT_LAYER1_TEMPLATE,
    DEFAULT_VISUAL_SCAN_TARGETS,
    PromptManager,
    PromptModelConfig,
    SopRuleItem,
    parse_rules_from_sheet_rows,
    rules_to_sheet_rows,
)
from cctv_audit.video_ingestor import VideoSliceSegment

ROOT = Path(__file__).resolve().parent.parent
BANNED_RE = re.compile(
    r"(?i)(hairnet|\bhat\b|帽|发网|\bcapped\b|exposed hair|back kitchen[^\n]{0,40}phone"
    r"|after using a mobile phone|including handles)"
)


def _rule(rule_id: str) -> SopRuleItem:
    return next(r for r in DEFAULT_CHAGEE_V25_RULES if r.rule_id == rule_id)


class _SheetClientFromRows:
    """Sheet path: rules come back through the 10-column Sheet serialisation (H/I criteria + optional J merge_window_sec)."""

    def __init__(self, rows: List[List[str]]) -> None:
        self._rows = rows

    async def read_tab0_pointers(self, sheet_id: str) -> dict:
        return {"Active_Prompt_Version": "Prompt_v2.6_REQ016"}

    async def read_prompt_tab_rules(self, sheet_id: str, tab_name: str) -> List[SopRuleItem]:
        return parse_rules_from_sheet_rows(self._rows)

    async def append_available_models(self, sheet_id: str, new_models: List[str]) -> None:
        return None


def test_rendered_prompt_zero_hat_hairnet_and_back_kitchen_phone_ban_across_both_paths() -> None:
    from eval.tune_loop import MAX_TOTAL_RULE_CHARS, validate_layer2_rules

    sheet_rows = rules_to_sheet_rows(DEFAULT_CHAGEE_V25_RULES)
    bundled_cfg = asyncio.run(PromptManager(sheet_client=None).load_active_config(sheet_id=""))
    sheet_cfg = asyncio.run(
        PromptManager(sheet_client=_SheetClientFromRows(sheet_rows)).load_active_config(sheet_id="SHEET_REQ016_TEST")
    )
    assert bundled_cfg.prompt_source == "bundled_zero_gws"
    assert sheet_cfg.prompt_source == "master_sheet/Prompt_v2.6_REQ016"
    for cfg in (bundled_cfg, sheet_cfg):
        assert len(cfg.rules) == 24
        assert len(cfg.visual_scan_targets) == 10
        assert BANNED_RE.findall(cfg.system_instruction) == []
        # C7 keeps its own "uncapped" wording; the word-bounded ban must not touch it.
        assert "uncapped" in cfg.system_instruction
        assert "at the Front Bar (POS/Order Zone) using a personal mobile phone" in cfg.system_instruction
    # Every exported Sheet column (incl. pass_criteria H / fail_criteria I) is clean.
    for row in sheet_rows:
        assert BANNED_RE.findall(" | ".join(str(c) for c in row)) == [], row[0]

    # Trap T1: the bundled YAML visual scan is the live one and must mirror the Python baseline exactly.
    raw_yaml_text = BUNDLED_SOP_YAML_PATH.read_text(encoding="utf-8")
    assert BANNED_RE.findall(raw_yaml_text) == []
    raw_yaml = yaml.safe_load(raw_yaml_text)
    assert raw_yaml["version"] == 2
    assert [(v["subject"], v["question"]) for v in raw_yaml["visual_scan"]] == [
        (t.subject, t.question) for t in DEFAULT_VISUAL_SCAN_TARGETS
    ]
    assert [r["id"] for r in raw_yaml["rules"]] == [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES]
    for y, r in zip(raw_yaml["rules"], DEFAULT_CHAGEE_V25_RULES):
        assert (y["severity"], y["description"], y["pass_criteria"], y["fail_criteria"]) == (
            r.severity, r.check_instruction, r.pass_criteria, r.fail_criteria
        ), r.rule_id
    assert "Back Kitchen" not in DEFAULT_VISUAL_SCAN_TARGETS[8].question

    # Regenerated local snapshot (scripts/init_sop_sheet.py --local-only) carries the same clean rules.
    snapshot = json.loads((ROOT / "sop" / "master_sheet.json").read_text(encoding="utf-8"))
    assert BANNED_RE.findall(json.dumps(snapshot, ensure_ascii=False)) == []

    # Char budget (C1-2): validated by the frozen tune-loop guardrail, with the exact §2.1.3 ledger.
    assert validate_layer2_rules(DEFAULT_CHAGEE_V25_RULES) == []
    total = sum(len(r.check_instruction) for r in DEFAULT_CHAGEE_V25_RULES)
    assert total == 31_447 <= 31_450 < MAX_TOTAL_RULE_CHARS
    per_rule = {r.rule_id: len(r.check_instruction) for r in DEFAULT_CHAGEE_V25_RULES}
    assert {k: per_rule[k] for k in ("A1", "A2", "A3", "A4", "B5", "C1", "C3", "C4")} == {
        "A1": 1930, "A2": 1744, "A3": 1963, "A4": 1149, "B5": 819, "C1": 1154, "C3": 372, "C4": 1548,
    }
    # R4-M-02: the untouched customer clauses survive the rewrite verbatim.
    assert "Reusing ingredient packaging dropped on the floor or dirty sink area without sanitizing" in _rule("C1").check_instruction
    assert "Ice buckets and ice maker lids must be covered when transporting ice" in _rule("B5").check_instruction
    assert "Personal belongings not kept in designated storage" in _rule("C4").check_instruction
    assert "Must wear gloves when handling food or food-contact ice/surfaces" in _rule("A4").check_instruction
    # REQ-021 / R5-L-02: front-bar-only phone red line and front-bar-only filming.
    assert "Front-Bar Customer-Attending Mobile Phone Rule" in _rule("C4").check_instruction
    assert "Recording personal/non-work videos in front of customers at the customer-facing bar" in _rule("C3").check_instruction
    for text in (_rule("C3").pass_criteria, _rule("C3").fail_criteria):
        assert "personal/non-work videos in front of customers at the front bar" in text


def test_layer1_step2_must_report_clauses_carry_rule_local_exemption_qualifier_and_pass_tune_loop() -> None:
    from eval.tune_loop import validate_layer1_template

    tpl = DEFAULT_LAYER1_TEMPLATE
    assert validate_layer1_template(tpl) == []
    assert tpl.count("CHAGEE") == 1
    assert tpl.count("apron") == 1
    assert "围裙" not in tpl
    assert "**Rule-Local Exemption Priority**" in tpl
    assert "overrides Principles 1, 2, and 4" in tpl
    qualifier = "unless the Step 3 rule explicitly defines a rule-local uncertainty or duration exemption"
    step21 = tpl[tpl.index("## 2.1 Contact Determination"): tpl.index("## 2.2 State-Change Traceback")]
    step23 = tpl[tpl.index("## 2.3 Posture & Occlusion"): tpl.index("## 2.4 Hand-to-Mouth Actions")]
    assert "**suspected contact is never exempted**" in step21 and qualifier in step21
    assert "must report as `SUSPECTED`**" in step23 and qualifier in step23
    # Principle 5 no longer hardcodes a 20s [T-2s, T+18s] clip; dual anchors drive the backend instead.
    assert "20-second" not in tpl and "T+18s" not in tpl
    assert "`confirm_timestamp_in_clip`" in tpl
    for rule_name in ("Last-10s Closure Check", "No Evidence-Free Inherited Violations", "Report Static States Once"):
        assert rule_name in tpl
    assert "`Staff_A-Male-ShortHair-Glasses-CupStation`" in tpl
    assert "Once gloves/apron/mask are confirmed worn" in tpl
    assert BANNED_RE.findall(tpl) == []
    # The rendered prompt still contains the {placeholders} filled.
    cfg = asyncio.run(PromptManager(sheet_client=None).load_active_config(sheet_id=""))
    assert "{step3_checklist_md}" not in cfg.system_instruction


def _finding(rule_id: str, evidence: str, *, ts: str = "00:10", osd: str = "", disp=Disposition.CONFIRMED,
             severity: str = "") -> Finding:
    return Finding(
        rule_id=rule_id, disposition=disp, timestamp_in_clip=ts, on_screen_clock=osd,
        evidence=evidence, severity=severity or Severity.NONE,
    ).sanitise()


def test_a1_nine_items_outer_handle_exemption_and_unpaired_a1_retained_as_normal() -> None:
    a1 = _rule("A1")
    assert a1.severity == "NORMAL"
    assert "ONLY 9 high-risk cross-contamination triggers" in a1.check_instruction
    assert [n for n in range(1, 10) if f"\n{n}. " in a1.check_instruction] == list(range(1, 10))
    assert "EXPLICIT EXTERIOR HANDLE EXEMPTION" in a1.check_instruction
    assert "pulling/pushing only the exterior handle of an under-counter trash drawer" in a1.check_instruction
    assert "**DO NOT open a window and DO NOT report**" in a1.check_instruction
    assert "touching the front bar transparent spit guard" in a1.check_instruction  # listed as a NON-trigger
    assert _rule("A4").severity == "NORMAL"

    a2_staff_a = _finding("A2", "Staff_A-Male-ShortHair touched floor 01:00 then gloved", ts="01:20", osd="10:01:20")
    dup_a1 = _finding("A1", "Staff_A-Male-ShortHair picked up a cup from the floor", ts="01:00", osd="10:01:00")
    other_a1 = _finding("A1", "Staff_B-Female-LongHair touched trash bag interior", ts="01:05", osd="10:01:05")
    untagged_a1_near = _finding("A1", "Partner touched the floor", ts="02:00", osd="10:02:00")
    lone_a1_far = _finding("A1", "Partner used a nose inhaler", ts="09:00", osd="10:09:00")
    unverified_a1 = _finding("A1", "员工C picked items from floor, left frame", ts="09:30", disp=Disposition.UNVERIFIED)
    compliant_a1 = _finding("A1", "Staff_D washed hands", ts="03:00", disp=Disposition.COMPLIANT)
    assert dup_a1.severity == Severity.RED_LINE  # sanitise() default before the guard

    out = _reconcile_a1_and_a2_findings(
        [a2_staff_a, dup_a1, other_a1, untagged_a1_near, lone_a1_far, unverified_a1, compliant_a1]
    )
    by_ev = {f.evidence: f for f in out}
    assert dup_a1.evidence not in by_ev  # merged into Staff_A's A2
    assert untagged_a1_near.evidence not in by_ev  # untagged, 40s from the A2 -> same event
    assert by_ev[a2_staff_a.evidence].severity == Severity.RED_LINE
    # Disjoint explicit staff tags never pair; unpaired A1 stays for review as NORMAL, never dropped.
    assert by_ev[other_a1.evidence].severity == Severity.NORMAL
    assert by_ev[other_a1.evidence].disposition == Disposition.CONFIRMED
    assert by_ev[lone_a1_far.evidence].severity == Severity.NORMAL
    assert by_ev[unverified_a1.evidence].disposition == Disposition.UNVERIFIED
    assert by_ev[unverified_a1.evidence].severity == Severity.NORMAL
    assert by_ev[compliant_a1.evidence].status == Status.COMPLIANT
    assert [f.evidence for f in out] == [
        a2_staff_a.evidence, other_a1.evidence, lone_a1_far.evidence, unverified_a1.evidence, compliant_a1.evidence,
    ]

    # Wired into AgenticAuditor.analyze_segment right after sanitise().
    async def _fake_generate(*, model, contents, gen_config, **_kwargs):
        return SimpleNamespace(
            parsed=WindowResult(findings=[
                Finding(rule_id="A1", disposition=Disposition.CONFIRMED, timestamp_in_clip="01:00",
                        evidence="Staff_A-Male touched floor"),
                Finding(rule_id="A2", disposition=Disposition.CONFIRMED, timestamp_in_clip="01:20",
                        evidence="Staff_A-Male gloved without handwash"),
                Finding(rule_id="A1", disposition=Disposition.SUSPECTED, timestamp_in_clip="04:00",
                        evidence="Staff_B-Female held mop"),
            ]),
            text="",
            usage_metadata=SimpleNamespace(prompt_token_count=1, thoughts_token_count=0,
                                           candidates_token_count=1, total_token_count=2),
        )

    segment = VideoSliceSegment(source_file_id="vid1", source_filename="Footage1.mov", segment_index=0,
                                start_offset_sec=0.0, end_offset_sec=300.0,
                                gcs_uri="gs://bucket/jobs/media/m2/vid1/seg_0.mp4")
    orig = agentic_auditor.generate_content_with_retry
    agentic_auditor.generate_content_with_retry = _fake_generate
    try:
        parsed, _ledger = asyncio.run(agentic_auditor.AgenticAuditor().analyze_segment(
            audit_id="m2", folder_id="f", segment=segment,
            prompt_cfg=PromptModelConfig(active_model_version=config.fallback_model_version, system_instruction="S"),
        ))
    finally:
        agentic_auditor.generate_content_with_retry = orig
    got = [(f.rule_id, f.severity, f.evidence) for f in parsed.findings]
    assert got == [
        ("A2", Severity.RED_LINE, "Staff_A-Male gloved without handwash"),
        ("A1", Severity.NORMAL, "Staff_B-Female held mop"),
    ]


def test_face_wiped_towel_reused_on_hands_belongs_exclusively_to_a2_not_a3() -> None:
    a2, a3 = _rule("A2"), _rule("A3")
    assert a2.severity == "RED_LINE" and a3.severity == "NORMAL"
    # Round 92: no leaked Golden-Set clip IDs in the rule text; same exception semantics.
    assert "R09" not in a2.check_instruction
    assert "**Re-Contamination Exception**" in a2.check_instruction
    assert "wipe the face first and then wiping hands with the same towel" in a2.check_instruction
    assert "report **`A2` `RED_LINE`** exclusively, never `A3`" in a2.check_instruction
    assert "wipes face then hands with the same paper towel" in a2.fail_criteria
    # Any running-water sink wash exempts the A2 red line; its step defects are graded under A3 only.
    assert "**exempt `A2` `RED_LINE`** and grade step defects under `A3` `NORMAL` only" in a2.check_instruction
    # A3 no longer lists the face-then-hands towel as an A3 violation (step 5 or fail criteria).
    step5 = next(line for line in a3.check_instruction.splitlines() if line.startswith("| 5 |"))
    assert "face" not in step5.lower()
    assert "face" not in a3.fail_criteria.lower()
    assert "graded exclusively under `A2` `RED_LINE`, never `A3`" in a3.check_instruction


def test_portal_rule_copy_shorthair_sub_clause_and_format_rectification_for_severity() -> None:
    from cctv_audit import portal

    en, zh = portal._infer_sub_clause_title_pair("C4", "C4", "Staff_A-Male-ShortHair-Glasses wearing watch")
    for bad in ("Cap", "Hairnet", "帽", "发网"):
        assert bad not in en and bad not in zh
    assert en == "1.1 Personal Grooming: Prohibited Jewelry, Accessories or Non-Compliant Attire"
    # "during" / "wearing" contain "ring" but are not jewelry; a ShortHair staff ID is not grooming.
    en_lean, _ = portal._infer_sub_clause_title_pair("C4", "C4", "Staff_A-ShortHair leaning on counter during rush")
    assert en_lean == "1.4 On-Duty Conduct: Leaning Against Counter While Waiting"
    en_phone, zh_phone = portal._infer_sub_clause_title_pair("C4", "C4", "Staff_B uses mobile phone at POS")
    assert en_phone == "1.4 On-Duty Red Line: Personal Mobile Phone Used at Front Bar While Attending Customer"
    assert zh_phone == "1.4 在岗行为红线：前台接待顾客时使用私人手机"
    assert portal._infer_sub_clause_title_pair("A1", "A1", "")[0].startswith("1.5.5 High-Risk Handwashing Trigger")

    static_dicts = (
        portal._CLEAN_SUBTITLE_BY_RULE, portal._CLEAN_SUBTITLE_ZH_BY_RULE, portal._DEFAULT_PASS_EN_BY_RULE,
        portal._DEFAULT_FAIL_EN_BY_RULE, portal._DEFAULT_RECTIFICATION_BY_RULE, portal._DEFAULT_RECTIFICATION_ZH_BY_RULE,
    )
    for table in static_dicts:
        for rid, text in table.items():
            assert BANNED_RE.findall(text) == [], (rid, text)
            assert not re.search(r"(?i)\bcap\b|工作帽", text), (rid, text)
    assert "Front Bar" in portal._DEFAULT_PASS_EN_BY_RULE["C4"]
    assert "in front of customers at the front bar" in portal._DEFAULT_FAIL_EN_BY_RULE["C3"]
    html_tpl = portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
    assert "2s before to 18s after" not in html_tpl
    assert "20s Evidence Clip" not in html_tpl and "20 秒证据视频" not in html_tpl
    assert "Adaptive continuous evidence clip anchored around the detected action" in html_tpl

    fmt = portal.format_rectification_for_severity
    red_en = portal._DEFAULT_RECTIFICATION_BY_RULE["A2"]
    red_zh = portal._DEFAULT_RECTIFICATION_ZH_BY_RULE["A2"]
    assert fmt(red_en, "RED_LINE", is_zh=False) == red_en
    normal_en = fmt(red_en, "NORMAL", is_zh=False)
    assert normal_en.startswith("[Standard Deviation Coaching] ") and "48h" not in normal_en
    normal_zh = fmt(red_zh, "NORMAL", is_zh=True)
    assert normal_zh.startswith("【一般偏差纠偏】") and "红线整改" not in normal_zh
    assert fmt(normal_en, "NORMAL", is_zh=False) == normal_en  # idempotent
    assert fmt("[48h Rectification] Retrain staff", "normal") == "[Standard Deviation Coaching] Retrain staff"
    assert fmt("Plain coaching note", "NORMAL") == "Plain coaching note"
    assert fmt("", "NORMAL") == ""

    def _row(rule_id: str, severity: str) -> list:
        return ["job1", "Footage1.mov", "00:10 (Slice#0 @00:10)", rule_id, "CONFIRMED", severity, "0.9",
                "Staff_A-Male-ShortHair-Glasses evidence", "", "PENDING", ""]

    findings, _ledger = portal._build_findings_and_ledger_from_rows(
        audit_id="job1", tab1_rows=[_row("A2", "NORMAL"), _row("A2", "RED_LINE")], tab2_rows=[], sop_catalog=[],
    )
    assert findings[0]["rectification_en"].startswith("[Standard Deviation Coaching] ")
    assert findings[0]["rectification_zh"].startswith("【一般偏差纠偏】")
    assert findings[1]["rectification_en"].startswith("[48h Red-Line Rectification]")
    assert "Cap" not in findings[0]["sub_clause_title_en"]


@pytest.mark.skipif(
    not ((ROOT / "eval" / "data" / "golden_v1.jsonl").is_file() and (ROOT / "eval" / "data" / "golden_v1_1.jsonl").is_file()),
    reason="private golden dataset (eval/data/golden_v1*.jsonl) not present",
)
def test_golden_v1_1_retires_r03_and_r04_cleanly() -> None:
    from eval import score_run as sr
    from eval.golden_set import RULER_OVERRIDE_KEYS, load_golden

    assert "retired_by" in RULER_OVERRIDE_KEYS
    v1 = load_golden(str(ROOT / "eval" / "data" / "golden_v1.jsonl"))
    v11 = load_golden(str(ROOT / "eval" / "data" / "golden_v1_1.jsonl"))
    assert v1.version == "golden_v1@9426fe9b52"  # frozen ruler untouched
    assert v11.version.startswith("golden_v1_1@") and v11.version != v1.version
    assert (ROOT / "eval" / "data" / "golden_v1.jsonl").read_bytes() == (
        ROOT / "eval" / "data" / "golden_v1_1.jsonl"
    ).read_bytes()
    retired_ids = sorted(it["item_id"] for it in v11.items if it.get("retired_by"))
    assert retired_ids == ["R03", "R04"]
    assert {it["retired_by"] for it in v11.items if it.get("retired_by")} == {"RETIRED_BY_REQ-016"}
    assert not any(it.get("retired_by") for it in v1.items)

    # One finding at every labelled OSD second, plus an A2 alert on the retired R03 clip/window.
    segs: dict = {}
    for it in v1.items:
        fname = it["video_filenames"][0]
        seg = segs.setdefault(fname, {"filename": fname, "segment_index": 0, "findings": []})
        for p in it["parts"]:
            for osd in p["osd_times"]:
                seg["findings"].append({"status": "VIOLATION", "rule_id": "X1", "on_screen_clock": osd,
                                        "evidence": f"violation at {osd}", "violation_disposition": "CONFIRMED"})
    r03 = next(it for it in v1.items if it["item_id"] == "R03")
    segs[r03["video_filenames"][0]]["findings"].append(
        {"status": "VIOLATION", "rule_id": "A2", "on_screen_clock": r03["parts"][0]["osd_times"][0],
         "evidence": "touched hair and spectacles then ice maker", "violation_disposition": "CONFIRMED"})
    jobs = [{"job_id": "j", "completed_segments": {f"{k}:0": v for k, v in segs.items()}}]

    def _judge(cases):
        return [(1.0, f"MATCH={c['response'].split(']')[0].lstrip('[')}; ok") for c in cases]

    findings = sr.flatten_findings(jobs)
    rep_v1 = sr.score([dict(i) for i in v1.items], findings, _judge)
    rep_v11 = sr.score([dict(i) for i in v11.items], findings, _judge)

    assert rep_v1["recall"]["all"]["rows"] == len(v1.items)
    assert "retired_items" not in rep_v1 and "v1_raw_recall" not in rep_v1
    assert rep_v11["recall"]["all"]["rows"] == len(v11.items) - 2
    assert rep_v11["v1_raw_recall"]["all"]["rows"] == len(v11.items)
    assert rep_v11["v1_raw_recall"]["all"]["points"] == rep_v1["recall"]["all"]["points"]
    assert [x["item_id"] for x in rep_v11["retired_items"]] == ["R03", "R04"]
    warn = rep_v11["retired_fp_warnings"]
    assert [w["item_id"] for w in warn] == ["R03"] and warn[0]["rule_id"] == "A2"
    assert rep_v11["alert_density"]["findings"] == rep_v1["alert_density"]["findings"] == len(findings)
    assert rep_v11["sop_category_recall"]["A_Handwashing"]["rows"] == rep_v1["sop_category_recall"]["A_Handwashing"]["rows"] - 2
    rep_v11["judge_model"] = rep_v1["judge_model"] = "injected"
    md11, md1 = sr.render_markdown("v11", rep_v11), sr.render_markdown("v1", rep_v1)
    assert f"v1_raw (pre-retirement, all {len(v11.items)} rows)" in md11
    assert "Retired-Item False-Positive Warnings: 1" in md11
    assert "v1_raw" not in md1
    # M2-M-02: part-level quality metrics exclude retired items; the table labels them explicitly.
    assert rep_v11["quality_metrics"]["window_parts_total"] == rep_v1["quality_metrics"]["window_parts_total"] - 2
    assert rep_v11["quality_metrics"]["point_parts_total"] == rep_v1["quality_metrics"]["point_parts_total"]
    assert "Retired (RETIRED_BY_REQ-016" in md11
    assert "Retired (" not in md1
