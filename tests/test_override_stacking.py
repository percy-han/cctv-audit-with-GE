"""Tab5: country rows and front-bar rows add up (`resolve_overrides`), and the v2.1 upgrade of a live Sheet."""

from __future__ import annotations

import asyncio
import re

import pytest

from cctv_audit import prompt_manager as pm
from cctv_audit.agentic_auditor import Disposition, Finding, Severity, apply_country_override_to_findings
from cctv_audit.prompt_manager import (
    COUNTRY_OVERRIDE_HEADERS,
    DEFAULT_CHAGEE_V25_RULES,
    PromptModelConfig,
    apply_country_override_to_prompt_config,
    parse_country_overrides_with_diagnostics,
    render_v25_system_instruction,
    resolve_country_override,
    resolve_overrides,
)

H = list(COUNTRY_OVERRIDE_HEADERS)
MY = ["MY", "malaysia, 马来西亚", "GLOVES", "", "MY note", "ENABLED", ""]
SG = ["SG", "singapore", "MASK, GLOVES", "", "", "ENABLED", ""]
ALL_FRONT = ["ALL", "", "MASK", "", "", "ENABLED", "FrontBar, 前台"]
MY_FRONT = ["MY", "", "", "A3", "", "ENABLED", "FrontBar"]


def _rows(*rows):
    profiles, warnings = parse_country_overrides_with_diagnostics([H, *rows])
    return profiles, warnings


def _hit(path, *rows):
    return resolve_overrides(path, _rows(*rows)[0])


def _cfg() -> PromptModelConfig:
    rules = list(DEFAULT_CHAGEE_V25_RULES)
    return PromptModelConfig(
        active_prompt_version="P", rules=rules, system_instruction=render_v25_system_instruction("P", rules)
    )


@pytest.mark.parametrize(
    "path, rows, label, exempt, disabled",
    [
        (["KL01", "Malaysia"], [MY, ALL_FRONT], "MY", {"GLOVES"}, set()),
        (["KL01_FrontBar", "Malaysia"], [MY, ALL_FRONT], "MY+FRONTBAR", {"GLOVES", "MASK"}, set()),
        (["KL01_FrontBar", "Malaysia"], [MY, ALL_FRONT, MY_FRONT], "MY+FRONTBAR", {"GLOVES", "MASK"}, {"A3"}),
        (["SG01-FrontBar", "Singapore"], [SG, MY_FRONT, ALL_FRONT], "SG+FRONTBAR", {"GLOVES", "MASK"}, set()),
        (["SG01-FrontBar", "Singapore"], [MY, MY_FRONT], None, None, None),
        (["BKK FrontBar", "Thailand"], [MY, ALL_FRONT], "FRONTBAR", {"MASK"}, set()),
        (["BKK Kitchen", "Thailand"], [MY, ALL_FRONT], None, None, None),
        (["cam2", "Front Bar", "KL01", "Malaysia"], [MY, ALL_FRONT], "MY+FRONTBAR", {"GLOVES", "MASK"}, set()),
        (["吉隆坡1店前台", "马来西亚"], [MY, ALL_FRONT], "MY+FRONTBAR", {"GLOVES", "MASK"}, set()),
    ],
)
def test_country_and_front_bar_add_up(path, rows, label, exempt, disabled) -> None:
    profile, _matched, note = _hit(path, *rows)
    assert note == ""
    if label is None:
        assert profile is None
        return
    assert (profile.country_code, profile.exempt_items, profile.disabled_rule_ids) == (label, exempt, disabled)
    assert profile.zone_scoped is ("FRONTBAR" in label)


def test_paused_rows_never_apply_and_country_row_is_returned_untouched() -> None:
    paused = ALL_FRONT[:5] + ["PAUSED"] + ALL_FRONT[6:]
    profiles, _ = _rows(MY, paused)
    profile, matched, _ = resolve_overrides(["KL01_FrontBar", "Malaysia"], profiles)
    assert (profile, matched) == resolve_country_override(["KL01_FrontBar", "Malaysia"], profiles)
    assert profile is profiles[0]


def test_front_bar_row_works_while_the_country_row_is_paused() -> None:
    paused_my = MY[:5] + ["PAUSED", ""]
    profile, _m, _n = _hit(["KL01 FrontBar", "Malaysia"], paused_my, MY_FRONT)
    assert profile.country_code == "MY+FRONTBAR" and profile.exempt_items == set() and profile.disabled_rule_ids == {"A3"}


def test_a_row_never_applies_outside_its_own_folders() -> None:
    base = ["MY", "malaysia", "MASK", "", "", "ENABLED", ""]
    pilot = ["MY", "kl_pilot", "GLOVES", "", "", "ENABLED", "FrontBar"]
    label = lambda path, *rows: (lambda p: p and (p.country_code, set(p.exempt_items)))(_hit(path, *rows)[0])  # noqa: E731
    assert label(["Penang01_FrontBar", "Malaysia"], base, pilot) == ("MY", {"MASK"})
    assert label(["FrontBar", "KL_Pilot", "Malaysia"], base, pilot) == ("MY+FRONTBAR", {"MASK", "GLOVES"})
    assert label(["FrontBar", "KL_Pilot", "Stores"], base, pilot) == ("MY+FRONTBAR", {"GLOVES"})
    all_sg = ["ALL", "singapore", "MASK", "", "", "ENABLED", "FrontBar"]
    assert label(["KL01_FrontBar", "Malaysia"], all_sg) is None
    assert label(["SG01_FrontBar", "Singapore"], all_sg) == ("FRONTBAR", {"MASK"})


@pytest.mark.parametrize("folder, hit", [("吉隆坡1店前台", True), ("前台", True), ("前台-1", True), ("前台后厨", False), ("后厨", False)])
def test_chinese_front_bar_name(folder, hit) -> None:
    assert pm._segment_matches_zone(folder, "前台") is hit


def test_two_countries_in_one_folder_name() -> None:
    path = ["Malaysia-Singapore FrontBar"]
    assert _hit(path, MY, SG) == (None, "", "CONFLICT_DEFAULT:MY,SG")
    profile, _m, note = _hit(path, MY, SG, ALL_FRONT)
    assert profile.exempt_items == {"MASK"} and profile.country_code == "FRONTBAR" and note.startswith("CONFLICT_DEFAULT")


@pytest.mark.parametrize(
    "folder, hit",
    [
        ("FrontBar", True), ("frontbar", True), ("FRONTBAR", True), ("front_bar", True), ("KL01FrontBar", True),
        ("KL01-Front Bar 2", True), ("FrontBarrier", False), ("Bar Front", False), ("Storefront Bar", False), ("", False),
    ],
)
def test_front_bar_spelling(folder, hit) -> None:
    assert pm._segment_matches_zone(folder, "Front Bar") is hit


def test_sheet_diagnostics() -> None:
    profiles, warnings = _rows(MY, MY_FRONT, MY_FRONT, MY, ["ALL", "", "MASK", "", "", "ENABLED", ""], ["*", "", "MASK", "", "", "ENABLED", "Bar"])
    assert [(p.country_code, p.zone_keywords) for p in profiles[:2]] == [("MY", ()), ("MY", ("FrontBar",))]
    assert profiles[1].folder_keywords == ("malaysia", "马来西亚")
    assert [p.country_code for p in profiles] == ["MY", "MY", "ALL"] and profiles[-1].zone_keywords == ("Bar",)
    assert sum("duplicate" in w for w in warnings) == 2 and any("needs Zone_Keywords" in w for w in warnings)


def test_old_sheet_with_notes_in_column_g_is_read_as_before() -> None:
    rows = [H[:6] + ["备注"], MY[:6] + ["FrontBar only?"]]
    profiles, warnings = parse_country_overrides_with_diagnostics(rows)
    assert profiles[0].zone_keywords == () and warnings == []
    assert resolve_overrides(["KL01", "Malaysia"], profiles)[0] is profiles[0]


def test_prompt_of_a_front_bar_folder() -> None:
    base = _cfg()
    profile, matched, _ = _hit(["KL01 FrontBar", "Malaysia"], MY, ALL_FRONT, MY_FRONT)
    cfg = apply_country_override_to_prompt_config(base, profile, matched_folder=matched)
    ids = [r.rule_id for r in cfg.rules]
    assert "A3" not in ids and "A4" not in ids
    assert "A2" in ids, "exempting the five-step wash must not stop the unwashed-hands check"
    assert "this store folder" in cfg.system_instruction and "MY note" in cfg.system_instruction
    assert cfg.active_prompt_version == "P+MY+FRONTBAR" and cfg.country_exempt_items == ["GLOVES", "MASK"]
    country_only = apply_country_override_to_prompt_config(base, _hit(["KL01", "Malaysia"], MY, ALL_FRONT)[0], matched_folder="Malaysia")
    assert "this store folder" not in country_only.system_instruction


def test_findings_of_a_front_bar_folder() -> None:
    profile, matched, _ = _hit(["KL01 FrontBar", "Malaysia"], MY[:5] + ["PAUSED", ""], ALL_FRONT, MY_FRONT)
    cfg = apply_country_override_to_prompt_config(_cfg(), profile, matched_folder=matched)
    f = lambda rid, sub="", ev="x": Finding(  # noqa: E731
        rule_id=rid, sub_item=sub, evidence=ev, disposition=Disposition.CONFIRMED, severity=Severity.RED_LINE
    ).sanitise()
    rows = [f("C4", "MASK"), f("A3"), f("A2"), f("A4", "GLOVE_WEAR"), f("C4", ev="phone")]
    assert [x.rule_id for x in apply_country_override_to_findings(rows, cfg)] == ["A2", "A4", "C4"]


# ───────────────────────── upgrade of a live Master Sheet ─────────────────────────


class _Req:
    def __init__(self, fn):
        self.execute = lambda num_retries=0: fn()


class _GridSheet:
    """Cell-accurate fake of the three Sheets calls the upgrade uses."""

    def __init__(self, tabs, columns=None):
        self.tabs = {t: [list(r) for r in rows] for t, rows in tabs.items()}
        self.columns = columns or {}
        self.writes: list[str] = []

    def spreadsheets(self):
        return self

    values = spreadsheets

    def meta(self):
        return {
            "sheets": [
                {"properties": {"title": t, "sheetId": i, "gridProperties": {"columnCount": self.columns.get(t, 26)}}}
                for i, t in enumerate(self.tabs)
            ]
        }

    @staticmethod
    def _cell(ref):
        col, row = re.fullmatch(r"([A-Z])(\d+)", ref).groups()
        return ord(col) - 65, int(row) - 1

    def get(self, *, spreadsheetId, range):
        tab, ref = range.replace("'", "").split("!")
        (c0, r0), (c1, r1) = map(self._cell, ref.split(":"))
        rows = [r[c0 : c1 + 1] for r in self.tabs[tab][r0 : r1 + 1]]
        return _Req(lambda: {"values": rows})

    def update(self, *, spreadsheetId, range, valueInputOption, body):
        tab, ref = range.replace("'", "").split("!")

        def _do():
            c0, r0 = self._cell(ref)
            grid = self.tabs[tab]
            for i, new in enumerate(body["values"]):
                while len(grid) <= r0 + i:
                    grid.append([])
                row = grid[r0 + i]
                row += [""] * (c0 + len(new) - len(row))
                for j, cell in enumerate(new):
                    assert row[c0 + j] == "", "the upgrade must never overwrite a customer cell"
                    row[c0 + j] = cell
            self.writes.append(range)

        return _Req(_do)

    def batchUpdate(self, *, spreadsheetId, body):
        def _do():
            for r in body["requests"]:
                tab = list(self.tabs)[r["appendDimension"]["sheetId"]]
                self.columns[tab] = self.columns.get(tab, 26) + r["appendDimension"]["length"]

        return _Req(_do)


TAB0_OLD = [["Config_Key", "Active_Value"], ["Active_Prompt_Version", "Prompt_X"], ["Active_Model_Version", "gemini-3.8-flash"], [], ["Note", "mine"]]


def _upgrade(sheet):
    client = pm.GoogleSheetsConfigClient()
    client._add_missing_v21_config_sync(sheet, "S", sheet.meta())


def test_upgrade_adds_only_what_is_missing_and_is_repeatable() -> None:
    sheet = _GridSheet({"Tab0_Version_Control": TAB0_OLD, "Tab5_Country_Overrides": [H[:6], MY[:6]]}, {"Tab5_Country_Overrides": 6})
    _upgrade(sheet)
    tab0 = sheet.tabs["Tab0_Version_Control"]
    assert tab0[:5] == TAB0_OLD and [r[0] for r in tab0[5:]] == [r[0] for r in pm.TAB0_V21_ROWS]
    assert sheet.tabs["Tab5_Country_Overrides"] == [H, MY[:6]] and sheet.columns["Tab5_Country_Overrides"] == 7
    writes = list(sheet.writes)
    _upgrade(sheet)
    assert sheet.writes == writes
    switches = pm.parse_runtime_switches({r[0]: r[1] for r in tab0[5:]})
    assert switches == pm.RuntimeSwitches(system_prompt_version="bundled"), "new rows must leave every feature off"
    assert pm.collect_model_candidates_from_tab0(tab0[5:]) == []


def test_upgrade_keeps_customer_values_and_notes() -> None:
    tab0 = TAB0_OLD[:3] + [["Second_Check_Model", "gemini-4-argon"]]
    notes = [H[:6] + ["备注"], MY[:6] + ["ask Lim"]]
    loose = [H[:6], MY[:6] + ["ask Lim"]]
    for tab5 in (notes, loose):
        sheet = _GridSheet({"Tab0_Version_Control": tab0, "Tab5_国家豁免配置表": tab5, "Tab5_Portal_Links": [["Country_Code"] * 6]})
        _upgrade(sheet)
        assert sheet.tabs["Tab5_国家豁免配置表"] == tab5 and sheet.tabs["Tab5_Portal_Links"] == [["Country_Code"] * 6]
        rows = sheet.tabs["Tab0_Version_Control"]
        assert rows[3] == ["Second_Check_Model", "gemini-4-argon"] and len(rows) == 7


def test_seed_workbook_samples_are_paused() -> None:
    profiles, warnings = parse_country_overrides_with_diagnostics([H, *pm.DEFAULT_TAB5_SAMPLE_ROWS])
    assert warnings == [] and not any(p.enabled for p in profiles)


def test_live_loading_path(monkeypatch) -> None:
    client = pm.GoogleSheetsConfigClient()

    async def _read(_sheet, a1):
        assert a1.endswith("!A1:G200")
        return [H, MY, ALL_FRONT]

    monkeypatch.setattr(client, "_read_range", _read)
    profiles = asyncio.run(client.read_country_overrides("S"))
    assert resolve_overrides(["KL FrontBar", "Malaysia"], profiles)[0].country_code == "MY+FRONTBAR"
