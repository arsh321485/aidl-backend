"""Google Workspace: sign-in and the Gmail flow, with Google faked (emails go to mail.outbox).

    python manage.py test integrations.google_workspace
"""

from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core import mail as outbox
from django.test import TestCase, override_settings

from api.microsoft_auth import create_oauth_state
from api.models import AIDLUser, Organization
from integrations.google_classroom.models import GoogleWorkspace as ClassroomDomain

from . import links
from .google_auth import GoogleProfile
from .models import WorkspaceDomain, WorkspaceMember
from .views import JOIN, MODE

GMAIL = "https://mail.google.com/mail/u/?authuser="


def person(sub="1", email="asha@acme.com", hd="acme.com", verified=True):
    return GoogleProfile(sub=sub, email=email, email_verified=verified, hd=hd, first_name="Asha", last_name="Rao",
                         full_name="Asha Rao", picture="")


@override_settings(BACKEND_URL="http://backend.test")
@mock.patch("integrations.google_workspace.google_auth.configured", return_value=True)
@mock.patch("api.card_image.warm")  # don't draw card images in the background
class GoogleWorkspaceTests(TestCase):

    def _callback(self, who, payload=MODE):
        state = create_oauth_state("organization", payload=payload)
        with mock.patch("integrations.google_workspace.google_auth.profile_from_code", return_value=who):
            return self.client.get("/api/google-workspace/callback/", {"state": state, "code": "abc"})

    def _start(self):
        """The admin (signed in) approves both starter cards and starts."""
        for item in ("traffic_light", "highway_code"):
            self.client.post("/api/google-workspace/setup/", {"action": "approve", "item": item})
        return self.client.post("/api/google-workspace/setup/", {"action": "start"}, follow=True)

    def _subjects(self, to):
        return [m.subject for m in outbox.outbox if m.to == [to]]

    # ---------- sign-in ----------

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False)  # as in production: only AIDL's own sites
    def test_status_says_whether_this_browser_is_signed_in(self, *_):
        origin = "https://www.aidrivinglicence.ai"
        resp = self.client.get("/api/google-workspace/status/", HTTP_ORIGIN=origin)
        self.assertEqual(resp.json(), {"signed_in": False})
        self._callback(person())  # signs up: the session cookie is set
        resp = self.client.get("/api/google-workspace/status/", HTTP_ORIGIN=origin)
        self.assertEqual(resp.json(), {"signed_in": True})  # a yes / no only, nothing about who
        self.assertEqual(resp["Access-Control-Allow-Origin"], origin)
        self.assertEqual(resp["Access-Control-Allow-Credentials"], "true")
        other = self.client.get("/api/google-workspace/status/", HTTP_ORIGIN="https://evil.example")
        self.assertNotIn("Access-Control-Allow-Credentials", other)


    def test_workspace_and_classroom_are_separate_companies(self, *_):
        # acme.com already uses AIDL through Google Classroom (Asha is its admin there) ...
        school = Organization.objects.create(name="Acme school", slug="acme-school")
        ClassroomDomain.objects.create(key="domain:acme.com", name="acme.com", domain="acme.com",
                                       organization_id=str(school.pk))
        classroom = AIDLUser.objects.create(microsoft_id="google:1", email="asha@acme.com", full_name="Asha",
                                            role="admin", organization_id=str(school.pk), provider="google_classroom",
                                            enroll_as="organization", is_active=True)
        # ... Workspace still starts its own company, with Asha as a new, separate AIDL person
        self._callback(person())
        mine = AIDLUser.objects.get(microsoft_id="gworkspace:1")
        self.assertNotEqual(mine.pk, classroom.pk)
        self.assertNotEqual(mine.organization_id, str(school.pk))
        self.assertEqual(mine.role, "admin")
        self.assertEqual(WorkspaceDomain.objects.get(domain="acme.com").organization_id, mine.organization_id)
        classroom.refresh_from_db()
        self.assertEqual((classroom.organization_id, classroom.role), (str(school.pk), "admin"))
        self.assertEqual(ClassroomDomain.objects.get(key="domain:acme.com").organization_id, str(school.pk))

    def test_a_website_account_inside_a_classroom_company_is_not_reused(self, *_):
        school = Organization.objects.create(name="Acme school", slug="acme-school", plan="enterprise")
        ClassroomDomain.objects.create(key="domain:acme.com", name="acme.com", domain="acme.com",
                                       organization_id=str(school.pk))
        site = AIDLUser.objects.create(microsoft_id="local:asha", email="asha@acme.com", full_name="Asha", role="admin",
                                       organization_id=str(school.pk), provider="website",
                                       enroll_as="organization", is_active=True)
        self._callback(person())
        mine = AIDLUser.objects.get(microsoft_id="gworkspace:1")
        self.assertNotEqual(mine.pk, site.pk)
        self.assertNotEqual(mine.organization_id, str(school.pk))  # a new Workspace company
        self.assertEqual(WorkspaceDomain.objects.get(domain="acme.com").organization_id, mine.organization_id)
        self.assertEqual(ClassroomDomain.objects.get(key="domain:acme.com").organization_id, str(school.pk))

    def test_split_migration_gives_workspace_a_fresh_start_on_a_shared_domain(self, *_):
        from importlib import import_module

        from django.apps import apps

        from api.models import Acknowledgement
        from integrations.google_classroom.models import AidlClass

        split = import_module("integrations.google_workspace.migrations.0005_split_from_classroom").split
        shared = Organization.objects.create(name="aidl.test", slug="aidl-test",  # used by both, before the split
                                             plan="enterprise")
        AidlClass.objects.create(organization_id=str(shared.pk))
        ClassroomDomain.objects.create(key="domain:aidl.test", name="aidl.test", domain="aidl.test",
                                       organization_id=str(shared.pk))
        ben = AIDLUser.objects.create(microsoft_id="google:2", email="ben@aidl.test", full_name="Ben", role="learner",
                                      organization_id=str(shared.pk), provider="google_workspace",
                                      enroll_as="organization", licence_issued=True, is_active=True)
        Acknowledgement.objects.create(organization_id=str(shared.pk), user_id=str(ben.pk), item="highway_code",
                                       version="1")
        WorkspaceMember.objects.create(user_id=str(ben.pk), organization_id=str(shared.pk))
        own = Organization.objects.create(name="solo.test", slug="solo-test")  # Workspace only
        ClassroomDomain.objects.create(key="domain:solo.test", name="solo.test", domain="solo.test",
                                       organization_id=str(own.pk))

        split(apps, None)

        ben.refresh_from_db()
        self.assertEqual((ben.microsoft_id, ben.organization_id, ben.licence_issued), ("gworkspace:2", "", False))
        self.assertFalse(Acknowledgement.objects.filter(user_id=str(ben.pk)).exists())
        self.assertFalse(WorkspaceMember.objects.exists())
        self.assertTrue(ClassroomDomain.objects.filter(key="domain:aidl.test").exists())  # Classroom keeps its own
        self.assertFalse(ClassroomDomain.objects.filter(key="domain:solo.test").exists())  # moved to Workspace
        self.assertEqual(WorkspaceDomain.objects.get(domain="solo.test").organization_id, str(own.pk))

        # aidl.test has no Workspace company yet: the Gmail panel still sends people to sign up ...
        self.assertIsNone(__import__("integrations.google_workspace.accounts", fromlist=["x"])
                          .organization_for_domain("aidl.test"))
        # ... and whoever signs up first becomes the admin of a NEW company, on the shared company's plan
        self._callback(person(sub="9", email="sir@aidl.test", hd="aidl.test"))
        boss = AIDLUser.objects.get(microsoft_id="gworkspace:9")
        org = Organization.objects.get(pk=boss.organization_id)
        self.assertNotEqual(org.pk, shared.pk)
        self.assertEqual((boss.role, org.owner_user_id, org.plan), ("admin", str(boss.pk), "enterprise"))
        self.assertEqual(WorkspaceDomain.objects.get(domain="aidl.test").start_plan, "")

    def test_split_runs_once_on_first_request_where_migrate_did_not_run(self, *_):
        from . import split

        WorkspaceDomain.objects.filter(domain=split.SPLIT_DONE).delete()  # as if migration 0005 never ran
        shared = Organization.objects.create(name="aidl.test", slug="aidl-test", plan="enterprise")
        ClassroomDomain.objects.create(key="domain:aidl.test", name="aidl.test", domain="aidl.test",
                                       organization_id=str(shared.pk))
        AIDLUser.objects.create(microsoft_id="google:5", email="boss@aidl.test", full_name="Boss", role="admin",
                                organization_id=str(shared.pk), provider="google_classroom",
                                enroll_as="organization", is_active=True)
        WorkspaceMember.objects.create(user_id="someone", organization_id=str(shared.pk))
        with mock.patch.object(split, "_done", False):
            self._callback(person(sub="5", email="boss@aidl.test", hd="aidl.test"))
            self.assertTrue(WorkspaceDomain.objects.filter(domain=split.SPLIT_DONE).exists())
            self.assertFalse(WorkspaceMember.objects.filter(organization_id=str(shared.pk)).exists())
            boss = AIDLUser.objects.get(microsoft_id="gworkspace:5")
            org = Organization.objects.get(pk=boss.organization_id)
            self.assertEqual((boss.role, org.plan), ("admin", "enterprise"))
            self.assertNotEqual(org.pk, shared.pk)
            # never again: a later split would find nothing, but it isn't even tried
            with mock.patch.object(split._migration, "split") as again:
                split._done = False
                split.ensure()
            again.assert_not_called()

    @mock.patch.dict("os.environ", {"GOOGLE_WORKSPACE_REDIRECT_URI": ""})  # a local .env may set it
    def test_login_gives_googles_url_with_our_callback(self, *_):
        with mock.patch("integrations.google_classroom.google_oauth.client_id", return_value="cid"):
            data = self.client.get("/api/google-workspace/login/").json()
        self.assertEqual(data["mode"], "google_workspace")
        q = {k: v[0] for k, v in parse_qs(urlparse(data["auth_url"]).query).items()}
        self.assertEqual(q["redirect_uri"], "http://backend.test/api/google-workspace/callback/")
        self.assertEqual(q["scope"], "openid email profile")

    @override_settings(FRONTEND_URL="https://site.test")
    def test_first_person_of_a_domain_is_owner_admin_and_gets_the_admin_center_email(self, *_):
        resp = self._callback(person())
        self.assertTrue(resp["Location"].startswith("https://site.test/avatar?token="))  # avatar first, like Slack
        self.assertEqual(self._subjects("asha@acme.com"), ["AIDL Admin Center · acme.com"])
        self.assertIn("/api/google-workspace/go/?t=", outbox.outbox[0].alternatives[0][0])
        user = AIDLUser.objects.get(email="asha@acme.com")
        org = Organization.objects.get(pk=user.organization_id)
        self.assertEqual((org.name, org.owner_user_id, user.provider), ("acme.com", str(user.pk), "google_workspace"))
        self.assertEqual(WorkspaceDomain.objects.get(domain="acme.com").organization_id, str(org.pk))
        page = self.client.get("/api/google-workspace/")  # the cookie opens the admin page
        self.assertContains(page, "you're an AIDL admin")
        self.assertContains(page, "Send invites")

    def test_colleague_joins_the_same_org_as_learner(self, *_):
        self._callback(person())
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        ben = AIDLUser.objects.get(email="ben@acme.com")
        asha = AIDLUser.objects.get(email="asha@acme.com")
        self.assertEqual((ben.role, ben.organization_id), ("learner", asha.organization_id))
        self.assertEqual(Organization.objects.count(), 1)

    def test_personal_gmail_is_refused(self, *_):
        resp = self._callback(person(email="me@gmail.com", hd=""))
        self.assertContains(resp, "work Google Workspace account", status_code=400)
        self.assertContains(resp, "Try again with Google", status_code=400)
        self.assertFalse(AIDLUser.objects.exists())

    def test_expired_state_is_refused(self, *_):
        resp = self.client.get("/api/google-workspace/callback/", {"state": "nope", "code": "abc"})
        self.assertContains(resp, "sign-in session expired", status_code=400)

    def test_slack_admin_keeps_their_org_and_links_the_domain(self, *_):
        org = Organization.objects.create(name="Acme", slug="acme")
        AIDLUser.objects.create(email="asha@acme.com", full_name="Asha", role="admin", organization_id=str(org.pk),
                                organization_name="Acme", enroll_as="organization", provider="slack", is_active=True)
        self._callback(person())
        self.assertEqual(WorkspaceDomain.objects.get(domain="acme.com").organization_id, str(org.pk))
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self.assertEqual(AIDLUser.objects.get(email="ben@acme.com").organization_id, str(org.pk))
        self.assertEqual(Organization.objects.count(), 1)

    def test_home_without_cookie_goes_to_google(self, *_):
        resp = self.client.get("/api/google-workspace/")
        self.assertEqual(resp["Location"], "/api/google-workspace/join/")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_without_a_mail_service_the_aidl_page_opens(self, *_):
        self._callback(person())
        AIDLUser.objects.filter(email="asha@acme.com").update(avatar_data="png")
        resp = self._callback(person())
        self.assertEqual(resp["Location"], "/api/google-workspace/")

    @mock.patch.dict("os.environ", {"GOOGLE_ADDON_SERVICE_ACCOUNT": "addon@test.iam.gserviceaccount.com"})
    @override_settings(FRONTEND_URL="https://site.test")
    def test_admin_picks_an_avatar_first_then_goes_back_to_gmail(self, *_):
        from urllib.parse import parse_qs, urlparse

        resp = self._callback(person())
        token = parse_qs(urlparse(resp["Location"]).query)["token"][0]
        info = self.client.get("/api/avatar/", {"token": token}).json()
        self.assertFalse(info["has_avatar"])
        self.assertEqual(info["return_url"], GMAIL + "asha@acme.com")  # "Back to Gmail" opens the Admin Center
        AIDLUser.objects.filter(email="asha@acme.com").update(avatar_data="png")
        self.assertEqual(self._callback(person())["Location"], GMAIL + "asha@acme.com")  # once picked, straight in

    def test_a_team_member_is_not_sent_to_the_avatar_page_at_sign_in(self, *_):
        self._callback(person())
        resp = self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self.assertNotIn("/avatar", resp["Location"])

    # ---------- the admin ----------

    def test_learner_waits_until_admin_starts(self, *_):
        self._callback(person())
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        page = self.client.get("/api/google-workspace/")
        self.assertContains(page, "Nothing to do yet")
        self.assertNotContains(page, "teacher")
        self.client.post("/api/google-workspace/setup/", {"action": "start"})  # learners can't press admin buttons
        from api import admin_setup

        self.assertFalse(admin_setup.started(Organization.objects.get()))

    def test_start_tells_the_admin_and_welcomes_people_who_already_joined(self, *_):
        self._callback(person())
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self.assertEqual(self._subjects("ben@acme.com"), [])  # nothing until the programme starts
        self._callback(person())  # the admin again
        resp = self._start()
        self.assertContains(resp, "The programme has started")
        self.assertIn("🚀 AIDL is running at acme.com", self._subjects("asha@acme.com"))
        self.assertEqual(self._subjects("ben@acme.com"), ["👋 Welcome to your AI Driving Licence"])

    def test_admin_invites_colleagues_of_the_same_domain_only(self, *_):
        self._callback(person())
        resp = self.client.post("/api/google-workspace/invite/",
                                {"emails": "ben@acme.com, carla@ACME.com\nspy@other.com, nonsense, ben@acme.com"},
                                follow=True)
        self.assertContains(resp, "Invited 2 colleagues")
        self.assertContains(resp, "Skipped 2")
        self.assertEqual(len(self._subjects("ben@acme.com")), 1)
        self.assertEqual(len(self._subjects("carla@acme.com")), 1)
        self.assertEqual(self._subjects("spy@other.com"), [])
        self.assertIn("/api/google-workspace/join/", outbox.outbox[-1].body)

    def test_admin_can_add_exact_people_from_outside_the_domain(self, *_):
        from . import ops

        self._callback(person())
        asha = AIDLUser.objects.get(email="asha@acme.com")
        org = Organization.objects.get(pk=asha.organization_id)
        # the normal box stays same-domain only, and points to the outside option
        self.assertIn("Use “Someone outside”", ops.invite(asha, org, "sam@contractor.com"))
        self.assertEqual(self._subjects("sam@contractor.com"), [])

        notice = ops.invite(asha, org, "sam@contractor.com, me.personal@gmail.com", outside=True)
        self.assertIn("Invited 2 people", notice)
        invite = outbox.outbox[-2]
        self.assertEqual(invite.to, ["sam@contractor.com"])
        self.assertIn("Join with Google", invite.alternatives[0][0])  # a button: no AIDL panel for them
        self.assertNotIn("AIDL icon", invite.alternatives[0][0])

        # each invited address joins Asha's company as a learner, personal Gmail included
        self._callback(person(sub="5", email="sam@contractor.com", hd="contractor.com"), payload=JOIN)
        self._callback(person(sub="6", email="me.personal@gmail.com", hd=""), payload=JOIN)
        for email in ("sam@contractor.com", "me.personal@gmail.com"):
            u = AIDLUser.objects.get(email=email)
            self.assertEqual((u.role, u.organization_id), ("learner", str(org.pk)))
        # ... but their domain isn't linked: a colleague of Sam's who wasn't invited starts their own company
        self.assertFalse(WorkspaceDomain.objects.filter(domain="contractor.com").exists())
        self._callback(person(sub="7", email="tom@contractor.com", hd="contractor.com"), payload=JOIN)
        self.assertNotEqual(AIDLUser.objects.get(email="tom@contractor.com").organization_id, str(org.pk))
        # and an uninvited personal Gmail is still refused
        resp = self._callback(person(sub="8", email="stranger@gmail.com", hd=""), payload=JOIN)
        self.assertContains(resp, "work Google Workspace account", status_code=400)

    def test_outside_invite_skips_people_already_in_another_company(self, *_):
        from . import ops

        self._callback(person(sub="9", email="zoe@other.com", hd="other.com"))  # Zoe's own company
        self._callback(person())
        asha = AIDLUser.objects.get(email="asha@acme.com")
        notice = ops.invite(asha, Organization.objects.get(pk=asha.organization_id), "zoe@other.com", outside=True)
        self.assertIn("already in another company", notice)
        self.assertEqual(self._subjects("zoe@other.com"), ["AIDL Admin Center · other.com"])  # no invite

    def test_one_step_at_a_time_the_policy_comes_last(self, *_):
        from .ops import one_step

        for stage in ("traffic_light", "highway_code"):
            ctx = one_step({"stage": stage, "policy": [{"n": 1}], "traffic": "t.png"})
            self.assertEqual((ctx["policy"], ctx["traffic"]), ([], "t.png"))
        self.assertEqual(one_step({"stage": "policy", "policy": [{"n": 1}]})["policy"], [{"n": 1}])

    def test_learners_cant_invite(self, *_):
        self._callback(person())
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self.client.post("/api/google-workspace/invite/", {"emails": "carla@acme.com"})
        self.assertEqual(self._subjects("carla@acme.com"), [])

    # ---------- employees: the Gmail flow ----------

    @mock.patch.dict("os.environ", {"GOOGLE_ADDON_SERVICE_ACCOUNT": "addon@test.iam.gserviceaccount.com"})
    def test_whole_journey_arrives_by_email_one_step_at_a_time(self, *_):
        self._callback(person())
        self._start()
        resp = self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)  # cookie = Ben now
        self.assertEqual(resp["Location"], GMAIL + "ben@acme.com")
        self.assertEqual(self._subjects("ben@acme.com"), ["👋 Welcome to your AI Driving Licence"])
        ben = AIDLUser.objects.get(email="ben@acme.com")

        resp = self.client.post("/api/google-workspace/action/", {"action": "start"}, follow=True)
        self.assertContains(resp, "Your next step is in your Gmail")
        self.assertEqual(self._subjects("ben@acme.com")[-1], "🚦 Your Traffic Light Check")
        self.client.post("/api/google-workspace/action/", {"action": "traffic_light"})
        self.assertEqual(self._subjects("ben@acme.com")[-1], "📖 Your Highway Code")
        self.client.post("/api/google-workspace/action/", {"action": "highway_code"})
        cards = self.client.get("/api/google-workspace/").context["policy"]
        if cards:  # the company's AI policy cards come last, when it has some
            self.assertEqual(self._subjects("ben@acme.com")[-1], "📜 Your AI policy cards")
        for c in cards:
            self.client.post("/api/google-workspace/action/", {"action": "agree", "n": c["n"], "version": c["version"]})
        self.assertEqual(self._subjects("ben@acme.com")[-1], "🎨 One last step: your licence avatar")

        ben.refresh_from_db()
        self.assertTrue(ben.licence_issued)
        ben.avatar_data = "iVBORw0KGgo="  # made on the avatar page, then back to AIDL
        ben.save(update_fields=["avatar_data"])
        self.client.get("/api/google-workspace/")
        # the licence shows in the Gmail side panel, and also arrives as an attachment to download
        self.assertEqual(self._subjects("ben@acme.com")[-1], "🪪 Your AI Driving Licence")
        self.assertEqual(outbox.outbox[-1].attachments[0][2], "image/png")

        count = len(outbox.outbox)
        self.client.get("/api/google-workspace/")  # each step is emailed once
        self.assertEqual(len(outbox.outbox), count)

    def test_email_button_signs_in_and_opens_the_step(self, *_):
        self._callback(person())
        asha = AIDLUser.objects.get(email="asha@acme.com")
        self.client.cookies.clear()
        resp = self.client.get(links.link(asha).split("backend.test", 1)[1])
        self.assertEqual(resp["Location"], "/api/google-workspace/")
        self.assertContains(self.client.get("/api/google-workspace/"), "you're an AIDL admin")

    def test_bad_email_link_is_refused(self, *_):
        resp = self.client.get("/api/google-workspace/go/", {"t": "forged"})
        self.assertContains(resp, "link has expired", status_code=400)
        with self.assertRaises(ValueError):
            links.link(AIDLUser(pk=None), "/api/moodle/")

    # ---------- the Admin Center: team progress, reminders, export ----------

    def test_team_list_shows_invited_joined_and_in_progress(self, *_):
        self._callback(person())
        self.client.post("/api/google-workspace/invite/", {"emails": "ben@acme.com, carla@acme.com"})
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)  # Ben joins, Carla doesn't
        self._callback(person())
        page = self.client.get("/api/google-workspace/")
        self.assertContains(page, "Joined · waiting for you to start")
        self.assertContains(page, "hasn&#x27;t joined", count=1)  # Carla only
        summary = page.context["team_summary"]
        self.assertEqual((summary["in_progress"], summary["invited"], summary["licensed"]), (1, 1, 0))
        self._start()
        page = self.client.get("/api/google-workspace/")
        self.assertContains(page, "Hasn&#x27;t opened the Welcome email")

    def test_team_list_shows_licences_valid_renewing_and_expired(self, *_):
        from datetime import timedelta

        from django.utils import timezone

        from . import progress

        self._callback(person())
        self._start()
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        org = Organization.objects.get()
        org.plan = "basic"
        org.save()
        ben = AIDLUser.objects.get(email="ben@acme.com")
        ben.licence_issued, ben.licence_number = True, "AIDL-0000-0002"
        ben.licence_issued_at = timezone.now() - timedelta(days=85)

        def status(days_left, pending):
            ben.licence_expires_at = timezone.now() + timedelta(days=days_left)
            ben.save()
            with mock.patch("api.aup_store.pending_points", return_value=pending), \
                    mock.patch("api.aup_store.required_points", return_value={1: "a", 2: "b", 3: "c"}):
                rows = progress.rows(org)
            row = next(r for r in rows if r["email"] == "ben@acme.com")
            return row, progress.summary(rows)

        row, s = status(60, [])
        self.assertIn("valid until", row["status"])
        self.assertEqual((row["tone"], s["licensed"], s["renewing"]), ("ok", 1, 0))
        row, s = status(5, [2, 3])
        self.assertIn("Renewing · 2 of 3 cards left · due", row["status"])
        self.assertEqual((row["tone"], s["renewing"], s["in_progress"], s["licensed"]), ("go", 1, 0, 0))
        self.assertFalse(row["can_remind"])  # the renewal reminders are sent by the daily job
        row, s = status(-1, [1, 2, 3])
        self.assertIn("Licence expired", row["status"])
        self.assertEqual((row["tone"], s["expired"], s["in_progress"]), ("bad", 1, 0))
        self._callback(person())
        self.assertContains(self.client.get("/api/google-workspace/"), "Licence expired")

    def test_remind_resends_the_current_email_once_a_day(self, *_):
        self._callback(person())
        self._start()
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self._callback(person())
        ben = AIDLUser.objects.get(email="ben@acme.com")
        resp = self.client.post("/api/google-workspace/remind/", {"who": f"u:{ben.pk}"}, follow=True)
        self.assertContains(resp, "Reminder sent")
        self.assertEqual(self._subjects("ben@acme.com"), ["👋 Welcome to your AI Driving Licence"] * 2)
        resp = self.client.post("/api/google-workspace/remind/", {"who": f"u:{ben.pk}"}, follow=True)
        self.assertContains(resp, "once a day")
        self.assertEqual(len(self._subjects("ben@acme.com")), 2)
        self.assertContains(resp, "Reminded today")

    def test_invites_can_be_reminded_after_a_day_and_remind_all(self, *_):
        from datetime import timedelta

        from django.utils import timezone

        from .models import WorkspaceInvite

        self._callback(person())
        self.client.post("/api/google-workspace/invite/", {"emails": "carla@acme.com"})
        resp = self.client.post("/api/google-workspace/remind/", {"who": "all"}, follow=True)
        self.assertContains(resp, "Nobody to remind")  # invited a moment ago
        WorkspaceInvite.objects.update(invited_at=timezone.now() - timedelta(days=2))
        resp = self.client.post("/api/google-workspace/remind/", {"who": "all"}, follow=True)
        self.assertContains(resp, "Reminded 1 person")
        self.assertEqual(len(self._subjects("carla@acme.com")), 2)

    def test_learners_cant_remind_or_export(self, *_):
        from datetime import timedelta

        from django.utils import timezone

        from .models import WorkspaceInvite

        self._callback(person())
        self.client.post("/api/google-workspace/invite/", {"emails": "carla@acme.com"})
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        WorkspaceInvite.objects.update(invited_at=timezone.now() - timedelta(days=2))
        resp = self.client.post("/api/google-workspace/remind/", {"who": "all"})
        self.assertIn("Only%20your%20AIDL%20admins", resp["Location"])
        self.assertEqual(len(self._subjects("carla@acme.com")), 1)  # just the invite
        self.assertContains(self.client.get("/api/google-workspace/export/"), "Admins only", status_code=403)

    def test_admin_downloads_the_coverage_csv(self, *_):
        self._callback(person())
        self._callback(person(sub="2", email="ben@acme.com"), payload=JOIN)
        self._callback(person())
        resp = self.client.get("/api/google-workspace/export/")
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertIn("ben@acme.com", resp.content.decode())

    def test_remind_with_a_made_up_key_does_nothing(self, *_):
        self._callback(person())
        for key in ("u:nope", "i:nope", "u:", "x:1", ""):
            resp = self.client.post("/api/google-workspace/remind/", {"who": key})
            self.assertEqual(resp.status_code, 302)


class PlansPageNameTests(TestCase):
    """The top plan is called Advanced for every company (the stored plan code stays "enterprise")."""

    def test_every_company_sees_advanced(self):
        from api import billing

        from .models import WorkspaceDomain

        ws = Organization.objects.create(name="ws.test", slug="ws-test", plan="trial")
        other = Organization.objects.create(name="Slack co", slug="slack-co", plan="trial")
        WorkspaceDomain.objects.create(domain="ws.test", organization_id=str(ws.pk))

        def labels(org):
            return {p["key"]: p["label"] for p in billing.catalog(org)["plans"]}

        self.assertEqual(labels(ws)["enterprise"], "Advanced")
        self.assertEqual(labels(other)["enterprise"], "Advanced")
        self.assertEqual((billing.plan_label(ws, "enterprise"), billing.plan_label(ws, "basic")), ("Advanced", "Basic"))
