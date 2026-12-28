"""Awareness-package delivery in Slack (plans.py).

When a learner earns their licence, card 1 of their plan's package is sent
to their DM straight away and the rest are scheduled with
chat.scheduleMessage at the plan's cadence (plans.py: Trial and Basic Mon +
Thu, Advanced 4 a week on the admin's days), in the learner's time zone, at
the time of their shift (programme.card_time). In a hospital each job has its
own cards (plans.year).
Slack posts them. On Trial nothing is sent or scheduled after the Trial ends
(within_trial; trial.close_trial cancels what is left). Slack only accepts
messages up to 120 days ahead, so later cards are saved and handed to Slack
by schedule_due() — run `python manage.py schedule_package_cards` daily.

Only cards an admin approved are sent (card_approval.py). A card still
waiting at its slot is postponed: the slot goes to the next approved card,
and the waiting one is added after the learner's last scheduled card once
it's approved.

sync_package() is the one entry point. Incremental (default): keeps what is
sent or scheduled and adds the approved cards the learner hasn't got yet —
on licence issue, after approvals, when a member is added back. full=True:
cancels everything scheduled and schedules again from now — when the plan
or someone's job changes. retime() moves the scheduled cards to the person's
new card time. pause_package() cancels the future cards when a member leaves the
channel.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from . import slack_client
from .models import AIDLUser, Organization, PackageDelivery
from .plans import plan_key, plan_of, schedule_of

logger = logging.getLogger(__name__)

# Weekdays (Mon=0) cards go out on, by cards per week.
_WEEKDAYS = {1: (0,), 2: (0, 3), 3: (0, 2, 4), 4: (0, 1, 3, 4)}
_POST_HOUR = 10
# Slack only schedules messages up to 120 days ahead.
_MAX_AHEAD = timedelta(days=119)


def post_times(start: datetime, count: int, schedule, tz_offset: int = 0) -> list[datetime]:
    """The next `count` delivery slots after `start` (UTC), local time.
    `schedule` is plans.schedule_of(): {"days": (Mon=0 …), "hour", "minute"?}; a plain
    number means that many cards a week."""
    if isinstance(schedule, int):
        schedule = {"days": _WEEKDAYS.get(schedule, _WEEKDAYS[2]), "hour": _POST_HOUR}
    hour = int(schedule.get("hour", _POST_HOUR))
    offset = timedelta(seconds=tz_offset)
    local = (start + offset).replace(hour=hour, minute=int(schedule.get("minute", 0)), second=0, microsecond=0)
    times: list[datetime] = []
    while len(times) < count:
        utc = local - offset
        if local.weekday() in schedule["days"] and utc > start + timedelta(hours=1):
            times.append(utc)
        local += timedelta(days=1)
    return times


def within_trial(org: Organization, times: list[datetime]) -> list[datetime]:
    """On Trial: only the slots up to the end of the Trial. Paid plans: all of them."""
    from . import trial

    end = trial.ends_at(org)
    return times if end is None else [t for t in times if t <= end]


def _slack_user_id(member: AIDLUser) -> str:
    return member.microsoft_id.split(":")[-1] if member.microsoft_id.startswith("slack:") else ""


def _local_line(org: Organization, card: dict) -> str:
    """The workbook flags cards that point at the company's own policy,
    registry, channel or team — fill them from what AIDL knows."""
    from .aup import generate_aup
    from .org_policy import get_answers, policy_effects

    no = card["no"]
    if no == "002":
        return "📄 Your company's AI Acceptable Use Policy is in the *AUP* tab of your AIDL dashboard."
    if no in ("003", "026"):
        aup = generate_aup(org)
        names = [a["name"] for a in aup["allowed_ai"] + aup["allowed_it"]]
        listed = ", ".join(names[:8]) if names else "none yet — ask your AIDL admin"
        return f"✅ *Approved at {org.name}:* {listed}\nFull list with data allowed: *AUP* tab of your AIDL dashboard."
    if no == "050":
        report_to = policy_effects(get_answers(org)).get("report_to")
        if report_to:
            return f"🚨 At {org.name}, report AI mistakes to *{report_to}*."
    return f"🔗 Ask your AIDL admin for {org.name}'s link or contact for this."


def card_blocks(org: Organization, card: dict, position: int, total: int, acked_at=None) -> list:
    """The awareness card (design E:\slack-cards.html): title + hook, the
    card image (card_image.py — what the admin approved), the company line,
    then ✅ Got it · ☰ Menu (Request an app, Change avatar). Once acknowledged the
    same message shows "✅ Acknowledged · <date>" instead of Got it."""
    from . import card_image

    kind, no = f"pkg-{card['no']}", card["no"]
    blocks = [
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"📘 *Card {position} of {total}*  ·  {card['category']}  ·  {card['type']}"}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{card['title']}* · {card['hook']}"}},
        {"type": "image", "image_url": card_image.image_url(kind, org), "alt_text": card["title"][:1990]},  # short hover tooltip
    ]
    if card.get("local_link"):
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _local_line(org, card)}})

    def btn(text, action_id, value, style=""):
        b = {"type": "button", "text": {"type": "plain_text", "text": text, "emoji": True}, "action_id": action_id,
             "value": value}
        if style:
            b["style"] = style
        return b

    more = [btn("☰ Menu", "aidl_employee_menu", f"card|{no}")]
    if acked_at:
        blocks += [{"type": "context", "elements": [{"type": "mrkdwn", "text":
                    f"✅ *Acknowledged* · {acked_at.day} {acked_at.strftime('%b')}"}]},
                   {"type": "actions", "block_id": "aidl_card_footer", "elements": more}]
    else:
        blocks.append({"type": "actions", "block_id": "aidl_card_footer",
                       "elements": [btn("✅ Got it", "aidl_card_ack", no, "primary"), *more]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"AIDL · {org.name} · {plan_of(org)['label']} plan"}]})
    return blocks


def _mark_sent(member: AIDLUser) -> None:
    """Cards Slack has posted by now (only those handed to Slack)."""
    (PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED,
                                    post_at__lte=timezone.now()).exclude(scheduled_message_id="")
     .update(status=PackageDelivery.Status.SENT))


def pause_package(org: Organization, member: AIDLUser) -> int:
    """Cancel the cards still waiting to be posted. Returns how many."""
    _mark_sent(member)
    token = slack_client.bot_token(org)
    rows = list(PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED))
    for row in rows:
        if row.scheduled_message_id and token:
            slack_client.slack_api("chat.deleteScheduledMessage", token, json={
                "channel": row.slack_channel_id, "scheduled_message_id": row.scheduled_message_id})
        row.status = PackageDelivery.Status.CANCELLED
        row.save(update_fields=["status"])
    return len(rows)


def remaining(org: Organization, member: AIDLUser, cards: list[dict], total: int, have: int) -> list[tuple[int, dict]]:
    """[(position, card)] still to schedule. After a change of job someone already has cards of the old job, and
    those count: they get as many cards in all as the plan gives."""
    from .editions import role

    todo = [(c["position"], c) for c in cards]
    return todo if role(org, member) is None else todo[:max(total - have, 0)]


def sync_package(org: Organization, member: AIDLUser, full: bool = False) -> dict:
    """Schedule the learner's approved cards. Returns {'sent_now': n,
    'scheduled': n} (or {'skipped': reason})."""
    from .card_approval import APPROVED, sequence
    from .teams_channel import is_teams
    from .teams_channel import sync_package as sync_teams

    if is_teams(org):
        return sync_teams(org, member, full=full)
    if not member.licence_issued:
        return {"skipped": "no_licence"}
    if member.slack_left_at:
        return {"skipped": "left"}
    slack_user = _slack_user_id(member)
    token = slack_client.bot_token(org)
    if not slack_user or not token:
        return {"skipped": "not_slack"}
    from . import trial

    if trial.expired(org):  # nothing is sent or scheduled after the Trial
        pause_package(org, member)
        return {"skipped": "trial_ended"}

    if full:
        pause_package(org, member)
    else:
        _mark_sent(member)
    PackageDelivery.objects.filter(user_id=str(member.pk), status__in=[
        PackageDelivery.Status.CANCELLED, PackageDelivery.Status.FAILED]).delete()
    seq = sequence(org, member=member)
    total = len(seq)
    cards = [c for c in seq if c["approval"] == APPROVED]
    approved = {c["no"] for c in cards}
    # a card that was skipped after it was scheduled
    for row in PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED):
        if row.card_no not in approved:
            if row.scheduled_message_id and token:
                slack_client.slack_api("chat.deleteScheduledMessage", token, json={
                    "channel": row.slack_channel_id, "scheduled_message_id": row.scheduled_message_id})
            row.delete()
    rows = list(PackageDelivery.objects.filter(user_id=str(member.pk)))
    sent = {r.card_no for r in rows}
    todo = remaining(org, member, [c for c in cards if c["no"] not in sent], total, len(rows))
    if not todo:
        return {"sent_now": 0, "scheduled": 0}

    dm = slack_client.slack_api("conversations.open", token, json={"users": slack_user})
    channel = ((dm.get("channel") or {}).get("id")) or slack_user
    info = slack_client.slack_api("users.info", token, params={"user": slack_user})
    tz_offset = int(((info.get("user") or {}).get("tz_offset")) or 0)
    plan = plan_of(org)
    now = timezone.now()
    common = {"organization_id": str(org.pk), "user_id": str(member.pk), "package": plan_key(org),
              "slack_channel_id": channel}
    result = {"sent_now": 0, "scheduled": 0}

    from .card_image import png_for, warm
    from .image_cache import predraw

    if not rows:  # first card right after the licence
        position, card = todo.pop(0)
        predraw(png_for, f"pkg-{card['no']}", org)  # drawn before Slack asks for it
        res = slack_client.slack_api("chat.postMessage", token, json={
            "channel": channel, "text": f"AIDL card: {card['title']}", "blocks": card_blocks(org, card, position, total)})
        PackageDelivery.objects.create(**common, card_no=card["no"], post_order=position, post_at=now,
                                       status=PackageDelivery.Status.SENT if res.get("ok") else PackageDelivery.Status.FAILED,
                                       error=res.get("error", "") or "", message_ts=res.get("ts", "") or "")
        result["sent_now"] = 1

    # Postponed cards follow the learner's last scheduled card.
    start = max([now] + [r.post_at for r in rows if r.status == PackageDelivery.Status.SCHEDULED])
    slots = within_trial(org, post_times(start, len(todo), schedule_of(org, member), tz_offset))
    for (position, card), when in zip(todo, slots):
        row = PackageDelivery(**common, card_no=card["no"], post_order=position, post_at=when)
        if when - now <= _MAX_AHEAD:
            res = slack_client.slack_api("chat.scheduleMessage", token, json={
                "channel": channel, "post_at": int(when.astimezone(dt_timezone.utc).timestamp()),
                "text": f"AIDL card: {card['title']}", "blocks": card_blocks(org, card, position, total)})
            if res.get("ok"):
                row.scheduled_message_id = res.get("scheduled_message_id", "")
                result["scheduled"] += 1
            else:
                row.status = PackageDelivery.Status.FAILED
                row.error = res.get("error", "") or "schedule failed"
        row.save()
    warm(org, [f"pkg-{c['no']}" for _p, c in todo])  # ready long before Slack posts them
    return result


def schedule_due(org: Organization) -> int:
    """Hand Slack the saved cards that are now within its 120-day window.
    Returns how many were scheduled."""
    token = slack_client.bot_token(org)
    if not token:
        return 0
    from .card_approval import sequence

    cancel_after_trial(org)
    cards = {c["no"]: c for c in sequence(org) if c["approval"] == "approved"}
    totals = _Totals(org)
    limit = timezone.now() + _MAX_AHEAD
    done = 0
    for row in PackageDelivery.objects.filter(organization_id=str(org.pk), status=PackageDelivery.Status.SCHEDULED,
                                              scheduled_message_id="", post_at__lte=limit):
        card = cards.get(row.card_no)
        if card is None:
            continue
        if row.post_at <= timezone.now() + timedelta(minutes=2):  # missed its slot → a few minutes from now
            row.post_at = timezone.now() + timedelta(minutes=5)
        res = slack_client.slack_api("chat.scheduleMessage", token, json={
            "channel": row.slack_channel_id, "post_at": int(row.post_at.astimezone(dt_timezone.utc).timestamp()),
            "text": f"AIDL card: {card['title']}",
            "blocks": card_blocks(org, card, row.post_order, totals.of(row.user_id))})
        if res.get("ok"):
            row.scheduled_message_id = res.get("scheduled_message_id", "")
            done += 1
        else:
            row.status = PackageDelivery.Status.FAILED
            row.error = res.get("error", "") or "schedule failed"
        row.save()
    return done


class _Totals:
    """How many cards a person gets in all ("Card 3 of 104"), looked up once for each job."""

    def __init__(self, org: Organization):
        from .editions import is_hospital

        self.org, self.known, self.jobs = org, {}, {}
        if is_hospital(org):
            self.jobs = {str(pk): job for pk, job in AIDLUser.objects.filter(organization_id=str(org.pk))
                         .values_list("pk", "job")}

    def of(self, user_id: str) -> int:
        from .card_approval import sequence

        job = self.jobs.get(user_id, "")
        if job not in self.known:
            self.known[job] = len(sequence(self.org, member=AIDLUser(job=job)))
        return self.known[job]


def retime(org: Organization, member: AIDLUser) -> int:
    """Move the cards already scheduled to this person's card time, on the same days. A card whose new time has
    passed today (or falls after the Trial) keeps its old one. Returns how many moved."""
    from . import trial
    from .card_approval import sequence
    from .nuggets import _tz_offset
    from .plans import card_by_no

    rows = list(PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED,
                                               post_at__gt=timezone.now()))
    if not rows:
        return 0
    schedule, offset = schedule_of(org, member), timedelta(seconds=_tz_offset(org, member))
    now, end = timezone.now(), trial.ends_at(org)
    token, total = slack_client.bot_token(org), len(sequence(org, member=member))
    moved = 0
    for row in rows:
        when = (row.post_at + offset).replace(hour=schedule["hour"], minute=schedule.get("minute", 0), second=0,
                                              microsecond=0) - offset
        if when == row.post_at or when <= now + timedelta(minutes=5) or (end is not None and when > end):
            continue
        if row.scheduled_message_id:
            gone = slack_client.slack_api("chat.deleteScheduledMessage", token, json={
                "channel": row.slack_channel_id, "scheduled_message_id": row.scheduled_message_id})
            if not gone.get("ok"):
                continue  # Slack is about to post it, or didn't answer: it stays as it was
            row.scheduled_message_id = ""
            card = card_by_no(row.card_no)
            if card is not None and when - now <= _MAX_AHEAD:
                res = slack_client.slack_api("chat.scheduleMessage", token, json={
                    "channel": row.slack_channel_id, "post_at": int(when.astimezone(dt_timezone.utc).timestamp()),
                    "text": f"AIDL card: {card['title']}", "blocks": card_blocks(org, card, row.post_order, total)})
                row.scheduled_message_id = res.get("scheduled_message_id", "") if res.get("ok") else ""
        row.post_at = when  # without a Slack id, the daily job (schedule_due) hands it over again
        row.save(update_fields=["post_at", "scheduled_message_id"])
        moved += 1
    return moved


def retime_shift(org: Organization, shift: str) -> int:
    """After a shift's card time changed: everyone on it (no shift chosen = day shift)."""
    from .licensing import learners

    people = learners(org).filter(licence_issued=True, shift__in=[shift, ""] if shift == "d" else [shift])
    return sum(retime(org, member) for member in people)


def cancel_after_trial(org: Organization) -> int:
    """On Trial: cards scheduled for after the Trial's end (e.g. a year of monthly cards from before the 7-day
    Trial) are cancelled, in Slack too. Returns how many."""
    from . import trial

    end = trial.ends_at(org)
    if end is None:
        return 0
    token = slack_client.bot_token(org)
    rows = list(PackageDelivery.objects.filter(organization_id=str(org.pk), status=PackageDelivery.Status.SCHEDULED,
                                               post_at__gt=end))
    for row in rows:
        if row.scheduled_message_id and token:
            slack_client.slack_api("chat.deleteScheduledMessage", token, json={
                "channel": row.slack_channel_id, "scheduled_message_id": row.scheduled_message_id})
        row.status = PackageDelivery.Status.CANCELLED
        row.save(update_fields=["status"])
    return len(rows)


def sync_organization(org: Organization, full: bool = True) -> dict:
    """Every licensed learner: after a plan change (full: re-schedule from
    now) or after approvals (incremental: add the newly approved cards)."""
    from .licensing import learners

    out = {}
    for member in learners(org).filter(licence_issued=True):
        out[member.email or str(member.pk)] = sync_package(org, member, full=full)
    return out


def progress(member: AIDLUser) -> dict:
    _mark_sent(member)
    rows = PackageDelivery.objects.filter(user_id=str(member.pk))
    return {"sent": rows.filter(status=PackageDelivery.Status.SENT).count(),
            "scheduled": rows.filter(status=PackageDelivery.Status.SCHEDULED).count()}
