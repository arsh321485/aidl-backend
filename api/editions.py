"""Editions: the same AIDL programme with its own content for a kind of organization.

company     everything as it always was (the default)
hospital    its own awareness library, topics and jobs (api/data/hospital_cards.json, made by
            `python manage.py import_hospital_cards`); each job gets its own cards, in its own order
school      its own library, jobs, policy points and school year, inside Google Workspace (api/data/school_cards.json,
            made by `python manage.py import_school`; school.py has the calendar). Google Classroom schools are a
            separate product and don't have this value

Organization.sector holds the key. Departments and shift times can be changed per organization (programme.py);
the ones here are what an organization starts with.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .models import AIDLUser, CardApproval, Organization

COMPANY, HOSPITAL, SCHOOL = "company", "hospital", "school"

_COMPANY_DEPARTMENTS = ("Operations", "Sales", "Customer service", "Finance", "People team", "IT")
_COMPANY_TIMES = {"d": "10:00", "e": "15:00", "n": "21:00"}
SECTORS = {
    COMPANY: {"label": "Organization", "noun": "company", "departments": _COMPANY_DEPARTMENTS,
              "times": _COMPANY_TIMES},
    HOSPITAL: {"label": "Hospital", "noun": "hospital",
               "departments": ("Emergency", "Medicine", "Surgery", "Maternity", "Pharmacy", "Imaging and labs",
                               "Front desk and billing", "Support services"),
               "times": {"d": "08:00", "e": "15:00", "n": "21:00"}},
    SCHOOL: {"label": "School", "noun": "school",
             "departments": ("Primary", "Secondary", "Learning support", "Leadership", "School office",
                             "Facilities and transport"),
             "times": {"d": "07:45", "m": "10:30", "e": "15:30", "n": "18:00"}},
}
# "Show the cards for a job": how each topic relates to it (topic_group)
TOPIC_GROUPS = ("For this job", "For all staff", "Useful for this job", "Wider hospital topics")
_HOSPITAL_FILE = Path(__file__).resolve().parent / "data" / "hospital_cards.json"
_SCHOOL_FILE = Path(__file__).resolve().parent / "data" / "school_cards.json"


@lru_cache(maxsize=1)
def hospital() -> dict:
    """{topics, cards, default, staff: {groups, all, wider, jobs, roles}}."""
    with open(_HOSPITAL_FILE, encoding="utf-8") as fh:
        return json.load(fh)


@lru_cache(maxsize=1)
def school() -> dict:
    """hospital()'s keys, and: slim (support jobs with a short policy and few cards), skip, cover (points of a substitute
    teacher), shifts, shift_of, words (the school's own texts)."""
    with open(_SCHOOL_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def of(org: Organization | None) -> str:
    """The edition's key: "company", "hospital" or "school"."""
    sector = getattr(org, "sector", "") or COMPANY
    return sector if sector in SECTORS else COMPANY


def is_hospital(org: Organization | None) -> bool:
    return of(org) == HOSPITAL


def is_school(org: Organization | None) -> bool:
    return of(org) == SCHOOL


def content(org: Organization | None) -> dict | None:
    """The library, topics and jobs of an edition whose cards differ by job; None in a company."""
    return {HOSPITAL: hospital, SCHOOL: school}.get(of(org), lambda: None)()


def has_jobs(org: Organization | None) -> bool:
    return of(org) in (HOSPITAL, SCHOOL)


def noun(org: Organization | None) -> str:
    """For sentences: "your company", "your hospital"."""
    return SECTORS[of(org)]["noun"]


def can_change(org: Organization) -> bool:
    """The edition is fixed once a card is approved: every edition has its own cards."""
    from .aup_store import cards

    return not cards(org) and not CardApproval.objects.filter(
        organization_id=str(org.pk), status=CardApproval.Status.APPROVED).exists()


def set_sector(org: Organization, sector: str) -> None:
    """Raises ValueError with a sentence to show."""
    if sector not in SECTORS:
        raise ValueError("Choose an edition from the list.")
    if sector == of(org):
        return
    if not can_change(org):
        raise ValueError("You have already approved cards, so the edition can't be changed.")
    org.sector = sector
    org.save(update_fields=["sector", "updated_at"])


SIGNUP = (COMPANY, HOSPITAL)  # what the website's sign-up asks, once
SIGNUP_GOOGLE = (*SIGNUP, SCHOOL)  # the school edition is inside Google Workspace only


def signup_choice(value, allowed: tuple[str, ...] = SIGNUP) -> str:
    """The website's answer to "What kind of organization are you?", or "" when it wasn't asked."""
    return value if value in allowed else ""


def from_signup(org: Organization | None, user: AIDLUser, choice: str, allowed: tuple[str, ...] = SIGNUP) -> None:
    """Save the sign-up's answer. Signing in again never changes an organization that has approved a card,
    and only an admin who looks after the policy can set it."""
    from .slack_cards import light_admin_context

    if org is None or not signup_choice(choice, allowed) or choice == of(org) or of(org) not in allowed:
        return
    if user.role == AIDLUser.Role.ADMIN and light_admin_context(user)["can_policy"] and can_change(org):
        set_sector(org, choice)


# ---------- jobs (hospital and school) ----------

def jobs(org: Organization | None) -> list[tuple[str, bool]]:
    """[(job, clinical / teaching)]. [] where cards don't depend on the job."""
    return [(name, bool(first)) for name, first in content(org)["staff"]["jobs"]] if has_jobs(org) else []


def role_of_job(org: Organization | None, job: str) -> dict | None:
    """{"first": card numbers, "core": topics, "use": topics, "points": policy points shown first}."""
    return content(org)["staff"]["roles"].get(job) if has_jobs(org) else None


def role(org: Organization | None, member: AIDLUser | None) -> dict | None:
    return role_of_job(org, member.job) if member is not None else None


def topic_group(role_: dict, code: str) -> int:
    """Index in TOPIC_GROUPS."""
    if code in role_["core"]:
        return 0
    if code in (school if code.startswith("S") else hospital)()["staff"]["all"]:
        return 1
    return 2 if code in role_["use"] else 3


def is_slim(org: Organization | None, job: str) -> bool:
    """A school's support job: a short set of policy points, fewer cards and one card day a week."""
    return is_school(org) and job in school()["slim"]["jobs"]


def is_cover(org: Organization | None, job: str) -> bool:
    """A substitute teacher: only the points that matter on the day, and no weekly cards."""
    return is_school(org) and job == "Substitute teacher"


def points_of(org: Organization | None, job: str) -> list[int] | None:
    """The policy points someone with this job agrees to; None = all of them."""
    if is_slim(org, job):
        return [int(n) for n in school()["slim"]["pts"]]
    return list(school()["cover"]) if is_cover(org, job) else None
