"""AIDL in Microsoft Teams without a bot: the same programme as Slack, in a channel.

Graph lets AIDL post cards in the channel as a signed-in admin (their saved
Microsoft login, get_access_token_for_user), but a card without a bot can't
act when a button is pressed. So every button opens AIDL's own pages
(teams_portal.py), where people sign in with Microsoft and press I agree /
Got it. What each person did is saved per person, as in Slack.

    Slack                         Teams
    DM to each person             one post in the channel, @mentioning people
    private DM to an admin        email
    chat.scheduleMessage          PackageDelivery rows + dispatch(), run hourly
    channel join / leave events   sync_team(), compares the Team's members

The rules (cards, approvals, licences, plans) are the same modules Slack uses.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from html import escape

import requests
from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError
from django.utils import timezone

from .graph_client import GRAPH_BASE, graph_headers
from .models import AIDLUser, Organization, PackageDelivery, TeamsPost

logger = logging.getLogger(__name__)
PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"  # consumer Microsoft accounts: no Teams organization
_TOKENS: dict = {}
_TOKEN_SECONDS = 30 * 60
MAX_MENTIONS = 20
SEND_HOUR = 10
DISPATCH_EVERY = timedelta(minutes=15)
HOME_SETTLE_SECONDS = (3, 5, None)  # the wait after each try; None = the last one


def is_teams(org: Organization | None) -> bool:
    return bool(org is not None and (org.teams_team_id or org.ms_tenant_id) and not org.slack_team_id)


def app_url(path: str = "") -> str:
    return f"{settings.BACKEND_URL}/api/teams/app/{path}"


def _people(org: Organization):
    from .licensing import learners

    return learners(org)


def _admins(org: Organization):
    return AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True)


def _tz_offset(org: Organization) -> int:
    """Seconds from UTC for the company's card times (set from the admin's browser)."""
    from .admin_setup import state

    minutes = state(org).get("tz_offset_min")
    if minutes is None:
        minutes = settings.TEAMS_DEFAULT_TZ_OFFSET_MINUTES
    return int(minutes) * 60


# ---------- talking to Microsoft ----------

def token_for(org: Organization) -> str:
    """A Graph token from a saved admin login: the master admin's, else any
    admin's. If none works, the Admin Center asks an admin to sign in again."""
    from .admin_setup import state, update
    from .microsoft_auth import get_access_token_for_user
    from .slack_onboarding import primary_admin

    key = str(org.pk)
    hit = _TOKENS.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    first = primary_admin(org)
    admins = [first] if first is not None else []
    admins += [a for a in _admins(org).exclude(ms_refresh_token="") if first is None or a.pk != first.pk]
    for admin in admins:
        token = get_access_token_for_user(admin)
        if token:
            _TOKENS[key] = (time.monotonic() + _TOKEN_SECONDS, token)
            if state(org).get("teams_login_lost"):
                update(org, teams_login_lost="")
            return token
    if not state(org).get("teams_login_lost"):
        update(org, teams_login_lost=timezone.now().isoformat())
    return ""


def forget_token(org: Organization) -> None:
    _TOKENS.pop(str(org.pk), None)


def channel_id(org: Organization) -> str:
    if org.teams_welcome_channel_id:
        return org.teams_welcome_channel_id
    admin = _admins(org).exclude(teams_channel_id="").first()
    return admin.teams_channel_id if admin else ""


LEARNER_NOTE = "For team members. Admins: nothing to do here."
LEARNER_BUTTONS = ("Let's go", "Read & agree", "Got it", "Open AIDL →")


def _card(title: str, text: str, image: str, alt: str, button: tuple[str, str] | None) -> dict:
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}]
    if text:
        body.append({"type": "TextBlock", "text": text, "wrap": True})
    if button and button[0].startswith(LEARNER_BUTTONS):  # Teams shows channel posts to admins too
        body.append({"type": "TextBlock", "text": LEARNER_NOTE, "isSubtle": True, "size": "Small", "wrap": True})
    if image:
        body.append({"type": "Image", "url": image, "altText": alt or title, "size": "Stretch"})
    card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
            "body": body, "msteams": {"width": "Full"}}
    if button:
        card["actions"] = [{"type": "Action.OpenUrl", "title": button[0], "url": button[1]}]
    return card


def post(org: Organization, title: str, text: str = "", *, image: str = "", alt: str = "",
         button: tuple[str, str] | None = None, mention: list[AIDLUser] | None = None, token: str = "") -> dict:
    """Post one card in the channel. Microsoft's short limits are retried."""
    token = token or token_for(org)
    channel = channel_id(org)
    if not token or not org.teams_team_id or not channel:
        return {"ok": False, "error": "not_connected"}
    people = [m for m in (mention or []) if m.microsoft_id and ":" not in m.microsoft_id][:MAX_MENTIONS]
    tags = " ".join(f'<at id="{i}">{escape(m.full_name or m.email)}</at>' for i, m in enumerate(people))
    payload = {
        "subject": title[:255],
        "body": {"contentType": "html", "content": f'{tags}<attachment id="aidl"></attachment>'},
        "attachments": [{"id": "aidl", "contentType": "application/vnd.microsoft.card.adaptive",
                         "content": json.dumps(_card(title, text, image, alt, button))}],
    }
    if people:
        payload["mentions"] = [{"id": i, "mentionText": m.full_name or m.email,
                                "mentioned": {"user": {"id": m.microsoft_id, "displayName": m.full_name or m.email,
                                                       "userIdentityType": "aadUser"}}}
                               for i, m in enumerate(people)]
    url = f"{GRAPH_BASE}/teams/{org.teams_team_id}/channels/{channel}/messages"
    result = {"ok": False, "error": "no_attempt"}
    for attempt in range(3):
        try:
            resp = requests.post(url, headers=graph_headers(token), json=payload, timeout=30)
        except requests.RequestException as exc:
            logger.warning("teams post failed: %s", type(exc).__name__)
            result = {"ok": False, "error": "request_failed"}
            time.sleep(attempt + 1)
            continue
        if resp.status_code < 400:
            return {"ok": True, "message_id": (resp.json() if resp.content else {}).get("id", "")}
        logger.warning("teams post HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
        result = {"ok": False, "error": f"graph_http_{resp.status_code}"}
        if resp.status_code == 401:
            forget_token(org)
        if resp.status_code not in (429, 502, 503, 504):
            break
        time.sleep(min(int(resp.headers.get("Retry-After") or attempt + 1), 10))
    return result


def post_once(org: Organization, key: str, title: str, text: str = "", **kwargs) -> bool:
    """Post unless this card is already in the channel. True if it was posted now."""
    try:
        row = TeamsPost.objects.create(organization_id=str(org.pk), key=key)
    except IntegrityError:
        return False
    result = post(org, title, text, **kwargs)
    if not result.get("ok"):
        row.delete()  # the next run tries again
        return False
    row.message_id = result.get("message_id", "")
    row.save(update_fields=["message_id"])
    return True


def email(user: AIDLUser, subject: str, text: str, path: str = "") -> bool:
    """What Slack sends as a private DM. *bold* and _italic_ marks are dropped."""
    if not user.email:
        return False
    plain = re.sub(r"[*`]", "", text)
    link = f"\n\nOpen AIDL: {app_url(path)}"
    try:
        return bool(send_mail(subject, plain + link, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=True))
    except Exception as exc:  # noqa: BLE001 — a mail problem must not stop the action it reports
        logger.warning("teams email failed: %s", type(exc).__name__)
        return False


# ---------- the channel's home card ----------

# Two kinds of "AIDL" tab in the channel:
# - the AIDL Teams app's tab (teams/manifest.json, entity APP_TAB_ENTITY): a channel
#   admin adds the app to the team once; a card button can jump to it, so Open AIDL
#   opens AIDL inside the channel.
# - before that, a built-in Website tab AIDL adds itself (WEBSITE_TAB_ENTITY). New Teams
#   ignores links to Website tabs, so the button keeps opening AIDL's pages directly.
APP_TAB_RECHECK = timedelta(hours=1)


def website_tab(org: Organization, token: str = "") -> str:
    """Add the built-in Website tab once (teams_channel_tabs.ensure_app_tab)."""
    from .admin_setup import state, update
    from .teams_channel_tabs import ensure_app_tab

    channel = channel_id(org)
    s = state(org)
    if s.get("teams_tab_url") and s.get("teams_tab_channel") == channel:
        return s["teams_tab_url"]
    url = ensure_app_tab(token or token_for(org), team_id=org.teams_team_id, channel_id=channel,
                         content_url=app_url("tab/"))
    if url:
        update(org, teams_tab_url=url, teams_tab_channel=channel)
    return url


def app_tab_link(org: Organization) -> str:
    """The link to the AIDL app's tab, once it's been found in the card's channel."""
    from .admin_setup import state

    s = state(org)
    return s.get("teams_app_tab_url", "") if s.get("teams_app_tab_channel") == channel_id(org) else ""


def find_app_tab(org: Organization, token: str = "") -> str:
    """Look for the AIDL app's tab in the channel; if it's there, remember the link to it
    and remove the Website tab (one AIDL tab is enough)."""
    from .admin_setup import update
    from . import teams_channel_tabs as tabs

    if not settings.TEAMS_APP_ID:
        return ""
    token = token or token_for(org)
    channel = channel_id(org)
    tab = tabs.find_tab(token, org.teams_team_id, channel, tabs.CUSTOM_TAB_ENTITY)
    if tab is None:
        return ""
    # An app in the company's own catalog has its own id there; Teams links need that one.
    app_id = ((tab.get("teamsApp") or {}).get("id") or "").strip() or settings.TEAMS_APP_ID
    link = tabs.app_tab_deep_link(app_id, team_id=org.teams_team_id, channel_id=channel,
                                  tenant_id=org.ms_tenant_id)
    tabs.remove_tab(token, org.teams_team_id, channel, tabs.APP_TAB_ENTITY)
    update(org, teams_app_tab_url=link, teams_app_tab_channel=channel, teams_tab_url="", teams_tab_channel="")
    return link


def card_link(org: Organization, path: str = "") -> str:
    """A card's button. Once the channel has the AIDL tab, the button opens that page *inside* Teams
    (the tab, told which page to show); until then, or without a tab, it opens AIDL's page in the browser."""
    from urllib.parse import parse_qsl, quote, urlencode, urlsplit
    import json

    base = app_tab_link(org) if settings.TEAMS_CHANNEL_TAB else ""
    if not base or not path:
        return app_url(path)
    parts = urlsplit(base)
    query = dict(parse_qsl(parts.query))
    try:
        context = json.loads(query.get("context") or "{}")
    except ValueError:
        context = {}
    query["context"] = json.dumps({**context, "subEntityId": path}, separators=(",", ":"))
    return f"{parts.scheme}://{parts.netloc}{parts.path}?{urlencode(query, quote_via=quote)}"


def _app_tab_check_due(org: Organization, every: timedelta = APP_TAB_RECHECK) -> bool:
    from .admin_setup import state, update

    last = state(org).get("teams_app_tab_checked", "")
    now = timezone.now()
    if last and now - datetime.fromisoformat(last) < every:
        return False
    update(org, teams_app_tab_checked=now.isoformat())
    return True


def home_link(org: Organization, token: str = "") -> str:
    """Where Open AIDL goes: the AIDL app's tab if the channel has it, else AIDL's pages."""
    if not settings.TEAMS_CHANNEL_TAB:
        return app_url()
    link = app_tab_link(org) or find_app_tab(org, token)
    if not link:
        website_tab(org, token)
    return link or app_url()


def refresh_home_link(org: Organization, every: timedelta = APP_TAB_RECHECK) -> bool:
    """Post the card again once the AIDL app's tab turns up in the channel. True if it did."""
    from .admin_setup import update

    if not (settings.TEAMS_CHANNEL_TAB and settings.TEAMS_APP_ID and org.teams_team_id and channel_id(org)):
        return False
    if app_tab_link(org) or not _app_tab_check_due(org, every) or not find_app_tab(org):
        return False
    publish_home(org)
    update(org, teams_app_home_refreshed="1")
    return True


def publish_home(org: Organization, token: str = "", settle: bool = False) -> dict:
    """The one card everyone opens AIDL from. Graph can't edit a card, so post the
    new one, then remove the old one. `settle`: the team may have been made seconds
    ago, and Microsoft refuses posts until it's ready, so wait and try again.
    Open AIDL goes to the AIDL app's tab when the channel has it (home_link)."""
    token = token or token_for(org)
    old = org.teams_welcome_message_id
    for wait in HOME_SETTLE_SECONDS if settle else (None,):
        link = home_link(org, token)
        result = post(org, "AI Driving Licence", f"{org.name} runs its AI Driving Licence programme here. Open AIDL "
                      "to see your next card, or to run the programme if you're an admin.",
                      button=("Open AIDL", link), token=token)
        if wait is None or result.get("error") not in ("graph_http_403", "graph_http_404"):
            break
        time.sleep(wait)
    if result.get("ok") and result.get("message_id"):
        org.teams_welcome_message_id = result["message_id"]
        org.save(update_fields=["teams_welcome_message_id", "updated_at"])
        if old and old != result["message_id"]:
            from .teams_messaging import delete_channel_message

            delete_channel_message(token, team_id=org.teams_team_id, channel_id=channel_id(org), message_id=old)
    return result


def ensure_home(org: Organization) -> None:
    """Post the home card if sign-in couldn't: without it the channel is empty. Once the
    AIDL app's tab is added to the channel, the card is posted again to open it."""
    from .admin_setup import state, update
    from . import teams_app_install

    if not org.teams_team_id or not channel_id(org):
        return
    if not org.teams_welcome_message_id:
        publish_home(org)
    else:
        refreshed = refresh_home_link(org)
        if not refreshed and app_tab_link(org) and not state(org).get("teams_app_home_refreshed"):
            publish_home(org)
            update(org, teams_app_home_refreshed="1")

    teams_app_install.run_if_due(org)  # waiting for a Teams admin's approval, or a retry


# ---------- starting the programme, reminders ----------

def start_programme(org: Organization) -> tuple[int, int]:
    """Step 5: the Welcome post and an email with the link. The cards approved by now wait on each person's own page,
    one at a time after the road rules; only a card that is new or changed later gets its own post."""
    from . import teams_bot
    from .admin_setup import update

    update(org, teams_policy_welcome={str(n): c["version"] for n, c in _due_policy(org).items()})

    people = list(_people(org))
    private, channel = teams_bot.split_people(org, people)  # people who opened the AIDL bot get it privately
    for member in private:
        teams_bot.send_welcome(org, member)
    if channel or not people:
        post_once(org, "welcome", f"Welcome to your AI Driving Licence, {org.name}",
                  "Create your licence, learn the rules, agree, and it becomes valid. It takes about 10 minutes.",
                  button=("Let's go →", card_link(org, "me/")), mention=channel)
    for member in channel:
        email(member, "Your AI Driving Licence",
              f"{org.name} has started its AI Driving Licence programme. It takes about 10 minutes.", "me/")
    return len(people), len(people)


def remind_everyone(org: Organization) -> tuple[int, int]:
    from . import teams_bot
    from .licence_renewal import is_renewing
    from .licensing import is_held

    pending = [m for m in _people(org) if not m.licence_issued or not m.avatar_data or is_held(m, org) or is_renewing(m, org)]
    private, channel = teams_bot.split_people(org, pending)
    for member in private:
        teams_bot.send_reminder(org, member, f"remind:all:{timezone.now().date().isoformat()}",
                                "Reminder: your AI Driving Licence", "You have cards waiting.")
    if channel:
        post(org, "Reminder: your AI Driving Licence", "You have cards waiting.",
             button=("Open AIDL →", card_link(org, "me/")), mention=channel)
    for member in channel:
        email(member, "Reminder: your AI Driving Licence", "You still have cards to finish.", "me/")
    return len(pending), len(pending)


# ---------- policy cards ----------

def _due_policy(org: Organization) -> dict[int, dict]:
    """Policy cards to post now: straight-away cards, and dated ones from 10:00."""
    from . import aup_store

    local = timezone.now() + timedelta(seconds=_tz_offset(org))
    today = local.date().isoformat()
    return {n: c for n, c in aup_store.cards(org).items()
            if not c.get("send_on") or c["send_on"] < today or (c["send_on"] == today and local.hour >= SEND_HOUR)}


def announce_policy(org: Organization, ns: list[int]) -> int:
    """New and changed policy cards: one post each in the channel. People with the AIDL bot get their next card there."""
    from . import aup_store, card_image, teams_bot
    from .admin_setup import started, state
    from .editions import noun
    from .image_cache import predraw
    from .licensing import card_holds
    from .policy_cards import short

    if not started(org):
        return 0
    due = _due_policy(org)
    ns = [n for n in ns if n in due]
    if not ns:
        return 0
    learners = list(_people(org))
    private, channel = teams_bot.split_people(org, learners)
    count = sum(teams_bot.send_next(org, member, ns) for member in private)
    if learners and not channel:  # everyone has it privately: nothing for the channel
        return count
    at_start = state(org).get("teams_policy_welcome") or {}
    holders = [m for m in channel if m.licence_issued]
    held = []
    for n in ns:
        c, item = due[n], aup_store.point_item(n)
        if at_start.get(str(n)) == c["version"]:  # part of the programme they started with
            continue
        kind = f"aup-{n}"
        predraw(card_image.png_for, kind, org)
        text = "Read it and press I agree. It counts towards your AI Driving Licence."
        if holders:
            changed = _seen_before(org, item, c["version"])
            text = (f"Your {noun(org)} {'changed' if changed else 'has added'} a policy card. Please read it and agree"
                    f"{' again' if changed else ''}.")
            if card_holds(c):
                text += " Your licence is on hold until you do."
        if post_once(org, f"aup:{n}:{c['version']}", f"Policy card: {short(org, n)}", text,
                     image=card_image.image_url(kind, org), alt=card_image.alt_text(kind, org),
                     button=("Read & agree →", card_link(org, "me/"))):
            count += 1
            held = holders
    _tell_held(org, held)
    return count


def _seen_before(org: Organization, item: str, version: str) -> bool:
    """Somebody here agreed to an earlier version of this card."""
    from .models import Acknowledgement

    return Acknowledgement.objects.filter(organization_id=str(org.pk), item=item).exclude(version=version).exists()


def _tell_held(org: Organization, members: list[AIDLUser]) -> None:
    """A licence went on hold: tell its owner by email, once a day however many cards changed."""
    from .licensing import is_held

    today = timezone.now().date().isoformat()
    for member in members:
        if not is_held(member, org):
            continue
        try:
            TeamsPost.objects.create(organization_id=str(org.pk), key=f"hold:{member.pk}:{today}")
        except IntegrityError:
            continue
        email(member, "Your AI Driving Licence is on hold",
              "There are new rules to read. Your licence becomes valid again as soon as you finish.", "me/")


def announce_traffic_light(org: Organization) -> int:
    """A new version of the Traffic Light Check, once people have read an older one: one post, and an email to everyone
    whose licence is now on hold. Safe to run again."""
    from . import card_approval, card_image, teams_bot, traffic_lights
    from .admin_setup import started
    from .editions import noun
    from .image_cache import predraw

    version = traffic_lights.version(org)
    if (not started(org) or not card_approval.is_approved(org, "traffic_light")
            or not _seen_before(org, "traffic_light", version)):
        return 0
    private, channel = teams_bot.split_people(org, list(_people(org)))
    count = sum(teams_bot.send_next(org, member) for member in private)
    if not channel:
        return count
    predraw(card_image.png_for, "traffic_light", org)
    if post_once(org, f"tl:{version}", "Traffic Light Check: new version",
                 f"Your {noun(org)} updated the Traffic Light Check. Please read it again. If you already have a licence, "
                 "it is on hold until you do.",
                 image=card_image.image_url("traffic_light", org), alt=card_image.alt_text("traffic_light", org),
                 button=("Read & agree →", card_link(org, "me/"))):
        count += 1
        _tell_held(org, [m for m in channel if m.licence_issued])
    return count


def deliver_policy_cards(org_pk, ns: list[int]) -> int:
    return announce_policy(Organization.objects.get(pk=org_pk), ns)


# ---------- awareness cards ----------

def _post_awareness(org: Organization, card: dict) -> bool:
    from . import card_image
    from .image_cache import predraw

    kind = f"pkg-{card['no']}"
    predraw(card_image.png_for, kind, org)
    return post_once(org, f"pkg:{card['no']}", card["title"], card.get("hook", ""),
                     image=card_image.image_url(kind, org), alt=card["title"],
                     button=("Got it →", card_link(org, f"me/cards/{card['no']}/")))


def _post_todays_cards(org: Organization, members: list[AIDLUser]) -> bool:
    """In a hospital every job has its own cards, so the channel gets one post for everyone whose card arrived, and
    each person's card is on their own page."""
    local = timezone.now() + timedelta(seconds=_tz_offset(org))
    return post_once(org, f"awareness:{local:%Y-%m-%d-%H}", "Your next AI awareness card is here",
                     "Cards differ by job. Open AIDL to read yours. It takes about 30 seconds.",
                     button=("Open AIDL →", card_link(org, "me/")), mention=members)


def sync_package(org: Organization, member: AIDLUser, full: bool = False) -> dict:
    """package_delivery.sync_package for Teams: the same rules (first card now,
    the rest at the plan's cadence, approved cards only, postponed ones at the
    end) with the slots saved here for dispatch() instead of handed to Slack."""
    from . import teams_bot, trial
    from .card_approval import APPROVED, sequence
    from .editions import is_hospital
    from .package_delivery import pause_package, post_times, remaining, within_trial
    from .plans import plan_key, schedule_of

    if not member.licence_issued:
        return {"skipped": "no_licence"}
    if member.slack_left_at:
        return {"skipped": "left"}
    if trial.expired(org):  # nothing is sent or scheduled after the Trial
        pause_package(org, member)
        return {"skipped": "trial_ended"}
    if full:
        pause_package(org, member)
    PackageDelivery.objects.filter(user_id=str(member.pk), status__in=[
        PackageDelivery.Status.CANCELLED, PackageDelivery.Status.FAILED]).delete()
    everything = sequence(org, member=member)
    cards = [c for c in everything if c["approval"] == APPROVED]
    approved = {c["no"] for c in cards}
    PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED).exclude(
        card_no__in=approved).delete()
    rows = list(PackageDelivery.objects.filter(user_id=str(member.pk)))
    have = {r.card_no for r in rows}
    todo = remaining(org, member, [c for c in cards if c["no"] not in have], len(everything), len(rows))
    if not todo:
        return {"sent_now": 0, "scheduled": 0}
    now = timezone.now()
    common = {"organization_id": str(org.pk), "user_id": str(member.pk), "package": plan_key(org)}
    result = {"sent_now": 0, "scheduled": 0}
    if not rows:  # the first card comes right after the licence
        position, card = todo.pop(0)
        PackageDelivery.objects.create(**common, card_no=card["no"], post_order=position, post_at=now,
                                       status=PackageDelivery.Status.SENT)
        if teams_bot.private_ready(org, member):
            teams_bot.send_awareness_card(org, member, card)
        elif not is_hospital(org):  # a hospital's card depends on the job: theirs is on their page
            _post_awareness(org, card)
        result["sent_now"] = 1
    start = max([now] + [r.post_at for r in rows if r.status == PackageDelivery.Status.SCHEDULED])
    slots = within_trial(org, post_times(start, len(todo), schedule_of(org, member), _tz_offset(org)))
    for (position, card), when in zip(todo, slots):
        PackageDelivery.objects.create(**common, card_no=card["no"], post_order=position, post_at=when)
        result["scheduled"] += 1
    return result


def deliver_due(org: Organization, member: AIDLUser | None = None) -> int:
    """Cards whose time has come: they count as received at once, and
    each one is posted in the channel once however many people it's for."""
    from .package_delivery import cancel_after_trial
    from .plans import card_by_no

    cancel_after_trial(org)  # a Trial's cards stop when the Trial ends
    rows = PackageDelivery.objects.filter(organization_id=str(org.pk), status=PackageDelivery.Status.SCHEDULED,
                                          post_at__lte=timezone.now())
    if member is not None:
        rows = rows.filter(user_id=str(member.pk))
    rows = list(rows)
    PackageDelivery.objects.filter(pk__in=[r.pk for r in rows]).update(status=PackageDelivery.Status.SENT)
    from . import teams_bot
    from .editions import is_hospital

    hospital, waiting = is_hospital(org), {}
    for no in sorted({r.card_no for r in rows}):
        card = card_by_no(no)
        if card is None:
            continue
        members = list(AIDLUser.objects.filter(pk__in=[r.user_id for r in rows if r.card_no == no]))
        private, channel = teams_bot.split_people(org, members)
        for member in private:
            teams_bot.send_awareness_card(org, member, card)
        if hospital:
            waiting.update({m.pk: m for m in channel})
        elif channel or not members:  # the rest, as before: one post in the channel
            _post_awareness(org, card)
    if waiting and member is None:  # with `member` they are looking at their page already
        _post_todays_cards(org, list(waiting.values()))
    return len(rows)


def post_policy_awareness(org: Organization) -> int:
    """The AI policy's approved awareness cards, once somebody holds a licence."""
    from . import card_image
    from .policy_awareness import approved

    if not _people(org).filter(licence_issued=True).exists():
        return 0
    from . import teams_bot

    count = 0
    holders = list(_people(org).filter(licence_issued=True))
    private, channel = teams_bot.split_people(org, holders)
    for c in approved(org):
        kind = f"paw-{c['id']}"
        for member in private:
            count += teams_bot.send_policy_awareness_card(org, member, c) == "sent"
        if not channel:
            continue
        count += post_once(org, f"paw:{c['id']}", f"AI awareness: {c['title']}", image=card_image.image_url(kind, org),
                           alt=c["title"], button=("Got it →", card_link(org, "me/")))
    return count


# ---------- reminders and alerts ----------

def send_reminders(org: Organization, now=None) -> int:
    """One reminder per card, 7 days after it was sent, @mentioning who hasn't
    acknowledged it."""
    from .card_ack import REMIND_AFTER, _active_rows, card_title

    now = now or timezone.now()
    by_card: dict[str, list[PackageDelivery]] = {}
    for row in _active_rows(org).filter(acked_at__isnull=True, reminded_at__isnull=True, post_at__lte=now - REMIND_AFTER):
        by_card.setdefault(row.card_no, []).append(row)
    sent = 0
    for no, rows in by_card.items():
        from . import teams_bot

        people = list(AIDLUser.objects.filter(pk__in=[r.user_id for r in rows]))
        private, channel = teams_bot.split_people(org, people)
        for member in private:
            teams_bot.send_reminder(org, member, f"remind:{no}", f"Reminder: {card_title(no)}",
                                    "Have you read this one? It takes about 30 seconds.", button=False)
        if channel and not post(org, f"Reminder: {card_title(no)}", "Have you read this one? It takes about 30 seconds.",
                                button=("Got it →", card_link(org, f"me/cards/{no}/")), mention=channel).get("ok"):
            continue
        PackageDelivery.objects.filter(pk__in=[r.pk for r in rows]).update(reminded_at=now)
        sent += len(rows)
    return sent


def remind_person(org: Organization, admin: AIDLUser, user_id: str) -> bool:
    """⏰ Remind in the Admin Center."""
    from .admin_setup import state, update
    from .card_ack import card_title, overdue_rows

    member = AIDLUser.objects.filter(pk=user_id, organization_id=str(org.pk)).first()
    row = next((r for r in overdue_rows(org) if r.user_id == user_id), None)
    if member is None or row is None:
        return False
    row.reminded_by = admin.full_name or admin.email
    row.save(update_fields=["reminded_by"])
    title = card_title(row.card_no)
    from . import teams_bot

    note = f"{row.reminded_by} (your AIDL admin) asked you to take a look at this card."
    if teams_bot.private_ready(org, member):
        ok = teams_bot.send_reminder(org, member, f"remind:{row.card_no}:{timezone.now().date().isoformat()}",
                                     f"Reminder: {title}", note, button=False) in ("sent", "duplicate")
    else:
        ok = post(org, f"Reminder: {title}", note, button=("Got it →", card_link(org, f"me/cards/{row.card_no}/")),
                  mention=[member]).get("ok")
    email(member, f"Reminder: {title}", f"{row.reminded_by} (your AIDL admin) asked you to take a look at this card.",
          f"me/cards/{row.card_no}/")
    reminded = dict(state(org).get("ack_reminded") or {})
    reminded[user_id] = {"by": str(admin.pk), "at": timezone.now().isoformat()}
    update(org, ack_reminded=reminded)
    return bool(ok)


def after_ack(org: Organization, member: AIDLUser, title: str) -> None:
    from .card_ack import prefs_for

    for admin in _admins(org):
        if prefs_for(org, admin)["live"] == "every":
            email(admin, f"{member.full_name or member.email} acknowledged a card", f"They acknowledged: {title}", "admin/")


def send_overdue_alerts(org: Organization) -> int:
    """Once a day, to the admins who chose it. By email: names don't belong in the channel."""
    from .card_ack import admin_stats, prefs_for

    late = admin_stats(org)["overdue"]
    if not late:
        return 0
    try:
        TeamsPost.objects.create(organization_id=str(org.pk), key=f"overdue:{timezone.now().date().isoformat()}")
    except IntegrityError:
        return 0
    lines = "\n".join(f"- {p['name']}: {p['title']}" for p in late[:20])
    return sum(email(a, "AIDL: people overdue on their cards",
                     f"Reminded 3+ days ago, still not acknowledged:\n{lines}", "admin/")
               for a in _admins(org) if prefs_for(org, a)["late"] == "alert")


# ---------- who is in the programme ----------

def _new_member(org: Organization, person: dict) -> AIDLUser:
    return AIDLUser.objects.create(microsoft_id=person["user_id"], email=person.get("email", ""),
                                   full_name=person.get("full_name", ""), provider="teams",
                                   enroll_as=AIDLUser.EnrollAs.ORGANIZATION, role=AIDLUser.Role.LEARNER,
                                   organization_id=str(org.pk), organization_name=org.name,
                                   teams_team_id=org.teams_team_id, teams_channel_id=channel_id(org))


def join(org: Organization, person: dict, token: str = "") -> AIDLUser | None:
    """Someone is in the Team: make them part of the programme. None if the plan
    is full (they're taken out of the Team, as in Slack) or they're in another
    organization."""
    from .admin_setup import started
    from .package_delivery import sync_package as sync
    from .plans import can_join, usage

    member = AIDLUser.objects.filter(microsoft_id=person["user_id"]).first()
    if member is not None and member.organization_id not in ("", str(org.pk)):
        return None
    if member is None and person.get("email"):
        member = AIDLUser.objects.filter(email__iexact=person["email"], organization_id=str(org.pk)).first()
    if not can_join(org, member):
        from .microsoft_auth import remove_team_member
        from .slack_onboarding import primary_admin

        token = token or token_for(org)
        if token:
            remove_team_member(token, org.teams_team_id, person["user_id"])
        u = usage(org)
        owner = primary_admin(org)
        if owner is not None:
            email(owner, "AIDL: your plan is full",
                  f"{person.get('full_name') or 'Someone'} was added to the AIDL team, but your {u['label']} plan is "
                  f"full ({u['used']} of {u['limit']} users), so AIDL removed them again. To add them, remove someone "
                  "who hasn't earned a licence yet, or upgrade.", "admin/")
        return None
    if member is None:
        member = _new_member(org, person)
    else:
        member.organization_id, member.organization_name = str(org.pk), org.name
        fields = ["organization_id", "organization_name", "updated_at"]
        if member.slack_left_at:  # added back: the licence and cards come back with them
            member.slack_left_at = None
            fields.append("slack_left_at")
        member.save(update_fields=fields)
        if member.licence_issued and member.role != AIDLUser.Role.ADMIN:
            sync(org, member)
        return member
    if started(org):
        welcome_one(org, member)
    return member


def welcome_one(org: Organization, member: AIDLUser, note: str = "") -> None:
    """Their own Welcome post and email (someone who joins a running programme)."""
    from . import teams_bot

    if teams_bot.private_ready(org, member):
        teams_bot.send_welcome(org, member, note)
    else:
        post(org, f"Welcome to your AI Driving Licence, {(member.full_name or 'there').split()[0]}",
             "Create your licence, learn the rules, agree, and it becomes valid. It takes about 10 minutes.", button=("Let's go →", card_link(org, "me/")), mention=[member])
    email(member, "Your AI Driving Licence",
          f"{note}You've joined {org.name}'s AI Driving Licence programme. It takes about 10 minutes.", "me/")


def demoted(org: Organization, by: AIDLUser, member: AIDLUser) -> str:
    """An admin was just made a team member. With a free seat they're welcomed like
    any new joiner; without one they're taken out of the Team. Returns the message
    for the admin who removed them."""
    from .admin_setup import started
    from .microsoft_auth import remove_team_member, team_roster
    from .package_delivery import sync_package
    from .plans import seat_holders, user_limit

    # Only admins' logins are kept, and AIDL mustn't keep posting as this person.
    member.ms_refresh_token = ""
    member.save(update_fields=["ms_refresh_token", "updated_at"])
    forget_token(org)
    name = member.full_name or member.email
    notice = f"Your AIDL admin access for {org.name} was removed by {by.full_name or by.email}. "

    if member.slack_left_at is None and seat_holders(org).count() > user_limit(org):
        token = token_for(org)
        gone = bool(token) and remove_team_member(token, org.teams_team_id, member.microsoft_id)
        if gone:
            roster = team_roster(token, org.teams_team_id)
            gone = not any(p["user_id"] == member.microsoft_id for p in roster or [])
        left(org, member)
        email(member, "AIDL: your admin access was removed",
              notice + "Your company's plan has no free seat, so you're no longer in the AIDL programme.")
        if gone:
            return (f"✓ {name} is no longer an admin. Your plan has no free seat, so they were also removed "
                    "from the AIDL team.")
        return (f"✓ {name} is no longer an admin and has no seat in your plan, but Microsoft didn't let AIDL remove "
                "them from the AIDL team. Please remove them in Teams.")

    if member.slack_left_at is None:
        if member.licence_issued:
            sync_package(org, member)
            email(member, "AIDL: your admin access was removed", notice + "You're now a team member.", "me/")
        elif started(org):
            welcome_one(org, member, notice)
        else:
            email(member, "AIDL: your admin access was removed",
                  notice + "You're now a team member. You'll get your welcome when the programme starts.", "me/")
    return f"✓ {name} is no longer an admin. They're now a team member and use one of your plan's seats."


def left(org: Organization, member: AIDLUser) -> None:
    """Out of the Team: licence suspended, cards stopped. A licence they earned
    keeps holding its seat (plans.seat_holders)."""
    from .package_delivery import pause_package

    member.slack_left_at = timezone.now()
    member.save(update_fields=["slack_left_at", "updated_at"])
    pause_package(org, member)


def sync_team(org: Organization, token: str = "") -> dict:
    """Compare the Team's members with AIDL's list. Only a list Microsoft really
    returned counts: a failed call must never take people out of the programme."""
    from .microsoft_auth import team_roster

    token = token or token_for(org)
    if not token or not org.teams_team_id:
        return {"skipped": "not_connected"}
    roster = team_roster(token, org.teams_team_id)
    if not roster:
        return {"skipped": "no_list"}
    ids = {p["user_id"] for p in roster}
    known = {u.microsoft_id: u for u in AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True)}
    out = {"joined": 0, "left": 0}
    for person in roster:
        if "guest" in person["roles"]:
            continue
        member = known.get(person["user_id"])
        if member is None or member.slack_left_at:
            out["joined"] += join(org, person, token) is not None
    for microsoft_id, member in known.items():
        if (microsoft_id not in ids and ":" not in microsoft_id and not microsoft_id.startswith("local")
                and member.role != AIDLUser.Role.ADMIN and not member.slack_left_at):
            left(org, member)
            out["left"] += 1
    return out


def remove_member(org: Organization, by: AIDLUser, user_id: str) -> tuple[bool, str]:
    from .microsoft_auth import remove_team_member

    target = AIDLUser.objects.filter(pk=user_id, organization_id=str(org.pk), is_active=True).first()
    if target is None or target.role == AIDLUser.Role.ADMIN:
        return False, "That person isn't a team member."
    if target.slack_left_at:
        return False, f"{target.full_name or target.email} was already removed."
    token = token_for(org)
    if not token or not remove_team_member(token, org.teams_team_id, target.microsoft_id):
        return False, "Microsoft didn't let AIDL remove them from the team. Please try again."
    left(org, target)
    email(target, "AIDL", f"You've been removed from {org.name}'s AIDL programme by {by.full_name or by.email}. "
                          "Your AIDL cards have stopped.")
    name = target.full_name or target.email
    if target.licence_issued:
        return True, (f"{name} was removed. Their licence {target.licence_number} is suspended and still counts "
                      "toward your plan. Adding them back restores it.")
    return True, f"{name} was removed and their seat is free again."


# ---------- the hourly job ----------

def dispatch(org: Organization) -> dict:
    """Everything that happens on its own. Each part is safe to run again."""
    from .admin_setup import started, update
    from .card_approval import remind

    from .trial import close_trial

    update(org, teams_dispatched_at=timezone.now().isoformat())
    ensure_home(org)
    out = {"team": sync_team(org)}
    if not started(org):
        return out
    out["trial_closed"] = close_trial(org)
    out["cards"] = deliver_due(org)
    out["traffic_light"] = announce_traffic_light(org)
    out["policy"] = announce_policy(org, sorted(_due_policy(org)))
    out["awareness"] = post_policy_awareness(org)
    out["reminders"] = send_reminders(org)
    out["overdue"] = send_overdue_alerts(org)
    out["approval_reminders"] = remind(org)
    from . import licence_renewal, nuggets

    out["nuggets"] = nuggets.dispatch(org)
    out["renewals"] = licence_renewal.process_renewals(org)
    from . import teams_bot

    if teams_bot.enabled(org):
        out["private"] = teams_bot.maintain(org)
    return out


def teams_organizations():
    return Organization.objects.filter(is_active=True, slack_team_id="").exclude(teams_team_id="")


def dispatch_all() -> dict:
    out = {}
    for org in teams_organizations():
        try:
            out[org.name] = dispatch(org)
        except Exception:  # noqa: BLE001 — one company's problem must not stop the others
            logger.exception("teams dispatch failed for org %s", org.pk)
            out[org.name] = {"error": True}
    return out


def dispatch_if_due(org: Organization) -> None:
    """Pages call this, so cards still go out if the hourly job isn't running."""
    from datetime import datetime

    from .admin_setup import state
    from .slack_modals import in_background

    last = state(org).get("teams_dispatched_at")
    try:
        if last and timezone.now() - datetime.fromisoformat(last) < DISPATCH_EVERY:
            return
    except ValueError:
        pass
    in_background(dispatch, org)
