"""Synthetic recruiting mail for the classifier tests. Fictional data only.

Addresses use the RFC 2606 reserved suffixes (``*.example``, ``example.com``) so
``scripts/check_pii.py`` never has to decide whether a fixture leaked a real mailbox. Vendor
domains that appear in the region packs (greenhouse.io, snar.jp, ...) are platform facts, not
personal data, and are allow-listed there.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from jobpilot.domain import EmailCategory, EmailMessageCreate, EventType

BASE_MS = int(datetime(2026, 9, 1, 9, 0, tzinfo=UTC).timestamp() * 1000)
DAY_MS = 86_400_000


def make_record(
    gmail_id: str,
    *,
    account_id: int = 1,
    thread_id: str | None = None,
    subject: str = "",
    snippet: str = "",
    body: str | None = None,
    from_addr: str | None = "recruiting@acme.example",
    from_name: str | None = "Acme",
    to: str | None = None,  # the raw To header; the only identity an outbound mail carries
    reply_to: str | None = None,
    sender: str | None = None,
    urls: list[str] | None = None,
    labels: tuple[str, ...] = ("INBOX",),
    list_unsubscribe: bool = False,
    day: int = 0,
    language: str | None = None,
) -> EmailMessageCreate:
    """One stored message, already parsed. ``urls`` stand in for what the body linked to."""
    return EmailMessageCreate(
        account_id=account_id,
        gmail_id=gmail_id,
        thread_id=thread_id or gmail_id,
        internal_date_ms=BASE_MS + day * DAY_MS,
        raw_format="full" if body is not None else "metadata",
        label_ids=list(labels),
        from_addr=from_addr,
        from_domain=from_addr.split("@")[-1] if from_addr else None,
        from_name=from_name,
        from_name_public=from_name,
        reply_to_addr=reply_to,
        sender_addr=sender,
        to_addr=to,
        has_list_unsubscribe=list_unsubscribe,
        subject=subject,
        subject_public=subject,
        snippet=snippet or subject,
        snippet_public=snippet or subject,
        body_text=body,
        body_urls=[{"host": u.split("/")[2], "url": u} for u in (urls or [])]
        if body is not None
        else None,
        language=language,  # type: ignore[arg-type]
    )


@dataclass(frozen=True)
class Case:
    """A fixture message plus what the rules are expected to make of it."""

    name: str
    record: EmailMessageCreate
    category: EmailCategory
    event_type: EventType | None = None
    company: str | None = None
    needs_review: bool | None = None
    tags: tuple[str, ...] = field(default_factory=tuple)


def corpus() -> list[Case]:
    """A trilingual sample that mirrors the step-2a exit criterion.

    The exit bar is 27 of 30 real messages classified correctly; this is the automated stand-in,
    so a rule edit that breaks a whole language shows up as a failing test rather than as a
    surprise during the next backfill.
    """
    return [
        # ---------------------------------------------------------------- English, ATS vendors
        Case(
            "greenhouse_ack",
            make_record(
                "en1",
                from_addr="no-reply@us.greenhouse-mail.io",
                from_name="Acme Recruiting",
                subject="Thank you for applying to Acme",
                body="Thanks for applying. We have received your application and will be in touch.",
            ),
            EmailCategory.APPLICATION_ACK,
            EventType.ACK,
        ),
        Case(
            "greenhouse_rejection",
            make_record(
                "en2",
                from_addr="no-reply@us.greenhouse-mail.io",
                from_name="Acme Recruiting",
                subject="Update on your application",
                body=(
                    "Unfortunately we have decided not to move forward with your application"
                    " at this time. We wish you the best."
                ),
            ),
            EmailCategory.REJECTION,
            EventType.REJECTION,
        ),
        Case(
            "ashby_interview",
            make_record(
                "en3",
                from_addr="no-reply@ashbyhq.com",
                from_name="Nimbus Labs",
                subject="Interview invitation - Nimbus Labs",
                body="Your interview is scheduled for next week. Join here https://zoom.us/j/9876",
                urls=["https://zoom.us/j/9876"],
            ),
            EmailCategory.INTERVIEW_CONFIRMED,
            EventType.INTERVIEW,
            tags=("meeting_url",),
        ),
        Case(
            "ashby_self_schedule",
            make_record(
                "en4",
                from_addr="no-reply@ashbyhq.com",
                from_name="Nimbus Labs",
                subject="Schedule your interview with Nimbus Labs",
                body="Please select a time that works for you using the link below.",
                urls=["https://app.ashbyhq.com/scheduling/abc"],
            ),
            EmailCategory.SCHEDULING_REQUEST,
            EventType.SCHEDULING,
        ),
        Case(
            "assessment_invite",
            make_record(
                "en5",
                from_addr="no-reply@hackerrank.com",
                from_name="Acme",
                subject="Coding challenge for Acme",
                body="You have been invited to complete an online assessment. Deadline: 2026/09/20.",
                urls=["https://www.hackerrank.com/tests/abc"],
            ),
            EmailCategory.ASSESSMENT_INVITE,
            EventType.ASSESSMENT,
            tags=("deadline",),
        ),
        Case(
            "offer_letter",
            make_record(
                "en6",
                from_addr="people@nimbus.example",
                from_name="Nimbus Labs",
                subject="Your offer from Nimbus Labs",
                body="We are pleased to offer you the position. The offer letter is attached.",
            ),
            EmailCategory.OFFER,
            EventType.OFFER,
        ),
        Case(
            "linkedin_job_alert",
            make_record(
                "en7",
                from_addr="jobalerts-noreply@linkedin.com",
                from_name="LinkedIn Job Alerts",
                subject="30 new jobs for you",
                body="New jobs for you this week. Unsubscribe here.",
                list_unsubscribe=True,
            ),
            EmailCategory.NEWSLETTER,
            None,
        ),
        # ---------------------------------------------------------------- Japanese
        Case(
            "ja_entry_ack",
            make_record(
                "ja1",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="【Acme】エントリー受付完了のお知らせ",
                body="エントリーを受け付けました。書類選考の上、追ってご連絡いたします。",
                language="ja",
            ),
            EmailCategory.APPLICATION_ACK,
            EventType.ENTRY,
        ),
        Case(
            "ja_rejection",
            make_record(
                "ja2",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="選考結果のご連絡",
                body=(
                    "慎重に選考を重ねました結果、誠に残念ながら今回はご期待に沿えない結果と"
                    "なりました。今後のご活躍をお祈り申し上げます。"
                ),
                language="ja",
            ),
            EmailCategory.REJECTION,
            EventType.REJECTION,
        ),
        Case(
            "ja_pass",
            make_record(
                "ja3",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="選考結果のご連絡",
                body="書類選考を通過されました。次回選考のご案内をお送りします。",
                language="ja",
            ),
            EmailCategory.SCREENING_PASS,
            EventType.PASS,
        ),
        Case(
            "ja_interview_invite",
            make_record(
                "ja4",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="一次面接のご案内",
                body="日時: 9月20日 14:00 より。接続先URLは前日までにお送りします。",
                language="ja",
            ),
            EmailCategory.INTERVIEW_CONFIRMED,
            EventType.INTERVIEW,
            tags=("link_pending",),
        ),
        Case(
            "ja_final_interview",
            make_record(
                "ja5",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="最終面接のご案内",
                body="最終面接の日程が確定しました。",
                language="ja",
            ),
            EmailCategory.INTERVIEW_CONFIRMED,
            EventType.FINAL_INTERVIEW,
        ),
        Case(
            "ja_web_test",
            make_record(
                "ja6",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="適性検査受検のご案内",
                body="受検期限は 9月25日 です。受検URLからお進みください。",
                urls=["https://web1.e-exams.jp/abc"],
                language="ja",
            ),
            EmailCategory.ASSESSMENT_INVITE,
            EventType.WEB_TEST,
            tags=("deadline",),
        ),
        Case(
            "ja_scheduling",
            make_record(
                "ja7",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="面接日程調整のお願い",
                body="下記候補日よりご都合のよい日時をお知らせください。",
                language="ja",
            ),
            EmailCategory.SCHEDULING_REQUEST,
            EventType.SCHEDULING,
        ),
        Case(
            "ja_offer_informal",
            make_record(
                "ja8",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="内々定のご連絡",
                body="このたび内々定をお出しすることになりました。",
                language="ja",
            ),
            EmailCategory.OFFER,
            EventType.OFFER_INFORMAL,
        ),
        Case(
            "ja_offer_docs",
            make_record(
                "ja9",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="内定承諾書のご提出について",
                body="内定承諾書を 10月5日 必着でご返送ください。",
                language="ja",
            ),
            EmailCategory.OFFER_DOCS,
            EventType.OFFER,
            tags=("deadline",),
        ),
        Case(
            "ja_portal_stub",
            make_record(
                "ja10",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="マイページに新着のお知らせがあります",
                body="詳細はマイページをご確認ください。",
                urls=["https://acme.snar.jp/mypage"],
                language="ja",
            ),
            EmailCategory.PORTAL_UPDATE,
            EventType.PORTAL_CHECK_REQUIRED,
        ),
        Case(
            "ja_withdrawal",
            make_record(
                "ja11",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="選考辞退の受付について",
                body="選考辞退のご連絡を承りました。",
                language="ja",
            ),
            EmailCategory.WITHDRAWAL_ACK,
            EventType.WITHDRAWN,
        ),
        Case(
            "ja_event",
            make_record(
                "ja12",
                from_addr="acme@snar.jp",
                from_name="Acme 採用担当",
                subject="会社説明会のご案内",
                body="会社説明会を開催します。",
                language="ja",
            ),
            EmailCategory.EVENT,
            EventType.NOTE,
        ),
        Case(
            "ja_relay_scout",
            make_record(
                "ja13",
                from_addr="job-s27@mynavi.jp",
                from_name="マイナビ",
                subject="【Nimbus Labs】よりメッセージが届いています",
                body="スカウトが届いています。",
                list_unsubscribe=True,
                language="ja",
            ),
            EmailCategory.OUTREACH,
            EventType.NOTE,
            company="Nimbus Labs",
            tags=("relay",),
        ),
        # ---------------------------------------------------------------- Chinese
        Case(
            "zh_ack",
            make_record(
                "zh1",
                from_addr="hr@acme.example",
                from_name="Acme",
                subject="感谢您投递 Acme",
                body="我们已收到您的简历，会尽快与您联系。",
                language="zh",
            ),
            EmailCategory.APPLICATION_ACK,
            EventType.ACK,
        ),
        Case(
            "zh_interview",
            make_record(
                "zh2",
                from_addr="hr@acme.example",
                from_name="Acme",
                subject="面试邀请",
                body="邀请您参加面试，请查收。",
                language="zh",
            ),
            EmailCategory.INTERVIEW_CONFIRMED,
            EventType.INTERVIEW,
        ),
        Case(
            "zh_rejection",
            make_record(
                "zh3",
                from_addr="hr@acme.example",
                from_name="Acme",
                subject="应聘结果通知",
                body="很遗憾，您的经历与该岗位暂不合适。",
                language="zh",
            ),
            EmailCategory.REJECTION,
            EventType.REJECTION,
        ),
        Case(
            "zh_offer",
            make_record(
                "zh4",
                from_addr="hr@acme.example",
                from_name="Acme",
                subject="录用通知",
                body="恭喜您通过面试，现发出录用通知。",
                language="zh",
            ),
            EmailCategory.OFFER,
            EventType.OFFER,
        ),
        # ---------------------------------------------------------------- things to ignore
        Case(
            "self_sent",
            make_record(
                "own1",
                from_addr="me@example.com",
                from_name="Me",
                subject="Re: interview",
                body="Thank you, I confirm the time.",
                labels=("SENT",),
            ),
            EmailCategory.OTHER,
            None,
            tags=("self",),
        ),
        Case(
            "zoom_system",
            make_record(
                "sys1",
                from_addr="no-reply@zoom.us",
                from_name="Zoom",
                subject="Your Zoom account",
                body="Your account settings changed.",
            ),
            EmailCategory.SYSTEM,
            None,
        ),
    ]
