"""The Traffic Light Check as Google card widgets: a picture of the signal for each light with only that
lamp on, then what belongs to it, and one quick check for the team before "Got it".

    lights(own)            red, amber, green, with the company's own data types ({"r": [...], "a": [...], "g": [...]})
    editor(org, values)    the admin's "Add your own data types" (paid plans; api.traffic_lights)
    typed(form)            what the admin wrote there
    quick_check(answer)    the question ("" = not answered yet)
    passed(answer)         "Got it" counts only with the right answer

The pictures are PNG files in static/google_workspace/ (light-<colour>.png and light-<colour>-<icon>.png).
"""

from __future__ import annotations

from . import addon as ui

INTRO = "Before you paste anything into an AI, check the lights."
LIGHTS = (
    ("red", "#C5221F", "Red: stop", "Secret or sensitive. Keep it out.",
     (("key", "Passwords, PINs and sign-in codes"), ("card", "Bank, card and ID numbers"),
      ("pulse", "Health or biometric data")),
     "Never paste. Take it out, then try again."),
    ("amber", "#9A5B00", "Amber: caution", "Internal or personal.",
     (("doc", "Internal documents and meeting notes"), ("people", "Customer or staff details"),
      ("scales", "Contracts and client work")),
     "Only in a tool approved for it. Take names out first."),
    ("green", "#137333", "Green: go", "Public, non-personal.",
     (("help", "General questions and explanations"), ("globe", "Public articles to summarise"),
      ("bulb", "Ideas and first drafts")),
     "Use an approved tool, then check the facts."),
)

SHOWN = 12  # own data types with a row of their own, for each light
EDITOR = (("r", "Red: never goes into AI", "Merger plans"),
          ("a", "Amber: approved tools only, names removed", "Supplier prices"),
          ("g", "Green: fine in any approved AI tool", "Published brochures"))

QUESTION = "You want AI to tidy some notes. They include a password. What do you do?"
OPTIONS = ("Paste them. The tool is approved", "Take the password out first", "Paste them, then delete the chat")
RIGHT = "1"
WHY = "Passwords never go into AI, in any tool."


def lights(own: dict | None = None) -> list[dict]:
    from . import addon_cards

    out = [ui._text(INTRO)]
    for i, (colour, ink, title, what, rows, rule) in enumerate(LIGHTS):
        if i:
            out.append(ui._divider())
        out += [ui._image(ui._brand_icon(f"light-{colour}"), f"Traffic light. {title}"),
                ui._text(f'<font color="{ink}"><b>{title}</b></font><br>{what}')]
        out += [{"decoratedText": {"startIcon": {"iconUrl": ui._brand_icon(f"light-{colour}-{icon}"), "altText": icon},
                                   "text": text, "wrapText": True}} for icon, text in rows]
        added = (own or {}).get(colour[0]) or []
        out += [addon_cards.row(addon_cards.icon("doc", ink, "#FFFFFF"), ui._esc(text), alt=title) for text in added[:SHOWN]]
        if len(added) > SHOWN:  # a card has room for 100 rows
            out.append(ui._text("Also: " + ui._esc("; ".join(added[SHOWN:]))))
        out.append(ui._text(f"<b>{rule}</b>"))
    return out


def editor(org, values: dict) -> list[dict]:
    """One box for each light, one data type on each line."""
    from api import traffic_lights

    if not traffic_lights.allowed(org):
        return [ui._muted("With Basic or Advanced you can add your company's own data types to red, amber and green. "
                          "The Trial uses the standard card."),
                ui._buttons(ui._button("⭐ See plans", "open", v="plan"))]
    out = [ui._muted("They join the standard list on the card. Write one on each line.")]
    for key, label, example in EDITOR:
        out.append({"textInput": {"name": f"light_{key}", "label": label, "type": "MULTIPLE_LINE",
                                  "hintText": f"For example: {example}", "value": "\n".join(values.get(key) or [])}})
    out.append(ui._buttons(ui._button("↻ Update preview", "lights_save")))
    return out


def typed(form: dict[str, list[str]]) -> dict[str, list[str]]:
    return {key: "\n".join(form.get(f"light_{key}") or []).splitlines() for key, *_ in EDITOR}


def passed(answer: str) -> bool:
    return answer == RIGHT


def quick_check(answer: str = "") -> list[dict]:
    """The question redraws the card on a tap; "Got it" works once the answer is right."""
    out = [ui._divider(), ui._text(f"<b>One quick check</b><br>{QUESTION}"),
           {"selectionInput": {
               "name": "light_answer", "type": "RADIO_BUTTON", "label": "Your answer",
               "items": [{"text": text, "value": str(i), "selected": answer == str(i)}
                         for i, text in enumerate(OPTIONS)],
               "onChangeAction": {"function": ui._action_url(),
                                  "parameters": [{"key": "do", "value": "traffic_answer"}]}}}]
    if passed(answer):
        out.append(ui._text(f'<font color="{ui.GREEN}"><b>✅ That\'s right.</b></font> {WHY}'))
    elif answer:
        out.append(ui._text(f'<font color="{ui.RED}"><b>Not quite. Try again.</b></font> {WHY}'))
    out.append(ui._buttons(ui._button("Got it. Next: The Highway Code →", "traffic_light", filled=True,
                                      disabled=not passed(answer), answer=answer)))
    return out
