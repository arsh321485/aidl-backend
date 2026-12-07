"""The dev Slack app manifest (slack/dev-app/manifest.json) must ask for what the code needs, and send events and
buttons to the Render dev backend only: never to production."""
import json
import os
from pathlib import Path
from unittest import skipIf

from django.conf import settings
from django.test import SimpleTestCase

MANIFEST = Path(settings.BASE_DIR) / "slack" / "dev-app" / "manifest.json"
DEV = "https://aidl-backend.onrender.com"


class DevSlackAppManifestTests(SimpleTestCase):
    def setUp(self):
        self.m = json.loads(MANIFEST.read_text(encoding="utf-8"))

    @skipIf(os.getenv("SLACK_BOT_SCOPES"), "scopes are overridden by the environment")
    def test_bot_scopes_match_what_the_code_asks_for(self):
        self.assertEqual(set(self.m["oauth_config"]["scopes"]["bot"]), set(settings.SLACK_BOT_SCOPES.split(",")))

    def test_sign_in_scopes_match(self):
        self.assertEqual(set(self.m["oauth_config"]["scopes"]["user"]), set(settings.SLACK_SCOPES.split(",")))

    def test_the_events_the_code_handles_are_subscribed(self):
        self.assertEqual(set(self.m["settings"]["event_subscriptions"]["bot_events"]),
                         {"app_home_opened", "member_joined_channel", "member_left_channel"})

    def test_everything_points_at_the_dev_backend_and_nothing_at_production(self):
        s = self.m["settings"]
        urls = [s["event_subscriptions"]["request_url"], s["interactivity"]["request_url"],
                s["interactivity"]["message_menu_options_url"], *self.m["oauth_config"]["redirect_urls"]]
        self.assertTrue(all(u.startswith(DEV + "/api/") for u in urls), urls)
        self.assertNotIn("aidrivinglicence.ai", json.dumps(self.m))
        self.assertEqual(s["event_subscriptions"]["request_url"], DEV + "/api/slack/events/")
        self.assertEqual(s["interactivity"]["request_url"], DEV + "/api/slack/interactions/")
        self.assertEqual(self.m["oauth_config"]["redirect_urls"], [DEV + "/api/auth/slack/callback/"])

    def test_the_routes_exist(self):
        from django.urls import resolve

        for path in ("/api/slack/events/", "/api/slack/interactions/", "/api/auth/slack/callback/"):
            self.assertTrue(resolve(path))

    def test_it_is_clearly_the_dev_app(self):
        self.assertIn("dev", self.m["display_information"]["name"].lower())
        self.assertTrue(self.m["settings"]["interactivity"]["is_enabled"])
        self.assertTrue(self.m["features"]["app_home"]["home_tab_enabled"])
