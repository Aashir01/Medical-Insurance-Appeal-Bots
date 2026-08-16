"""Stripe subscription billing.

Two principles:

  * **Stripe is the source of truth; the local `Subscription` row is a cache.**
    Entitlement checks happen on every upload, so they must not make a network
    call. Webhooks keep the cache fresh.
  * **Fail open on infrastructure, closed on intent.** If Stripe is unreachable
    the practice keeps working (their appeals have deadlines). If they
    deliberately cancelled, they do not.

With `BILLING_ENABLED=false` (the default) every clinic is entitled and no
Stripe call is ever made, so the product runs fully without an account.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Clinic, Subscription, SubscriptionStatus

logger = logging.getLogger(__name__)

#: Stripe status -> ours. Anything unmapped is treated as unpaid.
_STATUS_MAP = {
    "trialing": SubscriptionStatus.trialing,
    "active": SubscriptionStatus.active,
    "past_due": SubscriptionStatus.past_due,
    "canceled": SubscriptionStatus.canceled,
    "incomplete_expired": SubscriptionStatus.canceled,
    "unpaid": SubscriptionStatus.unpaid,
    "incomplete": SubscriptionStatus.unpaid,
    "paused": SubscriptionStatus.unpaid,
}


class BillingError(RuntimeError):
    pass


def _stripe():
    settings = get_settings()
    if not settings.stripe_secret_key:
        raise BillingError("STRIPE_SECRET_KEY is not configured.")
    import stripe

    stripe.api_key = settings.stripe_secret_key
    return stripe


def ensure_subscription(db: Session, clinic: Clinic) -> Subscription:
    """Fetch or create the local billing row, starting a trial if new."""
    subscription = db.execute(
        select(Subscription).where(Subscription.clinic_id == clinic.id)
    ).scalars().first()
    if subscription is not None:
        return subscription

    settings = get_settings()
    subscription = Subscription(
        clinic_id=clinic.id,
        status=SubscriptionStatus.trialing,
        included_appeals=clinic.monthly_appeal_quota,
        trial_ends_at=datetime.now(timezone.utc) + timedelta(days=settings.trial_days),
    )
    db.add(subscription)
    db.flush()
    return subscription


def is_entitled(db: Session, clinic: Clinic) -> tuple[bool, str]:
    """May this clinic consume paid features? Returns (allowed, reason)."""
    settings = get_settings()
    if not settings.billing_enabled:
        return True, "billing disabled"

    subscription = ensure_subscription(db, clinic)
    if subscription.is_entitled:
        return True, subscription.status.value

    if subscription.status is SubscriptionStatus.trialing:
        return False, "Your trial has ended. Add a payment method to continue."
    return False, (
        "This practice does not have an active subscription. "
        "Update billing to continue filing appeals."
    )


def create_checkout_session(db: Session, clinic: Clinic, email: str) -> str:
    """Start a Stripe Checkout session and return its URL."""
    settings = get_settings()
    if not settings.stripe_price_id:
        raise BillingError("STRIPE_PRICE_ID is not configured.")

    stripe = _stripe()
    subscription = ensure_subscription(db, clinic)

    if not subscription.stripe_customer_id:
        customer = stripe.Customer.create(
            email=email,
            name=clinic.name,
            # Never put PHI in Stripe metadata -- it is not a BAA-covered store.
            metadata={"clinic_id": clinic.id},
        )
        subscription.stripe_customer_id = customer["id"]
        db.commit()

    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=subscription.stripe_customer_id,
        line_items=[{"price": settings.stripe_price_id, "quantity": 1}],
        success_url=f"{settings.base_url}/?billing=success",
        cancel_url=f"{settings.base_url}/?billing=cancelled",
        client_reference_id=clinic.id,
        subscription_data={"metadata": {"clinic_id": clinic.id}},
    )
    return session["url"]


def create_portal_session(db: Session, clinic: Clinic) -> str:
    """Stripe-hosted billing portal, so we never handle card details."""
    stripe = _stripe()
    subscription = ensure_subscription(db, clinic)
    if not subscription.stripe_customer_id:
        raise BillingError("This practice has no Stripe customer yet.")

    session = stripe.billing_portal.Session.create(
        customer=subscription.stripe_customer_id,
        return_url=get_settings().base_url,
    )
    return session["url"]


def verify_webhook(payload: bytes, signature: str | None) -> dict:
    """Verify and decode a Stripe webhook.

    Signature verification is mandatory: without it, anyone who can POST to the
    endpoint can grant themselves a subscription.
    """
    settings = get_settings()
    if not settings.stripe_webhook_secret:
        raise BillingError("STRIPE_WEBHOOK_SECRET is not configured.")
    if not signature:
        raise BillingError("Missing Stripe-Signature header.")

    stripe = _stripe()
    try:
        return stripe.Webhook.construct_event(
            payload, signature, settings.stripe_webhook_secret
        )
    except Exception as exc:  # noqa: BLE001 - stripe raises several types
        raise BillingError(f"Webhook signature verification failed: {exc}") from exc


def apply_webhook(db: Session, event: dict) -> str:
    """Update the local cache from a verified Stripe event."""
    event_type = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}

    if event_type.startswith("customer.subscription."):
        return _apply_subscription(db, obj)
    if event_type == "checkout.session.completed":
        clinic_id = obj.get("client_reference_id")
        if clinic_id:
            subscription = db.execute(
                select(Subscription).where(Subscription.clinic_id == clinic_id)
            ).scalars().first()
            if subscription:
                subscription.stripe_subscription_id = obj.get("subscription")
                subscription.status = SubscriptionStatus.active
                db.commit()
                return f"activated {clinic_id}"
    return f"ignored {event_type}"


def _apply_subscription(db: Session, obj: dict) -> str:
    clinic_id = (obj.get("metadata") or {}).get("clinic_id")
    customer_id = obj.get("customer")

    query = select(Subscription)
    if clinic_id:
        query = query.where(Subscription.clinic_id == clinic_id)
    elif customer_id:
        query = query.where(Subscription.stripe_customer_id == customer_id)
    else:
        return "ignored: no clinic reference"

    subscription = db.execute(query).scalars().first()
    if subscription is None:
        return "ignored: unknown subscription"

    subscription.stripe_subscription_id = obj.get("id")
    subscription.status = _STATUS_MAP.get(
        obj.get("status", ""), SubscriptionStatus.unpaid
    )
    subscription.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
    period_end = obj.get("current_period_end")
    if period_end:
        subscription.current_period_end = datetime.fromtimestamp(
            period_end, tz=timezone.utc
        )
    db.commit()
    return f"updated {subscription.clinic_id} -> {subscription.status.value}"
