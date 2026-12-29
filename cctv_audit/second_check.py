"""Second check: another model looks at every alert again, alone, before it is reported.

Off unless Tab0 `Second_Check_Model` names a model. One question per alert: the footage around that alert
(a time window of the slice already uploaded for the first pass), the one SOP rule it is about, and what
the first pass claimed. Alerts of one video never share a question, so one wrong alert cannot take a right
one with it.

    SUPPORTED                    the alert stays exactly as it was
    CONTRADICTED / NOT_VISIBLE   the alert becomes UNVERIFIED (pending manual check) with the reason
    no answer                    the alert stays as it was and says so

Nothing is ever deleted, and no exempted item can come back: alerts were already filtered by the store's
exemptions, the rule text comes from the already filtered rules, and the filter runs once more at the end.

With Tab0 `Face_Contact_List` = ON the first pass also lists every hand-to-face contact without judging it
(`face_contacts.md`). Each contact the first pass did not report itself is put to the second check as a
possible A2; only then can it become a row.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence

from google.genai import types
from pydantic import BaseModel, Field

from . import prompt_store
from .agentic_auditor import (
    FRAMEABLE,
    Disposition,
    FaceContact,
    Finding,
    Severity,
    TokenLedgerRow,
    _extract_finding_staff_ids,
    _rule_key,
    apply_country_override_to_findings,
    apply_sheet_policy_to_findings,
    face_contacts_wanted,
    osd_clock_plus_seconds,
    seconds_to_mmss,
)
from .config import config
from .gcp import generate_content_with_retry
from .prompt_store import bundled_pack, fill

logger = logging.getLogger("cctv_audit.second_check")

LEDGER_KIND = "second_check"
FACE_RULE_ID = "A2"
# `A1` only defines the contamination triggers; the violation is reported under `A2`, so an A2 question
# needs both texts.
_RULE_TEXT_PARTS: Dict[str, tuple[str, ...]] = {"A2": ("A1", "A2")}

PRE_ROLL_SEC = 5.0
POST_ROLL_SEC = 15.0
FACE_FOLLOW_UP_SEC = 60.0  # did the person wash, or touch food / tools / gloves afterwards?
MAX_FPS = 5.0
MAX_FRAMES = 450  # 90 s at 5 fps; a longer window keeps its full length at a lower rate, never a gap
MIN_FPS = 1.0
FACE_CONTACTS_PER_5_MIN = 12
FACE_CONTACTS_MIN = 4  # a short clip may hold several people
FACE_DUPLICATE_SEC = 5.0
CONCURRENCY = 4
CALL_TIMEOUT_MS = 180_000
CALL_ATTEMPTS = 3
VIDEO_TIMEOUT_SEC = 900.0

SUPPORTED, CONTRADICTED, NOT_VISIBLE, NOT_CHECKED = "SUPPORTED", "CONTRADICTED", "NOT_VISIBLE", "NOT_CHECKED"
NOT_CHECKED_NOTE = "[Second check not completed]"


class SecondCheckAnswer(BaseModel):
    """Response schema of one question. The order makes the model describe before it judges."""

    what_is_visible: str = Field(description="Only what can actually be seen, not the alert's wording")
    seen_from: str = Field(description="Whether the decisive action is directly visible, blocked or out of frame")
    verdict: Literal["SUPPORTED", "CONTRADICTED", "NOT_VISIBLE"]
    reason: str = Field(description="One sentence a store supervisor can check against the clip")


@dataclass(frozen=True)
class SliceRef:
    """Where the footage of one slice is, and where it starts in the source video."""

    uri: str
    start_sec: float
    duration_sec: float
    wall_clock_start: str = ""


@dataclass
class SecondCheckResult:
    findings: List[Finding]
    ledger_row: Optional[TokenLedgerRow] = None


def second_check_model(prompt_cfg: Any) -> str:
    model = getattr(getattr(prompt_cfg, "switches", None), "second_check_model", "")
    return model if isinstance(model, str) else ""


def check_window(local_start: float, local_end: float, slice_duration: float, *, pre: float, post: float) -> tuple[int, int, float]:
    """`(start, end, fps)` inside the slice: whole seconds, never a cut-out middle."""
    start = max(0, math.floor(local_start - pre))
    end = min(math.ceil(slice_duration), math.ceil(max(local_start, local_end) + post))
    if end - start < 1:
        start, end = max(0, end - 10), max(1, end)
    fps = max(MIN_FPS, min(MAX_FPS, MAX_FRAMES / (end - start)))
    return start, end, round(fps, 2)


def _rule_texts(rule_id: str, rules: Sequence[Any]) -> tuple[str, str]:
    key = _rule_key(rule_id)
    wanted = _RULE_TEXT_PARTS.get(key, (key,))
    by_key = {_rule_key(r.rule_id): r for r in rules}
    found = [by_key[k] for k in wanted if k in by_key]
    if key not in by_key:
        return "", ""
    text = "\n\n".join(
        "\n".join(p for p in (r.check_instruction, r.fail_criteria and f"Fail: {r.fail_criteria}") if p) for r in found
    )
    return str(by_key[key].name or key), text


@dataclass
class _Question:
    alert: str
    rule_id: str
    slice_ref: SliceRef
    local_start: float
    window: tuple[int, int, float]


class SecondChecker:
    """Runs the second check of one source video. One instance per service, so the limit is per container."""

    def __init__(self, concurrency: int = CONCURRENCY, video_timeout_sec: float = VIDEO_TIMEOUT_SEC) -> None:
        self._semaphore = asyncio.Semaphore(concurrency)
        self._video_timeout_sec = video_timeout_sec

    async def check_video(
        self,
        *,
        audit_id: str,
        folder_id: str,
        video_filename: str,
        findings: Sequence[Finding],
        slices: Mapping[int, SliceRef],
        prompt_cfg: Any,
        face_contacts: Optional[Mapping[int, Sequence[FaceContact]]] = None,
    ) -> SecondCheckResult:
        """Checks the formal findings and, when wanted, the listed hand-to-face contacts. Never raises."""
        model = second_check_model(prompt_cfg)
        if not model:
            return SecondCheckResult(list(findings))
        t0 = time.monotonic()
        rows: List[Optional[Finding]] = list(findings)
        jobs: List[tuple[int, Optional[FaceContact], _Question]] = []
        carried = 0
        for idx, f in enumerate(findings):
            if f.disposition not in FRAMEABLE or f.second_check_verdict:
                continue
            if f.origin_from_prior_segment:
                carried += 1  # the decisive trigger lies in the previous slice, outside this footage
                continue
            jobs.append((idx, None, self._question_for_finding(f, slices.get(f.segment_index))))
        skipped_contacts = 0
        if face_contacts and face_contacts_wanted(prompt_cfg):
            picked, skipped_contacts = self._pick_contacts(findings, face_contacts, slices)
            for seg, contact in picked:
                jobs.append((seg, contact, self._question_for_contact(contact, slices[seg], prompt_cfg)))

        tasks = [asyncio.create_task(self._ask(model, q, prompt_cfg)) for _idx, _c, q in jobs]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=self._video_timeout_sec)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=10.0)
                logger.error("Second check of %s: %d of %d questions timed out", video_filename, len(pending), len(tasks))

        tally = {SUPPORTED: 0, CONTRADICTED: 0, NOT_VISIBLE: 0, NOT_CHECKED: 0}
        tokens = {"prompt": 0, "thoughts": 0, "candidates": 0}
        errors: List[str] = []
        contact_rows = contacts_asked = 0
        for (idx, contact, q), task in zip(jobs, tasks):
            answer, usage, error = (None, {}, "timed out")
            if task.done() and not task.cancelled():
                answer, usage, error = task.result()
            for k in tokens:
                tokens[k] += usage.get(k, 0)
            verdict = answer.verdict if answer else NOT_CHECKED
            if contact is None:
                tally[verdict] += 1  # alerts only: a dismissed hand-to-face contact never was an alert
            else:
                contacts_asked += 1
            if error:
                errors.append(error)
            if contact is None:
                rows[idx] = _apply_answer(rows[idx], answer)
            elif answer and verdict != CONTRADICTED:
                rows.append(_finding_from_contact(contact, answer, q.slice_ref, idx, prompt_cfg))
                contact_rows += 1

        kept = [r for r in rows if r is not None]
        if str(getattr(prompt_cfg, "country_code", "") or "").strip():
            kept = apply_country_override_to_findings(kept, prompt_cfg)
        kept = apply_sheet_policy_to_findings(kept, prompt_cfg)
        if not jobs and not carried:
            return SecondCheckResult(kept)

        note = (
            f"Second check of alerts: {tally[SUPPORTED]} confirmed, {tally[CONTRADICTED] + tally[NOT_VISIBLE]} sent to "
            f"manual check, {tally[NOT_CHECKED]} not completed"
            + (f", {carried} carried over from the previous clip (not checked)" if carried else "")
            + (f"; hand-to-face contacts: {contacts_asked} checked, {contact_rows} reported" if contacts_asked else "")
            + (f", {skipped_contacts} beyond the limit not checked" if skipped_contacts else "")
            + (f"; ⚠️ {errors[0][:160]}" if errors else "")
        )
        logger.info("Job %s %s: %s", audit_id, video_filename, note)
        out_tokens = tokens["thoughts"] + tokens["candidates"]
        ledger = TokenLedgerRow(
            audit_id=audit_id,
            auditor_folder_id=folder_id,
            video_filename=video_filename,
            video_duration_sec=0.0,
            resolution="-",
            model_version_used=model,
            prompt_version_used=f"{getattr(prompt_cfg, 'active_prompt_version', '')} · second check",
            prompt_token_count=tokens["prompt"],
            thoughts_token_count=tokens["thoughts"],
            candidates_token_count=tokens["candidates"],
            total_token_count=tokens["prompt"] + out_tokens,
            estimated_cost_usd=round(
                tokens["prompt"] / 1e6 * config.second_check_input_cost_per_million_usd
                + out_tokens / 1e6 * config.second_check_output_cost_per_million_usd,
                4,
            ),
            e2e_latency_ms=int((time.monotonic() - t0) * 1000),
            fallback_warning=note,
            row_kind=LEDGER_KIND,
        )
        return SecondCheckResult(kept, ledger)

    @staticmethod
    def _question_for_finding(f: Finding, ref: Optional[SliceRef]) -> _Question:
        ref = ref or SliceRef(uri="", start_sec=0.0, duration_sec=0.0)
        start = max(0.0, float(f.global_offset_sec) - ref.start_sec)
        confirm = f.confirm_global_offset_sec
        end = max(start, float(confirm) - ref.start_sec) if confirm is not None else start
        if f.timestamp_is_full_clip or f.timestamp_was_placeholder:
            start, end = 0.0, ref.duration_sec  # "the whole clip" / no usable time: show all of it
        window = check_window(start, end, ref.duration_sec, pre=PRE_ROLL_SEC, post=POST_ROLL_SEC)
        return _Question(f.evidence, f.rule_id, ref, start, window)

    @staticmethod
    def _question_for_contact(c: FaceContact, ref: SliceRef, prompt_cfg: Any) -> _Question:
        pack = getattr(prompt_cfg, "prompt_pack", None) or bundled_pack()
        alert = fill(
            pack.text(prompt_store.FACE_CONTACT_ALERT),
            person=c.person or "A staff member",
            what_touched=c.what_touched,
            with_what=c.with_what,
            start=seconds_to_mmss(c.start_sec),
            end=seconds_to_mmss(c.end_sec),
            seconds=f"{max(0.0, c.end_sec - c.start_sec):.1f}",
        ).strip()
        window = check_window(c.start_sec, c.end_sec, ref.duration_sec, pre=PRE_ROLL_SEC, post=FACE_FOLLOW_UP_SEC)
        return _Question(alert, FACE_RULE_ID, ref, c.start_sec, window)

    @staticmethod
    def _pick_contacts(
        findings: Sequence[Finding],
        contacts: Mapping[int, Sequence[FaceContact]],
        slices: Mapping[int, SliceRef],
    ) -> tuple[List[tuple[int, FaceContact]], int]:
        """Contacts the first pass did not report itself; the longest ones first when there are too many."""
        reported = [f for f in findings if _rule_key(f.rule_id) in ("A1", "A2")]
        picked: List[tuple[int, FaceContact]] = []
        skipped = 0
        seen: List[tuple[float, float, int]] = []
        for seg, items in contacts.items():
            ref = slices.get(seg)
            if ref is None:
                continue
            fresh: List[FaceContact] = []
            for c in items or []:
                if not 0.0 <= c.start_sec <= ref.duration_sec + 1.0:
                    continue
                lo, hi = ref.start_sec + c.start_sec, ref.start_sec + max(c.start_sec, c.end_sec)
                who = _extract_finding_staff_ids(c.person)
                known = [(float(f.global_offset_sec), float(f.global_offset_sec), _extract_finding_staff_ids(f.evidence)) for f in reported]
                if any(
                    a - FACE_DUPLICATE_SEC <= hi and lo <= b + FACE_DUPLICATE_SEC and not (who and tags and not who & tags)
                    for a, b, tags in known
                ) or any(
                    # The overlap zone of two slices lists the same contact twice; labels may differ there.
                    a - 2.0 <= hi and lo <= b + 2.0 and other_seg != seg for a, b, other_seg in seen
                ):
                    continue
                fresh.append(c)
                seen.append((lo, hi, seg))
            limit = max(FACE_CONTACTS_MIN, math.ceil(FACE_CONTACTS_PER_5_MIN * ref.duration_sec / 300.0))
            fresh.sort(key=lambda c: c.start_sec - c.end_sec)
            skipped += len(fresh[limit:])
            picked += [(seg, c) for c in sorted(fresh[:limit], key=lambda c: c.start_sec)]
        return picked, skipped

    async def _ask(
        self, model: str, q: _Question, prompt_cfg: Any
    ) -> tuple[Optional[SecondCheckAnswer], Dict[str, int], str]:
        """`(answer, token counts, error)`; every failure is an error text, never an exception."""
        name, rule_text = _rule_texts(q.rule_id, getattr(prompt_cfg, "rules", None) or [])
        if not rule_text:
            return None, {}, f"rule {q.rule_id} is not in the active SOP"
        if not q.slice_ref.uri:
            return None, {}, "the footage of this clip is not available in Cloud Storage"
        start, end, fps = q.window
        pack = getattr(prompt_cfg, "prompt_pack", None) or bundled_pack()
        prompt = fill(
            pack.text(prompt_store.SECOND_CHECK),
            rule_name=name,
            rule_text=rule_text,
            exemptions=str(getattr(prompt_cfg, "country_override_md", "") or ""),
            alert=q.alert,
            alert_time=seconds_to_mmss(q.local_start),
            alert_offset=int(max(0, round(q.local_start - start))),
        )
        part = types.Part.from_uri(file_uri=q.slice_ref.uri, mime_type="video/mp4")
        part.video_metadata = types.VideoMetadata(start_offset=f"{start}s", end_offset=f"{end}s", fps=fps)
        try:
            async with self._semaphore:
                response = await generate_content_with_retry(
                    model=model,
                    contents=[part, prompt],
                    gen_config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=SecondCheckAnswer,
                        temperature=0.2,
                        max_output_tokens=8192,
                    ),
                    max_attempts=CALL_ATTEMPTS,
                    timeout_ms=CALL_TIMEOUT_MS,  # a timeout is retried too: 3 x 180 s stays inside VIDEO_TIMEOUT_SEC
                )
            usage_meta = getattr(response, "usage_metadata", None)
            usage = {
                "prompt": int(getattr(usage_meta, "prompt_token_count", 0) or 0)
                + int(getattr(usage_meta, "tool_use_prompt_token_count", 0) or 0),
                "thoughts": int(getattr(usage_meta, "thoughts_token_count", 0) or 0),
                "candidates": int(getattr(usage_meta, "candidates_token_count", 0) or 0),
            }
        except Exception as exc:
            logger.warning("Second check (%s, %s) failed: %s", model, q.rule_id, exc)
            return None, {}, f"{exc.__class__.__name__}: {exc}"
        try:
            parsed = getattr(response, "parsed", None)
            answer = parsed if isinstance(parsed, SecondCheckAnswer) else SecondCheckAnswer.model_validate_json(response.text or "")
            return answer, usage, ""
        except Exception as exc:
            logger.warning("Second check (%s, %s): unreadable answer: %s", model, q.rule_id, exc)
            return None, usage, "unreadable answer"


def _one_line(text: str, limit: int = 300) -> str:
    """`|` and line breaks separate fields in Tab1 column H."""
    clean = " ".join((text or "").replace("|", "/").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _apply_answer(f: Finding, answer: Optional[SecondCheckAnswer]) -> Finding:
    if answer is None:
        evidence = f.evidence if NOT_CHECKED_NOTE in f.evidence else f"{f.evidence.rstrip()} {NOT_CHECKED_NOTE}".strip()
        return f.model_copy(update={"second_check_verdict": NOT_CHECKED, "evidence": evidence})
    update: Dict[str, Any] = {"second_check_verdict": answer.verdict, "second_check_reason": _one_line(answer.reason)}
    if answer.verdict != SUPPORTED:
        update.update(
            disposition=Disposition.UNVERIFIED,
            unverified_observed=_one_line(answer.what_is_visible),
            unverified_missing=_one_line(answer.reason),
        )
    return f.model_copy(update=update).sanitise()


def _finding_from_contact(
    c: FaceContact, answer: SecondCheckAnswer, ref: SliceRef, segment_index: int, prompt_cfg: Any
) -> Finding:
    rule = next(r for r in prompt_cfg.rules if _rule_key(r.rule_id) == FACE_RULE_ID)
    confirmed = answer.verdict == SUPPORTED
    end = max(c.start_sec, c.end_sec)
    return (
        Finding(
            rule_id=FACE_RULE_ID,
            disposition=Disposition.CONFIRMED if confirmed else Disposition.UNVERIFIED,
            severity=Severity.NORMAL if str(rule.severity).strip().upper() == "NORMAL" else Severity.RED_LINE,
            confidence=0.9 if confirmed else 0.5,
            timestamp_in_clip=seconds_to_mmss(c.start_sec),
            confirm_timestamp_in_clip=seconds_to_mmss(end) if end - c.start_sec >= 1.0 else "",
            on_screen_clock=osd_clock_plus_seconds(ref.wall_clock_start, c.start_sec) if ref.wall_clock_start else "",
            evidence=_one_line(f"{c.person or 'Staff'}: {answer.what_is_visible} {answer.reason}", 900),
            unverified_observed="" if confirmed else _one_line(answer.what_is_visible),
            unverified_missing="" if confirmed else _one_line(answer.reason),
            second_check_verdict=answer.verdict,
            second_check_reason=_one_line(answer.reason),
        )
        .sanitise()
        .with_segment_context(segment_index, ref.start_sec)
    )
