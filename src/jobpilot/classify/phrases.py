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
    core_hit: set[str] = field(default_factory=set)
    top: dict[str, CompiledPhrase] = field(default_factory=dict)

    def best(self) -> tuple[str, float] | None:
        """Highest-scoring category, ties broken by name so the result is deterministic."""
        if not self.scores:
            return None
        category = max(sorted(self.scores), key=lambda c: self.scores[c])
        return category, self.scores[category]

    def has(self, helper: str) -> bool:
        return bool(self.helpers.get(helper))

    def event_type(self, category: str) -> str | None:
        entry = self.top.get(category)
        return entry.entry.event_type if entry else None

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
        else:
            result.helpers.setdefault(entry.category, []).append(entry.phrase)
    return result


def _in_direction(entry_direction: str, pass_direction: str) -> bool:
    return "any" in (entry_direction, pass_direction) or entry_direction == pass_direction


def _in_scope(scope: str, slot: str) -> bool:
    return scope == "any" or scope == slot
