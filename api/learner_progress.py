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
    onboarding_done = len(acknowledged_items(member) & set(ONBOARDING_REQUIREMENTS))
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
