"""Pasted-link cleanup (`link_text.py`), dependency-free so every parser can share it.

Why this exists: a supervisor copies a correct Google Drive link, but by the time it reaches us
the chat client may have changed it:

* Gemini Enterprise's web composer converts the message to Markdown on send and escapes every
  `_` as `\\_` (e.g. `.../folders/1Example...AbC-\\_xyz`), so the Drive ID no longer exists.
* Copying from Feishu / WeChat / Docs can carry invisible characters (zero-width space, BOM,
  bidi marks) inside or around the link; they look identical on screen.
* Users wrap links in backticks (the workaround for the escaping above) or quotes.

The helpers below only undo those changes. They never touch letters, digits, `-`, `_`, `/`, `.`,
`?`, `=`, `&` or `%`, so a link that arrives unchanged comes out unchanged.
"""

from __future__ import annotations

import re

# Characters with no visible glyph that clipboard / IM apps insert into copied text. None of them
# can appear in a Drive ID or URL; GCS object names may legally contain them but no store-folder
# naming convention uses them.
_INVISIBLE_CHARS_RE = re.compile(
    "["
    "\u00ad"  # soft hyphen
    "\u180e"  # Mongolian vowel separator
    "\u200b-\u200f"  # zero-width space / non-joiner / joiner, LRM, RLM
    "\u202a-\u202e"  # bidi embedding / override marks
    "\u2060-\u2064"  # word joiner, invisible operators
    "\u2066-\u2069"  # bidi isolates
    "\ufeff"  # BOM / zero-width no-break space
    "]"
)

# CommonMark backslash escape: a backslash before ASCII punctuation. Only the backslash is
# removed (`\\_` -> `_`, `\\-` -> `-`); a backslash before a letter, digit or non-ASCII character
# is left alone.
_MARKDOWN_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")

# Wrappers users put around a pasted link (Markdown inline code, quotes, angle brackets). Only a
# matched pair is removed, so a GCS object name ending in `'` or `>` is left alone.
_WRAPPER_PAIRS = (("`", "`"), ("'", "'"), ('"', '"'), ("<", ">"))


def strip_invisible_chars(text: str) -> str:
    """`text` without zero-width / bidi / BOM characters."""
    return _INVISIBLE_CHARS_RE.sub("", text or "")


def unescape_markdown(text: str) -> str:
    """Undoes Markdown backslash escapes (`\\_` -> `_`); other backslashes stay."""
    return _MARKDOWN_ESCAPE_RE.sub(r"\1", text or "")


def canonical_link_text(text: str) -> str:
    """Invisible characters removed and Markdown escapes undone (used for verbatim matching)."""
    return unescape_markdown(strip_invisible_chars(text))


def clean_pasted_link(text: str) -> str:
    """`canonical_link_text` plus surrounding whitespace and matched wrapper pairs stripped."""
    cleaned = canonical_link_text(text).strip()
    stripped = True
    while stripped and len(cleaned) >= 2:
        stripped = False
        for opener, closer in _WRAPPER_PAIRS:
            if cleaned.startswith(opener) and cleaned.endswith(closer):
                cleaned = cleaned[len(opener) : -len(closer)].strip()
                stripped = True
                break
    return cleaned
