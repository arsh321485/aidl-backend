"""AIDL's cards as Google card widgets, the way the prototype's Gmail panel shows them: a head with a badge, a
road picture, then one row for each rule with its own sign or icon. Text stays text, so it is readable in the
narrow panel.

    highway(org)              the Highway Code
    policy(org, n, lines)     one policy card
    weekly(no) / awareness(id)  a card of the library / from the AI policy
    plan_card(name, price, ...)  one plan of the price list, as a picture
    route(stops, at)          where someone is: a road with a stop for each step

The words come from api.card_image and the approved cards; the drawings from api.card_art (the same ones as on the
picture cards in Slack, Teams and the emails).
"""

from __future__ import annotations

import base64
import io
import re
from functools import lru_cache

from PIL import Image, ImageDraw

from api import card_art, card_image
from api.models import Organization

from . import addon as ui

INK, YELLOW, SKY, GREEN, ROAD = "#14140F", "#FFCC00", "#6FB3E0", "#2EC866", "#2B2A24"
LIGHT_TEXT = {"red": "#C5221F", "amber": "#9A5B00", "green": "#137333"}
ROW_ICON = 88  # shown at about 40px
WIDE = 640  # the panel is about 300px wide
# The 14 AI policy topics have no road sign of their own in card_art (POINT_SIGNS): these fit their subject.
TOPIC_SIGNS = {1: "eye", 2: "you", 3: "chip", 4: "no-document", 5: "home", 6: "ask", 7: "stop", 8: "check", 9: "laptop",
               10: "scribe", 11: "chip", 12: "sos", 13: "renew", 14: "broken"}


# ---------- pictures ----------

def _url(img: Image.Image) -> str:
    out = io.BytesIO()
    if img.mode == "RGBA":
        img.save(out, "PNG", optimize=True)
        kind = "png"
    else:
        img.save(out, "JPEG", quality=88, optimize=True)
        kind = "jpeg"
    return f"data:image/{kind};base64," + base64.b64encode(out.getvalue()).decode()


@lru_cache(maxsize=32)
def sign(name: str) -> str:
    return _url(card_art.picture("sign", name, ROW_ICON, ROW_ICON))


@lru_cache(maxsize=128)
def icon(name: str, bg: str = INK, fg: str = YELLOW) -> str:
    """A line icon on a small coloured square."""
    big = Image.new("RGBA", (ROW_ICON * 2, ROW_ICON * 2))
    ImageDraw.Draw(big).rounded_rectangle((0, 0, ROW_ICON * 2 - 1, ROW_ICON * 2 - 1), radius=34, fill=bg)
    img = big.resize((ROW_ICON, ROW_ICON), Image.LANCZOS)
    size = round(ROW_ICON * 0.62)
    img.alpha_composite(card_art.icon(name, size, fg), ((ROW_ICON - size) // 2,) * 2)
    return _url(img)


@lru_cache(maxsize=4)
def _diamond(label: str) -> str:
    big = Image.new("RGBA", (ROW_ICON * 2, ROW_ICON * 2))
    d, c = ImageDraw.Draw(big), ROW_ICON
    d.polygon([(c, 4), (2 * c - 4, c), (c, 2 * c - 4), (4, c)], fill="#FFFFFF", outline=INK, width=10)
    d.text((c, c + 2), label, font=card_image._font("sign", 30), fill=INK, anchor="mm")
    return _url(big.resize((ROW_ICON, ROW_ICON), Image.LANCZOS))


@lru_cache(maxsize=128)
def _scene(name: str, n: int, by: str) -> str:
    """A vehicle driving up to a sign that shows what the card is about."""
    img = card_art.picture("scene", str(n % 3), 720, 204).copy()
    img.alpha_composite(card_art.picture("scene", by, 198, 96),
                        (round((65 + n % 5 * 18) * 1.2), 83))
    img.alpha_composite(card_art.icon(name, 86, INK), (521, 25))
    return _url(_flat(img))


@lru_cache(maxsize=64)
def _policy_road(name: str, n: int, by: str) -> str:
    """The road sign of a policy card, beside the road."""
    k = 2.4  # drawn at twice the size, for smooth edges
    img = Image.new("RGBA", (round(536 * k), round(170 * k)), (YELLOW, SKY, "#8FD6A8")[n % 3])
    d = ImageDraw.Draw(img, "RGBA")
    d.polygon([(x * k, y * k) for x, y in ((0, 118), (80, 66), (150, 104), (240, 44), (340, 118), (410, 82), (536, 142),
                                           (536, 152), (0, 152))], fill=(20, 20, 15, 33))
    d.rectangle((0, 118 * k, 536 * k, 170 * k), fill=ROAD)
    for x in range(0, 536, 58):
        d.rectangle((x * k, 141.5 * k, (x + 34) * k, 146.5 * k), fill="#FFFFFF")
    d.rectangle((396 * k, 96 * k, 406 * k, 146 * k), fill=INK)
    img = img.resize((643, 204), Image.LANCZOS)
    img.alpha_composite(card_art.picture("scene", by, 198, 96),
                        (round((58 + n % 4 * 16) * 1.2), 83))
    img.alpha_composite(card_art.picture("sign", name, 133, 133), (415, 5))
    return _url(_flat(img))


@lru_cache(maxsize=256)
def _route_picture(done: tuple[bool, ...], at: int) -> str:
    k, last = 2.4, len(done) - 1
    img = Image.new("RGB", (round(536 * k), round(96 * k)), "#FFFFFF")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=10 * k, fill=ROAD)
    for x in range(50, 486, 26):
        d.rectangle((x * k, 46 * k, min(x + 14, 486) * k, 50 * k), fill="#FFFFFF")
    for i, ok in enumerate(done):
        x, r = 50 + i * 436 / max(1, last), 30 if i == at else 24
        d.ellipse(((x - r) * k, (48 - r) * k, (x + r) * k, (48 + r) * k), width=round(4 * k),
                  fill=GREEN if ok else YELLOW if i == at else "#55534A", outline="#FFFFFF" if i == at else INK)
        if ok:
            d.line([((x + a) * k, (48 + b) * k) for a, b in ((-10, 0), (-3, 8), (11, -8))], fill=INK, width=round(5 * k),
                   joint="curve")
        else:
            d.text((x * k, 48 * k), str(i + 1), font=card_image._font("bold", 25 * k / 2), anchor="mm",
                   fill=INK if i == at else "#FFFFFF")
    return _url(img.resize((WIDE, round(WIDE * 96 / 536)), Image.LANCZOS))


@lru_cache(maxsize=32)
def plan_card(name: str, price: str, per: str, points: tuple[str, ...], current: bool = False) -> str:
    """One plan as on the prototype's price list: name, big price and ruled lines; the current plan is yellow."""
    k = card_image.S  # drawn larger (the fonts are too), for smooth edges
    w, pad, line_h, gap = WIDE * k, 36 * k, 38 * k, 16 * k
    title, big, small, body = (card_image._font(*f) for f in (("sign", 38), ("sign", 74), ("medium", 28), ("medium", 29)))
    ruler = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def wrap(text: str, font, room: int) -> list[str]:
        lines = [""]
        for word in text.split():
            longer = f"{lines[-1]} {word}".strip()
            if lines[-1] and ruler.textlength(longer, font=font) > room:
                lines.append(word)
            else:
                lines[-1] = longer
        return lines

    room, tick = w - 2 * pad, 44 * k
    while ruler.textlength(price, font=big) > room and big.size > 40:  # e.g. "Price on request"
        big = big.font_variant(size=big.size - 4)
    rows = [wrap(p, body, room - tick) for p in points]
    top = 210 * k if per else 172 * k
    h = top + sum(len(r) * line_h + 2 * gap for r in rows) + 12 * k
    img = Image.new("RGB", (w, h), "#FFFFFF")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((k, k, w - k - 1, h - k - 1), radius=22 * k, fill=YELLOW if current else "#FFFFFF",
                        outline=INK, width=4 * k)
    d.text((pad, 52 * k), name, font=title, fill=INK, anchor="lm")
    if current:
        chip = card_image._font("bold", 25)
        wide = ruler.textlength("Your plan", font=chip) + 36 * k
        d.rounded_rectangle((w - pad - wide, 30 * k, w - pad, 76 * k), radius=23 * k, fill=INK)
        d.text((w - pad - wide / 2, 53 * k), "Your plan", font=chip, fill=YELLOW, anchor="mm")
    d.text((pad, 122 * k), price, font=big, fill=INK, anchor="lm")
    if per:
        d.text((pad, 180 * k), per, font=small, fill=INK if current else ui.MUTED, anchor="lm")
    y = top
    for lines in rows:
        d.line((pad, y, w - pad, y), fill=INK if current else "#D5CDA9", width=2 * k)
        y += gap
        mid = y + line_h / 2
        d.line([(pad + 2 * k, mid), (pad + 11 * k, mid + 9 * k), (pad + 27 * k, mid - 10 * k)],
               fill=INK if current else ui.GREEN, width=5 * k, joint="curve")
        for text in lines:
            d.text((pad + tick, y + line_h / 2), text, font=body, fill=INK, anchor="lm")
            y += line_h
        y += gap
    return _url(img.resize((WIDE, h // k), Image.LANCZOS))


def _flat(img: Image.Image) -> Image.Image:
    out = Image.new("RGB", img.size, "#FFFFFF")
    out.paste(img, mask=img.getchannel("A"))
    return out


# ---------- widgets ----------

def row(picture: str, text: str, top: str = "", alt: str = "") -> dict:
    """A small picture beside text (HTML)."""
    out = {"startIcon": {"iconUrl": picture, "altText": alt or top or "Picture"}, "text": text, "wrapText": True}
    if top:
        out["topLabel"] = top
    return {"decoratedText": out}


def head(picture: str, small: str, title: str) -> dict:
    """The top of every card: its badge, a small line and the title."""
    return row(picture, f"<b>{ui._esc(title)}</b>", top=small, alt=title)


def traffic_head() -> dict:
    return head(icon("light"), "Onboarding card 1 of 2", "Traffic Light Check")


def highway(org: Organization) -> list[dict]:
    words = card_image.highway(org)
    return [head(_diamond("2"), "Onboarding card 2 of 2", words["title"]),
            *(row(sign(name), f"<b>{ui._esc(title)}</b><br>{ui._esc(text)}", alt=title)
              for name, title, text in words["rules"]),
            *lead_row(org),
            ui._divider(), row(icon("wheel"), f"<b>{ui._esc(words['remember'])}</b>", alt="Remember")]


def _sign_of(text: str) -> int:
    """card_art.sign_of, plus the red and amber data lines of the 14-topic policy ("... are red: keep out of AI")."""
    if re.search(r"\b(is|are) (always )?red\b", text, re.I):
        return 0
    return 1 if re.search(r"\b(is|are) amber\b", text, re.I) else card_art.sign_of(text)


def rules(lines: list[str]) -> list[dict]:
    """A policy's lines, each beside the Highway Code sign that fits it. The words are never changed."""
    out = []
    for text in (r for line in lines for r in card_art.rows_of(line)):
        k = _sign_of(text)
        out.append(row(sign(card_art.RULE_SIGNS[k]), ui._esc(text), top=card_art.MEANINGS[k]))
    return out


def policy(org: Organization, n: int, title: str = "", member=None) -> list[dict]:
    """Policy card n as approved (`member`: as this person reads it)."""
    from api import aup_store, policy_cards

    saved = aup_store.card(org, n) or {}
    signs = card_art.POINT_SIGNS.get(aup_store.policy_set(org))
    name = signs[min(n, len(signs)) - 1] if signs else TOPIC_SIGNS.get(n, "you")
    lines = [] if not saved else policy_cards.lines_for(org, member, n) if member is not None else \
        policy_cards.visible_lines(org, saved["lines"])
    out = [head(sign(name), f"AI policy, point {n} of {aup_store.point_count(org)}",
                saved.get("title") or title or policy_cards.short(org, n)),
           ui._image(_policy_road(name, n, {"hospital": "ambulance", "school": "bus"}.get(org.sector, "car")), "The road sign for this rule"),
           *(rules(lines) or [ui._muted("The AI policy is still being set up.")])]
    scope = policy_cards.scope(org)
    if scope:
        out.append(ui._divider())
        out += [row(icon(k, "#ECEFF1", "#444746"), f"<b>{ui._esc(heading)}</b><br>{ui._muted_html(ui._esc(text))}", alt=heading)
                for k, (heading, text) in zip(("people", "laptop"), scope)]
    return out


def _rows(items: list[tuple[str, str]]) -> list[dict]:
    """(icon, HTML) rows on yellow and blue squares in turn."""
    return [row(icon(k, SKY if i % 2 else YELLOW, INK), text, alt="Picture") for i, (k, text) in enumerate(items)]


def lead_row(org: Organization | None) -> list[dict]:
    """Under a school's card that sends people to the safeguarding lead: who that is, and where."""
    from api import editions, school
    from api.aup_builder import lead_line

    if not editions.is_school(org) or not school.lead(org).get("n"):
        return []
    return [row(icon("shield", SKY, INK), f"<b>{ui._esc(lead_line(school.lead(org)))}</b>", alt="Safeguarding lead")]


def weekly(no: str, org: Organization | None = None) -> list[dict]:
    """A card of the awareness library, by its number (`org`: with that school's safeguarding lead)."""
    from api.plans import card_by_no

    card, plain = card_by_no(no) or {}, card_image._plain
    title, kind, hospital = plain(card.get("title", "")) or "AIDL card", card.get("type", ""), no.startswith("H")
    topic = card_art.topic_icon(card.get("code", ""))
    is_signal = title == card_image.TRAFFIC["title"]
    main = "light" if is_signal else card_art.pick(title, (), topic, hospital=hospital)
    out = [head(icon("light" if is_signal else card_image.TYPE_MARK.get(kind, "chip")),
                ", ".join(x for x in (kind, f"card {no}") if x), title)]
    if not is_signal:
        out.append(ui._image(_scene(main, int(re.sub(r"\D", "", no) or 0), card_image.vehicle(no)), "A road with a sign"))
    hook = plain(card.get("hook", ""))
    if hook:
        out.append(ui._text(f"<b>{ui._esc(hook)}</b>"))
    if is_signal:
        words = card_image.signal_card(no)
        for (name, _lamp, colour, _tint), (label, items) in zip(card_image.LAMPS, words):
            out += [ui._image(ui._brand_icon(f"light-{name}"), f"Traffic light. {label}"),
                    ui._text(f'<font color="{LIGHT_TEXT[name]}"><b>{ui._esc(label)}</b></font>')]
            out += [row(icon(k, colour, "#FFFFFF" if name == "red" else INK), ui._esc(text)) for k, text in items]
    else:
        items, used = [], [main]
        for sentence in filter(None, card_art.sentences(plain(card.get("message", "")))):
            used.append(card_art.pick(sentence, used, topic, hospital=hospital))
            label = card_image._LABEL.match(sentence)
            cut = len(label.group(1)) if label else 0
            items.append((used[-1], (f"<b>{ui._esc(sentence[:cut])}</b>" if cut else "") + ui._esc(sentence[cut:])))
        out += _rows(items)
    action = re.sub(r"^do this\s*:\s*", "", plain(card.get("action", "")), flags=re.I)
    if action:
        out += [ui._divider(), row(icon("wheel"), f"<b>Do this: {ui._esc(action)}</b>", alt="Do this")]
    if "safeguarding lead" in " ".join(str(card.get(k) or "") for k in ("hook", "message", "action")).lower():
        out += lead_row(org)
    return out


def awareness(card_id: str) -> list[dict]:
    """A ready-made card from the AI policy (api.policy_awareness)."""
    from api.policy_awareness import by_id

    card = by_id(card_id) or {"title": "", "lines": []}
    main = card_image.PAW_ICON.get(card_id, "doc")
    lines = [card_image._plain(line) for line in card["lines"]]
    out = [head(icon(main), "From your AI policy", card["title"]),
           ui._image(_scene(main, len(card_id), "car"), "A road with a sign")]
    if lines and lines[0].endswith(":"):
        out.append(ui._text(f"<b>{ui._esc(lines.pop(0))}</b>"))
    closing = lines.pop() if lines and lines[-1].startswith(("Not sure", "Your screen")) else ""
    if card_id.startswith(("never", "not-allowed")):
        out += [row(sign("stop"), ui._esc(line), alt="Never do this") for line in lines]
    else:
        items, used = [], [main]
        for line in lines:
            used.append("person" if card_id == "who-it-covers" else card_art.pick(line, used, main))
            items.append((used[-1], ui._esc(line)))
        out += _rows(items)
    if closing:
        out += [ui._divider(), row(icon("wheel"), f"<b>{ui._esc(closing)}</b>", alt="Remember")]
    return out


def route(stops: list[tuple[str, bool, str]], at: int) -> list[dict]:
    """stops: (name, done, how far, e.g. "1 of 2"). `at`: the stop they are on."""
    name, _ok, far = stops[at]
    n = sum(ok for _name, ok, _far in stops)
    return [ui._image(_route_picture(tuple(ok for _name, ok, _far in stops), at),
                      f"Your route, {n} of {len(stops)} stops done"),
            ui._text(f"<b>Stop {at + 1} of {len(stops)}: {name}</b>" + (f", {far} done" if far else ""))]
