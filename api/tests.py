"""Admin Center backend tests — permission chips, policy versioning, the
Cards catalogue (quota/request/send/schedule), Add Application, and the
invite-email HTML-link regression."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from urllib.parse import quote
from unittest.mock import patch

# TransactionTestCase, not TestCase: django-mongodb-backend's per-test atomic()
# wrapping (what plain TestCase relies on for rollback) reliably hangs against
# this project's Atlas cluster instead of erroring — confirmed by isolating a
# single test class, where the plain-TestCase run never returned but the
# TransactionTestCase run finished in ~12s/test. TransactionTestCase instead
# flushes collections after each test, which is slower per-test but actually
# completes.
from django.conf import settings
from django.test import SimpleTestCase, TransactionTestCase as TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .auth_jwt import create_access_token
from .cards_catalog_data import MONTHLY_CARD_QUOTA
from .cards_service import CardsError, dispatch_due_scheduled_cards, quota_for_org, request_card, schedule_card
from .models import AIDLUser, CardRequest, Organization, PolicyVersion, RegisteredApp
from .teams_invites import _send_invite_email


def make_org(**kwargs) -> Organization:
    defaults = dict(
        name=f"Org {uuid.uuid4().hex[:8]}",
        slug=f"org-{uuid.uuid4().hex[:8]}",
        admin_seat_limit=3,
    )
    defaults.update(kwargs)
    return Organization.objects.create(**defaults)


def _shown_views(calls) -> list:
    """Popups as the admin sees them: popup buttons first open a "Loading…"
    popup (views.open) and then fill it in (views.update)."""
    return [b["view"] for m, b in calls if m in ("views.open", "views.push", "views.update")
            and b["view"].get("callback_id") != "aidl_loading"]


AUP_BASE = {"0.1": "Acme Trading W.L.L.", "0.3": "0.3.a", "0.4": "0.4.b", "0.5": "Bahrain", "0.6": ["0.6.b"],
            "0.8": "it@acme.example", "0.9": "2026-11-01", "5.4": "5.4.c", "7.2": "ChatGPT Enterprise",
            "8.5": "the Communications team"}
AUP_FILLS = {"6.2.b": "SharePoint", "9.2.a": "security@acme.example"}


def _answer_policy(org: Organization, **changes) -> dict:
    """Approve all 14 policy cards (recommended answers) — sent at once if
    the programme has started."""
    from . import aup_builder, aup_store, policy_cards

    aup_store.use_policy_set(org, aup_builder.AI)  # 14 cards; the "final" policy is in tests_final_policy
    answers = aup_builder.recommended_answers()
    answers.update(AUP_BASE)
    answers.update(changes)
    a = {"answers": answers, "fills": dict(AUP_FILLS), "tools": ["ChatGPT Enterprise"]}
    for n in policy_cards.TOPICS:
        policy_cards.approve(org, None, n, a, deliver=False)
    org.refresh_from_db()
    return aup_store.current(org)


def _approve_all(org: Organization) -> None:
    """An admin approved every card (onboarding + the plan's package)."""
    from . import card_approval

    for item in card_approval.ONBOARDING:
        card_approval.approve_onboarding(org, item, None)
    card_approval.approve_waiting(org, None)


def _accept_aup(member: AIDLUser, org: Organization) -> None:
    """The employee agrees to every policy card (approves the 14 if there are none)."""
    from . import aup_store
    from .licensing import acknowledge

    org.refresh_from_db()
    if not aup_store.is_complete(org):
        _answer_policy(org)
        org.refresh_from_db()
    for n, ver in aup_store.required_points(org).items():
        acknowledge(member, aup_store.point_item(n), ver)


def _pass_check(member: AIDLUser, org: Organization) -> None:
    """The employee answered the Traffic Light Check's question right."""
    from .quick_checks import answer

    answer(member, org, "traffic_light", 1)


def make_user(org: Organization, *, role=AIDLUser.Role.ADMIN, **kwargs) -> AIDLUser:
    defaults = dict(
        microsoft_id=uuid.uuid4().hex,
        email=f"{uuid.uuid4().hex[:8]}@northwind.example",
        full_name="Test Admin",
        role=role,
        organization_id=str(org.pk),
        organization_name=org.name,
        is_active=True,
    )
    defaults.update(kwargs)
    return AIDLUser.objects.create(**defaults)


class AddAdminPermissionsTests(TestCase):
    def setUp(self):
        self.org = make_org()
        self.caller = make_user(self.org, role=AIDLUser.Role.ADMIN)
        self.target = make_user(self.org, role=AIDLUser.Role.LEARNER)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(self.caller))

    def test_promote_sets_chosen_permissions(self):
        resp = self.client.post(
            "/api/teams/admin/invite/",
            {"email": self.target.email, "permissions": {"approve_apps": False, "access_cards": True, "create_card": False}},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.target.refresh_from_db()
        self.assertEqual(self.target.role, AIDLUser.Role.ADMIN)
        self.assertFalse(self.target.perm_approve_apps)
        self.assertTrue(self.target.perm_access_cards)
        self.assertFalse(self.target.perm_create_card)
        self.assertEqual(resp.data["admin"]["permissions"], {"approve_apps": False, "access_cards": True, "create_card": False})

    def test_promote_defaults_permissions_when_omitted(self):
        resp = self.client.post("/api/teams/admin/invite/", {"email": self.target.email}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.target.refresh_from_db()
        # Defaults from the model (True) are untouched when the caller sends nothing.
        self.assertTrue(self.target.perm_approve_apps)
        self.assertTrue(self.target.perm_access_cards)
        self.assertTrue(self.target.perm_create_card)

    def test_non_admin_cannot_promote(self):
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(learner))
        resp = client.post("/api/teams/admin/invite/", {"email": self.target.email}, format="json")
        self.assertEqual(resp.status_code, 403)


@override_settings(MS_TEAMS_LEGACY_ENABLED=True)
class PolicyUploadTests(TestCase):
    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(self.admin))

    def _pdf_upload(self, name="aup.pdf", content=b"%PDF-1.4 fake pdf body"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, content, content_type="application/pdf")

    def test_upload_becomes_live_and_roundtrips(self):
        resp = self.client.post(
            "/api/teams/admin/policy/upload/",
            {"file": self._pdf_upload(), "version": "v3.2", "effective_date": "2026-10-01"},
            format="multipart",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        version_id = resp.data["policy_version_id"]

        version = PolicyVersion.objects.get(pk=version_id)
        self.assertTrue(version.is_live)
        self.assertEqual(version.version, "v3.2")

        file_resp = self.client.get(f"/api/teams/admin/policy/file/{version_id}/")
        self.assertEqual(file_resp.status_code, 200)
        self.assertEqual(file_resp["Content-Type"], "application/pdf")
        self.assertEqual(b"".join(file_resp.streaming_content) if file_resp.streaming else file_resp.content, b"%PDF-1.4 fake pdf body")

    def test_second_upload_replaces_live_flag(self):
        first = self.client.post(
            "/api/teams/admin/policy/upload/", {"file": self._pdf_upload("a.pdf")}, format="multipart"
        ).data
        second = self.client.post(
            "/api/teams/admin/policy/upload/", {"file": self._pdf_upload("b.pdf")}, format="multipart"
        ).data
        self.assertFalse(PolicyVersion.objects.get(pk=first["policy_version_id"]).is_live)
        self.assertTrue(PolicyVersion.objects.get(pk=second["policy_version_id"]).is_live)

    def test_non_pdf_rejected(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        bad = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        resp = self.client.post("/api/teams/admin/policy/upload/", {"file": bad}, format="multipart")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "pdf_required")


@override_settings(MS_TEAMS_LEGACY_ENABLED=True)
class CardsCatalogueTests(TestCase):
    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(self.admin))

    def test_request_card_then_reflected_in_catalog(self):
        resp = self.client.post("/api/teams/admin/cards/c1/request/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["status"], "requested")

        tab = self.client.get(f"/api/teams/admin/cards/?email={self.admin.email}")
        catalog = tab.data["placeholder"]["catalog"]
        row = next(c for c in catalog if c["id"] == "c1")
        self.assertEqual(row["status"], "requested")
        self.assertEqual(tab.data["placeholder"]["quota_used"], 1)

    def test_unknown_card_id_rejected(self):
        resp = self.client.post("/api/teams/admin/cards/does-not-exist/request/", {}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "unknown_card")

    def test_quota_blocks_after_limit(self):
        for i in range(MONTHLY_CARD_QUOTA):
            CardRequest.objects.create(organization_id=str(self.org.pk), card_id="c0", requested_by_email=self.admin.email)
        self.assertEqual(quota_for_org(self.org)["used"], MONTHLY_CARD_QUOTA)
        with self.assertRaises(CardsError) as ctx:
            request_card(self.org, card_id="c1", by_email=self.admin.email)
        self.assertEqual(ctx.exception.code, "quota_exceeded")

        resp = self.client.post("/api/teams/admin/cards/c1/request/", {}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "quota_exceeded")

    def test_access_cards_permission_required(self):
        self.admin.perm_access_cards = False
        self.admin.save(update_fields=["perm_access_cards"])
        resp = self.client.post("/api/teams/admin/cards/c1/request/", {}, format="json")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["error"], "permission_denied")

    @patch("api.cards_service.get_access_token_for_user", return_value="fake-token")
    @patch("api.teams_messaging.send_channel_adaptive_card", return_value={"ok": True, "message_id": "m1"})
    def test_send_now_success(self, mock_send, mock_token):
        self.admin.teams_team_id = "team-1"
        self.org.teams_welcome_channel_id = "chan-1"
        self.admin.save(update_fields=["teams_team_id"])
        self.org.save(update_fields=["teams_welcome_channel_id"])

        resp = self.client.post("/api/teams/admin/cards/c2/send/", {"when": "now"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["status"], "sent")
        mock_send.assert_called_once()
        self.assertTrue(CardRequest.objects.filter(organization_id=str(self.org.pk), card_id="c2", status="sent").exists())

    def test_send_now_without_channel_configured_fails_cleanly(self):
        resp = self.client.post("/api/teams/admin/cards/c2/send/", {"when": "now"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "channel_not_configured")

    def test_schedule_requires_future_time(self):
        past = (timezone.now() - timedelta(hours=1)).isoformat()
        resp = self.client.post("/api/teams/admin/cards/c3/send/", {"when": "later", "at": past}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "invalid_schedule")

    def test_schedule_future_time_creates_scheduled_row(self):
        future = (timezone.now() + timedelta(hours=2)).isoformat()
        resp = self.client.post("/api/teams/admin/cards/c3/send/", {"when": "later", "at": future}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["status"], "scheduled")

    def test_request_new_card(self):
        resp = self.client.post(
            "/api/teams/admin/cards/request-new/",
            {"title": "Vendor Risk Checklist", "description": "For third-party AI vendors"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["title"], "Vendor Risk Checklist")

    def test_request_new_card_requires_title(self):
        resp = self.client.post("/api/teams/admin/cards/request-new/", {"title": "  "}, format="json")
        self.assertEqual(resp.status_code, 400)


class DispatchScheduledCardsTests(TestCase):
    def setUp(self):
        self.org = make_org(teams_welcome_channel_id="chan-9")
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN, teams_team_id="team-9")

    @patch("api.cards_service.get_access_token_for_user", return_value="fake-token")
    @patch("api.teams_messaging.send_channel_adaptive_card", return_value={"ok": True, "message_id": "m1"})
    def test_due_card_gets_sent(self, mock_send, mock_token):
        row = schedule_card(
            self.org,
            card_id="c4",
            by_email=self.admin.email,
            scheduled_at=timezone.now() + timedelta(minutes=1),
        )
        # Not due yet.
        result = dispatch_due_scheduled_cards(now=timezone.now())
        self.assertEqual(result["sent"], 0)
        row.refresh_from_db()
        self.assertEqual(row.status, "scheduled")

        # Due now.
        result = dispatch_due_scheduled_cards(now=timezone.now() + timedelta(minutes=2))
        self.assertEqual(result["sent"], 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "sent")
        mock_send.assert_called_once()

    def test_due_card_without_refresh_token_stays_scheduled_with_error(self):
        row = schedule_card(
            self.org,
            card_id="c5",
            by_email=self.admin.email,
            scheduled_at=timezone.now() + timedelta(minutes=1),
        )
        result = dispatch_due_scheduled_cards(now=timezone.now() + timedelta(minutes=2))
        self.assertEqual(result["failed"], 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "scheduled")
        self.assertTrue(row.error)


class AppAddTests(TestCase):
    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(self.admin))

    def test_add_ai_app(self):
        resp = self.client.post(
            "/api/teams/admin/ai-apps/add/",
            {"name": "Internal RAG Bot", "category": "Assistant", "data_allowed": "internal", "status": "approved"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        app = RegisteredApp.objects.get(name="Internal RAG Bot")
        self.assertEqual(app.app_type, RegisteredApp.AppType.AI)
        self.assertEqual(app.category, "Assistant")
        self.assertEqual(app.data_allowed, "internal")
        self.assertEqual(app.status, "approved")

    def test_add_it_app(self):
        resp = self.client.post(
            "/api/teams/admin/it-apps/add/",
            {"name": "New SSO Tool"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        app = RegisteredApp.objects.get(name="New SSO Tool")
        self.assertEqual(app.app_type, RegisteredApp.AppType.IT)
        self.assertEqual(app.status, RegisteredApp.Status.PENDING)

    def test_add_app_requires_name(self):
        resp = self.client.post("/api/teams/admin/ai-apps/add/", {}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"], "name_required")

    def test_invalid_data_allowed_ignored_not_rejected(self):
        resp = self.client.post(
            "/api/teams/admin/ai-apps/add/",
            {"name": "Weird App", "data_allowed": "not-a-real-choice"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        app = RegisteredApp.objects.get(name="Weird App")
        self.assertEqual(app.data_allowed, "")


class InviteEmailLinkTests(TestCase):
    """Regression test: the invite email must carry a real <a href> link, not
    plain text, or Outlook Safe Links mangles the click (see teams_invites.py
    / microsoft_auth.py send_mail_via_graph)."""

    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN)

    @patch("api.teams_invites.send_mail_via_graph")
    def test_invite_email_sends_html_with_anchor_link(self, mock_send):
        mock_send.return_value = {"ok": True}
        from .models import Invitation

        invitation = Invitation.objects.create(
            token=uuid.uuid4().hex,
            email="new.hire@northwind.example",
            full_name="New Hire",
            organization_id=str(self.org.pk),
            organization_name=self.org.name,
            invited_by_email=self.admin.email,
            expires_at=timezone.now() + timedelta(days=14),
        )
        _send_invite_email(invitation, access_token="fake-token")

        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        self.assertNotIn("body_text", kwargs)
        self.assertIn("body_html", kwargs)
        self.assertIn("<a href=", kwargs["body_html"])
        self.assertIn("/api/auth/teams/login-redirect/", kwargs["body_html"])


@override_settings(MS_TEAMS_LEGACY_ENABLED=True)
class BotAdaptiveCardActionsTests(TestCase):
    """The in-Teams native path: Action.Execute invoke payloads hitting the
    bot messaging endpoint directly (no Website Tab, no JWT) — same shape
    Teams sends when a card's button is clicked, per the Adaptive Cards
    Universal Action Model (button's static `data` + every Input's current
    value, merged into one flat object)."""

    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org, role=AIDLUser.Role.ADMIN)
        self.client = APIClient()

    def _invoke(self, value: dict, *, as_user=None):
        actor = as_user or self.admin
        activity = {
            "type": "invoke",
            "name": "adaptiveCard/action",
            "from": {"aadObjectId": actor.microsoft_id, "name": actor.full_name},
            "value": value,
        }
        return self.client.post("/api/teams/bot/messages/", activity, format="json")

    def test_nav_action_returns_card_no_write(self):
        resp = self._invoke({"action": "nav", "tab": "cards"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["type"], "application/vnd.microsoft.card.adaptive")
        self.assertEqual(resp.data["value"]["type"], "AdaptiveCard")

    def test_promote_admin_via_bot_sets_permissions(self):
        target = make_user(self.org, role=AIDLUser.Role.LEARNER)
        resp = self._invoke(
            {
                "action": "promote_admin",
                "tab": "add-admin",
                "promoteEmail": target.email,
                "permApproveApps": "false",
                "permAccessCards": "true",
                "permCreateCard": "false",
            }
        )
        self.assertEqual(resp.status_code, 200)
        target.refresh_from_db()
        self.assertEqual(target.role, AIDLUser.Role.ADMIN)
        self.assertFalse(target.perm_approve_apps)
        self.assertTrue(target.perm_access_cards)
        self.assertFalse(target.perm_create_card)
        # No error banner injected into the refreshed card.
        body_texts = [b.get("items", [{}])[0].get("text", "") for b in resp.data["value"]["body"] if b.get("type") == "Container"]
        self.assertFalse(any(t.startswith("⚠") for t in body_texts))

    def test_promote_admin_via_bot_unknown_target_surfaces_error(self):
        resp = self._invoke({"action": "promote_admin", "tab": "add-admin", "promoteEmail": "ghost@nowhere.example"})
        self.assertEqual(resp.status_code, 200)
        first_block = resp.data["value"]["body"][0]
        self.assertEqual(first_block["style"], "attention")
        self.assertIn("⚠", first_block["items"][0]["text"])

    def test_request_card_via_bot(self):
        resp = self._invoke({"action": "request_card", "tab": "cards", "card_id": "c3"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            CardRequest.objects.filter(organization_id=str(self.org.pk), card_id="c3", status="requested").exists()
        )

    def test_request_card_via_bot_unknown_card_surfaces_error(self):
        resp = self._invoke({"action": "request_card", "tab": "cards", "card_id": "nope"})
        self.assertEqual(resp.status_code, 200)
        first_block = resp.data["value"]["body"][0]
        self.assertEqual(first_block["style"], "attention")

    def test_request_card_via_bot_requires_permission(self):
        self.admin.perm_access_cards = False
        self.admin.save(update_fields=["perm_access_cards"])
        resp = self._invoke({"action": "request_card", "tab": "cards", "card_id": "c3"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(CardRequest.objects.filter(organization_id=str(self.org.pk), card_id="c3").exists())
        first_block = resp.data["value"]["body"][0]
        self.assertIn("permission", first_block["items"][0]["text"].lower())

    @patch("api.cards_service.get_access_token_for_user", return_value="fake-token")
    @patch("api.teams_messaging.send_channel_adaptive_card", return_value={"ok": True, "message_id": "m1"})
    def test_send_card_now_via_bot(self, mock_send, mock_token):
        self.admin.teams_team_id = "team-1"
        self.org.teams_welcome_channel_id = "chan-1"
        self.admin.save(update_fields=["teams_team_id"])
        self.org.save(update_fields=["teams_welcome_channel_id"])

        resp = self._invoke({"action": "send_card_now", "tab": "cards", "card_id": "c4"})
        self.assertEqual(resp.status_code, 200)
        mock_send.assert_called_once()
        self.assertTrue(
            CardRequest.objects.filter(organization_id=str(self.org.pk), card_id="c4", status="sent").exists()
        )

    def test_schedule_card_via_bot(self):
        future = timezone.now() + timedelta(days=1)
        resp = self._invoke(
            {
                "action": "schedule_card",
                "tab": "cards",
                "scheduleCardId": "c5",
                "scheduleDate": future.strftime("%Y-%m-%d"),
                "scheduleTime": "14:30",
            }
        )
        self.assertEqual(resp.status_code, 200)
        row = CardRequest.objects.get(organization_id=str(self.org.pk), card_id="c5")
        self.assertEqual(row.status, "scheduled")
        self.assertIsNotNone(row.scheduled_at)

    def test_request_new_card_via_bot(self):
        resp = self._invoke(
            {
                "action": "request_new_card",
                "tab": "cards",
                "newCardTitle": "Shadow AI Checklist",
                "newCardDesc": "For unsanctioned tool usage",
            }
        )
        self.assertEqual(resp.status_code, 200)
        from .models import CardCustomRequest

        self.assertTrue(CardCustomRequest.objects.filter(organization_id=str(self.org.pk), title="Shadow AI Checklist").exists())

    def test_add_app_via_bot(self):
        resp = self._invoke(
            {
                "action": "add_app",
                "tab": "ai-apps",
                "app_type": "ai",
                "appName": "Bot-added App",
                "appCategory": "Assistant",
                "appDataAllowed": "internal",
                "appStatus": "approved",
            }
        )
        self.assertEqual(resp.status_code, 200)
        app = RegisteredApp.objects.get(name="Bot-added App")
        self.assertEqual(app.app_type, RegisteredApp.AppType.AI)
        self.assertEqual(app.data_allowed, "internal")

    @patch("api.teams_invites.send_mail_via_graph", return_value={"ok": True})
    @patch("api.teams_invites.add_team_member", return_value={"ok": True})
    @patch("api.teams_invites.resolve_user_by_email", return_value={"id": "aad-123"})
    @patch("api.teams_invites.get_access_token_for_user", return_value="fake-token")
    def test_invite_user_via_bot(self, mock_token, mock_resolve, mock_add, mock_mail):
        resp = self._invoke(
            {"action": "invite_user", "tab": "add-user", "inviteName": "New Person", "inviteEmail": "new.person@northwind.example"}
        )
        self.assertEqual(resp.status_code, 200)
        from .models import Invitation

        self.assertTrue(Invitation.objects.filter(email="new.person@northwind.example").exists())

    def test_unresolvable_actor_cannot_write(self):
        activity = {
            "type": "invoke",
            "name": "adaptiveCard/action",
            "from": {"aadObjectId": "not-a-real-aad-id", "name": "Stranger"},
            "value": {"action": "add_app", "tab": "ai-apps", "app_type": "ai", "appName": "Should Not Save"},
        }
        resp = self.client.post("/api/teams/bot/messages/", activity, format="json")
        self.assertEqual(resp.status_code, 200)
        first_block = resp.data["value"]["body"][0]
        self.assertEqual(first_block["style"], "attention")
        self.assertFalse(RegisteredApp.objects.filter(name="Should Not Save").exists())


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)  # direct path; OTP/captcha tested below
class WebsiteSignupTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.payload = {
            "enroll_as": "individual",
            "first_name": "Alex",
            "last_name": "Morgan",
            "email": f"alex.{uuid.uuid4().hex[:8]}@company.com",
            "password": "CreateA-StrongPass9",
            "confirm_password": "CreateA-StrongPass9",
            "mobile_number": "+15550000000",
            "country": "United States",
            "state": "California",
            "city": "San Francisco",
        }

    def test_individual_signup_returns_tokens(self):
        resp = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertIn("access_token", resp.data)
        self.assertIn("refresh_token", resp.data)
        self.assertEqual(resp.data["token_type"], "Bearer")
        self.assertNotIn("password", resp.data)
        self.assertNotIn("password_hash", resp.data.get("user") or {})
        user = AIDLUser.objects.get(email=self.payload["email"])
        self.assertEqual(user.provider, "website")
        self.assertEqual(user.role, AIDLUser.Role.LEARNER)
        self.assertNotIn("license_class", resp.data.get("user") or {})  # there is no licence class any more
        self.assertTrue(user.check_password(self.payload["password"]))
        self.assertTrue(user.microsoft_id.startswith("local:"))

    def test_organization_signup_creates_org_and_admin(self):
        self.payload["enroll_as"] = "organization"
        self.payload["organization_name"] = f"Northwind {uuid.uuid4().hex[:6]}"
        resp = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        user = AIDLUser.objects.get(email=self.payload["email"])
        self.assertEqual(user.role, AIDLUser.Role.ADMIN)
        self.assertTrue(user.organization_id)
        self.assertEqual(user.organization_name, self.payload["organization_name"])
        self.assertTrue(Organization.objects.filter(pk=user.organization_id).exists())

    def test_duplicate_email_rejected(self):
        first = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(first.status_code, 201, first.content)
        again = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(again.status_code, 400)
        self.assertIn("email", again.data)

    def test_password_complexity_required(self):
        self.payload["password"] = "onlyletters"
        self.payload["confirm_password"] = "onlyletters"
        resp = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(resp.status_code, 400)
        messages = " ".join(resp.data.get("password") or [])
        self.assertIn("uppercase", messages.lower())
        self.assertIn("number", messages.lower())
        self.assertIn("special", messages.lower())

    def test_password_mismatch_rejected(self):
        self.payload["confirm_password"] = "Different-Pass99"
        resp = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("confirm_password", resp.data)

    def test_missing_required_fields_rejected(self):
        resp = self.client.post("/api/auth/signup/", {"email": "only@x.com"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("first_name", resp.data)
        self.assertIn("country", resp.data)   # password is optional (emailed code instead)

    def test_organization_requires_name(self):
        self.payload["enroll_as"] = "organization"
        self.payload["organization_name"] = ""
        resp = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("organization_name", resp.data)

    def test_login_and_me_after_signup(self):
        created = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        login = self.client.post(
            "/api/auth/signin/",
            {
                "enroll_as": "individual",
                "email": self.payload["email"],
                "password": self.payload["password"],
            },
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.content)
        self.assertEqual(login.data["message"], "Signed in successfully.")
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + login.data["access_token"])
        me = self.client.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["email"], self.payload["email"])
        self.assertEqual(me.data["first_name"], "Alex")

    def test_wrong_password_login_rejected(self):
        created = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        resp = self.client.post(
            "/api/auth/signin/",
            {
                "enroll_as": "individual",
                "email": self.payload["email"],
                "password": "Wrong-Password99",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_signin_wrong_enroll_as_rejected(self):
        created = self.client.post("/api/auth/signup/", self.payload, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        resp = self.client.post(
            "/api/auth/signin/",
            {
                "enroll_as": "organization",
                "email": self.payload["email"],
                "password": self.payload["password"],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("enroll_as", resp.data)


class LocationApiTests(SimpleTestCase):
    """Signup-form dropdowns — served from the bundled dataset, no DB."""

    def setUp(self):
        self.client = APIClient()

    def test_countries_list(self):
        resp = self.client.get("/api/locations/countries/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertGreater(resp.data["count"], 200)
        us = next(c for c in resp.data["results"] if c["code"] == "US")
        self.assertEqual(us["name"], "United States")
        self.assertEqual(us["phone_code"], "+1")

    def test_states_by_code_or_name(self):
        by_code = self.client.get("/api/locations/states/", {"country": "us"})
        by_name = self.client.get("/api/locations/states/", {"country": "United States"})
        self.assertEqual(by_code.status_code, 200, by_code.content)
        self.assertEqual(by_code.data["results"], by_name.data["results"])
        self.assertIn({"code": "CA", "name": "California"}, by_code.data["results"])

    def test_cities_for_state(self):
        resp = self.client.get("/api/locations/cities/", {"country": "US", "state": "California"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["state"]["code"], "CA")
        self.assertIn({"name": "San Francisco"}, resp.data["results"])

    def test_missing_params_rejected(self):
        self.assertEqual(self.client.get("/api/locations/states/").status_code, 400)
        resp = self.client.get("/api/locations/cities/", {"country": "US"})
        self.assertEqual(resp.status_code, 400)

    def test_unknown_country_or_state_404(self):
        resp = self.client.get("/api/locations/states/", {"country": "Atlantis"})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.get("/api/locations/cities/", {"country": "US", "state": "Nowhere"})
        self.assertEqual(resp.status_code, 404)


class ApiDocsTests(SimpleTestCase):
    """Swagger UI / ReDoc / OpenAPI schema are served and cover the key APIs."""

    def test_docs_pages_render(self):
        for url in ("/api/docs/", "/api/redoc/"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)

    def test_schema_documents_frontend_apis(self):
        resp = self.client.get("/api/schema/?format=json")
        self.assertEqual(resp.status_code, 200)
        schema = json.loads(resp.content)
        paths = schema["paths"]
        for path in (
            "/api/auth/signup/",
            "/api/auth/signin/",
            "/api/auth/me/",
            "/api/locations/countries/",
            "/api/locations/states/",
            "/api/locations/cities/",
        ):
            self.assertIn(path, paths)
        self.assertEqual(paths["/api/auth/me/"]["get"]["security"], [{"BearerAuth": []}])
        self.assertIn("SignupRequest", schema["components"]["schemas"])


class SlackCardsTests(TestCase):
    """Slack Admin cards + User cards pages (Slack guide sections 8 and 10)."""

    def setUp(self):
        self.org = make_org(name="Secureitlab")
        self.primary = make_user(self.org, full_name="Priya Raman")
        self.learner = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Jordan Ellis")
        self.client = APIClient()

    def _get(self, path, user=None):
        token = f"?token={create_access_token(user)}" if user else ""
        return self.client.get(f"/api/slack/cards/{path}/{token}")

    def test_demo_preview_without_token(self):
        resp = self._get("admin")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Northwind Logistics")
        self.assertNotContains(resp, 'data-tab="policy"')

    def test_bad_token_is_rejected(self):
        resp = self.client.get("/api/slack/cards/admin/?token=nope")
        self.assertEqual(resp.status_code, 401)

    def test_learner_cannot_open_admin_cards(self):
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER)
        self.assertEqual(self._get("admin", learner).status_code, 403)

    def test_primary_admin_sees_every_tab_with_real_data(self):
        resp = self._get("admin", self.primary)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "for Secureitlab")
        self.assertContains(resp, "Welcome to your Admin Center, Priya")
        for tab in ("home", "add-admin", "ai-apps", "it-apps"):
            self.assertContains(resp, f'data-tab="{tab}"')
        self.assertNotContains(resp, 'data-tab="cards"')       # the paid reference cards are gone
        self.assertNotContains(resp, 'id="card-cards"')
        self.assertNotContains(resp, 'data-tab="add-user"')   # users join the channel instead

    def test_invited_admin_sees_only_permitted_tabs(self):
        invited = make_user(
            self.org, perm_approve_apps=False, perm_access_cards=True, perm_create_card=False
        )
        resp = self._get("admin", invited)
        self.assertContains(resp, 'data-tab="home"')
        for tab in ("cards", "add-admin", "ai-apps", "it-apps"):
            self.assertNotContains(resp, f'data-tab="{tab}"')

    def test_user_cards_welcome_and_selected_lights(self):
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Jordan Ellis")
        resp = self.client.get(
            f"/api/slack/cards/user/?token={create_access_token(learner)}&lights=green,amber"
        )
        self.assertContains(resp, "Welcome to AIDL, Jordan!")
        self.assertNotContains(resp, "Acceptable Use")
        self.assertContains(resp, "tl-section green")
        self.assertNotContains(resp, "tl-section red")

    def test_coverage_page_lists_members_with_download(self):
        self.assertEqual(self.client.get("/api/slack/cards/admin/coverage/").status_code, 401)
        resp = self.client.get(f"/api/slack/cards/admin/coverage/?token={create_access_token(self.primary)}")
        self.assertContains(resp, "Coverage report")
        self.assertContains(resp, self.learner.email)          # team member listed
        self.assertNotContains(resp, self.primary.email)       # admins aren't part of the team
        self.assertContains(resp, "coverage.csv?token=")

    def test_private_links_use_https_behind_a_proxy(self):
        from django.test import RequestFactory

        from .slack_interactions import _private_link

        req = RequestFactory().post("/", HTTP_HOST="testserver", HTTP_X_FORWARDED_PROTO="https")
        self.assertTrue(_private_link(req, self.primary, "home").startswith("https://testserver/api/slack/cards/admin/coverage/?token="))

    def test_coverage_csv_requires_admin(self):
        self.assertEqual(self.client.get("/api/slack/cards/admin/coverage.csv").status_code, 401)
        resp = self.client.get(
            f"/api/slack/cards/admin/coverage.csv?token={create_access_token(self.primary)}"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.learner.email, resp.content.decode())
        self.assertNotIn(self.primary.email, resp.content.decode())


class SlackOrganizationBootstrapTests(TestCase):
    def test_workspace_creates_then_reuses_organization(self):
        from .auth_views import _ensure_slack_organization

        profile = {"team_id": "T123", "team_name": "Acme Slack"}
        first = AIDLUser.objects.create(
            microsoft_id="slack:T123:U1", email="a@acme.example", full_name="A",
            enroll_as=AIDLUser.EnrollAs.ORGANIZATION, provider="slack",
        )
        _ensure_slack_organization(first, profile)
        first.refresh_from_db()
        org = Organization.objects.get(slack_team_id="T123")
        self.assertEqual(first.organization_id, str(org.pk))
        self.assertEqual(first.role, AIDLUser.Role.ADMIN)

        second = AIDLUser.objects.create(
            microsoft_id="slack:T123:U2", email="b@acme.example", full_name="B",
            enroll_as=AIDLUser.EnrollAs.ORGANIZATION, provider="slack",
        )
        _ensure_slack_organization(second, {**profile, "team_name": "Renamed"})
        second.refresh_from_db()
        self.assertEqual(second.organization_id, str(org.pk))
        self.assertEqual(Organization.objects.filter(slack_team_id="T123").count(), 1)


class SlackWorkspaceSetupTests(TestCase):
    """Organization login → "Add to Slack" → #aidl + Admin Center card
    (Slack guide sections 6 and 7). Slack's Web API is mocked."""

    INSTALL = {
        "ok": True, "access_token": "xoxb-test", "bot_user_id": "UBOT",
        "team": {"id": "T9", "name": "Acme"}, "authed_user": {"id": "U1"},
    }

    def _fake_api(self, calls):
        def fake(method, token, *, json=None, params=None):
            calls.append((method, json or params))
            if method == "users.info":
                return {"ok": True, "user": {"profile": {"email": "owner@acme.example", "real_name": "Ana Owner", "first_name": "Ana"}}}
            if method == "conversations.create":
                return {"ok": True, "channel": {"id": "C42"}}
            if method == "conversations.info":
                return {"ok": True, "channel": {"id": "C42", "is_archived": False}}
            if method == "chat.postMessage":
                return {"ok": True, "ts": "111.222"}
            return {"ok": True}
        return fake

    def _login(self):
        from .microsoft_auth import create_oauth_state

        state = create_oauth_state("organization")
        return self.client.get(f"/api/auth/slack/callback/?code=abc&state={state}")

    def test_org_login_asks_for_bot_install(self):
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"):
            resp = self.client.get("/api/auth/slack/login/?enroll_as=organization")
        self.assertTrue(resp.json()["auth_url"].startswith("https://slack.com/oauth/v2/authorize"))
        self.assertIn("channels%3Amanage", resp.json()["auth_url"])

    def test_org_login_creates_channel_and_posts_admin_card(self):
        calls = []
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"), \
                patch("api.slack_client.exchange_install_code", return_value=self.INSTALL), \
                patch("api.slack_client.slack_api", side_effect=self._fake_api(calls)):
            resp = self._login()

        self.assertEqual(resp.status_code, 302)
        self.assertIn("slack_url=https%3A%2F%2Fapp.slack.com%2Fclient%2FT9%2FC42", resp["Location"])
        self.assertIn("landed_on=channel", resp["Location"])
        methods = [m for m, _ in calls]
        self.assertIn("conversations.create", methods)
        created = next(body for m, body in calls if m == "conversations.create")
        self.assertTrue(created["is_private"])                     # #aidl is a private channel
        self.assertIn(("conversations.invite", {"channel": "C42", "users": "U1"}), calls)

        post = next(body for m, body in calls if m == "chat.postMessage")
        text = json.dumps(post["blocks"], ensure_ascii=False)
        self.assertIn("AIDL Admin Center", text)
        self.assertIn("aidl_tl_open", text)                        # step 1: the Traffic Light Check
        self.assertIn("aidl_policy_open", text)                    # the steps can be done in any order
        self.assertFalse(any(b.get("block_id") == "aidl_tabs" for b in post["blocks"]))

        org = Organization.objects.get(slack_team_id="T9")
        self.assertEqual(org.slack_channel_id, "C42")
        self.assertNotIn("xoxb-test", org.slack_bot_token)  # stored encrypted
        from .slack_client import bot_token
        self.assertEqual(bot_token(org), "xoxb-test")

    def test_taken_private_name_falls_back_to_next_name(self):
        calls = []
        base = self._fake_api(calls)

        def fake(method, token, *, json=None, params=None):
            if method == "conversations.create" and json["name"] == "aidl":
                calls.append((method, json))
                return {"ok": False, "error": "name_taken"}
            if method == "conversations.list":
                return {"ok": True, "channels": []}  # the taken #aidl is private
            return base(method, token, json=json, params=params)

        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec", SLACK_CHANNEL_NAME="aidl"),                 patch("api.slack_client.exchange_install_code", return_value=self.INSTALL),                 patch("api.slack_client.slack_api", side_effect=fake):
            resp = self._login()
        self.assertIn("landed_on=channel", resp["Location"])
        names = [body["name"] for m, body in calls if m == "conversations.create"]
        self.assertEqual(names, ["aidl", "aidl-app"])

    def test_second_login_reuses_channel_and_updates_card(self):
        calls = []
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"), \
                patch("api.slack_client.exchange_install_code", return_value=self.INSTALL), \
                patch("api.slack_client.slack_api", side_effect=self._fake_api(calls)):
            self._login()
            calls.clear()
            self._login()
        methods = [m for m, _ in calls]
        self.assertNotIn("conversations.create", methods)
        self.assertIn("chat.update", methods)
        self.assertEqual(Organization.objects.filter(slack_team_id="T9").count(), 1)


class SlackSecondInstallTests(TestCase):
    """One Slack workspace = one AIDL organization. Once someone runs it, a colleague who
    uses "Add to Slack" on the website is NOT made an admin: an admin adds them in Slack."""

    def _install(self, slack_id):
        return {"ok": True, "access_token": "xoxb-test", "bot_user_id": "UBOT",
                "team": {"id": "T9", "name": "Acme"}, "authed_user": {"id": slack_id}}

    def _api(self, calls):
        def fake(method, token, *, json=None, params=None):
            calls.append((method, json or params))
            if method == "users.info":
                who = (params or {}).get("user", "U?")
                return {"ok": True, "user": {"profile": {"email": f"{who.lower()}@acme.example",
                                                         "real_name": f"Person {who}"}}}
            if method == "conversations.create":
                return {"ok": True, "channel": {"id": "C42"}}
            if method == "conversations.info":
                return {"ok": True, "channel": {"id": "C42", "is_archived": False}}
            if method == "chat.postMessage":
                return {"ok": True, "ts": "111.222"}
            return {"ok": True}
        return fake

    def _login(self, slack_id, calls):
        from .microsoft_auth import create_oauth_state

        state = create_oauth_state("organization")
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"), \
                patch("api.slack_client.exchange_install_code", return_value=self._install(slack_id)), \
                patch("api.slack_client.slack_api", side_effect=self._api(calls)):
            return self.client.get(f"/api/auth/slack/callback/?code=abc&state={state}")

    def _owner_installs(self):
        calls = []
        resp = self._login("U1", calls)
        self.assertNotIn("error=", resp["Location"], resp["Location"])
        return Organization.objects.get(slack_team_id="T9")

    def test_a_colleague_is_not_made_an_admin(self):
        org = self._owner_installs()
        owner_id = org.owner_user_id
        calls = []
        resp = self._login("U2", calls)
        self.assertIn("error=already_set_up", resp["Location"])
        self.assertIn("Ask+your+AIDL+admin", resp["Location"])
        self.assertNotIn("access_token", resp["Location"])
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="slack:T9:U2").exists())
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(org.pk)).count(), 1)
        org.refresh_from_db()
        self.assertEqual(org.owner_user_id, owner_id)
        self.assertFalse([m for m, _ in calls if m in ("conversations.invite", "chat.postMessage", "chat.update")])

    def test_someone_already_added_as_a_learner_stays_a_learner(self):
        org = self._owner_installs()
        learner = make_user(org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U3", email="u3@acme.example")
        resp = self._login("U3", [])
        self.assertIn("error=already_set_up", resp["Location"])
        self.assertIn("already+part+of", resp["Location"])
        learner.refresh_from_db()
        self.assertEqual(learner.role, AIDLUser.Role.LEARNER)

    def test_the_owner_and_other_admins_can_install_again(self):
        org = self._owner_installs()
        second = make_user(org, microsoft_id="slack:T9:U4", email="u4@acme.example")  # added by the owner
        for slack_id in ("U1", "U4"):
            resp = self._login(slack_id, [])
            self.assertNotIn("error=", resp["Location"], resp["Location"])
            self.assertIn("access_token", resp["Location"])
        org.refresh_from_db()
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN).count(), 2)
        second.refresh_from_db()
        self.assertEqual(second.role, AIDLUser.Role.ADMIN)

    def test_a_workspace_with_no_admin_left_can_be_taken_over(self):
        org = self._owner_installs()
        AIDLUser.objects.filter(organization_id=str(org.pk)).update(role=AIDLUser.Role.LEARNER)
        resp = self._login("U5", [])
        self.assertNotIn("error=", resp["Location"], resp["Location"])
        self.assertTrue(AIDLUser.objects.filter(microsoft_id="slack:T9:U5", role=AIDLUser.Role.ADMIN).exists())

    def test_another_workspace_is_a_separate_organization(self):
        self._owner_installs()
        from .microsoft_auth import create_oauth_state

        other = {"ok": True, "access_token": "xoxb-other", "bot_user_id": "UBOT",
                 "team": {"id": "T7", "name": "Other Co"}, "authed_user": {"id": "U1"}}
        state = create_oauth_state("organization")
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"), \
                patch("api.slack_client.exchange_install_code", return_value=other), \
                patch("api.slack_client.slack_api", side_effect=self._api([])):
            resp = self.client.get(f"/api/auth/slack/callback/?code=abc&state={state}")
        self.assertNotIn("error=", resp["Location"], resp["Location"])
        self.assertEqual(Organization.objects.filter(slack_team_id__in=["T9", "T7"]).count(), 2)


class SlackInteractionsTests(TestCase):
    SECRET = "shh"

    def setUp(self):
        self.org = make_org(slack_team_id="T9")
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Ana Owner")

    def _post(self, action, user_id="U1", secret=None):
        import hashlib, hmac, time
        from urllib.parse import urlencode

        payload = {
            "type": "block_actions", "team": {"id": "T9"}, "user": {"id": user_id},
            "response_url": "https://hooks.slack.test/r", "container": {"is_ephemeral": False},
            "actions": [action],
        }
        body = urlencode({"payload": json.dumps(payload)})
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new((secret or self.SECRET).encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), patch("api.slack_interactions.requests.post") as post:
            resp = self.client.post(
                "/api/slack/interactions/", body, content_type="application/x-www-form-urlencoded",
                HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig,
            )
        return resp, post

    def test_bad_signature_rejected(self):
        resp, post = self._post({"action_id": "aidl_tab_cards", "value": "cards"}, secret="wrong")
        self.assertEqual(resp.status_code, 401)
        post.assert_not_called()

    def test_tab_outside_permissions_is_refused(self):
        make_user(self.org, microsoft_id="slack:T9:U2", perm_approve_apps=False, perm_access_cards=True, perm_create_card=False)
        _resp, post = self._post({"action_id": "aidl_tab_ai-apps", "value": "ai-apps"}, user_id="U2")
        self.assertIn("permissions don't include", post.call_args.kwargs["json"]["text"])

    def test_non_admin_is_refused(self):
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U3")
        _resp, post = self._post({"action_id": "aidl_tab_home", "value": "home"}, user_id="U3")
        self.assertIn("only available to AIDL admins", post.call_args.kwargs["json"]["text"])

    def _slash(self, team="T9", user_id="U1", secret=None):
        import hashlib, hmac, time
        from urllib.parse import urlencode

        body = urlencode({"command": "/aidl", "text": "", "team_id": team, "user_id": user_id, "api_app_id": "A77"})
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new((secret or self.SECRET).encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), \
                patch("api.admin_home.publish_for") as publish:
            resp = self.client.post(
                "/api/slack/interactions/", body, content_type="application/x-www-form-urlencoded",
                HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig,
            )
        return resp, publish

    def test_slash_command_points_admin_to_admin_center(self):
        resp, publish = self._slash()
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["response_type"], "ephemeral")
        self.assertIn("Admin Center", body["text"])
        button = body["blocks"][1]["elements"][0]
        self.assertEqual(button["url"], "https://slack.com/app_redirect?app=A77&team=T9")
        publish.assert_called_once()

    def test_slash_command_for_learner_and_unknown_workspace(self):
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U3")
        resp, _ = self._slash(user_id="U3")
        self.assertIn("licence progress", resp.json()["text"])
        resp, publish = self._slash(team="T404")
        self.assertIn("isn't set up", resp.json()["text"])
        publish.assert_not_called()

    def test_slash_command_needs_signature(self):
        resp, publish = self._slash(secret="wrong")
        self.assertEqual(resp.status_code, 401)
        publish.assert_not_called()


ALL_ANSWERS = {
    "ai_policy": "No, not yet",
    "approved_tools": "Only company-approved tools",
    "confidential_data": "Never",
    "human_review": "Always",
    "disclosure": "Yes, always",
    "regulation": "DPDP Act (India)",
    "incident_reporting": "Through HR",
    "training_frequency": "Every quarter",
}


class PolicyAnswersTests(TestCase):
    """Slack guide 4.7 (saving answers) and 7.3 (answers → card data)."""

    def setUp(self):
        self.org = make_org()
        self.admin = make_user(self.org)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(self.admin))

    def test_save_and_read_answers(self):
        resp = self.client.post("/api/org/policy-answers/", {"answers": ALL_ANSWERS}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["policy_completed"])
        self.assertEqual(self.client.get("/api/org/policy-answers/").data["answers"], ALL_ANSWERS)
        me = self.client.get("/api/auth/me/")
        self.assertTrue(me.data["policy_completed"])

    def test_incomplete_answers_rejected(self):
        partial = dict(ALL_ANSWERS, regulation="Mars law")
        resp = self.client.post("/api/org/policy-answers/", {"answers": partial}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("regulation", resp.data)

    def test_learner_cannot_change_answers(self):
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + create_access_token(learner))
        self.assertEqual(client.post("/api/org/policy-answers/", {"answers": ALL_ANSWERS}, format="json").status_code, 403)

    def test_answers_travel_through_slack_login_state(self):
        with self.settings(SLACK_CLIENT_ID="cid", SLACK_CLIENT_SECRET="sec"):
            resp = self.client.get("/api/auth/slack/login/", {"enroll_as": "organization", "policy": json.dumps(ALL_ANSWERS)})
        self.assertEqual(resp.status_code, 200)
        from .models import OAuthState
        self.assertEqual(json.loads(OAuthState.objects.get(state=resp.data["state"]).payload)["policy_answers"], ALL_ANSWERS)

    def test_answers_change_the_cards(self):
        from .org_policy import save_answers
        from .slack_cards import build_admin_cards_context, build_user_cards_context

        save_answers(self.org, ALL_ANSWERS)
        d = build_admin_cards_context(self.admin)
        cards = {c["id"]: c for c in d["cards"]}
        self.assertEqual(d["aup_display"], "—")                               # no written policy
        self.assertEqual(cards["c0"]["state"], "unavailable")
        self.assertEqual([c["id"] for c in d["cards"][:2]], ["c7", "c8"])      # recommended first
        self.assertIn("the DPDP Act", cards["c5"]["desc"])
        self.assertIn("HR", cards["c9"]["desc"])
        self.assertEqual(d["ai_apps"][0]["status"], "Prohibited")              # consumer chatbots first
        self.assertIn("consumer", d["ai_apps"][0]["name"].lower())

        learner = make_user(self.org, role=AIDLUser.Role.LEARNER)
        u = build_user_cards_context(learner)
        driver = next(r for r in u["highway_code"] if r["shape"] == "yield")
        self.assertTrue(driver["text"].endswith("Say when AI helped."))
        red = next(l for l in u["lights"] if l["id"] == "red")
        self.assertIn("All confidential and customer data", red["items"])
        self.assertEqual(u["training_note"], "Refresher reminder every 3 months")

    def test_other_answers(self):
        from .org_policy import save_answers
        from .slack_cards import build_admin_cards_context

        save_answers(self.org, dict(ALL_ANSWERS, ai_policy="Yes, but still a draft",
                                    approved_tools="Any public AI tool",
                                    confidential_data="Only in approved enterprise tools",
                                    human_review="No, it is optional"))
        d = build_admin_cards_context(self.admin)
        cards = {c["id"]: c for c in d["cards"]}
        self.assertIn("Draft", cards["c0"]["kicker"])
        self.assertNotIn("unreviewed", cards["c3"]["desc"])
        self.assertEqual([a["name"] for a in d["ai_apps"][:3]], ["ChatGPT", "Claude", "Gemini"])
        self.assertTrue(all(a["data_allowed"] in ("Public only", "Internal", "Internal + Confidential")
                            for a in d["ai_apps"] if a["status"] == "Approved"))


class SlackMultiWorkspaceTests(TestCase):
    """Any company can install AIDL — each Slack workspace is its own org."""

    def _user(self, uid, team):
        return AIDLUser.objects.create(
            microsoft_id=f"slack:{team}:{uid}", email=f"{uid}@{team}.example", full_name=uid,
            enroll_as=AIDLUser.EnrollAs.ORGANIZATION, provider="slack",
        )

    def test_same_workspace_name_gets_separate_orgs(self):
        from .auth_views import _ensure_slack_organization

        a = _ensure_slack_organization(self._user("U1", "TA"), {"team_id": "TA", "team_name": "Acme"})
        b = _ensure_slack_organization(self._user("U2", "TB"), {"team_id": "TB", "team_name": "Acme"})
        self.assertNotEqual(a.pk, b.pk)
        self.assertEqual((a.slack_team_id, b.slack_team_id), ("TA", "TB"))

    def test_second_workspace_never_takes_over_the_first(self):
        from .auth_views import _ensure_slack_organization

        user = self._user("U1", "TA")
        first = _ensure_slack_organization(user, {"team_id": "TA", "team_name": "Acme"})
        second = _ensure_slack_organization(user, {"team_id": "TB", "team_name": "Acme Labs"})
        first.refresh_from_db()
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(first.slack_team_id, "TA")

    def test_existing_website_org_gets_its_workspace_linked(self):
        from .auth_views import _ensure_slack_organization

        org = make_org(name="Globex")
        user = make_user(org, microsoft_id="slack:TG:U9")
        linked = _ensure_slack_organization(user, {"team_id": "TG", "team_name": "Globex HQ"})
        self.assertEqual(linked.pk, org.pk)
        self.assertEqual(Organization.objects.get(pk=org.pk).slack_team_id, "TG")


class SlackModalTests(TestCase):
    """Admin card forms as Slack modals (guide 8.2–8.6, 9). Slack API mocked."""

    SECRET = "shh"

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_token=encrypt_token("xoxb-t"))
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append((method, json or params))
        if method in ("users.lookupByEmail", "users.info"):
            email = (params or {}).get("email", "rahul@acme.example")
            if email == "stranger@nowhere.example":
                return {"ok": False, "error": "users_not_found"}
            return {"ok": True, "user": {"id": "U7", "profile": {"email": email, "real_name": "Rahul K"}}}
        return {"ok": True, "ts": "1.2"}

    def _post(self, payload):
        import hashlib
        import hmac
        import time
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"}, "trigger_id": "trig", **payload}
        body = urlencode({"payload": json.dumps(payload)})
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(self.SECRET.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), \
                patch("api.slack_client.slack_api", side_effect=self._fake), \
                patch("requests.post") as http:
            http.return_value.status_code = 200
            self.http = http  # every outgoing HTTP POST (response_url replies, file upload)
            return self.client.post("/api/slack/interactions/", body, content_type="application/x-www-form-urlencoded",
                                    HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig)

    def _submit(self, callback, values, meta=None):
        view = {"callback_id": callback, "private_metadata": json.dumps(meta or {"channel_id": "C42"}),
                "blocks": [{"type": "input", "block_id": next(iter(values), "name")}],
                "state": {"values": {k: {"v": v} for k, v in values.items()}}}
        return self._post({"type": "view_submission", "view": view})

    def test_send_admin_invite_opens_a_modal(self):
        self._post({"type": "block_actions", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_open_add-admin", "value": "add-admin"}]})
        opened = [body for m, body in self.calls if m == "views.open"]
        self.assertEqual(opened[0]["trigger_id"], "trig")              # Loading… popup at once
        self.assertEqual(_shown_views(self.calls)[0]["callback_id"], "aidl_add_admin")

    def test_add_admin_saves_permissions_and_onboards(self):
        resp = self._submit("aidl_add_admin", {
            "email": {"value": "rahul@acme.example"},
            "perms": {"selected_options": [{"value": "access_cards"}]},
        })
        self.assertEqual(resp.json(), {"response_action": "clear"})
        rahul = AIDLUser.objects.get(microsoft_id="slack:T9:U7")
        self.assertEqual(rahul.role, AIDLUser.Role.ADMIN)
        self.assertEqual((rahul.perm_approve_apps, rahul.perm_access_cards), (False, True))
        methods = [m for m, _ in self.calls]
        self.assertIn("conversations.invite", methods)
        self.assertIn("chat.postEphemeral", methods)
        dm = next(b for m, b in self.calls if m == "chat.postMessage" and b["channel"] == "U7")
        self.assertIn("added you as an AIDL admin", dm["text"])

    def test_add_admin_conditions(self):
        resp = self._submit("aidl_add_admin", {"email": {"value": ""}})
        self.assertIn("email", resp.json()["errors"])
        resp = self._submit("aidl_add_admin", {"email": {"value": "stranger@nowhere.example"}})
        self.assertIn("isn't in your Slack workspace", resp.json()["errors"]["email"])
        self.org.admin_seat_limit = 1
        self.org.save()
        resp = self._submit("aidl_add_admin", {"email": {"value": "rahul@acme.example"}})
        self.assertIn("no seats left", resp.json()["errors"]["email"])

    def test_add_app_saves_to_registry(self):
        resp = self._submit("aidl_add_app", {
            "name": {"value": "Perplexity"},
            "category": {"selected_option": {"value": "Research & Search"}},
            "data": {"selected_option": {"value": "Internal"}},
            "status": {"selected_option": {"value": "Prohibited"}},
        }, meta={"channel_id": "C42", "kind": "ai"})
        self.assertEqual(resp.json(), {"response_action": "clear"})
        app = RegisteredApp.objects.get(organization_id=str(self.org.pk), name="Perplexity")
        self.assertEqual((app.app_type, app.status, app.data_allowed), ("ai", "rejected", "internal"))

    def test_export_opens_popup_and_dms_the_csv(self):
        def fake(method, token, *, json=None, params=None):
            self.calls.append((method, json or params))
            if method == "conversations.open":
                return {"ok": True, "channel": {"id": "D1"}}
            if method == "files.getUploadURLExternal":
                return {"ok": True, "upload_url": "https://files.slack.test/up", "file_id": "F1"}
            if method == "views.open":
                return {"ok": True, "view": {"id": "V1"}}
            if method == "files.info":
                return {"ok": True, "file": {"url_private_download": "https://files.slack.com/files-pri/T9-F1/download/aidl-coverage.csv"}}
            return {"ok": True}

        self._fake = fake
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Jordan Ellis")
        self._post({"type": "block_actions", "channel": {"id": "C42"}, "response_url": "https://hooks.slack.test/r",
                    "actions": [{"action_id": "aidl_open_home", "value": "home"}]})
        self.assertEqual(next(b for m, b in self.calls if m == "views.open")["view"]["callback_id"], "aidl_loading")
        opened = {"view": _shown_views(self.calls)[0]}
        self.assertEqual(opened["view"]["callback_id"], "aidl_coverage")
        self.assertIn(learner.email, json.dumps(opened["view"]["blocks"]))
        self.assertNotIn(self.admin.email, json.dumps(opened["view"]["blocks"]))
        upload = next(c for c in self.http.call_args_list if c.args and c.args[0] == "https://files.slack.test/up")
        self.assertIn(b"name,email,role", upload.kwargs["data"])
        done = next(b for m, b in self.calls if m == "files.completeUploadExternal")
        self.assertEqual(done["channel_id"], "D1")
        self.assertEqual(done["files"][0]["id"], "F1")
        self.assertIn("/api/slack/cards/admin/coverage.csv?token=", json.dumps(opened["view"]["blocks"]))
        # only the Loading… popup being filled in — the DM copy worked, no note added
        self.assertEqual(len([b for m, b in self.calls if m == "views.update"]), 1)

    def test_export_without_files_scope_explains_the_fix(self):
        def fake(method, token, *, json=None, params=None):
            self.calls.append((method, json or params))
            if method == "conversations.open":
                return {"ok": True, "channel": {"id": "D1"}}
            if method == "files.getUploadURLExternal":
                return {"ok": False, "error": "missing_scope"}
            if method == "views.open":
                return {"ok": True, "view": {"id": "V1"}}
            return {"ok": True}

        self._fake = fake
        import hashlib, hmac, time
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"}, "trigger_id": "t",
                   "channel": {"id": "C42"}, "response_url": "https://hooks.slack.test/r",
                   "actions": [{"action_id": "aidl_open_home", "value": "home"}]}
        body = urlencode({"payload": json.dumps(payload)})
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(self.SECRET.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), \
                patch("api.slack_client.slack_api", side_effect=fake), \
                patch("api.slack_interactions.requests.post") as reply:
            self.client.post("/api/slack/interactions/", body, content_type="application/x-www-form-urlencoded",
                             HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig)
        updated = [b for m, b in self.calls if m == "views.update"][-1]
        self.assertIn("files:write", json.dumps(updated["view"]["blocks"]))

    def test_full_highway_code_opens_for_any_member(self):
        self._post({"type": "block_actions", "user": {"id": "U99", "team_id": "T9"},  # not an AIDL admin
                    "actions": [{"action_id": "aidl_hc_full", "value": "full"}]})
        opened = next(b for m, b in self.calls if m == "views.open")
        text = json.dumps(opened["view"])
        self.assertIn("Reference only", text)
        self.assertIn("Mind What You Share", text)

    def test_rating_counts_once_per_person(self):
        from .models import TrafficLightRating

        message = {"ts": "111.1", "text": "Traffic Light Check",
                   "blocks": [{"type": "actions", "block_id": "aidl_rate", "elements": []}]}
        vote = {"type": "block_actions", "user": {"id": "U5", "team_id": "T9"}, "channel": {"id": "C42"},
                "message": message, "response_url": "https://hooks.slack.test/r",
                "actions": [{"action_id": "aidl_rate_like", "value": "like"}]}
        self._post(vote)
        rating = TrafficLightRating.objects.get()
        self.assertEqual(rating.likes, 129)
        update = next(b for m, b in self.calls if m == "chat.update")
        self.assertIn("👍 129", json.dumps(update["blocks"], ensure_ascii=False))
        self.assertIn("Thanks for the feedback", self.http.call_args.kwargs["json"]["text"])

        self._post(vote)  # same person again
        self.assertEqual(TrafficLightRating.objects.get().likes, 129)
        self.assertIn("already rated", self.http.call_args.kwargs["json"]["text"])

    def test_user_tab_switches_the_dashboard_message(self):
        from .admin_setup import update

        update(self.org, traffic_light_sent="2026-10-09T10:00:00")
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5", full_name="Jordan Ellis",
                  licence_issued=True, licence_number="AIDL-L-0455-2210")
        self._post({"type": "block_actions", "user": {"id": "U5", "team_id": "T9"},
                    "container": {"channel_id": "D5", "message_ts": "222.2"},
                    "actions": [{"action_id": "aidl_utab_traffic-light", "value": "traffic-light"}]})
        update = next(b for m, b in self.calls if m == "chat.update")
        self.assertEqual((update["channel"], update["ts"]), ("D5", "222.2"))
        text = json.dumps(update["blocks"], ensure_ascii=False)
        self.assertIn("Traffic Light Check", text)
        self.assertIn("RED · STOP", text)            # lights come from the policy, not the admin
        self.assertIn("aidl_utab_home", text)

    def test_invited_admin_without_permission_is_refused(self):
        make_user(self.org, microsoft_id="slack:T9:U2", perm_approve_apps=False, perm_access_cards=False, perm_create_card=False)
        view = {"callback_id": "aidl_add_app", "private_metadata": json.dumps({"kind": "ai"}),
                "blocks": [{"type": "input", "block_id": "name"}], "state": {"values": {"name": {"v": {"value": "X"}}}}}
        resp = self._post({"type": "view_submission", "user": {"id": "U2", "team_id": "T9"}, "view": view})
        self.assertIn("permissions", resp.json()["errors"]["name"])


class SlackDmFallbackTests(TestCase):
    """If the Slack app can't DM (e.g. its Messages tab is off), the user still
    sees their cards privately in the channel and the admin is told why."""

    def test_blocked_dm_falls_back_to_channel_and_warns_admin(self):
        from .slack_client import encrypt_token
        from .slack_onboarding import onboard_member

        org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_token=encrypt_token("xoxb-t"))
        admin = make_user(org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        calls = []

        def fake(method, token, *, json=None, params=None):
            calls.append((method, json))
            if method == "users.info":
                return {"ok": True, "user": {"id": "U7", "profile": {"email": "anshul@acme.example", "real_name": "Anshul Chutani"}}}
            if method == "chat.postMessage":
                return {"ok": False, "error": "messages_tab_disabled"}
            return {"ok": True}

        with patch("api.slack_client.slack_api", side_effect=fake):
            self.assertEqual(onboard_member(org, "U7"), "onboarded")

        shown = [b["text"] for m, b in calls if m == "chat.postEphemeral" and b["user"] == "U7"]
        self.assertEqual(shown, ["Welcome to AIDL, Anshul!"])
        warning = next(b["text"] for m, b in calls if m == "chat.postEphemeral" and b["user"] == "U1")
        self.assertIn("Messages tab", warning)


class SlackHomeVisualTests(TestCase):
    """Admin Home card in the approved layout (aidl_admin_home.json)."""

    def setUp(self):
        self.org = make_org(name="Secureitlab")
        self.admin = make_user(self.org, full_name="Priya Raman")
        make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Jordan Ellis")  # hasn't signed the AUP

    def _blocks(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        return admin_card_blocks(build_admin_cards_context(self.admin), "home")

    def test_home_layout_matches_design(self):
        """Step-by-step Admin Center: no tab bar; finished steps collapse."""
        _answer_policy(self.org)
        blocks = self._blocks()
        self.assertEqual(blocks[0]["text"]["text"], "AIDL Admin Center")
        self.assertFalse(any(b.get("block_id") == "aidl_tabs" for b in blocks))
        text = json.dumps(blocks, ensure_ascii=False)
        for label in ("Signed in as *Priya*", "Welcome, Priya.", "1 of 5 setup steps done",
                      "*1 · Traffic Light Check*  ·  _Next_", "*2 · The Highway Code*  ·  _To do_",
                      "✅  *3 · Your AI policy*  ·  _Done_\\n14 of 14 policy cards approved", "goes out when you start the programme",
                      "From your AI policy: *0* of 6 approved", "aidl_aup_view", "aidl_tab_ai-apps", "aidl_tab_it-apps",
                      "*4 · Your team*  ·  _To do_\\nNobody added yet", "aidl_open_add-admin",
                      "*5 · Start the programme*  ·  _To do_"):
            self.assertIn(label, text)

    def test_send_reminders_dms_unsigned_members(self):
        from .slack_client import encrypt_token
        from .slack_interactions import _send_aup_reminders

        self.org.slack_team_id = "T9"
        self.org.slack_channel_id = "C42"
        self.org.slack_bot_token = encrypt_token("xoxb-t")
        self.org.save()
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U7", aup_signed=False)
        make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U8", aup_signed=True)
        calls = []
        with self.settings(SLACK_REPLY_SYNC=True), \
                patch("api.slack_client.slack_api", side_effect=lambda m, t, **k: calls.append((m, k.get("json"))) or {"ok": True}), \
                patch("api.slack_interactions.requests.post") as reply:
            reply.return_value.status_code = 200
            reply.return_value.text = "ok"
            _send_aup_reminders(self.org, self.admin, "https://hooks.slack.test/r")
        dms = [j["channel"] for m, j in calls if m == "chat.postMessage"]
        self.assertEqual(dms, ["U7"])
        self.assertIn("reminder sent to 1", reply.call_args.kwargs["json"]["text"])


class SlackOnboardingTests(TestCase):
    """Joining the AIDL channel onboards the user; accepting the Highway Code
    and the Traffic Light Check issues the Learner licence automatically."""

    SECRET = "shh"

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), seats_purchased=5)
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append((method, json or params))
        if method == "users.info":
            uid = (params or {}).get("user")
            if uid == "UB0T2":
                return {"ok": True, "user": {"id": uid, "is_bot": True, "profile": {}}}
            return {"ok": True, "user": {"id": uid, "profile": {"email": f"{uid.lower()}@acme.example", "real_name": "Jordan Ellis"}}}
        return {"ok": True, "ts": "1.1"}

    def _signed(self, path, body, content_type, extra=None):
        import hashlib
        import hmac
        import time

        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(self.SECRET.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), \
                patch("api.slack_client.slack_api", side_effect=self._fake), patch("requests.post") as http:
            http.return_value.status_code = 200
            http.return_value.text = "ok"
            return self.client.post(path, body, content_type=content_type,
                                    HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig, **(extra or {}))

    def _event(self, user, channel="C42", extra=None):
        body = json.dumps({"type": "event_callback", "team_id": "T9",
                           "event": {"type": "member_joined_channel", "user": user, "channel": channel}})
        return self._signed("/api/slack/events/", body, "application/json", extra)

    def _click(self, user, item):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"},
                   "container": {"channel_id": "D7", "message_ts": "9.9"},
                   "actions": [{"action_id": f"aidl_ack_{item}", "value": item}]}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def test_url_verification(self):
        resp = self._signed("/api/slack/events/", json.dumps({"type": "url_verification", "challenge": "abc"}),
                            "application/json")
        self.assertEqual(resp.json(), {"challenge": "abc"})

    def test_bad_signature_rejected(self):
        resp = self.client.post("/api/slack/events/", "{}", content_type="application/json",
                                HTTP_X_SLACK_REQUEST_TIMESTAMP="1", HTTP_X_SLACK_SIGNATURE="v0=bad")
        self.assertEqual(resp.status_code, 401)

    def test_joining_the_channel_onboards_the_user(self):
        _answer_policy(self.org)
        self._event("U7")
        user = AIDLUser.objects.get(microsoft_id="slack:T9:U7")
        self.assertEqual((user.role, user.organization_id), (AIDLUser.Role.LEARNER, str(self.org.pk)))
        self.assertFalse(user.licence_issued)                 # earned later, not on join
        self.assertIsNotNone(user.slack_onboarded_at)
        dms = [b for m, b in self.calls if m == "chat.postMessage" and b["channel"] == "U7"]
        self.assertEqual([d["text"] for d in dms], ["Welcome to AIDL, Jordan!"])   # programme not started yet

    def test_joiner_gets_cards_the_admin_already_sent(self):
        from .admin_setup import update

        _answer_policy(self.org)
        update(self.org, flow_started="2026-10-09T10:00:00")      # the admin started the programme
        self._event("U7")
        dms = [b for m, b in self.calls if m == "chat.postMessage" and b["channel"] == "U7"]
        self.assertEqual(len(dms), 1)
        self.assertIn("aidl_flow_start", json.dumps(dms[0]))       # the design's Welcome card

    def test_rejoin_bots_other_channels_and_retries_are_ignored(self):
        self._event("U7")
        self.calls.clear()
        self._event("U7")                                     # rejoin
        self._event("UB0T2")                                  # a bot
        self._event("U8", channel="C99")                      # another channel
        self._event("U9", extra={"HTTP_X_SLACK_RETRY_NUM": "1"})  # Slack retry
        self.assertFalse([b for m, b in self.calls if m == "chat.postMessage"])
        self.assertFalse(AIDLUser.objects.filter(microsoft_id__in=["slack:T9:U8", "slack:T9:U9"]).exists())

    def test_acknowledging_both_issues_the_learner_licence(self):
        _answer_policy(self.org)                              # the admin approved policy cards
        self._event("U7")
        self._click("U7", "highway_code")
        user = AIDLUser.objects.get(microsoft_id="slack:T9:U7")
        self.assertFalse(user.licence_issued)                 # one of two done
        self._click("U7", "highway_code")                     # double click — no effect
        self._click("U7", "traffic_light")                    # the card's question comes first
        from .models import Acknowledgement

        self.assertFalse(Acknowledgement.objects.filter(user_id=str(user.pk), item="traffic_light").exists())
        _pass_check(user, self.org)
        self._click("U7", "traffic_light")
        user.refresh_from_db()
        self.assertFalse(user.licence_issued)                 # AUP points still missing
        _accept_aup(user, self.org)
        self._click("U7", "traffic_light")                    # any acceptance re-checks the licence
        user.refresh_from_db()
        self.assertTrue(user.licence_issued)
        self.assertRegex(user.licence_number, r"^AIDL-\d{4}-\d{4}$")
        # The learner's own message (the channel's Admin Center is redrawn too, after the licence).
        update = [b for m, b in self.calls if m == "chat.update" and b["channel"] != self.org.slack_channel_id][-1]
        self.assertIn("Your AI Driving Licence", json.dumps(update["blocks"], ensure_ascii=False))
        self.assertTrue(any(m == "chat.postMessage" and "Your AI Driving Licence is ready" in b["text"] for m, b in self.calls))

    def test_no_free_seat_keeps_the_licence_waiting_and_tells_the_admin(self):
        # e.g. the plan was reduced after people joined
        self.org.plan = "basic"
        self.org.save()
        self._event("U7")
        self.org.seats_purchased = 0
        self.org.save()
        _accept_aup(AIDLUser.objects.get(microsoft_id="slack:T9:U7"), self.org)
        _pass_check(AIDLUser.objects.get(microsoft_id="slack:T9:U7"), self.org)
        self._click("U7", "highway_code")
        self._click("U7", "traffic_light")
        self.assertFalse(AIDLUser.objects.get(microsoft_id="slack:T9:U7").licence_issued)
        self.assertTrue(any(m == "chat.postMessage" and b["channel"] == "U1" and "no free license seats" in b["text"]
                            for m, b in self.calls))

    def test_admin_center_has_no_add_user(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        text = json.dumps(admin_card_blocks(build_admin_cards_context(self.admin), "home"))
        self.assertNotIn("add-user", text)
        self.assertNotIn("aidl_tabs", text)


class PolicyProgressLineTests(TestCase):
    """Policy cards are sent a topic at a time. Step 6 must say how many were sent and how many of those
    people agreed to, not show "0/1" because the whole policy isn't out yet."""

    def setUp(self):
        from . import aup_store, policy_cards

        self.org = make_org(name="Secureitlab", seats_purchased=10)
        self.admin = make_user(self.org, full_name="Priya Raman")
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Anshul")
        _answer_policy(self.org)                                   # 14 cards approved...
        self.later = (timezone.localdate() + timedelta(days=5)).isoformat()
        a = {"answers": aup_store.answers(self.org, with_tools=False), "fills": dict(AUP_FILLS), "tools": []}
        for n in range(5, 15):                                     # ...but only 1 to 4 are due so far
            policy_cards.approve(self.org, None, n, a, self.later, deliver=False)
        self.a = a

    def _step_six(self):
        from .admin_setup import update
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        update(self.org, flow_started="2026-10-09")
        return json.dumps(admin_card_blocks(build_admin_cards_context(self.admin), "home"), ensure_ascii=False)

    def _agree(self, *points):
        from . import aup_store
        from .licensing import acknowledge

        self.org.refresh_from_db()
        for n in points:
            acknowledge(self.member, aup_store.point_item(n), aup_store.card_version(self.org, n))

    def test_partial_policy_reads_as_progress_not_as_a_failure(self):
        self._agree(1, 2, 3)
        home = self._step_six()
        self.assertIn("AI policy cards: *4 of 14* sent", home)
        self.assertIn("*3 of 4* agreed", home)
        self.assertIn("1 person × 4 cards", home)                  # the note says what the number is counted against
        self.assertNotIn("policy cards: *0/1*", home)
        self.assertNotIn("AUP acknowledgement", home)

    def test_the_numbers_move_when_people_agree_and_when_more_cards_go_out(self):
        from . import policy_cards

        self._agree(1, 2, 3)
        self._agree(4)
        self.assertIn("*4 of 4* agreed", self._step_six())
        policy_cards.approve(self.org, None, 5, self.a, "", deliver=False)   # card 5 goes out
        home = self._step_six()
        self.assertIn("*5 of 14* sent", home)
        self.assertIn("*4 of 5* agreed", home)

    def test_more_people_count_every_agreement(self):
        other = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Yash")
        self._agree(1, 2)
        from . import aup_store
        from .licensing import acknowledge

        acknowledge(other, aup_store.point_item(1), aup_store.card_version(self.org, 1))
        home = self._step_six()
        self.assertIn("*3 of 8* agreed", home)                    # 2 people x 4 cards, 3 agreements
        self.assertIn("2 people × 4 cards", home)

    def test_no_cards_sent_yet_is_not_shown_as_zero_of_zero(self):
        from . import policy_cards

        for n in range(1, 5):
            policy_cards.approve(self.org, None, n, self.a, self.later, deliver=False)
        home = self._step_six()
        self.assertIn("AI policy cards: *0 of 14* sent", home)
        self.assertNotIn("0 of 0", home)


class AdminProgressViewTests(TestCase):
    """Admin progress: the Home summary (step 6), the Remove people popup, coverage columns."""

    def setUp(self):
        from .models import Acknowledgement

        self.org = make_org(name="Secureitlab", seats_purchased=10)
        self.admin = make_user(self.org, full_name="Priya Raman")
        self.done = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Anshul", licence_issued=True,
                              licence_number="AIDL-L-0001-0001")
        self.legacy = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Yash", licence_issued=True,
                                licence_number="AIDL-L-0002-0002")
        self.half = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Jordan")
        for item in ("highway_code", "traffic_light"):
            Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(self.done.pk), item=item, version="v1")
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(self.half.pk), item="highway_code", version="v1")
        _accept_aup(self.done, self.org)

    @override_settings(LICENCE_HOLD_FROM="2999-01-01")  # the cards here are approved "today"
    def test_statuses_and_counts(self):
        from .licensing import team_progress

        t = team_progress(self.org)
        status = {r["name"]: r["status"] for r in t["rows"]}
        self.assertEqual(status, {"Anshul": "licensed", "Yash": "legacy", "Jordan": "in_progress"})  # no admins
        self.assertEqual((t["members"], t["highway_code"], t["traffic_light"], t["licensed"], t["legacy"]),
                         (3, 2, 1, 2, 1))

    def test_home_card_shows_team_progress(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        from .licensing import team_progress

        t = team_progress(self.org)                       # admin not counted
        self.assertEqual((t["members"], t["highway_code"], t["traffic_light"], t["licensed"]), (3, 2, 1, 2))

    def _step_six(self):
        from .admin_setup import update
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        update(self.org, flow_started="2026-10-09")        # step 6 shows once the programme has started
        return json.dumps(admin_card_blocks(build_admin_cards_context(self.admin), "home"), ensure_ascii=False)

    def test_step_six_shows_team_totals_without_a_progress_popup(self):
        from .licensing import acknowledge

        home = self._step_six()
        for part in ("Licences issued *2/3*", "AI policy cards: *14 of 14* sent", "*14 of 42* agreed",
                     "Highway Code accepted *2/3*", "Traffic Light Check accepted *1/3*", "aidl_open_home",
                     "aidl_ack_alerts"):
            self.assertIn(part, home)
        self.assertNotIn("AUP acknowledgement", home)         # it read as "someone hasn't accepted the policy"
        self.assertNotIn("is counted against the cards sent so far", home)   # all 14 sent: nothing to explain
        self.assertNotIn("aidl_team_progress", home)
        self.assertNotIn("View team progress", home)
        for name in ("Anshul", "Yash", "Jordan", "AIDL-L-0001-0001"):  # no one's own details on the page
            self.assertNotIn(name, home)
        acknowledge(self.half, "traffic_light")                # the totals follow what people do
        self.assertIn("Traffic Light Check accepted *2/3*", self._step_six())

    def test_remove_people_popup_has_names_and_remove_buttons_only(self):
        from .slack_modals import team_remove_view

        text = json.dumps(team_remove_view(self.org), ensure_ascii=False)
        for name in ("Anshul", "Yash", "Jordan"):
            self.assertIn(name, text)
        self.assertEqual(text.count("aidl_member_remove"), 3)  # one per person, admins not listed
        self.assertNotIn("Priya", text)
        for detail in ("Highway Code", "Traffic Light", "AUP", "AIDL-L-0001-0001", "LICENSED"):
            self.assertNotIn(detail, text)

    @override_settings(LICENCE_HOLD_FROM="2999-01-01")  # the cards here are approved "today"
    def test_coverage_csv_has_journey_columns(self):
        from .slack_cards import coverage_csv, coverage_data

        csv_text = coverage_csv(coverage_data(self.org)["rows"])
        header = csv_text.splitlines()[0]
        self.assertIn("status,highway_code_accepted,traffic_light_accepted", header)
        self.assertIn("ai_policy_cards_acknowledged,ai_policy_cards_sent,awareness_cards_acknowledged,"
                      "awareness_cards_received", header)
        self.assertNotIn("cards_received", header.split(","))  # the old, misleading column
        self.assertIn("Licensed (before acknowledgement rule)", csv_text)


class GeneratedAupTests(TestCase):
    """AUP generated from the organization's policy answers + app registry."""

    ANSWERS = {
        "ai_policy": "Yes, published and enforced",
        "approved_tools": "Only company-approved tools",
        "confidential_data": "Never",
        "human_review": "Always",
        "disclosure": "Yes, always",
        "regulation": "DPDP Act (India)",
        "incident_reporting": "Through HR",
        "training_frequency": "Every year",
    }

    def setUp(self):
        from .org_policy import save_answers

        self.org = make_org(name="Secureitlab", slack_team_id="T9", slack_channel_id="C42")
        save_answers(self.org, self.ANSWERS)
        org_id = str(self.org.pk)
        RegisteredApp.objects.create(organization_id=org_id, name="Claude Enterprise", app_type="ai", status="approved",
                                     category="Assistant / Chatbot", data_allowed="internal_confidential")
        RegisteredApp.objects.create(organization_id=org_id, name="Otter.ai", app_type="ai", status="rejected")
        RegisteredApp.objects.create(organization_id=org_id, name="Jira", app_type="it", status="approved", data_allowed="internal")
        RegisteredApp.objects.create(organization_id=org_id, name="Personal drives", app_type="it", status="rejected")
        RegisteredApp.objects.create(organization_id=org_id, name="Pending tool", app_type="ai", status="pending")
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.learner = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U7", full_name="Jordan Ellis")

    def test_generated_from_answers_and_apps(self):
        from .aup import generate_aup

        aup = generate_aup(self.org)
        self.assertEqual([a["name"] for a in aup["allowed_ai"]], ["Claude Enterprise"])
        self.assertEqual([a["name"] for a in aup["allowed_it"]], ["Jira"])
        prohibited = [a["name"] for a in aup["prohibited"]]
        self.assertIn("Otter.ai", prohibited)
        self.assertIn("Personal drives", prohibited)
        self.assertNotIn("Pending tool", prohibited + [a["name"] for a in aup["allowed_ai"]])
        self.assertEqual(aup["red_list"][0], "Any confidential or customer data")   # confidential_data = Never
        rules = " ".join(aup["rules"])
        for phrase in ("Use only the apps listed", "Never put confidential", "must review every AI output",
                       "Always say when content was created with AI", "the DPDP Act", "report it to HR"):
            self.assertIn(phrase, rules)

    def test_version_changes_when_the_app_list_changes(self):
        from .aup import generate_aup

        before = generate_aup(self.org)["version"]
        self.assertEqual(before, generate_aup(self.org)["version"])           # stable
        RegisteredApp.objects.create(organization_id=str(self.org.pk), name="Notion AI", app_type="ai", status="approved")
        self.assertNotEqual(before, generate_aup(self.org)["version"])

    def test_card_layout_and_accept(self):
        from .aup import generate_aup
        from .licensing import acknowledge
        from .slack_blocks import aup_blocks

        aup = generate_aup(self.org)
        text = json.dumps(aup_blocks(aup, self.learner), ensure_ascii=False)
        for label in ("Your AI Acceptable Use Policy", "Prepared for *Jordan Ellis*", aup["version"],
                      "AI APPS YOU CAN USE", "IT APPS YOU CAN USE", "DON'T USE", "NEVER PUT INTO ANY AI TOOL",
                      "YOUR RULES", "Claude Enterprise", "Internal + Confidential data", "aidl_ack_aup"):
            self.assertIn(label, text)
        acknowledge(self.learner, "aup", aup["version"])
        self.learner.refresh_from_db()
        self.assertTrue(self.learner.aup_signed)
        text = json.dumps(aup_blocks(aup, self.learner), ensure_ascii=False)
        self.assertNotIn("aidl_ack_aup", text)
        self.assertIn("You accepted this policy", text)



class PlanLimitTests(TestCase):
    """Trial / Basic plans: the user limit is enforced when people join the
    AIDL channel, licences earned keep counting after removal, and the
    plan's awareness package is delivered after the licence."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="trial", seats_purchased=50)
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []
        _approve_all(self.org)

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append((method, json or params))
        if method == "users.info":
            uid = (params or {}).get("user")
            return {"ok": True, "user": {"id": uid, "tz_offset": 19800,
                                         "profile": {"email": f"{uid.lower()}@acme.example", "real_name": f"Person {uid}"}}}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D7"}}
        if method == "chat.scheduleMessage":
            return {"ok": True, "scheduled_message_id": f"Q{len(self.calls)}"}
        return {"ok": True, "ts": "1.1"}

    def _event(self, user, kind="member_joined_channel"):
        body = json.dumps({"type": "event_callback", "team_id": "T9",
                           "event": {"type": kind, "user": user, "channel": "C42"}})
        return self._signed("/api/slack/events/", body, "application/json")

    def _click(self, user, item):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"},
                   "container": {"channel_id": "D7", "message_ts": "9.9"},
                   "actions": [{"action_id": f"aidl_ack_{item}", "value": item}]}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _member(self, uid):
        return AIDLUser.objects.filter(microsoft_id=f"slack:T9:{uid}").first()

    def _fill_trial(self):
        for uid in ("U2", "U3", "U4", "U5", "U6"):
            self._event(uid)

    def _licence(self, uid):
        _accept_aup(self._member(uid), self.org)
        _pass_check(self._member(uid), self.org)
        self._click(uid, "highway_code")
        self._click(uid, "traffic_light")
        return self._member(uid)

    def test_trial_refuses_sixth_user(self):
        self._fill_trial()
        self.calls.clear()
        self._event("U7")
        self.assertIsNone(self._member("U7"))
        self.assertIn(("conversations.kick", {"channel": "C42", "user": "U7"}), self.calls)
        admin_dm = [j for m, j in self.calls if m == "chat.postMessage" and j["channel"] == "U1"]
        self.assertIn("plan is full", admin_dm[0]["text"] + json.dumps(admin_dm[0]["blocks"]))

    def test_admins_do_not_use_seats(self):
        make_user(self.org, microsoft_id="slack:T9:U8", full_name="Second Admin")
        self._fill_trial()
        from .plans import usage
        self.assertEqual(usage(self.org)["used"], 5)

    def test_removing_unlicensed_member_frees_the_seat(self):
        self._fill_trial()
        self._event("U2", "member_left_channel")
        self.assertIsNotNone(self._member("U2").slack_left_at)
        self._event("U7")
        self.assertIsNotNone(self._member("U7"))

    def test_licensed_member_keeps_seat_after_removal(self):
        self._fill_trial()
        self._licence("U2")
        self._event("U2", "member_left_channel")
        self._event("U7")
        self.assertIsNone(self._member("U7"))  # no seat recycling
        # Added back: same licence, no new seat needed.
        number = self._member("U2").licence_number
        self.calls.clear()
        self._event("U2")
        u2 = self._member("U2")
        self.assertIsNone(u2.slack_left_at)
        self.assertEqual(u2.licence_number, number)
        self.assertNotIn("conversations.kick", [m for m, _ in self.calls])

    def test_removed_member_cannot_earn_licence(self):
        from .licensing import issue_licence_if_ready

        self._event("U2")
        self._event("U2", "member_left_channel")
        self._click("U2", "highway_code")
        self._click("U2", "traffic_light")
        self.assertFalse(self._member("U2").licence_issued)
        self.assertEqual(issue_licence_if_ready(self._member("U2"), self.org), "left")

    def test_licence_starts_default_package(self):
        from .models import PackageDelivery

        self._event("U2")
        self.calls.clear()
        u2 = self._licence("U2")
        rows = PackageDelivery.objects.filter(user_id=str(u2.pk))
        self.assertEqual(rows.count(), 3)  # the Trial package: card 1 with the licence, then 2 a week for its 7 days
        self.assertEqual(rows.filter(status="sent").get().card_no, "006")  # card 1 right away
        scheduled = [j for m, j in self.calls if m == "chat.scheduleMessage"]
        self.assertEqual(len(scheduled), 2)   # Mon + Thu inside the Trial, none after it
        from . import trial

        ends = trial.ends_at(Organization.objects.get(pk=self.org.pk))
        self.assertTrue(all(r.post_at <= ends for r in rows.filter(status="scheduled")))
        self.assertEqual(scheduled[0]["text"], "AIDL card: Approved Apps Registry")  # card 001 comes last of the first 12

    def test_leaving_cancels_scheduled_cards_and_rejoin_resumes(self):
        from .models import PackageDelivery

        self._event("U2")
        u2 = self._licence("U2")
        self.calls.clear()
        self._event("U2", "member_left_channel")
        self.assertEqual(len([m for m, _ in self.calls if m == "chat.deleteScheduledMessage"]), 2)
        self.assertEqual(PackageDelivery.objects.filter(user_id=str(u2.pk), status="cancelled").count(), 2)
        self.calls.clear()
        self._event("U2")
        self.assertEqual(len([m for m, _ in self.calls if m == "chat.scheduleMessage"]), 2)
        self.assertEqual(PackageDelivery.objects.filter(user_id=str(u2.pk), status="sent").count(), 1)

    def test_upgrade_to_basic_schedules_remaining_cards(self):
        from .models import PackageDelivery
        from .package_delivery import sync_organization

        self._event("U2")
        u2 = self._licence("U2")
        self.org.plan = "basic"
        self.org.save()
        _approve_all(self.org)                                    # the Basic cards were approved
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            sync_organization(self.org)
        self.assertEqual(PackageDelivery.objects.filter(user_id=str(u2.pk)).count(), 104)
        self.assertEqual(PackageDelivery.objects.filter(user_id=str(u2.pk), status="scheduled").count(), 103)

    def test_post_times_two_a_week_at_ten_local(self):
        import datetime as dt

        from .package_delivery import post_times

        start = dt.datetime(2026, 10, 6, 12, 0, tzinfo=dt.timezone.utc)  # Tuesday
        times = post_times(start, 4, 2, tz_offset=19800)  # IST
        local = [t + dt.timedelta(seconds=19800) for t in times]
        self.assertEqual([t.strftime("%a %H:%M") for t in local], ["Thu 10:00", "Mon 10:00", "Thu 10:00", "Mon 10:00"])

    def test_admin_home_shows_plan(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        from .admin_setup import update

        self._fill_trial()
        _answer_policy(self.org)
        update(self.org, admins_step="skipped")
        text = json.dumps(admin_card_blocks(build_admin_cards_context(self.admin), "home"), ensure_ascii=False)
        self.assertIn("5 of 5 places used on the Trial plan", text)   # Your team
        self.assertIn("plan is full", text)


class RemovePeopleTests(TestCase):
    """The first admin removes admins; any admin removes team members."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="trial")
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.co = make_user(self.org, microsoft_id="slack:T9:U2", full_name="Arsh Co")
        self.calls = []

    def _press(self, user, action_id, value):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"},
                   "view": {"id": "V1", "private_metadata": "{}"},
                   "actions": [{"action_id": action_id, "value": value}]}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _popup_text(self):
        return json.dumps([j for m, j in self.calls if m == "views.update"][-1]["view"], ensure_ascii=False)

    def test_add_admin_popup_lists_admins_with_remove_for_owner_only(self):
        from .slack_cards import build_admin_cards_context
        from .slack_modals import add_admin_view

        owner_view = json.dumps(add_admin_view(build_admin_cards_context(self.owner), {}))
        self.assertEqual(owner_view.count("aidl_admin_remove"), 1)  # co-admin only, not the owner
        self.assertIn(str(self.co.pk), owner_view)

    def test_owner_removes_co_admin_who_becomes_member(self):
        self._press("U1", "aidl_admin_remove", str(self.co.pk))
        self.co.refresh_from_db()
        self.assertEqual(self.co.role, AIDLUser.Role.LEARNER)
        self.assertIn("no longer an admin", self._popup_text())
        self.assertIsNotNone(self.co.slack_onboarded_at)  # got the learner Welcome + dashboard

    def test_removed_admin_kicked_when_plan_full(self):
        for uid in ("U3", "U4", "U5", "U6", "U7"):
            self._event(uid)
        self._press("U1", "aidl_admin_remove", str(self.co.pk))
        self.co.refresh_from_db()
        self.assertEqual(self.co.role, AIDLUser.Role.LEARNER)
        self.assertIsNotNone(self.co.slack_left_at)
        self.assertIn(("conversations.kick", {"channel": "C42", "user": "U2"}), self.calls)

    def test_co_admin_cannot_remove_admins(self):
        self._press("U2", "aidl_admin_remove", str(self.owner.pk))
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, AIDLUser.Role.ADMIN)
        self.assertIn("Only the master admin", self._popup_text())

    def test_admin_removes_member(self):
        self._event("U3")
        member = AIDLUser.objects.get(microsoft_id="slack:T9:U3")
        self.calls.clear()
        self._press("U2", "aidl_member_remove", str(member.pk))  # co-admin may remove members
        member.refresh_from_db()
        self.assertIsNotNone(member.slack_left_at)
        self.assertIn(("conversations.kick", {"channel": "C42", "user": "U3"}), self.calls)
        self.assertIn("seat is free again", self._popup_text())

    def test_remove_people_popup_has_remove_buttons(self):
        from .slack_modals import team_remove_view

        self._event("U3")
        self.assertIn("aidl_member_remove", json.dumps(team_remove_view(self.org)))


class OrganizationOwnerTests(TestCase):
    """The first admin is the recorded owner, not just the oldest account."""

    def test_owner_wins_over_older_admin(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context
        from .slack_onboarding import primary_admin

        org = make_org(slack_team_id="T9")
        older = make_user(org, microsoft_id="slack:T9:U2", full_name="Older Admin")
        owner = make_user(org, microsoft_id="slack:T9:U1", full_name="Owner")
        self.assertEqual(primary_admin(org).pk, older.pk)          # no owner yet → oldest
        org.owner_user_id = str(owner.pk)
        org.save()
        self.assertEqual(primary_admin(org).pk, owner.pk)
        # Only the owner can change the plan.
        self.assertIn("aidl_upgrade", json.dumps(admin_card_blocks(build_admin_cards_context(owner), "home")))
        self.assertNotIn("aidl_upgrade", json.dumps(admin_card_blocks(build_admin_cards_context(older), "home")))

    def test_set_owner_command(self):
        from django.core.management import call_command

        org = make_org(slack_team_id="T9")
        make_user(org, microsoft_id="slack:T9:U2", email="older@x.example")
        owner = make_user(org, microsoft_id="slack:T9:U1", email="boss@x.example")
        call_command("set_plan", "--team", "T9", "--owner", "boss@x.example", stdout=__import__("io").StringIO())
        org.refresh_from_db()
        self.assertEqual(org.owner_user_id, str(owner.pk))


class SetupStepsTests(TestCase):
    """Admin Center step-by-step setup (admin_setup.py)."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="trial")
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def _press(self, action_id, value="x", view=None):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"},
                   "trigger_id": "TR", "channel": {"id": "C42"}, "response_url": "https://hooks.example/r",
                   "actions": [{"action_id": action_id, "value": value}]}
        if view:
            payload["view"] = view
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _submit(self, callback, values):
        from urllib.parse import urlencode

        payload = {"type": "view_submission", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"},
                   "view": {"callback_id": callback, "private_metadata": "{}", "state": {"values": values}}}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _home(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        return json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"), ensure_ascii=False)

    def test_steps_unlock_in_order(self):
        """The first four can be done in any order; starting the programme waits for all of them."""
        from .admin_setup import update

        home = self._home()
        self.assertIn("*1 · Traffic Light Check*  ·  _Next_", home)
        self.assertIn("aidl_policy_open", home)                   # nothing but the last step is locked
        self.assertIn("aidl_add_people", home)
        self.assertIn("The programme starts once the first four steps are done.", home)
        self._event("U5")                                         # someone joins
        home = self._home()
        self.assertIn("✅  *4 · Your team*  ·  _Done_\\n1 person added", home)
        self.assertIn("aidl_team_open", home)
        self.assertNotIn("aidl_team_progress", home)
        _answer_policy(self.org)
        self.assertEqual(self._home().count("aidl_send_item"), 0)  # the first two cards still wait
        _approve_all(self.org)
        home = self._home()
        self.assertIn("4 of 5 setup steps done", home)
        self.assertEqual(home.count("aidl_send_item"), 1)         # Start the programme
        update(self.org, flow_started="2026-10-09")
        home = self._home()
        self.assertIn("*Licences & awareness cards*", home)
        self.assertIn("aidl_progress_open", home)

    def test_start_programme_sends_welcome_and_remind(self):
        from .admin_setup import started

        _answer_policy(self.org)
        self._event("U5")
        self.calls.clear()
        self._press("aidl_send_item", "flow")                     # not approved yet → nothing sent
        self.assertFalse(any(m == "chat.postMessage" and b["channel"] == "U5" for m, b in self.calls))
        _approve_all(self.org)
        self._press("aidl_send_item", "flow")
        dm = next(b for m, b in self.calls if m == "chat.postMessage" and b["channel"] == "U5")
        self.assertIn("aidl_flow_start", json.dumps(dm))
        self.org.refresh_from_db()
        self.assertTrue(started(self.org))
        self.calls.clear()
        self._press("aidl_remind_item", "flow")                   # U5 hasn't finished → current card again
        self.assertTrue(any(m == "chat.postMessage" and b["channel"] == "U5" for m, b in self.calls))

    PEOPLE = [("U6", "Bharti Mali"), ("U8", "Yana"), ("U9", "Ritika")]

    def _people_patches(self, people=None):
        """The workspace members who can be added (not in the channel)."""
        people = self.PEOPLE if people is None else people
        return (patch("api.slack_modals.workspace_members", return_value=people),
                patch("api.slack_modals.in_background", side_effect=lambda fn, *a: fn(*a)))

    def _picked(self, *uids, block="people_0"):
        return {block: {"v": {"type": "multi_static_select",
                              "selected_options": [{"value": u} for u in uids]}}}

    def test_people_dropdown_has_select_all_on_top_and_no_checkbox(self):
        from .slack_cards import build_admin_cards_context
        from .slack_modals import SELECT_ALL, add_people_view

        view = add_people_view({}, build_admin_cards_context(self.owner), self.PEOPLE)
        block = next(b for b in view["blocks"] if b.get("block_id", "").startswith("people"))
        picker = block["element"]
        self.assertEqual(picker["type"], "multi_static_select")                  # searchable multi-select
        self.assertTrue(block["dispatch_action"])
        self.assertEqual(picker["options"][0]["value"], SELECT_ALL)              # "Select all people" on top
        self.assertEqual(picker["options"][0]["text"]["text"], "✅ Select all people (3)")
        self.assertEqual([o["value"] for o in picker["options"][1:]], ["U6", "U8", "U9"])
        self.assertNotIn("checkboxes", json.dumps(view))                         # no tick box below the input
        self.assertNotIn("isn't in the AIDL channel yet", json.dumps(view))
        self.assertTrue(block["optional"])

    def test_select_all_selects_everyone_as_removable_chips(self):
        from urllib.parse import urlencode

        view = {"id": "V9", "hash": "h1", "callback_id": "aidl_add_people",
                "private_metadata": json.dumps({"channel_id": "C42", "people_version": 0})}
        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"},
                   "view": view, "actions": [{"action_id": "v", "block_id": "people_0",
                                              "selected_options": [{"value": "U8"}, {"value": "__all__"}]}]}
        with self._people_patches()[0]:
            self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                         "application/x-www-form-urlencoded")
        update = next(b for m, b in self.calls if m == "views.update")
        self.assertEqual(update["view_id"], "V9")
        block = next(b for b in update["view"]["blocks"] if b.get("block_id", "").startswith("people"))
        self.assertEqual(block["block_id"], "people_1")                          # new id → Slack shows the selection
        chosen = [o["value"] for o in block["element"]["initial_options"]]
        self.assertEqual(chosen, ["U6", "U8", "U9"])                             # everyone, once each, as chips
        self.assertNotIn("__all__", chosen)

    def test_deselected_people_are_not_added(self):
        p1, p2 = self._people_patches()
        with p1, p2:                                                             # U9 removed after "Select all"
            self.assertEqual(self._submit("aidl_add_people", self._picked("U6", "U8", block="people_1")).json(),
                             {"response_action": "clear"})
        invited = [b["users"] for m, b in self.calls if m == "conversations.invite"]
        self.assertEqual(invited, ["U6", "U8"])

    def test_select_all_applies_to_everyone_not_just_search_results(self):
        from .slack_modals import people_options

        with self._people_patches()[0]:
            options = people_options(self.org, "bha")                            # searching "bha"
        self.assertEqual(options[0]["value"], "__all__")                         # still "Select all people (3)"
        self.assertIn("(3)", options[0]["text"]["text"])
        self.assertEqual([o["value"] for o in options[1:]], ["U6"])              # the search result
        p1, p2 = self._people_patches()
        with p1, p2:                                                             # "Select all" chosen from a search
            self._submit("aidl_add_people", self._picked("__all__"))
        self.assertEqual([b["users"] for m, b in self.calls if m == "conversations.invite"], ["U6", "U8", "U9"])

    def test_excludes_channel_members_and_duplicates(self):
        from .slack_modals import workspace_members

        def fake(method, token, *, json=None, params=None):
            if method == "conversations.members":
                return {"ok": True, "members": ["U1", "U5"]}
            if method == "users.list":
                return {"ok": True, "members": [
                    {"id": "U1"}, {"id": "U5"}, {"id": "U6", "profile": {"real_name": "Bharti Mali"}},
                    {"id": "U7", "deleted": True}, {"id": "UB", "is_bot": True}, {"id": "USLACKBOT"},
                    {"id": "UG", "is_restricted": True}, {"id": "U8", "real_name": "Yana"}]}
            return {"ok": True}

        with patch("api.slack_client.slack_api", side_effect=fake):
            self.assertEqual(workspace_members(self.org), [("U6", "Bharti Mali"), ("U8", "Yana")])
        p1, p2 = self._people_patches([("U6", "Bharti Mali")])
        with p1, p2:  # U6 twice, U5 already in the channel
            self._submit("aidl_add_people", self._picked("U6", "U6", "U5"))
        self.assertEqual([b["users"] for m, b in self.calls if m == "conversations.invite"], ["U6"])

    def test_seat_limit_and_nothing_picked(self):
        people = [(f"U{n}", f"Person {n}") for n in range(10, 20)]
        p1, p2 = self._people_patches(people)
        with p1, p2:
            resp = self._submit("aidl_add_people", self._picked("__all__", block="people_2")).json()
            self.assertEqual(resp["response_action"], "errors")
            self.assertIn("seats left", resp["errors"]["people_2"])              # error on the People field
            self.assertIn("Remove some people", resp["errors"]["people_2"])
            resp = self._submit("aidl_add_people", self._picked(block="people_2")).json()
            self.assertIn("Select all people", resp["errors"]["people_2"])
        self.assertFalse(any(m == "conversations.invite" for m, _b in self.calls))

    def test_old_home_button_points_to_live_message(self):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"},
                   "response_url": "https://hooks.example/r", "container": {"is_ephemeral": True},
                   "actions": [{"action_id": "aidl_tab_home", "value": "home"}]}
        with patch("api.slack_interactions._post_reply") as post:
            self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                         "application/x-www-form-urlencoded")
        body = post.call_args[0][1]
        self.assertTrue(body["replace_original"])                # the stale private copy is replaced
        self.assertNotIn("blocks", body)
        self.assertIn("AIDL Admin Center", body["text"])

    def test_reset_command(self):
        from django.core.management import call_command

        from .admin_setup import is_sent, update
        from .models import Acknowledgement
        from .org_policy import policy_completed

        _answer_policy(self.org)
        update(self.org, aup_sent="2026-10-09")
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER, aup_signed=True)
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(learner.pk), item="aup", version="AUP-1")
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(learner.pk), item="highway_code", version="v1")
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            call_command("reset_setup", "--team", "T9", stdout=__import__("io").StringIO())
        self.org.refresh_from_db()
        learner.refresh_from_db()
        self.assertFalse(policy_completed(self.org))
        self.assertFalse(is_sent(self.org, "aup"))
        self.assertFalse(learner.aup_signed)
        self.assertEqual(list(Acknowledgement.objects.filter(user_id=str(learner.pk)).values_list("item", flat=True)),
                         ["highway_code"])


class PopupTimingTests(TestCase):
    """Popup buttons open a Loading… popup before any slow work, then fill it."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def test_create_aup_opens_before_building_admin_center(self):
        from urllib.parse import urlencode

        order = []
        real = __import__("api.slack_cards", fromlist=["x"]).build_admin_cards_context

        def slow_context(user):
            order.append("context")
            return real(user)

        def fake(method, token, *, json=None, params=None):
            if method in ("views.open", "views.update"):
                order.append(f"{method}:{json['view'].get('callback_id')}")
                return {"ok": True, "view": {"id": "V1"}}
            return self._fake(method, token, json=json, params=params)

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"},
                   "trigger_id": "TR", "channel": {"id": "C42"},
                   "actions": [{"action_id": "aidl_policy_open", "value": "policy"}]}
        with patch("api.slack_interactions.build_admin_cards_context", side_effect=slow_context):
            self._fake_saved = self._fake
            with self.settings(SLACK_SIGNING_SECRET=self.SECRET, SLACK_REPLY_SYNC=True), \
                    patch("api.slack_client.slack_api", side_effect=fake), patch("requests.post"):
                import hashlib, hmac, time
                body = urlencode({"payload": json.dumps(payload)})
                ts = str(int(time.time()))
                sig = "v0=" + hmac.new(self.SECRET.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
                self.client.post("/api/slack/interactions/", body, content_type="application/x-www-form-urlencoded",
                                 HTTP_X_SLACK_REQUEST_TIMESTAMP=ts, HTTP_X_SLACK_SIGNATURE=sig)
        self.assertEqual(order[0], "views.open:aidl_loading")     # before the slow Admin Center data
        self.assertIn("views.update:aidl_policy_topics", order)  # straight to the policy cards


@override_settings(POLICY_QUESTION_SET="classic")  # classic wording
class AupBuilderTests(SimpleTestCase):
    """AUP generator (aup_builder.py) built from the manager's question bank."""

    BASE = {"0.1": "Acme Trading W.L.L.", "0.3": "0.3.a", "0.4": "0.4.b", "0.5": "Bahrain", "0.6": ["0.6.b"],
            "0.8": "it@acme.example", "0.9": "2026-11-01", "5.4": "5.4.c", "7.2": "ChatGPT Enterprise",
            "8.5": "the Communications team"}
    FILLS = {"6.2.b": "SharePoint", "9.2.a": "security@acme.example"}

    def _answers(self, **changes):
        from . import aup_builder

        answers = aup_builder.recommended_answers()
        answers.update(self.BASE)
        answers.update({k.replace("_", "."): v for k, v in changes.items()})
        return answers

    def test_bank_loaded(self):
        from . import aup_builder

        bank = aup_builder.bank()
        self.assertEqual(len(bank["sections"]), 15)
        self.assertEqual(len(bank["questions"]), 68)

    def test_recommended_answers_generate_all_14_points(self):
        from . import aup_builder

        aup = aup_builder.generate(self._answers(), self.FILLS)
        self.assertEqual([p["no"] for p in aup["points"]], list(range(1, 15)))
        self.assertTrue(all(p["clauses"] for p in aup["points"]))
        text = aup_builder.as_text(aup)
        self.assertIn('This policy applies to Acme Trading W.L.L. ("the Company").', text)
        self.assertIn("The Company actively monitors the use of its systems.", text)          # reviewed wording
        self.assertIn("Report incidents via: email: security@acme.example", text)             # specify fill
        self.assertIn("This policy is effective from 1 November 2026.", text)                 # date, point 14
        self.assertTrue(aup["version"].startswith("AUP-"))

    def test_yes_no_answer(self):
        from . import aup_builder

        yes = aup_builder.as_text(aup_builder.generate(self._answers(), self.FILLS))
        no = aup_builder.as_text(aup_builder.generate(self._answers(**{"9_4": "9.4.b"}), self.FILLS))
        self.assertIn("Reports made in good faith will never lead to punishment.", yes)
        self.assertNotIn("good faith", no)                                                     # "No" adds nothing

    def test_show_if_hides_follow_ups(self):
        from . import aup_builder

        answers = self._answers(**{"2_1": "2.1.c"})                                           # No monitoring
        hidden = {q["id"] for q in aup_builder.bank()["questions"]} - {q["id"] for q in aup_builder.visible_questions(answers)}
        self.assertTrue({"2.2", "2.3", "2.4"} <= hidden)
        point2 = aup_builder.generate(answers, self.FILLS)["points"][1]
        self.assertEqual([c["text"] for c in point2["clauses"]], ["The Company does not monitor the use of its systems."])

    def test_validation_lists_missing_answers_and_fills(self):
        from . import aup_builder

        errors = aup_builder.validate(aup_builder.recommended_answers())
        for qid in ("0.1", "0.9", "6.2", "9.2"):
            self.assertIn(qid, errors)
        self.assertNotIn("0.8", errors)                             # contact email: not asked
        with self.assertRaises(aup_builder.AupAnswersError):
            aup_builder.generate({}, {})

    def test_other_option_uses_typed_text(self):
        from . import aup_builder

        answers = self._answers(**{"9_2": ["9.2.a", "9.2.x"]})              # "Something else (add your own)"
        text = aup_builder.as_text(aup_builder.generate(answers, {**self.FILLS, "9.2.x": "the #security Slack channel"}))
        self.assertIn("the #security Slack channel", text)
        self.assertEqual(aup_builder.validate(answers, self.FILLS).get("9.2"), "Please fill in: Email / phone / portal link.")

    def test_preview_endpoint(self):
        resp = self.client.post("/api/aup/preview/", {"use_recommended": True, "answers": self.BASE, "fills": self.FILLS},
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(resp.json()["aup"]["points"]), 14)
        bad = self.client.post("/api/aup/preview/", {"answers": {}}, content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("0.1", bad.json()["errors"])
        self.assertEqual(self.client.get("/api/aup/questions/").json()["sections"][0]["title"], "Organization Profile")



@override_settings(POLICY_QUESTION_SET="classic")  # classic wording
class PolicyCardsSlackTests(TestCase):
    """The AI policy as policy cards (policy_cards.py, design E:\\AIDL Policy
    Cards (Slack).html): about your company → laws card, pick a topic, the
    card with its questions (answers already picked) and a live preview,
    approve & send today or on a day; employees press I agree on each card."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(name="Acme", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def _post(self, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"}, **payload}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _card(self, n):
        from . import aup_store, policy_cards_slack

        return policy_cards_slack.card_view(self.org, n, aup_store.answers(self.org), {})

    def test_when_choice_says_send_now(self):
        when = next(b for b in self._card(2)["blocks"] if b.get("block_id") == "when")["element"]
        self.assertEqual(when["options"][0]["text"]["text"], "Send now")
        self.assertEqual(when["initial_option"], when["options"][0])

    def _values(self, view):
        """What Slack sends back for a screen: the pre-selected / pre-filled values."""
        values = {}
        for b in view["blocks"]:
            if b["type"] != "input":
                continue
            el = b["element"]
            if "initial_option" in el:
                v = {"selected_option": {"value": el["initial_option"]["value"]}}
            elif "initial_options" in el:
                v = {"selected_options": [{"value": o["value"]} for o in el["initial_options"]]}
            elif "initial_date" in el:
                v = {"selected_date": el["initial_date"]}
            elif el["type"] in ("checkboxes", "multi_static_select"):
                v = {"selected_options": []}
            else:
                v = {"value": el.get("initial_value", "")}
            values[b["block_id"]] = {"v": v}
        return values

    def _submit(self, view, values):
        return self._post({"type": "view_submission", "view": {**view, "state": {"values": values}}}).json()

    def _home(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        return json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"), ensure_ascii=False)

    @override_settings(REGULATORS_PREVIEW=True)
    def test_regulators_ask_about_the_company_then_send_the_card(self):
        self._post({"type": "block_actions", "trigger_id": "TR", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_policy_open", "value": "policy"}]})
        self.assertEqual(_shown_views(self.calls)[-1]["callback_id"], "aidl_policy_topics")  # nothing to answer first
        self._post({"type": "block_actions", "trigger_id": "TR", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_regulators_open", "value": "regulators"}]})
        company = _shown_views(self.calls)[-1]
        self.assertEqual(company["callback_id"], "aidl_company")
        resp = self._submit(company, {"countries": {"v": {"selected_options": [{"value": "India"}]}},
                                      "industry": {"v": {"selected_option": {"value": "Banking & financial services"}}}})
        self.assertEqual(resp["view"]["callback_id"], "aidl_regulators_view")     # then the regulators
        dm = json.dumps([b for m, b in self.calls if m == "chat.postMessage"], ensure_ascii=False)
        for name in ("Regulators for Acme", "Data Protection Board of India", "CERT-In", "Reserve Bank of India",
                     "https://www.rbi.org.in", "DRAFT"):
            self.assertIn(name, dm)
        self.assertNotIn("PCI DSS", dm)                                            # a standard, not a regulator
        self.calls.clear()
        self._post({"type": "block_actions", "trigger_id": "TR2", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_policy_open", "value": "policy"}]})
        self.assertEqual(_shown_views(self.calls)[-1]["callback_id"], "aidl_policy_topics")  # asked once

    def test_no_law_or_legal_wording_in_what_admins_see(self):
        import re

        from . import aup_store, aup_upload_slack, policy_cards, regulators
        from .models import AupUpload
        from .policy_cards_slack import company_view, regulators_view

        words = re.compile(r"\b(legal|legally|law|laws|lawful|unlawful|illegal|statutory|legislation|act|gdpr|hipaa)\b", re.I)
        seen = [json.dumps(company_view(self.org, {}), ensure_ascii=False),
                json.dumps(aup_upload_slack.upload_view(self.org, {}), ensure_ascii=False),
                json.dumps(aup_upload_slack.review_view(self.org, AupUpload(file_name="p.pdf", status="ready", cards="[]")),
                           ensure_ascii=False)]
        for n in policy_cards.TOPICS:
            seen.append(json.dumps(self._card(n), ensure_ascii=False))
        for country in regulators.COUNTRIES:
            for industry in regulators.INDUSTRIES:
                with self.settings(REGULATORS_PREVIEW=True):
                    seen.append(json.dumps(regulators.card_blocks("Acme", [country], industry), ensure_ascii=False))
        for text in seen:
            found = words.search(re.sub(r"https?://[^\"]+", "", text).replace("\\u", " "))
            self.assertIsNone(found, found and text[max(0, found.start() - 60):found.end() + 60])
        self.assertNotIn("regulators expect", seen[3])
        self.assertNotIn("AIDL writes the card", seen[3])
        a = aup_store.answers(self.org)
        a["answers"]["12.5"] = "12.5.c"
        self.assertNotIn("law", " ".join(policy_cards.lines(12, a)))
        self.assertIn("further action", " ".join(policy_cards.lines(12, a)))

    def test_topics_list_and_card_questions(self):
        from .policy_cards_slack import topics_view

        topics = json.dumps(topics_view(self.org, {}), ensure_ascii=False)
        for label in ("AI tools at work", "Passwords & Sign-in", "Reporting a problem", "aidl_pc_pick"):
            self.assertIn(label, topics)
        card = self._card(9)
        text = json.dumps(card, ensure_ascii=False)
        self.assertNotIn("Recommended", text)                                     # no label, still pre-selected
        self.assertNotIn("already picked", text)
        self.assertNotIn(" law", json.dumps(self._card(12), ensure_ascii=False))
        self.assertNotIn("Report phishing", text)
        self.assertIn("Something else (add your own)", text)
        how = next(b for b in card["blocks"] if b.get("block_id") == "q|9.2")
        self.assertEqual([o["value"] for o in how["element"]["initial_options"]], ["9.2.a"])
        self.assertTrue(all(b.get("dispatch_action") for b in card["blocks"] if b.get("block_id", "")[:2] in ("q|", "f|")))
        mfa = json.dumps(self._card(5), ensure_ascii=False)
        self.assertIn("IT systems", mfa)
        for gone in ("Who must follow this policy", "Screens must lock", "Which department owns", "laws, regulations", "Other free online tools",
                     "What must never be entered", "Which personal activities"):
            for n in range(1, 15):
                self.assertNotIn(gone, json.dumps(self._card(n), ensure_ascii=False), (gone, n))

    def test_ai_tools_picker_and_paste(self):
        from . import aup_store

        card = self._card(7)
        ids = [b.get("block_id") for b in card["blocks"]]
        self.assertIn("tools_0", ids)
        self.assertIn("paste_0", ids)
        values = self._values(card)
        values["paste_0"] = {"v": {"value": "Claude\nGoogle Gemini, Perplexity"}}
        self._post({"type": "block_actions", "view": {**card, "id": "V1", "hash": "h", "state": {"values": values}},
                    "actions": [{"action_id": "aidl_pc_paste", "block_id": "aidl_pc_paste_0", "value": "paste"}]})
        new = next(b for m, b in self.calls if m == "views.update")["view"]
        self.assertIn("tools_1", [b.get("block_id") for b in new["blocks"]])     # redrawn with the pasted tools
        self.org.refresh_from_db()
        self.assertEqual(aup_store.answers(self.org)["tools"][-3:], ["Claude", "Google Gemini", "Perplexity"])
        self.assertIn("Approved AI tools:", json.dumps(new, ensure_ascii=False))

    def test_answer_change_redraws_live_preview(self):
        card = self._card(2)
        values = self._values(card)
        values["q|2.1"] = {"v": {"selected_option": {"value": "2.1.c"}}}             # no monitoring
        self._post({"type": "block_actions", "view": {**card, "id": "V1", "hash": "h", "state": {"values": values}},
                    "actions": [{"action_id": "v", "block_id": "q|2.1"}]})
        new = next(b for m, b in self.calls if m == "views.update")["view"]
        self.assertNotIn("q|2.2", [b.get("block_id") for b in new["blocks"]])      # follow-up hidden
        self.assertIn("does not monitor", json.dumps(new))

    def test_email_chat_card_offers_google_workspace_and_viber_and_no_longer_asks_who_speaks_publicly(self):
        from . import aup_store, policy_cards

        card = self._card(8)
        ids = [b.get("block_id") for b in card["blocks"]]
        self.assertNotIn("q|8.5", ids)                                             # cut: who speaks for the company
        channels = next(b for b in card["blocks"] if b.get("block_id") == "q|8.1")["element"]["options"]
        names = [o["text"]["text"] for o in channels]
        self.assertIn("Google Workspace", names)
        self.assertIn("Viber (company-approved)", names)
        self.assertLess(names.index("Microsoft Teams"), names.index("Google Workspace"))
        a = aup_store.answers(self.org)
        a["answers"]["8.1"] = ["8.1.a", "8.1.gw", "8.1.vb"]
        text = " ".join(policy_cards.lines(8, a))
        self.assertIn("Google Workspace", text)
        self.assertIn("Viber", text)
        self.assertNotIn("public statements", text)

    def test_approve_validates_then_sends_today(self):
        from . import aup_store

        card = self._card(8)
        values = self._values(card)
        values["q|8.1"] = {"v": {"selected_options": []}}                         # no channel picked
        resp = self._submit(card, values)
        self.assertEqual(resp["response_action"], "errors")
        self.assertIn("q|8.1", resp["errors"])
        resp = self._submit(card, self._values(card))
        self.assertEqual(resp["response_action"], "update")
        self.assertEqual(resp["view"]["callback_id"], "aidl_policy_sent")
        self.org.refresh_from_db()
        c = aup_store.card(self.org, 8)
        self.assertTrue(c["version"].startswith("P8-"))
        self.assertIn("Business communication must use: Company email.", c["lines"])
        self.assertFalse([l for l in c["lines"] if "public statements" in l])  # that question was cut
        self.assertIn("goes out when you start the programme", self._home())

    def test_schedule_a_day_and_licence_needs_only_due_cards(self):
        from datetime import timedelta

        from django.utils import timezone

        from . import aup_store, policy_cards
        from .admin_setup import update
        from .licensing import acknowledge, issue_licence_if_ready

        _approve_all(self.org)
        update(self.org, flow_started="2026-10-14")
        self._event("U5")
        member = AIDLUser.objects.get(microsoft_id="slack:T9:U5")
        acknowledge(member, "traffic_light")
        acknowledge(member, "highway_code")
        a = aup_store.answers(self.org)
        a["answers"]["8.5"] = "the Communications team"
        with self.settings(SLACK_REPLY_SYNC=True), patch("api.slack_client.slack_api", side_effect=self._fake):
            policy_cards.approve(self.org, self.owner, 7, a)                                   # today
            day = (timezone.localdate() + timedelta(days=5)).isoformat()
            policy_cards.approve(self.org, self.owner, 5, a, send_on=day)                      # in 5 days
        self.assertTrue(any(m == "chat.postMessage" and "/api/cards/aup-7/" in json.dumps(b) for m, b in self.calls))
        self.assertTrue(any(m == "chat.scheduleMessage" and "/api/cards/aup-5/" in json.dumps(b) for m, b in self.calls))
        self.assertEqual(set(aup_store.required_points(self.org)), {7})                         # 5 isn't due yet
        self.assertEqual(issue_licence_if_ready(member, self.org), "not_ready")
        acknowledge(member, "aup_7", aup_store.card_version(self.org, 7))
        self.assertEqual(issue_licence_if_ready(member, self.org), "issued")
        self.assertIn("goes out", self._home())
        self.assertEqual(policy_cards.check_day("2001-01-01"), "Pick today or a later day.")

    def test_new_version_must_be_agreed_again(self):
        from . import aup_store, policy_cards
        from .licensing import acknowledge

        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5")
        a = aup_store.answers(self.org)
        policy_cards.approve(self.org, self.owner, 4, a, deliver=False)
        acknowledge(member, "aup_4", aup_store.card_version(self.org, 4))
        self.assertTrue(aup_store.all_points_accepted(member, self.org))
        a["answers"]["4.2"] = "4.2.b"
        policy_cards.approve(self.org, self.owner, 4, a, deliver=False)
        self.assertFalse(aup_store.all_points_accepted(member, self.org))
        self.assertEqual(aup_store.card(self.org, 4)["number"], 2)

    def test_old_published_aup_becomes_cards_and_keeps_agreements(self):
        from . import aup_builder, aup_store
        from .card_approval import _decide, APPROVED
        from .licensing import acknowledge

        answers = aup_builder.recommended_answers()
        answers.update(AUP_BASE)
        ver = aup_builder.generate(answers, AUP_FILLS)["version"]
        self.org.aup_data = json.dumps({"published": {"answers": answers, "fills": AUP_FILLS, "version": ver,
                                                      "number": 1, "published_at": "2026-10-20T10:00:00"}})
        self.org.save()
        _decide(self.org, f"aup:{ver}", APPROVED, None)
        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5")
        for n in range(1, 15):
            acknowledge(member, f"aup_{n}", ver)
        self.assertEqual(len(aup_store.cards(self.org)), 14)
        self.assertTrue(aup_store.all_points_accepted(member, self.org))

    def test_policy_awareness_cards_approved_then_sent_after_licence(self):
        from . import policy_awareness
        from .card_approval import approve_policy_awareness

        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5", licence_issued=True)
        self.assertEqual(policy_awareness.approved(self.org), [])
        approve_policy_awareness(self.org, "never-ai", self.owner)
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            self.assertEqual(policy_awareness.send_to(self.org, member), 1)
            self.assertEqual(policy_awareness.send_to(self.org, member), 0)                     # only once
        sent = json.dumps([b for m, b in self.calls if m == "chat.postMessage"])
        self.assertIn("/api/cards/paw-never-ai/", sent)
        self.assertIn("aidl_paw_ack", sent)
        self._post({"type": "block_actions", "user": {"id": "U5", "team_id": "T9"},
                    "container": {"channel_id": "D5", "message_ts": "1.1"},
                    "actions": [{"action_id": "aidl_paw_ack", "value": "never-ai"}]})
        from .models import Acknowledgement

        self.assertTrue(Acknowledgement.objects.filter(user_id=str(member.pk), item="paw_never-ai").exists())
        path = __import__("api.card_image", fromlist=["x"]).image_url("paw-never-ai", self.org).split("onrender.com", 1)[-1]
        resp = self.client.get(path)
        self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"))

    def test_regulator_card_shows_only_reviewed_entries(self):
        from . import regulators

        blocks = json.dumps(regulators.card_blocks("Acme", ["India"], "Banking & financial services"))
        self.assertIn("preparing the regulator details", blocks)                   # nothing reviewed yet
        self.assertNotIn("Reserve Bank", blocks)
        entry = regulators.BY_COUNTRY["India"][0]
        with patch.dict(entry, {"reviewed": "2026-11-01"}):
            blocks = json.dumps(regulators.card_blocks("Acme", ["India"], "Banking & financial services"))
        self.assertIn("Data Protection Board of India", blocks)
        self.assertNotIn("DRAFT", blocks)

    def test_extra_paid_cards_are_gone_and_old_buttons_open_card_approval(self):
        from .card_review_slack import review_view

        view = json.dumps(review_view(self.org, 1), ensure_ascii=False)
        for gone in ("Extra reference cards", "aidl_open_cards", "one-time", "$", "Request a new card",
                     "aidl_card_new", "Need a card that isn't here"):
            self.assertNotIn(gone, view)
        for shown in ("Your AI policy", "aidl_policy_open", "Traffic Light Check", "The Highway Code"):
            self.assertIn(shown, view)
        self._post({"type": "block_actions", "trigger_id": "TR", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_open_cards", "value": "cards"}]})       # an old message's button
        self.assertEqual(_shown_views(self.calls)[-1]["callback_id"], "aidl_cards_review")
        self.calls.clear()
        self._post({"type": "block_actions", "trigger_id": "TR2", "channel": {"id": "C42"},
                    "actions": [{"action_id": "aidl_card_new", "value": "new"}]})            # the old request button
        self.assertEqual(_shown_views(self.calls)[-1]["callback_id"], "aidl_cards_review")
        from .admin_perms import PERMS

        self.assertNotIn("access_cards", [k for k, *_ in PERMS])
        self.assertNotIn("create_card", [k for k, *_ in PERMS])

    def test_ask_another_admin_to_approve_some_cards(self):
        from . import card_approval
        from .card_review_slack import ASSIGN, assign_view

        rahul = make_user(self.org, microsoft_id="slack:T9:U7", full_name="Rahul K", perm_approve_cards=False)
        no = card_approval.month_cards(self.org, 1)[0]["no"]
        view = assign_view(self.org, self.owner, "month:1")
        self.assertIn("Rahul K", json.dumps(view))
        resp = self._submit({**view, "callback_id": ASSIGN},
                            {"admin": {"v": {"selected_option": {"value": str(rahul.pk)}}}})
        self.assertEqual(resp["response_action"], "clear")
        self.org.refresh_from_db()
        self.assertIn(f"pkg:{no}", card_approval.assigned_keys(self.org, rahul))
        dm = json.dumps([b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") == "U7"])
        self.assertIn("Review my cards", dm)
        self.calls.clear()
        # Rahul has no "Approve cards" permission, but can approve what he was asked to
        self._post({"type": "block_actions", "user": {"id": "U7", "team_id": "T9"}, "trigger_id": "TR",
                    "actions": [{"action_id": "aidl_cards_review", "value": "mine"}]})
        mine = _shown_views(self.calls)[-1]
        self.assertIn("Cards you've been asked to approve", json.dumps(mine))
        self._post({"type": "block_actions", "user": {"id": "U7", "team_id": "T9"},
                    "view": {**mine, "id": "V9", "private_metadata": json.dumps({"mine": True})},
                    "actions": [{"action_id": "aidl_crv_card", "selected_option": {"value": f"approve|{no}"}}]})
        self.org.refresh_from_db()
        self.assertEqual(card_approval.status(self.org, f"pkg:{no}"), card_approval.APPROVED)
        other = card_approval.month_cards(self.org, 2)[0]["no"]                          # not assigned to him
        self._post({"type": "block_actions", "user": {"id": "U7", "team_id": "T9"},
                    "actions": [{"action_id": "aidl_crv_card", "selected_option": {"value": f"approve|{other}"}}]})
        self.assertNotEqual(card_approval.status(self.org, f"pkg:{other}"), card_approval.APPROVED)

    def test_strip_shows_sent_topics_at_their_positions(self):
        from urllib.parse import parse_qs, urlparse

        from . import aup_store, policy_cards

        self.org.plan = "basic"
        self.org.save()
        a = aup_store.answers(self.org)
        for n in (5, 7):
            policy_cards.approve(self.org, self.owner, n, a, deliver=False)
        self.org.refresh_from_db()
        urls = {n: next(b["image_url"] for b in self._card(n)["blocks"] if b["type"] == "image") for n in (5, 14)}
        q14 = parse_qs(urlparse(urls[14]).query)
        self.assertEqual((q14["at"], q14["d"], q14["r"]), (["13"], ["5,7"], ["2 of 14 sent"]))
        self.assertEqual(parse_qs(urlparse(urls[5]).query)["at"], ["4"])          # each topic its own position
        resp = self.client.get(urlparse(urls[14]).path + "?" + urlparse(urls[14]).query)
        self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"))
        bad = urlparse(urls[14]).query.replace("d=5%2C7", "d=1%2C2")
        self.assertEqual(self.client.get(urlparse(urls[14]).path + "?" + bad).status_code, 404)  # signed

    def test_images_have_short_hover_text(self):
        from . import card_image

        for kind in ("traffic_light", "highway_code", "aup-7", "paw-never-ai"):
            self.assertLessEqual(len(card_image.alt_text(kind, self.org)), 40, kind)

    def test_fresh_reset_clears_acceptances_and_licences(self):
        from django.core.management import call_command

        from . import aup_store
        from .models import Acknowledgement

        _answer_policy(self.org)
        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5", licence_issued=True,
                           licence_number="AIDL-L-1111-2222")
        _accept_aup(member, self.org)
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(member.pk), item="highway_code", version="v1")
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            call_command("reset_setup", "--team", "T9", "--fresh", stdout=__import__("io").StringIO())
        member.refresh_from_db()
        self.org.refresh_from_db()
        self.assertFalse(member.licence_issued)
        self.assertEqual(member.licence_number, "")
        self.assertFalse(Acknowledgement.objects.filter(user_id=str(member.pk)).exists())
        self.assertFalse(aup_store.is_complete(self.org))



@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)  # direct path; OTP/captcha tested below
class SignupWithoutMobileTests(TestCase):
    def test_signup_without_mobile_and_underscore_password(self):
        resp = self.client.post("/api/auth/signup/", {
            "enroll_as": "individual", "first_name": "Shivraj", "last_name": "Choudhary",
            "email": "shivraj.test@example.com", "password": "Bc99HntU5wKAWgf_", "confirm_password": "Bc99HntU5wKAWgf_",
            "country": "Bahrain", "state": "Southern", "city": "Isa Town"}, content_type="application/json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertNotIn("license_class", resp.json()["user"])


@override_settings(AUTH_EMAIL_OTP=True, AUTH_CAPTCHA=True,
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class OtpCaptchaTests(TestCase):
    """AI-C-004: sign-up needs the emailed code before anything is shown.
    AI-C-008: sign-in needs the picture code and then the emailed code."""

    PASSWORD = "Bc99HntU5wKAWgf_"

    def _signup(self, email="otp.user@example.com"):
        return self.client.post("/api/auth/signup/", {
            "enroll_as": "individual", "first_name": "Otp", "last_name": "User", "email": email,
            "password": self.PASSWORD, "confirm_password": self.PASSWORD,
            "country": "India", "state": "Delhi", "city": "Delhi"}, content_type="application/json")

    def _code(self):
        import re
        from django.core import mail

        return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)

    def test_signup_needs_code(self):
        resp = self._signup()
        self.assertEqual(resp.status_code, 202)
        self.assertTrue(resp.json()["otp_required"])
        self.assertNotIn("access_token", resp.json())
        user = AIDLUser.objects.get(email="otp.user@example.com")
        self.assertFalse(user.is_active)
        bad = self.client.post("/api/auth/signup/verify/", {"otp_token": resp.json()["otp_token"], "code": "000000"},
                               content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post("/api/auth/signup/verify/", {"otp_token": resp.json()["otp_token"], "code": self._code()},
                              content_type="application/json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertIn("access_token", ok.json())
        user.refresh_from_db()
        self.assertTrue(user.is_active)

    def test_unconfirmed_signup_does_not_block_email(self):
        self._signup()
        self.assertEqual(self._signup().status_code, 202)
        self.assertEqual(AIDLUser.objects.filter(email="otp.user@example.com").count(), 1)

    def test_signin_needs_captcha_then_code(self):
        resp = self._signup()
        self.client.post("/api/auth/signup/verify/", {"otp_token": resp.json()["otp_token"], "code": self._code()},
                         content_type="application/json")
        body = {"enroll_as": "individual", "email": "otp.user@example.com", "password": self.PASSWORD}
        no_captcha = self.client.post("/api/auth/signin/", body, content_type="application/json")
        self.assertIn("captcha", no_captcha.json())
        with patch("api.auth_verification.secrets.choice", return_value="A"):
            token = self.client.get("/api/auth/captcha/").json()["captcha_token"]
        wrong = self.client.post("/api/auth/signin/", {**body, "captcha_token": token, "captcha_answer": "BBBBB"},
                                 content_type="application/json")
        self.assertIn("captcha", wrong.json())
        with patch("api.auth_verification.secrets.choice", return_value="A"):
            token = self.client.get("/api/auth/captcha/").json()["captcha_token"]
        step1 = self.client.post("/api/auth/signin/", {**body, "captcha_token": token, "captcha_answer": "aaaaa"},
                                 content_type="application/json")
        self.assertEqual(step1.status_code, 200, step1.content)
        self.assertNotIn("access_token", step1.json())
        step2 = self.client.post("/api/auth/signin/verify/", {"otp_token": step1.json()["otp_token"], "code": self._code()},
                                 content_type="application/json")
        self.assertEqual(step2.status_code, 200, step2.content)
        self.assertIn("access_token", step2.json())

    def test_email_failure_is_a_clear_error(self):
        with patch("api.auth_verification.send_mail", side_effect=OSError("smtp down")):
            resp = self._signup()
        self.assertEqual(resp.status_code, 503)
        self.assertIn("couldn't send the code", resp.json()["detail"])

    def test_register_without_password_issues_learner_licence(self):
        resp = self.client.post("/api/auth/signup/", {
            "enroll_as": "individual", "first_name": "No", "last_name": "Password", "email": "nopw@example.com",
            "country": "India", "state": "Delhi", "city": "Delhi"}, content_type="application/json")
        self.assertEqual(resp.status_code, 202, resp.content)
        ok = self.client.post("/api/auth/signup/verify/", {"otp_token": resp.json()["otp_token"], "code": self._code()},
                              content_type="application/json")
        user = ok.json()["user"]
        self.assertTrue(user["licence_issued"])
        self.assertRegex(user["licence_number"], r"^AIDL-\d{4}-\d{4}$")
        from datetime import datetime
        issued = datetime.fromisoformat(user["licence_issued_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(user["licence_expires_at"].replace("Z", "+00:00"))
        self.assertEqual((expires - issued).days, 365)
        self.assertEqual(AIDLUser.objects.get(email="nopw@example.com").password_hash, "")

    def test_signin_without_password_uses_code(self):
        resp = self.client.post("/api/auth/signup/", {
            "enroll_as": "individual", "first_name": "No", "last_name": "Password", "email": "nopw@example.com",
            "country": "India", "state": "Delhi", "city": "Delhi"}, content_type="application/json")
        self.client.post("/api/auth/signup/verify/", {"otp_token": resp.json()["otp_token"], "code": self._code()},
                         content_type="application/json")
        with patch("api.auth_verification.secrets.choice", return_value="A"):
            token = self.client.get("/api/auth/captcha/").json()["captcha_token"]
        step1 = self.client.post("/api/auth/signin/", {"enroll_as": "individual", "email": "nopw@example.com",
                                                       "captcha_token": token, "captcha_answer": "AAAAA"},
                                 content_type="application/json")
        self.assertTrue(step1.json().get("otp_required"), step1.content)
        step2 = self.client.post("/api/auth/signin/verify/", {"otp_token": step1.json()["otp_token"], "code": self._code()},
                                 content_type="application/json")
        self.assertIn("access_token", step2.json())

    def test_code_locks_after_five_wrong_tries(self):
        token = self._signup().json()["otp_token"]
        for _ in range(5):
            self.client.post("/api/auth/signup/verify/", {"otp_token": token, "code": "111111"}, content_type="application/json")
        last = self.client.post("/api/auth/signup/verify/", {"otp_token": token, "code": self._code()},
                                content_type="application/json")
        self.assertIn("Too many", last.json()["code"][0])


@override_settings(EMAIL_BACKEND="api.sendgrid_backend.SendGridBackend", SENDGRID_API_KEY="SG.test",
                   DEFAULT_FROM_EMAIL="AIDL <info@aidrivinglicence.ai>")
class SendGridBackendTests(TestCase):
    def test_code_email_goes_through_sendgrid_api(self):
        from django.core.mail import send_mail

        with patch("api.sendgrid_backend.requests.post") as post:
            post.return_value.status_code = 202
            send_mail("Your AIDL code: 123456", "code 123456", None, ["someone@example.com"],
                      html_message="<b>123456</b>")
        url, kwargs = post.call_args[0][0], post.call_args[1]
        self.assertEqual(url, "https://api.sendgrid.com/v3/mail/send")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer SG.test")
        self.assertEqual(kwargs["json"]["from"], {"email": "info@aidrivinglicence.ai", "name": "AIDL"})
        self.assertEqual([c["type"] for c in kwargs["json"]["content"]], ["text/plain", "text/html"])

    def test_sendgrid_error_raises(self):
        from django.core.mail import send_mail

        with patch("api.sendgrid_backend.requests.post") as post:
            post.return_value.status_code = 403
            post.return_value.text = "forbidden"
            with self.assertRaises(RuntimeError):
                send_mail("s", "b", None, ["someone@example.com"])


class SetPlanCommandTests(TestCase):
    def test_basic_plan_with_more_users_and_admins(self):
        from io import StringIO

        from django.core.management import call_command

        from .plans import usage

        org = make_org(slack_team_id="T9", plan="trial")
        call_command("set_plan", "--team", "T9", "--plan", "basic", "--seats", "500", "--admins", "50", stdout=StringIO())
        org.refresh_from_db()
        self.assertEqual((org.plan, org.seats_purchased, org.admin_seat_limit), ("basic", 500, 50))
        self.assertEqual(usage(org)["limit"], 500)


class PlanUpgradeTests(TestCase):
    """Trial → Basic → Advanced: topic-picked cards, schedules and the
    website upgrade (billing.py)."""

    def setUp(self):
        self.org = make_org(slack_team_id="T9", plan="trial")
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_access_token(self.owner)}")

    def test_cards_per_plan(self):
        from .plans import cards_for_plan, package_cards

        self.assertEqual(len(package_cards(self.org)), 3)                        # Trial: what 7 days carry
        basic = cards_for_plan(self.org, "basic", {"basic": ["C13", "C14"]})
        self.assertEqual(len(basic), 104)                                         # 2 a week × 52 weeks
        self.assertEqual({c["code"] for c in basic[12:]}, {"C13", "C14"})        # the rest from picked topics
        small = cards_for_plan(self.org, "basic", {"basic": ["C11"]})             # C11 has only 7 cards
        self.assertEqual(len(small), 104)                                         # topped up from all topics
        self.assertEqual(len({c["no"] for c in small}), 104)                      # no duplicates
        ent = cards_for_plan(self.org, "enterprise", {"enterprise": ["C12"]})    # picks are ignored
        self.assertEqual(len(ent), 208)                                           # 4 a week × 52 weeks
        self.assertEqual(len({c["code"] for c in ent[12:]}), 15)                  # every topic
        self.assertEqual(len({c["no"] for c in ent}), 208)
        no_picks = cards_for_plan(self.org, "basic")                              # manager's Basic 24 first
        self.assertEqual(len(no_picks), 104)
        from .plans import _packages

        manager = {c["no"] for c in _packages()["default"] + _packages()["basic"]}
        self.assertEqual({c["no"] for c in no_picks[:len(manager)]}, manager)

    def test_schedules(self):
        import datetime as dt

        from .package_delivery import post_times
        from .plans import schedule_of

        start = dt.datetime(2026, 10, 14, 12, 0, tzinfo=dt.timezone.utc)        # a Wednesday
        trial_slots = post_times(start, 3, schedule_of(self.org))               # Trial: Mon + Thu like Basic
        self.assertEqual([t.strftime("%a %d %b") for t in trial_slots], ["Thu 15 Oct", "Mon 19 Oct", "Thu 22 Oct"])
        self.org.plan = "enterprise"
        self.org.billing = json.dumps({"schedule": {"days": [1, 2, 3, 4], "hour": 9}})
        weekly = post_times(start, 4, schedule_of(self.org))
        self.assertEqual([t.strftime("%a %H") for t in weekly], ["Thu 09", "Fri 09", "Tue 09", "Wed 09"])

    def test_plans_page_and_preview(self):
        data = self.client.get("/api/billing/plans/").json()
        self.assertEqual(data["current"], "trial")
        self.assertTrue(data["can_upgrade"])
        self.assertEqual([p["key"] for p in data["plans"]], ["trial", "basic", "enterprise"])
        self.assertEqual(len(data["categories"]), 15)
        self.assertEqual([p["cards"] for p in data["plans"]], [3, 104, 208])
        prev = self.client.post("/api/billing/preview/", {"plan": "basic", "topics": ["C10"]}, format="json").json()
        self.assertEqual((len(prev["cards"]), prev["total"]), (12, 92))
        self.assertNotIn("message", prev["cards"][0])                             # card text stays on the server

    @override_settings(BILLING_TEST_MODE=True, BILLING_PROVIDER="")
    def test_test_mode_upgrade_activates(self):
        from .plans import package_cards

        resp = self.client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10", "C13"], "seats": 50},
                                format="json")
        self.assertEqual(resp.json()["status"], "activated", resp.content)
        self.org.refresh_from_db()
        self.assertEqual((self.org.plan, self.org.seats_purchased), ("basic", 50))
        self.assertEqual(len({c["code"] for c in package_cards(self.org)[36:]}), 15)  # no picking: every topic
        self.assertNotIn("basic", json.loads(self.org.billing).get("topics", {}))
        bad = self.client.post("/api/billing/checkout/", {"plan": "enterprise",
                                                          "schedule": {"days": [0, 1], "hour": 10}}, format="json")
        self.assertIn("schedule", bad.json())
        self.assertNotIn("topics", bad.json())                                    # Advanced covers all topics
        ok = self.client.post("/api/billing/checkout/", {"plan": "enterprise",
                                                         "schedule": {"days": [0, 1, 3, 4], "hour": 10}}, format="json")
        self.assertEqual(ok.json()["status"], "activated", ok.content)
        self.org.refresh_from_db()
        self.assertEqual(len(json.loads(self.org.billing)["topics"]["enterprise"]), 15)

    @override_settings(BILLING_TEST_MODE=False, BILLING_PROVIDER="")
    def test_without_payment_provider_request_is_pending(self):
        resp = self.client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"]}, format="json")
        self.assertEqual(resp.json()["status"], "pending")
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")
        self.assertEqual(json.loads(self.org.billing)["pending"]["plan"], "basic")

    def test_only_owner_can_check_out(self):
        other = make_user(self.org, microsoft_id="slack:T9:U2")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_access_token(other)}")
        self.assertEqual(client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"]},
                                     format="json").status_code, 403)

    def test_admin_center_upgrade_button(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        home = json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"), ensure_ascii=False)
        self.assertIn("aidl_upgrade", home)
        self.assertIn("Trial · 7 days", home)
        self.assertIn("2 cards a week", home)
        self.assertNotIn("a month", home)


@override_settings(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_test", BILLING_PROVIDER="stripe",
                   STRIPE_PRICES={"basic": "price_basic", "enterprise": "price_ent"}, BILLING_TEST_MODE=False,
                   BILLING_UNLIMITED_ADMIN_EMAILS={"free@aidl.example"})
class StripeBillingTests(TestCase):
    def setUp(self):
        self.org = make_org(slack_team_id="T9", plan="trial")
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", email="owner@acme.example")
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_access_token(self.owner)}")

    def _webhook(self, event):
        import hashlib, hmac, time

        body = json.dumps(event).encode()
        ts = str(int(time.time()))
        sig = hmac.new(b"whsec_test", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        return self.client.post("/api/billing/stripe/webhook/", body, content_type="application/json",
                                HTTP_STRIPE_SIGNATURE=f"t={ts},v1={sig}")

    def test_checkout_creates_stripe_session(self):
        with patch("api.stripe_billing.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.content = b"{}"
            post.return_value.json.return_value = {"url": "https://checkout.stripe.com/c/pay/cs_test_1"}
            resp = self.client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"], "seats": 20}, format="json")
        self.assertEqual(resp.json(), {"status": "redirect", "url": "https://checkout.stripe.com/c/pay/cs_test_1"})
        data = post.call_args.kwargs["data"]
        self.assertEqual((data["mode"], data["line_items[0][price]"], data["line_items[0][quantity]"]),
                         ("subscription", "price_basic", "20"))
        self.assertEqual((data["metadata[app]"], data["metadata[plan]"], data["metadata[topics]"]), ("aidl", "basic", ""))  # no topic picking
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")                       # nothing changes until Stripe confirms

    def test_webhook_activates_paid_upgrade_once(self):
        event = {"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {
            "payment_status": "paid", "customer": "cus_1", "subscription": "sub_1",
            "metadata": {"app": "aidl", "org_id": str(self.org.pk), "plan": "enterprise", "topics": "C12,C13",
                         "days": "0,1,2,3", "hour": "9", "seats": "40", "by": "owner@acme.example"}}}}
        self.assertEqual(self._webhook(event).status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual((self.org.plan, self.org.seats_purchased), ("enterprise", 40))
        from .plans import schedule_of

        self.assertEqual(schedule_of(self.org), {"days": (0, 1, 2, 3), "hour": 9})
        self._webhook(event)                                            # Stripe retry → no second activation
        self.assertEqual(len(json.loads(self.org.billing)["history"]), 1)
        cancel = {"id": "evt_2", "type": "customer.subscription.deleted",
                  "data": {"object": {"id": "sub_1", "metadata": {"app": "aidl"}}}}
        self._webhook(cancel)
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    def test_webhook_rejects_bad_signature_and_other_products(self):
        bad = self.client.post("/api/billing/stripe/webhook/", b"{}", content_type="application/json",
                               HTTP_STRIPE_SIGNATURE="t=1,v1=nope")
        self.assertEqual(bad.status_code, 400)
        other = {"id": "evt_3", "type": "checkout.session.completed",
                 "data": {"object": {"payment_status": "paid", "client_reference_id": "vaptfix-123", "metadata": {}}}}
        self.assertEqual(self._webhook(other).status_code, 200)       # VAPTFIX checkout on the shared account
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    def test_unlimited_admin_upgrades_without_payment(self):
        self.owner.email = "free@aidl.example"
        self.owner.save()
        with patch("api.stripe_billing.requests.post") as post:
            resp = self.client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"]}, format="json")
        self.assertEqual(resp.json()["status"], "activated")
        post.assert_not_called()
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "basic")



def right_answer(member, org, item="traffic_light"):
    from . import quick_checks

    return quick_checks._find(member, org, item)["ok"]


class PolicyCardDeliveredOnceTests(TestCase):
    """An admin approves a policy card: people who are past the road rules get it at once, someone still on an
    earlier step gets it after the Highway Code, and nobody gets the same card twice."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(name="SpinifexIT", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []
        _answer_policy(self.org)                      # the AUP is added: 14 cards approved, none delivered yet
        _approve_all(self.org)
        from .admin_setup import update

        update(self.org, flow_started="2026-10-14")   # the programme has started
        self._event("U5")                             # the employee joins and gets the Welcome card
        self.member = AIDLUser.objects.get(microsoft_id="slack:T9:U5")
        self.calls.clear()

    def _approve_card(self, n, send_on="", **kw):
        from . import aup_store, policy_cards

        a = {} if kw else {"answers": aup_store.answers(self.org, with_tools=False), "fills": dict(AUP_FILLS),
                           "tools": []}
        with self.settings(SLACK_REPLY_SYNC=True), patch("api.slack_client.slack_api", side_effect=self._fake):
            policy_cards.approve(self.org, None, n, a, send_on, **kw)

    def _press_lets_go(self):
        self._press("aidl_flow_start", "start")

    def _past_the_road_rules(self):
        from .licensing import acknowledge

        acknowledge(self.member, "traffic_light")
        acknowledge(self.member, "highway_code")

    def _press(self, action_id, value):
        from urllib.parse import urlencode

        from . import quick_checks

        if action_id == "aidl_flow_tl":
            quick_checks.answer(self.member, self.org, "traffic_light", right_answer(self.member, self.org))

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U5", "team_id": "T9"},
                   "container": {"channel_id": "D5", "message_ts": "1.1"},
                   "actions": [{"action_id": action_id, "value": value}]}
        self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                     "application/x-www-form-urlencoded")

    def _sent(self, n):
        """Messages that give this person policy card n, now or scheduled."""
        mark = f"/api/cards/aup-{n}/"
        return [b for m, b in self.calls
                if m in ("chat.postMessage", "chat.scheduleMessage") and mark in json.dumps(b)
                and b.get("channel") in ("U5", "D7")]

    def test_a_card_approved_on_the_welcome_screen_comes_after_the_road_rules(self):
        self._approve_card(2)
        self._press_lets_go()
        self._press("aidl_flow_tl", "v1")
        self.assertEqual([len(self._sent(n)) for n in (1, 2, 3)], [0, 0, 0])
        self._press("aidl_flow_hc", "next")
        self.assertEqual([len(self._sent(n)) for n in (1, 2, 3)], [1, 0, 0])   # one at a time
        self._press_lets_go()                          # a second press of the same button
        self.assertEqual(len(self._sent(1)), 1)

    def test_a_dated_card_is_scheduled_once_not_again_by_lets_go(self):
        day = (timezone.localdate() + timedelta(days=3)).isoformat()
        self._past_the_road_rules()
        self._approve_card(2, send_on=day)
        self.assertEqual([m for m, b in self.calls if m == "chat.scheduleMessage" and "/api/cards/aup-2/" in json.dumps(b)],
                         ["chat.scheduleMessage"])
        self._press_lets_go()
        self.assertEqual(len([1 for m, b in self.calls
                              if m == "chat.scheduleMessage" and "/api/cards/aup-2/" in json.dumps(b)]), 1)

    def test_a_card_they_agreed_to_is_not_sent_again(self):
        from . import aup_store
        from .licensing import acknowledge

        self._past_the_road_rules()
        self._approve_card(2)
        acknowledge(self.member, aup_store.point_item(2), aup_store.card_version(self.org, 2))
        self._press_lets_go()
        self.assertEqual(len(self._sent(2)), 1)

    def test_a_new_version_is_delivered_again_once(self):
        self._past_the_road_rules()
        self._approve_card(2)
        self._approve_card(2, card_lines=["A different rule.", "Another new rule."])
        self.assertEqual(len(self._sent(2)), 2)        # the first version, then the new one
        self._press_lets_go()
        self.assertEqual(len(self._sent(2)), 2)        # Let's go adds nothing for card 2


class EmployeeFlowTests(TestCase):
    """The design's card flow: Welcome → AUP (14 points) → Traffic Light →
    Highway Code → licence card with the licence image."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(name="SpinifexIT", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []
        _answer_policy(self.org)
        _approve_all(self.org)
        from .admin_setup import update

        update(self.org, flow_started="2026-10-14")
        self._event("U5")
        self.member = AIDLUser.objects.get(microsoft_id="slack:T9:U5")

    def _press(self, action_id, value="x"):
        from urllib.parse import urlencode

        payload = {"type": "block_actions", "team": {"id": "T9"}, "user": {"id": "U5", "team_id": "T9"},
                   "container": {"channel_id": "D5", "message_ts": "1.1"},
                   "actions": [{"action_id": action_id, "value": value}]}
        self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                     "application/x-www-form-urlencoded")

    def _posted(self):
        return [b for m, b in self.calls if m == "chat.postMessage" and b["channel"] == "U5"]

    def test_one_more_step_points_to_the_cards_and_has_no_button(self):
        from . import employee_flow

        message = json.dumps(employee_flow.policy_left(self.member, self.org))
        self.assertIn("One more step for your licence", message)
        self.assertIn("in your messages above", message)
        self.assertNotIn("Show them again", message)
        self.assertNotIn("aidl_flow_policy", message)

    def test_full_flow_to_licence(self):
        from . import aup_store, employee_flow

        self.calls.clear()
        self._press("aidl_flow_start", "start")
        traffic = json.dumps(self._posted())
        self.assertIn("Traffic Light Check", traffic)                             # the road rules come first
        self.assertNotIn("/api/cards/aup-", traffic)
        self._press("aidl_flow_tl", "next")
        self.assertNotIn("Highway Code*", json.dumps(self._posted()[-1]))         # the quick check first
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            employee_flow.advance(self.org, self.member, "aidl_quick_check",
                                  f"traffic_light|{right_answer(self.member, self.org)}", "D5", "1.1")
        self._press("aidl_flow_tl", "next")
        self.assertIn("Highway Code", json.dumps(self._posted()[-1]))
        self._press("aidl_flow_hc", "next")
        self.member.refresh_from_db()
        self.assertFalse(self.member.licence_issued)                             # policy cards still to agree to
        for n, ver in aup_store.required_points(self.org).items():               # one policy card at a time
            card = self._posted()[-1]
            self.assertIn(f"/api/cards/aup-{n}/", json.dumps(card))
            self.assertIn("I agree", json.dumps(card))
            self.assertEqual(card["attachments"][0]["color"], "#14140F")          # design's coloured bar
            self._press("aidl_flow_aup", f"aup_{n}|{ver}")
        # The employee's card (the channel's Admin Center is redrawn too once the licence is issued).
        self.assertIn("Agreed", json.dumps([b for m, b in self.calls if m == "chat.update"
                                            and b["channel"] != self.org.slack_channel_id][-1]))
        self.member.refresh_from_db()
        self.assertTrue(self.member.licence_issued)
        from . import trial

        # A Trial licence is valid for the Trial only (a paid plan: a year, see tests_trial.py).
        self.assertAlmostEqual(self.member.licence_expires_at.timestamp(), trial.ends_at(self.org).timestamp(), delta=1)
        self.assertLess((self.member.licence_expires_at - self.member.licence_issued_at).days, 7)
        ask = json.dumps(self._posted()[-1])                                      # no avatar yet → pick one
        self.assertIn("/api/avatar/start/?u=", ask)
        self.assertIn("aidl_flow_avatar", ask)

        import base64
        import io
        from urllib.parse import parse_qs, urlparse

        from PIL import Image

        from .avatar import start_url

        start = urlparse(start_url(self.member))
        resp = self.client.get(f"{start.path}?{start.query}")
        token = parse_qs(urlparse(resp["Location"]).query)["token"][0]           # → website avatar builder
        self.assertEqual(self.client.get(f"/api/avatar/?token={token}").json()["has_avatar"], False)
        buf = io.BytesIO()
        Image.new("RGB", (200, 220), "#BFE3F0").save(buf, "PNG")
        png = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            saved = self.client.post("/api/avatar/", json.dumps({"token": token, "png": png, "config": {"gender": "girl"}}),
                                     content_type="application/json")
        self.assertTrue(saved.json().get("ok"), saved.content)
        licence = self._posted()[-1]                                              # licence card, with the avatar
        image = next(b for b in licence["attachments"][0]["blocks"] if b["type"] == "image")
        self.assertIn(f"/api/licenses/{self.member.licence_number}.png?s=", image["image_url"])
        self.assertIn("&v=", image["image_url"])
        self.assertIn("It runs until", json.dumps(licence))
        self.assertEqual(self.client.post("/api/avatar/", json.dumps({"token": "bad", "png": png}), content_type="application/json").status_code, 401)

    def test_avatar_is_always_created_never_the_slack_photo(self):
        from . import employee_flow, licence_image

        self.member.licence_issued, self.member.licence_number = True, "AIDL-L-1111-2222"
        self.member.avatar_url = "https://img.example/slack.png"
        self.member.save()
        from .licensing import acknowledge

        _accept_aup(self.member, self.org)                                       # finished every card
        acknowledge(self.member, "traffic_light")
        acknowledge(self.member, "highway_code")
        card = json.dumps(employee_flow.licence(self.member, self.org))
        self.assertIn("/api/avatar/start/?u=", card)                             # asked to create an avatar
        self.assertNotIn("Slack photo", card)
        self.assertIn("Create my licence", json.dumps(employee_flow.welcome(self.member, self.org)))
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            employee_flow.advance(self.org, self.member, "aidl_flow_avatar", "slack", "D5", "1.1")  # old button
        self.member.refresh_from_db()
        self.assertFalse(self.member.avatar_data)                                # nothing taken from Slack
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            employee_flow.remind_everyone(self.org)                              # licensed, no avatar → asked
        self.assertIn("/api/avatar/start/?u=", json.dumps(self._posted()[-1]))
        gone = licence_image.image_url("AIDL-L-0000-0000").split("onrender.com", 1)[-1]
        resp = self.client.get(gone)                                              # revoked / reset licence
        self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"))

    def test_old_version_of_a_card_does_not_count(self):
        from . import aup_store

        self._press("aidl_flow_aup", "aup_5|P5-OLD000")                         # a card that was replaced
        self.assertEqual(aup_store.points_accepted(self.member, self.org), set())
        self.assertIn("This card was updated", json.dumps(self.calls))
        self._press("aidl_flow_aup", f"aup_5|{aup_store.card_version(self.org, 5)}")
        self.assertEqual(aup_store.points_accepted(self.member, self.org), {5})

    def test_licence_image_endpoint(self):
        import base64

        from .licence_image import image_url, save_logo
        from PIL import Image
        import io

        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "#336699").save(buf, "PNG")
        self.org.logo_data = save_logo(buf.getvalue())
        self.org.save()
        self.member.licence_issued = True
        self.member.licence_number = "AIDL-L-1234-5678"
        self.member.save()
        path = image_url("AIDL-L-1234-5678").split("onrender.com", 1)[-1]
        resp = self.client.get(path)
        self.assertEqual(resp["Content-Type"], "image/png")
        self.assertEqual(resp.content[1:4], b"PNG")
        self.assertEqual(self.client.get("/api/licenses/AIDL-L-1234-5678.png?s=wrong").status_code, 404)
        dl = self.client.get(path + "&download=1")
        self.assertIn("attachment", dl["Content-Disposition"])

    def test_card_images_with_logo_on_paid_plans(self):
        import io

        from PIL import Image

        from . import card_image, employee_flow
        from .licence_image import brand_logo, save_logo

        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "#336699").save(buf, "PNG")
        self.org.logo_data = save_logo(buf.getvalue())
        self.org.plan = "trial"
        self.org.save()
        self.assertIsNone(brand_logo(self.org))                                   # Trial: no company logo
        trial_url = card_image.image_url("highway_code", self.org)
        self.assertIn("-aidl", trial_url)                                         # no company logo in the link
        self.org.plan = "basic"
        self.org.save()
        self.assertIsNotNone(brand_logo(self.org))
        for kind in card_image.KINDS:
            path = card_image.image_url(kind, self.org).split("onrender.com", 1)[-1]
            resp = self.client.get(path)
            self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"), kind)
        self.assertNotEqual(card_image.image_url("highway_code", self.org), trial_url)  # Slack refetches
        bad = f"/api/cards/highway_code/{self.org.pk}.png?s=wrong"
        self.assertEqual(self.client.get(bad).status_code, 404)
        for build, kind in ((employee_flow.traffic, "traffic_light"), (employee_flow.highway, "highway_code")):
            blocks = build(self.member, self.org)["attachments"][0]["blocks"]
            image = next(b for b in blocks if b["type"] == "image")
            self.assertIn(f"/api/cards/{kind}/", image["image_url"])
            self.assertTrue(image["alt_text"])                                    # screen readers get the text

    def test_logo_upload_saved(self):
        import io

        from PIL import Image
        from urllib.parse import urlencode

        buf = io.BytesIO()
        Image.new("RGB", (800, 600), "#AA3300").save(buf, "PNG")
        view = {"callback_id": "aidl_logo", "private_metadata": "{}", "state": {"values": {"logo": {"v": {
            "type": "file_input", "files": [{"id": "F1", "url_private_download": "https://files.slack.com/F1/logo.png"}]}}}}}
        payload = {"type": "view_submission", "team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"}, "view": view}
        with patch("requests.get") as get:
            get.return_value.content = buf.getvalue()
            get.return_value.raise_for_status = lambda: None
            self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                         "application/x-www-form-urlencoded")
        self.org.refresh_from_db()
        self.assertTrue(self.org.logo_data)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer xoxb-t")

    def test_admin_center_logo_button(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        def home():
            return json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"), ensure_ascii=False)

        self.assertNotIn("aidl_logo_open", home())                                # Trial: no company logo
        self.assertIn("available on the Basic and Advanced plans", home())
        self.org.plan = "basic"
        self.org.save()
        self.assertIn("aidl_logo_open", home())


class AdminPermissionTests(TestCase):
    """Master admin (can't be removed / changed) + delegated permissions:
    Manage admins and Manage plan & billing."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), admin_seat_limit=10)
        self.master = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Master")
        self.manager = make_user(self.org, microsoft_id="slack:T9:U2", full_name="Mo Manager",
                                 perm_manage_admins=True, perm_billing=False)
        self.other = make_user(self.org, microsoft_id="slack:T9:U3", full_name="Ola Other", perm_manage_admins=False)
        self.calls = []

    def _post(self, user, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"}, **payload}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def test_admin_list_marks_master_and_offers_edit(self):
        from .slack_cards import build_admin_cards_context
        from .slack_modals import add_admin_view

        view = json.dumps(add_admin_view(build_admin_cards_context(self.manager), {}), ensure_ascii=False)
        self.assertIn("👑 Master admin", view)
        self.assertNotIn(f'"value": "{self.master.pk}"', view)              # no Edit / Remove for the master
        self.assertIn("aidl_admin_edit", view)
        self.assertNotIn('"value": "billing"', view)                       # manager can't grant billing

    def test_manager_edits_permissions_within_own_rights(self):
        view = {"callback_id": "aidl_admin_perms", "private_metadata": json.dumps({"user_id": str(self.other.pk)}),
                "state": {"values": {"perms": {"v": {"type": "checkboxes", "selected_options": [
                    {"value": "manage_admins"}, {"value": "billing"}]}}}}}
        self._post("U2", {"type": "view_submission", "view": view})
        self.other.refresh_from_db()
        self.assertTrue(self.other.perm_manage_admins)
        self.assertFalse(self.other.perm_billing)                          # manager doesn't have billing
        self.assertTrue(any(m == "chat.postMessage" and b["channel"] == "U1" for m, b in self.calls))  # master told

    def test_master_cannot_be_edited_or_removed(self):
        from .admin_people import remove_admin

        view = {"callback_id": "aidl_admin_perms", "private_metadata": json.dumps({"user_id": str(self.master.pk)}),
                "state": {"values": {}}}
        resp = self._post("U2", {"type": "view_submission", "view": view}).json()
        self.assertEqual(resp["response_action"], "errors")
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            ok, msg = remove_admin(self.org, self.manager, str(self.master.pk))
        self.assertFalse(ok)
        self.assertIn("master admin can't be removed", msg)

    def test_manager_removes_admin_but_plain_admin_cannot(self):
        from .admin_people import remove_admin

        with patch("api.slack_client.slack_api", side_effect=self._fake):
            self.assertFalse(remove_admin(self.org, self.other, str(self.manager.pk))[0])
            self.assertTrue(remove_admin(self.org, self.manager, str(self.other.pk))[0])

    def test_billing_permission_controls_upgrade(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_access_token(self.manager)}")
        self.assertEqual(client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"]},
                                     format="json").status_code, 403)
        self.manager.perm_billing = True
        self.manager.save()
        with self.settings(BILLING_TEST_MODE=True, BILLING_PROVIDER=""):
            resp = client.post("/api/billing/checkout/", {"plan": "basic", "topics": ["C10"]}, format="json")
        self.assertEqual(resp.json()["status"], "activated")


class CardApprovalTests(TestCase):
    """Admins approve every card before the team gets it (card_approval.py);
    waiting cards are postponed, not dropped."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake
    _event = PlanLimitTests._event

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(name="SpinifexIT", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="trial")
        self.master = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Master")
        self.calls = []
        _answer_policy(self.org)

    def _post(self, user, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"}, "trigger_id": "TR", **payload}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _review(self, action_id, value, view=None, overflow=False):
        action = {"action_id": action_id}
        action.update({"selected_option": {"value": value}} if overflow else {"value": value})
        payload = {"type": "block_actions", "actions": [action]}
        if view is not None:
            payload["view"] = view
        return self._post("U1", payload)

    def test_onboarding_must_be_approved_before_start(self):
        from . import card_approval
        from .models import CardApproval

        self.assertFalse(card_approval.onboarding_ready(self.org))
        for item in card_approval.ONBOARDING:
            self._review("aidl_crv_approve_onb", item)
        self.assertTrue(card_approval.onboarding_ready(self.org))
        row = CardApproval.objects.get(organization_id=str(self.org.pk), card_key="traffic_light")
        self.assertEqual(row.decided_by_name, "Priya Master")                    # audit trail
        _answer_policy(self.org, **{"2.1": "2.1.c"})                              # a new AUP version
        self.assertFalse(card_approval.is_approved(self.org, "aup"))             # needs approving again

    def test_review_popup_months_approve_skip_swap(self):
        from . import card_approval
        from .card_review_slack import review_view

        self.org.plan = "basic"
        self.org.save()
        view = review_view(self.org, 1)
        text = json.dumps(view, ensure_ascii=False)
        for label in ("Onboarding cards", "Month 1 of 12", "Month 2 →", "aidl_crv_card", "Your AI policy"):
            self.assertIn(label, text)
        live = {"id": "V1", "callback_id": "aidl_cards_review", "private_metadata": json.dumps({"month": 1})}
        self._review("aidl_crv_approve_month", "1", view=live)
        self.assertEqual(card_approval.counts(self.org)["approved"], card_approval.per_month(self.org))
        self.assertTrue(any(m == "views.update" and b.get("view_id") == "V1" for m, b in self.calls))
        second = card_approval.month_cards(self.org, 2)
        self._review("aidl_crv_card", f"skip|{second[0]['no']}", view=live, overflow=True)
        self._review("aidl_crv_card", f"swap|{second[1]['no']}", view=live, overflow=True)
        seq = {c["position"]: c for c in card_approval.sequence(self.org)}
        self.assertEqual(seq[second[0]["position"]]["approval"], "skipped")
        swapped = seq[second[1]["position"]]
        self.assertEqual(swapped["swapped_from"], second[1]["no"])               # replaced in the same slot
        self.assertEqual(swapped["category"], second[1]["category"])             # same topic
        self.assertEqual(swapped["approval"], "waiting")                         # the new card needs approving

    def test_waiting_cards_are_postponed_not_sent(self):
        from . import card_approval
        from .models import PackageDelivery
        from .package_delivery import sync_package

        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5", full_name="Jordan",
                           licence_issued=True, licence_number="AIDL-L-1-2")
        seq = card_approval.sequence(self.org)
        card_approval.approve(self.org, [seq[0]["no"], seq[2]["no"]], self.master)   # card 2 not approved
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            sync_package(self.org, member)
        nos = list(PackageDelivery.objects.filter(user_id=str(member.pk)).order_by("post_at")
                   .values_list("card_no", flat=True))
        self.assertEqual(nos, [seq[0]["no"], seq[2]["no"]])                      # card 2 waits, card 3 takes its slot
        last = PackageDelivery.objects.get(user_id=str(member.pk), card_no=seq[2]["no"]).post_at
        card_approval.approve(self.org, [seq[1]["no"]], self.master)              # approved later →
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            sync_package(self.org, member)
        late = PackageDelivery.objects.get(user_id=str(member.pk), card_no=seq[1]["no"])
        self.assertGreater(late.post_at, last)                                   # … follows the last scheduled card
        sent = [b for m, b in self.calls if m in ("chat.postMessage", "chat.scheduleMessage")]
        self.assertIn("/api/cards/pkg-", json.dumps(sent))                       # awareness cards are images
        self.assertIn("aidl_employee_menu", json.dumps(sent))                    # … with the Menu

    def test_employee_waits_for_unapproved_card_then_gets_it(self):
        from . import employee_flow
        from .admin_setup import update

        update(self.org, flow_started="2026-10-14")
        self._event("U5")
        member = AIDLUser.objects.get(microsoft_id="slack:T9:U5")
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            employee_flow.advance(self.org, member, "aidl_flow_start", "start", "D5", "1.1")
        self.assertIn("waiting for approval", json.dumps(self.calls[-1]))      # the Traffic Light isn't approved
        self.calls.clear()
        self._review("aidl_crv_approve_onb", "traffic_light")
        posted = [b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") == "U5"]
        self.assertIn("/api/cards/traffic_light/", json.dumps(posted))           # sent once approved

    def test_card_images_render(self):
        from . import card_image
        from .plans import package_cards

        for kind in ("aup-1", "aup-14", f"pkg-{package_cards(self.org)[0]['no']}"):
            path = card_image.image_url(kind, self.org).split("onrender.com", 1)[-1]
            resp = self.client.get(path)
            self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"), kind)
        self.assertEqual(self.client.get(f"/api/cards/pkg-zzz/{self.org.pk}.png?s=x").status_code, 404)
        from . import image_cache
        from .models import CardImage

        self.assertTrue(CardImage.objects.filter(key__contains=":aup-1:").exists())  # kept in the database
        image_cache._MEMORY.clear()
        path = card_image.image_url("aup-1", self.org).split("onrender.com", 1)[-1]
        with patch("api.card_image.render", side_effect=AssertionError("drawn again")):
            resp = self.client.get(path)                                         # served without drawing
        self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"))
        self.assertIn("immutable", resp["Cache-Control"])

    def test_needs_permission_and_reminds_approvers(self):
        from datetime import timedelta

        from django.utils import timezone

        from . import card_approval

        helper = make_user(self.org, microsoft_id="slack:T9:U2", full_name="Mo Helper", perm_approve_cards=False)
        self._post("U2", {"type": "block_actions", "actions": [{"action_id": "aidl_crv_approve_all", "value": "1"}],
                          "response_url": "https://hooks.example/r"})
        self.assertEqual(card_approval.counts(self.org)["approved"], 0)          # no permission → nothing changes
        helper.perm_approve_cards = True
        helper.save()
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            told = card_approval.remind(self.org)
        self.assertEqual(told, 2)                                                # master + helper
        dms = [b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") in ("U1", "U2")]
        self.assertIn("aidl_crv_approve_list", json.dumps(dms))
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            self.assertEqual(card_approval.remind(self.org), 0)                  # not again the same week
            self.assertEqual(card_approval.remind(self.org, now=timezone.now() + timedelta(days=8)), 2)


class AppRequestTests(TestCase):
    """Employees ask for an app; admins with Approve Apps decide in Slack."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.master = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Master")
        self.emp = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5", full_name="Jordan")
        self.emp2 = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U6", full_name="Sam")
        self.calls = []

    def _post(self, user, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"}, "trigger_id": "TR", **payload}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def _request(self, user, name="Perplexity", data="amber"):
        values = {"name": {"v": {"value": name}}, "website": {"v": {"value": "https://perplexity.ai"}},
                  "purpose": {"v": {"value": "Research summaries"}},
                  "data": {"v": {"selected_option": {"value": data}}}}
        return self._post(user, {"type": "view_submission", "view": {
            "callback_id": "aidl_app_request", "private_metadata": "{}", "state": {"values": values}}})

    def test_request_approve_flow(self):
        from .models import AppRequest, RegisteredApp

        self._post("U5", {"type": "block_actions", "actions": [{"action_id": "aidl_app_request_open", "value": "x"}]})
        self.assertTrue(any(m == "views.open" for m, _b in self.calls))           # employees can open the popup
        self.assertEqual(self._request("U5").json(), {"response_action": "clear"})
        req = AppRequest.objects.get(organization_id=str(self.org.pk))
        to_admin = [b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") == "U1"]
        self.assertIn("aidl_appreq_approve", json.dumps(to_admin))               # the approver got the request
        self._request("U6", name="perplexity")                                   # same app again
        self.assertEqual(AppRequest.objects.count(), 1)
        self.assertEqual(len(json.loads(AppRequest.objects.get().requester_ids)), 2)
        self.calls.clear()
        self._post("U1", {"type": "block_actions", "actions": [{"action_id": "aidl_appreq_approve",
                                                                "value": str(req.pk)}]})
        app = RegisteredApp.objects.get(organization_id=str(self.org.pk), name="Perplexity")
        self.assertEqual((app.status, app.data_allowed), ("approved", "internal"))
        told = {b.get("channel") for m, b in self.calls if m == "chat.postMessage"}
        self.assertTrue({"U5", "U6"} <= told)                                    # both requesters told
        self.calls.clear()
        self._request("U5", name="PERPLEXITY")                                   # already approved
        self.assertEqual(AppRequest.objects.count(), 1)
        self.assertIn("already approved", json.dumps(self.calls))

    def test_reject_with_reason(self):
        from .models import AppRequest

        self._request("U5", name="SketchyAI", data="red")
        req = AppRequest.objects.get()
        self._post("U1", {"type": "view_submission", "view": {
            "callback_id": "aidl_app_reject", "private_metadata": json.dumps({"request": str(req.pk)}),
            "blocks": [{"type": "input", "block_id": "text"}],
            "state": {"values": {"text": {"v": {"value": "Stores prompts for training"}}}}}})
        req.refresh_from_db()
        self.assertEqual((req.status, req.reason), ("rejected", "Stores prompts for training"))
        self.assertIn("Stores prompts for training",
                      json.dumps([b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") == "U5"]))

    def test_only_app_approvers_decide(self):
        from .models import AppRequest

        make_user(self.org, microsoft_id="slack:T9:U2", full_name="No Apps", perm_approve_apps=False)
        self._request("U5")
        req = AppRequest.objects.get()
        self._post("U2", {"type": "block_actions", "response_url": "https://hooks.example/r",
                          "actions": [{"action_id": "aidl_appreq_approve", "value": str(req.pk)}]})
        req.refresh_from_db()
        self.assertEqual(req.status, "pending")


class CardAckTests(TestCase):
    """✅ Got it · ☰ Menu · reminders · acknowledgement numbers for admins
    (design E:\\slack-cards.html)."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake

    def setUp(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import PackageDelivery
        from .plans import package_cards
        from .slack_client import encrypt_token

        self.org = make_org(name="Secureitlab", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="basic", seats_purchased=50)
        self.master = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Master")
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5",
                                full_name="Jordan Ellis", licence_issued=True, licence_number="AIDL-L-1-2")
        _answer_policy(self.org)
        _approve_all(self.org)
        self.calls = []
        now = timezone.now()
        self.cards = package_cards(self.org)[:12]
        self.rows = []
        for i, c in enumerate(self.cards):  # 12 cards sent, every 3 days, oldest first
            self.rows.append(PackageDelivery.objects.create(
                organization_id=str(self.org.pk), user_id=str(self.member.pk), package="basic", card_no=c["no"],
                post_order=i + 1, post_at=now - timedelta(days=3 * (12 - i)), status="sent", slack_channel_id="D7",
                message_ts=f"{100 + i}.1"))

    def _post(self, user, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": user, "team_id": "T9"}, "trigger_id": "TR", **payload}
        with patch("api.slack_client.slack_api", side_effect=self._fake), \
                patch("api.card_ack.slack_client.slack_api", side_effect=self._fake):
            return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                                "application/x-www-form-urlencoded")

    def test_card_has_got_it_and_menu(self):
        from .package_delivery import card_blocks

        text = json.dumps(card_blocks(self.org, self.cards[0], 1, 104))
        for part in ("aidl_card_ack", "aidl_employee_menu", f"card|{self.cards[0]['no']}", self.cards[0]["hook"]):
            self.assertIn(part, text)
        self.assertNotIn("aidl_my_cards", text)

    def test_got_it_updates_the_same_message_and_counts(self):
        row = self.rows[-1]
        self._post("U5", {"type": "block_actions", "container": {"channel_id": "D7", "message_ts": row.message_ts},
                          "actions": [{"action_id": "aidl_card_ack", "block_id": "aidl_card_footer",
                                       "value": row.card_no}]})
        row.refresh_from_db()
        self.assertIsNotNone(row.acked_at)
        upd = next(b for m, b in self.calls if m == "chat.update" and b.get("ts") == row.message_ts)
        self.assertIn("Acknowledged", json.dumps(upd))
        self.assertNotIn("aidl_card_ack", json.dumps(upd))                       # Got it is gone
        counter = [b for m, b in self.calls if m == "chat.postMessage" and b.get("channel") == "U1"]
        self.assertIn("Today: 1 acknowledged", json.dumps(counter))              # master's live message

    def _with_avatar(self):
        self.member.avatar_data = "x"
        self.member.save(update_fields=["avatar_data"])

    def test_licence_card_has_its_actions_under_the_image_and_one_menu(self):
        from . import employee_flow

        self._with_avatar()
        blocks = employee_flow.licence(self.member, self.org)["attachments"][0]["blocks"]
        at = next(i for i, b in enumerate(blocks) if b["type"] == "image")
        self.assertEqual([e["action_id"] for e in blocks[at + 1]["elements"]],
                         ["aidl_link_download", "aidl_licence_share", "aidl_link_share"])
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("aidl_employee_menu", text)
        for gone in ("aidl_my_cards", "My cards", "aidl_link_avatar", "aidl_app_request_open"):
            self.assertNotIn(gone, text)

    def test_menu_offers_change_avatar_until_it_is_used(self):
        from django.utils import timezone

        from . import employee_flow

        text = lambda: json.dumps(employee_flow.menu_view(self.member, "licence"), ensure_ascii=False)
        self.assertNotIn("Change avatar", text())                                # nothing to change yet
        self.assertIn("aidl_app_request_open", text())
        self._with_avatar()
        self.assertIn("Change avatar", text())
        self.member.avatar_changed_at = timezone.now()
        self.member.save(update_fields=["avatar_changed_at"])
        self.assertNotIn("Change avatar", text())                                # gone for good
        self.assertIn("aidl_app_request_open", text())

    def test_avatar_can_be_changed_once_on_the_server(self):
        import base64
        import io

        from PIL import Image

        from .avatar import _token

        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "#BFE3F0").save(buf, "PNG")
        png = base64.b64encode(buf.getvalue()).decode()

        def save(member):
            with patch("api.slack_client.slack_api", side_effect=self._fake):
                return self.client.post("/api/avatar/", json.dumps({"token": _token(member), "png": png}),
                                        content_type="application/json")

        first = save(self.member)                                                # creating isn't a change
        self.assertEqual(first.status_code, 200, first.content)
        self.assertFalse(first.json()["locked"])
        self.member.refresh_from_db()
        self.assertIsNone(self.member.avatar_changed_at)
        bad = self.client.post("/api/avatar/", json.dumps({"token": _token(self.member), "png": "bad"}),
                               content_type="application/json")
        self.assertEqual(bad.status_code, 400)                                   # a bad file doesn't use it up
        self.member.refresh_from_db()
        self.assertIsNone(self.member.avatar_changed_at)
        self.assertTrue(save(self.member).json()["locked"])                      # the one change
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.avatar_changed_at)
        stored = self.member.avatar_data
        again = save(self.member)
        self.assertEqual(again.status_code, 409)                                 # an old link can't do it again
        self.assertIn("detail", again.json())
        self.member.refresh_from_db()
        self.assertEqual(self.member.avatar_data, stored)
        read = self.client.get(f"/api/avatar/?token={_token(self.member)}").json()
        self.assertTrue(read["locked"])
        teams = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="ms-1", email="t@example.com",
                          avatar_data="x")
        self.assertEqual(save(teams).status_code, 200)                           # the same in Teams
        self.assertEqual(save(teams).status_code, 409)

    def test_menu_button_opens_the_menu_and_old_my_cards_buttons_do_too(self):
        no = self.cards[2]["no"]
        for action_id, value in (("aidl_employee_menu", f"card|{no}"), ("aidl_my_cards", no)):
            self.calls.clear()
            self._post("U5", {"type": "block_actions", "actions": [{"action_id": action_id, "value": value}]})
            opened = next(b for m, b in self.calls if m == "views.open")
            self.assertEqual(opened["view"]["callback_id"], "aidl_employee_menu")
            self.assertIn(f"card|{no}", json.dumps(opened))                      # the request still names the card
        self.calls.clear()
        self._post("U5", {"type": "block_actions", "actions": [{"action_id": "aidl_my_cards", "value": "0"}]})
        self.assertIn("aidl_app_request_open", json.dumps(next(b for m, b in self.calls if m == "views.open")))

    def test_request_from_the_menu_opens_on_top_of_it(self):
        self._post("U5", {"type": "block_actions", "view": {"id": "V1", "callback_id": "aidl_employee_menu"},
                          "actions": [{"action_id": "aidl_app_request_open", "value": "licence"}]})
        self.assertTrue(any(m == "views.push" for m, _b in self.calls))

    def test_share_opens_a_popup_with_the_link(self):
        self._post("U5", {"type": "block_actions", "actions": [{"action_id": "aidl_licence_share", "value": "share"}]})
        opened = next(b for m, b in self.calls if m == "views.open")
        text = json.dumps(opened)
        self.assertIn("/api/licenses/AIDL-L-1-2/?s=", text)  # the public licence page (licence_views.licence_page)
        self.assertNotIn("#verify", text)
        for part in ("twitter.com", "facebook.com", "wa.me"):
            self.assertIn(part, text)

    def test_one_reminder_after_7_days_then_overdue_and_admin_remind(self):
        from datetime import timedelta

        from django.utils import timezone

        from . import card_ack

        with patch("api.card_ack.slack_client.slack_api", side_effect=self._fake):
            sent = card_ack.send_reminders(self.org)
            self.assertEqual(card_ack.send_reminders(self.org), 0)               # only once per card
        self.assertEqual(sent, 10)                                               # cards older than 7 days
        replies = [b for m, b in self.calls if m == "chat.postMessage" and b.get("thread_ts")]
        self.assertEqual(len(replies), 10)                                       # thread replies under the cards
        self.assertIn("only reminder", json.dumps(replies[0]))
        later = timezone.now() + timedelta(days=4)
        stats = card_ack.admin_stats(self.org, now=later)
        self.assertEqual([p["name"] for p in stats["overdue"]], ["Jordan Ellis"])  # one row per person
        self.calls.clear()
        with patch("api.card_ack.slack_client.slack_api", side_effect=self._fake), \
                patch("api.card_ack.timezone.now", return_value=later):
            self.assertTrue(card_ack.remind_person(self.org, self.master, str(self.member.pk)))
        self.assertIn("Priya Master", json.dumps(self.calls))                    # "asked you to take a look"

    def test_admin_center_and_review_show_acknowledgements(self):
        from django.utils import timezone

        from .card_review_slack import review_view
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context
        from .admin_setup import update

        for r in self.rows[:6]:
            r.acked_at = timezone.now()
            r.save()
        update(self.org, flow_started="2026-10-01")
        home = json.dumps(admin_card_blocks(build_admin_cards_context(self.master), "home"), ensure_ascii=False)
        for part in ("Cards acknowledged this month", "Last week", "Today: 6 acknowledged", "Most acknowledged",
                     "aidl_ack_alerts"):
            self.assertIn(part, home)
        review = json.dumps(review_view(self.org, 1), ensure_ascii=False)
        self.assertIn("How topics are landing", review)
        self.assertIn("% acknowledged", review)

    def test_alerts_settings_saved_per_admin(self):
        from . import card_ack

        helper = make_user(self.org, microsoft_id="slack:T9:U2", full_name="Mo Helper")
        self.assertEqual(card_ack.prefs_for(self.org, self.master), {"live": "counter", "late": "alert"})
        self.assertEqual(card_ack.prefs_for(self.org, helper)["live"], "none")
        values = {"live": {"v": {"selected_option": {"value": "every"}}},
                  "late": {"v": {"selected_option": {"value": "weekly"}}}}
        self.assertIn("notice", card_ack.save_alerts(self.org, helper, {"state": {"values": values}}))
        self.assertEqual(card_ack.prefs_for(self.org, helper), {"live": "every", "late": "weekly"})

    def test_request_from_a_card_names_the_card(self):
        from .models import AppRequest

        no = self.cards[2]["no"]
        self._post("U5", {"type": "block_actions", "actions": [{"action_id": "aidl_app_request_open",
                                                                "value": f"card|{no}"}]})
        opened = next(b for m, b in self.calls if m in ("views.open", "views.update"))
        self.assertIn("Asked from card", json.dumps(opened))
        values = {"name": {"v": {"value": "Perplexity"}}, "purpose": {"v": {"value": "Research"}},
                  "data": {"v": {"selected_option": {"value": "green"}}}}
        self._post("U5", {"type": "view_submission", "view": {
            "callback_id": "aidl_app_request", "private_metadata": opened["view"]["private_metadata"],
            "state": {"values": values}}})
        self.assertEqual(AppRequest.objects.get().from_card, self.cards[2]["title"])


@override_settings(POLICY_QUESTION_SET="classic")  # classic wording
class ApprovedToolsListTests(TestCase):
    """Only Approved apps appear on the lists employees see."""

    def setUp(self):
        from .aup_store import save_answers

        self.org = make_org(slack_team_id="T9", plan="basic")
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1")
        self.save_answers = save_answers

    def _app(self, name, status, app_type="ai"):
        return RegisteredApp.objects.create(organization_id=str(self.org.pk), name=name, app_type=app_type, status=status)

    def _allowed(self):
        from .aup import generate_aup

        aup = generate_aup(self.org)
        return [a["name"] for a in aup["allowed_ai"] + aup["allowed_it"]]

    def test_prohibited_and_pending_apps_are_not_listed(self):
        self._app("Claude", "approved")
        self._app("Jira", "approved", "it")
        self._app("Otter.ai", "rejected")
        self._app("Shadow Drive", "rejected", "it")
        self._app("Maybe AI", "pending")
        allowed = self._allowed()
        self.assertIn("Claude", allowed)
        self.assertIn("Jira", allowed)
        for name in ("Otter.ai", "Shadow Drive", "Maybe AI"):
            self.assertNotIn(name, allowed)

    def test_older_duplicate_rows_count_as_prohibited(self):
        self._app("Otter.ai", "approved")
        self._app("otter.ai", "rejected")
        self.assertNotIn("Otter.ai", self._allowed())

    def test_adding_an_app_again_replaces_the_old_decision(self):
        from .admin_ops import add_registered_app

        add_registered_app(self.org, app_type="ai", name="Notion AI", status="approved")
        add_registered_app(self.org, app_type="ai", name=" notion ai ", status="rejected")
        rows = RegisteredApp.objects.filter(organization_id=str(self.org.pk), name__iexact="Notion AI")
        self.assertEqual([r.status for r in rows], ["rejected"])
        self.assertNotIn("Notion AI", self._allowed())
        add_registered_app(self.org, app_type="ai", name="Notion AI", status="approved")
        self.assertIn("Notion AI", self._allowed())

    def test_a_policy_answer_does_not_overturn_prohibited(self):
        from .slack_cards import _apply_app_effects, _app_row

        rows = [_app_row("ChatGPT", "Assistant / Chatbot", "None", "Prohibited")]
        fx = {"apps_mode": "any_public", "enterprise_only": False}
        statuses = {a["name"]: a["status"] for a in _apply_app_effects(rows, fx)}
        self.assertEqual(statuses["ChatGPT"], "Prohibited")
        self.assertEqual(statuses["Claude"], "Approved")

    def test_policy_card_drops_a_tool_marked_prohibited_later(self):
        from . import aup_store, card_image, policy_cards as pc

        a = aup_store.answers(self.org)
        a["answers"]["7.1"] = pc.APPROVED_AI
        a["tools"] = ["ChatGPT", "Claude", "Gemini"]
        pc.approve(self.org, self.admin, 7, a, deliver=False)
        saved = aup_store.card(self.org, 7)["lines"]
        self.assertIn("Approved AI tools: ChatGPT, Claude and Gemini.", saved)
        before = card_image.version_for("aup-7", self.org)
        agreed = aup_store.card_version(self.org, 7)
        self._app("chatgpt", "rejected")
        shown = json.dumps(pc.card_rules(self.org, 7, saved))
        self.assertNotIn("ChatGPT", shown)
        self.assertIn("Claude", shown)
        self.assertNotEqual(before, card_image.version_for("aup-7", self.org))   # Slack fetches the new picture
        self.assertEqual(aup_store.card_version(self.org, 7), agreed)            # nobody has to agree again
        clauses = " ".join(c["text"] for c in aup_store.point(self.org, 7)["clauses"])
        self.assertNotIn("ChatGPT", clauses)
        self.assertNotIn("ChatGPT", aup_store.answers(self.org)["tools"])

    def test_tool_marked_prohibited_cannot_be_picked_or_pasted(self):
        from . import aup_store, policy_cards as pc
        from .policy_cards_slack import _tools_options, read_state

        self._app("ChatGPT Team", "rejected")
        offered = json.dumps(_tools_options(self.org, []))
        self.assertNotIn("ChatGPT Team", offered)
        self.assertIn("Microsoft 365 Copilot", offered)
        a = aup_store.answers(self.org)
        a["answers"]["7.1"] = pc.APPROVED_AI
        a["tools"] = ["ChatGPT Team", "Claude"]
        pc.approve(self.org, self.admin, 7, a, deliver=False)
        self.assertNotIn("ChatGPT Team", " ".join(aup_store.card(self.org, 7)["lines"]))
        view = {"state": {"values": {f"paste_0": {"v": {"value": "ChatGPT Team, Perplexity"}}}}}
        pasted = read_state(self.org, view)[3]
        self.assertEqual(pasted, ["Perplexity"])

    def test_employee_is_not_told_a_prohibited_duplicate_is_approved(self):
        from . import app_requests

        self._app("Otter.ai", "approved")
        self._app("Otter.ai", "rejected")
        self.assertNotIn("Otter.ai", self._allowed())
        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5")
        values = {"name": {"v": {"value": "Otter.ai"}}, "purpose": {"v": {"value": "Notes"}},
                  "data": {"v": {"selected_option": {"value": "green"}}}}
        with patch("api.slack_client.slack_api", return_value={"ok": True, "channel": {"id": "D1"}, "ts": "1.1"}), \
                patch("api.slack_modals.in_background") as bg:
            app_requests.submit(member, self.org, {"private_metadata": "{}", "state": {"values": values}})
        self.assertFalse(any("already approved" in str(c) for c in bg.call_args_list))


@override_settings(STRIPE_SECRET_KEY="sk_test_x", BILLING_PROVIDER="stripe", BILLING_TEST_MODE=False,
                   STRIPE_PRICES={"basic": "price_basic", "enterprise": "price_ent"})
@override_settings(INTERNAL_SLACK_TEAMS={"T0INTERNAL"}, INTERNAL_PROMO_ENABLED=True, INTERNAL_PROMO_CODE="AIDL_INTERNAL_QA")
class PromoCodeTests(TestCase):
    """The internal promo code: one fixed code from settings (no database entry), redeemed only on the website's
    plans page, only for our own Slack workspace on Trial, never through Stripe."""

    WORKSPACE = "T0INTERNAL"

    def setUp(self):
        self.org = make_org(slack_team_id=self.WORKSPACE, plan="trial")
        self.tester = make_user(self.org, microsoft_id=f"slack:{self.WORKSPACE}:U1", email="tester@secureitlab.example")
        self.other_org = make_org(name="Other", slack_team_id="T0OTHER99", plan="trial")
        self.other = make_user(self.other_org, microsoft_id="slack:T0OTHER99:U1", email="owner@other.example")
        self.code = "AIDL_INTERNAL_QA"
        p = patch("api.slack_client.slack_api", return_value={"ok": True})
        p.start()
        self.addCleanup(p.stop)
        stripe = patch("api.stripe_billing.requests.post")
        self.stripe = stripe.start()
        self.addCleanup(stripe.stop)

    def _slack(self, user, payload):
        team = user.microsoft_id.split(":")[1]
        slack_id = user.microsoft_id.split(":")[2]
        body = {"team": {"id": team}, "user": {"id": slack_id, "team_id": team}, **payload}
        with patch("api.slack_interactions.verify_slack_signature", return_value=True), \
                self.settings(SLACK_REPLY_SYNC=True):
            return self.client.post("/api/slack/interactions/", {"payload": json.dumps(body)})

    def _schedule(self, user, days, hour=9):
        return self._slack(user, {"type": "view_submission", "view": {
            "callback_id": "aidl_promo_schedule", "private_metadata": "{}",
            "state": {"values": {"days": {"v": {"selected_options": [{"value": str(d)} for d in days]}},
                                 "hour": {"v": {"selected_option": {"value": str(hour)}}}}}}})

    def _api(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_access_token(user)}")
        return client

    def _promo(self, user, code=None, **extra):
        with self.settings(SLACK_REPLY_SYNC=True):
            return self._api(user).post("/api/billing/promo/", {"code": self.code if code is None else code, **extra},
                                        format="json")

    def _plans(self, user):
        return self._api(user).get("/api/billing/plans/").json()

    def _website(self, user, **body):
        return self._api(user).post("/api/billing/checkout/", body, format="json")

    def _staff(self):
        from django.contrib.auth.models import User

        client = self.client_class()
        client.force_login(User.objects.create_superuser("ops", "ops@aidl.example", "pw-not-used"))
        return client

    # ---- who sees the box
    def test_the_box_is_offered_to_our_trial_organization_with_no_database_entry(self):
        self.assertTrue(self._plans(self.tester)["promo_available"])

    def test_nobody_else_is_offered_it(self):
        self.assertNotIn("promo_available", self._plans(self.other))                 # another Slack workspace
        teams = make_org(name="On Teams", teams_team_id="team-1", ms_tenant_id="tenant-1", plan="trial")
        self.assertNotIn("promo_available", self._plans(make_user(teams, email="t@teams.example")))
        helper = make_user(self.org, microsoft_id=f"slack:{self.WORKSPACE}:U9", email="helper@secureitlab.example")
        self.assertNotIn("promo_available", self._plans(helper))                     # no billing permission

    def test_only_a_trial_organization_is_offered_it(self):
        for plan in ("basic", "enterprise"):
            self.org.plan = plan
            self.org.save()
            self.assertNotIn("promo_available", self._plans(self.tester), plan)

    def test_the_server_side_switch_turns_it_off(self):
        for off in ({"INTERNAL_PROMO_ENABLED": False}, {"INTERNAL_PROMO_CODE": ""}):
            with self.settings(**off):
                self.assertNotIn("promo_available", self._plans(self.tester), off)
                self.assertEqual(self._promo(self.tester).status_code, 400, off)
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")
        self.assertTrue(self._plans(self.tester)["promo_available"])                  # and back on

    def test_the_code_can_be_rotated_in_settings(self):
        with self.settings(INTERNAL_PROMO_CODE="ROTATED_CODE"):
            self.assertEqual(self._promo(self.tester).status_code, 400)               # the old one no longer works
            self.assertEqual(self._promo(self.tester, "rotated_code").status_code, 200)

    # ---- redeeming
    def test_our_workspace_gets_full_enterprise_without_stripe_and_the_admin_center_refreshes(self):
        from django.conf import settings

        from .plans import PLANS, plan_key, total_cards

        with patch("api.billing.refresh_slack") as refresh:
            resp = self._promo(self.tester, " aidl_internal_qa ")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["status"], "activated")
        self.assertIn("No payment was taken", resp.json()["message"])
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "enterprise")
        billing = json.loads(self.org.billing)
        self.assertEqual((billing["history"][-1]["how"], billing["history"][-1]["promo"]), ("promo", self.code))
        self.assertNotIn("stripe", billing)
        key = plan_key(self.org)
        self.assertTrue(PLANS[key]["all_topics"])
        self.assertTrue(PLANS[key]["custom_schedule"])
        self.assertEqual(total_cards(key), 208)
        self.assertIn(key, settings.AUP_UPLOAD_PLANS)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[0].pk, self.org.pk)
        self.stripe.assert_not_called()
        plans = self._plans(self.tester)
        self.assertEqual(plans["current"], "enterprise")
        self.assertNotIn("promo_available", plans)                                    # the box goes away

    def test_a_second_use_is_refused(self):
        self._promo(self.tester)
        self.assertIn("already", self._promo(self.tester).json()["code"][0])

    def test_wrong_codes_are_refused(self):
        for code in ("AIDL_INTERNAL_QB", "TESTING_QA", "", "   "):
            self.assertEqual(self._promo(self.tester, code).status_code, 400, code)
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    # ---- who may not
    def test_another_workspace_is_refused_even_with_the_right_code(self):
        resp = self._promo(self.other)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"code": ["This code isn't valid for this workspace."]})  # as for a wrong code
        self.other_org.refresh_from_db()
        self.assertEqual(self.other_org.plan, "trial")
        self.stripe.assert_not_called()

    def test_the_workspace_cannot_be_chosen_from_the_request(self):
        spoof = {"slack_team_id": self.WORKSPACE, "team_id": self.WORKSPACE, "workspace": self.WORKSPACE,
                 "organization_id": str(self.org.pk), "org": str(self.org.pk)}
        resp = self._api(self.other).post(f"/api/billing/promo/?slack_team_id={self.WORKSPACE}&team_id={self.WORKSPACE}",
                                          {"code": self.code, **spoof}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.org.refresh_from_db()
        self.other_org.refresh_from_db()
        self.assertEqual((self.other_org.plan, self.org.plan), ("trial", "trial"))
        # and our tester is judged on their own account, whatever workspace the request claims
        self.assertEqual(self._promo(self.tester, slack_team_id="T0OTHER99", team_id="T0OTHER99").status_code, 200)
        self.org.refresh_from_db()
        self.other_org.refresh_from_db()
        self.assertEqual((self.org.plan, self.other_org.plan), ("enterprise", "trial"))

    def test_only_people_who_manage_the_plan_can_redeem(self):
        helper = make_user(self.org, microsoft_id=f"slack:{self.WORKSPACE}:U9", email="helper@secureitlab.example")
        self.assertEqual(self._promo(helper).status_code, 403)
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id=f"slack:{self.WORKSPACE}:U8",
                            email="learner@secureitlab.example")
        self.assertEqual(self._promo(learner).status_code, 403)
        self.assertIn(APIClient().post("/api/billing/promo/", {"code": self.code}, format="json").status_code, (401, 403))
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    def test_teams_organizations_are_refused(self):
        from . import billing

        org = make_org(name="On Teams", teams_team_id="team-1", ms_tenant_id="tenant-1", plan="trial")
        admin = make_user(org, email="t@teams.example")
        with self.assertRaises(billing.UpgradeError) as ctx:
            billing.redeem(org, admin, self.code)
        self.assertIn("Slack", ctx.exception.errors["promo_code"])
        self.assertEqual(self._promo(admin).status_code, 400)
        self.assertFalse(billing.promo_available(org, admin))
        org.refresh_from_db()
        self.assertEqual(org.plan, "trial")

    def test_paid_plans_and_real_subscriptions_are_never_touched(self):
        cases = [
            ("basic", json.dumps({"stripe": {"subscription": "sub_1"}}), "paid subscription"),        # paying
            ("basic", "", "paid subscription"),                                                         # set up by hand
            ("trial", json.dumps({"stripe": {"subscription": "sub_2"}}), "paid subscription"),
            ("enterprise", json.dumps({"history": [{"plan": "enterprise", "how": "test_mode"}]}), "Trial plan"),
        ]
        for plan, billing_json, message in cases:
            self.org.plan = plan
            self.org.billing = billing_json
            self.org.save()
            self.assertIn(message, self._promo(self.tester).json()["code"][0], (plan, billing_json))
            self.assertNotIn("promo_available", self._plans(self.tester), (plan, billing_json))
            self.org.refresh_from_db()
            self.assertEqual((self.org.plan, self.org.billing), (plan, billing_json))
        self.stripe.assert_not_called()

    # ---- Slack has no code entry any more
    def test_slack_no_longer_offers_a_code_entry_but_keeps_upgrade_plan(self):
        from . import slack_promo
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        home = json.dumps(admin_card_blocks(build_admin_cards_context(self.tester), "home"), ensure_ascii=False)
        self.assertNotIn("aidl_promo_open", home)
        self.assertNotIn("Enter promo code", home)
        self.assertIn("aidl_upgrade", home)                       # the way to the plans page stays
        self.assertFalse(hasattr(slack_promo, "code_view") or hasattr(slack_promo, "submit_code"))

    def test_an_old_slack_code_button_or_popup_does_nothing(self):
        with patch("api.slack_interactions._open_modal") as opened:
            resp = self._slack(self.tester, {"type": "block_actions", "trigger_id": "t", "response_url": "https://x",
                                             "actions": [{"action_id": "aidl_promo_open", "value": "promo"}]})
        self.assertEqual(resp.status_code, 200)
        opened.assert_not_called()
        resp = self._slack(self.tester, {"type": "view_submission", "view": {
            "callback_id": "aidl_promo", "private_metadata": "{}",
            "state": {"values": {"code": {"v": {"value": self.code}}}}}})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"")
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    def test_after_the_code_change_schedule_stays_in_slack(self):
        from .plans import schedule_of
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        self._promo(self.tester)
        blocks = json.dumps(admin_card_blocks(build_admin_cards_context(self.tester), "home"))
        self.assertIn("aidl_promo_schedule", blocks)
        self.assertNotIn("aidl_upgrade", blocks)

        self.assertEqual(self._schedule(self.tester, [0, 1]).json()["response_action"], "errors")
        self.assertEqual(self._schedule(self.tester, [0, 2, 3, 4], 9).json()["response_action"], "update")
        self.org.refresh_from_db()
        self.assertEqual(schedule_of(self.org), {"days": (0, 2, 3, 4), "hour": 9})
        self.assertEqual(self.org.plan, "enterprise")
        self.stripe.assert_not_called()

    def test_schedule_popup_is_refused_without_testing_access(self):
        self.assertEqual(self._schedule(self.other, [0, 1, 3, 4]).json()["response_action"], "errors")

    # ---- the website's payment flows are unchanged
    def test_the_website_never_sends_testing_access_to_payment(self):
        self._promo(self.tester)
        with patch("api.billing.create_checkout") as checkout:
            resp = self._website(self.tester, plan="enterprise", topics=[],
                                 schedule={"days": [0, 1, 2, 3], "hour": 9}, seats=60)
        self.assertEqual(resp.json()["status"], "activated", resp.content)
        checkout.assert_not_called()
        self.stripe.assert_not_called()
        self.org.refresh_from_db()
        self.assertEqual(self.org.seats_purchased, 60)
        self.assertFalse(any(self._plans(self.tester)["payment_ready"].values()))

    def test_checkout_takes_no_code(self):
        with patch("api.billing.create_checkout") as checkout:
            resp = self._website(self.tester, plan="enterprise", topics=[], promo_code=self.code,
                                 schedule={"days": [0, 1, 2, 3], "hour": 9})
        self.assertEqual(resp.status_code, 400)
        checkout.assert_not_called()
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")

    def test_ordinary_customers_still_go_to_payment(self):
        self.stripe.return_value.status_code = 200
        self.stripe.return_value.content = b"{}"
        self.stripe.return_value.json.return_value = {"url": "https://checkout.stripe.com/x"}
        resp = self._website(self.other, plan="basic", topics=["C10"])
        self.assertEqual(resp.json()["status"], "redirect")

    # ---- Django Admin: no code page, the organization switch stays
    def test_django_admin_has_no_promo_code_page_any_more(self):
        self.assertEqual(self._staff().get("/admin/api/promocode/").status_code, 404)

    def test_django_admin_switches_our_organization_between_trial_and_enterprise(self):
        from .plans import plan_key

        client = self._staff()
        listing = client.get("/admin/api/internaltestorganization/")
        self.assertContains(listing, self.WORKSPACE)
        self.assertNotContains(listing, "T0OTHER99")
        url = f"/admin/api/internaltestorganization/{self.org.pk}/change/"
        self.assertEqual(client.post(url, {"plan": "enterprise", "_save": "Save"}).status_code, 302)
        self.org.refresh_from_db()
        self.assertEqual(plan_key(self.org), "enterprise")
        last = json.loads(self.org.billing)["history"][-1]
        self.assertEqual((last["how"], last["promo"], last["from"]), ("promo", "django-admin:ops", "trial"))
        self.assertEqual(client.post(url, {"plan": "trial", "_save": "Save"}).status_code, 302)
        self.org.refresh_from_db()
        self.assertEqual(self.org.plan, "trial")
        self.stripe.assert_not_called()

    def test_django_admin_cannot_reach_other_organizations(self):
        client = self._staff()
        resp = client.post(f"/admin/api/internaltestorganization/{self.other_org.pk}/change/",
                           {"plan": "enterprise", "_save": "Save"})
        self.assertIn(resp.status_code, (302, 404))
        self.other_org.refresh_from_db()
        self.assertEqual(self.other_org.plan, "trial")


class AdminStaticFilesTests(TestCase):
    """The Django Admin's style files are served in production (DEBUG off): WhiteNoise."""

    def test_admin_styles_are_served(self):
        for path in ("/static/admin/css/base.css", "/static/admin/css/login.css", "/static/admin/js/theme.js"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertGreater(len(b"".join(resp.streaming_content) if resp.streaming else resp.content), 100, path)

    def test_the_login_page_points_at_files_that_exist(self):
        page = self.client.get("/admin/login/").content.decode()
        self.assertIn("/static/admin/css/base.css", page)
        self.assertEqual(self.client.get("/static/admin/css/nope.css").status_code, 404)


class BlockKitIdsTests(TestCase):
    """Slack refuses a view or message when two buttons in one block share an
    action_id."""

    def _check(self, blocks):
        for b in blocks:
            ids = [e.get("action_id") for e in b.get("elements") or [] if e.get("action_id")]
            self.assertEqual(len(ids), len(set(ids)), b)

    def test_approve_cards_popup_works_on_every_month(self):
        from . import card_approval
        from .card_review_slack import review_view

        org = make_org(plan="basic")
        for month in range(1, card_approval.months(org) + 1):
            self._check(review_view(org, month)["blocks"])

    def test_who_this_policy_covers_card_is_only_the_list(self):
        from .policy_awareness import by_id

        self.assertEqual(by_id("who-it-covers")["lines"], ["Permanent employees", "Contract and temporary staff",
                                                           "Interns and trainees",
                                                           "Consultants and vendors with system access"])

    def test_employee_cards_and_popups_have_unique_action_ids(self):
        from . import employee_flow

        org = make_org(plan="basic")
        member = make_user(org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-L-1-2",
                           avatar_data="x")
        self._check(employee_flow.licence(member, org)["attachments"][0]["blocks"])
        self._check(employee_flow.menu_view(member, "licence")["blocks"])
        self._check(employee_flow.share_view(member, org)["blocks"])


@override_settings(WAITLIST_NOTIFY_EMAIL="team@aidl.example",
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class WaitlistTests(TestCase):
    """Website "Not a company? Join the waitlist" box: POST /api/waitlist/."""

    def test_join_saves_once_and_emails_the_team(self):
        from django.core import mail

        from .models import WaitlistEntry

        for _ in range(2):
            resp = self.client.post("/api/waitlist/", {"email": " Sam@Example.com ", "source": "landing"},
                                    content_type="application/json")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"ok": True})
        self.assertEqual(list(WaitlistEntry.objects.values_list("email", "source")), [("sam@example.com", "landing")])
        self.assertEqual(len(mail.outbox), 1)                    # only the first time
        self.assertIn("sam@example.com", mail.outbox[0].subject)

    def test_bad_email_is_refused(self):
        resp = self.client.post("/api/waitlist/", {"email": "not-an-email"}, content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("email", resp.json())
        self.assertIn("detail", resp.json())                     # the website shows `detail`

    def test_export_csv(self):
        from io import StringIO

        from django.core.management import call_command

        self.client.post("/api/waitlist/", {"email": "a@example.com"}, content_type="application/json")
        out = StringIO()
        call_command("export_waitlist", stdout=out)
        self.assertIn("a@example.com", out.getvalue())


# ---------- uploaded AUP → 14 cards with the OpenAI model ----------

_POLICY = (
    "Acme Ltd Acceptable Use Policy.\n"
    "This policy applies to all employees, contractors and interns of Acme Ltd.\n"
    "Company systems may be monitored for security purposes.\n"
    "Employees must not use company systems for illegal activity or harassment.\n"
    "Passwords must never be shared with anyone, including IT staff.\n"
    "Customer personal data must not be entered into public AI tools.\n"
    "Only approved generative AI tools may be used for work.\n"
    "Security incidents must be reported to the IT team immediately.\n"
    "Breaches of this policy may lead to disciplinary action.\n"
)


def _model_cards(skip=(), uncovered=(), bad_quote=()):
    """What a well-behaved model answers: one card per point."""
    cards = []
    for n in range(1, 15):
        if n in skip:
            continue
        if n in uncovered:
            cards.append({"no": n, "covered": False})
            continue
        cards.append({"no": n, "covered": True, "headline": f"Point {n} in short",
                      "summary": "Only approved generative AI tools may be used for work.",
                      "do": ["Use the approved AI tools"], "dont": ["Paste customer personal data into public AI"],
                      "source_quote": "This sentence is not in the policy at all." if n in bad_quote
                      else "Only approved generative AI tools may be used for work."})
    return json.dumps({"cards": cards})


def _pdf(text: str) -> bytes:
    """A minimal one-page PDF with real (selectable) text."""
    stream = f"BT /F1 12 Tf 40 760 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def _docx(paragraphs: list[str]) -> bytes:
    import io
    import zipfile

    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


class _Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@override_settings(OPENAI_API_KEY="sk-SECRET-test-key", OPENAI_MODEL="test-model", OPENAI_TEMPERATURE=None)
class OpenAIClientTests(SimpleTestCase):
    """openai_ai.chat: the documented request, retries, errors."""

    def _ok(self, content="hello"):
        return _Resp(200, {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    def test_request_shape(self):
        from . import openai_ai

        with patch("api.openai_ai.requests.post", return_value=self._ok(" Answer ")) as post:
            self.assertEqual(openai_ai.chat([{"role": "user", "content": "hi"}], json_object=True), "Answer")
        url, kwargs = post.call_args[0][0], post.call_args[1]
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk-SECRET-test-key")
        self.assertEqual(kwargs["json"]["model"], "test-model")
        self.assertEqual(kwargs["json"]["response_format"], {"type": "json_object"})
        self.assertIn("max_completion_tokens", kwargs["json"])
        self.assertNotIn("temperature", kwargs["json"])  # unset: the model's default

    @override_settings(OPENAI_TEMPERATURE=0.2)
    def test_temperature_when_set(self):
        from . import openai_ai

        with patch("api.openai_ai.requests.post", return_value=self._ok()) as post:
            openai_ai.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(post.call_args[1]["json"]["temperature"], 0.2)
        self.assertNotIn("response_format", post.call_args[1]["json"])

    @override_settings(OPENAI_API_KEY="", OPENAI_MODEL="")
    def test_missing_credentials(self):
        from . import openai_ai

        with patch("api.openai_ai.requests.post") as post, self.assertRaises(openai_ai.AINotConfigured):
            openai_ai.chat([{"role": "user", "content": "hi"}])
        post.assert_not_called()

    def test_bad_key_is_reported_without_leaking_it(self):
        from . import openai_ai

        refused = _Resp(401, {"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}})
        with patch("api.openai_ai.requests.post", return_value=refused),                 self.assertLogs("api.openai_ai", level="WARNING") as logs,                 self.assertRaises(openai_ai.AIError) as err:
            openai_ai.chat([{"role": "user", "content": "hi"}])
        self.assertIn("API key was refused", err.exception.message)
        self.assertNotIn("SECRET", err.exception.message + " ".join(logs.output))

    def test_busy_then_ok_is_retried(self):
        from . import openai_ai

        answers = [_Resp(429, {"error": {"message": "Rate limit"}}, {"Retry-After": "1"}), self._ok("done")]
        with patch("api.openai_ai.requests.post", side_effect=answers), patch("api.openai_ai.time.sleep") as sleep:
            self.assertEqual(openai_ai.chat([{"role": "user", "content": "hi"}]), "done")
        sleep.assert_called_once_with(1.0)

    def test_server_errors_give_up_with_a_message(self):
        from . import openai_ai

        with patch("api.openai_ai.requests.post", return_value=_Resp(503, {"error": {"message": "down"}})),                 patch("api.openai_ai.time.sleep"), self.assertRaises(openai_ai.AIError) as err:
            openai_ai.chat([{"role": "user", "content": "hi"}])
        self.assertTrue(err.exception.retryable)
        self.assertIn("busy or unavailable", err.exception.message)

    def test_refusal_is_reported(self):
        from . import openai_ai

        refusal = _Resp(200, {"choices": [{"message": {"content": None, "refusal": "I can't help"},
                                           "finish_reason": "stop"}]})
        with patch("api.openai_ai.requests.post", return_value=refusal), self.assertRaises(openai_ai.AIError):
            openai_ai.chat([{"role": "user", "content": "hi"}])


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL="test-model",
                   AUP_UPLOAD_PLANS={"basic", "enterprise"}, SLACK_REPLY_SYNC=True, CARD_IMAGE_PREDRAW=False)
class AupUploadTests(TestCase):
    """Upload your own AUP (Advanced): read the file, the model writes 14
    checked cards, the admin reviews and publishes, approval gates delivery."""

    SECRET = "shh"
    _signed = SlackOnboardingTests._signed
    _fake = PlanLimitTests._fake

    def setUp(self):
        from .slack_client import encrypt_token

        self.org = make_org(name="Acme", slack_team_id="T9", slack_channel_id="C42", slack_bot_user_id="UBOT",
                            slack_bot_token=encrypt_token("xoxb-t"), plan="enterprise")
        self.owner = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.calls = []

    def _upload(self, answers, name="policy.txt", data=None):
        from . import aup_upload

        with patch("api.aup_upload.openai_ai.chat", side_effect=answers), \
                patch("api.slack_client.slack_api", side_effect=self._fake):
            return aup_upload.start(self.org, self.owner, name, data or _POLICY.encode())

    # reading files
    def test_reads_pdf_docx_and_text(self):
        from .aup_upload import extract_text

        long = "Acceptable Use Policy. Only approved generative AI tools may be used for work. " * 3
        self.assertIn("approved generative AI tools", extract_text("p.pdf", _pdf(long)))
        self.assertIn("Passwords must never be shared", extract_text("p.docx", _docx(_POLICY.splitlines())))
        self.assertIn("Acme Ltd", extract_text("p.txt", _POLICY.encode()))

    def test_bad_files_are_refused(self):
        import io

        from PIL import Image

        from .aup_upload import UploadError, extract_text

        scanned = io.BytesIO()
        Image.new("RGB", (200, 200), "white").save(scanned, "PDF")          # a picture, no text
        for name, data, msg in (("p.exe", b"x" * 500, "PDF, Word"), ("p.txt", b"", "empty"),
                                ("p.txt", b"too short", "almost no text"),
                                ("p.pdf", scanned.getvalue(), "scanned"), ("p.pdf", b"not a pdf" * 50, "couldn't read"),
                                ("p.docx", b"not a zip" * 50, "couldn't read")):
            with self.subTest(name=name, msg=msg), self.assertRaises(UploadError) as err:
                extract_text(name, data)
            self.assertIn(msg, err.exception.message)
        with self.settings(AUP_UPLOAD_MAX_BYTES=100), self.assertRaises(UploadError) as err:
            extract_text("p.txt", b"x" * 500)
        self.assertIn("too big", err.exception.message)

    def test_pdf_page_limit(self):
        import io

        from .aup_upload import UploadError, extract_text

        def _multi_page_pdf(n_pages):
            """A PDF with *n_pages* pages, each containing policy text."""
            from pypdf import PdfWriter
            writer = PdfWriter()
            for _ in range(n_pages):
                writer.add_blank_page(612, 792)
            buf = io.BytesIO()
            writer.write(buf)
            return buf.getvalue()

        with self.settings(AUP_UPLOAD_MAX_PAGES=10), self.assertRaises(UploadError) as err:
            extract_text("policy.pdf", _multi_page_pdf(11))
        self.assertIn("11 pages", err.exception.message)
        self.assertIn("limit is 10", err.exception.message)

    def test_non_policy_file_is_refused(self):
        from .aup_upload import UploadError, extract_text

        recipe = ("Grandma's Chocolate Cake Recipe\n"
                   "Ingredients: 2 cups flour, 1 cup sugar, 3 eggs, butter.\n"
                   "Preheat the oven to 350 degrees. Mix the dry ingredients.\n"
                   "Bake for 30 minutes until golden brown.\n") * 10
        with self.assertRaises(UploadError) as err:
            extract_text("recipe.txt", recipe.encode())
        self.assertIn("doesn't look like", err.exception.message)
        self.assertIn("Acceptable Use Policy", err.exception.message)

    def test_valid_policy_text_is_accepted(self):
        from .aup_upload import extract_text

        self.assertIn("Acceptable Use Policy", extract_text("p.txt", _POLICY.encode()))

    # who can upload
    def test_only_paid_plans_and_only_when_configured(self):
        from .aup_upload import UploadError, start

        self.org.plan = "trial"
        self.org.save()
        with self.assertRaises(UploadError) as err:
            start(self.org, self.owner, "p.txt", _POLICY.encode())
        self.assertIn("Basic and Advanced", err.exception.message)
        self.org.plan = "basic"
        self.org.save()
        with self.settings(OPENAI_API_KEY=""), self.assertRaises(UploadError) as err:
            start(self.org, self.owner, "p.txt", _POLICY.encode())
        self.assertIn("isn't set up", err.exception.message)

    # generation
    @override_settings(POLICY_QUESTION_SET="classic")  # classic wording
    def test_cards_are_checked_against_the_policy(self):
        from . import aup_upload
        from .models import AupUpload

        up = self._upload(["```json\n" + _model_cards(uncovered=(11,), bad_quote=(5,)) + "\n```"])
        up.refresh_from_db()
        self.assertEqual(up.status, AupUpload.Status.READY)
        cards = aup_upload.cards_of(up)
        self.assertEqual([c["no"] for c in cards], list(range(1, 15)))
        self.assertEqual(aup_upload.warnings(cards), {"not_covered": [11], "unverified": [5]})
        self.assertEqual(cards[0]["title"], aup_upload.point_titles()[0]["title"])   # AIDL's point titles
        dm = [b for m, b in self.calls if m == "chat.postMessage"]
        self.assertIn("aidl_aup_upload_review", json.dumps(dm))                       # the admin is told

    @override_settings(POLICY_QUESTION_SET="ai")
    def test_missing_points_are_asked_again(self):
        from . import aup_upload

        cards = json.loads(_model_cards())["cards"]
        first = json.dumps({"cards": cards[:10]})
        second = json.dumps({"cards": cards[10:]})
        up = self._upload([first, second])
        up.refresh_from_db()
        self.assertEqual(len(aup_upload.cards_of(up)), 14)

    def test_unreadable_answer_fails_with_a_message(self):
        from .models import AupUpload

        up = self._upload(["Sorry, I can't help with that.", "Still not JSON"])
        up.refresh_from_db()
        self.assertEqual(up.status, AupUpload.Status.FAILED)
        self.assertIn("expected format", up.error)
        self.assertIn("couldn't write cards", json.dumps([b for m, b in self.calls if m == "chat.postMessage"]))

    def test_model_error_fails_the_upload(self):
        from . import openai_ai
        from .models import AupUpload

        up = self._upload(openai_ai.AIError("The OpenAI API key was refused. Check OPENAI_API_KEY."))
        up.refresh_from_db()
        self.assertEqual((up.status, up.error), (AupUpload.Status.FAILED,
                                                 "The OpenAI API key was refused. Check OPENAI_API_KEY."))

    def test_stuck_upload_is_marked_failed(self):
        from datetime import timedelta

        from django.utils import timezone

        from . import aup_upload
        from .models import AupUpload

        up = AupUpload.objects.create(organization_id=str(self.org.pk), file_name="p.txt", file_type="txt")
        AupUpload.objects.filter(pk=up.pk).update(created_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(aup_upload.latest(self.org).status, AupUpload.Status.FAILED)
        self.assertFalse(aup_upload.busy(self.org))

    # publishing + approval
    @override_settings(POLICY_QUESTION_SET="ai")
    def test_use_these_cards_makes_the_14_policy_cards(self):
        from datetime import timedelta

        from django.utils import timezone

        from . import aup_store, aup_upload

        up = self._upload([_model_cards(uncovered=(11,))])
        up.refresh_from_db()
        day = (timezone.localdate() + timedelta(days=3)).isoformat()
        aup_upload.publish(self.org, up, self.owner, send_on=day)                 # "Use these cards", on a day
        self.org.refresh_from_db()
        cards = aup_store.cards(self.org)
        self.assertEqual(len(cards), 14)
        self.assertEqual(cards[11]["lines"], [aup_upload.NOT_COVERED])
        self.assertEqual({c["source"] for c in cards.values()}, {"upload"})
        self.assertEqual(aup_store.required_points(self.org), {})                 # not due before that day
        self.assertIn("0.1", aup_store.answers(self.org)["answers"])              # Add a policy card still works

    def test_point_cards_carry_the_logo_watermark(self):
        import io

        from PIL import Image

        from . import aup_upload, card_image
        from .licence_image import save_logo

        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "#336699").save(buf, "PNG")
        self.org.logo_data = save_logo(buf.getvalue())
        self.org.save()
        up = self._upload([_model_cards()])
        up.refresh_from_db()
        aup_upload.publish(self.org, up, self.owner)
        self.org.refresh_from_db()
        with patch("api.card_image.logo_watermark", wraps=card_image.logo_watermark) as wm:
            png = card_image.render("aup-1", self.org)
        self.assertEqual(png[1:4], b"PNG")
        wm.assert_called_once()

    def test_broken_logo_file_is_refused(self):
        from .licence_image import save_logo

        with self.assertRaises(Exception):
            save_logo(b"this is not an image")

    # Slack
    def _post(self, payload):
        from urllib.parse import urlencode

        payload = {"team": {"id": "T9"}, "user": {"id": "U1", "team_id": "T9"}, **payload}
        return self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")

    def test_slack_upload_review_and_use(self):
        from . import aup_upload_slack
        from .models import AupUpload

        view = {**aup_upload_slack.upload_view(self.org, {}), "id": "V1"}
        resp = self._post({"type": "view_submission", "view": {**view, "state": {"values": {}}}}).json()
        self.assertEqual(resp["response_action"], "errors")                 # no file chosen
        state = {"values": {"file": {"v": {"files": [{"id": "F1", "name": "policy.txt", "size": 400,
                                                       "url_private_download": "https://files.slack/x"}]}}}}
        download = _Resp(200)
        download.content, download.raise_for_status = _POLICY.encode(), lambda: None
        with patch("requests.get", return_value=download), \
                patch("api.aup_upload.openai_ai.chat", side_effect=[_model_cards()]):
            resp = self._post({"type": "view_submission", "view": {**view, "state": state}}).json()
        self.assertIn("writing your 13 cards", json.dumps(resp))
        up = AupUpload.objects.get(organization_id=str(self.org.pk))
        self.assertEqual(up.status, AupUpload.Status.READY)
        review = aup_upload_slack.review_view(self.org, up)
        self.assertEqual(review["submit"]["text"], "Use these cards")
        self.assertIn('"Send now"', json.dumps(review))
        self.assertNotIn("Today, now", json.dumps(review))
        resp = self._post({"type": "view_submission", "view": {**review, "state": {"values": {}}}}).json()
        self.assertEqual(resp["response_action"], "update")
        self.assertEqual(resp["view"]["callback_id"], "aidl_policy_sent")
        self.assertIn("All 13 policy cards from your file", json.dumps(resp["view"]))
        up.refresh_from_db()
        self.assertEqual(up.status, AupUpload.Status.PUBLISHED)

    def test_admin_center_offers_upload_on_basic_and_enterprise(self):
        from .slack_blocks import admin_card_blocks
        from .slack_cards import build_admin_cards_context

        home = json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"))
        self.assertIn("aidl_aup_upload_open", home)                     # Advanced
        self.org.plan = "basic"
        self.org.save()
        self.assertIn("aidl_aup_upload_open", json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home")))
        self.org.plan = "trial"
        self.org.save()
        home = json.dumps(admin_card_blocks(build_admin_cards_context(self.owner), "home"))
        self.assertNotIn("aidl_aup_upload_open", home)

    # API
    def test_api_upload_admin_only(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from .auth_jwt import create_access_token

        learner = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5")
        for user, code in ((learner, 403), (self.owner, 202)):
            token = create_access_token(user)
            with patch("api.aup_upload.openai_ai.chat", side_effect=[_model_cards()]), \
                    patch("api.slack_client.slack_api", side_effect=self._fake):
                resp = self.client.post("/api/aup/upload/", {"file": SimpleUploadedFile("p.txt", _POLICY.encode())},
                                        HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(resp.status_code, code)
        token = create_access_token(self.owner)
        got = self.client.get("/api/aup/upload/", HTTP_AUTHORIZATION=f"Bearer {token}").json()
        self.assertEqual(got["upload"]["status"], "ready")
        resp = self.client.post("/api/aup/upload/publish/", {"upload_id": got["upload"]["id"]},
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(resp.status_code, 200)


class CardDesignSystemTests(SimpleTestCase):
    """The whole card library in one design (card_image.py)."""

    def _org(self, plan="basic", name="Secureitlab", logo="", lines_for=None):
        from . import aup_builder, policy_cards as pc

        a = {"answers": {**aup_builder.recommended_answers(), "0.1": name, "0.2": name, "8.5": "the Communications team",
                         "5.4": "5.4.c"},
             "fills": {"6.2.b": "Microsoft OneDrive", "9.2.a": "security@secureitlab.org"},
             "tools": ["ChatGPT Enterprise", "Microsoft 365 Copilot"]}
        cards = {str(n): {"title": pc.SHORT[n], "lines": lines_for(n) if lines_for else pc.lines(n, a),
                          "version": f"P{n}-AAAAAA", "number": 1, "send_on": "", "sent_at": "", "source": "builder"}
                 for n in pc.TOPICS}
        return Organization(name=name, plan=plan, logo_data=logo, aup_data=json.dumps({**a, "cards": cards}))

    def _rules(self, org, n):
        from . import aup_store, policy_cards as pc

        return pc.card_rules(org, n, aup_store.card(org, n)["lines"])

    def _logo(self):
        import io

        from PIL import Image

        from .licence_image import save_logo

        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "#336699").save(buf, "PNG")
        return save_logo(buf.getvalue())

    def test_layout_follows_the_topic_and_the_content(self):
        from . import card_image as ci

        org = self._org()
        got = {n: ci._layout(n, self._rules(org, n)) for n in range(1, 15)}
        self.assertEqual(got, {1: "D", 2: "A", 3: "D", 4: "D", 5: "A", 6: "A", 7: "B", 8: "A", 9: "A", 10: "B", 11: "D",
                               12: "C", 13: "C", 14: "C"})
        self.assertEqual(ci._layout(7, [("text", "Follow the rules.")]), "A")    # no go + stop: numbered rules
        self.assertEqual(ci._layout(1, [("text", "One. Two. Three. Four. Five.")]), "A")  # too much for one big rule

    def test_lists_keep_the_approved_words(self):
        from . import aup_store

        org = self._org()
        for n in range(1, 15):
            approved = " ".join(aup_store.card(org, n)["lines"]).lower()
            for rule in self._rules(org, n):
                if rule[0] == "list":
                    self.assertIn(rule[3].lower(), approved, n)
                    for item in rule[2]:
                        self.assertIn(item.lower(), approved, n)

    def test_answers_edited_since_approval_show_the_approved_lines(self):
        from . import policy_cards as pc

        base = json.loads(self._org().aup_data)
        lines = pc.lines(5, base) + ["An extra approved line."]
        org = self._org(lines_for=lambda n: lines)
        self.assertEqual(self._rules(org, 5), [("text", line) for line in lines])

    def test_uploaded_cards_go_on_the_go_stop_layout(self):
        from . import aup_upload, card_image as ci

        points = {p["no"]: [c["text"] for c in p["clauses"]] for p in aup_upload.to_points(
            [{"no": n, "title": "T", "covered": True, "headline": "H", "summary": "In short.", "do": ["Check it"],
              "dont": ["Paste secrets"]} for n in range(1, 15)])}
        org = self._org(lines_for=lambda n: points[n])
        rules = self._rules(org, 5)
        self.assertEqual(ci._layout(5, rules), "B")
        self.assertEqual(ci._uploaded(rules), (["Check it"], ["Paste secrets"], ["In short."]))
        self.assertEqual(ci.render("aup-5", org)[1:4], b"PNG")

    def test_every_kind_of_card_draws_at_one_width(self):
        import io

        from PIL import Image

        from . import card_image as ci, policy_awareness
        from .plans import library

        org = self._org()
        by_type = {}
        for card in library():
            by_type.setdefault(card["type"], card["no"])
        self.assertEqual(set(by_type), set(ci.TYPE_MARK))                        # each type has its badge
        kinds = [f"aup-{n}" for n in range(1, 15)] + list(ci.KINDS) + [f"pkg-{no}" for no in by_type.values()] + \
            [f"paw-{c['id']}" for c in policy_awareness.cards()]
        for kind in kinds:
            self.assertEqual(Image.open(io.BytesIO(ci.render(kind, org))).width, (ci.W + ci.SHADOW + 2) * ci.S, kind)

    def test_very_long_card_is_not_cut_off(self):
        import io

        from PIL import Image

        from . import card_image as ci

        org = self._org(lines_for=lambda n: ["A long approved sentence about the rules of this policy. " * 6] * 40)
        self.assertGreater(Image.open(io.BytesIO(ci.render("aup-2", org))).height, 1400 * ci.S)

    def test_no_approved_card_yet(self):
        from . import card_image as ci

        self.assertEqual(ci.render("aup-1", Organization(name="Acme", plan="basic"))[1:4], b"PNG")

    def test_watermark_by_plan(self):
        from . import card_image as ci

        cases = ((self._org(plan="trial", logo=self._logo()), 0, 0), (self._org(plan="basic"), 1, 0),
                 (self._org(plan="enterprise", logo=self._logo()), 0, 1))
        for org, by_name, by_logo in cases:
            with patch("api.card_image.text_watermark") as name, patch("api.card_image.logo_watermark") as logo:
                ci.render("traffic_light", org)
            self.assertEqual((name.call_count, logo.call_count), (by_name, by_logo), org.plan)

    def test_image_link_changes_with_the_company_brand(self):
        from . import card_image as ci

        self.assertEqual(ci.logo_version(self._org(plan="trial", name="A")), "aidl")
        self.assertEqual(ci.logo_version(self._org(plan="trial", name="B")), "aidl")
        versions = {ci.logo_version(self._org(name="A")), ci.logo_version(self._org(name="B")),
                    ci.logo_version(self._org(name="A", logo=self._logo()))}
        self.assertEqual(len(versions), 3)

    def test_sentences_end_once(self):
        from . import card_image as ci

        self.assertEqual(ci._sentence("check it"), "Check it.")
        self.assertEqual(ci._sentence("Check it."), "Check it.")
        self.assertEqual(ci._sentence("Ready?"), "Ready?")
        self.assertEqual(ci._sentence('end with "ask me first."'), 'End with "ask me first."')

    def _all_kinds(self):
        from . import policy_awareness
        from .plans import library

        by_type = {}
        for card in library():
            by_type.setdefault(card["type"], card["no"])
        return [f"aup-{n}" for n in range(1, 15)] + ["traffic_light", "highway_code"] + \
            [f"pkg-{no}" for no in by_type.values()] + [f"paw-{c['id']}" for c in policy_awareness.cards()]

    def test_aidl_cards_carry_the_logo_at_the_bottom_and_policy_cards_keep_it_empty(self):
        import io

        from PIL import Image

        from . import card_image as ci

        def logo_yellow(img, box):
            return sum(1 for r, g, b, a in img.crop(box).get_flattened_data() if r > 240 and 200 < g < 235 and b < 110)

        s = ci.S
        for org in (self._org(plan="trial"), self._org(), self._org(plan="enterprise", logo=self._logo())):
            for kind in self._all_kinds():
                img = Image.open(io.BytesIO(ci.render(kind, org))).convert("RGBA")
                h = img.height - (ci.SHADOW + 2) * s
                found = logo_yellow(img, (ci.PAD * s, h - 44 * s, (ci.PAD + 36) * s, h - 4 * s))
                if kind.startswith("aup-"):
                    self.assertEqual(found, 0, kind)
                else:
                    self.assertGreater(found, 500, kind)
                x1 = (ci.W - ci.PAD) * s
                self.assertEqual(logo_yellow(img, (x1 - 66 * s, 30 * s, x1, 94 * s)), 0, kind)

    def test_footer_words_by_kind_of_card(self):
        from unittest.mock import MagicMock

        from . import card_image as ci

        real_footer = ci._footer

        def footer_words(kind):
            words = []

            def spy(d, y, press, **kw):
                fake = MagicMock()
                real_footer(fake, y, press, **kw)
                words.extend(c.args[1] for c in fake.text.call_args_list)
                return real_footer(d, y, press, **kw)

            with patch("api.card_image._footer", side_effect=spy):
                ci.render(kind, self._org(plan="trial"))
            return " ".join(words)

        for kind in self._all_kinds():
            words = footer_words(kind)
            self.assertNotIn("Driving", words, kind)
            self.assertNotIn("DRIVING", words, kind)
            if kind.startswith("aup-"):
                self.assertNotIn("aidrivinglicence.ai", words, kind)
                self.assertIn("I AGREE", words, kind)
            else:
                self.assertIn("aidrivinglicence.ai", words, kind)
                self.assertIn("GOT IT", words, kind)

    def test_trial_policy_cards_have_no_aidl_watermark(self):
        from . import card_image as ci

        with patch("api.card_image._aidl_watermark") as aidl:
            ci.render("aup-1", self._org(plan="trial"))
        aidl.assert_not_called()
        with patch("api.card_image._aidl_watermark") as aidl:
            ci.render("traffic_light", self._org(plan="trial"))
        aidl.assert_called_once()

    def test_branding_does_not_change_a_cards_size(self):
        from . import card_image as ci

        self.assertEqual(ci._measure(lambda d: ci._footer(d, 100, "GOT IT")),
                         ci._measure(lambda d: ci._footer(d, 100, "GOT IT", aidl_brand=False)))

    def test_every_kind_of_card_uses_its_own_companys_watermark(self):
        import io

        from PIL import Image

        from . import card_image as ci
        from .licence_image import save_logo

        def logo(colour):
            buf = io.BytesIO()
            Image.new("RGB", (200, 60), colour).save(buf, "PNG")
            return save_logo(buf.getvalue())

        one, two = self._org(logo=logo("#336699"), name="One"), self._org(logo=logo("#993333"), name="Two")
        one.pk, two.pk = "65f000000000000000000001", "65f000000000000000000002"
        for kind in ("aup-1", "traffic_light", "highway_code", "pkg-006", self._all_kinds()[-1]):
            self.assertNotEqual(ci.render(kind, one), ci.render(kind, two), kind)
            with patch("api.image_cache.png", side_effect=lambda key, fn: key):
                keys = {ci.png_for(kind, one), ci.png_for(kind, two)}
            self.assertEqual(len(keys), 2, kind)                                 # never another company's cached copy
            self.assertNotEqual(ci.image_url(kind, one), ci.image_url(kind, two))

    def test_every_card_has_the_company_logo_behind_everything(self):
        from . import card_image as ci

        org = self._org(plan="enterprise", logo=self._logo())
        real_draw, real_mark = ci._draw, ci.logo_watermark
        for kind in self._all_kinds():
            order = []
            with patch("api.card_image._draw", side_effect=lambda *a: (order.append("draw"), real_draw(*a))[1]), \
                    patch("api.card_image.logo_watermark",
                          side_effect=lambda *a, **k: (order.append("mark"), real_mark(*a, **k))[1]) as mark, \
                    patch("api.card_image.text_watermark") as name, patch("api.card_image._aidl_watermark") as aidl:
                ci.render(kind, org)
            self.assertEqual(order, ["draw", "mark", "draw"], kind)              # measured, marked, drawn on top
            self.assertEqual(mark.call_args.kwargs, ci.COMPANY_MARK)
            name.assert_not_called()
            aidl.assert_not_called()

    def test_watermark_is_each_companys_own(self):
        import base64
        import io

        from PIL import Image

        from . import card_image as ci
        from .licence_image import save_logo

        def logo(colour):
            buf = io.BytesIO()
            Image.new("RGB", (200, 60), colour).save(buf, "PNG")
            return save_logo(buf.getvalue())

        one, two = self._org(logo=logo("#336699"), name="One"), self._org(logo=logo("#993333"), name="Two")
        self.assertNotEqual(ci.render("pkg-006", one), ci.render("pkg-006", two))
        self.assertNotEqual(ci.logo_version(one), ci.logo_version(two))
        self.assertTrue(base64.b64decode(one.logo_data))

    def test_no_company_logo_falls_back(self):
        from . import card_image as ci

        for org, calls in ((self._org(plan="trial", logo=self._logo()), (0, 0, 1)), (self._org(), (0, 1, 0))):
            with patch("api.card_image.logo_watermark") as logo, patch("api.card_image.text_watermark") as name, \
                    patch("api.card_image._aidl_watermark") as aidl:
                ci.render("pkg-006", org)
            self.assertEqual((logo.call_count, name.call_count, aidl.call_count), calls, org.plan)

    def test_watermark_shows_through_pale_panels_only(self):
        import io

        from PIL import Image

        from . import card_image as ci

        org = self._org(plan="enterprise", logo=self._logo())
        marked = Image.open(io.BytesIO(ci.render("traffic_light", org))).convert("RGB")
        with patch("api.card_image.logo_watermark"):
            plain = Image.open(io.BytesIO(ci.render("traffic_light", org))).convert("RGB")
        s, rows = ci.S, (ci.PAD + 190, 330, ci.W - ci.PAD, 700)
        box = tuple(v * s for v in rows)
        self.assertNotEqual(marked.crop(box).tobytes(), plain.crop(box).tobytes())   # seen in the tinted rows
        lamp = tuple(v * s for v in (ci.PAD + 60, 200, ci.PAD + 100, 240))
        self.assertEqual(marked.crop(lamp).tobytes(), plain.crop(lamp).tobytes())    # not on the traffic light

    def test_large_logo_fits_short_and_square_cards(self):
        from PIL import Image

        from . import card_image as ci

        card = Image.new("RGBA", (1560, 700), "#FFFFFF")
        square = Image.new("RGBA", (512, 512), "#336699")
        ci.logo_watermark(card, square, **ci.COMPANY_MARK)
        # the mark's corners stay inside the card: all four edges are untouched in the corners
        self.assertEqual(card.getpixel((0, 0))[:3], (255, 255, 255))
        self.assertEqual(card.getpixel((1559, 699))[:3], (255, 255, 255))

    def test_logo_sizes_stay_the_same(self):
        from . import card_image as ci

        mark = ci._aidl_logo(ci.WATERMARK_LOGO, ci.WATERMARK_OPACITY)
        self.assertLessEqual(mark.getchannel("A").getextrema()[1], int(255 * 0.13))
        self.assertEqual(mark.width, ci.WATERMARK_LOGO * ci.S)
        self.assertEqual(mark.getpixel((0, 0))[3], 0)                            # no white square behind it
        self.assertEqual(ci._aidl_logo(ci.FOOTER_LOGO).width, ci.FOOTER_LOGO * ci.S)


class LicenceDesignTests(TestCase):
    """The licence design (licence_image.py) on every surface."""

    def setUp(self):
        self.org = Organization.objects.create(name="Secureitlab", plan="basic", slack_team_id="TLIC")
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER, licence_issued=True,
                                licence_number="AIDL-L-1234-5678", licence_issued_at=timezone.now(),
                                licence_expires_at=timezone.now() + timedelta(days=365))

    def _size(self, png):
        import io

        from PIL import Image

        return Image.open(io.BytesIO(png)).size

    def test_licence_has_no_status(self):
        from unittest.mock import patch as mock_patch

        from PIL import ImageDraw

        from . import licence_image as li

        drawn = []
        real = ImageDraw.ImageDraw.text
        now = timezone.now()
        with mock_patch.object(ImageDraw.ImageDraw, "text",
                               lambda d, xy, t, *a, **k: (drawn.append(t), real(d, xy, t, *a, **k))[1]):
            li.render(name="Your Name", org_name="Org", number="AIDL-L-1234-5678", issued=now,
                      expires=now + timedelta(days=365))
        text = "".join(drawn)                                                    # drawn letter by letter
        self.assertIn("4. LICENCE NO.", text)
        for word in ("STATUS", "ACTIVE", "EXPIRED", "SUSPENDED"):
            self.assertNotIn(word, text)

    def test_status_is_kept_on_the_account(self):
        from .licensing import licence_status
        from .serializers import AIDLUserSerializer
        from .teams_cards import _licence_facts

        self.assertEqual(licence_status(self.member), "ACTIVE")
        self.assertEqual(AIDLUserSerializer(self.member).data["licence_status"], "ACTIVE")
        self.member.licence_expires_at = timezone.now() - timedelta(days=1)
        self.assertEqual(licence_status(self.member), "EXPIRED")
        self.assertEqual(_licence_facts(full_name="", org_name="", user=self.member)["status"], "EXPIRED")
        self.member.slack_left_at = timezone.now()
        self.assertEqual(licence_status(self.member), "SUSPENDED")
        self.member.licence_issued = False
        self.assertEqual(licence_status(self.member), "NOT_ISSUED")

    def test_card_matches_the_design(self):
        import io

        from PIL import Image

        from . import licence_image as li

        now = timezone.now()
        png = li.render(name="Your Name", org_name="Org", number="AIDL-L-1234-5678", issued=now,
                        expires=now + timedelta(days=365))
        img = Image.open(io.BytesIO(png)).convert("RGB")
        self.assertEqual(img.size, (li.W * li.S, li.H * li.S))
        at = lambda x, y: img.getpixel((x * li.S, y * li.S))
        self.assertEqual(at(400, 60), (0x14, 0x14, 0x0F))                        # header
        self.assertEqual(at(780, 400), (0x16, 0x23, 0x3A))                       # navy panel
        self.assertEqual(at(400, 425), (0x14, 0x14, 0x0F))                       # road
        panel = img.crop((230 * li.S, 370 * li.S, 790 * li.S, 400 * li.S)).getcolors(100000)
        self.assertGreater(len(panel), 1)                                        # the faint texture is there

    def test_every_case_draws_at_one_size(self):
        from . import licence_image as li

        now = timezone.now()
        for kw in ({"name": "Your Name", "org_name": "Your Org Name"},
                   {"name": "Sam Rivera", "org_name": ""},
                   {"name": "A Very Long Name That Goes On And On And On Past The Edge Of The Card", "org_name": "O" * 80}):
            png = li.render(number="AIDL-L-1234-5678", issued=now, expires=now + timedelta(days=365), **kw)
            self.assertEqual(self._size(png), (li.W * li.S, li.H * li.S), kw)

    def test_long_name_shrinks_to_fit(self):
        from PIL import Image, ImageDraw

        from . import licence_image as li

        d = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
        name = "MAXIMILIANA FEATHERSTONEHAUGH-CHOLMONDELEY DE LA CRUZ"
        self.assertLessEqual(d.textlength(name, font=li._fitted(d, name, "heavy", 38, 556)), 556 * li.S)

    def test_download_link_returns_the_licence_png(self):
        resp = self.client.get(f"/api/licenses/{self.member.licence_number}.png"
                               f"?s={__import__('api.licence_image', fromlist=['x']).signature(self.member.licence_number)}&download=1")
        self.assertEqual((resp.status_code, resp.content[1:4]), (200, b"PNG"))
        self.assertIn("attachment", resp["Content-Disposition"])

    @override_settings(MS_TEAMS_LEGACY_ENABLED=True)
    def test_teams_download_is_the_same_design(self):
        from urllib.parse import quote

        from . import licence_image as li

        resp = self.client.get(f"/api/teams/cards/licence/download/?email={quote(self.member.email)}")
        self.assertEqual((resp.status_code, resp["Content-Type"]), (200, "image/png"))
        self.assertEqual(resp.content, li.png_for(self.member, self.org))
        self.assertIn(".png", resp["Content-Disposition"])
        preview = self.client.get("/api/teams/cards/licence/download/")  # no signed-in user
        self.assertEqual((preview.status_code, preview.content[1:4]), (200, b"PNG"))

    def test_user_page_and_teams_card_show_the_picture(self):
        from .teams_cards import _licence_card_visual

        page = self.client.get("/api/slack/cards/user/").content.decode()
        self.assertIn('src="/api/teams/cards/licence/download/"', page)
        self.assertNotIn("lc-strip", page)
        card = _licence_card_visual(full_name="", org_name="Secureitlab", user=self.member)
        self.assertEqual(card["type"], "Image")
        self.assertIn("/cards/licence/download/?email=", card["url"])


class ResetSlackProgressTests(TestCase):
    def setUp(self):
        from .models import Acknowledgement, CardApproval, RegisteredApp

        self.org = make_org(slack_team_id="T1", slack_bot_token="x", plan="enterprise", logo_data="LOGO",
                            billing='{"history": []}', setup_state='{"a": 1}', aup_data='{"cards": {}}', policy_answers="{}")
        self.admin = make_user(self.org, perm_billing=True, perm_manage_admins=True, licence_issued=True,
                               licence_number="AIDL-1", avatar_data="A")
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-2",
                                avatar_data="B", aup_signed=True)
        self.teams = make_org(ms_tenant_id="t", teams_team_id="team", setup_state='{"keep": 1}', aup_data="{}")
        self.teams_member = make_user(self.teams, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-3")
        for org, user in ((self.org, self.member), (self.teams, self.teams_member)):
            Acknowledgement.objects.create(organization_id=str(org.pk), user_id=str(user.pk), item="traffic_light")
            CardApproval.objects.create(organization_id=str(org.pk), card_key="traffic_light")
            RegisteredApp.objects.create(organization_id=str(org.pk), name="ChatGPT")

    def _run(self, *args, api=None):
        import io

        from django.core.management import call_command

        def default(method, token, **kw):
            if method == "chat.scheduledMessages.list":
                return {"ok": True, "scheduled_messages": [{"id": "Q1", "channel_id": "D1"}]}
            return {"ok": True}

        out = io.StringIO()
        with patch("api.management.commands.reset_slack_progress.slack_client.bot_token", return_value="tok"),                 patch("api.management.commands.reset_slack_progress.slack_client.slack_api",
                      side_effect=api or default) as slack,                 patch("api.slack_blocks.publish_admin_center"):
            call_command("reset_slack_progress", *args, stdout=out, stderr=out)
        return out.getvalue(), slack

    def _progress(self):
        from .models import Acknowledgement, CardApproval, RegisteredApp

        return [m.objects.filter(organization_id=str(self.org.pk)).count() for m in (Acknowledgement, CardApproval, RegisteredApp)]

    def test_preview_changes_nothing(self):
        out, slack = self._run()
        self.assertIn("Preview only", out)
        self.assertEqual(self._progress(), [1, 1, 1])
        self.assertTrue(AIDLUser.objects.get(pk=self.member.pk).licence_issued)
        self.assertFalse(any(c.args[0] == "chat.deleteScheduledMessage" for c in slack.call_args_list))

    def test_confirm_clears_progress_and_keeps_plan_logo_and_admins(self):
        out, slack = self._run("--confirm", "--all")
        self.assertEqual(self._progress(), [0, 0, 0])
        self.assertTrue(any(c.args[0] == "chat.deleteScheduledMessage" for c in slack.call_args_list))
        member = AIDLUser.objects.get(pk=self.member.pk)
        self.assertEqual((member.licence_issued, member.licence_number, member.avatar_data, member.aup_signed),
                         (False, "", "", False))
        admin = AIDLUser.objects.get(pk=self.admin.pk)
        self.assertEqual((admin.role, admin.perm_billing, admin.perm_manage_admins), (AIDLUser.Role.ADMIN, True, True))
        self.assertEqual((admin.licence_issued, admin.avatar_data), (False, ""))
        self.org.refresh_from_db()
        self.assertEqual((self.org.plan, self.org.logo_data, self.org.billing), ("enterprise", "LOGO", '{"history": []}'))
        self.assertEqual((self.org.setup_state, self.org.aup_data, self.org.policy_answers), ("", "", ""))

    def _second_workspace(self):
        other = make_org(name="Other Co", slack_team_id="T2", slack_bot_token="y")
        person = make_user(other, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-9", avatar_data="Z")
        from .models import Acknowledgement

        Acknowledgement.objects.create(organization_id=str(other.pk), user_id=str(person.pk), item="traffic_light")
        return other, person

    def test_one_workspace_by_team_id_leaves_every_other_organization_alone(self):
        other, person = self._second_workspace()
        out, _slack = self._run("--team", "T1", "--confirm")
        self.assertEqual(self._progress(), [0, 0, 0])
        self.assertNotIn("Other Co", out)
        self.assertTrue(AIDLUser.objects.get(pk=person.pk).licence_issued)
        from .models import Acknowledgement

        self.assertEqual(Acknowledgement.objects.filter(organization_id=str(other.pk)).count(), 1)

    def test_one_organization_by_name(self):
        other, person = self._second_workspace()
        self._run("--name", "other co", "--confirm")
        self.assertFalse(AIDLUser.objects.get(pk=person.pk).licence_issued)
        self.assertEqual(self._progress(), [1, 1, 1])  # the first workspace is untouched

    def test_confirming_without_saying_which_organization_is_refused(self):
        from django.core.management import CommandError

        with self.assertRaises(CommandError):
            self._run("--confirm")
        self.assertEqual(self._progress(), [1, 1, 1])

    def test_a_name_that_matches_nothing_changes_nothing(self):
        from django.core.management import CommandError

        with self.assertRaises(CommandError):
            self._run("--team", "T-NOPE", "--confirm")
        self.assertEqual(self._progress(), [1, 1, 1])

    def test_teams_organizations_are_not_touched(self):
        from .models import Acknowledgement, RegisteredApp

        self._run("--confirm", "--all")
        self.teams.refresh_from_db()
        self.assertEqual(self.teams.setup_state, '{"keep": 1}')
        self.assertTrue(AIDLUser.objects.get(pk=self.teams_member.pk).licence_issued)
        self.assertEqual(Acknowledgement.objects.filter(organization_id=str(self.teams.pk)).count(), 1)
        self.assertEqual(RegisteredApp.objects.filter(organization_id=str(self.teams.pk)).count(), 1)

    def test_nothing_is_deleted_if_slack_will_not_list_its_messages(self):
        out, _slack = self._run("--confirm", "--all", api=lambda method, token, **kw: {"ok": False, "error": "internal_error"})
        self.assertIn("SKIPPED", out)
        self.assertEqual(self._progress(), [1, 1, 1])

    def test_a_workspace_without_the_bot_is_still_reset(self):
        self._run("--confirm", "--all", api=lambda method, token, **kw: {"ok": False, "error": "account_inactive"})
        self.assertEqual(self._progress(), [0, 0, 0])


class TeamsHomeCardTests(TestCase):
    """The channel's only way into AIDL must not depend on one post at sign-in."""

    def setUp(self):
        self.org = Organization.objects.create(name="Acme", slug="acme-home", ms_tenant_id="t1", teams_team_id="T1",
                                                teams_welcome_channel_id="C1")

    def _reply(self, code, message_id="m1"):
        from unittest.mock import MagicMock

        resp = MagicMock(status_code=code, content=b"{}", text="", headers={})
        resp.json.return_value = {"id": message_id}
        return resp

    def test_new_team_not_ready_is_tried_again(self):
        from . import teams_channel

        with patch("api.teams_channel.requests.post", side_effect=[self._reply(404), self._reply(403), self._reply(201)]) as post, \
                patch("api.teams_channel.time.sleep") as sleep:
            result = teams_channel.publish_home(self.org, "tok", settle=True)
        self.assertTrue(result["ok"])
        self.assertEqual(post.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 5])
        self.assertEqual(Organization.objects.get(pk=self.org.pk).teams_welcome_message_id, "m1")

    def test_settling_gives_up(self):
        from . import teams_channel

        with patch("api.teams_channel.requests.post", return_value=self._reply(403)) as post, \
                patch("api.teams_channel.time.sleep"):
            result = teams_channel.publish_home(self.org, "tok", settle=True)
        self.assertEqual(result["error"], "graph_http_403")
        self.assertEqual(post.call_count, 3)

    def test_later_runs_post_only_a_missing_card(self):
        from . import teams_channel

        with patch("api.teams_channel.token_for", return_value="tok"), \
                patch("api.teams_channel.requests.post", return_value=self._reply(201)) as post:
            teams_channel.ensure_home(self.org)
            self.org.refresh_from_db()
            teams_channel.ensure_home(self.org)
        self.assertEqual(post.call_count, 1)

    def test_no_team_posts_nothing(self):
        from . import teams_channel

        self.org.teams_team_id = ""
        with patch("api.teams_channel.requests.post") as post:
            teams_channel.ensure_home(self.org)
        post.assert_not_called()


@override_settings(SLACK_REPLY_SYNC=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   TEAMS_CRON_SECRET="cron-secret", DEBUG=False)
class TeamsWithoutBotTests(TestCase):
    """The Slack programme in a Teams channel: posts through Graph, pages for the buttons."""

    TENANT = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        from django.core import mail

        self.org = make_org(name="Secureitlab", teams_team_id="team-1", ms_tenant_id=self.TENANT,
                            teams_welcome_channel_id="chan-1", plan="basic", seats_purchased=50)
        self.admin = make_user(self.org, full_name="Asha Admin", ms_refresh_token="x")
        self.org.owner_user_id = str(self.admin.pk)
        self.org.save(update_fields=["owner_user_id"])
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Ravi Member")
        self.posts = []
        mail.outbox = []
        self.mail = mail

        def fake_post(url, headers=None, json=None, timeout=None, **kw):
            self.posts.append(json)

            class R:
                status_code, content, headers = 201, b"{}", {}

                def json(self_inner):
                    return {"id": f"msg-{len(self.posts)}"}
            return R()

        for target, kwargs in (("api.teams_channel.token_for", {"return_value": "tok"}),
                               ("api.teams_channel.requests.post", {"side_effect": fake_post}),
                               ("api.teams_channel.dispatch_if_due", {}),
                               ("api.teams_messaging.delete_channel_message", {"return_value": True})):
            p = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)

    def _client(self, user=None) -> APIClient:
        from .teams_portal import COOKIE, _session_token

        client = APIClient()
        if user is not None:
            client.cookies[COOKIE] = _session_token(user)
        return client

    def _titles(self) -> list[str]:
        return [p["subject"] for p in self.posts]

    def _ready(self):
        """Policy approved, onboarding approved, every awareness card approved."""
        _answer_policy(self.org)
        _approve_all(self.org)
        self.org.refresh_from_db()

    # ---------- closed doors ----------

    def test_session_endpoint_no_longer_hands_out_admin_tokens(self):
        resp = APIClient().post("/api/teams/admin/session/", {"email": self.admin.email}, format="json")
        self.assertEqual(resp.status_code, 410)
        self.assertNotIn("access_token", resp.json())

    def test_old_endpoints_that_trust_an_email_are_off(self):
        for url in ("/api/teams/tabs/home/", f"/api/teams/admin/home/?email={self.admin.email}",
                    f"/api/teams/admin/export/?email={self.admin.email}",
                    f"/api/teams/cards/licence/download/?email={self.member.email}"):
            self.assertEqual(APIClient().get(url).status_code, 404, url)
        self.assertEqual(APIClient().post("/api/teams/bot/messages/", {"type": "message"}, format="json").status_code, 404)

    def test_scopes_leave_out_what_msal_refuses(self):
        import importlib
        import os

        from config import settings as cfg

        with patch.dict(os.environ, {"MS_SCOPES": "User.Read,offline_access,openid,profile,Mail.Send"}):
            self.assertEqual(importlib.reload(cfg).MS_SCOPES, ["User.Read", "Mail.Send"])
        importlib.reload(cfg)

    def test_pages_need_sign_in_and_sign_in_only_returns_to_our_pages(self):
        from .teams_portal import _safe_next

        resp = APIClient().get("/api/teams/app/admin/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/api/teams/app/login/", resp["Location"])
        for bad in ("https://evil.example/", "//evil.example/", "/api/teams/app//evil.example", "/api/auth/me/"):
            self.assertEqual(_safe_next(bad), "/api/teams/app/", bad)
        self.assertEqual(_safe_next("/api/teams/app/me/cards/001/"), "/api/teams/app/me/cards/001/")

    def test_admins_pressing_a_learner_button_are_told_it_is_for_the_team(self):
        from .admin_setup import update

        update(self.org, flow_started=timezone.now().isoformat())
        client = self._client(self.admin)
        for resp in (client.get("/api/teams/app/me/"), client.get("/api/teams/app/me/cards/001/"),
                     client.post("/api/teams/app/me/action/", {"action": "start"})):
            self.assertEqual(resp.status_code, 200)
            page = resp.content.decode()
            self.assertIn("This card is for your team members", page)
            self.assertIn("/api/teams/app/admin/", page)

    def test_learner_posts_say_who_they_are_for(self):
        from .teams_channel import LEARNER_NOTE, publish_home, welcome_one

        welcome_one(self.org, self.member)
        publish_home(self.org, "tok")
        welcome, home = (json.dumps(p["attachments"][0]["content"]) for p in self.posts[-2:])
        self.assertIn(LEARNER_NOTE, welcome)
        self.assertNotIn(LEARNER_NOTE, home)

    def test_employees_cannot_open_admin_pages(self):
        client = self._client(self.member)
        for path in ("admin/", "admin/policy/", "admin/admins/", "admin/team/", "admin/cards/", "admin/apps/",
                     "admin/coverage.csv", "admin/plans/"):
            self.assertEqual(client.get(f"/api/teams/app/{path}").status_code, 403, path)
        self.assertEqual(client.post("/api/teams/app/admin/action/", {"action": "start"}).status_code, 403)

    def test_admins_only_get_the_pages_their_permissions_allow(self):
        co = make_user(self.org, full_name="Co Admin", perm_approve_apps=False, perm_manage_admins=False,
                       perm_policy=False, perm_billing=False, perm_approve_cards=False)
        client = self._client(co)
        self.assertEqual(client.get("/api/teams/app/admin/").status_code, 200)
        for path in ("admin/policy/", "admin/admins/", "admin/apps/", "admin/plans/"):
            self.assertEqual(client.get(f"/api/teams/app/{path}").status_code, 403, path)
        self.assertNotEqual(client.get("/api/teams/app/admin/cards/").status_code, 500)
        resp = client.post("/api/teams/app/admin/cards/action/", {"action": "approve_all"})
        self.assertEqual(resp.status_code, 403)

    def test_approve_all_cards_works_inside_teams(self):
        """The Teams app doesn't support browser pop-ups: a confirm() there stops the form without a word."""
        client = self._client(self.admin)
        self.assertContains(client.get("/api/teams/app/admin/cards/"), "Approve all waiting cards")
        client.post("/api/teams/app/admin/cards/action/", {"action": "approve_all"})
        page = client.get("/api/teams/app/admin/cards/")
        self.assertContains(page, "All approved")
        self.assertNotContains(page, "Approve all waiting cards")
        self.assertNotContains(page, " waiting</span>")
        folder = settings.BASE_DIR / "api" / "templates" / "teams_app"
        for template in folder.glob("*.html"):
            self.assertNotRegex(template.read_text(encoding="utf-8"), r"\b(confirm|alert|prompt)\(", template.name)

    def test_one_companys_data_stays_out_of_anothers(self):
        other = make_org(name="Other Co", teams_team_id="team-2", ms_tenant_id="tenant-2")
        stranger = make_user(other, role=AIDLUser.Role.LEARNER)
        client = self._client(self.admin)
        client.post("/api/teams/app/admin/team/", {"action": "remove", "user_id": str(stranger.pk)})
        stranger.refresh_from_db()
        self.assertIsNone(stranger.slack_left_at)
        self.assertEqual(client.post("/api/teams/app/admin/action/", {"action": "remind_person",
                                                                      "user_id": str(stranger.pk)}).status_code, 302)
        self.assertEqual(self.posts, [])

    def test_slack_organizations_are_not_treated_as_teams(self):
        from .teams_channel import is_teams

        self.assertTrue(is_teams(self.org))
        self.assertFalse(is_teams(make_org(slack_team_id="T1", slack_bot_token="x")))
        self.assertFalse(is_teams(make_org()))
        slack_user = make_user(make_org(slack_team_id="T1x"))
        self.assertEqual(self._client(slack_user).get("/api/teams/app/admin/").status_code, 403)

    # ---------- which organization ----------

    def test_two_tenants_never_share_an_organization(self):
        from .org_service import ensure_organization_for_login

        a = make_user(self.org, organization_id="", enroll_as="organization", role=AIDLUser.Role.LEARNER)
        b = make_user(self.org, organization_id="", enroll_as="organization", role=AIDLUser.Role.LEARNER)
        org_a = ensure_organization_for_login(a, org_name="Same Name", tenant_id="tenant-a")
        org_b = ensure_organization_for_login(b, org_name="Same Name", tenant_id="tenant-b")
        self.assertNotEqual(org_a.pk, org_b.pk)
        a.refresh_from_db()
        self.assertEqual(a.role, AIDLUser.Role.ADMIN)
        org_a.refresh_from_db()
        self.assertEqual(org_a.owner_user_id, str(a.pk))

    def test_choosing_organization_does_not_make_a_colleague_admin(self):
        from .org_service import ensure_organization_for_login

        colleague = make_user(self.org, organization_id="", enroll_as="organization", role=AIDLUser.Role.LEARNER)
        org = ensure_organization_for_login(colleague, tenant_id=self.TENANT)
        self.assertEqual(org.pk, self.org.pk)
        colleague.refresh_from_db()
        self.assertEqual(colleague.role, AIDLUser.Role.LEARNER)

    def _callback(self, profile, tid, payload="", enroll="organization", refresh="rt", access="ms"):
        from .microsoft_auth import create_oauth_state

        state = create_oauth_state(enroll, payload)
        token = {"access_token": access, "refresh_token": refresh, "id_token_claims": {"tid": tid}}
        with patch("api.auth_views.microsoft_configured", return_value=True), \
                patch("api.auth_views.exchange_code_for_token", return_value=token), \
                patch("api.auth_views.fetch_microsoft_profile", return_value=profile):
            return APIClient().get(f"/api/auth/teams/callback/?code=c&state={state}")

    def test_personal_microsoft_accounts_are_turned_away(self):
        from .teams_channel import PERSONAL_TENANT

        resp = self._callback({"microsoft_id": "p1", "email": "me@outlook.com", "full_name": "Me"}, PERSONAL_TENANT)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("error=work_account_required", resp["Location"])
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="p1").exists())

    def test_a_colleague_joins_and_does_not_create_a_second_team(self):
        with patch("api.auth_views.ensure_aidl_channel") as ensure, patch("api.microsoft_auth.in_team", return_value=True):
            resp = self._callback({"microsoft_id": "aad-new", "email": "new@x.example", "full_name": "New Person"}, self.TENANT)
        ensure.assert_not_called()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/api/teams/app/")
        user = AIDLUser.objects.get(microsoft_id="aad-new")
        self.assertEqual((user.role, user.organization_id), (AIDLUser.Role.LEARNER, str(self.org.pk)))
        self.assertEqual(user.ms_refresh_token, "")  # only admins' logins are kept
        self.assertTrue(resp.cookies["aidl_teams"]["httponly"])

    def test_after_a_reset_the_next_person_starts_the_company_again(self):
        """The organization record is kept with nobody in it, and its old Team may be gone."""
        AIDLUser.objects.filter(organization_id=str(self.org.pk)).delete()
        self.org.owner_user_id = ""
        self.org.save(update_fields=["owner_user_id"])
        info = {"team_id": "team-new", "channel_id": "chan-new", "channel_name": "aidl dashboard", "teams_url": "https://t"}
        with patch("api.auth_views.ensure_aidl_channel", return_value=info) as ensure, \
                patch("api.microsoft_auth.in_team", return_value=False), \
                patch("api.auth_views.tenant_display_name", return_value="Co"):
            resp = self._callback({"microsoft_id": "aad-first", "email": "first@x.example", "full_name": "First"}, self.TENANT)
            ensure.assert_called_once()
            self.assertEqual(resp.status_code, 302)
            self.assertIn("access_token=", resp["Location"])
            first = AIDLUser.objects.get(microsoft_id="aad-first")
            self.assertEqual((first.role, first.organization_id), (AIDLUser.Role.ADMIN, str(self.org.pk)))
            self.org.refresh_from_db()
            self.assertEqual((self.org.owner_user_id, self.org.teams_team_id), (str(first.pk), "team-new"))
            # and only the first: the next one from the same company is a colleague again
            second = self._callback({"microsoft_id": "aad-second", "email": "s@x.example", "full_name": "S"}, self.TENANT)
        self.assertEqual(second.status_code, 403)
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="aad-second").exists())

    def test_someone_outside_the_team_is_refused(self):
        with patch("api.microsoft_auth.in_team", return_value=False):
            resp = self._callback({"microsoft_id": "aad-x", "email": "x@x.example", "full_name": "X"}, self.TENANT,
                                  payload="app:/api/teams/app/")
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="aad-x").exists())

    def test_sign_in_link_stays_short_however_long_microsofts_token_is(self):
        """A company's Microsoft token can be thousands of characters; the web server drops links over about 6,000."""
        entity = "https://teams.microsoft.com/l/entity/" + "a" * 36 + "/aidl_tab?webUrl=" + "w" * 200 + "&context=" + "c" * 200 + "&tenantId=" + "t" * 36
        info = {"team_id": "team-8", "channel_id": "chan-8", "channel_name": "aidl dashboard", "teams_url": entity}
        with patch("api.auth_views.ensure_aidl_channel", return_value=info), \
                patch("api.auth_views.tenant_display_name", return_value="Big Co"):
            resp = self._callback({"microsoft_id": "aad-big", "email": "someone.with.a.long.name@company.example",
                                   "full_name": "عبد الرحمن " * 6}, "tenant-8", access="SECRET" * 1000)
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("SECRET", resp["Location"])
        self.assertIn("access_token=", resp["Location"])
        self.assertLess(len(resp["Location"]), 4500)

    def test_first_admin_login_sets_up_the_org_and_channel_and_seals_the_token(self):
        from .microsoft_auth import open_refresh_token

        info = {"team_id": "team-9", "channel_id": "chan-9", "channel_name": "aidl dashboard", "teams_url": "https://teams/l/channel/x"}
        with patch("api.auth_views.ensure_aidl_channel", return_value=info), \
                patch("api.auth_views.tenant_display_name", return_value="Fresh Co"):
            resp = self._callback({"microsoft_id": "aad-owner", "email": "o@fresh.example", "full_name": "Owner"}, "tenant-9")
        self.assertEqual(resp.status_code, 302)
        org = Organization.objects.get(ms_tenant_id="tenant-9")
        self.assertEqual((org.name, org.teams_team_id, org.teams_welcome_channel_id), ("Fresh Co", "team-9", "chan-9"))
        owner = AIDLUser.objects.get(microsoft_id="aad-owner")
        self.assertEqual(owner.role, AIDLUser.Role.ADMIN)
        self.assertNotEqual(owner.ms_refresh_token, "rt")
        self.assertEqual(open_refresh_token(owner.ms_refresh_token), "rt")
        self.assertIn("AI Driving Licence", self._titles())
        self.assertIn("aidl_teams", resp.cookies)

    def test_a_failed_home_card_lands_on_the_admin_center_not_an_empty_channel(self):
        info = {"team_id": "team-8", "channel_id": "chan-8", "channel_name": "aidl dashboard", "teams_url": "https://teams/l/channel/x"}
        with patch("api.auth_views.ensure_aidl_channel", return_value=info),                 patch("api.auth_views.tenant_display_name", return_value="Fresh Co"),                 patch("api.teams_channel.publish_home", return_value={"ok": False, "error": "graph_http_403"}):
            resp = self._callback({"microsoft_id": "aad-8", "email": "o@eight.example", "full_name": "Owner"}, "tenant-8")
        self.assertIn("api%2Fteams%2Fapp%2Fadmin", resp["Location"])
        self.assertIn("welcome_card_error=graph_http_403", resp["Location"])
        self.assertNotIn("l%2Fchannel", resp["Location"].split("teams_platform_url")[0])

    def test_tokens_saved_before_encryption_still_work(self):
        from .microsoft_auth import open_refresh_token, seal_refresh_token

        self.assertEqual(open_refresh_token("old-plain-token"), "old-plain-token")
        self.assertEqual(open_refresh_token(seal_refresh_token("new")), "new")

    # ---------- every page draws ----------

    def test_every_admin_page_draws(self):
        self._ready()
        client = self._client(self.admin)
        directory = [{"user_id": "aad-z", "email": "z@x.example", "full_name": "Zed"}]
        with patch("api.microsoft_auth.directory_users", return_value=directory), self.settings(REGULATORS_PREVIEW=True):
            aup_store_company = client.post("/api/teams/app/admin/policy/", {"countries": ["India"], "industry": "Other"})
            self.assertEqual(aup_store_company.status_code, 302)
            for path in ("admin/", "admin/policy/", "admin/policy/?company=1", "admin/policy/upload/?new=1", "admin/regulators/",
                         "admin/logo/", "admin/admins/", "admin/team/", "admin/cards/", "admin/cards/?month=2", "admin/apps/",
                         "admin/apps/?kind=it", "admin/alerts/", *[f"admin/policy/{n}/" for n in range(1, 15)]):
                resp = client.get(f"/api/teams/app/{path}")
                self.assertEqual(resp.status_code, 200, path)
                self.assertNotIn("in Slack", resp.content.decode(), path)
        self.assertEqual(client.get("/api/teams/app/").status_code, 302)
        self.assertIn("aidl-coverage.csv", client.get("/api/teams/app/admin/coverage.csv")["Content-Disposition"])
        plans = client.get("/api/teams/app/admin/plans/")["Location"]
        self.assertIn("/plans?token=", plans)
        self.assertIn("&back=" + quote(f"{settings.BACKEND_URL}/api/teams/app/admin/", safe=""), plans)

    def test_forms_work_with_csrf_on_and_fail_without_it(self):
        from .teams_portal import COOKIE, _session_token

        client = APIClient(enforce_csrf_checks=True)
        client.cookies[COOKIE] = _session_token(self.member)
        url = "/api/teams/app/me/action/"
        self.assertEqual(client.post(url, {"action": "start"}).status_code, 403)
        client.get("/api/teams/app/me/request-app/")
        token = client.cookies["csrftoken"].value
        self.assertEqual(client.post(url, {"action": "start", "csrfmiddlewaretoken": token}).status_code, 302)

    def test_timezone_from_the_admins_browser(self):
        from .admin_setup import state
        from .teams_channel import _tz_offset

        client = self._client(self.admin)
        self.assertEqual(client.post("/api/teams/app/admin/timezone/", {"offset": "330"}).status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(state(self.org)["tz_offset_min"], 330)
        self.assertEqual(_tz_offset(self.org), 19800)
        self.assertEqual(client.post("/api/teams/app/admin/timezone/", {"offset": "x"}).status_code, 400)

    # ---------- step 1: a policy card ----------

    @override_settings(POLICY_QUESTION_SET="classic")  # classic wording
    def test_policy_card_saves_redraws_and_approves(self):
        from . import aup_store

        client = self._client(self.admin)
        client.post("/api/teams/app/admin/policy/", {"countries": ["India"], "industry": "Other"})
        page = client.get("/api/teams/app/admin/policy/2/").content.decode()
        self.assertIn("Send now", page)
        self.assertNotIn("Today, now", page)
        self.assertNotIn("legal", page.lower())
        self.assertNotIn("AIDL writes the card", page)
        self.org.refresh_from_db()
        a = aup_store.answers(self.org)["answers"]
        from .policy_cards import questions

        data = {}
        for q in questions(2, a):
            data[f"q|{q['id']}"] = a.get(q["id"], "")
        self.assertEqual(client.post("/api/teams/app/admin/policy/2/", data).status_code, 200)  # redraw
        self.org.refresh_from_db()
        self.assertIsNone(aup_store.card(self.org, 2))                                          # nothing approved yet
        resp = client.post("/api/teams/app/admin/policy/2/", {**data, "action": "approve", "when": "today"})
        self.assertEqual(resp.status_code, 302)
        self.org.refresh_from_db()
        self.assertIsNotNone(aup_store.card(self.org, 2))
        self.assertEqual(self.posts, [])                                                        # not started yet

    @override_settings(POLICY_QUESTION_SET="classic")
    def test_approving_with_a_missing_answer_shows_it_and_saves_nothing(self):
        from . import aup_store

        client = self._client(self.admin)
        resp = client.post("/api/teams/app/admin/policy/7/", {"q|7.1": "", "action": "approve", "when": "today"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Please check", resp.content.decode())
        self.org.refresh_from_db()
        self.assertIsNone(aup_store.card(self.org, 7))

    def test_a_card_for_a_past_day_is_refused(self):
        client = self._client(self.admin)
        resp = client.post("/api/teams/app/admin/policy/2/", {"action": "approve", "when": "day", "day": "2020-01-01"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Pick today or a later day.", resp.content.decode())

    # ---------- step 3 ----------

    def test_add_people_respects_the_plan(self):
        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        people = [{"user_id": f"aad-{i}", "email": f"p{i}@x.example", "full_name": f"P{i}"} for i in range(9)]
        client = self._client(self.admin)
        with patch("api.microsoft_auth.directory_users", return_value=people), \
                patch("api.microsoft_auth.add_team_member", return_value={"ok": True}) as add:
            resp = client.post("/api/teams/app/admin/team/", {"everyone": "1"})
            self.assertIn("seats", resp["Location"])
            add.assert_not_called()
            resp = client.post("/api/teams/app/admin/team/", {"people": ["aad-1", "aad-2"]})
            self.assertEqual(add.call_count, 2)
        self.assertEqual(AIDLUser.objects.filter(microsoft_id__in=["aad-1", "aad-2"], role="learner").count(), 2)

    def test_directory_failure_is_not_shown_as_an_empty_company(self):
        with patch("api.microsoft_auth.directory_users", return_value=None):
            page = self._client(self.admin).get("/api/teams/app/admin/team/").content.decode()
        self.assertIn("couldn't load", page)
        self.assertNotIn("Everyone in your company", page)

    # ---------- the programme, start to finish ----------

    def _pass_quick_checks(self):
        from . import aup_store, quick_checks

        for item in ("traffic_light", *(aup_store.point_item(n) for n in aup_store.required_points(self.org))):
            q = quick_checks._find(self.member, self.org, item)
            if q is not None:
                quick_checks.answer(self.member, self.org, item, q["ok"])

    def test_full_journey_from_start_to_licence_to_got_it(self):
        from . import aup_store
        from .models import PackageDelivery

        self._ready()
        admin, me = self._client(self.admin), self._client(self.member)
        self.assertIn("Nothing to do yet", me.get("/api/teams/app/me/").content.decode())

        resp = admin.post("/api/teams/app/admin/action/", {"action": "start"})
        self.assertEqual(resp.status_code, 302)
        self.org.refresh_from_db()
        self.assertTrue(any(t.startswith("Welcome") for t in self._titles()))
        welcome = next(p for p in self.posts if p["subject"].startswith("Welcome"))
        self.assertEqual(welcome["mentions"][0]["mentioned"]["user"]["id"], self.member.microsoft_id)
        self.assertFalse(any(t.startswith("Policy card") for t in self._titles()))  # they follow on each person's page
        self.assertTrue(any(self.member.email in m.to for m in self.mail.outbox))

        page = me.get("/api/teams/app/me/").content.decode()
        self.assertIn("Create my licence", page)
        me.post("/api/teams/app/me/action/", {"action": "later"})  # the rules first, the avatar at the end
        page = me.get("/api/teams/app/me/").content.decode()
        self.assertIn("Traffic Light Check", page)
        self.assertNotIn("I agree", page)  # one card at a time

        # an out-of-date card is refused, then the current one counts
        resp = me.post("/api/teams/app/me/action/", {"action": "agree", "n": "1", "version": "P1-OLD"})
        self.assertIn("updated", resp["Location"])
        self.org.refresh_from_db()
        self._pass_quick_checks()
        for n, ver in aup_store.required_points(self.org).items():
            me.post("/api/teams/app/me/action/", {"action": "agree", "n": str(n), "version": ver})
        self.member.refresh_from_db()
        self.assertFalse(self.member.licence_issued)

        me.post("/api/teams/app/me/action/", {"action": "traffic_light"})
        self.assertIn("Highway Code", me.get("/api/teams/app/me/").content.decode())
        me.post("/api/teams/app/me/action/", {"action": "highway_code"})
        self.member.refresh_from_db()
        self.assertTrue(self.member.licence_issued)

        self.assertIn("Create my avatar", me.get("/api/teams/app/me/").content.decode())
        self.member.avatar_data = "x"
        self.member.save(update_fields=["avatar_data"])
        page = me.get("/api/teams/app/me/").content.decode()
        self.assertIn("road-ready", page)
        self.assertIn(self.member.licence_number, page)

        # the first awareness card came with the licence; the rest are saved for later
        rows = PackageDelivery.objects.filter(user_id=str(self.member.pk))
        self.assertEqual(rows.filter(status="sent").count(), 1)
        self.assertGreater(rows.filter(status="scheduled").count(), 50)
        first = rows.get(status="sent")
        self.assertRedirects(me.get("/api/teams/app/me/cards/"), "/api/teams/app/me/")  # My cards is gone
        page = me.get("/api/teams/app/me/").content.decode()
        self.assertNotIn("My cards", page)
        self.assertIn("☰ Menu", page)
        for part in ("Download licence", "Share on LinkedIn", "📤 Share", "wa.me", "Change avatar"):
            self.assertIn(part, page)
        self.member.avatar_changed_at = timezone.now()
        self.member.save(update_fields=["avatar_changed_at"])
        self.assertNotIn("Change avatar", me.get("/api/teams/app/me/").content.decode())  # the one change is used
        card_page = me.get(f"/api/teams/app/me/cards/{first.card_no}/").content.decode()
        self.assertIn("☰ Menu", card_page)
        self.assertIn(f"?from={first.card_no}", card_page)
        self.assertNotIn("My cards", card_page)
        me.post(f"/api/teams/app/me/cards/{first.card_no}/")
        first.refresh_from_db()
        self.assertIsNotNone(first.acked_at)
        self.assertIn("Acknowledged", me.get(f"/api/teams/app/me/cards/{first.card_no}/").content.decode())

        # someone else's card, or one not sent yet, doesn't open
        later = rows.filter(status="scheduled").first()
        self.assertIn("isn&#x27;t for you yet", me.get(f"/api/teams/app/me/cards/{later.card_no}/").content.decode())

    def test_start_is_refused_until_onboarding_cards_are_approved(self):
        _answer_policy(self.org)
        resp = self._client(self.admin).post("/api/teams/app/admin/action/", {"action": "start"})
        self.assertIn("Approve", resp["Location"])
        self.assertEqual(self.posts, [])

    def test_an_unapproved_card_waits_and_cannot_be_acknowledged(self):
        from .admin_setup import update
        from .licensing import acknowledged_items

        update(self.org, flow_started="now")
        self.member.slack_onboarded_at = timezone.now()
        self.member.save(update_fields=["slack_onboarded_at"])
        me = self._client(self.member)
        self.assertIn("on its way", me.get("/api/teams/app/me/").content.decode())
        me.post("/api/teams/app/me/action/", {"action": "traffic_light"})
        self.assertNotIn("traffic_light", acknowledged_items(self.member))

    def test_licence_waits_for_a_seat_and_the_owner_is_told(self):
        from .admin_setup import update
        from .licensing import acknowledge

        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        for i in range(5):
            make_user(self.org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number=f"AIDL-L-{i}")
        _approve_all(self.org)
        update(self.org, flow_started="now")
        acknowledge(self.member, "traffic_light")
        self.member.slack_onboarded_at = timezone.now()
        self.member.save(update_fields=["slack_onboarded_at"])
        self._client(self.member).post("/api/teams/app/me/action/", {"action": "highway_code"})
        self.member.refresh_from_db()
        self.assertFalse(self.member.licence_issued)
        self.assertTrue(any("no free licence seats" in m.subject for m in self.mail.outbox))

    # ---------- the hourly job ----------

    def test_due_cards_go_out_once_for_everyone(self):
        from .models import PackageDelivery, TeamsPost
        from .plans import library
        from .teams_channel import deliver_due

        self._ready()
        other = make_user(self.org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-L-2")
        self.member.licence_issued = True
        self.member.save(update_fields=["licence_issued"])
        no = library()[0]["no"]
        past = timezone.now() - timedelta(minutes=5)
        for person in (self.member, other):
            PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(person.pk), package="basic",
                                           card_no=no, post_order=2, post_at=past)
        self.assertEqual(deliver_due(self.org), 2)
        self.assertEqual(deliver_due(self.org), 0)
        self.assertEqual(TeamsPost.objects.filter(organization_id=str(self.org.pk), key=f"pkg:{no}").count(), 1)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(PackageDelivery.objects.filter(card_no=no, status="sent").count(), 2)

    def test_a_post_that_failed_is_tried_again(self):
        from .models import TeamsPost
        from .teams_channel import post_once

        with patch("api.teams_channel.post", return_value={"ok": False, "error": "graph_http_403"}):
            self.assertFalse(post_once(self.org, "k1", "Title"))
        self.assertFalse(TeamsPost.objects.filter(key="k1").exists())
        self.assertTrue(post_once(self.org, "k1", "Title"))
        self.assertFalse(post_once(self.org, "k1", "Title"))

    def test_microsofts_rate_limit_is_waited_out(self):
        from .teams_channel import post

        answers = [(429, {"Retry-After": "0"}), (201, {})]

        def fake(url, headers=None, json=None, timeout=None):
            code, hdrs = answers.pop(0)

            class R:
                status_code, headers, content, text = code, hdrs, b"{}", ""

                def json(self_inner):
                    return {"id": "m"}
            return R()

        with patch("api.teams_channel.requests.post", side_effect=fake), patch("api.teams_channel.time.sleep"):
            self.assertTrue(post(self.org, "T")["ok"])

    def test_dated_policy_card_waits_until_ten_on_its_day(self):
        from . import aup_store
        from .admin_setup import update
        from .teams_channel import _due_policy

        update(self.org, flow_started="now", tz_offset_min=0)
        today = timezone.now().date().isoformat()
        aup_store.save_card(self.org, 2, "Monitoring", ["A rule."], send_on=today)
        with patch("api.teams_channel.timezone.now", return_value=timezone.now().replace(hour=9, minute=0)):
            self.assertNotIn(2, _due_policy(self.org))
        with patch("api.teams_channel.timezone.now", return_value=timezone.now().replace(hour=10, minute=0)):
            self.assertIn(2, _due_policy(self.org))

    def test_someone_who_joined_the_team_gets_welcomed_and_a_leaver_is_suspended(self):
        from .admin_setup import update
        from .teams_channel import sync_team

        update(self.org, flow_started="now")
        self.member.licence_issued, self.member.licence_number = True, "AIDL-L-1"
        self.member.save(update_fields=["licence_issued", "licence_number"])
        roster = [{"user_id": self.admin.microsoft_id, "email": self.admin.email, "full_name": "A", "roles": ["owner"]},
                  {"user_id": "aad-joiner", "email": "j@x.example", "full_name": "Jo Joiner", "roles": []},
                  {"user_id": "aad-guest", "email": "g@x.example", "full_name": "Guest", "roles": ["guest"]}]
        with patch("api.microsoft_auth.team_roster", return_value=roster):
            out = sync_team(self.org)
        self.assertEqual(out, {"joined": 1, "left": 1})
        self.assertTrue(AIDLUser.objects.filter(microsoft_id="aad-joiner", role="learner").exists())
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="aad-guest").exists())
        self.assertTrue(any(t.startswith("Welcome") for t in self._titles()))
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.slack_left_at)
        from .licensing import licence_status

        self.assertEqual(licence_status(self.member), "SUSPENDED")
        self.assertIn("no longer in the programme", self._client(self.member).get("/api/teams/app/me/").content.decode())

        roster.append({"user_id": self.member.microsoft_id, "email": self.member.email, "full_name": "R", "roles": []})
        with patch("api.microsoft_auth.team_roster", return_value=roster):
            sync_team(self.org)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.slack_left_at)

    def test_a_failed_member_list_never_removes_anyone(self):
        from .teams_channel import sync_team

        for answer in (None, []):
            with patch("api.microsoft_auth.team_roster", return_value=answer):
                self.assertEqual(sync_team(self.org), {"skipped": "no_list"})
        self.member.refresh_from_db()
        self.assertIsNone(self.member.slack_left_at)

    def test_full_plan_takes_a_new_joiner_back_out(self):
        from .teams_channel import sync_team

        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        for i in range(4):
            make_user(self.org, role=AIDLUser.Role.LEARNER)
        roster = [{"user_id": u.microsoft_id, "email": u.email, "full_name": "x", "roles": []}
                  for u in AIDLUser.objects.filter(organization_id=str(self.org.pk))]
        roster.append({"user_id": "aad-extra", "email": "e@x.example", "full_name": "Extra", "roles": []})
        with patch("api.microsoft_auth.team_roster", return_value=roster), \
                patch("api.microsoft_auth.remove_team_member", return_value=True) as out:
            sync_team(self.org)
        out.assert_called_once_with("tok", "team-1", "aad-extra")
        self.assertFalse(AIDLUser.objects.filter(microsoft_id="aad-extra").exists())
        self.assertTrue(any("plan is full" in m.subject for m in self.mail.outbox))

    def test_reminder_after_a_week_mentions_who_has_not_acknowledged(self):
        from .models import PackageDelivery
        from .plans import library
        from .teams_channel import send_reminders

        self.member.licence_issued = True
        self.member.save(update_fields=["licence_issued"])
        no = library()[0]["no"]
        row = PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(self.member.pk), package="basic",
                                             card_no=no, post_order=1, status="sent",
                                             post_at=timezone.now() - timedelta(days=8))
        self.assertEqual(send_reminders(self.org), 1)
        self.assertEqual(self.posts[-1]["mentions"][0]["mentioned"]["user"]["id"], self.member.microsoft_id)
        self.assertEqual(send_reminders(self.org), 0)
        row.refresh_from_db()
        self.assertIsNotNone(row.reminded_at)

    def test_dispatch_url_needs_the_secret(self):
        url = "/api/teams/app/dispatch/"
        self.assertEqual(APIClient().post(url).status_code, 403)
        self.assertEqual(APIClient().post(url, HTTP_AUTHORIZATION="Bearer wrong").status_code, 403)
        with patch("api.teams_channel.dispatch_all", return_value={}) as run:
            self.assertEqual(APIClient().post(url, HTTP_AUTHORIZATION="Bearer cron-secret").status_code, 200)
        run.assert_called_once()
        with self.settings(TEAMS_CRON_SECRET=""):
            self.assertEqual(APIClient().post(url, HTTP_AUTHORIZATION="Bearer ").status_code, 403)

    def test_one_companys_failure_does_not_stop_the_others(self):
        from .teams_channel import dispatch_all

        make_org(name="Second", teams_team_id="team-2", ms_tenant_id="t2")
        seen = []

        def fake(org):
            seen.append(org.name)
            if org.name == "Second":
                raise RuntimeError("boom")
            return {}

        with patch("api.teams_channel.dispatch", side_effect=fake):
            out = dispatch_all()
        self.assertEqual(len(seen), 2)
        self.assertEqual(out["Second"], {"error": True})

    def test_lost_login_shows_a_warning_in_the_admin_center(self):
        from .admin_setup import update

        update(self.org, teams_login_lost="2026-11-03")
        self.assertIn("Sign in again", self._client(self.admin).get("/api/teams/app/admin/").content.decode())

    # ---------- app requests, admins ----------

    def test_request_an_app_then_an_admin_decides(self):
        from .models import AppRequest

        me = self._client(self.member)
        self.assertEqual(me.get("/api/teams/app/me/request-app/").status_code, 200)
        resp = me.post("/api/teams/app/me/request-app/", {"name": "Perplexity", "website": "", "purpose": "Research", "data": "green"})
        self.assertEqual(resp.status_code, 302)
        req = AppRequest.objects.get(name="Perplexity")
        self.assertTrue(any(self.admin.email in m.to and "Perplexity" in m.subject for m in self.mail.outbox))
        self.assertEqual(me.post("/api/teams/app/me/request-app/", {"name": "", "purpose": "x", "data": "green"}).status_code, 200)
        admin = self._client(self.admin)
        self.assertIn("Perplexity", admin.get("/api/teams/app/admin/apps/").content.decode())
        admin.post("/api/teams/app/admin/apps/decision/", {"request_id": str(req.pk), "action": "approve"})
        req.refresh_from_db()
        self.assertEqual(req.status, AppRequest.Status.APPROVED)
        self.assertTrue(RegisteredApp.objects.filter(organization_id=str(self.org.pk), name="Perplexity",
                                                     status=RegisteredApp.Status.APPROVED).exists())
        self.assertTrue(any(self.member.email in m.to and "approved" in m.body for m in self.mail.outbox))
        self.assertNotIn("*", next(m.body for m in self.mail.outbox if self.member.email in m.to and "approved" in m.body))

    def test_add_edit_and_remove_an_admin(self):
        client = self._client(self.admin)
        found = [{"user_id": "aad-co", "full_name": "Co Admin", "email": "co@x.example"}]
        with patch("api.microsoft_auth.directory_users", return_value=found), \
                patch("api.microsoft_auth.add_team_member", return_value={"ok": True}) as add:
            client.post("/api/teams/app/admin/admins/", {"action": "add", "person": "aad-co", "perms": ["approve_apps"]})
        add.assert_called_once()
        co = AIDLUser.objects.get(microsoft_id="aad-co")
        self.assertEqual(co.role, AIDLUser.Role.ADMIN)
        self.assertTrue(co.perm_approve_apps)
        self.assertFalse(co.perm_billing)
        client.post("/api/teams/app/admin/admins/", {"action": "edit", "user_id": str(co.pk), "perms": ["billing"]})
        co.refresh_from_db()
        self.assertEqual((co.perm_approve_apps, co.perm_billing), (False, True))
        # the master admin can't be edited or removed
        client.post("/api/teams/app/admin/admins/", {"action": "edit", "user_id": str(self.admin.pk), "perms": []})
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, AIDLUser.Role.ADMIN)
        client.post("/api/teams/app/admin/admins/", {"action": "remove", "user_id": str(self.admin.pk)})
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, AIDLUser.Role.ADMIN)
        client.post("/api/teams/app/admin/admins/", {"action": "remove", "user_id": str(co.pk)})
        co.refresh_from_db()
        self.assertEqual(co.role, AIDLUser.Role.LEARNER)

    def _directory(self):
        return [{"user_id": u.microsoft_id, "full_name": u.full_name, "email": u.email} for u in (self.admin, self.member)] \
            + [{"user_id": "aad-new", "full_name": "New Person", "email": "new@x.example"}]

    def test_add_admin_offers_the_company_directory(self):
        with patch("api.microsoft_auth.directory_users", return_value=self._directory()):
            page = self._client(self.admin).get("/api/teams/app/admin/admins/").content.decode()
        self.assertIn(f'value="{self.member.microsoft_id}"', page)
        self.assertIn('value="aad-new"', page)
        self.assertNotIn(f'name="person" value="{self.admin.microsoft_id}"', page)

    def test_add_admin_says_what_did_not_happen(self):
        from urllib.parse import unquote

        client = self._client(self.admin)
        with patch("api.microsoft_auth.directory_users", return_value=self._directory()), \
                patch("api.microsoft_auth.add_team_member", return_value={"ok": False}), \
                patch("api.teams_channel.send_mail", return_value=0):
            note = unquote(client.post("/api/teams/app/admin/admins/", {"action": "add", "person": "aad-new"})["Location"])
        self.assertIn("could not be sent", note)
        self.assertIn("add them in Teams", note)
        self.org.admin_seat_limit = 2
        self.org.save(update_fields=["admin_seat_limit"])
        with patch("api.microsoft_auth.directory_users", return_value=self._directory()):
            note = unquote(client.post("/api/teams/app/admin/admins/",
                                       {"action": "add", "person": self.member.microsoft_id})["Location"])
            page = client.get("/api/teams/app/admin/admins/").content.decode()
        self.assertIn("Not added", note)
        self.assertIn("admin seats are used", page)
        self.assertNotIn("Send admin invite", page)

    def _co_admin(self, **kwargs):
        return make_user(self.org, full_name="Yash Co", ms_refresh_token="theirs", **kwargs)

    def _remove_admin(self, co):
        self._client(self.admin).post("/api/teams/app/admin/admins/", {"action": "remove", "user_id": str(co.pk)})
        co.refresh_from_db()

    def test_a_removed_admin_gets_their_own_welcome(self):
        from .admin_setup import update

        update(self.org, flow_started=timezone.now().isoformat())
        co = self._co_admin()
        with patch("api.microsoft_auth.remove_team_member", return_value=True) as out:
            self._remove_admin(co)
        out.assert_not_called()
        self.assertEqual((co.role, co.slack_left_at, co.ms_refresh_token), (AIDLUser.Role.LEARNER, None, ""))
        self.assertEqual(self._titles(), ["Welcome to your AI Driving Licence, Yash"])
        self.assertEqual(self.posts[0]["mentions"][0]["mentioned"]["user"]["id"], co.microsoft_id)
        self.assertTrue(any(co.email in m.to and "admin access" in m.body for m in self.mail.outbox))

    def test_a_removed_admin_is_told_even_before_the_programme_starts(self):
        co = self._co_admin()
        self._remove_admin(co)
        self.assertEqual(self.posts, [])
        self.assertTrue(any(co.email in m.to and "when the programme starts" in m.body for m in self.mail.outbox))

    def test_a_removed_admin_without_a_seat_leaves_the_team(self):
        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        for _ in range(4):
            make_user(self.org, role=AIDLUser.Role.LEARNER)
        co = self._co_admin()
        with patch("api.microsoft_auth.remove_team_member", return_value=True) as out, \
                patch("api.microsoft_auth.team_roster", return_value=[]):
            self._remove_admin(co)
        out.assert_called_once_with("tok", "team-1", co.microsoft_id)
        self.assertIsNotNone(co.slack_left_at)
        self.assertEqual(self.posts, [])
        self.assertTrue(any(co.email in m.to and "no free seat" in m.body for m in self.mail.outbox))

    def test_says_so_when_microsoft_keeps_the_removed_admin_in_the_team(self):
        from .admin_people import remove_admin

        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        for _ in range(4):
            make_user(self.org, role=AIDLUser.Role.LEARNER)
        co = self._co_admin()
        still = [{"user_id": co.microsoft_id, "email": co.email, "full_name": "x", "roles": ["owner"]}]
        with patch("api.microsoft_auth.remove_team_member", return_value=True), \
                patch("api.microsoft_auth.team_roster", return_value=still):
            done, text = remove_admin(self.org, self.admin, str(co.pk))
        self.assertTrue(done)
        self.assertIn("remove them in Teams", text)

    def test_removing_someone_from_the_team(self):
        client = self._client(self.admin)
        with patch("api.microsoft_auth.remove_team_member", return_value=True) as out:
            client.post("/api/teams/app/admin/team/", {"action": "remove", "user_id": str(self.member.pk)})
        out.assert_called_once_with("tok", "team-1", self.member.microsoft_id)
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.slack_left_at)

    def test_ask_another_admin_to_approve(self):
        from . import card_approval
        from .plans import package_cards

        co = make_user(self.org, full_name="Co", perm_approve_cards=False)
        no = package_cards(self.org)[0]["no"]
        client = self._client(self.admin)
        client.post("/api/teams/app/admin/cards/action/", {"action": "assign", "value": f"pkg:{no}", "to": str(co.pk), "month": "1"})
        self.org.refresh_from_db()
        self.assertEqual(card_approval.assigned_keys(self.org, co), [f"pkg:{no}"])
        self.assertTrue(any(co.email in m.to for m in self.mail.outbox))
        them = self._client(co)
        self.assertEqual(them.get("/api/teams/app/admin/cards/").status_code, 200)
        them.post("/api/teams/app/admin/cards/action/", {"action": "approve", "value": no})
        self.assertEqual(card_approval.status(self.org, f"pkg:{no}"), card_approval.APPROVED)
        self.org.refresh_from_db()
        other = package_cards(self.org)[1]["no"]
        self.assertEqual(them.post("/api/teams/app/admin/cards/action/", {"action": "approve", "value": other}).status_code, 403)

    def test_avatar_page_knows_the_way_back_to_teams(self):
        from .avatar import _return_url

        self.assertIn("/api/teams/app/me/", _return_url(self.member))
        slack_person = make_user(self.org, microsoft_id="slack:T1:U1")
        self.assertEqual(_return_url(slack_person), "")

    def test_avatar_page_goes_back_to_the_aidl_class_in_google_classroom(self):
        from integrations.google_classroom.models import AidlClass

        from .avatar import _return_url

        student = make_user(self.org, microsoft_id="google:g7")
        AIDLUser.objects.filter(pk=student.pk).update(provider="google_classroom")
        student.refresh_from_db()
        page = _return_url(student)  # their AIDL page, which shows the licence, with or without a class
        self.assertTrue(page.endswith("/api/google-classroom/learn/"))
        AidlClass.objects.create(organization_id=str(self.org.pk), teacher_user_id="t1", course_id="c1",
                                 link="https://classroom.google.com/c/abc")
        self.assertEqual(_return_url(student), page)

    def test_channel_card_has_a_public_image_and_opens_our_page(self):
        from .teams_channel import post

        post(self.org, "Title", "Text", image="https://x/y.png", button=("Open", "https://x/z"), mention=[self.member])
        body = self.posts[-1]
        card = json.loads(body["attachments"][0]["content"])
        self.assertEqual(card["actions"][0]["type"], "Action.OpenUrl")
        self.assertEqual(card["body"][2]["url"], "https://x/y.png")
        self.assertIn(f'<at id="0">{self.member.full_name}</at>', body["body"]["content"])
        self.assertNotIn("Action.Execute", body["attachments"][0]["content"])
