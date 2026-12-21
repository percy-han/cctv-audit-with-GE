"""Vertex AI & Google Workspace client plumbing (adapted from percy-han/cctv-audit).

Preserves the hard-won production fixes from `percy-han/cctv-audit/cctv_audit/gcp.py`:
1. Uses standard ADC (`google.auth.default`) so access tokens auto-refresh past 1 hour.
2. Strips `quota_project` (`credentials_without_quota_project()`) to prevent false
   `403 serviceusage.services.use` errors when accessing same-project GCS/Sheets.
3. Uses the deployment's own project and model location (`GCP_PROJECT`, `VERTEX_MODEL_LOCATION`;
   no code defaults) and an explicit HTTPX timeout in milliseconds (`config.gemini_timeout_ms`, default 750000 = 12.5 min, Axiom 3).
4. Wraps Gemini API calls in exponential backoff using tenacity.
"""

from __future__ import annotations

import asyncio
import math
import logging
import os
import random
import re
import threading
import time
from typing import Any, Dict, NoReturn, Optional, List, Sequence, Tuple

from pathlib import Path


import google.auth
import google.auth.exceptions
import httpx
import tenacity
from google import genai
from google.genai import types

from .config import config

logger = logging.getLogger("cctv_audit.gcp")

_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
)

_client_lock = asyncio.Lock()
_client: Optional[genai.Client] = None


def normalise_sheet_audit_id(raw_value: Any, expected_audit_id: str = "") -> str:
    """Normalises a report-Sheet `Audit ID` cell (Col A) back to the canonical hex `job_id` string.

    Google Sheets may hand back an all-digit hex id (`"581475"`) as int `581475`, float `581475.0`,
    or (with the default FORMATTED_VALUE render) scientific text; legacy `USER_ENTERED` writes also
    dropped leading zeros (`"005814"` -> `5814`). When `expected_audit_id` is given, any value that is
    the same id (case-insensitively, or numerically equal for all-digit ids) returns `expected_audit_id`.
    """
    if isinstance(raw_value, bool):
        s = str(raw_value)
    elif isinstance(raw_value, int):
        s = str(raw_value)
    elif (
        isinstance(raw_value, float)
        and math.isfinite(raw_value)
        and raw_value.is_integer()
        and abs(raw_value) < 1e18
    ):
        s = str(int(raw_value))
    else:
        s = str(raw_value if raw_value is not None else "").strip()
        if s.startswith("'"):
            s = s[1:].strip()
    exp = str(expected_audit_id or "").strip()
    if exp:
        if s.lower() == exp.lower():
            return exp
        if exp.isascii() and exp.isdigit() and s.isascii() and s.isdigit() and int(s) == int(exp):
            return exp
    return s


def _sheet_cell_to_str(value: Any) -> str:
    """Stringifies an UNFORMATTED_VALUE Sheet cell (`581475.0` -> `"581475"`, `0.95` -> `"0.95"`)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and math.isfinite(value) and value.is_integer() and abs(value) < 1e18:
        return str(int(value))
    return str(value)


# `UNFORMATTED_VALUE` alone would render date/time/duration cells (legacy USER_ENTERED `02:57`, a
# supervisor-typed date) as serial numbers; `FORMATTED_STRING` keeps those as their displayed text while
# plain numbers (e.g. a `0.00E+00`-masked `581475`) still come back unformatted.
_UNFORMATTED_READ_OPTION_SETS: Tuple[Dict[str, str], ...] = (
    {"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "FORMATTED_STRING"},
    {"valueRenderOption": "UNFORMATTED_VALUE"},
    {},
)


def _call_with_unformatted_options(method: Any, **kwargs: Any) -> Any:
    """Calls a Sheets `values()` read with the richest render options a (possibly minimal fake) accepts."""
    for idx, opts in enumerate(_UNFORMATTED_READ_OPTION_SETS):
        try:
            return method(**opts, **kwargs)
        except TypeError:
            if idx == len(_UNFORMATTED_READ_OPTION_SETS) - 1:
                raise
    raise AssertionError("unreachable")


def _values_get_unformatted(values_api: Any, **kwargs: Any) -> Any:
    """`values().get(...)` with UNFORMATTED_VALUE + FORMATTED_STRING date/times, tolerating minimal fakes."""
    return _call_with_unformatted_options(values_api.get, **kwargs)


def _values_batch_get_unformatted(values_api: Any, **kwargs: Any) -> Any:
    """`values().batchGet(...)` with UNFORMATTED_VALUE + FORMATTED_STRING date/times, tolerating minimal fakes."""
    return _call_with_unformatted_options(values_api.batchGet, **kwargs)


def credentials_without_quota_project():
    """Returns ADC with quota_project stripped off to avoid false 403s on GCS/Drive."""
    try:
        creds, _ = google.auth.default(scopes=list(_SCOPES))
    except Exception as exc:
        logger.warning("ADC resolution failed (%s); falling back to client default.", exc)
        return None
    strip = getattr(creds, "with_quota_project", None)
    return strip(None) if callable(strip) else creds


def _create_client_sync() -> genai.Client:
    if not config.gcp_project:
        raise RuntimeError("GCP_PROJECT is not set: the Gemini client needs the stack's project ID.")
    creds = credentials_without_quota_project()
    return genai.Client(
        vertexai=True,
        project=config.gcp_project,
        location=config.vertex_model_location,
        credentials=creds,
        http_options=types.HttpOptions(
            api_version="v1beta1",
            timeout=config.gemini_timeout_ms,
        ),
    )


async def get_genai_client() -> genai.Client:
    """Singleton Vertex AI client (project GCP_PROJECT, location VERTEX_MODEL_LOCATION)."""
    global _client
    if _client is None:
        async with _client_lock:
            if _client is None:
                _client = await asyncio.to_thread(_create_client_sync)
    return _client


# Vertex answers a request whose video Part carries `media_processing=AGENTIC` with
# `400 INVALID_ARGUMENT: Agentic video processing is not enabled for this model` when the model
# has no agentic video serving (live probe on `global`, 2026-10-20: gemini-3.5-flash and
# gemini-3.1-pro-preview; gemini-3.8-flash accepts it). `agentic_auditor.analyze_segment` falls
# back to static sampling on this marker, so it must surface immediately, never be retried.
AGENTIC_NOT_ENABLED_MARKER = "Agentic video processing is not enabled"


def _structured_status(exc: BaseException) -> tuple[Optional[int], str]:
    """(HTTP code, upper-cased status) from a structured API error, else (None, "").

    `google.genai.errors.APIError` (and `google.api_core` errors) carry `code: int` / `status`;
    those are authoritative. `str(exc)` also embeds the free-form `details` (request ids, quota
    values, `.504Z` timestamps, gs:// URIs with a hex job id), so substring matching on it can
    misclassify a 400/429/503 as a 504 -- text is only consulted for unstructured exceptions.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code, str(getattr(exc, "status", "") or "").upper()
    return None, ""


def _exc_texts(exc: BaseException) -> tuple[str, str]:
    return str(exc), str(getattr(exc, "message", "") or "")


_TRANSIENT_CODES = frozenset({429, 500, 502, 503, 504})
_TRANSIENT_STATUSES = frozenset({"RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED", "INTERNAL"})
_TRANSIENT_CODE_RE = re.compile(r"\b(?:429|500|502|503|504)\b")
_TRANSIENT_TEXT_MARKERS = ("RESOURCE_EXHAUSTED", "UNAVAILABLE", "DeadlineExceeded")


def _is_transient_error(exc: BaseException) -> bool:
    if any(AGENTIC_NOT_ENABLED_MARKER in text for text in _exc_texts(exc)):
        # Deterministic per model: every attempt gets the same 400, so backoff only delays the
        # auditor's static-sampling fallback (and a stray "500"/"503" inside the error body or a
        # request id must not turn it into 4 attempts).
        return False
    code, status = _structured_status(exc)
    if code is not None:
        return code in _TRANSIENT_CODES or status in _TRANSIENT_STATUSES
    msg = str(exc)
    return bool(_TRANSIENT_CODE_RE.search(msg)) or any(marker in msg for marker in _TRANSIENT_TEXT_MARKERS)


# Deadline/timeout classification shared with `agentic_auditor.is_deadline_exceeded_error`: Vertex's
# 600s GFE wall surfaces as `504 DEADLINE_EXCEEDED` / `Gateway Timeout`; client-side it is
# `httpx.TimeoutException` (google-genai's httpx transport, fires 15s before our wait_for guard)
# or `asyncio.TimeoutError` / `TimeoutError` (the wait_for guard itself).
DEADLINE_ERROR_MARKERS: tuple[str, ...] = ("DEADLINE_EXCEEDED", "DeadlineExceeded", "Gateway Timeout")
_DEADLINE_CODE_RE = re.compile(r"\b504\b")
_CLIENT_TIMEOUT_TYPES: tuple[type[BaseException], ...] = (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)


def is_deadline_error(exc: BaseException) -> bool:
    """True for a 504 DEADLINE_EXCEEDED / Gateway Timeout or a client-side timeout.

    Structured API errors are judged by `code == 504` / `status == DEADLINE_EXCEEDED` only;
    unstructured ones by text markers and a word-bounded `504` (never a bare substring).
    """
    if isinstance(exc, _CLIENT_TIMEOUT_TYPES):
        return True
    code, status = _structured_status(exc)
    if code is not None:
        return code == 504 or status == "DEADLINE_EXCEEDED"
    return any(
        _DEADLINE_CODE_RE.search(text) or any(marker in text for marker in DEADLINE_ERROR_MARKERS)
        for text in _exc_texts(exc)
    )


def _is_transient_non_deadline_error(exc: BaseException) -> bool:
    """`_is_transient_error` minus deadline/timeout errors: a fast 429/500/502/503 still retries, a
    600s 504 does not (repeating a deterministic temperature=0.0 call just burns another 600s)."""
    return not is_deadline_error(exc) and _is_transient_error(exc)


# Per-call Gemini timeout scales with the slice length: 2.5 s per second of video (the user's rule:
# 5-min clip -> 12.5 min), never below `config.gemini_timeout_ms`. A 10-min clip therefore gets
# 25 min instead of a fixed 12.5 min it might never finish in (code_review_log.md Round 60).
GEMINI_TIMEOUT_SEC_PER_VIDEO_SEC: float = 2.5


def gemini_timeout_ms_for_slice(slice_duration_sec: float) -> int:
    """Timeout (ms) for one Gemini call on a slice of `slice_duration_sec` seconds."""
    scaled_ms = int(math.ceil(max(0.0, float(slice_duration_sec)) * GEMINI_TIMEOUT_SEC_PER_VIDEO_SEC * 1000.0))
    return max(int(config.gemini_timeout_ms), scaled_ms)


async def generate_content_with_retry(
    *,
    model: str,
    contents: list[Any],
    gen_config: types.GenerateContentConfig,
    max_attempts: int = 4,
    base_delay_sec: float = 2.0,
    max_delay_sec: float = 30.0,
    client: Optional[genai.Client] = None,
    timeout_ms: Optional[int] = None,
    retry_on_deadline: bool = True,
) -> Any:
    """Calls `client.aio.models.generate_content` with tenacity exponential backoff.

    `retry_on_deadline=False` keeps retrying fast transient errors (429/500/502/503,
    RESOURCE_EXHAUSTED, UNAVAILABLE) but raises deadline/timeout errors (`is_deadline_error`) after
    the attempt that hit them, so the caller can degrade instead of repeating a 600s call.

    `timeout_ms` (default `config.gemini_timeout_ms`, the client-level timeout) bounds each attempt:
    a different value is sent as a per-request `http_options.timeout`, which the SDK patches over the
    client's options, and the `asyncio.wait_for` guard follows it.
    """
    active_client = client or await get_genai_client()
    effective_timeout_ms = int(timeout_ms) if timeout_ms else int(config.gemini_timeout_ms)
    if effective_timeout_ms != int(config.gemini_timeout_ms):
        base_opts = gen_config.http_options or types.HttpOptions()
        if isinstance(base_opts, dict):
            base_opts = types.HttpOptions.model_validate(base_opts)
        gen_config = gen_config.model_copy(
            update={"http_options": base_opts.model_copy(update={"timeout": effective_timeout_ms})}
        )

    @tenacity.retry(
        stop=tenacity.stop_after_attempt(max_attempts),
        wait=tenacity.wait_random_exponential(multiplier=base_delay_sec, max=max_delay_sec),
        retry=tenacity.retry_if_exception(
            _is_transient_error if retry_on_deadline else _is_transient_non_deadline_error
        ),
        reraise=True,
        before_sleep=tenacity.before_sleep_log(logger, logging.WARNING),
    )
    async def _do_call():
        return await asyncio.wait_for(
            active_client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=gen_config,
            ),
            timeout=(effective_timeout_ms / 1000.0) + 15.0,
        )

    return await _do_call()


# ---------------------------------------------------------------------------------------------
# Google Workspace (Drive / Sheets) identity -- token-free in every mode.
#
# A service account has zero Drive storage, so Drive refuses to let it *own* new files in anybody's
# My Drive (403 storageQuotaExceeded: "Service Accounts do not have storage quota. Leverage shared
# drives, or use OAuth delegation instead."). Empty folders are the only exception. The mode is
# selected purely by environment variables (set by Terraform):
#
#   1. WORKSPACE_IMPERSONATE_USER=<bot@customer-domain>  -> keyless domain-wide delegation (DWD).
#      The runtime SA asks the IAM Credentials API to sign a JWT with `sub=<bot>` on behalf of
#      WORKSPACE_DWD_SERVICE_ACCOUNT and trades it at oauth2.googleapis.com for a 1-hour access
#      token; google-auth re-signs automatically before expiry. No key file, no refresh token, no
#      human login, nothing to rotate. New files are owned by the bot and use the bot's storage.
#      One-time prerequisite: a Workspace super admin authorises the SA's OAuth client ID for
#      `_WORKSPACE_SCOPES` (admin.google.com -> Security -> API controls -> Domain-wide delegation).
#   2. unset -> the runtime SA acts as itself (reads shared folders, edits existing files, creates
#      folders; cannot create Sheets or upload clips inside a personal My Drive).
#
# A user refresh token (`gcloud auth application-default login`) is deliberately NOT supported:
# organisation re-authentication policies invalidate it within about a day, so it cannot run
# unattended. See code_review_log.md Round 38.
# ---------------------------------------------------------------------------------------------

_WORKSPACE_SCOPES = (
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
)
_IAM_SIGNER_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
# Separate optional DWD scope used only by `resolve_chat_user_id` to map a supervisor's email
# to their 21-digit Google user `sub` ID for Google Chat `<users/{id}>` @-mentions. Kept out of
# `_WORKSPACE_SCOPES` so Drive/Sheets access still works even if a Workspace admin has not
# authorised `userinfo.profile` yet.
_CHAT_MENTION_SCOPES = ("https://www.googleapis.com/auth/userinfo.profile",)
_OIDC_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


class WorkspaceConfigError(RuntimeError):
    """Drive/Sheets setup problem that only an operator can fix; retrying will not help.

    Raised before any Gemini spend (preflight and Tier-2 start) so a misconfiguration never burns
    tokens. The message is supervisor-facing Chinese and names exactly what to change.
    """


class WorkspaceAuthError(WorkspaceConfigError):
    """The Drive/Sheets identity cannot obtain a token; the message says exactly what to fix."""


class WorkspaceStorageQuotaError(WorkspaceConfigError):
    """The Drive writer identity has no storage for new files (e.g. a bare SA inside My Drive)."""


class WorkspaceAccessError(WorkspaceConfigError):
    """The identity cannot see / edit the target folder or read the SOP Sheet (sharing problem)."""


def workspace_identity() -> tuple[str, str]:
    """(impersonated_user, dwd_service_account) from env; ("", "") selects service-account mode."""
    return (
        os.environ.get("WORKSPACE_IMPERSONATE_USER", "").strip(),
        os.environ.get("WORKSPACE_DWD_SERVICE_ACCOUNT", "").strip(),
    )


def _build_workspace_credentials(subject: str, dwd_sa: str) -> Any:
    if not subject:
        creds = credentials_without_quota_project()
        if creds is None:
            raise WorkspaceAuthError("Failed to obtain runtime service account credentials (ADC unavailable)")
        return creds
    if not dwd_sa:
        raise WorkspaceAuthError(
            "WORKSPACE_IMPERSONATE_USER is set, but WORKSPACE_DWD_SERVICE_ACCOUNT "
            "(the service account email authorized for domain-wide delegation) is missing"
        )
    from google.auth import impersonated_credentials

    source, _ = google.auth.default(scopes=list(_IAM_SIGNER_SCOPES))
    strip = getattr(source, "with_quota_project", None)
    if callable(strip):
        source = strip(None)
    return impersonated_credentials.Credentials(
        source_credentials=source,
        target_principal=dwd_sa,
        target_scopes=list(_WORKSPACE_SCOPES),
        subject=subject,
    )


def _explain_refresh_error(exc: Exception, subject: str, dwd_sa: str) -> str:
    raw = str(exc)
    if not subject:
        return f"Service account failed to obtain Workspace access token: {raw}"
    if "unauthorized_client" in raw:
        return (
            "Domain-Wide Delegation (DWD) is not yet active: ask a Workspace Super Admin to authorize "
            f"the Client ID of service account {dwd_sa} in admin.google.com -> Security -> API controls -> "
            f"Domain-wide delegation for scopes {','.join(_WORKSPACE_SCOPES)} (raw error: {raw})"
        )
    if "invalid_grant" in raw:
        return (
            f"Impersonated user {subject} cannot be used: the account does not exist, is suspended, "
            f"or does not belong to the Workspace domain authorized for DWD (raw error: {raw})"
        )
    if "SERVICE_DISABLED" in raw or "has not been used in project" in raw:
        return (
            "IAM Service Account Credentials API (iamcredentials.googleapis.com) is not enabled in the project "
            f"for keyless JWT signing: please enable it and retry (raw error: {raw})"
        )
    if "signJwt" in raw or "PERMISSION_DENIED" in raw:
        return (
            f"Runtime service account lacks roles/iam.serviceAccountTokenCreator on {dwd_sa} and cannot sign JWTs "
            f"(raw error: {raw})"
        )
    return f"Failed to obtain Workspace access token as {subject}: {raw}"


_workspace_creds_lock = threading.Lock()
_workspace_creds: Any = None
_workspace_creds_identity: Optional[tuple[str, str]] = None
_workspace_creds_dwd_sa: Optional[str] = None
_workspace_creds_by_identity: dict[tuple[str, str], Any] = {}


def workspace_credentials(impersonate_user: Optional[str] = None) -> Any:
    """Returns the process-wide credentials object used for Drive / Sheets calls.

    Built once per identity and refreshed in place under a lock, so DWD costs one signJwt + token
    exchange per hour instead of per API call. Raises `WorkspaceAuthError` with an operator-
    actionable message when a token cannot be obtained.
    """
    global _workspace_creds, _workspace_creds_identity, _workspace_creds_dwd_sa
    default_subject, dwd_sa = workspace_identity()
    custom_subject = (impersonate_user or "").strip()
    if not custom_subject or custom_subject.lower() == default_subject.lower():
        identity = (default_subject, dwd_sa)
        with _workspace_creds_lock:
            if _workspace_creds is None or _workspace_creds_identity != identity:
                _workspace_creds_by_identity.clear()
                _workspace_creds_dwd_sa = dwd_sa
                _workspace_creds = _build_workspace_credentials(*identity)
                _workspace_creds_identity = identity
            creds = _workspace_creds
            if not creds.valid:
                from google.auth.transport.requests import Request as AuthRequest

                try:
                    creds.refresh(AuthRequest())
                except google.auth.exceptions.RefreshError as exc:
                    raise WorkspaceAuthError(_explain_refresh_error(exc, *identity)) from exc
            return creds

    identity = (custom_subject, dwd_sa)
    with _workspace_creds_lock:
        if _workspace_creds_dwd_sa != dwd_sa:
            _workspace_creds_by_identity.clear()
            _workspace_creds_dwd_sa = dwd_sa
        creds = _workspace_creds_by_identity.get(identity)
        if creds is None:
            creds = _build_workspace_credentials(*identity)
            _workspace_creds_by_identity[identity] = creds
        if not creds.valid:
            from google.auth.transport.requests import Request as AuthRequest

            try:
                creds.refresh(AuthRequest())
            except google.auth.exceptions.RefreshError as exc:
                _workspace_creds_by_identity.pop(identity, None)
                raise WorkspaceAuthError(_explain_refresh_error(exc, *identity)) from exc
        return creds


def workspace_credentials_with_fallback(impersonate_user: Optional[str] = None) -> Any:
    """Obtains DWD credentials for `impersonate_user` when specified, falling back to the default
    bot identity (`workspace_credentials()`) if per-supervisor DWD is not configured or rejected.
    """
    custom_subject = (impersonate_user or "").strip()
    if not custom_subject:
        return workspace_credentials()
    default_subject, dwd_sa = workspace_identity()
    if not dwd_sa or custom_subject.lower() == default_subject.lower():
        return workspace_credentials()
    try:
        return workspace_credentials(custom_subject)
    except Exception as exc:
        logger.warning(
            "DWD impersonation for supervisor %s unavailable (%s); falling back to default workspace identity %s",
            custom_subject,
            exc,
            default_subject or dwd_sa,
        )
        return workspace_credentials()


_chat_user_id_lock = threading.Lock()
_chat_user_id_cache: dict[str, str] = {}


def resolve_chat_user_id(user_email: str) -> str:
    """Resolves a Workspace user email (e.g. `test-1@domain.com`) to its numeric Google user ID (`sub`)
    for Google Chat incoming webhook `<users/{sub}>` @-mentions.

    Uses keyless DWD (`WORKSPACE_DWD_SERVICE_ACCOUNT` signing a JWT with `sub=user_email` and scope
    `https://www.googleapis.com/auth/userinfo.profile`) and queries OIDC userinfo. Best-effort and
    cached per process: returns `""` on any error or when DWD is not configured, so notifications
    always fall back to displaying the plain email without failing the job.
    """
    email = (user_email or "").strip().lower()
    if not email or "@" not in email or email.endswith(".gserviceaccount.com"):
        return ""
    with _chat_user_id_lock:
        cached = _chat_user_id_cache.get(email)
    if cached is not None:
        return cached

    _, dwd_sa = workspace_identity()
    if not dwd_sa:
        return ""
    try:
        import json
        import urllib.request
        from google.auth import impersonated_credentials
        from google.auth.transport.requests import Request as AuthRequest

        source, _ = google.auth.default(scopes=list(_IAM_SIGNER_SCOPES))
        strip = getattr(source, "with_quota_project", None)
        if callable(strip):
            source = strip(None)
        creds = impersonated_credentials.Credentials(
            source_credentials=source,
            target_principal=dwd_sa,
            target_scopes=list(_CHAT_MENTION_SCOPES),
            subject=email,
        )
        creds.refresh(AuthRequest())
        req = urllib.request.Request(
            _OIDC_USERINFO_URL,
            headers={"Authorization": f"Bearer {creds.token}"},
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        sub = str(data.get("sub") or "").strip()
        if sub.isdigit():
            with _chat_user_id_lock:
                _chat_user_id_cache[email] = sub
            return sub
    except Exception as exc:
        logger.warning("Could not resolve Google Chat user ID for %s: %s", email, exc)
    return ""


def workspace_principal() -> str:
    """The account every audit folder (Editor) and the SOP Sheet (Viewer) must be shared with."""
    subject, dwd_sa = workspace_identity()
    if subject:
        return subject
    if dwd_sa:
        return dwd_sa
    email = str(getattr(_workspace_creds, "service_account_email", "") or "")
    return email if "@" in email else "runtime service account"


def _http_status(exc: BaseException) -> Optional[int]:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _http_error_text(exc: BaseException) -> str:
    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", "ignore")
    return f"{exc} {content}"


def _is_storage_quota_error(exc: BaseException) -> bool:
    """True for Drive's 403 storageQuotaExceeded (bare SA in My Drive, or a full bot account)."""
    text = _http_error_text(exc)
    return _http_status(exc) == 403 and (
        "storageQuotaExceeded" in text or "do not have storage quota" in text
    )


def _storage_quota_message() -> str:
    subject, _ = workspace_identity()
    if subject:
        return f"Drive write rejected: Google Drive storage for impersonated account {subject} is full or Drive is not enabled; please free up space or upgrade storage and retry"
    return (
        "Drive write rejected: service accounts do not have Google Drive storage quota and cannot create new Sheets "
        "or upload clips inside a personal My Drive. Please ask an administrator to configure Domain-Wide Delegation (Terraform variable workspace_impersonate_user) and retry"
    )


def _classify_write_error(exc: BaseException, folder_id: str) -> BaseException:
    """Maps a Drive failure on `folder_id` to an operator-actionable WorkspaceConfigError.

    Returns `exc` unchanged when it is not a configuration problem (transient / unknown).
    """
    if isinstance(exc, WorkspaceConfigError):
        return exc
    if _is_storage_quota_error(exc):
        return WorkspaceStorageQuotaError(_storage_quota_message())
    status = _http_status(exc)
    who = workspace_principal()
    if status == 404:
        return WorkspaceAccessError(
            f"Folder `{folder_id}` not found, or `{who}` does not have access: "
            f"please check that the folder link is complete with no extra characters, "
            f"and share the folder in Google Drive with `{who}` as 'Editor'"
        )
    if status == 403 and "insufficient" in _http_error_text(exc).lower():
        return WorkspaceAccessError(
            f"`{who}` only has Viewer access to folder `{folder_id}` and cannot write reports or evidence clips: "
            "please change its sharing permission to 'Editor'"
        )
    return exc


def _reraise_as_config_error(exc: BaseException, folder_id: str) -> NoReturn:
    """Call from an `except` block: re-raises `exc`, upgraded to a WorkspaceConfigError if it is one."""
    mapped = _classify_write_error(exc, folder_id)
    if mapped is exc:
        raise exc
    raise mapped from exc


# Evidence clip upload budget (design §2.3, F-18 / R13-M-01): <= 3 attempts inside a 165s monotonic
# deadline, each attempt's socket timeout = min(65, remaining - 3, max(35, 20 + 2 s/MB)); no new attempt
# with < 15s left. 165s < the callers' 180s `asyncio.wait_for`, so no worker thread outlives its caller.
EVIDENCE_UPLOAD_DEADLINE_SEC = 165.0
EVIDENCE_UPLOAD_MAX_ATTEMPTS = 3
EVIDENCE_UPLOAD_BACKOFF_SEC: tuple[float, ...] = (1.0, 2.0)
EVIDENCE_UPLOAD_MIN_REMAINING_SEC = 15.0
EVIDENCE_UPLOAD_OUTER_TIMEOUT_SEC = 180.0
# Clock behind the upload deadline (a module attribute so tests can drive it without touching the
# event loop's own `time.monotonic`).
_upload_clock = time.monotonic


def evidence_upload_monotonic() -> float:
    return _upload_clock()


def evidence_upload_attempt_timeout(remaining_sec: float, size_bytes: int) -> float:
    """Socket timeout for one evidence upload attempt with `remaining_sec` of the 165s budget left."""
    size_mb = max(0.0, float(size_bytes)) / (1024.0 * 1024.0)
    return max(2.0, min(65.0, remaining_sec - 3.0, max(35.0, 20.0 + size_mb * 2.0)))


def _is_permanent_upload_error(exc: BaseException) -> bool:
    """4xx that no retry can fix (bad request / auth / non-rate-limit 403 / 404); 408 and 429 stay transient."""
    status = _http_status(exc)
    if status is None or status >= 500 or status in (408, 429):
        return False
    if status == 403:
        text = _http_error_text(exc).lower()
        return not ("ratelimitexceeded" in text or "userratelimitexceeded" in text)
    return 400 <= status < 500


_FOLDER_MIME = "application/vnd.google-apps.folder"
_SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet"
_WRITE_PROBE_NAME = ".cctv_audit_write_probe"

REPORT_SHEET_TITLE = "📊 AI_Audit_Report_and_Token_Ledger"
LEGACY_REPORT_SHEET_TITLES = ("📊 AI_Audit_Report_and_Token_Ledger", "📊 AI稽核报告与Token账单")
EVIDENCE_SUBFOLDER_NAME = "📁 Evidence_Clips"
LEGACY_EVIDENCE_SUBFOLDER_NAMES = ("📁 Evidence_Clips", "Evidence_Clips", "📁 违规证据切片_Evidence", "📁 违规证据切片")
TAB1_TITLE = "Tab1_Violation_Review"
LEGACY_TAB1_TITLES = ("Tab1_Violation_Review", "违规事件 3 秒复核台")
TAB2_TITLE = "Tab2_Token_Ledger"
LEGACY_TAB2_TITLES = ("Tab2_Token_Ledger", "本次视频 Token 消耗与耗时账单")
# Must match the data column order written by gcs_gateway.build_tab1_values / ViolationSheetRow
# (A..K). Readers address columns by position (J = review status, K = review note), never by label.
TAB1_HEADERS = [
    "Audit ID",
    "Video Filename",
    "Violation Timestamp (MM:SS)",
    "SOP Rule ID",
    "AI Disposition",
    "Severity",
    "AI Confidence",
    "Violation Description & Timestamped Trajectory",
    "Evidence Clip Link (Click to Play)",
    "Supervisor Review Status (Dropdown)",
    "Supervisor Review Note",
]
TAB2_HEADERS = [
    "Store/Folder Name",
    "Video Filename",
    "Video Duration (sec)",
    "Media Processing Mode",
    "Input Tokens",
    "Thinking Tokens",
    "Output Tokens",
    "Total Tokens",
    "Estimated Cost (USD)",
    "Inference Time (sec)",
    "Violations Found",
    "Audit Completion Time (UTC)",
    "Audited Prompt Version",
    "Audited Model Version",
]
REVIEW_STATUS_OPTIONS = ["PENDING", "✅ CONFIRMED", "❌ FALSE_POSITIVE", "⚠️ FOLLOWUP"]


from .video_ingestor import VideoMetadataItem


# M4 (design §4.2): Drive folder metadata for country-profile ancestry walks, shared by every store of a
# batch / GE session (600s TTL). Key: (impersonated identity, folder_id). Value: (monotonic_ts,
# {"name", "parents"} or None for a deterministic 404 / non-rate-limit 403 boundary).
_FOLDER_ANCESTRY_CACHE: Dict[Tuple[str, str], Tuple[float, Optional[Dict[str, Any]]]] = {}
_FOLDER_ANCESTRY_CACHE_TTL_SEC = 600.0
_ANCESTRY_RATE_LIMIT_MARKERS = (
    "ratelimitexceeded",
    "userratelimitexceeded",
    "rate_limit_exceeded",
    "quota exceeded",
    "quotaexceeded",
)


def _is_deterministic_folder_boundary(exc: BaseException) -> bool:
    """True for HTTP 404 or a non-rate-limit 403 (unshared parent); transient faults return False."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    if status == 404:
        return True
    if status == 403:
        blob = str(exc)
        content = getattr(exc, "content", b"")
        if isinstance(content, (bytes, bytearray)):
            blob += content.decode("utf-8", "replace")
        elif content:
            blob += str(content)
        return not any(m in blob.lower() for m in _ANCESTRY_RATE_LIMIT_MARKERS)
    return False


class GoogleWorkspaceGateway:
    """All Drive / Sheets I/O. Credentials resolve lazily per call, never at import time."""

    def __init__(self, impersonate_user: Optional[str] = None) -> None:
        self._impersonate_user = (impersonate_user or "").strip() or None

    def _drive_service(self, timeout_sec: Optional[float] = None):
        from googleapiclient.discovery import build

        creds = (
            workspace_credentials_with_fallback(self._impersonate_user)
            if self._impersonate_user
            else workspace_credentials()
        )
        if timeout_sec is None:
            return build("drive", "v3", credentials=creds, cache_discovery=False)
        import google_auth_httplib2
        import httplib2

        authed_http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=max(2.0, float(timeout_sec)))
        )
        # `build(..., http=...)` must not also receive `credentials=`.
        return build("drive", "v3", http=authed_http, cache_discovery=False)

    def _open_drive_service(self, timeout_sec: Optional[float] = None):
        """`_drive_service(timeout_sec=...)`, tolerating zero-argument replacements (test doubles)."""
        fn = self._drive_service
        try:
            return fn(timeout_sec=timeout_sec)
        except TypeError:
            return fn()

    def _sheets_service(self):
        from googleapiclient.discovery import build

        creds = (
            workspace_credentials_with_fallback(self._impersonate_user)
            if self._impersonate_user
            else workspace_credentials()
        )
        return build("sheets", "v4", credentials=creds, cache_discovery=False)

    @staticmethod
    def _check_folder_meta(drive: Any, folder_id: str) -> str:
        """Folder exists, is a folder, is editable by the identity, and the identity can own files."""
        who = workspace_principal()
        try:
            meta = (
                drive.files()
                .get(
                    fileId=folder_id,
                    fields="id, name, mimeType, driveId, capabilities(canAddChildren)",
                    supportsAllDrives=True,
                )
                .execute(num_retries=3)
            )
        except Exception as exc:
            _reraise_as_config_error(exc, folder_id)
        name = str(meta.get("name") or folder_id)
        if meta.get("mimeType") != _FOLDER_MIME:
            raise WorkspaceAccessError(
                f"The link points to a file '{name}', not a folder: please send the Google Drive folder link containing the CCTV videos"
            )
        if not (meta.get("capabilities") or {}).get("canAddChildren"):
            raise WorkspaceAccessError(
                f"`{who}` only has Viewer access to folder '{name}' and cannot write reports or evidence clips: "
                "please change its sharing permission to 'Editor'"
            )
        if not workspace_identity()[0] and not meta.get("driveId"):
            # A bare SA can never own a non-folder file in My Drive; say so before trying.
            raise WorkspaceStorageQuotaError(_storage_quota_message())
        return name

    async def probe_write_access(self, folder_id: str) -> str:
        """Proves the Workspace identity can create and own a file in `folder_id`; returns its name.

        Runs before any Gemini spend (preflight and Tier-2 start). Creates a 2-byte probe file and
        deletes it again, which is the only reliable way to detect a missing DWD authorisation, a
        bot without Drive storage, or viewer-only sharing. Raises a WorkspaceConfigError subclass.
        """

        def _probe() -> str:
            from googleapiclient.http import MediaInMemoryUpload

            drive = self._drive_service()
            name = self._check_folder_meta(drive, folder_id)
            try:
                created = (
                    drive.files()
                    .create(
                        body={"name": _WRITE_PROBE_NAME, "parents": [folder_id]},
                        media_body=MediaInMemoryUpload(b"ok", mimetype="text/plain"),
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute(num_retries=3)
                )
            except Exception as exc:
                _reraise_as_config_error(exc, folder_id)
            probe_id = created["id"]
            try:
                drive.files().delete(fileId=probe_id, supportsAllDrives=True).execute(num_retries=3)
            except Exception as exc:
                # Shared-Drive content managers may trash but not delete; never fail the job on cleanup.
                try:
                    drive.files().update(
                        fileId=probe_id, body={"trashed": True}, supportsAllDrives=True
                    ).execute(num_retries=3)
                except Exception:
                    logger.warning("Write probe %s left in folder %s: %s", probe_id, folder_id, exc)
            return name

        return await asyncio.to_thread(_probe)

    async def resolve_folder_ancestry(
        self, folder_id: str, max_depth: int = 8
    ) -> Tuple[List[str], bool]:
        """`(names, boundary_reached)`: folder names from `folder_id` (leaf first) up to the root.

        Walks `parents[0]` at most `max_depth` levels through the shared 600s `_FOLDER_ANCESTRY_CACHE`
        (sibling stores fetch a common ancestor once). An unshared / 403 / 404 parent stops the walk
        cleanly with `boundary_reached=True`; it never raises.
        """

        def _walk() -> Tuple[List[str], bool]:
            names: List[str] = []
            drive: Any = None
            curr: Optional[str] = (folder_id or "").strip() or None
            visited: set[str] = set()
            identity = self._impersonate_user or ""
            for _ in range(max(1, int(max_depth))):
                if not curr or curr in visited:
                    return names, False
                visited.add(curr)
                now = time.monotonic()
                cache_key = (identity, curr)
                hit = _FOLDER_ANCESTRY_CACHE.get(cache_key)
                if hit is not None and now - hit[0] < _FOLDER_ANCESTRY_CACHE_TTL_SEC:
                    meta = hit[1]
                else:
                    try:
                        if drive is None:
                            drive = self._open_drive_service(10.0)
                        raw = (
                            drive.files()
                            .get(fileId=curr, fields="id, name, parents", supportsAllDrives=True)
                            .execute(num_retries=2)
                        )
                        meta = {
                            "name": str(raw.get("name") or "").strip(),
                            "parents": list(raw.get("parents") or []),
                        }
                    except Exception as exc:
                        if _is_deterministic_folder_boundary(exc):
                            # Unshared (non-rate-limit 403) / deleted (404) parent: a stable boundary.
                            logger.info("Folder ancestry walk stopped at %s (boundary): %s", curr, exc)
                            _FOLDER_ANCESTRY_CACHE[cache_key] = (now, None)
                        else:
                            # Transient (429 / 5xx / rate-limit 403 / timeout): never poison sibling stores.
                            logger.warning("Folder ancestry walk interrupted at %s (transient, not cached): %s", curr, exc)
                        return names, True
                    _FOLDER_ANCESTRY_CACHE[cache_key] = (now, meta)
                if meta is None:
                    return names, True
                if meta.get("name"):
                    names.append(str(meta["name"]))
                parents = meta.get("parents") or []
                curr = str(parents[0]).strip() if parents else None
            return names, False

        try:
            return await asyncio.to_thread(_walk)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Folder ancestry resolution failed for %s: %s", folder_id, exc)
            return [], True

    async def check_sheet_readable(self, sheet_id: str) -> str:
        """The SOP master Sheet is visible to the Workspace identity and is a native Google Sheet.

        Without this check an unshared SOP Sheet or a raw uploaded `.xlsx` file silently degrades
        every audit to the bundled baseline prompt (`PromptManager.load_active_config` falls back
        on any read error, and Sheets API v4 rejects `.xlsx` files with HTTP 400).
        """

        def _check() -> str:
            drive = self._drive_service()
            try:
                meta = (
                    drive.files()
                    .get(fileId=sheet_id, fields="id, name, mimeType", supportsAllDrives=True)
                    .execute(num_retries=3)
                )
            except Exception as exc:
                if _http_status(exc) == 404:
                    who = workspace_principal()
                    raise WorkspaceAccessError(
                        f"Cannot read Master SOP Sheet `{sheet_id}`: please share it with `{who}` as 'Viewer' (or higher)"
                    ) from exc
                raise
            name = str(meta.get("name") or sheet_id)
            mime = meta.get("mimeType")
            if mime and mime != _SPREADSHEET_MIME:
                raise WorkspaceAccessError(
                    f"Master SOP Sheet '{name}' (`{sheet_id}`) is not a native Google Sheet (current format: `{mime}`, "
                    "e.g. a directly uploaded `.xlsx` file shows an `.XLSX` badge in the top-left corner) and cannot be read directly by the Google Sheets API: "
                    "please open it in your browser, click 'File -> Save as Google Sheets', "
                    "then set `master_prompt_sheet_id` to the new Google Sheet ID and share it with the runtime identity"
                )
            return name

        return await asyncio.to_thread(_check)

    @staticmethod
    def _ffprobe_drive_stream(file_id: str) -> tuple[int, int, float]:
        """Fallback when Drive's async media indexer has not populated `videoMediaMetadata` yet."""
        import json
        import shutil
        import subprocess

        ffprobe = shutil.which("ffprobe")
        if not ffprobe or not file_id:
            return 0, 0, 0.0
        try:
            token = workspace_credentials().token
            if not token:
                return 0, 0, 0.0
            url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-headers",
                    f"Authorization: Bearer {token}\r\n",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if proc.returncode != 0:
                return 0, 0, 0.0
            info = json.loads(proc.stdout or "{}")
            vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
            if not vstreams:
                return 0, 0, 0.0
            vs = vstreams[0]
            w = int(vs.get("width") or 0)
            h = int(vs.get("height") or 0)
            dur = float(info.get("format", {}).get("duration") or vs.get("duration") or 0.0)
            return w, h, dur
        except Exception as exc:
            logger.debug("ffprobe fallback on Drive file %s failed: %s", file_id, exc)
            return 0, 0, 0.0

    async def list_folder_videos(self, folder_id: str) -> List[VideoMetadataItem]:
        loop = asyncio.get_running_loop()

        def _fetch():
            drive = self._drive_service()
            q = (
                f"'{folder_id}' in parents and trashed=false and "
                f"(mimeType contains 'video/mp4' or mimeType contains 'video/quicktime' or mimeType contains 'video/')"
            )
            res = (
                drive.files()
                .list(
                    q=q,
                    fields="files(id, name, videoMediaMetadata)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(num_retries=3)
            )
            raw_files = [
                f
                for f in res.get("files", [])
                if str(f.get("name") or "").strip() not in LEGACY_EVIDENCE_SUBFOLDER_NAMES
                and "Evidence_Clips" not in str(f.get("name") or "")
                and "违规证据切片" not in str(f.get("name") or "")
            ]
            missing_ids: List[str] = []
            for f in raw_files:
                meta = f.get("videoMediaMetadata", {})
                w = int(meta.get("width", 0) or 0)
                h = int(meta.get("height", 0) or 0)
                dur = float(meta.get("durationMillis", 0) or 0) / 1000.0
                if w <= 0 or h <= 0 or dur <= 0.0:
                    missing_ids.append(f["id"])

            probed_by_id: Dict[str, tuple[int, int, float]] = {}
            if len(missing_ids) == 1:
                probed_by_id[missing_ids[0]] = self._ffprobe_drive_stream(missing_ids[0])
            elif len(missing_ids) > 1:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(4, len(missing_ids))) as pool:
                    for fid, result in zip(
                        missing_ids, pool.map(self._ffprobe_drive_stream, missing_ids)
                    ):
                        probed_by_id[fid] = result

            items = []
            for f in raw_files:
                meta = f.get("videoMediaMetadata", {})
                w = int(meta.get("width", 0) or 0)
                h = int(meta.get("height", 0) or 0)
                dur = float(meta.get("durationMillis", 0) or 0) / 1000.0
                if f["id"] in probed_by_id:
                    pw, ph, pdur = probed_by_id[f["id"]]
                    w = w or pw
                    h = h or ph
                    dur = dur if dur > 0.0 else pdur
                items.append(
                    VideoMetadataItem(
                        file_id=f["id"],
                        filename=f["name"],
                        duration_sec=dur,
                        width=w,
                        height=h,
                    )
                )
            from cctv_audit.video_ingestor import natural_video_sort_key

            items.sort(key=lambda v: natural_video_sort_key(v.filename))
            return items

        return await loop.run_in_executor(None, _fetch)

    async def list_videos_in_folder(self, folder_id: str) -> List[VideoMetadataItem]:
        """Alias for `list_folder_videos`."""
        return await self.list_folder_videos(folder_id)

    async def download_video_to_path(self, file_id: str, dest_path: Path) -> Path:
        import httpx

        # Refreshed under the credential lock; raises WorkspaceAuthError with a fix-it message.
        creds = await asyncio.to_thread(workspace_credentials)
        token = creds.token

        url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
        headers = {"Authorization": f"Bearer {token}"}

        # Download securely to a .tmp file first so aborted tasks don't leave partial fragments
        tmp_path = dest_path.with_name(dest_path.name + ".tmp")

        async with httpx.AsyncClient(timeout=600.0) as client:
            async with client.stream("GET", url, headers=headers) as response:
                response.raise_for_status()
                with open(tmp_path, "wb") as f:
                    async for chunk in response.aiter_bytes(chunk_size=8192 * 1024):
                        f.write(chunk)

        # Atomically commit the file once fully downloaded
        tmp_path.rename(dest_path)
        return dest_path

    async def ensure_subfolder(self, parent_folder_id: str, name: str) -> str:
        loop = asyncio.get_running_loop()

        def _ensure() -> str:
            drive = self._drive_service()
            q = (
                f"'{parent_folder_id}' in parents and "
                f"(name='{name}' or name contains 'Evidence_Clips' or name contains '违规证据切片') and "
                f"mimeType='application/vnd.google-apps.folder' and trashed=false"
            )
            res = (
                drive.files()
                .list(
                    q=q,
                    fields="files(id, name)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(num_retries=3)
            )
            files = res.get("files", [])
            if files:
                return files[0]["id"]
            metadata = {
                "name": name,
                "parents": [parent_folder_id],
                "mimeType": _FOLDER_MIME,
            }
            try:
                return (
                    drive.files()
                    .create(
                        body=metadata,
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute(num_retries=3)["id"]
                )
            except Exception as exc:
                _reraise_as_config_error(exc, parent_folder_id)

        return await loop.run_in_executor(None, _ensure)

    async def upload_evidence_mp4(self, subfolder_id: str, local_path: Path) -> str:
        """Uploads one evidence clip with up to 3 attempts inside a 165s monotonic budget (design §2.3).

        Each attempt is one `files().list` duplicate check + one `files().create`, both with
        `num_retries=0` on an HTTP client whose socket timeout is the attempt's share of the budget.
        Workspace configuration errors (storage quota, access) raise immediately; permanent 4xx stop the
        retries; an empty result or transient error is retried after `1s / 2s × U(0.8, 1.2)`. Returns ""
        when the budget is spent, so callers' 180s `asyncio.wait_for` never orphans a running upload.
        """
        loop = asyncio.get_running_loop()
        try:
            size_bytes = local_path.stat().st_size
        except OSError:
            size_bytes = 0

        def _attempt(attempt_timeout: float) -> str:
            from googleapiclient.http import MediaFileUpload

            # M2-M-03: the dedup `files().list` gets a short bounded socket timeout, and `files().create`
            # only gets what is left of the shared deadline afterwards, so one attempt never overruns 165s.
            list_drive = self._open_drive_service(min(10.0, attempt_timeout))
            # Avoid duplicate uploads if an earlier attempt already created the same clip file.
            q = (
                f"'{subfolder_id}' in parents and name='{local_path.name}' "
                f"and trashed=false"
            )
            existing = (
                list_drive.files()
                .list(
                    q=q,
                    fields="files(id)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(num_retries=0)
                .get("files", [])
            )
            if existing:
                return f"https://drive.google.com/file/d/{existing[0]['id']}/view"

            rem_for_create = deadline - evidence_upload_monotonic()
            if rem_for_create < 5.0:
                logger.warning(
                    "Skipping Drive create for evidence clip %s: only %.1fs of the upload budget left",
                    local_path.name, rem_for_create,
                )
                return ""
            create_timeout = max(2.0, min(attempt_timeout, rem_for_create - 2.0))
            drive = self._open_drive_service(create_timeout)
            metadata = {"name": local_path.name, "parents": [subfolder_id]}
            media = MediaFileUpload(str(local_path), mimetype="video/mp4", resumable=True)
            f = (
                drive.files()
                .create(
                    body=metadata,
                    media_body=media,
                    fields="id, webViewLink",
                    supportsAllDrives=True,
                )
                .execute(num_retries=0)
            )
            fid = (f or {}).get("id")
            if fid:
                return f"https://drive.google.com/file/d/{fid}/view"
            return (f or {}).get("webViewLink", "") or ""

        deadline = evidence_upload_monotonic() + EVIDENCE_UPLOAD_DEADLINE_SEC
        for attempt in range(EVIDENCE_UPLOAD_MAX_ATTEMPTS):
            remaining = deadline - evidence_upload_monotonic()
            if remaining < EVIDENCE_UPLOAD_MIN_REMAINING_SEC:
                break
            attempt_timeout = evidence_upload_attempt_timeout(remaining, size_bytes)
            try:
                url = await loop.run_in_executor(None, _attempt, attempt_timeout)
                if url:
                    return url
                logger.warning(
                    "Drive returned no file id for evidence clip %s (attempt %d/%d)",
                    local_path.name, attempt + 1, EVIDENCE_UPLOAD_MAX_ATTEMPTS,
                )
            except Exception as e:
                mapped = _classify_write_error(e, subfolder_id)
                if isinstance(mapped, WorkspaceConfigError):
                    if mapped is e:
                        raise
                    raise mapped from e
                if _is_permanent_upload_error(e):
                    logger.warning(
                        "Permanent error uploading evidence clip %s to Drive (no retry): %s", local_path.name, e
                    )
                    return ""
                logger.warning(
                    "Failed to upload evidence clip %s to Drive (attempt %d/%d): %s",
                    local_path.name, attempt + 1, EVIDENCE_UPLOAD_MAX_ATTEMPTS, e,
                )
            if attempt + 1 >= EVIDENCE_UPLOAD_MAX_ATTEMPTS:
                break
            backoff = EVIDENCE_UPLOAD_BACKOFF_SEC[min(attempt, len(EVIDENCE_UPLOAD_BACKOFF_SEC) - 1)]
            sleep_s = backoff * random.uniform(0.8, 1.2)
            if deadline - evidence_upload_monotonic() - sleep_s < EVIDENCE_UPLOAD_MIN_REMAINING_SEC:
                break
            await asyncio.sleep(sleep_s)
        return ""

    async def create_dual_tab_report_sheet(
        self,
        parent_folder_id: str,
        title: str,
        tab1_rows: List,
        tab2_rows: List,
        *,
        reuse_suffix: str = "",
        audited_rule_ids: Optional[Sequence[str]] = None,
    ) -> tuple[str, str]:
        """Creates the dual-tab report Sheet in `parent_folder_id` (owned by the Workspace identity).

        `reuse_suffix` (e.g. `_<audit_id>`) makes a watchdog-resumed job re-publish into the Sheet it
        already created instead of leaving a duplicate. Only this job's own Sheet is ever reused --
        never an unrelated spreadsheet that happens to sit in the folder.
        When `audited_rule_ids` is non-empty (spot-check / new SOP testing via `Tab4_专项测试表`),
        enforces Rule-Scoped Smart Append so existing Tab 1 rows for OTHER SOP rules on the same video
        (and Tab 2 rows from full audits) are preserved.
        """
        loop = asyncio.get_running_loop()
        scoped_rules = {
            str(r).strip().upper()
            for r in (audited_rule_ids or [])
            if str(r).strip()
        }
        current_prompt_versions = {
            str(getattr(r, "prompt_version_used", "")).strip()
            for r in tab2_rows
            if str(getattr(r, "prompt_version_used", "")).strip()
        }

        def _create_or_update() -> tuple[str, str]:
            drive = self._drive_service()
            sheets = self._sheets_service()
            sid = ""
            surl = ""
            tab1_title = TAB1_TITLE
            tab2_title = TAB2_TITLE
            created_new_sheet = False

            # 1. Resume / fixed-title idempotency: reuse the folder's report Sheet whose name
            #    equals `title` (or a legacy report title) or ends with `reuse_suffix`.
            #    Unrelated spreadsheets in the folder (e.g. "Store Roster") never match.
            accepted_titles = {title, *LEGACY_REPORT_SHEET_TITLES}
            page_token = None
            while not sid:
                page = (
                    drive.files()
                    .list(
                        q=(
                            f"'{parent_folder_id}' in parents and "
                            f"mimeType='{_SPREADSHEET_MIME}' and trashed=false"
                        ),
                        fields="nextPageToken, files(id, name, webViewLink)",
                        pageSize=1000,
                        pageToken=page_token,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute(num_retries=3)
                )
                files = page.get("files", [])
                # Prefer exact `title` (`REPORT_SHEET_TITLE`) match first, then legacy titles or `reuse_suffix`
                for candidate_check in (
                    lambda fn: fn == title or (reuse_suffix and fn.endswith(reuse_suffix)),
                    lambda fn: fn in accepted_titles,
                ):
                    for f in files:
                        fname = str(f.get("name", ""))
                        if candidate_check(fname):
                            sid = f["id"]
                            surl = (
                                f.get("webViewLink")
                                or f"https://docs.google.com/spreadsheets/d/{sid}/edit"
                            )
                            break
                    if sid:
                        break
                page_token = page.get("nextPageToken")
                if not page_token:
                    break

            # 2. Otherwise create a brand-new Sheet. A failure here is a setup problem (no DWD, bot
            #    storage full, folder not editable) and must surface, not be papered over.
            if not sid:
                metadata = {
                    "name": title,
                    "mimeType": _SPREADSHEET_MIME,
                    "parents": [parent_folder_id],
                }
                try:
                    res = (
                        drive.files()
                        .create(
                            body=metadata,
                            fields="id, webViewLink",
                            supportsAllDrives=True,
                        )
                        .execute(num_retries=3)
                    )
                except Exception as exc:
                    _reraise_as_config_error(exc, parent_folder_id)
                sid = res["id"]
                surl = res.get("webViewLink") or f"https://docs.google.com/spreadsheets/d/{sid}/edit"
                created_new_sheet = True

            # 3. Ensure both target tabs exist on spreadsheet `sid` (honoring legacy tab titles if already present)
            meta = sheets.spreadsheets().get(spreadsheetId=sid).execute(num_retries=3)
            existing_sheets = meta.get("sheets", [])
            existing_titles = {
                s.get("properties", {}).get("title", "") for s in existing_sheets
            }
            if not created_new_sheet:
                for leg_t1 in LEGACY_TAB1_TITLES:
                    if leg_t1 in existing_titles:
                        tab1_title = leg_t1
                        break
                for leg_t2 in LEGACY_TAB2_TITLES:
                    if leg_t2 in existing_titles:
                        tab2_title = leg_t2
                        break
            requests_body = []

            if created_new_sheet and existing_sheets:
                first_sheet_id = (
                    existing_sheets[0].get("properties", {}).get("sheetId", 0)
                )
                requests_body.append(
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": first_sheet_id,
                                "title": tab1_title,
                            },
                            "fields": "title",
                        }
                    }
                )
                requests_body.append(
                    {"addSheet": {"properties": {"title": tab2_title}}}
                )
            else:
                for target_tab in (tab1_title, tab2_title):
                    if target_tab not in existing_titles:
                        requests_body.append(
                            {"addSheet": {"properties": {"title": target_tab}}}
                        )

            # Column A (`Audit ID`) must stay plain text on both tabs: a reused Sheet may still carry a
            # `0.00E+00` scientific mask from an earlier USER_ENTERED write of a hex id like `31e231`.
            title_to_sheet_id: Dict[str, Any] = {}
            for s_meta in existing_sheets:
                props = s_meta.get("properties", {}) or {}
                if props.get("title") and props.get("sheetId") is not None:
                    title_to_sheet_id[str(props["title"])] = props["sheetId"]
            if created_new_sheet and existing_sheets:
                title_to_sheet_id[tab1_title] = (
                    existing_sheets[0].get("properties", {}).get("sheetId", 0)
                )

            def _text_col_a_request(sheet_id: Any) -> Dict[str, Any]:
                return {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startColumnIndex": 0,
                            "endColumnIndex": 1,
                        },
                        "cell": {"userEnteredFormat": {"numberFormat": {"type": "TEXT"}}},
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }

            add_reply = None
            if requests_body:
                add_reply = sheets.spreadsheets().batchUpdate(
                    spreadsheetId=sid, body={"requests": requests_body}
                ).execute(num_retries=3)
            for reply in ((add_reply or {}).get("replies") or []) if isinstance(add_reply, dict) else []:
                props = ((reply or {}).get("addSheet") or {}).get("properties") or {}
                if props.get("title") and props.get("sheetId") is not None:
                    title_to_sheet_id[str(props["title"])] = props["sheetId"]
            format_requests = [
                _text_col_a_request(title_to_sheet_id[t])
                for t in dict.fromkeys((tab1_title, tab2_title))
                if t in title_to_sheet_id
            ]
            if format_requests:
                try:
                    sheets.spreadsheets().batchUpdate(
                        spreadsheetId=sid, body={"requests": format_requests}
                    ).execute(num_retries=3)
                except Exception as exc:  # noqa: BLE001 - RAW writes still keep ids as text
                    logger.warning(
                        "Non-fatal warning resetting Audit ID column format on %s: %s", sid, exc
                    )

            audited_video_filenames = {
                str(getattr(r, "video_filename", "")).strip()
                for r in (*tab1_rows, *tab2_rows)
                if str(getattr(r, "video_filename", "")).strip()
            }
            kept_tab1_rows: List[List[Any]] = []
            kept_tab2_rows: List[List[Any]] = []
            if not created_new_sheet and audited_video_filenames:
                try:
                    read_t1 = next((t for t in LEGACY_TAB1_TITLES if t in existing_titles), tab1_title)
                    if read_t1 in existing_titles:
                        res1 = _values_get_unformatted(
                            sheets.spreadsheets().values(),
                            spreadsheetId=sid,
                            range=f"'{read_t1}'!A2:K",
                        ).execute(num_retries=3)
                        for raw_row in res1.get("values", []) or []:
                            row_video = _sheet_cell_to_str(raw_row[1]).strip() if len(raw_row) > 1 else ""
                            row_rule = _sheet_cell_to_str(raw_row[3]).strip().upper() if len(raw_row) > 3 else ""
                            if row_video and (
                                row_video not in audited_video_filenames
                                or (bool(scoped_rules) and row_rule not in scoped_rules)
                            ):
                                padded = [_sheet_cell_to_str(c) for c in raw_row[:11]] + [""] * max(0, 11 - len(raw_row))
                                padded[0] = normalise_sheet_audit_id(raw_row[0]) if raw_row else ""
                                try:
                                    padded[6] = float(padded[6] or 0.0)
                                except (TypeError, ValueError):
                                    padded[6] = 0.0
                                if not str(padded[9]).strip():
                                    padded[9] = "PENDING"
                                kept_tab1_rows.append(padded)
                    read_t2 = next((t for t in LEGACY_TAB2_TITLES if t in existing_titles), tab2_title)
                    if read_t2 in existing_titles:
                        res2 = _values_get_unformatted(
                            sheets.spreadsheets().values(),
                            spreadsheetId=sid,
                            range=f"'{read_t2}'!A2:O",
                        ).execute(num_retries=3)
                        for raw_row in res2.get("values", []) or []:
                            row_video2 = _sheet_cell_to_str(raw_row[2]).strip() if len(raw_row) > 2 else ""
                            row_prompt2 = _sheet_cell_to_str(raw_row[6]).strip() if len(raw_row) > 6 else ""
                            if row_video2 and (
                                row_video2 not in audited_video_filenames
                                or (
                                    bool(scoped_rules)
                                    and bool(current_prompt_versions)
                                    and row_prompt2 not in current_prompt_versions
                                )
                            ):
                                padded2: List[Any] = [_sheet_cell_to_str(c) for c in raw_row[:15]] + [""] * max(
                                    0, 15 - len(raw_row)
                                )
                                padded2[0] = normalise_sheet_audit_id(raw_row[0]) if raw_row else ""
                                for f_idx in (3, 11):
                                    try:
                                        padded2[f_idx] = float(padded2[f_idx] or 0.0)
                                    except (TypeError, ValueError):
                                        padded2[f_idx] = 0.0
                                for i_idx in (7, 8, 9, 10, 12, 13):
                                    try:
                                        padded2[i_idx] = int(float(padded2[i_idx] or 0))
                                    except (TypeError, ValueError):
                                        padded2[i_idx] = 0
                                kept_tab2_rows.append(padded2)
                except Exception as exc:
                    logger.warning(
                        "Non-fatal warning reading existing report rows from %s for smart append: %s",
                        sid,
                        exc,
                    )

            # A reused Sheet still holds the previous attempt's rows; wipe them so a shorter
            # re-publish cannot leave stale rows underneath, then write kept historical rows + new rows.
            if not created_new_sheet:
                sheets.spreadsheets().values().batchClear(
                    spreadsheetId=sid,
                    body={"ranges": [f"'{tab1_title}'", f"'{tab2_title}'"]},
                ).execute(num_retries=3)

            # 4. Clear & write Tab 1 (`Tab1_Violation_Review`) and Tab 2 (`Tab2_Token_Ledger`)
            tab1_values: List[List[Any]] = [
                list(TAB1_HEADERS),
                *kept_tab1_rows,
            ]
            for r in tab1_rows:
                tab1_values.append(
                    [
                        str(getattr(r, "audit_id", "")),
                        str(getattr(r, "video_filename", "")),
                        str(getattr(r, "timestamp_in_clip", "")),
                        str(getattr(r, "rule_id", "")),
                        str(getattr(r, "disposition", "")),
                        str(getattr(r, "severity", "")),
                        float(getattr(r, "confidence", 0.0)),
                        str(getattr(r, "evidence_description", "")),
                        str(getattr(r, "evidence_drive_url", "")),
                        str(getattr(r, "human_review_status", "") or "PENDING"),
                        str(getattr(r, "human_review_note", "") or ""),
                    ]
                )

            tab2_values: List[List[Any]] = [
                list(TAB2_HEADERS),
                *kept_tab2_rows,
            ]
            for r in tab2_rows:
                tab2_values.append(
                    [
                        str(getattr(r, "audit_id", "")),
                        str(getattr(r, "auditor_folder_id", "")),
                        str(getattr(r, "video_filename", "")),
                        float(getattr(r, "video_duration_sec", 0.0)),
                        str(getattr(r, "resolution", "")),
                        str(getattr(r, "model_version_used", "")),
                        str(getattr(r, "prompt_version_used", "")),
                        int(getattr(r, "prompt_token_count", 0)),
                        int(getattr(r, "thoughts_token_count", 0)),
                        int(getattr(r, "candidates_token_count", 0)),
                        int(getattr(r, "total_token_count", 0)),
                        float(getattr(r, "estimated_cost_usd", 0.0)),
                        int(getattr(r, "e2e_latency_ms", 0)),
                        int(getattr(r, "flagged_events_count", 0)),
                        str(getattr(r, "fallback_warning", "") or ""),
                    ]
                )

            sheets.spreadsheets().values().batchUpdate(
                spreadsheetId=sid,
                body={
                    "valueInputOption": "RAW",
                    "data": [
                        {"range": f"'{tab1_title}'!A1", "values": tab1_values},
                        {"range": f"'{tab2_title}'!A1", "values": tab2_values},
                    ],
                },
            ).execute(num_retries=3)
            return sid, surl

        return await loop.run_in_executor(None, _create_or_update)

    def _resolve_report_sheet_id_sync(self, parent_folder_id: str, sheet_id_or_url: str) -> str:
        from .config import extract_spreadsheet_id

        raw = (sheet_id_or_url or "").strip()
        if raw:
            return extract_spreadsheet_id(raw)
        if not parent_folder_id:
            return ""
        drive = self._drive_service()
        res = (
            drive.files()
            .list(
                q=(
                    f"'{parent_folder_id}' in parents and "
                    f"mimeType='{_SPREADSHEET_MIME}' and trashed=false"
                ),
                fields="files(id, name)",
                pageSize=50,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(num_retries=3)
        )
        files = res.get("files", []) or []
        for f in files:
            fname = str(f.get("name") or "")
            if fname == REPORT_SHEET_TITLE or "AI_Audit_Report_and_Token_Ledger" in fname:
                return str(f.get("id") or "")
        for f in files:
            fname = str(f.get("name") or "")
            if fname in LEGACY_REPORT_SHEET_TITLES or "AI稽核报告与Token账单" in fname:
                return str(f.get("id") or "")
        return ""

    async def read_report_sheet_data(
        self,
        parent_folder_id: str,
        sheet_id_or_url: str = "",
    ) -> tuple[List[List[str]], List[List[str]]]:
        """Reads `(tab1_rows_without_header, tab2_rows_without_header)` from the store's report Google Sheet."""
        loop = asyncio.get_running_loop()

        def _read() -> tuple[List[List[str]], List[List[str]]]:
            sid = self._resolve_report_sheet_id_sync(parent_folder_id, sheet_id_or_url)
            if not sid:
                return [], []
            sheets = self._sheets_service()
            tab1_title = TAB1_TITLE
            tab2_title = TAB2_TITLE
            try:
                res = _values_batch_get_unformatted(
                    sheets.spreadsheets().values(),
                    spreadsheetId=sid,
                    ranges=[f"'{tab1_title}'!A2:K", f"'{tab2_title}'!A2:O"],
                ).execute(num_retries=3)
            except Exception:
                tab1_title = "违规事件 3 秒复核台"
                tab2_title = "本次视频 Token 消耗与耗时账单"
                res = _values_batch_get_unformatted(
                    sheets.spreadsheets().values(),
                    spreadsheetId=sid,
                    ranges=[f"'{tab1_title}'!A2:K", f"'{tab2_title}'!A2:O"],
                ).execute(num_retries=3)
            val_ranges = res.get("valueRanges", []) or []
            raw_t1 = (val_ranges[0].get("values", []) if len(val_ranges) > 0 else []) or []
            raw_t2 = (val_ranges[1].get("values", []) if len(val_ranges) > 1 else []) or []
            def _clean(r: Sequence[Any], width: int) -> List[str]:
                row = [_sheet_cell_to_str(c) for c in list(r)[:width]] + [""] * max(0, width - len(r))
                row[0] = normalise_sheet_audit_id(r[0]) if len(r) > 0 else ""
                return row

            t1 = [_clean(r, 11) for r in raw_t1 if any(_sheet_cell_to_str(c).strip() for c in r)]
            t2 = [_clean(r, 15) for r in raw_t2 if any(_sheet_cell_to_str(c).strip() for c in r)]
            return t1, t2

        return await loop.run_in_executor(None, _read)

    async def update_report_human_reviews(
        self,
        parent_folder_id: str,
        sheet_id_or_url: str,
        updates: List[Dict[str, Any]],
    ) -> int:
        """Matches rows in `Tab 1` by composite key `(audit_id, video_filename, timestamp, rule_id, occ_idx)`
        and writes human review status (`Col J`) and review note (`Col K`) in-place.
        """
        if not updates:
            return 0
        loop = asyncio.get_running_loop()

        def _update() -> int:
            from .gcs_gateway import match_and_apply_tab1_reviews

            sid = self._resolve_report_sheet_id_sync(parent_folder_id, sheet_id_or_url)
            if not sid:
                raise WorkspaceAccessError("Could not find the store's audit report Google Sheet to write back human review decisions")
            tab1_title = TAB1_TITLE
            sheets = self._sheets_service()
            try:
                res1 = _values_get_unformatted(
                    sheets.spreadsheets().values(),
                    spreadsheetId=sid,
                    range=f"'{tab1_title}'!A2:K",
                ).execute(num_retries=3)
            except Exception:
                tab1_title = "违规事件 3 秒复核台"
                res1 = _values_get_unformatted(
                    sheets.spreadsheets().values(),
                    spreadsheetId=sid,
                    range=f"'{tab1_title}'!A2:K",
                ).execute(num_retries=3)
            raw_rows = res1.get("values", []) or []
            _, patches = match_and_apply_tab1_reviews(raw_rows, updates)
            if not patches:
                return 0
            data_ranges = [
                {
                    "range": f"'{tab1_title}'!J{row_num}:K{row_num}",
                    "values": [[status_val, note_val]],
                }
                for row_num, status_val, note_val in patches
            ]
            sheets.spreadsheets().values().batchUpdate(
                spreadsheetId=sid,
                body={
                    "valueInputOption": "RAW",
                    "data": data_ranges,
                },
            ).execute(num_retries=3)
            return len(patches)

        return await loop.run_in_executor(None, _update)



# ---------------------------------------------------------------------------------------------
# Portal authorization (Round 86A): can this viewer open this Drive file?
#
# Impersonates the *viewer* through the same keyless DWD path as the bot (`drive` scope is already
# authorised) and asks Drive for the file's id. Drive itself evaluates every share (user, group,
# domain, shared drive membership), so the portal follows exactly the permissions the store folder
# owner manages in Drive. Both allow and deny results are cached per (viewer, file) for
# `VIEWER_DRIVE_ACCESS_TTL_SEC`, so a revoked share takes effect within 5 minutes.
# ---------------------------------------------------------------------------------------------

VIEWER_DRIVE_ACCESS_TTL_SEC: float = 300.0
_viewer_drive_cache_lock = threading.Lock()
_viewer_drive_cache: dict[tuple[str, str], tuple[float, tuple[bool, str]]] = {}


def _build_viewer_drive_service(viewer_email: str) -> Any:
    """Drive v3 client acting as `viewer_email` (keyless DWD). Test seam."""
    from googleapiclient.discovery import build

    creds = workspace_credentials(impersonate_user=viewer_email)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _clear_viewer_drive_cache() -> None:
    with _viewer_drive_cache_lock:
        _viewer_drive_cache.clear()


def _viewer_can_open_drive_file_sync(viewer_email: str, file_id: str) -> tuple[bool, str]:
    try:
        service = _build_viewer_drive_service(viewer_email)
        service.files().get(fileId=file_id, fields="id", supportsAllDrives=True).execute(num_retries=2)
        return True, ""
    except WorkspaceAuthError as exc:
        text = str(exc)
        if "unauthorized_client" in text:
            reason = (
                "Your account could not be checked against Google Drive: domain-wide delegation is "
                "not authorised for this service. Ask the Workspace administrator."
            )
        elif "invalid_grant" in text:
            reason = (
                f"{viewer_email} is not a user of the Google Workspace domain this service is "
                "authorised for, so its Google Drive access cannot be verified."
            )
        else:
            reason = f"Google Drive access for {viewer_email} could not be verified: {text}"
        logger.warning("Viewer Drive check for %s on %s denied: %s", viewer_email, file_id, text)
        return False, reason
    except google.auth.exceptions.RefreshError as exc:
        logger.warning("Viewer Drive check for %s on %s denied (refresh): %s", viewer_email, file_id, exc)
        return False, f"Google Drive access for {viewer_email} could not be verified: {exc}"
    except Exception as exc:  # noqa: BLE001 - classified below; never allow on error
        status = _http_status(exc)
        if status in (403, 404):
            return False, f"Google Drive returned HTTP {status} for {viewer_email} on this report."
        raise


async def viewer_can_open_drive_file(viewer_email: str, file_id: str) -> tuple[bool, str]:
    """(True, "") when `viewer_email` can open Drive file `file_id`; (False, reason) otherwise.

    HTTP 403/404 and DWD refresh errors (`unauthorized_client`, user outside the domain) are
    denials; other errors (e.g. Drive 5xx) propagate and are not cached.
    """
    viewer = (viewer_email or "").strip().lower()
    fid = (file_id or "").strip()
    if not viewer or not fid:
        return False, "Missing viewer identity or Drive file."
    key = (viewer, fid)
    now = time.monotonic()
    with _viewer_drive_cache_lock:
        cached = _viewer_drive_cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    result = await asyncio.to_thread(_viewer_can_open_drive_file_sync, viewer, fid)
    with _viewer_drive_cache_lock:
        _viewer_drive_cache[key] = (time.monotonic() + VIEWER_DRIVE_ACCESS_TTL_SEC, result)
    return result
