"""A school's own cards in the Admin Center (editions.SCHOOL): "School details" and "Students".

    details(user, org, typed)   the safeguarding lead, the school year, card days, holidays and bus runs
    save(org, do, form)         their Save buttons: (notice, saved)
    students(user, org)         where a school's students drive: Google Classroom
    line(org)                   (text, done) for its step on the first card

`typed`: what the admin wrote, kept on the card when something in it has to be corrected.
"""

from __future__ import annotations

from django.conf import settings

from api import policy_cards as pc
from api import school
from api.models import AIDLUser, Organization

from . import addon as ui

ACTIONS = {"school_lead", "school_year"}
LEAD_FIELDS = (("n", "Safeguarding lead", "Full name"), ("place", "Where to find them", "Room 12"), ("ph", "Phone", "ext. 204"),
               ("n2", "Deputy", "Full name"), ("place2", "Where to find the deputy", "School office"),
               ("ph2", "Deputy's phone", "ext. 205"))
LEAD_POINT = 8  # the policy card that names them


def _input(name: str, label: str, value: str, hint: str = "", many: bool = False) -> dict:
    return {"textInput": {"name": name, "label": label, "value": value, **({"hintText": hint} if hint else {}),
                          **({"type": "MULTIPLE_LINE"} if many else {})}}


def _days(name: str, label: str, chosen: list, among: list | range = range(7)) -> dict:
    return {"selectionInput": {"name": name, "label": label, "type": "CHECK_BOX",
                               "items": [{"text": school.WEEKDAYS[d], "value": str(d), "selected": d in chosen} for d in among]}}


def lead_inputs(value: dict) -> list[dict]:
    return [_input(f"lead_{k}", label, value.get(k, ""), hint) for k, label, hint in LEAD_FIELDS]


def read_lead(form: dict) -> dict:
    return school.clean_lead({k: (form.get(f"lead_{k}") or [""])[0] for k, *_ in LEAD_FIELDS})


def line(org: Organization) -> tuple[str, bool]:
    missing = school.details_missing(org)
    return (missing, False) if missing else (f"Safeguarding lead: {school.lead(org)['n']}", True)


def _typed(form: dict) -> dict:
    s = {k: (form.get(f"year_{k}") or [""])[0] for k in ("first", "last", "holidays", "runs")}
    return {**s, "week": form.get("year_week") or [], "days": form.get("year_days") or []}


def save(org: Organization, do: str, form: dict) -> tuple[str, bool]:
    if do == "school_lead":
        value = read_lead(form)
        school.save_lead(org, value)
        missing = school.lead_missing(value)
        return (missing, False) if missing else (f"✅ Saved. {value['n']} is the safeguarding lead.", True)
    try:
        school.save(org, **_typed(form))
    except ValueError as exc:
        return str(exc), False
    a, b = school.term(org)
    return f"✅ Saved. The school year runs from {a:%d %B %Y} to {b:%d %B %Y}.", True


def details(user: AIDLUser, org: Organization, typed: dict | None = None) -> list[dict]:
    s = school.settings(org)
    v = {"first": s["first"], "last": s["last"], "week": [str(d) for d in s["week"]], "days": [str(d) for d in s["days"]],
         "holidays": "\n".join(", ".join(h) for h in s["holidays"]), "runs": "\n".join("-".join(r) for r in s["runs"])}
    if typed and "year_first" in typed:
        v = _typed(typed)
    lead, missing = school.lead(org), school.lead_missing(school.lead(org))
    changed = pc.state(org, LEAD_POINT) == "edited"
    return [
        ui._section([
            ui._muted("Staff take any worry about a child to this person, never to AI. The name is on policy card "
                      f"{LEAD_POINT} and on every card about safeguarding."),
            ui._text(f"⚠️ {ui._esc(missing)}") if missing else None,
            ui._text(f"⚠️ <b>Policy card {LEAD_POINT} still has the old details.</b> Open it and save it, so your staff read the "
                     "new ones.") if changed else None,
            *lead_inputs(lead),
            ui._buttons(ui._button("Save the safeguarding lead", "school_lead", filled=True),
                        ui._button(f"Open policy card {LEAD_POINT}", "policy_open", n=LEAD_POINT) if changed else None),
        ], "🛟 Safeguarding lead"),
        ui._section([
            ui._muted("Staff licences last for the school year, plus 30 days of the next one to renew. Cards arrive only on "
                      "school days."),
            ui._text('<font color="%s">✅ These dates are saved.</font>' % ui.GREEN if s["confirmed"] else
                     "⚠️ Check these dates and save them."),
            _input("year_first", "First day", v["first"], "2026-09-01"),
            _input("year_last", "Last day", v["last"], "2027-06-30"),
            _days("year_week", "School days", [int(d) for d in v["week"]]),
            _days("year_days", "Card days, one or two a week", [int(d) for d in v["days"]]),
            _input("year_holidays", "Holidays, one on each line", v["holidays"], "Winter break, 2026-12-21, 2027-01-04", many=True),
            _input("year_runs", "Bus runs: no cards for drivers and escorts", v["runs"], "06:30-09:00", many=True),
            ui._muted("Bus runs and card times are in UTC."),
            ui._buttons(ui._button("Save the school year", "school_year", filled=True)),
        ], "📅 Your school year"),
    ]


def students(user: AIDLUser, org: Organization) -> list[dict]:
    return [ui._section([
        ui._text("🎓 <b>Students drive in Google Classroom</b>"),
        ui._muted("They read their cards, take the road test and get a student licence inside their own classes. Here in Gmail "
                  "AIDL looks after your staff."),
        ui._muted("Google Classroom is set up on its own: a teacher or admin signs in with their school account and chooses the "
                  "classes. Its teachers, students and plan are kept apart from this Admin Center."),
        ui._buttons(ui._button("Open AIDL for schools", url=f"{settings.FRONTEND_URL.rstrip('/')}/schools")),
    ])]
