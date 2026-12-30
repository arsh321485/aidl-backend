"""The 5 driving stops, end to end, with a fake Google Classroom.

    python manage.py test integrations.google_classroom.test_driving
"""

from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings
from django.utils import timezone

from api.microsoft_auth import seal_refresh_token
from api.models import AIDLUser, Organization
from integrations.google_classroom import driving, driving_game as game, google_oauth, session
from integrations.google_classroom.google_oauth import GoogleError, GoogleProfile
from integrations.google_classroom.models import (DriveClass, DriveConsent, DriveLicence, DriveMember, DrivePost,
                                                  DriveProgress, DriveStudent, DriveVote, GoogleCredential)

BASE = "/api/google-classroom/"


class FakeClassroom:
    """What Google Classroom holds."""

    def __init__(self):
        self.courses, self.people, self.materials, self.announcements = {}, {}, {}, []
        self.fail_at, self.made = 0, 0

    def add(self, course_id, name, *students):
        self.courses[course_id] = {"id": course_id, "name": name, "enrollmentCode": f"code{course_id}"}
        self.people[course_id] = [self.person(*s) for s in students]

    @staticmethod
    def person(gid, given, family):
        return {"userId": gid, "profile": {"id": gid, "emailAddress": f"{given}@school.edu".lower(), "name": {
            "givenName": given, "familyName": family, "fullName": f"{given} {family}"}}}

    def list_courses(self, token):
        return list(self.courses.values())

    def list_students(self, token, course_id):
        return self.people[course_id]

    def create_driving_card(self, token, course_id, title, description, link, student_ids, publish_at=None):
        self.made += 1
        if self.made == self.fail_at:
            raise GoogleError("classroom_error", "Google Classroom returned an error. Please try again.")
        mid = f"m{self.made}"
        self.materials[mid] = {"course": course_id, "title": title, "description": description, "link": link,
                               "students": list(student_ids), "publish_at": publish_at}
        return {"id": mid}

    def update_material(self, token, course_id, material_id, **fields):
        self.materials[material_id].update(fields)
        return {}

    def delete_material(self, token, course_id, material_id):
        if self.materials.pop(material_id, None) is None:
            raise GoogleError("not_found", "gone")
        return {}

    def create_announcement(self, token, course_id, text, student_ids=None, drive_file_id=""):
        self.announcements.append((course_id, text, student_ids))
        return {"id": "a1"}


@override_settings(BACKEND_URL="https://backend.test")
class Driving(TestCase):
    def setUp(self):
        self.google = FakeClassroom()
        for name in ("list_courses", "list_students", "create_driving_card", "update_material", "delete_material",
                     "create_announcement"):
            self._patch(f"integrations.google_classroom.classroom_api.{name}", getattr(self.google, name))
        self._patch("integrations.google_classroom.classes._access_token", lambda cred: "token")
        self._patch("integrations.google_classroom.plan_limits.LIMITS",
                    {"trial": {"teachers": 5, "students": 20}, "basic": {"teachers": 5, "students": 20},
                     "enterprise": {"teachers": None, "students": None}})
        env = mock.patch.dict("os.environ", {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "secret"})
        env.start()
        self.addCleanup(env.stop)

        self.org = Organization.objects.create(name="Oak School", slug="oak", seats_purchased=50)
        self.teacher = self._teacher("Meera Shah", "meera@school.edu")
        self._sign_in(self.teacher)
        self.google.add("c8", "Grade 8 Science", ("g1", "Riya", "Sharma"), ("g2", "Aman", "Verma"),
                        ("g3", "Leo", "Khan"))
        self.google.add("c4", "Grade 4 Art", ("g9", "Tia", "Small"), ("g10", "Sam", "Little"))

    def _patch(self, target, new):
        p = mock.patch(target, new)
        p.start()
        self.addCleanup(p.stop)

    def _teacher(self, name, email, licensed=True):
        user = AIDLUser.objects.create(microsoft_id=f"google:{email}", provider="google_classroom", email=email,
                                       full_name=name, role=AIDLUser.Role.ADMIN, organization_id=str(self.org.pk),
                                       organization_name=self.org.name, is_active=True, licence_issued=licensed)
        GoogleCredential.objects.create(user_id=str(user.pk), google_sub=email, email=email,
                                        refresh_token=seal_refresh_token("r"),
                                        scopes=" ".join(google_oauth.CLASSROOM_SCOPES))
        return user

    def _sign_in(self, user):
        from django.http import HttpResponse
        from django.test import RequestFactory

        r = session.set_session(RequestFactory().get("/"), HttpResponse(), user)
        self.client.cookies[session.COOKIE] = r.cookies[session.COOKIE].value

    # --- helpers ---

    def _post(self, path, **data):
        r = self.client.post(BASE + path, data)
        self.assertEqual(r.status_code, 302, r.content[:300])
        q = parse_qs(urlparse(r["Location"]).query)
        return q.get("problem", [""])[0] or q.get("notice", [""])[0]

    def _import(self):
        self._post("driving/sync/")

    def _ready(self, days=200):
        end = timezone.localdate() + timedelta(days=days)
        driving.save_settings(self.teacher, year_end=end, weekend="5,6", lead_name="Ms Rao",
                              advice="Talk to Ms Rao in room 4.", approved=True)

    def _student(self, first):
        return DriveStudent.objects.get(first_name=first)

    def _consent(self, *names, answer="yes", method="letter", course="c8"):
        return self._post(f"driving/{course}/consent/", students=[str(self._student(n).pk) for n in names],
                          answer=answer, method=method)

    def _cards(self, mode="all", course="c8", due=None):
        due = due or driving.default_due(driving.school(self.org.pk), mode)
        return self._post(f"driving/{course}/cards/", do="post", mode=mode, due=due.isoformat())

    def _posted(self, *names, mode="all"):
        """c8 confirmed, these students have consent and cards."""
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready()
        self._consent(*names)
        self.assertIn("5 driving cards posted", self._cards(mode))

    def _open(self, gid, stop=1, browser=None):
        """A student opens the card and signs in with Google as gid."""
        browser = browser or self.client_class()
        post = DrivePost.objects.filter(stop=stop, withdrawn_at__isnull=True).first()
        go = browser.get(f"{BASE}d/{post.link_id}/signin/")
        q = parse_qs(urlparse(go["Location"]).query)
        self.assertEqual(q["scope"], ["openid"])
        profile = GoogleProfile(sub=gid, email="", email_verified=False, hd="", first_name="", last_name="",
                                full_name="", picture="")
        with mock.patch("integrations.google_classroom.google_oauth.exchange_code", return_value="t"), \
                mock.patch("integrations.google_classroom.google_oauth.verify_id_token", return_value=profile):
            return browser, browser.get(f"{BASE}callback/", {"code": "x", "state": q["state"][0]})

    def _answer(self, browser, stop, **data):
        return browser.post(f"{BASE}drive/{stop}/", data, content_type="application/json")

    def _drive_to_test(self, name):
        s = self._student(name)
        year = driving.school_year(driving.school(self.org.pk))
        return DriveProgress.objects.create(organization_id=str(self.org.pk), student_id=str(s.pk), school_year=year,
                                            stops_done=[1, 2, 3, 4])

    def _take_test(self, browser, wrong=0):
        """Answers the six questions, the first `wrong` of them wrongly."""
        les, last = game.lesson(8)["test"], None
        for n in range(6):
            q = browser.get(f"{BASE}drive/5/").json()
            right = next(t[1] for t in les if t[0] == q["text"])
            pick = q["options"].index(right)
            if n < wrong:
                pick = (pick + 1) % len(q["options"])
            last = self._answer(browser, 5, choice=pick).json()
        return last

    # --- grades ---

    def test_grade_is_guessed_from_the_class_name(self):
        for name, grade in (("Grade 8 Science", 8), ("Year 9 Maths", 8), ("8A", 8), ("10-B English", 10),
                            ("Class VIII", 8), ("7th period art", 7), ("3D Design", None), ("Chess club", None),
                            ("8D", 8), ("Grade 4", 4), ("Room 301", None)):
            self.assertEqual(driving.suggest_grade(name), grade, name)

    def test_no_student_is_kept_before_the_grade_is_confirmed(self):
        self._import()
        self.assertEqual(DriveStudent.objects.count(), 0)
        self.assertEqual(DriveClass.objects.get(course_id="c8").student_count, 3)
        page = self.client.get(BASE + "driving/")
        self.assertContains(page, "Confirm grade")
        self.assertContains(page, '<option value="0" selected>Below Grade 5</option>', count=1)  # Grade 4 Art

    def test_class_below_grade_5_keeps_only_name_and_number(self):
        self._import()
        for low in ("0", "4"):
            self.assertIn("left out", self._post("driving/c4/grade/", grade=low))
            c = DriveClass.objects.get(course_id="c4")
            self.assertEqual((c.left_out, c.confirmed_grade, c.student_count), (True, None, 2))
        self._import()
        self.assertEqual((DriveStudent.objects.count(), DriveMember.objects.count()), (0, 0))
        page = self.client.get(BASE + "driving/")
        self.assertContains(page, "Grade 4 Art")
        self.assertNotContains(page, "Tia")
        self.assertEqual(self.client.get(BASE + "driving/c4/").status_code, 302)
        self._ready()
        self.assertIn("Grade 5 and up", self._cards(course="c4"))

    def test_a_class_corrected_to_below_grade_5_loses_its_student_list(self):
        self._import()
        self._post("driving/c4/grade/", grade="6")
        self.assertEqual(DriveStudent.objects.count(), 2)
        self._post("driving/c4/grade/", grade="0")
        self.assertEqual((DriveStudent.objects.count(), DriveMember.objects.count()), (0, 0))

    def test_grade_must_be_a_real_one_and_cannot_change_under_live_cards(self):
        self._import()
        for bad in ("", "13", "-1", "abc", "²"):
            self.assertEqual(self._post("driving/c8/grade/", grade=bad), "Choose a grade.")
        self._posted("Riya")
        self.assertIn("Withdraw them", self._post("driving/c8/grade/", grade="7"))

    def test_only_a_short_name_and_a_scrambled_id_are_stored(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        s = self._student("Riya")
        self.assertEqual((s.name, len(s.google_ref)), ("Riya S.", 64))
        saved = str(list(DriveStudent.objects.values())) + str(list(DriveMember.objects.values()))
        for secret in ("Sharma", "@school.edu", "'g1'"):
            self.assertNotIn(secret, saved)
        other = driving.school("another-school")
        self.assertNotEqual(driving.scramble(other, "g1"), s.google_ref)

    def test_surname_never_leaks_from_a_name_in_one_field(self):
        for name in ({"givenName": "Riya Sharma"}, {"fullName": "Riya Sharma"}):
            self.assertEqual(driving._short_name({"name": name})[0], "Riya")

    # --- consent ---

    def test_consent_needs_a_method_and_every_answer_is_kept(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self.assertIn("Choose how you know", self._consent("Riya", method=""))
        self._consent("Riya", "Aman")
        self._consent("Riya", answer="no", method="call")
        rows = list(DriveConsent.objects.filter(student_id=str(self._student("Riya").pk)))
        self.assertEqual([(r.answer, r.method, r.recorded_name) for r in rows],
                         [("yes", "letter", "Meera Shah"), ("no", "call", "Meera Shah")])
        self.assertContains(self.client.get(BASE + "driving/c8/"), "Signed letter")

    def test_consent_only_for_students_of_that_class(self):
        self._import()
        for c, g in (("c8", "8"), ("c4", "5")):
            self._post(f"driving/{c}/grade/", grade=g)
        self.assertIn("Choose at least one", self._consent("Tia", course="c8"))
        self.assertEqual(DriveConsent.objects.count(), 0)

    # --- cards ---

    def test_only_students_with_consent_get_the_five_cards(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready()
        self.assertIn("Nobody new", self._cards())
        self._consent("Riya")
        self._consent("Leo", answer="na", method="law")
        self._consent("Aman", answer="no")
        self.assertIn("for 2 students", self._cards())
        self.assertEqual(len(self.google.materials), 5)
        for m in self.google.materials.values():
            self.assertEqual(sorted(m["students"]), ["g1", "g3"])
            self.assertIsNone(m["publish_at"])
            for secret in ("Riya", "g1", str(self._student("Riya").pk)):
                self.assertNotIn(secret, m["link"])
        self.assertEqual(self.google.materials["m1"]["title"], "AI Driving Licence, stop 1 of 5: Your view")
        self.assertEqual(len({m["link"] for m in self.google.materials.values()}), 5)
        self.assertNotIn("'g1'", str(list(DrivePost.objects.values())))

    def test_teacher_needs_a_licence_the_class_and_the_settings(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._consent("Riya")
        due = timezone.localdate() + timedelta(days=14)
        self.assertIn("school year and safety advice", self._cards(due=due))
        self._ready()
        AIDLUser.objects.filter(pk=self.teacher.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        self.assertIn("Your own licence comes first", self._cards())
        AIDLUser.objects.filter(pk=self.teacher.pk).update(licence_expires_at=None)
        self._sign_in(self._teacher("Other", "other@school.edu"))
        self.assertIn("Only the class teacher", self._cards())
        self.assertEqual(self.google.materials, {})

    def test_learners_and_strangers_cannot_open_the_teacher_pages(self):
        self._import()
        AIDLUser.objects.filter(pk=self.teacher.pk).update(role=AIDLUser.Role.LEARNER)
        self.assertEqual(self.client.get(BASE + "driving/").status_code, 403)
        self.assertEqual(self.client.post(BASE + "driving/c8/grade/", {"grade": "8"}).status_code, 403)
        self.assertEqual(self.client_class().get(BASE + "driving/").status_code, 302)

    def test_another_school_cannot_reach_the_class(self):
        self._import()
        org = Organization.objects.create(name="Elm", slug="elm")
        AIDLUser.objects.filter(pk=self.teacher.pk).update(organization_id=str(org.pk))
        self.assertEqual(self.client.get(BASE + "driving/c8/").status_code, 404)

    def test_due_date_rules(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready(days=60)
        self._consent("Riya")
        today = timezone.localdate()
        saturday = today + timedelta(days=(5 - today.weekday()) % 7 + 7)
        self.assertIn("today or later", self._cards(due=today - timedelta(days=1)))
        self.assertIn("a school day", self._cards(due=saturday))
        self.assertIn("inside your school year", self._cards(due=today + timedelta(days=70)))
        self.assertIn("after the fifth card", self._cards("week", due=saturday + timedelta(days=2)))

    def test_one_a_week_posts_one_now_and_four_drafts(self):
        self._posted("Riya", mode="week")
        times = [m["publish_at"] for m in self.google.materials.values()]
        self.assertIsNone(times[0])
        days = [timezone.localtime(t).date() for t in times[1:]]
        self.assertEqual(days, sorted(set(days)))
        self.assertTrue(all(d.weekday() < 5 for d in days))
        self.assertGreater(DrivePost.objects.first().due_on, days[-1])

    def test_a_failure_half_way_leaves_no_cards(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready()
        self._consent("Riya")
        self.google.fail_at = 3
        self.assertIn("returned an error", self._cards())
        self.assertEqual(self.google.materials, {})
        self.assertIn("5 driving cards posted", self._cards())

    def test_posting_twice_sends_nothing_new_and_a_late_joiner_gets_cards(self):
        self._posted("Riya", "Aman", "Leo")
        self.assertIn("Nobody new", self._cards())
        self.google.people["c8"].append(self.google.person("g4", "Zoe", "Hall"))
        self._import()
        self.assertContains(self.client.get(BASE + "driving/c8/"), "Zoe H.")
        self._consent("Zoe")
        self.assertIn("for 1 student.", self._cards())
        self.assertEqual([m["students"] for m in self.google.materials.values()][5:], [["g4"]] * 5)

    def test_a_student_in_two_classes_is_one_record_with_one_set_of_cards(self):
        self.google.add("c8b", "8B Maths", ("g1", "Riya", "Sharma"))
        self._posted("Riya")
        self._post("driving/c8b/grade/", grade="8")
        self.assertEqual(DriveStudent.objects.filter(first_name="Riya").count(), 1)
        self.assertIn("Nobody new", self._cards(course="c8b"))
        self.assertContains(self.client.get(BASE + "driving/c8b/"), "Has the cards in another class")

    def test_no_free_licence_the_student_waits_and_the_teacher_sees_why(self):
        from integrations.google_classroom.plan_limits import student_room

        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready()
        self._consent("Riya", "Aman", "Leo")
        with mock.patch("integrations.google_classroom.plan_limits.student_room", return_value=2):
            self.assertIn("for 2 students", self._cards())
            self.assertContains(self.client.get(BASE + "driving/c8/"), "No free licence on your plan")
        self.assertGreater(student_room(self.org), 2)

    def test_due_change_reminder_and_withdraw(self):
        self._posted("Riya", "Aman")
        due = driving.next_school_day(driving.school(self.org.pk), timezone.localdate() + timedelta(days=30))
        self._post("driving/c8/cards/", do="due", due=due.isoformat())
        self.assertIn(driving._day(due), self.google.materials["m3"]["description"])
        ids = [str(self._student(n).pk) for n in ("Riya", "Leo")]
        self.assertIn("1 student.", self._post("driving/c8/cards/", do="remind", students=ids))
        self.assertEqual(self.google.announcements[0][2], ["g1"])  # never the whole class
        self.assertIn("already sent", self._post("driving/c8/cards/", do="remind", students=ids))
        self._drive_to_test("Riya")
        self._post("driving/c8/cards/", do="withdraw")
        self.assertEqual(self.google.materials, {})
        self.assertEqual(DriveProgress.objects.count(), 1)

    def test_a_reminder_for_nobody_is_not_sent_to_the_whole_class(self):
        self._posted("Riya")
        self.assertIn("Choose at least one", self._post("driving/c8/cards/", do="remind"))
        self.assertEqual(self.google.announcements, [])

    # --- the student ---

    def test_a_student_opens_only_their_own_record(self):
        self._posted("Riya", "Aman")
        self._drive_to_test("Aman")
        browser, back = self._open("g1")
        self.assertEqual(back["Location"], f"{BASE}drive/?stop=1")
        page = browser.get(f"{BASE}drive/")
        self.assertContains(page, "Riya S.")
        self.assertNotContains(page, "Aman")
        self.assertNotContains(page, "Sharma")
        # Aman opens the very same link in his own browser: his record, not Riya's.
        self.assertContains(self._open("g2")[0].get(f"{BASE}drive/"), "Aman V.")

    def test_who_cannot_open_a_card(self):
        self._posted("Riya")
        for gid in ("g2", "g999"):  # no consent yet, not in the class
            browser, back = self._open(gid)
            self.assertEqual(back.status_code, 403)
            self.assertNotIn(session.DRIVE_COOKIE, browser.cookies)
        self.assertEqual(DriveProgress.objects.count(), 0)
        self.assertEqual(self.client_class().get(f"{BASE}d/nope/").status_code, 404)
        self.assertEqual(self.client_class().get(f"{BASE}drive/1/").status_code, 401)

    def test_stops_open_in_order_and_only_when_the_card_is_out(self):
        self._posted("Riya", mode="week")
        browser, _ = self._open("g1")
        self.assertEqual(browser.get(f"{BASE}drive/2/").status_code, 403)
        self.assertTrue(self._answer(browser, 1, votes=[0, 1, 2, 0, 1, 2]).json()["result"]["passed"])
        self.assertEqual(browser.get(f"{BASE}drive/2/").status_code, 403)  # done stop 1, but it's next week's card
        DrivePost.objects.filter(stop=2).update(publish_at=timezone.now())
        self.assertEqual(browser.get(f"{BASE}drive/2/").json()["kind"], "sort")

    def test_votes_are_counted_once_without_a_name(self):
        self._posted("Riya")
        browser, _ = self._open("g1")
        for _ in range(2):
            self._answer(browser, 1, votes=[0, 0, 0, 0, 0, 2])
        self.assertEqual(sum(DriveVote.objects.values_list("count", flat=True)), 6)
        self.assertNotIn(str(self._student("Riya").pk), str(list(DriveVote.objects.values())))
        self.assertNotIn("votes", str(DriveProgress.objects.get().state))
        self.assertEqual(self._answer(browser, 1, votes=[9] * 6).status_code, 400)

    def test_a_result_marked_in_the_browser_is_ignored(self):
        self._posted("Riya")
        self._drive_to_test("Riya")
        browser, _ = self._open("g1")
        for forged in ({"passed": True, "score": 6}, {"result": {"passed": True}}, {"choice": True}, {"choice": 99}):
            self.assertEqual(self._answer(browser, 5, **forged).status_code, 400)
        self.assertEqual(DriveLicence.objects.count(), 0)

    def test_questions_never_carry_the_answer(self):
        les = game.lesson(8)
        p = DriveProgress(stops_done=[], state={}, topics_missed={})
        for stop in (2, 3, 4, 5):
            q = game.question(p, stop, les)
            self.assertFalse({"right_answer", "a", "answer", "why", "truth", "light", "clues"} & set(q), q)

    def test_passing_the_road_test_gives_one_licence(self):
        self._posted("Riya")
        self._drive_to_test("Riya")
        browser, _ = self._open("g1")
        out = self._take_test(browser, wrong=1)
        self.assertEqual((out["result"]["passed"], out["result"]["ok"]), (True, 5))
        lic = DriveLicence.objects.get()
        self.assertRegex(lic.number, r"^DRV-[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{2}$")
        self.assertEqual(lic.valid_until, driving.school(self.org.pk).year_end)
        self.assertContains(browser.get(f"{BASE}drive/"), lic.number)
        self.assertEqual(browser.get(f"{BASE}drive/5/").status_code, 403)  # nothing left to win or lose
        self.assertContains(self.client.get(BASE + "driving/c8/"), lic.number)

    def test_licence_earned_late_in_the_year_lasts_until_the_next_end(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready(days=20)
        row = driving.school(self.org.pk)
        self.assertEqual(driving.issue_licence(self._student("Riya"), row).valid_until.year, row.year_end.year + 1)

    def test_two_failed_tests_send_the_student_back_to_a_stop(self):
        self._posted("Riya")
        self._drive_to_test("Riya")
        browser, _ = self._open("g1")
        first = self._take_test(browser, wrong=2)["result"]
        self.assertEqual((first["passed"], first["again"], len(first["review"])), (False, 0, 2))
        second = self._take_test(browser, wrong=3)["result"]
        self.assertIn(second["again"], (1, 2, 3, 4))
        self.assertEqual(browser.get(f"{BASE}drive/5/").status_code, 403)
        p = DriveProgress.objects.get()
        self.assertEqual((p.tries, p.score, sum(p.topics_missed.values())), (2, 4, 5))
        self.assertEqual(DriveLicence.objects.count(), 0)

    def test_every_grade_can_be_driven_from_start_to_licence(self):
        for grade in range(5, 13):
            les, p = game.lesson(grade), DriveProgress(stops_done=[], state={}, topics_missed={})
            game.answer(p, 1, les, {"votes": [0] * len(les["vote"])})
            light = {t[0]: t[1] for t in les["sort"]}
            while 2 not in p.stops_done:
                game.answer(p, 2, les, {"light": light[game.question(p, 2, les)["text"]]})
            for key, _name in game.SCENES:
                game.answer(p, 3, les, {"choice": les["hazard"][key]["a"]})
            real = {r[3]: r[4] for r in les["real"]}
            while 4 not in p.stops_done:
                q = game.question(p, 4, les)
                if q["kind"] == "real":
                    game.answer(p, 4, les, {"pick": real[q["text"]]})
                elif q["kind"] == "act":
                    game.answer(p, 4, les, {"choice": les["act"]["a"]})
                else:
                    part = next(i for i, f in enumerate(les["flags"]["f"]) if f[1] == 1 and i not in q["found"])
                    game.answer(p, 4, les, {"part": part})
            right = {t[0]: t[1] for t in les["test"]}
            while 5 not in p.stops_done:
                q = game.question(p, 5, les)
                game.answer(p, 5, les, {"choice": q["options"].index(right[q["text"]])})
            self.assertEqual((p.stops_done, p.score), ([1, 2, 3, 4, 5], 6), grade)

    def test_a_missed_situation_comes_back_and_too_many_misses_repeat_the_stop(self):
        les, p = game.lesson(8), DriveProgress(stops_done=[1], state={}, topics_missed={})
        light, seen, out = {t[0]: t[1] for t in les["sort"]}, set(), {}
        while "result" not in out:
            q = game.question(p, 2, les)
            good = light[q["text"]]
            wrong = "g" if good == "r" else "r"
            out = game.answer(p, 2, les, {"light": good if q["text"] in seen else wrong})
            seen.add(q["text"])
        self.assertEqual((out["result"]["passed"], out["result"]["ok"]), (False, 0))
        self.assertNotIn(2, p.stops_done)

    # --- consent becomes "no", leaving ---

    def test_no_stops_the_cards_ends_the_licence_and_starts_the_30_days(self):
        self._posted("Riya", "Aman", mode="week")
        self._drive_to_test("Riya")
        browser, _ = self._open("g1")
        driving.issue_licence(self._student("Riya"), driving.school(self.org.pk))
        self._consent("Riya", answer="no", method="call")
        self.assertIsNotNone(DriveLicence.objects.get().ended_at)
        self.assertEqual(browser.get(f"{BASE}drive/2/").status_code, 403)  # still signed in, but nothing opens
        # The 4 cards that weren't out yet were made again without Riya; Aman keeps all 5.
        coming = [m["students"] for m in self.google.materials.values() if m["publish_at"]]
        self.assertEqual(coming, [["g2"]] * 4)
        self.assertEqual(len(self.google.materials), 5)
        riya = self._student("Riya")
        self.assertEqual(riya.delete_after, timezone.localdate() + timedelta(days=30))
        # 30 days later the driving record goes; the answers stay.
        DriveStudent.objects.filter(pk=riya.pk).update(delete_after=timezone.localdate())
        driving.daily()
        self.assertEqual((DriveProgress.objects.count(), DriveLicence.objects.count()), (0, 0))
        self.assertEqual(DriveConsent.objects.filter(student_id=str(riya.pk)).count(), 2)

    def test_delete_now_only_for_a_student_who_said_no(self):
        self._posted("Riya")
        self._drive_to_test("Riya")
        pk = str(self._student("Riya").pk)
        self.assertIn("not taking part", self._post("driving/c8/consent/", delete=pk))
        self._consent("Riya", answer="no")
        self.assertIn("deleted", self._post("driving/c8/consent/", delete=pk))
        self.assertEqual(DriveProgress.objects.count(), 0)

    def test_yes_again_brings_new_cards(self):
        self._posted("Riya")
        self._consent("Riya", answer="no")
        self.assertEqual(self.google.materials, {})
        self._consent("Riya")
        self.assertIsNone(self._student("Riya").delete_after)
        self.assertIn("for 1 student.", self._cards())

    def test_a_no_counts_even_when_google_is_down_and_is_finished_later(self):
        self._posted("Riya", "Aman", mode="week")
        with mock.patch("integrations.google_classroom.classroom_api.create_driving_card",
                        side_effect=GoogleError("classroom_unreachable", "down")):
            self.assertIn("tries again tomorrow", self._consent("Riya", answer="no"))
        self.assertFalse(driving.may_drive(self._student("Riya")))
        self.assertEqual(self._open("g1")[1].status_code, 403)
        DriveClass.objects.update(checked_at=timezone.now() - timedelta(days=1))
        driving.daily()
        self.assertEqual([m["students"] for m in self.google.materials.values() if m["publish_at"]], [["g2"]] * 4)

    def test_a_student_who_leaves_loses_the_cards_and_a_move_keeps_the_record(self):
        self._posted("Riya", "Aman")
        self._drive_to_test("Riya")
        browser, _ = self._open("g1")
        riya = self.google.people["c8"].pop(0)
        self._import()
        self.assertIsNotNone(self._student("Riya").left_at)
        self.assertEqual(browser.get(f"{BASE}drive/").status_code, 401)
        self.google.add("c8b", "8B Maths")
        self.google.people["c8b"].append(riya)
        self._import()
        self._post("driving/c8b/grade/", grade="8")
        self.assertIsNone(self._student("Riya").left_at)
        self.assertEqual(DriveProgress.objects.get().stops_done, [1, 2, 3, 4])
        self.assertIn("for 1 student.", self._cards(course="c8b"))

    def test_an_archived_class_stops_posting(self):
        self._import()
        self._post("driving/c8/grade/", grade="8")
        self._ready()
        self._consent("Riya")
        del self.google.courses["c8"]
        self._import()
        self.assertIn("active classes", self._cards())

    def test_settings_need_the_leads_approval(self):
        ok = {"year_end": (timezone.localdate() + timedelta(days=100)).isoformat(), "weekend": "5,6",
              "lead_name": "Ms Rao", "advice": "Talk to Ms Rao."}
        self.assertIn("approve", self._post("driving/settings/", **ok))
        self.assertFalse(driving.ready(driving.school(self.org.pk)))
        self.assertEqual(self._post("driving/settings/", **ok, approved="1"), "Saved.")
        self.assertIn("school year", self._post("driving/settings/", **{**ok, "year_end": "2020-01-01"}, approved="1"))
        self.assertTrue(driving.ready(driving.school(self.org.pk)))
