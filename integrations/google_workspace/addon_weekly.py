"""Weekly plan cards in the Gmail side panel (weekly.py does the delivering).

Admins: a "Weekly cards" section in the Admin Center (plan, pace, approved / waiting / skipped),
a month-by-month list, and each card on its own with Approve / Skip / Back, like the starter cards.
Employees: after their licence, the cards that are due, each with ✅ Got it.
"""

from __future__ import annotations

from api import card_approval
from api.models import AIDLUser, Organization

from . import addon as ui
from . import addon_cards, weekly

STATUS = {card_approval.APPROVED: "✅ Approved", card_approval.SKIPPED: "⏭ Skipped",
          card_approval.WAITING: "⏳ Waiting for approval"}
COLOR = {card_approval.APPROVED: ui.GREEN, card_approval.SKIPPED: ui.MUTED, card_approval.WAITING: ui.AMBER}
MAX_LIST = 40  # cards in one list (with a line between them, a card takes 100 rows)
SHOW_PENDING = 2  # cards with their picture in the employee's panel at once


def _plan_line(org: Organization) -> str:
    from api import trial
    from api.plans import cadence

    if trial.is_trial(org):
        return f"<b>{ui.plan_label(org)}</b> · {len(card_approval.sequence(org))} cards during the Trial"
    return f"<b>{ui.plan_label(org)}</b> · {cadence(org)} UTC"


def section(org: Organization) -> list:
    """The Admin Center's "🃏 Weekly cards" widgets."""
    n = card_approval.counts(org)
    rows = [
        ui._muted("Short AI awareness cards each person gets after their licence, on your plan's schedule. "
                  "Only cards you approve are sent."),
        ui._text(f"{ui._bar(n['approved'], n['total'])}<br><b>{n['approved']} of {n['total']}</b> cards approved"),
        ui._info(_plan_line(org), top="YOUR PLAN"),
        ui._info(f'<font color="{ui.GREEN}">✅ <b>{n["approved"]}</b> approved</font>   '
                 f'<font color="{ui.AMBER}">⏳ <b>{n["waiting"]}</b> waiting</font>   '
                 f'<font color="{ui.MUTED}">⏭ <b>{n["skipped"]}</b> skipped</font>', top="CARDS"),
        ui._buttons(ui._button("👀 See cards", "weekly_list", month=1, filled=not n["waiting"]),
                    ui._button(f"✅ Approve all ({n['waiting']})", "weekly_approve_all", filled=True)
                    if n["waiting"] else None),
    ]
    return rows


def more(org: Organization) -> list[dict]:
    """Under it on the "Weekly cards" card: the card time, the cards by topic and the library's search."""
    from api import plans, programme

    now = programme.card_time(org)
    hours = sorted({f"{h:02d}:00" for h in range(24)} | {now})
    topics = plans.by_topic(org, card_approval.sequence(org))
    most = max((len(t["cards"]) for t in topics), default=1)
    return [
        ui._section([
            {"selectionInput": {"name": "time", "label": "Card time (UTC)", "type": "DROPDOWN",
                                "items": [{"text": h, "value": h, "selected": h == now} for h in hours]}},
            ui._buttons(ui._button("Save the time", "weekly_time")),
        ], "🕙 Card time"),
        ui._section([
            {"textInput": {"name": "find", "label": "Search all cards", "hintText": "For example: phishing"}},
            ui._buttons(ui._button("🔎 Search", "weekly_search")),
        ], "Card library"),
        ui._section([ui._row(f"<b>{ui._esc(t['title'])}</b><br>{ui._bar(len(t['cards']), most, 7)} "
                             f"{len(t['cards'])}\N{NO-BREAK SPACE}card{'' if len(t['cards']) == 1 else 's'}",
                             button=ui._button("See", "weekly_topic", topic=t["code"])) for t in topics],
                    "Cards to be sent, by topic"),
    ]


def _card_rows(cards: list[dict], **origin) -> list[dict]:
    """`origin`: the list to come back to (topic=… or find=…); none for the month lists."""
    # The topic goes in the wrapped text, not the top label: Gmail cuts a top label off with "…".
    return ui._listed([ui._row(f'<b>{ui._esc(c["title"])}</b><br>'
                               + (f'<font color="{ui.MUTED}">{ui._esc(c["category"])}</font><br>'
                                  if c.get("category") else "")
                               + (f'<font color="{COLOR[c["approval"]]}">{STATUS[c["approval"]]}</font>'
                                  if c.get("approval") else f'<font color="{ui.MUTED}">Not in your plan\'s cards</font>'),
                               top=f"CARD {c['position']}" if c.get("position") else "",
                               button=ui._button("See", "weekly_card", no=c["no"], **origin))
                       for c in cards])


def topic_card(org: Organization, code: str, notice: str = "") -> dict:
    """The cards of one topic that will be sent, in the order they go out."""
    from api import plans

    t = next((t for t in plans.by_topic(org, card_approval.sequence(org)) if t["code"] == code), None)
    rows = _card_rows(t["cards"][:MAX_LIST], topic=code) if t else [ui._muted("No cards in this topic.")]
    return ui._card(ui._esc(t["title"]) if t else "Cards", f"{org.name} · Weekly cards", [
        ui._section(rows), ui._section([ui._buttons(ui._button("← Back", "open", v="cards", back=1))])], notice)


def search_card(org: Organization, find: str, notice: str = "") -> dict:
    """The library's cards with these words, first the ones in this company's plan."""
    from api import plans

    words = find.strip().casefold()
    mine = {c["no"]: c for c in card_approval.sequence(org)}
    hits = [mine.get(c["no"], c) for c in plans.library(org)
            if all(w in " ".join(str(c.get(k) or "") for k in ("no", "title", "hook", "message", "category")).casefold()
                   for w in words.split())] if words else []
    hits.sort(key=lambda c: c.get("position") or 10_000)
    found = (f"<b>{len(hits)}</b> card{'' if len(hits) == 1 else 's'} for “{ui._esc(find.strip())}”"
             + (f". Showing the first {MAX_LIST}." if len(hits) > MAX_LIST else "")) if hits else (
        f"No card matches “{ui._esc(find.strip())}”." if words else "Type a word to search for.")
    return ui._card("Card library", f"{org.name} · Weekly cards", [
        ui._section([{"textInput": {"name": "find", "label": "Search all cards", "value": find.strip()}},
                     ui._buttons(ui._button("🔎 Search", "weekly_search", nav=1)), ui._text(found)]),
        ui._section(_card_rows(hits[:MAX_LIST], find=find.strip())),
        ui._section([ui._buttons(ui._button("← Back", "open", v="cards", back=1))])], notice)


def list_card(org: Organization, month: int, notice: str = "") -> dict:
    """One month of the package: each card's title, topic and status, with See."""
    months = card_approval.months(org)
    month = min(max(1, month), months)
    cards = card_approval.month_cards(org, month)
    rows = _card_rows(cards)
    waiting = sum(c["approval"] == card_approval.WAITING for c in cards)
    nav = ui._buttons(ui._button("← Earlier", "weekly_list", month=month - 1, nav=1) if month > 1 else None,
                      ui._button("Later →", "weekly_list", month=month + 1, nav=1) if month < months else None)
    return ui._card("🃏 Weekly cards", f"{org.name} · Month {month} of {months}", [
        ui._section(rows),
        ui._section([
            ui._buttons(ui._button(f"✅ Approve this month ({waiting})", "weekly_approve_month", month=month,
                                   filled=True)) if waiting else None,
            nav if nav["buttonList"]["buttons"] else None,
            ui._buttons(ui._button("← Back to Admin Center", "home")),
        ]),
    ], notice)


def find(org: Organization, no: str) -> dict | None:
    return next((c for c in card_approval.sequence(org) if c["no"] == no), None)


def card_view(org: Organization, no: str, notice: str = "", **origin) -> dict:
    """One card as the team will see it, with Approve / Skip and Back (to the list in `origin`)."""
    from api import plans

    c = find(org, no)
    extra = next((x for x in plans.library(org) if x["no"] == no), None) if c is None else None
    if extra:  # found by the search: only to read
        return ui._card(ui._esc(extra["title"]), "Card library · preview", [
            ui._section(addon_cards.weekly(no)),
            ui._section([ui._muted("This card isn't one of your plan's cards, so your team doesn't get it."),
                         ui._buttons(ui._button("← Back", "weekly_back", month=1, **origin))])], notice)
    if c is None:
        return ui.message_card("Card not found", "This card isn't in your plan any more.",
                               ui._button("← Back", "weekly_back", month=1))
    month = card_approval.month_of(org, c["position"])
    status = c["approval"]
    buttons = [
        ui._button("✅ Approve", "weekly_approve", no=no, filled=True, **origin) if status != card_approval.APPROVED else None,
        ui._button("⏭ Skip", "weekly_skip", no=no, **origin) if status == card_approval.WAITING else None,
        ui._button("↩ Undo skip", "weekly_unskip", no=no, **origin) if status == card_approval.SKIPPED else None,
        ui._button("← Back", "weekly_back", month=month, **origin),
    ]
    return ui._card(ui._esc(c["title"]), f"Card {c['position']} · Month {month} · preview", [
        ui._section([ui._muted(ui._esc(c.get("category", ""))), *addon_cards.weekly(no)]),
        ui._section([ui._text(f"<b>{STATUS[status]}</b>"), ui._buttons(*buttons)]),
    ], notice)


def admin_action(user: AIDLUser, org: Organization, do: str, p: dict):
    """(navigations, notice) for the admin's weekly-card buttons."""
    month = int(p.get("month") or 1) if str(p.get("month") or "1").lstrip("-").isdigit() else 1
    no = p.get("no", "")
    origin = {k: p[k] for k in ("topic", "find") if p.get(k)}

    def back_to(month: int, notice: str = "") -> dict:
        """The list the card was opened from, with fresh statuses."""
        if origin.get("topic"):
            return topic_card(org, origin["topic"], notice)
        return search_card(org, origin["find"], notice) if origin.get("find") else list_card(org, month, notice)

    if do == "weekly_time":
        from api import programme

        try:
            programme.set_shift_time(org, "d", p.get("time", ""))
        except ValueError as exc:
            return None, str(exc)
        return None, f"✅ Saved. Cards arrive at {programme.card_time(org)} UTC."
    if do == "weekly_topic":
        return [{"pushCard": topic_card(org, p.get("topic", ""))}], ""
    if do == "weekly_search":
        return [{"updateCard" if p.get("nav") else "pushCard": search_card(org, p.get("find", ""))}], ""
    if do == "weekly_list":  # from the Admin Center: on top of it; Earlier / Later: in place
        return [{"updateCard" if p.get("nav") else "pushCard": list_card(org, month)}], ""
    if do == "weekly_back":  # a card → its month's list, with fresh statuses
        return [{"pop": True}, {"updateCard": back_to(month)}], ""
    if do == "weekly_card":
        return [{"pushCard": card_view(org, no, **origin)}], ""
    if do == "weekly_approve_all":
        n = card_approval.approve_waiting(org, user)
        return None, f"✅ Approved {n} weekly card{'' if n == 1 else 's'}."
    if do == "weekly_approve_month":
        n = card_approval.approve_waiting(org, user, month)
        notice = f"✅ Approved {n} card{'' if n == 1 else 's'} in month {month}."
        return [{"updateCard": list_card(org, month, notice)}], notice
    c = find(org, no)
    if c is None:
        return [{"updateCard": list_card(org, 1)}], "This card isn't in your plan any more."
    if do == "weekly_approve":
        card_approval.approve(org, [no], user)
        notice = f"✅ “{c['title']}” approved."
    elif do == "weekly_skip":
        card_approval.skip(org, no, user)
        notice = f"⏭ “{c['title']}” skipped. Nobody gets it."
    else:  # weekly_unskip
        card_approval.unskip(org, no, user)
        notice = f"↩ “{c['title']}” is waiting for approval again."
    month = card_approval.month_of(org, c["position"])
    return [{"pop": True}, {"updateCard": back_to(month, notice)}], notice


# ---------- employees ----------

def learner_sections(user: AIDLUser, org: Organization) -> list[dict]:
    """After the licence: the weekly cards that are due, each with ✅ Got it, or when the next one comes."""
    if not user.licence_issued:
        return []
    weekly.deliver(user, org)
    todo = weekly.pending(user)
    done, total = weekly.counts(user)
    sections = []
    for i, row in enumerate(todo[:SHOW_PENDING]):
        widgets = [
            *addon_cards.weekly(row.card_no),
            ui._buttons(ui._button("Got it", "weekly_ack", no=row.card_no, filled=True)),
        ]
        if i == 0 and len(todo) > SHOW_PENDING:
            widgets.append(ui._muted(f"{len(todo) - SHOW_PENDING} more card{'' if len(todo) - SHOW_PENDING == 1 else 's'} "
                                     "after these."))
        sections.append(ui._section(widgets))
    if not todo:
        when = weekly.next_slot(user, org)
        lines = [ui._item("✅ You're all caught up",
                          f"Read {done} of {total} weekly card{'' if total == 1 else 's'}" if total
                          else "Nothing to read right now", ui.GREEN)]
        if total:
            lines.insert(0, ui._text(f"{ui._bar(done, total)}"))
        lines.append(ui._divider())
        lines.append(ui._item(f"📅 {when:%A %d %B}" if when else "📬 New cards",
                              "Your next card arrives. We'll email you." if when else
                              "They show up here and in your inbox.", ui.BLUE, top="NEXT CARD"))
        lines.append(ui._buttons(ui._refresh()))
        sections.append(ui._section(lines, "🃏 Weekly cards"))
    return sections
