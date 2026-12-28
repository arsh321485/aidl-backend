"""Block Kit pieces for the Slack popups in slack_team.py and slack_programme.py, cut to Slack's own limits."""

from __future__ import annotations

import json

DIVIDER = {"type": "divider"}


def text(t: str, n: int = 75) -> dict:
    return {"type": "plain_text", "text": t if len(t) <= n else t[:n - 1] + "…", "emoji": True}


def md(t: str) -> dict:
    return {"type": "mrkdwn", "text": t if len(t) <= 3000 else t[:2999] + "…"}


def section(t: str, accessory: dict | None = None, block_id: str = "") -> dict:
    return {"type": "section", "text": md(t), **({"accessory": accessory} if accessory else {}),
            **({"block_id": block_id} if block_id else {})}


def context(t: str) -> dict:
    return {"type": "context", "elements": [md(t)]}


def button(label: str, action_id: str, value="", *, style: str = "", url: str = "", confirm: dict | None = None) -> dict:
    out = {"type": "button", "text": text(label), "action_id": action_id, "value": str(value) or "-"}
    return {**out, **({"style": style} if style else {}), **({"url": url} if url else {}),
            **({"confirm": confirm} if confirm else {})}


def actions(block_id: str, *elements) -> dict | None:
    found = [e for e in elements if e]
    return {"type": "actions", "block_id": block_id, "elements": found} if found else None


def confirm(title: str, words: str, ok: str, *, danger: bool = False) -> dict:
    return {"title": text(title, 100), "text": text(words, 300), "confirm": text(ok, 30), "deny": text("Cancel", 30),
            **({"style": "danger"} if danger else {})}


def option(label: str, value: str, description: str = "") -> dict:
    return {"text": text(label), "value": value, **({"description": text(description)} if description else {})}


def select(action_id: str, options: list[dict], chosen: str = "", placeholder: str = "Choose one") -> dict:
    first = next((o for o in options if o["value"] == chosen), None)
    return {"type": "static_select", "action_id": action_id, "placeholder": text(placeholder, 150),
            "options": options[:100], **({"initial_option": first} if first else {})}


def field(block_id: str, label: str, element: dict, *, optional: bool = False, hint: str = "") -> dict:
    return {"type": "input", "block_id": block_id, "label": text(label, 2000), "element": element,
            "optional": optional, **({"hint": text(hint, 2000)} if hint else {})}


def modal(callback: str, title: str, blocks: list, *, submit: str = "", close: str = "Close", meta: dict | None = None) -> dict:
    return {"type": "modal", "callback_id": callback, "title": text(title, 24), "close": text(close, 24),
            "blocks": [b for b in blocks if b][:100], "private_metadata": json.dumps(meta or {}),
            **({"submit": text(submit, 24)} if submit else {})}


def meta_of(view: dict) -> dict:
    try:
        return json.loads(view.get("private_metadata") or "{}")
    except ValueError:
        return {}


def value_of(view: dict, block_id: str):
    """What was typed or chosen in this block ("v" is every element's action id)."""
    el = (((view.get("state") or {}).get("values") or {}).get(block_id) or {}).get("v") or {}
    if "selected_option" in el:
        return (el["selected_option"] or {}).get("value", "")
    return (el.get("selected_time") or el.get("value") or "").strip()


def plural(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def error(block_id: str, words: str) -> dict:
    return {"response_action": "errors", "errors": {block_id: words}}
