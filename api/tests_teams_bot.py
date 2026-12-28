"""Private Teams messages from the AIDL bot (teams_bot.py): signed requests, one chat per learner,
cards sent once, retries, and buttons that only ever act for the person who pressed them."""
import json
import time
from datetime import timedelta
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import admin_setup, aup_store, card_approval, teams_bot, teams_channel
from .models import (Acknowledgement, AIDLUser, PackageDelivery, TeamsBotConversation, TeamsBotMessage)
from .tests import make_org, make_user

TENANT = "11111111-2222-3333-4444-555555555555"
SERVICE = "https://smba.trafficmanager.net/amer/"
URL = "/api/teams/bot/messages/"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body if body is not None else {}, headers or {}
        self.content = json.dumps(self._body).encode()
        self.text = json.dumps(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


BOT = dict(TEAMS_BOT_ENABLED=True, TEAMS_BOT_APP_ID="bot-app", TEAMS_BOT_APP_PASSWORD="bot-secret",
           TEAMS_BOT_TENANT_ID="bot-tenant", TEAMS_BOT_ALLOWED_TENANTS=[TENANT],
           MS_CLIENT_ID="signin-app", MS_CLIENT_SECRET="signin-secret")


@override_settings(**BOT)
class _BotCase(TestCase):
    def setUp(self):
        teams_bot._token.update(value="", expires=0.0)
        self.org = make_org(name="Secureitlab", teams_team_id="team-1", ms_tenant_id=TENANT,
                            teams_welcome_channel_id="chan-1", plan="basic", seats_purchased=50)
        self.admin = make_user(self.org, full_name="Asha Admin", microsoft_id="aad-admin", ms_refresh_token="x")
        self.org.owner_user_id = str(self.admin.pk)
        self.org.save(update_fields=["owner_user_id"])
        self.a = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Ravi Member", microsoft_id="aad-a")
        self.b = make_user(self.org, role=AIDLUser.Role.LEARNER, full_name="Bina Member", microsoft_id="aad-b")
        self.token_calls, self.bot_sent, self.channel_posts, self.script = [], [], [], []

        def fake_post(url, headers=None, json=None, data=None, timeout=None, **kw):
            if "login.microsoftonline.com" in url:
                self.token_calls.append((url, data))
                return _Resp(200, {"access_token": "bot-tok", "expires_in": 3600})
            if "/v3/conversations/" in url:
                self.bot_sent.append((url, json, headers))
                return self.script.pop(0) if self.script else _Resp(201, {"id": f"act-{len(self.bot_sent)}"})
            self.channel_posts.append(json)  # Graph: the channel
            return _Resp(201, {"id": f"msg-{len(self.channel_posts)}"})

        for target, kwargs in (("requests.post", {"side_effect": fake_post}),
                               ("api.teams_bot.time.sleep", {}),
                               ("api.teams_channel.token_for", {"return_value": "graph-tok"}),
                               ("api.teams_channel.dispatch_if_due", {}),
                               ("api.slack_modals.in_background", {"side_effect": lambda f, *a, **k: f(*a, **k)})):
            p = patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)

    # helpers
    def chat(self, user, conv=None):
        return TeamsBotConversation.objects.create(
            user_id=str(user.pk), organization_id=str(self.org.pk), aad_object_id=user.microsoft_id, tenant_id=TENANT,
            service_url=SERVICE, conversation_id=conv or f"conv-{user.microsoft_id}")

    def start_programme(self):
        """Three policy cards and the two onboarding cards approved, programme started (small: the database
        is remote, so the full 14-card policy would make every test take half a minute)."""
        for n in (5, 6, 8):
            aup_store.save_card(self.org, n, f"Card {n}", [f"Rule {n}"])
        for item in ("traffic_light", "highway_code"):
            card_approval.approve_onboarding(self.org, item, None)
        admin_setup.update(self.org, flow_started=timezone.now().isoformat())
        self.org.refresh_from_db()

    def activity(self, user, kind="invoke", verb=None, data=None, tenant=TENANT, ctype="personal", **extra):
        body = {"type": kind, "serviceUrl": SERVICE, "channelData": {"tenant": {"id": tenant}},
                "from": {"id": "29:x", "aadObjectId": user.microsoft_id},
                "conversation": {"id": f"conv-{user.microsoft_id}", "conversationType": ctype, "tenantId": tenant},
                "recipient": {"id": "28:bot-app"}}
        if kind == "invoke":
            body["name"] = "adaptiveCard/action"
            body["value"] = {"action": {"type": "Action.Execute", "verb": verb, "data": data or {}}, "trigger": "manual"}
        body.update(extra)
        return body

    def token(self, key=KEY, **claims):
        base = {"iss": teams_bot.ISSUER, "aud": "bot-app", "serviceurl": SERVICE, "exp": int(time.time()) + 600}
        base.update(claims)
        return jwt.encode({k: v for k, v in base.items() if v is not None}, key, algorithm="RS256")

    def post(self, body, token=None, key=KEY):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token or self.token(key)}"}
        with patch("api.teams_bot._signing_key", return_value=KEY.public_key()):
            return APIClient().post(URL, body, format="json", **headers)

    def press(self, user, verb, **data):
        resp = self.post(self.activity(user, verb=verb, data=data))
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def begin(self, user):
        """They pressed "Read the rules first" and know the answer to every quick check."""
        from . import quick_checks

        self.press(user, "later")
        for item in ("traffic_light", *(aup_store.point_item(n) for n in aup_store.required_points(self.org))):
            q = quick_checks._find(user, self.org, item)
            if q is not None:
                quick_checks.answer(user, self.org, item, q["ok"])

    def sent_to(self, user):
        return [b for u, b, h in self.bot_sent if f"/conversations/conv-{user.microsoft_id}/" in u]

    def titles(self, user):
        return [b["attachments"][0]["content"]["body"][0]["text"] for b in self.sent_to(user)]


class SignedRequestTests(_BotCase):
    def test_off_by_default_the_endpoint_is_closed(self):
        with override_settings(TEAMS_BOT_ENABLED=False):
            self.assertEqual(APIClient().post(URL, {"type": "message"}, format="json").status_code, 404)
            self.assertEqual(APIClient().get(URL).status_code, 404)

    def test_microsofts_post_is_not_stopped_by_the_csrf_check(self):
        """Django's test client skips CSRF checks, the real server doesn't: Microsoft sends no cookie."""
        from django.test import Client

        resp = Client(enforce_csrf_checks=True).post(URL, json.dumps({"type": "message"}),
                                                     content_type="application/json")
        self.assertEqual(resp.status_code, 401)  # refused for the missing signature, not for CSRF
        self.assertEqual(resp.json(), {"detail": "Unauthorized."})

    def test_health_check_shows_no_secrets(self):
        resp = APIClient().get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("bot-secret", resp.content.decode())

    def test_a_request_without_microsofts_signature_is_refused(self):
        for headers in ({}, {"HTTP_AUTHORIZATION": "Bearer nonsense"}, {"HTTP_AUTHORIZATION": "Basic abc"}):
            with patch("api.teams_bot._signing_key", return_value=KEY.public_key()):
                resp = APIClient().post(URL, self.activity(self.a, verb="start"), format="json", **headers)
            self.assertEqual(resp.status_code, 401, headers)
        self.assertEqual(self.a.__class__.objects.get(pk=self.a.pk).slack_onboarded_at, None)

    def test_tokens_for_another_bot_issuer_key_or_time_are_refused(self):
        body = self.activity(self.a, verb="start")
        for label, token in (("audience", self.token(aud="someone-elses-bot")), ("issuer", self.token(iss="https://evil")),
                             ("expired", self.token(exp=int(time.time()) - 3600)),
                             ("no service url", self.token(serviceurl=None)),
                             ("other service url", self.token(serviceurl="https://evil.example/")),
                             ("forged key", self.token(key=OTHER_KEY))):
            self.assertEqual(self.post(body, token=token).status_code, 401, label)
        self.assertIsNone(AIDLUser.objects.get(pk=self.a.pk).slack_onboarded_at)

    def test_the_signed_token_must_match_the_activitys_service_url(self):
        body = self.activity(self.a, verb="start")
        body["serviceUrl"] = "https://evil.example/"  # the token was issued for SERVICE
        self.assertEqual(self.post(body).status_code, 401)

    def test_a_valid_request_is_accepted(self):
        self.assertEqual(self.post(self.activity(self.a, kind="typing")).status_code, 200)

    def test_nothing_is_accepted_when_the_bot_has_no_credentials(self):
        with override_settings(TEAMS_BOT_APP_PASSWORD=""):
            self.assertEqual(self.post(self.activity(self.a, kind="typing")).status_code, 401)

    def test_the_bot_uses_its_own_app_and_tenant_not_the_sign_in_app(self):
        self.chat(self.a)
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "sent")
        url, data = self.token_calls[0]
        self.assertIn("/bot-tenant/oauth2/v2.0/token", url)
        self.assertEqual((data["client_id"], data["client_secret"]), ("bot-app", "bot-secret"))
        self.assertEqual(data["scope"], "https://api.botframework.com/.default")
        teams_bot.send_private(self.org, self.a, "k2", "Hello again")
        self.assertEqual(len(self.token_calls), 1)  # cached


class ConversationTests(_BotCase):
    def test_opening_the_bot_saves_that_persons_private_chat(self):
        self.post(self.activity(self.a, kind="message", text="hi"))
        conv = TeamsBotConversation.objects.get(user_id=str(self.a.pk))
        self.assertEqual((conv.conversation_id, conv.service_url, conv.active), ("conv-aad-a", SERVICE, True))
        self.assertFalse(TeamsBotConversation.objects.filter(user_id=str(self.b.pk)).exists())

    def test_only_a_one_to_one_chat_counts(self):
        self.post(self.activity(self.a, kind="message", text="hi", ctype="channel"))
        self.post(self.activity(self.a, kind="message", text="hi", ctype="groupChat"))
        self.assertEqual(TeamsBotConversation.objects.count(), 0)

    def test_strangers_and_other_tenants_get_nothing(self):
        stranger = AIDLUser(microsoft_id="aad-unknown")
        self.post(self.activity(stranger, kind="message", text="hi"))
        self.post(self.activity(self.a, kind="message", text="hi", tenant="99999999-0000-0000-0000-000000000000"))
        self.assertEqual(TeamsBotConversation.objects.count(), 0)
        self.assertEqual(self.bot_sent, [])

    def test_only_allowed_tenants_get_private_messages(self):
        self.chat(self.a)
        with override_settings(TEAMS_BOT_ALLOWED_TENANTS=["other-tenant"]):
            self.assertFalse(teams_bot.enabled(self.org))
            self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "no_chat")
        self.assertEqual(self.bot_sent, [])

    def test_uninstalling_stops_messages_and_reinstalling_resumes_them(self):
        self.chat(self.a)
        self.post(self.activity(self.a, kind="installationUpdate", action="remove"))
        self.assertFalse(TeamsBotConversation.objects.get(user_id=str(self.a.pk)).active)
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "no_chat")
        self.post(self.activity(self.a, kind="installationUpdate", action="add"))
        self.assertTrue(TeamsBotConversation.objects.get(user_id=str(self.a.pk)).active)

    def test_the_bots_token_only_goes_to_microsofts_own_addresses(self):
        self.chat(self.a).__class__.objects.filter(user_id=str(self.a.pk)).update(service_url="https://evil.example/")
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "blocked")
        self.assertEqual(self.bot_sent, [])


class PrivateDeliveryTests(_BotCase):
    def test_the_card_goes_to_that_persons_chat_and_only_theirs(self):
        self.chat(self.a)
        self.chat(self.b)
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "For Ravi", "text"), "sent")
        self.assertEqual(len(self.bot_sent), 1)
        url, body, headers = self.bot_sent[0]
        self.assertEqual(url, f"{SERVICE}v3/conversations/conv-aad-a/activities")
        self.assertEqual(headers["Authorization"], "Bearer bot-tok")
        self.assertEqual(body["attachments"][0]["content"]["body"][0]["text"], "For Ravi")
        self.assertEqual(self.sent_to(self.b), [])

    def test_the_same_card_is_never_sent_twice(self):
        self.chat(self.a)
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "sent")
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "duplicate")
        self.assertEqual(len(self.bot_sent), 1)
        self.assertEqual(TeamsBotMessage.objects.filter(user_id=str(self.a.pk), key="k").count(), 1)

    def test_nobody_is_messaged_until_they_opened_the_bot(self):
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "no_chat")
        self.assertEqual((self.bot_sent, TeamsBotMessage.objects.count()), ([], 0))

    def test_microsoft_being_busy_is_retried_straight_away(self):
        self.chat(self.a)
        self.script = [_Resp(429, {}, {"Retry-After": "1"}), _Resp(502, {}), _Resp(201, {"id": "act-ok"})]
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "sent")
        self.assertEqual(len(self.bot_sent), 3)
        self.assertEqual(TeamsBotMessage.objects.get().activity_id, "act-ok")

    def test_a_failed_send_is_kept_and_tried_again_later_not_before(self):
        self.chat(self.a)
        self.script = [_Resp(500, {})] * 3
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "failed")
        row = TeamsBotMessage.objects.get()
        self.assertEqual((row.status, row.attempts), ("failed", 1))
        self.assertGreater(row.next_try_at, timezone.now())
        self.assertEqual(teams_bot.retry_failed(self.org), 0)  # not due yet
        TeamsBotMessage.objects.update(next_try_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(teams_bot.retry_failed(self.org), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "sent")
        self.assertEqual(teams_bot.retry_failed(self.org), 0)  # sent ones are never sent again

    def test_it_gives_up_after_a_few_tries(self):
        self.chat(self.a)
        self.script = [_Resp(500, {})] * 40
        teams_bot.send_private(self.org, self.a, "k", "Hello")
        for _ in range(teams_bot.MAX_ATTEMPTS + 2):
            TeamsBotMessage.objects.filter(status="failed").update(next_try_at=timezone.now() - timedelta(minutes=1))
            teams_bot.retry_failed(self.org)
        row = TeamsBotMessage.objects.get()
        self.assertEqual((row.status, row.attempts), ("gave_up", teams_bot.MAX_ATTEMPTS))

    def test_a_blocked_bot_is_not_hammered_and_resumes_after_reinstalling(self):
        self.chat(self.a)
        self.script = [_Resp(403, {})]
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "blocked")
        self.assertFalse(TeamsBotConversation.objects.get().active)
        self.assertEqual(len(self.bot_sent), 1)
        self.post(self.activity(self.a, kind="installationUpdate", action="add"))  # they installed it again
        self.assertEqual(TeamsBotMessage.objects.get(key="k").status, "failed")
        TeamsBotMessage.objects.update(next_try_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(teams_bot.retry_failed(self.org), 1)

    def test_one_persons_failure_never_stops_someone_elses_card(self):
        self.chat(self.a)
        self.chat(self.b)
        self.script = [_Resp(403, {})]
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "blocked")
        self.assertEqual(teams_bot.send_private(self.org, self.b, "k", "Hello"), "sent")
        self.assertTrue(TeamsBotConversation.objects.get(user_id=str(self.b.pk)).active)
        self.assertEqual(TeamsBotMessage.objects.get(user_id=str(self.b.pk)).status, "sent")

    def test_two_runs_at_once_do_not_both_send(self):
        self.chat(self.a)
        TeamsBotMessage.objects.create(organization_id=str(self.org.pk), user_id=str(self.a.pk), key="k",
                                       payload="{}", status="pending")
        self.assertEqual(teams_bot.send_private(self.org, self.a, "k", "Hello"), "duplicate_pending")
        self.assertEqual(self.bot_sent, [])

    def test_a_send_that_died_halfway_is_picked_up_again(self):
        self.chat(self.a)
        row = TeamsBotMessage.objects.create(organization_id=str(self.org.pk), user_id=str(self.a.pk), key="k",
                                             payload=json.dumps({"type": "message", "text": "x"}), status="pending")
        TeamsBotMessage.objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=30))
        teams_bot.retry_failed(self.org)  # marks it failed, due now
        self.assertEqual(teams_bot.retry_failed(self.org), 1)
        self.assertEqual(TeamsBotMessage.objects.get().status, "sent")


class ChannelFlowUsesPrivateChatsTests(_BotCase):
    def test_flag_off_the_channel_gets_everything_as_before(self):
        self.chat(self.a)
        self.start_programme()
        with override_settings(TEAMS_BOT_ENABLED=False):
            teams_channel.start_programme(self.org)
        self.assertEqual(self.bot_sent, [])
        self.assertTrue(any("Welcome" in p["subject"] for p in self.channel_posts))
        mention = next(p for p in self.channel_posts if "Welcome" in p["subject"])["mentions"]
        self.assertEqual(len(mention), 2)  # both learners, as before

    def test_welcome_is_private_for_people_with_a_chat_and_in_the_channel_for_the_rest(self):
        self.chat(self.a)
        self.start_programme()
        teams_channel.start_programme(self.org)
        self.assertEqual(self.titles(self.a), ["Welcome to your AI Driving Licence, Ravi"])
        self.assertEqual(self.sent_to(self.b), [])
        welcome = next(p for p in self.channel_posts if "Welcome" in p["subject"])
        self.assertEqual([m["mentionText"] for m in welcome["mentions"]], ["Bina Member"])

    def test_nothing_is_posted_in_the_channel_when_everyone_has_a_chat(self):
        self.chat(self.a)
        self.chat(self.b)
        self.start_programme()
        teams_channel.start_programme(self.org)
        self.assertEqual([p for p in self.channel_posts if "Welcome" in p["subject"]], [])
        self.assertEqual(len(self.sent_to(self.a)), len(self.sent_to(self.b)))

    def test_running_the_hourly_job_again_sends_nothing_twice(self):
        self.chat(self.a)
        self.start_programme()
        teams_channel.start_programme(self.org)
        self.press(self.a, "start")
        before = len(self.bot_sent)
        with patch("api.teams_channel.sync_team", return_value={}):
            teams_channel.dispatch(self.org)
            teams_channel.dispatch(self.org)
        self.assertEqual(len(self.bot_sent), before)

    def test_awareness_cards_go_privately_to_each_person_once_acknowledged_per_person(self):
        self.chat(self.a)
        self.start_programme()
        no = "001"
        for member in (self.a, self.b):
            PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(member.pk), package="basic",
                                           card_no=no, post_order=1, post_at=timezone.now() - timedelta(hours=1))
        with patch("api.teams_channel.card_by_no" if False else "api.plans.card_by_no",
                   return_value={"no": no, "title": "Careful with prompts", "hook": "Think before you paste"}):
            teams_channel.deliver_due(self.org)
            self.assertEqual(self.titles(self.a), ["Careful with prompts"])
            self.assertEqual(self.sent_to(self.b), [])
            self.assertEqual(len([p for p in self.channel_posts if p["subject"] == "Careful with prompts"]), 1)
            # B can't see A's card, and A pressing Got it doesn't touch B
            self.press(self.a, "ack", no=no)
        rows = {r.user_id: r for r in PackageDelivery.objects.filter(card_no=no)}
        self.assertIsNotNone(rows[str(self.a.pk)].acked_at)
        self.assertIsNone(rows[str(self.b.pk)].acked_at)

    def test_reminders_are_private_for_people_with_a_chat(self):
        self.chat(self.a)
        self.start_programme()
        AIDLUser.objects.filter(pk=self.a.pk).update(licence_issued=True)  # reminders go to licensed people
        PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(self.a.pk), package="basic",
                                       card_no="001", post_order=1, post_at=timezone.now() - timedelta(days=9),
                                       status="sent")
        with patch("api.card_ack.card_title", return_value="Careful with prompts"):
            self.assertEqual(teams_channel.send_reminders(self.org), 1)
            self.assertEqual(teams_channel.send_reminders(self.org), 0)
        self.assertEqual(self.titles(self.a), ["Reminder: Careful with prompts"])
        self.assertEqual(self.channel_posts, [])


class CardActionTests(_BotCase):
    def setUp(self):
        super().setUp()
        self.chat(self.a)
        self.chat(self.b)
        self.start_programme()

    def acked(self, user):
        return set(Acknowledgement.objects.filter(user_id=str(user.pk)).values_list("item", flat=True))

    def test_lets_go_starts_only_the_person_who_pressed_it_and_sends_their_next_cards(self):
        out = self.press(self.a, "later")
        self.assertEqual(out["statusCode"], 200)
        self.assertEqual(out["type"], "application/vnd.microsoft.card.adaptive")
        self.assertIn("✅", json.dumps(out["value"], ensure_ascii=False))
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertIsNotNone(self.a.slack_onboarded_at)
        self.assertIsNone(self.b.slack_onboarded_at)
        titles = self.titles(self.a)
        self.assertIn("Traffic Light Check", titles)
        self.assertFalse([t for t in titles if t.startswith("Policy card")])  # after the road rules, one at a time
        self.assertEqual(self.sent_to(self.b), [])

    @staticmethod
    def images(out):
        return [b for b in out["value"]["body"] if b["type"] == "Image"]

    def test_an_accepted_card_keeps_its_picture_so_it_can_be_looked_up_again(self):
        self.begin(self.a)
        tl = self.press(self.a, "onboard", item="traffic_light")
        self.assertIn("Got it", json.dumps(tl, ensure_ascii=False))
        self.assertEqual(len(self.images(tl)), 1)
        self.assertIn("traffic_light", self.images(tl)[0]["url"])
        self.assertNotIn("actions", tl["value"])  # no button left to press again
        n = sorted(aup_store.required_points(self.org))[0]
        agreed = self.press(self.a, "agree", n=n, version=aup_store.required_points(self.org)[n])
        self.assertIn(f"aup-{n}", self.images(agreed)[0]["url"])

    def test_a_card_that_was_not_accepted_gets_no_picture(self):
        self.press(self.a, "start")
        stale = self.press(self.a, "agree", n=sorted(aup_store.required_points(self.org))[0], version="P0-old")
        self.assertEqual(self.images(stale), [])
        self.assertEqual(self.images(self.press(self.a, "start")), [])
        self.assertEqual(self.images(self.press(self.admin, "start")), [])

    def test_a_buttons_data_cannot_make_it_act_for_someone_else(self):
        self.begin(self.a)
        n = sorted(aup_store.required_points(self.org))[0]
        version = aup_store.required_points(self.org)[n]
        self.press(self.a, "agree", n=n, version=version, user_id=str(self.b.pk), email=self.b.email,
                   aadObjectId=self.b.microsoft_id)
        self.assertIn(aup_store.point_item(n), self.acked(self.a))
        self.assertEqual(self.acked(self.b), set())

    def test_i_agree_is_recorded_once_for_the_current_version_only(self):
        self.begin(self.a)
        n = sorted(aup_store.required_points(self.org))[0]
        version = aup_store.required_points(self.org)[n]
        stale = self.press(self.a, "agree", n=n, version="P0-old")
        self.assertIn("updated", json.dumps(stale))
        self.assertNotIn(aup_store.point_item(n), self.acked(self.a))
        self.press(self.a, "agree", n=n, version=version)
        self.press(self.a, "agree", n=n, version=version)  # pressed twice
        self.assertEqual(Acknowledgement.objects.filter(user_id=str(self.a.pk), item=aup_store.point_item(n)).count(), 1)

    def test_got_it_acknowledges_only_that_persons_own_card_and_keeps_the_first_time(self):
        for member in (self.a, self.b):
            PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(member.pk), package="basic",
                                           card_no="007", post_order=1, post_at=timezone.now(), status="sent")
        with patch("api.plans.card_by_no", return_value={"no": "007", "title": "Careful", "hook": ""}), \
                patch("api.card_ack.card_title", return_value="Careful"):
            self.press(self.a, "ack", no="007")
            first = PackageDelivery.objects.get(user_id=str(self.a.pk)).acked_at
            self.press(self.a, "ack", no="007")
        self.assertEqual(PackageDelivery.objects.get(user_id=str(self.a.pk)).acked_at, first)
        self.assertIsNone(PackageDelivery.objects.get(user_id=str(self.b.pk)).acked_at)

    def test_a_card_that_was_never_sent_to_you_cannot_be_acknowledged(self):
        PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(self.b.pk), package="basic",
                                       card_no="007", post_order=1, post_at=timezone.now(), status="sent")
        with patch("api.plans.card_by_no", return_value={"no": "007", "title": "Careful", "hook": ""}):
            out = self.press(self.a, "ack", no="007")
        self.assertIn("isn't for you", json.dumps(out))
        self.assertIsNone(PackageDelivery.objects.get(user_id=str(self.b.pk)).acked_at)

    def test_the_whole_journey_ends_with_a_licence_for_that_person_only(self):
        self.begin(self.a)
        for n, version in sorted(aup_store.required_points(self.org).items()):
            self.press(self.a, "agree", n=n, version=version)
        self.press(self.a, "onboard", item="traffic_light")
        self.assertIn("The Highway Code", self.titles(self.a))  # the next card follows the last one
        self.assertFalse(AIDLUser.objects.get(pk=self.a.pk).licence_issued)
        self.press(self.a, "onboard", item="highway_code")
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertTrue(self.a.licence_issued)
        self.assertFalse(self.b.licence_issued)
        self.assertIn("One last step: create your avatar", self.titles(self.a))  # the licence needs an avatar
        self.a.avatar_data = "iVBORw0KGgo="
        self.a.save(update_fields=["avatar_data"])
        teams_bot.advance(self.org, self.a)
        self.assertIn("🪪 Your AI Driving Licence is ready", self.titles(self.a))

    def test_onboarding_cards_that_are_not_approved_are_refused(self):
        CardApprovalRows = card_approval  # noqa: N806
        from .models import CardApproval

        CardApproval.objects.filter(card_key="traffic_light").delete()
        self.assertFalse(CardApprovalRows.is_approved(self.org, "traffic_light"))
        self.press(self.a, "start")
        out = self.press(self.a, "onboard", item="traffic_light")
        self.assertIn("Not available yet", json.dumps(out))
        self.assertNotIn("traffic_light", self.acked(self.a))

    def test_admins_and_removed_people_cannot_use_learner_buttons(self):
        out = self.post(self.activity(self.admin, verb="start")).json()
        self.assertEqual(out["value"], teams_bot.done_card("This card is for team members",
                                                           "You're an AIDL admin, so there's nothing to do here."))
        self.b.slack_left_at = timezone.now()
        self.b.save(update_fields=["slack_left_at"])
        out = self.press(self.b, "start")
        self.assertIn("no longer in this programme", json.dumps(out))
        self.assertIsNone(AIDLUser.objects.get(pk=self.b.pk).slack_onboarded_at)

    def test_a_button_from_an_unknown_person_or_tenant_changes_nothing(self):
        stranger = AIDLUser(microsoft_id="aad-unknown")
        out = self.post(self.activity(stranger, verb="start")).json()
        self.assertIn("Sign in to AIDL", json.dumps(out))
        out = self.post(self.activity(self.a, verb="start", tenant="99999999-0000-0000-0000-000000000000")).json()
        self.assertIn("Sign in to AIDL", json.dumps(out))
        self.assertIsNone(AIDLUser.objects.get(pk=self.a.pk).slack_onboarded_at)

    def test_a_button_pressed_outside_a_private_chat_does_nothing(self):
        out = self.post(self.activity(self.a, verb="start", ctype="channel")).json()
        self.assertIn("private chat", json.dumps(out))
        self.assertIsNone(AIDLUser.objects.get(pk=self.a.pk).slack_onboarded_at)

    def test_unknown_buttons_are_harmless(self):
        out = self.press(self.a, "drop_database")
        self.assertIn("isn't available", json.dumps(out))
        self.assertEqual(self.acked(self.a), set())

    def test_the_hourly_job_moves_on_cards_that_became_ready_later(self):
        from .models import CardApproval

        CardApproval.objects.filter(card_key="highway_code").delete()
        self.begin(self.a)
        self.press(self.a, "onboard", item="traffic_light")
        self.assertNotIn("The Highway Code", self.titles(self.a))  # waiting for an admin
        card_approval.approve_onboarding(self.org, "highway_code", None)
        teams_bot.maintain(self.org)
        self.assertIn("The Highway Code", self.titles(self.a))
        teams_bot.maintain(self.org)
        self.assertEqual(self.titles(self.a).count("The Highway Code"), 1)


class LearnerProgressTests(_BotCase):
    """The learner's own progress bar: cards acknowledged / cards they have been sent."""

    def setUp(self):
        super().setUp()
        self.chat(self.a)
        self.start_programme()  # 3 policy cards + Traffic Light + Highway Code

    def sent_card(self, user, no, acked=False):
        return PackageDelivery.objects.create(
            organization_id=str(self.org.pk), user_id=str(user.pk), package="basic", card_no=no, post_order=int(no),
            post_at=timezone.now(), status="sent", acked_at=timezone.now() if acked else None)

    def test_counts_what_has_been_sent_and_what_is_acknowledged(self):
        from . import learner_progress

        p = learner_progress.summary(self.a, self.org)
        self.assertEqual((p["done"], p["total"], p["pending"], p["percent"]), (0, 5, 5, 0))  # 2 onboarding + 3 policy
        self.begin(self.a)
        self.press(self.a, "onboard", item="traffic_light")
        self.sent_card(self.a, "001", acked=True)
        self.sent_card(self.a, "002")
        p = learner_progress.summary(self.a, self.org)
        self.assertEqual((p["done"], p["total"], p["pending"], p["percent"]), (2, 7, 5, 29))
        self.assertFalse(p["complete"])

    def test_cards_to_come_later_and_other_peoples_cards_are_not_counted(self):
        from . import learner_progress

        self.sent_card(self.b, "001", acked=True)
        PackageDelivery.objects.create(organization_id=str(self.org.pk), user_id=str(self.a.pk), package="basic",
                                       card_no="009", post_order=9, post_at=timezone.now() + timedelta(days=30),
                                       status="scheduled")
        self.assertEqual(learner_progress.summary(self.a, self.org)["total"], 5)

    def test_everything_acknowledged_is_complete(self):
        from . import learner_progress
        from .licensing import acknowledge

        for item in ("traffic_light", "highway_code"):
            acknowledge(self.a, item)
        for n, version in aup_store.required_points(self.org).items():
            acknowledge(self.a, aup_store.point_item(n), version)
        p = learner_progress.summary(self.a, self.org)
        self.assertEqual((p["percent"], p["pending"], p["complete"]), (100, 0, True))

    def test_the_text_bar_and_line(self):
        from . import learner_progress

        self.assertEqual(learner_progress.bar(0), "░" * 10)
        self.assertEqual(learner_progress.bar(100), "█" * 10)
        self.assertEqual(learner_progress.bar(50), "█" * 5 + "░" * 5)
        self.assertEqual(learner_progress.line({"done": 7, "total": 9, "pending": 2, "percent": 78}),
                         "7 of 9 cards acknowledged · 2 pending · 78%")
        self.assertEqual(learner_progress.line({"done": 9, "total": 9, "pending": 0, "percent": 100}),
                         "9 of 9 cards acknowledged · 100%")

    def test_an_accepted_card_in_the_teams_chat_shows_the_bar(self):
        self.begin(self.a)
        out = self.press(self.a, "onboard", item="traffic_light")
        body = out["value"]["body"]
        bar = [b for b in body if b["type"] == "ColumnSet"][0]
        self.assertEqual([c["width"] for c in bar["columns"]], [20, 80])  # 1 of 5
        self.assertIn("Your progress: 1 of 5 cards acknowledged · 4 pending · 20%", json.dumps(body, ensure_ascii=False))

    def test_the_bar_has_no_empty_column_at_the_ends(self):
        for pct, widths in ((0, [100]), (100, [100])):
            cols = teams_bot.progress_elements({"done": 0, "total": 5, "pending": 5, "percent": pct})[0]["columns"]
            self.assertEqual([c["width"] for c in cols], widths)

    def test_a_refused_press_shows_no_bar(self):
        self.press(self.a, "start")
        stale = self.press(self.a, "agree", n=sorted(aup_store.required_points(self.org))[0], version="P0-old")
        self.assertNotIn("ColumnSet", json.dumps(stale))

    def test_the_teams_page_shows_the_bar(self):
        from .teams_portal import COOKIE, _session_token

        self.begin(self.a)
        self.press(self.a, "onboard", item="traffic_light")
        client = APIClient()
        client.cookies[COOKIE] = _session_token(self.a)
        resp = client.get("/api/teams/app/me/")
        self.assertContains(resp, 'id="my-progress"')
        self.assertContains(resp, "20%")
        self.assertContains(resp, "1 of 5 cards acknowledged · 4 pending")

    def test_the_slack_home_tab_shows_the_bar_once_the_programme_started(self):
        from . import admin_home

        text = json.dumps(admin_home.employee_home_blocks(self.a, self.org), ensure_ascii=False)
        self.assertIn("0 of 5 cards acknowledged · 5 pending · 0%", text)
        self.assertIn("░░░░░░░░░░", text)
        admin_setup.update(self.org, flow_started="")
        self.org.refresh_from_db()
        self.assertNotIn("cards acknowledged", json.dumps(admin_home.employee_home_blocks(self.a, self.org),
                                                          ensure_ascii=False))


@override_settings(POLICY_QUESTION_SET="classic")  # classic wording
class CardRecordTests(_BotCase):
    """What an admin sees per person (Team progress, export) and what a learner can look up again."""

    def setUp(self):
        super().setUp()
        self.start_programme()
        self.licence(self.a)
        self.paw = [{"id": "who-it-covers", "title": "Who this policy covers"},
                    {"id": "never-ai", "title": "Never paste into AI"}, {"id": "no-systems", "title": "Not allowed"}]
        p = patch("api.policy_awareness.approved", side_effect=lambda org: self.paw)
        p.start()
        self.addCleanup(p.stop)

    def licence(self, user):
        user.licence_issued, user.licence_number = True, "AIDL-0001-0001"
        user.licence_issued_at = timezone.now()
        user.save()

    def sent(self, user, no, acked=False):
        return PackageDelivery.objects.create(
            organization_id=str(self.org.pk), user_id=str(user.pk), package="basic", card_no=no, post_order=int(no),
            post_at=timezone.now(), status="sent", acked_at=timezone.now() if acked else None)

    def ack_paw(self, user, card_id):
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(user.pk),
                                       item=f"paw_{card_id}", version="v1")

    def test_counts_ai_policy_and_awareness_cards_per_person(self):
        from .learner_progress import team_counts
        from .licensing import acknowledge

        for card in ("who-it-covers", "never-ai"):
            self.ack_paw(self.a, card)
        self.sent(self.a, "001", acked=True)
        self.sent(self.a, "002")
        self.sent(self.b, "001", acked=True)  # someone else's
        c = team_counts(self.org, [self.a, self.b])
        self.assertEqual(c[str(self.a.pk)], {"ai_done": 2, "ai_total": 3, "aw_done": 1, "aw_received": 2})
        # b has no licence yet: the AI-policy cards only go out after the licence
        self.assertEqual(c[str(self.b.pk)], {"ai_done": 0, "ai_total": 0, "aw_done": 1, "aw_received": 1})

    def test_an_acknowledgement_of_a_card_that_is_no_longer_approved_is_not_counted(self):
        from .learner_progress import team_counts
        from .licensing import acknowledge

        self.ack_paw(self.a, "retired-card")
        self.assertEqual(team_counts(self.org, [self.a])[str(self.a.pk)]["ai_done"], 0)

    def test_the_export_has_per_person_card_columns_and_no_misleading_total(self):
        from .licensing import acknowledge
        from .slack_cards import COVERAGE_COLUMNS, coverage_csv, coverage_data

        self.ack_paw(self.a, "never-ai")
        self.sent(self.a, "001", acked=True)
        self.sent(self.a, "002")
        self.assertNotIn("cards_received", COVERAGE_COLUMNS)
        rows = {r["name"]: r for r in coverage_data(self.org)["rows"]}
        a, b = rows["Ravi Member"], rows["Bina Member"]
        self.assertEqual((a["ai_policy_cards_acknowledged"], a["ai_policy_cards_sent"],
                          a["awareness_cards_acknowledged"], a["awareness_cards_received"]), (1, 3, 1, 2))
        self.assertEqual((b["ai_policy_cards_sent"], b["awareness_cards_received"]), (0, 0))
        text = coverage_csv(list(rows.values()))
        self.assertIn("ai_policy_cards_acknowledged,ai_policy_cards_sent,awareness_cards_acknowledged,"
                      "awareness_cards_received", text.splitlines()[0])
        self.assertEqual(coverage_data(self.org)["cards_sent"], 5)  # 3 AI-policy + 2 awareness, for Ravi

    def test_the_progress_page_shows_the_ai_policy_cards(self):
        from .licensing import acknowledge
        from .teams_portal import COOKIE, _session_token

        self.ack_paw(self.a, "who-it-covers")
        client = APIClient()
        client.cookies[COOKIE] = _session_token(self.admin)
        resp = client.get("/api/teams/app/admin/progress/")
        self.assertContains(resp, "1 of 3 AI-policy cards")

    def test_history_lists_what_the_person_finished_with_a_picture_newest_first(self):
        from . import learner_progress
        from .licensing import acknowledge
        from .policy_cards import SHORT

        points = aup_store.required_points(self.org)
        n, stale = sorted(points)[:2]
        acknowledge(self.a, "traffic_light")
        acknowledge(self.a, "highway_code")
        acknowledge(self.a, aup_store.point_item(n), points[n])
        acknowledge(self.a, aup_store.point_item(stale), "old-version")  # not the version in force: not listed
        self.ack_paw(self.a, "never-ai")
        self.sent(self.a, "001", acked=True)
        self.sent(self.a, "002")  # sent but not done: not listed
        with patch("api.card_ack.card_title", side_effect=lambda no: f"Card {no}"),                 patch("api.policy_awareness.by_id", side_effect=lambda i: next((c for c in self.paw if c["id"] == i), None)):
            rows = learner_progress.history(self.a, self.org)
        self.assertEqual(sorted(r["title"] for r in rows),
                         sorted(["Traffic Light Check", "The Highway Code", f"Policy card: {SHORT.get(n, '')}",
                                 "AI awareness: Never paste into AI", "Card 001"]))
        self.assertTrue(all(r["image"] for r in rows))
        self.assertEqual([r["at"] for r in rows], sorted((r["at"] for r in rows), reverse=True))
        self.assertEqual(learner_progress.history(self.b, self.org), [])

    def test_the_teams_page_lists_finished_cards_and_nothing_to_press(self):
        from .licensing import acknowledge
        from .teams_portal import COOKIE, _session_token

        self.begin(self.a)
        acknowledge(self.a, "traffic_light")
        client = APIClient()
        client.cookies[COOKIE] = _session_token(self.a)
        resp = client.get("/api/teams/app/me/")
        self.assertContains(resp, 'id="my-cards"')
        self.assertContains(resp, "Cards you've done (1)")
        self.assertContains(resp, "Traffic Light Check")
        body = resp.content.decode()
        self.assertNotIn('name="action" value="traffic_light"', body[body.index('id="my-cards"'):])


class AdminCenterNoticeTests(_BotCase):
    def test_coverage_lists_who_has_the_bot_and_who_does_not(self):
        self.chat(self.a)
        cov = teams_bot.coverage(self.org)
        self.assertEqual(cov["with"], ["Ravi Member"])
        self.assertEqual(cov["without"], ["Bina Member"])
        self.assertEqual(cov["total"], 2)  # the admin is not a learner

    def test_a_removed_bot_counts_as_not_having_it(self):
        self.chat(self.a)
        teams_bot.forget(self.a)
        self.assertEqual(teams_bot.coverage(self.org)["without"], ["Ravi Member", "Bina Member"])

    def test_nothing_to_show_when_the_bot_is_off_or_the_company_is_not_allowed(self):
        with override_settings(TEAMS_BOT_ENABLED=False):
            self.assertIsNone(teams_bot.coverage(self.org))
        with override_settings(TEAMS_BOT_ALLOWED_TENANTS=["other-tenant"]):
            self.assertIsNone(teams_bot.coverage(self.org))

    def test_the_admin_center_shows_the_notice(self):
        from .teams_portal import COOKIE, _session_token

        self.start_programme()
        self.chat(self.a)
        client = APIClient()
        client.cookies[COOKIE] = _session_token(self.admin)
        resp = client.get("/api/teams/app/admin/")
        self.assertContains(resp, "Private cards")
        self.assertContains(resp, "1</b> of 2 people have the AIDL bot")
        self.assertContains(resp, "Ravi Member")
        self.assertContains(resp, "Still get their cards in the channel: Bina Member")
        with override_settings(TEAMS_BOT_ENABLED=False):
            resp = client.get("/api/teams/app/admin/")
        self.assertNotContains(resp, "Private cards")


class DevPackageTests(TestCase):
    def test_the_dev_package_has_the_bot_in_personal_chats_only_and_production_has_none(self):
        import zipfile
        from pathlib import Path

        from django.conf import settings

        teams = Path(settings.BASE_DIR) / "teams"
        dev = json.loads((teams / "dev-bot" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([b["scopes"] for b in dev["bots"]], [["personal"]])
        self.assertFalse(dev["bots"][0]["isNotificationOnly"])
        self.assertNotIn("configurableTabs", dev)
        prod = json.loads((teams / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("bots", prod)
        self.assertNotEqual(dev["id"], prod["id"])  # a separate test app: the real one is untouched
        packed = zipfile.ZipFile(teams / "dev-bot" / "aidl-dev-bot-package.zip")
        self.assertEqual(json.loads(packed.read("manifest.json")), dev)
        self.assertEqual(sorted(packed.namelist()), ["color.png", "manifest.json", "outline.png"])
