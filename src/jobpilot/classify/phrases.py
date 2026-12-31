"""Tier 2: phrase scoring over NFKC-normalised subject and body text.

Company mail that no ATS template covers can only be staged by its wording, so every phrase
lives in a region pack (``phrases.<lang>.yaml``) and carries a weight. Entries whose category is
not an ``EmailCategory`` value are helper signals (pass markers, deadline markers, forward
markers, display-name noise, generic anchor texts) and are returned separately.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from jobpilot.domain import EmailCategory
from jobpilot.regions.base import PhraseDirection, PhraseEntry
from jobpilot.textutil import nfkc

# A subject hit is a stronger signal than a body hit; repeated body hits stop counting quickly so
# one boilerplate footer cannot outweigh a real subject line.
SUBJECT_MULTIPLIER = 1.5
MATCH_CAP = 3
BODY_SCAN_CHARS = 20_000

CATEGORY_VALUES: frozenset[str] = frozenset(c.value for c in EmailCategory)
# Phrase fields that refine a category; each is scored on its own (see PhraseResult.details).
DETAIL_FIELDS: tuple[str, ...] = ("step_kind", "mail_state", "outcome")

# Helper categories consumed by the classifier and the extractor.
PASS_MARKER = "pass_marker"
LINK_PENDING = "link_pending"
LINE_HANDOFF = "line_handoff"
FORWARD_MARKER = "forward_marker"
NEWSLETTER_MARKER = "newsletter_marker"
DEADLINE_MARKER = "deadline_marker"
DISPLAY_NAME_NOISE = "display_name_noise"
GENERIC_ANCHOR = "generic_anchor"


@dataclass(frozen=True)
class CompiledPhrase:
    entry: PhraseEntry
    region_pack: str
    pattern: re.Pattern[str]


@dataclass
class PhraseResult:
    """Scores per EmailCategory plus the helper signals that fired."""

    scores: dict[str, float] = field(default_factory=dict)
    helpers: dict[str, list[str]] = field(default_factory=dict)
    # "result" and "result:fail" both: the category-level entry gates the category, the
    # detail-level entry gates one reading of it (a rejection needs a core phrase; a pass does not).
    core_hit: set[str] = field(default_factory=set)
    top: dict[str, CompiledPhrase] = field(default_factory=dict)
    # (category, field, value) -> score. Scored separately from the category because one category
    # now holds readings that used to be rivals: a rejection and an offer are both `result`, and
    # the closing courtesy of a Japanese offer letter matches half the rejection phrases. Summed
    # into one number the two would vote for each other; kept apart, the stronger reading wins.
    details: dict[tuple[str, str, str], float] = field(default_factory=dict)

    def best(self) -> tuple[str, float] | None:
        """Highest-scoring category, ties broken by name so the result is deterministic."""
        if not self.scores:
            return None
        category = max(sorted(self.scores), key=lambda c: self.scores[c])
        return category, self.scores[category]

    def has(self, helper: str) -> bool:
        return bool(self.helpers.get(helper))

    def event_type(self, category: str) -> str | None:
        """The event the strongest phrase names, if its reading is the one that won.

        A phrase announcing an informal offer may name offer_informal; but if the outcome that won is a
        different one -- or the phrase's own reading was withdrawn -- it no longer gets a say.
        """
        entry = self.top.get(category)
        if entry is None:
            return None
        for name in DETAIL_FIELDS:
            value = getattr(entry.entry, name)
            if value and self.detail(category, name) != value:
                return None
        return entry.entry.event_type

    def detail(self, category: str, field: str) -> str | None:
        """The best-supported value of one detail field within a category, or None.

        Read off the wording rather than the category because the category cannot carry it: a
        casual chat and a final round are both ``interview``, and only the words say which.
        """
        candidates = {v: s for (c, f, v), s in self.details.items() if c == category and f == field}
        if not candidates:
            return None
        return max(sorted(candidates), key=lambda v: candidates[v])

    def step_kind(self, category: str) -> str | None:
        return self.detail(category, "step_kind")

    def mail_state(self, category: str) -> str | None:
        return self.detail(category, "mail_state")

    def outcome(self, category: str) -> str | None:
        return self.detail(category, "outcome")

    def drop_detail(self, category: str, field: str, value: str) -> None:
        """Withdraw one reading, and its weight from the category it was propping up.

        Used where a reading is only valid with corroboration -- a rejection without a core
        phrase is the courtesy paragraph of an offer letter -- so its score must not keep the
        category alive on its own either.
        """
        weight = self.details.pop((category, field, value), 0.0)
        if not weight:
            return
        remaining = self.scores.get(category, 0.0) - weight
        if remaining <= 1e-9:
            self.scores.pop(category, None)
            self.top.pop(category, None)
            self.details = {k: s for k, s in self.details.items() if k[0] != category}
        else:
            # `top` stays: it is still the strongest phrase that fired and the rule credited with
            # the category. event_type() checks it against the surviving reading before using it.
            self.scores[category] = remaining

    def track_hint(self) -> str | None:
        for entry in self.top.values():
            if entry.entry.track_hint:
                return entry.entry.track_hint
        return None


def compile_phrases(entries: Sequence[PhraseEntry], region_pack: str) -> list[CompiledPhrase]:
    """Compile one pack's entries. Literal phrases are escaped; regex entries compile as written."""
    out: list[CompiledPhrase] = []
    for entry in entries:
        source = entry.phrase if entry.regex else re.escape(normalize(entry.phrase))
        try:
            pattern = re.compile(source, re.IGNORECASE)
        except re.error as e:
            raise ValueError(
                f"{region_pack}: phrase {entry.phrase!r} is not a valid regex ({e})"
            ) from e
        out.append(CompiledPhrase(entry=entry, region_pack=region_pack, pattern=pattern))
    return out


def normalize(text: str) -> str:
    """The text form every phrase is matched against: NFKC, whitespace-collapsed, case-folded."""
    return nfkc(text).casefold()


def score(
    phrases: Sequence[CompiledPhrase],
    *,
    subject: str = "",
    body: str | None = None,
    title: str | None = None,
    direction: PhraseDirection = "inbound",
) -> PhraseResult:
    """Score every category over the subject and (when present) the body.

    ``direction`` says whose writing this text is. Entries are written for one side or the
    other -- a company asks you to submit the assignment, you reply that you have -- so a pass
    only considers the entries meant for the side that wrote this message.
    """
    slots: tuple[tuple[str, str, float], ...] = (
        ("subject", normalize(subject), SUBJECT_MULTIPLIER),
        ("body", normalize(body)[:BODY_SCAN_CHARS] if body else "", 1.0),
        # A calendar title is as strong a signal as a subject and much less diluted.
        ("title", normalize(title) if title else "", SUBJECT_MULTIPLIER),
    )
    result = PhraseResult()
    for compiled in phrases:
        entry = compiled.entry
        if not _in_direction(entry.direction, direction):
            continue
        total = 0.0
        matched = False
        for slot, text, multiplier in slots:
            if not text or not _in_scope(entry.scope, slot):
                continue
            hits = min(len(compiled.pattern.findall(text)), MATCH_CAP)
            if hits:
                matched = True
                total += entry.weight * multiplier * hits
        if not matched:
            continue
        if entry.category in CATEGORY_VALUES:
            result.scores[entry.category] = result.scores.get(entry.category, 0.0) + total
            current = result.top.get(entry.category)
            if current is None or entry.weight > current.entry.weight:
                result.top[entry.category] = compiled
            if entry.core:
                result.core_hit.add(entry.category)
            for field in DETAIL_FIELDS:
                value = getattr(entry, field)
                if not value:
                    continue
                key = (entry.category, field, value)
                result.details[key] = result.details.get(key, 0.0) + total
                if entry.core:
                    result.core_hit.add(f"{entry.category}:{value}")
        else:
            result.helpers.setdefault(entry.category, []).append(entry.phrase)
    return result


def _in_direction(entry_direction: str, pass_direction: str) -> bool:
    return "any" in (entry_direction, pass_direction) or entry_direction == pass_direction


def _in_scope(scope: str, slot: str) -> bool:
    return scope == "any" or scope == slot
