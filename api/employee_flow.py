"""The employee's card flow in Slack DMs, one card at a time, each a coloured attachment.

    Welcome            → "Create my licence" (the avatar page) or "Read the rules first"
    Provisional licence → as soon as the avatar exists (licence_image.provisional_png)
    Traffic Light Check → quick check, then "Got it"   (image)
    The Highway Code    → "Got it"   (image)
    Policy cards        → one after the other, "I agree" (image); a few have a quick check (quick_checks.py)
    Licence             → the licence image with the avatar and the valid-until date. No avatar yet = create it now.

After the licence, a new or changed policy card or a new Traffic Light Check puts the licence on hold until it is
agreed to (licensing.is_held). Someone who started under the older order carries on with whatever is missing.

Every card must be approved by an admin first (card_approval.py). If the
next card isn't approved yet the employee gets a "waiting for approval"
card, and the real one follows as soon as it's approved
(post_waiting_cards).

The admin starts the flow once (Admin Center step 5); people who join the
channel later get the Welcome card automatically.
"""

from __future__ import annotations

from urllib.parse import quote

from django.conf import settings
from django.utils import timezone

from . import aup_store, licensing, quick_checks, slack_client
from .models import Acknowledgement, AIDLUser, Organization, PackageDelivery

COLOR = {"yellow": "#FFCC00", "green": "#2EC866", "blue": "#6FB3E0", "asphalt": "#14140F"}
STAGES = ("welcome", "avatar", "traffic_light", "highway_code", "policy", "licence")
# Slack's picture for each icon name in quick_checks.py and problem_reports.py.
EMOJI = {"bell": "🔔", "chat": "💬", "doc": "📄", "hand": "✋", "help": "❔", "hook": "🎣", "key": "🔑", "list": "📋",
         "lock": "🔒", "mail": "✉️", "mic": "🎙", "person": "👤", "pill": "💊", "pulse": "💓", "robot": "🤖",
         "search": "🔍", "steth": "🩺"}


def _t(t: str) -> dict:
    return {"type": "plain_text", "text": t, "emoji": True}


def _m(t: str) -> dict:
    return {"type": "mrkdwn", "text": t}


def _header(t):
    return {"type": "header", "text": _t(t)}


def _section(t, accessory=None):
    b = {"type": "section", "text": _m(t)}
    if accessory:
        b["accessory"] = accessory
    return b


def _context(*lines):
    return {"type": "context", "elements": [_m(x) for x in lines]}


def _button(text, action_id, value, style=None, url=None):
    b = {"type": "button", "text": _t(text), "action_id": action_id, "value": value}
    if style:
        b["style"] = style
    if url:
        b["url"] = url
    return b


def _actions(block_id, *els):
    return {"type": "actions", "block_id": block_id, "elements": list(els)}


DIVIDER = {"type": "divider"}


def _done(text: str) -> dict:
    now = int(timezone.now().timestamp())
    return _context(f":white_check_mark: {text} · <!date^{now}^{{time}}|just now>")


def card(fallback: str, label: str, color: str, blocks: list) -> dict:
    """A short label line + a coloured attachment holding the card."""
    return {"text": fallback, "blocks": [_context(label)], "attachments": [{"color": color, "blocks": blocks}]}


def _first(member: AIDLUser) -> str:
    return (member.full_name or "there").split()[0]


def noun(org: Organization) -> str:
    """"your company" / "your hospital"."""
    return org.sector if org.sector in ("hospital", "school") else "company"


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ---------- cards ----------

def welcome(member: AIDLUser, org: Organization, done: bool = False) -> dict:
    n = len(aup_store.required_points(org))
    rules = "the Traffic Light Check" + (f", the Highway Code and {_count(n, 'policy card')}" if n
                                         else " and the Highway Code")
    waiting_for_avatar = not member.avatar_data and stage(member, org) in ("welcome", "avatar")
    blocks = [
        _header(f":wave: Hi {_first(member)}, welcome to your AI Driving Licence"),
        _section(f"{org.name} uses AI every day. AIDL helps you use it safely, one short card at a time."),
        _section("🪪  *Create your licence.* Pick an avatar and get a provisional licence.\n"
                 f"🚦  *Learn the rules.* Read {rules}.\n"
                 "✅  *Agree, and it becomes valid.* A few cards have one quick question."),
        _context(":stopwatch: It takes about 10 minutes."),
        *([_done("Started")] if done and not waiting_for_avatar else _start_buttons(member)),
        _context(":lock: Your progress is private to you and your AIDL admin."),
    ]
    return card(f"Hi {_first(member)}, welcome to your AI Driving Licence.", "*Welcome*", COLOR["yellow"], blocks)


def _start_buttons(member: AIDLUser) -> list[dict]:
    if member.avatar_data:
        return [_actions("aidl_flow_welcome", _button("Let's go →", "aidl_flow_start", "start", "primary"))]
    return [_actions("aidl_flow_welcome",
                     _button("🎨 Create my licence", "aidl_flow_start", "create", "primary", url=_avatar_url(member)),
                     _button("Read the rules first", "aidl_flow_later", "later"))]


def avatar_step(member: AIDLUser, org: Organization) -> dict:
    """Before the cards: create the avatar now, or later."""
    return card("Create your licence: pick an avatar.", "*Create your licence*", COLOR["yellow"], [
        _header(":art: Create your licence"),
        _section("Pick an avatar and get a provisional licence. It becomes valid once you have read and agreed to "
                 "every card."),
        *_start_buttons(member),
    ])


def provisional(member: AIDLUser, org: Organization) -> dict:
    """The licence with an L-plate, as soon as the avatar exists."""
    from . import licence_image
    from .image_cache import predraw

    predraw(licence_image.provisional_png, member, org)
    n = len(aup_store.required_points(org))
    then = f" and agreed to {_count(n, 'policy card')}" if n else ""
    return card(f"This is your provisional licence, {_first(member)}.", "*Provisional licence*", COLOR["yellow"], [
        {"type": "image", "image_url": licence_image.provisional_url(member, org),
         "alt_text": "Provisional AI Driving Licence, not valid yet"},
        _section(f"*This is your provisional licence, {_first(member)}.* The L means you are still learning. It "
                 f"becomes valid once you have read the road rules{then}."),
    ])


def _help(org: Organization) -> list[dict]:
    """Always within reach: report a problem, and the tools they may use (when the policy has a list)."""
    tools = [_button("🛡 Approved tools", "aidl_tools_open", "tools")] if approved_tools(org) else []
    return [_actions("aidl_help", *tools, _button("🔔 Report a problem", "aidl_report_open", "report"))]


def approved_tools(org: Organization) -> dict | None:
    """{tool: data limit} from the approved policy card, or None when the policy has no list."""
    from . import policy_cards

    find = getattr(policy_cards, "approved_tools", None)
    return find(org) if find is not None else None


def _check(member: AIDLUser, org: Organization, item: str) -> list[dict]:
    """The quick check on a card. Its agree button only shows once quick_checks.passed()."""
    q = quick_checks.for_item(member, org, item)
    if q is None:
        return []
    question = _section(f"{EMOJI.get(q['icon'], '❔')} *Quick check*\n{q['question']}")
    if quick_checks.passed(member, org, item):
        return [question, _context(f"✅ *Correct.* {q['why']}")]
    # One block for each answer: Slack refuses the same action id twice in one block.
    answers = [_section(f"❌ ~{text}~") if i in q["tried"] else
               _actions(f"aidl_qc_{i}", _button(text, "aidl_quick_check", f"{item}|{i}"))
               for i, text in enumerate(q["options"])]
    return [question, *answers, _context(f"*Not that one.* {q['why']} Try again." if q["tried"]
                                         else "Choose an answer to continue.")]


def update_note(member: AIDLUser, org: Organization, item: str) -> str:
    """Why this card is here again, or here after the licence; "" for a card on the way to the licence.
    item = "traffic_light" or "aup_<n>"."""
    from .licence_renewal import is_renewing

    valid = licensing.licence_status(member, org) in ("ACTIVE", "ON_HOLD")
    again = Acknowledgement.objects.filter(user_id=str(member.pk), item=item).exists()
    if item == "traffic_light":
        if not again:
            return ""
        note = f"Your {noun(org)} updated the Traffic Light Check. Please read it again."
        return note + (" Your licence is on hold until you do." if licensing.is_held(member, org) else "")
    if is_renewing(member, org):
        return "Agree to your policy cards again to renew your licence."
    hold = valid and licensing.card_holds(aup_store.card(org, int(item[4:])) or {})
    if again:
        return (f"Your {noun(org)} changed a policy card. Please read it and agree again."
                + (" Your licence is on hold until you do." if hold else ""))
    if valid:
        return (f"Your {noun(org)} has added a policy card. Please read and agree to it."
                + (" Your licence is on hold until you agree." if hold else ""))
    return ""


def _card_image(kind: str, org: Organization) -> dict:
    """The designed card as an image (card_image.py) — with the company
    logo and watermark on Basic and Advanced."""
    from . import card_image

    from .image_cache import predraw

    predraw(card_image.png_for, kind, org)  # drawn before Slack asks for it (Slack gives up after a few seconds)
    return {"type": "image", "image_url": card_image.image_url(kind, org), "alt_text": card_image.alt_text(kind, org)}


WAITING_LABEL = {"traffic_light": "the Traffic Light Check", "highway_code": "the Highway Code",
                 "aup": "the AI Acceptable Use Policy"}


def waiting(member: AIDLUser, org: Organization, item: str) -> dict:
    """The next card isn't approved yet: it follows as soon as it is."""
    from .admin_setup import state, update

    st = state(org)
    ids = set(st.get(f"waiting_{item}") or [])
    if str(member.pk) not in ids:
        update(org, **{f"waiting_{item}": sorted(ids | {str(member.pk)})})
    return card(f"Your next card ({WAITING_LABEL[item]}) is waiting for approval.", "*Waiting for approval*",
                COLOR["asphalt"], [
        _header(":hourglass_flowing_sand: Your next card is on its way"),
        _section(f"Your AIDL admin is approving *{WAITING_LABEL[item]}* for {org.name}. It will appear here as soon "
                 "as it's approved — nothing to do until then."),
    ])


def post_waiting_cards(org: Organization, item: str) -> int:
    """After `item` was approved: send it to everyone who was waiting."""
    from .admin_setup import state, update

    ids = state(org).get(f"waiting_{item}") or []
    if not ids:
        return 0
    update(org, **{f"waiting_{item}": []})
    sent = 0
    for member in AIDLUser.objects.filter(pk__in=ids, is_active=True):
        if item == "traffic_light" and stage(member, org) in ("welcome", "avatar"):
            begin(member, later=True)  # they pressed "Let's go" under the older order
        if stage(member, org) == item:
            post(org, member, BUILDERS[item](member, org))
            sent += 1
    return sent


def _avatar_url(member: AIDLUser) -> str:
    from .avatar import start_url

    return start_url(member)


# Under every card while there's no licence yet: what the last one brings ({word} is always "licence").
LAST_CARD = "⏳ Was this your last card? Your {word} comes next, right here."


def _last_card(member: AIDLUser) -> list[dict]:
    return [] if member.licence_issued else [_context(LAST_CARD.format(word="licence"))]


def cards_left(member: AIDLUser, org: Organization) -> int:
    """How many cards still stand between this person and their licence."""
    done = licensing.acknowledged_items(member, org)
    return (sum(item not in done for item in licensing.ONBOARDING_REQUIREMENTS)
            + len(aup_store.pending_points(member, org)))


def licence_step(member: AIDLUser, org: Organization) -> dict | None:
    """The "Get your AI Driving Licence" step, always visible until the licence is there (Slack's Home tab, the Teams
    page): {"title", "text", "left", "avatar": their avatar is what's missing}. None once they have it, unless it is
    on hold."""
    from . import trial

    title = "🪪 Get your AI Driving Licence"
    if licensing.is_held(member, org):
        return {"title": "⏸ Your licence is on hold", "left": cards_left(member, org), "avatar": False,
                "text": "There are new rules to read. It becomes valid again as soon as you finish."}
    if member.licence_issued:
        return None if member.avatar_data else {
            "title": title, "left": 0, "avatar": True,
            "text": "Every card is done. Create your avatar and your licence appears here by itself."}
    left = cards_left(member, org)
    if trial.expired(org):  # nothing is issued after the Trial, whatever is left
        text = (f"{org.name}'s {trial.trial_days()}-day AIDL Trial has ended, so licences are on hold. Your AIDL admin "
                "can upgrade the plan to continue.")
    elif left:
        text = (f"{left} card{'s' if left != 1 else ''} left. Finish {'them' if left != 1 else 'it'} and your licence "
                "appears here by itself.")
    else:
        text = (f"You've finished every card. All licence seats on {org.name}'s plan are in use, so your licence will "
                "be issued as soon as one is free. Your AIDL admin has been told.")
    return {"title": title, "text": text, "left": left, "avatar": False}


def _approved(org: Organization, item: str) -> bool:
    from .card_approval import is_approved

    return is_approved(org, item)


def traffic(member: AIDLUser, org: Organization, done: bool = False) -> dict:
    if not done and not _approved(org, "traffic_light"):
        return waiting(member, org, "traffic_light")
    note = "" if done else update_note(member, org, "traffic_light")
    ready = quick_checks.passed(member, org, "traffic_light")
    return card("Traffic Light Check. Before you paste anything into an AI, check the lights.",
                "*:vertical_traffic_light: Traffic Light Check* · Before you paste anything",
                COLOR["green"], [
        *([_section(note)] if note else []),
        _card_image("traffic_light", org),
        *([_done("Traffic Light Check read")] if done else _check(member, org, "traffic_light")),
        *([_actions("aidl_flow_tl", _button("Got it", "aidl_flow_tl", licensing.item_version(org, "traffic_light"),
                                            "primary"))] if ready and not done else []),
        *_last_card(member),
        *([] if done else _help(org)),
    ])


def highway(member: AIDLUser, org: Organization, done: bool = False) -> dict:
    if not done and not _approved(org, "highway_code"):
        return waiting(member, org, "highway_code")
    return card("The Highway Code. The everyday rules for using AI safely and confidently.",
                "*:book: Highway Code* · Five rules for using AI well", COLOR["blue"], [
        _card_image("highway_code", org),
        _done("Highway Code read") if done else _actions("aidl_flow_hc", _button(
            "Got it", "aidl_flow_hc", "next", "primary")),
        *_last_card(member),
        *([] if done else _help(org)),
    ])


def policy_card(member: AIDLUser, org: Organization, n: int, agreed: bool = False) -> dict:
    """One policy card (policy_cards.py) with its quick check, if it has one, and "I agree"."""
    from .policy_cards import icon, short

    c = aup_store.card(org, n) or {}
    ver, item = c.get("version", ""), aup_store.point_item(n)
    label = f"*Policy card · {icon(org, n)} {short(org, n)}* · {org.name} AI policy"
    if agreed:
        return card(f"{org.name} policy — {short(org, n)}: agreed.", label, COLOR["green"], [
            _card_image(f"aup-{n}", org),
            _done("Agreed"),
            *_last_card(member),
        ])
    note, changed = update_note(member, org, item), changed_lines(member, org, n)
    ready = quick_checks.passed(member, org, item)
    return card(f"{org.name} policy — {short(org, n)}. Read it and press I agree.", label, COLOR["asphalt"], [
        *([_section(note)] if note else []),
        *([_section("*What changed*\n" + "\n".join(f"›  {line}" for line in changed)[:2800])] if changed else []),
        _card_image(f"aup-{n}", org),
        *_check(member, org, item),
        *([_actions("aidl_flow_aup", _button("✅ I agree", "aidl_flow_aup", f"{item}|{ver}", "primary"))]
          if ready else []),
        _context(*([] if note else [_position(member, org, n)]),
                 "Your agreement is time-stamped and saved to your AIDL record."),
        *_last_card(member),
        *_help(org),
    ])


def _position(member: AIDLUser, org: Organization, n: int) -> str:
    """"Card 3 of 13"."""
    total, left = len(aup_store.required_points(org)), policy_order(member, org)
    return f"Card {total - len(left) + left.index(n) + 1} of {total}" if n in left else "Policy card"


def changed_lines(member: AIDLUser, org: Organization, n: int) -> list[str]:
    """The lines that are new since this person last agreed to card n."""
    from . import policy_cards

    find = getattr(policy_cards, "changed_lines", None)
    return list(find(org, member, n)) if find is not None else []


def policy_order(member: AIDLUser, org: Organization) -> list[int]:
    """The policy cards still to agree to; the points that matter most for the person's job come first."""
    left = aup_store.pending_points(member, org)
    if not member.job:
        return left
    try:
        from .editions import role
    except ImportError:
        return left
    first = list((role(org, member) or {}).get("points") or [])
    return sorted(left, key=lambda n: (first.index(n) if n in first else len(first), n))


def policy_left(member: AIDLUser, org: Organization) -> dict:
    """Traffic Light and Highway Code done; policy cards still to agree to."""
    from .policy_cards import short

    left = aup_store.pending_points(member, org)
    names = "\n".join(f"›  {short(org, n)}" for n in left)
    return card(f"Almost there — agree to {len(left)} policy card(s) for your licence.", "*Almost there*",
                COLOR["yellow"], [
        _header(":scroll: One more step for your licence"),
        _section(f"Agree to {'this policy card' if len(left) == 1 else f'these {len(left)} policy cards'} from "
                 f"{org.name} and your AI Driving Licence is issued:\n{names}\n"
                 "You'll find them in your messages above: press *I agree* on each one."),
    ])


def avatar_card(member: AIDLUser, org: Organization, notice: str = "") -> dict:
    """Licence earned, no avatar yet: pick one before the licence is shown."""
    from . import avatar

    return card("Your AI Driving Licence is ready — pick the avatar for it.", "*Licence · your avatar*",
                COLOR["yellow"], [
        _header(":art: One last step: your licence avatar"),
        _section(f"You've earned your *AI Driving Licence*, {_first(member)}! Create the avatar that goes on it — "
                 "pick a ready-made one or build your own."),
        _actions("aidl_flow_avatar",
                 _button(":art: Create my avatar", "aidl_link_avatar", "create", "primary", url=avatar.start_url(member))),
        *([_context(notice)] if notice else []),
        _context("Your licence arrives here as soon as your avatar is saved."),
    ])


def _verify_url(number: str) -> str:
    from . import licence_image

    return licence_image.share_url(number)


def _rewards_button(member: AIDLUser, text: str) -> list[dict]:
    """The link is this person's own: only in their DM, their Home tab and their popup."""
    from . import rewards

    if not rewards.can_open(member):
        return []
    return [_button(text, "aidl_link_rewards", "rewards", url=rewards.start_url(member))]


def licence(member: AIDLUser, org: Organization) -> dict:
    from . import licence_image, trial

    if not member.licence_issued and trial.expired(org):
        return card("All cards done — the trial has ended.", "*Licence*", COLOR["yellow"], [
            _header(":hourglass_flowing_sand: Almost there"),
            _section(f"You've finished every card, but {org.name}'s {trial.trial_days()}-day AIDL Trial has ended, so "
                     "your licence can't be issued yet. Your AIDL admin can upgrade the plan; your licence arrives "
                     "here as soon as they do."),
        ])
    if not member.licence_issued:
        return card("All cards done — your licence is waiting for a free seat.", "*Licence*", COLOR["yellow"], [
            _header(":hourglass_flowing_sand: Almost there"),
            _section(f"You've finished every card. All licence seats on {org.name}'s plan are in use, so your licence "
                     "will be issued as soon as one is free. Your AIDL admin has been told."),
        ])
    if not member.avatar_data:
        return avatar_card(member, org)
    number = member.licence_number
    version = licence_image.url_version(member, org)
    from .image_cache import predraw

    predraw(licence_image.png_for, member, org)  # drawn before Slack asks for it
    status = licensing.licence_status(member, org)
    until = f"{member.licence_expires_at:%d %B %Y}" if member.licence_expires_at else ""
    label, color = "*Licence · valid*", COLOR["green"]
    if status == "ON_HOLD":
        label, color = "*Licence · on hold*", COLOR["yellow"]
        text = (f"*Your licence is on hold, {_first(member)}.* There are new rules to read. It becomes valid again as "
                "soon as you finish.")
    elif status == "EXPIRED":
        label, color = "*Licence · expired*", COLOR["yellow"]
        text = f"*This licence expired on {until}.* " + (
            "Your admin needs to choose a plan before you can renew it." if trial.is_trial(org)
            else "Agree to your policy cards again to renew it.")
    else:
        text = f"*Well done, {_first(member)}.* Your licence is valid." + (f" It runs until *{until}*." if until else "")
    nxt = (PackageDelivery.objects.filter(user_id=str(member.pk), status=PackageDelivery.Status.SCHEDULED,
                                          post_at__gt=timezone.now()).order_by("post_at").first())
    when = (f"*<!date^{int(nxt.post_at.timestamp())}^{{date_long_pretty}}|soon>*" if nxt else "*soon*")
    verify = _verify_url(number)
    return card(f"{_first(member)}, here is your AI Driving Licence.", label, color, [
        _section(text),
        {"type": "image", "image_url": licence_image.image_url(number, version=version),
         "title": _t(f"AI Driving Licence · {number}"),
         "alt_text": "AI Driving Licence"},  # short: Slack shows it as the hover tooltip
        _actions("aidl_flow_licence",
                 _button(":inbox_tray: Download licence", "aidl_link_download", "download",
                         url=licence_image.image_url(number, download=True, version=version)),
                 _button(":outbox_tray: Share", "aidl_licence_share", "share"),
                 _button(":link: Share on LinkedIn", "aidl_link_share", "linkedin",
                         url="https://www.linkedin.com/sharing/share-offsite/?url=" + quote(verify, safe=""))),
        *([_context(f":spiral_calendar_pad: Your next card arrives {when}. Keep the Traffic Light and Highway Code "
                    "cards handy.")] if status == "ACTIVE" else []),
        _actions("aidl_licence_more", *_rewards_button(member, "🎁 Your rewards"),
                 _button("☰ Menu", "aidl_employee_menu", "licence")),
        *_help(org),
    ])


def menu_view(member: AIDLUser, source: str = "") -> dict:
    """☰ Menu on the licence and awareness cards. Built when it's pressed, so
    Change avatar is gone from every old message once the one change is used."""
    from . import avatar

    blocks = [_section("*Your rewards*\nVoucher codes for people with a valid licence.", accessory=b)
              for b in _rewards_button(member, "🎁 Open rewards")]
    if avatar.can_change(member):
        blocks.append(_section("*Change avatar*\nYou can change it once. After that it stays on your licence.",
                               accessory=_button("🎨 Change avatar", "aidl_link_avatar", "change",
                                                 url=avatar.start_url(member))))
    blocks.append(_section("*Request an app*\nAsk your admin to approve an AI app you need.",
                           accessory=_button("🛣 Request an app", "aidl_app_request_open", source or "menu")))
    blocks.append(_section("*Report a problem*\nSomething went wrong with AI? One tap tells your admin.",
                           accessory=_button("🔔 Report a problem", "aidl_report_open", "menu")))
    return {"type": "modal", "callback_id": "aidl_employee_menu", "title": _t("Menu"), "close": _t("Close"),
            "blocks": blocks}


def share_view(member: AIDLUser, org: Organization) -> dict:
    """Share under the licence: the link to copy, and the places to post it."""
    verify = _verify_url(member.licence_number)
    link = quote(verify, safe="")
    text = quote(f"I just earned my AI Driving Licence from {org.name}!")
    return {"type": "modal", "callback_id": "aidl_licence_share", "title": _t("Share your licence"),
            "close": _t("Close"), "blocks": [
        _section(f"*Copy your link*\n{verify}"),
        _actions("aidl_share_to",
                 _button("𝕏 Post on X", "aidl_link_x", "x", url=f"https://twitter.com/intent/tweet?text={text}&url={link}"),
                 _button("Facebook", "aidl_link_facebook", "facebook",
                         url=f"https://www.facebook.com/sharer/sharer.php?u={link}"),
                 _button("WhatsApp", "aidl_link_whatsapp", "whatsapp", url=f"https://wa.me/?text={text}%20{link}")),
    ]}


def report_view(org: Organization, reported: str = "") -> dict:
    """The "Report a problem" popup: what to do now, then what happened in one tap ("aidl_report_send", value = the
    kind). `reported` = the kind just reported."""
    from . import problem_reports

    steps = "\n".join(f"{EMOJI.get(i, '•')}  *{title}* {text}".rstrip() for i, title, text in problem_reports.steps(org))
    blocks = [_section(f"*Something went wrong with AI?*\n{steps}"), DIVIDER]
    if reported:
        blocks.append(_section(f"✅ *Reported.* {problem_reports.kind_text(org, reported)}.\n{problem_reports.after(org)}"))
    else:
        blocks.append(_section(f"*What happened?*\n{problem_reports.no_details(org)}"))
        blocks += [_actions(f"aidl_report_{key}", _button(f"{EMOJI.get(i, '•')} {text}", "aidl_report_send", key))
                   for key, i, text in problem_reports.KINDS(org)]
    blocks.append(_context("Honest mistakes happen. Reporting early helps everyone."))
    return {"type": "modal", "callback_id": "aidl_report", "title": _t("Report a problem"), "close": _t("Close"),
            "blocks": blocks}


def tools_view(org: Organization) -> dict:
    """The "Approved tools" popup: each tool and the data it may be used with."""
    tools = approved_tools(org) or {}
    lines = [f"✅  *{name}*\n{limit or 'Approved'}" for name, limit in tools.items()]
    blocks = [_section("\n".join(lines[i:i + 20])) for i in range(0, len(lines), 20)] or [
        _section("*No tools are approved yet.*")]
    blocks.append(_section("*Not on the list?* Ask for approval first.",
                           accessory=_button("🛣 Request an app", "aidl_app_request_open", "tools")))
    return {"type": "modal", "callback_id": "aidl_tools", "title": _t("Approved AI tools"), "close": _t("Close"),
            "blocks": blocks}


# ---------- moving through the flow ----------

def _slack_id(member: AIDLUser) -> str:
    return member.microsoft_id.split(":")[-1] if member.microsoft_id.startswith("slack:") else ""


def begin(member: AIDLUser, later: bool = False) -> None:
    """They pressed the Welcome card's button; `later` = the rules first, the avatar afterwards."""
    for item in (licensing.WELCOME, *([licensing.AVATAR_LATER] if later else [])):
        Acknowledgement.objects.get_or_create(user_id=str(member.pk), item=item, version=licensing.ACK_VERSION,
                                              defaults={"organization_id": member.organization_id})


def stage(member: AIDLUser, org: Organization, *, rows: list | None = None, points: dict | None = None) -> str:
    """The step the employee is on (STAGES): the next thing they are missing.

    "avatar" only for someone who went through begin(), so the platforms without that step (they show the Traffic
    Light Check straight after their own Welcome page) carry on as before. Nobody who has read a card already goes
    back to the Welcome or the avatar; without an avatar the licence card asks for it at the end.

    `rows` [(item, version)] they agreed to and `points` (aup_store.required_points): given when a whole team is
    looked at, so it doesn't take queries for each person."""
    if rows is None:
        rows = list(Acknowledgement.objects.filter(user_id=str(member.pk)).values_list("item", "version"))
    seen = {item for item, _version in rows}
    if not member.licence_issued and not any(item in licensing.ONBOARDING_REQUIREMENTS or aup_store.is_point_item(item)
                                             for item in seen):
        if licensing.WELCOME not in seen and (_slack_id(member) or not member.slack_onboarded_at):
            return "welcome"
        if licensing.WELCOME in seen and licensing.AVATAR_LATER not in seen and not member.avatar_data:
            return "avatar"
    if ("traffic_light", licensing.item_version(org, "traffic_light")) not in rows:
        return "traffic_light"
    if ("highway_code", licensing.ACK_VERSION) not in rows:
        return "highway_code"
    if points is None:
        points = aup_store.required_points(org)
    if any((aup_store.point_item(n), version) not in rows for n, version in points.items()):
        return "policy"
    return "licence"


BUILDERS = {"welcome": welcome, "avatar": avatar_step, "traffic_light": traffic, "highway_code": highway,
            "policy": policy_left, "licence": licence}


def post(org: Organization, member: AIDLUser, payload: dict) -> dict:
    return slack_client.send_dm(slack_client.bot_token(org), org, _slack_id(member), text=payload["text"],
                                blocks=payload["blocks"], attachments=payload.get("attachments"))


def update(org: Organization, channel: str, ts: str, payload: dict) -> None:
    slack_client.slack_api("chat.update", slack_client.bot_token(org), json={
        "channel": channel, "ts": ts, "text": payload["text"], "blocks": payload["blocks"],
        "attachments": payload.get("attachments") or []})


def post_licence(member: AIDLUser) -> dict:
    """The avatar was saved: post the licence card (with it)."""
    from .org_service import get_organization_for_user

    org = get_organization_for_user(member)
    if org is None or not org.slack_bot_token:
        return {}
    member.refresh_from_db()
    _redraw_home(org, member)
    return post(org, member, licence(member, org))


def _redraw_home(org: Organization, member: AIDLUser) -> None:
    """Their Home tab may still be open on "create your avatar": show the licence there too."""
    from . import admin_home
    from .slack_modals import in_background

    if admin_home.home_confirmed(org):
        in_background(admin_home.publish_for, org, member)


def start(org: Organization, member: AIDLUser) -> dict:
    """Send the Welcome card (once the AUP exists)."""
    return post(org, member, welcome(member, org))


def avatar_saved(member: AIDLUser) -> bool:
    """The avatar was saved before the licence: post the provisional licence and, for someone who hasn't started
    reading, the first card. True if it was posted."""
    from . import admin_setup
    from .org_service import get_organization_for_user

    org = get_organization_for_user(member)
    if org is None or not org.slack_bot_token or not admin_setup.started(org) or member.slack_left_at:
        return False
    member.refresh_from_db()
    fresh = member.avatar_changed_at is None and not Acknowledgement.objects.filter(
        user_id=str(member.pk), item=licensing.AVATAR_LATER).exists()
    begin(member)
    r = post(org, member, provisional(member, org))
    if fresh and stage(member, org) == "traffic_light" and "traffic_light" not in _ever_read(member):
        post(org, member, traffic(member, org))
    return bool(r.get("ok") or r.get("fallback_ok"))


def _ever_read(member: AIDLUser) -> set[str]:
    return set(Acknowledgement.objects.filter(user_id=str(member.pk)).values_list("item", flat=True))


def send_policy(org: Organization, member: AIDLUser) -> dict:
    """Post the next policy card this person hasn't been given yet. {} when there is none (the ones left are in
    their messages above)."""
    for n in policy_order(member, org):
        if aup_store.claim_delivery(org, n, member):
            r = post(org, member, policy_card(member, org, n))
            if not (r.get("ok") or r.get("fallback_ok")):
                aup_store.release_delivery(org, n, member)
            return r
    return {}


def _start_policy(org: Organization, member: AIDLUser) -> None:
    """The road rules are read: the first policy card now, and the cards for a later day are scheduled."""
    from . import policy_cards

    for n, c in aup_store.cards(org).items():
        if not aup_store.is_due(c):
            policy_cards._send(org, member, n)  # noqa: SLF001 — once per person, like every delivery
    if not send_policy(org, member) and aup_store.pending_points(member, org):
        post(org, member, policy_left(member, org))


def send_traffic_light_again(org: Organization) -> int:
    """A new version of the Traffic Light Check: everyone who had read the old one gets it again."""
    from .teams_channel import is_teams

    if is_teams(org) or not org.slack_bot_token:
        return 0
    sent = 0
    for member in licensing.learners(org).filter(microsoft_id__startswith=f"slack:{org.slack_team_id}:"):
        if ("traffic_light" in _ever_read(member)
                and "traffic_light" not in licensing.acknowledged_items(member, org)):
            r = post(org, member, traffic(member, org))
            sent += 1 if r.get("ok") or r.get("fallback_ok") else 0
    return sent


def resend_current(org: Organization, member: AIDLUser, reminder: bool = False) -> dict:
    """Post the card the employee is on again (of the policy cards, the next one)."""
    now = stage(member, org)
    if now == "policy":
        n = policy_order(member, org)[0]
        aup_store.claim_delivery(org, n, member)
        payload = policy_card(member, org, n)
    else:
        payload = BUILDERS[now](member, org)
    if reminder:
        payload["blocks"].insert(0, _section("🔔 *Reminder from your AIDL admin.* Your next step is waiting below."))
    return post(org, member, payload)


def advance(org: Organization, member: AIDLUser, action_id: str, value: str, channel: str, ts: str) -> None:
    """A button on a flow card was pressed."""
    from .licence_renewal import is_renewing

    if action_id == "aidl_flow_avatar":  # an older card's "Use my Slack photo" — no longer offered
        update(org, channel, ts, avatar_card(member, org))
        return
    if action_id in ("aidl_flow_start", "aidl_flow_later"):
        _begin_pressed(org, member, value == "create" and action_id == "aidl_flow_start", channel, ts)
        return
    if action_id == "aidl_quick_check":
        _quick_check(org, member, value, channel, ts)
        return
    if action_id == "aidl_flow_policy":  # an older card's "Show them again"
        if aup_store.pending_points(member, org):
            resend_current(org, member)
        return
    before = licensing.licence_status(member, org)
    renewing = is_renewing(member, org)
    if action_id == "aidl_flow_aup":
        item, _, ver = value.partition("|")
        n = int(item[4:]) if aup_store.is_point_item(item) else 0
        current = aup_store.required_points(org).get(n)
        if not current:  # an older card that was replaced, or one not sent yet
            return
        if ver and ver != current:
            _replaced(org, channel, ts, "Agree to")
            post(org, member, policy_card(member, org, n))
            return
        if not quick_checks.passed(member, org, item):  # a card sent before it had a question
            update(org, channel, ts, policy_card(member, org, n))
            return
        licensing.acknowledge(member, item, current)
        update(org, channel, ts, policy_card(member, org, n, agreed=True))
    elif action_id == "aidl_flow_tl":
        current = licensing.item_version(org, "traffic_light")
        if (value if value[:1] == "v" else licensing.ACK_VERSION) != current:  # "next" = cards from before versions
            _replaced(org, channel, ts, "Read")
            post(org, member, traffic(member, org))
            return
        if not quick_checks.passed(member, org, "traffic_light"):
            update(org, channel, ts, traffic(member, org))
            return
        licensing.acknowledge(member, "traffic_light", current)
        update(org, channel, ts, traffic(member, org, done=True))
    elif action_id == "aidl_flow_hc":
        licensing.acknowledge(member, "highway_code")
        update(org, channel, ts, highway(member, org, done=True))
    else:
        return
    nxt = stage(member, org)
    if nxt == "policy":
        # A policy card agreed to brings the next one; the road rules bring the first.
        if action_id == "aidl_flow_aup":
            send_policy(org, member)
        else:
            _start_policy(org, member)
        return
    if nxt != "licence":
        if action_id != "aidl_flow_aup":  # a policy card agreed to early: the road rules are in their messages above
            post(org, member, BUILDERS[nxt](member, org))
        return
    if member.licence_issued:
        _finished_again(org, member, before, renewing)
        return
    if action_id == "aidl_flow_hc":
        _start_policy(org, member)  # nothing to agree to yet: only the cards for a later day
    _finish(org, member)


def _begin_pressed(org: Organization, member: AIDLUser, create: bool, channel: str, ts: str) -> None:
    """Welcome: "Create my licence" opens the avatar page (the first card follows once it is saved), "Read the rules
    first" and the older "Let's go" bring the first card."""
    had = stage(member, org)
    begin(member, later=not create)
    if channel and ts:
        update(org, channel, ts, welcome(member, org, done=True))
    now = stage(member, org)
    if now == "avatar" or (had not in ("welcome", "avatar") and create):
        return
    if now == "policy":
        _start_policy(org, member)
    else:
        post(org, member, BUILDERS[now](member, org))


def _quick_check(org: Organization, member: AIDLUser, value: str, channel: str, ts: str) -> None:
    """An answer was chosen ("<item>|<choice>"): the same message shows how it went."""
    item, _, choice = value.partition("|")
    if not choice.isdigit():
        return
    n = int(item[4:]) if aup_store.is_point_item(item) else 0
    if item != "traffic_light" and n not in aup_store.required_points(org):
        return
    quick_checks.answer(member, org, item, int(choice))
    done = item in licensing.acknowledged_items(member, org) if not n else n in aup_store.points_accepted(member, org)
    update(org, channel, ts, policy_card(member, org, n, agreed=done) if n else traffic(member, org, done=done))


def _replaced(org: Organization, channel: str, ts: str, verb: str) -> None:
    update(org, channel, ts, card("This card was updated — the new version is below.", "*Updated card*",
                                  COLOR["asphalt"], [_section(f"This card was updated. {verb} the new version in the "
                                                              "message below.")]))


def _finished_again(org: Organization, member: AIDLUser, before: str, renewing: bool) -> None:
    """Every card is agreed to again after the licence: a renewal, or the end of a hold."""
    from .admin_home import refresh

    member.refresh_from_db()
    if renewing:
        post(org, member, licence(member, org))
    elif before == "ON_HOLD" and licensing.licence_status(member, org) == "ACTIVE":
        post(org, member, card("Your licence is valid again.", "*Licence*", COLOR["green"],
                               [_section(f"✅ *Your licence is valid again, {_first(member)}.*")]))
    else:
        return
    _redraw_home(org, member)
    refresh(org)


def _finish(org: Organization, member: AIDLUser) -> None:
    """Every card is done: the licence."""
    result = licensing.issue_licence_if_ready(member, org)
    member.refresh_from_db()
    if result == "issued":
        from .package_delivery import sync_package
        from .policy_awareness import send_to

        sync_package(org, member)  # schedules the awareness cards (the licence card shows the next date)
    post(org, member, licence(member, org))
    if result == "issued":
        send_to(org, member)  # approved awareness cards from the AI policy
    if result == "no_seats":
        _tell_admin_no_seat(org, member)
    if result in ("issued", "no_seats"):
        from .admin_home import refresh

        refresh(org)  # licences issued / waiting for a seat, on the Home tab and the channel post


def issue_waiting(org: Organization) -> int:
    """After an upgrade: people who finished every card while the Trial was over (or the plan was full) get their
    licence now — their cards, licence card and awareness cards follow as if they'd just finished."""
    from .licensing import issue_licence_if_ready, learners
    from .package_delivery import sync_package
    from .teams_channel import is_teams

    issued = 0
    for member in learners(org).filter(licence_issued=False):
        if stage(member, org) != "licence" or issue_licence_if_ready(member, org) != "issued":
            continue
        member.refresh_from_db()
        issued += 1
        sync_package(org, member)
        if not is_teams(org):
            from .policy_awareness import send_to

            post(org, member, licence(member, org))
            send_to(org, member)
    return issued


def _tell_admin_no_seat(org: Organization, member: AIDLUser) -> None:
    from .plans import user_limit
    from .slack_onboarding import primary_admin

    admin = primary_admin(org)
    if admin is None or not admin.microsoft_id.startswith("slack:"):
        return
    text = (f"⏳ *{member.full_name or member.email}* finished the policy cards, the Traffic Light Check and the Highway Code, "
            f"but all {user_limit(org)} licences on your plan are used. Their licence is waiting for a free seat.")
    slack_client.send_dm(slack_client.bot_token(org), org, admin.microsoft_id.split(":")[-1],
                         text="AIDL: no free licence seats", blocks=[_section(text)])


def start_everyone(org: Organization) -> tuple[int, int]:
    """Admin step 4: send the Welcome card to every team member who hasn't
    started. Returns (sent, total)."""
    from .licensing import learners

    members = list(learners(org).filter(microsoft_id__startswith=f"slack:{org.slack_team_id}:"))
    sent = 0
    for m in members:
        if stage(m, org) == "licence" and m.licence_issued:
            continue
        r = start(org, m)
        sent += 1 if r.get("ok") or r.get("fallback_ok") else 0
    return sent, len(members)


def remind_everyone(org: Organization, people: list[AIDLUser] | None = None) -> tuple[int, int]:
    """(`people`: only these.) Post each unfinished employee's current card again — and ask licensed
    people who haven't created their avatar yet (their licence card follows
    once they do), or who have new rules to read or a licence to renew."""
    from .licence_renewal import is_renewing
    from .licensing import is_held, learners

    if people is None:
        people = learners(org).filter(microsoft_id__startswith=f"slack:{org.slack_team_id}:")
    pending = [m for m in people
               if not m.licence_issued or not m.avatar_data or is_held(m, org) or is_renewing(m, org)]
    sent = 0
    for m in pending:
        r = resend_current(org, m, reminder=True)
        sent += 1 if r.get("ok") or r.get("fallback_ok") else 0
    return sent, len(pending)



