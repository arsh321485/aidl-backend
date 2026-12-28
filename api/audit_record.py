"""The audit record: one line for each person and each thing they agree to (Progress → "Record for an audit").

For an admin: everyone on the team, and people who left after agreeing to something. For a department lead: their
own department. Dates are UTC, YYYY-MM-DD.
"""

from __future__ import annotations

import csv
import io
import json

from .models import Acknowledgement, AIDLUser, CardApproval, Organization

ITEMS = (("traffic_light", "Traffic Light Check"), ("highway_code", "The Highway Code"))


def _day(value) -> str:
    """YYYY-MM-DD from a datetime or a stored ISO time."""
    return (value.isoformat() if hasattr(value, "isoformat") else str(value or ""))[:10]


def _checks(member: AIDLUser) -> dict:
    try:
        data = json.loads(member.quick_checks or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _quick(check) -> str:
    if not isinstance(check, dict):
        return ""
    return "Right first time" if check.get("first") else "Right after another try"


def _held(member: AIDLUser, org: Organization) -> bool:
    """On hold until they agree to something new (licensing.is_held)."""
    from . import licensing

    check = getattr(licensing, "is_held", None)
    return bool(check and check(member, org))


def _licence_status(member: AIDLUser, org: Organization) -> str:
    from .licensing import licence_status

    if member.slack_left_at:
        return "Left"
    if not member.licence_issued:
        return "No licence yet"
    if licence_status(member) == "EXPIRED":
        return "Expired"
    return "On hold" if _held(member, org) else "Valid"


def _traffic_version(org: Organization) -> str:
    try:
        from . import traffic_lights
    except ImportError:
        return "v1"
    return traffic_lights.version(org)


def _items(org: Organization) -> list[dict]:
    """What people agree to today: {item, label, version (as stored), shown, approved}."""
    from .aup_store import due_cards, point_item
    from .licensing import ACK_VERSION

    approved = dict(CardApproval.objects.filter(organization_id=str(org.pk), status=CardApproval.Status.APPROVED,
                                                card_key__in=[i for i, _l in ITEMS]).values_list("card_key", "decided_at"))
    version = {"traffic_light": _traffic_version(org), "highway_code": ACK_VERSION}
    out = [{"item": item, "label": label, "version": version[item], "shown": version[item].removeprefix("v"),
            "approved": _day(approved.get(item))} for item, label in ITEMS]
    for n, card in sorted(due_cards(org).items()):
        out.append({"item": point_item(n), "label": f"Policy {n}. {card['title']}", "version": card["version"],
                    "shown": f"{card.get('number') or 1} ({card['version']})",
                    "approved": _day(card.get("sent_at") or card.get("send_on"))})
    return out


def rows(org: Organization, viewer: AIDLUser | None = None) -> list[list[str]]:
    """The heading row, then the record. Without `viewer`: everyone."""
    from .editions import jobs
    from .licensing import learners, removed_learners
    from .programme import team

    with_job = bool(jobs(org))
    out = [["Organization", "Name", "Email", *(["Job"] if with_job else []), "Department", "Item", "Current version",
            "Version approved on", "Status", "Agreed version", "Agreed on", "Quick check", "Licence number",
            "Licence status", "Licence valid until", "Left on", "How they agreed"]]
    people = list(learners(org) if viewer is None else team(org, viewer))
    if viewer is None or (viewer.role == AIDLUser.Role.ADMIN and str(viewer.organization_id) == str(org.pk)):
        people += list(removed_learners(org))
    agreed: dict[str, dict[str, list[Acknowledgement]]] = {}
    for ack in Acknowledgement.objects.filter(user_id__in=[str(p.pk) for p in people]).order_by("created_at"):
        agreed.setdefault(ack.user_id, {}).setdefault(ack.item, []).append(ack)
    items = _items(org)
    for person in sorted(people, key=lambda p: (p.full_name or p.email).casefold()):
        acks = agreed.get(str(person.pk), {})
        if person.slack_left_at and not acks:
            continue  # left before agreeing to anything: nothing to record
        checks, status = _checks(person), _licence_status(person, org)
        for it in items:
            mine = acks.get(it["item"], [])
            if person.slack_left_at and not mine and it["item"].startswith("aup_"):
                continue
            now = next((a for a in mine if a.version == it["version"]), None)
            ack = now or (mine[-1] if mine else None)
            out.append([org.name, person.full_name or "", person.email or "", *([person.job] if with_job else []),
                        person.department, it["label"], it["shown"], it["approved"],
                        "Agreed" if now else "Agreed to an older version" if ack else "Not yet",
                        it["shown"] if now else ack.version.removeprefix("v") if ack else "",
                        _day(ack.created_at) if ack else "", _quick(checks.get(it["item"])), person.licence_number or "",
                        status, _day(person.licence_expires_at), _day(person.slack_left_at), "On their own screen"])
    return out


def _safe(value) -> str:
    """A cell a spreadsheet can't run as a formula."""
    text = str(value if value is not None else "")
    return "'" + text if text.lstrip(" ").startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text


def csv_text(org: Organization, viewer: AIDLUser | None = None) -> str:
    """The record as a file. It starts with a byte order mark, so Excel reads names with accents correctly."""
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows([[_safe(v) for v in row] for row in rows(org, viewer)])
    return "\ufeff" + out.getvalue()
