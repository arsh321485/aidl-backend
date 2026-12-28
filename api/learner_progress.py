"""A learner's own progress: how many of the cards they've been sent they have acknowledged, and how many are
still waiting for them. Shown to the learner in Slack's Home tab, the Teams private chat and the Teams page.

What counts is what has actually reached the person so far, so the bar can reach 100% and a new card moves it back
a little. Cards still to come later in the year are not "pending" (that would show 1% for months):
  * Traffic Light Check and Highway Code (always the two),
  * every policy card sent so far,
  * every awareness card sent to them,
  * the AI-policy awareness cards approved for them (only once they hold their licence).
Nothing here changes anything: it only reads."""

from .models import Acknowledgement, AIDLUser, Organization, PackageDelivery

BAR_WIDTH = 10


def summary(member: AIDLUser, org: Organization) -> dict:
    from . import aup_store, policy_awareness
    from .licensing import ONBOARDING_REQUIREMENTS, acknowledged_items

    uid = str(member.pk)
    onboarding_done = len(acknowledged_items(member, org) & set(ONBOARDING_REQUIREMENTS))
    policy_total = len(aup_store.required_points(org))
    policy_done = len(aup_store.points_accepted(member, org))

    sent = list(PackageDelivery.objects.filter(user_id=uid, status=PackageDelivery.Status.SENT))
    awareness_total, awareness_done = len(sent), sum(1 for r in sent if r.acked_at)

    paw_total = paw_done = 0
    if member.licence_issued:
        wanted = {f"paw_{c['id']}" for c in policy_awareness.approved(org)}
        paw_total = len(wanted)
        paw_done = len(wanted & set(Acknowledgement.objects.filter(user_id=uid, item__startswith="paw_")
                                    .values_list("item", flat=True)))

    total = len(ONBOARDING_REQUIREMENTS) + policy_total + awareness_total + paw_total
    done = onboarding_done + policy_done + awareness_done + paw_done
    return {"done": done, "total": total, "pending": total - done,
            "percent": round(100 * done / total) if total else 0,
            "complete": bool(total) and done == total}


def team_counts(org: Organization, members) -> dict[str, dict]:
    """Per person, for the admin's Team progress page and the coverage export:
    ai_done / ai_total    the "From your AI policy" cards they acknowledged / that were approved for them
                          (they only get these once they hold the licence),
    aw_done / aw_received the awareness-library cards they acknowledged / that were sent to them."""
    from . import policy_awareness

    members = list(members)
    ids = [str(m.pk) for m in members]
    approved = {c["id"] for c in policy_awareness.approved(org)}
    out = {i: {"ai_done": 0, "ai_total": 0, "aw_done": 0, "aw_received": 0} for i in ids}
    for m in members:
        if m.licence_issued:
            out[str(m.pk)]["ai_total"] = len(approved)
    for row in PackageDelivery.objects.filter(user_id__in=ids, status=PackageDelivery.Status.SENT):
        out[row.user_id]["aw_received"] += 1
        out[row.user_id]["aw_done"] += bool(row.acked_at)
    for uid, item in Acknowledgement.objects.filter(user_id__in=ids, item__startswith="paw_").values_list("user_id", "item"):
        if item[4:] in approved:
            out[uid]["ai_done"] += 1
    return out


def history(member: AIDLUser, org: Organization) -> list[dict]:
    """The cards this person has finished, newest first, each with its picture, so they can look one up again.
    View only: nothing here can be pressed."""
    from . import aup_store, card_image, policy_awareness
    from .card_ack import card_title
    from .licensing import item_version
    from .policy_cards import short

    uid = str(member.pk)
    current = aup_store.required_points(org)
    rows = []

    def add(kind, title, at):
        rows.append({"title": title, "at": at, "image": card_image.image_url(kind, org)})

    for a in Acknowledgement.objects.filter(user_id=uid):
        if a.item == "traffic_light" and a.version == item_version(org, a.item):
            add("traffic_light", "Traffic Light Check", a.created_at)
        elif a.item == "highway_code" and a.version == item_version(org, a.item):
            add("highway_code", "The Highway Code", a.created_at)
        elif aup_store.is_point_item(a.item):
            n = int(a.item[4:])
            if current.get(n) == a.version:  # an older version of that card isn't the one in force
                add(f"aup-{n}", f"Policy card: {short(org, n)}", a.created_at)
        elif a.item.startswith("paw_"):
            card = policy_awareness.by_id(a.item[4:])
            if card is not None:
                add(f"paw-{card['id']}", f"AI awareness: {card['title']}", a.created_at)
    for r in PackageDelivery.objects.filter(user_id=uid, status=PackageDelivery.Status.SENT, acked_at__isnull=False):
        add(f"pkg-{r.card_no}", card_title(r.card_no), r.acked_at)
    return sorted(rows, key=lambda r: r["at"], reverse=True)


def bar(percent: int, width: int = BAR_WIDTH) -> str:
    """████░░░░░░ as text, for places that can't draw a bar (Slack, a chat line)."""
    filled = max(0, min(width, round(width * percent / 100)))
    return "█" * filled + "░" * (width - filled)


def line(p: dict) -> str:
    """One readable line: '7 of 9 cards acknowledged · 2 pending · 78%'."""
    text = f"{p['done']} of {p['total']} cards acknowledged"
    if p["pending"]:
        text += f" · {p['pending']} pending"
    return f"{text} · {p['percent']}%"
