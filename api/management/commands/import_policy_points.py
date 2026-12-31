"""Turn the prototype's policy points into the question banks aup_builder.py reads at runtime.

    python manage.py import_policy_points <prototype folder>          write the files below
    python manage.py import_policy_points <prototype folder> --check  only check that they are up to date

    api/data/final_policy_bank.json      policy.js: the 13 points of a company
    api/data/hospital_policy_bank.json   hospital.js: the 15 points of a hospital
    api/data/policy_points_cases.json    what the prototype's own line(), gap() and WARN give for every answer
                                         (tests_final_policy.py compares aup_builder with it, without node)

Needs node, for this command only. Run it again when the prototype changes, then commit the files.
"""

import json
import re
import subprocess
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

DATA = Path(__file__).resolve().parents[2] / "data"
SCRIPT = Path(__file__).with_suffix(".js")
CASES = DATA / "policy_points_cases.json"
SETS = {"final": ("f", "Policy points of a company (prototype policy.js)"),
        "hospital": ("h", "Policy points of a hospital (prototype hospital.js)")}
ALL_SETS = {**SETS, "school": ("s", "Policy points of a school (prototype school.js)")}  # import_school.py makes its files
ICONS = {"Your AI use is not private": "👀", "Work and personal use": "💼", "What AI must never do": "🛑",
         "Clinical decisions stay human": "🩺", "Passwords & sign-in": "🔑", "Data & confidentiality": "🔒",
         "Patient data & confidentiality": "🔒", "AI tools at work": "🤖", "Notes, scribes & letters": "🎙️",
         "Email, chat & social media": "💬", "Patients, families & social media": "💬", "Report a problem": "🚨",
         "Remote work & mobile": "📱", "Wards, phones & remote work": "🏥", "Other people's work": "©️",
         "When you leave": "🚪", "If rules are broken": "⚖️", "Agree & keep up to date": "✍️",
         "Teachers decide, not AI": "🧑‍🏫", "Student data & privacy": "🔒", "AI tools at school": "🤖",
         "Safeguarding comes first": "🛟", "Students using AI": "🎓", "Families, photos & social media": "💬",
         "Classrooms, phones & remote work": "📱"}
SCOPE_HEADINGS = ("Who must follow this", "Where it applies")
# COND in engine.js: a question or an option that is only there for some answers → (question, option it must not be).
CONDITIONS = {"logs": ("see", 0), "list": ("pos", 2), "agents": ("agent", 1)}
_ALL = " (all recommended)"


def option_id(prefix: str, qid: str, i) -> str:
    return f"{prefix}.{qid}.{i if isinstance(i, str) else chr(97 + i)}"


def _show_if(prefix: str, key: str | None, questions: dict) -> str:
    if not key:
        return ""
    qid, i = CONDITIONS[key]
    return f"{prefix}.{qid} is not '{questions[qid]['opts'][i][0]}'"


def _option(oid: str, text: str, *, wording: str = "", item: str = "", recommended: bool = False, **more) -> dict:
    return {"id": oid, "text": text, "note": "", "recommended": recommended, "wording": wording, "no_sentence": False,
            "item": item, "warn": "", **more}


def _question(q: dict, no: int, prefix: str, questions: dict) -> dict:
    kind = {"r": "single", "c": "multi", "who": "text", "tools": "tools", "lead": "lead"}[q["type"]]
    everything = _ALL in q["ask"]
    opts = []
    for i, o in enumerate(q.get("opts") or []):
        oid = option_id(prefix, q["id"], i)
        if kind == "single":
            opts.append(_option(oid, o[0], wording=o[1], recommended=o[2] == "R", risky=o[2] == "G"))
        else:
            opts.append(_option(oid, o[0], item=o[1], recommended=bool(o[2]),
                                show_if=_show_if(prefix, o[3] if len(o) > 3 else None, questions)))
    if q.get("none"):
        opts.append(_option(option_id(prefix, q["id"], "none"), q["none"][0], wording=q["none"][1]))
    if kind in ("single", "multi"):
        opts.append(_option(option_id(prefix, q["id"], "x"), "Other"))
    return {
        "id": f"{prefix}.{q['id']}", "section": no, "text": q["ask"].replace(_ALL, ""),
        "help": " ".join(t for t in ("All of these are recommended." if everything else "", q.get("hint") or "") if t),
        "type": kind, "yes_no": False, "required": kind in ("single", "multi"),
        "show_if": _show_if(prefix, q.get("show"), questions), "allow_other": bool(opts),
        "fill_label": "Exact words for the card" if opts else "",
        "example": "Name, name@company.com" if q["type"] == "who" else "", "template": "", "options": opts,
        "tools": q["id"] == "pos",  # the approved AI tools are picked under this question
        "gap": q.get("gap", ""), "pre": q.get("pre", ""), "end": q.get("end", ""), "sep": q.get("sep", ""),
        "or": bool(q.get("or")), "join": q.get("join", ""),
        "who": {"line": q["line"], "none": q["noneLine"]} if q["type"] == "who" else None,
        # the tools' data limits are only shown while the data question says "it depends on the tool"
        "limits_if": f"{prefix}.data is '{questions['data']['opts'][1][0]}'" if kind == "tools" else "",
    }


def convert(name: str, src: dict) -> dict:
    prefix, source = ALL_SETS[name]
    questions = {q["id"]: q for p in src["points"] for q in p["q"]}
    return {
        "source": source, "set": name, "free": src["free"],
        "scope": [list(x) for x in zip(SCOPE_HEADINGS, src["scope"], strict=True)],
        "tools": src["tools"], "limits": src["lim"],
        "warnings": [{"section": no, "text": text} for no, text in src["warn"]],
        "sections": [{"no": no, "title": p["t"], "icon": ICONS[p["t"]], "layout": "A", "intro": ""}
                     for no, p in enumerate(src["points"], 1)],
        "questions": [_question(q, no, prefix, questions) for no, p in enumerate(src["points"], 1) for q in p["q"]],
    }


def missing(src: dict, bank: dict) -> list[str]:
    """Every word and flag of the prototype's questions that is not in the bank (should be none)."""
    out, by_id = [], {q["id"].split(".", 1)[1]: q for q in bank["questions"]}
    known = {"id", "type", "ask", "opts", "gap", "show", "pre", "end", "sep", "none", "hint", "join", "or", "line",
             "noneLine"}
    source = [q for p in src["points"] for q in p["q"]]
    if [q["id"] for q in source] != list(by_id):
        out.append("the questions or their order differ")
    for q in source:
        b = by_id.get(q["id"])
        if b is None:
            continue
        opts = q.get("opts") or []
        have = [o for o in b["options"] if o["id"].rsplit(".", 1)[1] not in ("x", "none")]
        none = [(o["text"], o["wording"]) for o in b["options"] if o["id"].endswith(".none")]
        checks = {
            "unknown keys": set(q) <= known,
            "ask": q["ask"] == b["text"] + (_ALL if b["help"].startswith("All of these are recommended.") else ""),
            "hint": b["help"].removeprefix("All of these are recommended.").strip() == (q.get("hint") or ""),
            "gap": b["gap"] == q.get("gap", ""), "condition": bool(b["show_if"]) == bool(q.get("show")),
            "options": [(o[0], o[1]) for o in opts] == [(o["text"], o["wording"] or o["item"]) for o in have],
            "recommended": [o[2] in ("R", 1) for o in opts] == [o["recommended"] for o in have],
            "risky": [o[2] == "G" for o in opts] == [bool(o.get("risky")) for o in have],
            "option conditions": [len(o) > 3 for o in opts] == [bool(o.get("show_if")) for o in have],
            "none": none == ([tuple(q["none"])] if q.get("none") else []),
            "sentence": (q.get("pre", ""), q.get("end", ""), q.get("sep", ""), q.get("join", ""), bool(q.get("or")))
            == (b["pre"], b["end"], b["sep"], b["join"], b["or"]),
            "who": (q.get("line"), q.get("noneLine")) == ((b["who"]["line"], b["who"]["none"]) if b["who"] else (None, None)),
        }
        out += [f"{q['id']}: {what}" for what, ok in checks.items() if not ok]
    return out


def our_answers(name: str, a: dict, x: dict, base: dict) -> tuple[dict, dict, list]:
    """The prototype's answers S.a and S.x (only the changed ones) as our (answers, fills, tools)."""
    prefix = ALL_SETS[name][0]
    answers, fills, tools = dict(base), {}, []
    for qid, v in a.items():
        ours = f"{prefix}.{qid}"
        if qid == "tools":
            answers[ours], tools = dict(v), list(v)
        elif isinstance(v, dict) and "on" in v:
            answers[ours] = [option_id(prefix, qid, i) for i in sorted(v["on"])] + \
                [option_id(prefix, qid, k) for k, there in (("none", v.get("none")), ("x", v.get("other"))) if there]
        elif isinstance(v, dict) and qid == "sglead":
            answers[ours] = dict(v)
        elif isinstance(v, dict):
            answers[ours] = ", ".join(t for t in (v.get("n"), v.get("e")) if t)
        else:
            answers[ours] = option_id(prefix, qid, "x" if v == "other" else v)
    for qid, text in x.items():
        fills[option_id(prefix, qid, "x")] = text
    return answers, fills, tools


def _short_cases(cases: list[dict]) -> dict:
    """The first case (everything recommended) in full; the others only where they differ from it."""
    base = cases[0]
    rest = []
    for c in cases[1:]:
        rest.append({"a": c["a"], "x": c["x"], **({"tage": c["tage"]} if c.get("tage") else {}),
                     "lines": {k: v for k, v in c["lines"].items() if k not in base["lines"] or base["lines"][k] != v},
                     "hidden": [k for k in base["lines"] if k not in c["lines"]],
                     "gaps": c["gaps"], "own": c["own"], "warn": c["warn"]})
    return {"recommended": {k: base[k] for k in ("lines", "gaps", "own", "warn")}, "cases": rest}


class Command(BaseCommand):
    help = "Import the prototype's policy points (company and hospital) into api/data."

    def add_arguments(self, parser):
        parser.add_argument("folder", help="the unzipped prototype (policy.js, engine.js, hospital.js, …)")
        parser.add_argument("--check", action="store_true", help="write nothing, only compare with the saved files")

    def handle(self, *args, **options):
        try:
            done = subprocess.run(["node", str(SCRIPT), options["folder"]], capture_output=True, text=True, check=True)
        except FileNotFoundError as exc:
            raise CommandError("Install node first (only this command needs it).") from exc
        except subprocess.CalledProcessError as exc:
            raise CommandError(f"The prototype's files could not be read: {exc.stderr[-500:]}") from exc
        source = json.loads(done.stdout)
        files, cases = {}, {}
        for name in SETS:
            bank = convert(name, source[name])
            lost = missing(source[name], bank)
            if lost:
                raise CommandError(f"{name}: not carried over: " + "; ".join(lost))
            files[DATA / f"{name}_policy_bank.json"] = json.dumps(bank, ensure_ascii=False, indent=1) + "\n"
            cases[name] = {**_short_cases(source[name]["cases"]), "rows": source[name]["rows"]}
            self.stdout.write(f"{name}: {len(bank['sections'])} points, {len(bank['questions'])} questions, "
                              f"{sum(len(q['options']) for q in bank['questions'])} options, "
                              f"{len(source[name]['cases'])} answers to compare")
        text = json.dumps(cases, ensure_ascii=False, separators=(",", ":"))
        files[CASES] = re.sub(r'(\{"a":)', r"\n\1", text) + "\n"  # one case a line, so a change is readable
        for path, content in files.items():
            if options["check"]:
                if not path.exists() or path.read_text(encoding="utf-8") != content:
                    raise CommandError(f"{path.name} is not up to date. Run this command without --check.")
            else:
                path.write_text(content, encoding="utf-8")
        self.stdout.write("Up to date." if options["check"] else "Written.")
