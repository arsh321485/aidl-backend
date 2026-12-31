"""Licence renewal — 3-month cycle for paid org plans.

Every org licence is valid for ORG_LICENCE_DAYS (90). Before it expires the
employee must re-acknowledge ALL policy cards that have been sent so far.
Two reminders are sent: 7 days and 3 days before expiry. If the employee
does not re-acknowledge in time, the licence expires.

The renewal clears the employee's existing policy-card acknowledgements so
they go through the full card flow again (cards are re-delivered the same
way as first time). Highway Code and Traffic Light are NOT re-required —
only the AUP policy cards.

Flow:
1. `needs_renewal(member, org)` → True when the licence is within the
   renewal window (≤ 7 days to expiry) and the employee hasn't renewed yet.
2. `start_renewal(member, org)` → clears the employee's policy-card
   acknowledgements and marks the renewal as started.
3. When the employee re-acknowledges all policy cards, the normal
   `issue_licence_if_ready` path detects completion and calls
   `renew_licence(member, org)` which extends the expiry.
4. `send_renewal_reminders(org)` — daily job: sends reminders to employees
   whose licences expire soon and who haven't started renewing.
5. `expire_unrenewed(org)` — daily job: expires licences past their date.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from .models import Acknowledgement, AIDLUser, Organization

logger = logging.getLogger(__name__)


def _is_paid(org: Organization | None) -> bool:
    if org is None:
        return False
    from .plans import plan_key
    return plan_key(org) in ("basic", "enterprise")


def _windows(org: Organization) -> tuple[int, int]:
    """(first, second): how many days before the expiry a renewal opens and its reminders go out. A school's staff renew
    in the first 30 days of the new school year."""
    from . import editions, school, trial

    first, second = trial.renewal_reminder_days()
    return (school.RENEW_DAYS, first) if editions.is_school(org) else (first, second)


def needs_renewal(member: AIDLUser, org: Organization | None) -> bool:
    """True if the member's licence is active, on a paid plan, and within
    the renewal window (≤ 7 days to expiry)."""
    if not _is_paid(org) or not member.licence_issued or member.slack_left_at:
        return False
    expires = member.licence_expires_at
    if expires is None:
        return False
    first_reminder, _ = _windows(org)
    return timezone.now() >= expires - timedelta(days=first_reminder)


def renewal_due_date(member: AIDLUser) -> str | None:
    """The expiry date as 'dd/mm/yyyy', or None."""
    if member.licence_expires_at is None:
        return None
    return member.licence_expires_at.strftime("%d/%m/%Y")


def is_renewal_started(member: AIDLUser) -> bool:
    """True if the renewal cycle was started (acks cleared) but the licence
    hasn't been renewed yet — the employee is mid-renewal."""
    return bool(member.licence_issued and member.aup_signed is False
                and member.licence_renewed_at != member.licence_expires_at)


def is_renewing(member: AIDLUser, org: Organization | None) -> bool:
    """The renewal is under way: the policy cards are to be agreed to again, whether or not the date has passed."""
    return not member.aup_signed and needs_renewal(member, org)


def _again(org: Organization) -> list[int]:
    """The policy cards a renewal reads again; [] = all of them. A school's staff read three (school.RENEW_POINTS)."""
    from . import aup_store, editions, school

    if not editions.is_school(org):
        return []
    sent = aup_store.required_points(org)
    return [n for n in school.RENEW_POINTS if n in sent]


def start_renewal(member: AIDLUser, org: Organization) -> bool:
    """Clear policy-card acknowledgements so the employee goes through them
    again. Returns False if renewal isn't needed or already started."""
    from . import quick_checks

    if not needs_renewal(member, org):
        return False

    again = Acknowledgement.objects.filter(user_id=str(member.pk), item__startswith="aup_")
    points = _again(org)
    if points:
        again = again.filter(item__in=[f"aup_{n}" for n in points])
    again.delete()

    member.aup_signed = False
    member.aup_signed_at = None
    quick_checks.forget_policy(member)
    member.save(update_fields=["aup_signed", "aup_signed_at", "quick_checks", "updated_at"])

    _clear_delivery_claims(member, org)
    return True


def _clear_delivery_claims(member: AIDLUser, org: Organization) -> None:
    """Remove this member's delivery claims from aup_data so the cards can
    be re-delivered to them."""
    import json
    for _ in range(5):
        org.refresh_from_db(fields=["aup_data"])
        before = org.aup_data
        try:
            data = json.loads(before or "{}")
        except ValueError:
            return
        cards = data.get("cards") or {}
        who = str(member.pk)
        changed = False
        for c in cards.values():
            if who in (c.get("delivered") or {}):
                del c["delivered"][who]
                changed = True
        if not changed:
            return
        after = json.dumps(data, ensure_ascii=False)
        if Organization.objects.filter(pk=org.pk, aup_data=before).update(aup_data=after):
            org.aup_data = after
            return


def renew_licence(member: AIDLUser, org: Organization) -> bool:
    """Extend the licence by another ORG_LICENCE_DAYS. Called when the
    employee has re-acknowledged all policy cards."""
    from . import trial

    if not member.licence_issued:
        return False
    now = timezone.now()
    member.licence_renewed_at = now
    member.licence_expires_at = trial.licence_end(org, now)
    member.save(update_fields=["licence_renewed_at", "licence_expires_at", "updated_at"])
    logger.info("licence renewed for user %s, new expiry %s", member.pk, member.licence_expires_at)
    return True


def members_needing_renewal(org: Organization) -> list[AIDLUser]:
    """All learners whose licence expires within the reminder window."""
    if not _is_paid(org):
        return []
    first_reminder, _ = _windows(org)
    cutoff = timezone.now() + timedelta(days=first_reminder)
    return list(
        AIDLUser.objects.filter(
            organization_id=str(org.pk),
            licence_issued=True,
            licence_expires_at__lte=cutoff,
            slack_left_at__isnull=True,
            is_active=True,
        ).exclude(role=AIDLUser.Role.ADMIN)
    )


def members_expired(org: Organization) -> list[AIDLUser]:
    """All learners whose licence has expired (past the expiry date)."""
    if not _is_paid(org):
        return []
    now = timezone.now()
    return list(
        AIDLUser.objects.filter(
            organization_id=str(org.pk),
            licence_issued=True,
            licence_expires_at__lt=now,
            slack_left_at__isnull=True,
            is_active=True,
        ).exclude(role=AIDLUser.Role.ADMIN)
    )


def expire_unrenewed(org: Organization) -> int:
    """Expire licences that are past their date. Returns the count."""
    expired_members = members_expired(org)
    count = 0
    for member in expired_members:
        if member.aup_signed:
            continue
        count += 1
        logger.info("licence expired for user %s (org %s)", member.pk, org.pk)
    return count


# ---------- reminders ----------

def _slack_id(member: AIDLUser) -> str:
    mid = member.microsoft_id or ""
    return mid.split(":")[-1] if mid.startswith("slack:") else ""


def _send_slack_renewal_reminder(org: Organization, member: AIDLUser, days_left: int) -> bool:
    from . import slack_client

    token = slack_client.bot_token(org)
    slack_id = _slack_id(member)
    if not token or not slack_id:
        return False
    due = renewal_due_date(member) or "soon"
    text = (
        f"🔄 *Your AI Driving Licence expires on {due}* ({days_left} day{'s' if days_left != 1 else ''} left).\n"
        "Re-acknowledge your company's AI policy to renew it. "
        "Your policy cards will be sent again — please review and agree to each one."
    )
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    res = slack_client.send_dm(token, org, slack_id, text="Your licence is due for renewal", blocks=blocks)
    return bool(res.get("ok"))


def _send_teams_renewal_reminder(org: Organization, member: AIDLUser, days_left: int) -> bool:
    from .teams_channel import email, is_teams

    if not is_teams(org):
        return False
    due = renewal_due_date(member) or "soon"
    subject = f"Your AI Driving Licence expires on {due}"
    body = (
        f"Your AI Driving Licence expires in {days_left} day{'s' if days_left != 1 else ''}.\n\n"
        "To renew it, review and agree to each of your company's AI policy cards.\n"
        "Open the AIDL channel in Teams to see your cards."
    )
    return email(member, subject, body)


def _send_reminder(org: Organization, member: AIDLUser, days_left: int) -> bool:
    """On the member's own platform: Gmail (an email), Google Classroom (a post only they and
    their teachers see), else a Slack DM or, for Teams, an email."""
    mid = member.microsoft_id or ""
    if mid.startswith("gworkspace:"):
        from integrations.google_workspace.mail import renewal_reminder

        return renewal_reminder(member, org, days_left)
    if mid.startswith("google:"):
        from integrations.google_classroom.learners import post_renewal_reminder

        return post_renewal_reminder(org, member, days_left)
    return (_send_slack_renewal_reminder(org, member, days_left)
            or _send_teams_renewal_reminder(org, member, days_left))


def send_renewal_reminders(org: Organization) -> int:
    """Remind members whose licences expire soon and who haven't renewed yet,
    on their own platform. Two reminders: 7 days and 3 days before expiry."""
    from .admin_setup import state, update

    first_days, second_days = _windows(org)
    now = timezone.now()
    setup = state(org)
    reminded = dict(setup.get("renewal_reminded") or {})
    sent = 0

    for member in members_needing_renewal(org):
        expires = member.licence_expires_at
        # Not "aup_signed": the renewal starts right after the first reminder (process_renewals) and
        # un-signs the policy, which would have stopped the second reminder. Only an expired licence
        # has nothing left to remind about.
        if expires < now:
            continue
        days_left = max(0, (expires - now).days)
        uid = str(member.pk)
        member_reminded = reminded.get(uid) or {}
        # Reminders belong to one expiry date: after a renewal, the next cycle reminds again.
        if member_reminded.get("for") != expires.isoformat():
            member_reminded = {"for": expires.isoformat()}

        key = ""
        if days_left <= second_days and not member_reminded.get("second"):
            key = "second"
        elif days_left <= first_days and not member_reminded.get("first") and not member_reminded.get("second"):
            key = "first"
        if key and _send_reminder(org, member, days_left):
            member_reminded[key] = now.isoformat()
            reminded[uid] = member_reminded
            sent += 1

    if sent:
        update(org, renewal_reminded=reminded)
    return sent


def _send_first_card(org: Organization, member: AIDLUser) -> None:
    """Slack: the first policy card to agree to again; each answer brings the next. The other platforms show the
    cards on their own pages."""
    from . import employee_flow

    if not org.slack_bot_token or not _slack_id(member):
        return
    try:
        employee_flow.send_policy(org, member)
    except Exception:  # noqa: BLE001 — one person's Slack call must not stop the rest
        logger.exception("renewal: sending the first card to %s", member.pk)


def process_renewals(org: Organization) -> dict:
    """Daily job: start renewals for members in the window, send reminders,
    expire overdue ones. Returns counts for logging."""
    reminded = send_renewal_reminders(org)
    started = 0
    for member in members_needing_renewal(org):
        if not member.aup_signed:
            continue
        if start_renewal(member, org):
            started += 1
            _send_first_card(org, member)
    expired = expire_unrenewed(org)
    return {"started": started, "reminded": reminded, "expired": expired}


def process_all_orgs() -> int:
    """Run renewals for every paid org. Called from a management command or scheduled job."""
    total = 0
    for org in Organization.objects.filter(is_active=True, plan__in=("basic", "enterprise")):
        try:
            result = process_renewals(org)
            total += result["started"] + result["reminded"] + result["expired"]
        except Exception:
            logger.exception("renewal processing failed for org %s", org.pk)
    return total
