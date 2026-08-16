"""Subscription management (Stripe).

Card details never touch this service: checkout and the billing portal are
Stripe-hosted. What lives here is entitlement state and the webhook that keeps
it fresh.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.db import get_db
from app.deps import Principal, current_user, require_admin
from app.models import Clinic
from app.schemas import CheckoutOut, SubscriptionOut
from app.services import billing

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/billing", tags=["billing"])


@router.get("/subscription", response_model=SubscriptionOut)
def get_subscription(
    principal: Principal = Depends(current_user), db: Session = Depends(get_db)
) -> SubscriptionOut:
    settings = get_settings()
    clinic = db.get(Clinic, principal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")

    subscription = billing.ensure_subscription(db, clinic)
    db.commit()
    entitled, _ = billing.is_entitled(db, clinic)
    return SubscriptionOut(
        plan=subscription.plan,
        status=subscription.status.value,
        included_appeals=subscription.included_appeals,
        current_period_end=subscription.current_period_end,
        cancel_at_period_end=subscription.cancel_at_period_end,
        trial_ends_at=subscription.trial_ends_at,
        is_entitled=entitled,
        billing_enabled=settings.billing_enabled,
    )


@router.post("/checkout", response_model=CheckoutOut)
def start_checkout(
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CheckoutOut:
    clinic = db.get(Clinic, principal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")
    try:
        url = billing.create_checkout_session(db, clinic, principal.email or "")
    except billing.BillingError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    audit.record(
        db, action="billing.checkout_started", clinic_id=principal.clinic_id,
        actor_id=principal.id, actor_email=principal.email, request=request,
    )
    db.commit()
    return CheckoutOut(url=url)


@router.post("/portal", response_model=CheckoutOut)
def open_portal(
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CheckoutOut:
    clinic = db.get(Clinic, principal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")
    try:
        url = billing.create_portal_session(db, clinic)
    except billing.BillingError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return CheckoutOut(url=url)


@router.post("/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, db: Session = Depends(get_db)) -> Response:
    """Stripe -> local entitlement cache.

    Unauthenticated by design (Stripe cannot hold a session), so the signature
    check is the only thing standing between this endpoint and anyone granting
    themselves a subscription. It is mandatory, never optional.
    """
    payload = await request.body()
    signature = request.headers.get("stripe-signature")
    try:
        event = billing.verify_webhook(payload, signature)
    except billing.BillingError as exc:
        logger.warning("Rejected Stripe webhook: %s", exc)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    result = billing.apply_webhook(db, event)
    logger.info("Stripe webhook %s -> %s", event.get("type"), result)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
