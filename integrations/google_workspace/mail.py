"""AIDL for Google Workspace lives in Gmail: the admin's Admin Center and every
employee's steps arrive as emails. Each button opens just that step in AIDL,
already signed in (links.py), and the next email follows.

    admin_center()   the admin, right after sign-up: the setup steps
    started()        the admin, when the programme starts: invite the team
    invite()         a colleague the admin invited: join with Google
    learner_step()   an employee: Welcome (with the avatar), Traffic Light Check, Highway
                     Code, the AI policy, licence (one email per step)

Sent with Django's email settings (SendGrid / SMTP, api/sendgrid_backend.py).
Without them (local), emails are printed in the server console instead.
Sending never breaks a page: failures are logged and the function returns False.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse

from api import editions
from api.models import AIDLUser, Organization

from . import links

logger = logging.getLogger(__name__)

TEMPLATE = "google_workspace/email/message.html"


def gmail_url(email: str = "") -> str:
    """Gmail, in the right Google account when someone is signed in to several."""
    return f"https://mail.google.com/mail/u/?authuser={email}" if email else "https://mail.google.com/mail/"


PANEL_HINT = "👉 Click the AIDL icon in the side panel on the right of this email."
JOIN_HINT = "👉 Click the AIDL icon in the side panel on the right of this email to join."


def _has_panel(email: str) -> bool:
    """Will this person see AIDL in their Gmail side panel? Not someone the admin added from outside
    the company's domain: the add-on is installed for the company's own Google accounts."""
    from .addon_auth import enabled
    from .progress import outside_invite

    return enabled() and outside_invite(email) is None


def _open(user: AIDLUser, label: str, path: str = "") -> dict:
    """What the email asks for. With the Gmail side panel switched on (addon_auth), no button:
    the reader is already in Gmail, so AIDL is one click away in the side panel. A small web link
    stays for anyone who doesn't see the icon yet. Without the panel: a button to the AIDL page."""
    web = links.link(user, path)
    if not _has_panel(user.email):
        return {"button": (label, web)}
    return {"hint": PANEL_HINT, "fallback": ("Don't see the AIDL icon? Open it in your browser", web)}


def _name(org: Organization) -> str:
    """The company name for an email's text. Workspace companies are often named after their domain
    (e.g. "acme.com"), which Gmail turns into a link to a website that may not exist; a zero-width
    space after each dot keeps it plain text without changing how it looks."""
    return (org.name or "").replace(".", ".​")


def _first(user: AIDLUser) -> str:
    return (user.first_name or user.full_name or "there").split()[0]


def _text(subject: str, ctx: dict) -> str:
    """The plain-text version (some mail apps show only this), with the button's link written out."""
    lines = [subject, ""]
    if ctx.get("first"):
        lines += [f"Hi {ctx['first']},", ""]
    lines += [ctx.get("intro", ""), ""]
    for i, step in enumerate(ctx.get("steps") or [], 1):
        lines.append(f"{'[done]' if step['done'] else f'{i}.'} {step['title']}: {step['text']}")
    if ctx.get("steps"):
        lines.append("")
    if ctx.get("button"):
        lines += [f"{ctx['button'][0]}: {ctx['button'][1]}", ""]
    if ctx.get("hint"):
        lines += [ctx["hint"], ""]
    if ctx.get("fallback"):
        lines += [f"{ctx['fallback'][0]}: {ctx['fallback'][1]}", ""]
    if ctx.get("small"):
        lines.append(ctx["small"])
    return "\n".join(lines).strip() + "\n"


def _send(to: str, subject: str, ctx: dict) -> bool:
    if not to:
        return False
    org = ctx.get("org")
    heading = subject.replace(org.name, _name(org)) if org is not None and org.name else subject
    html = render_to_string(TEMPLATE, {"subject": heading, **ctx})
    msg = EmailMultiAlternatives(subject, _text(subject, ctx), settings.DEFAULT_FROM_EMAIL, [to])
    msg.attach_alternative(html, "text/html")
    try:
        msg.send()
    except Exception as exc:  # noqa: BLE001  (a page must never fail over an email)
        logger.warning("google workspace email %r to %s not sent: %s", subject, to, exc)
        return False
    return True


def _send_with_file(to: str, subject: str, ctx: dict, filename: str, data: bytes, mimetype: str) -> bool:
    """Like _send, with one file attached. The shared SendGrid backend (api/sendgrid_backend.py)
    drops attachments, so with SendGrid on, this posts to SendGrid's API itself (same key, same
    sender); with SMTP or the console backend, Django attaches the file as usual."""
    import base64

    import requests

    if not to:
        return False
    org = ctx.get("org")
    heading = subject.replace(org.name, _name(org)) if org is not None and org.name else subject
    html = render_to_string(TEMPLATE, {"subject": heading, **ctx})
    text = _text(subject, ctx)
    try:
        if settings.EMAIL_BACKEND == "api.sendgrid_backend.SendGridBackend":
            from api.sendgrid_backend import SEND_URL, _address

            resp = requests.post(SEND_URL, timeout=settings.EMAIL_TIMEOUT, headers={
                "Authorization": f"Bearer {settings.SENDGRID_API_KEY}"}, json={
                "personalizations": [{"to": [{"email": to}]}],
                "from": _address(settings.DEFAULT_FROM_EMAIL),
                "subject": subject,
                "content": [{"type": "text/plain", "value": text}, {"type": "text/html", "value": html}],
                "attachments": [{"content": base64.b64encode(data).decode(), "filename": filename,
                                 "type": mimetype, "disposition": "attachment"}],
            })
            if resp.status_code >= 300:
                raise RuntimeError(f"SendGrid {resp.status_code}: {resp.text[:300]}")
        else:
            msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to])
            msg.attach_alternative(html, "text/html")
            msg.attach(filename, data, mimetype)
            msg.send()
    except Exception as exc:  # noqa: BLE001  (a panel button must never fail over an email)
        logger.warning("google workspace email %r to %s not sent: %s", subject, to, exc)
        return False
    return True


def licence_file(user: AIDLUser, org: Organization) -> bool:
    """The panel's Download button: a Gmail side-panel button can only open a link, and a tab
    opened from the panel isn't allowed to download a file. So the licence comes to the person's
    own inbox as an attachment, where Gmail's own download button works."""
    from api import licence_image

    if not user.licence_issued:
        return False
    try:
        png = licence_image.png_for(user, org)
    except Exception:  # noqa: BLE001
        logger.exception("google workspace: licence file for %s", user.pk)
        return False
    return _send_with_file(user.email, "🪪 Your AI Driving Licence", {
        "first": _first(user), "org": org,
        "intro": "Here's your AI Driving Licence, attached to this email. Download it from the attachment "
                 "below, and share it with pride.",
    }, f"{user.licence_number or 'AIDL-licence'}.png", png, "image/png")


# ---------- admins ----------

def admin_center(user: AIDLUser, org: Organization) -> bool:
    from integrations.moodle import flow

    t = flow.teacher_context(org)
    steps = [{"done": c["status"] == "approved", "title": f"Approve the {c['label']}",
              "text": "A starter card every employee gets. Read it, then approve it."} for c in t["onboarding"]]
    steps.append({"done": t["started"], "title": "Start the programme",
                  "text": "Everyone who joins gets their Welcome email straight away."})
    steps.append({"done": False, "title": "Invite your team",
                  "text": f"AIDL emails each colleague a link to join {_name(org)} with their Google account."})
    return _send(user.email, f"AIDL Admin Center · {org.name}", {
        "first": _first(user), "org": org,
        "intro": f"You're the AIDL admin for {_name(org)}. Everything runs from your Gmail: finish these steps "
                 "and your team gets their AI Driving Licence cards by email.",
        "steps": steps,
        **_open(user, "Open the Admin Center"),
    })


def started(user: AIDLUser, org: Organization) -> bool:
    return _send(user.email, f"🚀 AIDL is running at {org.name}", {
        "first": _first(user), "org": org,
        "intro": "The programme has started. Invite your team: each person gets a Welcome email, then their "
                 "cards one step at a time, and their licence when they finish.",
        **_open(user, "Invite your team", reverse("google-workspace-home") + "#invite"),
    })


def invite(email: str, admin: AIDLUser, org: Organization, outside: bool = False) -> bool:
    """With the Gmail side panel on, colleagues join by opening AIDL in the panel (it knows their work
    account, addon._person), so the email doesn't send them to a sign-in page. Someone invited from
    outside the company's domain (`outside`) has no AIDL panel: they get a button to join on the web."""
    from .addon_auth import enabled

    join = f"{settings.BACKEND_URL.rstrip('/')}{reverse('google-workspace-join')}"
    if outside:
        how = {"button": ("Join with Google", join),
               "small": f"Sign in with the Google account for {email}. AIDL works in your browser."}
    elif enabled():
        how = {"hint": JOIN_HINT, "fallback": ("Don't see the AIDL icon? Join in your browser", join)}
    else:
        how = {"button": ("Join with Google", join), "small": "Sign in with your work Google account."}
    return _send(email, f"{admin.full_name or 'Your admin'} invited you to AIDL at {org.name}", {
        "first": "", "org": org,
        "intro": f"{_name(org)} uses AIDL, the AI Driving Licence: agree to the {editions.noun(org)}'s AI policy point by point, "
                 "take two short checks and get your licence. It takes about ten minutes"
                 + (", in your browser." if outside else ", all from your Gmail."),
        **how,
    })


# ---------- employees: one email per step ----------

STEPS = {
    "welcome": ("👋 Welcome to your AI Driving Licence",
                "{org} has started its AI Driving Licence programme. Three short steps, about ten minutes, "
                "and your licence arrives here in Gmail.", "Let's go"),
    "policy": ("📜 Your AI policy cards",
               "Read {org}'s AI policy, one short card at a time, and agree to each point.", "Read the policy"),
    "traffic_light": ("🚦 Your Traffic Light Check",
                      "Which AI uses are green, amber or red at {org}? One card and a quick check.",
                      "Open the Traffic Light Check"),
    "highway_code": ("📖 Your Highway Code", "Five everyday rules for using AI at work: AIDL's Highway Code for AI.",
                     "Open the Highway Code"),
    "avatar": ("🎨 One last step: your licence avatar",
               "You've finished every card. Pick your avatar and your licence is ready: it shows up in AIDL "
                "and arrives in your inbox to download.", "Create my avatar"),
    "licence": ("🎉 Your AI Driving Licence", "You're road-ready! Your licence is valid for one year.",
                "See my licence"),
}


def step_of(user: AIDLUser, org: Organization) -> str:
    """Which email the employee needs now (a STEPS key), or "" for none (waiting for the admin)."""
    from api import admin_setup, card_approval
    from api.employee_flow import stage

    if user.role == AIDLUser.Role.ADMIN or not admin_setup.started(org):
        return ""
    if not user.slack_onboarded_at:
        return "welcome"
    if user.licence_issued:
        return "licence" if user.avatar_data else "avatar"
    now = stage(user, org)  # Traffic Light Check, Highway Code, then the policy cards
    if now in ("traffic_light", "highway_code") and not card_approval.is_approved(org, now):
        return ""
    if now == "licence":
        return "" if not user.licence_issued else "licence"
    return now


def learner_step(user: AIDLUser, org: Organization, step: str) -> bool:
    if step not in STEPS:
        return False
    from .addon_auth import enabled

    if step == "licence" and enabled():
        # The licence shows in the side panel, and also arrives once as an attachment to download
        # (a panel button can't save a file). send_next sends it once, after the avatar is made.
        return licence_file(user, org)
    subject, text, button = STEPS[step]
    if editions.is_school(org):
        text = text.replace("AI at work", "AI at school").replace(
            "valid for one year", f"valid until {user.licence_expires_at:%d %B %Y}" if user.licence_expires_at else "valid")
    ctx = {"first": _first(user), "org": org, "intro": text.format(org=_name(org)), **_open(user, button)}
    if step == "licence" and user.licence_number:
        from api import licence_image

        ctx["image"] = licence_image.image_url(user.licence_number)
        ctx["small"] = f"Licence number {user.licence_number}"
    return _send(user.email, subject, ctx)


def send_next(user: AIDLUser, org: Organization) -> bool:
    """Email the employee's current step if they haven't had that email yet. True = sent now."""
    from django.utils import timezone

    from .models import WorkspaceMember

    step = step_of(user, org)
    if not step:
        return False
    row, _ = WorkspaceMember.objects.get_or_create(user_id=str(user.pk), defaults={"organization_id": str(org.pk)})
    if row.last_step == step:
        return False
    if not learner_step(user, org, step):
        return False
    row.last_step, row.last_sent_at, row.organization_id = step, timezone.now(), str(org.pk)
    row.save(update_fields=["last_step", "last_sent_at", "organization_id", "updated_at"])
    return True


def has_email(user: AIDLUser) -> bool:
    """Has the employee had any step email (so Gmail has something to open)?"""
    from .models import WorkspaceMember

    return WorkspaceMember.objects.filter(user_id=str(user.pk)).exclude(last_step="").exists()


def weekly_card(user: AIDLUser, org: Organization, row, reminder: bool = False) -> bool:
    """A weekly plan card (weekly.py) is ready, or (reminder) still not acknowledged after 7 days.
    The card itself is in the email; people with the side panel press Got it there, others (and
    anyone who can't see the icon) with the link, which records it on the AIDL page."""
    from django.urls import reverse

    from api import card_image

    from .weekly import card as card_of

    card = card_of(row.card_no)
    title = card.get("title") or "AIDL card"
    if reminder:
        subject = f"⏰ Reminder: {title}"
        intro = (f"Have you had a look at this week's AIDL card, “{title}”? It takes about 30 seconds. "
                 "This is the only reminder for this card.")
    else:
        subject = f"🃏 New AIDL card: {title}"
        intro = card.get("hook") or "Your new AI awareness card is ready. It takes about 30 seconds."
    ack = links.link(user, f"{reverse('google-workspace-weekly-ack')}?no={row.card_no}")
    ctx = {"first": _first(user), "org": org, "intro": intro,
           "image": card_image.image_url(f"pkg-{row.card_no}", org), "image_alt": title,
           "small": f"Topic: {card['category']}" if card.get("category") else ""}
    if _has_panel(user.email):
        ctx.update(hint="👉 Click the AIDL icon in the side panel on the right and press ✅ Got it.",
                   fallback=("Don't see the AIDL icon? Press Got it here", ack))
    else:
        ctx["button"] = ("✅ Got it", ack)
    return _send(user.email, subject, ctx)


def renewal_reminder(user: AIDLUser, org: Organization, days_left: int) -> bool:
    """The licence is up for its 3-month renewal (api/licence_renewal.py): the employee agrees to
    the company's AI policy cards again, in the side panel (or on the AIDL page)."""
    due = f"{user.licence_expires_at:%d %b %Y}" if user.licence_expires_at else "soon"
    when = "today" if days_left <= 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    subject = f"🔄 Renew your AI Driving Licence by {due}"
    intro = (f"Your AI Driving Licence from {_name(org)} expires {when}. To keep it, read {_name(org)}'s "
             "AI policy cards again and press “I agree” on each one. It only takes a few minutes, "
             "and your licence is renewed for another 3 months.")
    if editions.is_school(org):
        intro = (f"Your AI Driving Licence from {_name(org)} expires {when}. To keep it for this school year, read the AI policy "
                 "cards about student data, safeguarding and reporting again and press “I agree” on each one. It only takes "
                 "a few minutes.")
    ctx = {"first": _first(user), "org": org, "intro": intro, **_open(user, "Renew my licence"),
           "small": "If you don't renew in time, your licence expires."}
    return _send(user.email, subject, ctx)


def record_file(admin: AIDLUser, org: Organization) -> bool:
    """Progress → "Record for an audit": every person and card as a file, sent to the admin who asked (a panel
    button can't save a file)."""
    from api.audit_record import csv_text

    ctx = {"first": _first(admin), "org": org,
           "intro": f"Here's {_name(org)}'s AIDL record, attached to this email: every person and card, with the "
                    "version, the date they agreed and their licence.",
           "small": "It has your colleagues' names and emails, so share it with care."}
    return _send_with_file(admin.email, "📋 Your AIDL record for an audit", ctx, "aidl-record.csv",
                           csv_text(org, viewer=admin).encode("utf-8"), "text/csv")
