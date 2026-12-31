"""The pictures on the cards, and which one goes where.

The drawings (icons, road signs, lamps, scenes) are PNGs in data/card_art/, made once from its source.json by build.cjs;
nothing is rendered on the server. The words choose the picture: `pick` finds the icon that fits a sentence, `sign_of` the
Highway Code sign that fits a rule (stop, check, you, ask, one way), `rows_of` splits an approved line so that every sign is
true. The words themselves are never changed.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor

ART = Path(__file__).resolve().parent / "data" / "card_art"

# A point's own road sign, by question set (the older 14-topic sets have none and keep their own design).
_COMPANY = ["eye", "home", "no-entry", "key", "no-document", "chip", "mail", "sos", "laptop", "no-copy", "exit", "broken",
            "renew"]
POINT_SIGNS = {
    "final": _COMPANY,
    "hospital": ["eye", "home", "no-entry", "clinician", "no-document", "key", "chip", "scribe", *_COMPANY[6:]],
    "school": ["eye", "home", "no-entry", "grade", "no-document", "key", "chip", "kids", "learn", "mail", "sos", "laptop",
               "no-copy", "exit", "broken", "renew"],
}
RULE_SIGNS = ["stop", "check", "you", "ask", "oneway"]
MEANINGS = ["Never do this", "Check first", "This applies to you", "Ask or tell someone", "Do this"]

# The awareness library's topics: company C01-C15, hospital H01-H17.
TOPIC_ICON = {"C01": "chip", "C02": "lock", "C03": "person", "C04": "shield", "C05": "search", "C06": "alert",
              "C07": "scales", "C08": "shake", "C09": "bell", "C10": "pen", "C11": "robot", "C12": "building",
              "C13": "people", "C14": "code", "C15": "flag",
              "H01": "chip", "H02": "lock", "H03": "steth", "H04": "pill", "H05": "mic", "H06": "scan", "H07": "pulse",
              "H08": "chat", "H09": "people", "H10": "shield", "H11": "alert", "H12": "scales", "H13": "bell",
              "H14": "building", "H15": "book", "H16": "gear", "H17": "box"}


def topic_icon(code: str) -> str:
    """A topic's icon in any library (a school's are in its own file)."""
    if code.startswith("S"):
        from . import editions

        return next((t["icon"] for t in editions.school()["topics"] if t["code"] == code), "") or "book"
    return TOPIC_ICON.get(code, "chip")


_HOSPITAL_ONLY = ("pill", "scan", "steth", "pulse")

# Which words call for which icon; earlier rows win a tie, so the most specific come first.
WORDS = [
    ("pill", r"medicine|medication|dose|dosing|drug|prescri|pharmac|allerg|insulin|antibiotic"),
    ("scan", r"\bscan|x-ray|radiolog|imaging|\becg\b|wound|slide"),
    ("steth", r"clinician|diagnos|doctor|triage|symptom|examin|treatment"),
    ("hook", r"phish|scam|fraud|impersonat|attacker|malicious|social engineer"),
    ("mic", r"voice|audio|recording|call\b|calls\b|speech|note-?taker|podcast"),
    ("image", r"image|photo|picture|video|deepfake|visual|logo|design|brand"),
    ("key", r"password|credential|login|sign in|sign-in|token|secret|api key|access|permission|identity|"
            r"authenticat|\bpins?\b"),
    ("card", r"payment|bank|card number|national id|invoice"),
    ("mail", r"e-?mail|inbox|newsletter|sender"),
    ("phone", r"phone|mobile|device|\bapps?\b"),
    ("bin", r"delet|retention|retain|dispos|erase|remov"),
    ("scales", r"legal|law\b|court|tribunal|liab|litigation|regulat|jurisdiction|fair|bias|ethic|compliance|discovery"),
    ("sign", r"contract|terms|sign(ed|ature)|agreement|licen[cs]|\bip\b|copyright|rights|consent"),
    ("code", r"code|repositor|developer|commit|software|engineer|\bapi\b|deploy|\bsql\b|script"),
    ("robot", r"agent|automat|bot\b|autonom|workflow"),
    ("gear", r"configur|setting|default|control|maintain|integrat|system|infrastructure"),
    ("money", r"cost|budget|price|pricing|spend|financ|salary|revenue|expens"),
    ("chart", r"number|figure|metric|measur|statistic|percent|\brates?\b|trend|forecast|estimate|score"),
    ("loop", r"again|updat|version|chang|repeat|cycle|iterat|renew|drift"),
    ("calendar", r"deadline|schedul|annual|quarter|weekly|month|year|\bdate|plans\b"),
    ("clock", r"minute|hour|time|fast|quick|speed|slow|second[s]?\b|delay|late"),
    ("globe", r"language|translat|region|countr|global|public|web\b|internet|online|market"),
    ("bell", r"report|incident|notify|alert|escalat|monitor|warn"),
    ("alert", r"risk|danger|threat|harm|fail|wrong|error|mistake|broken|breach|leak|expos"),
    ("lock", r"confidential|restrict|secur|protect|sensitive|encrypt|private|privacy"),
    ("data", r"data|record|database|storage|\blog|archive"),
    ("shield", r"safe|policy|rule|approv|permitted|allowed|require|standard"),
    ("search", r"check|verif|source|evidence|investigat|test|find|audit|inspect|trace|sample"),
    ("eye", r"review|read|look|see\b|visible|transparen|disclos|oversight|watch"),
    ("chat", r"prompt|question|answer|ask|conversation|tell|say\b|message|tone|reply"),
    ("pen", r"writ|draft|edit|text|word|phras|report"),
    ("doc", r"document|report|page|file|article|paper|form\b|note"),
    ("list", r"list|step|checklist|requirement|criteria|field|structure|format"),
    ("shake", r"client|vendor|supplier|partner|third.party|customer"),
    ("people", r"team|people|colleague|staff|everyone|group|community|users|employee|reviewer"),
    ("people", r"student|child|class\b|pupil"),
    ("gauge", r"grade|mark(s|ing)?\b|exam"),
    ("pulse", r"patient|nurse|bedside|ward\b|health|care\b|pain"),
    ("person", r"person|someone|name|owner|manager|user|you\b|human|judg"),
    ("building", r"compan|organi[sz]|business|enterprise|board|department"),
    ("chip", r"\bai\b|model|output|generat|predict|tool"),
    ("book", r"learn|train|skill|teach|course|knowledge"),
    ("target", r"goal|purpose|objective|value|outcome|specific|right\b"),
    ("fork", r"decid|decision|choos|option|whether|either|instead"),
    ("bulb", r"idea|creativ|example|useful|insight|why\b"),
    ("cross", r"never|not\b|no\b|nobody|nothing|without"),
    ("check", r"good|works?\b|fine|yes|always"),
]

# The first match decides; no match = 4, "Do this".
_SIGN_WORDS = [
    ('^(never|do not|there are no)', 0),
    ('^we look', 2),
    ('^[^.]*\\?|^(ask|get written|get an|send a|tell |say so|report |if someone will rely)|'
     '\\bask (it|legal|your|before|hr)\\b', 3),
    ('\\bcheck\\b|^read (all|every)|ai can be wrong|^take care|^watch', 1),
    ('^(these ai rules|they cover|we |ai can suggest|a qualified clinician|a teacher must|'
     'a trained person|if a student is in danger|hr and the|the head teacher decides|breaking|'
     'hr and|your (manager decides|ai access)|you are|occasional)', 2),
    ('(^|\\. )(never|do not)\\b', 0),
]


def pick(text: str, used=(), fallback: str = "chip", *, hospital: bool = False) -> str:
    """The icon whose words appear most often in the text, skipping any already used on the card."""
    text, best, top = text.lower(), "", 0
    for name, pattern in WORDS:
        if name in used or (not hospital and name in _HOSPITAL_ONLY):
            continue
        n = sum(1 for _ in re.finditer(pattern, text))
        if n > top:
            best, top = name, n
    if best:
        return best
    if fallback in used:
        return next((k for k in ("bulb", "target", "eye", "flag") if k not in used), fallback)
    return fallback


def sign_of(text: str) -> int:
    """Which Highway Code sign (RULE_SIGNS) an approved rule gets."""
    return next((n for pattern, n in _SIGN_WORDS if re.search(pattern, text, re.I)), 4)


def rows_of(text: str) -> list[str]:
    """A line that mixes "never" rules with other rules becomes one row for each, so every sign is true."""
    rows: list[list] = []
    for part in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        never = sign_of(part) == 0
        if rows and rows[-1][0] == never:
            rows[-1][1] += " " + part
        else:
            rows.append([never, part])
    return [r[1] for r in rows] if len(rows) > 1 else [text]


def sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+(?=[A-Z\"“])|(?<=[.!?][\"”])\s+(?=[A-Z\"“])", text)


@lru_cache(maxsize=96)
def icon(name: str, px: int, colour: str) -> Image.Image:
    """A line icon in one colour, px pixels square."""
    mask = Image.open(ART / "icon" / f"{name}.png").convert("L").resize((px, px), Image.LANCZOS)
    out = Image.new("RGBA", (px, px), ImageColor.getrgb(colour) + (255,))
    out.putalpha(mask)
    return out


@lru_cache(maxsize=64)
def picture(folder: str, name: str, w: int, h: int) -> Image.Image:
    """A coloured drawing: "sign", "lamp" or "scene"."""
    img = Image.open(ART / folder / f"{name}.png").convert("RGBA")
    return img if img.size == (w, h) else img.resize((w, h), Image.LANCZOS)
