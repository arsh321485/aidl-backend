"""The Traffic Light Check with the organization's own data types (paid plans).

The admin edits a draft and approves it; people always read the approved version. Approving a changed card makes a new
version, which everyone reads again: Acknowledgement "traffic_light" at version(org). Everyone starts on "v1", the
version people agreed to before own data types existed.

Kept in Organization.programme (JSON) under "traffic_lights":
    {"draft": {r, a, g}, "own": {r, a, g}, "version": 2, "approved_at": ISO time, "approved_by": admin id}
"""

from __future__ import annotations

import json

from django.utils import timezone

from .models import Acknowledgement, AIDLUser, Organization

KEY = "traffic_lights"
MAX_LENGTH = 80
LIGHTS = {"r": "red", "a": "amber", "g": "green"}
# What the standard card already lists.
STANDARD = {
    "company": {
        "r": ["Passwords, PINs and sign-in codes", "Bank, card and ID numbers", "Health or biometric data"],
        "a": ["Internal documents and meeting notes", "Customer or staff details", "Contracts and client work"],
        "g": ["General questions and explanations", "Public articles to summarise", "Ideas and first drafts"]},
    "hospital": {
        "r": ["Names, dates of birth and record numbers", "Photos, scans, results and notes",
              "Passwords, staff and payment records"],
        "a": ["A case with every identifier removed", "Rotas, policies and meeting notes",
              "Advice that a professional will check"],
        "g": ["Published guidance to explain", "Ideas for teaching and posters", "Public leaflets to simplify"]},
}


def _programme(org: Organization | None) -> dict:
    try:
        data = json.loads((org.programme if org is not None else "") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _load(org: Organization | None) -> dict:
    return _programme(org).get(KEY) or {}


def _change(org: Organization, change) -> dict:
    """Apply change(data) to what is stored now, so two admins saving at once don't undo each other."""
    for _ in range(5):
        org.refresh_from_db(fields=["programme"])
        before, programme = org.programme, _programme(org)
        data = change(dict(programme.get(KEY) or {}))
        programme[KEY] = data
        after = json.dumps(programme, ensure_ascii=False)
        if Organization.objects.filter(pk=org.pk, programme=before).update(programme=after):
            org.programme = after
            return data
    raise ValueError("Someone else is changing this card. Try again.")


def _lists(value: dict | None) -> dict[str, list[str]]:
    return {k: list((value or {}).get(k) or []) for k in LIGHTS}


def allowed(org: Organization | None) -> bool:
    from .plans import plan_key

    return org is not None and plan_key(org) in ("basic", "enterprise")


def _paid_only(org: Organization) -> None:
    if not allowed(org) and org.sector == "school":
        raise ValueError("With the School plan you can add your own data types to red, amber and green.")
    if not allowed(org):
        raise ValueError("With Basic or Advanced you can add your own data types to red, amber and green. "
                         "The Trial uses the standard card.")


def own(org: Organization | None) -> dict[str, list[str]]:
    """The approved own data types: what people read."""
    return _lists(_load(org).get("own"))


def draft(org: Organization | None) -> dict[str, list[str]]:
    data = _load(org)
    return _lists(data.get("draft", data.get("own")))


def version(org: Organization | None) -> str:
    return f"v{int(_load(org).get('version') or 1)}"


def approved_at(org: Organization | None) -> str:
    """When this version was approved (ISO time), "" for the card everyone started on."""
    return _load(org).get("approved_at") or ""


def is_edited(org: Organization | None) -> bool:
    """The draft differs from what people read."""
    return draft(org) != own(org)


def standard_of(org: Organization) -> dict[str, list[str]]:
    """What is already on this edition's card, light by light."""
    if org.sector == "school":
        from . import editions

        return {k: list(light[4]) for k, light in zip(LIGHTS, editions.school()["words"]["lights"], strict=True)}
    return STANDARD["hospital" if org.sector == "hospital" else "company"]


def save_draft(org: Organization, values: dict) -> dict[str, list[str]]:
    """Save {"r": [...], "a": [...], "g": [...]}. Raises ValueError with a sentence to show."""
    _paid_only(org)
    standard = standard_of(org)
    where = {text.casefold(): name for k, name in LIGHTS.items() for text in standard[k]}
    clean: dict[str, list[str]] = {k: [] for k in LIGHTS}
    for k, name in LIGHTS.items():
        for text in (values or {}).get(k) or []:
            text = " ".join(str(text).split())
            if not text:
                continue
            if len(text) > MAX_LENGTH:
                raise ValueError(f"Keep each data type under {MAX_LENGTH} characters.")
            if text.casefold() in where:
                raise ValueError(f"\"{text}\" is already under {where[text.casefold()]}.")
            where[text.casefold()] = name
            clean[k].append(text)
    _change(org, lambda data: {**data, "draft": clean})
    return clean


def approve(org: Organization, admin: AIDLUser | None) -> int:
    """Approve the draft and send it. Returns the version number: a new one only when the card had been approved before
    (people may have read it) and really changed."""
    from . import card_approval, employee_flow
    from .admin_setup import started
    from .slack_modals import in_background

    _paid_only(org)
    again = (card_approval.is_approved(org, "traffic_light")
             or Acknowledgement.objects.filter(organization_id=str(org.pk), item="traffic_light").exists())
    old = version(org)

    def change(data: dict) -> dict:
        new, now = _lists(data.get("draft", data.get("own"))), _lists(data.get("own"))
        data.pop("draft", None)
        if new == now:
            return data
        return {**data, "own": new, "version": int(data.get("version") or 1) + again,
                "approved_at": timezone.now().isoformat(), "approved_by": str(admin.pk) if admin else ""}

    if is_edited(org):
        _change(org, change)
    card_approval.approve_onboarding(org, "traffic_light", admin)
    if started(org):
        if version(org) != old:
            in_background(employee_flow.send_traffic_light_again, org)
        elif not again:
            in_background(employee_flow.post_waiting_cards, org, "traffic_light")
    return int(version(org)[1:])
