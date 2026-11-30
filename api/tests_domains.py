"""The website's production addresses may call the API (CORS), whatever CORS_ALLOWED_ORIGINS says."""
from django.conf import settings
from django.test import TestCase, override_settings


@override_settings(CORS_ALLOW_ALL_ORIGINS=False)
class SiteOriginTests(TestCase):
    def _preflight(self, origin):
        return self.client.options("/api/auth/signin/", HTTP_ORIGIN=origin,
                                   HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")

    def test_new_and_old_site_addresses_are_allowed(self):
        for origin in ("https://www.aidrivinglicence.ai", "https://aidrivinglicence.ai",
                       "https://aidl-frontend-8owk.vercel.app"):
            self.assertIn(origin, settings.CORS_ALLOWED_ORIGINS)
            self.assertEqual(self._preflight(origin).get("Access-Control-Allow-Origin"), origin)

    def test_other_sites_are_not(self):
        self.assertIsNone(self._preflight("https://evil.example").get("Access-Control-Allow-Origin"))
