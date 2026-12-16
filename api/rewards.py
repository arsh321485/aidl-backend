"""Rewards for licence holders: free partner / affiliate codes, the same code for everyone.

The AIDL team adds offers in the staff admin (models.RewardOffer). Everyone whose licence is ACTIVE
(licensing.licence_status), in any organization, sees the current offers on the website's rewards
page (frontend /rewards) and copies a code from there. The "🎁 Your rewards" link is on the licence
in Google Workspace (Gmail panel, learner page) and Google Classroom (learner page, licence post);
Slack and Teams don't show it yet.

Sign-in works like the avatar page (avatar.py): the licence carries
start_url(member), a link that doesn't expire. Opening it goes through GET /api/rewards/start/,
which sends the person to the website with a short-lived, rewards-only token; the page then
reads GET /api/rewards/?token=.

By country: each offer has countries (empty = everywhere). The page sends ?country= (its guess from
the browser, or what the person picked); they see that country's codes and the "every country" ones,
then the coupon and deal sites for their country (deal_sites.py).
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import jwt
from django.conf import settings
from django.db.models import Q
from django.shortcuts import redirect
from django.utils import timezone as django_timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from . import deal_sites
from .licensing import licence_status
from .models import AIDLUser, RewardOffer

TOKEN_HOURS = 24
TOKEN_TYPE = "rewards"


def _signature(user_id: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f"rewards:{user_id}".encode(), hashlib.sha256).hexdigest()[:20]


def start_url(member: AIDLUser) -> str:
    """The "🎁 See your rewards" link for a licence message. It doesn't expire; each click makes a fresh token."""
    uid = str(member.pk)
    return f"{settings.BACKEND_URL}/api/rewards/start/?u={uid}&s={_signature(uid)}"


def _token(member: AIDLUser) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": str(member.pk), "type": TOKEN_TYPE, "iat": now, "exp": now + timedelta(hours=TOKEN_HOURS)},
                      settings.JWT_SECRET, algorithm="HS256")


def _member_for(token: str) -> AIDLUser | None:
    try:
        data = jwt.decode(token or "", settings.JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if data.get("type") != TOKEN_TYPE:
        return None
    return AIDLUser.objects.filter(pk=data.get("sub"), is_active=True).first()


def current_offers():
    """The offers to show now: active, started, not ended."""
    now = django_timezone.now()
    return (RewardOffer.objects.filter(is_active=True)
            .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
            .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now)))


def for_country(offers, code: str) -> list:
    """The offers for that country: those with no countries, and those that list it."""
    return [o for o in offers if not o.countries or (code and code in o.countries.split(","))]


def _country(request, member: AIDLUser) -> str:
    """The country to show: ?country= when it's one we know, else the person's own (website sign-up)."""
    code = (request.GET.get("country") or "").strip().upper()
    if code in deal_sites.COUNTRIES:
        return code
    by_name = {name.lower(): c for c, name in deal_sites.COUNTRIES.items()}
    return by_name.get((member.country or "").strip().lower(), "")


def _offer(o: RewardOffer) -> dict:
    return {"id": str(o.pk), "brand": o.brand, "title": o.title, "description": o.description, "code": o.code,
            "link": o.link, "ends_at": o.ends_at.isoformat() if o.ends_at else None}


# What the page says when the licence isn't valid (no codes are sent then).
NOT_VALID = {
    "NOT_ISSUED": "Rewards unlock when you earn your AI Driving Licence. Finish your cards to get it.",
    "EXPIRED": "Your AI Driving Licence has expired, so rewards are paused. Ask your AIDL admin to renew it.",
    "SUSPENDED": "Your AI Driving Licence isn't active right now, so rewards are paused.",
}


# ---------- views ----------

def rewards_start(request):
    front = settings.FRONTEND_URL.rstrip("/")
    uid = request.GET.get("u", "")
    if not hmac.compare_digest(request.GET.get("s", ""), _signature(uid)):
        return redirect(f"{front}/rewards?error=link")
    member = AIDLUser.objects.filter(pk=uid, is_active=True).first()
    if member is None:
        return redirect(f"{front}/rewards?error=link")
    return redirect(f"{front}/rewards?token={_token(member)}")


@extend_schema(summary="Rewards for a licence holder (GET ?token=&country=): the current offers for their country while the licence is active",
               responses={200: OpenApiResponse(OpenApiTypes.OBJECT), 401: OpenApiResponse(OpenApiTypes.OBJECT)})
@api_view(["GET"])
@permission_classes([AllowAny])
def rewards_api(request):
    member = _member_for(request.GET.get("token") or "")
    if member is None:
        return Response({"detail": "This link has expired. Open “See your rewards” again."},
                        status=status.HTTP_401_UNAUTHORIZED)
    state = licence_status(member)
    body = {"name": member.full_name or member.email, "licence_status": state,
            "licence_number": member.licence_number or "", "offers": [], "message": NOT_VALID.get(state, "")}
    if state == "ACTIVE":
        code = _country(request, member)
        body["country"] = code
        body["countries"] = [{"code": c, "name": n} for c, n in sorted(deal_sites.COUNTRIES.items(), key=lambda c: c[1])]
        body["offers"] = [_offer(o) for o in for_country(current_offers(), code)]
        body["deal_sites"] = deal_sites.for_country(code)
        body["expires_at"] = member.licence_expires_at.isoformat() if member.licence_expires_at else None
    return Response(body)
