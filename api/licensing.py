"""Licence rules — platform-neutral (Slack today, Teams later).

A user earns the AI Driving Licence by accepting the Highway Code, the
Traffic Light Check and every policy card the admin has sent so far
(aup_store.py / policy_cards.py). Nobody issues licences by hand; admins only see the result.
The organization's seat limit still applies, and so does its plan: a licence is valid for as long as the plan
entitles it to (trial.py) — until the Trial ends, or ORG_LICENCE_DAYS on a paid plan.

On hold: a valid licence whose owner has new rules to read (a new or changed policy card, or a new version of the
Traffic Light Check). It lifts by itself when they agree. Only rules approved from LICENCE_HOLD_FROM on count.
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
# Steps that aren't cards, kept with the acknowledgements (employee_flow.begin): pressed the Welcome card's button,
# and chose to create the avatar later.
WELCOME, AVATAR_LATER = "welcome", "avatar_later"


def _org_of(member: AIDLUser, org: Organization | None) -> Organization | None:
    from .org_service import get_organization_for_user

    return org if org is not None else get_organization_for_user(member)


def item_version(org: Organization | None, item: str) -> str:
    """The version of an onboarding card people read now. The Traffic Light Check gets a new one when the
    organization changes its own data types (traffic_lights.py)."""
    from . import traffic_lights

    return traffic_lights.version(org) if item == "traffic_light" else ACK_VERSION


def acknowledged_items(member: AIDLUser, org: Organization | None = None) -> set[str]:
    """What this person accepted, at the version people read now."""
    rows = list(Acknowledgement.objects.filter(user_id=str(member.pk)).exclude(item__in=(WELCOME, AVATAR_LATER))
                .values_list("item", "version"))
    if any(item == "traffic_light" for item, _ in rows):
        org = _org_of(member, org)
    return {item for item, version in rows if version == item_version(org, item)}


def acknowledged_at(member: AIDLUser, item: str, version: str = ""):
    version = version or item_version(_org_of(member, None), item)
    row = Acknowledgement.objects.filter(user_id=str(member.pk), item=item, version=version).first()
    return row.created_at if row else None


def acknowledge(member: AIDLUser, item: str, version: str = "") -> bool:
    """Record that the user accepted `item` (at `version`; "" = the one people read now). Returns False if
    they already had."""
    from .aup_store import is_point_item

    if item not in ACK_ITEMS and not is_point_item(item):
        raise ValueError(f"unknown item {item!r}")
    version = version or (item_version(_org_of(member, None), item) if item == "traffic_light" else ACK_VERSION)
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
        from .licence_renewal import is_renewing, renew_licence

        org = _org_of(member, None)
        renewing = is_renewing(member, org)  # agreeing to a new card only lifts the hold: the dates stay
        member.aup_signed = True
        member.aup_signed_at = timezone.now()
        member.save(update_fields=["aup_signed", "aup_signed_at", "updated_at"])
        if renewing:
            renew_licence(member, org)
    return True


def missing_for_learner(member: AIDLUser) -> list[str]:
    """What's still needed for the licence: Highway Code, Traffic Light
    Check and "aup" (every policy card sent so far)."""
    from .aup_store import all_points_accepted

    org = _org_of(member, None)
    done = acknowledged_items(member, org)
    missing = [item for item in ONBOARDING_REQUIREMENTS if item not in done]
    if not all_points_accepted(member, org):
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


def _hold_from() -> str:
    """Only rules approved on or after this day (YYYY-MM-DD) put a licence on hold."""
    from django.conf import settings

    return str(getattr(settings, "LICENCE_HOLD_FROM", "") or "2026-12-29")[:10]


def card_holds(card: dict) -> bool:
    """Whether this policy card (aup_store) can put a licence on hold: approved since LICENCE_HOLD_FROM."""
    approved = card.get("approved_at") or card.get("sent_at") or card.get("send_on") or ""
    return bool(approved) and approved[:10] >= _hold_from()


def is_held(member: AIDLUser, org: Organization | None = None) -> bool:
    """A valid licence whose owner still has new rules to read. Not during a renewal, which has its own date."""
    from . import aup_store, traffic_lights
    from .licence_renewal import is_renewing

    if not member.licence_issued or member.slack_left_at or member.role == AIDLUser.Role.ADMIN:
        return False
    if member.licence_expires_at is not None and member.licence_expires_at < timezone.now():
        return False
    org = _org_of(member, org)
    if org is None:
        return False
    lights = traffic_lights.version(org) != ACK_VERSION and traffic_lights.approved_at(org)[:10] >= _hold_from()
    cards = {n for n, c in aup_store.due_cards(org).items() if card_holds(c)}
    if not (lights or cards) or is_renewing(member, org) or aup_store.on_google_or_moodle(org):
        return False
    return bool(lights and "traffic_light" not in acknowledged_items(member, org)
                or cards.intersection(aup_store.pending_points(member, org) if cards else ()))


def hold_reason(member: AIDLUser, org: Organization | None = None) -> str:
    """What lifts the hold: "2 new policy cards to agree to" (fits after "Licence on hold, "). "" when not on hold."""
    from . import aup_store

    org = _org_of(member, org)
    if not is_held(member, org):
        return ""
    left = len(aup_store.pending_points(member, org))
    return f"{left} new policy card{'' if left == 1 else 's'} to agree to" if left else "new Traffic Light Check to read"


def licence_status(member: AIDLUser, org: Organization | None = None) -> str:
    """NOT_ISSUED, ACTIVE, ON_HOLD (new rules to read), EXPIRED or SUSPENDED (left the channel). For checking
    a licence; it isn't printed on the licence image."""
    if not member.licence_issued:
        return "NOT_ISSUED"
    if member.slack_left_at:
        return "SUSPENDED"
    expires = member.licence_expires_at
    if expires is not None and expires < timezone.now():
        return "EXPIRED"
    return "ON_HOLD" if is_held(member, org) else "ACTIVE"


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
    "on_hold": "⏸ On hold, new rules to read",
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
    from .aup_store import is_point_item, point_count, required_points, version

    aup_version = version(org)
    lights = item_version(org, "traffic_light")
    req = required_points(org)  # {card: version} sent so far
    acks: dict[str, dict[str, object]] = {}
    points: dict[str, int] = {}
    for row in (Acknowledgement.objects.filter(organization_id=str(org.pk),
                                               version__in=[ACK_VERSION, lights, *set(req.values())]).order_by("created_at")):
        if is_point_item(row.item):
            if req.get(int(row.item[4:])) == row.version:
                points[row.user_id] = points.get(row.user_id, 0) + 1
                if points[row.user_id] == len(req):  # every card agreed → policy done, at this time
                    acks.setdefault(row.user_id, {})["aup"] = row.created_at
            continue
        if row.item == "aup":
            continue  # acceptance of the old single-card AUP
        if row.version != item_version(org, row.item):
            continue  # an older version of the Traffic Light Check
        acks.setdefault(row.user_id, {})[row.item] = row.created_at
    rows = []
    for m in members:
        done = acks.get(str(m.pk), {})
        status = member_status(m, set(done), policy_needed=bool(req))
        if status == "legacy" and is_held(m, org):
            status = "on_hold"
        rows.append({
            "member": m,
            "name": m.full_name or m.email,
            "email": m.email,
            "role": m.role,
            "highway_code_at": done.get("highway_code"),
            "traffic_light_at": done.get("traffic_light"),
            "aup_at": done.get("aup"),
            "aup_points": points.get(str(m.pk), 0),
            "status": status,
        })
    count = lambda pred: sum(1 for r in rows if pred(r))  # noqa: E731
    return {
        "rows": rows,
        "members": len(rows),
        # Policy cards go out one topic at a time, so "agreed" is counted against the cards sent so far:
        # every person x every card sent is one agreement they could give.
        "policy_sent": len(req),
        "policy_total": point_count(org),
        "policy_agreed": sum(points.get(str(m.pk), 0) for m in members),
        "policy_possible": len(members) * len(req),
        "highway_code": count(lambda r: r["highway_code_at"]),
        "traffic_light": count(lambda r: r["traffic_light_at"]),
        "aup": count(lambda r: r["aup_at"]),
        "aup_version": aup_version,
        "licensed": count(lambda r: r["status"] in ("licensed", "legacy", "on_hold")),  # issued; on hold is a part of it
        "legacy": count(lambda r: r["status"] == "legacy"),
        "on_hold": count(lambda r: r["status"] == "on_hold"),
        "waiting_seat": count(lambda r: r["status"] == "waiting_seat"),
        "not_started": count(lambda r: r["status"] == "not_started"),
        "removed": [{"name": m.full_name or m.email, "email": m.email, "licensed": m.licence_issued,
                     "left_at": m.slack_left_at} for m in removed_learners(org).order_by("full_name")],
    }
