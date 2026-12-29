"""v2.1 second check and hand-to-face list: one question per alert, exemptions first, nothing lost, nothing billed twice."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

from cctv_audit import agentic_auditor as aa
from cctv_audit import portal
from cctv_audit import second_check as sc
from cctv_audit.agentic_auditor import (
    Disposition,
    FaceContact,
    Finding,
    ResolvedPriorState,
    Severity,
    WindowResult,
    supersede_prior_unverified,
)
from cctv_audit.gcs_gateway import build_source_video_url
from cctv_audit.prompt_manager import (
    DEFAULT_CHAGEE_V25_RULES,
    CountryOverrideProfile,
    PromptManager,
    PromptModelConfig,
    RuntimeSwitches,
    apply_country_override_to_prompt_config,
    clear_prompt_manager_caches,
    render_v25_system_instruction,
)
from cctv_audit.video_ingestor import VideoMetadataItem, VideoSliceSegment
from tests import test_store_report_rule_aggregation as harness
from tests.test_store_report_rule_aggregation import _ckpt, _f, _make_mp4, _run_resume, needs_ffmpeg

ON = dict(second_check_model="gemini-4-argon")
FACE = dict(ON, face_contact_list=True)
SLICES = {0: sc.SliceRef("gs://b/seg_0.mp4", 0.0, 300.0, "2026-12-28 08:00:00"), 1: sc.SliceRef("gs://b/seg_1.mp4", 240.0, 300.0)}


def _cfg(rules=None, **switches: Any) -> PromptModelConfig:
    rules = list(DEFAULT_CHAGEE_V25_RULES) if rules is None else rules
    return PromptModelConfig(
        active_prompt_version="P",
        active_model_version="gemini-3.8-flash",
        rules=rules,
        system_instruction=render_v25_system_instruction("P", rules),
        switches=RuntimeSwitches(**switches),
    )


class Model:
    """Fake Gemini: `decide(prompt)` returns a verdict, an exception, or raw text."""

    def __init__(self, monkeypatch, decide: Callable[[str], Any] = lambda _p: "SUPPORTED") -> None:
        self.calls: List[Dict[str, Any]] = []
        self.active = self.peak = 0

        async def _gen(**kw: Any) -> Any:
            part, prompt = kw["contents"]
            self.calls.append({"model": kw["model"], "prompt": prompt, "uri": part.file_data.file_uri, "meta": part.video_metadata})
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            answer = decide(prompt)
            if isinstance(answer, Exception):
                raise answer
            text = answer if answer.startswith("{") or answer == "garbage" else json.dumps(
                {"what_is_visible": "hands | on\ncounter", "seen_from": "direct", "verdict": answer, "reason": f"because {answer}"}
            )
            return SimpleNamespace(
                parsed=None, text=text,
                usage_metadata=SimpleNamespace(prompt_token_count=1000, thoughts_token_count=20, candidates_token_count=30),
            )

        monkeypatch.setattr(sc, "generate_content_with_retry", _gen)


def _check(cfg, findings, contacts=None, slices=SLICES, **kw) -> sc.SecondCheckResult:
    return asyncio.run(
        sc.SecondChecker(**kw).check_video(
            audit_id="j", folder_id="f", video_filename="v.mp4", findings=findings, slices=slices,
            prompt_cfg=cfg, face_contacts=contacts,
        )
    )


def _alert_of(prompt: str) -> str:
    return prompt.split("Alert: ")[1].split("\n")[0]


# ───────────────────────── one question per alert ─────────────────────────


def test_off_means_no_call_and_untouched_findings(monkeypatch) -> None:
    m = Model(monkeypatch)
    rows = [_f("B5", "00:20", evidence="scoop")]
    out = _check(_cfg(), rows, {0: [FaceContact(what_touched="NOSE", with_what="BARE_HAND", start_sec=1, end_sec=2)]})
    assert out.findings == rows and out.ledger_row is None and m.calls == []


def test_several_violations_in_one_video_are_judged_one_by_one(monkeypatch) -> None:
    rows = [
        _f("B5", "00:20", evidence="E-scoop-1", severity=Severity.RED_LINE),
        _f("B5", "04:00", evidence="E-scoop-2", severity=Severity.RED_LINE),  # same rule again, much later
        _f("C4", "00:20", evidence="E-phone"),  # same second, another rule
        _f("C1", "02:00", evidence="E-mop", disposition=Disposition.SUSPECTED),
        _f("A2", "01:00", evidence="E-unv", disposition=Disposition.UNVERIFIED),
        _f("C3", "01:00", evidence="E-ok", disposition=Disposition.COMPLIANT),
    ]
    verdicts = {"E-scoop-1": "CONTRADICTED", "E-scoop-2": "SUPPORTED", "E-phone": "SUPPORTED", "E-mop": "NOT_VISIBLE"}
    m = Model(monkeypatch, lambda p: verdicts[_alert_of(p)])
    out = _check(_cfg(**ON), rows)
    assert sorted(_alert_of(c["prompt"]) for c in m.calls) == sorted(verdicts)
    assert {c["model"] for c in m.calls} == {"gemini-4-argon"} and m.peak <= 4
    got = {f.evidence: f for f in out.findings}
    assert len(out.findings) == 6, "the second check never deletes a row"
    assert got["E-scoop-2"].disposition == Disposition.CONFIRMED and got["E-scoop-2"].severity == Severity.RED_LINE
    assert got["E-phone"].disposition == Disposition.CONFIRMED
    for key in ("E-scoop-1", "E-mop"):
        f = got[key]
        assert f.disposition == Disposition.UNVERIFIED and f.unverified_missing.startswith("because")
        assert "|" not in f.unverified_observed and "\n" not in f.unverified_observed
    assert (got["E-unv"], got["E-ok"]) == (rows[4], rows[5])
    row = out.ledger_row
    assert row.row_kind == "second_check" and row.model_version_used == "gemini-4-argon"
    assert (row.prompt_token_count, row.total_token_count) == (4000, 4200)
    assert row.estimated_cost_usd == pytest.approx(4000 / 1e6 * 4 + 200 / 1e6 * 20)
    assert "2 confirmed, 2 sent to manual check, 0 not completed" in row.fallback_warning


def test_each_question_carries_its_own_rule_and_footage(monkeypatch) -> None:
    m = Model(monkeypatch)
    late = _f("B5", "01:40", seg=1, start=240.0, evidence="late")
    chain = _f("A2", "00:10", confirm_timestamp_in_clip="04:30", evidence="chain")
    whole = Finding(rule_id="C8", timestamp_in_clip="FULL_CLIP", disposition=Disposition.CONFIRMED, evidence="whole").sanitise().with_segment_context(0, 0.0)
    _check(_cfg(**ON), [late, chain, whole])
    by = {_alert_of(c["prompt"]): c for c in m.calls}
    rules = {r.rule_id: r for r in DEFAULT_CHAGEE_V25_RULES}
    assert rules["B5"].check_instruction in by["late"]["prompt"] and rules["C4"].check_instruction not in by["late"]["prompt"]
    # Times are inside the slice, not inside the source video (slice 1 starts at 240 s).
    assert by["late"]["uri"] == "gs://b/seg_1.mp4"
    assert (by["late"]["meta"].start_offset, by["late"]["meta"].end_offset, by["late"]["meta"].fps) == ("95s", "115s", 5.0)
    assert "starts at 01:40 of the full video, about 5 seconds after" in by["late"]["prompt"]
    # A long chain keeps its whole length (no cut-out middle) at a lower frame rate; A2 needs A1's trigger list.
    assert (by["chain"]["meta"].start_offset, by["chain"]["meta"].end_offset) == ("5s", "285s")
    assert 1.0 <= by["chain"]["meta"].fps < 5.0
    assert rules["A1"].check_instruction in by["chain"]["prompt"] and rules["A2"].check_instruction in by["chain"]["prompt"]
    assert (by["whole"]["meta"].start_offset, by["whole"]["meta"].end_offset) == ("0s", "300s")


@pytest.mark.parametrize("start, end, dur", [(0, 0, 300), (299, 299, 300), (300, 300, 300), (10, 5, 300), (0, 600, 600), (0, 0, 0), (5, 5, 3)])
def test_window_is_always_valid(start, end, dur) -> None:
    lo, hi, fps = sc.check_window(start, end, dur, pre=5, post=15)
    assert 0 <= lo < hi and hi <= max(dur, 1) and 1.0 <= fps <= 5.0


# ───────────────────────── failures ─────────────────────────


@pytest.mark.parametrize("answer", [RuntimeError("429 RESOURCE_EXHAUSTED"), "garbage", '{"verdict": "MAYBE"}'])
def test_failure_keeps_the_alert_and_says_so(monkeypatch, answer) -> None:
    Model(monkeypatch, lambda p: answer if "bad" in _alert_of(p) else "CONTRADICTED")
    bad, good = _f("B5", "00:20", evidence="bad"), _f("C4", "00:30", evidence="good")
    out = _check(_cfg(**ON), [bad, good])
    assert out.findings[0].disposition == Disposition.CONFIRMED and out.findings[0].evidence == "bad [Second check not completed]"
    assert out.findings[1].disposition == Disposition.UNVERIFIED
    assert "1 not completed" in out.ledger_row.fallback_warning and "⚠️" in out.ledger_row.fallback_warning


def test_hung_model_does_not_hold_the_job(monkeypatch) -> None:
    async def _hang(**_kw):
        await asyncio.sleep(3600)

    monkeypatch.setattr(sc, "generate_content_with_retry", _hang)
    out = _check(_cfg(**ON), [_f("B5", "00:20", evidence="x")], video_timeout_sec=0.05)
    assert out.findings[0].disposition == Disposition.CONFIRMED and out.findings[0].second_check_verdict == "NOT_CHECKED"


def test_not_asked_when_the_footage_cannot_answer(monkeypatch) -> None:
    m = Model(monkeypatch, lambda _p: "CONTRADICTED")
    carried = _f("A2", "00:20", origin_from_prior_segment=True, evidence="carried")
    no_uri = _f("B5", "00:20", evidence="no footage")
    done = _f("C4", "00:20", evidence="done").model_copy(update={"second_check_verdict": "SUPPORTED"})
    out = _check(_cfg(**ON), [carried, no_uri, done], slices={0: sc.SliceRef("", 0.0, 300.0)})
    assert m.calls == [] and [f.disposition for f in out.findings] == [Disposition.CONFIRMED] * 3
    assert out.findings[0] == carried and out.findings[2] == done
    assert "1 carried over" in out.ledger_row.fallback_warning


def test_next_video_cannot_close_a_row_sent_to_manual_review() -> None:
    cut_off = _f("A2", "04:55", disposition=Disposition.UNVERIFIED, evidence="left frame")
    reviewed = cut_off.model_copy(update={"second_check_verdict": "NOT_VISIBLE"})
    closing = [ResolvedPriorState(rule_id="A2", resolution="COMPLIANT")]
    assert supersede_prior_unverified([cut_off], [], closing) == ([], 1)
    assert supersede_prior_unverified([reviewed], [], closing) == ([reviewed], 0)


# ───────────────────────── exemptions stay exempt ─────────────────────────


def _front_bar(**switches) -> PromptModelConfig:
    profile = CountryOverrideProfile(
        country_code="MY+FRONTBAR", exempt_items=frozenset({"MASK"}), disabled_rule_ids=frozenset({"A3"}), enabled=True, zone_scoped=True
    )
    return apply_country_override_to_prompt_config(_cfg(**switches), profile, matched_folder="KL FrontBar")


def test_exempt_items_are_never_asked_about_and_never_come_back(monkeypatch) -> None:
    m = Model(monkeypatch)
    cfg = _front_bar(**ON)
    rows = [_f("C4", "00:10", sub_item="MASK", evidence="mask"), _f("A3", "00:20", evidence="five-step"), _f("A2", "00:30", evidence="unwashed")]
    # As in production: the exemption filter runs on the first pass before the second check sees anything.
    first_pass = aa.apply_country_override_to_findings(rows, cfg)
    out = _check(cfg, first_pass)
    assert [_alert_of(c["prompt"]) for c in m.calls] == ["unwashed"]
    assert "Mask exemption" in m.calls[0]["prompt"] and "this store folder" in m.calls[0]["prompt"]
    assert [f.rule_id for f in out.findings] == ["A2"]
    # Even if an exempt row slipped in, the filter after the second check removes it.
    assert [f.rule_id for f in _check(cfg, rows).findings] == ["A2"]


def test_sheet_severity_and_never_report_apply_to_the_result(monkeypatch) -> None:
    Model(monkeypatch)
    rules = [r.model_copy(update={"severity": "NORMAL"}) if r.rule_id == "B5" else r for r in DEFAULT_CHAGEE_V25_RULES]
    out = _check(_cfg(rules, never_report_items=["C8"], **ON), [_f("B5", "00:10", severity=Severity.RED_LINE, evidence="a"), _f("C8", "00:20", evidence="b")])
    assert [(f.rule_id, f.severity) for f in out.findings] == [("B5", Severity.NORMAL)]


# ───────────────────────── hand-to-face list ─────────────────────────


def _c(start, end=None, person="Staff_A", what="NOSE") -> FaceContact:
    return FaceContact(person=person, what_touched=what, with_what="BARE_HAND", start_sec=start, end_sec=end if end is not None else start + 1.5)


def test_face_contact_becomes_a_row_only_through_the_second_check(monkeypatch) -> None:
    verdicts = {"01:00": "SUPPORTED", "02:00": "NOT_VISIBLE", "03:00": "CONTRADICTED"}
    m = Model(monkeypatch, lambda p: verdicts[_alert_of(p).split(" from ")[1][:5]])
    out = _check(_cfg(**FACE), [], {0: [_c(60), _c(120, what="MOUTH_OR_CHIN"), _c(180)], 1: [_c(290.0)]} | {1: []})
    assert "alerts: 0 confirmed, 0 sent to manual check, 0 not completed; hand-to-face contacts: 3 checked, 2 reported" in (
        out.ledger_row.fallback_warning
    )
    assert len(m.calls) == 3 and (m.calls[0]["meta"].start_offset, m.calls[0]["meta"].end_offset) == ("55s", "122s")
    a, b = out.findings
    assert (a.rule_id, a.disposition, a.severity, a.global_offset_sec) == ("A2", Disposition.CONFIRMED, Severity.RED_LINE, 60.0)
    assert a.on_screen_clock.endswith("08:01:00") and a.evidence.startswith("Staff_A: ")
    assert (b.disposition, b.global_offset_sec) == (Disposition.UNVERIFIED, 120.0) and b.unverified_missing


def test_face_contact_already_reported_or_listed_twice_is_not_asked_again(monkeypatch) -> None:
    m = Model(monkeypatch)
    reported = _f("A2", "01:02", evidence="Staff_A touched nose then food")
    contacts = {0: [_c(60), _c(61, person="Staff_B"), _c(250)], 1: [_c(10.5)]}  # 240 + 10.5 s = the 250 s contact again
    _check(_cfg(**FACE), [reported], contacts)
    asked = [_alert_of(c["prompt"]) for c in m.calls]
    assert len(asked) == 3 and sum("Staff_B" in a for a in asked) == 1 and sum("04:10" in a for a in asked) == 1


def test_face_contacts_need_rule_a2(monkeypatch) -> None:
    m = Model(monkeypatch)
    contacts = {0: [_c(60)]}
    only_b4 = [r for r in DEFAULT_CHAGEE_V25_RULES if r.rule_id == "B4"]
    for cfg in (_cfg(only_b4, **FACE), _cfg(never_report_items=["A2"], **FACE), _cfg(**ON), _cfg(face_contact_list=True)):
        assert not aa.face_contacts_wanted(cfg)
        _check(cfg, [], contacts)
    assert m.calls == []
    assert aa.face_contacts_wanted(_front_bar(**FACE)), "exempting A3 must keep the unwashed-hands check"


def test_face_contact_limit_is_reported(monkeypatch) -> None:
    m = Model(monkeypatch, lambda _p: "CONTRADICTED")
    out = _check(_cfg(**FACE), [], {0: [_c(10 * i, 10 * i + 1 + i / 10) for i in range(20)] + [_c(9999)]})
    assert len(m.calls) == 12 and "8 beyond the limit" in out.ledger_row.fallback_warning and out.findings == []
    m.calls.clear()
    _check(_cfg(**FACE), [], {0: [_c(1), _c(3), _c(5), _c(7), _c(9)]}, slices={0: sc.SliceRef("gs://b/s.mp4", 0.0, 12.0)})
    assert len(m.calls) == 4


def test_first_pass_changes_only_when_the_list_is_on(monkeypatch) -> None:
    seen: List[Any] = []
    contact = _c(12)

    async def _gen(**kw):
        seen.append(kw["gen_config"])
        payload = {"people": ["Staff_A"], "face_contacts": [contact.model_dump()], "findings": []}
        return SimpleNamespace(parsed=None, text=json.dumps(payload), usage_metadata=None)

    monkeypatch.setattr(aa, "generate_content_with_retry", _gen)
    seg = VideoSliceSegment(source_file_id="v", source_filename="v.mp4", segment_index=0, start_offset_sec=0.0, end_offset_sec=300.0, gcs_uri="gs://b/s.mp4")

    def run(cfg):
        return asyncio.run(aa.AgenticAuditor().analyze_segment(audit_id="a", folder_id="f", segment=seg, prompt_cfg=cfg))[0]

    assert getattr(run(_cfg(**ON)), "face_contacts", None) is None and seen[-1].response_schema is WindowResult
    assert run(_cfg(**FACE)).face_contacts == [contact]
    fields = list(seen[-1].response_schema.model_fields)
    assert fields[fields.index("people") + 1] == "face_contacts" and [f for f in fields if f != "face_contacts"] == list(WindowResult.model_fields)
    rules = list(DEFAULT_CHAGEE_V25_RULES)
    off, on = render_v25_system_instruction("P", rules), render_v25_system_instruction("P", rules, face_contacts=True)
    assert "face_contacts" not in off and on.index("Step 1b") < on.index("# Step 2: Visual Adjudication Rules")
    from cctv_audit.prompt_store import bundled_pack

    assert on.replace(bundled_pack().text("face_contacts.md"), "") == off


def test_model_that_does_not_exist_switches_the_check_off_with_a_warning(monkeypatch) -> None:
    from tests.test_prompt_store import _Sheet

    clear_prompt_manager_caches()
    for error, on in ((RuntimeError("404 NOT_FOUND model"), False), (TimeoutError("503 UNAVAILABLE"), True)):
        pm = PromptManager(sheet_client=_Sheet({"Second_Check_Model": "gemini-9-typo", "Face_Contact_List": "ON"}))

        async def _probe(model, error=error):
            if model == "gemini-9-typo":
                raise error

        monkeypatch.setattr(pm, "_probe_single_model", _probe)
        cfg = asyncio.run(pm.load_active_config(sheet_id="SHEET_SECOND_CHECK_000000"))
        assert bool(cfg.switches.second_check_model) is on and aa.face_contacts_wanted(cfg) is on
        assert ("Step 1b" in cfg.system_instruction) is on
        assert ("cannot be used" in (cfg.model_fallback_warning or "")) is not on


# ───────────────────────── whole job ─────────────────────────


def _pipeline(monkeypatch, cfg) -> None:
    async def _load(self, sheet_id=None):
        return cfg.model_copy(deep=True)

    monkeypatch.setattr(harness._PM, "load_active_config", _load)


@needs_ffmpeg
def test_job_with_mixed_verdicts(tmp_path: Path, monkeypatch) -> None:
    m = Model(monkeypatch, lambda p: "CONTRADICTED" if "false alarm" in _alert_of(p) else "SUPPORTED")
    _pipeline(monkeypatch, _cfg(**FACE))
    vid = VideoMetadataItem(file_id="vid1", filename="001.mp4", width=320, height=180, duration_sec=60.0,
                            local_path=_make_mp4(tmp_path / "src" / "001.mp4", 60.0))
    rows = [
        _f("B5", "00:05", severity=Severity.RED_LINE, evidence="Staff_A scoop left inside the ice bin (false alarm)"),
        _f("B5", "00:30", severity=Severity.RED_LINE, evidence="Staff_A scoop left inside the ice bin"),
        _f("C4", "00:20", severity=Severity.RED_LINE, evidence="Staff_B phone (false alarm)"),
    ]
    ck = _ckpt("sc0001", vid, 0, rows, slice_gcs_uri="gs://b/s0.mp4", slice_duration_sec=60.0, face_contacts=[_c(40)])
    done, gw = _run_resume(tmp_path, monkeypatch, [vid], {"vid1:0": ck}, job_id="sc0001")
    # B5 (merge window 300 s, same person, same sub-item): the wrong one goes to manual review alone.
    assert sorted((r[3], r[4]) for r in gw.tab1_rows) == [("A2", "CONFIRMED"), ("B5", "CONFIRMED"), ("B5", "UNVERIFIED"), ("C4", "UNVERIFIED")]
    b5 = next(r for r in gw.tab1_rows if r[3] == "B5" and r[4] == "CONFIRMED")
    assert b5[2].startswith("00:30") and "①" not in b5[7]
    assert (done.violations_found, done.unverified_count, done.red_line_count) == (2, 2, 2)
    # Every row has a short clip, and the portal offers the source video next to it.
    assert len(gw.uploads) == 4 and all("/clip_" in r[8] for r in gw.tab1_rows)
    findings, _ = portal._build_findings_and_ledger_from_rows(
        audit_id="sc0001", tab1_rows=gw.tab1_rows, tab2_rows=[], sop_catalog=[], source_video_urls=portal.build_source_video_url_map(done)
    )
    unv = next(f for f in findings if f["rule_id"] == "C4")
    assert unv["full_source_video"] is False and unv["clip_duration_sec"] > 0
    assert unv["source_video_url"] == build_source_video_url("vid1") and unv["unverified_missing"].startswith("because")
    ckpt = done.completed_segments["vid1:0"]
    assert ckpt.second_checked and ckpt.clips_completed and ckpt.second_check_ledger_row.total_token_count == 4 * 1050
    assert done.total_tokens_used == 10 + 4 * 1050
    # A resume of the finished job asks nothing again and reports the same.
    asked = len(m.calls)
    _done2, gw2 = _run_resume(tmp_path / "again", monkeypatch, [vid], dict(done.completed_segments), job_id="sc0001")
    assert len(m.calls) == asked and gw2.uploads == [] and [(r[2][:5], *r[3:8]) for r in gw2.tab1_rows] == [(r[2][:5], *r[3:8]) for r in gw.tab1_rows]


@needs_ffmpeg
def test_crash_while_cutting_clips_repeats_neither_the_check_nor_the_closure(tmp_path: Path, monkeypatch) -> None:
    from cctv_audit.audit_service import AuditService
    from cctv_audit.jobs import JobState

    m = Model(monkeypatch, lambda p: "NOT_VISIBLE" if "blocked" in _alert_of(p) else "SUPPORTED")
    _pipeline(monkeypatch, _cfg(**ON))
    vids = [
        VideoMetadataItem(file_id=f"vid{i}", filename=f"00{i}.mp4", width=320, height=180, duration_sec=60.0,
                          local_path=_make_mp4(tmp_path / "src" / f"00{i}.mp4", 60.0))
        for i in (1, 2)
    ]
    kw = dict(slice_gcs_uri="gs://b/s.mp4", slice_duration_sec=60.0)
    two_open = [_f("A2", "00:50", disposition=Disposition.UNVERIFIED, evidence=f"Staff_{s} left frame") for s in "CD"]
    segs = {
        "vid1:0": _ckpt("sc0002", vids[0], 0, two_open, **kw),
        "vid2:0": _ckpt("sc0002", vids[1], 0, [
            _f("A2", "00:10", origin_from_prior_segment=True, evidence="Staff_C resumed without washing"),
            _f("B5", "00:20", evidence="blocked view"),
        ], **kw),
    }
    real_cut, state = AuditService._cut_one_clip, {"crash": True}

    async def _cut(self, ctx, ckpt, prev, f):
        if state["crash"] and ctx.video_item.file_id == "vid2":
            raise RuntimeError("worker killed")
        return await real_cut(self, ctx, ckpt, prev, f)

    monkeypatch.setattr(AuditService, "_cut_one_clip", _cut)
    with pytest.raises(AssertionError, match="worker killed"):
        _run_resume(tmp_path, monkeypatch, vids, segs, job_id="sc0002")
    from cctv_audit.jobs import UserScopedJobStore

    failed = asyncio.run(UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="").get("sup@chagee.com", "sc0002"))
    ck = failed.completed_segments
    assert failed.state == JobState.FAILED and ck["vid2:0"].second_checked and not ck["vid2:0"].clips_completed
    assert ck["vid2:0"].prior_video_closed and len(ck["vid1:0"].findings) == 1
    asked = len(m.calls)
    state["crash"] = False
    done, gw = _run_resume(tmp_path / "retry", monkeypatch, vids, dict(ck), job_id="sc0002")
    assert len(m.calls) == asked == 1
    # Exactly one of the two open rows was closed, once.
    assert sorted((r[1], r[3], r[4]) for r in gw.tab1_rows) == [
        ("001.mp4", "A2", "UNVERIFIED"), ("002.mp4", "A2", "CONFIRMED"), ("002.mp4", "B5", "UNVERIFIED"),
    ]
    assert sum(1 for c in done.completed_segments.values() if c.second_check_ledger_row) == 1
