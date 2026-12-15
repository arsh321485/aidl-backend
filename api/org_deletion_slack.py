"""Slack modals for the organization deletion flow: confirm removal, show
pending status, cancel."""

from __future__ import annotations

from . import org_deletion
from .models import Organization


def confirm_view(org: Organization) -> dict:
    existing = org_deletion.pending_request(org)
    if existing:
        return _pending_view(org, existing)
    return {
        "type": "modal",
        "callback_id": "aidl_delete_confirm",
        "title": {"type": "plain_text", "text": "Remove AIDL"},
        "submit": {"type": "plain_text", "text": "Remove AIDL"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f"⚠️ *Are you sure you want to remove AIDL from {org.name}?*\n\n"
                "This will:\n"
                "• Revoke AIDL's access to your Slack workspace\n"
                "• Cancel all scheduled awareness cards\n"
                "• Cancel any active Stripe subscription\n"
                "• Delete all member data, policies, acknowledgements and app requests\n"
                "• Void all issued licences (shared links will show 'no longer valid')\n\n"
                f"Deletion is scheduled *{org_deletion.GRACE_DAYS} days from now*. "
                "You can cancel any time before then."}},
            {"type": "input", "block_id": "reason", "optional": True,
             "element": {"type": "plain_text_input", "action_id": "reason_input",
                         "placeholder": {"type": "plain_text", "text": "Why are you removing AIDL? (optional)"},
                         "multiline": True},
             "label": {"type": "plain_text", "text": "Reason"}},
        ],
    }


def _pending_view(org: Organization, req) -> dict:
    days = org_deletion.days_left(req)
    return {
        "type": "modal",
        "callback_id": "aidl_delete_status",
        "title": {"type": "plain_text", "text": "Removal scheduled"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f"🗑️ *AIDL removal is already scheduled for {org.name}.*\n\n"
                f"All data will be deleted on *{req.scheduled_at.strftime('%d %b %Y')}* "
                f"({days} day{'s' if days != 1 else ''} from now).\n\n"
                "Changed your mind?"},
             "accessory": {"type": "button", "text": {"type": "plain_text", "text": "↩️ Cancel removal"},
                           "action_id": "aidl_delete_cancel", "value": "cancel", "style": "danger"}},
        ],
    }


def cancelled_view() -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Removal cancelled"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                "✅ *AIDL removal has been cancelled.*\n\n"
                "Your organization's data, licences and programme continue as before. "
                "Nothing was deleted."}},
        ],
    }


def confirmed_view(req) -> dict:
    days = org_deletion.days_left(req)
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Removal scheduled"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f"🗑️ *AIDL removal scheduled.*\n\n"
                f"All data will be permanently deleted in *{days} days* "
                f"({req.scheduled_at.strftime('%d %b %Y')}).\n\n"
                "You can cancel this from the Admin Center any time before then.\n\n"
                "The AIDL team has been notified."}},
        ],
    }
