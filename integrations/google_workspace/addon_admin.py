"""The Admin Center in the Gmail side panel: a short first card, and one card for each thing it opens.

    home_card(user, org)          hello, the team at a glance, the numbered steps, Manage, the latest news
    view(name, user, org)         a card opened from it: policy, team, start, progress, cards or plan

A step's button says "Open" until the step is done, then "View". Cards open on top of the first card.
"""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone

from api.models import AIDLUser, AupUpload, CardApproval, Organization
from integrations.moodle import flow

from . import addon as ui
from . import progress
from .models import WorkspaceInvite

VIEWS = {"policy", "team", "start", "progress", "cards", "plan"}
TEAM_ROWS = 40  # people listed in the side panel (the CSV has everyone)
TEAM_ICONS = {"ok": "✅", "go": "🚗", "bad": "⛔"}  # progress.py tones; "" = waiting
LATEST = 3


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _open(name: str, text: str = "Open") -> dict:
    return ui._button(text, "open", v=name)


# ---------- the first card ----------

def _policy_step(org: Organization) -> tuple[str, bool]:
    from api import aup_upload, trial

    from . import addon_policy

    states = addon_policy.pc.statuses(org)
    topics = [n for n in addon_policy.ordered(org) if not addon_policy.is_locked(org, n)]
    done = sum(n in states for n in topics)
    if aup_upload.can_upload(org):
        up = aup_upload.latest(org)
        if up is not None and up.status == AupUpload.Status.READY:
            return "Your policy file is ready. Check the cards", False
    return f"{done} of {len(topics)} cards approved{' on the Trial' if trial.is_trial(org) else ''}", done > 0


def _steps(org: Organization, t: dict, people: int) -> list[dict]:
    steps = []
    for c in t["onboarding"]:
        done = c["status"] == "approved"
        steps.append((ui._esc(c["label"]), f"Approved{' by ' + ui._esc(c['by']) if c.get('by') else ''}" if done
                      else "Read the card and approve it", done,
                      ui._button("View" if done else "Open", "card_preview", item=c["item"])))
    text, done = _policy_step(org)
    steps.append(("📄 Your AI policy", text, done, _open("policy", "View" if done else "Open")))
    steps.append(("👥 Your team", f"{_count(people, 'person', 'people')} added" if people else "Nobody added yet",
                  people > 0, _open("team", "View" if people else "Open")))
    steps.append(("🏁 Start the programme", "Running" if t["started"] else "Everyone gets their Welcome card",
                  t["started"], _open("start", "View" if t["started"] else "Open")))
    return steps


def _glance(org: Organization, team: list[dict], started: bool) -> list[dict]:
    """Ten squares, "2 of 3 licensed" and the three counts; nothing before anyone is added."""
    if not team:
        return []
    s = progress.summary(team)
    renewal = "   ".join(x for x in (
        f'<font color="{ui.AMBER}">🔄 <b>{s["renewing"]}</b> renewing</font>' if s["renewing"] else "",
        f'<font color="{ui.RED}">⛔ <b>{s["expired"]}</b> expired</font>' if s["expired"] else "") if x)
    return [
        ui._text(f"{ui._bar(s['licensed'], len(team))}<br><b>{s['licensed']} of {len(team)}</b> licensed"),
        ui._info(f'<font color="{ui.GREEN}">✅ <b>{s["licensed"]}</b> licensed</font>   '
                 f'<font color="{ui.BLUE}">🚗 <b>{s["in_progress"]}</b> {"in progress" if started else "joined"}</font>   '
                 f'<font color="{ui.MUTED}">✉️ <b>{s["invited"]}</b> invited</font>', top="Your team"),
        ui._text(renewal) if renewal else None,
    ]


def _latest(org: Organization) -> list[dict]:
    """The last few things that happened: approvals, invites, the start and new licences."""
    from api import admin_setup, card_approval

    oid = str(org.pk)
    news = []
    for r in CardApproval.objects.filter(organization_id=oid, card_key__in=card_approval.ONBOARDING,
                                         status=CardApproval.Status.APPROVED):
        by = f" by {ui._esc(r.decided_by_name)}" if r.decided_by_name else ""
        news.append((r.decided_at, f"{card_approval.ONBOARDING_LABEL[r.card_key]} approved{by}"))
    for inv in WorkspaceInvite.objects.filter(organization_id=oid).order_by("-invited_at")[:LATEST]:
        news.append((inv.invited_at, f"✉️ {ui._esc(inv.email)} invited"))
    for u in (AIDLUser.objects.filter(organization_id=oid, licence_issued=True, licence_issued_at__isnull=False)
              .order_by("-licence_issued_at")[:LATEST]):
        news.append((u.licence_issued_at, f"🪪 {ui._esc(u.full_name or u.email)} got their licence"))
    started = admin_setup.state(org).get("flow_started")
    if started:
        try:
            when = datetime.fromisoformat(started)
            news.append((when if timezone.is_aware(when) else timezone.make_aware(when), "🏁 The programme started"))
        except (TypeError, ValueError):
            pass
    news.sort(key=lambda x: x[0], reverse=True)
    return [ui._text(f'{text}<br><font color="{ui.MUTED}">{when:%d %b %Y}</font>') for when, text in news[:LATEST]]


def home_card(user: AIDLUser, org: Organization, notice: str = "", extra: list | None = None) -> dict:
    """`extra`: sections shown first (e.g. "Use this file as our AI policy" on an email with one attached)."""
    from api import trial

    t = flow.teacher_context(org)
    team = progress.rows(org)
    name = ui._esc(org.name)
    hello = (f"here's how {name} is doing." if t["started"] else
             f"let's get {name} on the road. Your team gets its first card when you start.")
    steps = _steps(org, t, len(team))
    rows = [ui._item(title, f"✅ {text}" if done else text, ui.GREEN if done else ui.MUTED, button, top=f"STEP {i}")
            for i, (title, text, done, button) in enumerate(steps, 1)]
    plan = trial.line(org) if trial.is_trial(org) else ""
    return ui._card("AIDL Admin Center", f"{org.name} · Admin", (extra or []) + [
        ui._section([ui._text(f"👋 <b>Hi {ui._esc(ui._first_name(user))}</b>, {hello}"),
                     *_glance(org, team, t["started"])]),
        ui._section(ui._listed(rows), ("✅ " if all(s[2] for s in steps) else "") + "Get your team started"),
        ui._section(ui._listed([
            ui._item("📊 Progress", "Who has done what", button=_open("progress")),
            ui._item("🗂️ Cards", "Card days and the library", button=_open("cards")),
            ui._item("💳 Your plan", ui._esc(plan or f"{ui.plan_label(org)} plan"), button=_open("plan")),
        ]), "Manage"),
        ui._section(_latest(org), "Latest"),
        ui._section([ui._buttons(ui._refresh())]),
    ], notice)


# ---------- the cards it opens ----------

def view(name: str, user: AIDLUser, org: Organization, notice: str = "") -> dict:
    title, sections = {"policy": _policy, "team": _team, "start": _start, "progress": _progress, "cards": _cards,
                       "plan": _plan}[name](user, org)
    return ui._card(title, f"{org.name} · Admin",
                    sections + [ui._section([ui._buttons(ui._button("← Back", "home"))])], notice)


def _policy(user, org):
    from . import addon_policy

    return "Your AI policy", [ui._section(addon_policy.section(user, org))]


def _cards(user, org):
    from . import addon_weekly

    return "🃏 Weekly cards", [ui._section(addon_weekly.section(org))]


def _plan(user, org):
    from . import addon_plan

    return "Your plan", addon_plan.view(user, org)


def _people(team: list[dict], remind: bool) -> list[dict]:
    rows = []
    for r in team[:TEAM_ROWS]:
        invited = r["key"].startswith("i:")
        icon = "✉️" if invited else TEAM_ICONS.get(r["tone"], "⏳")
        color = ui.MUTED if invited else {"ok": ui.GREEN, "go": ui.BLUE, "bad": ui.RED}.get(r["tone"], ui.AMBER)
        rows.append(ui._item(f"{icon} {ui._esc(r['name'])}", ui._esc(r["status"]), color,
                             ui._button("Remind", "remind", who=r["key"]) if remind and r["can_remind"] else None,
                             top=ui._esc(r["email"]) if r["name"] != r["email"] else ""))
    rows = ui._listed(rows)
    if len(team) > TEAM_ROWS:
        rows.append(ui._muted(f"…and {len(team) - TEAM_ROWS} more."))
    return rows


def _progress(user, org):
    team = progress.rows(org)
    if not team:
        return "Progress", [ui._section([ui._muted("Nobody yet. Add your team and they'll show up here."),
                                         ui._buttons(_open("team", "Add your team"))])]
    waiting = progress.summary(team)["remindable"]
    rows = _people(team, remind=True)
    if waiting:
        rows.append(ui._buttons(ui._button(f"🔔 Remind everyone ({waiting})", "remind", who="all")))
    return "Progress", [ui._section(_glance(org, team, flow.teacher_context(org)["started"])),
                        ui._section(rows, "Who has done what")]


def _team(user, org):
    team = progress.rows(org)
    domain = user.email.rsplit("@", 1)[-1] if "@" in user.email else ""
    invite = [
        ui._text("👥 <b>From your Google directory</b>"),
        ui._muted("Pick people from your company's directory, or invite everyone in one go."),
        ui._buttons(ui._button("✉️ Invite everyone at the company", "dir_invite_all", filled=True)),
        ui._buttons(ui._button("👥 Choose people", "dir_open")),
        ui._divider(),
        ui._text("✉️ <b>By email</b>"),
        ui._muted(f"Colleagues' work emails (only @{ui._esc(domain)}). Each one gets an email to join with Google."),
        {"textInput": {"name": "emails", "label": "Work emails", "type": "MULTIPLE_LINE",
                       "hintText": f"ben@{domain}, carla@{domain}"}},
        ui._buttons(ui._button("✉️ Send invites", "invite", filled=True)),
        ui._divider(),
        # Outside people are the exception, so the form lives one click away (outside_card), not here.
        ui._row(f'<font color="{ui.MUTED}">Need someone without an @{ui._esc(domain)} address?</font>',
                button=ui._button("Add from outside", "outside_open")),
    ]
    people = _people(team, remind=False) or [ui._muted("Nobody added yet. Invite your colleagues above.")]
    return "Your team", [ui._section(invite, "Invite your team"),
                         ui._section(people, f"Your team · {len(team)}")]


def _start(user, org):
    t = flow.teacher_context(org)
    team = progress.rows(org)
    if t["started"]:
        return "Start the programme", [ui._section([
            ui._text(f'<font color="{ui.GREEN}"><b>✅ The programme is running.</b></font>'),
            ui._muted("New people get their Welcome card when they join."),
            ui._buttons(_open("progress", "See progress"))])]
    text, has_policy = _policy_step(org)
    rows = [ui._item(ui._esc(c["label"]), "✅ Approved" if c["status"] == "approved" else "Not approved yet",
                     ui.GREEN if c["status"] == "approved" else ui.AMBER) for c in t["onboarding"]]
    rows.append(ui._item("📄 Your AI policy", f"✅ {text}" if has_policy else text,
                         ui.GREEN if has_policy else ui.MUTED))
    rows.append(ui._item("👥 Your team", f"✅ {_count(len(team), 'person', 'people')} added" if team
                         else "Nobody added yet", ui.GREEN if team else ui.MUTED))
    return "Start the programme", [
        ui._section(ui._listed(rows), "Before you start"),
        ui._section([
            ui._muted("When you start, everyone in your team gets their Welcome card and creates a provisional "
                      "licence with their own avatar. It becomes valid once they've finished every card." if t["ready"] else
                      "Approve the Traffic Light Check and the Highway Code first. Then you can start."),
            ui._buttons(ui._button("Start the programme", "start", filled=True, disabled=not t["ready"]))])]
