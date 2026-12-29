"""Lossless v1 (Oct-29 v1.3) -> v2 Master SOP Sheet upgrade.

1. Runtime: an un-migrated `Trigger_Hour_UTC` Tab2 keeps firing at the same instant (hours read as UTC).
2. `scripts/init_sop_sheet.py --overwrite --preserve-config-tabs` on a simulated v1 Sheet refreshes the
   v2 rules, keeps every operator config row, migrates Tab2 UTC -> SGT in place, adds the new Col J
   headers, keeps `Prompt_v1.1_Standard` drafts and creates `Tab5_Country_Overrides`.

Hermetic: the Sheets API is an in-memory, cell-addressed fake; no network, no credentials.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cctv_audit import prompt_manager as pm

ROOT = Path(__file__).resolve().parent.parent

V1_SCHED_HEADER = list(pm.LEGACY_UTC_SCHEDULED_RULE_HEADERS)  # 9 cols, Trigger_Hour_UTC
V1_RULE_HEADER = list(pm.SHEET_RULE_HEADER[:9])  # 9 cols, no merge_window_sec
STORE_URL = "https://drive.google.com/drive/folders/1ExampleStoreRootFolderReplaceMe00"


def _load_init_sop_sheet():
    spec = importlib.util.spec_from_file_location("init_sop_sheet_v1v2", ROOT / "scripts" / "init_sop_sheet.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ───────────────────────────── 1. Runtime timezone preservation ─────────────────────────────


def test_unmigrated_trigger_hour_utc_header_is_read_as_utc_and_sgt_header_as_singapore() -> None:
    row = ["SCHED-1", "Store A", STORE_URL, "18", "00", "1", "ops@example.com", "ENABLED", ""]
    rules, errors = pm.parse_scheduled_rules_with_diagnostics([V1_SCHED_HEADER, row])
    assert not errors and rules[0].timezone == "UTC" and rules[0].trigger_time == "18:00"
    # Header case / whitespace does not matter.
    hdr = list(V1_SCHED_HEADER)
    hdr[3] = "  trigger_hour_utc "
    rules, _ = pm.parse_scheduled_rules_with_diagnostics([hdr, row])
    assert rules[0].timezone == "UTC"
    # v2 SGT header (9- or 10-col) and a short / headerless row 1 keep Asia/Singapore.
    for header in (list(pm.SCHEDULED_RULE_HEADERS), list(pm.SCHEDULED_RULE_HEADERS[:9]), ["Rule_ID"]):
        rules, errors = pm.parse_scheduled_rules_with_diagnostics([header, row])
        assert not errors and rules[0].timezone == pm.DEFAULT_SCHEDULE_TIMEZONE == "Asia/Singapore"
    # Same wall-clock instant before and after the in-place migration: 18:00 UTC == 02:00 SGT.
    _, migrated = pm.migrate_tab2_rows_to_utc_schema([V1_SCHED_HEADER, row])
    after, _ = pm.parse_scheduled_rules_with_diagnostics(migrated)
    assert (after[0].trigger_time, after[0].timezone) == ("02:00", "Asia/Singapore")


# ───────────────────────────── 2. Cell-addressed fake Sheets API ─────────────────────────────


_A1_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _split(a1: str) -> tuple[str, Optional[str]]:
    if "!" in a1:
        tab, rng = a1.rsplit("!", 1)
    else:
        tab, rng = a1, None
    if tab.startswith("'") and tab.endswith("'"):
        tab = tab[1:-1].replace("''", "'")
    return tab, rng


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, num_retries: int = 0, **_kw: Any):
        return self._fn()


class FakeSheet:
    """Spreadsheet keyed by tab title -> 2-D list of raw cell values; honours A1 ranges on read/write."""

    def __init__(self, tabs: Dict[str, List[List[Any]]]) -> None:
        self.tabs: Dict[str, List[List[Any]]] = {k: [list(r) for r in v] for k, v in tabs.items()}
        self.ids: Dict[str, int] = {t: i + 1 for i, t in enumerate(self.tabs)}
        self.value_writes: List[tuple[str, str]] = []  # (range, valueInputOption)
        self.clears: List[str] = []
        self.batch_requests: List[Dict[str, Any]] = []

    # spreadsheets() / values() share one object
    def spreadsheets(self):
        return self

    def values(self):
        return self

    def _meta(self) -> Dict[str, Any]:
        return {"sheets": [{"properties": {"title": t, "sheetId": self.ids[t]}} for t in self.tabs]}

    def _window(self, tab: str, rng: Optional[str]) -> tuple[int, int, int, int]:
        if rng is None:
            return 0, 10_000, 0, 10_000
        start, _, end = rng.partition(":")
        m1 = _A1_RE.match(start)
        assert m1, rng
        r0, c0 = int(m1.group(2)) - 1, _col_idx(m1.group(1))
        if not end:
            return r0, r0 + 1, c0, c0 + 1
        m2 = _A1_RE.match(end)
        assert m2, rng
        return r0, int(m2.group(2)), c0, _col_idx(m2.group(1)) + 1

    def get(self, *, spreadsheetId: str, range: Optional[str] = None, fields: str = "", **_kw: Any):
        if range is None:
            return _Req(self._meta)
        tab, rng = _split(range)
        if tab not in self.tabs:
            raise RuntimeError(f"Unable to parse range: {range}")

        def _do():
            r0, r1, c0, c1 = self._window(tab, rng)
            out = [list(row[c0:c1]) for row in self.tabs[tab][r0:r1]]
            for row in out:  # Sheets drops trailing blanks per row and trailing empty rows
                while row and row[-1] in ("", None):
                    row.pop()
            while out and not out[-1]:
                out.pop()
            return {"values": out} if out else {}

        return _Req(_do)

    def _write(self, a1: str, values: List[List[Any]]) -> None:
        tab, rng = _split(a1)
        r0, _, c0, _ = self._window(tab, rng or "A1")
        grid = self.tabs[tab]
        for i, row in enumerate(values):
            while len(grid) <= r0 + i:
                grid.append([])
            target = grid[r0 + i]
            for j, val in enumerate(row):
                while len(target) <= c0 + j:
                    target.append("")
                target[c0 + j] = val

    def update(self, *, spreadsheetId: str, range: str, valueInputOption: str, body: Dict[str, Any], **_kw: Any):
        def _do():
            self.value_writes.append((range, valueInputOption))
            self._write(range, body["values"])
            return {}

        return _Req(_do)

    def clear(self, *, spreadsheetId: str, range: str, body: Dict[str, Any], **_kw: Any):
        def _do():
            tab, _ = _split(range)
            self.clears.append(tab)
            self.tabs[tab] = []
            return {}

        return _Req(_do)

    def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]):
        def _do():
            if "data" in body:  # values().batchUpdate
                for d in body["data"]:
                    self.value_writes.append((d["range"], body["valueInputOption"]))
                    self._write(d["range"], d["values"])
                return {}
            for req in body.get("requests", []):
                self.batch_requests.append(req)
                if "addSheet" in req:
                    title = req["addSheet"]["properties"]["title"]
                    self.tabs[title] = []
                    self.ids[title] = max(self.ids.values(), default=0) + 1
                elif "updateSheetProperties" in req:
                    props = req["updateSheetProperties"]["properties"]
                    old = next(t for t, i in self.ids.items() if i == props["sheetId"])
                    self.tabs = {(props["title"] if t == old else t): v for t, v in self.tabs.items()}
                    self.ids = {(props["title"] if t == old else t): i for t, i in self.ids.items()}
                elif "deleteSheet" in req:
                    old = next(t for t, i in self.ids.items() if i == req["deleteSheet"]["sheetId"])
                    self.tabs.pop(old)
                    self.ids.pop(old)
            return {}

        return _Req(_do)


# ───────────────────────────── 3. Simulated Oct-29 v1 Sheet ─────────────────────────────


V1_TAB2_ROW = ["SCHED-STORE-001", "Store 001 nightly", STORE_URL, "18", "00", "1", "ops@example.com", "ENABLED", "✅ 2026-10-28 ok"]
V1_TAB2_ROW_NUMERIC = ["SCHED-STORE-002", "Store 002 nightly", STORE_URL, 23, "30", "2", "ops@example.com", "PAUSED", ""]
V1_TAB2_ROW_BLANK_HOUR = ["SCHED-STORE-003", "Store 003 default hour", STORE_URL, "", "15", "1", "", "ENABLED", ""]
V1_TAB3_ROW = ["EVAL-CUSTOM-1", "Customer golden", "Prompt_v1.0_Standard", "gemini-3.8-flash",
               "https://drive.google.com/drive/folders/1ExampleGoldenVideosFolder000000",
               "https://docs.google.com/spreadsheets/d/1ExampleHumanLabelsSheet0000000/edit",
               "https://drive.google.com/drive/folders/1ExampleResultsFolder00000000000",
               "qa@example.com", "IDLE", "last report"]
V1_TAB4_ROW = ["X1", "Customer spot check", "Hygiene", "RED_LINE", "visual", "FALSE",
               "Check the custom thing", "Pass when ok", "Fail when not ok"]
V1_DRAFT_RULE = ["D1", "Customer draft rule", "Hygiene", "NORMAL", "visual", "FALSE",
                 "Draft instruction", "Draft pass", "Draft fail"]


def _v1_rules_tab() -> List[List[str]]:
    return [V1_RULE_HEADER] + [[f"V1-{i}", f"v1 rule {i}", "Cat", "NORMAL", "visual", "FALSE", "c", "p", "f"] for i in range(17)]


def _v1_sheet(*, chinese_titles: bool = False) -> FakeSheet:
    tab0 = "Tab0_版本总控与回滚开关" if chinese_titles else "Tab0_Version_Control"
    tab2 = "Tab2_定时巡检配置表" if chinese_titles else "Tab2_Scheduled_Jobs"
    tab4 = "Tab4_专项测试表" if chinese_titles else "Tab4_Spot_Check"
    return FakeSheet(
        {
            tab0: [
                ["Config_Key", "Active_Value", "Description", "Candidates"],
                ["Active_Prompt_Version", "Prompt_v1.0_Standard", "", "Prompt_v1.0_Standard | Prompt_v1.1_Standard"],
                ["Active_Model_Version", "gemini-3.8-flash", "", "gemini-3.8-flash"],
                ["Fallback_Model_Version", "gemini-3.8-flash", "", "gemini-3.8-flash"],
            ],
            "Prompt_v1.0_Standard": _v1_rules_tab(),
            "Prompt_v1.1_Standard": [V1_RULE_HEADER, V1_DRAFT_RULE],
            tab2: [V1_SCHED_HEADER, V1_TAB2_ROW, [], V1_TAB2_ROW_NUMERIC, V1_TAB2_ROW_BLANK_HOUR],
            "Tab3_Golden_Eval": [list(pm.EVAL_WORKBENCH_HEADERS), V1_TAB3_ROW],
            tab4: [V1_RULE_HEADER, V1_TAB4_ROW],
        }
    )


def _run_upgrade(mod, sheet: FakeSheet) -> list:
    snap = mod.load_snapshot(mod.DEFAULT_SNAPSHOT)
    written = mod.write_tabs(sheet, "1ExampleMasterSheetIdReplaceMe000", snap, True, preserve_config_tabs=True)
    mod.verify(sheet, "1ExampleMasterSheetIdReplaceMe000", written)
    return written


def test_oct29_v1_sheet_overwrite_preserve_config_tabs_is_lossless(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_init_sop_sheet()
    sheet = _v1_sheet()
    written = _run_upgrade(mod, sheet)
    out = capsys.readouterr().out
    written_titles = {t["title"] for t in written}

    # (a) Prompt_v1.0_Standard refreshed with all 24 v2 rules, 10 columns.
    v2_rows = sheet.tabs["Prompt_v1.0_Standard"]
    assert v2_rows[0] == list(pm.SHEET_RULE_HEADER) and len(v2_rows[0]) == 10
    assert len(v2_rows) - 1 == len(pm.DEFAULT_CHAGEE_V25_RULES) == 24
    assert v2_rows == pm.rules_to_sheet_rows(list(pm.DEFAULT_CHAGEE_V25_RULES))
    assert "Prompt_v1.0_Standard" in written_titles and "Tab0_Version_Control" in written_titles

    # (b) Prompt_v1.1_Standard customer draft preserved (never cleared, never rewritten).
    assert sheet.tabs["Prompt_v1.1_Standard"] == [V1_RULE_HEADER, V1_DRAFT_RULE]
    assert "Prompt_v1.1_Standard" not in written_titles and "Prompt_v1.1_Standard" not in sheet.clears
    assert "keeping 1 customer draft rule row(s) in Prompt_v1.1_Standard" in out

    # (c) Tab5_Country_Overrides created with the sample rows (PAUSED).
    tab5 = sheet.tabs[pm.TAB5_COUNTRY_OVERRIDES_TITLE]
    assert tab5[0] == list(pm.COUNTRY_OVERRIDE_HEADERS)
    assert {r[0]: r[5] for r in tab5[1:]} == {"SG": "PAUSED", "MY": "PAUSED", "ALL": "PAUSED"}
    assert f"created new tab(s): ['{pm.TAB5_COUNTRY_OVERRIDES_TITLE}']" in out
    assert "refreshed tab(s) from the snapshot: ['Tab0_Version_Control', 'Prompt_v1.0_Standard']" in out

    # (d) Tab2: rows preserved, 18 UTC -> 02 SGT, 23 UTC -> 07 SGT, blank (v1 default 02 UTC) -> 10 SGT.
    tab2 = sheet.tabs["Tab2_Scheduled_Jobs"]
    assert tab2[0] == list(pm.SCHEDULED_RULE_HEADERS)
    assert tab2[0][3:5] == ["Trigger_Hour_SGT", "Trigger_Minute_SGT"] and tab2[0][9] == "Max_Concurrent_Stores"
    assert tab2[1] == V1_TAB2_ROW[:3] + ["02"] + V1_TAB2_ROW[4:]
    assert not any(str(c) for c in tab2[2])  # blank spacer row stays blank and keeps its row number
    assert tab2[3] == V1_TAB2_ROW_NUMERIC[:3] + ["07"] + V1_TAB2_ROW_NUMERIC[4:]
    assert tab2[4] == V1_TAB2_ROW_BLANK_HOUR[:3] + ["10"] + V1_TAB2_ROW_BLANK_HOUR[4:]
    assert "Tab2_Scheduled_Jobs" not in sheet.clears
    tab2_writes = [w for w in sheet.value_writes if w[0].startswith("'Tab2_Scheduled_Jobs'")]
    assert sorted(r for r, _ in tab2_writes) == ["'Tab2_Scheduled_Jobs'!A1:J1", "'Tab2_Scheduled_Jobs'!D2:D5"]
    assert {opt for _, opt in tab2_writes} == {"RAW"}
    assert "Trigger_Hour_UTC -> Trigger_Hour_SGT (3 row(s) converted" in out
    # The upgraded tab parses to the same run instants the v1 container used.
    rules, errors = pm.parse_scheduled_rules_with_diagnostics([[str(c) for c in r] for r in tab2])
    assert not errors
    assert [(r.rule_id, r.trigger_time, r.timezone, r.max_concurrent_stores) for r in rules] == [
        ("SCHED-STORE-001", "02:00", "Asia/Singapore", 10),
        ("SCHED-STORE-002", "07:30", "Asia/Singapore", 10),
        ("SCHED-STORE-003", "10:15", "Asia/Singapore", 10),
    ]

    # Tab3 untouched; Tab4 row preserved and header gains J1 = merge_window_sec only.
    assert sheet.tabs["Tab3_Golden_Eval"] == [list(pm.EVAL_WORKBENCH_HEADERS), V1_TAB3_ROW]
    assert sheet.tabs["Tab4_Spot_Check"] == [V1_RULE_HEADER + ["merge_window_sec"], V1_TAB4_ROW]
    assert [w for w in sheet.value_writes if w[0].startswith("'Tab4_Spot_Check'")] == [("'Tab4_Spot_Check'!J1", "RAW")]
    assert not set(sheet.clears) & {"Tab3_Golden_Eval", "Tab4_Spot_Check", pm.TAB5_COUNTRY_OVERRIDES_TITLE}

    # (e) Validations cover the upgraded Tab2 (00..23 / 00,15,30,45), Prompt tabs, Tab3, Tab4 and new Tab5.
    validations = [r["setDataValidation"] for r in sheet.batch_requests if "setDataValidation" in r]
    covered = {v["range"]["sheetId"] for v in validations}
    for title in ("Tab0_Version_Control", "Prompt_v1.0_Standard", "Tab2_Scheduled_Jobs", "Tab3_Golden_Eval",
                  "Tab4_Spot_Check", pm.TAB5_COUNTRY_OVERRIDES_TITLE):
        assert sheet.ids[title] in covered, title

    def _options(sheet_id: int, col: int) -> list[str]:
        for v in validations:
            rng = v["range"]
            if rng["sheetId"] == sheet_id and rng.get("startColumnIndex") == col and v["rule"]["condition"]["type"] == "ONE_OF_LIST":
                return [o["userEnteredValue"] for o in v["rule"]["condition"]["values"]]
        return []

    assert _options(sheet.ids["Tab2_Scheduled_Jobs"], 3) == [f"{h:02d}" for h in range(24)]
    assert _options(sheet.ids["Tab2_Scheduled_Jobs"], 4) == ["00", "15", "30", "45"]

    # Idempotent: a second run changes no config cell and reports no further migration.
    before = {t: [list(r) for r in v] for t, v in sheet.tabs.items() if t != "Prompt_v1.0_Standard"}
    _run_upgrade(mod, sheet)
    out2 = capsys.readouterr().out
    assert "upgraded in place" not in out2
    for title in ("Tab2_Scheduled_Jobs", "Tab3_Golden_Eval", "Tab4_Spot_Check", "Prompt_v1.1_Standard",
                  pm.TAB5_COUNTRY_OVERRIDES_TITLE):
        assert sheet.tabs[title] == before[title], title


def test_chinese_v1_titles_are_upgraded_in_place_without_rename() -> None:
    mod = _load_init_sop_sheet()
    sheet = _v1_sheet(chinese_titles=True)
    _run_upgrade(mod, sheet)
    assert "Tab0_Version_Control" in sheet.tabs and "Tab0_版本总控与回滚开关" not in sheet.tabs  # pointer tab renamed
    tab2 = sheet.tabs["Tab2_定时巡检配置表"]  # preserved config tab keeps its Chinese title
    assert tab2[0][3] == "Trigger_Hour_SGT" and tab2[0][9] == "Max_Concurrent_Stores" and tab2[1][3] == "02"
    assert sheet.tabs["Tab4_专项测试表"][0][9] == "merge_window_sec"
    assert sheet.tabs["Tab4_专项测试表"][1] == V1_TAB4_ROW
    assert "Tab2_Scheduled_Jobs" not in sheet.tabs and "Tab4_Spot_Check" not in sheet.tabs


def test_existing_tab5_header_only_prompt_v11_and_sgt_tab2_are_left_alone() -> None:
    mod = _load_init_sop_sheet()
    sheet = _v1_sheet()
    custom_tab5 = [list(pm.COUNTRY_OVERRIDE_HEADERS), ["SG", "singapore", "GLOVES", "", "", "ENABLED"]]
    sheet.tabs[pm.TAB5_COUNTRY_OVERRIDES_TITLE] = [list(r) for r in custom_tab5]
    sheet.ids[pm.TAB5_COUNTRY_OVERRIDES_TITLE] = 99
    sheet.tabs["Prompt_v1.1_Standard"] = [V1_RULE_HEADER]  # header only: refreshed to the v2 header
    sgt_tab2 = [list(pm.SCHEDULED_RULE_HEADERS), ["SCHED-X", "x", STORE_URL, "02", "00", "1", "", "ENABLED", "", "5"]]
    sheet.tabs["Tab2_Scheduled_Jobs"] = [list(r) for r in sgt_tab2]
    _run_upgrade(mod, sheet)
    assert sheet.tabs[pm.TAB5_COUNTRY_OVERRIDES_TITLE] == custom_tab5
    assert sheet.tabs["Prompt_v1.1_Standard"] == [list(pm.SHEET_RULE_HEADER)]
    assert sheet.tabs["Tab2_Scheduled_Jobs"] == sgt_tab2
    assert not [w for w in sheet.value_writes if w[0].startswith("'Tab2_Scheduled_Jobs'")]


def test_upgrade_helpers_leave_non_hour_cells_and_empty_tabs_untouched() -> None:
    mod = _load_init_sop_sheet()
    assert mod._utc_hour_to_sgt("18") == "02" and mod._utc_hour_to_sgt(18.0) == "02" and mod._utc_hour_to_sgt("0") == "08"
    for bad in ("24", "-1", "18:00", "abc", 18.5, True, ""):
        assert mod._utc_hour_to_sgt(bad) is None, bad
    sheet = FakeSheet({"Tab2_Scheduled_Jobs": [V1_SCHED_HEADER, ["S", "n", STORE_URL, "18:30", "00", "1", "", "ENABLED", ""]]})
    notes = mod.upgrade_preserved_tab2(sheet, "1ExampleMasterSheetIdReplaceMe000", "Tab2_Scheduled_Jobs")
    assert sheet.tabs["Tab2_Scheduled_Jobs"][1][3] == "18:30"  # not a whole hour: left for the service to flag
    assert any("0 row(s) converted" in n for n in notes)
    empty = FakeSheet({"Tab4_Spot_Check": []})
    assert mod.upgrade_preserved_tab4(empty, "1ExampleMasterSheetIdReplaceMe000", "Tab4_Spot_Check") == []
    assert empty.value_writes == []


def test_live_tab0_choices_survive_the_upgrade(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_init_sop_sheet()
    sheet = _v1_sheet(chinese_titles=True)
    sheet.tabs["Tab0_版本总控与回滚开关"] = [
        ["Config_Key", "Active_Value", "Description", "Candidates"],
        ["Active_Prompt_Version", "Prompt_v1.1_Standard", "", "Prompt_v1.0_Standard | Prompt_v1.1_Standard"],
        ["Active_Model_Version", "gemini-9.9-flash-custom", "", "gemini-3.8-flash | gemini-9.9-flash-custom"],
        ["Fallback_Model_Version", "", "", ""],
        ["Candidate_Models_Discovered", "gemini-9.9-flash-custom", "auto", ""],
    ]
    _run_upgrade(mod, sheet)
    out = capsys.readouterr().out
    tab0 = {r[0]: r for r in sheet.tabs["Tab0_Version_Control"][1:]}
    assert tab0["Active_Prompt_Version"][1] == "Prompt_v1.1_Standard"
    assert tab0["Active_Model_Version"][1] == "gemini-9.9-flash-custom"
    assert "gemini-9.9-flash-custom" in tab0["Active_Model_Version"][3].split(" | ")
    assert tab0["Fallback_Model_Version"][1] == "gemini-3.8-flash"  # blank live value -> snapshot default
    assert tab0["Candidate_Models_Discovered"][1] == "gemini-9.9-flash-custom"  # live-only row kept
    assert "keeping live Tab0 choices" in out and "gemini-9.9-flash-custom" in out
    # The custom model stays selectable in the Tab0 model dropdown.
    rules = [r["setDataValidation"] for r in sheet.batch_requests if "setDataValidation" in r]
    tab0_model = next(v for v in rules if v["range"]["sheetId"] == sheet.ids["Tab0_Version_Control"] and v["range"]["startRowIndex"] == 2)
    assert "gemini-9.9-flash-custom" in [o["userEnteredValue"] for o in tab0_model["rule"]["condition"]["values"]]
    # An obsolete pointer is not kept (that tab is deleted by the upgrade).
    rows, kept = mod._merge_live_tab0(
        [["Config_Key", "Active_Value", "Description", "Candidates"], ["Active_Prompt_Version", "Prompt_v1.0_Standard", "", ""]],
        [["Config_Key"], ["Active_Prompt_Version", "Prompt_v2.6_r01"]],
    )
    assert rows[1][1] == "Prompt_v1.0_Standard" and kept == {}


def _tab0_dropdown(sheet: FakeSheet, row_index: int) -> list[str]:
    rules = [r["setDataValidation"] for r in sheet.batch_requests if "setDataValidation" in r]
    hit = [v for v in rules if v["range"]["sheetId"] == sheet.ids["Tab0_Version_Control"] and v["range"]["startRowIndex"] == row_index]
    return [o["userEnteredValue"] for o in hit[-1]["rule"]["condition"]["values"]]


@pytest.mark.parametrize(
    "tab0_title,legacy_prompt,live_candidates,obsolete",
    [
        # Legacy Chinese v1 Sheet.
        ("Tab0_版本总控与回滚开关", "Prompt_v2.5_V10全量17条标准版", "Prompt_v2.5_V10全量17条标准版", ()),
        # 8eda01b-style v1 Sheet.
        ("Tab0_Version_Control", "Prompt_v2.5_Standard", "Prompt_v2.5_Standard | Prompt_v2.6_r01 | Prompt_v2.6_r02",
         ("Prompt_v2.6_r01", "Prompt_v2.6_r02")),
    ],
)
def test_legacy_prompt_pointer_follows_the_rename_and_drops_obsolete_tabs(
    tab0_title: str, legacy_prompt: str, live_candidates: str, obsolete: tuple
) -> None:
    mod = _load_init_sop_sheet()
    tabs: Dict[str, List[List[Any]]] = {
        tab0_title: [
            ["Config_Key", "Active_Value", "Description", "Candidates"],
            ["Active_Prompt_Version", legacy_prompt, "", live_candidates],
            ["Active_Model_Version", "gemini-3.8-flash", "", "gemini-3.8-flash"],
            ["Fallback_Model_Version", "gemini-3.8-flash", "", "gemini-3.8-flash"],
        ],
        legacy_prompt: _v1_rules_tab(),
        "Tab2_Scheduled_Jobs": [V1_SCHED_HEADER, V1_TAB2_ROW],
    }
    for t in obsolete:
        tabs[t] = [V1_RULE_HEADER]
    sheet = FakeSheet(tabs)
    _run_upgrade(mod, sheet)

    assert legacy_prompt not in sheet.tabs and not any(t in sheet.tabs for t in obsolete)
    assert sheet.tabs["Prompt_v1.0_Standard"] == pm.rules_to_sheet_rows(list(pm.DEFAULT_CHAGEE_V25_RULES))
    tab0 = {r[0]: r for r in sheet.tabs["Tab0_Version_Control"][1:]}
    assert tab0["Active_Prompt_Version"][1] == "Prompt_v1.0_Standard"
    assert tab0["Active_Prompt_Version"][3] == "Prompt_v1.0_Standard | Prompt_v1.1_Standard"
    assert "Prompt_v1.0_Standard" in _tab0_dropdown(sheet, 1)
    assert set(_tab0_dropdown(sheet, 1)) <= {t for t in sheet.tabs if t.startswith("Prompt_")}


def test_prompt_tab_remap_keeps_a_legacy_tab_that_survives_and_maps_dangling_names() -> None:
    mod = _load_init_sop_sheet()
    # Both the legacy and the new tab exist: no rename, a pointer to the legacy tab stays valid.
    remap = mod.prompt_tab_remap({"Prompt_v2.5_Standard", "Prompt_v1.0_Standard"}, {"Prompt_v1.0_Standard"})
    assert "Prompt_v2.5_Standard" not in remap
    # Two legacy tabs, one rename slot: the first (map order) is renamed, the other survives.
    remap = mod.prompt_tab_remap({"Prompt_v2.5_V10全量17条标准版", "Prompt_v2.5_Standard"}, {"Prompt_v1.0_Standard"})
    assert remap["Prompt_v2.5_V10全量17条标准版"] == "Prompt_v1.0_Standard" and "Prompt_v2.5_Standard" not in remap
    # A pointer to a legacy name with no live tab maps to the new title.
    assert mod.prompt_tab_remap(set(), {"Prompt_v1.0_Standard"})["Prompt_v2.5_Standard"] == "Prompt_v1.0_Standard"


def test_tab3_prompt_tab_name_resolves_through_every_alias() -> None:
    row = ["EVAL-1", "e", "Prompt_v2.5_Standard", "gemini-3.8-flash",
           "https://drive.google.com/drive/folders/1ExampleGoldenVideosFolder000000",
           "https://docs.google.com/spreadsheets/d/1ExampleHumanLabelsSheet0000000/edit",
           "https://drive.google.com/drive/folders/1ExampleResultsFolder00000000000",
           "qa@example.com", "IDLE", ""]
    rules, errors = pm.parse_scheduled_eval_rules_with_diagnostics(
        [list(pm.EVAL_WORKBENCH_HEADERS), row], available_prompt_tabs=["Prompt_v1.0_Standard", "Prompt_v1.1_Standard"]
    )
    assert not errors and [r.eval_id for r in rules] == ["EVAL-1"]
    _, errors = pm.parse_scheduled_eval_rules_with_diagnostics(
        [list(pm.EVAL_WORKBENCH_HEADERS), row[:2] + ["Prompt_v9_Missing"] + row[3:]],
        available_prompt_tabs=["Prompt_v1.0_Standard"],
    )
    assert errors and "does not exist in Master Sheet" in errors[0].error_message
