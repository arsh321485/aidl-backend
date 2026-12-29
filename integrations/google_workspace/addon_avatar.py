"""The licence avatar picker in the Gmail side panel, so nobody leaves Gmail to make one.

    open_card(user, org)          "Pick your licence avatar": the avatar now as one large picture, ready-made
                                  ones, skin and outfit colours, and drop-downs for the rest
    handle(user, org, do, event)  every tap: read the choice, draw the card again; "Create my licence" saves it

The avatar is drawn here, on the server: Google cards can't show SVG. art/avatar_parts.json has the website
builder's own drawing pieces (art/export_avatar_parts.mjs), so an avatar made here is the same as one made on
the website, with the same settings (AIDLUser.avatar_config). The choices so far travel in the buttons
(parameter "a"); nothing is saved before "Create my licence".
"""

from __future__ import annotations

import base64
import io
import json
import logging
from functools import lru_cache
from pathlib import Path

from api import avatar as store
from api.models import AIDLUser, Organization
from integrations.moodle import flow

from . import addon as ui

logger = logging.getLogger(__name__)

ACTIONS = {"avatar_open", "avatar_pick", "avatar_more", "avatar_less", "avatar_skin", "avatar_colour",
           "avatar_change", "avatar_save"}
FIRST = 6  # ready-made avatars before "Show 31 more"
KEYS = ("gender", "faceShape", "skin", "hairStyle", "hairColor", "eyes", "eyeColor", "eyewear", "outfit",
        "outfitColor", "facialHair", "bg")
COLOUR_KEYS = ("skin", "hairColor", "eyeColor", "outfitColor", "bg")


# ---------- the drawing ----------

@lru_cache(maxsize=1)
def parts() -> dict:
    return json.loads((Path(__file__).resolve().parent / "art" / "avatar_parts.json").read_text(encoding="utf-8"))


def available() -> bool:
    """The server can draw avatars (resvg_py is installed). If not, the website's avatar page is used."""
    try:
        import resvg_py  # noqa: F401
    except ImportError:
        logger.warning("gmail add-on: resvg_py isn't installed, so the avatar page opens on the website")
        return False
    return True


def svg(c: dict) -> str:
    """The avatar's layers, back to front (the website's buildAvatarLayers), on a 200 x 220 canvas."""
    p = parts()["pieces"]
    defs = ((p["beardClip"][c["faceShape"]] if p["beard"][c["facialHair"]] else "")
            + p["pattern"].get(c["hairStyle"], "") + p["pattern"].get(c["outfit"], ""))
    out = "".join((
        '<rect x="0" y="0" width="200" height="220" fill="@bg@"></rect>', f"<defs>{defs}</defs>" if defs else "",
        p["hairBack"][c["hairStyle"]], p["head"][c["gender"]][c["faceShape"]], p["ears"][c["gender"]],
        p["eyes"][c["gender"]][c["eyes"]], p["nose"], p["beard"][c["facialHair"]], p["mouth"][c["gender"]],
        p["moustache"][c["facialHair"]], p["hairFront"][c["hairStyle"]], p["eyewear"][c["eyewear"]],
        p["outfit"][c["outfit"]], p["hairOver"][c["hairStyle"]]))
    for token, key in (("@skin@", "skin"), ("@hair@", "hairColor"), ("@eye@", "eyeColor"),
                       ("@outfit@", "outfitColor"), ("@bg@", "bg")):
        out = out.replace(token, c[key])
    return out


def _png(body: str, box: str, width: int) -> bytes:
    import resvg_py

    return bytes(resvg_py.svg_to_bytes(
        svg_string=f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}">{body}</svg>',
        width=width, skip_system_fonts=True))


def png(c: dict) -> bytes:
    """The avatar for the licence, the size the website sends (400 x 440)."""
    return _png(svg(c), "0 0 200 220", 400)


def _data_url(raw: bytes) -> str:
    """A small data: image. Pictures go inside the card, like the other cards' (addon._card_picture)."""
    from PIL import Image

    out = io.BytesIO()
    Image.open(io.BytesIO(raw)).convert("RGBA").quantize(128, method=Image.Quantize.FASTOCTREE).save(
        out, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def _big_picture(c: dict) -> str:
    stripes = "".join(f'<path d="M{i * 42} 230l16-24h16l-16 24z" fill="#14140f"/>' for i in range(14))
    return _data_url(_png(
        f'<rect width="536" height="230" fill="#16233a"/><path d="M0 206h536v24H0z" fill="#ffcc00"/>{stripes}'
        f'<svg x="173" y="8" width="190" height="198" viewBox="0 0 200 220">{svg(c)}</svg>', "0 0 536 230", 804))


@lru_cache(maxsize=64)
def _thumb(i: int) -> str:
    return _data_url(_png(svg(parts()["presets"][i]), "0 0 200 220", 160))


@lru_cache(maxsize=64)
def _dot(colour: str) -> str:
    return _data_url(_png(f'<circle cx="80" cy="20" r="17" fill="{colour}" stroke="#747775"/>', "0 0 160 40", 320))


# ---------- the choices ----------

def _fits(key: str, gender: str) -> list[dict]:
    """The options of a drop-down; hair and outfits only those drawn for this face."""
    return [o for o in parts()[key] if o.get("gender", "unisex") in ("unisex", gender)]


def clean(raw) -> dict:
    """A full, known set of choices: anything missing or made up becomes the first avatar's."""
    base = dict(parts()["presets"][0])
    raw = raw if isinstance(raw, dict) else {}
    out = {"gender": raw.get("gender") if raw.get("gender") in ("boy", "girl") else base["gender"]}
    for key in KEYS[1:]:
        value = raw.get(key)
        if key in COLOUR_KEYS:
            known = value in parts()["colours"]
        else:
            known = value in [o["key"] for o in _fits(key, out["gender"])]
        fallback = base[key]
        if key == "hairStyle" and out["gender"] == "boy":
            fallback = "crew-cut"
        out[key] = value if known else fallback
    if out["gender"] == "girl":
        out["facialHair"] = "none"
    return out


def _saved(user: AIDLUser) -> dict:
    try:
        return clean(json.loads(user.avatar_config or "{}"))
    except ValueError:
        return clean({})


def _chosen(p: dict, form: dict) -> dict:
    """The choices the card was showing, with its drop-downs as they are now."""
    try:
        c = json.loads(p.get("a") or "{}")
    except ValueError:
        c = {}
    c = c if isinstance(c, dict) else {}
    for key in ("hairStyle", "outfit", "eyewear", "facialHair", "faceShape"):
        if form.get(f"av_{key}"):
            c[key] = form[f"av_{key}"][0]
    return clean(c)


# ---------- the card ----------

def _action(do: str, c: dict, more: bool) -> dict:
    return {"function": ui._action_url(), "parameters": [
        {"key": "do", "value": do}, {"key": "a", "value": json.dumps(c, separators=(",", ":"))},
        {"key": "more", "value": "1" if more else ""}]}


def _grid(do: str, items: list[dict], c: dict, more: bool) -> dict:
    """Two pictures a row. Google sends the tapped one's id as "grid_item_identifier"."""
    return {"grid": {"columnCount": 2, "borderStyle": {"type": "NO_BORDER"}, "items": items,
                     "onClick": {"action": _action(do, c, more)}}}


def _colours(key: str, do: str, c: dict, more: bool) -> dict:
    # A grid can't mark the chosen one, so its name says so.
    return _grid(do, [{"id": o["value"], "title": ("✅ " if c[key] == o["value"] else "") + o["label"],
                       "image": {"imageUri": _dot(o["value"]), "altText": o["label"]}} for o in parts()[key]], c, more)


def _select(key: str, label: str, c: dict, more: bool) -> dict:
    return {"selectionInput": {
        "name": f"av_{key}", "label": label, "type": "DROPDOWN",
        "items": [{"text": o["label"], "value": o["key"], "selected": c[key] == o["key"]}
                  for o in _fits(key, c["gender"])],
        "onChangeAction": _action("avatar_change", c, more)}}


def _label(key: str, value: str) -> str:
    return next((o["label"] for o in parts()[key] if o["key"] == value), "")


def picker_card(user: AIDLUser, org: Organization, c: dict, more: bool = False, notice: str = "") -> dict:
    presets = parts()["presets"]
    now = next((i for i, p in enumerate(presets) if p == c), -1)
    shown = len(presets) if more or now >= FIRST else FIRST
    ready = _grid("avatar_pick", [
        {"id": str(i), "title": "✅ Chosen" if i == now else "Choose",
         "image": {"imageUri": _thumb(i), "altText": f"Avatar {i + 1}: {_label('hairStyle', p['hairStyle'])}, "
                                                     f"{_label('outfit', p['outfit'])}"}}
        for i, p in enumerate(presets[:shown])], c, more)
    toggle = None
    if now < FIRST:  # a chosen avatar further down keeps the list open
        toggle = ui._buttons({"text": "Show less" if more else f"Show {len(presets) - FIRST} more",
                              "onClick": {"action": _action("avatar_less" if more else "avatar_more", c, more)}})
    changing = bool(user.avatar_data)
    save = {"text": "Use this avatar" if changing else "Create my licence",
            "onClick": {"action": _action("avatar_save", c, more)},
            "color": {"red": 1, "green": 0.8, "blue": 0, "alpha": 1}}
    return ui._card("Pick your licence avatar", org.name, [
        ui._section([ui._image(_big_picture(c), "Your avatar now"),
                     ui._text("Tap a picture to try it. You can change the details below."), ready, toggle]),
        ui._section([_colours("skin", "avatar_skin", c, more)], "Skin"),
        ui._section([_colours("outfitColor", "avatar_colour", c, more)], "Outfit colour"),
        ui._section([
            _select("hairStyle", "Hair or head covering", c, more), _select("outfit", "Outfit", c, more),
            _select("eyewear", "Glasses", c, more),
            _select("facialHair", "Facial hair", c, more) if c["gender"] == "boy"
            else _select("faceShape", "Face shape", c, more),
            ui._buttons(save, ui._button("← Back", "home")),
            ui._muted("This is your one change: after this, the avatar stays on your licence." if changing
                      else "You can change your avatar once later." if user.licence_issued else
                      "You get a provisional licence. It becomes valid when you've finished your cards."),
        ], "Details"),
    ], notice)


def open_card(user: AIDLUser, org: Organization) -> dict:
    return picker_card(user, org, _saved(user))


# ---------- the taps ----------

def handle(user: AIDLUser, org: Organization, do: str, event: dict):
    """(card, notice, done). `done`: go back to the first card, which shows the licence (provisional
    until every card is done)."""
    from api import admin_setup

    if user.role == AIDLUser.Role.ADMIN or user.slack_left_at or not admin_setup.started(org):
        return None, "Avatars are for people in the programme, once it has started.", True
    if store.locked(user):
        return None, store.ALREADY_CHANGED, True
    if do == "avatar_open":
        return open_card(user, org), "", False
    p = ui._params(event)
    c, more, tapped = _chosen(p, ui._form(event)), bool(p.get("more")), p.get("grid_item_identifier", "")
    if do == "avatar_pick" and tapped.isdigit() and int(tapped) < len(parts()["presets"]):
        c = dict(parts()["presets"][int(tapped)])
    elif do == "avatar_skin":
        c = clean({**c, "skin": tapped})
    elif do == "avatar_colour":
        c = clean({**c, "outfitColor": tapped})
    elif do in ("avatar_more", "avatar_less"):
        more = do == "avatar_more"
    elif do == "avatar_save":
        notice = _save(user, c)
        if not user.slack_onboarded_at:  # "Create my licence" on the Welcome card: on to the first card
            flow.learner_action(user, org, {"action": "start"})
        return None, notice, True
    return picker_card(user, org, c, more), "", False


def _save(user: AIDLUser, c: dict) -> str:
    """Saves it with the website's rules: the first avatar is free, then one change."""
    done = ("✅ Your avatar is on your licence." if user.licence_issued else "✅ Your provisional licence is ready.")
    if user.avatar_data and user.avatar_config and _saved(user) == c:
        return done  # the same one (or a double click): the change isn't used
    data = store.normalise(png(c))
    if user.avatar_data and not store._claim_change(user):
        return store.ALREADY_CHANGED
    store.save(user, data, c)
    return done
