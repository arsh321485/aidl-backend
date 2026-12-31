"""The Traffic Light Check as Google card widgets: a picture of the signal for each light with only that
lamp on, then what belongs to it, and one quick check for the team before "Got it".

    lights(org, own)       red, amber, green, with the organization's own data types ({"r": [...], "a": [...], "g": [...]})
    editor(org, values)    the admin's "Add your own data types" (paid plans; api.traffic_lights)
    typed(form)            what the admin wrote there
    question(org, user)    the quick check: {"question", "options", "ok", "why"} (api.quick_checks)
    quick_check(org, answer)  the question ("" = not answered yet)
    passed(org, answer, user)  "Got it" counts only with the right answer

A hospital and a school have their own lights, examples and question (api.card_image, api.quick_checks). The pictures are PNG files in
static/google_workspace/ (light-<colour>.png and light-<colour>-<icon>.png); a hospital's icons are drawn.
"""

from __future__ import annotations

from api import card_image, editions, quick_checks
from api.models import AIDLUser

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
EDITOR_HOSPITAL = (("r", "Red: only in a tool approved for patient data", "Ward whiteboard photos"),
                   ("a", "Amber: approved tools, and a professional checks", "Anonymous survey comments"),
                   ("g", "Green: fine in any approved AI tool", "Published visiting hours"))


EDITOR_SCHOOL = (("r", "Red: never goes into AI", "Behaviour records"),
                 ("a", "Amber: only in a tool approved for student data", "Seating plans"),
                 ("g", "Green: fine in any approved AI tool", "Published term dates"))


def _lights(org) -> tuple:
    """LIGHTS, or the same with a hospital's or school's words."""
    if not editions.has_jobs(org):
        return LIGHTS
    words = card_image.traffic(org)
    return tuple((colour, ink, title, light[1], tuple(zip(icons, light[5], strict=True)), light[6])
                 for (colour, ink, title, *_), light, icons in zip(LIGHTS, words["lights"], words["icons"], strict=True))


def question(org, user=None) -> dict:
    """`user`: a school's support staff have an easier one."""
    if editions.is_school(org):
        return quick_checks._find(user or AIDLUser(), org, "traffic_light")  # noqa: SLF001
    checks = quick_checks.HOSPITAL if editions.is_hospital(org) else quick_checks.COMPANY
    return next(c for c in checks if c["item"] == "traffic_light")


def lights(org, own: dict | None = None) -> list[dict]:
    from . import addon_cards

    def picture(colour: str, ink: str, icon: str) -> dict:
        if editions.has_jobs(org):
            return addon_cards.row(addon_cards.icon(icon, ink, "#FFFFFF"), "", alt=icon)["decoratedText"]["startIcon"]
        return {"iconUrl": ui._brand_icon(f"light-{colour}-{icon}"), "altText": icon}

    out = [ui._text(INTRO)]
    for i, (colour, ink, title, what, rows, rule) in enumerate(_lights(org)):
        if i:
            out.append(ui._divider())
        out += [ui._image(ui._brand_icon(f"light-{colour}"), f"Traffic light. {title}"),
                ui._text(f'<font color="{ink}"><b>{title}</b></font><br>{what}')]
        out += [{"decoratedText": {"startIcon": picture(colour, ink, icon), "text": text, "wrapText": True}}
                for icon, text in rows]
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
        with_plan = "With the School plan" if editions.is_school(org) else "With Basic or Advanced"
        return [ui._muted(f"{with_plan} you can add your {editions.noun(org)}'s own data types to red, amber and green. "
                          + ("" if editions.is_school(org) else "The Trial uses the standard card.")),
                ui._buttons(ui._button("⭐ See plans", "open", v="plan"))]
    out = [ui._muted("They join the standard list on the card. Write one on each line.")]
    for key, label, example in {"hospital": EDITOR_HOSPITAL, "school": EDITOR_SCHOOL}.get(editions.of(org), EDITOR):
        out.append({"textInput": {"name": f"light_{key}", "label": label, "type": "MULTIPLE_LINE",
                                  "hintText": f"For example: {example}", "value": "\n".join(values.get(key) or [])}})
    out.append(ui._buttons(ui._button("↻ Update preview", "lights_save")))
    return out


def typed(form: dict[str, list[str]]) -> dict[str, list[str]]:
    return {key: "\n".join(form.get(f"light_{key}") or []).splitlines() for key, *_ in EDITOR}


def passed(org, answer: str, user=None) -> bool:
    return answer == str(question(org, user)["ok"])


def quick_check(org, answer: str = "", user=None) -> list[dict]:
    """The question redraws the card on a tap; "Got it" works once the answer is right."""
    check, right = question(org, user), passed(org, answer, user)
    out = [ui._divider(), ui._text(f"<b>One quick check</b><br>{check['question']}"),
           {"selectionInput": {
               "name": "light_answer", "type": "RADIO_BUTTON", "label": "Your answer",
               "items": [{"text": text, "value": str(i), "selected": answer == str(i)}
                         for i, text in enumerate(check["options"])],
               "onChangeAction": {"function": ui._action_url(),
                                  "parameters": [{"key": "do", "value": "traffic_answer"}]}}}]
    if right:
        out.append(ui._text(f'<font color="{ui.GREEN}"><b>✅ That\'s right.</b></font> {check["why"]}'))
    elif answer:
        out.append(ui._text(f'<font color="{ui.RED}"><b>Not quite. Try again.</b></font> {check["why"]}'))
    out.append(ui._buttons(ui._button("Got it. Next: The Highway Code →", "traffic_light", filled=True,
                                      disabled=not right, answer=answer)))
    return out
