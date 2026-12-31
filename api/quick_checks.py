"""Quick checks: one question on each key card (the Traffic Light Check and some policy cards). The card can't be
agreed to until the answer is right.

The right answer stays on the server: for_item() never contains it. Slack and Teams ask; Google Classroom, Google
Workspace and Moodle don't, so licensing itself doesn't demand a check. The policy questions belong to the "final" and
"hospital" question sets; organizations on an older set get the Traffic Light question only.

AIDLUser.quick_checks (JSON):
    "<item>"   {"first": right first time, "at": ISO time}   once it was answered right
    "_wrong"   {"<item>": [choices]}                          wrong answers so far, until then
"""

from __future__ import annotations

import json

from django.utils import timezone

from . import aup_store, editions
from .models import AIDLUser, Organization

# item, icon, question, options, right option, why. "need": only when the approved card says this. "jobs": only these.
COMPANY = (
    {"item": "traffic_light", "icon": "key",
     "question": "You want AI to tidy some notes. They include a password. What do you do?",
     "options": ["Paste them. The tool is approved", "Take the password out first", "Paste them, then delete the chat"],
     "ok": 1, "why": "Passwords never go into AI, in any tool."},
    {"item": "aup_4", "icon": "key", "need": "Never share your AI login",
     "question": "A colleague asks to use your AI login for five minutes. What do you do?",
     "options": ["Share it just this once", "Let them use it while you watch", "Say no, and help them ask for their own"],
     "ok": 2, "why": "A login belongs to one person. What happens on yours is on you."},
    {"item": "aup_5", "icon": "doc",
     "question": "You are not sure the tool is approved for a client's file. What do you do?",
     "options": ["Leave it out and ask first", "Paste only a small part", "Use a personal account"],
     "ok": 0, "why": "If you are unsure, leave it out."},
    {"item": "aup_6", "icon": "search",
     "question": "AI gives you a figure, but you cannot find where it came from. What do you do?",
     "options": ["Use it. It sounds right", "Do not use it until you can check it", "Ask the same AI if it is sure"],
     "ok": 1, "why": "AI can sound certain and still be wrong."},
    {"item": "aup_7", "icon": "mail",
     "question": "AI has written a message to a customer. What happens before it goes out?",
     "options": ["You read it and check the facts and names", "Nothing. The AI has checked it",
                 "You ask the AI to check it again"],
     "ok": 0, "why": "It goes out in your name, so you check it."},
    {"item": "aup_8", "icon": "bell",
     "question": "You pasted a customer's ID number into the wrong tool. What do you do?",
     "options": ["Delete the chat and say nothing", "Wait to see if anything happens", "Report it and keep the chat"],
     "ok": 2, "why": "Early reports limit the damage, and the chat is evidence."},
)
HOSPITAL = (
    {"item": "traffic_light", "icon": "person",
     "question": "You want AI to reword a letter about a patient. The tool is not approved for patient data. "
                 "What do you do?",
     "options": ["Take out the name and paste the rest", "Do not paste it. Use an approved tool",
                 "Paste it, then delete the chat"],
     "ok": 1, "why": "Dates, places and rare details can still identify a patient."},
    {"item": "aup_4", "icon": "pill", "need": "formulary", "jobs": ("Doctor", "Nurse", "Midwife", "Pharmacist"),
     "question": "An AI chat tool gives you a dose that looks right. What do you do?",
     "options": ["Use the approved formulary or ask a pharmacist", "Ask the tool to check itself",
                 "Give it, because it looks right"],
     "ok": 0, "why": "A chat tool can give the wrong dose or unit and sound certain."},
    {"item": "aup_4", "icon": "steth",
     "question": "AI suggests one thing. The clinician looking after the patient disagrees. Who decides?",
     "options": ["The AI", "Whichever answer came last", "The clinician"],
     "ok": 2, "why": "AI can suggest. A qualified clinician decides."},
    {"item": "aup_5", "icon": "list",
     "question": "A handover sheet would be easier to read if AI tidied it. The tool is not approved for patient "
                 "data. What do you do?",
     "options": ["Upload it and delete it later", "Do not upload it", "Take a photo with your own phone instead"],
     "ok": 1, "why": "One sheet names every patient on the ward."},
    {"item": "aup_8", "icon": "mic", "need": "object",
     "question": "The AI scribe is on. The patient asks you not to record the visit. What do you do?",
     "options": ["Turn it off and take notes the usual way", "Leave it on and delete it later",
                 "Explain that it is hospital policy"],
     "ok": 0, "why": "Patients can say no, and their care stays the same."},
    {"item": "aup_10", "icon": "bell",
     "question": "You pasted a patient's details into the wrong tool. What do you do?",
     "options": ["Delete the chat and tell no one", "Wait to see if anything happens", "Report it and keep the chat"],
     "ok": 2, "why": "Early reports protect the patient, and the chat is evidence."},
)
POLICY = {"final": COMPANY, "hospital": HOSPITAL}  # and a school's, for_school(); question set (aup_store.policy_set) -> its checks


def for_school() -> list[dict]:
    """A school's checks (the prototype's own words). The first that fits the person counts: "jobs" and "slim" (support
    jobs) come before the general ones."""
    return editions.school()["words"]["quiz"]


def _fits(c: dict, member: AIDLUser, org: Organization) -> bool:
    if c.get("jobs") is None or c["jobs"] == ():
        return True
    return member.job in c["jobs"] or bool(c.get("slim") and editions.is_slim(org, member.job))


def _find(member: AIDLUser, org: Organization | None, item: str) -> dict | None:
    """This person's question on that card, with the right answer: for this module only."""
    if org is None:
        return None
    if item == "traffic_light":
        checks, text = HOSPITAL if org.sector == "hospital" else for_school() if editions.is_school(org) else COMPANY, ""
    else:
        name = aup_store.policy_set(org)
        checks = for_school() if name == "school" else POLICY.get(name, ())
        if not checks or not item.startswith("aup_") or not item[4:].isdigit():
            return None
        text = " ".join(str(t) for t in (aup_store.card(org, int(item[4:])) or {}).get("lines") or [])
    return next((c for c in checks if c["item"] == item and c.get("need", "") in text
                 and _fits(c, member, org)), None)


def _saved(member: AIDLUser) -> dict:
    try:
        data = json.loads(member.quick_checks or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def for_item(member: AIDLUser, org: Organization | None, item: str) -> dict | None:
    """The question to show on that card, or None. "tried" = the wrong options already chosen."""
    c = _find(member, org, item)
    if c is None:
        return None
    return {"item": item, "question": c["question"], "options": list(c["options"]), "why": c["why"],
            "icon": c["icon"], "tried": list((_saved(member).get("_wrong") or {}).get(item) or [])}


def passed(member: AIDLUser, org: Organization | None, item: str) -> bool:
    """Answered right, or there is no question on that card."""
    return item in _saved(member) or _find(member, org, item) is None


def answer(member: AIDLUser, org: Organization | None, item: str, choice: int) -> dict:
    """{"correct", "why"}. The first right answer counts; pressing again later changes nothing."""
    c = _find(member, org, item)
    if c is None:
        return {"correct": True, "why": ""}
    correct = choice == c["ok"]
    if 0 <= choice < len(c["options"]):
        for _ in range(5):  # two presses at once: neither undoes the other
            member.refresh_from_db(fields=["quick_checks"])
            before, data = member.quick_checks, _saved(member)
            if item in data:
                break
            wrong = data.setdefault("_wrong", {})
            if correct:
                data[item] = {"first": not wrong.pop(item, None), "at": timezone.now().isoformat()}
            else:
                wrong[item] = sorted({*(wrong.get(item) or []), choice})
            if not wrong:
                del data["_wrong"]
            after = json.dumps(data)
            if AIDLUser.objects.filter(pk=member.pk, quick_checks=before).update(quick_checks=after):
                member.quick_checks = after
                break
    return {"correct": correct, "why": c["why"]}


def forget_policy(member: AIDLUser) -> None:
    """A renewal asks the policy cards' questions again (licence_renewal.start_renewal saves the member)."""
    data = {k: v for k, v in _saved(member).items() if not k.startswith(("aup_", "_"))}
    member.quick_checks = json.dumps(data) if data else ""
