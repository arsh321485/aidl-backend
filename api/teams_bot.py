"""Private messages to individual Teams learners from the AIDL bot (Azure Bot, single tenant).

The rules (cards, approvals, licences, plans, acknowledgements) are the modules Slack and the web
pages already use; this file only carries a card to one person's private chat and brings their
button press back:

    channel post, @mentions   ->  one private card per learner (send_private)
    web page "I agree"        ->  Action.Execute "agree" (acknowledge, the same function)
    web page "Got it"         ->  Action.Execute "ack" (PackageDelivery.acked_at, per learner)

OFF unless settings.TEAMS_BOT_ENABLED, and only for organizations whose Microsoft tenant is in
TEAMS_BOT_ALLOWED_TENANTS. Nobody is messaged until they installed / opened the bot themselves: only
then does Microsoft give AIDL a private conversation to send into (TeamsBotConversation).

Every inbound request must carry Microsoft's signed Bot Framework token (verify_token). Who pressed a
button is read from that verified activity (from.aadObjectId), never from the card's own data.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from urllib.parse import urlsplit

import jwt
import requests
from django.conf import settings
from django.db import IntegrityError
from django.utils import timezone

from .models import AIDLUser, Organization, PackageDelivery, TeamsBotConversation, TeamsBotMessage

logger = logging.getLogger(__name__)

OPENID_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
ISSUER = "https://api.botframework.com"
TOKEN_SCOPE = "https://api.botframework.com/.default"
MAX_ATTEMPTS = 5
RETRY_AFTER = timedelta(minutes=10)
STALE_PENDING = timedelta(minutes=5)  # a send that never finished (a crash) may be taken over
SERVICE_HOSTS = (".trafficmanager.net", ".botframework.com", ".microsoft.com", ".skype.com")  # where the bot's token may go

_jwks: dict = {"client": None, "url": ""}
_token: dict = {"value": "", "expires": 0.0}


# ---------- switches ----------

def configured() -> bool:
    return bool(settings.TEAMS_BOT_APP_ID and settings.TEAMS_BOT_APP_PASSWORD and settings.TEAMS_BOT_TENANT_ID)


def enabled(org: Organization | None = None) -> bool:
    """Private delivery is on: the flag, the bot's own credentials, and (given an org) its tenant is allowed."""
    if not (settings.TEAMS_BOT_ENABLED and configured()):
        return False
    if org is None:
        return True
    from .teams_channel import is_teams

    if not is_teams(org):
        return False
    return not settings.TEAMS_BOT_ALLOWED_TENANTS or (org.ms_tenant_id or "").lower() in settings.TEAMS_BOT_ALLOWED_TENANTS


# ---------- Microsoft's signature on what comes in ----------

def _signing_key(token: str):
    """The public key Microsoft signed this token with (their published list, cached)."""
    from jwt import PyJWKClient

    if _jwks["client"] is None:
        meta = requests.get(OPENID_URL, timeout=10)
        meta.raise_for_status()
        _jwks["client"] = PyJWKClient(meta.json()["jwks_uri"], cache_keys=True, lifespan=6 * 3600)
    return _jwks["client"].get_signing_key_from_jwt(token).key


def verify_token(header: str, activity: dict) -> bool:
    """True only for a token Microsoft's Bot Framework signed for THIS bot and THIS serviceUrl."""
    if not header.lower().startswith("bearer ") or not configured():
        return False
    token = header[7:].strip()
    try:
        claims = jwt.decode(token, _signing_key(token), algorithms=["RS256"], audience=settings.TEAMS_BOT_APP_ID,
                            issuer=ISSUER, leeway=300, options={"require": ["exp", "iss", "aud"]})
    except Exception as exc:  # noqa: BLE001 — a bad token, an unreachable key list: refuse either way
        logger.warning("teams bot token refused: %s", type(exc).__name__)
        return False
    service_url = str(activity.get("serviceUrl") or "").rstrip("/")
    return bool(service_url) and str(claims.get("serviceurl") or "").rstrip("/") == service_url


# ---------- talking to Microsoft ----------

def bot_token() -> str:
    """AIDL's own bot token (client credentials, the bot's tenant). Cached until shortly before it ends."""
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    if not configured():
        return ""
    try:
        resp = requests.post(
            f"https://login.microsoftonline.com/{settings.TEAMS_BOT_TENANT_ID}/oauth2/v2.0/token",
            data={"grant_type": "client_credentials", "client_id": settings.TEAMS_BOT_APP_ID,
                  "client_secret": settings.TEAMS_BOT_APP_PASSWORD, "scope": TOKEN_SCOPE}, timeout=20)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 — never log the response: it may carry the secret's context
        logger.warning("teams bot token request failed: %s", type(exc).__name__)
        return ""
    _token["value"] = data.get("access_token", "")
    _token["expires"] = time.time() + float(data.get("expires_in") or 3600)
    return _token["value"]


def _safe_service_url(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and bool(parts.hostname) and any(
        parts.hostname == h.lstrip(".") or parts.hostname.endswith(h) for h in SERVICE_HOSTS)


def _post_activity(conv: TeamsBotConversation, activity: dict, sleep: bool) -> tuple[str, str, str]:
    """(outcome, activity id, error). outcome: sent | retry | blocked | failed."""
    if not _safe_service_url(conv.service_url):
        return "blocked", "", "service_url_not_allowed"
    token = bot_token()
    if not token:
        return "retry", "", "no_bot_token"
    url = f"{conv.service_url.rstrip('/')}/v3/conversations/{conv.conversation_id}/activities"
    error = "no_attempt"
    for attempt in range(3 if sleep else 1):
        try:
            resp = requests.post(url, headers={"Authorization": f"Bearer {token}"}, json=activity, timeout=30)
        except requests.RequestException as exc:
            error = type(exc).__name__
        else:
            if resp.status_code < 300:
                return "sent", (resp.json() if resp.content else {}).get("id", ""), ""
            error = f"http_{resp.status_code}"
            logger.warning("teams bot send HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
            if resp.status_code in (403, 404):  # uninstalled / blocked / chat gone
                return "blocked", "", error
            if resp.status_code == 401:
                _token["value"] = ""
                token = bot_token()
            elif resp.status_code not in (429, 500, 502, 503, 504):
                return "failed", "", error
            if sleep and attempt < 2:
                time.sleep(min(int(resp.headers.get("Retry-After") or attempt + 1), 5))
                continue
        if sleep and attempt < 2:
            time.sleep(attempt + 1)
    return "retry", "", error


# ---------- who has a private chat ----------

def conversation_for(member: AIDLUser) -> TeamsBotConversation | None:
    return TeamsBotConversation.objects.filter(user_id=str(member.pk), active=True).first()


def private_ready(org: Organization, member: AIDLUser) -> bool:
    return enabled(org) and conversation_for(member) is not None


def split_people(org: Organization, people) -> tuple[list[AIDLUser], list[AIDLUser]]:
    """(people with a private chat, people who still get the channel post)."""
    people = list(people)
    if not enabled(org):
        return [], people
    chats = set(TeamsBotConversation.objects.filter(
        user_id__in=[str(p.pk) for p in people], active=True).values_list("user_id", flat=True))
    return [p for p in people if str(p.pk) in chats], [p for p in people if str(p.pk) not in chats]


def coverage(org: Organization) -> dict | None:
    """For the Admin Center: which learners have opened the AIDL bot (cards come privately) and which haven't (their
    cards stay in the channel). None when the private bot isn't switched on for this organization."""
    if not enabled(org):
        return None
    from .licensing import learners

    has, lacks = split_people(org, learners(org).order_by("created_at"))
    name = lambda p: p.full_name or p.email  # noqa: E731
    return {"with": [name(p) for p in has], "without": [name(p) for p in lacks], "total": len(has) + len(lacks)}


def _learner(activity: dict) -> tuple[AIDLUser | None, Organization | None]:
    """The learner this verified activity is from, in a tenant that may use the bot. Never from card data."""
    from .org_service import get_organization_for_user

    aad = str((activity.get("from") or {}).get("aadObjectId") or "").strip()
    tenant = str(((activity.get("channelData") or {}).get("tenant") or {}).get("id")
                 or (activity.get("conversation") or {}).get("tenantId") or "").strip().lower()
    if not aad or not tenant:
        return None, None
    user = AIDLUser.objects.filter(microsoft_id=aad, is_active=True).first()
    org = get_organization_for_user(user) if user is not None else None
    if user is None or org is None or not enabled(org) or (org.ms_tenant_id or "").lower() != tenant:
        return None, None
    return user, org


def capture(activity: dict, user: AIDLUser, org: Organization) -> TeamsBotConversation | None:
    """Remember this person's private chat (from any activity they sent in it). Only a 1:1 chat counts."""
    conversation = activity.get("conversation") or {}
    if str(conversation.get("conversationType") or "personal") != "personal" or conversation.get("isGroup"):
        return None
    service_url, conversation_id = str(activity.get("serviceUrl") or ""), str(conversation.get("id") or "")
    if not conversation_id or not _safe_service_url(service_url):
        return None
    fields = {"organization_id": str(org.pk), "aad_object_id": user.microsoft_id,
              "tenant_id": (org.ms_tenant_id or "").lower(), "service_url": service_url,
              "conversation_id": conversation_id, "active": True}
    conv, created = TeamsBotConversation.objects.get_or_create(user_id=str(user.pk), defaults=fields)
    if not created:
        was_active = conv.active
        for k, v in fields.items():
            setattr(conv, k, v)
        conv.save()
        if not was_active:  # reinstalled: what couldn't be delivered goes out again
            TeamsBotMessage.objects.filter(user_id=str(user.pk), status=TeamsBotMessage.Status.BLOCKED).update(
                status=TeamsBotMessage.Status.FAILED, next_try_at=timezone.now())
    return conv


def forget(user: AIDLUser) -> None:
    TeamsBotConversation.objects.filter(user_id=str(user.pk)).update(active=False)


# ---------- cards ----------

def _card(title: str, text: str = "", image: str = "", alt: str = "", actions: list[dict] | None = None) -> dict:
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}]
    if text:
        body.append({"type": "TextBlock", "text": text, "wrap": True})
    if image:
        body.append({"type": "Image", "url": image, "altText": alt or title, "size": "Stretch"})
    card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
            "body": body, "msteams": {"width": "Full"}}
    if actions:
        card["actions"] = actions
    return card


def execute(title: str, verb: str, **data) -> dict:
    return {"type": "Action.Execute", "title": title, "verb": verb, "data": data}


def open_url(title: str, url: str) -> dict:
    return {"type": "Action.OpenUrl", "title": title, "url": url}


def _activity(card: dict, title: str) -> dict:
    return {"type": "message", "summary": title[:100], "text": "",
            "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def progress_elements(p: dict) -> list[dict]:
    """The learner's progress as a bar (two coloured columns) with the numbers written under it."""
    cells = [{"type": "Column", "width": w, "style": style, "items": [{"type": "TextBlock", "text": " ", "size": "Small"}]}
             for w, style in ((p["percent"], "good"), (100 - p["percent"], "emphasis")) if w > 0]
    from .learner_progress import line

    return [{"type": "ColumnSet", "columns": cells, "spacing": "Medium"},
            {"type": "TextBlock", "text": f"Your progress: {line(p)}", "size": "Small", "isSubtle": True, "wrap": True,
             "spacing": "Small"}]


def done_card(title: str, note: str, image: str = "", alt: str = "", progress: dict | None = None) -> dict:
    """What a card turns into once its button was pressed (Teams replaces the card in place). A card that was
    accepted keeps its picture, so the chat stays a place to look it up again (as Slack's cards do), and shows
    how far along the learner is."""
    card = _card(title, f"✅ {note}", image=image, alt=alt)
    if progress and progress.get("total"):
        card["body"] += progress_elements(progress)
    return card


# ---------- sending one card to one person ----------

def _finish(row: TeamsBotMessage, outcome: str, activity_id: str, error: str, conv: TeamsBotConversation | None) -> str:
    row.last_error = error[:255]
    if outcome == "sent":
        row.status, row.activity_id, row.next_try_at = TeamsBotMessage.Status.SENT, activity_id, None
    elif outcome == "blocked":
        row.status, row.next_try_at = TeamsBotMessage.Status.BLOCKED, None
        if conv is not None and error != "service_url_not_allowed":
            TeamsBotConversation.objects.filter(pk=conv.pk).update(active=False)
    else:
        row.attempts += 1
        if outcome == "failed" or row.attempts >= MAX_ATTEMPTS:
            row.status, row.next_try_at = TeamsBotMessage.Status.GAVE_UP, None
        else:
            row.status, row.next_try_at = TeamsBotMessage.Status.FAILED, timezone.now() + RETRY_AFTER * row.attempts
    row.save()
    return {"sent": "sent", "blocked": "blocked"}.get(outcome, row.status)


def _attempt(row: TeamsBotMessage, conv: TeamsBotConversation, sleep: bool) -> str:
    outcome, activity_id, error = _post_activity(conv, json.loads(row.payload), sleep)
    return _finish(row, outcome, activity_id, error, conv)


def send_private(org: Organization, member: AIDLUser, key: str, title: str, text: str = "", *, image: str = "",
                 alt: str = "", actions: list[dict] | None = None, sleep: bool = True) -> str:
    """One card to one person, once. 'sent', 'duplicate' (already sent), 'no_chat' (they haven't opened the
    bot: use the channel), or what happened ('failed' = will be retried, 'blocked', 'gave_up')."""
    if not enabled(org):
        return "no_chat"
    conv = conversation_for(member)
    if conv is None:
        return "no_chat"
    payload = json.dumps(_activity(_card(title, text, image, alt, actions), title))
    try:
        row = TeamsBotMessage.objects.create(organization_id=str(org.pk), user_id=str(member.pk), key=key,
                                             payload=payload, status=TeamsBotMessage.Status.PENDING)
    except IntegrityError:
        row = TeamsBotMessage.objects.get(user_id=str(member.pk), key=key)
        return "duplicate" if row.status == TeamsBotMessage.Status.SENT else "duplicate_" + row.status
    return _attempt(row, conv, sleep)


def retry_failed(org: Organization, sleep: bool = False) -> int:
    """Sends that failed for a reason that may pass (Microsoft busy, a bad moment): try again, a few times."""
    if not enabled(org):
        return 0
    now = timezone.now()
    sent = 0
    rows = TeamsBotMessage.objects.filter(organization_id=str(org.pk), status=TeamsBotMessage.Status.FAILED,
                                          next_try_at__lte=now)
    for row in list(rows):
        # take it (two runs at once must not both send)
        if TeamsBotMessage.objects.filter(pk=row.pk, status=TeamsBotMessage.Status.FAILED).update(
                status=TeamsBotMessage.Status.PENDING) != 1:
            continue
        row.refresh_from_db()
        member = AIDLUser.objects.filter(pk=row.user_id).first()
        conv = conversation_for(member) if member is not None else None
        if conv is None:
            _finish(row, "blocked", "", "no_chat", None)
            continue
        sent += _attempt(row, conv, sleep) == "sent"
    stale = now - STALE_PENDING  # a send that died halfway is tried again, not forgotten
    TeamsBotMessage.objects.filter(organization_id=str(org.pk), status=TeamsBotMessage.Status.PENDING,
                                   updated_at__lte=stale).update(status=TeamsBotMessage.Status.FAILED, next_try_at=now)
    return sent


# ---------- the learner's cards (same rules as the web pages) ----------

def _first(user: AIDLUser) -> str:
    return (user.full_name or "there").split()[0]


def _start_buttons(user: AIDLUser) -> list[dict]:
    if user.avatar_data:
        return [execute("Let's go →", "start")]
    return [execute("Create my licence", "start"), execute("Read the rules first", "later")]


def send_welcome(org: Organization, user: AIDLUser, note: str = "", sleep: bool = True) -> str:
    return send_private(org, user, "welcome", f"Welcome to your AI Driving Licence, {_first(user)}",
                        f"{note}Create your licence, learn the rules, agree, and it becomes valid. It takes about 10 minutes.",
                        actions=_start_buttons(user), sleep=sleep)


def _reading(org: Organization, user: AIDLUser, item: str) -> dict | None:
    """The card someone reads now: {key, title, text, image, alt, actions}. Its quick check comes first: the answers are
    buttons, and the agree button only shows once they chose the right one. None if the card isn't in use."""
    from . import aup_store, card_image, licensing, quick_checks
    from .employee_flow import update_note
    from .image_cache import predraw
    from .policy_cards import changed_lines, short

    if item in ("traffic_light", "highway_code"):
        version, kind = licensing.item_version(org, item), item
        key = item if version == licensing.ACK_VERSION else f"{item}:{version}"
        title = {"traffic_light": "Traffic Light Check", "highway_code": "The Highway Code"}[item]
        text, changed = "Take a look, then press Got it.", []
        agree = execute("✅ Got it", "onboard", item=item, version=version)
        note = update_note(user, org, item) if item == "traffic_light" else ""
    else:
        n = int(item[4:]) if aup_store.is_point_item(item) else 0
        version, kind = aup_store.required_points(org).get(n), f"aup-{n}"
        if not version:
            return None
        key, title = f"aup:{n}:{version}", f"Policy card: {short(org, n)}"
        text, changed = "Read it and press I agree. It counts towards your AI Driving Licence.", changed_lines(org, user, n)
        agree, note = execute("✅ I agree", "agree", n=n, version=version), update_note(user, org, item)
    parts = [note or text, "\n".join(["**What changed**", *(f"- {x}" for x in changed)]) if changed else ""]
    q, actions = quick_checks.for_item(user, org, item), [agree]
    if q is not None:
        parts.append(f"**Quick check:** {q['question']}")
        if quick_checks.passed(user, org, item):
            parts.append(f"✅ Correct. {q['why']}")
        else:  # `why` tells the answer, so it only shows after a try
            parts.append(f"Not that one. {q['why']} Try again." if q["tried"] else "Choose an answer to continue.")
            actions = [execute(text_, "check", item=item, choice=i) for i, text_ in enumerate(q["options"])
                       if i not in q["tried"]]
    predraw(card_image.png_for, kind, org)
    return {"key": key, "title": title, "text": "\n\n".join(p for p in parts if p), "image": card_image.image_url(kind, org),
            "alt": card_image.alt_text(kind, org), "actions": actions}


def _send_reading(org: Organization, user: AIDLUser, item: str, sleep: bool) -> str:
    c = _reading(org, user, item)
    return "no_card" if c is None else send_private(org, user, c.pop("key"), c.pop("title"), c.pop("text"), **c, sleep=sleep)


def _in_place(c: dict) -> dict:
    return _card(c["title"], c["text"], c["image"], c["alt"], c["actions"])


def send_policy_card(org: Organization, user: AIDLUser, n: int, version: str, sleep: bool = True) -> str:
    return _send_reading(org, user, f"aup_{n}", sleep)


def send_onboarding_card(org: Organization, user: AIDLUser, item: str, sleep: bool = True) -> str:
    return _send_reading(org, user, item, sleep)


def send_next(org: Organization, user: AIDLUser, ns: list[int] | None = None) -> bool:
    """The card this person should read now, if they started and don't have it yet. True if it went out. With `ns`:
    only when it is one of these policy cards."""
    from . import aup_store
    from .employee_flow import policy_order, stage

    now = stage(user, org)
    if not user.slack_onboarded_at or now in ("welcome", "avatar", "licence"):
        return False
    if ns is not None and (now != "policy" or policy_order(user, org)[0] not in ns):
        return False
    return "sent" in [v for k, v in advance(org, user).items() if k in ("traffic_light", "highway_code") or k[:4] == "aup:"]


def send_awareness_card(org: Organization, user: AIDLUser, card: dict, sleep: bool = True) -> str:
    from . import card_image
    from .image_cache import predraw

    kind = f"pkg-{card['no']}"
    predraw(card_image.png_for, kind, org)
    return send_private(org, user, f"pkg:{card['no']}", card["title"], card.get("hook", ""),
                        image=card_image.image_url(kind, org), alt=card["title"],
                        actions=[execute("✅ Got it", "ack", no=str(card["no"]))], sleep=sleep)


def send_policy_awareness_card(org: Organization, user: AIDLUser, c: dict, sleep: bool = True) -> str:
    from . import card_image
    from .image_cache import predraw

    kind = f"paw-{c['id']}"
    predraw(card_image.png_for, kind, org)
    return send_private(org, user, f"paw:{c['id']}", f"AI awareness: {c['title']}", "",
                        image=card_image.image_url(kind, org), alt=c["title"],
                        actions=[execute("✅ Got it", "paw", id=str(c["id"]))], sleep=sleep)


def send_reminder(org: Organization, user: AIDLUser, key: str, title: str, text: str, sleep: bool = True,
                  button: bool = True) -> str:
    """A reminder is its own message each time `key` changes (one per card, or per day for 'everything')."""
    return send_private(org, user, key, title, text, actions=[execute("Show me", "resend")] if button else None,
                        sleep=sleep)


def _licence_card(org: Organization, user: AIDLUser, sleep: bool) -> str:
    from . import licence_image
    from .avatar import start_url

    if not user.avatar_data:  # the licence picture needs their avatar: ask once, the licence follows
        return send_private(org, user, "avatar", "One last step: create your avatar",
                            "Your licence shows your avatar. It takes a minute.",
                            actions=[open_url("Create my avatar", start_url(user))], sleep=sleep)
    from . import learner_progress, rewards

    version = licence_image.url_version(user, org)
    well_done = (f"Well done, {_first(user)}. Valid until {user.licence_expires_at:%d %b %Y}."
                 if user.licence_expires_at else f"Well done, {_first(user)}.")
    p = learner_progress.summary(user, org)
    return send_private(org, user, f"licence:{user.licence_number}", "🪪 Your AI Driving Licence is ready",
                        f"{well_done}\n\n{learner_progress.bar(p['percent'])} {learner_progress.line(p)}"
                        if p["total"] else well_done,
                        image=licence_image.image_url(user.licence_number, version=version), alt="AI Driving Licence",
                        actions=[open_url("Download", licence_image.image_url(user.licence_number, download=True,
                                                                              version=version)),
                                 open_url("Share", licence_image.share_url(user.licence_number)),
                                 *([open_url("🎁 Your rewards", rewards.start_url(user))]
                                   if rewards.can_open(user) else [])], sleep=sleep)


def _provisional_card(org: Organization, user: AIDLUser, sleep: bool) -> str:
    from . import aup_store, licence_image
    from .image_cache import predraw

    n = len(aup_store.required_points(org))
    then = f" and agreed to {n} policy card{'' if n == 1 else 's'}" if n else ""
    predraw(licence_image.provisional_png, user, org)
    return send_private(org, user, "provisional", f"This is your provisional licence, {_first(user)}",
                        f"The L means you are still learning. It becomes valid once you have read the road rules{then}.",
                        image=licence_image.provisional_url(user, org),
                        alt="Provisional AI Driving Licence, not valid yet", sleep=sleep)


def advance(org: Organization, user: AIDLUser, sleep: bool = True) -> dict:
    """Send what this person should have next, whatever step they're on. Safe to run again: every card has a
    key, so nothing is sent twice. Used after each button and by the hourly job (approvals, new policy cards)."""
    from . import admin_setup, card_approval
    from .avatar import start_url
    from .employee_flow import policy_order, stage
    from .licensing import issue_licence_if_ready

    out: dict = {}
    if user.role == AIDLUser.Role.ADMIN or user.slack_left_at or not admin_setup.started(org):
        return out
    if not user.slack_onboarded_at:
        return out  # they haven't pressed Let's go
    now = stage(user, org)
    if now == "avatar":
        out["avatar"] = send_private(
            org, user, "create", "Create your licence",
            "Pick an avatar and get a provisional licence. It becomes valid once you have read and agreed to every card.",
            actions=[open_url("Create my avatar", start_url(user)), execute("I've made it", "resend"),
                     execute("Read the rules first", "later")], sleep=sleep)
        return out
    if user.avatar_data and not user.licence_issued and now != "licence":
        out["provisional"] = _provisional_card(org, user, sleep)
    if now in ("traffic_light", "highway_code"):  # also someone whose licence is on hold after a new version
        if card_approval.is_approved(org, now):
            out[now] = send_onboarding_card(org, user, now, sleep)
    elif now == "policy":  # one at a time
        n = policy_order(user, org)[0]
        out[f"aup:{n}"] = send_policy_card(org, user, n, "", sleep)
    elif user.licence_issued:
        out["licence"] = _licence_card(org, user, sleep)
    else:
        result = issue_licence_if_ready(user, org)
        user.refresh_from_db()
        out["licence_result"] = result
        if result == "issued":
            from .package_delivery import sync_package
            from .slack_modals import in_background

            in_background(sync_package, org, user)
            out["licence"] = _licence_card(org, user, sleep)
        elif result == "no_seats":
            from .teams_channel import email
            from .plans import user_limit
            from .slack_onboarding import primary_admin

            owner = primary_admin(org)
            if owner is not None:
                email(owner, "AIDL: no free licence seats",
                      f"{user.full_name or user.email} finished every card, but all {user_limit(org)} licences on "
                      "your plan are used. Their licence is waiting for a free seat.", "admin/")
    return out


def maintain(org: Organization) -> dict:
    """The hourly job's share: retry what failed, and move on anyone whose next card is now ready."""
    if not enabled(org):
        return {}
    out = {"retried": retry_failed(org)}
    moved = 0
    from .licensing import learners

    chats = set(TeamsBotConversation.objects.filter(organization_id=str(org.pk), active=True).values_list(
        "user_id", flat=True))
    for member in learners(org):
        if str(member.pk) in chats and member.slack_onboarded_at:
            try:
                moved += bool(advance(org, member, sleep=False))
            except Exception:  # noqa: BLE001 — one person's problem must not stop the others
                logger.exception("teams bot advance failed for %s", member.pk)
    out["advanced"] = moved
    return out


# ---------- a button pressed in a private chat ----------

def _agree(org: Organization, user: AIDLUser, data: dict) -> tuple[str, str]:
    from . import aup_store, quick_checks
    from .licensing import acknowledge
    from .policy_cards import short

    n = int(data["n"]) if str(data.get("n", "")).isdigit() else 0
    current = aup_store.required_points(org).get(n)
    if not current:
        return "Policy card", "That card isn't in use any more."
    if str(data.get("version")) != current:
        return f"Policy card: {short(org, n)}", "This card was updated. A new version is on its way to you."
    if not quick_checks.passed(user, org, aup_store.point_item(n)):
        return "", ""  # the card comes back with its question
    acknowledge(user, aup_store.point_item(n), current)
    return f"Policy card: {short(org, n)}", f"Agreed · {timezone.now():%d %b %Y}"


def handle_action(org: Organization, user: AIDLUser, verb: str, data: dict) -> dict:
    """The card to show in place of the one that was pressed. Acts on `user` only."""
    from . import card_approval, employee_flow, licensing, policy_awareness, quick_checks
    from .card_ack import card_title
    from .licensing import acknowledge
    from .plans import card_by_no
    from .slack_modals import in_background
    from . import admin_setup, teams_channel

    if user.role == AIDLUser.Role.ADMIN:
        return done_card("This card is for team members", "You're an AIDL admin, so there's nothing to do here.")
    if user.slack_left_at:
        return done_card("AI Driving Licence", "You're no longer in this programme. Ask your AIDL admin.")
    title, note, then = "AI Driving Licence", "Done", True
    kind = ""  # the card's picture, kept on the card once it was accepted
    before = licensing.licence_status(user, org)

    if verb in ("start", "later"):
        if admin_setup.started(org):
            employee_flow.begin(user, later=verb == "later")
        if not user.slack_onboarded_at:
            user.slack_onboarded_at = timezone.now()
            user.save(update_fields=["slack_onboarded_at", "updated_at"])
        title, note = "Welcome to your AI Driving Licence", "Let's go. Your next step is on its way."
    elif verb == "check":  # a quick check: judged here; the card comes back with the result
        item, choice = str(data.get("item", "")), str(data.get("choice", ""))
        if choice.isdigit() and quick_checks.for_item(user, org, item) is not None:
            quick_checks.answer(user, org, item, int(choice))
        c = _reading(org, user, item)
        return _in_place(c) if c else done_card(title, "That card isn't in use any more.")
    elif verb == "agree":
        title, note = _agree(org, user, data)
        if not note:
            return _in_place(_reading(org, user, f"aup_{data.get('n')}"))
        if note.startswith("Agreed"):
            kind = f"aup-{data.get('n')}"
    elif verb == "onboard":
        item = str(data.get("item"))
        if item in ("traffic_light", "highway_code") and card_approval.is_approved(org, item):
            current = licensing.item_version(org, item)
            if str(data.get("version", licensing.ACK_VERSION)) != current or not quick_checks.passed(user, org, item):
                return _in_place(_reading(org, user, item))  # the new version, or its question
            acknowledge(user, item, current)
            title = {"traffic_light": "Traffic Light Check", "highway_code": "The Highway Code"}[item]
            note = f"Got it · {timezone.now():%d %b %Y}"
            kind = item
        else:
            then, note = False, "Not available yet."
    elif verb == "ack":
        no = str(data.get("no", ""))
        row = PackageDelivery.objects.filter(user_id=str(user.pk), card_no=no, status=PackageDelivery.Status.SENT).first()
        card = card_by_no(no)
        if row is None or card is None:
            then, note = False, "This card isn't for you."
        else:
            if row.acked_at is None:  # the first press counts; the date never moves
                row.acked_at = timezone.now()
                row.save(update_fields=["acked_at"])
                in_background(teams_channel.after_ack, org, user, card_title(no))
            title, note = card["title"], f"Acknowledged · {row.acked_at:%d %b %Y}"
            then, kind = False, f"pkg-{no}"
    elif verb == "paw":
        c = policy_awareness.by_id(str(data.get("id", "")))
        if c is None:
            then, note = False, "This card isn't in use any more."
        else:
            policy_awareness.acknowledge(org, user, c["id"], "", "")
            title, note, then = f"AI awareness: {c['title']}", f"Acknowledged · {timezone.now():%d %b %Y}", False
            kind = f"paw-{c['id']}"
    elif verb == "resend":
        now = employee_flow.stage(user, org)
        item = f"aup_{employee_flow.policy_order(user, org)[0]}" if now == "policy" else now
        if admin_setup.started(org) and (now == "policy" or (now in ("traffic_light", "highway_code")
                                                             and card_approval.is_approved(org, now))):
            in_background(advance, org, user)
            return _in_place(_reading(org, user, item))
        note = "Here is what's next."
    else:
        return done_card("AI Driving Licence", "That button isn't available.")

    if verb in ("agree", "onboard") and kind and user.licence_issued:
        user.refresh_from_db()
        if licensing.licence_status(user, org) == "ACTIVE" and employee_flow.stage(user, org) == "licence":
            if before == "ON_HOLD":
                note += ". Your licence is valid again."
            elif user.licence_expires_at:
                note += f". Your licence is valid until {user.licence_expires_at:%d %b %Y}."
    if then:
        in_background(advance, org, user)  # the next card goes out right after this answer
    if kind:
        from . import card_image, learner_progress

        return done_card(title, note, image=card_image.image_url(kind, org), alt=card_image.alt_text(kind, org),
                         progress=learner_progress.summary(user, org))
    return done_card(title, note)


# ---------- the messaging endpoint ----------

def _action_of(activity: dict) -> tuple[str, dict]:
    """Action.Execute's verb and data from an adaptiveCard/action invoke."""
    value = activity.get("value") or {}
    action = value.get("action") if isinstance(value, dict) else {}
    action = action if isinstance(action, dict) else {}
    data = action.get("data") if isinstance(action.get("data"), dict) else {}
    return str(action.get("verb") or "").strip(), data


def process(activity: dict) -> dict | None:
    """One verified activity. A dict is the invoke response body; None = just acknowledge."""
    kind = str(activity.get("type") or "").lower()
    user, org = _learner(activity)
    if user is None:
        if kind == "invoke" and activity.get("name") in ("adaptiveCard/action", "adaptivecard/action"):
            return {"statusCode": 200, "type": "application/vnd.microsoft.card.adaptive",
                    "value": done_card("AI Driving Licence", "Sign in to AIDL with your work account first, "
                                                              "then try again.")}
        return None

    if kind == "invoke" and activity.get("name") in ("adaptiveCard/action", "adaptivecard/action"):
        conv = capture(activity, user, org)
        if conv is None:  # a button in a channel or group chat is not a private card
            return {"statusCode": 200, "type": "application/vnd.microsoft.card.adaptive",
                    "value": done_card("AI Driving Licence", "Open AIDL's private chat to use this card.")}
        verb, data = _action_of(activity)
        return {"statusCode": 200, "type": "application/vnd.microsoft.card.adaptive",
                "value": handle_action(org, user, verb, data)}

    if kind == "conversationupdate":
        removed = [str(m.get("id", "")) for m in activity.get("membersRemoved") or []]
        if any(m.endswith(settings.TEAMS_BOT_APP_ID) for m in removed):
            forget(user)
        elif capture(activity, user, org) is not None:
            _greet(org, user)
        return None
    if kind == "installationupdate":
        if str(activity.get("action") or "") == "remove":
            forget(user)
        elif capture(activity, user, org) is not None:
            _greet(org, user)
        return None
    if kind == "message":
        if capture(activity, user, org) is not None:
            _reply(org, user)
    return None


def _greet(org: Organization, user: AIDLUser, replying: bool = False) -> None:
    """They opened the bot: the Welcome if the programme is running, else a line saying cards will come here."""
    from . import admin_setup

    if user.role == AIDLUser.Role.ADMIN:
        return
    if admin_setup.started(org):
        if user.slack_onboarded_at:
            advance(org, user, sleep=False)
        else:
            send_welcome(org, user, sleep=False)
        return
    send_private(org, user, "connected", "You're connected",
                 f"{org.name}'s AIDL admin is still setting things up. Your cards will arrive in this chat.",
                 sleep=False)


def _reply(org: Organization, user: AIDLUser) -> None:
    """Someone messaged the bot: admins get the Admin Center link, learners get their progress."""
    from . import teams_channel

    conv = conversation_for(user)
    if conv is None:
        return
    if user.role == AIDLUser.Role.ADMIN:
        link = teams_channel.card_link(org, "admin/")
        card = _card("AIDL Admin Center",
                     f"Open the Admin Center to manage {org.name}'s AI Driving Licence programme.",
                     actions=[open_url("Open Admin Center", link)])
    else:
        from . import learner_progress
        p = learner_progress.summary(user, org)
        link = teams_channel.card_link(org, "me/")
        body = [{"type": "TextBlock", "text": "AI Driving Licence", "weight": "Bolder", "size": "Medium"}]
        body.extend(progress_elements(p))
        body.append({"type": "TextBlock", "text": "Open AIDL to see your cards and licence.", "wrap": True})
        card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4", "body": body,
                "actions": [open_url("Open AIDL", link)], "msteams": {"width": "Full"}}
    _post_activity(conv, _activity(card, "AI Driving Licence"), sleep=False)
