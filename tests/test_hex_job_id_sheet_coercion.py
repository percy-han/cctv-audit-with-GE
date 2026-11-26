"""Regression: hex `job_id`s must survive the report Sheet round-trip.

Live bug (job=581475): an earlier `USER_ENTERED` write of `31e231` left a `0.00E+00` mask on Col A, so
the all-digit hex id `581475` came back as `'5.81E+05'` (rows 2..11) and the portal filter dropped them.
Leading-zero ids (`005814`) were also stored as `5814`.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from cctv_audit import gcp
from cctv_audit.agentic_auditor import TokenLedgerRow
from cctv_audit.gcp import GoogleWorkspaceGateway, normalise_sheet_audit_id
from cctv_audit.gcs_gateway import build_incident_composite_key, match_and_apply_tab1_reviews
from cctv_audit.jobs import AuditJob, JobState, UserScopedJobStore
from cctv_audit.portal import apply_portal_reviews, compute_portal_signature, load_portal_payload
from cctv_audit.prompt_manager import DEFAULT_LAYER1_TEMPLATE
from cctv_audit.scheduled_auditor import ScheduledStateStore
from cctv_audit.workspace_reporter import ViolationSheetRow
from eval.tune_loop import validate_layer1_template

TAB1 = "Tab1_Violation_Review"
UNF = ("UNFORMATTED_VALUE", "FORMATTED_STRING")
TAB2 = "Tab2_Token_Ledger"
SHEET_ID = "SheetHex0123456789"
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"


# ───────────────────────────── fake Google Sheets ─────────────────────────────


class _Req:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def execute(self, num_retries: int = 0) -> Dict[str, Any]:
        return self._payload


class _TimeCell:
    """A date/time/duration cell: Sheets returns `serial` for SERIAL_NUMBER, `text` for FORMATTED_STRING."""

    def __init__(self, serial: float, text: str) -> None:
        self.serial, self.text = serial, text


def _user_entered(value: Any) -> Any:
    """Mimics Sheets USER_ENTERED parsing of a string (numbers / scientific notation coerced)."""
    if not isinstance(value, str):
        return value
    try:
        f = float(value)
    except ValueError:
        return value
    return int(f) if f.is_integer() and abs(f) < 1e15 else f


class _FakeSheets:
    """Minimal Sheets v4 double: values keep their Python type (RAW) like UNFORMATTED_VALUE reads."""

    def __init__(self, tabs: Optional[Dict[str, List[List[Any]]]] = None) -> None:
        self.tabs: Dict[str, List[List[Any]]] = {TAB1: [], TAB2: []}
        self.tabs.update({k: [list(r) for r in v] for k, v in (tabs or {}).items()})
        self.value_bodies: List[Dict[str, Any]] = []
        self.format_requests: List[Dict[str, Any]] = []
        self.render_options: List[Tuple[Optional[str], Optional[str]]] = []
        self.sheet_ids: Dict[str, int] = {TAB1: 10, TAB2: 20}
        self._next_sheet_id = 77

    # spreadsheets()
    def spreadsheets(self) -> "_FakeSheets":
        return self

    def get(self, *, spreadsheetId: str, fields: str = "") -> _Req:
        return _Req(
            {"sheets": [{"properties": {"sheetId": self.sheet_ids[t], "title": t}} for t in self.tabs]}
        )

    def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]) -> _Req:
        replies: List[Dict[str, Any]] = []
        for req in body.get("requests", []):
            self.format_requests.append(req)
            if "updateSheetProperties" in req:
                props = req["updateSheetProperties"]["properties"]
                old = next(t for t, i in self.sheet_ids.items() if i == props["sheetId"])
                self.sheet_ids[props["title"]] = self.sheet_ids.pop(old)
                self.tabs[props["title"]] = self.tabs.pop(old, [])
                replies.append({})
            elif "addSheet" in req:
                title = req["addSheet"]["properties"]["title"]
                self.sheet_ids[title] = self._next_sheet_id
                self._next_sheet_id += 1
                self.tabs.setdefault(title, [])
                replies.append({"addSheet": {"properties": {"sheetId": self.sheet_ids[title], "title": title}}})
            else:
                replies.append({})
        return _Req({"replies": replies})

    def values(self) -> "_Values":
        return _Values(self)


def _render(rows: List[List[Any]], option: Optional[str], dt_option: Optional[str] = None) -> List[List[Any]]:
    """FORMATTED_VALUE (the API default) shows Col A numbers under the legacy `0.00E+00` mask;
    UNFORMATTED_VALUE without `dateTimeRenderOption=FORMATTED_STRING` turns date/times into serials."""
    def _cell(i: int, c: Any) -> Any:
        if isinstance(c, _TimeCell):
            if option == "UNFORMATTED_VALUE" and dt_option != "FORMATTED_STRING":
                return c.serial
            return c.text
        if option == "UNFORMATTED_VALUE":
            return c
        if i == 0 and isinstance(c, (int, float)) and not isinstance(c, bool):
            return f"{c:.2E}"
        return str(c)

    return [[_cell(i, c) for i, c in enumerate(r)] for r in rows]


class _Values:
    def __init__(self, svc: _FakeSheets) -> None:
        self.svc = svc

    def get(
        self,
        *,
        spreadsheetId: str,
        range: str,  # noqa: A002
        valueRenderOption: Optional[str] = None,
        dateTimeRenderOption: Optional[str] = None,
    ) -> _Req:
        self.svc.render_options.append((valueRenderOption, dateTimeRenderOption))
        tab = range.split("!")[0].strip("'")
        return _Req({"values": _render(self.svc.tabs.get(tab, [])[1:], valueRenderOption, dateTimeRenderOption)})

    def batchGet(
        self,
        *,
        spreadsheetId: str,
        ranges: List[str],
        valueRenderOption: Optional[str] = None,
        dateTimeRenderOption: Optional[str] = None,
    ) -> _Req:
        self.svc.render_options.append((valueRenderOption, dateTimeRenderOption))
        out = []
        for rng in ranges:
            tab = rng.split("!")[0].strip("'")
            out.append(
                {"range": rng, "values": _render(self.svc.tabs.get(tab, [])[1:], valueRenderOption, dateTimeRenderOption)}
            )
        return _Req({"valueRanges": out})

    def batchClear(self, *, spreadsheetId: str, body: Dict[str, Any]) -> _Req:
        for rng in body.get("ranges", []):
            self.svc.tabs[rng.split("!")[0].strip("'")] = []
        return _Req({})

    def batchUpdate(self, *, spreadsheetId: str, body: Dict[str, Any]) -> _Req:
        self.svc.value_bodies.append(body)
        raw = body.get("valueInputOption") == "RAW"
        for entry in body.get("data", []):
            tab, cell = entry["range"].split("!")
            tab = tab.strip("'")
            vals = [[c if raw else _user_entered(c) for c in row] for row in entry["values"]]
            if cell == "A1":
                self.svc.tabs[tab] = vals
            else:  # J{n}:K{n}
                row_num = int(cell.split(":")[0][1:])
                row = self.svc.tabs[tab][row_num - 1]
                row += [""] * max(0, 11 - len(row))
                row[9], row[10] = vals[0][0], vals[0][1]
        return _Req({})


class _FakeDriveFiles:
    def __init__(self, existing: bool) -> None:
        self.existing = existing

    def list(self, **kwargs: Any) -> _Req:
        if not self.existing:
            return _Req({"files": []})
        return _Req({"files": [{"id": SHEET_ID, "name": "📊 AI_Audit_Report_and_Token_Ledger", "webViewLink": SHEET_URL}]})

    def create(self, **kwargs: Any) -> _Req:
        return _Req({"id": SHEET_ID, "webViewLink": SHEET_URL})


class _FakeDrive:
    def __init__(self, existing: bool) -> None:
        self._files = _FakeDriveFiles(existing)

    def files(self) -> _FakeDriveFiles:
        return self._files


def _gateway(monkeypatch: pytest.MonkeyPatch, sheets: _FakeSheets, *, existing: bool = True) -> GoogleWorkspaceGateway:
    gw = GoogleWorkspaceGateway(impersonate_user="sup@chagee.com")
    monkeypatch.setattr(gw, "_sheets_service", lambda: sheets)
    monkeypatch.setattr(gw, "_drive_service", lambda *a, **k: _FakeDrive(existing))
    return gw


# ───────────────────────────── fixtures: live job=581475 layout ─────────────────────────────

VIDEOS = ["001.mp4", "002.mp4", "Copy of 001.mp4", "Copy of 002.mp4"]
HEADER = ["Audit ID", "Video", "Timestamp", "Rule", "Disposition", "Severity", "Confidence",
          "Description", "Evidence", "Review Status", "Review Note"]


def _tab1_row(audit_id: Any, video: str, ts: str, rule: str) -> List[Any]:
    return [audit_id, video, ts, rule, "CONFIRMED", "NORMAL", 0.95, f"{rule} on {video}",
            "https://drive.google.com/file/d/ev/view", "PENDING", ""]


def _live_581475_rows() -> List[List[Any]]:
    """12 rows: rows 2..11 come back as int 581475 (number-masked), rows 12..13 as text."""
    rows: List[List[Any]] = []
    for i in range(12):
        video = VIDEOS[i % 4]
        rule = "B5" if i % 3 == 0 else ("C1" if i % 3 == 1 else "A2")
        audit_cell: Any = (581475.0 if i < 5 else 581475) if i < 10 else "581475"
        rows.append(_tab1_row(audit_cell, video, f"00:{10 + i:02d}", rule))
    return rows


def _foreign_row() -> List[Any]:
    return _tab1_row("31e231", "999.mp4", "00:01", "A1")


class _RawGateway:
    """Gateway returning the Sheet cells untouched (as an un-normalised UNFORMATTED_VALUE read)."""

    def __init__(self, rows: List[List[Any]]) -> None:
        self.rows = [list(r) for r in rows]
        self.update_calls: List[List[Dict[str, Any]]] = []

    async def read_report_sheet_data(self, folder_id: str, report_sheet_url: str = "") -> Tuple[list, list]:
        return [list(r) for r in self.rows], []

    async def update_report_human_reviews(self, folder_id: str, report_sheet_url: str, updates: list) -> int:
        self.update_calls.append(list(updates))
        self.rows, patches = match_and_apply_tab1_reviews(self.rows, updates)
        return len(patches)


async def _seed(tmp_path: Path, job_id: str) -> UserScopedJobStore:
    store = UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket="")
    await store.save(
        AuditJob(
            job_id=job_id,
            user_id="sup@x.com",
            folder_id="FolderHex0123456",
            folder_name="Store Hex",
            state=JobState.DONE,
            report_sheet_url=SHEET_URL,
        )
    )
    return store


async def _allow(viewer: str, file_id: str) -> Tuple[bool, str]:
    return True, ""


def _portal_kwargs(store: UserScopedJobStore, gw: Any, job_id: str) -> Dict[str, Any]:
    exp = int(time.time()) + 3600
    return dict(
        job_store=store,
        state_store=ScheduledStateStore(memory_store={}),
        gateway=gw,
        job_id=job_id,
        user_id="sup@x.com",
        exp=exp,
        sig=compute_portal_signature(job_id=job_id, user_id="sup@x.com", exp=exp),
    )


# ───────────────────────────── normaliser ─────────────────────────────


@pytest.mark.parametrize(
    "raw, expected, out",
    [
        (581475, "", "581475"),
        (581475.0, "", "581475"),
        ("581475", "", "581475"),
        (" '581475 ", "", "581475"),
        ("31e231", "", "31e231"),
        ("31E231", "31e231", "31e231"),
        (5814, "005814", "005814"),
        (5814.0, "005814", "005814"),
        ("5814", "005814", "005814"),
        (5815, "005814", "5815"),
        (None, "", ""),
        (True, "", "True"),
        (3.1e232, "", str(3.1e232)),
        (float("nan"), "", "nan"),
        (float("inf"), "", "inf"),
        ("²", "005814", "²"),
        ("①", "000001", "①"),
        ("5814", "²", "5814"),
        ("abc", "005814", "abc"),
    ],
)
def test_normalise_sheet_audit_id(raw: Any, expected: str, out: str) -> None:
    assert normalise_sheet_audit_id(raw, expected_audit_id=expected) == out


# ───────────────────────────── read path ─────────────────────────────


def test_read_report_sheet_data_uses_unformatted_and_normalises_col_a(monkeypatch: pytest.MonkeyPatch) -> None:
    sheets = _FakeSheets({TAB1: [HEADER, *_live_581475_rows()],
                          TAB2: [["h"] * 15, [581475, "f", "001.mp4", 300.0, "1080p", "m", "v", 10, 1, 2, 13, 0.01, 4500, 3, ""]]})
    gw = _gateway(monkeypatch, sheets)
    t1, t2 = asyncio.run(gw.read_report_sheet_data("FolderHex0123456", SHEET_URL))
    assert sheets.render_options == [UNF]
    assert len(t1) == 12 and all(r[0] == "581475" for r in t1)
    assert all(isinstance(c, str) for r in t1 for c in r)
    assert t1[0][6] == "0.95"
    assert t2[0][0] == "581475" and t2[0][3] == "300" and t2[0][7] == "10" and t2[0][11] == "0.01"


def test_formatted_value_read_would_drop_rows_2_to_11() -> None:
    shown = _render(_live_581475_rows(), None)
    assert shown[0][0] == "5.81E+05" and shown[11][0] == "581475"


def test_read_tolerates_fake_without_value_render_option(monkeypatch: pytest.MonkeyPatch) -> None:
    sheets = _FakeSheets({TAB1: [HEADER, _tab1_row("581475", "001.mp4", "00:10", "B5")]})

    class _Strict(_Values):
        def batchGet(self, *, spreadsheetId: str, ranges: List[str]) -> _Req:  # type: ignore[override]
            return super().batchGet(spreadsheetId=spreadsheetId, ranges=ranges)

    monkeypatch.setattr(sheets, "values", lambda: _Strict(sheets))
    gw = _gateway(monkeypatch, sheets)
    t1, _ = asyncio.run(gw.read_report_sheet_data("FolderHex0123456", SHEET_URL))
    assert [r[0] for r in t1] == ["581475"]


# ───────────────────────────── portal: load + review ─────────────────────────────


def test_portal_581475_keeps_all_12_rows_from_raw_int_cells(tmp_path: Path) -> None:
    async def _run() -> None:
        store = await _seed(tmp_path, "581475")
        gw = _RawGateway([*_live_581475_rows(), _foreign_row()])
        payload = await load_portal_payload(**_portal_kwargs(store, gw, "581475"), drive_checker=_allow)
        findings = payload["findings"]
        assert len(findings) == 12
        assert {f["video_filename"] for f in findings} == set(VIDEOS)
        assert sum(1 for f in findings if f["rule_id"] == "B5") == 4
        assert all(f["incident_id"].startswith("581475::") for f in findings)
        assert all(f["audit_id"] == "581475" for f in findings)

    asyncio.run(_run())


def test_portal_581475_end_to_end_through_real_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _run() -> None:
        store = await _seed(tmp_path, "581475")
        sheets = _FakeSheets({TAB1: [HEADER, *_live_581475_rows(), _foreign_row()]})
        gw = _gateway(monkeypatch, sheets)
        payload = await load_portal_payload(**_portal_kwargs(store, gw, "581475"), drive_checker=_allow)
        findings = payload["findings"]
        assert len(findings) == 12
        b5_first = build_incident_composite_key("581475", "001.mp4", "00:10", "B5", 0)
        assert b5_first in {f["incident_id"] for f in findings}

        res = await apply_portal_reviews(
            **_portal_kwargs(store, gw, "581475"),
            updates=[{"incident_id": b5_first, "status": "confirmed", "note": "- scoop left in ice bin"}],
            audit_writer=lambda records, bucket: [],
            audit_bucket="bkt",
            drive_checker=_allow,
        )
        assert res["ok"] is True and res["updated_count"] == 1
        review_body = sheets.value_bodies[-1]
        assert review_body["valueInputOption"] == "RAW"
        assert review_body["data"][0]["range"] == f"'{TAB1}'!J2:K2"
        assert sheets.tabs[TAB1][1][9] == "✅ CONFIRMED"
        assert sheets.tabs[TAB1][1][10] == "- scoop left in ice bin"
        assert all(r[9] == "PENDING" for r in sheets.tabs[TAB1][2:])

    asyncio.run(_run())


def test_match_and_apply_tab1_reviews_int_and_leading_zero_cells() -> None:
    rows = [_tab1_row(581475, "001.mp4", "00:10", "B5"), _tab1_row(5814, "002.mp4", "00:11", "B5")]
    upd = [
        {"incident_id": build_incident_composite_key("581475", "001.mp4", "00:10", "B5", 0), "human_review_status": "OK"},
        {"incident_id": build_incident_composite_key("005814", "002.mp4", "00:11", "B5", 0), "human_review_status": "FP"},
    ]
    updated, patches = match_and_apply_tab1_reviews(rows, upd)
    assert [p[:2] for p in patches] == [(2, "OK"), (3, "FP")]
    assert updated[0][0] == "581475" and updated[1][0] == "005814"
    _, patches2 = match_and_apply_tab1_reviews(rows, [upd[1]], target_audit_id="005814")
    assert [p[0] for p in patches2] == [3]


def test_portal_legacy_leading_zero_5814_matches_005814(tmp_path: Path) -> None:
    async def _run() -> None:
        store = await _seed(tmp_path, "005814")
        gw = _RawGateway([_tab1_row(5814, "001.mp4", "00:10", "B5"), _foreign_row()])
        payload = await load_portal_payload(**_portal_kwargs(store, gw, "005814"), drive_checker=_allow)
        assert len(payload["findings"]) == 1
        inc = payload["findings"][0]["incident_id"]
        assert inc == build_incident_composite_key("005814", "001.mp4", "00:10", "B5", 0)
        res = await apply_portal_reviews(
            **_portal_kwargs(store, gw, "005814"),
            updates=[{"incident_id": inc, "status": "false_positive", "note": "= caddy"}],
            audit_writer=lambda records, bucket: [],
            audit_bucket="bkt",
            drive_checker=_allow,
        )
        assert res["updated_count"] == 1
        assert gw.rows[0][9] != "PENDING" and gw.rows[0][10] == "= caddy"

    asyncio.run(_run())


# ───────────────────────────── write path ─────────────────────────────


def _vrow(audit_id: str) -> ViolationSheetRow:
    return ViolationSheetRow(
        audit_id=audit_id,
        video_filename="001.mp4",
        timestamp_in_clip="02:57",
        rule_id="B5",
        disposition="CONFIRMED",
        severity="NORMAL",
        confidence=0.9,
        evidence_description="= utensil returned into ice cavity",
        evidence_drive_url="https://drive.google.com/file/d/ev/view",
    )


def _lrow(audit_id: str) -> TokenLedgerRow:
    return TokenLedgerRow(
        audit_id=audit_id,
        auditor_folder_id="FolderHex0123456",
        video_filename="001.mp4",
        video_duration_sec=300.0,
        resolution="1920x1080",
        model_version_used="gemini-3-flash-preview",
        prompt_version_used="v2.5",
        prompt_token_count=100,
        thoughts_token_count=7,
        candidates_token_count=3,
        total_token_count=110,
        estimated_cost_usd=0.0085,
        e2e_latency_ms=4500,
        flagged_events_count=1,
    )


def _fresh_sheets(existing: bool) -> _FakeSheets:
    sheets = _FakeSheets()
    if not existing:  # a brand-new spreadsheet only has `Sheet1` (sheetId 0); Tab 2 arrives via an addSheet reply
        sheets.tabs = {"Sheet1": []}
        sheets.sheet_ids = {"Sheet1": 0}
    return sheets


def _text_col_a_sheet_ids(sheets: _FakeSheets) -> set:
    return {
        r["repeatCell"]["range"]["sheetId"]
        for r in sheets.format_requests
        if "repeatCell" in r
        and r["repeatCell"]["range"]
        == {"sheetId": r["repeatCell"]["range"]["sheetId"], "startColumnIndex": 0, "endColumnIndex": 1}
        and r["repeatCell"]["cell"]["userEnteredFormat"]["numberFormat"]["type"] == "TEXT"
        and r["repeatCell"]["fields"] == "userEnteredFormat.numberFormat"
    }


@pytest.mark.parametrize("existing", [True, False])
def test_publish_uses_raw_and_text_col_a_for_hex_ids(monkeypatch: pytest.MonkeyPatch, existing: bool) -> None:
    async def _run() -> None:
        shared = _fresh_sheets(existing)
        for job in ("31e231", "005814", "581475"):
            sheets = shared if existing else _fresh_sheets(existing)
            gw = _gateway(monkeypatch, sheets, existing=existing)
            await gw.create_dual_tab_report_sheet(
                parent_folder_id="FolderHex0123456",
                title="📊 AI_Audit_Report_and_Token_Ledger",
                tab1_rows=[_vrow(job)],
                tab2_rows=[_lrow(job)],
            )
            body = sheets.value_bodies[-1]
            assert body["valueInputOption"] == "RAW"
            assert sheets.tabs[TAB1][1][0] == job and sheets.tabs[TAB2][1][0] == job
            assert sheets.tabs[TAB1][1][2] == "02:57"
            assert sheets.tabs[TAB1][1][7].startswith("= ")
            assert isinstance(sheets.tabs[TAB2][1][3], float) and isinstance(sheets.tabs[TAB2][1][7], int)
            t1, t2 = await gw.read_report_sheet_data("FolderHex0123456", SHEET_URL)
            assert t1[0][0] == job and t2[0][0] == job
            if not existing:
                assert sheets.sheet_ids == {TAB1: 0, TAB2: 77}
                assert _text_col_a_sheet_ids(sheets) == {0, 77}
        if existing:
            assert shared.sheet_ids == {TAB1: 10, TAB2: 20}
            assert _text_col_a_sheet_ids(shared) == {10, 20}

    asyncio.run(_run())


def test_reused_sheet_with_missing_tab2_formats_added_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    sheets = _FakeSheets()
    sheets.tabs = {TAB1: [HEADER, _tab1_row(581475, "old.mp4", "00:01", "B5")]}
    sheets.sheet_ids = {TAB1: 10}
    gw = _gateway(monkeypatch, sheets)
    asyncio.run(
        gw.create_dual_tab_report_sheet(
            parent_folder_id="FolderHex0123456",
            title="📊 AI_Audit_Report_and_Token_Ledger",
            tab1_rows=[_vrow("581475")],
            tab2_rows=[_lrow("581475")],
        )
    )
    assert sheets.sheet_ids == {TAB1: 10, TAB2: 77}
    assert _text_col_a_sheet_ids(sheets) == {10, 77}


def test_publish_smart_append_keeps_int_coerced_history_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        sheets = _FakeSheets({TAB1: [HEADER, _tab1_row(581475, "old.mp4", "00:01", "B5")], TAB2: [["h"] * 15]})
        gw = _gateway(monkeypatch, sheets)
        await gw.create_dual_tab_report_sheet(
            parent_folder_id="FolderHex0123456",
            title="📊 AI_Audit_Report_and_Token_Ledger",
            tab1_rows=[_vrow("31e231")],
            tab2_rows=[_lrow("31e231")],
        )
        assert [r[0] for r in sheets.tabs[TAB1][1:]] == ["581475", "31e231"]
        assert sheets.tabs[TAB1][1][6] == 0.95

    asyncio.run(_run())


def test_review_write_back_passes_unformatted_and_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    sheets = _FakeSheets({TAB1: [HEADER, *_live_581475_rows()]})
    gw = _gateway(monkeypatch, sheets)
    inc = build_incident_composite_key("581475", "001.mp4", "00:10", "B5", 0)
    n = asyncio.run(
        gw.update_report_human_reviews(
            "FolderHex0123456", SHEET_URL, [{"incident_id": inc, "human_review_status": "✅ CONFIRMED", "human_review_note": "=x"}]
        )
    )
    assert n == 1
    assert sheets.render_options == [UNF]
    assert sheets.value_bodies[-1]["valueInputOption"] == "RAW"
    assert sheets.tabs[TAB1][1][9:11] == ["✅ CONFIRMED", "=x"]


# ───────────────────────────── prompt Step 2.5 ─────────────────────────────


def test_step25_bullet2_external_holder_vs_food_cavity() -> None:
    tpl = DEFAULT_LAYER1_TEMPLATE
    i25 = tpl.index("## 2.5 Object Release, Container Affordance & Task-Cycle Closure")
    step25 = tpl[i25 : tpl.index("# Step 3: SOP Checklist\n")]
    assert (
        "2. **External Holder vs. Food Cavity Separation**: Strictly distinguish a separate external utensil "
        "holder/caddy (mounted on an equipment exterior wall or placed on a counter) from the main food/ice storage "
        "cavity itself — retrieving a utensil from inside a food/ice cavity and returning it into that same food/ice "
        "cavity remains a storage violation, never a compliant caddy return."
    ) in step25
    assert "trajectory" not in step25
    assert "1. **Physical Release**" in step25 and "3. **Task-Cycle Closure**" in step25
    assert validate_layer1_template(tpl) == []


# ───────────────────────────── Round 89 referee regressions ─────────────────────────────


def test_unformatted_reads_keep_date_time_cells_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = _tab1_row("old", "old.mp4", "00:01", "B5")
    legacy[2] = _TimeCell(0.12291666666666666, "02:57")
    legacy[10] = _TimeCell(46320.0, "2026-10-25")
    sheets = _FakeSheets({TAB1: [HEADER, legacy], TAB2: [["h"] * 15]})
    gw = _gateway(monkeypatch, sheets)
    t1, _ = asyncio.run(gw.read_report_sheet_data("FolderHex0123456", SHEET_URL))
    assert sheets.render_options == [UNF]
    assert t1[0][2] == "02:57" and t1[0][10] == "2026-10-25"

    # Smart append re-writes kept history RAW: date/time cells must stay their displayed text.
    sheets.render_options.clear()
    asyncio.run(
        gw.create_dual_tab_report_sheet(
            parent_folder_id="FolderHex0123456",
            title="📊 AI_Audit_Report_and_Token_Ledger",
            tab1_rows=[_vrow("31e231")],
            tab2_rows=[_lrow("31e231")],
        )
    )
    assert UNF in sheets.render_options
    kept = sheets.tabs[TAB1][1]
    assert kept[0] == "old" and kept[2] == "02:57" and kept[10] == "2026-10-25"


def test_unformatted_options_fall_back_progressively() -> None:
    calls: List[Dict[str, Any]] = []

    class _OnlyValueRender:
        def get(self, *, spreadsheetId: str, range: str, valueRenderOption: str = "") -> _Req:  # noqa: A002
            calls.append({"valueRenderOption": valueRenderOption})
            return _Req({"values": []})

    class _Bare:
        def get(self, *, spreadsheetId: str, range: str) -> _Req:  # noqa: A002
            calls.append({})
            return _Req({"values": []})

    gcp._values_get_unformatted(_OnlyValueRender(), spreadsheetId="s", range="A1")
    gcp._values_get_unformatted(_Bare(), spreadsheetId="s", range="A1")
    assert calls == [{"valueRenderOption": "UNFORMATTED_VALUE"}, {}]


def test_review_audit_record_uses_canonical_audit_id_for_legacy_5814(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        store = await _seed(tmp_path, "005814")
        sheets = _FakeSheets({TAB1: [HEADER, _tab1_row(5814, "001.mp4", "00:10", "B5"),
                                     _tab1_row(581475.0, "002.mp4", "00:11", "B5")]})
        gw = _gateway(monkeypatch, sheets)
        inc = build_incident_composite_key("005814", "001.mp4", "00:10", "B5", 0)
        records: List[Dict[str, Any]] = []
        res = await apply_portal_reviews(
            **_portal_kwargs(store, gw, "005814"),
            updates=[{"incident_id": inc, "status": "confirmed", "note": "n1"}],
            audit_writer=lambda recs, bucket: records.extend(recs) or [],
            audit_bucket="bkt",
            drive_checker=_allow,
        )
        assert res["updated_count"] == 1
        assert records and all(r["audit_id"] == "005814" for r in records)
        assert all(r["sheet_row_snapshot"][0] == "005814" for r in records)
        assert all(r["composite_key"] == inc and r["job_id"] == "005814" for r in records)
        assert res["review_entries"] and all(e["audit_id"] == "005814" for e in res["review_entries"])
        assert sheets.tabs[TAB1][1][10] == "n1"

    asyncio.run(_run())


def test_match_and_apply_stringifies_unformatted_cells_cleanly() -> None:
    rows = [
        [581475, "001.mp4", "00:10", "B5", "CONFIRMED", "NORMAL", 0.95, "d", "u", "PENDING", 1024.0],
        [581475, "002.mp4", "00:11", "B5", "CONFIRMED", "NORMAL", 0.95, "d", "u", "PENDING", None],
    ]
    upd = [
        {"incident_id": build_incident_composite_key("581475", v, ts, "B5", 0), "human_review_status": "✅ CONFIRMED"}
        for v, ts in (("001.mp4", "00:10"), ("002.mp4", "00:11"))
    ]
    _, patches = match_and_apply_tab1_reviews(rows, upd)
    assert patches == [(2, "✅ CONFIRMED", "1024"), (3, "✅ CONFIRMED", "")]
