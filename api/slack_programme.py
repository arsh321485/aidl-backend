"""Running the programme from Slack: the edition, the Traffic Light Check with own data types, the awareness cards
by topic and by job, and Progress with its people, reported problems, quick checks and audit record.

Progress shows an admin everyone and a department lead only their own department (programme.team).
"""

from __future__ import annotations

import json

from django.utils import timezone

from . import aup_store, card_approval, editions, licensing, plans, policy_cards as pc, problem_reports, programme, traffic_lights
from .models import Acknowledgement, AIDLUser, Organization, ProblemReport
from .slack_kit import (DIVIDER, actions, button, confirm, context, error, field, meta_of, modal, option, plural, section,
                        select, value_of)

LIGHTS, CARDS, LIBRARY, PROGRESS, STAGE = ("aidl_lights", "aidl_cards_plan", "aidl_library", "aidl_progress", "aidl_stage")
ALL = "all"
PER_PAGE = 20
STAGES = {"new": "Not started", "make": "Creating their licence", "rules": "Traffic Light and Highway Code",
          "policy": "Policy cards", "wait": "Waiting for a licence", "hold": "Licence on hold", "valid": "Valid licence",
          "exp": "Licence expired"}
ONLY_IF_ANY = ("wait", "hold", "exp")
_STAGE_OF = {"welcome": "new", "avatar": "make", "traffic_light": "rules", "highway_code": "rules", "policy": "policy",
             "licence": "wait"}


# ---------- the edition ----------

def edition_block(org: Organization) -> dict | None:
    """Company or hospital, until the first card is approved."""
    if editions.of(org) == editions.SCHOOL or not editions.can_change(org):
        return None
    hospital = editions.is_hospital(org)
    to, name = (editions.COMPANY, "company") if hospital else (editions.HOSPITAL, "hospital")
    what = ("*AIDL for a hospital*\nHospital policy cards, and awareness cards for each job." if hospital else
            "*AIDL for a company*\nWork in a hospital? There is an edition with its own policy and cards for each job.")
    return section(what, button(f"Use the {name} edition", "aidl_edition", to, confirm=confirm(
        f"Use the {name} edition?", "Your policy answers start again from our recommendations. You can't change the "
        "edition once you have approved a card.", "Use it")), block_id="aidl_edition")


# ---------- Traffic Light Check ----------

_ROWS = (("r", "🔴 Red: stop", "Never goes into AI", "Merger plans"),
         ("a", "🟡 Amber: caution", "Approved tools only, names removed", "Supplier prices"),
         ("g", "🟢 Green: go", "Fine in any approved AI tool", "Published brochures"))


def lights_view(org: Organization, meta: dict, plans_url: str = "") -> dict:
    from . import card_image

    approved, paid = card_approval.is_approved(org, "traffic_light"), traffic_lights.allowed(org)
    edited, running = traffic_lights.is_edited(org), _started(org)
    blocks = [{"type": "image", "image_url": card_image.image_url("traffic_light", org),
               "alt_text": card_image.alt_text("traffic_light")}]
    if approved:
        blocks.append(context("✅ Card approved." + (" You changed this card. Everyone will be asked to read it again."
                                                    if edited and running else "")))
    if not paid:
        blocks += [DIVIDER, section("*Add your own data types*\n" + "With Basic or Advanced you can add your company's own "
                                    "data types to red, amber and green. The Trial uses the standard card."
                                    .replace("company", editions.noun(org)),
                                    button("See the plans", "aidl_link_plans", "plans", url=plans_url) if plans_url else None)]
        return modal(LIGHTS, "Traffic Light Check", blocks, submit="" if approved else "Approve this card", meta=_keep(meta))
    draft = traffic_lights.draft(org)
    blocks += [DIVIDER, section("*Add your own data types*\nThey join the standard list on the card. Write one on each line.")]
    for key, label, hint, example in _ROWS:
        words = "\n".join(draft[key])
        blocks.append(field(f"light_{key}", label, {
            "type": "plain_text_input", "action_id": "v", "multiline": True,
            "placeholder": {"type": "plain_text", "text": f"For example: {example}"},
            **({"initial_value": words} if words else {})}, optional=True, hint=hint))
    if approved:
        blocks.append(context("Everyone who has read the card is asked to read the new version." if running else
                              "Your team gets the new version when the programme starts."))
    return modal(LIGHTS, "Traffic Light Check", blocks, submit="Send the new version" if approved else "Approve this card",
                 meta=_keep(meta))


def submit_lights(org: Organization, admin: AIDLUser, view: dict) -> dict:
    was = card_approval.is_approved(org, "traffic_light")
    if traffic_lights.allowed(org):
        typed = {key: value_of(view, f"light_{key}").splitlines() for key, *_ in _ROWS}
        try:
            traffic_lights.save_draft(org, typed)
        except ValueError as exc:
            return error(_block_of(typed, str(exc)), str(exc))
        if was and not traffic_lights.is_edited(org):
            return {"notice": "Nothing changed. Your team keeps the card it has."}
        traffic_lights.approve(org, admin)
    else:  # the standard card
        card_approval.approve_onboarding(org, "traffic_light", admin)
        _send_waiting(org)
    return {"approved": "approved the Traffic Light Check.",
            "notice": "✅ Traffic Light Check approved." if not was else "✅ The new Traffic Light Check is approved."}


def _send_waiting(org: Organization) -> None:
    from . import employee_flow
    from .slack_modals import in_background

    if _started(org):
        in_background(employee_flow.post_waiting_cards, org, "traffic_light")


def _block_of(typed: dict, words: str) -> str:
    """The box the problem is in: the last one that has the quoted text, or a line that is too long."""
    quoted = words.split('"')[1].casefold() if words.count('"') > 1 else ""
    hits = [k for k, lines in typed.items() for line in lines
            if (" ".join(line.split()).casefold() == quoted if quoted else len(" ".join(line.split())) > traffic_lights.MAX_LENGTH)]
    return f"light_{hits[-1] if hits else 'r'}"


def _keep(meta: dict) -> dict:
    return {k: v for k, v in meta.items() if k in ("channel_id", "dept")}


def _started(org: Organization) -> bool:
    from .admin_setup import started

    return started(org)


# ---------- awareness cards ----------

def cards_view(org: Organization, meta: dict, job: str = "") -> dict:
    """What each person gets: how many cards, on which days, and which topics (by job in a hospital)."""
    jobs = [name for name, _clinical in editions.jobs(org)]
    job = job if job in jobs else jobs[0] if jobs else ""
    cards = plans.year(org, job=job)
    days = [plans.WEEKDAYS[d] for d in plans.schedule_of(org)["days"]]
    when = ", ".join(days[:-1]) + " and " + days[-1] if len(days) > 1 else days[0]
    blocks = [section(f"*{len(cards)} cards on the {plans.plan_of(org)['label']} plan.* The first arrives with the licence, "
                      f"then one every {when}, at the start of each person's shift."),
              actions("cards_do", button("📋 Approve cards", "aidl_cards_review", "1", style="primary"),
                      button("🔍 Card library", "aidl_library_open", "library"))]
    if job:
        role = editions.role_of_job(org, job)
        points = "; ".join(f"{n}. {pc.short(org, n)}" for n in role["points"])
        first = "; ".join((plans.card_by_no(no) or {}).get("title", no) for no in role["first"])
        blocks += [DIVIDER, section("*Show the cards for*", select("aidl_cards_job", [option(j, j) for j in jobs], job)),
                   context(f"*Each job gets its own cards, in its own order.*\nPolicy points shown first: {points}."),
                   context(f"*First cards:* {first}.")]
    blocks += [DIVIDER, section("*Cards to be sent, by topic*")]
    group, lines = "", []
    for topic in plans.by_topic(org, cards, job):
        if topic["group"] != group:
            group = topic["group"]
            lines.append(f"\n*{group}*")
        lines.append(f"{len(topic['cards'])}  ·  {topic['title']}")
    listed = sum(len(t["cards"]) for t in plans.by_topic(org, cards, job))
    if listed < len(cards):  # the general cards that open the programme belong to no topic
        lines.append(f"{len(cards) - listed}  ·  First cards for everyone")
    lines.append(f"*{len(cards)}  ·  Total*")
    blocks += [section("\n".join(lines[i:i + 30]).strip("\n")) for i in range(0, len(lines), 30)]
    return modal(CARDS, "Awareness cards", blocks, meta={**_keep(meta), "job": job})


def library_view(org: Organization, meta: dict, q: str = "") -> dict:
    found = [c for c in plans.library(org) if q.casefold() in " ".join(
        str(c.get(k) or "") for k in ("title", "category", "hook", "message", "action")).casefold()] if q else []
    blocks = [field("q", "Search the cards", {"type": "plain_text_input", "action_id": "v",
                                             **({"initial_value": q} if q else {}),
                                             "placeholder": {"type": "plain_text", "text": "For example: phishing"}})]
    if q:
        blocks.append(context(f"{plural(len(found), 'card')} found." + (" Here are the first 30." if len(found) > 30 else "")))
    blocks += [section(f"*{c['title']}*\n{c.get('category', '')}\n{(c.get('message') or c.get('hook') or '')[:400]}")
               for c in found[:30]]
    return modal(LIBRARY, "Card library", blocks, submit="Search", close="Back", meta=_keep(meta))


def submit_library(org: Organization, view: dict) -> dict:
    return {"response_action": "update", "view": library_view(org, meta_of(view), " ".join(value_of(view, "q").split())[:80])}


# ---------- where everyone is ----------

def _agreed(people: list[AIDLUser]) -> dict[str, set]:
    """{person: {(item, version)}} in one query."""
    out: dict[str, set] = {str(p.pk): set() for p in people}
    for uid, item, version in Acknowledgement.objects.filter(user_id__in=list(out)).values_list("user_id", "item", "version"):
        out[uid].add((item, version))
    return out


def stages(org: Organization, people: list[AIDLUser], agreed: dict | None = None) -> dict:
    """{person's id: STAGES key}. A few queries however many people there are."""
    from .employee_flow import stage

    agreed = _agreed(people) if agreed is None else agreed
    points = aup_store.required_points(org)
    needed = {(aup_store.point_item(n), v) for n, v in points.items()}
    needed.add(("traffic_light", traffic_lights.version(org)))
    now, out = timezone.now(), {}
    for p in people:
        have = agreed[str(p.pk)]
        if not p.licence_issued:
            out[p.pk] = _STAGE_OF[stage(p, org, rows=list(have), points=points)]
        elif p.licence_expires_at is not None and p.licence_expires_at < now:
            out[p.pk] = "exp"
        else:  # only someone with something left to agree to can be on hold
            out[p.pk] = "valid" if needed <= have or not licensing.is_held(p, org) else "hold"
    return out


def _people(org: Organization, viewer: AIDLUser, meta: dict) -> tuple[list[AIDLUser], str]:
    """(the people this viewer sees now, the department they are in or "")."""
    dept = programme.leads(viewer) or str(meta.get("dept") or "")
    team = programme.team(org, viewer)
    return list((team.filter(department=dept) if dept else team).order_by("full_name", "pk")), dept


def _bar(part: int, whole: int) -> str:
    full = round(10 * part / whole) if whole else 0
    return "`" + "█" * full + "░" * (10 - full) + "`"


def _bars(title: str, rows: list[tuple[str, int, int]], note: str = "") -> list[dict]:
    """[(label, part, whole)] as text bars, 20 to a section."""
    lines = [f"{_bar(part, whole)}  {part} of {whole}  ·  {label}" for label, part, whole in rows]
    if not lines:
        return []
    head = f"*{title}*\n" + (f"{note}\n" if note else "")
    return [DIVIDER, *(section((head if i == 0 else "") + "\n".join(lines[i:i + 20])) for i in range(0, len(lines), 20))]


def progress_view(org: Organization, viewer: AIDLUser, meta: dict, *, record_url: str = "", notice: str = "",
                  can_remind: bool = False) -> dict:
    lead = programme.leads(viewer)
    if not _started(org):
        return modal(PROGRESS, "Progress", [section("*Nothing to track yet*\nProgress appears here once the programme "
                                                    "starts.")], meta=_keep(meta))
    people, dept = _people(org, viewer, meta)
    agreed = _agreed(people)
    at = stages(org, people, agreed)
    n = len(people)
    count = {k: sum(v == k for v in at.values()) for k in STAGES}
    share = lambda k: round(100 * count[k] / n) if n else 0  # noqa: E731
    blocks = [section(notice)] if notice else []
    blocks.append(section(f"*{count['valid']} of {n} hold a valid licence*\n{_bar(count['valid'], n)}  {share('valid')}%"
                          + (f"\n{lead}. You see only the people in your department." if lead else "")))
    if not lead:
        blocks.append(actions("progress_dept", select("aidl_progress_dept", [
            option("All departments", ALL), *(option(d, d) for d in programme.departments(org))], dept or ALL)))
    blocks += [DIVIDER, context("Choose a stage to see who is in it.")]
    for key, label in STAGES.items():
        if count[key] or key not in ONLY_IF_ANY:
            blocks.append(section(f"*{count[key]}*  {label}  ·  {share(key)}% of team", button(
                "See who", "aidl_stage_open", key) if count[key] else None, block_id=f"stage_{key}"))
    left = sum(count[k] for k in ("new", "make", "rules", "policy", "hold", "exp"))
    if left and can_remind:
        blocks.append(actions("progress_remind", button(f"🔔 Remind {plural(left, 'person', 'people')}", "aidl_team_remind",
                                                        "remind", style="primary", confirm=confirm(
            "Send a reminder?", "Each of them gets the card they are on again.", "Remind"))))
    blocks += _groups(org, people, at, dept)
    blocks += _problems(org, people, lead)
    blocks += _bars("Quick checks, right first time", _quick(org, people), "A low bar shows a rule that people find hard.")
    cards = [(f"{no}. {pc.short(org, no)}", sum((aup_store.point_item(no), v) in agreed[str(p.pk)] for p in people), n)
             for no, v in sorted(aup_store.required_points(org).items())]
    blocks += _bars("Who has agreed to what", cards)
    blocks += [DIVIDER, section("*Record for an audit*\nEvery person and card, with the version, the date they agreed and "
                                "their quick check.", button("⬇ Download the record", "aidl_link_record", "record",
                                                             url=record_url) if record_url else None)]
    return modal(PROGRESS, "Progress", blocks, meta={**_keep(meta), "dept": "" if lead else dept})


def _groups(org: Organization, people: list[AIDLUser], at: dict, dept: str) -> list[dict]:
    def row(label, group):
        return label, sum(at[p.pk] == "valid" for p in group), len(group)

    out = []
    clinical = dict(editions.jobs(org))
    if clinical:
        groups = [(label, [p for p in people if clinical.get(p.job) is want])
                  for label, want in (("Clinical staff", True), ("Non-clinical staff", False))]
        out += _bars("Valid licences by group", [row(label, group) for label, group in groups if group])
    if not dept:
        by = {d: [p for p in people if p.department == d] for d in programme.departments(org)}
        rows = [row(d, group) for d, group in by.items() if group]
        out += _bars("Valid licences by department", rows) if len(rows) > 1 else []
    return out


def _problems(org: Organization, people: list[AIDLUser], lead: str) -> list[dict]:
    from .employee_flow import EMOJI

    who = {str(p.pk): p for p in people}
    rows = [r for r in ProblemReport.objects.filter(organization_id=str(org.pk)).order_by("-created_at") if r.user_id in who]
    waiting = [r for r in rows if r.closed_at is None]
    blocks = [DIVIDER, section("*Problems reported*" + ("" if rows else "\nNone yet. Staff can report a problem from their "
                                                       "AIDL chat in one tap."))]
    icons = {k: icon for k, icon, _t in problem_reports.KINDS(org)}
    for r in (waiting + [r for r in rows if r.closed_at])[:8]:  # the open ones first
        p = who[r.user_id]
        blocks.append(section(f"{EMOJI.get(icons.get(r.kind, 'help'), '❔')} *{problem_reports.kind_text(org, r.kind)}*\n"
                              f"{p.full_name or p.email}, {p.department or 'no department'}, "
                              f"{r.created_at:%d %b %Y}" + ("  ·  ✅ Dealt with" if r.closed_at else ""),
                              None if r.closed_at else button("Mark as dealt with", "aidl_report_close", r.pk),
                              block_id=f"report_{r.pk}"))
    if rows:
        blocks.append(context(f"{plural(len(rows), 'report')} in total, {len(waiting)} open."))
    return blocks


def _quick(org: Organization, people: list[AIDLUser]) -> list[tuple[str, int, int]]:
    """[(card, right first time, answered)]"""
    found: dict[str, list[int]] = {}
    for p in people:
        try:
            data = json.loads(p.quick_checks or "{}")
        except ValueError:
            continue
        for item, check in data.items():
            if isinstance(check, dict) and "first" in check:
                found.setdefault(item, []).append(bool(check["first"]))
    names = {"traffic_light": "Traffic Light Check",
             **{aup_store.point_item(n): f"{n}. {pc.short(org, n)}" for n in pc.topics(org)}}
    return [(name, sum(found[item]), len(found[item])) for item, name in names.items() if item in found]


def stage_view(org: Organization, viewer: AIDLUser, key: str, meta: dict, page: int = 1) -> dict:
    """The people in one stage, PER_PAGE at a time."""
    key = key if key in STAGES else "new"
    people, dept = _people(org, viewer, meta)
    at = stages(org, people)
    group = [p for p in people if at[p.pk] == key]
    pages = max(1, -(-len(group) // PER_PAGE))
    page = min(max(1, page), pages)
    shown = group[(page - 1) * PER_PAGE:page * PER_PAGE]
    blocks = [section(f"*{STAGES[key]}: {plural(len(group), 'person', 'people')}*" + (f"\n{dept}" if dept else ""))]
    for p in shown:
        facts = [p.job, p.department or "No department"]
        if key == "hold":
            facts.append(licensing.hold_reason(p, org))
        if p.licence_issued and p.licence_expires_at:
            facts.append(f"{p.licence_number}, {'expired' if key == 'exp' else 'valid until'} {p.licence_expires_at:%d %b %Y}")
        blocks.append(section(f"*{p.full_name or p.email}*\n" + "  ·  ".join(f for f in facts if f)))
    if not shown:
        blocks.append(context("No one is at this stage."))
    blocks.append(actions("stage_pages", button("← Previous", "aidl_stage_prev", f"{key}|{page - 1}") if page > 1 else None,
                          button("Next →", "aidl_stage_next", f"{key}|{page + 1}") if page < pages else None))
    return modal(STAGE, "Progress", blocks, close="Back", meta=_keep(meta))


def to_remind(org: Organization, viewer: AIDLUser, meta: dict) -> list[AIDLUser]:
    """The people the viewer sees who still have something to do."""
    people, _dept = _people(org, viewer, meta)
    at = stages(org, people)
    return [p for p in people if at[p.pk] not in ("valid", "wait")]


def meta_page(value: str) -> tuple[str, int]:
    key, _, page = value.partition("|")
    return key, int(page) if page.isdigit() else 1
