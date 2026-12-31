"""Policy cards: the AI policy, one short card per topic (design
E:\\AIDL Policy Cards (Slack).html).

The admin picks a topic (topics(org): 13 for a company, 15 for a hospital,
16 for a school, 14 in the older sets), checks its questions — the recommended answers are
already picked — and approves (or approves every recommended card at once,
approve_recommended); the card goes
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

from . import aup_builder, aup_store, editions, slack_client
from .models import AIDLUser, Organization

logger = logging.getLogger(__name__)
TOPICS = range(1, 15)  # the older sets; use topics(org) for an organization
SHORT = {1: "Personal devices (BYOD)", 2: "Monitoring", 3: "Privacy on company devices", 4: "Installing software",
         5: "Passwords & Sign-in", 6: "Data Classification", 7: "AI tools at work", 8: "Email, Chat & Social Media",
         9: "Reporting a problem", 10: "Working remotely", 11: "Who owns your work", 12: "Leaving the company",
         13: "If rules are broken", 14: "Agreeing & reviews"}
ICONS = {1: "📱", 2: "👀", 3: "🗂", 4: "💻", 5: "🔑", 6: "🏷️", 7: "🤖", 8: "💬", 9: "🚨", 10: "🏠", 11: "©️",
         12: "🚪", 13: "⚖️", 14: "✍️"}
# The Trial includes these two topics only (shown first, in this order); the others come with a paid plan.
# Data Classification (6) was taken out of the Trial in Dec 2026 (manager).
FREE_TOPICS = (5, 8)  # the older sets; use free_topics(org) for an organization
SEND_HOUR = 10
MAX_DAYS_AHEAD = 110  # Slack schedules messages up to 120 days ahead
POPULAR_AI_TOOLS = ["ChatGPT (Free / Plus)", "ChatGPT Team", "ChatGPT Enterprise", "Microsoft 365 Copilot",
                    "Microsoft Copilot", "Claude", "Google Gemini", "GitHub Copilot", "Perplexity", "Grammarly",
                    "Notion AI", "Canva Magic Studio", "Zoom AI Companion", "Slack AI", "DeepL", "Midjourney",
                    "Otter.ai", "Fireflies.ai"]
APPROVED_AI = "7.1.b"  # "Allowed — approved tools only" → the approved tools list
APPROVED_AI_NEW = "n3.1.a"  # the same choice in the AI policy questions


def _section(name: str, n: int) -> dict | None:
    """Topic n of a question set: {no, title, icon, layout}; None when it has no topic n."""
    return next((s for s in aup_builder.bank(name)["sections"] if s["no"] == n and n), None)


def topics(org: Organization | None) -> list[int]:
    """Every topic number of this organization's policy."""
    return list(range(1, aup_store.point_count(org) + 1))


def free_topics(org: Organization | None) -> tuple[int, ...]:
    """The two topics the Trial includes, in the order shown."""
    return tuple(aup_builder.bank(aup_store.policy_set(org)).get("free") or FREE_TOPICS)


def short(org: Organization | None, n: int) -> str:
    """Topic n's name for this organization (aup_store.policy_set); "" when there is no topic n."""
    name = aup_store.policy_set(org)
    found = _section(name, n)
    if found is None:
        return ""
    return SHORT[n] if name == aup_builder.CLASSIC else found["title"]


def icon(org: Organization | None, n: int) -> str:
    return icon_in(aup_store.policy_set(org), n)


def icon_in(name: str, n: int) -> str:
    """Topic n's icon in one question set (aup_builder.SETS)."""
    found = _section(name, n)
    if found is None:
        return "📌"
    return ICONS[n] if name == aup_builder.CLASSIC else found["icon"]


def layout(org: Organization | None, n: int) -> str:
    """The card layout the organization's question set asks for (its section's `layout`); "" = the classic layouts."""
    name = aup_store.policy_set(org)
    return "" if name == aup_builder.CLASSIC else (_section(name, n) or {}).get("layout", "")


def scope(org: Organization | None) -> list[tuple[str, str]]:
    """[("Who must follow this", …), ("Where it applies", …)]: the foot of every card. Older sets have none."""
    return [tuple(x) for x in aup_builder.bank(aup_store.policy_set(org)).get("scope") or []]


def shows_tools(q: dict, answers: dict) -> bool:
    """True for the question that the approved AI tools list goes under, while "approved tools only" is chosen."""
    tid = aup_builder.tools_id(aup_builder.set_of(answers))
    if tid:
        return bool(q.get("tools")) and aup_builder.is_visible(aup_builder.question(tid), answers)
    return answers.get(q["id"]) == {"7.1": APPROVED_AI, "n3.1": APPROVED_AI_NEW}.get(q["id"], "-")


def is_locked(org: Organization | None, n: int) -> bool:
    """True when topic n is a paid-plan topic and this organization is on the Trial. A card an organization already
    approved stays editable (nothing that was sent is taken away)."""
    from . import trial

    if n in free_topics(org) or not trial.is_trial(org) or editions.is_school(org):  # a school sets up before it orders
        return False
    return aup_store.card(org, n) is None


def ordered(org: Organization | None) -> list[int]:
    """Topics in the order they are shown: on the Trial the free ones first, then the paid ones; else in number order."""
    from . import trial

    if not trial.is_trial(org) or editions.is_school(org):
        return topics(org)
    free = free_topics(org)
    rest = [n for n in topics(org) if n not in free]
    locked = [n for n in rest if is_locked(org, n)]
    return [*free, *(n for n in rest if n not in locked), *locked]


def trial_summary(org: Organization | None = None) -> dict:
    """What the Trial includes, for the pages that describe it (so no page hard-codes a number)."""
    free = free_topics(org)
    return {"free": len(free), "paid": aup_store.point_count(org) - len(free), "names": [short(org, n) for n in free]}


def available(org: Organization | None) -> list[int]:
    """The topics this organization can use, in the order shown: the free ones on the Trial, all of them on a paid plan."""
    return [n for n in ordered(org) if not is_locked(org, n)]


def questions(n: int, answers: dict) -> list[dict]:
    """The topic's questions that apply, given the answers so far. The approved tools (final and hospital sets) are
    not one of them: they are picked under the question shows_tools() is true for."""
    return [q for q in aup_builder.visible_questions(answers, n) if q["type"] != "tools"]


def lines(n: int, a: dict) -> list[str]:
    """Card n's sentences from {answers, fills, tools} — only this topic's
    questions (the organization profile is not part of any card)."""
    try:
        a = aup_store.with_limits(a)
        aup = aup_builder.generate(a["answers"], a["fills"], strict=False)
    except Exception:  # noqa: BLE001 — a half-typed answer must not break the screen
        return []
    pt = next((p for p in aup["points"] if p["no"] == n), None)
    out = []
    for c in (pt or {}).get("clauses") or []:
        if not c.get("qid") or aup_builder.question(c["qid"])["section"] != n:
            continue
        if aup_builder.is_points(aup_builder.set_of(a["answers"])):
            out += c["text"].split("\n")  # the tools: one line for each data limit
            continue
        out.append(c["text"])
        if shows_tools(aup_builder.question(c["qid"]), a["answers"]):
            out.append(f"Approved AI tools: {_join(a['tools'])}." if a["tools"] else "Approved AI tools: ask your AIDL admin.")
    return out


def _line_ids(n: int, a: dict) -> list[str]:
    """The question behind each of lines(n, a) (sets written by point_line)."""
    a = aup_store.with_limits(a)
    texts = ((q["id"], aup_builder.point_line(q, a["answers"], a["fills"]))
             for q in aup_builder.visible_questions(a["answers"], n))
    return [qid for qid, text in texts if text for _ in text.split("\n")]


def lines_for(org: Organization, member: AIDLUser, n: int) -> list[str]:
    """Card n as this person reads it. A school's support staff read only the lines meant for them, and the
    safeguarding lead isn't told to report to themselves."""
    c = aup_store.card(org, n)
    if c is None:
        return []
    out, qids = visible_lines(org, c["lines"]), c.get("qids") or []
    if editions.is_slim(org, member.job) and len(qids) == len(out):
        mine = [f"s.{q}" for q in editions.school()["slim"]["pts"].get(str(n), ())]
        out = [text for text, qid in zip(out, qids) if qid in mine] or out
    if n == 8 and editions.is_school(org):
        from . import school

        name = (school.lead(org).get("n") or "").casefold()
        if name and name == (member.full_name or "").casefold():
            out = [_LEAD_TOLD.sub(_LEAD_IS, _LEAD_NOW.sub(_LEAD_ACTS, text)) for text in out]
    return out


_LEAD_TOLD = re.compile(r"Tell the safeguarding lead about any worry straight away\.")
_LEAD_IS = "You are the safeguarding lead, so staff bring their worries to you. Act the same day."
_LEAD_NOW = re.compile(r"Tell the safeguarding lead now\.")
_LEAD_ACTS = "You are the safeguarding lead: act on it now, and never ask for a copy."


def _rules(n: int, a: dict) -> list[tuple]:
    """The same card as lines(), keeping its lists apart for the card image:
    ("text", sentence) or ("list", heading, items, the original sentence)."""
    if aup_builder.is_points(aup_builder.set_of(a["answers"])):
        return [("text", t) for t in lines(n, a)]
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
    if editions.is_school(org):
        lines_ = [_without_ages(line, hidden) for line in approved]
        for c in aup_store.cards(org).values():
            if c.get("tools") and c["lines"] == approved:
                return [x for x in _without_tools(aup_store.policy_set(org), lines_, c["tools"], hidden) if x]
        return [x for x in lines_ if x]
    for c in aup_store.cards(org).values():
        if c.get("tools") and c["lines"] == approved:
            return _without_tools(aup_store.policy_set(org), approved, c["tools"], hidden)
    prefix, out = "Approved AI tools: ", []
    for line in approved:
        if line.startswith(prefix) and line.endswith("."):
            names = re.split(r", | and ", line[len(prefix):-1])
            kept = [x for x in names if x.strip().lower() not in hidden]
            if len(kept) != len(names):
                line = f"{prefix}{_join(kept)}." if kept else f"{prefix}ask your AIDL admin."
        out.append(line)
    return out


_STUDENTS = re.compile(r"\s?Students may use: .+ from age \d+\.$")


def _without_ages(line: str, hidden: set[str]) -> str:
    """A school's "Students may use: Canva from age 13." without the tools marked Prohibited."""
    found = _STUDENTS.search(line)
    if not found:
        return line
    items = re.findall(r"(.+? from age \d+)(?:, and |, | and |\.$)", found[0].split(": ", 1)[1])
    kept = [x for x in items if x.rsplit(" from age ", 1)[0].strip().lower() not in hidden]
    return (line[:found.start()] + (f" Students may use: {_join(kept)}." if kept else "")).strip()


def _without_tools(name: str, approved: list[str], tools: dict, hidden: set[str]) -> list[str]:
    """visible_lines for a card that knows its tools and their limits (final and hospital sets)."""
    kept = {t: label for t, label in tools.items() if t.strip().lower() not in hidden}
    old, new = aup_builder.label_lines(name, tools), aup_builder.label_lines(name, kept)
    at = approved.index(old[0])
    return approved[:at] + new + approved[at + len(old):]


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


def gap(q: dict, answers: dict, fills: dict | None = None) -> str:
    """"Only you see this": what is weaker than AIDL recommends in this answer, or ""."""
    return aup_builder.warning(q, answers, fills)


def warnings(n: int, a: dict) -> list[str]:
    """Answers on topic n that don't fit with the others, to show above Approve."""
    return aup_builder.conflicts(aup_store.with_limits(a)["answers"], n)


def problems(n: int, a: dict, org: Organization | None = None) -> dict[str, str]:
    """{question id (or "tools"): message} for this topic. With `org`, also what a paid plan needs (needs())."""
    on_card = {q["id"] for q in questions(n, a["answers"])}
    out = {qid: msg for qid, msg in aup_builder.validate(a["answers"], a["fills"]).items() if qid in on_card}
    if org is not None:
        for need in needs(org, a):
            if need["topic"] == n:
                out.setdefault("tools" if need["id"] == "tools" else _qid(a["answers"], need["id"]), need["text"] + ".")
    if aup_builder.is_points(aup_builder.set_of(a["answers"])):
        return out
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


# ---------- the admin's answers (final and hospital sets) ----------

# What a paid programme can't start without: (question, what to do, the button).
NEEDS = (("contact", "Name who handles AI problems", "Add a name"),
         ("tools", "List your approved AI tools", "Add your tools"))


def _qid(answers: dict, key: str) -> str:
    return aup_builder.tools_id(aup_builder.set_of(answers)).replace("tools", key)


def ensure_answers(org: Organization) -> dict:
    """Every question starts on its recommendation: save the ones the admin hasn't answered. Returns
    {answers, fills, tools}."""
    a = aup_store.answers(org)
    data = aup_store._load(org)  # noqa: SLF001
    saved = data.get("answers") or {}
    if any(k not in saved for k in a["answers"]):
        data["answers"] = {**saved, **a["answers"]}
        aup_store._save(org, data)  # noqa: SLF001
    return a


def _is_added(q: dict, a: dict) -> bool:
    """A name or a tool list is filled in (it works without them, so this is never a mistake)."""
    if q["type"] == "tools":
        return bool(a["tools"])
    return aup_builder.point_line(q, a["answers"], a["fills"]) != q["who"]["none"]


def needs(org: Organization, a: dict | None = None) -> list[dict]:
    """What only this organization can fill in before a paid programme starts: [{id, topic, text, button}]. An
    uploaded card has its own words, so it needs nothing."""
    if (org.plan or "trial") == "trial" or not aup_builder.is_points(aup_store.policy_set(org)):
        return []
    a = a or aup_store.answers(org)
    cards, out = aup_store.cards(org), []
    for key, text, button in NEEDS:
        q = aup_builder.question(_qid(a["answers"], key))
        if (cards.get(q["section"]) or {}).get("source") == "upload":
            continue
        if aup_builder.is_visible(q, a["answers"]) and not _is_added(q, a):
            out.append({"id": key, "topic": q["section"], "text": text, "button": button})
    return out


def rules(org: Organization, n: int, a: dict | None = None) -> list[dict]:
    """Topic n as the admin checks it, one rule for each question (the tools included):
    {id, q, ask, help, type, line, tag, note, button}. `tag`: "rec" as recommended, "own" the admin's choice, "add" works
    as it is but a name or a tool list makes it better, "need" a paid plan needs it. `note`: only the admin sees it.
    `line` is "" while the answer isn't finished. Final and hospital sets only."""
    a = aup_store.with_limits(a or aup_store.answers(org))
    needed = {x["id"] for x in needs(org, a)}
    out = []
    for q in aup_builder.visible_questions(a["answers"], n):
        note, button = gap(q, a["answers"], a["fills"]), "Change"
        if q["type"] in ("text", "tools"):
            tag = "own" if _is_added(q, a) else "need" if q["id"].split(".", 1)[1] in needed else "add"
            if tag != "own":
                button = "Add your tools" if q["type"] == "tools" else "Add a name"
                note = ("A paid programme needs this before it can start." if tag == "need" else
                        "Listing your tools saves your team from having to ask." if q["type"] == "tools" else
                        "Naming a person helps your team know who to contact.")
        else:
            tag = "rec" if aup_builder.is_recommended(q, a["answers"]) else "own"
        out.append({"id": q["id"], "q": q, "ask": q["text"], "help": q["help"], "type": q["type"],
                    "line": aup_builder.point_line(q, a["answers"], a["fills"]) or "", "tag": tag, "note": note,
                    "button": button})
    return out


def state(org: Organization, n: int, a: dict | None = None) -> str:
    """"new" (not approved), "sent" (approved) or "edited" (the answers changed since it was approved)."""
    c = aup_store.card(org, n)
    if c is None:
        return "new"
    if c.get("source", "questions") != "questions":  # an uploaded policy, or one built before there were cards
        return "sent"
    now = lines(n, a or aup_store.answers(org))
    return "sent" if visible_lines(org, now) == visible_lines(org, c["lines"]) else "edited"


def contact(org: Organization | None) -> dict | None:
    """{"name", "email"} of who handles AI problems, from the approved card; None when it names nobody."""
    for c in aup_store.cards(org).values():
        for line in c["lines"]:
            m = re.match(r"AI problem\? Tell (.+), (\S+@\S+)\.$", line)
            if m:
                return {"name": m[1], "email": m[2]}
    return None


def _tools_on_card(n: int, a: dict) -> dict | None:
    """{tool: data limit in words} for the card that lists the approved tools; None for every other card."""
    tid = aup_builder.tools_id(aup_builder.set_of(a["answers"]))
    if not tid or aup_builder.question(tid)["section"] != n:
        return None
    if not aup_builder.is_visible(aup_builder.question(tid), a["answers"]):
        return None
    return aup_builder.tool_labels(a["answers"][tid], a["answers"])


def approved_tools(org: Organization | None) -> dict[str, str] | None:
    """The tools people may use, as on the approved card: {tool: its data limit, or "Approved"}. None when no
    approved card has a list; {} when it has one that is still empty."""
    hidden = aup_store.prohibited_tools(org)
    for c in aup_store.cards(org).values():
        found = c.get("tools")
        if found is None:  # the older sets: read the card's own line
            line = next((t for t in c["lines"] if t.startswith("Approved AI tools: ")), "")
            if not line:
                continue
            names = [] if line.endswith(": ask your AIDL admin.") else re.split(r", and |, | and ", line[19:-1])
            found = {t: "Approved" for t in names}
        return {t: limit for t, limit in found.items() if t.strip().lower() not in hidden}
    return None


# ---------- the rows of a card (signOf and rowsOf in the prototype's engine.js) ----------

def _re(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.I)


_SIGNS = (
    (0, _re(r"^(never|do not|there are no)")),
    (2, _re(r"^we look")),
    (3, _re(r"^[^.]*\?", r"^(ask|get written|get an|send a|tell |say so|report |if someone will rely)",
            r"\bask (it|legal|your|before|hr)\b")),
    (1, _re(r"\bcheck\b", r"^read (all|every)", r"ai can be wrong", r"^take care", r"^watch")),
    (2, _re(r"^(these ai rules|they cover|we |ai can suggest|a qualified clinician|a teacher must|a trained person"
            r"|if a student is in danger|hr and the|the head teacher decides|breaking|hr and"
            r"|your (manager decides|ai access)|you are|occasional)")),
    (0, _re(r"(^|\. )(never|do not)\b")),
)


def sign_of(text: str) -> int:
    """Which road sign a line gets: 0 never do this, 1 check first, 2 this applies to you, 3 ask or tell someone,
    4 do this."""
    return next((sign for sign, found in _SIGNS if found.search(text)), 4)


def rows_of(text: str) -> list[str]:
    """A line that mixes "never" rules with other rules is one row for each, so every sign is true."""
    out: list[list] = []
    for part in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        never = sign_of(part) == 0
        if out and out[-1][0] == never:
            out[-1][1] += " " + part
        else:
            out.append([never, part])
    return [t for _never, t in out] if len(out) > 1 else [text]


def changed_lines(org: Organization, member: AIDLUser, n: int) -> list[str]:
    """The rows of card n that are new since this person last agreed to it; [] when they never agreed, or
    agreed to this version."""
    from .models import Acknowledgement

    c = aup_store.card(org, n)
    if c is None:
        return []
    seen = list(Acknowledgement.objects.filter(user_id=str(member.pk), item=aup_store.point_item(n))
                .order_by("-created_at", "-pk").values_list("version", flat=True))
    history = c.get("history") or {}
    agreed = next((v for v in seen if v in history), None)
    if c["version"] in seen or agreed is None:
        return []
    old = {row for line in history[agreed] for row in rows_of(line)}
    return [row for line in visible_lines(org, c["lines"]) for row in rows_of(line) if row not in old]


# ---------- approving and sending ----------

def approve(org: Organization, admin: AIDLUser | None, n: int, a: dict, send_on: str = "", *,
            card_lines: list[str] | None = None, source: str = "questions", file_name: str = "",
            deliver: bool = True) -> dict:
    """Save card n and send (or schedule) it. `a` = {answers, fills, tools}
    (saved for the next edit); `card_lines` overrides the generated text
    (uploaded AUPs)."""
    if n not in topics(org):
        raise ValueError(f"This policy has no point {n}.")
    if a:
        a = aup_store.with_limits({**a, "tools": aup_store.allowed_tools(org, a["tools"])})
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
    old = aup_store.card(org, n)
    if old:
        _cancel_scheduled(org, old)
    text = card_lines if card_lines is not None else lines(n, a)
    c = aup_store.save_card(org, n, short(org, n), text, by=admin, send_on=send_on, source=source, file_name=file_name,
                            tools=_tools_on_card(n, a) if a and card_lines is None else None,
                            qids=_line_ids(n, a) if a and card_lines is None and editions.is_school(org) else None)
    from .admin_setup import started
    from .slack_modals import in_background

    if deliver and started(org):
        in_background(deliver_cards, org.pk, [n])
    return c


def approve_recommended(org: Organization, admin: AIDLUser | None, ns: list[int] | None = None) -> list[int]:
    """"Approve all recommended cards": every topic the plan includes that isn't approved yet (or only `ns`, where a
    card edited since its approval is sent again too). A topic that still needs something from the admin is left
    out. Returns the topics approved."""
    from .admin_setup import started
    from .slack_modals import in_background

    a = ensure_answers(org)
    want = ("new",) if ns is None else ("new", "edited")
    done = []
    for n in available(org):
        if (ns is None or n in ns) and state(org, n, a) in want and not problems(n, a, org):
            approve(org, admin, n, a, deliver=False)
            done.append(n)
    if done and started(org):
        in_background(deliver_cards, org.pk, done)
    return done


def deliver_cards(org_pk, ns: list[int]) -> int:
    """Send these cards to everyone in the programme (or schedule them). Someone still on an earlier step gets
    them after the Highway Code, one at a time."""
    from . import employee_flow
    from .admin_setup import _slack_learners
    from .teams_channel import announce_policy, is_teams

    org = Organization.objects.get(pk=org_pk)
    if is_teams(org):
        return announce_policy(org, ns)
    count = 0
    for member in _slack_learners(org):
        if employee_flow.stage(member, org) in ("welcome", "avatar", "traffic_light", "highway_code"):
            continue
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
    """A Trial organization that approved cards on paid topics before the Trial was limited to free_topics:
    take those cards back as if they had never been approved — the card, its scheduled Slack messages and every
    "I agree" on it — so progress, "n agreed" counts and the licence requirements are exactly what a Trial
    gives. Licences already issued are kept; cards already posted in someone's DM stay there (Slack messages
    aren't recalled). Returns what was (or, without apply, would be) removed."""
    from . import trial
    from .models import Acknowledgement

    report = {"topics": [], "acknowledgements": 0, "scheduled": 0, "applied": apply}
    if not trial.is_trial(org):
        return report
    paid = {n: c for n, c in aup_store.cards(org).items() if n not in free_topics(org)}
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
