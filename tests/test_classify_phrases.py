"""Tier 2: phrase scoring, the rejection core rule, and helper-category signals."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobpilot.classify import phrases
from jobpilot.classify.rules import load_rules
from jobpilot.domain import EmailCategory


@pytest.fixture
def rs(tmp_path: Path):
    return load_rules("japan", tmp_path)


def score(rs, subject: str = "", body: str | None = None) -> phrases.PhraseResult:
    return phrases.score(rs.phrases, subject=subject, body=body)


def test_subject_hits_outweigh_body_hits(rs) -> None:
    in_subject = score(rs, subject="Thank you for applying to Acme")
    in_body = score(rs, subject="Hello", body="thank you for applying to Acme")
    ack = EmailCategory.APPLIED.value
    assert in_subject.scores[ack] > in_body.scores[ack]


def test_full_width_text_is_normalised(rs) -> None:
    """NFKC runs before matching, so a full-width subject scores like its ASCII form."""
    wide = score(rs, subject="ＷＥＢテスト受検のご案内")
    narrow = score(rs, subject="WEBテスト受検のご案内")
    assert wide.scores == narrow.scores
    best = wide.best()
    assert best is not None
    assert best[0] == EmailCategory.TASK.value


def test_rejection_needs_a_core_phrase(rs) -> None:
    """A closing courtesy is not a rejection: Japanese offer mail uses the same words."""
    polite_only = score(
        rs,
        subject="内定のご連絡",
        body="今後のご活躍をお祈り申し上げます。",
    )
    assert EmailCategory.RESULT.value not in polite_only.core_hit

    real = score(rs, subject="選考結果のご連絡", body="誠に残念ながら見送らせていただきます。")
    assert EmailCategory.RESULT.value in real.core_hit


def test_ambiguous_result_subject_scores_result_notice(rs) -> None:
    """Pass and fail share this subject, so the phrase tier must not pick a side."""
    result = score(rs, subject="選考結果のご連絡")
    best = result.best()
    assert best is not None
    assert best[0] == EmailCategory.RESULT.value
    assert not result.has(phrases.PASS_MARKER)
    assert EmailCategory.RESULT.value not in result.core_hit


def test_pass_marker_is_a_helper_not_a_category(rs) -> None:
    result = score(rs, subject="選考結果のご連絡", body="書類選考を通過されました。")
    assert result.has(phrases.PASS_MARKER)
    assert phrases.PASS_MARKER not in result.scores


def test_event_type_override_beats_the_category_default(rs) -> None:
    final = score(rs, subject="最終面接のご案内")
    assert final.event_type(EmailCategory.INTERVIEW.value) == "final_interview"
    first = score(rs, subject="一次面接のご案内")
    assert first.event_type(EmailCategory.INTERVIEW.value) == "interview"


def test_track_hint_surfaces_internships(rs) -> None:
    result = score(rs, subject="インターンシップ選考のご案内")
    assert result.track_hint() == "intern"


def test_scope_limits_where_a_phrase_counts(rs) -> None:
    """`unfortunately` is body-scoped: it is far too common in subjects to mean anything."""
    assert EmailCategory.RESULT.value not in score(rs, subject="unfortunately").scores
    assert EmailCategory.RESULT.value in score(rs, subject="x", body="unfortunately").scores


def test_repeated_body_hits_are_capped(rs) -> None:
    once = score(rs, subject="x", body="unfortunately")
    many = score(rs, subject="x", body="unfortunately " * 40)
    ratio = many.scores[EmailCategory.RESULT.value] / once.scores[EmailCategory.RESULT.value]
    assert ratio <= phrases.MATCH_CAP


def test_helper_categories_cover_the_signals_the_pipeline_reads(rs) -> None:
    link = score(rs, subject="面接のご案内", body="接続先URLは前日までにお送りします。")
    assert link.has(phrases.LINK_PENDING)
    deadline = score(rs, subject="適性検査のご案内", body="受検期限は 9月25日 です。")
    assert deadline.has(phrases.DEADLINE_MARKER)
    forward = score(rs, subject="Fwd: interview", body="x")
    assert forward.has(phrases.FORWARD_MARKER)
    news = score(rs, subject="x", body="unsubscribe from these emails")
    assert news.has(phrases.NEWSLETTER_MARKER)


def test_english_and_chinese_load_alongside_japanese(rs) -> None:
    """Every pack loads global_en too, so a trilingual inbox needs no switching."""
    assert score(rs, subject="Interview invitation").scores
    assert score(rs, subject="面试邀请").scores


def test_each_direction_only_sees_its_own_phrases(rs) -> None:
    """The company asks for the assignment, the user reports sending it: two different lines."""
    company_side = "コーディングテストのご案内"
    user_side = "課題を提出いたしました"
    assessment = EmailCategory.TASK.value

    assert score(rs, subject=company_side).scores.get(assessment)
    assert not score(rs, subject=user_side).scores.get(assessment)

    outbound = phrases.score(rs.phrases, subject=user_side, direction="outbound")
    assert outbound.scores.get(assessment)
    assert assessment in outbound.core_hit
    assert not phrases.score(rs.phrases, subject=company_side, direction="outbound").scores


# ---------------------------------------------------------------- the six-category model (0004)


@pytest.mark.parametrize(
    ("subject", "kind"),
    [
        ("一次面接（技術面接）日程確定のご連絡", "technical"),
        ("【Acme】カジュアル面談日程のご案内", "casual"),
        ("人事面接のご案内", "hr"),
        ("Invitation: Technical interview with Acme", "technical"),
        ("Acme - Intro call scheduling", "intro"),
        ("Live coding session with Acme", "live_coding"),
        ("【Acme】技术面试邀请", "technical"),
        ("Acme HR面试安排", "hr"),
    ],
)
def test_the_kind_of_meeting_is_read_in_every_language(rs, subject: str, kind: str) -> None:
    result = phrases.score(rs.phrases, subject=subject)
    assert result.step_kind(EmailCategory.INTERVIEW.value) == kind


@pytest.mark.parametrize(
    "subject",
    [
        "【Acme】エントリーシートご提出のお願い",
        "＜Acme＞エントリーシート締切【6/25(木)AM10:00】前日です！",
        "【Acme】エントリーシート提出のご案内（提出期限4日前のご連絡）",
    ],
)
def test_a_request_to_hand_something_in_is_a_task(rs, subject: str) -> None:
    """These scored nothing before 0004: the table only knew the receipt, not the request."""
    best = phrases.score(rs.phrases, subject=subject).best()
    assert best is not None and best[0] == EmailCategory.TASK.value


def test_a_fixed_time_is_read_even_with_a_parenthesis_in_the_way(rs) -> None:
    result = phrases.score(rs.phrases, subject="一次面接（技術面接）日程確定のご連絡")
    assert result.mail_state(EmailCategory.INTERVIEW.value) == "set"


def test_a_rejection_and_an_offer_are_scored_apart_inside_result(rs) -> None:
    """One category now holds readings that used to be rivals; the stronger one must win."""
    offer = phrases.score(
        rs.phrases,
        subject="内定のご連絡",
        body="このたび内定をお出しすることになりました。今後のご活躍をお祈り申し上げます。",
    )
    assert offer.outcome(EmailCategory.RESULT.value) == "offer"
