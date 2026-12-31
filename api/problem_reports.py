"""Report a problem: something went wrong with AI. The employee sees what to do now, then says what happened in one
tap. No free text, so nobody types private details. Admins are told at once (Slack DM, Teams email) and close it."""

from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import AIDLUser, Organization, ProblemReport

_COMPANY = (("data", "lock", "Private data went into the wrong tool"),
            ("wrong", "search", "AI gave a wrong or harmful answer"),
            ("agent", "robot", "An AI agent did something it should not"),
            ("fake", "hook", "A suspicious call or message"),
            ("other", "help", "Something else"))
_HOSPITAL = (("data", "lock", "Patient or staff data went into the wrong tool"),
             ("wrong", "pill", "AI gave wrong or unsafe advice"),
             ("note", "mic", "An AI note or letter is wrong"),
             ("fake", "hook", "A suspicious call or message"),
             ("other", "help", "Something else"))
_SAME_TAP = timedelta(minutes=2)  # a double tap, or Slack sending the press again


def _hospital(org: Organization | None) -> bool:
    return org is not None and org.sector == "hospital"


def _school(org: Organization | None) -> dict | None:
    """A school's own words, or None."""
    from . import editions

    return editions.school()["words"] if editions.is_school(org) else None


def KINDS(org: Organization | None) -> list[tuple[str, str, str]]:  # noqa: N802 — the agreed name
    """[(key, icon, text)]: what happened."""
    if _school(org):
        return [tuple(k[:3]) for k in _school(org)["what"]]
    return list(_HOSPITAL if _hospital(org) else _COMPANY)


def kind_text(org: Organization | None, kind: str) -> str:
    texts = {k: text for k, _icon, text in KINDS(org)}
    return texts.get(kind, texts["other"])


def no_details(org: Organization | None) -> str:
    return f"One tap. Do not type any {'patient' if _hospital(org) else 'student' if _school(org) else 'private'} details."


def contact(org: Organization | None) -> dict | None:
    """{"name", "email"} from the approved "Report a problem" policy card, or None."""
    from . import policy_cards

    find = getattr(policy_cards, "contact", None)
    return find(org) if find is not None and org is not None else None


def steps(org: Organization | None) -> list[tuple[str, str, str]]:
    """[(icon, title, text)]: what to do now, in order."""
    c = contact(org)
    who = f"{c['name']}, {c['email']}" if c else "your manager"
    first = ([("pulse", "Make the patient safe first.", "If anyone is in danger, call for help in the usual way.")]
             if _hospital(org) else [tuple(_school(org)["safe"])] if _school(org) else [])
    return first + [("hand", "Stop using the tool.", ""),
                    ("chat", "Keep the chat.", "It shows what happened. Do not delete it."),
                    ("person", f"Tell {who}.", "Do it now, even if you are not sure.")]


def after(org: Organization | None) -> str:
    """What the person reads once it is reported."""
    c = contact(org)
    return "Your AIDL admin can see it now. " + (f"Contact {c['name']} yourself as well, so nothing waits." if c
                                                 else "Please tell your manager too.")


def report(org: Organization, member: AIDLUser, kind: str) -> ProblemReport:
    """Record it and tell the admins. Raises ValueError for a kind that isn't on the list."""
    from .slack_modals import in_background

    if kind not in {k for k, _icon, _text in KINDS(org)}:
        raise ValueError("Choose what happened from the list.")
    row = ProblemReport.objects.filter(organization_id=str(org.pk), user_id=str(member.pk), kind=kind,
                                       closed_at__isnull=True, created_at__gte=timezone.now() - _SAME_TAP).first()
    if row is not None:
        return row
    row = ProblemReport.objects.create(organization_id=str(org.pk), user_id=str(member.pk), kind=kind)
    in_background(_tell_admins, org, member, kind)
    return row


def _tell_admins(org: Organization, member: AIDLUser, kind: str) -> None:
    from . import slack_client
    from .teams_channel import email, is_teams

    name = member.full_name or member.email
    where = f" ({member.department})" if member.department else ""
    text = f"*{name}*{where} reported a problem: {kind_text(org, kind)}."
    for admin in AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True):
        if is_teams(org):
            email(admin, "AIDL: a problem was reported", text, "admin/")
        elif org.slack_bot_token and admin.microsoft_id.startswith("slack:"):
            slack_client.send_dm(slack_client.bot_token(org), org, admin.microsoft_id.split(":")[-1],
                                 text=f"AIDL: {name} reported a problem",
                                 blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": f"🔔 {text}"}}])


def open_reports(org: Organization, department: str = "") -> list[ProblemReport]:
    """Not dealt with yet, newest first; with a department, only its people's (for its lead)."""
    rows = ProblemReport.objects.filter(organization_id=str(org.pk), closed_at__isnull=True)
    if department:
        rows = rows.filter(user_id__in=[str(pk) for pk in AIDLUser.objects.filter(
            organization_id=str(org.pk), department=department).values_list("pk", flat=True)])
    return list(rows)


def close(org: Organization, admin: AIDLUser, report_id) -> bool:
    """Mark as dealt with. An admin closes any report, a department lead those of their own department."""
    if not admin.is_active or str(admin.organization_id) != str(org.pk):
        return False
    try:
        row = ProblemReport.objects.filter(pk=report_id, organization_id=str(org.pk), closed_at__isnull=True).first()
    except (TypeError, ValueError, ValidationError):  # not an id
        return False
    if row is None:
        return False
    if admin.role != AIDLUser.Role.ADMIN and not (
            admin.leads_department and admin.department and not admin.slack_left_at
            and AIDLUser.objects.filter(pk=row.user_id, department=admin.department).exists()):
        return False
    return bool(ProblemReport.objects.filter(pk=row.pk, closed_at__isnull=True).update(
        closed_at=timezone.now(), closed_by_id=str(admin.pk)))
