"""How an organization runs its programme: departments, shifts with their card times, and who works where.

Organization.programme (JSON) holds what differs from the edition's own (editions.py):
    departments    [name, …]
    times          {"d": "HH:MM", "e": …, "n": …}   when the awareness cards of each shift arrive, in each
                                                     person's own time zone
Other modules keep their settings here too (traffic_lights.py), through get() and save().

A department lead (AIDLUser.leads_department) is still a learner: they see and manage only their own department.
"""

from __future__ import annotations

import json
import re

from .editions import SECTORS, is_school, jobs, of, school
from .models import AIDLUser, Organization

SHIFTS = (("d", "Day shift"), ("e", "Evening shift"), ("n", "Night shift"))
SCHOOL_SHIFTS = (("d", "Before lessons"), ("m", "Mid-morning"), ("e", "After lessons"), ("n", "Evening"))
MAX_DEPARTMENTS, MAX_NAME = 60, 64


def get(org: Organization) -> dict:
    try:
        data = json.loads(org.programme or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _change(org: Organization, change) -> dict:
    """Apply change(settings) to what is stored now, so two admins saving at once don't undo each other."""
    for _ in range(5):
        org.refresh_from_db(fields=["programme"])
        before = org.programme
        data = {k: v for k, v in change(get(org)).items() if v is not None}
        after = json.dumps(data, ensure_ascii=False) if data else ""
        if Organization.objects.filter(pk=org.pk, programme=before).update(programme=after):
            org.programme = after
            return data
    raise ValueError("Someone else is changing the settings. Try again.")


def save(org: Organization, **values) -> dict:
    """Change these settings; None removes one."""
    return _change(org, lambda data: {**data, **values})


# ---------- departments ----------

def departments(org: Organization) -> list[str]:
    return list(get(org).get("departments") or SECTORS[of(org)]["departments"])


def set_departments(org: Organization, names: list[str]) -> list[str]:
    """Replace the list. Raises ValueError with a sentence to show."""
    from .licensing import learners

    clean: dict[str, str] = {}
    for name in names:
        name = " ".join(str(name).split())
        if len(name) > MAX_NAME:
            raise ValueError(f"Keep each department name under {MAX_NAME} characters.")
        if name:
            clean.setdefault(name.casefold(), name)
    chosen = list(clean.values())
    if not chosen:
        raise ValueError("Keep at least one department.")
    if len(chosen) > MAX_DEPARTMENTS:
        raise ValueError(f"You can have up to {MAX_DEPARTMENTS} departments.")
    for old in departments(org):
        n = 0 if old in chosen else learners(org).filter(department=old).count()
        if n:
            raise ValueError(f"{n} {'person is' if n == 1 else 'people are'} still in {old}. Move them first.")
    save(org, departments=chosen)
    return chosen


# ---------- shifts ----------

def shifts_of(org: Organization | None) -> tuple[tuple[str, str], ...]:
    """[(key, label)] of this edition."""
    return SCHOOL_SHIFTS if is_school(org) else SHIFTS


def shift_of(org: Organization, member: AIDLUser | None) -> str:
    """The shift this person is on. None chosen: the day shift; in a school, the one that suits their job."""
    chosen = getattr(member, "shift", "") or ""
    if chosen in dict(shifts_of(org)):
        return chosen
    return school()["shift_of"].get(getattr(member, "job", ""), "d") if is_school(org) else "d"


def _times(org: Organization) -> dict[str, str]:
    from .plans import _billing, plan_of

    times = dict(SECTORS[of(org)]["times"])
    custom = _billing(org).get("schedule") or {}
    if plan_of(org).get("custom_schedule") and custom.get("days") and custom.get("hour") is not None:
        times["d"] = f"{int(custom['hour']):02d}:00"  # the delivery hour chosen with the Advanced plan
    return {**times, **(get(org).get("times") or {})}


def shifts(org: Organization) -> list[tuple[str, str, str]]:
    """[(key, label, "HH:MM")]"""
    times = _times(org)
    return [(key, label, times[key]) for key, label in shifts_of(org)]


def card_time(org: Organization, member: AIDLUser | None = None) -> str:
    """When this person's cards arrive, their own time. No shift chosen = day shift."""
    times = _times(org)
    return times.get(shift_of(org, member), times["d"])


def set_shift_time(org: Organization, key: str, when: str) -> None:
    """Cards already scheduled move to the new time (in the background). Raises ValueError."""
    if key not in dict(shifts_of(org)):
        raise ValueError("Choose a shift from the list.")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", when or ""):
        raise ValueError("Not saved. Choose a full time.")
    if _times(org)[key] == when:
        return
    _change(org, lambda data: {**data, "times": {**(data.get("times") or {}), key: when}})
    from .package_delivery import retime_shift
    from .slack_modals import in_background

    in_background(retime_shift, org, key)


def use_plan_hour(org: Organization) -> None:
    """The delivery hour was just chosen with the plan (billing.py): it is the day shift's time from now on."""
    if (get(org).get("times") or {}).get("d"):
        _change(org, lambda data: {**data, "times": {k: v for k, v in data["times"].items() if k != "d"} or None})


# ---------- people ----------

def leads(member: AIDLUser | None) -> str:
    """The department this person leads, or ""."""
    if member is None or member.role != AIDLUser.Role.LEARNER or not member.is_active or member.slack_left_at:
        return ""
    return member.department if member.leads_department else ""


def team(org: Organization, viewer: AIDLUser | None):
    """The learners this person may see: all of them for an admin, their own department for its lead."""
    from .licensing import learners

    people = learners(org)
    if viewer is None or not viewer.is_active or str(viewer.organization_id) != str(org.pk):
        return people.none()
    if viewer.role == AIDLUser.Role.ADMIN:
        return people
    return people.filter(department=leads(viewer)) if leads(viewer) else people.none()


def set_person(org: Organization, admin: AIDLUser, member: AIDLUser, *, job: str | None = None,
               department: str | None = None, shift: str | None = None, leads: bool | None = None) -> None:
    """Change where someone works; None leaves a value as it is and "" clears it. A department lead may change the
    job and shift of their own people. A new job changes only the cards not sent yet. Raises ValueError with a
    sentence to show."""
    if member.role != AIDLUser.Role.LEARNER or not team(org, admin).filter(pk=member.pk).exists():
        raise ValueError("You can't change this person.")
    if admin.role != AIDLUser.Role.ADMIN and (department is not None or leads is not None):
        raise ValueError("Only an admin can change departments and who leads them.")
    if job and job not in [name for name, _clinical in jobs(org)]:
        raise ValueError("Choose a job from the list.")
    if department and department not in departments(org):
        raise ValueError("Choose a department from the list.")
    if shift and shift not in dict(shifts_of(org)):
        raise ValueError("Choose a shift from the list.")
    new = {"job": job, "department": department, "shift": shift, "leads_department": leads}
    changed = {k: v for k, v in new.items() if v is not None and v != getattr(member, k)}
    in_department = changed.get("department", member.department)
    if changed.get("leads_department") and not in_department:
        raise ValueError("Choose their department first.")
    if not in_department and member.leads_department:
        changed["leads_department"] = False
    if not changed:
        return
    old_time = card_time(org, member)
    for field, value in changed.items():
        setattr(member, field, value)
    member.save(update_fields=[*changed, "updated_at"])
    if not member.licence_issued:
        return  # no cards scheduled yet
    from .package_delivery import retime, sync_package
    from .slack_modals import in_background

    if "job" in changed:
        in_background(sync_package, org, member, full=True)
    elif card_time(org, member) != old_time:
        in_background(retime, org, member)


def by_department(org: Organization) -> list[dict]:
    """[{"name", "people", "licensed"}] for the departments with people in them; licensed = a valid licence today."""
    from .licensing import learners, licence_status

    rows = {name: {"name": name, "people": 0, "licensed": 0} for name in departments(org)}
    for member in learners(org).exclude(department=""):
        row = rows.get(member.department)
        if row:
            row["people"] += 1
            row["licensed"] += licence_status(member) == "ACTIVE"
    return [r for r in rows.values() if r["people"]]
