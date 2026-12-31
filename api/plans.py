"""AIDL plans — platform-neutral.

Cards come from the manager's AI_Usage_Awareness_Packages.xlsx, exported to
api/data/awareness_packages.json (`python manage.py import_awareness_packages`):
the Default package (12), the Basic package (24) and the full library
(655 cards in 15 topics / categories).

    Trial       7 days (trial.py): the first Default      2 a week (Mon, Thu), only
                cards, 1 at the licence + 2 a week        while the Trial lasts
    Basic       2 a week for a year = 104 cards:         2 a week (Mon, Thu)
                Default 12, the manager's Basic 24,
                then all 15 topics in turn
    Advanced  4 a week for a year = 208 cards:         4 a week, on days and
                Default 12 + 196 from all 15 topics      at a time the admin picks

Nobody picks topics any more (Dec 2026); an organization that did keeps its
picks, and when those run out the rest come from all topics.

The hospital edition (editions.py) has its own library, and each job gets its
own cards in its own order: year(org, member) is one person's cards,
package_cards(org) everything the organization's people get between them.

The Advanced schedule and earlier topic picks live in Organization.billing
(billing.py). The time of day is each person's shift time (programme.py).

User limit rules:
- Every learner in the AIDL channel holds a seat (admins never do).
- A learner who earned a licence keeps holding that seat even after they
  are removed, so removing licensed people and adding new ones can't hand
  out more licences than the plan allows. Removing someone who never earned
  a licence frees their seat.
- Someone added to the channel when the plan is full is removed again and
  never gets an account or a licence.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from django.db.models import Q

from . import editions
from .models import AIDLUser, CardApproval, Organization

ORDER = ("trial", "basic", "enterprise")
WEEKS_A_YEAR = 52
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PLANS = {
    "trial": {"label": "Trial", "max_users": 5, "schedule": {"days": (0, 3), "hour": 10},
              "cadence": "2 cards a week (Mon, Thu)", "picks_topics": False, "all_topics": False},
    "basic": {"label": "Basic", "max_users": None, "schedule": {"days": (0, 3), "hour": 10},
              "cadence": "2 cards a week (Mon, Thu)", "picks_topics": False, "all_topics": True},
    "enterprise": {"label": "Advanced", "max_users": None, "schedule": {"days": (0, 1, 3, 4), "hour": 10},
                   "cadence": "4 cards a week, on your schedule", "picks_topics": False, "all_topics": True,
                   "custom_schedule": True},
}
PACKAGE_LABELS = {"trial": "Default package", "basic": "Basic package", "enterprise": "Advanced package"}
_PACKAGES_FILE = Path(__file__).resolve().parent / "data" / "awareness_packages.json"


@lru_cache(maxsize=1)
def _data() -> dict:
    with open(_PACKAGES_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def _packages(org: Organization | None = None) -> dict:
    """{"default": the first 12 cards, "basic": the manager's Basic 24 (company only)}."""
    if editions.has_jobs(org):
        return {"default": [card_by_no(no) for no in editions.content(org)["default"]], "basic": []}
    return _data()["packages"]


def categories(org: Organization | None = None) -> list[dict]:
    return editions.content(org)["topics"] if editions.has_jobs(org) else _data().get("categories", [])


def library(org: Organization | None = None) -> list[dict]:
    return editions.content(org)["cards"] if editions.has_jobs(org) else _data().get("library", [])


@lru_cache(maxsize=1)
def _by_no() -> dict:
    """Every edition's cards (hospital numbers start with "H", school numbers with "S")."""
    cards = {}
    for c in library() + _packages()["default"] + _packages()["basic"] + editions.hospital()["cards"] + editions.school()["cards"]:
        cards.setdefault(c["no"], c)
    return cards


def clear_caches() -> None:
    for cached in (_data, _by_no, _job_year, _school_year):
        cached.cache_clear()


def card_by_no(no: str) -> dict | None:
    return _by_no().get(no)


def plan_key(org: Organization) -> str:
    return org.plan if org.plan in PLANS else "trial"


def plan_of(org: Organization) -> dict:
    return PLANS[plan_key(org)]


def rank(plan: str) -> int:
    return ORDER.index(plan) if plan in ORDER else 0


# ---------- cards ----------

def trial_weeks() -> int:
    from django.conf import settings

    return max(1, -(-int(getattr(settings, "TRIAL_DAYS", 7)) // 7))


def total_cards(plan: str) -> int:
    """Cards a plan delivers: on Trial what its few days can carry (the card sent with the licence, then the
    weekly slots — the first cards of the Default package), a year of cards on the weekly plans."""
    if plan == "trial":
        return min(1 + len(PLANS["trial"]["schedule"]["days"]) * trial_weeks(), len(_packages()["default"]))
    return len(PLANS[plan]["schedule"]["days"]) * WEEKS_A_YEAR


def all_topic_codes(org: Organization | None = None) -> list[str]:
    return [c["code"] for c in categories(org)]


def pick_cards(topic_codes: list[str], exclude: set[str], n: int, org: Organization | None = None) -> list[dict]:
    """n library cards from the chosen topics, taken in turn from each topic
    (library order), skipping cards already in the package."""
    pools = {code: [c for c in library(org) if c["code"] == code and c["no"] not in exclude] for code in topic_codes}
    picked: list[dict] = []
    while len(picked) < n and any(pools.values()):
        for code in topic_codes:
            if pools[code] and len(picked) < n:
                picked.append(pools[code].pop(0))
    return picked


def _billing(org: Organization) -> dict:
    try:
        return json.loads(org.billing or "{}")
    except ValueError:
        return {}


def topics_for(org: Organization, plan: str) -> list[str]:
    return list((_billing(org).get("topics") or {}).get(plan) or [])


_SIGNAL = "001"  # the company's awareness card about the traffic light: last of the first 12, not second


def _default_cards(org: Organization, plan: str) -> list[dict]:
    """The first cards out. On the Trial only three of them are sent, so a Trial whose admin already decided on
    card 001 keeps the order it had: those cards are approved and may be scheduled."""
    cards = list(_packages(org)["default"])
    if editions.has_jobs(org):
        return cards
    if plan == "trial" and org.pk and CardApproval.objects.filter(organization_id=str(org.pk),
                                                                  card_key=f"pkg:{_SIGNAL}").exists():
        return cards
    return [c for c in cards if c["no"] != _SIGNAL] + [c for c in cards if c["no"] == _SIGNAL]


def cards_for_plan(org: Organization, plan: str, topics: dict[str, list[str]] | None = None) -> list[dict]:
    """The cards a plan delivers, in posting order, for someone without a job of their own. `topics` overrides
    the picks an organization made before every plan covered all topics."""
    cards = _default_cards(org, plan)
    total = total_cards(plan)
    if plan == "trial":
        return cards[:total]
    everything = all_topic_codes(org)
    chosen = everything
    if plan == "basic":
        chosen = topics["basic"] if topics and "basic" in topics else topics_for(org, "basic")
        if not chosen:  # the manager's Basic package first
            cards += [c for c in _packages(org)["basic"] if c["no"] not in {d["no"] for d in cards}]
            chosen = everything
    cards += pick_cards(chosen, {c["no"] for c in cards}, total - len(cards), org)
    if len(cards) < total:  # the picked topics ran out of cards
        cards += pick_cards(everything, {c["no"] for c in cards}, total - len(cards), org)
    return cards[:total]


@lru_cache(maxsize=64)
def _job_year(plan: str, job: str) -> tuple[str, ...]:
    """Card numbers for one hospital job: its first cards, then a card from each core and all-staff topic in
    turn with up to two useful ones, and wider topics only to fill the plan."""
    data = editions.hospital()
    staff, role, total = data["staff"], data["staff"]["roles"][job], total_cards(plan)
    out = list(role["first"])

    def pools(codes):  # the traffic light card comes last in its topic
        return [[c["no"] for c in sorted((c for c in data["cards"] if c["code"] == code and c["no"] not in role["first"]),
                                         key=lambda c: c["title"] == "Traffic Light Check")] for code in codes]

    def take(pool):
        if pool and len(out) < total:
            out.append(pool.pop(0))

    main = pools(role["core"] + staff["all"])
    useful = pools([k for k in role["use"] if k not in staff["all"]])
    wider = pools([k for k in staff["wider"] if editions.topic_group(role, k) == 3])
    turn = 0
    while len(out) < total and any(main + useful):
        for pool in main:
            take(pool)
        for _ in range(2 if useful else 0):
            take(useful[turn % len(useful)])
            turn += 1
    while len(out) < total and any(wider):
        for pool in wider:
            take(pool)
    return tuple(out[:total])


@lru_cache(maxsize=64)
def _school_year(job: str) -> tuple[str, ...]:
    """Card numbers for one school job ("" = no job yet): its first cards, then one from each of its topics in turn. A
    support job gets its own topics and the short list every support job shares."""
    data = editions.school()
    staff, slim = data["staff"], data["slim"]
    role = staff["roles"].get(job) or {"first": data["default"], "core": [], "use": []}
    out = list(role["first"])
    left_out = {*out, *data["skip"].get(job, ())}

    def pool(code):
        return [c["no"] for c in data["cards"] if c["code"] == code and c["no"] not in left_out
                and c["title"] != "Traffic Light Check"]

    if job in slim["jobs"]:
        pools = [pool(k) for k in role["core"]] + [[no for no in slim["common"] if no not in left_out]]
    else:
        pools = [pool(k) for k in dict.fromkeys([*role["core"], *staff["all"], *role["use"]])]
    while any(pools):
        for cards in pools:
            if cards:
                out.append(cards.pop(0))
    return tuple(dict.fromkeys(out))


def year(org: Organization, member: AIDLUser | None = None, *, job: str = "") -> list[dict]:
    """One person's cards, in posting order (`job`: what anyone with that job gets). The same for everybody in a
    company; by job in a hospital or school, where someone without a job gets the general order."""
    job = job or (member.job if member is not None else "")
    if editions.is_school(org):
        return [card_by_no(no) for no in _school_year(job)]
    if editions.role_of_job(org, job) is None:
        return cards_for_plan(org, plan_key(org))
    return [card_by_no(no) for no in _job_year(plan_key(org), job)]


def package_cards(org: Organization) -> list[dict]:
    """The organization's package cards, in posting order. In a hospital or school: every card the jobs on the team get,
    earliest first, so an admin approves each card once whoever it is for."""
    if not editions.has_jobs(org):
        return year(org)
    from .licensing import learners

    held = sorted(set(learners(org).values_list("job", flat=True))) or [""]
    first: dict[str, int] = {}
    for job in held:
        for i, card in enumerate(year(org, job=job)):
            first[card["no"]] = min(i, first.get(card["no"], i))
    return [card_by_no(no) for no in sorted(first, key=lambda no: (first[no], no))]


def by_topic(org: Organization, cards: list[dict], job: str = "") -> list[dict]:
    """"Cards to be sent, by topic": [{code, title, icon, group, cards}]. `group` ("For this job"…) only with a
    hospital or school job, whose own topics come first."""
    role = editions.role_of_job(org, job)
    codes = {c["no"]: c["code"] for c in library(org)}
    out = []
    for topic in categories(org):
        mine = [c for c in cards if codes.get(c["no"]) == topic["code"]]
        if mine:
            group = editions.topic_group(role, topic["code"]) if role else None
            out.append({"code": topic["code"], "title": topic["title"], "icon": topic.get("icon", ""),
                        "group": editions.TOPIC_GROUPS[group] if role else "", "cards": mine, "_g": group or 0})
    out.sort(key=lambda t: t["_g"])
    for t in out:
        del t["_g"]
    return out


def schedule_of(org: Organization, member: AIDLUser | None = None) -> dict:
    """{"days": (Mon=0 …), "hour"} and "minute" when it isn't on the hour: the plan's days (Advanced may have its
    own) at this person's shift time, or at the day shift's."""
    from . import programme

    days = plan_of(org)["schedule"]["days"]
    if editions.is_school(org):
        from . import school

        days = school.card_days(org, member.job if member is not None else "")
    custom = _billing(org).get("schedule") or {}
    if not editions.is_school(org) and plan_of(org).get("custom_schedule") and custom.get("days"):
        days = tuple(custom["days"])
    hour, minute = (int(x) for x in programme.card_time(org, member).split(":"))
    return {"days": days, "hour": hour, **({"minute": minute} if minute else {})}


def cadence(org: Organization) -> str:
    s = schedule_of(org)
    return (f"{len(s['days'])} card{'' if len(s['days']) == 1 else 's'} a week ({', '.join(WEEKDAYS[d] for d in s['days'])}, "
            f"{s['hour']:02d}:{s.get('minute', 0):02d})")


# ---------- users ----------

def user_limit(org: Organization) -> int:
    return plan_of(org)["max_users"] or org.seats_purchased


def seat_holders(org: Organization):
    """Learners using a seat: everyone in the channel, plus anyone who left
    after earning a licence."""
    return (AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True)
            .exclude(role=AIDLUser.Role.ADMIN)
            .filter(Q(slack_left_at__isnull=True) | Q(licence_issued=True)))


def holds_seat(member: AIDLUser | None) -> bool:
    if member is None or member.role == AIDLUser.Role.ADMIN or not member.is_active:
        return False
    return member.slack_left_at is None or member.licence_issued


def can_join(org: Organization, member: AIDLUser | None) -> bool:
    """May this person (None = not known to AIDL yet) be part of the team?"""
    if member is not None and member.role == AIDLUser.Role.ADMIN:
        return True
    if holds_seat(member):
        return True  # already counted — e.g. a licensed member added back
    if editions.is_school(org) and plan_key(org) == "trial":
        return True  # staff join while the school sets up; it orders a seat for each before it starts
    return seat_holders(org).count() < user_limit(org)


def usage(org: Organization) -> dict:
    key = plan_key(org)
    limit = user_limit(org)
    used = seat_holders(org).count()
    from . import trial

    return {
        "trial": trial.summary(org),  # {days, days_left, ends_at, expired, started} on Trial, else None
        "plan": key,
        "label": PLANS[key]["label"] if not editions.is_school(org) else "No plan yet" if key == "trial" else "School",
        "package": key,
        "package_label": PACKAGE_LABELS[key],
        "cards": len(year(org)),
        "cadence": cadence(org),
        "limit": limit,
        "used": used,
        "free": max(limit - used, 0),
        "full": used >= limit,
        "can_upgrade": key != ORDER[-1],
    }
