"""Weekly plan cards in the Gmail side panel (weekly.py does the delivering).

Admins: a "Weekly cards" section in the Admin Center (plan, pace, approved / waiting / skipped),
a month-by-month list, and each card on its own with Approve / Skip / Back, like the starter cards.
Employees: after their licence, the cards that are due, each with ✅ Got it.
"""

from __future__ import annotations

from api import card_approval
from api.models import AIDLUser, Organization

from . import addon as ui
from . import weekly

STATUS = {card_approval.APPROVED: "✅ Approved", card_approval.SKIPPED: "⏭ Skipped",
          card_approval.WAITING: "⏳ Waiting for approval"}
COLOR = {card_approval.APPROVED: ui.GREEN, card_approval.SKIPPED: ui.MUTED, card_approval.WAITING: ui.AMBER}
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


def list_card(org: Organization, month: int, notice: str = "") -> dict:
    """One month of the package: each card's title, topic and status, with See."""
    months = card_approval.months(org)
    month = min(max(1, month), months)
    cards = card_approval.month_cards(org, month)
    # The topic goes in the wrapped text, not the top label: Gmail cuts a top label off with "…".
    rows = ui._listed([ui._row(f'<b>{ui._esc(c["title"])}</b><br>'
                               + (f'<font color="{ui.MUTED}">{ui._esc(c["category"])}</font><br>'
                                  if c.get("category") else "")
                               + f'<font color="{COLOR[c["approval"]]}">{STATUS[c["approval"]]}</font>',
                               top=f"CARD {c['position']}", button=ui._button("See", "weekly_card", no=c["no"]))
                       for c in cards])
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


def card_view(org: Organization, no: str, notice: str = "") -> dict:
    """One card as the team will see it, with Approve / Skip and Back."""
    c = find(org, no)
    if c is None:
        return ui.message_card("Card not found", "This card isn't in your plan any more.",
                               ui._button("← Back", "weekly_back", month=1))
    month = card_approval.month_of(org, c["position"])
    status = c["approval"]
    buttons = [
        ui._button("✅ Approve", "weekly_approve", no=no, filled=True) if status != card_approval.APPROVED else None,
        ui._button("⏭ Skip", "weekly_skip", no=no) if status == card_approval.WAITING else None,
        ui._button("↩ Undo skip", "weekly_unskip", no=no) if status == card_approval.SKIPPED else None,
        ui._button("← Back", "weekly_back", month=month),
    ]
    return ui._card(ui._esc(c["title"]), f"Card {c['position']} · Month {month} · preview", [
        ui._section([ui._muted(ui._esc(c.get("category", ""))), *ui._picture(f"pkg-{no}", org, c["title"])]),
        ui._section([ui._text(f"<b>{STATUS[status]}</b>"), ui._buttons(*buttons)]),
    ], notice)


def admin_action(user: AIDLUser, org: Organization, do: str, p: dict):
    """(navigations, notice) for the admin's weekly-card buttons."""
    month = int(p.get("month") or 1) if str(p.get("month") or "1").lstrip("-").isdigit() else 1
    no = p.get("no", "")
    if do == "weekly_list":  # from the Admin Center: on top of it; Earlier / Later: in place
        return [{"updateCard" if p.get("nav") else "pushCard": list_card(org, month)}], ""
    if do == "weekly_back":  # a card → its month's list, with fresh statuses
        return [{"pop": True}, {"updateCard": list_card(org, month)}], ""
    if do == "weekly_card":
        return [{"pushCard": card_view(org, no)}], ""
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
    return [{"pop": True}, {"updateCard": list_card(org, month, notice)}], notice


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
        c = weekly.card(row.card_no)
        widgets = [
            ui._text(f'<font color="{ui.AMBER}">○ New card · read it, then press Got it</font>'),
            ui._muted(ui._esc(c.get("hook") or "Your AI awareness card. It takes about 30 seconds.")),
            *ui._picture(f"pkg-{row.card_no}", org, c.get("title", "AIDL card")),
            ui._buttons(ui._button("✅ Got it", "weekly_ack", no=row.card_no, filled=True)),
        ]
        if i == 0 and len(todo) > SHOW_PENDING:
            widgets.append(ui._muted(f"{len(todo) - SHOW_PENDING} more card{'' if len(todo) - SHOW_PENDING == 1 else 's'} "
                                     "after these."))
        sections.append(ui._section(widgets, f"🃏 {ui._esc(c.get('title', 'AIDL card'))}"))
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
