"""Slack screens for policy cards (policy_cards.py) — design
E:\\AIDL Policy Cards (Slack).html.

    Admin Center "Your AI policy"
      → the policy cards: approve every recommended card at once, or open one
        (sent · n agreed / goes out <day> / changed / Choose)
      → the card: its questions (the recommended answers are already picked),
        the approved AI tools and the data limit of each, "Your team will see"
        (redrawn on every change), When: today / pick a day → Approve
      → Sent, with a button to the next card that isn't approved yet
    "🏛 Your regulators" → About your company (once) → the Regulator card DM

Callbacks: aidl_policy_topics, aidl_policy_card, aidl_policy_sent,
aidl_company, aidl_regulators_view. Block ids on the card: q|<qid>[|<rev>], f|<option id>, l|<tool>,
tools_<rev>, paste_<rev>, when, day. Slack keeps what was typed for a block id, so an answer AIDL changes itself
gets a new <rev>.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta

from django.utils import timezone

from . import aup_banner, aup_builder, aup_store, policy_cards as pc, regulators
from .models import AIDLUser, Organization

TOPICS = "aidl_policy_topics"
CARD = "aidl_policy_card"
SENT = "aidl_policy_sent"
COMPANY = "aidl_company"
REGULATORS = "aidl_regulators_view"
_OPT_MAX = 75
_SPECIFY = re.compile(r"\s*\((?:please\s+)?specify[^)]*\)\s*", re.I)


def _text(t: str, n: int = 150) -> dict:
    return {"type": "plain_text", "text": t[:n], "emoji": True}


def _md(t: str) -> dict:
    return {"type": "mrkdwn", "text": t[:3000]}


def _ctx(t: str) -> dict:
    return {"type": "context", "elements": [_md(t)]}


def _modal(callback: str, title: str, blocks: list, *, submit: str = "", close: str = "Close", meta=None) -> dict:
    view = {"type": "modal", "callback_id": callback, "title": _text(title, 24), "close": _text(close, 24),
            "blocks": blocks[:100], "private_metadata": json.dumps(meta or {})}
    if submit:
        view["submit"] = _text(submit, 24)
    return view


def _meta(view: dict) -> dict:
    try:
        return json.loads(view.get("private_metadata") or "{}")
    except ValueError:
        return {}


def _keep(meta: dict) -> dict:
    return {k: v for k, v in meta.items() if k == "channel_id"}


def _banner(org: Organization, label: str, at: int | None = None) -> dict:
    """The brand strip: yellow = the topics already sent, at their own positions; outlined = the topic on
    screen (`at` = point number). Paid plans: every topic. Trial: only the topics it includes, so nobody
    thinks there are more cards to approve."""
    cards, total = sorted(aup_store.cards(org)), aup_store.point_count(org)
    if _trial(org):
        avail = pc.available(org)
        done = [avail.index(n) + 1 for n in cards if n in avail]
        return {"type": "image", "alt_text": "AI policy",
                "image_url": aup_banner.url(label, f"{len(done)} of {len(avail)} sent", org.name,
                                            avail.index(at) if at in avail else len(avail), len(avail), done=done)}
    return {"type": "image", "alt_text": "AI policy",
            "image_url": aup_banner.url(label, f"{len(cards)} of {total} sent", org.name,
                                        (at - 1) if at else total, total, done=cards)}


def _trial(org: Organization) -> bool:
    return any(pc.is_locked(org, n) for n in pc.topics(org))


def _tag(org: Organization, n: int) -> str:
    """"point 5" for paid plans; nothing on the Trial (its few topics, numbered by point, would read "point 8 of 2")."""
    return "" if _trial(org) else f"  ·  _point {n}_"


def position(org: Organization, n: int) -> str:
    """Where topic n is: "point 5 of 14", or on the Trial its place among the topics it includes ("topic 1 of 2")."""
    avail = pc.available(org)
    return f"topic {avail.index(n) + 1} of {len(avail)}" if _trial(org) and n in avail else f"point {n} of {aup_store.point_count(org)}"


# ---------- topics ----------

def topics_view(org: Organization, meta: dict, notice: str = "") -> dict:
    from .admin_setup import started
    from .aup_upload import can_upload

    a = aup_store.answers(org)  # once, not per topic
    answers, states, order = a["answers"], pc.statuses(org), pc.ordered(org)
    now = {n: pc.state(org, n, a) for n in order if not pc.is_locked(org, n)}
    blocks = [_banner(org, "Pick one topic · about 1 minute"),
              _md_section(_intro(org, now)) if _final(org) else
              _ctx(f"Your Trial includes {pc.trial_summary(org)['free']} policy topics. Choose the ones relevant to your organisation and send them to your team for acknowledgement."
                   if _trial(org) else
                   "Each topic is one short card your team agrees to. Send as many as you like, in any order.")]
    if notice:
        blocks.append(_ctx(notice))
    for need in pc.needs(org, a):
        blocks.append({**_md_section(f"⚠️ *{need['text']}*\nThe programme needs this."), "accessory": {
            "type": "button", "text": _text(need["button"]), "action_id": "aidl_pc_pick", "value": str(need["topic"])}})
    ready = to_approve(org, a, now)
    if len(ready) > 1:
        blocks.append({"type": "actions", "block_id": "aidl_pc_all", "elements": [_approve_all(org, len(ready), now)]})
    trial = any(pc.is_locked(org, n) for n in order)
    if trial:
        blocks.append({"type": "section", "text": _md("*✅ Included in your Trial*")})
    shown_paid, running = False, started(org)
    for n in order:
        if pc.is_locked(org, n):
            if not shown_paid:
                shown_paid = True
                blocks += [{"type": "divider"},
                           {"type": "section", "text": _md("*🔒 Unlock with a paid plan*  ·  "
                                                           f"{pc.trial_summary(org)['paid']} more topics\n"
                                                           "_Upgrade to give your team the full AI policy._")}]
            blocks.append({"type": "section", "block_id": f"topic_{n}",
                           "text": _md(f"🔒 {pc.icon(org, n)} *{pc.short(org, n)}*{_tag(org, n)}\n⭐ _Paid plan_"),
                           "accessory": {"type": "button", "text": _text("🔒 Upgrade to unlock"),
                                         "action_id": "aidl_pc_locked", "value": str(n)}})
            continue
        st = states.get(n) or {"state": "new"}
        if now[n] == "edited":
            line, label = "✏️ Changed since you approved it", "Edit"
        elif st["state"] == "sent":
            line, label = (f"✅ Sent · {st['agreed']} agreed" if running else "✅ Approved"), "Edit"
        elif st["state"] == "scheduled":
            line, label = f"🗓 Goes out {_day(st['send_on'])}", "Edit"
        else:
            qs = question_count(n, answers)
            line, label = f"Not approved yet · {qs} question{'s' if qs != 1 else ''}", "Choose"
        if trial and n in pc.free_topics(org):
            line += "  ·  🆓 _Free in your Trial_"
        btn = {"type": "button", "text": _text(label), "action_id": "aidl_pc_pick", "value": str(n)}
        if label == "Choose":
            btn["style"] = "primary"
        blocks.append({"type": "section", "block_id": f"topic_{n}",
                       "text": _md(f"{pc.icon(org, n)} *{pc.short(org, n)}*{_tag(org, n)}\n{line}"), "accessory": btn})
    extra = [{"type": "button", "text": _text("🏛 Your regulators"), "action_id": "aidl_regulators_open",
              "value": "regulators"}]
    if can_upload(org):
        extra.insert(0, {"type": "button", "text": _text("📤 Upload your own AUP instead"),
                         "action_id": "aidl_aup_upload_open", "value": "upload"})
    blocks += [{"type": "divider"}, {"type": "actions", "block_id": "aidl_pc_more", "elements": extra}]
    return _modal(TOPICS, "Your AI policy", blocks, meta=_keep(meta))


def _final(org: Organization) -> bool:
    """The question sets with a recommendation, a data limit for each tool and a named person (company, hospital)."""
    return aup_builder.is_points(aup_store.policy_set(org))


def _intro(org: Organization, now: dict[int, str]) -> str:
    done, rest = sum(s != "new" for s in now.values()), aup_store.point_count(org) - len(now)
    return (f"*{done} of {len(now)} policy cards approved*\nEvery card is ready, written with our recommended rules. "
            "Approve it as it is, or change a rule first."
            + (f" The other {rest} come with Basic or Advanced." if rest else ""))


def to_approve(org: Organization, a: dict, now: dict[int, str] | None = None) -> list[int]:
    """The cards "Approve all" covers: new or changed ones that don't need anything from the admin first."""
    now = now or {n: pc.state(org, n, a) for n in pc.available(org)}
    return [n for n, state in now.items() if state != "sent" and not pc.problems(n, a, org)]


def _approve_all(org: Organization, n: int, now: dict[int, str]) -> dict:
    again = " Cards you changed go out again, and everyone agrees to them again." if "edited" in now.values() else ""
    return {"type": "button", "text": _text(f"✅ Approve all {n} recommended cards"), "action_id": "aidl_pc_all",
            "value": "all", "style": "primary", "confirm": {
                "title": _text("Approve these cards?"), "confirm": _text("Approve"), "deny": _text("Not yet"),
                "text": _text(f"{n} policy cards are approved as they are now.{again}", 300)}}


def question_count(n: int, answers: dict) -> int:
    """How many things the topic asks: its questions, and the AI tools list when it is asked for."""
    qs = pc.questions(n, answers)
    return len(qs) + sum(pc.shows_tools(q, answers) for q in qs)


def _total(org: Organization) -> int:
    """Topics this organization can use: the free ones on the Trial, every one on a paid plan."""
    return len(pc.available(org))


def _day(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso
    return f"{d:%a} {d.day} {d:%b}"


# ---------- paid topics (Trial) ----------

# The Teams pages still show this fixed list; Slack uses perks(org), which counts this organization's own topics.
PERKS = ("All your policy topics, not just the Trial's",
         "Upload your own AUP and let AIDL turn it into cards",
         "Your company logo on every card and licence",
         "Up to 208 awareness cards a year, on a schedule you choose",
         "Licences valid for a full year, up to your plan's users")


def perks(org: Organization) -> list[str]:
    from . import editions, plans, trial

    noun = editions.noun(org)
    return [f"All {aup_store.point_count(org)} policy topics, not just {pc.trial_summary(org)['free']}",
            "Upload your own AUP and let AIDL turn it into cards",
            f"Your {noun}'s own data types on the Traffic Light Check",
            f"Your {noun}'s logo on every card and licence",
            f"Up to {plans.total_cards('enterprise')} awareness cards a year",
            f"Licences that last {trial.org_licence_days()} days, then renew with a few short cards"]


def locked_view(org: Organization, n: int, meta: dict, url: str = "") -> dict:
    """The popup a Trial admin gets from a paid topic: what it is, what a paid plan adds, one button."""
    blocks = [{"type": "header", "text": _text(f"🔒 {pc.short(org, n)} is on the paid plans")},
              _md_section(f"{pc.icon(org, n)} *{pc.short(org, n)}* is one of the *{pc.trial_summary(org)['paid']} extra policy topics* that "
                          "come with Basic and Advanced. Your Trial includes "
                          + " and ".join(f"*{t}*" for t in pc.trial_summary(org)["names"]) + "."),
              {"type": "divider"},
              _md_section("*⭐ What you unlock*\n" + "\n".join(f"•  {p}" for p in perks(org)))]
    preview = _preview(pc.lines(n, aup_store.answers(org, with_tools=False)))
    if _final(org) and preview:
        blocks += [{"type": "divider"}, _md_section(f"*The card your team would get*\n{preview}")]
    if url:
        blocks.append({"type": "actions", "block_id": "aidl_pc_upsell", "elements": [
            {"type": "button", "text": _text("⬆️ See plans & upgrade"), "style": "primary", "url": url,
             "action_id": "aidl_link_plans"},
            {"type": "button", "text": _text("← Back to topics"), "action_id": "aidl_pc_back", "value": "topics"}]})
    else:
        from .slack_onboarding import primary_admin

        owner = primary_admin(org)
        who = f"*{owner.full_name}* (master admin)" if owner is not None and owner.full_name else "The master admin"
        blocks += [_ctx(f"Only {who}, or an admin allowed to manage the plan, can upgrade. Ask them to open "
                        "*⬆️ Upgrade plan* in the Admin Center."),
                   {"type": "actions", "block_id": "aidl_pc_upsell", "elements": [
                       {"type": "button", "text": _text("← Back to topics"), "action_id": "aidl_pc_back",
                        "value": "topics"}]}]
    return _modal(TOPICS, "Paid plan topic", blocks, meta=_keep(meta))


def _preview(lines: list[str]) -> str:
    return "\n".join(f"> {t}" for t in lines)


def _md_section(text: str) -> dict:
    return {"type": "section", "text": _md(text)}


# ---------- one card ----------

def _option(opt: dict, rich: bool) -> dict:
    """Slack allows 75 characters; longer text continues in the description.
    No "Recommended" label — the recommended answers are simply picked."""
    label = opt["text"]
    o = {"text": _text(label), "value": opt["id"]}
    if len(label) > _OPT_MAX:
        cut = label[:_OPT_MAX - 1].rsplit(" ", 1)[0]
        o["text"] = _text(cut + "…")
        if rich:
            o["description"] = _text(("…" + label[len(cut):].strip())[:_OPT_MAX])
    return o


def _needs_fill(opt: dict) -> bool:
    return bool(_SPECIFY.search(opt["text"])) or "{fill}" in opt.get("wording", "") or opt["id"].endswith(".x")


def _element(q: dict, value) -> dict:
    kind, opts = q["type"], q["options"]
    if kind in ("single", "multi"):
        rich = len(opts) <= 10
        multi = kind == "multi"
        el = {"type": ("checkboxes" if multi else "radio_buttons") if rich else
              ("multi_static_select" if multi else "static_select"),
              "action_id": "v", "options": [_option(o, rich) for o in opts]}
        if not rich:
            el["placeholder"] = _text("Choose all that apply" if multi else "Choose one")
        chosen = [o for o in opts if o["id"] in (value if multi else [value]) and o["id"]] if value else []
        if chosen:
            if multi:
                el["initial_options"] = [_option(o, rich) for o in chosen]
            else:
                el["initial_option"] = _option(chosen[0], rich)
        return el
    if kind == "date":
        el = {"type": "datepicker", "action_id": "v"}
        if value:
            el["initial_date"] = value
        return el
    el = {"type": "email_text_input" if kind == "email" else "plain_text_input", "action_id": "v"}
    if q["example"]:
        el["placeholder"] = _text(f"e.g. {q['example']}")
    if value:
        el["initial_value"] = str(value)
    return el


def _tools_options(org: Organization, chosen: list[str]) -> list[dict]:
    apps = aup_store._starting_tools(org)  # noqa: SLF001
    groups, seen = [], set()
    for label, names in (("In your AI apps list", apps), ("Popular AI tools", aup_store.allowed_tools(org, pc.POPULAR_AI_TOOLS)),
                         ("Added by you", chosen)):
        opts = []
        for name in names:
            if name and name not in seen:
                seen.add(name)
                opts.append({"text": _text(name, 75), "value": name[:150]})
        if opts:
            groups.append({"label": _text(label, 75), "options": opts[:100]})
    return groups


def _question_notes(q: dict, answers: dict, fills: dict) -> list[dict]:
    """Under each question: what to check about the chosen answer, and the sentence it writes."""
    warn, says = aup_builder.warning(q, answers), aup_builder.clause(q, answers, fills)
    return ([_ctx(f"⚠️ *Check this:* {warn}")] if warn else []) + ([_ctx(f"📝 *Your policy will say:* {says}")] if says else [])


def _q_block(qid: str, rev: int) -> str:
    return f"q|{qid}|{rev}" if rev else f"q|{qid}"


_TAGS = {"rec": "✅ Recommended", "own": "✏️ Your choice", "add": "👍 Works as it is", "need": "⚠️ Needed"}


def _tag_blocks(rule: dict | None) -> list[dict]:
    """Under each question of the company and hospital sets: how the answer compares with the recommendation."""
    if rule is None:
        return []
    words = f"*{_TAGS[rule['tag']]}*"
    if rule["tag"] in ("add", "need") and rule["note"]:
        words += f"  ·  {rule['note']}"
    if rule["tag"] == "rec" and not rule["note"]:
        return [_ctx(words)]
    out = [_ctx(words + "  ·  _Only you see this._")]
    if rule["tag"] == "own" and rule["type"] in ("single", "multi"):
        out.append({"type": "actions", "block_id": f"aidl_pc_reset|{rule['id']}", "elements": [
            {"type": "button", "text": _text("↩️ Go back to the recommendation"), "action_id": "aidl_pc_reset",
             "value": rule["id"]}]})
    return out


def _tool_limits(answers: dict, tools: list[str]) -> list[dict]:
    """How far each approved tool may go (public, internal, confidential data)."""
    if not (tools and aup_builder.limits_apply(answers)):
        return []
    name = aup_builder.set_of(answers)
    limits = answers.get(aup_builder.tools_id(name)) or {}
    opts = [{"text": _text(label, 75), "value": key} for key, label in aup_builder.bank(name)["limits"]]
    return [_ctx("*What data may each tool be used with?*"), *(
        {"type": "section", "block_id": f"l|{t}"[:255], "text": _md(f"*{t}*"), "accessory": {
            "type": "static_select", "action_id": "v", "options": opts,
            "initial_option": next((o for o in opts if o["value"] == limits.get(t)), opts[0])}} for t in tools[:40])]


def next_topic(org: Organization, n: int) -> int:
    """The next card that isn't approved yet, after topic n and then from the start; 0 = none."""
    order = pc.available(org)
    at = order.index(n) + 1 if n in order else 0
    return next((x for x in order[at:] + order[:at] if x != n and aup_store.card(org, x) is None), 0)


def card_view(org: Organization, n: int, a: dict, meta: dict, *, when: str = "today", day: str = "",
              rev: int = 0, notice: str = "") -> dict:
    from .admin_setup import started

    existing = aup_store.card(org, n)
    blocks = [_banner(org, f"{pc.short(org, n)} · {position(org, n)}", at=n),
              {"type": "header", "text": _text(f"{pc.icon(org, n)} {pc.short(org, n)}")}]
    state = pc.state(org, n, a)
    if existing and (state == "edited" or not _final(org)):
        blocks.append(_ctx("✏️ Already sent. Approving sends a new version that everyone agrees to again."
                           if not _final(org) else
                           "✏️ You changed this card after approving it. Everyone will be asked to agree again."))
    elif existing:
        blocks.append(_ctx("✅ Your team has this card." if aup_store.is_due(existing) and started(org) else
                           "✅ You approved this card."))
    for need in pc.needs(org, a):
        if need["topic"] == n:
            blocks.append(_md_section(f"⚠️ *This one needs you: {need['text'][:1].lower()}{need['text'][1:]}.*"))
    tags = {r["id"]: r for r in pc.rules(org, n, a)} if _final(org) else {}
    if notice:
        blocks.append(_ctx(notice))
    answers, fills = a["answers"], a["fills"]
    for q in pc.questions(n, answers):
        value = answers.get(q["id"])
        block = {"type": "input", "block_id": _q_block(q["id"], rev), "label": _text(q["text"], 2000),
                 "element": _element(q, value), "optional": not q["required"], "dispatch_action": True}
        if q["help"]:
            block["hint"] = _text(q["help"])
        blocks.append(block)
        chosen = value if isinstance(value, list) else [value]
        for opt in q["options"]:
            if opt["id"] in chosen and _needs_fill(opt):
                own = opt["id"].endswith(".x") or opt["text"].lower().startswith("other")
                base = _SPECIFY.sub(" ", opt["text"]).strip()
                label = "Type your own" if own else f"{base} — {q['fill_label'] or 'details'}"
                el = {"type": "plain_text_input", "action_id": "v"}
                if fills.get(opt["id"]):
                    el["initial_value"] = fills[opt["id"]]
                blocks.append({"type": "input", "block_id": f"f|{opt['id']}", "label": _text(label),
                               "element": el, "dispatch_action": True})
        if pc.shows_tools(q, answers):
            tools = {"type": "multi_static_select", "action_id": "v", "placeholder": _text("Search AI tools…"),
                     "option_groups": _tools_options(org, a["tools"])}
            if a["tools"]:
                tools["initial_options"] = [{"text": _text(t, 75), "value": t[:150]} for t in a["tools"]]
            blocks += [
                {"type": "input", "block_id": f"tools_{rev}", "label": _text("Your approved AI tools"),
                 "element": tools, "dispatch_action": True, "optional": True,
                 "hint": _text("From your AI apps list and popular tools — or paste a list below.")},
                {"type": "input", "block_id": f"paste_{rev}", "label": _text("Or paste a list"), "optional": True,
                 "element": {"type": "plain_text_input", "action_id": "v", "multiline": True,
                             "placeholder": _text("One per line, or separated by commas")}},
                {"type": "actions", "block_id": f"aidl_pc_paste_{rev}", "elements": [
                    {"type": "button", "text": _text("➕ Add pasted tools"), "action_id": "aidl_pc_paste",
                     "value": "paste"}]},
                *_tool_limits(answers, a["tools"]),
                *_tag_blocks(tags.get(aup_builder.tools_id(aup_builder.set_of(answers)))),
            ]
        blocks += _question_notes(q, answers, fills) + _tag_blocks(tags.get(q["id"]))
    lines = pc.lines(n, a)
    preview = _preview(lines) or "_Answer the questions to write this card._"
    blocks += [
        {"type": "divider"},
        {"type": "section", "text": _md(f"*Your team will see*\n{preview}")},
        _ctx("Each person presses *I agree*. It counts towards their AI Driving Licence."),
        *[_ctx(f"*{title}:* {text}") for title, text in pc.scope(org)],
        *[_md_section(f"⚠️ {words}") for words in pc.warnings(n, a)],
        {"type": "divider"},
        {"type": "input", "block_id": "when", "label": _text("When should it go out?"), "dispatch_action": True,
         "element": {"type": "radio_buttons", "action_id": "v", "options": [
             {"text": _text("Send now"), "value": "today"},
             {"text": _text("Pick a day"), "value": "day",
              "description": _text("10:00 in each person's time zone")}],
             "initial_option": {"text": _text("Send now"), "value": "today"} if when == "today" else
             {"text": _text("Pick a day"), "value": "day", "description": _text("10:00 in each person's time zone")}}},
    ]
    if when == "day":
        blocks.append({"type": "input", "block_id": "day", "label": _text("Day"),
                       "element": {"type": "datepicker", "action_id": "v",
                                   "initial_date": day or (timezone.localdate() + timedelta(days=1)).isoformat()}})
    blocks.append({"type": "actions", "block_id": "aidl_pc_nav", "elements": [
        {"type": "button", "text": _text("← Topics"), "action_id": "aidl_pc_back", "value": "topics"},
        *([{"type": "button", "text": _text("Skip for now →"), "action_id": "aidl_pc_pick", "value": str(after)}]
          if (after := next_topic(org, n)) else [])]})
    if when == "day":
        submit = "Approve & schedule"
    elif not _final(org):
        submit = "Approve & send"
    else:
        submit = {"new": "Approve", "edited": "Send the new version"}.get(state, "Done")
    return _modal(CARD, "Policy card", blocks, submit=submit, close="Cancel", meta={**_keep(meta), "no": n, "when": when, "rev": rev})


def read_state(org: Organization, view: dict) -> tuple[dict, str, str, list[str]]:
    """(answers {answers, fills, tools}, when, day, pasted tools) from the
    screen, on top of what's saved."""
    a = aup_store.answers(org)
    answers, fills, tools = dict(a["answers"]), dict(a["fills"]), list(a["tools"])
    when, day, pasted, limits = _meta(view).get("when", "today"), "", [], {}
    for block_id, actions in ((view.get("state") or {}).get("values") or {}).items():
        el = actions.get("v") or {}
        if "selected_options" in el:
            value = [o["value"] for o in el.get("selected_options") or []]
        elif "selected_option" in el:
            value = (el.get("selected_option") or {}).get("value", "")
        elif "selected_date" in el:
            value = el.get("selected_date") or ""
        else:
            value = (el.get("value") or "").strip()
        kind, _, key = block_id.partition("|")
        if kind == "q":
            qid = key.partition("|")[0]
            answers[qid] = _none_wins(qid, answers.get(qid), value)
        elif kind == "l":
            limits[key] = value
        elif kind == "f":
            fills[key] = value
        elif block_id.startswith("tools_"):
            tools = value
        elif block_id.startswith("paste_"):
            pasted = [t.strip() for t in re.split(r"[\n,;]+", value or "") if t.strip()]
        elif block_id == "when":
            when = value or "today"
        elif block_id == "day":
            day = value
    tid = aup_builder.tools_id(aup_builder.set_of(answers))
    if tid:
        answers[tid] = {**(answers.get(tid) or {}), **limits}
    out = aup_store.with_limits({"answers": answers, "fills": fills, "tools": aup_store.allowed_tools(org, tools)})
    return out, when, day, aup_store.allowed_tools(org, pasted)


def _none_wins(qid: str, before, value):
    """"None of these" can't stand next to another answer: the one just ticked stays."""
    none = f"{qid}.none"
    if not isinstance(value, list) or none not in value or len(value) == 1:
        return value
    return [v for v in value if v != none] if none in (before or []) else [none]


def _merge(tools: list[str], more: list[str]) -> list[str]:
    out = list(tools)
    for t in more:
        if t not in out:
            out.append(t[:150])
    return out


def redraw(org: Organization, view: dict, *, paste: bool = False, reset: str = "") -> dict:
    """An answer changed (or "Add pasted tools", or `reset`: a question goes back to its recommendation): save and
    redraw."""
    meta = _meta(view)
    a, when, day, pasted = read_state(org, view)
    rev = int(meta.get("rev") or 0)
    if paste and pasted:
        a["tools"], rev = _merge(a["tools"], pasted), rev + 1
        a = aup_store.with_limits(a)
    best = aup_builder.recommended_answers(aup_store.policy_set(org))
    if reset and reset in {q["id"] for q in pc.questions(int(meta.get("no") or 1), a["answers"])}:
        a["answers"].pop(reset, None)
        if reset in best:
            a["answers"][reset] = best[reset]
        rev += 1
    elif _ticked_differs(view, a["answers"]):
        rev += 1
    aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
    return card_view(org, int(meta.get("no") or 1), a, meta, when=when, day=day, rev=rev)


def _ticked_differs(view: dict, answers: dict) -> bool:
    """_none_wins changed what is ticked on the screen, so the question needs a new block id."""
    for block_id, el in ((view.get("state") or {}).get("values") or {}).items():
        kind, _, key = block_id.partition("|")
        picked = (el.get("v") or {}).get("selected_options")
        if kind == "q" and picked is not None and [o["value"] for o in picked] != answers.get(key.partition("|")[0]):
            return True
    return False


def submit_card(admin: AIDLUser, org: Organization, view: dict) -> dict:
    meta = _meta(view)
    n = int(meta.get("no") or 1)
    if pc.is_locked(org, n):  # a paid topic on the Trial: never approved from here, whatever the popup says
        return {"response_action": "update", "view": locked_view(org, n, meta)}
    a, when, day, pasted = read_state(org, view)
    a = aup_store.with_limits({**a, "tools": _merge(a["tools"], pasted)})
    rev = int(meta.get("rev") or 0)
    errors = {}
    for qid, msg in pc.problems(n, a, org).items():
        if qid == "tools":
            errors[f"tools_{rev}"] = msg
            continue
        q = next((x for x in pc.questions(n, a["answers"]) if x["id"] == qid), None)
        if q is None:
            continue
        value = a["answers"].get(qid)
        missing = next((o["id"] for o in q["options"] if o["id"] in (value if isinstance(value, list) else [value])
                        and _needs_fill(o) and not (a["fills"].get(o["id"]) or "").strip()), None)
        errors[f"f|{missing}" if missing and msg.startswith("Please fill") else _q_block(qid, rev)] = msg
    send_on = ""
    if when == "day":
        why = pc.check_day(day)
        if why:
            errors["day"] = why
        elif day != timezone.localdate().isoformat():
            send_on = day
    if errors:
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
        return {"response_action": "errors", "errors": errors}
    old = aup_store.card(org, n)
    if old and aup_store.is_due(old) and not send_on and pc.state(org, n, a) == "sent" and pc.lines(n, a) == old["lines"]:
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])  # nothing to send again
        return {"response_action": "update", "view": topics_view(org, meta, "✅ Nothing changed. Your team keeps this card.")}
    pc.approve(org, admin, n, a, send_on)
    return {"view": sent_view(org, n, meta), "published": True,
            "notice": f"✅ Policy card *{pc.short(org, n)}* approved."}


def sent_view(org: Organization, n: int, meta: dict, uploaded: bool = False) -> dict:
    from .admin_setup import _slack_learners, started

    c = aup_store.card(org, n) or {}
    after = 0 if uploaded else next_topic(org, n)
    people = _slack_learners(org).count()
    name = f"All {len(aup_store.cards(org))} policy cards from your file" if uploaded else pc.short(org, n)
    verb = "are" if uploaded else "is"
    if not started(org):
        what = (f"✅ *{name}* {verb} approved. Your team gets {'them' if uploaded else 'it'} when you start the "
                "programme.")
    elif c.get("send_on") and not aup_store.is_due(c):
        what = f"🗓 *{name}* {verb} approved and go{'' if uploaded else 'es'} out *{_day(c['send_on'])}* at 10:00 (each person's time)."
    else:
        what = f"✅ *{name}* {'were' if uploaded else 'was'} sent to {people} {'person' if people == 1 else 'people'}."
    blocks = [{"type": "section", "text": _md(what)},
              _ctx(f"{len(aup_store.cards(org))} of {_total(org)} policy cards approved." + ("" if _trial(org) else " Send as many as you like.")),
              {"type": "actions", "block_id": "aidl_pc_sent", "elements": [
                  *([{"type": "button", "text": _text(f"Next card: {pc.short(org, after)} →", 75),
                      "action_id": "aidl_pc_pick", "value": str(after), "style": "primary"}] if after else []),
                  {"type": "button", "text": _text("📌 All policy cards" if after else "📌 Policy cards"),
                   "action_id": "aidl_pc_topics", "value": "topics"}]}]
    return _modal(SENT, "Policy card", blocks, close="Done", meta=_keep(meta))


# ---------- company + regulators ----------

def company_view(org: Organization, meta: dict, then: str = "topics") -> dict:
    co = aup_store.company(org)
    opt = lambda t: {"text": _text(t, 75), "value": t}  # noqa: E731
    countries = {"type": "multi_static_select", "action_id": "v", "placeholder": _text("Choose countries"),
                 "options": [opt(c) for c in regulators.COUNTRIES]}
    if co.get("countries"):
        countries["initial_options"] = [opt(c) for c in co["countries"] if c in regulators.COUNTRIES]
    industry = {"type": "static_select", "action_id": "v", "placeholder": _text("Choose one"),
                "options": [opt(i) for i in regulators.INDUSTRIES]}
    if co.get("industry") in regulators.INDUSTRIES:
        industry["initial_option"] = opt(co["industry"])
    blocks = [{"type": "image", "alt_text": "Your company",
               "image_url": aup_banner.url("Your company · asked once", "2 answers", org.name, 0, _total(org))},
              _ctx(f"AIDL already knows *{org.name}* from Slack. These two answers tell us which regulators may oversee "
                   "you — AIDL works that out and sends it to you as a private card."),
              {"type": "input", "block_id": "countries", "label": _text("Where do you operate?"), "element": countries},
              {"type": "input", "block_id": "industry", "label": _text("Your industry"), "element": industry}]
    return _modal(COMPANY, "About your company", blocks, submit="Next →" if then == "topics" else "Save",
                  close="Cancel", meta={**_keep(meta), "then": then})


def submit_company(admin: AIDLUser, org: Organization, view: dict) -> dict:
    from .slack_modals import in_background

    values = (view.get("state") or {}).get("values") or {}
    countries = [o["value"] for o in ((values.get("countries") or {}).get("v") or {}).get("selected_options") or []]
    industry = (((values.get("industry") or {}).get("v") or {}).get("selected_option") or {}).get("value", "")
    if not countries:
        return {"response_action": "errors", "errors": {"countries": "Choose at least one."}}
    if not industry:
        return {"response_action": "errors", "errors": {"industry": "Choose your industry."}}
    aup_store.save_company(org, countries, industry)
    in_background(send_regulator_card, org.pk, admin.pk)
    meta = _meta(view)
    if meta.get("then") != "topics":
        return {"response_action": "update", "view": regulators_view(org, meta)}
    # Slack waits only 3 seconds: answer with a short "Loading…" screen, then
    # fill in the topics.
    in_background(_show_topics, org.pk, view.get("id", ""), meta)
    return {"response_action": "update", "view": _modal(TOPICS, "Your AI policy", [
        {"type": "section", "text": _md("✓ Saved. Loading your topics…")}], meta=_keep(meta))}


def _show_topics(org_pk, view_id: str, meta: dict) -> None:
    from . import slack_client

    org = Organization.objects.get(pk=org_pk)
    if view_id:
        slack_client.slack_api("views.update", slack_client.bot_token(org),
                               json={"view_id": view_id, "view": topics_view(org, meta)})


def regulators_view(org: Organization, meta: dict) -> dict:
    co = aup_store.company(org)
    return _modal(REGULATORS, "Your regulators",
                  regulators.card_blocks(org.name, co.get("countries") or [], co.get("industry", "")),
                  meta=_keep(meta))


def send_regulator_card(org_pk, admin_pk) -> None:
    """The private Regulator card, by DM to the admin who answered."""
    from . import slack_client

    org = Organization.objects.get(pk=org_pk)
    admin = AIDLUser.objects.get(pk=admin_pk)
    if not (admin.microsoft_id or "").startswith("slack:"):
        return
    co = aup_store.company(org)
    slack_client.send_dm(slack_client.bot_token(org), org, admin.microsoft_id.split(":")[-1],
                         text=f"Regulators that may oversee {org.name}",
                         blocks=regulators.card_blocks(org.name, co.get("countries") or [], co.get("industry", "")))


# ---------- clicks inside these popups ----------

def action(org: Organization, view: dict, action_id: str, value: str, block_id: str, url: str = "",
           admin: AIDLUser | None = None) -> dict | None:
    """The new view for a click inside a policy-card popup, or None. `url` = this admin's private plans-page link
    (empty when they can't change the plan); `admin` = who pressed."""
    meta = _meta(view)
    if action_id in ("aidl_pc_pick", "aidl_pc_locked") and value.isdigit() and pc.is_locked(org, int(value)):
        return locked_view(org, int(value), meta, url)
    if action_id == "aidl_pc_pick":
        a = aup_store.answers(org)
        return card_view(org, int(value) if value.isdigit() else 1, a, meta)
    if action_id in ("aidl_pc_back", "aidl_pc_topics"):
        return topics_view(org, meta)
    if action_id == "aidl_pc_paste":
        return redraw(org, view, paste=True)
    if action_id == "aidl_pc_reset":
        return redraw(org, view, reset=value)
    if action_id == "aidl_pc_all":
        done = pc.approve_recommended(org, admin, to_approve(org, aup_store.answers(org)))
        return topics_view(org, meta, f"✅ {len(done)} policy card{'s' if len(done) != 1 else ''} approved.")
    if view.get("callback_id") == CARD and (block_id[:2] in ("q|", "f|", "l|") or block_id.startswith("tools_")
                                             or block_id == "when"):
        return redraw(org, view)
    return None


def open_view(org: Organization, meta: dict) -> dict:
    """"Your AI policy": straight to the cards. Where the company works is only asked for its regulators."""
    return topics_view(org, meta)
