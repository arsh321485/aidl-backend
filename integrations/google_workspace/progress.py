"""The Google Workspace Admin Center's "Your team" list: everyone the admin
invited or who joined, where each person is, and reminders.

    rows(org)            one dict per person, newest problems first
    remind(org, key)     re-send that person's current email (invite or step)
    remind_all(org)      everyone who hasn't finished and wasn't reminded lately

A person is reminded at most once per REMIND_EVERY, so a busy admin can't
flood anyone's inbox. Reminder emails are the same emails as before (mail.py).
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from api.models import AIDLUser, Organization

from . import mail
from .models import WorkspaceInvite, WorkspaceMember

REMIND_EVERY = timedelta(hours=24)

# step (mail.step_of) -> (label, tone). Tones: "ok" licensed, "go" in progress (or renewing), "" waiting,
# "bad" licence expired (_licence_status).
STEP_LABELS = {
    "welcome": ("Hasn't opened the Welcome email", ""),
    "policy": ("Reading the AI policy", "go"),
    "traffic_light": ("On the Traffic Light Check", "go"),
    "highway_code": ("On the Highway Code", "go"),
    "avatar": ("Making their licence avatar", "go"),
    "licence": ("Licensed", "ok"),
}


def _recent(when) -> bool:
    return bool(when) and timezone.now() - when < REMIND_EVERY


def _licence_status(user: AIDLUser, org: Organization) -> dict:
    """A licence holder's row: valid (with the date it runs to), renewing (the 3-month renewal,
    api/licence_renewal.py: cards left and the due date) or expired. Renewal reminders go out by
    themselves (the daily job), so these rows have no Remind button."""
    from api import aup_store, licence_renewal

    expires = user.licence_expires_at
    if expires is not None and expires < timezone.now():
        return {"status": f"Licence expired · {expires:%d %b %Y}", "tone": "bad", "order": 0, "licence": "expired"}
    left = len(aup_store.pending_points(user, org))
    if left and licence_renewal.needs_renewal(user, org):
        again = licence_renewal._again(org)  # noqa: SLF001  (a school: three cards)
        total = len(again) or len(aup_store.required_points(org))
        return {"status": f"🔄 Renewing · {left} of {total} card{'' if total == 1 else 's'} left · "
                          f"due {expires:%d %b %Y}", "tone": "go", "order": 1, "licence": "renewing"}
    issued = f" · {user.licence_issued_at:%d %b %Y}" if user.licence_issued_at else ""
    until = f" · valid until {expires:%d %b %Y}" if expires else ""
    return {"status": f"Licensed{issued}{until}", "tone": "ok", "order": 3}


def _member_row(user: AIDLUser, org: Organization, started: bool, sent: dict) -> dict:
    row = {"key": f"u:{user.pk}", "name": user.full_name or user.email, "email": user.email,
           "can_remind": False, "reminded": False}
    if user.licence_issued:
        return {**row, **_licence_status(user, org)}
    if not started:
        return {**row, "status": "Joined · waiting for you to start", "tone": "", "order": 2}
    step = mail.step_of(user, org)
    if not step:
        return {**row, "status": "Waiting for the next card to be approved", "tone": "", "order": 1}
    label, tone = STEP_LABELS[step]
    if step == "policy":
        from api import aup_store

        left = len(aup_store.pending_points(user, org))
        label += f" · {left} point{'' if left == 1 else 's'} left"
    if user.avatar_data:
        label += " · provisional licence"
    member = sent.get(str(user.pk))
    reminded = _recent(member.reminded_at) if member else False
    return {**row, "status": label, "tone": tone, "order": 0, "step": step,
            "can_remind": not reminded, "reminded": reminded}


def rows(org: Organization) -> list[dict]:
    from api import admin_setup, editions
    from api.licensing import learners

    started, noun = admin_setup.started(org), editions.noun(org)
    people = list(learners(org))
    sent = {m.user_id: m for m in WorkspaceMember.objects.filter(user_id__in=[str(p.pk) for p in people])}
    out = [_member_row(p, org, started, sent) for p in people]
    joined = {p.email.lower() for p in people} | {  # admins aren't learners but did join
        e.lower() for e in AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN)
        .values_list("email", flat=True)}
    for inv in WorkspaceInvite.objects.filter(organization_id=str(org.pk)).order_by("-invited_at"):
        if inv.email.lower() in joined:
            continue
        out.append({"key": f"i:{inv.pk}", "name": inv.email, "email": inv.email,
                    "status": f"Invited {inv.invited_at.strftime('%d %b')} · hasn't joined"
                              + (f" · 🌍 outside the {noun}" if inv.outside else ""), "tone": "", "order": 0,
                    "can_remind": not _recent(inv.reminded_at or inv.invited_at),
                    "reminded": _recent(inv.reminded_at)})
    out.sort(key=lambda r: (r["order"], r["name"].lower()))
    return out


def place(org: Organization, person: AIDLUser) -> str:
    """Where someone works: "Nurse · Surgery · Night shift" in a hospital, the department in a company."""
    from api import editions, programme

    if not editions.has_jobs(org):
        return person.department
    shift = dict(programme.shifts_of(org))[programme.shift_of(org, person)]
    return " · ".join(x for x in (person.job or "No job yet", person.department, shift) if x)


def by_group(org: Organization) -> list[dict]:
    """A hospital's or school's valid licences by staff group (clinical or teaching first): [{"name", "people", "licensed"}], like
    programme.by_department. [] in a company."""
    from api import editions
    from api.licensing import learners, licence_status

    if not editions.has_jobs(org):
        return []
    clinical, names = dict(editions.jobs(org)), editions.content(org)["staff"]["groups"]
    rows = {name: {"name": name, "people": 0, "licensed": 0} for name in [*names, "No job yet"]}
    for person in learners(org):
        row = rows[names[0 if clinical[person.job] else 1] if person.job in clinical else "No job yet"]
        row["people"] += 1
        row["licensed"] += licence_status(person) == "ACTIVE"
    return [r for r in rows.values() if r["people"]]


def summary(table: list[dict]) -> dict:
    return {
        "licensed": sum(1 for r in table if r["tone"] == "ok"),
        "in_progress": sum(1 for r in table if r["key"].startswith("u:") and r["tone"] != "ok"
                           and not r.get("licence")),
        "renewing": sum(1 for r in table if r.get("licence") == "renewing"),
        "expired": sum(1 for r in table if r.get("licence") == "expired"),
        "invited": sum(1 for r in table if r["key"].startswith("i:")),
        "remindable": sum(1 for r in table if r["can_remind"]),
    }


def remind(org: Organization, key: str, admin: AIDLUser) -> bool:
    """Re-send one person's current email. True = sent (False for an unknown key)."""
    from django.core.exceptions import ValidationError

    try:
        return _remind(org, key, admin)
    except (ValidationError, ValueError, TypeError):  # a made-up id (not a database id)
        return False


def _remind(org: Organization, key: str, admin: AIDLUser) -> bool:
    now = timezone.now()
    kind, _, ident = key.partition(":")
    if kind == "i":
        inv = WorkspaceInvite.objects.filter(pk=ident, organization_id=str(org.pk)).first() if ident else None
        if inv is None or _recent(inv.reminded_at or inv.invited_at):
            return False
        if not mail.invite(inv.email, admin, org, outside=inv.outside):
            return False
        inv.reminded_at = now
        inv.save(update_fields=["reminded_at"])
        return True
    if kind != "u" or not ident:
        return False
    from api.licensing import learners

    user = learners(org).filter(pk=ident).first()
    step = mail.step_of(user, org) if user else ""
    if not step or step == "licence":
        return False
    row, _ = WorkspaceMember.objects.get_or_create(user_id=str(user.pk), defaults={"organization_id": str(org.pk)})
    if _recent(row.reminded_at):
        return False
    if not mail.learner_step(user, org, step):
        return False
    row.reminded_at, row.last_step, row.last_sent_at = now, step, now
    row.save(update_fields=["reminded_at", "last_step", "last_sent_at", "updated_at"])
    return True


def remind_all(org: Organization, admin: AIDLUser) -> int:
    return sum(1 for r in rows(org) if r["can_remind"] and remind(org, r["key"], admin))


def record_invite(org: Organization, email: str, admin: AIDLUser, outside: bool = False) -> None:
    now = timezone.now()
    inv = WorkspaceInvite.objects.filter(organization_id=str(org.pk), email__iexact=email).first()
    if inv:
        inv.invited_at, inv.reminded_at, inv.invited_by_id = now, None, str(admin.pk)
        inv.outside = inv.outside or outside
        inv.save(update_fields=["invited_at", "reminded_at", "invited_by_id", "outside"])
    else:
        WorkspaceInvite.objects.create(organization_id=str(org.pk), email=email.lower(),
                                       invited_by_id=str(admin.pk), invited_at=now, outside=outside)


def outside_invite(email: str) -> WorkspaceInvite | None:
    """The latest invite an admin sent this exact address from outside their domain, if any."""
    if not email:
        return None
    return (WorkspaceInvite.objects.filter(email__iexact=email.strip(), outside=True)
            .order_by("-invited_at").first())


def member(org: Organization, key: str) -> AIDLUser | None:
    """The person behind a row's key ("u:<id>"), if they are in this team."""
    from django.core.exceptions import ValidationError

    from api.licensing import learners

    kind, _, ident = (key or "").partition(":")
    if kind != "u" or not ident:
        return None
    try:
        return learners(org).filter(pk=ident).first()
    except (ValidationError, ValueError, TypeError):  # a made-up id
        return None


STAGES = (("invited", "Invited, not joined yet"), ("new", "Not started"), ("avatar", "Creating their licence"),
          ("rules", "Traffic Light and Highway Code"), ("policy", "Policy cards"), ("valid", "Valid licence"),
          ("renewing", "Renewing their licence"), ("expired", "Licence expired"))


def stage(row: dict) -> str:
    """Which of STAGES a row belongs to."""
    if row["key"].startswith("i:"):
        return "invited"
    if row.get("licence"):
        return row["licence"]
    if row["tone"] == "ok":
        return "valid"
    return {"avatar": "avatar", "traffic_light": "rules", "highway_code": "rules", "policy": "policy"}.get(
        row.get("step", ""), "new")


def agreed(org: Organization) -> list[dict]:
    """How many of the team agreed to each card, as it is now: [{n (0 = not a policy card), title, agreed, of}].
    (policy_cards.agreed_counts only counts people who came through Slack or Teams.)"""
    from api import aup_store, card_approval, editions, policy_cards
    from api.licensing import ACK_VERSION, item_version, learners
    from api.models import Acknowledgement

    job_of = {str(pk): job for pk, job in learners(org).values_list("pk", "job")}
    ids = list(job_of)
    mine = {job: editions.points_of(org, job) for job in set(job_of.values())}  # None = every card
    items = [(0, "traffic_light", "Traffic Light Check", item_version(org, "traffic_light")),
             (0, "highway_code", "The Highway Code", ACK_VERSION)]
    items = [x for x in items if card_approval.is_approved(org, x[1])]
    items += [(n, aup_store.point_item(n), policy_cards.short(org, n), version)
              for n, version in sorted(aup_store.required_points(org).items())]
    done: dict[tuple[str, str], set] = {}
    for uid, item, version in Acknowledgement.objects.filter(
            organization_id=str(org.pk), user_id__in=ids).values_list("user_id", "item", "version"):
        done.setdefault((item, version), set()).add(uid)
    return [{"n": n, "title": title, "agreed": len(done.get((item, version), ())),
             "of": sum(1 for job in job_of.values() if not n or mine[job] is None or n in mine[job])}
            for n, item, title, version in items]
