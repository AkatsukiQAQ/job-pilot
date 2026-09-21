"""Stable aliases for the ``*_public`` columns.

``email_message.subject_public`` / ``snippet_public`` / ``from_name_public`` are the only text
columns the MCP tools and the e-mail search may read, so addresses, phone numbers, URLs and
recruiter names are replaced with stable aliases at ingest (REQUIREMENTS 3.8). The raw columns
stay local. Step 2a has no LLM, so only the forward direction is needed.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterable

from jobpilot.domain import PiiKind
from jobpilot.store.repo import PiiRepo
from jobpilot.textutil import has_cjk, nfkc

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# International and Japanese domestic shapes; kept deliberately narrow so ordinary numbers
# (dates, amounts, meeting ids) are not swallowed.
_PHONE_RE = re.compile(r"(?<![\w-])(?:\+\d{1,3}[\d -]{7,14}\d|0\d{1,4}-\d{1,4}-\d{3,4})(?![\w-])")

# A Latin personal name: exactly two capitalised alphabetic words, allowing the apostrophe and
# hyphen that appear in names like O'Brien or Sainte-Marie.
_LATIN_NAME_RE = re.compile(r"^[A-Z][a-z'-]{1,19}\s+[A-Z][a-z'-]{1,19}$")
_LATIN_LETTER_RE = re.compile("[A-Za-z]")
# A CJK personal name is recognised structurally instead of by a character class, so this module
# carries no CJK literals (tests/test_regions.py guards that).
_CJK_NAME_PART_LEN = 4


def value_hash(kind: PiiKind, value: str) -> str:
    """sha256(kind || 0x00 || NFKC-casefolded value); matches the pii_aliases column comment."""
    payload = f"{kind.value}\x00{nfkc(value).casefold()}".encode()
    return hashlib.sha256(payload).hexdigest()


def scrub_text(conn: sqlite3.Connection, text: str | None) -> str:
    """Replace URLs, addresses and phone numbers with stable aliases. Order matters: a URL may
    contain an ``@`` and an address contains digits, so the broadest pattern runs first."""
    if not text:
        return ""
    repo = PiiRepo(conn)

    def alias(kind: PiiKind, raw: str) -> str:
        return repo.alias_for(kind, value_hash(kind, raw))

    out = _URL_RE.sub(lambda m: alias(PiiKind.URL, m.group(0)), text)
    out = _EMAIL_RE.sub(lambda m: alias(PiiKind.EMAIL, m.group(0)), out)
    return _PHONE_RE.sub(lambda m: alias(PiiKind.PHONE, m.group(0)), out)


def _address_echoes_name(address: str | None, candidate: str) -> bool:
    """True when the mailbox local part repeats the display name, as personal mail does.

    "Jane Doe" <jane.doe@acme.example> corroborates itself; "Nimbus Labs" <no-reply@ashbyhq.com>
    does not. Without this check the two are the same shape -- two capitalised words -- and a
    company would be aliased away.
    """
    if not address or "@" not in address:
        return False
    local = re.sub(r"[^a-z0-9]", "", address.split("@", 1)[0].casefold())
    tokens = [re.sub(r"[^a-z]", "", part.casefold()) for part in candidate.split()]
    tokens = [t for t in tokens if len(t) >= 2]
    return bool(tokens) and all(t in local for t in tokens)


def looks_like_person(
    name: str, *, address: str | None = None, suffix_tokens: Iterable[str] = ()
) -> bool:
    """Conservative personal-name test for a sender display name.

    Two shapes qualify. A Latin name needs the address to back it up, because "Nimbus Labs" and
    "Jane Doe" are structurally identical. A CJK name is accepted on shape alone: an internal
    space between two short ideographic groups is a family-and-given-name convention, and the
    legal-form check above has already removed the company spellings that use one.

    Under-aliasing is the safe failure here: a wrongly aliased company name would disappear from
    the e-mail search, while a recruiter's name that slips through is still only ever shown to
    the user on their own machine.
    """
    candidate = nfkc(name).strip()
    if not candidate or any(ch.isdigit() for ch in candidate):
        return False
    folded = candidate.casefold()
    if any(token and nfkc(token).casefold() in folded for token in suffix_tokens):
        return False
    if _LATIN_NAME_RE.match(candidate):
        return _address_echoes_name(address, candidate)
    parts = candidate.split()
    return (
        has_cjk(candidate)
        and not _LATIN_LETTER_RE.search(candidate)
        and len(parts) == 2
        and all(1 <= len(p) <= _CJK_NAME_PART_LEN for p in parts)
    )


def scrub_name(
    conn: sqlite3.Connection,
    name: str | None,
    *,
    is_org: bool = False,
    address: str | None = None,
    suffix_tokens: Iterable[str] = (),
) -> str | None:
    """Alias a display name only when it reads as a person's name.

    ``is_org`` is the caller's evidence that this display name belongs to an organisation: the
    region pack matched a role word in it (recruiting team, HR, ...), or the sender rule says
    this platform puts the company in the display name.
    """
    if not name or is_org:
        return name
    if not looks_like_person(name, address=address, suffix_tokens=suffix_tokens):
        return name
    repo = PiiRepo(conn)
    return repo.alias_for(PiiKind.PERSON, value_hash(PiiKind.PERSON, name))
