"""Module 2: Single-Model Agentic Video Auditor & 5-10s Evidence Clipper (`agentic_auditor.py`).

Adapts the battle-tested `Disposition` / `Status` / `Finding` schema and `_normalise_timestamp`
from `percy-han/cctv-audit/cctv_audit/analyzer/schema.py` & `video_analyzer.py`, upgraded for:
1. Video sampling per slice: agentic video understanding (`types.Part.media_processing =
   MediaProcessing.AGENTIC` on the video Part) by default when the Tab 0 `Active_Model_Version`
   is a Gemini 3.x model (`VIDEO_MEDIA_PROCESSING` defaults to `"agentic"`). A 3.x model that
   answers `400 ... Agentic video processing is not enabled for this model` is marked in
   `_AGENTIC_UNSUPPORTED_MODELS` and falls back to static sampling for the rest of the process
   (`effective_media_mode` reports which mode a model is really running in).
2. `gemini_semaphore = asyncio.Semaphore(5)` concurrency gate.
3. 100-word `carryover_state_summary` for seamless temporal stitching across 30-min segments.
4. `extract_evidence_clip()`: FFmpeg 5-10s MP4 video clipping for `FRAMEABLE = (CONFIRMED, SUSPECTED)`
   events (replacing single JPG frames so supervisors can hover-play 5-10s clips in Google Sheets).
5. Full `TokenLedgerRow` accounting (`prompt_token_count`, `thoughts_token_count`, `candidates_token_count`,
   `model_version_used`, `prompt_version_used`) aligned with SDD 1.4.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
import unicodedata
from enum import Enum
from functools import lru_cache
from pathlib import Path
import json
from typing import Any, List, Literal, Optional, Sequence

from google.genai import types
from pydantic import BaseModel, Field, create_model, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from . import prompt_store
from .config import config
from .gcp import (
    AGENTIC_NOT_ENABLED_MARKER,
    gemini_timeout_ms_for_slice,
    generate_content_with_retry,
    is_deadline_error,
)
from .gcs_gateway import build_source_video_url
from .prompt_manager import PromptModelConfig
from .prompt_store import bundled_pack, fill
from .video_ingestor import VideoSliceSegment

logger = logging.getLogger("cctv_audit.agentic_auditor")


class Status(str, Enum):
    VIOLATION = "VIOLATION"
    COMPLIANT = "COMPLIANT"
    CANNOT_DETERMINE = "CANNOT_DETERMINE"


class Disposition(str, Enum):
    """Five-tier disposition enum from `percy-han/cctv-audit` enforcing High-Recall SOP auditing."""

    CONFIRMED = "CONFIRMED"
    SUSPECTED = "SUSPECTED"
    UNVERIFIED = "UNVERIFIED"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    COMPLIANT = "COMPLIANT"


STATUS_FOR_DISPOSITION = {
    Disposition.CONFIRMED: Status.VIOLATION,
    Disposition.SUSPECTED: Status.VIOLATION,
    Disposition.UNVERIFIED: Status.VIOLATION,
    Disposition.OUT_OF_SCOPE: Status.CANNOT_DETERMINE,
    Disposition.COMPLIANT: Status.COMPLIANT,
}

# Only CONFIRMED and SUSPECTED describe a visible moment worth cutting a 5-10s MP4 clip for.
FRAMEABLE = (Disposition.CONFIRMED, Disposition.SUSPECTED)


class Severity(str, Enum):
    RED_LINE = "RED_LINE"
    NORMAL = "NORMAL"
    NONE = "NONE"


def _normalize_timestamp_status(value: object) -> str:
    """Normalizes timestamp calibration status (English or legacy Chinese) to canonical English."""
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper in ("OSD_EXACT", "EXACT") or "精确" in raw:
        return "OSD_EXACT"
    if upper in ("OSD_INTERPOLATED", "INTERPOLATED") or "插值" in raw or "推算" in raw:
        return "OSD_INTERPOLATED"
    if upper in ("UNVERIFIED_REL_TIME", "REL_TIME", "RELATIVE") or "相对时间" in raw or "无OSD" in raw or "未校验" in raw:
        return "UNVERIFIED_REL_TIME"
    return "OSD_EXACT" if raw else "UNVERIFIED_REL_TIME"


def _normalize_severity(value: object) -> str:
    """Normalizes severity label (English or legacy Chinese) to canonical English ('CRITICAL' / 'MEDIUM' / 'NONE')."""
    if isinstance(value, Severity):
        if value == Severity.RED_LINE:
            return "CRITICAL"
        if value == Severity.NORMAL:
            return "MEDIUM"
        return "NONE"
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper in ("RED_LINE", "HIGH", "CRITICAL", "SEVERE") or raw in ("红线", "高危", "严重"):
        return "CRITICAL"
    if upper in ("NORMAL", "MEDIUM", "LOW", "WARNING", "MINOR", "COMMON_DEVIATION") or raw in ("一般", "普通", "中等", "中", "低"):
        return "MEDIUM"
    return "NONE"


def _normalize_confidence(value: object) -> str:
    """Normalizes confidence label/score (English or legacy Chinese) to canonical English ('HIGH' / 'MEDIUM' / 'LOW')."""
    if isinstance(value, (int, float)):
        if float(value) >= 0.8:
            return "HIGH"
        if float(value) >= 0.5:
            return "MEDIUM"
        return "LOW"
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper in ("HIGH", "CONFIRMED") or raw in ("高", "高置信度"):
        return "HIGH"
    if upper in ("MEDIUM", "MED", "MODERATE", "SUSPECTED") or raw in ("中", "中等"):
        return "MEDIUM"
    if upper in ("LOW", "UNVERIFIED") or raw in ("低", "低置信度"):
        return "LOW"
    try:
        num = float(raw)
        return _normalize_confidence(num)
    except ValueError:
        return "MEDIUM"


VALID_SUB_ITEMS = frozenset({"", "RTE_BAREHAND", "MASK", "GLOVE_WEAR", "GLOVE_CHANGE", "OTHER"})
FULL_CLIP_MARKERS = frozenset({"FULL_CLIP", "ENTIRE_CLIP", "全片", "全程"})
UNKNOWN_TS_PLACEHOLDERS = frozenset({"", "N/A", "NA", "NONE", "NULL", "END", "UNKNOWN"})


def _format_mmss(value: object) -> str:
    """Canonical `MM:SS` for a model timestamp (`MM:SS` / `HH:MM:SS` / `M:SS`); '' when unreadable."""
    cleaned = str(value or "").strip()
    match = re.search(r"(\d{1,3}):(\d{2})(?::(\d{2}))?", cleaned)
    if not match:
        return ""
    a, b, c = match.groups()
    if c is not None:
        return f"{int(a) * 60 + int(b):02d}:{int(c):02d}"
    return f"{int(a):02d}:{int(b):02d}"


def mmss_to_seconds(value: object) -> Optional[float]:
    """Seconds of the first `MM:SS` in a timestamp string; None when unreadable/empty."""
    match = re.search(r"(\d{1,}):(\d{2})", str(value or ""))
    if not match:
        return None
    return float(int(match.group(1)) * 60 + int(match.group(2)))


def seconds_to_mmss(sec: Optional[float]) -> str:
    """`MM:SS` for a non-negative second count ('' for None)."""
    if sec is None:
        return ""
    mm, ss = divmod(int(round(max(0.0, float(sec)))), 60)
    return f"{mm:02d}:{ss:02d}"


class UnclosedCarryoverState(BaseModel):
    """One state still open in the final 10 seconds of a clip, handed to the next consecutive clip."""

    rule_id: str = Field(default="", description="SOP rule_id of the active unclosed window/state (e.g. A2, B2, B5, C8)")
    person_label: str = Field(default="", description="Cataloged Staff_ID if person-bound, else empty")
    state_code: str = Field(
        default="",
        description="Short machine key, e.g. HANDWASH_WINDOW_OPEN, SOAK_TIMER_ACTIVE, SCOOP_IN_ICE_BIN, APRON_MISPLACED",
    )
    station_or_target: str = Field(
        default="",
        description="Spatial target/equipment (e.g. ice_bin, bar_stool) so another person's independent violation is never suppressed",
    )
    trigger_timestamp_in_clip: str = Field(default="00:00", description="MM:SS in the clip where the state started")
    trigger_description: str = Field(
        default="", description="Concise visual fact verified as STILL unclosed in the final 10 seconds"
    )
    already_reported: bool = Field(
        default=False, description="True if this persistent violation was already emitted in findings"
    )


class ResolvedPriorState(BaseModel):
    """A prior clip's unclosed state that this clip saw being closed (compliantly or as a violation)."""

    rule_id: str = Field(default="")
    state_code: str = Field(default="")
    resolution: Literal["COMPLIANT", "VIOLATION"] = Field(default="COMPLIANT")
    resolved_timestamp_in_clip: str = Field(default="00:00")
    note: str = Field(default="")

    @field_validator("resolution", mode="before")
    @classmethod
    def _normalise_resolution(cls, value: object) -> str:
        return "VIOLATION" if str(value or "").strip().upper() == "VIOLATION" else "COMPLIANT"


class Finding(BaseModel):
    """Structured SOP finding with anti-hallucination timestamp & severity normalization."""

    # R13-M-10: default "" (no min_length) so a malformed single row never fails whole-window validation;
    # empty-rule rows are dropped in post-processing instead.
    rule_id: str = Field(default="", description="SOP Rule ID (e.g. A2, B5, C1, C4)")
    status: Status = Field(default=Status.COMPLIANT, description="Compliance verdict status")
    disposition: Disposition = Field(default=Disposition.COMPLIANT, description="Five-tier disposition label")
    confidence: float = Field(default=0.8, ge=0.0, le=1.0, description="Confidence score between 0.0 and 1.0")
    timestamp_in_clip: str = Field(
        default="00:00",
        description=(
            "Player MM:SS of the FIRST second the violation/trigger action occurs in this clip (or confirm moment "
            "in this clip if origin_from_prior_segment=True; use 'FULL_CLIP' for whole-clip continuous/omission violations)"
        ),
    )
    confirm_timestamp_in_clip: str = Field(
        default="",
        description="Player MM:SS in this clip when an interval/absence violation is confirmed; leave empty '' for instantaneous violations",
    )
    origin_from_prior_segment: bool = Field(
        default=False,
        description=(
            "True ONLY when the causal trigger started in the immediately preceding consecutive clip's "
            "unclosed_states and was visually confirmed in this clip"
        ),
    )
    sub_item: str = Field(
        default="",
        description="Controlled sub-clause tag when applicable: RTE_BAREHAND | MASK | GLOVE_WEAR | GLOVE_CHANGE | OTHER (else '')",
    )
    unverified_observed: str = Field(
        default="", description="For UNVERIFIED only: key trigger action & timestamp clearly seen by AI"
    )
    unverified_missing: str = Field(
        default="", description="For UNVERIFIED only: required follow-up action unseen due to exit/clip-end"
    )
    on_screen_clock: str = Field(default="", description="On-screen display (OSD) clock watermark in video corner (usually top-left or top-right), e.g. 08:07:05")
    evidence: str = Field(default="", description="Objective visual factual description in English")
    severity: Severity = Field(default=Severity.NONE, description="Severity tier")

    # Runtime-only fields hidden from the Gemini response_schema via SkipJsonSchema (R13-L-11 & R2-M-01).
    timestamp_is_full_clip: SkipJsonSchema[bool] = Field(default=False)
    timestamp_was_placeholder: SkipJsonSchema[bool] = Field(default=False)
    global_offset_sec: SkipJsonSchema[float] = Field(default=0.0)
    confirm_global_offset_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    segment_index: SkipJsonSchema[int] = Field(default=0)
    evidence_clip_local_path: SkipJsonSchema[Optional[str]] = Field(default=None)
    evidence_drive_url: SkipJsonSchema[Optional[str]] = Field(default=None)
    clip_start_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    clip_end_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    clip_action_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    clip_confirm_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    clip_duration_sec: SkipJsonSchema[Optional[float]] = Field(default=None)
    clip_capped_at_60s: SkipJsonSchema[bool] = Field(default=False)
    stitched_from_prior_video: SkipJsonSchema[str] = Field(default="")
    origin_video_filename: SkipJsonSchema[str] = Field(default="")
    origin_timestamp_in_clip: SkipJsonSchema[str] = Field(default="")
    # Why the evidence clip fell back to the full source video (e.g. "upload_failed").
    clip_fallback_reason: SkipJsonSchema[str] = Field(default="")
    clip_truncated_reason: SkipJsonSchema[str] = Field(default="")
    country_review_hint: SkipJsonSchema[str] = Field(default="")
    # v2.1 second check: "" = not asked, else SUPPORTED / CONTRADICTED / NOT_VISIBLE / NOT_CHECKED.
    second_check_verdict: SkipJsonSchema[str] = Field(default="")
    second_check_reason: SkipJsonSchema[str] = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _classify_timestamp_placeholders(cls, data: Any) -> Any:
        """R2-M-01 dual-flag normalisation: `FULL_CLIP` (whole-clip continuous violation, never a ghost)
        vs `N/A`/empty (onset unknown placeholder). A literal `00:00` sets neither flag."""
        if not isinstance(data, dict):
            return data
        if "timestamp_in_clip" not in data:
            return data
        raw = data.get("timestamp_in_clip")
        token = str(raw if raw is not None else "").strip().upper()
        data = dict(data)
        if token in FULL_CLIP_MARKERS:
            data["timestamp_in_clip"] = "00:00"
            data["timestamp_is_full_clip"] = True
            data["timestamp_was_placeholder"] = False
        elif raw is None or token in UNKNOWN_TS_PLACEHOLDERS:
            data["timestamp_in_clip"] = "00:00"
            data["timestamp_was_placeholder"] = True
            data["timestamp_is_full_clip"] = False
        return data

    @field_validator("rule_id", mode="before")
    @classmethod
    def _normalise_rule_id(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("sub_item", mode="before")
    @classmethod
    def _normalise_sub_item(cls, value: object) -> str:
        s = str(value or "").strip().upper()
        if not s:
            return ""
        return s if s in VALID_SUB_ITEMS else "OTHER"

    @field_validator("confirm_timestamp_in_clip", mode="before")
    @classmethod
    def _normalise_confirm_timestamp(cls, value: object) -> str:
        token = str(value if value is not None else "").strip()
        if token.upper() in UNKNOWN_TS_PLACEHOLDERS or token.upper() in FULL_CLIP_MARKERS:
            return ""
        return _format_mmss(token)

    @field_validator("confidence", mode="before")
    @classmethod
    def _normalise_confidence_score(cls, value: object) -> float:
        if isinstance(value, (int, float)):
            return max(0.0, min(1.0, float(value)))
        raw = str(value or "").strip()
        try:
            return max(0.0, min(1.0, float(raw)))
        except ValueError:
            label = _normalize_confidence(raw)
            if label == "HIGH":
                return 0.9
            if label == "LOW":
                return 0.4
            return 0.7

    @field_validator("severity", mode="before")
    @classmethod
    def _normalise_severity(cls, value: object) -> Severity:
        """Normalizes LLM severity aliases (HIGH/CRITICAL -> RED_LINE, MEDIUM/LOW -> NORMAL)."""
        if isinstance(value, Severity):
            return value
        raw = str(value or "").strip().upper()
        if raw in ("RED_LINE", "HIGH", "CRITICAL", "SEVERE", "红线", "高危", "严重"):
            return Severity.RED_LINE
        if raw in ("NORMAL", "MEDIUM", "LOW", "WARNING", "MINOR", "COMMON_DEVIATION", "一般", "普通", "中等", "中", "低"):
            return Severity.NORMAL
        return Severity.NONE

    @field_validator("timestamp_in_clip")
    @classmethod
    def _normalise_timestamp(cls, value: str) -> str:
        """Normalizes MM:SS / HH:MM:SS and handles full-video omission placeholders ('N/A', 'FULL_CLIP', '全片')."""
        cleaned = (value or "").strip()
        if not cleaned or cleaned.upper() in ("N/A", "NA", "NONE", "NULL", "END", "FULL_CLIP", "ENTIRE_CLIP", "全片", "全程"):
            return "00:00"
        match = re.search(r"(\d{1,3}):(\d{2})(?::(\d{2}))?", cleaned)
        if not match:
            logger.warning("Unreadable timestamp from model: %r", cleaned[:40])
            return cleaned
        a, b, c = match.groups()
        if c is not None:
            return f"{int(a) * 60 + int(b):02d}:{int(c):02d}"
        return f"{int(a):02d}:{int(b):02d}"

    @property
    def offset_seconds(self) -> float:
        match = re.search(r"(\d{2,}):(\d{2})", self.timestamp_in_clip or "")
        if not match:
            return 0.0
        mins, secs = match.groups()
        return float(int(mins) * 60 + int(secs))

    @property
    def confirm_offset_seconds(self) -> Optional[float]:
        """Slice-local seconds of `confirm_timestamp_in_clip`; None when empty/unreadable."""
        return mmss_to_seconds(self.confirm_timestamp_in_clip) if self.confirm_timestamp_in_clip else None

    def with_segment_context(self, segment_index: int, start_offset_sec: float) -> "Finding":
        """Enriches slice-local `timestamp_in_clip` with global video timestamp and `global_offset_sec`
        (and `confirm_global_offset_sec` for interval/absence violations)."""
        clip_sec = self.offset_seconds
        global_sec = float(start_offset_sec) + clip_sec
        g_mm, g_ss = divmod(int(round(global_sec)), 60)
        raw_clip_ts = self.timestamp_in_clip or "00:00"
        if "Slice#" not in raw_clip_ts:
            formatted_ts = f"{g_mm:02d}:{g_ss:02d} (Slice#{segment_index} @{raw_clip_ts})"
        else:
            formatted_ts = raw_clip_ts
        confirm_global: Optional[float] = self.confirm_global_offset_sec
        if "Slice#" not in raw_clip_ts:
            conf_local = self.confirm_offset_seconds
            confirm_global = None if conf_local is None else float(start_offset_sec) + conf_local
        return self.model_copy(
            update={
                "global_offset_sec": global_sec,
                "segment_index": int(segment_index),
                "timestamp_in_clip": formatted_ts,
                "confirm_global_offset_sec": confirm_global,
            }
        )

    def sanitise(self) -> "Finding":
        """Enforces `STATUS_FOR_DISPOSITION` invariant so disposition and status never contradict."""
        derived_status = STATUS_FOR_DISPOSITION[self.disposition]
        derived_severity = (
            Severity.NONE
            if derived_status != Status.VIOLATION
            else (self.severity if self.severity != Severity.NONE else Severity.RED_LINE)
        )
        return self.model_copy(
            update={"status": derived_status, "severity": derived_severity}
        )


_SEVERITY_RANK = {Severity.RED_LINE: 2, Severity.NORMAL: 1, Severity.NONE: 0}


# ───────────── M4 / Module 5: structured post-inference country override (design §4.3) ─────────────
# Zero-tolerance hazards that are never a mere "bare-hand ready-to-eat contact", even when the model
# mislabels them `RTE_BAREHAND` (C1-3(c)).
_NON_EXEMPT_REDLINE_VETO_RE = re.compile(
    r"(?i)(mop|squeegee|grease\s*trap|拖把|刮地器|隔油池"
    r"|interior\s+wall.*cup|inside.*beverage\s+cup|杯内壁"
    r"|dropped.*floor|掉地|掉落地面"
    r"|scoop\s+(?:stored|left)\s+in(?:side)?\s+(?:the\s+)?ice\s+bin|冰铲.*(?:插|留|放)在?冰槽"
    r"|yellow\s+(?:spray\s+)?bottle|chemical|清洁剂|消毒液.*杯"
    r"|stepp(?:ed|ing)\s+onto.*counter|踩踏)"
)
_COUNTRY_GLOVE_DOWNGRADE_RULES = frozenset({"C1", "B5", "A4"})
_COUNTRY_MASK_HINT_RE = re.compile(r"(?i)(\bmasks?\b|口罩)")
_COUNTRY_GLOVE_HINT_RE = re.compile(r"(?i)(\bgloves?\b|bare[\s-]*hand|徒手|手套)")


def _profile_attr(profile: Any, *names: str) -> Any:
    for name in names:
        if isinstance(profile, dict) and name in profile:
            return profile[name]
        if hasattr(profile, name):
            return getattr(profile, name)
    return None


def apply_country_override_to_findings(findings: Sequence[Finding], profile: Any) -> List[Finding]:
    """Post-`sanitise()` / pre-dedup structured country filter with the three safety gates (C1-3).

    `profile` is a `CountryOverrideProfile` or a `PromptModelConfig` carrying `country_code`,
    `country_exempt_items` and `country_disabled_rule_ids`. Decisions use ONLY `rule_id`, `status`
    and the structured `sub_item` (never free text), except the zero-tolerance veto on the evidence:
    - whole-rule `disabled_rule_ids` -> dropped (any status);
    - non-VIOLATION rows are never re-graded (keeps `COMPLIANT <-> Severity.NONE`);
    - `MASK` exempt: drop VIOLATION rows with `sub_item == "MASK"`;
    - `GLOVES` exempt: drop VIOLATION `GLOVE_WEAR`/`GLOVE_CHANGE` rows and pure `A4` rows;
      VIOLATION + `RTE_BAREHAND` + rule in {C1, B5, A4} + no veto hit -> `C1` / `NORMAL`;
    - `sub_item in ("", "OTHER")` is never dropped or downgraded (only `country_review_hint` is set).
    """
    if profile is None:
        return list(findings)
    cc = str(_profile_attr(profile, "country_code") or "").strip().upper()
    if not cc:
        return list(findings)
    exempt = {str(x).strip().upper() for x in (_profile_attr(profile, "exempt_items", "country_exempt_items") or [])}
    disabled = {
        _rule_key(str(x)) for x in (_profile_attr(profile, "disabled_rule_ids", "country_disabled_rule_ids") or [])
    }
    disabled.discard("")
    # A Sheet may keep the NORMAL cross-contamination items in their own row `C1-2`: a downgraded bare-hand
    # contact belongs there, otherwise the per-rule report row would mix it with the C1 red lines.
    active = {_rule_key(str(getattr(r, "rule_id", "") or "")) for r in (_profile_attr(profile, "rules") or [])}
    bare_hand_rule = "C1-2" if "C1-2" in active else "C1"
    out: List[Finding] = []
    for f in findings:
        key = _rule_key(f.rule_id)
        if key in disabled:
            logger.info("Country override %s: dropped disabled rule %s finding", cc, f.rule_id)
            continue
        if f.status != Status.VIOLATION:
            out.append(f)
            continue
        sub = (f.sub_item or "").strip().upper()
        if "MASK" in exempt and sub == "MASK":
            logger.info("Country override %s: dropped MASK-exempt %s finding", cc, f.rule_id)
            continue
        if "GLOVES" in exempt:
            if sub in ("GLOVE_WEAR", "GLOVE_CHANGE"):
                logger.info("Country override %s: dropped %s-exempt %s finding", cc, sub, f.rule_id)
                continue
            if key == "A4" and sub != "RTE_BAREHAND":
                logger.info("Country override %s: dropped pure A4 glove finding", cc)
                continue
            if sub == "RTE_BAREHAND" and key in _COUNTRY_GLOVE_DOWNGRADE_RULES:
                veto = _NON_EXEMPT_REDLINE_VETO_RE.search(f.evidence or "")
                if veto is not None:
                    logger.warning(
                        "Country override %s: RTE_BAREHAND downgrade vetoed for %s veto_hit_pattern=%r",
                        cc,
                        f.rule_id,
                        veto.group(0),
                    )
                    out.append(f)
                    continue
                suffix = f"[Country Override {cc}: Bare-hand RTE ingredient contact graded NORMAL]"
                evidence = (f.evidence or "").rstrip()
                if suffix not in evidence:
                    evidence = f"{evidence} {suffix}".strip()
                out.append(
                    f.model_copy(update={"rule_id": bare_hand_rule, "severity": Severity.NORMAL, "evidence": evidence})
                )
                continue
        if sub in ("", "OTHER"):
            ev_text = f.evidence or ""
            hinted_items = []
            if "MASK" in exempt and _COUNTRY_MASK_HINT_RE.search(ev_text):
                hinted_items.append("MASK")
            if "GLOVES" in exempt and _COUNTRY_GLOVE_HINT_RE.search(ev_text):
                hinted_items.append("GLOVES")
            if hinted_items:
                f = f.model_copy(
                    update={
                        "country_review_hint": (
                            f"Country profile {cc} exempts {', '.join(hinted_items)}; this row mentions an exempt "
                            "item without a structured sub_item — severity kept, please review manually."
                        )
                    }
                )
        out.append(f)
    return out


def apply_sheet_policy_to_findings(findings: Sequence[Finding], prompt_cfg: Any) -> List[Finding]:
    """Makes the Master SOP Sheet the last word on every violation row, whatever the model wrote:
    - a rule whose Sheet severity (Col D) is `NORMAL` never yields a `RED_LINE` (a `RED_LINE` rule may
      still yield `NORMAL`: its text grades single sub-clauses);
    - an entry of Tab0 `Never_Report_Items` is dropped: `C8` = the whole rule, `C4:LEANING` = one
      sub-clause of `_SUBCLAUSE_BUCKETS`, and only when the evidence matches no other sub-clause, so
      "leaning while using a phone" stays.
    """
    normal_rules = {
        _rule_key(r.rule_id)
        for r in (getattr(prompt_cfg, "rules", None) or [])
        if str(getattr(r, "severity", "") or "").strip().upper() == Severity.NORMAL.value
    }
    never = set(getattr(getattr(prompt_cfg, "switches", None), "never_report_items", None) or [])
    if not normal_rules and not never:
        return list(findings)
    out: List[Finding] = []
    for f in findings:
        if f.status != Status.VIOLATION:
            out.append(f)
            continue
        key = _rule_key(f.rule_id)
        if key in never or (never and f"{key}:{_subclause_bucket(f, key) or ''}" in never):
            logger.info("Never_Report_Items: dropped %s finding @ %s", f.rule_id, f.timestamp_in_clip)
            continue
        if key in normal_rules and f.severity == Severity.RED_LINE:
            f = f.model_copy(update={"severity": Severity.NORMAL})
        out.append(f)
    return out


# Same slice = one model call. The only duplicate a single call produces is the same finding written
# twice, so a same-slice merge needs the same evidence text (after `_normalise_evidence_text`) within
# SAME_SLICE_WINDOW_SEC. There is deliberately no fuzzy-similarity threshold: the whole difference
# between two people can be one character ("员工A未戴帽子" vs "员工B未戴帽子" has a difflib ratio of
# 0.857), so any ratio loose enough to absorb rewording also merges two different people.
SAME_SLICE_WINDOW_SEC = 5.0

# Different slices = two model calls over the shared overlap zone. They describe the same moment in
# different words and assign person labels independently (员工A in one call can be 员工B in the
# other), so their texts cannot be compared at all. A cross-slice merge needs instead the same rule,
# disposition and severity (a RED_LINE and a NORMAL are never folded together), global times within
# the overlap window and, when both findings carry a readable OSD clock, clocks at most
# CROSS_SLICE_OSD_TOLERANCE_SEC apart (the two calls may timestamp the start and the end of one
# multi-second action, such as a handwash).
CROSS_SLICE_OSD_TOLERANCE_SEC = 15.0

_OSD_HMS = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")


def _rule_key(rule_id: str) -> str:
    """First token of the rule id, upper-cased ("c4 手机" -> "C4"); "" for an empty id."""
    parts = (rule_id or "").split()
    return parts[0].upper() if parts else ""


def _normalise_evidence_text(text: str) -> str:
    """Canonical form for the same-slice verbatim-repeat check.

    Folds full-width/half-width forms (NFKC) and case, and drops whitespace and punctuation except a
    '.' or ':' between two digits, so "1.5秒" vs "15秒" and "12:05:10" vs "120510" stay different.
    """
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return re.sub(r"(?<!\d)[.:]|[.:](?!\d)|[^\w.:]+", "", folded)


def _osd_seconds(clock: str) -> Optional[int]:
    """Seconds since midnight of the first HH:MM:SS in an OSD reading; None when unreadable."""
    match = _OSD_HMS.search(clock or "")
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    if hours > 23 or minutes > 59 or seconds > 59:
        return None
    return hours * 3600 + minutes * 60 + seconds


def _osd_clocks_disagree(a: str, b: str) -> bool:
    """True only when BOTH OSD readings are readable and more than CROSS_SLICE_OSD_TOLERANCE_SEC apart."""
    sec_a, sec_b = _osd_seconds(a), _osd_seconds(b)
    if sec_a is None or sec_b is None:
        return False
    gap = abs(sec_a - sec_b)
    return min(gap, 86_400 - gap) > CROSS_SLICE_OSD_TOLERANCE_SEC  # 23:59:58 vs 00:00:03 = 5s


def _has_cut_clip(finding: Finding) -> bool:
    """True when `finding` carries a real cut evidence clip: a local clip file or a measured clip
    duration (an uploaded clip clears `evidence_clip_local_path` but keeps `clip_duration_sec`),
    with no clip fallback. A bare source-video `evidence_drive_url` is NOT a cut clip."""
    has_clip = bool(
        finding.evidence_clip_local_path
        or (finding.clip_duration_sec is not None and finding.clip_duration_sec > 0)
    )
    return has_clip and not finding.clip_fallback_reason


def _merge_keep_rank(finding: Finding) -> tuple:
    """Which copy of a duplicate to keep: higher severity first, then a cut clip, then confidence."""
    return (
        _SEVERITY_RANK.get(finding.severity, 0),
        _has_cut_clip(finding),
        finding.confidence,
    )


def _is_verbatim_repeat(candidate: Finding, report: List[Finding]) -> bool:
    """Whether `candidate` repeats `report` (one model call's report of one event) word for word."""
    first = report[0]
    if (
        candidate.segment_index != first.segment_index
        or _rule_key(candidate.rule_id) != _rule_key(first.rule_id)
        or candidate.disposition != first.disposition
        or _normalise_evidence_text(candidate.evidence) != _normalise_evidence_text(first.evidence)
    ):
        return False
    return any(
        abs(candidate.global_offset_sec - m.global_offset_sec) <= SAME_SLICE_WINDOW_SEC for m in report
    )


def _is_cross_slice_repeat(a: Finding, b: Finding, overlap_window_sec: float) -> bool:
    """Whether two reports from different slices can describe the same moment of the overlap zone."""
    return (
        a.segment_index != b.segment_index
        and _rule_key(a.rule_id) == _rule_key(b.rule_id)
        and a.disposition == b.disposition
        and a.severity == b.severity
        and abs(a.global_offset_sec - b.global_offset_sec) <= overlap_window_sec
        and not _osd_clocks_disagree(a.on_screen_clock, b.on_screen_clock)
    )


def _pair_gap_sec(a: Finding, b: Finding) -> float:
    """Time between two reports: by the OSD clocks when both are readable, else by clip timestamps."""
    sec_a, sec_b = _osd_seconds(a.on_screen_clock), _osd_seconds(b.on_screen_clock)
    if sec_a is not None and sec_b is not None:
        gap = abs(sec_a - sec_b)
        return float(min(gap, 86_400 - gap))
    return abs(a.global_offset_sec - b.global_offset_sec)


# Explicit person tags the model writes into `evidence` (`Staff_A-Male-...` / `员工A`). Lookarounds instead of
# `\b`: CJK characters are word characters, so `\b` never fires between `员工A` and a following `未`.
_FINDING_STAFF_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:staff_[a-z0-9]+|员工[a-z0-9]+)(?![a-z0-9])", re.IGNORECASE
)


def _extract_finding_staff_ids(text: str) -> frozenset[str]:
    """Upper-cased explicit staff tags in an evidence text (`Staff_A-Male-ShortHair` -> {"STAFF_A"})."""
    return frozenset(m.group(0).upper() for m in _FINDING_STAFF_TAG_RE.finditer(text or ""))


def _reconcile_a1_and_a2_findings(findings: List[Finding], window_sec: float = 60.0) -> List[Finding]:
    """Same-slice `A1`/`A2` guard (design §2.1.4, R13-L-13); call right after `sanitise()`.

    `A1` only defines the 9 high-risk triggers; the unwashed-resumption violation is reported under
    `A2`. When the model still emits an `A1` VIOLATION in the same slice:
    - a paired `A2` VIOLATION exists (shared explicit staff tag, or — when either side carries no
      tag — at most `window_sec` apart by OSD clock, else by clip timestamp) -> the duplicate `A1`
      is dropped;
    - two findings whose explicit staff tags are both present but disjoint never pair (Staff_A's
      `A1` is never swallowed by Staff_B's `A2`);
    - an unpaired `A1` VIOLATION is kept for human review as `Severity.NORMAL`, disposition unchanged
      (CONFIRMED / SUSPECTED / UNVERIFIED), never silently dropped and never a RED_LINE.
    Non-`A1` findings and non-violation `A1` rows pass through untouched, in order.
    """
    a2_violations = [
        f for f in findings if f.status == Status.VIOLATION and _rule_key(f.rule_id) == "A2"
    ]
    reconciled: List[Finding] = []
    for f in findings:
        if f.status != Status.VIOLATION or _rule_key(f.rule_id) != "A1":
            reconciled.append(f)
            continue
        f_staff = _extract_finding_staff_ids(f.evidence)
        paired = False
        for a2 in a2_violations:
            a2_staff = _extract_finding_staff_ids(a2.evidence)
            if f_staff and a2_staff:
                if f_staff & a2_staff:
                    paired = True
                    break
                continue
            sec_a, sec_b = _osd_seconds(f.on_screen_clock), _osd_seconds(a2.on_screen_clock)
            if sec_a is not None and sec_b is not None:
                raw_gap = abs(sec_a - sec_b)
                gap = float(min(raw_gap, 86_400 - raw_gap))
            else:
                gap = abs(f.offset_seconds - a2.offset_seconds)
            if gap <= window_sec:
                paired = True
                break
        if paired:
            logger.info(
                "Dropping same-slice A1 duplicate already covered by a paired A2 (ts=%s)", f.timestamp_in_clip
            )
            continue
        reconciled.append(f.model_copy(update={"severity": Severity.NORMAL}))
    return reconciled


def build_evidence_clip_filename(
    *,
    audit_id: str,
    video_file_id: str,
    segment_index: int,
    rule_id: str,
    timestamp_in_clip: str,
    evidence: str = "",
    vid_idx: int = 0,
    is_xvid: bool = False,
) -> str:
    """Resume-stable, collision-free evidence clip name (design §2.3.2, F-18).

    `{audit_id}_v{vid_idx:02d}_s{seg_idx:02d}_{safe_rule_id}_{ts_slug}_{short_hash6}[_xvid].mp4`, where
    `short_hash6 = sha1("{audit_id}:{video_file_id}:{rule_id}:{ts}:{evidence[:40]}")[:6]`. The name depends
    only on the finding's content (never on its list index), so a checkpoint resume that re-orders
    findings re-derives the same name and a different finding at the same second gets a different one.
    """
    ts = str(timestamp_in_clip or "")
    short_hash6 = hashlib.sha1(
        f"{audit_id}:{video_file_id}:{rule_id}:{ts}:{(evidence or '')[:40]}".encode("utf-8")
    ).hexdigest()[:6]
    safe_audit_id = re.sub(r"[^A-Za-z0-9_-]+", "-", str(audit_id or "audit")).strip("-") or "audit"
    safe_rule_id = re.sub(r"[^A-Za-z0-9-]+", "-", str(rule_id or "NA")).strip("-") or "NA"
    ts_slug = re.sub(r"[^0-9]+", "", ts) or "0000"
    xvid_suffix = "_xvid" if is_xvid else ""
    return (
        f"{safe_audit_id}_v{int(vid_idx):02d}_s{int(segment_index):02d}_{safe_rule_id}_{ts_slug}_"
        f"{short_hash6}{xvid_suffix}.mp4"
    )

def deduplicate_overlapping_findings(
    findings: List[Finding],
    overlap_window_sec: float = 60.0,
    rule_merge_windows: Optional[dict[str, int]] = None,
) -> List[Finding]:
    """Merges findings that report the same event more than once; distinct events are kept.

    Called once per source video (`audit_service`), so `segment_index` tells apart the slices of that
    one video.
    1. Same slice (one model call): only verbatim repeats are folded, i.e. same rule id (first
       token), disposition and normalised evidence text within `SAME_SLICE_WINDOW_SEC`. Two empty
       texts count as the same; an empty text never matches a non-empty one. Same rule + same OSD
       second with different evidence are different events (e.g. C4 no-hat vs C4 phone use at
       12:14:58, or 员工A vs 员工B) and are both kept.
    2. Different slices (the sliding-window overlap): reports are paired when rule id, disposition
       and severity match, global times are within `overlap_window_sec`, and OSD clocks are at most
       `CROSS_SLICE_OSD_TOLERANCE_SEC` apart when both are readable. Evidence text is not compared
       (see the constants above). The closest pairs are taken first, and an event never holds two
       different reports from the same slice, so the result does not depend on listing order.
    3. Each event is reported once, in first-seen order, as its most severe copy (RED_LINE > NORMAL),
       then the one with a cut evidence clip, then the higher confidence; ties keep the earliest.

    4. When `rule_merge_windows` (Sheet Col J, `rule_merge_window_map(prompt_cfg.rules)`) names a
       rule with a positive window, `consolidate_intra_video_findings` then folds same-person /
       same-subtype repeats across slice boundaries; `None`/empty keeps steps 1-3 exactly.

    Known limit: two different events with the same rule and severity, each reported by only one of
    two adjacent slices, inside the overlap zone and within the OSD tolerance (or without readable
    OSD clocks), are still merged into one.
    """
    # 1. Same slice: fold verbatim repeats into one report (lists of indices into `findings`).
    reports: List[List[int]] = []
    for idx, candidate in enumerate(findings):
        for members in reports:
            if _is_verbatim_repeat(candidate, [findings[m] for m in members]):
                members.append(idx)
                break
        else:
            reports.append([idx])
    faces = [max((findings[m] for m in members), key=_merge_keep_rank) for members in reports]

    # 2. Different slices: closest pairs first; an event takes at most one report per slice.
    pairs = sorted(
        (_pair_gap_sec(faces[i], faces[j]), i, j)
        for i in range(len(faces))
        for j in range(i + 1, len(faces))
        if _is_cross_slice_repeat(faces[i], faces[j], overlap_window_sec)
    )
    root = list(range(len(reports)))
    slices_in_event = [{face.segment_index} for face in faces]

    def _event_of(i: int) -> int:
        while root[i] != i:
            i = root[i]
        return i

    for _gap, i, j in pairs:
        event_i, event_j = _event_of(i), _event_of(j)
        if event_i == event_j or slices_in_event[event_i] & slices_in_event[event_j]:
            continue
        keep, absorbed = min(event_i, event_j), max(event_i, event_j)
        root[absorbed] = keep
        slices_in_event[keep] |= slices_in_event[absorbed]

    # 3. One row per event, in first-seen order.
    events: dict[int, List[int]] = {}
    for i, members in enumerate(reports):
        events.setdefault(_event_of(i), []).extend(members)
    deduped = [
        max((findings[m] for m in sorted(members)), key=_merge_keep_rank)
        for _event, members in sorted(events.items())
    ]
    # 4. Optional Sheet Col J `merge_window_sec`: same-person / same-subtype repeats across slices.
    return consolidate_intra_video_findings(deduped, rule_merge_windows)


# ───────────── Optional Col J `merge_window_sec`: safe intra-video consolidation ─────────────
# Rules with `merge_window_sec > 0` (Sheet column J) fold repeated reports of the SAME person
# committing the SAME sub-clause of the SAME rule within one video into one row spanning
# first-onset -> last-end. Every gate below must hold; anything ambiguous stays a separate row.
_NEVER_TIME_MERGED_SUB_ITEMS = frozenset({"GLOVE_CHANGE"})
_CONSOLIDATED_EVIDENCE_MAX_EXTRAS = 4
_CONSOLIDATED_EVIDENCE_BRIEF_CHARS = 160
_SLICE_LOCAL_TS_RE = re.compile(r"@\s*(\d{1,3}:\d{2}(?::\d{2})?)")
# Multi-clause rules bundle orthogonal sub-clauses under one rule id. A row joins a merge group only
# when its evidence matches EXACTLY ONE sub-clause bucket of its rule: zero matches (unclassified)
# or two+ matches (compound / ambiguous) => never time-merged. Patterns key on the violation
# predicate, not on incidental attire/equipment words (e.g. "wearing black apron" is not APRON).
def _rx(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.IGNORECASE)


_G = r"[^.;。；]{0,40}"  # bounded same-clause gap
_SUBCLAUSE_BUCKETS: dict[str, tuple[tuple[str, "re.Pattern[str]"], ...]] = {
    "B3": (
        ("YELLOW_MULTIPURPOSE", _rx(r"yellow|multi-?purpose|多用途|黄色")),
        ("MIXED_CHEMICALS", _rx(r"\bmix(?:ed|ing)?\b" + _G + r"chemical|chemicals?" + _G + r"\bmix(?:ed|ing)?\b|混用")),
        ("UNIDENTIFIED_CONTAINER", _rx(r"unidentified|unlabel\w*|unreadable\s+label|unknown\s+chemical|不明")),
    ),
    "B5": (
        ("LID", _rx(r"(?:\blids?\b|\bcover\b)" + _G + r"(?:\bopen\w*|uncover\w*|unclosed|rest\w*\s+on|not\s+clos\w*)|未盖|敞开")),
        ("POUR_BACK", _rx(r"pour\w*" + _G + r"(?:\bback\b|excess)|倒回")),
        ("CUP_SCOOP", _rx(r"(?:scoop\w*|dispens\w*|grab\w*)" + _G + r"with\s+(?:a|the)\s+(?:paper\s+|plastic\s+)?cup|用杯")),
        ("TRANSPORT", _rx(r"transport\w*" + _G + r"(?:uncover\w*|without\s+(?:a\s+)?(?:lid|cover))"
                          r"|(?:uncover\w*|without\s+(?:a\s+)?(?:lid|cover))" + _G + r"transport\w*"
                          r"|bucket" + _G + r"(?:uncover\w*|without\s+(?:a\s+)?(?:lid|cover))")),
        ("SCOOP_STORAGE", _rx(r"scoop\b" + _G + r"(?:stored|left|inside|buried|in\s+(?:the\s+)?ice\s+bin|not\s+returned)"
                              r"|冰铲[^。；]{0,10}(?:留|插|放)")),
    ),
    "C3": (
        ("SMOKING_VAPING", _rx(r"smok\w*|\bvap(?:e|es|ing)\b|cigarette|吸烟|抽烟|电子烟")),
        ("CARDS", _rx(r"play\w*\s+cards|card\s+game|打牌|扑克")),
        ("SLEEPING", _rx(r"sleep\w*|\bnapp?\w*|doz\w*|睡觉|打盹")),
        ("EATING_DRINKING", _rx(r"\beat(?:s|ing)?\b|\bdrink(?:s|ing)\b|snack\w*|吃东西|进食|喝水|喝饮料")),
        ("FILMING", _rx(r"film\w*|record\w*" + _G + r"video|拍摄|录像|直播")),
        ("CUSTOMER_DISRESPECT_IGNORE", _rx(r"hostil\w*|sarcas\w*|disrespect\w*|ignor\w*|\brude\b|冷漠|无视")),
    ),
    "C4": (
        ("PHONE", _rx(r"\bphones?\b|smartphone|手机")),
        ("LEANING", _rx(r"\blean\w*|倚靠|靠在柜台")),
        ("ACCESSORY", _rx(r"\b(?:wrist\s*)?watch(?:es)?\b|\brings?\b|bracelet|necklace|earrings?|\bstuds?\b|hair\s*clip"
                          r"|fingernail|\bnails?\b|jewel\w*|首饰|手表|戒指|手镯|项链|耳环|耳钉|发夹|美甲")),
        ("PERSONAL_ITEM", _rx(r"personal\s+(?:belonging|item|food|drink|cup|bottle|bag)s?|私人|个人物品")),
        ("UNIFORM_STAIN_SHOE", _rx(r"\bshorts\b|open[\s-]*toed|loose\s+threads?|\bstain\w*|sticker|bright\w*\s+colou?red\s+pants"
                                   r"|拖鞋|短裤|污渍")),
        # Apron as the stored object only: a parenthesised attire trait "(wearing black apron)" never counts.
        ("APRON", _rx(r"(?:remov\w*|\bleft\b|\bhung\b|\bhang\w*|placed|rest\w*|misplac\w*|designated\s+storage)"
                      r"[^.;。；()]{0,40}apron"
                      r"|apron[^.;。；()]{0,40}(?:not\s+kept|designated\s+storage|counter|stool|shelf|corner|equipment)"
                      r"|围裙[^。；]{0,10}(?:未|乱|放|挂)")),
    ),
    "C5": (
        ("TRASH_LID", _rx(r"(?:trash|garbage|waste)\s*(?:bin|can)?" + _G + r"(?:\blids?\b|uncover\w*|\bopen\b)|垃圾桶[^。；]{0,10}(?:未盖|敞开)")),
        ("OVERFLOW", _rx(r"overflow\w*|溢出|满溢")),
        ("TRASH_BAG_UNTIED", _rx(r"untied|not\s+tied|未扎")),
        ("BIN_SETUP", _rx(r"pedal|not\s+lined|without\s+(?:a\s+)?(?:trash\s+)?(?:bag|liner)|cardboard\s+box"
                          r"|used\s+as\s+(?:a\s+)?(?:trash|waste)")),
        ("STANDING_WATER_FLOOR", _rx(r"standing\s+water|puddle|floor" + _G + r"(?:trash|debris|wet|dirty|water)"
                                     r"|(?:trash|debris)\s+on\s+(?:the\s+)?floor|积水")),
        ("PEST", _rx(r"\bpests?\b|cockroach\w*|\brats?\b|\bmice\b|\bmouse\b|\bflies\b|insect\w*|蟑螂|老鼠|苍蝇")),
    ),
    "C6": (
        ("CHILLER_DOOR", _rx(r"chiller|refrigerator|fridge|冷柜|冰箱")),
        ("TEA_NOZZLE", _rx(r"tea\s*(?:maker|barrel|net|brewer|filter)|nozzle|latch|residual\s+water|泡茶机|茶桶")),
        ("SMALL_EQUIP", _rx(r"blender|steam\s*(?:wand|machine)|mixer|spindle|搅拌机|蒸汽")),
        ("TEA_BAG_SEAL", _rx(r"tea\s+(?:leaf\s+)?bags?|茶叶袋")),
        ("AMBIENT_15MIN", _rx(r"ambient|room\s+temp\w*|常温")),
        ("SCALE", _rx(r"\bscale\b|weigh\w*|电子秤")),
        ("THERMOMETER", _rx(r"thermometer|calibrat\w*|temperature\s+(?:check|verif\w*)|brew\w*\s+temperature")),
    ),
    "C7": (
        ("WAIT_GREET", _rx(r"\bwait\w*|greet\w*|欢迎|等待")),
        ("HANDOVER", _rx(r"both\s+hands|one[\s-]*hand\w*|\bchange\b|seating|waiting\s+area|双手|单手")),
        ("ORDER_VERIFY", _rx(r"verif\w*|mobile\s+order|pickup\s+code|核对")),
        ("PACKAGING", _rx(r"unseal\w*|uncapped|straws?|napkins?|spoons?|封口|吸管")),
    ),
    "D3": (
        ("UNDERSTAFF", _rx(r"understaff\w*|backlog|short[\s-]?staff\w*|人手不足")),
        ("OVERSTAFF", _rx(r"overstaff\w*|\bidle\b|excess\s+staff\w*|闲置")),
    ),
    "D4": (
        ("RECIPE", _rx(r"recipe|配方")),
        ("MEASURING", _rx(r"measuring\s+cup|jigger|量杯")),
        ("SEQUENCE", _rx(r"sequence|order\s+of|顺序")),
        ("POUR_OUT", _rx(r"foam|pulp|not\s+(?:completely|fully)\s+poured|poured\s+out\s+(?:in)?completely|残留|泡沫")),
    ),
}


def never_report_entry_is_known(entry: str) -> bool:
    """Whether a `Never_Report_Items` entry (`C8` / `C4:LEANING`) can ever match a finding."""
    rule, _, label = entry.partition(":")
    return not label or label in {name for name, _pattern in _SUBCLAUSE_BUCKETS.get(rule, ())}


# Rules whose only time-mergeable sub-clause is a structured `sub_item` (all others are per-occurrence).
_SUB_ITEM_ONLY_MERGE_RULES: dict[str, frozenset[str]] = {
    "C1": frozenset({"RTE_BAREHAND"}),
    "C1-2": frozenset({"RTE_BAREHAND"}),
}
# Equipment/environment-only rules: rows without any staff tag may still merge (same machine state).
_STAFFLESS_MERGE_RULES = frozenset({"B3", "B5", "C5"})


def rule_merge_window_map(rules: Sequence[Any]) -> dict[str, int]:
    """`{canonical rule key: merge_window_sec}` from SOP rules (missing/invalid -> 0)."""
    windows: dict[str, int] = {}
    for r in rules or ():
        key = _rule_key(str(getattr(r, "rule_id", "") or ""))
        if not key:
            continue
        try:
            window = int(getattr(r, "merge_window_sec", 0) or 0)
        except (TypeError, ValueError):
            window = 0
        windows[key] = max(0, min(3600, window))
    return windows


def _is_contextualised(f: Finding) -> bool:
    return "Slice#" in (f.timestamp_in_clip or "") or f.global_offset_sec > 0


def _finding_start_sec(f: Finding) -> float:
    return float(f.global_offset_sec) if _is_contextualised(f) else f.offset_seconds


def _finding_end_sec(f: Finding) -> float:
    start = _finding_start_sec(f)
    if f.confirm_global_offset_sec is not None:
        end = float(f.confirm_global_offset_sec)
    elif not _is_contextualised(f) and f.confirm_offset_seconds is not None:
        end = float(f.confirm_offset_seconds)
    else:
        end = start
    return max(start, end)


def _slice_local_start_sec(f: Finding) -> float:
    """Slice-local seconds of the onset (`... (Slice#n @MM:SS)` -> MM:SS; raw local stamp otherwise)."""
    if "Slice#" in (f.timestamp_in_clip or ""):
        match = _SLICE_LOCAL_TS_RE.search(f.timestamp_in_clip)
        if match:
            local = mmss_to_seconds(_format_mmss(match.group(1)))
            if local is not None:
                return local
    return f.offset_seconds


def _subclause_bucket(f: Finding, key: str) -> Optional[str]:
    """Exactly-one-bucket classification for multi-clause rules; "" when the rule has no table,
    None when the evidence matches zero or several buckets (never merged)."""
    buckets = _SUBCLAUSE_BUCKETS.get(key)
    if not buckets:
        return ""
    text = f.evidence or ""
    hits = [label for label, pattern in buckets if pattern.search(text)]
    return hits[0] if len(hits) == 1 else None


def _merge_identity(f: Finding) -> Optional[tuple]:
    """Gates 1-5 as a hashable identity; None when the finding must never be time-merged."""
    if f.status != Status.VIOLATION or f.origin_from_prior_segment:
        # Cross-slice / cross-video origin rows anchor Filter 3 and stitch windows: keep them whole.
        return None
    sub = (f.sub_item or "").strip().upper()
    if sub in _NEVER_TIME_MERGED_SUB_ITEMS:
        return None
    key = _rule_key(f.rule_id)
    allowed_subs = _SUB_ITEM_ONLY_MERGE_RULES.get(key)
    if allowed_subs is not None and sub not in allowed_subs:
        return None
    staff = _extract_finding_staff_ids(f.evidence)
    if not staff and key not in _STAFFLESS_MERGE_RULES:
        # Person-level rule without an explicit staff tag: cannot prove it is the same person.
        return None
    subclause = _subclause_bucket(f, key) if sub in ("", "OTHER") else ""
    if subclause is None:
        return None
    return (key, f.disposition, f.severity, sub, subclause, staff)


def _within_merge_window(prev: Finding, nxt: Finding, window_sec: float) -> bool:
    """Gate 6: `nxt` onset no later than `window_sec` after `prev` ends (and OSD clocks agree)."""
    prev_start, prev_end = _finding_start_sec(prev), _finding_end_sec(prev)
    gap = _finding_start_sec(nxt) - prev_end
    if gap > window_sec:
        return False
    osd_gap = _osd_gap_sec(prev.on_screen_clock, nxt.on_screen_clock)
    if osd_gap is not None and osd_gap - max(0.0, prev_end - prev_start) > window_sec:
        return False
    return True


def _display_ts(f: Finding) -> str:
    return seconds_to_mmss(_finding_start_sec(f)) if _is_contextualised(f) else (f.timestamp_in_clip or "")


def _combine_group(group: List[Finding]) -> Finding:
    """One row for a chronologically sorted group: `group[0]` anchors onset AND confirm (no span)."""
    head = group[0]
    update: dict[str, Any] = {"confidence": max(f.confidence for f in group)}

    # Evidence: head text + concise distinct extras.
    seen = {_normalise_evidence_text(head.evidence)}
    extras: List[str] = []
    skipped = 0
    for f in group[1:]:
        norm = _normalise_evidence_text(f.evidence)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        if len(extras) >= _CONSOLIDATED_EVIDENCE_MAX_EXTRAS:
            skipped += 1
            continue
        brief = " ".join((f.evidence or "").split())
        if len(brief) > _CONSOLIDATED_EVIDENCE_BRIEF_CHARS:
            brief = brief[: _CONSOLIDATED_EVIDENCE_BRIEF_CHARS - 1].rstrip() + "…"
        osd = f" ({f.on_screen_clock.strip()})" if (f.on_screen_clock or "").strip() else ""
        extras.append(f"also observed at {_display_ts(f)}{osd}: {brief}")
    if extras or skipped:
        tail = "; ".join(extras)
        if skipped:
            tail = f"{tail}; +{skipped} more" if tail else f"+{skipped} more"
        update["evidence"] = f"{(head.evidence or '').rstrip()}; {tail}"

    # Round 92: `head` keeps its OWN onset and confirm fields. Later members are separate
    # occurrences (listed in the evidence text); stretching the confirm anchor to the last member's
    # end produced 60s clips spanning unrelated moments (job 843d46, `C4` 00:00 -> 02:49).
    # Cross-slice: a member with a real cut clip beats one without; only then does the row adopt
    # that member's clip AND its own timing anchors (a clip from one moment paired with another
    # member's timing renders a backwards `📍 Source` span), and an unclipped / failed member never
    # clobbers `head`'s already-cut (or uploaded) clip.
    best = max(group, key=lambda f: (_has_cut_clip(f), *_merge_keep_rank(f)))
    if best is not head and _has_cut_clip(best):
        for field in (*_CLIP_BINDING_FIELDS, *_ANCHOR_TIMING_FIELDS):
            update[field] = getattr(best, field)
    return head.model_copy(update=update)


def consolidate_intra_video_findings(
    findings: Sequence[Finding],
    rule_merge_windows: Optional[dict[str, int]] = None,
) -> List[Finding]:
    """Folds same-person / same-subtype repeats of one rule within one video (Sheet Col J).

    No-op (exact input order) when `rule_merge_windows` is empty or a rule's window is `<= 0`.
    Two VIOLATION findings merge only when ALL hold: same rule key, disposition, severity and
    normalised `sub_item` (`GLOVE_CHANGE` never merges; `C1` merges `RTE_BAREHAND` only; multi-clause
    rules `B3`/`B5`/`C3`-`C7`/`D3`/`D4` with ""/"OTHER" need exactly one identical sub-clause bucket,
    unclassified or compound rows never merge; `origin_from_prior_segment` rows never merge),
    identical explicit staff-tag sets (non-empty, except equipment-only `B3` / `B5` / `C5`), and
    the later onset is at most `merge_window_sec` after the earlier one ends (OSD-checked when both
    clocks are readable). Groups chain chronologically; merged rows keep the first member's place.
    """
    items = list(findings)
    if not rule_merge_windows or not any(int(v or 0) > 0 for v in rule_merge_windows.values()):
        return items

    candidates: List[int] = []
    identities: dict[int, tuple] = {}
    for idx, f in enumerate(items):
        window = int(rule_merge_windows.get(_rule_key(f.rule_id), 0) or 0)
        if window <= 0:
            continue
        identity = _merge_identity(f)
        if identity is None:
            continue
        identities[idx] = identity
        candidates.append(idx)
    if len(candidates) < 2:
        return items

    candidates.sort(key=lambda i: (_finding_start_sec(items[i]), i))
    groups: List[List[int]] = []
    open_group: dict[tuple, List[int]] = {}
    for idx in candidates:
        identity = identities[idx]
        window = float(rule_merge_windows.get(identity[0], 0) or 0)
        group = open_group.get(identity)
        if group is not None and _within_merge_window(items[group[-1]], items[idx], window):
            group.append(idx)
            continue
        group = [idx]
        groups.append(group)
        open_group[identity] = group

    replacement: dict[int, Finding] = {}
    absorbed: set[int] = set()
    for group in groups:
        if len(group) < 2:
            continue
        merged = _combine_group([items[i] for i in group])
        anchor = min(group)
        replacement[anchor] = merged
        absorbed.update(i for i in group if i != anchor)
        logger.info(
            "Consolidated %d %s findings within merge_window_sec=%s (ts=%s)",
            len(group),
            identities[group[0]][0],
            rule_merge_windows.get(identities[group[0]][0]),
            merged.timestamp_in_clip,
        )
    return [replacement.get(i, f) for i, f in enumerate(items) if i not in absorbed]


# ───────────── Store-report Plan A: one formal Finding per (video, rule_id) ─────────────
# Runs ONLY in the store-audit pipeline (`AuditService._run_detached_audit`), after cross-slice dedup and
# BEFORE evidence clips are cut and Tab1 rows are written. `AgenticAuditor.analyze_segment` (the eval
# golden-set path) never calls it, so per-sub-clause findings stay intact for `eval/score_run.py`.
AGGREGATED_ITEM_MARKERS: tuple[str, ...] = ("①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩")
_CLIP_BINDING_FIELDS: tuple[str, ...] = (
    "evidence_clip_local_path",
    "evidence_drive_url",
    "clip_start_sec",
    "clip_end_sec",
    "clip_action_sec",
    "clip_confirm_sec",
    "clip_duration_sec",
    "clip_capped_at_60s",
    "clip_fallback_reason",
    "clip_truncated_reason",
    "stitched_from_prior_video",
    "origin_video_filename",
)
_CLIP_BINDING_DEFAULTS: dict[str, Any] = {
    "evidence_clip_local_path": None,
    "evidence_drive_url": None,
    "clip_start_sec": None,
    "clip_end_sec": None,
    "clip_action_sec": None,
    "clip_confirm_sec": None,
    "clip_duration_sec": None,
    "clip_capped_at_60s": False,
    "clip_fallback_reason": "",
    "clip_truncated_reason": "",
    "stitched_from_prior_video": "",
    "origin_video_filename": "",
}


def aggregated_item_marker(position: int) -> str:
    """`①`..`⑩` for items 1-10, `(11)`, `(12)`, ... beyond."""
    return AGGREGATED_ITEM_MARKERS[position - 1] if 1 <= position <= len(AGGREGATED_ITEM_MARKERS) else f"({position})"


def is_aggregated_finding(finding: Finding) -> bool:
    text = finding.evidence or ""
    return text.startswith(AGGREGATED_ITEM_MARKERS[0]) and AGGREGATED_ITEM_MARKERS[1] in text


def _aggregation_sort_key(f: Finding) -> tuple:
    """Chronological onset. A cross-slice / cross-video origin row started before its own slice began
    (its `timestamp_in_clip` is the confirm moment), so it sorts at its slice start, ahead of that slice."""
    start = float(f.global_offset_sec)
    if f.origin_from_prior_segment:
        slice_start = start - _slice_local_start_sec(f) if _is_contextualised(f) else 0.0
        return (max(0.0, slice_start) - 0.5, f.timestamp_in_clip or "")
    return (start, f.timestamp_in_clip or "")


def _aggregated_item_line(position: int, f: Finding) -> str:
    sev = f.severity.value if isinstance(f.severity, Severity) else str(f.severity or "")
    ts = seconds_to_mmss(float(f.global_offset_sec)) if _is_contextualised(f) else (_format_mmss(f.timestamp_in_clip) or f.timestamp_in_clip or "")
    text = " ".join((f.evidence or "").split()) or "-"
    return f"{aggregated_item_marker(position)} [{sev} · {ts}] {text}"


def _flatten_aggregated(f: Finding) -> List[str]:
    """Constituent item texts (without markers) of an already-aggregated finding, else []."""
    if not is_aggregated_finding(f):
        return []
    return [line for line in (f.evidence or "").split("\n") if line.strip()]


def _existing_clip_rank(f: Finding) -> tuple:
    """Which member's already-bound clip a `reset_clips=False` merge keeps: a real uploaded/cut clip
    (no fallback reason) first, then one with a measured duration, then any URL, then severity/confidence."""
    has_clip = bool(f.evidence_drive_url or f.evidence_clip_local_path)
    return (
        bool(has_clip and not f.clip_fallback_reason),
        bool(f.clip_duration_sec and f.clip_duration_sec > 0),
        has_clip,
        _SEVERITY_RANK.get(f.severity, 0),
        float(f.confidence),
    )


_CLIP_TIMING_FIELDS: tuple[str, ...] = (
    "timestamp_in_clip",
    "global_offset_sec",
    "confirm_timestamp_in_clip",
    "confirm_global_offset_sec",
    "origin_timestamp_in_clip",
    "segment_index",
)


_ANCHOR_TIMING_FIELDS: tuple[str, ...] = (*_CLIP_TIMING_FIELDS, "origin_from_prior_segment")


def clip_anchor_member(group: Sequence[Finding]) -> Finding:
    """Member whose own moment an aggregated row's single clip shows: highest severity first, then a
    non-origin member before a cross-slice origin one, then the earliest onset."""
    return min(
        group,
        key=lambda f: (
            -_SEVERITY_RANK.get(f.severity, 0),
            1 if f.origin_from_prior_segment else 0,
            _aggregation_sort_key(f),
        ),
    )


def _merge_rule_group(group: List[Finding], *, reset_clips: bool) -> Finding:
    """Folds >=2 formal findings of one rule in one video into one row (就高原则 severity)."""
    group = sorted(group, key=_aggregation_sort_key)
    head = group[0]
    # Items are listed in source-time order (an origin head confirmed at 02:00 never precedes 00:15).
    display = sorted(group, key=lambda f: (float(f.global_offset_sec), f.timestamp_in_clip or ""))
    severity = Severity.RED_LINE if any(f.severity == Severity.RED_LINE for f in group) else Severity.NORMAL
    disposition = (
        Disposition.CONFIRMED if any(f.disposition == Disposition.CONFIRMED for f in group) else Disposition.SUSPECTED
    )
    lines: List[str] = []
    for f in display:
        nested = _flatten_aggregated(f)
        if nested:
            # Idempotent re-aggregation: renumber the already-combined items instead of nesting markers.
            for line in nested:
                body = re.sub(r"^(?:[①-⑩]|\(\d+\))\s*", "", line.strip())
                lines.append(f"{aggregated_item_marker(len(lines) + 1)} {body}")
        else:
            lines.append(_aggregated_item_line(len(lines) + 1, f))
    subs = {(f.sub_item or "").strip().upper() for f in group}
    hints: List[str] = []
    for f in group:
        hint = " ".join((f.country_review_hint or "").split())
        if hint and hint not in hints:
            hints.append(hint)
    update: dict[str, Any] = {
        "rule_id": head.rule_id,
        "status": Status.VIOLATION,
        "severity": severity,
        "disposition": disposition,
        "confidence": round(max(float(f.confidence) for f in group), 2),
        # `sub_item` is a controlled enum: keep a shared tag, else '' (= the parent rule as a whole).
        "sub_item": subs.pop() if len(subs) == 1 else "",
        "evidence": "\n".join(lines),
        "country_review_hint": " / ".join(hints),
    }
    # Clip anchor (Round 92): ONE member's own moment, never a stretched span. The merged items are
    # separate occurrences (listed `①`/`②` in the evidence), so stretching the confirm anchor to the
    # latest member's end produced 60s clips with false "confirm @Source" stamps (job 843d46). The
    # anchor is the earliest highest-severity member, preferring a non-origin member.
    anchor = clip_anchor_member(group)
    for field_name in _ANCHOR_TIMING_FIELDS:
        update[field_name] = getattr(anchor, field_name)
    if reset_clips:
        # One unified clip is cut for the aggregated row: drop any single-item clip binding.
        for field_name in _CLIP_BINDING_FIELDS:
            update[field_name] = _CLIP_BINDING_DEFAULTS[field_name]
    else:
        # No source to re-cut from (legacy checkpoints at report time / test doubles): keep the best
        # already-bound clip, and when it is a real pre-cut clip keep the timing it was cut for, so the
        # `📍` anchor (clip-relative + source times + duration) matches the actual clip.
        best = max(group, key=_existing_clip_rank)
        if best is not head:
            for field_name in _CLIP_BINDING_FIELDS:
                update[field_name] = getattr(best, field_name)
        if best.clip_duration_sec and best.clip_duration_sec > 0:
            for field_name in _ANCHOR_TIMING_FIELDS:
                update[field_name] = getattr(best, field_name)
    return head.model_copy(update=update)


def aggregate_video_findings_by_rule(
    findings: Sequence[Finding],
    rules: Optional[Sequence[Any]] = None,
    *,
    reset_clips: bool = True,
) -> List[Finding]:
    """Store-report Plan A: at most ONE formal (CONFIRMED / SUSPECTED) finding per parent rule in one
    source video.

    - Call once per source video, after `deduplicate_overlapping_findings` (overlap-window repeats are
      already collapsed, so one event is never listed as both `①` and `②`).
    - Different rules stay separate rows; UNVERIFIED rows are never merged into formal rows (nor with
      each other); COMPLIANT / OUT_OF_SCOPE rows pass through untouched.
    - A group of >=2 merges into one row: the clip anchor member (`clip_anchor_member`: earliest of the
      highest-severity members, non-origin first) supplies its OWN timing (`timestamp_in_clip`,
      `global_offset_sec`, confirm, origin fields, `segment_index`; never stretched across members),
      severity RED_LINE if any member is RED_LINE, CONFIRMED if any member is CONFIRMED, max
      confidence, evidence `① [SEV · MM:SS] ...` one item per line in source-time order. With `reset_clips`, single-item clip bindings are cleared so ONE unified clip is cut.
    - Idempotent: re-running on its own output is a no-op (one formal row per rule remains).
    `rules` is accepted for interface symmetry (rule keys come from `_rule_key`).
    """
    del rules  # rule keys are canonicalised from the findings themselves
    items = list(findings)
    groups: dict[str, List[int]] = {}
    for idx, f in enumerate(items):
        if f.disposition not in FRAMEABLE:
            continue
        key = _rule_key(f.rule_id)
        if not key:
            continue
        groups.setdefault(key, []).append(idx)
    replacement: dict[int, Finding] = {}
    absorbed: set[int] = set()
    for key, idxs in groups.items():
        if len(idxs) < 2:
            continue
        merged = _merge_rule_group([items[i] for i in idxs], reset_clips=reset_clips)
        anchor = min(idxs)
        replacement[anchor] = merged
        absorbed.update(i for i in idxs if i != anchor)
        logger.info(
            "Plan A: aggregated %d formal %s findings of one video into 1 row (severity=%s, ts=%s)",
            len(idxs),
            key,
            merged.severity.value,
            merged.timestamp_in_clip,
        )
    return [replacement.get(i, f) for i, f in enumerate(items) if i not in absorbed]


class WindowResult(BaseModel):
    """Structured JSON output schema for a single 30-minute video segment."""

    calibrated_wall_clock_start: str = Field(
        default="",
        description="Step 0 first-frame CoT calibrated wall-clock timestamp on the CCTV OSD and ambiguous digit verification notes (DD-MM-YYYY HH:MM:SS)",
    )
    people: List[str] = Field(
        default_factory=list,
        description="Step 1 exhaustive roster of all people observed with appearance traits and first/last seen timestamps (e.g., Staff_A-Male-ShortHair-BarStation [08:00:00-08:05:00])",
    )
    person_trajectories: List[str] = Field(
        default_factory=list,
        description=(
            "Step 1 & Step 2 per-person independent event trajectories (event-driven + merged heartbeats): "
            "must correspond 1-to-1 with every person in the people list, outputting an independent complete timeline "
            "for each person in this segment (format: 'Staff_X [Station]: HH:MM:SS(MM:SS) action and contacted surface -> ...'; "
            "routine anomaly-free spans of several minutes may be merged as '10:00:00-10:05:00 [HEARTBEAT] routine work at station'). "
            "Never record only a single salient individual while omitting other people on screen."
        ),
    )
    self_check_notes: List[str] = Field(
        default_factory=list,
        description=(
            "Step 4 missed-detection self-audit item-by-item verification notes (before generating the final findings list, "
            "answer each Step 4 self-audit item against person_trajectories, checking other on-screen staff hand contacts during "
            "multi-person intervals, the first 3s / last 5s of multi-step procedures, and 5-minute high-risk monitoring window closures, "
            "and append any missed violations uncovered during self-audit to the findings array below)."
        ),
    )
    findings: List[Finding] = Field(
        default_factory=list,
        description="SOP rule evaluation results combining all CONFIRMED, SUSPECTED, and UNVERIFIED findings from both the primary scan and Step 4 self-audit",
    )
    # EC-3: every field after `findings` has a default so truncation repair (`...]}`) still validates.
    end_of_clip_verification: str = Field(
        default="",
        description=(
            "Inspect the LAST 10 SECONDS of this video clip before writing carryover: state explicitly which "
            "earlier triggers/utensils were resolved/returned vs still open at clip end."
        ),
    )
    resolved_prior_states: List[ResolvedPriorState] = Field(
        default_factory=list,
        description="Prior-clip unclosed states that this clip saw closed (COMPLIANT) or confirmed (VIOLATION)",
    )
    unclosed_states: List[UnclosedCarryoverState] = Field(
        default_factory=list,
        description="States verified as STILL open in the final 10 seconds of this clip (never already-returned utensils)",
    )
    carryover_state_summary: str = Field(
        default="",
        description="<=100-word unclosed state summary for the next video slice (including end-of-slice OSD clock timestamp and any unclosed cross-slice timers, contamination monitoring windows, or tool/chemical states)",
    )


class FaceContact(BaseModel):
    """One hand-to-face contact listed by the first pass (observation only, `face_contacts.md`)."""

    person: str = Field(default="", description="Cataloged Staff_ID")
    what_touched: Literal["NOSE", "MOUTH_OR_CHIN", "WHOLE_FACE", "GLASSES", "MASK", "CAP_OR_HAIR", "EAR"]
    with_what: Literal["BARE_HAND", "GLOVED_HAND", "TISSUE_OR_PAPER", "SLEEVE_OR_UNIFORM", "CUP_OR_FOOD", "PHONE"]
    start_sec: float = Field(description="Seconds from the start of this clip")
    end_sec: float = Field(description="Seconds from the start of this clip")
    clearly_visible: bool = True


def face_contacts_wanted(prompt_cfg: Any) -> bool:
    """Tab0 asks for the hand-to-face list, the second check that judges it is on, and rule A2 (the only
    rule such a contact can end up under) applies to this store and run."""
    switches = getattr(prompt_cfg, "switches", None)
    if switches is None or not getattr(switches, "face_contacts_active", False):
        return False
    rules = {_rule_key(r.rule_id) for r in (getattr(prompt_cfg, "rules", None) or [])}
    return "A2" in rules and "A2" not in (getattr(switches, "never_report_items", None) or [])


@lru_cache(maxsize=1)
def window_result_with_face_contacts() -> type[BaseModel]:
    """`WindowResult` plus `face_contacts`, asked for right after `people` (the list is made before any
    rule is judged). The normal schema never mentions it."""
    fields: dict[str, Any] = {}
    for name, info in WindowResult.model_fields.items():
        fields[name] = (info.annotation, info)
        if name == "people":
            fields["face_contacts"] = (
                List[FaceContact],
                Field(
                    default_factory=list,
                    description=(
                        "Step 1b neutral list of EVERY hand/tissue/sleeve contact with a person's own head or face, "
                        "whatever the duration. Observation only, no compliance judgement."
                    ),
                ),
            )
    return create_model("WindowResult", **fields)


SOPFinding = Finding
WindowAuditPayload = WindowResult
SegmentAuditOutput = WindowResult


class TokenLedgerRow(BaseModel):
    """Per-video / per-segment token & latency ledger written to Tab 2 of the Google Sheet (REQ-012)."""

    audit_id: str
    auditor_folder_id: str
    video_filename: str
    video_duration_sec: float
    resolution: str
    model_version_used: str
    prompt_version_used: str
    prompt_token_count: int = 0
    thoughts_token_count: int = 0
    candidates_token_count: int = 0
    total_token_count: int = 0
    estimated_cost_usd: float = 0.0
    e2e_latency_ms: int = 0
    flagged_events_count: int = 0
    fallback_warning: Optional[str] = None
    # F-15: split counts (formal CONFIRMED+SUSPECTED vs UNVERIFIED); `flagged_events_count` kept for Tab2 compat.
    formal_violations_count: int = 0
    unverified_events_count: int = 0
    # "second_check" for the extra row of the second check (own model and price; not a video of its own).
    row_kind: str = ""


# ---------------------------------------------------------------------------
# M3 §3.3.1: structured carryover payload (keeps `analyze_segment(prior_carryover_summary: str)`).
# ---------------------------------------------------------------------------

CARRYOVER_BLOCK_OPEN = "[UNCLOSED_STATES_V2]"
CARRYOVER_BLOCK_CLOSE = "[/UNCLOSED_STATES_V2]"
_CARRYOVER_BLOCK_RE = re.compile(
    r"\s*\[UNCLOSED_STATES_V2\]\s*(.*?)\s*\[/UNCLOSED_STATES_V2\]\s*", re.DOTALL
)


def serialize_carryover_payload(
    summary_text: str,
    unclosed_states: Sequence[UnclosedCarryoverState],
    prior_end_osd: str = "",
) -> str:
    """Summary text + a fixed `[UNCLOSED_STATES_V2]` JSON block (omitted when there are no states).

    The block is a JSON array of states, or `{"end_osd": ..., "states": [...]}` when the prior slice's
    end-of-clip OSD clock is known (used for the <= 300s contiguity gate of the carryover filters).
    """
    text = _CARRYOVER_BLOCK_RE.sub("\n", summary_text or "").strip()
    states = [
        s if isinstance(s, UnclosedCarryoverState) else UnclosedCarryoverState.model_validate(s)
        for s in (unclosed_states or [])
    ]
    if not states:
        return text
    dumped = [s.model_dump() for s in states]
    body: Any = {"end_osd": prior_end_osd, "states": dumped} if prior_end_osd else dumped
    compact = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"{text}\n{CARRYOVER_BLOCK_OPEN}\n{compact}\n{CARRYOVER_BLOCK_CLOSE}"


def _parse_carryover_block(raw_summary: str) -> tuple[str, List[UnclosedCarryoverState], str]:
    raw = raw_summary or ""
    match = _CARRYOVER_BLOCK_RE.search(raw)
    if not match:
        return raw.strip(), [], ""
    text = (raw[: match.start()] + "\n" + raw[match.end():]).strip()
    states: List[UnclosedCarryoverState] = []
    end_osd = ""
    try:
        body = json.loads(match.group(1) or "[]")
        if isinstance(body, dict):
            end_osd = str(body.get("end_osd") or "")
            body = body.get("states") or []
        for item in body if isinstance(body, list) else []:
            if isinstance(item, dict):
                states.append(UnclosedCarryoverState.model_validate(item))
    except (ValueError, TypeError) as exc:
        logger.warning("Malformed [UNCLOSED_STATES_V2] carryover block ignored: %s", exc)
        return text, [], ""
    return text, states, end_osd


def parse_carryover_payload(raw_summary: str) -> tuple[str, List[UnclosedCarryoverState]]:
    """Inverse of `serialize_carryover_payload`: (summary text, structured states). Lossless; a
    malformed JSON block yields no states (never raises)."""
    text, states, _end = _parse_carryover_block(raw_summary)
    return text, states


def parse_carryover_prior_end_osd(raw_summary: str) -> str:
    """The prior slice's end-of-clip OSD clock carried in the payload ('' when absent)."""
    return _parse_carryover_block(raw_summary)[2]


_OSD_DATE_RE = re.compile(r"(\d{1,4})[-/.](\d{1,2})[-/.](\d{1,4})")
OSD_CONTIGUITY_MAX_GAP_SEC = 300.0


def _parse_osd_datetime(clock: str) -> tuple[Optional[tuple[int, int, int]], Optional[int]]:
    """((y, m, d) or None, seconds-of-day or None) from an OSD/calibrated clock string."""
    secs = _osd_seconds(clock)
    date: Optional[tuple[int, int, int]] = None
    m = _OSD_DATE_RE.search(clock or "")
    if m:
        a, b, c = m.groups()
        y, mo, d = (int(a), int(b), int(c)) if len(a) == 4 else (int(c), int(b), int(a))
        if 1 <= mo <= 12 and 1 <= d <= 31 and y >= 1000:
            date = (y, mo, d)
    return date, secs


def osd_clock_plus_seconds(clock: str, seconds: float) -> str:
    """`clock + seconds` as `YYYY-MM-DD HH:MM:SS` (date kept when readable) or `HH:MM:SS`; '' if unreadable."""
    import datetime as _dt

    date, secs = _parse_osd_datetime(clock)
    if secs is None:
        return ""
    if date is not None:
        try:
            base = _dt.datetime(date[0], date[1], date[2]) + _dt.timedelta(seconds=secs + float(seconds or 0.0))
            return base.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    total = int(round(secs + float(seconds or 0.0))) % 86_400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def osd_clocks_contiguous(
    prior_end: str, current_start: str, max_gap_sec: float = OSD_CONTIGUITY_MAX_GAP_SEC
) -> bool:
    """False only when BOTH clocks are readable and more than `max_gap_sec` apart (calendar dates
    compared when both carry one); unknown clocks count as contiguous."""
    import datetime as _dt

    d1, s1 = _parse_osd_datetime(prior_end)
    d2, s2 = _parse_osd_datetime(current_start)
    if s1 is None or s2 is None:
        return True
    if d1 is not None and d2 is not None:
        try:
            t1 = _dt.datetime(*d1) + _dt.timedelta(seconds=s1)
            t2 = _dt.datetime(*d2) + _dt.timedelta(seconds=s2)
            return abs((t2 - t1).total_seconds()) <= max_gap_sec
        except ValueError:
            pass
    gap = abs(s1 - s2)
    return min(gap, 86_400 - gap) <= max_gap_sec


# ---------------------------------------------------------------------------
# M3 §3.3.2: deterministic state-code inference and the anti-ghost / anti-double-count filters.
# ---------------------------------------------------------------------------

_RULE_STATE_CODE_MAP = {
    "B5": "SCOOP_IN_ICE_BIN",
    "C5": "TRASH_OR_FLOOR_PERSISTENT",
    "A2": "HANDWASH_WINDOW_OPEN",
    "B2": "SOAK_TIMER_ACTIVE",
    "C8": "TEA_STIR_OR_ICE_PREP_WINDOW",
}
STATIC_STATE_LEAD_IN_SEC = 10.0
UNVERIFIED_SUPERSEDE_OSD_WINDOW_SEC = 300.0
_CARRYOVER_REPLAY_RE = re.compile(
    r"carr(?:y|ied)[\s-]*over|prior\s+(?:segment|clip|video)|previous\s+(?:segment|clip|video)|"
    r"continu(?:ous|ing|es)\s+state|still\s+(?:open|present|unclosed)|inherited|持续|交接|前片|上一段",
    re.IGNORECASE,
)


def _normalise_station(text: str) -> str:
    return re.sub(r"[\s_\-]+", " ", (text or "").strip().lower())


def _station_matches(state: UnclosedCarryoverState, finding: Finding, *, strict: bool = False) -> bool:
    """Whether a finding can be the same spatial state as a carried one.

    Disjoint explicit staff tags never match. With `strict=True` (Filter 2 on a non-origin row) a
    state naming a station requires the evidence to mention that station; otherwise (ghost/replay
    rows, which by nature carry little evidence) an unmentioned station still matches.
    """
    finding_staff = _extract_finding_staff_ids(finding.evidence)
    state_staff = _extract_finding_staff_ids(state.person_label)
    if finding_staff and state_staff and not (finding_staff & state_staff):
        return False
    station = _normalise_station(state.station_or_target)
    if not station:
        return True
    if station in _normalise_station(finding.evidence):
        return True
    return not strict


def _infer_finding_state_code(
    finding: Finding, prior_unclosed_states: Sequence[UnclosedCarryoverState]
) -> str:
    """Deterministic state code for a finding (R3-L-05): exact `(rule, station)` match in the prior
    states first, then the fixed rule map; '' when no deterministic mapping exists."""
    key = _rule_key(finding.rule_id)
    if not key:
        return ""
    matches = [
        s
        for s in prior_unclosed_states
        if _rule_key(s.rule_id) == key and s.state_code and _station_matches(s, finding)
    ]
    codes = {s.state_code.strip().upper() for s in matches}
    if len(codes) == 1:
        return next(iter(codes))
    if key == "B5":
        return "" if finding.sub_item == "RTE_BAREHAND" else "SCOOP_IN_ICE_BIN"
    if key == "C4":
        blob = (finding.evidence or "").lower()
        return "APRON_MISPLACED" if ("apron" in blob or "围裙" in blob) else ""
    return _RULE_STATE_CODE_MAP.get(key, "")


def _matching_prior_state(
    finding: Finding,
    state_code: str,
    prior_unclosed_states: Sequence[UnclosedCarryoverState],
    *,
    require_already_reported: bool = False,
) -> Optional[UnclosedCarryoverState]:
    key = _rule_key(finding.rule_id)
    if not key or not state_code:
        return None
    for s in prior_unclosed_states:
        if _rule_key(s.rule_id) != key or (s.state_code or "").strip().upper() != state_code:
            continue
        if require_already_reported and not s.already_reported:
            continue
        strict = require_already_reported and not finding.origin_from_prior_segment
        if _station_matches(s, finding, strict=strict):
            return s
    return None


class CarryoverFilterStats(BaseModel):
    """Monitoring counters of `apply_carryover_filters` (logged per slice)."""

    empty_rule_id_dropped_count: int = 0
    ghost_carryover_dropped: int = 0
    placeholder_kept_count: int = 0
    origin_without_evidence_dropped: int = 0
    static_state_suppressed: int = 0


def apply_carryover_filters(
    findings: Sequence[Finding],
    prior_unclosed_states: Sequence[UnclosedCarryoverState],
    stats: Optional[CarryoverFilterStats] = None,
) -> List[Finding]:
    """Filters 1 & 2 of design §3.3.2 on slice-local (post-`sanitise`, pre-`with_segment_context`) findings.

    - Empty `rule_id` rows are dropped (R13-M-10).
    - Filter 1a: `FULL_CLIP` findings are always kept.
    - Filter 1b: a non-origin finding is dropped as a carryover-replay ghost ONLY when a prior unclosed
      state matches `(rule, inferred_state_code)` and the row is a placeholder (`N/A`) or a `00:00`
      replay without confirm moment; an unmatched placeholder is kept at `00:00` as UNVERIFIED.
    - Filter 1c: `origin_from_prior_segment=True` needs a real (non-placeholder) moment in this clip.
    - Filter 2: a static state already reported upstream (`already_reported=True`, same rule/state/
      station) is suppressed when this clip shows no new placing action (origin row or onset <= 10s).
    """
    stats = stats if stats is not None else CarryoverFilterStats()
    prior = list(prior_unclosed_states or [])
    kept: List[Finding] = []
    for f in findings:
        if not (f.rule_id or "").strip():
            stats.empty_rule_id_dropped_count += 1
            continue
        if f.status != Status.VIOLATION:
            kept.append(f)
            continue
        state_code = _infer_finding_state_code(f, prior)
        if f.timestamp_is_full_clip:
            pass  # 1a: whole-clip continuous / omission violation, never a ghost
        elif f.origin_from_prior_segment:
            if f.timestamp_was_placeholder:
                stats.origin_without_evidence_dropped += 1
                logger.info("Filter 1c: dropping origin_from_prior_segment %s without a visible moment", f.rule_id)
                continue
        else:
            matched = _matching_prior_state(f, state_code, prior) if prior else None
            replay_like = (
                f.offset_seconds == 0.0
                and not f.confirm_timestamp_in_clip
                and bool(_CARRYOVER_REPLAY_RE.search(f.evidence or ""))
            )
            if matched is not None and (f.timestamp_was_placeholder or replay_like):
                stats.ghost_carryover_dropped += 1
                logger.info("Filter 1b: dropping carryover-replay ghost %s/%s", f.rule_id, state_code)
                continue
            if f.timestamp_was_placeholder:
                stats.placeholder_kept_count += 1
                f = f.model_copy(
                    update={
                        "disposition": Disposition.UNVERIFIED,
                        "status": STATUS_FOR_DISPOSITION[Disposition.UNVERIFIED],
                        "unverified_missing": f.unverified_missing
                        or "Exact onset timestamp unspecified (N/A); verify against 5m source video",
                    }
                )
        # Filter 2: persistent static state already reported in the prior slice / adjacent video.
        if prior and not f.timestamp_is_full_clip:
            reported = _matching_prior_state(f, state_code, prior, require_already_reported=True)
            if reported is not None and (
                f.origin_from_prior_segment or f.offset_seconds <= STATIC_STATE_LEAD_IN_SEC
            ):
                stats.static_state_suppressed += 1
                logger.info("Filter 2: suppressing already-reported static state %s/%s", f.rule_id, state_code)
                continue
        kept.append(f)
    return kept


def _osd_gap_sec(a: str, b: str) -> Optional[float]:
    sec_a, sec_b = _osd_seconds(a), _osd_seconds(b)
    if sec_a is None or sec_b is None:
        return None
    gap = abs(sec_a - sec_b)
    return float(min(gap, 86_400 - gap))


def supersede_prior_unverified(
    prior_findings: Sequence[Finding],
    current_findings: Sequence[Finding],
    resolved_prior_states: Sequence[ResolvedPriorState] = (),
    *,
    osd_window_sec: float = UNVERIFIED_SUPERSEDE_OSD_WINDOW_SEC,
    current_wall_clock_start: str = "",
) -> tuple[List[Finding], int]:
    """Filter 3 (R13-M-04 ④): 1-to-1 greedy closure of the previous slice's truncated UNVERIFIED rows.

    Each closing event removes at most ONE prior UNVERIFIED of the same rule (nearest by OSD clock when
    both are readable, rejecting pairs > `osd_window_sec` apart; without a readable clock pair the
    LATEST prior UNVERIFIED — closest to the slice boundary — is closed). A `resolved_prior_states`
    moment gets its OSD clock from `current_wall_clock_start + resolved_timestamp_in_clip`:
    - case A: a current CONFIRMED/SUSPECTED row with `origin_from_prior_segment=True`;
    - case B: a `resolved_prior_states` entry with `resolution == "COMPLIANT"`.
    Returns (kept prior findings, removed count).
    """
    remaining = list(prior_findings)
    removed = 0
    closers: List[tuple[str, str]] = []
    for f in current_findings:
        if f.origin_from_prior_segment and f.disposition in FRAMEABLE:
            closers.append((_rule_key(f.rule_id), f.on_screen_clock))
    for r in resolved_prior_states or []:
        if r.resolution == "COMPLIANT":
            resolved_local = mmss_to_seconds(r.resolved_timestamp_in_clip) or 0.0
            clock = (
                osd_clock_plus_seconds(current_wall_clock_start, resolved_local)
                if current_wall_clock_start
                else ""
            )
            closers.append((_rule_key(r.rule_id), clock))
    for rule, clock in closers:
        if not rule:
            continue
        best_idx: Optional[int] = None
        best_rank: tuple = (float("inf"), 0.0)
        for idx, p in enumerate(remaining):
            if p.disposition != Disposition.UNVERIFIED or _rule_key(p.rule_id) != rule:
                continue
            if p.second_check_verdict:
                continue  # sent to manual review on its own footage, not cut off by the end of the clip
            gap = _osd_gap_sec(p.on_screen_clock, clock)
            if gap is not None and gap > osd_window_sec:
                continue
            rank = (gap if gap is not None else osd_window_sec, -float(p.global_offset_sec))
            if rank < best_rank:
                best_idx, best_rank = idx, rank
        if best_idx is not None:
            dropped = remaining.pop(best_idx)
            removed += 1
            logger.info(
                "Filter 3: superseded prior UNVERIFIED %s @ %s (superseded_unverified_count += 1)",
                dropped.rule_id,
                dropped.timestamp_in_clip,
            )
    return remaining, removed


def split_violation_counts(findings: Sequence[Finding]) -> tuple[int, int, int]:
    """(formal CONFIRMED+SUSPECTED violations, UNVERIFIED events, formal RED_LINE) for a final list.

    Keyed on `disposition` (the source of truth `sanitise()` derives `status` from), so an unsanitised
    legacy row counts the same way the Tab1 reporter does."""
    formal = [f for f in findings if f.disposition in FRAMEABLE]
    unverified = [f for f in findings if f.disposition == Disposition.UNVERIFIED]
    red = sum(1 for f in formal if f.severity == Severity.RED_LINE)
    return len(formal), len(unverified), red


# ---------------------------------------------------------------------------
# M3 §3.4: closed-form adaptive continuous evidence clip geometry (pure) + FFmpeg helpers.
# ---------------------------------------------------------------------------

CLIP_PRE_ROLL_SEC = 3.0
CLIP_POST_ROLL_SEC = 3.0
CLIP_POINT_POST_SEC = 9.0
CLIP_MIN_SEC = 12.0
CLIP_MAX_SEC = 60.0
PRIOR_TAIL_SEC = 60.0
CROSS_VIDEO_ADJACENT_OSD_SEC = 120.0
STITCH_W, STITCH_H, STITCH_FPS = 1280, 720, 24


# "非必要不超过 20 秒": evidence clips default to <= 20s; only true causal-chain rules (an earlier
# contamination/omission whose consequence is confirmed later) or cross-slice origins may run to 60s.
CLIP_STANDARD_MAX_SEC = 20.0
CAUSAL_CHAIN_CLIP_RULES: frozenset[str] = frozenset({"A2", "A3", "B2", "C8"})


def max_clip_duration_for_rule(rule_id: str, *, origin_from_prior_segment: bool = False) -> float:
    """Clip length cap for `rule_id`: `CLIP_MAX_SEC` (60s) for causal-chain rules or a finding whose
    origin lies in a prior segment, `CLIP_STANDARD_MAX_SEC` (20s) otherwise."""
    if _rule_key(rule_id or "") in CAUSAL_CHAIN_CLIP_RULES or origin_from_prior_segment:
        return CLIP_MAX_SEC
    return CLIP_STANDARD_MAX_SEC


class ClipWindow(BaseModel):
    """Closed-form clip geometry; times in source seconds (`clip_start`/`clip_end`) and clip-relative anchors."""

    mode: Literal["single", "stitch", "fallback"] = "single"
    clip_start: float = 0.0
    clip_end: float = 0.0
    clip_duration: float = 0.0
    clip_action_sec: Optional[float] = None
    clip_confirm_sec: Optional[float] = None
    capped_at_60s: bool = False
    truncated_reason: str = ""
    fallback_reason: str = ""
    # Stitch-only (prior tail file coordinates):
    tail_ss: float = 0.0
    tail_dur: float = 0.0
    head_dur: float = 0.0
    origin_global_sec: Optional[float] = None


def compute_single_video_clip_window(
    act_sec: float,
    conf_sec: Optional[float],
    source_duration_sec: float,
    *,
    max_duration_sec: float = CLIP_MAX_SEC,
) -> ClipWindow:
    """§3.4.2 closed form `[act-3s, max(start+12, act+9, conf+3)]`, capped at `max_duration_sec`
    (no jump cuts). Callers pass `max_clip_duration_for_rule(...)`: 20s for ordinary rules, 60s only
    for causal-chain rules / cross-slice origins. Only a 60s cap is reported as `capped_at_60s`; a
    20s cap sets `truncated_reason="capped_at_20s"` and drops a confirm moment past the clip end."""
    cap_sec = max(CLIP_MIN_SEC, float(max_duration_sec))
    D = max(0.0, float(source_duration_sec or 0.0))
    act = min(max(0.0, float(act_sec)), D)
    conf = None if conf_sec is None else min(max(0.0, float(conf_sec)), D)
    if conf is not None and conf < act:
        logger.warning("confirm_sec %.1f < action_sec %.1f: degrading to an instantaneous window", conf, act)
        conf = None
    clip_start = max(0.0, act - CLIP_PRE_ROLL_SEC)
    desired_end = max(
        clip_start + CLIP_MIN_SEC,
        act + CLIP_POINT_POST_SEC,
        (conf + CLIP_POST_ROLL_SEC) if conf is not None else 0.0,
    )
    capped = False
    reason = ""
    if desired_end - clip_start > cap_sec + 1e-9:
        clip_end = min(D, clip_start + cap_sec)
        if cap_sec >= CLIP_MAX_SEC - 1e-9:
            capped, reason = True, "capped_at_60s"
        else:
            capped, reason = False, "capped_at_20s"
    else:
        clip_end = min(D, desired_end)
    if clip_end - clip_start < CLIP_MIN_SEC - 1e-9:
        if D >= CLIP_MIN_SEC:
            clip_start = max(0.0, clip_end - CLIP_MIN_SEC)
            reason = reason or "clamped_video_tail"
        else:
            clip_start, clip_end = 0.0, D
            reason = "short_source_video"
    dur = max(0.0, clip_end - clip_start)
    action_rel = round(min(max(0.0, act - clip_start), dur), 1)
    confirm_rel = (
        round(min(max(0.0, conf - clip_start), dur), 1)
        if conf is not None and conf <= clip_end + 1e-9
        else None
    )
    return ClipWindow(
        mode="single",
        clip_start=round(clip_start, 3),
        clip_end=round(clip_end, 3),
        clip_duration=round(dur, 3),
        clip_action_sec=action_rel,
        clip_confirm_sec=confirm_rel,
        capped_at_60s=capped,
        truncated_reason=reason,
    )


def compute_cross_video_fallback_window(
    conf_sec: float, curr_duration_sec: float, reason: str
) -> ClipWindow:
    """§3.4.3 case B: continuous window of the CURRENT video ending 3s after the confirm moment."""
    curr_D = max(0.0, float(curr_duration_sec or 0.0))
    conf = min(max(0.0, float(conf_sec)), curr_D)
    fb_start = max(0.0, conf - (CLIP_MAX_SEC - CLIP_POST_ROLL_SEC))
    fb_end = min(curr_D, max(CLIP_MIN_SEC, conf + CLIP_POST_ROLL_SEC))
    if curr_D >= CLIP_MIN_SEC and fb_end - fb_start < CLIP_MIN_SEC:
        fb_start = max(0.0, fb_end - CLIP_MIN_SEC)
    elif curr_D < CLIP_MIN_SEC:
        fb_start, fb_end = 0.0, curr_D
    dur = max(0.0, fb_end - fb_start)
    return ClipWindow(
        mode="fallback",
        clip_start=round(fb_start, 3),
        clip_end=round(fb_end, 3),
        clip_duration=round(dur, 3),
        clip_action_sec=None,
        clip_confirm_sec=round(min(max(0.0, conf - fb_start), dur), 1),
        fallback_reason=reason,
    )


def compute_cross_video_stitch_window(
    *,
    prev_duration_sec: float,
    prev_last_slice_offset_sec: float,
    trigger_local_sec: float,
    curr_duration_sec: float,
    conf_sec: float,
    prev_tail_available: bool,
    adjacent: bool,
) -> ClipWindow:
    """§3.4.3 closed-form stitch `prior tail [origin-3s..end] + current head [0..conf+3s]` in [12s, 60s].

    When the full span exceeds 60s but the current head alone fits, the prior tail is trimmed from the
    front so the stitch is exactly 60s (continuous, confirm moment kept, `capped_at_60s=True`); only a
    missing tail, non-adjacent videos or a >= 60s head fall back to the current video (case B).
    """
    prev_D = max(0.0, float(prev_duration_sec or 0.0))
    curr_D = max(0.0, float(curr_duration_sec or 0.0))
    prev_tail_start = max(0.0, prev_D - PRIOR_TAIL_SEC)
    origin = min(
        max(0.0, float(prev_last_slice_offset_sec or 0.0) + max(0.0, float(trigger_local_sec or 0.0))),
        prev_D,
    )
    conf = min(max(0.0, float(conf_sec)), curr_D)
    if not prev_tail_available or prev_D <= 0.0:
        return compute_cross_video_fallback_window(conf, curr_D, "missing_prior_tail")
    if not adjacent:
        return compute_cross_video_fallback_window(conf, curr_D, "non_adjacent_videos")
    desired_prev_start = max(prev_tail_start, origin - CLIP_PRE_ROLL_SEC)
    tail_needed = prev_D - desired_prev_start
    head_needed = min(curr_D, max(6.0, conf + CLIP_POST_ROLL_SEC))
    capped = False
    reason = ""
    if tail_needed + head_needed > CLIP_MAX_SEC + 1e-9:
        if head_needed >= CLIP_MAX_SEC - 1e-9:
            return compute_cross_video_fallback_window(conf, curr_D, "cross_video_span_gt_60s")
        tail_needed = CLIP_MAX_SEC - head_needed
        desired_prev_start = prev_D - tail_needed
        capped, reason = True, "capped_at_60s"
    elif tail_needed + head_needed < CLIP_MIN_SEC:
        head_needed = min(curr_D, max(head_needed, CLIP_MIN_SEC - tail_needed))
        if tail_needed + head_needed < CLIP_MIN_SEC:
            desired_prev_start = max(prev_tail_start, prev_D - (CLIP_MIN_SEC - head_needed))
            tail_needed = prev_D - desired_prev_start
    tail_ss = max(0.0, desired_prev_start - prev_tail_start)
    tail_dur = max(0.0, prev_D - (prev_tail_start + tail_ss))
    stitched = tail_dur + head_needed
    action_rel = round(min(max(0.0, origin - (prev_tail_start + tail_ss)), stitched), 1)
    confirm_rel = round(min(max(0.0, tail_dur + conf), stitched), 1)
    return ClipWindow(
        mode="stitch",
        clip_start=round(prev_tail_start + tail_ss, 3),
        clip_end=round(head_needed, 3),
        clip_duration=round(stitched, 3),
        clip_action_sec=action_rel,
        clip_confirm_sec=confirm_rel,
        capped_at_60s=capped,
        truncated_reason=reason,
        tail_ss=round(tail_ss, 3),
        tail_dur=round(tail_dur, 3),
        head_dur=round(head_needed, 3),
        origin_global_sec=origin,
    )


def _kill_and_reap(proc: "asyncio.subprocess.Process") -> None:
    """Best-effort SIGKILL of a child process (already-exited processes are ignored)."""
    try:
        if proc.returncode is None:
            proc.kill()
    except ProcessLookupError:
        pass


async def _run_ffmpeg(args: List[str], timeout_sec: float, label: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        _kill_and_reap(proc)
        await proc.wait()
        logger.warning("FFmpeg timed out for %s", label)
        return False
    except asyncio.CancelledError:
        # Never leave an orphan FFmpeg behind a cancelled (watchdog-terminated) task.
        _kill_and_reap(proc)
        raise
    if proc.returncode != 0:
        logger.warning(
            "FFmpeg failed for %s: %s", label, (stderr or b"").decode("utf-8", "replace").strip()[:300]
        )
        return False
    return True


async def probe_media_duration_sec(path: Path, timeout_sec: float = 30.0) -> Optional[float]:
    """Container duration via `ffprobe`; None when unavailable/unreadable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not Path(path).exists():
        return None
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
        "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        _kill_and_reap(proc)
        await proc.wait()
        return None
    except asyncio.CancelledError:
        _kill_and_reap(proc)
        raise
    try:
        return float((out or b"").decode().strip().splitlines()[0])
    except (ValueError, IndexError):
        return None


async def _duration_ok(path: Path, target_dur: float) -> bool:
    actual = await probe_media_duration_sec(path)
    if actual is None:
        return False
    ok = 0.5 <= actual <= CLIP_MAX_SEC + 0.5 and abs(actual - target_dur) <= 1.5
    if not ok:
        logger.warning("Evidence clip %s duration check failed: %.2fs vs target %.2fs", path.name, actual, target_dur)
    return ok


_X264_FLAGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart"]


async def cut_continuous_clip(
    source_path: Path, clip_start: float, clip_dur: float, out_path: Path, timeout_sec: float = 120.0
) -> bool:
    """Single continuous re-encoded cut `[clip_start, clip_start+clip_dur]` + ffprobe duration check."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not Path(source_path).exists() or clip_dur <= 0.0:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-ss", f"{clip_start:.3f}", "-i", str(source_path), "-t", f"{clip_dur:.3f}",
        *_X264_FLAGS, str(out_path),
    ]
    if not await _run_ffmpeg(args, timeout_sec, out_path.name) or not out_path.exists():
        return False
    if not await _duration_ok(out_path, clip_dur):
        out_path.unlink(missing_ok=True)
        return False
    return True


async def extract_video_tail(
    source_path: Path, source_duration_sec: float, out_path: Path, tail_sec: float = PRIOR_TAIL_SEC
) -> Optional[float]:
    """Saves the last `min(tail_sec, D)` silent seconds as `out_path`; returns the tail start (source sec)."""
    D = max(0.0, float(source_duration_sec or 0.0))
    if D <= 0.0:
        probed = await probe_media_duration_sec(source_path)
        D = probed or 0.0
    if D <= 0.0:
        return None
    tail_start = max(0.0, D - tail_sec)
    ok = await cut_continuous_clip(source_path, tail_start, D - tail_start, out_path)
    return tail_start if ok else None


async def stitch_cross_video_clip(
    prev_tail_path: Path,
    tail_ss: float,
    tail_dur: float,
    curr_source_path: Path,
    head_dur: float,
    out_path: Path,
    timeout_sec: float = 180.0,
) -> bool:
    """One FFmpeg `filter_complex` normalising both parts to 1280x720@24fps and concatenating (never `-c copy`)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not Path(prev_tail_path).exists() or not Path(curr_source_path).exists():
        return False
    if tail_dur <= 0.0 or head_dur <= 0.0:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    norm = (
        f"scale={STITCH_W}:{STITCH_H}:force_original_aspect_ratio=decrease,"
        f"pad={STITCH_W}:{STITCH_H}:(ow-iw)/2:(oh-ih)/2,fps={STITCH_FPS},setsar=1"
    )
    filter_complex = f"[0:v]{norm}[v0];[1:v]{norm}[v1];[v0][v1]concat=n=2:v=1:a=0[outv]"
    args = [
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-ss", f"{tail_ss:.3f}", "-t", f"{tail_dur:.3f}", "-i", str(prev_tail_path),
        "-ss", "0", "-t", f"{head_dur:.3f}", "-i", str(curr_source_path),
        "-filter_complex", filter_complex, "-map", "[outv]",
        *_X264_FLAGS, str(out_path),
    ]
    if not await _run_ffmpeg(args, timeout_sec, out_path.name) or not out_path.exists():
        return False
    if not await _duration_ok(out_path, tail_dur + head_dur):
        out_path.unlink(missing_ok=True)
        return False
    return True


def apply_clip_window(finding: Finding, window: ClipWindow) -> Finding:
    """Copies a `ClipWindow` onto the Finding runtime clip fields."""
    return finding.model_copy(
        update={
            "clip_start_sec": window.clip_start,
            "clip_end_sec": window.clip_end,
            "clip_action_sec": window.clip_action_sec,
            "clip_confirm_sec": window.clip_confirm_sec,
            "clip_duration_sec": window.clip_duration,
            "clip_capped_at_60s": window.capped_at_60s,
            "clip_truncated_reason": window.truncated_reason,
        }
    )


async def extract_evidence_clip(
    source_clip_path: Path,
    center_offset_sec: float,
    out_path: Path,
    pre_sec: float = 2.0,
    post_sec: float = 18.0,
    timeout_sec: float = 60.0,
) -> bool:
    """Cuts a 20s (`[T-2s, T+18s]`) MP4 evidence video clip around `center_offset_sec` via FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not source_clip_path.exists():
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    start_sec = max(0.0, center_offset_sec - pre_sec)
    duration_sec = pre_sec + post_sec

    codec_flags = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-movflags", "+faststart"]
    args = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-ss",
        f"{start_sec:.2f}",
        "-t",
        f"{duration_sec:.2f}",
        "-i",
        str(source_clip_path),
        "-an",
        *codec_flags,
        str(out_path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("Evidence clip extraction timed out for %s", out_path.name)
        return False

    if proc.returncode != 0 or not out_path.exists():
        # Fallback to copy if libx264 isn't available or fails
        logger.warning(
            "libx264 encode failed for %s (%s), falling back to stream copy",
            out_path.name,
            stderr.decode("utf-8", "replace").strip()[:200] or "no stderr",
        )
        fallback_args = [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{start_sec:.2f}",
            "-t",
            f"{duration_sec:.2f}",
            "-i",
            str(source_clip_path),
            "-an",
            "-c:v",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        proc_fb = await asyncio.create_subprocess_exec(
            *fallback_args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, stderr_fb = await asyncio.wait_for(proc_fb.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            proc_fb.kill()
            await proc_fb.wait()
            logger.warning("Evidence clip fallback extraction timed out for %s", out_path.name)
            return False

        if proc_fb.returncode != 0 or not out_path.exists():
            logger.warning(
                "Evidence clip extraction failed for %s: %s",
                out_path.name,
                stderr_fb.decode("utf-8", "replace")[:200],
            )
            return False
    return True


def _parse_window_result_or_repair(raw_text: str, schema: Any = WindowResult) -> Any:
    """Parses `WindowResult` JSON and gracefully salvages complete findings if output was truncated at token limit."""
    cleaned = (raw_text or "").strip()
    try:
        return schema.model_validate_json(cleaned)
    except Exception as first_err:
        m = re.search(r'"findings"\s*:\s*\[', cleaned)
        findings_idx = m.start() if m else -1
        last_brace = cleaned.rfind("}")
        if findings_idx != -1 and last_brace > findings_idx:
            pos = last_brace
            while pos > findings_idx:
                candidate = cleaned[: pos + 1].rstrip().rstrip(",") + "]}"
                try:
                    salvaged = schema.model_validate_json(candidate)
                    logger.warning(
                        "Salvaged %d complete findings from truncated WindowResult JSON response.",
                        len(salvaged.findings),
                    )
                    return salvaged
                except Exception:
                    pos = cleaned.rfind("}", findings_idx, pos)
        raise first_err


# Agentic video understanding is served for Gemini 3.x and Gemini 4.x models (live probe on Vertex
# `global` and `asia-southeast1`, 2026-10-22: `gemini-4-argon` and `gemini-3.8-flash` both accept
# `media_processing=AGENTIC`).
# Agentic timeout & thinking-budget ladder (`AgenticAuditor.analyze_segment`):
#   1. primary agentic call, temperature=0.0, NO `thinking_config` (native dynamic thinking). A
#      fixed thinking_budget=24576 here inflated gemini-3.8-flash agentic thoughts +81%
#      (208k -> 375k tokens on the Golden Set), triggered 504s and over-thinking; a 504/deadline is
#      NOT retried with the same deterministic request;
#   2. on 504/deadline: one agentic call at temperature=0.2, thinking_budget=12288 (or without
#      `thinking_config` when the model rejects `thinking_budget` with 400 INVALID_ARGUMENT);
#   3. on a second 504/deadline: static sampling for that segment only.
AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET: int = 12288
# Models (this process) that answered a `thinking_budget` request with 400 INVALID_ARGUMENT (e.g. a
# `thinking_level`-only Gemini 3 Pro / 4 variant picked on Tab3): the ladder runs without
# `thinking_config` for them (`is_thinking_budget_unsupported_error`).
_THINKING_BUDGET_UNSUPPORTED_MODELS: set[str] = set()
_THINKING_BUDGET_ERROR_MARKERS = ("thinking_budget", "thinkingbudget", "thinking budget", "thinking_config", "thinkingconfig")
_INVALID_ARGUMENT_RE = re.compile(r"\b400\b|INVALID_ARGUMENT")

AGENTIC_VIDEO_MODEL_MARKER = "gemini-3"
AGENTIC_VIDEO_MODEL_MARKERS = ("gemini-3", "gemini-4")

# Not every Gemini 3.x model has agentic video enabled: on Vertex `global` (probe 2026-10-20)
# `gemini-3.8-flash` accepts `media_processing=AGENTIC`, while `gemini-3.5-flash` and
# `gemini-3.1-pro-preview` answer `400 INVALID_ARGUMENT: Agentic video processing is not enabled
# for this model`. The first slice that hits that error marks the model here and every later
# slice in this process goes straight to static sampling, so a Tab3 evaluation of such a model
# costs one failed call instead of failing every clip. Per process on purpose: the registry is
# learned from the live endpoint, so a model that gains agentic serving is picked up on restart.
_AGENTIC_UNSUPPORTED_MODELS: set[str] = set()


def is_agentic_not_enabled_error(exc: BaseException) -> bool:
    """True when `exc` is Vertex's `Agentic video processing is not enabled for this model` 400.

    google-genai's `APIError` keeps the server message in `.message` and repeats it inside
    `str(exc)` (`400 INVALID_ARGUMENT. {'error': {...}}`); both are checked.
    """
    texts = (str(exc), str(getattr(exc, "message", "") or ""))
    return any(AGENTIC_NOT_ENABLED_MARKER in text for text in texts)


def is_deadline_exceeded_error(exc: BaseException) -> bool:
    """True when `exc` is Vertex AI's 504 DEADLINE_EXCEEDED / Gateway Timeout or client TimeoutError.

    Same predicate `generate_content_with_retry(retry_on_deadline=False)` refuses to retry.
    """
    return is_deadline_error(exc)


def is_thinking_budget_unsupported_error(exc: BaseException) -> bool:
    """True when `exc` is a 400 INVALID_ARGUMENT that rejects `thinking_budget` / `thinking_config`.

    Structured API errors must carry code 400 (or status INVALID_ARGUMENT); unstructured ones a
    word-bounded `400` or `INVALID_ARGUMENT` in the text. The mention is matched case-insensitively.
    """
    texts = (str(exc), str(getattr(exc, "message", "") or ""))
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        is_400 = code == 400 or str(getattr(exc, "status", "") or "").upper() == "INVALID_ARGUMENT"
    else:
        is_400 = any(_INVALID_ARGUMENT_RE.search(text) for text in texts)
    if not is_400:
        return False
    lowered = " ".join(texts).lower()
    return any(marker in lowered for marker in _THINKING_BUDGET_ERROR_MARKERS)


def mark_agentic_unsupported(model_name: str) -> None:
    """Remembers for this process that `model_name` rejects agentic video (see `wants_agentic_video`)."""
    if model_name:
        _AGENTIC_UNSUPPORTED_MODELS.add(model_name)


def wants_agentic_video(model_name: str, media_processing: Optional[str] = None) -> bool:
    """True when agentic video mode is enabled (the default) AND `model_name` is a Gemini 3.x model
    that has not been marked as rejecting agentic video (`mark_agentic_unsupported`).

    `media_processing` defaults to `config.video_media_processing` (env `VIDEO_MEDIA_PROCESSING`,
    default "agentic"), read at call time.
    """
    mode = media_processing if media_processing is not None else config.video_media_processing
    if mode != "agentic" or not any(
        marker in (model_name or "") for marker in (AGENTIC_VIDEO_MODEL_MARKER, *AGENTIC_VIDEO_MODEL_MARKERS)
    ):
        return False
    return model_name not in _AGENTIC_UNSUPPORTED_MODELS


def effective_media_mode(
    model_name: str, media_processing: Optional[str] = None
) -> Literal["agentic", "static"]:
    """The sampling mode `build_video_part` uses for `model_name` right now: `"agentic"` only when
    `wants_agentic_video` holds, `"static"` otherwise (switch off, non-3.x model, or a model that
    fell back after the not-enabled 400). Eval records report this, not the configured switch."""
    return "agentic" if wants_agentic_video(model_name, media_processing) else "static"


def enable_agentic_media_processing(video_part: types.Part) -> bool:
    """Sets `media_processing = MediaProcessing.AGENTIC` on a video Part.

    In google-genai `media_processing` is a field of `types.Part`, not of `GenerateContentConfig`
    (setting it on the config raises `ValueError: ... has no field "media_processing"`). If the
    installed SDK has no such field, log a WARNING and leave the Part on static frame sampling
    rather than failing silently.
    """
    agentic = getattr(getattr(types, "MediaProcessing", None), "AGENTIC", None)
    part_fields = getattr(type(video_part), "model_fields", None) or {}
    if agentic is None or "media_processing" not in part_fields:
        logger.warning(
            "Installed google-genai SDK has no Part.media_processing / MediaProcessing.AGENTIC; "
            "this slice falls back to static frame sampling."
        )
        return False
    video_part.media_processing = agentic
    return True


def build_video_part(
    segment: VideoSliceSegment, model_name: str, media_processing: Optional[str] = None
) -> types.Part:
    """Builds the video Part for one slice (gs:// URI when uploaded, inline bytes otherwise).

    Uses agentic video mode by default when `wants_agentic_video(model_name, media_processing)` is
    True; the switch applies the same way on both branches.
    """
    if segment.gcs_uri:
        video_part = types.Part.from_uri(file_uri=segment.gcs_uri, mime_type="video/mp4")
    elif segment.local_path is not None and segment.local_path.exists():
        video_part = types.Part.from_bytes(
            data=segment.local_path.read_bytes(), mime_type="video/mp4"
        )
    else:
        raise FileNotFoundError(
            f"VideoSliceSegment for '{segment.source_filename}' has neither gcs_uri nor an existing local_path ({segment.local_path!r})."
        )
    if wants_agentic_video(model_name, media_processing):
        enable_agentic_media_processing(video_part)
    return video_part


class AgenticAuditor:
    """Runs the Tab 0 `Active_Model_Version` over each slice (agentic video mode by default for
    Gemini 3.x, static fallback for a model that rejects it) under the Gemini semaphore and cuts
    evidence clips around each detected action."""

    def __init__(self, gemini_concurrency: int = config.gemini_concurrency) -> None:
        self._gemini_semaphore = asyncio.Semaphore(gemini_concurrency)

    async def analyze_segment(
        self,
        *,
        audit_id: str,
        folder_id: str,
        segment: VideoSliceSegment,
        prompt_cfg: PromptModelConfig,
        prior_carryover_summary: str = "",
        evidence_dir: Optional[Path] = None,
        cut_evidence_clips: bool = True,
    ) -> tuple[WindowResult, TokenLedgerRow]:
        """Analyzes one segment (see `build_video_part` for the agentic switch) and returns sanitized
        findings + ledger row.

        `prior_carryover_summary` may carry a `[UNCLOSED_STATES_V2]` block (`serialize_carryover_payload`);
        its structured states drive the deterministic anti-ghost filters (`apply_carryover_filters`).
        Evidence clips are cut here only when `evidence_dir` is given and `cut_evidence_clips` is True
        (`AuditService` passes `evidence_dir=None` and cuts from the full source after checkpointing).
        """
        t0 = time.monotonic()
        _summary_text, prior_unclosed_states, prior_end_osd = _parse_carryover_block(
            prior_carryover_summary
        )
        pack = getattr(prompt_cfg, "prompt_pack", None) or bundled_pack()
        relay_prefix = (
            fill(pack.text(prompt_store.CARRYOVER_PREFIX), prior_carryover_summary=prior_carryover_summary)
            if prior_carryover_summary
            else ""
        )
        user_prompt = fill(
            pack.text(prompt_store.SEGMENT_TASK),
            carryover_prefix=relay_prefix,
            source_filename=segment.source_filename,
            segment_index=segment.segment_index,
            start_sec=int(segment.start_offset_sec),
            end_sec=int(segment.end_offset_sec),
        )

        model_name = prompt_cfg.active_model_version
        # Decided before the call: a concurrent slice may mark the model unsupported while this
        # request is in flight, and the fallback below must key off what THIS request sent.
        sent_agentic = wants_agentic_video(model_name)
        video_part = build_video_part(segment, model_name)

        result_schema = window_result_with_face_contacts() if face_contacts_wanted(prompt_cfg) else WindowResult
        gen_config = types.GenerateContentConfig(
            system_instruction=prompt_cfg.system_instruction,
            response_mime_type="application/json",
            response_schema=result_schema,
            temperature=0.0,
            max_output_tokens=24576,
        )
        # Ladder step 1: native dynamic thinking -- `gen_config` carries no `thinking_config`.
        timeout_ms = gemini_timeout_ms_for_slice(segment.end_offset_sec - segment.start_offset_sec)

        async def _primary_call(cfg: types.GenerateContentConfig) -> Any:
            return await generate_content_with_retry(
                model=model_name,
                contents=[video_part, user_prompt],
                gen_config=cfg,
                timeout_ms=timeout_ms,
                max_attempts=3 if sent_agentic else 4,
                # Agentic: 429/503 still retry, a 504/deadline raises after one attempt
                # straight to the degraded retry below (no second blind 600s call).
                retry_on_deadline=not sent_agentic,
            )

        async with self._gemini_semaphore:
            try:
                response = await _primary_call(gen_config)
            except Exception as exc:
                if sent_agentic and is_agentic_not_enabled_error(exc):
                    # `_is_transient_error` excludes this marker, so the 400 arrives after a single
                    # attempt. Mark the model, rebuild the Part (now static) and call once more; any
                    # failure of the static call propagates unchanged.
                    mark_agentic_unsupported(model_name)
                    logger.warning(
                        "Model %s does not support agentic video; falling back to static sampling for the rest of this process",
                        model_name,
                    )
                    video_part = build_video_part(segment, model_name)
                    response = await generate_content_with_retry(
                        model=model_name,
                        contents=[video_part, user_prompt],
                        gen_config=gen_config,
                        timeout_ms=timeout_ms,
                    )
                elif sent_agentic and is_deadline_exceeded_error(exc):
                    # Under temperature=0.0, a dense multi-person clip in AGENTIC mode can enter a
                    # deterministic multi-round tool/thinking trajectory that exceeds Vertex AI's
                    # 600s unary HTTP gateway limit (504 DEADLINE_EXCEEDED). Ladder step 2: retry
                    # once in AGENTIC mode with perturbed temperature=0.2 and a tighter
                    # thinking_budget (AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET); a 429/503 on it may
                    # retry once, a second 504/deadline goes straight to step 3: static sampling for
                    # THIS segment only (without marking the model unsupported for later clips).
                    retry_budget_ok = model_name not in _THINKING_BUDGET_UNSUPPORTED_MODELS
                    logger.warning(
                        "Model %s hit 504/deadline timeout in agentic mode on %s (seg #%d); "
                        "retrying once in agentic mode with temperature=0.2 and thinking_budget=%s",
                        model_name,
                        segment.source_filename,
                        segment.segment_index,
                        AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET if retry_budget_ok else "unset",
                    )
                    perturbed_update: dict[str, Any] = {"temperature": 0.2}
                    if retry_budget_ok:
                        perturbed_update["thinking_config"] = types.ThinkingConfig(
                            thinking_budget=AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET
                        )
                    perturbed_cfg = gen_config.model_copy(update=perturbed_update)

                    async def _degraded_call(cfg: types.GenerateContentConfig) -> Any:
                        return await generate_content_with_retry(
                            model=model_name,
                            contents=[video_part, user_prompt],
                            gen_config=cfg,
                            timeout_ms=timeout_ms,
                            max_attempts=2,
                            retry_on_deadline=False,
                        )

                    try:
                        try:
                            response = await _degraded_call(perturbed_cfg)
                        except Exception as exc_budget:
                            if not (retry_budget_ok and is_thinking_budget_unsupported_error(exc_budget)):
                                raise
                            # The model rejects `thinking_budget` (400, deterministic): remember it
                            # for this process and repeat step 2 at temperature=0.2 without
                            # `thinking_config`; its errors flow into the handler below.
                            _THINKING_BUDGET_UNSUPPORTED_MODELS.add(model_name)
                            logger.warning(
                                "Model %s rejects thinking_budget; running the agentic timeout retry "
                                "without thinking_config for the rest of this process",
                                model_name,
                            )
                            response = await _degraded_call(
                                gen_config.model_copy(update={"temperature": 0.2})
                            )
                    except Exception as exc2:
                        if not is_deadline_exceeded_error(exc2):
                            raise
                        logger.warning(
                            "Model %s hit persistent 504/deadline timeout in agentic mode on %s (seg #%d); "
                            "falling back to static sampling for this segment only",
                            model_name,
                            segment.source_filename,
                            segment.segment_index,
                        )
                        static_part = build_video_part(
                            segment, model_name, media_processing="static"
                        )
                        response = await generate_content_with_retry(
                            model=model_name,
                            contents=[static_part, user_prompt],
                            gen_config=gen_config,
                            timeout_ms=timeout_ms,
                            max_attempts=2,
                        )
                else:
                    raise

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        parsed: WindowResult = (
            response.parsed
            if getattr(response, "parsed", None) is not None
            else _parse_window_result_or_repair(response.text or "", result_schema)
        )

        if prior_unclosed_states and not osd_clocks_contiguous(
            prior_end_osd, parsed.calibrated_wall_clock_start
        ):
            # §3.3.2: carryover only binds contiguous footage (OSD gap <= 300s, same date).
            logger.info(
                "Ignoring %d prior unclosed state(s) for %s seg #%d: OSD %r -> %r is not contiguous",
                len(prior_unclosed_states),
                segment.source_filename,
                segment.segment_index,
                prior_end_osd,
                parsed.calibrated_wall_clock_start,
            )
            prior_unclosed_states = []
        sanitised_findings: List[Finding] = []
        filter_stats = CarryoverFilterStats()
        reconciled_findings = apply_carryover_filters(
            _reconcile_a1_and_a2_findings(
                [raw_f.sanitise() for raw_f in parsed.findings if (raw_f.rule_id or "").strip()]
            ),
            prior_unclosed_states,
            filter_stats,
        )
        filter_stats.empty_rule_id_dropped_count += sum(
            1 for raw_f in parsed.findings if not (raw_f.rule_id or "").strip()
        )
        _cfg_cc = getattr(prompt_cfg, "country_code", "")
        if isinstance(_cfg_cc, str) and _cfg_cc.strip():
            # M4 (design §4.3): structured country override after sanitise(), before clips & dedup.
            reconciled_findings = apply_country_override_to_findings(reconciled_findings, prompt_cfg)
        reconciled_findings = apply_sheet_policy_to_findings(reconciled_findings, prompt_cfg)
        if any(filter_stats.model_dump().values()):
            logger.info(
                "Carryover filters on %s seg #%d: %s",
                segment.source_filename,
                segment.segment_index,
                filter_stats.model_dump(),
            )
        anchored_findings: List[Finding] = []
        for clean_f in reconciled_findings:
            if clean_f.origin_from_prior_segment and clean_f.confirm_timestamp_in_clip:
                # Cross-slice/cross-video: Col C anchors at the confirm moment inside THIS clip; the
                # model's own action stamp is kept as `origin_timestamp_in_clip`.
                clean_f = clean_f.model_copy(
                    update={
                        "origin_timestamp_in_clip": clean_f.origin_timestamp_in_clip
                        or clean_f.timestamp_in_clip,
                        "timestamp_in_clip": clean_f.confirm_timestamp_in_clip,
                    }
                )
            anchored_findings.append(clean_f)
        # Optional Sheet Col J `merge_window_sec`: fold same-person / same-subtype repeats of this
        # slice BEFORE any clip is cut, so one consolidated event yields ONE continuous clip
        # `[first onset - 3s, last end + 3s]` (60s cap) here and in `AuditService._cut_one_clip`.
        # With the second check on, repeats are folded after it (each occurrence must be checked on its own).
        if not getattr(getattr(prompt_cfg, "switches", None), "second_check_model", ""):
            anchored_findings = consolidate_intra_video_findings(
                anchored_findings, rule_merge_window_map(getattr(prompt_cfg, "rules", None) or [])
            )
        for clean_f in anchored_findings:
            if (
                cut_evidence_clips
                and clean_f.disposition in FRAMEABLE
                and evidence_dir is not None
                and segment.local_path is not None
                and segment.local_path.exists()
            ):
                clip_name = build_evidence_clip_filename(
                    audit_id=audit_id,
                    video_file_id=segment.source_file_id,
                    segment_index=segment.segment_index,
                    rule_id=clean_f.rule_id,
                    timestamp_in_clip=clean_f.timestamp_in_clip,
                    evidence=clean_f.evidence,
                )
                clip_out = evidence_dir / clip_name
                slice_dur = max(0.0, float(segment.end_offset_sec) - float(segment.start_offset_sec))
                window = compute_single_video_clip_window(
                    clean_f.offset_seconds,
                    None if clean_f.origin_from_prior_segment else clean_f.confirm_offset_seconds,
                    slice_dur,
                    max_duration_sec=max_clip_duration_for_rule(
                        clean_f.rule_id, origin_from_prior_segment=clean_f.origin_from_prior_segment
                    ),
                )
                ok = await cut_continuous_clip(
                    segment.local_path, window.clip_start, window.clip_duration, clip_out
                )
                if ok:
                    clean_f = apply_clip_window(clean_f, window).model_copy(
                        update={"evidence_clip_local_path": str(clip_out)}
                    )
                else:
                    clean_f = clean_f.model_copy(
                        update={"clip_fallback_reason": "ffmpeg_or_duration_check_failed"}
                    )
            if (
                clean_f.status == Status.VIOLATION
                and not clean_f.evidence_drive_url
                and segment.source_file_id
            ):
                clean_f = clean_f.model_copy(
                    update={
                        "evidence_drive_url": build_source_video_url(segment.source_file_id)
                    }
                )
            clean_f = clean_f.with_segment_context(
                segment.segment_index, segment.start_offset_sec
            )
            sanitised_findings.append(clean_f)

        parsed = parsed.model_copy(update={"findings": sanitised_findings})

        usage = getattr(response, "usage_metadata", None)
        # Agentic video mode bills the frames the model pulls in as tool-use prompt tokens, not as
        # prompt tokens (Round 49: 198k-247k of them for one 302 s slice, vs 9.6k prompt tokens).
        # They are input tokens, so count them in the input column and price them at the input
        # rate; otherwise Tab 2 shows a total that its cost and its own columns do not add up to.
        tool_tokens = int(getattr(usage, "tool_use_prompt_token_count", 0) or 0)
        p_tokens = int(getattr(usage, "prompt_token_count", 0) or 0) + tool_tokens
        t_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0)
        c_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        tot_tokens = int(
            getattr(usage, "total_token_count", 0) or (p_tokens + t_tokens + c_tokens)
        )

        cost_usd = round(
            (p_tokens / 1_000_000.0) * config.input_cost_per_million_usd
            + ((t_tokens + c_tokens) / 1_000_000.0) * config.output_cost_per_million_usd,
            4,
        )
        violation_count = sum(
            1 for f in sanitised_findings if f.status == Status.VIOLATION
        )
        formal_cnt, unverified_cnt, _red = split_violation_counts(sanitised_findings)

        ledger = TokenLedgerRow(
            audit_id=audit_id,
            auditor_folder_id=folder_id,
            video_filename=segment.source_filename,
            video_duration_sec=segment.end_offset_sec - segment.start_offset_sec,
            resolution=f"{segment.width}x{segment.height}",
            model_version_used=prompt_cfg.active_model_version,
            prompt_version_used=prompt_cfg.active_prompt_version,
            prompt_token_count=p_tokens,
            thoughts_token_count=t_tokens,
            candidates_token_count=c_tokens,
            total_token_count=tot_tokens,
            estimated_cost_usd=cost_usd,
            e2e_latency_ms=elapsed_ms,
            flagged_events_count=violation_count,
            fallback_warning=prompt_cfg.model_fallback_warning,
            formal_violations_count=formal_cnt,
            unverified_events_count=unverified_cnt,
        )
        return parsed, ledger
