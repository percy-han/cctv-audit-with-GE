"""Milestone M2 · Module 2 (core reliability, design §2.2–§2.6): Master SOP Sheet resilience, the 12
call sites, evidence MP4 upload budget, batch CAS fan-in and > 15 store Google Chat cards.

Every test drives the real production code; only the network edges (Sheets / Drive / GCS clients,
Chat webhook) and the clocks are replaced with in-process fakes.
"""

from __future__ import annotations

import asyncio
import json
import random
import socket
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from cctv_audit import gcp as gcp_mod
from cctv_audit import prompt_manager as pm_mod
from cctv_audit.agentic_auditor import (
    Disposition,
    Finding,
    TokenLedgerRow,
    WindowResult,
    build_evidence_clip_filename,
)
from cctv_audit.audit_service import AuditService
from cctv_audit.config import config
from cctv_audit.gcp import (
    EVIDENCE_UPLOAD_DEADLINE_SEC,
    GoogleWorkspaceGateway,
    WorkspaceAccessError,
    WorkspaceStorageQuotaError,
)
from cctv_audit.gcs_gateway import GcsStorageGateway, build_source_video_url
from cctv_audit.jobs import AuditJob, JobState, SegmentCheckpoint, UserScopedJobStore
from cctv_audit.prompt_manager import (
    DEFAULT_CHAGEE_V25_RULES,
    SHEET_RULE_HEADER,
    TAB4_SPOT_CHECK_TITLE,
    GoogleSheetsConfigClient,
    MasterSheetConfigError,
    MasterSheetUnavailableError,
    PromptManager,
    ScheduledAuditRule,
    SopRuleItem,
    call_master_sheet_with_deadline,
    clear_prompt_manager_caches,
    rules_to_sheet_rows,
)
from cctv_audit.scheduled_auditor import (
    BATCH_CAS_MAX_ATTEMPTS,
    FileLedgerEntry,
    FileLedgerState,
    PreconditionFailedError,
    ScheduledAuditEngine,
    ScheduledBatchRecord,
    ScheduledStateStore,
    ScheduledStoreTask,
    compute_full_jitter_backoff_sec,
)
from cctv_audit.video_ingestor import InspectFolderResponse, VideoIngestor, VideoMetadataItem
from cctv_audit.workspace_reporter import WorkspaceReporter

USER = "sup@chagee.com"
FOLDER_URL = "https://drive.google.com/drive/folders/1ExampleTestFolderId0000000000000"
FOLDER_ID = "1ExampleTestFolderId0000000000000"
SHEET_ONLY_RULE = DEFAULT_CHAGEE_V25_RULES[0].model_copy(update={"rule_id": "Z9", "name": "Z9 · sheet-only rule"})


@pytest.fixture(autouse=True)
def _isolated_prompt_caches():
    clear_prompt_manager_caches()
    yield
    clear_prompt_manager_caches()


@pytest.fixture
def fake_clock(monkeypatch):
    """Fake monotonic clock for the Master Sheet deadline; asyncio.sleep advances it instantly."""
    state = {"t": 10_000.0, "sleeps": []}
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, result=None):
        state["sleeps"].append(float(delay))
        state["t"] += float(delay)
        await real_sleep(0)
        return result

    monkeypatch.setattr(pm_mod, "_monotonic", lambda: state["t"])
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(random, "uniform", lambda a, b: b)  # worst-case jitter
    return state


class FakeHttpError(Exception):
    """googleapiclient-style HttpError: `.resp.status` + raw `.content`."""

    def __init__(self, status: int, content: bytes = b"") -> None:
        super().__init__(f"<HttpError {status}: {content[:80]!r}>")
        self.resp = SimpleNamespace(status=status)
        self.content = content


class ScriptedSheetClient:
    """Sheet client double whose Tab0 / rules reads can fail, hang or advance the fake clock."""

    def __init__(
        self,
        *,
        tab0: Optional[dict] = None,
        rules: Optional[List[SopRuleItem]] = None,
        fail_tab0: Optional[BaseException] = None,
        fail_rules: Optional[BaseException] = None,
        hang: bool = False,
        latency: float = 0.0,
        clock: Optional[dict] = None,
    ) -> None:
        self.tab0 = tab0 if tab0 is not None else {"Active_Prompt_Version": "Prompt_vX"}
        self.rules = rules if rules is not None else [SHEET_ONLY_RULE]
        self.fail_tab0 = fail_tab0
        self.fail_rules = fail_rules
        self.hang = hang
        self.latency = latency
        self.clock = clock
        self.tab0_calls = 0
        self.rule_calls = 0
        self.ensured = 0

    async def _step(self) -> None:
        if self.clock is not None and self.latency:
            self.clock["t"] += self.latency
        if self.hang:
            await asyncio.Event().wait()

    async def read_tab0_pointers(self, sheet_id: str) -> dict:
        self.tab0_calls += 1
        await self._step()
        if self.fail_tab0 is not None:
            raise self.fail_tab0
        return dict(self.tab0)

    async def read_prompt_tab_rules(self, sheet_id: str, tab_name: str) -> List[SopRuleItem]:
        self.rule_calls += 1
        if self.fail_rules is not None:
            raise self.fail_rules
        return list(self.rules)

    async def append_available_models(self, sheet_id: str, new_models: List[str]) -> None:
        return None

    async def ensure_master_sheet_validations(self, sheet_id: str, *, force: bool = False) -> bool:
        self.ensured += 1
        return True


def _pm(client: Any) -> PromptManager:
    return PromptManager(sheet_client=client, known_valid_models={config.fallback_model_version})


# ---------------------------------------------------------------------------------------------
# 1. Real `_sheets_service` construction (R2-L-01) + num_retries=0 + monkeypatch compatibility
# ---------------------------------------------------------------------------------------------


def test_real_sheets_service_staticmethod_uses_workspace_credentials_and_authorized_http(monkeypatch) -> None:
    import google_auth_httplib2
    import googleapiclient.discovery

    creds = SimpleNamespace(token="t", valid=True)
    monkeypatch.setattr(gcp_mod, "workspace_credentials", lambda: creds)
    built: List[dict] = []

    def _fake_build(service_name, version, **kwargs):
        built.append({"name": service_name, "version": version, **kwargs})
        return "SVC"

    monkeypatch.setattr(googleapiclient.discovery, "build", _fake_build)
    assert isinstance(GoogleSheetsConfigClient.__dict__["_sheets_service"], staticmethod)
    assert GoogleSheetsConfigClient._sheets_service(timeout_sec=6.5) == "SVC"
    assert GoogleSheetsConfigClient._sheets_service(timeout_sec=0.1) == "SVC"
    assert GoogleSheetsConfigClient._sheets_service() == "SVC"
    for call in built:
        assert (call["name"], call["version"]) == ("sheets", "v4")
        assert "credentials" not in call
        assert call["cache_discovery"] is False
        assert isinstance(call["http"], google_auth_httplib2.AuthorizedHttp)
        assert call["http"].credentials is creds
    assert [c["http"].http.timeout for c in built] == [6.5, 2.0, 8.0]

    # `_read_range`: one HTTP attempt (num_retries=0) on a client built with the attempt's socket timeout.
    executes: List[int] = []
    timeouts: List[float] = []

    class _Req:
        def execute(self, num_retries: int = 3):
            executes.append(num_retries)
            return {"values": [["Config_Key", "Active_Value"], ["Active_Prompt_Version", "Prompt_vX"]]}

    class _Svc:
        def spreadsheets(self):
            return SimpleNamespace(values=lambda: SimpleNamespace(get=lambda spreadsheetId, range: _Req()))

    def _svc_with_timeout(timeout_sec: float = 8.0):
        timeouts.append(timeout_sec)
        return _Svc()

    monkeypatch.setattr(GoogleSheetsConfigClient, "_sheets_service", staticmethod(_svc_with_timeout))
    client = GoogleSheetsConfigClient()

    async def _read_with_budget():
        return await call_master_sheet_with_deadline(
            "Tab0 read", lambda: client.read_tab0_pointers("SHEET1"),
            deadline=pm_mod._monotonic() + 3.0, sheet_id="SHEET1",
        )

    pointers = asyncio.run(_read_with_budget())
    assert pointers == {"Active_Prompt_Version": "Prompt_vX"}
    assert executes == [0]
    assert len(timeouts) == 1 and 2.0 <= timeouts[0] <= 2.5  # min(8s, remaining - 0.5s)

    # Zero-argument test doubles (existing suites) keep working through `_open_sheets_service`.
    clear_prompt_manager_caches()
    monkeypatch.setattr(GoogleSheetsConfigClient, "_sheets_service", staticmethod(lambda: _Svc()))
    assert asyncio.run(client.read_tab0_pointers("SHEET2")) == {"Active_Prompt_Version": "Prompt_vX"}
    assert executes == [0, 0]


# ---------------------------------------------------------------------------------------------
# 2. 45s monotonic budget, 4 jittered retries, timeout mapping, 30m in-process cache
# ---------------------------------------------------------------------------------------------


def test_sheet_read_monotonic_deadline_caps_elapsed_maps_timeout_and_consults_30m_cache(monkeypatch, fake_clock) -> None:
    # (a) Transient errors: 5 attempts, sleeps b * U(0.5, 1.0) with b = 1/2/4/8 (worst case = b).
    client = ScriptedSheetClient(fail_tab0=ConnectionResetError("reset by peer"), latency=3.0, clock=fake_clock)
    start = fake_clock["t"]
    with pytest.raises(MasterSheetUnavailableError) as exc_info:
        asyncio.run(_pm(client).load_active_config(sheet_id="SHEET_A"))
    assert not isinstance(exc_info.value, MasterSheetConfigError)
    assert exc_info.value.is_config_error is False
    assert client.tab0_calls == 5
    assert fake_clock["sleeps"] == [1.0, 2.0, 4.0, 8.0]
    assert fake_clock["t"] - start == pytest.approx(30.0) and fake_clock["t"] - start <= pm_mod.MASTER_SHEET_DEADLINE_SEC

    # (b) Slow attempts: the shared 45s deadline stops retrying when sleep + 2.5s no longer fits.
    fake_clock["sleeps"].clear()
    slow = ScriptedSheetClient(fail_tab0=FakeHttpError(503), latency=12.0, clock=fake_clock)
    start = fake_clock["t"]
    with pytest.raises(MasterSheetUnavailableError):
        asyncio.run(_pm(slow).load_active_config(sheet_id="SHEET_B"))
    assert slow.tab0_calls == 3
    assert fake_clock["sleeps"] == [1.0, 2.0]
    assert fake_clock["t"] - start <= pm_mod.MASTER_SHEET_DEADLINE_SEC < pm_mod.MASTER_SHEET_OUTER_TIMEOUT_SEC

    # (c) Hung calls are cut by the per-attempt timeout and mapped to MasterSheetUnavailableError.
    fake_clock["sleeps"].clear()
    monkeypatch.setattr(pm_mod, "MASTER_SHEET_ATTEMPT_TIMEOUT_SEC", 0.02)
    hung = ScriptedSheetClient(hang=True)
    with pytest.raises(MasterSheetUnavailableError, match="TimeoutError"):
        asyncio.run(_pm(hung).load_active_config(sheet_id="SHEET_C"))
    assert hung.tab0_calls == 5
    monkeypatch.setattr(pm_mod, "MASTER_SHEET_ATTEMPT_TIMEOUT_SEC", 8.0)

    # (d) Last-known-good snapshot (< 1800s) is served on a transient outage, tagged with its provenance.
    good = ScriptedSheetClient()
    mgr = _pm(good)
    cfg_live = asyncio.run(mgr.load_active_config(sheet_id="SHEET_D"))
    assert cfg_live.prompt_source == "master_sheet/Prompt_vX"
    assert [r.rule_id for r in cfg_live.rules] == ["Z9"]

    fake_clock["t"] += 600.0
    mgr._sheet_client = ScriptedSheetClient(fail_tab0=socket.timeout("timed out"))
    cfg_cached = asyncio.run(mgr.load_active_config(sheet_id="SHEET_D"))
    assert cfg_cached.prompt_source.startswith("cache@") and cfg_cached.prompt_source.endswith("/Prompt_vX")
    assert [r.rule_id for r in cfg_cached.rules] == ["Z9"]  # never the bundled DEFAULT rules
    assert "temporarily unreachable" in (cfg_cached.model_fallback_warning or "")
    # load_config_for_tab consults its own per-tab snapshot as well.
    mgr._sheet_client = ScriptedSheetClient(fail_rules=FakeHttpError(502))
    tab_cached = asyncio.run(mgr.load_config_for_tab("Prompt_vX", model_version="gemini-x", sheet_id="SHEET_D", probe_model=False))
    assert tab_cached.prompt_source.startswith("cache@") and [r.rule_id for r in tab_cached.rules] == ["Z9"]
    assert tab_cached.active_model_version == "gemini-x"

    # Tab0 now points at an uncached tab: an old tab's snapshot is never served in its place.
    mgr._sheet_client = ScriptedSheetClient(tab0={"Active_Prompt_Version": "Prompt_vY"}, fail_rules=FakeHttpError(503))
    with pytest.raises(MasterSheetUnavailableError):
        asyncio.run(mgr.load_active_config(sheet_id="SHEET_D"))

    # Expired snapshot (>= 1800s) -> hard failure, never a silent fallback.
    fake_clock["t"] += 1800.0
    mgr._sheet_client = ScriptedSheetClient(fail_tab0=FakeHttpError(500))
    with pytest.raises(MasterSheetUnavailableError):
        asyncio.run(mgr.load_active_config(sheet_id="SHEET_D"))

    # Zero-GWS opt-out ("") is the only path that uses the bundled baseline.
    unused = ScriptedSheetClient(fail_tab0=FakeHttpError(500))
    zero = asyncio.run(_pm(unused).load_active_config(sheet_id=""))
    assert zero.prompt_source == "bundled_zero_gws"
    assert [r.rule_id for r in zero.rules] == [r.rule_id for r in DEFAULT_CHAGEE_V25_RULES]
    assert unused.tab0_calls == 0


# ---------------------------------------------------------------------------------------------
# 3. Configuration errors fail fast: 0 retries, cache bypassed, Sheet-ID and gs:// paths
# ---------------------------------------------------------------------------------------------


class _FakeGcs:
    def __init__(self, payload: Optional[bytes] = None, error: Optional[BaseException] = None) -> None:
        self.payload = payload
        self.error = error
        self.calls = 0

    def download_object_bytes(self, uri: str) -> bytes:
        self.calls += 1
        if self.error is not None:
            raise self.error
        assert self.payload is not None
        return self.payload


def _workbook(rule_rows: List[List[str]]) -> bytes:
    return json.dumps({"tabs": [
        {"title": "Tab0_Version_Control", "values": [["Config_Key", "Active_Value"], ["Active_Prompt_Version", "Prompt_vG"]]},
        {"title": "Prompt_vG", "values": rule_rows},
    ]}).encode("utf-8")


def test_empty_rule_tab_and_404_fail_fast_as_config_error_without_retries_or_cache(fake_clock) -> None:
    mgr = _pm(ScriptedSheetClient())
    asyncio.run(mgr.load_active_config(sheet_id="SHEET_E"))  # warm the last-known-good snapshot
    config_faults = [
        FakeHttpError(400, b"Unable to parse range"),
        FakeHttpError(401),
        FakeHttpError(403, b'{"error": {"errors": [{"reason": "insufficientPermissions"}]}}'),
        FakeHttpError(404, b"Requested entity was not found"),
        WorkspaceAccessError("folder not shared with the bot"),
        ValueError("Failed to parse SOP configuration file"),
    ]
    for fault in config_faults:
        fake_clock["sleeps"].clear()
        client = ScriptedSheetClient(fail_rules=fault)
        mgr._sheet_client = client
        with pytest.raises(MasterSheetConfigError) as exc_info:
            asyncio.run(mgr.load_active_config(sheet_id="SHEET_E"))
        assert exc_info.value.is_config_error is True
        assert client.rule_calls == 1, fault
        assert fake_clock["sleeps"] == [], fault

    # 0 valid rules = deterministic configuration error, never served from the snapshot.
    empty = ScriptedSheetClient(rules=[])
    mgr._sheet_client = empty
    with pytest.raises(MasterSheetConfigError, match="returned 0 valid SOP rules"):
        asyncio.run(mgr.load_active_config(sheet_id="SHEET_E"))
    assert empty.rule_calls == 1

    # A rate-limited 403 is transient: retried, then the fresh snapshot answers.
    limited = ScriptedSheetClient(fail_rules=FakeHttpError(403, b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}'))
    mgr._sheet_client = limited
    cfg = asyncio.run(mgr.load_active_config(sheet_id="SHEET_E"))
    assert cfg.prompt_source.startswith("cache@") and limited.rule_calls == 5

    # Tab4 spot-check: empty tab keeps its supervisor-facing message and stays a ValueError.
    tab4 = ScriptedSheetClient(rules=[])
    with pytest.raises(ValueError, match="Tab4_Spot_Check.*is currently empty"):
        asyncio.run(_pm(tab4).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_E", probe_model=False))
    # Missing Tab4 (HTTP 400): one auto-create + one re-read, still a configuration error if it stays missing.
    missing_tab4 = ScriptedSheetClient(fail_rules=FakeHttpError(400, b"Unable to parse range"))
    with pytest.raises(MasterSheetConfigError, match="Cannot read tab"):
        asyncio.run(_pm(missing_tab4).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_E", probe_model=False))
    assert missing_tab4.ensured == 1 and missing_tab4.rule_calls == 2

    # gs:// workbook path: access error, corrupt workbook and empty rule tab all fail fast.
    gs_uri = "gs://cust-sop-bucket/sop/master_sheet.json"
    header = list(SHEET_RULE_HEADER)
    good_rows = [header] + rules_to_sheet_rows([SHEET_ONLY_RULE])[1:]
    gcs_ok = _FakeGcs(payload=_workbook(good_rows))
    gs_mgr = _pm(GoogleSheetsConfigClient(gcs_gateway=gcs_ok))
    gs_cfg = asyncio.run(gs_mgr.load_active_config(sheet_id=gs_uri))
    assert gs_cfg.prompt_source == "master_sheet/Prompt_vG" and [r.rule_id for r in gs_cfg.rules] == ["Z9"]
    for gcs in (
        _FakeGcs(error=WorkspaceAccessError("SOP configuration file not found (HTTP 404)")),
        _FakeGcs(payload=b"{not-json"),
        _FakeGcs(payload=_workbook([header])),
    ):
        clear_prompt_manager_caches()
        gs_mgr = _pm(GoogleSheetsConfigClient(gcs_gateway=gcs))
        asyncio.run(_seed_snapshot(gs_uri))
        fake_clock["sleeps"].clear()
        with pytest.raises(MasterSheetConfigError):
            asyncio.run(gs_mgr.load_active_config(sheet_id=gs_uri))
        assert gcs.calls == 1
        assert fake_clock["sleeps"] == []


async def _seed_snapshot(sheet_id: str) -> None:
    """Puts a fresh last-known-good snapshot in place so the test proves config errors bypass it."""
    await _pm(ScriptedSheetClient(tab0={"Active_Prompt_Version": "Prompt_vG"})).load_active_config(sheet_id=sheet_id)


# ---------------------------------------------------------------------------------------------
# 4. Error hierarchy + every caller degrades safely
# ---------------------------------------------------------------------------------------------


class _FakeReader:
    async def list_folder_videos(self, folder_id: str) -> List[VideoMetadataItem]:
        return [VideoMetadataItem(file_id="vid_1", filename="Footage1.mp4", width=1920, height=1080, duration_sec=120.0)]

    async def download_video_to_path(self, file_id: str, dest_path: Path) -> Path:
        dest_path.write_bytes(b"fake")
        return dest_path


def _service(tmp_path: Path, client: Any) -> AuditService:
    return AuditService(
        job_store=UserScopedJobStore(state_dir=tmp_path / "jobs"),
        ingestor=VideoIngestor(drive_reader=_FakeReader()),
        prompt_manager=_pm(client),
        reporter=WorkspaceReporter(gateway=None, enable_notification=False),
    )


def test_master_sheet_config_error_is_value_error_and_all_12_callers_safe(tmp_path, monkeypatch) -> None:
    from cctv_audit import server
    from cctv_audit.server import InternalJobExecuteRequest, internal_execute_job

    assert issubclass(MasterSheetConfigError, MasterSheetUnavailableError)
    assert issubclass(MasterSheetConfigError, ValueError) and issubclass(MasterSheetConfigError, RuntimeError)
    assert MasterSheetConfigError("x").is_config_error is True
    assert MasterSheetUnavailableError("y").is_config_error is False

    monkeypatch.setattr(config, "master_prompt_sheet_id", "SHEET_CALLERS")
    monkeypatch.setattr(config, "gcs_sop_uri", "")
    monkeypatch.setattr(pm_mod, "MASTER_SHEET_BACKOFF_BASES", (0.0, 0.0, 0.0, 0.0))

    async def _run() -> None:
        # ① preflight (Tab4 spot-check) -> REJECTED with 0 tokens on a transient outage.
        svc = _service(tmp_path / "a", ScriptedSheetClient(fail_rules=ConnectionResetError("reset")))
        rejected = await svc.preflight(user_id=USER, drive_url=FOLDER_URL, session_id="s1", target_prompt_tab=TAB4_SPOT_CHECK_TITLE)
        assert rejected.state == JobState.REJECTED and rejected.total_tokens_used == 0
        assert "unavailable" in (rejected.error_message or "")

        # ② start_audit: config error -> FAILED + needs_operator_fix, re-raised (never "started").
        svc = _service(tmp_path / "b", ScriptedSheetClient(fail_rules=FakeHttpError(404)))
        ready = await svc.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.READY))
        with pytest.raises(MasterSheetConfigError):
            await svc.start_audit(user_id=USER, job_id=ready.job_id)
        failed = await svc.jobs.get(USER, ready.job_id)
        assert failed.state == JobState.FAILED and failed.needs_operator_fix is True and failed.resume_count == 0
        #    restart after a transient outage counts as one resume and stays watchdog-eligible.
        svc.prompt_manager._sheet_client = ScriptedSheetClient(fail_tab0=FakeHttpError(503))
        retry_job = await svc.jobs.save(failed.model_copy(update={"needs_operator_fix": False}))
        with pytest.raises(MasterSheetUnavailableError) as exc_info:
            await svc.start_audit(user_id=USER, job_id=retry_job.job_id)
        assert not isinstance(exc_info.value, MasterSheetConfigError)
        again = await svc.jobs.get(USER, ready.job_id)
        assert again.state == JobState.FAILED and again.needs_operator_fix is False and again.resume_count == 1
        #    the GE / A2A turn answers with guidance instead of a JSON-RPC fault.
        monkeypatch.setattr(server, "audit_service", svc)

        async def _confirm(_text: str):
            from cctv_audit.turn import TurnAction, TurnDecision

            return TurnDecision(action=TurnAction.CONFIRM, job_id=ready.job_id)

        monkeypatch.setattr(server, "classify_turn_with_llm", _confirm)
        reply = await server._handle_conversation_turn(USER, "s1", "确认开始")
        assert reply.startswith("⚠️ ") and "unavailable" in reply

        # ③ sweep isolates one broken job from its healthy sibling.
        good_job = AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.FAILED)
        bad_job = AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.FAILED)

        async def _candidates(**_kw):
            return [bad_job, good_job]

        async def _start(*, user_id, job_id, wait_for_completion=False, **_kw):
            if job_id == bad_job.job_id:
                raise MasterSheetUnavailableError("sheet down")
            return good_job

        monkeypatch.setattr(svc.jobs, "list_recoverable_jobs", _candidates)
        monkeypatch.setattr(svc, "start_audit", _start)
        resumed = await svc.sweep_and_resume_stale_jobs()
        assert [j.job_id for j in resumed] == [good_job.job_id]

        # ④ get_status auto-heal: transient outage -> current job returned, no 500, no resume burnt;
        #    cloud_run_job executions are never auto-healed inside the Service container.
        svc = _service(tmp_path / "c", ScriptedSheetClient(fail_tab0=FakeHttpError(503)))
        stale = await svc.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.RUNNING))
        got = await svc.get_status(USER, stale.job_id, stale_timeout_sec=-1.0)
        assert got.state == JobState.RUNNING and got.resume_count == 0
        loads: List[str] = []

        async def _spy_load(job, **_kw):
            loads.append(job.job_id)
            raise AssertionError("must not load config for cloud_run_job executions")

        crj = await svc.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.RUNNING, execution_backend="cloud_run_job"))
        monkeypatch.setattr(svc, "_load_prompt_config_for_job", _spy_load)
        assert (await svc.get_status(USER, crj.job_id, stale_timeout_sec=-1.0)).state == JobState.RUNNING
        assert loads == []

        # ⑤ internal_execute_job persists FAILED before answering 500; Tier-1 never re-runs it locally.
        #    (A READY job: a RUNNING one would make this 1-job-per-container worker answer 429 busy.)
        svc = _service(tmp_path / "d", ScriptedSheetClient(fail_rules=FakeHttpError(403, b"forbidden")))
        running = await svc.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.READY))
        monkeypatch.setattr(server, "audit_service", svc)
        resp = await internal_execute_job(InternalJobExecuteRequest(user_id=USER, job_id=running.job_id, hold_connection=True))
        assert resp.status_code == 500
        body = json.loads(resp.body)
        assert body["needs_operator_fix"] is True and body["completed"] is False
        persisted = await svc.jobs.get(USER, running.job_id)
        assert persisted.state == JobState.FAILED and persisted.needs_operator_fix is True

        local_runs: List[str] = []

        async def _no_local_run(job, prompt_cfg):
            local_runs.append(job.job_id)

        monkeypatch.setenv("CLOUD_RUN_WORKER_URL", "https://worker.example.run.app")
        monkeypatch.setattr(svc, "_post_to_cloud_run_worker_sync", lambda *a, **k: False)
        monkeypatch.setattr(svc, "_run_detached_audit", _no_local_run)
        await svc._dispatch_or_run_detached(running, pm_mod.PromptModelConfig())
        assert local_runs == []
        #    M2-M-01: a TRANSIENT remote failure (503 -> FAILED, needs_operator_fix=False) must not be
        #    re-run in-process in FAILED state either (the watchdog owns the retry).
        svc_t = _service(tmp_path / "d2", ScriptedSheetClient(fail_tab0=FakeHttpError(503), fail_rules=FakeHttpError(503)))
        transient_job = await svc_t.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.READY))
        monkeypatch.setattr(server, "audit_service", svc_t)
        resp_t = await internal_execute_job(InternalJobExecuteRequest(user_id=USER, job_id=transient_job.job_id, hold_connection=True))
        assert resp_t.status_code == 500
        persisted_t = await svc_t.jobs.get(USER, transient_job.job_id)
        assert persisted_t.state == JobState.FAILED and persisted_t.needs_operator_fix is False
        monkeypatch.setattr(svc_t, "_post_to_cloud_run_worker_sync", lambda *a, **k: False)
        monkeypatch.setattr(svc_t, "_run_detached_audit", _no_local_run)
        await svc_t._dispatch_or_run_detached(transient_job, pm_mod.PromptModelConfig())
        assert local_runs == []
        monkeypatch.delenv("CLOUD_RUN_WORKER_URL")

        # ⑥ execute_scheduled_store_job: FAILED + ledger locks released + batch finalized exactly once.
        state_store = ScheduledStateStore(memory_store={})
        svc = _service(tmp_path / "e", ScriptedSheetClient(fail_rules=FakeHttpError(404)))
        job, batch_id = await _seed_store_job(svc, state_store)
        engine = ScheduledAuditEngine(audit_service=svc, state_store=state_store)
        finalized: List[str] = []
        real_finalize = engine.finalize_store_in_batch

        async def _spy_finalize(b_id, finished):
            finalized.append(finished.job_id)
            return await real_finalize(b_id, finished)

        monkeypatch.setattr(engine, "finalize_store_in_batch", _spy_finalize)
        summaries: List[Any] = []

        async def _summary(**kw):
            summaries.append(kw)
            return True

        monkeypatch.setattr(svc.reporter, "send_batch_summary_notification", _summary)
        statuses: List[str] = []

        async def _status(row_index, text, sheet_id=None):
            statuses.append(text)

        monkeypatch.setattr(svc.prompt_manager, "update_scheduled_rule_status", _status)
        finished = await engine.execute_scheduled_store_job(job_id=job.job_id, user_id=USER, batch_id=batch_id)
        assert finished.state == JobState.FAILED and finished.needs_operator_fix is True
        assert finalized == [job.job_id] and len(summaries) == 1
        assert _ledger_state(state_store, "vid_1") == FileLedgerState.FAILED
        rec = ScheduledBatchRecord.model_validate_json(state_store.read_text_with_generation(state_store.batch_key(batch_id))[0])
        assert rec.notification_sent and rec.status_written and rec.final_status_text == statuses[-1]

        #    transient failure inside a Cloud Run execution with an infra retry left: leave it for attempt 1.
        state_store2 = ScheduledStateStore(memory_store={})
        svc2 = _service(tmp_path / "f", ScriptedSheetClient(fail_tab0=FakeHttpError(503)))
        job2, batch2 = await _seed_store_job(svc2, state_store2)
        engine2 = ScheduledAuditEngine(audit_service=svc2, state_store=state_store2)
        finalized.clear()

        async def _spy_finalize2(b_id, finished):
            finalized.append(finished.job_id)
            return True

        monkeypatch.setattr(engine2, "finalize_store_in_batch", _spy_finalize2)
        monkeypatch.setenv("CLOUD_RUN_EXECUTION", "cctv-worker-abc12")
        monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "0")
        monkeypatch.setenv("CCTV_JOB_MAX_RETRIES", "1")
        pending = await engine2.execute_scheduled_store_job(job_id=job2.job_id, user_id=USER, batch_id=batch2)
        assert pending.state == JobState.RUNNING and finalized == []
        assert _ledger_state(state_store2, "vid_1") == FileLedgerState.DISPATCHED
        #    ...and on the last attempt the same failure is terminal.
        monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "1")
        final = await engine2.execute_scheduled_store_job(job_id=job2.job_id, user_id=USER, batch_id=batch2)
        assert final.state == JobState.FAILED and final.needs_operator_fix is False and finalized == [job2.job_id]
        assert _ledger_state(state_store2, "vid_1") == FileLedgerState.FAILED

    asyncio.run(_run())


async def _seed_store_job(svc: AuditService, state_store: ScheduledStateStore):
    video = VideoMetadataItem(file_id="vid_1", filename="Footage1.mp4", width=1920, height=1080, duration_sec=120.0)
    report = InspectFolderResponse(folder_id=FOLDER_ID, passed=True, total_videos=1, total_duration_sec=120.0,
                                   planned_segments_count=1, estimated_tokens=1, estimated_cost_usd=0.0,
                                   estimated_minutes=1.0, videos=[video], message_to_user="ok")
    batch_id = f"batch_{random.randint(10_000, 99_999)}"
    job = await svc.jobs.save(AuditJob(user_id=USER, folder_id=FOLDER_ID, state=JobState.RUNNING, batch_id=batch_id,
                                       execution_backend="cloud_run_job", preflight_report=report))
    rec = ScheduledBatchRecord(
        batch_id=batch_id, rule_id="RULE-01", rule_name="SG", row_index=2, root_folder_id=FOLDER_ID,
        root_folder_url=FOLDER_URL, supervisor_email=USER, local_date="2026-11-24",
        store_tasks={job.job_id: ScheduledStoreTask(job_id=job.job_id, user_id=USER, folder_id=FOLDER_ID,
                                                    folder_name="Store_01", video_file_ids=["vid_1"], video_count=1)},
    )
    state_store.write_text_cas(state_store.batch_key(batch_id), rec.model_dump_json(), if_generation_match=0)
    entry = FileLedgerEntry(file_id="vid_1", filename="Footage1.mp4", leaf_folder_id=FOLDER_ID, rule_id="RULE-01",
                            batch_id=batch_id, job_id=job.job_id, user_id=USER)
    key = state_store.file_ledger_key("vid_1")
    _raw, gen = state_store.read_text_with_generation(key)
    state_store.write_text_cas(key, entry.model_dump_json(), if_generation_match=gen)
    return job, batch_id


def _ledger_state(state_store: ScheduledStateStore, file_id: str) -> FileLedgerState:
    raw, _ = state_store.read_text_with_generation(state_store.file_ledger_key(file_id))
    return FileLedgerEntry.model_validate_json(raw).state


# ---------------------------------------------------------------------------------------------
# 5. Evidence MP4 upload: 3 attempts inside 165s, num_retries=0, fast-fail, stable short-hash names
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def upload_clock(monkeypatch):
    state = {"t": 50_000.0, "sleeps": []}
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, result=None):
        state["sleeps"].append(float(delay))
        state["t"] += float(delay)
        await real_sleep(0)
        return result

    monkeypatch.setattr(gcp_mod, "_upload_clock", lambda: state["t"])
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(random, "uniform", lambda a, b: (a + b) / 2.0)
    return state


class _Exec:
    def __init__(self, outcome: Any, log: List[int], on_call=None) -> None:
        self.outcome, self.log, self.on_call = outcome, log, on_call

    def execute(self, num_retries: int = 3):
        self.log.append(num_retries)
        if self.on_call is not None:
            self.on_call()
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _FakeDrive:
    def __init__(self, create_outcomes: List[Any], on_create=None) -> None:
        self.create_outcomes = list(create_outcomes)
        self.list_log: List[int] = []
        self.create_log: List[int] = []
        self.on_create = on_create

    def files(self):
        return self

    def list(self, **_kw):
        return _Exec({"files": []}, self.list_log)

    def create(self, **_kw):
        return _Exec(self.create_outcomes.pop(0), self.create_log, self.on_create)


def test_upload_evidence_mp4_respects_165s_thread_deadline_num_retries_zero_and_short_hash_name(
    tmp_path, monkeypatch, upload_clock
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

    def _gateway(drive: _FakeDrive, timeouts: List[Optional[float]]) -> GoogleWorkspaceGateway:
        gw = GoogleWorkspaceGateway()
        gw._drive_service = lambda timeout_sec=None: (timeouts.append(timeout_sec), drive)[1]  # type: ignore[method-assign]
        return gw

    # (1) Drive: 503, then an empty response, then success -> 3 attempts, dedup check on every attempt.
    timeouts: List[Optional[float]] = []
    drive = _FakeDrive([FakeHttpError(503, b"backendError"), {}, {"id": "abc"}])
    url = asyncio.run(_gateway(drive, timeouts).upload_evidence_mp4("sub1", clip))
    assert url == "https://drive.google.com/file/d/abc/view"
    assert drive.list_log == [0, 0, 0] and drive.create_log == [0, 0, 0]
    assert upload_clock["sleeps"] == [1.0, 2.0]
    assert all(t is not None and 2.0 <= t <= 65.0 for t in timeouts)

    # (2) Storage quota / access errors fail fast with 0 retries.
    upload_clock["sleeps"].clear()
    quota = _FakeDrive([FakeHttpError(403, b'{"error": {"errors": [{"reason": "storageQuotaExceeded"}]}}')])
    with pytest.raises(WorkspaceStorageQuotaError):
        asyncio.run(_gateway(quota, []).upload_evidence_mp4("sub1", clip))
    assert quota.create_log == [0] and upload_clock["sleeps"] == []
    permanent = _FakeDrive([FakeHttpError(400, b"badRequest")])
    assert asyncio.run(_gateway(permanent, []).upload_evidence_mp4("sub1", clip)) == ""
    assert permanent.create_log == [0] and upload_clock["sleeps"] == []

    # (3) Socket timeouts consume the budget: the 3rd attempt only gets what is left and the worker
    #     returns "" before the 165s deadline (callers wait 180s, so no orphaned upload thread).
    #     A 30 MiB (sparse) clip asks for max(35, 20 + 2 s/MB) = 80s, capped at 65s per attempt.
    big_clip = tmp_path / "big_clip.mp4"
    with big_clip.open("wb") as fh:
        fh.truncate(30 * 1024 * 1024)
    upload_clock["sleeps"].clear()
    budget_timeouts: List[Optional[float]] = []
    start = upload_clock["t"]
    slow = _FakeDrive(
        [socket.timeout("timed out")] * 3,
        on_create=lambda: upload_clock.__setitem__("t", upload_clock["t"] + float(budget_timeouts[-1])),
    )
    assert asyncio.run(_gateway(slow, budget_timeouts).upload_evidence_mp4("sub1", big_clip)) == ""
    assert len(slow.create_log) == 3
    # M2-M-03: each attempt opens a short (<=10s) dedup-list client, then a create client bounded by
    # what is left of the deadline after the list.
    assert budget_timeouts[0::2] == [10.0, 10.0, 10.0]
    assert budget_timeouts[1::2] == [65.0, 65.0, pytest.approx(29.0)]
    assert upload_clock["sleeps"] == [1.0, 2.0]
    assert upload_clock["t"] - start <= EVIDENCE_UPLOAD_DEADLINE_SEC < 180.0

    # (4) GCS: fresh file handle per attempt, retry on 5xx / network errors, fast-fail on 403.
    upload_clock["sleeps"].clear()
    payload = clip.read_bytes()
    posts: List[bytes] = []
    outcomes: List[Any] = [(503, b"busy"), urllib.error.URLError("connection reset"), (200, b"{}")]

    def _request(method, url, *, body=None, content_type="", content_length=None, timeout=60.0):
        if method == "GET":
            return 404, b""
        posts.append(body.read())
        assert timeout <= 65.0
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out

    gcs = GcsStorageGateway()
    monkeypatch.setattr(gcs, "_request", _request)
    gcs_url = asyncio.run(gcs.upload_evidence_mp4("gs://cust-bucket/store1/evidence", clip))
    assert "cust-bucket" in gcs_url and posts == [payload, payload, payload]
    assert upload_clock["sleeps"] == [1.0, 2.0]
    outcomes[:] = [(403, b"denied")]
    posts.clear()
    with pytest.raises(WorkspaceAccessError):
        asyncio.run(gcs.upload_evidence_mp4("gs://cust-bucket/store1/evidence", clip))
    assert len(posts) == 1
    outcomes[:] = [(400, b"bad")]
    posts.clear()
    assert asyncio.run(gcs.upload_evidence_mp4("gs://cust-bucket/store1/evidence", clip)) == ""
    assert len(posts) == 1

    # (5) Resume-stable, collision-free names; runtime-only fallback reason hidden from the schema.
    kw = dict(audit_id="job_abc", video_file_id="vid1", segment_index=3, rule_id="B5",
              timestamp_in_clip="02:15", evidence="scoop left in ice bin")
    name = build_evidence_clip_filename(**kw)
    assert name == build_evidence_clip_filename(**kw)
    assert name.startswith("job_abc_v00_s03_B5_0215_") and name.endswith(".mp4")
    assert len(name.rsplit("_", 1)[1]) == len("abcdef.mp4")
    assert build_evidence_clip_filename(**{**kw, "evidence": "staff B grabbed ice bare-handed"}) != name
    assert build_evidence_clip_filename(**kw, is_xvid=True).endswith("_xvid.mp4")
    finding_props = WindowResult.model_json_schema()["$defs"]["Finding"]["properties"]
    assert "clip_fallback_reason" not in finding_props
    assert Finding(rule_id="A2", clip_fallback_reason="upload_failed").model_dump()["clip_fallback_reason"] == "upload_failed"


def test_detached_audit_upload_fallback_reason_and_quota_fast_fail(tmp_path, monkeypatch) -> None:
    """`_run_detached_audit`: an empty upload falls back to the source video with
    `clip_fallback_reason="upload_failed"`; a storage-quota error fails the job fast (operator fix)."""
    media = tmp_path / "Footage1.mp4"
    media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)

    class _Auditor:
        async def analyze_segment(self, *, audit_id, folder_id, segment, prompt_cfg,
                                  prior_carryover_summary="", evidence_dir=None):
            clip = tmp_path / f"clip_{audit_id}.mp4"
            clip.write_bytes(b"clip")
            finding = Finding(rule_id="B5", disposition=Disposition.CONFIRMED, severity="RED_LINE",
                              timestamp_in_clip="00:30", evidence="scoop left in bin",
                              evidence_clip_local_path=str(clip)).sanitise()
            ledger = TokenLedgerRow(audit_id=audit_id, auditor_folder_id=folder_id, video_filename=segment.source_filename,
                                    video_duration_sec=segment.duration_sec, resolution="1920x1080",
                                    model_version_used="m", prompt_version_used="p", total_token_count=10)
            return WindowResult(findings=[finding]), ledger

    class _Gateway:
        def __init__(self, upload_outcome: Any) -> None:
            self.upload_outcome = upload_outcome
            self.upload_calls = 0

        async def probe_write_access(self, folder_id: str) -> str:
            return folder_id

        async def check_sheet_readable(self, sheet_id: str) -> str:
            return ""

        async def ensure_subfolder(self, parent_folder_id: str, name: str) -> str:
            return "evidence_sub"

        async def upload_evidence_mp4(self, subfolder_id: str, local_path: Path) -> str:
            self.upload_calls += 1
            if isinstance(self.upload_outcome, BaseException):
                raise self.upload_outcome
            return self.upload_outcome

        async def create_dual_tab_report_sheet(self, parent_folder_id, title, tab1_rows, tab2_rows, **_kw):
            return "sid", "https://docs.google.com/spreadsheets/d/sid/edit"

    class _PM:
        async def load_active_config(self, sheet_id=None):
            return pm_mod.PromptModelConfig(active_model_version="m", active_prompt_version="p",
                                            system_instruction="S", prompt_source="master_sheet/p")

    async def _run(upload_outcome: Any, sub: str) -> tuple[AuditJob, Any]:
        gateway = _Gateway(upload_outcome)
        svc = AuditService(
            job_store=UserScopedJobStore(state_dir=tmp_path / sub),
            ingestor=VideoIngestor(),
            prompt_manager=_PM(),  # type: ignore[arg-type]
            auditor=_Auditor(),  # type: ignore[arg-type]
            reporter=WorkspaceReporter(gateway=gateway, enable_notification=False),
        )
        item = VideoMetadataItem(file_id="vid_up", filename="Footage1.mp4", width=1920, height=1080,
                                 duration_sec=120.0, local_path=media)
        job = await svc.preflight(user_id=USER, drive_url=FOLDER_URL, preloaded_items=[item])
        return await svc.start_audit(user_id=USER, job_id=job.job_id, wait_for_completion=True), gateway

    done, done_gw = asyncio.run(_run("", "ok"))
    assert done.state == JobState.DONE and done.prompt_source == "master_sheet/p"
    ckpt_findings = [f for c in done.completed_segments.values() for f in c.findings]
    assert [f.clip_fallback_reason for f in ckpt_findings] == ["upload_failed"]
    assert ckpt_findings[0].evidence_drive_url == build_source_video_url("vid_up")
    # M2-H-02: a failed clip is uploaded exactly once (never re-uploaded by the reporter) and its
    # abandoned temp file is removed.
    assert done_gw.upload_calls == 1
    assert not Path(ckpt_findings[0].evidence_clip_local_path or "/nonexistent").exists()

    quota, _quota_gw = asyncio.run(_run(WorkspaceStorageQuotaError("Drive storage full"), "quota"))
    assert quota.state == JobState.FAILED and quota.needs_operator_fix is True
    assert "storage" in (quota.error_message or "").lower()


# ---------------------------------------------------------------------------------------------
# 6. 20x Full Jitter CAS, cross-container Tab2 guard + self-heal, > 15 store Chat cards
# ---------------------------------------------------------------------------------------------


def _done_job(job_id_hint: str = "") -> AuditJob:
    ledger = TokenLedgerRow(audit_id="a", auditor_folder_id=FOLDER_ID, video_filename="Footage1.mp4", video_duration_sec=60.0,
                            resolution="1920x1080", model_version_used="m", prompt_version_used="p",
                            total_token_count=1000, estimated_cost_usd=0.01)
    red = Finding(rule_id="A2", disposition=Disposition.CONFIRMED, severity="RED_LINE", evidence="Staff_A gloved").sanitise()
    normal = Finding(rule_id="A3", disposition=Disposition.CONFIRMED, severity="NORMAL", evidence="Staff_A <20s").sanitise()
    return AuditJob(
        user_id=USER, folder_id=FOLDER_ID, state=JobState.DONE, violations_found=2, total_tokens_used=1000,
        completed_segments={"vid_1:0": SegmentCheckpoint(file_id="vid_1", filename="Footage1.mp4", segment_index=0,
                                                         findings=[red, normal], ledger_row=ledger)},
    )


def test_finalize_batch_20x_full_jitter_cas_cross_container_status_guard_and_chat_over_15_stores(monkeypatch) -> None:
    # Full Jitter bounds: U(0, min(2.0, 0.05 * 2^a)); worst-case 20-attempt total = 31.15s.
    for attempt in range(BATCH_CAS_MAX_ATTEMPTS):
        for _ in range(25):
            assert 0.0 <= compute_full_jitter_backoff_sec(attempt) <= min(2.0, 0.05 * (2 ** attempt))
    monkeypatch.setattr(random, "uniform", lambda a, b: b)
    assert sum(compute_full_jitter_backoff_sec(a) for a in range(BATCH_CAS_MAX_ATTEMPTS)) == pytest.approx(31.15)

    sleeps: List[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, result=None):
        sleeps.append(float(delay))
        await real_sleep(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    summaries: List[dict] = []
    statuses: List[tuple] = []

    async def _summary(**kw):
        summaries.append(kw)
        return True

    async def _status(row_index, text, sheet_id=None):
        statuses.append((row_index, text))

    svc = SimpleNamespace(
        reporter=SimpleNamespace(send_batch_summary_notification=_summary),
        prompt_manager=SimpleNamespace(update_scheduled_rule_status=_status),
    )
    state_store = ScheduledStateStore(memory_store={})
    engine = ScheduledAuditEngine(audit_service=svc, state_store=state_store)
    finished = _done_job()
    batch_id = "batch_cas"
    rec = ScheduledBatchRecord(
        batch_id=batch_id, rule_id="RULE-01", rule_name="SG", row_index=2, root_folder_id=FOLDER_ID,
        root_folder_url=FOLDER_URL, supervisor_email=USER, local_date="2026-11-24",
        store_tasks={finished.job_id: ScheduledStoreTask(job_id=finished.job_id, user_id=USER, folder_id=FOLDER_ID,
                                                         folder_name="Store_01", video_count=1)},
    )
    state_store.write_text_cas(state_store.batch_key(batch_id), rec.model_dump_json(), if_generation_match=0)

    real_cas = state_store.write_text_cas
    collisions = {"left": 15, "calls": 0}

    def _contended_cas(key, text, *, if_generation_match):
        if key == state_store.batch_key(batch_id):
            collisions["calls"] += 1
            if collisions["left"] > 0:
                collisions["left"] -= 1
                raise PreconditionFailedError("412")
        return real_cas(key, text, if_generation_match=if_generation_match)

    monkeypatch.setattr(state_store, "write_text_cas", _contended_cas)
    monkeypatch.setattr(random, "uniform", lambda a, b: b)
    assert asyncio.run(engine.finalize_store_in_batch(batch_id, finished)) is True
    assert len(sleeps) == 15
    assert sleeps == [min(2.0, 0.05 * (2 ** a)) for a in range(15)]
    stored = ScheduledBatchRecord.model_validate_json(state_store.read_text_with_generation(state_store.batch_key(batch_id))[0])
    assert stored.progress_seq == 1 and stored.notification_sent and stored.status_written
    assert stored.final_status_text.startswith("✅ Completed") and statuses[-1] == (2, stored.final_status_text)
    assert stored.store_tasks[finished.job_id].red_line_count == 1
    assert len(summaries) == 1 and summaries[0]["store_summaries"][0]["red_line_count"] == 1

    # 20 collisions in a row: bounded, logged, False (left to the reconciler) -- never an endless loop.
    sleeps.clear()
    collisions.update(left=10_000, calls=0)
    assert asyncio.run(engine.finalize_store_in_batch(batch_id, _done_job())) is False
    assert collisions["calls"] == BATCH_CAS_MAX_ATTEMPTS and sum(sleeps) <= 31.15 + 1e-9

    # Cross-container Tab2 guard: no stale "🔄 Running" after the final status, nor behind a newer seq.
    statuses.clear()
    ok = asyncio.run(engine.write_batch_progress_status_if_current(batch_id, 2, "🔄 Running (stale)", my_progress_seq=0))
    assert ok is False and statuses == []
    live = rec.model_copy(update={"batch_id": "batch_live", "progress_seq": 3})
    real_cas(state_store.batch_key("batch_live"), live.model_dump_json(), if_generation_match=0)
    assert asyncio.run(engine.write_batch_progress_status_if_current("batch_live", 3, "🔄 Running 1/2", my_progress_seq=2)) is False
    assert asyncio.run(engine.write_batch_progress_status_if_current("batch_live", 3, "🔄 Running 2/2", my_progress_seq=3)) is True
    assert statuses == [(3, "🔄 Running 2/2")]

    # 15m tick self-heal re-applies the canonical final text over a stale progress text exactly once.
    statuses.clear()
    rule = ScheduledAuditRule(row_index=2, rule_id="RULE-01", root_folder_url=FOLDER_URL, root_folder_id=FOLDER_ID,
                              supervisor_email=USER, last_run_status="🔄 Running (Batch batch_cas) ...")
    assert asyncio.run(engine.self_heal_batch_final_statuses([rule])) == [batch_id]
    assert statuses == [(2, stored.final_status_text)]
    healed_rule = rule.model_copy(update={"last_run_status": stored.final_status_text})
    assert asyncio.run(engine.self_heal_batch_final_statuses([healed_rule])) == []

    # > 15 store Chat cards: compact summary + TOP 15 + overflow footer (well under Chat's widget limit).
    monkeypatch.setenv("CLOUD_RUN_WORKER_URL", "https://worker.example.run.app")
    posts: List[Dict[str, Any]] = []

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a: Any) -> bool:
            return False

        async def post(self, url: str, json: Dict[str, Any], **k: Any) -> _Resp:
            posts.append(json)
            return _Resp()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    reporter = WorkspaceReporter(webhook_url="https://chat.googleapis.com/v1/spaces/T/messages?key=k&token=t",
                                 enable_notification=True)
    start_stores = []
    for i in range(25):
        state = "QUEUED" if i in (3, 4, 5) else ("FAILED" if i == 20 else ("REJECTED" if i == 21 else "RUNNING"))
        start_stores.append({"folder_name": f"Store_{i:02d}", "job_id": f"j{i:02d}", "video_count": 1, "state": state,
                             "error_message": "below 720P" if state in ("FAILED", "REJECTED") else ""})
    assert asyncio.run(reporter.send_batch_start_notification(
        batch_id="batch_big", rule_id="RULE-01", rule_name="SG", supervisor_email=USER,
        root_folder_url=FOLDER_URL, store_summaries=start_stores)) is True
    start_card = posts[-1]
    start_str = json.dumps(start_card, ensure_ascii=False)
    start_widgets = start_card["cardsV2"][0]["card"]["sections"][0]["widgets"]
    assert len(start_widgets) <= 18
    assert "/portal" not in start_str
    assert "25 total (20 running / 3 queued / 2 blocked by preflight)" in start_str
    assert "⏳ Queued (waiting for concurrency slot)" in start_str
    assert "and 10 more store(s) queued in background" in start_str
    store_rows = [w for w in start_widgets if "decoratedText" in w and "Store #" in w["decoratedText"]["topLabel"]]
    assert len(store_rows) == 15
    assert store_rows[0]["decoratedText"]["topLabel"].startswith("Store #21") and "❌ Blocked by Preflight" in store_rows[0]["decoratedText"]["text"]

    done_stores = []
    for i in range(25):
        s = {"folder_name": f"Store_{i:02d}", "job_id": f"j{i:02d}", "video_count": 1, "state": "DONE",
             "violations_found": 0, "unverified_count": 0, "red_line_count": 0, "total_tokens_used": 100,
             "report_sheet_url": "https://docs.google.com/spreadsheets/d/s/edit"}
        if i == 22:
            s.update(state="FAILED", error_message="sheet unavailable")
        if i == 23:
            s.update(red_line_count=4, violations_found=5, unverified_count=2)
        if i == 24:
            s.update(violations_found=9, unverified_count=1)
        done_stores.append(s)
    assert asyncio.run(reporter.send_batch_summary_notification(
        batch_id="batch_big", rule_id="RULE-01", rule_name="SG", supervisor_email=USER,
        root_folder_url=FOLDER_URL, store_summaries=done_stores)) is True
    done_card = posts[-1]
    done_str = json.dumps(done_card, ensure_ascii=False)
    done_widgets = done_card["cardsV2"][0]["card"]["sections"][0]["widgets"]
    assert len(done_widgets) <= 19
    assert "🌐 Open Multi-Store HTML Review Workbench" in done_str and "/portal?batch=batch_big" in done_str
    assert "Violations</b>: 14 (1 store(s) with Red Lines)" in done_str
    assert "Pending Manual Check</b>: 3" in done_str
    assert "Total Tokens</b>: 2,500" in done_str  # read from total_tokens_used as well
    assert "➕ 10 additional store(s) completed cleanly" in done_str and "inspect all 25 stores" in done_str
    ranked = [w["decoratedText"]["topLabel"] for w in done_widgets if "decoratedText" in w and "Store #" in w["decoratedText"]["topLabel"]]
    assert len(ranked) == 15
    assert ranked[:3] == ["Store #23 · Job ID: j22 (FAILED)", "Store #24 · Job ID: j23 (DONE)", "Store #25 · Job ID: j24 (DONE)"]



# ---------------------------------------------------------------------------------------------
# 7. Round 1 referee regressions (M2-H-01 / M2-H-02 / M2-H-03 / M2-M-03)
# ---------------------------------------------------------------------------------------------


def test_self_heal_only_evaluates_newest_batch_per_rule_row() -> None:
    """M2-H-01: an older (<24h) completed batch never overwrites a newer running/completed batch."""
    statuses: List[tuple] = []

    async def _status(row_index, text, sheet_id=None):
        statuses.append((row_index, text))

    svc = SimpleNamespace(prompt_manager=SimpleNamespace(update_scheduled_rule_status=_status))
    now = 1_800_000_000.0

    def _batch(batch_id: str, created_at: float, **kw: Any) -> ScheduledBatchRecord:
        return ScheduledBatchRecord(
            batch_id=batch_id, rule_id="RULE-01", rule_name="SG", row_index=2, root_folder_id=FOLDER_ID,
            root_folder_url=FOLDER_URL, supervisor_email=USER, local_date="2026-11-24",
            created_at=created_at, updated_at=created_at + 1500.0, **kw,
        )

    def _engine(*records: ScheduledBatchRecord) -> ScheduledAuditEngine:
        store = ScheduledStateStore(memory_store={})
        for r in records:
            store.write_text_cas(store.batch_key(r.batch_id), r.model_dump_json(), if_generation_match=0)
        return ScheduledAuditEngine(audit_service=svc, state_store=store)

    # (a) Yesterday's completed batch (<24h old) + today's batch still running.
    yesterday = _batch("batch_yday", now - 86_000.0 - 1500.0, notification_sent=True, status_written=True,
                       final_status_text="✅ Completed (2026-11-23 Batch batch_yday) | Stores: 1/1")
    today = _batch("batch_today", now - 900.0)
    running_rule = ScheduledAuditRule(row_index=2, rule_id="RULE-01", root_folder_url=FOLDER_URL, root_folder_id=FOLDER_ID,
                                      supervisor_email=USER, last_run_status="🔄 Running (Batch batch_today, 0/1 stores)")
    assert asyncio.run(_engine(yesterday, today).self_heal_batch_final_statuses([running_rule], now_ts=now)) == []
    assert statuses == []
    #     Even if the newer record is missing (race), a progress text naming another batch is never overwritten.
    assert asyncio.run(_engine(yesterday).self_heal_batch_final_statuses([running_rule], now_ts=now)) == []
    assert statuses == []

    # (b) Older status_written=False batch + newer completed batch already shown on Tab2.
    old = _batch("batch_old", now - 20_000.0, notification_sent=True, status_written=False,
                 final_status_text="⚠️ Completed (2026-11-24 Batch batch_old) | Stores: 0/1")
    new_text = "✅ Completed (2026-11-24 Batch batch_new) | Stores: 1/1"
    new = _batch("batch_new", now - 5_000.0, notification_sent=True, status_written=True, final_status_text=new_text)
    done_rule = running_rule.model_copy(update={"last_run_status": new_text})
    assert asyncio.run(_engine(old, new).self_heal_batch_final_statuses([done_rule], now_ts=now)) == []
    assert statuses == []

    # The newest batch itself is still healed over its own stale progress text.
    stale_rule = running_rule.model_copy(update={"last_run_status": "🔄 Running (Batch batch_new, 0/1 stores)"})
    assert asyncio.run(_engine(old, new).self_heal_batch_final_statuses([stale_rule], now_ts=now)) == ["batch_new"]
    assert statuses == [(2, new_text)]


def test_publish_in_folder_report_degrades_on_upload_timeout_and_fast_fails_on_quota(tmp_path) -> None:
    """M2-H-02: a timed-out clip upload is marked `upload_failed` and the report is still created;
    findings that already failed / already have a URL are never re-uploaded; quota errors still raise."""

    class _Gw:
        def __init__(self, outcome: Any) -> None:
            self.outcome = outcome
            self.upload_calls = 0
            self.sheets = 0

        async def ensure_subfolder(self, parent_folder_id: str, name: str) -> str:
            return "evidence_sub"

        async def upload_evidence_mp4(self, subfolder_id: str, local_path: Path) -> str:
            self.upload_calls += 1
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

        async def create_dual_tab_report_sheet(self, parent_folder_id, title, tab1_rows, tab2_rows, **_kw):
            self.sheets += 1
            return "sid", "https://docs.google.com/spreadsheets/d/sid/edit"

    def _finding(name: str, **kw: Any) -> Finding:
        clip = tmp_path / name
        clip.write_bytes(b"clip")
        return Finding(rule_id="B5", disposition=Disposition.CONFIRMED, severity="RED_LINE", timestamp_in_clip="00:30",
                       evidence="scoop left in bin", evidence_clip_local_path=str(clip), **kw).sanitise()

    def _publish(gw: _Gw, findings: List[Finding]):
        reporter = WorkspaceReporter(gateway=gw, enable_notification=False)
        captured: List[Finding] = []
        real_build = reporter.build_tab1_rows

        def _spy(audit_id, video_name, fs):
            captured.extend(fs)
            return real_build(audit_id, video_name, fs)

        reporter.build_tab1_rows = _spy  # type: ignore[method-assign]
        art = asyncio.run(reporter.publish_in_folder_report(
            audit_id="job_x", user_email=USER, parent_folder_id=FOLDER_ID,
            findings_by_video=[("Footage1.mp4", findings)], ledger_rows=[], suppress_notification=True))
        return art, captured

    timeout_gw = _Gw(asyncio.TimeoutError())
    art, captured = _publish(timeout_gw, [_finding("c1.mp4")])
    assert art.report_sheet_id == "sid" and timeout_gw.sheets == 1 and timeout_gw.upload_calls == 1
    assert [f.clip_fallback_reason for f in captured] == ["upload_failed"]

    skip_gw = _Gw("https://drive.google.com/file/d/new/view")
    art, captured = _publish(skip_gw, [
        _finding("c2.mp4", clip_fallback_reason="upload_failed"),
        _finding("c3.mp4", evidence_drive_url="https://drive.google.com/file/d/old/view"),
    ])
    assert skip_gw.upload_calls == 0 and art.report_sheet_id == "sid"
    assert captured[1].evidence_drive_url == "https://drive.google.com/file/d/old/view"

    quota_gw = _Gw(WorkspaceStorageQuotaError("Drive storage full"))
    with pytest.raises(WorkspaceStorageQuotaError):
        _publish(quota_gw, [_finding("c4.mp4")])
    assert quota_gw.upload_calls == 1 and quota_gw.sheets == 0


def test_load_config_for_tab_never_silently_falls_back_and_tab4_auto_create_only_on_missing_400(monkeypatch, fake_clock) -> None:
    """M2-H-03: non-empty sheet_id + no client -> config error; Tab4 auto-create only on a missing-tab 400."""
    no_client = _pm(ScriptedSheetClient())
    no_client._sheet_client = None
    with pytest.raises(MasterSheetConfigError):
        asyncio.run(no_client.load_config_for_tab("Prompt_v1.0_Standard", sheet_id="SHEET_X", probe_model=False))
    with pytest.raises(MasterSheetConfigError):
        asyncio.run(no_client.load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_X", probe_model=False))
    # Only the explicit zero-GWS opt-out ("") may use the bundled baseline.
    bundled = asyncio.run(no_client.load_config_for_tab(config.default_prompt_version, sheet_id="", probe_model=False))
    assert bundled.prompt_source == "bundled_zero_gws" and bundled.rules

    # Transient faults: retried within the 45s budget, never an auto-create write.
    for fault in (ConnectionResetError("reset by peer"), FakeHttpError(503)):
        client = ScriptedSheetClient(fail_rules=fault)
        with pytest.raises(MasterSheetUnavailableError) as exc_info:
            asyncio.run(_pm(client).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_T4", probe_model=False))
        assert not isinstance(exc_info.value, MasterSheetConfigError), fault
        assert client.ensured == 0 and client.rule_calls == 5, fault

    # 403 / 404: 0 retries, no auto-create.
    for fault in (FakeHttpError(403, b"forbidden"), FakeHttpError(404, b"Requested entity was not found")):
        client = ScriptedSheetClient(fail_rules=fault)
        with pytest.raises(MasterSheetConfigError):
            asyncio.run(_pm(client).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_T4", probe_model=False))
        assert client.ensured == 0 and client.rule_calls == 1, fault

    # Missing tab (HTTP 400): one bounded auto-create + one re-read.
    missing = ScriptedSheetClient(fail_rules=FakeHttpError(400, b"Unable to parse range"))
    with pytest.raises(MasterSheetConfigError, match="Cannot read tab"):
        asyncio.run(_pm(missing).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_T4", probe_model=False))
    assert missing.ensured == 1 and missing.rule_calls == 2

    # Missing tab but the budget is (almost) spent: no auto-create write outside the deadline.
    class _SlowMissing(ScriptedSheetClient):
        async def read_prompt_tab_rules(self, sheet_id: str, tab_name: str) -> List[SopRuleItem]:
            fake_clock["t"] += 43.0
            return await super().read_prompt_tab_rules(sheet_id, tab_name)

    late = _SlowMissing(fail_rules=FakeHttpError(400, b"Unable to parse range"))
    with pytest.raises(MasterSheetConfigError):
        asyncio.run(_pm(late).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, model_version="m", sheet_id="SHEET_T4", probe_model=False))
    assert late.ensured == 0 and late.rule_calls == 1

    # A transient auto-create failure maps to MasterSheetUnavailableError (never a raw exception).
    class _EnsureFails(ScriptedSheetClient):
        async def ensure_master_sheet_validations(self, sheet_id: str, *, force: bool = False) -> bool:
            self.ensured += 1
            raise ConnectionResetError("reset during auto-create")

    flaky = _EnsureFails(fail_rules=FakeHttpError(400, b"Unable to parse range"))
    with pytest.raises(MasterSheetUnavailableError) as exc_info:
        asyncio.run(_pm(flaky).load_config_for_tab(TAB4_SPOT_CHECK_TITLE, sheet_id="SHEET_T4", probe_model=False))
    assert not isinstance(exc_info.value, MasterSheetConfigError)
    assert flaky.ensured == 1 and flaky.rule_calls == 1


def test_upload_create_and_post_are_clamped_to_remaining_deadline_after_dedup(tmp_path, monkeypatch, upload_clock) -> None:
    """M2-M-03: the dedup list/GET is short-bounded and create/POST only get what is left of 165s."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

    # --- Drive: the dedup list eats 20s of a 3rd attempt that only had 32s left.
    class _SlowListDrive(_FakeDrive):
        def __init__(self, list_cost: List[float], create_outcomes: List[Any], on_create=None) -> None:
            super().__init__(create_outcomes, on_create)
            self.list_cost = list(list_cost)

        def list(self, **_kw):
            cost = self.list_cost.pop(0)
            return _Exec({"files": []}, self.list_log, lambda: upload_clock.__setitem__("t", upload_clock["t"] + cost))

    def _gw(drive: _FakeDrive, timeouts: List[Optional[float]]) -> GoogleWorkspaceGateway:
        gw = GoogleWorkspaceGateway()
        gw._drive_service = lambda timeout_sec=None: (timeouts.append(timeout_sec), drive)[1]  # type: ignore[method-assign]
        return gw

    big_clip = tmp_path / "big_clip.mp4"
    with big_clip.open("wb") as fh:
        fh.truncate(30 * 1024 * 1024)
    timeouts: List[Optional[float]] = []
    start = upload_clock["t"]
    drive = _SlowListDrive(
        [0.0, 0.0, 20.0], [socket.timeout("timed out")] * 3,
        on_create=lambda: upload_clock.__setitem__("t", upload_clock["t"] + float(timeouts[-1])),
    )
    assert asyncio.run(_gw(drive, timeouts).upload_evidence_mp4("sub1", big_clip)) == ""
    # 3rd attempt: list client 10s, then create gets min(29, (32 - 20) - 2) = 10s instead of 29s.
    assert timeouts[4] == 10.0 and timeouts[5] == pytest.approx(10.0)
    assert upload_clock["t"] - start <= EVIDENCE_UPLOAD_DEADLINE_SEC < 180.0

    #     ...and if the list leaves < 5s, create is never started.
    upload_clock["sleeps"].clear()
    timeouts.clear()
    starved = _SlowListDrive([161.0], [{"id": "never"}])
    assert asyncio.run(_gw(starved, timeouts).upload_evidence_mp4("sub1", clip)) == ""
    assert starved.create_log == [] and len(starved.list_log) == 1

    # --- GCS: the dedup GET is bounded at 10s; the POST timeout shrinks by what the GET consumed.
    gcs_timeouts: List[tuple] = []
    get_cost = {"s": 0.0}

    def _request(method, url, *, body=None, content_type="", content_length=None, timeout=60.0):
        gcs_timeouts.append((method, timeout))
        if method == "GET":
            upload_clock["t"] += get_cost["s"]
            return 404, b""
        return 200, b"{}"

    gcs = GcsStorageGateway()
    monkeypatch.setattr(gcs, "_request", _request)
    get_cost["s"] = 140.0  # 165 - 140 = 25s left -> POST gets min(35, 23) = 23s
    assert asyncio.run(gcs.upload_evidence_mp4("gs://cust-bucket/store1/evidence", clip))
    assert gcs_timeouts[0] == ("GET", 10.0)
    assert gcs_timeouts[1][0] == "POST" and gcs_timeouts[1][1] == pytest.approx(23.0)

    gcs_timeouts.clear()
    get_cost["s"] = 161.0  # < 5s left after GET -> no POST at all
    assert asyncio.run(gcs.upload_evidence_mp4("gs://cust-bucket/store1/evidence", clip)) == ""
    assert [m for m, _ in gcs_timeouts] == ["GET"]


def test_gcs_workbook_download_uses_attempt_timeout(monkeypatch) -> None:
    """M2-L-01: `download_object_bytes(timeout_sec=...)` caps both socket timeouts."""
    seen: List[float] = []

    def _request(method, url, *, body=None, content_type="", content_length=None, timeout=60.0):
        seen.append(timeout)
        return (200, b'{"size": "4"}') if "fields=size" in url else (200, b"abcd")

    gcs = GcsStorageGateway()
    monkeypatch.setattr(gcs, "_request", _request)
    assert gcs.download_object_bytes("gs://cust-sop-bucket/sop/master_sheet.json", timeout_sec=6.0) == b"abcd"
    assert seen == [6.0, 6.0]
    seen.clear()
    assert gcs.download_object_bytes("gs://cust-sop-bucket/sop/master_sheet.json") == b"abcd"
    assert seen == [15.0, 30.0]
