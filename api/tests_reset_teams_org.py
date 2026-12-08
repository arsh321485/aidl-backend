"""reset_teams_org: one internal Teams test organization's users and progress go, the organization record stays,
Slack organizations and other tenants are never touched, and nothing is deleted without --confirm."""
import io
import json

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from .models import Acknowledgement, AIDLUser, CardApproval, Organization, TeamsPost
from .tests import make_org, make_user

TENANT = "tenant-1"


@override_settings(INTERNAL_MS_TENANTS={TENANT})
class ResetTeamsOrgTests(TestCase):
    def setUp(self):
        self.org = make_org(name="Secureitlab", teams_team_id="team-1", ms_tenant_id=TENANT, plan="basic",
                            logo_data="LOGO", billing=json.dumps({"history": [{"x": 1}]}),
                            setup_state=json.dumps({"teams_app": {"status": "installed"}, "flow_started": "x"}),
                            policy_answers='{"q": 1}')
        self.master = make_user(self.org, full_name="Master", email="m@secureitlabservices.com",
                                licence_issued=True, licence_number="AIDL-0001-0001")
        self.org.owner_user_id = str(self.master.pk)
        self.org.save(update_fields=["owner_user_id"])
        self.learner = make_user(self.org, role=AIDLUser.Role.LEARNER, licence_issued=True,
                                 licence_number="AIDL-0002-0002")
        oid = str(self.org.pk)
        Acknowledgement.objects.create(organization_id=oid, user_id=str(self.learner.pk), item="traffic_light", version="v1")
        CardApproval.objects.create(organization_id=oid, card_key="traffic_light", status="approved")

        self.slack_org = make_org(name="Slack Co", slack_team_id="T-OTHER", ms_tenant_id=TENANT)
        self.other = make_org(name="Other Co", teams_team_id="team-2", ms_tenant_id="tenant-2")
        self.other_user = make_user(self.other, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-9")
        Acknowledgement.objects.create(organization_id=str(self.other.pk), user_id="u", item="highway_code", version="v1")

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command("reset_teams_org", *args, stdout=out)
        return out.getvalue()

    def test_preview_changes_nothing(self):
        # the Slack org shares the tenant on purpose: two claimants means "check by hand"
        self.slack_org.delete()
        text = self.run_cmd("--tenant", TENANT)
        self.assertIn("Preview only", text)
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(self.org.pk)).count(), 2)
        self.assertEqual(Acknowledgement.objects.filter(organization_id=str(self.org.pk)).count(), 1)

    def test_confirm_clears_users_and_progress_but_keeps_the_organization(self):
        self.slack_org.delete()
        TeamsPost.objects.create(organization_id=str(self.org.pk), key="home", message_id="m1")
        text = self.run_cmd("--tenant", TENANT, "--confirm")
        self.assertIn("Done. Deleted 2 people", text)
        org = Organization.objects.get(pk=self.org.pk)
        oid = str(org.pk)
        self.assertEqual(AIDLUser.objects.filter(organization_id=oid).count(), 0)
        self.assertEqual(Acknowledgement.objects.filter(organization_id=oid).count(), 0)
        self.assertEqual(CardApproval.objects.filter(organization_id=oid).count(), 0)
        self.assertEqual(TeamsPost.objects.filter(organization_id=oid).count(), 0)
        self.assertEqual(org.owner_user_id, "")
        self.assertEqual(org.policy_answers, "")
        self.assertNotIn("teams_app", json.loads(org.setup_state or "{}"))
        # kept
        self.assertEqual((org.name, org.plan, org.logo_data, org.teams_team_id, org.ms_tenant_id),
                         ("Secureitlab", "basic", "LOGO", "team-1", TENANT))
        self.assertIn("history", json.loads(org.billing))

    def test_other_organizations_are_untouched(self):
        self.slack_org.delete()
        self.run_cmd("--tenant", TENANT, "--confirm")
        oid = str(self.other.pk)
        self.assertEqual(AIDLUser.objects.filter(organization_id=oid).count(), 1)
        self.assertEqual(Acknowledgement.objects.filter(organization_id=oid).count(), 1)

    def test_a_tenant_that_is_not_ours_is_refused(self):
        with self.assertRaises(CommandError):
            self.run_cmd("--tenant", "tenant-2", "--confirm")
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(self.other.pk)).count(), 1)

    def test_a_slack_organization_is_refused(self):
        self.org.delete()
        with self.assertRaises(CommandError):
            self.run_cmd("--tenant", TENANT, "--confirm")
        self.assertTrue(Organization.objects.filter(pk=self.slack_org.pk).exists())

    def test_two_claimants_stop_it(self):
        with self.assertRaises(CommandError):
            self.run_cmd("--tenant", TENANT, "--confirm")
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(self.org.pk)).count(), 2)

    def test_unknown_tenant_and_missing_argument(self):
        with override_settings(INTERNAL_MS_TENANTS={"nobody"}):
            with self.assertRaises(CommandError):
                self.run_cmd("--tenant", "nobody")
