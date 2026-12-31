"""The Gmail Admin Center opens for the organization's edition (api/editions.py): a hospital's own cards, jobs, shifts
and words; a company's stays as it was."""

import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from api import card_approval, plans, programme
from api.models import AIDLUser, Organization

from . import addon_auth, addon_policy, addon_traffic, progress, weekly
from . import tests_addon as base
from . import tests_weekly as weekly_base
from .tests_addon import SA, _Jwks


def _text(card) -> str:
    return json.dumps(card, ensure_ascii=False)


@override_settings(BACKEND_URL="http://backend.test")
@mock.patch.dict("os.environ", {"GOOGLE_ADDON_SERVICE_ACCOUNT": SA})
@mock.patch.object(addon_auth, "_jwks", _Jwks())
@mock.patch("integrations.google_workspace.google_auth.configured", return_value=True)
@mock.patch("api.card_image.warm")
class HospitalAdminCenterTests(TestCase):
    _home = base.GmailAddonTests._home
    _do = base.GmailAddonTests._do
    _card = base.GmailAddonTests._card
    _admin = base.GmailAddonTests._admin
    _open = base.GmailAddonTests._open
    _licensed = weekly_base.WeeklyCardTests._licensed

    def _hospital(self, plan="basic"):
        self._admin()
        org = Organization.objects.get()
        org.sector, org.plan = "hospital", plan
        org.save(update_fields=["sector", "plan"])
        return org

    def _join(self, email, sub, job=""):
        person = self._licensed(email, sub)
        person.job = job
        person.licence_number = f"AIDL-TEST-{sub}"
        person.save(update_fields=["job", "licence_number"])
        return person

    def test_the_team_has_jobs_departments_and_shifts(self, *_):
        org = self._hospital()
        ben = self._join("ben@acme.com", "2")
        self.assertIn("1 without a job", _text(self._card(self._home())))
        team = _text(self._open("team"))
        self.assertIn("1 person has no job yet", team)
        self.assertIn("Invite everyone at the hospital", team)

        edit = _text(self._do("person_open", who=f"u:{ben.pk}")[0])
        for word in ("Midwife", "Maternity", "Night shift, cards at 21:00 UTC"):
            self.assertIn(word, edit)
        team, notice = self._do("person_save", who=f"u:{ben.pk}",
                                form={"job": "Nurse", "department": "Surgery", "shift": "n"})
        self.assertIn("Nurse · Surgery · Night shift", notice)
        self.assertIn("Nurse · Surgery · Night shift", _text(team))
        ben.refresh_from_db()
        self.assertEqual((ben.job, ben.department, ben.shift), ("Nurse", "Surgery", "n"))
        self.assertEqual(progress.by_group(org), [{"name": "Clinical staff", "people": 1, "licensed": 1}])
        self.assertIn("Valid licences by group", _text(self._open("progress")))

    def test_each_job_gets_its_own_cards_at_its_shift(self, *_):
        org = self._hospital()
        nurse, porter = self._join("ben@acme.com", "2", "Nurse"), self._join("cy@acme.com", "3", "Porter")
        asha = AIDLUser.objects.get(email="asha@acme.com")
        card_approval.approve_waiting(org, asha)
        for person in (nurse, porter):
            row = weekly.deliver(person, org)
            self.assertEqual(row.card_no, plans.year(org, person)[0]["no"])
        self.assertNotEqual(plans.year(org, nurse)[0]["no"], plans.year(org, porter)[0]["no"])
        nurse.shift = "n"
        self.assertEqual((weekly.next_slot(nurse, org).hour, weekly.next_slot(porter, org).hour), (21, 8))

    def test_cards_for_each_job_and_a_time_for_each_shift(self, *_):
        org = self._hospital()
        cards = _text(self._open("cards"))
        for word in ("Card time for each shift", "Night shift (UTC)", "Cards for each job"):
            self.assertIn(word, cards)
        job = _text(self._do("weekly_job", form={"job": "Pharmacist"})[0])
        for word in ("Policy points shown first", "Clinical decisions stay human", "First cards", "For this job",
                     "For all staff", plans.year(org, job="Pharmacist")[0]["title"]):
            self.assertIn(word, job)
        code = plans.by_topic(org, plans.year(org, job="Pharmacist"), "Pharmacist")[0]["code"]
        self.assertIn("weekly_job", _text(self._do("weekly_topic", topic=code, job="Pharmacist")[0]))
        self.assertIn("Choose a job", _text(self._do("weekly_job", form={"job": "Pilot"})[0]))
        _, notice = self._do("weekly_time", form={"time_d": "07:00", "time_e": "15:00", "time_n": "22:00"})
        self.assertIn("Night shift: 22:00", notice)
        self.assertEqual([t for *_x, t in programme.shifts(Organization.objects.get())], ["07:00", "15:00", "22:00"])

    def test_the_traffic_light_and_its_question_are_the_hospitals(self, *_):
        org = self._hospital()
        card = _text(self._do("card_preview", item="traffic_light")[0])
        for word in ("Names, dates of birth and record numbers", "Ward whiteboard photos", "letter about a patient"):
            self.assertIn(word, card)
        self.assertNotIn("Contracts and client work", card)
        self.assertTrue(addon_traffic.passed(org, "1"))
        self.assertFalse(addon_traffic.passed(org, "0"))

    def test_the_trial_opens_the_hospitals_two_free_points(self, *_):
        org = self._hospital("trial")
        self.assertEqual([n for n in addon_policy.ordered(org) if not addon_policy.is_locked(org, n)], [4, 5])

    def test_all_15_policy_points_open_and_tools_keep_their_limit(self, *_):
        self._hospital()
        self.assertIn("Agree &amp; keep up to date".replace("&amp;", "&"), self._do("policy_open", n=15)[0]["header"]["title"])
        self.assertIn("AI scribe", _text(self._do("policy_open", n=7)[0]))
        card, _ = self._do("policy_preview", n=7, tools_shown="1", form=self._answers(7, tools=["AI scribe", "DeepL"]))
        self.assertIn("Data allowed in AI scribe", _text(card))
        self._do("policy_approve", n=7, tools_shown="1",
                 form={**self._answers(7, tools=["AI scribe", "DeepL"]), "limit|AI scribe": "conf"})
        lines = "\n".join(addon_policy.aup_store.card(Organization.objects.get(), 7)["lines"])
        self.assertIn("Including patient data: AI scribe.", lines)
        self.assertIn("Public data only: DeepL.", lines)

    def _answers(self, n, **more):
        a = addon_policy.answers(Organization.objects.get())
        return {**{f"q|{q['id']}": a["answers"][q["id"]] for q in addon_policy.pc.questions(n, a["answers"])}, **more}

    def test_staff_read_the_points_for_their_job_first(self, *_):
        org = self._hospital()
        asha = AIDLUser.objects.get(email="asha@acme.com")
        for item in ("traffic_light", "highway_code"):
            self._do("approve", item=item)
        self.assertIn("Approved 15", addon_policy.approve_all(asha, org))
        self._do("start")
        self._home(email="ben@acme.com", sub="2")
        ben = AIDLUser.objects.get(email="ben@acme.com")
        ben.job = "Manager"  # its first point is 7
        ben.save(update_fields=["job"])
        who = {"email": "ben@acme.com", "sub": "2"}
        self._do("start_learning", **who)
        self._do("traffic_light", answer="1", **who)
        card, _ = self._do("highway_code", **who)
        self.assertIn("AI policy, point 7 of 15", _text(card))

    def test_a_companys_admin_center_stays_the_same(self, *_):
        self._admin()
        org = Organization.objects.get()
        org.plan = "basic"
        org.save(update_fields=["plan"])
        ben = self._licensed()
        team = _text(self._open("team"))
        self.assertIn("Invite everyone at the company", team)
        self.assertNotIn("no job yet", team)
        edit = _text(self._do("person_open", who=f"u:{ben.pk}")[0])
        self.assertNotIn('"job"', edit)
        self.assertNotIn('"shift"', edit)
        self.assertNotIn("Cards for each job", _text(self._open("cards")))
        self.assertNotIn("Valid licences by group", _text(self._open("progress")))
        self.assertEqual(weekly.next_slot(ben, org), None)  # nothing approved yet
        self.assertIsNone(weekly.deliver(ben, org, timezone.now() + timedelta(days=30)))
