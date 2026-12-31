"""The Admin Center in the Gmail side panel: a short first card, and one card for each thing it opens.

    home_card(user, org)          hello, the team at a glance, the numbered steps, Manage, the latest news
    view(name, user, org)         a card opened from it: policy, team, start, progress, cards or plan

A step's button says "Open" until the step is done, then "View". Cards open on top of the first card.

It opens for the organization's edition (api.editions, chosen at sign-up). A hospital also has a job and a shift for
each person, cards for each job, a card time for each shift, and licences by staff group. A school has the same, and its
own details and Students cards (addon_school.py).
"""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone

from api import editions
from api.models import AIDLUser, AupUpload, CardApproval, Organization
from integrations.moodle import flow

from . import addon as ui
from . import progress
from .models import WorkspaceInvite

VIEWS = {"policy", "team", "start", "progress", "cards", "plan"}
SCHOOL_VIEWS = {"school", "students"}
TEAM_ROWS = 40  # people listed in the side panel (the CSV has everyone)
PROGRESS_ROWS = 20  # Progress has more on it, and a card takes 100 rows
DEPARTMENT_ROWS = 10
TEAM_ICONS = {"ok": "✅", "go": "🚗", "bad": "⛔"}  # progress.py tones; "" = waiting
LATEST = 3


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def views(org: Organization) -> set[str]:
    return VIEWS | SCHOOL_VIEWS if editions.is_school(org) else VIEWS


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
    return f"{done} of {len(topics)} cards approved{' on the Trial' if trial.is_trial(org) and not editions.is_school(org) else ''}", done > 0


def _without_job(org: Organization) -> int:
    """A hospital's or school's people who joined but have no job yet: they get the general cards."""
    from api.licensing import learners

    return learners(org).filter(job="").count() if editions.has_jobs(org) else 0


def _steps(org: Organization, t: dict, people: int) -> list[dict]:
    steps = []
    for c in t["onboarding"]:
        done = c["status"] == "approved"
        steps.append((ui._esc(c["label"]), f"Approved{' by ' + ui._esc(c['by']) if c.get('by') else ''}" if done
                      else "Read the card and approve it", done,
                      ui._button("View" if done else "Open", "card_preview", item=c["item"])))
    if editions.is_school(org):
        from . import addon_school

        text, done = addon_school.line(org)
        steps.append(("🏫 School details", ui._esc(text), done, _open("school", "View" if done else "Open")))
    text, done = _policy_step(org)
    steps.append(("📄 Your AI policy", text, done, _open("policy", "View" if done else "Open")))
    jobless = _without_job(org)
    steps.append(("👥 Your team", (f"{_count(people, 'person', 'people')} added" if people else "Nobody added yet")
                  + (f" · {jobless} without a job" if jobless else ""),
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
            ui._item("🗂️ Cards", "Cards for each job and shift" if editions.has_jobs(org) else
                     "Card days and the library", button=_open("cards")),
            *([ui._item("🎓 Students", "They drive in Google Classroom", button=_open("students"))]
              if editions.is_school(org) else []),
            ui._item("💳 Your plan", ui._esc(plan or f"{ui.plan_label(org)} plan"), button=_open("plan")),
        ]), "Manage"),
        ui._section(_latest(org), "Latest"),
        ui._section([ui._buttons(ui._refresh())]),
    ], notice)


# ---------- the cards it opens ----------

def view(name: str, user: AIDLUser, org: Organization, notice: str = "", stage: str = "", typed: dict | None = None) -> dict:
    if name == "progress":
        title, sections = _progress(user, org, stage)
    elif name in SCHOOL_VIEWS:
        from . import addon_school

        title, sections = (("School details", addon_school.details(user, org, typed)) if name == "school" else
                           ("Students", addon_school.students(user, org)))
    else:
        title, sections = {"policy": _policy, "team": _team, "start": _start, "cards": _cards,
                           "plan": _plan}[name](user, org)
    return ui._card(title, f"{org.name} · Admin",
                    sections + [ui._section([ui._buttons(ui._button("← Back", "home"))])], notice)


def _policy(user, org):
    from . import addon_policy

    return "Your AI policy", [ui._section(addon_policy.section(user, org))]


def _cards(user, org):
    from . import addon_weekly

    return "🃏 Weekly cards", [ui._section(addon_weekly.section(org)), *addon_weekly.more(org)]


def _plan(user, org):
    from . import addon_plan

    return "Your plan", addon_plan.view(user, org)


def _people(team: list[dict], remind: bool, limit: int = TEAM_ROWS, places: dict | None = None,
            by_job: bool = False) -> list[dict]:
    """`places` {row key: where they work}: each person's, with Edit (the Team card)."""
    rows = []
    for r in team[:limit]:
        invited = r["key"].startswith("i:")
        icon = "✉️" if invited else TEAM_ICONS.get(r["tone"], "⏳")
        color = ui.MUTED if invited else {"ok": ui.GREEN, "go": ui.BLUE, "bad": ui.RED}.get(r["tone"], ui.AMBER)
        place = ui._esc((places or {}).get(r["key"], ""))
        email = ui._esc(r["email"]) if r["name"] != r["email"] else ""
        # A hospital's or school's job, department and shift go in the text, which wraps: Gmail cuts a long top label off.
        name = f"{icon} {ui._esc(r['name'])}" + (f"</b><br>{place}<b>" if by_job and place else "")
        rows.append(ui._item(name, ui._esc(r["status"]), color,
                             ui._button("Remind", "remind", who=r["key"]) if remind and r["can_remind"] else
                             ui._button("Edit", "person_open", who=r["key"]) if r["key"] in (places or {}) else None,
                             top=email if by_job else ", ".join(x for x in (email, place) if x)))
    rows = ui._listed(rows)
    if len(team) > limit:
        rows.append(ui._muted(f"…and {len(team) - limit} more."))
    return rows


def _share(title: str, n: int, of: int, button: dict | None = None) -> dict:
    """"Policy cards", a bar and "1 of 3"."""
    return ui._row(f"<b>{ui._esc(title)}</b><br>{ui._bar(n, of, 7)} {n}\N{NO-BREAK SPACE}of\N{NO-BREAK SPACE}{of}", button=button)


def _progress(user, org, stage=""):
    from api import programme

    team = progress.rows(org)
    if not team:
        return "Progress", [ui._section([ui._muted("Nobody yet. Add your team and they'll show up here."),
                                         ui._buttons(_open("team", "Add your team"))])]
    waiting = progress.summary(team)["remindable"]
    started = flow.teacher_context(org)["started"]
    names = dict(progress.STAGES)
    stage = stage if stage in names else ""
    groups = {key: [r for r in team if progress.stage(r) == key] for key in names}
    stages = [_share(label, len(groups[key]), len(team),
                     ui._button("Show", "progress_stage", stage=key) if groups[key] and key != stage else None)
              for key, label in progress.STAGES if groups[key] or key not in ("invited", "renewing", "expired")]
    shown = groups[stage] if stage else team
    rows = _people(shown, remind=True, limit=PROGRESS_ROWS)
    if stage:
        rows.append(ui._buttons(ui._button("Show everyone", "progress_stage")))
    if waiting:
        rows.append(ui._buttons(ui._button(f"🔔 Remind everyone ({waiting})", "remind", who="all")))
    departments = [_share(d["name"], d["licensed"], d["people"]) for d in programme.by_department(org)[:DEPARTMENT_ROWS]]
    agreed = [_share(f"{a['n']}. {a['title']}" if a["n"] else a["title"], a["agreed"], a["of"])
              for a in progress.agreed(org) if a["of"]]
    return "Progress", [
        ui._section(_glance(org, team, started)),
        ui._section(stages, "Where everyone is"),
        ui._section(rows, f"{names[stage]} · {len(shown)}" if stage else "Who has done what"),
        ui._section([_share(g["name"], g["licensed"], g["people"]) for g in progress.by_group(org)],
                    "Valid licences by group"),
        ui._section(departments, "Valid licences by department"),
        ui._section(agreed, "Who has agreed to what"),
        ui._section([ui._muted("Every person and card, with the version and the date they agreed. It comes to your "
                               "inbox as a file that opens in Excel or Google Sheets."),
                     ui._buttons(ui._button("📩 Email me the record", "record_email"))], "Record for an audit"),
    ]


def _choice(name: str, label: str, options: list[tuple[str, str]], now: str) -> dict:
    return {"selectionInput": {"name": name, "label": label, "type": "DROPDOWN",
                               "items": [{"text": t, "value": v, "selected": v == now} for t, v in options]}}


def person_card(org: Organization, key: str, notice: str = "") -> dict | None:
    """Team → Edit: where this person works (a hospital or school: also their job and shift). None when they aren't in the team any more."""
    from api import programme

    person = progress.member(org, key)
    if person is None:
        return None
    names = programme.departments(org)
    if person.department and person.department not in names:
        names.insert(0, person.department)
    by_job = editions.has_jobs(org)
    jobs = [("No job yet", "")] + [(j, j) for j, _clinical in editions.jobs(org)]
    shifts = [(f"{label}, cards at {when} UTC", key) for key, label, when in programme.shifts(org)]
    return ui._card(ui._esc(person.full_name or person.email), f"{org.name} · Your team", [ui._section([
        ui._muted(ui._esc(person.email)),
        _choice("job", "Job", jobs, person.job) if by_job else None,
        ui._muted("The job decides which cards they get and which policy points they read first.") if by_job else None,
        _choice("department", "Department", [("No department", "")] + [(d, d) for d in names], person.department),
        ui._muted("Progress shows the valid licences in each department."),
        _choice("shift", "Shift", shifts, programme.shift_of(org, person)) if by_job else None,
        ui._buttons(ui._button("Save", "person_save", who=key, filled=True),
                    ui._button("← Back", "open", v="team", back=1)),
    ])], notice)


def _team(user, org):
    from api.licensing import learners

    team = progress.rows(org)
    noun, by_job = editions.noun(org), editions.has_jobs(org)
    places = {f"u:{p.pk}": progress.place(org, p) for p in learners(org)}
    jobless = _without_job(org)
    domain = user.email.rsplit("@", 1)[-1] if "@" in user.email else ""
    invite = [
        ui._text("👥 <b>From your Google directory</b>"),
        ui._muted(f"Pick people from your {noun}'s directory, or invite everyone in one go."),
        ui._buttons(ui._button(f"✉️ Invite everyone at the {noun}", "dir_invite_all", filled=True)),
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
    people = _people(team, remind=False, places=places, by_job=by_job) or [
        ui._muted("Nobody added yet. Invite your colleagues above.")]
    if jobless:
        people.insert(0, ui._text(f"⚠️ <b>{_count(jobless, 'person has', 'people have')} no job yet.</b> Press Edit and choose "
                                  "it, so they get the cards for their job."))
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
    from . import ops

    waiting = ops.before_start(org)
    ready = bool(t["ready"] and has_policy and team and not waiting)
    rows = [ui._item(ui._esc(c["label"]), "✅ Approved" if c["status"] == "approved" else "Not approved yet",
                     ui.GREEN if c["status"] == "approved" else ui.AMBER) for c in t["onboarding"]]
    if editions.is_school(org):
        from api import trial

        from . import addon_school

        text_, done = addon_school.line(org)
        ordered = not trial.is_trial(org)
        rows += [ui._item("🏫 School details", f"✅ {ui._esc(text_)}" if done else ui._esc(text_), ui.GREEN if done else ui.AMBER),
                 ui._item("💳 The School plan", "✅ Active" if ordered else "Order it to start", ui.GREEN if ordered else ui.AMBER,
                          None if ordered else _open("plan"))]
    rows.append(ui._item("📄 Your AI policy", f"✅ {text}" if has_policy else text,
                         ui.GREEN if has_policy else ui.MUTED))
    rows.append(ui._item("👥 Your team", f"✅ {_count(len(team), 'person', 'people')} added" if team
                         else "Nobody added yet", ui.GREEN if team else ui.MUTED))
    return "Start the programme", [
        ui._section(ui._listed(rows), "Before you start"),
        ui._section([
            ui._muted("When you start, everyone in your team gets their Welcome card and creates a provisional "
                      "licence with their own avatar. It becomes valid once they've finished every card." if ready else
                      "The programme can start once everything above is done." if editions.is_school(org) else
                      "The programme can start once the first four steps are done."),
            ui._buttons(ui._button("Start the programme", "start", filled=True, disabled=not ready))])]
