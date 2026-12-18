"""Students, inside Google Classroom (like Slack's learner DMs).

Students join the AIDL class (People → Invite students, or the class code).
sync(org) then, with the teacher's stored Google access:

  1. reads the AIDL class's students: each becomes an AIDL learner (one seat
     each), like joining #aidl in Slack (classes.sync → enrol_class)
  2. once the admin has started the programme, publishes the cards as
     Classwork questions under the "🎓 Your AI Driving Licence" topic, in the
     Slack order: 🚦 Traffic Light Check, 📖 The Highway Code, then each policy
     card that is due. Students answer inside Classroom ("✅ Got it" /
     "✅ I agree") and turn it in.
  3. reads the answers and records them with the same rules as every other
     platform (api.licensing.acknowledge, the stage order of
     api.employee_flow.stage); an answer given early counts once the student
     reaches that card
  4. issues the licence when every card is done (api.licensing). With a licence
     picture (Drive allowed), the student first gets "Create your licence
     avatar"; the licence is posted once they save one. It's a Classwork item
     that only that student (and the teachers) see.

Google Classroom doesn't tell apps when a student answers, so sync runs:
after admin actions (aidl_class.refresh_later), on the Classes page's
Refresh, from a background poller while the server runs (apps.py,
GOOGLE_CLASSROOM_POLL_SECONDS) and from `manage.py google_classroom_sync`.
"""

from __future__ import annotations

import logging
import threading

from api import admin_setup, aup_store, card_approval, card_image, rewards
from api.models import AIDLUser, Organization

from . import classes, classroom_api
from .google_oauth import GoogleError
from .models import AidlClass

logger = logging.getLogger(__name__)

TOPIC = "🎓 Your AI Driving Licence"
GOT_IT = "✅ Got it"
AGREE = "✅ I agree"


def _cards(org: Organization) -> list[dict]:
    """The cards a learner answers, in order. key = the acknowledgement item."""
    from api.policy_cards import ICONS, SHORT

    out = [
        {"key": "traffic_light", "version": "1", "answer": GOT_IT,
         "title": "🚦 Traffic Light Check",
         "text": "Before you paste anything into an AI, check the lights. Read the card, then answer "
                 f"“{GOT_IT}” and turn it in.",
         "image": card_image.image_url("traffic_light", org)},
        {"key": "highway_code", "version": "1", "answer": GOT_IT,
         "title": "📖 The Highway Code",
         "text": "The everyday rules for using AI safely and confidently. Read the card, then answer "
                 f"“{GOT_IT}” and turn it in.",
         "image": card_image.image_url("highway_code", org)},
    ]
    for n, version in sorted(aup_store.required_points(org).items()):
        point = aup_store.point(org, n) or {"clauses": []}
        rules = "\n".join(f"• {c['text']}" for c in point["clauses"])
        out.append({"key": aup_store.point_item(n), "version": version, "answer": AGREE,
                    # Short, so Classroom's list shows the topic (the school's name cut it off).
                    "title": f"{ICONS.get(n, '📌')} AI policy · {SHORT.get(n, '')}",
                    "text": f"{rules}\n\nRead the rules, then answer “{AGREE}” and turn it in. "
                            "Your agreement is time-stamped and saved to your AIDL record.",
                    "image": card_image.image_url(f"aup-{n}", org)})
    for card in out[:-1]:
        card["text"] += ("\n\n⏳ After you turn it in, AIDL gets your next card ready. It appears in this class "
                         "within about a minute: refresh the page if you don't see it yet.")
    if out:
        out[-1]["text"] += ("\n\n⏳ This is your last card. After you turn it in, AIDL gets your licence ready: "
                            "“🧑 Create your licence avatar” appears in this class within about a minute, then your "
                            "licence. Refresh the page if you don't see it yet.")
    return out


def _ready(org: Organization) -> bool:
    return admin_setup.started(org) and all(card_approval.is_approved(org, i) for i in card_approval.ONBOARDING)


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()

# The database lease (below): how long one sync may hold a school, and how long another waits for it.
LEASE_SECONDS = 600
WAIT_SECONDS = 90
LEASES = "google_classroom_sync_lease"  # a small collection of its own: {_id: org id, until, owner}


def sync(org: Organization) -> dict:
    """Run steps 1-4 above. Returns counts for logs / the command.

    One sync per school at a time: the poller, the Admin Center and adding a whole
    school all start syncs, and two side by side each published the cards (and the
    welcome, the avatar item, the licence), so students saw them twice or three times.
    The thread lock covers one server process; the database lease covers several
    (Render's workers, the old and new server during a deploy, a local server on the
    same database). A sync started meanwhile waits, then runs on what the first one
    saved; if the school stays busy it's skipped, and the next poll does it."""
    with _locks_guard:
        lock = _locks.setdefault(str(org.pk), threading.Lock())
    with lock:
        owner = _take_lease(str(org.pk))
        if not owner:
            logger.info("google classroom: %s is being synced elsewhere, skipped", org.pk)
            return {}
        try:
            return _sync(org)
        finally:
            _give_back_lease(str(org.pk), owner)


def _leases():
    from django.db import connection

    connection.ensure_connection()
    return connection.connection[connection.settings_dict["NAME"]][LEASES]


def _take_lease(org_id: str) -> str:
    """The owner token once this process holds the school, "" if it stayed busy for WAIT_SECONDS.
    Atomic in MongoDB: inserting the school's row, or taking over one whose time ran out (a
    server that stopped mid-sync), succeeds for exactly one process."""
    import time
    import uuid
    from datetime import timedelta

    from django.utils import timezone
    from pymongo.errors import DuplicateKeyError

    owner = uuid.uuid4().hex
    leases = _leases()
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        now = timezone.now()
        until = now + timedelta(seconds=LEASE_SECONDS)
        try:
            leases.insert_one({"_id": org_id, "until": until, "owner": owner})
            return owner
        except DuplicateKeyError:
            if leases.find_one_and_update({"_id": org_id, "until": {"$lt": now}},
                                          {"$set": {"until": until, "owner": owner}}):
                return owner
        if time.monotonic() >= deadline:
            return ""
        time.sleep(2)


def _give_back_lease(org_id: str, owner: str) -> None:
    try:
        _leases().delete_one({"_id": org_id, "owner": owner})  # only our own: never another process's
    except Exception:  # noqa: BLE001 - it runs out by itself after LEASE_SECONDS
        logger.exception("google classroom: sync lease for %s not given back", org_id)


def _sync(org: Organization) -> dict:
    from api.microsoft_auth import open_refresh_token

    from . import google_oauth
    from .models import GoogleCredential

    row = AidlClass.objects.filter(organization_id=str(org.pk)).exclude(course_id="").first()
    if row is None:
        return {}
    owner = AIDLUser.objects.filter(pk=row.teacher_user_id, is_active=True).first()
    cred = GoogleCredential.objects.filter(user_id=row.teacher_user_id).first()
    refresh = open_refresh_token(cred.refresh_token) if cred and cred.refresh_token else ""
    if owner is None or not refresh:
        return {}
    counts = {"cards_published": 0, "answers": 0, "licences": 0}
    from .plan_limits import unlimited_seats

    unlimited_seats(org)  # Advanced: no student limit, also for the shared licence code
    try:
        token = google_oauth.refresh_access_token(refresh)
        from .aidl_class import plan_changed, refresh

        if plan_changed(row, org):  # upgraded on the website: the plan item, summary and limits
            refresh(org)
            row.refresh_from_db()
        classes.sync(owner)  # new students of the AIDL class become learners
        can_remove = google_oauth.ROSTERS_SCOPE in (cred.scopes or "").split()
        _refuse(row, org, token, can_remove=can_remove)
        if can_remove:
            _cancel_invitations(row, org, token)
        from .aidl_class import sync_warnings

        sync_warnings(row, org, token)  # "don't invite" items follow who joined
        from .aidl_class import sync_welcome, welcome_on_top

        if _ready(org):
            counts["cards_published"] = _publish_cards(row, org, token)
        if counts["cards_published"] or getattr(row, "cards_tidied", False):
            welcome_on_top(row, org, owner, token)
        else:
            sync_welcome(row, org, owner, token)  # the students' topic appears with the first student
        if _ready(org):
            counts["renewal_questions"] = _publish_renewals(row, org, token)
            counts["answers"], counts["licences"] = _read_answers(
                row, org, token, can_drive=google_oauth.DRIVE_SCOPE in (cred.scopes or "").split())
    except GoogleError as exc:
        logger.warning("google classroom: learner sync failed for org %s: %s", org.pk, exc.code)
    row.save()
    return counts


# --- cards → Classwork questions ---

def _topic(row: AidlClass, token: str) -> str:
    try:
        topics = classroom_api.list_topics(token, row.course_id)
        found = next((t for t in topics if t.get("topicId") == row.cards_topic_id), None) if row.cards_topic_id \
            else None
        found = found or next((t for t in topics if t.get("name") == TOPIC), None)
        row.cards_topic_id = (found or classroom_api.create_topic(token, row.course_id, TOPIC)).get("topicId", "")
    except GoogleError as exc:
        logger.info("google classroom: no learner topic (%s)", exc.code)
        row.cards_topic_id = ""
    return row.cards_topic_id


def allowed_students(row: AidlClass) -> set[str]:
    """Google ids of the AIDL class's students the plan let in (plan_limits):
    only they get the cards, like only #aidl members get them in Slack."""
    from .classes import ADDED
    from .models import GoogleStudent

    rows = GoogleStudent.objects.filter(organization_id=row.organization_id, course_id=row.course_id,
                                        aidl_status=ADDED).exclude(aidl_user_id="")
    ok = set(AIDLUser.objects.filter(pk__in=[s.aidl_user_id for s in rows], is_active=True,
                                     slack_left_at__isnull=True).values_list("pk", flat=True))
    return {s.google_user_id for s in rows if s.aidl_user_id in {str(i) for i in ok}}


REMOVED_SHOWN = 10  # the teacher's list of students AIDL took out keeps the latest ones


def _refuse(row: AidlClass, org: Organization, token: str, can_remove: bool = False) -> None:
    """Students the plan has no room for. Like Slack (which takes them out of #aidl
    again), AIDL takes them out of the AIDL class and lists them for the teacher in
    the "⭐ Plan" item. Without the rosters permission (a sign-in from before AIDL
    asked for it) they stay, see no cards, and get one private post saying why."""
    from django.utils import timezone

    from .classes import NO_SEAT
    from .models import GoogleStudent
    from .plan_limits import refusal

    notes = {gid: ({"post": v} if isinstance(v, str) else v) for gid, v in (row.notices or {}).items()}
    refused = {s.google_user_id: s for s in GoogleStudent.objects.filter(
        organization_id=row.organization_id, course_id=row.course_id, aidl_status=NO_SEAT)}
    removed_now = False
    for gid, student in sorted(refused.items()):
        if can_remove:
            try:
                classroom_api.remove_student(token, row.course_id, gid)
                if notes.get(gid, {}).get("post"):
                    _delete_post(row, token, notes[gid]["post"])
                notes[gid] = {"removed": timezone.now().isoformat(), "name": student.full_name,
                              "email": student.email, "why": refusal(org)}
                student.delete()
                removed_now = True
                continue
            except GoogleError as exc:
                logger.warning("google classroom: couldn't remove student %s (%s)", gid, exc.code)
        if not notes.get(gid, {}).get("post"):
            try:
                notes[gid] = {"post": classroom_api.create_announcement(
                    token, row.course_id, f"⛔ {refusal(org)}", student_ids=[gid]).get("id", "")}
            except GoogleError as exc:
                logger.info("google classroom: plan notice failed (%s)", exc.code)
    for gid in [g for g, n in notes.items() if n.get("post") and g not in refused]:
        _delete_post(row, token, notes.pop(gid)["post"])  # let in since (an upgrade, a free seat)
    removed = sorted((g for g, n in notes.items() if n.get("removed")), key=lambda g: notes[g]["removed"])
    for gid in removed[:-REMOVED_SHOWN]:
        notes.pop(gid)
    row.notices = notes
    if removed_now:  # tell the teacher in the "⭐ Plan" item
        row.step_ids = {**(row.step_ids or {}), "plan_key": ""}


def _cancel_invitations(row: AidlClass, org: Organization, token: str) -> None:
    """Google emails an invitation straight away and won't let apps stop it, so AIDL cancels
    pending invitations to the AIDL class the plan has no room for: the link stops working
    before they can join. The teacher is emailed and sees who in the "⭐ Plan" item.

    Students: while the plan has no room for another student (Basic: none at all). Teachers
    (AIDL admins) invited as students to take the course are kept.
    Teachers: beyond the plan's teachers (Trial: 2), counting the class's teachers and AIDL's
    admins; the first invitations that fit are kept."""
    from django.utils import timezone

    from .plan_limits import can_add_student, refusal, teacher_refusal, teacher_room

    students_full = not can_add_student(org, None)
    room = teacher_room(org, row, token)  # None = no limit
    if not students_full and room is None:
        return
    try:
        invites = classroom_api.list_invitations(token, row.course_id)
    except GoogleError as exc:
        logger.info("google classroom: invitations not read (%s)", exc.code)
        return
    admins = {m.removeprefix("google:") for m in AIDLUser.objects.filter(
        organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True,
        microsoft_id__startswith="google:").values_list("microsoft_id", flat=True)}
    doomed = []
    if students_full:
        doomed += [(i, "student") for i in invites if i.get("role") == "STUDENT" and i.get("userId", "") not in admins]
    if room is not None:
        teachers = [i for i in invites if i.get("role") == "TEACHER"]
        doomed += [(i, "teacher") for i in teachers[max(room, 0):]]
    notes = dict(row.notices or {})
    cancelled = []
    for invite, role in doomed:
        gid = invite.get("userId", "")
        try:
            classroom_api.delete_invitation(token, invite["id"])
        except GoogleError as exc:
            if exc.code != "not_found":
                logger.info("google classroom: invitation %s kept (%s)", invite.get("id"), exc.code)
            continue
        try:
            profile = classroom_api.get_user_profile(token, gid) if gid else {}
        except GoogleError:
            profile = {}
        note = notes[gid or invite["id"]] = {
            "removed": timezone.now().isoformat(), "invite": True, "role": role,
            "name": (profile.get("name") or {}).get("fullName", ""), "email": profile.get("emailAddress", ""),
            "why": teacher_refusal(org) if role == "teacher" else refusal(org)}
        cancelled.append(note)
    if cancelled:
        _email_teacher(row, org, cancelled)
        removed = sorted((g for g, n in notes.items() if isinstance(n, dict) and n.get("removed")),
                         key=lambda g: notes[g]["removed"])
        for gid in removed[:-REMOVED_SHOWN]:
            notes.pop(gid)
        row.notices = notes
        row.step_ids = {**(row.step_ids or {}), "plan_key": ""}  # tell the teacher in the "⭐ Plan" item


def _email_teacher(row: AidlClass, org: Organization, cancelled: list[dict]) -> None:
    """Classroom doesn't say which teacher sent an invitation: the AIDL class's teacher is told."""
    from django.conf import settings
    from django.core.mail import send_mail

    from .plan_limits import limits, summary

    teacher = AIDLUser.objects.filter(pk=row.teacher_user_id).first()
    if teacher is None or not teacher.email:
        return
    label = summary(org)["label"]
    lim = limits(org)
    reasons = {"student": (f"your AIDL {label} plan is for teachers only" if lim["students"] == 0
                           else f"your AIDL {label} plan has no room for another student"),
               "teacher": f"your AIDL {label} plan allows {lim['teachers']} teachers"}
    first = (teacher.first_name or teacher.full_name or "there").split()[0]
    parts = []
    for role in ("teacher", "student"):
        mine = [n for n in cancelled if n.get("role", "student") == role]
        if not mine:
            continue
        who = "\n".join(f"• {n.get('name') or n.get('email') or ('A ' + role)}"
                        f"{' (' + n['email'] + ')' if n.get('email') and n.get('name') else ''}" for n in mine)
        parts.append(f"{'This ' + role + ' invitation' if len(mine) == 1 else 'These ' + role + ' invitations'}, "
                     f"because {reasons[role]}:\n{who}")
    roles = {n.get("role", "student") for n in cancelled}
    add = "teachers" if roles == {"teacher"} else "students" if roles == {"student"} else "people"
    body = (f"Hi {first},\n\nAIDL cancelled invitations to your AIDL class in Google Classroom.\n\n"
            + "\n\n".join(parts) + "\n\n"
            "Google had already emailed the invitation, so they may see “Invitation not found” if they try to join.\n\n"
            f"To add {add}, upgrade your plan from “⭐ Plan” in Classwork → “🚦 AIDL Admin Center”, "
            "then invite them again.\n\nAIDL")
    one = cancelled[0]
    subject = (f"AIDL: {one.get('role', 'student')} invitation cancelled for "
               f"{one.get('name') or one.get('email') or 'a ' + one.get('role', 'student')}"
               if len(cancelled) == 1 else f"AIDL: {len(cancelled)} invitations cancelled")
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [teacher.email], fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - the email is a courtesy; the cancel stands
        logger.warning("google classroom: invitation email to the teacher failed: %s", exc)


def _delete_post(row: AidlClass, token: str, announcement_id: str) -> None:
    try:
        classroom_api.delete_announcement(token, row.course_id, announcement_id)
    except GoogleError:
        pass


def removed_students(row: AidlClass) -> list[dict]:
    """For the teacher: who AIDL took out of the AIDL class, newest first."""
    rows = [n for n in (row.notices or {}).values() if isinstance(n, dict) and n.get("removed")]
    return sorted(rows, key=lambda n: n["removed"], reverse=True)


def _publish_cards(row: AidlClass, org: Organization, token: str) -> int:
    published = dict(row.cards or {})
    allowed = allowed_students(row)
    if not published and not allowed:
        return 0  # no student yet: no students' topic either
    # The topic may have been deleted in Classroom: make it again and put the cards back under it.
    topic_id = _topic(row, token)
    if published:  # a teacher may have deleted a card in Classroom: publish it again
        live = {w["id"]: w for w in classroom_api.list_coursework(token, row.course_id)}
        published = {k: v for k, v in published.items() if v.get("id") in live}
        titles = {c["key"]: c["title"] for c in _cards(org)}
        for key, v in published.items():
            if titles.get(key) and live[v["id"]].get("title") != titles[key]:  # renamed: answers stay
                try:
                    classroom_api.update_coursework(token, row.course_id, v["id"], title=titles[key])
                except GoogleError as exc:
                    logger.info("google classroom: card title not updated (%s)", exc.code)
            if topic_id and live[v["id"]].get("topicId") != topic_id:
                try:
                    classroom_api.update_coursework(token, row.course_id, v["id"], topicId=topic_id)
                except GoogleError as exc:
                    logger.info("google classroom: card topic not set (%s)", exc.code)
            _assign(row, live[v["id"]], allowed, token)
        row.cards_tidied = _drop_copies(row, org, published, live, token)
    wanted = _cards(org)
    todo = [c for c in wanted if (published.get(c["key"]) or {}).get("version") != c["version"]]
    row.cards = published
    if not todo or not allowed:  # no student the plan lets in yet: nothing to publish
        return 0
    # Classwork lists the newest first: publish the last card first, so the first card is on top.
    for card in reversed(todo):
        old = published.get(card["key"])
        if old and old.get("id"):  # the card changed: the new version replaces the old question
            try:
                classroom_api.delete_coursework(token, row.course_id, old["id"])
            except GoogleError as exc:
                if exc.code != "not_found":
                    logger.info("google classroom: old card %s kept (%s)", card["key"], exc.code)
        published[card["key"]] = {"id": _create_question(row.course_id, card, topic_id, token, allowed),
                                  "version": card["version"]}
    row.cards = published
    return len(todo)


def _drop_copies(row: AidlClass, org: Organization, published: dict, live: dict, token: str) -> bool:
    """Copies of the cards AIDL has no record of (posted by syncs that ran side by side
    before they took turns) go, so each student sees every card once. Only AIDL's own
    questions with a card's title; the teacher's work stays. True when any went."""
    keep = {v.get("id") for v in published.values()}
    titles = {c["title"] for c in _cards(org)}
    gone = False
    tried: list[dict] = []
    for wid, work in live.items():
        if wid in keep or work.get("title") not in titles:
            continue
        if not work.get("associatedWithDeveloper"):
            tried.append({"id": wid, "title": work.get("title"), "result": "skipped: not made by this app"})
            continue
        try:
            classroom_api.delete_coursework(token, row.course_id, wid)
            gone = True
            tried.append({"id": wid, "title": work.get("title"), "result": "deleted"})
        except GoogleError as exc:
            if exc.code != "not_found":
                logger.warning("google classroom: card copy %s kept (%s)", wid, exc.code)
            tried.append({"id": wid, "title": work.get("title"), "result": f"kept: {exc.code}: {exc}"[:300]})
    if tried or len(live) > len(keep):  # also copies it didn't recognise (another title)
        _note_copies(row, published, live, tried)
    return gone


def _note_copies(row: AidlClass, published: dict, live: dict, tried: list[dict]) -> None:
    """What the copy clean-up found and did, saved per school in the database (a small
    collection of its own), so it can be read without the server's logs. Never fails a sync."""
    try:
        from django.utils import timezone

        _leases().database["google_classroom_copy_log"].update_one(
            {"_id": str(row.organization_id)},
            {"$set": {"at": timezone.now(), "course_id": row.course_id,
                      "on_record": {k: v.get("id") for k, v in published.items()},
                      "cards": [{"id": w.get("id"), "title": w.get("title"), "created": w.get("creationTime"),
                                 "by_this_app": bool(w.get("associatedWithDeveloper")), "state": w.get("state")}
                                for w in live.values()],
                      "tried": tried}},
            upsert=True)
    except Exception:  # noqa: BLE001 - only a note
        logger.exception("google classroom: copy clean-up note not saved")


def _assign(row: AidlClass, work: dict, allowed: set[str], token: str) -> None:
    """Keep a card's students in step with the plan (new students in, removed ones out)."""
    if work.get("assigneeMode") == "INDIVIDUAL_STUDENTS":
        now = set((work.get("individualStudentsOptions") or {}).get("studentIds") or [])
    else:
        now = None  # every student (cards published before the plan rules)
    add = sorted(allowed - (now or set())) if now is not None else sorted(allowed)
    remove = sorted((now or set()) - allowed)
    if now is not None and not add and not remove:
        return
    if not allowed and not now:
        return  # can't give a question to nobody; it stays as it is until someone is allowed
    try:
        if add or now is None:
            classroom_api.modify_assignees(token, row.course_id, work["id"], add=add)
        if remove and len(remove) < len(now or ()):  # Google needs at least one student left
            classroom_api.modify_assignees(token, row.course_id, work["id"], remove=remove)
    except GoogleError as exc:
        logger.info("google classroom: card students not updated (%s)", exc.code)


def _create_question(course_id: str, card: dict, topic_id: str, token: str, allowed: set[str]) -> str:
    body = {
        "title": card["title"],
        "description": card["text"],
        "workType": "MULTIPLE_CHOICE_QUESTION",
        "multipleChoiceQuestion": {"choices": [card["answer"]]},
        "state": "PUBLISHED",
        # Only the students the plan let in see it (plan_limits).
        "assigneeMode": "INDIVIDUAL_STUDENTS",
        "individualStudentsOptions": {"studentIds": sorted(allowed)},
    }
    if topic_id:
        body["topicId"] = topic_id
    try:
        return classroom_api.create_coursework(token, course_id, {**body, "materials": [
            {"link": {"url": card["image"]}}]}).get("id", "")
    except GoogleError as exc:
        if exc.code == "classroom_forbidden":
            raise
        # Classroom may refuse a link it can't load (e.g. http://localhost): no picture then.
        return classroom_api.create_coursework(token, course_id, body).get("id", "")


# --- answers → acknowledgements → licence ---

def _answered(row: AidlClass, token: str) -> dict[str, set[str]]:
    """{card key: Google user ids who turned in an answer}."""
    out: dict[str, set[str]] = {}
    for key, cw in (row.cards or {}).items():
        if not cw.get("id"):
            continue
        try:
            subs = classroom_api.list_submissions(token, row.course_id, cw["id"])
        except GoogleError as exc:
            if exc.code == "not_found":  # a teacher deleted it: published again next time
                row.cards = {k: v for k, v in row.cards.items() if k != key}
                continue
            raise
        out[key] = {s["userId"] for s in subs if s.get("state") in ("TURNED_IN", "RETURNED")
                    and (s.get("multipleChoiceSubmission") or {}).get("answer")}
    return out


def _read_answers(row: AidlClass, org: Organization, token: str, can_drive: bool = False) -> tuple[int, int]:
    from django.utils import timezone

    from api.employee_flow import stage
    from api.licensing import acknowledge, acknowledged_items, issue_licence_if_ready

    answered = _answered(row, token)
    renew_answered = _renewal_answered(row, token)
    gids = set().union(*answered.values(), *(a for r in renew_answered.values() for a in r.values()))
    versions = {key: cw.get("version", "1") for key, cw in (row.cards or {}).items()}
    acks = licences = 0
    posted = dict(row.licences or {})
    for gid in gids:
        # Only Google's students answer questions, so this is someone who joined the AIDL class
        # as a student. They get their cards and licence even if they're also an AIDL admin.
        user = AIDLUser.objects.filter(microsoft_id=f"google:{gid}", organization_id=str(org.pk),
                                       is_active=True).first()
        if user is None or user.slack_left_at:
            continue
        if not user.slack_onboarded_at:
            user.slack_onboarded_at = timezone.now()
            user.save(update_fields=["slack_onboarded_at", "updated_at"])
        done = acknowledged_items(user)
        # The Slack order: Traffic Light, then Highway Code, then the policy cards.
        for key in ("traffic_light", "highway_code"):
            if gid in answered.get(key, ()) and key not in done and stage(user, org) == key:
                acknowledge(user, key)
                acks += 1
        current = aup_store.required_points(org)
        src, src_versions = answered, versions
        renewing = renewal_round(user)
        if renewing:  # the answers given for the licence don't count again: only the 🔄 Renew questions
            src = renew_answered.get(renewing, {})
            src_versions = {k: v.get("version") for k, v in ((row.renewals or {}).get(renewing) or {}).items()}
        for n in aup_store.pending_points(user, org):
            key = aup_store.point_item(n)
            if gid in src.get(key, ()) and src_versions.get(key) == current.get(n):
                acknowledge(user, key, current[n])
                acks += 1
        if stage(user, org) == "licence" and not user.licence_issued:
            if issue_licence_if_ready(user, org) == "issued":
                licences += 1
            user.refresh_from_db()
        entry = posted.get(str(user.pk))
        # A licence picture shows the student's avatar, so they make one first (like Slack):
        # "Create your licence avatar" now, the licence once it's saved.
        waiting = isinstance(entry, dict) and not entry.get("id")
        if user.licence_issued and can_drive and not user.avatar_data and (entry is None or waiting):
            entry = posted[str(user.pk)] = entry or {}
            _avatar_item(row, user, gid, entry, token)
            continue
        ask = entry.get("avatar_ask", "") if waiting else ""
        if waiting:  # the avatar is saved: the licence goes up now
            entry = None
        if isinstance(entry, str):  # posted before the licence picture existed
            entry = {"id": entry, "image": False}
        if entry and entry.get("image") and "name" not in entry:  # posted before names were kept
            entry = posted[str(user.pk)] = {**entry, "name": user.full_name}
        if entry and entry.get("image") and "avatar" not in entry:  # posted before avatars were kept
            entry = posted[str(user.pk)] = {**entry, "avatar": avatar_version(user)}
        if entry and entry.get("image") and "valid" not in entry:  # posted before renewals
            entry = posted[str(user.pk)] = {**entry, "valid": _valid(user)}
        # A new name, a new avatar or new post text (LICENCE_POST): the licence is posted again.
        changed = bool(entry and entry.get("image") and (entry.get("name") != user.full_name
                                                         or entry.get("avatar") != avatar_version(user)
                                                         or entry.get("valid") != _valid(user)
                                                         or entry.get("post", "1") != LICENCE_POST))
        # A licence posted on the Stream (before it moved to Classwork) is posted again as a Classwork item:
        # Classroom shows teachers every Stream post, which crowded the teacher's Stream.
        moved = bool(entry and entry.get("kind") != "material")
        if user.licence_issued and (entry is None or moved
                                    or (can_drive and (not entry.get("image") or changed))):
            new = _post_licence(row, org, user, gid, token, can_drive, replacing=entry is not None)
            if new:  # else tried again next sync
                if entry and entry.get("id"):  # the old post gives way (Stream post, no picture yet, old name or avatar)
                    _remove_licence(row, entry, token)
                if entry and entry.get("avatar_ask"):
                    new["avatar_ask"] = entry["avatar_ask"]
                if ask:  # removed below, now the avatar is saved
                    new["avatar_ask"] = ask
                entry = posted[str(user.pk)] = new
            elif waiting:
                entry = posted[str(user.pk)] = {"avatar_ask": ask} if ask else {}
                continue
        if entry and (entry.get("image") or entry.get("avatar_ask")):
            _avatar_item(row, user, gid, entry, token)
    row.licences = posted
    return acks, licences


def _valid(user: AIDLUser) -> str:
    """The licence's expiry as posted: a renewal moves it, and the licence is posted again."""
    return user.licence_expires_at.isoformat() if user.licence_expires_at else ""


def avatar_version(user: AIDLUser) -> str:
    from api.licence_image import avatar_version as version

    return version(user)


AVATAR_TITLE = "🧑 Create your licence avatar"


def _avatar_item(row: AidlClass, user: AIDLUser, gid: str, entry: dict, token: str) -> None:
    """Like Slack's "Create my avatar": a Classwork item only this student sees,
    opening AIDL's avatar builder. Once they save an avatar, the licence card
    is posted again with it (above) and the item goes away."""
    from api.avatar import start_url

    if not user.avatar_data and not entry.get("avatar_ask"):
        try:
            made = classroom_api.create_student_material(
                token, row.course_id, AVATAR_TITLE,
                "Put your own avatar on your AI Driving Licence. Open the link, build your avatar and press Save, "
                "then close that tab. Your licence card here is updated with it.",
                link=start_url(user), student_ids=[gid], topic_id=row.cards_topic_id)
            entry["avatar_ask"] = made.get("id", "")
        except GoogleError as exc:
            logger.warning("google classroom: avatar item failed for %s: %s", user.pk, exc.code)
    elif user.avatar_data and entry.get("avatar_ask"):
        try:
            classroom_api.delete_material(token, row.course_id, entry["avatar_ask"])
        except GoogleError as exc:
            if exc.code != "not_found":
                logger.info("google classroom: avatar item kept (%s)", exc.code)
                return
        entry.pop("avatar_ask")


def licence_text(org: Organization, user: AIDLUser) -> str:
    first = (user.first_name or user.full_name or "there").split()[0]
    lines = [f"🎉 Well done, {first}! You've earned your AI Driving Licence from {org.name}.",
             "", f"Licence number: {user.licence_number}"]
    if user.licence_expires_at:
        lines.append(f"Valid until: {user.licence_expires_at:%d %b %Y}")
    lines += ["", f"📥 Download your licence: {_download_link(org, user)}",
              *(["", f"🎁 Your rewards (free partner codes): {rewards.start_url(user)}"] if rewards.can_open(user) else []),
              "", "Only you and your teachers can see this."]
    return "\n".join(lines)


def _download_link(org: Organization, user: AIDLUser) -> str:
    """AIDL's own signed download link: many schools block students from downloading Drive files,
    so the Drive picture alone can't be saved."""
    from api import licence_image

    return licence_image.image_url(user.licence_number, download=True, version=licence_image.url_version(user, org))


LICENCE_TITLE = "🪪 Your AI Driving Licence"
# Bump when licence_text() gains something every student should get: their licence post is made again.
# 2: the "Download your licence" link.
LICENCE_POST = "2"


def _remove_licence(row: AidlClass, entry: dict, token: str) -> None:
    try:
        if entry.get("kind") == "material":
            classroom_api.delete_material(token, row.course_id, entry["id"])
        else:  # posted on the Stream before
            classroom_api.delete_announcement(token, row.course_id, entry["id"])
    except GoogleError:
        pass


def _licence_picture(org: Organization, user: AIDLUser, gid: str, token: str) -> str:
    """The licence card (the same design as the website's sample licence) in the
    teacher's Drive, viewable by the student. Returns the Drive file id."""
    from api import licence_image

    from .models import GoogleStudent

    file_id = classroom_api.upload_png(token, f"AIDL licence {user.licence_number}.png",
                                       licence_image.png_for(user, org))
    email = user.email or (GoogleStudent.objects.filter(google_user_id=gid).values_list("email", flat=True).first()
                           or "")
    if email:
        classroom_api.share_file(token, file_id, email)
    return file_id


def _post_licence(row: AidlClass, org: Organization, user: AIDLUser, gid: str, token: str,
                  can_drive: bool = False, replacing: bool = False) -> dict | None:
    """A Classwork item only this student (and the teachers) see, under the cards topic, so it
    stays off the Stream. {"id": material id, "kind": "material", "image": bool, ...}, or None
    to try again next sync."""
    file_id = ""
    if can_drive:
        try:
            file_id = _licence_picture(org, user, gid, token)
        except GoogleError as exc:
            logger.warning("google classroom: licence picture failed for %s: %s", user.pk, exc.code)
            if replacing:
                return None  # keep the text post they already have
    try:
        made = classroom_api.create_student_material(token, row.course_id, LICENCE_TITLE, licence_text(org, user),
                                                     drive_file_id=file_id, student_ids=[gid],
                                                     topic_id=row.cards_topic_id)
    except GoogleError as exc:
        logger.warning("google classroom: licence post failed for %s: %s", user.pk, exc.code)
        return None
    return {"id": made.get("id", ""), "kind": "material", "image": bool(file_id), "name": user.full_name,
            "avatar": avatar_version(user), "post": LICENCE_POST, "valid": _valid(user)} if made.get("id") else None


# ---------- "preparing your next step" (the avatar page and the learner page wait on these) ----------

def classroom_step(org: Organization, user: AIDLUser) -> str:
    """What the student's AIDL class still has to post for them: "avatar" (the Create your licence
    avatar item), "licence" (the licence post, or its new picture after an avatar change) or "" (nothing
    is waiting). Only for a licensed student of a school with an AIDL class."""
    if not user.licence_issued:
        return ""
    row = AidlClass.objects.filter(organization_id=str(org.pk)).exclude(course_id="").first()
    if row is None:
        return ""
    entry = (row.licences or {}).get(str(user.pk))
    entry = entry if isinstance(entry, dict) else ({"id": entry} if entry else {})
    if not user.avatar_data:
        return "" if entry.get("avatar_ask") or entry.get("id") else "avatar"
    if entry.get("id") and (not entry.get("image") or entry.get("avatar") == avatar_version(user)):
        return ""
    return "licence"


_kicked: dict[str, float] = {}
_kicked_guard = threading.Lock()
KICK_EVERY = 10  # seconds: a page that polls doesn't start a sync on every request


def sync_soon(org: Organization) -> bool:
    """Sync this school now in the background, instead of waiting for the next poll, because a student
    is waiting for their next step. sync() takes the school's lease, so this never runs twice at once.
    Off in tests (they sync by hand). True if a sync was started."""
    import sys
    import time

    from django.conf import settings

    if not getattr(settings, "GOOGLE_CLASSROOM_SYNC_SOON", "test" not in sys.argv[1:2]):
        return False
    org_id, now = str(org.pk), time.monotonic()
    with _kicked_guard:
        if now - _kicked.get(org_id, -KICK_EVERY) < KICK_EVERY:
            return False
        _kicked[org_id] = now

    def run():
        from django.db import connections

        try:
            school = Organization.objects.filter(pk=org_id, is_active=True).first()
            if school is not None:
                sync(school)
        except Exception:  # noqa: BLE001 - the regular poll tries again
            logger.exception("google classroom: quick sync for %s crashed", org_id)
        finally:
            connections.close_all()

    threading.Thread(target=run, name=f"classroom-sync-{org_id}", daemon=True).start()
    return True



# ---------- licence renewal reminder (api/licence_renewal.py) ----------

def renewal_text(org: Organization, user: AIDLUser, days_left: int) -> str:
    first = (user.first_name or user.full_name or "there").split()[0]
    due = f"{user.licence_expires_at:%d %b %Y}" if user.licence_expires_at else "soon"
    when = "today" if days_left <= 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    return "\n".join([
        f"🔄 Time to renew your AI Driving Licence, {first}.",
        "", f"Your licence from {org.name} expires {when} ({due}).",
        f"To keep it, answer “{AGREE}” on each “{RENEW_PREFIX.strip()}” AI policy question in Classwork. "
        "Your licence is then renewed for another 3 months.",
        "", "If you don't renew in time, your licence expires.",
        "", "Only you and your teachers can see this.",
    ])


def post_renewal_reminder(org: Organization, user: AIDLUser, days_left: int) -> bool:
    """A Stream post only this student (and the teachers) see. Google also emails it to them.
    Made with the teacher's sign-in, like the AIDL class's other posts. True = posted."""
    from api.microsoft_auth import open_refresh_token

    from . import google_oauth
    from .models import GoogleCredential

    gid = (user.microsoft_id or "").removeprefix("google:")
    row = AidlClass.objects.filter(organization_id=str(org.pk)).exclude(course_id="").first()
    if not gid or row is None:
        return False
    cred = GoogleCredential.objects.filter(user_id=row.teacher_user_id).first()
    refresh = open_refresh_token(cred.refresh_token) if cred and cred.refresh_token else ""
    if not refresh:
        return False
    try:
        token = google_oauth.refresh_access_token(refresh)
        made = classroom_api.create_announcement(token, row.course_id, renewal_text(org, user, days_left),
                                                 student_ids=[gid])
    except GoogleError as exc:
        logger.warning("google classroom: renewal reminder failed for %s: %s", user.pk, exc.code)
        return False
    return bool(made.get("id"))


# ---------- the renewal's policy questions ----------
# The policy questions a student answered for their licence still hold those answers, so a renewal
# can't use them: when the renewal starts (api/licence_renewal.start_renewal), the student gets fresh
# "🔄 Renew" copies of the policy questions, and only answers there count. One set per month the
# licences expire in, so a student never meets the set they answered 3 months before. A set goes
# once nobody in it is still renewing (their answers are recorded by then).

RENEW_PREFIX = "🔄 Renew · "


def renewal_round(user: AIDLUser) -> str:
    """The set a renewing student answers ("2027-03"), or "" when they aren't renewing."""
    from datetime import timedelta

    from django.utils import timezone

    from api import trial

    expires = user.licence_expires_at
    if not user.licence_issued or user.aup_signed or expires is None:
        return ""
    first, _ = trial.renewal_reminder_days()
    return f"{expires:%Y-%m}" if timezone.now() >= expires - timedelta(days=first) else ""


def _renew_card(card: dict) -> dict:
    rules = card["text"].split("\n\n⏳")[0]
    return {**card, "title": RENEW_PREFIX + card["title"],
            "text": f"{rules}\n\n🔄 Your AI Driving Licence is up for renewal. Answer “{AGREE}” on every "
                    f"“{RENEW_PREFIX.strip()}” question and turn it in: your licence is then renewed for "
                    "another 3 months."}


def _renewing(row: AidlClass, org: Organization) -> dict[str, tuple[AIDLUser, str]]:
    """{Google user id: (student, set)} for the class's students who are renewing."""
    allowed = allowed_students(row)
    out = {}
    for user in AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, slack_left_at__isnull=True,
                                        licence_issued=True, aup_signed=False,
                                        microsoft_id__startswith="google:"):
        gid = user.microsoft_id.removeprefix("google:")
        r = renewal_round(user)
        if r and gid in allowed:
            out[gid] = (user, r)
    return out


def _delete_question(row: AidlClass, work_id: str, token: str) -> None:
    try:
        classroom_api.delete_coursework(token, row.course_id, work_id)
    except GoogleError as exc:
        if exc.code != "not_found":
            logger.info("google classroom: renewal question %s kept (%s)", work_id, exc.code)


def _publish_renewals(row: AidlClass, org: Organization, token: str) -> int:
    """Each renewing student gets the policy questions they still have to agree to again, as
    🔄 Renew questions only they (and the teachers) see. Returns how many questions were made."""
    renewals = {r: dict(qs) for r, qs in (row.renewals or {}).items()}
    renewing = _renewing(row, org)
    if not renewals and not renewing:
        return 0
    cards = {c["key"]: c for c in _cards(org)}
    order = list(cards)
    wanted: dict[str, dict[str, set[str]]] = {}  # {set: {card key: Google user ids}}
    for gid, (user, r) in renewing.items():
        for n in aup_store.pending_points(user, org):
            key = aup_store.point_item(n)
            if key in cards:
                wanted.setdefault(r, {}).setdefault(key, set()).add(gid)
    for r in [r for r in renewals if r not in wanted]:  # nobody renewing in this set any more
        for q in renewals.pop(r).values():
            _delete_question(row, q.get("id", ""), token)
    if not wanted:
        row.renewals = renewals
        return 0
    live = {w["id"] for w in classroom_api.list_coursework(token, row.course_id)}
    topic_id = row.cards_topic_id or _topic(row, token)
    made = 0
    for r, keys in wanted.items():
        have = renewals.setdefault(r, {})
        for key in [k for k in have if k not in cards]:  # a policy card taken out of the policy
            _delete_question(row, have.pop(key).get("id", ""), token)
        # Classwork lists the newest first: make the last card first, so the first card is on top.
        for key in sorted(keys, key=order.index, reverse=True):
            gids, card, old = keys[key], cards[key], have.get(key)
            if old and (old.get("id") not in live or old.get("version") != card["version"]):
                if old.get("id") in live:  # the card changed: the new version replaces it
                    _delete_question(row, old["id"], token)
                old = None
            if old is None:
                have[key] = {"id": _create_question(row.course_id, _renew_card(card), topic_id, token, gids),
                             "version": card["version"], "students": sorted(gids)}
                made += 1
                continue
            add = sorted(gids - set(old.get("students") or ()))
            if add:
                try:
                    classroom_api.modify_assignees(token, row.course_id, old["id"], add=add)
                    old["students"] = sorted(set(old.get("students") or ()) | gids)
                except GoogleError as exc:
                    logger.info("google classroom: renewal question students not updated (%s)", exc.code)
    row.renewals = renewals
    return made


def _renewal_answered(row: AidlClass, token: str) -> dict[str, dict[str, set[str]]]:
    """{set: {card key: Google user ids who turned in an answer}} for the 🔄 Renew questions."""
    out: dict[str, dict[str, set[str]]] = {}
    for r, qs in (row.renewals or {}).items():
        for key, q in qs.items():
            if not q.get("id"):
                continue
            try:
                subs = classroom_api.list_submissions(token, row.course_id, q["id"])
            except GoogleError as exc:
                if exc.code == "not_found":  # a teacher deleted it: made again next time
                    continue
                raise
            out.setdefault(r, {})[key] = {s["userId"] for s in subs if s.get("state") in ("TURNED_IN", "RETURNED")
                                          and (s.get("multipleChoiceSubmission") or {}).get("answer")}
    return out
