"""AIDL's pages for Teams (no bot, so a Teams card can't act by itself): every
button on a channel card opens one of these. People sign in with Microsoft;
the pages do what Slack's buttons and popups do, through the same modules.

    /api/teams/app/             sends you to your page
    /api/teams/app/me/          employee: Welcome → avatar → Traffic Light, Highway
                                Code → policy cards → licence, one card at a time
    /api/teams/app/me/cards/<no>/   one card + Got it, Menu
    /api/teams/app/admin/       Admin Center: the setup steps and their pages
                                (the programme's own steps are in teams_programme_views.py)

Sign-in: Microsoft → auth_views.teams_callback → finish_login → an HttpOnly
cookie holding a signed token. The role and organization are read from the
database on every request, so removing an admin takes effect at once.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from functools import wraps
from urllib.parse import quote, urlencode

import jwt
from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import (admin_perms, admin_setup, app_requests, aup_builder, aup_store, aup_upload, card_ack, card_approval, card_image,
               licence_image, licensing, policy_awareness, programme, quick_checks, regulators, rewards, teams_channel,
               teams_screens, traffic_lights)
from . import policy_cards as pc
from . import policy_cards_slack, teams_icons
from .models import AIDLUser, AppRequest, AupUpload, Organization, PackageDelivery, RegisteredApp
from .teams_frame import TAB_COOKIE
from .org_service import get_organization_for_user
from .plans import card_by_no, cadence, usage
from .slack_modals import in_background

logger = logging.getLogger(__name__)
COOKIE = "aidl_teams"
SESSION_DAYS = 14
LOGO_MAX_BYTES = 5 * 1024 * 1024
_SPECIFY = re.compile(r"\s*\(specify[^)]*\)\s*", re.I)


# ---------- sign-in ----------

def _session_token(user: AIDLUser) -> str:
    now = datetime.now(dt_timezone.utc)
    return jwt.encode({"sub": str(user.pk), "type": "teams_app", "iat": now, "exp": now + timedelta(days=SESSION_DAYS)},
                      settings.JWT_SECRET, algorithm="HS256")


def _samesite() -> str:
    # In the channel's AIDL tab these pages are a frame inside Teams: only a
    # SameSite=None (Secure) cookie is sent there. Local http keeps Lax.
    return "Lax" if settings.DEBUG else "None"


def set_session(response, user: AIDLUser):
    response.set_cookie(COOKIE, _session_token(user), max_age=SESSION_DAYS * 86400, httponly=True,
                        secure=not settings.DEBUG, samesite=_samesite(), path="/api/teams/app/")
    return response


def set_tab_session(response, user: AIDLUser):
    """Signed in inside the Teams tab: also a cookie of the tab's own, for browsers that block the shared
    one in a frame (teams_frame.TeamsCookieMiddleware makes it Partitioned)."""
    set_session(response, user)
    response.set_cookie(TAB_COOKIE, _session_token(user), max_age=SESSION_DAYS * 86400, httponly=True,
                        secure=not settings.DEBUG, samesite=_samesite(), path="/api/teams/app/")
    return response


def _session(token: str) -> dict:
    try:
        data = jwt.decode(token, settings.JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return {}
    return data if data.get("type") == "teams_app" else {}


def _signed_in(request) -> AIDLUser | None:
    # Two cookies in the tab: the latest sign-in counts (someone may have changed account).
    data = max((_session(request.COOKIES.get(name, "")) for name in (COOKIE, TAB_COOKIE)),
               key=lambda d: d.get("iat", 0))
    if not data:
        return None
    return AIDLUser.objects.filter(pk=data.get("sub"), is_active=True).first()


def _safe_next(value: str) -> str:
    """Only our own pages: a link can't send someone elsewhere after sign-in."""
    base = reverse("teams-app")
    return value if value.startswith(base) and "//" not in value and "\\" not in value else base


def _message(request, title: str, text: str, status: int = 200, user=None, org=None, link: str = "",
             link_text: str = ""):
    return render(request, "teams_app/message.html", {"title": title, "text": text, "user": user, "org": org,
                                                      "link": link, "link_text": link_text}, status=status)


def _admins_not_learners(request, user, org):
    """An admin pressed a learner's button (Let's go, I agree, Got it): the channel's cards are
    for the team, and Teams can't hide them from admins, so say so instead of jumping away."""
    return _message(request, "This card is for your team members",
                    "You're an AIDL admin, so there's nothing for you to do here. Your team members press this "
                    "button to work towards their AI Driving Licence. You run the programme from the Admin Center.",
                    user=user, org=org, link=reverse("teams-app-admin"), link_text="Open the Admin Center")


@never_cache
def login(request):
    from .microsoft_auth import build_auth_url, microsoft_configured

    if not microsoft_configured():
        return _message(request, "Not available yet", "Microsoft sign-in isn't set up. Please tell your AIDL admin.", 503)
    if request.headers.get("Sec-Fetch-Dest") == "iframe":
        return redirect("teams-app-tab")
    data = build_auth_url("individual", "app:" + _safe_next(request.GET.get("next", "")))
    return HttpResponseRedirect(data["auth_url"])


@never_cache
@require_POST
def logout(request):
    response = redirect("teams-app-signed-out")
    for name in (COOKIE, TAB_COOKIE):
        response.delete_cookie(name, path="/api/teams/app/", samesite=_samesite())
        response.cookies[name]["secure"] = not settings.DEBUG
    return response


@never_cache
def signed_out(request):
    return _message(request, "You're signed out", "Open AIDL from your Teams channel to sign in again.")


# ---------- the channel's AIDL tab ----------
# Microsoft's sign-in page refuses to open inside a frame, so the tab never sends
# you there itself: "Sign in" opens it in a Teams sign-in window
# (microsoftTeams.authentication.authenticate). That window ends on tab_done,
# which hands the tab a one-time code; tab_session turns it into the tab's cookie.

HANDOFF_SECONDS = 120


def _handoff_code(user: AIDLUser) -> str:
    now = datetime.now(dt_timezone.utc)
    return jwt.encode({"sub": str(user.pk), "type": "teams_tab_handoff", "iat": now,
                       "exp": now + timedelta(seconds=HANDOFF_SECONDS)}, settings.JWT_SECRET, algorithm="HS256")


@never_cache
def tab(request):
    """What the AIDL tab shows: your page if you're signed in, else a Sign in button."""
    signed_in = _signed_in(request) is not None
    in_frame = _in_teams_frame(request)
    if signed_in and not in_frame:
        return redirect("teams-app")
    login_url = f"{reverse('teams-app-login')}?next={quote(reverse('teams-app-tab-done'), safe='')}"
    return render(request, "teams_app/tab.html", {"login_url": login_url, "user": None, "signed_in": signed_in,
                                                  "home": reverse("teams-app"), "pages": reverse("teams-app-tab-page")})


@never_cache
def tab_page(request):
    """The tab was opened from a card's button: where in AIDL to go (?to=me/cards/5/). Only
    AIDL's own Teams pages; anything else goes to the home page."""
    to = (request.GET.get("to") or "").strip()
    home = reverse("teams-app")
    if not re.fullmatch(r"[A-Za-z0-9_\-/]{1,120}", to) or ".." in to or to.startswith("/"):
        return JsonResponse({"url": home})
    url = f"{home.rstrip('/')}/{to}"
    try:
        match = resolve(url)
    except Resolver404:
        return JsonResponse({"url": home})
    return JsonResponse({"url": url if match.url_name and match.url_name.startswith("teams-app") else home})


@never_cache
def tab_config(request):
    """Teams shows this when someone adds the AIDL app to a channel: it saves the tab."""
    return render(request, "teams_app/tab_config.html", {"user": None, "entity_id": "aidl_tab",
                                                          "content_url": settings.BACKEND_URL + reverse("teams-app-tab")})


@never_cache
@require_POST
def tab_added(request):
    """The tab was just added: post the home card again so Open AIDL opens it. Only a
    nudge — the tab is checked with Microsoft (find_app_tab), at most once a minute."""
    team = (request.POST.get("team") or "").strip()
    org = Organization.objects.filter(teams_team_id=team, is_active=True).first() if team else None
    if org is not None and teams_channel.is_teams(org) and not teams_channel.app_tab_link(org):
        last = admin_setup.state(org).get("teams_tab_added_at", "")
        if not last or timezone.now() - datetime.fromisoformat(last) > timedelta(minutes=1):
            admin_setup.update(org, teams_tab_added_at=timezone.now().isoformat())
            in_background(_look_for_new_tab, org)
    return JsonResponse({"ok": True})


TAB_ADDED_WAITS = (5, 10, 20, 40)  # Teams makes the tab a moment after Save


def _look_for_new_tab(org: Organization) -> None:
    import time

    for wait in TAB_ADDED_WAITS:
        time.sleep(wait)
        if teams_channel.refresh_home_link(org, timedelta(0)):
            return


@never_cache
def tab_check(request):
    return JsonResponse({"signed_in": _signed_in(request) is not None})


@never_cache
def tab_done(request):
    """The end of sign-in in the Teams sign-in window."""
    user = _signed_in(request)
    if user is None:
        return redirect(f"{reverse('teams-app-login')}?next={quote(request.path, safe='')}")
    return render(request, "teams_app/tab_done.html", {"code": _handoff_code(user), "user": None})


@never_cache
@require_POST
def tab_session(request):
    """The tab's own sign-in cookie, from the sign-in window's one-time code."""
    try:
        data = jwt.decode(request.POST.get("code", ""), settings.JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return JsonResponse({"ok": False}, status=400)
    user = AIDLUser.objects.filter(pk=data.get("sub"), is_active=True).first()
    if data.get("type") != "teams_tab_handoff" or user is None:
        return JsonResponse({"ok": False}, status=400)
    return set_tab_session(JsonResponse({"ok": True, "next": reverse("teams-app")}), user)


def finish_login(request, token_result: dict, profile: dict, next_url: str):
    """The Microsoft callback for a sign-in started by these pages. It never
    creates a team or an organization: you're either known, or in the org's Team."""
    from .microsoft_auth import in_team, seal_refresh_token

    tenant = (token_result.get("id_token_claims") or {}).get("tid", "")
    token = token_result["access_token"]
    user = AIDLUser.objects.filter(microsoft_id=profile["microsoft_id"], is_active=True).first()
    if user is None and tenant:
        org = Organization.objects.filter(ms_tenant_id=tenant, is_active=True).first()
        if org is not None and org.teams_team_id and in_team(token, org.teams_team_id):
            user = teams_channel.join(org, {"user_id": profile["microsoft_id"], "email": profile.get("email", ""),
                                            "full_name": profile.get("full_name", "")}, token)
            if user is None:
                return _message(request, "This team is full", "Your company's AIDL plan has no free seats. Your AIDL "
                                "admin has been told.", 403)
    if user is None:
        return _message(request, "You're not in the AIDL programme yet",
                        "Ask your AIDL admin to add you to the AIDL team, then open AIDL from Teams again.", 403)
    org = get_organization_for_user(user)
    if org is not None and org.ms_tenant_id and tenant and org.ms_tenant_id != tenant:
        return _message(request, "Wrong account", "This Microsoft account belongs to another company.", 403)
    user.last_login_at = timezone.now()
    fields = ["last_login_at", "updated_at"]
    # Only admins' logins are kept: AIDL posts in the channel with them.
    if user.role == AIDLUser.Role.ADMIN and token_result.get("refresh_token"):
        user.ms_refresh_token = seal_refresh_token(token_result["refresh_token"])
        fields.append("ms_refresh_token")
    user.save(update_fields=fields)
    if user.role == AIDLUser.Role.ADMIN and org is not None:
        teams_channel.forget_token(org)
    return set_session(HttpResponseRedirect(_safe_next(next_url)), user)


def _in_teams_frame(request) -> bool:
    if request.headers.get("Sec-Fetch-Dest") == "iframe":
        return True
    ua = request.headers.get("User-Agent", "")
    return "Teams" in ua or "TeamsMobile" in ua or "Electron" in ua


def _page(view):
    """Signed in → view(request, user, org, ...); else off to Microsoft."""
    @wraps(view)
    @never_cache
    def wrapper(request, *args, **kwargs):
        user = _signed_in(request)
        if user is None:
            if _in_teams_frame(request):
                return redirect("teams-app-tab")
            return redirect(f"{reverse('teams-app-login')}?next={quote(request.get_full_path(), safe='')}")
        org = get_organization_for_user(user)
        if not teams_channel.is_teams(org):
            return _message(request, "You're not in the AIDL programme yet",
                            "Ask your AIDL admin to add you to the AIDL team, then open AIDL from Teams again.", 403,
                            user=user)
        teams_channel.dispatch_if_due(org)
        return view(request, user, org, *args, **kwargs)
    return wrapper


def _admin_page(view):
    @wraps(view)
    @_page
    def wrapper(request, user, org, *args, **kwargs):
        if user.role != AIDLUser.Role.ADMIN:
            return _message(request, "Admins only", "This page is for your company's AIDL admins.", 403, user=user, org=org)
        return view(request, user, org, *args, **kwargs)
    return wrapper


def _staff_page(view):
    """For admins, and for department leads. A view gets everyone it may show from programme.team(org, user), which
    is only their own department for a lead."""
    @wraps(view)
    @_page
    def wrapper(request, user, org, *args, **kwargs):
        if user.role != AIDLUser.Role.ADMIN and not programme.leads(user):
            return _message(request, "Admins only", "This page is for your company's AIDL admins.", 403, user=user, org=org)
        return view(request, user, org, *args, **kwargs)
    return wrapper


def _can(user: AIDLUser) -> dict:
    from .slack_cards import light_admin_context

    return light_admin_context(user)


def _denied(request, user, org):
    return _message(request, "Your admin permissions don't include this", "Ask your master admin.", 403, user=user, org=org)


def _flash(request, text: str, path: str):
    return redirect(f"{path}{'&' if '?' in path else '?'}notice={quote(text[:300], safe='')}")


def _render(request, user, org, template: str, *, tab: str = "", **ctx):
    """`tab`: the tab to mark (teams_screens.TABS)."""
    from .editions import is_hospital

    is_admin = user.role == AIDLUser.Role.ADMIN
    can = ctx.get("can") or (_can(user) if is_admin else {})
    return render(request, f"teams_app/{template}", {
        "user": user, "org": org, "notice": request.GET.get("notice", "")[:300], "is_admin": is_admin, "can": can,
        "tabs": teams_screens.tabs(user, org, can, tab), "hospital": is_hospital(org),
        "plan_pill": teams_screens.plan_pill(org) if is_admin else "", **ctx})


@_page
def home(request, user, org):
    return redirect("teams-app-admin" if user.role == AIDLUser.Role.ADMIN else "teams-app-me")


# ---------- employee ----------

def _first(user: AIDLUser) -> str:
    return (user.full_name or "there").split()[0]


def _next_card(member: AIDLUser):
    return (PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED,
                                           post_at__gt=timezone.now()).order_by("post_at").first())


def _check(user: AIDLUser, org: Organization, item: str) -> dict | None:
    """The card's quick check for the page. `why` tells the answer, so it is only there once they have chosen one; the
    right option itself is never sent."""
    q = quick_checks.for_item(user, org, item)
    if q is None:
        return None
    passed = quick_checks.passed(user, org, item)
    return {"item": item, "question": q["question"], "icon": teams_icons.icon(q["icon"]), "passed": passed,
            "why": q["why"] if passed or q["tried"] else "", "tried": bool(q["tried"]),
            "options": [{"i": i, "text": text, "wrong": i in q["tried"]} for i, text in enumerate(q["options"])]}


def _current_card(user: AIDLUser, org: Organization, now: str) -> dict | None:
    """The one card to read now: what it says, why it is here again, its quick check and its button."""
    from .employee_flow import policy_order, update_note

    if now in ("traffic_light", "highway_code"):
        lights = now == "traffic_light"
        return {"action": now, "label": "Onboarding card 1 of 2" if lights else "Onboarding card 2 of 2",
                "title": "Traffic Light Check" if lights else "The Highway Code",
                "waiting": not card_approval.is_approved(org, now), "image": card_image.image_url(now, org),
                "note": update_note(user, org, now) if lights else "", "version": licensing.item_version(org, now),
                "check": _check(user, org, now) if lights else None, "button": "Got it"}
    left = policy_order(user, org)
    if now != "policy" or not left:
        return None
    n, versions = left[0], aup_store.required_points(org)
    item = aup_store.point_item(n)
    return {"action": "agree", "n": n, "label": f"{org.name} AI policy", "title": pc.short(org, n), "version": versions[n],
            "image": card_image.image_url(f"aup-{n}", org), "note": update_note(user, org, item),
            "changed": pc.changed_lines(org, user, n), "check": _check(user, org, item), "button": "I agree",
            "place": f"Card {len(versions) - len(left) + 1} of {len(versions)}"}


def _licence_context(user: AIDLUser, org: Organization) -> dict:
    version = licence_image.url_version(user, org)
    verify = licence_image.share_url(user.licence_number)
    text = quote(f"I just earned my AI Driving Licence from {org.name}!")
    link = quote(verify, safe="")
    return {
        "link": verify,
        "share_x": f"https://twitter.com/intent/tweet?text={text}&url={link}",
        "share_facebook": f"https://www.facebook.com/sharer/sharer.php?u={link}",
        "share_whatsapp": f"https://wa.me/?text={text}%20{link}",
        "image": licence_image.image_url(user.licence_number, version=version),
        "download": licence_image.image_url(user.licence_number, download=True, version=version),
        "share": "https://www.linkedin.com/sharing/share-offsite/?url=" + quote(verify, safe=""),
        "rewards": rewards.start_url(user) if rewards.can_open(user) else "",
    }


def _awareness_waiting(user: AIDLUser, org: Organization) -> list[dict]:
    """Awareness cards they have but haven't pressed Got it on, oldest first."""
    if not user.licence_issued:
        return []
    acked = set(_paw_acked(user))
    out = [{"id": c["id"], "title": c["title"], "label": "From your AI policy",
            "image": card_image.image_url(f"paw-{c['id']}", org)} for c in policy_awareness.approved(org) if c["id"] not in acked]
    for row in PackageDelivery.objects.filter(user_id=str(user.pk), status=PackageDelivery.Status.SENT,
                                              acked_at__isnull=True).order_by("post_at"):
        card = card_by_no(row.card_no)
        if card:
            out.append({"no": row.card_no, "title": card["title"], "label": card["category"],
                        "image": card_image.image_url(f"pkg-{row.card_no}", org)})
    return out


@_page
def me(request, user, org):
    from . import employee_flow, learner_progress, trial
    from .avatar import start_url

    if user.role == AIDLUser.Role.ADMIN:
        return _admins_not_learners(request, user, org)
    if user.slack_left_at:
        return _message(request, "You're no longer in the programme", f"You were removed from {org.name}'s AIDL "
                        "programme, so your licence is suspended. Your AIDL admin can add you back.", user=user, org=org)
    if not admin_setup.started(org):
        return _message(request, "Nothing to do yet", f"{org.name}'s AIDL admin is still setting things up. You'll "
                        "get a message in your Teams channel when it starts.", user=user, org=org)
    teams_channel.deliver_due(org, user)
    now = employee_flow.stage(user, org)
    status = licensing.licence_status(user, org)
    points = aup_store.required_points(org)
    ctx = {"stage": now, "first": _first(user), "route": teams_screens.route(user, org, now), "state": _me_state(user, org),
           "avatar_url": start_url(user), **_menu(user), "tools": bool(employee_flow.approved_tools(org)),
           "until": user.licence_expires_at, "status": status, "wait": bool(request.GET.get("wait")) and not user.avatar_data,
           "policy_count": len(points), "on_trial": trial.is_trial(org)}
    if now == "welcome":
        return _render(request, user, org, "me.html", tab="me", **ctx)
    waiting = [] if now not in ("licence",) else _awareness_waiting(user, org)
    ctx.update(card=_current_card(user, org, now), step=employee_flow.licence_step(user, org),
               last_card="" if user.licence_issued else employee_flow.LAST_CARD.format(word="licence"),
               progress=learner_progress.summary(user, org), history=learner_progress.history(user, org),
               awareness=waiting[0] if waiting else None, awareness_more=max(len(waiting) - 1, 0))
    if not user.licence_issued and user.avatar_data:
        ctx["provisional"] = licence_image.provisional_url(user, org)
        ctx["fresh"] = not ctx["history"]
    if user.licence_issued and user.avatar_data:
        ctx["licence"] = _licence_context(user, org)
        nxt = _next_card(user)
        if nxt is not None:
            # The company's own clock, with no time zone left on it, or the template would convert it again.
            clock = dt_timezone(timedelta(seconds=teams_channel._tz_offset(org)))  # noqa: SLF001
            ctx["next_at"] = nxt.post_at.astimezone(clock).replace(tzinfo=None)
    ctx["expired_can_renew"] = status == "EXPIRED" and not trial.is_trial(org) and now == "licence"
    return _render(request, user, org, "me.html", tab="me", **ctx)


def _me_state(user: AIDLUser, org: Organization) -> str:
    """Changes when their page would look different: a card done or approved elsewhere, a new version of one, their
    avatar saved, the licence."""
    from .employee_flow import cards_left, stage

    now = stage(user, org)
    ready = now not in ("traffic_light", "highway_code") or card_approval.is_approved(org, now)
    return "-".join(str(v) for v in (now, cards_left(user, org), int(ready), int(user.licence_issued),
                                     int(bool(user.avatar_data)), traffic_lights.version(org)))


def _json_session(request, admin: bool):
    """(user, org) for the pages' own polling, with the pages' own rules (_page / _admin_page), else (None, None).
    No redirect to Microsoft: the page that asks stops asking, and the next click signs in."""
    user = _signed_in(request)
    org = get_organization_for_user(user) if user is not None else None
    if user is None or not teams_channel.is_teams(org) or (user.role == AIDLUser.Role.ADMIN) != admin:
        return None, None
    return user, org


@never_cache
@require_GET
def me_status(request):
    """A learner's page asks this while it's open: {"state", "avatar": saved}. About themselves only."""
    user, org = _json_session(request, admin=False)
    if user is None or user.slack_left_at or not admin_setup.started(org):
        return JsonResponse({"signed_out": True}, status=403)
    return JsonResponse({"state": _me_state(user, org), "avatar": bool(user.avatar_data)})


def _menu(user: AIDLUser, from_card: str = "") -> dict:
    """What teams_app/_menu.html needs."""
    from .avatar import can_change, start_url

    return {"avatar_url": start_url(user), "can_change_avatar": can_change(user), "from_card": from_card}


def _paw_acked(user: AIDLUser) -> list[str]:
    from .models import Acknowledgement

    return [i[4:] for i in Acknowledgement.objects.filter(user_id=str(user.pk), item__startswith="paw_")
            .values_list("item", flat=True)]


@require_POST
@_page
def me_action(request, user, org):
    """A button in the flow: what employee_flow.advance does for Slack's buttons."""
    from . import employee_flow
    from .licensing import acknowledge, issue_licence_if_ready

    action, page = request.POST.get("action", ""), reverse("teams-app-me")
    if user.role == AIDLUser.Role.ADMIN:
        return _admins_not_learners(request, user, org)
    if user.slack_left_at or not admin_setup.started(org):
        return redirect("teams-app")
    if action in ("start", "later"):
        employee_flow.begin(user, later=action == "later")
        if not user.slack_onboarded_at:
            user.slack_onboarded_at = timezone.now()
            user.save(update_fields=["slack_onboarded_at", "updated_at"])
        return redirect(page)
    if action == "renew":
        from .licence_renewal import start_renewal

        if user.aup_signed:
            start_renewal(user, org)
        return redirect(page)
    if action == "paw":
        policy_awareness.acknowledge(org, user, request.POST.get("id", ""), "", "")
        return redirect(page)
    if action == "check":  # a quick check: the answer is judged here, never in the page
        item, choice = request.POST.get("item", ""), request.POST.get("choice", "")
        if choice.isdigit() and quick_checks.for_item(user, org, item) is not None:
            quick_checks.answer(user, org, item, int(choice))
        return redirect(f"{page}#card")
    renewed = user.licence_issued
    if action == "agree":
        n = int(request.POST.get("n", "0")) if request.POST.get("n", "").isdigit() else 0
        current = aup_store.required_points(org).get(n)
        if not current:
            return _flash(request, "That card isn't in use any more.", page)
        if request.POST.get("version") != current:
            return _flash(request, "This card was updated while you were reading. Please read the new version.", page)
        if not quick_checks.passed(user, org, aup_store.point_item(n)):
            return _flash(request, "Answer the quick check on the card first.", page)
        acknowledge(user, aup_store.point_item(n), current)
    elif action in ("traffic_light", "highway_code") and card_approval.is_approved(org, action):
        current = licensing.item_version(org, action)
        if request.POST.get("version", licensing.ACK_VERSION) != current:
            return _flash(request, "This card was updated while you were reading. Please read the new version.", page)
        if not quick_checks.passed(user, org, action):
            return _flash(request, "Answer the quick check on the card first.", page)
        acknowledge(user, action, current)
    else:
        return redirect(page)
    if employee_flow.stage(user, org) == "licence":
        if renewed:
            return _flash(request, "Your licence is valid again.", page)
        result = issue_licence_if_ready(user, org)
        user.refresh_from_db()
        if result == "issued":
            from .package_delivery import sync_package

            in_background(sync_package, org, user)
        elif result == "no_seats":
            _tell_no_seat(org, user)
    return redirect(page)


def _tell_no_seat(org: Organization, member: AIDLUser) -> None:
    from .plans import user_limit
    from .slack_onboarding import primary_admin

    owner = primary_admin(org)
    if owner is not None:
        teams_channel.email(owner, "AIDL: no free licence seats",
                            f"{member.full_name or member.email} finished every card, but all {user_limit(org)} "
                            "licences on your plan are used. Their licence is waiting for a free seat.", "admin/")


@_page
def my_cards_moved(request, user, org):
    """The My cards page is gone; old links land on the person's own page."""
    return redirect("teams-app-me")


@_page
def card_page(request, user, org, no: str):
    from .package_delivery import _local_line

    if user.role == AIDLUser.Role.ADMIN:
        return _admins_not_learners(request, user, org)
    teams_channel.deliver_due(org, user)
    row = PackageDelivery.objects.filter(user_id=str(user.pk), card_no=no).first()
    card = card_by_no(no)
    if card is None or row is None or row.status != PackageDelivery.Status.SENT:
        return _message(request, "This card isn't for you yet", "It appears here once it's been sent to you.",
                        user=user, org=org)
    if request.method == "POST":
        first = row.acked_at is None
        if first:
            row.acked_at = timezone.now()
            row.save(update_fields=["acked_at"])
            in_background(teams_channel.after_ack, org, user, card["title"])
        return redirect("teams-app-card", no=no)
    return _render(request, user, org, "card.html", row=row, card=card, image=card_image.image_url(f"pkg-{no}", org),
                   **_menu(user, no), local=re.sub(r"[*]", "", _local_line(org, card)) if card.get("local_link") else "")


@_page
def request_app(request, user, org):
    from_card = request.POST.get("from_card") or request.GET.get("from", "")
    title = card_by_no(from_card)["title"] if card_by_no(from_card) else ""
    ctx = {"data": [(k, v[0]) for k, v in app_requests.DATA.items()], "from_card": from_card, "card_title": title}
    if request.method != "POST":
        return _render(request, user, org, "request_app.html", **ctx)
    view = {"private_metadata": json.dumps({"from_card": title}), "state": {"values": {
        field: {"v": {"value": request.POST.get(field, "")}} for field in ("name", "website", "purpose", "data")}}}
    if not request.POST.get("purpose", "").strip():
        return _render(request, user, org, "request_app.html", **ctx, error="Tell your admin what you'd use it for.",
                       form=request.POST)
    result = app_requests.submit(user, org, view)
    if result.get("response_action") == "errors":
        return _render(request, user, org, "request_app.html", **ctx, error=" ".join(result["errors"].values()),
                       form=request.POST)
    return _flash(request, "Sent. You'll get the answer by email.", reverse("teams-app"))


# ---------- Admin Center ----------

def _teams_app_notice(org: Organization) -> str:
    """What the admin should know about installing the AIDL Teams app (teams_app_install)."""
    from . import teams_app_install

    if not teams_app_install.enabled(org):
        return ""
    return {
        "rejected": "Your Teams admin rejected the AIDL app, so Open AIDL opens these pages instead of a tab in your "
                    "channel. Ask them to approve it, then sign in again.",
        "needs_consent": "To add the AIDL tab to your channel, a Microsoft admin in your company needs to approve "
                         "AIDL's permissions, then sign in again.",
        "blocked": "Microsoft Teams didn't let AIDL add its app to your team (your company may have turned off "
                   "custom apps). Open AIDL opens these pages instead.",
        "failed": "AIDL couldn't add its tab to your Teams channel yet. It tries again every hour (or sign in again "
                  "to retry now). Until then, Open AIDL opens these pages.",
    }.get(teams_app_install.progress(org).get("status", ""), "")


@_admin_page
def install_status(request, user, org):
    """Polled by the Admin Center while AIDL waits for the company's Teams admin to approve it."""
    from . import teams_app_install

    return JsonResponse({"status": teams_app_install.check_now(org)})


def _install_banner(org: Organization) -> str:
    """"pending" while AIDL waits for approval; "done" for a day after the tab was added."""
    from . import teams_app_install

    if not teams_app_install.enabled(org):
        return ""
    p = teams_app_install.progress(org)
    if p.get("status") == "submitted":
        return "pending"
    try:
        fresh = timezone.now() - datetime.fromisoformat(p.get("at", "")) < timedelta(days=1)
    except ValueError:
        fresh = False
    return "done" if p.get("status") == "installed" and fresh else ""


@_admin_page
def admin_home(request, user, org):
    from . import teams_bot

    can = _can(user)
    return _render(request, user, org, "admin.html", tab="welcome", can=can, first=_first(user),
                   list=teams_screens.checklist(org, can), plan=usage(org), bot=teams_bot.coverage(org),
                   licensed=sum(r["stage"] == "valid" for r in teams_screens.people(org, user)) if admin_setup.started(org) else 0,
                   master=admin_perms.is_master(org, user), lost=admin_setup.state(org).get("teams_login_lost"),
                   no_team=not org.teams_team_id,
                   no_home_card=bool(org.teams_team_id and not org.teams_welcome_message_id),
                   teams_app=_teams_app_notice(org), install_banner=_install_banner(org),
                   tz_known=admin_setup.state(org).get("tz_offset_min") is not None,
                   pending_apps=AppRequest.objects.filter(organization_id=str(org.pk),
                                                          status=AppRequest.Status.PENDING).count(),
                   upload_allowed=aup_upload.can_upload(org), logo_allowed=org.plan in ("basic", "enterprise"))


def _day(iso) -> str:
    from datetime import date

    try:
        d = date.fromisoformat(iso or "")
    except (TypeError, ValueError):
        return iso or ""
    return f"{d:%a} {d.day} {d:%b}"


@require_POST
@_admin_page
def admin_timezone(request, user, org):
    try:
        minutes = int(request.POST.get("offset", ""))
    except ValueError:
        return JsonResponse({"ok": False}, status=400)
    if -840 <= minutes <= 840:
        admin_setup.update(org, tz_offset_min=minutes)
    return JsonResponse({"ok": True})


@require_POST
@_admin_page
def admin_action(request, user, org):
    """Start the programme, reminders, skipping the admins step."""
    action, can = request.POST.get("action", ""), _can(user)
    back = reverse("teams-app-admin")
    if action == "skip_admins" and can["can_admins"]:
        admin_setup.update(org, admins_step="skipped")
    elif action == "start" and can["can_send"]:
        if not card_approval.onboarding_ready(org):
            return _flash(request, "Approve the Traffic Light Check and the Highway Code first.", reverse("teams-app-start"))
        needs = admin_setup.needs(org)
        if needs:
            return _flash(request, "First: " + ". ".join(n["text"] for n in needs) + ".", reverse("teams-app-start"))
        in_background(admin_setup.send_item, org, "flow")
        return _flash(request, "Programme started. Everyone gets the Welcome card in the channel.", back)
    elif action == "remind" and can["can_send"]:
        in_background(admin_setup.remind_item, org)
        return _flash(request, "Reminder sent.", reverse("teams-app-progress"))
    elif action == "remind_person":
        ok = teams_channel.remind_person(org, user, request.POST.get("user_id", ""))
        return _flash(request, "Reminder sent." if ok else "They've caught up, so there's nothing to remind.", reverse("teams-app-progress"))
    else:
        return _denied(request, user, org)
    return redirect(back)


@_admin_page
def plans_link(request, user, org):
    from .auth_jwt import create_access_token

    if not _can(user)["can_billing"]:
        return _denied(request, user, org)
    back = quote(f"{settings.BACKEND_URL}{reverse('teams-app-admin')}", safe="")
    return HttpResponseRedirect(
        f"{settings.FRONTEND_URL.rstrip('/')}/plans?token={create_access_token(user)}&back={back}")


@_admin_page
def coverage(request, user, org):
    from .slack_cards import coverage_csv, coverage_data

    response = HttpResponse(coverage_csv(coverage_data(org)["rows"]), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="aidl-coverage.csv"'
    return response


# ---------- step 1: policy cards ----------

def _options(q: dict, value) -> list[dict]:
    chosen = value if isinstance(value, list) else [value]
    return [{**o, "checked": o["id"] in chosen} for o in q["options"]]


def _needs_fill(opt: dict) -> bool:
    from .policy_cards_slack import _needs_fill as needs

    return needs(opt)


def _policy_context(org: Organization, n: int, a: dict) -> dict:
    """The topic's questions as road-sign cards (teams_app/_policy_questions.html; Google Classroom uses it too)."""
    out = []
    for number, q in enumerate(pc.questions(n, a["answers"]), 1):
        value = a["answers"].get(q["id"])
        chosen = value if isinstance(value, list) else [value]
        fills = []
        for opt in q["options"]:
            if opt["id"] in chosen and _needs_fill(opt):
                own = opt["id"].endswith(".x") or opt["text"].lower().startswith("other")
                base = _SPECIFY.sub(" ", opt["text"]).strip()
                fills.append({"id": opt["id"], "value": a["fills"].get(opt["id"], ""),
                              "label": "Type your own" if own else f"{base} — {q['fill_label'] or 'details'}"})
        out.append({**q, "value": value if not isinstance(value, list) else "", "options": _options(q, value),
                    "fills": fills, "show_tools": pc.shows_tools(q, a["answers"]), "number": number,
                    "own_words": any(o["id"].endswith(".x") for o in q["options"]),
                    "warning": aup_builder.warning(q, a["answers"]),
                    "clause": aup_builder.clause(q, a["answers"], a["fills"])})
    tools = aup_store.allowed_tools(org, list(dict.fromkeys(aup_store._starting_tools(org) + pc.POPULAR_AI_TOOLS + a["tools"])))
    return {"questions": out, "tools": [{"name": t, "checked": t in a["tools"]} for t in tools],
            "preview": pc.lines(n, a), "position": policy_cards_slack.position(org, n)}


def _read_policy(org: Organization, post) -> tuple[dict, str, str]:
    a = aup_store.answers(org)
    answers, fills, tools = dict(a["answers"]), dict(a["fills"]), list(a["tools"])
    n = int(post["n"])
    for q in pc.questions(n, answers):
        key = f"q|{q['id']}"
        answers[q["id"]] = post.getlist(key) if q["type"] == "multi" else post.get(key, "").strip()
    for key in post:
        if key.startswith("f|"):
            fills[key[2:]] = post.get(key, "").strip()
    if "tools_shown" in post:
        tools = post.getlist("tools")
    for t in re.split(r"[\n,;]+", post.get("paste", "")):
        if t.strip() and t.strip() not in tools:
            tools.append(t.strip()[:150])
    return ({"answers": answers, "fills": fills, "tools": aup_store.allowed_tools(org, tools)}, post.get("when", "today"),
            post.get("day", ""))


def _when_note(org: Organization, send_on: str, cards: int = 1) -> str:
    one = cards == 1
    if not admin_setup.started(org):
        return f" Your team gets {'it' if one else 'them'} when you start the programme."
    if send_on:
        return f" {'It goes' if one else 'They go'} out {_day(send_on)} at 10:00."
    return (" It's" if one else " They're") + " in your Teams channel."


@_admin_page
def regulators_page(request, user, org):
    if not _can(user)["can_policy"]:
        return _denied(request, user, org)
    co = aup_store.company(org)
    if not co:
        return redirect(reverse("teams-app-policy") + "?company=1")
    return _render(request, user, org, "regulators.html", tab="policy", co=co, where=", ".join(co.get("countries") or []) or "—",
                   regs=regulators.regulators_for(co.get("countries") or [], co.get("industry", "")))


@_admin_page
def upload_page(request, user, org):
    if not _can(user)["can_policy"]:
        return _denied(request, user, org)
    if not aup_upload.can_upload(org):
        return _message(request, "A paid feature", "Uploading your own AUP is part of the Basic and Advanced plans.",
                        user=user, org=org)
    if request.method == "POST":
        upfile = request.FILES.get("file")
        if upfile is None:
            return _flash(request, "Choose your policy file.", reverse("teams-app-upload"))
        if upfile.size > settings.AUP_UPLOAD_MAX_BYTES:
            return _flash(request, "That file is too big.", reverse("teams-app-upload"))
        try:
            aup_upload.start(org, user, upfile.name, upfile.read())
        except aup_upload.UploadError as exc:
            return _flash(request, exc.message, reverse("teams-app-upload"))
        return redirect("teams-app-upload")
    upload = aup_upload.latest(org)
    if request.GET.get("new") or upload is None:
        return _render(request, user, org, "upload.html", tab="policy", total=aup_store.point_count(org), form=True, has_logo=bool(org.logo_data))
    cards = aup_upload.cards_of(upload)
    return _render(request, user, org, "upload.html", tab="policy", total=aup_store.point_count(org), upload=upload, cards=cards, warn=aup_upload.warnings(cards),
                   processing=upload.status == AupUpload.Status.PROCESSING,
                   failed=upload.status == AupUpload.Status.FAILED,
                   published=upload.status == AupUpload.Status.PUBLISHED)


@require_POST
@_admin_page
def upload_publish(request, user, org):
    if not _can(user)["can_policy"]:
        return _denied(request, user, org)
    upload = AupUpload.objects.filter(pk=request.POST.get("upload_id"), organization_id=str(org.pk)).first()
    back = reverse("teams-app-upload")
    if upload is None:
        return redirect(back)
    send_on = ""
    if request.POST.get("when") == "day":
        day = request.POST.get("day", "")
        why = pc.check_day(day)
        if why:
            return _flash(request, why, back)
        send_on = "" if day == timezone.localdate().isoformat() else day
    try:
        aup_upload.publish(org, upload, user, send_on)
    except aup_upload.UploadError as exc:
        return _flash(request, exc.message, back)
    return _flash(request, f"The {aup_store.point_count(org)} policy cards from {upload.file_name} are approved."
                  + _when_note(org, send_on, aup_store.point_count(org)),
                  reverse("teams-app-policy"))


@_admin_page
def logo(request, user, org):
    if not _can(user)["can_admins"]:
        return _denied(request, user, org)
    back = reverse("teams-app-admin")
    if org.plan not in ("basic", "enterprise"):
        return _message(request, "A paid feature", "Your company logo on cards and licences is part of the Basic and "
                        "Advanced plans.", user=user, org=org)
    if request.method != "POST":
        return _render(request, user, org, "logo.html")
    upfile = request.FILES.get("file")
    if upfile is None or upfile.size > LOGO_MAX_BYTES:
        return _flash(request, "Choose a PNG or JPG image under 5 MB.", reverse("teams-app-logo"))
    try:
        org.logo_data = licence_image.save_logo(upfile.read())
    except Exception:  # noqa: BLE001 — anything Pillow can't read
        return _flash(request, "AIDL couldn't read that logo file. Please upload a PNG or JPG image.",
                      reverse("teams-app-logo"))
    org.save(update_fields=["logo_data", "updated_at"])
    return _flash(request, "Your company logo is saved. It now appears on every licence and card.", back)


# ---------- step 2: admins ----------

def _admin_rows(org: Organization) -> list[dict]:
    rows = []
    for a in AIDLUser.objects.filter(organization_id=str(org.pk), role=AIDLUser.Role.ADMIN, is_active=True):
        rows.append({"id": str(a.pk), "name": a.full_name or a.email, "email": a.email,
                     "master": admin_perms.is_master(org, a), "perms": admin_perms.labels(a),
                     "keys": [k for k, f, _l, _d in admin_perms.PERMS if getattr(a, f, False)]})
    return rows


@_admin_page
def admins(request, user, org):
    from . import admin_people
    from .slack_onboarding import forget_primary_admin

    can = _can(user)
    if not can["can_admins"]:
        return _denied(request, user, org)
    back = reverse("teams-app-admins")
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "remove":
            _ok, text = admin_people.remove_admin(org, user, request.POST.get("user_id", ""))
            return _flash(request, text.replace("*", ""), back)
        chosen = request.POST.getlist("perms")
        allowed = admin_perms.grantable(org, user)
        if action == "edit":
            target = AIDLUser.objects.filter(pk=request.POST.get("user_id"), organization_id=str(org.pk),
                                             role=AIDLUser.Role.ADMIN).first()
            if target is None or admin_perms.is_master(org, target):
                return _flash(request, "The master admin's permissions can't be changed.", back)
            admin_perms.apply(target, chosen, allowed)
            target.save(update_fields=[*admin_perms.FIELDS, "updated_at"])
            now = ", ".join(admin_perms.labels(target)) or "no permissions"
            in_background(admin_perms.notify_master, org, user, f"{user.full_name or user.email} changed "
                          f"{target.full_name or target.email}'s admin permissions: {now}.")
            return _flash(request, f"Saved: {target.full_name or target.email}: {now}.", back)
        return _add_admin(request, user, org, chosen, allowed, back, forget_primary_admin)
    rows = _admin_rows(org)
    full = len(rows) >= org.admin_seat_limit
    people = [] if full else _admin_candidates(org)
    return _render(request, user, org, "admins.html", tab="team", admins=rows, can=can,
                   perms=[{"key": k, "label": l, "desc": d} for k, _f, l, d in admin_perms.PERMS if k in admin_perms.grantable(org, user)],
                   seats=len(rows), limit=org.admin_seat_limit, full=full, people=people or [],
                   directory_failed=people is None)


def _admin_candidates(org: Organization) -> list[dict] | None:
    """The company's people who can be made an admin: not one already, and not in another
    company's AIDL. None if Microsoft couldn't be asked."""
    from .microsoft_auth import directory_users

    token = teams_channel.token_for(org)
    people = directory_users(token) if token else None
    if people is None:
        return None
    ids = [p["user_id"] for p in people]
    taken = {u.microsoft_id for u in AIDLUser.objects.filter(microsoft_id__in=ids)
             if u.organization_id not in ("", str(org.pk))
             or (u.organization_id == str(org.pk) and u.role == AIDLUser.Role.ADMIN and u.is_active)}
    return [p for p in people if p["user_id"] not in taken]


def _add_admin(request, user, org, chosen, allowed, back, forget_primary_admin):
    from .microsoft_auth import add_team_member

    picked = request.POST.get("person", "")
    if not picked:
        return _flash(request, "Not added: choose a person from the list.", back)
    if len(_admin_rows(org)) >= org.admin_seat_limit:
        return _flash(request, f"Not added: all {org.admin_seat_limit} admin seats are used. Remove an admin first.", back)
    people = _admin_candidates(org)
    if people is None:
        return _flash(request, "Not added: AIDL couldn't reach Microsoft. Please sign in again and retry.", back)
    person = next((p for p in people if p["user_id"] == picked), None)
    if person is None:
        return _flash(request, "Not added: this person is already an admin, or can't be added.", back)
    token = teams_channel.token_for(org)
    target = AIDLUser.objects.filter(microsoft_id=person["user_id"]).first()
    if target is None:
        target = teams_channel._new_member(org, person)  # noqa: SLF001
    target.organization_id, target.organization_name = str(org.pk), org.name
    target.role, target.slack_left_at = AIDLUser.Role.ADMIN, None
    admin_perms.apply(target, [], [k for k, *_ in admin_perms.PERMS])
    admin_perms.apply(target, chosen, allowed)
    target.save()
    forget_primary_admin(org)
    joined = add_team_member(token, team_id=org.teams_team_id, aad_user_id=person["user_id"])
    sent = teams_channel.email(target, "You're an AIDL admin", f"{user.full_name or user.email} added you as an AIDL admin "
                               f"for {org.name}. Sign in with your Microsoft account to open the Admin Center.", "admin/")
    in_background(admin_perms.notify_master, org, user, f"{user.full_name or user.email} added "
                  f"{target.full_name or target.email} as an admin "
                  f"({', '.join(admin_perms.labels(target)) or 'no permissions'}).")
    name = target.full_name or target.email
    text = f"{name} is now an admin."
    text += (f" An invite email went to {target.email} (ask them to check spam)." if sent
             else " The invite email could not be sent, so tell them yourself.")
    if not joined.get("ok"):
        reason = joined.get("detail", joined.get("error", ""))
        text += f" Microsoft didn't let AIDL add them to the AIDL team — add them in Teams yourself. ({reason})" if reason else " Microsoft didn't let AIDL add them to the AIDL team: add them in Teams."
    return _flash(request, text, back)


# ---------- step 3: team ----------

@_staff_page
def team(request, user, org):
    from .microsoft_auth import add_team_member, directory_users

    lead = user.role != AIDLUser.Role.ADMIN
    can = {} if lead else _can(user)
    back = reverse("teams-app-team")
    if request.method == "POST":
        if lead:  # a department lead changes jobs and shifts only (teams_programme_views.person)
            return _message(request, "Admins only", "Only an AIDL admin can add or remove people.", 403, user=user, org=org)
        if request.POST.get("action") == "remove":
            _ok, text = teams_channel.remove_member(org, user, request.POST.get("user_id", ""))
            return _flash(request, text, back)
        if not can["can_team"]:
            return _denied(request, user, org)
        token = teams_channel.token_for(org)
        people = directory_users(token) if token else None
        if people is None:
            return _flash(request, "AIDL couldn't reach Microsoft. Please sign in again and retry.", back)
        known = _known_ids(org)
        eligible = {p["user_id"]: p for p in people if p["user_id"] not in known}
        picked = list(eligible) if request.POST.get("everyone") else [i for i in request.POST.getlist("people") if i in eligible]
        if not picked:
            return _flash(request, "Pick at least one person.", back)
        u = usage(org)
        if len(picked) > u["free"]:
            return _flash(request, f"{len(picked)} selected, but only {u['free']} seats left on your {u['label']} plan "
                                   f"({u['used']} of {u['limit']} used). Remove some people or upgrade.", back)

        added_uids, failed_names = [], []
        for uid in picked:
            result = add_team_member(token, team_id=org.teams_team_id, aad_user_id=uid)
            if result.get("ok"):
                added_uids.append(uid)
            else:
                failed_names.append(eligible[uid].get("name", uid))
                logger.warning("Add people: could not add %s to team: %s — %s", uid,
                               result.get("error"), result.get("detail", ""))

        if added_uids:
            def welcome():
                for uid in added_uids:
                    teams_channel.join(org, eligible[uid], token)
            in_background(welcome)

        if not failed_names:
            text = (f"Adding {len(added_uids)} {'person' if len(added_uids) == 1 else 'people'} to the AIDL team. "
                    "They'll get their welcome in a moment.")
        elif added_uids:
            text = (f"Added {len(added_uids)}, but could not add {', '.join(failed_names)} to the Teams team. "
                    "Try signing out and back in, then retry.")
        else:
            text = (f"Could not add anyone to the Teams team ({', '.join(failed_names)}). "
                    "Sign out and sign back in to refresh permissions, then try again.")
        return _flash(request, text, back)
    ctx = _team_context(request, user, org)
    if lead:
        return _render(request, user, org, "team.html", tab="team", can=can, **ctx)
    token = teams_channel.token_for(org)
    people = (directory_users(token) if token else None) if can["can_team"] else []
    known = _known_ids(org)
    managers = [{"name": a["name"], "initials": teams_screens._initials(a["name"]),  # noqa: SLF001
                 "role": "Master admin" if a["master"] else "Admin"} for a in _admin_rows(org)]
    managers += [{"name": m.full_name or m.email, "initials": teams_screens._initials(m.full_name or m.email),  # noqa: SLF001
                  "role": f"Leads {m.department}"} for m in licensing.learners(org).filter(leads_department=True) if programme.leads(m)]
    return _render(request, user, org, "team.html", tab="team", plan=usage(org), can=can, managers=managers,
                   directory_failed=people is None, people=[p for p in (people or []) if p["user_id"] not in known], **ctx)


def _team_context(request, user: AIDLUser, org: Organization) -> dict:
    """The people this person may see, narrowed by what they typed or chose (?q, ?dep, ?page)."""
    lead = programme.leads(user)
    everyone = teams_screens.people(org, user)
    find, dep = request.GET.get("q", "").strip()[:80], "" if lead else request.GET.get("dep", "")
    names = programme.departments(org)
    dep = dep if dep in names or dep == "-" else ""
    shifts = {key: (label, when) for key, label, when in programme.shifts(org)}
    rows = []
    for r in everyone:
        m = r["member"]
        if dep and (m.department != dep if dep != "-" else m.department):
            continue
        if find and find.casefold() not in f"{r['name']} {m.email} {m.job} {m.department}".casefold():
            continue
        r["place"] = ", ".join(x for x in (m.job, m.department, shifts[m.shift][0] if m.shift in shifts else "") if x)
        r["leads"] = bool(programme.leads(m))
        rows.append(r)
    return {"total": len(everyone), "list": teams_screens.page_of(rows, request.GET.get("page", "1")), "find": find,
            "dep": dep, "departments": names, "lead": lead, "started": admin_setup.started(org),
            "removed": [] if lead else list(licensing.removed_learners(org).order_by("full_name")),
            **_person_context(request, org, everyone)}


def _person_context(request, org: Organization, everyone: list[dict]) -> dict:
    """The person whose Edit was pressed (?edit=<id>), only if they are among the people this viewer may see."""
    from .editions import jobs

    row = next((r for r in everyone if r["id"] == request.GET.get("edit")), None)
    if row is None:
        return {"edit": None}
    return {"edit": row, "removing": bool(request.GET.get("remove")), "jobs": [name for name, _clinical in jobs(org)],
            "shifts": [{"key": k, "label": label, "time": when} for k, label, when in programme.shifts(org)]}


@never_cache
@require_GET
def team_list(request):
    """The team list by itself, asked every few seconds by the open team page (never asks Microsoft)."""
    user = _signed_in(request)
    org = get_organization_for_user(user) if user is not None else None
    if user is None or not teams_channel.is_teams(org) or (user.role != AIDLUser.Role.ADMIN and not programme.leads(user)):
        return JsonResponse({"signed_out": True}, status=403)
    return render(request, "teams_app/_team_list.html", {
        "org": org, "can": _can(user) if user.role == AIDLUser.Role.ADMIN else {}, **_team_context(request, user, org)})


def _known_ids(org: Organization) -> set[str]:
    """Already in the programme (someone who left can be added back)."""
    return set(AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, slack_left_at__isnull=True)
               .values_list("microsoft_id", flat=True))


# ---------- step 4: card approval ----------

@_admin_page
def cards(request, user, org):
    """The awareness cards by topic; a topic opens to its cards. In a hospital, one job's cards at a time."""
    from .editions import jobs
    from .plans import by_topic

    can = _can(user)
    full = can["can_approve_cards"]
    assigned = set(card_approval.assigned_keys(org, user))
    if not full and not assigned:
        return _message(request, "Approving cards needs the Approve cards permission", "Ask your master admin.",
                        user=user, org=org)
    names = card_approval.assignee_names(org)
    job_names = [name for name, _clinical in jobs(org)]
    job = request.GET.get("job", "") if request.GET.get("job") in job_names else ""
    rows = card_approval.sequence(org, member=AIDLUser(job=job) if job else None)
    if not full:
        rows = [c for c in rows if f"pkg:{c['no']}" in assigned]
    acks = card_ack.admin_stats(org)
    topics = by_topic(org, rows, job)
    most = max((len(t["cards"]) for t in topics), default=1)
    chosen, group = request.GET.get("topic", ""), None
    for t in topics:
        t["n"], t["icon"] = len(t["cards"]), teams_icons.topic_icon(t)
        t["waiting"] = sum(c["approval"] == card_approval.WAITING for c in t["cards"])
        t["pct"] = round(100 * t["n"] / most)
        t["open"] = t["code"] == chosen or not full
        t["heading"], group = t["group"] if t["group"] != group else "", t["group"]
        for c in t["cards"] if t["open"] else ():
            c["assignee"] = names.get(f"pkg:{c['no']}", "") if c["approval"] == card_approval.WAITING else ""
            c["rate"] = acks["card_rates"].get(c["no"])
            c["image"] = card_image.image_url(f"pkg-{c['no']}", org)
    paw = card_approval.policy_awareness(org)
    for c in paw:
        c["image"] = card_image.image_url(f"paw-{c['id']}", org)
        c["assignee"] = names.get(f"paw:{c['id']}", "") if c["status"] != card_approval.APPROVED else ""
    return _render(request, user, org, "cards.html", tab="cards", full=full, topics=topics, job=job, jobs=job_names,
                   total=len(rows), waiting=sum(c["approval"] == card_approval.WAITING for c in rows),
                   skipped=sum(c["approval"] == card_approval.SKIPPED for c in rows),
                   paw=paw if full else [c for c in paw if f"paw:{c['id']}" in assigned],
                   admins=[a for a in _admin_rows(org) if a["id"] != str(user.pk)], can=can, cadence=cadence(org),
                   shifts=[{"key": k, "label": label, "time": when} for k, label, when in programme.shifts(org)])


def _topic_waiting(org: Organization, code: str, job: str) -> list[str]:
    """The waiting cards of one topic, for the job shown on the page."""
    from .plans import by_topic

    rows = card_approval.sequence(org, member=AIDLUser(job=job) if job else None)
    return [c["no"] for t in by_topic(org, rows, job) if t["code"] == code for c in t["cards"]
            if c["approval"] == card_approval.WAITING]


@require_POST
@_admin_page
def cards_action(request, user, org):
    from .policy_awareness import by_id

    can = _can(user)
    full = can["can_approve_cards"]
    action, value = request.POST.get("action", ""), request.POST.get("value", "")
    month = request.POST.get("month", "1")
    code, job = request.POST.get("topic", ""), request.POST.get("job", "")
    back = f"{reverse('teams-app-cards')}?{urlencode({'topic': code[:20], 'job': job[:60]})}"
    key = f"paw:{value}" if action == "approve_paw" else f"pkg:{value}"
    assigned_ok = action in ("approve", "skip", "approve_paw") and card_approval.is_assigned(org, key, user)
    if not full and not assigned_ok:
        return _denied(request, user, org)
    notice, summary = "Saved.", ""
    if action == "approve_onboarding" and value in card_approval.ONBOARDING:
        card_approval.approve_onboarding(org, value, user)
        notice, summary = "Approved.", f"approved {card_approval.ONBOARDING_LABEL[value]}."
    elif action == "approve_paw" and by_id(value) is not None:
        card_approval.approve_policy_awareness(org, value, user)
        in_background(teams_channel.post_policy_awareness, org)
        notice, summary = "Approved.", f"approved the awareness card {by_id(value)['title']}."
    elif action == "approve":
        n = card_approval.approve(org, [value], user)
        notice, summary = "Approved.", f"approved {n} awareness card."
    elif action == "approve_month" and month.isdigit():
        n = card_approval.approve_waiting(org, user, int(month))
        notice, summary = f"Approved {n} cards.", f"approved {n} awareness cards."
    elif action == "approve_topic":
        n = card_approval.approve(org, _topic_waiting(org, code, job), user)
        notice, summary = f"Approved {teams_screens.count(n, 'card')}.", f"approved {n} awareness cards."
    elif action == "approve_all":
        n = card_approval.approve_waiting(org, user)
        notice, summary = f"Approved {n} cards.", f"approved {n} awareness cards."
    elif action == "skip":
        card_approval.skip(org, value, user)
        notice, summary = "Skipped. It won't be sent.", f"skipped the card {value}."
    elif action == "unskip":
        card_approval.unskip(org, value, user)
        notice = "It's waiting for approval again."
    elif action == "swap":
        new = card_approval.swap(org, value, user)
        notice = f"Swapped for “{new['title']}”, which now needs approving." if new else "That topic has no cards left to swap in."
    elif action == "assign":
        return _assign(request, user, org, back)
    else:
        return redirect(back)
    in_background(card_approval.after_change, org, user, summary)
    return _flash(request, notice, back)


def _assign(request, user, org, back):
    to = AIDLUser.objects.filter(pk=request.POST.get("to"), organization_id=str(org.pk), role=AIDLUser.Role.ADMIN,
                                 is_active=True).first()
    if to is None:
        return _flash(request, "Pick an admin.", back)
    value = request.POST.get("value", "")
    if value.startswith("month:") and value[6:].isdigit():
        keys = [f"pkg:{c['no']}" for c in card_approval.month_cards(org, int(value[6:]))
                if c["approval"] == card_approval.WAITING]
    elif value == "topic":
        keys = [f"pkg:{no}" for no in _topic_waiting(org, request.POST.get("topic", ""), request.POST.get("job", ""))]
    elif value.startswith(("pkg:", "paw:")):
        keys = [value]
    else:
        return redirect(back)
    n = card_approval.assign(org, keys, to, user)
    teams_channel.email(to, "AIDL cards to review", f"{user.full_name or user.email} asked you to review {n} AIDL "
                        f"card{'s' if n != 1 else ''}.", "admin/cards/")
    return _flash(request, f"Asked {to.full_name or to.email} to review {n} card{'s' if n != 1 else ''}.", back)


# ---------- apps ----------

@_admin_page
def apps(request, user, org):
    from .admin_ops import AdminOpsError, add_registered_app
    from .slack_cards import AI_CATEGORIES, DATA_ALLOWED, IT_CATEGORIES

    can = _can(user)
    if not can["can_apps"]:
        return _denied(request, user, org)
    kind = "it" if request.GET.get("kind") == "it" or request.POST.get("kind") == "it" else "ai"
    back = f"{reverse('teams-app-apps')}?kind={kind}"
    if request.method == "POST":
        from .slack_modals import _DATA_VALUE

        status = RegisteredApp.Status.APPROVED if request.POST.get("status") == "Approved" else RegisteredApp.Status.REJECTED
        try:
            add_registered_app(org, app_type=RegisteredApp.AppType.AI if kind == "ai" else RegisteredApp.AppType.IT,
                               name=request.POST.get("name", "").strip(), category=request.POST.get("category") or "Other",
                               data_allowed=_DATA_VALUE.get(request.POST.get("data", ""), ""), status=status)
        except AdminOpsError as exc:
            return _flash(request, exc.message or exc.code, back)
        return _flash(request, "Added.", back)
    rows = RegisteredApp.objects.filter(organization_id=str(org.pk), is_active=True,
                                        app_type=RegisteredApp.AppType.AI if kind == "ai" else RegisteredApp.AppType.IT).order_by("name")
    requests_ = []
    for r in AppRequest.objects.filter(organization_id=str(org.pk), status=AppRequest.Status.PENDING):
        people = app_requests._requesters(r)  # noqa: SLF001
        requests_.append({"row": r, "names": ", ".join(p.full_name or p.email for p in people) or "an employee",
                          "data": app_requests.DATA.get(r.data_class, ("", ""))[0]})
    return _render(request, user, org, "apps.html", tab="policy", kind=kind, apps=rows, requests=requests_, data=[d for d, _c in DATA_ALLOWED],
                   categories=AI_CATEGORIES if kind == "ai" else IT_CATEGORIES)


@require_POST
@_admin_page
def app_decision(request, user, org):
    if not _can(user)["can_apps"]:
        return _denied(request, user, org)
    back = reverse("teams-app-apps")
    req = app_requests.get(org, request.POST.get("request_id", ""))
    if req is None:
        return _flash(request, "This request no longer exists.", back)
    action, text = request.POST.get("action"), request.POST.get("text", "").strip()[:1000]
    if action == "approve":
        app_requests.approve(org, req, user)
        return _flash(request, f"{req.name} approved.", back)
    if action == "reject":
        app_requests.reject(org, req, user, text)
        return _flash(request, f"{req.name} rejected.", back)
    if action == "info":
        if not text:
            return _flash(request, "Type your question.", back)
        app_requests.ask_info(org, req, user, text)
        return _flash(request, "Question sent.", back)
    return redirect(back)


@_admin_page
def alerts(request, user, org):
    p = card_ack.prefs_for(org, user)
    live = {"none": card_ack.LIVE["none"][0], "every": "An email for every Got it"}
    late = {"alert": "Overdue alert by email (at most one a day)", "weekly": card_ack.LATE["weekly"][0]}
    if request.method == "POST":
        new_live, new_late = request.POST.get("live"), request.POST.get("late")
        if new_live not in live or new_late not in late:
            return _flash(request, "Choose an option.", reverse("teams-app-alerts"))
        saved = dict(admin_setup.state(org).get("ack_alerts") or {})
        saved[str(user.pk)] = {"live": new_live, "late": new_late}
        admin_setup.update(org, ack_alerts=saved)
        return _flash(request, "Saved.", reverse("teams-app-admin"))
    return _render(request, user, org, "alerts.html", live=live.items(), late=late.items(),
                   cur_live=p["live"] if p["live"] in live else "none", cur_late=p["late"])


# ---------- the hourly job, from outside ----------

@csrf_exempt
@require_POST
def dispatch_view(request):
    """For a scheduler that can only call a URL. Off until TEAMS_CRON_SECRET is set."""
    import hmac

    secret = settings.TEAMS_CRON_SECRET
    sent = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not secret or not hmac.compare_digest(sent, secret):
        return JsonResponse({"detail": "Not allowed."}, status=403)
    in_background(teams_channel.dispatch_all)
    return JsonResponse({"ok": True})
