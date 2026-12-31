"""The school edition: its content, policy points, school year and licences (editions.py, school.py)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from django.test import SimpleTestCase, TestCase

from . import aup_builder as b
from . import (aup_store, billing, card_art, card_image, editions, licence_renewal, plans, problem_reports, quick_checks, school,
               traffic_lights, trial)
from . import policy_cards as pc
from .licensing import acknowledge
from .management.commands.import_policy_points import our_answers
from .management.commands.import_school import CASES
from .models import AIDLUser, Organization
from .tests import make_org, make_user


def _utc(*at) -> datetime:
    return datetime(*at, tzinfo=dt_timezone.utc)


class PolicyPointsTests(SimpleTestCase):
    def test_every_answer_reads_as_in_the_prototype(self):
        saved = json.loads(CASES.read_text(encoding="utf-8"))
        full = saved["recommended"]
        self.assertGreater(len(saved["cases"]), 200)
        for c in [{"a": {}, "x": {}, "hidden": [], **full}, *saved["cases"]]:
            base = {**b.recommended_answers(b.SCHOOL), "s.tools": {}, b.AGES: c.get("tage") or {}}
            answers, fills, tools = our_answers("school", c["a"], c["x"], base)
            shown = b.visible_questions(answers)
            want = {**{k: v for k, v in full["lines"].items() if k not in c["hidden"]}, **c["lines"]}
            self.assertEqual({q["id"][2:]: b.point_line(q, answers, fills) for q in shown}, want, c["a"])
            self.assertEqual([q["id"][2:] for q in shown if b.warning(q, answers, fills)], c["gaps"], c["a"])
            self.assertEqual(b.conflicts(answers), c["warn"], c["a"])
            for n in range(1, 17):  # the card has the same sentences, each with its question
                a = {"answers": answers, "fills": fills, "tools": tools}
                self.assertEqual(len(pc.lines(n, a)), len(pc._line_ids(n, a)), (n, c["a"]))

    def test_the_bank(self):
        bank = b.bank(b.SCHOOL)
        self.assertEqual((len(bank["sections"]), bank["free"]), (16, [5, 8]))
        self.assertTrue(all(s["title"] and s["icon"] for s in bank["sections"]))
        self.assertTrue(all(q["id"].startswith("s.") and b.question(q["id"]) == q for q in bank["questions"]))


class ContentTests(TestCase):
    def setUp(self):
        self.org = make_org(sector="school", plan="basic")

    def test_jobs_name_real_cards_topics_and_points(self):
        data, topics = editions.school(), {t["code"] for t in editions.school()["topics"]}
        numbers = {c["no"] for c in data["cards"]}
        self.assertEqual((len(data["cards"]), len(topics), len(data["staff"]["jobs"])), (323, 34, 33))
        for job, _teaching in data["staff"]["jobs"]:
            role = data["staff"]["roles"][job]
            self.assertTrue(set(role["first"]) <= numbers and set(role["core"] + role["use"]) <= topics, job)
            self.assertTrue(set(role["points"]) <= set(range(1, 17)), job)
            year = [c["no"] for c in plans.year(self.org, job=job)]
            self.assertEqual(len(year), len(set(year)))
        self.assertTrue(set(data["slim"]["jobs"]) <= {j for j, _t in data["staff"]["jobs"]})

    def test_the_words_and_pictures_are_the_schools(self):
        words = str(card_image.traffic(self.org)) + str(card_image.highway(self.org))
        for text in ("A worry about a child's safety", "Worried about a child? Tell a person"):
            self.assertIn(text, words)
        self.assertNotIn("Contracts and client work", words)
        for sign in card_art.POINT_SIGNS["school"]:
            self.assertTrue(card_art.picture("sign", sign, 60, 60).getbbox(), sign)
        self.assertTrue(card_art.picture("scene", card_image.vehicle("S001"), 60, 30).getbbox())
        self.assertEqual(problem_reports.steps(self.org)[0][1], "Make sure every child is safe.")
        self.assertIn("student", problem_reports.no_details(self.org))
        with self.assertRaisesMessage(ValueError, "is already under red"):
            traffic_lights.save_draft(self.org, {"g": ["Passwords and sign-in codes"]})

    def test_quick_checks_fit_the_job(self):
        def ask(job):
            return quick_checks.for_item(AIDLUser(job=job), self.org, "traffic_light")["question"]

        self.assertIn("reword a report", ask("Primary teacher"))
        self.assertIn("neat copy of a list", ask("Cleaner"))
        self.assertIn("reword a report", ask(""))

    def test_support_staff_have_a_short_policy(self):
        admin = make_user(self.org, role=AIDLUser.Role.ADMIN)
        school.save_lead(self.org, {"n": "Adam Ferrari", "place": "Room 12"})
        for n in range(1, 17):
            pc.approve(self.org, admin, n, aup_store.answers(self.org), deliver=False)
        teacher, cleaner, cover, lead = (AIDLUser(pk=None, job=j, full_name=name) for j, name in (
            ("Primary teacher", "T"), ("Cleaner", "C"), ("Substitute teacher", "S"), ("Safeguarding lead", "Adam Ferrari")))
        self.assertEqual([sorted(aup_store.points_for(p, self.org)) for p in (teacher, cleaner, cover)],
                         [list(range(1, 17)), [5, 6, 8, 10, 11, 12, 16], [5, 8, 9, 11, 12, 16]])
        self.assertLess(len(pc.lines_for(self.org, cleaner, 5)), len(pc.lines_for(self.org, teacher, 5)))
        self.assertIn("Safeguarding lead: Adam Ferrari, Room 12.", pc.lines_for(self.org, cleaner, 8))
        self.assertIn("You are the safeguarding lead", " ".join(pc.lines_for(self.org, lead, 8)))
        self.assertNotIn("You are the safeguarding lead", " ".join(pc.lines_for(self.org, teacher, 8)))

    def test_a_prohibited_tool_leaves_the_students_line(self):
        line = "Let students use approved tools. Students may use: Canva from age 13, Gemini from age 16, and Q and A from age 18."
        self.assertEqual(pc._without_ages(line, {"gemini"}),
                         "Let students use approved tools. Students may use: Canva from age 13 and Q and A from age 18.")
        self.assertEqual(pc._without_ages("Students may use: Canva from age 13.", {"canva"}), "")

    def test_one_plan_and_never_the_company_price(self):
        found = billing.catalog(self.org)["plans"]
        self.assertEqual([(p["key"], p["label"], p["current"]) for p in found], [("basic", "School", True)])
        self.assertTrue(found[0]["price"].startswith("$2 per student or teacher"))
        with self.settings(BILLING_PROVIDER="stripe"), mock.patch("api.stripe_billing.ready", return_value=True):
            self.assertFalse(billing._stripe_ready("basic", self.org))
            self.assertTrue(billing._stripe_ready("basic", make_org()))
        self.assertIn("plan", billing.validate(self.org, "enterprise", [], None, None))


class SchoolYearTests(TestCase):
    def setUp(self):
        self.org = make_org(sector="school", plan="basic")
        self._save()

    def _save(self, **more):
        school.save(self.org, **{"first": "2026-09-01", "last": "2027-06-30", "week": ["0", "1", "2", "3", "4"], "days": ["0", "3"],
                                 "holidays": "Winter break, 2026-12-21, 2027-01-04", "runs": "06:30-09:00", **more})

    def test_school_days(self):
        for day, yes in ((_utc(2026, 11, 2), True), (_utc(2026, 11, 1), False), (_utc(2026, 12, 21), False),
                         (_utc(2027, 1, 4), False), (_utc(2027, 1, 5), True), (_utc(2027, 7, 5), False), (_utc(2027, 9, 1), True)):
            self.assertEqual(school.is_school_day(self.org, day), yes, day)
        self.assertEqual([school.card_days(self.org, j) for j in ("Primary teacher", "Cleaner", "Substitute teacher")],
                         [(0, 3), (0,), ()])
        self.assertTrue(school.on_the_road(self.org, "Bus driver", _utc(2026, 11, 2, 8)))
        self.assertFalse(school.on_the_road(self.org, "Bus driver", _utc(2026, 11, 2, 9)))
        self.assertFalse(school.on_the_road(self.org, "Cleaner", _utc(2026, 11, 2, 8)))

    def test_licences_last_for_the_school_year(self):
        for now, end in ((_utc(2026, 11, 2), "2027-09-30"), (_utc(2027, 6, 1), "2028-09-30"), (_utc(2027, 7, 20), "2028-09-30"),
                         (_utc(2027, 9, 10), "2028-09-30")):
            self.assertEqual(school.licence_until(self.org, now).date().isoformat(), end, now)
        self.assertEqual(trial.licence_valid_until(self.org, _utc(2026, 11, 2)), school.licence_until(self.org, _utc(2026, 11, 2)))

    def test_a_southern_school_year(self):
        self._save(first="2027-02-01", last="2027-12-10", holidays="")
        self.assertEqual(school.licence_until(self.org, _utc(2027, 3, 1)).date().isoformat(), "2028-03-01")
        self.assertFalse(school.is_school_day(self.org, _utc(2028, 1, 10)))

    def test_what_the_form_refuses(self):
        for more, says in (({"first": "1 Sep"}, "year-month-day"), ({"last": "2026-08-01"}, "after the first day"),
                           ({"days": []}, "one or two card days"), ({"days": ["0", "1", "2"]}, "one or two card days"),
                           ({"days": ["6"]}, "must be school days"), ({"week": []}, "Choose the school days"),
                           ({"holidays": "Winter"}, "name, first day, last day"),
                           ({"holidays": "Winter, 2027-01-04, 2026-12-21"}, "ends before it starts"),
                           ({"runs": "morning"}, "start-end"), ({"runs": "09:00-06:30"}, "ends before it starts")):
            with self.assertRaisesMessage(ValueError, says):
                self._save(**more)

    def test_a_renewal_reads_three_points_again(self):
        admin, ben = make_user(self.org, role=AIDLUser.Role.ADMIN), make_user(self.org, role=AIDLUser.Role.LEARNER)
        for n in range(1, 17):
            pc.approve(self.org, admin, n, aup_store.answers(self.org), deliver=False)
            acknowledge(ben, aup_store.point_item(n), aup_store.card_version(self.org, n))
        ben.refresh_from_db()
        now = school.timezone.now()
        ben.licence_issued, ben.licence_expires_at = True, now + timedelta(days=31)
        ben.save()
        self.assertFalse(licence_renewal.start_renewal(ben, self.org))  # the new school year hasn't begun
        ben.licence_expires_at = now + timedelta(days=29)
        ben.save()
        self.assertTrue(licence_renewal.start_renewal(ben, self.org))
        self.assertEqual(aup_store.pending_points(ben, self.org), [5, 8, 11])
        for n in (5, 8, 11):
            acknowledge(ben, aup_store.point_item(n), aup_store.card_version(self.org, n))
        ben.refresh_from_db()
        self.assertEqual(ben.licence_expires_at.date(), school.licence_until(self.org).date())
        self.assertGreater(ben.licence_expires_at, now + timedelta(days=60))

    def test_nobody_else_changes(self):
        for sector in ("company", "hospital"):
            org = Organization(sector=sector, plan="basic")
            now = _utc(2026, 11, 2)
            self.assertEqual(trial.licence_valid_until(org, now), now + timedelta(days=trial.org_licence_days()))
            self.assertIsNone(editions.points_of(org, "Cleaner"))
            self.assertEqual(plans.schedule_of(org)["days"], (0, 3))
