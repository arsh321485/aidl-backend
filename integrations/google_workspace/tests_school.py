"""AIDL inside Gmail for a school: its Admin Center, what must be ready before the start, and cards on school days only."""

import json
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.test import TestCase, override_settings

from api import aup_store, card_approval, plans, programme, school
from api.models import AIDLUser, Organization

from . import addon_auth, addon_policy, addon_traffic, ops, progress, weekly
from . import tests_addon as base
from . import tests_weekly as weekly_base
from .tests_addon import SA, _Jwks

YEAR = {"year_first": "2026-09-01", "year_last": "2027-06-30", "year_week": ["0", "1", "2", "3", "4"], "year_days": ["0", "3"],
        "year_holidays": "Winter break, 2026-12-21, 2027-01-04", "year_runs": "06:30-09:00"}


def _text(card) -> str:
    return json.dumps(card, ensure_ascii=False)


@override_settings(BACKEND_URL="http://backend.test")
@mock.patch.dict("os.environ", {"GOOGLE_ADDON_SERVICE_ACCOUNT": SA})
@mock.patch.object(addon_auth, "_jwks", _Jwks())
@mock.patch("integrations.google_workspace.google_auth.configured", return_value=True)
@mock.patch("api.card_image.warm")
class SchoolAdminCenterTests(TestCase):
    _home = base.GmailAddonTests._home
    _do = base.GmailAddonTests._do
    _card = base.GmailAddonTests._card
    _admin = base.GmailAddonTests._admin
    _open = base.GmailAddonTests._open
    _licensed = weekly_base.WeeklyCardTests._licensed

    def _school(self, plan="basic", ready=False):
        self._admin()
        org = Organization.objects.get()
        org.sector, org.plan = "school", plan
        org.save(update_fields=["sector", "plan"])
        if ready:
            school.save_lead(org, {"n": "Adam Ferrari", "place": "Room 12"})
            school.save(org, **{k[5:]: v for k, v in YEAR.items()})
        return org

    def _join(self, email, sub, job=""):
        person = self._licensed(email, sub)
        person.job, person.licence_number = job, f"AIDL-TEST-{sub}"
        person.save(update_fields=["job", "licence_number"])
        return person

    def test_the_first_card_is_a_schools(self, *_):
        self._school()
        home = _text(self._card(self._home()))
        for word in ("School details", "Add the safeguarding lead's name", "0 of 16 cards approved", "Students",
                     "Cards for each job and shift", "School plan"):
            self.assertIn(word, home)
        self.assertIn("Google Classroom", _text(self._open("students")))

    def test_school_details(self, *_):
        org = self._school()
        card = _text(self._open("school"))
        for word in ("Safeguarding lead", "Your school year", "Card days, one or two a week", "Check these dates"):
            self.assertIn(word, card)
        _, notice = self._do("school_lead", form={"lead_n": "Adam Ferrari"})
        self.assertIn("Add where to find Adam", notice)
        _, notice = self._do("school_lead", form={"lead_n": "Adam Ferrari", "lead_place": "Room 12", "lead_n2": "Amara Adler"})
        self.assertIn("Adam Ferrari is the safeguarding lead", notice)
        card, notice = self._do("school_year", form={**YEAR, "year_days": ["0", "1", "2"]})
        self.assertIn("one or two card days", notice)
        self.assertIn("Winter break, 2026-12-21", _text(card))  # what they typed is still there
        card, notice = self._do("school_year", form=YEAR)
        self.assertIn("01 September 2026", notice)
        self.assertIn("These dates are saved", _text(card))
        self.assertEqual(school.details_missing(Organization.objects.get(pk=org.pk)), "")

    def test_a_company_has_no_school_cards(self, *_):
        self._admin()
        self.assertNotIn("School details", _text(self._card(self._home())))
        self.assertNotIn("Safeguarding", _text(self._do("open", v="school")[0]))
        self._do("school_year", form=YEAR)
        self.assertNotIn("school", programme.get(Organization.objects.get()))

    def test_it_starts_only_when_everything_is_ready(self, *_):
        org = self._school("trial")
        asha = AIDLUser.objects.get(email="asha@acme.com")
        self.assertIn("Order it to start", _text(self._open("start")))
        self.assertIn("safeguarding lead", ops.setup(asha, org, {"action": "start"}))
        school.save_lead(org, {"n": "Adam Ferrari", "ph": "204"})
        self.assertIn("school year", ops.setup(asha, org, {"action": "start"}))
        school.save(org, **{k[5:]: v for k, v in YEAR.items()})
        self.assertIn("Order the School plan first", ops.setup(asha, org, {"action": "start"}))
        self.assertEqual([n for n in addon_policy.ordered(org) if not addon_policy.is_locked(org, n)], list(range(1, 17)))
        plan = _text(self._open("plan"))
        self.assertIn("$2", plan)
        self.assertNotIn("Advanced", plan)

    def test_the_policy_names_the_lead_and_the_students_ages(self, *_):
        org = self._school(ready=True)
        self.assertIn("Adam Ferrari", _text(self._do("policy_open", n=8)[0]))
        form = {**self._answers(8), "lead_n": "Amara Adler", "lead_place": "Office"}
        self._do("policy_approve", n=8, form=form)
        self.assertIn("Safeguarding lead: Amara Adler, Office.", aup_store.card(Organization.objects.get(), 8)["lines"])
        form = {**self._answers(7), "tools": ["Google Gemini", "DeepL"]}
        card, _ = self._do("policy_preview", n=7, tools_shown="1", form=form)
        self.assertIn("Who can use DeepL", _text(card))
        self._do("policy_approve", n=7, tools_shown="1",
                 form={**form, "limit|DeepL": "pub", "age|DeepL": "13", "age|Google Gemini": "staff"})
        org = Organization.objects.get()
        self.assertIn("Students may use: DeepL from age 13.", aup_store.card(org, 7)["lines"])
        self.assertEqual(school.lead(org)["n"], "Amara Adler")  # saving another card keeps it
        school.save_lead(org, {"n": "Tom Becker", "place": "Room 1"})
        self.assertIn("still has the old details", _text(self._open("school")))

    def _answers(self, n):
        a = addon_policy.answers(Organization.objects.get())
        return {f"q|{q['id']}": a["answers"][q["id"]] for q in addon_policy.pc.questions(n, a["answers"]) if q["type"] in ("single", "multi")}

    def test_every_screen_fits_in_a_gmail_card(self, *_):
        org = self._school(ready=True)
        tools = addon_policy.aup_builder.bank("school")["tools"]
        a = addon_policy.answers(org)
        aup_store.save_answers(org, a["answers"], a["fills"], tools)
        cards = [self._card(self._home()), *(self._open(v) for v in ("school", "students", "policy", "team", "start", "cards", "plan"))]
        cards += [self._do("policy_open", n=n)[0] for n in range(1, 17)]
        cards += [self._do("card_preview", item=i)[0] for i in ("traffic_light", "highway_code")]
        for card in cards:
            self.assertLessEqual(sum(len(s["widgets"]) for s in card["sections"]), 100, card["header"])

    def test_a_cleaner_reads_the_short_policy(self, *_):
        org = self._school(ready=True)
        asha = AIDLUser.objects.get(email="asha@acme.com")
        for item in ("traffic_light", "highway_code"):
            self._do("approve", item=item)
        self.assertIn("Approved 16", addon_policy.approve_all(asha, org))
        self._do("start")
        self._home(email="ben@acme.com", sub="2")
        AIDLUser.objects.filter(email="ben@acme.com").update(job="Cleaner")
        who = {"email": "ben@acme.com", "sub": "2"}
        self.assertIn("7 policy cards", _text(self._card(self._home(**who))))
        self._do("start_learning", **who)
        ben = AIDLUser.objects.get(email="ben@acme.com")
        right = str(addon_traffic.question(org, ben)["ok"])
        self.assertIn("neat copy of a list", _text(self._card(self._home(**who))))
        self._do("traffic_light", answer=right, **who)
        card, _ = self._do("highway_code", **who)
        self.assertIn("Card 1 of 7", _text(card))
        agreed = {a["n"]: a["of"] for a in progress.agreed(org)}
        self.assertEqual((agreed[5], agreed[1]), (1, 0))

    def test_cards_arrive_on_school_days_one_at_a_time(self, *_):
        org = self._school(ready=True)
        teacher, cleaner = self._join("ben@acme.com", "2", "Primary teacher"), self._join("cy@acme.com", "3", "Cleaner")
        cover, driver = self._join("di@acme.com", "4", "Substitute teacher"), self._join("ed@acme.com", "5", "Bus driver")
        card_approval.approve_waiting(org, AIDLUser.objects.get(email="asha@acme.com"))

        def at(*when):
            return datetime(*when, tzinfo=dt_timezone.utc)

        self.assertIsNone(weekly.deliver(teacher, org, at(2026, 12, 25, 12)))  # the winter break
        self.assertIsNone(weekly.deliver(driver, org, at(2027, 1, 11, 8)))     # on a bus run
        self.assertIsNotNone(weekly.deliver(driver, org, at(2027, 1, 11, 10)))
        self.assertIsNone(weekly.deliver(cover, org, at(2027, 1, 11, 12)))
        for person in (teacher, cleaner):
            row = weekly.deliver(person, org, at(2027, 1, 11, 12))  # a Monday
            self.assertEqual(row.card_no, plans.year(org, person)[0]["no"])
            self.assertIsNone(weekly.deliver(person, org, at(2027, 1, 18, 12)))  # the first one is still unread
            weekly.acknowledge(person, row.card_no)
        thursday = at(2027, 1, 14, 16)
        self.assertIsNotNone(weekly.deliver(teacher, org, thursday))
        self.assertIsNone(weekly.deliver(cleaner, org, thursday))  # a support job: one card day
        self.assertIsNotNone(weekly.deliver(cleaner, org, at(2027, 1, 18, 12)))
        self.assertIsNone(weekly.next_slot(cover, org))
        when = weekly.next_slot(teacher, org)
        self.assertTrue(school.is_school_day(org, when) and when.weekday() in (0, 3))

    def test_jobs_have_their_own_shift(self, *_):
        org = self._school(ready=True)
        teacher, cleaner = self._join("ben@acme.com", "2", "Primary teacher"), self._join("cy@acme.com", "3", "Cleaner")
        self.assertEqual((progress.place(org, teacher), progress.place(org, cleaner)),
                         ("Primary teacher · Before lessons", "Cleaner · Mid-morning"))
        edit = _text(self._do("person_open", who=f"u:{teacher.pk}")[0])
        for word in ("School nurse", "Learning support", "Mid-morning, cards at 10:30 UTC"):
            self.assertIn(word, edit)
        _, notice = self._do("weekly_time", form={"time_m": "11:00"})
        self.assertIn("Mid-morning: 11:00", notice)
        job = _text(self._do("weekly_job", form={"job": "School nurse"})[0])
        self.assertIn("Policy points shown first", job)
        self.assertEqual({g["name"] for g in progress.by_group(org)}, {"Teaching staff", "Support and other staff"})

    def test_the_website_sign_up_makes_a_school(self, *_):
        from integrations.google_workspace.tests import person

        state = self.client.get("/api/google-workspace/login/", {"sector": "school"}).json()["state"]
        with mock.patch("integrations.google_workspace.google_auth.profile_from_code", return_value=person()):
            self.client.get("/api/google-workspace/callback/", {"code": "c", "state": state})
        self.assertEqual(Organization.objects.get().sector, "school")
