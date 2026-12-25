"""Policy cards: the AI policy, one short card per topic (design
E:\\AIDL Policy Cards (Slack).html).

The admin picks a topic (one of the 14 AUP points), checks its questions —
the recommended answers are already picked — and approves; the card goes
to the team straight away or at 10:00 (each person's time zone) on a chosen
day. Employees press "I agree" on each card; agreeing to every card sent so
far, the Traffic Light Check and the Highway Code earns the licence.

    lines(n, answers)           the card's sentences (aup_builder wording)
    problems(n, answers)        what's missing on that topic
    approve(org, admin, n, …)   save the card (aup_store) and deliver it
    deliver_to(org, member)     everything due that the person hasn't got yet

Delivery: DMs now for cards due today, chat.scheduleMessage for later days
(ids kept on the card so a new version can cancel them). Nothing is sent
before the programme has started (Admin Center step 5); starting it, and
people who start later, get every card that's due.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from . import aup_builder, aup_store, slack_client
from .models import AIDLUser, Organization

logger = logging.getLogger(__name__)
TOPICS = range(1, 15)
SHORT = {1: "Personal devices (BYOD)", 2: "Monitoring", 3: "Privacy on company devices", 4: "Installing software",
         5: "Passwords & Sign-in", 6: "Data Classification", 7: "AI tools at work", 8: "Email, Chat & Social Media",
         9: "Reporting a problem", 10: "Working remotely", 11: "Who owns your work", 12: "Leaving the company",
         13: "If rules are broken", 14: "Agreeing & reviews"}
ICONS = {1: "📱", 2: "👀", 3: "🗂", 4: "💻", 5: "🔑", 6: "🏷️", 7: "🤖", 8: "💬", 9: "🚨", 10: "🏠", 11: "©️",
         12: "🚪", 13: "⚖️", 14: "✍️"}
_AI_SECTIONS = {s["no"]: s for s in aup_builder.bank(aup_builder.AI)["sections"] if s["no"]}
# The Trial includes these two topics only (shown first, in this order); the other twelve come with a paid plan.
# Data Classification (6) was taken out of the Trial in Dec 2026 (manager).
FREE_TOPICS = (5, 8)
SEND_HOUR = 10
MAX_DAYS_AHEAD = 110  # Slack schedules messages up to 120 days ahead
POPULAR_AI_TOOLS = ["ChatGPT (Free / Plus)", "ChatGPT Team", "ChatGPT Enterprise", "Microsoft 365 Copilot",
                    "Microsoft Copilot", "Claude", "Google Gemini", "GitHub Copilot", "Perplexity", "Grammarly",
                    "Notion AI", "Canva Magic Studio", "Zoom AI Companion", "Slack AI", "DeepL", "Midjourney",
                    "Otter.ai", "Fireflies.ai"]
APPROVED_AI = "7.1.b"  # "Allowed — approved tools only" → the approved tools list
APPROVED_AI_NEW = "n3.1.a"  # the same choice in the AI policy questions


def short(org: Organization | None, n: int) -> str:
    """Topic n's name for this organization (aup_store.policy_set); "" when there is no topic n."""
    if n not in TOPICS:
        return ""
    return _AI_SECTIONS[n]["title"] if aup_store.policy_set(org) == aup_builder.AI else SHORT[n]


def icon(org: Organization | None, n: int) -> str:
    return icon_in(aup_store.policy_set(org), n)


def icon_in(name: str, n: int) -> str:
    """Topic n's icon in one question set ("ai" / "classic")."""
    if n not in TOPICS:
        return "📌"
    return _AI_SECTIONS[n]["icon"] if name == aup_builder.AI else ICONS[n]


def layout(org: Organization | None, n: int) -> str:
    """The card layout the AI policy questions ask for (their section's `layout`); "" = the classic layouts."""
    return _AI_SECTIONS[n]["layout"] if aup_store.policy_set(org) == aup_builder.AI else ""


def shows_tools(q: dict, answers: dict) -> bool:
    """True for the question that the approved AI tools list goes under, while "approved tools only" is chosen."""
    return answers.get(q["id"]) == {"7.1": APPROVED_AI, "n3.1": APPROVED_AI_NEW}.get(q["id"], "-")


def is_locked(org: Organization | None, n: int) -> bool:
    """True when topic n is a paid-plan topic and this organization is on the Trial. A card an organization already
    approved stays editable (nothing that was sent is taken away)."""
    from . import trial

    if n in FREE_TOPICS or not trial.is_trial(org):
        return False
    return aup_store.card(org, n) is None


def ordered(org: Organization | None) -> list[int]:
    """Topics in the order they are shown: on the Trial the free ones first, then the paid ones; else 1-14."""
    from . import trial

    if not trial.is_trial(org):
        return list(TOPICS)
    free = [n for n in FREE_TOPICS] + [n for n in TOPICS if n not in FREE_TOPICS and not is_locked(org, n)]
    return free + [n for n in TOPICS if is_locked(org, n)]


def trial_summary(org: Organization | None = None) -> dict:
    """What the Trial includes, for the pages that describe it (so no page hard-codes a number)."""
    return {"free": len(FREE_TOPICS), "paid": len(TOPICS) - len(FREE_TOPICS), "names": [short(org, n) for n in FREE_TOPICS]}


def available(org: Organization | None) -> list[int]:
    """The topics this organization can use, in the order shown: the free ones on the Trial, all 14 on a paid plan."""
    return [n for n in ordered(org) if not is_locked(org, n)]


def questions(n: int, answers: dict) -> list[dict]:
    """The topic's questions that apply, given the answers so far."""
    return aup_builder.visible_questions(answers, n)


def lines(n: int, a: dict) -> list[str]:
    """Card n's sentences from {answers, fills, tools} — only this topic's
    questions (the organization profile is not part of any card)."""
    try:
        aup = aup_builder.generate(a["answers"], a["fills"], strict=False)
    except Exception:  # noqa: BLE001 — a half-typed answer must not break the screen
        return []
    pt = next((p for p in aup["points"] if p["no"] == n), None)
    out = []
    for c in (pt or {}).get("clauses") or []:
        if not c.get("qid") or aup_builder.question(c["qid"])["section"] != n:
            continue
        out.append(c["text"])
        if shows_tools(aup_builder.question(c["qid"]), a["answers"]):
            out.append(f"Approved AI tools: {_join(a['tools'])}." if a["tools"] else "Approved AI tools: ask your AIDL admin.")
    return out


def _rules(n: int, a: dict) -> list[tuple]:
    """The same card as lines(), keeping its lists apart for the card image:
    ("text", sentence) or ("list", heading, items, the original sentence)."""
    aup = aup_builder.generate(a["answers"], a["fills"], strict=False)
    pt = next((p for p in aup["points"] if p["no"] == n), None)
    out = []
    for c in (pt or {}).get("clauses") or []:
        if not c.get("qid") or aup_builder.question(c["qid"])["section"] != n:
            continue
        q = aup_builder.question(c["qid"])
        template = q.get("template", "").strip()
        items = c.get("items")
        if items and template == "{%s}." % q["id"]:
            out += [("text", _capital(i) + ".") for i in items]
        elif items and ":" in template.split("{")[0] and len(items) > 1:
            head = template.split("{")[0].split(":")[0].strip()
            tail = template.split("}")[-1].strip(" .,")
            out.append(("list", f"{head} ({tail})" if tail else head, [_capital(i) for i in items], c["text"]))
        elif items and len(items) == 1 and ":" in template and not q["id"].startswith("n"):
            head = template.split("{")[0].split(":")[0].strip()
            out.append(("text", f"{head} {items[0].rstrip('.')}."))
        else:
            out.append(("text", c["text"]))
        if shows_tools(q, a["answers"]):
            if a["tools"]:
                out.append(("list", "Approved AI tools", list(a["tools"]), f"Approved AI tools: {_join(a['tools'])}."))
            else:
                out.append(("text", "Approved AI tools: ask your AIDL admin."))
    return out


def _capital(text: str) -> str:
    text = text.strip().rstrip(".").strip()
    return text[:1].upper() + text[1:]


def visible_lines(org: Organization, approved: list[str]) -> list[str]:
    """A card's approved words, minus any tool that has been marked Prohibited
    since: it must not stay listed as approved."""
    hidden = aup_store.prohibited_tools(org)
    if not hidden:
        return approved
    prefix, out = "Approved AI tools: ", []
    for line in approved:
        if line.startswith(prefix) and line.endswith("."):
            names = re.split(r", | and ", line[len(prefix):-1])
            kept = [x for x in names if x.strip().lower() not in hidden]
            if len(kept) != len(names):
                line = f"{prefix}{_join(kept)}." if kept else f"{prefix}ask your AIDL admin."
        out.append(line)
    return out


def card_rules(org: Organization, n: int, approved: list[str]) -> list[tuple]:
    """What the card image shows. Lists are only split up when the current
    answers still give exactly the approved words; anything else (an uploaded
    policy, answers edited since) is shown line by line, as approved."""
    approved = visible_lines(org, approved)
    try:
        a = aup_store.answers(org, with_tools=False)
        if lines(n, a) == approved:
            return _rules(n, a)
    except Exception:  # noqa: BLE001 — the approved words can always be shown
        logger.warning("policy card %s: showing the approved lines as they are", n, exc_info=True)
    return [("text", line) for line in approved]


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def problems(n: int, a: dict) -> dict[str, str]:
    """{question id (or "tools"): message} for this topic."""
    on_card = {q["id"] for q in questions(n, a["answers"])}
    out = {qid: msg for qid, msg in aup_builder.validate(a["answers"], a["fills"]).items() if qid in on_card}
    if not a["tools"] and any(shows_tools(q, a["answers"]) for q in questions(n, a["answers"])):
        out["tools"] = "Pick or paste at least one AI tool."
    return out


def statuses(org: Organization) -> dict[int, dict]:
    """{point: sent / scheduled} for every approved card — one database
    query for all the "n agreed" counts (Slack waits only 3 seconds)."""
    cards = aup_store.cards(org)
    counts = agreed_counts(org, cards)
    out = {}
    for n, c in cards.items():
        if not aup_store.is_due(c):
            out[n] = {"state": "scheduled", "send_on": c["send_on"]}
        else:
            out[n] = {"state": "sent", "agreed": counts.get(n, 0), "version": c["version"]}
    return out


def status(org: Organization, n: int) -> dict:
    """For the topic list and Admin Center: sent / scheduled / not yet."""
    return statuses(org).get(n) or {"state": "new"}


def agreed_counts(org: Organization, cards: dict | None = None) -> dict[int, int]:
    from .admin_setup import _slack_learners
    from .models import Acknowledgement

    cards = aup_store.cards(org) if cards is None else cards
    want = {aup_store.point_item(n): c["version"] for n, c in cards.items()}
    if not want:
        return {}
    ids = [str(pk) for pk in _slack_learners(org).values_list("pk", flat=True)]
    out: dict[int, int] = {}
    for item, ver in Acknowledgement.objects.filter(user_id__in=ids, item__in=list(want)).values_list("item", "version"):
        if want.get(item) == ver:
            out[int(item[4:])] = out.get(int(item[4:]), 0) + 1
    return out


def agreed_count(org: Organization, n: int) -> int:
    return agreed_counts(org).get(n, 0)


def summary(org: Organization) -> list[dict]:
    """Approved cards in point order, with their state."""
    st = statuses(org)
    return [{"no": n, "title": short(org, n), "icon": icon(org, n), **st[n]} for n in sorted(st)]


# ---------- approving and sending ----------

def approve(org: Organization, admin: AIDLUser | None, n: int, a: dict, send_on: str = "", *,
            card_lines: list[str] | None = None, source: str = "questions", file_name: str = "",
            deliver: bool = True) -> dict:
    """Save card n and send (or schedule) it. `a` = {answers, fills, tools}
    (saved for the next edit); `card_lines` overrides the generated text
    (uploaded AUPs)."""
    if a:
        a = {**a, "tools": aup_store.allowed_tools(org, a["tools"])}
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
    old = aup_store.card(org, n)
    if old:
        _cancel_scheduled(org, old)
    text = card_lines if card_lines is not None else lines(n, a)
    c = aup_store.save_card(org, n, short(org, n), text, by=admin, send_on=send_on, source=source, file_name=file_name)
    from .admin_setup import started
    from .slack_modals import in_background

    if deliver and started(org):
        in_background(deliver_cards, org.pk, [n])
    return c


def deliver_cards(org_pk, ns: list[int]) -> int:
    """Send these cards to everyone in the programme (or schedule them)."""
    from .admin_setup import _slack_learners
    from .teams_channel import announce_policy, is_teams

    org = Organization.objects.get(pk=org_pk)
    if is_teams(org):
        return announce_policy(org, ns)
    count = 0
    for member in _slack_learners(org):
        for n in ns:
            count += _send(org, member, n)
    return count


def deliver_to(org: Organization, member: AIDLUser) -> int:
    """A person starts (or the programme starts): every approved card they
    haven't agreed to and haven't been given yet — due ones now, later ones scheduled."""
    done = aup_store.points_accepted(member, org)
    return sum(_send(org, member, n) for n in sorted(aup_store.cards(org)) if n not in done)


def _send(org: Organization, member: AIDLUser, n: int) -> int:
    """Give this person card n once. A card an admin approved while they were still on the Welcome
    card is already theirs, so "Let's go" must not send (or schedule) it again."""
    from . import employee_flow

    if aup_store.card(org, n) is None or not employee_flow._slack_id(member):
        return 0
    if not aup_store.claim_delivery(org, n, member):
        return 0
    sent = _deliver(org, member, n)
    if not sent:
        aup_store.release_delivery(org, n, member)
    return sent


def _deliver(org: Organization, member: AIDLUser, n: int) -> int:
    from . import employee_flow

    c = aup_store.card(org, n)
    slack_id = employee_flow._slack_id(member)
    payload = employee_flow.policy_card(member, org, n)
    when = _post_at(org, slack_id, c.get("send_on") or "")
    if when is None:
        r = employee_flow.post(org, member, payload)
        return 1 if r.get("ok") or r.get("fallback_ok") else 0
    token = slack_client.bot_token(org)
    dm = slack_client.slack_api("conversations.open", token, json={"users": slack_id})
    channel = (dm.get("channel") or {}).get("id", "")
    if not channel:
        return 0
    from .image_cache import predraw
    from . import card_image

    predraw(card_image.png_for, f"aup-{n}", org)
    r = slack_client.slack_api("chat.scheduleMessage", token, json={
        "channel": channel, "post_at": int(when.timestamp()), "text": payload["text"], "blocks": payload["blocks"],
        "attachments": payload.get("attachments") or []})
    if r.get("ok"):
        sched = dict((aup_store.card(org, n) or {}).get("scheduled") or {})
        sched[str(member.pk)] = [channel, r.get("scheduled_message_id", "")]
        aup_store.set_scheduled(org, n, sched)
        return 1
    logger.info("policy card %s schedule failed: %s", n, r.get("error"))
    return 0


def _post_at(org: Organization, slack_id: str, send_on: str) -> datetime | None:
    """10:00 on send_on in the person's time zone, or None = now."""
    if not send_on:
        return None
    info = slack_client.slack_api("users.info", slack_client.bot_token(org), params={"user": slack_id})
    offset = timedelta(seconds=int(((info.get("user") or {}).get("tz_offset")) or 0))
    local = datetime.combine(date.fromisoformat(send_on), datetime.min.time()).replace(hour=SEND_HOUR)
    when = (local - offset).replace(tzinfo=dt_timezone.utc)
    return when if when > timezone.now() + timedelta(minutes=2) else None


def _cancel_scheduled(org: Organization, c: dict) -> None:
    token = slack_client.bot_token(org)
    for channel, sid in (c.get("scheduled") or {}).values():
        if sid:
            slack_client.slack_api("chat.deleteScheduledMessage", token, json={"channel": channel,
                                                                              "scheduled_message_id": sid})


def check_day(value: str) -> str:
    """'' if the chosen day is fine, else why not."""
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return "Pick a day."
    today = timezone.localdate()
    if day < today:
        return "Pick today or a later day."
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        return f"Pick a day within the next {MAX_DAYS_AHEAD} days."
    return ""


def retire_paid_topics(org: Organization, *, apply: bool = False) -> dict:
    """A Trial organization that approved cards on paid topics before the Trial was limited to FREE_TOPICS:
    take those cards back as if they had never been approved — the card, its scheduled Slack messages and every
    "I agree" on it — so progress, "n agreed" counts and the licence requirements are exactly what a Trial
    gives. Licences already issued are kept; cards already posted in someone's DM stay there (Slack messages
    aren't recalled). Returns what was (or, without apply, would be) removed."""
    from . import trial
    from .models import Acknowledgement

    report = {"topics": [], "acknowledgements": 0, "scheduled": 0, "applied": apply}
    if not trial.is_trial(org):
        return report
    paid = {n: c for n, c in aup_store.cards(org).items() if n not in FREE_TOPICS}
    if not paid:
        return report
    members = [str(pk) for pk in AIDLUser.objects.filter(organization_id=str(org.pk)).values_list("pk", flat=True)]
    for n, c in sorted(paid.items()):
        rows = Acknowledgement.objects.filter(user_id__in=members, item=aup_store.point_item(n))
        count = rows.count()
        scheduled = sum(1 for _, sid in (c.get("scheduled") or {}).values() if sid)
        report["topics"].append({"no": n, "title": c.get("title", ""), "version": c.get("version", ""),
                                 "acknowledgements": count, "scheduled": scheduled})
        report["acknowledgements"] += count
        report["scheduled"] += scheduled
        if apply:
            if scheduled and slack_client.bot_token(org):
                _cancel_scheduled(org, c)
            rows.delete()
    if apply:
        data = aup_store._load(org)  # noqa: SLF001
        for n in paid:
            (data.get("cards") or {}).pop(str(n), None)
        aup_store._save(org, data)  # noqa: SLF001
        from . import employee_flow
        from .admin_home import refresh

        employee_flow.issue_waiting(org)  # people who were only waiting for a paid card can now finish
        refresh(org)
    return report
