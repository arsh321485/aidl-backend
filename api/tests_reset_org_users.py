"""reset_org_users: one test organization's users and progress go, its Slack connection stays, and the next eligible
person to sign in becomes Master Admin who can add / remove admins and learners. Slack is always a fake."""
import io
import json
from datetime import timedelta
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from . import slack_client
from .models import (Acknowledgement, AIDLUser, AppRequest, AupUpload, CardApproval, CardImage, CardRequest,
                     Invitation, Organization, PackageDelivery, PolicyVersion, RegisteredApp, TeamsBotConversation,
                     TrafficLightVote)
from .tests import make_org, make_user

TEAM = "T9"
TOKEN = "xoxb-test-token"
# What this command may ask Slack. Never kick, delete a message, remove the app or touch anyone's DM.
ALLOWED_SLACK_CALLS = {"chat.scheduledMessages.list", "chat.deleteScheduledMessage"}


@override_settings(INTERNAL_SLACK_TEAMS={TEAM})
class ResetOrgUsersTests(TestCase):
    def setUp(self):
        self.encrypted = slack_client.encrypt_token(TOKEN)
        self.org = make_org(
            name="Secureitlab", slack_team_id=TEAM, slack_channel_id="C42", slack_bot_user_id="B1",
            slack_home_message_ts="111.222", slack_bot_token=self.encrypted, plan="trial", logo_data="LOGO",
            billing=json.dumps({"history": [{"x": 1}], "trial": {"started_at": "2026-12-01T00:00:00+00:00"}}),
            setup_state=json.dumps({"slack_app_id": "A1", "app_home_at": "2026-12-01", "home_users": ["U1"],
                                    "card_assign": {"pkg:3": "x"}, "ack_alerts": {"x": 1}, "flow_started": "2026-12-01"}),
            policy_answers='{"q": 1}', aup_data=json.dumps({"cards": {"5": {"title": "t", "scheduled": ["Q9"]}}}))
        self.master = make_user(self.org, microsoft_id=f"slack:{TEAM}:U1", full_name="Old Master",
                                email="old@secureitlab.org", licence_issued=True, licence_number="AIDL-0001-0001",
                                avatar_data="A")
        self.org.owner_user_id = str(self.master.pk)
        self.org.save(update_fields=["owner_user_id"])
        self.admin2 = make_user(self.org, microsoft_id=f"slack:{TEAM}:U2", full_name="Second Admin", perm_billing=True)
        self.learner = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id=f"slack:{TEAM}:U3",
                                 licence_issued=True, licence_number="AIDL-0002-0002", avatar_data="B")
        oid = str(self.org.pk)
        Acknowledgement.objects.create(organization_id=oid, user_id=str(self.learner.pk), item="traffic_light", version="v1")
        CardApproval.objects.create(organization_id=oid, card_key="traffic_light", status="approved")
        RegisteredApp.objects.create(organization_id=oid, name="ChatGPT")
        AppRequest.objects.create(organization_id=oid, name="Perplexity", name_key="perplexity")
        TrafficLightVote.objects.create(organization_id=oid, message_ts="1.1", slack_user_id="U3", vote="green")
        CardRequest.objects.create(organization_id=oid, card_id="c1", status="requested")
        AupUpload.objects.create(organization_id=oid, file_name="p.pdf", file_type="pdf")
        PolicyVersion.objects.create(organization_id=oid, file_name="p.pdf", file_base64="eA==")
        Invitation.objects.create(organization_id=oid, token="tok-1", email="x@y.example",
                                  invited_by_email="old@secureitlab.org", expires_at=timezone.now() + timedelta(days=3))
        PackageDelivery.objects.create(organization_id=oid, user_id=str(self.learner.pk), package="trial", card_no="001",
                                       post_order=1, post_at=timezone.now(), status="scheduled", scheduled_message_id="Q1")
        TeamsBotConversation.objects.create(user_id=str(self.learner.pk), organization_id=oid, service_url="https://x",
                                            conversation_id="c")
        CardImage.objects.create(key=f"card:{oid}:traffic_light:v1", png=b"1")
        CardImage.objects.create(key="lic:AIDL-0002-0002:v1", png=b"2")
        CardImage.objects.create(key="card:someone-else:traffic_light:v1", png=b"3")  # another organization's

        # Another Slack organization and a Teams organization: they must come out exactly as they went in.
        self.other = make_org(name="Other Co", slack_team_id="T-OTHER", slack_bot_token=slack_client.encrypt_token("x"))
        self.other_user = make_user(self.other, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-9")
        self.teams = make_org(name="Secureitlab", teams_team_id="team-1", ms_tenant_id="tenant-1")
        self.teams_user = make_user(self.teams, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-8")
        for org in (self.other, self.teams):
            Acknowledgement.objects.create(organization_id=str(org.pk), user_id=f"u-{org.pk}", item="highway_code", version="v1")
            CardApproval.objects.create(organization_id=str(org.pk), card_key="highway_code", status="approved")

        self.calls: list[str] = []
        self.users_seen_at_cancel: list[int] = []
        self.scheduled = [{"id": "Q1", "channel_id": "D1"}, {"id": "Q2", "channel_id": "D2"}]
        self.slack = self._fake
        patcher = patch("api.slack_client.slack_api", side_effect=lambda *a, **k: self.slack(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append(method)
        if method == "chat.scheduledMessages.list":
            return {"ok": True, "scheduled_messages": self.scheduled}
        if method == "chat.deleteScheduledMessage":
            # the database must still be whole when Slack's messages are cancelled
            self.users_seen_at_cancel.append(AIDLUser.objects.filter(organization_id=str(self.org.pk)).count())
            return {"ok": True}
        return {"ok": True}

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command("reset_org_users", *args, stdout=out, stderr=out)
        return out.getvalue()

    def snapshot(self, org):
        oid = str(org.pk)
        return (AIDLUser.objects.filter(organization_id=oid).count(), Acknowledgement.objects.filter(organization_id=oid).count(),
                CardApproval.objects.filter(organization_id=oid).count())

    # ---------- preview ----------

    def test_preview_shows_what_would_happen_and_changes_nothing(self):
        before = (self.snapshot(self.org), Organization.objects.get(pk=self.org.pk).owner_user_id)
        out = self.run_cmd("--team", TEAM)
        self.assertIn("Secureitlab (T9)", out)
        self.assertIn("3 people (2 admins)", out)
        self.assertIn("2 scheduled message(s) waiting", out)
        self.assertIn("WILL BE DELETED", out)
        self.assertIn("KEPT", out)
        self.assertIn("Preview only: nothing changed", out)
        self.assertEqual((self.snapshot(self.org), Organization.objects.get(pk=self.org.pk).owner_user_id), before)
        self.assertNotIn("chat.deleteScheduledMessage", self.calls)

    # ---------- the reset ----------

    def test_confirm_deletes_the_users_and_everything_hanging_on_them(self):
        out = self.run_cmd("--team", TEAM, "--confirm")
        oid = str(self.org.pk)
        self.assertIn("Done.", out)
        for model in (AIDLUser, Acknowledgement, CardApproval, RegisteredApp, AppRequest, TrafficLightVote, CardRequest,
                      AupUpload, PolicyVersion, Invitation, PackageDelivery):
            self.assertEqual(model.objects.filter(organization_id=oid).count(), 0, model.__name__)
        self.assertEqual(TeamsBotConversation.objects.filter(organization_id=oid).count(), 0)
        self.assertEqual(sorted(CardImage.objects.values_list("key", flat=True)), ["card:someone-else:traffic_light:v1"])

    def test_the_organization_and_its_slack_connection_are_kept_untouched(self):
        self.run_cmd("--team", TEAM, "--confirm")
        org = Organization.objects.get(pk=self.org.pk)
        self.assertEqual((org.name, org.slack_team_id, org.slack_channel_id, org.slack_bot_user_id, org.slack_home_message_ts),
                         ("Secureitlab", TEAM, "C42", "B1", "111.222"))
        self.assertEqual(org.slack_bot_token, self.encrypted)  # the very same encrypted value
        self.assertEqual(slack_client.bot_token(org), TOKEN)
        self.assertEqual((org.plan, org.logo_data, org.is_active), ("trial", "LOGO", True))
        self.assertEqual(json.loads(org.billing)["history"], [{"x": 1}])

    def test_ownership_and_setup_progress_are_cleared_but_the_app_connection_facts_stay(self):
        self.run_cmd("--team", TEAM, "--confirm")
        org = Organization.objects.get(pk=self.org.pk)
        self.assertEqual(org.owner_user_id, "")
        self.assertEqual(json.loads(org.setup_state), {"slack_app_id": "A1", "app_home_at": "2026-12-01"})
        self.assertEqual((org.policy_answers, org.aup_data), ("", ""))

    def test_a_trial_organization_gets_its_trial_clock_back_a_paid_one_does_not(self):
        self.run_cmd("--team", TEAM, "--confirm")
        self.assertNotIn("trial", json.loads(Organization.objects.get(pk=self.org.pk).billing))
        paid = make_org(slack_team_id="T-PAID", slack_bot_token=self.encrypted, plan="basic",
                        billing=json.dumps({"trial": {"started_at": "x"}}))
        with override_settings(INTERNAL_SLACK_TEAMS={"T-PAID"}):
            self.run_cmd("--team", "T-PAID", "--confirm")
        self.assertIn("trial", json.loads(Organization.objects.get(pk=paid.pk).billing))

    def test_scheduled_slack_messages_are_cancelled_before_anything_is_deleted(self):
        self.run_cmd("--team", TEAM, "--confirm")
        self.assertEqual(self.calls.count("chat.deleteScheduledMessage"), 2)
        self.assertEqual(self.users_seen_at_cancel, [3, 3])  # all three people still existed at that moment

    def test_slack_itself_is_never_changed(self):
        self.run_cmd("--team", TEAM, "--confirm")
        self.assertTrue(set(self.calls) <= ALLOWED_SLACK_CALLS, set(self.calls) - ALLOWED_SLACK_CALLS)

    def test_other_organizations_are_not_touched(self):
        self.run_cmd("--team", TEAM, "--confirm")
        self.assertEqual(self.snapshot(self.other), (1, 1, 1))
        self.assertEqual(self.snapshot(self.teams), (1, 1, 1))
        self.assertTrue(AIDLUser.objects.get(pk=self.other_user.pk).licence_issued)
        self.assertTrue(AIDLUser.objects.get(pk=self.teams_user.pk).licence_issued)

    def test_running_it_twice_is_harmless(self):
        self.run_cmd("--team", TEAM, "--confirm")
        out = self.run_cmd("--team", TEAM, "--confirm")
        self.assertIn("Done.", out)
        self.assertEqual(Organization.objects.get(pk=self.org.pk).slack_bot_token, self.encrypted)

    # ---------- refusals: nothing is deleted ----------

    def assert_nothing_changed(self):
        self.assertEqual(self.snapshot(self.org), (3, 1, 1))
        self.assertEqual(Organization.objects.get(pk=self.org.pk).owner_user_id, str(self.master.pk))

    def test_a_workspace_that_is_not_an_internal_test_one_is_refused(self):
        with override_settings(INTERNAL_SLACK_TEAMS={"T-SOMETHING-ELSE"}), self.assertRaisesMessage(CommandError, "not one of our internal"):
            self.run_cmd("--team", TEAM, "--confirm")
        self.assert_nothing_changed()
        self.assertEqual(self.calls, [])  # not even a question to Slack

    def test_an_unknown_workspace_and_a_missing_team_are_refused(self):
        with override_settings(INTERNAL_SLACK_TEAMS={"T-NONE"}), self.assertRaisesMessage(CommandError, "No organization"):
            self.run_cmd("--team", "T-NONE", "--confirm")
        with self.assertRaises(CommandError):
            self.run_cmd("--confirm")  # --team is required: it never means "everyone"
        self.assert_nothing_changed()

    def test_two_organizations_claiming_one_workspace_is_refused(self):
        make_org(name="Twin", slack_team_id=TEAM)
        with self.assertRaisesMessage(CommandError, "claim Slack workspace"):
            self.run_cmd("--team", TEAM, "--confirm")
        self.assert_nothing_changed()

    def test_a_token_that_cannot_be_read_stops_everything(self):
        Organization.objects.filter(pk=self.org.pk).update(slack_bot_token="not-a-real-token")
        with self.assertRaisesMessage(CommandError, "can't be read"):
            self.run_cmd("--team", TEAM, "--confirm")
        self.assert_nothing_changed()

    def test_slack_not_listing_the_schedule_stops_everything(self):
        self.slack = lambda method, token, **kw: {"ok": False, "error": "internal_error"}
        with self.assertRaisesMessage(CommandError, "didn't list the scheduled messages"):
            self.run_cmd("--team", TEAM, "--confirm")
        self.assert_nothing_changed()

    def test_a_message_that_cannot_be_cancelled_stops_before_any_deletion(self):
        def fake(method, token, **kw):
            self.calls.append(method)
            if method == "chat.scheduledMessages.list":
                return {"ok": True, "scheduled_messages": self.scheduled}
            return {"ok": False, "error": "internal_error"}

        self.slack = fake
        with self.assertRaisesMessage(CommandError, "couldn't be cancelled"):
            self.run_cmd("--team", TEAM, "--confirm")
        self.assert_nothing_changed()

    def test_an_organization_that_never_had_a_token_resets_without_asking_slack(self):
        Organization.objects.filter(pk=self.org.pk).update(slack_bot_token="")
        self.run_cmd("--team", TEAM, "--confirm")
        self.assertEqual(self.calls, [])
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(self.org.pk)).count(), 0)


@override_settings(INTERNAL_SLACK_TEAMS={TEAM})
class NewMasterAdminAfterTheResetTests(TestCase):
    """After the reset: the first eligible person signing in becomes Master Admin and can run the team."""

    def setUp(self):
        self.encrypted = slack_client.encrypt_token(TOKEN)
        self.org = make_org(name="Secureitlab", slack_team_id=TEAM, slack_channel_id="C42", slack_bot_token=self.encrypted)
        self.old = make_user(self.org, microsoft_id=f"slack:{TEAM}:U1", full_name="Old Master", email="old@secureitlab.org")
        self.org.owner_user_id = str(self.old.pk)
        self.org.save(update_fields=["owner_user_id"])
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id=f"slack:{TEAM}:U3")
        self.calls: list = []
        self.patches = [patch("api.slack_client.slack_api", side_effect=self._fake),
                        patch("api.slack_modals.in_background", side_effect=lambda f, *a, **k: f(*a, **k))]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        call_command("reset_org_users", "--team", TEAM, "--confirm", stdout=io.StringIO())

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append((method, json or params))
        if method == "chat.scheduledMessages.list":
            return {"ok": True, "scheduled_messages": []}
        if method in ("users.lookupByEmail", "users.info"):
            email = (params or {}).get("email", "rahul@acme.example")
            return {"ok": True, "user": {"id": "U7", "profile": {"email": email, "real_name": "Rahul K"}}}
        return {"ok": True, "ts": "1.2", "channel": {"id": "D1"}}

    def sign_in(self, uid="U50", email="yash@secureitlab.org", name="Yash"):
        """What Slack sign-in does for an organization login (auth_views), without the HTTP round trip."""
        from .auth_views import _ensure_slack_organization

        user = AIDLUser.objects.create(microsoft_id=f"slack:{TEAM}:{uid}", email=email, full_name=name, provider="slack",
                                       enroll_as=AIDLUser.EnrollAs.ORGANIZATION, organization_name="Secureitlab")
        org = _ensure_slack_organization(user, {"team_id": TEAM, "team_name": "Secureitlab"})
        user.refresh_from_db()
        return user, org

    def test_the_first_person_to_sign_in_becomes_master_admin_of_the_same_organization(self):
        from .admin_perms import PERMS, has, is_master

        user, org = self.sign_in()
        self.assertEqual(org.pk, self.org.pk)  # the organization was reused, not recreated
        self.assertEqual((user.role, org.owner_user_id), (AIDLUser.Role.ADMIN, str(user.pk)))
        self.assertTrue(is_master(org, user))
        self.assertTrue(all(has(org, user, key) for key, *_ in PERMS))
        self.assertEqual(slack_client.bot_token(org), TOKEN)  # still the original connection
        self.assertFalse(AIDLUser.objects.filter(pk=self.old.pk).exists())

    def test_the_second_person_to_sign_in_is_not_a_master_admin(self):
        from .admin_perms import is_master

        first, org = self.sign_in()
        second, org = self.sign_in("U51", "other@secureitlab.org", "Other")
        self.assertTrue(is_master(org, first))
        self.assertFalse(is_master(org, second))
        self.assertEqual(second.role, AIDLUser.Role.LEARNER)

    def test_the_new_master_admin_can_add_an_admin(self):
        from .slack_modals import submit_add_admin

        master, org = self.sign_in()
        view = {"private_metadata": "{}", "state": {"values": {"email": {"v": {"value": "rahul@acme.example"}},
                                                               "perms": {"v": {"selected_options": [{"value": "approve_apps"}]}}}}}
        result = submit_add_admin(master, org, TEAM, view)
        self.assertIn("invited", result["notice"])
        rahul = AIDLUser.objects.get(microsoft_id=f"slack:{TEAM}:U7")
        self.assertEqual(rahul.role, AIDLUser.Role.ADMIN)
        self.assertTrue(rahul.perm_approve_apps)

    def test_the_new_master_admin_can_remove_an_admin_but_a_plain_admin_cannot(self):
        from .admin_people import remove_admin
        from .slack_modals import submit_add_admin

        master, org = self.sign_in()
        for uid, email in (("U7", "rahul@acme.example"), ("U8", "meera@acme.example")):
            def fake(method, token, *, json=None, params=None, uid=uid, email=email):
                if method == "users.lookupByEmail":
                    return {"ok": True, "user": {"id": uid, "profile": {"email": email, "real_name": email}}}
                return self._fake(method, token, json=json, params=params)

            with patch("api.slack_client.slack_api", side_effect=fake):
                submit_add_admin(master, org, TEAM, {"private_metadata": "{}", "state": {"values": {"email": {"v": {"value": email}}}}})
        rahul = AIDLUser.objects.get(microsoft_id=f"slack:{TEAM}:U7")
        meera = AIDLUser.objects.get(microsoft_id=f"slack:{TEAM}:U8")
        self.assertFalse(remove_admin(org, rahul, str(meera.pk))[0])  # an admin with no permissions can't
        self.assertTrue(remove_admin(org, master, str(meera.pk))[0])  # the master can
        self.assertEqual(AIDLUser.objects.get(pk=meera.pk).role, AIDLUser.Role.LEARNER)
        self.assertFalse(remove_admin(org, master, str(master.pk))[0])  # and nobody removes the master

    def test_the_new_master_admin_can_add_and_remove_learners(self):
        from .admin_people import remove_member
        from .slack_modals import submit_add_people

        master, org = self.sign_in()
        added = []
        view = {"state": {"values": {"people_0": {"v": {"selected_options": [{"value": "U20"}, {"value": "U21"}]}}}}}
        with patch("api.slack_modals.workspace_people", return_value=["U20", "U21"]), \
                patch("api.slack_onboarding.onboard_member", side_effect=lambda o, uid, **k: added.append(uid)):
            result = submit_add_people(master, org, view)
        self.assertIn("Adding 2 people", result["notice"])
        self.assertEqual(added, ["U20", "U21"])
        self.assertTrue([c for c in self.calls if c[0] == "conversations.invite"])
        learner = AIDLUser.objects.create(microsoft_id=f"slack:{TEAM}:U20", full_name="Lena", email="lena@x.example",
                                          organization_id=str(org.pk), organization_name=org.name,
                                          role=AIDLUser.Role.LEARNER, provider="slack")
        done, message = remove_member(org, master, str(learner.pk))
        self.assertTrue(done, message)
        self.assertIsNotNone(AIDLUser.objects.get(pk=learner.pk).slack_left_at)
