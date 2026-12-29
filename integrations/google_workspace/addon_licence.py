"""The provisional licence: what staff get as soon as they've made their avatar, before any card is read.

The same picture as in Slack and Teams (api.licence_image.provisional_png). Only a picture: nothing is issued and no
licence seat is used until every card is done (api.licensing.issue_licence_if_ready).
"""

from __future__ import annotations

from api.licence_image import provisional_png  # noqa: F401  (addon.py and views.py draw it from here)
from api.models import AIDLUser


def is_provisional(user: AIDLUser) -> bool:
    return bool(user.avatar_data) and not user.licence_issued
