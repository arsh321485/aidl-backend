"""Tests for the organization deletion system."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from .models import (
    AIDLUser, Acknowledgement, AppRequest, CardApproval, CardImage,
    DeletionRequest, Invitation, NuggetDelivery, Organization,
    PackageDelivery, PolicyVersion, TeamsPost,
)
from .org_deletion import (
    cancel_deletion, days_left, execute_deletion, pending_request,
    process_pending, request_deletion, GRACE_DAYS,
)


def _org(**kw):
    defaults = {"name": "TestCo", "slug": f"testco-{timezone.now().timestamp()}", "plan": "basic"}
    defaults.update(kw)
    return Organization.objects.create(**defaults)


def _user(org, role=AIDLUser.Role.ADMIN, **kw):
    defaults = {
        "email": f"user-{timezone.now().timestamp()}@test.com",
        "microsoft_id": f"local:{timezone.now().timestamp()}",
        "organization_id": str(org.pk),
        "role": role,
        "is_active": True,
    }
    defaults.update(kw)
    return AIDLUser.objects.create(**defaults)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class RequestDeletionTests(TestCase):

    def test_creates_pending_request(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin, "No longer needed")
        self.assertEqual(req.status, DeletionRequest.Status.PENDING)
        self.assertEqual(req.organization_id, str(org.pk))
        self.assertEqual(req.organization_name, "TestCo")
        self.assertEqual(req.reason, "No longer needed")
        self.assertAlmostEqual(
            req.scheduled_at.timestamp(),
            (timezone.now() + timedelta(days=GRACE_DAYS)).timestamp(),
            delta=5,
        )

    def test_idempotent(self):
        org = _org()
        admin = _user(org)
        req1 = request_deletion(org, admin)
        req2 = request_deletion(org, admin)
        self.assertEqual(req1.pk, req2.pk)
        self.assertEqual(DeletionRequest.objects.filter(organization_id=str(org.pk)).count(), 1)

    def test_pending_request_returns_active(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        self.assertIsNotNone(pending_request(org))

    def test_pending_request_none_when_no_request(self):
        org = _org()
        self.assertIsNone(pending_request(org))


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class CancelDeletionTests(TestCase):

    def test_cancel_sets_status(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        req = cancel_deletion(org, admin)
        self.assertEqual(req.status, DeletionRequest.Status.CANCELLED)
        self.assertIsNotNone(req.cancelled_at)
        self.assertEqual(req.cancelled_by_id, str(admin.pk))

    def test_cancel_clears_pending(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        cancel_deletion(org, admin)
        self.assertIsNone(pending_request(org))

    def test_cancel_returns_none_when_no_request(self):
        org = _org()
        admin = _user(org)
        self.assertIsNone(cancel_deletion(org, admin))

    def test_can_request_again_after_cancel(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        cancel_deletion(org, admin)
        req = request_deletion(org, admin)
        self.assertEqual(req.status, DeletionRequest.Status.PENDING)
        self.assertEqual(
            DeletionRequest.objects.filter(
                organization_id=str(org.pk), status=DeletionRequest.Status.PENDING
            ).count(), 1,
        )


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class DaysLeftTests(TestCase):

    def test_days_left_30(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin)
        self.assertIn(days_left(req), [29, 30])

    def test_days_left_zero_when_cancelled(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin)
        cancel_deletion(org, admin)
        req.refresh_from_db()
        self.assertEqual(days_left(req), 0)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class ExecuteDeletionTests(TestCase):

    def test_deletes_org_and_members(self):
        org = _org()
        admin = _user(org)
        learner = _user(org, role=AIDLUser.Role.LEARNER)
        req = request_deletion(org, admin)
        result = execute_deletion(req)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(Organization.objects.filter(pk=org.pk).exists())
        self.assertFalse(AIDLUser.objects.filter(pk=admin.pk).exists())
        self.assertFalse(AIDLUser.objects.filter(pk=learner.pk).exists())

    def test_deletes_related_data(self):
        org = _org()
        admin = _user(org)
        org_id = str(org.pk)
        Acknowledgement.objects.create(organization_id=org_id, user_id=str(admin.pk), item="highway_code", version="1")
        CardApproval.objects.create(organization_id=org_id, card_key="traffic_light", status="approved")
        AppRequest.objects.create(organization_id=org_id, name="TestApp", name_key="testapp")
        req = request_deletion(org, admin)
        execute_deletion(req)
        self.assertEqual(Acknowledgement.objects.filter(organization_id=org_id).count(), 0)
        self.assertEqual(CardApproval.objects.filter(organization_id=org_id).count(), 0)
        self.assertEqual(AppRequest.objects.filter(organization_id=org_id).count(), 0)

    def test_voids_licences_before_delete(self):
        org = _org()
        admin = _user(org)
        learner = _user(org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-0001-0001")
        req = request_deletion(org, admin)
        result = execute_deletion(req)
        self.assertEqual(result["voided"], 1)

    def test_marks_completed(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin)
        execute_deletion(req)
        req.refresh_from_db()
        self.assertEqual(req.status, DeletionRequest.Status.COMPLETED)
        self.assertIsNotNone(req.completed_at)
        self.assertTrue(len(req.log) > 0)

    def test_handles_already_deleted_org(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin)
        org.delete()
        result = execute_deletion(req)
        self.assertEqual(result["status"], "already_gone")


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class ProcessPendingTests(TestCase):

    def test_processes_overdue_requests(self):
        org = _org()
        admin = _user(org)
        req = request_deletion(org, admin)
        req.scheduled_at = timezone.now() - timedelta(hours=1)
        req.save(update_fields=["scheduled_at"])
        results = process_pending()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "completed")

    def test_skips_future_requests(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        results = process_pending()
        self.assertEqual(len(results), 0)

    def test_skips_cancelled_requests(self):
        org = _org()
        admin = _user(org)
        request_deletion(org, admin)
        req = DeletionRequest.objects.get(organization_id=str(org.pk))
        req.scheduled_at = timezone.now() - timedelta(hours=1)
        req.save(update_fields=["scheduled_at"])
        cancel_deletion(org, admin)
        results = process_pending()
        self.assertEqual(len(results), 0)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class DeletionRequestStatusTests(TestCase):

    def test_other_org_not_affected(self):
        org1 = _org(slug=f"org1-{timezone.now().timestamp()}")
        org2 = _org(slug=f"org2-{timezone.now().timestamp()}")
        admin1 = _user(org1)
        admin2 = _user(org2)
        _user(org2, role=AIDLUser.Role.LEARNER)
        request_deletion(org1, admin1)
        req = DeletionRequest.objects.get(organization_id=str(org1.pk))
        req.scheduled_at = timezone.now() - timedelta(hours=1)
        req.save(update_fields=["scheduled_at"])
        process_pending()
        self.assertFalse(Organization.objects.filter(pk=org1.pk).exists())
        self.assertTrue(Organization.objects.filter(pk=org2.pk).exists())
        self.assertEqual(AIDLUser.objects.filter(organization_id=str(org2.pk)).count(), 2)
