"""Let Microsoft Teams show AIDL's Teams pages (/api/teams/app/) inside a channel tab.

Every other page keeps X-Frame-Options: DENY. These pages may be framed by
Teams only (Content-Security-Policy frame-ancestors), not by any other site.
Listed after XFrameOptionsMiddleware, so it sees the response first.

Two more things the tab's sign-in needs:
* The sign-in window must stay connected to the tab that opened it: with Django's default
  Cross-Origin-Opener-Policy (same-origin) the browser cuts them apart, and Teams takes the window for
  closed ("cancelled"). Every page and redirect that window goes through sends unsafe-none.
* Browsers that block other sites' cookies (private windows, Safari, strict settings) keep a framed
  page's cookies only when they are Partitioned: TeamsCookieMiddleware, listed before CsrfViewMiddleware.
"""

from http import cookies

from django.conf import settings

# Python 3.13's cookies don't know the attribute yet (3.14's do).
cookies.Morsel._reserved.setdefault("partitioned", "Partitioned")
cookies.Morsel._flags.add("partitioned")

TEAMS_PREFIX = "/api/teams/app/"
SIGNIN_CALLBACKS = ("/api/auth/teams/callback/", "/api/admin/users/microsoft-teams/callback/")
TAB_COOKIE = "aidl_teams_tab"  # the tab's own sign-in (teams_portal.set_tab_session)
FRAME_ANCESTORS = ("'self' https://teams.microsoft.com https://*.teams.microsoft.com https://teams.live.com "
                   "https://*.teams.live.com https://*.cloud.microsoft https://*.office.com https://*.skype.com")


class TeamsFrameMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith(TEAMS_PREFIX):
            response.xframe_options_exempt = True
            response["Content-Security-Policy"] = f"frame-ancestors {FRAME_ANCESTORS}"
        if request.path.startswith((TEAMS_PREFIX, *SIGNIN_CALLBACKS)):
            response["Cross-Origin-Opener-Policy"] = "unsafe-none"
        return response


class TeamsCookieMiddleware:
    """On the Teams pages: the CSRF cookie and the tab's sign-in cookie are Partitioned."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith(TEAMS_PREFIX):
            for name in (settings.CSRF_COOKIE_NAME, TAB_COOKIE):
                if name in response.cookies and response.cookies[name]["secure"]:
                    response.cookies[name]["partitioned"] = True
        return response
