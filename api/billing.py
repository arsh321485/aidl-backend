"""Plan upgrades from the website (plans.py has the plans themselves).

The admin opens the plans page from Slack (Admin Center → Upgrade plan),
picks the next plan, the topics its cards come from (Basic; Advanced
covers all topics) and — for Advanced — the delivery days and time,
previews the first cards (blurred) and goes to checkout.

Checkout:
- internal testing access (the one fixed code in settings.INTERNAL_PROMO_CODE, entered only in the plans
  page's "Have a promo code?" box: billing_views.promo_view → redeem) is not
  checkout. It never involves Stripe, and an organization that has it is never
  sent to payment (see checkout)
- admins listed in BILLING_UNLIMITED_ADMIN_EMAILS upgrade without paying
- Stripe (stripe_billing.py) when STRIPE_SECRET_KEY and the plan's
  STRIPE_PRICE_<PLAN> are set → hosted Checkout; the webhook activates it
- BILLING_TEST_MODE=True activates straight away (testing)
- otherwise the request is saved as pending and BILLING_SALES_EMAIL is told
Organization.billing (JSON): {"topics": {plan: [codes]}, "schedule": {days,
hour}, "pending": {...}, "history": [...]}.
"""

from __future__ import annotations

import hmac
import json

from django.conf import settings
from django.utils import timezone

from . import editions, plans
from .models import AIDLUser, Organization


class UpgradeError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("invalid upgrade")
        self.errors = errors


class ProviderNotConnected(RuntimeError):
    pass


def _load(org: Organization) -> dict:
    try:
        return json.loads(org.billing or "{}")
    except ValueError:
        return {}


def _save(org: Organization, data: dict) -> None:
    org.billing = json.dumps(data, ensure_ascii=False)
    org.save(update_fields=["billing", "updated_at"])


SCHOOL_PLAN = "basic"  # a school has one plan, "School"; it is stored under this code


def _price(plan: str, org: Organization | None = None) -> str:
    if editions.is_school(org) and plan != "trial":
        plan = "school"
    return (settings.PLAN_PRICES.get(plan) or "").strip() or "Price on request"


# ---------- what the plans page shows ----------

def plan_label(org: Organization, plan: str) -> str:
    """The plan's name. The stored plan code stays "enterprise"; people see Advanced, everywhere (Dec 2026)."""
    if editions.is_school(org):
        return "No plan yet" if plan == "trial" else "School"
    return plans.PLANS[plan]["label"]


def catalog(org: Organization) -> dict:
    current = plans.plan_key(org)
    data = _load(org)
    items = []
    school = editions.is_school(org)
    for key in (SCHOOL_PLAN,) if school else plans.ORDER:
        p = plans.PLANS[key]
        items.append({
            "key": key, "label": plan_label(org, key), "price": _price(key, org),
            "cards": plans.total_cards(key),
            "cadence": plans.cadence(org) if school else p["cadence"], "users": p["max_users"] or "As many as you buy",
            "picks_topics": p["picks_topics"], "all_topics": p["all_topics"],
            "custom_schedule": bool(p.get("custom_schedule")),
            "current": key == current or (school and current != "trial"), "available": plans.rank(key) >= plans.rank(current),
        })
    return {
        "organization": org.name,
        "current": current,
        "usage": plans.usage(org),
        "plans": items,
        "categories": plans.categories(org),
        "topics": data.get("topics") or {},
        "schedule": {"days": list(plans.PLANS["enterprise"]["schedule"]["days"]), **(data.get("schedule") or {}),
                     "hour": plans.schedule_of(org)["hour"]},  # the day shift's time, wherever it was last set
        "pending": data.get("pending"),
        "test_mode": settings.BILLING_TEST_MODE,
        "provider": settings.BILLING_PROVIDER,
        "payment_ready": {k: _stripe_ready(k, org) and not on_promo(org) for k in ("basic", "enterprise")},
        "sales_email": settings.BILLING_SALES_EMAIL,
        "preview_cards": PREVIEW_CARDS,
        "weekdays": list(plans.WEEKDAYS),
    }


PREVIEW_CARDS = 12


def preview(org: Organization, plan: str, topics: list[str]) -> dict:
    """The first cards `plan` adds beyond the Default 12 — titles only (the
    page shows them blurred; the card text stays on the server) — and how many
    it adds in all. `topics` only counts for a plan that picks topics; none
    does now."""
    if plan not in plans.ORDER or plan == "trial":
        return {"cards": [], "total": 0}
    default = {c["no"] for c in plans._packages(org)["default"]}
    picks = {plan: topics} if plans.PLANS[plan]["picks_topics"] else None
    cards = [c for c in plans.cards_for_plan(org, plan, picks) if c["no"] not in default]
    return {"cards": [{"no": c["no"], "title": c["title"], "type": c["type"], "category": c["category"]}
                      for c in cards[:PREVIEW_CARDS]],
            "total": len(cards)}


# ---------- upgrade ----------

def validate(org: Organization, plan: str, topics: list[str], schedule: dict | None, seats: int | None) -> dict:
    errors = {}
    if plan not in plans.ORDER or (editions.is_school(org) and plan == "enterprise"):
        errors["plan"] = "Choose a plan."
    elif plans.rank(plan) < plans.rank(plans.plan_key(org)):
        errors["plan"] = "To move to a smaller plan, contact the AIDL team."
    elif plan == "trial":
        errors["plan"] = "You're already on the Trial plan."
    codes = set(plans.all_topic_codes(org))
    if plan in plans.PLANS and plans.PLANS[plan]["picks_topics"]:
        if not topics:
            errors["topics"] = "Pick at least one topic."
        elif any(t not in codes for t in topics):
            errors["topics"] = "Unknown topic."
    if plan == "enterprise":
        days = sorted({int(d) for d in (schedule or {}).get("days", [])})
        hour = (schedule or {}).get("hour")
        if len(days) != 4 or any(d < 0 or d > 6 for d in days):
            errors["schedule"] = "Pick 4 delivery days."
        elif not isinstance(hour, int) or not 6 <= hour <= 20:
            errors["schedule"] = "Pick a delivery time between 06:00 and 20:00."
    if seats is not None and seats < plans.seat_holders(org).count():
        errors["seats"] = f"You already have {plans.seat_holders(org).count()} users."
    return errors


def _settle(org: Organization, by: AIDLUser | None) -> None:
    from .employee_flow import issue_waiting
    from .package_delivery import sync_organization

    sync_organization(org)
    if plans.plan_key(org) != "trial":
        issue_waiting(org)  # people who finished while the Trial was over (or the plan was full)
    if by is not None:
        refresh_slack(org, by)


def activate(org: Organization, plan: str, topics: list[str], schedule: dict | None, seats: int | None,
             by: AIDLUser | None, how: str, stripe: dict | None = None, promo: str = "",
             background: bool = False) -> None:
    """Switch the plan, save the picks and reschedule everyone's cards.
    `background`: a Slack popup must answer in 3 seconds, so the slow part follows."""
    data = _load(org)
    old_plan = plans.plan_key(org)
    if stripe:
        data["stripe"] = {k: v for k, v in stripe.items() if v}
    if plan == "enterprise":
        topics = plans.all_topic_codes(org)
    if topics:  # Basic: only an organization that picked topics before keeps a list; no list = all topics
        data.setdefault("topics", {})[plan] = topics
    new_hour = bool(plan == "enterprise" and schedule and int(schedule["hour"]) != plans.schedule_of(org)["hour"])
    if plan == "enterprise" and schedule:
        data["schedule"] = {"days": sorted({int(d) for d in schedule["days"]}), "hour": int(schedule["hour"])}
    data.pop("pending", None)
    data.setdefault("history", []).append({"plan": plan, "from": plans.plan_key(org), "topics": topics, "how": how,
                                           "by": by.email if by else "", "at": timezone.now().isoformat(),
                                           **({"promo": promo} if promo else {})})
    org.billing = json.dumps(data, ensure_ascii=False)
    org.plan = plan
    fields = ["billing", "plan", "updated_at"]
    if seats:
        org.seats_purchased = seats
        fields.append("seats_purchased")
    org.save(update_fields=fields)
    if new_hour:
        from .programme import use_plan_hour

        use_plan_hour(org)
    # The Trial is used up, and everyone's licence is valid for the new plan's period (users and seats stay).
    from . import trial

    trial.on_plan_change(org, old_plan, plan)
    if background:
        from .slack_modals import in_background

        in_background(_settle, org, by)
        return
    _settle(org, None)


def _stripe_ready(plan: str, org: Organization | None = None) -> bool:
    """The connected Stripe prices are the company plans': a school is never sent to them, or it would pay the wrong price."""
    from . import stripe_billing

    return not editions.is_school(org) and settings.BILLING_PROVIDER == "stripe" and stripe_billing.ready(plan)


def create_checkout(org: Organization, request_data: dict, by: AIDLUser) -> str:
    """The payment provider's checkout URL (activated later by its webhook)."""
    if settings.BILLING_PROVIDER == "stripe" and _stripe_ready(request_data["plan"], org):
        from . import stripe_billing

        return stripe_billing.create_checkout_session(org, by, request_data)
    raise ProviderNotConnected(f"Payment provider '{settings.BILLING_PROVIDER}' is not set up for this plan.")


def unlimited(user: AIDLUser) -> bool:
    return (user.email or "").strip().lower() in settings.BILLING_UNLIMITED_ADMIN_EMAILS


# ---------- internal testing access (the internal promo code, Slack workspaces of ours only) ----------

PROMO_REFUSED = "This code isn't valid for this workspace."
PROMO_PLAN = "enterprise"
_FREE_ACTIVATIONS = {"promo", "complimentary", "test_mode"}


def internal_workspace(org: Organization) -> bool:
    """One of our own Slack workspaces (settings.INTERNAL_SLACK_TEAMS)."""
    return bool(org.slack_team_id) and org.slack_team_id in settings.INTERNAL_SLACK_TEAMS


def on_promo(org: Organization) -> bool:
    """This organization's current plan came from a code."""
    data = _load(org)
    last = (data.get("history") or [{}])[-1]
    return (org.plan != "trial" and last.get("how") == "promo" and last.get("plan") == org.plan
            and not (data.get("stripe") or {}).get("subscription"))


def _real_subscription(org: Organization) -> bool:
    """Paying (Stripe), or on a paid plan set up by hand for a customer."""
    data = _load(org)
    if (data.get("stripe") or {}).get("subscription"):
        return True
    history = data.get("history") or []
    return org.plan != "trial" and (not history or history[-1].get("how") not in _FREE_ACTIVATIONS)


def promo_enabled() -> bool:
    """The server-side switch: INTERNAL_PROMO_ENABLED, and a code is set."""
    return bool(settings.INTERNAL_PROMO_ENABLED and settings.INTERNAL_PROMO_CODE)


def promo_available(org: Organization, user: AIDLUser) -> bool:
    """Whether the plans page shows "Have a promo code?": the code is switched on, this is one of our own
    Slack workspaces, and it is still on Trial. A paid plan or subscription is never touched."""
    return promo_enabled() and internal_workspace(org) and org.plan == "trial" and not _real_subscription(org)


def redeem(org: Organization, by: AIDLUser, code: str) -> None:
    """Turn on Advanced for internal testing. Raises UpgradeError; never reaches Stripe. Everything is judged
    on the organization the caller's own account belongs to (the caller checks billing permission)."""
    if not org.slack_team_id:
        raise UpgradeError({"promo_code": "Promo codes only work for organizations using Slack."})
    entered = (code or "").strip().upper()
    if not (promo_enabled() and internal_workspace(org)
            and hmac.compare_digest(entered.encode(), settings.INTERNAL_PROMO_CODE.encode())):
        raise UpgradeError({"promo_code": PROMO_REFUSED})
    if on_promo(org):
        raise UpgradeError({"promo_code": "This organization already has testing access."})
    if _real_subscription(org):
        raise UpgradeError({"promo_code": "This organization has a paid subscription, so a promo code can't be used."})
    if org.plan != "trial":
        raise UpgradeError({"promo_code": "A promo code can only be used on the Trial plan."})
    activate(org, PROMO_PLAN, [], None, None, by, how="promo", promo=settings.INTERNAL_PROMO_CODE, background=True)


def set_internal_plan(org: Organization, plan: str, by_name: str) -> None:
    """Django Admin: switch one of our own test organizations between Trial and
    Advanced. The same activation as a code; no payment."""
    if not internal_workspace(org) or plan not in ("trial", "enterprise"):
        raise UpgradeError({"plan": "Only our own test workspaces can be switched, to Trial or Advanced."})
    if plan == "trial":
        from . import trial

        trial.restart(org)  # testing the Trial again: it starts over when the programme next starts
    activate(org, plan, [], None, None, None, how="promo", promo=f"django-admin:{by_name}")
    from .slack_onboarding import primary_admin

    admin = primary_admin(org)
    if admin is not None:
        refresh_slack(org, admin)


def _promo_label(org: Organization) -> str:
    return ((_load(org).get("history") or [{}])[-1]).get("promo", "")


def change_testing_schedule(org: Organization, by: AIDLUser, days: list[int], hour: int) -> None:
    schedule = {"days": days, "hour": hour}
    errors = validate(org, org.plan, [], schedule, None)
    if errors:
        raise UpgradeError(errors)
    activate(org, org.plan, [], schedule, None, by, how="promo", promo=_promo_label(org), background=True)


def seen_event(org: Organization, event_id: str) -> bool:
    """Remember processed webhook events (Stripe may send one twice)."""
    if not event_id:
        return False
    data = _load(org)
    seen = data.setdefault("events", [])
    if event_id in seen:
        return True
    data["events"] = (seen + [event_id])[-50:]
    _save(org, data)
    return False


def org_for_subscription(subscription_id: str) -> Organization | None:
    if not subscription_id:
        return None
    for org in Organization.objects.filter(billing__contains=subscription_id):
        if (_load(org).get("stripe") or {}).get("subscription") == subscription_id:
            return org
    return None


def downgrade_to_trial(org: Organization, how: str) -> None:
    """A paid plan ended (cancelled / unpaid). The Trial doesn't start again, licences keep the dates they have, and
    awareness cards stop (sync_organization)."""
    from . import trial

    trial.consume(org)
    trial.mark_closed(org)  # a cancellation isn't "your Trial has ended"
    data = _load(org)
    data.setdefault("history", []).append({"plan": "trial", "from": plans.plan_key(org), "how": how,
                                           "at": timezone.now().isoformat()})
    data.pop("stripe", None)
    org.billing = json.dumps(data, ensure_ascii=False)
    org.plan = "trial"
    org.save(update_fields=["billing", "plan", "updated_at"])
    from .package_delivery import sync_organization

    sync_organization(org)
    if org.slack_channel_id:
        try:
            from .admin_home import refresh

            refresh(org)  # the plan, seats and cards shown in Slack (nothing else redraws after a cancellation)
        except Exception:  # noqa: BLE001 — the downgrade itself already succeeded
            pass


def checkout(org: Organization, by: AIDLUser, plan: str, topics: list[str], schedule: dict | None,
             seats: int | None) -> dict:
    if plan in plans.PLANS and not plans.PLANS[plan]["picks_topics"]:
        topics = plans.topics_for(org, plan)  # whatever an older page sends; earlier picks are kept
    errors = validate(org, plan, topics, schedule, seats)
    if errors:
        raise UpgradeError(errors)
    if on_promo(org):  # testing access is never sent to payment, whichever page it comes from
        if plans.rank(plan) > plans.rank(org.plan):
            raise UpgradeError({"plan": "Internal testing access doesn't include this plan."})
        activate(org, plan, topics, schedule, seats, by, how="promo", promo=_promo_label(org))
        refresh_slack(org, by)
        return {"status": "activated", "message": "Saved. No payment is involved with internal testing access."}
    request_data = {"plan": plan, "topics": topics, "schedule": schedule, "seats": seats}
    if unlimited(by):
        activate(org, plan, topics, schedule, seats, by, how="complimentary")
        refresh_slack(org, by)
        return {"status": "activated",
                "message": f"Your {plan_label(org, plan)} plan is active — no payment needed for this account."}
    if settings.BILLING_PROVIDER:
        try:
            return {"status": "redirect", "url": create_checkout(org, request_data, by)}
        except ProviderNotConnected:
            pass
    if settings.BILLING_TEST_MODE:
        activate(org, plan, topics, schedule, seats, by, how="test_mode")
        refresh_slack(org, by)
        return {"status": "activated",
                "message": f"Test mode: your {plan_label(org, plan)} plan is active — no payment was taken."}
    data = _load(org)
    data["pending"] = {**request_data, "by": by.email, "at": timezone.now().isoformat()}
    _save(org, data)
    _notify_aidl_team(org, by, request_data)
    return {"status": "pending",
            "message": "Online payment is being set up. Your choice is saved and the AIDL team will contact you "
                       "to complete the upgrade."}


def refresh_slack(org: Organization, by: AIDLUser) -> None:
    if not org.slack_channel_id:
        return
    try:
        from .slack_blocks import publish_admin_center

        publish_admin_center(org, by)
    except Exception:  # noqa: BLE001 — the upgrade itself already succeeded
        pass


def _notify_aidl_team(org: Organization, by: AIDLUser, request_data: dict) -> None:
    from django.core.mail import send_mail

    try:
        send_mail(subject=f"AIDL upgrade request: {org.name} → {request_data['plan']}",
                  message=f"{by.full_name or by.email} ({by.email}) asked to upgrade {org.name} to "
                          f"{request_data['plan']}.\nTopics: {', '.join(request_data['topics'])}\n"
                          f"Schedule: {request_data.get('schedule')}\nSeats: {request_data.get('seats')}",
                  from_email=settings.DEFAULT_FROM_EMAIL,
                  recipient_list=[settings.BILLING_SALES_EMAIL or settings.DEFAULT_FROM_EMAIL.split("<")[-1].strip(">")],
                  fail_silently=True)
    except Exception:  # noqa: BLE001
        pass
