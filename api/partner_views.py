"""Partner programme application form.

    POST /api/partner-applications/  {...}  -> 201 {ok: true}

Public, no token. Every application is saved (PartnerApplication, Django Admin or
``python manage.py export_partner_applications``) and emailed to PARTNER_NOTIFY_EMAIL
(fallback: BILLING_SALES_EMAIL). The same email within 10 minutes is kept once.
Honeypot-filled submissions are flagged but not sent.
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
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .models import PartnerApplication

logger = logging.getLogger(__name__)

REPEAT_WINDOW = timedelta(minutes=10)

VALID_PRODUCTS = {"organisations", "hospitals", "schools", "course", "policy-service"}
VALID_BUSINESS_TYPES = {"msp", "cyber-grc", "training", "hr", "edtech",
                        "health-it", "saas", "agency", "association", "other"}
VALID_CUSTOMERS = {"", "1-10", "11-50", "51-200", "200+"}
VALID_LICENCES = {"", "<500", "500-2000", "2000-10000", "10000+"}


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


class PartnerThrottle(AnonRateThrottle):
    rate = "10/hour"


@extend_schema(
    summary="Submit a partner programme application (website /partners page)",
    request=OpenApiTypes.OBJECT,
    responses={
        201: OpenApiResponse(OpenApiTypes.OBJECT, description='{"ok": true}'),
        400: OpenApiResponse(OpenApiTypes.OBJECT, description='{"field": ["..."], "detail": "..."}'),
    },
)
@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([PartnerThrottle])
def submit(request):
    data = request.data if isinstance(request.data, dict) else {}

    name = _text(data.get("name"), 120)
    email = _text(data.get("email"), 254).lower()
    company = _text(data.get("company"), 160)
    country_code = _text(data.get("countryCode"), 2).upper()
    business_type = _text(data.get("businessType"), 20)
    raw_products = data.get("products")
    products = [p for p in (raw_products if isinstance(raw_products, list) else [])
                if isinstance(p, str) and p in VALID_PRODUCTS]
    consent = data.get("consent") is True

    errors = {}
    if not name:
        errors["name"] = ["Enter your full name."]
    try:
        validate_email(email)
    except ValidationError:
        errors["email"] = ["Enter a valid work email."]
    if not company:
        errors["company"] = ["Enter your company name."]
    if not country_code or len(country_code) != 2:
        errors["countryCode"] = ["Choose your country."]
    if business_type not in VALID_BUSINESS_TYPES:
        errors["businessType"] = ["Choose your business type."]
    if not products:
        errors["products"] = ["Choose at least one product."]
    if not consent:
        errors["consent"] = ["Please agree so we can contact you."]
    if errors:
        detail = " ".join(m[0] for m in errors.values())
        return Response({**errors, "detail": detail}, status=status.HTTP_400_BAD_REQUEST)

    website = _text(data.get("website"), 200)
    if website and not website.startswith(("http://", "https://")):
        website = ""

    active_customers = _text(data.get("activeCustomers"), 20)
    if active_customers not in VALID_CUSTOMERS:
        active_customers = ""
    expected = _text(data.get("expectedYearOneLicences"), 20)
    if expected not in VALID_LICENCES:
        expected = ""

    raw_product_names = data.get("productNames")
    product_names = [_text(n, 80) for n in (raw_product_names if isinstance(raw_product_names, list) else [])]

    honeypot = bool(_text(data.get("company_url"), 200))

    fields = dict(
        name=name,
        email=email,
        job_title=_text(data.get("jobTitle"), 120),
        phone=_text(data.get("phone"), 40),
        company=company,
        website=website,
        country_code=country_code,
        country=_text(data.get("country"), 80),
        business_type=business_type,
        business_type_label=_text(data.get("businessTypeLabel"), 80),
        active_customers=active_customers,
        territory=_text(data.get("territory"), 200),
        products=products,
        product_names=product_names,
        expected_year_one_licences=expected,
        message=_text(data.get("message"), 2000),
        language=_text(data.get("language"), 2) or "en",
        source=_text(data.get("source"), 200),
        consent=consent,
        honeypot=honeypot,
        ip_address=_get_ip(request),
        submitted_at=data.get("submittedAt"),
    )

    recent = PartnerApplication.objects.filter(
        email=email, created_at__gte=timezone.now() - REPEAT_WINDOW
    ).exists()
    if not recent:
        entry = PartnerApplication.objects.create(**fields)
        if not honeypot:
            _notify(entry)

    return Response({"ok": True}, status=status.HTTP_201_CREATED)


def _get_ip(request) -> str | None:
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def _notify(entry: PartnerApplication) -> None:
    to = getattr(settings, "PARTNER_NOTIFY_EMAIL", "") or getattr(settings, "BILLING_SALES_EMAIL", "")
    if not to:
        return
    from django.core.mail import EmailMessage

    products = ", ".join(entry.product_names) if entry.product_names else ", ".join(entry.products)
    body = (
        f"{entry.name} from {entry.company} applied to the AIDL partner programme.\n\n"
        f"Name:          {entry.name}\n"
        f"Job title:     {entry.job_title or '-'}\n"
        f"Email:         {entry.email}\n"
        f"Phone:         {entry.phone or '-'}\n"
        f"Company:       {entry.company}\n"
        f"Website:       {entry.website or '-'}\n"
        f"Country:       {entry.country} ({entry.country_code})\n"
        f"Business type: {entry.business_type_label or entry.business_type}\n"
        f"Customers:     {entry.active_customers or '-'}\n"
        f"Territory:     {entry.territory or '-'}\n"
        f"Products:      {products}\n"
        f"Year-1 licences: {entry.expected_year_one_licences or '-'}\n"
        f"Message:       {entry.message or '-'}\n"
        f"Language:      {entry.language}\n"
        f"From:          {entry.source or 'website'}\n\n"
        f"Reply to this email to answer them. Mark it handled in Django Admin > Partner applications."
    )
    try:
        EmailMessage(
            subject=f"AIDL partner application: {entry.company} ({entry.name})",
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[to],
            reply_to=[entry.email],
        ).send(fail_silently=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("partner application email: %s", exc)
