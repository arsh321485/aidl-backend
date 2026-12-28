"""Organization deletion — request, cancel and execute the removal of AIDL
from an organization.

Flow:
  1. Master admin clicks "Remove AIDL" → request_deletion() creates a
     DeletionRequest scheduled 30 days out.
  2. During the 30 days the admin can cancel → cancel_deletion().
  3. The daily job calls process_pending() which finds overdue requests
     and runs execute_deletion() for each.

execute_deletion():
  - Cancels all scheduled Slack messages for the org.
  - Revokes the Slack bot token (apps.uninstall).
  - Voids every issued licence (number kept, image shows "no longer valid").
  - Cancels Stripe subscription if any.
  - Deletes: Organization, AIDLUser, Acknowledgement, CardApproval,
    CardImage (org's), AppRequest, PackageDelivery, NuggetDelivery,
    AupUpload, PolicyVersion, CardRequest, CardCustomRequest,
    Invitation, ProblemReport, TeamsPost, TeamsBotConversation,
    TeamsBotMessage. (Edition, programme settings, jobs, departments, shifts
    and quick checks are fields of the organization and its people.)
  - The DeletionRequest row itself is kept (audit trail).
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from .models import (
    AIDLUser, Acknowledgement, AppRequest, AupUpload, CardApproval,
    CardCustomRequest, CardImage, CardRequest, DeletionRequest, Invitation,
    NuggetDelivery, Organization, PackageDelivery, PolicyVersion, ProblemReport,
    TeamsBotConversation, TeamsBotMessage, TeamsPost,
)

logger = logging.getLogger(__name__)

GRACE_DAYS = 30


def pending_request(org: Organization) -> DeletionRequest | None:
    return DeletionRequest.objects.filter(
        organization_id=str(org.pk), status=DeletionRequest.Status.PENDING,
    ).first()


def request_deletion(org: Organization, user: AIDLUser, reason: str = "") -> DeletionRequest:
    existing = pending_request(org)
    if existing:
        return existing
    return DeletionRequest.objects.create(
        organization_id=str(org.pk),
        organization_name=org.name,
        requested_by_id=str(user.pk),
        requested_by_email=user.email,
        reason=reason,
        scheduled_at=timezone.now() + timedelta(days=GRACE_DAYS),
    )


def cancel_deletion(org: Organization, user: AIDLUser) -> DeletionRequest | None:
    req = pending_request(org)
    if req is None:
        return None
    req.status = DeletionRequest.Status.CANCELLED
    req.cancelled_at = timezone.now()
    req.cancelled_by_id = str(user.pk)
    req.save(update_fields=["status", "cancelled_at", "cancelled_by_id"])
    return req


def days_left(req: DeletionRequest) -> int:
    if req.status != DeletionRequest.Status.PENDING:
        return 0
    delta = req.scheduled_at - timezone.now()
    return max(0, delta.days)


def execute_deletion(req: DeletionRequest) -> dict:
    org_id = req.organization_id
    org = Organization.objects.filter(pk=org_id, is_active=True).first()
    log_lines: list[str] = []

    if org is None:
        log_lines.append("Organization already deleted or inactive.")
        req.status = DeletionRequest.Status.COMPLETED
        req.completed_at = timezone.now()
        req.log = "\n".join(log_lines)
        req.save(update_fields=["status", "completed_at", "log"])
        return {"status": "already_gone"}

    # 1. Cancel scheduled Slack messages
    _cancel_scheduled_messages(org, log_lines)

    # 2. Revoke Slack bot token
    _revoke_slack_token(org, log_lines)

    # 3. Cancel Stripe subscription
    _cancel_stripe(org, log_lines)

    # 4. Void all licences (keep numbers so shared links show "no longer valid")
    voided = _void_licences(org_id, log_lines)

    # 5. Delete all org data
    counts = _delete_org_data(org_id, log_lines)

    # 6. Delete the organization itself
    org_name = org.name
    org.delete()
    log_lines.append(f"Deleted organization: {org_name}")

    # 7. Mark request as completed
    req.status = DeletionRequest.Status.COMPLETED
    req.completed_at = timezone.now()
    req.log = "\n".join(log_lines)
    req.save(update_fields=["status", "completed_at", "log"])

    return {"status": "completed", "org": org_name, "voided": voided, "deleted": counts}


def _cancel_scheduled_messages(org: Organization, log: list[str]) -> None:
    from . import slack_client as sc

    token = sc.bot_token(org)
    if not token:
        log.append("No Slack bot token — skipping scheduled message cancellation.")
        return
    rows = PackageDelivery.objects.filter(
        organization_id=str(org.pk),
        status=PackageDelivery.Status.SCHEDULED,
    ).exclude(scheduled_message_id="")
    cancelled = 0
    for row in rows:
        try:
            sc.slack_api("chat.deleteScheduledMessage", token, json={
                "channel": row.slack_channel_id,
                "scheduled_message_id": row.scheduled_message_id,
            })
            cancelled += 1
        except Exception:
            pass
        row.status = PackageDelivery.Status.CANCELLED
        row.save(update_fields=["status"])
    log.append(f"Cancelled {cancelled} scheduled Slack messages.")


def _revoke_slack_token(org: Organization, log: list[str]) -> None:
    from . import slack_client as sc

    token = sc.bot_token(org)
    if not token:
        log.append("No Slack bot token to revoke.")
        return
    try:
        sc.slack_api("apps.uninstall", token, json={
            "client_id": settings.SLACK_CLIENT_ID,
            "client_secret": settings.SLACK_CLIENT_SECRET,
        })
        log.append("Revoked Slack bot token (apps.uninstall).")
    except Exception as exc:
        log.append(f"Slack token revocation failed: {exc}")


def _cancel_stripe(org: Organization, log: list[str]) -> None:
    billing_raw = org.billing
    if not billing_raw:
        log.append("No billing data — skipping Stripe.")
        return
    try:
        data = json.loads(billing_raw)
    except (json.JSONDecodeError, TypeError):
        log.append("Could not parse billing data.")
        return
    sub_id = (data.get("stripe") or {}).get("subscription", "")
    if not sub_id:
        log.append("No Stripe subscription to cancel.")
        return
    secret = getattr(settings, "STRIPE_SECRET_KEY", "")
    if not secret:
        log.append("STRIPE_SECRET_KEY not set — cannot cancel subscription.")
        return
    import requests as http

    try:
        resp = http.delete(
            f"https://api.stripe.com/v1/subscriptions/{sub_id}",
            auth=(secret, ""),
            timeout=15,
        )
        if resp.status_code in (200, 404):
            log.append(f"Stripe subscription {sub_id} cancelled (HTTP {resp.status_code}).")
        else:
            log.append(f"Stripe cancellation returned HTTP {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        log.append(f"Stripe cancellation failed: {exc}")


def _void_licences(org_id: str, log: list[str]) -> int:
    members = AIDLUser.objects.filter(organization_id=org_id, licence_issued=True)
    count = 0
    for m in members:
        m.licence_issued = False
        m.save(update_fields=["licence_issued", "updated_at"])
        count += 1
    log.append(f"Voided {count} licences.")
    return count


def _delete_org_data(org_id: str, log: list[str]) -> dict:
    counts = {}
    for model, name in [
        (Acknowledgement, "acknowledgements"),
        (CardApproval, "card_approvals"),
        (AppRequest, "app_requests"),
        (PackageDelivery, "package_deliveries"),
        (NuggetDelivery, "nugget_deliveries"),
        (AupUpload, "aup_uploads"),
        (PolicyVersion, "policy_versions"),
        (CardRequest, "card_requests"),
        (CardCustomRequest, "card_custom_requests"),
        (Invitation, "invitations"),
        (ProblemReport, "problem_reports"),
        (TeamsPost, "teams_posts"),
        (TeamsBotConversation, "teams_bot_conversations"),
        (TeamsBotMessage, "teams_bot_messages"),
    ]:
        n, _ = model.objects.filter(organization_id=org_id).delete()
        counts[name] = n

    # CardImage: delete images keyed by this org
    ci_count, _ = CardImage.objects.filter(key__contains=org_id).delete()
    counts["card_images"] = ci_count

    # Users: delete all org members
    u_count, _ = AIDLUser.objects.filter(organization_id=org_id).delete()
    counts["users"] = u_count

    for name, n in counts.items():
        if n:
            log.append(f"Deleted {n} {name}.")
    return counts


def process_pending() -> list[dict]:
    now = timezone.now()
    due = DeletionRequest.objects.filter(
        status=DeletionRequest.Status.PENDING,
        scheduled_at__lte=now,
    )
    results = []
    for req in due:
        logger.info("Executing deletion for %s (org %s)", req.organization_name, req.organization_id)
        try:
            result = execute_deletion(req)
            results.append(result)
        except Exception:
            logger.exception("Deletion failed for org %s", req.organization_id)
            req.log = (req.log or "") + f"\nFailed at {now.isoformat()}: unexpected error"
            req.save(update_fields=["log"])
    return results


def notify_team(req: DeletionRequest) -> None:
    to = getattr(settings, "BILLING_SALES_EMAIL", "")
    if not to:
        return
    subject = f"AIDL removal requested: {req.organization_name}"
    body = (
        f"Organization: {req.organization_name}\n"
        f"Requested by: {req.requested_by_email}\n"
        f"Reason: {req.reason or '(none given)'}\n"
        f"Scheduled deletion: {req.scheduled_at:%Y-%m-%d %H:%M UTC}\n"
        f"Days until deletion: {days_left(req)}\n\n"
        "The admin can cancel this from the AIDL Admin Center before the date above.\n"
        "To cancel manually, change the DeletionRequest status to 'cancelled' in Django Admin."
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [to], fail_silently=True)
    except Exception:
        logger.exception("Failed to email deletion notification")


def notify_cancel(req: DeletionRequest) -> None:
    to = getattr(settings, "BILLING_SALES_EMAIL", "")
    if not to:
        return
    subject = f"AIDL removal cancelled: {req.organization_name}"
    body = (
        f"Organization: {req.organization_name}\n"
        f"Cancelled by: user {req.cancelled_by_id}\n"
        f"Originally scheduled: {req.scheduled_at:%Y-%m-%d %H:%M UTC}\n"
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [to], fail_silently=True)
    except Exception:
        logger.exception("Failed to email cancellation notification")
