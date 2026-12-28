"""The admin's step-by-step setup (Slack Admin Center):

  1. Your AI policy — policy cards, one topic at a time (policy_cards.py);
     approving a card is its approval, and it goes out today or on a day
  2. Add admins (optional)
  3. Add your team
  4. Card approval — the Traffic Light Check, the Highway Code, the
     awareness cards from the AI policy and the plan's awareness cards
     (card_approval.py); nothing is sent without approval
  5. Start the programme — every employee gets the Welcome card, the policy
     cards, the Traffic Light Check and the Highway Code, and their licence
     (employee_flow.py); people who join later start automatically
  6. Licences & awareness cards

Progress lives in Organization.setup_state (JSON).
"""

from __future__ import annotations

import json

from django.utils import timezone

from . import slack_client
from .models import Acknowledgement, AIDLUser, Organization

ITEMS = ("aup", "traffic_light", "highway_code")
ITEM_TAB = {"aup": "aup", "traffic_light": "traffic-light", "highway_code": "highway-code"}
ITEM_LABEL = {"aup": "📄 AI Acceptable Use Policy", "traffic_light": "🚦 Traffic Light Check",
              "highway_code": "📖 Highway Code"}


def state(org: Organization) -> dict:
    try:
        return json.loads(org.setup_state or "{}")
    except ValueError:
        return {}


def update(org: Organization, **values) -> dict:
    data = {**state(org), **values}
    org.setup_state = json.dumps(data)
    org.save(update_fields=["setup_state", "updated_at"])
    return data


def is_sent(org: Organization, item: str) -> bool:
    return bool(state(org).get(f"{item}_sent"))


def has_acknowledged(member: AIDLUser, item: str) -> bool:
    """Accepted the card. For the AUP: all 14 points of the current version."""
    if item == "aup":
        from .aup_store import all_points_accepted
        from .org_service import get_organization_for_user

        return all_points_accepted(member, get_organization_for_user(member))
    return Acknowledgement.objects.filter(user_id=str(member.pk), item=item).exists()


def visible_to(member: AIDLUser, org: Organization, item: str) -> bool:
    """Employees see a learning card once the admin has sent it (or if they
    already accepted it before)."""
    return is_sent(org, item) or has_acknowledged(member, item)


def first_tab(member: AIDLUser, org: Organization) -> str:
    """The dashboard tab a new joiner's message opens on."""
    for item in ITEMS:
        if visible_to(member, org, item):
            return ITEM_TAB[item]
    return "home"


def _slack_learners(org: Organization):
    """The people in the programme (Slack: this workspace's; Teams: the team's)."""
    from .licensing import learners
    from .teams_channel import is_teams

    if is_teams(org):
        return learners(org)
    return learners(org).filter(microsoft_id__startswith=f"slack:{org.slack_team_id}:")


def started(org: Organization) -> bool:
    return bool(state(org).get("flow_started"))


def send_item(org: Organization, item: str) -> tuple[int, int]:
    """Step 5 "Start the programme": everyone gets the Welcome card.
    Returns (sent, total). (Policy cards go out on their own when approved.)"""
    from . import employee_flow

    now = timezone.now().isoformat()
    # The older dashboard tabs show these cards once "sent".
    update(org, flow_started=now, aup_sent=now, traffic_light_sent=now, highway_code_sent=now)
    from . import trial

    if trial.is_trial(org):
        trial.start(org)  # the 7-day Trial starts the day the programme does
    from .teams_channel import is_teams, start_programme

    if is_teams(org):
        return start_programme(org)
    return employee_flow.start_everyone(org)


def remind_item(org: Organization, item: str = "flow") -> tuple[int, int]:
    """Post each unfinished employee's current card again."""
    from . import employee_flow
    from .teams_channel import is_teams, remind_everyone

    if is_teams(org):
        return remind_everyone(org)
    return employee_flow.remind_everyone(org)


def aup_change(org: Organization, st: dict | None = None) -> dict:
    """Policy cards are sent one by one as they're approved, so there is
    never an unsent "new AUP version" any more."""
    return {"changed": False}


def accepted_count(org: Organization, item: str) -> int:
    from .licensing import item_version

    ids = [str(pk) for pk in _slack_learners(org).values_list("pk", flat=True)]
    if item == "aup":  # everyone who agreed to every policy card sent so far
        from .aup_store import point_item, required_points

        req = {point_item(n): v for n, v in required_points(org).items()}
        if not req:
            return 0
        per_user: dict[str, int] = {}
        for uid, it, ver in Acknowledgement.objects.filter(user_id__in=ids, item__in=list(req)).values_list(
                "user_id", "item", "version"):
            if req.get(it) == ver:
                per_user[uid] = per_user.get(uid, 0) + 1
        return sum(1 for n in per_user.values() if n >= len(req))
    return Acknowledgement.objects.filter(user_id__in=ids, item=item, version=item_version(org, item)).count()


def _upload_summary(org: Organization) -> dict:
    """Uploaded AUP (Advanced, aup_upload.py): allowed? and the newest
    upload that isn't in use yet."""
    from .aup_upload import can_upload, latest

    allowed = can_upload(org)
    up = latest(org) if allowed else None
    shown = up is not None and up.status != "published"
    return {"aup_upload_allowed": allowed,
            "aup_upload": {"status": up.status, "file_name": up.file_name, "error": up.error} if shown else {}}


def needs(org: Organization) -> list[dict]:
    """What a paid programme still needs from the admin before it can start (policy_cards.needs)."""
    from . import policy_cards

    check = getattr(policy_cards, "needs", None)
    return list(check(org)) if check else []


def can_start(org: Organization) -> bool:
    from .card_approval import onboarding_ready

    return onboarding_ready(org) and not needs(org)


def summary(org: Organization) -> dict:
    """Everything the setup steps show."""
    from .aup_store import company, is_complete
    from .policy_cards import summary as policy_summary

    st = state(org)
    members = _slack_learners(org).count()
    admins = AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True).count()
    sends = {item: {"sent": bool(st.get(f"{item}_sent")), "accepted": accepted_count(org, item), "changed": False}
             for item in ITEMS}
    sends["aup"].update(aup_change(org, st))
    aup_done = is_complete(org)
    admins_done = bool(st.get("admins_step")) or admins > 1
    team_done = members > 0
    cards_done = started(org) or all(s["sent"] for s in sends.values())
    licensed = _slack_learners(org).filter(licence_issued=True).count()
    from . import card_approval

    approvals = card_approval.counts(org)
    onboarding = card_approval.onboarding(org)
    approved_ready = all(r["status"] == card_approval.APPROVED for r in onboarding)
    return {
        "aup_done": aup_done,
        "policy": policy_summary(org),
        "paw": {"approved": sum(c["status"] == card_approval.APPROVED for c in card_approval.policy_awareness(org)),
                "total": len(card_approval.policy_awareness(org))},
        "company_set": bool(company(org)),
        **_upload_summary(org),
        "admins_done": admins_done,
        "team_done": team_done,
        "cards_done": cards_done,
        "approved_ready": approved_ready,
        "onboarding": onboarding,
        "approvals": approvals,
        "needs": needs(org),
        "members": members,
        "licensed": licensed,
        "sends": sends,
        "done_count": sum([aup_done, admins_done, team_done, approved_ready, cards_done]),
    }


def reset(org: Organization, *, answers: bool = True, fresh: bool = False) -> dict:
    """Start the setup again (demos): forget the sends, the AUP and everyone's
    AUP acceptance. With fresh=True every team member starts from zero too:
    all acceptances (Highway Code, Traffic Light, AUP points) and licences
    are removed, and scheduled awareness cards are cancelled, along with where
    people work (department, job, shift), quick checks, problem reports and the
    programme's settings. The edition stays: like the plan, it's the customer's."""
    from .models import PackageDelivery, ProblemReport

    acks = Acknowledgement.objects.filter(organization_id=str(org.pk))
    if not fresh:
        acks = acks.filter(item__startswith="aup")
    removed = acks.delete()[0]
    AIDLUser.objects.filter(organization_id=str(org.pk)).update(aup_signed=False, aup_signed_at=None)
    result = {"acceptances_removed": removed, "answers_cleared": answers}
    if fresh:
        from .package_delivery import pause_package
        from . import trial

        trial.restart(org)  # a fresh start includes a fresh Trial

        licensed = AIDLUser.objects.filter(organization_id=str(org.pk), licence_issued=True).exclude(
            role=AIDLUser.Role.ADMIN)
        for member in licensed:
            pause_package(org, member)
        PackageDelivery.objects.filter(organization_id=str(org.pk)).delete()
        result["reports_removed"] = ProblemReport.objects.filter(organization_id=str(org.pk)).delete()[0]
        AIDLUser.objects.filter(organization_id=str(org.pk)).update(
            job="", department="", shift="", leads_department=False, quick_checks="")
        org.programme = ""
        result["licences_removed"] = licensed.update(licence_issued=False, licence_number="", licence_issued_at=None,
                                                     licence_expires_at=None)
    # Not setup progress: whether the Slack app's Home tab is in use here, and the app's id (admin_home.py).
    keep = {k: v for k, v in state(org).items() if k in ("app_home_at", "slack_app_id", "home_users")}
    org.setup_state = json.dumps(keep) if keep else ""
    fields = ["setup_state", "updated_at"] + (["programme"] if fresh else [])
    if answers:
        org.policy_answers = ""
        org.aup_data = ""
        fields += ["policy_answers", "aup_data"]
    org.save(update_fields=fields)
    return result
