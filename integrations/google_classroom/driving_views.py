"""Pages for the 5 driving stops (driving.py holds the rules).

Teachers (AIDL admins, signed in with session.COOKIE):
GET  driving/                       their school's classes, grades, the school year + safety advice
POST driving/sync/  settings/
GET  driving/<course>/              one class: consent, posting the cards, who is where
POST driving/<course>/grade/        0 = below Grade 5: the class is left out
POST driving/<course>/consent/      students[], answer, method; or delete=<student>
POST driving/<course>/cards/        do = post | due | remind | withdraw

Students (session.DRIVE_COOKIE, no AIDL account):
GET  d/<link id>/                   the link on a Classroom card
GET  d/<link id>/signin/            → Google → callback → student_signed_in
GET  drive/                         their 5 stops
GET  drive/<stop>/   POST           the current question / one answer (JSON), marked on the server
"""

from __future__ import annotations

import json
import logging
from datetime import date
from functools import wraps
from urllib.parse import urlencode

from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from api.microsoft_auth import create_oauth_state
from api.models import AIDLUser
from api.org_service import get_organization_for_user

from . import driving, driving_game, google_oauth, session
from .driving import Drive, DrivingError
from .google_oauth import GoogleError
from .models import DriveClass, DrivePost

logger = logging.getLogger(__name__)


def _message(request, title: str, text: str, status: int = 200, url: str = "", button: str = ""):
    return render(request, "google_classroom/message.html", {
        "title": title, "text": text, "user": None, "org": None, "button": button,
        "connect_url": url or reverse("google-classroom-driving")}, status=status)


# --- teachers ---

def _teacher(view):
    """view(request, user, org[, cls]). A problem on a POST comes back as a notice on the same page."""
    @wraps(view)
    @never_cache
    def wrapper(request, course_id: str = ""):
        user = session.signed_in(request)
        if user is None:
            return redirect("google-classroom-classes")  # signs in with Google
        org = get_organization_for_user(user) if user.role == AIDLUser.Role.ADMIN and user.organization_id else None
        if org is None:
            return _message(request, "Teachers only", "Driving stops are for your school's AIDL teachers.", 403,
                            url=reverse("google-classroom-classes"), button="Sign in")
        args = [user, org]
        if course_id:
            cls = DriveClass.objects.filter(organization_id=str(org.pk), course_id=course_id).first()
            if cls is None:
                return _message(request, "Class not found", "This class isn't in your school's list.", 404,
                                button="Back to your classes")
            args.append(cls)
        if request.method != "POST":
            return view(request, *args)
        try:
            notice, bad = view(request, *args), ""
        except (DrivingError, GoogleError) as exc:
            notice, bad = str(exc), "1"
        to_class = course_id and DriveClass.objects.filter(pk=args[2].pk, confirmed_grade__isnull=False).exists()
        url = (reverse("google-classroom-driving-class", args=[course_id]) if to_class
               else reverse("google-classroom-driving"))
        return redirect(f"{url}?{urlencode({'problem' if bad else 'notice': notice[:300]})}")
    return wrapper


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def _page(request, user, org, template: str, **ctx):
    return render(request, f"google_classroom/driving/{template}", {
        "user": None, "org": org, "person": user, "notice": request.GET.get("notice", "")[:300],
        "problem": request.GET.get("problem", "")[:300], **ctx})


@require_GET
@_teacher
def classes_page(request, user, org):
    rows = list(DriveClass.objects.filter(organization_id=str(org.pk), archived_at__isnull=True))
    teachers = {str(u.pk): u.full_name or u.email
                for u in AIDLUser.objects.filter(pk__in={c.teacher_user_id for c in rows})}
    for c in rows:
        c.suggested = c.confirmed_grade or driving.suggest_grade(c.name)
        c.below = c.suggested is not None and c.suggested < driving.MIN_GRADE
        c.teacher = "You" if c.teacher_user_id == str(user.pk) else teachers.get(c.teacher_user_id, "")
    conf = driving.school(org.pk)
    return _page(request, user, org, "classes.html", classes=[c for c in rows if not c.left_out],
                 left_out=[c for c in rows if c.left_out], conf=conf, ready=driving.ready(conf),
                 weekends=driving.WEEKENDS.items(), grades=range(driving.MIN_GRADE, driving.MAX_GRADE + 1),
                 connected=driving.classes_connected(str(user.pk)))


@require_POST
@_teacher
def sync(request, user, org):
    n = driving.import_classes(user)
    return f"Up to date: {n} class{'es' if n != 1 else ''} from Google Classroom."


@require_POST
@_teacher
def save_settings(request, user, org):
    f = request.POST
    driving.save_settings(user, year_end=_date(f.get("year_end")), weekend=f.get("weekend", ""),
                          lead_name=f.get("lead_name", ""), advice=f.get("advice", ""),
                          approved=f.get("approved") == "1")
    return "Saved."


@require_POST
@_teacher
def grade(request, user, org, cls):
    value = request.POST.get("grade", "")
    driving.confirm_grade(user, cls, int(value) if value.isascii() and value.isdigit() else -1)
    if cls.left_out:
        return f"{cls.name} is left out. AIDL keeps only its name and the number of students."
    return f"{cls.name} is Grade {cls.confirmed_grade}. Now record who can take part."


@require_GET
@_teacher
def class_page(request, user, org, cls):
    if not cls.confirmed_grade:
        return redirect("google-classroom-driving")
    rows, conf = driving.class_rows(org, cls), driving.school(org.pk)
    posts = list(driving.live_posts(cls).order_by("stop", "publish_at"))
    is_ready = driving.ready(conf)
    return _page(
        request, user, org, "class.html", cls=cls, rows=rows, conf=conf, ready=is_ready, posts=posts,
        mine=cls.teacher_user_id == str(user.pk), licensed=driving.teacher_licensed(user),
        answers=driving.ANSWERS.items(), methods=driving.METHODS.items(),
        can=sum(1 for r in rows if r["answer"] in ("yes", "na")), new=sum(1 for r in rows if r["cards"] == "Ready for cards"),
        unanswered=sum(1 for r in rows if not r["answer"]), refused=sum(1 for r in rows if r["answer"] == "no"),
        due=max((p.due_on for p in posts), default=None), stops=driving_game.STOPS.items(),
        due_all=driving.default_due(conf, driving.ALL_NOW) if is_ready else None,
        due_week=driving.default_due(conf, driving.WEEKLY) if is_ready else None)


@require_POST
@_teacher
def consent(request, user, org, cls):
    f = request.POST
    if f.get("delete"):
        driving.delete_record(cls, f["delete"])
        return "Driving record deleted."
    n, warning = driving.record_consent(user, cls, f.getlist("students"), f.get("answer", ""), f.get("method", ""))
    return f"Recorded for {n} student{'s' if n != 1 else ''}. {warning}".strip()


@require_POST
@_teacher
def cards(request, user, org, cls):
    do, due = request.POST.get("do"), _date(request.POST.get("due"))
    if do == "post":
        n = driving.post_cards(user, org, cls, request.POST.get("mode", ""), due)
        return f"5 driving cards posted for {n} student{'s' if n != 1 else ''}."
    if do == "due":
        driving.change_due(user, cls, due)
        return "Due date changed on every card."
    if do == "remind":
        n = driving.remind(user, cls, request.POST.getlist("students"))
        return f"Reminder posted to {n} student{'s' if n != 1 else ''}."
    if do == "withdraw":
        driving.withdraw(user, cls)
        return "Cards withdrawn. Licences and progress are kept. You can post again later."
    raise DrivingError("Nothing changed.")


# --- students ---

def _student_message(request, text: str, status: int = 403, link_id: str = ""):
    url = reverse("google-classroom-drive-signin", args=[link_id]) if link_id else "https://classroom.google.com/"
    return _message(request, "Can't open this driving stop", text, status, url=url,
                    button="Use another Google account" if link_id else "Go to Google Classroom")


def _live_card(link_id: str) -> DrivePost | None:
    return DrivePost.objects.filter(link_id=link_id, withdrawn_at__isnull=True).exclude(material_id="").first()


@never_cache
@require_GET
def open_card(request, link_id: str):
    """The link only says which school and stop. Whose record opens is decided by the Google sign-in."""
    post = _live_card(link_id)
    if post is None:
        return _student_message(request, "This card is no longer in use. Look for a newer one in Google Classroom.", 404)
    student = session.drive_student(request)
    if student is not None and student.organization_id == post.organization_id:
        return redirect(f"{reverse('google-classroom-drive')}?stop={post.stop}")
    return render(request, "google_classroom/driving/signin.html", {
        "user": None, "org": None, "stop": post.stop, "info": driving_game.STOPS[post.stop],
        "signin_url": reverse("google-classroom-drive-signin", args=[link_id])})


@never_cache
@require_GET
def student_sign_in(request, link_id: str):
    from .views import DRIVE

    if _live_card(link_id) is None:
        return _student_message(request, "This card is no longer in use. Look for a newer one in Google Classroom.", 404)
    if not google_oauth.configured():
        return _student_message(request, "Google sign-in isn't set up on the server yet.", 503)
    return HttpResponseRedirect(google_oauth.student_auth_url(
        create_oauth_state("individual", payload=f"{DRIVE}|{link_id}")))


def student_signed_in(request, link_id: str):
    """Back from Google (views.callback)."""
    post = _live_card(link_id)
    if post is None:
        return _student_message(request, "This card is no longer in use. Look for a newer one in Google Classroom.", 404)
    if request.GET.get("error") or not request.GET.get("code"):
        return _student_message(request, "Google sign-in was cancelled.", 400, link_id)
    try:
        profile = google_oauth.verify_id_token(google_oauth.exchange_code(request.GET["code"]))
        student = driving.student_for(post, profile.sub)
        if student is None or student.left_at:
            return _student_message(request, "You aren't in this class with that Google account. Sign in with the "
                                             "account you use in Google Classroom.", 403, link_id)
        Drive(student)  # may they drive at all right now?
    except (GoogleError, DrivingError) as exc:
        return _student_message(request, str(exc), 403, link_id)
    return session.set_drive_session(request, redirect(f"{reverse('google-classroom-drive')}?stop={post.stop}"),
                                     str(student.pk))


@never_cache
@require_GET
def drive_page(request):
    student = session.drive_student(request)
    if student is None:
        return _student_message(request, "Please open your driving card in Google Classroom again.", 401)
    try:
        drive = Drive(student)
    except DrivingError as exc:
        return session.clear_drive_session(_student_message(request, str(exc)))
    return render(request, "google_classroom/driving/drive.html", {
        "user": None, "org": None, "d": drive.overview()})


@require_POST
def drive_sign_out(request):
    return session.clear_drive_session(redirect("https://classroom.google.com/"))


@never_cache
@require_http_methods(["GET", "POST"])
def drive_stop(request, stop: int):
    student = session.drive_student(request)
    if student is None:
        return JsonResponse({"error": "Please open your driving card in Google Classroom again."}, status=401)
    try:
        drive = Drive(student)
        if request.method == "GET":
            return JsonResponse(drive.question(stop))
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise driving_game.BadAnswer
        return JsonResponse(drive.answer(stop, data))
    except DrivingError as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    except (driving_game.BadAnswer, ValueError):
        return JsonResponse({"error": "That answer didn't fit the question. Please reload the page."}, status=400)
