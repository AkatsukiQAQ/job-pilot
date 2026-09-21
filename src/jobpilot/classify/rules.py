"""Tier 1: deterministic sender and URL rules compiled from the region packs.

A ``RuleSet`` is built once per sync run and reused for every message. Repository rules come
from ``regions/<pack>/data/{senders,urls,phrases.*,company_suffixes}.yaml``; company tenants the
user observed in their own mailbox come from ``JOBPILOT_DATA_DIR/rules/user_senders.yaml`` and
are never committed (ARCHITECTURE section 10).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from jobpilot.classify.phrases import CompiledPhrase, compile_phrases
from jobpilot.domain import Lang
from jobpilot.regions.base import SCHEMA_VERSION, CompanySuffix, PhraseEntry, SenderRule, UrlRule
from jobpilot.regions.registry import get_region_pack
from jobpilot.store.repo import RuleRow

FALLBACK_PACK = "global_en"
USER_RULES_FILE = "user_senders.yaml"
USER_PACK = "user"
LANGS: tuple[Lang, ...] = ("en", "ja", "zh")
# platform values with this prefix mark a live meeting link rather than an ATS page.
MEETING_PLATFORM_PREFIX = "meeting_"


class RuleDataError(ValueError):
    """A rule data file is malformed: bad schema version, bad regex, or an unknown field."""


def _hash(item: Any) -> str:
    return hashlib.sha256(
        json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _compile(pattern: str | None, rule_id: str, field: str) -> re.Pattern[str] | None:
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise RuleDataError(f"{rule_id}: {field} is not a valid regex ({e})") from e


@dataclass(frozen=True)
class CompiledSender:
    rule_id: str
    region_pack: str
    rule: SenderRule
    from_re: re.Pattern[str] | None
    subject_re: re.Pattern[str] | None
    definition_hash: str


@dataclass(frozen=True)
class CompiledUrl:
    rule_id: str
    region_pack: str
    rule: UrlRule
    host_re: re.Pattern[str]
    path_re: re.Pattern[str] | None
    definition_hash: str


@dataclass(frozen=True)
class RuleSet:
    """Everything the classifier needs, loaded once per run."""

    senders: tuple[CompiledSender, ...]
    urls: tuple[CompiledUrl, ...]
    phrases: tuple[CompiledPhrase, ...]
    suffixes: tuple[CompanySuffix, ...]
    packs: tuple[str, ...]
    default_tz: str

    def phrase_texts(self, category: str) -> tuple[str, ...]:
        """Raw phrases of one helper category, for callers that only need the words."""
        return tuple(p.entry.phrase for p in self.phrases if p.entry.category == category)

    def matches_helper(self, category: str, text: str | None) -> bool:
        """True when any phrase of a helper category matches the text."""
        if not text:
            return False
        return any(p.pattern.search(text) for p in self.phrases if p.entry.category == category)

    def suffix_tokens(self) -> tuple[str, ...]:
        return tuple(s.token for s in self.suffixes)


@dataclass(frozen=True)
class SenderHit:
    rule_id: str
    rule: SenderRule
    tenant: str | None  # platform-encoded company id, when the address carries one
    company_text: str | None  # literal company name, when the rule or the display name gives one

    @property
    def company_slug(self) -> str | None:
        return f"{self.rule.platform}/{self.tenant}" if self.tenant else None


@dataclass(frozen=True)
class UrlHit:
    rule_id: str
    rule: UrlRule
    url: str
    tenant: str | None

    @property
    def company_slug(self) -> str | None:
        return f"{self.rule.platform}/{self.tenant}" if self.tenant else None

    @property
    def is_meeting(self) -> bool:
        return self.rule.platform.startswith(MEETING_PLATFORM_PREFIX)


def _pack_order(region_pack: str | None) -> list[str]:
    """The active campaign's pack first, then the global fallback (loaded for every pack)."""
    packs = [region_pack] if region_pack else []
    if FALLBACK_PACK not in packs:
        packs.append(FALLBACK_PACK)
    return [p for p in packs if p]


def _load_user_rules(rules_dir: Path) -> list[tuple[SenderRule, str]]:
    """Read the user's local tenant rules. Absent file -> no rules; malformed -> loud error."""
    path = rules_dir / USER_RULES_FILE
    if not path.is_file():
        return []
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise RuleDataError(f"{path}: expected a mapping")
    if doc.get("version") != SCHEMA_VERSION:
        raise RuleDataError(f"{path}: unsupported schema version")
    out: list[tuple[SenderRule, str]] = []
    for item in doc.get("items") or []:
        if not isinstance(item, dict):
            raise RuleDataError(f"{path}: every item must be a mapping")
        # The user is the source for their own observations, so these count as verified unless
        # they say otherwise; source_url stays optional.
        payload: dict[str, Any] = {"verified": True, **item}
        try:
            rule = SenderRule.model_validate(payload)
        except ValueError as e:
            raise RuleDataError(f"{path}: {e}") from e
        out.append((rule, _hash(payload)))
    return out


def load_rules(region_pack: str | None, rules_dir: Path) -> RuleSet:
    """Compile the active pack + the global fallback + the user's local rules into one RuleSet."""
    senders: list[CompiledSender] = []
    urls: list[CompiledUrl] = []
    phrases: list[CompiledPhrase] = []
    suffixes: list[CompanySuffix] = []
    packs = _pack_order(region_pack)
    default_tz = "UTC"

    # User rules win: they are the most specific and the user asserted them.
    for rule, digest in _load_user_rules(rules_dir):
        rule_id = f"{USER_PACK}:{rule.rule_id}"
        senders.append(
            CompiledSender(
                rule_id=rule_id,
                region_pack=USER_PACK,
                rule=rule,
                from_re=_compile(rule.from_pattern, rule_id, "from_pattern"),
                subject_re=_compile(rule.subject_pattern, rule_id, "subject_pattern"),
                definition_hash=digest,
            )
        )

    for index, name in enumerate(packs):
        pack = get_region_pack(name)
        if index == 0:
            default_tz = pack.default_tz
        for rule in pack.sender_rules():
            rule_id = f"{name}:{rule.rule_id}"
            senders.append(
                CompiledSender(
                    rule_id=rule_id,
                    region_pack=name,
                    rule=rule,
                    from_re=_compile(rule.from_pattern, rule_id, "from_pattern"),
                    subject_re=_compile(rule.subject_pattern, rule_id, "subject_pattern"),
                    definition_hash=_hash(rule.model_dump(mode="json")),
                )
            )
        for url_rule in pack.url_rules():
            rule_id = f"{name}:{url_rule.rule_id}"
            host_re = _compile(url_rule.host_pattern, rule_id, "host_pattern")
            if host_re is None:
                raise RuleDataError(f"{rule_id}: host_pattern is required")
            urls.append(
                CompiledUrl(
                    rule_id=rule_id,
                    region_pack=name,
                    rule=url_rule,
                    host_re=host_re,
                    path_re=_compile(url_rule.path_pattern, rule_id, "path_pattern"),
                    definition_hash=_hash(url_rule.model_dump(mode="json")),
                )
            )
        entries: list[PhraseEntry] = []
        for lang in LANGS:
            entries.extend(pack.phrase_lists(lang))
        phrases.extend(compile_phrases(entries, name))
        suffixes.extend(pack.company_suffixes())

    return RuleSet(
        senders=tuple(senders),
        urls=tuple(urls),
        phrases=tuple(phrases),
        suffixes=tuple(suffixes),
        packs=tuple(packs),
        default_tz=default_tz,
    )


def rule_rows(rs: RuleSet) -> list[RuleRow]:
    """Mirror the compiled rules into RuleRow records for RuleRepo.sync().

    Phrase entries are grouped into one row per (pack, category): that is the granularity at
    which rule_stat tracks observed precision. A group counts as verified only when every entry
    in it is, so an unverified phrase can never lift the whole group past the D23 gate.
    """
    rows = [
        RuleRow(
            rule_id=s.rule_id,
            kind="sender",
            region_pack=s.region_pack,
            definition_hash=s.definition_hash,
            from_pattern=s.rule.from_pattern,
            subject_pattern=s.rule.subject_pattern,
            body_url_pattern=None,
            platform=s.rule.platform,
            category=s.rule.category,
            gate=s.rule.gate,
            verified=s.rule.verified,
            source_url=s.rule.source_url,
        )
        for s in rs.senders
    ]
    rows += [
        RuleRow(
            rule_id=u.rule_id,
            kind="url",
            region_pack=u.region_pack,
            definition_hash=u.definition_hash,
            from_pattern=None,
            subject_pattern=None,
            body_url_pattern=u.rule.host_pattern,
            platform=u.rule.platform,
            category=u.rule.category,
            gate=u.rule.gate,
            verified=u.rule.verified,
            source_url=u.rule.source_url,
        )
        for u in rs.urls
    ]
    groups: dict[tuple[str, str], list[CompiledPhrase]] = {}
    for p in rs.phrases:
        groups.setdefault((p.region_pack, p.entry.category), []).append(p)
    for (pack, category), entries in sorted(groups.items()):
        rows.append(
            RuleRow(
                rule_id=f"{pack}:phrase:{category}",
                kind="phrase",
                region_pack=pack,
                definition_hash=_hash([e.entry.model_dump(mode="json") for e in entries]),
                from_pattern=None,
                subject_pattern=None,
                body_url_pattern=None,
                platform=None,
                category=category,
                gate=False,
                verified=all(e.entry.verified for e in entries),
                source_url=next((e.entry.source_url for e in entries if e.entry.source_url), None),
            )
        )
    return rows


def phrase_rule_id(pack: str, category: str) -> str:
    """The rule_stat key a phrase-tier decision is credited to."""
    return f"{pack}:phrase:{category}"


def _candidate_addresses(rule: SenderRule, headers: dict[str, str | None]) -> list[str]:
    if rule.header == "any":
        return [v for v in headers.values() if v]
    value = headers.get(rule.header)
    return [value] if value else []


def match_sender(
    rs: RuleSet,
    *,
    from_addr: str | None,
    from_name: str | None = None,
    reply_to_addr: str | None = None,
    sender_addr: str | None = None,
    subject: str = "",
) -> SenderHit | None:
    """First rule whose address pattern and optional subject pattern both match."""
    headers = {"from": from_addr, "reply_to": reply_to_addr, "sender": sender_addr}
    for compiled in rs.senders:
        rule = compiled.rule
        if compiled.from_re is not None:
            match = next(
                (
                    m
                    for addr in _candidate_addresses(rule, headers)
                    if (m := compiled.from_re.search(addr.casefold())) is not None
                ),
                None,
            )
            if match is None:
                continue
        else:
            match = None
            if compiled.subject_re is None:
                continue  # a rule with neither pattern can never fire
        if compiled.subject_re is not None and not compiled.subject_re.search(subject):
            continue
        tenant = _sender_tenant(rule, match)
        company_text = rule.company or (from_name if rule.company_from == "display_name" else None)
        return SenderHit(
            rule_id=compiled.rule_id, rule=rule, tenant=tenant, company_text=company_text
        )
    return None


def _sender_tenant(rule: SenderRule, match: re.Match[str] | None) -> str | None:
    if match is None or rule.company_from not in {"local_part", "subdomain", "group"}:
        return None
    group = rule.company_group or "tenant"
    try:
        value = match.group(group)
    except IndexError:  # the rule names a group its regex does not define
        value = None
    return value or None


def match_urls(rs: RuleSet, body_urls: Iterable[dict[str, str]] | None) -> list[UrlHit]:
    """Every rule hit across the message's URLs, in rule order then URL order."""
    if not body_urls:
        return []
    hits: list[UrlHit] = []
    seen: set[tuple[str, str]] = set()
    for compiled in rs.urls:
        for entry in body_urls:
            host, url = entry.get("host", ""), entry.get("url", "")
            if not url:
                continue
            host_match = compiled.host_re.search(host)
            if host_match is None:
                continue
            path_match: re.Match[str] | None = None
            if compiled.path_re is not None:
                path = url.split("/", 3)[3] if url.count("/") >= 3 else ""
                path_match = compiled.path_re.search(f"/{path}")
                if path_match is None:
                    continue
            key = (compiled.rule_id, url)
            if key in seen:
                continue
            seen.add(key)
            hits.append(
                UrlHit(
                    rule_id=compiled.rule_id,
                    rule=compiled.rule,
                    url=url,
                    tenant=_url_tenant(host_match, path_match),
                )
            )
    return hits


def _url_tenant(host_match: re.Match[str], path_match: re.Match[str] | None) -> str | None:
    for match in (path_match, host_match):
        if match is None:
            continue
        try:
            value = match.group("company")
        except IndexError:  # this rule's regex has no 'company' group
            value = None
        if value:
            return value
    return None


def gate_hit(sender: SenderHit | None, urls: Sequence[UrlHit]) -> bool:
    """True when a matched rule asks for the full body."""
    return bool(sender and sender.rule.gate) or any(u.rule.gate for u in urls)
