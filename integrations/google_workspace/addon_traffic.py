"""The Traffic Light Check as Google card widgets: a picture of the signal for each light with only that
lamp on, then what belongs to it, and one quick check for the team before "Got it".

    lights()               red, amber, green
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

QUESTION = "You want AI to tidy some notes. They include a password. What do you do?"
OPTIONS = ("Paste them. The tool is approved", "Take the password out first", "Paste them, then delete the chat")
RIGHT = "1"
WHY = "Passwords never go into AI, in any tool."


def lights() -> list[dict]:
    out = [ui._text(INTRO)]
    for i, (colour, ink, title, what, rows, rule) in enumerate(LIGHTS):
        if i:
            out.append(ui._divider())
        out += [ui._image(ui._brand_icon(f"light-{colour}"), f"Traffic light. {title}"),
                ui._text(f'<font color="{ink}"><b>{title}</b></font><br>{what}')]
        out += [{"decoratedText": {"startIcon": {"iconUrl": ui._brand_icon(f"light-{colour}-{icon}"), "altText": icon},
                                   "text": text, "wrapText": True}} for icon, text in rows]
        out.append(ui._text(f"<b>{rule}</b>"))
    return out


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
