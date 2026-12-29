"""Milestone M4 (design §4.1–§4.4): `Tab5_Country_Overrides` multi-country folder auto-detection and the
structured glove-exempt `C1 -> NORMAL` downgrade.

Hermetic: Sheets / Drive are in-memory fakes; no network, no credentials.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cctv_audit import gcp
from cctv_audit import prompt_manager as pm
from cctv_audit import scheduled_auditor as sa
from cctv_audit.agentic_auditor import (
    Disposition,
    Finding,
    Severity,
    Status,
    _NON_EXEMPT_REDLINE_VETO_RE,
    apply_country_override_to_findings,
)
from cctv_audit.prompt_manager import (
    COUNTRY_OVERRIDE_HEADERS,
    TAB5_COUNTRY_OVERRIDES_TITLE,
    CountryOverrideProfile,
    GoogleSheetsConfigClient,
    PromptModelConfig,
    apply_country_override_to_prompt_config,
    build_master_sheet_validation_requests,
    gcs_uri_ancestor_names,
    parse_country_overrides_with_diagnostics,
    resolve_country_override,
)

ROOT = Path(__file__).resolve().parent.parent


def _profile(cc: str, keywords: str, exempt: str = "MASK, GLOVES", disabled: str = "", enabled: bool = True) -> CountryOverrideProfile:
    profiles, _ = parse_country_overrides_with_diagnostics(
        [list(COUNTRY_OVERRIDE_HEADERS), [cc, keywords, exempt, disabled, "", "ENABLED" if enabled else "PAUSED"]]
    )
    return profiles[0]


def _load_init_sop_sheet():
    spec = importlib.util.spec_from_file_location("init_sop_sheet_m4", ROOT / "scripts" / "init_sop_sheet.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _clear_caches():
    pm.clear_prompt_manager_caches()
    gcp._FOLDER_ANCESTRY_CACHE.clear()
    yield
    pm.clear_prompt_manager_caches()
    gcp._FOLDER_ANCESTRY_CACHE.clear()


# ───────────────────────────── 1. Unicode / CJK token matcher ─────────────────────────────


def test_unicode_cjk_token_matcher_matches_singapor_sg_mendian_my_klcc_and_rejects_my_drive_my_store_damalu() -> None:
    sg = _profile("SG", "singapore, singapor, sg, 新加坡")
    my = _profile("MY", "malaysia, my, 马来西亚, 大马")
    hk = _profile("HK", "hong kong, 香港")
    profiles = [sg, my, hk]

    def cc(*segs: str) -> str:
        prof, _seg = resolve_country_override(list(segs), profiles)
        return prof.country_code if prof else ""

    # Positive token-bounded matches.
    assert cc("store1", "singapor", "20261119") == "SG"
    assert cc("SG门店") == "SG"
    assert cc("202611_sg") == "SG"
    assert cc("新加坡乌节路店") == "SG"  # >=3-char CJK name may match inside a segment
    assert cc("MY门店") == "MY"
    assert cc("MY- KLCC") == "MY"
    assert cc("MY-KL") == "MY"
    assert cc("MY_Store_01") == "MY"
    assert cc("my") == "MY"  # the whole directory name equals the code
    assert cc("大马") == "MY"
    assert cc("2026_Hong_Kong") == "HK"
    # Negative: Drive built-ins, lowercase possessives, substrings, 2-char CJK inside a Han word.
    assert cc("My Drive") == ""
    assert cc("My Videos") == ""
    assert cc("Shared drives") == ""
    assert cc("my_store_01") == ""
    assert cc("mystore") == ""
    assert cc("design_sg2") == ""
    assert cc("message_box", "usage_2026", "academy_training", "dummy_data") == ""
    assert cc("大马路店") == ""
    # Nearest ancestor wins (leaf first).
    assert cc("store1", "singapor", "malaysia") == "SG"
    prof, seg = resolve_country_override(["store1", "singapor", "malaysia"], profiles)
    assert seg == "singapor"
    # PAUSED rows never match.
    assert resolve_country_override(["singapor"], [_profile("SG", "singapor", enabled=False)]) == (None, "")


def test_parse_country_overrides_normalises_codes_tokens_and_enabled_flags(caplog: pytest.LogCaptureFixture) -> None:
    rows = [
        list(COUNTRY_OVERRIDE_HEADERS),
        [" sg ", "singapor, sg", " mask , gloves , UNKNOWN_TOKEN ", "c3, D2 phone", "note", "enabled"],
        ["MY", "malaysia", "MASK", "", "", "TRUE"],
        ["ID", "indonesia", "GLOVES", "", "", "PAUSED"],
        ["SG", "dup", "", "", "", "ENABLED"],
        ["", "ignored", "", "", "", "ENABLED"],
    ]
    with caplog.at_level(logging.WARNING, logger="cctv_audit.prompt_manager"):
        profiles, warnings = parse_country_overrides_with_diagnostics(rows)
    by_cc = {p.country_code: p for p in profiles}
    assert set(by_cc) == {"SG", "MY", "ID"}
    assert by_cc["SG"].exempt_items == frozenset({"MASK", "GLOVES"})
    assert by_cc["SG"].disabled_rule_ids == frozenset({"C3", "D2"})
    assert by_cc["SG"].folder_keywords == ("singapor", "sg")
    assert by_cc["SG"].enabled and by_cc["MY"].enabled and not by_cc["ID"].enabled
    assert by_cc["SG"].row_index == 2
    assert any("UNKNOWN_TOKEN" in w for w in warnings)
    assert any("duplicate" in w for w in warnings)
    assert gcs_uri_ancestor_names("gs://bkt/202611/malaysia/store_penang") == ["store_penang", "malaysia", "202611"]
    assert gcs_uri_ancestor_names("gs://bkt/a/b/001.mp4") == ["b", "a"]
    assert gcs_uri_ancestor_names("gs://bkt") == []


# ───────────────────────────── 2. Ancestor plumbing (scheduled + GE) ─────────────────────────────


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, num_retries: int = 0, **_kw: Any):
        return self._fn()


class _HttpErr(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.resp = type("R", (), {"status": status})()


class _FakeDrive:
    def __init__(self, items: Dict[str, Dict[str, Any]], videos: List[Dict[str, Any]], forbidden: set[str]) -> None:
        self.items = items
        self.videos = videos
        self.forbidden = forbidden
        self.get_calls: Dict[str, int] = {}

    def files(self):
        return self

    def list(self, **_kw: Any):
        return _Req(lambda: {"files": list(self.videos)})

    def get(self, *, fileId: str, **_kw: Any):
        def _do():
            self.get_calls[fileId] = self.get_calls.get(fileId, 0) + 1
            if fileId in self.forbidden:
                raise _HttpErr(403)
            if fileId not in self.items:
                raise _HttpErr(404)
            return dict(self.items[fileId])

        return _Req(_do)


def _folder(fid: str, name: str, parent: Optional[str]) -> Dict[str, Any]:
    return {"id": fid, "name": name, "parents": [parent] if parent else [], "trashed": False}


def test_scheduled_discovery_walks_above_rule_root_and_drive_403_stops_cleanly() -> None:
    items = {
        "st1": _folder("st1", "store_orchard", "rule_root"),
        "rule_root": _folder("rule_root", "Daily_Root", "sg_dir"),
        "sg_dir": _folder("sg_dir", "singapor", "secret_parent"),
        "st2": _folder("st2", "store_kl", "rule_root2"),
        "rule_root2": _folder("rule_root2", "KL_Root", "my_dir"),
        "my_dir": _folder("my_dir", "MY-KL", None),
    }
    videos = [
        {"id": "v1", "name": "001.mp4", "parents": ["st1"], "createdTime": "2026-11-24T01:00:00Z",
         "videoMediaMetadata": {"width": 1920, "height": 1080, "durationMillis": 300000}},
        {"id": "v2", "name": "001.mp4", "parents": ["st2"], "createdTime": "2026-11-24T01:00:00Z",
         "videoMediaMetadata": {"width": 1920, "height": 1080, "durationMillis": 300000}},
    ]
    drive = _FakeDrive(items, videos, forbidden={"secret_parent"})
    rules = [
        pm.ScheduledAuditRule(row_index=2, rule_id="R-SG", root_folder_url="rule_root", root_folder_id="rule_root",
                              supervisor_email="sup@chagee.com", lookback_hours=48.0),
        pm.ScheduledAuditRule(row_index=3, rule_id="R-MY", root_folder_url="rule_root2", root_folder_id="rule_root2",
                              supervisor_email="sup@chagee.com", lookback_hours=48.0),
    ]
    routed = sa.discover_and_route_drive_videos_sync(
        drive,
        canonical_enabled_rules=rules,
        max_lookback_hours=48.0,
        now_utc=datetime(2026, 11, 24, 2, 0, tzinfo=timezone.utc),
    )
    c_sg = routed["R-SG"][0]
    assert c_sg.ancestor_names == ["store_orchard", "Daily_Root", "singapor"]
    assert c_sg.ancestor_boundary_reached is True  # 403 above `singapor` stops cleanly
    c_my = routed["R-MY"][0]
    assert c_my.ancestor_names == ["store_kl", "KL_Root", "MY-KL"]
    assert c_my.ancestor_boundary_reached is False  # natural root (no parents)
    profiles = [_profile("SG", "singapor, sg"), _profile("MY", "malaysia, my")]
    assert resolve_country_override(c_sg.ancestor_names, profiles)[0].country_code == "SG"
    assert resolve_country_override(c_my.ancestor_names, profiles)[0].country_code == "MY"

    # GE manual path: cached Drive parent walk; a 403 parent is a clean boundary, never an exception.
    gw = gcp.GoogleWorkspaceGateway()
    gw._drive_service = lambda *a, **kw: drive  # type: ignore[method-assign]
    names, boundary = asyncio.run(gw.resolve_folder_ancestry("st1"))
    assert names == ["store_orchard", "Daily_Root", "singapor"] and boundary is True
    before = dict(drive.get_calls)
    names2, _ = asyncio.run(gw.resolve_folder_ancestry("st1"))
    assert names2 == names and drive.get_calls == before  # 600s cache: zero extra Drive calls
    names3, boundary3 = asyncio.run(gw.resolve_folder_ancestry("st2", max_depth=2))
    assert names3 == ["store_kl", "KL_Root"] and boundary3 is False


# ───────────────────────────── 3. Same-segment conflict ─────────────────────────────


def test_same_segment_multi_country_conflict_disables_override_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    profiles = [_profile("SG", "singapore, singapor, sg"), _profile("MY", "malaysia, my")]
    with caplog.at_level(logging.WARNING, logger="cctv_audit.prompt_manager"):
        prof, note = resolve_country_override(["store1", "sg_my_joint", "malaysia"], profiles)
    assert prof is None and note == "CONFLICT_DEFAULT:MY,SG"
    assert any("conflict" in rec.getMessage().lower() for rec in caplog.records)

    base = PromptModelConfig(
        active_prompt_version="Prompt_v1.0_Standard",
        rules=list(pm.DEFAULT_CHAGEE_V25_RULES),
        system_instruction="BASE",
    )
    out = apply_country_override_to_prompt_config(base, None, match_note=note)
    assert out.country_code == "" and out.country_match_note == "CONFLICT_DEFAULT:MY,SG"
    assert out.active_prompt_version == "Prompt_v1.0_Standard" and out.system_instruction == "BASE"
    assert len(out.rules) == len(base.rules)


def test_apply_country_override_to_prompt_config_removes_disabled_rules_and_stamps_version() -> None:
    rules = list(pm.DEFAULT_CHAGEE_V25_RULES)
    base = PromptModelConfig(
        active_prompt_version="Prompt_v1.0_Standard",
        rules=rules,
        system_instruction=pm.render_v25_system_instruction("Prompt_v1.0_Standard", rules),
    )
    prof = _profile("SG", "singapor", exempt="MASK, GLOVES", disabled="C3, D2")
    prof = prof.model_copy(update={"extra_prompt_note": "SG local note."})
    cfg = apply_country_override_to_prompt_config(base, prof, matched_folder="singapor")
    ids = {r.rule_id for r in cfg.rules}
    assert not ids & {"C3", "D2", "A4"} and {"A2", "C1", "C4"} <= ids
    assert cfg.active_prompt_version == "Prompt_v1.0_Standard+SG"
    assert cfg.base_prompt_version == "Prompt_v1.0_Standard"
    assert cfg.country_code == "SG" and cfg.matched_country_folder == "singapor"
    assert cfg.country_exempt_items == ["GLOVES", "MASK"]
    si = cfg.system_instruction
    step3 = si.index("# Step 3: SOP Checklist")
    block = si.index("## [Active Country SOP Override Profile: SG]")
    assert block > step3 and block < si.index("## [A]")
    assert "SG local note." in si
    assert 'rule_id="C1"' in si[block : block + 3000] and 'sub_item="RTE_BAREHAND"' in si[block : block + 3000]
    assert "`C3`, `D2`" in si[block : block + 3000]
    assert "`A2`" in si[block : block + 3000] and "RED_LINE" in si[block : block + 3000]
    # Tab3/Tab4 workbench configs never receive the overlay (F-29): the base object is untouched.
    assert base.active_prompt_version == "Prompt_v1.0_Standard" and len(base.rules) == len(rules)


# ───────────────────── 4. Tab5 auto-creation / init_sop_sheet non-destructive upgrade ─────────────────────


class _FakeSheets:
    def __init__(self, tabs: Dict[str, List[List[str]]]) -> None:
        self.tabs = {k: [list(r) for r in v] for k, v in tabs.items()}
        self.batch_bodies: List[Dict[str, Any]] = []
        self.updates: List[tuple[str, List[List[str]]]] = []
        self.clears: List[str] = []

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def _meta(self) -> Dict[str, Any]:
        return {"sheets": [{"properties": {"title": t, "sheetId": i + 1}} for i, t in enumerate(self.tabs)]}

    def get(self, *, spreadsheetId: str, range: Optional[str] = None, **_kw: Any):
        if range is None:
            return _Req(self._meta)
        tab = range.split("!")[0].strip("'")
        if tab not in self.tabs:
            raise _HttpErr(400)
        return _Req(lambda: {"values": [list(r) for r in self.tabs[tab]]})

    def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]):
        def _do():
            self.batch_bodies.append(body)
            for req in body.get("requests", []) or []:
                if "addSheet" in req:
                    self.tabs.setdefault(req["addSheet"]["properties"]["title"], [])
            return {}

        return _Req(_do)

    def update(self, *, spreadsheetId: str, range: str, body: Dict[str, Any], **_kw: Any):
        def _do():
            tab = range.split("!")[0].strip("'")
            self.tabs[tab] = [list(r) for r in body["values"]]
            self.updates.append((tab, body["values"]))
            return {}

        return _Req(_do)

    def clear(self, *, spreadsheetId: str, range: str, **_kw: Any):
        def _do():
            self.clears.append(range.split("!")[0].strip("'"))
            return {}

        return _Req(_do)


def _live_tabs_with_portal_links() -> Dict[str, List[List[str]]]:
    return {
        pm.TAB0_TITLE: [["Key", "Value"], ["Active_Prompt_Version", pm.DEFAULT_PROMPT_TAB_TITLE]],
        pm.DEFAULT_PROMPT_TAB_TITLE: pm.rules_to_sheet_rows(list(pm.DEFAULT_CHAGEE_V25_RULES)),
        pm.TAB2_SCHEDULED_TITLE: [list(pm.SCHEDULED_RULE_HEADERS)],
        pm.TAB3_EVAL_TITLE: [list(pm.EVAL_WORKBENCH_HEADERS)],
        pm.TAB4_SPOT_CHECK_TITLE: [list(pm.SHEET_RULE_HEADER)],
        "Tab5_Portal_Links": [["Link_ID", "Title_EN", "URL"], ["bi_dash", "Executive BI", "https://example.com"]],
    }


def test_tab5_auto_creation_seeds_paused_rows_preserves_tab5_portal_links_and_init_sop_preserve_config_tabs() -> None:
    # (a) A legacy `Tab5_Portal_Links` tab is NOT a country tab (exact names only, never `startswith`).
    meta_links_only = {"sheets": [{"properties": {"title": "Tab5_Portal_Links", "sheetId": 9}}]}
    assert build_master_sheet_validation_requests(meta_links_only) == []
    meta_tab5 = {"sheets": [{"properties": {"title": "Tab5_国家豁免配置表", "sheetId": 7}}]}
    reqs = build_master_sheet_validation_requests(meta_tab5)
    assert len(reqs) == 1 and reqs[0]["setDataValidation"]["range"]["startColumnIndex"] == 5
    assert [v["userEnteredValue"] for v in reqs[0]["setDataValidation"]["rule"]["condition"]["values"]] == ["ENABLED", "PAUSED"]

    # (b) Live Sheet auto-creation: header + PAUSED SG/MY sample rows; portal links untouched.
    fake = _FakeSheets(_live_tabs_with_portal_links())
    client = GoogleSheetsConfigClient()
    client._sheets_service = lambda *a, **kw: fake  # type: ignore[method-assign]
    assert asyncio.run(client.ensure_master_sheet_validations("1LiveSheet", force=True)) is True
    assert TAB5_COUNTRY_OVERRIDES_TITLE in fake.tabs
    assert fake.tabs["Tab5_Portal_Links"][1][0] == "bi_dash"
    tab5 = fake.tabs[TAB5_COUNTRY_OVERRIDES_TITLE]
    assert tab5[0] == list(COUNTRY_OVERRIDE_HEADERS)
    assert {r[0]: r[5] for r in tab5[1:]} == {"SG": "PAUSED", "MY": "PAUSED", "ALL": "PAUSED"}
    added = [r["addSheet"]["properties"]["title"] for b in fake.batch_bodies for r in b["requests"] if "addSheet" in r]
    assert added == [TAB5_COUNTRY_OVERRIDES_TITLE]
    # Seeded PAUSED rows parse to zero active profiles (global baseline stays in force).
    profiles = asyncio.run(client.read_country_overrides("1LiveSheet"))
    assert {p.country_code for p in profiles} == {"SG", "MY", "ALL"} and not any(p.enabled for p in profiles)
    # Zero-GWS and the PromptManager wrapper.
    mgr = pm.PromptManager(sheet_client=client, known_valid_models={"gemini-3.8-flash"})
    assert asyncio.run(mgr.load_country_overrides("")) == []

    # (c) gs:// workbook: the Chinese alias resolves exactly like the live Sheet.
    tabs = pm._populate_workbook_tab_aliases(
        {"Tab5_国家豁免配置表": [list(COUNTRY_OVERRIDE_HEADERS), ["MY", "malaysia", "MASK", "", "", "ENABLED"]]}
    )
    assert TAB5_COUNTRY_OVERRIDES_TITLE in tabs
    assert "Tab5_国家豁免配置表" in pm._alias_candidates_for_tab(TAB5_COUNTRY_OVERRIDES_TITLE)
    assert "Tab5_Portal_Links" not in pm._alias_candidates_for_tab(TAB5_COUNTRY_OVERRIDES_TITLE)

    # (d) init_sop_sheet: payload/snapshot carry Tab5 (6 columns, PAUSED samples) and
    #     `--overwrite --preserve-config-tabs` only rewrites rule/pointer tabs.
    mod = _load_init_sop_sheet()
    payload = mod.build_master_sheet_payload()
    t5 = next(t for t in payload["tabs"] if t["title"] == TAB5_COUNTRY_OVERRIDES_TITLE)
    assert t5["values"][0] == list(COUNTRY_OVERRIDE_HEADERS)
    assert all(r[5] == "PAUSED" for r in t5["values"][1:])
    snap = mod.load_snapshot(mod.DEFAULT_SNAPSHOT)
    assert any(t["title"] == TAB5_COUNTRY_OVERRIDES_TITLE for t in snap)
    assert json.loads(mod.DEFAULT_SNAPSHOT.read_text(encoding="utf-8"))["tabs"][-1]["title"] == TAB5_COUNTRY_OVERRIDES_TITLE
    assert mod.allowed_column_widths(TAB5_COUNTRY_OVERRIDES_TITLE) == (6, 7)
    assert mod.allowed_column_widths(pm.TAB2_SCHEDULED_TITLE) == (9, 10)
    assert mod.allowed_column_widths(pm.TAB0_TITLE) is None
    assert mod.allowed_column_widths(pm.DEFAULT_PROMPT_TAB_TITLE) == (9, 10)

    live = _FakeSheets(_live_tabs_with_portal_links())
    live.tabs[TAB5_COUNTRY_OVERRIDES_TITLE] = [list(COUNTRY_OVERRIDE_HEADERS), ["SG", "singapor", "GLOVES", "", "", "ENABLED"]]
    live.tabs[pm.TAB2_SCHEDULED_TITLE].append(["SCHED-1", "live rule"])

    class _ValuesBatch:
        def __init__(self, outer: _FakeSheets) -> None:
            self.outer = outer
            self.written: List[str] = []

    vb = _ValuesBatch(live)
    orig_values = live.values

    class _ValuesProxy:
        def __getattr__(self, name: str):
            return getattr(orig_values(), name)

        def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]):
            def _do():
                for d in body["data"]:
                    vb.written.append(d["range"].split("!")[0].strip("'"))
                return {}

            return _Req(_do)

    live.values = lambda: _ValuesProxy()  # type: ignore[method-assign]
    written = mod.write_tabs(live, "1LiveSheet", snap, True, preserve_config_tabs=True)
    written_titles = {t["title"] for t in written}
    assert pm.TAB0_TITLE in written_titles and pm.DEFAULT_PROMPT_TAB_TITLE in written_titles
    assert not written_titles & {
        pm.TAB2_SCHEDULED_TITLE,
        pm.TAB3_EVAL_TITLE,
        pm.TAB4_SPOT_CHECK_TITLE,
        TAB5_COUNTRY_OVERRIDES_TITLE,
    }
    assert not set(live.clears) & {pm.TAB2_SCHEDULED_TITLE, TAB5_COUNTRY_OVERRIDES_TITLE, "Tab5_Portal_Links"}
    assert TAB5_COUNTRY_OVERRIDES_TITLE not in vb.written
    assert live.tabs[TAB5_COUNTRY_OVERRIDES_TITLE][1][5] == "ENABLED"
    assert live.tabs[pm.TAB2_SCHEDULED_TITLE][1][0] == "SCHED-1"
    only = mod.select_tabs_to_write(snap, only_tabs=[pm.DEFAULT_PROMPT_TAB_TITLE])
    assert [t["title"] for t in only] == [pm.DEFAULT_PROMPT_TAB_TITLE]
    with pytest.raises(ValueError):
        mod.select_tabs_to_write(snap, only_tabs=["Nope_Tab"])


def test_load_country_overrides_serves_lkg_snapshot_on_transient_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(pm, "_monotonic", lambda: clock[0])

    async def _no_sleep(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(pm.asyncio, "sleep", _no_sleep)

    class _Client:
        fail = False

        async def read_country_overrides(self, sheet_id: str):
            if self.fail:
                raise _HttpErr(503)
            return [_profile("SG", "singapor")]

    client = _Client()
    mgr = pm.PromptManager(sheet_client=client, known_valid_models={"gemini-3.8-flash"})  # type: ignore[arg-type]
    assert [p.country_code for p in asyncio.run(mgr.load_country_overrides("1Sheet"))] == ["SG"]
    client.fail = True
    clock[0] = 2200.0
    assert [p.country_code for p in asyncio.run(mgr.load_country_overrides("1Sheet"))] == ["SG"]
    clock[0] = 2900.0
    assert asyncio.run(mgr.load_country_overrides("1Sheet")) == []


# ───────────────────── 5. Four-way matrix + zero-tolerance veto ─────────────────────


def _f(rule: str, sub: str = "", *, status: Status = Status.VIOLATION, sev: Severity = Severity.RED_LINE, ev: str = "x") -> Finding:
    disp = Disposition.CONFIRMED if status == Status.VIOLATION else Disposition.COMPLIANT
    return Finding(rule_id=rule, sub_item=sub, status=status, disposition=disp, severity=sev, evidence=ev)


def test_four_way_matrix_and_zero_tolerance_veto_never_downgrades_a2_or_compound_hazards_or_compliant_rows() -> None:
    bare_ice = _f("C1", "RTE_BAREHAND", ev="Staff grabbed ice cubes bare-handed")
    mask = _f("C4", "MASK", ev="mask pulled below chin")
    glove = _f("A4", "GLOVE_WEAR", sev=Severity.NORMAL, ev="no gloves while shaking tea")
    a2 = _f("A2", "RTE_BAREHAND", ev="touched floor then grabbed ice without handwashing")
    mop = _f("C1", "RTE_BAREHAND", ev="Staff washed floor mop inside the tea-prep sink by hand")
    cup = _f("C1", "RTE_BAREHAND", ev="fingers touching interior wall of customer cup")
    scoop = _f("B5", "RTE_BAREHAND", ev="ice scoop left inside the ice bin")
    b5_bare = _f("B5", "RTE_BAREHAND", ev="grabbed ice directly with bare hands from ice bin")
    compliant = _f("C1", "RTE_BAREHAND", status=Status.COMPLIANT, sev=Severity.NONE, ev="used tongs")
    untagged_mask = _f("C4", "", ev="Staff not wearing face mask")
    other = _f("C4", "OTHER", ev="Cashier using phone at POS while serving")
    findings = [bare_ice, mask, glove, a2, mop, cup, scoop, b5_bare, compliant, untagged_mask, other]

    matrix = {
        "NONE": apply_country_override_to_findings(findings, None),
        "MASK": apply_country_override_to_findings(findings, _profile("MY", "my", exempt="MASK")),
        "GLOVES": apply_country_override_to_findings(findings, _profile("SG", "sg", exempt="GLOVES")),
        "BOTH": apply_country_override_to_findings(findings, _profile("SG", "sg", exempt="MASK, GLOVES")),
    }
    assert matrix["NONE"] == findings

    def by_ev(out: List[Finding]) -> Dict[str, Finding]:
        return {f.evidence.split(" [Country Override")[0]: f for f in out}

    m = by_ev(matrix["MASK"])
    assert "mask pulled below chin" not in m
    assert m["Staff grabbed ice cubes bare-handed"].severity == Severity.RED_LINE  # no GLOVES -> no downgrade
    assert "no gloves while shaking tea" in m

    for key in ("GLOVES", "BOTH"):
        g = by_ev(matrix[key])
        assert "no gloves while shaking tea" not in g
        ice = g["Staff grabbed ice cubes bare-handed"]
        assert (ice.rule_id, ice.severity) == ("C1", Severity.NORMAL)
        assert ice.evidence.endswith("[Country Override SG: Bare-hand RTE ingredient contact graded NORMAL]")
        b5 = g["grabbed ice directly with bare hands from ice bin"]
        assert (b5.rule_id, b5.severity) == ("C1", Severity.NORMAL)
        # Never downgraded: A2 red line, vetoed compound hazards, compliant rows, untagged/OTHER rows.
        assert (g["touched floor then grabbed ice without handwashing"].rule_id, g["touched floor then grabbed ice without handwashing"].severity) == ("A2", Severity.RED_LINE)
        for ev in ("Staff washed floor mop inside the tea-prep sink by hand", "fingers touching interior wall of customer cup", "ice scoop left inside the ice bin"):
            assert g[ev].severity == Severity.RED_LINE and "[Country Override" not in g[ev].evidence
        assert g["used tongs"].severity == Severity.NONE and g["used tongs"].status == Status.COMPLIANT
        assert g["Cashier using phone at POS while serving"].severity == Severity.RED_LINE
        assert g["Staff not wearing face mask"].severity == Severity.RED_LINE
    assert "mask pulled below chin" in by_ev(matrix["GLOVES"]) and "mask pulled below chin" not in by_ev(matrix["BOTH"])
    hinted = by_ev(matrix["BOTH"])["Staff not wearing face mask"]
    assert hinted.country_review_hint and hinted.severity == Severity.RED_LINE

    # Disabled rules drop every status; the veto pattern covers the zero-tolerance list.
    disabled = apply_country_override_to_findings(findings, _profile("SG", "sg", exempt="", disabled="C4, C1"))
    assert {f.rule_id for f in disabled} == {"A4", "A2", "B5"}
    for text in ("washed mop in sink", "squeegee", "grease trap", "拖把", "touched interior wall of the cup",
                 "tool dropped on the floor reused", "scoop left in the ice bin", "yellow spray bottle", "chemical",
                 "stepped onto the counter"):
        assert _NON_EXEMPT_REDLINE_VETO_RE.search(text), text
    assert not _NON_EXEMPT_REDLINE_VETO_RE.search("grabbed sliced mango bare-handed")


# ───────────────────── Round-1 referee regressions (M4-M-01 / M-02 / M-03) ─────────────────────


def test_folder_ancestry_cache_never_poisons_on_transient_errors_but_caches_403_boundary() -> None:
    items = {
        "leaf": _folder("leaf", "store1", "country"),
        "country": _folder("country", "singapor", "top"),
        "top": _folder("top", "APAC", None),
    }
    drive = _FakeDrive(items, [], forbidden=set())
    flaky = {"country": 1}
    orig_get = drive.get

    def _get(*, fileId: str, **kw: Any):
        if flaky.get(fileId, 0) > 0:
            flaky[fileId] -= 1

            def _boom():
                drive.get_calls[fileId] = drive.get_calls.get(fileId, 0) + 1
                raise _HttpErr(503)

            return _Req(_boom)
        return orig_get(fileId=fileId, **kw)

    drive.get = _get  # type: ignore[method-assign]
    gw = gcp.GoogleWorkspaceGateway()
    gw._drive_service = lambda *a, **kw: drive  # type: ignore[method-assign]
    names, boundary = asyncio.run(gw.resolve_folder_ancestry("leaf"))
    assert names == ["store1"] and boundary is True  # transient 503 -> boundary for THIS walk only
    assert ("", "country") not in gcp._FOLDER_ANCESTRY_CACHE
    names, boundary = asyncio.run(gw.resolve_folder_ancestry("leaf"))
    assert names == ["store1", "singapor", "APAC"] and boundary is False  # sibling/retry recovers

    gcp._FOLDER_ANCESTRY_CACHE.clear()
    drive403 = _FakeDrive(items, [], forbidden={"country"})
    gw403 = gcp.GoogleWorkspaceGateway()
    gw403._drive_service = lambda *a, **kw: drive403  # type: ignore[method-assign]
    assert asyncio.run(gw403.resolve_folder_ancestry("leaf")) == (["store1"], True)
    assert gcp._FOLDER_ANCESTRY_CACHE[("", "country")][1] is None  # deterministic 403 boundary cached
    asyncio.run(gw403.resolve_folder_ancestry("leaf"))
    assert drive403.get_calls["country"] == 1
    # Identity-scoped cache: another impersonated identity re-checks the parent.
    gw_other = gcp.GoogleWorkspaceGateway(impersonate_user="other@chagee.com")
    gw_other._drive_service = lambda *a, **kw: drive403  # type: ignore[method-assign]
    asyncio.run(gw_other.resolve_folder_ancestry("leaf"))
    assert drive403.get_calls["country"] == 2
    rate = _HttpErr(403)
    rate.content = b'{"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}'  # type: ignore[attr-defined]
    assert gcp._is_deterministic_folder_boundary(rate) is False
    assert gcp._is_deterministic_folder_boundary(_HttpErr(404)) is True
    assert gcp._is_deterministic_folder_boundary(TimeoutError()) is False


def test_init_sop_only_tabs_scopes_renames_obsolete_cleanup_and_validations() -> None:
    mod = _load_init_sop_sheet()
    snap = mod.load_snapshot(mod.DEFAULT_SNAPSHOT)
    live_tab0 = [
        ["Config_Key", "Active_Value", "Description", "Candidates"],
        ["Active_Prompt_Version", pm.DEFAULT_PROMPT_TAB_TITLE, "", ""],
        ["Active_Model_Version", "gemini-9.9-flash-custom", "", "gemini-9.9-flash-custom"],
    ]
    live = _FakeSheets(
        {
            pm.TAB0_TITLE: live_tab0,
            pm.DEFAULT_PROMPT_TAB_TITLE: pm.rules_to_sheet_rows(list(pm.DEFAULT_CHAGEE_V25_RULES)),
            "Tab2_定时巡检配置表": [list(pm.SCHEDULED_RULE_HEADERS), ["SCHED-ZH", "legacy zh tab"]],
            "Prompt_v2.6_r01": [list(pm.SHEET_RULE_HEADER)],
        }
    )
    renamed: List[str] = []
    deleted: List[int] = []
    orig_batch = live.batchUpdate

    def _batch(*, spreadsheetId: str, body: Dict[str, Any]):
        for req in body.get("requests", []) or []:
            if "updateSheetProperties" in req:
                renamed.append(req["updateSheetProperties"]["properties"]["title"])
            if "deleteSheet" in req:
                deleted.append(req["deleteSheet"]["sheetId"])
        return orig_batch(spreadsheetId=spreadsheetId, body=body)

    live.batchUpdate = _batch  # type: ignore[method-assign]
    orig_values = live.values

    class _ValuesProxy:
        def __getattr__(self, name: str):
            return getattr(orig_values(), name)

        def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]):
            return _Req(lambda: {})

    live.values = lambda: _ValuesProxy()  # type: ignore[method-assign]
    write_set = mod.select_tabs_to_write(snap, only_tabs=[pm.DEFAULT_PROMPT_TAB_TITLE])
    written = mod.write_tabs(live, "1LiveSheet", write_set, True, preserve_config_tabs=True, scoped_only_tabs=True)
    assert [t["title"] for t in written] == [pm.DEFAULT_PROMPT_TAB_TITLE]
    assert renamed == []  # the preserved Chinese Tab2 is never renamed
    assert deleted == []  # obsolete prompt cleanup skipped under --only-tabs
    assert "Tab2_定时巡检配置表" in live.tabs and live.tabs["Tab2_定时巡检配置表"][1][0] == "SCHED-ZH"
    # Validations reuse the LIVE Tab0 candidates (custom model kept in the Tab0 B3:B4 dropdown).
    val_bodies = [b for b in live.batch_bodies if any("setDataValidation" in r for r in b["requests"])]
    assert val_bodies
    tab0_rule = next(
        r["setDataValidation"]["rule"]
        for r in val_bodies[-1]["requests"]
        if "setDataValidation" in r
        and r["setDataValidation"]["range"]["sheetId"] == 1
        and r["setDataValidation"]["range"]["startRowIndex"] == 2
    )
    assert "gemini-9.9-flash-custom" in [v["userEnteredValue"] for v in tab0_rule["condition"]["values"]]


def test_country_review_hint_is_item_scoped_and_round_trips_through_tab1_col_h() -> None:
    from cctv_audit import portal

    bare = _f("C1", "", ev="Staff grabbed lemon bare-handed")
    masky = _f("C4", "", ev="Staff mask below nose")
    mask_only = apply_country_override_to_findings([bare, masky], _profile("MY", "my", exempt="MASK"))
    assert mask_only[0].country_review_hint == ""  # no glove exemption -> no bare-hand hint
    assert "MASK" in mask_only[1].country_review_hint
    glove_only = apply_country_override_to_findings([bare, masky], _profile("SG", "sg", exempt="GLOVES"))
    assert "GLOVES" in glove_only[0].country_review_hint and glove_only[1].country_review_hint == ""
    assert all(f.severity == Severity.RED_LINE for f in mask_only + glove_only)

    hinted = mask_only[1]
    desc = portal.build_tab1_col_h_description(hinted)
    assert "🌏 Country review:" in desc and desc.index("🌏 Country review:") < desc.index("📍")
    clean, fields = portal.split_tab1_col_h_description(desc)
    assert clean == "Staff mask below nose"
    assert fields["country_review_hint"] == hinted.country_review_hint
    assert fields["anchor_text"].startswith("📍")
    # Byte-identical to the M3 format when no hint is set.
    plain = portal.build_tab1_col_h_description(masky)
    assert "🌏" not in plain and portal.split_tab1_col_h_description(plain)[1]["country_review_hint"] == ""
    assert "f.country_review_hint" in portal._SUPERVISOR_PORTAL_HTML_TEMPLATE
