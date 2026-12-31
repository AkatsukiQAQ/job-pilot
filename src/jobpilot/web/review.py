"""Routes for the review queue: read the undecided classifications, settle one."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request

from jobpilot.services import gmail_sync
from jobpilot.services import review as review_service
from jobpilot.store.repo import CampaignRepo
from jobpilot.web.deps import Conn, error, settings_of
from jobpilot.web.schemas import ReviewCountOut, ReviewItemOut, VerdictIn

router = APIRouter(prefix="/api")

VERDICT_ACCEPT = "accept"
VERDICT_CORRECT = "correct"
VERDICT_IGNORE = "ignore"


@router.get("/review")
def list_review(
    conn: Conn,
    request: Request,
    account_id: Annotated[int | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[ReviewItemOut]:
    settings = settings_of(request)
    rs, campaign = gmail_sync.load_rule_set(conn, settings)
    items = review_service.list_queue(
        conn,
        rs=rs,
        campaign=campaign,
        limit=limit,
        account_id=account_id,
        category=category,
    )
    return [ReviewItemOut(**review_service.item_as_dict(i)) for i in items]


@router.get("/review/count")
def review_count(conn: Conn) -> ReviewCountOut:
    """Deliberately global, not per campaign.

    A message whose company could not be resolved belongs to no campaign at all, so filtering
    the queue by the selected cycle would hide exactly the items that most need a human. The
    sidebar badge and the board's fourth tile therefore show the same number.
    """
    return ReviewCountOut(count=review_service.count_pending(conn))


@router.post("/review/{msg_id}")
def decide(msg_id: int, body: VerdictIn, conn: Conn, request: Request) -> ReviewCountOut:
    settings = settings_of(request)
    campaign = CampaignRepo(conn).get_active()
    if campaign is None:
        raise error(409, "no_active_campaign")
    rs, _ = gmail_sync.load_rule_set(conn, settings)
    try:
        if body.verdict == VERDICT_ACCEPT:
            review_service.accept(
                conn,
                msg_id,
                rs=rs,
                campaign=campaign,
                review_threshold=settings.review_threshold,
                application_id=body.application_id,
                company_name=body.company_name,
            )
        elif body.verdict == VERDICT_CORRECT:
            review_service.correct(
                conn,
                msg_id,
                rs=rs,
                campaign=campaign,
                review_threshold=settings.review_threshold,
                application_id=body.application_id,
                company_name=body.company_name,
                track=body.track,
                category=body.category,
                outcome=body.outcome,
            )
        else:
            review_service.ignore(conn, msg_id, review_threshold=settings.review_threshold)
    except review_service.AlreadyDecided as e:
        raise error(409, "already_decided") from e
    except review_service.TargetRequired as e:
        raise error(422, "target_required") from e
    except review_service.ReviewItemMissing as e:
        raise error(404, "not_found") from e

    if body.verdict != VERDICT_IGNORE:
        # The verdict taught the resolver a company; the rest of that company's mail can settle
        # itself now. Ignoring one message teaches nothing, so it skips this.
        review_service.settle_pending(
            conn,
            rs=rs,
            campaign=campaign,
            review_threshold=settings.review_threshold,
            own=gmail_sync.own_addresses(conn),
        )
    return ReviewCountOut(count=review_service.count_pending(conn))


__all__ = ["router"]
