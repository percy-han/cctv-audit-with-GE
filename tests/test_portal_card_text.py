"""Portal card text: title of the right sub-clause, clock of the shown moment, red-line wording only on red lines."""

from __future__ import annotations

import pytest

from cctv_audit import portal

CARD_02 = (
    "Carried over from the prior segment where filtered tea was poured into an ice-prepared container on the rear "
    "counter at 07:49:44 (prior clip 04:44). Staff_A (Staff_A-Female-BlackGloves-BeigeApron-BackKitchen) did not stir "
    "the tea. The 30-second stirring window expired at 07:50:14 (00:14 of this clip) without stirring."
)
CARD_07 = (
    "Carried over from the prior segment where brewing started at 08:08:06 (prior clip 03:05), the tea maker was "
    "dripping at this clip's start (00:00 / OSD 08:10:01). Nobody stirred (by 00:30 / OSD 08:10:31, >30s elapsed)."
)
CARD_06 = (
    "① [NORMAL · 02:38] A container was placed under the tea maker (OSD 08:02:17). Staff_A removed it at 02:33 "
    "(OSD 08:07:34) and left at 02:38 (OSD 08:07:39).\n② [NORMAL · 04:08] At 04:08 (OSD 08:09:09), Staff_A carried it out."
)


@pytest.mark.parametrize(
    "text, ts, clock",
    [
        (CARD_02, "00:14 (Slice#0 @00:14)", "07:50:14"),
        (CARD_07, "00:30", "08:10:31"),
        (CARD_06, "04:08", "08:09:09"),
        (CARD_06, "02:38", "08:07:39"),
        ("Staff_A used a phone (OSD 12:14:58)", "03:00", "12:14:58"),
        ("At 14:02 (OSD 10:00:00) a phone", "24:07 (Slice#1 @14:07)", "10:00:05"),
        ("At 00:05 (OSD 00:00:01) x", "00:02", "23:59:58"),
        ("At 08:05:10 (00:10) action with 25:99:99 (02:10)", "00:10", "08:05:10"),
        ("carried over from 07:49:44 (00:00); confirmed at 08:05:10", "05:10 (Slice#0 @05:10)", "08:05:10"),
        ("08:05:10 (08:05) vs 08:10:00 (12:55)", "12:55 (Slice#1 @02:55)", "08:10:00"),
        ("08:05:10（@00:10）员工摸鼻子，08:06:10（@01:10）拿冰铲", "01:10", "08:06:10"),
        ("no clock here at 01:20", "01:20", ""),
        ("", "", ""),
    ],
)
def test_clock_is_the_one_of_the_shown_moment(text, ts, clock) -> None:
    assert portal.clock_at_moment(text, ts) == clock


@pytest.mark.parametrize(
    "text, start",
    [
        ("Staff_B-Female-BeigeApron-BackKitchen had her mask pulled below the chin", "1.1 Personal Grooming: Mask"),
        ("Staff_A wearing a beige apron, mask below the chin", "1.1 Personal Grooming: Mask"),
        ("Staff_A (mask below the chin)", "1.1 Personal Grooming: Mask"),
        ("员工A穿着围裙，口罩拉到下巴", "1.1 Personal Grooming: Mask"),
        ("Staff_A wearing black apron, leaning on the counter", "1.4 On-Duty Conduct: Leaning"),
        ("Staff_A wearing a black apron with loose hair clip", "1.1 Personal Grooming: Prohibited Jewelry"),
        ("Staff_A wearing beige apron, untidy hair", "Staff Grooming"),
        ("Staff_A left her apron on the bar stool", "1.2 Apron"),
        ("Apron not kept in designated storage", "1.2 Apron"),
        ("Removed apron hung on the shelf", "1.2 Apron"),
        ("Staff_A is not wearing an apron", "1.2 Apron"),
        ("Staff_A not wearing an apron, mask lowered", "Staff Grooming"),
        ("Staff_A leaned on the counter", "1.4 On-Duty Conduct: Leaning"),
        ("Staff_A wears a watch", "1.1 Personal Grooming: Prohibited Jewelry"),
    ],
)
def test_c4_title(text, start) -> None:
    assert portal._infer_sub_clause_title_pair("C4", "", text)[0].startswith(start)


def _finding(rule_id: str, severity: str, disposition: str = "CONFIRMED", desc: str = "x", url: str = "https://drive.google.com/file/d/clipclipclip/view"):
    row = ["j", "v.mp4", "00:10", rule_id, disposition, severity, 0.9, desc, url, "PENDING_HUMAN_REVIEW", ""]
    return portal._build_findings_and_ledger_from_rows(audit_id="j", tab1_rows=[row], tab2_rows=[], sop_catalog=[])[0][0]


@pytest.mark.parametrize("rule_id", ["A2", "B2", "B3", "C1", "C4"])
def test_normal_rows_never_say_red_line(rule_id) -> None:
    keys = ("sub_clause_title_en", "sub_clause_title_zh", "rule_subtitle_en", "rule_subtitle_zh", "rectification_en", "rectification_zh")
    normal = _finding(rule_id, "NORMAL", desc="phone")
    for k in keys[:4]:
        assert "Red Line" not in normal[k] and "红线" not in normal[k], (k, normal[k])
        assert normal[k].strip() and "  " not in normal[k]
    red = _finding(rule_id, "RED_LINE", desc="phone")
    assert red["sub_clause_title_en"] == portal._infer_sub_clause_title_pair(rule_id, "", "phone")[0]


def test_unverified_rows_without_a_clip_still_open_the_source_video() -> None:
    old = _finding("A2", "RED_LINE", "UNVERIFIED", "left frame\n📍 Full 5m Source Video (Action @00:10)")
    legacy = _finding("A2", "RED_LINE", "UNVERIFIED", "left frame")
    checked = _finding("A2", "RED_LINE", "UNVERIFIED", "x\nObserved: a | To verify: b\n📍 Clip 00:03 (Source 00:10 · 12s)")
    assert old["full_source_video"] and legacy["full_source_video"] and not checked["full_source_video"]


def test_page_script_labels() -> None:
    src = portal.__file__
    html = open(src, encoding="utf-8").read()
    assert html.count('"Fail Red Line"') == 1 and "const failLabel" in html
    assert "isUnv(f) || f.full_source_video" not in html


def test_cost_table_reads_the_columns_the_report_writes() -> None:
    from types import SimpleNamespace

    from cctv_audit import gcp
    from cctv_audit import gcs_gateway as gg
    from cctv_audit.agentic_auditor import TokenLedgerRow

    row = TokenLedgerRow(
        audit_id="j", auditor_folder_id="folder1", video_filename="001.mp4", video_duration_sec=300.0, resolution="1920x1080",
        model_version_used="m", prompt_version_used="p", prompt_token_count=100, thoughts_token_count=20,
        candidates_token_count=3, total_token_count=123, estimated_cost_usd=0.5, e2e_latency_ms=45_000,
    )
    header, values = gg.build_tab2_values([row])
    assert header == gg.TAB2_HEADERS == gcp.TAB2_HEADERS and len(header) == len(values)
    assert dict(zip(header, values))["Thinking Tokens"] == 20 and dict(zip(header, values))["Video Filename"] == "001.mp4"
    ckpt = SimpleNamespace(file_id="", findings=[], ledger_rows=[row])
    running = portal._fallback_rows_from_job(SimpleNamespace(completed_segments={"a": ckpt}, job_id="j"))[1]
    for rows in ([values], running):
        (shown,) = portal._build_findings_and_ledger_from_rows(audit_id="j", tab1_rows=[], tab2_rows=rows, sop_catalog=[])[1]
        assert (shown["video_filename"], shown["duration_sec"], shown["latency_sec"]) == ("001.mp4", 300.0, 45.0)
        assert (shown["prompt_tokens"], shown["thoughts_tokens"], shown["output_tokens"], shown["total_tokens"]) == (100, 20, 3, 123)


def test_card_without_its_own_clock_uses_the_other_cards_of_the_video() -> None:
    def show(*cards, video="v.mp4"):
        rows = [["j", video, ts, "A2", "CONFIRMED", "NORMAL", 0.9, text, "u", "", ""] for ts, text in cards]
        out = portal._build_findings_and_ledger_from_rows(audit_id="j", tab1_rows=rows, tab2_rows=[], sop_catalog=[])[0]
        return [f["osd_clock"] for f in out]

    paired = ("00:23", "washes at 00:23 (OSD 08:05:23), done at 00:40 (OSD 08:05:40)")
    assert show(paired, ("01:42", "since 08:06:18 the staff ..."), ("02:37", "no clock")) == ["08:05:23", "08:06:42", "08:07:37"]
    # One pair alone, or pairs that disagree (another slice or video), are not enough to calculate from.
    assert show(("00:23", "at 00:23 (OSD 08:05:23)"), ("02:37", "no clock")) == ["08:05:23", ""]
    assert show(paired, ("04:00", "at 01:00 (OSD 09:00:00) and 08:01:01")) == ["08:05:23", "08:01:01"]
    # The second slice counts from its own start and may follow a recording gap: it neither teaches nor uses the clock.
    second = ("04:20 (Slice#1 @00:20)", "at 00:20 (OSD 08:09:20) and 00:40 (OSD 08:09:40)")
    assert show(second, ("00:30 (Slice#0 @00:30)", "at 08:05:30 staff touched trash")) == ["08:09:20", "08:05:30"]
    first = ("00:23 (Slice#0 @00:23)", paired[1])
    assert show(first, ("06:10 (Slice#1 @01:10)", "at 08:13:10 staff touched nose")) == ["08:05:23", "08:13:10"]
    # A whole-clip card (00:00) keeps its own clock; the same moment named twice counts once.
    assert show(paired, ("00:00", "at 08:08:15 the bin is open"), ("00:00", "bin open")) == ["08:05:23", "08:08:15", "08:05:00"]
    assert show(("00:20", "00:20 (OSD 08:09:20); again 00:20 (OSD 08:09:20)"), ("02:00", "no clock")) == ["08:09:20", ""]
