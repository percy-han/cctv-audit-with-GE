"""M5 (design §5.5): `JobState.QUEUED` fenced concurrency queue, active-batch reconciler, 2,500-job summary
isolation and the 60-store portal (Tab2 Col J, fencing tokens, Cloud Run retry takeover, fair backfill)."""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from cctv_audit import portal
from cctv_audit import portal_auth
from cctv_audit import prompt_manager as pm
from cctv_audit import scheduled_auditor as sa
from cctv_audit.agentic_auditor import TokenLedgerRow
from cctv_audit.audit_service import AuditService
from cctv_audit.config import config
from cctv_audit.jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from cctv_audit.prompt_manager import PromptModelConfig
from cctv_audit.workspace_reporter import WorkspaceReporter

USER = "sup@chagee.com"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _service(tmp_path: Path) -> AuditService:
    return AuditService(
        job_store=UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket=""),
        reporter=WorkspaceReporter(gateway=None, enable_notification=False),
    )


async def _seed_queued_batch(
    svc: AuditService,
    state_store: sa.ScheduledStateStore,
    *,
    batch_id: str,
    stores: int,
    cap: int,
    created_at: float = 1_795_000_000.0,
    rule_id: str = "RULE-Q",
) -> List[AuditJob]:
    jobs: List[AuditJob] = []
    tasks: Dict[str, sa.ScheduledStoreTask] = {}
    for i in range(stores):
        job = await svc.jobs.save(
            AuditJob(
                job_id=f"{batch_id[-3:]}{i:03d}",
                user_id=USER,
                folder_id=f"gs://bkt/{batch_id}/s{i:02d}",
                folder_name=f"{batch_id}_Store_{i:02d}",
                state=JobState.QUEUED,
                batch_id=batch_id,
                rule_id=rule_id,
                execution_backend="cloud_run_job",
            )
        )
        jobs.append(job)
        tasks[job.job_id] = sa.ScheduledStoreTask(
            job_id=job.job_id,
            user_id=USER,
            folder_id=job.folder_id,
            folder_name=job.folder_name,
            video_count=1,
            state="QUEUED",
        )
    rec = sa.ScheduledBatchRecord(
        batch_id=batch_id,
        rule_id=rule_id,
        rule_name=f"Rule {batch_id}",
        row_index=2,
        root_folder_id="gs://bkt",
        root_folder_url="gs://bkt",
        supervisor_email=USER,
        local_date="2026-11-24",
        created_at=created_at,
        store_tasks=tasks,
        max_concurrent_stores=cap,
        effective_concurrent_stores=cap,
    )
    state_store.write_text_cas(state_store.batch_key(batch_id), rec.model_dump_json(), if_generation_match=0)
    state_store.write_text_cas(state_store.active_batch_key(batch_id), json.dumps({"batch_id": batch_id}))
    return jobs


def _batch(state_store: sa.ScheduledStateStore, batch_id: str) -> sa.ScheduledBatchRecord:
    raw, _ = state_store.read_text_with_generation(state_store.batch_key(batch_id))
    return sa.ScheduledBatchRecord.model_validate_json(raw or "")


def _pool(state_store: sa.ScheduledStateStore) -> sa.ActiveConcurrencyLeasePool:
    raw, _ = state_store.read_text_with_generation(sa.ACTIVE_SLOTS_KEY)
    return sa.ActiveConcurrencyLeasePool.model_validate_json(raw) if raw else sa.ActiveConcurrencyLeasePool()


# ---------------------------------------------------------------------------
# 1. Tab2 Col J: 10-column in-place migration + 1..50 validation
# ---------------------------------------------------------------------------


def test_tab2_10col_migration_with_blank_rows_never_shifts_col_j_and_enforces_1_to_50() -> None:
    assert pm.SCHEDULED_RULE_HEADERS[-1] == "Max_Concurrent_Stores" and len(pm.SCHEDULED_RULE_HEADERS) == 10
    legacy = [
        list(pm.LEGACY_UTC_SCHEDULED_RULE_HEADERS) + ["Max_Concurrent_Stores"],
        ["R-A", "A", "https://drive.google.com/drive/folders/fa", "02", "00", "1", "a@chagee.com", "ENABLED", "", "7"],
        [],  # blank row in the middle must keep its row number
        ["R-B", "B", "https://drive.google.com/drive/folders/fb", "03", "15", "1", "b@chagee.com", "PAUSED", "", "33"],
    ]
    changed, rows = pm.migrate_tab2_rows_to_utc_schema(legacy)
    assert changed is True
    assert rows[0] == list(pm.SCHEDULED_RULE_HEADERS)
    assert len(rows) == 4 and rows[2] == [""] * 10
    assert rows[1][0] == "R-A" and rows[1][9] == "7"
    assert rows[3][0] == "R-B" and rows[3][9] == "33"
    assert all(len(r) == 10 for r in rows)

    # Current 9-column SGT header: header gains Col J, every data row keeps its column and row number.
    nine = [
        list(pm.SCHEDULED_RULE_HEADERS[:9]),
        ["R-1", "N", "https://drive.google.com/drive/folders/f1", "02", "00", "1", "a@chagee.com", "ENABLED", "✅ ok"],
        [""] * 9,
        ["R-2", "S", "https://drive.google.com/drive/folders/f2", "03", "30", "1", "b@chagee.com", "PAUSED", ""],
    ]
    changed9, rows9 = pm.migrate_tab2_rows_to_utc_schema(nine)
    assert changed9 is True and rows9[0] == list(pm.SCHEDULED_RULE_HEADERS)
    assert rows9[1][:9] == nine[1] and rows9[3][:9] == nine[3] and rows9[2] == [""] * 10
    assert pm.migrate_tab2_rows_to_utc_schema(rows9) == (False, rows9)

    def _row(rid: str, col_j: str) -> List[str]:
        return [rid, rid, "https://drive.google.com/drive/folders/fx", "02", "00", "1", "s@chagee.com", "ENABLED", "", col_j]

    rules, errors = pm.parse_scheduled_rules_with_diagnostics(
        [list(pm.SCHEDULED_RULE_HEADERS), _row("OK1", "1"), _row("OK50", "50"), _row("BLANK", ""),
         _row("ZERO", "0"), _row("OVER", "51"), _row("ABC", "abc"), _row("FRAC", "2.5")]
    )
    assert {r.rule_id: r.max_concurrent_stores for r in rules} == {"OK1": 1, "OK50": 50, "BLANK": 10}
    assert {e.rule_id for e in errors} == {"ZERO", "OVER", "ABC", "FRAC"}
    assert all("Column J" in e.error_message for e in errors)

    meta = {"sheets": [{"properties": {"title": pm.TAB2_SCHEDULED_TITLE, "sheetId": 30}}]}
    reqs = pm.build_master_sheet_validation_requests(meta)
    col_j = [
        r for r in reqs
        if r.get("setDataValidation", {}).get("range", {}).get("startColumnIndex") == 9
    ]
    assert len(col_j) == 1
    cond = col_j[0]["setDataValidation"]["rule"]["condition"]
    assert cond["type"] == "NUMBER_BETWEEN" and [v["userEnteredValue"] for v in cond["values"]] == ["1", "50"]

    # Over the deployment cap (default 20): clamped at run time with an explicit note.
    rule = pm.ScheduledAuditRule(
        row_index=2, rule_id="R", root_folder_url="x", root_folder_id="x", supervisor_email=USER,
        max_concurrent_stores=45,
    )
    assert sa.ScheduledAuditEngine.effective_concurrency(rule) == (45, 20, "(clamped to global limit 20)")


# ---------------------------------------------------------------------------
# 2. Uncertain `:run` -> paginated executions.list -> AuditJob -> Batch -> Slot rollback; late token exits 0
# ---------------------------------------------------------------------------


def test_uncertain_run_timeout_paginated_executions_match_rollback_order_and_late_token_container_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        jobs = await _seed_queued_batch(svc, state_store, batch_id="b_unc", stores=1, cap=1)
        engine = sa.ScheduledAuditEngine(audit_service=svc, state_store=state_store)

        async def _uncertain(job: AuditJob, tok: str) -> str:
            return "uncertain"

        monkeypatch.setattr(engine, "_invoke_dispatcher", _uncertain)
        assert await engine._fill_slots() == 1
        task = _batch(state_store, "b_unc").store_tasks[jobs[0].job_id]
        old_tok = task.dispatch_token
        assert task.state == "DISPATCHING" and task.dispatch_uncertain is True and old_tok.startswith("dt_")
        job_mid = await svc.jobs.get(USER, jobs[0].job_id)
        assert job_mid.state == JobState.QUEUED and job_mid.pending_dispatch_token == old_tok

        # Under 300s the reconciler never touches the uncertain dispatch.
        monkeypatch.setattr(engine, "_fill_slots", lambda **kw: asyncio.sleep(0, result=0))
        await engine.drain_queued_batches()
        assert _batch(state_store, "b_unc").store_tasks[jobs[0].job_id].state == "DISPATCHING"

        # >300s and no live execution: fixed rollback order AuditJob -> Batch -> Slot.
        order: List[str] = []
        real_job_cas, real_batch_cas, real_release = engine._job_cas, engine._batch_cas, engine._release_lease

        async def _job_cas(*a: Any, **kw: Any) -> Any:
            order.append("job")
            return await real_job_cas(*a, **kw)

        async def _batch_cas(*a: Any, **kw: Any) -> Any:
            order.append("batch")
            return await real_batch_cas(*a, **kw)

        async def _release(*a: Any, **kw: Any) -> Any:
            order.append("slot")
            return await real_release(*a, **kw)

        monkeypatch.setattr(engine, "_job_cas", _job_cas)
        monkeypatch.setattr(engine, "_batch_cas", _batch_cas)
        monkeypatch.setattr(engine, "_release_lease", _release)
        monkeypatch.setattr(engine, "_has_live_execution_sync", lambda job_id, token="": False)
        await engine.drain_queued_batches(now_ts=time.time() + 400.0)
        assert order[:3] == ["job", "batch", "slot"]
        assert _batch(state_store, "b_unc").store_tasks[jobs[0].job_id].state == "QUEUED"
        assert jobs[0].job_id not in _pool(state_store).slots
        rolled = await svc.jobs.get(USER, jobs[0].job_id)
        assert rolled.state == JobState.QUEUED and rolled.pending_dispatch_token == ""

        # A container started by the late `:run` with the stale token exits 0 without running anything.
        ran: List[str] = []
        monkeypatch.setattr(svc, "_run_detached_audit", lambda *a, **kw: ran.append("run"))
        late = await engine.execute_scheduled_store_job(
            job_id=jobs[0].job_id, user_id=USER, batch_id="b_unc", dispatch_token=old_tok
        )
        assert late is not None and late.state == JobState.QUEUED and ran == []

    _run(_go())

    # Paginated executions.list: the matching unfinished execution sits on page 2.
    engine = sa.ScheduledAuditEngine(audit_service=SimpleNamespace(jobs=None), state_store=sa.ScheduledStateStore(memory_store={}))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(config, "cloud_run_job_name", "p-worker-job")
    monkeypatch.setattr(config, "gcp_project", "proj")
    monkeypatch.setattr(config, "gcp_location", "region-1")
    import google.auth

    monkeypatch.setattr(google.auth, "default", lambda *a, **kw: (SimpleNamespace(valid=True, token="t"), "proj"))
    pages = {
        "": {"executions": [{"completionTime": "x", "template": {"containers": [{"env": [{"name": "CCTV_AUDIT_JOB_ID", "value": "jX"}]}]}}],
             "nextPageToken": "p2"},
        "p2": {"executions": [{"template": {"containers": [{"env": [{"name": "CCTV_DISPATCH_TOKEN", "value": "dt_live"}]}]}}]},
    }
    seen_urls: List[str] = []

    def _urlopen(req: Any, *a: Any, **kw: Any) -> Any:
        url = req.full_url
        seen_urls.append(url)
        tok = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("pageToken", [""])[0]
        return io.BytesIO(json.dumps(pages[tok]).encode())

    class _Resp(io.BytesIO):
        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, *a, **kw: _Resp(_urlopen(req).getvalue()))
    assert engine._has_live_execution_sync("jX", "dt_live") is True
    assert len(seen_urls) == 2 and "pageSize=100" in seen_urls[0]
    seen_urls.clear()
    assert engine._has_live_execution_sync("jX", "dt_other") is False  # finished execution does not count


# ---------------------------------------------------------------------------
# 3. Same-execution Cloud Run retry attempt takes over immediately and finalizes once
# ---------------------------------------------------------------------------


def test_cloud_run_retry_attempt_1_takes_over_within_5s_calls_real_run_detached_audit_and_finalizes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        jobs = await _seed_queued_batch(svc, state_store, batch_id="b_rty", stores=1, cap=1)
        engine = sa.ScheduledAuditEngine(
            audit_service=svc, state_store=state_store, cloud_run_job_dispatcher=lambda j: None
        )
        await engine._fill_slots()
        tok = (await svc.jobs.get(USER, jobs[0].job_id)).pending_dispatch_token
        assert tok

        async def _cfg(*a: Any, **kw: Any) -> PromptModelConfig:
            return PromptModelConfig()

        monkeypatch.setattr(svc.prompt_manager, "load_active_config", _cfg)
        finalized: List[str] = []
        real_finalize = engine.finalize_store_in_batch

        async def _spy_finalize(b_id: str, finished: AuditJob) -> bool:
            finalized.append(finished.job_id)
            return await real_finalize(b_id, finished)

        monkeypatch.setattr(engine, "finalize_store_in_batch", _spy_finalize)
        real_detached = svc._run_detached_audit
        detached_calls: List[Tuple[str, int]] = []
        boom = {"armed": True}

        async def _detached(job: AuditJob, cfg: PromptModelConfig) -> None:
            detached_calls.append((job.active_execution, job.active_task_attempt))
            if boom["armed"]:
                boom["armed"] = False
                raise RuntimeError("SIGKILL-like transient crash in attempt 0")
            await real_detached(job, cfg)  # real pipeline (0 videos -> DONE)

        monkeypatch.setattr(svc, "_run_detached_audit", _detached)
        monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-E")
        monkeypatch.setenv("CCTV_JOB_MAX_RETRIES", "1")
        monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "0")
        monkeypatch.setenv("CCTV_DISPATCH_TOKEN", tok)
        first = await engine.execute_scheduled_store_job(job_id=jobs[0].job_id, user_id=USER, batch_id="b_rty")
        assert first.state == JobState.RUNNING and finalized == []
        assert first.active_execution == "exec-E" and first.active_task_attempt == 0

        # Another execution with a fresh heartbeat owner must exit 0 immediately.
        monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-F")
        other = await engine.execute_scheduled_store_job(job_id=jobs[0].job_id, user_id=USER, batch_id="b_rty")
        assert other.state == JobState.RUNNING and len(detached_calls) == 1

        # Attempt 1 of the SAME execution takes over at once (no 180s heartbeat wait) and finishes.
        monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-E")
        monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "1")
        t0 = time.monotonic()
        done = await engine.execute_scheduled_store_job(job_id=jobs[0].job_id, user_id=USER, batch_id="b_rty")
        assert time.monotonic() - t0 < 5.0
        assert detached_calls == [("exec-E", 0), ("exec-E", 1)]
        assert done is not None and done.state in (JobState.DONE, JobState.FAILED)
        assert finalized == [jobs[0].job_id]
        assert _batch(state_store, "b_rty").store_tasks[jobs[0].job_id].state in ("DONE", "FAILED")
        assert _pool(state_store).slots == {}

    _run(_go())


# ---------------------------------------------------------------------------
# 4. 65 historical batches + active index, fair cross-rule backfill, healthy 30m RUNNING lease kept
# ---------------------------------------------------------------------------


def test_65_historical_batches_active_index_fair_scheduling_and_30m_healthy_running_lease_never_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        for i in range(65):  # completed history (no active index) must never be scanned for backfill
            rec = sa.ScheduledBatchRecord(
                batch_id=f"hist_{i:03d}", rule_id="OLD", rule_name="old", row_index=2, root_folder_id="r",
                root_folder_url="r", supervisor_email=USER, local_date="2026-10-01",
                store_tasks={f"h{i}": sa.ScheduledStoreTask(job_id=f"h{i}", user_id=USER, folder_id="f",
                                                             folder_name="f", state="QUEUED")},
            )
            state_store.write_text_cas(state_store.batch_key(rec.batch_id), rec.model_dump_json(), if_generation_match=0)
        monkeypatch.setattr(config, "max_concurrent_scheduled_stores", 4)
        a_jobs = await _seed_queued_batch(svc, state_store, batch_id="b_a", stores=6, cap=4, created_at=100.0, rule_id="RA")
        b_jobs = await _seed_queued_batch(svc, state_store, batch_id="b_b", stores=6, cap=4, created_at=200.0, rule_id="RB")
        dispatched: List[str] = []
        engine = sa.ScheduledAuditEngine(
            audit_service=svc, state_store=state_store,
            cloud_run_job_dispatcher=lambda j: dispatched.append(j.batch_id),
        )
        assert await engine._fill_slots() == 4
        # Fair priority (in_flight / cap, created_at, batch_id): the two rules alternate.
        assert dispatched == ["b_a", "b_b", "b_a", "b_b"]
        assert all(not k.startswith("hist_") for k in _pool(state_store).slots)

        # One b_a store runs for 31 minutes with a healthy heartbeat: its lease survives every reconcile.
        pool = _pool(state_store)
        long_id = next(j for j, l in pool.slots.items() if l.batch_id == "b_a")
        long_job = await svc.jobs.get(USER, long_id)
        await svc.jobs.save(long_job.model_copy(update={"state": JobState.RUNNING, "pending_dispatch_token": "",
                                                        "active_dispatch_token": pool.slots[long_id].dispatch_token}))
        lease_doc = json.loads(state_store.read_text_with_generation(sa.ACTIVE_SLOTS_KEY)[0])
        lease_doc["slots"][long_id]["leased_at"] = time.time() - 31 * 60
        lease_doc["slots"][long_id]["state"] = "RUNNING"
        state_store.write_text_cas(sa.ACTIVE_SLOTS_KEY, json.dumps(lease_doc))

        def _mark_running(b: sa.ScheduledBatchRecord) -> Tuple[bool, None]:
            b.store_tasks[long_id] = b.store_tasks[long_id].model_copy(update={"state": "RUNNING"})
            return True, None

        await engine._batch_cas("b_a", _mark_running)
        report = await engine.drain_queued_batches()
        assert long_id in _pool(state_store).slots and long_id not in report["released"]
        assert report["dispatched"] == 0  # pool still full (4/4)

        # A b_b store finishes: its slot goes to the starving batch first (b_a has 2 in flight, b_b 1 after release).
        finished_id = next(j for j, l in _pool(state_store).slots.items() if l.batch_id == "b_b")
        done = (await svc.jobs.get(USER, finished_id)).model_copy(update={"state": JobState.DONE})
        await svc.jobs.save(done)
        await engine.finalize_store_in_batch("b_b", done)
        assert dispatched[-1] == "b_b" and len(dispatched) == 5
        assert len(_pool(state_store).slots) == 4
        assert {j.job_id for j in a_jobs} and {j.job_id for j in b_jobs}

    _run(_go())

    # list_keys over >1 GCS page: every page is fetched and the union reverse-sorted before [:limit].
    names = [f"batches/b_{i:05d}.json" for i in range(1500)]
    store = sa.ScheduledStateStore(gcs_bucket_name="hist-bkt")
    store._use_memory = False
    calls: List[str] = []

    def _req(method: str, url: str, **kw: Any) -> Tuple[int, bytes]:
        calls.append(url)
        tok = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("pageToken", ["0"])[0]
        start = int(tok)
        doc: Dict[str, Any] = {"items": [{"name": n} for n in names[start:start + 1000]]}
        if start + 1000 < len(names):
            doc["nextPageToken"] = str(start + 1000)
        return 200, json.dumps(doc).encode()

    store._request_gcs = _req  # type: ignore[assignment]
    newest = store.list_keys("batches/", limit=50)
    assert len(calls) == 2
    assert newest[0] == "batches/b_01499.json" and newest[-1] == "batches/b_01450.json"


# ---------------------------------------------------------------------------
# 5. QUEUED / cloud_run_job stores are invisible to get_status self-heal and the watchdog
# ---------------------------------------------------------------------------


def test_get_status_and_watchdog_never_touch_queued_or_cloud_run_job_stores(tmp_path: Path) -> None:
    async def _go() -> None:
        svc = _service(tmp_path)
        q = await svc.jobs.save(AuditJob(user_id=USER, folder_id="gs://b/q", state=JobState.QUEUED,
                                         execution_backend="cloud_run_job"))
        r = await svc.jobs.save(AuditJob(user_id=USER, folder_id="gs://b/r", state=JobState.RUNNING,
                                         execution_backend="cloud_run_job"))
        for job_id in (q.job_id, r.job_id):
            p = tmp_path / "jobs" / svc.jobs._local_user_dir(USER).name / f"{job_id}.json"
            doc = json.loads(p.read_text())
            doc["heartbeat_at"] = doc["updated_at"] = time.time() - 7200
            p.write_text(json.dumps(doc))
        svc.jobs._by_user.clear()
        assert JobState.QUEUED not in {JobState.DONE, JobState.FAILED, JobState.REJECTED}
        assert await svc.jobs.list_recoverable_jobs(stale_timeout_sec=0.0) == []
        assert svc.jobs.active_running_count() == 1  # the RUNNING one only, never QUEUED
        for job_id in (q.job_id, r.job_id):
            before = await svc.jobs.get(USER, job_id)
            after = await svc.get_status(USER, job_id, stale_timeout_sec=0.0)
            assert after.state == before.state and after.resume_count == 0
        assert len(svc._background_tasks) == 0
        # Unknown persisted states downgrade to READY, never FAILED (watchdog-safe rollback mapping).
        assert AuditJob(user_id=USER, folder_id="x", state="dispatching_v9").state == JobState.READY

    _run(_go())


# ---------------------------------------------------------------------------
# 6. 2,500-job store: eviction, multipart summary metadata, isolated summary cache
# ---------------------------------------------------------------------------


class _FakeGcsJson:
    """Tiny GCS JSON API double for `urllib.request.urlopen` (multipart upload, paginated list, media GET)."""

    def __init__(self) -> None:
        self.objects: Dict[str, Dict[str, Any]] = {}
        self.gen = 0
        self.media_gets = 0
        self.list_calls = 0

    def handle(self, req: Any) -> Tuple[int, bytes]:
        url = req.full_url
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        if "/upload/" in parsed.path:
            assert qs["uploadType"] == ["multipart"]
            ctype = dict(req.header_items()).get("Content-type", "")
            bnd = re.search(r"boundary=(\S+)", ctype).group(1)
            parts = [p for p in req.data.split(f"--{bnd}".encode()) if p.strip() and not p.startswith(b"--")]
            meta = json.loads(parts[0].split(b"\r\n\r\n", 1)[1].strip().decode())
            body = parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
            name = meta["name"]
            if "ifGenerationMatch" in qs:
                cur = self.objects.get(name)
                want = qs["ifGenerationMatch"][0]
                if (want == "0" and cur) or (want != "0" and (not cur or cur["generation"] != want)):
                    return 412, b"{}"
            self.gen += 1
            self.objects[name] = {"data": body, "metadata": meta.get("metadata", {}), "generation": str(self.gen)}
            return 200, json.dumps({"name": name, "generation": str(self.gen), "metadata": meta.get("metadata", {})}).encode()
        m = re.search(r"/o/(.+)$", parsed.path)
        if m:
            name = urllib.parse.unquote(m.group(1))
            obj = self.objects.get(name)
            if obj is None:
                return 404, b"{}"
            if qs.get("alt") == ["media"]:
                self.media_gets += 1
                return 200, obj["data"]
            return 200, json.dumps({"name": name, "generation": obj["generation"], "metadata": obj["metadata"]}).encode()
        self.list_calls += 1
        prefix = qs.get("prefix", [""])[0]
        names = sorted(n for n in self.objects if n.startswith(prefix))
        start = int(qs.get("pageToken", ["0"])[0])
        doc: Dict[str, Any] = {
            "items": [
                {"name": n, "generation": self.objects[n]["generation"], "metadata": self.objects[n]["metadata"]}
                for n in names[start:start + 1000]
            ]
        }
        if start + 1000 < len(names):
            doc["nextPageToken"] = str(start + 1000)
        return 200, json.dumps(doc).encode()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import google.auth

        monkeypatch.setattr(
            google.auth, "default",
            lambda *a, **kw: (SimpleNamespace(valid=True, token="t", refresh=lambda *x, **y: None), "p"),
        )

        class _Resp(io.BytesIO):
            status = 200

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

        def _urlopen(req: Any, *a: Any, **kw: Any) -> Any:
            code, body = self.handle(req)
            if code >= 400:
                raise urllib.error.HTTPError(req.full_url, code, "err", hdrs=None, fp=io.BytesIO(body))  # type: ignore[arg-type]
            return _Resp(body)

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen)


def _ckpt(job_id: str) -> SegmentCheckpoint:
    return SegmentCheckpoint(
        file_id="v1", filename="001.mp4", segment_index=0,
        ledger_row=TokenLedgerRow(
            audit_id=job_id, auditor_folder_id="f", video_filename="001.mp4", video_duration_sec=60.0,
            resolution="1920x1080", model_version_used="m", prompt_version_used="p", prompt_token_count=1,
            thoughts_token_count=0, candidates_token_count=1, total_token_count=2, estimated_cost_usd=0.0,
            e2e_latency_ms=1, flagged_events_count=0,
        ),
    )


def test_job_store_2500_eviction_multipart_metadata_summary_isolation_never_poisons_full_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert UserScopedJobStore.MAX_JOBS_PER_USER == 2500
    fake = _FakeGcsJson()
    fake.install(monkeypatch)

    async def _go() -> None:
        writer = UserScopedJobStore(state_dir=tmp_path / "w", gcs_bucket="live-bkt")
        full = await writer.save(
            AuditJob(job_id="full01", user_id=USER, folder_id="drv1", folder_name="Store_A", state=JobState.DONE,
                     batch_id="b1", violations_found=2, unverified_count=1, counts_split_v2=True,
                     review_reviewed_count=1, review_total_count=3, completed_at=1_795_000_100.0,
                     completed_segments={"v1:0": _ckpt("full01")})
        )
        stored = next(o for n, o in fake.objects.items() if n.endswith("/full01.json"))
        assert stored["metadata"]["state"] == "done" and stored["metadata"]["batch_id"] == "b1"
        assert stored["metadata"]["review_total_count"] == "3" and len(json.dumps(stored["metadata"])) < 1200

        # Cold portal instance: home summaries from objects.list metadata only (0 JSON downloads).
        reader = UserScopedJobStore(state_dir=tmp_path / "r", gcs_bucket="live-bkt")
        fake.media_gets = 0
        summaries = await reader.list_all_job_summaries(limit=2500)
        assert [s.job_id for s in summaries] == ["full01"] and fake.media_gets == 0
        assert summaries[0].completed_segments == {} and summaries[0].review_total_count == 3
        assert reader._by_user == {} and reader._gcs_blob_versions == {}
        payload = await portal.load_portal_home_payload(job_store=reader, state_store=sa.ScheduledStateStore(memory_store={}))
        row = payload["tasks"][0]
        assert row["completed_at_sgt"] and row["reviewed_count"] == 1 and row["findings_total"] == 3
        assert row["video_count"] == 1  # planned_segments_count carried by the summary metadata
        assert fake.media_gets == 0

        # A later full read still downloads the real JSON with every checkpoint.
        got = await reader.get(USER, "full01")
        assert got is not None and "v1:0" in got.completed_segments and fake.media_gets >= 1

        # CAS: stale generation refused, fresh generation accepted (heartbeat untouched by default).
        job, gen = await reader.get_with_generation(USER, "full01")
        ok, saved, new_gen = await reader.save_cas(job.model_copy(update={"review_reviewed_count": 2}), expected_generation=gen)
        assert ok and saved.heartbeat_at == job.heartbeat_at and new_gen != gen
        ok2, _, _ = await reader.save_cas(job, expected_generation=gen)
        assert ok2 is False

    _run(_go())

    # Eviction drops the cached blob version together with the evicted job.
    async def _evict() -> None:
        store = UserScopedJobStore(state_dir=tmp_path / "e", gcs_bucket="", gcs_store={})
        store.MAX_JOBS_PER_USER = 3  # type: ignore[misc]
        for i in range(3):
            await store.save(AuditJob(job_id=f"ev{i}", user_id=USER, folder_id="f", state=JobState.DONE))
            store._gcs_blob_versions[store._obj_name(AuditJob(job_id=f"ev{i}", user_id=USER, folder_id="f"))] = f"g{i}"
            await asyncio.sleep(0.001)
        await store.save(AuditJob(job_id="ev3", user_id=USER, folder_id="f", state=JobState.DONE))
        assert "ev0" not in store._by_user[USER] and not any(k.endswith("/ev0.json") for k in store._gcs_blob_versions)

    _run(_evict())


# ---------------------------------------------------------------------------
# 7. Portal: IAP filter BEFORE batch folding; >8-store workbench searchable dropdown
# ---------------------------------------------------------------------------


def test_portal_home_iap_filters_before_batch_folding_and_workbench_over_8_stores_searchable_select(
    tmp_path: Path,
) -> None:
    assert portal.HOME_MAX_JOBS == 2000 and portal_auth.DRIVE_CHECK_CONCURRENCY == 24

    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        tasks: Dict[str, sa.ScheduledStoreTask] = {}
        for i in range(10):
            job = await svc.jobs.save(AuditJob(job_id=f"pb{i:03d}", user_id=USER, folder_id=f"drvfolder{i:02d}",
                                               folder_name=f"Store_{i:02d}", state=JobState.DONE, batch_id="b10"))
            tasks[job.job_id] = sa.ScheduledStoreTask(job_id=job.job_id, user_id=USER, folder_id=job.folder_id,
                                                      folder_name=job.folder_name, state="DONE")
        rec = sa.ScheduledBatchRecord(batch_id="b10", rule_id="R", rule_name="Ten Stores", row_index=2,
                                      root_folder_id="r", root_folder_url="r", supervisor_email=USER,
                                      local_date="2026-11-24", store_tasks=tasks)
        state_store.write_text_cas(state_store.batch_key("b10"), rec.model_dump_json(), if_generation_match=0)
        checked: List[str] = []

        async def _checker(viewer: str, target: str) -> Tuple[bool, str]:
            checked.append(target)
            return (target in {"drvfolder00", "drvfolder01", "drvfolder02", "drvfolder03"}), ""

        payload = await portal.load_portal_home_payload(
            job_store=svc.jobs, state_store=state_store, viewer_email="v@chagee.com", drive_checker=_checker
        )
        assert sorted(t["task_id"] for t in payload["tasks"]) == ["pb000", "pb001", "pb002", "pb003"]
        assert all(t["batch_rule_name"] == "Ten Stores" for t in payload["tasks"])
        assert sorted(checked) == sorted(f"drvfolder{i:02d}" for i in range(10))

        # Stores sharing one Drive target cost a single permission check; distinct stores one each.
        checked.clear()
        vis = await portal_auth.filter_visible_stores(
            "v@chagee.com", [("a", "", "drvSame0001"), ("b", "", "drvSame0001"), ("c", "", "drvOther001")],
            checker=_checker,
        )
        assert set(vis) == {"a", "b", "c"} and sorted(checked) == ["drvOther001", "drvSame0001"]

        data = await portal.load_portal_payload(
            audit_service=svc, state_store=state_store, batch_id="b10",
            exp=int(time.time()) + 600, sig=portal.compute_portal_signature(batch_id="b10", exp=int(time.time()) + 600),
        )
        assert len(data["batch_stores"]) == 10
        html = portal.render_supervisor_portal_html(data)
        assert "🔍 Search store name / country / ID..." in html
        for chip in ("🔴 With Red Lines", "🟠 With Pending Check", "❌ Failed or Queued", "◀ Prev", "Next ▶"):
            assert chip in html
        home_html = portal.render_portal_home_html(payload)
        assert "foldRows" in home_html and "QUEUED: tr(\"Queued\", \"排队中\")" in home_html

    _run(_go())


# ---------------------------------------------------------------------------
# Rollback helper: scripts/drain_or_downgrade_queued_jobs.py (design §6.2.3)
# ---------------------------------------------------------------------------


def test_drain_or_downgrade_queued_jobs_script_downgrades_queued_and_clears_slots() -> None:
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "scripts" / "drain_or_downgrade_queued_jobs.py"
    spec = importlib.util.spec_from_file_location("drain_or_downgrade", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    import ast

    imported = {
        (n.module or "") if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(ast.parse(path.read_text()))
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert not any(m.startswith("google.cloud") for m in imported)

    class _Mem:
        def __init__(self) -> None:
            self.objs: Dict[str, Tuple[str, str]] = {
                "jobs/u/q1.json": (json.dumps({"job_id": "q1", "user_id": USER, "state": "queued",
                                               "pending_dispatch_token": "dt_x"}), "5"),
                "jobs/u/d1.json": (json.dumps({"job_id": "d1", "user_id": USER, "state": "done"}), "6"),
                "jobs/u/q2.json": (json.dumps({"job_id": "q2", "user_id": USER, "state": "queued"}), "7"),
                mod.ACTIVE_SLOTS_KEY: (json.dumps({"slots": {"q9": {"job_id": "q9"}}}), "8"),
            }
            self.conflict = {"jobs/u/q2.json"}

        def list_names(self, prefix: str) -> List[str]:
            return sorted(n for n in self.objs if n.startswith(prefix))

        def read(self, name: str) -> Tuple[Optional[str], str]:
            return self.objs.get(name, (None, "0"))

        def write_if_generation(self, name: str, text: str, gen: str, **kw: Any) -> bool:
            if name in self.conflict or self.objs[name][1] != gen:
                return False
            self.objs[name] = (text, str(int(gen) + 10))
            return True

    mem = _Mem()
    dry = mod.run(mem, apply=False, log=lambda m: None)
    assert dry["queued"] == ["jobs/u/q1.json", "jobs/u/q2.json"] and dry["downgraded"] == []
    assert json.loads(mem.objs["jobs/u/q1.json"][0])["state"] == "queued"
    rep = mod.run(mem, apply=True, log=lambda m: None)
    assert rep["downgraded"] == ["jobs/u/q1.json"] and rep["conflicts"] == ["jobs/u/q2.json"]
    q1 = json.loads(mem.objs["jobs/u/q1.json"][0])
    assert q1["state"] == "ready" and q1["pending_dispatch_token"] == ""
    assert AuditJob.model_validate(q1 | {"folder_id": "f"}).state == JobState.READY
    assert json.loads(mem.objs[mod.ACTIVE_SLOTS_KEY][0])["slots"] == {} and rep["slots_cleared"] is True


def test_mixed_m5_and_legacy_gcs_objects_download_only_legacy_into_isolated_summary_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeGcsJson()
    fake.install(monkeypatch)

    async def _go() -> None:
        writer = UserScopedJobStore(state_dir=tmp_path / "w", gcs_bucket="live-bkt")
        for i in range(3):
            await writer.save(AuditJob(job_id=f"m5j{i}", user_id=USER, folder_id="f", state=JobState.DONE,
                                       completed_segments={"v1:0": _ckpt(f"m5j{i}")}))
        # Two pre-M5 objects without any custom metadata.
        slug = writer._obj_name(AuditJob(job_id="x", user_id=USER, folder_id="f")).rsplit("/", 1)[0]
        for i in range(2):
            fake.gen += 1
            legacy = AuditJob(job_id=f"old{i}", user_id=USER, folder_id="f", state=JobState.DONE)
            fake.objects[f"{slug}/old{i}.json"] = {
                "data": legacy.model_dump_json().encode(), "metadata": {}, "generation": str(fake.gen)
            }
        reader = UserScopedJobStore(state_dir=tmp_path / "r", gcs_bucket="live-bkt")
        fake.media_gets = 0
        summaries = await reader.list_all_job_summaries(limit=2500)
        assert sorted(j.job_id for j in summaries) == ["m5j0", "m5j1", "m5j2", "old0", "old1"]
        assert fake.media_gets == 2  # only the legacy blobs
        assert reader._by_user == {} and reader._gcs_blob_versions == {}
        fake.media_gets = 0
        again = await reader.list_all_job_summaries(limit=2500)
        assert len(again) == 5 and fake.media_gets == 0  # unchanged legacy versions are not re-downloaded

    _run(_go())


def test_job_runner_fenced_exit_returns_0_and_attempt_0_transient_delegation_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cctv_audit import job_runner

    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        monkeypatch.setattr(sa, "ScheduledStateStore", lambda *a, **kw: state_store)
        jobs = await _seed_queued_batch(svc, state_store, batch_id="b_jr", stores=1, cap=1)
        engine = sa.ScheduledAuditEngine(audit_service=svc, state_store=state_store, cloud_run_job_dispatcher=lambda j: None)
        await engine._fill_slots()
        tok = (await svc.jobs.get(USER, jobs[0].job_id)).pending_dispatch_token

        # Stale token -> fenced exit -> 0 (no Cloud Run retry of a no-op execution).
        monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-Z")
        monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "0")
        monkeypatch.setenv("CCTV_DISPATCH_TOKEN", "dt_stale")
        rc = await job_runner.run_job_async(job_id=jobs[0].job_id, user_id=USER, batch_id="b_jr", service=svc)
        assert rc == 0
        assert (await svc.jobs.get(USER, jobs[0].job_id)).state == JobState.QUEUED

        # Attempt 0 transient failure with a retry left -> non-zero so Cloud Run starts attempt 1.
        async def _boom(*a: Any, **kw: Any) -> Any:
            raise RuntimeError("transient Sheets 503")

        monkeypatch.setattr(svc.prompt_manager, "load_active_config", _boom)
        monkeypatch.setenv("CCTV_DISPATCH_TOKEN", tok)
        monkeypatch.setenv("CCTV_JOB_MAX_RETRIES", "1")
        rc2 = await job_runner.run_job_async(job_id=jobs[0].job_id, user_id=USER, batch_id="b_jr", service=svc)
        assert rc2 == 1
        cur = await svc.jobs.get(USER, jobs[0].job_id)
        assert cur.state == JobState.RUNNING and cur.active_execution == "exec-Z"

    _run(_go())


def test_reconciler_never_releases_a_claimed_token_lease_and_aborts_when_job_cas_keeps_losing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _go() -> None:
        svc = _service(tmp_path)
        state_store = sa.ScheduledStateStore(memory_store={})
        jobs = await _seed_queued_batch(svc, state_store, batch_id="b_race", stores=2, cap=2)
        engine = sa.ScheduledAuditEngine(audit_service=svc, state_store=state_store, cloud_run_job_dispatcher=lambda j: None)
        await engine._fill_slots()
        monkeypatch.setattr(engine, "_has_live_execution_sync", lambda job_id, token="": False)
        real_fill = engine._fill_slots
        monkeypatch.setattr(engine, "_fill_slots", lambda **kw: asyncio.sleep(0, result=0))

        # (a) The container claims the token just before the reconciler's rollback: lease must survive.
        claimed = await svc.jobs.get(USER, jobs[0].job_id)
        tok0 = claimed.pending_dispatch_token
        await svc.jobs.save(claimed.model_copy(update={"state": JobState.RUNNING, "pending_dispatch_token": "",
                                                       "active_dispatch_token": tok0}))
        real_get = svc.jobs.get

        async def _get_queued_view(user_id: str, job_id: str) -> Any:
            j = await real_get(user_id, job_id)
            # The reconciler's first look still sees a QUEUED job (claim happens right after).
            if job_id == jobs[0].job_id and j is not None and j.state == JobState.RUNNING:
                return j.model_copy(update={"state": JobState.QUEUED})
            return j

        monkeypatch.setattr(svc.jobs, "get", _get_queued_view)
        await engine.drain_queued_batches(now_ts=time.time() + 400.0)
        assert jobs[0].job_id in _pool(state_store).slots
        assert _batch(state_store, "b_race").store_tasks[jobs[0].job_id].state == "DISPATCHING"
        monkeypatch.setattr(svc.jobs, "get", real_get)

        # (b) Step 1 (AuditJob CAS) loses every race: batch + slot stay untouched.
        # (store #2's stale dispatch was rightly rolled back by the drain above; dispatch it again)
        assert _batch(state_store, "b_race").store_tasks[jobs[1].job_id].state == "QUEUED"
        assert await real_fill() == 1
        tok1 = (await svc.jobs.get(USER, jobs[1].job_id)).pending_dispatch_token

        async def _always_lose(job: AuditJob, expected_generation: Optional[str], *, touch_heartbeat: bool = False) -> Any:
            return False, None

        monkeypatch.setattr(engine, "_job_cas", _always_lose)
        assert await engine._rollback_dispatch("b_race", USER, jobs[1].job_id, tok1, reason="x") is False
        assert _batch(state_store, "b_race").store_tasks[jobs[1].job_id].state == "DISPATCHING"
        assert _pool(state_store).slots[jobs[1].job_id].dispatch_token == tok1
        assert (await svc.jobs.get(USER, jobs[1].job_id)).pending_dispatch_token == tok1

    _run(_go())


def test_batch_completion_survives_crash_after_step1_and_chat_failure_is_retried_before_index_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _go() -> None:
        svc = AuditService(
            job_store=UserScopedJobStore(state_dir=tmp_path / "jobs", gcs_bucket=""),
            reporter=WorkspaceReporter(gateway=None, webhook_url="https://chat.example/hook", enable_notification=True),
        )
        state_store = sa.ScheduledStateStore(memory_store={})
        statuses: List[str] = []

        async def _status(row: int, text: str, sheet_id: Optional[str] = None) -> None:
            statuses.append(text)

        monkeypatch.setattr(svc.prompt_manager, "update_scheduled_rule_status", _status)
        sends: List[str] = []
        fail = {"n": 1}

        async def _summary(**kw: Any) -> bool:
            sends.append(kw["batch_id"])
            if fail["n"] > 0:
                fail["n"] -= 1
                return False  # webhook enabled + configured but delivery failed
            return True

        monkeypatch.setattr(svc.reporter, "send_batch_summary_notification", _summary)
        monkeypatch.setattr(svc.reporter, "_is_notification_enabled", lambda: True)
        monkeypatch.setattr(svc.reporter, "_resolve_webhook_url_sync", lambda: "https://chat.example/hook")
        jobs = await _seed_queued_batch(svc, state_store, batch_id="b_dur", stores=1, cap=1)
        engine = sa.ScheduledAuditEngine(audit_service=svc, state_store=state_store, cloud_run_job_dispatcher=lambda j: None)
        await engine._fill_slots()
        done = (await svc.jobs.get(USER, jobs[0].job_id)).model_copy(update={"state": JobState.DONE})
        await svc.jobs.save(done)

        # Chat delivery fails: claim reverted, Tab2 written, index kept for the reconciler.
        assert await engine.finalize_store_in_batch("b_dur", done) is True
        rec = _batch(state_store, "b_dur")
        assert rec.notification_sent is False and rec.status_written is True and rec.final_status_text.startswith("✅")
        assert state_store.read_text_with_generation(state_store.active_batch_key("b_dur"))[0] is not None
        await engine.drain_queued_batches()
        assert sends == ["b_dur", "b_dur"]
        assert state_store.read_text_with_generation(state_store.active_batch_key("b_dur"))[0] is None

        # Crash after Step 1: notification claimed + text persisted, Tab2 never written -> reconciler writes it.
        jobs2 = await _seed_queued_batch(svc, state_store, batch_id="b_crash", stores=1, cap=1)

        def _crashed(b: sa.ScheduledBatchRecord) -> Tuple[bool, None]:
            t = b.store_tasks[jobs2[0].job_id]
            b.store_tasks[jobs2[0].job_id] = t.model_copy(update={"state": "DONE"})
            b.notification_sent = True
            b.final_status_text = engine._build_batch_final_status_text(b)
            return True, None

        await engine._batch_cas("b_crash", _crashed)
        statuses.clear()
        await engine.drain_queued_batches()
        rec2 = _batch(state_store, "b_crash")
        assert statuses == [rec2.final_status_text] and rec2.status_written is True
        assert state_store.read_text_with_generation(state_store.active_batch_key("b_crash"))[0] is None
        assert sends.count("b_crash") == 0  # card already sent before the crash: never re-sent

    _run(_go())


# ---------------------------------------------------------------------------
# M6 live bug: a finishing store inside a Cloud Run Job execution must dispatch the next queued store to its
# own Cloud Run Job execution, never recurse into it in-process.
# ---------------------------------------------------------------------------


def _job_block(text: str, resource: str) -> str:
    start = text.index(f'resource "{resource.split(".")[0]}" "{resource.split(".")[1]}"')
    nxt = text.find("\nresource ", start + 1)
    return text[start:] if nxt == -1 else text[start:nxt]


def test_worker_cloud_run_job_sets_cloud_run_job_name_env() -> None:
    main_tf = (Path(__file__).resolve().parent.parent / "main.tf").read_text(encoding="utf-8")
    block = _job_block(main_tf, "google_cloud_run_v2_job.cctv_audit_job_worker")
    assert re.search(
        r'env\s*\{\s*name\s*=\s*"CLOUD_RUN_JOB_NAME"\s*value\s*=\s*local\.worker_job_name\s*\}', block
    ), "cctv_audit_job_worker container must set CLOUD_RUN_JOB_NAME = local.worker_job_name"


def test_config_cloud_run_job_name_falls_back_to_builtin_cloud_run_job(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = type(config).model_fields["cloud_run_job_name"].default_factory
    monkeypatch.delenv("CLOUD_RUN_JOB_NAME", raising=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", " stack-worker-job ")
    assert factory() == "stack-worker-job"
    monkeypatch.setenv("CLOUD_RUN_JOB_NAME", "explicit-worker-job")
    assert factory() == "explicit-worker-job"
    monkeypatch.delenv("CLOUD_RUN_JOB_NAME")
    monkeypatch.delenv("CLOUD_RUN_JOB")
    assert factory() == ""


def _bare_job() -> AuditJob:
    return AuditJob(
        job_id="m6next001",
        user_id=USER,
        folder_id="gs://bkt/b_m6/s01",
        folder_name="b_m6_Store_01",
        state=JobState.QUEUED,
        batch_id="b_m6",
        rule_id="RULE-Q",
        execution_backend="cloud_run_job",
    )


def test_invoke_dispatcher_uses_builtin_cloud_run_job_when_job_name_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = sa.ScheduledAuditEngine(
        audit_service=SimpleNamespace(jobs=None), state_store=sa.ScheduledStateStore(memory_store={})
    )
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CLOUD_RUN_JOB_NAME", raising=False)
    monkeypatch.setattr(config, "cloud_run_job_name", "")
    monkeypatch.setenv("CLOUD_RUN_JOB", "stack-worker-job")
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "stack-worker-job-8hg7v")
    monkeypatch.setattr(config, "gcp_project", "proj")
    monkeypatch.setattr(config, "gcp_location", "region-1")
    import google.auth

    monkeypatch.setattr(google.auth, "default", lambda *a, **kw: (SimpleNamespace(valid=True, token="t"), "proj"))
    posted: List[Tuple[str, Dict[str, Any]]] = []

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    def _urlopen(req: Any, *a: Any, **kw: Any) -> Any:
        posted.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _Resp(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    in_process: List[str] = []

    async def _no_recursion(**kw: Any) -> None:
        in_process.append(kw["job_id"])

    monkeypatch.setattr(engine, "execute_scheduled_store_job", _no_recursion)
    assert _run(engine._invoke_dispatcher(_bare_job(), "dt_m6")) == "ok"
    assert in_process == []
    assert len(posted) == 1 and posted[0][0].endswith("/locations/region-1/jobs/stack-worker-job:run")
    env = {e["name"]: e["value"] for e in posted[0][1]["overrides"]["containerOverrides"][0]["env"]}
    assert env["CCTV_AUDIT_JOB_ID"] == "m6next001" and env["CCTV_DISPATCH_TOKEN"] == "dt_m6"


def test_invoke_dispatcher_refuses_in_process_recursion_inside_cloud_run_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = sa.ScheduledAuditEngine(
        audit_service=SimpleNamespace(jobs=None), state_store=sa.ScheduledStateStore(memory_store={})
    )
    monkeypatch.delenv("CLOUD_RUN_JOB_NAME", raising=False)
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)
    monkeypatch.setattr(config, "cloud_run_job_name", "")
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "stack-worker-job-8hg7v")
    triggered: List[str] = []
    monkeypatch.setattr(engine, "_trigger_cloud_run_job_sync", lambda job, tok="": triggered.append(job.job_id))
    in_process: List[str] = []

    async def _no_recursion(**kw: Any) -> None:
        in_process.append(kw["job_id"])

    monkeypatch.setattr(engine, "execute_scheduled_store_job", _no_recursion)
    for pytest_env in (True, False):
        if not pytest_env:
            monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        assert _run(engine._invoke_dispatcher(_bare_job(), "dt_m6")) == "failed"
    assert in_process == [] and triggered == []

    # Local / development (no Cloud Run execution) still runs the store in-process.
    monkeypatch.delenv("CLOUD_RUN_EXECUTION")
    assert _run(engine._invoke_dispatcher(_bare_job(), "dt_m6")) == "ok"
    assert in_process == ["m6next001"]
