"""The programme's own steps on AIDL's Teams pages: Traffic Light Check, Highway Code, AI policy, a person's job and
shift, Start and Progress, and what a learner needs at any time (approved tools, report a problem).

Who is asking, and for which organization, always comes from the session (teams_portal._page and friends). A department
lead reaches only `person`, `progress`, `record` and `report_close`, and only for their own department."""

from __future__ import annotations

import json
from datetime import timedelta

from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import (admin_setup, aup_builder, aup_store, aup_upload, card_ack, card_approval, card_image, editions, licence_image,
               licensing, problem_reports, programme, regulators, teams_channel, teams_icons, teams_screens, traffic_lights)
from . import policy_cards as pc
from .models import AIDLUser, Organization, ProblemReport
from .slack_modals import in_background
from .teams_portal import (_admin_page, _admins_not_learners, _can, _day, _denied, _flash, _message, _page, _policy_context,
                           _read_policy, _render, _staff_page, _when_note)


def _is_trial(org: Organization) -> bool:
    return (org.plan or "trial") == "trial"


# ---------- edition ----------

@require_POST
@_admin_page
def edition(request, user, org):
    """Company or hospital, until the first card is approved. (Schools use Google Classroom.)"""
    back = reverse("teams-app-admin")
    if not _can(user)["can_policy"]:
        return _denied(request, user, org)
    sector = request.POST.get("sector", "")
    if sector not in (editions.COMPANY, editions.HOSPITAL):
        return _flash(request, "Choose an edition from the list.", back)
    try:
        editions.set_sector(org, sector)
    except ValueError as exc:
        return _flash(request, str(exc), back)
    return _flash(request, "Saved. The cards now match your organization.", back)


# ---------- 1: the Traffic Light Check ----------

_LIGHT_TEXT = {"r": ("Red: stop", "Never goes into AI", "Merger plans"),
               "a": ("Amber: caution", "Approved tools only, names removed", "Supplier prices"),
               "g": ("Green: go", "Fine in any approved AI tool", "Published brochures")}
_HOSPITAL_EXAMPLE = {"r": "Theatre recordings", "a": "Supplier prices", "g": "Published leaflets"}


@_admin_page
def traffic(request, user, org):
    can = _can(user)
    if not can["can_approve_cards"]:
        return _denied(request, user, org)
    own_types, page = traffic_lights.allowed(org), reverse("teams-app-traffic")
    typed, error = None, ""
    if request.method == "POST":
        try:
            if own_types and "lights" in request.POST:
                typed = {k: request.POST.getlist(k)[:40] for k in traffic_lights.LIGHTS}
                traffic_lights.save_draft(org, typed)
            if request.POST.get("action") != "approve":
                return _flash(request, "Saved. Your team sees it once you approve the card.", page)
            old = traffic_lights.version(org)
            if own_types:
                traffic_lights.approve(org, user)
            else:
                card_approval.approve_onboarding(org, "traffic_light", user)
            in_background(card_approval.after_change, org, user, "approved the Traffic Light Check.")
            if admin_setup.started(org) and traffic_lights.version(org) != old:
                in_background(teams_channel.announce_traffic_light, org)
                return _flash(request, "Approved. Everyone will be asked to read the new version.", page)
            return _flash(request, "Card approved.", page)
        except ValueError as exc:
            error = str(exc)
    approved = card_approval.is_approved(org, "traffic_light")
    hospital = editions.is_hospital(org)
    draft = typed or traffic_lights.draft(org)
    edited = own_types and traffic_lights.is_edited(org)
    return _render(request, user, org, "traffic.html", tab="traffic", can=can, approved=approved, own_types=own_types,
                   edited=edited, error=error, started=admin_setup.started(org),
                   image=card_image.image_url("traffic_light", org), highway_done=card_approval.is_approved(org, "highway_code"),
                   lights=[{"key": k, "title": t, "sub": sub, "example": _HOSPITAL_EXAMPLE[k] if hospital else example,
                            "standard": traffic_lights.STANDARD["hospital" if hospital else "company"][k],
                            "items": [x for x in draft[k] if x.strip()]} for k, (t, sub, example) in _LIGHT_TEXT.items()])


# ---------- 2: the Highway Code ----------

@_admin_page
def highway(request, user, org):
    can = _can(user)
    if not can["can_approve_cards"]:
        return _denied(request, user, org)
    if request.method == "POST":
        card_approval.approve_onboarding(org, "highway_code", user)
        in_background(card_approval.after_change, org, user, "approved the Highway Code.")
        return _flash(request, "Card approved.", reverse("teams-app-highway"))
    return _render(request, user, org, "highway.html", tab="highway", can=can,
                   approved=card_approval.is_approved(org, "highway_code"), image=card_image.image_url("highway_code", org))


# ---------- 3: the AI policy ----------

def perks(org: Organization) -> list[str]:
    """What a paid plan adds, in this organization's own numbers."""
    from .plans import total_cards
    from .trial import org_licence_days

    s = pc.trial_summary(org)
    return [f"All {s['free'] + s['paid']} policy cards, not just {s['free']}",
            "Your own data types on the Traffic Light Check",
            "Upload your own AI policy and let AIDL turn it into cards",
            f"Your {editions.noun(org)} logo on every card and licence",
            f"Up to {total_cards('enterprise')} awareness cards a year, on a schedule you choose",
            f"Licences valid for {org_licence_days()} days at a time, renewed by reading the policy again"]


def _rows(line: str) -> list[dict]:
    """The words one answer puts on the card, each with its road sign."""
    return [{"sign": teams_icons.sign(pc.sign_of(t)), "text": t} for part in line.split("\n") for t in pc.rows_of(part) if t]


_TAGS = {"rec": "Recommended", "own": "Your choice", "add": "Works as it is", "need": "Needed"}


def _editor(org: Organization, rule: dict, a: dict) -> dict:
    """What the open question needs: its options, the words for "Other", the name and email, or the tools."""
    q, value = rule["q"], a["answers"].get(rule["id"])
    out = {"own_id": f"{rule['id']}.x", "own": a["fills"].get(f"{rule['id']}.x", ""), "none_id": f"{rule['id']}.none"}
    if q["type"] == "text":
        out["name"], out["email"] = aup_builder.who_parts(value)
    elif q["type"] == "tools":
        chosen = value or {}
        names = list(dict.fromkeys([*chosen, *aup_builder.bank(aup_store.policy_set(org))["tools"]]))
        out["limits"] = aup_builder.bank(aup_store.policy_set(org))["limits"] if aup_builder.limits_apply(a["answers"]) else []
        out["tools"] = [{"name": t, "on": t in chosen, "limit": chosen.get(t, "pub")} for t in aup_store.allowed_tools(org, names)]
    else:
        picked = value if isinstance(value, list) else [value]
        out["options"] = [{**o, "on": o["id"] in picked} for o in q["options"]]
    return out


def _change_answer(org: Organization, a: dict, q: dict, post) -> str:
    """Put one posted answer into `a`. Returns what is wrong with it, "" when it is finished."""
    qid, answers, fills = q["id"], a["answers"], a["fills"]
    if q["type"] == "text":
        answers[qid] = aup_builder.who_value(post.get("name", "")[:120], post.get("email", "")[:200])
    elif q["type"] == "tools":
        limits = dict(aup_builder.bank(aup_store.policy_set(org))["limits"])
        chosen = [t.strip()[:150] for t in post.getlist("tool") if t.strip()]
        for t in post.get("more", "").replace("\n", ",").replace(";", ",").split(","):
            if t.strip() and t.strip().casefold() not in {c.casefold() for c in chosen}:
                chosen.append(t.strip()[:150])
        old = answers.get(qid) or {}
        a["tools"] = aup_store.allowed_tools(org, chosen)
        answers[qid] = {t: post.get(f"limit|{t}") if post.get(f"limit|{t}") in limits else old.get(t, "pub") for t in a["tools"]}
        return ""
    else:
        known = [o["id"] for o in q["options"]]
        picked = [i for i in post.getlist("choice") if i in known]
        if q["type"] == "multi":
            none = f"{qid}.none"
            answers[qid] = [none] if none in picked else picked
        else:
            answers[qid] = picked[0] if picked else ""
        fills[f"{qid}.x"] = post.get("own", "").strip()[:300]
    return aup_builder.validate(answers, fills).get(qid, "")


def _pick_point(org: Organization, states: dict[int, str]) -> int:
    """Where the policy opens: the first card that still needs the admin, else the first one."""
    for want in ("new", "edited"):
        for n, st in states.items():
            if st == want:
                return n
    return next(iter(states))


def _send_on(post) -> tuple[str, str]:
    """(day or "" for now, what is wrong)."""
    if post.get("when") != "day":
        return "", ""
    day = post.get("day", "")
    wrong = pc.check_day(day)
    return ("" if day == timezone.localdate().isoformat() else day), wrong


@_admin_page
def policy(request, user, org, n: int | None = None):
    can = _can(user)
    if not can["can_policy"]:
        return _denied(request, user, org)
    home = reverse("teams-app-policy")
    if n is None and (request.method == "POST" or request.GET.get("company")):
        return _company(request, user, org, can)
    if n is not None and n not in pc.topics(org):
        return redirect(home)
    states = teams_screens.policy_state(org)
    n = n or _pick_point(org, states["states"])
    here, locked = reverse("teams-app-policy-card", args=[n]), pc.is_locked(org, n)
    a, new_questions = aup_store.answers(org), aup_builder.is_points(aup_store.policy_set(org))
    editing, errors, when, day = request.GET.get("edit", ""), {}, "today", ""
    if request.method == "POST":
        if locked:  # a paid point on the Trial can't be approved, whatever is posted
            return redirect(here)
        action, when, day = request.POST.get("action", ""), request.POST.get("when", "today"), request.POST.get("day", "")
        if not new_questions:
            post = request.POST.copy()
            post["n"] = str(n)
            a, when, day = _read_policy(org, post)
            aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
        elif action in ("save", "reset"):
            q = next((r["q"] for r in pc.rules(org, n, a) if r["id"] == request.POST.get("qid")), None)
            if q is None:
                return redirect(here)
            if action == "reset":
                best = aup_builder.recommended_answers(aup_store.policy_set(org))
                a["answers"][q["id"]] = best.get(q["id"], "")
                wrong = ""
            else:
                wrong = _change_answer(org, a, q, request.POST)
            if not wrong:
                aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
                return redirect(f"{here}#r-{q['id']}")
            errors, editing = {q["id"]: wrong}, q["id"]
        if action == "approve":
            errors = pc.problems(n, a, org)
            send_on, wrong = _send_on(request.POST)
            if wrong:
                errors["day"] = wrong
            if not errors:
                pc.approve(org, user, n, a, send_on)
                following = next((m for m, st in states["states"].items() if st == "new" and m != n), None)
                return _flash(request, f"“{pc.short(org, n)}” approved." + _when_note(org, send_on),
                              reverse("teams-app-policy-card", args=[following]) if following else home)
    card, order = aup_store.card(org, n), pc.ordered(org)
    uploaded = card is not None and card.get("source", "questions") != "questions" and not request.GET.get("questions")
    ctx = {"n": n, "title": pc.short(org, n), "icon": pc.icon(org, n), "locked": locked, "card": card, "uploaded": uploaded,
           "state": states["states"].get(n, "new"), "approved": states["approved"], "total": states["total"],
           "points": [{"n": m, "title": pc.short(org, m), "state": states["states"].get(m, "new"), "locked": pc.is_locked(org, m)}
                      for m in order],
           "count": len(order), "ready": states["ready"], "trial": pc.trial_summary(org) if _is_trial(org) else None,
           "scope": pc.scope(org), "started": admin_setup.started(org), "errors": errors, "when": when,
           "day": day or (timezone.localdate() + timedelta(days=1)).isoformat(), "perks": perks(org),
           "scheduled": _day(card["send_on"]) if card and not aup_store.is_due(card) else "",
           "upload_allowed": aup_upload.can_upload(org), "has_company": bool(aup_store.company(org)),
           "warnings": pc.warnings(n, a)}
    if locked or uploaded:
        ctx["lines"] = [r for line in (card["lines"] if uploaded else pc.lines(n, a)) for r in _rows(line)]
    elif new_questions:
        ctx["rules"] = [{**r, "tag_text": _TAGS[r["tag"]], "rows": _rows(r["line"]), "open": r["id"] == editing,
                         "error": errors.get(r["id"], "") or (errors.get("tools", "") if r["type"] == "tools" else ""),
                         "form": _editor(org, r, a) if r["id"] == editing else None} for r in pc.rules(org, n, a)]
        ctx["rules_open"] = any(r["open"] for r in ctx["rules"])
    else:
        ctx.update(_policy_context(org, n, a), classic=True)
    at = order.index(n)
    ctx["following"] = next((m for m in order[at + 1:] + order[:at] if states["states"].get(m) == "new"), None)
    return _render(request, user, org, "policy.html", tab="policy", can=can, **ctx)


def _company(request, user, org, can):
    """Where they operate and their industry: only for the list of regulators."""
    if request.method != "POST":
        return _render(request, user, org, "company.html", tab="policy", can=can, co=aup_store.company(org),
                       countries=regulators.COUNTRIES, industries=regulators.INDUSTRIES)
    countries = [c for c in request.POST.getlist("countries") if c in regulators.COUNTRIES]
    industry = request.POST.get("industry", "")
    if not countries or industry not in regulators.INDUSTRIES:
        return _flash(request, "Choose at least one country and your industry.", reverse("teams-app-policy") + "?company=1")
    aup_store.save_company(org, countries, industry)
    return _flash(request, "Saved. Your regulators are ready to view.", reverse("teams-app-regulators"))


@require_POST
@_admin_page
def approve_all(request, user, org):
    """"Approve all recommended cards": the ones not approved yet, as they are written now."""
    if not _can(user)["can_policy"]:
        return _denied(request, user, org)
    done = pc.approve_recommended(org, user)
    if not done:
        return _flash(request, "There was nothing left to approve.", reverse("teams-app-policy"))
    return _flash(request, f"Approved {teams_screens.count(len(done), 'card')}." + _when_note(org, ""), reverse("teams-app-policy"))


# ---------- 4: people ----------

@require_POST
@_staff_page
def person(request, user, org):
    """Someone's job, department, shift and whether they lead their department."""
    lead = user.role != AIDLUser.Role.ADMIN
    if not lead and not _can(user)["can_team"]:
        return _denied(request, user, org)
    back = reverse("teams-app-team")
    member = next((m for m in programme.team(org, user) if str(m.pk) == request.POST.get("user_id")), None)
    if member is None:
        return _flash(request, "You can't change this person.", back)
    values = {k: request.POST[k] for k in ("job", "department", "shift") if k in request.POST}
    if "access" in request.POST:
        values["leads"] = request.POST["access"] == "lead"
    try:
        programme.set_person(org, user, member, **values)
    except ValueError as exc:
        return _flash(request, str(exc), f"{back}?edit={member.pk}")
    return _flash(request, f"Saved: {member.full_name or member.email}.", back)


@require_POST
@_admin_page
def departments(request, user, org):
    if not _can(user)["can_team"]:
        return _denied(request, user, org)
    back = reverse("teams-app-team")
    try:
        programme.set_departments(org, request.POST.get("names", "").splitlines())
    except ValueError as exc:
        return _flash(request, str(exc), back)
    return _flash(request, "Departments saved.", back)


@require_POST
@_admin_page
def times(request, user, org):
    """When each shift's awareness cards arrive."""
    if not _can(user)["can_approve_cards"]:
        return _denied(request, user, org)
    back = reverse("teams-app-cards")
    try:
        for key, _label, now in programme.shifts(org):
            if request.POST.get(key, now) != now:
                programme.set_shift_time(org, key, request.POST[key])
    except ValueError as exc:
        return _flash(request, str(exc), back)
    return _flash(request, "Card times saved.", back)


# ---------- 5: start ----------

@_admin_page
def start(request, user, org):
    can = _can(user)
    if not can["can_send"]:
        return _denied(request, user, org)
    return _render(request, user, org, "start.html", tab="start", can=can, list=teams_screens.checklist(org, can))


# ---------- progress ----------

def _quick_check_rates(org: Organization, people: list[dict]) -> list[dict]:
    """Of the people who answered, how many were right the first time."""
    tally: dict[str, list[int]] = {}
    for r in people:
        try:
            saved = json.loads(r["member"].quick_checks or "{}")
        except ValueError:
            continue
        for item, result in saved.items() if isinstance(saved, dict) else ():
            if isinstance(result, dict) and "first" in result:
                t = tally.setdefault(item, [0, 0])
                t[0] += bool(result["first"])
                t[1] += 1
    out = []
    for item, (first, answered) in tally.items():
        title = "Traffic Light Check" if item == "traffic_light" else pc.short(org, int(item[4:])) if item[4:].isdigit() else ""
        if title:
            out.append({"title": title, "first": first, "of": answered, "pct": round(100 * first / answered)})
    return sorted(out, key=lambda x: (x["pct"], x["title"]))


def _groups(rows: list[dict], names: list[str], group_of) -> list[dict]:
    """Valid licences in each group with people in it: [{name, licensed, people, pct}]."""
    out = []
    for name in names:
        mine = [r for r in rows if group_of(r["member"]) == name]
        if mine:
            valid = sum(r["stage"] == "valid" for r in mine)
            out.append({"name": name, "people": len(mine), "licensed": valid, "pct": round(100 * valid / len(mine))})
    return out


def _reports(org: Organization, department: str) -> dict:
    rows = problem_reports.open_reports(org, department)
    names = {str(m.pk): m for m in AIDLUser.objects.filter(pk__in=[r.user_id for r in rows], organization_id=str(org.pk))}
    everything = ProblemReport.objects.filter(organization_id=str(org.pk))
    if department:
        everything = everything.filter(user_id__in=[str(pk) for pk in AIDLUser.objects.filter(
            organization_id=str(org.pk), department=department).values_list("pk", flat=True)])
    return {"open": [{"id": str(r.pk), "text": problem_reports.kind_text(org, r.kind), "at": r.created_at,
                      "who": (names[r.user_id].full_name or names[r.user_id].email) if r.user_id in names else "Someone who left",
                      "department": names[r.user_id].department if r.user_id in names else ""} for r in rows],
            "total": everything.count()}


@_staff_page
def progress(request, user, org):
    lead = programme.leads(user)
    can = {} if lead else _can(user)
    everyone = teams_screens.people(org, user)
    names = programme.departments(org)
    dep = lead or (request.GET.get("dep", "") if request.GET.get("dep") in names else "")
    rows = [r for r in everyone if not dep or r["member"].department == dep]
    counts = teams_screens.stage_counts(rows)
    labels = dict(teams_screens.STAGES)
    stage = request.GET.get("stage", "") if request.GET.get("stage") in labels else ""
    page = teams_screens.page_of([r for r in rows if not stage or r["stage"] == stage], request.GET.get("page", "1"))
    awareness = card_ack.member_stats(org)
    from .learner_progress import team_counts

    extra = team_counts(org, [r["member"] for r in page["rows"]])
    for r in page["rows"]:
        r["ai"] = extra[r["id"]]
        r["awareness"] = awareness.get(r["id"])
        if r["stage"] in ("valid", "hold", "expired") and r["member"].licence_number:
            r["check"] = licence_image.share_url(r["member"].licence_number)
    valid = sum(r["stage"] == "valid" for r in rows)
    groups = []
    if editions.is_hospital(org):
        clinical = dict(editions.jobs(org))
        label = editions.hospital()["staff"]["groups"]
        groups = _groups(rows, label, lambda m: label[0 if clinical[m.job] else 1] if m.job in clinical else "")
    return _render(request, user, org, "progress.html", tab="progress", can=can, lead=lead, dep=dep, departments=names,
                   valid=valid, total=len(rows), pct=round(100 * valid / len(rows)) if rows else 0, counts=counts, stage=stage,
                   stage_label=labels.get(stage, "Everyone"), list=page, started=admin_setup.started(org),
                   behind=sum(r["stage"] != "valid" for r in everyone), groups=groups,
                   by_department=[] if dep else _groups(rows, names, lambda m: m.department),
                   reports=_reports(org, lead), checks=_quick_check_rates(org, rows),
                   acks=None if lead else card_ack.admin_stats(org))


@_staff_page
def record(request, user, org):
    """Everyone the viewer may see, every card: the version, the day they agreed and their quick check."""
    from .audit_record import csv_text

    response = HttpResponse(csv_text(org, viewer=user), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="aidl-record.csv"'
    return response


@require_POST
@_staff_page
def report_close(request, user, org):
    ok = problem_reports.close(org, user, request.POST.get("report_id", ""))
    return _flash(request, "Dealt with." if ok else "That report isn't open any more.", reverse("teams-app-progress"))


# ---------- a learner: always within reach ----------

def _not_in_programme(request, user, org):
    """None for someone taking part; else the page to show."""
    if user.role == AIDLUser.Role.ADMIN:
        return _admins_not_learners(request, user, org)
    if user.slack_left_at:
        return _message(request, "You're no longer in the programme", "Your AIDL admin can add you back.", user=user, org=org)
    return None


@_page
def tools(request, user, org):
    no = _not_in_programme(request, user, org)
    if no is not None:
        return no
    listed = pc.approved_tools(org)
    return _render(request, user, org, "tools.html", tools=[{"name": t, "limit": x or "Approved"} for t, x in (listed or {}).items()],
                   listed=listed is not None)


@_page
def report(request, user, org):
    no = _not_in_programme(request, user, org)
    if no is not None:
        return no
    done = ""
    if request.method == "POST":
        try:
            problem_reports.report(org, user, request.POST.get("kind", ""))
        except ValueError as exc:
            return _flash(request, str(exc), reverse("teams-app-report"))
        done = problem_reports.kind_text(org, request.POST["kind"])
    return _render(request, user, org, "report.html", done=done, after=problem_reports.after(org),
                   no_details=problem_reports.no_details(org),
                   steps=[{"icon": teams_icons.icon(i), "title": t, "text": x} for i, t, x in problem_reports.steps(org)],
                   kinds=[{"key": k, "icon": teams_icons.icon(i), "text": t} for k, i, t in problem_reports.KINDS(org)])
