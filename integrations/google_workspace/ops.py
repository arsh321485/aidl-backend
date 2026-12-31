"""What the admin's and the learner's buttons do, shared by the AIDL web page
(views.py) and the Gmail side panel (addon.py). Each returns a notice to show."""

from __future__ import annotations

import json
import re

from api.models import AIDLUser, Organization
from integrations.moodle import flow

from . import mail, progress

MAX_INVITES = 200


def one_step(ctx: dict) -> dict:
    """Show one step at a time: Traffic Light Check, Highway Code, then the policy cards (the order of
    api.employee_flow.stage; flow.learner_context gives the policy cards from the start). Used by the web
    page and the Gmail side panel."""
    if ctx.get("stage") in flow.ONBOARDING and ctx.get("policy"):
        ctx["policy"] = []
    return ctx


def renewal(user: AIDLUser, org: Organization, ctx: dict) -> dict | None:
    """The 3-month renewal (api/licence_renewal.py) is under way: a licence holder has the policy cards to
    agree to again. {"due": "23 December 2026", "expired": bool} for the banner on the web page and in the
    Gmail side panel, so they know why the cards are back; None otherwise (e.g. a new card for everyone)."""
    if not (user.licence_issued and ctx.get("policy") and user.licence_expires_at):
        return None
    from django.utils import timezone

    from api import licence_renewal

    if not licence_renewal.needs_renewal(user, org):
        return None
    return {"due": f"{user.licence_expires_at:%d %B %Y}", "expired": user.licence_expires_at < timezone.now()}


def learner(user: AIDLUser, org: Organization, post) -> str:
    """A learner's button (Let's go, I agree, Got it ...): the step, then their next email."""
    notice = flow.learner_action(user, org, post)
    user.refresh_from_db()
    if mail.send_next(user, org):
        notice = notice or "✅ Done. Your next step is in your Gmail."
    return notice


def agree_all(user: AIDLUser, org: Organization, cards: str) -> str:
    """ "I agree to all": every policy card that was on screen, as if each "I agree" was pressed.

    `cards` is JSON [[n, version], ...]. A card whose version changed since is skipped
    (the learner must read the new one), then one "next step" email, not one per card."""
    try:
        shown = [(str(n), str(v)) for n, v in json.loads(cards or "[]")]
    except (ValueError, TypeError):
        shown = []
    agreed, skipped = 0, 0
    for n, version in shown:
        problem = flow.learner_action(user, org, {"action": "agree", "n": n, "version": version})
        if problem:
            skipped += 1
        else:
            agreed += 1
    user.refresh_from_db()
    mail.send_next(user, org)
    if not agreed:
        return "Nothing to agree to. Please press Refresh." if not skipped else \
            "These cards were updated while you were reading. Please read the new versions."
    notice = f"✅ You agreed to {agreed} policy card{'' if agreed == 1 else 's'}."
    if skipped:
        notice += f" {skipped} changed while you were reading: please read and agree to {'it' if skipped == 1 else 'them'}."
    return notice


def before_start(org: Organization) -> str:
    """What a school must do before its programme starts, besides approving its cards; "" when nothing is left."""
    from api import editions, school, trial

    if not editions.is_school(org):
        return ""
    return school.details_missing(org) or ("Order the School plan first." if trial.is_trial(org) else "")


def setup(user: AIDLUser, org: Organization, post) -> str:
    """An admin's setup button (approve a starter card / start the programme)."""
    from api import admin_setup
    from api.licensing import learners

    was_started = admin_setup.started(org)
    if post.get("action") == "start" and not was_started:
        waiting = before_start(org)
        if waiting:
            return waiting
    notice = flow.teacher_action(user, org, post)
    if not was_started and admin_setup.started(org):
        from api import trial

        if trial.is_trial(org):
            trial.start(org)  # the 7-day Trial starts the day the programme does, as in Slack and Teams
        mail.started(user, org)
        for person in learners(org):
            mail.send_next(person, org)  # their Welcome email
    return notice


def invite(user: AIDLUser, org: Organization, text: str, outside: bool = False) -> str:
    """The admin's "Invite your team": one email per colleague.

    Normally same company domain only. `outside`: the admin's separate "Someone outside @domain"
    box, for the few people who must take part without a company address (a contractor, a
    personal Gmail). Only those exact addresses can then join (accounts.sign_in)."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    if user.role != AIDLUser.Role.ADMIN:
        return "Only your AIDL admins can invite people."
    domain = user.email.rsplit("@", 1)[-1].lower()
    emails, skipped, taken = [], [], []
    for raw in re.split(r"[\s,;]+", text or ""):
        email = raw.strip().strip("<>").lower()
        if not email:
            continue
        try:
            validate_email(email)
        except ValidationError:
            skipped.append(email)
            continue
        if email.rsplit("@", 1)[-1] != domain and not outside:
            skipped.append(email)
        elif outside and _in_another_org(email, org):
            taken.append(email)
        elif email not in emails and email != user.email.lower():
            emails.append(email)
    sent = 0
    for email in emails[:MAX_INVITES]:
        away = email.rsplit("@", 1)[-1] != domain  # a same-domain address in the outside box is a normal invite
        if mail.invite(email, user, org, outside=away):
            progress.record_invite(org, email, user, outside=away)
            sent += 1
    if outside:
        noun = "person" if sent == 1 else "people"
    else:
        noun = "colleague" if sent == 1 else "colleagues"
    notice = f"✉️ Invited {sent} {noun} by email."
    if skipped:
        notice += (f" Skipped {len(skipped)}: not valid email addresses." if outside else
                   f" Skipped {len(skipped)}: only @{domain} addresses here. "
                   "Use “Someone outside” to add others.")
    if taken:
        notice += f" Skipped {len(taken)}: already in another company's AIDL."
    return notice


def _in_another_org(email: str, org: Organization) -> bool:
    from .accounts import CLASSROOM_ID_PREFIX  # Google Classroom is a separate space: its accounts don't count

    other = (AIDLUser.objects.filter(email__iexact=email).exclude(organization_id="")
             .exclude(microsoft_id__startswith=CLASSROOM_ID_PREFIX).first())
    return other is not None and other.organization_id != str(org.pk)


def remind(user: AIDLUser, org: Organization, who: str) -> str:
    """The Admin Center's "Remind" (one person) and "Remind everyone who hasn't finished"."""
    if user.role != AIDLUser.Role.ADMIN:
        return "Only your AIDL admins can send reminders."
    if who == "all":
        sent = progress.remind_all(org, user)
        return (f"🔔 Reminded {sent} {'person' if sent == 1 else 'people'} by email." if sent
                else "Nobody to remind right now. Each person can be reminded once a day.")
    return ("🔔 Reminder sent." if progress.remind(org, who, user)
            else "Couldn't send that reminder. Each person can be reminded once a day.")


def lights(user: AIDLUser, org: Organization, values: dict, send: bool) -> tuple[str, bool]:
    """The admin's own data types on the Traffic Light Check: saved as a draft, or (send) approved. (notice, saved)."""
    from api import admin_setup, card_approval, traffic_lights
    from api.licensing import learners

    if user.role != AIDLUser.Role.ADMIN:
        return "Only your AIDL admins can change this card.", False
    was, old = card_approval.is_approved(org, "traffic_light"), traffic_lights.version(org)
    try:
        traffic_lights.save_draft(org, values)
        if not send:
            return "", True
        if was and not traffic_lights.is_edited(org):
            return "Nothing changed. Your team keeps the card it has.", True
        traffic_lights.approve(org, user)
    except ValueError as exc:
        return str(exc), False
    if admin_setup.started(org) and (not was or traffic_lights.version(org) != old):
        for person in learners(org).filter(licence_issued=False):
            mail.send_next(person, org)  # people with a licence read it the next time they open AIDL
    return ("✅ The new Traffic Light Check is approved." if was else "✅ Traffic Light Check approved."), True


def set_person(user: AIDLUser, org: Organization, who: str, form: dict) -> str:
    """The admin saved where someone works: department and, in a hospital or school, job and shift ("" = none; one that isn't in
    the form stays). Starts with ✅ when saved."""
    from api import editions, programme

    person = progress.member(org, who)
    if person is None:
        return "That person isn't in your team any more."
    fields = ("department", "job", "shift") if editions.has_jobs(org) else ("department",)
    try:
        programme.set_person(org, user, person, **{k: form[k] for k in fields if k in form})
    except ValueError as exc:
        return str(exc)
    return f"✅ Saved. {person.full_name or person.email}: {progress.place(org, person) or 'no department'}."
