"""Module 3: Google Sheets Master Prompt & Model Version Control Engine (`prompt_manager.py`).

Implements `REQ-013` (Dual-Layer Sheet Version Control & 0.1s 1-Click Rollback) and embeds
the canonical `CHAGEE_CCTV_Cloud_Auditor_Prompt_v1.0` in English:
1. **Layer 1: Code-Fixed Engine Kernel**:
   - `# Role`
   - `# Core Adjudication Principles (Highest Priority)`: Principle 1 (Prefer False Positives Over False Negatives),
     Principle 2 (Burden-of-Proof Reversal), Principle 3 (Four-Tier Disposition Labels),
     Principle 4 (Strict Boundary Rounding), Principle 5 (Output Specification & Timestamp Separation),
     Principle 6 (One-Action-One-Record & Orthogonal Decomposition of Compound Violations).
   - `# Step 0: Timeline Calibration` (1–6)
   - `# Step 1: Personnel Cataloging & Independent Multi-Person Tracking`
   - `# Step 2: Visual Adjudication Rules (High-Recall Edition)` (`2.1 Contact Determination`,
     `2.2 State-Change Traceback`, `2.3 Posture & Occlusion`, `2.4 Hand-to-Mouth Actions`)
   - `# Step 4: Missed-Detection Self-Audit (Mandatory, Cannot Skip)` (1–7)
2. **Layer 2: Sheet-Managed Dynamic SOP Checklist**:
   - `# Step 3: SOP Checklist` with all **24 complete submodules** (`A1`–`A5`, `B0`, `B1-1` Langtuo 15-step table,
     `B1-2` Manitowoc 13-step table, `B2`–`B5`, `C1`–`C8`, `D1`–`D4` Operations & IPLH) stored in
     `CHAGEE_SOP_and_Model_Control_Tower` (specified by `MASTER_PROMPT_SHEET_ID`),
     fetched in real time and assembled seamlessly with the Layer 1 kernel.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import os
import random
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, List, Optional, Protocol, Sequence

import yaml
from pydantic import BaseModel, Field, model_validator

from . import prompt_store
from .config import config, extract_spreadsheet_id
from .gcp import WorkspaceConfigError, _is_transient_error, get_genai_client
from .prompt_store import PromptPack, bundled_pack, fill

logger = logging.getLogger("cctv_audit.prompt_manager")


# Global TTL Cache to prevent Google Sheets 429 Quota Exhaustion (user limit: 60 RPM)
_SHEET_RANGE_CACHE: dict[str, tuple[float, list[list[str]]]] = {}
_SHEET_RANGE_CACHE_TTL_SEC = 300.0  # 5 minutes
# GCS-hosted Master SOP workbook (`gs://.../master_sheet.xlsx|.json`): one download serves both the
# Tab 0 pointer read and the rules-tab read of a turn; a re-uploaded file is picked up within 60s.
_GCS_WORKBOOK_CACHE: dict[str, tuple[float, dict[str, list[list[str]]]]] = {}
_GCS_WORKBOOK_CACHE_TTL_SEC = 60.0


class MasterSheetUnavailableError(RuntimeError):
    """Raised when a configured non-empty Master SOP Sheet / GCS workbook cannot be loaded
    before the 45s monotonic deadline and no fresh (<1800s) in-process snapshot exists."""

    def __init__(self, message: str, *, is_config_error: bool = False) -> None:
        super().__init__(message)
        self.is_config_error = is_config_error


class MasterSheetConfigError(MasterSheetUnavailableError, ValueError):
    """Deterministic 400/401/403/404 or empty/missing tab configuration error (0 infra retries, bypasses
    the 30m cache). Inherits BOTH MasterSheetUnavailableError (RuntimeError) AND ValueError so existing
    `except ValueError:` callers keep working."""

    def __init__(self, message: str) -> None:
        super().__init__(message, is_config_error=True)


# Master SOP Sheet read budget (design §2.2.1, R13-H-02): every load shares one monotonic deadline;
# each attempt gets a socket/await timeout of min(8s, remaining - 0.5s); up to 4 jittered retries
# (b * U(0.5, 1.0), b in 1/2/4/8 s) and no retry is started without sleep + 2.5s of budget left. The
# worst case therefore ends inside 45s, well before the callers' 55s outer `asyncio.wait_for`.
MASTER_SHEET_DEADLINE_SEC = 45.0
MASTER_SHEET_OUTER_TIMEOUT_SEC = 55.0
MASTER_SHEET_ATTEMPT_TIMEOUT_SEC = 8.0
MASTER_SHEET_BACKOFF_BASES: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
# Last-known-good resolved configs, strictly in-process memory (F-19: never a GCS/disk cache, so an
# expired rule set can never be resurrected by another process). Keys: (sheet_id, "__ACTIVE__") for
# the Tab0-active config and (sheet_id, "full:<tab>") per rules tab. Value: (monotonic_ts, wall_ts, cfg).
_LAST_KNOWN_GOOD_CONFIG_CACHE: dict[tuple[str, str], tuple[float, float, "PromptModelConfig"]] = {}
_LAST_KNOWN_GOOD_CACHE_TTL_SEC = 1800.0
_LKG_ACTIVE_KEY = "__ACTIVE__"
# Socket timeout handed to the Sheets HTTP client of the attempt in flight (copied into the worker
# thread by `asyncio.to_thread`).
_SHEETS_ATTEMPT_TIMEOUT_SEC: contextvars.ContextVar[float] = contextvars.ContextVar(
    "cctv_sheets_attempt_timeout_sec", default=MASTER_SHEET_ATTEMPT_TIMEOUT_SEC
)
# Indirection so tests can drive the deadline with a fake clock without touching the event loop's clock.
_monotonic = time.monotonic
_RATE_LIMIT_MARKERS = ("ratelimitexceeded", "userratelimitexceeded", "rate_limit_exceeded", "quota exceeded")


def clear_prompt_manager_caches() -> None:
    """Drops every module-level cache (sheet ranges, GCS workbooks, dropdown memo, last-known-good)."""
    _SHEET_RANGE_CACHE.clear()
    _GCS_WORKBOOK_CACHE.clear()
    _LAST_KNOWN_GOOD_CONFIG_CACHE.clear()
    _VALID_SHEET_CACHE.clear()
    _COUNTRY_OVERRIDES_LKG_CACHE.clear()
    prompt_store.clear_prompt_store_caches()


def _http_status_of_exc(exc: BaseException) -> Optional[int]:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_rate_limited(exc: BaseException) -> bool:
    blob = str(exc)
    content = getattr(exc, "content", b"")
    if isinstance(content, (bytes, bytearray)):
        blob += content.decode("utf-8", "replace")
    elif content:
        blob += str(content)
    lowered = blob.lower()
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


def is_master_sheet_config_failure(exc: BaseException) -> bool:
    """True for deterministic configuration faults that no retry can fix (fast-fail, no cache):
    Workspace identity/access/quota errors, HTTP 400/401/404, HTTP 403 that is not a rate limit, and a
    corrupt or structurally invalid workbook (`ValueError`, incl. a missing Tab0). Everything else
    (timeouts, 408/429/5xx, rate-limit 403, network errors) is transient."""
    if isinstance(exc, MasterSheetUnavailableError):
        return bool(exc.is_config_error)
    if isinstance(exc, WorkspaceConfigError):
        return True
    status = _http_status_of_exc(exc)
    if status in (400, 401, 404):
        return True
    if status == 403:
        return not _is_rate_limited(exc)
    if status is not None:
        return False
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return False
    return isinstance(exc, (ValueError, FileNotFoundError, PermissionError))


def _cache_key_tab(tab_name: str) -> str:
    return f"full:{tab_name}"


def _store_last_known_good(sheet_id: str, keys: Sequence[str], cfg: "PromptModelConfig") -> None:
    entry = (_monotonic(), time.time(), cfg.model_copy(deep=True))
    for key in keys:
        _LAST_KNOWN_GOOD_CONFIG_CACHE[(sheet_id, key)] = entry


def _lookup_last_known_good(sheet_id: str, key: str) -> Optional[tuple[str, "PromptModelConfig"]]:
    """`(cached_utc_iso, cfg_copy)` for a snapshot younger than 1800s, else None (expired entries dropped)."""
    hit = _LAST_KNOWN_GOOD_CONFIG_CACHE.get((sheet_id, key))
    if hit is None:
        return None
    mono_ts, wall_ts, cfg = hit
    if _monotonic() - mono_ts >= _LAST_KNOWN_GOOD_CACHE_TTL_SEC:
        _LAST_KNOWN_GOOD_CONFIG_CACHE.pop((sheet_id, key), None)
        return None
    cached_iso = datetime.fromtimestamp(wall_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return cached_iso, cfg.model_copy(deep=True)


async def call_master_sheet_with_deadline(
    op_label: str,
    make_call: Callable[[], Awaitable[Any]],
    *,
    deadline: float,
    sheet_id: str = "",
) -> Any:
    """Runs one Master SOP read under the shared monotonic `deadline` (design §2.2.1).

    Config faults (`is_master_sheet_config_failure`) raise `MasterSheetConfigError` after 1 attempt;
    transient faults are retried with `MASTER_SHEET_BACKOFF_BASES[i] * U(0.5, 1.0)` sleeps (awaited on
    the event loop) while `remaining >= sleep + 2.5s`; exhaustion raises `MasterSheetUnavailableError`.
    Every timeout is mapped to `MasterSheetUnavailableError`, never left to an outer `wait_for`."""
    attempt = 0
    last_exc: Optional[BaseException] = None
    while True:
        remaining = deadline - _monotonic()
        if remaining <= 0.5:
            break
        attempt_timeout = max(0.5, min(MASTER_SHEET_ATTEMPT_TIMEOUT_SEC, remaining - 0.5))
        token = _SHEETS_ATTEMPT_TIMEOUT_SEC.set(attempt_timeout)
        try:
            return await asyncio.wait_for(make_call(), timeout=attempt_timeout)
        except MasterSheetConfigError:
            raise
        except Exception as exc:
            if is_master_sheet_config_failure(exc):
                raise MasterSheetConfigError(
                    f"Master SOP source {sheet_id!r}: {op_label} failed with a configuration error "
                    f"({exc.__class__.__name__}: {exc}); fix the sheet id / sharing / tab contents and retry"
                ) from exc
            last_exc = exc
            logger.warning(
                "Master SOP source %s: %s attempt %d failed transiently (%s: %s)",
                sheet_id, op_label, attempt + 1, exc.__class__.__name__, exc,
            )
        finally:
            _SHEETS_ATTEMPT_TIMEOUT_SEC.reset(token)
        if attempt >= len(MASTER_SHEET_BACKOFF_BASES):
            break
        sleep_s = MASTER_SHEET_BACKOFF_BASES[attempt] * random.uniform(0.5, 1.0)
        attempt += 1
        if deadline - _monotonic() < sleep_s + 2.5:
            break
        await asyncio.sleep(sleep_s)
    detail = f"{last_exc.__class__.__name__}: {last_exc}" if last_exc is not None else "deadline exhausted"
    raise MasterSheetUnavailableError(
        f"Master SOP source {sheet_id!r} unavailable: {op_label} did not succeed within the "
        f"{MASTER_SHEET_DEADLINE_SEC:.0f}s budget after {attempt + 1 if last_exc is not None else attempt} attempt(s) ({detail})"
    )


class VisualScanTarget(BaseModel):
    """Pre-verdict visual observation anchor (`visual_scan`)."""

    subject: str = Field(description="Observation subject, e.g., Personnel, Hands & Gloves")
    question: str = Field(description="Mandatory visual grounding question before verdict")


class SopRuleItem(BaseModel):
    """One structured SOP rule row read from a versioned Prompt Tab or bundled baseline."""

    rule_id: str = Field(description="Rule ID, e.g., A1, A2, B1-1, C1, D1")
    name: str = Field(description="Rule display name")
    category: str = Field(default="SOP", description="Category name, e.g., [A] Handwashing & Hand Hygiene")
    severity: str = Field(default="RED_LINE", description="RED_LINE or NORMAL")
    detection_type: str = Field(default="presence", description="presence or absence")
    requires_full_context: bool = Field(default=False, description="True if chain/duration dependent")
    check_instruction: str = Field(description="Verbatim markdown SOP check instruction and tables")
    pass_criteria: str = Field(default="", description="Criteria for COMPLIANT")
    fail_criteria: str = Field(default="", description="Criteria for VIOLATION")
    merge_window_sec: int = Field(
        default=0,
        ge=0,
        le=3600,
        description="Optional Col J: intra-video merge window in seconds for same-person/same-subtype repeats (0 = no time-window merge)",
    )


class RuntimeSwitches(BaseModel):
    """Optional `Tab0_Version_Control` rows added in v2.1. Every default keeps the pre-v2.1 behaviour, so a
    Master Sheet without these rows audits exactly as before."""

    system_prompt_version: str = Field(default="", description="`System_Prompt_Version`: prompt pack folder; empty = built-in")
    second_check_model: str = Field(default="", description="`Second_Check_Model`: model that re-checks each alert; empty = off")
    face_contact_list: bool = Field(default=False, description="`Face_Contact_List`: also list hand-to-face contacts")
    never_report_items: List[str] = Field(default_factory=list, description="`Never_Report_Items`: `RULE:TYPE` or `RULE`")
    warnings: List[str] = Field(default_factory=list)

    @property
    def face_contacts_active(self) -> bool:
        """The list is raw observation, so it is only useful when the second check judges it."""
        return self.face_contact_list and bool(self.second_check_model)


TAB0_SYSTEM_PROMPT_VERSION = "System_Prompt_Version"
TAB0_SECOND_CHECK_MODEL = "Second_Check_Model"
TAB0_FACE_CONTACT_LIST = "Face_Contact_List"
TAB0_NEVER_REPORT_ITEMS = "Never_Report_Items"
# Rows added to an existing Master Sheet on upgrade (only the missing ones) and to a new one. Column D stays
# free of model names: it feeds the dropdown of the main model.
TAB0_V21_ROWS: tuple[tuple[str, str, str, str], ...] = (
    (
        TAB0_SYSTEM_PROMPT_VERSION,
        "bundled",
        "Folder under gs://<workspace bucket>/prompts/ with edited prompt files; bundled = built-in prompts. "
        "Put the old value back to roll back",
        "bundled",
    ),
    (
        TAB0_SECOND_CHECK_MODEL,
        "OFF",
        "Model that looks at every alert again before it is reported, e.g. gemini-4-argon; OFF = no second check. "
        "Raises the model cost",
        "",
    ),
    (
        TAB0_FACE_CONTACT_LIST,
        "OFF",
        "ON = the AI also lists every hand-to-face contact and the second check judges it; needs Second_Check_Model",
        "ON | OFF",
    ),
    (
        TAB0_NEVER_REPORT_ITEMS,
        "",
        "Rules or sub-items that are never reported, separated by commas, e.g. C4:LEANING",
        "",
    ),
)
TAB0_POINTER_RANGE = "A1:D60"
_SWITCH_OFF_TOKENS = frozenset({"", "OFF", "NONE", "FALSE", "NO", "0", "DISABLED", "PAUSED", "关闭", "停用"})
_SWITCH_ON_TOKENS = frozenset({"ON", "TRUE", "YES", "1", "ENABLED", "开启", "启用"})
_MODEL_NAME_RE = re.compile(r"^gemini-[a-z0-9][a-z0-9.\-]*$")
_NEVER_REPORT_RE = re.compile(r"^([A-Z]\d(?:-\d)?)(?:\s*[:：]\s*([A-Z_]+))?$")


def parse_runtime_switches(pointers: Any) -> RuntimeSwitches:
    """Reads the v2.1 Tab0 rows. An unreadable value leaves that feature off and adds a warning; it never
    stops an audit."""
    from .agentic_auditor import never_report_entry_is_known  # lazy: agentic_auditor imports this module

    get = lambda key: str((pointers or {}).get(key) or "").strip()  # noqa: E731
    warnings: List[str] = []
    model = get(TAB0_SECOND_CHECK_MODEL)
    if model.upper() in _SWITCH_OFF_TOKENS:
        model = ""
    elif not _MODEL_NAME_RE.match(model.lower()):
        warnings.append(f"⚠️ Tab0 {TAB0_SECOND_CHECK_MODEL} '{model[:60]}' is not a Gemini model name; the second check is off")
        model = ""
    else:
        model = model.lower()
    face_raw = get(TAB0_FACE_CONTACT_LIST).upper()
    face = face_raw in _SWITCH_ON_TOKENS
    if not face and face_raw not in _SWITCH_OFF_TOKENS:
        warnings.append(f"⚠️ Tab0 {TAB0_FACE_CONTACT_LIST} must be ON or OFF (found '{face_raw[:20]}'); it is off")
    if face and not model:
        warnings.append(f"⚠️ Tab0 {TAB0_FACE_CONTACT_LIST} is ON but {TAB0_SECOND_CHECK_MODEL} is off; both are needed, so it stays off")
    never: List[str] = []
    for part in re.split(r"[,;，；、\n]+", get(TAB0_NEVER_REPORT_ITEMS)):
        token = part.strip().upper()
        if not token or token in _SWITCH_OFF_TOKENS:
            continue
        m = _NEVER_REPORT_RE.match(token)
        if m is None:
            warnings.append(f"⚠️ Tab0 {TAB0_NEVER_REPORT_ITEMS} entry '{part.strip()[:40]}' is not `RULE` or `RULE:TYPE`; ignored")
            continue
        clean = f"{m.group(1)}:{m.group(2)}" if m.group(2) else m.group(1)
        if not never_report_entry_is_known(clean):
            warnings.append(f"⚠️ Tab0 {TAB0_NEVER_REPORT_ITEMS} entry '{clean}' names no known sub-item of that rule; ignored")
            continue
        if clean not in never:
            never.append(clean)
    return RuntimeSwitches(
        system_prompt_version=get(TAB0_SYSTEM_PROMPT_VERSION),
        second_check_model=model,
        face_contact_list=face,
        never_report_items=never,
        warnings=warnings,
    )


class PromptModelConfig(BaseModel):
    """Resolved runtime configuration for a single audit execution."""

    active_prompt_version: str = Field(default_factory=lambda: config.default_prompt_version)
    active_model_version: str = Field(default_factory=lambda: config.fallback_model_version)
    fallback_model_version: str = Field(default_factory=lambda: config.fallback_model_version)
    model_fallback_warning: Optional[str] = Field(default=None)
    visual_scan_targets: List[VisualScanTarget] = Field(default_factory=list)
    rules: List[SopRuleItem] = Field(default_factory=list)
    system_instruction: str = Field(default="")
    # Where the rules came from: "bundled_zero_gws" (no sheet configured), "master_sheet/<tab>" (live
    # read) or "cache@<UTC>/<tab>" (in-process last-known-good snapshot served after a transient failure).
    prompt_source: str = Field(default="")
    # M4 / Module 5: active country override profile (empty = global baseline rules).
    country_code: str = Field(default="")
    matched_country_folder: str = Field(default="")
    country_exempt_items: List[str] = Field(default_factory=list)
    country_disabled_rule_ids: List[str] = Field(default_factory=list)
    country_match_note: str = Field(default="")
    base_prompt_version: str = Field(default="")
    # v2.1: Tab0 switches and the external prompt pack this run uses (never serialised into job state).
    switches: RuntimeSwitches = Field(default_factory=RuntimeSwitches)
    system_prompt_version: str = Field(default=prompt_store.BUNDLED_VERSION)
    prompt_pack: Any = Field(default=None, exclude=True, repr=False)
    # Label of every matched Tab5 row, e.g. ["MY", "FRONTBAR"]; `zone_scoped` = one of them needs a folder keyword.
    country_zone_scoped: bool = Field(default=False)
    # The exemption text of the matched rows, repeated to the second check.
    country_override_md: str = Field(default="", exclude=True, repr=False)


TAB0_TITLE = "Tab0_Version_Control"
TAB2_SCHEDULED_TITLE = "Tab2_Scheduled_Jobs"
TAB3_EVAL_TITLE = "Tab3_Golden_Eval"
TAB4_SPOT_CHECK_TITLE = "Tab4_Spot_Check"
DEFAULT_PROMPT_TAB_TITLE = "Prompt_v1.0_Standard"
DEFAULT_SCHEDULE_TIMEZONE = "Asia/Singapore"

TAB0_ALIASES: tuple[str, ...] = (
    "Tab0_Version_Control",
    "Tab0_版本总控与回滚开关",
)
TAB2_ALIASES: tuple[str, ...] = (
    "Tab2_Scheduled_Jobs",
    "Tab2_定时巡检配置表",
    "Scheduled_Jobs",
    "定时巡检配置表",
)
TAB3_ALIASES: tuple[str, ...] = (
    "Tab3_Golden_Eval",
    "Tab3_黄金集评测工作台",
    "Golden_Eval",
    "黄金集评测工作台",
)
TAB4_ALIASES: tuple[str, ...] = (
    "Tab4_Spot_Check",
    "Tab4_专项测试表",
    "Spot_Check",
    "专项测试表",
)
PROMPT_STANDARD_ALIASES: tuple[str, ...] = (
    "Prompt_v1.0_Standard",
    "Prompt_v2.5_Standard",
    "Prompt_v2.5_V10全量17条标准版",
)
PROMPT_TAB_ALIASES: dict[str, str] = {
    "Prompt_v1.0_Standard": "Prompt_v2.5_V10全量17条标准版",
    "Prompt_v2.5_Standard": "Prompt_v2.5_V10全量17条标准版",
    "Prompt_v2.5_V10全量17条标准版": "Prompt_v1.0_Standard",
    "Prompt_v2.5_Archive_Baseline": "Prompt_v2.5_归档基准",
    "Prompt_v2.5_归档基准": "Prompt_v2.5_Archive_Baseline",
}
# M4 / Module 5 (F-09 / F-25): exact tab names only. NEVER match by a `Tab5` prefix: the legacy
# `Tab5_Portal_Links` tab of live Master Sheets must stay untouched.
TAB5_COUNTRY_OVERRIDES_TITLE = "Tab5_Country_Overrides"
TAB5_COUNTRY_OVERRIDES_ALIASES: tuple[str, ...] = (
    "Tab5_Country_Overrides",
    "Tab5_国家豁免配置表",
)
COUNTRY_OVERRIDE_HEADERS: tuple[str, ...] = (
    "Country_Code",       # Col A (0): e.g. "SG", "MY"
    "Folder_Keywords",    # Col B (1): comma-separated folder aliases ("singapore, singapor, sg, 新加坡")
    "Exempt_Items",       # Col C (2): comma-separated subset of {"MASK", "GLOVES"}
    "Disabled_Rule_IDs",  # Col D (3): comma-separated rule IDs disabled entirely ("A5, D2")
    "Extra_Prompt_Note",  # Col E (4): optional country note injected into the Step 3 override block
    "Enabled",            # Col F (5): "ENABLED" | "PAUSED" (auto-seeded sample rows are always PAUSED)
    # Col G (6), optional since v2.1: the row applies only below a folder with one of these words. Ignored
    # unless the header cell says so, so a remark column of an older Sheet never becomes a condition.
    "Zone_Keywords",
)
COUNTRY_ALL_CODE = "ALL"
DEFAULT_TAB5_SAMPLE_ROWS: tuple[tuple[str, ...], ...] = (
    (
        "SG",
        "singapore, singapor, sg, 新加坡",
        "MASK, GLOVES",
        "",
        "Singapore stores exempt routine mask & gloves; bare-hand ready-to-eat ingredient contact graded NORMAL under C1.",
        "PAUSED",
        "",
    ),
    (
        "MY",
        "malaysia, my, 马来西亚",
        "MASK, GLOVES",
        "",
        "Malaysia stores exempt routine mask & gloves; bare-hand ready-to-eat ingredient contact graded NORMAL under C1.",
        "PAUSED",
        "",
    ),
    (
        COUNTRY_ALL_CODE,
        "",
        "MASK",
        "",
        "",
        "PAUSED",
        "FrontBar, Front Bar, 前台",
    ),
)
TAB5_A1_RANGE = "A1:G200"


def _alias_candidates_for_tab(tab_name: str) -> list[str]:
    """Returns `[tab_name, ...fallback_aliases]` for transparent English/Chinese tab resolution."""
    cleaned = (tab_name or "").strip()
    if not cleaned:
        return []
    out: list[str] = [cleaned]
    for group in (
        TAB0_ALIASES,
        TAB2_ALIASES,
        TAB3_ALIASES,
        TAB4_ALIASES,
        PROMPT_STANDARD_ALIASES,
        TAB5_COUNTRY_OVERRIDES_ALIASES,
    ):
        if cleaned in group:
            for item in group:
                if item not in out:
                    out.append(item)
    mapped = PROMPT_TAB_ALIASES.get(cleaned)
    if mapped and mapped not in out:
        out.append(mapped)
    return out


def _populate_workbook_tab_aliases(tabs: dict[str, list[list[str]]]) -> dict[str, list[list[str]]]:
    """Populates both canonical English and legacy Chinese tab keys on an in-memory workbook dict."""
    for group in (
        TAB0_ALIASES,
        TAB2_ALIASES,
        TAB3_ALIASES,
        TAB4_ALIASES,
        PROMPT_STANDARD_ALIASES,
        TAB5_COUNTRY_OVERRIDES_ALIASES,
    ):
        present = next((t for t in group if t in tabs), None)
        if present is not None:
            for alias in group:
                tabs.setdefault(alias, tabs[present])
    for src, dst in list(PROMPT_TAB_ALIASES.items()):
        if src in tabs and dst not in tabs:
            tabs[dst] = tabs[src]
    return tabs


SCHEDULED_RULE_HEADERS: tuple[str, ...] = (
    "Rule_ID",
    "Rule_Name",
    "Root_Folder_URL",
    "Trigger_Hour_SGT",
    "Trigger_Minute_SGT",
    "Lookback_Days",
    "Supervisor_Email",
    "Enabled",
    "Last_Run_Status",
    "Max_Concurrent_Stores",
)
# M5 (design §5.1): Col J `Max_Concurrent_Stores` -- blank/missing = 10, valid integers 1..50.
DEFAULT_MAX_CONCURRENT_STORES = 10
MIN_MAX_CONCURRENT_STORES = 1
MAX_MAX_CONCURRENT_STORES = 50
LEGACY_UTC_SCHEDULED_RULE_HEADERS: tuple[str, ...] = (
    "Rule_ID",
    "Rule_Name",
    "Root_Folder_URL",
    "Trigger_Hour_UTC",
    "Trigger_Minute_UTC",
    "Lookback_Days",
    "Supervisor_Email",
    "Enabled",
    "Last_Run_Status",
)
LEGACY_SCHEDULED_RULE_HEADERS: tuple[str, ...] = (
    "Rule_ID",
    "Rule_Name",
    "Root_Folder_URL",
    "Trigger_Time",
    "Timezone",
    "Lookback_Hours",
    "Supervisor_Email",
    "Enabled",
    "Last_Run_Status",
)
VALID_TRIGGER_HOURS_SGT: tuple[str, ...] = tuple(f"{h:02d}" for h in range(24))
VALID_TRIGGER_MINUTES_SGT: tuple[str, ...] = ("00", "15", "30", "45")
VALID_TRIGGER_HOURS_UTC: tuple[str, ...] = VALID_TRIGGER_HOURS_SGT
VALID_TRIGGER_MINUTES_UTC: tuple[str, ...] = VALID_TRIGGER_MINUTES_SGT
VALID_LOOKBACK_DAYS_OPTIONS: tuple[str, ...] = ("0.5", "1", "2", "3", "4", "5", "6", "7")
VALID_LOOKBACK_DAYS_VALUES: frozenset[float] = frozenset({0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0})
VALID_ENABLED_DROPDOWN_OPTIONS: tuple[str, ...] = ("ENABLED", "PAUSED")
_VALID_SHEET_CACHE: dict[str, tuple[str, ...]] = {}

# Tab0 rows whose column B (`Active_Value`) may name a model. Column D (`Candidates`) is read on every row.
TAB0_MODEL_VALUE_KEYS: frozenset[str] = frozenset(
    {"Active_Model_Version", "Fallback_Model_Version", "Candidate_Models_Discovered"}
)
TAB0_MODEL_CANDIDATES_RANGE = "A1:D30"
_MODEL_CANDIDATE_RE = re.compile(r"^gemini-\d[\w.\-]*$", re.ASCII)
_TRAILING_PAREN_NOTE_RE = re.compile(r"(?:\s*[（(][^()（）]*[)）])+\s*$")


def collect_model_candidates_from_tab0(rows: Sequence[Sequence[str]]) -> list[str]:
    """Model names an operator may pick, read from `Tab0_Version_Control` (or legacy `Tab0_版本总控与回滚开关`) rows (`A1:D30`).

    Row layout: `Config_Key` | `Active_Value` | `Description` | `Candidates` (also supports legacy Chinese headers).
    Collects column B of the `Active_Model_Version` / `Fallback_Model_Version` /
    `Candidate_Models_Discovered` rows and column D of every row; each cell is split on `|`,
    every token loses surrounding whitespace and any trailing parenthetical note (`(...)` /
    `（...）`), and only tokens that look like a Gemini model id (`^gemini-\\d[\\w.\\-]*$`) are
    kept. Returns the ordered, de-duplicated list (first occurrence wins). Header rows, empty
    cells and non-model text (`AUTO_LATEST_FLASH`, notes, URLs) are ignored.
    """
    found: dict[str, None] = {}

    def _take(cell: object) -> None:
        for raw_token in str(cell or "").split("|"):
            token = _TRAILING_PAREN_NOTE_RE.sub("", raw_token.strip()).strip()
            if token and _MODEL_CANDIDATE_RE.match(token):
                found.setdefault(token, None)

    for row in rows or []:
        cells = [str(c) if c is not None else "" for c in row]
        key = cells[0].strip() if cells else ""
        if key in TAB0_MODEL_VALUE_KEYS and len(cells) > 1:
            _take(cells[1])
        if len(cells) > 3:
            _take(cells[3])
    return list(found)


def default_model_dropdown_options() -> list[str]:
    """The baseline model options every dropdown carries even when Tab0 names none."""
    return [config.fallback_model_version, "gemini-3-flash-preview", "gemini-2.5-flash"]


def model_dropdown_options(tab0_rows: Sequence[Sequence[str]]) -> list[str]:
    """Baseline options followed by the Tab0 candidates, de-duplicated in order."""
    return list(dict.fromkeys(default_model_dropdown_options() + collect_model_candidates_from_tab0(tab0_rows)))


class ScheduledAuditRule(BaseModel):
    """One row from `[Tab 2: Scheduled Jobs]` (`Tab2_Scheduled_Jobs`) in the Master SOP Sheet."""

    row_index: int = Field(ge=2, description="1-based row number in Tab2_Scheduled_Jobs")
    rule_id: str = Field(description="Unique schedule rule ID, e.g. SCHED-SG-01")
    rule_name: str = Field(default="", description="Human-readable rule name")
    root_folder_url: str = Field(description="Google Drive root folder URL/ID or gs:// prefix")
    root_folder_id: str = Field(description="Normalized Google Drive folder ID or gs:// prefix")
    trigger_time: str = Field(default="02:00", description="Daily trigger time in HH:MM (24h)")
    timezone: str = Field(
        default=DEFAULT_SCHEDULE_TIMEZONE,
        description="IANA timezone name (defaults to Asia/Singapore, UTC+8)",
    )
    lookback_days: float = Field(
        default=1.0, ge=0.01, le=30.0, description="Lookback window in days (0.5 to 7)"
    )
    lookback_hours: float = Field(default=24.0, ge=1.0, le=720.0)
    supervisor_email: str = Field(description="Supervisor email for DWD and Chat @-mention")
    enabled: bool = Field(default=True)
    last_run_status: str = Field(default="")
    max_concurrent_stores: int = Field(
        default=DEFAULT_MAX_CONCURRENT_STORES,
        ge=MIN_MAX_CONCURRENT_STORES,
        le=MAX_MAX_CONCURRENT_STORES,
        description="Tab2 Col J: per-rule cap on concurrently active stores (1..50, default 10)",
    )


class ScheduledRuleRowError(BaseModel):
    """Diagnostic record for an invalid row in `Tab2_Scheduled_Jobs` so the engine can write a loud error back to Column I (`Last_Run_Status`)."""

    row_index: int = Field(ge=2)
    rule_id: str = Field(default="")
    error_message: str
    previous_status: str = Field(default="")


EVAL_WORKBENCH_HEADERS: tuple[str, ...] = (
    "Eval_ID",
    "Eval_Name",
    "Prompt_Tab_Name",
    "Model_Version",
    "Golden_Videos_Folder_URL",
    "Human_Labels_Sheet_URL",
    "Results_Folder_URL",
    "Supervisor_Email",
    "Trigger_Action",
    "Last_Eval_Report",
)
LEGACY_EVAL_WORKBENCH_HEADERS: tuple[str, ...] = (
    "Eval_ID",
    "Eval_Name",
    "Prompt_Tab_Name",
    "Model_Version",
    "Golden_Sheet_URL",
    "Results_Folder_URL",
    "Supervisor_Email",
    "Trigger_Action",
    "Last_Eval_Report",
)
VALID_EVAL_TRIGGER_ACTIONS: tuple[str, ...] = (
    "IDLE",
    "START_EVAL",
    "RUNNING",
    "DONE",
    "FAILED",
)
DEFAULT_TAB3_SAMPLE_ROW: tuple[str, ...] = (
    "EVAL-EXAMPLE-01",
    "[Example] Golden Dataset Baseline Evaluation (Provide Golden Videos Folder, Human Labels Sheet, and Results Folder; set Trigger_Action to START_EVAL to run in background)",
    "Prompt_v1.0_Standard",
    "gemini-3.8-flash",
    "https://drive.google.com/drive/folders/1ExampleGoldenVideosFolderIdReplaceMe",
    "https://docs.google.com/spreadsheets/d/1ExampleGoldenSheetIdReplaceMe0000/edit",
    "https://drive.google.com/drive/folders/1ExampleEvalResultsFolderIdReplaceMe",
    "auditor@example.com",
    "IDLE",
    "Default example (Not started; select START_EVAL to execute automatically within 15 minutes)",
)

DEFAULT_TAB4_SAMPLE_ROW: tuple[str, ...] = (
    "B4",
    "B4 · Red-Edged Towel & 3-Color Towel Segregation (Param 3.1)",
    "[B] Ice Maker Weekly Deep Clean & Ice Handling (Week 2 Core Module)",
    "RED_LINE",
    "presence",
    "FALSE",
    (
        "When wiping the ice maker interior cavity, water distribution tube, water curtain, and white inner door liner, staff MUST use a **clean red-edged towel taken fresh from the dedicated labeled sanitizing bucket**:\n"
        "- 🔴 Towel not taken from the dedicated labeled sanitizing bucket (e.g., left on the sink rim, counter, machine top, or faucet and reused) → RED_LINE violation;\n"
        "- 🔴 Cross-using red, blue, and yellow color-coded towels (e.g., wiping the ice maker interior liner with a blue-edged bar towel or yellow-edged utensil towel) → RED_LINE violation."
    ),
    "Clean red-edged towel taken directly from the dedicated labeled sanitizing bucket used to wipe the ice maker interior; 3-color towels strictly segregated by zone",
    "Towel not taken from the dedicated sanitizing bucket (reused from counter/sink rim) or red/blue/yellow towels cross-used across zones",
    "0",
)

class ScheduledEvalRule(BaseModel):
    """One row from `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`) in the Master SOP Sheet."""

    row_index: int = Field(ge=2, description="1-based row number in Tab3_Golden_Eval")
    eval_id: str = Field(description="Unique evaluation ID, e.g. EVAL-01")
    eval_name: str = Field(default="", description="Human-readable evaluation name")
    prompt_tab_name: str = Field(description="Target Prompt_* tab in Master Sheet to evaluate")
    model_version: str = Field(description="Target Gemini model version to evaluate")
    golden_videos_folder_url: str = Field(
        default="", description="Dedicated Google Drive folder URL/ID containing golden dataset videos"
    )
    golden_videos_folder_id: str = Field(
        default="", description="Normalized Google Drive folder ID containing golden dataset videos"
    )
    human_labels_sheet_url: str = Field(
        default="", description="Human annotation Google Sheet URL/ID or gs://.../*.jsonl"
    )
    golden_sheet_url: str = Field(description="Golden Set Google Sheet URL/ID or gs://.../*.jsonl")
    golden_source_id: str = Field(description="Normalized Golden Sheet ID or gs://.../*.jsonl URI")
    results_folder_url: str = Field(default="", description="Optional Drive folder URL/ID for report Sheets")
    results_folder_id: str = Field(default="", description="Normalized Drive folder ID for report Sheets")
    supervisor_email: str = Field(description="Supervisor email for DWD and Chat @-mention")
    trigger_action: str = Field(default="IDLE", description="IDLE, START_EVAL, RUNNING, DONE, or FAILED")
    last_eval_report: str = Field(default="")


class ScheduledEvalRowError(BaseModel):
    """Diagnostic record for an invalid row in `Tab3_Golden_Eval`."""

    row_index: int = Field(ge=2)
    eval_id: str = Field(default="")
    trigger_action: str = Field(default="IDLE")
    error_message: str
    previous_status: str = Field(default="")
    previous_report: str = Field(default="")

    @model_validator(mode="after")
    def _sync_previous_fields(self) -> "ScheduledEvalRowError":
        if self.previous_status and not self.previous_report:
            self.previous_report = self.previous_status
        elif self.previous_report and not self.previous_status:
            self.previous_status = self.previous_report
        return self


# Factory copies of the two rule surfaces; the texts live in `cctv_audit/prompts/default/` (see prompt_store).
DEFAULT_VISUAL_SCAN_TARGETS: List[VisualScanTarget] = [
    VisualScanTarget(**item) for item in bundled_pack().data(prompt_store.VISUAL_SCAN_TARGETS)
]


# 24 SOP sections: the 23 verbatim ones from Percy's canonical CHAGEE_CCTV_Cloud_Auditor_Prompt_v1.0,
# plus C8 (customer SOP 6.2 Automated Tea Maker Machine, "Filter Tea into an Ice-Prepared Container").
DEFAULT_CHAGEE_V25_RULES: List[SopRuleItem] = [
    SopRuleItem(**item) for item in bundled_pack().data(prompt_store.SOP_RULES)
]


def load_bundled_rules() -> List[SopRuleItem]:
    """The built-in SOP rules, used only when no Master SOP Sheet is configured (Zero-GWS)."""
    return [r.model_copy(deep=True) for r in DEFAULT_CHAGEE_V25_RULES]


def scan_targets_of(pack: PromptPack) -> List[VisualScanTarget]:
    return [VisualScanTarget(**item) for item in pack.data(prompt_store.VISUAL_SCAN_TARGETS)]


def load_rules_from_yaml(yaml_path: Optional[Path] = None) -> tuple[List[VisualScanTarget], List[SopRuleItem]]:
    """(visual scan targets, bundled SOP rules). `yaml_path` replaces only the `visual_scan` list."""
    scan_targets = list(DEFAULT_VISUAL_SCAN_TARGETS)
    if yaml_path is not None and yaml_path.exists():
        try:
            raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
            loaded_scans = [
                VisualScanTarget(subject=entry["subject"], question=entry["question"])
                for entry in raw.get("visual_scan", [])
                if "subject" in entry and "question" in entry
            ]
            if loaded_scans:
                scan_targets = loaded_scans
        except Exception as exc:
            logger.warning("Failed to read visual_scan from %s (%s); using defaults.", yaml_path, exc)
    return scan_targets, load_bundled_rules()


DEFAULT_LAYER1_TEMPLATE: str = bundled_pack().text(prompt_store.SYSTEM_PROMPT)

SHEET_RULE_HEADER: List[str] = [
    "rule_id",
    "name",
    "category",
    "severity",
    "detection_type",
    "requires_full_context",
    "check_instruction",
    "pass_criteria",
    "fail_criteria",
    "merge_window_sec",
]

SHEET_RULE_LAST_COL = "J"
SHEET_RULE_READ_RANGE = "A1:J100"
MAX_MERGE_WINDOW_SEC = 3600


def rules_to_sheet_rows(rules: List[SopRuleItem]) -> List[List[str]]:
    """Serializes `SopRuleItem` list to 10-column Google Sheet rows (`A1:J25`, including header row).

    Column J (`merge_window_sec`) is optional on read: legacy 9-column tabs still load with 0.
    """
    rows: List[List[str]] = [list(SHEET_RULE_HEADER)]
    for r in rules:
        rows.append(
            [
                r.rule_id,
                r.name,
                r.category,
                r.severity,
                r.detection_type,
                "TRUE" if r.requires_full_context else "FALSE",
                r.check_instruction,
                r.pass_criteria,
                r.fail_criteria,
                str(int(r.merge_window_sec)),
            ]
        )
    return rows


def _parse_merge_window_cell(raw: object, rule_id: str = "") -> int:
    """Parses optional Col J (`merge_window_sec`); blank/malformed -> 0, clamped to [0, 3600]. Never raises."""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return 0
    try:
        number = float(text)
        if not math.isfinite(number):
            raise ValueError("non-finite")
        value = int(number)
    except (TypeError, ValueError, OverflowError):
        logger.warning("Rule %s: invalid merge_window_sec %r in Col J; falling back to 0.", rule_id, text)
        return 0
    if value < 0:
        logger.warning("Rule %s: negative merge_window_sec %r in Col J; falling back to 0.", rule_id, text)
        return 0
    if value > MAX_MERGE_WINDOW_SEC:
        logger.warning("Rule %s: merge_window_sec %r exceeds %d; clamping.", rule_id, text, MAX_MERGE_WINDOW_SEC)
        return MAX_MERGE_WINDOW_SEC
    return value


def parse_rules_from_sheet_rows(rows: List[List[str]]) -> List[SopRuleItem]:
    """Parses 9- or 10-column Google Sheet rows (`A1:J100`, skipping header row) into `SopRuleItem` list.
    Column J (`merge_window_sec`) is optional: missing/blank/malformed -> 0 (never fails the tab load).
    Accepts both English headers (`rule_id`, `Rule_ID`, ...) and legacy Chinese headers (`规则编号`, ...).
    """
    if not rows:
        return []
    first_cell = str(rows[0][0]).strip().lower() if rows[0] else ""
    start_idx = (
        1
        if first_cell in {"rule_id", "规则编号", "规则id", "id"}
        or len(rows) > 1
        and first_cell.startswith("rule")
        else 1
    )
    if len(rows) <= start_idx:
        return []
    rules: List[SopRuleItem] = []
    for row in rows[start_idx:]:
        if not row or not str(row[0]).strip():
            continue
        padded = [str(c) if c is not None else "" for c in row] + [""] * max(0, 10 - len(row))
        rules.append(
            SopRuleItem(
                rule_id=padded[0].strip(),
                name=padded[1].strip() or padded[0].strip(),
                category=padded[2].strip() or "SOP",
                severity=padded[3].strip() or "RED_LINE",
                detection_type=padded[4].strip() or "presence",
                requires_full_context=padded[5].strip().upper() in {"TRUE", "1", "YES", "是"},
                check_instruction=padded[6].strip(),
                pass_criteria=padded[7].strip(),
                fail_criteria=padded[8].strip(),
                merge_window_sec=_parse_merge_window_cell(padded[9], padded[0].strip()),
            )
        )
    return rules


parse_sop_rules_from_rows = parse_rules_from_sheet_rows


def _render_visual_scan_targets_md(
    visual_scan_targets: Optional[List[VisualScanTarget]] = None,
) -> str:
    targets = visual_scan_targets if visual_scan_targets is not None else DEFAULT_VISUAL_SCAN_TARGETS
    return "\n".join(f"- **{t.subject}**: {t.question}" for t in targets)


def _face_contacts_wanted(switches: RuntimeSwitches, rules: Sequence[SopRuleItem]) -> bool:
    from types import SimpleNamespace

    from .agentic_auditor import face_contacts_wanted  # lazy: agentic_auditor imports this module

    return face_contacts_wanted(SimpleNamespace(switches=switches, rules=rules))


def _join_warnings(*parts: Optional[str]) -> Optional[str]:
    return " | ".join(p for p in parts if p) or None


def render_v25_system_instruction(
    prompt_version: str,
    rules: List[SopRuleItem],
    visual_scan_targets: Optional[List[VisualScanTarget]] = None,
    layer1_template: Optional[str] = None,
    is_spot_check: bool = False,
    country_override_md: str = "",
    pack: Optional[PromptPack] = None,
    face_contacts: bool = False,
) -> str:
    """Renders the canonical `CHAGEE_CCTV_Cloud_Auditor_Prompt_v1.0` with dynamic Sheet rules.

    `country_override_md` (M4) is injected verbatim at the very top of `# Step 3: SOP Checklist`.
    """
    grouped_blocks: List[str] = []
    current_category = None
    for r in rules:
        if r.category != current_category:
            current_category = r.category
            grouped_blocks.append(f"\n## {current_category}\n")
            if "[C]" in current_category or "【C】" in current_category:
                grouped_blocks.append(
                    "> Every item below must be explicitly evaluated as compliant or reported as a specific violation; **never omit any item**.\n"
                )
        grouped_blocks.append(f"### {r.name}\n{r.check_instruction}\n")

    spot_check_scope_lock_md = ""
    if is_spot_check or (prompt_version or "").strip() in TAB4_ALIASES:
        allowed_ids = ", ".join(f"`{r.rule_id}`" for r in rules if r.rule_id) or "`NONE`"
        spot_check_scope_lock_md = fill(
            (pack or bundled_pack()).text(prompt_store.SPOT_CHECK_SCOPE_LOCK),
            tab_title=TAB4_SPOT_CHECK_TITLE,
            rule_count=len(rules),
            allowed_ids=allowed_ids,
        )
        grouped_blocks.insert(0, spot_check_scope_lock_md)

    if (country_override_md or "").strip():
        grouped_blocks.insert(0, country_override_md.strip() + "\n")

    step3_checklist_md = "\n".join(grouped_blocks).strip()
    visual_scan_md = _render_visual_scan_targets_md(visual_scan_targets)
    tpl = layer1_template if layer1_template is not None else (pack or bundled_pack()).text(prompt_store.SYSTEM_PROMPT)
    has_step3_ph = "{step3_checklist_md}" in tpl
    has_matrix_ph = "{dynamic_sop_Evaluation_matrix}" in tpl
    if "{prompt_version}" not in tpl and not has_matrix_ph:
        raise ValueError(
            "layer1_template must contain {prompt_version} placeholder"
        )
    if not has_step3_ph and not has_matrix_ph:
        raise ValueError(
            "layer1_template must contain {step3_checklist_md} or {dynamic_sop_Evaluation_matrix} placeholder"
        )

    face_md = (pack or bundled_pack()).text(prompt_store.FACE_CONTACTS) if face_contacts else ""
    if face_md and "{face_contacts}" not in tpl:
        tpl = f"{tpl.rstrip()}\n\n{{face_contacts}}"
    rendered = tpl.replace("{face_contacts}", face_md).replace("{prompt_version}", prompt_version).replace(
        "{visual_scan_targets}", visual_scan_md
    ).replace("{spot_check_scope_lock_md}", spot_check_scope_lock_md)
    if has_step3_ph and has_matrix_ph:
        rendered = rendered.replace("{step3_checklist_md}", step3_checklist_md).replace(
            "{dynamic_sop_Evaluation_matrix}", ""
        )
    elif has_step3_ph:
        rendered = rendered.replace("{step3_checklist_md}", step3_checklist_md)
    else:
        rendered = rendered.replace("{dynamic_sop_Evaluation_matrix}", step3_checklist_md)
    return rendered


# ───────────────────────── M4 / Module 5: `Tab5_Country_Overrides` ─────────────────────────
VALID_COUNTRY_EXEMPT_ITEMS: frozenset[str] = frozenset({"MASK", "GLOVES"})
_COUNTRY_EXEMPT_ITEM_ALIASES: dict[str, str] = {
    "MASK": "MASK",
    "MASKS": "MASK",
    "口罩": "MASK",
    "GLOVES": "GLOVES",
    "GLOVE": "GLOVES",
    "手套": "GLOVES",
}
_COUNTRY_ENABLED_TOKENS = frozenset({"ENABLED", "TRUE"})
_LIST_SPLIT_RE = re.compile(r"[,，;；、\n]+")
# In-process last-known-good country profiles per SOP source: (monotonic_ts, profiles). Same 1800s TTL
# and in-memory-only policy as `_LAST_KNOWN_GOOD_CONFIG_CACHE` (F-19).
_COUNTRY_OVERRIDES_LKG_CACHE: dict[str, tuple[float, list["CountryOverrideProfile"]]] = {}


class CountryOverrideProfile(BaseModel):
    """One `Tab5_Country_Overrides` row (design §4.1), or several matching rows merged into one."""

    row_index: int = Field(default=2, ge=2)
    country_code: str = Field(..., min_length=2, max_length=64)
    folder_keywords: tuple[str, ...] = Field(default_factory=tuple)
    exempt_items: frozenset[str] = Field(default_factory=frozenset)  # subset of {"MASK", "GLOVES"}
    disabled_rule_ids: frozenset[str] = Field(default_factory=frozenset)
    extra_prompt_note: str = Field(default="")
    enabled: bool = Field(default=False)
    # Non-empty: the row applies only below a folder carrying one of these words (e.g. `FrontBar`).
    zone_keywords: tuple[str, ...] = Field(default_factory=tuple)
    # True when the row (or one of the merged rows) is limited to such a folder.
    zone_scoped: bool = Field(default=False)


def _split_cell_list(raw: object) -> list[str]:
    out: list[str] = []
    for part in _LIST_SPLIT_RE.split(str(raw or "")):
        token = part.strip()
        if token and token not in out:
            out.append(token)
    return out


def parse_country_overrides_with_diagnostics(
    rows: Sequence[Sequence[object]],
) -> tuple[List[CountryOverrideProfile], List[str]]:
    """Parses `Tab5_Country_Overrides` rows (header optional) into `(profiles, warnings)`.

    `Country_Code` is `.strip().upper()`-ed; unknown `Exempt_Items` tokens are warned about and ignored
    (never fail the whole tab); only `ENABLED` / `TRUE` activates a row. A repeated country code keeps
    the first row only, unless the rows name different `Zone_Keywords`. `ALL` = every country (needs a
    zone); a zone row may leave Folder_Keywords empty to reuse those of the country's own row.
    """
    profiles: List[CountryOverrideProfile] = []
    warnings: List[str] = []
    if not rows:
        return profiles, warnings
    start = 0
    first = [str(c or "").strip().casefold() for c in (rows[0] or [])]
    if first and first[0] in {"country_code", "country", "国家代码", "国家"}:
        start = 1
    has_zone_col = start == 1 and len(first) > 6 and first[6] in {"zone_keywords", "区域关键词"}
    keywords_of: dict[str, tuple[str, ...]] = {}
    for r in rows[start:]:
        cells = [str(c if c is not None else "").strip() for c in (r or [])]
        if len(cells) > 1 and cells[0] and _split_cell_list(cells[1]):
            keywords_of.setdefault(cells[0].upper(), tuple(_split_cell_list(cells[1])))
    seen: set[tuple[str, frozenset[str]]] = set()
    for idx in range(start, len(rows)):
        row = [str(c if c is not None else "") for c in (rows[idx] or [])]
        row += [""] * max(0, len(COUNTRY_OVERRIDE_HEADERS) - len(row))
        sheet_row = idx + 1
        code = row[0].strip().upper()
        if not code:
            continue
        if code != "*" and not (2 <= len(code) <= 16):
            warnings.append(f"Tab5 row {sheet_row}: invalid Country_Code {row[0]!r} (2-16 characters); row ignored")
            continue
        if code in ("*", "全部", "所有"):
            code = COUNTRY_ALL_CODE
        zones = tuple(_split_cell_list(row[6])) if has_zone_col else ()
        row_key = (code, frozenset(_zone_word(z) for z in zones))
        if row_key in seen:
            warnings.append(f"Tab5 row {sheet_row}: duplicate Country_Code {code!r}; only the first row is used")
            continue
        exempt: set[str] = set()
        for token in _split_cell_list(row[2]):
            canon = _COUNTRY_EXEMPT_ITEM_ALIASES.get(token.strip().upper())
            if canon is None:
                warnings.append(
                    f"Tab5 row {sheet_row} ({code}): unknown Exempt_Items token {token!r} ignored "
                    f"(allowed: MASK, GLOVES)"
                )
                continue
            exempt.add(canon)
        disabled = {
            t.split()[0].strip().upper() for t in _split_cell_list(row[3]) if t.split()
        }
        enabled = row[5].strip().upper() in _COUNTRY_ENABLED_TOKENS
        keywords = tuple(_split_cell_list(row[1])) or (keywords_of.get(code, ()) if zones else ())
        if enabled and code == COUNTRY_ALL_CODE and not zones:
            warnings.append(f"Tab5 row {sheet_row} (ALL): needs Zone_Keywords (e.g. FrontBar); row ignored")
            continue
        elif enabled and code != COUNTRY_ALL_CODE and not keywords:
            warnings.append(f"Tab5 row {sheet_row} ({code}): ENABLED without Folder_Keywords can never match")
        seen.add(row_key)
        profiles.append(
            CountryOverrideProfile(
                row_index=max(2, sheet_row),
                country_code=code,
                folder_keywords=keywords,
                exempt_items=frozenset(exempt),
                disabled_rule_ids=frozenset(disabled),
                extra_prompt_note=row[4].strip(),
                enabled=enabled,
                zone_keywords=zones,
                zone_scoped=bool(zones),
            )
        )
    for w in warnings:
        logger.warning(w)
    return profiles, warnings


def parse_country_overrides(rows: Sequence[Sequence[object]]) -> List[CountryOverrideProfile]:
    profiles, _ = parse_country_overrides_with_diagnostics(rows)
    return profiles


_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# C1-1(a): Google Drive built-in English container names never denote a country ("My Drive" != MY).
_DRIVE_BUILTIN_CONTAINERS = frozenset(
    {"my drive", "shared drives", "shared with me", "computers", "my videos", "my files", "my documents"}
)
# C1-1(c): 2-letter country codes that collide with common English words: a strict match needs the
# whole segment to equal the code or an independent ALL-CAPS token in the raw segment.
_AMBIGUOUS_2CHAR_CODES = frozenset({"my", "in", "id", "us", "it", "at", "be", "no", "or", "to"})


def _segment_matches_keyword(raw_seg: str, raw_kw: str, *, allow_lowercase_ambiguous: bool = False) -> bool:
    """Unicode/CJK token-bounded folder-segment vs keyword matcher (design §4.2, R13-M-06 / R2-L-07)."""
    nfkc_raw_seg = unicodedata.normalize("NFKC", raw_seg or "").strip()
    norm_seg = nfkc_raw_seg.casefold()
    if not norm_seg or norm_seg in _DRIVE_BUILTIN_CONTAINERS:
        return False
    kw = unicodedata.normalize("NFKC", raw_kw or "").casefold().strip()
    if not kw:
        return False
    compact_seg = re.sub(r"[\W_]+", "", norm_seg, flags=re.UNICODE)
    if _HAS_CJK_RE.search(kw):
        compact_kw = re.sub(r"[\W_]+", "", kw, flags=re.UNICODE)
        if not compact_kw:
            return False
        if compact_kw == compact_seg:
            return True
        # R2-L-07: a 2-character CJK short name (e.g. "大马") must sit on a non-Han boundary, so it never
        # hits "大马路店"; only >=3-character CJK names may match inside a segment.
        if len(compact_kw) == 2:
            return bool(
                re.search(rf"(?<![\u4e00-\u9fff]){re.escape(compact_kw)}(?![\u4e00-\u9fff])", norm_seg)
            )
        return len(compact_kw) >= 3 and (compact_kw in norm_seg)
    # C1-1(b): Latin/digit tokens split "SG门店" -> ["sg"], keep "design_sg2" -> ["design", "sg2"].
    kw_tokens = re.findall(r"[a-z0-9]+", kw)
    if not kw_tokens:
        return False
    seg_tokens = re.findall(r"[a-z0-9]+", norm_seg)
    k = len(kw_tokens)
    if k > 1:
        ascii_kw = "".join(kw_tokens)
        return ascii_kw == compact_seg or any(
            seg_tokens[i : i + k] == kw_tokens for i in range(len(seg_tokens) - k + 1)
        )
    ascii_kw = kw_tokens[0]
    if ascii_kw in _AMBIGUOUS_2CHAR_CODES and not allow_lowercase_ambiguous:
        if compact_seg == ascii_kw:
            return True
        return (ascii_kw in seg_tokens) and bool(
            re.search(rf"(?<![A-Za-z]){re.escape(ascii_kw.upper())}(?![A-Za-z])", nfkc_raw_seg)
        )
    return ascii_kw == compact_seg or (ascii_kw in seg_tokens)


def resolve_country_override(
    ancestor_names: Sequence[str],
    profiles: Sequence[CountryOverrideProfile],
) -> tuple[Optional[CountryOverrideProfile], str]:
    """Walks `ancestor_names` from the leaf store folder up to the root (nearest ancestor wins).

    Returns `(profile, matched_segment)`, `(None, "")` when nothing matches, or
    `(None, "CONFLICT_DEFAULT:<CC1>,<CC2>")` when one segment names two enabled countries (F-09).
    Picks the country only; `resolve_overrides` adds the zone rows.
    """
    enabled = [p for p in profiles if p.enabled and p.country_code != COUNTRY_ALL_CODE]
    if not enabled:
        return (None, "")
    by_cc = {p.country_code: p for p in enabled}
    for raw_seg in ancestor_names:
        norm_seg = unicodedata.normalize("NFKC", raw_seg or "").casefold().strip()
        if not norm_seg or norm_seg in _DRIVE_BUILTIN_CONTAINERS:
            continue
        strict_hits = {
            p.country_code
            for p in enabled
            if any(_segment_matches_keyword(raw_seg, kw) for kw in p.folder_keywords)
        }
        if not strict_hits:
            continue
        all_seg_hits = sorted(
            {
                p.country_code
                for p in enabled
                if p.country_code in strict_hits
                or any(
                    _segment_matches_keyword(raw_seg, kw, allow_lowercase_ambiguous=True)
                    for kw in p.folder_keywords
                )
            }
        )
        if len(all_seg_hits) >= 2:
            logger.warning(
                "Country override conflict in folder segment %r (%s); falling back to global baseline rules",
                raw_seg,
                ",".join(all_seg_hits),
            )
            return (None, f"CONFLICT_DEFAULT:{','.join(all_seg_hits)}")
        winner = by_cc[next(iter(strict_hits))]
        return (winner, raw_seg)
    return (None, "")


def _zone_word(text: str) -> str:
    """`Front Bar` / `front_bar` / `FrontBar` -> `frontbar`."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or "").casefold(), flags=re.UNICODE)


def _segment_matches_zone(raw_seg: str, raw_kw: str) -> bool:
    """Whether a folder name carries the zone word, however it is written: `KL01_FrontBar`, `Front Bar 2`,
    `吉隆坡1店前台`. Latin words must match whole words (`FrontBarrier` is not `FrontBar`); a Chinese word
    must end the name part it is in (`前台后厨` is not `前台`)."""
    word = _zone_word(raw_kw)
    seg = unicodedata.normalize("NFKC", raw_seg or "")
    if not word:
        return False
    if _HAS_CJK_RE.search(word):
        return bool(re.search(rf"{re.escape(word)}(?![\u4e00-\u9fff])", re.sub(r"[\s_\-]+", " ", seg.casefold())))
    # `KL01FrontBar` -> KL, 01, Front, Bar; a run of neighbouring words must spell the zone word.
    parts = [w.casefold() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", seg)]
    return any(
        "".join(parts[i:j]) == word for i in range(len(parts)) for j in range(i + 1, min(len(parts), i + 6) + 1)
    )


def resolve_overrides(
    ancestor_names: Sequence[str],
    profiles: Sequence[CountryOverrideProfile],
) -> tuple[Optional[CountryOverrideProfile], str, str]:
    """Every enabled Tab5 row that applies to one store folder, merged: `(profile, matched, note)`.

    The country is picked as before (`resolve_country_override`). Its own row applies, and so does each
    zone row of that country or of `ALL` whose zone word is in the store folder or a folder above it.
    Exemptions only add up; no row can take one away. Two countries in one folder name: no country row
    applies (note `CONFLICT_DEFAULT:...`), but `ALL` zone rows still do. One plain country row is
    returned unchanged.
    """
    country, segment = resolve_country_override(ancestor_names, profiles)
    note = "" if country is not None else segment
    code = country.country_code if country is not None else ""
    hits: List[tuple[CountryOverrideProfile, str]] = []
    for p in profiles:
        if not p.enabled or p.country_code not in (code, COUNTRY_ALL_CODE):
            continue
        # A row that names folders applies only below them, also when another row of the same country matched.
        if p.folder_keywords and not any(_segment_matches_keyword(s, kw) for s in ancestor_names for kw in p.folder_keywords):
            continue
        if not p.zone_keywords:
            if p.country_code != COUNTRY_ALL_CODE:
                hits.append((p, segment))
            continue
        zone_seg = next(
            (seg for seg in ancestor_names if any(_segment_matches_zone(seg, z) for z in p.zone_keywords)), ""
        )
        if zone_seg:
            hits.append((p, zone_seg))
    if not hits:
        return None, "", note
    if len(hits) == 1 and not hits[0][0].zone_scoped:
        return hits[0][0], segment, note
    labels = [code] if code else []
    labels += [_zone_word(p.zone_keywords[0]).upper() for p, _seg in hits if p.zone_scoped]
    folders = ([segment] if code else []) + [seg for _p, seg in hits]
    notes = [p.extra_prompt_note for p, _seg in hits if p.extra_prompt_note]
    merged = CountryOverrideProfile(
        row_index=hits[0][0].row_index,
        country_code="+".join(dict.fromkeys(labels))[:64],
        exempt_items=frozenset().union(*(p.exempt_items for p, _seg in hits)),
        disabled_rule_ids=frozenset().union(*(p.disabled_rule_ids for p, _seg in hits)),
        extra_prompt_note=" ".join(dict.fromkeys(notes)),
        enabled=True,
        zone_scoped=any(p.zone_scoped for p, _seg in hits),
    )
    return merged, " / ".join(dict.fromkeys(folders)), note


def gcs_uri_ancestor_names(uri: str) -> List[str]:
    """`gs://bucket/a/b/store` -> `["store", "b", "a"]` (leaf first; the bucket name is never a segment)."""
    raw = (uri or "").strip()
    if raw[:5].lower() != "gs://":
        return []
    path = raw[5:].split("#", 1)[0].split("?", 1)[0]
    parts = [p for p in path.split("/") if p.strip()]
    if len(parts) <= 1:
        return []
    segs = parts[1:]
    if segs and re.search(r"\.(mp4|mov|avi|mkv|m4v|ts|flv|webm)$", segs[-1], re.IGNORECASE):
        segs = segs[:-1]
    return list(reversed(segs))


def _country_rule_key(rule_id: str) -> str:
    parts = (rule_id or "").split()
    return parts[0].upper() if parts else ""


def _override_scope(profile: CountryOverrideProfile) -> str:
    """Wording of the exemption scope: a country, or a folder such as the front bar of one store."""
    return "this store folder" if profile.zone_scoped else "this country"


def _country_override_block_md(
    profile: CountryOverrideProfile, matched_folder: str = "", pack: Optional[PromptPack] = None
) -> str:
    t = (pack or bundled_pack()).data(prompt_store.OVERRIDE_BLOCK)
    who = {"profile": profile.country_code, "scope": _override_scope(profile)}
    lines = [
        fill(t["header"], **who),
        fill(t["intro"], **who)
        + (fill(t["intro_folder"], folder=matched_folder, **who) if matched_folder else "")
        + fill(t["intro_end"], **who),
    ]
    if "MASK" in profile.exempt_items:
        lines.append(fill(t["mask"], **who))
    if "GLOVES" in profile.exempt_items:
        lines.append(fill(t["gloves"], **who))
        lines.append(fill(t["bare_hand"], **who))
    lines.append(fill(t["never_exempted"], **who))
    if profile.disabled_rule_ids:
        ids = ", ".join(f"`{r}`" for r in sorted(profile.disabled_rule_ids))
        lines.append(fill(t["disabled_rules"], rule_ids=ids, **who))
    if profile.extra_prompt_note:
        lines.append(fill(t["note"], note=profile.extra_prompt_note, **who))
    return "\n".join(lines) + "\n"


def _country_adjusted_scan_targets(
    targets: Sequence[VisualScanTarget], profile: CountryOverrideProfile, pack: Optional[PromptPack] = None
) -> List[VisualScanTarget]:
    t = (pack or bundled_pack()).data(prompt_store.OVERRIDE_BLOCK)
    who = {"profile": profile.country_code, "scope": _override_scope(profile)}
    out: List[VisualScanTarget] = []
    for target in targets:
        q = target.question
        if "MASK" in profile.exempt_items and "mask" in q.lower():
            q = q + fill(t["scan_mask"], **who)
        if "GLOVES" in profile.exempt_items and "glove" in target.subject.lower():
            q = q + fill(t["scan_gloves"], **who)
        out.append(target.model_copy(update={"question": q}))
    return out


def apply_country_override_to_prompt_config(
    base_cfg: PromptModelConfig,
    profile: Optional[CountryOverrideProfile],
    *,
    matched_folder: str = "",
    match_note: str = "",
) -> PromptModelConfig:
    """Pure function: base config + active country profile -> per-store config (design §4.3).

    Removes `disabled_rule_ids` (and pure `A4` under `GLOVES`), annotates the scan targets, injects the
    `## [Active Country SOP Override Profile: {CC}]` block at the top of Step 3, and stamps the version
    as `{base_version}+{CC}`. `profile=None` returns the base config (with `match_note` recorded).
    """
    base_version = base_cfg.base_prompt_version or base_cfg.active_prompt_version
    if profile is None:
        return base_cfg.model_copy(
            update={"country_match_note": match_note or base_cfg.country_match_note}
        )
    removed = set(profile.disabled_rule_ids)
    if "GLOVES" in profile.exempt_items:
        removed.add("A4")
    rules = [r for r in base_cfg.rules if _country_rule_key(r.rule_id) not in removed]
    if not rules:
        rules = list(base_cfg.rules)
    pack = base_cfg.prompt_pack or bundled_pack()
    targets = _country_adjusted_scan_targets(
        base_cfg.visual_scan_targets or DEFAULT_VISUAL_SCAN_TARGETS, profile, pack
    )
    override_md = _country_override_block_md(profile, matched_folder, pack)
    sys_instruction = render_v25_system_instruction(
        f"{base_version}+{profile.country_code}",
        rules,
        visual_scan_targets=targets,
        country_override_md=override_md,
        pack=pack,
        face_contacts=_face_contacts_wanted(base_cfg.switches, rules),
    )
    return base_cfg.model_copy(
        update={
            "active_prompt_version": f"{base_version}+{profile.country_code}",
            "base_prompt_version": base_version,
            "rules": rules,
            "visual_scan_targets": targets,
            "system_instruction": sys_instruction,
            "country_code": profile.country_code,
            "matched_country_folder": matched_folder,
            "country_exempt_items": sorted(profile.exempt_items),
            "country_disabled_rule_ids": sorted(profile.disabled_rule_ids),
            "country_match_note": match_note,
            "country_zone_scoped": profile.zone_scoped,
            "country_override_md": override_md,
        }
    )


def apply_country_override_to_findings(findings: Sequence[Any], profile: Any) -> List[Any]:
    """Post-inference structured country filter (thin wrapper over `agentic_auditor`, lazy import)."""
    from .agentic_auditor import apply_country_override_to_findings as _impl

    return _impl(findings, profile)


_TRIGGER_TIME_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")
_DRIVE_FOLDER_ID_RE = re.compile(r"/folders/([a-zA-Z0-9_-]+)")
_RAW_DRIVE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{10,}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TRUTHY_ENABLED_TOKENS = frozenset({"TRUE", "ENABLED", "YES", "1", "ON", "启用", "Y"})
_FALSY_ENABLED_TOKENS = frozenset(
    {"FALSE", "PAUSED", "DISABLED", "NO", "0", "OFF", "暂停", "禁用", "N", ""}
)


def _extract_scheduled_folder_id(raw_url: str) -> str:
    from .link_text import strip_invisible_chars

    # Drop invisible characters a copy-paste may carry into the cell (they would split the ID).
    # Sheets never Markdown-escapes, so backslashes are left untouched here.
    text = strip_invisible_chars(raw_url or "").strip()
    if not text or "/file/d/" in text:
        return ""
    from .gcs_gateway import normalize_gcs_target

    try:
        gcs_uri = normalize_gcs_target(text)
    except ValueError:
        gcs_uri = None
    if gcs_uri:
        return gcs_uri
    m = _DRIVE_FOLDER_ID_RE.search(text)
    if m:
        return m.group(1)
    if _RAW_DRIVE_ID_RE.match(text):
        return text
    return ""


def _is_legacy_tab2_header(header_row: List[str]) -> bool:
    if not header_row:
        return False
    col3 = str(header_row[3]).strip().lower() if len(header_row) > 3 else ""
    col5 = str(header_row[5]).strip().lower() if len(header_row) > 5 else ""
    return col3 in ("trigger_time", "触发时间") or col5 in ("lookback_hours", "回溯小时数")


def parse_scheduled_rules_with_diagnostics(
    rows: List[List[str]],
) -> tuple[List[ScheduledAuditRule], List[ScheduledRuleRowError]]:
    """Parses `[Tab 2: Scheduled Jobs]` (`Tab2_Scheduled_Jobs` or legacy `Tab2_定时巡检配置表`) rows into `(valid_rules, row_errors)`.

    Supports both:
    - The simplified UTC schema (`Trigger_Hour_UTC`, `Trigger_Minute_UTC`, `Lookback_Days`,
      with default `Asia/Singapore` (SGT) timezone, hours `00`–`23`, minutes `00`/`15`/`30`/`45`, and
      lookback days `0.5` or `1`–`7` converted to `lookback_hours = days * 24.0`).
    - The legacy schema (`Trigger_Time`, `Timezone`, `Lookback_Hours`) for backward compatibility.
    """
    from zoneinfo import ZoneInfo

    if not rows or len(rows) < 2:
        return [], []
    is_legacy = _is_legacy_tab2_header(rows[0])
    # Upgrade safety net: an un-migrated v1 Sheet whose Col D header still literally says
    # `Trigger_Hour_UTC` keeps firing at the same wall-clock instant (hours read as UTC) until the
    # in-place header migration rewrites it to `Trigger_Hour_SGT` (+8h). Any other header = SGT.
    col3_hdr = str(rows[0][3]).strip().lower() if len(rows[0]) > 3 else ""
    simplified_tz = "UTC" if col3_hdr == "trigger_hour_utc" else DEFAULT_SCHEDULE_TIMEZONE
    parsed: List[ScheduledAuditRule] = []
    errors: List[ScheduledRuleRowError] = []
    seen_rule_ids: dict[str, int] = {}

    for idx, raw_row in enumerate(rows[1:], start=2):
        padded = [str(c).strip() for c in raw_row] + [""] * max(0, 10 - len(raw_row))
        (
            rule_id,
            rule_name,
            root_url,
            col_d,
            col_e,
            col_f,
            sup_email,
            enabled_raw,
            last_status,
        ) = padded[:9]
        max_conc_raw = padded[9]

        if not any(padded[:8]):
            continue

        def _fail(msg: str) -> None:
            logger.warning("Skipping Tab2 row %d (%s): %s", idx, rule_id or "<empty>", msg)
            errors.append(
                ScheduledRuleRowError(
                    row_index=idx,
                    rule_id=rule_id,
                    error_message=msg,
                    previous_status=last_status,
                )
            )

        if not rule_id:
            _fail("❌ Config Error: Rule_ID (Column A) cannot be empty")
            continue

        if rule_id in seen_rule_ids:
            _fail(
                f"❌ Config Error: Rule_ID '{rule_id}' duplicates row {seen_rule_ids[rule_id]}; every Rule_ID must be unique"
            )
            continue
        seen_rule_ids[rule_id] = idx

        if "/file/d/" in root_url:
            _fail(
                "❌ Config Error: Root_Folder_URL (Column C) cannot be a single video file link (/file/d/); "
                "please provide a Google Drive folder link (/folders/...) or gs:// prefix"
            )
            continue

        folder_id = _extract_scheduled_folder_id(root_url)
        if not folder_id:
            _fail(
                f"❌ Config Error: Root_Folder_URL (Column C) '{root_url}' is not a valid Google Drive folder link or gs:// prefix"
            )
            continue

        if is_legacy:
            t_match = _TRIGGER_TIME_RE.match(col_d or "02:00")
            if not t_match:
                _fail(f"❌ Config Error: Trigger_Time '{col_d}' is invalid; expected HH:MM (00:00–23:59)")
                continue
            normalized_time = f"{int(t_match.group(1)):02d}:{int(t_match.group(2)):02d}"
            tz_clean = col_e or "Asia/Singapore"
            try:
                ZoneInfo(tz_clean)
            except Exception:
                _fail(f"❌ Config Error: Timezone '{tz_clean}' is not a valid IANA timezone")
                continue
            try:
                lookback_hours = float(col_f or 24.0)
                if lookback_hours <= 0.0:
                    raise ValueError("lookback_hours must be > 0")
                lookback_hours = max(1.0, min(720.0, lookback_hours))
            except (TypeError, ValueError):
                _fail(f"❌ Config Error: Lookback_Hours '{col_f}' is not a valid number of hours")
                continue
            lookback_days = round(lookback_hours / 24.0, 4)
        else:
            raw_hour = col_d if col_d != "" else "02"
            raw_min = col_e if col_e != "" else "00"
            try:
                hh = int(raw_hour)
                if hh < 0 or hh > 23:
                    raise ValueError("hour out of range")
            except (TypeError, ValueError):
                _fail(
                    f"❌ Config Error: Trigger_Hour_SGT / Trigger_Hour_UTC (Column D) '{col_d}' is invalid; select 00–23 (Singapore time SGT hour) from dropdown"
                )
                continue
            try:
                mm = int(raw_min)
                if f"{mm:02d}" not in VALID_TRIGGER_MINUTES_SGT:
                    raise ValueError("minute not in {00, 15, 30, 45}")
            except (TypeError, ValueError):
                _fail(
                    f"❌ Config Error: Trigger_Minute_SGT / Trigger_Minute_UTC (Column E) '{col_e}' is invalid; select 00, 15, 30, or 45 from dropdown"
                )
                continue
            normalized_time = f"{hh:02d}:{mm:02d}"
            tz_clean = simplified_tz

            raw_days = col_f if col_f != "" else "1"
            try:
                lb_days = float(raw_days)
                if lb_days not in VALID_LOOKBACK_DAYS_VALUES:
                    raise ValueError("lookback_days not in allowed options")
            except (TypeError, ValueError):
                _fail(
                    f"❌ Config Error: Lookback_Days (Column F) '{col_f}' is invalid; select 0.5 (12h) or 1–7 days from dropdown"
                )
                continue
            lookback_days = lb_days
            lookback_hours = round(lb_days * 24.0, 2)

        if sup_email and not _EMAIL_RE.match(sup_email):
            _fail(f"❌ Config Error: Supervisor_Email (Column G) '{sup_email}' is not a valid email address")
            continue

        enabled_upper = enabled_raw.upper()
        if enabled_upper not in _TRUTHY_ENABLED_TOKENS and enabled_upper not in _FALSY_ENABLED_TOKENS:
            _fail(
                f"❌ Config Error: Enabled (Column H) '{enabled_raw}' is invalid; select ENABLED or PAUSED from dropdown"
            )
            continue
        enabled_flag = enabled_upper in _TRUTHY_ENABLED_TOKENS

        # M5 (R13-L-02): Col J Max_Concurrent_Stores -- blank / 9-col legacy row -> 10; integers 1..50 only.
        if max_conc_raw == "":
            max_conc = DEFAULT_MAX_CONCURRENT_STORES
        else:
            try:
                max_conc_f = float(max_conc_raw)
                if not max_conc_f.is_integer():
                    raise ValueError("not an integer")
                max_conc = int(max_conc_f)
                if max_conc < MIN_MAX_CONCURRENT_STORES or max_conc > MAX_MAX_CONCURRENT_STORES:
                    raise ValueError("out of range")
            except (TypeError, ValueError, OverflowError):
                _fail(
                    f"❌ Config Error: Max_Concurrent_Stores (Column J) '{max_conc_raw}' is invalid; "
                    f"enter a whole number {MIN_MAX_CONCURRENT_STORES}–{MAX_MAX_CONCURRENT_STORES} "
                    f"(or leave empty for the default {DEFAULT_MAX_CONCURRENT_STORES})"
                )
                continue

        parsed.append(
            ScheduledAuditRule(
                row_index=idx,
                rule_id=rule_id,
                rule_name=rule_name or rule_id,
                root_folder_url=root_url,
                root_folder_id=folder_id,
                trigger_time=normalized_time,
                timezone=tz_clean,
                lookback_days=lookback_days,
                lookback_hours=lookback_hours,
                supervisor_email=sup_email or "scheduled-auditor@chagee.com",
                enabled=enabled_flag,
                last_run_status=last_status,
                max_concurrent_stores=max_conc,
            )
        )
    return parsed, errors


def parse_scheduled_rules_from_rows(rows: List[List[str]]) -> List[ScheduledAuditRule]:
    """Parses `[Tab 2: Scheduled Jobs]` rows into validated `ScheduledAuditRule` items."""
    valid_rules, _ = parse_scheduled_rules_with_diagnostics(rows)
    return valid_rules


def _extract_eval_golden_source_id(raw_url: str) -> str:
    text = (raw_url or "").strip()
    if not text or "/file/d/" in text or "/folders/" in text:
        return ""
    from .gcs_gateway import normalize_gcs_target

    try:
        gcs_uri = normalize_gcs_target(text)
    except ValueError:
        gcs_uri = None
    if gcs_uri:
        return gcs_uri
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]{10,})", text)
    if m:
        return m.group(1)
    if _RAW_DRIVE_ID_RE.match(text):
        return text
    return ""


def _is_legacy_tab3_header(header_row: Sequence[str]) -> bool:
    """Returns True if `Tab3_Golden_Eval` row 1 is the legacy 9-column header (`Golden_Sheet_URL` in E1)."""
    if not header_row:
        return False
    col_e = str(header_row[4]).strip() if len(header_row) > 4 else ""
    return col_e in ("Golden_Sheet_URL", "黄金集表格链接")


def migrate_tab3_rows_to_3path_schema(rows: List[List[str]]) -> tuple[bool, List[List[str]]]:
    """Converts legacy 9-column `Tab3_Golden_Eval` rows (`Golden_Sheet_URL`, `Results_Folder_URL`, ...)
    into the 10-column 3-path schema (`Golden_Videos_Folder_URL`, `Human_Labels_Sheet_URL`, `Results_Folder_URL`, ...).

    Returns `(changed, migrated_rows)`.
    """
    if not rows:
        return True, [list(EVAL_WORKBENCH_HEADERS)]

    is_legacy = _is_legacy_tab3_header(rows[0])
    current_hdr = [str(c).strip() for c in rows[0][:10]]
    changed = current_hdr != list(EVAL_WORKBENCH_HEADERS)
    out_rows: List[List[str]] = [list(EVAL_WORKBENCH_HEADERS)]

    for raw_row in rows[1:]:
        if is_legacy:
            padded = [str(c).strip() for c in raw_row] + [""] * max(0, 9 - len(raw_row))
            (
                eval_id,
                eval_name,
                prompt_tab,
                model_ver,
                golden_url,
                results_folder_url,
                sup_email,
                trigger_raw,
                last_report,
            ) = padded[:9]
            if not any(padded[:8]):
                continue
            changed = True
            videos_folder_url = (
                "https://drive.google.com/drive/folders/1ExampleGoldenVideosFolderIdReplaceMe"
                if eval_id == "EVAL-EXAMPLE-01"
                else ""
            )
            if eval_id == "EVAL-EXAMPLE-01" and ("填入黄金集 Sheet 链接" in eval_name or "Golden Dataset" in eval_name):
                eval_name = DEFAULT_TAB3_SAMPLE_ROW[1]
            out_rows.append(
                [
                    eval_id,
                    eval_name,
                    prompt_tab,
                    model_ver,
                    videos_folder_url,
                    golden_url,
                    results_folder_url,
                    sup_email,
                    trigger_raw or "IDLE",
                    last_report,
                ]
            )
        else:
            padded = [str(c).strip() for c in raw_row] + [""] * max(0, 10 - len(raw_row))
            if not any(padded[:9]):
                continue
            out_rows.append(padded[:10])

    return changed, out_rows


def parse_scheduled_eval_rules_with_diagnostics(
    rows: List[List[str]],
    *,
    available_prompt_tabs: Optional[Sequence[str]] = None,
) -> tuple[List[ScheduledEvalRule], List[ScheduledEvalRowError]]:
    """Parses `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval` or legacy `Tab3_黄金集评测工作台`) rows into `(valid_rules, row_errors)`.

    Supports both the canonical 10-column 3-path layout (`Golden_Videos_Folder_URL`, `Human_Labels_Sheet_URL`,
    `Results_Folder_URL`) and the legacy 9-column layout (`Golden_Sheet_URL`, `Results_Folder_URL`).
    """
    if not rows or len(rows) < 2:
        return [], []
    parsed: List[ScheduledEvalRule] = []
    errors: List[ScheduledEvalRowError] = []
    seen_eval_ids: dict[str, int] = {}
    prompt_tab_set = (
        {str(t).strip() for t in available_prompt_tabs if str(t).strip()}
        if available_prompt_tabs
        else set()
    )
    is_legacy = _is_legacy_tab3_header(rows[0])

    for idx, raw_row in enumerate(rows[1:], start=2):
        if is_legacy:
            padded = [str(c).strip() for c in raw_row] + [""] * max(0, 9 - len(raw_row))
            (
                eval_id,
                eval_name,
                prompt_tab,
                model_ver,
                human_labels_url,
                results_folder_url,
                sup_email,
                trigger_raw,
                last_report,
            ) = padded[:9]
            golden_videos_url = ""
            if not any(padded[:8]):
                continue
        else:
            padded = [str(c).strip() for c in raw_row] + [""] * max(0, 10 - len(raw_row))
            (
                eval_id,
                eval_name,
                prompt_tab,
                model_ver,
                golden_videos_url,
                human_labels_url,
                results_folder_url,
                sup_email,
                trigger_raw,
                last_report,
            ) = padded[:10]
            if not any(padded[:9]):
                continue

        norm_trigger = (trigger_raw or "IDLE").upper()

        def _fail(msg: str) -> None:
            logger.warning("Skipping Tab3 row %d (%s): %s", idx, eval_id or "<empty>", msg)
            errors.append(
                ScheduledEvalRowError(
                    row_index=idx,
                    eval_id=eval_id,
                    trigger_action=norm_trigger,
                    error_message=msg,
                    previous_status=last_report,
                )
            )

        if not eval_id:
            _fail("❌ Config Error: Eval_ID (Column A) cannot be empty")
            continue

        if eval_id in seen_eval_ids:
            _fail(
                f"❌ Config Error: Eval_ID '{eval_id}' duplicates row {seen_eval_ids[eval_id]}; every Eval_ID must be unique"
            )
            continue
        seen_eval_ids[eval_id] = idx

        trigger_col_label = "Column H" if is_legacy else "Column I"
        if norm_trigger not in VALID_EVAL_TRIGGER_ACTIONS:
            _fail(
                f"❌ Config Error: Trigger_Action ({trigger_col_label}) '{trigger_raw}' is invalid; select IDLE or START_EVAL from dropdown"
            )
            continue

        if not prompt_tab or not prompt_tab.startswith("Prompt_"):
            _fail(
                f"❌ Config Error: Prompt_Tab_Name (Column C) '{prompt_tab}' must select a SOP rules tab starting with Prompt_"
            )
            continue

        if prompt_tab_set and not any(a in prompt_tab_set for a in _alias_candidates_for_tab(prompt_tab)):
            _fail(
                f"❌ Config Error: Prompt_Tab_Name (Column C) '{prompt_tab}' does not exist in Master Sheet; "
                f"available tabs: {', '.join(sorted(prompt_tab_set))}"
            )
            continue

        if not model_ver or model_ver.upper() == "AUTO_LATEST_FLASH":
            _fail(
                f"❌ Config Error: Model_Version (Column D) '{model_ver}' is invalid; select an explicit Gemini model version (AUTO_LATEST_FLASH is prohibited)"
            )
            continue

        labels_col_name = "Golden_Sheet_URL (Column E)" if is_legacy else "Human_Labels_Sheet_URL (Column F)"
        if "/folders/" in human_labels_url or "/file/d/" in human_labels_url:
            _fail(
                f"❌ Config Error: {labels_col_name} must be a human-labeled Google Sheet link (/spreadsheets/d/...) or gs://.../*.jsonl path, not a folder or video file link"
            )
            continue

        golden_source_id = _extract_eval_golden_source_id(human_labels_url)
        if not golden_source_id:
            _fail(
                f"❌ Config Error: {labels_col_name} '{human_labels_url}' is not a valid Google Sheet link or gs:// path"
            )
            continue

        golden_videos_folder_id = ""
        if not is_legacy:
            if golden_videos_url:
                if "/file/d/" in golden_videos_url or "/spreadsheets/d/" in golden_videos_url:
                    _fail(
                        "❌ Config Error: Golden_Videos_Folder_URL (Column E) must be a Google Drive folder link (/folders/...) containing golden CCTV videos, not a spreadsheet or single video link"
                    )
                    continue
                golden_videos_folder_id = _extract_scheduled_folder_id(golden_videos_url)
                if not golden_videos_folder_id or golden_videos_folder_id.startswith("gs://"):
                    _fail(
                        f"❌ Config Error: Golden_Videos_Folder_URL (Column E) '{golden_videos_url}' is not a valid Google Drive folder link"
                    )
                    continue
            elif not golden_source_id.startswith("gs://"):
                _fail(
                    "❌ Config Error: Golden_Videos_Folder_URL (Column E) cannot be empty; please provide the dedicated Google Drive folder link (/folders/...) containing golden CCTV videos"
                )
                continue

        results_col_name = "Results_Folder_URL (Column F)" if is_legacy else "Results_Folder_URL (Column G)"
        results_folder_id = ""
        if results_folder_url:
            if "/file/d/" in results_folder_url or "/spreadsheets/d/" in results_folder_url:
                _fail(
                    f"❌ Config Error: {results_col_name} must be a Google Drive folder link (/folders/...) for evaluation reports, or left empty to use the default directory"
                )
                continue
            results_folder_id = _extract_scheduled_folder_id(results_folder_url)
            if not results_folder_id or results_folder_id.startswith("gs://"):
                _fail(
                    f"❌ Config Error: {results_col_name} '{results_folder_url}' is not a valid Google Drive folder link"
                )
                continue

        sup_col_name = "Supervisor_Email (Column G)" if is_legacy else "Supervisor_Email (Column H)"
        if sup_email and not _EMAIL_RE.match(sup_email):
            _fail(f"❌ Config Error: {sup_col_name} '{sup_email}' is not a valid email address")
            continue

        parsed.append(
            ScheduledEvalRule(
                row_index=idx,
                eval_id=eval_id,
                eval_name=eval_name or eval_id,
                prompt_tab_name=prompt_tab,
                model_version=model_ver,
                golden_videos_folder_url=golden_videos_url,
                golden_videos_folder_id=golden_videos_folder_id,
                human_labels_sheet_url=human_labels_url,
                golden_sheet_url=human_labels_url,
                golden_source_id=golden_source_id,
                results_folder_url=results_folder_url,
                results_folder_id=results_folder_id,
                supervisor_email=sup_email or "scheduled-auditor@chagee.com",
                trigger_action=norm_trigger,
                last_eval_report=last_report,
            )
        )
    return parsed, errors


def parse_scheduled_eval_rules_from_rows(
    rows: List[List[str]],
    *,
    available_prompt_tabs: Optional[Sequence[str]] = None,
) -> List[ScheduledEvalRule]:
    """Parses `[Tab 3: Golden Set Evaluation Workbench]` rows into validated `ScheduledEvalRule` items."""
    valid_rules, _ = parse_scheduled_eval_rules_with_diagnostics(
        rows, available_prompt_tabs=available_prompt_tabs
    )
    return valid_rules


def _nearest_quarter_minute(mm: int) -> str:
    quarters = (0, 15, 30, 45)
    best = min(quarters, key=lambda q: abs(q - mm))
    return f"{best:02d}"


def _nearest_lookback_days_str(hours_raw: str) -> str:
    try:
        h = float(hours_raw or 24.0)
    except (TypeError, ValueError):
        return "1"
    days = h / 24.0
    options = (0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0)
    best = min(options, key=lambda d: abs(d - days))
    return "0.5" if best == 0.5 else str(int(best))


def migrate_tab2_rows_to_utc_schema(rows: List[List[str]]) -> tuple[bool, List[List[str]]]:
    """Converts legacy `Tab2_定时巡检配置表` rows (`Trigger_Time`, `Timezone`, `Lookback_Hours`)
    or `Trigger_Hour_UTC` rows into the unified Singapore time (`Asia/Singapore`, UTC+8) schema
    (`Trigger_Hour_SGT`, `Trigger_Minute_SGT`, `Lookback_Days`).

    Returns `(changed, migrated_rows)`.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not rows:
        return True, [list(SCHEDULED_RULE_HEADERS)]

    sgt_tz = ZoneInfo(DEFAULT_SCHEDULE_TIMEZONE)
    is_legacy = _is_legacy_tab2_header(rows[0])
    current_hdr = [str(c).strip() for c in rows[0][:10]]
    is_utc_hdr = len(current_hdr) > 3 and current_hdr[3].upper() == "TRIGGER_HOUR_UTC"
    changed = current_hdr != list(SCHEDULED_RULE_HEADERS)
    out_rows: List[List[str]] = [list(SCHEDULED_RULE_HEADERS)]

    for raw_row in rows[1:]:
        # M5 (F-10): every row moves as a whole 10-column unit (Col J travels with its rule) and blank rows
        # keep their row number -- never compacted, so Col J can never be left behind on another rule's row.
        padded = ([str(c).strip() for c in raw_row] + [""] * 10)[:10]
        rule_id, rule_name, root_url, col_d, col_e, col_f, sup_email, enabled_raw, last_status = padded[:9]
        max_conc_raw = padded[9]
        if not any(padded[:8]):
            out_rows.append(padded if any(padded) else [""] * 10)
            continue

        if is_legacy or ":" in col_d:
            changed = True
            t_match = _TRIGGER_TIME_RE.match(col_d or "02:00")
            local_hh = int(t_match.group(1)) if t_match else 2
            local_mm = int(t_match.group(2)) if t_match else 0
            tz_name = col_e or DEFAULT_SCHEDULE_TIMEZONE
            try:
                tz = ZoneInfo(tz_name)
                ref_local = datetime(2026, 10, 16, local_hh, local_mm, tzinfo=tz)
                ref_sgt = ref_local.astimezone(sgt_tz)
                sgt_hh_str = f"{ref_sgt.hour:02d}"
                sgt_mm_str = _nearest_quarter_minute(ref_sgt.minute)
            except Exception:
                sgt_hh_str = f"{local_hh:02d}"
                sgt_mm_str = _nearest_quarter_minute(local_mm)
            lb_days_str = _nearest_lookback_days_str(col_f)
        elif is_utc_hdr:
            changed = True
            try:
                utc_hh = max(0, min(23, int(col_d or "2")))
                utc_mm = int(col_e or "0")
                ref_utc = datetime(2026, 10, 16, utc_hh, max(0, min(59, utc_mm)), tzinfo=ZoneInfo("UTC"))
                ref_sgt = ref_utc.astimezone(sgt_tz)
                sgt_hh_str = f"{ref_sgt.hour:02d}"
                sgt_mm_str = _nearest_quarter_minute(ref_sgt.minute)
            except ValueError:
                sgt_hh_str = col_d
                sgt_mm_str = col_e
            lb_days_str = col_f or "1"
        else:
            try:
                hh_val = max(0, min(23, int(col_d or "2")))
                sgt_hh_str = f"{hh_val:02d}"
            except ValueError:
                sgt_hh_str = col_d
            try:
                mm_val = int(col_e or "0")
                sgt_mm_str = f"{mm_val:02d}" if f"{mm_val:02d}" in VALID_TRIGGER_MINUTES_SGT else col_e
            except ValueError:
                sgt_mm_str = col_e
            lb_days_str = col_f or "1"
            if (sgt_hh_str, sgt_mm_str, lb_days_str) != (col_d, col_e, col_f):
                changed = True

        norm_enabled = (
            "ENABLED"
            if enabled_raw.upper() in _TRUTHY_ENABLED_TOKENS
            else ("PAUSED" if enabled_raw.upper() in _FALSY_ENABLED_TOKENS else enabled_raw)
        )
        if norm_enabled != enabled_raw:
            changed = True

        out_rows.append(
            [
                rule_id,
                rule_name,
                root_url,
                sgt_hh_str,
                sgt_mm_str,
                lb_days_str,
                sup_email,
                norm_enabled,
                last_status,
                max_conc_raw,
            ]
        )

    return changed, out_rows


def build_master_sheet_validation_requests(
    sheet_meta: dict,
    *,
    prompt_versions: Optional[Sequence[str]] = None,
    model_versions: Optional[Sequence[str]] = None,
) -> list[dict]:
    """Builds Google Sheets API v4 `batchUpdate` requests to enforce strict dropdowns (`ONE_OF_LIST`),
    email validation (`TEXT_IS_EMAIL`), folder URL formula validation (`CUSTOM_FORMULA`), and `@` plain
    text formatting on `Trigger_Hour_UTC` / `Trigger_Minute_UTC` across the Master Config Sheet.
    """
    sheets_info = sheet_meta.get("sheets", []) or []
    title_to_id: dict[str, int] = {}
    discovered_prompt_tabs: list[str] = []
    for s in sheets_info:
        props = s.get("properties") or {}
        title = str(props.get("title") or "")
        sid = props.get("sheetId")
        if title and sid is not None:
            title_to_id[title] = int(sid)
            if title.startswith("Prompt_"):
                discovered_prompt_tabs.append(title)

    effective_prompt_versions = list(prompt_versions or discovered_prompt_tabs or [config.default_prompt_version])
    # `model_versions` is normally `model_dropdown_options(tab0_rows)` (baseline + Tab0 candidate list);
    # the baseline alone is the fallback when the caller has no Tab0 rows.
    effective_models = list(dict.fromkeys(list(model_versions or default_model_dropdown_options())))

    def _one_of_list_rule(options: Sequence[str], input_msg: str) -> dict:
        return {
            "condition": {
                "type": "ONE_OF_LIST",
                "values": [{"userEnteredValue": str(opt)} for opt in options],
            },
            "inputMessage": input_msg,
            "strict": True,
            "showCustomUi": True,
        }

    requests: list[dict] = []

    # 1. Tab 0: Active_Prompt_Version (B2), Active_Model_Version (B3), Fallback_Model_Version (B4)
    tab0_id = next((title_to_id[t] for t in TAB0_ALIASES if t in title_to_id), None)
    if tab0_id is not None:
        if effective_prompt_versions:
            requests.append(
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab0_id,
                            "startRowIndex": 1,
                            "endRowIndex": 2,
                            "startColumnIndex": 1,
                            "endColumnIndex": 2,
                        },
                        "rule": _one_of_list_rule(
                            effective_prompt_versions,
                            "Select an existing Prompt_* rule tab name",
                        ),
                    }
                }
            )
        if effective_models:
            requests.append(
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab0_id,
                            "startRowIndex": 2,
                            "endRowIndex": 4,
                            "startColumnIndex": 1,
                            "endColumnIndex": 2,
                        },
                        "rule": _one_of_list_rule(
                            effective_models,
                            "Select a governed Gemini Flash model version (AUTO_LATEST_FLASH is prohibited)",
                        ),
                    }
                }
            )

    # 2. Prompt_* tabs + Tab4_Spot_Check: severity (D), detection_type (E), requires_full_context (F)
    rule_table_tabs = list(discovered_prompt_tabs)
    for t4 in TAB4_ALIASES:
        if t4 in title_to_id and t4 not in rule_table_tabs:
            rule_table_tabs.append(t4)
    for p_title in rule_table_tabs:
        p_sid = title_to_id[p_title]
        requests.extend(
            [
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": p_sid,
                            "startRowIndex": 1,
                            "endRowIndex": 100,
                            "startColumnIndex": 3,
                            "endColumnIndex": 4,
                        },
                        "rule": _one_of_list_rule(
                            ("RED_LINE", "NORMAL"),
                            "Select RED_LINE (critical red-line violation) or NORMAL (standard deviation)",
                        ),
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": p_sid,
                            "startRowIndex": 1,
                            "endRowIndex": 100,
                            "startColumnIndex": 4,
                            "endColumnIndex": 5,
                        },
                        "rule": _one_of_list_rule(
                            ("presence", "absence"),
                            "Select presence (triggered when present) or absence (triggered when absent)",
                        ),
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": p_sid,
                            "startRowIndex": 1,
                            "endRowIndex": 100,
                            "startColumnIndex": 5,
                            "endColumnIndex": 6,
                        },
                        "rule": _one_of_list_rule(
                            ("TRUE", "FALSE"),
                            "Select TRUE or FALSE",
                        ),
                    }
                },
            ]
        )

    # 3. Tab 2 (`Tab2_Scheduled_Jobs`):
    #    - Col C (index 2): Root_Folder_URL custom formula validation (rejects /file/d/)
    #    - Col D..E (index 3..5): Plain text `@` format so "00"-"09" keep leading zeros
    #    - Col D (index 3): Trigger_Hour_UTC dropdown (00..23)
    #    - Col E (index 4): Trigger_Minute_UTC dropdown (00, 15, 30, 45)
    #    - Col F (index 5): Lookback_Days dropdown (0.5, 1..7)
    #    - Col G (index 6): Supervisor_Email TEXT_IS_EMAIL
    #    - Col H (index 7): Enabled dropdown (ENABLED, PAUSED)
    tab2_id = next((title_to_id[t] for t in TAB2_ALIASES if t in title_to_id), None)
    if tab2_id is not None:
        requests.extend(
            [
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 3,
                            "endColumnIndex": 5,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "numberFormat": {"type": "TEXT", "pattern": "@"}
                            }
                        },
                        "fields": "userEnteredFormat.numberFormat",
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 2,
                            "endColumnIndex": 3,
                        },
                        "rule": {
                            "condition": {
                                "type": "CUSTOM_FORMULA",
                                "values": [
                                    {
                                        "userEnteredValue": (
                                            '=AND(NOT(REGEXMATCH(TO_TEXT(C2), "/file/d/")), '
                                            'REGEXMATCH(TO_TEXT(C2), "^(https://drive\\.google\\.com/.*folders/[a-zA-Z0-9_-]{10,}|gs://[a-z0-9._-]+.*|[a-zA-Z0-9_-]{10,})$"))'
                                        )
                                    }
                                ],
                            },
                            "inputMessage": "Enter a Google Drive root folder link (containing /folders/...) or gs:// bucket path; single video file links (/file/d/) are not allowed",
                            "strict": True,
                            "showCustomUi": False,
                        },
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 3,
                            "endColumnIndex": 4,
                        },
                        "rule": _one_of_list_rule(
                            VALID_TRIGGER_HOURS_UTC,
                            "Select daily trigger hour in Singapore time (SGT, UTC+8, 00-23) / 选择每天触发的小时（新加坡时间）",
                        ),
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 4,
                            "endColumnIndex": 5,
                        },
                        "rule": _one_of_list_rule(
                            VALID_TRIGGER_MINUTES_UTC,
                            "Select trigger minute in Singapore time (SGT; only 00, 15, 30, 45) / 选择触发分钟（新加坡时间）",
                        ),
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 5,
                            "endColumnIndex": 6,
                        },
                        "rule": _one_of_list_rule(
                            VALID_LOOKBACK_DAYS_OPTIONS,
                            "Select lookback days (0.5 days = 12 hours, or 1-7 days)",
                        ),
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 6,
                            "endColumnIndex": 7,
                        },
                        "rule": {
                            "condition": {"type": "TEXT_IS_EMAIL"},
                            "inputMessage": "Enter a valid supervisor email address (e.g. user@domain.com)",
                            "strict": True,
                            "showCustomUi": False,
                        },
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 7,
                            "endColumnIndex": 8,
                        },
                        "rule": _one_of_list_rule(
                            VALID_ENABLED_DROPDOWN_OPTIONS,
                            "Select ENABLED or PAUSED",
                        ),
                    }
                },
                # M5: Col J (index 9) Max_Concurrent_Stores whole number 1..50 (blank = default 10).
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab2_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 9,
                            "endColumnIndex": 10,
                        },
                        "rule": {
                            "condition": {
                                "type": "NUMBER_BETWEEN",
                                "values": [
                                    {"userEnteredValue": str(MIN_MAX_CONCURRENT_STORES)},
                                    {"userEnteredValue": str(MAX_MAX_CONCURRENT_STORES)},
                                ],
                            },
                            "inputMessage": (
                                f"Max concurrent stores for this rule: whole number "
                                f"{MIN_MAX_CONCURRENT_STORES}-{MAX_MAX_CONCURRENT_STORES} "
                                f"(empty = {DEFAULT_MAX_CONCURRENT_STORES})"
                            ),
                            "strict": True,
                            "showCustomUi": False,
                        },
                    }
                },
            ]
        )

    # 4. Tab 3 (`Tab3_Golden_Eval`, 10 columns A:J):
    #    - Col C (index 2): Prompt_Tab_Name dropdown (all Prompt_* tabs)
    #    - Col D (index 3): Model_Version dropdown
    #    - Col E..G (index 4..7): Clear any stale validation on URL columns
    #    - Col H (index 7): Supervisor_Email TEXT_IS_EMAIL
    #    - Col I (index 8): Trigger_Action dropdown (IDLE, START_EVAL, RUNNING, DONE, FAILED)
    tab3_id = next((title_to_id[t] for t in TAB3_ALIASES if t in title_to_id), None)
    if tab3_id is not None:
        requests.append(
            {
                "setDataValidation": {
                    "range": {
                        "sheetId": tab3_id,
                        "startRowIndex": 1,
                        "endRowIndex": 200,
                        "startColumnIndex": 4,
                        "endColumnIndex": 7,
                    },
                }
            }
        )
        if effective_prompt_versions:
            requests.append(
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab3_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 2,
                            "endColumnIndex": 3,
                        },
                        "rule": _one_of_list_rule(
                            effective_prompt_versions,
                            "Select the Prompt_* rule tab name to evaluate",
                        ),
                    }
                }
            )
        if effective_models:
            requests.append(
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab3_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 3,
                            "endColumnIndex": 4,
                        },
                        "rule": _one_of_list_rule(
                            effective_models,
                            "Select the governed Gemini model version to evaluate (AUTO_LATEST_FLASH is prohibited)",
                        ),
                    }
                }
            )
        requests.extend(
            [
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab3_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 7,
                            "endColumnIndex": 8,
                        },
                        "rule": {
                            "condition": {"type": "TEXT_IS_EMAIL"},
                            "inputMessage": "Enter a valid supervisor email address (e.g. user@domain.com)",
                            "strict": True,
                            "showCustomUi": False,
                        },
                    }
                },
                {
                    "setDataValidation": {
                        "range": {
                            "sheetId": tab3_id,
                            "startRowIndex": 1,
                            "endRowIndex": 200,
                            "startColumnIndex": 8,
                            "endColumnIndex": 9,
                        },
                        "rule": _one_of_list_rule(
                            VALID_EVAL_TRIGGER_ACTIONS,
                            "Select START_EVAL to automatically start golden evaluation on the next scheduled tick (within 15 minutes); status transitions automatically to RUNNING -> DONE/FAILED",
                        ),
                    }
                },
            ]
        )

    # 5. Tab 5 (`Tab5_Country_Overrides`, exact names only — never `Tab5_Portal_Links`):
    #    - Col F (index 5): Enabled dropdown (ENABLED, PAUSED) — exactly 1 request (R13-L-03)
    tab5_id = next(
        (title_to_id[t] for t in TAB5_COUNTRY_OVERRIDES_ALIASES if t in title_to_id), None
    )
    if tab5_id is not None:
        requests.append(
            {
                "setDataValidation": {
                    "range": {
                        "sheetId": tab5_id,
                        "startRowIndex": 1,
                        "endRowIndex": 200,
                        "startColumnIndex": 5,
                        "endColumnIndex": 6,
                    },
                    "rule": _one_of_list_rule(
                        VALID_ENABLED_DROPDOWN_OPTIONS,
                        "Select ENABLED (apply this country profile) or PAUSED (global baseline rules)",
                    ),
                }
            }
        )

    return requests


class SheetClientProtocol(Protocol):
    """Protocol for reading and updating the Master Prompt & Model Config Google Sheet."""

    async def read_tab0_pointers(self, sheet_id: str) -> dict[str, str]: ...
    async def read_prompt_tab_rules(self, sheet_id: str, tab_name: str) -> List[SopRuleItem]: ...
    async def append_available_models(self, sheet_id: str, new_models: List[str]) -> None: ...


class GoogleSheetsConfigClient:
    """Production client for the Master Prompt & Model Config Sheet named by `MASTER_PROMPT_SHEET_ID`.

    Talks to Sheets API v4 with the same token-free Workspace identity as every Drive call
    (`gcp.workspace_credentials`: keyless DWD bot, or the runtime SA). No local CLI, no Cloudtop
    binary, no stored token -- identical behaviour on Cloud Run, ReasoningEngine and a laptop.
    """

    TAB0_TITLE = TAB0_TITLE
    TAB2_SCHEDULED_TITLE = TAB2_SCHEDULED_TITLE
    TAB3_EVAL_TITLE = TAB3_EVAL_TITLE
    TAB4_SPOT_CHECK_TITLE = TAB4_SPOT_CHECK_TITLE

    def __init__(self, gcs_gateway: Optional[object] = None) -> None:
        # Zero-GWS: `gs://` sheet IDs are read from GCS (`GcsStorageGateway.download_object_bytes`).
        self._gcs_gateway = gcs_gateway

    def _gcs(self):
        if self._gcs_gateway is None:
            from .gcs_gateway import GcsStorageGateway

            self._gcs_gateway = GcsStorageGateway()
        return self._gcs_gateway

    async def _read_gcs_workbook_tabs(self, sheet_id: str) -> dict[str, list[list[str]]]:
        """All tabs of a GCS `.xlsx` / `.json` SOP workbook (TTL-cached per URI)."""
        hit = _GCS_WORKBOOK_CACHE.get(sheet_id)
        if hit is not None and time.monotonic() - hit[0] < _GCS_WORKBOOK_CACHE_TTL_SEC:
            return hit[1]
        from .gcs_gateway import load_gcs_sop_tabs

        gcs = self._gcs()
        # M2-L-01: bound the GCS socket timeouts by the in-flight attempt's budget; test doubles with
        # the legacy `download_object_bytes(uri)` signature keep working through the TypeError fallback.
        attempt_timeout = _SHEETS_ATTEMPT_TIMEOUT_SEC.get()
        try:
            raw = await asyncio.to_thread(gcs.download_object_bytes, sheet_id, timeout_sec=attempt_timeout)
        except TypeError:
            raw = await asyncio.to_thread(gcs.download_object_bytes, sheet_id)
        tabs = _populate_workbook_tab_aliases(load_gcs_sop_tabs(raw, sheet_id))
        _GCS_WORKBOOK_CACHE[sheet_id] = (time.monotonic(), tabs)
        return tabs

    @staticmethod
    def _sheets_service(timeout_sec: float = 8.0):
        import google_auth_httplib2
        import httplib2
        from googleapiclient.discovery import build

        from .gcp import workspace_credentials

        creds = workspace_credentials()
        authed_http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=max(2.0, float(timeout_sec)))
        )
        # `build(..., http=...)` must not also receive `credentials=`.
        return build("sheets", "v4", http=authed_http, cache_discovery=False)

    def _open_sheets_service(self, timeout_sec: float):
        """`_sheets_service(timeout_sec=...)`, tolerating zero-argument replacements (test doubles)."""
        fn = self._sheets_service
        try:
            return fn(timeout_sec=timeout_sec)
        except TypeError:
            return fn()

    async def _read_range(self, sheet_id: str, a1_range: str) -> List[List[str]]:
        cache_key = f"{sheet_id}:{a1_range}"
        if cache_key in _SHEET_RANGE_CACHE:
            ts, val = _SHEET_RANGE_CACHE[cache_key]
            if time.monotonic() - ts < _SHEET_RANGE_CACHE_TTL_SEC:
                logger.debug("Hit local TTL cache for %s", cache_key)
                return [row[:] for row in val]

        candidate_ranges = [a1_range]
        if "!" in a1_range:
            raw_tab, cell_part = a1_range.split("!", 1)
            stripped_tab = raw_tab.strip("'")
            for alt_tab in _alias_candidates_for_tab(stripped_tab):
                if alt_tab != stripped_tab:
                    alt_a1 = f"'{alt_tab}'!{cell_part}" if raw_tab.startswith("'") else f"{alt_tab}!{cell_part}"
                    if alt_a1 not in candidate_ranges:
                        candidate_ranges.append(alt_a1)

        def _fetch_via_api() -> List[List[str]]:
            # One HTTP attempt per call (num_retries=0): retries and their budget belong to
            # `call_master_sheet_with_deadline`, never to a hidden googleapiclient loop.
            svc = self._open_sheets_service(_SHEETS_ATTEMPT_TIMEOUT_SEC.get())
            last_exc: Optional[BaseException] = None
            for idx, cand_range in enumerate(candidate_ranges):
                try:
                    resp = (
                        svc.spreadsheets()
                        .values()
                        .get(spreadsheetId=sheet_id, range=cand_range)
                        .execute(num_retries=0)
                    )
                    return [[str(c) for c in r] for r in resp.get("values", [])]
                except Exception as exc:
                    last_exc = exc
                    if idx + 1 < len(candidate_ranges) and self._http_status_of(exc) == 400:
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            return []

        rows = await asyncio.to_thread(_fetch_via_api)
        _SHEET_RANGE_CACHE[cache_key] = (time.monotonic(), rows)
        return rows

    async def read_tab0_pointers(self, sheet_id: str) -> dict[str, str]:
        """Returns Tab 0 pointers verbatim. Read-only on purpose (REQ-013).

        The runtime never rewrites the customer's Active/Fallback pointer cells, even if the
        Workspace identity happens to be an Editor on the SOP Sheet. A stale or retired model
        name is handled by `PromptManager.resolve_and_probe_model`, which probes it and falls
        back to the configured fallback model with a warning shown to the supervisor.
        """
        if sheet_id.startswith("gs://"):
            tabs = await self._read_gcs_workbook_tabs(sheet_id)
            tab0_key = next((t for t in _alias_candidates_for_tab(self.TAB0_TITLE) if t in tabs), None)
            if tab0_key is None:
                raise ValueError(f"SOP workbook {sheet_id} has no tab {self.TAB0_TITLE!r}")
            rows = tabs[tab0_key]
        else:
            rows = await self._read_range(sheet_id, f"{self.TAB0_TITLE}!{TAB0_POINTER_RANGE}")
        pointers: dict[str, str] = {}
        for row in rows[1:]:
            if len(row) >= 2 and row[0].strip():
                pointers[row[0].strip()] = row[1].strip()
        return pointers

    async def read_prompt_tab_rules(self, sheet_id: str, tab_name: str) -> List[SopRuleItem]:
        if sheet_id.startswith("gs://"):
            tabs = await self._read_gcs_workbook_tabs(sheet_id)
            rows: list[list[str]] = []
            for cand in _alias_candidates_for_tab(tab_name):
                if cand in tabs:
                    rows = tabs[cand]
                    break
        else:
            rows = await self._read_range(sheet_id, f"{tab_name}!A1:J100")
        return parse_rules_from_sheet_rows(rows)

    async def append_available_models(self, sheet_id: str, new_models: List[str]) -> None:
        """Appends newly discovered models to Tab 0's candidate row; never switches the active model."""
        if not new_models or sheet_id.startswith("gs://"):
            return  # a GCS workbook is customer-owned and read-only for the runtime
        catalog_note = " | ".join(f"{m} (🆕 New model available for testing)" for m in new_models)

        def _append() -> None:
            svc = self._open_sheets_service(30.0)
            candidates = _alias_candidates_for_tab(self.TAB0_TITLE)
            for idx, tab0_name in enumerate(candidates):
                try:
                    svc.spreadsheets().values().append(
                        spreadsheetId=sheet_id,
                        range=f"'{tab0_name}'!A1",
                        valueInputOption="RAW",
                        insertDataOption="INSERT_ROWS",
                        body={
                            "values": [
                                [
                                    "Candidate_Models_Discovered",
                                    catalog_note,
                                    "Appended to candidate list only (Active_Model_Version not switched automatically)",
                                ]
                            ]
                        },
                    ).execute(num_retries=3)
                    return
                except Exception as exc:
                    if idx + 1 < len(candidates) and self._http_status_of(exc) == 400:
                        continue
                    raise

        try:
            await asyncio.to_thread(_append)
        except Exception as exc:
            logger.warning("Failed to append candidate models to %s: %s", sheet_id, exc)

    async def read_scheduled_rules_with_diagnostics(
        self, sheet_id: str
    ) -> tuple[List[ScheduledAuditRule], List[ScheduledRuleRowError]]:
        """Reads `[Tab 2: Scheduled Inspection Jobs]` (`Tab2_Scheduled_Jobs`) rows and returns `(valid_rules, row_errors)`."""
        if not sheet_id:
            return [], []
        if sheet_id.startswith("gs://"):
            tabs = await self._read_gcs_workbook_tabs(sheet_id)
            rows = tabs.get(self.TAB2_SCHEDULED_TITLE, [])
            return parse_scheduled_rules_with_diagnostics(rows)
        try:
            a1 = f"{self.TAB2_SCHEDULED_TITLE}!A1:J200"
            _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{a1}", None)
            rows = await self._read_range(sheet_id, a1)
            return parse_scheduled_rules_with_diagnostics(rows)
        except Exception as exc:
            logger.info(
                "Scheduled rules tab %s not present or unreadable on %s: %s",
                self.TAB2_SCHEDULED_TITLE,
                sheet_id,
                exc,
            )
            return [], []

    async def read_scheduled_rules(self, sheet_id: str) -> List[ScheduledAuditRule]:
        """Reads `[Tab 2: Scheduled Inspection Jobs]` (`Tab2_Scheduled_Jobs`) rows; returns `[]` if the tab does not exist yet."""
        valid_rules, _ = await self.read_scheduled_rules_with_diagnostics(sheet_id)
        return valid_rules

    async def read_country_overrides_with_diagnostics(
        self, sheet_id: str
    ) -> tuple[List[CountryOverrideProfile], List[str]]:
        """Reads `Tab5_Country_Overrides` / `Tab5_国家豁免配置表` (exact names only).

        Zero-GWS (`sheet_id == ""`) -> `[]`; `gs://` workbook -> alias-resolved tab (missing tab -> `[]`);
        live Sheet -> one cached `A1:G200` read. A missing tab surfaces as the API's HTTP 400 so the caller
        can tell "no overrides configured" from a transient outage.
        """
        if not sheet_id:
            return [], []
        if sheet_id.startswith("gs://"):
            tabs = await self._read_gcs_workbook_tabs(sheet_id)
            rows: list[list[str]] = []
            for cand in TAB5_COUNTRY_OVERRIDES_ALIASES:
                if cand in tabs:
                    rows = tabs[cand]
                    break
            return parse_country_overrides_with_diagnostics(rows)
        rows = await self._read_range(sheet_id, f"{TAB5_COUNTRY_OVERRIDES_TITLE}!{TAB5_A1_RANGE}")
        return parse_country_overrides_with_diagnostics(rows)

    async def read_country_overrides(self, sheet_id: str) -> List[CountryOverrideProfile]:
        profiles, _ = await self.read_country_overrides_with_diagnostics(sheet_id)
        return profiles

    async def read_scheduled_eval_rules_with_diagnostics(
        self, sheet_id: str
    ) -> tuple[List[ScheduledEvalRule], List[ScheduledEvalRowError]]:
        """Reads `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`) rows and returns `(valid_rules, row_errors)`."""
        if not sheet_id:
            return [], []
        if sheet_id.startswith("gs://"):
            tabs = await self._read_gcs_workbook_tabs(sheet_id)
            rows = tabs.get(self.TAB3_EVAL_TITLE, [])
            prompt_tabs = [t for t in tabs.keys() if t.startswith("Prompt_")]
            return parse_scheduled_eval_rules_with_diagnostics(
                rows, available_prompt_tabs=prompt_tabs
            )
        try:
            a1 = f"{self.TAB3_EVAL_TITLE}!A1:J200"
            _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{a1}", None)
            rows = await self._read_range(sheet_id, a1)
            return parse_scheduled_eval_rules_with_diagnostics(rows)
        except Exception as exc:
            logger.info(
                "Scheduled eval tab %s not present or unreadable on %s: %s",
                self.TAB3_EVAL_TITLE,
                sheet_id,
                exc,
            )
            return [], []

    async def read_scheduled_eval_rules(self, sheet_id: str) -> List[ScheduledEvalRule]:
        """Reads `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`) rows; returns `[]` if the tab does not exist yet."""
        valid_rules, _ = await self.read_scheduled_eval_rules_with_diagnostics(sheet_id)
        return valid_rules

    async def update_scheduled_eval_row(
        self,
        sheet_id: str,
        row_index: int,
        *,
        trigger_action: Optional[str] = None,
        last_eval_report: Optional[str] = None,
    ) -> None:
        """Writes `trigger_action` (Col I) and/or `last_eval_report` (Col J) back to `Tab3_Golden_Eval` at `row_index`."""
        if not sheet_id or sheet_id.startswith("gs://") or row_index < 2:
            return
        if trigger_action is None and last_eval_report is None:
            return

        def _update() -> None:
            svc = self._open_sheets_service(30.0).spreadsheets().values()
            candidates = _alias_candidates_for_tab(self.TAB3_EVAL_TITLE)
            for idx, tab3_name in enumerate(candidates):
                try:
                    if trigger_action is not None and last_eval_report is not None:
                        svc.update(
                            spreadsheetId=sheet_id,
                            range=f"'{tab3_name}'!I{row_index}:J{row_index}",
                            valueInputOption="USER_ENTERED",
                            body={"values": [[trigger_action, last_eval_report]]},
                        ).execute(num_retries=3)
                    elif trigger_action is not None:
                        svc.update(
                            spreadsheetId=sheet_id,
                            range=f"'{tab3_name}'!I{row_index}",
                            valueInputOption="USER_ENTERED",
                            body={"values": [[trigger_action]]},
                        ).execute(num_retries=3)
                    else:
                        svc.update(
                            spreadsheetId=sheet_id,
                            range=f"'{tab3_name}'!J{row_index}",
                            valueInputOption="USER_ENTERED",
                            body={"values": [[last_eval_report]]},
                        ).execute(num_retries=3)
                    return
                except Exception as exc:
                    if idx + 1 < len(candidates) and self._http_status_of(exc) == 400:
                        continue
                    raise

        try:
            await asyncio.to_thread(_update)
            _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{self.TAB3_EVAL_TITLE}!A1:J200", None)
        except Exception as exc:
            logger.warning(
                "Failed to update Tab3 row %d on %s: %s",
                row_index,
                sheet_id,
                exc,
            )

    @staticmethod
    def _http_status_of(exc: BaseException) -> Optional[int]:
        """HTTP status of a googleapiclient `HttpError` (`None` for anything else)."""
        status = getattr(getattr(exc, "resp", None), "status", None)
        try:
            return int(status) if status is not None else None
        except (TypeError, ValueError):
            return None

    def _read_model_dropdown_options_sync(self, svc, sheet_id: str) -> tuple[str, ...]:
        """Model dropdown options for `sheet_id`: the baseline plus every model Tab0 names
        (`model_dropdown_options`), from one uncached `values.get` so operator edits show up on
        the next tick.

        A missing Tab0 (HTTP 400 `Unable to parse range`) yields the baseline only. Any other
        failure (403 / 429 / 5xx / network) is raised so the caller leaves the sheet and the memo
        untouched this tick, instead of shrinking the strict dropdowns to the baseline and
        flagging every Tab3 row that already names a Tab0 candidate.
        """
        candidates = _alias_candidates_for_tab(self.TAB0_TITLE)
        resp = None
        for idx, tab0_name in enumerate(candidates):
            try:
                resp = (
                    svc.spreadsheets()
                    .values()
                    .get(
                        spreadsheetId=sheet_id,
                        range=f"'{tab0_name}'!{TAB0_MODEL_CANDIDATES_RANGE}",
                    )
                    .execute(num_retries=3)
                )
                break
            except Exception as exc:
                if self._http_status_of(exc) == 400:
                    if idx + 1 < len(candidates):
                        continue
                    logger.warning(
                        "Tab %r of %s is not readable (%s); model dropdowns keep the baseline list only",
                        self.TAB0_TITLE,
                        sheet_id,
                        exc,
                    )
                    return tuple(default_model_dropdown_options())
                raise
        rows = [[str(c) for c in r] for r in ((resp or {}).get("values") or [])]
        return tuple(model_dropdown_options(rows))

    def _add_missing_v21_config_sync(self, svc: Any, sheet_id: str, meta: dict) -> None:
        """Upgrade of an existing Master Sheet: appends the missing `TAB0_V21_ROWS` below the last used Tab0
        row and names Tab5 column G `Zone_Keywords`. Only empty cells are written, never a cell with content."""
        props = {str((s.get("properties") or {}).get("title") or ""): s["properties"] for s in meta.get("sheets") or []}
        values = svc.spreadsheets().values()

        def _rows(title: str, a1: str) -> List[List[str]]:
            resp = values.get(spreadsheetId=sheet_id, range=f"'{title}'!{a1}").execute(num_retries=3)
            return [[str(c) for c in r] for r in resp.get("values", [])]

        tab0 = next((t for t in TAB0_ALIASES if t in props), None)
        if tab0 is not None:
            rows = _rows(tab0, TAB0_POINTER_RANGE)
            present = {r[0].strip() for r in rows if r}
            missing = [list(r) for r in TAB0_V21_ROWS if r[0] not in present]
            last = max((i for i, r in enumerate(rows, start=1) if any(c.strip() for c in r)), default=0)
            if missing and last:
                if last + len(missing) > 60:
                    logger.warning("Tab0 of %s is full (%d rows); add these rows by hand: %s", sheet_id, last,
                                   ", ".join(r[0] for r in missing))
                else:
                    values.update(
                        spreadsheetId=sheet_id,
                        range=f"'{tab0}'!A{last + 1}",
                        valueInputOption="RAW",
                        body={"values": missing},
                    ).execute(num_retries=3)
                    logger.info("Added Tab0 rows to %s: %s", sheet_id, ", ".join(r[0] for r in missing))

        tab5 = next((t for t in TAB5_COUNTRY_OVERRIDES_ALIASES if t in props), None)
        if tab5 is not None:
            rows = _rows(tab5, "A1:F1")
            if not rows or len(rows[0]) != 6 or rows[0][0].strip().casefold() not in {"country_code", "国家代码", "国家"}:
                return
            columns = int((props[tab5].get("gridProperties") or {}).get("columnCount") or 26)
            if columns < 7:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{"appendDimension": {
                        "sheetId": props[tab5]["sheetId"], "dimension": "COLUMNS", "length": 7 - columns}}]},
                ).execute(num_retries=3)
            elif any(c.strip() for r in _rows(tab5, "G1:G200") for c in r):
                return  # already there, or the customer keeps notes in this column
            values.update(
                spreadsheetId=sheet_id,
                range=f"'{tab5}'!G1",
                valueInputOption="RAW",
                body={"values": [[COUNTRY_OVERRIDE_HEADERS[6]]]},
            ).execute(num_retries=3)
            logger.info("Added Tab5 column %s to %s", COUNTRY_OVERRIDE_HEADERS[6], sheet_id)

    async def ensure_master_sheet_validations(
        self, sheet_id: str, *, force: bool = False
    ) -> bool:
        """Idempotently migrates legacy `Tab2_Scheduled_Jobs` rows to the Singapore-time (SGT) dropdown schema,
        migrates or auto-creates `Tab3_Golden_Eval` (10-column 3-path schema), and applies native
        Google Sheets `setDataValidation` rules across Tab 0, Prompt_*, Tab 2, and Tab 3.

        The model dropdowns (Tab0 B3:B4, Tab3 column D) list the baseline models plus every model
        named in Tab0 (`collect_model_candidates_from_tab0`). Tab0 is re-read on every call; the
        whole-sheet work only runs when that list differs from the one last applied to `sheet_id`
        (`_VALID_SHEET_CACHE`) or `force=True`.
        """
        if not sheet_id or sheet_id.startswith("gs://"):
            return False

        def _migrate_and_validate_sync() -> tuple[tuple[str, ...], bool]:
            svc = self._open_sheets_service(30.0)
            models = self._read_model_dropdown_options_sync(svc, sheet_id)
            if not force and _VALID_SHEET_CACHE.get(sheet_id) == models:
                return models, False
            meta = svc.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
            tab_titles = {
                str((s.get("properties") or {}).get("title") or "")
                for s in (meta.get("sheets") or [])
            }
            tab2_existing = next((t for t in TAB2_ALIASES if t in tab_titles), None)
            if tab2_existing is not None:
                resp = (
                    svc.spreadsheets()
                    .values()
                    .get(spreadsheetId=sheet_id, range=f"'{tab2_existing}'!A1:J200")
                    .execute(num_retries=3)
                )
                raw_rows = [[str(c) for c in r] for r in resp.get("values", [])]
                changed, migrated_rows = migrate_tab2_rows_to_utc_schema(raw_rows)
                if changed and migrated_rows:
                    svc.spreadsheets().values().clear(
                        spreadsheetId=sheet_id,
                        range=f"'{tab2_existing}'!A1:J200",
                        body={},
                    ).execute(num_retries=3)
                    svc.spreadsheets().values().update(
                        spreadsheetId=sheet_id,
                        range=f"'{tab2_existing}'!A1",
                        valueInputOption="RAW",
                        body={"values": migrated_rows},
                    ).execute(num_retries=3)

            tab3_existing = next((t for t in TAB3_ALIASES if t in tab_titles), None)
            if tab3_existing is None:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={
                        "requests": [
                            {
                                "addSheet": {
                                    "properties": {
                                        "title": self.TAB3_EVAL_TITLE,
                                        "gridProperties": {"frozenRowCount": 1},
                                    }
                                }
                            }
                        ]
                    },
                ).execute(num_retries=3)
                svc.spreadsheets().values().update(
                    spreadsheetId=sheet_id,
                    range=f"'{self.TAB3_EVAL_TITLE}'!A1",
                    valueInputOption="RAW",
                    body={
                        "values": [
                            list(EVAL_WORKBENCH_HEADERS),
                            list(DEFAULT_TAB3_SAMPLE_ROW),
                        ]
                    },
                ).execute(num_retries=3)
                meta = svc.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
            else:
                resp_t3 = (
                    svc.spreadsheets()
                    .values()
                    .get(spreadsheetId=sheet_id, range=f"'{tab3_existing}'!A1:J200")
                    .execute(num_retries=3)
                )
                raw_t3 = [[str(c) for c in r] for r in resp_t3.get("values", [])]
                changed_t3, migrated_t3 = migrate_tab3_rows_to_3path_schema(raw_t3)
                if changed_t3 and migrated_t3:
                    svc.spreadsheets().values().clear(
                        spreadsheetId=sheet_id,
                        range=f"'{tab3_existing}'!A1:J200",
                        body={},
                    ).execute(num_retries=3)
                    svc.spreadsheets().values().update(
                        spreadsheetId=sheet_id,
                        range=f"'{tab3_existing}'!A1",
                        valueInputOption="RAW",
                        body={"values": migrated_t3},
                    ).execute(num_retries=3)

            tab4_existing = next((t for t in TAB4_ALIASES if t in tab_titles), None)
            if tab4_existing is None:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={
                        "requests": [
                            {
                                "addSheet": {
                                    "properties": {
                                        "title": self.TAB4_SPOT_CHECK_TITLE,
                                        "gridProperties": {"frozenRowCount": 1},
                                    }
                                }
                            }
                        ]
                    },
                ).execute(num_retries=3)
                svc.spreadsheets().values().update(
                    spreadsheetId=sheet_id,
                    range=f"'{self.TAB4_SPOT_CHECK_TITLE}'!A1",
                    valueInputOption="RAW",
                    body={
                        "values": [
                            list(SHEET_RULE_HEADER),
                            list(DEFAULT_TAB4_SAMPLE_ROW),
                        ]
                    },
                ).execute(num_retries=3)
                meta = svc.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
                tab_titles = {
                    str((s.get("properties") or {}).get("title") or "")
                    for s in (meta.get("sheets") or [])
                }

            # M4 (F-09 / F-25): auto-create `Tab5_Country_Overrides` (exact-name match only, so a legacy
            # `Tab5_Portal_Links` tab is never touched) with the 7-column header + PAUSED samples.
            tab_titles = {
                str((s.get("properties") or {}).get("title") or "")
                for s in (meta.get("sheets") or [])
            }
            tab5_existing = next(
                (t for t in TAB5_COUNTRY_OVERRIDES_ALIASES if t in tab_titles), None
            )
            if tab5_existing is None:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={
                        "requests": [
                            {
                                "addSheet": {
                                    "properties": {
                                        "title": TAB5_COUNTRY_OVERRIDES_TITLE,
                                        "gridProperties": {"frozenRowCount": 1},
                                    }
                                }
                            }
                        ]
                    },
                ).execute(num_retries=3)
                svc.spreadsheets().values().update(
                    spreadsheetId=sheet_id,
                    range=f"'{TAB5_COUNTRY_OVERRIDES_TITLE}'!A1",
                    valueInputOption="RAW",
                    body={
                        "values": [
                            list(COUNTRY_OVERRIDE_HEADERS),
                            *[list(r) for r in DEFAULT_TAB5_SAMPLE_ROWS],
                        ]
                    },
                ).execute(num_retries=3)
                meta = svc.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)

            try:
                self._add_missing_v21_config_sync(svc, sheet_id, meta)
            except Exception as exc:  # the new rows are optional: never block the rest of the maintenance
                logger.warning("Could not add the v2.1 settings to %s: %s", sheet_id, exc)

            reqs = build_master_sheet_validation_requests(meta, model_versions=list(models))
            if reqs:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": reqs},
                ).execute(num_retries=3)
            logger.info(
                "Applied master sheet validations on %s; model dropdown options: %s",
                sheet_id,
                ", ".join(models),
            )
            return models, True

        try:
            models, applied = await asyncio.to_thread(_migrate_and_validate_sync)
            _VALID_SHEET_CACHE[sheet_id] = models
            if applied:
                _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{self.TAB2_SCHEDULED_TITLE}!A1:J200", None)
                _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{self.TAB3_EVAL_TITLE}!A1:J200", None)
                _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{self.TAB4_SPOT_CHECK_TITLE}!A1:J100", None)
                _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{TAB5_COUNTRY_OVERRIDES_TITLE}!{TAB5_A1_RANGE}", None)
            return True
        except Exception as exc:
            logger.warning(
                "Could not apply master sheet validations on %s: %s", sheet_id, exc
            )
            return False

    async def update_scheduled_rule_status(
        self, sheet_id: str, row_index: int, status_text: str
    ) -> None:
        """Writes `status_text` back to column I (`Last_Run_Status`) of `Tab2_Scheduled_Jobs` at `row_index`."""
        if not sheet_id or sheet_id.startswith("gs://") or row_index < 2:
            return

        def _update() -> None:
            svc = self._open_sheets_service(30.0).spreadsheets().values()
            candidates = _alias_candidates_for_tab(self.TAB2_SCHEDULED_TITLE)
            for idx, tab2_name in enumerate(candidates):
                try:
                    svc.update(
                        spreadsheetId=sheet_id,
                        range=f"'{tab2_name}'!I{row_index}",
                        valueInputOption="USER_ENTERED",
                        body={"values": [[status_text]]},
                    ).execute(num_retries=3)
                    return
                except Exception as exc:
                    if idx + 1 < len(candidates) and self._http_status_of(exc) == 400:
                        continue
                    raise

        try:
            await asyncio.to_thread(_update)
            _SHEET_RANGE_CACHE.pop(f"{sheet_id}:{self.TAB2_SCHEDULED_TITLE}!A1:J200", None)
        except Exception as exc:
            logger.warning(
                "Failed to update Tab2 Last_Run_Status at row %d on %s: %s",
                row_index,
                sheet_id,
                exc,
            )


def _tab4_empty_message(clean_tab: str) -> str:
    return (
        f"Master Sheet tab `{clean_tab}` (`{TAB4_SPOT_CHECK_TITLE}`) is currently empty "
        f"(no valid SOP rule rows found). Please paste or enter at least 1 SOP rule to spot-check/test "
        f"in tab `{clean_tab}` (Column A `Rule_ID` cannot be empty) before starting a targeted test."
    )


class PromptManager:
    """Loads active Prompt & Model versions from Google Sheets with 0.1s rollback."""

    def __init__(
        self,
        sheet_client: Optional[SheetClientProtocol] = None,
        known_valid_models: Optional[set[str]] = None,
        yaml_path: Optional[Path] = None,
    ) -> None:
        self._sheet_client: Optional[SheetClientProtocol] = (
            sheet_client if sheet_client is not None else GoogleSheetsConfigClient()
        )
        self._yaml_path = yaml_path
        # Models allowed to skip the live probe. Seeded from config (FALLBACK_MODEL_VERSION, set by
        # IaC) instead of a hardcoded version list; anything else is probed once, then remembered.
        self._known_valid_models: set[str] = (
            set(known_valid_models) if known_valid_models else {config.fallback_model_version}
        )
        self.last_scheduled_rule_errors: List[ScheduledRuleRowError] = []
        self.last_scheduled_eval_errors: List[ScheduledEvalRowError] = []

    async def _probe_single_model(self, candidate: str) -> bool:
        if not candidate:
            return False
        if candidate in self._known_valid_models:
            return True
        client = await get_genai_client()
        await asyncio.wait_for(
            asyncio.to_thread(client.models.generate_content, model=candidate, contents="1"),
            timeout=20.0,
        )
        self._known_valid_models.add(candidate)
        return True

    async def resolve_and_probe_model(
        self, requested_model: str, fallback_model: str
    ) -> tuple[str, Optional[str]]:
        """Verifies `requested_model` is valid and cascades to verified `fallback_model` or `config.fallback_model_version`."""
        cleaned = (requested_model or "").strip()
        effective_fallback = (fallback_model or "").strip() or config.fallback_model_version
        if not cleaned:
            return (
                effective_fallback,
                "⚠️ [Tab 0] Model version not specified; automatically using fallback model "
                + effective_fallback,
            )

        if cleaned.upper() == "AUTO_LATEST_FLASH":
            warning = (
                f"⚠️ Blocked AUTO_LATEST_FLASH blind auto-switch mode (prevents silent production accuracy drift); "
                f"locked to governed fallback model {effective_fallback}"
            )
            logger.warning(warning)
            return effective_fallback, warning

        try:
            await self._probe_single_model(cleaned)
            return cleaned, None
        except Exception as exc:
            # Also verify the Sheet-supplied fallback_model so a stale Sheet Fallback_Model_Version
            # (e.g. retired gemini-1.5-flash-002 in asia-southeast1) never slips through unprobed.
            chosen_fallback = effective_fallback
            if chosen_fallback == cleaned:
                chosen_fallback = config.fallback_model_version
            else:
                try:
                    await self._probe_single_model(chosen_fallback)
                except Exception:
                    chosen_fallback = config.fallback_model_version
            warning = (
                f"⚠️ Configured model '{cleaned}' failed health probe ({exc.__class__.__name__}); "
                f"automatically fell back to fallback model {chosen_fallback}"
            )
            logger.warning(warning)
            return chosen_fallback, warning

    async def load_active_config(self, sheet_id: Optional[str] = None) -> PromptModelConfig:
        """Reads `[Tab 0]` pointers (`Active_Prompt_Version` & `Active_Model_Version`) in real time."""
        # `None` => use the Terraform/Cloud Run-injected default sheet.
        # `""`   => caller deliberately opted out of Sheets; stay on the bundled baseline.
        if sheet_id is None:
            if config.master_prompt_sheet_id:
                target_sheet_id = config.master_prompt_sheet_id
            else:
                # Zero-GWS deployments (main.tf master_prompt_sheet_id = "") have no Sheet at all.
                logger.info(
                    "MASTER_PROMPT_SHEET_ID not configured (Zero-GWS mode); using built-in V25 baseline rule library directly."
                )
                target_sheet_id = ""
        elif sheet_id.strip():
            target_sheet_id = extract_spreadsheet_id(sheet_id)
        else:
            target_sheet_id = ""
        active_prompt_ver = config.default_prompt_version
        requested_model_ver = config.fallback_model_version
        fallback_model_ver = config.fallback_model_version
        yaml_targets, rules = await asyncio.to_thread(load_rules_from_yaml, self._yaml_path)
        switches = RuntimeSwitches()

        if not target_sheet_id:
            # The ONLY branch allowed to use the bundled DEFAULT_CHAGEE_V25_RULES (explicit Zero-GWS opt-out).
            prompt_source = "bundled_zero_gws"
        else:
            if self._sheet_client is None:
                raise MasterSheetConfigError(
                    f"Master SOP source {target_sheet_id!r} is configured but no sheet client is available"
                )
            try:
                active_prompt_ver, requested_model_ver, fallback_model_ver, rules, switches = await asyncio.wait_for(
                    self._read_active_sheet_config(target_sheet_id, active_prompt_ver, requested_model_ver, fallback_model_ver),
                    timeout=MASTER_SHEET_OUTER_TIMEOUT_SEC,
                )
            except MasterSheetConfigError:
                raise
            except Exception as exc:
                transient_err = (
                    exc
                    if isinstance(exc, MasterSheetUnavailableError)
                    else MasterSheetUnavailableError(
                        f"Master SOP source {target_sheet_id!r} unavailable ({exc.__class__.__name__}: {exc})"
                    )
                )
                failed_ver = getattr(exc, "_cctv_active_prompt_version", "")
                cache_key = _cache_key_tab(failed_ver) if failed_ver else _LKG_ACTIVE_KEY
                cached = _lookup_last_known_good(target_sheet_id, cache_key)
                if cached is None:
                    raise transient_err from exc
                cached_iso, cfg = cached
                note = (
                    f"⚠️ Master SOP Sheet temporarily unreachable ({transient_err}); using the in-process "
                    f"snapshot of {cfg.active_prompt_version} cached at {cached_iso}"
                )
                logger.warning(note)
                return cfg.model_copy(
                    update={
                        "prompt_source": f"cache@{cached_iso}/{cfg.active_prompt_version}",
                        "model_fallback_warning": " | ".join(
                            x for x in (cfg.model_fallback_warning, note) if x
                        ),
                    }
                )
            prompt_source = f"master_sheet/{active_prompt_ver}"

        resolved_model, model_warning = await self.resolve_and_probe_model(
            requested_model_ver, fallback_model_ver
        )
        pack, scan_targets, extra_warning = await self._resolve_prompt_pack(switches, yaml_targets)
        sys_instruction = render_v25_system_instruction(
            active_prompt_ver,
            rules,
            visual_scan_targets=scan_targets,
            pack=pack,
            face_contacts=_face_contacts_wanted(switches, rules),
        )

        cfg = PromptModelConfig(
            active_prompt_version=active_prompt_ver,
            active_model_version=resolved_model,
            fallback_model_version=fallback_model_ver,
            model_fallback_warning=_join_warnings(model_warning, extra_warning),
            visual_scan_targets=scan_targets,
            rules=rules,
            system_instruction=sys_instruction,
            prompt_source=prompt_source + ("" if pack.version == prompt_store.BUNDLED_VERSION else f"+prompts/{pack.version}"),
            switches=switches,
            system_prompt_version=pack.version,
            prompt_pack=pack,
        )
        if target_sheet_id:
            _store_last_known_good(target_sheet_id, (_LKG_ACTIVE_KEY, _cache_key_tab(active_prompt_ver)), cfg)
        return cfg

    async def load_active_prompt_pack(self) -> PromptPack:
        """The prompt pack named by Tab0 `System_Prompt_Version` of the configured SOP source."""
        source = config.effective_sop_source()
        if not source or self._sheet_client is None:
            return bundled_pack()
        pointers = await self._sheet_client.read_tab0_pointers(source)
        return await prompt_store.load_prompt_pack(parse_runtime_switches(pointers).system_prompt_version)

    async def _resolve_prompt_pack(
        self, switches: RuntimeSwitches, yaml_targets: List[VisualScanTarget]
    ) -> tuple[PromptPack, List[VisualScanTarget], str]:
        """(prompt pack of `System_Prompt_Version`, its visual scan targets, warnings for the report).

        Also switches the second check off when its model does not answer, so a typo in the cell costs one
        warning instead of a failed question per alert."""
        if switches.second_check_model:
            try:
                await self._probe_single_model(switches.second_check_model)
            except Exception as exc:
                if _is_transient_error(exc):
                    logger.warning("Second check model probe failed transiently (%s); keeping it on", exc)
                else:
                    switches.warnings.append(
                        f"⚠️ Tab0 {TAB0_SECOND_CHECK_MODEL} '{switches.second_check_model}' cannot be used "
                        f"({exc.__class__.__name__}); this run has no second check"
                    )
                    switches.second_check_model = ""
        pack = await prompt_store.load_prompt_pack(switches.system_prompt_version)
        targets = yaml_targets if self._yaml_path is not None else scan_targets_of(pack)
        return pack, targets, _join_warnings(pack.warning, *switches.warnings) or ""

    async def _read_active_sheet_config(
        self,
        target_sheet_id: str,
        active_prompt_ver: str,
        requested_model_ver: str,
        fallback_model_ver: str,
    ) -> tuple[str, str, str, List[SopRuleItem], RuntimeSwitches]:
        """Tab0 pointers + the active rules tab under ONE shared 45s monotonic deadline.

        A transient failure after Tab0 succeeded is tagged with the resolved tab name
        (`_cctv_active_prompt_version`) so the caller only serves a snapshot of THAT tab."""
        assert self._sheet_client is not None
        deadline = _monotonic() + MASTER_SHEET_DEADLINE_SEC
        client = self._sheet_client
        pointers = await call_master_sheet_with_deadline(
            "Tab0 pointer read",
            lambda: client.read_tab0_pointers(target_sheet_id),
            deadline=deadline,
            sheet_id=target_sheet_id,
        )
        active_prompt_ver = pointers.get("Active_Prompt_Version") or active_prompt_ver
        requested_model_ver = pointers.get("Active_Model_Version") or requested_model_ver
        fallback_model_ver = pointers.get("Fallback_Model_Version") or fallback_model_ver
        try:
            tab_rules = await call_master_sheet_with_deadline(
                f"rules tab {active_prompt_ver!r} read",
                lambda: client.read_prompt_tab_rules(target_sheet_id, active_prompt_ver),
                deadline=deadline,
                sheet_id=target_sheet_id,
            )
        except MasterSheetConfigError:
            raise
        except MasterSheetUnavailableError as exc:
            exc._cctv_active_prompt_version = active_prompt_ver  # type: ignore[attr-defined]
            raise
        if not tab_rules:
            raise MasterSheetConfigError(
                f"Master SOP source {target_sheet_id!r} tab {active_prompt_ver!r} returned 0 valid SOP rules"
            )
        return active_prompt_ver, requested_model_ver, fallback_model_ver, list(tab_rules), parse_runtime_switches(pointers)

    async def load_country_overrides(self, sheet_id: Optional[str] = None) -> List[CountryOverrideProfile]:
        """All `Tab5_Country_Overrides` profiles of the SOP source (design §4.1 / §4.3).

        `load_active_config` keeps its signature; callers combine both. Zero-GWS (`""`) and a missing tab
        -> `[]` (global baseline). A transient outage serves the in-process snapshot younger than 1800s
        (same policy as the rules LKG); without one it degrades to `[]` (the stricter global rules).
        """
        if sheet_id is None:
            target = config.master_prompt_sheet_id or ""
        elif sheet_id.strip():
            target = extract_spreadsheet_id(sheet_id)
        else:
            target = ""
        if not target or self._sheet_client is None:
            return []
        reader = getattr(self._sheet_client, "read_country_overrides", None)
        if not callable(reader):
            return []
        deadline = _monotonic() + MASTER_SHEET_DEADLINE_SEC
        try:
            profiles = await asyncio.wait_for(
                call_master_sheet_with_deadline(
                    "Tab5 country overrides read",
                    lambda: reader(target),
                    deadline=deadline,
                    sheet_id=target,
                ),
                timeout=MASTER_SHEET_OUTER_TIMEOUT_SEC,
            )
        except MasterSheetConfigError as exc:
            logger.info(
                "Country override tab %s not present or not readable on %s (%s); using global baseline rules",
                TAB5_COUNTRY_OVERRIDES_TITLE,
                target,
                exc,
            )
            _COUNTRY_OVERRIDES_LKG_CACHE[target] = (_monotonic(), [])
            return []
        except Exception as exc:
            hit = _COUNTRY_OVERRIDES_LKG_CACHE.get(target)
            if hit is not None and _monotonic() - hit[0] < _LAST_KNOWN_GOOD_CACHE_TTL_SEC:
                logger.warning(
                    "Country overrides of %s temporarily unreadable (%s: %s); serving in-process snapshot",
                    target,
                    exc.__class__.__name__,
                    exc,
                )
                return [p.model_copy() for p in hit[1]]
            if hit is not None:
                _COUNTRY_OVERRIDES_LKG_CACHE.pop(target, None)
            logger.warning(
                "Country overrides of %s unavailable (%s: %s) and no fresh snapshot; using global baseline rules",
                target,
                exc.__class__.__name__,
                exc,
            )
            return []
        out = [p for p in (profiles or []) if isinstance(p, CountryOverrideProfile)]
        _COUNTRY_OVERRIDES_LKG_CACHE[target] = (_monotonic(), [p.model_copy() for p in out])
        return out

    async def sync_available_models_to_catalog(
        self,
        sheet_id: str,
        existing_catalog: List[str],
        discovered_models: Optional[List[str]] = None,
    ) -> List[str]:
        """Scans available Gemini Flash models and appends ONLY to candidate catalog."""
        if discovered_models is None:
            try:
                client = await get_genai_client()
                raw_models = await asyncio.wait_for(
                    asyncio.to_thread(lambda: list(client.models.list())),
                    timeout=10.0,
                )
                discovered_models = [
                    m.name.split("/")[-1]
                    for m in raw_models
                    if m.name and "gemini" in m.name.lower() and "flash" in m.name.lower()
                ]
            except Exception as exc:
                logger.warning("Could not list models from API: %s", exc)
                discovered_models = []

        existing_set = set(existing_catalog)
        newly_found = [m for m in discovered_models if m not in existing_set]
        if newly_found and self._sheet_client is not None and sheet_id:
            await asyncio.wait_for(
                self._sheet_client.append_available_models(sheet_id, newly_found),
                timeout=10.0,
            )
        return newly_found

    def _resolve_target_sheet_id(self, sheet_id: Optional[str] = None) -> str:
        if sheet_id is None:
            return config.master_prompt_sheet_id or ""
        if sheet_id.strip():
            return extract_spreadsheet_id(sheet_id)
        return ""

    async def ensure_master_sheet_validations(
        self, sheet_id: Optional[str] = None, *, force: bool = False
    ) -> bool:
        """Ensures `Tab2_Scheduled_Jobs` is migrated to the Singapore-time (SGT) schema and native Google Sheets
        dropdown/formula validations are applied across the Master Config Sheet.
        """
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        if not target_sheet_id or self._sheet_client is None:
            return False
        ensurer = getattr(self._sheet_client, "ensure_master_sheet_validations", None)
        if not callable(ensurer):
            return False
        return await asyncio.wait_for(ensurer(target_sheet_id, force=force), timeout=20.0)

    async def load_scheduled_rules_with_diagnostics(
        self, sheet_id: Optional[str] = None
    ) -> tuple[List[ScheduledAuditRule], List[ScheduledRuleRowError]]:
        """Loads all rows from `[Tab 2: Scheduled Inspection Jobs]` (`Tab2_Scheduled_Jobs`) along with any row validation errors."""
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        if not target_sheet_id or self._sheet_client is None:
            self.last_scheduled_rule_errors = []
            return [], []
        diag_reader = getattr(self._sheet_client, "read_scheduled_rules_with_diagnostics", None)
        if callable(diag_reader):
            rules, errors = await asyncio.wait_for(diag_reader(target_sheet_id), timeout=15.0)
            self.last_scheduled_rule_errors = list(errors)
            return rules, errors
        reader = getattr(self._sheet_client, "read_scheduled_rules", None)
        if callable(reader):
            rules = await asyncio.wait_for(reader(target_sheet_id), timeout=15.0)
            self.last_scheduled_rule_errors = []
            return rules, []
        self.last_scheduled_rule_errors = []
        return [], []

    async def load_scheduled_rules(self, sheet_id: Optional[str] = None) -> List[ScheduledAuditRule]:
        """Loads all rows from `[Tab 2: Scheduled Inspection Jobs]` (`Tab2_Scheduled_Jobs`)."""
        rules, errors = await self.load_scheduled_rules_with_diagnostics(sheet_id)
        self.last_scheduled_rule_errors = list(errors)
        return rules

    async def update_scheduled_rule_status(
        self, row_index: int, status_text: str, sheet_id: Optional[str] = None
    ) -> None:
        """Updates column I (`Last_Run_Status`) for a rule row in `[Tab 2: Scheduled Inspection Jobs]`."""
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        if not target_sheet_id or self._sheet_client is None:
            return
        updater = getattr(self._sheet_client, "update_scheduled_rule_status", None)
        if not callable(updater):
            return
        await asyncio.wait_for(updater(target_sheet_id, row_index, status_text), timeout=10.0)

    async def load_config_for_tab(
        self,
        prompt_tab_name: str,
        model_version: str = "",
        sheet_id: Optional[str] = None,
        *,
        probe_model: bool = True,
    ) -> PromptModelConfig:
        """Loads a specific `Prompt_*` tab or `Tab4_Spot_Check` and `model_version` directly from the Master SOP Sheet.

        Used by `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`) and `[Tab 4: Targeted Spot-Check]` (`Tab4_Spot_Check`).
        When `model_version` is omitted/empty, inherits `Active_Model_Version` / `Fallback_Model_Version`
        from `[Tab 0]` so spot-checks and new-SOP tests automatically run on the active production model.
        """
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        clean_tab = (prompt_tab_name or "").strip()
        is_spot_check_tab = clean_tab in TAB4_ALIASES
        clean_model = (model_version or "").strip()
        requested_model = clean_model
        fallback_model_ver = config.fallback_model_version
        yaml_targets, bundled_rules = await asyncio.to_thread(load_rules_from_yaml, self._yaml_path)
        switches = RuntimeSwitches()

        rules: List[SopRuleItem] = []
        prompt_source = "bundled_zero_gws"
        if target_sheet_id and self._sheet_client is None:
            # M2-H-03: a configured (non-empty) sheet_id must never silently fall back to bundled rules.
            raise MasterSheetConfigError(
                f"Master SOP source {target_sheet_id!r} is configured but no Sheets client is available "
                f"to load tab {clean_tab!r}; refusing to silently fall back to bundled rules"
            )
        if target_sheet_id:
            try:
                clean_model, fallback_model_ver, rules, switches = await asyncio.wait_for(
                    self._read_tab_sheet_config(target_sheet_id, clean_tab, clean_model, is_spot_check_tab),
                    timeout=MASTER_SHEET_OUTER_TIMEOUT_SEC,
                )
            except MasterSheetConfigError:
                raise
            except Exception as exc:
                transient_err = (
                    exc
                    if isinstance(exc, MasterSheetUnavailableError)
                    else MasterSheetUnavailableError(
                        f"Master SOP source {target_sheet_id!r} unavailable while loading tab "
                        f"{clean_tab!r} ({exc.__class__.__name__}: {exc})"
                    )
                )
                cached = _lookup_last_known_good(target_sheet_id, _cache_key_tab(clean_tab))
                if cached is None:
                    raise transient_err from exc
                cached_iso, cfg = cached
                note = (
                    f"⚠️ Master SOP Sheet temporarily unreachable ({transient_err}); using the in-process "
                    f"snapshot of {clean_tab} cached at {cached_iso}"
                )
                logger.warning(note)
                update: dict[str, Any] = {
                    "prompt_source": f"cache@{cached_iso}/{cfg.active_prompt_version}",
                    "model_fallback_warning": " | ".join(x for x in (cfg.model_fallback_warning, note) if x),
                }
                if requested_model and requested_model != cfg.active_model_version:
                    update["active_model_version"] = requested_model
                return cfg.model_copy(update=update)
            prompt_source = f"master_sheet/{clean_tab}"
        elif clean_tab == config.default_prompt_version or clean_tab in PROMPT_TAB_ALIASES:
            rules = bundled_rules
        elif is_spot_check_tab:
            rules = parse_rules_from_sheet_rows(
                [list(SHEET_RULE_HEADER), list(DEFAULT_TAB4_SAMPLE_ROW)]
            )

        if not clean_model:
            clean_model = config.fallback_model_version

        if not rules:
            if is_spot_check_tab:
                raise MasterSheetConfigError(_tab4_empty_message(clean_tab))
            raise MasterSheetConfigError(
                f"No valid SOP rule tab named '{clean_tab}' was found in the Master Sheet (or the tab is empty)"
            )

        if probe_model:
            resolved_model, model_warning = await self.resolve_and_probe_model(
                clean_model, fallback_model_ver
            )
        else:
            resolved_model, model_warning = clean_model, None
        pack, scan_targets, extra_warning = await self._resolve_prompt_pack(switches, yaml_targets)
        sys_instruction = render_v25_system_instruction(
            clean_tab,
            rules,
            visual_scan_targets=scan_targets,
            is_spot_check=is_spot_check_tab,
            pack=pack,
            face_contacts=_face_contacts_wanted(switches, rules),
        )
        cfg = PromptModelConfig(
            active_prompt_version=clean_tab,
            active_model_version=resolved_model,
            fallback_model_version=fallback_model_ver,
            model_fallback_warning=_join_warnings(model_warning, extra_warning),
            visual_scan_targets=scan_targets,
            rules=rules,
            system_instruction=sys_instruction,
            prompt_source=prompt_source + ("" if pack.version == prompt_store.BUNDLED_VERSION else f"+prompts/{pack.version}"),
            switches=switches,
            system_prompt_version=pack.version,
            prompt_pack=pack,
        )
        if target_sheet_id and self._sheet_client is not None:
            _store_last_known_good(target_sheet_id, (_cache_key_tab(clean_tab),), cfg)
        return cfg

    async def _read_tab_sheet_config(
        self,
        target_sheet_id: str,
        clean_tab: str,
        clean_model: str,
        is_spot_check_tab: bool,
    ) -> tuple[str, str, List[SopRuleItem], RuntimeSwitches]:
        """(model, fallback_model, rules, Tab0 switches) for one tab under ONE shared 45s monotonic deadline.

        Tab0 supplies the v2.1 switches and, when none was requested, the model; a Tab0 failure keeps the
        configured fallback model with a warning (the rules tab decides success). A missing Tab4 gets
        one `ensure_master_sheet_validations(force=True)` auto-create and one re-read; 0 rules is a
        configuration error (fast-fail, never served from cache)."""
        assert self._sheet_client is not None
        client = self._sheet_client
        deadline = _monotonic() + MASTER_SHEET_DEADLINE_SEC
        fallback_model_ver = config.fallback_model_version
        switches = RuntimeSwitches()
        try:
            # With an explicit model Tab0 only supplies the optional switches: spend at most 10s on it.
            tab0_deadline = deadline if not clean_model else min(deadline, _monotonic() + 10.0)
            pointers = await call_master_sheet_with_deadline(
                "Tab0 model pointer read",
                lambda: client.read_tab0_pointers(target_sheet_id),
                deadline=tab0_deadline,
                sheet_id=target_sheet_id,
            )
            switches = parse_runtime_switches(pointers)
            if not clean_model:
                clean_model = (
                    pointers.get("Active_Model_Version")
                    or pointers.get("Fallback_Model_Version")
                    or config.fallback_model_version
                )
                fallback_model_ver = pointers.get("Fallback_Model_Version") or config.fallback_model_version
        except MasterSheetUnavailableError as exc:
            logger.warning("Could not read Tab0 model pointers for %s: %s", clean_tab, exc)
            clean_model = clean_model or config.fallback_model_version
            switches = RuntimeSwitches(
                warnings=[f"⚠️ Tab0 could not be read for {clean_tab}; built-in prompts were used and the second check was off"]
            )
        if is_spot_check_tab:
            for t4 in TAB4_ALIASES:
                _SHEET_RANGE_CACHE.pop(f"{target_sheet_id}:{t4}!A1:J100", None)
        try:
            tab_rules = await call_master_sheet_with_deadline(
                f"rules tab {clean_tab!r} read",
                lambda: client.read_prompt_tab_rules(target_sheet_id, clean_tab),
                deadline=deadline,
                sheet_id=target_sheet_id,
            )
        except MasterSheetUnavailableError as exc:
            # M2-H-03: only a MISSING Tab4 (HTTP 400 "Unable to parse range") with budget left gets one
            # bounded auto-create + re-read. Transient faults (5xx / timeouts / resets) and 401/403/404
            # re-raise immediately so the 45s budget and the 0-retry config contract both hold.
            cause = exc.__cause__
            missing_tab = isinstance(exc, MasterSheetConfigError) and (
                (cause is not None and _http_status_of_exc(cause) == 400)
                or "Unable to parse range" in str(cause if cause is not None else exc)
            )
            if not (is_spot_check_tab and missing_tab and deadline - _monotonic() > 2.5):
                raise
            ensure_timeout = max(2.0, min(15.0, deadline - _monotonic() - 1.0))
            try:
                await asyncio.wait_for(
                    self.ensure_master_sheet_validations(sheet_id=target_sheet_id, force=True),
                    timeout=ensure_timeout,
                )
            except MasterSheetUnavailableError:
                raise
            except (asyncio.TimeoutError, TimeoutError) as exc_t:
                raise MasterSheetUnavailableError(
                    f"Master SOP source {target_sheet_id!r} unavailable while auto-creating `{clean_tab}` "
                    f"(timed out after {ensure_timeout:.1f}s)"
                ) from exc_t
            except Exception as exc_e:
                if is_master_sheet_config_failure(exc_e):
                    raise MasterSheetConfigError(
                        f"Cannot read tab `{clean_tab}` from the Master Sheet ({exc}). "
                        f"Please confirm that `{clean_tab}` exists in the Master Sheet and contains at least 1 rule."
                    ) from exc_e
                raise MasterSheetUnavailableError(
                    f"Master SOP source {target_sheet_id!r} unavailable while auto-creating `{clean_tab}` "
                    f"({exc_e.__class__.__name__}: {exc_e})"
                ) from exc_e
            try:
                tab_rules = await call_master_sheet_with_deadline(
                    f"rules tab {clean_tab!r} re-read after auto-create",
                    lambda: client.read_prompt_tab_rules(target_sheet_id, clean_tab),
                    deadline=deadline,
                    sheet_id=target_sheet_id,
                )
            except MasterSheetConfigError as exc2:
                raise MasterSheetConfigError(
                    f"Cannot read tab `{clean_tab}` from the Master Sheet ({exc2}). "
                    f"Please confirm that `{clean_tab}` exists in the Master Sheet and contains at least 1 rule."
                ) from exc2
            except MasterSheetUnavailableError:
                raise
            except Exception as exc2:
                if exc.is_config_error or is_master_sheet_config_failure(exc2):
                    raise MasterSheetConfigError(
                        f"Cannot read tab `{clean_tab}` from the Master Sheet ({exc}). "
                        f"Please confirm that `{clean_tab}` exists in the Master Sheet and contains at least 1 rule."
                    ) from exc2
                raise MasterSheetUnavailableError(
                    f"Master SOP source {target_sheet_id!r} unavailable while auto-creating `{clean_tab}` "
                    f"({exc2.__class__.__name__}: {exc2})"
                ) from exc2
        if not tab_rules:
            if is_spot_check_tab:
                raise MasterSheetConfigError(_tab4_empty_message(clean_tab))
            raise MasterSheetConfigError(
                f"Master SOP source {target_sheet_id!r} tab {clean_tab!r} returned 0 valid SOP rules"
            )
        return clean_model, fallback_model_ver, list(tab_rules), switches

    async def load_scheduled_eval_rules_with_diagnostics(
        self, sheet_id: Optional[str] = None
    ) -> tuple[List[ScheduledEvalRule], List[ScheduledEvalRowError]]:
        """Loads all rows from `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`) along with any row validation errors."""
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        if not target_sheet_id or self._sheet_client is None:
            self.last_scheduled_eval_errors = []
            return [], []
        diag_reader = getattr(self._sheet_client, "read_scheduled_eval_rules_with_diagnostics", None)
        if callable(diag_reader):
            rules, errors = await asyncio.wait_for(diag_reader(target_sheet_id), timeout=15.0)
            self.last_scheduled_eval_errors = list(errors)
            return rules, errors
        reader = getattr(self._sheet_client, "read_scheduled_eval_rules", None)
        if callable(reader):
            rules = await asyncio.wait_for(reader(target_sheet_id), timeout=15.0)
            self.last_scheduled_eval_errors = []
            return rules, []
        self.last_scheduled_eval_errors = []
        return [], []

    async def load_scheduled_eval_rules(
        self, sheet_id: Optional[str] = None
    ) -> List[ScheduledEvalRule]:
        """Loads all rows from `[Tab 3: Golden Set Evaluation Workbench]` (`Tab3_Golden_Eval`)."""
        rules, errors = await self.load_scheduled_eval_rules_with_diagnostics(sheet_id)
        self.last_scheduled_eval_errors = list(errors)
        return rules

    async def update_scheduled_eval_row(
        self,
        row_index: int,
        *,
        trigger_action: Optional[str] = None,
        last_eval_report: Optional[str] = None,
        sheet_id: Optional[str] = None,
    ) -> None:
        """Updates `Trigger_Action` (Col I) and/or `Last_Eval_Report` (Col J) in `[Tab 3: Golden Set Evaluation Workbench]`."""
        target_sheet_id = self._resolve_target_sheet_id(sheet_id)
        if not target_sheet_id or self._sheet_client is None:
            return
        updater = getattr(self._sheet_client, "update_scheduled_eval_row", None)
        if not callable(updater):
            return
        await asyncio.wait_for(
            updater(
                target_sheet_id,
                row_index,
                trigger_action=trigger_action,
                last_eval_report=last_eval_report,
            ),
            timeout=10.0,
        )

