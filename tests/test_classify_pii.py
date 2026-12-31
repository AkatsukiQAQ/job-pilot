"""The *_public columns must lose addresses and recruiter names but keep company names."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from jobpilot.classify import pii
from jobpilot.classify.rules import load_rules
from jobpilot.store.repo import PiiRepo


@pytest.fixture
def rs(tmp_path: Path):
    return load_rules("japan", tmp_path)


def test_addresses_phones_and_urls_become_aliases(conn: sqlite3.Connection) -> None:
    text = "Write to recruiting@acme.example or call 03-1234-5678, details https://acme.example/x"
    out = pii.scrub_text(conn, text)
    assert "acme.example/x" not in out
    assert "recruiting@acme.example" not in out
    assert "03-1234-5678" not in out
    assert "[email:" in out and "[phone:" in out and "[url:" in out


def test_the_same_value_always_gets_the_same_alias(conn: sqlite3.Connection) -> None:
    first = pii.scrub_text(conn, "a@acme.example")
    second = pii.scrub_text(conn, "A@ACME.EXAMPLE")  # case folded before hashing
    assert first == second
    assert PiiRepo(conn).count() == 1


def test_ordinary_numbers_survive(conn: sqlite3.Connection) -> None:
    """Dates, amounts and meeting ids are not phone numbers."""
    out = pii.scrub_text(conn, "Interview on 2026-09-20 at 14:00, meeting id 123 456 789")
    assert "2026-09-20" in out
    assert "14:00" in out


def test_person_names_are_aliased(conn: sqlite3.Connection, rs) -> None:
    """A Latin name needs the address to corroborate it; a CJK name is clear on its own."""
    latin = pii.scrub_name(
        conn, "Jane Doe", address="jane.doe@acme.example", suffix_tokens=rs.suffix_tokens()
    )
    assert latin is not None and latin.startswith("[person:")
    cjk = pii.scrub_name(conn, "山田 太郎", suffix_tokens=rs.suffix_tokens())
    assert cjk is not None and cjk.startswith("[person:")


def test_company_names_are_kept(conn: sqlite3.Connection, rs) -> None:
    """Aliasing a company would drop it out of the e-mail search, so the test is conservative."""
    tokens = rs.suffix_tokens()
    for name, address in [
        ("Acme", "hr@acme.example"),
        ("Acme Inc.", "hr@acme.example"),
        # Two capitalised words, exactly the shape of a personal name: only the address tells
        # them apart, and an ATS no-reply address never repeats a person's name.
        ("Nimbus Labs", "no-reply@ashbyhq.com"),
        ("Nimbus Labs", None),
        ("株式会社Acme", "hr@acme.example"),
        ("Acme 採用担当", "saiyo@acme.example"),
        ("ACME", "hr@acme.example"),
        ("Acme Corporation Recruiting Team", "no-reply@us.greenhouse-mail.io"),
    ]:
        assert pii.scrub_name(conn, name, address=address, suffix_tokens=tokens) == name, name


def test_an_organisation_hint_wins(conn: sqlite3.Connection, rs) -> None:
    """When the caller knows the display name is a company, shape and address do not matter."""
    kept = pii.scrub_name(
        conn,
        "Jane Doe",
        is_org=True,
        address="jane.doe@acme.example",
        suffix_tokens=rs.suffix_tokens(),
    )
    assert kept == "Jane Doe"


def test_looks_like_person_rejects_ambiguous_shapes(rs) -> None:
    tokens = rs.suffix_tokens()
    for name in ["Acme", "acme", "ACME Ltd", "Team 42", "Nimbus Labs Recruiting"]:
        assert not pii.looks_like_person(name, address="hr@acme.example", suffix_tokens=tokens), (
            name
        )


def test_one_matching_word_is_enough_when_naming_a_company(rs) -> None:
    """Deciding whether a display name may become a company is the opposite trade to aliasing.

    A nickname in the address ("jan.doe" for "Janet Doe") does not spell the name, but it still
    says "a person wrote this". Being wrong here only sends the message to the review queue,
    while being wrong when aliasing would erase a company from the e-mail search.
    """
    tokens = rs.suffix_tokens()
    args = {"address": "jan.doe@nimbus.example", "suffix_tokens": tokens}
    assert not pii.looks_like_person("Janet Doe", **args)
    assert pii.looks_like_person("Janet Doe", **args, require_all=False)
    # The company's own mailbox does not repeat the company name, so it stays a company.
    assert not pii.looks_like_person(
        "Nimbus Labs", address="jobs@nimbus.example", suffix_tokens=tokens, require_all=False
    )


def test_empty_values_pass_through(conn: sqlite3.Connection) -> None:
    assert pii.scrub_text(conn, None) == ""
    assert pii.scrub_name(conn, None) is None
