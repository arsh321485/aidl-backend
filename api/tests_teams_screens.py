"""AIDL's pages in Teams: who may see and do what, what a learner's card shows and when, and the channel's posts."""

import json
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.html import escape
from rest_framework.test import APIClient

from . import (admin_setup, aup_store, card_approval, editions, licensing, problem_reports, programme, quick_checks,
               teams_bot, teams_channel, traffic_lights)
from . import policy_cards as pc
from .models import Acknowledgement, AIDLUser, PackageDelivery, ProblemReport
from .teams_portal import COOKIE, _session_token, _when_note
from .tests import make_org, make_user
from .tests_teams_bot import _BotCase

LEARNER = AIDLUser.Role.LEARNER
APP = "/api/teams/app/"
ADMIN_ONLY = ("admin/", "admin/traffic-light/", "admin/highway-code/", "admin/policy/", "admin/start/", "admin/cards/", "admin/admins/",
              "admin/apps/", "admin/plans/", "admin/alerts/", "admin/logo/", "admin/regulators/", "admin/policy/upload/",
              "admin/coverage.csv")
ADMIN_POSTS = ("admin/traffic-light/", "admin/highway-code/", "admin/policy/4/", "admin/policy/approve-all/",
               "admin/team/departments/", "admin/cards/times/", "admin/cards/action/", "admin/action/")


def _client(user=None, csrf=False) -> APIClient:
    client = APIClient(enforce_csrf_checks=csrf)
    if user is not None:
        client.cookies[COOKIE] = _session_token(user)
    return client


class _Case(TestCase):
    def setUp(self):
        self.org = self._org("Harbour Foods", "1")
        self.admin = make_user(self.org, full_name="Priya Shah")
        self.org.owner_user_id = str(self.admin.pk)
        self.org.save(update_fields=["owner_user_id"])
        programme.set_departments(self.org, ["Kitchen", "Office"])
        self.org.refresh_from_db()
        self.lead = make_user(self.org, role=LEARNER, full_name="Lee Lead", department="Kitchen", leads_department=True)
        self.cook = make_user(self.org, role=LEARNER, full_name="Cleo Cook", department="Kitchen")
        self.clerk = make_user(self.org, role=LEARNER, full_name="Ola Office", department="Office")
        for target, kwargs in (("api.teams_channel.dispatch_if_due", {}), ("api.card_image.png_for", {}),
                               ("api.licence_image.png_for", {}), ("api.licence_image.provisional_png", {}),
                               ("api.teams_channel.token_for", {"return_value": ""}),
                               ("api.teams_programme_views.in_background", {"side_effect": lambda f, *a, **k: f(*a, **k)}),
                               ("api.teams_portal.in_background", {"side_effect": lambda f, *a, **k: f(*a, **k)}),
                               ("api.slack_modals.in_background", {"side_effect": lambda f, *a, **k: f(*a, **k)})):
            p = patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _org(name, n, **extra):
        return make_org(name=name, **{"teams_team_id": f"team-{n}", "ms_tenant_id": f"tenant-{n}", "plan": "basic",
                                      "seats_purchased": 50, **extra})

    def _run(self):
        """Everything approved, the programme running."""
        for item in ("traffic_light", "highway_code"):
            card_approval.approve_onboarding(self.org, item, None)
        a = aup_store.answers(self.org)
        for n in pc.available(self.org)[:3]:
            pc.approve(self.org, None, n, a, deliver=False)
        admin_setup.update(self.org, flow_started=timezone.now().isoformat())
        self.org.refresh_from_db()

    def _answer_checks(self, member):
        for item in ("traffic_light", *(aup_store.point_item(n) for n in aup_store.required_points(self.org))):
            q = quick_checks._find(member, self.org, item)
            if q is not None:
                quick_checks.answer(member, self.org, item, q["ok"])

    def _licence(self, member):
        self._answer_checks(member)
        for item in ("traffic_light", "highway_code"):
            licensing.acknowledge(member, item, licensing.item_version(self.org, item))
        for n, v in aup_store.required_points(self.org).items():
            licensing.acknowledge(member, aup_store.point_item(n), v)
        AIDLUser.objects.filter(pk=member.pk).update(avatar_data="x", slack_onboarded_at=timezone.now())
        member.refresh_from_db()
        self.assertEqual(licensing.issue_licence_if_ready(member, self.org), "issued")
        member.refresh_from_db()

    def _me(self, member, query=""):
        resp = _client(member).get(f"{APP}me/{query}")
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def _act(self, member, **data):
        return _client(member).post(f"{APP}me/action/", data)


class WhoMaySeeWhatTests(_Case):
    def test_learners_and_leads_are_kept_out_of_admin_pages(self):
        for person in (self.cook, self.lead):
            for path in ADMIN_ONLY:
                self.assertEqual(_client(person).get(APP + path).status_code, 403, (person.full_name, path))
            for path in ADMIN_POSTS:
                self.assertEqual(_client(person).post(APP + path, {"sector": "hospital", "action": "approve"}).status_code,
                                 403, (person.full_name, path))
        self.assertEqual(aup_store.cards(self.org), {})
        self.assertFalse(card_approval.is_approved(self.org, "highway_code"))
        self.org.refresh_from_db()
        self.assertEqual(editions.of(self.org), "company")

    def test_a_learner_cannot_open_the_staff_pages_either(self):
        for path in ("admin/team/", "admin/progress/", "admin/progress/record.csv"):
            self.assertEqual(_client(self.cook).get(APP + path).status_code, 403, path)
        self.assertEqual(_client(self.cook).post(f"{APP}admin/team/person/", {"user_id": self.clerk.pk, "job": ""}).status_code, 403)

    def test_every_page_asks_a_visitor_to_sign_in(self):
        for path in (*ADMIN_ONLY, "admin/team/", "admin/progress/", "admin/progress/record.csv", "me/", "me/tools/", "me/report/"):
            resp = _client().get(APP + path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/api/teams/app/login/", resp["Location"])

    def test_a_lead_sees_and_changes_only_their_department(self):
        lead = _client(self.lead)
        for path in ("admin/team/", "admin/progress/", "admin/team/list/", "admin/progress/record.csv", "admin/progress/?dep=Office",
                     "admin/team/?dep=Office", f"admin/team/?edit={self.clerk.pk}"):
            page = lead.get(APP + path)
            self.assertEqual(page.status_code, 200, path)
            self.assertContains(page, "Cleo Cook", msg_prefix=path)
            self.assertNotContains(page, "Ola Office", msg_prefix=path)
        for data in ({"user_id": self.clerk.pk, "shift": "n"}, {"user_id": self.cook.pk, "department": "Office"},
                     {"user_id": self.cook.pk, "access": "lead"}):
            lead.post(f"{APP}admin/team/person/", data)
        self.clerk.refresh_from_db()
        self.cook.refresh_from_db()
        self.assertNotEqual(self.clerk.shift, "n")
        self.assertEqual((self.cook.department, self.cook.leads_department), ("Kitchen", False))
        lead.post(f"{APP}admin/team/person/", {"user_id": self.cook.pk, "shift": "n"})
        self.cook.refresh_from_db()
        self.assertEqual(self.cook.shift, "n")

    def test_a_lead_cannot_add_or_remove_people(self):
        resp = _client(self.lead).post(f"{APP}admin/team/", {"action": "remove", "user_id": self.cook.pk})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(_client(self.lead).post(f"{APP}admin/team/", {"everyone": "1"}).status_code, 403)
        self.cook.refresh_from_db()
        self.assertIsNone(self.cook.slack_left_at)

    def test_a_removed_lead_loses_access(self):
        AIDLUser.objects.filter(pk=self.lead.pk).update(slack_left_at=timezone.now())
        self.assertEqual(_client(self.lead).get(f"{APP}admin/team/").status_code, 403)

    def test_the_organization_comes_from_the_session(self):
        other = self._org("Northwind", "2")
        stranger = make_user(other, role=LEARNER, full_name="Nora North")
        report = ProblemReport.objects.create(organization_id=str(other.pk), user_id=str(stranger.pk),
                                              kind=problem_reports.KINDS(other)[0][0])
        admin = _client(self.admin)
        extra = {"organization_id": str(other.pk), "org": str(other.pk), "email": stranger.email}
        admin.post(f"{APP}admin/team/person/", {"user_id": stranger.pk, "shift": "n", **extra})
        admin.post(f"{APP}admin/progress/report/", {"report_id": report.pk, **extra})
        admin.post(f"{APP}admin/highway-code/", extra)
        for path in ("admin/team/", "admin/progress/", "admin/progress/record.csv"):
            self.assertNotContains(admin.get(APP + path, extra), "Nora North")
        stranger.refresh_from_db()
        self.assertNotEqual(stranger.shift, "n")
        self.assertEqual(len(problem_reports.open_reports(other)), 1)
        self.assertFalse(card_approval.is_approved(other, "highway_code"))
        self.assertTrue(card_approval.is_approved(self.org, "highway_code"))

    def test_every_post_needs_the_csrf_token(self):
        self._run()
        for person, paths in ((self.admin, (*ADMIN_POSTS, "admin/team/person/", "admin/progress/report/")),
                              (self.cook, ("me/action/", "me/report/"))):
            for path in paths:
                self.assertEqual(_client(person, csrf=True).post(APP + path, {}).status_code, 403, path)

    def test_admins_without_a_permission_are_refused(self):
        helper = make_user(self.org, full_name="Hana Helper", perm_approve_cards=False)
        client = _client(helper)
        self.assertEqual(client.post(f"{APP}admin/highway-code/").status_code, 403)
        self.assertEqual(client.post(f"{APP}admin/cards/times/", {"d": "11:00"}).status_code, 403)
        self.assertNotContains(client.get(f"{APP}admin/"), ">Highway Code<")

    def test_names_and_typed_text_are_escaped(self):
        bad = '<script>alert(1)</script>'
        AIDLUser.objects.filter(pk=self.cook.pk).update(full_name=bad)
        traffic_lights.save_draft(self.org, {"r": [bad], "a": [], "g": []})
        self.org.name = bad
        self.org.save(update_fields=["name"])
        self._run()
        admin = _client(self.admin)
        for path in ("admin/", "admin/traffic-light/", "admin/team/", f"admin/team/?edit={self.cook.pk}&q={bad}", "admin/progress/",
                     "admin/policy/", f"admin/?notice={bad}"):
            page = admin.get(APP + path).content.decode()
            self.assertNotIn(bad, page, path)
        self.assertIn(escape(bad), admin.get(f"{APP}admin/team/").content.decode())
        self.assertNotIn(bad, self._me(self.cook))


class SetUpTests(_Case):
    def test_the_steps_and_what_is_missing(self):
        admin = _client(self.admin)
        self.assertContains(admin.get(f"{APP}admin/"), "Welcome to AIDL, Priya")
        self.assertContains(admin.get(f"{APP}admin/start/"), "Finish these steps first")
        admin.post(f"{APP}admin/action/", {"action": "start"})
        self.org.refresh_from_db()
        self.assertFalse(admin_setup.started(self.org))

    def test_teams_does_not_ask_company_or_hospital(self):
        """The website's sign-up asks it, once (tests_signup_sector.py)."""
        admin = _client(self.admin)
        self.assertNotContains(admin.get(f"{APP}admin/"), "What kind of organization are you?")
        self.assertEqual(admin.post(f"{APP}admin/edition/", {"sector": "hospital"}).status_code, 404)

    def test_every_page_works_for_both_editions(self):
        for sector in ("company", "hospital"):
            org = self._org(f"{sector} org", sector)
            editions.set_sector(org, sector)
            admin = make_user(org, full_name="Ada Admin")
            org.owner_user_id = str(admin.pk)
            org.save(update_fields=["owner_user_id"])
            for path in ("", "traffic-light/", "highway-code/", "policy/", "team/", "start/", "cards/", "progress/", "admins/", "apps/",
                         "alerts/", "logo/", "policy/upload/", "policy/?company=1"):
                resp = _client(admin).get(f"{APP}admin/{path}")
                self.assertEqual(resp.status_code, 200, (sector, path))
                self.assertNotContains(resp, "in Slack")
            for n in pc.topics(org):
                self.assertEqual(_client(admin).get(f"{APP}admin/policy/{n}/").status_code, 200, (sector, n))

    def test_own_data_types_are_for_paid_plans(self):
        admin = _client(self.admin)
        self.assertContains(admin.get(f"{APP}admin/traffic-light/"), "Add your own data types")
        admin.post(f"{APP}admin/traffic-light/", {"lights": "1", "r": ["Secret recipes", ""], "action": "approve"})
        self.org.refresh_from_db()
        self.assertEqual(traffic_lights.own(self.org)["r"], ["Secret recipes"])
        trial = self._org("Trial Co", "3", plan="trial", seats_purchased=0)
        client = _client(make_user(trial))
        self.assertNotContains(client.get(f"{APP}admin/traffic-light/"), "Add your own data types")
        client.post(f"{APP}admin/traffic-light/", {"lights": "1", "r": ["Secret recipes"], "action": "approve"})
        trial.refresh_from_db()
        self.assertFalse(any(traffic_lights.own(trial).values()))
        self.assertTrue(card_approval.is_approved(trial, "traffic_light"))

    def test_changing_a_rule_and_approving(self):
        n = pc.topics(self.org)[0]
        url, admin = f"{APP}admin/policy/{n}/", _client(self.admin)
        rule = next(r for r in pc.rules(self.org, n) if r["type"] == "single")
        self.assertContains(admin.get(f"{url}?edit={rule['id']}"), 'name="choice"')
        other = next(o["id"] for o in rule["q"]["options"] if not o.get("rec") and not o["id"].endswith(".x"))
        admin.post(url, {"action": "save", "qid": rule["id"], "choice": other})
        self.org.refresh_from_db()
        self.assertEqual(aup_store.answers(self.org)["answers"][rule["id"]], other)
        self.assertEqual(pc.state(self.org, n), "new")
        admin.post(url, {"action": "approve"})
        self.org.refresh_from_db()
        self.assertEqual(pc.state(self.org, n), "sent")
        admin.post(url, {"action": "reset", "qid": rule["id"]})
        self.org.refresh_from_db()
        self.assertEqual(pc.state(self.org, n), "edited")
        self.assertContains(admin.get(url), "Send the new version")

    def test_only_the_admin_sees_the_notes_and_unknown_answers_are_ignored(self):
        self.assertTrue(any("Only you see this." in _client(self.admin).get(f"{APP}admin/policy/{n}/").content.decode()
                            for n in pc.topics(self.org)))
        n = pc.topics(self.org)[0]
        before = aup_store.answers(self.org)["answers"]
        _client(self.admin).post(f"{APP}admin/policy/{n}/", {"action": "save", "qid": "nope", "choice": "x"})
        self.org.refresh_from_db()
        self.assertEqual(aup_store.answers(self.org)["answers"], before)

    def test_a_paid_topic_cannot_be_approved_on_the_trial(self):
        trial = self._org("Trial Co", "3", plan="trial", seats_purchased=0)
        client = _client(make_user(trial))
        locked = next(n for n in pc.ordered(trial) if pc.is_locked(trial, n))
        self.assertContains(client.get(f"{APP}admin/policy/{locked}/"), "This one comes with Basic or Advanced.")
        client.post(f"{APP}admin/policy/{locked}/", {"action": "approve"})
        client.post(f"{APP}admin/policy/approve-all/")
        trial.refresh_from_db()
        self.assertEqual(sorted(aup_store.cards(trial)), sorted(pc.free_topics(trial)))

    def test_the_note_after_approving_says_it_or_them(self):
        self.assertEqual(_when_note(self.org, "", 1), " Your team gets it when you start the programme.")
        page = _client(self.admin).post(f"{APP}admin/policy/approve-all/", follow=True)
        self.assertContains(page, "Your team gets them when you start the programme.")
        admin_setup.update(self.org, flow_started=timezone.now().isoformat())
        self.org.refresh_from_db()
        self.assertEqual(_when_note(self.org, "", 1), " It's in your Teams channel.")
        self.assertEqual(_when_note(self.org, "", 2), " They're in your Teams channel.")
        self.assertIn(" They go out ", _when_note(self.org, "2027-01-04", 2))

    def test_a_trial_can_go_from_set_up_to_start(self):
        trial = self._org("Trial Co", "3", plan="trial", seats_purchased=0)
        client = _client(make_user(trial))
        make_user(trial, role=LEARNER, full_name="Tim Trial")
        client.post(f"{APP}admin/traffic-light/", {"action": "approve"})
        client.post(f"{APP}admin/highway-code/")
        client.post(f"{APP}admin/policy/approve-all/")
        self.assertContains(client.get(f"{APP}admin/start/"), "Start the programme")
        client.post(f"{APP}admin/action/", {"action": "start"})
        trial.refresh_from_db()
        self.assertTrue(admin_setup.started(trial))

    def test_job_department_and_card_times(self):
        editions.set_sector(self.org, "hospital")
        self.org.refresh_from_db()
        job = editions.jobs(self.org)[0][0]
        admin = _client(self.admin)
        admin.post(f"{APP}admin/team/person/", {"user_id": self.clerk.pk, "job": job, "department": "Kitchen", "access": "lead"})
        self.clerk.refresh_from_db()
        self.assertEqual((self.clerk.job, programme.leads(self.clerk)), (job, "Kitchen"))
        key = programme.shifts(self.org)[0][0]
        admin.post(f"{APP}admin/cards/times/", {key: "11:30"})
        self.org.refresh_from_db()
        self.assertEqual(programme.shifts(self.org)[0][2], "11:30")
        self.assertContains(admin.get(f"{APP}admin/cards/?job={job}"), "Each job gets its own cards")

    def test_approving_one_topic_of_awareness_cards(self):
        admin = _client(self.admin)
        topic = admin.get(f"{APP}admin/cards/").context["topics"][0]
        admin.post(f"{APP}admin/cards/action/", {"action": "approve_topic", "topic": topic["code"]})
        after = admin.get(f"{APP}admin/cards/").context
        self.assertEqual(after["topics"][0]["waiting"], 0)
        self.assertGreater(after["waiting"], 0)


class LearnerTests(_Case):
    def setUp(self):
        super().setUp()
        self._run()

    def test_welcome_then_the_avatar_or_the_rules_first(self):
        self.assertIn("Create my licence", self._me(self.cook))
        self._act(self.cook, action="start")
        self.assertIn("Create your licence", self._me(self.cook))
        self._act(self.cook, action="later")
        self.assertIn("Traffic Light Check", self._me(self.cook))
        AIDLUser.objects.filter(pk=self.cook.pk).update(avatar_data="x")
        self.assertIn("This is your provisional licence, Cleo.", self._me(self.cook))

    def test_the_next_card_shows_the_companys_own_time(self):
        self._licence(self.cook)
        PackageDelivery.objects.filter(user_id=str(self.cook.pk)).delete()
        for minutes in (330, 180, -300):  # India, Bahrain, New York: always 10:00 on Monday 4 January there
            admin_setup.update(self.org, tz_offset_min=minutes)
            PackageDelivery.objects.filter(user_id=str(self.cook.pk)).delete()
            PackageDelivery.objects.create(
                organization_id=str(self.org.pk), user_id=str(self.cook.pk), card_no="003", post_order=1,
                status=PackageDelivery.Status.SCHEDULED,
                post_at=datetime(2100, 1, 4, 10, tzinfo=dt_timezone.utc) - timedelta(minutes=minutes))
            with patch("api.teams_portal._awareness_waiting", return_value=[]):
                self.assertIn("arrives on Monday 4 January at 10:00.", self._me(self.cook))

    def test_the_answer_is_never_in_the_page_before_it_is_chosen(self):
        self._act(self.cook, action="later")
        q = quick_checks._find(self.cook, self.org, "traffic_light")
        self.assertIsNotNone(q)
        page = self._me(self.cook)
        self.assertIn(escape(q["question"]), page)
        self.assertIn("Choose an answer to continue.", page)
        self.assertNotIn(escape(q["why"]), page)
        self.assertNotIn('value="traffic_light"><input type="hidden" name="version"', page)
        buttons = [b.split(">")[0] for b in page.split('<button class="qa')[1:]]
        self.assertEqual(len(buttons), len(q["options"]))
        self.assertEqual(len({b.split('value="')[0] for b in buttons}), 1)  # nothing tells the right one apart
        self._act(self.cook, action="traffic_light", version=licensing.item_version(self.org, "traffic_light"))
        self.assertFalse(Acknowledgement.objects.filter(user_id=str(self.cook.pk), item="traffic_light").exists())
        wrong = next(i for i in range(len(q["options"])) if i != q["ok"])
        self._act(self.cook, action="check", item="traffic_light", choice=wrong)
        page = self._me(self.cook)
        self.assertIn("Not that one.", page)
        self.assertNotIn(">Got it</button>", page)
        self._act(self.cook, action="check", item="traffic_light", choice=q["ok"])
        page = self._me(self.cook)
        self.assertIn("Correct.", page)
        self.assertIn(">Got it</button>", page)
        self._act(self.cook, action="traffic_light", version=licensing.item_version(self.org, "traffic_light"))
        self.assertIn("The Highway Code", self._me(self.cook))

    def test_a_policy_card_needs_its_quick_check_and_the_current_version(self):
        pc.approve_recommended(self.org, None)
        self.org.refresh_from_db()
        n, v = next((n, v) for n, v in aup_store.required_points(self.org).items()
                    if quick_checks._find(self.cook, self.org, aup_store.point_item(n)))
        item = aup_store.point_item(n)
        self._act(self.cook, action="agree", n=n, version=v)
        self.assertFalse(Acknowledgement.objects.filter(user_id=str(self.cook.pk), item=item).exists())
        self._answer_checks(self.cook)
        self.cook.refresh_from_db()
        self.assertIn("updated", self._act(self.cook, action="agree", n=n, version="P0-old")["Location"])
        self._act(self.cook, action="agree", n=n, version=v)
        self.assertTrue(Acknowledgement.objects.filter(user_id=str(self.cook.pk), item=item).exists())

    @override_settings(LICENCE_HOLD_FROM="2020-01-01")
    def test_on_hold_after_a_change_and_valid_again(self):
        self._licence(self.cook)
        self.assertIn("road-ready", self._me(self.cook))
        n = pc.available(self.org)[0]
        a = aup_store.answers(self.org)
        rule = next(r for r in pc.rules(self.org, n, a) if r["type"] == "single")
        a["answers"][rule["id"]] = next(o["id"] for o in rule["q"]["options"] if not o.get("rec") and not o["id"].endswith(".x"))
        pc.approve(self.org, None, n, a, deliver=False)
        self.org.refresh_from_db()
        page = self._me(self.cook)
        self.assertIn("Your licence is on hold", page)
        self.assertIn("What changed", page)
        self.assertNotIn("road-ready", page)
        self.assertContains(_client(self.admin).get(f"{APP}admin/progress/"), "Licence on hold")
        self._answer_checks(self.cook)
        resp = self._act(self.cook, action="agree", n=n, version=aup_store.required_points(self.org)[n])
        self.assertIn("valid%20again", resp["Location"])
        self.assertIn("road-ready", self._me(self.cook))

    def test_reporting_a_problem_reaches_only_the_right_people(self):
        kind = problem_reports.KINDS(self.org)[0][0]
        self.assertContains(_client(self.clerk).post(f"{APP}me/report/", {"kind": kind}), "Reported")
        _client(self.clerk).post(f"{APP}me/report/", {"kind": "made-up"})
        self.assertEqual(ProblemReport.objects.count(), 1)
        self.assertContains(_client(self.admin).get(f"{APP}admin/progress/"), "Mark as dealt with")
        self.assertNotContains(_client(self.lead).get(f"{APP}admin/progress/"), "Mark as dealt with")
        row = ProblemReport.objects.get()
        _client(self.lead).post(f"{APP}admin/progress/report/", {"report_id": row.pk})
        self.assertEqual(len(problem_reports.open_reports(self.org)), 1)
        _client(self.admin).post(f"{APP}admin/progress/report/", {"report_id": row.pk})
        self.assertEqual(problem_reports.open_reports(self.org), [])

    def test_tools_page_and_admins(self):
        self.assertContains(_client(self.cook).get(f"{APP}me/tools/"), "Approved tools")
        self.assertContains(_client(self.admin).get(f"{APP}me/report/"), "This card is for your team members")


class ChannelTests(_Case):
    def setUp(self):
        super().setUp()
        self.posts = []

        def post(org, title, text="", **kw):
            self.posts.append((title, text, kw))
            return {"ok": True, "message_id": str(len(self.posts))}

        p = patch("api.teams_channel.post", side_effect=post)
        p.start()
        self.addCleanup(p.stop)
        self._run()

    def _titles(self):
        return [t for t, _x, _k in self.posts]

    def test_start_posts_the_welcome_only_and_later_cards_get_their_own_post(self):
        teams_channel.start_programme(self.org)
        self.org.refresh_from_db()
        teams_channel.announce_policy(self.org, sorted(aup_store.cards(self.org)))
        self.assertEqual(len(self.posts), 1)
        n = pc.available(self.org)[3]
        pc.approve(self.org, None, n, aup_store.answers(self.org), deliver=False)
        self.org.refresh_from_db()
        for _ in range(2):
            teams_channel.announce_policy(self.org, sorted(aup_store.cards(self.org)))
        self.assertEqual(self._titles()[1:], [f"Policy card: {pc.short(self.org, n)}"])

    @override_settings(LICENCE_HOLD_FROM="2020-01-01")
    def test_a_new_traffic_light_is_posted_once_and_holders_are_told(self):
        self._licence(self.cook)
        self.assertEqual(teams_channel.announce_traffic_light(self.org), 0)
        traffic_lights.save_draft(self.org, {"r": ["Secret recipes"], "a": [], "g": []})
        traffic_lights.approve(self.org, self.admin)
        self.org.refresh_from_db()
        with patch("api.teams_channel.email") as email:
            for _ in range(2):
                teams_channel.announce_traffic_light(self.org)
        self.assertEqual(self._titles().count("Traffic Light Check: new version"), 1)
        self.assertEqual([c.args[0].pk for c in email.call_args_list], [self.cook.pk])

    def test_a_hospitals_awareness_cards_are_one_post(self):
        self.org.sector = "hospital"
        self.org.save(update_fields=["sector"])
        for member, no in ((self.cook, "001"), (self.clerk, "002")):
            PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(member.pk), package="basic", card_no=no,
                                           post_order=1, post_at=timezone.now() - timedelta(hours=1))
        with patch("api.plans.card_by_no", side_effect=lambda no: {"no": no, "title": f"Card {no}", "hook": ""}):
            self.assertEqual(teams_channel.deliver_due(self.org), 2)
        self.assertEqual(self._titles(), ["Your next AI awareness card is here"])
        self.assertEqual({m.pk for m in self.posts[0][2]["mention"]}, {self.cook.pk, self.clerk.pk})


class BotQuickCheckTests(_BotCase):
    def setUp(self):
        super().setUp()
        self.chat(self.a)
        self.start_programme()

    def test_the_answers_are_buttons_and_the_right_one_opens_got_it(self):
        self.press(self.a, "later")
        q = quick_checks._find(self.a, self.org, "traffic_light")
        card = self.sent_to(self.a)[-1]["attachments"][0]["content"]
        self.assertEqual([x["title"] for x in card["actions"]], list(q["options"]))
        self.assertNotIn(q["why"], json.dumps(card, ensure_ascii=False))
        out = self.press(self.a, "onboard", item="traffic_light", version="v1")  # skipping the question
        self.assertFalse(Acknowledgement.objects.filter(user_id=str(self.a.pk), item="traffic_light").exists())
        self.assertEqual(len(out["value"]["actions"]), len(q["options"]))
        wrong = next(i for i in range(len(q["options"])) if i != q["ok"])
        out = self.press(self.a, "check", item="traffic_light", choice=wrong)
        self.assertIn("Not that one.", json.dumps(out))
        out = self.press(self.a, "check", item="traffic_light", choice=q["ok"])
        self.assertEqual([x["verb"] for x in out["value"]["actions"]], ["onboard"])

    @override_settings(LICENCE_HOLD_FROM="2020-01-01")
    def test_someone_on_hold_gets_the_new_card_and_is_told_when_valid_again(self):
        self.begin(self.a)
        for item in ("traffic_light", "highway_code"):
            self.press(self.a, "onboard", item=item)
        for n, v in aup_store.required_points(self.org).items():
            self.press(self.a, "agree", n=n, version=v)
        self.a.refresh_from_db()
        self.assertTrue(self.a.licence_issued)
        AIDLUser.objects.filter(pk=self.a.pk).update(avatar_data="iVBORw0KGgo=")
        n = sorted(aup_store.required_points(self.org))[0]
        aup_store.save_card(self.org, n, "Card", ["A new rule"])
        self.org.refresh_from_db()
        teams_channel.announce_policy(self.org, [n])
        self.assertIn(f"Policy card: {pc.short(self.org, n)}", self.titles(self.a)[-1])
        self.assertTrue(teams_bot.conversation_for(self.a))
        out = self.press(self.a, "agree", n=n, version=aup_store.required_points(self.org)[n])
        self.assertIn("valid again", json.dumps(out))
