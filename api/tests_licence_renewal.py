"""Tests for the 3-month licence renewal cycle."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from .licence_renewal import (
    expire_unrenewed,
    members_expired,
    members_needing_renewal,
    needs_renewal,
    process_renewals,
    renew_licence,
    start_renewal,
)
from .licensing import acknowledge, issue_licence_if_ready
from .models import Acknowledgement, AIDLUser, Organization


def _org(plan="basic"):
    return Organization.objects.create(name="TestCo", slug=f"testco-{timezone.now().timestamp()}", plan=plan)


def _member(org, **kw):
    defaults = {
        "email": f"user-{timezone.now().timestamp()}@test.com",
        "microsoft_id": f"slack:T1:{timezone.now().timestamp()}",
        "organization_id": str(org.pk),
        "role": AIDLUser.Role.LEARNER,
        "is_active": True,
    }
    defaults.update(kw)
    return AIDLUser.objects.create(**defaults)


def _issue_licence(member, org, days_until_expiry=90):
    now = timezone.now()
    member.licence_issued = True
    member.licence_number = "AIDL-0001-0001"
    member.licence_issued_at = now - timedelta(days=90 - days_until_expiry)
    member.licence_expires_at = now + timedelta(days=days_until_expiry)
    member.aup_signed = True
    member.aup_signed_at = now - timedelta(days=30)
    member.save()


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class RenewalDetectionTests(TestCase):

    def test_needs_renewal_within_window(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=5)
        self.assertTrue(needs_renewal(m, org))

    def test_no_renewal_outside_window(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=30)
        self.assertFalse(needs_renewal(m, org))

    def test_no_renewal_on_trial(self):
        org = _org(plan="trial")
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=3)
        self.assertFalse(needs_renewal(m, org))

    def test_no_renewal_without_licence(self):
        org = _org()
        m = _member(org)
        self.assertFalse(needs_renewal(m, org))

    def test_no_renewal_if_left(self):
        org = _org()
        m = _member(org, slack_left_at=timezone.now())
        _issue_licence(m, org, days_until_expiry=3)
        self.assertFalse(needs_renewal(m, org))


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class StartRenewalTests(TestCase):

    def test_start_clears_acks(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=5)
        Acknowledgement.objects.create(organization_id=str(org.pk), user_id=str(m.pk), item="aup_1", version="P1-ABC")
        Acknowledgement.objects.create(organization_id=str(org.pk), user_id=str(m.pk), item="aup_2", version="P2-DEF")
        Acknowledgement.objects.create(organization_id=str(org.pk), user_id=str(m.pk), item="highway_code", version="v1")

        self.assertTrue(start_renewal(m, org))
        m.refresh_from_db()
        self.assertFalse(m.aup_signed)
        self.assertEqual(Acknowledgement.objects.filter(user_id=str(m.pk), item__startswith="aup_").count(), 0)
        self.assertEqual(Acknowledgement.objects.filter(user_id=str(m.pk), item="highway_code").count(), 1)

    def test_start_refused_outside_window(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=30)
        self.assertFalse(start_renewal(m, org))


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False, ORG_LICENCE_DAYS=90)
class RenewLicenceTests(TestCase):

    def test_renew_extends_expiry(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=5)
        old_issued = m.licence_issued_at

        self.assertTrue(renew_licence(m, org))
        m.refresh_from_db()
        self.assertIsNotNone(m.licence_renewed_at)
        self.assertAlmostEqual(m.licence_issued_at.timestamp(), old_issued.timestamp(), delta=1)
        days_until = (m.licence_expires_at - timezone.now()).days
        self.assertGreaterEqual(days_until, 88)
        self.assertLessEqual(days_until, 90)

    def test_renew_keeps_licence_number(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=5)
        old_number = m.licence_number

        renew_licence(m, org)
        m.refresh_from_db()
        self.assertEqual(m.licence_number, old_number)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class MembersQueryTests(TestCase):

    def test_members_needing_renewal(self):
        org = _org()
        m1 = _member(org)
        _issue_licence(m1, org, days_until_expiry=5)
        m2 = _member(org)
        _issue_licence(m2, org, days_until_expiry=30)

        result = members_needing_renewal(org)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].pk, m1.pk)

    def test_members_expired(self):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=-1)

        result = members_expired(org)
        self.assertEqual(len(result), 1)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class ProcessRenewalsTests(TestCase):

    @patch("api.licence_renewal.send_renewal_reminders", return_value=0)
    def test_process_starts_renewal(self, _mock):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=5)

        result = process_renewals(org)
        self.assertEqual(result["started"], 1)

        m.refresh_from_db()
        self.assertFalse(m.aup_signed)

    @patch("api.licence_renewal.send_renewal_reminders", return_value=0)
    def test_process_counts_expired(self, _mock):
        org = _org()
        m = _member(org)
        _issue_licence(m, org, days_until_expiry=-1)
        m.aup_signed = False
        m.save(update_fields=["aup_signed"])

        result = process_renewals(org)
        self.assertEqual(result["expired"], 1)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False, ORG_LICENCE_DAYS=90)
class LicenceValidityTests(TestCase):

    def test_paid_plan_issues_90_day_licence(self):
        from . import trial
        org = _org()
        now = timezone.now()
        until = trial.licence_valid_until(org, now)
        self.assertIsNotNone(until)
        days = (until - now).days
        self.assertEqual(days, 90)

    def test_individual_gets_365_days(self):
        from . import trial
        now = timezone.now()
        until = trial.licence_valid_until(None, now)
        self.assertIsNotNone(until)
        days = (until - now).days
        self.assertEqual(days, 365)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False,
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RenewalReminderTests(TestCase):
    """Reminders go out on the member's own platform, twice per 3-month cycle."""

    def _due(self, days, **kw):
        org = _org()
        member = _member(org, **kw)
        _issue_licence(member, org, days_until_expiry=days)
        return org, member

    def test_gmail_member_gets_an_email(self):
        from django.core import mail

        from .licence_renewal import send_renewal_reminders

        org, member = self._due(6, microsoft_id="gworkspace:123", email="sam@acme.test")
        self.assertEqual(send_renewal_reminders(org), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["sam@acme.test"])
        self.assertIn("Renew your AI Driving Licence", mail.outbox[0].subject)

    @patch("integrations.google_classroom.learners.post_renewal_reminder", return_value=True)
    def test_classroom_student_gets_a_post(self, post):
        from .licence_renewal import send_renewal_reminders

        org, member = self._due(6, microsoft_id="google:456")
        self.assertEqual(send_renewal_reminders(org), 1)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[1].pk, member.pk)

    @patch("api.licence_renewal._send_reminder", return_value=True)
    def test_second_reminder_after_renewal_started(self, send):
        from .licence_renewal import send_renewal_reminders

        org, member = self._due(6)
        process_renewals(org)  # first reminder, then the policy cards go out again
        member.refresh_from_db()
        self.assertFalse(member.aup_signed)
        member.licence_expires_at = timezone.now() + timedelta(days=2, hours=1)
        member.save()
        self.assertEqual(send_renewal_reminders(org), 1)
        self.assertEqual(send_renewal_reminders(org), 0)  # only once
        self.assertEqual(send.call_count, 2)

    @patch("api.licence_renewal._send_reminder", return_value=True)
    def test_next_cycle_reminds_again(self, send):
        from .licence_renewal import send_renewal_reminders

        org, member = self._due(6)
        self.assertEqual(send_renewal_reminders(org), 1)
        member.licence_expires_at = timezone.now() + timedelta(days=6, hours=1)  # renewed, 3 months later
        member.save()
        self.assertEqual(send_renewal_reminders(org), 1)

    @patch("api.licence_renewal._send_reminder", return_value=True)
    def test_expired_licence_not_reminded(self, send):
        from .licence_renewal import send_renewal_reminders

        org, member = self._due(-1)
        self.assertEqual(send_renewal_reminders(org), 0)
        send.assert_not_called()
