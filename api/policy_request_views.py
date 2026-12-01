"""Website form "AI policy, built for you" -> "Build my AI policy" (companies page).

    POST /api/policy-request/  {name, email, role, company, country, employees, needs[], source?} -> {ok: true}

Public, no token. Every request is saved (PolicyRequest, read in Django Admin or with
`python manage.py export_policy_requests`) and emailed to POLICY_REQUEST_NOTIFY_EMAIL
(info@aidrivinglicence.ai); the email's Reply-To is the person, so the team answers with Reply.
The same email sending again within a few minutes is kept once, so a double click or a bot
doesn't fill the inbox. Errors use {"field": ["msg"], "detail": "msg"}; the website shows `detail`.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .models import PolicyRequest

logger = logging.getLogger(__name__)

REPEAT_WINDOW = timedelta(minutes=10)  # the same email again inside this is the same request
MAX_NEEDS = 6


def _text(value, limit: int) -> str:
    """One line of plain text: no line breaks (they could forge email headers), trimmed, capped."""
    return " ".join(str(value or "").split())[:limit]


@extend_schema(
    summary='Ask AIDL to build an AI policy ("Build my AI policy", website)',
    request=OpenApiTypes.OBJECT,
    responses={200: OpenApiResponse(OpenApiTypes.OBJECT, description='{"ok": true}'),
               400: OpenApiResponse(OpenApiTypes.OBJECT, description='{"field": ["..."], "detail": "..."}')},
)
@api_view(["POST"])
@permission_classes([AllowAny])
def submit(request):
    data = request.data if isinstance(request.data, dict) else {}
    name, company = _text(data.get("name"), 120), _text(data.get("company"), 160)
    email = _text(data.get("email"), 254).lower()
    errors = {}
    if not name:
        errors["name"] = ["Enter your name."]
    if not company:
        errors["company"] = ["Enter your company."]
    try:
        validate_email(email)
    except ValidationError:
        errors["email"] = ["Enter a valid work email."]
    if errors:
        detail = " ".join(m[0] for m in errors.values())
        return Response({**errors, "detail": detail}, status=status.HTTP_400_BAD_REQUEST)

    raw_needs = data.get("needs")
    needs = [_text(n, 80) for n in (raw_needs if isinstance(raw_needs, list) else [])][:MAX_NEEDS]
    needs = [n for n in needs if n]
    fields = dict(name=name, email=email, company=company, role=_text(data.get("role"), 80),
                  country=_text(data.get("country"), 80), employees=_text(data.get("employees"), 40),
                  needs="\n".join(needs), source=_text(data.get("source"), 40))

    recent = PolicyRequest.objects.filter(email=email, created_at__gte=timezone.now() - REPEAT_WINDOW).exists()
    if not recent:
        entry = PolicyRequest.objects.create(**fields)
        _notify(entry)
    return Response({"ok": True})


def _notify(entry: PolicyRequest) -> None:
    to = settings.POLICY_REQUEST_NOTIFY_EMAIL or settings.BILLING_SALES_EMAIL
    if not to:
        return
    from django.core.mail import EmailMessage

    needs = entry.needs.replace("\n", ", ") or "(none ticked)"
    body = (f"{entry.name} from {entry.company} asked AIDL to build their AI policy.\n\n"
            f"Name:       {entry.name}\nWork email: {entry.email}\nRole:       {entry.role or '-'}\n"
            f"Company:    {entry.company}\nCountry:    {entry.country or '-'}\n"
            f"Employees:  {entry.employees or '-'}\nNeeds:      {needs}\n"
            f"From:       {entry.source or 'website'}\n\n"
            f"Reply to this email to answer them. Mark it handled in Django Admin > Policy requests.")
    try:
        EmailMessage(subject=f"AIDL policy request: {entry.company} ({entry.name})", body=body,
                     from_email=settings.DEFAULT_FROM_EMAIL, to=[to], reply_to=[entry.email]).send(fail_silently=True)
    except Exception as exc:  # noqa: BLE001 - the request is saved either way
        logger.warning("policy request email: %s", exc)
