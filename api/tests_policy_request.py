"""The website's "Build my AI policy" form: POST /api/policy-request/."""
from io import StringIO

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings

from .models import PolicyRequest

FORM = {"name": "Priya Nair", "email": " Priya@Acme.example ", "role": "CEO / founder", "company": "Acme Ltd",
        "country": "India", "employees": "Under 50", "needs": ["A new AI policy", "AIDL licences for our employees"],
        "source": "companies-page"}


@override_settings(POLICY_REQUEST_NOTIFY_EMAIL="info@aidrivinglicence.ai",
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PolicyRequestTests(TestCase):
    def post(self, body):
        return self.client.post("/api/policy-request/", body, content_type="application/json")

    def test_saved_and_emailed_to_the_team_who_can_reply_to_the_person(self):
        resp = self.post(FORM)
        self.assertEqual((resp.status_code, resp.json()), (200, {"ok": True}))
        row = PolicyRequest.objects.get()
        self.assertEqual((row.name, row.email, row.company, row.country, row.employees),
                         ("Priya Nair", "priya@acme.example", "Acme Ltd", "India", "Under 50"))
        self.assertEqual(row.needs.split("\n"), ["A new AI policy", "AIDL licences for our employees"])
        self.assertFalse(row.handled)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["info@aidrivinglicence.ai"])
        self.assertEqual(msg.reply_to, ["priya@acme.example"])
        self.assertIn("Acme Ltd", msg.subject)
        for text in ("Priya Nair", "priya@acme.example", "CEO / founder", "India", "Under 50", "A new AI policy"):
            self.assertIn(text, msg.body)

    def test_the_same_person_twice_in_a_row_is_kept_once(self):
        self.post(FORM)
        self.assertEqual(self.post(FORM).json(), {"ok": True})   # still ok: no hint of what was kept
        self.assertEqual(PolicyRequest.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_missing_name_company_or_bad_email_is_refused_with_a_message(self):
        for body, field in (({**FORM, "name": " "}, "name"), ({**FORM, "company": ""}, "company"),
                            ({**FORM, "email": "nope"}, "email")):
            resp = self.post(body)
            self.assertEqual(resp.status_code, 400, field)
            self.assertIn(field, resp.json())
            self.assertTrue(resp.json()["detail"])               # the website shows `detail`
        self.assertEqual(PolicyRequest.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_line_breaks_cannot_forge_email_headers_and_long_text_is_cut(self):
        self.post({**FORM, "company": "Acme\r\nBcc: spy@evil.example " + "x" * 500, "needs": "not a list"})
        row = PolicyRequest.objects.get()
        self.assertNotIn("\n", row.company)
        self.assertLessEqual(len(row.company), 160)
        self.assertEqual(row.needs, "")
        self.assertNotIn("\n", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].bcc, [])

    def test_only_a_json_object_is_accepted(self):
        self.assertEqual(self.post([1, 2]).status_code, 400)

    @override_settings(POLICY_REQUEST_NOTIFY_EMAIL="", BILLING_SALES_EMAIL="")
    def test_saved_even_when_no_address_is_set(self):
        self.assertEqual(self.post(FORM).status_code, 200)
        self.assertEqual(PolicyRequest.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False)
    def test_the_website_may_call_it(self):
        resp = self.client.options("/api/policy-request/", HTTP_ORIGIN="https://www.aidrivinglicence.ai",
                                   HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
        self.assertEqual(resp.get("Access-Control-Allow-Origin"), "https://www.aidrivinglicence.ai")

    def test_export_csv(self):
        self.post(FORM)
        out = StringIO()
        call_command("export_policy_requests", stdout=out)
        self.assertIn("priya@acme.example", out.getvalue())
        self.assertIn("A new AI policy; AIDL licences for our employees", out.getvalue())
