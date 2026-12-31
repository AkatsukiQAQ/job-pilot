"""The region-pack rule files must stay loadable, valid and free of company tenants."""

from __future__ import annotations

import re

import pytest

from jobpilot.classify.phrases import CATEGORY_VALUES
from jobpilot.classify.rules import LANGS, load_rules, rule_rows
from jobpilot.domain import EventType, Track
from jobpilot.regions import get_region_pack, list_region_packs

PACKS = list_region_packs()
# Helper categories are documented in global_en/data/phrases.en.yaml; anything outside this set
# and EmailCategory would be silently ignored by the classifier.
HELPER_CATEGORIES = {
    "pass_marker",
    "link_pending",
    "line_handoff",
    "forward_marker",
    "newsletter_marker",
    "deadline_marker",
    "display_name_noise",
    "generic_anchor",
    "date_pattern",
    "company_bracket",
}


@pytest.mark.parametrize("pack_name", PACKS)
def test_sender_rules_are_valid(pack_name: str) -> None:
    pack = get_region_pack(pack_name)
    seen: set[str] = set()
    for rule in pack.sender_rules():
        assert rule.rule_id not in seen, f"duplicate rule_id {rule.rule_id}"
        seen.add(rule.rule_id)
        assert rule.from_pattern or rule.subject_pattern, f"{rule.rule_id} can never fire"
        if rule.from_pattern:
            re.compile(rule.from_pattern)
        if rule.subject_pattern:
            re.compile(rule.subject_pattern)
        assert rule.category in CATEGORY_VALUES | {"unknown"}, rule.category
        # A repository rule describes a platform, never one employer's tenant.
        assert rule.company is None, f"{rule.rule_id} binds a company; that belongs in user rules"


@pytest.mark.parametrize("pack_name", PACKS)
def test_url_rules_are_valid(pack_name: str) -> None:
    pack = get_region_pack(pack_name)
    seen: set[str] = set()
    for rule in pack.url_rules():
        assert rule.rule_id not in seen, f"duplicate rule_id {rule.rule_id}"
        seen.add(rule.rule_id)
        re.compile(rule.host_pattern)
        if rule.path_pattern:
            re.compile(rule.path_pattern)
        assert rule.category is None or rule.category in CATEGORY_VALUES, rule.category


@pytest.mark.parametrize("pack_name", PACKS)
def test_phrase_entries_are_valid(pack_name: str) -> None:
    pack = get_region_pack(pack_name)
    for lang in LANGS:
        for entry in pack.phrase_lists(lang):
            assert entry.category in CATEGORY_VALUES | HELPER_CATEGORIES, entry.category
            assert entry.scope in {"subject", "body", "title", "any"}
            if entry.regex:
                re.compile(entry.phrase)
            if entry.event_type:
                EventType(entry.event_type)  # raises on an unknown event
            if entry.track_hint:
                Track(entry.track_hint)


@pytest.mark.parametrize("pack_name", PACKS)
def test_stage_codes_are_unique(pack_name: str) -> None:
    pack = get_region_pack(pack_name)
    stages = [s for track in Track for s in pack.stage_taxonomy(track)]
    by_code = {s.code: s for s in stages}
    for stage in stages:
        assert by_code[stage.code].maps_to == stage.maps_to, f"{stage.code} maps two ways"
        assert set(stage.label) >= {"en", "ja", "zh"}, f"{stage.code} is missing a label"


def test_rule_set_compiles_and_mirrors(tmp_path) -> None:
    rs = load_rules("japan", tmp_path)
    assert rs.packs == ("japan", "global_en")  # the global fallback always loads too
    assert rs.senders and rs.urls and rs.phrases and rs.suffixes
    rows = rule_rows(rs)
    ids = [r.rule_id for r in rows]
    assert len(ids) == len(set(ids)), "rule ids must be unique across packs"
    assert all(":" in rule_id for rule_id in ids), "every rule id carries its pack prefix"
    phrase_rows = [r for r in rows if r.kind == "phrase"]
    assert phrase_rows, "phrase groups are mirrored so rule_stat can track their precision"
    # A group counts as verified only when every entry in it is.
    for row in phrase_rows:
        entries = [
            p
            for p in rs.phrases
            if p.region_pack == row.region_pack and p.entry.category == row.category
        ]
        assert row.verified == all(e.entry.verified for e in entries)


def test_unknown_pack_falls_back_to_global(tmp_path) -> None:
    rs = load_rules(None, tmp_path)
    assert rs.packs == ("global_en",)
    assert rs.default_tz == "UTC"
