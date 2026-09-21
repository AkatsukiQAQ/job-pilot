"""Deadline and meeting-link extraction (step 2a extracts these two, not interview times)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from jobpilot.classify import extract, phrases
from jobpilot.classify.rules import load_rules, match_urls

RECEIVED = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def rs(tmp_path: Path):
    return load_rules("japan", tmp_path)


def run(rs, body: str, urls: list[str] | None = None) -> extract.Extracted:
    entries = [{"host": u.split("/")[2], "url": u} for u in (urls or [])]
    result = phrases.score(rs.phrases, subject="", body=body)
    return extract.extract(
        rs,
        body=body,
        url_hits=match_urls(rs, entries),
        received_at=RECEIVED,
        result=result,
    )


def local_date(value: datetime, tz: str) -> str:
    return value.astimezone(ZoneInfo(tz)).date().isoformat()


def test_japanese_date_near_a_deadline_marker(rs) -> None:
    found = run(rs, "受検期限は 9月20日 です。お早めにどうぞ。")
    assert found.deadline is not None
    assert local_date(found.deadline, rs.default_tz) == "2026-09-20"
    # End of day in the pack's zone, so "due on the 20th" is not due at midnight.
    assert found.deadline.astimezone(ZoneInfo(rs.default_tz)).hour == 23


def test_full_width_digits_are_normalised(rs) -> None:
    found = run(rs, "受検期限は ９月２０日 です。")
    assert found.deadline is not None
    assert local_date(found.deadline, rs.default_tz) == "2026-09-20"


def test_missing_year_rolls_into_the_next_one(rs) -> None:
    """A January date on a September mail means next January, not one already gone."""
    found = run(rs, "内定承諾書を 1月15日 必着でご返送ください。")
    assert found.deadline is not None
    assert local_date(found.deadline, rs.default_tz) == "2027-01-15"


def test_iso_and_slash_dates(rs) -> None:
    assert run(rs, "Please complete by 2026-09-18.").deadline is not None
    assert run(rs, "Deadline: 2026/09/18").deadline is not None


def test_english_month_name(rs) -> None:
    found = run(rs, "Please respond by Sep 18, 2026.")
    assert found.deadline is not None
    assert local_date(found.deadline, rs.default_tz) == "2026-09-18"


def test_a_date_without_a_marker_is_not_a_deadline(rs) -> None:
    """An interview time is a date too; only a marker makes one a due date."""
    assert run(rs, "面接は 9月20日 14:00 に行います。").deadline is None


def test_far_future_and_past_dates_are_rejected(rs) -> None:
    assert run(rs, "受検期限は 2019年3月1日 です。").deadline is None
    assert run(rs, "受検期限は 2030年3月1日 です。").deadline is None


def test_earliest_date_wins(rs) -> None:
    found = run(rs, "受検期限は 9月20日 です。別の締切は 9月10日 です。")
    assert found.deadline is not None
    assert local_date(found.deadline, rs.default_tz) == "2026-09-10"


def test_meeting_url_is_picked_up(rs) -> None:
    found = run(rs, "Join: https://zoom.us/j/1234567890", ["https://zoom.us/j/1234567890"])
    assert found.meeting_url == "https://zoom.us/j/1234567890"
    assert found.meeting_link_pending is False


def test_link_pending_only_without_a_link(rs) -> None:
    pending = run(rs, "接続先URLは前日までにお送りします。")
    assert pending.meeting_url is None
    assert pending.meeting_link_pending is True

    arrived = run(
        rs,
        "接続先URLは前日までにお送りします。 https://meet.google.com/abc-defg-hij",
        ["https://meet.google.com/abc-defg-hij"],
    )
    assert arrived.meeting_url is not None
    assert arrived.meeting_link_pending is False


def test_click_trackers_are_never_treated_as_meeting_links(rs) -> None:
    """Following a wrapped link would register an open on the sender's side."""
    found = run(
        rs,
        "Join the call: https://ct.sendgrid.net/ls/click?upn=abc",
        ["https://ct.sendgrid.net/ls/click?upn=abc"],
    )
    assert found.meeting_url is None


def test_portal_url_is_captured(rs) -> None:
    found = run(
        rs,
        "詳細はマイページをご確認ください。 https://acme.snar.jp/mypage",
        ["https://acme.snar.jp/mypage"],
    )
    assert found.portal_url == "https://acme.snar.jp/mypage"


def test_metadata_only_message_extracts_nothing(rs) -> None:
    found = extract.extract(
        rs,
        body=None,
        url_hits=[],
        received_at=RECEIVED,
        result=phrases.score(rs.phrases, subject="面接のご案内"),
    )
    assert found == extract.Extracted()
