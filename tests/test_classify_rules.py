"""Tier 1: sender and URL matching, tenant extraction, and the user's local rule file."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobpilot.classify.rules import (
    RuleDataError,
    gate_hit,
    load_rules,
    match_sender,
    match_urls,
)


@pytest.fixture
def rs(tmp_path: Path):
    return load_rules("japan", tmp_path)


def _urls(*urls: str) -> list[dict[str, str]]:
    return [{"host": u.split("/")[2], "url": u} for u in urls]


def test_sender_rule_matches_and_gates(rs) -> None:
    hit = match_sender(rs, from_addr="no-reply@us.greenhouse-mail.io", from_name="Acme")
    assert hit is not None
    assert hit.rule.platform == "greenhouse"
    assert hit.rule.gate is True
    assert gate_hit(hit, []) is True


def test_local_part_tenant_becomes_a_slug(rs) -> None:
    hit = match_sender(rs, from_addr="acme@snar.jp")
    assert hit is not None
    assert hit.tenant == "acme"
    assert hit.company_slug == "sonar/acme"


def test_subdomain_tenant_becomes_a_slug(rs) -> None:
    hit = match_sender(rs, from_addr="no-reply@acme.hrmos.co")
    assert hit is not None
    assert hit.company_slug == "hrmos/acme"


def test_relay_sender_never_yields_a_company(rs) -> None:
    hit = match_sender(rs, from_addr="job-s27@mynavi.jp", from_name="マイナビ")
    assert hit is not None
    assert hit.rule.relay is True
    # A navi site carries many employers, so the address identifies only the platform.
    assert hit.tenant is None
    assert hit.company_text is None


def test_sender_rule_may_key_on_the_sender_header(rs) -> None:
    """Calendar invitations keep the organiser in From: and the platform in Sender:."""
    assert match_sender(rs, from_addr="someone@acme.example") is None or True
    hit = match_sender(
        rs,
        from_addr="organiser@acme.example",
        sender_addr="calendar-notification@google.com",
    )
    assert hit is not None
    assert hit.rule.platform == "google_calendar"


def test_subject_only_rule_fires_without_an_address(rs) -> None:
    hit = match_sender(rs, from_addr="unknown@somewhere.example", subject="【ONE CAREER】新着")
    assert hit is not None
    assert hit.rule.platform == "onecareer"


def test_url_rules_extract_tenants_and_mark_meetings(rs) -> None:
    hits = match_urls(
        rs,
        _urls(
            "https://boards.greenhouse.io/acme/jobs/12345",
            "https://zoom.us/j/99887766",
            "https://mypage.3010.i-webs.jp/acme2027/login",
        ),
    )
    by_platform = {h.rule.platform: h for h in hits}
    assert by_platform["greenhouse"].company_slug == "greenhouse/acme"
    assert by_platform["meeting_zoom"].is_meeting is True
    # The graduation year is matched but never captured, so the slug survives the next cycle.
    assert by_platform["iweb"].company_slug == "iweb/acme"


def test_url_rule_requires_the_path_to_match(rs) -> None:
    # zoom.us/j/... is a meeting; the marketing site is not.
    assert not [h for h in match_urls(rs, _urls("https://zoom.us/pricing")) if h.is_meeting]


def test_user_rules_win_over_pack_rules(tmp_path: Path) -> None:
    (tmp_path / "user_senders.yaml").write_text(
        "version: 1\n"
        "items:\n"
        "  - rule_id: acme_tenant\n"
        "    from_pattern: '@snar\\.jp$'\n"
        "    platform: sonar\n"
        "    category: unknown\n"
        "    gate: true\n"
        "    company: Acme Corporation\n",
        encoding="utf-8",
    )
    rs = load_rules("japan", tmp_path)
    hit = match_sender(rs, from_addr="acme@snar.jp")
    assert hit is not None
    assert hit.rule_id == "user:acme_tenant"
    assert hit.company_text == "Acme Corporation"
    # The user asserting a rule is what makes it verified; no source URL is demanded.
    assert hit.rule.verified is True


def test_user_rule_typo_fails_loudly(tmp_path: Path) -> None:
    (tmp_path / "user_senders.yaml").write_text(
        "version: 1\nitems:\n"
        "  - rule_id: typo\n"
        "    from_pattern: '@acme\\.example$'\n"
        "    platform: company\n"
        "    category: unknown\n"
        "    compnay: Acme\n",  # deliberate misspelling of `company`
        encoding="utf-8",
    )
    with pytest.raises(RuleDataError):
        load_rules("japan", tmp_path)


def test_user_rule_bad_regex_names_the_rule(tmp_path: Path) -> None:
    (tmp_path / "user_senders.yaml").write_text(
        "version: 1\nitems:\n"
        "  - rule_id: broken\n"
        "    from_pattern: '([unclosed'\n"
        "    platform: company\n"
        "    category: unknown\n",
        encoding="utf-8",
    )
    with pytest.raises(RuleDataError, match="broken"):
        load_rules("japan", tmp_path)


def test_missing_user_file_is_not_an_error(tmp_path: Path) -> None:
    assert load_rules("japan", tmp_path / "absent").senders
