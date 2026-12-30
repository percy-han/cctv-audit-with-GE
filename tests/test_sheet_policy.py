"""The Master Sheet decides severity and what is never reported (`apply_sheet_policy_to_findings`)."""

from __future__ import annotations

import pytest

from cctv_audit.agentic_auditor import Disposition, Finding, Severity, Status, apply_sheet_policy_to_findings
from cctv_audit.prompt_manager import (
    DEFAULT_CHAGEE_V25_RULES,
    PromptModelConfig,
    RuntimeSwitches,
    parse_runtime_switches,
)


def _f(rule: str, evidence: str = "x", severity: Severity = Severity.RED_LINE, disposition=Disposition.CONFIRMED) -> Finding:
    return Finding(rule_id=rule, evidence=evidence, severity=severity, disposition=disposition).sanitise()


def _cfg(never=(), **severities: str) -> PromptModelConfig:
    rules = [
        r.model_copy(update={"severity": severities.get(r.rule_id, r.severity)}) for r in DEFAULT_CHAGEE_V25_RULES
    ]
    return PromptModelConfig(rules=rules, switches=RuntimeSwitches(never_report_items=list(never)))


def test_unchanged_sheet_keeps_every_correctly_graded_row() -> None:
    red = [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES if r.severity == "RED_LINE"]
    normal = [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES if r.severity == "NORMAL"]
    rows = [_f(r) for r in red] + [_f(r, severity=Severity.NORMAL) for r in red + normal]
    rows += [Finding(rule_id="A3", disposition=Disposition.COMPLIANT).sanitise()]
    assert apply_sheet_policy_to_findings(rows, _cfg()) == rows


def test_normal_in_the_sheet_beats_a_red_line_from_the_model() -> None:
    rows = [_f("B5"), _f("b5 ice scoop"), _f("C1"), _f("B5", disposition=Disposition.UNVERIFIED)]
    out = apply_sheet_policy_to_findings(rows, _cfg(B5="NORMAL"))
    assert [f.severity for f in out] == [Severity.NORMAL, Severity.NORMAL, Severity.RED_LINE, Severity.NORMAL]
    assert [f.severity for f in apply_sheet_policy_to_findings(rows, _cfg())] == [Severity.RED_LINE] * 4


def test_never_report_drops_only_the_named_sub_item() -> None:
    lean = _f("C4", "Staff_A leaned against the front counter for 20 seconds")
    phone = _f("C4", "Staff_A used a mobile phone at the front bar")
    both = _f("C4", "Staff_A leaned on the counter while using a phone")
    other_rule = _f("C1", "Staff_A leaned over the ice bin")
    rows = [lean, phone, both, other_rule]
    assert apply_sheet_policy_to_findings(rows, _cfg(["C4:LEANING"])) == [phone, both, other_rule]
    assert apply_sheet_policy_to_findings(rows, _cfg(["C4"])) == [other_rule]
    assert apply_sheet_policy_to_findings(rows, _cfg()) == rows


def test_non_violation_rows_are_never_touched() -> None:
    ok = Finding(rule_id="C8", disposition=Disposition.COMPLIANT).sanitise()
    assert ok.status == Status.COMPLIANT and apply_sheet_policy_to_findings([ok], _cfg(["C8"])) == [ok]


@pytest.mark.parametrize("entry", ["C4:LEANIN", "C1:LEANING", "Z9:X"])
def test_unknown_sub_item_is_reported_not_silently_ignored(entry) -> None:
    s = parse_runtime_switches({"Never_Report_Items": entry})
    assert s.never_report_items == [] and len(s.warnings) == 1 and "ignored" in s.warnings[0]


def test_normal_cross_contamination_items_have_their_own_row() -> None:
    """Sheet row `C1-2` (NORMAL): graded by code, never folded into a C1 red line, no red-line wording."""
    from types import SimpleNamespace

    from cctv_audit import portal
    from cctv_audit.agentic_auditor import (
        Disposition,
        Finding,
        Severity,
        aggregate_video_findings_by_rule,
        apply_country_override_to_findings,
        apply_sheet_policy_to_findings,
    )

    def found(rule, sub, evidence, at):
        return Finding(rule_id=rule, disposition=Disposition.CONFIRMED, severity=Severity.RED_LINE, sub_item=sub,
                       evidence=evidence, timestamp_in_clip=at).sanitise().with_segment_context(0, 0.0)

    split = [SimpleNamespace(rule_id="C1", severity="RED_LINE"), SimpleNamespace(rule_id="C1-2", severity="NORMAL")]
    cfg = SimpleNamespace(rules=split, switches=None, country_code="SG", country_exempt_items=["GLOVES"],
                          country_disabled_rule_ids=[])
    rows = [found("C1", "", "Staff_B reuses a dropped spoon", "03:00"),
            found("C1-2", "", "Staff_A touches the inner wall of a cup", "00:20"),
            found("B5", "RTE_BAREHAND", "Staff_A grabs ice with bare hands", "01:00")]
    rows = apply_sheet_policy_to_findings(apply_country_override_to_findings(rows, cfg), cfg)
    got = {f.rule_id: f.severity for f in aggregate_video_findings_by_rule(rows)}
    assert got == {"C1": Severity.RED_LINE, "C1-2": Severity.NORMAL}
    # A Sheet without the extra row keeps the old target.
    cfg.rules = split[:1]
    old = apply_country_override_to_findings([found("B5", "RTE_BAREHAND", "Staff_A grabs ice", "01:00")], cfg)
    assert old[0].rule_id == "C1"
    for title in (portal._CLEAN_SUBTITLE_BY_RULE["C1"], portal._CLEAN_SUBTITLE_ZH_BY_RULE["C1"]):
        shown = portal.title_for_severity(title, "NORMAL")
        assert not any(w in shown for w in ("Red Line", "Zero-Tolerance", "红线", "零容忍")), shown
