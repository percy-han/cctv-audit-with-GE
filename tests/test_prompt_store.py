"""External prompt packs (`prompt_store`) and the v2.1 Tab0 switches."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path

import pytest

from cctv_audit import prompt_store as ps
from cctv_audit.prompt_manager import (
    DEFAULT_CHAGEE_V25_RULES,
    DEFAULT_VISUAL_SCAN_TARGETS,
    PromptManager,
    clear_prompt_manager_caches,
    parse_runtime_switches,
)

ROOT = Path(__file__).resolve().parent.parent
FROZEN_SHA256 = {
    "carryover_prefix.md": "3f54d5c8492a",
    "chat_router.md": "dafb7689a1ef",
    "eval_judge.md": "84bffc80394c",
    "face_contact_alert.md": "847ce0238052",
    "face_contacts.md": "cb0fa4628575",
    "override_block.yaml": "c8c5af585e54",
    "second_check.md": "305a3b7d60e5",
    "segment_task.md": "bca9abfcca2b",
    "sop_rules.yaml": "1bf3651e7491",
    "spot_check_scope_lock.md": "b985f1a0adb4",
    "system_prompt.md": "1d1020797042",
    "visual_scan_targets.yaml": "036ca96287a1",
}
GOOD_SYSTEM = "V {prompt_version}\n{visual_scan_targets}\n{step3_checklist_md}\n"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("PROMPT_PACK_ROOT", "gs://ws/prompts")
    clear_prompt_manager_caches()
    yield
    clear_prompt_manager_caches()


def _bucket(files: dict[str, object]):
    calls: list[str] = []

    def download(uri: str):
        calls.append(uri)
        value = files.get(uri.removeprefix("gs://ws/prompts/"))
        if isinstance(value, Exception):
            raise value
        return value.encode("utf-8") if isinstance(value, str) else value

    download.calls = calls
    return download


def _load(version: str, files: dict[str, object]) -> ps.PromptPack:
    return asyncio.run(ps.load_prompt_pack(version, download=_bucket(files)))


@pytest.mark.parametrize("version", ["", "  ", "bundled", "BUNDLED"])
def test_default_version_never_touches_storage(version) -> None:
    download = _bucket({})
    pack = asyncio.run(ps.load_prompt_pack(version, download=download))
    assert pack is ps.bundled_pack() and pack.warning == "" and download.calls == []


def test_pack_with_one_file_keeps_the_factory_copy_of_the_others() -> None:
    pack = _load("v2", {"v2/system_prompt.md": GOOD_SYSTEM.replace("\n", "\r\n")})
    assert pack.version == "v2" and pack.warning == ""
    assert pack.text(ps.SYSTEM_PROMPT) == GOOD_SYSTEM
    assert pack.text(ps.SEGMENT_TASK) == ps.bundled_pack().text(ps.SEGMENT_TASK)


def test_sop_rules_can_never_come_from_a_pack() -> None:
    pack = _load("v2", {"v2/system_prompt.md": GOOD_SYSTEM, "v2/sop_rules.yaml": "- rule_id: X1\n"})
    assert pack.text(ps.SOP_RULES) == ps.bundled_pack().text(ps.SOP_RULES)


@pytest.mark.parametrize(
    "files, reason",
    [
        ({}, "no prompt file found"),
        ({"v2/system_prompt.md": "  \n"}, "is empty"),
        ({"v2/system_prompt.md": "no placeholders"}, "lacks required placeholder"),
        ({"v2/visual_scan_targets.yaml": "- subject: [oops"}, "not valid YAML"),
        ({"v2/visual_scan_targets.yaml": "[]"}, "must be a list"),
        ({"v2/override_block.yaml": "header: x"}, "lacks text for"),
        ({"v2/system_prompt.md": b"\xff\xfe\x00bad"}, "not UTF-8"),
        ({"v2/system_prompt.md": RuntimeError("HTTP 503")}, "HTTP 503"),
    ],
)
def test_bad_version_falls_back_to_the_built_in_prompts_with_a_warning(files, reason) -> None:
    pack = _load("v2", files)
    assert pack.version == ps.BUNDLED_VERSION and dict(pack.files) == dict(ps.bundled_pack().files)
    assert reason in pack.warning and "built-in prompts" in pack.warning


@pytest.mark.parametrize("version", ["../secret", "a/b", "v 2", "-x"])
def test_version_name_cannot_leave_the_prompt_folder(version) -> None:
    download = _bucket({})
    pack = asyncio.run(ps.load_prompt_pack(version, download=download))
    assert pack.warning and download.calls == []


def test_broken_edit_keeps_the_last_good_copy(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr(ps.time, "monotonic", lambda: now[0])
    assert _load("v2", {"v2/system_prompt.md": GOOD_SYSTEM}).warning == ""
    now[0] += 30  # inside the cache window: storage is not read again
    assert _load("v2", {}).text(ps.SYSTEM_PROMPT) == GOOD_SYSTEM
    now[0] += 61
    pack = _load("v2", {"v2/system_prompt.md": "broken"})
    assert pack.version == "v2" and pack.text(ps.SYSTEM_PROMPT) == GOOD_SYSTEM
    assert "last good copy" in pack.warning


def test_fill_is_single_pass_and_keeps_other_braces() -> None:
    assert ps.fill('{a} {b} {"json": 1}', a="{b}", b="B") == '{b} B {"json": 1}'
    assert ps.fill("{prompt_version}|{step3_checklist_md}|{x}", prompt_version=1, step3_checklist_md=2) == "1|2|{x}"


def test_eval_judge_reads_the_same_on_both_scoring_paths() -> None:
    from eval.score_run import JUDGE_TEMPLATE, sdk_prompt_template

    values = {"reference": 'R {response} {"a": 1}', "response": "C {x}"}
    assert sdk_prompt_template(JUDGE_TEMPLATE).format(**values) == ps.fill(JUDGE_TEMPLATE, **values)
    assert '{{"score"' in sdk_prompt_template(JUDGE_TEMPLATE) and '{"score"' in ps.fill(JUDGE_TEMPLATE, **values)


def test_shipped_wording_is_frozen() -> None:
    """These files are the factory copy customers roll back to. Tune wording in a GCS pack instead; when a
    release really changes a file, update its hash here on purpose."""
    digest = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:12] for p in sorted(ps.BUNDLED_PROMPT_DIR.iterdir())
    }
    assert digest == FROZEN_SHA256


class _Resp:
    def __init__(self, exc=None):
        self.exc = exc

    def download_object_bytes(self, uri, timeout_sec=None):
        assert timeout_sec and timeout_sec <= 10
        if self.exc:
            raise self.exc
        return b"x"


def test_only_a_missing_object_falls_back_per_file(monkeypatch) -> None:
    from cctv_audit import gcs_gateway as gg

    monkeypatch.setattr(gg, "GcsStorageGateway", lambda: _Resp(gg.GcsObjectNotFoundError("gone")))
    assert ps._default_download("gs://b/x") is None
    monkeypatch.setattr(gg, "GcsStorageGateway", lambda: _Resp(gg.WorkspaceAccessError("HTTP 403")))
    with pytest.raises(gg.WorkspaceAccessError):
        ps._default_download("gs://b/x")


def test_pack_is_readable_through_the_real_storage_gateway(monkeypatch) -> None:
    """The gateway refuses the service's internal folders (`config/`): the default root must not be one."""
    from cctv_audit import gcs_gateway as gg
    from cctv_audit.config import config

    monkeypatch.delenv("PROMPT_PACK_ROOT")
    monkeypatch.setattr(config, "gcs_sop_uri", "gs://workspace-bucket/sop/master_sheet.xlsx", raising=False)
    monkeypatch.setattr(gg.GcsStorageGateway, "_principal", lambda self: "sa@example.com", raising=False)
    seen: list[str] = []

    def _request(self, method, url, **_kw):
        seen.append(url)
        if "segment_task.md" not in url:
            return 404, b"{}"
        return 200, (b'{"size": "9"}' if "fields=size" in url else ps.bundled_pack().text(ps.SEGMENT_TASK).encode() + b" EDITED")

    monkeypatch.setattr(gg.GcsStorageGateway, "_request", _request)
    pack = asyncio.run(ps.load_prompt_pack("v2"))
    assert pack.warning == "" and pack.version == "v2" and pack.text(ps.SEGMENT_TASK).endswith("EDITED")
    assert seen and all("workspace-bucket" in u and "prompts%2Fv2%2F" in u for u in seen)


def test_chat_router_prompt_follows_the_pack_and_never_blocks_a_turn(monkeypatch) -> None:
    import cctv_audit.server as srv

    pm = srv.audit_service.prompt_manager

    async def _packed():
        return ps.PromptPack(version="v2", files={**ps.bundled_pack().files, ps.CHAT_ROUTER: "ROUTER V2"})

    async def _bundled():
        return ps.bundled_pack()

    async def _broken():
        raise RuntimeError("sheet down")

    for loader, want in ((_packed, "ROUTER V2"), (_bundled, ""), (_broken, "")):
        monkeypatch.setattr(pm, "load_active_prompt_pack", loader)
        assert asyncio.run(srv._chat_router_prompt()) == want


def test_every_shipped_file_is_valid_and_listed() -> None:
    names = {p.name for p in ps.BUNDLED_PROMPT_DIR.iterdir()}
    assert names == {*ps.PACK_FILES, ps.SOP_RULES}
    assert len(DEFAULT_CHAGEE_V25_RULES) == 24 and len(DEFAULT_VISUAL_SCAN_TARGETS) == 10


def test_no_prompt_text_is_left_in_the_service_code() -> None:
    probes = {
        "system prompt": "PPE State Persistence Principle",
        "segment task": ps.bundled_pack().text(ps.SEGMENT_TASK).splitlines()[0][:60],
        "chat router": "You are the conversation turn router",
        "sop rules": "high-risk cross-contamination triggers",
    }
    code = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "cctv_audit").glob("*.py")}
    for label, probe in probes.items():
        assert [n for n, text in code.items() if probe in text] == [], label


# ───────────────────────── Tab0 switches ─────────────────────────


def test_missing_rows_leave_everything_off() -> None:
    for pointers in (None, {}, {"Active_Model_Version": "gemini-3.8-flash"}):
        s = parse_runtime_switches(pointers)
        assert (s.system_prompt_version, s.second_check_model, s.face_contact_list, s.never_report_items, s.warnings) == (
            "", "", False, [], [],
        )


def test_switch_values() -> None:
    s = parse_runtime_switches(
        {
            "System_Prompt_Version": " v2 ",
            "Second_Check_Model": "Gemini-4-Argon",
            "Face_Contact_List": "on",
            "Never_Report_Items": "c4:leaning，C8 , C4:LEANING",
        }
    )
    assert s.system_prompt_version == "v2" and s.second_check_model == "gemini-4-argon"
    assert s.face_contacts_active and s.never_report_items == ["C4:LEANING", "C8"] and s.warnings == []


@pytest.mark.parametrize(
    "pointers, text",
    [
        ({"Second_Check_Model": "claude"}, "not a Gemini model name"),
        ({"Face_Contact_List": "maybe"}, "must be ON or OFF"),
        ({"Face_Contact_List": "ON"}, "both are needed"),
        ({"Never_Report_Items": "leaning on the bar"}, "ignored"),
    ],
)
def test_unreadable_switch_stays_off_and_warns(pointers, text) -> None:
    s = parse_runtime_switches(pointers)
    assert not s.second_check_model and not s.face_contacts_active and s.never_report_items == []
    assert len(s.warnings) == 1 and text in s.warnings[0]


class _Sheet:
    def __init__(self, pointers):
        self.pointers = {"Active_Prompt_Version": "Prompt_v1.0_Standard", **pointers}

    async def read_tab0_pointers(self, _sheet_id):
        return dict(self.pointers)

    async def read_prompt_tab_rules(self, _sheet_id, _tab):
        return list(DEFAULT_CHAGEE_V25_RULES)


def _active_config(monkeypatch, pointers, files):
    monkeypatch.setattr(ps, "_default_download", _bucket(files))
    pm = PromptManager(sheet_client=_Sheet(pointers))

    async def _probe(_model):
        return None

    monkeypatch.setattr(pm, "_probe_single_model", _probe)
    return asyncio.run(pm.load_active_config(sheet_id="SHEET_PACK_TEST_0000000000"))


def test_tab0_picks_the_pack_and_rolls_back(monkeypatch) -> None:
    files = {"v2/system_prompt.md": "MARK-V2 " + GOOD_SYSTEM}
    before = _active_config(monkeypatch, {}, files)
    v2 = _active_config(monkeypatch, {"System_Prompt_Version": "v2"}, files)
    after = _active_config(monkeypatch, {"System_Prompt_Version": ""}, files)
    assert v2.system_instruction.startswith("MARK-V2") and v2.system_prompt_version == "v2"
    assert after.system_instruction == before.system_instruction and after.system_prompt_version == "bundled"
    assert not v2.model_fallback_warning
    assert v2.prompt_source.endswith("+prompts/v2") and before.prompt_source == after.prompt_source


def test_unusable_pack_is_reported_and_the_audit_still_runs(monkeypatch) -> None:
    cfg = _active_config(monkeypatch, {"System_Prompt_Version": "nope"}, {})
    assert cfg.system_instruction == _active_config(monkeypatch, {}, {}).system_instruction
    assert "nope" in (cfg.model_fallback_warning or "")
    assert "prompt_pack" not in cfg.model_dump(mode="json")


def test_required_placeholders_are_the_ones_the_code_fills() -> None:
    for name, wanted in ps.REQUIRED_PLACEHOLDERS.items():
        assert set(wanted) <= set(re.findall(r"\{[a-z_0-9]+\}", ps.bundled_pack().text(name))), name
