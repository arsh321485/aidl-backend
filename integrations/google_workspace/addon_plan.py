"""The Admin Center's "Your plan" card: the current plan and its seats, every plan with its price and what it
includes, and a cost calculator. Choosing a plan opens a summary card; paying happens on AIDL's plans page
(Gmail cards can't take payments).

    view(user, org, people)        the sections of "Your plan" (addon_admin.view)
    choose_card(user, org, plan)   "Choose Advanced": what it costs for this team, and the link to pay
"""

from __future__ import annotations

import re

from api import billing, editions, plans, trial
from api.models import AIDLUser, Organization

from . import addon as ui

MAX_PEOPLE = 100_000


def _yearly(price: str) -> float | None:
    """The number in "$6 per user / year"; None when the price isn't one ("Free", "Price on request")."""
    m = re.match(r"\$\s*(\d+(?:\.\d+)?)", price)
    return float(m.group(1)) if m else None


def _money(amount: float) -> str:
    return f"${amount:,.0f}" if amount == int(amount) else f"${amount:,.2f}"


def _count(value, default: int) -> int:
    try:
        return max(1, min(MAX_PEOPLE, int(str(value).strip().replace(",", ""))))
    except ValueError:
        return default


def _people(n: int) -> str:
    return f"{n:,} {'person' if n == 1 else 'people'}"


def _points(org: Organization, plan: str) -> list[str]:
    from api import aup_store, editions
    from api import policy_cards as pc

    if editions.is_school(org):  # the prototype's list, without what isn't in Gmail (student cards, Slack and Teams)
        return [p for p in editions.school()["words"]["plan"] if not re.search(r"[Ss]tudent (driving|licence)|Slack", p)] + [
            "Works inside Gmail"]
    total = aup_store.point_count(org)
    cards = plans.total_cards(plan)
    topics = len(plans.categories(org))
    hospital = editions.is_hospital(org)
    kind, by_job = ("hospital awareness", ["Cards chosen for each job"]) if hospital else ("awareness", [])
    if plan == "trial":
        return [f"{pc.trial_summary(org)['free']} of the {total} policy cards",
                "Traffic Light Check and Highway Code cards", f"{cards} {kind} cards", *by_job,
                "Licences last until the Trial ends"]
    a_week = len(plans.PLANS[plan]["schedule"]["days"])
    return [f"All {total} policy cards", "Traffic Light Check and Highway Code cards",
            "Your own policy file turned into cards", f"{cards} {kind} cards a year, {a_week} a week", *by_job,
            f"All {topics} topics" + (", on the days you choose" if plans.PLANS[plan].get("custom_schedule") else ""),
            f"Licences last {trial.org_licence_days()} days, then renew"]


def _plan_picture(org: Organization, p: dict) -> dict:
    """The plan drawn as a card (Google's cards have no boxes or colours). The alt text says all of it."""
    from . import addon_cards

    key = p["key"]
    price, _, per = p["price"].partition(" per ")
    per = f"per {per}" if per else ""
    if key == "trial":
        per = f"up to {plans.PLANS[key]['max_users']} people, {trial.trial_days()} days"
    points = _points(org, key)
    words = ", ".join(x for x in (p["label"], p["price"], per if key == "trial" else "",
                                  "your plan" if p["current"] else "") if x)
    return ui._image(addon_cards.plan_card(p["label"], price, per, tuple(points), bool(p["current"])),
                     f"{words}. {'. '.join(points)}.")


def _plan_section(org: Organization, p: dict) -> dict:
    key = p["key"]
    rows = [_plan_picture(org, p)]
    if p["current"]:
        pass  # the picture says "Your plan"; the days left are at the top
    elif p["available"]:
        rows.append(ui._buttons(ui._button(f"Choose {p['label']}", "plan_choose", filled=True, plan=key)))
    elif key != "trial":
        rows.append(ui._muted("To move to a smaller plan, contact the AIDL team."))
    return ui._section(rows)


def _cost_section(org: Organization, items: list[dict], people: str) -> dict | None:
    prices = [(p["label"], _yearly(p["price"])) for p in items if p["key"] != "trial"]
    prices = [(label, each) for label, each in prices if each is not None]
    if not prices:  # "Price on request": nothing to work out
        return None
    n = _count(people, plans.seat_holders(org).count() or 25)
    costs = " or ".join(f"<b>{ui._esc(label)} {_money(each * n)}</b>" for label, each in prices)
    return ui._section([
        {"textInput": {"name": "people", "label": "Number of staff" if editions.is_school(org) else "Number of people", "value": str(n)}},
        ui._buttons(ui._button("Work out the cost", "plan_cost")),
        ui._text(f"{costs} a year for {_people(n)}"),
    ], "🧮 Work out the cost")


def view(user: AIDLUser, org: Organization, people: str = "") -> list[dict]:
    items = billing.catalog(org)["plans"]
    return [s for s in (
        ui._section(ui._plan_rows(user, org)),
        *(_plan_section(org, p) for p in items),
        _cost_section(org, items, people),
        ui._section([ui._buttons(ui._button("See plans on the website", url=ui._plans_link(user)))]),
    ) if s]


def choose_card(user: AIDLUser, org: Organization, plan: str) -> dict | None:
    """None when this plan can't be chosen (unknown, the current one, or a smaller one)."""
    p = next((p for p in billing.catalog(org)["plans"] if p["key"] == plan), None)
    if p is None or p["current"] or not p["available"]:
        return None
    n = max(1, plans.seat_holders(org).count())
    each = _yearly(p["price"])
    cost = f"For your team of {n:,}, that is <b>{_money(each * n)} a year</b>." if each is not None else ""
    return ui._card(f"Choose {p['label']}", f"{org.name} · Admin", [
        ui._section([
            _plan_picture(org, p),
            ui._text(cost) if cost else None,
        ]),
        ui._section([
            ui._buttons(ui._button("Continue →", url=ui._plans_link(user), filled=True),
                        ui._button("Cancel", "open", v="plan", back="1")),
            ui._muted(f"AIDL's secure plans page opens in a new tab. Pick <b>{ui._esc(p['label'])}</b> there to finish. "
                      "Nothing is charged in Gmail."),
        ]),
    ])
