"""Nuggets: short, single-idea follow-ups to a card a person has acknowledged (manager, Dec 2026).

When someone agrees to the Traffic Light Check, the Highway Code or a policy card, that card's *series* is queued:
the Traffic Light gives Red, Amber, Green; the Highway Code one nugget per rule; a policy card one nugget per rule
on it (the company's approved words, never rewritten). Awareness cards are already short and have none.

Rules:
- Only after the person acknowledged the card (licensing.acknowledge calls on_acknowledged). The card was already
  approved by an admin to be sent at all, so its nuggets are approved with it; a policy card with a newer version
  cancels the old version's unsent nuggets.
- At most NUGGETS_PER_DAY (2) a day per person, weekdays only, at 10:00 and 15:00 local time; one nugget of a series
  a day, the next one the next working day.
- No button and no reply: nothing to acknowledge, no reminders, nothing that holds up the licence.
- Slack: a DM from the bot. Teams: a private chat message from the AIDL bot, only for people who have opened the
  bot (a channel post would show one person's tip to everyone), so without a chat the nugget waits.
- Off unless settings.NUGGETS_ENABLED; on the Trial only if settings.NUGGETS_ON_TRIAL; nothing after the Trial ends.

dispatch() is what sends; run `python manage.py send_nuggets` hourly (the daily schedule_package_cards and the
hourly Teams dispatch call it too).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.conf import settings
from django.utils import timezone

from .models import AIDLUser, NuggetDelivery, Organization

logger = logging.getLogger(__name__)

SLOT_HOURS = (10, 15, 17, 18)  # local time the 1st, 2nd … nugget of a day may go out
LAST_HOUR = 20  # nothing after this
EXPIRE_DAYS = 21  # a nugget still waiting this long after its day (no Teams chat…) is dropped
MAX_PER_CARD = 8
SOURCES = ("traffic_light", "highway_code")


def enabled(org: Organization | None) -> bool:
    if org is None or not settings.NUGGETS_ENABLED:
        return False
    from . import trial

    if trial.is_trial(org) and not settings.NUGGETS_ON_TRIAL:
        return False
    return True


def _is_source(item: str) -> bool:
    from .aup_store import is_point_item

    return item in SOURCES or is_point_item(item)


# ---------- the content ----------

def _plain(text: str) -> str:
    return text.replace("**", "")


def _words(org: Organization | None, kind: str) -> dict:
    """The Traffic Light Check ("traffic") or the Highway Code ("highway") as this edition's card says it."""
    from . import card_image

    for_org = getattr(card_image, kind, None)
    return for_org(org) if callable(for_org) else getattr(card_image, kind.upper())


def _own_types(org: Organization | None) -> dict:
    """The company's own data types on its Traffic Light Check: {"r": […], "a": […], "g": […]}."""
    try:
        from . import traffic_lights
    except ImportError:
        return {}
    return traffic_lights.own(org) or {}


def _traffic(org: Organization | None = None) -> list[dict]:
    own = _own_types(org)
    words = {"RED": "Red light", "AMBER": "Amber light", "GREEN": "Green light"}
    out = []
    for label, sub, col, _tint, _fg, items, action in _words(org, "traffic")["lights"]:
        word = label.split(" ·")[0]
        out.append({"shape": "onboarding", "badge": "1", "from": "Traffic Light Check", "title": words.get(word, word),
                    "tag": label, "colour": col, "lead": sub, "points": list(items) + list(own.get(word[:1].lower()) or []), "action": action})
    return out


def _highway(org: Organization | None = None) -> list[dict]:
    return [{"shape": "onboarding", "badge": "2", "from": "The Highway Code", "title": title, "lead": body,
             "sign": sign, "points": [], "action": ""} for sign, title, body in _words(org, "highway")["rules"]]


def _policy(org: Organization, n: int) -> list[dict]:
    from .aup_store import card
    from .policy_cards import card_rules, short

    saved = card(org, n)
    if not saved:
        return []
    out = []
    for rule in card_rules(org, n, saved["lines"])[:MAX_PER_CARD]:
        if rule[0] == "text":
            text, tag = rule[1], ""
            if text.startswith("Do: "):
                text, tag = text[4:], "DO"
            elif text.startswith("Don't: "):
                text, tag = text[7:], "DON'T"
            lead, points = text, []
        else:
            lead, points, tag = rule[1], list(rule[2]), ""
        out.append({"shape": "policy", "badge": str(n), "from": short(org, n), "title": short(org, n), "lead": lead,
                    "points": points, "tag": tag, "colour": "", "action": ""})
    return out


def series(org: Organization, source: str) -> list[dict]:
    """The nuggets of one card, in order. Each has its `key`, `source`, `idx` (1-based) and `of`."""
    from .aup_store import is_point_item

    if source == "traffic_light":
        items = _traffic(org)
    elif source == "highway_code":
        items = _highway(org)
    elif is_point_item(source):
        items = _policy(org, int(source[4:]))
    else:
        return []
    total = len(items)
    return [{**item, "source": source, "idx": i, "of": total, "key": f"{source}:{i}"} for i, item in enumerate(items, 1)]


def get(org: Organization, source: str, idx: int) -> dict | None:
    items = series(org, source)
    return items[idx - 1] if 1 <= idx <= len(items) else None


def parse_kind(kind: str) -> tuple[str, int] | None:
    """Image kind "nug-<source>-<idx>" → (source, idx)."""
    if not kind.startswith("nug-"):
        return None
    source, _, idx = kind[4:].rpartition("-")
    return (source, int(idx)) if idx.isdigit() and _is_source(source) else None


def kind_for(source: str, idx: int) -> str:
    return f"nug-{source}-{idx}"


def valid_kind(kind: str) -> bool:
    return parse_kind(kind) is not None


def content_hash(org: Organization, kind: str) -> str:
    """Changes whenever the words on the picture change (a new policy version, a tool marked Prohibited…)."""
    parsed = parse_kind(kind)
    nugget = get(org, *parsed) if parsed else None
    return hashlib.sha256(json.dumps(nugget, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]


def title_of(source: str, org: Organization | None = None) -> str:
    from .aup_store import is_point_item

    if source == "traffic_light":
        return "Traffic Light Check"
    if source == "highway_code":
        return "The Highway Code"
    if is_point_item(source):
        from .policy_cards import short

        return short(org, int(source[4:]))
    return "AI tip"


def text_of(n: dict) -> str:
    """The nugget as plain text (message fallback, Teams)."""
    parts = [_plain(n["lead"])] + [f"• {p}" for p in n["points"]]
    if n.get("action"):
        parts.append(n["action"])
    return "\n".join(parts)


# ---------- queueing (when a card is acknowledged) ----------

def _working_day(day: datetime, after: int) -> datetime:
    """`day` moved on by `after` working days (Mon–Fri)."""
    while after > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            after -= 1
    return day


def on_acknowledged(member: AIDLUser, item: str, version: str) -> int:
    """Queue the nuggets of the card `member` just acknowledged. Never raises: a problem here must not undo or
    block the acknowledgement. Returns how many were queued."""
    try:
        return _queue(member, item, version)
    except Exception:  # noqa: BLE001
        logger.exception("nuggets: could not queue %s for %s", item, getattr(member, "pk", "?"))
        return 0


def _queue(member: AIDLUser, item: str, version: str) -> int:
    from .org_service import get_organization_for_user

    if not settings.NUGGETS_ENABLED or not _is_source(item) or member.role != AIDLUser.Role.LEARNER:
        return 0
    org = get_organization_for_user(member)
    if not enabled(org):
        return 0
    uid = str(member.pk)
    # an older version of this card: its unsent nuggets are no longer wanted
    NuggetDelivery.objects.filter(user_id=uid, source=item, status=NuggetDelivery.Status.PENDING).exclude(
        version=version).update(status=NuggetDelivery.Status.CANCELLED, note="new version")
    items = series(org, item)
    now = timezone.now().astimezone(dt_timezone.utc)
    start = datetime.combine(now.date(), time(0, 0), tzinfo=dt_timezone.utc)
    made = 0
    for n in items:
        _row, created = NuggetDelivery.objects.get_or_create(
            user_id=uid, source=item, version=version, idx=n["idx"],
            defaults={"organization_id": str(org.pk), "not_before": _working_day(start, n["idx"])})
        made += created
    return made


# ---------- sending ----------

def _tz_offset(org: Organization, member: AIDLUser) -> int:
    from .teams_channel import _tz_offset as teams_offset, is_teams

    if is_teams(org):
        return teams_offset(org)
    from . import slack_client

    token, uid = slack_client.bot_token(org), member.microsoft_id.split(":")[-1]
    try:
        info = slack_client.slack_api("users.info", token, params={"user": uid})
        return int(((info.get("user") or {}).get("tz_offset")) or 0)
    except Exception:  # noqa: BLE001
        return 0


def _allowed_now(local: datetime) -> int:
    """How many nuggets may have gone out today by this local time."""
    if local.weekday() >= 5 or local.hour >= LAST_HOUR:
        return 0
    return sum(1 for h in SLOT_HOURS[:settings.NUGGETS_PER_DAY] if local.hour >= h)


def _cancel(row: NuggetDelivery, note: str) -> None:
    row.status, row.note = NuggetDelivery.Status.CANCELLED, note
    row.save(update_fields=["status", "note"])


def _wanted(org: Organization, member: AIDLUser | None, row: NuggetDelivery) -> str:
    """"" if the nugget can go, else why it can't (and should be dropped)."""
    from . import trial
    from .aup_store import card_version, is_point_item

    if member is None or not member.is_active or member.role != AIDLUser.Role.LEARNER:
        return "not a learner"
    if member.slack_left_at:
        return "left"
    if trial.expired(org):
        return "trial ended"
    if is_point_item(row.source) and card_version(org, int(row.source[4:])) != row.version:
        return "new version"
    if get(org, row.source, row.idx) is None:
        return "card changed"
    return ""


def _send_slack(org: Organization, member: AIDLUser, n: dict) -> bool:
    from . import card_image, employee_flow
    from .image_cache import predraw
    from .plans import plan_of

    kind = kind_for(n["source"], n["idx"])
    predraw(card_image.png_for, kind, org)  # drawn before the message, or Slack may give up on the picture
    blocks = [
        {"type": "image", "image_url": card_image.image_url(kind, org), "alt_text": card_image.alt_text(kind, org)},
        employee_flow._context(f"AIDL · {org.name} · {plan_of(org)['label']} plan"),
    ]
    payload = employee_flow.card(f"💡 Quick tip: {n['title']}",
                                 f"💡 *Quick tip* · {n['from']} · {n['idx']} of {n['of']}", employee_flow.COLOR["yellow"],
                                 blocks)
    return bool(employee_flow.post(org, member, payload).get("ok"))


def _send_teams(org: Organization, member: AIDLUser, n: dict, version: str) -> str:
    """'sent' | 'wait' (no private chat yet) | 'drop'."""
    from . import card_image, teams_bot

    kind = kind_for(n["source"], n["idx"])
    from .image_cache import predraw

    predraw(card_image.png_for, kind, org)
    status = teams_bot.send_private(org, member, f"nugget:{n['key']}:{version}", f"💡 Quick tip · {n['title']}",
                                    text_of(n), image=card_image.image_url(kind, org),
                                    alt=card_image.alt_text(kind, org))
    if status == "no_chat":
        return "wait"
    return "drop" if status in ("blocked", "gave_up") else "sent"  # "failed" is retried by the bot's own job


def _deliver(org: Organization, member: AIDLUser, row: NuggetDelivery) -> str:
    from .teams_channel import is_teams

    n = get(org, row.source, row.idx)
    try:
        if is_teams(org):
            return _send_teams(org, member, n, row.version)
        return "sent" if _send_slack(org, member, n) else "wait"
    except Exception:  # noqa: BLE001 — one person's failure must not stop the others
        logger.exception("nuggets: sending %s to %s failed", row.pk, member.pk)
        return "wait"


def dispatch(org: Organization, now: datetime | None = None) -> int:
    """Send the nuggets that are due. Returns how many went out. Safe to run as often as you like."""
    if not enabled(org):
        return 0
    now = now or timezone.now()
    pending = NuggetDelivery.objects.filter(organization_id=str(org.pk), status=NuggetDelivery.Status.PENDING)
    pending.filter(not_before__lt=now - timedelta(days=EXPIRE_DAYS)).update(
        status=NuggetDelivery.Status.CANCELLED, note="expired")
    due: dict[str, list[NuggetDelivery]] = {}
    for row in pending.filter(not_before__lte=now).order_by("not_before", "created_at", "idx"):
        due.setdefault(row.user_id, []).append(row)
    sent = 0
    for uid, rows in due.items():
        member = AIDLUser.objects.filter(pk=uid).first()
        offset = None
        for row in rows:
            why = _wanted(org, member, row)
            if why:
                _cancel(row, why)
                continue
            if offset is None:
                offset = _tz_offset(org, member)
                local = now + timedelta(seconds=offset)
                day_start = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(seconds=offset)
                today = NuggetDelivery.objects.filter(user_id=uid, status=NuggetDelivery.Status.SENT,
                                                      sent_at__gte=day_start).count()
                room = _allowed_now(local) - today
            if room <= 0:
                break
            result = _deliver(org, member, row)
            if result == "sent":
                row.status, row.sent_at = NuggetDelivery.Status.SENT, timezone.now()
                row.save(update_fields=["status", "sent_at"])
                sent += 1
                room -= 1
            elif result == "drop":
                _cancel(row, "bot blocked")
            else:
                break  # try this person again next run, in order
    return sent


def dispatch_all() -> int:
    total = 0
    if not settings.NUGGETS_ENABLED:
        return 0
    for org in Organization.objects.filter(is_active=True):
        try:
            total += dispatch(org)
        except Exception:  # noqa: BLE001 — one company's problem must not stop the others
            logger.exception("nuggets: dispatch failed for org %s", org.pk)
    return total
