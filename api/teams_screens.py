"""What AIDL's Teams pages show, gathered in one place: the steps across the top, the checklist, where everyone on the
team is, and the route a learner sees. Read-only. Who may see whom comes from programme.team(org, viewer)."""

from __future__ import annotations

from collections import defaultdict

from django.urls import reverse
from django.utils import timezone

from . import admin_setup, aup_store, card_approval, editions, licensing, policy_cards as pc, programme
from .models import Acknowledgement, AIDLUser, Organization

# (key, label, url name, what an admin needs for it; "" = every admin)
TABS = (("welcome", "Welcome", "teams-app-admin", ""),
        ("traffic", "Traffic Light", "teams-app-traffic", "can_approve_cards"),
        ("highway", "Highway Code", "teams-app-highway", "can_approve_cards"),
        ("policy", "AI policy", "teams-app-policy", "can_policy"),
        ("team", "Team", "teams-app-team", ""),
        ("start", "Start", "teams-app-start", "can_send"),
        ("cards", "Cards", "teams-app-cards", "can_approve_cards"),
        ("progress", "Progress", "teams-app-progress", ""))

STAGES = (("new", "Not started"), ("avatar", "Creating their licence"), ("rules", "Traffic Light and Highway Code"),
          ("policy", "Policy cards"), ("hold", "Licence on hold"), ("valid", "Valid licence"),
          ("expired", "Licence expired"))
PAGE = 25


def count(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def tabs(user: AIDLUser, org: Organization | None, can: dict | None, on: str = "") -> list[dict]:
    """The steps this person may open: all of them for an admin with every permission, their own team and its progress
    for a department lead, none for anyone else."""
    if org is None:
        return []
    if user.role == AIDLUser.Role.ADMIN:
        can = can or {}
        keys = [t for t in TABS if not t[3] or can.get(t[3])
                or (t[0] == "cards" and card_approval.assigned_keys(org, user))]
    elif programme.leads(user):
        keys = [("me", "My licence", "teams-app-me", ""), *(t for t in TABS if t[0] in ("team", "progress"))]
    else:
        return []
    return [{"key": k, "label": label, "url": reverse(name), "on": k == on} for k, label, name, _need in keys]


def plan_pill(org: Organization) -> str:
    from . import trial
    from .plans import PLANS, plan_key

    s = trial.summary(org)
    if s is None:
        return f"{PLANS[plan_key(org)]['label']} plan"
    if s["expired"]:
        return "Trial ended"
    return f"Trial, {count(s['days_left'] if s['started'] else s['days'], 'day')}" + (" left" if s["started"] else "")


# ---------- where everyone is ----------

def _initials(name: str) -> str:
    return "".join(w[0] for w in name.split()[:2]).upper() or "?"


def _date(when) -> str:
    return f"{when.day} {when:%b %Y}" if when else ""


def people(org: Organization, viewer: AIDLUser | None) -> list[dict]:
    """[{id, member, name, initials, stage, text}] for everyone the viewer may see, by name. One query for all the
    acknowledgements, so it works the same for 6 people or 600."""
    members = sorted(programme.team(org, viewer), key=lambda m: (m.full_name or m.email).casefold())
    acks: dict[str, set] = defaultdict(set)
    for uid, item, version in Acknowledgement.objects.filter(
            organization_id=str(org.pk), user_id__in=[str(m.pk) for m in members]).values_list("user_id", "item", "version"):
        acks[uid].add((item, version))
    required = aup_store.required_points(org)
    lights = licensing.item_version(org, "traffic_light")
    out = []
    for m in members:
        name = m.full_name or m.email
        stage, text = _where(org, m, acks[str(m.pk)], required, lights)
        out.append({"id": str(m.pk), "member": m, "name": name, "initials": _initials(name), "stage": stage,
                    "text": text, "avatar": m.avatar_data})
    return out


def _where(org, m: AIDLUser, done: set, required: dict[int, str], lights: str) -> tuple[str, str]:
    """The same order as employee_flow.stage(), from acknowledgements already read."""
    left = sum((aup_store.point_item(n), v) not in done for n, v in required.items())
    read_lights, read_code = ("traffic_light", lights) in done, ("highway_code", licensing.ACK_VERSION) in done
    if m.licence_issued:
        until = _date(m.licence_expires_at)
        if m.licence_expires_at is not None and m.licence_expires_at < timezone.now():
            return "expired", f"Licence expired on {until}"
        if (left or not read_lights) and licensing.is_held(m, org):
            return "hold", f"Licence on hold, {licensing.hold_reason(m, org)}"
        return "valid", f"Licensed, {m.licence_number}" + (f", valid until {until}" if until else "")
    card = ", provisional licence" if m.avatar_data else ""
    seen = {item for item, _v in done}
    if not any(i in licensing.ONBOARDING_REQUIREMENTS or aup_store.is_point_item(i) for i in seen):
        if licensing.WELCOME not in seen and not m.slack_onboarded_at:
            return "new", "Not started"
        if licensing.WELCOME in seen and licensing.AVATAR_LATER not in seen and not m.avatar_data:
            return "avatar", "Choosing an avatar"
    if not read_lights:
        return "rules", f"On the Traffic Light Check{card}"
    if not read_code:
        return "rules", f"On the Highway Code{card}"
    if left:
        return "policy", f"{count(left, 'policy card')} to go{card}"
    return "policy", "Finished every card, waiting for a licence place"


def stage_counts(rows: list[dict]) -> list[dict]:
    """The tiles on Progress. "On hold" and "expired" only show while somebody is there."""
    total = len(rows) or 1
    out = []
    for key, label in STAGES:
        n = sum(r["stage"] == key for r in rows)
        if n or key not in ("hold", "expired"):
            out.append({"key": key, "label": label, "n": n, "pct": round(100 * n / total)})
    return out


def page_of(rows: list, number: str) -> dict:
    """{rows, from, to, total, prev, next}: a page of a long list."""
    pages = max(1, -(-len(rows) // PAGE))
    at = min(max(int(number) if str(number).isdigit() else 1, 1), pages)
    first = (at - 1) * PAGE
    shown = rows[first:first + PAGE]
    return {"rows": shown, "from": first + 1 if shown else 0, "to": first + len(shown), "total": len(rows),
            "prev": at - 1, "next": at + 1 if at < pages else 0, "pages": pages}


# ---------- the checklist ----------

def policy_state(org: Organization) -> dict:
    """{approved, total, edited, ready: topics that can be approved as they are}."""
    a = aup_store.answers(org)
    states = {n: pc.state(org, n, a) for n in pc.available(org)}
    return {"approved": sum(s != "new" for s in states.values()), "total": len(states),
            "edited": sum(s == "edited" for s in states.values()), "states": states,
            "ready": [n for n, s in states.items() if s == "new" and not pc.problems(n, a, org)]}


def checklist(org: Organization, can: dict) -> dict:
    """The five steps with their state, and the one to do next."""
    onboarding = {r["item"]: r["status"] == card_approval.APPROVED for r in card_approval.onboarding(org)}
    policy = policy_state(org)
    team = licensing.learners(org).count()
    running = admin_setup.started(org)
    needs = admin_setup.needs(org)
    trial = " on the Trial" if (org.plan or "trial") == "trial" else ""
    rows = [
        ("traffic", "Traffic Light Check", "Card approved" if onboarding["traffic_light"] else "Read the card and approve it",
         onboarding["traffic_light"], ""),
        ("highway", "The Highway Code", "Card approved" if onboarding["highway_code"] else "Read the card and approve it",
         onboarding["highway_code"], ""),
        ("policy", "Your AI policy", f"{policy['approved']} of {policy['total']} cards approved{trial}",
         policy["approved"] > 0 and not needs, count(policy["total"] - policy["approved"], "to go", "to go")
         if 0 < policy["approved"] < policy["total"] else ""),
        ("team", "Your team", f"{count(team, 'person', 'people')} added" if team else "Nobody added yet", team > 0, ""),
        ("start", "Start the programme", "Running" if running else "Everyone gets their Welcome card", running, ""),
    ]
    open_ = {k for k, _l, _n, need in TABS if not need or can.get(need)}
    first = next((key for key, _t, _s, ok, _x in rows if not ok), "")
    urls = {k: reverse(name) for k, _l, name, _n in TABS}
    return {"steps": [{"key": key, "no": i, "title": title, "sub": sub, "done": ok, "next": key == first,
                       "status": extra or ("Done" if ok else "Next" if key == first else "To do"),
                       "url": urls[key] if key in open_ else ""}
                      for i, (key, title, sub, ok, extra) in enumerate(rows, 1)],
            "needs": needs, "running": running, "team": team, "policy": policy, "onboarding": onboarding,
            "ready": admin_setup.can_start(org) and team > 0 and policy["approved"] > 0}


# ---------- a learner's route ----------

def route(member: AIDLUser, org: Organization, stage: str) -> list[dict]:
    """Welcome → My licence → Road rules → Policy → Valid, with where they are."""
    done = licensing.acknowledged_items(member, org)
    rules = sum(i in done for i in licensing.ONBOARDING_REQUIREMENTS)
    total = len(aup_store.required_points(org))
    agreed = total - len(aup_store.pending_points(member, org))
    status = licensing.licence_status(member, org)
    begun = stage != "welcome"
    steps = [("Welcome", "Done" if begun else "To do", begun),
             ("My licence", "To do" if not member.avatar_data else "Done" if member.licence_issued else "Provisional",
              bool(member.avatar_data)),
             ("Road rules", "Done" if rules == 2 else f"{rules} of 2", rules == 2),
             ("Policy", "Done" if agreed == total and rules == 2 else f"{agreed} of {total}", agreed == total and rules == 2),
             ("Valid", {"ACTIVE": "Done", "ON_HOLD": "On hold", "EXPIRED": "Expired"}.get(status, "To do"),
              status == "ACTIVE")]
    at = {"welcome": 0, "avatar": 1, "traffic_light": 2, "highway_code": 2, "policy": 3, "licence": 4}[stage]
    if stage == "licence" and not member.avatar_data:
        at = 1
    return [{"title": t, "sub": s, "done": d, "at": i == at and not d} for i, (t, s, d) in enumerate(steps)]


def noun(org: Organization) -> str:
    return editions.noun(org)
