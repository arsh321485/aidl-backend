"""AIDL cards as PNGs for Slack and Teams, drawn with Pillow like the cards in the approved prototype:

    frame    square card, ink outline, hard shadow, hazard stripe on top
    header   a picture (policy: the point's own road sign), a small line, a Bungee title
    policy   one row per rule with the Highway Code sign that fits its words (card_art.sign_of), a small legend, then
             "Who must follow this / Where it applies". Organizations on the older 14-topic sets keep the layouts their
             cards were approved in (_layout), as those points have no road sign of their own.
    signal   Traffic Light Check: a working signal, a picture beside each kind of data, the company's own data types too
    library  awareness cards: a scene, the hook, a picture beside each sentence, "Do this"
    footer   AIDL's own cards: the AIDL logo + aidrivinglicence.ai, then the button to press. A company's policy cards:
             only the button to press.
    mark     behind everything: the company's own logo (Basic and Advanced, Organization.logo_data via
             licence_image.brand_logo), else its name; Trial cards show a faint AIDL logo and no company; Trial policy
             cards show nothing, as they carry no AIDL logo.

The approved words are never rewritten. The pictures come from card_art.py.

Served at GET /api/cards/<kind>/<org id>.png?s=<signature>&v=<version> (licence_views.card_png). `v` changes with the
design, the company's brand and the card's words, so Slack fetches the new image after any of them changes.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont

from . import card_art
from .licence_image import brand_logo, text_watermark

KINDS = ("highway_code", "traffic_light")  # + "aup-<n>", "pkg-<card no>", "paw-<id>" and "nug-<source>-<n>" (nuggets.py)
# Bump when a card's look changes: the image links change, so Slack fetches
# the new pictures instead of showing the copies it already has.
DESIGN_VERSION = "21"


def valid_kind(kind: str) -> bool:
    if kind in KINDS:
        return True
    if kind.startswith("aup-"):
        return kind[4:].isdigit() and 1 <= int(kind[4:]) <= 15
    if kind.startswith("pkg-"):
        from .plans import card_by_no

        return card_by_no(kind[4:]) is not None
    if kind.startswith("paw-"):
        from .policy_awareness import by_id

        return by_id(kind[4:]) is not None
    if kind.startswith("nug-"):
        from .nuggets import valid_kind as valid_nugget

        return valid_nugget(kind)
    return False
S = 2  # draw at 2x for a crisp image
W, PAD = 780, 30
SHADOW = 6
INK, WHITE, CREAM, CREAM2, YELLOW, YELLOW_SOFT = "#14140F", "#FFFFFF", "#F5ECD2", "#F0E3BD", "#FFCC00", "#FFF3B8"
GREEN, RED, AMBER, SKY, MUTED = "#2EC866", "#E23A2E", "#FFB000", "#6FB3E0", "#5E5843"
GREEN_DK, RED_DK = "#1A7F37", "#B42318"
SUB, SCOPE_BG, HOUSING = "#5A553F", "#F1EAD2", "#22221C"
_FONTS = Path(__file__).resolve().parent / "data" / "fonts"
_AIDL_LOGO = Path(__file__).resolve().parent / "static" / "aidl" / "logo-transparent.png"
AIDL_DOMAIN = "aidrivinglicence.ai"
FOOTER_LOGO, WATERMARK_LOGO = 36, 300  # widths, the same on every card
WATERMARK_OPACITY = 0.12
COMPANY_MARK = {"angle": 30, "width_ratio": 1.0, "opacity": 0.35}  # the company logo behind every card
# Pale panels: the watermark shows through them, or tinted rows would hide it.
PANELS = ("#FDECEA", "#FFF6DD", "#EAF8EF", CREAM, YELLOW_SOFT, SCOPE_BG)

HIGHWAY = {
    "title": "The Highway Code",
    "rules": [
        ("stop", "Keep private things private",
         "Never paste passwords, ID numbers, bank details or health data into an AI tool. Once it's in, you've lost "
         "control of it."),
        ("check", "Check before you trust",
         "AI can state wrong things confidently. Verify facts, dates and numbers against a real source before you rely "
         "on them."),
        ("you", "You're still the driver",
         "AI drafts; you decide. Read and edit every output and make it your own before you use or send it."),
        ("ask", "Better prompt, better answer",
         "Vague questions get vague answers. Say who the AI should be, what you want, and how it should look."),
        ("oneway", "Mind what you share",
         "Free tools may learn from what you type. Treat every prompt like a postcard: assume it could be read."),
    ],
    "remember": "AI drafts; you decide. Check it, own it, then use it.",
}
HIGHWAY_HOSPITAL = {
    "title": "The Highway Code",
    "rules": [
        ("stop", "Keep patients private",
         "Never put names, record numbers, photos or results into a tool that is not approved for patient data. Once "
         "it's in, you've lost control of it."),
        ("check", "Check before it reaches a patient",
         "AI can be wrong and still sound certain. Check what it says against the record and the patient. Never take a "
         "dose from a chat tool."),
        ("you", "You're still responsible",
         "AI drafts; you decide. Your name is on the note, the order and the letter, so read every word."),
        ("ask", "If in doubt, ask a person",
         "If AI disagrees with your judgement, or the patient looks unwell, stop and ask a senior colleague."),
        ("oneway", "Say when AI is listening",
         "Tell patients before an AI scribe starts. If they object, turn it off."),
    ],
    "remember": "AI drafts; you decide. Check it before it touches a patient.",
}

# Each light: (label, what it means, colour, tint, text colour on it, kinds of data, what to do)
TRAFFIC = {
    "title": "Traffic Light Check",
    "intro": "Before you paste anything into an AI, check the lights.",
    "lights": [
        ("RED · STOP", "Secret or sensitive. Keep it out.", RED, "#FDECEA", "#FFFFFF",
         ["Passwords, PINs and sign-in codes", "Bank, card and ID numbers", "Health or biometric data"],
         "Never paste. Take it out, then try again."),
        ("AMBER · CAUTION", "Internal or personal.", AMBER, "#FFF6DD", INK,
         ["Internal documents and meeting notes", "Customer or staff details", "Contracts and client work"],
         "Only in a tool approved for it. Take names out first."),
        ("GREEN · GO", "Public, non-personal.", GREEN, "#EAF8EF", INK,
         ["General questions and explanations", "Public articles to summarise", "Ideas and first drafts"],
         "Use an approved tool, then check the facts."),
    ],
    "icons": [["key", "card", "pulse"], ["doc", "people", "scales"], ["help", "globe", "bulb"]],
}
TRAFFIC_HOSPITAL = {
    "title": "Traffic Light Check",
    "intro": "Before you paste anything into an AI, check the lights.",
    "lights": [
        ("RED · STOP", "Someone could be identified or harmed.", RED, "#FDECEA", "#FFFFFF",
         ["Names, dates of birth and record numbers", "Photos, scans, results and notes",
          "Passwords, staff and payment records"],
         "Passwords never go into any AI. The rest goes only into a tool approved for it."),
        ("AMBER · CAUTION", "No patient named, but take care.", AMBER, "#FFF6DD", INK,
         ["A case with every identifier removed", "Rotas, policies and meeting notes",
          "Advice that a professional will check"],
         "Approved tools only. Check the answer before anyone acts on it."),
        ("GREEN · GO", "Public, with no patient in it.", GREEN, "#EAF8EF", INK,
         ["Published guidance to explain", "Ideas for teaching and posters", "Public leaflets to simplify"],
         "Use an approved tool, then check the facts."),
    ],
    "icons": [["person", "scan", "key"], ["doc", "calendar", "steth"], ["book", "bulb", "globe"]],
}
LAMPS = [("red", "hand", RED, "#FDECEA"), ("amber", "eye", AMBER, "#FFF6DD"), ("green", "check", GREEN, "#EAF8EF")]
# The library's own Traffic Light Check cards (001, H001) are drawn as a signal, with their own words.
SIGNAL_CARD = [("Red: don't", [("people", "Customer data"), ("scales", "A decision about a person"),
                               ("search", "Something you can't check")]),
               ("Amber: proceed, with a check", [("people", "A second person reviews")]),
               ("Green: go", [("lock", "No sensitive data"), ("gauge", "Low stakes"),
                              ("search", "You can verify the answer")])]
SIGNAL_CARD_HOSPITAL = [("Red: stop", [("person", "Patient details, and the tool is not approved for them"),
                                       ("steth", "AI would make the final decision about care")]),
                        ("Amber: approved tool, then a check", [("shield", "Use an approved tool"),
                                                                ("people", "A professional checks")]),
                        ("Green: go", [("globe", "Public information"), ("check", "No patient in it")])]

# The awareness library's 12 types, as the picture in the header.
TYPE_MARK = {"Micro-Lesson": "book", "Field Guide": "map", "Checklist": "list", "Gate Briefing": "gate",
             "Decision Aid": "fork", "Policy": "doc", "Template": "copy", "Reference Card": "card", "Registry": "data",
             "Worked Examples": "bulb", "Drill": "cone", "Assessment": "gauge"}
PAW_ICON = {"who-it-covers": "people", "never-ai": "lock", "not-allowed-1": "cross", "not-allowed-2": "cross",
            "screen-lock": "laptop", "clean-desk": "doc"}
# The older 14-topic policy cards: the layout each topic prefers (see _layout).
TOPIC_LAYOUT = {1: "D", 3: "D", 4: "D", 11: "D", 2: "A", 5: "A", 6: "A", 8: "A", 9: "A", 7: "B", 10: "B",
                12: "C", 13: "C", 14: "C"}


# ---------- what this organization's cards say ----------

def _hospital(org) -> bool:
    return getattr(org, "sector", "") == "hospital"


def _school(org) -> bool:
    return getattr(org, "sector", "") == "school"


@lru_cache(maxsize=1)
def _school_words() -> tuple[dict, dict, list]:
    """(TRAFFIC, HIGHWAY, SIGNAL_CARD) in a school's words (api/data/school_cards.json)."""
    from .editions import school

    words = school()["words"]
    names = ("RED · STOP", "AMBER · CAUTION", "GREEN · GO")
    lights = [(name, sub, *old[2:5], items, action) for name, old, (_t, sub, _c, _bg, items, action)
              in zip(names, TRAFFIC["lights"], words["lights"], strict=True)]
    rules = [(sign, title, text) for (sign, *_x), (title, text) in zip(HIGHWAY["rules"], words["rules"], strict=True)]
    return ({**TRAFFIC, "lights": lights, "icons": words["icons"]}, {**HIGHWAY, "rules": rules, "remember": words["remember"]},
            [(label, [tuple(x) for x in items]) for label, items in words["signal"]])


def signal_card(no: str) -> list:
    """The words of a library's own Traffic Light Check card, by its number."""
    return _school_words()[2] if no.startswith("S") else SIGNAL_CARD_HOSPITAL if no.startswith("H") else SIGNAL_CARD


def vehicle(no: str) -> str:
    """The vehicle on a card's road: "S…" school, "H…" hospital."""
    return {"S": "bus", "H": "ambulance"}.get(no[:1], "car")


def traffic(org) -> dict:
    if _school(org):
        return _school_words()[0]
    return TRAFFIC_HOSPITAL if _hospital(org) else TRAFFIC


def highway(org) -> dict:
    if _school(org):
        return _school_words()[1]
    return HIGHWAY_HOSPITAL if _hospital(org) else HIGHWAY


def _own_lights(org) -> dict:
    """The data types the company added to its Traffic Light Check: {"r": [..], "a": [..], "g": [..]}."""
    try:
        from . import traffic_lights
    except ImportError:
        return {}
    return traffic_lights.own(org) or {}


def _signs(org) -> list[str]:
    """The road signs of this organization's policy points; [] on the older 14-topic sets."""
    from .aup_store import policy_set

    return card_art.POINT_SIGNS.get(policy_set(org), [])


def _scope(org) -> list[tuple[str, str]]:
    """"Who must follow this" and "Where it applies", at the foot of each policy card."""
    from . import policy_cards

    return [tuple(x) for x in getattr(policy_cards, "scope", lambda _org: [])(org)]


def _digest(value) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()[:6]


# ---------- links ----------

def _paid(org) -> bool:
    return getattr(org, "plan", "trial") in ("basic", "enterprise")


def logo_version(org) -> str:
    """Changes with what the company's cards show: its logo and name."""
    if not _paid(org):
        return "aidl"
    return hashlib.sha256(f"{org.logo_data or ''}|{org.name}".encode()).hexdigest()[:8]


def signature(kind: str, org_id: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f"card:{kind}:{org_id}".encode(), hashlib.sha256).hexdigest()[:20]


# The lines of a policy card that name approved AI tools (one per data limit in the newer sets).
_TOOL_LINE = re.compile(r"(Approved AI tools|Public data only|Up to [\w ,]+|Including [\w ]+): ")


def version_for(kind: str, org) -> str:
    """Everything that changes this picture: design, logo, AUP version."""
    version = f"d{DESIGN_VERSION}-{logo_version(org)}"
    if kind.startswith("nug-"):  # the words on it: a new policy version or a changed rule makes a new picture
        from .nuggets import content_hash

        version += "-" + content_hash(org, kind)
    if kind in KINDS and _hospital(org):
        version += "-hospital"
    if kind in KINDS and _school(org):
        version += "-school"
    if kind == "traffic_light":
        own = _own_lights(org)
        if any(own.values()):
            version += "-" + _digest(sorted(own.items()))
    if kind.startswith("aup-"):
        from .aup_store import card as saved_card

        saved = saved_card(org, int(kind[4:])) or {}
        version += "-" + (saved.get("version") or "none")
        lines = saved.get("lines") or []
        if any(_TOOL_LINE.match(t) for t in lines):  # a tool on it was marked Prohibited since
            from .policy_cards import visible_lines

            shown = visible_lines(org, lines)
            if shown != lines:
                version += "-" + _digest(shown)
        if _signs(org):
            version += "-" + _digest(_scope(org))
    return version


def image_url(kind: str, org) -> str:
    oid = str(org.pk)
    return f"{settings.BACKEND_URL}/api/cards/{kind}/{oid}.png?s={signature(kind, oid)}&v={version_for(kind, org)}"


def png_for(kind: str, org) -> bytes:
    """The card's PNG — drawn once, then served from the cache (image_cache)."""
    from .image_cache import png

    return png(f"card:{org.pk}:{kind}:{version_for(kind, org)}", lambda: render(kind, org))


def onboarding_kinds(org, item: str) -> list[str]:
    if item == "aup":
        from .aup_store import cards

        return [f"aup-{n}" for n in sorted(cards(org))]
    return [item]


def warm(org, kinds: list[str]) -> None:
    """Draw these cards now (in the background) so Slack gets them at once."""
    from .image_cache import warm_in_background

    def run(org_, kinds_):
        for kind in kinds_:
            png_for(kind, org_)

    if kinds:
        warm_in_background(run, org, list(kinds))


# ---------- drawing helpers ----------

@lru_cache(maxsize=48)
def _font(kind: str, size: float) -> ImageFont.FreeTypeFont:
    """sign = Bungee, mono = JetBrains Mono, text / medium / bold = Space Grotesk."""
    if kind == "sign":
        return ImageFont.truetype(str(_FONTS / "Bungee-Regular.ttf"), round(size * S))
    if kind == "mono":
        return ImageFont.truetype(str(_FONTS / "JetBrainsMono-Bold.ttf"), round(size * S))
    font = ImageFont.truetype(str(_FONTS / "SpaceGrotesk.ttf"), round(size * S))
    font.set_variation_by_name({"text": "Regular", "medium": "Medium", "bold": "Bold"}[kind])
    return font


def _xy(*v):
    return tuple(int(round(x * S)) for x in v)


def _plain(text: str) -> str:
    return " ".join((text or "").replace("*", "").split())


def _sentence(text: str) -> str:
    text = text.strip()
    text = text[:1].upper() + text[1:]
    return text if text[-1:] in ".!?" or text[-2:-1] in (".", "!", "?") else text + "."


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _break(d, word: str, font, width) -> list[str]:
    """A word that is wider than the line on its own (a long link), in pieces that fit."""
    parts, part = [], ""
    for ch in word:
        if part and d.textlength(part + ch, font=font) > width * S:
            parts.append(part)
            part = ""
        part += ch
    return [*parts, part]


def _wrap(d, text: str, kind: str, size: float, width: float, bold: str = "") -> list[list[tuple[str, str]]]:
    """`text` in lines that fit `width`, each a list of (word, font kind). `bold` = its first words, in bold. A new line in
    the text stays one; a word wider than the line (a long link) is broken."""
    space = d.textlength(" ", font=_font(kind, size))
    lines, n_bold = [], len(bold.split())
    for part in (text or "").split("\n"):
        row, used = [], 0.0
        for word in part.split():
            k = "bold" if n_bold > 0 else kind
            n_bold -= 1
            font = _font(k, size)
            pieces = _break(d, word, font, width) if d.textlength(word, font=font) > width * S else [word]
            for piece in pieces:
                w = d.textlength(piece, font=font)
                if row and used + space + w > width * S:
                    lines.append(row)
                    row, used = [], 0.0
                used += w + (space if row else 0)
                row.append((piece, k))
        lines.append(row)
    return lines


def _text(d, x, y, text, kind, size, width, line, fill=INK, bold="") -> float:
    """Wrapped text whose rows are `line` high, each centred in its row; returns the y below it."""
    space = d.textlength(" ", font=_font(kind, size)) / S
    for row in _wrap(d, text, kind, size, width, bold):
        if len({k for _w, k in row}) == 1:
            d.text(_xy(x, y + line / 2), " ".join(w for w, _k in row), font=_font(row[0][1], size), fill=fill, anchor="lm")
        else:
            cx = x
            for word, k in row:
                d.text(_xy(cx, y + line / 2), word, font=_font(k, size), fill=fill, anchor="lm")
                cx += d.textlength(word, font=_font(k, size)) / S + space
        y += line
    return y


def _height(d, text, kind, size, width, line, bold="") -> float:
    return len(_wrap(d, text, kind, size, width, bold)) * line


def _art(d, img: Image.Image, x, y) -> None:
    """Put a picture (already at the drawing size) on the card."""
    base = d._image
    if base.width > 4:  # not while measuring
        base.alpha_composite(img, _xy(x, y))


def _icon(d, name, x, y, size, colour=INK) -> None:
    _art(d, card_art.icon(name, round(size * S), colour), x, y)


def _road_sign(d, name, x, y, size) -> None:
    _art(d, card_art.picture("sign", name, round(size * S), round(size * S)), x, y)


def _icon_box(d, name, x, y, size, pad, bg, fg=INK, border=0.0, radius=0) -> None:
    d.rounded_rectangle(_xy(x, y, x + size, y + size), radius=radius * S, fill=bg, outline=INK if border else None,
                        width=round(border * S))
    _icon(d, name, x + pad, y + pad, size - 2 * pad, fg)


def _para(d, x, y, text, kind, size, width, fill=INK, line=None) -> float:
    """Wrap `text` into `width`; returns the y below it."""
    line = line or size * 1.38
    for row in _wrap(d, " ".join(text.split()), kind, size, width):
        if row:
            d.text(_xy(x, y), " ".join(w for w, _k in row), font=_font(kind, size), fill=fill)
            y += line
    return y


def _measure(fn, *args) -> float:
    return fn(ImageDraw.Draw(Image.new("RGBA", (4, 4))), *args)


def _rule(d, y) -> None:
    d.line(_xy(PAD, y, W - PAD, y), fill=INK, width=2 * S)


def _tag(d, x, y, text, bg, fg=INK, size=12) -> float:
    font = _font("mono", size)
    w = d.textlength(text, font=font) / S + 14
    d.rectangle(_xy(x, y, x + w, y + size + 10), fill=bg, outline=INK, width=2 * S)
    d.text(_xy(x + 7, y + (size + 10) / 2 + 0.5), text, font=font, fill=fg, anchor="lm")
    return x + w


def _tick(d, x, y) -> None:
    d.line([_xy(x + 1, y + 8), _xy(x + 5, y + 13), _xy(x + 14, y + 1)], fill=GREEN_DK, width=3 * S, joint="curve")


def _cross(d, x, y) -> None:
    d.line([_xy(x + 2, y + 2), _xy(x + 13, y + 13)], fill=RED_DK, width=3 * S)
    d.line([_xy(x + 13, y + 2), _xy(x + 2, y + 13)], fill=RED_DK, width=3 * S)


def _badge(d, shape: str, label: str) -> None:
    """Diamond = policy, circle = onboarding, square = awareness."""
    cx, cy, r = PAD + 32, 62, 30
    if shape == "policy":
        pts = [(cx, cy - r - 4), (cx + r + 4, cy), (cx, cy + r + 4), (cx - r - 4, cy)]
        d.polygon([_xy(px + 3, py + 3) for px, py in pts], fill=INK)
        d.polygon([_xy(*p) for p in pts], fill=YELLOW, outline=INK, width=3 * S)
    elif shape == "onboarding":
        d.ellipse(_xy(cx - r + 3, cy - r + 3, cx + r + 3, cy + r + 3), fill=INK)
        d.ellipse(_xy(cx - r, cy - r, cx + r, cy + r), fill=YELLOW, outline=INK, width=3 * S)
    else:
        d.rectangle(_xy(cx - r + 3, cy - r + 3, cx + r + 3, cy + r + 3), fill=INK)
        d.rectangle(_xy(cx - r, cy - r, cx + r, cy + r), fill=YELLOW, outline=INK, width=3 * S)
    d.text(_xy(cx, cy + 1), label, font=_font("sign", 20), fill=INK, anchor="mm")


def _header(d, shape, label, eyebrow, title, right="", sub="") -> float:
    """The same header on every card; returns the y below it."""
    _badge(d, shape, label)
    x = PAD + 84
    d.text(_xy(x, 30), eyebrow.upper(), font=_font("mono", 11), fill=MUTED)
    if right:
        d.text(_xy(W - PAD, 30), right.upper(), font=_font("mono", 11), fill=MUTED, anchor="ra")
    y = _para(d, x, 46, title.upper(), "sign", 24, W - PAD - x, line=30)
    if sub:
        y = _para(d, x, y + 2, sub.upper(), "mono", 10, W - x - PAD, fill=MUTED, line=16)
    return max(y, 100) + 14


def _title(d, mark, size: float, small: str, title: str) -> float:
    """The header of the newer cards: mark(x, y) draws the picture, `size` square; returns the y below it."""
    x = PAD + size + 17
    width = W - PAD - x
    h_small, h_title = _height(d, small, "medium", 17.5, width, 24), _height(d, title, "sign", 26, width, 30)
    h = max(size, h_small + h_title)
    top = 34
    mark(PAD, top + (h - size) / 2)
    y = _text(d, x, top + (h - h_small - h_title) / 2, small, "medium", 17.5, width, 24, fill=SUB)
    _text(d, x, y, title, "sign", 26, width, 30)
    return top + h + 15


def _black_icon(d, name):
    return lambda x, y: _icon_box(d, name, x, y, 72, 12.5, INK, YELLOW)


def _diamond(d, label):
    def mark(x, y):
        c = 36
        d.polygon([_xy(x + c, y), _xy(x + 2 * c, y + c), _xy(x + c, y + 2 * c), _xy(x, y + c)], fill=YELLOW, outline=INK,
                  width=round(3.75 * S))
        d.text(_xy(x + c, y + c + 1), label, font=_font("sign", 21), fill=INK, anchor="mm")
    return mark


def _line(d, y) -> None:
    d.line(_xy(PAD, y, W - PAD, y), fill=INK, width=round(2.5 * S))


def _sign(d, y, label, draw_body, fill=YELLOW, label_fill=None, x0=PAD, x1=W - PAD) -> float:
    """The one way every card says what to do: an ink label on a coloured
    sign. draw_body(d, x, top, width) draws the inside and returns its bottom."""
    font = _font("mono", 11)
    lw = d.textlength(label, font=font) / S + 18
    x = x0 + lw + 14
    inner = x1 - x - 14
    h = _measure(draw_body, x, 0, inner) + 10
    d.rectangle(_xy(x0 + 4, y + 4, x1 + 4, y + h + 4), fill=INK)
    d.rectangle(_xy(x0, y, x1, y + h), fill=fill, outline=INK, width=3 * S)
    d.rectangle(_xy(x0, y, x0 + lw, y + h), fill=INK)
    d.text(_xy(x0 + lw / 2, y + h / 2 + 1), label, font=font, fill=label_fill or fill, anchor="mm")
    draw_body(d, x, y, inner)
    return y + h + 4


def _action(d, y, text, label="DO THIS", fill=YELLOW, fg=INK, **kw) -> float:
    return _sign(d, y, label, lambda dd, x, top, width: _para(dd, x, top + 10, text, "bold", 17, width, fill=fg, line=24),
                 fill=fill, **kw)


def _action_list(d, y, items, label) -> float:
    """The action sign holding several lines."""
    def body(dd, x, top, width):
        yy = top + 10
        for item in items:
            dd.text(_xy(x, yy), "›", font=_font("bold", 17), fill=INK)
            yy = _para(dd, x + 18, yy, item, "bold", 17, width - 18, line=24) + 4
        return yy
    return _sign(d, y, label, body, fill=YELLOW_SOFT, label_fill=YELLOW)


def _is_policy(kind: str) -> bool:
    """A company's own policy card, as opposed to one AIDL wrote."""
    return kind.startswith(("aup-", "nug-aup_"))


def _footer(d, y, press: str, *, aidl_brand: bool = True, full: bool = False, note: str = "") -> float:
    """`press` names the button under the card; a card with no button (a nugget) gives a `note` instead."""
    x0, x1 = (0, W) if full else (PAD, W - PAD)
    d.line(_xy(x0, y, x1, y), fill=INK, width=round((3.75 if full else 2) * S))
    if aidl_brand:  # _add_logo puts the AIDL logo on the left
        d.text(_xy(PAD + 46, y + 24), AIDL_DOMAIN, font=_font("mono", 13), fill=MUTED, anchor="lm")
    d.text(_xy(W - PAD, y + 24), note.upper() or f"PRESS  {press}  BELOW", font=_font("mono", 13), fill=MUTED,
           anchor="rm")
    return y + 48


# ---------- policy cards ----------

_STOP = re.compile(r"\b(must not|never|not allowed|prohibited|may not|do not|don't|not permitted|must never)\b", re.I)
_GO = re.compile(r"\b(may|allowed|permitted|can)\b", re.I)
_SENTENCES = re.compile(r"(?<=\.)\s+(?=[A-Z])")


def _statements(rules: list[tuple]) -> list:
    """Every rule as a single statement; approved AI tools come as ("tool", name)."""
    out = []
    for rule in rules:
        if rule[0] == "text":
            out += [s.strip() for s in _SENTENCES.split(rule[1])]
        else:
            out += [("tool", i) if rule[1] == "Approved AI tools" else i for i in rule[2]]
    return out


def _go_stop(statement) -> str:
    """go / stop / always, from the wording ("may" / "must not" / the rest)."""
    if isinstance(statement, tuple):
        return "go"
    if statement.lower().startswith("only "):
        return "always"
    if _STOP.search(statement):
        return "stop"
    return "go" if _GO.search(statement) and "must" not in statement.lower() else "always"


def _uploaded(rules: list[tuple]) -> tuple[list, list, list] | None:
    """An uploaded policy's card (aup_upload.to_points): (do, don't, the rest),
    when it has both."""
    if any(r[0] != "text" for r in rules):
        return None
    texts = [r[1] for r in rules]
    go = [t[4:] for t in texts if t.startswith("Do: ")]
    stop = [t[7:] for t in texts if t.startswith("Don't: ")]
    rest = [t for t in texts if not t.startswith(("Do: ", "Don't: "))]
    return (go, stop, rest) if go and stop else None


def _big_rule(rules: list[tuple]) -> list[str]:
    out = []
    for rule in rules:
        out += [s.strip() for s in _SENTENCES.split(rule[1])] if rule[0] == "text" else [rule[3]]
    return out


def _layout(n: int, rules: list[tuple], prefer: str = "") -> str:
    """D one big rule · A numbered rules · B Go / Stop · C handbook page.
    Picked from the topic and the card's content, never by the admin. `prefer`: the layout the
    organization's question set asks for (policy_cards.layout), instead of TOPIC_LAYOUT."""
    if _uploaded(rules):
        return "B"
    want = prefer or TOPIC_LAYOUT[n]
    if want == "B" and not {"go", "stop"} <= {_go_stop(s) for s in _statements(rules)}:
        return "A"
    if want == "D" and len(_big_rule(rules)) > 4:
        return "A"
    return want


def _draw_numbered(d, y, rules) -> float:
    for num, rule in enumerate(rules, 1):
        _rule(d, y)
        y += 12
        d.rectangle(_xy(PAD, y + 2, PAD + 26, y + 28), fill=INK)
        d.text(_xy(PAD + 13, y + 15), str(num), font=_font("mono", 13), fill=YELLOW, anchor="mm")
        x = PAD + 42
        if rule[0] == "text":
            y = _para(d, x, y, rule[1], "text", 17, W - x - PAD) + 10
        else:
            y = _para(d, x, y, rule[1], "bold", 17, W - x - PAD) + 2
            for item in rule[2]:
                d.text(_xy(x + 4, y), "–", font=_font("text", 16), fill=MUTED)
                y = _para(d, x + 22, y, item, "text", 16, W - x - PAD - 22, line=22.5)
            y += 10
    return y + 4


def _draw_go_stop(d, y, go, stop, always, label) -> float:
    _rule(d, y)
    top = y + 16
    col = (W - 2 * PAD - 22) / 2
    bottoms = []
    for name, items, bg, fg, x, mark in (("GO", go, GREEN, INK, PAD, _tick),
                                         ("STOP", stop, RED, WHITE, PAD + col + 22, _cross)):
        yy = top
        _tag(d, x, yy, name, bg, fg)
        yy += 34
        for item in items:
            mark(d, x, yy + 4)
            yy = _para(d, x + 24, yy, _sentence(item), "text", 16, col - 26, line=22.5) + 8
        bottoms.append(yy)
    d.line(_xy(PAD + col + 11, top, PAD + col + 11, max(bottoms)), fill=INK, width=2 * S)
    y = max(bottoms) + 8
    if always:
        y = _action_list(d, y, [_sentence(s) for s in always], label) + 14
    return y


def _draw_handbook(d, y, rules) -> float:
    font = _font("mono", 11)
    w = d.textlength("REQUIRED", font=font) / S + 16
    d.rectangle(_xy(W - PAD - w, 50, W - PAD, 72), fill=WHITE, outline=RED, width=2 * S)
    d.text(_xy(W - PAD - w / 2, 61), "REQUIRED", font=font, fill=RED, anchor="mm")
    first, rest = rules[0], rules[1:]
    inner = W - 2 * PAD - 36

    def key_rule(dd, top):
        if first[0] == "text":
            return _para(dd, PAD + 18, top + 14, first[1], "bold", 18, inner, line=25) + 14
        yy = _para(dd, PAD + 18, top + 14, first[1] + ":", "bold", 18, inner, line=25) + 4
        for item in first[2]:
            dd.text(_xy(PAD + 20, yy), "–", font=_font("text", 16), fill=MUTED)
            yy = _para(dd, PAD + 40, yy, item, "text", 16, inner - 22, line=22.5)
        return yy + 14

    h = _measure(key_rule, y) - y
    d.rectangle(_xy(PAD, y, W - PAD, y + h), fill=CREAM, outline=INK, width=3 * S)
    key_rule(d, y)
    y += h + 16
    width = W - 2 * PAD
    for rule in rest:
        d.text(_xy(PAD + 2, y), "›", font=_font("bold", 18), fill=RED)
        if rule[0] == "text":
            y = _para(d, PAD + 22, y, rule[1], "text", 16, width - 22, line=23) + 8
        else:
            y = _para(d, PAD + 22, y, rule[1] + ":", "bold", 16, width - 22, line=23) + 2
            for item in rule[2]:
                d.text(_xy(PAD + 26, y), "–", font=_font("text", 15), fill=MUTED)
                y = _para(d, PAD + 44, y, item, "text", 15, width - 44, line=21.5)
            y += 8
    return y


def _draw_big_rule(d, y, rules) -> float:
    head, *support = _big_rule(rules)
    _rule(d, y)
    y = _para(d, PAD, y + 18, head, "bold", 30, W - 2 * PAD, line=38) + 10
    d.rectangle(_xy(PAD, y, PAD + 80, y + 8), fill=YELLOW, outline=INK, width=2 * S)
    y += 26
    for line in support:
        _rule(d, y)
        y = _para(d, PAD + 10, y + 12, f"›  {line}", "text", 17, W - 2 * PAD - 10, line=24) + 10
    return y


def _rail(d, y, n) -> float:
    """Where this point sits among the 14."""
    seg = (W - 2 * PAD - 13 * 4) / 14
    for i in range(14):
        x = PAD + i * (seg + 4)
        lit = i + 1 == n
        d.rectangle(_xy(x, y, x + seg, y + 8), fill=YELLOW if lit else CREAM2, outline=INK if lit else CREAM2,
                    width=2 * S)
    return y + 22


def _point_card(d, org, n: int, sign: str) -> float:
    """A policy point in the newer sets: its road sign, a sign for each rule, the legend, who and where."""
    from . import aup_store
    from .policy_cards import short, visible_lines

    total = getattr(aup_store, "point_count", lambda _org: len(_signs(org)))(org)
    name = f"{org.name} AI policy" if _paid(org) else "AI policy"
    saved = aup_store.card(org, n)
    y = _title(d, lambda x, yy: _road_sign(d, sign, x, yy, 78), 78, f"{name}, point {n} of {total}",
               (saved or {}).get("title") or short(org, n))
    rows = [r for line in visible_lines(org, saved["lines"]) for r in card_art.rows_of(line)] if saved else []
    if not rows:
        _line(d, y)
        return _footer(d, _text(d, PAD, y + 16, "The AI policy is still being set up.", "medium", 20, W - 2 * PAD, 28) + 16,
                       "I AGREE", aidl_brand=False)
    x = PAD + 63
    for row in rows:
        _line(d, y)
        h = _height(d, row, "medium", 20, W - PAD - x, 27.6)
        full = max(h, 47.5) + 25
        _road_sign(d, card_art.RULE_SIGNS[card_art.sign_of(row)], PAD, y + (full - 47.5) / 2, 47.5)
        _text(d, x, y + (full - h) / 2, row, "medium", 20, W - PAD - x, 27.6)
        y += full
    _line(d, y)
    y += 13
    cx = PAD
    for k in sorted({card_art.sign_of(r) for r in rows}):
        word = card_art.MEANINGS[k]
        w = 31 + d.textlength(word, font=_font("medium", 17.5)) / S
        if cx > PAD and cx + w > W - PAD:
            cx, y = PAD, y + 31
        _road_sign(d, card_art.RULE_SIGNS[k], cx, y, 25)
        _text(d, cx + 31, y, word, "medium", 17.5, 400, 25, fill=SUB)
        cx += w + 18
    scope = _scope(org)
    return _footer(d, _scope_panel(d, y + 41, scope), "I AGREE", aidl_brand=False, full=bool(scope))


def _scope_panel(d, y, scope) -> float:
    if not scope:
        return y
    gap = 22
    col = (W - 2 * PAD - gap * (len(scope) - 1)) / len(scope)
    width = col - 53
    bottom = max(y + 40 + _height(d, text, "medium", 17, width, 23.8) for _heading, text in scope) + 17
    d.rectangle(_xy(0, y, W, bottom), fill=SCOPE_BG)
    d.line(_xy(0, y, W, y), fill=INK, width=round(3.75 * S))
    for i, ((heading, text), icon) in enumerate(zip(scope, ("people", "laptop"))):
        x = PAD + i * (col + gap)
        _icon_box(d, icon, x, y + 18, 40, 7.5, INK, YELLOW)
        _text(d, x + 53, y + 16, heading, "bold", 17, width, 24)
        _text(d, x + 53, y + 40, text, "medium", 17, width, 23.8)
    return bottom


def _policy_card(d, org, n: int) -> float:
    signs = _signs(org)
    if signs:
        return _point_card(d, org, n, signs[min(n, len(signs)) - 1])

    from .aup_store import card
    from .policy_cards import card_rules, layout as set_layout, short

    who = org.name if _paid(org) else "AIDL"
    y = _header(d, "policy", str(n), f"{_short(who, 28)} · AI policy · point {n} of 14", short(org, n))
    saved = card(org, n)
    rules = card_rules(org, n, saved["lines"]) if saved else []
    if not rules:
        _rule(d, y)
        y = _para(d, PAD, y + 16, "The AI policy is still being set up.", "text", 17, W - 2 * PAD) + 10
    else:
        layout = _layout(n, rules, set_layout(org, n))
        if layout == "A":
            y = _draw_numbered(d, y, rules)
        elif layout == "C":
            y = _draw_handbook(d, y, rules)
        elif layout == "D":
            y = _draw_big_rule(d, y, rules)
        elif _uploaded(rules):
            go, stop, rest = _uploaded(rules)
            y = _draw_go_stop(d, y, go, stop, rest, "IN SHORT")
        else:
            sts = _statements(rules)
            y = _draw_go_stop(d, y, [f"Use {s[1]}" if isinstance(s, tuple) else s for s in sts if _go_stop(s) == "go"],
                              [s for s in sts if _go_stop(s) == "stop"],
                              [s for s in sts if _go_stop(s) == "always"], "ALWAYS")
    return _footer(d, _rail(d, y + 6, n), "I AGREE", aidl_brand=False)


# ---------- onboarding ----------

def _signal(d, y, rows) -> float:
    """A working traffic signal. rows: (title, line, [(icon, words)], closing line) for red, amber, green."""
    left, x = 110, PAD + 125
    width = W - PAD - x
    inner = width - 12.5 - 17 - 21
    col = (inner - 15) / 2

    def panel(top, i, draw):
        title, note, items, end = rows[i]
        yy = top + 14
        tx = x + 29.5
        put = _text if draw else (lambda dd, _x, y0, text, kind, size, w, line, **_k: y0 + _height(dd, text, kind, size, w, line))
        yy = put(d, tx, yy, title, "sign", 22.5, inner, 27)
        if note:
            yy = put(d, tx, yy + 2, note, "medium", 20, inner, 27)
        yy += 11
        for r in range(0, len(items), 2):
            pair = items[r:r + 2]
            room = (col if len(pair) == 2 else inner) - 59  # a picture on its own row has the whole width
            heights = [_height(d, words, "medium", 18.5, room, 23.5) for _icon_name, words in pair]
            row = max(47.5, *heights)
            for j, ((name, words), h) in enumerate(zip(pair, heights)):
                if draw:
                    cx = tx + j * (col + 15)
                    _icon_box(d, name, cx, yy + (row - 47.5) / 2, 47.5, 9, WHITE, border=2.5, radius=10)
                    _text(d, cx + 59, yy + (row - h) / 2, words, "medium", 18.5, room, 23.5)
            yy += row + 10
        if end:
            yy = put(d, tx, yy + 1, end, "bold", 20, inner, 27)
        else:
            yy -= 6
        return yy + 14

    tops, yy = [], y
    for i in range(3):
        bottom = panel(yy + 6, i, False)
        tops.append((yy + 6, bottom))
        yy = bottom + 6
    cx = PAD + left / 2
    d.rectangle(_xy(cx - 10, yy - 2, cx + 10, yy + 36), fill=INK)
    d.rectangle(_xy(cx - 35, yy + 36, cx + 35, yy + 46), fill=INK)
    d.rounded_rectangle(_xy(PAD, y, PAD + left, yy), radius=25 * S, fill=HOUSING, outline=INK, width=5 * S)
    for i, (top, bottom) in enumerate(tops):
        lamp, icon, colour, tint = LAMPS[i]
        mid = (top + bottom) / 2
        _lamp(d, lamp, icon, cx, mid)
        d.rectangle(_xy(x, top, x + width, bottom), fill=tint, outline=INK, width=round(3.75 * S))
        d.rectangle(_xy(x, top, x + 12.5, bottom), fill=colour, outline=INK, width=round(2 * S))
        panel(top, i, True)
    return yy + 46


def _lamp(d, lamp, icon, cx, cy) -> None:
    """A lit lamp, 78 across, with its hood and glow, and the picture in it."""
    _art(d, card_art.picture("lamp", lamp, 150 * S, 150 * S), cx - 75, cy - 75)
    _icon(d, icon, cx - 21, cy - 21, 42)


def _lead(d, y, text) -> float:
    _line(d, y)
    return _text(d, PAD, y + 15, text, "bold", 22.5, W - 2 * PAD, 29) + 16


def _traffic_light(d, org) -> float:
    words = traffic(org)
    own = _own_lights(org)
    y = _title(d, _black_icon(d, "light"), 72, "Onboarding card 1 of 2", words["title"])
    y = _lead(d, y, words["intro"])
    rows = []
    for key, (label, sub, *_colours, items, action), icons in zip("rag", words["lights"], words["icons"]):
        added = [(card_art.pick(t, (), "data", hospital=_hospital(org)), t) for t in own.get(key) or []]
        rows.append((label.replace(" · ", ": ").capitalize(), sub, [*zip(icons, items), *added], action))
    return _footer(d, _signal(d, y, rows) + 20, "GOT IT")


def _highway_code(d, org) -> float:
    words = highway(org)
    y = _title(d, _diamond(d, "2"), 72, "Onboarding card 2 of 2", words["title"])
    x = PAD + 92
    width = W - PAD - x
    for shape, title, body in words["rules"]:
        _line(d, y)
        h_title, h_body = _height(d, title, "bold", 20, width, 28), _height(d, body, "medium", 20, width, 28)
        full = max(72.5, h_title + h_body) + 28
        _road_sign(d, shape, PAD, y + (full - 72.5) / 2, 72.5)
        yy = _text(d, x, y + (full - h_title - h_body) / 2, title, "bold", 20, width, 28)
        _text(d, x, yy, body, "medium", 20, width, 28)
        y += full
    h = _height(d, words["remember"], "bold", 20, W - 2 * PAD - 42, 28)
    y += 4
    d.rectangle(_xy(PAD, y, W - PAD, y + h + 32), fill=YELLOW, outline=INK, width=round(3.75 * S))
    _text(d, PAD + 21, y + 16, words["remember"], "bold", 20, W - 2 * PAD - 42, 28)
    return _footer(d, y + h + 52, "GOT IT")


# ---------- awareness ----------

def _scene(d, y, icon: str, n: int, *, by: str = "car") -> float:
    """A vehicle driving up to a sign that shows what the card is about."""
    w, h = W - 2 * PAD, 204
    _art(d, card_art.picture("scene", str(n % 3), w * S, h * S), PAD, y)
    _art(d, card_art.picture("scene", by, 198 * S, 96 * S),
         PAD + (65 + n % 5 * 18) * 1.2, y + 69 * 1.2)
    _icon(d, icon, PAD + 434 * 1.2, y + 21 * 1.2, 86.4)
    d.rectangle(_xy(PAD, y, W - PAD, y + h), outline=INK, width=round(3.75 * S))
    return y + h + 14


def _picture_rows(d, y, rows) -> float:
    """rows: (picture, text, its first words in bold). A picture is an icon, or a sign as ("sign", name)."""
    x = PAD + 80
    width = W - PAD - x
    for i, (name, text, bold) in enumerate(rows):
        _line(d, y)
        h = _height(d, text, "medium", 20, width, 28.4, bold=bold)
        full = max(62, h) + 27
        top = y + (full - 62) / 2
        if isinstance(name, tuple):
            _road_sign(d, name[1], PAD, top, 62)
        else:
            _icon_box(d, name, PAD, top, 62, 12.5, SKY if i % 2 else YELLOW, border=3.75)
        _text(d, x, y + (full - h) / 2, text, "medium", 20, width, 28.4, bold=bold)
        y += full
    return y


def _do_this(d, y, text) -> float:
    x = PAD + 93
    width = W - PAD - x - 18
    h = _height(d, text, "bold", 20, width, 28.4)
    full = max(57, h) + 32
    d.rectangle(_xy(PAD, y, W - PAD, y + full), fill=INK)
    _icon(d, "wheel", PAD + 18, y + (full - 57) / 2, 57, YELLOW)
    _text(d, x, y + (full - h) / 2, text, "bold", 20, width, 28.4, fill=WHITE)
    return y + full


_LABEL = re.compile(r"([A-Z][\w-]*(?: [\w-]+){0,2}:) .", re.S)


def _awareness(d, org, no: str) -> float:
    from .plans import card_by_no

    card = card_by_no(no) or {}
    kind, title = card.get("type", ""), _plain(card.get("title", ""))
    hospital = no.startswith("H")
    topic = card_art.topic_icon(card.get("code", ""))
    is_signal = title == TRAFFIC["title"]
    main = "light" if is_signal else card_art.pick(title, (), topic, hospital=hospital)
    y = _title(d, _black_icon(d, "light" if is_signal else TYPE_MARK.get(kind, "chip")), 72,
               ", ".join(x for x in (kind, f"card {no}") if x), title)
    hook = _plain(card.get("hook", ""))
    if is_signal:
        y = _lead(d, y, hook)
        words = signal_card(no)
        y = _signal(d, y, [(t, "", items, "") for t, items in words]) + 16
    else:
        y = _scene(d, y, main, int(re.sub(r"\D", "", no) or 0), by=vehicle(no))
        y = _text(d, PAD, y, hook, "bold", 25, W - 2 * PAD, 32.5) + 10
        rows, used = [], [main]
        for sentence in card_art.sentences(_plain(card.get("message", ""))):
            if sentence:
                used.append(card_art.pick(sentence, used, topic, hospital=hospital))
                label = _LABEL.match(sentence)
                rows.append((used[-1], sentence, label.group(1) if label else ""))
        y = _picture_rows(d, y, rows) + 8
    action = re.sub(r"^do this\s*:\s*", "", _plain(card.get("action", "")), flags=re.I)
    if action:
        y = _do_this(d, y, f"Do this: {action}") + 20
    return _footer(d, y, "GOT IT")


def _policy_awareness(d, org, card_id: str) -> float:
    """A ready-made awareness card from the AI policy (policy_awareness.py)."""
    from .policy_awareness import by_id

    card = by_id(card_id) or {"title": "", "lines": []}
    main = PAW_ICON.get(card_id, "doc")
    y = _title(d, _black_icon(d, main), 72, "From your AI policy", card["title"])
    lines = [_plain(line) for line in card["lines"]]
    y = _scene(d, y, main, len(card_id))
    if lines and lines[0].endswith(":"):
        y = _text(d, PAD, y, lines.pop(0), "bold", 22.5, W - 2 * PAD, 29) + 8
    closing = lines.pop() if lines and lines[-1].startswith(("Not sure", "Your screen")) else ""
    rows, used = [], [main]
    for line in lines:
        if card_id.startswith(("never", "not-allowed")):
            rows.append((("sign", "stop"), line, ""))
        elif card_id == "who-it-covers":
            rows.append(("person", line, ""))
        else:
            used.append(card_art.pick(line, used, main))
            rows.append((used[-1], line, ""))
    y = _picture_rows(d, y, rows) + 8
    if closing:
        y = _do_this(d, y, closing) + 20
    return _footer(d, y, "GOT IT")


# ---------- nuggets (nuggets.py) ----------

def _nugget(d, org, source: str, idx: int) -> float:
    """One idea from a card the person already acknowledged. The badge is the parent card's (circle = onboarding,
    diamond = policy); no button, so the footer says nothing needs doing."""
    from .nuggets import get

    n = get(org, source, idx) or {"shape": "onboarding", "badge": "", "title": "", "from": "", "lead": "", "points": [],
                                  "of": 1}
    signs = _signs(org) if n["shape"] == "policy" else []
    if signs:
        sign, size = signs[min(int(n["badge"] or 1), len(signs)) - 1], 78
        mark = lambda x, yy: _road_sign(d, sign, x, yy, size)  # noqa: E731
    else:
        size, mark = 72, _black_icon(d, "light") if source == "traffic_light" else _diamond(d, n["badge"])
    parts = [org.name if n["shape"] == "policy" and _paid(org) else "", f"Quick tip {idx} of {n['of']}"]
    if n["from"] != n["title"]:
        parts.append(n["from"])
    y = _title(d, mark, size, ", ".join(p for p in parts if p), n["title"])
    _line(d, y)
    y += 20
    if source == "traffic_light":
        col = n["colour"]
        lamp, icon = next((a, b) for a, b, c, _tint in LAMPS if c == col)
        d.rounded_rectangle(_xy(PAD, y, PAD + 126, y + 126), radius=20 * S, fill=HOUSING, outline=INK, width=4 * S)
        _lamp(d, lamp, icon, PAD + 63, y + 65)
        x = PAD + 150
        _tag(d, x, y, n["tag"], col, WHITE if col == RED else INK)
        yy = _para(d, x, y + 40, n["lead"], "bold", 22, W - x - PAD, line=29) + 6
        for item in n["points"]:
            d.text(_xy(x, yy), "•", font=_font("bold", 17), fill="#B37A00" if col == AMBER else col)
            yy = _para(d, x + 20, yy, item, "text", 18, W - x - PAD - 20, line=25) + 3
        y = max(yy, y + 132) + 14
        y = _action(d, y, n["action"], fill=col, fg=INK if col != RED else WHITE) + 20
    elif source == "highway_code":
        x = PAD + 104
        yy = _text(d, x, y + 6, n["lead"], "medium", 22, W - x - PAD, 31) + 6
        _road_sign(d, n["sign"], PAD, (y + yy) / 2 - 38, 76)
        y = max(yy, y + 84) + 20
    else:
        if n.get("tag"):
            good = n["tag"] == "DO"
            _tag(d, PAD, y, n["tag"], GREEN if good else RED, INK if good else WHITE)
            y += 38
        if n["points"]:
            y = _para(d, PAD, y, n["lead"] + ":", "bold", 24, W - 2 * PAD, line=32) + 8
            for item in n["points"]:
                d.text(_xy(PAD + 4, y), "›", font=_font("bold", 20), fill=RED)
                y = _para(d, PAD + 26, y, item, "text", 20, W - 2 * PAD - 26, line=28) + 6
        else:
            y = _para(d, PAD, y, n["lead"], "bold", 28, W - 2 * PAD, line=37) + 8
            d.rectangle(_xy(PAD, y, PAD + 80, y + 8), fill=YELLOW, outline=INK, width=2 * S)
            y += 22
        y += 10
    return _footer(d, y, "", aidl_brand=n["shape"] != "policy", note="One idea · nothing to do")


# ---------- the finished card ----------

def _strip_background(logo: Image.Image, threshold: int = 230) -> Image.Image:
    """Remove near-white pixels from a logo so only the design remains —
    logos uploaded with a white background become transparent, giving a
    cleaner watermark."""
    logo = logo.convert("RGBA")
    r, g, b, a = logo.split()
    white = ImageChops.lighter(
        ImageChops.lighter(r.point(lambda v: 255 if v > threshold else 0),
                           g.point(lambda v: 255 if v > threshold else 0)),
        b.point(lambda v: 255 if v > threshold else 0),
    ).point(lambda v: 0 if v == 255 else 255)
    logo.putalpha(ImageChops.darker(a, white))
    bbox = logo.getbbox()
    return logo.crop(bbox) if bbox else logo


def logo_watermark(img: Image.Image, logo: Image.Image, *, angle: float = 28, width_ratio: float = 0.7,
                   opacity: float = 0.10, **_kw) -> None:
    """The company logo, slanted and faint, across `img` — as large as fits so
    even wide text logos stay readable."""
    logo = _strip_background(logo)
    aspect = logo.width / max(1, logo.height)
    w = img.width * width_ratio
    h = logo.height * w / logo.width
    if aspect > 3:
        h = max(h, img.height * 0.40)
        w = logo.width * h / logo.height
    cos, sin = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    fit = min(1, img.width / (w * cos + h * sin), img.height / (w * sin + h * cos))
    mark = logo.resize((max(1, int(w * fit)), max(1, int(h * fit))), Image.LANCZOS)
    mark = mark.rotate(angle, expand=True, resample=Image.BICUBIC)
    mark.putalpha(mark.getchannel("A").point(lambda a: int(a * opacity)))
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    layer.paste(mark, ((img.width - mark.width) // 2, (img.height - mark.height) // 2), mark)
    img.alpha_composite(layer)


@lru_cache(maxsize=4)
def _aidl_logo(width: int, opacity: float = 1.0) -> Image.Image:
    logo = Image.open(_AIDL_LOGO).convert("RGBA")
    logo = logo.resize((width * S, round(logo.height * width * S / logo.width)), Image.LANCZOS)
    if opacity < 1:
        logo.putalpha(logo.getchannel("A").point(lambda a: int(a * opacity)))
    return logo


def _aidl_watermark(img: Image.Image) -> None:
    """The AIDL logo, faint, in the middle of the card."""
    mark = _aidl_logo(WATERMARK_LOGO, WATERMARK_OPACITY)
    img.alpha_composite(mark, ((img.width - mark.width) // 2, max(0, (img.height - mark.height) // 2)))


def _add_logo(img: Image.Image) -> None:
    """The AIDL logo in the footer."""
    foot = _aidl_logo(FOOTER_LOGO)
    img.alpha_composite(foot, (PAD * S, img.height - 24 * S - foot.height // 2))


def _watermark(body: Image.Image, org, kind: str = "") -> None:
    """Behind every card: the company's logo (monochrome gray), else its name.
    Trial: AIDL's logo, except on policy cards, which never carry it."""
    logo = brand_logo(org)
    if logo is not None:
        logo_watermark(body, logo, **COMPANY_MARK)
    elif _paid(org):
        text_watermark(body, org.name, angle=COMPANY_MARK["angle"], opacity=0.09, width_ratio=0.9, spacing=0.02,
                       font=ImageFont.truetype(str(_FONTS / "Bungee-Regular.ttf"), 200))
    elif not _is_policy(kind):
        _aidl_watermark(body)


def _show_through_panels(body: Image.Image, background: Image.Image) -> None:
    """Pale panels are filled over the watermark: tint it into them instead."""
    drawn = body.convert("RGB")
    mask = Image.new("L", body.size, 0)
    for colour in PANELS:
        same = ImageChops.difference(drawn, Image.new("RGB", body.size, colour)).convert("L").point(lambda v: 255 if v == 0 else 0)
        mask = ImageChops.lighter(mask, same)
    body.paste(ImageChops.multiply(drawn, background.convert("RGB")).convert("RGBA"), (0, 0), mask)


def _frame(body: Image.Image) -> Image.Image:
    """Outline, hard shadow and the hazard stripe around the drawn card."""
    out = Image.new("RGBA", (body.width + (SHADOW + 2) * S, body.height + (SHADOW + 2) * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(out)
    bottom = body.height / S
    d.rectangle(_xy(SHADOW, SHADOW, W + SHADOW, bottom + SHADOW), fill=INK)
    out.paste(body, (0, 0))
    stripe = Image.new("RGBA", _xy(W, 15), YELLOW)
    sd = ImageDraw.Draw(stripe)
    for i in range(-1, W // 35 + 1):
        x = i * 35
        sd.polygon([_xy(x, 15), _xy(x + 9, 0), _xy(x + 27, 0), _xy(x + 18, 15)], fill=INK)
    out.paste(stripe, (0, 0))
    d.line(_xy(0, 15, W, 15), fill=INK, width=3 * S)
    d.rectangle(_xy(0, 0, W, bottom), outline=INK, width=3 * S)
    return out


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=6)  # optimize=True takes seconds on the server
    return buf.getvalue()


def _draw(kind: str, d, org) -> float:
    if kind == "traffic_light":
        return _traffic_light(d, org)
    if kind == "highway_code":
        return _highway_code(d, org)
    if kind.startswith("aup-"):
        return _policy_card(d, org, int(kind[4:]))
    if kind.startswith("pkg-"):
        return _awareness(d, org, kind[4:])
    if kind.startswith("paw-"):
        return _policy_awareness(d, org, kind[4:])
    if kind.startswith("nug-"):
        from .nuggets import parse_kind

        return _nugget(d, org, *parse_kind(kind))
    raise ValueError(kind)


def render(kind: str, org) -> bytes:
    bottom = _measure(lambda d: _draw(kind, d, org))
    background = Image.new("RGBA", (W * S, int(bottom * S)), WHITE)
    _watermark(background, org, kind)  # first, so everything sits on top of it
    body = background.copy()
    _draw(kind, ImageDraw.Draw(body), org)
    _show_through_panels(body, background)
    if not _is_policy(kind):
        _add_logo(body)
    return _png(_frame(body))


def alt_text(kind: str, org=None) -> str:
    """The image's alt text: just the card's name. Slack shows it as the
    tooltip when the mouse is over the image, so it stays short (it can't be
    empty); the card's words are in the image and the message text."""
    if kind.startswith("aup-"):
        from .policy_cards import short

        return f"Policy card · {short(org, int(kind[4:])) or 'AI policy'}"
    if kind.startswith("paw-"):
        from .policy_awareness import by_id

        return (by_id(kind[4:]) or {}).get("title") or "AI awareness"
    if kind.startswith("nug-"):
        from .nuggets import parse_kind, title_of

        parsed = parse_kind(kind)
        return f"Quick tip · {title_of(parsed[0], org)}" if parsed else "Quick tip"
    if kind.startswith("pkg-"):
        from .plans import card_by_no

        return _plain((card_by_no(kind[4:]) or {}).get("title", "")) or "Awareness card"
    if kind == "highway_code":
        return "The Highway Code"
    return "Traffic Light Check"
