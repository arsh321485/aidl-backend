"""The hospital edition's awareness cards, topics and jobs → api/data/hospital_cards.json (editions.py, plans.py).

    python manage.py import_hospital_cards <prototype folder>           # writes the file
    python manage.py import_hospital_cards <prototype folder> --check   # writes nothing: compares file and prototype

Needs Node. The prototype's own scripts are evaluated, so no text is copied by hand. The check also compares the
order of cards for every job and plan, in both editions, with plans.py.
"""

import json
import subprocess

from django.core.management.base import BaseCommand, CommandError

from api import editions, plans
from api.models import Organization

FILES = ("policy.js", "cards.js", "icons.js", "engine.js", "hospital-cards.js", "hospital.js", "school-cards.js",
         "school-cards2.js", "school.js", "sector.js")
SCRIPT = """
const fs=require("fs"),vm=require("vm"),[dir,...files]=process.argv.slice(1);
const src=files.map(f=>fs.readFileSync(dir+"/"+f,"utf8")).join("\\n;\\n")+`
;const OUT={cards:HLIB,topics:HTOPICS,icons:HICON,default:HPACK.default,staff:{groups:HOSP.staff.groups,all:HOSP.staff.all,
wider:HOSP.staff.wider,jobs:HOSP.staff.jobs,roles:HOSP.staff.roles},years:{}};
S={};
for(const sector of ["company","hospital"]){SECTOR=sector;setSector(sector);for(const plan of ["trial","basic","advanced"]){S.plan=plan;
OUT.years[sector+"|"+plan+"|"]=yearAll();for(const j of JOBS)OUT.years[sector+"|"+plan+"|"+j[0]]=year({job:j[0]});}}
RESULT=JSON.stringify(OUT);`;
const el=new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>"":el,apply:()=>el,set:()=>true});
const box={document:el,window:el,localStorage:el,navigator:el,console,setTimeout(){},RESULT:"",DIR:[],SCH:()=>false};
vm.createContext(box);vm.runInContext(src,box);process.stdout.write(box.RESULT);
"""


def evaluate(folder: str) -> dict:
    done = subprocess.run(["node", "-e", SCRIPT, folder, *FILES], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise CommandError(done.stderr[-1500:])
    return json.loads(done.stdout)


def convert(raw: dict) -> dict:
    titles = dict(raw["topics"])
    staff = raw["staff"]
    return {
        "topics": [{"code": code, "title": title, "covers": "", "rating": "", "icon": raw["icons"].get(code, "")}
                   for code, title in raw["topics"]],
        "cards": [{"no": no, "title": title, "type": kind, "category": titles[code], "code": code, "rating": "",
                   "hook": hook, "message": message, "action": f"Do this: {action}" if action else "",
                   "local_link": False} for no, title, kind, code, hook, message, action in raw["cards"]],
        "default": raw["default"],
        "staff": {"groups": staff["groups"], "all": staff["all"].split(), "wider": staff["wider"].split(),
                  "jobs": staff["jobs"],
                  "roles": {job: {"first": first.split(), "core": core.split(), "use": use.split(), "points": points}
                            for job, (first, core, use, points) in staff["roles"].items()}},
    }


class Command(BaseCommand):
    help = "Convert the hospital cards, topics and jobs from the prototype to api/data/hospital_cards.json."

    def add_arguments(self, parser):
        parser.add_argument("folder")
        parser.add_argument("--check", action="store_true", help="compare only, write nothing")

    def handle(self, *args, **options):
        raw = evaluate(options["folder"])
        data = convert(raw)
        path = editions._HOSPITAL_FILE
        if not options["check"]:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            editions.hospital.cache_clear()
            plans.clear_caches()
        if editions.hospital() != data:
            raise CommandError("api/data/hospital_cards.json differs from the prototype.")
        for key, expected in raw["years"].items():
            sector, plan, job = key.split("|")
            org = Organization(sector=sector, plan="enterprise" if plan == "advanced" else plan)
            if [c["no"] for c in plans.year(org, job=job)] != expected:
                raise CommandError(f"The order of cards differs from the prototype: {key}")
        self.stdout.write(f"{len(data['cards'])} cards, {len(data['topics'])} topics, {len(data['staff']['jobs'])} jobs; "
                          f"{len(raw['years'])} card orders match.")
