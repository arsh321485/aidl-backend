"""AIDL in Gmail's side panel: a Google Workspace add-on (HTTP runtime).

Google POSTs a JSON event to these endpoints and shows the card we answer with:
    POST /api/google-workspace/addon/         the homepage (the AIDL icon in Gmail's side panel)
    POST /api/google-workspace/addon/action/  a card button (parameter "do" says which)

Admins get the Admin Center (approve the starter cards, start, the team with
reminders, invites); employees get their cards (policy, Traffic Light Check,
Highway Code, awareness) and their licence, all as native Google cards. The
buttons do exactly what the AIDL web page's buttons do (ops.py).

Requests are checked with addon_auth.verify (Google-signed tokens). The add-on
deployment (Google Cloud > Workspace Marketplace SDK > HTTP deployments) is
described in addon_deployment.json.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from api.models import AIDLUser, Organization
from integrations.moodle import flow

from . import accounts, links, mail, ops, progress
from .addon_auth import AddonAuthError, AddonUser, endpoint, verify
from .google_auth import GoogleError, GoogleProfile

logger = logging.getLogger(__name__)

TEAM_ROWS = 40  # people listed in the side panel (the CSV has everyone)


# ---------- card pieces (Google Workspace card JSON) ----------

# The card headers' logo: the AIDL disc cropped tight on a transparent background
# (static/google_workspace/aidl-icon.png), inside the card as a data: image so Gmail never has to
# fetch it (a fetch can fail, e.g. behind a free ngrok tunnel). GOOGLE_ADDON_LOGO_URL overrides it.
ICON_FILE = Path(__file__).resolve().parent / "static" / "google_workspace" / "aidl-icon.png"
HEADER_PX = 96  # shown at ~40px; 96px stays sharp on high-density screens and keeps each card small


@lru_cache(maxsize=1)
def _icon_data_url() -> str:
    import base64
    import io

    from PIL import Image

    img = Image.open(ICON_FILE).convert("RGBA").resize((HEADER_PX, HEADER_PX), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


@lru_cache(maxsize=None)
def _brand_icon(name: str) -> str:
    """A brand's real logo (static/google_workspace/<name>.png, 96px) as a data: image for a button,
    like the header logo, so Gmail never has to fetch it."""
    import base64

    data = (ICON_FILE.parent / f"{name}.png").read_bytes()
    return "data:image/png;base64," + base64.b64encode(data).decode()


def _logo() -> str:
    return os.environ.get("GOOGLE_ADDON_LOGO_URL") or _icon_data_url()


def _action_url() -> str:
    return endpoint(reverse("google-workspace-addon-action"))


def _button(text: str, do: str = "", *, url: str = "", filled: bool = False, disabled: bool = False,
            reload: bool = False, icon: str = "", **params) -> dict:
    """`reload`: the link opens in a pop-up window and the panel redraws itself when it closes
    (e.g. the avatar page's Continue), so it doesn't keep showing a step that's already done."""
    if url:
        on_click = {"openLink": {"url": url, "openAs": "OVERLAY", "onClose": "RELOAD"} if reload else {"url": url}}
    else:
        parameters = [{"key": "do", "value": do}] + [{"key": k, "value": str(v)} for k, v in params.items()]
        on_click = {"action": {"function": _action_url(), "parameters": parameters}}
    button = {"text": text, "onClick": on_click}
    if icon:  # a brand's real logo before the text, e.g. "linkedin"
        button["icon"] = {"iconUrl": _brand_icon(icon), "altText": {"linkedin": "LinkedIn"}.get(icon, icon)}
    if filled:
        button["color"] = {"red": 1, "green": 0.8, "blue": 0, "alpha": 1}
    if disabled:
        button["disabled"] = True
    return button


def _buttons(*buttons: dict | None) -> dict:
    return {"buttonList": {"buttons": [b for b in buttons if b]}}


def _text(html: str) -> dict:
    return {"textParagraph": {"text": html}}


def _image(url: str, alt: str, full: str = "") -> dict:
    """`full`: the picture at full size, opened (in a pop-up window where Gmail allows it) on a click."""
    image = {"imageUrl": url, "altText": alt}
    if full:
        image["onClick"] = {"openLink": _big(full)}
    return {"image": image}


def _big(url: str) -> dict:
    return {"url": url, "openAs": "OVERLAY", "onClose": "NOTHING"}


def _picture(kind: str, org: Organization, alt: str, full: str = "") -> list[dict]:
    """An AIDL card in the panel, plus "Open full size": the side panel is narrow (Google sets its
    width), so the card's small print is easier to read in its own window."""
    from api import card_image

    full = full or card_image.image_url(kind, org)
    return [_image(_card_picture(kind, org, full), alt, full),
            {"buttonList": {"buttons": [{"text": "🔍 Open full size", "onClick": {"openLink": _big(full)}}]}}]


def _row(text: str, bottom: str = "", top: str = "", button: dict | None = None) -> dict:
    row = {"text": text, "wrapText": True}
    if top:
        row["topLabel"] = top
    if bottom:
        row["bottomLabel"] = bottom
    if button:
        row["button"] = button
    return {"decoratedText": row}


def _section(widgets: list, header: str = "") -> dict:
    section = {"widgets": [w for w in widgets if w]}
    if header:
        section["header"] = header
    return section


def _esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _card(title: str, subtitle: str, sections: list[dict], notice: str = "") -> dict:
    if notice:
        sections = [_section([_text(f"<b>{_esc(notice)}</b>")])] + sections
    return {"header": {"title": title, "subtitle": subtitle, "imageUrl": _logo(), "imageType": "SQUARE"},
            "sections": [s for s in sections if s.get("widgets")]}


LICENCE_WIDTH = 640  # the side panel is ~300px wide; this stays sharp and keeps the card small


def _licence_picture(user: AIDLUser, org: Organization) -> str:
    """The licence as a data: image inside the card, so Gmail shows it without fetching a URL
    (a fetch can fail, e.g. behind a free ngrok tunnel). "" = use the picture's URL instead."""
    import base64
    import io

    from PIL import Image

    from api import licence_image

    try:
        img = Image.open(io.BytesIO(licence_image.png_for(user, org))).convert("RGB")
        if img.width > LICENCE_WIDTH:
            img = img.resize((LICENCE_WIDTH, round(img.height * LICENCE_WIDTH / img.width)), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85, optimize=True)
    except Exception:  # noqa: BLE001
        logger.exception("gmail add-on: licence picture for %s", user.pk)
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


CARD_WIDTH = 640


def _card_picture(kind: str, org: Organization, url: str) -> str:
    """An AIDL card (traffic_light, highway_code, aup-N, paw-ID) as a data: image inside the
    Gmail card, like the licence: Google's image fetcher can't get past the free ngrok
    warning page, so a URL shows up blank. Falls back to `url` if drawing fails."""
    import base64
    import io

    from PIL import Image

    from api import card_image

    try:
        img = Image.open(io.BytesIO(card_image.png_for(kind, org))).convert("RGB")
        if img.width > CARD_WIDTH:
            img = img.resize((CARD_WIDTH, round(img.height * CARD_WIDTH / img.width)), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85, optimize=True)
    except Exception:  # noqa: BLE001
        logger.exception("gmail add-on: card picture %s for org %s", kind, org.pk)
        return url
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def _avatar_link(user: AIDLUser) -> str:
    """Straight to the website's avatar page, the same place api.avatar.avatar_start
    redirects to, skipping the hop through the backend. The token lasts 24 hours and
    the panel draws a fresh one on every open or refresh. Gmail opens links as https,
    so a plain-http website (local testing) gets the backend link instead."""
    from api.avatar import _token, start_url

    if not settings.FRONTEND_URL.startswith("https://"):
        return start_url(user)
    return f"{settings.FRONTEND_URL.rstrip('/')}/avatar?token={_token(user)}"


def _plans_link(user: AIDLUser) -> str:
    """Straight to the website's plans page, signed in, like views.plans redirects to, without the
    hop through the backend (locally the free ngrok tunnel, with its warning page). The sign-in
    token lasts JWT_ACCESS_MINUTES (60); the panel draws a fresh one on every open or refresh.
    Gmail opens links as https, so a plain-http website (local) keeps the backend link."""
    from api.auth_jwt import create_access_token

    if not settings.FRONTEND_URL.startswith("https://"):
        return links.link(user, reverse("google-workspace-plans"))
    return f"{settings.FRONTEND_URL.rstrip('/')}/plans?token={create_access_token(user)}"


def _refresh() -> dict:
    return _button("↻ Refresh", "refresh")


# ---------- the cards ----------

def message_card(title: str, text: str, *buttons: dict, subtitle: str = "AI Driving Licence") -> dict:
    return _card(title, subtitle, [_section([_text(_esc(text)), _buttons(*buttons) if buttons else None])])


def setup_card(domain: str) -> dict:
    """Nobody at this company has set up AIDL yet: the website sign-up makes them its admin."""
    login = endpoint(reverse("google-workspace-login")) + "?redirect=1"
    return message_card(
        "Set up AIDL for your company",
        f"AIDL isn't set up for {domain or 'your company'} yet. The person who sets it up becomes the AIDL admin: "
        "they approve the starter cards and invite the team. Then everyone's cards and licence show up right "
        "here in Gmail.",
        _button("Set up AIDL with Google", url=login, filled=True), _refresh())


TEAM_ICONS = {"ok": "✅", "go": "🚗", "bad": "⛔"}  # progress.py tones; "" = waiting


def _bar(done: int, total: int, width: int = 10) -> str:
    """A text progress bar (cards can't draw one)."""
    if total <= 0:
        return "⬜" * width
    full = round(width * done / total)
    return "🟩" * full + "⬜" * (width - full)


def admin_card(user: AIDLUser, org: Organization, notice: str = "", extra: list | None = None) -> dict:
    """`extra`: sections shown first (e.g. "Use this file as our AI policy" on an email with one attached)."""
    from . import addon_policy, addon_weekly

    extra = extra or []
    t = flow.teacher_context(org)
    team = progress.rows(org)
    s = progress.summary(team)

    # ---- at a glance ----
    people = s["licensed"] + s["renewing"] + s["expired"] + s["in_progress"] + s["invited"]
    renewal_line = "   ".join(x for x in (
        f'<font color="{AMBER}">🔄 <b>{s["renewing"]}</b> renewing</font>' if s["renewing"] else "",
        f'<font color="{RED}">⛔ <b>{s["expired"]}</b> expired</font>' if s["expired"] else "") if x)
    glance = [_text(f"👋 <b>Hi {_esc(_first_name(user))}</b>, here's how {_esc(org.name)} is doing.")]
    if t["started"]:
        glance += [_text(f"{_bar(s['licensed'], people)}<br><b>{s['licensed']} of {people}</b> licensed"
                         if people else "No one has joined yet. Invite your team below."),
                   _info(f'<font color="{GREEN}">✅ <b>{s["licensed"]}</b> licensed</font>   '
                         f'<font color="{BLUE}">🚗 <b>{s["in_progress"]}</b> in progress</font>   '
                         f'<font color="{MUTED}">✉️ <b>{s["invited"]}</b> invited</font>', top="Your team")]
        if renewal_line:  # licences in their 3-month renewal, or not renewed in time
            glance.append(_text(renewal_line))
    else:
        steps_done = sum(c["status"] == "approved" for c in t["onboarding"])
        glance += [_text(f"{_bar(steps_done, len(t['onboarding']) + 1)}<br><b>Setup: {steps_done} of "
                         f"{len(t['onboarding']) + 1} done</b>"),
                   _muted("Approve the starter cards, then start the programme. Your team can join after that.")]

    # ---- setup ----
    setup = []
    for i, c in enumerate(t["onboarding"], 1):
        done = c["status"] == "approved"
        setup.append(_item(_esc(c["label"]),
                           f"✅ Approved{' by ' + _esc(c['by']) if c.get('by') else ''}" if done
                           else "⏳ Waiting for your approval", GREEN if done else AMBER,
                           _button("View" if done else "👀 See card", "card_preview", item=c["item"],
                                   filled=not done), top=f"STEP {i}"))
    n = len(t["onboarding"]) + 1
    if t["started"]:
        setup.append(_item("🚀 Start the programme", "✅ Started", GREEN, top=f"STEP {n}"))
    else:
        setup.append(_item("🚀 Start the programme", "▶ Ready to start" if t["ready"] else "Approve both cards first",
                           BLUE if t["ready"] else MUTED,
                           _button("Start", "start", filled=True, disabled=not t["ready"]), top=f"STEP {n}"))
    setup = _listed(setup)

    # ---- team ----
    members = []
    for r in team[:TEAM_ROWS]:
        invited = r["key"].startswith("i:")
        icon = "✉️" if invited else TEAM_ICONS.get(r["tone"], "⏳")
        color = MUTED if invited else {"ok": GREEN, "go": BLUE, "bad": RED}.get(r["tone"], AMBER)
        members.append(_item(f"{icon} {_esc(r['name'])}", _esc(r["status"]), color,
                             _button("Remind", "remind", who=r["key"]) if r["can_remind"] else None,
                             top=_esc(r["email"]) if r["name"] != r["email"] else ""))
    members = _listed(members)
    if len(team) > TEAM_ROWS:
        members.append(_muted(f"…and {len(team) - TEAM_ROWS} more."))
    if not team:
        members.append(_muted("Nobody yet. Invite your colleagues below and they'll show up here."))
    if s["remindable"]:
        members.append(_buttons(_button(f"🔔 Remind everyone ({s['remindable']})", "remind", who="all")))

    # ---- invite ----
    domain = user.email.rsplit("@", 1)[-1] if "@" in user.email else ""
    invite = [
        _text("✉️ <b>By email</b>"),
        _muted(f"Colleagues' work emails (only @{_esc(domain)}). Each one gets an email to join with Google."),
        {"textInput": {"name": "emails", "label": "Work emails", "type": "MULTIPLE_LINE",
                       "hintText": f"ben@{domain}, carla@{domain}"}},
        _buttons(_button("✉️ Send invites", "invite", filled=True)),
        _divider(),
        _text("👥 <b>From your Google directory</b>"),
        _muted("Pick people from your company's directory, or invite everyone in one go."),
        _buttons(_button("✉️ Invite everyone at the company", "dir_invite_all", filled=True)),
        _buttons(_button("👥 Choose people", "dir_open")),
        _divider(),
        # Outside people are the exception, so the form lives one click away (outside_card), not here.
        _row(f'<font color="{MUTED}">Need someone without an @{_esc(domain)} address?</font>',
             button=_button("Add from outside", "outside_open")),
    ]

    policy = _section(addon_policy.section(user, org), "📜 Your AI policy")
    weekly_section = _section(addon_weekly.section(org), "🃏 Weekly cards")
    policy.update({"collapsible": True, "uncollapsibleWidgetsCount": 2})  # progress + help; topics on demand

    return _card("AIDL Admin Center", f"{org.name} · Admin", extra + [
        _section(glance),
        _section(setup, "✅ Get your team started"),
        policy,
        weekly_section,
        _section(members, f"👥 Your team · {len(team)}"),
        _section(invite, "➕ Invite your team"),
        _section(_plan_rows(user, org), "💳 Your plan"),
        _section([_buttons(_refresh())]),
    ], notice)


# What each starter card is for, shown above it before the admin approves it.
STARTER_INTRO = {
    "traffic_light": "What's safe to paste into an AI tool, and what isn't. Everyone reads this card before their licence.",
    "highway_code": "5 everyday rules for using AI at work. The last card before each person's licence.",
}


def starter_preview_card(org: Organization, item: str, notice: str = "") -> dict:
    """A starter card as your team will see it, with Approve and Back (the Admin Center's "See card")."""
    from api import card_approval

    label = card_approval.ONBOARDING_LABEL.get(item, item)
    approved = card_approval.is_approved(org, item)
    status = _text("✅ <b>Approved.</b> Your team gets this card." if approved else
                   "⏳ <b>Waiting for your approval.</b> Your team gets this card once you approve it.")
    return _card(label, "Preview · as your team will see it", [
        _section([_muted(STARTER_INTRO.get(item, "")),
                  *_picture(item, org, label)]),
        _section([status, _buttons(
            None if approved else _button("✅ Approve", "card_approve", item=item, filled=True),
            _button("← Back", "home"))]),
    ], notice)


def outside_card(user: AIDLUser, org: Organization, notice: str = "") -> dict:
    """The admin's "Add from outside": only for the odd person without a company address. Same-domain
    invites stay the normal way; this card opens on top of the Admin Center and says so first."""
    domain = user.email.rsplit("@", 1)[-1] if "@" in user.email else ""
    return _card("Add someone from outside", f"{org.name} · Admin", [
        _section([
            _text("⚠️ <b>Only when you really need to.</b>"),
            _muted(f"Invite colleagues with their @{_esc(domain)} address whenever you can. Use this only for "
                   "someone who must take part without one, like a contractor or a consultant."),
            _info("Only the exact addresses you add here can join", top="Who can join"),
            _info("No AIDL icon in their Gmail: they get a link and take part in their browser", top="How"),
        ]),
        _section([
            {"textInput": {"name": "outside_emails", "label": "Their email addresses", "type": "MULTIPLE_LINE",
                           "hintText": "sam@contractor.com"}},
            _buttons(_button("✉️ Send invite", "invite_outside", filled=True), _button("← Back", "home")),
        ]),
    ], notice)


def _first_name(user: AIDLUser) -> str:
    return (user.first_name or user.full_name or "there").split()[0]


# Plan names shown in Google Workspace. The plan code stays "enterprise"; people see Advanced (same as everywhere).
PLAN_NAMES = {"enterprise": "Advanced"}


def plan_label(org: Organization) -> str:
    from api.plans import plan_key, plan_of

    return PLAN_NAMES.get(plan_key(org), plan_of(org)["label"])


def _plan_rows(user: AIDLUser, org: Organization) -> list:
    """The plan and its licence seats. Paying happens on AIDL's plans page (not possible inside Gmail)."""
    from api import trial
    from api.licensing import seats_left
    from api.plans import user_limit

    limit = user_limit(org)
    used = max(limit - seats_left(org), 0)
    unlimited = limit >= 100_000
    rows = [_item(f"⭐ {_esc(plan_label(org))}", _esc(trial.line(org) or "Active"),
                  AMBER if trial.is_trial(org) else GREEN, top="CURRENT PLAN")]
    if unlimited:
        rows.append(_item("🪪 Unlimited licences", "No seat limit", GREEN, top="LICENCES"))
    else:
        rows.append(_item(f"🪪 {used} of {limit} used", _bar(used, limit), AMBER if used >= limit else GREEN,
                          top="LICENCES"))
    rows = _listed(rows)
    rows.append(_buttons(_button("⬆️ See plans & upgrade", url=_plans_link(user), filled=True)))
    rows.append(_muted("Payment opens AIDL's secure plans page in a new tab."))
    return rows


MUTED = "#5E5843"
GREEN, AMBER, BLUE = "#1E8E3E", "#B06000", "#1A73E8"  # done · needs you · in progress
RED = "#C5221F"  # expired


def _item(title: str, status: str, color: str = MUTED, button: dict | None = None, top: str = "") -> dict:
    """The Admin Center's one look for a thing in a list: its name in bold, a coloured status line
    under it, and its button on the right. `title` is HTML (escape names first)."""
    return _row(f'<b>{title}</b><br><font color="{color}">{status}</font>', top=top, button=button)


def _listed(items: list[dict]) -> list[dict]:
    """Items with a divider between them (cards have no boxes or background colours)."""
    out = []
    for i, item in enumerate(items):
        if i:
            out.append(_divider())
        out.append(item)
    return out


def _muted(html: str) -> dict:
    return _text(f'<font color="{MUTED}">{html}</font>')


def _divider() -> dict:
    return {"divider": {}}


def _info(text: str, top: str = "", bottom: str = "") -> dict:
    """A labelled row that wraps (decoratedText cuts long text off on one line otherwise)."""
    row = {"text": text, "wrapText": True}
    if top:
        row["topLabel"] = top
    if bottom:
        row["bottomLabel"] = bottom
    return {"decoratedText": row}


def _journey(user: AIDLUser, org: Organization, c: dict) -> list[dict]:
    """The learner's steps, each done / now / still to come, for the "Your journey" section."""
    from api import aup_store
    from api.licensing import acknowledged_items

    acked = acknowledged_items(user)
    steps = []
    if aup_store.required_points(org):
        steps.append(("📜", f"{_esc(org.name)} AI policy", not c.get("policy")))
    steps += [("🚦", "Traffic Light Check", "traffic_light" in acked),
              ("📖", "The Highway Code", "highway_code" in acked),
              ("🎨", "Your avatar", bool(user.avatar_data)),
              ("🪪", "Your AI Driving Licence", bool(c.get("licence")))]
    return steps


def _journey_section(steps: list) -> dict:
    """The learner's steps in the Admin Center's style: green done, blue "you're here", grey to come."""
    done = sum(1 for *_, ok in steps if ok)
    items, current = [], False
    for i, (icon, label, ok) in enumerate(steps, 1):
        if ok:
            items.append(_item(f"{icon} {label}", "✅ Done", GREEN, top=f"STEP {i}"))
        elif not current:
            current = True
            items.append(_item(f"{icon} {label}", "👉 You're here", BLUE, top=f"STEP {i}"))
        else:
            items.append(_item(f"{icon} {label}", "Still to come", MUTED, top=f"STEP {i}"))
    return _section([_text(f"{_bar(done, len(steps), len(steps))}<br><b>{done} of {len(steps)} done</b>"),
                     *_listed(items)], "🧭 Your journey")


def learner_card(user: AIDLUser, org: Organization, notice: str = "") -> dict:
    from api import admin_setup

    subtitle = org.name
    if not admin_setup.started(org):
        return message_card("Nothing to do yet", f"{org.name}'s AIDL admin is still setting things up. "
                            "Check back here a little later.", _refresh(), subtitle=subtitle)
    c = ops.one_step(flow.learner_context(user, org))
    if "blocked" in c:
        return message_card(*c["blocked"], _refresh(), subtitle=subtitle)

    if c.get("welcome"):
        route = []
        if c.get("policy_count"):
            route.append(("📜", f"{_esc(org.name)} AI policy", f"{c['policy_count']} short cards to read and agree to"))
        route += [("🚦", "Traffic Light Check", "What's safe to paste into AI, and what isn't"),
                  ("📖", "The Highway Code", "5 everyday rules for using AI at work"),
                  ("🪪", "Your AI Driving Licence", "Pick an avatar and your licence is ready")]
        rows = _listed([_item(f"{icon} {title}", text, MUTED, top=f"STEP {i}")
                        for i, (icon, title, text) in enumerate(route, 1)])
        # Only "Let's go" here: the avatar is offered once every card is done (the "One last
        # step" section below), and never again once it's made.
        return _card(f"👋 Hi {_esc(c['first'])}, welcome", subtitle, [
            _section([
                _text("<b>Use AI safely and confidently at work.</b>"),
                _muted("Short cards, one at a time. When you finish, your AI Driving Licence shows up right here."),
                _item("⏱ About 10 minutes", "You can stop and come back any time", BLUE),
            ]),
            _section(rows, "Your route"),
            _section([_buttons(_button("Let's go →", "start_learning", filled=True))]),
        ], notice)

    sections = []
    renewal = ops.renewal(user, org, c)
    if renewal:  # the licence's cards are back: say why, before the cards
        verb = "get it back" if renewal["expired"] else "keep it"
        sections.append(_section([
            _item(f"🔄 {'Your licence expired on' if renewal['expired'] else 'Renew your licence by'} "
                  f"{renewal['due']}", f"Agree to {_esc(org.name)}'s AI policy cards below again to {verb} "
                  "for another 3 months.", RED if renewal["expired"] else AMBER),
        ], "🔄 Licence renewal"))
    lic = c.get("licence")
    steps = _journey(user, org, c)
    if lic:
        rows = [_item(f"🪪 {_esc(user.licence_number)}", "✅ Valid", GREEN, top="LICENCE NUMBER")]
        if user.licence_expires_at:
            rows.append(_item(f"📅 {user.licence_expires_at:%d %B %Y}", "Valid until", MUTED, top="EXPIRES"))
        rows.append(_item(f"🏢 {_esc(org.name)}", "Issued by", MUTED, top="ISSUED BY"))
        rows = [_divider(), *_listed(rows)]
        sections.append(_section([
            _text(f"🎉 <b>You're road-ready, {_esc(c['first'])}!</b>"),
            _muted("You've finished every step. Here's your AI Driving Licence."),
            _image(_licence_picture(user, org) or lic["image"], f"AI Driving Licence {user.licence_number}",
                   lic["image"]),
            {"buttonList": {"buttons": [{"text": "🔍 Open full size", "onClick": {"openLink": _big(lic["image"])}}]}},
            *rows,
            _divider(),
            # The licence is emailed as an attachment once it's ready (mail.licence_file): a tab
            # opened from the panel isn't allowed to download a file, it just stays about:blank.
            _text("📩 <b>Your licence is also in your inbox.</b>"),
            _muted("Open the email “🪪 Your AI Driving Licence” to download it."),
            _buttons(_button("📩 Email it to me again", "email_licence", filled=True),
                     _button("Share on LinkedIn", url=lic["share"], icon="linkedin")),
            _buttons(_button("🎁 Your rewards", url=lic["rewards"])) if lic.get("rewards") else None,
            _buttons(_button("🎨 Change avatar (once)", url=_avatar_link(user), reload=True))
            if c.get("can_change_avatar") else None,
        ], "🪪 Your licence"))
    else:
        sections.append(_journey_section(steps))

    policy = c.get("policy") or []
    if len(policy) > 1:
        # One click for everyone who doesn't want to press "I agree" on every card. It carries
        # the versions on screen, so a card changed meanwhile isn't agreed to unseen.
        shown = json.dumps([[p["n"], p["version"]] for p in policy])
        sections.append(_section([
            _item(f"{len(policy)} short cards", f"○ Waiting for you to agree · how {_esc(org.name)} uses AI", AMBER),
            _muted("Read each one and press “I agree”, or agree to them all at once."),
            _buttons(_button(f"✅ I agree to all {len(policy)} cards", "agree_all", cards=shown, filled=True)),
        ], "📜 Your AI policy"))
    for i, p in enumerate(policy, 1):
        sections.append(_section([
            _text(f'<font color="{AMBER}">○ Read it, then press I agree</font>'),
            *_picture(f"aup-{p['n']}", org, f"Policy card: {p['title']}", p["image"]),
            _buttons(_button("✅ I agree", "agree", n=p["n"], version=p["version"], filled=True)),
            _muted("Your agreement is time-stamped and saved to your AIDL record."),
        ], f"{p['icon']} {_esc(p['title'])}" + (f"  ·  {i} of {len(policy)}" if len(policy) > 1 else "")))

    if c.get("waiting"):
        sections.append(_section([
            _item("⏳ Your next card is on its way", "Your AIDL admin is approving it. Press Refresh in a little "
                  "while.", AMBER),
            _buttons(_refresh())]))
    elif c.get("traffic"):
        sections.append(_section([
            _text(f'<font color="{BLUE}">👉 Your next step</font>'),
            _muted("What's safe to paste into an AI tool, and what isn't. Read the card, then press the button."),
            *_picture("traffic_light", org, "Traffic Light Check", c["traffic"]),
            _buttons(_button("Got it. Next: The Highway Code →", "traffic_light", filled=True))],
            "🚦 Traffic Light Check"))
    elif c.get("highway"):
        sections.append(_section([
            _text(f'<font color="{BLUE}">👉 Your next step</font>'),
            _muted("5 everyday rules for using AI at work. The last card before your licence."),
            *_picture("highway_code", org, "The Highway Code", c["highway"]),
            _buttons(_button("Got it. Get my licence →", "highway_code", filled=True))],
            "📖 The Highway Code"))
    elif c.get("stage") == "licence" and not user.licence_issued:
        sections.append(_section([
            _item("⏳ Almost there", f"All licence seats on {_esc(org.name)}'s plan are in use, so your licence "
                  "is issued as soon as one is free.", AMBER),
            _buttons(_refresh())]))
    elif c.get("stage") == "licence" and not user.avatar_data:
        sections.append(_section([
            _item(f"🏁 You've earned your licence, {_esc(c['first'])}!",
                  "👉 Pick the avatar that goes on it", BLUE),
            _buttons(_button("🎨 Create my avatar", url=_avatar_link(user), filled=True, reload=True)),
            _divider(),
            _text("<b>What happens next</b>"),
            _muted("1. The avatar page opens in a new window. Pick your avatar there.<br>"
                   "2. Press <b>Continue</b>: you come back here and your licence shows up.<br>"
                   "3. Still seeing this step? Your avatar is saved: press <b>Refresh</b> below "
                   "to get your licence."),
            _buttons(_button("↻ Refresh to get my licence", "refresh")),
            _muted("📩 We also email your licence to you to download."),
        ], "🎨 One last step"))

    if user.licence_issued:
        from . import addon_weekly

        weekly_sections = addon_weekly.learner_sections(user, org)
    else:
        weekly_sections = []
    for a in c.get("awareness") or []:
        sections.append(_section([
            *_picture(f"paw-{a['id']}", org, a["title"], a["image"]),
            _buttons(_button("✅ Got it", "paw", id=a["id"], filled=True))],
            f"💡 AI awareness · {a.get('icon', '')} {_esc(a['title'])}"))
    sections += weekly_sections  # ends with "You're all caught up" when nothing is waiting
    return _card("My AI Driving Licence", subtitle, sections, notice)


def home_card(user: AIDLUser, org: Organization, notice: str = "", event: dict | None = None) -> dict:
    """`event`: the side-panel request; on an open email (event["gmail"]) an admin on a paid plan is
    offered its policy attachment first."""
    if user.role == AIDLUser.Role.ADMIN:
        from . import addon_policy

        offer = addon_policy.upload_offer(event, user, org) if (event or {}).get("gmail") else []
        return admin_card(user, org, notice, extra=offer)
    mail.send_next(user, org)  # e.g. back from making their avatar: the licence email
    return learner_card(user, org, notice)


def _site(path: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}"


def about_card() -> dict:
    """The ⋮ menu's "About AIDL" (a universal action: works on every card, set up or not)."""
    return _card("About AIDL", "AI Driving Licence", [
        _section([
            _text("AIDL is a third-party service by AI Driving Licence, not part of Google Workspace."),
            _text("It helps your company use AI safely: your AIDL admin approves short policy and training cards, "
                  "each person in the team goes through them right here in Gmail, and everyone who finishes "
                  "gets an AI Driving Licence."),
            _muted("AIDL only uses your Google account to know who you are, and (for AIDL admins) to read your "
                   "company directory or an email attachment when you ask it to."),
            _buttons(_button("Privacy policy", url=_site("/privacy")), _button("Terms", url=_site("/terms"))),
        ]),
    ])


def support_card() -> dict:
    """The ⋮ menu's "Support"."""
    return _card("AIDL support", "AI Driving Licence", [
        _section([
            _text("Questions about AIDL, your licence or your company's plan? Our support page has answers "
                  "and a way to reach the AIDL team."),
            _muted("Your AIDL admin can also help with your company's cards and invites."),
            _buttons(_button("Open AIDL support", url=_site("/support"), filled=True)),
        ]),
    ])


# ---------- who is it ----------

def _person(who: AddonUser, event: dict | None = None) -> tuple[AIDLUser | None, Organization | None, dict | None]:
    """(user, org, None), or (None, None, card) to show instead."""
    name = who.name
    if not name and event is not None:
        # Gmail's token has no name without the userinfo.profile scope; the licence needs one,
        # so ask Google once (only while AIDL doesn't have this person's name yet).
        known = AIDLUser.objects.filter(email__iexact=who.email).exclude(full_name="").exists()
        if not known:
            from . import google_api

            name = google_api.my_name(event, who.email)
    first, _, last = (name or "").partition(" ")
    profile = GoogleProfile(sub=who.sub, email=who.email, email_verified=who.email_verified, hd=who.hd,
                            first_name=first, last_name=last, full_name=name, picture="")
    known_user = accounts.find_user(profile)
    if ((known_user is None or not known_user.organization_id)  # e.g. left a Classroom company in the split
            and (not who.hd or accounts.organization_for_domain(who.hd) is None)
            and progress.outside_invite(who.email) is None):  # an admin's outside invite lets them join
        # Nobody from this company is in AIDL yet. Admins often install add-ons for the whole
        # company, so the first person to open the panel must not silently become the AIDL admin:
        # setting up goes through the website sign-up.
        return None, None, setup_card(who.hd)
    try:
        user, org = accounts.sign_in(profile)
    except GoogleError as exc:
        return None, None, message_card("Can't open AIDL", str(exc))
    return user, org, None


def _verified(request, path: str):
    try:
        event = json.loads(request.body or b"{}")
    except ValueError:
        event = {}
    try:
        who = verify(event, path)
    except AddonAuthError as exc:
        logger.warning("gmail add-on request refused: %s", exc)
        return None, None, JsonResponse({"error": "unauthorized"}, status=403)
    return event, who, None


def _push(card: dict) -> JsonResponse:
    return JsonResponse({"action": {"navigations": [{"pushCard": card}]}})


def _update(card: dict, notice: str = "") -> JsonResponse:
    action = {"navigations": [{"updateCard": card}]}
    if notice:
        action["notification"] = {"text": notice[:300]}
    return JsonResponse({"renderActions": {"action": action}})


def _navigate(*steps: dict, notice: str = "") -> JsonResponse:
    action = {"navigations": list(steps)}
    if notice:
        action["notification"] = {"text": notice[:300]}
    return JsonResponse({"renderActions": {"action": action}})


def _form(event: dict) -> dict[str, list[str]]:
    """Every input on the card: {name: [values]} (tick boxes have several)."""
    common = event.get("commonEventObject") or {}
    return {name: list(((value or {}).get("stringInputs") or {}).get("value") or [])
            for name, value in (common.get("formInputs") or {}).items()}


def _params(event: dict) -> dict:
    common = event.get("commonEventObject") or {}
    params = dict(common.get("parameters") or {})
    for name, values in _form(event).items():
        params[name] = values[0] if values else ""
    return params


# ---------- endpoints ----------

@csrf_exempt  # Google calls these; each request is checked with Google-signed tokens instead
@require_POST
def home(request):
    event, who, error = _verified(request, reverse("google-workspace-addon"))
    if error:
        return error
    user, org, card = _person(who, event)
    return _push(card or home_card(user, org))


@csrf_exempt
@require_POST
def about(request):
    """Universal action "About AIDL" (addOns.common.universalActions in addon_deployment.json)."""
    event, who, error = _verified(request, reverse("google-workspace-addon-about"))
    return error or _push(about_card())


@csrf_exempt
@require_POST
def support(request):
    """Universal action "Support"."""
    event, who, error = _verified(request, reverse("google-workspace-addon-support"))
    return error or _push(support_card())


@csrf_exempt
@require_POST
def message(request):
    """An email is open in Gmail (contextual trigger): the same AIDL, plus, for admins on a paid plan,
    "Use this file as our AI policy" when the email has a policy file attached."""
    event, who, error = _verified(request, reverse("google-workspace-addon-message"))
    if error:
        return error
    user, org, card = _person(who, event)
    return _push(card or home_card(user, org, event=event))


WEEKLY_ADMIN = {"weekly_list", "weekly_back", "weekly_card", "weekly_approve", "weekly_skip", "weekly_unskip",
                "weekly_approve_month", "weekly_approve_all"}
ADMIN_ONLY = WEEKLY_ADMIN | {"card_preview", "card_approve", "policy_open", "policy_preview", "policy_approve", "policy_upload", "policy_check", "policy_publish", "allow_message",
              "dir_open", "dir_invite", "dir_invite_all", "outside_open", "invite_outside"}


def _admin_action(event: dict, user: AIDLUser, org: Organization, do: str, p: dict) -> JsonResponse:
    """The admin's policy and directory buttons (cards that open on top of the Admin Center)."""
    from . import addon_directory, addon_policy

    root = {"popToRoot": True}
    if do in WEEKLY_ADMIN:
        from . import addon_weekly

        steps, notice = addon_weekly.admin_action(user, org, do, p)
        if steps is None:  # from the Admin Center itself
            return _update(home_card(user, org, notice, event), notice)
        return _navigate(*steps, notice=notice)
    if do in ("card_preview", "card_approve"):
        item = p.get("item", "")
        if item not in flow.ONBOARDING:
            return _update(home_card(user, org, event=event))
        if do == "card_preview":
            return _navigate({"pushCard": starter_preview_card(org, item)})
        notice = ops.setup(user, org, {"action": "approve", "item": item})
        return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)
    if do == "outside_open":
        return _navigate({"pushCard": outside_card(user, org)})
    if do == "invite_outside":
        notice = ops.invite(user, org, p.get("outside_emails", ""), outside=True)
        if notice.startswith("✉️ Invited 0"):  # nothing sent: stay here so the admin can fix the addresses
            return _navigate({"updateCard": outside_card(user, org, notice)}, notice=notice)
        return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)
    if do == "policy_open" or do == "policy_preview":
        n = int(p.get("n") or 0)
        if n not in addon_policy.pc.TOPICS or addon_policy.is_locked(org, n):
            return _update(home_card(user, org, event=event), "That topic is part of the Basic and Advanced plans.")
        if do == "policy_open":
            return _navigate({"pushCard": addon_policy.topic_card(org, n, addon_policy.answers(org, user))})
        a = addon_policy.read_form(org, n, _form(event), p)
        addon_policy.aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
        return _navigate({"updateCard": addon_policy.topic_card(org, n, a)})
    if do == "policy_approve":
        n = int(p.get("n") or 0)
        if n not in addon_policy.pc.TOPICS or addon_policy.is_locked(org, n):
            return _update(home_card(user, org, event=event), "That topic is part of the Basic and Advanced plans.")
        a = addon_policy.read_form(org, n, _form(event), p)
        problem = addon_policy.approve(user, org, n, a)
        if problem:
            return _navigate({"updateCard": addon_policy.topic_card(org, n, a, problem)}, notice=problem)
        done = f"✅ “{addon_policy.pc.short(org, n)}” is in your policy."
        return _navigate(root, {"updateCard": home_card(user, org, done, event)}, notice=done)
    if do in ("allow_message", "policy_upload") and addon_policy.missing_message_scope(event):
        # Google's granular consent: Google shows its own "Allow" screen, then repeats this action.
        return JsonResponse({"requesting_google_scopes": {"scopes": [addon_policy.MESSAGE_SCOPE]}})
    if do == "allow_message":  # allowed now (Google repeated the click): show the attachments
        return _update(home_card(user, org, event=event))
    if do in ("policy_upload", "policy_check"):
        if do == "policy_upload":
            problem = addon_policy.upload(event, user, org, p.get("att", ""), p.get("name", "policy"))
            if problem:
                return _update(home_card(user, org, problem, event), problem)
        up = addon_policy.wait(org)  # Gmail shows its spinner meanwhile
        if up is None or up.status == addon_policy.AupUpload.Status.PUBLISHED:
            return _navigate(root, {"updateCard": home_card(user, org, event=event)})
        if up.status == addon_policy.AupUpload.Status.PROCESSING:
            card = addon_policy.reading_card(up, still=do == "policy_check")
            return _navigate({"pushCard" if do == "policy_upload" else "updateCard": card},
                             notice="⏳ AIDL is still reading your policy.")
        if up.status == addon_policy.AupUpload.Status.FAILED:
            notice = f"⚠️ {up.file_name} couldn't be turned into cards: {up.error}"
            return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)
        card = addon_policy.ready_card(up)
        return _navigate({"pushCard" if do == "policy_upload" else "updateCard": card},
                         notice="✅ Your policy cards are ready. Check them, then press “Use these cards”.")
    if do == "policy_publish":
        notice = addon_policy.publish(user, org, p.get("upload", ""))
        return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)
    if do in ("dir_open", "dir_invite_all") and addon_directory.missing_scope(event, user, org):
        # Google's granular consent: ask Google to show its own "Allow" screen for the directory permission.
        return JsonResponse({"requesting_google_scopes": {"scopes": [addon_directory.DIRECTORY_SCOPE]}})
    if do == "dir_open":
        card = addon_directory.card(event, user, org, p.get("select", "all"))
        return _navigate({"updateCard": card} if p.get("select") else {"pushCard": card})
    if do == "dir_invite_all":
        notice = addon_directory.invite_everyone(event, user, org)
        return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)
    # dir_invite
    chosen = _form(event).get("people") or []
    notice = ops.invite(user, org, ",".join(chosen)) if chosen else "Tick at least one person first."
    if not chosen:
        return _navigate({"updateCard": addon_directory.card(event, user, org, "none", notice)}, notice=notice)
    return _navigate(root, {"updateCard": home_card(user, org, notice, event)}, notice=notice)


@csrf_exempt
@require_POST
def action(request):
    event, who, error = _verified(request, reverse("google-workspace-addon-action"))
    if error:
        return error
    user, org, card = _person(who, event)
    if card:
        return _update(card)
    p = _params(event)
    do = p.get("do", "")
    notice = ""
    if do in ADMIN_ONLY:
        if user.role != AIDLUser.Role.ADMIN:
            return _update(home_card(user, org), "Only your AIDL admins can do that.")
        return _admin_action(event, user, org, do, p)
    if do == "home":
        return _navigate({"popToRoot": True}, {"updateCard": home_card(user, org, event=event)})
    if do in ("approve", "start"):
        notice = ops.setup(user, org, {"action": do, "item": p.get("item", "")})
    elif do == "invite":
        notice = ops.invite(user, org, p.get("emails", ""))
    elif do == "remind":
        notice = ops.remind(user, org, p.get("who", ""))
    elif do == "agree_all":
        notice = ops.agree_all(user, org, p.get("cards", ""))
    elif do == "weekly_ack":
        from . import weekly

        notice = "✅ Got it. Thanks!" if weekly.acknowledge(user, p.get("no", "")) else ""
    elif do == "email_licence":
        notice = ("📩 Sent to your inbox. Open the email “Your AI Driving Licence” and download the attachment."
                  if mail.licence_file(user, org) else "Sorry, the licence couldn't be sent just now. Try again.")
    elif do in ("start_learning", "agree", "traffic_light", "highway_code", "paw"):
        notice = ops.learner(user, org, {"action": "start" if do == "start_learning" else do,
                                         "n": p.get("n", ""), "version": p.get("version", ""),
                                         "id": p.get("id", "")})
    user.refresh_from_db()
    return _update(home_card(user, org, event=event), notice)
