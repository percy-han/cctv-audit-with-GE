#!/usr/bin/env python3
"""Serverless GCP execution & scoring runner for a Step 2 prompt-tuning round (`rNN`).

Responsibilities:
1. Loads immutable round snapshot `eval/rounds/<round_id>/` (`system_instruction.md`,
   `layer2_rules.json`, `sheet_rows.json`, `manifest.json`).
2. Optionally archives `Prompt_v2.6_<round_id>` tab (`A1:J25`) to the Master SOP Sheet
   (`MASTER_PROMPT_SHEET_ID`) via keyless DWD without touching
   `Tab0_版本总控与回滚开关`.
3. Resolves and probes the active model via `PromptManager.load_active_config` /
   `PromptManager.resolve_and_probe_model` — zero hardcoded model versions.
4. Evaluates every folder / clip of the golden set (eval/golden_set.py: the golden's manifest
   ``folders``, else derived from the golden items) in `agentic` video mode using
   `AgenticAuditor.analyze_segment`, reusing pre-sliced audio-stripped MP4s in GCS when
   available and falling back to Drive download + FFmpeg slice if missing.
5. Scores the resulting folder JSONs against the golden set -- EITHER the customer's label Sheet +
   ``测评配置`` tab (``--golden-sheet-id`` / env ``EVAL_GOLDEN_SHEET_ID``; Terraform ``eval_golden_sheet_id``
   -> Cloud Build ``_GOLDEN_SHEET_ID``; eval/golden_sheet.py) OR a golden JSONL (``--golden`` / env
   ``EVAL_GOLDEN_URI``, local path or gs://; Terraform ``eval_golden_uri`` -> ``_GOLDEN_URI``); setting
   both fails before any model call. The materialised golden is snapshotted to
   ``results/<run_id>/golden_snapshot/``. Scoring via
   `eval/score_run.py` (Vertex AI GenAI Eval SDK `LLMMetric` judge), updates
   `eval/rounds/<round_id>/manifest.json` + `eval/rounds/ledger.{json,md}`, and syncs
   artifacts to `gs://<staging_bucket>/eval/rounds/<round_id>/<run_id>/`.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping, Sequence

THIS_DIR = Path(__file__).resolve().parent
CODE_ROOT = THIS_DIR.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

# Legacy env aliases, applied BEFORE importing cctv_audit: cctv_audit.config builds a module-level
# `config` singleton at import time, and cctv_audit.gcp uses it for the Gemini client.
for _alias, _name in (("GCP_PROJECT_ID", "GCP_PROJECT"), ("GCS_STAGING_BUCKET", "STAGING_BUCKET"),
                      ("SOP_SHEET_ID", "MASTER_PROMPT_SHEET_ID")):
    if os.environ.get(_alias) and not os.environ.get(_name):
        os.environ[_name] = os.environ[_alias]
os.environ.setdefault("VIDEO_MEDIA_PROCESSING", "agentic")

from cctv_audit.agentic_auditor import (  # noqa: E402
    AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET,
    AgenticAuditor,
    Finding,
    TokenLedgerRow,
    WindowResult,
    consolidate_intra_video_findings,
    deduplicate_overlapping_findings,
    effective_media_mode,
    rule_merge_window_map,
)
from cctv_audit.config import AuditConfig, config  # noqa: E402
from cctv_audit.gcp import GoogleWorkspaceGateway, workspace_credentials  # noqa: E402
from cctv_audit.prompt_manager import (  # noqa: E402
    GoogleSheetsConfigClient,
    PromptManager,
    PromptModelConfig,
    load_rules_from_yaml,
)
from cctv_audit.video_ingestor import (  # noqa: E402
    VideoIngestor,
    VideoMetadataItem,
    VideoSliceSegment,
)
from eval.eval_records import (  # noqa: E402
    append_eval_history_jsonl,
    build_eval_monitoring_record,
    write_round_averages_jsonl,
)
from eval.golden_set import (  # noqa: E402
    GoldenSet,
    GoldenSetError,
    derive_folder_specs,
    get_gcs_storage_client,
    load_golden,
    materialize_golden,
)
from cctv_audit.prompt_store import EVAL_JUDGE, bundled_pack  # noqa: E402
from cctv_audit.second_check import SecondChecker, SliceRef, second_check_model  # noqa: E402
from eval.score_run import render_markdown, score_run  # noqa: E402
from eval.sheet_report import publish_run_sheet_report_safely  # noqa: E402
from eval.tune_loop import (  # noqa: E402
    DEFAULT_GOLDEN_PATH,
    DEFAULT_RESULTS_DIR,
    DEFAULT_ROUNDS_DIR,
    deserialize_rules_json,
    record_round_run,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("eval.run_gcp_round")

ENV_GOLDEN_URI = "EVAL_GOLDEN_URI"
ENV_GOLDEN_SHEET_ID = "EVAL_GOLDEN_SHEET_ID"


def default_golden_uri() -> str:
    """Golden location for this environment (env EVAL_GOLDEN_URI), else the repo-local default."""
    return os.environ.get(ENV_GOLDEN_URI, "").strip() or str(DEFAULT_GOLDEN_PATH)


def resolve_golden_source(golden_arg: str | Path | None, sheet_arg: str | None,
                          env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """("sheet", <id>) or ("file", <uri>). Both a Sheet and a file configured -> GoldenSetError
    (no silent precedence); neither -> the repo-local default file."""
    env = os.environ if env is None else env
    uri = str(golden_arg or "").strip() or env.get(ENV_GOLDEN_URI, "").strip()
    sheet = str(sheet_arg or "").strip() or env.get(ENV_GOLDEN_SHEET_ID, "").strip()
    if uri and sheet:
        raise GoldenSetError(
            f"同时配置了黄金集标注表（eval_golden_sheet_id / --golden-sheet-id = {sheet}）和黄金集文件"
            f"（eval_golden_uri / --golden = {uri}）：只能选一个，请把另一个清空")
    if sheet:
        return "sheet", sheet
    return "file", uri or str(DEFAULT_GOLDEN_PATH)


def load_golden_source(
    kind: str,
    ref: str,
    tmp_dir: Path,
    *,
    golden_videos_folder_id: str = "",
) -> tuple[Path | None, GoldenSet]:
    if kind == "sheet":
        from eval.golden_sheet import default_services, load_golden_from_sheet

        sheets, drive = default_services()
        return None, load_golden_from_sheet(
            ref,
            sheets=sheets,
            drive=drive,
            golden_videos_folder_id=golden_videos_folder_id,
        )
    local = materialize_golden(ref, tmp_dir)
    return local, load_golden(local)


def folder_specs_from_golden(golden: GoldenSet) -> list[dict[str, Any]]:
    """Runner folder specs (one job per folder) derived from the golden set -- no hard-coded clips."""
    return [
        {
            "baseline_job_id": spec["group_id"],
            "candidate_job_ids": list(spec["cache_job_ids"]),
            "folder_id": spec["folder_id"],
            "preflight": {"folder_id": spec["folder_id"], "label": spec["label"], "videos": spec["videos"]},
            "videos": spec["videos"],
        }
        for spec in derive_folder_specs(golden)
    ]


def load_folder_specs(golden_uri: str | Path | None = None) -> list[dict[str, Any]]:
    return folder_specs_from_golden(load_golden(materialize_golden(str(golden_uri or default_golden_uri()))))


def resolve_eval_persistent_bucket(cfg: AuditConfig) -> str:
    """Returns the persistent GCS bucket for eval media cache & history (`workspace_bucket` via `gcs_sop_uri`, fallback `staging_bucket`)."""
    raw_sop_uri = str(getattr(cfg, "gcs_sop_uri", "") or os.environ.get("GCS_SOP_URI", "")).strip()
    if raw_sop_uri.startswith("gs://"):
        without_scheme = raw_sop_uri[len("gs://") :]
        bucket_part = without_scheme.split("/", 1)[0].strip()
        if bucket_part:
            return bucket_part
    return str(cfg.staging_bucket or "").strip()


def sync_eval_history_from_gcs(
    *,
    bucket_name: str,
    project_id: str,
    history_jsonl: Path,
    fallback_bucket: str = "",
) -> int:
    """Downloads `eval/rounds/eval_history.jsonl` from GCS and merges unseen `run_id` rows into `history_jsonl`."""
    if not bucket_name and not fallback_bucket:
        return 0
    try:
        st_client = get_gcs_storage_client(project=project_id)
        remote_lines: list[str] = []
        for candidate_bkt in dict.fromkeys([b for b in (bucket_name, fallback_bucket) if b]):
            blob = st_client.bucket(candidate_bkt).blob("eval/rounds/eval_history.jsonl")
            if blob.exists():
                remote_lines.extend(blob.download_as_text(encoding="utf-8").splitlines())
        if not remote_lines:
            return 0

        existing_records: dict[str, dict[str, Any]] = {}
        ordered_run_ids: list[str] = []
        if history_jsonl.exists():
            for raw in history_jsonl.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    rid = str(rec.get("run_id") or "")
                    if rid:
                        if rid not in existing_records:
                            ordered_run_ids.append(rid)
                        existing_records[rid] = rec
                except Exception:
                    continue

        merged_count = 0
        for raw in remote_lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
                rid = str(rec.get("run_id") or "")
                if rid and rid not in existing_records:
                    ordered_run_ids.append(rid)
                    existing_records[rid] = rec
                    merged_count += 1
            except Exception:
                continue

        if merged_count > 0:
            history_jsonl.parent.mkdir(parents=True, exist_ok=True)
            history_jsonl.write_text(
                "\n".join(
                    json.dumps(existing_records[rid], ensure_ascii=False)
                    for rid in ordered_run_ids
                )
                + "\n",
                encoding="utf-8",
            )
        return merged_count
    except Exception as exc:
        logger.warning("Non-fatal: failed to sync eval_history.jsonl from GCS: %s", exc)
        return 0



def archive_sop_tab_to_master_sheet(
    sheet_id: str,
    tab_name: str,
    sheet_rows: list[list[str]],
) -> None:
    """Creates or updates `tab_name` (`Prompt_v2.6_rNN!A1:J25`) in the Master SOP Sheet.

    Strictly refuses to touch `Tab0_版本总控与回滚开关`.
    """
    if tab_name == GoogleSheetsConfigClient.TAB0_TITLE or "Tab0" in tab_name:
        raise ValueError(f"Refusing to modify control tab '{tab_name}'.")

    from googleapiclient.discovery import build

    service = build("sheets", "v4", credentials=workspace_credentials(), cache_discovery=False)
    meta = service.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
    existing_titles = {
        s.get("properties", {}).get("title", "") for s in meta.get("sheets", [])
    }

    if tab_name not in existing_titles:
        logger.info("Creating new archive tab '%s' on SOP Master Sheet %s", tab_name, sheet_id)
        service.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={
                "requests": [
                    {
                        "addSheet": {
                            "properties": {
                                "title": tab_name,
                                "gridProperties": {"rowCount": 40, "columnCount": 12},
                            }
                        }
                    }
                ]
            },
        ).execute(num_retries=3)

    service.spreadsheets().values().clear(
        spreadsheetId=sheet_id,
        range=f"'{tab_name}'!A1:J100",
        body={},
    ).execute(num_retries=3)

    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"'{tab_name}'!A1",
        valueInputOption="RAW",
        body={"values": sheet_rows},
    ).execute(num_retries=3)
    logger.info("Archived %d rows to '%s'!A1:J%d", len(sheet_rows), tab_name, len(sheet_rows))


async def resolve_or_ingest_video_slice(
    *,
    cfg: AuditConfig,
    bucket_name: str,
    video_dict: dict[str, Any],
    candidate_job_ids: Sequence[str],
    ingestor: VideoIngestor | None,
) -> VideoSliceSegment:
    """Reuses existing audio-stripped MP4 slice in GCS if present, else ingests from Drive."""
    file_id = str(video_dict["file_id"])
    filename = str(video_dict["filename"])
    # Clip metadata comes from the golden manifest; clips derived from golden items have none until
    # the first ingest probes them (ffprobe) and stores eval/media/<file_id>/meta.json next to the slice.
    meta: dict[str, Any] = {k: video_dict[k] for k in ("duration_sec", "width", "height") if k in video_dict}

    def _check_gcs() -> tuple[str | None, dict[str, Any]]:
        storage_client = get_gcs_storage_client(project=cfg.gcp_project)
        candidate_buckets = list(dict.fromkeys([b for b in (bucket_name, cfg.staging_bucket) if b]))
        candidate_blob_paths = [
            f"eval/media/{file_id}/seg_0.mp4",
            *[f"jobs/media/{jid}/{file_id}/seg_0.mp4" for jid in candidate_job_ids],
        ]
        for cand_bucket_name in candidate_buckets:
            bucket = storage_client.bucket(cand_bucket_name)
            for blob_path in candidate_blob_paths:
                blob = bucket.blob(blob_path)
                if blob.exists():
                    stored: dict[str, Any] = {}
                    meta_blob = bucket.blob(f"eval/media/{file_id}/meta.json")
                    if len(meta) < 3 and meta_blob.exists():
                        stored = json.loads(meta_blob.download_as_text())
                    return f"gs://{cand_bucket_name}/{blob_path}", stored
        return None, {}

    cached_uri, stored_meta = await asyncio.to_thread(_check_gcs)
    meta = {**stored_meta, **meta}
    if cached_uri and len(meta) < 3:
        logger.warning("No duration/size metadata for cached clip %s (%s); slice offsets use 0..%ss",
                       filename, file_id, UNKNOWN_DURATION_SEC)
    duration_sec = float(meta.get("duration_sec") or UNKNOWN_DURATION_SEC)
    width = int(meta.get("width") or 0)
    height = int(meta.get("height") or 0)
    if cached_uri:
        logger.info("Reusing cached GCS slice for %s (%s): %s", filename, file_id, cached_uri)
        return VideoSliceSegment(
            source_file_id=file_id,
            source_filename=filename,
            segment_index=0,
            start_offset_sec=0.0,
            end_offset_sec=duration_sec,
            local_path=None,
            gcs_uri=cached_uri,
            width=width,
            height=height,
        )

    if ingestor is None:
        raise RuntimeError(
            f"Cached GCS slice not found for {filename} ({file_id}) and Drive ingestor is disabled."
        )

    logger.info("Cached GCS slice not found for %s (%s); ingesting from Drive...", filename, file_id)
    vmeta = VideoMetadataItem(
        file_id=file_id,
        filename=filename,
        size_bytes=int(video_dict.get("size_bytes", 0)),
        duration_sec=duration_sec,
        width=width,
        height=height,
    )
    with tempfile.TemporaryDirectory(prefix=f"eval_ingest_{file_id}_") as tmp_dir:
        work_dir = Path(tmp_dir)
        dest_src = work_dir / filename
        src_path = await ingestor.materialise_source(vmeta, dest_src)
        if "duration_sec" not in meta:
            probed = await ingestor.probe_local_video(src_path)
            vmeta = vmeta.model_copy(update={"duration_sec": probed.duration_sec, "width": probed.width,
                                             "height": probed.height, "size_bytes": probed.size_bytes})
            width, height = probed.width, probed.height
        segments = await ingestor.slice_and_strip_audio(
            src_path,
            vmeta,
            work_dir,
        )
        if not segments:
            raise RuntimeError(f"VideoIngestor produced 0 segments for {filename} ({file_id})")
        seg = segments[0]

        def _upload_slice() -> str:
            storage_client = get_gcs_storage_client(project=cfg.gcp_project)
            bucket = storage_client.bucket(bucket_name)
            blob_path = f"eval/media/{file_id}/seg_0.mp4"
            bucket.blob(blob_path).upload_from_filename(str(seg.local_path), content_type="video/mp4")
            bucket.blob(f"eval/media/{file_id}/meta.json").upload_from_string(json.dumps({
                "duration_sec": vmeta.duration_sec, "width": vmeta.width, "height": vmeta.height,
            }), content_type="application/json")
            return f"gs://{bucket_name}/{blob_path}"

        gcs_uri = await asyncio.to_thread(_upload_slice)
        return VideoSliceSegment(
            source_file_id=file_id,
            source_filename=filename,
            segment_index=0,
            start_offset_sec=seg.start_offset_sec,
            end_offset_sec=seg.end_offset_sec,
            local_path=None,
            gcs_uri=gcs_uri,
            width=width,
            height=height,
        )


UNKNOWN_DURATION_SEC = 300.0  # only for a cached clip with no recorded metadata (logged)

CLIP_MAX_ATTEMPTS = 3
CLIP_RETRY_BASE_SEC = 30.0


def build_shared_ckpt_prefix(
    *,
    eval_id: str,
    prompt_tab_name: str,
    model_version: str,
    golden_version: str,
    system_instruction: str = "",
    runtime_signature: str = "",
) -> str:
    """Stable GCS checkpoint prefix shared across re-triggered runs of the same Tab3 row config.

    ``system_instruction`` (the rendered SOP prompt text) and ``runtime_signature`` (media mode,
    thinking config, retry budget) are part of the key, so editing a rule inside the same prompt tab
    or changing the auditor runtime never reuses stale cached clip results. When both are empty the
    key is the legacy 4-field one (same hash as before)."""
    import hashlib

    raw_key = (
        f"{eval_id.strip()}|{prompt_tab_name.strip()}|"
        f"{model_version.strip()}|{golden_version.strip()}"
    )
    if system_instruction or runtime_signature:
        sop_digest = hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()
        raw_key += f"|sop={sop_digest}|runtime={runtime_signature.strip()}"
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]
    return f"eval/ckpt_shared/{digest}"


class ClipCheckpointStore:
    """Per-clip result store so a failed round resumes instead of redoing every clip.

    GCS-backed in Cloud Build (``gs://<bucket>/eval/runs/<run_id>/ckpt/``); local-dir-backed in tests.
    When ``shared_prefix`` is set (e.g. ``eval/ckpt_shared/<hash>`` for Tab3 sheet-triggered runs),
    completed clips are also mirrored to and read from ``shared_prefix`` so re-triggering ``START_EVAL``
    with a new ``eval_task_id`` reuses completed clips from an interrupted run of the same config.
    One JSON per clip, written only after the clip's model call succeeded."""

    def __init__(
        self,
        *,
        run_id: str,
        bucket_name: str | None,
        project: str | None,
        local_dir: Path | None = None,
        shared_prefix: str | None = None,
    ) -> None:
        self.prefix = f"eval/runs/{run_id}/ckpt"
        self.shared_prefix = shared_prefix.strip("/") if shared_prefix else None
        self.bucket_name, self.project, self.local_dir = bucket_name, project, local_dir

    def _name(self, baseline_jid: str, file_id: str) -> str:
        return f"{self.prefix}/{baseline_jid}/{file_id}.json"

    def _shared_name(self, baseline_jid: str, file_id: str) -> str | None:
        if not self.shared_prefix:
            return None
        return f"{self.shared_prefix}/{baseline_jid}/{file_id}.json"

    def get(self, baseline_jid: str, file_id: str) -> dict[str, Any] | None:
        candidates = [self._name(baseline_jid, file_id)]
        shared_name = self._shared_name(baseline_jid, file_id)
        if shared_name:
            candidates.append(shared_name)
        if self.local_dir is not None:
            for cand in candidates:
                path = self.local_dir / cand
                if path.exists():
                    return json.loads(path.read_text(encoding="utf-8"))
            return None
        bucket = get_gcs_storage_client(project=self.project).bucket(self.bucket_name)
        for cand in candidates:
            blob = bucket.blob(cand)
            if blob.exists():
                return json.loads(blob.download_as_text())
        return None

    def put(self, baseline_jid: str, file_id: str, doc: dict[str, Any]) -> None:
        name = self._name(baseline_jid, file_id)
        shared_name = self._shared_name(baseline_jid, file_id)
        data = json.dumps(doc, ensure_ascii=False)
        if self.local_dir is not None:
            for target_name in [name, *([shared_name] if shared_name else [])]:
                path = self.local_dir / target_name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data, encoding="utf-8")
            return
        bucket = get_gcs_storage_client(project=self.project).bucket(self.bucket_name)
        bucket.blob(name).upload_from_string(data, content_type="application/json")
        if shared_name:
            try:
                bucket.blob(shared_name).upload_from_string(data, content_type="application/json")
            except Exception as exc:
                logger.warning("Non-fatal: failed to mirror checkpoint to %s: %s", shared_name, exc)


async def analyze_clip_with_retry(auditor: AgenticAuditor, *, label: str, **kwargs: Any):
    """Retries one clip's model call on any failure (incl. bare TimeoutError, whose empty message
    the production retry filter in cctv_audit.gcp does not recognise). Raises after the last try."""
    for attempt in range(1, CLIP_MAX_ATTEMPTS + 1):
        try:
            return await auditor.analyze_segment(**kwargs)
        except Exception as exc:  # noqa: BLE001 - every failure mode gets the same bounded retry
            if attempt == CLIP_MAX_ATTEMPTS:
                logger.error("[%s] clip failed after %d attempts: %r", label, attempt, exc)
                raise
            delay = CLIP_RETRY_BASE_SEC * attempt
            logger.warning("[%s] clip attempt %d/%d failed (%r); retrying in %.0fs",
                           label, attempt, CLIP_MAX_ATTEMPTS, exc, delay)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def evaluate_single_folder(
    *,
    folder_spec: dict[str, Any],
    run_id: str,
    cfg: AuditConfig,
    auditor: AgenticAuditor,
    prompt_cfg: PromptModelConfig,
    ingestor: VideoIngestor | None,
    ckpt: ClipCheckpointStore | None = None,
) -> dict[str, Any]:
    """Runs `AgenticAuditor.analyze_segment` across all clips in a single folder with state carryover."""
    folder_id = str(folder_spec["folder_id"])
    baseline_jid = str(folder_spec["baseline_job_id"])
    job_id = f"{run_id}_{baseline_jid}"
    videos = folder_spec["videos"]

    logger.info(
        "[%s] Starting folder %s (%d videos, baseline=%s)",
        job_id,
        folder_id,
        len(videos),
        baseline_jid,
    )

    all_findings: list[Finding] = []
    window_results: list[WindowResult] = []
    token_ledger: list[TokenLedgerRow] = []
    completed_segments: dict[str, dict[str, Any]] = {}
    carryover_summary = ""
    second_checker = SecondChecker()

    for vdict in videos:
        file_id = str(vdict["file_id"])
        saved = await asyncio.to_thread(ckpt.get, baseline_jid, file_id) if ckpt else None
        if saved is not None:
            logger.info("[%s] Resuming: clip %s already done in this run, skipping", job_id, vdict["filename"])
            w_res = WindowResult.model_validate(saved["window_result"])
            ledger_row = TokenLedgerRow.model_validate(saved["ledger_row"])
            carryover_summary = w_res.carryover_state_summary
            window_results.append(w_res)
            all_findings.extend(w_res.findings)
            token_ledger.append(ledger_row)
            if saved["segment"].get("second_check_ledger_row"):
                token_ledger.append(TokenLedgerRow.model_validate(saved["segment"]["second_check_ledger_row"]))
            completed_segments[saved["ckpt_key"]] = saved["segment"]
            continue
        seg = await resolve_or_ingest_video_slice(
            cfg=cfg,
            bucket_name=resolve_eval_persistent_bucket(cfg),
            video_dict=vdict,
            candidate_job_ids=folder_spec["candidate_job_ids"],
            ingestor=ingestor,
        )
        w_res, ledger_row = await analyze_clip_with_retry(
            auditor,
            label=f"{job_id}:{vdict['filename']}",
            audit_id=job_id,
            folder_id=folder_id,
            segment=seg,
            prompt_cfg=prompt_cfg,
            prior_carryover_summary=carryover_summary,
            evidence_dir=None,
        )
        carryover_summary = w_res.carryover_state_summary
        checked_row = None
        if second_check_model(prompt_cfg):
            # Same second check as production, so its prompt can be tuned against the golden set.
            checked = await second_checker.check_video(
                audit_id=job_id,
                folder_id=folder_id,
                video_filename=vdict["filename"],
                findings=w_res.findings,
                slices={
                    seg.segment_index: SliceRef(
                        uri=seg.gcs_uri or "",
                        start_sec=float(seg.start_offset_sec),
                        duration_sec=float(seg.end_offset_sec - seg.start_offset_sec),
                        wall_clock_start=w_res.calibrated_wall_clock_start,
                    )
                },
                face_contacts={seg.segment_index: getattr(w_res, "face_contacts", None) or []},
                prompt_cfg=prompt_cfg,
            )
            folded = consolidate_intra_video_findings(checked.findings, rule_merge_window_map(prompt_cfg.rules))
            w_res = w_res.model_copy(update={"findings": folded})
            checked_row = checked.ledger_row
        window_results.append(w_res)
        all_findings.extend(w_res.findings)
        token_ledger.append(ledger_row)
        if checked_row is not None:
            token_ledger.append(checked_row)
        # Same shape as production SegmentCheckpoint (jobs.py), which is what the r00 baseline runs
        # were scored on: per-segment findings, keyed "<file_id>:<segment_index>".
        ckpt_key = f"{vdict['file_id']}:{seg.segment_index}"
        completed_segments[ckpt_key] = {
            "file_id": vdict["file_id"],
            "filename": vdict["filename"],
            "segment_index": seg.segment_index,
            "carryover_state_summary": w_res.carryover_state_summary,
            "findings": [f.model_dump(mode="json") for f in w_res.findings],
            "ledger_row": ledger_row.model_dump(mode="json"),
            "second_check_ledger_row": checked_row.model_dump(mode="json") if checked_row else None,
        }
        if ckpt is not None:
            await asyncio.to_thread(ckpt.put, baseline_jid, file_id, {
                "ckpt_key": ckpt_key,
                "segment": completed_segments[ckpt_key],
                "window_result": w_res.model_dump(mode="json"),
                "ledger_row": ledger_row.model_dump(mode="json"),
            })

    deduped = deduplicate_overlapping_findings(all_findings, overlap_window_sec=60.0)
    logger.info(
        "[%s] Completed folder %s: raw_findings=%d, deduped_findings=%d",
        job_id,
        folder_id,
        len(all_findings),
        len(deduped),
    )

    return {
        "job_id": job_id,
        "baseline_job_id": baseline_jid,
        "folder_id": folder_id,
        "state": "completed",
        "preflight": folder_spec["preflight"],
        "prompt_config": prompt_cfg.model_dump(mode="json"),
        # Scored input (score_run.flatten_findings reads completed_segments, like the r00 baseline).
        "completed_segments": completed_segments,
        # Cross-slice dedup view, kept for diagnostics only; not scored.
        "deduped_findings": [f.model_dump(mode="json") for f in deduped],
        "window_results": [w.model_dump(mode="json") for w in window_results],
        "token_ledger": [t.model_dump(mode="json") for t in token_ledger],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def upload_directory_to_gcs(bucket_name: str, project_id: str, local_dir: Path, gcs_prefix: str) -> None:
    client = get_gcs_storage_client(project=project_id)
    bucket = client.bucket(bucket_name)
    for path in sorted(local_dir.rglob("*")):
        if path.is_file():
            rel = path.relative_to(local_dir).as_posix()
            blob_name = f"{gcs_prefix.rstrip('/')}/{rel}"
            bucket.blob(blob_name).upload_from_filename(str(path))
    logger.info("Synced %s -> gs://%s/%s/", local_dir, bucket_name, gcs_prefix.rstrip("/"))


async def run_round_async(args: argparse.Namespace) -> int:
    # Ensure agentic media processing is strictly enabled by default
    cfg = AuditConfig()
    # cctv_audit.gcp builds its Gemini client from the import-time `config` singleton; refuse to run
    # if that singleton and this run's config disagree (e.g. project fell back to a code default).
    if (config.gcp_project, config.staging_bucket) != (cfg.gcp_project, cfg.staging_bucket):
        raise RuntimeError(
            f"cctv_audit.config was built with project={config.gcp_project!r}, "
            f"bucket={config.staging_bucket!r} but this run resolved project={cfg.gcp_project!r}, "
            f"bucket={cfg.staging_bucket!r}; set GCP_PROJECT / STAGING_BUCKET in the environment."
        )
    if not cfg.gcp_project:
        raise RuntimeError("GCP_PROJECT is not set; refusing to fall back to the code default project.")
    logger.info("Config: project=%s bucket=%s media=%s", cfg.gcp_project, cfg.staging_bucket,
                cfg.video_media_processing)

    round_dir = args.rounds_dir / args.round
    if not round_dir.exists():
        raise FileNotFoundError(f"Round snapshot directory not found: {round_dir}")

    manifest = json.loads((round_dir / "manifest.json").read_text(encoding="utf-8"))
    system_instruction = (round_dir / "system_instruction.md").read_text(encoding="utf-8")
    layer2_rules = deserialize_rules_json(
        json.loads((round_dir / "layer2_rules.json").read_text(encoding="utf-8"))
    )
    sheet_rows = json.loads((round_dir / "sheet_rows.json").read_text(encoding="utf-8"))
    scan_targets, _ = load_rules_from_yaml()

    run_id = args.run_id or f"{args.round}_{datetime.now(timezone.utc).strftime('%m%d_%H%M')}"
    logger.info("Starting Step 2 GCP Round evaluation: round=%s, run_id=%s", args.round, run_id)

    if args.sync_sop_tab or manifest.get("mutated_layer") == "layer2":
        try:
            await asyncio.to_thread(
                archive_sop_tab_to_master_sheet,
                cfg.master_prompt_sheet_id,
                str(manifest["sop_tab_name"]),
                sheet_rows,
            )
        except Exception as exc:
            logger.warning("SOP Sheet tab archive warning (non-fatal for eval run): %s", exc)

    sheet_client = GoogleSheetsConfigClient()
    pm = PromptManager(sheet_client=sheet_client)
    active_base_cfg = await pm.load_active_config(cfg.master_prompt_sheet_id)
    logger.info(
        "Resolved live Vertex AI model via Tab 0 / PromptManager: active=%s, fallback=%s",
        active_base_cfg.active_model_version,
        active_base_cfg.fallback_model_version,
    )

    prompt_cfg = PromptModelConfig(
        active_prompt_version=str(manifest["sop_tab_name"]),
        active_model_version=active_base_cfg.active_model_version,
        fallback_model_version=active_base_cfg.fallback_model_version,
        model_fallback_warning=active_base_cfg.model_fallback_warning,
        visual_scan_targets=scan_targets,
        rules=layer2_rules,
        system_instruction=system_instruction,
    )

    auditor = AgenticAuditor(gemini_concurrency=cfg.gemini_concurrency)
    try:
        gateway = GoogleWorkspaceGateway()
        ingestor: VideoIngestor | None = VideoIngestor(drive_reader=gateway)
    except Exception as exc:
        logger.warning("Drive ingestor init skipped (%s); relying on cached GCS slices.", exc)
        ingestor = None

    preloaded = getattr(args, "preloaded_golden", None)
    if preloaded is not None:
        _, golden = preloaded
    else:
        kind, ref = resolve_golden_source(args.golden, getattr(args, "golden_sheet_id", None), env={})
        _, golden = load_golden_source(kind, ref, args.results_dir / f".golden_{run_id}")
    # Traceability: the exact golden this run is scored on travels with its results (uploaded to GCS).
    golden_local = golden.write_snapshot(args.results_dir / run_id / "golden_snapshot")
    folder_specs = folder_specs_from_golden(golden)
    logger.info("Golden set %s: %d items / %d parts, %d folders / %d clips (%s)", golden.version,
                golden.item_count, golden.part_count, len(folder_specs),
                sum(len(s["videos"]) for s in folder_specs), golden.source)
    sem = asyncio.Semaphore(max(1, int(args.folder_concurrency)))

    ckpt = ClipCheckpointStore(
        run_id=run_id,
        bucket_name=cfg.staging_bucket,
        project=cfg.gcp_project,
        local_dir=args.ckpt_local_dir,
    )

    async def _run_guarded(spec: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            return await evaluate_single_folder(
                folder_spec=spec,
                run_id=run_id,
                cfg=cfg,
                auditor=auditor,
                prompt_cfg=prompt_cfg,
                ingestor=ingestor,
                ckpt=ckpt,
            )

    job_docs = await asyncio.gather(*[_run_guarded(spec) for spec in folder_specs])

    run_data_dir = THIS_DIR / "data" / "runs" / run_id
    run_data_dir.mkdir(parents=True, exist_ok=True)
    for doc in job_docs:
        out_file = run_data_dir / f"job_{doc['baseline_job_id']}.json"
        out_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(
            "Wrote %s (%d findings)",
            out_file,
            sum(len(c["findings"]) for c in doc["completed_segments"].values()),
        )

    # Score run with Vertex AI GenAI Eval SDK LLM Judge (score_run.py)
    logger.info("Scoring run %s against golden dataset %s...", run_id, args.golden)
    score_doc = await asyncio.to_thread(
        score_run,
        run_dir=run_data_dir,
        golden_path=golden_local,
        project=cfg.gcp_project,
        run_label=run_id,
        judge_model=args.judge_model,
    )
    sdk_res = score_doc.pop("_sdk_result", None)
    if golden.origin:
        score_doc.setdefault("golden", {}).update(golden_source=golden.source, golden_origin=dict(golden.origin))
    score_md = render_markdown(run_id, score_doc)

    res_dir = args.results_dir / run_id
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "score.json").write_text(
        json.dumps(score_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (res_dir / "score.md").write_text(score_md, encoding="utf-8")
    if sdk_res is not None:
        (res_dir / "sdk_eval_result.json").write_text(
            sdk_res.model_dump_json(fallback=str), encoding="utf-8"
        )

    loop_state = record_round_run(
        rounds_dir=args.rounds_dir,
        round_id=args.round,
        run_id=run_id,
        score_doc=score_doc,
        score_md=score_md,
    )

    updated_manifest = json.loads((round_dir / "manifest.json").read_text(encoding="utf-8"))
    # The mode the model actually ran in: a model that rejected agentic video fell back to static
    # inside `AgenticAuditor.analyze_segment`, and the history / round averages / Sheet report
    # must say so, or two runs of different modes would be compared as equals.
    media_mode = effective_media_mode(str(prompt_cfg.active_model_version), cfg.video_media_processing)
    mon_record = build_eval_monitoring_record(
        project_id=cfg.gcp_project,
        round_id=args.round,
        run_id=run_id,
        model_version=str(prompt_cfg.active_model_version),
        sop_version=str(prompt_cfg.active_prompt_version),
        media_mode=media_mode,
        score_doc=score_doc,
        job_docs=job_docs,
        round_manifest=updated_manifest,
    )
    (res_dir / "monitoring_record.json").write_text(
        json.dumps(mon_record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    history_jsonl = args.rounds_dir / "eval_history.jsonl"
    persistent_bucket = resolve_eval_persistent_bucket(cfg)
    if not args.skip_gcs_sync:
        await asyncio.to_thread(
            sync_eval_history_from_gcs,
            bucket_name=persistent_bucket,
            project_id=cfg.gcp_project,
            history_jsonl=history_jsonl,
            fallback_bucket=cfg.staging_bucket,
        )
    append_eval_history_jsonl(mon_record, history_jsonl)
    write_round_averages_jsonl(
        history_jsonl,
        args.rounds_dir / "eval_round_averages.jsonl",
    )
    # Per-run Google Sheet report (single source of truth for the numbers: this run's score.json +
    # eval_history.jsonl). Never fails the run: model/judge money is already spent and the results
    # are on disk / GCS; a failure is logged at ERROR and printed next to the LOOP STATUS line.
    sheet_report_line = "Sheet report: skipped (--skip-sheet-report)"
    if not getattr(args, "skip_sheet_report", False):
        golden_rows_for_sheet = golden.items
        sheet_outcome = await asyncio.to_thread(
            publish_run_sheet_report_safely,
            history_path=history_jsonl,
            score_doc=score_doc,
            run_record=mon_record,
            golden_items=golden_rows_for_sheet,
            res_dir=res_dir,
        )
        sheet_report_line = sheet_outcome.status_line

    if not args.skip_gcs_sync:
        gcs_prefix = f"eval/rounds/{args.round}"
        await asyncio.to_thread(
            upload_directory_to_gcs,
            cfg.staging_bucket,
            cfg.gcp_project,
            round_dir,
            gcs_prefix,
        )
        await asyncio.to_thread(
            upload_directory_to_gcs,
            cfg.staging_bucket,
            cfg.gcp_project,
            run_data_dir,
            f"eval/runs/{run_id}",
        )
        await asyncio.to_thread(
            upload_directory_to_gcs,
            cfg.staging_bucket,
            cfg.gcp_project,
            res_dir,
            f"eval/results/{run_id}",
        )
        st_client = get_gcs_storage_client(project=cfg.gcp_project)
        for target_bkt in dict.fromkeys([b for b in (persistent_bucket, cfg.staging_bucket) if b]):
            bucket = st_client.bucket(target_bkt)
            for fname in ("ledger.json", "ledger.md", "eval_history.jsonl", "eval_round_averages.jsonl"):
                fpath = args.rounds_dir / fname
                if fpath.exists():
                    bucket.blob(f"eval/rounds/{fname}").upload_from_filename(str(fpath))

    print(score_md)
    print("\n=== LOOP STATUS ===")
    print(
        f"Status: {loop_state['status']} | Best Round: {loop_state['best_round_id']} | "
        f"Action: {loop_state['recommended_action']}"
    )
    print(sheet_report_line)
    return 0


async def run_sheet_triggered_eval(
    *,
    eval_id: str,
    eval_name: str,
    prompt_tab_name: str,
    model_version: str,
    golden_source_id: str,
    golden_videos_folder_id: str = "",
    results_folder_id: str = "",
    supervisor_email: str = "",
    eval_task_id: str = "",
    master_sheet_id: str = "",
    folder_concurrency: int = 2,
    judge_model: str | None = None,
    rounds_dir: Path = DEFAULT_ROUNDS_DIR,
    results_dir: Path = DEFAULT_RESULTS_DIR,
    skip_gcs_sync: bool = False,
) -> dict[str, Any]:
    """Executes a customer zero-code golden-set evaluation triggered from `Tab3_黄金集评测工作台`.

    - Loads `PromptModelConfig` directly from `prompt_tab_name` + `model_version` on the Master Sheet
      (without mutating `Tab0_版本总控与回滚开关`).
    - Evaluates all folders/clips in `golden_source_id` (`gs://...jsonl` or Google Sheet ID) with
      zero side-effects on the source video Drive folders (no `📊 AI稽核报告与Token账单` or 20s clips
      written into the source video folders).
    - Syncs `eval_history.jsonl` from the persistent GCS bucket (`workspace_bucket` via `gcs_sop_uri`,
      fallback `staging_bucket`), appends the new run, generates the 5-tab Google Sheet report in
      `results_folder_id`, uploads history & artifacts back to GCS, and returns the summary dict.
    """
    cfg = AuditConfig()
    if not cfg.gcp_project:
        raise RuntimeError("GCP_PROJECT is not set; cannot execute sheet-triggered evaluation.")

    effective_sheet_id = master_sheet_id or cfg.master_prompt_sheet_id
    sheet_client = GoogleSheetsConfigClient()
    pm = PromptManager(sheet_client=sheet_client)
    prompt_cfg = await pm.load_config_for_tab(
        prompt_tab_name=prompt_tab_name,
        model_version=model_version,
        sheet_id=effective_sheet_id,
        probe_model=not bool(str(model_version or "").strip()),
    )

    safe_eval = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in eval_id)[:24] or "eval"
    round_id = safe_eval.lower()
    run_id = eval_task_id or f"{round_id}_{datetime.now(timezone.utc).strftime('%m%d_%H%M%S')}"
    effective_folder_id = (
        str(results_folder_id or "").strip()
        or os.environ.get("EVAL_RESULTS_FOLDER_ID", "").strip()
    )

    kind = "file" if str(golden_source_id).strip().startswith("gs://") else "sheet"
    tmp_golden_dir = results_dir / f".golden_{run_id}"
    _, golden = await asyncio.to_thread(
        load_golden_source,
        kind,
        str(golden_source_id).strip(),
        tmp_golden_dir,
        golden_videos_folder_id=str(golden_videos_folder_id or "").strip(),
    )
    res_dir = results_dir / run_id
    res_dir.mkdir(parents=True, exist_ok=True)
    golden_local = golden.write_snapshot(res_dir / "golden_snapshot")
    folder_specs = folder_specs_from_golden(golden)

    auditor = AgenticAuditor(gemini_concurrency=cfg.gemini_concurrency)
    try:
        gateway = GoogleWorkspaceGateway()
        ingestor: VideoIngestor | None = VideoIngestor(drive_reader=gateway)
    except Exception as exc:
        logger.warning("Drive ingestor init skipped (%s); relying on cached GCS slices.", exc)
        ingestor = None

    shared_ckpt_prefix = build_shared_ckpt_prefix(
        eval_id=eval_id,
        prompt_tab_name=str(prompt_cfg.active_prompt_version),
        model_version=str(prompt_cfg.active_model_version),
        golden_version=str(
            getattr(golden, "version", "")
            or getattr(golden, "source", "")
            or golden_source_id
        ),
        system_instruction=str(getattr(prompt_cfg, "system_instruction", "") or ""),
        runtime_signature=(
            f"mode={effective_media_mode(str(prompt_cfg.active_model_version), cfg.video_media_processing)}"
            f"|step1_thinking=dynamic|retry_budget={AGENTIC_TIMEOUT_RETRY_THINKING_BUDGET}"
        ),
    )
    ckpt = ClipCheckpointStore(
        run_id=run_id,
        bucket_name=cfg.staging_bucket,
        project=cfg.gcp_project,
        local_dir=results_dir / f".ckpt_{run_id}" if skip_gcs_sync else None,
        shared_prefix=shared_ckpt_prefix,
    )
    sem = asyncio.Semaphore(max(1, int(folder_concurrency)))

    async def _run_guarded(spec: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            return await evaluate_single_folder(
                folder_spec=spec,
                run_id=run_id,
                cfg=cfg,
                auditor=auditor,
                prompt_cfg=prompt_cfg,
                ingestor=ingestor,
                ckpt=ckpt,
            )

    job_docs = await asyncio.gather(*[_run_guarded(spec) for spec in folder_specs])
    run_data_dir = THIS_DIR / "data" / "runs" / run_id
    run_data_dir.mkdir(parents=True, exist_ok=True)
    for doc in job_docs:
        out_file = run_data_dir / f"job_{doc['baseline_job_id']}.json"
        out_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    score_doc = await asyncio.to_thread(
        score_run,
        run_dir=run_data_dir,
        golden_path=golden_local,
        project=cfg.gcp_project,
        run_label=run_id,
        judge_model=judge_model,
        judge_template=(getattr(prompt_cfg, "prompt_pack", None) or bundled_pack()).text(EVAL_JUDGE),
    )
    score_doc.pop("_sdk_result", None)
    if golden.origin:
        score_doc.setdefault("golden", {}).update(
            golden_source=golden.source,
            golden_origin=dict(golden.origin),
        )
    score_md = render_markdown(run_id, score_doc)
    (res_dir / "score.json").write_text(
        json.dumps(score_doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (res_dir / "score.md").write_text(score_md, encoding="utf-8")

    round_manifest = {
        "round_id": round_id,
        "eval_id": eval_id,
        "eval_name": eval_name,
        "sop_tab_name": prompt_cfg.active_prompt_version,
        "hypothesis": f"Sheet Workbench Evaluation: {eval_name} ({eval_id})",
    }
    # Effective, not configured: see `run_round_async` (a model that rejected agentic video is
    # recorded as `static`). Tab3 model comparisons read this column.
    media_mode = effective_media_mode(str(prompt_cfg.active_model_version), cfg.video_media_processing)
    mon_record = build_eval_monitoring_record(
        project_id=cfg.gcp_project,
        round_id=round_id,
        run_id=run_id,
        model_version=str(prompt_cfg.active_model_version),
        sop_version=str(prompt_cfg.active_prompt_version),
        media_mode=media_mode,
        score_doc=score_doc,
        job_docs=job_docs,
        round_manifest=round_manifest,
    )
    (res_dir / "monitoring_record.json").write_text(
        json.dumps(mon_record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    rounds_dir.mkdir(parents=True, exist_ok=True)
    history_jsonl = rounds_dir / "eval_history.jsonl"
    persistent_bucket = resolve_eval_persistent_bucket(cfg)
    if not skip_gcs_sync:
        await asyncio.to_thread(
            sync_eval_history_from_gcs,
            bucket_name=persistent_bucket,
            project_id=cfg.gcp_project,
            history_jsonl=history_jsonl,
            fallback_bucket=cfg.staging_bucket,
        )
    append_eval_history_jsonl(mon_record, history_jsonl)
    write_round_averages_jsonl(history_jsonl, rounds_dir / "eval_round_averages.jsonl")

    sheet_outcome = await asyncio.to_thread(
        publish_run_sheet_report_safely,
        history_path=history_jsonl,
        score_doc=score_doc,
        run_record=mon_record,
        golden_items=golden.items,
        res_dir=res_dir,
        folder_id=effective_folder_id,
    )

    if not skip_gcs_sync:
        await asyncio.to_thread(
            upload_directory_to_gcs,
            cfg.staging_bucket,
            cfg.gcp_project,
            run_data_dir,
            f"eval/runs/{run_id}",
        )
        await asyncio.to_thread(
            upload_directory_to_gcs,
            cfg.staging_bucket,
            cfg.gcp_project,
            res_dir,
            f"eval/results/{run_id}",
        )
        st_client = get_gcs_storage_client(project=cfg.gcp_project)
        for target_bkt in dict.fromkeys([b for b in (persistent_bucket, cfg.staging_bucket) if b]):
            bucket = st_client.bucket(target_bkt)
            for fname in ("eval_history.jsonl", "eval_round_averages.jsonl"):
                fpath = rounds_dir / fname
                if fpath.exists():
                    bucket.blob(f"eval/rounds/{fname}").upload_from_filename(str(fpath))

    m = mon_record.get("metrics") or mon_record
    return {
        "eval_id": eval_id,
        "eval_name": eval_name,
        "round_id": round_id,
        "run_id": run_id,
        "prompt_tab_name": str(prompt_cfg.active_prompt_version),
        "model_version": str(prompt_cfg.active_model_version),
        "media_mode": media_mode,
        "overall_recall": float(m.get("overall_recall", 0.0)),
        "lenient_recall": float(m.get("lenient_recall", m.get("overall_recall", 0.0))),
        "confirmed_only_recall": float(m.get("confirmed_only_recall", m.get("overall_recall", 0.0))),
        "holdout_recall": float(m.get("holdout_recall", 0.0)),
        "holdout_lenient_recall": float(m.get("holdout_lenient_recall", m.get("holdout_recall", 0.0))),
        "dev_recall": float(m.get("dev_recall", 0.0)),
        "dev_lenient_recall": float(m.get("dev_lenient_recall", m.get("dev_recall", 0.0))),
        "findings_per_clip": float(m.get("findings_per_clip", 0.0)),
        "hit_rate": float(m.get("hit_rate", 0.0)),
        "guardrails_passed": bool(m.get("guardrails_passed", False)),
        "total_cost_usd": float(m.get("total_cost_usd", 0.0)),
        "total_tokens": int(m.get("total_token_count", m.get("total_tokens", 0))),
        "spreadsheet_url": sheet_outcome.spreadsheet_url,
        "spreadsheet_id": sheet_outcome.spreadsheet_id,
        "sheet_error": sheet_outcome.error,
        "sheet_status_line": sheet_outcome.status_line,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run and score a Chagee CCTV prompt-tuning round on GCP")
    parser.add_argument("--round", required=True, help="Round ID to execute (e.g. r01)")
    parser.add_argument("--run-id", default=None, help="Optional explicit run ID (default: <round>_<MMDD_HHMM>)")
    parser.add_argument("--rounds-dir", type=Path, default=DEFAULT_ROUNDS_DIR)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    parser.add_argument("--golden", default=None,
                        help="Golden JSONL, local path or gs:// (default: env EVAL_GOLDEN_URI, else the repo copy); "
                             "its <stem>.manifest.json sidecar is read from the same place")
    parser.add_argument("--golden-sheet-id", default=None,
                        help="Customer label Sheet with a 测评配置 tab (default: env EVAL_GOLDEN_SHEET_ID); "
                             "mutually exclusive with --golden / EVAL_GOLDEN_URI")
    parser.add_argument("--judge-model", default=None, help="Optional judge model override (default: newest Pro)")
    parser.add_argument("--folder-concurrency", type=int, default=2, help="Max concurrent folders (default: 2)")
    parser.add_argument("--sync-sop-tab", action="store_true", help="Archive Prompt_v2.6_rNN tab to Master SOP Sheet")
    parser.add_argument("--skip-gcs-sync", action="store_true", help="Skip uploading round results to GCS")
    parser.add_argument("--skip-sheet-report", action="store_true",
                        help="Do not create the per-run Google Sheet report (folder: env EVAL_RESULTS_FOLDER_ID)")
    parser.add_argument("--ckpt-local-dir", type=Path, default=None,
                        help="Keep per-clip checkpoints in this local dir instead of GCS (tests/local runs)")
    args = parser.parse_args(argv)
    # Golden first: no model / judge / Drive call happens before the ruler is known to be loadable.
    ref = str(args.golden or args.golden_sheet_id or "")
    try:
        kind, ref = resolve_golden_source(args.golden, args.golden_sheet_id)
        args.preloaded_golden = load_golden_source(kind, ref, Path(tempfile.mkdtemp(prefix="golden_")))
    except Exception as exc:  # noqa: BLE001 - any failure here is reported before spend, without traceback
        print(golden_setup_message(ref or str(DEFAULT_GOLDEN_PATH), exc), file=sys.stderr)
        return 2
    return asyncio.run(run_round_async(args))


def golden_setup_message(golden_uri: str, exc: BaseException) -> str:
    """Operator-facing explanation when the golden set is missing or malformed (printed, no traceback)."""
    return (
        f"无法加载黄金集（标准答案）：{golden_uri}\n  原因：{type(exc).__name__}: {exc}\n"
        "  请任选其一：\n"
        "  - 客户标注表：Terraform 设置 eval_golden_sheet_id = \"<标注表 ID>\"（表里需要「测评配置」页，"
        "Workspace 身份对表格和视频文件夹至少有查看权限），Cloud Build 传 _GOLDEN_SHEET_ID；"
        "先用 python -m eval.golden_sheet check --sheet-id <ID> 自检\n"
        "  - Terraform：在 <env>.tfvars 设置 eval_golden_uri = \"gs://<私有桶>/<路径>/<name>.jsonl\"，"
        "apply 后 Cloud Build 传 _GOLDEN_URI=$(terraform output -raw eval_golden_uri)\n"
        "  - 本地：python eval/run_gcp_round.py --golden <路径或 gs://...> ...\n"
        "  黄金集与可选的 <name>.manifest.json 格式见 eval/data/README.md。本次未调用任何模型，没有产生费用。"
    )



if __name__ == "__main__":
    sys.exit(main())
