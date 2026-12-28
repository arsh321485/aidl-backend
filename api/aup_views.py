"""AI policy questions + generator preview (aup_builder.py).

Stateless: nothing is saved.

    GET  /api/aup/questions/  sections, questions, options, recommended answers
    POST /api/aup/preview/    {answers, fills} → the generated points

There are four question sets (aup_builder.SETS). With an access token the questions are the ones that
organization's policy is written from; without one, the set new organizations get. The preview takes answers to
any set: the answers say which one they belong to.
"""

from __future__ import annotations

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from . import aup_builder, aup_store


def _caller_set(request) -> str:
    """The set of the caller's organization, or what a new organization gets. Both endpoints are open to
    everyone, so a missing or old token is simply "no organization"."""
    from .auth_views import JWTAuthentication
    from .models import Organization

    try:
        user = (JWTAuthentication().authenticate(request) or (None,))[0]
    except AuthenticationFailed:
        user = None
    org = Organization.objects.filter(pk=user.organization_id).first() if user and user.organization_id else None
    return aup_store.policy_set(org)


def _answers_set(request, answers: dict) -> str:
    """Which set these answers are for: SET_KEY, else their question ids, else the caller's."""
    if answers.get(aup_builder.SET_KEY) in aup_builder.SETS:
        return answers[aup_builder.SET_KEY]
    ids = {qid for qid in answers if qid != aup_builder.SET_KEY}
    for qid in ids:
        if aup_builder.set_of_question(qid) != aup_builder.CLASSIC:
            return aup_builder.set_of_question(qid)
    # The profile questions "0.1" and "0.2" are in more than one set, so they don't tell.
    if any(qid in aup_builder.bank()["by_id"] for qid in ids - {"0.1", "0.2"}):
        return aup_builder.CLASSIC
    return _caller_set(request)


@extend_schema(summary="AI policy questions of the caller's organization (recommended answers pre-selected)",
               responses={200: OpenApiResponse(OpenApiTypes.OBJECT)})
@api_view(["GET"])
@permission_classes([AllowAny])
def questions(request):
    name = _caller_set(request)
    bank = aup_builder.bank(name)
    return Response({
        "set": name,
        "source": bank["source"],
        "sections": bank["sections"],
        "questions": [{k: v for k, v in q.items() if k != "option_by_id"} for q in bank["questions"]],
        "recommended_answers": aup_builder.recommended_answers(name),
    })


@extend_schema(
    summary="Generate an AUP from questionnaire answers (preview, not saved)",
    request=OpenApiTypes.OBJECT,
    responses={200: OpenApiResponse(OpenApiTypes.OBJECT, description="{aup, text}"),
               400: OpenApiResponse(OpenApiTypes.OBJECT, description='{"errors": {"<question id>": "..."}}')},
)
@api_view(["POST"])
@permission_classes([AllowAny])
def preview(request):
    """Body: {"answers": {...}, "fills": {...}, "use_recommended": true}.
    use_recommended starts from the pre-selected answers, so only changes
    and typed details need sending."""
    body = request.data if isinstance(request.data, dict) else {}
    given = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    name = _answers_set(request, given)
    answers = {**(aup_builder.recommended_answers(name) if body.get("use_recommended") else {}), **given,
               aup_builder.SET_KEY: name}
    fills = body.get("fills") or {}
    try:
        aup = aup_builder.generate(answers, fills)
    except aup_builder.AupAnswersError as exc:
        return Response({"errors": exc.errors}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"aup": aup, "text": aup_builder.as_text(aup)})
