"""A school's year (editions.SCHOOL): when it runs, which days cards arrive, how long staff licences last.

Organization.programme["school"] holds what the admin set on "School details":
    first, last    the school year, "YYYY-MM-DD"; it repeats every year until they change it
    week           school days, Mon=0
    days           card days, one or two of the school days
    holidays       [[name, first day, last day], …]: no cards then
    runs           [["06:30", "09:00"], …]: bus runs, when drivers and escorts get no cards
    confirmed      the admin pressed Save: needed before the programme can start

Staff licences end with the school year, plus 30 days of the next one to renew. Days and times are in UTC, like the card
times (programme.py).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.utils import timezone

from . import aup_builder, aup_store, editions, programme
from .models import Organization

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
RENEW_DAYS = 30        # of the new school year, to renew
_LATE_START = 42       # a licence earned this many days before the end is valid for the next year too
RENEW_POINTS = (5, 8, 11)  # student data, safeguarding, reporting: what a renewal reads again
MAX_HOLIDAYS = 20
BUS_JOBS = ("Bus driver", "Bus escort")


def _shift(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def _today() -> date:
    return timezone.now().astimezone(dt_timezone.utc).date()


def settings(org: Organization) -> dict:
    """What the admin saved, on top of 1 September to 30 June, Monday to Friday, cards on Monday and Thursday."""
    today = _today()
    year = today.year - (today.month < 8)
    return {"first": f"{year}-09-01", "last": f"{year + 1}-06-30", "week": [0, 1, 2, 3, 4], "days": [0, 3], "holidays": [],
            "runs": [["06:30", "09:00"], ["14:00", "17:00"]], "confirmed": False, **(programme.get(org).get("school") or {})}


def _date(value, what: str) -> date:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        raise ValueError(f"Enter {what} as year-month-day, for example 2026-09-01.") from None


def save(org: Organization, *, first: str, last: str, week: list, days: list, holidays: str, runs: str) -> None:
    """The form on "School details". `holidays`: one on each line, "Winter break, 2026-12-21, 2027-01-04"; `runs`:
    "06:30-09:00" on each line. Raises ValueError with a sentence to show."""
    a, b = _date(first, "the first day"), _date(last, "the last day")
    if not 100 <= (b - a).days <= 365:
        raise ValueError("The last day should come after the first day, within one school year.")
    week = sorted({int(d) for d in week if str(d) in "0123456" and str(d)})
    days = sorted({int(d) for d in days if str(d) in "0123456" and str(d)})
    if not week:
        raise ValueError("Choose the school days.")
    if not 1 <= len(days) <= 2 or not set(days) <= set(week):
        raise ValueError("Choose one or two card days. They must be school days.")
    breaks = []
    for line in filter(None, (x.strip() for x in holidays.splitlines())):
        parts = [p.strip() for p in line.rsplit(",", 2)]
        if len(parts) != 3 or not parts[0]:
            raise ValueError(f"Write each holiday as name, first day, last day. Check “{line[:60]}”.")
        start, end = _date(parts[1], "each holiday's first day"), _date(parts[2], "each holiday's last day")
        if end < start:
            raise ValueError(f"“{parts[0][:60]}” ends before it starts.")
        breaks.append([parts[0][:60], start.isoformat(), end.isoformat()])
    if len(breaks) > MAX_HOLIDAYS:
        raise ValueError(f"You can add up to {MAX_HOLIDAYS} holidays.")
    drives = []
    for line in filter(None, (x.strip() for x in runs.splitlines())):
        try:
            start, end = (datetime.strptime(t.strip(), "%H:%M").strftime("%H:%M") for t in line.split("-"))
        except ValueError:
            raise ValueError("Write each bus run as start-end, for example 06:30-09:00.") from None
        if end <= start:
            raise ValueError(f"The bus run {line} ends before it starts.")
        drives.append([start, end])
    programme.save(org, school={"first": a.isoformat(), "last": b.isoformat(), "week": week, "days": days,
                                "holidays": sorted(breaks, key=lambda h: h[1]), "runs": drives, "confirmed": True})


# ---------- the calendar ----------

def term(org: Organization, day: date | None = None) -> tuple[date, date]:
    """The school year this day is in; in the long break, the next one."""
    day, s = day or _today(), settings(org)
    a, b = date.fromisoformat(s["first"]), date.fromisoformat(s["last"])
    for years in range(day.year - b.year - 1, day.year - b.year + 3):
        if _shift(b, years) >= day:
            return _shift(a, years), _shift(b, years)
    return a, b


def is_school_day(org: Organization, when: datetime | date | None = None) -> bool:
    when = when or timezone.now()
    day = when.astimezone(dt_timezone.utc).date() if isinstance(when, datetime) else when
    s = settings(org)
    return (day.weekday() in s["week"] and term(org, day)[0] <= day
            and not any(start <= day.isoformat() <= end for _name, start, end in s["holidays"]))


def card_days(org: Organization, job: str = "") -> tuple[int, ...]:
    """The weekdays someone's cards arrive on: one for a support job, none for a substitute teacher."""
    days = tuple(settings(org)["days"])
    if editions.is_cover(org, job):
        return ()
    return days[:1] if editions.is_slim(org, job) else days


def on_the_road(org: Organization, job: str, when: datetime) -> bool:
    """A bus driver or escort during a bus run: their card waits."""
    now = when.astimezone(dt_timezone.utc).strftime("%H:%M")
    return job in BUS_JOBS and any(start <= now < end for start, end in settings(org)["runs"])


# ---------- licences ----------

def licence_until(org: Organization, now: datetime | None = None) -> datetime:
    """The end of a staff licence earned now: 30 days into the next school year (the one after, late in the year)."""
    day = (now or timezone.now()).astimezone(dt_timezone.utc).date()
    first, last = term(org, day)
    last_day = _shift(first, 2 if (last - day).days < _LATE_START else 1) + timedelta(days=RENEW_DAYS - 1)
    return datetime.combine(last_day, time(23, 59, 59), tzinfo=dt_timezone.utc)


# ---------- what must be there before the start ----------

def lead(org: Organization) -> dict:
    """The safeguarding lead and deputy: {n, place, ph, n2, place2, ph2}, as the admin typed them."""
    return dict(aup_store.answers(org, with_tools=False)["answers"].get(aup_builder.LEAD) or {})


def save_lead(org: Organization, value: dict) -> None:
    data = aup_store._load(org)  # noqa: SLF001
    data["answers"] = {**(data.get("answers") or {}), aup_builder.LEAD: clean_lead(value)}
    aup_store._save(org, data)  # noqa: SLF001


def clean_lead(value: dict) -> dict:
    v = {k: " ".join(str(value.get(k) or "").split())[:80] for k in ("n", "place", "ph", "n2", "place2", "ph2")}
    return {k: x for k, x in v.items() if x}


def lead_missing(value: dict) -> str:
    """What is still missing on the safeguarding lead, in words; "" when it is complete."""
    if not value.get("n"):
        return "Add the safeguarding lead's name."
    return "" if value.get("place") or value.get("ph") else f"Add where to find {value['n'].split()[0]}, or a school phone."


def details_missing(org: Organization) -> str:
    """The first thing "School details" still needs before the programme can start, or ""."""
    return lead_missing(lead(org)) or ("" if settings(org)["confirmed"] else "Check the school year and save it.")
