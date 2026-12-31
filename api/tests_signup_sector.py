"""Company or hospital: the website's sign-up asks it once and it travels through the login (?sector=)."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from . import card_approval, editions
from .microsoft_auth import create_oauth_state
from .models import AIDLUser, OAuthState, Organization
from .tests import make_org, make_user

TEAMS_PROFILE = {"microsoft_id": "aad-1", "email": "asha@riverside.example", "full_name": "Asha Rao"}


class FromSignupTests(TestCase):
    def test_what_the_answer_may_change(self):
        org = make_org()
        admin = make_user(org, role=AIDLUser.Role.ADMIN)
        editions.from_signup(org, make_user(org, role=AIDLUser.Role.LEARNER), "hospital")
        self.assertEqual(org.sector, "company")                 # a learner never sets it
        for wrong in ("", "school", "bank", None):
            editions.from_signup(org, admin, wrong)
            self.assertEqual(org.sector, "company")
        editions.from_signup(org, admin, "school", editions.SIGNUP_GOOGLE)  # only Google Workspace offers it
        self.assertEqual(org.sector, "school")
        editions.from_signup(org, admin, "company")              # another platform never changes a school
        self.assertEqual(org.sector, "school")
        editions.from_signup(org, admin, "company", editions.SIGNUP_GOOGLE)
        editions.from_signup(org, admin, "hospital")
        self.assertEqual(org.sector, "hospital")
        editions.from_signup(org, admin, "")                     # signed in without being asked: kept
        self.assertEqual(org.sector, "hospital")
        card_approval.approve_onboarding(org, "highway_code", admin)
        editions.from_signup(org, admin, "company")              # signing in again after approving a card
        self.assertEqual(org.sector, "hospital")


class TeamsSignupTests(TestCase):
    def _sign_up(self, sector=""):
        with patch("api.auth_views.microsoft_configured", return_value=True), \
                patch("api.microsoft_auth._msal_app") as app:
            app.return_value.get_authorization_request_url.return_value = "https://login.example"
            APIClient().get("/api/auth/teams/login/", {"enroll_as": "organization", "sector": sector})
        state = OAuthState.objects.latest("expires_at").state
        token = {"access_token": "ms", "refresh_token": "rt", "id_token_claims": {"tid": "tenant-h"}}
        with patch("api.auth_views.microsoft_configured", return_value=True), \
                patch("api.auth_views.exchange_code_for_token", return_value=token), \
                patch("api.auth_views.fetch_microsoft_profile", return_value=TEAMS_PROFILE), \
                patch("api.auth_views.tenant_display_name", return_value="Riverside"), \
                patch("api.auth_views.ensure_aidl_channel", return_value=None), \
                patch("api.auth_views.resolve_teams_url", return_value=""):
            resp = APIClient().get(f"/api/auth/teams/callback/?code=c&state={state}")
        self.assertEqual(resp.status_code, 302)
        return Organization.objects.get(ms_tenant_id="tenant-h")

    def test_the_answer_is_saved(self):
        self.assertEqual(self._sign_up("hospital").sector, "hospital")

    def test_a_company_or_no_answer_is_a_company(self):
        self.assertEqual(self._sign_up("company").sector, "company")
        self.assertEqual(self._sign_up("").sector, "company")
        self.assertEqual(self._sign_up("bank").sector, "company")


@override_settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec")
class SlackSignupTests(TestCase):
    PROFILE = {"slack_id": "slack:TH:U1", "slack_user_id": "U1", "team_id": "TH", "team_name": "Riverside",
               "email": "asha@riverside.example", "email_verified": True, "first_name": "Asha", "last_name": "Rao",
               "full_name": "Asha Rao", "avatar_url": ""}

    def test_the_answer_is_saved(self):
        resp = self.client.get("/api/auth/slack/login/", {"enroll_as": "organization", "sector": "hospital"})
        state = resp.json()["state"]
        self.assertEqual(json.loads(OAuthState.objects.get(state=state).payload), {"sector": "hospital"})
        with patch("api.auth_views.slack_client.exchange_install_code", return_value={"ok": True, "access_token": "x"}), \
                patch("api.auth_views.slack_client.installer_profile", return_value=dict(self.PROFILE)), \
                patch("api.auth_views._setup_slack_workspace", return_value="https://slack.example"):
            resp = self.client.get("/api/auth/slack/callback/", {"code": "c", "state": state})
        self.assertNotIn("error=", resp["Location"])
        self.assertEqual(Organization.objects.get(slack_team_id="TH").sector, "hospital")


@override_settings(BACKEND_URL="http://backend.test")
@patch("integrations.google_workspace.google_auth.configured", return_value=True)
@patch("api.card_image.warm")
class GoogleWorkspaceSignupTests(TestCase):
    def _sign_up(self, query):
        from integrations.google_workspace.tests import person

        state = self.client.get("/api/google-workspace/login/", query).json()["state"]
        with patch("integrations.google_workspace.google_auth.profile_from_code", return_value=person()):
            resp = self.client.get("/api/google-workspace/callback/", {"state": state, "code": "abc"})
        self.assertEqual(resp.status_code, 302)
        return Organization.objects.get(name="acme.com")

    def test_the_answer_is_saved(self, *_):
        self.assertEqual(self._sign_up({"sector": "hospital"}).sector, "hospital")

    def test_no_answer_is_a_company(self, *_):
        self.assertEqual(self._sign_up({}).sector, "company")

    def test_another_platforms_login_still_does_not_work_here(self, *_):
        state = create_oauth_state("organization", payload="hospital")
        with patch("integrations.google_workspace.google_auth.profile_from_code") as asked:
            resp = self.client.get("/api/google-workspace/callback/", {"state": state, "code": "abc"})
        self.assertEqual(resp.status_code, 400)
        asked.assert_not_called()
