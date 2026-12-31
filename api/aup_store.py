"""The organization's AI policy as policy cards (policy_cards.py).

The policy is one short card per point (13 for a company, 15 for a hospital, 14 in the older sets). The admin sends them one at
a time (or a whole uploaded AUP at once, aup_upload.py), today or on a
chosen day; each card has its own version, and employees press "I agree"
on each one.

Organization.aup_data (JSON) holds
    answers, fills, tools   the admin's answers, shared by all cards (a
                            question on one card can depend on another's)
    company                 {countries, industry} — for the Regulator card (regulators.py)
    cards                   {"<n>": {title, lines, version, number, send_on,
                            sent_at, approved_by, source, file_name}}
                            — every card the admin approved; send_on is ""
                            (straight away) or "YYYY-MM-DD" (10:00 in each
                            person's time zone)
                            tools: {tool: data limit} as approved (the card that lists them)
                            history: {version: lines} of its earlier versions
    set                     "final", "hospital", "ai" or "classic": the questions the cards are written
                            from (aup_builder.SETS), fixed with the first approved card
    published               (older AUPs, built in one go) — read once and
                            turned into 14 cards with the same version, so
                            people's agreements still count

Employees agree to card n as Acknowledgement item "aup_<n>" at that card's
version. The licence needs every card that has been sent so far (plus the
Highway Code and the Traffic Light Check); a card scheduled for later is
needed once its day comes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date

from django.conf import settings
from django.utils import timezone

from . import aup_builder
from .models import Acknowledgement, AIDLUser, Organization, RegisteredApp

POINTS = 14  # of the older sets; use point_count(org) for an organization
MAX_POINTS = 16


def point_item(n: int) -> str:
    return f"aup_{n}"


def is_point_item(item: str) -> bool:
    return item.startswith("aup_") and item[4:].isdigit() and 1 <= int(item[4:]) <= MAX_POINTS


def _load(org: Organization | None) -> dict:
    if org is None or not org.aup_data:
        return {}
    try:
        data = json.loads(org.aup_data)
    except ValueError:
        return {}
    if data.get("published") and not data.get("cards"):
        data = _from_published(org, data)
    return data


def _save(org: Organization, data: dict) -> None:
    org.aup_data = json.dumps(data, ensure_ascii=False)
    org.save(update_fields=["aup_data", "updated_at"])


def _from_published(org: Organization, data: dict) -> dict:
    """An AUP published in one go (the old 15-section builder or an upload):
    each point becomes a card with the AUP's version, so existing agreements
    keep counting. Only if that AUP was approved — otherwise it was never
    sent and the admin starts with cards."""
    from .card_approval import APPROVED, status

    p = data["published"]
    ver = p.get("version", "")
    approved = bool(ver) and status(org, f"aup:{ver}") == APPROVED
    data = {k: v for k, v in data.items() if k not in ("published", "draft")}
    if p.get("answers"):
        data.setdefault("answers", p["answers"])
        data.setdefault("fills", p.get("fills") or {})
    if not approved:
        return data
    if p.get("source") == "upload":
        points = p.get("points") or []
    else:
        try:
            points = aup_builder.generate(p["answers"], p.get("fills") or {}, strict=False)["points"]
        except Exception:  # noqa: BLE001
            points = []
    data["cards"] = {str(pt["no"]): {"title": pt["title"], "lines": [c["text"] for c in pt.get("clauses") or []],
                                     "version": ver, "number": int(p.get("number") or 1), "send_on": "",
                                     "sent_at": p.get("published_at", ""), "approved_by": p.get("published_by", ""),
                                     "source": p.get("source", "builder"), "file_name": p.get("file_name", "")}
                     for pt in points}
    return data


def _policy_set(org: Organization | None, data: dict) -> str:
    """Which questions this organization's policy is written from (aup_builder.SETS). Kept once its first card
    is approved; cards approved before there were sets are "classic"."""
    if data.get("set") in aup_builder.SETS:
        return data["set"]
    if data.get("cards"):
        return aup_builder.CLASSIC
    if org is not None and org.sector == "hospital":
        return aup_builder.HOSPITAL
    if org is not None and org.sector == "school":
        return aup_builder.SCHOOL
    name = settings.POLICY_QUESTION_SET
    if name in (aup_builder.AI, aup_builder.CLASSIC):
        return name
    return aup_builder.AI if org is not None and (_is_school(org, data) or on_google_or_moodle(org)) else aup_builder.FINAL


def policy_set(org: Organization | None) -> str:
    return _policy_set(org, _load(org))


def point_count(org: Organization | None) -> int:
    """How many points this organization's policy has: 13 to 16."""
    return count_in(policy_set(org))


def count_in(name: str) -> int:
    return sum(1 for s in aup_builder.bank(name)["sections"] if s["no"])


def use_policy_set(org: Organization, name: str) -> None:
    """Fix the set, e.g. for an uploaded policy whose cards were written for that set's topics. Cards on points
    that set doesn't have are dropped."""
    data = _load(org)
    if data.get("set") != name:
        data["set"] = name
        data["cards"] = {n: c for n, c in (data.get("cards") or {}).items() if int(n) <= count_in(name)}
        _save(org, data)


def _is_school(org: Organization, data: dict) -> bool:
    if org.sector == "school":
        return True
    industry = str((data.get("company") or {}).get("industry") or "").lower()
    return "education" in industry or "school" in industry


def on_google_or_moodle(org: Organization) -> bool:
    """Google Classroom, Google Workspace and Moodle organizations keep the 14 AI policy topics their screens are
    made for, and their licences are never put on hold: those screens don't explain a hold yet. Asked once per
    organization object."""
    if org.slack_team_id or org.teams_team_id or org.ms_tenant_id:
        return False
    if not hasattr(org, "_google_or_moodle"):
        from integrations.google_classroom.models import GoogleWorkspace, SchoolSetup
        from integrations.google_workspace.models import WorkspaceDomain, WorkspaceMember
        from integrations.lti_core.models import LtiPlatform

        org._google_or_moodle = any(m.objects.filter(organization_id=str(org.pk)).exists() for m in (
            GoogleWorkspace, SchoolSetup, WorkspaceDomain, WorkspaceMember, LtiPlatform))
    return org._google_or_moodle


# ---------- the admin's answers ----------

def prohibited_tools(org: Organization | None) -> set[str]:
    """Names (lower case) of the apps the admin marked Prohibited."""
    if org is None:
        return set()
    return {name.strip().lower() for name in RegisteredApp.objects.filter(
        organization_id=str(org.pk), is_active=True, status=RegisteredApp.Status.REJECTED).values_list("name", flat=True)}


def allowed_tools(org: Organization | None, tools: list[str]) -> list[str]:
    hidden = prohibited_tools(org)
    return [t for t in tools if t.strip().lower() not in hidden]


def _starting_tools(org: Organization) -> list[str]:
    try:
        from .aup import generate_aup

        return [a["name"] for a in generate_aup(org)["allowed_ai"]]
    except Exception:  # noqa: BLE001 — the app list is only a pre-fill
        return []


def answers(org: Organization, *, with_tools: bool = True) -> dict:
    """{answers, fills, tools}: what the admin has chosen so far, the
    recommended answers for everything else. The first-time tools list comes
    from the AI apps list (slow) — with_tools=False skips it."""
    data = _load(org)
    name = _policy_set(org, data)
    a = aup_builder.recommended_answers(name)
    if name == aup_builder.AI and _is_school(org, data):
        a["n1.1"] = "n1.1.c"
    a.update(data.get("answers") or {})
    a.pop(aup_builder.SET_KEY, None)
    if name != aup_builder.CLASSIC:
        a[aup_builder.SET_KEY] = name
    a["0.1"] = a["0.2"] = org.name
    tools = data.get("tools")
    if tools is None:
        tools = _starting_tools(org) if with_tools else []
    return with_limits({"answers": a, "fills": dict(data.get("fills") or {}), "tools": allowed_tools(org, list(tools))})


def with_limits(a: dict) -> dict:
    """{answers, fills, tools} with the tools question answered from the tools list: each tool keeps the data
    limit it has, and a new one starts on public data only. Nothing changes in the older sets."""
    tid = aup_builder.tools_id(aup_builder.set_of(a["answers"]))
    if not tid:
        return a
    limits = a["answers"].get(tid) or {}
    kept = {**a["answers"], tid: {t: limits.get(t, "pub") for t in a["tools"]}}
    if kept.get(aup_builder.AGES):  # a school: a tool that left the list isn't open to students either
        kept[aup_builder.AGES] = {t: age for t, age in kept[aup_builder.AGES].items() if t in a["tools"]}
    return {**a, "answers": kept}


def save_answers(org: Organization, answers: dict, fills: dict, tools: list[str]) -> None:
    data = _load(org)
    data["answers"], data["fills"], data["tools"] = answers, fills, allowed_tools(org, tools)
    _save(org, data)


def prefill(org: Organization, qid: str, value) -> None:
    """Save one answer the admin hasn't given yet; one that's there already stays."""
    data = _load(org)
    if qid not in (data.get("answers") or {}):
        data["answers"] = {**(data.get("answers") or {}), qid: value}
        _save(org, data)


def company(org: Organization | None) -> dict:
    return dict(_load(org).get("company") or {})


def save_company(org: Organization, countries: list[str], industry: str) -> None:
    data = _load(org)
    data["company"] = {"countries": countries, "industry": industry}
    _save(org, data)


# ---------- cards ----------

def cards(org: Organization | None) -> dict[int, dict]:
    """Every approved card, by point number."""
    return {int(n): c for n, c in (_load(org).get("cards") or {}).items()}


def card(org: Organization | None, n: int) -> dict | None:
    return cards(org).get(n)


def fingerprint(n: int, title: str, lines: list[str]) -> str:
    digest = hashlib.sha256(json.dumps([n, title, lines], ensure_ascii=False).encode()).hexdigest()
    return f"P{n}-" + digest[:6].upper()


def save_card(org: Organization, n: int, title: str, lines: list[str], *, by: AIDLUser | None = None,
              send_on: str = "", source: str = "questions", file_name: str = "", tools: dict | None = None,
              qids: list[str] | None = None) -> dict:
    """Approve card n (new, or a new version of it). `tools`: the approved tools and their limits, on the card
    that lists them. `qids`: the question behind each line, where some people read only a few lines (schools)."""
    data = _load(org)
    data["set"] = _policy_set(org, data)
    all_cards = data.setdefault("cards", {})
    old = all_cards.get(str(n)) or {}
    ver = fingerprint(n, title, lines)
    history = dict(old.get("history") or {})
    if old and old.get("version") != ver:
        history[old["version"]] = old["lines"]
    all_cards[str(n)] = {
        "title": title, "lines": lines, "version": ver,
        "number": int(old.get("number") or 0) + (old.get("version") != ver),
        "send_on": send_on, "sent_at": "" if send_on else timezone.now().isoformat(),
        "approved_at": timezone.now().isoformat(), "approved_by": str(by.pk) if by else "", "source": source, "file_name": file_name,
        "scheduled": {},  # member id → [channel, scheduled message id]
        "delivered": {},  # member id → version: who was given this version (sent now or scheduled)
        "history": history,
    }
    if tools is not None:
        all_cards[str(n)]["tools"] = tools
    if qids is not None:
        all_cards[str(n)]["qids"] = qids
    _save(org, data)
    from .card_image import warm

    warm(org, [f"aup-{n}"])
    return all_cards[str(n)]


def set_scheduled(org: Organization, n: int, scheduled: dict) -> None:
    data = _load(org)
    c = (data.get("cards") or {}).get(str(n))
    if c is not None:
        c["scheduled"] = scheduled
        _save(org, data)


def claim_delivery(org: Organization, n: int, member: AIDLUser) -> bool:
    """True if this person has not been given card n (at its current version) yet, and records that
    they now are. The Welcome card's "Let's go" and an approval's own delivery can run at the same
    moment, so the check and the record are one step against the stored value: only one of them wins."""
    who = str(member.pk)
    for _ in range(5):
        org.refresh_from_db(fields=["aup_data"])
        before = org.aup_data
        data = _load(org)
        c = (data.get("cards") or {}).get(str(n))
        if c is None or who in (c.get("delivered") or {}):
            return False
        c.setdefault("delivered", {})[who] = c.get("version", "")
        after = json.dumps(data, ensure_ascii=False)
        if Organization.objects.filter(pk=org.pk, aup_data=before).update(aup_data=after):
            org.aup_data = after
            return True
    return False


def release_delivery(org: Organization, n: int, member: AIDLUser) -> None:
    """Slack didn't take the card: forget the claim so a later delivery tries again."""
    who = str(member.pk)
    org.refresh_from_db(fields=["aup_data"])
    data = _load(org)
    c = (data.get("cards") or {}).get(str(n))
    if c is not None and who in (c.get("delivered") or {}):
        del c["delivered"][who]
        _save(org, data)


def is_due(c: dict, today: date | None = None) -> bool:
    """Sent (or its day has come)."""
    send_on = c.get("send_on") or ""
    return not send_on or send_on <= (today or timezone.localdate()).isoformat()


def due_cards(org: Organization | None) -> dict[int, dict]:
    return {n: c for n, c in cards(org).items() if is_due(c)}


def required_points(org: Organization | None) -> dict[int, str]:
    """{point: version} an employee must agree to (cards sent so far)."""
    return {n: c["version"] for n, c in due_cards(org).items()}


def card_version(org: Organization | None, n: int) -> str:
    c = card(org, n)
    return c["version"] if c else ""


def point(org: Organization | None, n: int) -> dict | None:
    """Card n in the aup_builder point shape ({no, title, intro, clauses})."""
    c = card(org, n)
    if c is None:
        return None
    from .policy_cards import visible_lines

    return {"no": n, "title": c["title"], "intro": "", "clauses": [{"qid": "", "text": t}
                                                                   for t in visible_lines(org, c["lines"])]}


def current(org: Organization | None) -> dict | None:
    """The policy as it stands: the cards sent so far, in point order."""
    due = due_cards(org)
    if not due:
        return None
    name = org.name if org is not None else ""
    return {"organization": {"name": name, "short_name": name, "industry": "", "size": "", "countries": "",
                             "languages": []},
            "points": [point(org, n) for n in sorted(due)], "version": version(org)}


def is_complete(org: Organization | None) -> bool:
    """At least one card approved (sent or scheduled)."""
    return bool(cards(org))


def version(org: Organization | None) -> str:
    """One string for the policy as sent so far (changes with any card)."""
    req = required_points(org)
    if not req:
        return ""
    return "AUP-" + hashlib.sha256("|".join(f"{n}:{v}" for n, v in sorted(req.items())).encode()).hexdigest()[:6].upper()


def clear(org: Organization) -> None:
    org.aup_data = ""
    org.save(update_fields=["aup_data", "updated_at"])


# ---------- employees ----------

def points_for(member: AIDLUser, org: Organization | None) -> dict[int, str]:
    """required_points() for this person: in a school, support staff and substitute teachers agree to fewer cards."""
    from . import editions

    req, mine = required_points(org), editions.points_of(org, member.job)
    return req if mine is None else {n: v for n, v in req.items() if n in mine}


def points_accepted(member: AIDLUser, org: Organization | None) -> set[int]:
    """Cards the employee agreed to, at their current version."""
    req = points_for(member, org)
    if not req:
        return set()
    rows = Acknowledgement.objects.filter(user_id=str(member.pk), item__startswith="aup_",
                                          version__in=list(set(req.values()))).values_list("item", "version")
    return {int(item[4:]) for item, ver in rows if is_point_item(item) and req.get(int(item[4:])) == ver}


def pending_points(member: AIDLUser, org: Organization | None) -> list[int]:
    done = points_accepted(member, org)
    return [n for n in sorted(points_for(member, org)) if n not in done]


def next_point(member: AIDLUser, org: Organization | None) -> int | None:
    pending = pending_points(member, org)
    return pending[0] if pending else None


def all_points_accepted(member: AIDLUser, org: Organization | None) -> bool:
    """Agreed to every card sent so far (none sent = nothing to agree to)."""
    return not pending_points(member, org)
