"""Step 5: the Admin Center for Google Classroom admins (core part).

Same rules as the Slack / Teams Admin Center; this file only calls api/:

    home()          the 2 setup steps (school details · AI policy, onboarding.py; the
                    starter cards and the start are automatic), numbers, plan and seats
    team()          each learner's progress (licensing.team_progress) + their classes
    add_admin / remove_admin / set_permissions   (admin_perms rules: the master
                    admin can't be removed or changed; nobody removes themselves;
                    you can only give permissions you have; admin seat limit)

api/admin_setup.summary() counts only Slack people as "the team", so the team
numbers here come from licensing.learners() (everyone in the organization who
isn't an admin), which is what Google Classroom learners are.

Not here yet (next part): policy cards, own-AUP upload, regulators, AI / IT
apps, logo, alerts.
"""

from __future__ import annotations

from django.utils import timezone

from api import admin_perms, licensing
from api.models import AIDLUser, Organization
from api.plans import seat_holders, usage, user_limit

from . import plan_limits
from .models import GoogleCourse, GoogleStudent


def _teacher_limit_label(org: Organization) -> str:
    limit = plan_limits.limits(org)["teachers"]
    return "unlimited" if limit is None else str(limit)


def _forget_primary(org: Organization) -> None:
    from api.slack_onboarding import forget_primary_admin

    forget_primary_admin(org)


def can(org: Organization, user: AIDLUser) -> dict:
    """What this admin may do (admin_perms)."""
    return {
        "master": admin_perms.is_master(org, user),
        "admins": admin_perms.has(org, user, "manage_admins"),
        "billing": admin_perms.has(org, user, "billing"),
        "cards": admin_perms.has(org, user, "approve_cards"),  # approve cards, start the programme
    }


def home(org: Organization, user: AIDLUser) -> dict:
    from . import onboarding
    from .aidl_class import STEPS

    people = licensing.learners(org)
    members = people.count()
    kinds = [s["kind"] for s in (licence_state(p, org) for p in people.filter(licence_issued=True)) if s]
    renewing, expired = kinds.count("renewing"), kinds.count("expired")
    licensed = len(kinds) - renewing - expired  # valid licences needing nothing
    admins = AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True).count()
    setup = onboarding.summary(org)
    # The setup is 2 steps (onboarding.py); "started" follows by itself and isn't a step.
    steps = {"details": setup["details"], "policy": setup["policy"], "started": setup["started"]}
    done = sum(1 for key, _t, _d in STEPS if steps[key])
    from api import aup_store, aup_upload
    from api import policy_cards as pc
    from api.slack_cards import light_admin_context

    perms = light_admin_context(user)
    step_list = [
        {"title": "School details", "text": "Your school's name and about how many students.", "done": steps["details"]},
        {"title": "Your AI policy", "text": "AIDL has written it. Check it and use it.", "done": steps["policy"]},
        {"title": "Programme started", "text": "Starts by itself once your AI policy is in use.", "done": steps["started"]},
        {"title": "Your students", "text": "Invite them to the AIDL class. They get their cards when they join.",
         "done": members > 0},
    ]
    following = next((s for s in step_list if not s["done"]), None)
    if following:
        following["next"] = True
    return {
        "step_list": step_list, "all_done": following is None, "licensed_pct": _pct(licensed, members),
        "policy_approved": len(pc.statuses(org)), "upload_allowed": aup_upload.can_upload(org),
        "company_set": bool(aup_store.company(org)), "logo_allowed": org.plan in ("basic", "enterprise"),
        "can_policy": perms["can_policy"], "can_apps": perms["can_apps"],
        "steps": steps, "done_count": done, "steps_total": len(STEPS), "setup": setup,
        "members": members, "licensed": licensed, "renewing": renewing, "expired": expired, "admins_count": admins,
        "classes_in_aidl": GoogleCourse.objects.filter(organization_id=str(org.pk), in_programme=True).count(),
        "plan": usage(org), "can": can(org, user),
        "aidl_class": aidl_class_info(org),
        "limits": plan_limits.summary(org),
    }


def _pct(part: int, whole: int) -> int:
    return round(100 * part / whole) if whole else 0


# The team page's tiles, in the order of a student's journey. A tile with nobody in it shows only for the first three.
STAGES = (("not_started", "Not started"), ("in_progress", "On the way"), ("licensed", "Licensed"),
          ("waiting_seat", "Waiting for a seat"), ("on_hold", "On hold"), ("renewing", "Renewing"),
          ("expired", "Expired"))


def _stage(row: dict) -> str:
    if row.get("licence_state") in ("renewing", "expired"):
        return row["licence_state"]
    return "licensed" if row["status"] == "legacy" else row["status"]


def aidl_class_info(org: Organization) -> dict:
    from .aidl_class import info

    return info(org)


# --- team ---

def team(org: Organization) -> dict:
    data = licensing.team_progress(org)
    names = {c.course_id: c.name for c in GoogleCourse.objects.filter(organization_id=str(org.pk))}
    classes: dict[str, list[str]] = {}
    for s in GoogleStudent.objects.filter(organization_id=str(org.pk)).exclude(aidl_user_id=""):
        if s.course_id in names:
            classes.setdefault(s.aidl_user_id, []).append(names[s.course_id])
    data["renewing"] = data["expired"] = 0
    for row in data["rows"]:
        row["classes"] = sorted(set(classes.get(str(row["member"].pk), [])))
        row["status_label"] = licensing.STATUS_LABELS[row["status"]]
        state = licence_state(row["member"], org)
        if state and not (state["kind"] == "valid" and row["status"] == "legacy"):  # keep the old-flow note
            row["status_label"], row["licence_state"] = state["label"], state["kind"]
            if state["kind"] in ("renewing", "expired"):
                data[state["kind"]] += 1
    # "licensed" = licences that are valid and need nothing: renewing and expired are counted apart
    data["licensed"] = max(0, data.get("licensed", 0) - data["renewing"] - data["expired"])
    data["rows"].sort(key=lambda r: {"expired": 0, "renewing": 1}.get(r.get("licence_state"), 2))
    for row in data["rows"]:
        row["stage"] = _stage(row)
    total = len(data["rows"])
    counts = {key: sum(1 for r in data["rows"] if r["stage"] == key) for key, _label in STAGES}
    data["stages"] = [{"key": key, "label": label, "n": counts[key], "pct": _pct(counts[key], total)}
                      for i, (key, label) in enumerate(STAGES) if counts[key] or i < 3]
    data["licensed_pct"] = _pct(counts["licensed"], total)
    data["plan"] = usage(org)
    data["unlimited"] = plan_limits.summary(org)["students_limit"] is None  # Advanced
    return data


def licence_state(user: AIDLUser, org: Organization) -> dict | None:
    """A licence holder's place in the 3-month renewal (api/licence_renewal.py), for the Team page:
    {"kind": "valid" | "renewing" | "expired", "label": ...}; None without a licence. Renewing students
    answer the "🔄 Renew" policy questions in Classwork (learners.py); their reminders go out by themselves."""
    if not user.licence_issued:
        return None
    from django.utils import timezone

    from api import aup_store, licence_renewal

    expires = user.licence_expires_at
    if expires is not None and expires < timezone.now():
        return {"kind": "expired", "label": f"⛔ Licence expired · {expires:%d %b %Y}"}
    left = len(aup_store.pending_points(user, org))
    if left and licence_renewal.needs_renewal(user, org):
        total = len(aup_store.required_points(org))
        return {"kind": "renewing", "label": f"🔄 Renewing · {left} of {total} card{'' if total == 1 else 's'} "
                                             f"left · due {expires:%d %b %Y}"}
    return {"kind": "valid", "label": "🪪 Licensed" + (f" · valid until {expires:%d %b %Y}" if expires else "")}


def _person(org: Organization, user_id: str) -> AIDLUser | None:
    return AIDLUser.objects.filter(pk=user_id, organization_id=str(org.pk), is_active=True).first() if user_id else None


# --- admins ---

def admins(org: Organization, user: AIDLUser) -> dict:
    master = admin_perms.is_master(org, user)
    rows = []
    for a in AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True
                                     ).order_by("full_name"):
        is_master = admin_perms.is_master(org, a)
        rows.append({"person": a, "master": is_master, "me": a.pk == user.pk,
                     "labels": [admin_perms.MASTER_LABEL] if is_master else admin_perms.labels(a),
                     "perms": {k: bool(getattr(a, f, False)) for k, f, _l, _d in admin_perms.PERMS}})
    allowed = admin_perms.grantable(org, user)
    return {
        "rows": rows,
        "candidates": list(licensing.learners(org).order_by("full_name")),
        "perms": [{"key": k, "label": l, "desc": d, "allowed": k in allowed} for k, _f, l, d in admin_perms.PERMS],
        "seat_limit": _teacher_limit_label(org), "is_master": master,
        "full": not plan_limits.can_add_teacher(org),
    }


def add_admin(org: Organization, by: AIDLUser, user_id: str, chosen: list[str]) -> str:
    if not admin_perms.has(org, by, "manage_admins"):
        return "Only the master admin, or admins allowed to manage admins, can add admins."
    target = _person(org, user_id)
    if target is None:
        return "Pick someone from your programme."
    if target.role == AIDLUser.Role.ADMIN:
        return f"{target.full_name or target.email} is already an admin."
    if not plan_limits.can_add_teacher(org):
        return (f"Your plan allows {_teacher_limit_label(org)} teachers (admins). "
                "Remove an admin first, or upgrade your plan.")
    target.role = AIDLUser.Role.ADMIN
    for field in admin_perms.FIELDS:
        setattr(target, field, False)
    admin_perms.apply(target, chosen, admin_perms.grantable(org, by))
    target.save(update_fields=["role", *admin_perms.FIELDS, "updated_at"])
    _forget_primary(org)
    return f"{target.full_name or target.email} is now an AIDL admin."


def set_permissions(org: Organization, by: AIDLUser, user_id: str, chosen: list[str]) -> str:
    if not admin_perms.has(org, by, "manage_admins"):
        return "Only the master admin, or admins allowed to manage admins, can change permissions."
    target = _person(org, user_id)
    if target is None or target.role != AIDLUser.Role.ADMIN:
        return "That person isn't an admin."
    if admin_perms.is_master(org, target):
        return "The master admin always has every permission."
    admin_perms.apply(target, chosen, admin_perms.grantable(org, by))
    target.save(update_fields=[*admin_perms.FIELDS, "updated_at"])
    return f"Permissions for {target.full_name or target.email} saved."


def remove_admin(org: Organization, by: AIDLUser, user_id: str) -> str:
    if not admin_perms.has(org, by, "manage_admins"):
        return "Only the master admin, or admins allowed to manage admins, can remove admins."
    target = _person(org, user_id)
    if target is None or target.role != AIDLUser.Role.ADMIN:
        return "That person isn't an admin any more."
    if admin_perms.is_master(org, target):
        return "The master admin can't be removed."
    if target.pk == by.pk:
        return "You can't remove yourself. Ask another admin."
    name = target.full_name or target.email
    target.role = AIDLUser.Role.LEARNER
    for field in admin_perms.FIELDS:
        setattr(target, field, False)
    target.save(update_fields=["role", *admin_perms.FIELDS, "updated_at"])
    _forget_primary(org)
    # Now a learner, so they need a seat.
    if target.slack_left_at is None and seat_holders(org).count() > user_limit(org):
        target.slack_left_at = timezone.now()
        target.save(update_fields=["slack_left_at", "updated_at"])
        return f"{name} is no longer an admin. Your plan has no free seat, so they're not in the programme either."
    return f"{name} is no longer an admin. They're now a learner and use one of your plan's seats."
