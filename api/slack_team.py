"""The team in Slack: who is on it, where they work and who leads each department.

    Team popup      search, one department at a time, PER_PAGE people a page
      → one person  job (hospital), department, shift, access, remove
    Card times      when each shift gets its awareness cards
    Departments     the list people are sorted into

Everything goes through programme.team(org, viewer): an admin sees everyone, a department lead only their own
department (and can't move people between departments or change who leads them).
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db.models import Q

from . import editions, programme
from .models import AIDLUser, Organization
from .slack_kit import (DIVIDER, actions, button, confirm, context, error, field, meta_of, modal, option, plural, section,
                        select, value_of)

TEAM, PERSON, TIMES, DEPARTMENTS = "aidl_team", "aidl_person", "aidl_times", "aidl_departments"
PER_PAGE = 15
ALL = "all"
MEMBER, LEAD, ADMIN = "member", "lead", "admin"
NO_JOB, NO_DEPARTMENT = "No job chosen", "No department"


def may_open(org: Organization | None, viewer: AIDLUser | None) -> bool:
    """An admin who may manage the team, or a department lead."""
    from .admin_perms import has

    if org is None or viewer is None or str(viewer.organization_id) != str(org.pk) or not viewer.is_active:
        return False
    return has(org, viewer, "manage_admins") or bool(programme.leads(viewer))


def find(org: Organization, viewer: AIDLUser, user_id: str) -> AIDLUser | None:
    """This person, if the viewer may manage them."""
    try:
        return programme.team(org, viewer).filter(pk=user_id).first()
    except (TypeError, ValueError, ValidationError):  # not an id
        return None


def _keep(meta: dict) -> dict:
    return {k: v for k, v in meta.items() if k in ("channel_id", "q", "dept", "page", "rev")}


def _where(org: Organization, m: AIDLUser) -> str:
    shift = dict(programme.SHIFTS)[m.shift if m.shift in dict(programme.SHIFTS) else "d"]
    return "  ·  ".join([*([m.job or NO_JOB] if editions.is_hospital(org) else []), m.department or NO_DEPARTMENT, shift])


def _department_options(org: Organization) -> list[dict]:
    return [option(name, name) for name in programme.departments(org)]


# ---------- the list ----------

def team_view(org: Organization, viewer: AIDLUser, meta: dict, notice: str = "") -> dict:
    from .slack_programme import STAGES, stages

    lead = programme.leads(viewer)
    everyone = programme.team(org, viewer)
    q, dept = str(meta.get("q") or ""), "" if lead else str(meta.get("dept") or "")
    found = everyone.filter(department=dept) if dept else everyone
    if q:
        found = found.filter(Q(full_name__icontains=q) | Q(email__icontains=q) | Q(job__icontains=q)
                             | Q(department__icontains=q))
    count = found.count()
    pages = max(1, -(-count // PER_PAGE))
    page = min(max(1, int(meta.get("page") or 1)), pages)
    rev = int(meta.get("rev") or 0)
    meta = {**_keep(meta), "q": q, "dept": dept, "page": page, "rev": rev}

    blocks = [section(notice)] if notice else []
    if lead:
        blocks.append(section(f"*{plural(everyone.count(), 'person', 'people')} in {lead}*\nYou manage this department. "
                              "People you add join it."))
    else:
        blocks.append(section(f"*{plural(everyone.count(), 'person', 'people')} on the team*\n{_places(org)}"))
    blocks.append(actions("team_do", button("👥 Add people", "aidl_add_people", "team", style="primary"),
                          *([] if lead else [button("🕙 Card times", "aidl_times_open", "times"),
                                             button("🏷️ Departments", "aidl_departments_open", "departments")])))
    if not lead:
        blocks += _managers(org)
    blocks += [DIVIDER, field(f"q_{rev}", "Find a person, job or department", {
        "type": "plain_text_input", "action_id": "v", **({"initial_value": q} if q else {}),
        "placeholder": {"type": "plain_text", "text": "Type a name, then press Search"}}, optional=True)]
    filters = [] if lead else [select("aidl_team_dept", [option("All departments", ALL), *_department_options(org)],
                                      dept or ALL)]
    if q:
        filters.append(button("Clear the search", "aidl_team_clear", "clear"))
    blocks.append(actions("team_filter", *filters))

    people = list(found.order_by("full_name", "pk")[(page - 1) * PER_PAGE:page * PER_PAGE])
    at = stages(org, people)
    for m in people:
        note = "  ·  *Leads this department*" if m.leads_department and m.department else ""
        blocks.append(section(f"*{m.full_name or m.email}*{note}\n{_where(org, m)}\n_{STAGES[at[m.pk]]}_",
                              button("Edit", "aidl_person_open", m.pk), block_id=f"person_{m.pk}"))
    if not people:
        blocks.append(context("Nobody matches. Try another name or department." if q or dept else
                              "Nobody added yet. Add people and they get their welcome message from AIDL."))
    if count > PER_PAGE:
        blocks.append(context(f"{(page - 1) * PER_PAGE + 1} to {(page - 1) * PER_PAGE + len(people)} of {count}"))
        blocks.append(actions("team_pages",
                              button("← Previous", "aidl_team_prev", page - 1) if page > 1 else None,
                              button("Next →", "aidl_team_next", page + 1) if page < pages else None))
    return modal(TEAM, "Your team", blocks, submit="Search", meta=meta)


def _places(org: Organization) -> str:
    from .plans import usage

    u = usage(org)
    return f"The {u['label']} plan has {u['limit']} places. {u['used']} used."


def _managers(org: Organization) -> list[dict]:
    """"Who can manage AIDL": the admins and the department leads."""
    from .admin_perms import is_master, labels
    from .licensing import learners

    admins = AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True)
    lines = [f"*{a.full_name or a.email}*  ·  " + ("Master admin" if is_master(org, a) else
                                                  "Admin: " + (", ".join(labels(a)) or "no permissions"))
             for a in admins.order_by("created_at")[:20]]
    leads = learners(org).filter(leads_department=True).exclude(department="").order_by("full_name")
    lines += [f"*{m.full_name or m.email}*  ·  Leads {m.department}" for m in leads[:20]]
    more = leads.count() - 20
    return [section("*Who can manage AIDL*\n" + "\n".join(lines) + (f"\n…and {more} more leads" if more > 0 else ""),
                    button("🧑‍💼 Admins", "aidl_open_add-admin", "add-admin"))]


def turn(meta: dict, action_id: str, value: str) -> dict:
    """The Team popup's settings after a click in it."""
    if action_id == "aidl_team_dept":
        return {**meta, "dept": "" if value == ALL else value, "page": 1}
    if action_id == "aidl_team_clear":  # a new block id, or Slack keeps showing the old words
        return {**meta, "q": "", "page": 1, "rev": int(meta.get("rev") or 0) + 1}
    if action_id in ("aidl_team_prev", "aidl_team_next") and value.isdigit():
        return {**meta, "page": int(value)}
    return meta


def submit_search(org: Organization, viewer: AIDLUser, view: dict) -> dict:
    meta = meta_of(view)
    q = " ".join(str(value_of(view, f"q_{int(meta.get('rev') or 0)}")).split())[:80]
    return {"response_action": "update", "view": team_view(org, viewer, {**meta, "q": q, "page": 1})}


# ---------- one person ----------

def person_view(org: Organization, viewer: AIDLUser, member: AIDLUser, meta: dict) -> dict:
    from .admin_perms import has

    lead = programme.leads(viewer)
    name = member.full_name or member.email
    blocks = [section(f"*{name}*" + (f"\n{member.email}" if member.full_name and member.email else ""))]
    if editions.is_hospital(org):
        blocks.append(field("job", "Job", select("v", [option(j, j) for j, _c in editions.jobs(org)], member.job,
                                                 "Choose their job"), optional=True,
                            hint="Their cards match their job. Changing it changes the cards not sent yet."))
    if not lead:
        blocks.append(field("department", "Department", select("v", _department_options(org), member.department,
                                                               "Choose their department"), optional=True))
    blocks.append(field("shift", "Shift", select("v", [option(f"{label}, cards at {when}", key)
                                                       for key, label, when in programme.shifts(org)], member.shift or "d")))
    if not lead:
        access = [option("Team member", MEMBER), option("Leads this department", LEAD)]
        if has(org, viewer, "manage_admins"):
            access.append(option("Full admin", ADMIN))
        blocks += [field("access", "Access", select("v", access, LEAD if member.leads_department else MEMBER)),
                   context("A team member sees only their own cards.\nA department lead sees and manages only their "
                           "department.\nA full admin can do everything you can.")]
    ends = ("Their licence ends and their cards stop." if member.licence_issued else "Their cards stop.")
    blocks += [DIVIDER, actions("person_remove", button(
        "Remove from the team", "aidl_member_remove", member.pk, style="danger",
        confirm=confirm(f"Remove {name}?", f"{name} is taken out of the AIDL channel. {ends}", "Remove", danger=True)))]
    return modal(PERSON, "Edit person", blocks, submit="Save", close="Back", meta={**_keep(meta), "user_id": str(member.pk)})


def submit_person(org: Organization, viewer: AIDLUser, view: dict) -> dict:
    """Saved: this popup closes and the list under it shows the change."""
    member = find(org, viewer, meta_of(view).get("user_id", ""))
    if member is None:
        return error("shift", "This person isn't on your team any more.")
    lead = programme.leads(viewer)
    access = "" if lead else value_of(view, "access")
    if access == ADMIN:
        return _make_admin(org, viewer, member)
    job = value_of(view, "job") if editions.is_hospital(org) else None
    old = member.job
    try:
        programme.set_person(org, viewer, member, job=job, shift=value_of(view, "shift") or "d",
                             department=None if lead else value_of(view, "department"),
                             leads=None if lead else access == LEAD)
    except ValueError as exc:
        words = str(exc)
        block = next((b for b in ("department", "job") if b in words.lower()), "shift")
        return error("shift" if lead and block == "department" else block, words)
    return {"back": True, "notice": "✅ Job changed. Their cards now match it." if job is not None and job != old else "✅ Saved."}


def _make_admin(org: Organization, viewer: AIDLUser, member: AIDLUser) -> dict:
    from .slack_modals import make_admin
    from .admin_perms import grantable

    problem = make_admin(viewer, org, member, grantable(org, viewer))
    return error("access", problem) if problem else {
        "back": True, "notice": f"✅ {member.full_name or member.email} can now manage AIDL."}


def message_view(words: str, meta: dict) -> dict:
    """What happened to this person; Back returns to the list."""
    return modal(PERSON, "Your team", [section(words)], close="Back", meta=_keep(meta))


# ---------- card times and departments ----------

def times_view(org: Organization, meta: dict) -> dict:
    blocks = [section("*When should cards arrive?*\nEach person gets their cards at the start of their shift, in their "
                      "own time zone. Set each person's shift in *Your team*.")]
    blocks += [field(f"time_{key}", label, {"type": "timepicker", "action_id": "v", "initial_time": when})
               for key, label, when in programme.shifts(org)]
    return modal(TIMES, "Card times", blocks, submit="Save", close="Back", meta=_keep(meta))


def submit_times(org: Organization, view: dict) -> dict:
    for key, _label, _when in programme.shifts(org):
        try:
            programme.set_shift_time(org, key, value_of(view, f"time_{key}"))
        except ValueError as exc:
            return error(f"time_{key}", str(exc))
    return {"back": True, "notice": "✅ Saved. Cards already scheduled move to the new times."}


def departments_view(org: Organization, meta: dict) -> dict:
    return modal(DEPARTMENTS, "Departments", [
        field("names", "One department on each line", {"type": "plain_text_input", "action_id": "v", "multiline": True,
                                                       "initial_value": "\n".join(programme.departments(org))},
              hint="Move people out of a department before you remove it.")],
        submit="Save", close="Back", meta=_keep(meta))


def submit_departments(org: Organization, view: dict) -> dict:
    try:
        programme.set_departments(org, value_of(view, "names").splitlines())
    except ValueError as exc:
        return error("names", str(exc))
    return {"back": True, "notice": "✅ Departments saved."}
