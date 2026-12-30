"""The driving stops in teachers' own Google classes: grades, consent, cards, licences.

  1. A teacher's active classes come in from Google Classroom. Until an admin confirms the grade only
     the class name, code and number of students are kept; below Grade 5 it stays that way.
  2. For Grade 5 and up the students come in as first name + last initial + a scrambled Google id.
  3. The school records consent per student. Only "yes" and "not needed" get cards.
  4. The class teacher posts 5 cards (Classroom materials) for those students, each with a random link.
  5. The student opens a card, signs in with Google and drives the stop (driving_game.py marks it).

Google ids are never stored: when AIDL posts, it reads the class again and matches the scrambled ids.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from api.microsoft_auth import open_refresh_token, seal_refresh_token
from api.models import AIDLUser, Organization

from . import classes, classroom_api, driving_game as game, google_oauth
from .google_oauth import GoogleError
from .models import (DriveClass, DriveConsent, DriveLicence, DriveMember, DrivePost, DriveProgress, DriveSettings,
                     DriveStudent, DriveVote, GoogleCredential)

logger = logging.getLogger(__name__)

MIN_GRADE, MAX_GRADE = 5, 12
ANSWERS = {"yes": "Yes", "na": "Not needed", "no": "No"}
METHODS = {
    "letter": "Signed letter",
    "form": "Online form",
    "call": "Phone call, noted in the school's record",
    "talk": "Meeting with the family",
    "law": "Not needed under our law or policy",
}
WEEKENDS = {"5,6": "Saturday and Sunday", "4,5": "Friday and Saturday", "6": "Sunday only"}
ALL_NOW, WEEKLY = "all", "week"
DUE_DAYS = {ALL_NOW: 14, WEEKLY: 42}
CARD_HOUR = time(8, 0)  # when a weekly card appears
KEEP_DAYS = 30  # a driving record after consent becomes "no"
LATE_LICENCE_DAYS = 42  # earned this late in the year: valid until the end of the next one
CHECK_EVERY = timedelta(hours=20)
NUMBER_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no I, L, O, 0 or 1


class DrivingError(Exception):
    """The message is safe to show."""


# --- the school's settings ---

def school(org_id: str) -> DriveSettings:
    row, _ = DriveSettings.objects.get_or_create(
        organization_id=str(org_id), defaults={"ref_key": seal_refresh_token(secrets.token_hex(32))})
    return row


def scramble(row: DriveSettings, google_id: str) -> str:
    key = open_refresh_token(row.ref_key)
    if not re.fullmatch(r"[0-9a-f]{64}", key):  # never scramble with a wrong key: every student would look new
        raise DrivingError("AIDL can't match this school's students right now. Please tell AIDL support.")
    return hmac.new(bytes.fromhex(key), str(google_id).encode(), hashlib.sha256).hexdigest()


def save_settings(user: AIDLUser, *, year_end: date | None, weekend: str, lead_name: str, advice: str,
                  approved: bool) -> None:
    today = timezone.localdate()
    if year_end is None or not today < year_end <= today + timedelta(days=400):
        raise DrivingError("Choose the last day of your school year. It must be within the next 13 months.")
    if weekend not in WEEKENDS:
        raise DrivingError("Choose your school's days off.")
    lead_name, advice = " ".join(lead_name.split())[:120], advice.strip()[:1000]
    if not lead_name or not advice:
        raise DrivingError("Add your safeguarding lead's name and the advice students will read.")
    row = school(user.organization_id)
    if not approved:
        raise DrivingError("Your safeguarding lead has to approve the advice before students see it.")
    row.year_end, row.weekend, row.lead_name, row.lead_advice = year_end, weekend, lead_name, advice
    row.lead_approved_at, row.lead_recorded_by = timezone.now(), str(user.pk)
    row.save()


def ready(row: DriveSettings) -> bool:
    return bool(row.lead_approved_at and row.year_end and row.year_end >= timezone.localdate())


def school_year(row: DriveSettings) -> str:
    return str(row.year_end.year) if row.year_end else ""


def is_school_day(row: DriveSettings, day: date) -> bool:
    return str(day.weekday()) not in row.weekend.split(",")


def next_school_day(row: DriveSettings, day: date) -> date:
    while not is_school_day(row, day):
        day += timedelta(days=1)
    return day


# --- 1. classes and grades ---

ROMAN = {"V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12, "IV": 4, "III": 3, "II": 2,
         "I": 1}


def suggest_grade(name: str) -> int | None:
    """A guess from the class name, e.g. "Grade 8 Science", "Year 9", "8A", "Class VIII". An admin confirms it."""
    text, n = name or "", None
    if m := re.search(r"\byear\s*-?\s*(\d{1,2})\b", text, re.I):
        n = int(m[1]) - 1  # the British Year 9 is Grade 8
    elif m := re.search(r"\b(?:grade|class|std|standard)\.?\s*-?\s*(\d{1,2})(?!\d)", text, re.I):
        n = int(m[1])
    elif m := re.search(r"\b(?:grade|class|std|standard)\.?\s*-?\s*([IVX]+)\b", text, re.I):
        n = ROMAN.get(m[1].upper())
    elif m := re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\b", text, re.I):
        n = int(m[1])
    elif m := re.search(r"\b(?![23]D\b)(\d{1,2})\s?-?\s?[A-H]\b", text):  # 8A, 10-B (not "3D")
        n = int(m[1])
    return n if n is not None and 1 <= n <= MAX_GRADE else None


def _token(user_id: str) -> str:
    cred = GoogleCredential.objects.filter(user_id=str(user_id)).exclude(refresh_token="").first()
    if cred is None or not google_oauth.has_classroom_scopes(cred.scopes):
        raise GoogleError("reconnect", "Connect Google Classroom first.")
    return classes._access_token(cred)


def import_classes(user: AIDLUser) -> int:
    """This teacher's active classes, as Google has them now."""
    org_id, token, now = str(user.organization_id), _token(user.pk), timezone.now()
    aidl = classes.aidl_course_id(org_id)
    seen = []
    for c in classroom_api.list_courses(token):
        if c["id"] == aidl:
            continue
        row = DriveClass.objects.filter(organization_id=org_id, course_id=c["id"]).first()
        if row is None:
            row = DriveClass(organization_id=org_id, course_id=c["id"], teacher_user_id=str(user.pk))
        elif row.teacher_user_id != str(user.pk):
            if row.archived_at is None and classes_connected(row.teacher_user_id):
                continue  # a co-teacher already brought it in
            row.teacher_user_id = str(user.pk)
        students = classroom_api.list_students(token, c["id"])
        row.name, row.code = (c.get("name") or "Untitled class")[:255], (c.get("enrollmentCode") or "")[:32]
        row.student_count, row.archived_at, row.synced_at, row.checked_at = len(students), None, now, now
        row.save()
        if row.confirmed_grade:
            _save_roster(row, students, token)
        seen.append(c["id"])
    DriveClass.objects.filter(organization_id=org_id, teacher_user_id=str(user.pk), archived_at__isnull=True) \
        .exclude(course_id__in=seen).update(archived_at=now)
    return len(seen)


def classes_connected(user_id: str) -> bool:
    return (AIDLUser.objects.filter(pk=user_id, is_active=True).exists()
            and GoogleCredential.objects.filter(user_id=user_id).exclude(refresh_token="").exists())


def confirm_grade(user: AIDLUser, cls: DriveClass, grade: int) -> None:
    """5-12 brings the students in. Anything lower leaves the class out: name and number only."""
    if not 0 <= grade <= MAX_GRADE:
        raise DrivingError("Choose a grade.")
    if grade != cls.confirmed_grade and live_posts(cls).exists():
        raise DrivingError("This class has driving cards. Withdraw them before you change its grade.")
    cls.left_out = grade < MIN_GRADE
    cls.confirmed_grade = None if cls.left_out else grade
    cls.grade_by, cls.grade_at = str(user.pk), timezone.now()
    cls.save()
    if cls.left_out:
        _forget_class(cls)
        return
    token = _token(cls.teacher_user_id)
    students = classroom_api.list_students(token, cls.course_id)
    cls.student_count = len(students)
    cls.save(update_fields=["student_count"])
    _save_roster(cls, students, token)


def _forget_class(cls: DriveClass) -> None:
    """No student list for a class below Grade 5. Students who are in no other class go completely."""
    members = DriveMember.objects.filter(organization_id=cls.organization_id, course_id=cls.course_id)
    ids = list(members.values_list("student_id", flat=True))
    members.delete()
    elsewhere = set(DriveMember.objects.filter(organization_id=cls.organization_id, student_id__in=ids)
                    .values_list("student_id", flat=True))
    gone = [i for i in ids if i not in elsewhere]
    for model in (DriveConsent, DriveProgress, DriveLicence):
        model.objects.filter(organization_id=cls.organization_id, student_id__in=gone).delete()
    DriveStudent.objects.filter(pk__in=gone).delete()


# --- 2. students ---

def _short_name(profile: dict) -> tuple[str, str]:
    """First name + last initial. The full surname is never stored."""
    name = profile.get("name") or {}
    words = (name.get("fullName") or f"{name.get('givenName') or ''} {name.get('familyName') or ''}").split()
    first = ((name.get("givenName") or "").split() or words or ["Student"])[0]
    last = (name.get("familyName") or "").split() or (words[1:] and [words[-1]])
    return first[:60], last[0][0].upper() if last else ""


def _google_id(student: dict) -> str:
    return str(student.get("userId") or (student.get("profile") or {}).get("id") or "")


def _save_roster(cls: DriveClass, students: list[dict], token: str) -> None:
    row, org_id, now = school(cls.organization_id), cls.organization_id, timezone.now()
    here = set()
    for s in students:
        if not (gid := _google_id(s)):
            continue
        first, initial = _short_name(s.get("profile") or {})
        student, _ = DriveStudent.objects.get_or_create(
            organization_id=org_id, google_ref=scramble(row, gid),
            defaults={"first_name": first, "last_initial": initial})
        if (student.first_name, student.last_initial, student.left_at) != (first, initial, None):
            student.first_name, student.last_initial, student.left_at = first, initial, None
            student.save(update_fields=["first_name", "last_initial", "left_at"])
        member, _ = DriveMember.objects.get_or_create(
            organization_id=org_id, course_id=cls.course_id, student_id=str(student.pk), defaults={"joined_at": now})
        if member.left_at:
            member.joined_at, member.left_at = now, None
            member.save(update_fields=["joined_at", "left_at"])
        here.add(str(student.pk))
    gone = [i for i in _member_ids(cls) if i not in here]
    if gone:
        DriveMember.objects.filter(organization_id=org_id, course_id=cls.course_id, student_id__in=gone) \
            .update(left_at=now)
        elsewhere = set(DriveMember.objects.filter(organization_id=org_id, student_id__in=gone, left_at__isnull=True)
                        .values_list("student_id", flat=True))
        DriveStudent.objects.filter(pk__in=[i for i in gone if i not in elsewhere]).update(left_at=now)
        stop_cards(cls, gone, token)


def _member_ids(cls: DriveClass) -> list[str]:
    return list(DriveMember.objects.filter(organization_id=cls.organization_id, course_id=cls.course_id,
                                           left_at__isnull=True).values_list("student_id", flat=True))


def students_of(cls: DriveClass) -> list[DriveStudent]:
    return list(DriveStudent.objects.filter(pk__in=_member_ids(cls)))


# --- 3. consent ---

def consents(org_id: str, student_ids: list[str]) -> dict[str, list[DriveConsent]]:
    """{student id: every answer, oldest first}. The last one counts."""
    out: dict[str, list[DriveConsent]] = {}
    for c in DriveConsent.objects.filter(organization_id=str(org_id), student_id__in=student_ids) \
            .order_by("recorded_at", "pk"):
        out.setdefault(c.student_id, []).append(c)
    return out


def allowed(history: list[DriveConsent] | None) -> bool:
    return bool(history) and history[-1].answer in ("yes", "na")


def may_drive(student: DriveStudent) -> bool:
    pk = str(student.pk)
    return student.left_at is None and allowed(consents(student.organization_id, [pk]).get(pk))


def record_consent(user: AIDLUser, cls: DriveClass, student_ids: list[str], answer: str, method: str) -> tuple[int, str]:
    """Adds one row per student. Returns (how many, a warning or "")."""
    if answer not in ANSWERS:
        raise DrivingError("Choose Yes, Not needed or No.")
    if method not in METHODS:
        raise DrivingError("Choose how you know the answer first.")
    if not cls.confirmed_grade:
        raise DrivingError("Confirm this class's grade first.")
    mine = set(_member_ids(cls))
    ids = [i for i in dict.fromkeys(student_ids) if i in mine]
    if not ids:
        raise DrivingError("Choose at least one student.")
    now, history = timezone.now(), consents(cls.organization_id, ids)
    changed = [i for i in ids if not history.get(i) or (history[i][-1].answer, history[i][-1].method) != (answer, method)]
    for i in changed:
        DriveConsent.objects.create(organization_id=cls.organization_id, student_id=i, answer=answer, method=method,
                                    recorded_by=str(user.pk), recorded_name=(user.full_name or user.email)[:255],
                                    recorded_at=now)
    if answer != "no":
        DriveStudent.objects.filter(pk__in=changed).update(delete_after=None)
        return len(changed), ""
    return len(changed), _consent_ended(cls, changed)


def _consent_ended(cls: DriveClass, ids: list[str]) -> str:
    """"No": the licence ends, the cards stop, and the driving record goes in 30 days (or now: delete_record)."""
    org_id, now = cls.organization_id, timezone.now()
    DriveLicence.objects.filter(organization_id=org_id, student_id__in=ids, ended_at__isnull=True).update(ended_at=now)
    has_record = set(DriveLicence.objects.filter(student_id__in=ids).values_list("student_id", flat=True))
    for p in DriveProgress.objects.filter(organization_id=org_id, student_id__in=ids):
        has_record.add(p.student_id)
        p.stops_done = [s for s in p.stops_done if s != game.TEST]  # a new licence needs a new road test
        p.save()
    DriveStudent.objects.filter(pk__in=list(has_record)).update(
        delete_after=timezone.localdate() + timedelta(days=KEEP_DAYS))
    warning = ""
    for other in DriveClass.objects.filter(organization_id=org_id, course_id__in=list(  # every class they are in
            DriveMember.objects.filter(organization_id=org_id, student_id__in=ids).values_list("course_id", flat=True))):
        try:
            stop_cards(other, ids)
        except GoogleError as exc:
            logger.warning("driving: couldn't take cards back after a no: %s", exc.code)
            warning = ("Their cards no longer open, but Google Classroom couldn't be updated just now. "
                       "AIDL tries again tomorrow.")
    return warning


def delete_record(cls: DriveClass, student_id: str) -> None:
    """The driving record of a student whose answer is "no": progress and licence. The answer itself stays."""
    if student_id not in _member_ids(cls):
        raise DrivingError("That student isn't in this class.")
    history = consents(cls.organization_id, [student_id]).get(student_id)
    if not history or history[-1].answer != "no":
        raise DrivingError("Only the record of a student who is not taking part can be deleted.")
    _delete_driving(DriveStudent.objects.get(pk=student_id))


def _delete_driving(student: DriveStudent) -> None:
    where = {"organization_id": student.organization_id, "student_id": str(student.pk)}
    DriveProgress.objects.filter(**where).delete()
    DriveLicence.objects.filter(**where).delete()
    student.delete_after = None
    student.save(update_fields=["delete_after"])


# --- 4. the cards in Google Classroom ---

def live_posts(cls: DriveClass):
    return DrivePost.objects.filter(organization_id=cls.organization_id, course_id=cls.course_id,
                                    withdrawn_at__isnull=True).exclude(material_id="")


def _with_cards(org_id: str) -> dict[str, str]:
    """{student id: the class whose cards they have}."""
    return {i: p.course_id for p in DrivePost.objects.filter(organization_id=org_id, withdrawn_at__isnull=True)
            .exclude(material_id="") for i in p.student_ids}


def licence_active(lic: DriveLicence | None) -> bool:
    return bool(lic) and lic.ended_at is None and lic.valid_until >= timezone.localdate()


def free_licences(org: Organization) -> int:
    from .plan_limits import student_room

    used = set(_with_cards(str(org.pk)))
    used |= {x.student_id for x in DriveLicence.objects.filter(organization_id=str(org.pk)) if licence_active(x)}
    return max(student_room(org) - len(used), 0)


def who_can(org: Organization, cls: DriveClass) -> tuple[list[DriveStudent], dict[str, str]]:
    """(students who get cards when the teacher posts, {student id: why another one waits})."""
    students = students_of(cls)
    ids = [str(s.pk) for s in students]
    history, cards = consents(cls.organization_id, ids), _with_cards(cls.organization_id)
    licences = {x.student_id: x for x in DriveLicence.objects.filter(student_id__in=ids)}
    room, ok, waiting = free_licences(org), [], {}
    for s in students:
        pk = str(s.pk)
        if not history.get(pk):
            waiting[pk] = "Consent needed"
        elif not allowed(history[pk]):
            waiting[pk] = "Not taking part"
        elif pk in cards:
            waiting[pk] = "Has the cards" if cards[pk] == cls.course_id else "Has the cards in another class"
        elif licence_active(licences.get(pk)):
            waiting[pk] = "Licensed"
        elif len(ok) >= room:
            waiting[pk] = "No free licence on your plan"
        else:
            ok.append(s)
    return ok, waiting


def teacher_licensed(user: AIDLUser) -> bool:
    return bool(user.licence_issued and (user.licence_expires_at is None or user.licence_expires_at > timezone.now()))


def card_days(row: DriveSettings, mode: str, today: date) -> list[date]:
    if mode == ALL_NOW:
        return [today] * 5
    return [today, *(next_school_day(row, today + timedelta(days=7 * n)) for n in range(1, 5))]


def default_due(row: DriveSettings, mode: str) -> date:
    return next_school_day(row, timezone.localdate() + timedelta(days=DUE_DAYS[mode]))


def _check_due(row: DriveSettings, due: date | None, last_card: date | None) -> None:
    if due is None or due < timezone.localdate():
        raise DrivingError("The due date must be today or later.")
    if due > row.year_end:
        raise DrivingError("The due date must be inside your school year.")
    if not is_school_day(row, due):
        raise DrivingError("The due date must be a school day.")
    if last_card and due <= last_card:
        raise DrivingError(f"The due date must be after the fifth card, which arrives on {_day(last_card)}.")


def _day(d: date) -> str:
    return f"{d.day} {d:%B %Y}"


def _title(stop: int) -> str:
    return f"AI Driving Licence, stop {stop} of 5: {game.STOPS[stop]['title']}"


def _description(stop: int, due: date) -> str:
    return f"It takes about {game.STOPS[stop]['minutes']} minutes. Please finish it by {_day(due)}."


def link(post: DrivePost) -> str:
    return f"{settings.BACKEND_URL.rstrip('/')}/api/google-classroom/d/{post.link_id}/"


def _real_ids(cls: DriveClass, token: str, student_ids: list[str]) -> dict[str, str]:
    """{student id: Google id}, read from Google for this moment only."""
    row = school(cls.organization_id)
    live = {scramble(row, _google_id(s)): _google_id(s) for s in classroom_api.list_students(token, cls.course_id)
            if _google_id(s)}
    return {str(s.pk): live[s.google_ref] for s in DriveStudent.objects.filter(pk__in=student_ids)
            if s.google_ref in live}


def _send(token: str, post: DrivePost, google_ids: list[str]) -> None:
    """Creates the post's card in Classroom. A card for later is a draft that Google publishes itself."""
    later = post.publish_at if post.publish_at > timezone.now() else None
    made = classroom_api.create_driving_card(token, post.course_id, _title(post.stop),
                                             _description(post.stop, post.due_on), link(post), google_ids, later)
    post.material_id = made["id"]
    post.save()


def post_cards(user: AIDLUser, org: Organization, cls: DriveClass, mode: str, due: date | None) -> int:
    """The class teacher posts the 5 cards for everyone who may take part. Returns the number of students."""
    if cls.teacher_user_id != str(user.pk):
        raise DrivingError("Only the class teacher can post in this class.")
    if not cls.confirmed_grade or cls.archived_at:
        raise DrivingError("Driving cards are for active classes in Grade 5 and up.")
    if not teacher_licensed(user):
        raise DrivingError("Your own licence comes first. Teachers post driving cards once they hold a valid "
                           "AI Driving Licence.")
    row = school(org.pk)
    if not ready(row):
        raise DrivingError("Fill in your school year and safety advice first.")
    if mode not in DUE_DAYS:
        raise DrivingError("Choose when the cards arrive.")
    today, now = timezone.localdate(), timezone.now()
    days = card_days(row, mode, today)
    _check_due(row, due, days[-1] if mode == WEEKLY else None)
    chosen, _waiting = who_can(org, cls)
    if not chosen:
        raise DrivingError("Nobody new can take part yet. Record consent first.")

    token = _token(user.pk)
    ids = _real_ids(cls, token, [str(s.pk) for s in chosen])
    if not ids:
        raise DrivingError("These students are no longer in the class in Google Classroom. Press Refresh.")
    done: list[DrivePost] = []
    try:
        for n, day in enumerate(days, start=1):
            at = now if day == today else timezone.make_aware(datetime.combine(day, CARD_HOUR))
            post = DrivePost(organization_id=cls.organization_id, course_id=cls.course_id, stop=n,
                             link_id=secrets.token_urlsafe(16), student_ids=list(ids), posted_by=str(user.pk),
                             posted_at=now, publish_at=at, due_on=due)
            _send(token, post, list(ids.values()))
            done.append(post)
    except GoogleError:  # all five or none
        for post in done:
            _take_back(token, post)
        raise
    return len(ids)


def _take_back(token: str, post: DrivePost) -> None:
    try:
        classroom_api.delete_material(token, post.course_id, post.material_id)
    except GoogleError as exc:
        if exc.code != "not_found":  # a teacher may have deleted it already
            raise
    post.withdrawn_at = timezone.now()
    post.save(update_fields=["withdrawn_at"])


def _own(user: AIDLUser, cls: DriveClass) -> str:
    if cls.teacher_user_id != str(user.pk):
        raise DrivingError("Only the class teacher can do this.")
    return _token(user.pk)


def withdraw(user: AIDLUser, cls: DriveClass) -> None:
    """The cards leave Google Classroom. Progress and licences stay."""
    token = _own(user, cls)
    for post in live_posts(cls):
        _take_back(token, post)


def change_due(user: AIDLUser, cls: DriveClass, due: date | None) -> None:
    token, posts = _own(user, cls), list(live_posts(cls))
    if not posts:
        raise DrivingError("This class has no driving cards.")
    last = max(timezone.localtime(p.publish_at).date() for p in posts)
    _check_due(school(cls.organization_id), due, last if any(p.publish_at > p.posted_at for p in posts) else None)
    for post in posts:
        classroom_api.update_material(token, cls.course_id, post.material_id,
                                      description=_description(post.stop, due))
        post.due_on = due
        post.save(update_fields=["due_on"])


def remind(user: AIDLUser, cls: DriveClass, student_ids: list[str]) -> int:
    """One announcement, seen only by the chosen students who aren't finished. At most one a day per class."""
    token, today = _own(user, cls), timezone.localdate()
    if cls.reminded_on == today:
        raise DrivingError("You already sent a reminder today. You can send the next one tomorrow.")
    have = {i for p in live_posts(cls) for i in p.student_ids}
    licensed = {x.student_id for x in DriveLicence.objects.filter(student_id__in=list(have)) if licence_active(x)}
    history = consents(cls.organization_id, list(have))
    ids = [i for i in student_ids if i in have and i not in licensed and allowed(history.get(i))]
    google = _real_ids(cls, token, ids) if ids else {}
    if not google:  # an announcement without names would go to the whole class
        raise DrivingError("Choose at least one student who still has stops to drive.")
    due = max(p.due_on for p in live_posts(cls))
    classroom_api.create_announcement(
        token, cls.course_id, "A reminder about your AI Driving Licence: you still have driving stops to finish. "
        f"Open your cards in Classwork. Please finish by {_day(due)}.", list(google.values()))
    cls.reminded_on = today
    cls.save(update_fields=["reminded_on"])
    return len(google)


def stop_cards(cls: DriveClass, student_ids: list[str], token: str = "") -> None:
    """These students get no more cards. Google can't change who sees a card, so a card that is still a
    draft is made again without them; one that is out stays for the others and no longer opens for them."""
    out = set(student_ids)
    for post in live_posts(cls):
        keep = [i for i in post.student_ids if i not in out]
        if len(keep) == len(post.student_ids):
            continue
        waiting = post.publish_at > timezone.now()
        if keep and not waiting:
            post.student_ids = keep
            post.save(update_fields=["student_ids"])
            continue
        token = token or _token(cls.teacher_user_id)
        if not keep:
            _take_back(token, post)
            continue
        ids = _real_ids(cls, token, keep)
        old = post.material_id
        post.student_ids = list(ids)
        if ids:
            _send(token, post, list(ids.values()))  # the new card first: the others never lose theirs
            try:
                classroom_api.delete_material(token, cls.course_id, old)
            except GoogleError as exc:
                if exc.code != "not_found":
                    raise
        else:
            _take_back(token, post)


# --- 5. the student ---

def student_for(post: DrivePost, google_sub: str) -> DriveStudent | None:
    return DriveStudent.objects.filter(organization_id=post.organization_id,
                                       google_ref=scramble(school(post.organization_id), google_sub)).first()


def cards_of(student: DriveStudent) -> list[DrivePost]:
    """The live cards this student has now, only while they may take part."""
    if not may_drive(student):
        return []
    pk = str(student.pk)
    courses = list(DriveMember.objects.filter(organization_id=student.organization_id, student_id=pk,
                                              left_at__isnull=True).values_list("course_id", flat=True))
    return [p for p in DrivePost.objects.filter(organization_id=student.organization_id, course_id__in=courses,
                                                withdrawn_at__isnull=True).exclude(material_id="").order_by("stop")
            if pk in p.student_ids]


class Drive:
    """One student's drive this school year. Everything comes from the database, nothing from the link."""

    def __init__(self, student: DriveStudent):
        self.student, self.row = student, school(student.organization_id)
        self.cards = cards_of(student)
        if not self.cards:
            raise DrivingError("You have no driving cards right now. If you think this is wrong, ask your teacher.")
        self.cls = DriveClass.objects.filter(organization_id=student.organization_id, course_id=self.cards[0].course_id,
                                             confirmed_grade__isnull=False).first()
        if self.cls is None or not ready(self.row):
            raise DrivingError("Your driving stops are not open right now. Ask your teacher.")
        self.lesson = game.lesson(self.cls.confirmed_grade)  # the confirmed grade, never one from the link
        key = {"organization_id": student.organization_id, "student_id": str(student.pk),
               "school_year": school_year(self.row)}
        self.progress = DriveProgress.objects.filter(**key).first() or DriveProgress(**key)

    def licence(self) -> DriveLicence | None:
        return DriveLicence.objects.filter(student_id=str(self.student.pk)).first()

    def status(self, stop: int) -> str:
        """done, open, locked (an earlier stop first) or later (the card hasn't arrived)."""
        done = self.progress.stops_done
        if stop == game.TEST and self.progress.need:
            return "locked"
        if stop in done:
            return "done"
        if stop > 1 and stop - 1 not in done:
            return "locked"
        return "open" if any(p.stop == stop and p.publish_at <= timezone.now() for p in self.cards) else "later"

    def _check(self, stop: int) -> None:
        if stop not in game.STOPS or self.status(stop) not in ("open", "done"):
            raise DrivingError("That stop isn't open yet.")
        if stop == game.TEST and licence_active(self.licence()):
            raise DrivingError("You already have your licence.")

    def overview(self) -> dict:
        lic, when = self.licence(), {p.stop: p.publish_at for p in self.cards}
        return {
            "name": self.student.name, "class": self.cls.name, "need": self.progress.need,
            "due": _day(max(p.due_on for p in self.cards)),
            "stops": [{"stop": n, **s, "status": self.status(n),
                       "arrives": _day(timezone.localtime(when[n]).date()) if n in when else ""}
                      for n, s in game.STOPS.items()],
            "licence": {"number": lic.number, "valid_until": _day(lic.valid_until), "score": self.progress.score,
                        } if licence_active(lic) else None,
        }

    def question(self, stop: int) -> dict:
        self._check(stop)
        out = game.question(self.progress, stop, self.lesson)
        self.progress.save()  # e.g. the six test questions just drawn stay the same after a refresh
        return out

    def answer(self, stop: int, data: dict) -> dict:
        self._check(stop)
        out = game.answer(self.progress, stop, self.lesson, data)
        votes = out.pop("votes", None)
        count = votes is not None and not self.progress.voted
        self.progress.voted = self.progress.voted or votes is not None
        self.progress.save()
        if count:
            self._count(votes)
        passed = out.get("result", {}).get("passed")
        if passed and stop == game.SCAM:
            out["lead"] = {"name": self.row.lead_name, "advice": self.row.lead_advice}
        if passed and stop == game.TEST:
            issue_licence(self.student, self.row)
        return out

    def _count(self, votes: list[int]) -> None:
        """Adds to the class totals. Nothing here says who voted what."""
        for n, v in enumerate(votes):
            row, _ = DriveVote.objects.get_or_create(
                organization_id=self.student.organization_id, course_id=self.cls.course_id,
                school_year=self.progress.school_year, grade=self.cls.confirmed_grade, statement=n, answer=v)
            DriveVote.objects.filter(pk=row.pk).update(count=F("count") + 1)


def _new_number() -> str:
    while True:
        part = "".join(secrets.choice(NUMBER_LETTERS) for _ in range(6))
        number = f"DRV-{part[:4]}-{part[4:]}"
        if not DriveLicence.objects.filter(number=number).exists():
            return number


def issue_licence(student: DriveStudent, row: DriveSettings) -> DriveLicence:
    today, until = timezone.localdate(), row.year_end
    if today > until - timedelta(days=LATE_LICENCE_DAYS):
        until = until.replace(year=until.year + 1, day=min(until.day, 28) if until.month == 2 else until.day)
    lic = DriveLicence.objects.filter(student_id=str(student.pk)).first()
    if lic is None:
        lic = DriveLicence(organization_id=student.organization_id, student_id=str(student.pk), number=_new_number())
    lic.issued_at, lic.valid_until, lic.ended_at = timezone.now(), until, None
    lic.save()
    return lic


# --- the class page ---

def stage(progress: DriveProgress | None, lic: DriveLicence | None, waiting: str) -> str:
    if waiting in ("Consent needed", "Not taking part"):
        return waiting
    if lic:
        return "Licensed" if licence_active(lic) else "Licence ended"
    done = len(progress.stops_done) if progress else 0
    if not done and not (progress and progress.state):
        return "Not started"
    return "Road test left" if done >= 4 else "Driving"


def class_rows(org: Organization, cls: DriveClass) -> list[dict]:
    students = students_of(cls)
    ids = [str(s.pk) for s in students]
    ok, waiting = who_can(org, cls)
    history = consents(cls.organization_id, ids)
    year = school_year(school(org.pk))
    progress = {p.student_id: p for p in DriveProgress.objects.filter(organization_id=cls.organization_id,
                                                                      student_id__in=ids, school_year=year)}
    licences = {x.student_id: x for x in DriveLicence.objects.filter(student_id__in=ids)}
    rows = []
    for s in students:
        pk = str(s.pk)
        p, past = progress.get(pk), history.get(pk, [])
        why = waiting.get(pk, "")
        rows.append({
            "id": pk, "name": s.name, "answer": past[-1].answer if past else "",
            "history": [{"answer": ANSWERS[c.answer], "method": METHODS.get(c.method, c.method),
                         "by": c.recorded_name, "at": c.recorded_at} for c in reversed(past)],
            "cards": why or "Ready for cards", "has_cards": why.startswith("Has the cards"),
            "stage": stage(p, licences.get(pk), why), "stops": len(p.stops_done) if p else 0,
            "score": p.score if p else None, "tries": p.tries if p else 0,
            "licence": licences[pk].number if pk in licences else "", "delete_after": s.delete_after,
        })
    return rows


# --- once a day (poller.py) ---

def daily() -> dict:
    """Rosters again (joined, moved, left, archived), cards that must stop, records whose 30 days are over."""
    now, totals = timezone.now(), {"driving_checked": 0, "driving_deleted": 0}
    due = DriveClass.objects.filter(archived_at__isnull=True, checked_at__lt=now - CHECK_EVERY)
    for teacher_id in set(due.values_list("teacher_user_id", flat=True)):
        DriveClass.objects.filter(teacher_user_id=teacher_id).update(checked_at=now)  # a failure waits a day too
        user = AIDLUser.objects.filter(pk=teacher_id, is_active=True).first()
        if user is None:
            continue
        try:
            import_classes(user)
            for cls in DriveClass.objects.filter(teacher_user_id=teacher_id, organization_id=user.organization_id,
                                                 archived_at__isnull=True):
                _stop_the_refused(cls)
            totals["driving_checked"] += 1
        except (GoogleError, DrivingError) as exc:
            logger.warning("driving: daily check failed for a teacher: %s", getattr(exc, "code", "error"))
    for student in DriveStudent.objects.filter(delete_after__lte=timezone.localdate()):
        _delete_driving(student)
        totals["driving_deleted"] += 1
    return totals


def _stop_the_refused(cls: DriveClass) -> None:
    ids = {i for p in live_posts(cls) for i in p.student_ids}
    history = consents(cls.organization_id, list(ids))
    if refused := [i for i in ids if not allowed(history.get(i))]:
        stop_cards(cls, refused)
