"""Editions: the same AIDL programme with its own content for a kind of organization.

company     everything as it always was (the default)
hospital    its own awareness library, topics and jobs (api/data/hospital_cards.json, made by
            `python manage.py import_hospital_cards`); each job gets its own cards, in its own order
school      a stored value only: the school version is the Google Classroom integration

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
    SCHOOL: {"label": "School", "noun": "school", "departments": _COMPANY_DEPARTMENTS, "times": _COMPANY_TIMES},
}
# "Show the cards for a job": how each topic relates to it (topic_group)
TOPIC_GROUPS = ("For this job", "For all staff", "Useful for this job", "Wider hospital topics")
_HOSPITAL_FILE = Path(__file__).resolve().parent / "data" / "hospital_cards.json"


@lru_cache(maxsize=1)
def hospital() -> dict:
    """{topics, cards, default, staff: {groups, all, wider, jobs, roles}}."""
    with open(_HOSPITAL_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def of(org: Organization | None) -> str:
    """The edition's key: "company", "hospital" or "school"."""
    sector = getattr(org, "sector", "") or COMPANY
    return sector if sector in SECTORS else COMPANY


def is_hospital(org: Organization | None) -> bool:
    return of(org) == HOSPITAL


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


SIGNUP = (COMPANY, HOSPITAL)  # what the website's sign-up asks, once (schools use Google Classroom)


def signup_choice(value) -> str:
    """The website's answer to "What kind of organization are you?", or "" when it wasn't asked."""
    return value if value in SIGNUP else ""


def from_signup(org: Organization | None, user: AIDLUser, choice: str) -> None:
    """Save the sign-up's answer. Signing in again never changes an organization that has approved a card,
    and only an admin who looks after the policy can set it."""
    from .slack_cards import light_admin_context

    if org is None or not signup_choice(choice) or choice == of(org) or of(org) == SCHOOL:
        return
    if user.role == AIDLUser.Role.ADMIN and light_admin_context(user)["can_policy"] and can_change(org):
        set_sector(org, choice)


# ---------- jobs (hospital only) ----------

def jobs(org: Organization | None) -> list[tuple[str, bool]]:
    """[(job, clinical)]. [] where cards don't depend on the job."""
    return [(name, bool(clinical)) for name, clinical in hospital()["staff"]["jobs"]] if is_hospital(org) else []


def role_of_job(org: Organization | None, job: str) -> dict | None:
    """{"first": card numbers, "core": topics, "use": topics, "points": policy points shown first}."""
    return hospital()["staff"]["roles"].get(job) if is_hospital(org) else None


def role(org: Organization | None, member: AIDLUser | None) -> dict | None:
    return role_of_job(org, member.job) if member is not None else None


def topic_group(role_: dict, code: str) -> int:
    """Index in TOPIC_GROUPS."""
    if code in role_["core"]:
        return 0
    if code in hospital()["staff"]["all"]:
        return 1
    return 2 if code in role_["use"] else 3
