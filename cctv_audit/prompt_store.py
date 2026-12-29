"""External prompt files: every prompt the service sends lives in a "prompt pack" (a folder of text files).

Three places decide what the AI is told, and none of them is Python code:
  1. SOP rules, severities, exemptions, switches -> the Master SOP Sheet.
  2. Everything else (system prompt, task text, second check, chat router, eval judge) -> a prompt pack.
  3. The bundled pack `cctv_audit/prompts/default/` -> the factory copy inside the image.

`Tab0_Version_Control` row `System_Prompt_Version` picks the pack: empty / `bundled` = the factory copy,
any other value = the folder `gs://<workspace bucket>/prompts/<value>/`. Changing the cell (or
putting the old value back) switches or rolls back within a minute, without a deployment.

A pack may hold only the files it changes; the others come from the factory copy. A file that is empty,
unparsable or lacks a required placeholder rejects the whole version: the last good copy of that version
(else the factory copy) is used and the reason is returned as a warning that reaches the audit report.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import yaml

from .config import config

logger = logging.getLogger("cctv_audit.prompt_store")

BUNDLED_PROMPT_DIR = Path(__file__).resolve().parent / "prompts" / "default"
BUNDLED_VERSION = "bundled"
PROMPT_ROOT_SUFFIX = "prompts"

SYSTEM_PROMPT = "system_prompt.md"
VISUAL_SCAN_TARGETS = "visual_scan_targets.yaml"
SEGMENT_TASK = "segment_task.md"
CARRYOVER_PREFIX = "carryover_prefix.md"
SPOT_CHECK_SCOPE_LOCK = "spot_check_scope_lock.md"
OVERRIDE_BLOCK = "override_block.yaml"
FACE_CONTACTS = "face_contacts.md"
FACE_CONTACT_ALERT = "face_contact_alert.md"
SECOND_CHECK = "second_check.md"
CHAT_ROUTER = "chat_router.md"
EVAL_JUDGE = "eval_judge.md"
SOP_RULES = "sop_rules.yaml"

# Placeholders the code fills in; a pack file without them would silently drop information.
REQUIRED_PLACEHOLDERS: dict[str, tuple[str, ...]] = {
    SYSTEM_PROMPT: ("{prompt_version}", "{step3_checklist_md}", "{visual_scan_targets}"),
    SEGMENT_TASK: ("{carryover_prefix}", "{source_filename}", "{segment_index}", "{start_sec}", "{end_sec}"),
    CARRYOVER_PREFIX: ("{prior_carryover_summary}",),
    SPOT_CHECK_SCOPE_LOCK: ("{allowed_ids}",),
    SECOND_CHECK: ("{rule_name}", "{rule_text}", "{alert}", "{alert_time}"),
    EVAL_JUDGE: ("{reference}", "{response}"),
    CHAT_ROUTER: (),
    FACE_CONTACTS: (),
    FACE_CONTACT_ALERT: ("{person}", "{what_touched}", "{start}", "{end}"),
}
OVERRIDE_BLOCK_KEYS: frozenset[str] = frozenset(
    {
        "header", "intro", "intro_folder", "intro_end", "mask", "gloves", "bare_hand", "never_exempted",
        "disabled_rules", "note", "scan_mask", "scan_gloves",
    }
)
# Files a pack in GCS may override. `sop_rules.yaml` is deliberately absent: SOP rules belong to the Sheet.
PACK_FILES: tuple[str, ...] = (
    SYSTEM_PROMPT, VISUAL_SCAN_TARGETS, SEGMENT_TASK, CARRYOVER_PREFIX, SPOT_CHECK_SCOPE_LOCK,
    OVERRIDE_BLOCK, FACE_CONTACTS, FACE_CONTACT_ALERT, SECOND_CHECK, CHAT_ROUTER, EVAL_JUDGE,
)
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_PLACEHOLDER_RE = re.compile(r"\{([a-z_0-9]+)\}")
_PACK_TTL_SEC = 60.0
_PACK_TIMEOUT_SEC = 20.0
_FILE_TIMEOUT_SEC = 8.0


class PromptPackError(ValueError):
    """A pack file cannot be used (empty, unparsable, or a required placeholder is missing)."""


def fill(template: str, **values: Any) -> str:
    """Replaces `{name}` for the given names in ONE pass; other braces and the inserted values stay as is."""
    return _PLACEHOLDER_RE.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), template)


def validate_pack_file(name: str, text: str) -> Any:
    """Raises `PromptPackError` when `text` cannot serve as pack file `name`; returns the parsed YAML
    for `.yaml` files, else the text."""
    if not (text or "").strip():
        raise PromptPackError(f"{name} is empty")
    if name.endswith(".yaml"):
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise PromptPackError(f"{name} is not valid YAML: {str(exc)[:160]}") from exc
        if name == VISUAL_SCAN_TARGETS:
            if not isinstance(data, list) or not data or not all(
                isinstance(x, dict) and str(x.get("subject") or "").strip() and str(x.get("question") or "").strip()
                for x in data
            ):
                raise PromptPackError(f"{name} must be a list of items with `subject` and `question`")
        if name == OVERRIDE_BLOCK:
            missing = OVERRIDE_BLOCK_KEYS - set(data if isinstance(data, dict) else {})
            if missing or not all(isinstance(v, str) for v in data.values()):
                raise PromptPackError(f"{name} lacks text for: {', '.join(sorted(missing)) or 'non-text values'}")
        return data
    absent = [p for p in REQUIRED_PLACEHOLDERS.get(name, ()) if p not in text]
    if absent:
        raise PromptPackError(f"{name} lacks required placeholder(s): {', '.join(absent)}")
    return text


@dataclass(frozen=True)
class PromptPack:
    """One resolved set of prompt files. `version` is what the report shows."""

    version: str
    files: Mapping[str, str]
    parsed: Mapping[str, Any] = field(default_factory=dict)
    warning: str = ""

    def text(self, name: str) -> str:
        return self.files[name]

    def data(self, name: str) -> Any:
        return self.parsed[name]


def _build_pack(version: str, files: Mapping[str, str], warning: str = "") -> PromptPack:
    parsed = {n: validate_pack_file(n, t) for n, t in files.items()}
    return PromptPack(version=version, files=dict(files), parsed=parsed, warning=warning)


@lru_cache(maxsize=1)
def bundled_pack() -> PromptPack:
    """The factory copy shipped inside the image."""
    return _build_pack(
        BUNDLED_VERSION,
        {n: (BUNDLED_PROMPT_DIR / n).read_bytes().decode("utf-8") for n in (*PACK_FILES, SOP_RULES)},
    )


def prompt_root_uri() -> str:
    """`gs://<workspace bucket>/prompts`: env `PROMPT_PACK_ROOT`, else the bucket of `GCS_SOP_URI`."""
    explicit = os.environ.get("PROMPT_PACK_ROOT", "").strip().rstrip("/")
    if explicit:
        return explicit
    sop_uri = (config.gcs_sop_uri or "").strip()
    if sop_uri.startswith("gs://"):
        return f"gs://{sop_uri[5:].split('/', 1)[0]}/{PROMPT_ROOT_SUFFIX}"
    return ""


def _default_download(uri: str) -> Optional[bytes]:
    """Object bytes, or None when the object does not exist (that file then comes from the factory copy)."""
    from .gcs_gateway import GcsObjectNotFoundError, GcsStorageGateway

    try:
        return GcsStorageGateway().download_object_bytes(uri, timeout_sec=_FILE_TIMEOUT_SEC)
    except GcsObjectNotFoundError:
        return None


_PACK_CACHE: dict[str, tuple[float, PromptPack]] = {}
_LAST_GOOD: dict[str, PromptPack] = {}


def clear_prompt_store_caches() -> None:
    _PACK_CACHE.clear()
    _LAST_GOOD.clear()


def _fetch_pack(version: str, root: str, download: Callable[[str], Optional[bytes]]) -> PromptPack:
    base = bundled_pack()
    files = dict(base.files)
    own: list[str] = []
    with ThreadPoolExecutor(max_workers=len(PACK_FILES)) as pool:
        bodies = list(pool.map(lambda name: download(f"{root}/{version}/{name}"), PACK_FILES))
    for name, raw in zip(PACK_FILES, bodies):
        if raw is None:
            continue
        try:
            files[name] = raw.decode("utf-8-sig").replace("\r\n", "\n")
        except UnicodeDecodeError as exc:
            raise PromptPackError(f"{name} is not UTF-8 text") from exc
        own.append(name)
    if not own:
        raise PromptPackError(f"no prompt file found under {root}/{version}/")
    logger.info("Prompt pack %s loaded from %s (%d own file(s): %s)", version, root, len(own), ", ".join(own))
    return _build_pack(version, files)


async def load_prompt_pack(
    version: str = "", *, download: Optional[Callable[[str], Optional[bytes]]] = None
) -> PromptPack:
    """Resolves the `System_Prompt_Version` cell. Never raises: a bad or unreachable version falls back to
    the last good copy of it, else the factory copy, with the reason in `PromptPack.warning`."""
    ver = (version or "").strip()
    if not ver or ver.lower() == BUNDLED_VERSION:
        return bundled_pack()
    cached = _PACK_CACHE.get(ver)
    if cached and time.monotonic() - cached[0] < _PACK_TTL_SEC:
        return cached[1]
    root = prompt_root_uri()
    try:
        if not _VERSION_RE.match(ver):
            raise PromptPackError("the version name may only use letters, digits, '.', '_' and '-'")
        if not root:
            raise PromptPackError("no workspace bucket is configured (GCS_SOP_URI)")
        pack = await asyncio.wait_for(
            asyncio.to_thread(_fetch_pack, ver, root, download or _default_download), timeout=_PACK_TIMEOUT_SEC
        )
        _LAST_GOOD[ver] = pack
    except Exception as exc:
        reason = f"{exc.__class__.__name__}: {exc}" if not isinstance(exc, PromptPackError) else str(exc)
        good = _LAST_GOOD.get(ver)
        used = f"the last good copy of {ver}" if good else "the built-in prompts"
        warning = f"⚠️ System_Prompt_Version '{ver}' could not be used ({reason[:300]}); using {used}"
        logger.warning(warning)
        base = good or bundled_pack()
        pack = PromptPack(version=base.version, files=base.files, parsed=base.parsed, warning=warning)
    _PACK_CACHE[ver] = (time.monotonic(), pack)
    return pack
