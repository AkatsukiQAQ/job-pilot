"""Map what a mail says about a company onto a row in ``company``.

A trilingual inbox spells one employer several ways -- a legal-form prefix, an English name, a
sender domain, an ATS tenant slug -- so matching goes through the alias table first and only
then falls back to a conservative fuzzy comparison. When the answer is not unique the caller
must send the message to the review queue rather than guess: a wrong merge is expensive to undo.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from jobpilot.classify.rules import RuleSet
from jobpilot.domain import AliasKind, Company, ReviewReason
from jobpilot.regions.base import CompanySuffix
from jobpilot.store.repo import CompanyRepo
from jobpilot.textutil import nfkc, registrable_domain

# A fuzzy match at or above this ratio is treated as the same company.
FUZZY_ACCEPT = 0.92
# Below ACCEPT but at or above this, the match is only a candidate for the review queue.
FUZZY_CANDIDATE = 0.80
# Fuzzy matching is disabled for very short names, where one character decides the ratio.
FUZZY_MIN_LEN = 4
MAX_CANDIDATES = 3

COMPANY_BRACKET = "company_bracket"
# \s already covers the ideographic space after NFKC, so no non-ASCII literal is needed here.
_PUNCT_RE = re.compile(r"[\s,.\-_/()\[\]{}'\"!?:;|&+]+")


@dataclass(frozen=True)
class Resolution:
    """Outcome of resolving one message's company."""

    company: Company | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    reason: ReviewReason | None = None
    matched_by: str | None = None  # 'slug' | 'domain' | 'name' | 'fuzzy'
    name_text: str | None = None  # the display form seen in the mail, for creating a new row
    name_norm: str | None = None

    @property
    def is_unique(self) -> bool:
        return self.company is not None


def normalize_company_name(
    name: str, suffixes: list[CompanySuffix] | tuple[CompanySuffix, ...]
) -> str:
    """Natural key for a company name: NFKC, case-folded, legal-form tokens and punctuation gone.

    Stripping runs to a fixed point, so a name carrying both a prefix and a suffix legal form
    (a Japanese one in front and "Inc." behind) loses both. An empty result means the name was
    nothing but legal-form tokens, which is not a usable key.
    """
    text = nfkc(name).casefold()
    for _ in range(3):
        before = text
        for suffix in suffixes:
            token = nfkc(suffix.token).casefold()
            if not token:
                continue
            text = _strip_token(text, token, suffix.position)
        text = text.strip(" .,-_")
        if text == before:
            break
    return _PUNCT_RE.sub("", text)


def _strip_token(text: str, token: str, position: str) -> str:
    if position in {"prefix", "any"} and text.startswith(token):
        text = text[len(token) :]
    if position in {"suffix", "any"}:
        stripped = text.rstrip(" .,")
        if stripped.endswith(token):
            text = stripped[: -len(token)]
    return text.strip()


def clean_display_name(rs: RuleSet, name: str | None) -> str | None:
    """Drop role words ("recruiting team", "HR") from a sender display name."""
    if not name:
        return None
    text = nfkc(name)
    for compiled in rs.phrases:
        if compiled.entry.category == "display_name_noise":
            text = compiled.pattern.sub(" ", text)
    text = _PUNCT_RE.sub(" ", text).strip()
    return text or None


def company_from_subject(rs: RuleSet, subject: str) -> str | None:
    """Company name out of a bracketed subject prefix, ignoring platform-only prefixes."""
    platforms = {c.rule.platform.casefold() for c in rs.senders}
    for compiled in rs.phrases:
        if compiled.entry.category != COMPANY_BRACKET:
            continue
        match = compiled.pattern.search(nfkc(subject))
        if match is None:
            continue
        try:
            value = match.group("company")
        except IndexError:
            continue
        candidate = (value or "").strip()
        if candidate and candidate.casefold().replace(" ", "") not in platforms:
            return candidate
    return None


def resolve_company(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    name_text: str | None = None,
    domain: str | None = None,
    slug: str | None = None,
) -> Resolution:
    """Find the company a message belongs to, or say why it could not be decided."""
    companies = CompanyRepo(conn)
    name_norm = normalize_company_name(name_text, rs.suffixes) if name_text else None

    if slug:
        found = companies.find_alias(AliasKind.SLUG, slug.casefold())
        if found is not None:
            return _hit(found, "slug", name_text, name_norm)

    registrable = registrable_domain(domain) if domain else None
    if registrable:
        found = companies.find_alias(AliasKind.DOMAIN, registrable)
        if found is not None:
            return _hit(found, "domain", name_text, name_norm)

    if name_norm:
        found = companies.find_alias(AliasKind.NAME, name_norm) or companies.get_by_norm(name_norm)
        if found is not None:
            return _hit(found, "name", name_text, name_norm)
        return _fuzzy(companies, name_norm, name_text)

    # Nothing nameable: a bare sender domain is not a company name, inventing one would be
    # fabrication and would poison company.name_norm.
    return Resolution(reason=ReviewReason.UNKNOWN_COMPANY, name_text=name_text)


def _hit(company: Company, matched_by: str, name_text: str | None, norm: str | None) -> Resolution:
    reason = ReviewReason.CURRENT_EMPLOYER if company.is_current_employer else None
    return Resolution(
        company=company,
        reason=reason,
        matched_by=matched_by,
        name_text=name_text,
        name_norm=norm,
    )


def _fuzzy(companies: CompanyRepo, name_norm: str, name_text: str | None) -> Resolution:
    if len(name_norm) < FUZZY_MIN_LEN:
        return Resolution(
            reason=ReviewReason.UNKNOWN_COMPANY, name_text=name_text, name_norm=name_norm
        )
    scored = sorted(
        (
            (SequenceMatcher(None, name_norm, c.name_norm).ratio(), c)
            for c in companies.list_all()
            if len(c.name_norm) >= FUZZY_MIN_LEN
        ),
        key=lambda pair: pair[0],
        reverse=True,
    )
    accepted = [pair for pair in scored if pair[0] >= FUZZY_ACCEPT]
    if len(accepted) == 1:
        return _hit(accepted[0][1], "fuzzy", name_text, name_norm)
    near = [pair for pair in scored if pair[0] >= FUZZY_CANDIDATE][:MAX_CANDIDATES]
    if near:
        return Resolution(
            candidates=[
                {"company_id": c.company_id, "name": c.name, "score": round(ratio, 3)}
                for ratio, c in near
            ],
            reason=ReviewReason.AMBIGUOUS_COMPANY,
            name_text=name_text,
            name_norm=name_norm,
        )
    return Resolution(reason=ReviewReason.UNKNOWN_COMPANY, name_text=name_text, name_norm=name_norm)
