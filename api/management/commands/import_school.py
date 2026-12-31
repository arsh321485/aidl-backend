"""The school edition from the prototype → the files editions.school() and aup_builder.py read at runtime.

    python manage.py import_school <prototype folder>          write the files below
    python manage.py import_school <prototype folder> --check  only check that they are up to date

    api/data/school_cards.json         cards, topics, jobs, the short set for support jobs, and the words of the Traffic
                                       Light Check, the Highway Code, the quick checks and "Report a problem"
    api/data/school_policy_bank.json   the 16 policy points of a school
    api/data/school_points_cases.json  what the prototype's own line(), gap() and WARN give (tests_school.py)

Needs Node, for this command only. The prototype's own scripts are evaluated, so no text is copied by hand; the order of
the cards is compared with plans.py for every job.
"""

import json
import re
import subprocess
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from api import editions, plans
from api.models import Organization

from .import_policy_points import DATA, _short_cases, missing
from .import_policy_points import convert as convert_points

SCRIPT = Path(__file__).with_suffix(".js")
CARDS, BANK, CASES = DATA / "school_cards.json", DATA / "school_policy_bank.json", DATA / "school_points_cases.json"


def convert(raw: dict) -> dict:
    titles, staff, words = dict(raw["topics"]), raw["staff"], raw["words"]
    return {
        "topics": [{"code": code, "title": title, "covers": "", "rating": "", "icon": raw["icons"].get(code, "")}
                   for code, title in raw["topics"]],
        "cards": [{"no": no, "title": title, "type": kind, "category": titles[code], "code": code, "rating": "",
                   "hook": hook, "message": message, "action": f"Do this: {action}" if action else "",
                   "local_link": False} for no, title, kind, code, hook, message, action in raw["cards"]],
        "default": raw["default"],
        "staff": {"groups": staff["groups"], "all": staff["all"].split(), "wider": [], "jobs": staff["jobs"],
                  "roles": {job: {"first": first.split(), "core": core.split(), "use": use.split(), "points": points}
                            for job, (first, core, use, points) in staff["roles"].items()}},
        "slim": raw["slim"], "skip": raw["skip"], "cover": raw["cover"],
        "departments": raw["depts"], "shifts": raw["shifts"], "times": raw["times"], "shift_of": raw["shift_of"],
        "words": {**words, "quiz": [{"item": "traffic_light" if z["k"] == "tl" else f"aup_{z['k']}", "icon": z["i"],
                                     "question": z["q"], "options": z["a"], "ok": z["ok"], "why": z["why"],
                                     "need": z.get("need", ""), "jobs": z.get("jobs"), "slim": bool(z.get("slim"))}
                                    for z in words["quiz"]]},
    }


class Command(BaseCommand):
    help = "Import the prototype's school edition into api/data."

    def add_arguments(self, parser):
        parser.add_argument("folder")
        parser.add_argument("--check", action="store_true", help="write nothing, only compare with the saved files")

    def handle(self, *args, **options):
        done = subprocess.run(["node", str(SCRIPT), options["folder"]], capture_output=True, text=True, encoding="utf-8",
                              timeout=60)
        if done.returncode:
            raise CommandError(done.stderr[-1500:])
        raw = json.loads(done.stdout)
        bank = convert_points("school", raw["policy"])
        lost = missing(raw["policy"], bank)
        if lost:
            raise CommandError("Not carried over: " + "; ".join(lost))
        cases = json.dumps(_short_cases(raw["policy"]["cases"]), ensure_ascii=False, separators=(",", ":"))
        files = {CARDS: json.dumps(convert(raw), ensure_ascii=False, indent=1) + "\n",
                 BANK: json.dumps(bank, ensure_ascii=False, indent=1) + "\n",
                 CASES: re.sub(r'(\{"a":)', r"\n\1", cases) + "\n"}  # one case a line, so a change is readable
        for path, content in files.items():
            if not options["check"]:
                path.write_text(content, encoding="utf-8")
            elif not path.exists() or path.read_text(encoding="utf-8") != content:
                raise CommandError(f"{path.name} is not up to date. Run this command without --check.")
        editions.school.cache_clear()
        plans.clear_caches()
        org = Organization(sector="school", plan="basic")
        for job, expected in raw["years"].items():
            if [c["no"] for c in plans.year(org, job=job)] != expected:
                raise CommandError(f"The order of cards differs from the prototype: {job or 'no job'}")
        self.stdout.write(f"{len(raw['cards'])} cards, {len(raw['staff']['jobs'])} jobs, {len(bank['sections'])} policy "
                          f"points; {len(raw['years'])} card orders match.")
