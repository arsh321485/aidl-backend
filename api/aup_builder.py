"""AUP generator — turns answers to an organization's policy questions into its policy points
(platform-neutral).

Data: the question banks in api/data (see SETS below). aup_question_bank.json is imported from the manager's
workbook with `python manage.py import_aup_bank <xlsx>`; final_policy_bank.json and hospital_policy_bank.json
from the prototype with `python manage.py import_policy_points <folder>`.

Answers are a dict keyed by question id:
    single / yes-no   "2.1": "2.1.a"                (option id)
    multi             "2.2": ["2.2.a", "2.2.c"]     (option ids)
    text / email      "0.1": "Acme Trading W.L.L."
    date              "0.9": "2026-11-01"
Typed details for "(specify)" / "Other" options and {fill} wordings go in
`fills`, keyed by option id: {"9.2.a": "security@acme.com"}.

How each answer becomes policy text:
- single choice → the option's reviewed policy sentence ("Policy wording"
  column), {fill} replaced; "(no sentence)" adds nothing
- multiple choice → the question's template with the chosen options listed;
  templates that are only "{Q}." give one sentence per option
- text / email / date → inserted into the question's template
- questions hidden by "Show if" are skipped
- Organization Profile answers go into point 1 (who it applies to) and
  point 14 (owner, contact, effective date, regulations) — see ORG_PLACEMENT

The "final" and "hospital" sets are written by point_line(), which is line() in the prototype's engine.js:
- every question has one line; None means the answer isn't finished
- "Other" (option ".x") uses the typed words; "We have no … yet" (option ".none") has its own sentence
- a person ("who") is typed as "Name, email"; the approved tools are {tool: "pub" / "int" / "conf"} under tools_id()
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

_BANK_FILE = Path(__file__).resolve().parent / "data" / "aup_question_bank.json"

# Five question sets:
#   "final"     13 points for a company (ids "f.<question>"): new organizations
#   "hospital"  15 points for a hospital (ids "h.<question>"): new organizations in the Hospital edition
#   "school"    16 points for a school (ids "s.<question>"): schools inside Google Workspace
#   "ai"        14 topics (ids "n<topic>.<q>"): schools, and organizations that approved cards from it
#   "classic"   the older 14 topics (ids "<topic>.<q>"): organizations that approved cards from it
# An organization that already approved cards keeps its set, with the wording and agreements (aup_store.policy_set).
# The answers carry their set under SET_KEY, so everything that takes answers uses the right questions.
SET_KEY = "_set"
CLASSIC, AI, FINAL, HOSPITAL, SCHOOL = "classic", "ai", "final", "hospital", "school"
SETS = (FINAL, HOSPITAL, SCHOOL, AI, CLASSIC)
_PREFIX = {FINAL: "f", HOSPITAL: "h", SCHOOL: "s"}  # the sets written by point_line()
_BANK_FILES = {AI: "ai_policy_bank.json", FINAL: "final_policy_bank.json", HOSPITAL: "hospital_policy_bank.json",
               SCHOOL: "school_policy_bank.json"}
LEAD, AGES = "s.sglead", "s.tage"  # a school's safeguarding lead ({n, place, ph, n2, place2, ph2}); {tool: students' age}

# Organization Profile questions → (AUP point, position) in the policy.
ORG_PLACEMENT = {"0.1": (1, "start"), "0.6": (14, "end"), "0.7": (14, "end"),
                 "0.8": (14, "end"), "0.9": (14, "end")}
# Words kept capitalised when a list item is put mid-sentence.
_KEEP_CASE = {"Company", "Microsoft", "Google", "Slack", "Teams", "WhatsApp", "Viber", "VPN", "USB", "IT", "HR", "MDM"}
_SPECIFY = re.compile(r"\s*\((?:please\s+)?specify[^)]*\)\s*", re.I)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Questions in the bank that AIDL doesn't ask (and the policy doesn't use) —
# the manager's cuts (Oct 2026). General-awareness ones became ready-made
# awareness cards (policy_awareness.py); the laws question became the Regulator
# card (regulators.py); the approved AI tools are picked from a list (policy_cards.py).
HIDDEN = {
    "0.6",  # laws and standards → Regulator card from country + industry
    "0.7",  # which department owns the policy
    "0.8",  # contact email
    "1.1",  # who must follow the policy → a general card for everyone (policy_awareness.py)
    "1.2",  # which company resources the policy covers
    "1.4",  # what personal devices must have
    "2.3",  # who can access monitoring records
    "2.4",  # how long monitoring logs are kept
    "3.1",  # is personal use allowed
    "3.2",  # which personal activities are acceptable
    "4.1",  # prohibited activities → awareness cards
    "5.5",  # screen lock time → awareness card
    "6.6",  # clean desk and printing → awareness card
    "7.2",  # approved AI tools → picked from a list
    "7.3",  # never enter into AI tools → awareness card
    "7.5",  # other free online tools (obvious)
    "8.5",  # who speaks publicly for the company (manager, Dec 2026)
}
# Option changes on top of the workbook (kept when it is re-imported).
_DROP_OPTIONS = {"9.2": ("'report phishing'",)}  # text starts with
_ADD_OPTIONS = {
    "8.1": [(2, {"id": "8.1.gw", "text": "Google Workspace", "recommended": False}),
            (5, {"id": "8.1.vb", "text": "Viber (company-approved)", "recommended": False})],
    "5.3": [(4, {"id": "5.3.it", "text": "IT systems (servers, admin and IT tools)", "recommended": True})],
    "9.2": [(None, {"id": "9.2.x", "text": "Something else (add your own)", "recommended": False})],
}
# No law or legal terms in what people see (manager, Nov 2026).
_REWORD = {
    "2.2.i": {"note": ""},
    "12.5.a": {"text": "Cost deducted from final settlement",
               "wording": "If Company assets are not returned, their cost may be deducted from the final settlement."},
    "12.5.b": {"text": "Further action may be taken",
               "wording": "If Company assets are not returned, further action may be taken."},
    "12.5.c": {"wording": "If Company assets are not returned, their cost may be deducted from the final settlement "
                          "and further action may be taken."},
    "13.1.f": {"text": "Further action or reporting to authorities"},
}


class AupAnswersError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("invalid AUP answers")
        self.errors = errors


# ---------- question bank ----------

def set_of(answers: dict | None) -> str:
    name = (answers or {}).get(SET_KEY)
    return name if name in SETS else CLASSIC


def set_of_question(qid: str) -> str:
    return {"n": AI, "f": FINAL, "h": HOSPITAL, "s": SCHOOL}.get(qid[:1], CLASSIC)


def is_points(name: str) -> bool:
    """True for the sets written by point_line() (final, hospital)."""
    return name in _PREFIX


def tools_id(name: str) -> str:
    """The question whose answer is {tool: data limit}; "" in the older sets, where the tools are only a list."""
    return f"{_PREFIX[name]}.tools" if name in _PREFIX else ""


@lru_cache(maxsize=len(SETS))
def bank(name: str = CLASSIC) -> dict:
    if name in _BANK_FILES:
        return _index(json.loads((_BANK_FILE.parent / _BANK_FILES[name]).read_text(encoding="utf-8")))
    data = json.loads(_BANK_FILE.read_text(encoding="utf-8"))
    for q in data["questions"]:
        drop = _DROP_OPTIONS.get(q["id"], ())
        q["options"] = [o for o in q["options"] if not o["text"].lower().startswith(drop)] if drop else q["options"]
        for at, opt in _ADD_OPTIONS.get(q["id"], ()):
            if not any(o["id"] == opt["id"] for o in q["options"]):
                full = {"note": "", "wording": "", "no_sentence": False, **opt}
                q["options"].insert(len(q["options"]) if at is None else at, full)
        for o in q["options"]:
            o.update(_REWORD.get(o["id"], {}))
    return _index(data)


def _index(data: dict) -> dict:
    data["by_id"] = {q["id"]: q for q in data["questions"]}
    for q in data["questions"]:
        q["option_by_id"] = {o["id"]: o for o in q["options"]}
    return data


def question(qid: str) -> dict:
    return bank(set_of_question(qid))["by_id"][qid]


def recommended_answers(name: str = CLASSIC) -> dict:
    """The pre-selected (green) answers — what 'accept the whole section'
    submits. Typed answers have no recommendation and stay empty."""
    answers = {} if name == CLASSIC else {SET_KEY: name}
    for q in bank(name)["questions"]:
        picked = [o["id"] for o in q["options"] if o["recommended"]]
        if q["type"] == "single" and picked:
            answers[q["id"]] = picked[0]
        elif q["type"] == "multi" and picked:
            answers[q["id"]] = picked
    return answers


# ---------- show-if ----------

def _chosen_texts(answers: dict, qid: str) -> list[str]:
    q = bank(set_of(answers))["by_id"].get(qid)
    value = answers.get(qid)
    if q is None or value in (None, "", []):
        return []
    ids = value if isinstance(value, list) else [value]
    return [q["option_by_id"][i]["text"] for i in ids if i in q["option_by_id"]]


def is_visible(q: dict, answers: dict) -> bool:
    """Evaluate the workbook's 'Show if' rule against the answers so far."""
    return _holds(q["show_if"], q["id"], answers)


def _holds(rule: str, qid: str, answers: dict) -> bool:
    if not rule:
        return True
    m = re.match(r"^(\S+) is any '(.+)' option$", rule)
    if m:
        return any(t.startswith(m.group(2)) for t in _chosen_texts(answers, m.group(1)))
    m = re.match(r"^(\S+) is (not )?'(.+)'$", rule)
    if m:
        texts = _chosen_texts(answers, m.group(1))
        if not texts:  # the earlier question isn't answered yet → hide follow-ups
            return False
        hit = m.group(3) in texts
        return not hit if m.group(2) else hit
    raise ValueError(f"Unsupported show-if rule for {qid}: {rule!r}")


def visible_questions(answers: dict, section: int | None = None) -> list[dict]:
    qs = [q for q in bank(set_of(answers))["questions"]
          if (section is None or q["section"] == section) and q["id"] not in HIDDEN and is_visible(q, answers)]
    return [{**q, "options": options(q, answers)} for q in qs] if is_points(set_of(answers)) else qs


def options(q: dict, answers: dict) -> list[dict]:
    """The question's options that apply (some only make sense while AI agents are allowed)."""
    return [o for o in q["options"] if _holds(o.get("show_if", ""), o["id"], answers)]


# ---------- the final and hospital sets: line(), gap() and WARN of the prototype's engine.js ----------

def who_parts(value) -> tuple[str, str]:
    """("Tom Becker", "tom@acme.example") from what the admin typed: "Tom Becker, tom@acme.example"."""
    words = re.split(r"[\s,]+", str(value or "").strip())
    email = words[-1].strip("<>") if "@" in words[-1] else ""
    name = str(value or "").strip()
    return (name[:len(name) - len(words[-1])] if email else name).strip(" ,<"), email


def who_value(name: str, email: str) -> str:
    """The answer to a "who" question from a Name box and an Email box."""
    return ", ".join(t for t in ((name or "").strip(), (email or "").strip()) if t)


def _dot(text: str) -> str:
    return text if text.endswith((".", "!", "?")) else text + "."


def _and_list(items: list[str]) -> str:
    if len(items) < 2:
        return "".join(items)
    return ", ".join(items[:-1]) + (", and " if any(" and " in i for i in items) else " and ") + items[-1]


def _or_list(items: list[str], sep: str = ", ") -> str:
    return "".join(items) if len(items) < 2 else sep.join(items[:-1]) + sep + "or " + items[-1]


def limits_apply(answers: dict) -> bool:
    """True while the policy sets the data limit tool by tool."""
    tid = tools_id(set_of(answers))
    return bool(tid) and _holds(question(tid)["limits_if"], tid, answers)


def tool_labels(tools: dict, answers: dict) -> dict[str, str]:
    """{tool: "pub"} → {tool: "Public data only"}, or "Approved" while the policy sets no limit for each tool."""
    labels = dict(bank(set_of(answers))["limits"])
    return {t: labels[limit] if limits_apply(answers) else "Approved" for t, limit in tools.items()}


def label_lines(name: str, tools: dict[str, str]) -> list[str]:
    """The approved tools as they are printed on the card, highest data limit first."""
    if not tools:
        return ["Ask your AIDL admin which AI tools are approved."]
    out = []
    for label in ["Approved", *(text for _key, text in reversed(bank(name)["limits"]))]:
        names = [t for t in tools if tools[t] == label]
        if names:
            out.append(f"{'Approved AI tools' if label == 'Approved' else label}: {_and_list(names)}.")
    return out


def lead_line(value: dict | None) -> str:
    """A school's safeguarding lead and deputy, as printed on the card."""
    v = {k: str(x or "").strip() for k, x in (value or {}).items()}

    def person(*keys):
        return ", ".join(v[k] for k in keys if v.get(k))

    if not v.get("n"):
        return "Ask the school office today who the safeguarding lead is."
    return (f"Safeguarding lead: {person('n', 'place', 'ph')}."
            + (f" Deputy: {person('n2', 'place2', 'ph2')}." if v.get("n2") else ""))


def age_line(answers: dict) -> str:
    """"Students may use: Canva from age 13." for the approved tools a school opened to students, or ""."""
    ages = answers.get(AGES) or {}
    open_ = [f"{t} from age {ages[t]}" for t in answers.get(tools_id(SCHOOL)) or {} if ages.get(t)]
    return f"Students may use: {_and_list(open_)}." if open_ else ""


def point_line(q: dict, answers: dict, fills: dict | None = None) -> str | None:
    """The words one question puts on the card (final and hospital sets), or None while the answer isn't finished."""
    value = answers.get(q["id"])
    typed = str((fills or {}).get(f"{q['id']}.x") or "").strip()
    if q["type"] == "single":
        if value == f"{q['id']}.x":
            return _dot(typed) if typed else None
        opt = q["option_by_id"].get(value)
        if opt and q["id"] == "s.age" and value != "s.age.b" and age_line(answers):
            return f"{opt['wording']} {age_line(answers)}"
        return opt["wording"] if opt else None
    if q["type"] == "lead":
        return lead_line(value)
    if q["type"] == "text":
        name, email = who_parts(value)
        if not name and not email:
            return q["who"]["none"]
        return f"{q['who']['line']}{name}, {email}." if name and _EMAIL.match(email) else None
    if q["type"] == "tools":
        out = label_lines(set_of(answers), tool_labels(value or {}, answers))
        return "\n".join(out + [t for t in [age_line(answers)] if t and limits_apply(answers)])
    chosen = value or []
    none = q["option_by_id"].get(f"{q['id']}.none")
    if none and none["id"] in chosen:
        return none["wording"]
    items = [o["item"] for o in options(q, answers) if o["id"] in chosen and o["item"]]
    if f"{q['id']}.x" in chosen and typed:
        items.append(typed.removesuffix("."))
    if not items:
        return None
    if q["join"] == "sent":
        return " ".join(_dot(i) for i in items)
    words = _or_list(items, q["sep"]) if q["sep"] else _or_list(items) if q["or"] else _and_list(items)
    return q["pre"] + words + q["end"]


def is_recommended(q: dict, answers: dict) -> bool:
    """The answer is exactly what AIDL recommends."""
    value, shown = answers.get(q["id"]), options(q, answers)
    best = [o["id"] for o in shown if o["recommended"]]
    return value in best if q["type"] == "single" else [o["id"] for o in shown if o["id"] in (value or [])] == best


def _gap(q: dict, answers: dict, fills: dict | None) -> str:
    value = answers.get(q["id"])
    line = point_line(q, answers, fills)
    if not q["gap"] or line is None:
        return ""
    if q["type"] == "single":
        weak = bool(q["option_by_id"].get(value, {}).get("risky"))
    elif q["type"] == "text":
        weak = line == q["who"]["none"]
    else:
        weak = f"{q['id']}.none" in value or any(o["recommended"] and o["id"] not in value for o in options(q, answers))
    return q["gap"] if weak else ""


# Free or personal versions: approving them for more than public data needs a contract.
_PERSONAL_TOOLS = {FINAL: ("ChatGPT (Free / Plus)", "Claude"), HOSPITAL: ("ChatGPT (Free / Plus)", "Claude", "Otter.ai"),
                   SCHOOL: ("ChatGPT (Free / Plus)", "Claude", "Otter.ai")}


def conflicts(answers: dict, section: int | None = None) -> list[str]:
    """Answers that don't fit together (WARN), to show above Approve."""
    name = set_of(answers)
    if not is_points(name):
        return []
    p = _PREFIX[name]

    def chose(qid, *letters):
        return answers.get(f"{p}.{qid}") in [f"{p}.{qid}.{x}" for x in letters]

    tools = answers.get(tools_id(name)) or {}
    found = (chose("pos", "a") and limits_apply(answers) and any(tools.get(t) in ("int", "conf") for t in _PERSONAL_TOOLS[name]),
             *([any(0 < int(age) < 18 for t, age in (answers.get(AGES) or {}).items() if t in tools and age)]
               if name == SCHOOL else []),
             chose("data", "c") and chose("pos", "b"),
             chose("acc", "c") and chose("sign", "a", "b"))
    return [w["text"] for w, hit in zip(bank(name)["warnings"], found, strict=True)
            if hit and section in (None, w["section"])]


# ---------- validation ----------

def _needs_fill(q: dict, opt: dict) -> bool:
    """A chosen option that asks for typed details ("(specify)", "Other",
    "Something else (add your own)")."""
    return (bool(_SPECIFY.search(opt["text"])) or "{fill}" in opt.get("wording", "")
            or opt["id"].endswith(".x"))


def validate(answers: dict, fills: dict | None = None) -> dict[str, str]:
    """Problems per question id ({} = complete). Hidden questions are ignored."""
    fills = fills or {}
    errors: dict[str, str] = {}
    for q in visible_questions(answers):
        qid, value = q["id"], answers.get(q["id"])
        if is_points(set_of(answers)):
            if point_line(q, answers, fills) is None:
                errors[qid] = ("Enter a name and a full email address." if q["type"] == "text" else
                               "Please fill in: Exact words for the card." if f"{qid}.x" in (value or []) else
                               "Please answer this question.")
            continue
        empty = value in (None, "", [])
        if empty:
            if q["required"]:
                errors[qid] = "Please answer this question."
            continue
        if q["type"] in ("single", "multi"):
            ids = value if isinstance(value, list) else [value]
            if q["type"] == "single" and isinstance(value, list):
                errors[qid] = "Choose one answer."
                continue
            unknown = [i for i in ids if i not in q["option_by_id"]]
            if unknown:
                errors[qid] = f"Unknown option {unknown[0]}."
                continue
            for i in ids:
                opt = q["option_by_id"][i]
                if _needs_fill(q, opt) and not (fills.get(i) or "").strip():
                    errors[qid] = f"Please fill in: {q['fill_label'] or opt['text']}."
                    break
        elif q["type"] == "email" and not _EMAIL.match(str(value).strip()):
            errors[qid] = "Enter a valid email address."
        elif q["type"] == "date":
            try:
                date.fromisoformat(str(value))
            except ValueError:
                errors[qid] = "Enter a date as YYYY-MM-DD."
    return errors


# ---------- wording ----------

def _mid_sentence(text: str) -> str:
    """Lower-case a list item's first letter mid-sentence ("Email" →
    "email"), but keep names ("Human Resources", "Legal / Compliance")."""
    words = text.split("(", 1)[0].split()
    first = words[0] if words else ""
    if first in _KEEP_CASE or not first[:1].isupper() or (len(first) > 1 and not first[1:].islower()):
        return text
    if any(w[:1].isupper() for w in words[1:]):  # title-case name
        return text
    return text[0].lower() + text[1:]


def _item(opt: dict, fills: dict) -> str:
    """One chosen option as list text, with its typed detail."""
    fill = (fills.get(opt["id"]) or "").strip()
    if opt.get("item"):  # the exact words for the policy's list
        return opt["item"].replace("{fill}", fill)
    if opt["id"].endswith(".x") or opt["text"].lower().startswith("other (please specify"):
        return fill
    base = _SPECIFY.sub(" ", opt["text"]).strip()
    return f"{base}: {fill}" if fill and _SPECIFY.search(opt["text"]) else base


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _sentence(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\.\.+$", ".", text)
    return text if text.endswith((".", "!", "?")) else text + "."


def _render(q: dict, answers: dict, fills: dict, org: dict) -> dict | None:
    """The policy clause for one answered question, or None."""
    if is_points(set_of_question(q["id"])):
        text = point_line(q, answers, fills)
        return {"qid": q["id"], "text": text} if text else None
    value = answers.get(q["id"])
    if value in (None, "", []):
        return None
    template = q["template"]
    if q["type"] == "single":
        opt = q["option_by_id"].get(value)
        if opt is None or opt["no_sentence"]:
            return None
        if opt["wording"]:
            fill = (fills.get(opt["id"]) or "").strip()
            if "{fill}" in opt["wording"] and not fill and q["id"].startswith("n"):
                return None  # nothing typed yet: no half sentence in the preview
            text = opt["wording"].replace("{fill}", fill)
            if opt["wording"].startswith("{fill}"):
                text = text[:1].upper() + text[1:]
        elif template:  # no reviewed sentence yet → insert the answer as-is
            text = template.replace("{%s}" % q["id"], _item(opt, fills))
        else:
            return None
        return {"qid": q["id"], "text": _sentence(_fill_org(text, org))}
    if q["type"] == "multi":
        if not template:
            return None
        opts = [q["option_by_id"][i] for i in value if i in q["option_by_id"]]
        if q["id"].startswith("n"):  # details not typed yet: no half sentence in the preview
            opts = [o for o in opts if not _needs_fill(q, o) or (fills.get(o["id"]) or "").strip()]
        items = [_item(o, fills) for o in opts]
        exact = {_item(o, fills) for o in opts if o.get("item")}
        items = [i for i in items if i]
        if not items:
            return None
        if template.strip() == "{%s}." % q["id"]:  # each option is its own rule
            return {"qid": q["id"], "text": " ".join(_sentence(i) for i in items), "items": items}
        text = template.replace("{%s}" % q["id"], _join([_mid_sentence(i) if i not in exact else i for i in items]))
        return {"qid": q["id"], "text": _sentence(_fill_org(text, org)), "items": items}
    if not template:
        return None
    shown = str(value).strip()
    if q["type"] == "date":
        shown = date.fromisoformat(shown).strftime("%d %B %Y").lstrip("0")
    return {"qid": q["id"], "text": _sentence(_fill_org(template.replace("{%s}" % q["id"], shown), org))}


def _fill_org(text: str, org: dict) -> str:
    """Templates may mention other answers, e.g. the company name."""
    return re.sub(r"\{(\d+\.\d+)\}", lambda m: org.get(m.group(1), m.group(0)), text)


def clause(q: dict, answers: dict, fills: dict | None = None) -> str:
    """The policy sentence one answered question gives ("Your policy will say"), or ""."""
    if is_points(set_of_question(q["id"])):
        return point_line(q, answers, fills) or ""
    name = str(answers.get("0.1") or "").strip()
    fills = fills or {}

    def typed(oid) -> bool:  # False while its "add your own" / "(specify)" box is still empty
        opt = q["option_by_id"].get(oid)
        return opt is None or not _needs_fill(q, opt) or bool((fills.get(oid) or "").strip())

    value = answers.get(q["id"])
    if isinstance(value, list):
        answers = {**answers, q["id"]: [i for i in value if typed(i)]}
    elif not typed(value):
        return ""
    try:
        c = _render(q, answers, fills, {"0.1": name, "0.2": str(answers.get("0.2") or "").strip() or name})
    except (KeyError, TypeError, ValueError):  # a half-typed answer must not break the screen
        return ""
    return c["text"] if c else ""


def warning(q: dict, answers: dict, fills: dict | None = None) -> str:
    """"Check this" / "Only you see this": the note on an answer that is riskier than what AIDL suggests, or ""."""
    if is_points(set_of_question(q["id"])):
        return _gap(q, answers, fills)
    value = answers.get(q["id"])
    ids = value if isinstance(value, list) else [value]
    return " ".join(o["warn"] for o in q["options"] if o["id"] in ids and o.get("warn"))


def generate(answers: dict, fills: dict | None = None, *, strict: bool = True) -> dict:
    """Build the AUP: {"organization", "points": [one per point × {no, title, intro,
    clauses: [{qid, text, items?}]}], "version"}. With strict=True,
    incomplete answers raise AupAnswersError(errors)."""
    fills = fills or {}
    if strict:
        errors = validate(answers, fills)
        if errors:
            raise AupAnswersError(errors)
    org_name = str(answers.get("0.1") or "").strip()
    org = {"0.1": org_name, "0.2": str(answers.get("0.2") or "").strip() or org_name}

    clauses: dict[int, list] = {}
    placed: dict[int, dict[str, list]] = {}
    for q in visible_questions(answers):
        clause = _render(q, answers, fills, org)
        if clause is None:
            continue
        if q["section"] == 0:
            where = ORG_PLACEMENT.get(q["id"])
            if where:
                placed.setdefault(where[0], {"start": [], "end": []})[where[1]].append(clause)
            continue
        clauses.setdefault(q["section"], []).append(clause)

    points = []
    for s in bank(set_of(answers))["sections"]:
        if s["no"] == 0:
            continue
        extra = placed.get(s["no"], {"start": [], "end": []})
        points.append({"no": s["no"], "title": s["title"], "intro": s["intro"],
                       "clauses": extra["start"] + clauses.get(s["no"], []) + extra["end"]})

    def labels(qid):
        if set_of(answers) != CLASSIC:  # the organization profile questions are only in the classic set
            return []
        return [_item(o, fills) or o["text"] for o in
                (question(qid)["option_by_id"].get(i) for i in
                 (answers.get(qid) if isinstance(answers.get(qid), list) else [answers.get(qid)]))
                if o is not None]

    organization = {
        "name": org_name, "short_name": org["0.2"],
        "industry": _join(labels("0.3")), "size": _join(labels("0.4")),
        "countries": str(answers.get("0.5") or "").strip(), "languages": labels("14.5"),
    }
    digest = hashlib.sha256(json.dumps(points, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {"organization": organization, "points": points, "version": "AUP-" + digest[:6].upper()}


def as_text(aup: dict) -> str:
    """Plain-text rendering (previews, exports, tests)."""
    lines = [f"AI Acceptable Use Policy — {aup['organization']['name']}  ({aup['version']})"]
    for p in aup["points"]:
        lines += ["", f"{p['no']}. {p['title']}"] + [f"   {c['text']}" for c in p["clauses"]]
    return "\n".join(lines)
