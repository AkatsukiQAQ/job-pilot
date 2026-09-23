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

from jobpilot.classify import pii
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
DISPLAY_NOISE = "display_name_noise"
# \s already covers the ideographic space after NFKC, so no non-ASCII literal is needed here.
_PUNCT_RE = re.compile(r"[\s,.\-_/()\[\]{}'\"!?:;|&+]+")
# A name written entirely in Latin script: ASCII letters and the punctuation company names use.
_LATIN_ONLY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9&.'\- ]*$")
# Separators a display name uses between a person and their employer. NFKC has already folded
# the fullwidth forms to these ASCII ones, so no non-ASCII literal is needed.
_DISPLAY_SPLIT_RE = re.compile(r"\s*[|/]\s*|\s+[-]\s+")
_SPACE_RE = re.compile(r"\s+")
_DISPLAY_TRIM = " .,;:|/-_()[]{}\"'"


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
    """Turn a sender display name into the company it names, or None if it names none.

    Role words ("recruiting team", "HR") and legal forms are removed in alternating rounds until
    the text stops changing. One round is not enough: a regex alternation only strips its
    leftmost match, so "new-grad recruiting" and the "recruiter" behind it need a round each,
    and the legal form is only at an end once the role word in front of it is gone.

    Legal forms are stripped here rather than left to normalize_company_name, because that one
    produces a matching key while this one produces the text shown on the board -- and it has to
    run before _PUNCT_RE, or the parentheses of a bracketed legal form go first and leave a
    single orphaned character behind.
    """
    if not name:
        return None
    raw = _DISPLAY_SPLIT_RE.split(nfkc(name))
    cleaned = [c for c in (_clean_segment(rs, seg) for seg in raw) if c]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    # "Jane Doe | Acme" puts the company last; everything else ("Acme - Tokyo office") puts it
    # first, and a segment that was nothing but a role word has already dropped out.
    person_first = pii.name_shape(raw[0], suffix_tokens=rs.suffix_tokens()) is not None
    return cleaned[-1] if person_first else cleaned[0]


def _clean_segment(rs: RuleSet, text: str) -> str:
    noise = [c.pattern for c in rs.phrases if c.entry.category == DISPLAY_NOISE]
    for _ in range(3):
        before = text
        for pattern in noise:
            text = pattern.sub(" ", text)
        for suffix in rs.suffixes:
            text = _strip_display_token(text, suffix.token, suffix.position)
        text = text.strip(_DISPLAY_TRIM)
        if text == before:
            break
    # Only whitespace is collapsed here, unlike the normalising path: "M&O" and "Trip.com" are
    # how those companies write themselves, and this string is what the board shows.
    return _SPACE_RE.sub(" ", text).strip(_DISPLAY_TRIM)


def _strip_display_token(text: str, token: str, position: str) -> str:
    """_strip_token for text that keeps its original case (the display form does)."""
    tok = nfkc(token).casefold()
    if not tok:
        return text
    if position in {"prefix", "any"} and text.casefold().startswith(tok):
        text = text[len(tok) :]
    if position in {"suffix", "any"}:
        stripped = text.rstrip(" .,")
        if stripped.casefold().endswith(tok):
            return stripped[: -len(tok)].strip()
    index = text.casefold().find(tok) if position == "any" else -1
    if index > 0:
        # A legal form in the middle ends the company name: what follows it is the sender's
        # place inside the company ("Acme Inc. People Success Group"), not a different employer.
        return text[:index].strip()
    return text.strip()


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


def is_platform_name(rs: RuleSet, text: str) -> bool:
    """Whether a name is one of the vendors, not one of the employers.

    A vendor sends mail under its own name now and then ("Workable", not "Acme via Workable"),
    and treating that as an employer would file every customer of that vendor under one row.
    """
    folded = nfkc(text).casefold().replace(" ", "")
    return folded in {c.rule.platform.casefold() for c in rs.senders}


def looks_like_mailbox_handle(name: str, address: str | None) -> bool:
    """A one-word display name that is just the mailbox's own local part.

    "janedoe" <janedoe1@acme.example> is a person writing from work, so the name says who
    they are, not who they work for -- the shape test cannot see that, because there is no
    second capitalised word to see. The company's own mailbox is the exception that matters:
    "Acme" <acme@acme.example> repeats the name in the host too, and stays a company.
    """
    if not name or not address or "@" not in address:
        return False
    token = re.sub(r"[^a-z0-9]", "", nfkc(name).casefold())
    if len(token) < 3 or len(nfkc(name).split()) > 1:
        return False
    local, _, domain = address.casefold().partition("@")
    host = re.sub(r"[^a-z0-9]", "", domain.split(".")[0])
    return token in re.sub(r"[^a-z0-9]", "", local) and token not in host


def has_legal_form(rs: RuleSet, name: str) -> bool:
    """True when a name carries a legal-form token, which only a company name does.

    It is the evidence that makes a bracketed subject prefix usable: in a real inbox those
    brackets hold "important", "closing soon" and a flight route as often as a company, so the
    prefix is only trusted when it either says "Inc." itself or repeats the display name.
    """
    text = nfkc(name).strip()
    stripped = text
    for suffix in rs.suffixes:
        stripped = _strip_display_token(stripped, suffix.token, suffix.position)
    return stripped != text


def pick_company_name(candidates: list[str]) -> str | None:
    """The spelling to show on the board, out of the ones a message offers.

    The caller's order is the default, but a Latin-script spelling wins over an earlier CJK one:
    a board is easier to read in one script, and a company that writes itself both ways in the
    same mail ("MCD3 Inc." in the subject, katakana in the display name) has told us both. The
    spellings that lose are still learned as aliases, so the next mail resolves either way.
    """
    seen = [c.strip() for c in candidates if c and c.strip()]
    if not seen:
        return None
    latin = next((c for c in seen if len(c) >= 2 and _LATIN_ONLY_RE.match(c)), None)
    return latin or seen[0]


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
