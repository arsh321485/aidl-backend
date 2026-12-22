"""Microsoft / Teams OAuth helpers (MSAL) + Graph team/channel deep links."""

import logging
import secrets
import time
from datetime import timedelta
from urllib.parse import quote

import msal
import requests
from django.conf import settings
from django.utils import timezone

from .graph_client import GRAPH_BASE, GRAPH_ME_URL, graph_headers
from .models import OAuthState


logger = logging.getLogger(__name__)

# Back-compat aliases for older imports
_graph_headers = graph_headers


def microsoft_configured() -> bool:
    return bool(settings.MS_CLIENT_ID and settings.MS_CLIENT_SECRET)


def _authority() -> str:
    tenant = settings.MS_TENANT_ID or "common"
    return f"https://login.microsoftonline.com/{tenant}"


def _msal_app() -> msal.ConfidentialClientApplication:
    return msal.ConfidentialClientApplication(
        client_id=settings.MS_CLIENT_ID,
        client_credential=settings.MS_CLIENT_SECRET,
        authority=_authority(),
    )


def create_oauth_state(enroll_as: str, payload: str = "") -> str:
    state = secrets.token_urlsafe(32)
    try:
        OAuthState.objects.create(
            state=state,
            enroll_as=enroll_as,
            payload=payload,
            expires_at=timezone.now() + timedelta(minutes=60),
        )
    except Exception as exc:  # noqa: BLE001
        # Never block login if Mongo is slow/unavailable; state check is soft.
        logger.warning("oauth state persist failed: %s", exc)
    return state


def consume_oauth_state(state: str):
    """
    Returns (enroll_as, error_code).
    error_code is None on success.
    """
    enroll_as, _payload, error = consume_oauth_state_with_payload(state)
    return enroll_as, error


def consume_oauth_state_with_payload(state: str):
    """Returns (enroll_as, payload, error_code); error_code is None on success."""
    if not state:
        return None, "", "missing_state"
    try:
        row = OAuthState.objects.get(state=state)
    except OAuthState.DoesNotExist:
        return None, "", "state_not_found"
    except Exception as exc:  # noqa: BLE001
        logger.warning("oauth state lookup failed: %s", exc)
        return None, "", "state_lookup_failed"
    if row.expires_at < timezone.now():
        try:
            row.delete()
        except Exception:  # noqa: BLE001
            pass
        return None, "", "state_expired"
    enroll_as, payload = row.enroll_as, row.payload
    try:
        row.delete()
    except Exception:  # noqa: BLE001
        pass
    return enroll_as, payload, None


def signin_scopes() -> list[str]:
    """What sign-in asks for. With TEAMS_AUTO_INSTALL on, also the Teams app install
    permissions (teams_app_install.py) — only once a tenant admin has consented to them
    in Entra, or people who aren't tenant admins can no longer sign in."""
    if not settings.TEAMS_AUTO_INSTALL:
        return list(settings.MS_SCOPES)
    return list(settings.MS_SCOPES) + [s for s in settings.TEAMS_INSTALL_SCOPES if s not in settings.MS_SCOPES]


def build_auth_url(enroll_as: str, payload: str = "") -> dict:
    state = create_oauth_state(enroll_as, payload)
    app = _msal_app()
    auth_url = app.get_authorization_request_url(
        scopes=signin_scopes(),
        state=state,
        redirect_uri=settings.MS_REDIRECT_URI,
        prompt="select_account",
    )
    return {"auth_url": auth_url, "state": state, "enroll_as": enroll_as}


def exchange_code_for_token(code: str) -> dict:
    app = _msal_app()
    result = app.acquire_token_by_authorization_code(
        code=code,
        scopes=signin_scopes(),
        redirect_uri=settings.MS_REDIRECT_URI,
    )
    return result


def fetch_microsoft_profile(access_token: str) -> dict:
    response = requests.get(
        GRAPH_ME_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    return {
        "microsoft_id": data.get("id") or "",
        "email": data.get("mail") or data.get("userPrincipalName") or "",
        "full_name": data.get("displayName") or "",
    }


def build_teams_launch_url(email: str = "") -> str:
    """Real Microsoft Teams platform URL with login_hint."""
    base = "https://teams.microsoft.com/v2/"
    email = (email or "").strip()
    if email:
        return f"{base}?login_hint={quote(email)}"
    return base


def build_channel_deep_link(
    *,
    team_id: str,
    channel_id: str,
    channel_name: str,
    tenant_id: str = "",
    email: str = "",
) -> str:
    """Deep link that opens a specific Teams channel."""
    enc_channel = quote(channel_id, safe="")
    enc_name = quote(channel_name or "aidl dashboard", safe="")
    tenant = (tenant_id or settings.MS_TENANT_ID or "").strip()
    url = (
        f"https://teams.microsoft.com/l/channel/{enc_channel}/{enc_name}"
        f"?groupId={quote(team_id, safe='')}"
    )
    if tenant and tenant.lower() != "common":
        url += f"&tenantId={quote(tenant, safe='')}"
    email = (email or "").strip()
    if email:
        url += f"&login_hint={quote(email)}"
    return url


def _aidl_team_name() -> str:
    return (getattr(settings, "MS_AIDL_TEAM_NAME", None) or "AIDL").strip() or "AIDL"


def _aidl_channel_name() -> str:
    return (
        getattr(settings, "MS_AIDL_CHANNEL_NAME", None) or "aidl dashboard"
    ).strip() or "aidl dashboard"


def list_joined_teams(access_token: str) -> list:
    url = f"{GRAPH_BASE}/me/joinedTeams"
    response = requests.get(url, headers=_graph_headers(access_token), timeout=20)
    response.raise_for_status()
    return response.json().get("value") or []


def list_team_channels(access_token: str, team_id: str) -> list:
    url = f"{GRAPH_BASE}/teams/{team_id}/channels"
    response = requests.get(url, headers=_graph_headers(access_token), timeout=20)
    response.raise_for_status()
    return response.json().get("value") or []


def list_team_members(access_token: str, team_id: str) -> list:
    """List the AIDL Team's current roster (display name + email) for the
    Admin Center's "pick someone already in this Teams team" picker — lets an
    admin fetch a known member's details instead of typing them by hand.
    Returns [] on any failure rather than raising, since this only powers an
    optional autofill and should never block the manual-entry fallback."""
    if not access_token or not team_id:
        return []
    url = f"{GRAPH_BASE}/teams/{team_id}/members"
    try:
        response = requests.get(url, headers=_graph_headers(access_token), timeout=20)
        response.raise_for_status()
        members = response.json().get("value") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("list team members failed for team %s: %s", team_id, exc)
        return []

    seen = set()
    result = []
    for member in members:
        email = (member.get("email") or "").strip()
        name = (member.get("displayName") or "").strip()
        key = email.lower() or name.lower()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append({"full_name": name, "email": email})
    return result


def team_roster(access_token: str, team_id: str) -> list[dict] | None:
    """Everyone in the Team: {user_id, email, full_name, roles}. None if Microsoft
    couldn't say, which isn't the same as an empty team."""
    url = f"{GRAPH_BASE}/teams/{team_id}/members"
    out: list[dict] = []
    try:
        while url:
            response = requests.get(url, headers=_graph_headers(access_token), timeout=30)
            response.raise_for_status()
            data = response.json()
            for m in data.get("value") or []:
                if m.get("userId"):
                    out.append({"user_id": m["userId"], "email": (m.get("email") or "").strip(),
                                "full_name": (m.get("displayName") or "").strip(), "roles": m.get("roles") or []})
            url = data.get("@odata.nextLink")
    except Exception as exc:  # noqa: BLE001
        logger.warning("team roster failed for team %s: %s", team_id, exc)
        return None
    return out


def remove_team_member(access_token: str, team_id: str, user_id: str) -> bool:
    """Take someone out of the Team (a Team is a Microsoft 365 group)."""
    url = f"{GRAPH_BASE}/groups/{team_id}/members/{user_id}/$ref"
    # An owner stays in the Team until their ownership is removed too. Best effort:
    # Microsoft answers 404 for someone who isn't an owner.
    try:
        requests.delete(f"{GRAPH_BASE}/groups/{team_id}/owners/{user_id}/$ref",
                        headers=_graph_headers(access_token), timeout=30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("remove team owner failed: %s", exc)
    try:
        response = requests.delete(url, headers=_graph_headers(access_token), timeout=30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("remove team member failed: %s", exc)
        return False
    if response.status_code >= 400 and response.status_code != 404:
        logger.warning("remove team member HTTP %s: %s", response.status_code, (response.text or "")[:300])
        return False
    return True


def directory_users(access_token: str, limit: int = 2000) -> list[dict] | None:
    """The company's people, for the Add people list: {user_id, email,
    full_name}. Guests (#EXT# accounts) are left out. None on failure."""
    url = f"{GRAPH_BASE}/users?$select=id,displayName,mail,userPrincipalName&$top=500"
    out: list[dict] = []
    try:
        while url and len(out) < limit:
            response = requests.get(url, headers=_graph_headers(access_token), timeout=30)
            response.raise_for_status()
            data = response.json()
            for u in data.get("value") or []:
                upn = u.get("userPrincipalName") or ""
                if u.get("id") and "#EXT#" not in upn:
                    out.append({"user_id": u["id"], "email": u.get("mail") or upn,
                                "full_name": u.get("displayName") or upn})
            url = data.get("@odata.nextLink")
    except Exception as exc:  # noqa: BLE001
        logger.warning("directory users failed: %s", exc)
        return None
    return sorted(out, key=lambda u: u["full_name"].lower())


def tenant_display_name(access_token: str) -> str:
    """The company's name in Microsoft 365, or ""."""
    try:
        response = requests.get(f"{GRAPH_BASE}/organization?$select=displayName",
                                headers=_graph_headers(access_token), timeout=20)
        response.raise_for_status()
        return ((response.json().get("value") or [{}])[0].get("displayName") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("tenant name lookup failed: %s", exc)
        return ""


def in_team(access_token: str, team_id: str) -> bool:
    try:
        return any(t.get("id") == team_id for t in list_joined_teams(access_token))
    except Exception as exc:  # noqa: BLE001
        logger.warning("joined teams lookup failed: %s", exc)
        return False


def team_is_accessible(access_token: str, team_id: str) -> bool:
    """Return False when the team was deleted or the user lost access."""
    if not team_id:
        return False
    url = f"{GRAPH_BASE}/teams/{team_id}"
    try:
        response = requests.get(
            url,
            headers=_graph_headers(access_token),
            timeout=20,
        )
        return response.status_code == 200
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in {403, 404}:
            return False
        logger.warning("team access check failed for %s: %s", team_id, exc)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("team access check failed for %s: %s", team_id, exc)
        return False


def find_joined_team_id_by_name(access_token: str, display_name: str) -> str | None:
    target = (display_name or "").strip().lower()
    if not target:
        return None
    for team in list_joined_teams(access_token):
        if (team.get("displayName") or "").strip().lower() == target:
            team_id = team.get("id") or ""
            if team_id and team_is_accessible(access_token, team_id):
                return team_id
    return None


def create_team_channel(
    access_token: str,
    team_id: str,
    display_name: str,
    description: str = "AIDL dashboard — learning and licence updates",
) -> dict:
    url = f"{GRAPH_BASE}/teams/{team_id}/channels"
    payload = {
        "displayName": display_name,
        "description": description,
        "membershipType": "standard",
    }
    response = requests.post(
        url,
        headers=_graph_headers(access_token),
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def _poll_team_operation(access_token: str, operation_url: str, timeout_sec: int = 90) -> str:
    """
    Team create is async (HTTP 202). Poll until succeeded; return team id if found.
    """
    deadline = time.time() + timeout_sec
    team_id = ""
    while time.time() < deadline:
        resp = requests.get(
            operation_url,
            headers=_graph_headers(access_token),
            timeout=20,
        )
        if resp.status_code == 404:
            time.sleep(2)
            continue
        resp.raise_for_status()
        data = resp.json()
        status = (data.get("status") or "").lower()
        # resourceLocation like https://graph.microsoft.com/v1.0/teams('guid')
        resource = data.get("targetResourceId") or data.get("resourceLocation") or ""
        if "teams(" in resource:
            start = resource.find("teams('") + len("teams('")
            end = resource.find("')", start)
            if end > start:
                team_id = resource[start:end]
        if status in {"succeeded", "success"}:
            return team_id
        if status in {"failed", "failure"}:
            raise RuntimeError(f"Team create operation failed: {data}")
        time.sleep(2)
    raise TimeoutError("Timed out waiting for Microsoft Team creation")


def create_aidl_team(access_token: str, display_name: str) -> str:
    """
    Create a new Microsoft Team named display_name. Returns team (group) id.
    Requires delegated Team.Create (and often org permission to create teams).
    """
    url = f"{GRAPH_BASE}/teams"
    payload = {
        "template@odata.bind": "https://graph.microsoft.com/v1.0/teamsTemplates('standard')",
        "displayName": display_name,
        "description": "AIDL — AI Driving License workspace",
    }
    response = requests.post(
        url,
        headers=_graph_headers(access_token),
        json=payload,
        timeout=30,
    )
    if response.status_code not in (201, 202):
        response.raise_for_status()

    # Prefer Content-Location / Location for team or operation
    location = response.headers.get("Location") or response.headers.get("Content-Location") or ""
    if location and not location.startswith("http"):
        location = GRAPH_BASE + location
    team_id = ""

    if response.status_code == 201:
        data = response.json() if response.content else {}
        team_id = data.get("id") or ""

    if "operations(" in location:
        team_id = _poll_team_operation(access_token, location) or team_id
    elif "teams(" in location and not team_id:
        start = location.find("teams('") + len("teams('")
        end = location.find("')", start)
        if end > start:
            team_id = location[start:end]

    if not team_id:
        # New teams can take a while to appear in joinedTeams after async create.
        for wait in (3, 5, 8, 10, 15):
            time.sleep(wait)
            team_id = find_joined_team_id_by_name(access_token, display_name) or ""
            if team_id:
                break

    if not team_id:
        raise RuntimeError("Team created but team id could not be resolved")
    return team_id


def ensure_aidl_team(access_token: str, preferred: str = "") -> str | None:
    """
    Resolve the AIDL Microsoft Team id:
    1) The organization's own team, or the MS_AIDL_TEAM_ID override, if still accessible
    2) Else find joined team named MS_AIDL_TEAM_NAME (default "AIDL")
    3) Else create that team (when MS_AIDL_AUTO_CREATE_TEAM is true)
    """
    override = (preferred or getattr(settings, "MS_AIDL_TEAM_ID", None) or "").strip()
    if override:
        if team_is_accessible(access_token, override):
            return override
        logger.warning(
            "MS_AIDL_TEAM_ID %s is missing or inaccessible; will find/create %s",
            override,
            _aidl_team_name(),
        )

    team_name = _aidl_team_name()
    try:
        team_id = find_joined_team_id_by_name(access_token, team_name)
        if team_id:
            return team_id
    except Exception as exc:  # noqa: BLE001
        logger.warning("list joined teams failed: %s", exc)

    auto_create = getattr(settings, "MS_AIDL_AUTO_CREATE_TEAM", True)
    if not auto_create:
        return None

    try:
        return create_aidl_team(access_token, team_name)
    except Exception as exc:  # noqa: BLE001
        detail = ""
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            detail = exc.response.text[:500]
        logger.warning("create AIDL team failed: %s %s", exc, detail)
        return None


def _list_channels_with_retry(
    access_token: str,
    team_id: str,
    *,
    attempts: int = 12,
    delay_sec: int = 3,
) -> tuple[list, bool]:
    """
    List channels for a team. Returns (channels, team_still_exists).
    Retries while Microsoft finishes provisioning a newly created team.
    """
    for attempt in range(attempts):
        try:
            return list_team_channels(access_token, team_id), True
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code in {403, 404}:
                if team_is_accessible(access_token, team_id):
                    logger.info(
                        "channels not ready yet for team %s (attempt %s/%s)",
                        team_id,
                        attempt + 1,
                        attempts,
                    )
                    time.sleep(delay_sec)
                    continue
                return [], False
            logger.warning(
                "list channels attempt %s/%s failed for team %s: %s",
                attempt + 1,
                attempts,
                team_id,
                exc,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "list channels attempt %s/%s failed for team %s: %s",
                attempt + 1,
                attempts,
                team_id,
                exc,
            )
        time.sleep(delay_sec)
    if team_is_accessible(access_token, team_id):
        return [], True
    return [], False


def ensure_aidl_channel(access_token: str, email: str = "", team_id: str = "") -> dict | None:
    """
    Ensure Team "AIDL" exists (or MS_AIDL_TEAM_ID), then ensure channel
    "aidl dashboard" inside it. Returns deep-link payload or None on failure.
    Re-creates team/channel after manual deletion on reconnect/login.
    """
    if not access_token:
        return None

    try:
        team_id = ensure_aidl_team(access_token, team_id)
        if not team_id:
            logger.warning(
                "AIDL team not available (set MS_AIDL_TEAM_ID or enable auto-create + Team.Create)"
            )
            return None

        channel_name = _aidl_channel_name()
        channels, team_still_exists = _list_channels_with_retry(access_token, team_id)

        if not team_still_exists:
            logger.warning("AIDL team %s is gone; creating a fresh team", team_id)
            team_id = ensure_aidl_team(access_token)
            if not team_id:
                return None
            channels, team_still_exists = _list_channels_with_retry(access_token, team_id)
            if not team_still_exists:
                return None

        match = next(
            (
                c
                for c in channels
                if (c.get("displayName") or "").strip().lower() == channel_name.lower()
                and (c.get("displayName") or "").strip().lower() != "general"
            ),
            None,
        )
        channel_just_created = False
        if match is None:
            created = create_team_channel(access_token, team_id, channel_name)
            channel_id = created.get("id") or ""
            channel_name = created.get("displayName") or channel_name
            channel_just_created = True
        else:
            channel_id = match.get("id") or ""
            channel_name = match.get("displayName") or channel_name

        if not channel_id:
            logger.warning("AIDL channel ensure: missing channel id for team %s", team_id)
            return None

        teams_url = build_channel_deep_link(
            team_id=team_id,
            channel_id=channel_id,
            channel_name=channel_name,
            tenant_id=settings.MS_TENANT_ID or "",
            email=email,
        )

        # Lazy import avoids circular dependency with teams_channel_tabs.
        from .teams_channel_tabs import (
            build_home_tab_deep_link,
            ensure_aidl_channel_tabs,
        )

        # Always call this — when MS_AIDL_INSTALL_CHANNEL_TABS is off it
        # cleans up any AIDL tabs already on the channel instead of a no-op.
        tab_info = ensure_aidl_channel_tabs(
            access_token,
            team_id=team_id,
            channel_id=channel_id,
            channel_name=channel_name,
            channel_just_created=channel_just_created,
        )

        home_web_url = ((tab_info or {}).get("home_web_url") or "").strip()
        home_tab_url = build_home_tab_deep_link(
            team_id=team_id,
            channel_id=channel_id,
            tenant_id=settings.MS_TENANT_ID or "",
            email=email,
            home_web_url=home_web_url,
        )

        # VaptFix-style: land on channel Posts (Adaptive Card lives here),
        # not website tabs that open HTML in an external browser.
        land_on_posts = getattr(settings, "MS_AIDL_LAND_ON_POSTS", True)
        primary_url = teams_url if land_on_posts else home_tab_url

        return {
            "team_id": team_id,
            "team_name": _aidl_team_name(),
            "channel_id": channel_id,
            "channel_name": channel_name,
            "teams_url": primary_url,
            "home_tab_url": home_tab_url,
            "channel_posts_url": teams_url,
            "channel_tabs": tab_info,
            "channel_just_created": channel_just_created,
            "landed_on": "posts" if land_on_posts else "home_tab",
        }
    except requests.HTTPError as exc:
        detail = ""
        try:
            detail = exc.response.text[:500] if exc.response is not None else ""
        except Exception:  # noqa: BLE001
            detail = str(exc)
        logger.warning("AIDL team/channel ensure failed: %s %s", exc, detail)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("AIDL team/channel ensure failed: %s", exc)
        return None


def resolve_teams_url(
    *,
    email: str = "",
    ms_access_token: str = "",
    team_id: str = "",
    channel_id: str = "",
    channel_name: str = "",
) -> str:
    """Prefer live Graph ensure; avoid stale deleted team/channel ids."""
    if ms_access_token:
        ensured = ensure_aidl_channel(ms_access_token, email=email)
        if ensured and ensured.get("teams_url"):
            return ensured["teams_url"]

    name = (channel_name or _aidl_channel_name()).strip()
    tid = (team_id or getattr(settings, "MS_AIDL_TEAM_ID", None) or "").strip()
    cid = (channel_id or "").strip()

    if tid and cid:
        # Prefer Posts deep link so Adaptive Card UI opens inside Teams.
        if getattr(settings, "MS_AIDL_LAND_ON_POSTS", True):
            return build_channel_deep_link(
                team_id=tid,
                channel_id=cid,
                channel_name=name,
                tenant_id=settings.MS_TENANT_ID or "",
                email=email,
            )
        from .teams_channel_tabs import build_home_tab_deep_link

        return build_home_tab_deep_link(
            team_id=tid,
            channel_id=cid,
            tenant_id=settings.MS_TENANT_ID or "",
            email=email,
        )

    return build_teams_launch_url(email)


def seal_refresh_token(token: str) -> str:
    """Refresh tokens are encrypted in the database."""
    from .slack_client import encrypt_token

    return encrypt_token(token)


def open_refresh_token(stored: str) -> str:
    """Tokens saved before encryption are returned as they are."""
    from cryptography.fernet import InvalidToken

    from .slack_client import _fernet

    if not stored:
        return ""
    try:
        return _fernet().decrypt(stored.encode()).decode()
    except (InvalidToken, ValueError):
        return stored


def refresh_graph_token(refresh_token: str, scopes: list[str] | None = None) -> dict:
    """
    Mint a fresh Graph access token from a stored refresh token (requires the
    "offline_access" scope at original login) — used for backend-initiated
    Graph calls (e.g. adding an invited teammate to the Team) that happen
    outside any request from that user's own browser.
    Returns the MSAL result dict; check "access_token" / "error".
    """
    if not refresh_token:
        return {"error": "missing_refresh_token"}
    app = _msal_app()
    return app.acquire_token_by_refresh_token(refresh_token, scopes=scopes or settings.MS_SCOPES)


def get_access_token_for_user(user, scopes: list[str] | None = None) -> str:
    """Mint a fresh Graph access token from an AIDLUser's stored refresh
    token, for backend-initiated Graph calls that happen with no browser
    session open (invite emails, scheduled card sends, ...). Keeps the
    rotated refresh token current so the next call doesn't fail once the
    old one expires. Returns "" if the user has none stored (hasn't logged
    in since offline_access was added) or the refresh fails."""
    refresh_token = open_refresh_token(getattr(user, "ms_refresh_token", "") or "")
    if not refresh_token:
        return ""
    token_result = refresh_graph_token(refresh_token, scopes)
    access_token = token_result.get("access_token") if isinstance(token_result, dict) else ""
    if not access_token:
        logger.warning(
            "refresh graph token failed for %s: %s",
            getattr(user, "email", ""),
            (token_result or {}).get("error_description") or (token_result or {}).get("error"),
        )
        return ""

    new_refresh = token_result.get("refresh_token")
    if new_refresh and new_refresh != refresh_token:
        user.ms_refresh_token = seal_refresh_token(new_refresh)
        user.save(update_fields=["ms_refresh_token", "updated_at"])

    return access_token


def resolve_user_by_email(access_token: str, email: str) -> dict | None:
    """Look up a same-tenant user's Azure AD object id by email/UPN. Tries a
    direct UPN lookup first (works when email == UPN, the common case), then
    falls back to filtering by mail (covers a different UPN/email pair)."""
    if not access_token or not email:
        return None
    headers = _graph_headers(access_token)
    select = {"$select": "id,displayName,mail,userPrincipalName"}
    try:
        response = requests.get(
            f"{GRAPH_BASE}/users/{quote(email)}",
            headers=headers,
            params=select,
            timeout=20,
        )
        if response.status_code == 200:
            return response.json()
        if response.status_code not in (400, 404):
            response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve user by UPN failed for %s: %s", email, exc)

    try:
        response = requests.get(
            f"{GRAPH_BASE}/users",
            headers=headers,
            params={**select, "$filter": f"mail eq '{email}'"},
            timeout=20,
        )
        response.raise_for_status()
        results = response.json().get("value") or []
        return results[0] if results else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve user by mail filter failed for %s: %s", email, exc)
        return None


def send_mail_via_graph(
    access_token: str,
    *,
    to_email: str,
    subject: str,
    body_text: str = "",
    body_html: str = "",
) -> dict:
    """Send an email from the signed-in admin's own mailbox via Graph
    (/me/sendMail), so invites land directly in the recipient's Outlook/Teams
    mailbox instead of going through a separate SMTP account. Requires the
    delegated Mail.Send scope + admin consent.

    Prefer body_html for anything containing a link: a plain-text body has no
    real <a href>, so Exchange/Defender Safe Links has nothing to rewrite at
    delivery time — Outlook's client-side auto-linkification then sends the
    click through safelink.html with url=null, landing on "We can't check the
    safety of this website right now" instead of the real link."""
    if not access_token or not to_email:
        return {"ok": False, "error": "missing_params"}
    url = f"{GRAPH_BASE}/me/sendMail"
    body = (
        {"contentType": "HTML", "content": body_html}
        if body_html
        else {"contentType": "Text", "content": body_text}
    )
    payload = {
        "message": {
            "subject": subject,
            "body": body,
            "toRecipients": [{"emailAddress": {"address": to_email}}],
        },
        "saveToSentItems": "true",
    }
    try:
        response = requests.post(
            url,
            headers=_graph_headers(access_token),
            json=payload,
            timeout=30,
        )
        if response.status_code >= 400:
            detail = (response.text or "")[:500]
            logger.warning("graph sendMail HTTP %s: %s", response.status_code, detail)
            return {"ok": False, "error": f"graph_http_{response.status_code}", "detail": detail}
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        logger.warning("graph sendMail failed: %s", exc)
        return {"ok": False, "error": "exception", "detail": str(exc)}


def add_team_member(access_token: str, *, team_id: str, aad_user_id: str) -> dict:
    """Add an existing tenant user (by Azure AD object id) to a Team as a
    regular member (not owner).  Tries the Teams conversation-member endpoint
    first; on a permission error falls back to the Group members endpoint
    (needs Group.ReadWrite.All, which is already consented)."""
    if not access_token or not team_id or not aad_user_id:
        return {"ok": False, "error": "missing_params"}
    headers = _graph_headers(access_token)

    def _already(detail: str) -> bool:
        low = detail.lower()
        return "already exist" in low or "duplicate" in low

    # --- attempt 1: Teams conversation-member endpoint ---
    url = f"{GRAPH_BASE}/teams/{team_id}/members"
    payload = {
        "@odata.type": "#microsoft.graph.aadUserConversationMember",
        "roles": [],
        "user@odata.bind": f"https://graph.microsoft.com/v1.0/users('{aad_user_id}')",
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        if response.status_code < 400:
            return {"ok": True, "member": response.json() if response.content else {}}
        detail = (response.text or "")[:500]
        if _already(detail):
            return {"ok": True, "already_member": True}
        logger.warning("add team member (teams endpoint) HTTP %s: %s", response.status_code, detail)
    except Exception as exc:  # noqa: BLE001
        logger.warning("add team member (teams endpoint) failed: %s", exc)
        detail = str(exc)

    # --- attempt 2: Group members/$ref (uses Group.ReadWrite.All) ---
    group_url = f"{GRAPH_BASE}/groups/{team_id}/members/$ref"
    group_payload = {"@odata.id": f"https://graph.microsoft.com/v1.0/directoryObjects/{aad_user_id}"}
    try:
        resp2 = requests.post(group_url, headers=headers, json=group_payload, timeout=30)
        if resp2.status_code < 400 or resp2.status_code == 204:
            return {"ok": True, "member": {}, "via": "group"}
        detail2 = (resp2.text or "")[:500]
        if _already(detail2):
            return {"ok": True, "already_member": True}
        logger.warning("add team member (group endpoint) HTTP %s: %s", resp2.status_code, detail2)
        return {"ok": False, "error": f"graph_http_{resp2.status_code}", "detail": detail2}
    except Exception as exc:  # noqa: BLE001
        logger.warning("add team member (group endpoint) failed: %s", exc)
        return {"ok": False, "error": "exception", "detail": str(exc)}
