"""Company resolution: alias first, fuzzy second, review when it is not unique."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules
from jobpilot.domain import AliasKind, CompanyCreate, ReviewReason
from jobpilot.services import resolve
from jobpilot.store.repo import CompanyRepo


@pytest.fixture
def rs(tmp_path: Path):
    return load_rules("japan", tmp_path)


def add_company(conn: sqlite3.Connection, name: str, rs, **kwargs) -> int:
    norm = resolve.normalize_company_name(name, rs.suffixes)
    company = CompanyRepo(conn).add(CompanyCreate(name=name, name_norm=norm, **kwargs))
    return company.company_id


def test_legal_forms_collapse_to_one_key(rs) -> None:
    keys = {
        resolve.normalize_company_name(name, rs.suffixes)
        for name in ["Acme", "Acme Inc.", "Acme, Inc", "ACME  Ltd.", "株式会社Acme", "Acme株式会社"]
    }
    assert keys == {"acme"}


def test_a_name_that_is_only_a_legal_form_has_no_key(rs) -> None:
    assert resolve.normalize_company_name("株式会社", rs.suffixes) == ""


def test_slug_beats_domain_and_name(conn: sqlite3.Connection, rs) -> None:
    wanted = add_company(conn, "Acme", rs)
    other = add_company(conn, "Nimbus Labs", rs)
    companies = CompanyRepo(conn)
    companies.add_alias(AliasKind.SLUG, "sonar/acme", wanted, source="rule")
    companies.add_alias(AliasKind.DOMAIN, "nimbus.example", other, source="rule")
    found = resolve.resolve_company(
        conn, rs=rs, name_text="Nimbus Labs", domain="nimbus.example", slug="sonar/acme"
    )
    assert found.company is not None
    assert found.company.company_id == wanted
    assert found.matched_by == "slug"


def test_domain_alias_resolves(conn: sqlite3.Connection, rs) -> None:
    company_id = add_company(conn, "Acme", rs)
    CompanyRepo(conn).add_alias(AliasKind.DOMAIN, "acme.co.jp", company_id, source="rule")
    found = resolve.resolve_company(conn, rs=rs, domain="mail.acme.co.jp")
    assert found.company is not None
    assert found.matched_by == "domain"


def test_name_resolves_through_the_normalised_key(conn: sqlite3.Connection, rs) -> None:
    add_company(conn, "Acme", rs)
    found = resolve.resolve_company(conn, rs=rs, name_text="株式会社Acme")
    assert found.company is not None
    assert found.matched_by == "name"


def test_close_spelling_resolves_by_fuzzy_match(conn: sqlite3.Connection, rs) -> None:
    add_company(conn, "Nimbus Labs", rs)
    found = resolve.resolve_company(conn, rs=rs, name_text="Nimbus Lab")
    assert found.company is not None
    assert found.matched_by == "fuzzy"


def test_two_close_names_become_candidates(conn: sqlite3.Connection, rs) -> None:
    add_company(conn, "Northwind Systems", rs)
    add_company(conn, "Northwind Systemz", rs)
    found = resolve.resolve_company(conn, rs=rs, name_text="Northwind System")
    assert found.company is None
    assert found.reason is ReviewReason.AMBIGUOUS_COMPANY
    assert len(found.candidates) >= 2
    assert {"company_id", "name", "score"} <= set(found.candidates[0])


def test_short_names_never_fuzzy_match(conn: sqlite3.Connection, rs) -> None:
    """One character decides the ratio on a short name, so exact matching only."""
    add_company(conn, "Acme", rs)
    found = resolve.resolve_company(conn, rs=rs, name_text="Acne")
    assert found.company is None
    assert found.reason is ReviewReason.UNKNOWN_COMPANY


def test_a_bare_domain_is_not_a_company(conn: sqlite3.Connection, rs) -> None:
    """Inventing a company row from a sender domain would be fabrication."""
    found = resolve.resolve_company(conn, rs=rs, domain="unknown-vendor.example")
    assert found.company is None
    assert found.reason is ReviewReason.UNKNOWN_COMPANY
    assert CompanyRepo(conn).list_all() == []


def test_current_employer_is_flagged_not_hidden(conn: sqlite3.Connection, rs) -> None:
    company_id = add_company(conn, "Acme", rs, is_current_employer=True)
    CompanyRepo(conn).add_alias(AliasKind.DOMAIN, "acme.example", company_id, source="rule")
    found = resolve.resolve_company(conn, rs=rs, domain="acme.example")
    assert found.company is not None
    assert found.reason is ReviewReason.CURRENT_EMPLOYER


def test_display_name_loses_role_words(rs) -> None:
    assert resolve.clean_display_name(rs, "Acme Recruiting Team") == "Acme"
    assert resolve.clean_display_name(rs, "Acme 採用担当") == "Acme"
    assert resolve.clean_display_name(rs, "Acme") == "Acme"


def test_bracketed_subject_prefix_yields_the_company(rs) -> None:
    assert resolve.company_from_subject(rs, "【Nimbus Labs】選考結果のご連絡") == "Nimbus Labs"
    # A prefix naming the platform itself is not a company.
    assert resolve.company_from_subject(rs, "【ONE CAREER】新着のお知らせ") is None
    assert resolve.company_from_subject(rs, "no brackets here") is None
