"""API endpoints for organization deletion: request, cancel, status.

Used by the Teams Admin Center and potentially the website. The Slack
Admin Center uses the interactions endpoint directly (slack_interactions.py).
"""

from __future__ import annotations

from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import org_deletion
from .auth_views import JWTAuthentication
from .models import AIDLUser
from .org_service import get_organization_for_user


def _master_admin(request):
    auth = JWTAuthentication()
    result = auth.authenticate(request)
    if result is None:
        return None, None, Response({"detail": "Authentication required."}, status=401)
    user = result[0]
    if not isinstance(user, AIDLUser) or user.role != AIDLUser.Role.ADMIN:
        return None, None, Response({"detail": "Admin access required."}, status=403)
    org = get_organization_for_user(user)
    if org is None:
        return None, None, Response({"detail": "No organization found."}, status=404)
    from .slack_onboarding import primary_admin

    master = primary_admin(org)
    if master is None or master.pk != user.pk:
        return None, None, Response({"detail": "Only the master admin can manage AIDL removal."}, status=403)
    return user, org, None


@api_view(["GET"])
def deletion_status(request):
    auth = JWTAuthentication()
    result = auth.authenticate(request)
    if result is None:
        return Response({"detail": "Authentication required."}, status=401)
    user = result[0]
    org = get_organization_for_user(user)
    if org is None:
        return Response({"pending": False})
    req = org_deletion.pending_request(org)
    if req is None:
        return Response({"pending": False})
    return Response({
        "pending": True,
        "days_left": org_deletion.days_left(req),
        "scheduled_at": req.scheduled_at.isoformat(),
        "requested_by": req.requested_by_email,
    })


@api_view(["POST"])
def deletion_request(request):
    user, org, err = _master_admin(request)
    if err:
        return err
    reason = (request.data or {}).get("reason", "")
    req = org_deletion.request_deletion(org, user, reason)
    org_deletion.notify_team(req)
    return Response({
        "message": f"AIDL removal scheduled. All data will be deleted in {org_deletion.days_left(req)} days.",
        "scheduled_at": req.scheduled_at.isoformat(),
        "days_left": org_deletion.days_left(req),
    }, status=201)


@api_view(["POST"])
def deletion_cancel(request):
    user, org, err = _master_admin(request)
    if err:
        return err
    req = org_deletion.cancel_deletion(org, user)
    if req is None:
        return Response({"detail": "No pending deletion to cancel."}, status=404)
    org_deletion.notify_cancel(req)
    return Response({"message": "AIDL removal has been cancelled. Nothing was deleted."})
