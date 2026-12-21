"""Pasted-link cleanup: Gemini Enterprise Markdown escapes, invisible characters, wrappers.

Background: GE's web composer escapes `_` as `\\_` when a message is sent, so a Drive folder ID
such as `1ExampleStoreFolderIdAbC-_xyz0123` arrived as `...AbC-\\_xyz0123` and preflight failed with
"Folder not found". These tests pin both the fixes and the no-regression guarantees.
"""

from __future__ import annotations

import pytest

from cctv_audit.link_text import canonical_link_text, clean_pasted_link, unescape_markdown
from cctv_audit.prompt_manager import _extract_scheduled_folder_id
from cctv_audit.turn import TurnAction, TurnDecision, verify_url_verbatim
from cctv_audit.video_ingestor import extract_drive_id

FID = "1ExampleStoreFolderIdAbC-_xyz0123"  # placeholder with `-` and `_`, like real Drive IDs


@pytest.mark.parametrize(
    "raw",
    [
        # Markdown escapes added by the GE composer
        "https://drive.google.com/drive/u/1/folders/1ExampleStoreFolderIdAbC-\\_xyz0123",
        "https://drive.google.com/drive/folders/1ExampleStoreFolderIdAbC-\\_xyz0123?usp=drive\\_link",
        "https://drive.google.com/drive/folders/1ExampleStoreFolderIdAbC\\-\\_xyz0123",
        "1ExampleStoreFolderIdAbC-\\_xyz0123",
        # wrappers (the backtick workaround), quotes, angle brackets
        f"`https://drive.google.com/drive/u/1/folders/{FID}`",
        f"`{FID}`",
        f"\"https://drive.google.com/drive/folders/{FID}\"",
        f"<https://drive.google.com/drive/folders/{FID}>",
        # invisible characters from copy-paste
        "https://drive.google.com/drive/folders/1ExampleStore\u200bFolderIdAbC-_xyz0123",
        f"\ufeffhttps://drive.google.com/drive/folders/{FID}\u200e",
        # punctuation glued to the link in a Chinese sentence
        f"https://drive.google.com/drive/folders/{FID}\uff0c\u8c22\u8c22",
        f"https://drive.google.com/drive/folders/{FID}\u3002",
        f"https://drive.google.com/drive/folders/{FID}\uff09",
        # percent-encoded `_`
        "https://drive.google.com/drive/folders/1ExampleStoreFolderIdAbC-%5Fxyz0123",
    ],
)
def test_extract_drive_id_recovers_altered_links(raw: str) -> None:
    assert extract_drive_id(raw) == FID


@pytest.mark.parametrize(
    "raw, expected",
    [
        (f"https://drive.google.com/drive/folders/{FID}", FID),
        (f"https://drive.google.com/drive/u/0/folders/{FID}?resourcekey=0-Ab_c-D&usp=drive_link", FID),
        (f"https://drive.google.com/file/d/{FID}/view?usp=sharing", FID),
        (f"https://drive.google.com/open?id={FID}", FID),
        (f"https://drive.google.com/drive/folders/{FID}?usp=drive_link:1-Bau Cat", FID),
        (f"https://drive.google.com/drive/folders/{FID}:1-Bau Cat]", FID),
        ("https://drive.google.com/file/d/FILE123/view", "FILE123"),
        ("https://drive.google.com/open?id=OPEN42", "OPEN42"),
        (FID, FID),
        ("gs://my-bkt/\u95e8\u5e97 A/2026/", "gs://my-bkt/\u95e8\u5e97 A/2026"),
        ("gs://my-bkt/SG-store1/(A)", "gs://my-bkt/SG-store1/(A)"),
        ("gs://my-bkt/\u65b0\u52a0\u5761\uff0c\u4e4c\u8282\u8def\u5e97", "gs://my-bkt/\u65b0\u52a0\u5761\uff0c\u4e4c\u8282\u8def\u5e97"),
        ("https://storage.cloud.google.com/my-bkt/a.b_c-d", "gs://my-bkt/a.b_c-d"),
    ],
)
def test_extract_drive_id_leaves_normal_links_unchanged(raw: str, expected: str) -> None:
    assert extract_drive_id(raw) == expected


def test_gcs_path_markdown_escape_is_undone() -> None:
    assert extract_drive_id("gs://my-bkt/SG\\_store1") == "gs://my-bkt/SG_store1"


def test_unescape_only_touches_backslash_before_ascii_punctuation() -> None:
    assert unescape_markdown("a\\_b\\-c\\*d") == "a_b-c*d"
    assert unescape_markdown("a\\nb\\9c\\\u4e2d") == "a\\nb\\9c\\\u4e2d"  # letters/digits/CJK kept
    assert canonical_link_text("x\u200by\ufeff") == "xy"
    assert clean_pasted_link("  `abc`  ") == "abc"


def _inspect(url: str) -> TurnDecision:
    return TurnDecision(action=TurnAction.INSPECT, drive_url=url, reply_summary="Running preflight.")


def test_verify_url_verbatim_accepts_router_unescaping_but_still_blocks_hallucinations() -> None:
    raw_turn = (
        "[Full Daily Audit] Please audit store videos: "
        "https://drive.google.com/drive/u/1/folders/1ExampleStoreFolderIdAbC-\\_xyz0123"
    )
    escaped = "https://drive.google.com/drive/u/1/folders/1ExampleStoreFolderIdAbC-\\_xyz0123"
    unescaped = f"https://drive.google.com/drive/u/1/folders/{FID}"
    assert verify_url_verbatim(_inspect(escaped), raw_turn).action == TurnAction.INSPECT
    assert verify_url_verbatim(_inspect(unescaped), raw_turn).action == TurnAction.INSPECT
    one_char_off = "https://drive.google.com/drive/u/1/folders/1ExampleStoreFolderIdAbC-_xyz0124"
    assert verify_url_verbatim(_inspect(one_char_off), raw_turn).action == TurnAction.UNCLEAR
    other = "https://drive.google.com/drive/folders/1AbCDefGhIjKlMnOpQrStUvWxYz"
    assert verify_url_verbatim(_inspect(other), raw_turn).action == TurnAction.UNCLEAR


@pytest.mark.parametrize("invisible_only", ["\u200b", "\ufeff", "\u200e", "\u00ad", "\u2060", "\u200b\ufeff"])
def test_verify_url_verbatim_rejects_candidate_that_is_only_invisible_chars(invisible_only: str) -> None:
    assert verify_url_verbatim(_inspect(invisible_only), "hello world no url").action == TurnAction.UNCLEAR


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("gs://my-bkt/store<1>", "gs://my-bkt/store<1>"),  # unmatched `<`...`>` inside: untouched
        ("gs://my-bkt/store'", "gs://my-bkt/store'"),  # lone trailing quote: untouched
        ("`gs://my-bkt/stores`", "gs://my-bkt/stores"),  # matched backticks: removed
    ],
)
def test_wrapper_stripping_only_removes_matched_pairs(raw: str, expected: str) -> None:
    assert extract_drive_id(raw) == expected


def test_scheduled_root_folder_ignores_invisible_characters() -> None:
    assert _extract_scheduled_folder_id(
        "https://drive.google.com/drive/folders/1ExampleStore\u200bFolderIdAbC-_xyz0123"
    ) == FID
    assert _extract_scheduled_folder_id(f"https://drive.google.com/drive/u/1/folders/{FID}") == FID
    assert _extract_scheduled_folder_id("gs://my-bkt/stores") == "gs://my-bkt/stores"
    assert _extract_scheduled_folder_id("gs://my-bkt/a\\_b") == "gs://my-bkt/a\\_b"  # Sheets: no unescape
