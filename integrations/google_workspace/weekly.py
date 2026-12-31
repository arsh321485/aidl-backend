"""Weekly plan cards in Google Workspace: the awareness package (api/plans.py) after the licence.

Slack and Teams post these on the plan's schedule (api/package_delivery.py, api/teams_channel.py).
Gmail has no scheduler, so a card becomes "due" when its slot has passed: the first one right after
the licence, then one per slot on the plan's days (Trial and Basic Mon + Thu, Advanced (plan code enterprise) 4 a week or
the admin's own days) at the plan's hour, UTC. Each due card is one PackageDelivery row (status SENT),
the same rows Slack and Teams use, so progress, exports and acknowledgement numbers count it too.

`deliver()` is the one entry point. It runs when the person opens the side panel and from the job
`python manage.py workspace_weekly_cards` (Render cron, hourly), which also emails each new card and
sends one reminder email for a card still not acknowledged after 7 days.

At most one new card per run, for the latest slot that has passed: someone who was away, or a company
that approves cards late, gets the next card, not a pile of them at once.
A school gets cards on school days only, on its own card days (api/school.py).
Only cards an admin approved are delivered (api/card_approval.py); on Trial nothing after it ends.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.utils import timezone

from api.models import AIDLUser, Organization, PackageDelivery

logger = logging.getLogger(__name__)

REMIND_AFTER = timedelta(days=7)
_SCHOOL_WEEKS = 60  # how far ahead a school's next card day is looked for
_LOOKAHEAD = 30  # slots checked when looking for the latest one that has passed


def _rows(user: AIDLUser):
    return PackageDelivery.objects.filter(user_id=str(user.pk)).exclude(
        status__in=[PackageDelivery.Status.CANCELLED, PackageDelivery.Status.FAILED])


def _slots_after(start: datetime, org: Organization, user: AIDLUser, count: int = _LOOKAHEAD) -> list[datetime]:
    from api import editions, school
    from api.package_delivery import post_times
    from api.plans import schedule_of

    schedule = schedule_of(org, user)
    if not editions.is_school(org):
        return post_times(start, count, schedule)
    out, days = [], len(schedule["days"])
    if not days:  # a substitute teacher gets no weekly cards
        return out
    for _ in range(_SCHOOL_WEEKS // 10):  # only school days count: look past the holidays and the long break
        slots = post_times(start, days * 10, schedule)
        out += [s for s in slots if school.is_school_day(org, s)]
        if len(out) >= count:
            break
        start = slots[-1]
    return out[:count]


def _latest_slot(after: datetime, org: Organization, user: AIDLUser, now: datetime) -> datetime | None:
    """The last delivery slot in (after, now], or None."""
    start = after
    latest = None
    while True:
        slots = [s for s in _slots_after(start, org, user) if s <= now]
        if not slots:
            return latest
        latest = slots[-1]
        if len(slots) < _LOOKAHEAD:
            return latest
        start = latest


def next_slot(user: AIDLUser, org: Organization) -> datetime | None:
    """When the next card is due (for "Next card: …"), or None (none left / Trial over)."""
    from api import trial

    from api.card_approval import deliverable

    if trial.expired(org):
        return None
    had = set(_rows(user).values_list("card_no", flat=True))
    if not any(c["no"] not in had for c in deliverable(org, user)):
        return None  # nothing approved left to send
    last = _rows(user).order_by("-post_at").first()
    start = last.post_at if last else (user.licence_issued_at or timezone.now())
    slots = _slots_after(max(start, timezone.now()), org, user, 1)
    if not slots:
        return None
    when = slots[0]
    end = trial.ends_at(org)
    return None if end is not None and when > end else when


def _active(user: AIDLUser, org: Organization) -> bool:
    from api import trial

    return (user.licence_issued and not user.slack_left_at and user.role != AIDLUser.Role.ADMIN
            and str(user.organization_id) == str(org.pk) and not trial.expired(org))


def _school_waits(user: AIDLUser, org: Organization, now: datetime) -> bool:
    """A school's own rules: cards only on school days, one unread card at a time, none during a bus run, none for a
    substitute teacher."""
    from api import editions, school

    return editions.is_school(org) and (not school.card_days(org, user.job) or not school.is_school_day(org, now)
                                        or school.on_the_road(org, user.job, now) or bool(pending(user)))


def deliver(user: AIDLUser, org: Organization, now: datetime | None = None) -> PackageDelivery | None:
    """Give the person their next approved card if a slot has passed. Returns the new row, or None."""
    from api import trial
    from api.card_approval import deliverable
    from api.plans import plan_key

    if not _active(user, org):
        return None
    now = now or timezone.now()
    if _school_waits(user, org, now):
        return None
    rows = list(_rows(user))
    if rows:
        when = _latest_slot(max(r.post_at for r in rows), org, user, now)
        if when is None:
            return None
    else:  # the first card right after the licence
        when = now
    end = trial.ends_at(org)
    if end is not None and when > end:
        return None
    had = {r.card_no for r in rows}
    card = next((c for c in deliverable(org, user) if c["no"] not in had), None)
    if card is None:  # nothing approved left: the slot passes, like in Slack
        return None
    return PackageDelivery.objects.create(
        organization_id=str(org.pk), user_id=str(user.pk), package=plan_key(org), card_no=card["no"],
        post_order=card["position"], post_at=when, status=PackageDelivery.Status.SENT)


def pending(user: AIDLUser) -> list[PackageDelivery]:
    """Cards the person has but hasn't pressed ✅ Got it on, oldest first."""
    return list(_rows(user).filter(status=PackageDelivery.Status.SENT, acked_at__isnull=True).order_by("post_at"))


def counts(user: AIDLUser) -> tuple[int, int]:
    """(acknowledged, received)."""
    rows = _rows(user).filter(status=PackageDelivery.Status.SENT)
    return rows.filter(acked_at__isnull=False).count(), rows.count()


def acknowledge(user: AIDLUser, no: str) -> bool:
    """✅ Got it. True the first time."""
    row = _rows(user).filter(card_no=no).first()
    if row is None or row.acked_at:
        return False
    row.acked_at = timezone.now()
    row.save(update_fields=["acked_at"])
    return True


def card(no: str) -> dict:
    from api.plans import card_by_no

    return card_by_no(no) or {"no": no, "title": "AIDL card", "category": ""}


# ---------- the hourly job ----------

def workspace_orgs():
    from .models import WorkspaceMember

    ids = set(WorkspaceMember.objects.values_list("organization_id", flat=True))
    return Organization.objects.filter(pk__in=list(ids), is_active=True)


def run(now: datetime | None = None) -> dict:
    """Every Workspace company: deliver due cards (one email each) and the 7-day reminders."""
    from api import editions, school
    from api.licensing import learners

    from . import mail

    now = now or timezone.now()
    out = {"delivered": 0, "reminded": 0}
    for org in workspace_orgs():
        if editions.is_school(org) and not school.is_school_day(org, now):
            continue  # no cards and no reminders in a break
        for user in learners(org).filter(licence_issued=True):
            try:
                row = deliver(user, org, now)
                if row is not None:
                    out["delivered"] += 1
                    mail.weekly_card(user, org, row)
                for row in pending(user):
                    if row.reminded_at is None and row.post_at <= now - REMIND_AFTER:
                        row.reminded_at = now
                        row.save(update_fields=["reminded_at"])
                        out["reminded"] += bool(mail.weekly_card(user, org, row, reminder=True))
            except Exception:  # noqa: BLE001  (one person must not stop the rest)
                logger.exception("google workspace weekly cards for %s", user.pk)
    return out
