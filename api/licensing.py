"""Licence rules — platform-neutral (Slack today, Teams later).

A user earns the AI Driving Licence by accepting the Highway Code, the
Traffic Light Check and every policy card the admin has sent so far
(aup_store.py / policy_cards.py). Nobody issues licences by hand; admins only see the result.
The organization's seat limit still applies, and so does its plan: a licence is valid for as long as the plan
entitles it to (trial.py) — until the Trial ends, or a year on a paid plan.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.db import IntegrityError
from django.utils import timezone

from .models import Acknowledgement, AIDLUser, Organization

# Things a user must acknowledge for the licence, and their content
# version (bump when the text changes so people re-acknowledge).
ONBOARDING_REQUIREMENTS = ("highway_code", "traffic_light")
ACK_VERSION = "v1"
ACK_LABELS = {"highway_code": "📖 Highway Code", "traffic_light": "🚦 Traffic Light Check",
              "aup": "📄 Policy cards"}
# Items a user can accept: the two above (version ACK_VERSION) and the policy
# cards "aup_1" … "aup_14" (each versioned by its card, aup_store.py).
ACK_ITEMS = ONBOARDING_REQUIREMENTS + ("aup",)


def acknowledged_items(member: AIDLUser) -> set[str]:
    return set(
        Acknowledgement.objects.filter(user_id=str(member.pk), version=ACK_VERSION).values_list("item", flat=True)
    )


def acknowledged_at(member: AIDLUser, item: str, version: str = ACK_VERSION):
    row = Acknowledgement.objects.filter(user_id=str(member.pk), item=item, version=version).first()
    return row.created_at if row else None


def acknowledge(member: AIDLUser, item: str, version: str = ACK_VERSION) -> bool:
    """Record that the user accepted `item` (at `version`). Returns False if
    they already had."""
    from .aup_store import is_point_item

    if item not in ACK_ITEMS and not is_point_item(item):
        raise ValueError(f"unknown item {item!r}")
    try:
        Acknowledgement.objects.create(
            organization_id=member.organization_id, user_id=str(member.pk), item=item, version=version
        )
    except IntegrityError:
        return False
    from .nuggets import on_acknowledged

    on_acknowledged(member, item, version)  # the card's short follow-up tips (never raises)
    if is_point_item(item):
        from .aup_store import all_points_accepted
        from .org_service import get_organization_for_user

        if not all_points_accepted(member, get_organization_for_user(member)):
            return True
        item = "aup"
    if item == "aup":
        from django.utils import timezone as tz

        member.aup_signed = True
        member.aup_signed_at = tz.now()
        member.save(update_fields=["aup_signed", "aup_signed_at", "updated_at"])
        if member.licence_issued:
            from .licence_renewal import renew_licence
            from .org_service import get_organization_for_user

            org = get_organization_for_user(member)
            if org is not None:
                renew_licence(member, org)
    return True


def missing_for_learner(member: AIDLUser) -> list[str]:
    """What's still needed for the licence: Highway Code, Traffic Light
    Check and "aup" (every policy card sent so far)."""
    from .aup_store import all_points_accepted
    from .org_service import get_organization_for_user

    done = acknowledged_items(member)
    missing = [item for item in ONBOARDING_REQUIREMENTS if item not in done]
    if not all_points_accepted(member, get_organization_for_user(member)):
        missing.append("aup")
    return missing


def learners(org: Organization):
    """The team: everyone in the organization except admins (IT / HR people
    who run AIDL rather than take part in it)."""
    return (AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, slack_left_at__isnull=True)
            .exclude(role=AIDLUser.Role.ADMIN))


def removed_learners(org: Organization):
    """Learners taken out of the AIDL channel (licence suspended)."""
    return (AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, slack_left_at__isnull=False)
            .exclude(role=AIDLUser.Role.ADMIN))


def seats_left(org: Organization) -> int:
    """Licences the plan still allows. Licences of removed members still
    count, so removing and re-adding people can't exceed the plan."""
    from .plans import user_limit

    issued = (AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, licence_issued=True)
              .exclude(role=AIDLUser.Role.ADMIN).count())
    return max(user_limit(org) - issued, 0)


def new_licence_number() -> str:
    for _ in range(5):
        number = f"AIDL-{secrets.randbelow(10**4):04d}-{secrets.randbelow(10**4):04d}"
        if not AIDLUser.objects.filter(licence_number=number).exists():
            return number
    return f"AIDL-{secrets.randbelow(10**4):04d}-{secrets.randbelow(10**4):04d}"


def licence_status(member: AIDLUser) -> str:
    """NOT_ISSUED, ACTIVE, EXPIRED or SUSPENDED (left the channel). For checking
    a licence; it isn't printed on the licence image."""
    if not member.licence_issued:
        return "NOT_ISSUED"
    if member.slack_left_at:
        return "SUSPENDED"
    expires = member.licence_expires_at
    return "EXPIRED" if expires is not None and expires < timezone.now() else "ACTIVE"


def issue_licence_if_ready(member: AIDLUser, org: Organization) -> str:
    """'issued', 'already', 'left', 'not_ready', 'trial_ended' or 'no_seats'."""
    from . import trial

    if member.licence_issued:
        return "already"
    if member.slack_left_at:
        return "left"
    if missing_for_learner(member):
        return "not_ready"
    now = timezone.now()
    valid_until = trial.licence_valid_until(org, now)
    if valid_until is None:  # the organization's Trial is over: upgrade first
        return "trial_ended"
    if seats_left(org) <= 0:
        return "no_seats"
    member.licence_issued = True
    member.licence_number = member.licence_number or new_licence_number()
    member.licence_issued_at = now
    member.licence_expires_at = valid_until
    member.save(update_fields=["licence_issued", "licence_number", "licence_issued_at", "licence_expires_at", "updated_at"])
    return "issued"


def issue_individual_licence(member: AIDLUser) -> None:
    """Website individuals: an AI Driving Licence on sign-up. They belong to no organization and so to no plan:
    valid PAID_LICENCE_DAYS (a year).
    (Organization members earn theirs in Slack — issue_licence_if_ready.)"""
    from . import trial

    if member.licence_issued:
        return
    now = timezone.now()
    member.licence_issued = True
    member.licence_number = member.licence_number or new_licence_number()
    member.licence_issued_at = now
    member.licence_expires_at = now + timedelta(days=trial.licence_days())
    member.save(update_fields=["licence_issued", "licence_number", "licence_issued_at",
                               "licence_expires_at", "updated_at"])


# ---------- admin progress view ----------

STATUS_LABELS = {
    "licensed": "🪪 Licensed",
    "legacy": "🪪 Licensed (before acknowledgement rule)",
    "waiting_seat": "⏳ Waiting for a seat",
    "in_progress": "🟡 In progress",
    "not_started": "⬜ Not started",
}


def member_status(member: AIDLUser, done: set[str], policy_needed: bool = True) -> str:
    complete = (all(item in done for item in ONBOARDING_REQUIREMENTS)  # no cards sent = no policy to agree
                and ("aup" in done or not policy_needed))
    if member.licence_issued:
        # Licences from the old Add User flow were issued without acknowledgements.
        return "licensed" if complete else "legacy"
    if complete:
        return "waiting_seat"
    return "in_progress" if done else "not_started"


def team_progress(org: Organization) -> dict:
    """Each team member's journey: joined → Highway Code → Traffic Light →
    licence. Admins are not part of the team."""
    members = list(learners(org).order_by("full_name"))
    from .aup_store import POINTS, is_point_item, required_points, version

    aup_version = version(org)
    req = required_points(org)  # {card: version} sent so far
    acks: dict[str, dict[str, object]] = {}
    points: dict[str, int] = {}
    for row in (Acknowledgement.objects.filter(organization_id=str(org.pk),
                                               version__in=[ACK_VERSION, *set(req.values())]).order_by("created_at")):
        if is_point_item(row.item):
            if req.get(int(row.item[4:])) == row.version:
                points[row.user_id] = points.get(row.user_id, 0) + 1
                if points[row.user_id] == len(req):  # every card agreed → policy done, at this time
                    acks.setdefault(row.user_id, {})["aup"] = row.created_at
            continue
        if row.item == "aup":
            continue  # acceptance of the old single-card AUP
        acks.setdefault(row.user_id, {})[row.item] = row.created_at
    rows = []
    for m in members:
        done = acks.get(str(m.pk), {})
        rows.append({
            "member": m,
            "name": m.full_name or m.email,
            "email": m.email,
            "role": m.role,
            "highway_code_at": done.get("highway_code"),
            "traffic_light_at": done.get("traffic_light"),
            "aup_at": done.get("aup"),
            "aup_points": points.get(str(m.pk), 0),
            "status": member_status(m, set(done), policy_needed=bool(req)),
        })
    count = lambda pred: sum(1 for r in rows if pred(r))  # noqa: E731
    return {
        "rows": rows,
        "members": len(rows),
        # Policy cards go out one topic at a time, so "agreed" is counted against the cards sent so far:
        # every person x every card sent is one agreement they could give.
        "policy_sent": len(req),
        "policy_total": POINTS,
        "policy_agreed": sum(points.get(str(m.pk), 0) for m in members),
        "policy_possible": len(members) * len(req),
        "highway_code": count(lambda r: r["highway_code_at"]),
        "traffic_light": count(lambda r: r["traffic_light_at"]),
        "aup": count(lambda r: r["aup_at"]),
        "aup_version": aup_version,
        "licensed": count(lambda r: r["status"] in ("licensed", "legacy")),
        "legacy": count(lambda r: r["status"] == "legacy"),
        "waiting_seat": count(lambda r: r["status"] == "waiting_seat"),
        "not_started": count(lambda r: r["status"] == "not_started"),
        "removed": [{"name": m.full_name or m.email, "email": m.email, "licensed": m.licence_issued,
                     "left_at": m.slack_left_at} for m in removed_learners(org).order_by("full_name")],
    }
